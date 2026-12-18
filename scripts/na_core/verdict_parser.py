"""Streaming verdict and usage parsing."""

from __future__ import annotations

import decimal
import json
import math
import re
from typing import Any

from .util import SQLITE_MAX_INT, reject_json_constant

_COST_DECIMAL_PREC = 64
_COST_MIN_EXP = -36
_COST_MAX_EXP = 18

REVIEW_REJECT_RE = re.compile(
    r"""(?im)(?:^[#>\-\+\*\|\s]*(?:\d+[.)]\s*)?[^\w\r\n]{0,6}\s*|\b(?:(?:final|review|overall|gate)\s+)?(?:[a-z0-9_]*verdict|r[123]|round\s*[123]|final[\s_]+verdict|review[\s_]+verdict|gate[\s_]+status|status|result|decision|final[\s_]+decision|outcome|review|gate|audit)(?:\s*[\(\[][^\)\]\r\n]{1,40}[\)\]]|[\]\)\}])?(?:\s*(?:[:=\|—–\-]|->|=>|\bis\b)\s*|\s+)(?:[^\w\r\n]{0,6}\s*)?|[\[\(\{]\s*)(NOT[\s_]+(?:APPROVED?|PASS(?:ED)?|READY|LGTM|CONVERGED)|DO[\s_]+NOT[\s_]+(?:MERGE|APPROVE|SHIP)|CHANGES[\s_]+REQUESTED|REQUEST[\s_]+CHANGES|NO[\-\s_]GO|DISAPPROVED?|UNAPPROVED?|BLOCK(?:ED)?|REJECT(?:ED)?|FAIL(?:ED)?|NEEDS_ITERATION|NEEDS_REVISION|ESCALAT(?:E|ED))\b"""
)
REVIEW_APPROVE_RE = re.compile(
    r"""(?im)(?:^[#>\-\+\*\|\s]*(?:\d+[.)]\s*)?[\[\(\{]?\s*(PASS(?:ED)?|APPROVED?|LGTM|CONVERGED)\s*[\]\)\}\|]*[.!]*\s*$|^[#>\-\+\*\|\s]*(?:\d+[.)]\s*)?(?:(?:(?:final|review|overall|r[123]|round\s*[123])\s+)?(?:verdict|decision|review|gate|audit)\b|(?:(?:final|review|overall|gate)\s+)?(?:status|result|outcome)\b)\s*(?:[:=\|—–\-]|->|=>|\bis\b)\s*(?:[\[\(\{\x27\x22_\s]*)?(?<!\bnot\s)(PASS(?:ED)?|APPROVED?|LGTM|CONVERGED)\b)"""
)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MD_DECOR_RE = re.compile(r"""[*`\x27\x22]+|(?<!\w)_+|_+(?!\w)""")


_STRICT_VERDICT_KEYS = frozenset({
    "verdict", "final_verdict", "review_verdict", "round1_verdict", "round2_verdict", "round3_verdict",
    "decision", "final_decision", "gate_status",
})
_VERDICT_KEYS = _STRICT_VERDICT_KEYS | frozenset({
    "status", "result", "outcome", "review", "gate", "audit",
})
_REJECT_TOKENS = frozenset({
    "BLOCK", "BLOCKED", "REJECT", "REJECTED", "FAIL", "FAILED",
    "NEEDS_ITERATION", "NEEDS_REVISION", "ESCALATE", "ESCALATED",
    "DISAPPROVE", "DISAPPROVED", "UNAPPROVED", "NO-GO", "NOGO",
    "CHANGES_REQUESTED", "REQUEST_CHANGES",
})
_APPROVE_TOKENS = frozenset({"PASS", "PASSED", "APPROVE", "APPROVED", "LGTM", "CONVERGED"})
_USAGE_CONTAINER_KEYS = frozenset({"usage", "token_usage", "metrics", "billing", "stats", "cost"})
_USAGE_ENVELOPE_KEYS = frozenset({"result", "response", "data", "payload", "item", "turn", "message"})
_VERDICT_KEY_HINT_RE = re.compile(
    r'"(?:[a-z0-9_]*verdict|status|result|decision|final_decision|outcome|review|gate|gate_status|audit|tokens|total_tokens|input_tokens|output_tokens|cost_usd|text|content|message|item)"\s*:',
    re.IGNORECASE,
)


