#!/usr/bin/env python3
"""Sync and rebuild unified capability index files (skills.json, cli.json, mcp.json).

Scans local Skill roots (priority: ~/.codex/skills > ~/neon-library/skills > ~/.agents/skills),
CLI binaries (~/.local/bin + ~/neon-tools), and MCP definitions (capability-registry.json,
optional user overlay, ~/.codex/config.toml sanitized metadata, active ~/mcp and ~/mcpfs-mounts).
Pure Python 3 stdlib only. Never writes literal secrets to disk.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
DEFAULT_REGISTRY = SKILL_ROOT / "references" / "capability-registry.json"
DEFAULT_USER_REGISTRY = Path(os.path.expanduser("~/.config/tool-library/registry.json"))

sys.path.insert(0, str(SCRIPT_DIR))
import tool_index  # noqa: E402

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

SECRET_FIELD_PATTERN = re.compile(r"(token|secret|password|api_?key|bearer|authorization)", re.I)


def _which_with_local_bin(binary: str, local_bin: Path) -> str | None:
    if not binary:
        return None
    if os.sep in binary or binary.startswith("~"):
        p = Path(os.path.expanduser(binary))
        return str(p) if p.is_file() else None
    found = shutil.which(binary)
    if found:
        return found
    cand = local_bin / binary
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return None


def _sanitize_url(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    base = url.split("?", 1)[0]
    if "@" in base and "://" in base:
        scheme, rest = base.split("://", 1)
        if "@" in rest.split("/", 1)[0]:
            rest = rest.split("@", 1)[1]
            base = f"{scheme}://{rest}"
    return base


def _extract_cli_brief_safe(entry: Path) -> str:
    brief = tool_index._probe_whitelisted_help(entry.name, str(entry))
    if brief:
        return brief
    brief = tool_index._read_header_comment(str(entry))
    return brief or ""


def _scan_skills_prioritized(roots: list[Path]) -> list[dict[str, Any]]:
    """Scan skill roots in priority order and deduplicate by skill name."""
    by_name: dict[str, dict[str, Any]] = {}
    for root in roots:
        if not root.is_dir():
            continue
        raw_records = tool_index.scan_skills_fs([str(root)])
        entries = tool_index.build_skill_entries(raw_records, {})
        for e in entries:
            name = e["name"]
            if name not in by_name:
                e["sources"] = [str(root)]
                by_name[name] = e
            else:
                if str(root) not in by_name[name]["sources"]:
                    by_name[name]["sources"].append(str(root))
    return sorted(by_name.values(), key=lambda x: x["name"])


def _scan_clis_extended(
    local_bin: Path,
    extra_tool_dirs: list[Path],
    registry_clis: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge scanned binaries in local_bin + extra tool dirs with curated registry CLIs."""
    by_name: dict[str, dict[str, Any]] = {}

    if local_bin.is_dir():
        for entry in sorted(local_bin.iterdir(), key=lambda p: p.name):
            if entry.name.endswith(".old") or entry.name.startswith("."):
                continue
            if not entry.is_file() or not os.access(entry, os.X_OK):
                continue
            brief = _extract_cli_brief_safe(entry)
            by_name[entry.name] = {
                "name": entry.name,
                "path": str(entry),
                "domain": tool_index.classify_domain(entry.name, brief),
                "brief": brief,
                "source": "local_bin",
            }

    for tdir in extra_tool_dirs:
        if not tdir.is_dir():
            continue
        for entry in sorted(tdir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.name.endswith(".old"):
                continue
            if entry.is_file() and (os.access(entry, os.X_OK) or entry.suffix == ".py"):
                if entry.name not in by_name:
                    brief = _extract_cli_brief_safe(entry)
                    by_name[entry.name] = {
                        "name": entry.name,
                        "path": str(entry),
                        "domain": tool_index.classify_domain(entry.name, brief),
                        "brief": brief,
                        "source": str(tdir),
                    }

    for spec in registry_clis:
        name = spec.get("name")
        if not name:
            continue
        binary = spec.get("bin") or name
        resolved = _which_with_local_bin(binary, local_bin)
        existing = by_name.get(name, {})
        by_name[name] = {
            "name": name,
            "path": resolved or existing.get("path") or binary,
            "available": bool(resolved),
            "lazy_cmd": spec.get("lazy_cmd"),
            "domain": (spec.get("domains") or [existing.get("domain", "other")])[0],
            "domains": spec.get("domains") or [existing.get("domain", "other")],
            "keywords": spec.get("keywords") or [name],
            "brief": spec.get("brief") or existing.get("brief", ""),
            "source": "registry+local" if resolved else "registry",
        }

    return sorted(by_name.values(), key=lambda x: x["name"])


def _parse_codex_mcps(codex_config: Path) -> list[dict[str, Any]]:
    """Read MCP server names/commands from ~/.codex/config.toml without copying secret values."""
    if not codex_config.is_file() or tomllib is None:
        return []
    try:
        data = tomllib.loads(codex_config.read_text(encoding="utf-8"))
    except Exception:
        return []
    servers = data.get("mcp_servers")
    if not isinstance(servers, dict):
        return []
    out: list[dict[str, Any]] = []
    for name, cfg in sorted(servers.items()):
        if not isinstance(cfg, dict):
            continue
        cmd = cfg.get("command")
        args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
        url = cfg.get("url")
        env_keys = []
        if isinstance(cfg.get("env"), dict):
            env_keys = [k for k in cfg["env"].keys() if not SECRET_FIELD_PATTERN.search(k)]
        rec: dict[str, Any] = {
            "name": name,
            "transport": "http" if url else "stdio",
            "source": "codex_config",
            "domains": [tool_index.classify_domain(name, str(cmd or url or ""))],
            "keywords": [name],
            "brief": f"Configured Codex MCP server ({'http' if url else 'stdio'}).",
        }
        if url:
            rec["url"] = _sanitize_url(url)
        elif cmd:
            rec["command"] = [str(cmd), *[str(a) for a in args]]
        if env_keys:
            rec["env_vars"] = env_keys
        out.append(rec)
    return out


def _scan_mcps_unified(
    registry_mcps: list[dict[str, Any]],
    codex_config: Path,
    mcpfs_root: Path,
    mount_root: Path,
    local_bin: Path,
) -> list[dict[str, Any]]:
    """Build sanitized mcp.json combining registry, codex config, active ~/mcp, and ~/mcpfs-mounts."""
    by_name: dict[str, dict[str, Any]] = {}

    for spec in registry_mcps:
        name = spec.get("name")
        if not name:
            continue
        transport = spec.get("transport", "http")
        req_bin = spec.get("require_bin")
        bin_ok = True
        if transport == "stdio" and req_bin:
            bin_ok = bool(_which_with_local_bin(req_bin, local_bin))
        rec: dict[str, Any] = {
            "name": name,
            "transport": transport,
            "domains": spec.get("domains") or ["other"],
            "keywords": spec.get("keywords") or [name],
            "brief": spec.get("brief", ""),
            "source": "registry",
            "bin_available": bin_ok,
        }
        if transport == "http":
            rec["url"] = _sanitize_url(spec.get("url"))
            if spec.get("token_env"):
                rec["token_env"] = spec["token_env"]
            if spec.get("url_env"):
                rec["url_env"] = spec["url_env"]
        else:
            rec["command"] = spec.get("command") or []
            if req_bin:
                rec["require_bin"] = req_bin
        by_name[name] = rec

    for c in _parse_codex_mcps(codex_config):
        name = c["name"]
        if name in by_name:
            by_name[name]["in_codex_config"] = True
        else:
            c["in_codex_config"] = True
            by_name[name] = c

    for root, label in ((mcpfs_root, "mcpfs"), (mount_root, "materialized")):
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name in ("tools", "resources", "skills"):
                continue
            tools_dir = child / "tools"
            if not tools_dir.is_dir():
                continue
            tools = sorted(p.name for p in tools_dir.iterdir() if p.is_file())
            if not tools:
                continue
            name = child.name
            if name not in by_name:
                by_name[name] = {
                    "name": name,
                    "transport": "http",
                    "domains": [tool_index.classify_domain(name, "")],
                    "keywords": [name],
                    "brief": f"Mounted MCP server at {child}.",
                    "source": label,
                }
            by_name[name]["mounted_backend"] = label
            by_name[name]["mounted_path"] = str(child)
            by_name[name]["tools_count"] = len(tools)
            by_name[name]["tools_sample"] = tools[:10]

    return sorted(by_name.values(), key=lambda x: x["name"])


def sync_index(
    out_dir: Path,
    registry_path: Path = DEFAULT_REGISTRY,
    user_overlay: Path | None = DEFAULT_USER_REGISTRY,
    skill_roots: list[Path] | None = None,
    local_bin: Path | None = None,
    extra_tool_dirs: list[Path] | None = None,
    codex_config: Path | None = None,
    mcpfs_root: Path | None = None,
    mount_root: Path | None = None,
) -> dict[str, Any]:
    """Rebuild skills.json, cli.json, mcp.json, and catalog-summary.json atomically."""
    import auto_mount_caps

    out_dir.mkdir(parents=True, exist_ok=True)
    local_bin = local_bin or Path(os.path.expanduser("~/.local/bin"))
    codex_config = codex_config or Path(os.path.expanduser("~/.codex/config.toml"))
    mcpfs_root = mcpfs_root or Path(os.path.expanduser("~/mcp"))
    mount_root = mount_root or Path(os.path.expanduser("~/mcpfs-mounts"))

    if skill_roots is None:
        skill_roots = [
            Path(os.path.expanduser(p))
            for p in (
                "~/.codex/skills",
                "~/neon-library/skills",
                "~/.agents/skills",
                "~/workspace/custom-skills",
                "/opt/muse/skills",
            )
        ]

    if extra_tool_dirs is None:
        extra_tool_dirs = [
            Path(os.path.expanduser("~/neon-tools/x-reader/bin")),
            Path(os.path.expanduser("~/workspace/tools")),
        ]

    registry = auto_mount_caps._load_registry(registry_path, user_overlay=user_overlay)

    skills = _scan_skills_prioritized(skill_roots)
    clis = _scan_clis_extended(local_bin, extra_tool_dirs, registry["clis"])
    mcps = _scan_mcps_unified(registry["mcps"], codex_config, mcpfs_root, mount_root, local_bin)

    (out_dir / "skills.json").write_text(json.dumps(skills, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "cli.json").write_text(json.dumps(clis, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "mcp.json").write_text(json.dumps(mcps, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {
        "ok": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "output_dir": str(out_dir),
        "skills_count": len(skills),
        "clis_count": len(clis),
        "mcps_count": len(mcps),
        "skill_roots_scanned": [str(r) for r in skill_roots if r.is_dir()],
        "secrets_on_disk": False,
    }
    (out_dir / "catalog-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rebuild unified skills.json, cli.json, and mcp.json catalog.")
    parser.add_argument("--out", default="~/neon-library/tool-index", help="Output directory for index JSON files")
    parser.add_argument("--registry", default=str(DEFAULT_REGISTRY), help="Path to capability-registry.json")
    parser.add_argument("--user-registry", default=str(DEFAULT_USER_REGISTRY), help="Optional user overlay registry")
    parser.add_argument("--skills-root", action="append", default=[], help="Explicit skill root (repeatable)")
    parser.add_argument("--local-bin", default="~/.local/bin", help="Local CLI bin directory")
    parser.add_argument("--codex-config", default="~/.codex/config.toml", help="Codex config.toml for MCP discovery")
    parser.add_argument("--mcpfs-root", default="~/mcp", help="Active mcpfs FUSE mountpoint")
    parser.add_argument("--mount-root", default="~/mcpfs-mounts", help="Materialized MCP snapshots directory")
    args = parser.parse_args(argv)

    roots = [Path(os.path.expanduser(r)) for r in args.skills_root] if args.skills_root else None
    summary = sync_index(
        out_dir=Path(os.path.expanduser(args.out)),
        registry_path=Path(os.path.expanduser(args.registry)),
        user_overlay=Path(os.path.expanduser(args.user_registry)),
        skill_roots=roots,
        local_bin=Path(os.path.expanduser(args.local_bin)),
        codex_config=Path(os.path.expanduser(args.codex_config)),
        mcpfs_root=Path(os.path.expanduser(args.mcpfs_root)),
        mount_root=Path(os.path.expanduser(args.mount_root)),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
