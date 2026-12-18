"""Git inspection, managed worktrees and atomic target ref transitions."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .git_exec import git_command
from .guards import child_environment
from .ledger import StateStore
from .util import (
    decode_os_str,
    decode_paths_json,
    encode_os_str,
    encode_paths_json,
    safe_utf8_text,
)
from .verdict_stream import (
    _collect_descendants_and_kill,
    _run_cmd_with_timeout,
    _RunnerSignalInterrupt,
)


class _GitTimeoutError(Exception):
    """Raised when a git inspection/helper command exceeds the workflow wall-clock deadline."""


_GIT_DEADLINE_LOCAL = threading.local()


def _effective_git_timeout(default_timeout: float) -> float:
    dl = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
    if dl is None:
        return default_timeout
    rem = dl - time.monotonic()
    if rem <= 0.0:
        raise _GitTimeoutError("workflow wall-clock deadline exceeded during git inspection")
    return min(default_timeout, rem)


def _strip_single_eol(text: str) -> str:
    if os.name == "nt" and text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


def _wt_path(wt_dict: dict[str, Any]) -> Path:
    if wt_dict.get("path_b64"):
        return Path(decode_os_str(wt_dict["path_b64"]))
    return Path(wt_dict["path"])


def _git(repo: Path, args: list[str], check: bool = True, timeout_sec: float = 30.0) -> tuple[int, str, str]:
    eff_to = _effective_git_timeout(timeout_sec)
    rc, out, err, timed_out, _ = _run_cmd_with_timeout(
        git_command(*args), repo, eff_to, decode_errors="surrogateescape"
    )
    if timed_out:
        raise _GitTimeoutError(f"git {' '.join(args)} timed out after {eff_to:.2f}s")
    if check and rc != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({rc}): {safe_utf8_text(err.strip())}")
    return rc, out, err


def _git_toplevel(path: Path) -> Path:
    _, out, _ = _git(path, ["rev-parse", "--show-toplevel"])
    return Path(_strip_single_eol(out)).resolve()


def _git_common_dir(repo: Path) -> Path:
    _, out, _ = _git(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    return Path(_strip_single_eol(out)).resolve()


def _git_ref_sha(repo: Path, ref: str) -> str:
    _, out, _ = _git(repo, ["rev-parse", "--verify", ref])
    return out.strip()


def _git_branch(repo: Path) -> str:
    rc, out, _ = _git(repo, ["symbolic-ref", "-q", "HEAD"], check=False)
    if rc != 0:
        return "HEAD"
    ref = _strip_single_eol(out)
    if ref.startswith("refs/heads/"):
        return ref[len("refs/heads/"):]
    return ref


def _git_full_bytes(repo: Path, args: list[str], timeout_sec: float = 30.0, *, fail_on_stderr: bool = False) -> bytes:
    reg = getattr(_GIT_DEADLINE_LOCAL, "proc_registry", None)
    if reg is not None and reg.is_cancelled():
        raise _RunnerSignalInterrupt(reg.cancel_signum())
    eff_to = _effective_git_timeout(timeout_sec)
    proc_tag = f"na-git-{uuid.uuid4().hex}"
    env = child_environment()
    env["_NA_PROC_TAG"] = proc_tag
    proc = subprocess.Popen(
        git_command(*args),
        cwd=str(repo),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    pipe_inos: set[int] = set()
    for st in (proc.stdout, proc.stderr):
        if st is not None:
            try:
                pipe_inos.add(os.fstat(st.fileno()).st_ino)
            except OSError:
                pass
    registered = False
    if reg is not None:
        if not reg.add_if_active(proc.pid, (proc, proc_tag, pipe_inos)):
            _collect_descendants_and_kill(proc, proc_tag, pipe_inos)
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
            for st in (proc.stdout, proc.stderr):
                if st is not None:
                    try:
                        st.close()
                    except OSError:
                        pass
            raise _RunnerSignalInterrupt(reg.cancel_signum())
        registered = True
    try:
        out_b, err_b = proc.communicate(timeout=eff_to)
    except subprocess.TimeoutExpired as exc:
        _collect_descendants_and_kill(proc, proc_tag, pipe_inos)
        try:
            proc.communicate(timeout=2.0)
        except Exception:
            pass
        raise _GitTimeoutError(f"git {' '.join(args)} timed out after {eff_to:.2f}s") from exc
    except BaseException:
        _collect_descendants_and_kill(proc, proc_tag, pipe_inos)
        try:
            proc.wait(timeout=2.0)
        except Exception:
            pass
        for st in (proc.stdout, proc.stderr):
            if st is not None:
                try:
                    st.close()
                except OSError:
                    pass
        raise
    finally:
        if registered and reg is not None:
            reg.remove(proc.pid)
    if proc.returncode != 0:
        err = err_b.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {err}")
    if fail_on_stderr and err_b.strip():
        err = err_b.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} reported stderr warning: {err}")
    return out_b


def _path_covered_by(path: str, allowed_prefixes: set[str]) -> bool:
    p = path.rstrip("/")
    for pref in allowed_prefixes:
        pr = pref.rstrip("/")
        if pr and (p == pr or p.startswith(pr + "/")):
            return True
    return False


def _ledger_exclude_pathspec(extra_ledger_paths: set[str] | None = None) -> list[str]:
    specs = ["--", ":(top)", ":(top,exclude).neon-astra"]
    if extra_ledger_paths:
        for rel in sorted(extra_ledger_paths):
            specs.append(f":(top,literal,exclude){rel}")
    return specs


def _git_is_clean(
    repo: Path,
    *,
    exclude_ledger: bool = False,
    extra_ledger_paths: set[str] | None = None,
    allowed_untracked: set[str] | None = None,
    ignore_submodules: str = "none",
    sub_allowed_untracked: dict[str, set[str]] | None = None,
) -> bool:
    """Check entire worktree cleanliness without 2 MiB truncation, including submodules and assume-unchanged/skip-worktree."""
    pathspec = _ledger_exclude_pathspec(extra_ledger_paths) if exclude_ledger else []
    try:
        st_bytes = _git_full_bytes(
            repo,
            ["status", "--porcelain", "-z", "--untracked-files=all", f"--ignore-submodules={ignore_submodules}", *pathspec],
            fail_on_stderr=True,
        )
    except _GitTimeoutError:
        raise
    except RuntimeError:
        return False
    if st_bytes:
        if not allowed_untracked and not sub_allowed_untracked:
            return False
        tokens = st_bytes.split(b"\x00")
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if not tok:
                i += 1
                continue
            if len(tok) >= 4 and tok[:3] == b"?? " and allowed_untracked:
                rel = tok[3:].decode("utf-8", errors="surrogateescape")
                if _path_covered_by(rel, allowed_untracked):
                    i += 1
                    continue
            if len(tok) >= 4 and tok[:3] == b" M " and sub_allowed_untracked:
                rel = tok[3:].decode("utf-8", errors="surrogateescape")
                exact_allow = sub_allowed_untracked.get(rel)
                prefix = rel + "/"
                nested_allow = {k[len(prefix):]: v for k, v in sub_allowed_untracked.items() if k.startswith(prefix)}
                if exact_allow or nested_allow:
                    sub_dir = repo / rel
                    rc_d, _, _ = _git(repo, ["diff", "--quiet", "--ignore-submodules=dirty", "--", rel], check=False)
                    if rc_d == 0 and (sub_dir / ".git").exists() and _git_is_clean(
                        sub_dir,
                        allowed_untracked=exact_allow,
                        sub_allowed_untracked=nested_allow or None,
                    ):
                        i += 1
                        continue
            return False
    ls_bytes = _git_full_bytes(repo, ["ls-files", "-v", "-z", *pathspec])
    for raw in ls_bytes.split(b"\x00"):
        if raw and (chr(raw[0]).islower() or raw[0] == ord("S")):
            return False
    return True


def _git_ignored_files(repo: Path, *, exclude_ledger: bool = False, extra_ledger_paths: set[str] | None = None) -> set[str]:
    """Return ignored file/dir paths present on disk (optionally excluding .neon-astra and custom ledger files)."""
    pathspec = _ledger_exclude_pathspec(extra_ledger_paths) if exclude_ledger else []
    out = _git_full_bytes(
        repo,
        ["status", "--porcelain", "-z", "--ignored=matching", "--untracked-files=all", "--ignore-submodules=none", *pathspec],
        fail_on_stderr=True,
    )
    extra_clean = extra_ledger_paths or set()
    ignored: set[str] = set()
    for raw in out.split(b"\x00"):
        if len(raw) >= 4 and raw[:3] == b"!! ":
            rel = raw[3:].decode("utf-8", errors="surrogateescape")
            if exclude_ledger and (rel.rstrip("/") == ".neon-astra" or rel.startswith(".neon-astra/") or rel in extra_clean):
                continue
            ignored.add(rel)
    return ignored


def _path_collisions(ignored: set[str], paths: set[str]) -> list[str]:
    """Detect exact and ancestor/descendant collisions between ignored paths (including dir/) and target paths."""
    hits: set[str] = set()
    for ign in ignored:
        ign_clean = ign.rstrip("/")
        if not ign_clean:
            continue
        for p in paths:
            p_clean = p.rstrip("/")
            if p_clean == ign_clean or p_clean.startswith(ign_clean + "/") or ign_clean.startswith(p_clean + "/"):
                hits.add(p)
    return sorted(hits)


def _git_is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    rc, _, _ = _git(repo, ["merge-base", "--is-ancestor", ancestor, descendant], check=False)
    return rc == 0


def _resolve_symbolic_ref(repo: Path, ref: str) -> str:
    """Resolve symbolic refs (e.g. refs/heads/alias -> refs/heads/main) to their concrete target ref."""
    cur = ref
    for _ in range(16):
        rc, out, _ = _git(repo, ["symbolic-ref", "-q", cur], check=False)
        if rc != 0:
            break
        nxt = _strip_single_eol(out)
        if not nxt or nxt == cur:
            break
        cur = nxt
    return cur


def _worktrees_checking_out_branch(repo: Path, branch: str, *, is_full_ref: bool = False) -> list[Path]:
    """Return all worktree paths currently having the given branch (or canonical full ref) checked out."""
    raw_bytes = _git_full_bytes(repo, ["worktree", "list", "--porcelain", "-z"])
    raw_ref = branch if is_full_ref else f"refs/heads/{branch}"
    target_refs = {raw_ref, _resolve_symbolic_ref(repo, raw_ref)}
    found: list[Path] = []
    cur_path: Path | None = None
    for entry in raw_bytes.split(b"\x00"):
        if not entry:
            cur_path = None
            continue
        line = entry.decode("utf-8", errors="surrogateescape")
        if line.startswith("worktree "):
            cur_path = Path(line[9:]).resolve()
        elif line.startswith("branch ") and cur_path is not None:
            wt_ref = line[7:]
            if wt_ref in target_refs or _resolve_symbolic_ref(repo, wt_ref) in target_refs:
                found.append(cur_path)
    return found


def _registered_worktrees(repo: Path) -> set[Path]:
    raw_bytes = _git_full_bytes(repo, ["worktree", "list", "--porcelain", "-z"])
    found: set[Path] = set()
    for entry in raw_bytes.split(b"\x00"):
        if not entry:
            continue
        line = entry.decode("utf-8", errors="surrogateescape")
        if line.startswith("worktree "):
            found.add(Path(line[9:]).resolve())
    return found


def _unregister_missing_managed_worktree(repo: Path, wt_path: Path) -> bool:
    """Remove ONLY the stale Git worktree admin entry for a missing managed worktree (never global prune)."""
    if wt_path.exists():
        return False
    target = wt_path.resolve()
    wt_admin_root = _git_common_dir(repo) / "worktrees"
    if not wt_admin_root.is_dir():
        return False
    removed = False
    for adm in list(wt_admin_root.iterdir()):
        gitdir_file = adm / "gitdir"
        if not gitdir_file.is_file():
            continue
        try:
            raw_gd = _strip_single_eol(gitdir_file.read_text(encoding="utf-8", errors="surrogateescape"))
            reg_wt = Path(raw_gd).parent.resolve()
        except OSError:
            continue
        if reg_wt == target:
            shutil.rmtree(adm, ignore_errors=True)
            removed = True
    return removed


def _check_candidate_reserved_paths(
    repo: Path, integ_path: Path, base_sha: str, cand_sha: str, resolved_db: Path
) -> list[str]:
    """Reject candidate commits that modify .neon-astra/ or the SQLite ledger path inside repo."""
    stdout_bytes = _git_full_bytes(
        integ_path,
        ["diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", f"{base_sha}..{cand_sha}"],
    )
    forbidden_exact: set[str] = set()
    try:
        rel_db = resolved_db.resolve().relative_to(repo.resolve()).as_posix()
        forbidden_exact.update({rel_db, f"{rel_db}-wal", f"{rel_db}-shm", f"{rel_db}-journal"})
    except ValueError:
        pass
    offending: list[str] = []
    for raw in stdout_bytes.split(b"\x00"):
        if not raw:
            continue
        p = raw.decode("utf-8", errors="surrogateescape")
        if p == ".neon-astra" or p.startswith(".neon-astra/") or p in forbidden_exact:
            offending.append(p)
    return sorted(offending)


def _safe_delete_branch(repo: Path, branch: str, expected_shas: set[str] | None = None) -> bool:
    """Delete branch atomically ONLY if concrete (non-symbolic), not checked out in any worktree, and at an expected SHA."""
    ref = f"refs/heads/{branch}"
    rc_sym, _, _ = _git(repo, ["symbolic-ref", "-q", ref], check=False)
    if rc_sym == 0:
        return False
    if _worktrees_checking_out_branch(repo, ref, is_full_ref=True):
        return False
    rc, out, _ = _git(repo, ["rev-parse", "--verify", ref], check=False)
    if rc != 0:
        return True
    cur_sha = out.strip()
    if expected_shas is not None and cur_sha not in expected_shas:
        return False
    del_rc, _, _ = _git(repo, ["update-ref", "--no-deref", "-d", ref, cur_sha], check=False)
    return del_rc == 0


def _wt_git_dir(wt_path: Path) -> str:
    raw = _git_full_bytes(wt_path, ["rev-parse", "--path-format=absolute", "--git-dir"])
    return _strip_single_eol(raw.decode("utf-8", errors="surrogateescape"))


def heal_interrupted_git_state(wt_path: Path) -> list[str]:
    """Abort interrupted operations using this checkout's own Git metadata."""
    git_dir = Path(_wt_git_dir(wt_path))
    healed = []
    for operation, markers in (
        ("rebase", ("rebase-merge", "rebase-apply", "REBASE_MERGE", "REBASE_APPLY")),
        ("cherry-pick", ("CHERRY_PICK_HEAD",)),
        ("merge", ("MERGE_HEAD",)),
    ):
        if any((git_dir / marker).exists() for marker in markers):
            _git(wt_path, [operation, "--abort"])
            healed.append(operation)
    return healed


