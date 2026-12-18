#!/usr/bin/env python3
"""Deterministic router and workflow gate verifier for neon-astra-dev-team.

Provides:
1. `--route`: Intelligent, deterministic execution-mode (`standard`, `persistent`,
   `ultra`, `optimization_loop`), Astra reasoning-tier, and Red-Team auto-router.
2. `--stage <design|module|optimization|release>`: Strict type-safe manifest gate
   verifier with null-safe parsing, normalized path collision checks, Persistent
   DoD/safety checks, Ultra disjointness, 3-round optimization loop verification,
   Red-Team/contradiction/retro checks, and read-only `--repo-root` attestation.
"""

from __future__ import annotations

if __package__:
    from .na_core._runtime_guard import assert_runtime_supported
else:
    from na_core._runtime_guard import assert_runtime_supported

assert_runtime_supported()

import argparse
import json
import re
import posixpath
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

if __package__:
    from .na_core.guards import builder_provenances, check_reviewer_independence, child_environment
    from .na_core.ledger import StateStore, load_audit_key
    from .na_core.git_exec import git_command
    from .na_core.version import VERSION
else:
    from na_core.guards import builder_provenances, check_reviewer_independence, child_environment
    from na_core.ledger import StateStore, load_audit_key
    from na_core.git_exec import git_command
    from na_core.version import VERSION

VALID_REASONING_TIERS = {
    "light",
    "medium",
    "high",
    "extra_high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
}
DESIGN_REVIEW_TIERS = {"high", "extra_high", "xhigh", "max", "ultra"}
SENIOR_REVIEW_TIERS = {"extra_high", "xhigh", "max", "ultra"}
SAME_MODEL_REVIEW_TIERS = {"xhigh", "max", "ultra"}
SAME_MODEL_OPT_REVIEW_TIERS = {"xhigh", "max"}
VALID_EXECUTION_MODES = {"standard", "persistent", "ultra", "optimization_loop"}
VALID_TASK_KINDS = {"docs", "config", "feature", "refactor", "bugfix", "algorithm", "optimization"}
VALID_RISKS = {"low", "medium", "high"}


def parse_non_empty_str(data: dict[str, Any], key: str, failures: list[str]) -> str:
    if key not in data:
        failures.append(f"{key} is required")
        return ""
    raw = data[key]
    if not isinstance(raw, str) or not raw.strip():
        failures.append(f"{key} must be a non-empty string (got {type(raw).__name__})")
        return ""
    if "\x00" in raw:
        failures.append(f"{key} must not contain NUL bytes")
        return ""
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        failures.append(f"{key} must be valid UTF-8")
        return ""
    return raw.strip()


def _safe_utf8_str(val: str) -> str:
    try:
        val.encode("utf-8")
        return val
    except UnicodeEncodeError:
        return val.encode("utf-8", "backslashreplace").decode("utf-8")


def parse_optional_non_empty_str(data: dict[str, Any], key: str, failures: list[str]) -> str:
    if key not in data:
        return ""
    raw = data[key]
    if not isinstance(raw, str) or not raw.strip():
        failures.append(f"{key} must be a non-empty string when provided (got {type(raw).__name__})")
        return ""
    if "\x00" in raw:
        failures.append(f"{key} must not contain NUL bytes")
        return ""
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        failures.append(f"{key} must be valid UTF-8")
        return ""
    return raw.strip()


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON numeric constant: {token!r}")


def _strict_json_loads(raw: str) -> Any:
    def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate JSON key: {k!r}")
            out[k] = v
        return out
    return json.loads(raw, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_json_constant)


def _validate_path_value(raw: Any, label: str, failures: list[str]) -> str:
    if not isinstance(raw, str) or not raw.strip():
        failures.append(f"{label} must be a non-empty string (got {type(raw).__name__})")
        return ""
    if "\x00" in raw:
        failures.append(f"{label} must not contain NUL bytes")
        return ""
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        failures.append(f"{label} must be valid UTF-8")
        return ""
    return raw


def parse_exact_path_str(data: dict[str, Any], key: str, failures: list[str]) -> str:
    """Validate a non-empty path string without stripping significant trailing spaces."""
    if key not in data:
        failures.append(f"{key} is required")
        return ""
    return _validate_path_value(data[key], key, failures)


def normalize_rel_path(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return ""
    normed = posixpath.normpath(cleaned)
    return normed.rstrip("/") if normed != "/" else normed


def normalize_git_path(raw: str) -> str:
    """Normalize dot-segments without stripping trailing spaces or converting literal backslashes."""
    if not raw:
        return ""
    normed = posixpath.normpath(raw)
    return normed.rstrip("/") if normed != "/" else normed


def _display_git_path(raw: str) -> str:
    """Render surrogateescape git paths safely for UTF-8 JSON error messages."""
    return raw.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def _overlap_key(raw: str) -> str:
    norm = posixpath.normpath(raw)
    if norm.startswith("/"):
        return norm
    return posixpath.normpath(posixpath.join("/__rel__", norm))


def _path_overlaps(existing: set[str], incoming: set[str]) -> list[str]:
    """Detect exact and ancestor/descendant file/directory path collisions (including '.' and '/')."""
    hits: set[str] = set()
    for a in existing:
        if not a:
            continue
        ka = _overlap_key(a)
        a_abs = a.startswith("/")
        for b in incoming:
            if not b:
                continue
            b_abs = b.startswith("/")
            if a_abs != b_abs:
                continue
            kb = _overlap_key(b)
            if ka == kb or ka == "/" or kb == "/" or ka.startswith(kb + "/") or kb.startswith(ka + "/"):
                hits.add(b if ka == kb else f"{a} <-> {b}")
    return sorted(hits)


def parse_non_negative_int(
    data: dict[str, Any],
    key: str,
    failures: list[str],
    *,
    required: bool = True,
    default: int | None = None,
) -> int | None:
    if key not in data:
        if required:
            failures.append(f"{key} must be a non-negative integer")
            return None
        return default
    raw = data[key]
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int):
        failures.append(f"{key} must be an integer (got {type(raw).__name__})")
        return None
    if raw < 0:
        failures.append(f"{key} must be >= 0 (got {raw})")
        return None
    return raw


def check_optional_true_bool(data: dict[str, Any], key: str, failures: list[str]) -> None:
    if key not in data:
        return
    if data[key] is not True:
        failures.append(f"{key} must be true when provided")


def check_stage_match(data: dict[str, Any], expected_stage: str, failures: list[str]) -> None:
    if "stage" not in data:
        failures.append(f"stage is required and must match --stage '{expected_stage}'")
        return
    declared = data["stage"]
    if not isinstance(declared, str):
        failures.append(f"manifest stage '{declared}' does not match --stage '{expected_stage}'")
        return
    try:
        declared.encode("utf-8")
    except UnicodeEncodeError:
        failures.append(f"manifest stage '{_safe_utf8_str(declared)}' must be valid UTF-8 and match --stage '{expected_stage}'")
        return
    if declared.strip().lower() != expected_stage:
        failures.append(f"manifest stage '{_safe_utf8_str(declared)}' does not match --stage '{expected_stage}'")


def check_reasoning_tier(
    data: dict[str, Any],
    key: str,
    allowed: set[str],
    failures: list[str],
) -> str | None:
    if key not in data:
        return None
    raw = data[key]
    if not isinstance(raw, str) or not raw.strip():
        failures.append(f"{key} must be a valid reasoning tier string (got {type(raw).__name__})")
        return None
    tier = raw.strip().lower()
    if tier not in VALID_REASONING_TIERS:
        failures.append(f"{key} '{raw}' is not a valid reasoning tier")
        return None
    if tier not in allowed:
        failures.append(f"{key} '{tier}' is not permitted for this role (allowed: {sorted(allowed)})")
        return None
    return tier


def resolve_under_root(root: Path, rel_or_abs: str) -> Path:
    path = Path(rel_or_abs)
    return path if path.is_absolute() else (root / path)


