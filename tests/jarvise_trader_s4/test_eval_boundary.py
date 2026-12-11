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
