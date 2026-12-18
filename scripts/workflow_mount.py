#!/usr/bin/env python3
"""Portable, zero-residue on-demand mount/status/unmount for neon-astra-dev-team.

Supports Gemini (GEMINI.md / .gemini/GEMINI.md), Codex (AGENTS.md / AGENTS.override.md),
and Claude Code (CLAUDE.md / CLAUDE.local.md) across any session or workspace, with or
without API keys. Pure Python 3 stdlib only.
"""

from __future__ import annotations

if __package__:
    from .na_core._runtime_guard import assert_runtime_supported
else:
    from na_core._runtime_guard import assert_runtime_supported

assert_runtime_supported()

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

if __package__:
    from .na_core.guards import child_environment
    from .na_core.git_exec import git_command
    from .na_core.version import VERSION
else:
    from na_core.guards import child_environment
    from na_core.git_exec import git_command
    from na_core.version import VERSION

SKILL_ROOT = Path(__file__).resolve().parent.parent

CLIENT_FILES: dict[str, str] = {
    "gemini": "GEMINI.md",
    "codex": "AGENTS.md",
    "claude": "CLAUDE.md",
}

# Native untracked local override targets used automatically when the primary doc is tracked in Git.
CLIENT_OVERRIDE_FILES: dict[str, str] = {
    "gemini": ".gemini/GEMINI.md",
    "codex": "AGENTS.override.md",
    "claude": "CLAUDE.local.md",
}

CLIENT_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "codex": ("OPENAI_API_KEY",),
    "claude": ("ANTHROPIC_API_KEY",),
}

CLIENT_BINARIES: dict[str, str] = {
    "gemini": "gemini",
    "codex": "codex",
    "claude": "claude",
}

VALID_AUTH_MODES = ("auto", "cli", "api-key")

MARKER_START_PREFIX = "<!-- NEON-ASTRA-WORKFLOW:START"
MARKER_END = "<!-- NEON-ASTRA-WORKFLOW:END -->"
MARKER_EXACT_RE = re.compile(
    r"<!-- NEON-ASTRA-WORKFLOW:START[^\n]*-->(?:(?!<!-- NEON-ASTRA-WORKFLOW:START).)*?<!-- NEON-ASTRA-WORKFLOW:END -->",
    re.DOTALL,
)


def _validate_markers(text: str, target: Path) -> None:
    starts = text.count(MARKER_START_PREFIX)
    ends = text.count(MARKER_END)
    if starts != ends:
        raise ValueError(
            f"malformed neon-astra workflow markers in {target} (starts={starts}, ends={ends}); refusing to modify"
        )
    if starts > 0 and len(MARKER_EXACT_RE.findall(text)) != starts:
        raise ValueError(
            f"malformed or overlapping neon-astra workflow markers in {target}; refusing to modify"
        )

LEGACY_EXCLUDE_START = "# >>> neon-astra-workflow mount >>>"
LEGACY_EXCLUDE_END = "# <<< neon-astra-workflow mount <<<"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _workspace_id(workspace: Path) -> str:
    return hashlib.sha256(str(workspace).encode("utf-8")).hexdigest()[:12]


def _exclude_markers(ws_id: str) -> tuple[str, str]:
    return (
        f"# >>> neon-astra-workflow mount:{ws_id} >>>",
        f"# <<< neon-astra-workflow mount:{ws_id} <<<",
    )


@contextlib.contextmanager
def _path_lock(key_path: Path) -> Iterator[None]:
    """Process-safe exclusive flock stored in system temp dir (leaves zero files in target repo)."""
    digest = hashlib.sha256(str(key_path).encode("utf-8")).hexdigest()[:16]
    lock_file = Path(tempfile.gettempdir()) / f"neon-astra-mount-{digest}.lock"
    fh = open(lock_file, "a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _resolve_workspace(workspace: str | Path) -> Path:
    raw = Path(workspace)
    if not raw.exists():
        raise ValueError(f"workspace does not exist: {workspace}")
    if not raw.is_dir():
        raise ValueError(f"workspace is not a directory: {workspace}")
    return raw.resolve()


def _read_exact_text(path: Path) -> str:
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _ensure_safe_target(workspace: Path, rel_path: str) -> Path:
    candidate = workspace / rel_path
    if candidate.is_symlink():
        raise ValueError(f"refusing to modify symlink target: {candidate}")
    cur = workspace
    for part in Path(rel_path).parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"refusing to traverse symlink directory: {cur}")
    resolved_parent = candidate.parent.resolve()
    try:
        resolved_parent.relative_to(workspace)
    except ValueError as exc:
        raise ValueError(f"target escapes workspace: {candidate}") from exc
    return candidate


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def parse_clients(raw: str) -> list[str]:
    if not raw or raw.strip().lower() == "all":
        return list(CLIENT_FILES.keys())
    out: list[str] = []
    for part in raw.split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in CLIENT_FILES:
            raise ValueError(f"unsupported client '{name}'; expected one of: all, {', '.join(CLIENT_FILES)}")
        if name not in out:
            out.append(name)
    if not out:
        raise ValueError("at least one client must be selected")
    return out


