#!/usr/bin/env python3
"""Build and check a two-repository release from clean, pinned Git objects."""
from __future__ import annotations

if __package__:
    from .na_core._runtime_guard import assert_runtime_supported
else:
    from na_core._runtime_guard import assert_runtime_supported

assert_runtime_supported()

import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile
import zipfile

if __package__:
    from .na_core.git_exec import git_command
    from .na_core.guards import child_environment
    from .na_core.version import VERSION
else:
    from na_core.git_exec import git_command
    from na_core.guards import child_environment
    from na_core.version import VERSION

CORE = Path(__file__).resolve().parents[1]
TOOLS = CORE.parent / "tool-library"
if not TOOLS.is_dir():
    TOOLS = Path.home() / "neon-tools/tool-library"

OSS_CORE_FILES = {"LICENSE", "SECURITY.md", "CONTRIBUTING.md", "CHANGELOG.md",
                  "pyproject.toml", ".github/workflows/ci.yml"}


_PRIVATE_REFERENCE = re.compile(
    rb"/(?:home|Users)/[\w.-]+|\b[\w.-]+\.(?:internal|corp|lan)\b"
    rb"|\b[\w.+-]+@(?!(?:example\.com|example\.invalid|invalid\.example)\b)[\w.-]+\.[a-z]{2,}\b", re.I,
)


def _git(root, *args):
    return subprocess.check_output(git_command(*args), cwd=root, env=child_environment())


def _clean_commit(root):
    if Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve() != root.resolve():
        raise ValueError(f"expected Git repository root: {root}")
    if _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise ValueError(f"git_dirty=True in {root}")
    return _git(root, "rev-parse", "--verify", "HEAD").decode().strip()


def _files(root, commit):
    for record in _git(root, "ls-tree", "-rz", commit).split(b"\0"):
        if not record:
            continue
        info, raw = record.split(b"\t", 1)
        mode, kind, oid = info.decode().split()
        name = raw.decode()
        path = Path(name)
        if {".git", "__pycache__"}.intersection(path.parts) or path.suffix in (".pyc", ".pyo"):
            continue
        if (kind != "blob" or mode not in ("100644", "100755") or path.is_absolute()
                or ".." in path.parts or any(char in name for char in "\r\n\\")):
            raise ValueError(f"unsupported release entry {name!r}")
        yield name, int(mode, 8), _git(root, "cat-file", "blob", oid)


def _write_zip(path, roots, commits, metadata, oss):
    sums = []

    def add(name, data, mode=0o100644):
        info = zipfile.ZipInfo(name)
        info.external_attr = mode << 16
        archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
        sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")

    with zipfile.ZipFile(path, "w") as archive:
        for name, repo in roots.items():
            for relative, mode, data in _files(repo, commits[name]):
                if oss and relative.startswith("docs/history/"):
                    continue
                if oss and (_PRIVATE_REFERENCE.search(relative.encode()) or _PRIVATE_REFERENCE.search(data)):
                    raise ValueError(f"possible private reference in {name}/{relative}")
                add(f"{name}/{relative}", data, mode)
        if oss:
            required = {f"neon-astra-dev-team/{name}" for name in OSS_CORE_FILES} | {"tool-library/LICENSE"}
            missing = required.difference(archive.namelist())
            if missing:
                raise ValueError(f"missing OSS files: {sorted(missing)}")
        add("BUILD_METADATA.json", (json.dumps(metadata, sort_keys=True, indent=2) + "\n").encode())
        archive.writestr("SHA256SUMS", "".join(sorted(sums)))


def verify_bundle(path):
    with zipfile.ZipFile(path) as bundle:
        names = bundle.namelist()
        if any("__pycache__" in Path(name).parts or name.endswith((".pyc", ".pyo")) for name in names):
            raise ValueError("bytecode in release bundle")
        checksums = bundle.read("SHA256SUMS").decode().splitlines()
        covered = [line[66:] for line in checksums]
        if "BUILD_METADATA.json" not in covered or sorted(covered + ["SHA256SUMS"]) != sorted(names):
            raise ValueError("incomplete checksum coverage")
        for line in checksums:
            with bundle.open(line[66:]) as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != line[:64]:
                    raise ValueError(f"checksum mismatch for {line[66:]}")
        with path.open("rb") as source:
            return {"sha256": hashlib.file_digest(source, "sha256").hexdigest(), "entries": len(names),
                    "bytes": path.stat().st_size, "HAS_PYCACHE": False}


def package_release(output: Path, core_root=CORE, tool_library_root=TOOLS, *, oss=False):
    roots = {"neon-astra-dev-team": core_root, "tool-library": tool_library_root}
    commits = {name: _clean_commit(root) for name, root in roots.items()}
    if any(output.resolve().is_relative_to(root.resolve()) for root in roots.values()):
        raise ValueError("place release output outside both source repositories")
    metadata = {
        "bundle": "oss" if oss else "prod",
        "version": VERSION, "git_commit": commits["neon-astra-dev-team"], "git_dirty": False,
        "tool_library_commit": commits["tool-library"], "min_python": "3.11",
        "min_sqlite": "3.35.0", "platform": "posix", "built_at": datetime.now(timezone.utc).isoformat(),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        path = Path(staging) / "release.zip"
        _write_zip(path, roots, commits, metadata, oss)
        report = verify_bundle(path)
        if commits != {name: _clean_commit(root) for name, root in roots.items()}:
            raise ValueError("source commit changed while packaging")
        os.replace(path, output)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oss", action="store_true", help="Build the public archive without internal history")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--tool-library-root", "--tool-library-dir", type=Path, default=TOOLS)
    args = parser.parse_args()
    suffix = "oss" if args.oss else "prod-bundle"
    output = args.output or Path(f"/tmp/neon-astra-dev-team-v{VERSION}-{suffix}.zip")
    try:
        report = package_release(output, tool_library_root=args.tool_library_root, oss=args.oss)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
