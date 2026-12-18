"""Workflow execution, stage boundaries, recovery and resource budgets."""

from __future__ import annotations

import decimal
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import approval, context_projector, control_plane, doctor, graph_engine, guards, reconciler, saga, sandbox, transport_guard
from .process_runner import ProcessRunner
from .config import (
    AuditConfig,
    BudgetConfig,
    FixLoopConfig,
    JevConfig,
    WorkflowRunConfig,
)
from .git_cas import (
    _GIT_DEADLINE_LOCAL,
    _cleanup_all_worktrees,
    _decode_sub_ignored_map,
    _delete_runner_ref,
    _git,
    _git_branch,
    _git_common_dir,
    _git_full_bytes,
    _git_ignored_files,
    _git_is_ancestor,
    _git_is_clean,
    _git_ref_sha,
    _git_toplevel,
    _GitTimeoutError,
    _has_git_promotion_ownership,
    _is_symbolic_ref,
    _resolve_symbolic_ref,
    _sync_base_branch,
    _sync_changed_submodules,
    _verify_managed_worktree_identity,
    _worktrees_checking_out_branch,
    _wt_path,
    heal_interrupted_git_state,
)
from .ledger import (
    FileClaimConflict,
    HandoffRequested,
    LedgerTamperError,
    RepoLock,
    StateStore,
    load_audit_key,
)
from .release import _stage_promote_and_deploy, _stage_review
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
from .adapters import CODEX, REGISTRY
from .config import select_adapters
from .verdict_parser import _evaluate_review_verdict
from .adapters.codex import CODEX_TIER_MAP, DEFAULT_CODEX_MODEL, resolve_codex_bin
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
from .util import (
    SQLITE_MAX_INT,
    cmd_fingerprint,
    decode_os_str,
    decode_paths_json,
    encode_os_str,
    fmt_int,
    now_iso,
    safe_utf8_text,
    validate_limits,
)
from .verdict_stream import (
    _COST_DECIMAL_PREC,
    _ActiveProcRegistry,
    _add_decimal_cost,
    _run_cmd_with_timeout,
    _RunnerSignalInterrupt,
    _to_decimal_cost,
)
from .version import SCHEMA_VERSION

TERMINAL_STATUSES = {"DONE", "ROLLED_BACK", "ROLLBACK_FAILED", "DRY_RUN_DONE"}


build_codex_exec_cmd = CODEX.build_command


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