def detect_runtimes(
    clients: list[str],
    auth_mode: str = "auto",
    *,
    env: dict[str, str] | None = None,
    which_fn: Any = shutil.which,
) -> dict[str, dict[str, Any]]:
    """Probe CLI binary availability and API-key env var presence without ever reading/storing secret values."""
    if auth_mode not in VALID_AUTH_MODES:
        raise ValueError(f"unsupported auth_mode '{auth_mode}'; expected one of: {', '.join(VALID_AUTH_MODES)}")
    eff_env = os.environ if env is None else env
    info: dict[str, dict[str, Any]] = {}
    for client in clients:
        binary_name = CLIENT_BINARIES[client]
        binary_path = which_fn(binary_name)
        cli_available = bool(binary_path)
        env_vars_present = [k for k in CLIENT_ENV_KEYS[client] if bool(eff_env.get(k))]
        api_key_available = bool(env_vars_present)

        if auth_mode == "cli":
            resolved = "cli"
            ready = cli_available or client == "gemini"
        elif auth_mode == "api-key":
            resolved = "api-key"
            ready = api_key_available
        else:
            if cli_available:
                resolved = "cli"
                ready = True
            elif api_key_available:
                resolved = "api-key"
                ready = True
            elif client == "gemini":
                resolved = "native-session"
                ready = True
            else:
                resolved = "unconfigured"
                ready = False

        info[client] = {
            "cli_binary": binary_name,
            "cli_available": cli_available,
            "cli_path": str(binary_path) if binary_path else None,
            "api_key_env_vars": list(CLIENT_ENV_KEYS[client]),
            "api_key_env_present": env_vars_present,
            "api_key_available": api_key_available,
            "resolved_auth": resolved,
            "ready": ready,
        }
    return info


def _render_pointer_block(
    client: str,
    skill_root: Path,
    workspace: Path,
    auth_mode: str,
    runtime_info: dict[str, Any],
    *,
    eol: str = "\n",
) -> str:
    runner = skill_root / "scripts" / "workflow_runner.py"
    gate = skill_root / "scripts" / "verify_workflow_gate.py"
    mount_cli = skill_root / "scripts" / "workflow_mount.py"
    skill_md = skill_root / "SKILL.md"
    orch_md = skill_root / "references" / "orchestration-prompt.md"

    auth_summary = (
        f"requested=`{auth_mode}`, resolved=`{runtime_info['resolved_auth']}`, "
        f"cli_available=`{runtime_info['cli_available']}`, api_key_env_available=`{runtime_info['api_key_available']}` "
        "(no secrets written to disk)"
    )

    lines = [
        f"{MARKER_START_PREFIX} v{VERSION} client={client} -->",
        f"## Neon + Astra Dev Team Workflow (On-Demand Mount, v{VERSION})",
        "",
        f"- **Client**: `{client}` | **Auth**: {auth_summary}",
        f"- **Skill Spec**: `{skill_md}`",
        f"- **Orchestration Prompt**: `{orch_md}`",
        f"- **Runner (SQLite WAL + Worktree CAS)**: `python3 {runner} --repo {workspace} ...`",
        f"- **Gate & Router**: `python3 {gate} --route ...`",
        "- **Auth Flexibility**: Works with zero API keys via local logged-in CLIs (`codex exec`, `claude -p`, `gemini` / native Gemini session) OR via runtime env vars (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`) without ever writing keys to disk.",
        f"- **Unmount (Zero Residue)**: `python3 {mount_cli} unmount --workspace {workspace}`",
        MARKER_END,
    ]
    return eol.join(lines)


def _detect_eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _upsert_marker_block(existing: str, block: str, eol: str) -> tuple[str, str]:
    """Insert or update marker block while preserving surrounding bytes/CRLF verbatim.

    Returns (new_text, injected_prefix_if_newly_inserted).
    """
    m = MARKER_EXACT_RE.search(existing)
    if m is not None:
        return existing[: m.start()] + block + existing[m.end() :], ""
    if not existing:
        return block + eol, ""
    if existing.endswith(eol + eol):
        prefix = ""
    elif existing.endswith(eol):
        prefix = eol
    else:
        prefix = eol + eol
    return existing + prefix + block + eol, prefix