def _classify_verdict_value(vkey: str, raw_val: str, acc: dict[str, Any], *, strict: bool = False) -> None:
    if not raw_val.strip():
        if strict:
            acc["malformed_verdict"] = acc.get("malformed_verdict") or f"empty JSON verdict field {vkey}"
        return
    v_clean = MD_DECOR_RE.sub("", ANSI_ESCAPE_RE.sub("", raw_val)).strip()
    v_unbr = v_clean.strip("()[]{}<>\'\" ").strip()
    v_upper = v_unbr.upper()
    v_norm = re.sub(r"\s+", " ", v_upper)
    first_tok = re.split(r"[\s:\-—/()\[\]{}<>\'\",;]+", v_upper, maxsplit=1)[0]
    negated = bool(
        re.match(r"^(?:NOT[\s_]+(?:APPROVED?|PASS(?:ED)?|READY|LGTM|CONVERGED)|DO[\s_]+NOT[\s_]+(?:MERGE|APPROVE|SHIP)|NO[\-\s_]GO|CHANGES[\s_]+REQUESTED|REQUEST[\s_]+CHANGES)\b", v_norm)
    )
    if negated or v_upper in _REJECT_TOKENS or first_tok in _REJECT_TOKENS or REVIEW_REJECT_RE.search(v_clean) or REVIEW_REJECT_RE.search(v_unbr):
        acc["reject"] = acc.get("reject") or f"JSON {vkey}={v_clean}"
    elif v_upper in _APPROVE_TOKENS or first_tok in _APPROVE_TOKENS:
        acc["approve"] = acc.get("approve") or f"JSON {vkey}={v_clean}"
    elif strict:
        acc["malformed_verdict"] = acc.get("malformed_verdict") or f"unrecognized JSON verdict field {vkey}={v_clean}"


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


_REVIEW_HEADING_RE = re.compile(
    r"^[#>\-\+\*\|\s]*(?:\d+[.)]\s*)?(?:(?:final|review|overall|r[123]|round\s*[123])\s+)?(?:verdict|decision|review|gate|audit|status|result|outcome)\s*:?\s*$",
    re.IGNORECASE,
)


def _scan_plain_text_line(line: str, acc: dict[str, Any]) -> None:
    s = line.strip()
    if not s:
        return
    cleaned = MD_DECOR_RE.sub("", ANSI_ESCAPE_RE.sub("", s)).strip()
    if not cleaned:
        return
    if not acc.get("reject"):
        m_rej = REVIEW_REJECT_RE.search(cleaned)
        if m_rej:
            acc["reject"] = f"explicit rejection '{m_rej.group(1)}'"
    is_heading = cleaned.startswith("#") or (cleaned.endswith(":") and len(cleaned) <= 80)
    if is_heading:
        acc["_section_is_subordinate"] = not bool(_REVIEW_HEADING_RE.match(cleaned))
        acc["_bare_approve"] = None
        return
    m_ok = REVIEW_APPROVE_RE.search(cleaned)
    if m_ok:
        if m_ok.group(2):
            is_explicit_review_qual = bool(
                re.match(r"^[#>\-\+\*\|\s]*(?:\d+[.)]\s*)?(?:final|review|overall|r[123]|round\s*[123])\b", cleaned, re.IGNORECASE)
            )
            if (not acc.get("_section_is_subordinate") or is_explicit_review_qual) and not acc.get("approve"):
                acc["approve"] = f"affirmative '{m_ok.group(2)}'"
        elif m_ok.group(1):
            if not acc.get("_section_is_subordinate"):
                acc["_bare_approve"] = f"affirmative '{m_ok.group(1)}'"
    else:
        acc["_bare_approve"] = None


def _accumulate_tokens(acc: dict[str, Any], delta: int) -> None:
    if delta <= 0:
        return
    if delta > SQLITE_MAX_INT or acc.get("token_overflow"):
        acc["token_overflow"] = True
        acc["tokens"] = SQLITE_MAX_INT
        return
    nxt = int(acc.get("tokens", 0)) + delta
    if nxt > SQLITE_MAX_INT:
        acc["token_overflow"] = True
        acc["tokens"] = SQLITE_MAX_INT
    else:
        acc["tokens"] = nxt


