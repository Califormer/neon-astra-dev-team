"""Deterministic JSON validation shared by message and stream readers."""

from .util import strict_json_loads

_FIELDS = {"verdict", "reason_codes", "findings", "summary"}
_VERDICTS = ("PASS", "BLOCKED", "REJECTED", "FAIL")
_INVALID = (False, "invalid structured review verdict")


def parse_structured(text: str) -> tuple[bool, str] | None:
    """Return None only for messages that can be evaluated under the legacy contract."""
    raw = text.strip()
    fenced = not raw.startswith("{")
    if fenced:
        lines = raw.splitlines()
        openings = [i for i, line in enumerate(lines) if line.strip().lower() == "```json"]
        if not openings:
            return None
        if len(openings) != 1 or lines[-1].strip() != "```":
            return _INVALID
        raw = "\n".join(lines[openings[0] + 1:-1])
    try:
        obj = strict_json_loads(raw)
    except (ValueError, RecursionError):
        return _INVALID if fenced or '"verdict"' in raw else None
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
