---
name: tool-library
description: Unified CLI, Skill, and fsMCP/MCP capability catalog and on-demand auto-mounter (`auto-mount-caps`, `sync-capability-index`, `tool_index`, `tool_search`, `mcpfs`, `mcp_materialize`). Activate proactively on any non-trivial turn that may benefit from local or remote CLIs, Skills, or fsMCP/MCP servers (code analysis, docs lookup, GitHub repo wiki, browser automation, algorithm evolution, data SQL, media/scraping, cloud/infra ops, or multi-agent planning) to locate and auto-load only the exact needed capabilities without bloating context. Exclude pure general-knowledge Q&A, simple translation, casual chat, or single-line edits whose tools are already loaded.
---

# Tool Library: Unified Capability Directory & Auto-Loader (v3.0)

One-stop capability router for **Skills**, **CLIs**, and **fsMCP / MCP servers** across Gemini and Korea VPS (Codex CLI / Astra 6.3). Keeps context lean by discovering and loading only what the current turn actually needs.

## Every-Turn Auto-Route Protocol

On every user turn, apply this lightweight 3-step decision loop:

1. **Judge Necessity**: Skip `tool-library` on pure Q&A, math, translation, casual chat, or tasks whose exact tools/skills are already active. Trigger it whenever external CLIs, specialized Skills, or fsMCP/MCP servers could improve speed, accuracy, or automation.
2. **Lookup (2-Layer Index)**:
   - **Layer 1 (Zero-latency)**: Match the user's intent against the compact Domain Capability Directory table below.
   - **Layer 2 (Live VPS Search & Mount)**: For unfamiliar, multi-domain, or VPS tasks, run `auto-mount-caps --query "<intent>"` on Korea VPS (prepend `~/.local/bin` to `PATH`) to score all 3 shelves (`selected_skills`, `mounted_mcps`, `resolved_clis`) and auto-mount matching MCPs.
3. **Auto-Load Matched Capabilities**:
   - **Gemini `user:*` Skills**: Load immediately via `lookup_skills`.
   - **VPS Local Skills**: Read `SKILL.md` via VPS `read_file` (or invoke `$<skill>` in Codex CLI).
   - **VPS CLIs**: Execute directly via VPS `run_script(runtime="node")` with `~/.local/bin` in `PATH`.
   - **fsMCP / Materialized MCPs**: Call tools under `~/mcp/<server>/tools/<tool>` (FUSE) or `~/mcpfs-mounts/<server>/tools/<tool>` (no-FUSE fallback).

## Layer 1: Compact Domain Capability Directory

| Domain | Key Skills (Gemini `user:*` / VPS Codex) | Key VPS CLIs (`~/.local/bin`) | fsMCP / MCP Servers |
| :--- | :--- | :--- | :--- |
| **Coding & Architecture** | `neon-astra-dev-team`, `arch-best-practices`, `golang-*`, `rust-*`, `java-springboot-backend`, `ponytail`, `graphify`, `improve-codebase-architecture` | `codex`, `ast-grep`, `graphify`, `repomix`, `rtk`, `ruff`, `go`, `golangci-lint`, `just` | `codebase-memory-mcp`, `graphify`, `deepwiki` |
| **Docs & Library Specs** | `source-driven-development`, `context7-cli`, `grill-with-docs` | `ctx7`, `zk` | `context7`, `context7-local`, `openai-docs`, `cf-docs`, `ms-learn` |
| **Testing, Review & Debug** | `systematic-debugging`, `test-driven-development`, `code-review-and-quality`, `strict-review`, `qa-engineer`, `doubt-driven-development` | `codex`, `rtk`, `dlv`, `govulncheck`, `benchstat`, `promptfoo` | `playwright-mcp`, `sequential-thinking` |
| **Evolution & Research** | `openevolve`, `autoresearch`, `deep-research`, `ultra-plan`, `exploratory-data-analysis`, `citation-management` | `openevolve-run`, `openevolve-step`, `duckdb`, `uvx` | `hf` (needs `HF_TOKEN`), `deepwiki`, `sequential-thinking` |
| **Frontend & Browser** | `impeccable`, `frontend-design`, `vercel-react-best-practices`, `vue3-frontend-engineering`, `agent-browser`, `generate-design` | `opencli`, `npx`, `pnpm` | `playwright-mcp`, `context7` |
| **Data, Media & Infra** | `bigdata-lambda-engineering`, `production-ops-and-ai-guardrails`, `post-quantum-cryptography` | `duckdb`, `yt-dlp`, `restic`, `mcpfs`, `x-intel.py`, `firecrawl-local` | `cf-docs`, `ms-learn` |
| **Writing, Office & Meta** | `prompt-optimizer`, `anti-slop`, `de-aigc-skills`, `docx`, `ppt-master`, `gongwen`, `yao-meta-skill` | `cli-anything-mermaid`, `promptfoo`, `agent-sync` | `sequential-thinking`, `yao-meta-mcp` |

