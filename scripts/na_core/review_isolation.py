"""REVIEW filesystem checks and Linux Landlock write restrictions."""
import ctypes
import os
from pathlib import Path
import shlex
import stat
import sys


def capture_worktree_metadata(cwd: Path):
    snapshot = {}

    def visit(path, recurse=True):
        info = path.lstat()
        snapshot[path] = (info.st_mode, info.st_size, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
        if recurse and stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                visit(child)

    visit(cwd, False)
    dot = cwd / ".git"
    for path in cwd.iterdir():
        if path != dot:
            visit(path)
    git = common = dot
    if dot.is_file():
        visit(dot)
        git = cwd / os.fsdecode(dot.read_bytes().removeprefix(b"gitdir: ").rstrip(b"\n"))
        common = git
        if (git / "commondir").exists():
            visit(git / "commondir")
            common = git / os.fsdecode((git / "commondir").read_bytes().rstrip(b"\n"))
    for path in {git / "HEAD", git / "refs", common / "HEAD", common / "refs", common / "packed-refs"}:
        if path.exists() or path.is_symlink():
            visit(path)
    return snapshot


def verify_worktree_metadata(cwd: Path, before) -> bool:
    """True only if the entire snapshot is still readable and unchanged."""
    try:
        return before == capture_worktree_metadata(cwd)
    except OSError:
        return False


def _parse_tokens(cmd) -> list[str]:
    if not isinstance(cmd, str):
        return [str(tok) for tok in cmd]
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


def _is_full_access_config(expr: str) -> bool:
    if "=" not in expr:
        return False
    key, val = expr.split("=", 1)
    return key.strip().strip("\"'") == "sandbox_mode" and val.strip().strip("\"'") == "danger-full-access"


def detect_codex_sandbox_bypass(cmd) -> bool:
    tokens = _parse_tokens(cmd)
    for idx, tok in enumerate(tokens):
        nxt = tokens[idx + 1] if idx + 1 < len(tokens) else ""
        if tok in ("--dangerously-bypass-approvals-and-sandbox", "--yolo", "-sdanger-full-access"):
            return True
        if tok in ("-s", "--sandbox") and nxt.strip("\"'") == "danger-full-access":
            return True
        if tok.startswith("--sandbox=") and tok.split("=", 1)[1].strip("\"'") == "danger-full-access":
            return True
        if tok in ("-c", "--config") and _is_full_access_config(nxt):
            return True
        if tok.startswith("--config=") and _is_full_access_config(tok.split("=", 1)[1]):
            return True
    return False


_CREATE, _ADD, _RESTRICT = 444, 445, 446
_READ = (1 << 0) | (1 << 2) | (1 << 3)  # execute, read file, read directory
_FILE_WRITE = (1 << 1) | (1 << 14)  # write and truncate


class _PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int)]


def landlock_available() -> bool:
    if sys.platform != "linux" or os.uname().machine not in ("x86_64", "aarch64"):
        return False
    # ABI 3 added TRUNCATE. Earlier versions cannot protect file contents.
    return ctypes.CDLL(None).syscall(_CREATE, None, 0, 1) >= 3


def make_landlock_preexec(rw_paths):
    """Install a child-only ruleset. Metadata operations still need post-checks."""
    libc = ctypes.CDLL(None, use_errno=True)
    handled = ctypes.c_uint64((1 << 15) - 1)
    paths = [("/", _READ), *((os.fspath(p), handled.value) for p in rw_paths)]

    def check(result):
        if result < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        return result

    def restrict():
        rules = check(libc.syscall(_CREATE, ctypes.byref(handled), ctypes.sizeof(handled), 0))
        try:
            for path, rights in paths:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
                try:
                    if not stat.S_ISDIR(os.fstat(fd).st_mode):
                        rights = _FILE_WRITE
                    rule = _PathRule(rights, fd)
                    check(libc.syscall(_ADD, rules, 1, ctypes.byref(rule), 0))
                finally:
                    os.close(fd)
            check(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
            check(libc.syscall(_RESTRICT, rules, 0))
        finally:
            os.close(rules)

    return restrict
