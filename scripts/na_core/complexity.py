"""Two-root source checks for the workflow gate."""
import ast
import json
from pathlib import Path


def _spans(node, parents=()):
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        parents += (node.name,)
        if not isinstance(node, ast.ClassDef):
            yield ".".join(parents), node.end_lineno - node.lineno + 1
    for child in ast.iter_child_nodes(node):
        yield from _spans(child, parents)


def _scripts_dir(root: Path) -> Path:
    for rel in ("scripts", "_scripts"):
        candidate = root / rel
        if candidate.is_dir():
            return candidate
    return root / "scripts"


def source_checks(core_root, tool_library_root):
    core = Path(core_root) if core_root else Path(__file__).resolve().parents[2]
    sibling = core.parent / "tool-library"
    roots = {"neon-astra-dev-team": core}
    tools = Path(tool_library_root) if tool_library_root is not None else sibling
    tool_status = "not_present_skipped"
    if tool_library_root is not None or tools.exists() or tools.is_symlink():
        roots["tool-library"] = tools
        tool_status = "present" if tools.is_dir() else "invalid"
    core_scripts = _scripts_dir(core)
    init = core_scripts / "na_core/__init__.py"
    issues, imports = [], []
    oversized = {}
    try:
        tree = ast.parse(init.read_bytes())
        if any(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(tree)):
            imports.append("na_core/__init__.py must be import-free")
        baseline = json.loads((core_scripts / "complexity_baseline.json").read_text())
        if not isinstance(baseline, dict) or not baseline or any(
            type(v) is not int or v <= 100 or "::" not in k for k, v in baseline.items()
        ):
            raise ValueError("invalid complexity baseline")
        for name, root in roots.items():
            scripts_dir = _scripts_dir(root)
            sources = sorted(scripts_dir.rglob("*.py"))
            if not sources:
                raise ValueError(f"missing scripts under {root}")
            for source in sources:
                for path, size in _spans(ast.parse(source.read_bytes(), filename=str(source))):
                    rel_path = source.relative_to(scripts_dir).as_posix()
                    key = f"{name}/scripts/{rel_path}::{path}"
                    if size > 100:
                        oversized[key] = size
                    if size > baseline.get(key, 100):
                        issues.append(f"{key} grew to {size} lines")
    except (OSError, ValueError, SyntaxError) as exc:
        issues.append(str(exc))
    return [
        {"case": "zero_import", "passed": not imports, "failures": imports},
        {"case": "complexity", "passed": not issues, "failures": issues, "oversized": len(oversized),
         "tool_library_status": tool_status},
    ]
