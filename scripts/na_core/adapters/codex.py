"""Codex exec arguments and JSONL evidence."""
from __future__ import annotations

import os
import platform
import sys
from pathlib import Path
import re
import shlex
import shutil

from ..util import strict_json_loads
from .base import AgentAdapter, Command, Event, InvocationPlan, StreamEvidence, _clean_token

DEFAULT_CODEX_MODEL = "gpt-6.3-astra"
CODEX_TIER_MAP = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "extra_high": "xhigh",
    "max": "xhigh",
}
_SHELL_META = frozenset(";&|`$<>()\n\r")


_EVENT_TYPES = {"thread.started", "session.started", "turn.completed", "response.completed"}


def _codex_argv(cmd: str | list[str] | None) -> list[str] | None:
    if isinstance(cmd, str):
        if any(ch in _SHELL_META for ch in cmd):
            return None
        try:
            argv = shlex.split(cmd)
        except ValueError:
            return None
    else:
        argv = list(cmd or [])
    if len(argv) < 3 or os.path.basename(argv[0]).lower() not in {"codex", "codex.exe", "codex.cmd"}:
        return None
    args = argv[1:argv.index("--") if "--" in argv else None]
    if "exec" not in args or "--json" not in args:
        return None
    return argv


def _configured_model() -> str | None:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        raw = (home / "config.toml").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        import tomllib
    except ImportError:
        for line in raw.splitlines():
            if line.lstrip().startswith("["):
                break
            match = re.fullmatch(r"""\s*model\s*=\s*(["'])([\w./:-]+)\1\s*(?:#.*)?""", line)
            if match:
                return _clean_token(match[2])
        return None
    return _clean_token(tomllib.loads(raw).get("model"))


def _command_model(argv: list[str]) -> str | None:
    args = iter(argv[1:])
    override = None
    for arg in args:
        if arg == "--":
            break
        key, sep, value = arg.partition("=")
        if key in ("-m", "--model"):
            return _clean_token(value if sep else next(args, None))
        if key in ("-c", "--config"):
            config = value if sep else next(args, "")
            name, _, setting = config.partition("=")
            if name.strip() == "model":
                override = _clean_token(setting)
        elif arg in ("-C", "--cd", "-s", "--sandbox", "-p", "--profile", "-o", "--output-last-message"):
            next(args, None)
    return override or _configured_model()


def _unwrap_npm_codex_elf(candidate: str) -> str:
    """Resolve npm @openai/codex/bin/codex.js wrapper to its native Linux ELF binary for memfd pinning."""
    if sys.platform != "linux":
        return candidate
    try:
        real = Path(candidate).resolve(strict=True)
    except OSError:
        return candidate
    if real.name != "codex.js" or real.parent.name != "bin":
        return candidate
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    if not arch:
        return candidate
    pkg_dir = real.parent.parent / "node_modules" / f"@openai" / f"codex-linux-{arch}" / "vendor"
    for native in sorted(pkg_dir.glob("*/bin/codex")):
        if native.is_file() and os.access(native, os.X_OK):
            return str(native)
    return candidate


def resolve_codex_bin(explicit: str | None = None) -> str:
    if explicit:
        return _unwrap_npm_codex_elf(explicit)
    found = shutil.which("codex")
    if found:
        return _unwrap_npm_codex_elf(found)
    local_bin = Path.home() / ".local" / "bin" / "codex"
    if local_bin.is_file():
        return _unwrap_npm_codex_elf(str(local_bin))
    return "codex"