@dataclass
class _Workflow:
    """Per-run resources shared by the stages and parallel build workers."""

    repo: Path
    store: StateStore
    state: dict[str, Any]
    start_mono: float
    prior_elapsed_ms: int
    proc_registry: _ActiveProcRegistry
    extra_ledger_paths: set[str]
    target_ref: str
    promo_ref: str
    resume_run_id: str | None
    dry_run_only: bool
    keep_worktrees: bool
    stage_env: dict[str, str]
    clarify_cmd: _Command
    design_cmd: _Command
    dev_cmd: _Command
    fallback_dev_cmd: _Command
    rules: list
    lint_cmd: _Command
    test_cmd: _Command
    qa_cmd: _Command
    pr_evidence: Path
    review_cmd: _Command
    fallback_review_cmd: _Command
    deploy_check_cmd: _Command
    codex_dev_prompt: str | None
    codex_review_prompt: str | None
    codex_model: str
    codex_tier: str
    codex_bin: str | None
    stage_is_clean: Callable[[Path], bool]
    control: control_plane.ControlPlane
    backend: sandbox.SandboxBackend = field(init=False)
    protected_files: tuple
    graph_binding: dict | None = None
    graph: dict = field(default_factory=dict)
    approved: dict | None = None
    reservations: dict = field(default_factory=dict)
    metrics: dict | None = None
    lint_errors: int | None = None
    test_output: str | None = ""
    fixable_failure: bool = False
    enforce_claims: bool = False
    require_distinct_reviewer: bool = False
    require_verified_provenance: bool = False
    trusted_codex_bin: Path | None = None
    trusted_codex_sha256: str | None = None
    builder_adapter: str | None = None
    reviewer_adapter: str | None = None
    case_insensitive: bool = False
    usage_lock: threading.Lock = field(default_factory=threading.Lock)
    workflow_deadline_mono: float = field(init=False)

    @property
    def design_stage(self) -> str:
        return "BASELINE" if self.state["mode"] == "optimization_loop" else "DESIGN"

    @property
    def build_base_sha(self) -> str:
        return self.state["completed_stages"][self.design_stage]["commit_sha"] or self.state["pre_merge_sha"]

    def build_command(self, wt: dict[str, str]) -> _Command:
        if self.builder_adapter in ("claude", "gemini"):
            return [*self.dev_cmd[:-1], self.dev_cmd[-1].replace("{{module}}", wt["module"])]
        if self.dev_cmd is not None or not self.codex_dev_prompt:
            return self.dev_cmd
        return build_codex_exec_cmd(
            self.codex_dev_prompt.replace("{{module}}", wt["module"]),
            _wt_path(wt), tier=self.codex_tier, sandbox="workspace-write",
            model=self.codex_model, codex_bin=self.codex_bin,
        )

    def review_command(self, integ_path: Path) -> _Command:
        if self.review_cmd is not None or not self.codex_review_prompt:
            return self.review_cmd
        return build_codex_exec_cmd(
            self.codex_review_prompt, integ_path, tier="xhigh", sandbox="read-only",
            model=self.codex_model, codex_bin=self.codex_bin,
        )

    def current_elapsed_sec(self) -> float:
        return (self.prior_elapsed_ms / 1000.0) + (time.monotonic() - self.start_mono)

    def remaining_wall_sec(self) -> float:
        return self.state["limits"]["max_wall_seconds"] - self.current_elapsed_sec()

    def sync_elapsed(self) -> None:
        self.state["elapsed_ms"] = int(self.current_elapsed_sec() * 1000)

    def trip_breaker(
        self,
        status: str,
        reason: str,
        stage_name: str | None = None,
        *,
        tokens: int = 0,
        cost_usd: float = 0.0,
        duration_ms: int = 0,
    ) -> tuple[int, dict[str, Any]]:
        state, store = self.state, self.store
        self.sync_elapsed()
        if stage_name:
            state["current_stage"] = stage_name
        state["status"] = status
        state["error"] = reason
        aud: dict[str, Any] = {
            "stage": stage_name or state["current_stage"],
            "event": status,
            "tokens": tokens,
            "cost_usd": cost_usd,
            "detail": {"reason": reason, "usage": state["usage"]},
        }
        if duration_ms:
            aud["duration_ms"] = duration_ms
        store.save_run(state, audit=aud)
        return EXIT_CIRCUIT_BREAKER, state

    def _current_cost_dec(self) -> decimal.Decimal:
        state = self.state
        return _to_decimal_cost(state["policy"].get("cost_usd_exact", state["usage"]["cost_usd"]))

    def _max_cost_dec(self) -> decimal.Decimal:
        return _to_decimal_cost(self.state["limits"]["max_cost_usd"])

    def _record_usage(self, toks: int, cost: decimal.Decimal | float, overflow: bool = False) -> None:
        state = self.state
        if overflow or toks > SQLITE_MAX_INT or state.get("policy", {}).get("token_overflow"):
            state.setdefault("policy", {})["token_overflow"] = True
            state["usage"]["tokens"] = SQLITE_MAX_INT
        else:
            nxt = int(state["usage"]["tokens"]) + toks
            if nxt > SQLITE_MAX_INT:
                state.setdefault("policy", {})["token_overflow"] = True
                state["usage"]["tokens"] = SQLITE_MAX_INT
            else:
                state["usage"]["tokens"] = nxt
        try:
            nxt_dec = _add_decimal_cost(self._current_cost_dec(), cost)
            nxt_f = float(nxt_dec)
            with decimal.localcontext() as ctx:
                ctx.prec = _COST_DECIMAL_PREC
                state["policy"]["cost_usd_exact"] = format(nxt_dec.normalize(), "f")
            state["usage"]["cost_usd"] = nxt_f
        except (OverflowError, ValueError, decimal.InvalidOperation):
            state.setdefault("policy", {})["cost_overflow"] = True
            state["usage"]["cost_usd"] = sys.float_info.max
        self.sync_elapsed()

    def _check_breaker_reason(
        self,
        *,
        extra_tokens: int = 0,
        extra_cost: decimal.Decimal | float = 0,
        extra_tok_overflow: bool = False,
    ) -> tuple[str, str] | None:
        state = self.state
        self.sync_elapsed()
        limits = state["limits"]
        elapsed = self.current_elapsed_sec()
        if elapsed > limits["max_wall_seconds"]:
            return "TRIPPED_TIMEOUT", f"cumulative wall {elapsed:.2f}s > max_wall_seconds ({limits['max_wall_seconds']}s)"
        with self.usage_lock:
            cur_tok_ovf = bool(state.get("policy", {}).get("token_overflow")) or extra_tok_overflow or extra_tokens > SQLITE_MAX_INT
            cur_toks = int(state["usage"]["tokens"])
            proj_toks = SQLITE_MAX_INT if cur_tok_ovf else (cur_toks + extra_tokens)
            if proj_toks > SQLITE_MAX_INT:
                cur_tok_ovf = True
                proj_toks = SQLITE_MAX_INT
            cur_cost_ovf = bool(state.get("policy", {}).get("cost_overflow")) or not math.isfinite(float(state["usage"]["cost_usd"]))
            proj_cost_dec: decimal.Decimal | None = None
            if not cur_cost_ovf:
                try:
                    proj_cost_dec = _add_decimal_cost(self._current_cost_dec(), extra_cost)
                except (OverflowError, ValueError, decimal.InvalidOperation):
                    cur_cost_ovf = True
        if cur_tok_ovf or proj_toks > SQLITE_MAX_INT:
            return "TRIPPED_BUDGET", f"tokens {fmt_int(proj_toks)} exceeds SQLite 64-bit integer range ({SQLITE_MAX_INT})"
        if proj_toks > limits["max_tokens"]:
            return "TRIPPED_BUDGET", f"tokens {fmt_int(proj_toks)} > max_tokens ({limits['max_tokens']})"
        if cur_cost_ovf or proj_cost_dec is None:
            return "TRIPPED_BUDGET", "cost overflowed finite floating-point range"
        if proj_cost_dec > self._max_cost_dec():
            return "TRIPPED_BUDGET", f"cost ${proj_cost_dec:.4f} > max_cost_usd (${self._max_cost_dec():.4f})"
        return None

    def check_breakers(
        self,
        stage_name: str | None = None,
        *,
        tokens: int = 0,
        cost_usd: float = 0.0,
        duration_ms: int = 0,
    ) -> tuple[int, dict[str, Any]] | None:
        hit = self._check_breaker_reason()
        if hit:
            return self.trip_breaker(hit[0], hit[1], stage_name, tokens=tokens, cost_usd=cost_usd, duration_ms=duration_ms)
        return None

    def start_iteration(self, stage: str, *, defer_terminal: bool = False, preview: bool = False) -> _Result | None:
        limit = self.state["limits"].get("max_iterations", 0)
        if self.store.admit_iteration(self.state["run_id"], stage, limit, preview=preview):
            return None
        if self.store.transition_limit and self.store.transition_count(self.state["run_id"]) >= self.store.transition_limit:
            return self.trip_breaker("TRIPPED_GRAPH", "finite graph transition limit reached", stage)
        reason = f"{stage} would exceed max_iterations ({limit})"
        if defer_terminal:
            return EXIT_CIRCUIT_BREAKER, {"status": "TRIPPED_MAX_ITERATIONS", "error": reason}
        return self.trip_breaker("TRIPPED_MAX_ITERATIONS", reason, stage)

    def heal_worktree(self, stage: str, path: Path) -> None:
        operations = heal_interrupted_git_state(path)
        if operations:
            self.store.save_run(self.state, audit={
                "stage": stage, "event": "GIT_SELF_HEALED", "detail": {"operations": operations},
            })

    def _candidate_features(self) -> dict:
        base, head = self.build_base_sha, self.state["candidate_sha"]
        diff = _git_full_bytes(self.repo, ["diff", "--no-ext-diff", "--binary", base, head])
        return {
            "diff_sha256": hashlib.sha256(diff).hexdigest(),
            "changed_files": sum(line.startswith(b"diff --git ") for line in diff.splitlines()),
            "modules": len(self.state["modules"]), "claims_enforced": self.enforce_claims,
            "tested": "TEST" in self.state["completed_stages"],
            "qa_passed": "QA" in self.state["completed_stages"],
            "round": self.state["policy"].get("fix_rounds_used", 0),
        }

    def _decide_transition(self, gate: str, features: dict) -> control_plane.ControlDecision:
        if self.control.mode != "off" and self.control.send_code and self.test_output is not None:
            try:
                projection = context_projector.project_code(
                    self.repo, self.build_base_sha, self.state["candidate_sha"], self.test_output)
                features["projection"] = context_projector.wrap_untrusted_data(projection)
            except ValueError:
                self.store.save_run(self.state, audit={"stage": features["stage"], "event": "PROJECTION_REJECTED"})
        decision = self.control.decide(gate, features, remaining=self.remaining_wall_sec())
        self.store.save_run(self.state, audit={
            "stage": features["stage"], "event": "CONTROL_DECISION", "head": self.state["candidate_sha"],
            "detail": {"mode": self.control.fix_loop_mode, "jev_mode": self.control.mode, "gate": gate, "action": decision.action,
                       "layer": decision.layer, "cached": decision.cached, "reason": decision.reason,
                       "payload": self.control.receipt, "scores": decision.scores, "round": features["round"]},
        })
        return decision

    def pre_review(self, cmd: _Command, path: Path) -> _Result | None:
        if self.control.mode == self.control.fix_loop_mode == "off":
            return None
        features = self._candidate_features()
        features.update(stage="REVIEW", command=" ".join(cmd) if isinstance(cmd, list) else cmd or "",
                        dirty_candidate=not self.stage_is_clean(path) or bool(_git_ignored_files(path))
                        or _git_ref_sha(path, "HEAD") != self.state["candidate_sha"])
        decision = self._decide_transition("pre_review", features)
        if not self.control.applies(decision):
            return None
        if decision.layer != "L0":
            return approval.interrupt(self, "advisory")
        if decision.action == "block" and decision.reason != "dangerous_command":
            self.fixable_failure = True
            self.state.update(current_stage="REVIEW", status="FAILED", error="pre-review rejected candidate")
            return EXIT_FAILED, self.state
        return self.trip_breaker("TRIPPED_CONTROL_PLANE", decision.reason, "REVIEW")

    def _prepare_failover(self, stage: str, cwd: Path, stats: dict[str, Any], *, automatic=False) -> bool:
        if stage == "REVIEW":
            wt = self.state["integration_worktree"]
            return (
                not stats.get("explicit_reject")
                and _verify_managed_worktree_identity(self.repo, wt) is None
                and _git_branch(cwd) == "HEAD"
                and _git_ref_sha(cwd, "HEAD") == self.state["candidate_sha"]
                and self.stage_is_clean(cwd) and not _git_ignored_files(cwd)
            )
        wt = next(w for w in self.state["worktrees"] if _wt_path(w) == cwd)
        if (_verify_managed_worktree_identity(self.repo, wt) or _git_branch(cwd) != wt["branch"]
                or _git_ref_sha(cwd, "HEAD") != self.build_base_sha):
            return False
        if self.stage_is_clean(cwd) and not _git_ignored_files(cwd):
            return True
        if automatic:
            return False
        _git(cwd, ["reset", "--hard", self.build_base_sha])
        _git(cwd, ["clean", "-fdx"])
        return self.stage_is_clean(cwd) and not _git_ignored_files(cwd)

    def run_stage(
        self,
        stage_name: str,
        cmd: str | list[str] | None,
        cwd: Path,
        *,
        input_sha: str,
        fallback_cmd: _Command = None,
        env_extra: dict[str, str] | None = None,
        require_clean_commit: bool = False,
        check_review_verdict: bool = False,
        require_cmd: bool = False,
        downstream_stages: list[str] | None = None,
        defer_terminal: bool = False,
        post_validate: Any = None,
        on_commit_mutate: Any = None,
    ) -> tuple[int, dict[str, Any]] | None:
        state, store = self.state, self.store
        store.check_handoff(state["run_id"])
        runtime_check = stage_name in ("CLARIFY", "LINT", "TEST", "QA")
        attempt = _StageAttempt(self, stage_name, cwd, input_sha, _chain_fingerprint(cmd, fallback_cmd),
                                require_clean_commit, check_review_verdict, defer_terminal, post_validate, on_commit_mutate)
        worktree = "base worktree" if stage_name == "CLARIFY" else "candidate worktree"
        if runtime_check or check_review_verdict:
            if _git_ref_sha(cwd, "HEAD") != input_sha or not self.stage_is_clean(cwd) or _git_ignored_files(cwd):
                return attempt.fail(EXIT_FAILED, "FAILED", f"{worktree} altered before {stage_name}",
                                      {"stage": stage_name, "event": "DIRTY_CANDIDATE"})
        fp = attempt.fingerprint
        cached = state["completed_stages"].get(stage_name)
        if cached:
            cur_head = _git_ref_sha(cwd, "HEAD")
            clean_ok = (not require_clean_commit) or self.stage_is_clean(cwd)
            if not clean_ok:
                return attempt.fail(EXIT_FAILED, "FAILED", f"{stage_name} cached worktree is dirty: {cwd}", {"stage": stage_name, "event": "DIRTY_CACHED_WORKTREE", "head": cur_head})
            fp_ok = cached.get("cmd_fingerprint") == fp or (bool(self.resume_run_id) and not _has_cmd(cmd))
            if (cached.get("exit_code") == 0 and fp_ok and cached.get("input_sha") == input_sha
                    and cached.get("commit_sha") == cur_head and not (require_cmd and cached.get("skipped_noop"))
                    and (not runtime_check or cached.get("stdout_sha256"))):
                if post_validate is not None and (invalid := post_validate(cur_head)):
                    event, message, detail = invalid
                    return attempt.fail(EXIT_FAILED, "FAILED", message,
                                          {"stage": stage_name, "event": event, "head": cur_head, "detail": detail})
                store.save_run(state, audit={"stage": stage_name, "event": "SKIP_CACHED", "head": cur_head})
                return None
            store.invalidate_stages(state, [stage_name, *(downstream_stages or [])])

        if require_cmd and not _has_cmd(cmd):
            return attempt.fail(EXIT_FAILED, "FAILED", f"{stage_name} requires a command", {"stage": stage_name, "event": "MISSING_REQUIRED_CMD"})

        hit_before = self._check_breaker_reason()
        if hit_before:
            return attempt.fail(EXIT_CIRCUIT_BREAKER, hit_before[0], hit_before[1], {"stage": stage_name, "event": hit_before[0], "detail": {"reason": hit_before[1], "usage": state["usage"]}})

        state["current_stage"] = stage_name
        self.sync_elapsed()
        store.save_run(state)

        if not _has_cmd(cmd):
            store.commit_stage_completion(
                state,
                stage_name,
                input_sha=input_sha,
                commit_sha=_git_ref_sha(cwd, "HEAD"),
                cmd_fingerprint=fp,
                skipped_noop=True,
            )
            return None

        return attempt.execute(cmd, fallback_cmd, env_extra)

    def _run_guarded_cleanup(self, *, remove_worktrees: bool, delete_refs: bool = True) -> None:
        repo, state, store = self.repo, self.state, self.store
        prev_dl_c = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
        _GIT_DEADLINE_LOCAL.deadline = None
        warnings: list[dict[str, str]] = []
        try:
            if delete_refs:
                _delete_runner_ref(repo, self.promo_ref)
                _delete_runner_ref(repo, f"refs/neon-astra/design/{state['run_id']}")
            if remove_worktrees:
                warnings.extend(_cleanup_all_worktrees(repo, state, store))
        except Exception as clean_exc:
            warnings.append({"path": str(repo), "reason": f"cleanup exception: {clean_exc}"})
        finally:
            _GIT_DEADLINE_LOCAL.deadline = prev_dl_c
        if warnings:
            state["cleanup_warnings"] = warnings
            try:
                store.save_run(
                    state,
                    audit={"stage": state.get("current_stage", "DONE"), "event": "CLEANUP_WARNING", "detail": {"warnings": warnings}},
                )
            except Exception:
                pass


