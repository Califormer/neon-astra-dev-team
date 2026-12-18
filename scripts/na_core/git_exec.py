"""Git invocation policy shared by the runner and standalone tools."""


def git_command(*args: str) -> list[str]:
    return ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args]
