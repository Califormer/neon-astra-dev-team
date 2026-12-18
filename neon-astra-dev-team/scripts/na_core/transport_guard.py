"""Single-account transport failures and deliberately non-authoritative receipts."""
from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass

from .util import strict_json_loads


@dataclass(frozen=True)
class StageReceipt:
    stage: str
    status: str
    exit_code: int
    raw_sha256: str
    error_code: str
    recovered_protocol_failure: bool


def heal_protocol_output(stage, raw, exit_code=1, error_code="invalid_protocol", *, raw_sha256=None):
    data = raw.encode() if isinstance(raw, str) else raw
    return StageReceipt(stage, "protocol_recovered_failure", exit_code,
                        raw_sha256 or hashlib.sha256(data).hexdigest(), error_code, True)


_TRANSIENT = re.compile(r"(?i)(?:error:\s*)?(?:(?:http(?:/\d\.\d)?\s+)?(?:429(?: too many requests)?"
                        r"|503(?: service unavailable)?)|(?:connection reset(?: by peer)?|ECONNRESET))")


def retry_delay(attempt, stdout, stderr, stats, *, unchanged, remaining):
    """Recognize only pre-session errors. Never retry after a tool event or ambiguous output."""
    if (attempt >= 3 or not unchanged or any(stats.get(k) for k in
            ("explicit_reject", "drain_error", "stdout_truncated", "stderr_truncated", "launch_error"))):
        return None
    diagnostic = stderr.strip()
    if stdout.strip():
        try:
            obj = strict_json_loads(stdout)
        except (ValueError, RecursionError):
            return None
        if (not isinstance(obj, dict) or obj.keys() - {"type", "message", "usage"} or
                obj.get("type") != "error" or diagnostic):
            return None
        diagnostic = obj.get("message")
    if not isinstance(diagnostic, str) or not _TRANSIENT.fullmatch(diagnostic):
        return None
    delay = random.uniform(0.125, 0.25) * 2 ** (attempt - 1)
    return delay if delay < remaining else None
