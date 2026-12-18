"""Shell strings, literal argv and self-reported actor markers."""
import re

from .base import AgentAdapter, Command, Event, InvocationPlan, StreamEvidence, _clean_token

_MODEL_RE = re.compile(
    r"^\s*(?:ACTOR_MODEL|DEVELOPER_MODEL|REVIEWER_MODEL)\s*[:=]\s*([^\r\n]+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_SESSION_RE = re.compile(
    r"^\s*(?:ACTOR_SESSION_ID|DEVELOPER_SESSION_ID|REVIEWER_SESSION_ID)\s*[:=]\s*([^\r\n]+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


class ShellAdapter(AgentAdapter):
    name = "shell"
    capabilities = frozenset({"shell", "argv", "text", "json", "usage"})
    provenance = "self_report"

    def plan(self, cmd: Command, env=None) -> InvocationPlan:
        argv = ["/bin/sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        return InvocationPlan(argv, dict(env or {}))

    def decode_event(self, obj) -> Event:
        kind = obj.get("type")
        return Event(diagnostic=(
            kind in ("log", "tool", "tool_call", "tool_output", "tool_result", "debug", "stderr")
            or obj.get("role") in ("tool", "system", "user")
            or obj.get("stream") == "stderr"
            or any(key in obj for key in ("level", "logger", "severity"))
        ))

    def stream_evidence(self, stdout: str) -> StreamEvidence:
        models, sessions = _MODEL_RE.findall(stdout), _SESSION_RE.findall(stdout)
        return StreamEvidence(_clean_token(models[-1]) if models else None,
                              _clean_token(sessions[-1]) if sessions else None)
