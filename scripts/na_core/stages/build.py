"""Module builds and integration stages."""

from __future__ import annotations

import concurrent.futures
import json
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import guards
from ..git_cas import (
    _GIT_DEADLINE_LOCAL,
    _check_candidate_reserved_paths,
    _create_worktree,
    _git,
    _git_branch,
    _git_full_bytes,
    _git_ignored_files,
    _git_is_ancestor,
    _git_is_clean,
    _git_ref_sha,
    _git_tree_entry,
    _GitTimeoutError,
    _registered_worktrees,
    _safe_remove_worktree,
    _verify_managed_worktree_identity,
    _wt_expected_git_dir,
    _wt_path,
)
from ..git_exec import git_command
from ..util import build_input_sha, cmd_fingerprint
from ..verdict_stream import (
    _run_cmd_with_timeout,
)
from .common import (
    _INTEGRATION_STAGES,
    EXIT_CIRCUIT_BREAKER,
    EXIT_FAILED,
    EXIT_MERGE_CONFLICT,
    _chain_fingerprint,
    _has_cmd,
    _normalize_modules,
    _Result,
)

if TYPE_CHECKING:
    from ..workflow_context import _Workflow


def _setup_module_worktrees(ctx: _Workflow, build_base: str) -> None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    # Stage 2: Isolated git worktrees + parallel module builds (unique slugs guaranteed)
    if not state["worktrees"]:
        state["current_stage"] = "BUILD"
        wt_root = repo / ".neon-astra" / "worktrees" / state["run_id"]
        mod_pairs = _normalize_modules(state["modules"])
        created = []
        for raw_mod, slug in mod_pairs:
            wt = _create_worktree(repo, wt_root / slug, f"na/{state['run_id']}/{slug}", build_base)
            created.append({"module": raw_mod, "slug": slug, **wt})
        state["worktrees"] = created
        store.save_run(state)


def _check_module_claims(ctx: _Workflow, wt: dict, head_sha: str) -> tuple[str, str, dict[str, Any]] | None:
    if ctx.dry_run_only:
        return None
    claims = ctx.store.list_claims(run_id=ctx.state["run_id"])
    if not claims and not ctx.enforce_claims:
        return None
    ok_c, msg_c, touched = guards.verify_module_file_claims(
        _wt_path(wt), ctx.build_base_sha, head_sha, wt["module"], claims,
        enforce_claims=ctx.enforce_claims, git_fn=_git, case_insensitive=ctx.case_insensitive,
    )
    if not ok_c:
        return ("FILE_CLAIM_VIOLATION", str(msg_c), {"module": wt["module"], "touched": touched})
    return None