def _strip_marker_block_exact(
    existing: str,
    *,
    injected_prefix: str | None = None,
    had_trailing_newline: bool | None = None,
) -> str:
    """Remove only the marker block and its injected separator without altering user CRLF or blank lines."""
    m = MARKER_EXACT_RE.search(existing)
    if m is None:
        return existing
    before = existing[: m.start()]
    after = existing[m.end() :]
    eol = _detect_eol(existing)
    if after.startswith("\r\n"):
        after = after[2:]
    elif after.startswith("\n"):
        after = after[1:]
    if injected_prefix is not None:
        if injected_prefix and before.endswith(injected_prefix):
            before = before[: -len(injected_prefix)]
    else:
        if before.endswith(eol + eol):
            before = before[: -len(eol + eol)]
            if had_trailing_newline is True:
                before += eol
        elif before.endswith(eol):
            before = before[: -len(eol)]
    return before + after


def _run_git(workspace: Path, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            git_command(*args), env=child_environment(),
            cwd=str(workspace),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _is_git_tracked(workspace: Path, rel_path: str) -> bool:
    proc = _run_git(workspace, ["ls-files", "--error-unmatch", "--", rel_path])
    return proc is not None and proc.returncode == 0


def _git_repo_prefix(workspace: Path) -> str:
    proc = _run_git(workspace, ["rev-parse", "--show-prefix"])
    if proc is None or proc.returncode != 0:
        return ""
    return proc.stdout.rstrip("\r\n")


def _escape_gitignore_path(path_str: str) -> str:
    """Escape Gitignore / wildmatch glob metacharacters so literal paths never act as globs."""
    out: list[str] = []
    for ch in path_str:
        if ch in "\\*?[]":
            out.append("\\" + ch)
        else:
            out.append(ch)
    res = "".join(out)
    if res.endswith(" "):
        res = res[:-1] + "\\ "
    return res


def _git_worktree_dir(workspace: Path) -> Path | None:
    """Return resolved per-worktree $GIT_DIR (e.g. .git or .git/worktrees/<name>), or None if not a git repo."""
    proc = _run_git(workspace, ["rev-parse", "--git-dir"])
    if proc is None or proc.returncode != 0:
        return None
    raw = proc.stdout.rstrip("\r\n")
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = workspace / p
    return p.resolve()


def _worktree_exclude_paths(git_dir: Path) -> tuple[Path, Path]:
    """Return validated non-symlink per-worktree (exclude_file, include_cfg)."""
    ex_file = git_dir / "neon-astra-exclude"
    inc_cfg = git_dir / "neon-astra-include.cfg"
    for candidate in (ex_file, inc_cfg):
        if candidate.is_symlink():
            raise ValueError(f"refusing to modify symlink git exclude path: {candidate}")
        if candidate.exists() and not candidate.is_file():
            raise ValueError(f"git exclude path exists and is not a regular file: {candidate}")
    return ex_file, inc_cfg


def _include_if_key(git_dir: Path) -> str:
    # Exact gitdir match (no trailing slash) scopes core.excludesFile strictly to this worktree,
    # never affecting primary/linked sibling worktrees or future worktrees created by git worktree add.
    return f"includeIf.gitdir:{_escape_gitignore_path(str(git_dir))}.path"


def _remove_exclude_section(text: str, start_marker: str, end_marker: str) -> str:
    pat = re.compile(
        rf"(?:\r?\n)?{re.escape(start_marker)}.*?{re.escape(end_marker)}(?:\r?\n)?",
        re.DOTALL,
    )
    m = pat.search(text)
    if m is None:
        return text
    before = text[: m.start()]
    after = text[m.end() :]
    if before and after:
        eol = _detect_eol(text)
        return before + eol + after.lstrip("\r\n")
    return before + after


def _resolve_existing_excludes_file(workspace: Path, ex_file: Path) -> str:
    """Read any pre-existing effective core.excludesFile (or Git's default global ignore) so mounting preserves it."""
    cur_ex_path: Path | None = None
    cur_ex = _run_git(workspace, ["config", "--path", "--get", "core.excludesFile"])
    if cur_ex is not None and cur_ex.returncode == 0:
        raw_ex = cur_ex.stdout.rstrip("\r\n")
        if raw_ex:
            cand = Path(raw_ex)
            if not cand.is_absolute():
                top_proc = _run_git(workspace, ["rev-parse", "--show-toplevel"])
                base_dir = (
                    Path(top_proc.stdout.rstrip("\r\n"))
                    if top_proc is not None and top_proc.returncode == 0 and top_proc.stdout.rstrip("\r\n")
                    else workspace
                )
                cand = base_dir / cand
            cur_ex_path = cand
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "")
        if xdg:
            cur_ex_path = Path(xdg) / "git" / "ignore"
        else:
            cur_ex_path = Path.home() / ".config" / "git" / "ignore"
    if cur_ex_path is not None and cur_ex_path.exists() and cur_ex_path.is_file():
        try:
            if cur_ex_path.resolve() != ex_file.resolve():
                return _read_exact_text(cur_ex_path)
        except OSError:
            return ""
    return ""