def _wt_descriptor(wt_path: Path, branch: str | None) -> dict[str, str]:
    gd = _wt_git_dir(wt_path)
    return {
        "branch": branch or "",
        "path": str(wt_path),
        "path_b64": encode_os_str(str(wt_path)),
        "git_dir": gd,
        "git_dir_b64": encode_os_str(gd),
    }


def _wt_expected_git_dir(wt_dict: dict[str, Any]) -> str | None:
    if wt_dict.get("git_dir_b64"):
        return decode_os_str(wt_dict["git_dir_b64"])
    return wt_dict.get("git_dir")


def _git_tree_entry(repo: Path, rev: str, path: str) -> tuple[str, str, str] | None:
    """Return (mode, obj_type, oid) for a tree entry at rev:path via git ls-tree, or None if absent."""
    rc, out, _ = _git(repo, ["--literal-pathspecs", "ls-tree", rev, "--", path], check=False)
    if rc != 0 or not out.strip():
        return None
    first = out.splitlines()[0]
    meta = first.split("	", 1)[0].split()
    if len(meta) != 3:
        return None
    return meta[0], meta[1], meta[2]


def _verify_managed_worktree_identity(repo: Path, wt_dict: dict[str, Any]) -> str | None:
    """Verify a cached worktree is still registered and matches its persisted git_dir and back-pointer."""
    wt_dir = _wt_path(wt_dict)
    resolved_wt = wt_dir.resolve()
    if resolved_wt not in _registered_worktrees(repo):
        return f"managed worktree is not registered with git: {wt_dir}"
    try:
        actual_gd = Path(_wt_git_dir(wt_dir)).resolve()
    except (RuntimeError, OSError) as exc:
        return f"managed worktree git_dir unreadable ({wt_dir}): {exc}"
    expected_gd_raw = _wt_expected_git_dir(wt_dict)
    if expected_gd_raw:
        expected_gd = Path(expected_gd_raw).resolve()
        if actual_gd != expected_gd:
            return f"managed worktree git_dir mismatch (expected {expected_gd}, got {actual_gd}); refusing to reuse or reset replacement worktree"
    gitdir_back = actual_gd / "gitdir"
    if not gitdir_back.is_file():
        return f"managed worktree git_dir missing back-pointer: {actual_gd}"
    try:
        back_raw = _strip_single_eol(gitdir_back.read_bytes().decode("utf-8", errors="surrogateescape"))
        back_parent = Path(back_raw).parent.resolve()
    except (OSError, ValueError) as exc:
        return f"managed worktree back-pointer unreadable: {exc}"
    if back_parent != resolved_wt:
        return f"managed worktree back-pointer mismatch (expected {resolved_wt}, got {back_parent})"
    return None


