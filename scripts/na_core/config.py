"""Explicit TOML configuration for workflow_runner CLI options."""

from __future__ import annotations

import re
import warnings
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import graph_engine
from .adapters import REGISTRY
from .util import strict_json_loads

JEV_MODES = ("off", "shadow", "advisory")
JEV_ERRORS = ("escalate", "local_fallback")
CONTROL_MODES = ("off", "shadow", "enforce")
MODES = ("standard", "optimization_loop")
CODEX_TIERS = ("low", "medium", "high", "xhigh", "max")
REVIEW_BLOCK_SEVERITIES = ("any", "low", "medium", "high")
ADAPTERS = tuple(REGISTRY)
_TEXT = {
    "builder_adapter", "reviewer_adapter", "review_block_severity",
    "protected_branches", "protected_paths", "lint_cmd", "distilled_rules", "sandbox_backend", "docker_image", "sandbox_user",
    "fix_loop_mode", "jev_mode", "jev_on_error", "allow_env", "jev_url",
    "audit_hmac_key_file", "audit_anchor_file", "control_plane_mode", "jev_endpoint", "jev_model", "jev_env_file",
    "repo", "db", "mode", "base_branch", "query", "design_cmd", "dev_cmd", "review_cmd",
    "deploy_check_cmd", "codex_dev_prompt", "codex_review_prompt", "codex_tier", "codex_model",
    "trusted_codex_bin", "trusted_codex_sha256", "codex_bin", "test_cmd", "qa_cmd", "pr_evidence", "clarify_cmd", "clarify_contract",
    "fallback_dev_cmd", "fallback_review_cmd",
}


def normalize_aliases(options):
    options = dict(options)
    if "control_plane_mode" in options:
        warnings.warn("--control-plane-mode is deprecated, use --fix-loop-mode", FutureWarning, stacklevel=2)
        options.setdefault("fix_loop_mode", options.pop("control_plane_mode"))
    if "jev_url" in options:
        options.setdefault("jev_endpoint", options.pop("jev_url"))
    return options


def _options(table: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(table, dict):
        raise ValueError("workflow configuration must be a TOML table")
    options = {}
    choices = {"builder_adapter": ADAPTERS, "reviewer_adapter": ADAPTERS, "fix_loop_mode": CONTROL_MODES, "jev_mode": JEV_MODES, "jev_on_error": JEV_ERRORS, "control_plane_mode": CONTROL_MODES, "mode": MODES, "codex_tier": CODEX_TIERS, "review_block_severity": REVIEW_BLOCK_SEVERITIES}
    for key, value in table.items():
        name = key.replace("-", "_")
        if name == "module":
            name = "modules"
        if name in _TEXT:
            valid = isinstance(value, str)
        elif name == "modules":
            valid = isinstance(value, list) and all(isinstance(m, str) for m in value)
        elif name in {
            "require_sandbox", "allow_network_fs", "jev_send_code", "allow_noop_stages", "allow_untested_promote", "keep_worktrees", "sync_main",
            "enforce_claims", "require_distinct_reviewer", "require_verified_provenance", "require_structured_verdict", "require_review_isolation",
        }:
            valid = isinstance(value, bool)
        elif name == "module_claims":
            valid = (
                isinstance(value, dict)
                and all(
                    isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) for x in v)
                    for k, v in value.items()
                )
            )
        elif name in {"max_diff_bytes", "max_diff_files", "max_tokens", "max_iterations", "jev_timeout_ms"}:
            valid = type(value) is int
        elif name in {"max_wall_seconds", "step_timeout_seconds", "max_cost_usd"}:
            valid = type(value) in (int, float)
        else:
            raise ValueError(f"unknown workflow option {key!r}")
        if not valid or (name in choices and value not in choices[name]):
            raise ValueError(f"invalid value for workflow option {key!r}")
        options[name] = value
    return normalize_aliases(options)


