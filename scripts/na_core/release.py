"""Candidate review, PR evidence generation, CAS promotion, and rollback stage helpers."""

from __future__ import annotations

import decimal
import json
import math
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import approval, graph_engine, guards, saga
from .git_cas import (
    _GIT_DEADLINE_LOCAL,
    _decode_sub_ignored_map,
    _git,
    _git_ignored_files,
    _git_is_clean,
    _git_ref_sha,
    _git_tree_entry,
    _GitTimeoutError,
    _has_git_promotion_ownership,
    _is_symbolic_ref,
    _promote_target_safe,
    _snapshot_submodule_state,
    _sync_changed_submodules,
    _worktrees_checking_out_branch,
    _wt_path,
    decode_paths_json,
    encode_paths_json,
)
from .ledger import HandoffRequested, LedgerTamperError
from .stages.common import (
    _CANDIDATE_GATES,
    EXIT_CIRCUIT_BREAKER,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_ROLLED_BACK,
    EXIT_USAGE,
    _has_cmd,
)
from .util import SQLITE_MAX_INT, cmd_fingerprint, now_iso, safe_utf8_text
from .sandbox import LocalWorktreeBackend
from .verdict_stream import _run_cmd_with_timeout, _RunnerSignalInterrupt

if TYPE_CHECKING:
    from .orchestrator import _Result, _Workflow


def _stage_review(ctx: _Workflow) -> _Result | None:
    state, store = ctx.state, ctx.store
    integ_path = _wt_path(state["integration_worktree"])
    cand_sha = state["candidate_sha"]
    gates = state["policy"]["required_gates"]
    lint_failure = None
    for index, stage in enumerate(_CANDIDATE_GATES):
        if lint_failure and stage != "TEST":
            state.update(status="FAILED", current_stage="LINT", error=lint_failure)
            store.save_run(state)
            return EXIT_FAILED, state
        required = gates[stage.lower()]
        if stage != "REVIEW" and not required:
            continue
        if stage == "REVIEW":
            cmd = ctx.review_command(integ_path)
            blocked = ctx.pre_review(cmd, integ_path)
            if blocked:
                return blocked
        else:
            cmd = {"LINT": ctx.lint_cmd, "TEST": ctx.test_cmd, "QA": ctx.qa_cmd}[stage]
        downstream = [*_CANDIDATE_GATES[index + 1:], "RELEASE"]
        if stage not in state["completed_stages"] and any(s in state["completed_stages"] for s in downstream):
            store.invalidate_stages(state, downstream)
        res = ctx.run_stage(
            stage, cmd, integ_path, input_sha=cand_sha,
            fallback_cmd=ctx.fallback_review_cmd if stage == "REVIEW" else None,
            env_extra={
                "NA_STAGE": stage,
                "NA_RUN_ID": state["run_id"],
                "NA_BASE_SHA": state["pre_merge_sha"],
                "NA_CANDIDATE_SHA": cand_sha,
            },
            check_review_verdict=stage == "REVIEW" and required,
            require_cmd=required,
            downstream_stages=downstream,
        )
        if res:
            if stage == "LINT" and ctx.fixable_failure and gates["test"]:
                lint_failure = state["error"]
                continue
            return res

    if ctx.dry_run_only:
        state["status"] = "DRY_RUN_DONE"
        state["current_stage"] = "DRY_RUN_DONE"
        ctx.sync_elapsed()
        store.save_run(state, audit={"stage": "DRY_RUN_DONE", "event": "DRY_RUN_COMPLETE", "head": cand_sha})
        ctx._run_guarded_cleanup(remove_worktrees=not ctx.keep_worktrees, delete_refs=True)
        return EXIT_OK, state


