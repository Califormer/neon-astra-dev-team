"""Workflow entry points and compatibility exports."""

from __future__ import annotations

import os
import re
import signal
import sqlite3
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import approval, context_projector, control_plane, doctor, guards
from . import graph_engine as graph_engine
from . import reconciler as reconciler
from . import saga as saga
from . import sandbox as sandbox
from . import transport_guard as transport_guard
from .adapters import CODEX as CODEX
from .adapters import REGISTRY as REGISTRY
from .adapters.codex import CODEX_TIER_MAP as CODEX_TIER_MAP
from .adapters.codex import DEFAULT_CODEX_MODEL
from .adapters.codex import resolve_codex_bin as resolve_codex_bin
from .config import (
    AuditConfig,
    BudgetConfig,
    FixLoopConfig,
    JevConfig,
    WorkflowRunConfig,
    select_adapters,
)
from .git_cas import (
    _GIT_DEADLINE_LOCAL,
    _git_is_clean,
    _GitTimeoutError,
)
from .git_cas import _cleanup_all_worktrees as _cleanup_all_worktrees
from .git_cas import _decode_sub_ignored_map as _decode_sub_ignored_map
from .git_cas import _delete_runner_ref as _delete_runner_ref
from .git_cas import _git as _git
from .git_cas import _git_branch as _git_branch
from .git_cas import _git_common_dir as _git_common_dir
from .git_cas import _git_full_bytes as _git_full_bytes
from .git_cas import _git_ignored_files as _git_ignored_files
from .git_cas import _git_is_ancestor as _git_is_ancestor
from .git_cas import _git_ref_sha as _git_ref_sha
from .git_cas import _git_toplevel as _git_toplevel
from .git_cas import _has_git_promotion_ownership as _has_git_promotion_ownership
from .git_cas import _is_symbolic_ref as _is_symbolic_ref
from .git_cas import _resolve_symbolic_ref as _resolve_symbolic_ref
from .git_cas import _sync_base_branch as _sync_base_branch
from .git_cas import _sync_changed_submodules as _sync_changed_submodules
from .git_cas import (
    _verify_managed_worktree_identity as _verify_managed_worktree_identity,
)
from .git_cas import _worktrees_checking_out_branch as _worktrees_checking_out_branch
from .git_cas import _wt_path as _wt_path
from .git_cas import heal_interrupted_git_state as heal_interrupted_git_state
from .ledger import FileClaimConflict as FileClaimConflict
from .ledger import (
    HandoffRequested,
    LedgerTamperError,
    RepoLock,
    StateStore,
    load_audit_key,
)
from .process_runner import ProcessRunner as ProcessRunner
from .release import _stage_promote_and_deploy as _stage_promote_and_deploy
from .release import _stage_review as _stage_review
from .run_bootstrap import TERMINAL_STATUSES as TERMINAL_STATUSES
from .run_bootstrap import _adapter_digest as _adapter_digest
from .run_bootstrap import _append_lesson as _append_lesson
from .run_bootstrap import _bind_policy as _bind_policy
from .run_bootstrap import _contract_policy as _contract_policy
from .run_bootstrap import _hydrate_resume as _hydrate_resume
from .run_bootstrap import _InvalidRun as _InvalidRun
from .run_bootstrap import _ledger_paths as _ledger_paths
from .run_bootstrap import _load_resume as _load_resume
from .run_bootstrap import _new_run as _new_run
from .run_bootstrap import _prepare_repository as _prepare_repository
from .run_bootstrap import _resolve_run_target as _resolve_run_target
from .run_bootstrap import _resolve_sandbox as _resolve_sandbox
from .run_bootstrap import _RunInputs as _RunInputs
from .run_bootstrap import _TerminalRun as _TerminalRun
from .run_bootstrap import _validate_explicit_cmd as _validate_explicit_cmd
from .run_bootstrap import _validate_resume_identity as _validate_resume_identity
from .stage_attempt import _StageAttempt as _StageAttempt
from .stage_pipeline import _build_and_review as _build_and_review
from .stage_pipeline import _coordinate_stages as _coordinate_stages
from .stage_pipeline import _execute_workflow_stages as _execute_workflow_stages
from .stage_pipeline import _recover_rollback as _recover_rollback
from .stage_pipeline import (
    _validate_run_gates_and_contracts as _validate_run_gates_and_contracts,
)
from .stage_pipeline import (
    _validate_skip_to_release_fingerprints as _validate_skip_to_release_fingerprints,
)
from .stages.build import _build_module as _build_module
from .stages.build import _check_module_claims as _check_module_claims
from .stages.build import _commit_integration as _commit_integration
from .stages.build import _merge_modules as _merge_modules
from .stages.build import _run_module_builds as _run_module_builds
from .stages.build import _setup_module_worktrees as _setup_module_worktrees
from .stages.build import _stage_build_and_merge as _stage_build_and_merge
from .stages.common import _CANDIDATE_GATES as _CANDIDATE_GATES
from .stages.common import _INTEGRATION_STAGES as _INTEGRATION_STAGES
from .stages.common import EXIT_CIRCUIT_BREAKER as EXIT_CIRCUIT_BREAKER
from .stages.common import EXIT_FAILED as EXIT_FAILED
from .stages.common import EXIT_MERGE_CONFLICT as EXIT_MERGE_CONFLICT
from .stages.common import EXIT_OK as EXIT_OK
from .stages.common import EXIT_ROLLED_BACK as EXIT_ROLLED_BACK
from .stages.common import EXIT_USAGE as EXIT_USAGE
from .stages.common import _chain_fingerprint as _chain_fingerprint
from .stages.common import _Command as _Command
from .stages.common import _has_cmd as _has_cmd
from .stages.common import _normalize_modules as _normalize_modules
from .stages.common import _Result as _Result
from .stages.design import _design_md_is_regular as _design_md_is_regular
from .stages.design import _design_non_doc_files as _design_non_doc_files
from .stages.design import _finish_design as _finish_design
from .stages.design import _record_design_lock as _record_design_lock
from .stages.design import _run_design_draft as _run_design_draft
from .stages.design import _stage_clarify as _stage_clarify
from .stages.design import _stage_design as _stage_design
from .stages.design import _stage_discovery as _stage_discovery
from .util import SQLITE_MAX_INT as SQLITE_MAX_INT
from .util import cmd_fingerprint as cmd_fingerprint
from .util import decode_os_str as decode_os_str
from .util import decode_paths_json as decode_paths_json
from .util import encode_os_str as encode_os_str
from .util import fmt_int as fmt_int
from .util import now_iso as now_iso
from .util import safe_utf8_text as safe_utf8_text
from .util import validate_limits
from .verdict_parser import _evaluate_review_verdict as _evaluate_review_verdict
from .verdict_stream import _COST_DECIMAL_PREC as _COST_DECIMAL_PREC
from .verdict_stream import (
    _ActiveProcRegistry,
    _RunnerSignalInterrupt,
)
from .verdict_stream import _add_decimal_cost as _add_decimal_cost
from .verdict_stream import _run_cmd_with_timeout as _run_cmd_with_timeout
from .verdict_stream import _to_decimal_cost as _to_decimal_cost
from .version import SCHEMA_VERSION
from .workflow_context import _Workflow as _Workflow
from .workflow_context import build_codex_exec_cmd as build_codex_exec_cmd


