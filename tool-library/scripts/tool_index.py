#!/usr/bin/env python3
"""Generate library-style indexes (skills.json / cli.json / mcp.json) from FS or dump records."""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from collections import Counter
from pathlib import Path

BRIEF_MAX_LEN = 200
CLI_HELP_TIMEOUT_SEC = 3
CLI_HELP_WHITELIST = frozenset({"codegraph", "graphify", "rtk", "mcptools"})
YAML_BLOCK_MARKERS = frozenset({"|", ">", "|-", ">-", "|+", ">+"})
SENTENCE_BOUNDARY_RE = re.compile(r"[.。!！?？\n]")

_SENTENCE_ABBREVS = frozenset({
    "e.g", "i.e", "etc", "vs", "cf", "approx", "no", "nos", "al",
    "viz", "resp",
    "fig", "figs", "eq", "eqs", "sec", "ch", "vol", "pp", "ref", "refs",
    "ver", "rev", "dept", "inc", "ltd", "corp", "co", "est", "avg",
    "std", "misc",
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "gen", "gov",
    "rep", "sen", "hon", "capt", "lt", "col", "sgt",
    "jan", "feb", "apr", "jun", "jul", "aug", "sep", "sept", "oct",
    "nov", "dec", "mon", "tue", "wed", "thu", "fri",
})
_SENTENCE_CLOSERS = "\"')]}”’）】》"
_LEADING_NUM_RE = re.compile(r"\d+(?:\.\d+)*")


def _is_real_period_boundary(s, pos):
    n = len(s)
    if (pos > 0 and s[pos - 1] == ".") or (pos + 1 < n and s[pos + 1] == "."):
        return False
    j = pos + 1
    while j < n and s[j] in _SENTENCE_CLOSERS:
        j += 1
    if j < n and not s[j].isspace():
        return False
    if pos > 0 and _LEADING_NUM_RE.fullmatch(s[:pos]):
        return False
    start = pos
    while start > 0 and (s[start - 1].isalpha() or s[start - 1] == "."):
        start -= 1
    prev_tok = s[start:pos]
    if prev_tok.lower() in _SENTENCE_ABBREVS:
        return False
    if len(prev_tok) == 1 and prev_tok.isupper() and (start == 0 or not s[start - 1].isalnum()):
        k = j
        while k < n and s[k].isspace():
            k += 1
        if k < n:
            return False
    return True


DOMAIN_RULES = (
    ("travel", ("flight", "hotel", "trip", "travel", "airport", "restaurant", "reservation", "itinerary", "transport")),
    ("commerce", ("shop", "store", "grocer", "marketplace", "products", "product-shots", "price", "mortgage", "finance", "financial", "bookkeeping", "invoic", "advertis", "subscription", "ticket", "property", "home-search")),
    ("media", ("podcast", "music", "audio", "video", "image", "photo", "poster", "logo", "transcrib", "media", "remotion", "diagram", "svg", "try-on", "tryon")),
    ("social", ("social", "twitter", "x-intel", "x-post", "x 情报", "x 帖子", "messag", "email", "inbox", "outreach", "crm", "phone call", "comms")),
    ("browser", ("browser", "devtools", "crawl", "scrape", "headless", "cdp", "playwright", "webapp", "web reader", "元搜索引擎", "search engine", "screen_control", "ui-automation")),
    ("infra", ("docker", "k3s", "kubernetes", "k8s", "linux", "kafka", "redis", "sre", "incident", "observability", "monitoring", "cloud", "provision", "deploy", "devops", "health check", "health_check", "home-control", "工作流自动化")),
    ("data", ("database", "muse.db", "sql", "sqlite", "spark", "bigdata", "big data", "analytics", "dashboard", "graph", "vault", "knowledge", "wiki", "okf", "ingest", "distill", "device-data")),
    ("docs", ("document", "pdf", "markdown", "note", "writing", "copy", "humaniz", "english", "translat", "ai 味", "ai-tone", "form-design", "meeting", "file-hosting", "文档")),
    ("learning", ("learn", "study", "research", "analysis", "分析", "workout", "fitness", "health", "goals", "interview", "understand", "playbook", "生活玩法")),
    ("code", ("code", "coding", "react", "frontend", "component", "refactor", "audit", "security", "diff", "review", "git", "debug", "test", "program", "engineer", "design", "ui", "ux", "css", "html", "layout", "accessibility", "wcag", "interface", "typography", "color", "motion", "state-machine", "mcp", "cli")),
    ("meta", ("skill", "agent", "memory", "记忆", "persona", "task", "schedul", "proactive", "forget", "self-awareness", "work-modes", "工作模式", "任务书", "leader", "afk", "plan")),
)


