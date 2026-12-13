"""Prometheus metrics for OrchMT5 (Wave D)."""
from __future__ import annotations

from typing import Any

try:
    from prometheus_client import Counter, Gauge, Histogram, generate_latest, CONTENT_TYPE_LATEST

    MCP_CALLS = Counter(
        "orchmt5_mcp_calls_total",
        "Terminal MCP tool calls",
        ["terminal_id", "tool", "ok"],
    )
    SUITE_DAYS = Counter(
        "orchmt5_suite_days_total",
        "Suite day outcomes",
        ["result"],
    )
    ENSURE_FLEET = Histogram(
        "orchmt5_ensure_fleet_seconds",
        "ensure_fleet wall time",
        buckets=(0.5, 1, 2, 5, 10, 30, 60, 120),
    )
    BRIDGE_INIT = Counter("orchmt5_bridge_init_total", "MCP session initializes")
    BREAKER_OPEN = Gauge("orchmt5_breaker_open", "Open circuit terminals", ["terminal_id"])
    LEASES_ACTIVE = Gauge("orchmt5_leases_active", "Active leases")

    def observe_mcp(terminal_id: str, tool: str, ok: bool) -> None:
        MCP_CALLS.labels(terminal_id=terminal_id or "?", tool=tool or "?", ok=str(bool(ok)).lower()).inc()

    def observe_suite_day(result: str) -> None:
        SUITE_DAYS.labels(result=result or "unknown").inc()

    def metrics_payload() -> tuple[bytes, str]:
        return generate_latest(), CONTENT_TYPE_LATEST

    def metrics_snapshot() -> dict[str, Any]:
        from orchestrator.circuit import FLEET_CIRCUIT

        return {
            "ok": True,
            "prometheus": True,
            "circuit": FLEET_CIRCUIT.snapshot(),
        }

except Exception:  # pragma: no cover
    class _Nop:
        def labels(self, **kwargs):  # noqa: ANN003
            return self

        def inc(self, *a, **k):  # noqa: ANN002, ANN003
            return None

        def observe(self, *a, **k):  # noqa: ANN002, ANN003
            return None

    MCP_CALLS = SUITE_DAYS = BRIDGE_INIT = BREAKER_OPEN = LEASES_ACTIVE = ENSURE_FLEET = _Nop()  # type: ignore

    def observe_mcp(terminal_id: str, tool: str, ok: bool) -> None:
        return None

    def observe_suite_day(result: str) -> None:
        return None

    def metrics_payload() -> tuple[bytes, str]:
        return b"# prometheus_client not installed\n", "text/plain"

    def metrics_snapshot() -> dict[str, Any]:
        return {"ok": True, "prometheus": False}