def _merge_rejections(dst: dict[str, Any], src: dict[str, Any]) -> None:
    # A failed Codex turn invalidates approval but is distinct from a reviewer's veto.
    for key in ("reject", "turn_error"):
        if src.get(key) and not dst.get(key):
            dst[key] = src[key]


def _merge_acc(dst: dict[str, Any], src: dict[str, Any]) -> None:
    if src.get("token_overflow"):
        dst["token_overflow"] = True
        dst["tokens"] = SQLITE_MAX_INT
    else:
        _accumulate_tokens(dst, int(src.get("tokens", 0)))
    try:
        dst["cost_usd"] = _add_decimal_cost(dst.get("cost_usd", decimal.Decimal(0)), src.get("cost_usd", decimal.Decimal(0)))
    except (OverflowError, ValueError, decimal.InvalidOperation):
        dst["parse_error"] = dst.get("parse_error") or "cost_usd overflow (non-finite sum)"
    _merge_rejections(dst, src)
    if src.get("approve") and not dst.get("approve"):
        dst["approve"] = src["approve"]
    if src.get("parse_error") and not dst.get("parse_error"):
        dst["parse_error"] = src["parse_error"]
    if src.get("malformed_verdict") and not dst.get("malformed_verdict"):
        dst["malformed_verdict"] = src["malformed_verdict"]


_APPROVE_ENVELOPE_KEYS = _USAGE_ENVELOPE_KEYS | frozenset({"review", "gate", "audit", "final", "summary"})


