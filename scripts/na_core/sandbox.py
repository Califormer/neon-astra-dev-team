"""Explicit execution capabilities. Only isolated verification profiles promise offline tools."""
from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ExecutionPolicy:
    kind: str
    binary_sha256: str | None = None
    shim: tuple[str, ...] = ()
    deadline: float | None = None
    protected: tuple[Path, ...] = ()
    landlock: bool = False


@dataclass(frozen=True)
class Capabilities:
    platform: str
    uid: str
    mounts: str
    network: str
    process_group: bool = True


@contextmanager
def pinned_executable(path, expected):
    """Bind native Linux execution to the hash of a sealed snapshot, even across in-place writes."""
    if sys.platform != "linux" or not hasattr(os, "memfd_create"):
        raise OSError("native executable pinning requires Linux memfd and procfs")
    with ExitStack() as stack:
        src = stack.enter_context(os.fdopen(os.open(os.path.realpath(path), os.O_RDONLY | os.O_CLOEXEC), "rb"))
        mode = os.fstat(src.fileno()).st_mode
        if not stat.S_ISREG(mode) or not mode & 0o111:
            raise OSError("invalid executable")
        real_path = os.path.realpath(path)
        sibling_helpers = any(Path(real_path).parent.glob("codex-*"))
        if sibling_helpers:
            if hashlib.file_digest(src, "sha256").hexdigest() != expected:
                raise OSError("executable changed after resolution")
            logging.getLogger(__name__).info("verified executable with sibling helpers in-place")
            yield real_path, ()
            return
        script = src.peek(2).startswith(b"#!")
        fd = os.memfd_create("codex", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        stack.callback(os.close, fd)
        with os.fdopen(fd, "wb", closefd=False) as dest:
            shutil.copyfileobj(src, dest)
        os.fchmod(fd, 0o500)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW |
                    fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        name = f"/proc/self/fd/{fd}"
        with open(name, "rb") as binary:
            if hashlib.file_digest(binary, "sha256").hexdigest() != expected:
                raise OSError("executable changed after resolution")
        if script:
            logging.getLogger(__name__).info("launcher script interpreter and dependencies are not pinned")
        yield name, (fd,)


class SandboxBackend:
    capabilities: Capabilities

    verification_kind = "verification_cmd"

    def route(self, *, verification: bool, inference: bool):
        if verification and self.verification_kind == "verification_cmd":
            return self, self.verification_kind
        if inference:
            return self if self.capabilities.uid == "separate" else None, "agent_inference"
        if self.capabilities.uid == "separate":
            raise RuntimeError("dedicated account requires direct Codex inference")
        return None, "local_cmd"

    def share_receipt(self, fd: int) -> None:
        """Same-user stages can already read the private receipt."""

    def spawn(self, argv, env, cwd, policy: ExecutionPolicy):
        if self.capabilities.platform == "linux" and sys.platform != "linux":
            raise OSError("sandbox requires Linux")
        if policy.kind not in ("agent_inference", "verification_cmd", "local_cmd"):
            raise ValueError("unknown execution policy")
        with ExitStack() as resources:
            command, child_env, options = self.prepare(list(argv), env, Path(cwd), policy, resources)
            if policy.landlock:
                from .review_isolation import make_landlock_preexec
                scratch = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="na-review-")))
                rw_paths = [scratch, os.devnull]
                if "user" in options:
                    os.chown(scratch, options["user"], options["group"])
                if policy.kind == "agent_inference":
                    codex_home = Path(child_env.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
                    if codex_home.is_dir() and not codex_home.resolve().is_relative_to(Path(cwd).resolve()):
                        rw_paths.append(codex_home)
                else:
                    home = scratch / "codex"
                    home.mkdir()
                    if "user" in options:
                        os.chown(home, options["user"], options["group"])
                    child_env["CODEX_HOME"] = str(home)
                child_env.update(TMPDIR=str(scratch), GIT_OPTIONAL_LOCKS="0")
                options["preexec_fn"] = make_landlock_preexec(rw_paths)
            if policy.deadline is not None and time.monotonic() >= policy.deadline:
                raise TimeoutError("execution deadline exhausted")
            proc = subprocess.Popen([*policy.shim, *command], cwd=cwd, env=child_env,
                                    start_new_session=True, close_fds=True, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
            proc.sandbox_resources = resources.pop_all()
            return proc


class LocalWorktreeBackend(SandboxBackend):
    verification_kind = "local_cmd"
    capabilities = Capabilities("posix", "same", "host", "host")

    def prepare(self, argv, env, cwd, policy, resources):
        if policy.kind == "verification_cmd":
            raise OSError("local worktrees cannot guarantee offline verification")
        if policy.kind == "agent_inference":
            logging.getLogger(__name__).info("same-UID model transport, tool isolation delegated to Codex")
        options = {}
        if policy.binary_sha256:
            argv[0], options["pass_fds"] = resources.enter_context(pinned_executable(argv[0], policy.binary_sha256))
        return argv, env, options


def _export(cwd, resources, policy):
    """Export regular tracked files only. No host worktree, Git administration or sockets mounted."""
    from .git_cas import _git_full_bytes

    root = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="na-verify-")))
    denied = {p.resolve() for p in policy.protected}
    for raw in _git_full_bytes(cwd, ["ls-files", "-z"], fail_on_stderr=True).split(b"\0"):
        if not raw:
            continue
        rel = Path(os.fsdecode(raw))
        path = cwd / rel
        if (rel.is_absolute() or ".." in rel.parts or path.resolve() != path or
                not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_nlink != 1):
            raise OSError("unsafe verification input")
        if (path in denied or any(part in {".git", ".neon-astra", ".ssh", ".aws", ".codex", ".netrc"}
                                  or part.startswith(".env") for part in rel.parts)
                or rel.suffix in {".pem", ".key"}):
            continue
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
        dest.chmod(0o555 if os.access(path, os.X_OK) else 0o444)
    return root


