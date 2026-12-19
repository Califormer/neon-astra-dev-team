"""Review decisions for complete messages and incrementally scanned subprocess output."""

from __future__ import annotations

from .verdict_legacy import _inspect_text_stream, _merge_acc
from .verdict_legacy import _parse_json_object as _parse_json_object
from .verdict_schema import parse_structured


def evaluate_stream(stdout: str, stats: dict, require_structured_verdict: bool = False) -> tuple[bool, str]:
    """Only stdout or the last completed assistant message can grant approval."""
    for key in ("reject", "turn_error", "parse_error", "malformed_verdict"):
        if error := stats.get(key):
            return False, str(error)
    assistant = stats.get("saw_agent_message")
    if assistant:
        result = stats.get("last_agent_verdict")
    else:
        result = None if stats.get("stdout_truncated") else parse_structured(stdout)
    if result is not None:
        return result
    if require_structured_verdict:
        return False, "required structured JSON verdict missing or invalid"
    approval = stats.get("last_agent_message_approve" if assistant else "approve")
    if approval:
        stats["legacy_fallback_used"] = True
        return True, str(approval)
    return False, "missing affirmative review verdict (PASS/APPROVED/LGTM/CONVERGED)"


def _evaluate_review_verdict(stdout: str, stderr: str, require_structured_verdict: bool = False, *, telemetry=None) -> tuple[bool, str]:
    stats, diagnostics = {}, {}
    try:
        if stderr:
            _inspect_text_stream(stderr, diagnostics)
        # A standalone contract has no surrounding prose or provider events to scan.
        raw = (stdout or "").strip()
        if raw.startswith(("{", "```json")) and not stderr:
            result = parse_structured(raw)
            if result and result[0]:
                return result
        _inspect_text_stream(raw, stats)
    except (ValueError, RecursionError) as exc:
        return False, f"malformed JSON verdict payload: {exc}"
    diagnostics.pop("approve", None)
    _merge_acc(stats, diagnostics)
    result = evaluate_stream(stdout, stats, require_structured_verdict)
    if telemetry is not None:
        telemetry["legacy_fallback_used"] = bool(stats.get("legacy_fallback_used"))
    return result