def _run_git_bytes(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    if "\x00" in str(cwd) or any("\x00" in a for a in args):
        return subprocess.CompletedProcess(git_command(*args), 2, b"", b"NUL byte in git argument")
    return subprocess.run(
        git_command("--no-optional-locks", *args),
        cwd=str(cwd),
        env=child_environment(),
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )


def _git_common_dir(path: Path) -> Path | None:
    proc = _run_git_bytes(path, ["rev-parse", "--git-common-dir"])
    if proc.returncode != 0:
        return None
    raw = proc.stdout.decode("utf-8", errors="surrogateescape").rstrip("\r\n")
    if not raw:
        return None
    p = Path(raw)
    return (p if p.is_absolute() else (path / p)).resolve()


def check_worktree_dir(repo_root: Path, wt_raw: str, failures: list[str]) -> Path | None:
    wt_dir = resolve_under_root(repo_root, wt_raw)
    git_pointer = wt_dir / ".git"
    if not wt_dir.is_dir():
        failures.append(f"worktree_path directory does not exist: {wt_raw}")
        return None
    if git_pointer.is_symlink():
        failures.append(f"worktree .git pointer must not be a symlink: {wt_raw}")
        return None
    if not git_pointer.is_file():
        failures.append(f"worktree_path is not an isolated git worktree (expected .git pointer file): {wt_raw}")
        return None
    try:
        pointer_text = git_pointer.read_bytes().decode("utf-8", errors="surrogateescape").rstrip("\r\n")
    except OSError:
        pointer_text = ""
    if not pointer_text.startswith("gitdir:"):
        failures.append(f"worktree .git pointer file must start with 'gitdir:': {wt_raw}")
        return None
    repo_common = _git_common_dir(repo_root)
    if repo_common is None:
        failures.append(f"repo_root is not a valid git repository: {repo_root}")
        return None
    wt_chk = _run_git_bytes(wt_dir, ["rev-parse", "--is-inside-work-tree"])
    if wt_chk.returncode != 0 or wt_chk.stdout.decode("utf-8", errors="replace").strip() != "true":
        failures.append(f"worktree_path is not a live git worktree: {wt_raw}")
        return None
    wt_common = _git_common_dir(wt_dir)
    if wt_common is None or wt_common != repo_common:
        failures.append(f"worktree_path does not belong to repo_root git repository: {wt_raw}")
        return None
    wt_list_proc = _run_git_bytes(repo_root, ["worktree", "list", "--porcelain", "-z"])
    if wt_list_proc.returncode != 0:
        failures.append("git worktree list failed on repo_root")
        return None
    def _strip_single_eol(raw_bytes: bytes) -> str:
        if raw_bytes.endswith(b"\r\n"):
            raw_bytes = raw_bytes[:-2]
        elif raw_bytes.endswith(b"\n"):
            raw_bytes = raw_bytes[:-1]
        return raw_bytes.decode("utf-8", errors="surrogateescape")

    top_proc = _run_git_bytes(repo_root, ["rev-parse", "--show-toplevel"])
    main_top = (
        Path(_strip_single_eol(top_proc.stdout)).resolve()
        if top_proc.returncode == 0
        else repo_root.resolve()
    )
    wt_resolved = wt_dir.resolve()
    if wt_resolved == main_top or (wt_resolved.exists() and main_top.exists() and wt_resolved.samefile(main_top)):
        failures.append(f"worktree_path cannot be the repo_root checkout itself: {wt_raw}")
        return None
    registered: set[Path] = set()
    for token in wt_list_proc.stdout.split(b"\x00"):
        if token.startswith(b"worktree "):
            p_str = token[9:].decode("utf-8", errors="surrogateescape")
            p = Path(p_str).resolve()
            if p != main_top:
                registered.add(p)
    if wt_resolved not in registered:
        failures.append(f"worktree_path is not a registered linked git worktree of repo_root: {wt_raw}")
        return None
    gd_proc = _run_git_bytes(wt_dir, ["rev-parse", "--path-format=absolute", "--git-dir"])
    if gd_proc.returncode != 0:
        failures.append(f"cannot resolve git-dir for worktree: {wt_raw}")
        return None
    wt_gitdir = Path(_strip_single_eol(gd_proc.stdout)).resolve()
    back_ptr = wt_gitdir / "gitdir"
    if not back_ptr.is_file():
        failures.append(f"worktree git-dir missing back-pointer: {wt_raw}")
        return None
    try:
        back_target = Path(_strip_single_eol(back_ptr.read_bytes())).resolve()
    except OSError:
        back_target = Path()
    if back_target != (wt_dir.resolve() / ".git"):
        failures.append(f"worktree_path .git pointer does not match registered worktree back-pointer: {wt_raw}")
        return None
    return wt_dir


def _git_changed_files(
    repo_root: Path,
    wt_dir: Path,
    base_sha: str | None,
    failures: list[str],
) -> list[str] | None:
    """Derive actual modified/added/deleted/renamed paths from Git (fail-closed)."""
    repo_head_proc = _run_git_bytes(repo_root, ["rev-parse", "--verify", "HEAD^{commit}"])
    if repo_head_proc.returncode != 0:
        failures.append("cannot resolve repo_root HEAD")
        return None
    repo_head = repo_head_proc.stdout.decode("utf-8", errors="replace").strip()
    mb_proc = _run_git_bytes(wt_dir, ["merge-base", repo_head, "HEAD"])
    if mb_proc.returncode != 0:
        failures.append("cannot determine merge-base between repo_root HEAD and worktree HEAD")
        return None
    merge_base = mb_proc.stdout.decode("utf-8", errors="replace").strip()
    if base_sha is not None:
        rev = _run_git_bytes(wt_dir, ["rev-parse", "--verify", f"{base_sha}^{{commit}}"])
        if rev.returncode != 0:
            failures.append(f"invalid base_sha commit in worktree: {base_sha}")
            return None
        diff_base = rev.stdout.decode("utf-8", errors="replace").strip()
        anc_wt = _run_git_bytes(wt_dir, ["merge-base", "--is-ancestor", diff_base, "HEAD"])
        if anc_wt.returncode != 0:
            failures.append(f"base_sha is not an ancestor of worktree HEAD: {base_sha}")
            return None
        if diff_base != merge_base:
            # P1-06: Permit runner-pinned DESIGN checkpoint (refs/neon-astra/design/*) descending from merge_base
            mb_anc_base = _run_git_bytes(wt_dir, ["merge-base", "--is-ancestor", merge_base, diff_base])
            pins_proc = _run_git_bytes(repo_root, ["for-each-ref", "--format=%(objectname)", "refs/neon-astra/design"])
            pinned_design_shas = (
                {ln.strip() for ln in pins_proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()}
                if pins_proc.returncode == 0
                else set()
            )
            design_pin_valid = False
            if mb_anc_base.returncode == 0 and diff_base in pinned_design_shas:
                # Verify pinned DESIGN checkpoint only touches regular DESIGN.md across merge_base..diff_base
                d_non_doc: set[str] = set()
                dp_diff = _run_git_bytes(wt_dir, ["diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", f"{merge_base}..{diff_base}"])
                if dp_diff.returncode == 0:
                    for raw_cp in dp_diff.stdout.split(b"\x00"):
                        if raw_cp:
                            cp = raw_cp.decode("utf-8", errors="surrogateescape")
                            if cp != "DESIGN.md":
                                d_non_doc.add(cp)
                dp_revs = _run_git_bytes(wt_dir, ["rev-list", f"{merge_base}..{diff_base}"])
                if dp_revs.returncode == 0:
                    for rev_ln in dp_revs.stdout.decode("utf-8", errors="replace").splitlines():
                        rev_s = rev_ln.strip()
                        if not rev_s:
                            continue
                        dt = _run_git_bytes(wt_dir, ["diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "-m", "--no-renames", "--ignore-submodules=none", rev_s])
                        if dt.returncode != 0:
                            d_non_doc.add("<diff-tree-error>")
                            break
                        for raw_cp in dt.stdout.split(b"\x00"):
                            if raw_cp:
                                cp = raw_cp.decode("utf-8", errors="surrogateescape")
                                if cp != "DESIGN.md":
                                    d_non_doc.add(cp)
                ls_dm = _run_git_bytes(wt_dir, ["ls-tree", diff_base, "--", "DESIGN.md"])
                dm_ok = True
                if ls_dm.returncode == 0 and ls_dm.stdout.strip():
                    parts = ls_dm.stdout.decode("utf-8", errors="replace").splitlines()[0].split()
                    if len(parts) < 3 or parts[0] not in ("100644", "100755") or parts[1] != "blob":
                        dm_ok = False
                if dp_diff.returncode == 0 and dp_revs.returncode == 0 and not d_non_doc and dm_ok:
                    design_pin_valid = True
            if design_pin_valid:
                pass
            else:
                anc_repo = _run_git_bytes(repo_root, ["merge-base", "--is-ancestor", diff_base, repo_head])
                if anc_repo.returncode != 0:
                    failures.append(f"base_sha is not an ancestor of repo_root HEAD (or verified refs/neon-astra/design/* checkpoint): {base_sha}")
                    return None
                failures.append(f"base_sha ({diff_base}) must match merge-base ({merge_base}) with repo_root HEAD")
                return None
    else:
        diff_base = merge_base

    changed: set[str] = set()
    diff_proc = _run_git_bytes(wt_dir, ["diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", f"{diff_base}..HEAD"])
    if diff_proc.returncode != 0:
        failures.append(f"git diff failed for {diff_base}..HEAD")
        return None
    for raw_item in diff_proc.stdout.split(b"\x00"):
        if raw_item:
            changed.add(raw_item.decode("utf-8", errors="surrogateescape"))

    st_proc = _run_git_bytes(wt_dir, ["status", "--porcelain", "-z", "--untracked-files=all", "--ignore-submodules=none"])
    if st_proc.returncode != 0:
        failures.append("git status failed in worktree")
        return None
    if st_proc.stderr.strip():
        err_msg = st_proc.stderr.decode("utf-8", errors="replace").strip()
        failures.append(f"git status reported unreadable/warning output: {err_msg}")
        return None
    tokens = st_proc.stdout.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        if len(tok) >= 4:
            xy = tok[:2].decode("ascii", errors="replace")
            path1 = tok[3:].decode("utf-8", errors="surrogateescape")
            if path1:
                changed.add(path1)
            if "R" in xy or "C" in xy:
                if i + 1 < len(tokens) and tokens[i + 1]:
                    changed.add(tokens[i + 1].decode("utf-8", errors="surrogateescape"))
                i += 2
                continue
        i += 1
    ls_proc = _run_git_bytes(wt_dir, ["ls-files", "-v", "-z"])
    if ls_proc.returncode != 0:
        failures.append("git ls-files -v failed in worktree")
        return None
    for raw in ls_proc.stdout.split(b"\x00"):
        if len(raw) >= 3 and (chr(raw[0]).islower() or raw[0] == ord("S")):
            flagged = raw[2:].decode("utf-8", errors="surrogateescape")
            failures.append(f"hidden git index flag ({chr(raw[0])}) detected on {flagged}")
            changed.add(flagged)
    return sorted(changed)


def _git_resolve_commit(wt_dir: Path, sha: str, *, require_exact_commit: bool = False) -> str | None:
    """Resolve commit SHA to canonical full hex in live git repo, or None if invalid."""
    if require_exact_commit:
        tproc = _run_git_bytes(wt_dir, ["cat-file", "-t", sha])
        if tproc.returncode != 0 or tproc.stdout.decode("utf-8", errors="replace").strip() != "commit":
            return None
    proc = _run_git_bytes(wt_dir, ["rev-parse", "--verify", f"{sha}^{{commit}}"])
    if proc.returncode != 0:
        return None
    resolved = proc.stdout.decode("utf-8", errors="replace").strip()
    if require_exact_commit and resolved.lower() != sha.lower():
        return None
    return resolved


def compute_route(
    *,
    task_kind: str,
    module_count: int,
    risk: str,
    disjoint: bool = False,
    has_dod: bool = False,
    optimize: bool = False,
    evolve: bool = False,
    interactive_evolve: bool = False,
) -> dict[str, Any]:
    kind = task_kind.strip().lower()
    risk_lvl = risk.strip().lower()
    if kind not in VALID_TASK_KINDS:
        raise ValueError(f"invalid task_kind: {task_kind}")
    if risk_lvl not in VALID_RISKS:
        raise ValueError(f"invalid risk: {risk}")
    if module_count < 1:
        raise ValueError("module_count must be >= 1")

    use_evolve = bool(evolve or interactive_evolve)
    if use_evolve or optimize or kind == "optimization":
        execution_mode = "optimization_loop"
    elif module_count >= 2 and disjoint:
        execution_mode = "ultra"
    elif has_dod and kind not in {"docs", "config"}:
        execution_mode = "persistent"
    else:
        execution_mode = "standard"

    if kind in {"docs", "config"} and execution_mode != "optimization_loop":
        dev_tier = "medium"
    elif kind == "algorithm" and risk_lvl == "high":
        dev_tier = "max"
    elif execution_mode == "persistent":
        dev_tier = "persistent"
    else:
        dev_tier = "high"

    if kind == "algorithm" and risk_lvl == "high":
        r2_tier = "max"
    elif execution_mode == "ultra" and risk_lvl == "high":
        r2_tier = "ultra"
    else:
        r2_tier = "xhigh"

    red_team_required = execution_mode in {"ultra", "optimization_loop"} or risk_lvl == "high"
    return {
        "ok": True,
        "execution_mode": execution_mode,
        "runner_mode": "optimization_loop" if execution_mode == "optimization_loop" else "standard",
        "architect_model": "gemini-4-neon-high",
        "developer_reasoning_tier": dev_tier,
        "runner_codex_tier": "high" if dev_tier == "persistent" else dev_tier,
        "round2_reasoning_tier": r2_tier,
        "runner_review_codex_tier": "max" if r2_tier == "max" else "xhigh",
        "red_team_required": red_team_required,
        "max_optimization_rounds": 3 if execution_mode == "optimization_loop" else None,
        "recommended_formula": "evolve" if use_evolve else None,
        "evolve_mode": ("openevolve-step" if interactive_evolve else "openevolve-run") if use_evolve else None,
        "evolve_profile": ("deep" if (risk_lvl == "high" or kind == "algorithm") else "daily") if use_evolve else None,
        "autopilot_eligible": True,
        "capability_discovery_cmd": "auto-mount-caps --query '<task>' --max-mcp 3",
        "human_pause_triggers": [
            "ambiguous_core_requirement",
            "fix_rounds_exceeded",
            "unapproved_spend_or_external_publish",
            "locked_design_scope_change",
        ],
    }


def validate_capability_discovery(data: dict[str, Any], failures: list[str]) -> None:
    if "capability_discovery" not in data:
        return
    cap = data.get("capability_discovery")
    if not isinstance(cap, dict):
        failures.append("capability_discovery must be an object when provided")
        return
    cnt = cap.get("selected_mcp_count")
    if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 0:
        failures.append("capability_discovery.selected_mcp_count must be a non-negative integer")
    elif cnt > 3:
        failures.append(f"capability_discovery.selected_mcp_count ({cnt}) exceeds max_mcp guardrail (3)")
    if cap.get("secrets_on_disk") is not False:
        failures.append("capability_discovery.secrets_on_disk must be false")


def check_test_ledger(data: dict[str, Any], repo_root: Path | None, failures: list[str],
                      audit_hmac_key_file: Path | None = None, audit_anchor_file: Path | None = None) -> None:
    if "state_db" not in data:
        if audit_hmac_key_file or audit_anchor_file:
            failures.append("audit verification requires --state-db and --run-id")
        if data.get("require_verified_provenance"):
            failures.append("--require-verified-provenance requires --state-db and --run-id")
        return
    db = parse_exact_path_str(data, "state_db", failures)
    run_id = parse_non_empty_str(data, "run_id", failures)
    candidate = parse_optional_non_empty_str(data, "candidate_sha", failures)
    if not db or not run_id:
        return
    try:
        with StateStore(resolve_under_root(repo_root or Path.cwd(), db), read_only=True,
                        hmac_key=load_audit_key(audit_hmac_key_file), audit_anchor_file=audit_anchor_file) as store:
            run_pol_row = store.conn.execute(
                "SELECT policy_json, modules_json FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if not run_pol_row:
                failures.append("ledger has no run for the specified TEST checkpoint")
                return
            if not store.verify_audit_chain(run_id):
                failures.append("LEDGER_TAMPER_DETECTED: audit_events chain or run anchor is invalid")
                return
            row = store.conn.execute(
                """SELECT r.candidate_sha, r.policy_json FROM step_checkpoints c JOIN runs r ON r.run_id=c.run_id
                   WHERE c.run_id=? AND c.stage='TEST' AND c.exit_code=0 AND c.skipped_noop=0
                   AND c.commit_sha=r.candidate_sha""", (run_id,)
            ).fetchone()
    except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
        failures.append(f"cannot verify TEST checkpoint in state_db: {exc}")
        return
    if not row or not row[0] or (candidate and row[0] != candidate):
        failures.append("ledger has no passing TEST checkpoint for the specified run and candidate_sha")

    # Audit stage_provenance in runs.policy_json (always blocks self-review; enforces opt-in strict flags)
    raw_pol = run_pol_row[0] if run_pol_row and run_pol_row[0] else None
    stage_prov: dict[str, Any] = {}
    if isinstance(raw_pol, str) and raw_pol.strip():
        try:
            pol_obj = _strict_json_loads(raw_pol)
            if isinstance(pol_obj, dict) and isinstance(pol_obj.get("stage_provenance"), dict):
                stage_prov = pol_obj["stage_provenance"]
        except ValueError as exc:
            failures.append(f"cannot parse policy_json in state_db: {exc}")
            return
    modules = _strict_json_loads(run_pol_row["modules_json"])
    if not isinstance(modules, list) or not modules or not all(isinstance(m, str) and m for m in modules):
        failures.append("invalid modules_json in state_db")
        return
    dev_provs = builder_provenances(modules, stage_prov)
    rev_prov = stage_prov.get("REVIEW") if isinstance(stage_prov.get("REVIEW"), dict) else {"model": None, "session_id": None, "trust": "none"}
    data["_ledger_provenance"] = {
        "reviewer": rev_prov,
        "builders": dev_provs,
    }
    ok_indep, indep_reason = check_reviewer_independence(
        dev_provs,
        rev_prov,
        require_distinct=bool(data.get("require_distinct_reviewer")),
        require_verified=bool(data.get("require_verified_provenance")),
    )
    if not ok_indep:
        failures.append(f"ledger provenance check failed: {indep_reason}")


def validate_design(data: dict[str, Any], repo_root: Path | None = None, **audit_options) -> list[str]:
    failures: list[str] = []
    check_stage_match(data, "design", failures)
    check_test_ledger(data, repo_root, failures, **audit_options)
    arch = _canonical_model_id(parse_non_empty_str(data, "architect_model", failures))
    rev = _canonical_model_id(parse_non_empty_str(data, "design_reviewer_model", failures))
    if arch and rev and arch == rev:
        failures.append("architect_model and design_reviewer_model must be distinct")
    check_reasoning_tier(data, "reviewer_reasoning_tier", DESIGN_REVIEW_TIERS, failures)
    doc_path = parse_exact_path_str(data, "design_doc_path", failures)
    if doc_path and repo_root is not None:
        resolved = resolve_under_root(repo_root, doc_path)
        if not resolved.is_file() or resolved.stat().st_size == 0:
            failures.append(f"design_doc_path missing or empty on disk: {doc_path}")
    if data.get("design_review_verdict") != "APPROVED":
        failures.append("design_review_verdict must be APPROVED")
    open_blockers = parse_non_negative_int(data, "open_blockers", failures)
    if open_blockers is not None and open_blockers != 0:
        failures.append("open_blockers must be 0 before locking design")
    if data.get("requirements_locked") is not True:
        failures.append("requirements_locked must be true")
    validate_capability_discovery(data, failures)
    return failures


def _validate_path_list(items: Any, label: str, failures: list[str]) -> list[str] | None:
    if not isinstance(items, list) or not items:
        failures.append(f"{label} must be a non-empty list of file path strings")
        return None
    valid_items: list[str] = []
    ok = True
    for i_idx, item in enumerate(items):
        v = _validate_path_value(item, f"{label}[{i_idx}]", failures)
        if not v:
            ok = False
        else:
            valid_items.append(v)
    return valid_items if ok else None


def _check_peer_worktrees(data, repo_root, wt_raw, wt_norm, exec_mode, base_sha, allowed_exact, seen_actual_files, failures):
    peers = data.get("peer_worktrees")
    if exec_mode == "ultra" and peers is None:
        failures.append("ultra execution_mode requires a non-empty peer_worktrees list to verify disjointness")
    elif peers is not None:
        if not isinstance(peers, list) or (exec_mode == "ultra" and len(peers) == 0):
            failures.append("peer_worktrees must be a non-empty list of peer worktree descriptors")
        else:
            try:
                primary_key = (
                    resolve_under_root(repo_root, wt_raw).resolve().as_posix()
                    if (repo_root is not None and wt_raw)
                    else wt_norm
                )
            except (OSError, RuntimeError) as exc:
                failures.append(f"cannot resolve worktree_path ({wt_raw}): {exc}")
                primary_key = ""
            seen_paths = {primary_key} if primary_key else set()
            seen_files = set(allowed_exact)
            for idx, peer in enumerate(peers):
                if not isinstance(peer, dict):
                    failures.append(f"peer_worktrees[{idx}] must be an object")
                    continue
                p_wt_raw = _validate_path_value(peer.get("worktree_path"), f"peer_worktrees[{idx}].worktree_path", failures)
                p_wt_dir: Path | None = None
                if p_wt_raw:
                    try:
                        p_key = (
                            resolve_under_root(repo_root, p_wt_raw).resolve().as_posix()
                            if repo_root is not None
                            else normalize_git_path(p_wt_raw)
                        )
                    except (OSError, RuntimeError) as exc:
                        failures.append(f"cannot resolve peer_worktrees[{idx}].worktree_path ({p_wt_raw}): {exc}")
                        continue
                    wt_overlap = _path_overlaps(seen_paths, {p_key})
                    if wt_overlap:
                        failures.append(f"parallel worktree path collision or nesting detected: {p_wt_raw}")
                    else:
                        seen_paths.add(p_key)
                    if repo_root is not None:
                        p_wt_dir = check_worktree_dir(repo_root, p_wt_raw, failures)
                p_files_clean = _validate_path_list(peer.get("allowed_files"), f"peer_worktrees[{idx}].allowed_files", failures)
                p_set: set[str] = set()
                if p_files_clean is not None:
                    p_set = {normalize_git_path(item) for item in p_files_clean}
                    overlap = _path_overlaps(seen_files, p_set)
                    if overlap:
                        failures.append(
                            f"parallel worktree allowed_files overlap detected: {', '.join(overlap)}"
                        )
                    seen_files |= p_set
                if repo_root is not None and p_wt_dir is not None:
                    p_base_sha = parse_optional_non_empty_str(peer, "base_sha", failures) or base_sha
                    p_git_files = _git_changed_files(repo_root, p_wt_dir, p_base_sha, failures)
                    if p_git_files is not None:
                        p_actual_norm = {normalize_git_path(f) for f in p_git_files}
                        if p_set:
                            p_out = sorted(
                                _display_git_path(f) for f in p_git_files if normalize_git_path(f) not in p_set
                            )
                            if p_out:
                                failures.append(
                                    f"peer_worktrees[{idx}] git diff scope creep outside allowed_files: {', '.join(p_out)}"
                                )
                        actual_overlap = _path_overlaps(seen_actual_files, p_actual_norm)
                        if actual_overlap:
                            failures.append(
                                f"peer_worktrees[{idx}] actual modified files overlap detected: {', '.join(_display_git_path(x) for x in actual_overlap)}"
                            )
                        seen_actual_files |= p_actual_norm


def validate_module(data: dict[str, Any], repo_root: Path | None = None, **audit_options) -> list[str]:
    failures: list[str] = []
    check_stage_match(data, "module", failures)
    check_test_ledger(data, repo_root, failures, **audit_options)
    parse_non_empty_str(data, "module_name", failures)

    if "execution_mode" in data:
        raw_mode = data["execution_mode"]
        if not isinstance(raw_mode, str) or raw_mode.strip().lower() not in VALID_EXECUTION_MODES:
            failures.append(f"execution_mode '{raw_mode}' must be one of {sorted(VALID_EXECUTION_MODES)}")
            exec_mode = "standard"
        else:
            exec_mode = raw_mode.strip().lower()
    else:
        exec_mode = "standard"

    dev_tier = check_reasoning_tier(data, "developer_reasoning_tier", VALID_REASONING_TIERS, failures)
    if data.get("worktree_isolated") is not True:
        failures.append("worktree_isolated must be true")
    wt_raw = parse_exact_path_str(data, "worktree_path", failures)
    wt_norm = normalize_git_path(wt_raw)
    dev = _canonical_model_id(parse_non_empty_str(data, "developer_model", failures))
    acc = _canonical_model_id(parse_non_empty_str(data, "module_acceptor_model", failures))
    if dev and acc and dev == acc:
        failures.append("developer_model must not self-approve module")

    allowed_raw = data.get("allowed_files")
    modified_raw = data.get("modified_files")

    allowed_clean = _validate_path_list(allowed_raw, "allowed_files", failures)
    if allowed_clean is None:
        allowed_norm: set[str] = set()
        allowed_exact: set[str] = set()
    else:
        allowed_norm = {normalize_rel_path(item) for item in allowed_clean}
        allowed_exact = {normalize_git_path(item) for item in allowed_clean}

    modified_clean = _validate_path_list(modified_raw, "modified_files", failures)
    modified = modified_clean if modified_clean is not None else []

    out_of_scope = sorted(f for f in modified if normalize_git_path(f) not in allowed_exact)
    if out_of_scope:
        failures.append(f"scope creep detected outside allowed_files: {', '.join(out_of_scope)}")

    parse_non_empty_str(data, "test_command", failures)
    test_exit = parse_non_negative_int(data, "test_exit_code", failures)
    if test_exit is not None and test_exit != 0:
        failures.append("test_exit_code must be 0")
    skipped = parse_non_negative_int(data, "skipped_tests", failures)
    if skipped is not None and skipped != 0:
        failures.append("skipped_tests must be 0 (never skip tests to pass)")
    parse_non_empty_str(data, "evidence_output", failures)

    if exec_mode == "persistent" or dev_tier == "persistent":
        criteria = data.get("completion_criteria")
        if not isinstance(criteria, list) or not criteria or not all(isinstance(c, str) and c.strip() for c in criteria):
            failures.append("persistent mode requires a non-empty completion_criteria list of non-empty strings")
        if data.get("independent_quality_audit_passed") is not True:
            failures.append("persistent mode requires independent_quality_audit_passed == true")
        if data.get("no_unapproved_spend_or_publish") is not True:
            failures.append("persistent mode requires no_unapproved_spend_or_publish == true")

    base_sha = parse_optional_non_empty_str(data, "base_sha", failures) or None
    seen_actual_files: set[str] = set()
    if repo_root is not None and wt_raw:
        wt_dir = check_worktree_dir(repo_root, wt_raw, failures)
        if wt_dir is not None:
            git_files = _git_changed_files(repo_root, wt_dir, base_sha, failures)
            if git_files is not None:
                if not git_files:
                    failures.append("no actual git changes detected in worktree")
                git_out_of_scope = sorted(
                    _display_git_path(f) for f in git_files if normalize_git_path(f) not in allowed_exact
                )
                if git_out_of_scope:
                    failures.append(f"git diff scope creep outside allowed_files: {', '.join(git_out_of_scope)}")
                actual_set = {normalize_git_path(f) for f in git_files}
                if modified_clean is not None:
                    declared_set = {normalize_git_path(f) for f in modified_clean}
                    if declared_set != actual_set:
                        missing_decl = sorted(_display_git_path(f) for f in actual_set - declared_set)
                        extra_decl = sorted(_display_git_path(f) for f in declared_set - actual_set)
                        parts = []
                        if missing_decl:
                            parts.append(f"undeclared actual changes: {', '.join(missing_decl)}")
                        if extra_decl:
                            parts.append(f"declared but unchanged: {', '.join(extra_decl)}")
                        failures.append(f"modified_files does not match actual git changes ({'; '.join(parts)})")
                seen_actual_files |= actual_set

    _check_peer_worktrees(
        data, repo_root, wt_raw, wt_norm, exec_mode, base_sha, allowed_exact, seen_actual_files, failures,
    )
    validate_capability_discovery(data, failures)
    return failures


def validate_optimization(data: dict[str, Any], repo_root: Path | None = None, **audit_options) -> list[str]:
    failures: list[str] = []
    check_stage_match(data, "optimization", failures)
    check_test_ledger(data, repo_root, failures, **audit_options)
    validate_capability_discovery(data, failures)
    if data.get("worktree_isolated") is not True:
        failures.append("worktree_isolated must be true")
    wt_raw = parse_exact_path_str(data, "worktree_path", failures)
    if data.get("baseline_recorded") is not True:
        failures.append("baseline_recorded must be true before optimizing")
    base_exit = parse_non_negative_int(data, "baseline_test_exit_code", failures)
    if base_exit is not None and base_exit != 0:
        failures.append("baseline_test_exit_code must be 0")

    rounds = parse_non_negative_int(data, "rounds_completed", failures)
    max_rounds = parse_non_negative_int(data, "max_rounds", failures, required=True)
    if max_rounds is not None and max_rounds != 3:
        failures.append("max_rounds must be 3 for the 3-round optimization loop")
    if rounds is not None:
        if rounds < 1:
            failures.append("rounds_completed must be >= 1")
        if max_rounds is not None and rounds > max_rounds:
            failures.append(f"rounds_completed ({rounds}) exceeds max_rounds ({max_rounds}); auto-stop violated")
    if data.get("auto_stopped") is not True:
        failures.append("auto_stopped must be true (no infinite iteration)")

    commits = data.get("round_commits")
    _HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
    def _valid_commit_id(val: Any) -> bool:
        return isinstance(val, str) and bool(_HEX_SHA_RE.fullmatch(val))

    if not isinstance(commits, list) or not all(_valid_commit_id(c) for c in commits):
        failures.append("round_commits must be a list of full 40-char (or 64-char) hex commit SHAs")
    else:
        if rounds is not None and len(commits) != rounds:
            failures.append(f"round_commits count ({len(commits)}) must match rounds_completed ({rounds})")
        if len({c.lower() for c in commits}) != len(commits):
            failures.append("round_commits must contain distinct commits per round")

    dev = _canonical_model_id(parse_non_empty_str(data, "round1_2_developer_model", failures))
    r3 = _canonical_model_id(parse_non_empty_str(data, "round3_reviewer_model", failures))
    r3_tier = check_reasoning_tier(data, "round3_reasoning_tier", SENIOR_REVIEW_TIERS, failures)
    dev_sid = parse_optional_non_empty_str(data, "developer_session_id", failures)
    r3_sid = parse_optional_non_empty_str(data, "round3_session_id", failures)
    independent_r3_session = bool(dev_sid and r3_sid and dev_sid != r3_sid and r3_tier in SAME_MODEL_OPT_REVIEW_TIERS)
    if dev and r3 and dev == r3 and not independent_r3_session:
        failures.append("round3_reviewer_model must differ from round1_2_developer_model (or provide distinct round3_session_id + senior round3_reasoning_tier)")

    deleted = parse_non_negative_int(data, "tests_deleted", failures)
    if deleted is not None and deleted != 0:
        failures.append("tests_deleted must be 0 (never delete tests to pass)")
    skipped = parse_non_negative_int(data, "skipped_tests", failures)
    if skipped is not None and skipped != 0:
        failures.append("skipped_tests must be 0")
    final_exit = parse_non_negative_int(data, "final_test_exit_code", failures)
    if final_exit is not None and final_exit != 0:
        failures.append("final_test_exit_code must be 0")

    if "ui_changed" in data and not isinstance(data["ui_changed"], bool):
        failures.append(f"ui_changed must be a boolean (got {type(data['ui_changed']).__name__})")
    elif data.get("ui_changed") is True:
        browser_exit = parse_non_negative_int(data, "browser_test_exit_code", failures)
        if browser_exit is not None and browser_exit != 0:
            failures.append("browser_test_exit_code must be 0 when ui_changed is true")

    if data.get("report_sections_complete") is not True:
        failures.append("report_sections_complete must be true (7-point report required)")
    report_path = parse_exact_path_str(data, "report_path", failures)

    base_sha = parse_optional_non_empty_str(data, "base_sha", failures) or None
    if repo_root is not None:
        wt_dir = check_worktree_dir(repo_root, wt_raw, failures) if wt_raw else None
        if wt_dir is not None and isinstance(commits, list):
            canonical: list[str] = []
            for sha in commits:
                if isinstance(sha, str) and sha.strip():
                    resolved_sha = _git_resolve_commit(wt_dir, sha.strip(), require_exact_commit=True)
                    if resolved_sha is None:
                        failures.append(f"round_commit not found in git history: {sha}")
                    else:
                        canonical.append(resolved_sha)
            if len(set(canonical)) != len(canonical):
                failures.append("round_commits contains duplicate commits after SHA canonicalization")
            for idx in range(len(canonical) - 1):
                anc = _run_git_bytes(wt_dir, ["merge-base", "--is-ancestor", canonical[idx], canonical[idx + 1]])
                if anc.returncode != 0:
                    failures.append(f"round_commits not in chronological ancestry order: {canonical[idx]} -> {canonical[idx + 1]}")
            if canonical:
                head_anc = _run_git_bytes(wt_dir, ["merge-base", "--is-ancestor", canonical[-1], "HEAD"])
                if head_anc.returncode != 0:
                    failures.append(f"final round_commit {canonical[-1]} is not an ancestor of worktree HEAD")
                base_ref: str | None = None
                repo_head = _git_resolve_commit(repo_root, "HEAD")
                merge_base: str | None = None
                if repo_head is None:
                    failures.append("cannot resolve repo_root HEAD")
                else:
                    mb = _run_git_bytes(wt_dir, ["merge-base", repo_head, "HEAD"])
                    if mb.returncode != 0:
                        failures.append("cannot determine merge-base between repo_root HEAD and worktree HEAD")
                    else:
                        merge_base = mb.stdout.decode("utf-8", errors="replace").strip()
                if base_sha is not None:
                    resolved_base = _git_resolve_commit(wt_dir, base_sha)
                    if resolved_base is None:
                        failures.append(f"invalid base_sha commit in worktree: {base_sha}")
                    elif merge_base is not None:
                        anc_wt = _run_git_bytes(wt_dir, ["merge-base", "--is-ancestor", resolved_base, "HEAD"])
                        anc_repo = _run_git_bytes(repo_root, ["merge-base", "--is-ancestor", resolved_base, repo_head]) if repo_head else None
                        if anc_wt.returncode != 0:
                            failures.append(f"base_sha is not an ancestor of worktree HEAD: {base_sha}")
                        elif anc_repo is not None and anc_repo.returncode != 0:
                            failures.append(f"base_sha is not an ancestor of repo_root HEAD: {base_sha}")
                        elif resolved_base != merge_base:
                            failures.append(f"base_sha ({resolved_base}) must match merge-base ({merge_base}) with repo_root HEAD")
                        else:
                            base_ref = resolved_base
                else:
                    base_ref = merge_base
                if base_ref is not None:
                    if canonical[0] == base_ref:
                        failures.append(f"first round_commit {canonical[0]} must be strictly after base commit {base_ref}")
                    else:
                        b2c = _run_git_bytes(wt_dir, ["merge-base", "--is-ancestor", base_ref, canonical[0]])
                        c2b = _run_git_bytes(wt_dir, ["merge-base", "--is-ancestor", canonical[0], base_ref])
                        if b2c.returncode != 0 or c2b.returncode == 0:
                            failures.append(
                                f"first round_commit {canonical[0]} must be a strict descendant of base commit {base_ref}"
                            )
        if report_path:
            resolved = resolve_under_root(wt_dir or repo_root, report_path)
            if not resolved.is_file() or resolved.stat().st_size == 0:
                failures.append(f"report_path missing or empty on disk: {report_path}")
    return failures


_TIER_TOKEN_RE = r"(?:light|low|med|medium|high|xhigh|extra[\s\-_]?high|max|ultra|persistent)"
_MODEL_TIER_SUFFIX_RE = re.compile(
    rf"(?:[\s\-_/@:]+{_TIER_TOKEN_RE}|\s*\(\s*{_TIER_TOKEN_RE}\s*\)|\s*\[\s*{_TIER_TOKEN_RE}\s*\])$",
    re.IGNORECASE,
)


def _canonical_model_id(raw: str) -> str:
    s = raw.strip().lower()
    while True:
        nxt = _MODEL_TIER_SUFFIX_RE.sub("", s).strip()
        if nxt == s or not nxt:
            return s
        s = nxt


def validate_release(data: dict[str, Any], repo_root: Path | None = None, **audit_options) -> list[str]:
    failures: list[str] = []
    check_stage_match(data, "release", failures)
    check_test_ledger(data, repo_root, failures, **audit_options)
    dev = _canonical_model_id(parse_non_empty_str(data, "developer_model", failures))
    r1 = _canonical_model_id(parse_non_empty_str(data, "round1_acceptor_model", failures))
    r2 = _canonical_model_id(parse_non_empty_str(data, "round2_reviewer_model", failures))
    r2_tier = check_reasoning_tier(data, "round2_reasoning_tier", SENIOR_REVIEW_TIERS, failures)
    dev_sid = parse_optional_non_empty_str(data, "developer_session_id", failures)
    r2_sid = parse_optional_non_empty_str(data, "round2_session_id", failures)
    independent_r2_session = bool(dev_sid and r2_sid and dev_sid != r2_sid and r2_tier in SAME_MODEL_REVIEW_TIERS)
    if dev and r1 and dev == r1:
        failures.append("round1_acceptor_model must differ from developer_model")
    if dev and r2 and dev == r2 and not independent_r2_session:
        failures.append("round2_reviewer_model must differ from developer_model (or provide distinct round2_session_id + senior round2_reasoning_tier)")
    if r1 and r2 and r1 == r2:
        failures.append("round1_acceptor_model and round2_reviewer_model must be distinct for dual acceptance")
    if data.get("round1_verdict") != "PASS":
        failures.append("round1_verdict must be PASS")
    if data.get("round2_verdict") != "PASS":
        failures.append("round2_verdict must be PASS")
    check_optional_true_bool(data, "red_team_checked", failures)
    check_optional_true_bool(data, "retro_pruned_temporary_rules", failures)
    test_exit = parse_non_negative_int(data, "test_exit_code", failures)
    if test_exit is not None and test_exit != 0:
        failures.append("test_exit_code must be 0")
    skipped = parse_non_negative_int(data, "skipped_tests", failures)
    if skipped is not None and skipped != 0:
        failures.append("skipped_tests must be 0")
    deploy_exit = parse_non_negative_int(data, "deploy_check_exit_code", failures)
    if deploy_exit is not None and deploy_exit != 0:
        failures.append("deploy_check_exit_code must be 0")
    blockers = parse_non_negative_int(data, "unresolved_blockers", failures)
    if blockers is not None and blockers != 0:
        failures.append("unresolved_blockers must be 0")
    red_team_risks = parse_non_negative_int(data, "red_team_open_risks", failures, required=False, default=0)
    if red_team_risks is not None and red_team_risks != 0:
        failures.append("red_team_open_risks must be 0 before release")
    contradictions = parse_non_negative_int(
        data, "cross_report_contradictions_unresolved", failures, required=False, default=0
    )
    if contradictions is not None and contradictions != 0:
        failures.append("cross_report_contradictions_unresolved must be 0 before release")
    rounds = parse_non_negative_int(data, "fix_rounds_used", failures)
    max_rounds = parse_non_negative_int(data, "max_fix_rounds", failures, required=False, default=3)
    if max_rounds is not None and max_rounds > 3:
        failures.append(f"max_fix_rounds ({max_rounds}) exceeds hard escalation cap of 3")
    if rounds is not None and max_rounds is not None and rounds > min(max_rounds, 3):
        failures.append(f"fix_rounds_used ({rounds}) exceeds max_fix_rounds ({min(max_rounds, 3)}); escalate to user")
    parse_non_empty_str(data, "release_tag", failures)
    notes_path = parse_exact_path_str(data, "release_notes_path", failures)
    validate_capability_discovery(data, failures)
    if notes_path and repo_root is not None:
        resolved = resolve_under_root(repo_root, notes_path)
        if not resolved.is_file() or resolved.stat().st_size == 0:
            failures.append(f"release_notes_path missing or empty on disk: {notes_path}")
    return failures


VALIDATORS = {
    "design": validate_design,
    "module": validate_module,
    "optimization": validate_optimization,
    "release": validate_release,
}


def _design_cases() -> list[tuple]:
    return [
        (
            "design_pass",
            "design",
            {
                "stage": "design",
                "architect_model": "gemini-4-neon-high",
                "design_reviewer_model": "gpt-6.3-astra-high",
                "reviewer_reasoning_tier": "high",
                "design_doc_path": "docs/DESIGN.md",
                "design_review_verdict": "APPROVED",
                "open_blockers": 0,
                "requirements_locked": True,
            },
            True,
        ),
        (
            "design_self_review_fail",
            "design",
            {
                "stage": "design",
                "architect_model": "gemini-4-neon-high",
                "design_reviewer_model": "gemini-4-neon-high",
                "design_doc_path": "docs/DESIGN.md",
                "design_review_verdict": "APPROVED",
                "open_blockers": 0,
                "requirements_locked": True,
            },
            False,
        ),
        (
            "design_low_tier_fail",
            "design",
            {
                "stage": "design",
                "architect_model": "gemini-4-neon-high",
                "design_reviewer_model": "gpt-6.3-astra-light",
                "reviewer_reasoning_tier": "light",
                "design_doc_path": "docs/DESIGN.md",
                "design_review_verdict": "APPROVED",
                "open_blockers": 0,
                "requirements_locked": True,
            },
            False,
        ),
        (
            "design_capability_bloat_fail",
            "design",
            {
                "stage": "design",
                "architect_model": "gemini-4-neon-high",
                "design_reviewer_model": "gpt-6.3-astra-high",
                "reviewer_reasoning_tier": "high",
                "design_doc_path": "docs/DESIGN.md",
                "design_review_verdict": "APPROVED",
                "open_blockers": 0,
                "requirements_locked": True,
                "capability_discovery": {
                    "selected_mcp_count": 5,
                    "secrets_on_disk": True,
                },
            },
            False,
        ),
    ]


def _module_cases() -> list[tuple]:
    return [
        (
            "module_pass",
            "module",
            {
                "stage": "module",
                "module_name": "billing-api",
                "worktree_isolated": True,
                "worktree_path": "../wt-billing-api",
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["src/billing.py", "tests/test_billing.py"],
                "modified_files": ["./src/billing.py", "tests/test_billing.py"],
                "test_command": "pytest tests/test_billing.py",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "8 passed in 0.22s",
            },
            True,
        ),
        (
            "module_null_string_bypass_fail",
            "module",
            {
                "stage": "module",
                "module_name": None,
                "worktree_isolated": True,
                "worktree_path": None,
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": None,
                "allowed_files": ["src/billing.py"],
                "modified_files": ["src/billing.py"],
                "test_command": None,
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": None,
            },
            False,
        ),
        (
            "module_persistent_pass",
            "module",
            {
                "stage": "module",
                "module_name": "billing-api",
                "execution_mode": "persistent",
                "developer_reasoning_tier": "persistent",
                "worktree_isolated": True,
                "worktree_path": "../wt-billing-api",
                "developer_model": "gpt-6.3-astra-persistent",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["src/billing.py"],
                "modified_files": ["src/billing.py"],
                "test_command": "pytest tests/test_billing.py",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "8 passed",
                "completion_criteria": ["All endpoints return 200", "pytest exits 0"],
                "independent_quality_audit_passed": True,
                "no_unapproved_spend_or_publish": True,
            },
            True,
        ),
        (
            "module_persistent_missing_dod_fail",
            "module",
            {
                "stage": "module",
                "module_name": "billing-api",
                "execution_mode": "persistent",
                "worktree_isolated": True,
                "worktree_path": "../wt-billing-api",
                "developer_model": "gpt-6.3-astra-persistent",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["src/billing.py"],
                "modified_files": ["src/billing.py"],
                "test_command": "pytest tests/test_billing.py",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "8 passed",
            },
            False,
        ),
    ]


def _module_boundary_cases() -> list[tuple]:
    return [
        (
            "module_ultra_missing_peers_fail",
            "module",
            {
                "stage": "module",
                "module_name": "billing-api",
                "execution_mode": "ultra",
                "worktree_isolated": True,
                "worktree_path": "../wt-billing-api",
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["src/billing.py"],
                "modified_files": ["src/billing.py"],
                "test_command": "pytest tests/test_billing.py",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "8 passed",
            },
            False,
        ),
        (
            "module_normalized_path_overlap_fail",
            "module",
            {
                "stage": "module",
                "module_name": "billing-api",
                "execution_mode": "ultra",
                "worktree_isolated": True,
                "worktree_path": "../wt-billing",
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["./src/shared.py"],
                "modified_files": ["src/shared.py"],
                "test_command": "pytest",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "8 passed",
                "peer_worktrees": [
                    {"worktree_path": "../wt-orders/", "allowed_files": ["src/shared.py"]}
                ],
            },
            False,
        ),
        (
            "module_scope_creep_fail",
            "module",
            {
                "stage": "module",
                "module_name": "billing-api",
                "worktree_isolated": True,
                "worktree_path": "../wt-billing-api",
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["src/billing.py"],
                "modified_files": ["src/billing.py", "src/unrelated_auth.py"],
                "test_command": "pytest tests/test_billing.py",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "8 passed",
            },
            False,
        ),
        (
            "module_bool_as_int_fail",
            "module",
            {
                "stage": "module",
                "module_name": "billing-api",
                "worktree_isolated": True,
                "worktree_path": "../wt-billing-api",
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["src/billing.py"],
                "modified_files": ["src/billing.py"],
                "test_command": "pytest",
                "test_exit_code": False,
                "skipped_tests": False,
                "evidence_output": "8 passed",
            },
            False,
        ),
    ]


def _optimization_cases() -> list[tuple]:
    return [
        (
            "optimization_loop_pass",
            "optimization",
            {
                "stage": "optimization",
                "worktree_isolated": True,
                "worktree_path": "../wt-opt-loop",
                "baseline_recorded": True,
                "baseline_test_exit_code": 0,
                "rounds_completed": 3,
                "max_rounds": 3,
                "auto_stopped": True,
                "round_commits": ["1111111111111111111111111111111111111111", "2222222222222222222222222222222222222222", "3333333333333333333333333333333333333333"],
                "round1_2_developer_model": "gpt-6.3-astra-high",
                "round3_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-opt-dev",
                "round3_session_id": "sess-opt-r3",
                "round3_reasoning_tier": "xhigh",
                "tests_deleted": 0,
                "skipped_tests": 0,
                "final_test_exit_code": 0,
                "ui_changed": True,
                "browser_test_exit_code": 0,
                "report_sections_complete": True,
                "report_path": "OPTIMIZATION_REPORT.md",
            },
            True,
        ),
        (
            "optimization_loop_no_baseline_fail",
            "optimization",
            {
                "stage": "optimization",
                "worktree_isolated": True,
                "worktree_path": "../wt-opt-loop",
                "baseline_recorded": False,
                "baseline_test_exit_code": 0,
                "rounds_completed": 3,
                "max_rounds": 3,
                "auto_stopped": True,
                "round_commits": ["1111111111111111111111111111111111111111", "2222222222222222222222222222222222222222", "3333333333333333333333333333333333333333"],
                "round1_2_developer_model": "gpt-6.3-astra-high",
                "round3_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-opt-dev",
                "round3_session_id": "sess-opt-r3",
                "tests_deleted": 0,
                "skipped_tests": 0,
                "final_test_exit_code": 0,
                "report_sections_complete": True,
                "report_path": "OPTIMIZATION_REPORT.md",
            },
            False,
        ),
        (
            "optimization_loop_over_3_rounds_fail",
            "optimization",
            {
                "stage": "optimization",
                "worktree_isolated": True,
                "worktree_path": "../wt-opt-loop",
                "baseline_recorded": True,
                "baseline_test_exit_code": 0,
                "rounds_completed": 4,
                "max_rounds": 3,
                "auto_stopped": True,
                "round_commits": ["1111111111111111111111111111111111111111", "2222222222222222222222222222222222222222", "3333333333333333333333333333333333333333", "4444444444444444444444444444444444444444"],
                "round1_2_developer_model": "gpt-6.3-astra-high",
                "round3_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-opt-dev",
                "round3_session_id": "sess-opt-r3",
                "tests_deleted": 0,
                "skipped_tests": 0,
                "final_test_exit_code": 0,
                "report_sections_complete": True,
                "report_path": "OPTIMIZATION_REPORT.md",
            },
            False,
        ),
        (
            "optimization_loop_ui_no_browser_test_fail",
            "optimization",
            {
                "stage": "optimization",
                "worktree_isolated": True,
                "worktree_path": "../wt-opt-loop",
                "baseline_recorded": True,
                "baseline_test_exit_code": 0,
                "rounds_completed": 3,
                "max_rounds": 3,
                "auto_stopped": True,
                "round_commits": ["1111111111111111111111111111111111111111", "2222222222222222222222222222222222222222", "3333333333333333333333333333333333333333"],
                "round1_2_developer_model": "gpt-6.3-astra-high",
                "round3_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-opt-dev",
                "round3_session_id": "sess-opt-r3",
                "tests_deleted": 0,
                "skipped_tests": 0,
                "final_test_exit_code": 0,
                "ui_changed": True,
                "report_sections_complete": True,
                "report_path": "OPTIMIZATION_REPORT.md",
            },
            False,
        ),
    ]


def _release_cases() -> list[tuple]:
    return [
        (
            "release_pass",
            "release",
            {
                "stage": "release",
                "developer_model": "gpt-6.3-astra-high",
                "round1_acceptor_model": "gemini-4-neon-high",
                "round1_verdict": "PASS",
                "round2_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-rel-dev",
                "round2_session_id": "sess-rel-r2",
                "round2_reasoning_tier": "xhigh",
                "round2_verdict": "PASS",
                "red_team_checked": True,
                "red_team_open_risks": 0,
                "cross_report_contradictions_unresolved": 0,
                "retro_pruned_temporary_rules": True,
                "test_exit_code": 0,
                "skipped_tests": 0,
                "deploy_check_exit_code": 0,
                "unresolved_blockers": 0,
                "fix_rounds_used": 1,
                "max_fix_rounds": 3,
                "release_tag": "v2.3.0",
                "release_notes_path": "RELEASE_NOTES.md",
            },
            True,
        ),
        (
            "release_explicit_null_optional_int_fail",
            "release",
            {
                "stage": "release",
                "developer_model": "gpt-6.3-astra-high",
                "round1_acceptor_model": "gemini-4-neon-high",
                "round1_verdict": "PASS",
                "round2_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-rel-dev",
                "round2_session_id": "sess-rel-r2",
                "round2_verdict": "PASS",
                "red_team_open_risks": None,
                "test_exit_code": 0,
                "skipped_tests": 0,
                "deploy_check_exit_code": 0,
                "unresolved_blockers": 0,
                "release_tag": "v2.3.0",
                "release_notes_path": "RELEASE_NOTES.md",
            },
            False,
        ),
        (
            "release_circuit_breaker_fail",
            "release",
            {
                "stage": "release",
                "developer_model": "gpt-6.3-astra-high",
                "round1_acceptor_model": "gemini-4-neon-high",
                "round1_verdict": "PASS",
                "round2_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-rel-dev",
                "round2_session_id": "sess-rel-r2",
                "round2_verdict": "PASS",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "deploy_check_exit_code": 0,
                "unresolved_blockers": 0,
                "fix_rounds_used": 4,
                "max_fix_rounds": 3,
                "release_tag": "v2.3.0",
                "release_notes_path": "RELEASE_NOTES.md",
            },
            False,
        ),
        (
            "release_null_session_id_bypass_fail",
            "release",
            {
                "stage": "release",
                "developer_model": "gpt-6.3-astra",
                "developer_session_id": None,
                "round1_acceptor_model": "gemini-4-neon-high",
                "round1_verdict": "PASS",
                "round2_reviewer_model": "gpt-6.3-astra",
                "round2_session_id": "sess-r2",
                "round2_reasoning_tier": "xhigh",
                "round2_verdict": "PASS",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "deploy_check_exit_code": 0,
                "unresolved_blockers": 0,
                "release_tag": "v3.3.0",
                "release_notes_path": "RELEASE_NOTES.md",
            },
            False,
        ),
    ]


def _policy_limit_cases() -> list[tuple]:
    return [
        (
            "module_capability_bloat_fail",
            "module",
            {
                "stage": "module",
                "module_name": "billing-api",
                "worktree_isolated": True,
                "worktree_path": "../wt-billing-api",
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["src/billing.py"],
                "modified_files": ["src/billing.py"],
                "test_command": "pytest",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "8 passed",
                "capability_discovery": {
                    "selected_mcp_count": 4,
                    "secrets_on_disk": True,
                },
            },
            False,
        ),
        (
            "release_max_fix_rounds_over_cap_fail",
            "release",
            {
                "stage": "release",
                "developer_model": "gpt-6.3-astra-high",
                "round1_acceptor_model": "gemini-4-neon-high",
                "round1_verdict": "PASS",
                "round2_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-dev-cap",
                "round2_session_id": "sess-r2-cap",
                "round2_reasoning_tier": "xhigh",
                "round2_verdict": "PASS",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "deploy_check_exit_code": 0,
                "unresolved_blockers": 0,
                "fix_rounds_used": 4,
                "max_fix_rounds": 4,
                "release_tag": "v3.18.0",
                "release_notes_path": "RELEASE_NOTES.md",
            },
            False,
        ),
        (
            "release_parenthesized_tier_self_review_fail",
            "release",
            {
                "stage": "release",
                "developer_model": "gpt-6.3-astra-high",
                "round1_acceptor_model": "gemini-4-neon (High)",
                "round1_verdict": "PASS",
                "round2_reviewer_model": "gpt-6.3-astra (xhigh)",
                "round2_reasoning_tier": "xhigh",
                "round2_verdict": "PASS",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "deploy_check_exit_code": 0,
                "unresolved_blockers": 0,
                "fix_rounds_used": 1,
                "release_tag": "v3.18.0",
                "release_notes_path": "RELEASE_NOTES.md",
            },
            False,
        ),
    ]


def _source_args(parser):
    parser.add_argument("--core-root", type=Path)
    parser.add_argument("--tool-library-dir", "--tool-library-root", dest="tool_library_root", type=Path)
    return parser.parse_args()


def run_self_test(core_root=None, tool_library_root=None) -> dict[str, Any]:
    cases = [
        *_design_cases(), *_module_cases(), *_module_boundary_cases(),
        *_optimization_cases(), *_release_cases(), *_policy_limit_cases(),
    ]
    results = []
    all_ok = True
    for name, stage, payload, expected_ok in cases:
        failures = VALIDATORS[stage](payload)
        actual_ok = len(failures) == 0
        passed = actual_ok == expected_ok
        if not passed:
            all_ok = False
        results.append(
            {
                "case": name,
                "passed": passed,
                "expected_ok": expected_ok,
                "actual_ok": actual_ok,
                "failures": failures,
            }
        )
    if __package__:
        from .na_core.complexity import source_checks
    else:
        from na_core.complexity import source_checks
    checks = source_checks(core_root, tool_library_root)
    results.extend(checks)
    all_ok = all_ok and all(c["passed"] for c in checks)
    return {"ok": all_ok, "total": len(results), "results": results,
            "tool_library_status": checks[-1]["tool_library_status"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Neon + Astra intelligent router and workflow gate verifier.")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--route", action="store_true", help="Compute optimal execution mode and Astra reasoning tiers")
    parser.add_argument("--task-kind", choices=sorted(VALID_TASK_KINDS), default="feature", help="Task kind for --route")
    parser.add_argument("--module-count", type=int, default=1, help="Number of modules for --route")
    parser.add_argument("--risk", choices=sorted(VALID_RISKS), default="medium", help="Risk level for --route")
    parser.add_argument("--disjoint", action="store_true", help="Modules have strictly disjoint allowed_files")
    parser.add_argument("--has-dod", action="store_true", help="Explicit verifiable DoD checklist is available")
    parser.add_argument("--optimize", action="store_true", help="Request 3-round systemic optimization loop")
    parser.add_argument("--evolve", action="store_true", help="Route to OpenEvolve MAP-Elites evolutionary loop")
    parser.add_argument("--interactive-evolve", action="store_true", help="Route to Gemini zero-key openevolve-step Ask-Tell mode")
    parser.add_argument(
        "--stage",
        choices=("design", "module", "optimization", "release"),
        help="Workflow stage to verify",
    )
    parser.add_argument("--manifest", help="Path to JSON stage manifest")
    parser.add_argument("--audit-hmac-key-file", type=Path)
    parser.add_argument("--audit-anchor-file", type=Path)
    parser.add_argument("--state-db", help="Verify TEST against this runner SQLite ledger")
    parser.add_argument("--run-id", help="Runner run_id for ledger verification")
    parser.add_argument("--require-distinct-reviewer", action="store_true", help="Fail gate if ledger REVIEW lacks provenance distinct from BUILD")
    parser.add_argument("--require-verified-provenance", action="store_true", help="Require verified_cli_json for every BUILD and REVIEW in the ledger")
    parser.add_argument(
        "--repo-root",
        help="Optional repository root for read-only filesystem and git-worktree attestation",
    )
    parser.add_argument("--self-test", action="store_true", default=len(sys.argv) == 1, help="Run built-in gate verification self-tests (default without arguments)")
    args = _source_args(parser)

    has_verify_args = bool(args.stage is not None or args.manifest is not None or args.repo_root is not None)
    selected_modes = int(bool(args.self_test)) + int(bool(args.route)) + int(has_verify_args)
    if selected_modes > 1:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "conflicting CLI modes: --self-test, --route, and --stage/--manifest/--repo-root are mutually exclusive",
                },
                ensure_ascii=False,
                allow_nan=False,
                indent=2,
            )
        )
        return 2

    if args.self_test:
        report = run_self_test(args.core_root, args.tool_library_root)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2

    if args.route:
        try:
            plan = compute_route(
                task_kind=args.task_kind,
                module_count=args.module_count,
                risk=args.risk,
                disjoint=args.disjoint,
                has_dod=args.has_dod,
                optimize=args.optimize,
                evolve=args.evolve,
                interactive_evolve=args.interactive_evolve,
            )
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": _safe_utf8_str(str(exc))}, ensure_ascii=False, allow_nan=False, indent=2))
            return 2
        print(json.dumps(plan, ensure_ascii=False, allow_nan=False, indent=2))
        return 0

    if not args.stage or not args.manifest:
        parser.error("Provide --stage and --manifest, --route, or --self-test")

    if args.repo_root is not None:
        if not args.repo_root.strip() or "\x00" in args.repo_root:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "stage": args.stage,
                        "repo_attestation": True,
                        "failures": ["repo_root must be a valid non-empty directory path"],
                    },
                    ensure_ascii=False,
                    allow_nan=False,
                    indent=2,
                )
            )
            return 2
        try:
            args.repo_root.encode("utf-8")
            repo_root = Path(args.repo_root).resolve()
            if not repo_root.is_dir():
                raise ValueError(f"repo_root does not exist or is not a directory: {_safe_utf8_str(args.repo_root)}")
        except (OSError, RuntimeError, ValueError, UnicodeError) as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "stage": args.stage,
                        "repo_attestation": True,
                        "failures": [f"invalid repo_root: {_safe_utf8_str(str(exc))}"],
                    },
                    ensure_ascii=False,
                    allow_nan=False,
                    indent=2,
                )
            )
            return 2
    else:
        repo_root = None

    try:
        raw_data = _strict_json_loads(Path(args.manifest).read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError, RecursionError, UnicodeError) as exc:
        print(json.dumps({"ok": False, "stage": args.stage, "failures": [f"cannot read manifest: {_safe_utf8_str(str(exc))}"]}, ensure_ascii=True, allow_nan=False, indent=2))
        return 2

    if not isinstance(raw_data, dict):
        print(json.dumps({"ok": False, "stage": args.stage, "failures": ["manifest root must be a JSON object"]}, ensure_ascii=True, allow_nan=False, indent=2))
        return 2

    try:
        if args.state_db is not None:
            raw_data["state_db"] = args.state_db
        if args.run_id is not None:
            raw_data["run_id"] = args.run_id
        if args.require_distinct_reviewer:
            raw_data["require_distinct_reviewer"] = True
        if args.require_verified_provenance:
            raw_data["require_verified_provenance"] = True
        failures = [_safe_utf8_str(f) for f in VALIDATORS[args.stage](
            raw_data, repo_root=repo_root, audit_hmac_key_file=args.audit_hmac_key_file,
            audit_anchor_file=args.audit_anchor_file,
        )]
        report = {
            "ok": len(failures) == 0,
            "stage": args.stage,
            "repo_attestation": repo_root is not None,
            "failures": failures,
        }
        if "_ledger_provenance" in raw_data:
            report["ledger_provenance"] = raw_data["_ledger_provenance"]
        print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
        return 0 if report["ok"] else 2
    except (OSError, RuntimeError, ValueError, RecursionError, UnicodeError) as exc:
        print(json.dumps({"ok": False, "stage": args.stage, "failures": [f"validation error: {_safe_utf8_str(str(exc))}"]}, ensure_ascii=True, allow_nan=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