@contextmanager
def _runner_processes() -> Iterator[_ActiveProcRegistry]:
    proc_registry = _ActiveProcRegistry()
    _GIT_DEADLINE_LOCAL.proc_registry = proc_registry
    prev_sigterm = None
    prev_sigint = None
    in_main_thread = threading.current_thread() is threading.main_thread()
    if in_main_thread:
        def _handle_signal(signum: int, _frame: Any) -> None:
            proc_registry.request_cancel(signum)
            raise _RunnerSignalInterrupt(signum)
        if hasattr(signal, "SIGTERM"):
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        if hasattr(signal, "SIGINT"):
            prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
    try:
        yield proc_registry
    finally:
        _GIT_DEADLINE_LOCAL.deadline = None
        _GIT_DEADLINE_LOCAL.proc_registry = None
        proc_registry.kill_all()
        if in_main_thread:
            if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None and hasattr(signal, "SIGINT"):
                signal.signal(signal.SIGINT, prev_sigint)


def _run_failure(
    exc: Exception, state: dict[str, Any] | None, db: Path, ctx: _Workflow | None,
) -> _Result:
    code, status, event = EXIT_FAILED, "FAILED", "UNHANDLED_ERROR"
    message = str(exc)
    if isinstance(exc, LedgerTamperError):
        event = "LEDGER_TAMPER_DETECTED"
    elif isinstance(exc, _RunnerSignalInterrupt):
        code, status, event = 128 + exc.signum, "INTERRUPTED", "INTERRUPTED"
    elif isinstance(exc, _GitTimeoutError):
        code, status, event = EXIT_CIRCUIT_BREAKER, "TRIPPED_TIMEOUT", "TRIPPED_TIMEOUT"
        if ctx:
            ctx.sync_elapsed()
    else:
        message = f"{type(exc).__name__}: {exc}"
    if state is None or (state["status"] != "RUNNING" and not isinstance(exc, LedgerTamperError)):
        return code, {"status": status, "error": message}
    state.update(status=status, error=message)
    try:
        with StateStore(db, must_exist=True, hmac_key=ctx.store.hmac_key if ctx else None,
                        audit_anchor_file=ctx.store.audit_anchor_file if ctx else None) as store:
            store.save_run(state, audit={"stage": state["current_stage"], "event": event,
                                        "timed_out": status == "TRIPPED_TIMEOUT", "detail": {"error": message}})
    except (OSError, RuntimeError, sqlite3.Error, HandoffRequested, ValueError) as write_error:
        state["error"] += f" (could not save failure: {write_error})"
    return code, state


