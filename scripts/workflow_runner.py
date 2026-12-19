#!/usr/bin/env python3
"""SQLite WAL workflow CLI and compatibility exports for existing runner clients."""

from __future__ import annotations

if __package__:
    from .na_core._runtime_guard import assert_runtime_supported
else:
    from na_core._runtime_guard import assert_runtime_supported

assert_runtime_supported()

import argparse
import decimal
import json
import sqlite3
import sys
from functools import wraps
from pathlib import Path
from typing import Any

if __package__:
    from .na_core import config, doctor, git_cas, ledger, util, orchestrator, self_test, verdict_stream
    from .na_core.version import SCHEMA_VERSION, VERSION
else:
    from na_core import config, doctor, git_cas, ledger, util, orchestrator, self_test, verdict_stream
    from na_core.version import SCHEMA_VERSION, VERSION

RepoLock = ledger.RepoLock
StateStore = ledger.StateStore
EXIT_OK = orchestrator.EXIT_OK
EXIT_FAILED = orchestrator.EXIT_FAILED
EXIT_USAGE = orchestrator.EXIT_USAGE
EXIT_CIRCUIT_BREAKER = orchestrator.EXIT_CIRCUIT_BREAKER
EXIT_MERGE_CONFLICT = orchestrator.EXIT_MERGE_CONFLICT
EXIT_ROLLED_BACK = orchestrator.EXIT_ROLLED_BACK
build_codex_exec_cmd = orchestrator.build_codex_exec_cmd
resolve_codex_bin = orchestrator.resolve_codex_bin
run_self_test = self_test.run_self_test
_git_is_clean = git_cas._git_is_clean


def __getattr__(name: str) -> Any:
    """Keep historical helper imports available without duplicating their implementations."""
    for module in (ledger, verdict_stream, git_cas, orchestrator, self_test):
        if name in vars(module):
            return vars(module)[name]
    raise AttributeError(name)