@dataclass
class _StageAttempt:
    """One stage invocation, including its single permitted failover."""

    ctx: _Workflow
    name: str
    cwd: Path
    input_sha: str
    fingerprint: str
    require_clean_commit: bool
    check_review_verdict: bool
    defer_terminal: bool
    post_validate: Any
    on_commit_mutate: Any
    failed_check: dict | None = None
    verification: tuple[_Command, int] | None = None

    def fail(
        self,
        exit_c: int,
        st_val: str,
        err_msg: str,
        audit_d: dict[str, Any] | None = None,
        apply_usage: tuple[int, decimal.Decimal, bool] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        ctx, stage_name, defer_terminal = self.ctx, self.name, self.defer_terminal
        state, store = ctx.state, ctx.store
        if stage_name in ("LINT", "TEST", "REVIEW") and audit_d and audit_d["event"] in ("STEP_FAILED", "REVIEW_REJECTED"):
            ctx.fixable_failure = True

        def _mut() -> None:
            if apply_usage is not None:
                with ctx.usage_lock:
                    ctx._record_usage(*apply_usage)
            if not defer_terminal:
                state["current_stage"] = stage_name
                state["status"] = st_val
                state["error"] = err_msg
        self.write_evidence(passed=False)
        if defer_terminal:
            if audit_d or apply_usage is not None:
                store.save_run(state, audit=audit_d, mutate_state=_mut if apply_usage is not None else None)
            return exit_c, {"status": st_val, "error": err_msg, "stage": stage_name}
        if self.failed_check:
            store.commit_stage_completion(state, stage_name, audit=audit_d, mutate_state=_mut, **self.failed_check)
            store.check_handoff(state["run_id"])
        else:
            store.save_run(state, audit=audit_d, mutate_state=_mut)
        return exit_c, state

    def record_head(self, exit_code_val: int) -> str | None:
        ctx, cwd, stage_name = self.ctx, self.cwd, self.name
        state, store = ctx.state, ctx.store
        prev_to_dl = getattr(_GIT_DEADLINE_LOCAL, "deadline", None)
        prev_to_reg = getattr(_GIT_DEADLINE_LOCAL, "proc_registry", None)
        _GIT_DEADLINE_LOCAL.deadline = time.monotonic() + 10.0
        _GIT_DEADLINE_LOCAL.proc_registry = None
        rec_head: str | None = None
        try:
            try:
                rec_head = _git_ref_sha(cwd, "HEAD")
            except (RuntimeError, _GitTimeoutError):
                rec_head = None
            if self.require_clean_commit and rec_head is not None and rec_head != ctx.build_base_sha and ctx.stage_is_clean(cwd) and _git_is_ancestor(cwd, ctx.build_base_sha, rec_head):
                store.save_run(state, audit={"stage": stage_name, "event": "BUILD_COMMIT_RECORDED", "exit_code": exit_code_val, "head": rec_head})
        except (RuntimeError, _GitTimeoutError):
            pass
        finally:
            _GIT_DEADLINE_LOCAL.deadline = prev_to_dl
            _GIT_DEADLINE_LOCAL.proc_registry = prev_to_reg
        return rec_head

    def _runner(self, invocation):
        backend = self.ctx.backend
        if self.name in {"TEST", "QA", "LINT"} and not isinstance(backend, sandbox.LocalWorktreeBackend):
            return ProcessRunner(backend), "verification_cmd"
        if invocation:
            return ProcessRunner(backend if isinstance(backend, sandbox.OsUserBackend) else None), "agent_inference"
        if isinstance(backend, sandbox.OsUserBackend):
            raise RuntimeError("dedicated account requires direct Codex inference")
        return ProcessRunner(), "local_cmd"

    def _reserve_retry(self, delta):
        ctx = self.ctx
        tokens, cost, overflow = delta
        with ctx.usage_lock:
            reserved = list(ctx.reservations.values())
            if (overflow or ctx._current_cost_dec() + sum(c for _, c in reserved) + cost * 2 >= ctx._max_cost_dec()
                    or ctx.state["usage"]["tokens"] + sum(t for t, _ in reserved) + tokens * 2
                    >= ctx.state["limits"]["max_tokens"]):
                return False
            ctx.reservations[self.name] = (tokens, cost)
            return True

    def _unchanged(self, stats):
        return (self.name.startswith("BUILD:") or self.name == "REVIEW") and self.ctx._prepare_failover(
            self.name, self.cwd, stats, automatic=True)

    def _retry(self, attempt, out, err, stats, delta, rc, duration, deadline, before):
        ctx = self.ctx
        delay = transport_guard.retry_delay(attempt, out, err, stats,
                                            unchanged=before, remaining=deadline - time.monotonic())
        if delay is None or not self._unchanged(stats) or not self._reserve_retry(delta):
            return False

        def charge():
            with ctx.usage_lock:
                ctx._record_usage(*delta)

        ctx.store.save_run(ctx.state, audit={
            "stage": self.name, "event": "TRANSPORT_RETRY", "exit_code": rc,
            "duration_ms": duration, "tokens": delta[0], "cost_usd": float(delta[1]),
            "detail": {"attempt": attempt, "delay": delay, "stdout_sha256": stats["stdout_sha256"],
                       "stderr_sha256": stats["stderr_sha256"]},
        }, mutate_state=charge)
        time.sleep(min(delay, max(0, deadline - time.monotonic())))
        ctx.store.check_handoff(ctx.state["run_id"])
        if not self._unchanged(stats) or ctx._check_breaker_reason():
            raise RuntimeError("worktree changed during transport retry")
        return True

    def evidence_path(self, stage: str) -> Path:
        return self.ctx.repo / ".neon-astra" / f"verification-{self.ctx.state['run_id']}-{stage}.json"

    def write_evidence(self, *, passed: bool) -> None:
        if self.verification is None:
            return
        cmd, rc = self.verification
        state = self.ctx.state
        path = self.evidence_path(self.name)
        command = cmd if isinstance(cmd, str) else json.dumps(cmd, ensure_ascii=False)
        receipt = {
            "stage": self.name, "run_id": state["run_id"], "base_sha": state["pre_merge_sha"],
            "candidate_sha": self.input_sha, "timestamp": now_iso(), "passed": passed,
            "exit_code": rc, "test_cmd_fingerprint": hashlib.sha256(command.encode()).hexdigest(),
        }
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
            json.dump(receipt, tmp)
            if isinstance(self.ctx.backend, sandbox.OsUserBackend):
                os.fchown(tmp.fileno(), -1, self.ctx.backend.account.pw_gid)
                os.fchmod(tmp.fileno(), 0o640)
        os.replace(tmp.name, path)

    def stage_environment(self, env_extra: dict | None) -> dict:
        ctx, stage_name, state = self.ctx, self.name, self.ctx.state
        env = ctx.stage_env | (env_extra or {})
        if stage_name == "REVIEW":
            gates = state["policy"]["required_gates"]
            stage = next((name for name in ("TEST", "QA", "LINT") if gates[name.lower()]), None)
            env["NA_VERIFICATION_EVIDENCE_PATH"] = str(self.evidence_path(stage)) if stage else ""
        if "clarify_contract" in state["policy"]:
            env["NA_CLARIFY_CONTRACT"] = state["policy"]["clarify_contract"]
            env["NA_CLARIFY_SHA256"] = state["policy"]["clarify_sha256"]
        return env

    def _read_provider(self, provider, out, stats, rc):
        evidence = provider.stream_evidence(out)
        if stats.get("stdout_truncated") or not evidence.valid:
            if not rc or stats.get("stdout_truncated"):
                stats["drain_error"] = f"invalid {provider.name} protocol"
            return
        stats["evidence"] = evidence
        if self.check_review_verdict:
            ok, reason = _evaluate_review_verdict(evidence.assistant_text, "")
            stats.update(saw_agent_message=True, last_agent_message_approve=reason if ok else None)
            if not ok:
                stats["explicit_reject"] = stats["reject"] = reason

    def execute(self, cmd: _Command, fallback_cmd: _Command, env_extra: dict | None) -> _Result | None:
        ctx, stage_name, cwd = self.ctx, self.name, self.cwd
        state, store = ctx.state, ctx.store
        env = self.stage_environment(env_extra)
        selected = (ctx.builder_adapter if stage_name.startswith("BUILD:") else
                    ctx.reviewer_adapter if stage_name == "REVIEW" else None)
        provider = REGISTRY[selected] if selected in ("claude", "gemini") else None
        if provider or ((stage_name.startswith("BUILD:") and ctx.codex_dev_prompt and ctx.dev_cmd is None)
                or (stage_name == "REVIEW" and ctx.codex_review_prompt and ctx.review_cmd is None)):
            payload = context_projector.project_stage_payload(stage_name, state, ctx.rules)
            cmd = [*cmd[:-1], cmd[-1] + "\n" + context_projector.wrap_untrusted_data(payload)]
        attempt = 0
        deadline = min(ctx.workflow_deadline_mono, time.monotonic() + state["limits"]["step_timeout_seconds"])
        while True:
            attempt += 1
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                msg = f"{stage_name} insufficient remaining wall time ({rem:.3f}s)"
                return self.fail(EXIT_CIRCUIT_BREAKER, "TRIPPED_TIMEOUT", msg, {"stage": stage_name, "event": "TRIPPED_TIMEOUT", "detail": {"reason": msg}})
            timeout = min(state["limits"]["step_timeout_seconds"], rem)

            s_stats: dict[str, Any] = {}
            blocked = ctx.start_iteration(stage_name, defer_terminal=self.defer_terminal)
            if blocked:
                return blocked
            invocation = guards.resolve_codex_invocation(
                cmd, cwd=cwd, repo=ctx.repo, trusted_codex_bin=ctx.trusted_codex_bin,
                trusted_codex_sha256=ctx.trusted_codex_sha256,
            )
            if provider:
                s_stats["provider"] = provider
            runner, kind = self._runner(invocation)
            eligible = invocation and invocation.trusted and kind == "agent_inference" and self._unchanged({})
            timeout = max(0, deadline - time.monotonic())
            try:
                rc, out, err, timed_out, dur_ms = runner.run(
                    invocation.argv if invocation else cmd, cwd, timeout, env_extra=env,
                    stream_stats=s_stats, use_subreaper=True, proc_registry=ctx.proc_registry,
                    kind=kind, protected=ctx.protected_files,
                    binary_sha256=invocation.binary_sha256 if invocation and kind == "agent_inference" else None,
                )
            except _RunnerSignalInterrupt as sig_exc:
                toks_i = int(s_stats.get("tokens", 0))
                cost_i = s_stats.get("cost_usd", decimal.Decimal(0))
                tok_ovf_i = bool(s_stats.get("token_overflow"))
                rec_head = self.record_head(-1)
                def _mut_sig(message=str(sig_exc)) -> None:
                    with ctx.usage_lock:
                        ctx._record_usage(toks_i, cost_i, tok_ovf_i)
                    state["status"] = "INTERRUPTED"
                    state["error"] = message
                store.save_run(state, audit={"stage": stage_name, "event": "INTERRUPTED", "tokens": toks_i, "cost_usd": float(cost_i), "head": rec_head, "detail": {"error": str(sig_exc)}}, mutate_state=_mut_sig)
                raise
            store.verify_tamper_seal(state["run_id"], where=f"post_stage:{stage_name}")
            toks = int(s_stats.get("tokens", 0))
            cost_dec = s_stats.get("cost_usd", decimal.Decimal(0))
            tok_ovf = bool(s_stats.get("token_overflow"))
            cost = float(cost_dec)
            usage_delta = (toks, cost_dec, tok_ovf)
            with ctx.usage_lock:
                ctx.reservations.pop(stage_name, None)
            if provider and not timed_out:
                self._read_provider(provider, out, s_stats, rc)
            if rc > 0 and not timed_out and eligible and self._retry(
                    attempt, out, err, s_stats, usage_delta, rc, dur_ms, deadline, eligible):
                continue
            if (fallback_cmd is None or (rc == 0 and not timed_out) or s_stats.get("drain_error")
                    or ctx._check_breaker_reason(extra_tokens=toks, extra_cost=cost_dec, extra_tok_overflow=tok_ovf)):
                break
            store.check_handoff(state["run_id"])
            if not ctx._prepare_failover(stage_name, cwd, s_stats):
                break

            def charge_primary() -> None:
                with ctx.usage_lock:
                    ctx._record_usage(*usage_delta)

            store.save_run(state, audit={
                "stage": stage_name, "event": "STAGE_FAILOVER", "exit_code": rc,
                "timed_out": timed_out, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost,
            }, mutate_state=charge_primary)
            cmd, fallback_cmd, provider = fallback_cmd, None, None
            deadline = min(ctx.workflow_deadline_mono, time.monotonic() + state["limits"]["step_timeout_seconds"])
            attempt = 0

        reconciler.observe(ctx, stage_name, rc, out, err, s_stats)
        if rc and stage_name in {"TEST", "LINT"} and ctx.control.send_code:
            out = control_plane.evidence({"stage": stage_name, "failure": err or out})
            err = ""
        if invocation and self.check_review_verdict:
            s_stats.update(approve=None, last_agent_message_approve=s_stats.get("stdout_agent_approve"))
        if invocation and not timed_out and (s_stats.get("stdout_truncated") or not guards.valid_protocol(out)):
            receipt = transport_guard.heal_protocol_output(stage_name, out, rc, raw_sha256=s_stats.get("stdout_sha256"))
            store.save_run(state, audit={"stage": stage_name, "event": "PROTOCOL_FAILURE",
                                        "detail": asdict(receipt) | {"stderr_sha256": s_stats.get("stderr_sha256")}})
            if not rc:
                s_stats["drain_error"] = "invalid Codex JSONL protocol"
        if stage_name in ("LINT", "TEST", "QA"):
            self.verification = (cmd, rc)
        return self.finish(rc, out, err, timed_out, timeout, dur_ms, s_stats, usage_delta, invocation)

    def finish(self, rc: int, out: str, err: str, timed_out: bool, timeout: float, dur_ms: int,
               s_stats: dict, usage_delta: tuple, invocation: guards.CodexInvocation | None) -> _Result | None:
        ctx, stage_name, cwd = self.ctx, self.name, self.cwd
        state, store = ctx.state, ctx.store
        input_sha, fp = self.input_sha, self.fingerprint
        runtime_check = stage_name in ("CLARIFY", "LINT", "TEST", "QA")
        worktree = "base worktree" if stage_name == "CLARIFY" else "candidate worktree"
        require_clean_commit, check_review_verdict = self.require_clean_commit, self.check_review_verdict
        toks, cost_dec, tok_ovf = usage_delta
        cost = float(cost_dec)
        if runtime_check and rc != 0:
            self.failed_check = dict(exit_code=rc, duration_ms=dur_ms, input_sha=input_sha, commit_sha=input_sha,
                                     stdout_sha256=s_stats["stdout_sha256"], cmd_fingerprint=fp)
        try:
            if timed_out:
                head = self.record_head(-1)
                msg = f"{stage_name} exceeded timeout ({timeout:.2f}s)"
                return self.fail(EXIT_CIRCUIT_BREAKER, "TRIPPED_TIMEOUT", msg, {"stage": stage_name, "event": "TRIPPED_TIMEOUT", "timed_out": True, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": msg}}, apply_usage=usage_delta)

            try:
                head: str | None = _git_ref_sha(cwd, "HEAD")
            except RuntimeError:
                head = None

            hit_after = ctx._check_breaker_reason(extra_tokens=toks, extra_cost=cost_dec, extra_tok_overflow=tok_ovf)

            if s_stats.get("drain_error"):
                if require_clean_commit and head is not None and head != ctx.build_base_sha and ctx.stage_is_clean(cwd) and _git_is_ancestor(cwd, ctx.build_base_sha, head):
                    store.save_run(state, audit={"stage": stage_name, "event": "BUILD_COMMIT_RECORDED", "exit_code": rc, "head": head})
                if hit_after:
                    store.save_run(state, audit={"stage": stage_name, "event": "STREAM_PARSE_ERROR", "duration_ms": dur_ms, "head": head, "detail": {"error": s_stats["drain_error"]}})
                    return self.fail(EXIT_CIRCUIT_BREAKER, hit_after[0], hit_after[1], {"stage": stage_name, "event": hit_after[0], "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": hit_after[1], "usage": state["usage"]}}, apply_usage=usage_delta)
                return self.fail(EXIT_FAILED, "FAILED", f"{stage_name} stream parser failed: {s_stats['drain_error']}", {"stage": stage_name, "event": "STREAM_PARSE_ERROR", "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"error": s_stats["drain_error"]}}, apply_usage=usage_delta)

            if rc != 0:
                if hit_after:
                    if head is not None:
                        store.save_run(state, audit={"stage": stage_name, "event": "STEP_FAILED", "exit_code": rc, "duration_ms": dur_ms, "head": head})
                    return self.fail(EXIT_CIRCUIT_BREAKER, hit_after[0], hit_after[1], {"stage": stage_name, "event": hit_after[0], "exit_code": rc, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": hit_after[1], "usage": state["usage"]}}, apply_usage=usage_delta)
                return self.fail(
                    EXIT_FAILED,
                    "FAILED",
                    f"{stage_name} exited {rc}: {(err or out).strip()[:400]}",
                    {"stage": stage_name, "event": "STEP_FAILED", "exit_code": rc, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head},
                    apply_usage=usage_delta,
                )

            if head is None:
                if hit_after:
                    store.save_run(state, audit={"stage": stage_name, "event": "INVALID_HEAD", "duration_ms": dur_ms})
                    return self.fail(EXIT_CIRCUIT_BREAKER, hit_after[0], hit_after[1], {"stage": stage_name, "event": hit_after[0], "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "detail": {"reason": hit_after[1], "usage": state["usage"]}}, apply_usage=usage_delta)
                return self.fail(EXIT_FAILED, "FAILED", f"{stage_name} left unborn or invalid HEAD in {cwd}", {"stage": stage_name, "event": "INVALID_HEAD", "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost}, apply_usage=usage_delta)

            if require_clean_commit:
                if not ctx.stage_is_clean(cwd):
                    if hit_after:
                        return self.fail(EXIT_CIRCUIT_BREAKER, hit_after[0], hit_after[1], {"stage": stage_name, "event": hit_after[0], "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": hit_after[1], "usage": state["usage"]}}, apply_usage=usage_delta)
                    return self.fail(EXIT_FAILED, "FAILED", f"{stage_name} left uncommitted changes in {cwd}; commit changes before exiting", {"stage": stage_name, "event": "DIRTY_WORKTREE", "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head}, apply_usage=usage_delta)
                if head == ctx.build_base_sha or not _git_is_ancestor(cwd, ctx.build_base_sha, head):
                    if hit_after:
                        return self.fail(EXIT_CIRCUIT_BREAKER, hit_after[0], hit_after[1], {"stage": stage_name, "event": hit_after[0], "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": hit_after[1], "usage": state["usage"]}}, apply_usage=usage_delta)
                    return self.fail(EXIT_FAILED, "FAILED", f"{stage_name} produced no valid commit descending from base {ctx.build_base_sha}", {"stage": stage_name, "event": "INVALID_BUILD_COMMIT", "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head}, apply_usage=usage_delta)

            if runtime_check or check_review_verdict:
                if not ctx.stage_is_clean(cwd) or _git_ignored_files(cwd) or head != input_sha:
                    event = f"{stage_name}_MUTATED_CANDIDATE"
                    if hit_after:
                        store.save_run(state, audit={"stage": stage_name, "event": event, "duration_ms": dur_ms, "head": head})
                        return self.fail(EXIT_CIRCUIT_BREAKER, hit_after[0], hit_after[1], {"stage": stage_name, "event": hit_after[0], "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": hit_after[1], "usage": state["usage"]}}, apply_usage=usage_delta)
                    return self.fail(EXIT_FAILED, "FAILED", f"{stage_name} mutated {worktree}", {"stage": stage_name, "event": event, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head}, apply_usage=usage_delta)
            actor_prov = guards.extract_actor_provenance(out, invocation=invocation, evidence=s_stats.get("evidence"))
            rejected = self.check_actor(actor_prov, s_stats, head, dur_ms, usage_delta, hit_after)
            if rejected:
                return rejected
            return self.commit(head, actor_prov, s_stats, dur_ms, usage_delta, hit_after)
        except _RunnerSignalInterrupt as sig_post_exc:
            rec_head = self.record_head(-1)
            def _mut_sig_post(message=str(sig_post_exc)) -> None:
                with ctx.usage_lock:
                    ctx._record_usage(*usage_delta)
                state["status"] = "INTERRUPTED"
                state["error"] = message
            store.save_run(
                state,
                audit={"stage": stage_name, "event": "INTERRUPTED", "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": rec_head, "detail": {"error": str(sig_post_exc)}},
                mutate_state=_mut_sig_post,
            )
            raise
        except _GitTimeoutError as gt_stage_exc:
            rec_head = self.record_head(-1)
            gt_msg = str(gt_stage_exc)
            return self.fail(
                EXIT_CIRCUIT_BREAKER,
                "TRIPPED_TIMEOUT",
                gt_msg,
                {"stage": stage_name, "event": "TRIPPED_TIMEOUT", "timed_out": True, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": rec_head, "detail": {"reason": gt_msg}},
                apply_usage=usage_delta,
            )
        except LedgerTamperError:
            raise
        except RuntimeError as rt_stage_exc:
            rec_head = self.record_head(-1)
            rt_msg = str(rt_stage_exc)
            return self.fail(
                EXIT_FAILED,
                "FAILED",
                rt_msg,
                {"stage": stage_name, "event": "POST_STAGE_GIT_ERROR", "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": rec_head, "detail": {"error": rt_msg}},
                apply_usage=usage_delta,
            )

    def check_actor(self, actor_prov: dict, s_stats: dict, head: str, dur_ms: int,
                    usage_delta: tuple, hit_after: tuple | None) -> _Result | None:
        ctx, stage_name = self.ctx, self.name
        state = ctx.state
        toks, cost = usage_delta[0], float(usage_delta[1])
        if (ctx.require_verified_provenance and stage_name.startswith("BUILD:")
                and not guards.verified_actor(actor_prov)):
            reason = f"unverified builder provenance for {stage_name} under --require-verified-provenance"
            return self.fail(
                EXIT_FAILED, "FAILED", reason,
                {"stage": stage_name, "event": "UNVERIFIED_BUILD", "head": head,
                 "tokens": toks, "cost_usd": cost, "detail": actor_prov}, apply_usage=usage_delta,
            )
        if self.check_review_verdict:
            eff_stage_approve = s_stats.get("last_agent_message_approve") if s_stats.get("saw_agent_message") else s_stats.get("approve")
            if s_stats.get("malformed_verdict"):
                ok_verdict, reason = False, str(s_stats["malformed_verdict"])
            elif s_stats.get("reject"):
                ok_verdict, reason = False, str(s_stats["reject"])
            elif eff_stage_approve:
                ok_verdict, reason = True, str(eff_stage_approve)
            else:
                ok_verdict, reason = False, "missing affirmative review verdict (PASS/APPROVED/LGTM/CONVERGED)"
            if not ok_verdict:
                if hit_after:
                    return self.fail(EXIT_CIRCUIT_BREAKER, hit_after[0], hit_after[1], {"stage": stage_name, "event": hit_after[0], "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": hit_after[1], "usage": state["usage"]}}, apply_usage=usage_delta)
                return self.fail(EXIT_FAILED, "FAILED", f"{stage_name} rejected candidate ({reason})", {"stage": stage_name, "event": "REVIEW_REJECTED", "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": reason}}, apply_usage=usage_delta)
            dev_provs = guards.builder_provenances(state["modules"], state["policy"].get("stage_provenance", {}))
            ok_indep, indep_reason = guards.check_reviewer_independence(
                dev_provs,
                actor_prov,
                require_distinct=ctx.require_distinct_reviewer,
                require_verified=ctx.require_verified_provenance,
            )
            if not ok_indep:
                return self.fail(
                    EXIT_FAILED,
                    "FAILED",
                    f"{stage_name} failed independence check ({indep_reason})",
                    {
                        "stage": stage_name,
                        "event": "SELF_REVIEW_BLOCKED",
                        "duration_ms": dur_ms,
                        "tokens": toks,
                        "cost_usd": cost,
                        "head": head,
                        "detail": {"reason": indep_reason, "reviewer_provenance": actor_prov},
                    },
                    apply_usage=usage_delta,
                )

    def commit(self, head: str, actor_prov: dict, s_stats: dict, dur_ms: int,
               usage_delta: tuple, hit_after: tuple | None) -> _Result | None:
        ctx, stage_name = self.ctx, self.name
        state, store = ctx.state, ctx.store
        toks, cost = usage_delta[0], float(usage_delta[1])
        if hit_after:
            if self.require_clean_commit:
                store.save_run(state, audit={"stage": stage_name, "event": "BUILD_COMMIT_RECORDED", "exit_code": 0, "head": head})
            return self.fail(EXIT_CIRCUIT_BREAKER, hit_after[0], hit_after[1], {"stage": stage_name, "event": hit_after[0], "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": {"reason": hit_after[1], "usage": state["usage"]}}, apply_usage=usage_delta)

        if self.post_validate is not None:
            try:
                pv_err = self.post_validate(head)
            except RuntimeError as pv_exc:
                pv_err = ("POST_VALIDATE_ERROR", str(pv_exc), {"error": str(pv_exc)})
            if pv_err is not None:
                pv_event, pv_msg, pv_detail = pv_err
                return self.fail(
                    EXIT_FAILED,
                    "FAILED",
                    pv_msg,
                    {"stage": stage_name, "event": pv_event, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head, "detail": pv_detail},
                    apply_usage=usage_delta,
                )

        def _apply_stage_usage() -> None:
            with ctx.usage_lock:
                ctx._record_usage(*usage_delta)
                if stage_name.startswith("BUILD:") or stage_name == "REVIEW" or actor_prov["trust"] != "none":
                    state.setdefault("policy", {}).setdefault("stage_provenance", {})[stage_name] = actor_prov
            if self.on_commit_mutate is not None:
                self.on_commit_mutate(head)
        self.write_evidence(passed=True)
        store.commit_stage_completion(
            state,
            stage_name,
            exit_code=0,
            duration_ms=dur_ms,
            input_sha=self.input_sha,
            commit_sha=head,
            stdout_sha256=s_stats["stdout_sha256"],
            cmd_fingerprint=self.fingerprint,
            audit={"stage": stage_name, "event": "STEP_END", "exit_code": 0, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head},
            mutate_state=_apply_stage_usage,
        )
        return None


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
    limits = dict(max_wall_seconds=cfg.budget.max_wall_seconds, step_timeout_seconds=cfg.budget.step_timeout_seconds,
                  max_cost_usd=cfg.budget.max_cost_usd, max_tokens=cfg.budget.max_tokens, max_iterations=cfg.budget.max_iterations)
    inputs = _RunInputs(cfg.mode, cfg.modules, cfg.base_branch, cfg.allow_noop_stages, cfg.design_cmd, cfg.dev_cmd, cfg.review_cmd,
                        cfg.deploy_check_cmd, cfg.codex_dev_prompt, cfg.codex_review_prompt,
                        {k: v for k, v in limits.items() if v is not None})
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


def _adapter_digest(cfg):
    return graph_engine.digest([cfg.builder_adapter, cfg.reviewer_adapter, cfg.dev_cmd, cfg.review_cmd,
                                cfg.codex_dev_prompt, cfg.codex_review_prompt, cfg.codex_bin, cfg.codex_model,
                                cfg.codex_tier, cfg.fallback_dev_cmd, cfg.fallback_review_cmd,
                                str(cfg.trusted_codex_bin), cfg.trusted_codex_sha256])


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


def _resolve_sandbox(cfg, policy):
    pinned = policy.get("sandbox") if cfg.resume_run_id else None
    required = cfg.require_sandbox or policy.get("require_sandbox", False)
    requested = cfg.sandbox_backend or ("auto" if required else "local")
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
