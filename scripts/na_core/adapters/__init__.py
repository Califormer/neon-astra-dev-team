"""Built-in providers. Selection confers no execution privileges."""
from .base import AgentAdapter, Command
from .codex import CodexAdapter
from .claude_code import ClaudeCodeAdapter
from .gemini_cli import GeminiCliAdapter
from .shell import ShellAdapter

CODEX = CodexAdapter()
SHELL = ShellAdapter()
CLAUDE = ClaudeCodeAdapter()
GEMINI = GeminiCliAdapter()
REGISTRY = {a.name: a for a in (CODEX, CLAUDE, GEMINI, SHELL)}


def for_command(cmd: Command | None) -> AgentAdapter:
    if isinstance(cmd, list) and cmd and cmd[0] in ("claude", "gemini") and "--output-format" in cmd:
        return REGISTRY[cmd[0]]
    return CODEX if CODEX.recognize(cmd) else SHELL


def for_event(obj: dict) -> AgentAdapter:
    # Shell wrappers may relay provider JSONL, without acquiring direct CLI trust.
    return CODEX if CODEX.is_event(obj) else SHELL
