"""Shared serialization, fingerprints and numeric validation."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def cmd_fingerprint(cmd: str | list[str] | None) -> str:
    if cmd is None:
        return "NONE"
    if isinstance(cmd, str):
        payload = json.dumps({"kind": "shell", "cmd": cmd}, ensure_ascii=False)
    else:
        payload = json.dumps({"kind": "argv", "cmd": list(cmd)}, ensure_ascii=False)
    return sha256_text(payload)


def build_input_sha(commit_sha: str, stdout_sha256: str | None) -> str:
    """Bind the build cache to both the checked-out tree and the design/baseline output."""
    if stdout_sha256 is None:
        return commit_sha
    return hashlib.sha256(json.dumps([commit_sha, stdout_sha256]).encode()).hexdigest()


def is_finite_num(v: Any) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(float(v))
    except OverflowError:
        return False


def validate_limits(
    mw: Any, st: Any, mt: Any, mc: Any, iterations: Any = 0
) -> str | None:
    if mw is not None and (not is_finite_num(mw) or float(mw) <= 0):
        return f"max_wall_seconds must be a finite positive number (got {mw!r})"
    if st is not None and (not is_finite_num(st) or float(st) <= 0):
        return f"step_timeout_seconds must be a finite positive number (got {st!r})"
    if mt is not None and (isinstance(mt, bool) or not isinstance(mt, int) or mt < 0 or mt > SQLITE_MAX_INT):
        return f"max_tokens must be an integer in [0, {SQLITE_MAX_INT}] (got {mt!r})"
    if mc is not None and (not is_finite_num(mc) or float(mc) < 0):
        return f"max_cost_usd must be a finite non-negative number (got {mc!r})"
    if type(iterations) is not int or iterations < 0:
        return f"max_iterations must be a non-negative integer (got {iterations!r})"
    return None


SQLITE_MAX_INT = (1 << 63) - 1


def clamp_sqlite_int(val: int) -> int:
    if val > SQLITE_MAX_INT:
        return SQLITE_MAX_INT
    if val < -SQLITE_MAX_INT - 1:
        return -SQLITE_MAX_INT - 1
    return val


def fmt_int(val: int) -> str:
    if abs(val) > SQLITE_MAX_INT:
        return f">{SQLITE_MAX_INT} ({val.bit_length()}-bit)"
    return str(val)


def encode_os_str(val: str) -> str:
    return base64.b64encode(val.encode("utf-8", "surrogateescape")).decode("ascii")


def decode_os_str(b64: str) -> str:
    return base64.b64decode(b64).decode("utf-8", "surrogateescape")


def safe_utf8_text(val: str) -> str:
    try:
        val.encode("utf-8")
        return val
    except UnicodeEncodeError:
        return val.encode("utf-8", "backslashreplace").decode("utf-8")


def reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON numeric constant: {token!r}")


def parse_strict_finite_float(s: str) -> float:
    val = float(s)
    if not math.isfinite(val):
        raise ValueError(f"non-finite JSON float: {s!r}")
    return val


def strict_json_loads(raw: str, *, parse_float=parse_strict_finite_float) -> Any:
    def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"duplicate JSON key: {k!r}")
            out[k] = v
        return out
    return json.loads(
        raw,
        object_pairs_hook=_no_dup_pairs,
        parse_float=parse_float,
        parse_constant=reject_json_constant,
    )


def sanitize_json_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return safe_utf8_text(obj)
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"non-finite float in JSON payload: {obj}")
    if isinstance(obj, int) and not isinstance(obj, bool) and abs(obj).bit_length() > 10000:
        return fmt_int(obj)
    if isinstance(obj, dict):
        return {safe_utf8_text(str(k)): sanitize_json_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_json_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_json_obj(v) for v in obj]
    return obj


def safe_json_dumps(obj: Any) -> str:
    return json.dumps(sanitize_json_obj(obj), ensure_ascii=False, allow_nan=False)


def encode_paths_json(paths: set[str]) -> list[str]:
    out_list: list[str] = []
    for rel in sorted(paths):
        try:
            rel.encode("utf-8")
            out_list.append("raw:" + rel)
        except UnicodeEncodeError:
            out_list.append("b64:" + base64.b64encode(rel.encode("utf-8", "surrogateescape")).decode("ascii"))
    return out_list


def decode_paths_json(items: list[str] | None) -> set[str]:
    res_set: set[str] = set()
    for item in items or ():
        if not isinstance(item, str):
            continue
        if item.startswith("raw:"):
            res_set.add(item[4:])
        elif item.startswith("b64:"):
            res_set.add(base64.b64decode(item[4:]).decode("utf-8", "surrogateescape"))
        else:
            res_set.add(item)
    return res_set


def read_private_file(path: str | Path) -> bytes:
    """Check the descriptor used for reading, including special permission bits."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(Path(path).expanduser(), flags), "rb") as source:
        mode = os.fstat(source.fileno()).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise ValueError("credential must be a regular file with mode 0600")
        return source.read()
