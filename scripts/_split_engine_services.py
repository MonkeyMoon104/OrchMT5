#!/usr/bin/env python3
"""Generate service mixins from OrchestratorEngine method groups (Wave C)."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "src" / "orchestrator" / "engine.py"
OUT = ROOT / "src" / "orchestrator" / "services"

LEASE_NAMES = {
    "reserve_terminal", "heartbeat_lease", "heartbeat", "reclaim_stale_leases",
    "session_remaining", "session_await", "release_terminal", "release_all",
    "release_fleet", "extend_session", "reserve_await", "reserve_fanout",
    "ready_pack", "enqueue_wait", "wait_status", "cancel_wait", "list_wait_queue",
    "_ttl_for", "_touch_lease", "_held_lease_fits_request", "_promote_waiters_locked",
    "_listener_count", "_peek_session_end", "_agent_lease_count", "_signal_session_end",
    "_expire_locked", "_find_leases", "_find_lease", "_require_lease", "_renew_lease_quiet",
    "_enqueue_wait_locked", "_wait_position", "_count_free", "_signal_reserve_waiters",
    "_maintenance_block",
}
PROCESS_NAMES = {
    "ensure_fleet_running", "terminal_process", "terminal_connection", "fleet_shutdown",
    "_fleet_process_snapshot", "_terminal_process_running", "_wait_terminal_mcp_ready",
    "_set_hold_downs", "_hold_key",
}
TESTER_NAMES = {
    "mcp_tool", "tester_status", "tester_last", "tester_await", "tester_run_and_await",
    "tester_report", "compile_file",
    "_cache_tester_report", "_fetch_report_verified", "_await_until_done",
    "_parse_path_list", "_resolve_tester_path", "_mirror_tester_ini_into",
    "_tester_busy_guard", "_remember_tester_start", "_resolve_compile_path",
    "_probe_mql5_folder", "_dig_report_payload", "_suite_metrics_from_report",
    "_report_is_usable", "_note",
}
SUITE_NAMES = {
    "tester_run_suite", "tester_suite_cancel", "tester_suite_status", "tester_suite_await",
}
OPS_NAMES = {
    "maintenance_enter", "maintenance_exit", "enqueue_job", "claim_job", "complete_job",
    "fail_job", "cancel_job", "list_jobs", "dispatch", "dialogue_post", "dialogue_list",
    "dialogue_ack", "list_terminals", "status", "health_check", "activity_log",
    "_dispatch_locked", "_agent_holds_job_terminal", "_label",
    "_track_progress_stall", "_clear_progress_stall", "_mcp_safe_slice_cap",
}


def method_source(src: str, node: ast.AST) -> str:
    lines = src.splitlines(True)
    return "".join(lines[node.lineno - 1 : node.end_lineno])


def main() -> None:
    src = ENGINE.read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OrchestratorEngine")
    groups = {
        "leases": LEASE_NAMES,
        "process_service": PROCESS_NAMES,
        "tester_service": TESTER_NAMES,
        "suite_runner": SUITE_NAMES,
        "ops_service": OPS_NAMES,
    }
    buckets: dict[str, list[str]] = {k: [] for k in groups}
    leftover: list[str] = []
    for item in cls.body:
        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        name = item.name
        if name == "__init__":
            continue
        placed = False
        for g, names in groups.items():
            if name in names:
                buckets[g].append(method_source(src, item))
                placed = True
                break
        if not placed:
            leftover.append(name)

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "__init__.py").write_text(
        '"""Bounded services extracted from OrchestratorEngine (v1.7.0)."""\n'
        "from orchestrator.services.leases import LeaseMixin\n"
        "from orchestrator.services.process_service import ProcessMixin\n"
        "from orchestrator.services.tester_service import TesterMixin\n"
        "from orchestrator.services.suite_runner import SuiteMixin\n"
        "from orchestrator.services.ops_service import OpsMixin\n"
        "\n"
        "__all__ = [\n"
        '    "LeaseMixin",\n'
        '    "ProcessMixin",\n'
        '    "TesterMixin",\n'
        '    "SuiteMixin",\n'
        '    "OpsMixin",\n'
        "]\n",
        encoding="utf-8",
    )
    header = (
        '"""Auto-extracted mixin from OrchestratorEngine — do not hand-edit lightly."""\n'
        "from __future__ import annotations\n\n"
        "from typing import Any, Optional\n\n"
    )
    class_map = {
        "leases": "LeaseMixin",
        "process_service": "ProcessMixin",
        "tester_service": "TesterMixin",
        "suite_runner": "SuiteMixin",
        "ops_service": "OpsMixin",
    }
    for g, methods in buckets.items():
        body = "\n\n".join(methods)
        # Dedent methods already have class indent (4 spaces) — keep as methods of mixin
        text = header + f"class {class_map[g]}:\n"
        if not methods:
            text += "    pass\n"
        else:
            text += body
        (OUT / f"{g}.py").write_text(text, encoding="utf-8")
        print(f"{g}: {len(methods)} methods")
    print("leftover_on_engine:", leftover)


if __name__ == "__main__":
    main()