def _write_pr_evidence(ctx: _Workflow, checks: dict[str, sqlite3.Row]) -> None:
    state = ctx.state
    lines = [
        "# PR evidence", "",
        f"- run_id: `{state['run_id']}`",
        f"- target_branch: `{state['base_branch']}`",
        f"- pre_merge_sha: `{state['pre_merge_sha']}`",
        f"- candidate_sha: `{state['candidate_sha']}`",
    ]
    design = state["completed_stages"].get("DESIGN")
    if design and not design["skipped_noop"]:
        lines.append(f"- DESIGN.md stdout_sha256: `{design['stdout_sha256']}`")
    for stage in ("LINT", "TEST", "QA"):
        if stage in checks:
            row = checks[stage]
            lines.append(f"- {stage} PASS (exit_code={row['exit_code']}, stdout_sha256=`{row['stdout_sha256']}`)")
        elif stage == "TEST":
            lines.append("- TEST skipped by --allow-untested-promote")
    evolve_state_path = ctx.repo / ".neon-astra" / "evolve-state.json"
    if evolve_state_path.is_file() and not evolve_state_path.is_symlink():
        try:
            ev = json.loads(evolve_state_path.read_text(encoding="utf-8"))
            bs = ev.get("baseline_score")
            best = ev.get("best_score")
            ev_sha = ev.get("evaluator_sha256", "")
            if (
                isinstance(ev, dict)
                and not isinstance(bs, bool) and isinstance(bs, (int, float)) and math.isfinite(float(bs))
                and not isinstance(best, bool) and isinstance(best, (int, float)) and math.isfinite(float(best))
            ):
                delta = float(best) - float(bs)
                lines.append(
                    f"- OpenEvolve: baseline={float(bs):.6g} -> best={float(best):.6g} "
                    f"(delta={delta:+.6g}, evaluator_sha256=`{str(ev_sha)[:12]}`)"
                )
        except (OSError, ValueError, TypeError):
            pass
    prov = state.get("policy", {}).get("stage_provenance")
    if isinstance(prov, dict) and prov:
        parts = []
        for sname in sorted(prov):
            info = prov[sname]
            if isinstance(info, dict):
                tok = "/".join(x for x in (info.get("model"), info.get("session_id")) if x)
                trust = info.get("trust") or "none"
                if tok:
                    tag = f"{trust} (unverified)" if trust == "unverified_self_report" else trust
                    parts.append(f"{sname}={tok} [{tag}]")
        if parts:
            lines.append(f"- Provenance: `{'; '.join(parts)}`")
    lines.extend(["- REVIEW verdict: PASS", f"- final_sha: `{state['final_sha']}`"])
    ctx.pr_evidence.parent.mkdir(parents=True, exist_ok=True)
    with ctx.pr_evidence.open("x", encoding="utf-8") as output:
        output.write("\n".join(lines) + "\n")


def _pre_ignored_set(ctx: _Workflow, cand_sha: str) -> set[str]:
    state, store = ctx.state, ctx.store
    raw_list = state.get("pre_promote_ignored")
    if raw_list is None:
        det = store.last_audit_detail(state["run_id"], "RELEASE", "PROMOTE_INTENT", head=cand_sha)
        raw_list = det.get("pre_promote_ignored", []) if isinstance(det, dict) else []
        state["pre_promote_ignored"] = raw_list
    return decode_paths_json(raw_list)


def _pre_sub_ignored_map(ctx: _Workflow, cand_sha: str) -> dict[str, set[str]]:
    state, store = ctx.state, ctx.store
    raw_m = state.get("policy", {}).get("pre_promote_sub_ignored")
    if raw_m is None:
        det = store.last_audit_detail(state["run_id"], "RELEASE", "PROMOTE_INTENT", head=cand_sha)
        raw_m = det.get("pre_promote_sub_ignored", {}) if isinstance(det, dict) else {}
    return _decode_sub_ignored_map(raw_m)


def _pre_sub_heads_map(ctx: _Workflow, cand_sha: str) -> dict[str, str]:
    state, store = ctx.state, ctx.store
    raw_h = state.get("policy", {}).get("pre_promote_sub_heads")
    if raw_h is None:
        det = store.last_audit_detail(state["run_id"], "RELEASE", "PROMOTE_INTENT", head=cand_sha)
        raw_h = det.get("pre_promote_sub_heads", {}) if isinstance(det, dict) else {}
    return dict(raw_h) if isinstance(raw_h, dict) else {}


def _is_candidate_promoted_suspended(ctx: _Workflow, cand_sha: str) -> bool:
    if ctx.dry_run_only:
        return False
    repo, state = ctx.repo, ctx.state
    prev_dl_chk = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
    _GIT_DEADLINE_LOCAL.deadline = None
    try:
        return (
            not _is_symbolic_ref(repo, ctx.target_ref)
            and _git_ref_sha(repo, ctx.target_ref) == cand_sha
            and (
                state.get("promoted_sha") == cand_sha
                or _has_git_promotion_ownership(repo, ctx.promo_ref, cand_sha)
            )
        )
    except Exception:
        return False
    finally:
        _GIT_DEADLINE_LOCAL.deadline = prev_dl_chk


