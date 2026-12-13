# -*- coding: utf-8 -*-
"""Offline unit tests for v1.6.16 report settle / dig helpers."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import __version__
from orchestrator.engine import OrchestratorEngine


def test_version() -> None:
    assert __version__ == "1.7.0", __version__


def test_dig_nested_report_profit() -> None:
    blob = {
        "ok": True,
        "report": {
            "data": {"profit": -33.89, "trades": 1, "generated_ticks": 215661},
        },
    }
    m = OrchestratorEngine._suite_metrics_from_report(blob["report"])
    assert m.get("profit") == -33.89
    assert m.get("trades") == 1
    assert m.get("generated_ticks") == 215661


def test_dig_text_json_profit() -> None:
    blob = {
        "text": '{"profit": 12.5, "trades": 2, "generated_ticks": 100}',
        "ok": True,
    }
    m = OrchestratorEngine._suite_metrics_from_report(blob)
    assert m.get("profit") == 12.5
    assert m.get("trades") == 2


def main() -> int:
    tests = [test_version, test_dig_nested_report_profit, test_dig_text_json_profit]
    for fn in tests:
        fn()
    print(f"ALL_PASS n={len(tests)} version={__version__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