def _restore_exclude_unlocked(workspace: Path, snapshot: dict[str, Any]) -> None:
    ex_file: Path = snapshot["ex_file"]
    inc_cfg: Path = snapshot["inc_cfg"]
    inc_key: str = snapshot["inc_key"]
    inc_cfg_str = str(inc_cfg)
    was_registered = inc_cfg_str in snapshot["prev_cfg_vals"]
    try:
        if snapshot["prev_ex_existed"]:
            _atomic_write_text(ex_file, snapshot["prev_ex_text"], mode=0o644)
        else:
            ex_file.unlink(missing_ok=True)
        if snapshot["prev_inc_existed"]:
            _atomic_write_text(inc_cfg, snapshot["prev_inc_text"], mode=0o644)
        else:
            inc_cfg.unlink(missing_ok=True)
        cur_proc = _run_git(workspace, ["config", "--local", "--get-all", inc_key])
        cur_vals = (
            [ln for ln in cur_proc.stdout.splitlines() if ln]
            if cur_proc is not None and cur_proc.returncode == 0
            else []
        )
        is_registered = inc_cfg_str in cur_vals
        if was_registered and not is_registered:
            _run_git(workspace, ["config", "--local", "--add", inc_key, inc_cfg_str])
        elif not was_registered and is_registered:
            _run_git(workspace, ["config", "--local", "--fixed-value", "--unset-all", inc_key, inc_cfg_str])
    except OSError:
        pass


