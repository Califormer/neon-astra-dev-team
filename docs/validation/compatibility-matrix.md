# CLI compatibility

English | [简体中文](compatibility-matrix.zh-CN.md)

| Adapter | Support status | Host evidence | Model protocol evidence | Maximum trust |
| --- | --- | --- | --- | --- |
| Shell | **Supported** | LIVE in three standalone repositories | LIVE deterministic build and review commands | Self-report or none |
| Codex CLI 0.177.4 | **Supported** | LIVE in Python, Node.js, and Go repos plus blinded seeded-defect pilot | LIVE `gpt-6.3-astra` JSONL (verified provenance, distinct session IDs, structured verdicts) | Verified with direct pinned executable and valid session |
| Claude Code | **Experimental (fixture-only)** | LIVE version and help only (`loggedIn: false` on test host) | SYNTHETIC/FIXTURE print and stream results, no authenticated inference | Unverified CLI markers |
| Gemini CLI | **Experimental (fixture-only)** | UNAVAILABLE (not installed on test host) | SYNTHETIC/FIXTURE headless JSON and stream deltas | Unverified init markers or none |

Live Codex evidence covers end-to-end promotion across Python (`76933ab3`), Node.js (`78e9dc41`), and Go (`cc274bb4`) on `5.1.1-rc.2` defaults in [codex-live-multi-repo/summary.md](codex-live-multi-repo/summary.md), the single-case seeded billing defect gate check in [ai-review-real-bug/summary.md](ai-review-real-bug/summary.md), and the 30-pair (60-sample) blinded seeded-defect benchmark in [ai-review-benchmark/summary.md](ai-review-benchmark/summary.md).

The experimental Claude and Gemini fixture pipeline uses temporary executables to exercise Claude builder and Gemini reviewer output through core. It checks usage, budgets, identity, tool and stderr separation, and refusal under verified-only policy. A provider may omit model, session or cost fields. No missing identity is inferred from tool output or prompt text.
