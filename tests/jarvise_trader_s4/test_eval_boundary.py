"""Import boundaries. The eval package does not import jarvise_assist."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVAL = ROOT / "src" / "jarvise_trader" / "eval"
EXPORTER = ROOT / "src" / "jarvise_assist" / "hermes_eval_export.py"
_FORBIDDEN_EXPORTER = ("venue_window", "quick_live", "jarvise.cli", "signals", "sizing", "execute")


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
    return found


def test_eval_package_does_not_import_assist_or_outcomes_from_history() -> None:
    modules = sorted(EVAL.glob("*.py"))
    assert modules
    for path in modules:
        for name in _imports(path):
            assert "jarvise_assist" not in name
            assert not name.startswith("jarvise.cli")
    history = _imports(EVAL / "history.py")
    assert "jarvise_trader.eval.outcomes" not in history
    cards = _imports(EVAL / "cards.py")
    assert "jarvise_trader.eval.outcomes" not in cards
    exporter = _imports(EXPORTER)
    for token in _FORBIDDEN_EXPORTER:
        assert all(token not in name for name in exporter)


def test_loader_and_validator_do_not_read_the_clock() -> None:
    for name in ("history.py", "cards.py", "outcomes.py", "http_transport.py"):
        text = (EVAL / name).read_text(encoding="utf-8")
        assert "datetime" not in text
        assert "time.time" not in text
    history = (EVAL / "history.py").read_text(encoding="utf-8")
    assert "time.sleep" in history
    exporter = EXPORTER.read_text(encoding="utf-8")
    assert exporter.count("time.time_ns") == 1


def _tree(name: str) -> ast.AST:
    return ast.parse((EVAL / name).read_text(encoding="utf-8"))


def _outcome_imports(tree: ast.AST) -> list[str]:
    """Import forms that would pull the outcome reference into a decision module."""
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib" or alias.name.endswith(".outcomes"):
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = [alias.name for alias in node.names]
            if "importlib" in module or "import_module" in names or "__import__" in names:
                found.append(module or "import_module")
            if module.endswith(".outcomes") or module == "outcomes":
                found.append(module)
            if "outcomes" in names:
                found.append(module or ".")
        elif isinstance(node, ast.Call):
            func = node.func
            called = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else ""
            )
            if called in {"import_module", "__import__"}:
                found.append(called)
    return found


def test_no_eval_module_imports_assist_or_outcomes_except_outcomes_itself() -> None:
    modules = sorted(EVAL.glob("*.py"))
    assert modules
    for path in modules:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert "jarvise_assist" not in node.value
                assert "importlib" not in node.value
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "jarvise_assist" not in alias.name
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "jarvise_assist" not in node.module
                if path.name != "outcomes.py":
                    assert node.module != "outcomes"
                    assert not node.module.endswith(".outcomes")
        if path.name != "outcomes.py":
            assert _outcome_imports(tree) == []


def test_outcome_import_forms_are_rejected() -> None:
    samples = [
        "import jarvise_trader.eval.outcomes",
        "import jarvise_trader.eval.outcomes as outcome_rows",
        "from jarvise_trader.eval import outcomes",
        "from jarvise_trader.eval import outcomes as outcome_rows",
        "from . import outcomes",
        "from .outcomes import parse_outcomes_document",
        "from .outcomes import parse_outcomes_document as parsed",
        "import importlib\nimportlib.import_module('jarvise_trader.eval.outcomes')",
        "from importlib import import_module\nimport_module('jarvise_trader.eval.outcomes')",
        "__import__('jarvise_trader.eval.outcomes')",
    ]
    for source in samples:
        assert _outcome_imports(ast.parse(source)), source
    assert _outcome_imports(ast.parse("from jarvise_trader.eval.cards import EvalCard")) == []


def test_sim_and_arms_do_not_read_the_clock_or_the_environment() -> None:
    for name in ("sim.py", "arms.py"):
        tree = _tree(name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name not in {"datetime", "time", "os"} for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {"datetime", "time", "os"}
            if isinstance(node, ast.Attribute):
                assert node.attr not in {"environ", "getenv", "monotonic"}
            if isinstance(node, ast.Name):
                assert node.id not in {"datetime", "getenv"}