def _update_worktree_exclude(
    workspace: Path,
    git_dir: Path,
    ws_id: str,
    entries: list[str],
    *,
    extra_ws_ids: list[str] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically update per-worktree exclude file + exact gitdir includeIf without touching shared info/exclude.

    Returns (changed, snapshot_for_rollback).
    """
    start_m, end_m = _exclude_markers(ws_id)
    remove_ids = list(dict.fromkeys([ws_id, *(wid for wid in (extra_ws_ids or []) if isinstance(wid, str) and wid)]))
    inc_key = _include_if_key(git_dir)
    with _path_lock(git_dir):
        ex_file, inc_cfg = _worktree_exclude_paths(git_dir)
        inc_cfg_str = str(inc_cfg)
        prev_ex_existed = ex_file.exists()
        prev_ex_text = _read_exact_text(ex_file) if prev_ex_existed else ""
        prev_inc_existed = inc_cfg.exists()
        prev_inc_text = _read_exact_text(inc_cfg) if prev_inc_existed else ""
        prev_cfg_proc = _run_git(workspace, ["config", "--local", "--get-all", inc_key])
        prev_cfg_vals = (
            [ln for ln in prev_cfg_proc.stdout.splitlines() if ln]
            if prev_cfg_proc is not None and prev_cfg_proc.returncode == 0
            else []
        )
        our_cfg_registered = inc_cfg_str in prev_cfg_vals
        snapshot = {
            "git_dir": git_dir,
            "ex_file": ex_file,
            "inc_cfg": inc_cfg,
            "inc_key": inc_key,
            "prev_ex_existed": prev_ex_existed,
            "prev_ex_text": prev_ex_text,
            "prev_inc_existed": prev_inc_existed,
            "prev_inc_text": prev_inc_text,
            "prev_cfg_vals": prev_cfg_vals,
        }

        if not entries:
            changed = False
            try:
                if prev_ex_existed:
                    cleaned = prev_ex_text
                    for rid in remove_ids:
                        rs, re_m = _exclude_markers(rid)
                        cleaned = _remove_exclude_section(cleaned, rs, re_m)
                    has_other_sections = "# >>> neon-astra-workflow mount:" in cleaned
                    if has_other_sections:
                        if cleaned != prev_ex_text:
                            if cleaned and not cleaned.endswith(("\n", "\r\n")):
                                cleaned += "\n"
                            _atomic_write_text(ex_file, cleaned, mode=0o644)
                            changed = True
                    else:
                        if our_cfg_registered:
                            rc_unset = _run_git(
                                workspace,
                                ["config", "--local", "--fixed-value", "--unset-all", inc_key, inc_cfg_str],
                            )
                            if rc_unset is None or rc_unset.returncode not in (0, 5):
                                raise OSError(f"failed to unset git includeIf key: {inc_key}")
                        ex_file.unlink(missing_ok=True)
                        inc_cfg.unlink(missing_ok=True)
                        changed = True
                elif prev_inc_existed or our_cfg_registered:
                    if our_cfg_registered:
                        rc_unset = _run_git(
                            workspace,
                            ["config", "--local", "--fixed-value", "--unset-all", inc_key, inc_cfg_str],
                        )
                        if rc_unset is None or rc_unset.returncode not in (0, 5):
                            raise OSError(f"failed to unset git includeIf key: {inc_key}")
                    inc_cfg.unlink(missing_ok=True)
                    changed = True
            except BaseException:
                _restore_exclude_unlocked(workspace, snapshot)
                raise
            return changed, snapshot

        base_text = prev_ex_text
        if not prev_ex_existed:
            base_text = _resolve_existing_excludes_file(workspace, ex_file)

        cleaned = base_text
        for rid in remove_ids:
            rs, re_m = _exclude_markers(rid)
            cleaned = _remove_exclude_section(cleaned, rs, re_m)
        eol = _detect_eol(cleaned) if cleaned else "\n"
        block = eol.join([start_m, *entries, end_m])
        if cleaned:
            if cleaned.endswith(eol + eol):
                out = cleaned + block + eol
            elif cleaned.endswith(eol):
                out = cleaned + eol + block + eol
            else:
                out = cleaned + eol + eol + block + eol
        else:
            out = block + eol

        try:
            _atomic_write_text(ex_file, out, mode=0o644)
            # Use git config --file so Git itself handles any special characters/quoting in the path
            if not inc_cfg.exists():
                _atomic_write_text(inc_cfg, "", mode=0o644)
            rc_inc = _run_git(workspace, ["config", "--file", inc_cfg_str, "core.excludesFile", str(ex_file)])
            if rc_inc is None or rc_inc.returncode != 0:
                raise OSError(f"failed to write worktree exclude config: {inc_cfg}")
            if not our_cfg_registered:
                rc_set = _run_git(workspace, ["config", "--local", "--add", inc_key, inc_cfg_str])
                if rc_set is None or rc_set.returncode != 0:
                    raise OSError(f"failed to register git includeIf key: {inc_key}")
        except BaseException:
            _restore_exclude_unlocked(workspace, snapshot)
            raise
        return True, snapshot


def _rollback_worktree_exclude(workspace: Path, snapshot: dict[str, Any] | None) -> None:
    if not snapshot:
        return
    git_dir: Path = snapshot["git_dir"]
    with _path_lock(git_dir):
        _restore_exclude_unlocked(workspace, snapshot)


def _mount_state_path(workspace: Path) -> Path:
    return _ensure_safe_target(workspace, ".neon-astra/mount.json")


def _validate_state_dir(workspace: Path) -> Path:
    na_dir = workspace / ".neon-astra"
    if na_dir.is_symlink():
        raise ValueError(f"refusing to traverse symlink directory: {na_dir}")
    if na_dir.exists() and not na_dir.is_dir():
        raise ValueError(f"state directory path exists and is not a directory: {na_dir}")
    state_file = _mount_state_path(workspace)
    if state_file.exists() and not state_file.is_file():
        raise ValueError(f"mount state path exists and is not a regular file: {state_file}")
    return state_file


def _select_client_rel_path(workspace: Path, client: str, prev_files: dict[str, dict[str, Any]]) -> tuple[str, bool]:
    """Choose target file for client: use native local override if primary doc is tracked in Git.

    Never selects a Git-tracked file (even if previously mounted before a branch switch).
    Returns (rel_path, used_override).
    """
    primary = CLIENT_FILES[client]
    override = CLIENT_OVERRIDE_FILES[client]
    for candidate_rel, is_ov in ((override, True), (primary, False)):
        meta = prev_files.get(candidate_rel)
        if isinstance(meta, dict) and meta.get("client") == client:
            if _is_git_tracked(workspace, candidate_rel):
                continue
            return candidate_rel, is_ov
    if _is_git_tracked(workspace, primary):
        if _is_git_tracked(workspace, override):
            raise ValueError(
                f"both {primary} and {override} are tracked in Git; cannot mount {client} without dirtying tracked files"
            )
        return override, True
    return primary, False


def mount_workspace(
    workspace: str | Path,
    *,
    clients: list[str] | None = None,
    auth_mode: str = "auto",
    git_exclude: bool = True,
    skill_root: Path = SKILL_ROOT,
    env: dict[str, str] | None = None,
    which_fn: Any = shutil.which,
) -> dict[str, Any]:
    ws = _resolve_workspace(workspace)
    ws_id = _workspace_id(ws)
    selected_clients = clients if clients is not None else list(CLIENT_FILES.keys())
    runtimes = detect_runtimes(selected_clients, auth_mode=auth_mode, env=env, which_fn=which_fn)

    with _path_lock(ws):
        # Phase 1: Pre-validate state dir, ALL targets, and per-worktree git exclude paths BEFORE writing anything
        state_file = _validate_state_dir(ws)
        prev_state: dict[str, Any] = {}
        if state_file.exists():
            try:
                prev_state = json.loads(_read_exact_text(state_file))
            except (OSError, ValueError):
                prev_state = {}
        prev_files: dict[str, dict[str, Any]] = prev_state.get("files", {}) if isinstance(prev_state, dict) else {}

        git_dir: Path | None = None
        git_prefix = ""
        if git_exclude:
            git_dir = _git_worktree_dir(ws)
            if git_dir is not None:
                _worktree_exclude_paths(git_dir)
                git_prefix = _git_repo_prefix(ws)

        planned: list[dict[str, Any]] = []
        for client in selected_clients:
            rel, used_override = _select_client_rel_path(ws, client, prev_files)
            target = _ensure_safe_target(ws, rel)
            existed = target.exists()
            if existed and not target.is_file():
                raise ValueError(f"target exists and is not a regular file: {target}")
            orig_text = _read_exact_text(target) if existed else ""
            if existed:
                _validate_markers(orig_text, target)
            orig_mode = (target.stat().st_mode & 0o777) if existed else 0o644
            eol = _detect_eol(orig_text) if orig_text else "\n"
            prior_entry = prev_files.get(rel)
            if isinstance(prior_entry, dict):
                created_by_mount = bool(prior_entry.get("created", False))
                had_trailing_nl = prior_entry.get("orig_trailing_newline")
                prior_prefix = prior_entry.get("injected_prefix")
            else:
                created_by_mount = not existed
                had_trailing_nl = orig_text.endswith(("\n", "\r\n")) if existed and orig_text else None
                prior_prefix = None
            block = _render_pointer_block(client, skill_root, ws, auth_mode, runtimes[client], eol=eol)
            new_text, new_prefix = _upsert_marker_block(orig_text, block, eol)
            eff_prefix = prior_prefix if prior_prefix is not None else new_prefix
            planned.append(
                {
                    "client": client,
                    "rel": rel,
                    "used_override": used_override,
                    "target": target,
                    "existed": existed,
                    "orig_text": orig_text,
                    "orig_mode": orig_mode,
                    "new_text": new_text,
                    "created_by_mount": created_by_mount,
                    "had_trailing_nl": had_trailing_nl,
                    "injected_prefix": eff_prefix,
                    "parent_existed": target.parent.exists(),
                }
            )

        # Phase 2: Write all planned files & per-worktree exclude atomically with full rollback on failure
        written: list[dict[str, Any]] = []
        exclude_snapshot: dict[str, Any] | None = None
        files_meta: dict[str, dict[str, Any]] = dict(prev_files)
        try:
            for item in planned:
                _atomic_write_text(item["target"], item["new_text"], mode=item["orig_mode"])
                written.append(item)
                files_meta[item["rel"]] = {
                    "client": item["client"],
                    "created": item["created_by_mount"],
                    "override": item["used_override"],
                    "orig_trailing_newline": item["had_trailing_nl"],
                    "injected_prefix": item["injected_prefix"],
                }

            exclude_entries: list[str] = [f"/{_escape_gitignore_path(git_prefix + '.neon-astra/')}"]
            for rel_k, meta_v in files_meta.items():
                if isinstance(meta_v, dict) and meta_v.get("created"):
                    anchored = f"/{_escape_gitignore_path(git_prefix + rel_k)}"
                    if anchored not in exclude_entries:
                        exclude_entries.append(anchored)

            prev_ws_ids: list[str] = []
            if isinstance(prev_state, dict):
                if isinstance(prev_state.get("workspace_id"), str) and prev_state["workspace_id"]:
                    prev_ws_ids.append(prev_state["workspace_id"])
                if isinstance(prev_state.get("workspace"), str) and prev_state["workspace"]:
                    prev_ws_ids.append(_workspace_id(Path(prev_state["workspace"])))
                if isinstance(prev_state.get("prior_workspace_ids"), list):
                    for pwid in prev_state["prior_workspace_ids"]:
                        if isinstance(pwid, str) and pwid:
                            prev_ws_ids.append(pwid)
            prev_ws_ids = list(dict.fromkeys(prev_ws_ids))
            exclude_written: list[str] = []
            retained_prior_ids: list[str] = []
            if git_exclude and git_dir is not None:
                _, exclude_snapshot = _update_worktree_exclude(
                    ws, git_dir, ws_id, exclude_entries, extra_ws_ids=prev_ws_ids
                )
                exclude_written = list(exclude_entries)
            else:
                retained_prior_ids = [wid for wid in prev_ws_ids if wid != ws_id]

            merged_runtimes = dict(prev_state.get("runtimes", {}) if isinstance(prev_state, dict) else {})
            merged_runtimes.update(runtimes)
            payload: dict[str, Any] = {
                "version": VERSION,
                "mounted": True,
                "workspace": str(ws),
                "workspace_id": ws_id,
                "prior_workspace_ids": retained_prior_ids,
                "skill_root": str(skill_root),
                "auth_mode": auth_mode,
                "clients": sorted(set(prev_state.get("clients", []) if isinstance(prev_state, dict) else []) | set(selected_clients)),
                "files": files_meta,
                "git_exclude_entries": exclude_written,
                "runtimes": merged_runtimes,
                "mounted_at": _utc_now(),
            }
            _atomic_write_text(state_file, json.dumps(payload, indent=2, ensure_ascii=False) + "\n", mode=0o644)
            return payload
        except BaseException:
            _rollback_worktree_exclude(ws, exclude_snapshot)
            for item in reversed(written):
                try:
                    if item["existed"]:
                        _atomic_write_text(item["target"], item["orig_text"], mode=item["orig_mode"])
                    else:
                        item["target"].unlink(missing_ok=True)
                        if not item["parent_existed"] and item["target"].parent != ws:
                            try:
                                if not any(item["target"].parent.iterdir()):
                                    item["target"].parent.rmdir()
                            except OSError:
                                pass
                except OSError:
                    pass
            raise


def status_workspace(
    workspace: str | Path,
    *,
    env: dict[str, str] | None = None,
    which_fn: Any = shutil.which,
) -> dict[str, Any]:
    ws = _resolve_workspace(workspace)
    state_file = _mount_state_path(ws)
    saved: dict[str, Any] | None = None
    if state_file.exists():
        try:
            saved = json.loads(_read_exact_text(state_file))
        except (OSError, ValueError):
            saved = None

    present_markers: dict[str, bool] = {}
    for client, rel in CLIENT_FILES.items():
        found = False
        for candidate_rel in (rel, CLIENT_OVERRIDE_FILES[client]):
            p = ws / candidate_rel
            if p.exists() and not p.is_symlink() and p.is_file():
                txt = p.read_text(encoding="utf-8", errors="replace")
                if MARKER_START_PREFIX in txt and MARKER_END in txt:
                    found = True
                    break
        present_markers[client] = found

    auth_mode = saved.get("auth_mode", "auto") if isinstance(saved, dict) else "auto"
    if auth_mode not in VALID_AUTH_MODES:
        auth_mode = "auto"
    runtimes = detect_runtimes(list(CLIENT_FILES.keys()), auth_mode=auth_mode, env=env, which_fn=which_fn)
    return {
        "version": VERSION,
        "workspace": str(ws),
        "mounted": bool(saved) or any(present_markers.values()),
        "state_file_present": state_file.exists(),
        "auth_mode": auth_mode,
        "client_markers": present_markers,
        "runtimes": runtimes,
        "saved_state": saved,
    }


def unmount_workspace(
    workspace: str | Path,
    *,
    purge_state: bool = False,
) -> dict[str, Any]:
    ws = _resolve_workspace(workspace)
    ws_id = _workspace_id(ws)

    with _path_lock(ws):
        # Phase 1: Pre-validate state file, ALL candidate targets, and git exclude paths BEFORE mutating anything
        state_file = _validate_state_dir(ws)
        saved: dict[str, Any] = {}
        if state_file.exists():
            try:
                saved = json.loads(_read_exact_text(state_file))
            except (OSError, ValueError):
                saved = {}
        files_meta: dict[str, dict[str, Any]] = saved.get("files", {}) if isinstance(saved, dict) else {}

        candidate_rels = list(
            dict.fromkeys([*files_meta.keys(), *CLIENT_FILES.values(), *CLIENT_OVERRIDE_FILES.values()])
        )
        planned_ops: list[dict[str, Any]] = []
        skipped_tracked_files: list[str] = []
        for rel in candidate_rels:
            raw_target = ws / rel
            if raw_target.is_symlink():
                if rel in files_meta:
                    raise ValueError(f"refusing to modify symlink target: {raw_target}")
                continue
            target = _ensure_safe_target(ws, rel)
            if not target.exists() or not target.is_file():
                continue
            orig_text = _read_exact_text(target)
            if MARKER_START_PREFIX not in orig_text and MARKER_END not in orig_text:
                continue
            _validate_markers(orig_text, target)
            if _is_git_tracked(ws, rel):
                skipped_tracked_files.append(rel)
                continue
            meta = files_meta.get(rel, {})
            had_trailing_nl = meta.get("orig_trailing_newline")
            injected_prefix = meta.get("injected_prefix")
            created_by_mount = bool(meta.get("created", False))
            orig_mode = target.stat().st_mode & 0o777
            stripped = _strip_marker_block_exact(
                orig_text,
                injected_prefix=injected_prefix,
                had_trailing_newline=had_trailing_nl,
            )
            unlink_target = (stripped == "") and (created_by_mount or not meta)
            planned_ops.append(
                {
                    "rel": rel,
                    "target": target,
                    "orig_text": orig_text,
                    "stripped": stripped,
                    "orig_mode": orig_mode,
                    "unlink": unlink_target,
                }
            )

        git_dir = _git_worktree_dir(ws)
        if git_dir is not None:
            _worktree_exclude_paths(git_dir)

        orig_state_existed = state_file.exists()
        orig_state_text = _read_exact_text(state_file) if orig_state_existed else None
        orig_state_mode = (state_file.stat().st_mode & 0o777) if orig_state_existed else 0o644

        # Phase 2: All validations passed — apply document removals/rewrites, exclude cleanup, and state removal
        # with full compensating rollback on any failure.
        removed_files: list[str] = []
        cleaned_files: list[str] = []
        applied_ops: list[dict[str, Any]] = []
        exclude_cleaned = False
        exclude_snapshot: dict[str, Any] | None = None
        state_unlinked = False
        try:
            for op in planned_ops:
                target = op["target"]
                if op["unlink"]:
                    target.unlink()
                    applied_ops.append(op)
                    removed_files.append(op["rel"])
                    if target.parent != ws and target.parent.is_dir() and not target.parent.is_symlink():
                        try:
                            if not any(target.parent.iterdir()):
                                target.parent.rmdir()
                        except OSError:
                            pass
                else:
                    _atomic_write_text(target, op["stripped"], mode=op["orig_mode"])
                    applied_ops.append(op)
                    cleaned_files.append(op["rel"])

            if git_dir is not None:
                saved_ws_ids: list[str] = []
                if isinstance(saved, dict):
                    if isinstance(saved.get("workspace_id"), str) and saved["workspace_id"]:
                        saved_ws_ids.append(saved["workspace_id"])
                    if isinstance(saved.get("workspace"), str) and saved["workspace"]:
                        saved_ws_ids.append(_workspace_id(Path(saved["workspace"])))
                    if isinstance(saved.get("prior_workspace_ids"), list):
                        for pwid in saved["prior_workspace_ids"]:
                            if isinstance(pwid, str) and pwid:
                                saved_ws_ids.append(pwid)
                exclude_cleaned, exclude_snapshot = _update_worktree_exclude(
                    ws, git_dir, ws_id, [], extra_ws_ids=saved_ws_ids
                )

            if state_file.exists():
                state_file.unlink()
                state_unlinked = True

            na_dir = ws / ".neon-astra"
            state_dir_removed = False
            if na_dir.is_dir() and not na_dir.is_symlink():
                if purge_state:
                    shutil.rmtree(na_dir)
                    state_dir_removed = True
                elif not any(na_dir.iterdir()):
                    na_dir.rmdir()
                    state_dir_removed = True
        except BaseException:
            if state_unlinked and orig_state_text is not None:
                try:
                    _atomic_write_text(state_file, orig_state_text, mode=orig_state_mode)
                except OSError:
                    pass
            _rollback_worktree_exclude(ws, exclude_snapshot)
            for op in reversed(applied_ops):
                try:
                    _atomic_write_text(op["target"], op["orig_text"], mode=op["orig_mode"])
                except OSError:
                    pass
            raise

        return {
            "version": VERSION,
            "workspace": str(ws),
            "mounted": False,
            "unmounted": True,
            "removed_files": removed_files,
            "cleaned_files": cleaned_files,
            "skipped_tracked_files": skipped_tracked_files,
            "git_exclude_cleaned": exclude_cleaned,
            "state_dir_removed": state_dir_removed,
            "purge_state": purge_state,
        }

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="On-demand cross-agent mount/status/unmount for neon-astra-dev-team (zero API key required, zero residue on unmount)."
    )
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    p_mount = sub.add_parser("mount", help="Mount neon-astra-dev-team into a target workspace.")
    p_mount.add_argument("--workspace", default=".", help="Target project workspace directory (default: current directory)")
    p_mount.add_argument("--clients", default="all", help="Comma-separated clients: all | gemini | codex | claude (default: all)")
    p_mount.add_argument("--auth-mode", default="auto", choices=VALID_AUTH_MODES, help="Auth detection mode: auto | cli | api-key")
    p_mount.add_argument("--no-git-exclude", action="store_true", help="Do not update .git/info/exclude")

    p_status = sub.add_parser("status", help="Inspect mount status and detected CLI/API-key auth modes.")
    p_status.add_argument("--workspace", default=".", help="Target project workspace directory (default: current directory)")

    p_unmount = sub.add_parser("unmount", help="Cleanly unmount neon-astra-dev-team with zero Git/doc residue.")
    p_unmount.add_argument("--workspace", default=".", help="Target project workspace directory (default: current directory)")
    p_unmount.add_argument("--purge-state", action="store_true", help="Also remove .neon-astra/ (including state.db)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "mount":
            res = mount_workspace(
                args.workspace,
                clients=parse_clients(args.clients),
                auth_mode=args.auth_mode,
                git_exclude=not args.no_git_exclude,
            )
        elif args.command == "status":
            res = status_workspace(args.workspace)
        else:
            res = unmount_workspace(args.workspace, purge_state=args.purge_state)
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, **res}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
