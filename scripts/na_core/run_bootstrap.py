"""Repository, ledger and resume policy initialization."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    approval,
    context_projector,
    doctor,
    graph_engine,
    saga,
)
from .adapters.base import _to_decimal_cost
from .git_cas import (
    _git_branch,
    _git_common_dir,
    _git_full_bytes,
    _git_ref_sha,
    _git_toplevel,
    _resolve_symbolic_ref,
)
from .ledger import (
    LedgerTamperError,
    StateStore,
)
from .stages.common import (
    _Command,
    _has_cmd,
    _normalize_modules,
)
from .util import (
    SQLITE_MAX_INT,
    decode_os_str,
    encode_os_str,
    now_iso,
    safe_utf8_text,
    validate_limits,
)
from .version import SCHEMA_VERSION

TERMINAL_STATUSES = {"DONE", "ROLLED_BACK", "ROLLBACK_FAILED", "DRY_RUN_DONE"}


def _validate_explicit_cmd(name: str, cmd: str | list[str] | None) -> str | None:
    if cmd is not None and not _has_cmd(cmd):
        return f"{name} cannot be blank when explicitly provided"
    return None


def _contract_policy(path: str | Path) -> dict[str, str]:
    contract = Path(path).expanduser().absolute()
    if contract.is_symlink() or not contract.is_file():
        raise ValueError(f"--clarify-contract must be a regular file, not a symlink: {contract}")
    with os.fdopen(os.open(contract, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise ValueError(f"--clarify-contract cannot be empty: {contract}")
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    return {"clarify_contract": str(contract), "clarify_sha256": digest}


class _InvalidRun(ValueError):
    """Invalid arguments or incompatible persisted state."""


@dataclass(frozen=True)
class _RunInputs:
    mode: str | None
    modules: list[str] | None
    base_branch: str | None
    allow_noop_stages: bool
    design_cmd: _Command
    dev_cmd: _Command
    review_cmd: _Command
    deploy_check_cmd: _Command
    codex_dev_prompt: str | None
    codex_review_prompt: str | None
    limits: dict[str, int | float]
    require_structured_verdict: bool | None = None
    require_review_isolation: bool | None = None
    review_block_severity: str | None = None


def _ledger_paths(repo: Path, db_path: Path | None) -> tuple[Path, set[str]]:
    try:
        resolved_db = db_path.resolve() if db_path else (repo / ".neon-astra" / "state.db")
    except (RuntimeError, OSError, ValueError) as exc:
        raise _InvalidRun(f"invalid db path: {exc}")
    extra_ledger_paths: set[str] = set()
    try:
        rel_db = resolved_db.relative_to(repo.resolve()).as_posix()
        extra_ledger_paths.update({rel_db, f"{rel_db}-wal", f"{rel_db}-shm", f"{rel_db}-journal"})
    except ValueError:
        pass
    # P0-10/P0-12: Check tracked collisions using --literal-pathspecs inside controlled error boundary BEFORE opening SQLite
    if extra_ledger_paths:
        tracked_check_paths = sorted(extra_ledger_paths)
        try:
            tracked_raw = _git_full_bytes(repo, ["--literal-pathspecs", "ls-files", "-z", "--", *tracked_check_paths])
        except (RuntimeError, OSError) as exc:
            raise _InvalidRun(f"failed to inspect git tracked status for state database: {exc}")
        tracked_hits = [r.decode("utf-8", errors="surrogateescape") for r in tracked_raw.split(b"\x00") if r]
        if tracked_hits:
            raise _InvalidRun(f"refusing to open state database colliding with tracked git files: {', '.join(safe_utf8_text(h) for h in tracked_hits)}")
    # P0-11 + R21 P0-03: Reject pre-existing orphan sidecars (-wal/-shm/-journal) when DB is missing or zero-byte
    if (not resolved_db.exists() and not resolved_db.is_symlink()) or (
        resolved_db.exists() and not resolved_db.is_symlink() and resolved_db.is_file() and resolved_db.stat().st_size == 0
    ):
        orphan_sidecars = [
            s for s in (Path(f"{resolved_db}-wal"), Path(f"{resolved_db}-shm"), Path(f"{resolved_db}-journal"))
            if s.exists() or s.is_symlink()
        ]
        if orphan_sidecars:
            raise _InvalidRun(f"refusing to create state database with pre-existing orphan sidecar files: {', '.join(safe_utf8_text(str(s)) for s in orphan_sidecars)}")
    return resolved_db, extra_ledger_paths


def _validate_resume_identity(
    loaded: dict[str, Any], repo: Path, common_dir: Path, inputs: _RunInputs,
) -> None:
    mode, modules, allow_noop_stages = inputs.mode, inputs.modules, inputs.allow_noop_stages
    expected_repo_b64 = loaded.get("policy", {}).get("repo_b64")
    expected_common_b64 = loaded.get("policy", {}).get("repo_common_dir_b64")
    expected_repo = loaded.get("repo")
    expected_common = loaded.get("policy", {}).get("repo_common_dir")
    repo_mismatch = (
        (encode_os_str(str(repo)) != expected_repo_b64)
        if expected_repo_b64
        else (safe_utf8_text(str(repo)) != expected_repo)
    )
    common_mismatch = (
        (encode_os_str(str(common_dir)) != expected_common_b64)
        if expected_common_b64
        else (bool(expected_common) and safe_utf8_text(str(common_dir)) != expected_common)
    )
    if repo_mismatch or common_mismatch:
        raise _InvalidRun(f"resume repo mismatch: run {loaded['run_id']} belongs to {expected_repo} (common={expected_common}), got {safe_utf8_text(str(repo))} (common={safe_utf8_text(str(common_dir))})")
    pol = loaded.get("policy")
    if not isinstance(pol, dict):
        raise _InvalidRun("corrupted ledger: policy must be an object")
    for key in ("require_structured_verdict", "require_review_isolation"):
        pinned = pol.get(key, False)
        if not isinstance(pinned, bool):
            raise _InvalidRun(f"corrupted ledger: {key} must be boolean")
        requested = getattr(inputs, key)
        if requested is not None and requested != pinned:
            raise _InvalidRun(f"resume mismatch: --{key.replace('_', '-')} changed")
    pinned_sev = pol.get("review_block_severity", "any")
    if pinned_sev not in ("any", "low", "medium", "high"):
        raise _InvalidRun("corrupted ledger: review_block_severity invalid")
    if inputs.review_block_severity is not None and inputs.review_block_severity != pinned_sev:
        raise _InvalidRun("resume mismatch: --review-block-severity changed")
    persisted_allow_noop = pol.get("allow_noop_stages")
    persisted_req_review = pol.get("require_review")
    req_gates = pol.get("required_gates")
    if not isinstance(persisted_allow_noop, bool) or not isinstance(persisted_req_review, bool):
        raise _InvalidRun("corrupted ledger: policy boolean flags invalid")
    if (
        not isinstance(req_gates, dict)
        or not {"design", "review", "deploy_check"}.issubset(req_gates.keys())
        or not all(isinstance(v, bool) for v in req_gates.values())
    ):
        raise _InvalidRun("corrupted ledger: policy.required_gates invalid")
    if not persisted_allow_noop and (not persisted_req_review or req_gates.get("review") is not True):
        raise _InvalidRun("corrupted ledger: promotable run cannot disable mandatory REVIEW gate")
    if allow_noop_stages and not persisted_allow_noop:
        raise _InvalidRun("resume mismatch: --allow-noop-stages cannot be enabled when resuming a promotable run")
    if mode is not None and mode != loaded["mode"]:
        raise _InvalidRun(f"resume mismatch: --mode '{mode}' conflicts with persisted mode '{loaded['mode']}'")
    if modules:
        try:
            req_mod_pairs = _normalize_modules(modules)
        except ValueError as exc:
            raise _InvalidRun(str(exc))
        req_mods = [m for m, _ in req_mod_pairs]
        if req_mods != loaded["modules"]:
            raise _InvalidRun(f"resume mismatch: --module {req_mods!r} conflicts with persisted modules {loaded['modules']!r}")
    if loaded["worktrees"]:
        wt_mods = [w.get("module") for w in loaded["worktrees"]]
        if (
            any(not isinstance(m, str) or not m for m in wt_mods)
            or len(set(wt_mods)) != len(wt_mods)
            or set(wt_mods) != set(loaded["modules"])
        ):
            raise _InvalidRun(f"corrupted ledger: worktrees_json modules {wt_mods!r} do not match persisted modules {loaded['modules']!r}")


def _hydrate_resume(
    store: StateStore, loaded: dict[str, Any], inputs: _RunInputs,
) -> dict[str, Any] | None:
    pol = loaded["policy"]
    req_gates = pol["required_gates"]
    design_cmd, review_cmd = inputs.design_cmd, inputs.review_cmd
    deploy_check_cmd, codex_review_prompt = inputs.deploy_check_cmd, inputs.codex_review_prompt
    has_pending_rb = isinstance(pol.get("pending_rollback"), dict)
    if not has_pending_rb:
        latest_rel_pre = store.latest_release_event(loaded["run_id"])
        if latest_rel_pre is not None and latest_rel_pre["event"] == "ROLLBACK_INTENT":
            has_pending_rb = True
    s1_expected = "BASELINE" if loaded["mode"] == "optimization_loop" else "DESIGN"
    if not has_pending_rb:
        if req_gates.get("design") and s1_expected not in loaded["completed_stages"] and not _has_cmd(design_cmd):
            raise _InvalidRun(f"resume requires design_cmd because {s1_expected} gate was configured and is incomplete")
        if req_gates["review"] and "REVIEW" not in loaded["completed_stages"] and not _has_cmd(review_cmd) and not _has_cmd(codex_review_prompt):
            raise _InvalidRun("resume requires review_cmd or codex_review_prompt because REVIEW gate is incomplete")
        if req_gates.get("deploy_check") and "RELEASE" not in loaded["completed_stages"] and not _has_cmd(deploy_check_cmd):
            raise _InvalidRun("resume requires deploy_check_cmd because RELEASE deploy check was configured and is incomplete")
    state = loaded
    req_gates_mut = state["policy"]["required_gates"]
    if not has_pending_rb:
        if _has_cmd(design_cmd):
            req_gates_mut["design"] = True
        if _has_cmd(deploy_check_cmd):
            req_gates_mut["deploy_check"] = True
    for req_k in ("max_wall_seconds", "step_timeout_seconds", "max_tokens", "max_cost_usd"):
        if req_k not in state["limits"] or state["limits"][req_k] is None:
            raise _InvalidRun(f"persisted limits missing required key: {req_k}")
    prev_limits = dict(state["limits"])
    state["policy"].setdefault("original_limits", dict(prev_limits))
    # P1-05: Leave execution limits unchanged during rollback-only recovery so no unaudited override persists
    if not has_pending_rb:
        state["limits"].update(inputs.limits)
    pers_lim_err = validate_limits(
        state["limits"].get("max_wall_seconds"),
        state["limits"].get("step_timeout_seconds"),
        state["limits"].get("max_tokens"),
        state["limits"].get("max_cost_usd"),
        state["limits"].get("max_iterations", 0),
    )
    if pers_lim_err:
        raise _InvalidRun(f"persisted limits invalid: {pers_lim_err}")
    limits_changed_detail = (
        {
            "previous_limits": prev_limits,
            "new_limits": dict(state["limits"]),
            "original_limits": dict(state["policy"]["original_limits"]),
        }
        if state["limits"] != prev_limits
        else None
    )
    cur_res_cnt = int(state.get("resumed_count", 0))
    if cur_res_cnt >= SQLITE_MAX_INT:
        raise _InvalidRun(f"corrupted ledger: resumed_count ({cur_res_cnt}) cannot be incremented safely")
    state["status"] = "RUNNING"
    state["error"] = None
    state["resumed_count"] = cur_res_cnt + 1
    return limits_changed_detail


def _new_run(
    repo: Path, common_dir: Path, resolved_db: Path, inputs: _RunInputs,
    query: str, contract_policy: dict[str, str],
) -> dict[str, Any]:
    mode, modules, base_branch = inputs.mode, inputs.modules, inputs.base_branch
    allow_noop_stages = inputs.allow_noop_stages
    design_cmd, dev_cmd, review_cmd = inputs.design_cmd, inputs.dev_cmd, inputs.review_cmd
    deploy_check_cmd = inputs.deploy_check_cmd
    codex_dev_prompt, codex_review_prompt = inputs.codex_dev_prompt, inputs.codex_review_prompt
    mode = mode or "standard"
    try:
        mod_pairs = _normalize_modules(modules or ["default"])
    except ValueError as exc:
        raise _InvalidRun(str(exc))

    if not allow_noop_stages:
        if mode == "optimization_loop" and not _has_cmd(design_cmd):
            raise _InvalidRun("design_cmd (baseline command) is required for promotable optimization_loop runs")
        if not _has_cmd(dev_cmd) and not _has_cmd(codex_dev_prompt):
            raise _InvalidRun("dev_cmd or codex_dev_prompt is required")
        if not _has_cmd(review_cmd) and not _has_cmd(codex_review_prompt):
            raise _InvalidRun("review_cmd or codex_review_prompt is required for promotable runs")

    target = base_branch or _git_branch(repo)
    if not base_branch and target == "HEAD":
        raise _InvalidRun("repository is in detached HEAD state; pass --base-branch explicitly")
    try:
        resolved_target_ref = _resolve_symbolic_ref(repo, f"refs/heads/{target}")
        if not resolved_target_ref.startswith("refs/heads/"):
            raise _InvalidRun(f"target branch '{safe_utf8_text(target)}' resolves to non-branch ref '{safe_utf8_text(resolved_target_ref)}'")
        base_sha = _git_ref_sha(repo, resolved_target_ref)
    except RuntimeError as exc:
        raise _InvalidRun(f"target branch '{safe_utf8_text(target)}' not found or invalid: {exc}")
    run_id = uuid.uuid4().hex[:8]
    limits = {
        "max_wall_seconds": 1800.0, "step_timeout_seconds": 300.0, "max_tokens": 500_000,
        "max_iterations": 0, "max_cost_usd": 5.0, **inputs.limits,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "db_path": str(resolved_db),
        "mode": mode,
        "repo": str(repo),
        "base_branch": target,
        "pre_merge_sha": base_sha,
        "candidate_sha": None,
        "promoted_sha": None,
        "final_sha": None,
        "modules": [raw for raw, _ in mod_pairs],
        "query": query,
        "status": "RUNNING",
        "current_stage": "INIT",
        "completed_stages": {},
        "worktrees": [],
        "integration_worktree": None,
        "capability_discovery": None,
        "usage": {"tokens": 0, "cost_usd": 0.0},
        "elapsed_ms": 0,
        "limits": limits,
        "policy": {
            **contract_policy,
            "original_limits": dict(limits),
            "allow_noop_stages": bool(allow_noop_stages),
            "require_structured_verdict": inputs.require_structured_verdict is not False,
            "require_review_isolation": bool(inputs.require_review_isolation),
            "review_block_severity": inputs.review_block_severity or "any",
            "require_review": not allow_noop_stages,
            "repo_b64": encode_os_str(str(repo)),
            "repo_common_dir": str(common_dir),
            "repo_common_dir_b64": encode_os_str(str(common_dir)),
            "base_branch_b64": encode_os_str(target),
            "resolved_target_ref": resolved_target_ref,
            "resolved_target_ref_b64": encode_os_str(resolved_target_ref),
            "token_overflow": False,
            "cost_usd_exact": "0",
            "required_gates": {
                "design": _has_cmd(design_cmd) or (not allow_noop_stages and mode == "optimization_loop"),
                "review": not allow_noop_stages,
                "deploy_check": _has_cmd(deploy_check_cmd),
            },
        },
        "resumed_count": 0,
        "merge_conflicts": None,
        "rollback": None,
        "error": None,
        "started_at": now_iso(),
        "updated_at": now_iso(),
    }


def _resolve_run_target(
    state: dict[str, Any], repo: Path, base_branch: str | None, resume_run_id: str | None,
) -> tuple[str, str]:
    if "cost_usd_exact" in state["policy"]:
        try:
            _init_cost_dec = _to_decimal_cost(state["policy"]["cost_usd_exact"])
        except ValueError as exc:
            raise _InvalidRun(f"corrupted ledger cost_usd_exact: {exc}")
        if abs(float(_init_cost_dec) - float(state["usage"]["cost_usd"])) > 1e-9:
            raise _InvalidRun("corrupted ledger: cost_usd disagrees with cost_usd_exact")
    else:
        state["policy"]["cost_usd_exact"] = str(_to_decimal_cost(state["usage"]["cost_usd"]))

    pol_ref_b64 = state.get("policy", {}).get("resolved_target_ref_b64")
    pol_branch_b64 = state.get("policy", {}).get("base_branch_b64")
    eff_base_branch = decode_os_str(pol_branch_b64) if pol_branch_b64 else state["base_branch"]
    if safe_utf8_text(eff_base_branch) != state["base_branch"]:
        raise _InvalidRun("corrupted ledger: base_branch disagrees with base_branch_b64")
    if resume_run_id is not None and base_branch is not None and base_branch != eff_base_branch:
        raise _InvalidRun(f"resume mismatch: --base-branch '{safe_utf8_text(base_branch)}' conflicts with persisted target '{safe_utf8_text(eff_base_branch)}'")
    target_ref = (
        decode_os_str(pol_ref_b64)
        if pol_ref_b64
        else (state.get("policy", {}).get("resolved_target_ref") or _resolve_symbolic_ref(repo, f"refs/heads/{eff_base_branch}"))
    )
    pol_ref_plain = state.get("policy", {}).get("resolved_target_ref")
    if pol_ref_plain and safe_utf8_text(target_ref) != pol_ref_plain:
        raise _InvalidRun("corrupted ledger: resolved_target_ref disagrees with resolved_target_ref_b64")
    if not target_ref.startswith("refs/heads/"):
        raise _InvalidRun(f"persisted target ref '{safe_utf8_text(target_ref)}' must be under refs/heads/")
    if resume_run_id is not None:
        expected_from_branch = _resolve_symbolic_ref(repo, f"refs/heads/{eff_base_branch}")
        if target_ref != expected_from_branch:
            raise _InvalidRun(f"corrupted ledger: persisted target ref '{safe_utf8_text(target_ref)}' conflicts with base_branch '{safe_utf8_text(eff_base_branch)}' (resolves to '{safe_utf8_text(expected_from_branch)}')")
    return eff_base_branch, target_ref


def _load_resume(store: StateStore, resume_run_id: str, repo: Path, common_dir: Path,
                 inputs: _RunInputs) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        loaded = store.load_run(resume_run_id)
    except (RuntimeError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError) as exc:
        raise _InvalidRun(str(exc))
    if not loaded:
        raise RuntimeError(f"No run found for resume={resume_run_id!r}")
    if store.audit_anchor_file:
        store.repair_audit_anchor(loaded["run_id"])
    if not store.verify_audit_chain(loaded["run_id"]):
        raise LedgerTamperError(f"LEDGER_TAMPER_DETECTED: invalid audit chain for run {loaded['run_id']}")
    store.check_handoff(loaded["run_id"])
    if loaded["status"] in TERMINAL_STATUSES:
        raise _TerminalRun(loaded["run_id"], loaded["status"])
    _validate_resume_identity(loaded, repo, common_dir, inputs)
    return loaded, _hydrate_resume(store, loaded, inputs)


class _TerminalRun(Exception):
    def __init__(self, run_id: str, status: str) -> None:
        self.status = status
        super().__init__(f"Run {run_id} is in terminal state {status} and cannot be resumed")


def _prepare_repository(repo_path: Path, db_path: Path | None, clarify_contract: str | Path | None,
                        resume_run_id: str | None) -> tuple[Path, Path, Path, Path, set[str], dict[str, str]]:
    try:
        resolved_repo_arg = repo_path.resolve()
        if not resolved_repo_arg.is_dir():
            raise _InvalidRun(f"not a git repository directory: {safe_utf8_text(str(repo_path))}")
        repo = _git_toplevel(resolved_repo_arg)
        common_dir = _git_common_dir(repo)
    except (RuntimeError, OSError) as exc:
        raise _InvalidRun(f"not a git repository: {exc}")

    lessons = repo / ".neon-astra" / "lessons.jsonl"
    if lessons.parent.is_symlink():
        raise _InvalidRun(f"refusing symlink state directory: {lessons.parent}")
    if clarify_contract is not None and resume_run_id is None:
        try:
            contract_policy = _contract_policy(clarify_contract)
        except (OSError, ValueError, RuntimeError) as exc:
            raise _InvalidRun(str(exc))
    else:
        contract_policy = {}
    resolved_db, extra_paths = _ledger_paths(repo, db_path)
    return repo, common_dir, lessons, resolved_db, extra_paths, contract_policy


def _adapter_digest(cfg):
    return graph_engine.digest([cfg.builder_adapter, cfg.reviewer_adapter, cfg.dev_cmd, cfg.review_cmd,
                                cfg.codex_dev_prompt, cfg.codex_review_prompt, cfg.codex_bin, cfg.codex_model,
                                cfg.codex_tier, cfg.fallback_dev_cmd, cfg.fallback_review_cmd,
                                str(cfg.trusted_codex_bin), cfg.trusted_codex_sha256])


def _resolve_sandbox(cfg, policy):
    pinned = policy.get("sandbox") if cfg.resume_run_id else None
    required = cfg.require_sandbox or policy.get("require_sandbox", False)
    requested = cfg.sandbox_backend or ("auto" if required or cfg.require_review_isolation else "local")
    image, user = cfg.docker_image, cfg.sandbox_user
    if pinned is not None:
        if not isinstance(pinned, list) or len(pinned) != 3:
            raise _InvalidRun("invalid pinned sandbox profile")
        name, image, user = pinned
        if (cfg.sandbox_backend not in (None, "auto", name)
                or cfg.docker_image not in (None, image) or cfg.sandbox_user not in (None, user)):
            raise _InvalidRun("sandbox profile changed on resume")
        reason = "pinned ledger profile"
    elif requested == "auto":
        name = "local"
        reason = "no usable Bubblewrap or configured Docker image"
        for candidate in ("bubblewrap", "docker"):
            if candidate == "docker" and not image:
                continue
            if doctor.probe_sandbox(candidate, image)["status"] == "PASS":
                name, reason = candidate, f"{candidate} probe passed"
                break
    else:
        name, reason = requested, "explicit selection" if cfg.sandbox_backend else "local default"
    if name not in ("local", "bubblewrap", "docker", "os-user"):
        raise _InvalidRun("invalid sandbox backend")
    if name == "docker" and (not image or image.startswith("-")):
        raise _InvalidRun("explicit local Docker image required")
    if name == "os-user" and not user:
        raise _InvalidRun("missing dedicated account")
    if name != "local" and (pinned is not None or requested != "auto"):
        result = doctor.probe_sandbox(name, image, user)
        if result["status"] != "PASS":
            raise _InvalidRun(f"{name} sandbox unavailable: {result['detail']}")
    if required and name == "local":
        raise _InvalidRun("--require-sandbox needs working Bubblewrap or Docker verification isolation")
    policy["sandbox"] = [name, image, user]
    policy["require_sandbox"] = required
    policy["allow_network_fs"] = cfg.allow_network_fs
    policy.setdefault("sandbox_posture", {
        "requested": requested if pinned is None else name, "resolved": name,
        "verification": "bubblewrap" if name == "os-user" else name,
        "agent_inference": "os-user" if name == "os-user" else "local",
        "shell_commands": "disabled" if name == "os-user" else "local",
        "selection_reason": reason,
    })


def _bind_policy(ctx, cfg):
    state, rules = ctx.state, ctx.rules
    rule_hash = hashlib.sha256(context_projector.canonical(rules).encode()).hexdigest()
    if state["policy"].setdefault("rules_sha256", rule_hash) != rule_hash:
        raise _InvalidRun("distilled rules changed on resume")
    state["policy"]["enforce_claims"] = ctx.enforce_claims
    state["policy"]["require_verified_provenance"] = ctx.require_verified_provenance
    state["policy"]["require_distinct_reviewer"] = ctx.require_distinct_reviewer
    graph_engine.configure(ctx, cfg)
    approval.configure(ctx, cfg)
    ctx.graph_binding = graph_engine.check_binding(ctx)
    saga.verify_journal(ctx)


def _append_lesson(path: Path, state: dict[str, Any]) -> None:
    status = state["status"]
    if status not in {"FAILED", "ROLLED_BACK", "ROLLBACK_FAILED"} and not status.startswith("TRIPPED_"):
        return
    lesson = {"ts": now_iso(), "run_id": state["run_id"], "status": status,
              "stage": state["current_stage"], "error": state["error"],
              "mode": state["mode"], "candidate_sha": state["candidate_sha"]}
    path.parent.mkdir(exist_ok=True)
    # A stage may have replaced either path since the run began.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, 0o600, dir_fd=directory), "a", encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError(f"refusing non-regular lessons file: {path}")
            stream.write(json.dumps(lesson, separators=(",", ":")) + "\n")
    finally:
        os.close(directory)
