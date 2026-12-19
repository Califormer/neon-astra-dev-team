"""Bounded subprocess execution, streaming capture and process tree cleanup."""

from __future__ import annotations

import decimal
import hashlib
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .adapters import CODEX, SHELL
from .sandbox import ExecutionPolicy, LocalWorktreeBackend
from .guards import child_environment
from .util import SQLITE_MAX_INT
from .verdict_legacy import (
    _accumulate_tokens,
    _add_decimal_cost,
    _merge_rejections,
    _scan_plain_text_line,
    _StreamJsonScanner,
)


class _RunnerSignalInterrupt(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(f"received signal {signum}")
        self.signum = signum


class _ActiveProcRegistry:
    """Per-run active subprocess registry with run-wide cancellation so queued workers never start after SIGTERM."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._cancel_signum: int = getattr(signal, "SIGTERM", 15)
        self._procs: dict[int, tuple[subprocess.Popen[bytes], str, set[int]]] = {}

    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def cancel_signum(self) -> int:
        return self._cancel_signum

    def request_cancel(self, signum: int | None = None) -> None:
        if signum is not None:
            self._cancel_signum = signum
        self._cancelled.set()

    def add_if_active(self, pid: int, entry: tuple[subprocess.Popen[bytes], str, set[int]]) -> bool:
        with self._lock:
            if self._cancelled.is_set():
                return False
            self._procs[pid] = entry
            return True

    def remove(self, pid: int) -> None:
        with self._lock:
            self._procs.pop(pid, None)

    def kill_all(self, signum: int | None = None) -> None:
        with self._lock:
            if signum is not None:
                self._cancel_signum = signum
            self._cancelled.set()
            items = list(self._procs.values())
        for proc, proc_tag, pipe_inos in items:
            _collect_descendants_and_kill(proc, proc_tag, pipe_inos)
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass


_SUBREAPER_SHIM = (
    "import ctypes, os, signal, sys\n"
    "if ctypes.CDLL('libc.so.6').prctl(36, 1, 0, 0, 0): raise OSError('cannot enable child subreaper')\n"
    "pid = os.posix_spawnp(sys.argv[1], sys.argv[1:], os.environ, setsigdef=(signal.SIGPIPE, signal.SIGXFSZ))\n"
    "rc = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])\n"
    "while True:\n"
    "    try:\n"
    "        os.waitpid(-1, 0)\n"
    "    except ChildProcessError:\n"
    "        break\n"
    "sys.exit(rc)\n"
)
_SUBREAPER_CMD = [sys.executable, "-I", "-S", "-B", "-c", _SUBREAPER_SHIM]


def _scan_descendants(root_pid: int, proc_tag: str, pipe_inos: set[int]) -> set[int]:
    proc_root = Path("/proc")
    my_pid = os.getpid()
    my_uid = os.getuid()
    targets: set[int] = set()
    if not proc_root.is_dir():
        return targets
    children_map: dict[int, list[int]] = {}
    needle = f"_NA_PROC_TAG={proc_tag}\x00".encode("utf-8")
    pipe_targets = {f"pipe:[{ino}]" for ino in pipe_inos}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            if entry.stat().st_uid != my_uid:
                continue
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if len(fields) >= 2 and fields[1].isdigit():
                    ppid = int(fields[1])
                    children_map.setdefault(ppid, []).append(pid)
        except OSError:
            continue
        if pid == root_pid:
            continue
        try:
            if needle in (entry / "environ").read_bytes():
                targets.add(pid)
        except OSError:
            pass
        if pipe_targets:
            try:
                for fd_entry in (entry / "fd").iterdir():
                    try:
                        if os.readlink(fd_entry) in pipe_targets:
                            targets.add(pid)
                            break
                    except OSError:
                        pass
            except OSError:
                pass
    visited: set[int] = set()
    stack = [root_pid, *targets]
    while stack:
        cur = stack.pop()
        if cur in visited or cur == my_pid:
            continue
        visited.add(cur)
        if cur != root_pid:
            targets.add(cur)
        for child in children_map.get(cur, ()):
            if child not in visited and child != my_pid:
                stack.append(child)
    return targets


def _subreaper_children(root_pid: int) -> set[int]:
    """Detached grandchildren are reparented to the waiting Linux subreaper."""
    children = set()
    pending = [root_pid]
    while pending:
        pid = pending.pop()
        try:
            for task in Path(f"/proc/{pid}/task").iterdir():
                for child in (task / "children").read_text().split():
                    if int(child) not in children:
                        children.add(int(child))
                        pending.append(int(child))
        except (ProcessLookupError, FileNotFoundError):
            continue
    return children


def _collect_descendants_and_kill(proc: subprocess.Popen, proc_tag: str, pipe_inos: set[int]) -> None:
    """Kill all descendants BEFORE root_pid so PR_SET_CHILD_SUBREAPER prevents reparenting to PID 1."""
    root_pid = proc.pid
    subreaper = (proc.args[:len(_SUBREAPER_CMD)] == _SUBREAPER_CMD
                 and Path(f"/proc/{root_pid}/task/{root_pid}/children").exists())
    for _ in range(5):
        targets = _subreaper_children(root_pid) if subreaper else _scan_descendants(root_pid, proc_tag, pipe_inos)
        if not targets:
            break
        for pid in targets:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.01)
    if subreaper and proc.poll() is not None:
        return
    try:
        os.killpg(root_pid, signal.SIGKILL)
    except OSError:
        try:
            os.kill(root_pid, signal.SIGKILL)
        except OSError:
            pass
    if subreaper and not targets:
        return
    for pid in _scan_descendants(root_pid, proc_tag, pipe_inos):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _feed_chunk(scanner, chunk, line_buf, pending_cr, max_line_bytes, local_acc):
    if pending_cr:
        pending_cr = False
        if chunk.startswith(b"\n"):
            chunk = chunk[1:]
    line_buf += chunk
    while True:
        idx_n = line_buf.find(b"\n")
        idx_r = line_buf.find(b"\r")
        if idx_n == -1 and idx_r == -1:
            break
        if idx_r != -1 and (idx_n == -1 or idx_r < idx_n):
            raw_line = line_buf[:idx_r]
            if idx_r + 1 < len(line_buf):
                if line_buf[idx_r + 1 : idx_r + 2] == b"\n":
                    line_buf = line_buf[idx_r + 2 :]
                else:
                    line_buf = line_buf[idx_r + 1 :]
            else:
                line_buf = b""
                pending_cr = True
        else:
            raw_line = line_buf[:idx_n]
            line_buf = line_buf[idx_n + 1 :]
        scanner.feed_line(raw_line.decode("utf-8", errors="replace"))
    if len(line_buf) > max_line_bytes:
        if scanner._depth_braces > 0 or b"{" in line_buf:
            scanner.feed_line(line_buf.decode("utf-8", errors="replace"))
            if not local_acc.get("parse_error") and scanner._depth_braces > 0:
                local_acc["parse_error"] = f"oversized JSON object (>{_StreamJsonScanner.MAX_OBJ_CHARS} chars)"
            line_buf = b""
        else:
            step = 65536
            overlap = 256
            pos = 0
            blen = len(line_buf)
            while pos < blen:
                end = min(blen, pos + step)
                _scan_plain_text_line(line_buf[pos:end].decode("utf-8", errors="replace"), local_acc)
                if end >= blen:
                    break
                pos = end - overlap
            line_buf = line_buf[-overlap:]
    return line_buf, pending_cr


def _drain(stream, sink, is_stderr, acc, acc_lock, stream_stats):
    max_capture_bytes = 2 * 1024 * 1024
    total = 0
    line_buf = b""
    pending_cr = False
    fd = stream.fileno()
    local_acc: dict[str, Any] = {
        "tokens": 0,
        "token_overflow": False,
        "cost_usd": decimal.Decimal(0),
        "reject": None,
        "approve": None,
        "saw_agent_message": False,
        "last_agent_message_approve": None,
        "malformed_verdict": None,
        "parse_error": None,
    }
    if not is_stderr and stream_stats and "provider" in stream_stats:
        local_acc["provider"] = stream_stats["provider"]
    scanner = _StreamJsonScanner(local_acc, parse_usage=True) if stream_stats is not None else None
    max_line_bytes = _StreamJsonScanner.MAX_OBJ_CHARS + 4096
    try:
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            if total < max_capture_bytes:
                take = chunk[: max_capture_bytes - total]
                sink.append(take)
                total += len(take)
                if len(take) < len(chunk):
                    with acc_lock:
                        acc["stderr_truncated" if is_stderr else "stdout_truncated"] = True
            else:
                with acc_lock:
                    acc["stderr_truncated" if is_stderr else "stdout_truncated"] = True
            acc["err_sha" if is_stderr else "sha"].update(chunk)
            if scanner is not None:
                line_buf, pending_cr = _feed_chunk(scanner, chunk, line_buf, pending_cr, max_line_bytes, local_acc)
        if scanner is not None:
            if line_buf:
                scanner.feed_line(line_buf.decode("utf-8", errors="replace"))
            scanner.finish()
    except Exception as exc:
        with acc_lock:
            acc["drain_error"] = acc["drain_error"] or f"{type(exc).__name__}: {exc}"
    finally:
        if scanner is not None:
            with acc_lock:
                if local_acc.get("token_overflow"):
                    acc["token_overflow"] = True
                    acc["tokens"] = SQLITE_MAX_INT
                else:
                    _accumulate_tokens(acc, int(local_acc.get("tokens", 0)))
                try:
                    acc["cost_usd"] = _add_decimal_cost(acc["cost_usd"], local_acc.get("cost_usd", decimal.Decimal(0)))
                except (OverflowError, ValueError, decimal.InvalidOperation):
                    acc["parse_error"] = acc["parse_error"] or "cost_usd overflow (non-finite sum)"
                _merge_rejections(acc, local_acc)
                if not is_stderr:
                    acc["approve"] = local_acc.get("approve")
                    if "provider_duration_ms" in local_acc:
                        acc["provider_duration_ms"] = local_acc["provider_duration_ms"]
                    acc["last_agent_verdict"] = local_acc.get("last_agent_verdict")
                    acc["last_agent_payload"] = local_acc.get("last_agent_payload")
                    acc["saw_agent_message_stdout"] = local_acc.get("saw_agent_message")
                    acc["last_agent_message_approve_stdout"] = local_acc.get("last_agent_message_approve")
                if local_acc.get("parse_error") and not acc["parse_error"]:
                    acc["parse_error"] = local_acc["parse_error"]
                if local_acc.get("malformed_verdict") and not acc["malformed_verdict"]:
                    acc["malformed_verdict"] = local_acc["malformed_verdict"]
        try:
            stream.close()
        except OSError:
            pass


def _register_process(proc, proc_tag, proc_registry):
    pipe_inos: set[int] = set()
    registered = False
    try:
        for st in (proc.stdout, proc.stderr):
            if st is not None:
                try:
                    pipe_inos.add(os.fstat(st.fileno()).st_ino)
                except OSError:
                    pass
        if proc_registry is not None:
            if not proc_registry.add_if_active(proc.pid, (proc, proc_tag, pipe_inos)):
                raise _RunnerSignalInterrupt(proc_registry.cancel_signum())
            registered = True
    except BaseException:
        _collect_descendants_and_kill(proc, proc_tag, pipe_inos)
        try:
            proc.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            pass
        for st in (proc.stdout, proc.stderr):
            if st is not None:
                try:
                    st.close()
                except OSError:
                    pass
        if registered and proc_registry is not None:
            proc_registry.remove(proc.pid)
        raise

    return pipe_inos


def _capture_process(proc, proc_tag, proc_registry, pipe_inos, start, timeout_sec, cmd, stream_stats, decode_errors):
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    acc_lock = threading.Lock()
    acc: dict[str, Any] = {
        "tokens": 0,
        "token_overflow": False,
        "cost_usd": decimal.Decimal(0),
        "reject": None,
        "approve": None,
        "saw_agent_message_stdout": False,
        "last_agent_message_approve_stdout": None,
        "malformed_verdict": None,
        "parse_error": None,
        "drain_error": None,
        "stdout_truncated": False,
        "stderr_truncated": False,
        "sha": hashlib.sha256(), "err_sha": hashlib.sha256(),
    }

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, False, acc, acc_lock, stream_stats), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, True, acc, acc_lock, stream_stats), daemon=True)
    deadline = start + timeout_sec
    timed_out = False
    try:
        t_out.start()
        t_err.start()
        try:
            rem_wait = deadline - time.monotonic()
            if rem_wait <= 0.0:
                raise subprocess.TimeoutExpired(cmd, timeout_sec)
            rc = proc.wait(timeout=rem_wait)
            for th in (t_out, t_err):
                rem_join = deadline - time.monotonic()
                if rem_join > 0:
                    th.join(timeout=rem_join)
                else:
                    th.join(timeout=0.0)
            if t_out.is_alive() or t_err.is_alive():
                raise subprocess.TimeoutExpired(cmd, timeout_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
            _collect_descendants_and_kill(proc, proc_tag, pipe_inos)
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
            t_out.join(timeout=0.25)
            t_err.join(timeout=0.25)
            rc = 124
        except BaseException:
            _collect_descendants_and_kill(proc, proc_tag, pipe_inos)
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
            t_out.join(timeout=0.25)
            t_err.join(timeout=0.25)
            raise
    finally:
        if proc_registry is not None:
            proc_registry.remove(proc.pid)
        if stream_stats is not None:
            with acc_lock:
                if "provider_duration_ms" in acc:
                    stream_stats["provider_duration_ms"] = acc["provider_duration_ms"]
                stream_stats["tokens"] = acc["tokens"]
                stream_stats["token_overflow"] = acc["token_overflow"]
                stream_stats["cost_usd"] = acc["cost_usd"]
                stream_stats["explicit_reject"] = acc["reject"]
                stream_stats["reject"] = acc["reject"] or acc.get("turn_error")
                stream_stats["approve"] = acc["approve"]
                stream_stats["last_agent_verdict"] = acc.get("last_agent_verdict")
                stream_stats["last_agent_payload"] = acc.get("last_agent_payload")
                stream_stats["stdout_agent_approve"] = acc["last_agent_message_approve_stdout"]
                stream_stats["saw_agent_message"] = acc["saw_agent_message_stdout"]
                stream_stats["last_agent_message_approve"] = acc["last_agent_message_approve_stdout"]
                stream_stats["malformed_verdict"] = acc["malformed_verdict"]
                stream_stats["drain_error"] = acc["drain_error"] or acc["parse_error"]
                stream_stats["stdout_truncated"] = acc["stdout_truncated"]
                stream_stats["stderr_truncated"] = acc["stderr_truncated"]
                stream_stats["stderr_sha256"] = acc["err_sha"].hexdigest()
                stream_stats["stdout_sha256"] = acc["sha"].hexdigest()
    stdout = b"".join(out_chunks).decode("utf-8", errors=decode_errors)
    stderr = b"".join(err_chunks).decode("utf-8", errors=decode_errors)
    return rc, stdout, stderr, timed_out, int((time.monotonic() - start) * 1000)


def _run_cmd_with_timeout(
    cmd: str | list[str],
    cwd: Path,
    timeout_sec: float,
    env_extra: dict[str, str] | None = None,
    stream_stats: dict[str, Any] | None = None,
    use_subreaper: bool = False,
    decode_errors: str = "replace",
    proc_registry: _ActiveProcRegistry | None = None,
    backend=None, kind="local_cmd", binary_sha256=None, protected=(), landlock=False,
) -> tuple[int, str, str, bool, int]:
    """Run subprocess in its own process group with unbuffered raw os.read streaming, unbounded JSON usage/verdict scan, and full subtree kill."""
    if proc_registry is not None and proc_registry.is_cancelled():
        raise _RunnerSignalInterrupt(proc_registry.cancel_signum())
    start = time.monotonic()
    proc_tag = f"na-{uuid.uuid4().hex}"
    env = child_environment()
    for key in ("NA_LESSONS_PATH", "NA_CLARIFY_CONTRACT", "NA_CLARIFY_SHA256"):
        env.pop(key, None)
    env["_NA_PROC_TAG"] = proc_tag
    adapter = (stream_stats or {}).get("provider") or (CODEX if kind == "agent_inference" else SHELL)
    plan = adapter.plan(cmd[:] if isinstance(cmd, list) else cmd, dict(env_extra or {}))
    if plan.env != (env_extra or {}) or (binary_sha256 and plan.argv != cmd):
        raise ValueError("adapter changed the authorized environment or pinned command")
    env.update(plan.env)
    shim = tuple(_SUBREAPER_CMD) if use_subreaper and sys.platform == "linux" else ()
    policy = ExecutionPolicy(kind, binary_sha256, shim, start + timeout_sec, protected, landlock)
    try:
        proc = (backend or LocalWorktreeBackend()).spawn(plan.argv, env, cwd, policy)
    except (OSError, subprocess.SubprocessError) as exc:
        if stream_stats is not None:
            stream_stats.update(stdout_sha256=hashlib.sha256().hexdigest(), launch_error=True)
        return 126, "", f"failed to launch command: {exc}", False, int((time.monotonic() - start) * 1000)
    with proc.sandbox_resources:
        pipe_inos = _register_process(proc, proc_tag, proc_registry)
        return _capture_process(proc, proc_tag, proc_registry, pipe_inos, start, timeout_sec, cmd, stream_stats, decode_errors)


class ProcessRunner:
    """One process lifecycle for internal commands, inference and verification."""

    def __init__(self, backend=None):
        self.backend = backend or LocalWorktreeBackend()

    def run(self, cmd, cwd, timeout_sec, **options):
        return _run_cmd_with_timeout(cmd, cwd, timeout_sec, backend=self.backend, **options)