class _ObjectParser:
    def __init__(self, parse_usage: bool, depth: int):
        self.parse_usage = parse_usage
        self.depth = depth
        self.nested_texts: list[str] = []
        self.txn: dict[str, Any] = {"tokens": 0, "token_overflow": False, "cost_usd": decimal.Decimal(0), "reject": None, "approve": None, "malformed_verdict": None}
        self.node_usage: dict[int, tuple[int, decimal.Decimal]] = {}
        self.node_approve: dict[int, str] = {}
        self.node_nested_texts: dict[int, list[str]] = {}
        self.codex_agent_texts: list[str] = []
        self.node_codex_agent_texts: dict[int, list[str]] = {}

    def _collect_child_usage(self, val: Any) -> tuple[int, decimal.Decimal]:
        if isinstance(val, dict):
            return self.node_usage.get(id(val), (0, decimal.Decimal(0)))
        if isinstance(val, list):
            st = 0
            sc = decimal.Decimal(0)
            for elem in val:
                et, ec = self._collect_child_usage(elem)
                st += et
                sc = _add_decimal_cost(sc, ec)
            return st, sc
        return 0, decimal.Decimal(0)

    def _pairs_hook(self, pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        parse_usage, _depth = self.parse_usage, self.depth
        if parse_usage:
            t_vals: list[int] = []
            inp_vals: list[int] = []
            out_vals: list[int] = []
            c_vals: list[decimal.Decimal] = []
            usage_children: list[tuple[str, int, decimal.Decimal]] = []
        item_type = None
        for k, v in pairs:
            if k == "type" and isinstance(v, str):
                item_type = v
        is_codex_non_verdict_item = item_type in ("reasoning", "command_execution", "file_change", "mcp_tool_call", "web_search")
        is_codex_agent_item = item_type == "agent_message"
        if isinstance(item_type, str) and (
            item_type in ("turn.failed", "turn.aborted", "turn.cancelled", "error")
            or item_type.endswith((".failed", ".aborted", ".cancelled", ".error"))
        ):
            self.txn["turn_error"] = self.txn.get("turn_error") or f"Codex stream error event {item_type}"
        saw_agent_text = False
        local_approve: str | None = None
        local_nested_texts: list[str] = []
        local_codex_agent_texts: list[str] = []
        for k, v in pairs:
            kl = k.lower()
            is_strict_verdict = kl in _STRICT_VERDICT_KEYS
            if (is_strict_verdict or kl in _VERDICT_KEYS) and not is_codex_non_verdict_item:
                if isinstance(v, str):
                    local_acc: dict[str, Any] = {"reject": None, "approve": None, "malformed_verdict": None}
                    _classify_verdict_value(k, v, local_acc, strict=is_strict_verdict)
                    if local_acc["reject"] and not self.txn["reject"]:
                        self.txn["reject"] = local_acc["reject"]
                    if local_acc["malformed_verdict"] and not self.txn["malformed_verdict"]:
                        self.txn["malformed_verdict"] = local_acc["malformed_verdict"]
                    if local_acc["approve"] and not local_approve:
                        local_approve = local_acc["approve"]
                elif is_strict_verdict or not isinstance(v, dict):
                    self.txn["malformed_verdict"] = self.txn.get("malformed_verdict") or f"non-string JSON verdict field {k}={type(v).__name__}"
            if isinstance(v, dict) and kl in _APPROVE_ENVELOPE_KEYS and not is_codex_non_verdict_item:
                child_app = self.node_approve.get(id(v))
                if child_app and not local_approve:
                    local_approve = child_app
                child_nt = self.node_nested_texts.get(id(v))
                if child_nt:
                    local_nested_texts.extend(child_nt)
                child_cat = self.node_codex_agent_texts.get(id(v))
                if child_cat:
                    local_codex_agent_texts.extend(child_cat)
            if _depth < 3 and is_codex_agent_item and kl == "text" and isinstance(v, str):
                self.codex_agent_texts.append(v)
                local_codex_agent_texts.append(v)
                saw_agent_text = True
            elif _depth < 3 and kl in ("text", "content", "message", "item") and isinstance(v, str) and v.strip():
                if not is_codex_non_verdict_item:
                    self.nested_texts.append(v)
                    local_nested_texts.append(v)
            if parse_usage:
                if k in ("tokens", "total_tokens"):
                    tv = _parse_token_val(v)
                    if tv is not None and tv > 0:
                        t_vals.append(tv)
                elif k == "input_tokens":
                    tv = _parse_token_val(v)
                    if tv is not None and tv > 0:
                        inp_vals.append(tv)
                elif k == "output_tokens":
                    tv = _parse_token_val(v)
                    if tv is not None and tv > 0:
                        out_vals.append(tv)
                elif k == "cost_usd":
                    cv = _parse_cost_val(v)
                    if cv is not None and cv > 0:
                        c_vals.append(cv)
                ct, cc = self._collect_child_usage(v)
                if ct > 0 or cc > 0:
                    usage_children.append((kl, ct, cc))
        if _depth < 3 and is_codex_agent_item and not saw_agent_text:
            self.codex_agent_texts.append("")
            local_codex_agent_texts.append("")
        res = dict(pairs)
        if local_approve:
            self.node_approve[id(res)] = local_approve
        if local_nested_texts:
            self.node_nested_texts[id(res)] = local_nested_texts
        if local_codex_agent_texts:
            self.node_codex_agent_texts[id(res)] = local_codex_agent_texts
        if parse_usage:
            self.node_usage[id(res)] = _combine_usage(usage_children, inp_vals, out_vals, t_vals, c_vals)
        return res


def _combine_usage(usage_children, inp_vals, out_vals, t_vals, c_vals):
    child_t = 0
    child_c = decimal.Decimal(0)
    suppressed_idx: set[int] = set()
    matched_containers: set[int] = set()
    merged_vals: dict[int, tuple[int, decimal.Decimal]] = {}
    # P1-01: Canonical container order independent of JSON key insertion order
    container_items = sorted(
        ((i, ki, ti, ci) for i, (ki, ti, ci) in enumerate(usage_children) if ki in _USAGE_CONTAINER_KEYS),
        key=lambda item: (-item[2], -item[3], item[1]),
    )
    # Pass 1 prioritizes exact (tokens, cost) matches across all key orders
    for i, ki, ti, ci in container_items:
        exact_cands = [
            (j, kj, tj, cj)
            for j, (kj, tj, cj) in enumerate(usage_children)
            if j != i and j not in suppressed_idx and kj in _USAGE_ENVELOPE_KEYS
            and ti == tj and ci == cj and (ti > 0 or ci > 0)
        ]
        if exact_cands:
            exact_cands.sort(key=lambda item: item[1])
            j = exact_cands[0][0]
            suppressed_idx.add(j)
            matched_containers.add(i)
            merged_vals[i] = (ti, ci)
    # Pass 2 handles deterministic partial-metric mirrors for unmatched containers
    for i, ki, ti, ci in container_items:
        if i in matched_containers:
            continue
        cands = [
            (j, kj, tj, cj)
            for j, (kj, tj, cj) in enumerate(usage_children)
            if j != i and j not in suppressed_idx and kj in _USAGE_ENVELOPE_KEYS
            and ((ti == tj and ti > 0) or (ci == cj and ci > 0))
        ]
        if cands:
            cands.sort(key=lambda item: (
                0 if (ti == item[2] and ti > 0) else 1,
                0 if (ci == item[3] and ci > 0) else 1,
                -item[2],
                -item[3],
                item[1],
            ))
            j, _kj, tj, cj = cands[0]
            suppressed_idx.add(j)
            matched_containers.add(i)
            merged_vals[i] = (max(ti, tj), max(ci, cj))
    for i, (_ki, ti, ci) in enumerate(usage_children):
        if i in suppressed_idx:
            continue
        if i in merged_vals:
            ti, ci = merged_vals[i]
        child_t += ti
        child_c = _add_decimal_cost(child_c, ci)
    comp_total = max(inp_vals, default=0) + max(out_vals, default=0)
    explicit_total = max(t_vals, default=0)
    direct_t = max(explicit_total, comp_total)
    eff_t = max(direct_t, child_t) if (direct_t > 0 and child_t > 0) else (direct_t + child_t)
    direct_c = max(c_vals, default=decimal.Decimal(0))
    eff_c = max(direct_c, child_c) if (direct_c > 0 and child_c > 0) else _add_decimal_cost(direct_c, child_c)
    if not math.isfinite(float(eff_c)):
        raise ValueError("cost_usd overflow (non-finite sum)")
    return eff_t, eff_c


def _parse_json_object(candidate: str, acc: dict[str, Any], *, parse_usage: bool = True, _depth: int = 0) -> bool:
    """Transactionally parse a single JSON object inspecting ALL nested and duplicate keys; fail closed on malformed verdict/usage JSON."""
    parser = _ObjectParser(parse_usage, _depth)
    txn = parser.txn
    try:
        obj = json.loads(candidate, object_pairs_hook=parser._pairs_hook, parse_float=decimal.Decimal, parse_constant=reject_json_constant)
    except json.JSONDecodeError as exc:
        if txn.get("reject") or txn.get("turn_error") or txn.get("approve") or txn.get("malformed_verdict") or _VERDICT_KEY_HINT_RE.search(candidate):
            acc["parse_error"] = acc.get("parse_error") or f"malformed JSON payload: {exc.msg}"
        return False
    except (ValueError, TypeError, OverflowError, decimal.InvalidOperation, RecursionError) as exc:
        acc["parse_error"] = acc.get("parse_error") or f"{type(exc).__name__}: {exc}"
        return False
    if not isinstance(obj, dict):
        return False
    if id(obj) in parser.node_approve:
        txn["approve"] = parser.node_approve[id(obj)]
    if parse_usage:
        top_t, top_c = parser.node_usage.get(id(obj), (0, decimal.Decimal(0)))
        if top_t > 0:
            _accumulate_tokens(txn, top_t)
        if top_c > 0:
            txn["cost_usd"] = top_c
    _merge_acc(acc, txn)
    envelope_nested = parser.node_nested_texts.get(id(obj), [])
    envelope_ids = {id(s) for s in envelope_nested}
    for sub in envelope_nested:
        _inspect_text_stream(sub, acc, parse_usage=False, _depth=_depth + 1)
    for sub in parser.nested_texts:
        if id(sub) in envelope_ids:
            continue
        sub_acc: dict[str, Any] = {"reject": None, "approve": None, "parse_error": None, "malformed_verdict": None}
        _inspect_text_stream(sub, sub_acc, parse_usage=False, _depth=_depth + 1)
        _merge_rejections(acc, sub_acc)
        if sub_acc.get("parse_error") and not acc.get("parse_error"):
            acc["parse_error"] = sub_acc["parse_error"]
        if sub_acc.get("malformed_verdict") and not acc.get("malformed_verdict"):
            acc["malformed_verdict"] = sub_acc["malformed_verdict"]
    envelope_agent_texts = parser.node_codex_agent_texts.get(id(obj), [])
    envelope_agent_ids = {id(s) for s in envelope_agent_texts}
    for agent_txt in envelope_agent_texts:
        acc["saw_agent_message"] = True
        msg_acc: dict[str, Any] = {"reject": None, "approve": None, "parse_error": None, "malformed_verdict": None}
        _inspect_text_stream(agent_txt, msg_acc, parse_usage=False, _depth=_depth + 1)
        _merge_rejections(acc, msg_acc)
        if msg_acc.get("parse_error") and not acc.get("parse_error"):
            acc["parse_error"] = msg_acc["parse_error"]
        if msg_acc.get("malformed_verdict") and not acc.get("malformed_verdict"):
            acc["malformed_verdict"] = msg_acc["malformed_verdict"]
        acc["last_agent_message_approve"] = msg_acc.get("approve")
    for agent_txt in parser.codex_agent_texts:
        if id(agent_txt) in envelope_agent_ids:
            continue
        sub_acc2: dict[str, Any] = {"reject": None, "approve": None, "parse_error": None, "malformed_verdict": None}
        _inspect_text_stream(agent_txt, sub_acc2, parse_usage=False, _depth=_depth + 1)
        _merge_rejections(acc, sub_acc2)
        if sub_acc2.get("parse_error") and not acc.get("parse_error"):
            acc["parse_error"] = sub_acc2["parse_error"]
        if sub_acc2.get("malformed_verdict") and not acc.get("malformed_verdict"):
            acc["malformed_verdict"] = sub_acc2["malformed_verdict"]
    return True


class _StreamJsonScanner:
    """Unified streaming extractor for single-line, multi-line, prefixed, and separated JSON objects plus plain-text fallback."""

    MAX_OBJ_CHARS = 4 * 1024 * 1024

    def __init__(self, acc: dict[str, Any], *, parse_usage: bool = True, _depth: int = 0, _failed_queue: list[str] | None = None) -> None:
        self.acc = acc
        self.parse_usage = parse_usage
        self._depth = _depth
        self._failed_queue = _failed_queue
        self._buf: list[str] = []
        self._buf_len = 0
        self._depth_braces = 0
        self._in_str = False
        self._escape = False

    def _reset_buf(self) -> str:
        raw = "".join(self._buf)
        self._buf.clear()
        self._buf_len = 0
        self._depth_braces = 0
        self._in_str = False
        self._escape = False
        return raw

    def _rescan_raw(self, initial_raw: str, *, check_malformed: bool = True) -> None:
        pending_raws = [initial_raw]
        while pending_raws:
            raw = pending_raws.pop(0)
            if check_malformed and (_VERDICT_KEY_HINT_RE.search(raw) or (self.parse_usage and "{" in raw)):
                self.acc["parse_error"] = self.acc.get("parse_error") or "incomplete or malformed JSON payload"
            lines = raw.splitlines()
            if not lines:
                continue
            if len(lines) > 1:
                # Iteratively drop malformed line 0 and rescan remaining lines without stack recursion
                if not _VERDICT_KEY_HINT_RE.search(lines[0]):
                    _scan_plain_text_line(lines[0], self.acc)
                sub_scanner = _StreamJsonScanner(self.acc, parse_usage=self.parse_usage, _depth=self._depth, _failed_queue=pending_raws)
                for ln in lines[1:]:
                    sub_scanner.feed_line(ln)
                if sub_scanner._buf:
                    pending_raws.append(sub_scanner._reset_buf())
                continue
            if not (check_malformed and _VERDICT_KEY_HINT_RE.search(raw)):
                _scan_plain_text_line(lines[0], self.acc)

    def _flush_as_plain(self, *, check_malformed: bool = True) -> None:
        if not self._buf:
            return
        raw = self._reset_buf()
        if self._failed_queue is not None:
            self._failed_queue.append(raw)
        else:
            self._rescan_raw(raw, check_malformed=check_malformed)

    def feed_line(self, line: str) -> None:
        if self._depth_braces > 0 and self._in_str:
            self._flush_as_plain(check_malformed=True)
        pos = 0
        n = len(line)
        while pos < n:
            if self._depth_braces == 0:
                brace = line.find("{", pos)
                if brace == -1:
                    _scan_plain_text_line(line[pos:], self.acc)
                    return
                if brace > pos:
                    _scan_plain_text_line(line[pos:brace], self.acc)
                pos = brace
            start_pos = pos
            while pos < n:
                ch = line[pos]
                pos += 1
                if self._in_str:
                    if self._escape:
                        self._escape = False
                    elif ch == "\\":
                        self._escape = True
                    elif ch == '"':
                        self._in_str = False
                else:
                    if ch == '"':
                        self._in_str = True
                    elif ch == "{":
                        self._depth_braces += 1
                    elif ch == "}":
                        self._depth_braces -= 1
                        if self._depth_braces == 0:
                            break
            seg = line[start_pos:pos]
            self._buf.append(seg)
            self._buf_len += len(seg)
            if self._buf_len > self.MAX_OBJ_CHARS:
                self._reset_buf()
                self.acc["parse_error"] = self.acc.get("parse_error") or f"oversized JSON object (>{self.MAX_OBJ_CHARS} chars)"
                return
            if self._depth_braces == 0:
                candidate = self._reset_buf()
                ok = _parse_json_object(candidate, self.acc, parse_usage=self.parse_usage, _depth=self._depth)
                if not ok:
                    if "\n" in candidate:
                        if self._failed_queue is not None:
                            self._failed_queue.append(candidate)
                        else:
                            self._rescan_raw(candidate, check_malformed=False)
                    elif not self.acc.get("parse_error"):
                        _scan_plain_text_line(candidate, self.acc)
        if self._depth_braces > 0:
            self._buf.append("\n")
            self._buf_len += 1

    def finish(self) -> None:
        self._flush_as_plain(check_malformed=True)
        if not self.acc.get("approve") and self.acc.get("_bare_approve"):
            self.acc["approve"] = self.acc["_bare_approve"]
        self.acc.pop("_bare_approve", None)
        self.acc.pop("_section_is_subordinate", None)


def _inspect_text_stream(text: str, acc: dict[str, Any], *, parse_usage: bool = False, _depth: int = 0) -> None:
    if not text or _depth > 3:
        return
    scanner = _StreamJsonScanner(acc, parse_usage=parse_usage, _depth=_depth)
    for ln in text.splitlines():
        scanner.feed_line(ln)
    scanner.finish()


def _extract_usage(stdout: str) -> tuple[int, float]:
    """Parse token/cost usage from worker JSON or `codex exec --json` JSONL events."""
    total_tokens, total_cost = 0, 0.0
    for line in stdout.splitlines():
        s = line.strip()
        if not (s.startswith("{") and s.endswith("}")):
            continue
        try:
            obj = json.loads(s)
        except (ValueError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else obj
        t = usage.get("tokens") or usage.get("total_tokens")
        if t is None and ("input_tokens" in usage or "output_tokens" in usage):
            inp, out = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
            if isinstance(inp, int) and isinstance(out, int):
                t = inp + out
        c = usage.get("cost_usd", 0.0)
        if isinstance(t, int) and not isinstance(t, bool) and t > 0:
            total_tokens += t
        if isinstance(c, (int, float)) and not isinstance(c, bool) and c > 0:
            total_cost += float(c)
    return total_tokens, total_cost


def _evaluate_review_verdict(stdout: str, stderr: str) -> tuple[bool, str]:
    """Fail-closed review verdict parser supporting plain text, multi-line JSON, nested keys, and duplicate keys across both streams."""
    acc: dict[str, Any] = {"reject": None, "approve": None, "parse_error": None}
    try:
        _inspect_text_stream(stdout or "", acc, parse_usage=False)
        _inspect_text_stream(stderr or "", acc, parse_usage=False)
    except (ValueError, RecursionError) as exc:
        return False, f"malformed JSON verdict payload: {type(exc).__name__}: {exc}"
    if acc.get("parse_error"):
        return False, str(acc["parse_error"])
    if acc["reject"] or acc.get("turn_error"):
        return False, str(acc["reject"] or acc["turn_error"])
    eff_approve = acc.get("last_agent_message_approve") if acc.get("saw_agent_message") else acc.get("approve")
    if eff_approve:
        return True, str(eff_approve)
    return False, "missing affirmative verdict (expected PASS/APPROVED/LGTM)"
