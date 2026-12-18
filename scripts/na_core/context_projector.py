"""Stage-local context and conservative outbound evidence projection."""
from collections import Counter
import json
import math
import re
import secrets
from pathlib import Path

from .util import strict_json_loads


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def wrap_untrusted_data(value):
    text = value if isinstance(value, str) else canonical(value)
    for _ in range(8):
        nonce = secrets.token_hex(16)
        if nonce not in text:
            return f"<untrusted-data-{nonce}>\n{text}\n</untrusted-data-{nonce}>"
    raise ValueError("cannot delimit untrusted input")


def load_rules(path):
    if path is None:
        return []
    source = Path(path).expanduser()
    if source.is_symlink() or not source.is_file() or source.stat().st_size > 1048576:
        raise ValueError("invalid distilled rules file")
    data = strict_json_loads(source.read_bytes().decode())
    rules = data.get("promoted_rules") if isinstance(data, dict) else None
    if not isinstance(rules, list) or any(
            not isinstance(r, dict) or type(r.get("hits")) is not int or r["hits"] < 0
            or not all(isinstance(r.get(k), str) for k in ("gate", "pattern", "action")) for r in rules):
        raise ValueError("invalid promoted_rules")
    return rules


def project_stage_payload(stage, state, rules=(), token_cap=512):
    """UTF-8 bytes conservatively upper-bound tokens for byte-based tokenizers."""
    name = stage.partition(":")[0]
    fields = {"BUILD": ("query", "mode", "pre_merge_sha"), "REVIEW": ("mode", "candidate_sha"),
              "TEST": ("candidate_sha",), "QA": ("candidate_sha",), "LINT": ("candidate_sha",)}
    payload = {"stage": stage, **{k: state[k] for k in fields[name] if k in state}}
    gate = "pre_review" if name == "REVIEW" else "thrashing"
    selected = []
    for rule in sorted(rules, key=lambda r: (-r["hits"], canonical(r))):
        if rule["gate"] != gate:
            continue
        item = {k: rule[k] for k in ("action", "pattern")}
        if len(canonical(selected + [item]).encode()) <= token_cap:
            selected.append(item)
    if selected:
        payload["rules"] = selected
    return payload


_PEM = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----.*?-----END \1-----", re.S)
_CREDENTIAL = re.compile(
    r"(?i)(?:sk[-_]|gh[pousr]_|github_pat_|AKIA|ASIA|xox[baprs]-)[a-z\d._+/=-]+"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+|\bBearer\s+\S+"
    r"|\b[a-f0-9]{64}\b"
    r"|(?:api[-_ ]?key|password|passwd|token|secret|authorization|credential)[\w-]*[\"']?\s*[:=].*")
_PATH = re.compile(r"(?<!\w)(?:[A-Za-z]:)?(?:~|\.{1,2})?[/\\][^\s\"'<>]*")
_SPLIT = re.compile(r"(?i)(?:sk-|gh[pousr]_|github_pat_|AKIA|ASIA|-----BEGIN|-----END|"
                    r"eyJ[\w-]+\.|(?:password|secret|token|api[_-]?key)[\"']?[:=])")


_VALUE = re.compile(r"""(["'`]|[:=][ \t]*)([^\s"'`,;(){}\[\]]{16,})""")
_REVISION = re.compile(r"(?i)[a-f0-9]{40}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
_IDENTIFIER = re.compile(r"[a-z]+(?:_[a-z]+)+|[A-Z]+(?:_[A-Z]+)+|[a-zA-Z][a-z]+(?:[A-Z][a-z]+)+")


def _redact_value(match):
    prefix, value = match.groups()
    if re.search(r"[0-9]{16,}", value):
        return prefix + "[redacted]"
    if _REVISION.fullmatch(value) or _IDENTIFIER.fullmatch(value):
        return match[0]
    if _PATH.fullmatch(value):
        return prefix + "[path]"
    if re.fullmatch(r"(?:[\w.-]+/)+[\w.-]+\.[a-zA-Z]+", value):
        return match[0]
    probabilities = (count / len(value) for count in Counter(value).values())
    entropy = -sum(p * math.log2(p) for p in probabilities)
    return prefix + "[redacted]" if entropy >= 3.8 else match[0]


def redact(text, repo=None):
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    if ("\x00" in text or "\ufffd" in text or "GIT binary patch" in text or
            "Binary files " in text or any(ord(c) < 32 and c not in "\r\t\n" for c in text)):
        raise ValueError("binary or ambiguous evidence")
    if repo:
        text = text.replace(str(Path(repo).resolve()), "[repo]")
    text = _PEM.sub("[private material]", text)
    compact = re.sub(r"""[\s"'\\+]+""", "", text)
    if "-----BEGIN" in text or "-----END" in text:
        raise ValueError("incomplete credential")
    if _SPLIT.search(compact):
        continuation = re.compile(
            r"""(?i)(sk-|gh[pousr]_|github_pat_|AKIA|ASIA|eyJ)[\w./+=-]*["']?[ \t]*"""
            r"""(?:\+|\\|\n)\s*[+\-]?\s*["']?[\w/+=]""")
        if continuation.search(text) or len(_SPLIT.findall(compact)) > len(_SPLIT.findall(text)):
            raise ValueError("split credential")
    if re.search(r"(?im)(?:api[-_ ]?key|password|token|secret|authorization)\s*[:=][ \t]*$", text):
        raise ValueError("split assignment")
    text = _CREDENTIAL.sub("[redacted]", text)
    if _SPLIT.search(re.sub(r"""[\s"'\\+]+""", "", text)):
        raise ValueError("uncertain redaction")
    text = _VALUE.sub(_redact_value, text)
    return _PATH.sub("[path]", text)


def project_code(repo, base, candidate, output):
    from .git_cas import _git_full_bytes

    flags = ["diff", "--no-ext-diff", "--no-renames", "--no-textconv", base, candidate]
    records = _git_full_bytes(repo, flags + ["--raw", "-z"]).split(b"\0")
    for meta, raw in zip(records[::2], records[1::2]):
        path = Path(raw.decode())
        if (set(meta.lstrip(b":").split()[:2]) & {b"120000", b"160000"}
                or path.is_absolute() or ".." in path.parts or any(
                    p.startswith(".env") or p in {".ssh", ".aws", ".git", ".netrc"} for p in path.parts)
                or path.suffix in {".pem", ".key"}):
            raise ValueError("sensitive or non-regular diff")
    diff = _git_full_bytes(repo, flags + ["--unified=2"])
    if len(diff) > 1024 * 1024:
        raise ValueError("oversized diff")
    clean = redact(diff, repo)
    hunks = [line for line in clean.splitlines() if line.startswith(("+", "-", " "))
             and not line.startswith(("+++", "---"))]
    return {"hunks": "\n".join(hunks)[:4096], "test_output": redact(output, repo)[:2048]}
