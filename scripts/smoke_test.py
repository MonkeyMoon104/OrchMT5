from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator.config import load_settings
from orchestrator.engine import OrchestratorEngine


def main() -> None:
    eng = OrchestratorEngine(load_settings())
    print("=== health ===")
    print(json.dumps(eng.refresh_health(), indent=2))
    print("=== maintenance enter ===")
    print(json.dumps(eng.maintenance_enter("smoke", reason="smoke_test"), indent=2, default=str))
    blocked = eng.reserve_terminal("agentA", purpose="smoke", bot_id="BotA")
    assert blocked.get("error") == "maintenance", blocked
    print("=== reserve blocked during maintenance OK ===")
    print(json.dumps(eng.maintenance_exit("smoke"), indent=2, default=str))
    print("=== reserve A ===")
    a = eng.reserve_terminal("agentA", purpose="smoke", bot_id="BotA")
    print(json.dumps(a, indent=2, default=str))
    print("=== reserve B (expect FIFO if A took last free) ===")
    b = eng.reserve_terminal("agentB", purpose="smoke", bot_id="BotB")
    print(json.dumps(b, indent=2, default=str))
    print("=== dialogue ===")
    print(json.dumps(eng.dialogue_post("agentA", "I hold a session; B can wait FIFO", topic="smoke"), indent=2, default=str))
    print(json.dumps(eng.dialogue_list(topic="smoke"), indent=2, default=str))
    print("=== enqueue + dispatch ===")
    print(
        json.dumps(
            eng.enqueue_job("agentC", bot_id="BotC", kind="backtest", payload={"day": "2026.09.16"}),
            indent=2,
            default=str,
        )
    )
    print("=== status slim ===")
    print(json.dumps(eng.status(slim=True), indent=2, default=str))
    from orchestrator import __version__ as _ver

    assert eng.status(slim=True).get("version") == _ver
    print("=== ping / activity ===")
    print(json.dumps(eng.ping(), indent=2, default=str))
    print(json.dumps(eng.activity_log(limit=5), indent=2, default=str))
    assert eng.ping().get("version") == _ver
    assert "22500" in str(eng.ping().get("http_hint") or "")

    al = eng.activity_log(limit=20, kind="mcp")
    assert al.get("ok"), al
    tl = eng.tester_last(agent_id="agentPack")
    assert tl.get("ok") or tl.get("error") in ("lease_not_found",), tl
    assert eng.settings.lease_heartbeat_stale_sec == 600, eng.settings.lease_heartbeat_stale_sec
    assert eng.settings.tester_await_mcp_safe_max_sec == 30.0, eng.settings.tester_await_mcp_safe_max_sec
    assert eng.settings.reserve_await_slice_sec == 25.0, eng.settings.reserve_await_slice_sec
    assert eng.settings.suite_await_slice_sec == 25.0, eng.settings.suite_await_slice_sec
    assert eng.settings.tester_stall_sec == 90.0, eng.settings.tester_stall_sec
    assert eng.settings.suite_stall_sec == 120.0, eng.settings.suite_stall_sec

    assert OrchestratorEngine._parse_path_list("a.ini,b.ini\nc.ini") == ["a.ini", "b.ini", "c.ini"]
    assert OrchestratorEngine._parse_path_list('["x.ini","y.ini"]') == ["x.ini", "y.ini"]
    assert OrchestratorEngine._parse_path_list(["p.ini", "q.ini"]) == ["p.ini", "q.ini"]

    bad = {
        "ok": False,
        "is_error": True,
        "text": "Tool 'tester_get_report' tester report for single run not found",
        "data": None,
    }
    assert OrchestratorEngine._report_is_usable(bad, expect_run_id="1") is False
    good = {
        "ok": True,
        "is_error": False,
        "data": {"profit": 12.5, "trades": 1, "run_id": "99", "generated_ticks": 9000},
        "profit": 12.5,
        "trades": 1,
        "run_id": "99",
    }
    assert OrchestratorEngine._report_is_usable(good, expect_run_id="99") is True
    assert OrchestratorEngine._report_is_usable(good, expect_run_id="88") is False
    assert OrchestratorEngine._suite_metrics_from_report(good).get("profit") == 12.5
    nested = {
        "ok": True,
        "raw": {
            "content": [
                {
                    "type": "text",
                    "text": '{"profit": -1.5, "trades": 2, "run_id": "7", "generated_ticks": 100}',
                }
            ]
        },
        "data": None,
    }
    assert OrchestratorEngine._suite_metrics_from_report(nested).get("profit") == -1.5

    assert (
        OrchestratorEngine._suite_day_looks_contaminated(
            {"symbol": "EURUSD", "generated_ticks": 80000, "trades": 0}
        )
        == "symbol_eurusd_fallback"
    )
    assert (
        OrchestratorEngine._suite_day_looks_contaminated(
            {"symbol": "XAUUSD", "generated_ticks": 250000, "trades": 3, "profit": 10},
            expected_symbol="XAUUSD_MASTER",
        )
        == "symbol_mismatch_expected_XAUUSD_MASTER_got_XAUUSD"
    )
    assert (
        OrchestratorEngine._suite_day_looks_contaminated(
            {"symbol": "XAUUSD_MASTER", "generated_ticks": 70000, "trades": 0}
        )
        == "low_ticks_zero_trades_suspect_eurusd"
    )
    assert OrchestratorEngine._suite_day_looks_contaminated(
        {"symbol": "XAUUSD_MASTER", "generated_ticks": 250000, "trades": 2, "profit": 1.5},
        expected_symbol="XAUUSD_MASTER",
    ) == ""
    fp1 = OrchestratorEngine._suite_metrics_fingerprint(
        {"profit": 19625.37, "trades": 11, "generated_ticks": 293349}
    )
    fp2 = OrchestratorEngine._suite_metrics_fingerprint(
        {"profit": 19625.37, "trades": 11, "generated_ticks": 293349}
    )
    assert fp1 == fp2 and fp1 is not None
    assert (
        OrchestratorEngine._suite_metrics_fingerprint(
            {"profit": 0.0, "trades": 0, "generated_ticks": 100}
        )
        is None
    )
    print("=== sticky TTL / extend (v1.6.7 report helpers OK) ===")
    ss = eng.tester_suite_status(agent_id="agentPack")
    assert ss.get("error") in ("suite_id_required", "suite_not_found"), ss

    sa = eng.tester_suite_await(agent_id="agentPack")
    assert sa.get("error") in ("suite_id_required", "suite_not_found"), sa
    assert eng._mcp_safe_slice_cap(600.0, 25.0) <= 30.0

    t0 = __import__("time").time()
    ra = eng.reserve_await(
        "agentWaitSlice",
        purpose="smoke_slice",
        work_kind="compile_and_test",
        terminal_id="official",
        prefer_non_official=False,
        timeout_sec=600.0,
        slice_sec=5.0,
    )
    elapsed = __import__("time").time() - t0
    print(json.dumps({"reserve_await_slice": {k: ra.get(k) for k in (
        "ok", "error", "continue_await", "slice_sec", "deadline_remaining_sec", "hint"
    )}, "elapsed": round(elapsed, 2)}, indent=2, default=str))
    assert elapsed < 20.0, f"reserve_await blocked too long: {elapsed}"
    if not ra.get("ok"):
        assert ra.get("continue_await") is True or ra.get("error") in (
            "timeout",
            "continue_await",
            "maintenance",
            "no_candidate",
            "busy",
            "waiting",
        ), ra
    eng.cancel_wait("agentWaitSlice")
    eng.release_all("agentWaitSlice")
    print("=== sticky TTL / extend (v1.6.6: heartbeat must not wipe) ===")
    if a.get("ok"):
        ext = eng.extend_session("agentA", extra_sec=120)
        print(json.dumps(ext, indent=2, default=str))
        assert ext.get("ok"), ext
        rem_before = int(ext.get("remaining_sec") or 0)
        assert rem_before >= 120, ext
        hb = eng.heartbeat_lease("agentA")
        print(json.dumps({k: hb.get(k) for k in ("ok", "remaining_sec", "remaining_human", "session_ttl_sec")}, indent=2, default=str))
        assert hb.get("ok"), hb
        rem_after = int(hb.get("remaining_sec") or 0)

        assert rem_after >= rem_before - 5, {
            "rem_before": rem_before,
            "rem_after": rem_after,
            "hb": hb,
        }

        with eng._suite_lock:
            eng._suites["suite_smoke"] = {
                "suite_id": "suite_smoke",
                "agent_id": "agentA",
                "terminal_id": (a.get("lease") or {}).get("terminal_id"),
                "status": "finished",
                "finished": True,
                "ok": True,
                "error": None,
                "index": 1,
                "total": 1,
                "started_at": __import__("time").time() - 1,
                "finished_at": __import__("time").time(),
                "results": [
                    {
                        "label": "SMOKE",
                        "run_id": "run_smoke",
                        "profit": 1.0,
                        "trades": 1,
                        "report": {"data": {"profit": 1.0}, "raw": "HUGE"},
                        "report_cached": True,
                    }
                ],
            }
            eng._suite_by_agent["agentA"] = "suite_smoke"
        ss2 = eng.tester_suite_status(agent_id="agentA", suite_id="suite_smoke")
        assert ss2.get("ok"), ss2
        assert ss2.get("include_reports") is False
        assert ss2["results"] and "report" not in ss2["results"][0], ss2["results"][0]
        assert ss2["results"][0].get("profit") == 1.0
        with eng._suite_lock:
            eng._suites.pop("suite_smoke", None)
            eng._suite_by_agent.pop("agentA", None)
    print("=== fanout (may grant 0 if only official online) ===")
    fan = eng.reserve_fanout("agentFan", count=2, work_kind="backtest", purpose="smoke_fan")
    print(json.dumps(fan, indent=2, default=str))
    if fan.get("granted"):
        print(json.dumps(eng.release_all("agentFan"), indent=2, default=str))
    print("=== ready_pack shape ===")
    pack = eng.ready_pack("agentPack", work_kind="backtest", purpose="smoke_pack")
    print(json.dumps({k: pack.get(k) for k in ("ok", "version", "health_summary", "hint")}, indent=2, default=str))

    for aid in ("agentPack", "agentFan", "agentA", "agentB", "agentC"):
        eng.release_all(aid)
        eng.cancel_wait(aid)
    print("OK")


if __name__ == "__main__":
    main()