def _verify_candidate_promotion_gates(ctx: _Workflow, cand_sha: str) -> tuple[dict[str, sqlite3.Row] | None, _Result | None]:
    ctx.store.verify_tamper_seal(ctx.state['run_id'], where='pre_promote')
    repo, state, store = ctx.repo, ctx.state, ctx.store
    state["current_stage"] = "RELEASE"
    # Cached and release-only resumes must satisfy the current provenance policy too.
    provenance = state["policy"].get("stage_provenance", {})
    ok, reason = guards.check_reviewer_independence(
        guards.builder_provenances(state["modules"], provenance), provenance.get("REVIEW", {}),
        require_distinct=ctx.require_distinct_reviewer, require_verified=ctx.require_verified_provenance,
    )
    if not ok:
        state.update(status="FAILED", error=reason)
        store.save_run(state, audit={"stage": "RELEASE", "event": "PROVENANCE_BLOCKED"})
        return None, (EXIT_FAILED, state)

    if state["mode"] == "optimization_loop":
        base_cp = state["completed_stages"].get("BASELINE")
        if not base_cp or base_cp.get("skipped_noop"):
            state["status"] = "FAILED"
            state["error"] = "cannot promote optimization_loop: missing non-noop BASELINE checkpoint"
            store.save_run(state)
            return None, (EXIT_FAILED, state)
    checks = {row["stage"]: row for row in store.conn.execute(
        """SELECT stage, exit_code, stdout_sha256 FROM step_checkpoints
           WHERE run_id=? AND commit_sha=? AND exit_code=0 AND skipped_noop=0
           AND stage IN ('LINT', 'TEST', 'QA', 'REVIEW')""", (state["run_id"], cand_sha)
    )}
    for stage in _CANDIDATE_GATES:
        if state["policy"]["required_gates"][stage.lower()] and stage not in checks:
            state["status"] = "FAILED"
            state["error"] = f"cannot promote: missing verified {stage} checkpoint for candidate"
            store.save_run(state)
            return None, (EXIT_FAILED, state)
    locked_dm_sha_prom = state.get("policy", {}).get("design_md_blob_sha")
    if locked_dm_sha_prom:
        locked_dm_mode_prom = state.get("policy", {}).get("design_md_mode")
        prom_dm_ent = _git_tree_entry(repo, cand_sha, "DESIGN.md")
        design_cp_prom = state.get("completed_stages", {}).get("DESIGN") or {}
        design_lock_base = design_cp_prom.get("commit_sha") or state["pre_merge_sha"]
        rc_hl_p, out_hl_p, _ = _git(
            repo,
            ["log", "--format=%H", "--full-history", "-m", "-n", "1", f"{design_lock_base}..{cand_sha}", "--", "DESIGN.md"],
            check=False,
        )
        dm_hist_tampered = (design_lock_base != cand_sha) and (rc_hl_p != 0 or bool(out_hl_p.strip()))
        prom_dm_ok = (
            prom_dm_ent is not None
            and prom_dm_ent[0] in ("100644", "100755")
            and prom_dm_ent[1] == "blob"
            and prom_dm_ent[2] == locked_dm_sha_prom
            and (not locked_dm_mode_prom or prom_dm_ent[0] == locked_dm_mode_prom)
            and not dm_hist_tampered
        )
        if not prom_dm_ok:
            state["status"] = "FAILED"
            state["error"] = "cannot promote: locked DESIGN.md was modified, replaced, or deleted in candidate"
            store.save_run(state, audit={"stage": "RELEASE", "event": "LOCKED_DESIGN_MODIFIED", "head": cand_sha})
            return None, (EXIT_FAILED, state)

    # Stage 4: Exception-safe checkout-aware promotion + deploy check + safe rollback
    return checks, None


def _perform_release_rollback(
    ctx: _Workflow,
    cand_sha: str,
    target_status: str,
    return_code: int,
    reason: str,
    audit_event: str,
    **audit_kw: Any,
) -> _Result:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    rb_intent_detail = {
        "from_sha": cand_sha,
        "to_sha": state["pre_merge_sha"],
        "target_status": target_status,
        "return_code": return_code,
        "reason": reason,
        "audit_event": audit_event,
    }
    state["policy"]["pending_rollback"] = rb_intent_detail
    # P1-01: Persist deploy usage atomically with ROLLBACK_INTENT so interrupted rollbacks never lose audit usage
    intent_audit: dict[str, Any] = {
        "stage": "RELEASE",
        "event": "ROLLBACK_INTENT",
        "head": state["pre_merge_sha"],
        "detail": rb_intent_detail,
    }
    for uk in ("exit_code", "timed_out", "duration_ms", "tokens", "cost_usd"):
        if uk in audit_kw:
            intent_audit[uk] = audit_kw[uk]
    store.save_run(state, audit=intent_audit)
    try:
        saga.rollback(ctx, cand_sha, allowed_untracked=_pre_ignored_set(ctx, cand_sha),
                      extra_ledger_paths=ctx.extra_ledger_paths,
                      sub_allowed_untracked=_pre_sub_ignored_map(ctx, cand_sha),
                      sub_restore_heads=_pre_sub_heads_map(ctx, cand_sha))
        store.invalidate_stages(state, ["RELEASE"])
        state["policy"].pop("pending_rollback", None)
        state["promoted_sha"] = None
        state["rollback"] = {"from_sha": cand_sha, "to_sha": state["pre_merge_sha"], "ts": now_iso()}
        state["status"] = target_status
        state["error"] = reason
        ctx.sync_elapsed()
        store.save_run(state, audit={"stage": "RELEASE", "event": audit_event, "head": state["pre_merge_sha"]})
    except Exception as rb_exc:
        state["policy"].pop("pending_rollback", None)
        state["status"] = "ROLLBACK_FAILED"
        state["error"] = f"{reason}; rollback also failed: {rb_exc}"
        store.save_run(state, audit={"stage": "RELEASE", "event": "ROLLBACK_FAILED", "head": cand_sha, "detail": {"error": str(rb_exc)}})
        return EXIT_FAILED, state
    # P1-02: Optional cleanup runs AFTER ROLLED_BACK is committed and never mutates terminal status
    if target_status == "ROLLED_BACK":
        ctx._run_guarded_cleanup(remove_worktrees=not ctx.keep_worktrees, delete_refs=True)
    return return_code, state


