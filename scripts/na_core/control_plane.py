"""Local rules, SQLite decision cache and optional batched Jev evaluation."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .config import CONTROL_MODES, JEV_ERRORS, JEV_MODES
from .ledger import StateStore
from .util import read_private_file, strict_json_loads

MODEL = "gemini-decision-1"
FRICTION = {"allow": "allow_continue", "block": "interrupt", "abort": "interrupt", "escalate": "escalate"}
QUESTIONS = {
    "repeated_root_cause": {"type": "noul", "instructions": "Does the summary indicate a repeated root cause?"},
    "recommended_friction_action": {
        "type": "choice", "instructions": "Does this evidence warrant human review?",
        "criteria": {"allow": "No additional friction", "block": "Interrupt for review",
                     "escalate": "Escalate to operator", "abort": "Interrupt for review"},
    },
}

_DENY = re.compile(
    r"(?:^|[/\\\s])\.ssh(?:[/\\\s]|$)|"
    r"\b(?:cat|type|get-content|more|less|head|tail|curl|wget|source|cp|scp|printenv|base64)\b.*\.env\b|"
    r"\brm\s+(?=[^;&|]*?(?:-\w*r|--recursive))(?=[^;&|]*?(?:-\w*f|--force))"
    r"(?:-\S+\s+)+(?:/+(?:home|root)?/?\*?|\*|~|C:\\)(?=\s|[;&|]|$)|"
    r"\bgit\s+push\b(?=[^;&|]*(?:--force\b|(?:^|\s)-f\b|\s\+))[^;&|]*\b(?:main|master)\b|"
    r"\b(?:curl|wget)\b[^|]*\|\s*(?:sudo\s+)?(?:/bin/)?(?:ba)?sh\b|"
    r"\bmkfs\.|\bdd\s+.*of=/dev/|:\(\)\s*\{\s*:\|:&\s*\};:|"
    r"\b(?:Remove-Item|ri|del|rd)\b.*-r.*C:\\(?:Windows|Program Files|Users)\b", re.I | re.S,
)


def lint_operator_command(command: str) -> bool:
    """Detect a few common operator mistakes. Shell execution still requires trust."""
    return bool(_DENY.search(command.replace('"', "").replace("'", "")))


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def failure_signature(message: str) -> str:
    normalized = re.sub(r"\x1b\[[0-9;]*m", "", message)
    normalized = re.sub(r"0x[\da-f]+|\b[0-9a-f]{7,64}\b|\b\d+(?:\.\d+)?(?:ms|s)?\b",
                        "#", normalized, flags=re.I)
    return digest(" ".join(normalized.split())) if normalized.strip() else ""


def deterministic(gate: str, state: dict) -> tuple[str, str] | None:
    command = state.get("command", "").strip()
    if lint_operator_command(command):
        return "block", "dangerous_command"
    if gate == "thrashing" and not state.get("measured") and any(
        state.get(k) and state[k] == state.get("previous_" + k)
        for k in ("diff_sha256", "failure_signature")
    ):
        return "escalate", "deterministic_thrashing"
    if gate == "pre_review" and state.get("dirty_candidate"):
        return "block", "broken_candidate"
    return None


@dataclass(frozen=True)
class ControlDecision:
    gate: str
    layer: str
    action: str
    cached: bool
    scores: dict
    raw_summary: str

    @property
    def reason(self) -> str:
        return self.raw_summary


def _api_key(env_file: str | Path | None) -> str | None:
    raw = read_private_file(env_file).decode() if env_file is not None else None
    key = os.environ.get("JEV_API_KEY", "").strip()
    if key or raw is None:
        return key or None
    for line in raw.splitlines():
        name, sep, value = line.removeprefix("export ").partition("=")
        if sep and name.strip() == "JEV_API_KEY":
            key = value.strip().strip("'\"")
            if key:
                return key
    raise ValueError("missing JEV_API_KEY in Jev environment file")


def normalize_endpoint(endpoint: str | None) -> str:
    address = (endpoint or os.environ.get("JEV_BASE_URL", "")).strip()
    url = urllib.parse.urlsplit(address)
    local = url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")
    if (not url.hostname or url.username is not None or url.query or url.fragment
            or (url.scheme != "https" and not local) or url.port == 0):
        raise ValueError("Jev requires an explicit HTTPS or loopback HTTP endpoint without credentials")
    path = url.path.rstrip("/")
    if path in ("", "/v1"):
        path = "/v1/systemone"
    return url._replace(path=path).geturl()


def evidence(state: dict) -> str:
    """Project typed outcomes. Arbitrary command output and source never leave the runner."""
    stage = state.get("stage")
    if stage not in ("REVIEW", "TEST", "LINT", "QA"):
        return ""
    if message := state.get("failure"):
        message = re.sub(r"\S*[/\\=]\S*|(?i:bearer)\s+\S+|\S*(?i:token|password|secret|api_key)\S*", " ", message)
        kinds = re.findall(r"\b[A-Za-z]{1,32}(?:Error|Exception)\b", message)
        tests = re.findall(r"\btest_[a-zA-Z0-9_]{1,80}\b", message)
        outcome = "review rejected" if stage == "REVIEW" else "verification failed"
        detail = " ".join(kinds[:1] + tests[:5])
        return f"{stage} {outcome}. Repair round {int(state.get('round', 0))}. {detail}".strip()[:1024]
    if stage == "REVIEW" and "tested" in state:
        tested = "completed" if state["tested"] else "not run"
        qa = "completed" if state.get("qa_passed") else "not run"
        return (f"Candidate ready for review. Tests {tested}. QA {qa}. "
                f"Changed files {int(state.get('changed_files', 0))}. Repair round {int(state.get('round', 0))}.")[:1024]
    return ""


def _parse_answers(answers: dict) -> tuple[str, dict]:
    if not isinstance(answers, dict):
        raise ValueError("invalid Jev answers")
    scores = {}
    for name, question in QUESTIONS.items():
        answer = answers[name]
        kind = question["type"]
        value = answer[kind] if isinstance(answer, dict) else answer
        if kind == "noul":
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ValueError("invalid Jev probability")
        elif value not in question["criteria"]:
            raise ValueError("invalid Jev choice")
        scores[name] = value
    return FRICTION[scores.pop("recommended_friction_action")], scores


class ControlPlane:
    def __init__(self, store: StateStore, run_id: str, *, mode: str = "off", fix_loop_mode: str = "off",
                 endpoint: str | None = None, model: str = MODEL, timeout_ms: int = 6000,
                 env_file: str | Path | None = None, ttl: int = 600, on_error: str = "escalate",
                 send_code: bool = False):
        if mode not in JEV_MODES or fix_loop_mode not in CONTROL_MODES or on_error not in JEV_ERRORS:
            raise ValueError("invalid Jev mode, error policy or fix-loop mode")
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ValueError("invalid Jev timeout")
        self.send_code = send_code
        self.receipt = None
        self.before_send = None
        self.store, self.run_id, self.mode = store, run_id, mode
        self.fix_loop_mode, self.on_error = fix_loop_mode, on_error
        self.model, self.timeout, self.ttl = model, timeout_ms / 1000, ttl
        self.endpoint = normalize_endpoint(endpoint) if mode != "off" else None
        self._key = _api_key(env_file) if mode != "off" else None
        if mode == "advisory" and not self._key:
            raise ValueError("Jev advisory requires JEV_API_KEY")

    def applies(self, decision: ControlDecision) -> bool:
        if decision.layer == "L0":
            return self.fix_loop_mode == "enforce" and decision.action in ("block", "escalate")
        return self.mode == "advisory" and decision.action in ("escalate", "interrupt")

    def _ask(self, state: str, cache_key: str, timeout: float) -> tuple[str, dict]:
        body = self._body(state)
        req = urllib.request.Request(self.endpoint, data=body.encode(), headers={
            "Content-Type": "application/json", "Idempotency-Key": cache_key,
        })
        req.add_unredirected_header("Authorization", f"Bearer {self._key}")
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
            with opener.open(req, timeout=timeout) as response:
                raw = response.read(65537)
                if len(raw) > 65536:
                    raise ValueError("oversized Jev response")
                data = strict_json_loads(raw.decode())
                return _parse_answers(data["answers"])
        except urllib.error.HTTPError as exc:
            exc.close()
            raise

    def _body(self, normalized):
        return canonical({"state": normalized, "questions": QUESTIONS, "model": self.model})

    def decide(self, gate: str, state: dict, *, remaining: float | None = None) -> ControlDecision:
        self.receipt = None
        rule = deterministic(gate, state) if self.fix_loop_mode != "off" else None
        summary = evidence(state) if self.mode != "off" and not rule else ""
        if not rule and not summary:
            return ControlDecision(gate, "L0", "allow", False, {}, "local_only")
        pattern = canonical({"gate": gate, "summary": summary, "rule": rule})
        fields = {"gate": gate, "summary": summary, "model": self.model,
                  "schema": "jev-evidence-v5", "send_code_enabled": self.send_code}
        if self.send_code and not rule and state.get("projection"):
            fields["projection"] = state["projection"]
        normalized = canonical(fields)
        key = digest(f"{self.endpoint}|{gate}|{normalized}|{canonical(QUESTIONS)}")
        if self.send_code:
            key = digest(canonical([self.endpoint, gate, self._body(normalized)]))
        now = time.time()
        if rule:
            action, reason = rule
            decision = ControlDecision(gate, "L0", action, False, {}, reason)
        else:
            body = self._body(normalized)
            if self._key:
                self.receipt = {"payload_sha256": digest(body), "payload_bytes": len(body.encode()),
                                "send_code_enabled": self.send_code, "schema": fields["schema"],
                                "endpoint": self.endpoint, "model": self.model, "cache_key": key}
            row = self.store.cached_decision(key, now) if self._key else None
            if row:
                payload = strict_json_loads(row["payload_json"])
                return ControlDecision(gate, "L1", row["action"], True, payload["scores"], payload["raw_summary"])
            if self.receipt and self.before_send:
                self.before_send(state["stage"], self.receipt)
            decision = self._residual(gate, normalized, key, remaining)
        payload = canonical({**asdict(decision), "normalized_pattern": pattern})
        self.store.save_decision(key, self.run_id, gate, decision.layer, decision.action, payload, now,
                                 now + self.ttl if decision.reason == "jev" else now)
        return decision

    def _residual(self, gate: str, normalized: str, key: str, remaining: float | None) -> ControlDecision:
        if not self._key:
            return ControlDecision(gate, "L0", "allow", False, {}, "local_only")
        try:
            timeout = self.timeout if remaining is None else min(self.timeout, remaining)
            if timeout <= 0:
                raise TimeoutError
            action, scores = self._ask(normalized, key, timeout)
            return ControlDecision(gate, "L2", action, False, scores, "jev")
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, RecursionError):
            action = "escalate" if self.on_error == "escalate" else "allow_continue"
            return ControlDecision(gate, "L2", action, False, {}, "jev_unavailable")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