def run_workflow(
    repo_path: Path,
    mode: str | None = None,
    modules: list[str] | None = None,
    base_branch: str | None = None,
    query: str = "",
    design_cmd: str | list[str] | None = None,
    dev_cmd: str | list[str] | None = None,
    review_cmd: str | list[str] | None = None,
    deploy_check_cmd: str | list[str] | None = None,
    codex_dev_prompt: str | None = None,
    codex_review_prompt: str | None = None,
    codex_tier: str = "high",
    codex_model: str = DEFAULT_CODEX_MODEL,
    codex_bin: str | None = None,
    max_wall_seconds: float | None = None,
    step_timeout_seconds: float | None = None,
    max_tokens: int | None = None,
    max_cost_usd: float | None = None,
    resume_run_id: str | None = None,
    db_path: Path | None = None,
    keep_worktrees: bool = False,
    allow_noop_stages: bool = False,
    *,
    max_iterations: int | None = None,
    sync_main: bool = False,
    fallback_dev_cmd: _Command = None,
    fallback_review_cmd: _Command = None,
    clarify_cmd: _Command = None,
    clarify_contract: str | Path | None = None,
    test_cmd: _Command = None,
    qa_cmd: _Command = None,
    allow_untested_promote: bool = False,
    pr_evidence: str | Path | None = None,
    enforce_claims: bool = False,
    require_distinct_reviewer: bool = False,
    require_verified_provenance: bool = False,
    require_structured_verdict: bool | None = None,
    require_review_isolation: bool | None = None,
    review_block_severity: str | None = None,
    audit_hmac_key_file: str | Path | None = None,
    audit_anchor_file: str | Path | None = None,
    control_plane_mode: str | None = None,
    fix_loop_mode: str | None = None,
    graph: dict | None = None,
    formula_sha256: str | None = None,
    approve_checkpoint: str | None = None,
    protected_branches: str | None = None,
    protected_paths: str | None = None,
    max_diff_bytes: int | None = None,
    max_diff_files: int | None = None,
    jev_send_code: bool = False,
    distilled_rules: str | Path | None = None,
    lint_cmd: _Command = None,
    jev_mode: str = "off",
    jev_on_error: str = "escalate",
    allow_env: str = "",
    sandbox_backend: str | None = None,
    require_sandbox: bool = False,
    allow_network_fs: bool = False,
    docker_image: str | None = None,
    sandbox_user: str | None = None,
    jev_endpoint: str | None = None,
    jev_url: str | None = None,
    jev_model: str = control_plane.MODEL,
    jev_timeout_ms: int = 6000,
    jev_env_file: str | Path | None = None,
    trusted_codex_bin: str | Path | None = None,
    trusted_codex_sha256: str | None = None,
    module_claims: dict[str, list[str]] | None = None,
    _stage_is_clean: Callable[[Path], bool] = _git_is_clean,
    builder_adapter: str | None = None,
    reviewer_adapter: str | None = None,
) -> tuple[int, dict[str, Any]]:
    if control_plane_mode is not None:
        warnings.warn("control_plane_mode is deprecated, use fix_loop_mode", FutureWarning, stacklevel=2)
    arguments = locals()
    return run_configured(WorkflowRunConfig(
        **{k: arguments[k] for k in WorkflowRunConfig.__dataclass_fields__ if k in arguments},
        audit=AuditConfig(audit_hmac_key_file, audit_anchor_file),
        budget=BudgetConfig(max_wall_seconds, step_timeout_seconds, max_tokens, max_cost_usd, max_iterations),
        fix_loop=FixLoopConfig(fix_loop_mode if fix_loop_mode is not None else control_plane_mode or "off"),
        jev=JevConfig(jev_send_code, jev_mode, jev_on_error, jev_endpoint or jev_url, jev_model, jev_timeout_ms, jev_env_file),
    ))


