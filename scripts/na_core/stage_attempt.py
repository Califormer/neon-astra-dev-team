"""Stage execution, verification and provenance."""

from __future__ import annotations

import decimal
import hashlib
import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    context_projector,
    control_plane,
    guards,
    reconciler,
    review_isolation,
    sandbox,
    transport_guard,
)
from .adapters import REGISTRY
from .git_cas import (
    _GIT_DEADLINE_LOCAL,
    _git_full_bytes,
    _git_ignored_files,
    _git_is_ancestor,
    _git_ref_sha,
    _GitTimeoutError,
)
from .ledger import (
    LedgerTamperError,
)
from .process_runner import (
    ProcessRunner,
    _RunnerSignalInterrupt,
)
from .stages.common import (
    EXIT_CIRCUIT_BREAKER,
    EXIT_FAILED,
    _Command,
    _Result,
)
from .util import (
    now_iso,
)
from .verdict_parser import _evaluate_review_verdict, evaluate_stream
from .verdict_schema import apply_severity_policy, extract_structured_payload

if TYPE_CHECKING:
    from .workflow_context import _Workflow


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
    review_detail: dict | None = None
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
        if self.review_detail and audit_d:
            audit_d.setdefault("detail", {}).update(self.review_detail)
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

    def _runner(self, invocation, cmd, provider):
        review = self.name == "REVIEW"
        isolated = review and not invocation and not provider and type(self.ctx.backend) in (
            sandbox.BubblewrapBackend, sandbox.DockerBackend)
        if review:
            if isolated:
                level = "docker" if isinstance(self.ctx.backend, sandbox.DockerBackend) else "bwrap"
            else:
                level = "landlock_partial" if review_isolation.landlock_available() else "none"
            self.review_detail = dict(runner_isolation=level, legacy_verdict_enabled=not self.structured,
                                      legacy_verdict_fallback_used=False,
                                      codex_sandbox_bypass=review_isolation.detect_codex_sandbox_bypass(cmd))
            if self.ctx.state["policy"].get("require_review_isolation") and not isolated:
                return None, None
        backend, kind = self.ctx.backend.route(
            verification=isolated or self.name in {"TEST", "QA", "LINT"}, inference=bool(invocation),
        )
        return ProcessRunner(backend), kind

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
            self.ctx.backend.share_receipt(tmp.fileno())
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

    @property
    def structured(self) -> bool:
        return self.ctx.state["policy"].get("require_structured_verdict", False)

    def _read_provider(self, provider, out, stats, rc):
        evidence = provider.stream_evidence(out)
        if stats.get("stdout_truncated") or not evidence.valid:
            if not rc or stats.get("stdout_truncated"):
                stats["drain_error"] = f"invalid {provider.name} protocol"
            return
        stats["evidence"] = evidence
        if self.check_review_verdict:
            ok, reason = _evaluate_review_verdict(evidence.assistant_text, "", self.structured, telemetry=stats)
            if stats.get("reject") or stats.get("malformed_verdict"):
                ok, reason = False, stats.get("reject") or stats["malformed_verdict"]
            stats["review_result"] = (ok, reason)
            if not ok:
                stats["explicit_reject"] = stats["reject"] = reason

    def _safe_review_diff(self, max_bytes: int = 24576) -> str:
        base = self.ctx.state.get("pre_merge_sha")
        if not base or not self.input_sha or base == self.input_sha:
            return ""
        try:
            raw = _git_full_bytes(self.cwd, ["diff", "--no-ext-diff", "--no-renames", "--no-textconv", base, self.input_sha])
        except (RuntimeError, _GitTimeoutError, OSError):
            return ""
        text = raw[:max_bytes].decode("utf-8", errors="replace")
        return text + ("\n[diff truncated]" if len(raw) > max_bytes else "")

    def _prepare_command(self, cmd):
        ctx, stage_name = self.ctx, self.name
        selected = (ctx.builder_adapter if stage_name.startswith("BUILD:") else
                    ctx.reviewer_adapter if stage_name == "REVIEW" else None)
        provider = REGISTRY[selected] if selected in ("claude", "gemini") else None
        if provider or ((stage_name.startswith("BUILD:") and ctx.codex_dev_prompt and ctx.dev_cmd is None)
                or (stage_name == "REVIEW" and ctx.codex_review_prompt and ctx.review_cmd is None)):
            payload = context_projector.project_stage_payload(stage_name, ctx.state, ctx.rules)
            suffix = "\n" + context_projector.wrap_untrusted_data(payload)
            if stage_name == "REVIEW" and ctx.codex_review_prompt and ctx.review_cmd is None and "diff --git" not in cmd[-1]:
                diff_text = self._safe_review_diff()
                if diff_text:
                    suffix += "\n" + context_projector.wrap_untrusted_data(diff_text)
            cmd = [*cmd[:-1], cmd[-1] + suffix]
        return cmd, provider

    def execute(self, cmd: _Command, fallback_cmd: _Command, env_extra: dict | None) -> _Result | None:
        ctx, stage_name, cwd = self.ctx, self.name, self.cwd
        state, store = ctx.state, ctx.store
        env = self.stage_environment(env_extra)
        cmd, provider = self._prepare_command(cmd)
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
            runner, kind = self._runner(invocation, cmd, provider)
            if runner is None:
                return self.fail(EXIT_FAILED, "FAILED", "--require-review-isolation needs Bubblewrap or Docker for REVIEW",
                                 {"stage": stage_name, "event": "REVIEW_ISOLATION_REQUIRED"})
            before_meta = review_isolation.capture_worktree_metadata(cwd) if self.review_detail else None
            eligible = invocation and invocation.trusted and kind == "agent_inference" and self._unchanged({})
            timeout = max(0, deadline - time.monotonic())
            try:
                rc, out, err, timed_out, dur_ms = runner.run(
                    invocation.argv if invocation else cmd, cwd, timeout, env_extra=env,
                    stream_stats=s_stats, use_subreaper=True, proc_registry=ctx.proc_registry,
                    landlock=(self.review_detail or {}).get("runner_isolation") == "landlock_partial",
                    kind=kind, protected=ctx.protected_files,
                    binary_sha256=invocation.binary_sha256 if invocation and kind == "agent_inference" else None,
                )
            except _RunnerSignalInterrupt as sig_exc:
                self.record_interruption(str(sig_exc), 0, self._usage(s_stats))
                raise
            store.verify_tamper_seal(state["run_id"], where=f"post_stage:{stage_name}")
            usage_delta = self._usage(s_stats)
            toks, cost_dec, tok_ovf = usage_delta
            cost = float(cost_dec)
            with ctx.usage_lock:
                ctx.reservations.pop(stage_name, None)
            if before_meta is not None and not review_isolation.verify_worktree_metadata(cwd, before_meta):
                return self.fail(EXIT_FAILED, "FAILED", "REVIEW mutated candidate worktree metadata",
                                 {"stage": stage_name, "event": "REVIEW_MUTATED_CANDIDATE", "duration_ms": dur_ms,
                                  "tokens": toks, "cost_usd": cost}, apply_usage=usage_delta)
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
                "stage": stage_name, "event": "STAGE_FAILOVER", "exit_code": rc, "detail": self.review_detail,
                "timed_out": timed_out, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost,
            }, mutate_state=charge_primary)
            cmd, fallback_cmd, provider = fallback_cmd, None, None
            deadline = min(ctx.workflow_deadline_mono, time.monotonic() + state["limits"]["step_timeout_seconds"])
            attempt = 0

        reconciler.observe(ctx, stage_name, rc, out, err, s_stats)
        if rc and stage_name in {"TEST", "LINT"} and ctx.control.send_code:
            out = control_plane.evidence({"stage": stage_name, "failure": err or out})
            err = ""
        self._evaluate_result(invocation, provider, timed_out, out, rc, s_stats)
        if self.review_detail:
            self.review_detail["legacy_verdict_fallback_used"] = bool(s_stats.get("legacy_fallback_used"))
        if stage_name in ("LINT", "TEST", "QA"):
            self.verification = (cmd, rc)
        return self.finish(rc, out, err, timed_out, timeout, dur_ms, s_stats, usage_delta, invocation)

    @staticmethod
    def _usage(stats):
        return int(stats.get("tokens", 0)), stats.get("cost_usd", decimal.Decimal(0)), bool(stats.get("token_overflow"))

    def _apply_review_severity_policy(self, out: str, s_stats: dict) -> None:
        ok, _ = s_stats.get("review_result", (True, ""))
        if ok or s_stats.get("drain_error") or s_stats.get("malformed_verdict"):
            return
        threshold = self.ctx.state["policy"].get("review_block_severity", "any")
        if threshold not in ("medium", "high"):
            return
        evidence = s_stats.get("evidence")
        payload = s_stats.get("last_agent_payload") or (
            extract_structured_payload(evidence.assistant_text) if evidence else extract_structured_payload(out)
        )
        overridden, meta = apply_severity_policy(payload, threshold)
        if not overridden or meta is None:
            return
        s_stats["review_result"] = (True, f"PASS (policy override: {threshold})")
        s_stats["review_policy_override"] = meta
        if self.review_detail is None:
            self.review_detail = {}
        self.review_detail.update(meta)

    def write_review_verdict(self, out: str, s_stats: dict) -> None:
        if not self.check_review_verdict:
            return
        evidence = s_stats.get("evidence")
        payload = s_stats.get("last_agent_payload") or (
            extract_structured_payload(evidence.assistant_text) if evidence else extract_structured_payload(out)
        )
        if not isinstance(payload, dict):
            return
        path = self.ctx.repo / ".neon-astra" / f"review-verdict-{self.ctx.state['run_id']}.json"
        record = {
            "run_id": self.ctx.state["run_id"], "stage": self.name, "candidate_sha": self.input_sha,
            "timestamp": now_iso(), "stdout_sha256": s_stats.get("stdout_sha256"), "verdict_payload": payload,
        }
        if s_stats.get("review_policy_override"):
            record["policy_override"] = s_stats["review_policy_override"]
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
            json.dump(record, tmp, ensure_ascii=False, indent=2)
            self.ctx.backend.share_receipt(tmp.fileno())
        os.replace(tmp.name, path)
        if self.review_detail is not None:
            self.review_detail["review_verdict_file"] = path.name

    def _evaluate_result(self, invocation, provider, timed_out, out, rc, s_stats):
        stage_name, store, state = self.name, self.ctx.store, self.ctx.state
        if invocation and self.check_review_verdict:
            s_stats.update(approve=None, last_agent_message_approve=s_stats.get("stdout_agent_approve"))
        if invocation and not timed_out and (s_stats.get("stdout_truncated") or not guards.valid_protocol(out)):
            receipt = transport_guard.heal_protocol_output(stage_name, out, rc, raw_sha256=s_stats.get("stdout_sha256"))
            store.save_run(state, audit={"stage": stage_name, "event": "PROTOCOL_FAILURE",
                                        "detail": asdict(receipt) | {"stderr_sha256": s_stats.get("stderr_sha256")}})
            if not rc:
                s_stats["drain_error"] = "invalid Codex JSONL protocol"
        if self.check_review_verdict and not provider:
            s_stats["review_result"] = evaluate_stream(out, s_stats, self.structured)
        if self.check_review_verdict and not timed_out:
            self._apply_review_severity_policy(out, s_stats)
            self.write_review_verdict(out, s_stats)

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
            self.record_interruption(str(sig_post_exc), dur_ms, usage_delta)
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

    def record_interruption(self, message, dur_ms, usage_delta):
        ctx, stage_name = self.ctx, self.name
        state, store = ctx.state, ctx.store
        toks, cost = usage_delta[0], float(usage_delta[1])
        rec_head = self.record_head(-1)
        def _mut_sig_post() -> None:
            with ctx.usage_lock:
                ctx._record_usage(*usage_delta)
            state["status"] = "INTERRUPTED"
            state["error"] = message
        store.save_run(
            state,
            audit={"stage": stage_name, "event": "INTERRUPTED", "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": rec_head, "detail": {"error": message, **(self.review_detail or {})}},
            mutate_state=_mut_sig_post,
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
            ok_verdict, reason = s_stats["review_result"]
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
            audit={"stage": stage_name, "event": "STEP_END", "detail": self.review_detail, "exit_code": 0, "duration_ms": dur_ms, "tokens": toks, "cost_usd": cost, "head": head},
            mutate_state=_apply_stage_usage,
        )
        return None