def extract_brief(record):
    for field in ("fm_description", "first_paragraph", "h1"):
        val = record.get(field)
        if not isinstance(val, str):
            continue
        text = val.strip()
        if not text:
            continue
        if field == "fm_description" and text in YAML_BLOCK_MARKERS:
            continue
        cut = None
        for m in SENTENCE_BOUNDARY_RE.finditer(text):
            pos = m.start()
            if pos >= BRIEF_MAX_LEN:
                break
            if m.group(0) == "." and not _is_real_period_boundary(text, pos):
                continue
            cut = m.end()
            break
        sent = text[:cut].strip() if cut is not None else text
        return sent[:BRIEF_MAX_LEN]
    return ""


_KEYWORD_PATTERN_CACHE = {}
_WORD_BOUNDARY_KEYWORDS = frozenset({"git", "trip"})


def _contains_keyword(haystack, kw):
    if kw not in _WORD_BOUNDARY_KEYWORDS:
        return kw in haystack
    pattern = _KEYWORD_PATTERN_CACHE.get(kw)
    if pattern is None:
        pattern = re.compile(r"\b" + re.escape(kw) + r"\b")
        _KEYWORD_PATTERN_CACHE[kw] = pattern
    return pattern.search(haystack) is not None


def classify_domain(name, brief):
    haystack = f"{name} {brief}".lower()
    for domain, keywords in DOMAIN_RULES:
        for kw in keywords:
            if _contains_keyword(haystack, kw):
                return domain
    return "other"


def load_overrides(path):
    p = Path(path)
    if not p.exists():
        return {"skills": {}, "cli": {}}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"skills": {}, "cli": {}}
    return {
        "skills": data.get("skills") if isinstance(data.get("skills"), dict) else {},
        "cli": data.get("cli") if isinstance(data.get("cli"), dict) else {},
    }


def build_skill_entries(records, overrides):
    skill_ov = overrides.get("skills", {})
    entries = []
    for rec in records:
        name = (rec.get("fm_name") or "").strip() or rec["name"]
        brief = extract_brief(rec)
        domain = classify_domain(name, brief)
        ov = skill_ov.get(name)
        if isinstance(ov, dict):
            if isinstance(ov.get("brief"), str):
                brief = ov["brief"]
            if isinstance(ov.get("domain"), str):
                domain = ov["domain"]
        entries.append(
            {
                "name": name,
                "source": rec["source"],
                "path": rec["path"],
                "brief": brief,
                "domain": domain,
                "has_scripts": bool(rec.get("has_scripts", False)),
            }
        )
    return entries


def build_cli_entries(records, overrides):
    cli_ov = overrides.get("cli", {})
    entries = []
    for rec in records:
        scope = rec.get("scope")
        kind = rec.get("kind")
        if scope == "local-bin":
            if kind not in ("symlink", "binary", "script"):
                continue
        elif scope == "workspace-tools":
            if kind != "script":
                continue
        else:
            continue

        name = rec["name"]
        if name in CLI_HELP_WHITELIST and scope == "local-bin":
            brief = (rec.get("help_first_line") or "").strip()
        elif kind == "script":
            brief = (rec.get("header_comment") or "").strip()
        else:
            brief = ""

        ov = cli_ov.get(name)
        if isinstance(ov, dict) and isinstance(ov.get("brief"), str):
            brief = ov["brief"]

        entries.append(
            {
                "name": name,
                "path": rec["path"],
                "scope": scope,
                "kind": kind,
                "brief": brief,
                "symlink_target": rec.get("symlink_target") if kind == "symlink" else None,
            }
        )
    return entries


