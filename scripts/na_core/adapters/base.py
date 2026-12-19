"""Provider data only. Execution and policy belong to the runner."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
import decimal
import hashlib
import json
import math
from typing import Any

from ..util import SQLITE_MAX_INT, cmd_fingerprint, strict_json_loads

Command = str | list[str]


@dataclass(frozen=True)
class InvocationPlan:
    argv: list[str]
    env: dict[str, str]


@dataclass(frozen=True)
class StreamEvidence:
    model: str | None = None
    session_id: str | None = None
    valid: bool = True
    assistant_text: str | None = None


@dataclass(frozen=True)
class Usage:
    tokens: int
    cost_usd: decimal.Decimal
    duration_ms: int | None


@dataclass(frozen=True)
class Event:
    assistant_text: str | None = None
    assistant_stream: bool = False
    diagnostic: bool = False
    error: str | None = None
    subordinate_text: str | None = None


class AgentAdapter(ABC):
    review_prompt = (
        "Review the candidate read-only. Return only one JSON object with verdict "
        "(PASS, BLOCKED, REJECTED or FAIL), reason_codes (array of strings), "
        "findings (array) and summary (string)."
    )
    name: str
    capabilities: frozenset[str]
    provenance: str

    @abstractmethod
    def plan(self, cmd: Command, env: dict[str, str] | None = None) -> InvocationPlan:
        """Prepare argv and environment overrides without starting a process."""

    @abstractmethod
    def decode_event(self, obj: dict[str, Any]) -> Event:
        """Classify a single stdout event before verdict interpretation."""

    @abstractmethod
    def stream_evidence(self, stdout: str) -> StreamEvidence:
        """Return markers only. No adapter can grant verified trust."""

    def fingerprint(self, cmd: Command | None, fallback: Command | None = None) -> str:
        # Existing checkpoints encode provider configuration in the original command.
        if fallback is None:
            return cmd_fingerprint(cmd)
        return hashlib.sha256(json.dumps([cmd, fallback]).encode()).hexdigest()

    def usage(self, obj: dict[str, Any]) -> Usage:
        data = obj["usage"] if isinstance(obj.get("usage"), dict) else obj
        return self.usage_fields(data.items(), obj.get("duration_ms"))

    def usage_fields(self, pairs, duration=None) -> Usage:
        # Preserve duplicate fields for conservative accounting in the streaming scanner.
        counts = {"tokens": 0, "total_tokens": 0, "input_tokens": 0, "output_tokens": 0}
        cost = decimal.Decimal(0)
        for key, value in pairs:
            if key in counts:
                counts[key] = max(counts[key], _parse_token_val(value) or 0)
            elif key == "cost_usd":
                cost = max(cost, _parse_cost_val(value) or decimal.Decimal(0))
            elif key == "duration_ms":
                duration = value
        tokens = max(counts["tokens"], counts["total_tokens"], counts["input_tokens"] + counts["output_tokens"])
        return Usage(tokens, cost, duration if type(duration) is int and duration >= 0 else None)


def _clean_token(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().strip("\"'")
    if not cleaned or len(cleaned) > 200:
        return None
    return cleaned


_COST_DECIMAL_PREC = 64
_COST_MIN_EXP = -36
_COST_MAX_EXP = 18


def _parse_token_val(v: Any) -> int | None:
    if v is None:
        return None
    if isinstance(v, bool):
        raise ValueError("boolean token count is invalid")
    if isinstance(v, int):
        if v < 0:
            raise ValueError(f"negative token count: {v}")
        return v
    if isinstance(v, decimal.Decimal):
        if not v.is_finite() or v < 0:
            raise ValueError(f"invalid decimal token count: {v}")
        if v == 0:
            return 0
        adj = v.adjusted()
        if adj < 0:
            raise ValueError(f"non-integral token count: {v}")
        if adj > 18:
            return SQLITE_MAX_INT + 1
        if v != v.to_integral_value():
            raise ValueError(f"non-integral token count: {v}")
        return int(v)
    if isinstance(v, float):
        if not math.isfinite(v) or v < 0 or not v.is_integer():
            raise ValueError(f"invalid float token count: {v}")
        return int(v)
    raise ValueError(f"unsupported token count type: {type(v).__name__}")


def _to_decimal_cost(v: Any) -> decimal.Decimal:
    if isinstance(v, bool) or not isinstance(v, (int, float, decimal.Decimal, str)):
        raise ValueError(f"unsupported cost_usd type: {type(v).__name__}")
    try:
        with decimal.localcontext() as ctx:
            ctx.prec = _COST_DECIMAL_PREC
            dv = v if isinstance(v, decimal.Decimal) else decimal.Decimal(str(v))
    except (decimal.InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid cost_usd value: {v}") from exc
    if not dv.is_finite() or dv < 0:
        raise ValueError(f"invalid cost_usd value: {v}")
    if dv != 0:
        adj = dv.adjusted()
        if adj < _COST_MIN_EXP or adj > _COST_MAX_EXP:
            raise ValueError(f"unsupported cost_usd exponent: {v}")
    try:
        fv = float(dv)
    except OverflowError as exc:
        raise ValueError(f"overflow cost_usd value: {v}") from exc
    if not math.isfinite(fv):
        raise ValueError(f"overflow cost_usd value: {v}")
    return dv


def _add_decimal_cost(a: Any, b: Any) -> decimal.Decimal:
    da = _to_decimal_cost(a)
    db = _to_decimal_cost(b)
    with decimal.localcontext() as ctx:
        ctx.prec = _COST_DECIMAL_PREC
        res = da + db
    if not res.is_finite() or not math.isfinite(float(res)):
        raise OverflowError("non-finite")
    return res


def _parse_cost_val(v: Any) -> decimal.Decimal | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float, decimal.Decimal)):
        raise ValueError(f"unsupported cost_usd type: {type(v).__name__}")
    return _to_decimal_cost(v)


class StructuredAdapter(AgentAdapter):
    """Headless providers with one terminal result and optional identity markers."""

    capabilities = frozenset({"argv", "json", "jsonl", "session", "model", "usage"})
    provenance = "cli_json"

    def plan(self, cmd, env=None):
        if not isinstance(cmd, list) or not cmd or cmd[0] != self.name:
            raise ValueError(f"expected direct {self.name} argv")
        return InvocationPlan(list(cmd), dict(env or {}))

    @abstractmethod
    def final_response(self, objects):
        """Return the model marker and final answer, excluding tool messages."""

    def stream_evidence(self, stdout):
        try:
            if not stdout or "\ufffd" in stdout:
                raise ValueError
            try:
                objects = [strict_json_loads(stdout)]
            except ValueError:
                objects = [strict_json_loads(line) for line in stdout.split("\n") if line.strip()]
            if not objects or not all(isinstance(obj, dict) for obj in objects):
                raise ValueError
            sessions = set()
            for obj in objects:
                if obj.get("stream") == "stderr" or obj.get("role") == "tool":
                    raise ValueError
                if "session_id" in obj:
                    session = _clean_token(obj["session_id"])
                    if not session:
                        raise ValueError
                    sessions.add(session)
            if len(sessions) > 1:
                raise ValueError
            model, text = self.final_response(objects)
            if not isinstance(text, str) or not text.strip():
                raise ValueError
            return StreamEvidence(_clean_token(model), next(iter(sessions), None), True, text)
        except (ValueError, TypeError, RecursionError):
            return StreamEvidence(valid=False)
