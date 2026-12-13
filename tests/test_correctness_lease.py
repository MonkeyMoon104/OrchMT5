"""Golden lease/routing tests (offline)."""
from __future__ import annotations

import time

from orchestrator.config import load_settings
from orchestrator.engine import OrchestratorEngine
from orchestrator.models import Lease


def test_routing_mismatch_held_lease() -> None:
    eng = OrchestratorEngine(load_settings())
    off = eng.settings.official_terminal_id or "official"

    def _plant(st):
        st.leases[off] = Lease(
            terminal_id=off,
            agent_id="agentPytest",
            purpose="compile",
            bot_id="",
            created_at=time.time(),
            expires_at=time.time() + 3600,
            heartbeat_at=time.time(),
            lease_id="lease_off_py",
            session=True,
            work_kind="compile",
            queue_seq=1,
        )
        return {"ok": True}

    eng.store.mutate(_plant)
    res = eng.reserve_terminal(
        agent_id="agentPytest",
        work_kind="backtest",
        prefer_non_official=True,
        allow_official=False,
        allow_multi=False,
        auto_wait=False,
        require_online=False,
        session=True,
    )
    assert res.get("error") == "routing_mismatch_held_lease", res
    eng.release_all("agentPytest")
