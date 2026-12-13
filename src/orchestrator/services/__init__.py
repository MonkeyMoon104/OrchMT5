"""Bounded service facades over OrchestratorEngine (SOLID Wave C / v1.7.0)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from orchestrator.engine import OrchestratorEngine


class _Bound:
    def __init__(self, engine: "OrchestratorEngine") -> None:
        self._e = engine


class LeaseService(_Bound):
    """Leases, FIFO wait, session await, reserve/release."""

    def reserve_terminal(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.reserve_terminal(*args, **kwargs)

    def reserve_await(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.reserve_await(*args, **kwargs)

    def reserve_fanout(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.reserve_fanout(*args, **kwargs)

    def ready_pack(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.ready_pack(*args, **kwargs)

    def heartbeat(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.heartbeat(*args, **kwargs)

    def extend_session(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.extend_session(*args, **kwargs)

    def release_terminal(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.release_terminal(*args, **kwargs)

    def release_all(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.release_all(*args, **kwargs)

    def release_fleet(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.release_fleet(*args, **kwargs)

    def session_await(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.session_await(*args, **kwargs)


class ProcessService(_Bound):
    """Fleet process control + MCP-ready."""

    def ensure_fleet_running(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.ensure_fleet_running(*args, **kwargs)

    def terminal_process(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.terminal_process(*args, **kwargs)

    def fleet_shutdown(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.fleet_shutdown(*args, **kwargs)

    def terminal_connection(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.terminal_connection(*args, **kwargs)


class TesterService(_Bound):
    """Tester await / report / mcp proxy / compile."""

    def mcp_tool(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.mcp_tool(*args, **kwargs)

    def tester_await(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.tester_await(*args, **kwargs)

    def tester_run_and_await(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.tester_run_and_await(*args, **kwargs)

    def tester_status(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.tester_status(*args, **kwargs)

    def tester_report(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.tester_report(*args, **kwargs)

    def compile_file(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.compile_file(*args, **kwargs)


class SuiteRunner(_Bound):
    """Background multi-INI suite worker."""

    def tester_run_suite(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.tester_run_suite(*args, **kwargs)

    def tester_suite_status(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.tester_suite_status(*args, **kwargs)

    def tester_suite_await(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.tester_suite_await(*args, **kwargs)

    def tester_suite_cancel(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.tester_suite_cancel(*args, **kwargs)


class OpsService(_Bound):
    """Jobs, dialogue, maintenance, status."""

    def status(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.status(*args, **kwargs)

    def health_check(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.health_check(*args, **kwargs)

    def maintenance_enter(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.maintenance_enter(*args, **kwargs)

    def maintenance_exit(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.maintenance_exit(*args, **kwargs)

    def enqueue_job(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.enqueue_job(*args, **kwargs)

    def claim_job(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._e.claim_job(*args, **kwargs)


__all__ = [
    "LeaseService",
    "ProcessService",
    "TesterService",
    "SuiteRunner",
    "OpsService",
]
