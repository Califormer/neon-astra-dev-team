#!/usr/bin/env python3
"""Zero-dependency capability selector & on-demand mounter for Skills, MCPs, and CLIs.

Chains tool_index.py, tool_search.py, mcpfs (FUSE), and mcp_materialize.py (no-FUSE)
into a single autonomous discovery + mount command. Stdlib only. Never stores secrets.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
DEFAULT_REGISTRY = SKILL_ROOT / "references" / "capability-registry.json"
DEFAULT_USER_REGISTRY = Path(os.path.expanduser("~/.config/tool-library/registry.json"))
FORBIDDEN_SECRET_KEYS = frozenset({
    "token", "api_key", "apikey", "secret", "password", "bearer", "authorization",
})

sys.path.insert(0, str(SCRIPT_DIR))
import mcp_materialize  # noqa: E402
import tool_index  # noqa: E402
import tool_search  # noqa: E402


class RegistrySecurityError(ValueError):
    """Raised when a registry file attempts to store literal credentials."""


def _expand_bilingual_tokens(query: str) -> tuple[list[str], set[str]]:
    q = (query or "").strip()
    if not q:
        return [], set()
    direct = list(dict.fromkeys(tool_search.tokenize(q)))
    expanded: set[str] = set()
    for group in mcp_materialize._expand_query(q):
        for term in group:
            expanded.add(term.lower())
    return direct, expanded


def _score_capability(
    name: str,
    brief: str,
    domains: list[str],
    keywords: list[str],
    query: str,
    direct_tokens: list[str],
    expanded_tokens: set[str],
    domain_filter: str | None,
) -> float:
    if domain_filter and domain_filter not in domains:
        return 0.0
    if not query.strip():
        return 1.0 if domain_filter else 0.0

    q_lower = query.strip().lower()
    name_l = name.lower()
    brief_l = (brief or "").lower()
    kw_lower = [k.lower() for k in keywords if isinstance(k, str)]
    name_tokens = set(tool_search.tokenize(name_l))
    brief_tokens = set(tool_search.tokenize(brief_l))
    kw_tokens = {t for k in kw_lower for t in tool_search.tokenize(k)}

    score = 12.0 if q_lower == name_l else 0.0
    for kw in kw_lower:
        if kw and kw in q_lower:
            score += 6.0 if len(kw) >= 2 else 2.0

    for tok in direct_tokens:
        if tok in name_tokens:
            score += 7.0
        elif tok in name_l:
            score += 3.5
        if tok in kw_tokens:
            score += 5.0
        elif any(tok in k for k in kw_lower):
            score += 2.5
        if tok in brief_tokens:
            score += 1.5
        elif tok in brief_l:
            score += 0.8

    for etok in expanded_tokens:
        if etok in direct_tokens:
            continue
        if etok in name_tokens:
            score += 3.0
        elif etok in kw_tokens:
            score += 2.5
        elif etok in brief_tokens:
            score += 0.8

    return round(score, 3)


def _which_with_local_bin(binary: str, local_bin: str = "~/.local/bin") -> str | None:
    if not binary:
        return None
    if os.sep in binary or binary.startswith("~"):
        bp = Path(os.path.expanduser(binary))
        return str(bp) if bp.is_file() else None
    found = shutil.which(binary)
    if found:
        return found
    cand = Path(os.path.expanduser(local_bin)) / binary
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return None


def _discover_skill_roots(explicit_roots: list[str]) -> list[str]:
    if explicit_roots:
        return [str(Path(os.path.expanduser(r)).resolve()) for r in explicit_roots]
    candidates: list[Path] = []
    if SKILL_ROOT.parent.is_dir():
        candidates.append(SKILL_ROOT.parent)
    for raw in (
        "~/.codex/skills",
        "~/neon-library/skills",
        "~/.agents/skills",
        "~/workspace/custom-skills",
        "/opt/muse/skills",
    ):
        p = Path(os.path.expanduser(raw))
        if p.is_dir():
            candidates.append(p.resolve())
    seen: set[str] = set()
    roots: list[str] = []
    for c in candidates:
        s = str(c)
        if s not in seen:
            seen.add(s)
            roots.append(s)
    return roots


def _ensure_local_index(
    index_dir: Path,
    skill_roots: list[str],
    local_bin: str,
    tools_dir: str,
    mcp_index_path: Path | None,
    refresh: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    index_dir.mkdir(parents=True, exist_ok=True)
    skills_file = index_dir / "skills.json"
    cli_file = index_dir / "cli.json"
    if refresh or not skills_file.is_file() or not cli_file.is_file():
        argv = ["--out", str(index_dir), "--local-bin", local_bin, "--tools-dir", tools_dir]
        for r in skill_roots:
            argv.extend(["--skills-root", r])
        if mcp_index_path and mcp_index_path.is_file():
            argv.extend(["--mcp-index", str(mcp_index_path)])
        tool_index.main(argv)
    skills = json.loads(skills_file.read_text(encoding="utf-8")) if skills_file.is_file() else []
    clis = json.loads(cli_file.read_text(encoding="utf-8")) if cli_file.is_file() else []
    return skills, clis


def _validate_no_literal_secrets(items: list[dict[str, Any]], source: Path) -> None:
    for item in items:
        if not isinstance(item, dict):
            continue
        bad = [k for k in item if k.lower() in FORBIDDEN_SECRET_KEYS and item[k]]
        if bad:
            raise RegistrySecurityError(
                f"Registry {source} entry {item.get('name', '?')!r} contains forbidden "
                f"literal credential key(s): {', '.join(bad)}. Use token_env/url_env/env_vars instead."
            )


def _load_single_registry(path: Path) -> dict[str, list[dict[str, Any]]]:
    if not path.is_file():
        return {"mcps": [], "clis": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"mcps": [], "clis": []}
    mcps = data.get("mcps") if isinstance(data.get("mcps"), list) else []
    clis = data.get("clis") if isinstance(data.get("clis"), list) else []
    _validate_no_literal_secrets(mcps, path)
    _validate_no_literal_secrets(clis, path)
    return {"mcps": mcps, "clis": clis}


def _load_registry(path: Path, user_overlay: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    base = _load_single_registry(path)
    if user_overlay is None or user_overlay.resolve() == path.resolve():
        return base
    overlay = _load_single_registry(user_overlay)
    merged_mcps = {m["name"]: m for m in base["mcps"] if isinstance(m, dict) and m.get("name")}
    for m in overlay["mcps"]:
        if isinstance(m, dict) and m.get("name"):
            merged_mcps[m["name"]] = m
    merged_clis = {c["name"]: c for c in base["clis"] if isinstance(c, dict) and c.get("name")}
    for c in overlay["clis"]:
        if isinstance(c, dict) and c.get("name"):
            merged_clis[c["name"]] = c
    return {"mcps": list(merged_mcps.values()), "clis": list(merged_clis.values())}


def _list_tools_in_dir(server_dir: Path) -> list[str]:
    tools_dir = server_dir / "tools"
    if not tools_dir.is_dir():
        return []
    try:
        return sorted(p.name for p in tools_dir.iterdir() if p.is_file())
    except OSError:
        return []


def _is_readable_mcpfs_server(mcpfs_root: Path, server_name: str) -> bool:
    srv_dir = mcpfs_root / server_name
    if not srv_dir.is_dir():
        return False
    return bool(_list_tools_in_dir(srv_dir))


def _is_snapshot_fresh(snap_dir: Path, max_age_hours: float) -> bool:
    manifest_path = snap_dir / "manifest.json"
    if not manifest_path.is_file():
        return False
    if max_age_hours <= 0:
        return True
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        gen_at = data.get("generatedAt")
        if not isinstance(gen_at, str) or not gen_at:
            return False
        dt = datetime.fromisoformat(gen_at.replace("Z", "+00:00"))
        age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        return age_hours <= max_age_hours
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _check_missing_env(spec: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    for key in ("token_env", "url_env"):
        var = spec.get(key)
        if isinstance(var, str) and var and not os.environ.get(var):
            missing.append(var)
    for var in spec.get("env_vars") or []:
        if isinstance(var, str) and var and not os.environ.get(var):
            missing.append(var)
    return list(dict.fromkeys(missing))


def _mount_one_mcp(
    spec: dict[str, Any],
    mcpfs_root: Path,
    mount_root: Path,
    backend: str,
    dry_run: bool,
    refresh: bool,
    max_age_hours: float,
) -> dict[str, Any]:
    name = spec["name"]
    base_rec: dict[str, Any] = {
        "name": name,
        "transport": spec.get("transport", "http"),
        "brief": spec.get("brief", ""),
    }

    if backend in ("auto", "mcpfs") and _is_readable_mcpfs_server(mcpfs_root, name):
        srv_dir = mcpfs_root / name
        tools = _list_tools_in_dir(srv_dir)
        base_rec.update({
            "status": "reused_mcpfs",
            "path": str(srv_dir),
            "tools_dir": str(srv_dir / "tools"),
            "search_cmd": str(mcpfs_root / "search") if (mcpfs_root / "search").is_file() else None,
            "tools_count": len(tools),
            "tools_sample": tools[:8],
        })
        return base_rec

    missing_env = _check_missing_env(spec)
    if missing_env:
        base_rec.update({"status": "skipped_missing_env", "missing_env": missing_env})
        return base_rec

    req_bin = spec.get("require_bin")
    if spec.get("transport") == "stdio":
        cmd = spec.get("command") or []
        if req_bin and not _which_with_local_bin(req_bin):
            base_rec.update({"status": "skipped_missing_bin", "missing_bin": req_bin})
            return base_rec
        if not cmd:
            base_rec.update({"status": "failed", "error": "empty stdio command"})
            return base_rec

    snap_dir = mount_root / name
    if dry_run:
        base_rec.update({
            "status": "planned",
            "target_path": str(snap_dir),
            "planned_backend": "materialize" if backend != "mcpfs" else "mcpfs",
        })
        return base_rec

    if backend in ("auto", "materialize") and not refresh and _is_snapshot_fresh(snap_dir, max_age_hours):
        tools = _list_tools_in_dir(snap_dir)
        base_rec.update({
            "status": "reused_materialized",
            "path": str(snap_dir),
            "tools_dir": str(snap_dir / "tools"),
            "search_cmd": str(snap_dir / "search"),
            "tools_count": len(tools),
            "tools_sample": tools[:8],
        })
        return base_rec

    mount_root.mkdir(parents=True, exist_ok=True)
    config: dict[str, Any] = {"transport": spec["transport"]}
    if spec["transport"] == "http":
        config["url"] = spec.get("url")
        if spec.get("url_env"):
            config["url_env"] = spec["url_env"]
        config["token_env"] = spec.get("token_env")
    else:
        config["command"] = list(spec["command"])
    if spec.get("env_vars"):
        config["env_vars"] = list(spec["env_vars"])

    try:
        manifest = mcp_materialize.materialize(
            str(snap_dir),
            config,
            spec.get("extra_resources") or [],
            server_name=name,
        )
        tools = [e["name"] for e in manifest.get("entries", []) if e.get("type") == "tool"]
        base_rec.update({
            "status": "materialized",
            "path": str(snap_dir),
            "tools_dir": str(snap_dir / "tools"),
            "search_cmd": str(snap_dir / "search"),
            "tools_count": len(tools),
            "tools_sample": tools[:8],
        })
    except Exception as exc:
        base_rec.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    return base_rec


def _resolve_cli(spec: dict[str, Any], local_bin: str = "~/.local/bin") -> dict[str, Any]:
    name = spec["name"]
    binary = spec.get("bin") or name
    found = _which_with_local_bin(binary, local_bin=local_bin)
    if found:
        return {
            "name": name,
            "status": "available",
            "command": [found],
            "brief": spec.get("brief", ""),
        }
    lazy_cmd = spec.get("lazy_cmd")
    if isinstance(lazy_cmd, list) and lazy_cmd:
        runner = _which_with_local_bin(lazy_cmd[0], local_bin=local_bin)
        if runner:
            return {
                "name": name,
                "status": "lazy_ready",
                "command": [runner, *lazy_cmd[1:]],
                "brief": spec.get("brief", ""),
            }
    return {
        "name": name,
        "status": "missing",
        "command": None,
        "brief": spec.get("brief", ""),
    }


def get_status(
    registry_path: Path = DEFAULT_REGISTRY,
    user_overlay: Path | None = DEFAULT_USER_REGISTRY,
    mcpfs_root: Path | None = None,
    mount_root: Path | None = None,
    index_dir: Path | None = None,
) -> dict[str, Any]:
    mcpfs_root = mcpfs_root or Path(os.path.expanduser("~/mcp"))
    mount_root = mount_root or Path(os.path.expanduser("~/mcpfs-mounts"))
    index_dir = index_dir or Path(os.path.expanduser("~/.cache/tool-library"))

    registry = _load_registry(registry_path, user_overlay=user_overlay)
    active_mcpfs = []
    if mcpfs_root.is_dir():
        for child in sorted(mcpfs_root.iterdir()):
            if child.is_dir() and child.name not in ("tools", "resources", "skills"):
                tools = _list_tools_in_dir(child)
                if tools:
                    active_mcpfs.append({"name": child.name, "path": str(child), "tools_count": len(tools)})

    materialized = []
    if mount_root.is_dir():
        for child in sorted(mount_root.iterdir()):
            if child.is_dir() and (child / "manifest.json").is_file():
                tools = _list_tools_in_dir(child)
                materialized.append({
                    "name": child.name,
                    "path": str(child),
                    "tools_count": len(tools),
                    "fresh_7d": _is_snapshot_fresh(child, 168.0),
                })

    return {
        "ok": True,
        "registry_mcp_count": len(registry["mcps"]),
        "registry_cli_count": len(registry["clis"]),
        "user_overlay_present": bool(user_overlay and user_overlay.is_file()),
        "active_mcpfs_servers": active_mcpfs,
        "materialized_snapshots": materialized,
        "index_cache_ready": (index_dir / "skills.json").is_file() and (index_dir / "cli.json").is_file(),
    }


def select_and_mount(
    query: str,
    domain: str | None = None,
    registry_path: Path = DEFAULT_REGISTRY,
    user_overlay: Path | None = DEFAULT_USER_REGISTRY,
    index_dir: Path | None = None,
    skill_roots: list[str] | None = None,
    local_bin: str = "~/.local/bin",
    tools_dir: str = "~/workspace/tools",
    mcpfs_root: Path | None = None,
    mount_root: Path | None = None,
    backend: str = "auto",
    max_skills: int = 5,
    max_mcp: int = 3,
    max_cli: int = 5,
    min_skill_score: float = 1.5,
    min_mcp_score: float = 2.0,
    min_cli_score: float = 1.5,
    max_age_hours: float = 168.0,
    dry_run: bool = False,
    refresh: bool = False,
    explicit_mcps: list[str] | None = None,
) -> dict[str, Any]:
    index_dir = index_dir or Path(os.path.expanduser("~/.cache/tool-library"))
    mcpfs_root = mcpfs_root or Path(os.path.expanduser("~/mcp"))
    mount_root = mount_root or Path(os.path.expanduser("~/mcpfs-mounts"))
    roots = _discover_skill_roots(skill_roots or [])

    registry = _load_registry(registry_path, user_overlay=user_overlay)
    mcp_index_path = mount_root / "INDEX.json"
    skills_idx, clis_idx = _ensure_local_index(
        index_dir, roots, local_bin, tools_dir, mcp_index_path, refresh=refresh
    )

    direct_tokens, expanded_tokens = _expand_bilingual_tokens(query)
    has_query = bool(query.strip())

    skill_floor = min_skill_score if has_query else 0.0
    scored_skills = []
    for entry in skills_idx:
        s_domain = entry.get("domain", "other")
        score = _score_capability(
            entry["name"],
            entry.get("brief", ""),
            [s_domain],
            [s_domain],
            query,
            direct_tokens,
            expanded_tokens,
            domain,
        )
        if score >= skill_floor and score > 0:
            scored_skills.append((score, entry))
    scored_skills.sort(key=lambda x: (-x[0], x[1]["name"]))
    selected_skills = [
        {
            "name": e["name"],
            "domain": e.get("domain", "other"),
            "score": sc,
            "skill_md": str(Path(e["path"]) / "SKILL.md"),
            "brief": e.get("brief", ""),
        }
        for sc, e in scored_skills[:max_skills]
    ]

    mcp_specs = list(registry["mcps"])
    known_names = {m["name"] for m in mcp_specs}
    if mcpfs_root.is_dir():
        for child in sorted(mcpfs_root.iterdir()):
            if child.is_dir() and child.name not in ("tools", "resources", "skills") and child.name not in known_names:
                if _is_readable_mcpfs_server(mcpfs_root, child.name):
                    mcp_specs.append({
                        "name": child.name,
                        "transport": "http",
                        "domains": ["other"],
                        "keywords": [child.name],
                        "brief": f"Active mcpfs server mounted at {child}",
                    })

    if explicit_mcps:
        by_name = {m["name"]: m for m in mcp_specs}
        chosen_mcps = [(100.0, by_name[n]) for n in explicit_mcps if n in by_name]
    else:
        mcp_floor = min_mcp_score if has_query else 0.0
        scored_mcps = []
        for spec in mcp_specs:
            score = _score_capability(
                spec["name"],
                spec.get("brief", ""),
                spec.get("domains") or ["other"],
                spec.get("keywords") or [],
                query,
                direct_tokens,
                expanded_tokens,
                domain,
            )
            if score >= mcp_floor and score > 0:
                scored_mcps.append((score, spec))
        scored_mcps.sort(key=lambda x: (-x[0], x[1]["name"]))
        chosen_mcps = scored_mcps

    mounted_mcps = []
    did_materialize = False
    for sc, spec in chosen_mcps[:max(0, max_mcp)]:
        res = _mount_one_mcp(spec, mcpfs_root, mount_root, backend, dry_run, refresh, max_age_hours)
        res["score"] = sc
        if res["status"] == "materialized":
            did_materialize = True
        mounted_mcps.append(res)

    if did_materialize and not dry_run:
        mcp_materialize.build_index(mount_root)

    cli_by_name: dict[str, dict[str, Any]] = {}
    for c in clis_idx:
        cli_by_name[c["name"]] = {
            "name": c["name"],
            "bin": c["path"],
            "lazy_cmd": None,
            "domains": [tool_index.classify_domain(c["name"], c.get("brief", ""))],
            "keywords": [c["name"]],
            "brief": c.get("brief", ""),
        }
    for c in registry["clis"]:
        cli_by_name[c["name"]] = c

    cli_floor = min_cli_score if has_query else 0.0
    scored_clis = []
    for spec in cli_by_name.values():
        score = _score_capability(
            spec["name"],
            spec.get("brief", ""),
            spec.get("domains") or ["other"],
            spec.get("keywords") or [],
            query,
            direct_tokens,
            expanded_tokens,
            domain,
        )
        if score >= cli_floor and score > 0:
            scored_clis.append((score, spec))
    scored_clis.sort(key=lambda x: (-x[0], x[1]["name"]))
    resolved_clis = []
    for sc, spec in scored_clis[:max_cli]:
        rec = _resolve_cli(spec, local_bin=local_bin)
        rec["score"] = sc
        resolved_clis.append(rec)

    return {
        "ok": True,
        "query": query,
        "domain": domain,
        "selected_skills": selected_skills,
        "mounted_mcps": mounted_mcps,
        "resolved_clis": resolved_clis,
        "guardrails": {
            "max_mcp": max_mcp,
            "selected_mcp_count": len(mounted_mcps),
            "min_mcp_score": min_mcp_score,
            "secrets_on_disk": False,
            "dry_run": dry_run,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Auto-select and mount Skills, MCPs (mcpfs / materialize), and CLIs on demand."
    )
    parser.add_argument("--query", default="", help="Natural language task query (Chinese/English)")
    parser.add_argument("--domain", default=None, help="Optional domain facet filter (e.g. code, infra, docs)")
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY), help="Path to capability-registry.json")
    parser.add_argument("--user-registry", default=str(DEFAULT_USER_REGISTRY), help="Optional user overlay registry")
    parser.add_argument("--index-dir", default="~/.cache/tool-library", help="Cache directory for skills.json/cli.json")
    parser.add_argument("--skills-root", action="append", default=[], help="Skill root directory (repeatable)")
    parser.add_argument("--local-bin", default="~/.local/bin", help="Local bin directory for CLI scanning")
    parser.add_argument("--tools-dir", default="~/workspace/tools", help="Workspace tools directory")
    parser.add_argument("--mcpfs-root", default="~/mcp", help="Active mcpfs FUSE mountpoint")
    parser.add_argument("--mount-root", default="~/mcpfs-mounts", help="Fallback materialized snapshot root")
    parser.add_argument("--backend", choices=("auto", "mcpfs", "materialize"), default="auto")
    parser.add_argument("--max-skills", type=int, default=5)
    parser.add_argument("--max-mcp", type=int, default=3)
    parser.add_argument("--max-cli", type=int, default=5)
    parser.add_argument("--min-skill-score", type=float, default=1.5)
    parser.add_argument("--min-mcp-score", type=float, default=2.0)
    parser.add_argument("--min-cli-score", type=float, default=1.5)
    parser.add_argument("--max-age-hours", type=float, default=168.0)
    parser.add_argument("--mcp", action="append", default=[], help="Explicitly mount named MCP server(s)")
    parser.add_argument("--dry-run", action="store_true", help="Plan selections without mounting")
    parser.add_argument("--refresh", action="store_true", help="Force refresh of local index & snapshots")
    parser.add_argument("--status", action="store_true", help="Show active mcpfs mounts, snapshots, and index status")
    parser.add_argument("--sync-index", action="store_true", help="Rebuild unified skills.json, cli.json, and mcp.json catalog")
    parser.add_argument("--sync-out", default="~/neon-library/tool-index", help="Output directory for --sync-index")
    args = parser.parse_args(argv)

    if args.sync_index:
        import sync_capability_index
        roots = [Path(os.path.expanduser(r)) for r in args.skills_root] if args.skills_root else None
        res = sync_capability_index.sync_index(
            out_dir=Path(os.path.expanduser(args.sync_out)),
            registry_path=Path(os.path.expanduser(args.registry)),
            user_overlay=Path(os.path.expanduser(args.user_registry)),
            skill_roots=roots,
            local_bin=Path(os.path.expanduser(args.local_bin)),
            mcpfs_root=Path(os.path.expanduser(args.mcpfs_root)),
            mount_root=Path(os.path.expanduser(args.mount_root)),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.status:
        res = get_status(
            registry_path=Path(os.path.expanduser(args.registry)),
            user_overlay=Path(os.path.expanduser(args.user_registry)),
            mcpfs_root=Path(os.path.expanduser(args.mcpfs_root)),
            mount_root=Path(os.path.expanduser(args.mount_root)),
            index_dir=Path(os.path.expanduser(args.index_dir)),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not args.query and not args.domain and not args.mcp:
        parser.error("provide --query, --domain, --mcp, --status, or --sync-index")

    result = select_and_mount(
        query=args.query,
        domain=args.domain,
        registry_path=Path(os.path.expanduser(args.registry)),
        user_overlay=Path(os.path.expanduser(args.user_registry)),
        index_dir=Path(os.path.expanduser(args.index_dir)),
        skill_roots=args.skills_root,
        local_bin=args.local_bin,
        tools_dir=args.tools_dir,
        mcpfs_root=Path(os.path.expanduser(args.mcpfs_root)),
        mount_root=Path(os.path.expanduser(args.mount_root)),
        backend=args.backend,
        max_skills=args.max_skills,
        max_mcp=args.max_mcp,
        max_cli=args.max_cli,
        min_skill_score=args.min_skill_score,
        min_mcp_score=args.min_mcp_score,
        min_cli_score=args.min_cli_score,
        max_age_hours=args.max_age_hours,
        dry_run=args.dry_run,
        refresh=args.refresh,
        explicit_mcps=args.mcp or None,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
