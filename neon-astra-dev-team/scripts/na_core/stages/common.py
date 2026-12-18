from __future__ import annotations

import hashlib
import json
from typing import Any

from ..util import cmd_fingerprint

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_CIRCUIT_BREAKER = 3
EXIT_MERGE_CONFLICT = 4
EXIT_ROLLED_BACK = 5

RESERVED_MODULES = {"_integrate", "integrate", "_design", "design", "_clarify"}


def _normalize_modules(modules: list[str]) -> list[tuple[str, str]]:
    """Validate unique UTF-8 module names and normalized slugs; reject collisions and reserved names."""
    seen_raw: set[str] = set()
    seen_slug: set[str] = set()
    out: list[tuple[str, str]] = []
    for mod in modules:
        raw = mod.strip()
        if not raw:
            raise ValueError("module name must be non-empty")
        if "\x00" in raw:
            raise ValueError(f"module name must not contain NUL bytes: {mod!r}")
        try:
            raw.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(f"module name must be valid UTF-8: {mod!r}") from None
        slug = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in raw).strip("-")
        if not slug or slug.lower() in RESERVED_MODULES:
            raise ValueError(f"invalid or reserved module name: {mod!r}")
        if len(slug.encode("utf-8")) > 64 or len(raw.encode("utf-8")) > 128:
            raise ValueError(f"module name too long for safe worktree/branch paths: {mod!r}")
        if raw in seen_raw or slug.lower() in seen_slug:
            raise ValueError(f"duplicate or colliding module name after normalization: {mod!r} -> {slug!r}")
        seen_raw.add(raw)
        seen_slug.add(slug.lower())
        out.append((raw, slug))
    return out


def _has_cmd(cmd: str | list[str] | None) -> bool:
    if cmd is None:
        return False
    if isinstance(cmd, str):
        return bool(cmd.strip())
    return any(isinstance(x, str) and bool(x.strip()) for x in cmd)


_Command = str | list[str] | None
_Result = tuple[int, dict[str, Any]]
_CANDIDATE_GATES = ("LINT", "TEST", "QA", "REVIEW")
_INTEGRATION_STAGES = ["INTEGRATE", *_CANDIDATE_GATES, "RELEASE"]


def _chain_fingerprint(primary: _Command, fallback: _Command) -> str:
    if fallback is None:
        return cmd_fingerprint(primary)
    return hashlib.sha256(json.dumps([primary, fallback]).encode()).hexdigest()