def _recover_promotion(ctx: _Workflow, integ_path: Path, cand_sha: str) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    state["promoted_sha"] = cand_sha
    store.save_run(state, audit={"stage": "RELEASE", "event": "PROMOTE_RECOVERED", "head": cand_sha})
    target_checked_out_here = repo in _worktrees_checking_out_branch(repo, ctx.target_ref, is_full_ref=True)
    if target_checked_out_here and not _git_is_clean(repo, exclude_ledger=True, extra_ledger_paths=ctx.extra_ledger_paths, allowed_untracked=_pre_ignored_set(ctx, cand_sha)):
        # Case A: interrupted right after update-ref and before read-tree (index+worktree match pre_merge_sha)
        rc_idx, _, _ = _git(repo, ["diff", "--cached", "--quiet", "--ignore-submodules=none", state["pre_merge_sha"]], check=False)
        rc_wt, _, _ = _git(repo, ["diff", "--quiet", "--ignore-submodules=none", state["pre_merge_sha"]], check=False)
        # Case B: interrupted after read-tree updated parent index+worktree to cand_sha, before submodule sync
        rc_idx_cand, _, _ = _git(repo, ["diff", "--cached", "--quiet", "--ignore-submodules=none", cand_sha], check=False)
        rc_wt_nosub, _, _ = _git(repo, ["diff", "--quiet", "--ignore-submodules=all", cand_sha], check=False)
        parent_clean_nosub = _git_is_clean(
            repo, exclude_ledger=True, extra_ledger_paths=ctx.extra_ledger_paths, allowed_untracked=_pre_ignored_set(ctx, cand_sha), ignore_submodules="all"
        )
        if rc_idx == 0 and rc_wt == 0:
            rc_rt, _, rt_err = _git(repo, ["read-tree", "-m", "-u", state["pre_merge_sha"], cand_sha], check=False)
            if rc_rt == 0:
                try:
                    _sync_changed_submodules(repo, state["pre_merge_sha"], cand_sha)
                except Exception as sub_exc:
                    state["status"] = "FAILED"
                    state["error"] = f"recovered promotion submodule sync failed: {sub_exc}"
                    store.save_run(state, audit={"stage": "RELEASE", "event": "PROMOTE_UNSYNCHRONIZED", "head": cand_sha})
                    return EXIT_FAILED, state
            else:
                state["status"] = "FAILED"
                state["error"] = f"recovered promotion checkout sync failed: {rt_err.strip()}"
                store.save_run(state, audit={"stage": "RELEASE", "event": "PROMOTE_UNSYNCHRONIZED", "head": cand_sha})
                return EXIT_FAILED, state
        elif rc_idx_cand == 0 and rc_wt_nosub == 0 and parent_clean_nosub:
            try:
                _sync_changed_submodules(
                    repo, state["pre_merge_sha"], cand_sha, sub_allowed_untracked=_pre_sub_ignored_map(ctx, cand_sha)
                )
            except Exception as sub_exc:
                state["status"] = "FAILED"
                state["error"] = f"recovered promotion submodule sync failed: {sub_exc}"
                store.save_run(state, audit={"stage": "RELEASE", "event": "PROMOTE_UNSYNCHRONIZED", "head": cand_sha})
                return EXIT_FAILED, state
        if not _git_is_clean(
            repo,
            exclude_ledger=True,
            extra_ledger_paths=ctx.extra_ledger_paths,
            allowed_untracked=_pre_ignored_set(ctx, cand_sha),
            sub_allowed_untracked=_pre_sub_ignored_map(ctx, cand_sha),
        ):
            state["status"] = "FAILED"
            state["error"] = f"recovered promotion left unsynchronized or dirty target checkout on '{state['base_branch']}'"
            store.save_run(state, audit={"stage": "RELEASE", "event": "PROMOTE_UNSYNCHRONIZED", "head": cand_sha})
            return EXIT_FAILED, state
    ctx.sync_elapsed()
    limits = state["limits"]
    if ctx.current_elapsed_sec() > limits["max_wall_seconds"]:
        return _perform_release_rollback(ctx, cand_sha,
            "TRIPPED_TIMEOUT",
            EXIT_CIRCUIT_BREAKER,
            f"recovered promotion wall {ctx.current_elapsed_sec():.2f}s > max_wall_seconds ({limits['max_wall_seconds']}s); rolled back {state['base_branch']}",
            "TRIPPED_TIMEOUT",
        )
    if state.get("policy", {}).get("token_overflow") or state["usage"]["tokens"] > SQLITE_MAX_INT or state["usage"]["tokens"] > limits["max_tokens"] or ctx._current_cost_dec() > ctx._max_cost_dec():
        return _perform_release_rollback(ctx, cand_sha,
            "TRIPPED_BUDGET",
            EXIT_CIRCUIT_BREAKER,
            f"recovered promotion exceeded budget; rolled back {state['base_branch']}",
            "TRIPPED_BUDGET",
        )
    if not integ_path.is_dir() or not _git_is_clean(integ_path) or _git_ignored_files(integ_path) or _git_ref_sha(integ_path, "HEAD") != cand_sha:
        return _perform_release_rollback(ctx, cand_sha,
            "ROLLED_BACK",
            EXIT_ROLLED_BACK,
            "candidate worktree missing or altered during recovered release; rolled back",
            "AUTO_ROLLBACK",
        )
    return None