def build_mcp_entries(index_data):
    raw_entries = index_data.get("entries") if isinstance(index_data, dict) else []
    if not isinstance(raw_entries, list):
        return []

    by_server = {}
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        server = entry.get("server")
        if not isinstance(server, str) or not server:
            continue
        agg = by_server.setdefault(
            server,
            {"entries": 0, "tools": 0, "resources": 0, "families": set(), "actions": Counter()},
        )
        agg["entries"] += 1
        etype = entry.get("type")
        if etype == "tool":
            agg["tools"] += 1
        elif etype == "resource":
            agg["resources"] += 1
        meta = entry.get("meta")
        if isinstance(meta, dict):
            fam = meta.get("family")
            if isinstance(fam, str) and fam:
                agg["families"].add(fam)
            act = meta.get("action")
            if isinstance(act, str) and act:
                agg["actions"][act] += 1

    return [
        {
            "name": name,
            "source": "mcp-vm",
            "entries": agg["entries"],
            "tools": agg["tools"],
            "resources": agg["resources"],
            "families": sorted(agg["families"]),
            "actions_top": [
                [act, cnt]
                for act, cnt in sorted(agg["actions"].items(), key=lambda x: (-x[1], x[0]))[:5]
            ],
        }
        for name, agg in sorted(by_server.items())
    ]


def _parse_frontmatter(lines):
    fm = {}
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in YAML_BLOCK_MARKERS:
            block = []
            i += 1
            while i < n and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                block.append(lines[i].strip())
                i += 1
            sep = "\n" if val.startswith("|") else " "
            fm[key] = sep.join(p for p in block if p).strip() or None
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        fm[key] = val or None
        i += 1
    return fm


def parse_skill_md(md_path):
    text = Path(md_path).read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    fm = {}
    body_start = 0
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                fm = _parse_frontmatter(lines[1:idx])
                body_start = idx + 1
                break

    h1 = None
    para_lines = []
    for line in lines[body_start:]:
        s = line.strip()
        if not s:
            if para_lines:
                break
            continue
        if s.startswith("#"):
            if h1 is None and s.startswith("# "):
                h1 = s[2:].strip()
            if para_lines:
                break
            continue
        para_lines.append(s)

    return {
        "fm_name": fm.get("name"),
        "fm_description": fm.get("description"),
        "h1": h1,
        "first_paragraph": " ".join(para_lines) if para_lines else None,
    }


def scan_skills_fs(roots):
    records = []
    for raw_root in roots:
        root = Path(os.path.expanduser(raw_root)).resolve()
        if not root.is_dir():
            continue
        source = "custom" if root.name == "custom-skills" else "system"
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            if not child.is_dir():
                continue
            md = child / "SKILL.md"
            if not md.is_file():
                continue
            parsed = parse_skill_md(md)
            has_scripts = (child / "scripts").is_dir() or any(
                f.is_file() and os.access(f, os.X_OK) for f in child.iterdir()
            )
            records.append(
                {
                    "name": child.name,
                    "source": source,
                    "path": str(child),
                    "fm_name": parsed["fm_name"],
                    "fm_description": parsed["fm_description"],
                    "h1": parsed["h1"],
                    "first_paragraph": parsed["first_paragraph"],
                    "has_scripts": has_scripts,
                }
            )
    return records


def _read_shebang(path):
    try:
        with open(path, "rb") as fh:
            head = fh.read(256)
    except OSError:
        return None
    if not head.startswith(b"#!"):
        return None
    first_line = head.splitlines()[0]
    try:
        decoded = first_line.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(c) < 0x20 and c != "\t" for c in decoded[2:]):
        return None
    return decoded.strip()


