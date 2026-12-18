"""Auditable reviewer-independence provenance and file-claim enforcement guards."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .util import strict_json_loads
from .git_exec import git_command

_MODEL_RE = re.compile(
    r"^\s*(?:ACTOR_MODEL|DEVELOPER_MODEL|REVIEWER_MODEL)\s*[:=]\s*([^\r\n]+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_SESSION_RE = re.compile(
    r"^\s*(?:ACTOR_SESSION_ID|DEVELOPER_SESSION_ID|REVIEWER_SESSION_ID)\s*[:=]\s*([^\r\n]+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_GLOB_CHARS = frozenset("*?[]")
_SHELL_META = frozenset(";&|`$<>()\n\r")


def _clean_token(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().strip("\"'")
    if not cleaned or len(cleaned) > 200:
        return None
    return cleaned


def normalize_claim_path(raw: str) -> str:
    """Normalize a repo-relative file or directory claim path; reject globs, absolute paths, and traversal."""
    if not isinstance(raw, str):
        raise ValueError("file_claim path must be a string")
    text = raw.strip()
    if not text or "\0" in text or "\n" in text or "\r" in text:
        raise ValueError(f"invalid file_claim path: {raw!r}")
    if "\\" in text:
        raise ValueError(f"file_claim path must use forward slashes ('/'): {raw!r}")
    if any(ch in _GLOB_CHARS for ch in text):
        raise ValueError(
            f"file_claim path must not contain wildcard/glob characters (*, ?, [, ]): {raw!r}; "
            "claim an exact file or directory prefix (e.g. 'src' or 'src/a.py')"
        )
    if text.startswith("/") or (len(text) >= 2 and text[1] == ":" and text[0].isalpha()):
        raise ValueError(f"file_claim path must be repo-relative, not absolute: {raw!r}")

    while text.startswith("./"):
        text = text[2:]
    parts = [part for part in text.split("/") if part and part != "."]
    if not parts:
        raise ValueError(f"file_claim path must not be empty or repo root '.': {raw!r}")
    if any(part == ".." for part in parts):
        raise ValueError(f"file_claim path must not contain '..': {raw!r}")
    if any(part.casefold() == ".git" for part in parts):
        raise ValueError(f"file_claim path must not include .git: {raw!r}")
    return "/".join(parts)


_CHILD_KEYS = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TMPDIR", "TEMP", "TMP",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
})


def allowed_extras(allow_env: str = "") -> dict[str, str]:
    if not allow_env:
        return {}
    names = {key.strip() for key in allow_env.split(",")}
    if any(not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", key) for key in names):
        raise ValueError("--allow-env requires comma-separated environment variable names")
    return {key: os.environ[key] for key in names if key in os.environ}


def child_environment(allow_env: str = "") -> dict[str, str]:
    safe = {k: v for k, v in os.environ.items() if k in _CHILD_KEYS or k.startswith("LC_")}
    return safe | allowed_extras(allow_env)


def repo_ignorecase(repo: Path) -> bool:
    result = subprocess.run(git_command("config", "--bool", "core.ignorecase"), cwd=repo,
                            text=True, capture_output=True, timeout=10, env=child_environment())
    if result.returncode == 1:  # Unset defaults to false in Git.
        return False
    result.check_returncode()
    return result.stdout.strip() == "true"


def claims_overlap(path_a: str, path_b: str, *, case_insensitive: bool = False) -> bool:
    """Return True if two normalized claim paths are identical or one is a directory ancestor of the other."""
    a = normalize_claim_path(path_a)
    b = normalize_claim_path(path_b)
    if case_insensitive:
        a, b = a.casefold(), b.casefold()
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def path_matches_claim(file_path: str, claim_path: str, *, case_insensitive: bool = False) -> bool:
    """Return True if a repo-relative file path matches an exact file or directory-prefix claim."""
    try:
        fp = normalize_claim_path(file_path)
        cp = normalize_claim_path(claim_path)
    except ValueError:
        return file_path == claim_path
    if case_insensitive:
        fp, cp = fp.casefold(), cp.casefold()
    return fp == cp or fp.startswith(cp + "/")


_EVENT_TYPES = {"thread.started", "session.started", "turn.completed", "response.completed"}


def _codex_argv(cmd: str | list[str] | None) -> list[str] | None:
    if isinstance(cmd, str):
        if any(ch in _SHELL_META for ch in cmd):
            return None
        try:
            argv = shlex.split(cmd)
        except ValueError:
            return None
    else:
        argv = list(cmd or [])
    if len(argv) < 3 or os.path.basename(argv[0]).lower() not in {"codex", "codex.exe", "codex.cmd"}:
        return None
    args = argv[1:argv.index("--") if "--" in argv else None]
    if "exec" not in args or "--json" not in args:
        return None
    return argv


def is_codex_json_cmd(cmd: str | list[str] | None) -> bool:
    return _codex_argv(cmd) is not None


def _configured_model() -> str | None:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        raw = (home / "config.toml").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        import tomllib
    except ImportError:
        for line in raw.splitlines():
            if line.lstrip().startswith("["):
                break
            match = re.fullmatch(r"""\s*model\s*=\s*(["'])([\w./:-]+)\1\s*(?:#.*)?""", line)
            if match:
                return _clean_token(match[2])
        return None
    return _clean_token(tomllib.loads(raw).get("model"))


def _command_model(argv: list[str]) -> str | None:
    args = iter(argv[1:])
    override = None
    for arg in args:
        if arg == "--":
            break
        key, sep, value = arg.partition("=")
        if key in ("-m", "--model"):
            return _clean_token(value if sep else next(args, None))
        if key in ("-c", "--config"):
            config = value if sep else next(args, "")
            name, _, setting = config.partition("=")
            if name.strip() == "model":
                override = _clean_token(setting)
        elif arg in ("-C", "--cd", "-s", "--sandbox", "-p", "--profile", "-o", "--output-last-message"):
            next(args, None)
    return override or _configured_model()


@dataclass(frozen=True)
class CodexInvocation:
    argv: list[str]
    binary_path: str
    binary_sha256: str
    trusted: bool
    model: str | None


def resolve_codex_invocation(
    cmd: str | list[str] | None, *, cwd: Path, repo: Path,
    trusted_codex_bin: str | Path | None = None, trusted_codex_sha256: str | None = None,
) -> CodexInvocation | None:
    argv = _codex_argv(cmd)
    if argv is None:
        return None
    # Relative PATH components and explicit ./codex are relative to the child's cwd.
    search = os.pathsep.join(str(cwd / entry) for entry in os.get_exec_path())
    exe = argv[0]
    found = shutil.which(str(cwd / exe) if os.path.dirname(exe) else exe, path=search)
    if not found:
        return None
    path = Path(os.path.realpath(found))
    digest = hashlib.sha256()
    with path.open("rb") as binary:
        for block in iter(lambda: binary.read(1024 * 1024), b""):
            digest.update(block)
    sha = digest.hexdigest()
    trusted = False
    if trusted_codex_bin is not None or trusted_codex_sha256 is not None:
        trusted = (
            (trusted_codex_bin is None or path == Path(trusted_codex_bin).expanduser().resolve())
            and (trusted_codex_sha256 is None or sha == trusted_codex_sha256.strip().lower())
        )
    return CodexInvocation([str(path), *argv[1:]], str(path), sha, trusted, _command_model(argv))


def valid_protocol(text: str) -> bool:
    """Validate the entire JSONL stream before interpreting any provenance or verdict."""
    if not text or "\ufffd" in text:
        return False
    sessions = set()
    try:
        for line in text.removesuffix("\n").split("\n"):
            obj = strict_json_loads(line)
            if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
                return False
            kind = obj["type"]
            if kind not in _EVENT_TYPES | {"turn.started", "item.started", "item.updated", "item.completed"}:
                return False
            if kind.startswith("item."):
                item = obj.get("item")
                if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                    return False
                if item["type"] == "agent_message" and not isinstance(item.get("text"), str):
                    return False
            if kind in {"thread.started", "session.started"}:
                session = _clean_token(obj.get("thread_id") or obj.get("session_id"))
                if not session or sessions:
                    return False
                sessions.add(session)
            if any(key in obj and obj[key] not in sessions for key in ("session_id", "thread_id")):
                return False
    except (ValueError, TypeError, RecursionError):
        return False
    return bool(sessions)


def extract_actor_provenance(
    text: str, *, cmd: str | list[str] | None = None, invocation: CodexInvocation | None = None,
    repo: Path | None = None, cwd: Path | None = None,
    trusted_codex_bin: str | Path | None = None, trusted_codex_sha256: str | None = None,
) -> dict[str, str | None]:
    """Only a recognized session event from a trusted direct command can earn verified trust."""
    if invocation is None and cmd is not None:
        invocation = resolve_codex_invocation(
            cmd, cwd=cwd or Path.cwd(), repo=repo or Path.cwd(),
            trusted_codex_bin=trusted_codex_bin, trusted_codex_sha256=trusted_codex_sha256,
        )
    model = session_id = None
    if invocation and not valid_protocol(text):
        text = ""
    for line in text.splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or not isinstance(obj.get("type"), str) or obj["type"] not in _EVENT_TYPES:
            continue
        model = _clean_token(obj.get("model")) or model
        session_id = _clean_token(obj.get("thread_id") or obj.get("session_id")) or session_id
    if not invocation and not is_codex_json_cmd(cmd):
        models, sessions = _MODEL_RE.findall(text), _SESSION_RE.findall(text)
        if models:
            model = _clean_token(models[-1])
        if sessions:
            session_id = _clean_token(sessions[-1])
    trust = "unverified_self_report" if model or session_id else "none"
    if invocation and session_id:
        model = invocation.model
        trust = "verified_cli_json" if invocation.trusted else "unverified_cli_json"
    return {"model": model, "session_id": session_id, "trust": trust,
            "binary_path": invocation.binary_path if invocation else None,
            "binary_sha256": invocation.binary_sha256 if invocation else None}


def verified_actor(prov: dict[str, Any]) -> bool:
    return bool(prov.get("trust") == "verified_cli_json" and _clean_token(prov.get("session_id"))
                and isinstance(prov.get("binary_path"), str) and os.path.isabs(prov["binary_path"])
                and re.fullmatch(r"[a-f0-9]{64}", str(prov.get("binary_sha256"))))


def builder_provenances(modules: list[str], provenance: dict[str, Any]) -> dict[str, dict[str, Any]]:
    names = {f"BUILD:{module}" for module in modules}
    names.update(k for k in provenance if k.startswith("BUILD:"))
    return {k: provenance[k] if isinstance(provenance.get(k), dict) else {} for k in sorted(names)}


def check_reviewer_independence(
    dev_provenances: dict[str, dict[str, str | None]],
    review_prov: dict[str, str | None],
    *,
    require_distinct: bool = False,
    require_verified: bool = False,
) -> tuple[bool, str | None]:
    """Enforce auditable separation between BUILD developer(s) and REVIEW reviewer."""
    rev_model = _clean_token(review_prov.get("model")) if isinstance(review_prov, dict) else None
    rev_sess = _clean_token(review_prov.get("session_id")) if isinstance(review_prov, dict) else None
    rev_trust = _clean_token(review_prov.get("trust")) if isinstance(review_prov, dict) else None

    if require_verified and not verified_actor(review_prov):
        return (
            False,
            f"unverified reviewer provenance under --require-verified-provenance "
            f"(trust={rev_trust or 'none'}; requires direct `codex exec --json` event stream)",
        )

    if require_distinct and not (rev_model or rev_sess):
        return (
            False,
            "missing reviewer provenance under --require-distinct-reviewer "
            "(emit ACTOR_MODEL / ACTOR_SESSION_ID or codex JSON thread_id)",
        )

    for stage_name, dprov in sorted(dev_provenances.items()):
        if require_verified and not verified_actor(dprov):
            return False, f"unverified builder provenance for {stage_name} under --require-verified-provenance"
        if not isinstance(dprov, dict):
            continue
        dev_model = _clean_token(dprov.get("model"))
        dev_sess = _clean_token(dprov.get("session_id"))

        if rev_sess and dev_sess and rev_sess == dev_sess:
            return (
                False,
                f"self-review blocked: REVIEW session_id ({rev_sess}) matches {stage_name} session_id",
            )
        if rev_model and dev_model and rev_model.lower() == dev_model.lower():
            if not (rev_sess and dev_sess and rev_sess != dev_sess):
                return (
                    False,
                    f"self-review blocked: REVIEW model ({rev_model}) matches {stage_name} model "
                    "without distinct session_id values",
                )

    return True, None


def _parse_name_status_z(raw: str) -> list[str]:
    """Parse `git diff --name-status -z` output into unique repo-relative paths (including rename old+new)."""
    tokens = [t for t in raw.split("\0") if t]
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if status.startswith(("R", "C")):
            if idx + 1 < len(tokens):
                paths.append(tokens[idx])
                paths.append(tokens[idx + 1])
                idx += 2
        else:
            if idx < len(tokens):
                paths.append(tokens[idx])
                idx += 1
    return sorted(set(paths))


def verify_module_file_claims(
    wt_dir: Path,
    base_sha: str,
    head_sha: str,
    module: str,
    claims: list[dict[str, Any]],
    *,
    enforce_claims: bool,
    case_insensitive: bool | None = None,
    git_fn: Callable[..., tuple[int, str, str]],
) -> tuple[bool, str | None, list[str]]:
    """Verify module commit diff against SQLite file_claims (exact or directory-prefix matching)."""
    if not base_sha or not head_sha or base_sha == head_sha:
        return True, None, []
    rc, out, err = git_fn(wt_dir, ["diff", "--name-status", "-z", f"{base_sha}..{head_sha}"], check=False)
    if rc != 0:
        return False, f"unable to inspect module diff for file_claims verification: {err.strip()}", []
    touched = _parse_name_status_z(out)
    if not touched:
        return True, None, []

    if case_insensitive is None:
        case_insensitive = repo_ignorecase(wt_dir)
    other_claims: list[tuple[str, str]] = []
    self_claims: list[str] = []
    for row in claims:
        raw_path = row.get("path")
        owner = row.get("module")
        if not raw_path or not owner:
            continue
        try:
            norm = normalize_claim_path(str(raw_path))
        except ValueError:
            norm = str(raw_path)
        if str(owner) == module:
            self_claims.append(norm)
        else:
            other_claims.append((norm, str(owner)))

    trespasses: list[str] = []
    for p in touched:
        for claim_p, owner in other_claims:
            if path_matches_claim(p, claim_p, case_insensitive=case_insensitive):
                trespasses.append(f"{p} (claimed by {owner} via '{claim_p}')")
                break
    if trespasses:
        return (
            False,
            f"file_claims violation: module '{module}' modified path(s) claimed by another module: {', '.join(trespasses)}",
            touched,
        )

    if enforce_claims:
        unclaimed = [p for p in touched if not any(path_matches_claim(p, cp, case_insensitive=case_insensitive) for cp in self_claims)]
        if unclaimed:
            return (
                False,
                f"file_claims violation under --enforce-claims: module '{module}' modified unclaimed path(s): {', '.join(unclaimed)}",
                touched,
            )

    return True, None, touched
