"""Discovery, clarification and design stages."""

from __future__ import annotations

import decimal
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..git_cas import (
    _GIT_DEADLINE_LOCAL,
    _create_worktree,
    _delete_runner_ref,
    _git,
    _git_full_bytes,
    _git_is_ancestor,
    _git_is_clean,
    _git_tree_entry,
    _safe_remove_worktree,
    _wt_expected_git_dir,
)
from ..util import cmd_fingerprint, strict_json_loads
from ..verdict_stream import (
    _run_cmd_with_timeout,
    _RunnerSignalInterrupt,
)
from .common import _INTEGRATION_STAGES, EXIT_FAILED, _has_cmd, _Result

if TYPE_CHECKING:
    from ..workflow_context import _Workflow


def _stage_discovery(ctx: _Workflow) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    # Stage 0: Optional capability discovery (fail closed on execution/guardrail error)
    if "DISCOVERY" not in state["completed_stages"] and state.get("query"):
        state["current_stage"] = "DISCOVERY"
        tripped_pre_disc = ctx.check_breakers("DISCOVERY")
        if tripped_pre_disc:
            return tripped_pre_disc
        auto_mount = shutil.which("auto-mount-caps")
        if not auto_mount:
            store.commit_stage_completion(
                state, "DISCOVERY", skipped_noop=True, audit={"stage": "DISCOVERY", "event": "CAPABILITY_UNAVAILABLE"}
            )
        else:
            rem = ctx.remaining_wall_sec()
            if rem <= 0.0:
                return ctx.trip_breaker("TRIPPED_TIMEOUT", "DISCOVERY insufficient remaining wall time", "DISCOVERY")
            disc_stats: dict[str, Any] = {}
            blocked = ctx.start_iteration("DISCOVERY")
            if blocked:
                return blocked
            try:
                rc, out, err, timed_out, dur_ms = _run_cmd_with_timeout(
                    [auto_mount, "--query", state["query"], "--max-mcp", "3"],
                    repo,
                    min(30.0, state["limits"]["step_timeout_seconds"], rem),
                    env_extra=ctx.stage_env,
                    stream_stats=disc_stats,
                    use_subreaper=True,
                    proc_registry=ctx.proc_registry,
                )
            except _RunnerSignalInterrupt as sig_disc_exc:
                d_toks = int(disc_stats.get("tokens", 0))
                d_cost_dec = disc_stats.get("cost_usd", decimal.Decimal(0))
                d_cost = float(d_cost_dec)
                def _mut_disc_sig(message=str(sig_disc_exc)) -> None:
                    ctx._record_usage(d_toks, d_cost_dec, bool(disc_stats.get("token_overflow")))
                    state["status"] = "INTERRUPTED"
                    state["error"] = message
                store.save_run(
                    state,
                    audit={"stage": "DISCOVERY", "event": "INTERRUPTED", "tokens": d_toks, "cost_usd": d_cost, "detail": {"error": str(sig_disc_exc)}},
                    mutate_state=_mut_disc_sig,
                )
                raise
            d_toks = int(disc_stats.get("tokens", 0))
            d_cost_dec = disc_stats.get("cost_usd", decimal.Decimal(0))
            d_cost = float(d_cost_dec)
            ctx._record_usage(d_toks, d_cost_dec, bool(disc_stats.get("token_overflow")))
            if timed_out:
                return ctx.trip_breaker("TRIPPED_TIMEOUT", "auto-mount-caps timed out", "DISCOVERY", tokens=d_toks, cost_usd=d_cost, duration_ms=dur_ms)
            disc_fail_event: str | None = None
            disc_fail_err: str | None = None
            disc_fail_detail: dict[str, Any] | None = None
            guardrails = None
            if rc != 0:
                disc_fail_event = "CAPABILITY_FAILED"
                disc_fail_err = f"auto-mount-caps failed (rc={rc}): {(err or out).strip()[:200]}"
            elif disc_stats.get("drain_error"):
                disc_fail_event = "CAPABILITY_INVALID_JSON"
                disc_fail_err = f"auto-mount-caps stream parser failed: {disc_stats['drain_error']}"
            elif disc_stats.get("stdout_truncated"):
                disc_fail_event = "CAPABILITY_OUTPUT_TRUNCATED"
                disc_fail_err = "auto-mount-caps stdout exceeded 2 MiB capture limit"
            else:
                try:
                    parsed_caps = strict_json_loads(out)
                except (ValueError, RecursionError) as exc:
                    disc_fail_event = "CAPABILITY_INVALID_JSON"
                    disc_fail_err = f"auto-mount-caps invalid JSON: {exc}"
                else:
                    guardrails = parsed_caps.get("guardrails") if isinstance(parsed_caps, dict) else None
                    sel_cnt = guardrails.get("selected_mcp_count") if isinstance(guardrails, dict) else None
                    sel_ok = isinstance(sel_cnt, int) and not isinstance(sel_cnt, bool) and 0 <= sel_cnt <= 3
                    if not isinstance(guardrails, dict) or guardrails.get("secrets_on_disk") is not False or not sel_ok:
                        disc_fail_event = "CAPABILITY_GUARDRAIL_FAIL"
                        disc_fail_err = f"auto-mount-caps guardrail violation: {guardrails}"
                        disc_fail_detail = {"guardrails": guardrails}
            if disc_fail_event:
                aud_fail: dict[str, Any] = {"stage": "DISCOVERY", "event": disc_fail_event, "exit_code": rc, "duration_ms": dur_ms, "tokens": d_toks, "cost_usd": d_cost}
                if disc_fail_detail:
                    aud_fail["detail"] = disc_fail_detail
                hit_disc = ctx._check_breaker_reason()
                if hit_disc:
                    store.save_run(state, audit=aud_fail)
                    return ctx.trip_breaker(hit_disc[0], hit_disc[1], "DISCOVERY")
                state["status"] = "FAILED"
                state["error"] = disc_fail_err
                store.save_run(state, audit=aud_fail)
                return EXIT_FAILED, state
            tripped_disc = ctx.check_breakers("DISCOVERY", tokens=d_toks, cost_usd=d_cost, duration_ms=dur_ms)
            if tripped_disc:
                return tripped_disc
            state["capability_discovery"] = guardrails
            store.commit_stage_completion(
                state, "DISCOVERY", duration_ms=dur_ms, audit={"stage": "DISCOVERY", "event": "CAPABILITY_MOUNT", "exit_code": 0, "duration_ms": dur_ms, "tokens": d_toks, "cost_usd": d_cost}
            )


