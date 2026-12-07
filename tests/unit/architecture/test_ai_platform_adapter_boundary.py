"""T-027 checkpoint 2: the adapter package boundary (AC-1, AC-2, AC-9, INV-1, INV-3, INV-18).

AST scans only: no import of the adapter, no litellm call.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

APP = Path(__file__).parents[3] / "app"
ADAPTERS = APP / "ai_platform" / "adapters"
ADAPTER_FILE = ADAPTERS / "litellm_provider.py"
CATALOG_FILE = APP / "ai_platform" / "catalog_data" / "models.json"


def _py_files() -> list[Path]:
    return sorted(APP.rglob("*.py"))


def _is_inside(path: Path, directory: Path) -> bool:
    return directory in path.parents


def _dynamic_import_targets(tree: ast.AST) -> list[str]:
    """String arguments of ``import_module(...)`` and ``__import__(...)`` calls."""
    targets: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        first = node.args[0]
        if name in ("import_module", "__import__") and isinstance(first, ast.Constant):
            targets.append(str(first.value))
    return targets


def _imports_litellm(tree: ast.AST) -> bool:
    if any(t.split(".")[0] == "litellm" for t in _dynamic_import_targets(tree)):
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            a.name.split(".")[0] == "litellm" for a in node.names
        ):
            return True
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and (node.module or "").split(".")[0] == "litellm"
        ):
            return True
    return False


def _references_adapter_package(tree: ast.AST) -> bool:
    if any(
        t == "app.ai_platform.adapters" or t.startswith("app.ai_platform.adapters.")
        for t in _dynamic_import_targets(tree)
    ):
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            # Any relative import that names an "adapters" segment, or imports it by name.
            if node.level > 0 and (
                "adapters" in module.split(".") or any(a.name == "adapters" for a in node.names)
            ):
                return True
            if module == "app.ai_platform.adapters" or module.startswith(
                "app.ai_platform.adapters."
            ):
                return True
            if module == "app.ai_platform" and any(
                alias.name == "adapters" for alias in node.names
            ):
                return True
        if isinstance(node, ast.Import) and any(
            a.name == "app.ai_platform.adapters" or a.name.startswith("app.ai_platform.adapters.")
            for a in node.names
        ):
            return True
    return False


def test_ac1_the_adapter_exists_and_is_the_only_importer_of_litellm() -> None:
    """AC-1, INV-1: the scan is no longer vacuous, and only the adapter package imports litellm."""
    assert ADAPTER_FILE.is_file()
    importers = [
        p for p in _py_files() if _imports_litellm(ast.parse(p.read_text(encoding="utf-8")))
    ]
    assert ADAPTER_FILE in importers
    assert all(_is_inside(p, ADAPTERS) for p in importers), importers


def test_ac9_the_adapter_is_not_referenced_from_any_module_outside_the_adapter_package() -> None:
    """AC-9 (adapter sentence): no other module imports the adapter; the factory is a later task.

    Allowed referrers today: none. The task that adds `build_ai_platform` adds its composition
    root to the allowed set, with the owner's approval.
    """
    allowed_referrers: set[Path] = set()
    offenders = [
        p
        for p in _py_files()
        if not _is_inside(p, ADAPTERS)
        and p not in allowed_referrers
        and _references_adapter_package(ast.parse(p.read_text(encoding="utf-8")))
    ]
    assert not offenders, offenders


def test_ac4_the_package_root_does_not_export_the_adapter() -> None:
    """AC-4 (export list pinned): the adapter is internal to ai_platform."""
    import app.ai_platform as package

    assert hasattr(package, "__all__")
    assert "LiteLlmProvider" not in package.__all__
    assert "adapters" not in package.__all__
    assert not hasattr(package, "LiteLlmProvider")


def test_inv3_ac2_the_adapter_holds_no_catalog_model_name() -> None:
    """INV-3, AC-2: model identifiers reach the adapter only through the request."""
    source = ADAPTER_FILE.read_text(encoding="utf-8")
    models = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))["models"]
    assert models, "the catalog must list models for this scan to mean anything"
    for entry in models:
        assert entry["model"] not in source, entry["model"]


def test_the_adapter_never_reads_the_environment_the_clock_or_the_network_directly() -> None:
    """Spec 11, INV-22: no os, time, datetime, socket, httpx or requests; no environment access."""
    tree = ast.parse(ADAPTER_FILE.read_text(encoding="utf-8"))
    forbidden = {"os", "time", "datetime", "socket", "httpx", "requests", "subprocess"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])
    assert imported & forbidden == set()
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert names & {"environ", "getenv", "environb"} == set()


def test_the_word_token_appears_nowhere_in_the_adapter_source() -> None:
    """Spec 12.1, T-027: unit names carry no 'token'; LiteLLM's field names are built from parts."""
    for path in ADAPTERS.rglob("*.py"):
        assert "token" not in path.read_text(encoding="utf-8").lower(), path


def test_the_adapter_does_not_log_or_print() -> None:
    """INV-18: no logging call, no print, anywhere in the adapter package."""
    for path in ADAPTERS.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                assert name not in {
                    "print",
                    "debug",
                    "info",
                    "warning",
                    "error",
                    "exception",
                    "critical",
                }, (
                    path,
                    node.lineno,
                )