def run_configured(cfg: WorkflowRunConfig) -> _Result:
    try:
        cfg = select_adapters(cfg)
    except ValueError as exc:
        return EXIT_USAGE, {"status": "FAILED", "error": str(exc)}
    for cname, cval in (
        ("clarify_cmd", cfg.clarify_cmd),
        ("design_cmd", cfg.design_cmd),
        ("dev_cmd", cfg.dev_cmd),
        ("fallback_dev_cmd", cfg.fallback_dev_cmd),
        ("fallback_review_cmd", cfg.fallback_review_cmd),
        ("lint_cmd", cfg.lint_cmd),
        ("test_cmd", cfg.test_cmd),
        ("qa_cmd", cfg.qa_cmd),
        ("review_cmd", cfg.review_cmd),
        ("deploy_check_cmd", cfg.deploy_check_cmd),
        ("codex_dev_prompt", cfg.codex_dev_prompt),
        ("codex_review_prompt", cfg.codex_review_prompt),
    ):
        err_msg = _validate_explicit_cmd(cname, cval)
        if err_msg:
            return EXIT_USAGE, {"status": "FAILED", "error": err_msg}

    if cfg.resume_run_id is not None and not str(cfg.resume_run_id).strip():
        return EXIT_USAGE, {"status": "FAILED", "error": "resume_run_id must be non-empty when provided"}
    if cfg.base_branch is not None and not str(cfg.base_branch).strip():
        return EXIT_USAGE, {"status": "FAILED", "error": "base_branch must be non-empty when provided"}

    lim_err = validate_limits(cfg.budget.max_wall_seconds, cfg.budget.step_timeout_seconds, cfg.budget.max_tokens, cfg.budget.max_cost_usd,
                               0 if cfg.budget.max_iterations is None else cfg.budget.max_iterations)
    if lim_err:
        return EXIT_USAGE, {"status": "FAILED", "error": lim_err}
    if cfg.trusted_codex_sha256 is not None and not re.fullmatch(r"[a-fA-F0-9]{64}", cfg.trusted_codex_sha256.strip()):
        return EXIT_USAGE, {"status": "FAILED", "error": "--trusted-codex-sha256 requires 64 hexadecimal digits"}
    if cfg.review_block_severity is not None and cfg.review_block_severity not in ("any", "low", "medium", "high"):
        return EXIT_USAGE, {"status": "FAILED", "error": "--review-block-severity must be one of any, low, medium, high"}
    limits = dict(max_wall_seconds=cfg.budget.max_wall_seconds, step_timeout_seconds=cfg.budget.step_timeout_seconds,
                  max_cost_usd=cfg.budget.max_cost_usd, max_tokens=cfg.budget.max_tokens, max_iterations=cfg.budget.max_iterations)
    inputs = _RunInputs(cfg.mode, cfg.modules, cfg.base_branch, cfg.allow_noop_stages, cfg.design_cmd, cfg.dev_cmd, cfg.review_cmd,
                        cfg.deploy_check_cmd, cfg.codex_dev_prompt, cfg.codex_review_prompt,
                        {k: v for k, v in limits.items() if v is not None}, cfg.require_structured_verdict, cfg.require_review_isolation,
                        cfg.review_block_severity)
    try:
        repo, common_dir, lessons, resolved_db, extra_ledger_paths, contract_policy = _prepare_repository(
            cfg.repo_path, cfg.db_path, cfg.clarify_contract, cfg.resume_run_id,
        )
        checks = doctor.storage(repo, common_dir, resolved_db, cfg.audit.audit_anchor_file, cfg.allow_network_fs)
        for name, result in checks.items():
            if result["status"] == "FAIL":
                raise _InvalidRun(f"network filesystem on {name} ({result['detail']}) requires --allow-network-fs")
        for name, result in doctor.prerequisites(repo).items():
            if result["status"] == "FAIL":
                raise _InvalidRun(f"{name} unavailable: {result['detail']}")
    except ValueError as exc:
        return EXIT_USAGE, {"status": "FAILED", "error": str(exc)}
    return _execute_run(cfg, inputs, repo, common_dir, lessons, resolved_db, extra_ledger_paths, contract_policy)