@wraps(orchestrator.run_workflow)
def run_workflow(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    # Existing callers replace this check on workflow_runner for individual runs.
    kwargs.setdefault("_stage_is_clean", _git_is_clean)
    return orchestrator.run_workflow(*args, **kwargs)


def _control_options(parser):
    parser.add_argument("--fix-loop-mode", choices=config.CONTROL_MODES)
    parser.add_argument("--approve-checkpoint")
    parser.add_argument("--protected-branches", help="Comma-separated branch globs")
    parser.add_argument("--protected-paths", help="Comma-separated repository path globs")
    parser.add_argument("--max-diff-bytes", type=int)
    parser.add_argument("--max-diff-files", type=int)
    parser.add_argument("--lint-cmd")
    parser.add_argument("--distilled-rules", type=Path)
    parser.add_argument("--jev-send-code", action=argparse.BooleanOptionalAction)
    parser.add_argument("--jev-mode", choices=config.JEV_MODES)
    parser.add_argument("--jev-on-error", choices=config.JEV_ERRORS)
    parser.add_argument("--sandbox-backend", choices=("auto", "local", "bubblewrap", "docker", "os-user"))
    parser.add_argument("--docker-image")
    parser.add_argument("--sandbox-user")
    parser.add_argument("--require-sandbox", action="store_true", help="Require isolated verification commands")
    parser.add_argument("--allow-network-fs", action="store_true", help="Accept network filesystem locking risks")
    parser.add_argument("--allow-env", help="Comma-separated names to forward to stage subprocesses")
    parser.add_argument("--control-plane-mode", choices=config.CONTROL_MODES)
    parser.add_argument("--jev-endpoint", "--jev-url")
    parser.add_argument("--jev-model")
    parser.add_argument("--jev-env-file", type=Path)
    parser.add_argument("--jev-timeout-ms", type=int)


def _inspect(args, options, repo, repo_arg, db_path):
    if db_path is None:
        try:
            if not repo.is_dir():
                raise RuntimeError(f"not a directory: {util.safe_utf8_text(str(repo_arg))}")
            db_path = git_cas._git_toplevel(repo) / ".neon-astra" / "state.db"
        except (RuntimeError, OSError) as exc:
            print(json.dumps(util.sanitize_json_obj({"status": "FAILED", "error": f"not a git repository: {exc}"}), ensure_ascii=False, allow_nan=False, indent=2))
            return EXIT_USAGE
    if not db_path.is_file():
        print(json.dumps(util.sanitize_json_obj({"error": f"state database not found: {util.safe_utf8_text(str(db_path))}"}), ensure_ascii=False, allow_nan=False))
        return EXIT_FAILED
    try:
        with StateStore(db_path, read_only=True, hmac_key=ledger.load_audit_key(options.get("audit_hmac_key_file")),
                        audit_anchor_file=options.get("audit_anchor_file")) as store:
            snap = store.inspect_run(args.inspect)
            if not snap:
                print(json.dumps(util.sanitize_json_obj({"error": f"run {args.inspect!r} not found"}), ensure_ascii=False, allow_nan=False))
                return EXIT_FAILED
        print(json.dumps(util.sanitize_json_obj(snap), ensure_ascii=False, allow_nan=False, indent=2))
        return EXIT_OK
    except (sqlite3.Error, RuntimeError, OSError, ValueError, TypeError) as exc:
        print(json.dumps(util.sanitize_json_obj({"error": f"cannot inspect state database: {exc}"}), ensure_ascii=False, allow_nan=False))
        return EXIT_FAILED


def _runner_options(parser):
    parser.epilog = "Use init [--output PATH] [--force] to write a starter TOML file."
    parser.add_argument("--doctor", action="store_true", default=False)
    parser.add_argument("--json", action="store_true", default=False)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--formula", default=None, help="Built-in workflow name or explicit .toml path")
    parser.add_argument("--config", type=Path, default=None, help="TOML defaults and overlays")
    parser.add_argument("--preset", default=None, help="Named preset from the TOML file")
    parser.add_argument("--repo", help="Target git repository path")
    parser.add_argument("--db", help="SQLite WAL path (default: <repo>/.neon-astra/state.db)")
    parser.add_argument("--mode", choices=config.MODES)
    parser.add_argument("--module", dest="modules", action="append", help="Module name for isolated worktree (repeatable)")
    parser.add_argument("--base-branch", help="Base/target branch")
    parser.add_argument("--sync-main", action=argparse.BooleanOptionalAction, help="Fast-forward a clean base from origin on fresh runs")
    parser.add_argument("--query", help="Task query for optional auto-mount-caps discovery")
    parser.add_argument("--clarify-cmd", help="Optional contract check before DESIGN or BASELINE")
    parser.add_argument("--clarify-contract", help="Non-empty regular file with agreed requirements")
    parser.add_argument("--design-cmd", help="Stage 1 DESIGN/BASELINE command")
    parser.add_argument("--dev-cmd", help="Stage 2 BUILD command inside each worktree")
    parser.add_argument("--fallback-dev-cmd", help="One alternate BUILD command on failure before commit")
    parser.add_argument("--test-cmd", help="Required test command on the integrated candidate")
    parser.add_argument("--qa-cmd", help="Additional candidate check after TEST and before REVIEW")
    parser.add_argument("--allow-untested-promote", action=argparse.BooleanOptionalAction, help="Explicitly permit promotion without TEST")
    parser.add_argument("--enforce-claims", action=argparse.BooleanOptionalAction, help="Require every BUILD-modified file to be declared in file_claims")
    parser.add_argument("--require-distinct-reviewer", action=argparse.BooleanOptionalAction, help="Require REVIEW to emit provenance distinct from BUILD actors")
    parser.add_argument("--require-structured-verdict", action=argparse.BooleanOptionalAction,
                        help="Require a complete JSON review verdict (default: enabled for new runs), pinned on resume")
    parser.add_argument("--require-review-isolation", action=argparse.BooleanOptionalAction,
                        help="Require Bubblewrap or Docker for REVIEW, pinned on resume")
    parser.add_argument("--review-block-severity", choices=config.REVIEW_BLOCK_SEVERITIES,
                        help="Minimum finding severity that blocks REVIEW on BLOCKED verdicts: any (default), low, medium, or high; unknown/missing severities always fail closed")
    parser.add_argument("--allow-legacy-verdict", action="store_true", default=False,
                        help="Deprecated alias for --no-require-structured-verdict (legacy regex fallback; scheduled for removal in v6.0.0)")
    parser.add_argument("--require-verified-provenance", action=argparse.BooleanOptionalAction, help="Require every BUILD and REVIEW to have provenance from a direct `codex exec --json` event stream (rejects self-reported custom stdout)")
    parser.add_argument("--module-claim", dest="module_claims_cli", action="append", help="Pre-declare module file/dir claim as module=path (repeatable; sealed before subprocess execution)")
    parser.add_argument("--pr-evidence", help="New Markdown file for a completed promotion")
    parser.add_argument("--review-cmd", help="Stage 3 REVIEW command (runs inside integrated candidate)")
    parser.add_argument("--fallback-review-cmd", help="One alternate REVIEW command on failure without rejection or mutation")
    parser.add_argument("--deploy-check-cmd", help="Post-promote deploy check (safe rollback on fail)")
    parser.add_argument("--builder-adapter", choices=config.ADAPTERS)
    parser.add_argument("--reviewer-adapter", choices=config.ADAPTERS)
    parser.add_argument("--codex-dev-prompt", help="Run local `codex exec` (Astra 6.3) per worktree")
    parser.add_argument("--codex-review-prompt", help="Run read-only `codex exec` (xhigh) on candidate")
    parser.add_argument("--codex-tier", choices=config.CODEX_TIERS)
    parser.add_argument("--codex-model")
    parser.add_argument("--audit-hmac-key-file", type=Path)
    parser.add_argument("--audit-anchor-file", type=Path)
    _control_options(parser)
    parser.add_argument("--trusted-codex-bin", help="Pin the trusted Codex executable to this path")
    parser.add_argument("--trusted-codex-sha256", help="Pin the trusted Codex executable to this SHA-256 digest")
    parser.add_argument("--codex-bin", help="Explicit codex binary path")
    parser.add_argument("--max-wall-seconds", type=float)
    parser.add_argument("--step-timeout-seconds", type=float)
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--max-iterations", type=int, help="Cap uncached stage invocations across resumes (0 disables)")
    parser.add_argument("--max-cost-usd", type=float)
    parser.add_argument("--resume", dest="resume_run_id", help="Resume run_id (or 'latest') from SQLite state.db")
    parser.add_argument("--inspect", nargs="?", const="latest", default=None, help="Inspect run_id (default: latest)")
    parser.add_argument("--keep-worktrees", action=argparse.BooleanOptionalAction)
    parser.add_argument("--allow-noop-stages", action=argparse.BooleanOptionalAction, help="Dry-run mode (never promotes)")
    parser.add_argument("--self-test", action="store_true", default=False, help="Run 24-case live git + SQLite WAL suite")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SQLite WAL autonomous workflow runner for neon-astra-dev-team.",
        argument_default=argparse.SUPPRESS,
    )
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["init"]:
        parser.prog += " init"
        parser.add_argument("--output", type=Path, default=Path("neon-astra.toml"))
        parser.add_argument("--force", action="store_true")
        args = parser.parse_args(argv[1:])
        try:
            config.write_starter(args.output, getattr(args, "force", False))
        except OSError as exc:
            parser.error(f"{exc} (use --force to overwrite an existing file)")
        print(args.output)
        return EXIT_OK
    _runner_options(parser)
    args = parser.parse_args(argv)
    if vars(args).pop("allow_legacy_verdict"):
        if getattr(args, "require_structured_verdict", None) is True:
            parser.error("--allow-legacy-verdict conflicts with --require-structured-verdict")
        args.require_structured_verdict = False
    if getattr(args, "require_structured_verdict", None) is False:
        print("WARNING: legacy regex review verdict fallback enabled (deprecated; scheduled for removal in v6.0.0)", file=sys.stderr)

    cli = {k: v for k, v in vars(args).items() if k not in {"doctor", "json", "formula", "config", "preset", "inspect", "self_test"}}
    try:
        options = config.load_config(args.config, args.preset, cli, formula=args.formula, pin_formula=True)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    if args.self_test:
        report = run_self_test()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return EXIT_OK if report["ok"] else EXIT_FAILED

    try:
        repo_arg = options.pop("repo", ".")
        db = options.pop("db", None)
        repo = Path(repo_arg).expanduser().resolve()
        db_path = Path(db).expanduser().resolve() if db else None
    except (RuntimeError, OSError, ValueError) as exc:
        print(json.dumps(util.sanitize_json_obj({"status": "FAILED", "error": f"invalid path: {exc}"}), ensure_ascii=False, allow_nan=False, indent=2))
        return EXIT_USAGE

    if args.doctor:
        report = doctor.diagnose(repo, db_path, options.get("audit_anchor_file"), options.get("docker_image"),
                                 options.get("allow_network_fs", False))
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            for name, check in report["checks"].items():
                print(check["status"], name, check["detail"])
        return EXIT_OK if report["ok"] else EXIT_FAILED
    if args.json:
        parser.error("--json requires --doctor")

    if args.inspect is not None:
        return _inspect(args, options, repo, repo_arg, db_path)

    cli_claims = options.pop("module_claims_cli", None)
    if cli_claims:
        merged_claims: dict[str, list[str]] = {
            k: list(v) for k, v in (options.get("module_claims") or {}).items()
        }
        for spec in cli_claims:
            if "=" not in spec:
                print(json.dumps({"status": "FAILED", "error": f"invalid --module-claim {spec!r}: expected module=path"}, ensure_ascii=False))
                return EXIT_USAGE
            mod_name, claim_p = spec.split("=", 1)
            mod_name = mod_name.strip()
            claim_p = claim_p.strip()
            if not mod_name or not claim_p:
                print(json.dumps({"status": "FAILED", "error": f"invalid --module-claim {spec!r}: expected module=path"}, ensure_ascii=False))
                return EXIT_USAGE
            merged_claims.setdefault(mod_name, []).append(claim_p)
        options["module_claims"] = merged_claims

    rc, state = run_workflow(repo_path=repo, db_path=db_path, **options)
    print(json.dumps(util.sanitize_json_obj(state), ensure_ascii=False, allow_nan=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