def _record_promotion_intent(ctx: _Workflow, cand_sha: str) -> None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    sub_ign_snap: dict[str, list[str]] = {}
    sub_heads_snap: dict[str, str] = {}
    if repo in _worktrees_checking_out_branch(repo, ctx.target_ref, is_full_ref=True):
        state["pre_promote_ignored"] = encode_paths_json(_git_ignored_files(repo, exclude_ledger=True, extra_ledger_paths=ctx.extra_ledger_paths))
        sub_ign_snap, sub_heads_snap = _snapshot_submodule_state(repo, state["pre_merge_sha"], cand_sha)
    else:
        state["pre_promote_ignored"] = []
    state["policy"]["pre_promote_sub_ignored"] = sub_ign_snap
    state["policy"]["pre_promote_sub_heads"] = sub_heads_snap
    state["rollback"] = None
    store.save_run(
        state,
        audit={
            "stage": "RELEASE",
            "event": "PROMOTE_INTENT",
            "head": cand_sha,
            "detail": {
                "pre_promote_ignored": state["pre_promote_ignored"],
                "pre_promote_sub_ignored": sub_ign_snap,
                "pre_promote_sub_heads": sub_heads_snap,
                "resolved_target_ref": ctx.target_ref,
            },
        },
    )


def _promotion_failure(ctx: _Workflow, cand_sha: str, exc: Exception) -> _Result:
    state, store = ctx.state, ctx.store
    if _is_candidate_promoted_suspended(ctx, cand_sha):
        state["promoted_sha"] = cand_sha
        if isinstance(exc, _GitTimeoutError) or ctx.current_elapsed_sec() > state["limits"]["max_wall_seconds"]:
            return _perform_release_rollback(ctx, cand_sha,
                "TRIPPED_TIMEOUT",
                EXIT_CIRCUIT_BREAKER,
                f"promotion timed out after moving {state['base_branch']} ({exc}); rolled back",
                "TRIPPED_TIMEOUT",
                timed_out=True,
            )
        return _perform_release_rollback(ctx, cand_sha,
            "ROLLED_BACK",
            EXIT_ROLLED_BACK,
            f"promotion failed after moving {state['base_branch']} ({exc}); rolled back",
            "AUTO_ROLLBACK",
        )
    if isinstance(exc, _GitTimeoutError):
        ctx.sync_elapsed()
        state["status"] = "TRIPPED_TIMEOUT"
        state["error"] = f"Promote timed out: {exc}"
        store.save_run(state, audit={"stage": "RELEASE", "event": "TRIPPED_TIMEOUT", "timed_out": True, "detail": {"reason": str(exc)}})
        return EXIT_CIRCUIT_BREAKER, state
    state["status"] = "FAILED"
    state["error"] = f"Promote failed: {exc}"
    store.save_run(state, audit={"stage": "RELEASE", "event": "PROMOTE_FAILED", "detail": {"error": str(exc)}})
    return EXIT_FAILED, state


def _promote_candidate_cas(ctx: _Workflow, integ_path: Path, cand_sha: str) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    cur_target_sha = _git_ref_sha(repo, ctx.target_ref)
    already_promoted = cur_target_sha == cand_sha and not _is_symbolic_ref(repo, ctx.target_ref) and (
        state.get("promoted_sha") == cand_sha
        or _has_git_promotion_ownership(repo, ctx.promo_ref, cand_sha)
    )
    if already_promoted:
        return _recover_promotion(ctx, integ_path, cand_sha)
    tripped = ctx.check_breakers("RELEASE")
    if tripped:
        return tripped
    if _has_cmd(ctx.deploy_check_cmd):
        blocked = ctx.start_iteration("RELEASE", preview=True)
        if blocked:
            return blocked
    if not integ_path.is_dir() or not _git_is_clean(integ_path) or _git_ignored_files(integ_path) or _git_ref_sha(integ_path, "HEAD") != cand_sha:
        state["status"] = "FAILED"
        state["error"] = "candidate worktree missing or altered before promotion"
        store.save_run(state)
        return EXIT_FAILED, state
    if blocked := graph_engine.advance(ctx, "finished", preview=True, reserve=int(_has_cmd(ctx.deploy_check_cmd))):
        return blocked
    reason = "renewal" if state["policy"].get("approval_invalidated") else None
    if paused := approval.interrupt(ctx, reason):
        return paused
    try:
        _record_promotion_intent(ctx, cand_sha)
        saga.journal_intent(ctx, ctx.target_ref, state["pre_merge_sha"], cand_sha, ctx.promo_ref)
        store.check_handoff(state["run_id"])
        approval.recheck(ctx)
        _promote_target_safe(
            repo,
            ctx.target_ref,
            state["pre_merge_sha"],
            cand_sha,
            extra_ledger_paths=ctx.extra_ledger_paths,
            promo_ref=ctx.promo_ref,
        )
        state["promoted_sha"] = cand_sha
        saga.reconcile(ctx)
        store.save_run(state, audit={"stage": "RELEASE", "event": "PROMOTED", "head": cand_sha})
    except (HandoffRequested, LedgerTamperError):
        raise
    except Exception as exc:
        return _promotion_failure(ctx, cand_sha, exc)
    ctx.sync_elapsed()
    if ctx.current_elapsed_sec() > state["limits"]["max_wall_seconds"]:
        return _perform_release_rollback(ctx, cand_sha,
            "TRIPPED_TIMEOUT",
            EXIT_CIRCUIT_BREAKER,
            f"post-promote cumulative wall {ctx.current_elapsed_sec():.2f}s > max_wall_seconds ({state['limits']['max_wall_seconds']}s); rolled back {state['base_branch']}",
            "TRIPPED_TIMEOUT",
        )

    return None


