# CLI compatibility

English | [简体中文](compatibility-matrix.zh-CN.md)

| Adapter | Host evidence | Model protocol evidence | Maximum trust |
| --- | --- | --- | --- |
| Shell | LIVE in three standalone repositories | LIVE deterministic build and review commands | Self-report or none |
| Codex CLI 0.177.4 | LIVE version and exec help | SYNTHETIC/FIXTURE JSONL, no hosted inference | Verified with direct pinned executable and valid session |
| Claude Code 2.1.332 | LIVE version and help only | SYNTHETIC/FIXTURE print and stream results, no authenticated inference | Unverified CLI markers |
| Gemini CLI | UNAVAILABLE (not installed) | SYNTHETIC/FIXTURE headless JSON and stream deltas | Unverified init markers or none |

The fixture pipeline uses temporary executables to exercise Claude builder and Gemini reviewer output through core. It checks usage, budgets, identity, tool and stderr separation, and refusal under verified-only policy. A provider may omit model, session or cost fields. No missing identity is inferred from tool output or prompt text.
