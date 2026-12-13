#!/usr/bin/env python3
"""v1.7.0: verify critical bugfixes without needing a live MT5 fleet."""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import __version__
from orchestrator.mcp_bridge import _parse_tool_result
from orchestrator.tester_guards import report_is_usable, suite_day_looks_contaminated
from orchestrator.store import StateStore
from orchestrator.models import OrchestratorState, Lease
from orchestrator.processctl import foreground_info, _all_processes


def test_version() -> None:
    assert __version__ == "1.7.0", __version__


def test_mcp_ok_false_not_masked() -> None:
    result = {
        "isError": False,
        "content": [{"type": "text", "text": '{"ok": false, "error": "tester_busy"}'}],
    }
    parsed = _parse_tool_result(result)
    assert parsed["ok"] is False, parsed
    assert parsed.get("error") == "tester_busy"


def test_mcp_ok_true_still_ok() -> None:
    result = {
        "isError": False,
        "content": [{"type": "text", "text": '{"ok": true, "run_id": "abc"}'}],
    }
    parsed = _parse_tool_result(result)
    assert parsed["ok"] is True
    assert parsed.get("run_id") == "abc"


def test_report_usable_requires_run_id() -> None:
    rep = {
        "ok": True,
        "profit": 12.5,
        "trades": 2,
        "generated_ticks": 200000,
        "symbol": "XAUUSD_MASTER",
    }
    assert report_is_usable(rep, expect_run_id="run_123") is False
    rep2 = dict(rep)
    rep2["run_id"] = "run_123"
    # suite_metrics may dig run_id from nested shapes; flat run_id via dig
    wrapped = {"data": rep2}
    # dig_report_payload should find run_id
    assert report_is_usable({"profit": 1, "trades": 1, "generated_ticks": 200000, "run_id": "run_123"}, expect_run_id="run_123")


def test_symbol_missing_contamination() -> None:
    reason = suite_day_looks_contaminated(
        {"profit": 100, "trades": 1, "generated_ticks": 200000},
        expected_symbol="XAUUSD_MASTER",
    )
    assert reason == "symbol_missing", reason


def test_store_quarantine(tmp_path: Path | None = None) -> None:
    base = Path(tempfile.mkdtemp()) if tmp_path is None else tmp_path
    path = base / "state.json"
    path.write_text("{not-json", encoding="utf-8")
    store = StateStore(path)
    assert isinstance(store.state, OrchestratorState)
    baks = list(base.glob("state.json.bak-*"))
    assert baks, "corrupt state should be quarantined"


def test_process_scan_fast() -> None:
    rows = _all_processes(force=True)
    assert isinstance(rows, list)
    assert not any(r.get("error") for r in rows), rows[:1]
    assert any(r.get("pid") for r in rows)
    fg = foreground_info()
    assert fg.get("ok")


def test_touch_lease_preserves_extend() -> None:
    from orchestrator.config import load_settings
    from orchestrator.engine import OrchestratorEngine

    settings = load_settings()
    engine = OrchestratorEngine(settings)
    lease = Lease(
        terminal_id="official",
        agent_id="agentTest",
        purpose="x",
        bot_id="",
        created_at=time.time(),
        expires_at=time.time() + 10_000,
        heartbeat_at=time.time(),
        lease_id="lease_test",
        session=True,
        work_kind="backtest",
        queue_seq=1,
    )
    before = lease.expires_at
    engine._touch_lease(lease)
    assert lease.expires_at >= before


def main() -> int:
    test_version()
    print("OK test_version")
    test_mcp_ok_false_not_masked()
    print("OK test_mcp_ok_false_not_masked")
    test_mcp_ok_true_still_ok()
    print("OK test_mcp_ok_true_still_ok")
    test_report_usable_requires_run_id()
    print("OK test_report_usable_requires_run_id")
    test_symbol_missing_contamination()
    print("OK test_symbol_missing_contamination")
    test_store_quarantine()
    print("OK test_store_quarantine")
    test_process_scan_fast()
    print("OK test_process_scan_fast")
    test_touch_lease_preserves_extend()
    print("OK test_touch_lease_preserves_extend")
    print(f"ALL_PASS version={__version__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



