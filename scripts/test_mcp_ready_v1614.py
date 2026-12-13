# -*- coding: utf-8 -*-
"""Offline unit tests for v1.6.14 MCP-ready settle helpers."""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import __version__
from orchestrator.config import load_settings
from orchestrator.engine import OrchestratorEngine
from orchestrator.models import TerminalSpec


def test_version() -> None:
    assert __version__ == "1.7.0", __version__


def _engine() -> OrchestratorEngine:
    eng = OrchestratorEngine(load_settings())
    eng.terminals["fake"] = TerminalSpec(
        id="fake",
        url="http://127.0.0.1:9/mcp",
        token="",
        path=str(ROOT),
        terminal_exe="terminal64.exe",
        role="terminal",
        capabilities=[],
    )
    return eng


def test_wait_mcp_ready_success() -> None:
    eng = _engine()
    with patch(
        "orchestrator.engine.probe_http",
        side_effect=[(False, None, "down"), (True, 12.0, "http_200")],
    ):
        with patch("orchestrator.engine.time.sleep", return_value=None):
            out = eng._wait_terminal_mcp_ready("fake", timeout_sec=10.0, poll_sec=0.1)
    assert out.get("ok") is True
    assert out.get("ready") is True
    assert int(out.get("probes") or 0) >= 2


def test_wait_mcp_ready_timeout() -> None:
    eng = _engine()

    t = {"n": 0.0}

    def fake_now() -> float:
        t["n"] += 3.0
        return t["n"]

    with patch("orchestrator.engine.probe_http", return_value=(False, None, "down")):
        with patch("orchestrator.engine.time.sleep", return_value=None):
            with patch("orchestrator.engine._now", side_effect=fake_now):
                out = eng._wait_terminal_mcp_ready("fake", timeout_sec=5.0, poll_sec=0.1)
    assert out.get("ok") is False
    assert out.get("error") == "mcp_not_ready"


def test_unknown_terminal() -> None:
    eng = _engine()
    out = eng._wait_terminal_mcp_ready("nope", timeout_sec=1.0)
    assert out.get("ok") is False
    assert out.get("error") == "unknown_terminal"


def main() -> int:
    for fn in (
        test_version,
        test_wait_mcp_ready_success,
        test_wait_mcp_ready_timeout,
        test_unknown_terminal,
    ):
        fn()
        print(f"OK {fn.__name__}")
    print(f"ALL_PASS version={__version__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



