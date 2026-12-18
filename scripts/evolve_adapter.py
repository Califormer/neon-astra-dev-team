#!/usr/bin/env python3
"""Pure-stdlib OpenEvolve adapter for neon-astra-dev-team v4.1.0.

Bridges OpenEvolve (`openevolve-run` / `openevolve-step`) into workflow_runner.py:
  - baseline: validate EVOLVE-BLOCK markers & evaluator, pin baseline score + evaluator SHA-256.
  - run:      run OpenEvolve inside an isolated worktree, independently re-evaluate best candidate,
              enforce improvement gate, write back and optionally commit.
  - verify:   read-only anti-cheat QA gate verifying evaluator immutability & candidate improvement.
"""

from __future__ import annotations

if __package__:
    from .na_core._runtime_guard import assert_runtime_supported
else:
    from na_core._runtime_guard import assert_runtime_supported

assert_runtime_supported()

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__:
    from .na_core.guards import child_environment
    from .na_core.git_exec import git_command
    from .na_core.version import VERSION
else:
    from na_core.guards import child_environment
    from na_core.git_exec import git_command
    from na_core.version import VERSION

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

_EVAL_HARNESS = """
import importlib.util, json, math, sys
from pathlib import Path

eval_path = Path(sys.argv[1]).resolve()
prog_path = Path(sys.argv[2]).resolve()
spec = importlib.util.spec_from_file_location("_na_evolve_eval", str(eval_path))
if spec is None or spec.loader is None:
    raise RuntimeError(f"cannot load evaluator: {eval_path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
fn = getattr(mod, "evaluate", None)
if not callable(fn):
    raise RuntimeError("evaluator must define callable evaluate(program_path)")
result = fn(str(prog_path))
if not isinstance(result, dict):
    raise RuntimeError("evaluate() must return a dict")
score = result.get("combined_score")
if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
    raise RuntimeError(f"invalid combined_score: {score!r}")
safe_metrics = {}
for k, v in result.items():
    if isinstance(v, bool) or isinstance(v, (int, float, str)) or v is None:
        if isinstance(v, float) and not math.isfinite(v):
            continue
        safe_metrics[str(k)] = v
print(json.dumps({"combined_score": float(score), "metrics": safe_metrics}, allow_nan=False))
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_regular_file(path: Path, label: str) -> Path:
    if path.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {path}")
    if not path.is_file():
        raise ValueError(f"{label} not found or not a regular file: {path}")
    return path.resolve()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_evolve_markers(program_path: Path) -> int:
    """Verify at least one balanced EVOLVE-BLOCK-START/END pair exists."""
    text = program_path.read_text(encoding="utf-8")
    depth = 0
    blocks = 0
    for lineno, line in enumerate(text.splitlines(), 1):
        has_start = "EVOLVE-BLOCK-START" in line
        has_end = "EVOLVE-BLOCK-END" in line
        if has_start and has_end:
            raise ValueError(f"both EVOLVE-BLOCK-START and EVOLVE-BLOCK-END on line {lineno}")
        if has_start:
            if depth != 0:
                raise ValueError(f"nested EVOLVE-BLOCK-START on line {lineno}")
            depth = 1
        elif has_end:
            if depth != 1:
                raise ValueError(f"unmatched EVOLVE-BLOCK-END on line {lineno}")
            depth = 0
            blocks += 1
    if depth != 0:
        raise ValueError("unclosed EVOLVE-BLOCK-START in program")
    if blocks < 1:
        raise ValueError("program must contain at least one EVOLVE-BLOCK-START / EVOLVE-BLOCK-END block")
    return blocks


def evaluate_program(evaluator_path: Path, program_path: Path, timeout_seconds: float = 120.0) -> tuple[float, dict[str, Any]]:
    """Run evaluator.evaluate(program_path) in an isolated Python subprocess."""
    env = {**child_environment(), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _EVAL_HARNESS, str(evaluator_path), str(program_path)],
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"evaluator failed (exit {proc.returncode}): {err[-400:]}")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("evaluator produced empty output")
    payload = json.loads(lines[-1])
    score = payload.get("combined_score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score)):
        raise RuntimeError(f"non-finite combined_score: {score!r}")
    return float(score), payload.get("metrics", {})


def _default_state_file(cwd: Path) -> Path:
    env_state = os.environ.get("NA_EVOLVE_STATE")
    if env_state:
        return Path(env_state).expanduser()
    proc = subprocess.run(
        git_command("-C", str(cwd), "rev-parse", "--git-common-dir"), env=child_environment(),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        common = Path(proc.stdout.strip())
        if not common.is_absolute():
            common = (cwd / common).resolve()
        else:
            common = common.resolve()
        if common.name == ".git":
            return common.parent / ".neon-astra" / "evolve-state.json"
    return cwd.resolve() / ".neon-astra" / "evolve-state.json"


def _write_state_atomic(state_path: Path, data: dict[str, Any]) -> None:
    if state_path.is_symlink():
        raise ValueError(f"state file must not be a symlink: {state_path}")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if state_path.parent.is_symlink():
        raise ValueError(f"state directory must not be a symlink: {state_path.parent}")
    fd, tmp_name = tempfile.mkstemp(prefix=".evolve-state-", suffix=".tmp", dir=str(state_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, allow_nan=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, state_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_state(state_path: Path) -> dict[str, Any]:
    if state_path.is_symlink():
        raise ValueError(f"state file must not be a symlink: {state_path}")
    if not state_path.is_file():
        raise ValueError(f"baseline state file not found: {state_path}")
    data = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("evolve state file must be a JSON object")
    bscore = data.get("baseline_score")
    if isinstance(bscore, bool) or not isinstance(bscore, (int, float)) or not math.isfinite(float(bscore)):
        raise ValueError("evolve state missing valid finite baseline_score")
    if not isinstance(data.get("evaluator_sha256"), str) or len(data["evaluator_sha256"]) != 64:
        raise ValueError("evolve state missing valid evaluator_sha256")
    return data


def _resolve_openevolve_bin(explicit: str | None) -> str:
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file() or not os.access(p, os.X_OK):
            raise ValueError(f"openevolve binary not executable: {explicit}")
        return str(p.resolve())
    search_path = f"{Path.home() / '.local' / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"
    found = shutil.which("openevolve-run", path=search_path)
    if not found:
        raise ValueError("openevolve-run not found in PATH or ~/.local/bin")
    return found


def _find_best_program(output_dir: Path, suffix: str) -> Path:
    candidates = [
        output_dir / "best" / f"best_program{suffix}",
        output_dir / f"best_program{suffix}",
    ]
    for cand in candidates:
        if cand.is_file() and not cand.is_symlink():
            return cand
    best_dir = output_dir / "best"
    if best_dir.is_dir():
        for item in sorted(best_dir.iterdir()):
            if item.name.startswith("best_program") and item.suffix != ".json" and item.is_file() and not item.is_symlink():
                return item
    raise RuntimeError(f"OpenEvolve did not produce a best_program file in {output_dir}")


def _check_improved(candidate_score: float, baseline_score: float, min_delta: float, allow_tie: bool) -> bool:
    delta = candidate_score - baseline_score
    if allow_tie:
        return delta >= min_delta
    return delta > min_delta


def cmd_baseline(args: argparse.Namespace) -> int:
    prog = _require_regular_file(Path(args.program), "program")
    ev = _require_regular_file(Path(args.evaluator), "evaluator")
    blocks = validate_evolve_markers(prog)
    score, metrics = evaluate_program(ev, prog, timeout_seconds=args.timeout)
    ev_sha = _sha256_file(ev)
    prog_sha = _sha256_file(prog)
    state_path = Path(args.state_file).expanduser() if args.state_file else _default_state_file(Path.cwd())
    record = {
        "version": VERSION,
        "status": "BASELINE",
        "recorded_at": _now_iso(),
        "program_path": str(prog),
        "evaluator_path": str(ev),
        "program_sha256": prog_sha,
        "evaluator_sha256": ev_sha,
        "evolve_blocks": blocks,
        "baseline_score": score,
        "baseline_metrics": metrics,
    }
    _write_state_atomic(state_path, record)
    print(json.dumps({"ok": True, "state_file": str(state_path), **record}, ensure_ascii=False, allow_nan=False, indent=2))
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    prog = _require_regular_file(Path(args.program), "program")
    ev = _require_regular_file(Path(args.evaluator), "evaluator")
    validate_evolve_markers(prog)
    state_path = Path(args.state_file).expanduser() if args.state_file else _default_state_file(Path.cwd())
    state = _read_state(state_path)

    current_ev_sha = _sha256_file(ev)
    if current_ev_sha != state["evaluator_sha256"]:
        raise RuntimeError(
            f"evaluator_tampered: SHA-256 changed ({state['evaluator_sha256'][:12]} != {current_ev_sha[:12]})"
        )

    oe_bin = _resolve_openevolve_bin(args.openevolve_bin)
    tmp_dir_obj = None
    if args.output_dir:
        out_dir = Path(args.output_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        tmp_dir_obj = tempfile.TemporaryDirectory(prefix="na-evolve-out-")
        out_dir = Path(tmp_dir_obj.name)

    try:
        cmd = [oe_bin, str(prog), str(ev), "--output", str(out_dir), "--iterations", str(args.iterations)]
        if args.config:
            cfg = _require_regular_file(Path(args.config), "openevolve config")
            cmd.extend(["--config", str(cfg)])
        elif args.mode == "codex_cli":
            cmd.extend(["--provider", "codex_cli", "--profile", args.profile])

        env = {**child_environment(), "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=args.timeout,
            stdin=subprocess.DEVNULL,
            env=env,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise RuntimeError(f"openevolve-run failed (exit {proc.returncode}): {err[-400:]}")

        best_path = _find_best_program(out_dir, prog.suffix)
        validate_evolve_markers(best_path)
        best_score, best_metrics = evaluate_program(ev, best_path, timeout_seconds=args.eval_timeout)
        baseline_score = float(state["baseline_score"])
        delta = best_score - baseline_score

        if not _check_improved(best_score, baseline_score, args.min_delta, args.allow_tie):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "no_improvement",
                        "baseline_score": baseline_score,
                        "best_score": best_score,
                        "delta": delta,
                        "min_delta": args.min_delta,
                    },
                    ensure_ascii=False,
                    allow_nan=False,
                    indent=2,
                )
            )
            return EXIT_FAILED

        prog.write_bytes(best_path.read_bytes())
        cand_sha = _sha256_file(prog)

        if args.commit:
            subprocess.run(git_command("add", "--", str(prog)), env=child_environment(), check=True, stdin=subprocess.DEVNULL)
            msg = f"evolve: improve {prog.name} ({baseline_score:.6g} -> {best_score:.6g}, {delta:+.6g})"
            subprocess.run(git_command("commit", "-m", msg), env=child_environment(), check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL)

        updated = dict(state)
        updated.update(
            {
                "status": "IMPROVED",
                "evolved_at": _now_iso(),
                "mode": args.mode,
                "profile": args.profile,
                "iterations": args.iterations,
                "best_score": best_score,
                "delta": delta,
                "best_metrics": best_metrics,
                "candidate_program_sha256": cand_sha,
            }
        )
        _write_state_atomic(state_path, updated)
        print(json.dumps({"ok": True, "state_file": str(state_path), **updated}, ensure_ascii=False, allow_nan=False, indent=2))
        return EXIT_OK
    finally:
        if tmp_dir_obj is not None:
            tmp_dir_obj.cleanup()


def cmd_verify(args: argparse.Namespace) -> int:
    prog = _require_regular_file(Path(args.program), "program")
    ev = _require_regular_file(Path(args.evaluator), "evaluator")
    validate_evolve_markers(prog)
    state_path = Path(args.state_file).expanduser() if args.state_file else _default_state_file(Path.cwd())
    state = _read_state(state_path)

    current_ev_sha = _sha256_file(ev)
    if current_ev_sha != state["evaluator_sha256"]:
        print(
            json.dumps(
                {
                    "ok": False,
                    "verdict": "BLOCKED",
                    "error": "evaluator_tampered",
                    "expected_evaluator_sha256": state["evaluator_sha256"],
                    "actual_evaluator_sha256": current_ev_sha,
                },
                ensure_ascii=False,
                allow_nan=False,
                indent=2,
            )
        )
        return EXIT_FAILED

    cand_score, cand_metrics = evaluate_program(ev, prog, timeout_seconds=args.timeout)
    baseline_score = float(state["baseline_score"])
    delta = cand_score - baseline_score
    if not _check_improved(cand_score, baseline_score, args.min_delta, args.allow_tie):
        print(
            json.dumps(
                {
                    "ok": False,
                    "verdict": "BLOCKED",
                    "error": "no_improvement",
                    "baseline_score": baseline_score,
                    "candidate_score": cand_score,
                    "delta": delta,
                    "evaluator_unchanged": True,
                },
                ensure_ascii=False,
                allow_nan=False,
                indent=2,
            )
        )
        return EXIT_FAILED

    print(
        json.dumps(
            {
                "ok": True,
                "verdict": "PASS",
                "baseline_score": baseline_score,
                "candidate_score": cand_score,
                "delta": delta,
                "evaluator_unchanged": True,
                "evaluator_sha256": current_ev_sha,
                "metrics": cand_metrics,
            },
            ensure_ascii=False,
            allow_nan=False,
            indent=2,
        )
    )
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OpenEvolve adapter for neon-astra-dev-team.")
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    p_base = sub.add_parser("baseline", help="Validate markers and record baseline score + evaluator SHA-256")
    p_base.add_argument("--program", required=True, help="Target program containing EVOLVE-BLOCK markers")
    p_base.add_argument("--evaluator", required=True, help="Evaluator script defining evaluate(program_path)")
    p_base.add_argument("--state-file", default=None, help="Shared JSON state path (default: <repo>/.neon-astra/evolve-state.json)")
    p_base.add_argument("--timeout", type=float, default=120.0, help="Evaluator timeout in seconds")

    p_run = sub.add_parser("run", help="Run OpenEvolve inside a worktree and enforce improvement gate")
    p_run.add_argument("--program", required=True, help="Target program containing EVOLVE-BLOCK markers")
    p_run.add_argument("--evaluator", required=True, help="Pinned evaluator script")
    p_run.add_argument("--mode", choices=("codex_cli", "api"), default="codex_cli")
    p_run.add_argument("--profile", choices=("fast", "daily", "deep", "sprint"), default="daily")
    p_run.add_argument("--config", default=None, help="Optional OpenEvolve YAML config path")
    p_run.add_argument("--iterations", type=int, default=20, help="Evolution iterations")
    p_run.add_argument("--min-delta", type=float, default=0.0, help="Minimum required score improvement")
    p_run.add_argument("--allow-tie", action="store_true", help="Allow best_score >= baseline_score + min_delta")
    p_run.add_argument("--openevolve-bin", default=None, help="Explicit path to openevolve-run executable")
    p_run.add_argument("--output-dir", default=None, help="Optional OpenEvolve output directory")
    p_run.add_argument("--state-file", default=None, help="Shared JSON state path")
    p_run.add_argument("--timeout", type=float, default=1800.0, help="OpenEvolve run timeout in seconds")
    p_run.add_argument("--eval-timeout", type=float, default=120.0, help="Independent re-evaluation timeout")
    p_run.add_argument("--commit", action="store_true", help="Stage and commit improved program in current worktree")

    p_ver = sub.add_parser("verify", help="Read-only anti-cheat QA gate for candidate program")
    p_ver.add_argument("--program", required=True, help="Candidate program path")
    p_ver.add_argument("--evaluator", required=True, help="Candidate evaluator path")
    p_ver.add_argument("--state-file", default=None, help="Shared JSON state path")
    p_ver.add_argument("--min-delta", type=float, default=0.0, help="Minimum required score improvement")
    p_ver.add_argument("--allow-tie", action="store_true", help="Allow candidate_score >= baseline_score + min_delta")
    p_ver.add_argument("--timeout", type=float, default=120.0, help="Evaluator timeout in seconds")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "baseline":
            return cmd_baseline(args)
        if args.command == "run":
            return cmd_run(args)
        return cmd_verify(args)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, allow_nan=False, indent=2), file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