def _probe_whitelisted_help(name, path):
    if name not in CLI_HELP_WHITELIST:
        return None
    try:
        proc = subprocess.run(
            [str(path), "--help"],
            capture_output=True,
            text=True,
            timeout=CLI_HELP_TIMEOUT_SEC,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in proc.stdout.splitlines():
        s = line.strip()
        if s:
            return s
    return None


def _read_header_comment(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = [next(fh, "") for _ in range(10)]
    except OSError:
        return None
    for i, line in enumerate(lines):
        s = line.strip()
        if i == 0 and s.startswith("#!"):
            continue
        if not s:
            continue
        if s.startswith("#"):
            comment = s.lstrip("#").strip()
            return comment or None
        break
    return None


def scan_cli_fs(local_bin, tools_dir):
    records = []
    scans = []
    if local_bin:
        scans.append((Path(os.path.expanduser(local_bin)).resolve(), "local-bin"))
    if tools_dir:
        scans.append((Path(os.path.expanduser(tools_dir)).resolve(), "workspace-tools"))

    for root, scope in scans:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            st = os.lstat(child)
            symlink_target = None
            shebang = None
            header_comment = None
            if stat.S_ISLNK(st.st_mode):
                kind = "symlink"
                symlink_target = os.readlink(child)
            elif stat.S_ISDIR(st.st_mode):
                kind = "directory"
            elif stat.S_ISREG(st.st_mode):
                shebang = _read_shebang(child)
                if shebang:
                    kind = "script"
                    header_comment = _read_header_comment(child)
                else:
                    kind = "binary" if scope == "local-bin" else "file"
            else:
                continue

            help_line = (
                _probe_whitelisted_help(child.name, child)
                if scope == "local-bin" and kind != "directory"
                else None
            )
            records.append(
                {
                    "name": child.name,
                    "path": str(child),
                    "scope": scope,
                    "kind": kind,
                    "symlink_target": symlink_target,
                    "shebang": shebang,
                    "help_first_line": help_line,
                    "header_comment": header_comment,
                }
            )
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build skills.json, cli.json, and optional mcp.json tool indexes.")
    parser.add_argument("--from-dump", nargs=2, metavar=("SKILLS_DUMP", "CLI_DUMP"))
    parser.add_argument("--skills-root", action="append", default=[])
    parser.add_argument("--local-bin", default=None)
    parser.add_argument("--tools-dir", default=None)
    parser.add_argument("--mcp-index", default=None, help="Optional MCP global INDEX.json path")
    parser.add_argument("--out", required=True, help="Output directory for generated indexes")
    args = parser.parse_args(argv)

    out_dir = Path(os.path.expanduser(args.out))
    out_dir.mkdir(parents=True, exist_ok=True)
    overrides = load_overrides(out_dir / "overrides.json")

    if args.from_dump:
        skill_records = json.loads(Path(args.from_dump[0]).read_text(encoding="utf-8"))
        cli_records = json.loads(Path(args.from_dump[1]).read_text(encoding="utf-8"))
    else:
        skills_roots = args.skills_root or ["/opt/muse/skills", "~/workspace/custom-skills"]
        local_bin = args.local_bin or "~/.local/bin"
        tools_dir = args.tools_dir or "~/workspace/tools"
        skill_records = scan_skills_fs(skills_roots)
        cli_records = scan_cli_fs(local_bin, tools_dir)

    skills = build_skill_entries(skill_records, overrides)
    clis = build_cli_entries(cli_records, overrides)

    (out_dir / "skills.json").write_text(
        json.dumps(skills, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "cli.json").write_text(
        json.dumps(clis, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if args.mcp_index:
        mcp_data = json.loads(Path(os.path.expanduser(args.mcp_index)).read_text(encoding="utf-8"))
        mcps = build_mcp_entries(mcp_data)
        (out_dir / "mcp.json").write_text(
            json.dumps(mcps, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
