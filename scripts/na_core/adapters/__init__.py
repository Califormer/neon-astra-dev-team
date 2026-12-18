"""Built-in providers. Selection confers no execution privileges."""
from .base import AgentAdapter, Command
from .codex import CodexAdapter
from .shell import ShellAdapter

CODEX = CodexAdapter()
SHELL = ShellAdapter()


def for_command(cmd: Command | None) -> AgentAdapter:
    return CODEX if CODEX.recognize(cmd) else SHELL


def for_event(obj: dict) -> AgentAdapter:
    # Shell wrappers may relay provider JSONL, without acquiring direct CLI trust.
    return CODEX if CODEX.is_event(obj) else SHELL
