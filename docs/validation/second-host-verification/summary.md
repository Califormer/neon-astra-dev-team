# Second-host clean-room PyPI & Bubblewrap verification

English | [简体中文](summary.zh-CN.md)

Independent second-host verification performed on a separate Linux server (`Ubuntu 24.04.2 LTS`, Linux `6.8.0-90-generic` `x86_64`, XFS) with zero local source checkout, installing directly from public PyPI into a clean Python virtual environment.

- **Scope note**: Executed by the same maintainer on a separate physical/cloud host (different OS image, kernel, filesystem, and working Bubblewrap user namespaces). It verifies clean-room PyPI packaging, Bubblewrap sandbox isolation, and end-to-end promotion/blocking outside the development machine; it does not claim an unrelated third-party organization.

## Host runtime (`neon-astra --doctor --json`)

| Check | Result | Detail |
| --- | --- | --- |
| OS / Kernel / FS | PASS | Ubuntu 24.04.2 LTS, Linux `6.8.0-90-generic`, `xfs` |
| Python / SQLite / Git | PASS | Python `3.12.3`, SQLite `3.45.1` (WAL), Git `2.43.0` |
| Bubblewrap (`/usr/bin/bwrap`) | **PASS** | `namespace execution succeeded` (`sandbox_posture.resolved = "bubblewrap"`) |
| Docker | WARN | Unavailable on this host |

## End-to-end Bubblewrap runs (`--require-sandbox --require-review-isolation`)

Tested on a fresh standalone Git repository (`calc.py` + `test_calc.py`) installed from public PyPI:

| Case | Run ID | Policy & Sandbox | Verdict | `main` branch effect | Saved verdict artifact |
| --- | --- | --- | --- | --- | --- |
| Clean change (`add_mul`) | `718b0ce1` | `bubblewrap`, `require_structured_verdict=true`, `require_review_isolation=true` | `PASS` (`DONE`, exit `0`) | Advanced `f1e3d868` -> `abbc200b` | `.neon-astra/review-verdict-718b0ce1.json` |
| Defective change (`add_div`) | `b7455ade` | `bubblewrap`, `require_structured_verdict=true`, `require_review_isolation=true` | `BLOCKED` (`FAILED`, exit `1`, `ZERO_DIVISION`) | Unchanged at `abbc200b` | `.neon-astra/review-verdict-b7455ade.json` |

## Packaging bug caught and fixed before Stable `5.1.1`

- During the clean-room `5.1.1-rc.2` wheel test on this host, `neon-astra-gate --self-test` failed on `zero_import` and `complexity` because `scripts/na_core/complexity.py` hardcoded `core / "scripts/..."`, whereas the PyPI wheel installs scripts under `neon_astra/_scripts/`.
- Fixed in `5.1.1` by resolving both `scripts/` (source checkout) and `_scripts/` (installed wheel) in `complexity.py` and normalizing complexity baseline keys to `scripts/...`, backed by a new regression test in `tests/test_package_release.py` and re-verified on this host with `pip install neon-astra-dev-team==5.1.1` + `neon-astra-gate --self-test`.