def _deploy_interrupted(
    ctx: _Workflow, cand_sha: str, stats: dict[str, Any], exc: _RunnerSignalInterrupt,
) -> _Result:
    state = ctx.state
    tokens, cost = int(stats.get("tokens", 0)), stats.get("cost_usd", decimal.Decimal(0))
    ctx._record_usage(tokens, cost, bool(stats.get("token_overflow")))
    hit = ctx._check_breaker_reason()
    if not hit:
        state.update(status="INTERRUPTED", error=str(exc))
        ctx.store.save_run(state, audit={"stage": "RELEASE", "event": "INTERRUPTED", "tokens": tokens,
                                         "cost_usd": float(cost), "head": cand_sha, "detail": {"error": str(exc)}})
        raise exc
    # Cancellation must not prevent rollback of a promotion already over budget.
    code = hit[0]
    registry = _GIT_DEADLINE_LOCAL.proc_registry
    deadline = _GIT_DEADLINE_LOCAL.deadline
    _GIT_DEADLINE_LOCAL.proc_registry = None
    _GIT_DEADLINE_LOCAL.deadline = time.monotonic() + 15.0
    try:
        return _perform_release_rollback(
            ctx, cand_sha, code, EXIT_CIRCUIT_BREAKER,
            f"deploy_check breached limits ({code}) before signal interrupt ({exc}); rolled back {state['base_branch']}",
            code, timed_out=code == "TRIPPED_TIMEOUT", tokens=tokens, cost_usd=float(cost),
        )
    finally:
        _GIT_DEADLINE_LOCAL.proc_registry = registry
        _GIT_DEADLINE_LOCAL.deadline = deadline


def _validate_deploy_result(
    ctx: _Workflow, integ_path: Path, cand_sha: str, stats: dict[str, Any], audit: dict[str, Any],
) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    hit = ctx._check_breaker_reason()
    if audit["timed_out"] or hit:
        code = "TRIPPED_TIMEOUT" if audit["timed_out"] else hit[0]
        return _perform_release_rollback(
            ctx, cand_sha, code, EXIT_CIRCUIT_BREAKER,
            f"deploy_check breached limits ({code}); rolled back {state['base_branch']} to {state['pre_merge_sha']}",
            code, **audit,
        )
    if stats.get("drain_error") or audit["exit_code"]:
        reason = (f"stream parser failed ({stats['drain_error']})" if stats.get("drain_error")
                  else f"failed (rc={audit['exit_code']})")
        return _perform_release_rollback(
            ctx, cand_sha, "ROLLED_BACK", EXIT_ROLLED_BACK,
            f"deploy_check {reason}; rolled back {state['base_branch']} to {state['pre_merge_sha']}",
            "AUTO_ROLLBACK", **audit,
        )
    target_checked_out_here = repo in _worktrees_checking_out_branch(repo, ctx.target_ref, is_full_ref=True)
    if (
        _is_symbolic_ref(repo, ctx.target_ref)
        or not _git_is_clean(integ_path)
        or _git_ref_sha(integ_path, "HEAD") != cand_sha
        or _git_ref_sha(repo, ctx.target_ref) != cand_sha
        or (
            target_checked_out_here
            and not _git_is_clean(
                repo,
                exclude_ledger=True,
                extra_ledger_paths=ctx.extra_ledger_paths,
                allowed_untracked=_pre_ignored_set(ctx, cand_sha),
                sub_allowed_untracked=_pre_sub_ignored_map(ctx, cand_sha),
            )
        )
    ):
        return _perform_release_rollback(
            ctx, cand_sha, "ROLLED_BACK", EXIT_ROLLED_BACK,
            "deploy_check mutated candidate/target worktree or branch drifted; rolled back",
            "DEPLOY_CHECK_MUTATED", **audit,
        )
    ctx.sync_elapsed()
    if ctx.current_elapsed_sec() > state["limits"]["max_wall_seconds"]:
        return _perform_release_rollback(
            ctx, cand_sha, "TRIPPED_TIMEOUT", EXIT_CIRCUIT_BREAKER,
            f"post-deploy validation wall {ctx.current_elapsed_sec():.2f}s > max_wall_seconds ({state['limits']['max_wall_seconds']}s); rolled back",
            "TRIPPED_TIMEOUT", **audit,
        )
    store.commit_stage_completion(
        state, "RELEASE", duration_ms=audit["duration_ms"], input_sha=cand_sha, commit_sha=cand_sha,
        stdout_sha256=stats["stdout_sha256"], cmd_fingerprint=cmd_fingerprint(ctx.deploy_check_cmd),
        audit={"stage": "RELEASE", "event": "DEPLOY_CHECK_PASS", "head": cand_sha, **audit},
    )
    return None