def _create_worktree(
    repo: Path,
    wt_path: Path,
    branch: str | None,
    start_sha: str,
    expected_branch_shas: set[str] | None = None,
    expected_git_dir: str | None = None,
) -> dict[str, str]:
    """Create worktree safely without ever force-deleting dirty, ignored, or independently advanced refs/HEADs."""
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    allowed_shas = set(expected_branch_shas) if expected_branch_shas is not None else {start_sha}
    allowed_shas.add(start_sha)
    if wt_path.exists():
        resolved_wt = wt_path.resolve()
        if resolved_wt in _registered_worktrees(repo):
            if expected_git_dir:
                actual_gd = Path(_wt_git_dir(wt_path)).resolve()
                if actual_gd != Path(expected_git_dir).resolve():
                    raise RuntimeError(
                        f"refusing to reuse or remove replacement worktree at {wt_path}: git_dir mismatch (expected {expected_git_dir}, got {actual_gd})"
                    )
            if not _git_is_clean(wt_path) or _git_ignored_files(wt_path):
                raise RuntimeError(f"refusing to overwrite dirty or ignored-file worktree: {wt_path}")
            cur_wt_head = _git_ref_sha(wt_path, "HEAD")
            if cur_wt_head == start_sha and (
                (branch is None and _git_branch(wt_path) == "HEAD")
                or (branch is not None and _git_branch(wt_path) == branch)
            ):
                return _wt_descriptor(wt_path, branch)
            if cur_wt_head not in allowed_shas:
                raise RuntimeError(f"refusing to remove worktree with unrecorded HEAD ({cur_wt_head}): {wt_path}")
            ok_rm, _ = _safe_remove_worktree(repo, wt_path, branch, allowed_shas, expected_git_dir=expected_git_dir)
            if not ok_rm:
                raise RuntimeError(f"refusing to remove existing worktree: {wt_path}")
        else:
            raise RuntimeError(f"refusing to overwrite existing unregistered path: {wt_path}")
    else:
        _unregister_missing_managed_worktree(repo, wt_path)
    if branch:
        ref = f"refs/heads/{branch}"
        rc_sym, _, _ = _git(repo, ["symbolic-ref", "-q", ref], check=False)
        if rc_sym == 0:
            raise RuntimeError(f"refusing to reuse symbolic managed branch '{branch}'")
        rc_ref, out_ref, _ = _git(repo, ["rev-parse", "--verify", ref], check=False)
        if rc_ref == 0:
            cur_ref_sha = out_ref.strip()
            if cur_ref_sha == start_sha:
                _git(repo, ["worktree", "add", str(wt_path), branch])
                return _wt_descriptor(wt_path, branch)
            if cur_ref_sha not in allowed_shas:
                raise RuntimeError(f"refusing to overwrite independently advanced branch '{branch}' ({cur_ref_sha})")
            if _worktrees_checking_out_branch(repo, ref, is_full_ref=True):
                raise RuntimeError(f"refusing to recreate branch '{branch}' checked out in another worktree")
            _git(repo, ["update-ref", "--no-deref", "-d", ref, cur_ref_sha])
        _git(repo, ["worktree", "add", "-b", branch, str(wt_path), start_sha])
    else:
        _git(repo, ["worktree", "add", "--detach", str(wt_path), start_sha])
    return _wt_descriptor(wt_path, branch)


