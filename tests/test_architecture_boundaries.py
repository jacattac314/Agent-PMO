"""Mechanical architecture boundary enforcement for layered `hermes/` packages.

Runs in <1s in CI and prevents agents from re-introducing god-files, upward layer
imports (including lazy function-local imports), cross-adapter coupling, or
third-party dependencies inside the zero-dep kernel.
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERMES_DIR = ROOT / "hermes"

LAYERS: tuple[str, ...] = (
    "kernel",
    "policy",
    "verify",
    "adapters",
    "approvals",
    "control",
    "cli",
)

ALLOWED_LAYER_DEPS: dict[str, frozenset[str]] = {
    "kernel": frozenset(),
    "policy": frozenset({"kernel"}),
    "verify": frozenset({"kernel", "policy"}),
    "adapters": frozenset({"kernel", "policy"}),
    "approvals": frozenset({"kernel", "policy"}),
    "control": frozenset({"kernel", "policy", "verify", "adapters", "approvals"}),
    "cli": frozenset({"kernel", "policy", "verify", "adapters", "approvals", "control"}),
}

STDLIB_MODULES: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}
ZERO_DEP_LAYERS: frozenset[str] = frozenset({"kernel", "policy"})
OPTIONAL_THIRD_PARTY_ALLOWLIST: dict[str, frozenset[str]] = {
    "hermes/policy/rego.py": frozenset({"regopy"}),
}
MAX_LAYER_FILE_LINES = 400


def extract_imports(source: str, *, module_parts: tuple[str, ...]) -> list[str]:
    """Extract every imported module path, including nested function-body imports."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = module_parts[: max(0, len(module_parts) - node.level)]
                target = ".".join((*base, node.module)) if node.module else ".".join(base)
                if target:
                    found.append(target)
                for alias in node.names:
                    if alias.name != "*" and target:
                        found.append(f"{target}.{alias.name}")
            elif node.module:
                found.append(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        found.append(f"{node.module}.{alias.name}")
    return found


def check_source_violations(source: str, *, rel_path: str, layer: str) -> list[str]:
    """Check one layered module for layer-DAG, zero-dep, and cross-adapter violations."""
    violations: list[str] = []
    parts = tuple(Path(rel_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    allowed = ALLOWED_LAYER_DEPS[layer] | {layer}
    imports = extract_imports(source, module_parts=parts)

    for mod in imports:
        mod_parts = mod.split(".")
        top = mod_parts[0]
        if top == "hermes" and len(mod_parts) >= 2:
            target_layer = mod_parts[1]
            if target_layer in ALLOWED_LAYER_DEPS and target_layer not in allowed:
                violations.append(f"{rel_path}: forbidden layer import '{mod}' ({layer} cannot import {target_layer})")
            if layer == "adapters" and target_layer == "adapters" and len(mod_parts) >= 3:
                sibling = mod_parts[2]
                own_mod = Path(rel_path).stem
                if sibling not in ("base", "__init__", own_mod) and own_mod != "__init__":
                    violations.append(f"{rel_path}: cross-adapter import '{mod}' (adapters must stay isolated)")
        elif layer in ZERO_DEP_LAYERS and top not in ("hermes", "assurance") and top not in STDLIB_MODULES:
            extra_ok = OPTIONAL_THIRD_PARTY_ALLOWLIST.get(rel_path, frozenset())
            if top not in extra_ok:
                violations.append(f"{rel_path}: forbidden third-party import '{mod}' in zero-dep layer '{layer}'")
    return violations


class ArchitectureBoundaryTests(unittest.TestCase):
    def test_all_seven_layered_packages_and_agent_maps_exist(self) -> None:
        missing: list[str] = []
        for layer in LAYERS:
            pkg = HERMES_DIR / layer
            if not (pkg / "__init__.py").is_file():
                missing.append(f"hermes/{layer}/__init__.py")
            if not (pkg / "AGENTS.md").is_file():
                missing.append(f"hermes/{layer}/AGENTS.md")
        self.assertEqual(missing, [], f"Missing required layer files: {missing}")

    def test_layered_imports_respect_acyclic_dag_and_zero_dep_kernel(self) -> None:
        violations: list[str] = []
        for layer in LAYERS:
            layer_dir = HERMES_DIR / layer
            if not layer_dir.is_dir():
                continue
            for py_file in sorted(layer_dir.rglob("*.py")):
                rel = py_file.relative_to(ROOT).as_posix()
                source = py_file.read_text(encoding="utf-8")
                violations.extend(check_source_violations(source, rel_path=rel, layer=layer))
        self.assertEqual(violations, [], "Architecture boundary violations:\n" + "\n".join(violations))

    def test_layered_modules_stay_under_line_ceiling(self) -> None:
        oversized: list[str] = []
        for layer in LAYERS:
            layer_dir = HERMES_DIR / layer
            if not layer_dir.is_dir():
                continue
            for py_file in sorted(layer_dir.rglob("*.py")):
                line_count = len(py_file.read_text(encoding="utf-8").splitlines())
                if line_count > MAX_LAYER_FILE_LINES:
                    rel = py_file.relative_to(ROOT).as_posix()
                    oversized.append(f"{rel}: {line_count} lines (limit {MAX_LAYER_FILE_LINES})")
        self.assertEqual(oversized, [], "Oversized layered modules:\n" + "\n".join(oversized))

    def test_checker_catches_nested_lazy_upward_import_and_cross_adapter_import(self) -> None:
        lazy_upward = "def sneak():\n    from hermes.control import hub\n    return hub\n"
        v1 = check_source_violations(lazy_upward, rel_path="hermes/kernel/sandbox.py", layer="kernel")
        self.assertTrue(any("forbidden layer import" in v for v in v1), v1)

        third_party = "import fastapi\n"
        v2 = check_source_violations(third_party, rel_path="hermes/kernel/sandbox.py", layer="kernel")
        self.assertTrue(any("forbidden third-party import" in v for v in v2), v2)

        cross_adapter = "from hermes.adapters import codex\n"
        v3 = check_source_violations(cross_adapter, rel_path="hermes/adapters/claude.py", layer="adapters")
        self.assertTrue(any("cross-adapter import" in v for v in v3), v3)


if __name__ == "__main__":
    unittest.main()