def _build_module(ctx: _Workflow, wt: dict, design_anchor: str) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    build_base = ctx.build_base_sha
    is_parallel_build = len(state["worktrees"]) > 1
    store.check_handoff(state["run_id"])
    wt_dir = _wt_path(wt)
    eff_cmd = ctx.build_command(wt)
    stage_name = f"BUILD:{wt['module']}"

    def _mod_fail(err_msg: str, audit_d: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if is_parallel_build:
            store.save_run(state, audit=audit_d)
            return EXIT_FAILED, {"status": "FAILED", "error": err_msg, "stage": stage_name}
        state["current_stage"] = stage_name
        state["status"] = "FAILED"
        state["error"] = err_msg
        store.save_run(state, audit=audit_d)
        return EXIT_FAILED, state

    if not ctx.dry_run_only and not _has_cmd(eff_cmd):
        return _mod_fail(f"{stage_name} requires a command", {"stage": stage_name, "event": "MISSING_REQUIRED_CMD"})
    fp = _chain_fingerprint(eff_cmd, ctx.fallback_dev_cmd)
    cached = state["completed_stages"].get(stage_name)
    if not wt_dir.is_dir():
        recreate_sha = (cached.get("commit_sha") if cached else None) or build_base
        expected_shas = {state["pre_merge_sha"], build_base}
        if cached and cached.get("commit_sha"):
            expected_shas.add(cached["commit_sha"])
        lh = store.last_stage_head(state["run_id"], stage_name)
        if lh:
            expected_shas.add(lh)
        try:
            new_wt_desc = _create_worktree(repo, wt_dir, wt.get("branch") or None, recreate_sha, expected_shas)
            wt["git_dir"] = new_wt_desc["git_dir"]
            wt["git_dir_b64"] = new_wt_desc["git_dir_b64"]
            store.save_run(state)
        except RuntimeError as exc:
            return _mod_fail(
                f"{stage_name} managed worktree missing and could not be recovered: {exc}",
                {"stage": stage_name, "event": "MISSING_WORKTREE", "detail": {"error": str(exc)}},
            )
    else:
        wt_id_err = _verify_managed_worktree_identity(repo, wt)
        if wt_id_err:
            return _mod_fail(
                f"{stage_name} {wt_id_err}",
                {"stage": stage_name, "event": "WORKTREE_IDENTITY_MISMATCH", "detail": {"error": wt_id_err}},
            )
        if ctx.resume_run_id:
            ctx.heal_worktree(stage_name, wt_dir)
    cur_head = _git_ref_sha(wt_dir, "HEAD")
    is_cached_valid = bool(
        cached
        and cached.get("cmd_fingerprint") == fp
        and cached.get("input_sha") == design_anchor
        and cached.get("commit_sha") == cur_head
        and (ctx.dry_run_only or _git_is_clean(wt_dir))
    )
    if not is_cached_valid and (not ctx.dry_run_only or ctx.fallback_dev_cmd is not None):
        if not _git_is_clean(wt_dir) or _git_ignored_files(wt_dir):
            return _mod_fail(
                f"{stage_name} worktree has uncommitted or ignored local files before rebuild: {wt_dir}",
                {"stage": stage_name, "event": "DIRTY_WORKTREE", "head": cur_head},
            )
        cur_wt_branch = _git_branch(wt_dir)
        if cur_wt_branch not in {wt.get("branch"), "HEAD"}:
            return _mod_fail(
                f"{stage_name} worktree switched to unexpected branch '{cur_wt_branch}'; refusing to rewind",
                {"stage": stage_name, "event": "UNEXPECTED_WORKTREE_BRANCH"},
            )
        if cur_head != build_base:
            known_shas = {s for s in (cached.get("commit_sha") if cached else None, store.last_stage_head(state["run_id"], stage_name)) if s}
            if cur_head in known_shas:
                _git(wt_dir, ["reset", "--hard", build_base])
            else:
                return _mod_fail(
                    f"{stage_name} worktree HEAD ({cur_head}) has unrecorded manual commit; refusing to ship or overwrite",
                    {"stage": stage_name, "event": "UNEXPECTED_WORKTREE_COMMIT"},
                )

    return ctx.run_stage(
        stage_name,
        eff_cmd,
        wt_dir,
        input_sha=design_anchor,
        fallback_cmd=ctx.fallback_dev_cmd,
        env_extra={
            "NA_STAGE": "BUILD",
            "NA_MODULE": wt["module"],
            "NA_BRANCH": wt["branch"],
            "NA_WORKTREE": str(wt_dir),
            "NA_RUN_ID": state["run_id"],
            "NA_BASE_SHA": build_base,
            "NA_PRE_MERGE_SHA": state["pre_merge_sha"],
        },
        require_clean_commit=not ctx.dry_run_only,
        require_cmd=not ctx.dry_run_only,
        downstream_stages=_INTEGRATION_STAGES,
        post_validate=lambda head: _check_module_claims(ctx, wt, head),
        defer_terminal=is_parallel_build,
    )


def _run_module_builds(ctx: _Workflow, design_anchor: str) -> _Result | None:
    state, store = ctx.state, ctx.store
    is_parallel_build = len(state["worktrees"]) > 1

    def _run_module_build(wt: dict[str, str]) -> tuple[int, dict[str, Any]] | None:
        _GIT_DEADLINE_LOCAL.deadline = ctx.workflow_deadline_mono
        try:
            return _build_module(ctx, wt, design_anchor)
        except _GitTimeoutError as gt_exc:
            if is_parallel_build:
                return EXIT_CIRCUIT_BREAKER, {"status": "TRIPPED_TIMEOUT", "error": str(gt_exc)}
            raise
        finally:
            if is_parallel_build:
                _GIT_DEADLINE_LOCAL.deadline = None

    if is_parallel_build:
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(state["worktrees"])))
        try:
            futs = [(idx, pool.submit(_run_module_build, wt)) for idx, wt in enumerate(state["worktrees"])]
            outcomes: list[tuple[int, int, str, str]] = []
            for idx, fut in futs:
                res = fut.result()
                if res:
                    rc_w, info_w = res
                    outcomes.append((idx, rc_w, str(info_w.get("status", "FAILED")), str(info_w.get("error", ""))))
        except BaseException:
            ctx.proc_registry.kill_all()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        # Also check cumulative breaker after joining all workers
        hit_post = ctx._check_breaker_reason()
        if hit_post:
            outcomes.append((len(state["worktrees"]), EXIT_CIRCUIT_BREAKER, hit_post[0], hit_post[1]))
        if outcomes:
            prio = {"TRIPPED_TIMEOUT": 0, "TRIPPED_BUDGET": 1, "TRIPPED_MAX_ITERATIONS": 2, "FAILED": 3}
            outcomes.sort(key=lambda x: (prio.get(x[2], 99), x[0]))
            index, win_rc, win_status, win_err = outcomes[0]
            ctx.sync_elapsed()
            state["current_stage"] = (
                f"BUILD:{state['worktrees'][index]['module']}" if index < len(state["worktrees"]) else "BUILD"
            )
            state["status"] = win_status
            state["error"] = win_err
            store.save_run(state, audit={"stage": "BUILD", "event": win_status, "detail": {"reason": win_err, "usage": state["usage"]}})
            return win_rc, state
    else:
        res = _run_module_build(state["worktrees"][0])
        if res:
            return res