def _safe_remove_worktree(
    repo: Path,
    wt_path: Path,
    branch: str | None = None,
    expected_branch_shas: set[str] | None = None,
    *,
    expected_git_dir: str | None = None,
) -> tuple[bool, str | None]:
    """Remove worktree ONLY if identity, branch, cleanliness, ignored files, and HEAD all match; never run global prune."""
    if wt_path.exists():
        resolved_wt = wt_path.resolve()
        if resolved_wt not in _registered_worktrees(repo):
            return False, "unregistered worktree path"
        if expected_git_dir:
            try:
                cur_gd = _wt_git_dir(wt_path)
            except RuntimeError:
                return False, "unable to verify worktree git-dir"
            if Path(cur_gd).resolve() != Path(expected_git_dir).resolve():
                return False, f"worktree git-dir mismatch (expected {expected_git_dir}, got {cur_gd})"
        cur_br = _git_branch(wt_path)
        if branch:
            if cur_br != branch and cur_br != "HEAD":
                return False, f"worktree branch mismatch (expected {branch}, got {cur_br})"
        else:
            if cur_br != "HEAD":
                return False, f"detached worktree replaced with branch {cur_br}"
        if not _git_is_clean(wt_path):
            return False, "worktree has uncommitted changes"
        ign = _git_ignored_files(wt_path)
        if ign:
            return False, f"worktree contains ignored files ({len(ign)} paths)"
        if expected_branch_shas is not None:
            try:
                if _git_ref_sha(wt_path, "HEAD") not in expected_branch_shas:
                    return False, "worktree HEAD moved to unrecorded commit"
            except RuntimeError:
                return False, "unable to verify worktree HEAD"
        rc, _, err_rm = _git(repo, ["worktree", "remove", str(wt_path)], check=False)
        if rc != 0:
            return False, f"git worktree remove failed: {err_rm.strip()}"
    else:
        _unregister_missing_managed_worktree(repo, wt_path)
    if branch:
        if not _safe_delete_branch(repo, branch, expected_branch_shas):
            return False, f"managed branch '{branch}' could not be safely deleted"
    return True, None


def _cleanup_all_worktrees(repo: Path, state: dict[str, Any], store: StateStore | None = None) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    design_anchor_sha: str | None = None
    for s1_k in ("DESIGN", "BASELINE"):
        s1_cp = state.get("completed_stages", {}).get(s1_k)
        if s1_cp and s1_cp.get("commit_sha"):
            design_anchor_sha = s1_cp["commit_sha"]
    for wt in state.get("worktrees", []):
        stage_name = f"BUILD:{wt['module']}"
        expected = {state["pre_merge_sha"]}
        if design_anchor_sha:
            expected.add(design_anchor_sha)
        cp = state.get("completed_stages", {}).get(stage_name)
        if cp and cp.get("commit_sha"):
            expected.add(cp["commit_sha"])
        if store is not None:
            lh = store.last_stage_head(state["run_id"], stage_name)
            if lh:
                expected.add(lh)
        ok_rm, reason = _safe_remove_worktree(
            repo, _wt_path(wt), wt.get("branch"), expected, expected_git_dir=_wt_expected_git_dir(wt)
        )
        if not ok_rm:
            warnings.append({"path": wt["path"], "reason": reason or "preserved"})
    integ = state.get("integration_worktree")
    if isinstance(integ, dict) and integ.get("path"):
        expected_integ = {state["pre_merge_sha"]}
        if design_anchor_sha:
            expected_integ.add(design_anchor_sha)
        if state.get("candidate_sha"):
            expected_integ.add(state["candidate_sha"])
        icp = state.get("completed_stages", {}).get("INTEGRATE")
        if icp and icp.get("commit_sha"):
            expected_integ.add(icp["commit_sha"])
        if store is not None:
            expected_integ |= store.stage_recorded_heads(state["run_id"], "INTEGRATE")
        ok_rm, reason = _safe_remove_worktree(
            repo, _wt_path(integ), integ.get("branch"), expected_integ, expected_git_dir=_wt_expected_git_dir(integ)
        )
        if not ok_rm:
            warnings.append({"path": integ["path"], "reason": reason or "preserved"})
    return warnings


def _delete_runner_ref(repo: Path, ref: str) -> None:
    rc, out, _ = _git(repo, ["rev-parse", "--verify", "-q", ref], check=False)
    if rc == 0 and out.strip():
        _git(repo, ["update-ref", "--no-deref", "-d", ref, out.strip()], check=False)