def _run_deploy_check_stage(ctx: _Workflow, integ_path: Path, cand_sha: str) -> _Result | None:
    state, store = ctx.state, ctx.store
    if not _has_cmd(ctx.deploy_check_cmd):
        if state["policy"]["required_gates"]["deploy_check"]:
            return _perform_release_rollback(
                ctx, cand_sha, "FAILED", EXIT_USAGE,
                "deploy_check_cmd is required because RELEASE deploy check was configured", "MISSING_DEPLOY_CHECK",
            )
        store.commit_stage_completion(state, "RELEASE", input_sha=cand_sha, commit_sha=cand_sha, skipped_noop=True)
        return None

    blocked = ctx.start_iteration("RELEASE")
    if blocked:
        return blocked
    _GIT_DEADLINE_LOCAL.deadline = ctx.workflow_deadline_mono
    audit: dict[str, Any] = {}
    stats: dict[str, Any] = {}
    try:
        rem = ctx.remaining_wall_sec()
        if rem <= 0.0:
            return _perform_release_rollback(
                ctx, cand_sha, "TRIPPED_TIMEOUT", EXIT_CIRCUIT_BREAKER,
                f"deploy_check insufficient wall time ({rem:.3f}s)", "TRIPPED_TIMEOUT", timed_out=True,
            )
        timeout = min(state["limits"]["step_timeout_seconds"], rem)
        try:
            rc, _, _, timed_out, duration = _run_cmd_with_timeout(
                ctx.deploy_check_cmd, integ_path, timeout, backend=ctx.backend, protected=ctx.protected_files,
                kind="local_cmd" if isinstance(ctx.backend, LocalWorktreeBackend) else "verification_cmd",
                env_extra={**ctx.stage_env, "NA_STAGE": "RELEASE", "NA_RUN_ID": state["run_id"], "NA_CANDIDATE_SHA": cand_sha},
                stream_stats=stats, use_subreaper=True, proc_registry=ctx.proc_registry,
            )
        except _RunnerSignalInterrupt as exc:
            return _deploy_interrupted(ctx, cand_sha, stats, exc)
        tokens, cost = int(stats.get("tokens", 0)), stats.get("cost_usd", decimal.Decimal(0))
        ctx._record_usage(tokens, cost, bool(stats.get("token_overflow")))
        audit.update(exit_code=rc, duration_ms=duration, tokens=tokens, cost_usd=float(cost), timed_out=timed_out)
        store.verify_tamper_seal(state["run_id"], where="post_stage:DEPLOY_CHECK")
        return _validate_deploy_result(ctx, integ_path, cand_sha, stats, audit)
    except LedgerTamperError as exc:
        # Roll back from the in-memory promotion snapshot. Never trust a corrupted checkpoint.
        store.disarm_tamper_seal(state["run_id"])
        return _perform_release_rollback(ctx, cand_sha, "FAILED", EXIT_FAILED, str(exc),
                                         "LEDGER_TAMPER_DETECTED", **audit)
    except _GitTimeoutError as exc:
        audit["timed_out"] = True
        return _perform_release_rollback(
            ctx, cand_sha, "TRIPPED_TIMEOUT", EXIT_CIRCUIT_BREAKER,
            f"post-deploy git validation timed out ({exc}); rolled back {state['base_branch']}",
            "TRIPPED_TIMEOUT", **audit,
        )
    except HandoffRequested:
        raise
    except Exception as exc:
        return _perform_release_rollback(ctx, cand_sha, "ROLLED_BACK", EXIT_ROLLED_BACK,
                                         f"deploy_check exception: {exc}", "AUTO_ROLLBACK", **audit)