def _merge_modules(ctx: _Workflow, integ_path: Path, build_shas: dict[str, str]) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    for wt in state["worktrees"]:
        store.check_handoff(state["run_id"])
        tripped_pre_m = ctx.check_breakers("INTEGRATE")
        if tripped_pre_m:
            _safe_remove_worktree(repo, integ_path, None)
            state["integration_worktree"] = None
            store.save_run(state)
            return tripped_pre_m
        rem_int = ctx.remaining_wall_sec()
        if rem_int <= 0.0:
            _safe_remove_worktree(repo, integ_path, None)
            state["integration_worktree"] = None
            return ctx.trip_breaker("TRIPPED_TIMEOUT", f"INTEGRATE insufficient remaining wall time ({rem_int:.3f}s)", "INTEGRATE")
        merge_timeout = min(state["limits"]["step_timeout_seconds"], rem_int)
        sha = build_shas[wt["module"]]
        rc, _out, _err, merge_timed_out, _dur = _run_cmd_with_timeout(
            git_command("merge", "--no-ff", "--no-edit", sha),
            integ_path,
            merge_timeout,
            decode_errors="surrogateescape",
            use_subreaper=True,
            proc_registry=ctx.proc_registry,
        )
        if merge_timed_out:
            _git(integ_path, ["merge", "--abort"], check=False)
            _safe_remove_worktree(repo, integ_path, None)
            state["integration_worktree"] = None
            return ctx.trip_breaker("TRIPPED_TIMEOUT", f"INTEGRATE merge on {wt['module']} exceeded timeout ({merge_timeout:.2f}s)", "INTEGRATE")
        if rc != 0:
            try:
                unmerged_b = _git_full_bytes(integ_path, ["diff", "--name-only", "--diff-filter=U", "-z"])
                conflicts = sorted(tok.decode("utf-8", errors="surrogateescape") for tok in unmerged_b.split(b"\x00") if tok)
            except RuntimeError:
                conflicts = []
            _git(integ_path, ["merge", "--abort"], check=False)
            _safe_remove_worktree(repo, integ_path, None)
            state["integration_worktree"] = None
            ctx.sync_elapsed()
            tripped_post_m = ctx.check_breakers("INTEGRATE")
            if tripped_post_m:
                return tripped_post_m
            if conflicts:
                state["status"] = "BLOCKED_MERGE_CONFLICT"
                state["error"] = f"Merge conflict on {wt['module']} ({sha}): {', '.join(conflicts)}"
                state["merge_conflicts"] = {"module": wt["module"], "sha": sha, "files": conflicts}
                store.save_run(state, audit={"stage": "INTEGRATE", "event": "MERGE_CONFLICT", "detail": state["merge_conflicts"]})
                return EXIT_MERGE_CONFLICT, state
            err_msg = (_err or _out).strip()[:400]
            state["status"] = "FAILED"
            state["error"] = f"git merge failed on {wt['module']} ({sha}) without conflict markers: {err_msg}"
            store.save_run(state, audit={"stage": "INTEGRATE", "event": "MERGE_FAILED", "detail": {"module": wt["module"], "sha": sha, "error": err_msg}})
            return EXIT_FAILED, state
        step_head = _git_ref_sha(integ_path, "HEAD")
        ctx.sync_elapsed()
        store.save_run(
            state,
            audit={"stage": "INTEGRATE", "event": "INTEGRATE_STEP", "exit_code": 0, "head": step_head, "detail": {"module": wt["module"]}},
        )


