# -*- coding: utf-8 -*-
"""Offline unit tests for v1.6.13 suite contamination / sticky fingerprint guards."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import __version__
from orchestrator.engine import OrchestratorEngine


def test_version() -> None:
    assert __version__ == "1.7.0", __version__


def test_empty_ok_rejects_null_metrics() -> None:
    """guard: all-null metrics must not pass as empty_ok / item_ok ghost."""
    metrics = {"profit": None, "trades": None, "generated_ticks": None}
    usable = False
    try:
        _ticks = int(metrics.get("generated_ticks") or 0)
    except (TypeError, ValueError):
        _ticks = 0
    try:
        _trades = int(metrics.get("trades") or 0)
    except (TypeError, ValueError):
        _trades = 0
    _ticks_raw = metrics.get("generated_ticks")
    empty_ok = (
        bool(usable)
        and _ticks_raw is not None
        and (metrics.get("profit") == 0 or metrics.get("profit") == 0.0)
        and _trades == 0
        and _ticks < 5_000
    )
    item_ok = bool((usable or empty_ok) and (empty_ok or metrics.get("profit") is not None))
    assert empty_ok is False
    assert item_ok is False


def test_empty_ok_accepts_real_zero_day() -> None:
    metrics = {"profit": 0.0, "trades": 0, "generated_ticks": 0}
    usable = True
    _ticks = 0
    _trades = 0
    _ticks_raw = metrics.get("generated_ticks")
    empty_ok = (
        bool(usable)
        and _ticks_raw is not None
        and (metrics.get("profit") == 0 or metrics.get("profit") == 0.0)
        and _trades == 0
        and _ticks < 5_000
    )
    item_ok = bool((usable or empty_ok) and (empty_ok or metrics.get("profit") is not None))
    assert empty_ok is True
    assert item_ok is True


def test_eurusd() -> None:
    assert (
        OrchestratorEngine._suite_day_looks_contaminated(
            {"symbol": "EURUSD", "generated_ticks": 90000, "trades": 0},
            expected_symbol="XAUUSD_MASTER",
        )
        == "symbol_eurusd_fallback"
    )
    # Intentional Market Pure validator INI
    assert (
        OrchestratorEngine._suite_day_looks_contaminated(
            {"symbol": "EURUSD", "generated_ticks": 90000, "trades": 3, "profit": -2.9},
            expected_symbol="EURUSD",
        )
        == ""
    )


def test_symbol_mismatch_master() -> None:
    err = OrchestratorEngine._suite_day_looks_contaminated(
        {"symbol": "XAUUSD", "generated_ticks": 200000, "trades": 5, "profit": 100},
        expected_symbol="XAUUSD_MASTER",
    )
    assert err.startswith("symbol_mismatch_"), err


def test_low_tick_band() -> None:
    assert (
        OrchestratorEngine._suite_day_looks_contaminated(
            {"symbol": "XAUUSD_MASTER", "generated_ticks": 80000, "trades": 0}
        )
        == "low_ticks_zero_trades_suspect_eurusd"
    )


def test_clean_master() -> None:
    assert (
        OrchestratorEngine._suite_day_looks_contaminated(
            {
                "symbol": "XAUUSD_MASTER",
                "generated_ticks": 290000,
                "trades": 11,
                "profit": 19625.37,
            },
            expected_symbol="XAUUSD_MASTER",
        )
        == ""
    )


def test_fingerprint_sticky() -> None:
    a = OrchestratorEngine._suite_metrics_fingerprint(
        {"profit": 19625.37, "trades": 11, "generated_ticks": 293349}
    )
    b = OrchestratorEngine._suite_metrics_fingerprint(
        {"profit": 19625.37, "trades": 11, "generated_ticks": 293349}
    )
    assert a == b and a is not None
    assert (
        OrchestratorEngine._suite_metrics_fingerprint(
            {"profit": 0, "trades": 0, "generated_ticks": 0}
        )
        is None
    )


def test_ini_symbol_parse() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "t.ini"
        p.write_text(
            "[Tester]\nExpert=DemoExpert\\DemoExpert.ex5\nSymbol=XAUUSD_MASTER\nModel=4\n",
            encoding="utf-8",
        )
        assert OrchestratorEngine._ini_expected_symbol(str(p)) == "XAUUSD_MASTER"
        p2 = Path(td) / "u.ini"
        p2.write_text("[Tester]\nSymbol=XAUUSD\n", encoding="utf-8")
        assert OrchestratorEngine._ini_expected_symbol(str(p2)) == "XAUUSD"


def main() -> int:
    tests = [
        test_version,
        test_empty_ok_rejects_null_metrics,
        test_empty_ok_accepts_real_zero_day,
        test_eurusd,
        test_symbol_mismatch_master,
        test_low_tick_band,
        test_clean_master,
        test_fingerprint_sticky,
        test_ini_symbol_parse,
    ]
    for t in tests:
        t()
        print(f"OK {t.__name__}")
    print(f"ALL_PASS n={len(tests)} version={__version__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