def _tool(name):
    path = shutil.which(name, path="/usr/bin:/bin:/usr/local/bin")
    if not path:
        raise OSError(f"{name} unavailable")
    return path


def bubblewrap_command():
    cmd = [_tool("bwrap"), "--die-with-parent", "--unshare-all", "--unshare-net", "--cap-drop", "ALL",
           "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for path in ("/usr", "/lib", "/lib64", "/bin"):
        if Path(path).exists():
            cmd.extend(["--ro-bind", path, path])
    return cmd


class BubblewrapBackend(SandboxBackend):
    capabilities = Capabilities("linux", "same", "snapshot", "offline")

    def prepare(self, argv, env, cwd, policy, resources):
        if policy.kind != "verification_cmd" or policy.binary_sha256:
            raise OSError("isolated verification only")
        cmd = bubblewrap_command()
        root = _export(cwd, resources, policy)
        cmd.extend(["--ro-bind", str(root), "/work", "--chdir", "/work", "--"])
        return cmd + argv, {"PATH": "/usr/bin:/bin", "HOME": "/tmp"}, {}


def _remove_container(docker, name, env):
    result = subprocess.run([docker, "rm", "-f", name], env=env, capture_output=True, timeout=10)
    if result.returncode and b"No such container" not in result.stderr:
        raise RuntimeError("container cleanup failed")


class DockerBackend(SandboxBackend):
    capabilities = Capabilities("linux", "unprivileged", "snapshot", "offline")

    def __init__(self, image):
        if not image or image.startswith("-"):
            raise ValueError("explicit local Docker image required")
        self.image = image

    def prepare(self, argv, env, cwd, policy, resources):
        if policy.kind != "verification_cmd" or policy.binary_sha256:
            raise OSError("isolated verification only")
        docker = _tool("docker")
        root = _export(cwd, resources, policy)
        root.chmod(0o755)
        name = "na-" + uuid.uuid4().hex
        clean = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
        resources.callback(_remove_container, docker, name, clean)
        cmd = [docker, "run", "--pull=never", "--name", name, "--rm", "--init", "--network=none",
               "--user=65534:65534", "--cap-drop=ALL", "--security-opt=no-new-privileges",
               "--read-only", "--tmpfs=/tmp", "-v", f"{root}:/work:ro", "-w", "/work", self.image]
        return cmd + argv, clean, {}


class OsUserBackend(BubblewrapBackend):
    capabilities = Capabilities("linux", "separate", "snapshot for verification", "offline for verification")

    def share_receipt(self, fd: int) -> None:
        os.fchown(fd, -1, self.account.pw_gid)
        os.fchmod(fd, 0o640)

    def __init__(self, user):
        self.account = self.lookup_account(user)

    @staticmethod
    def lookup_account(user):
        try:
            account = pwd.getpwnam(user)
        except KeyError as exc:
            raise ValueError("unknown sandbox account") from exc
        if os.geteuid() != 0 or account.pw_uid == 0 or account.pw_gid == 0:
            raise PermissionError("requires privileged supervisor and dedicated unprivileged account")
        return account

    def prepare(self, argv, env, cwd, policy, resources):
        user = self.account
        options = dict(user=user.pw_uid, group=user.pw_gid, extra_groups=[])
        if policy.kind == "verification_cmd":
            cmd, clean, _ = super().prepare(argv, env, cwd, policy, resources)
            os.chown(cmd[cmd.index("/work") - 1], user.pw_uid, user.pw_gid)
            return cmd, clean, options
        if policy.kind != "agent_inference":
            raise OSError("dedicated account requires explicit inference or verification policy")
        cmd, _, pin = LocalWorktreeBackend().prepare(argv, env, cwd, policy, resources)
        for fd in pin.get("pass_fds", ()):
            os.fchown(fd, user.pw_uid, user.pw_gid)
        clean = {"PATH": "/usr/bin:/bin", "HOME": user.pw_dir, "USER": user.pw_name}
        if env.get("NA_STAGE") == "REVIEW":
            for key in ("NA_STAGE", "NA_RUN_ID", "NA_BASE_SHA", "NA_CANDIDATE_SHA", "NA_VERIFICATION_EVIDENCE_PATH"):
                clean[key] = env[key]
        return cmd, clean, options | pin


def configure_backend(name, image, user):
    if name == "local":
        return LocalWorktreeBackend()
    if name == "bubblewrap":
        return BubblewrapBackend()
    if name == "docker":
        return DockerBackend(image)
    if name == "os-user" and user:
        return OsUserBackend(user)
    raise ValueError("invalid sandbox backend or missing dedicated account")
