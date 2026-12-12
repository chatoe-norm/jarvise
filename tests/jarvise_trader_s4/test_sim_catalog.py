"""Every settings key read by the simulator is already in the catalog."""

from __future__ import annotations

import ast
from pathlib import Path

from jarvise_trader.catalog import settings_catalog

ROOT = Path(__file__).resolve().parents[2]
EVAL = ROOT / "src" / "jarvise_trader" / "eval"
REQUIRED = frozenset(
    {
        "SIM_TF",
        "SIM_SLIP_BPS",
        "SIM_DECISION_LATENCY_S",
        "ASSIST_FEE_BPS_PER_SIDE",
        "TARGET_R",
        "TP_R_LEVELS",
        "AGENT_CHASE_R",
        "SIM_STOP_FIRST_AMBIGUOUS",
        "SIM_MAX_HOLD_HOURS",
        "SIM_FUNDING_MODE",
        "SIM_FUNDING_INTERVAL_H",
        "EVAL_ENTRY_MODEL",
        "EVAL_EXIT_MODEL",
        "EVAL_PRICE_SOURCE_SIM",
        "EVAL_PRICE_SOURCE_GATES",
        "EVAL_SENS_FEE_BPS",
        "EVAL_SENS_SLIP_BPS",
        "EVAL_CARD_KINDS",
        "EVAL_COHORT",
        "EVAL_REPORT_DECIMALS",
    }
)


def _keys(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == "settings"
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            found.add(node.slice.value)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_decimal_setting"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            found.add(node.args[1].value)
    return found


def test_funding_interval_is_registered_with_its_default_and_bounds() -> None:
    spec = next(row for row in settings_catalog() if row.key == "SIM_FUNDING_INTERVAL_H")
    assert spec.kind == "int"
    assert spec.default == 8
    assert spec.minimum == 1
    assert spec.maximum == 24
    assert spec.unit == "hours"
    assert spec.env == "HERMES_SIM_FUNDING_INTERVAL_H"
    assert "T - interval" in spec.notes


def test_sim_and_arms_only_read_registered_settings() -> None:
    found: set[str] = set()
    for name in ("sim.py", "arms.py"):
        found |= _keys(EVAL / name)
    catalog = {spec.key for spec in settings_catalog()}
    assert REQUIRED <= found
    assert found <= catalog


def test_sim_and_arms_have_no_module_level_mutable_state() -> None:
    for name in ("sim.py", "arms.py"):
        tree = ast.parse((EVAL / name).read_text(encoding="utf-8"))
        assert not any(isinstance(node, ast.Global) for node in ast.walk(tree))
        for node in tree.body:
            value = None
            if isinstance(node, ast.Assign):
                value = node.value
            elif isinstance(node, ast.AnnAssign):
                value = node.value
            assert not isinstance(value, (ast.List, ast.Dict, ast.Set))