def _read_config(path: Path, preset: str | None = None) -> dict[str, Any]:
    if path.suffix == ".json":
        config = strict_json_loads(path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("workflow configuration must be a JSON object")
    else:
        import tomllib

        with path.open("rb") as source:
            config = tomllib.load(source)
    graph = {}
    if re.fullmatch(r"4(?:\.\d+)?", str(config.get("schema_version", ""))):
        config.pop("schema_version")
    if "graph" in config or "schema_version" in config:
        if config.get("schema_version") != "5.0" or "graph" not in config:
            raise ValueError("invalid v5 formula schema")
        graph = {"formula_sha256": graph_engine.digest(config), "graph": graph_engine.validate_graph(config.pop("graph"))}
        config.pop("schema_version")
    presets = config.pop("presets", {})
    if not isinstance(presets, dict):
        raise ValueError("presets must be a TOML table")
    options = _options(config.pop("defaults", {}))
    if preset is not None:
        if preset not in presets:
            raise ValueError(f"unknown workflow preset {preset!r}")
        options.update(_options(presets[preset]))
    overlay = config.pop("overlay", {})
    options.update(_options(config))
    options.update(_options(overlay))
    return options | graph


def load_formula(formula: str | Path) -> dict[str, Any]:
    name = str(formula)
    if re.fullmatch(r"[A-Za-z0-9_-]+", name):
        formulas_dir = Path(__file__).resolve().parents[2] / "formulas"
        path = formulas_dir / f"{name}.json"
        if not path.is_file():
            path = formulas_dir / f"{name}.toml"
    elif Path(name).suffix in {".toml", ".json"}:
        path = Path(name).expanduser()
    else:
        raise ValueError(f"invalid workflow formula {name!r}: expected a name or .toml/.json path")
    if not path.is_file():
        raise ValueError(f"workflow formula not found: {name!r}")
    return _read_config(path)


def load_config(
    path: str | Path | None = None,
    preset: str | None = None,
    cli: dict[str, Any] | None = None,
    formula: str | Path | None = None,
    pin_formula: bool = False,
) -> dict[str, Any]:
    """Apply formula defaults, configuration with its selected preset, then CLI flags."""
    if path is None and preset is not None:
        raise ValueError("--preset requires --config")
    options = load_formula(formula) if formula is not None else {}
    if formula is not None and pin_formula and "formula_sha256" not in options:
        options["formula_sha256"] = graph_engine.digest(options)
    config = _read_config(Path(path).expanduser(), preset) if path is not None else {}
    if formula is not None and "graph" in config:
        raise ValueError("graph must have one formula source")
    for layer in (config, normalize_aliases(cli or {})):
        # A higher-priority prompt supersedes a shell command for the same stage.
        for stage in ("dev", "review"):
            if f"codex_{stage}_prompt" in layer:
                options.pop(f"{stage}_cmd", None)
        options.update(layer)
    if (options.get("builder_adapter") or options.get("reviewer_adapter")) and not any(
        options.get(role + "_adapter") == "codex" or options.get("codex_" + stage + "_prompt")
        for role, stage in (("builder", "dev"), ("reviewer", "review"))
    ) and any(k in options for k in ("codex_model", "codex_bin", "codex_tier")):
        raise ValueError("Codex options require a Codex stage")
    return options


@dataclass(frozen=True)
class AuditConfig:
    audit_hmac_key_file: str | Path | None
    audit_anchor_file: str | Path | None


@dataclass(frozen=True)
class BudgetConfig:
    max_wall_seconds: float | None
    step_timeout_seconds: float | None
    max_tokens: int | None
    max_cost_usd: float | None
    max_iterations: int | None


@dataclass(frozen=True)
class FixLoopConfig:
    mode: str


@dataclass(frozen=True)
class JevConfig:
    send_code: bool
    mode: str
    on_error: str
    jev_endpoint: str | None
    jev_model: str
    jev_timeout_ms: int
    jev_env_file: str | Path | None


@dataclass(frozen=True)
class WorkflowRunConfig:
    graph: dict | None
    formula_sha256: str | None
    approve_checkpoint: str | None
    protected_branches: str | None
    protected_paths: str | None
    max_diff_bytes: int | None
    max_diff_files: int | None
    lint_cmd: str | list[str] | None
    distilled_rules: str | Path | None
    allow_env: str
    sandbox_backend: str | None
    require_sandbox: bool
    allow_network_fs: bool
    docker_image: str | None
    sandbox_user: str | None
    repo_path: Path
    mode: str | None
    modules: list[str] | None
    base_branch: str | None
    query: str
    design_cmd: str | list[str] | None
    dev_cmd: str | list[str] | None
    review_cmd: str | list[str] | None
    deploy_check_cmd: str | list[str] | None
    codex_dev_prompt: str | None
    codex_review_prompt: str | None
    codex_tier: str
    codex_model: str
    codex_bin: str | None
    resume_run_id: str | None
    db_path: Path | None
    keep_worktrees: bool
    allow_noop_stages: bool
    sync_main: bool
    fallback_dev_cmd: str | list[str] | None
    fallback_review_cmd: str | list[str] | None
    clarify_cmd: str | list[str] | None
    clarify_contract: str | Path | None
    test_cmd: str | list[str] | None
    qa_cmd: str | list[str] | None
    allow_untested_promote: bool
    pr_evidence: str | Path | None
    enforce_claims: bool
    require_distinct_reviewer: bool
    require_verified_provenance: bool
    trusted_codex_bin: str | Path | None
    trusted_codex_sha256: str | None
    module_claims: dict[str, list[str]] | None
    _stage_is_clean: Callable[[Path], bool]
    audit: AuditConfig
    budget: BudgetConfig
    fix_loop: FixLoopConfig
    jev: JevConfig
    builder_adapter: str | None = None
    reviewer_adapter: str | None = None
    require_structured_verdict: bool | None = None
    require_review_isolation: bool | None = None
    review_block_severity: str | None = None


def select_adapters(cfg):
    changes = {}
    for role, stage in (("builder", "dev"), ("reviewer", "review")):
        name = getattr(cfg, role + "_adapter")
        if name is None:
            continue
        command = getattr(cfg, stage + "_cmd")
        prompt = getattr(cfg, "codex_" + stage + "_prompt")
        if name not in REGISTRY:
            raise ValueError(f"unknown {role} adapter")
        if name != "shell" and command is not None:
            raise ValueError(f"--{role}-adapter {name} conflicts with --{stage}-cmd")
        if name != "codex" and prompt is not None:
            raise ValueError(f"--{role}-adapter {name} conflicts with --codex-{stage}-prompt")
        if name == "shell":
            continue
        review = stage == "review"
        task = (REGISTRY[name].review_prompt if review else
                "Implement the task for module {{module}} and commit your changes.")
        task += "\n" + cfg.query
        if name == "codex":
            if prompt is None:
                changes["codex_" + stage + "_prompt"] = task
        else:
            changes[stage + "_cmd"] = REGISTRY[name].build_command(task, review=review)
    return replace(cfg, **changes)


def write_starter(path: Path, force: bool = False) -> None:
    with path.expanduser().open("w" if force else "x", encoding="utf-8") as target:
        target.write("""# Review commands before passing this file with --config.
# Formula defaults apply first. CLI options override this file.
[defaults]
mode = "standard"
sandbox_backend = "auto"  # Prefer Bubblewrap, then configured local Docker image.
# docker_image = "my-local-checks:latest"
# require_structured_verdict = true  # Default is strict JSON; set false only for legacy plain-text Shell reviewers.
require_sandbox = false  # Require isolated verification, including deploy checks.
# Replace these examples with commands for this repository.
# test_cmd = "python3 -m unittest discover -s tests"
# lint_cmd = "python3 -m compileall -q src"
""")
