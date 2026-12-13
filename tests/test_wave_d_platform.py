"""Wave D platform tests — offline, no live MT5."""
from __future__ import annotations

import json
from pathlib import Path

from orchestrator import __version__
from orchestrator.circuit import TerminalCircuit
from orchestrator.metrics import metrics_payload, metrics_snapshot
from orchestrator.routing import normalize_work_kind
from orchestrator.suite_checkpoint import abort_incomplete_on_boot, write_checkpoint


def test_version_wave_d() -> None:
    assert __version__.startswith("1.7."), __version__


def test_circuit_opens_after_fail_max() -> None:
    c = TerminalCircuit(fail_max=3, reset_sec=60)
    assert not c.is_open("t1")
    assert c.record_failure("t1") is False
    assert c.record_failure("t1") is False
    assert c.record_failure("t1") is True
    assert c.is_open("t1")
    c.record_success("t1")
    assert not c.is_open("t1")


def test_normalize_work_kind() -> None:
    assert normalize_work_kind("BACKTEST") == "backtest"
    assert normalize_work_kind("") == "any"


def test_suite_checkpoint_abort_on_boot(tmp_path: Path, monkeypatch) -> None:
    import orchestrator.suite_checkpoint as sc

    monkeypatch.setattr(sc, "CHECKPOINT_DIR", tmp_path)
    row = {
        "suite_id": "suite_test1",
        "agent_id": "agentX",
        "terminal_id": "terminal1",
        "status": "running",
        "finished": False,
        "index": 2,
        "total": 5,
        "ok_count": 2,
        "fail_count": 0,
        "results": [{"ok": True}],
    }
    path = write_checkpoint(row)
    assert path.exists()
    aborted = abort_incomplete_on_boot()
    assert len(aborted) == 1
    assert aborted[0]["error"] == "aborted_on_restart"
    assert aborted[0]["finished"] is True
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "aborted_on_restart"


def test_metrics_snapshot() -> None:
    snap = metrics_snapshot()
    assert snap.get("ok") is True
    payload, ctype = metrics_payload()
    assert isinstance(payload, (bytes, bytearray))
    assert "text" in ctype or "prometheus" in ctype
