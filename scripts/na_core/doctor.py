"""Bounded environment checks shared by diagnostics and workflow admission."""
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from . import git_cas, sandbox
from .git_exec import git_command


def _run(argv, **kwargs):
    return subprocess.run(argv, timeout=8, check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, **kwargs).stdout.strip()


def _probe(check, failure="FAIL"):
    try:
        return {"status": "PASS", "detail": check()}
    except (OSError, subprocess.SubprocessError, sqlite3.Error, ValueError) as exc:
        return {"status": failure, "detail": str(exc)}


def _wal():
    with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(Path(directory) / "probe.db")) as db:
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("SQLite WAL unavailable")
        db.execute("CREATE TABLE probe(value)")
        return sqlite3.sqlite_version


def prerequisites(repo):
    return {
        "python": {"status": "PASS" if sys.version_info >= (3, 11) else "FAIL", "detail": sys.version.split()[0]},
        "git": _probe(lambda: _run(["git", "--version"])),
        "worktree": _probe(lambda: _run(git_command("-C", str(repo), "worktree", "list", "--porcelain")) and "git worktree"),
        "sqlite_wal": _probe(_wal),
    }


def probe_sandbox(name, image=None, user=None):
    def check():
        if name == "docker":
            docker = sandbox._tool("docker")
            env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
            version = _run([docker, "version", "--format", "{{.Server.Version}}"], env=env)
            if not version:
                raise ValueError("Docker daemon unavailable")
            if image:
                _run([docker, "image", "inspect", "--format", "{{.Id}}", "--", image], env=env)
            return version
        options = {}
        if name == "os-user":
            account = sandbox.OsUserBackend.lookup_account(user)
            options = dict(user=account.pw_uid, group=account.pw_gid, extra_groups=[])
        _run([*sandbox.bubblewrap_command(), "--", "/bin/true"], **options)
        return "namespace execution succeeded"
    return _probe(check, "WARN")


def filesystem_type(path):
    path = Path(path).expanduser().resolve()
    if sys.platform == "darwin":
        mounts = []
        for line in _run(["/sbin/mount"]).splitlines():
            match = re.search(r" on (.+) \(([^, )]+)", line)
            if match and path.is_relative_to(match[1]):
                mounts.append((len(match[1]), match[2]))
        return max(mounts)[1]
    while not path.exists() and path != path.parent:
        path = path.parent
    kind = _run(["stat", "-f", "-c", "%T", str(path)])
    if kind.startswith(("fuse", "unknown")):
        return _run(["findmnt", "-n", "-o", "FSTYPE", "-T", str(path)])
    return kind


def storage(repo, common, db, anchor, allow=False):
    checks = {}
    for name, path in (("repo", repo), ("git_common_dir", common), ("db", db), ("anchor", anchor)):
        if path is None:
            continue
        result = _probe(lambda: filesystem_type(path), "UNKNOWN")
        if result["status"] == "PASS":
            kind = result["detail"].lower()
            if any(fs in kind for fs in ("nfs", "smb", "cifs", "sshfs", "afpfs", "9p", "ceph", "gluster", "davfs", "webdav", "lustre")):
                result["status"] = "WARN" if allow else "FAIL"
            elif kind.startswith(("fuse", "unknown", "osxfuse", "macfuse")):
                result["status"] = "UNKNOWN"
        checks[name] = result
    return checks


def diagnose(repo, db=None, anchor=None, image=None, allow=False):
    checks = prerequisites(repo)
    try:
        repo = git_cas._git_toplevel(repo)
        common = git_cas._git_common_dir(repo)
    except (OSError, RuntimeError) as exc:
        checks["git_common_dir"] = {"status": "UNKNOWN", "detail": str(exc)}
        common = None
    checks.update(storage(repo, common, db or repo / ".neon-astra/state.db", anchor, allow))
    for name in ("bubblewrap", "docker"):
        checks[name] = probe_sandbox(name, image)
    return {"ok": all(c["status"] != "FAIL" for c in checks.values()), "checks": checks}