def _commit_integration(ctx: _Workflow, integ_path: Path, build_shas: dict[str, str], integ_fp: str) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    build_base = ctx.build_base_sha
    cand_sha = _git_ref_sha(integ_path, "HEAD")
    for mod, sha in build_shas.items():
        if not _git_is_ancestor(integ_path, sha, cand_sha):
            state["status"] = "FAILED"
            state["error"] = f"integrated candidate {cand_sha} missing module {mod} commit {sha}"
            store.save_run(state)
            return EXIT_FAILED, state
    offending_paths = _check_candidate_reserved_paths(repo, integ_path, state["pre_merge_sha"], cand_sha, store.db_path)
    if offending_paths:
        state["status"] = "FAILED"
        state["error"] = f"candidate modifies reserved state/ledger paths: {', '.join(offending_paths)}"
        store.save_run(state, audit={"stage": "INTEGRATE", "event": "LEDGER_PATH_POLLUTION", "head": cand_sha, "detail": {"paths": offending_paths}})
        return EXIT_FAILED, state
    def _design_md_modified_in_history(git_cwd: Path, since_sha: str, until_sha: str) -> bool:
        if not since_sha or since_sha == until_sha:
            return False
        rc_hl, out_hl, _ = _git(
            git_cwd,
            ["log", "--format=%H", "--full-history", "-m", "-n", "1", f"{since_sha}..{until_sha}", "--", "DESIGN.md"],
            check=False,
        )
        return rc_hl != 0 or bool(out_hl.strip())

    locked_dm_sha = state.get("policy", {}).get("design_md_blob_sha")
    if locked_dm_sha:
        locked_dm_mode = state.get("policy", {}).get("design_md_mode")
        cand_dm_ent = _git_tree_entry(integ_path, cand_sha, "DESIGN.md")
        dm_ok = (
            cand_dm_ent is not None
            and cand_dm_ent[0] in ("100644", "100755")
            and cand_dm_ent[1] == "blob"
            and cand_dm_ent[2] == locked_dm_sha
            and (not locked_dm_mode or cand_dm_ent[0] == locked_dm_mode)
            and not _design_md_modified_in_history(integ_path, build_base, cand_sha)
        )
        if not dm_ok:
            state["status"] = "FAILED"
            state["error"] = "locked DESIGN.md was modified, replaced, or deleted in candidate; pause for explicit user approval to reopen design"
            store.save_run(state, audit={"stage": "INTEGRATE", "event": "LOCKED_DESIGN_MODIFIED", "head": cand_sha})
            return EXIT_FAILED, state
    state["candidate_sha"] = cand_sha
    state["merge_conflicts"] = None
    store.commit_stage_completion(
        state,
        "INTEGRATE",
        input_sha=build_base,
        commit_sha=cand_sha,
        cmd_fingerprint=integ_fp,
        audit={"stage": "INTEGRATE", "event": "INTEGRATE_OK", "head": cand_sha},
    )