def _finalize_promoted_release(ctx: _Workflow, cand_sha: str, checks: dict[str, sqlite3.Row]) -> _Result:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    try:
        hit_final = ctx._check_breaker_reason()
        if hit_final:
            if _is_candidate_promoted_suspended(ctx, cand_sha):
                return _perform_release_rollback(ctx, cand_sha,
                    hit_final[0],
                    EXIT_CIRCUIT_BREAKER,
                    f"completed release breached limits ({hit_final[1]}); rolled back {state['base_branch']}",
                    hit_final[0],
                    timed_out=hit_final[0] == "TRIPPED_TIMEOUT",
                )
            return ctx.trip_breaker(hit_final[0], hit_final[1], "RELEASE")

        if _is_symbolic_ref(repo, ctx.target_ref):
            state["status"] = "FAILED"
            state["error"] = f"target ref '{safe_utf8_text(ctx.target_ref)}' became symbolic"
            store.save_run(state, audit={"stage": "RELEASE", "event": "FINAL_SYMBOLIC_REF"})
            return EXIT_FAILED, state
        final_target_sha = _git_ref_sha(repo, ctx.target_ref)
        if final_target_sha != cand_sha:
            state["status"] = "FAILED"
            state["error"] = f"target branch {state['base_branch']} is at {final_target_sha}, expected {cand_sha}"
            store.save_run(state, audit={"stage": "RELEASE", "event": "FINAL_SHA_MISMATCH", "head": final_target_sha})
            return EXIT_FAILED, state
        raw_pre = state.get("pre_promote_ignored")
        if raw_pre is None:
            det = store.last_audit_detail(state["run_id"], "RELEASE", "PROMOTE_INTENT", head=cand_sha)
            raw_pre = det.get("pre_promote_ignored", []) if isinstance(det, dict) else []
        final_pre_ignored = decode_paths_json(raw_pre)
        if repo in _worktrees_checking_out_branch(repo, ctx.target_ref, is_full_ref=True) and not _git_is_clean(
            repo,
            exclude_ledger=True,
            extra_ledger_paths=ctx.extra_ledger_paths,
            allowed_untracked=final_pre_ignored,
            sub_allowed_untracked=_pre_sub_ignored_map(ctx, cand_sha),
        ):
            state["status"] = "FAILED"
            state["error"] = f"target checkout for '{state['base_branch']}' is unsynchronized or dirty"
            store.save_run(state, audit={"stage": "RELEASE", "event": "FINAL_CHECKOUT_DIRTY", "head": final_target_sha})
            return EXIT_FAILED, state
        hit_post_check = ctx._check_breaker_reason()
        if hit_post_check:
            if _is_candidate_promoted_suspended(ctx, cand_sha):
                return _perform_release_rollback(ctx, cand_sha,
                    hit_post_check[0],
                    EXIT_CIRCUIT_BREAKER,
                    f"pre-commit release breached limits ({hit_post_check[1]}); rolled back {state['base_branch']}",
                    hit_post_check[0],
                    timed_out=hit_post_check[0] == "TRIPPED_TIMEOUT",
                )
            return ctx.trip_breaker(hit_post_check[0], hit_post_check[1], "RELEASE")
    except _GitTimeoutError as gt_final_exc:
        # P0-01: Final release validation timed out; reconcile ref ownership under suspended deadline and roll back
        if _is_candidate_promoted_suspended(ctx, cand_sha):
            return _perform_release_rollback(ctx, cand_sha,
                "TRIPPED_TIMEOUT",
                EXIT_CIRCUIT_BREAKER,
                f"final release validation timed out ({gt_final_exc}); rolled back {state['base_branch']}",
                "TRIPPED_TIMEOUT",
                timed_out=True,
            )
        return ctx.trip_breaker("TRIPPED_TIMEOUT", str(gt_final_exc), "RELEASE")
    # P0-06: Commit DONE before optional guarded cleanup (never turn committed DONE into TRIPPED_TIMEOUT)
    if blocked := graph_engine.advance(ctx, "finished"):
        return _perform_release_rollback(ctx, cand_sha, "TRIPPED_GRAPH", EXIT_CIRCUIT_BREAKER,
                                         state["error"], "TRIPPED_GRAPH")
    if state["policy"].get("saga"):
        state["policy"]["saga"][-1]["status"] = "irreversible"
    state["status"] = "DONE"
    state["current_stage"] = "DONE"
    state["final_sha"] = cand_sha
    ctx.sync_elapsed()
    store.save_run(state, audit={"stage": "DONE", "event": "WORKFLOW_DONE", "head": cand_sha, "detail": {"usage": state["usage"]}})
    ctx._run_guarded_cleanup(remove_worktrees=not ctx.keep_worktrees, delete_refs=True)
    try:
        _write_pr_evidence(ctx, checks)
    except OSError as exc:
        state["error"] = f"promoted {cand_sha} but failed to write PR evidence: {exc}"
        store.save_run(state)
        return EXIT_FAILED, state
    return EXIT_OK, state


def _stage_promote_and_deploy(ctx: _Workflow, integ_path: Path, cand_sha: str) -> _Result:
    checks, gate_err = _verify_candidate_promotion_gates(ctx, cand_sha)
    if gate_err is not None:
        return gate_err
    assert checks is not None

    if "RELEASE" not in ctx.state["completed_stages"]:
        prom_err = _promote_candidate_cas(ctx, integ_path, cand_sha)
        if prom_err is not None:
            return prom_err
        dep_err = _run_deploy_check_stage(ctx, integ_path, cand_sha)
        if dep_err is not None:
            return dep_err

    return _finalize_promoted_release(ctx, cand_sha, checks)
