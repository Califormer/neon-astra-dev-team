"""Rollback recovery and workflow stage sequencing."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import (
    approval,
    control_plane,
    graph_engine,
    reconciler,
    saga,
    sandbox,
)
from .git_cas import (
    _GIT_DEADLINE_LOCAL,
    _decode_sub_ignored_map,
    _delete_runner_ref,
    _git,
    _git_is_clean,
    _git_ref_sha,
    _has_git_promotion_ownership,
    _is_symbolic_ref,
    _sync_base_branch,
    _sync_changed_submodules,
    _worktrees_checking_out_branch,
    _wt_path,
)
from .ledger import (
    FileClaimConflict,
)
from .release import _stage_promote_and_deploy, _stage_review
from .run_bootstrap import _contract_policy
from .stages.build import (
    _stage_build_and_merge,
)
from .stages.common import (
    _CANDIDATE_GATES,
    _INTEGRATION_STAGES,
    EXIT_FAILED,
    EXIT_ROLLED_BACK,
    EXIT_USAGE,
    _chain_fingerprint,
    _Command,
    _has_cmd,
    _Result,
)
from .stages.design import (
    _stage_clarify,
    _stage_design,
    _stage_discovery,
)
from .util import (
    cmd_fingerprint,
    decode_paths_json,
    now_iso,
    safe_utf8_text,
)
from .workflow_context import _Workflow


def _recover_rollback(ctx: _Workflow) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    # P0-07: Resolve durable pending ROLLBACK_INTENT BEFORE activating normal workflow execution deadlines
    pending_rb_det = state.get("policy", {}).get("pending_rollback") if ctx.resume_run_id else None
    if not pending_rb_det and ctx.resume_run_id:
        latest_rel = store.latest_release_event(state["run_id"])
        if latest_rel is not None and latest_rel["event"] == "ROLLBACK_INTENT":
            pending_rb_det = latest_rel.get("detail") or {}
    if ctx.resume_run_id and not ctx.dry_run_only and isinstance(pending_rb_det, dict):
        _GIT_DEADLINE_LOCAL.deadline = None
        cur_base_sha = _git_ref_sha(repo, ctx.target_ref)
        rb_from_sha = str(pending_rb_det.get("from_sha") or state.get("candidate_sha") or "")
        rb_to_sha = str(pending_rb_det.get("to_sha") or state["pre_merge_sha"])
        prom_det = store.last_audit_detail(state["run_id"], "RELEASE", "PROMOTE_INTENT", head=rb_from_sha) if rb_from_sha else None
        pre_ign = decode_paths_json(prom_det.get("pre_promote_ignored", []) if isinstance(prom_det, dict) else [])
        pre_sub_ign = _decode_sub_ignored_map(
            state.get("policy", {}).get("pre_promote_sub_ignored")
            or (prom_det.get("pre_promote_sub_ignored") if isinstance(prom_det, dict) else None)
        )
        pre_sub_heads = (
            state.get("policy", {}).get("pre_promote_sub_heads")
            or (prom_det.get("pre_promote_sub_heads") if isinstance(prom_det, dict) else None)
            or {}
        )
        rb_status = str(pending_rb_det.get("target_status", "ROLLED_BACK"))
        rb_rc = int(pending_rb_det.get("return_code", EXIT_ROLLED_BACK))
        rb_reason = str(pending_rb_det.get("reason", "completed interrupted rollback"))
        rb_event = str(pending_rb_det.get("audit_event", "AUTO_ROLLBACK"))
        if _is_symbolic_ref(repo, ctx.target_ref):
            state["policy"].pop("pending_rollback", None)
            state["status"] = "ROLLBACK_FAILED"
            state["error"] = f"recovered rollback aborted: target ref '{safe_utf8_text(ctx.target_ref)}' became symbolic"
            store.save_run(state, audit={"stage": "RELEASE", "event": "ROLLBACK_FAILED", "head": cur_base_sha})
            return EXIT_FAILED, state
        if rb_from_sha and cur_base_sha == rb_from_sha:
            try:
                saga.rollback(ctx, rb_from_sha, extra_ledger_paths=ctx.extra_ledger_paths,
                              allowed_untracked=pre_ign, sub_allowed_untracked=pre_sub_ign,
                              sub_restore_heads=pre_sub_heads)
            except Exception as rb_rec_exc:
                state["policy"].pop("pending_rollback", None)
                state["status"] = "ROLLBACK_FAILED"
                state["error"] = f"{rb_reason}; recovered rollback failed: {rb_rec_exc}"
                store.save_run(state, audit={"stage": "RELEASE", "event": "ROLLBACK_FAILED", "head": rb_from_sha, "detail": {"error": str(rb_rec_exc)}})
                return EXIT_FAILED, state
        elif cur_base_sha == rb_to_sha:
            _delete_runner_ref(repo, ctx.promo_ref)
            if repo in _worktrees_checking_out_branch(repo, ctx.target_ref, is_full_ref=True) and not _git_is_clean(
                repo,
                exclude_ledger=True,
                extra_ledger_paths=ctx.extra_ledger_paths,
                allowed_untracked=pre_ign,
                sub_allowed_untracked=pre_sub_ign,
            ):
                rc_idx_c, _, _ = _git(repo, ["diff", "--cached", "--quiet", "--ignore-submodules=none", rb_from_sha], check=False) if rb_from_sha else (1, "", "")
                rc_wt_c, _, _ = _git(repo, ["diff", "--quiet", "--ignore-submodules=none", rb_from_sha], check=False) if rb_from_sha else (1, "", "")
                rc_idx_p, _, _ = _git(repo, ["diff", "--cached", "--quiet", "--ignore-submodules=none", rb_to_sha], check=False)
                rc_wt_p_nosub, _, _ = _git(repo, ["diff", "--quiet", "--ignore-submodules=all", rb_to_sha], check=False)
                parent_clean_nosub = _git_is_clean(repo, exclude_ledger=True, extra_ledger_paths=ctx.extra_ledger_paths, allowed_untracked=pre_ign, ignore_submodules="all")
                try:
                    if rb_from_sha and rc_idx_c == 0 and rc_wt_c == 0:
                        rc_rt, _, rt_err = _git(repo, ["read-tree", "-m", "-u", rb_from_sha, rb_to_sha], check=False)
                        if rc_rt != 0:
                            raise RuntimeError(f"rollback checkout sync failed: {rt_err.strip()}")
                        _sync_changed_submodules(
                            repo, rb_from_sha, rb_to_sha, sub_allowed_untracked=pre_sub_ign, sub_restore_heads=pre_sub_heads
                        )
                    elif rb_from_sha and rc_idx_p == 0 and rc_wt_p_nosub == 0 and parent_clean_nosub:
                        _sync_changed_submodules(
                            repo, rb_from_sha, rb_to_sha, sub_allowed_untracked=pre_sub_ign, sub_restore_heads=pre_sub_heads
                        )
                except Exception as rb_rec_exc:
                    state["policy"].pop("pending_rollback", None)
                    state["status"] = "ROLLBACK_FAILED"
                    state["error"] = f"recovered rollback sync failed: {rb_rec_exc}"
                    store.save_run(state, audit={"stage": "RELEASE", "event": "ROLLBACK_FAILED", "head": rb_to_sha, "detail": {"error": str(rb_rec_exc)}})
                    return EXIT_FAILED, state
                if not _git_is_clean(
                    repo,
                    exclude_ledger=True,
                    extra_ledger_paths=ctx.extra_ledger_paths,
                    allowed_untracked=pre_ign,
                    sub_allowed_untracked=pre_sub_ign,
                ):
                    state["policy"].pop("pending_rollback", None)
                    state["status"] = "ROLLBACK_FAILED"
                    state["error"] = f"recovered rollback left dirty target checkout on '{state['base_branch']}'"
                    store.save_run(state, audit={"stage": "RELEASE", "event": "ROLLBACK_FAILED", "head": rb_to_sha})
                    return EXIT_FAILED, state
        else:
            state["policy"].pop("pending_rollback", None)
            state["status"] = "ROLLBACK_FAILED"
            state["error"] = f"recovered rollback aborted: target '{state['base_branch']}' drifted to {cur_base_sha}"
            store.save_run(state, audit={"stage": "RELEASE", "event": "ROLLBACK_FAILED", "head": cur_base_sha})
            return EXIT_FAILED, state
        return _finish_rollback(ctx, rb_from_sha, rb_to_sha, rb_status, rb_reason, rb_event, rb_rc)


def _finish_rollback(ctx, rb_from_sha, rb_to_sha, rb_status, rb_reason, rb_event, rb_rc):
    state, store = ctx.state, ctx.store
    saga.compensate(ctx)
    store.invalidate_stages(state, ["RELEASE"])
    state["policy"].pop("pending_rollback", None)
    state["promoted_sha"] = None
    state["rollback"] = {"from_sha": rb_from_sha, "to_sha": rb_to_sha, "ts": now_iso()}
    state["status"] = rb_status
    state["error"] = rb_reason
    ctx.sync_elapsed()
    store.save_run(state, audit={"stage": "RELEASE", "event": rb_event, "head": rb_to_sha})
    if rb_status == "ROLLED_BACK":
        ctx._run_guarded_cleanup(remove_worktrees=not ctx.keep_worktrees, delete_refs=True)
    return rb_rc, state


def _validate_run_gates_and_contracts(
    ctx: _Workflow,
    *,
    resume_run_id: str | None,
    clarify_contract: str | None,
    clarify_cmd: _Command,
    test_cmd: _Command,
    qa_cmd: _Command,
    allow_untested_promote: bool,
    sync_main: bool,
    eff_base_branch: str,
    target_ref: str,
    resolved_db: Path,
) -> _Result | None:
    state = ctx.state
    gates = state["policy"]["required_gates"]
    policy = state["policy"]
    contract = clarify_contract if clarify_contract is not None else policy.get("clarify_contract")
    if resume_run_id and contract is not None:
        try:
            details = _contract_policy(contract)
        except (OSError, ValueError, RuntimeError) as exc:
            return EXIT_USAGE, {"status": "FAILED", "error": str(exc)}
        if details["clarify_sha256"] != policy.get("clarify_sha256"):
            return EXIT_USAGE, {"status": "FAILED", "error": "resume --clarify-contract differs from run policy"}
        policy.update(details)
    gates["clarify"] = gates.get("clarify", False) or _has_cmd(clarify_cmd)
    if gates["clarify"]:
        checkpoint = state["completed_stages"].get("CLARIFY")
        if not checkpoint and not _has_cmd(clarify_cmd):
            return EXIT_USAGE, {"status": "FAILED", "error": "resume requires --clarify-cmd for incomplete CLARIFY gate"}
        if ctx.design_stage in state["completed_stages"] and (
            not checkpoint or (_has_cmd(clarify_cmd) and checkpoint["cmd_fingerprint"] != cmd_fingerprint(clarify_cmd))
        ):
            return EXIT_USAGE, {"status": "FAILED", "error": "cannot change --clarify-cmd after design"}
    if not ctx.dry_run_only and not _has_cmd(test_cmd) and not allow_untested_promote and not ctx.approved:
        return EXIT_USAGE, {"status": "FAILED", "error": "--test-cmd is required for promotion unless --allow-untested-promote is explicit"}
    if not ctx.dry_run_only and (ctx.pr_evidence.exists() or ctx.pr_evidence.is_symlink()):
        return EXIT_USAGE, {"status": "FAILED", "error": f"PR evidence path already exists: {ctx.pr_evidence}"}
    for name, cmd in (("lint", ctx.lint_cmd), ("test", test_cmd), ("qa", qa_cmd)):
        gates[name] = gates.get(name, False) or _has_cmd(cmd)
        if gates[name] and not _has_cmd(cmd) and name.upper() not in state["completed_stages"]:
            return EXIT_USAGE, {"status": "FAILED", "error": f"resume requires --{name}-cmd for incomplete {name.upper()} gate"}

    ctx.workflow_deadline_mono = time.monotonic() + max(0.0, ctx.remaining_wall_sec())
    if sync_main and resume_run_id is None:
        _GIT_DEADLINE_LOCAL.deadline = ctx.workflow_deadline_mono
        try:
            state["pre_merge_sha"] = _sync_base_branch(
                ctx.repo, eff_base_branch, target_ref, state["pre_merge_sha"], resolved_db, ctx.extra_ledger_paths,
            )
        except RuntimeError as exc:
            return EXIT_FAILED, {"status": "FAILED", "error": str(exc)}
    return None


def _validate_skip_to_release_fingerprints(ctx: _Workflow, integ_path: Path) -> _Result | None:
    state = ctx.state
    s1_chk_name = ctx.design_stage
    s1_cp_chk = state["completed_stages"].get(s1_chk_name)
    if s1_cp_chk and _has_cmd(ctx.design_cmd):
        if s1_cp_chk.get("cmd_fingerprint") != cmd_fingerprint(ctx.design_cmd):
            return EXIT_USAGE, {
                "status": "FAILED",
                "error": f"resume design_cmd does not match completed {s1_chk_name} checkpoint on already-promoted candidate",
            }
    for wt_chk in state.get("worktrees", []):
        b_stage = f"BUILD:{wt_chk['module']}"
        b_cp_chk = state["completed_stages"].get(b_stage)
        if not b_cp_chk:
            continue
        eff_res_dev = ctx.build_command(wt_chk)
        if _has_cmd(eff_res_dev) and b_cp_chk.get("cmd_fingerprint") != _chain_fingerprint(eff_res_dev, ctx.fallback_dev_cmd):
            return EXIT_USAGE, {
                "status": "FAILED",
                "error": f"resume dev command does not match completed {b_stage} checkpoint on already-promoted candidate",
            }
    for name, cmd in (("LINT", ctx.lint_cmd), ("TEST", ctx.test_cmd), ("QA", ctx.qa_cmd)):
        cp = state["completed_stages"].get(name)
        if _has_cmd(cmd) and (not cp or cp["cmd_fingerprint"] != cmd_fingerprint(cmd)):
            return EXIT_USAGE, {"status": "FAILED", "error": f"resume command does not match promoted {name} checkpoint"}
    eff_resume_review = ctx.review_command(integ_path)
    rev_cp_chk = state["completed_stages"].get("REVIEW")
    if rev_cp_chk and _has_cmd(eff_resume_review):
        if rev_cp_chk.get("cmd_fingerprint") != _chain_fingerprint(eff_resume_review, ctx.fallback_review_cmd):
            return EXIT_USAGE, {
                "status": "FAILED",
                "error": "resume review command does not match completed REVIEW checkpoint on already-promoted candidate",
            }
    rel_cp_chk = state["completed_stages"].get("RELEASE")
    if rel_cp_chk and _has_cmd(ctx.deploy_check_cmd):
        if rel_cp_chk.get("cmd_fingerprint") != cmd_fingerprint(ctx.deploy_check_cmd):
            return EXIT_USAGE, {
                "status": "FAILED",
                "error": "resume deploy_check_cmd does not match completed RELEASE checkpoint",
            }
    return None


def _build_and_review(ctx: _Workflow) -> _Result | None:
    state, policy = ctx.state, ctx.state["policy"]
    if policy.get("fix_rounds_used"):
        ctx.stage_env.update(NA_FIX_ROUND=str(policy["fix_rounds_used"]),
                             NA_FAILED_STAGE=policy.get("failed_stage", "TEST"))
    event = "start"
    while True:
        if blocked := graph_engine.advance(ctx, event):
            return blocked
        ctx.fixable_failure = False
        ctx.store.check_handoff(state["run_id"])
        if event != "recheck":
            result = _stage_build_and_merge(ctx)
            if result:
                return result
            if blocked := graph_engine.advance(ctx, "built"):
                return blocked
        ctx.store.check_handoff(state["run_id"])
        result = _stage_review(ctx)
        if not result or ctx.control.mode == ctx.control.fix_loop_mode == "off" or not ctx.fixable_failure:
            return result
        stage = state["current_stage"]
        features = ctx._candidate_features()
        features.update(stage=stage, failure=state["error"],
                        failure_signature=control_plane.failure_signature(state["error"]))
        action = reconciler.reconcile(ctx, features)
        if action == "stop":
            return ctx.trip_breaker("TRIPPED_CONTROL_PLANE", "measured stagnation after recheck", stage)
        if action == "recheck":
            event = "recheck"
            ctx.store.invalidate_stages(state, [*_CANDIDATE_GATES, "RELEASE"])
            state.update(status="RUNNING", error=None)
            continue
        previous = policy.get("last_failure")
        policy["last_failure"] = {k: features[k] for k in ("diff_sha256", "failure_signature")}
        if previous:
            features.update({"previous_" + k: value for k, value in previous.items()})
        if previous or ctx.control.mode != "off":
            decision = ctx._decide_transition("thrashing", features)
            if ctx.control.applies(decision) and decision.layer != "L0":
                if paused := approval.interrupt(ctx, "advisory"):
                    return paused
            elif ctx.control.applies(decision):
                return ctx.trip_breaker("TRIPPED_CONTROL_PLANE", decision.reason, stage)
        if ctx.control.fix_loop_mode != "enforce" or features["round"] >= 3:
            ctx.store.save_run(state, audit={"stage": stage, "event": "FIX_STOP", "detail": policy["last_failure"]})
            return result
        event = "retry"
        policy["failed_stage"] = stage
        policy["fix_rounds_used"] = features["round"] + 1
        ctx.stage_env.update(NA_FIX_ROUND=str(policy["fix_rounds_used"]), NA_FAILED_STAGE=stage)
        state.update(status="RUNNING", current_stage="BUILD", error=None)
        builds = [f"BUILD:{m}" for m in state["modules"]]
        ctx.store.invalidate_stages(state, builds + _INTEGRATION_STAGES)
        ctx.store.save_run(state, audit={"stage": "BUILD", "event": "FIX_RETRY",
                                         "detail": {"round": policy["fix_rounds_used"], "failed_stage": stage}})


def _execute_workflow_stages(
    ctx: _Workflow, limits_changed_detail: dict[str, Any] | None,
    module_claims: dict[str, list[str]] | None,
) -> _Result:
    target_ref, promo_ref = ctx.target_ref, ctx.promo_ref
    resume_run_id, resume_cand = ctx.resume_run_id, ctx.state.get("candidate_sha")
    repo, state, store = ctx.repo, ctx.state, ctx.store
    cur_base_sha = _git_ref_sha(repo, target_ref)
    skip_to_release = bool(
        resume_run_id
        and not ctx.dry_run_only
        and resume_cand
        and cur_base_sha == resume_cand
        and not _is_symbolic_ref(repo, target_ref)
        and (
            "RELEASE" in state["completed_stages"]
            or state.get("promoted_sha") == resume_cand
            or _has_git_promotion_ownership(repo, promo_ref, resume_cand)
        )
    )
    if ctx.approved and ctx.approved["stage"] == "RELEASE":
        skip_to_release = True
    if skip_to_release:
        integ_info = state.get("integration_worktree")
        integ_path = (
            _wt_path(integ_info)
            if isinstance(integ_info, dict) and integ_info.get("path")
            else (repo / ".neon-astra" / "worktrees" / state["run_id"] / "_integrate")
        )
        cand_sha = str(resume_cand)
        fp_err = _validate_skip_to_release_fingerprints(ctx, integ_path)
        if fp_err is not None:
            return fp_err
    store.save_run(
        state,
        audit={"stage": state.get("current_stage", "INIT"), "event": "LIMITS_UPDATED", "detail": limits_changed_detail}
        if limits_changed_detail
        else None,
    )
    ctx.backend = sandbox.configure_backend(*state["policy"]["sandbox"])
    if module_claims:
        try:
            for mod_name, paths in sorted(module_claims.items()):
                if paths:
                    store.claim_files(state["run_id"], mod_name, paths, case_insensitive=ctx.case_insensitive)
        except (ValueError, FileClaimConflict) as exc:
            state["status"] = "FAILED"
            state["error"] = f"invalid module_claims: {exc}"
            store.save_run(state, audit={"stage": "INIT", "event": "FILE_CLAIM_INVALID", "detail": {"error": str(exc)}})
            return EXIT_USAGE, state
    if ctx.graph_binding:
        store.save_run(state, audit={"stage": "GRAPH", "event": "GRAPH_BOUND", "detail": ctx.graph_binding})
    # Arm ledger tamper seal BEFORE any untrusted subprocess executes.
    store.arm_tamper_seal(state["run_id"])
    if ctx.resume_run_id and (blocked := graph_engine.advance(ctx, "resume")):
        return blocked
    if not skip_to_release:
        _GIT_DEADLINE_LOCAL.deadline = ctx.workflow_deadline_mono
        for stage in (_stage_discovery, _stage_clarify, _stage_design, _build_and_review):
            store.check_handoff(state["run_id"])
            result = stage(ctx)
            if result is not None:
                return result
        integ_path = _wt_path(state["integration_worktree"])
        cand_sha = state["candidate_sha"]

    store.check_handoff(state["run_id"])
    if blocked := graph_engine.advance(ctx, "recover" if skip_to_release else "passed"):
        return blocked
    return _stage_promote_and_deploy(ctx, integ_path, cand_sha)


def _coordinate_stages(
    ctx: _Workflow, eff_base_branch: str, clarify_contract: str | Path | None,
    allow_untested_promote: bool, sync_main: bool, limits_changed_detail: dict[str, Any] | None,
    module_claims: dict[str, list[str]] | None,
) -> _Result:
    if ctx.resume_run_id:
        saga.reconcile(ctx)
    gate_err = _validate_run_gates_and_contracts(
        ctx, resume_run_id=ctx.resume_run_id, clarify_contract=clarify_contract, clarify_cmd=ctx.clarify_cmd,
        test_cmd=ctx.test_cmd, qa_cmd=ctx.qa_cmd, allow_untested_promote=allow_untested_promote,
        sync_main=sync_main, eff_base_branch=eff_base_branch, target_ref=ctx.target_ref, resolved_db=ctx.store.db_path,
    )
    if gate_err is not None:
        return gate_err
    return _execute_workflow_stages(ctx, limits_changed_detail, module_claims)
