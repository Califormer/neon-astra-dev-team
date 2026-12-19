# CLI compatibility

English | [简体中文](compatibility-matrix.zh-CN.md)

| Adapter | Host evidence | Model protocol evidence | Maximum trust |
| --- | --- | --- | --- |
| Shell | LIVE in three standalone repositories | LIVE deterministic build and review commands | Self-report or none |
| Codex CLI 0.177.4 | LIVE in Python, Node.js, and Go repos plus live AI bug-block case | LIVE `gpt-6.3-astra` JSONL (verified provenance, distinct session IDs, structured verdicts) | Verified with direct pinned executable and valid session |
| Claude Code 2.1.332 | LIVE version and help only (`loggedIn: false` on test host) | SYNTHETIC/FIXTURE print and stream results, no authenticated inference | Unverified CLI markers |
| Gemini CLI | UNAVAILABLE (not installed on test host) | SYNTHETIC/FIXTURE headless JSON and stream deltas | Unverified init markers or none |

Live Codex evidence covers end-to-end promotion across Python (`72b440a5`), Node.js (`f645e7ca`), and Go (`445eee90`) in [codex-live-multi-repo/summary.md](codex-live-multi-repo/summary.md), plus a live read-only AI reviewer blocking a subtle billing defect that passed unit tests in [ai-review-real-bug/summary.md](ai-review-real-bug/summary.md).

The Claude and Gemini fixture pipeline uses temporary executables to exercise Claude builder and Gemini reviewer output through core. It checks usage, budgets, identity, tool and stderr separation, and refusal under verified-only policy. A provider may omit model, session or cost fields. No missing identity is inferred from tool output or prompt text.