## Layer 2: Live Commands (Korea VPS / Sandbox)

Use the deployed entrypoints on Korea VPS (`~/.local/bin` on `PATH`):

```bash
# 1. Auto-select Skills + CLIs and auto-mount top MCPs (max 3) for a task
auto-mount-caps --query "优化算法代码并查开源仓库架构"

# 2. Dry-run plan (zero side effects, inspect scores & paths first)
auto-mount-caps --query "Cloudflare Workers tunnel docs" --dry-run

# 3. Inspect active ~/mcp mounts, ~/mcpfs-mounts snapshots, and index health
auto-mount-caps --status

# 4. Rebuild unified index (~/.local/bin CLIs + Codex/neon-library/agents skills + MCPs)
sync-capability-index
```

Index output lives at `~/neon-library/tool-index/`:

- `skills.json`: Deduplicated skills across `~/.codex/skills` > `~/neon-library/skills` > `~/.agents/skills`.
- `cli.json`: All executable CLIs in `~/.local/bin`, `~/neon-tools`, and curated registry entries.
- `mcp.json`: Sanitized MCP registry merged with `~/.codex/config.toml` and live `~/mcp` / `~/mcpfs-mounts` status.
- `catalog-summary.json`: Exact counts and last-sync timestamp.

## Security & Anti-Bloat Guardrails

- **Max 3 MCPs per task** (`--max-mcp 3`) with score floors (`--min-mcp-score 2.0`, `--min-skill-score 1.5`, `--min-cli-score 1.5`).
- **Zero secrets on disk**: Never store literal API keys, tokens, or secret URLs in `capability-registry.json`, `mcp.json`, or `~/.config/tool-library/registry.json`. Declare only env var names (`token_env`, `url_env`, `env_vars`); fail-closed `RegistrySecurityError` blocks violations.
- **Reuse first, 7-day TTL**: Reuse live `~/mcp/<srv>` (`mcpfs`) first, then fresh materialized snapshots under `~/mcpfs-mounts/<srv>` (`--max-age-hours 168`).
- **Pure Python 3 stdlib**: All bundled scripts (`auto_mount_caps.py`, `sync_capability_index.py`, `tool_index.py`, `tool_search.py`, `mcp_materialize.py`) require zero third-party packages.

## Bundled References & Scripts

- `references/capability-registry.json`: Curated MCP + CLI whitelist with bilingual keywords.
- `references/library-guide.md`: Detailed `tool_index`, `tool_search`, and `mcp_materialize` manual.
- `references/mcpfs-design-doc.md`: Architecture notes for FUSE `mcpfs` and no-FUSE materialization.
- `scripts/auto_mount_caps.py`: Bilingual capability ranker and on-demand MCP mounter.
- `scripts/sync_capability_index.py`: Unified catalog rebuilder (`skills.json`, `cli.json`, `mcp.json`).
