#!/usr/bin/env python3
"""Wave A correctness regressions (no live MT5)."""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import __version__
from orchestrator.config import load_settings
from orchestrator.engine import OrchestratorEngine
from orchestrator.models import Job, JobStatus, Lease
from orchestrator.routing import is_official


def test_version() -> None:
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (1, 7), __version__


def _engine() -> OrchestratorEngine:
    return OrchestratorEngine(load_settings())


def test_routing_mismatch_no_dual_hold() -> None:
    eng = _engine()
    off = eng.settings.official_terminal_id or "official"
    # Plant official lease for agent
    def _plant(st):
        st.leases[off] = Lease(
            terminal_id=off,
            agent_id="agentWaveA",
            purpose="compile",
            bot_id="",
            created_at=time.time(),
            expires_at=time.time() + 3600,
            heartbeat_at=time.time(),
            lease_id="lease_off",
            session=True,
            work_kind="compile",
            queue_seq=1,
        )
        return {"ok": True}

    eng.store.mutate(_plant)
    res = eng.reserve_terminal(
        agent_id="agentWaveA",
        work_kind="backtest",
        prefer_non_official=True,
        allow_official=False,
        allow_multi=False,
        auto_wait=False,
        require_online=False,
        session=True,
    )
    assert res.get("error") == "routing_mismatch_held_lease", res
    # With allow_multi should not return that error (may queue/no_terminal if offline)
    res2 = eng.reserve_terminal(
        agent_id="agentWaveA",
        work_kind="backtest",
        prefer_non_official=True,
        allow_official=False,
        allow_multi=True,
        auto_wait=False,
        require_online=False,
        session=True,
    )
    assert res2.get("error") != "routing_mismatch_held_lease", res2
    eng.release_all("agentWaveA")


def test_session_end_waits_for_zero_leases() -> None:
    eng = _engine()
    box: dict = {}
    event = __import__("threading").Event()
    with eng._session_lock:
        eng._session_waiters["agentFan"] = [(event, box)]
        eng._session_await_state["agentFan"] = {"terminal_id": None, "lease_id": None}
    eng._signal_session_end(
        "agentFan",
        {"reason": "released", "agent_id": "agentFan", "terminal_id": "t1", "lease_id": "l1", "ended_at": time.time()},
        remaining_leases=1,
    )
    assert not event.is_set(), "must not wake agent-global await while leases remain"
    eng._signal_session_end(
        "agentFan",
        {"reason": "released", "agent_id": "agentFan", "terminal_id": "t1", "lease_id": "l1", "ended_at": time.time()},
        remaining_leases=0,
    )
    assert event.is_set()
    assert box.get("remaining_leases") == 0


def test_claim_job_no_steal() -> None:
    eng = _engine()

    def _plant(st):
        st.jobs.clear()
        st.leases["terminal1"] = Lease(
            terminal_id="terminal1",
            agent_id="agentA",
            purpose="test",
            bot_id="",
            created_at=time.time(),
            expires_at=time.time() + 3600,
            heartbeat_at=time.time(),
            lease_id="la",
            session=True,
            work_kind="backtest",
            queue_seq=1,
        )
        st.jobs["job_foreign"] = Job(
            job_id="job_foreign",
            agent_id="agentB",
            kind="backtest",
            work_kind="backtest",
            status=JobStatus.queued,
            created_at=time.time(),
            updated_at=time.time(),
            priority=0,
        )
        return {"ok": True}

    eng.store.mutate(_plant)
    res = eng.claim_job("agentA", terminal_id="terminal1")
    assert res.get("error") == "queue_empty", res
    eng.release_all("agentA")


def test_heartbeat_during_maintenance() -> None:
    eng = _engine()
    off = eng.settings.official_terminal_id or "official"

    def _plant(st):
        st.maintenance.active = True
        st.leases[off] = Lease(
            terminal_id=off,
            agent_id="agentMaint",
            purpose="x",
            bot_id="",
            created_at=time.time(),
            expires_at=time.time() + 100,
            heartbeat_at=time.time(),
            lease_id="lm",
            session=True,
            work_kind="any",
            queue_seq=1,
        )
        return {"ok": True}

    eng.store.mutate(_plant)
    hb = eng.heartbeat_lease("agentMaint", terminal_id=off)
    assert hb.get("ok") is True, hb
    assert hb.get("maintenance_active") is True
    eng.store.mutate(lambda st: setattr(st.maintenance, "active", False) or {"ok": True})
    eng.release_all("agentMaint")


def main() -> int:
    test_version()
    print("OK test_version")
    test_routing_mismatch_no_dual_hold()
    print("OK test_routing_mismatch_no_dual_hold")
    test_session_end_waits_for_zero_leases()
    print("OK test_session_end_waits_for_zero_leases")
    test_claim_job_no_steal()
    print("OK test_claim_job_no_steal")
    test_heartbeat_during_maintenance()
    print("OK test_heartbeat_during_maintenance")
    print(f"ALL_PASS version={__version__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



