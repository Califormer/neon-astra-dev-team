"""Deterministic JSON validation shared by message and stream readers."""

from .util import strict_json_loads

_FIELDS = {"verdict", "reason_codes", "findings", "summary"}
_VERDICTS = ("PASS", "BLOCKED", "REJECTED", "FAIL")
_SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}
_INVALID = (False, "invalid structured review verdict")


def _extract_json_object(text: str) -> tuple[object | None, bool, bool]:
    """Return (parsed_obj_or_none, fenced, parse_failed)."""
    raw = text.strip()
    fenced = not raw.startswith("{")
    if fenced:
        lines = raw.splitlines()
        openings = [i for i, line in enumerate(lines) if line.strip().lower() == "```json"]
        if not openings:
            return None, False, False
        if len(openings) != 1 or lines[-1].strip() != "```":
            return None, True, True
        raw = "\n".join(lines[openings[0] + 1:-1])
    try:
        return strict_json_loads(raw), fenced, False
    except (ValueError, RecursionError):
        return None, fenced, fenced or '"verdict"' in raw


def extract_structured_payload(text: str) -> dict | None:
    """Return the parsed structured verdict dict when valid, else None."""
    obj, _, failed = _extract_json_object(text)
    if failed or not isinstance(obj, dict) or "verdict" not in obj:
        return None
    return obj if obj.get("verdict") in _VERDICTS else None


def parse_structured(text: str) -> tuple[bool, str] | None:
    """Return None only for messages that can be evaluated under the legacy contract."""
    obj, _, failed = _extract_json_object(text)
    if failed:
        return _INVALID
    return validate_verdict(obj)


def validate_verdict(obj: object) -> tuple[bool, str] | None:
    if not isinstance(obj, dict) or "verdict" not in obj:
        return None
    verdict = obj["verdict"]
    if verdict not in _VERDICTS:
        return _INVALID
    if verdict != "PASS":
        return False, verdict
    if not (_FIELDS - {"verdict"}).intersection(obj):
        # Historical shell reviewers emit {"verdict":"PASS"} and round-specific keys.
        return None
    if (obj.keys() != _FIELDS or not isinstance(obj["reason_codes"], list)
            or not all(isinstance(code, str) for code in obj["reason_codes"])
            or not isinstance(obj["findings"], list) or not isinstance(obj["summary"], str)):
        return _INVALID
    if _conflicting_finding(obj["findings"]):
        return False, "conflicting verdict in findings"
    return True, verdict


def _conflicting_finding(findings):
    pending = list(findings)
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            for key, value in item.items():
                if key.lower().endswith("verdict") and value != "PASS":
                    return True
                if key.lower() in {"decision", "status", "result", "outcome"} and value in _VERDICTS[1:]:
                    return True
                pending.append(value)
    return False


def apply_severity_policy(payload: dict | None, threshold: str) -> tuple[bool, dict | None]:
    """Fail-closed policy check: override BLOCKED only when all findings have known severities strictly below threshold."""
    if threshold not in ("medium", "high") or not isinstance(payload, dict):
        return False, None
    if payload.get("verdict") != "BLOCKED" or payload.keys() != _FIELDS:
        return False, None
    findings = payload.get("findings")
    if (not isinstance(payload.get("reason_codes"), list)
            or not all(isinstance(code, str) for code in payload["reason_codes"])
            or not isinstance(payload.get("summary"), str)
            or not isinstance(findings, list) or not findings):
        return False, None
    severities: list[str] = []
    for item in findings:
        if not isinstance(item, dict):
            return False, None
        raw_sev = item.get("severity")
        if not isinstance(raw_sev, str):
            return False, None
        sev = raw_sev.strip().lower()
        if sev not in _SEVERITY_RANK:
            return False, None
        severities.append(sev)
    threshold_rank = _SEVERITY_RANK[threshold]
    if any(_SEVERITY_RANK[sev] >= threshold_rank for sev in severities):
        return False, None
    return True, {
        "review_policy_override": True,
        "original_verdict": "BLOCKED",
        "review_block_severity": threshold,
        "overridden_severities": sorted(set(severities)),
        "overridden_finding_count": len(findings),
        "overridden_findings": findings,
    }