class CodexAdapter(AgentAdapter):
    name = "codex"
    capabilities = frozenset({"argv", "jsonl", "session", "model", "usage"})
    provenance = "cli_json"

    recognize = staticmethod(_codex_argv)
    command_model = staticmethod(_command_model)

    def plan(self, cmd: Command, env=None) -> InvocationPlan:
        argv = self.recognize(cmd) if isinstance(cmd, str) else list(cmd)
        if not argv:
            raise ValueError("expected direct Codex JSON invocation")
        return InvocationPlan(argv, dict(env or {}))

    @staticmethod
    def build_command(
        prompt: str,
        workdir: Path,
        tier: str = "high",
        sandbox: str = "workspace-write",
        model: str = DEFAULT_CODEX_MODEL,
        codex_bin: str | None = None,
    ) -> list[str]:
        """Build zero-API-key `codex exec` argv verified against codex-cli 0.177.x."""
        effort = CODEX_TIER_MAP.get(tier.lower(), "high")
        cmd = [
            resolve_codex_bin(codex_bin),
            "exec",
            "-m",
            model,
            "-c",
            f"model_reasoning_effort={effort}",
            "-C",
            str(workdir),
        ]
        if sandbox == "workspace-write":
            cmd.extend(["--ephemeral", "--approve-for-me"])
        else:
            cmd.extend(["-s", sandbox, "--ephemeral", "-c", 'approval_policy="never"'])
        cmd.extend(["--json", prompt])
        return cmd

    @staticmethod
    def is_event(obj) -> bool:
        kind = obj.get("type")
        return isinstance(kind, str) and (
            kind.startswith(("item.", "thread.", "session.", "turn.", "response."))
            or kind in ("agent_message", "reasoning", "command_execution", "file_change",
                        "mcp_tool_call", "web_search", "error")
            or kind.endswith((".failed", ".aborted", ".cancelled", ".error"))
        )

    def decode_event(self, obj) -> Event:
        kind = obj.get("type")
        if not isinstance(kind, str):
            return Event()
        if kind == "error":
            msg = obj.get("message")
            if isinstance(msg, str) and msg.lstrip().startswith((
                "Reconnecting...",
                "Falling back from WebSockets to HTTPS transport.",
                "Codex could not update marketplace ",
            )):
                return Event(assistant_stream=True, diagnostic=True)
            return Event(assistant_stream=True, diagnostic=True, error=f"Codex stream error event {kind}")
        if kind.endswith((".failed", ".aborted", ".cancelled", ".error")):
            return Event(assistant_stream=True, diagnostic=True, error=f"Codex stream error event {kind}")
        if kind == "agent_message":
            return Event(assistant_stream=True, diagnostic=True, subordinate_text=obj.get("text"))
        item = obj.get("item")
        if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
            return Event(text if isinstance(text, str) else "", assistant_stream=True)
        return Event(assistant_stream=True, diagnostic=True)

    def stream_evidence(self, text: str) -> StreamEvidence:
        """Validate the entire JSONL stream before interpreting any provenance or verdict."""
        if not text or "\ufffd" in text:
            return StreamEvidence(valid=False)
        sessions = set()
        model = None
        try:
            for line in text.removesuffix("\n").split("\n"):
                obj = strict_json_loads(line)
                if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
                    return StreamEvidence(valid=False)
                kind = obj["type"]
                if kind not in _EVENT_TYPES | {"turn.started", "item.started", "item.updated", "item.completed"}:
                    return StreamEvidence(valid=False)
                if kind in _EVENT_TYPES:
                    model = _clean_token(obj.get("model")) or model
                if kind.startswith("item."):
                    item = obj.get("item")
                    if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                        return StreamEvidence(valid=False)
                    if item["type"] == "agent_message" and not isinstance(item.get("text"), str):
                        return StreamEvidence(valid=False)
                if kind in {"thread.started", "session.started"}:
                    session = _clean_token(obj.get("thread_id") or obj.get("session_id"))
                    if not session or sessions:
                        return StreamEvidence(valid=False)
                    sessions.add(session)
                if any(key in obj and obj[key] not in sessions for key in ("session_id", "thread_id")):
                    return StreamEvidence(valid=False)
        except (ValueError, TypeError, RecursionError):
            return StreamEvidence(valid=False)
        return StreamEvidence(model, next(iter(sessions), None), bool(sessions))