def _prepare_execution(ctx, cfg):
    policy = ctx.state["policy"]
    try:
        if not cfg.resume_run_id:
            _resolve_sandbox(cfg, policy)
        elif "sandbox" not in policy:
            if ctx.state["schema_version"] == SCHEMA_VERSION:
                raise _InvalidRun("missing pinned sandbox profile")
            # Pre-v5 runs executed locally before sandbox profiles existed.
            policy["sandbox"] = ["local", None, None]
        adapters = [cfg.builder_adapter, cfg.reviewer_adapter]
        if not cfg.resume_run_id and any(adapters):
            policy["adapter_sha256"] = _adapter_digest(cfg)
        _bind_policy(ctx, cfg)
        if cfg.resume_run_id:
            if recovered := _recover_rollback(ctx):
                return recovered
            if policy.get("adapter_sha256") != (_adapter_digest(cfg) if any(adapters) else None):
                raise _InvalidRun("adapter configuration changed on resume")
            _resolve_sandbox(cfg, policy)
        return approval.resume(ctx, cfg.approve_checkpoint)
    except ValueError as exc:
        raise _InvalidRun(str(exc)) from exc


def _execute_run(cfg, inputs, repo, common_dir, lessons, resolved_db, extra_ledger_paths, contract_policy):
    lock_path = common_dir / "neon-astra-runner.lock"
    start_mono = time.monotonic()

    try:
        repo_lock = RepoLock(lock_path)
        repo_lock.__enter__()
    except RuntimeError as exc:
        return EXIT_FAILED, {"status": "LOCKED", "error": str(exc)}
    except OSError as exc:
        return EXIT_FAILED, {"status": "FAILED", "error": f"Failed to acquire repository lock {lock_path}: {exc}"}

    active_state = ctx = limits_changed_detail = None
    try:
        try:
            store_ctx = StateStore(resolved_db, must_exist=cfg.resume_run_id is not None,
                                   hmac_key=load_audit_key(cfg.audit.audit_hmac_key_file), audit_anchor_file=cfg.audit.audit_anchor_file)
        except (RuntimeError, sqlite3.Error, ValueError, OSError) as exc:
            if cfg.resume_run_id is not None:
                return EXIT_USAGE, {"status": "FAILED", "error": str(exc)}
            raise
        with store_ctx as store, _runner_processes() as proc_registry:
            try:
                rules = context_projector.load_rules(cfg.distilled_rules)
                stage_env = guards.allowed_extras(cfg.allow_env)
                control = control_plane.ControlPlane(
                    store, "", mode=cfg.jev.mode, fix_loop_mode=cfg.fix_loop.mode, on_error=cfg.jev.on_error,
                    endpoint=cfg.jev.jev_endpoint, model=cfg.jev.jev_model, timeout_ms=cfg.jev.jev_timeout_ms,
                    env_file=cfg.jev.jev_env_file, send_code=cfg.jev.send_code,
                )
            except (ValueError, OSError) as exc:
                raise _InvalidRun(str(exc)) from exc
            if cfg.resume_run_id is not None:
                state, limits_changed_detail = _load_resume(store, cfg.resume_run_id, repo, common_dir, inputs)
            else:
                state = _new_run(repo, common_dir, resolved_db, inputs, cfg.query, contract_policy)
            eff_base_branch, target_ref = _resolve_run_target(state, repo, cfg.base_branch, cfg.resume_run_id)
            control.run_id = state["run_id"]
            control.before_send = lambda stage, detail: store.save_run(
                state, audit={"stage": stage, "event": "JEV_PAYLOAD", "detail": detail})
            active_state = state
            prior_elapsed_ms = int(state.get("elapsed_ms", 0))
            dry_run_only = bool(state["policy"].get("allow_noop_stages", False)) or bool(cfg.allow_noop_stages)
            promo_ref = f"refs/neon-astra/promoted/{state['run_id']}"
            if not lessons.is_symlink() and lessons.is_file():
                stage_env["NA_LESSONS_PATH"] = str(lessons)
            ctx = _Workflow(
                repo=repo, store=store, state=state, start_mono=start_mono, control=control,
                prior_elapsed_ms=prior_elapsed_ms, proc_registry=proc_registry,
                extra_ledger_paths=extra_ledger_paths, target_ref=target_ref, promo_ref=promo_ref,
                resume_run_id=cfg.resume_run_id, dry_run_only=dry_run_only, keep_worktrees=cfg.keep_worktrees,
                stage_env=stage_env, clarify_cmd=cfg.clarify_cmd,
                protected_files=tuple(Path(p).expanduser() for p in (resolved_db, cfg.audit.audit_anchor_file,
                    cfg.audit.audit_hmac_key_file or os.getenv("NA_AUDIT_HMAC_KEY_FILE"), cfg.jev.jev_env_file) if p),
                builder_adapter=cfg.builder_adapter, reviewer_adapter=cfg.reviewer_adapter,
                design_cmd=cfg.design_cmd, dev_cmd=cfg.dev_cmd, review_cmd=cfg.review_cmd,
                fallback_dev_cmd=cfg.fallback_dev_cmd, fallback_review_cmd=cfg.fallback_review_cmd,
                test_cmd=cfg.test_cmd, qa_cmd=cfg.qa_cmd, lint_cmd=cfg.lint_cmd, rules=rules,
                pr_evidence=Path(cfg.pr_evidence).expanduser() if cfg.pr_evidence is not None else repo / ".neon-astra" / f"pr-evidence-{state['run_id']}.md",
                deploy_check_cmd=cfg.deploy_check_cmd, codex_dev_prompt=cfg.codex_dev_prompt,
                codex_review_prompt=cfg.codex_review_prompt, codex_model=cfg.codex_model, codex_tier=cfg.codex_tier,
                codex_bin=cfg.codex_bin, stage_is_clean=cfg._stage_is_clean,
                enforce_claims=bool(cfg.enforce_claims or state["policy"].get("enforce_claims")),
                require_distinct_reviewer=bool(cfg.require_distinct_reviewer or state["policy"].get("require_distinct_reviewer")),
                require_verified_provenance=cfg.require_verified_provenance or state["policy"].get("require_verified_provenance", False),
                trusted_codex_bin=Path(cfg.trusted_codex_bin).expanduser().resolve() if cfg.trusted_codex_bin is not None else None,
                trusted_codex_sha256=cfg.trusted_codex_sha256, case_insensitive=guards.repo_ignorecase(repo),
            )
            if stopped := _prepare_execution(ctx, cfg):
                return stopped
            return _coordinate_stages(ctx, eff_base_branch, cfg.clarify_contract, cfg.allow_untested_promote,
                                      cfg.sync_main, limits_changed_detail, cfg.module_claims)
    except _InvalidRun as exc:
        return EXIT_USAGE, {"status": "FAILED", "error": str(exc)}
    except _TerminalRun as exc:
        return EXIT_FAILED, {"status": exc.status, "error": str(exc)}
    except HandoffRequested as exc:
        return EXIT_FAILED, {"run_id": exc.run_id, "status": exc.status, "error": str(exc)}
    except (_RunnerSignalInterrupt, _GitTimeoutError, RuntimeError, OSError, sqlite3.Error, ValueError) as exc:
        return _run_failure(exc, active_state, resolved_db, ctx)
    finally:
        try:
            if active_state is not None:
                _append_lesson(lessons, active_state)
        except OSError as exc:
            print(f"cannot append {lessons}: {exc}", file=sys.stderr)
        finally:
            repo_lock.__exit__(None, None, None)
