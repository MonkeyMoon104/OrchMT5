from __future__ import annotations

from typing import Optional

from orchestrator.circuit import FLEET_CIRCUIT
from orchestrator.models import OrchestratorState, TerminalSpec

COMPILE_KINDS = frozenset({"compile", "compile_and_test"})
TEST_KINDS = frozenset({"test", "backtest", "optimize"})
OPTIMIZE_KINDS = frozenset({"optimize"})
BACKTEST_KINDS = frozenset({"test", "backtest"})
# Back-compat aliases used inside this module / older imports.
_COMPILE_KINDS = COMPILE_KINDS
_TEST_KINDS = TEST_KINDS
_OPTIMIZE_KINDS = OPTIMIZE_KINDS
_BACKTEST_KINDS = BACKTEST_KINDS


def work_kind_sets() -> dict[str, frozenset[str]]:
    """Single source of truth for work_kind policy sets (v1.7.0)."""
    return {
        "compile": COMPILE_KINDS,
        "test": TEST_KINDS,
        "backtest": BACKTEST_KINDS,
        "optimize": OPTIMIZE_KINDS,
    }


def normalize_work_kind(value: str) -> str:
    kind = (value or "any").strip().lower() or "any"
    aliases = {
        "tests": "test",
        "tester": "test",
        "bt": "backtest",
        "opt": "optimize",
        "build": "compile",
        "compile+test": "compile_and_test",
        "compile_test": "compile_and_test",
    }
    return aliases.get(kind, kind)


def is_official(spec: TerminalSpec, official_terminal_id: str) -> bool:
    return bool(spec.official or spec.id == official_terminal_id)


def pick_candidates(
    st: OrchestratorState,
    terminals: dict[str, TerminalSpec],
    *,
    official_terminal_id: str,
    terminal_id: Optional[str],
    role: str,
    require_online: bool,
    capabilities: list[str],
    work_kind: str = "any",
    allow_official: bool = False,
    fallback_official: bool = True,
    prefer_non_official: bool = False,
    exclude_terminal_ids: Optional[list[str]] = None,
    respect_cooldown: bool = True,
    now: float,
) -> list[TerminalSpec]:
    specs = list(terminals.values())
    if terminal_id:
        specs = [s for s in specs if s.id == terminal_id]
    exclude = set(exclude_terminal_ids or [])
    if exclude:
        specs = [s for s in specs if s.id not in exclude]
    specs = [s for s in specs if s.role.value == role]
    free: list[TerminalSpec] = []
    for s in specs:
        if s.id in st.leases and st.leases[s.id].expires_at > now:
            continue
        if respect_cooldown and st.cooldowns.get(s.id, 0.0) > now:
            continue
        if FLEET_CIRCUIT.is_open(s.id):
            continue
        if require_online:
            h = st.health.get(s.id)
            if not h or not h.online:
                continue
        if capabilities and not set(capabilities).issubset(set(s.capabilities)):
            continue
        free.append(s)

    work_kind = normalize_work_kind(work_kind)
    official = [s for s in free if is_official(s, official_terminal_id)]
    satellites = [s for s in free if not is_official(s, official_terminal_id)]

    def lat(s: TerminalSpec) -> float:
        h = st.health.get(s.id)
        return h.latency_ms if h and h.latency_ms is not None else 99999.0

    if terminal_id:
        free.sort(key=lat)
        return free

    if work_kind in _COMPILE_KINDS:
        return sorted(official, key=lat)

    if work_kind in _TEST_KINDS or prefer_non_official:
        picked = sorted(satellites, key=lat)
        if picked:
            return picked
        if allow_official or fallback_official:
            return sorted(official, key=lat)
        return []

    free.sort(key=lat)
    return free
