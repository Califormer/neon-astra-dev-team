"""Linux CI smoke test for actual privilege dropping and offline verification."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from na_core.sandbox import BubblewrapBackend, ExecutionPolicy, OsUserBackend


def main():
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        repo.chmod(0o755)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "tracked").write_text("ok")
        subprocess.run(["git", "add", "tracked"], cwd=repo, check=True)
        host_net = os.readlink("/proc/self/ns/net")
        for backend, kind, cmd in (
            (OsUserBackend("nobody"), "agent_inference", 'test "$(id -u)" != 0 && test "$(id -G)" = "$(id -g)"'),
            (BubblewrapBackend(), "verification_cmd", 'test "$(cat tracked)" = ok && test ! -e .git && '
             f'net=$(readlink /proc/self/ns/net) && test "$net" != "{host_net}"'),
        ):
            with backend.spawn(["sh", "-ec", cmd], {}, repo, ExecutionPolicy(kind)) as child:
                with child.sandbox_resources:
                    _, err = child.communicate(timeout=30)
                    if child.returncode:
                        raise RuntimeError(f"{kind} failed: {err.decode()}")


if __name__ == "__main__":
    main()