def _stage_clarify(ctx: _Workflow) -> _Result | None:
    state = ctx.state
    if not state["policy"]["required_gates"].get("clarify"):
        return None
    state["current_stage"] = "CLARIFY"
    base = state["pre_merge_sha"]
    path = ctx.repo / ".neon-astra" / "worktrees" / state["run_id"] / "_clarify"
    wt = _create_worktree(ctx.repo, path, None, base)
    try:
        return ctx.run_stage(
            "CLARIFY", ctx.clarify_cmd, path, input_sha=base, require_cmd=True,
            env_extra={"NA_STAGE": "CLARIFY", "NA_RUN_ID": state["run_id"], "NA_BASE_SHA": base},
        )
    finally:
        _GIT_DEADLINE_LOCAL.deadline = None
        try:
            _safe_remove_worktree(ctx.repo, path, None, {base}, expected_git_dir=_wt_expected_git_dir(wt))
        finally:
            _GIT_DEADLINE_LOCAL.deadline = ctx.workflow_deadline_mono


def _design_non_doc_files(repo: Path, base: str, d_sha: str) -> list[str]:
    changed_set: set[str] = set()
    for cp in _git_full_bytes(
        repo,
        ["diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", f"{base}..{d_sha}"],
    ).decode("utf-8", errors="replace").split("\0"):
        if cp:
            changed_set.add(cp)
    rev_list = _git_full_bytes(
        repo,
        ["rev-list", f"{base}..{d_sha}"],
    ).decode("utf-8", errors="replace").splitlines()
    for rev_sha in rev_list:
        rev_sha = rev_sha.strip()
        if not rev_sha:
            continue
        for cp in _git_full_bytes(
            repo,
            ["diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "-m", "--no-renames", "--ignore-submodules=none", rev_sha],
        ).decode("utf-8", errors="replace").split("\0"):
            if cp:
                changed_set.add(cp)
    return sorted(cp for cp in changed_set if cp != "DESIGN.md")


def _design_md_is_regular(repo: Path, d_sha: str) -> bool:
    ent = _git_tree_entry(repo, d_sha, "DESIGN.md")
    if ent is None:
        return True
    return ent[0] in ("100644", "100755") and ent[1] == "blob"


def _record_design_lock(state: dict, entry: tuple[str, str, str] | None) -> None:
    if entry is not None:
        mode_dm, type_dm, oid_dm = entry
        state["policy"]["design_md_blob_sha"] = oid_dm
        state["policy"]["design_md_mode"] = mode_dm
        state["policy"]["design_md_type"] = type_dm
    else:
        state["policy"].pop("design_md_blob_sha", None)
        state["policy"].pop("design_md_mode", None)
        state["policy"].pop("design_md_type", None)


def _finish_design(ctx: _Workflow, design_wt_path: Path, design_pin_ref: str,
                   design_rejected: bool, design_dirty_preserved: bool) -> None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    s1_name = ctx.design_stage
    prev_d_fin = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
    _GIT_DEADLINE_LOCAL.deadline = time.monotonic() + 10.0
    pin_expected_shas: set[str] = {state["pre_merge_sha"]}
    try:
        if design_wt_path.is_dir():
            rc_dh, out_dh, _ = _git(design_wt_path, ["rev-parse", "--verify", "-q", "HEAD"], check=False)
            d_fin_head = out_dh.strip() if rc_dh == 0 else ""
            if d_fin_head and d_fin_head != state["pre_merge_sha"] and _git_is_ancestor(design_wt_path, state["pre_merge_sha"], d_fin_head):
                can_pin = (
                    s1_name == "DESIGN"
                    and not design_rejected
                    and not _design_non_doc_files(repo, state["pre_merge_sha"], d_fin_head)
                    and _design_md_is_regular(repo, d_fin_head)
                )
                if not can_pin:
                    _delete_runner_ref(repo, design_pin_ref)
                    pin_expected_shas.add(d_fin_head)
                else:
                    rc_pin, _, err_pin = _git(repo, ["update-ref", design_pin_ref, d_fin_head], check=False)
                    rc_ver, out_ver, _ = _git(repo, ["rev-parse", "--verify", "-q", design_pin_ref], check=False)
                    if rc_pin == 0 and rc_ver == 0 and out_ver.strip() == d_fin_head:
                        pin_expected_shas.add(d_fin_head)
                    else:
                        design_dirty_preserved = True
                        try:
                            store.save_run(
                                state,
                                audit={
                                    "stage": s1_name,
                                    "event": "DESIGN_PIN_FAILED",
                                    "head": d_fin_head,
                                    "detail": {
                                        "pin_ref": design_pin_ref,
                                        "preserved_worktree": str(design_wt_path),
                                        "error": (err_pin or "pin verification mismatch").strip(),
                                    },
                                },
                            )
                        except Exception:
                            pass
        if not design_dirty_preserved:
            _safe_remove_worktree(repo, design_wt_path, None, pin_expected_shas)
    except Exception:
        pass
    finally:
        _GIT_DEADLINE_LOCAL.deadline = prev_d_fin


def _run_design_draft(ctx: _Workflow, s1_downstream: list[str]) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    s1_name = ctx.design_stage
    design_wt_path = repo / ".neon-astra" / "worktrees" / state["run_id"] / "_design"
    try:
        _create_worktree(repo, design_wt_path, None, state["pre_merge_sha"])
    except RuntimeError as exc:
        state["status"] = "FAILED"
        state["error"] = str(exc)
        store.save_run(state, audit={"stage": s1_name, "event": "WORKTREE_BLOCKED", "detail": {"error": str(exc)}})
        return EXIT_FAILED, state
    design_dirty_preserved = False
    design_rejected = False
    design_pin_ref = f"refs/neon-astra/design/{state['run_id']}"
    design_md_entry = None

    def _validate_design_output(d_head: str) -> tuple[str, str, dict[str, Any]] | None:
        nonlocal design_dirty_preserved, design_rejected, design_md_entry
        if not _git_is_clean(design_wt_path):
            design_dirty_preserved = True
            return (
                "DIRTY_DESIGN_WORKTREE",
                f"{s1_name} left uncommitted changes in {design_wt_path}; commit design artifacts (e.g. DESIGN.md) before exiting",
                {"preserved_worktree": str(design_wt_path)},
            )
        if d_head != state["pre_merge_sha"] and not _git_is_ancestor(design_wt_path, state["pre_merge_sha"], d_head):
            design_rejected = True
            return (
                "INVALID_DESIGN_COMMIT",
                f"{s1_name} commit {d_head} does not descend from base {state['pre_merge_sha']}",
                {},
            )
        if s1_name == "DESIGN":
            if d_head != state["pre_merge_sha"]:
                non_design_files = _design_non_doc_files(repo, state["pre_merge_sha"], d_head)
                if non_design_files:
                    design_rejected = True
                    return (
                        "DESIGN_CODE_VIOLATION",
                        f"DESIGN stage must not modify non-DESIGN.md files: {', '.join(non_design_files[:5])}",
                        {"non_design_files": non_design_files},
                    )
            ent = _git_tree_entry(repo, d_head, "DESIGN.md")
            if ent is not None:
                mode_dm, type_dm, _oid_dm = ent
                if mode_dm not in ("100644", "100755") or type_dm != "blob":
                    design_rejected = True
                    return (
                        "INVALID_DESIGN_DOC",
                        f"DESIGN.md must be a regular file (got mode={mode_dm} type={type_dm})",
                        {},
                    )
            design_md_entry = ent
            if d_head != state["pre_merge_sha"]:
                _git(repo, ["update-ref", design_pin_ref, d_head])
        return None

    s1_req_cmd = (not ctx.dry_run_only and state["mode"] == "optimization_loop") or bool(
        state.get("policy", {}).get("required_gates", {}).get("design")
    )
    try:
        return ctx.run_stage(
            s1_name,
            ctx.design_cmd,
            design_wt_path,
            input_sha=state["pre_merge_sha"],
            env_extra={"NA_STAGE": s1_name, "NA_RUN_ID": state["run_id"], "NA_BASE_SHA": state["pre_merge_sha"]},
            require_cmd=s1_req_cmd,
            downstream_stages=s1_downstream,
            post_validate=_validate_design_output if _has_cmd(ctx.design_cmd) else None,
            on_commit_mutate=(lambda _: _record_design_lock(state, design_md_entry))
            if s1_name == "DESIGN" and _has_cmd(ctx.design_cmd) else None,
        )
    finally:
        _finish_design(ctx, design_wt_path, design_pin_ref, design_rejected, design_dirty_preserved)


def _stage_design(ctx: _Workflow) -> _Result | None:
    repo, state, store = ctx.repo, ctx.state, ctx.store
    # Stage 1: Design or Baseline runs in a clean detached worktree at pre_merge_sha
    s1_name = ctx.design_stage
    state["current_stage"] = s1_name
    s1_downstream = [f"BUILD:{m}" for m in state["modules"]] + _INTEGRATION_STAGES
    s1_fp = cmd_fingerprint(ctx.design_cmd)
    s1_cached = state["completed_stages"].get(s1_name)
    keep_s1_cached = bool(
        s1_cached
        and s1_cached.get("input_sha") == state["pre_merge_sha"]
        and (s1_cached.get("cmd_fingerprint") == s1_fp or (ctx.resume_run_id and not _has_cmd(ctx.design_cmd)))
    )
    if not keep_s1_cached:
        res = _run_design_draft(ctx, s1_downstream)
        if res:
            return res
    else:
        store.save_run(state, audit={"stage": s1_name, "event": "SKIP_CACHED", "head": state["pre_merge_sha"]})

    design_head_cand = ctx.build_base_sha
    if design_head_cand and design_head_cand != state["pre_merge_sha"]:
        rc_has_d, _, _ = _git(repo, ["cat-file", "-e", f"{design_head_cand}^{{commit}}"], check=False)
        if rc_has_d != 0 or not _git_is_ancestor(repo, state["pre_merge_sha"], design_head_cand):
            state["status"] = "FAILED"
            state["error"] = f"persisted {s1_name} commit {design_head_cand} is missing or does not descend from {state['pre_merge_sha']}"
            store.save_run(state, audit={"stage": s1_name, "event": "MISSING_DESIGN_COMMIT", "head": design_head_cand})
            return EXIT_FAILED, state
