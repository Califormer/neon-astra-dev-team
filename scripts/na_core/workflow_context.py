"""Shared workflow state, budgets and stage dispatch."""

from __future__ import annotations

import decimal
import hashlib
import math
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    approval,
    context_projector,
    control_plane,
    sandbox,
)
from .adapters import CODEX
from .adapters.base import _COST_DECIMAL_PREC, _add_decimal_cost, _to_decimal_cost
from .git_cas import (
    _GIT_DEADLINE_LOCAL,
    _cleanup_all_worktrees,
    _delete_runner_ref,
    _git,
    _git_branch,
    _git_full_bytes,
    _git_ignored_files,
    _git_ref_sha,
    _verify_managed_worktree_identity,
    _wt_path,
    heal_interrupted_git_state,
)
from .ledger import (
    StateStore,
)
from .process_runner import (
    _ActiveProcRegistry,
)
from .stage_attempt import _StageAttempt
from .stages.common import (
    EXIT_CIRCUIT_BREAKER,
    EXIT_FAILED,
    _chain_fingerprint,
    _Command,
    _has_cmd,
    _Result,
)
from .util import (
    SQLITE_MAX_INT,
    fmt_int,
)

build_codex_exec_cmd = CODEX.build_command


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