def _has_git_promotion_ownership(repo: Path, promo_ref: str, expected_sha: str) -> bool:
    rc, out, _ = _git(repo, ["rev-parse", "--verify", "-q", promo_ref], check=False)
    return rc == 0 and out.strip() == expected_sha


def _cleanup_ref_txn_locks(repo: Path, lock_refs: list[str]) -> None:
    """Remove orphaned ref lock files for exact transaction refs ONLY after git process group is dead."""
    if not lock_refs:
        return
    prev_d = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
    _GIT_DEADLINE_LOCAL.deadline = None
    try:
        common_raw = _git_full_bytes(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
        common_dir = Path(_strip_single_eol(common_raw.decode("utf-8", errors="surrogateescape")))
        for ref in lock_refs:
            if not ref or ".." in ref or ref.startswith("/"):
                continue
            lock_file = common_dir / f"{ref}.lock"
            try:
                if lock_file.is_file() and not lock_file.is_symlink():
                    lock_file.unlink()
            except OSError:
                pass
    except Exception:
        pass
    finally:
        _GIT_DEADLINE_LOCAL.deadline = prev_d


def _atomic_update_refs(
    repo: Path, instructions: bytes, timeout_sec: float = 30.0, lock_refs: list[str] | None = None
) -> None:
    reg = getattr(_GIT_DEADLINE_LOCAL, "proc_registry", None)
    if reg is not None and reg.is_cancelled():
        raise _RunnerSignalInterrupt(reg.cancel_signum())
    eff_to = _effective_git_timeout(timeout_sec)
    proc_tag = f"na-ref-{uuid.uuid4().hex}"
    env = child_environment()
    env["_NA_PROC_TAG"] = proc_tag
    proc = subprocess.Popen(
        git_command("update-ref", "--no-deref", "-z", "--stdin"),
        cwd=str(repo),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    pipe_inos: set[int] = set()
    for st in (proc.stdin, proc.stdout, proc.stderr):
        if st is not None:
            try:
                pipe_inos.add(os.fstat(st.fileno()).st_ino)
            except OSError:
                pass
    registered = False
    if reg is not None:
        if not reg.add_if_active(proc.pid, (proc, proc_tag, pipe_inos)):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
            for st in (proc.stdin, proc.stdout, proc.stderr):
                if st is not None:
                    try:
                        st.close()
                    except OSError:
                        pass
            raise _RunnerSignalInterrupt(reg.cancel_signum())
        registered = True

    def _terminate_and_reap(graceful_sec: float = 2.0) -> bool:
        had_to_kill = False
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=graceful_sec)
        except subprocess.TimeoutExpired:
            had_to_kill = True
            _collect_descendants_and_kill(proc, proc_tag, pipe_inos)
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
        for st in (proc.stdin, proc.stdout, proc.stderr):
            if st is not None:
                try:
                    st.close()
                except OSError:
                    pass
        return had_to_kill

    try:
        _out, err_b = proc.communicate(input=instructions, timeout=eff_to)
    except subprocess.TimeoutExpired as exc:
        killed = _terminate_and_reap(graceful_sec=2.0)
        if killed and proc.poll() is not None and lock_refs:
            _cleanup_ref_txn_locks(repo, lock_refs)
        raise _GitTimeoutError(f"git update-ref --stdin timed out after {eff_to:.2f}s") from exc
    except BaseException:
        killed = _terminate_and_reap(graceful_sec=1.5)
        if killed and proc.poll() is not None and lock_refs:
            _cleanup_ref_txn_locks(repo, lock_refs)
        raise
    finally:
        if registered and reg is not None:
            reg.remove(proc.pid)
        for st in (proc.stdin, proc.stdout, proc.stderr):
            if st is not None:
                try:
                    st.close()
                except OSError:
                    pass
    if proc.returncode != 0:
        err = err_b.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git update-ref --stdin failed ({proc.returncode}): {err}")


def _git_symbolic_head(repo: Path) -> str | None:
    rc, out, _ = _git(repo, ["symbolic-ref", "-q", "HEAD"], check=False)
    return _strip_single_eol(out) if rc == 0 else None


def _is_symbolic_ref(repo: Path, ref: str) -> bool:
    rc, _, _ = _git(repo, ["symbolic-ref", "-q", ref], check=False)
    return rc == 0


def _changed_gitlinks(repo: Path, old_sha: str, new_sha: str) -> list[tuple[str, str, str]]:
    """Return [(path, old_sub_sha, new_sub_sha)] for submodule gitlink (mode 160000) changes."""
    raw = _git_full_bytes(repo, ["diff-tree", "-r", "-z", "--no-renames", "--ignore-submodules=none", old_sha, new_sha])
    parts = raw.split(b"\x00")
    results: list[tuple[str, str, str]] = []
    i = 0
    while i + 1 < len(parts):
        meta = parts[i].decode("ascii", errors="replace")
        path = parts[i + 1].decode("utf-8", errors="surrogateescape")
        i += 2
        if not meta.startswith(":"):
            continue
        fields = meta[1:].split()
        if len(fields) >= 4:
            old_mode, new_mode, old_obj, new_obj = fields[0], fields[1], fields[2], fields[3]
            if old_mode == "160000" or new_mode == "160000":
                eff_new = new_obj if new_mode == "160000" else ("0" * 40)
                eff_old = old_obj if old_mode == "160000" else ("0" * 40)
                results.append((path, eff_old, eff_new))
    return results


def _preflight_changed_submodules(
    repo: Path,
    old_sha: str,
    new_sha: str,
    *,
    sub_allowed_untracked: dict[str, set[str]] | None = None,
    _prefix: str = "",
) -> list[tuple[str, Path, str, str]]:
    """Validate all populated submodule transitions before mutating refs or any submodule checkout."""
    plan: list[tuple[str, Path, str, str]] = []
    for sub_rel, old_sub_sha, new_sub_sha in _changed_gitlinks(repo, old_sha, new_sha):
        full_rel = f"{_prefix}/{sub_rel}" if _prefix else sub_rel
        sub_dir = repo / sub_rel
        if set(new_sub_sha) == {"0"}:
            if (sub_dir / ".git").exists() or (sub_dir.is_dir() and any(sub_dir.iterdir())):
                raise RuntimeError(f"populated submodule deletion or replacement is unsupported for '{safe_utf8_text(full_rel)}'")
            continue
        if not (sub_dir / ".git").exists():
            continue
        cur_sub_sha = _git_ref_sha(sub_dir, "HEAD")
        revert_sha = old_sub_sha if set(old_sub_sha) != {"0"} else cur_sub_sha
        sub_allow = sub_allowed_untracked.get(full_rel) if sub_allowed_untracked else None
        nested_sub_allow = (
            {k[len(full_rel) + 1:]: v for k, v in sub_allowed_untracked.items() if k.startswith(full_rel + "/")}
            if sub_allowed_untracked
            else None
        ) or None
        if cur_sub_sha == new_sub_sha:
            if revert_sha != new_sub_sha:
                if not _git_is_clean(sub_dir, ignore_submodules="all", allowed_untracked=sub_allow):
                    raise RuntimeError(f"populated submodule '{safe_utf8_text(full_rel)}' has uncommitted changes")
                nested_plan = _preflight_changed_submodules(
                    sub_dir, revert_sha, new_sub_sha, sub_allowed_untracked=sub_allowed_untracked, _prefix=full_rel
                )
                plan.extend(nested_plan)
            continue
        if not _git_is_clean(sub_dir, allowed_untracked=sub_allow, sub_allowed_untracked=nested_sub_allow):
            raise RuntimeError(f"populated submodule '{safe_utf8_text(full_rel)}' has uncommitted changes")
        rc_has, _, _ = _git(sub_dir, ["cat-file", "-e", f"{new_sub_sha}^{{commit}}"], check=False)
        if rc_has != 0:
            raise RuntimeError(f"populated submodule '{safe_utf8_text(full_rel)}' lacks commit {new_sub_sha}")
        sub_ignored = _git_ignored_files(sub_dir)
        if sub_ignored:
            sub_diff = _git_full_bytes(
                sub_dir, ["diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", f"{cur_sub_sha}..{new_sub_sha}"]
            )
            sub_touched = {r.decode("utf-8", errors="surrogateescape") for r in sub_diff.split(b"\x00") if r}
            sub_hits = _path_collisions(sub_ignored, sub_touched)
            if sub_hits:
                raise RuntimeError(
                    f"submodule '{safe_utf8_text(full_rel)}' would overwrite ignored local files: "
                    f"{', '.join(safe_utf8_text(h) for h in sub_hits)}"
                )
        plan.append((full_rel, sub_dir, revert_sha, new_sub_sha))
        nested_plan = _preflight_changed_submodules(
            sub_dir, revert_sha, new_sub_sha, sub_allowed_untracked=sub_allowed_untracked, _prefix=full_rel
        )
        plan.extend(nested_plan)
    return plan


def _snapshot_submodule_state(repo: Path, old_sha: str, new_sha: str) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Capture pre-promotion ignored files and symbolic HEAD refs for changed populated submodules."""
    sub_ign: dict[str, list[str]] = {}
    sub_heads: dict[str, str] = {}
    for full_rel, sub_dir, _rev, _new in _preflight_changed_submodules(repo, old_sha, new_sha):
        ign = _git_ignored_files(sub_dir)
        if ign:
            sub_ign[full_rel] = encode_paths_json(ign)
        sym = _git_symbolic_head(sub_dir)
        if sym:
            sub_heads[full_rel] = sym
    return sub_ign, sub_heads


def _decode_sub_ignored_map(raw_map: Any) -> dict[str, set[str]]:
    if not isinstance(raw_map, dict):
        return {}
    out: dict[str, set[str]] = {}
    for k, v in raw_map.items():
        if isinstance(k, str) and isinstance(v, list):
            dec = decode_paths_json(v)
            if dec:
                out[k] = dec
    return out


def _restore_submodule_head(sub_dir: Path, prev_sha: str, prev_sym: str | None) -> None:
    _git(sub_dir, ["checkout", "--no-overwrite-ignore", "--detach", prev_sha], check=False)
    if prev_sym:
        rc_ref, out_ref, _ = _git(sub_dir, ["rev-parse", "--verify", "-q", prev_sym], check=False)
        if rc_ref == 0 and out_ref.strip() == prev_sha:
            _git(sub_dir, ["symbolic-ref", "HEAD", prev_sym], check=False)


def _sync_changed_submodules(
    repo: Path,
    old_sha: str,
    new_sha: str,
    synced_out: list[tuple[Path, str, str | None]] | None = None,
    *,
    sub_allowed_untracked: dict[str, set[str]] | None = None,
    sub_restore_heads: dict[str, str] | None = None,
) -> list[tuple[Path, str, str | None]]:
    """Preflight and synchronize populated submodule checkouts with incremental rollback tracking and branch re-attachment."""
    plan = _preflight_changed_submodules(repo, old_sha, new_sha, sub_allowed_untracked=sub_allowed_untracked)
    synced = synced_out if synced_out is not None else []
    for sub_rel, sub_dir, revert_sha, new_sub_sha in plan:
        orig_sym = _git_symbolic_head(sub_dir)
        rc_co, _, co_err = _git(sub_dir, ["checkout", "--no-overwrite-ignore", "--detach", new_sub_sha], check=False)
        if rc_co != 0:
            for prev_dir, prev_sha, prev_sym in reversed(synced):
                _restore_submodule_head(prev_dir, prev_sha, prev_sym)
            synced.clear()
            raise RuntimeError(f"submodule '{safe_utf8_text(sub_rel)}' checkout failed: {co_err.strip()}")
        if sub_restore_heads and sub_rel in sub_restore_heads:
            saved_sym = sub_restore_heads[sub_rel]
            rc_ref, out_ref, _ = _git(sub_dir, ["rev-parse", "--verify", "-q", saved_sym], check=False)
            if rc_ref == 0 and out_ref.strip() == new_sub_sha:
                _git(sub_dir, ["symbolic-ref", "HEAD", saved_sym], check=False)
        synced.append((sub_dir, revert_sha, orig_sym))
    return synced


def _build_ref_txn_bytes(
    target_ref: str, new_sha: str, old_sha: str, *, promo_ref: str | None = None, delete_promo_ref: bool = False
) -> bytes:
    tr_b = os.fsencode(target_ref)
    ns_b = new_sha.encode("ascii")
    os_b = old_sha.encode("ascii")
    parts = [b"start\x00", b"update " + tr_b + b"\x00" + ns_b + b"\x00" + os_b + b"\x00"]
    if promo_ref:
        pr_b = os.fsencode(promo_ref)
        if delete_promo_ref:
            parts.append(b"delete " + pr_b + b"\x00\x00")
        else:
            parts.append(b"update " + pr_b + b"\x00" + ns_b + b"\x00\x00")
    parts.extend([b"prepare\x00", b"commit\x00"])
    return b"".join(parts)


def _transition_target_ref_safe(
    repo: Path,
    target_ref: str,
    old_sha: str,
    new_sha: str,
    *,
    op_name: str,
    require_ff: bool = False,
    allowed_untracked: set[str] | None = None,
    extra_ledger_paths: set[str] | None = None,
    promo_ref: str | None = None,
    delete_promo_ref: bool = False,
    sub_allowed_untracked: dict[str, set[str]] | None = None,
    sub_restore_heads: dict[str, str] | None = None,
) -> None:
    """Atomic expected-old-SHA ref transition bound strictly to a canonical refs/heads/... target ref."""
    if not target_ref.startswith("refs/heads/"):
        raise RuntimeError(f"{op_name} aborted: target ref '{target_ref}' must be under refs/heads/")
    rc_sym, _, _ = _git(repo, ["symbolic-ref", "-q", target_ref], check=False)
    if rc_sym == 0:
        raise RuntimeError(f"{op_name} aborted: resolved target ref '{target_ref}' became symbolic")
    cur_ref_sha = _git_ref_sha(repo, target_ref)
    if cur_ref_sha != old_sha:
        raise RuntimeError(f"{op_name} aborted: {target_ref} moved from {old_sha} to {cur_ref_sha}")
    if require_ff and not _git_is_ancestor(repo, old_sha, new_sha):
        raise RuntimeError(f"{op_name} aborted: {new_sha} is not a fast-forward descendant of {old_sha}")

    checked_out = _worktrees_checking_out_branch(repo, target_ref, is_full_ref=True)
    other_wts = [p for p in checked_out if p != repo]
    if other_wts:
        raise RuntimeError(f"{op_name} aborted: {target_ref} checked out in another worktree: {other_wts[0]}")

    is_here = repo in checked_out
    if is_here:
        head_sym = _git_symbolic_head(repo)
        if not head_sym or _resolve_symbolic_ref(repo, head_sym) != target_ref:
            raise RuntimeError(f"{op_name} aborted: HEAD switched away from '{target_ref}'")
        if not _git_is_clean(
            repo,
            exclude_ledger=True,
            extra_ledger_paths=extra_ledger_paths,
            allowed_untracked=allowed_untracked,
            sub_allowed_untracked=sub_allowed_untracked,
        ):
            raise RuntimeError(f"{op_name} aborted: uncommitted local changes on '{target_ref}'")
        ignored = _git_ignored_files(repo, exclude_ledger=True, extra_ledger_paths=extra_ledger_paths)
        if ignored:
            diff_bytes = _git_full_bytes(
                repo, ["diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", f"{old_sha}..{new_sha}"]
            )
            touched = {r.decode("utf-8", errors="surrogateescape") for r in diff_bytes.split(b"\x00") if r}
            collisions = _path_collisions(ignored, touched)
            if collisions:
                raise RuntimeError(
                    f"{op_name} aborted: would overwrite ignored local files: "
                    f"{', '.join(safe_utf8_text(c) for c in collisions)}"
                )
        _preflight_changed_submodules(repo, old_sha, new_sha, sub_allowed_untracked=sub_allowed_untracked)

    def _revert_ref_suspended() -> None:
        prev_d = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
        _GIT_DEADLINE_LOCAL.deadline = None
        try:
            rev_txn = _build_ref_txn_bytes(target_ref, old_sha, new_sha, promo_ref=promo_ref, delete_promo_ref=True)
            _atomic_update_refs(repo, rev_txn, timeout_sec=30.0)
        except Exception:
            _git(repo, ["update-ref", "--no-deref", target_ref, old_sha, new_sha], check=False)
            if promo_ref:
                _delete_runner_ref(repo, promo_ref)
        finally:
            _GIT_DEADLINE_LOCAL.deadline = prev_d

    txn_lock_refs = [r for r in (target_ref, promo_ref) if r]
    txn_bytes = _build_ref_txn_bytes(target_ref, new_sha, old_sha, promo_ref=promo_ref, delete_promo_ref=delete_promo_ref)
    try:
        _atomic_update_refs(repo, txn_bytes, lock_refs=txn_lock_refs)
    except _GitTimeoutError as gt_exc:
        # P0-02: Ref transaction timed out; suspend deadline, reconcile actual ref state, and preserve _GitTimeoutError
        prev_d = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
        _GIT_DEADLINE_LOCAL.deadline = None
        try:
            post_sha = _git_ref_sha(repo, target_ref)
            if post_sha == new_sha:
                if op_name == "promotion":
                    _revert_ref_suspended()
                    recheck = _git_ref_sha(repo, target_ref)
                    if recheck != old_sha:
                        raise RuntimeError(f"promotion timed out after moving {target_ref} to {new_sha} and revert failed (now {recheck})") from gt_exc
                    raise _GitTimeoutError(f"promotion timed out during ref transaction and was cleanly reverted to {old_sha}") from gt_exc
                # For rollback, ref already moved to rollback target; continue to checkout sync below!
            else:
                raise _GitTimeoutError(f"{op_name} timed out before committing {target_ref} (still {post_sha})") from gt_exc
        finally:
            _GIT_DEADLINE_LOCAL.deadline = prev_d

    if is_here:
        prev_d2 = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
        _GIT_DEADLINE_LOCAL.deadline = None
        try:
            head_sym = _git_symbolic_head(repo)
            if not head_sym or _resolve_symbolic_ref(repo, head_sym) != target_ref:
                _revert_ref_suspended()
                raise RuntimeError(f"{op_name} aborted: HEAD switched away from '{target_ref}' concurrently")
            # Capture added/deleted paths before checkout so partial/un-unlinked failures can be verified & fully reverted
            added_paths: list[str] = [
                r.decode("utf-8", errors="surrogateescape")
                for r in _git_full_bytes(
                    repo, ["diff", "--diff-filter=A", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", f"{old_sha}..{new_sha}"]
                ).split(b"\x00")
                if r
            ]
            deleted_paths: list[str] = [
                r.decode("utf-8", errors="surrogateescape")
                for r in _git_full_bytes(
                    repo, ["diff", "--diff-filter=D", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", f"{old_sha}..{new_sha}"]
                ).split(b"\x00")
                if r
            ]

            def _revert_partial_checkout() -> None:
                # 1. Reset index to old_sha without -u so read-only worktree dirs cannot abort index rollback
                _git(repo, ["read-tree", "--reset", old_sha], check=False)
                # 2. Remove any files newly created by the failed checkout
                for ap in added_paths:
                    ap_path = repo / ap
                    if ap_path.exists() or ap_path.is_symlink():
                        try:
                            if ap_path.is_dir() and not ap_path.is_symlink():
                                shutil.rmtree(ap_path)
                            else:
                                ap_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        cur_p = ap_path.parent
                        while cur_p != repo and cur_p.is_dir():
                            try:
                                if not any(cur_p.iterdir()):
                                    cur_p.rmdir()
                                    cur_p = cur_p.parent
                                else:
                                    break
                            except OSError:
                                break
                # 3. Restore any missing files, then force-restore only files that actually differ from old_sha
                _git(repo, ["checkout-index", "-a"], check=False)
                dirty_bytes = _git_full_bytes(repo, ["diff-files", "--name-only", "-z"])
                dirty_paths = [r.decode("utf-8", errors="surrogateescape") for r in dirty_bytes.split(b"\x00") if r]
                if dirty_paths:
                    _git(repo, ["checkout-index", "-f", "--", *dirty_paths], check=False)

            rc_rt, _rt_out, rt_err = _git(repo, ["read-tree", "-m", "-u", old_sha, new_sha], check=False)
            added_dir_prefixes: set[str] = set()
            for ap in added_paths:
                parts = ap.split("/")
                for idx in range(1, len(parts)):
                    added_dir_prefixes.add("/".join(parts[:idx]))
            def _exists_without_symlink_traverse(rel_path: str) -> bool:
                parts = [p for p in rel_path.split("/") if p]
                if not parts:
                    return False
                cur = repo
                for part in parts[:-1]:
                    cur = cur / part
                    if cur.is_symlink() or not cur.is_dir():
                        return False
                leaf = cur / parts[-1]
                return os.path.lexists(leaf)

            stale_deleted = [
                dp for dp in deleted_paths
                if not (dp in added_dir_prefixes and (repo / dp).is_dir() and not (repo / dp).is_symlink())
                and _exists_without_symlink_traverse(dp)
            ]
            rt_warn_err = rt_err.strip()
            checkout_failed = (rc_rt != 0) or bool(stale_deleted) or ("unable to unlink" in rt_warn_err.lower()) or ("unable to create" in rt_warn_err.lower())
            if checkout_failed:
                _revert_partial_checkout()
                _revert_ref_suspended()
                detail_err = rt_warn_err or (f"failed to remove deleted paths: {', '.join(stale_deleted[:5])}" if stale_deleted else "read-tree failed")
                raise RuntimeError(f"{op_name} aborted: checkout update failed ({detail_err})")
            synced_subs: list[tuple[Path, str, str | None]] = []
            try:
                _sync_changed_submodules(
                    repo,
                    old_sha,
                    new_sha,
                    synced_out=synced_subs,
                    sub_allowed_untracked=sub_allowed_untracked,
                    sub_restore_heads=sub_restore_heads,
                )
            except Exception as sub_exc:
                for sub_dir, prev_sub_sha, prev_sub_sym in reversed(synced_subs):
                    _restore_submodule_head(sub_dir, prev_sub_sha, prev_sub_sym)
                _revert_partial_checkout()
                _revert_ref_suspended()
                raise RuntimeError(f"{op_name} aborted: submodule sync failed ({sub_exc})") from sub_exc
        finally:
            _GIT_DEADLINE_LOCAL.deadline = prev_d2

    prev_d3 = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
    _GIT_DEADLINE_LOCAL.deadline = None
    try:
        actual_sha = _git_ref_sha(repo, target_ref)
    finally:
        _GIT_DEADLINE_LOCAL.deadline = prev_d3
    if actual_sha != new_sha:
        raise RuntimeError(f"{op_name} failed: '{target_ref}' is at {actual_sha}, expected {new_sha}")


def _sync_base_branch(
    repo: Path, branch: str, target_ref: str, base_sha: str, db_path: Path, extra_ledger_paths: set[str]
) -> str:
    if "origin" not in _git(repo, ["remote"])[1].splitlines():
        return base_sha
    if not _git_is_clean(repo, exclude_ledger=True, extra_ledger_paths=extra_ledger_paths):
        raise RuntimeError("--sync-main requires a clean worktree")
    _git(repo, ["fetch", "origin", f"refs/heads/{branch}"])
    fetched = _git_ref_sha(repo, "FETCH_HEAD")
    if _git_is_ancestor(repo, fetched, base_sha):
        return base_sha
    if _check_candidate_reserved_paths(repo, repo, base_sha, fetched, db_path):
        raise RuntimeError("--sync-main would change reserved workflow paths")
    _transition_target_ref_safe(
        repo, target_ref, base_sha, fetched, op_name="--sync-main",
        require_ff=True, extra_ledger_paths=extra_ledger_paths,
    )
    return fetched


def _promote_target_safe(
    repo: Path,
    target_ref: str,
    old_sha: str,
    new_sha: str,
    extra_ledger_paths: set[str] | None = None,
    promo_ref: str | None = None,
) -> None:
    _transition_target_ref_safe(
        repo,
        target_ref,
        old_sha,
        new_sha,
        op_name="promotion",
        require_ff=True,
        extra_ledger_paths=extra_ledger_paths,
        promo_ref=promo_ref,
        delete_promo_ref=False,
    )


def _rollback_target_safe(
    repo: Path,
    target_ref: str,
    expected_promoted_sha: str,
    rollback_sha: str,
    allowed_untracked: set[str] | None = None,
    extra_ledger_paths: set[str] | None = None,
    promo_ref: str | None = None,
    sub_allowed_untracked: dict[str, set[str]] | None = None,
    sub_restore_heads: dict[str, str] | None = None,
) -> None:
    prev_dl = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
    _GIT_DEADLINE_LOCAL.deadline = None
    try:
        _transition_target_ref_safe(
            repo,
            target_ref,
            expected_promoted_sha,
            rollback_sha,
            op_name="rollback",
            require_ff=False,
            allowed_untracked=allowed_untracked,
            extra_ledger_paths=extra_ledger_paths,
            promo_ref=promo_ref,
            delete_promo_ref=True,
            sub_allowed_untracked=sub_allowed_untracked,
            sub_restore_heads=sub_restore_heads,
        )
    finally:
        _GIT_DEADLINE_LOCAL.deadline = prev_dl
