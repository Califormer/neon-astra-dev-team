# Contributing

English | [简体中文](CONTRIBUTING.zh-CN.md)

Start from a clean checkout and create a topic branch. Use POSIX, Git, Python 3.11 or newer and SQLite 3.35 or newer. Keep the runtime standard-library only. Run from the repository root as an ordinary user.

```sh
python3 -B -m unittest discover -s tests
python3 -B scripts/verify_workflow_gate.py --self-test
```

The second command also checks a sibling `tool-library`. Use `--tool-library-dir PATH` to select a separate checkout. Run the tool tests there when changing both projects. The Linux CI job exercises native executable pinning. The privileged sandbox smoke test requires a disposable Linux runner with Bubblewrap.

Include a regression test for behavior changes. Keep new functions at 100 lines or fewer and tighten the complexity baseline when existing functions shrink. Update the CLI reference and changelog when behavior changes. Describe what changed, how to reproduce it, and any skipped checks in your pull request.

Keep local configuration, personal details, generated artifacts and credentials out of commits. Follow [SECURITY.md](SECURITY.md) for sensitive reports.
