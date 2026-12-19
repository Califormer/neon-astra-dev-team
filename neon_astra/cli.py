"""Console script entry points for neon-astra-dev-team."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable


def _load_main(module_name: str) -> Callable[[], object]:
    for prefix in ("neon_astra._scripts", "scripts"):
        try:
            mod = importlib.import_module(f"{prefix}.{module_name}")
            return mod.main
        except ImportError:
            continue
    raise ImportError(f"cannot locate {module_name} entry point")


def _run(module_name: str) -> None:
    rc = _load_main(module_name)()
    if isinstance(rc, int):
        raise SystemExit(rc)


def main_runner() -> None:
    _run("workflow_runner")


def main_report() -> None:
    _run("workflow_report")


def main_gate() -> None:
    _run("verify_workflow_gate")


def main_mount() -> None:
    _run("workflow_mount")