def _stage_build_and_merge(ctx: _Workflow) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    checkpoint = state["completed_stages"][ctx.design_stage]
    build_base = ctx.build_base_sha
    design_anchor = build_input_sha(build_base, checkpoint["stdout_sha256"])
    _setup_module_worktrees(ctx, build_base)
    result = _run_module_builds(ctx, design_anchor)
    if result:
        return result

    # Stage 2.5: Atomic integration merging immutable BUILD:<module>.commit_sha (never mutable branch names)
    store.check_handoff(state["run_id"])
    build_shas = {wt["module"]: state["completed_stages"][f"BUILD:{wt['module']}"]["commit_sha"] for wt in state["worktrees"]}
    integ_fp = cmd_fingerprint(json.dumps(build_shas, sort_keys=True))
    integ_cached = state["completed_stages"].get("INTEGRATE")
    integ_info = state.get("integration_worktree")
    managed_integration = (
        isinstance(integ_info, dict)
        and _wt_path(integ_info).is_dir()
        and _verify_managed_worktree_identity(repo, integ_info) is None
    )
    if ctx.resume_run_id and managed_integration:
        ctx.heal_worktree("INTEGRATE", _wt_path(integ_info))
    integ_valid = (
        integ_cached
        and integ_cached.get("cmd_fingerprint") == integ_fp
        and integ_cached.get("input_sha") == build_base
        and managed_integration
        and _git_is_clean(_wt_path(integ_info))
        and not _git_ignored_files(_wt_path(integ_info))
        and _git_ref_sha(_wt_path(integ_info), "HEAD") == integ_cached.get("commit_sha")
    )
    if not integ_valid:
        blocked = ctx.start_iteration("INTEGRATE")
        if blocked:
            return blocked
        store.invalidate_stages(state, _INTEGRATION_STAGES)
        state["current_stage"] = "INTEGRATE"
        store.save_run(state)
        integ_path = repo / ".neon-astra" / "worktrees" / state["run_id"] / "_integrate"
        if (
            isinstance(integ_info, dict)
            and _wt_path(integ_info).is_dir()
            and _wt_path(integ_info).resolve() in _registered_worktrees(repo)
            and _git_ignored_files(_wt_path(integ_info))
        ):
            integ_path = repo / ".neon-astra" / "worktrees" / state["run_id"] / f"_integrate_r{int(state.get('resumed_count', 0))}_{uuid.uuid4().hex[:6]}"
        expected_integ_shas = {state["pre_merge_sha"], build_base}
        if state.get("candidate_sha"):
            expected_integ_shas.add(state["candidate_sha"])
        if integ_cached and integ_cached.get("commit_sha"):
            expected_integ_shas.add(integ_cached["commit_sha"])
        expected_integ_shas |= store.stage_recorded_heads(state["run_id"], "INTEGRATE")
        if integ_path.exists() and integ_path.resolve() in _registered_worktrees(repo) and _git_is_clean(integ_path):
            cur_ih = _git_ref_sha(integ_path, "HEAD")
            if cur_ih not in expected_integ_shas:
                rc_par, par_out, _ = _git(integ_path, ["rev-list", "--parents", "-n", "1", cur_ih], check=False)
                if rc_par == 0:
                    par_toks = par_out.strip().split()
                    if len(par_toks) == 3 and par_toks[1] in expected_integ_shas and par_toks[2] in set(build_shas.values()):
                        rc_mt, mt_out, _ = _git(integ_path, ["merge-tree", "--write-tree", par_toks[1], par_toks[2]], check=False)
                        rc_ct, ct_out, _ = _git(integ_path, ["rev-parse", f"{cur_ih}^{{tree}}"], check=False)
                        if rc_mt == 0 and rc_ct == 0 and mt_out.strip().splitlines()[0] == ct_out.strip():
                            expected_integ_shas.add(cur_ih)
        expected_integ_gd = (
            _wt_expected_git_dir(integ_info)
            if isinstance(integ_info, dict) and _wt_path(integ_info).resolve() == integ_path.resolve()
            else None
        )
        try:
            integ_wt = _create_worktree(
                repo, integ_path, None, build_base, expected_integ_shas, expected_git_dir=expected_integ_gd
            )
        except RuntimeError as exc:
            state["status"] = "FAILED"
            state["error"] = str(exc)
            store.save_run(state, audit={"stage": "INTEGRATE", "event": "WORKTREE_BLOCKED", "detail": {"error": str(exc)}})
            return EXIT_FAILED, state
        state["integration_worktree"] = integ_wt
        store.save_run(state)
        result = _merge_modules(ctx, integ_path, build_shas)
        if result:
            return result
        return _commit_integration(ctx, integ_path, build_shas, integ_fp)
    else:
        state["candidate_sha"] = state["candidate_sha"] or _git_ref_sha(_wt_path(integ_info), "HEAD")
