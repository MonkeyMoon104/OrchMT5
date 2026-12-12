from __future__ import annotations

import json
import os
from typing import Any

from mcp.server.mcpserver import MCPServer

from orchestrator import __version__
from orchestrator.config import load_settings
from orchestrator.engine import OrchestratorEngine

_settings = load_settings()
_engine = OrchestratorEngine(_settings)
_boot = _engine.refresh_health()

mcp = MCPServer(
    "trading-orchestrator",
    version=__version__,
    instructions=(
        "Multi-AI Trading Orchestrator for MetaTrader terminals (v1.6.18). "
        "Any AI agent (not a single IDE) may connect via MCP. "
        "Check orchestrator_status first: if maintenance.active, wait and poll until it clears. "
        "Reserve SESSION leases (session=true), hold for the whole work session, heartbeat, release once. "
        "PREFERRED for 2+ backtests: orchestrator_tester_run_suite(config_paths) then LOOP "
        "orchestrator_tester_suite_await(suite_id) until finished=true (MCP-safe slices; avoids Cursor flags). "
        "config_paths/labels accept JSON-array string OR native list. "
        "Suite status/await return flat metrics by default (include_reports=false); full via tester_report(run_id). "
        "Bare INI names resolve under THAT terminal's MQL5\\Profiles\\Tester (auto-mirror from other Terminal trees if missing). "
        "Foreign absolute INI paths are remapped into the target terminal (no more satellite access-prohibited). "
        "Single BT: orchestrator_tester_run_and_await then LOOP orchestrator_tester_await until finished "
        "(MCP-safe ~25s slices; if continue_await re-call immediately - no AwaitShell). "
        "v1.6.18: suite empty_ok requires usable report + parsed ticks (reject null-metrics ok=true ghosts); "
        "v1.6.16: restart dedupe twin terminal64; longer missing_run_id soft-wait + MCP-ready on cold satellites; "
        "v1.6.15: tester_await post-stop report settle when profit still None; stop_http kills orphan orch twins; "
        "v1.6.14: post-restart MCP-ready wait; missing_run_id soft-settle before kill; suite restart uses both+ready; "
        "v1.6.13: sticky-report metrics fingerprint; INI Symbol mismatch reject; continue_on_day_fail; suite ok/fail/sigma summary; "
        "v1.6.12: per-terminal INI resolve/mirror; suite_cancel; reject EURUSD/low-tick contamination; "
        "v1.6.11: suite rejects sticky/reused run_ids + requires usable report (or empty day); v1.6.10: suite day-attempt wraps resolve/busy/start/await so ReadTimeout does not abort remaining days; v1.6.9: fail-fast terminal_process_dead / tester_stalled / suite_stalled / fleet_offline; fleet_shutdown(keep_official=true); v1.6.8: run_and_await auto ensure_fleet + retries run_id=0 (restart×3) like suite; "
        "orchestrator_release_fleet clears ALL agents' leases; orchestrator_fleet_shutdown stops packages. "
        "tester_busy / tester_still_started → await previous_run_id first. "
        "If MCP -32001 mid-await: orchestrator_tester_last / tester_status(run_id='') recovers run_id. "
        "Busy fleet / official held: LOOP orchestrator_reserve_await (also MCP-safe ~25s slices; "
        "continue_await → re-call immediately; long timeout_sec is OK - never blocks past MCP hard-timeout). "
        "Sticky TTL by work_kind: backtest~40m, compile~60m, optimize~120m. "
        "extend_session adds headroom; heartbeat preserves it (never shrinks extended deadline). "
        "Fast path: orchestrator_ready_pack. Parallel BT: reserve_fanout then release_all. "
        "MCP proxy: orchestrator_mcp_tool / orchestrator_compile_file. "
        "Routing: backtest prefers non-official; compile|compile_and_test = official only. "
        "HTTP default :22500/mcp (NOT 22400). End session: scripts/shutdown_session.ps1."
    ),
)


def _j(data: Any) -> str:
    return json.dumps(data, indent=2, default=str)


def _coerce_path_arg(value: Any) -> str:
    """MCP schema is string; accept native lists from clients that ignore the schema."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return json.dumps([str(x) for x in value])
    return str(value)


@mcp.tool()
def orchestrator_status(slim: bool = False) -> str:
    """Fleet status: maintenance, FIFO waiters, online/busy terminals, leases, jobs. slim=true = compact."""
    return _j(_engine.status(slim=bool(slim)))


@mcp.tool()
def orchestrator_health_check(force: bool = False) -> str:
    """Probe every registered terminal MCP endpoint and refresh health (cached ~5s unless force)."""
    return _j(_engine.refresh_health(force=bool(force)))


@mcp.tool()
def orchestrator_list_terminals(role: str = "", only_online: bool = False) -> str:
    """List terminals with online/busy/lease info. role: terminal|editor|''."""
    return _j(_engine.list_terminals(role=role or None, only_online=only_online))


@mcp.tool()
def orchestrator_reserve_terminal(
    agent_id: str,
    purpose: str = "",
    bot_id: str = "",
    terminal_id: str = "",
    role: str = "terminal",
    require_online: bool = True,
    capabilities_csv: str = "",
    work_kind: str = "any",
    session: bool = True,
    allow_official: bool = False,
    fallback_official: bool = True,
    auto_wait: bool = True,
) -> str:
    """
    Reserve an exclusive session lease. If none free and auto_wait=true, joins FIFO (first come first served).
    During maintenance returns error=maintenance - poll orchestrator_status until active is false.
    work_kind: any|test|backtest|optimize|compile|compile_and_test
    """
    caps = [c.strip() for c in capabilities_csv.split(",") if c.strip()] if capabilities_csv else []
    return _j(
        _engine.reserve_terminal(
            agent_id,
            purpose=purpose,
            bot_id=bot_id,
            terminal_id=terminal_id or None,
            role=role,
            require_online=require_online,
            capabilities=caps,
            work_kind=work_kind,
            session=session,
            allow_official=allow_official,
            fallback_official=fallback_official,
            auto_wait=auto_wait,
        )
    )


@mcp.tool()
def orchestrator_heartbeat(agent_id: str, terminal_id: str = "", lease_id: str = "") -> str:
    """Refresh heartbeat; floor sticky TTL without shrinking extend_session headroom (v1.6.6)."""
    return _j(_engine.heartbeat_lease(agent_id, terminal_id=terminal_id or None, lease_id=lease_id or None))


@mcp.tool()
def orchestrator_session_remaining(agent_id: str, terminal_id: str = "", lease_id: str = "") -> str:
    """How much session TTL remains (remaining_sec / remaining_human). Instant, non-blocking."""
    return _j(
        _engine.session_remaining(agent_id, terminal_id=terminal_id or None, lease_id=lease_id or None)
    )


@mcp.tool()
def orchestrator_session_await(
    agent_id: str,
    terminal_id: str = "",
    lease_id: str = "",
    timeout_sec: float = 900.0,
    slice_sec: float = 0.0,
    wait_deadline_at: float = 0.0,
) -> str:
    """
    Stay listening until this agent's session ends (release or TTL expiry).
    MCP-safe ~25s slices (v1.6.5): if continue_await=true, re-call immediately (no AwaitShell).
    Returns pushed=true when the session finishes while you listen.
    """
    return _j(
        _engine.session_await(
            agent_id,
            terminal_id=terminal_id or None,
            lease_id=lease_id or None,
            timeout_sec=timeout_sec,
            slice_sec=slice_sec if slice_sec > 0 else None,
            wait_deadline_at=wait_deadline_at,
        )
    )


@mcp.tool()
def orchestrator_release_terminal(
    agent_id: str,
    terminal_id: str = "",
    lease_id: str = "",
    force: bool = False,
) -> str:
    """End session: free the terminal, apply cooldown, promote next FIFO waiter, push listeners.
    force=true + terminal_id reclaim a foreign/ghost lease (idle agent_id that never released)."""
    return _j(
        _engine.release_terminal(
            agent_id,
            terminal_id=terminal_id or None,
            lease_id=lease_id or None,
            force=bool(force),
        )
    )


@mcp.tool()
def orchestrator_release_all(agent_id: str) -> str:
    """Release every lease held by agent_id (fanout cleanup)."""
    return _j(_engine.release_all(agent_id))


@mcp.tool()
def orchestrator_release_fleet(agent_id: str = "operator") -> str:
    """Force-release EVERY lease from ANY agent (ghost/foreign cleanup). Prefer over multi-agent release_all loops."""
    return _j(_engine.release_fleet(agent_id=agent_id or "operator"))


@mcp.tool()
def orchestrator_fleet_shutdown(
    agent_id: str = "operator",
    stop_processes: bool = True,
    hold: bool = False,
    keep_official: bool = False,
) -> str:
    """
    Release all leases and stop terminal+metaeditor packages.
    keep_official=true leaves the official MetaTrader package running (satellites stop).
    hold=false (default) clears hold-downs so the next start_http/ensure_fleet can auto-wake.
    Does NOT stop the orchestrator HTTP daemon - use scripts/stop_http.ps1 or shutdown_session.ps1.
    """
    return _j(
        _engine.fleet_shutdown(
            agent_id=agent_id or "operator",
            stop_processes=bool(stop_processes),
            hold=bool(hold),
            keep_official=bool(keep_official),
        )
    )


@mcp.tool()
def orchestrator_reclaim_stale(agent_id: str = "operator") -> str:
    """Expire TTL + heartbeat-stale leases (ghost holders of sticky sessions) and promote FIFO."""
    return _j(_engine.reclaim_stale_leases(agent_id=agent_id))


@mcp.tool()
def orchestrator_extend_session(agent_id: str, terminal_id: str = "", extra_sec: int = 0) -> str:
    """Add sticky TTL to an active session (default = full work_kind TTL again)."""
    return _j(
        _engine.extend_session(
            agent_id,
            terminal_id=terminal_id or None,
            extra_sec=extra_sec if extra_sec > 0 else None,
        )
    )


@mcp.tool()
def orchestrator_reserve_fanout(
    agent_id: str,
    count: int = 2,
    purpose: str = "",
    bot_id: str = "",
    work_kind: str = "backtest",
    session: bool = True,
    prefer_non_official: bool = True,
    exclude_terminal_ids_csv: str = "",
) -> str:
    """
    Reserve up to N free terminals in one shot for parallel backtests (max=fanout_max).
    Not allowed for compile|compile_and_test. Use release_all when done.
    """
    exclude = [x.strip() for x in exclude_terminal_ids_csv.split(",") if x.strip()]
    return _j(
        _engine.reserve_fanout(
            agent_id,
            count=count,
            purpose=purpose,
            bot_id=bot_id,
            work_kind=work_kind,
            session=session,
            prefer_non_official=prefer_non_official,
            exclude_terminal_ids=exclude or None,
        )
    )


@mcp.tool()
def orchestrator_reserve_await(
    agent_id: str,
    purpose: str = "",
    bot_id: str = "",
    work_kind: str = "backtest",
    terminal_id: str = "",
    session: bool = True,
    prefer_non_official: bool = True,
    exclude_terminal_ids_csv: str = "",
    timeout_sec: float = 600.0,
    poll_sec: float = 0.5,
    slice_sec: float = 0.0,
    wait_deadline_at: float = 0.0,
) -> str:
    """
    Block until a terminal is reserved - MCP-safe ~25s slices (v1.6.5).
    If continue_await=true, re-call IMMEDIATELY with the same agent_id (deadline remembered;
    optional wait_deadline_at echo). Long timeout_sec is fine - never blocks past Cursor MCP
    hard-timeout (-32001). Replaces agent-side poll loops / AwaitShell / blind sleep.
    """
    exclude = [x.strip() for x in exclude_terminal_ids_csv.split(",") if x.strip()]
    return _j(
        _engine.reserve_await(
            agent_id,
            purpose=purpose,
            bot_id=bot_id,
            work_kind=work_kind,
            terminal_id=terminal_id or None,
            session=session,
            prefer_non_official=prefer_non_official,
            exclude_terminal_ids=exclude or None,
            timeout_sec=timeout_sec,
            poll_sec=poll_sec,
            slice_sec=slice_sec if slice_sec > 0 else None,
            wait_deadline_at=wait_deadline_at,
        )
    )


@mcp.tool()
def orchestrator_ready_pack(
    agent_id: str,
    work_kind: str = "backtest",
    session: bool = True,
    prefer_non_official: bool = True,
    purpose: str = "",
    bot_id: str = "",
    ensure_fleet: bool = True,
) -> str:
    """One-shot: ensure fleet + health + reserve + connection + process status."""
    return _j(
        _engine.ready_pack(
            agent_id,
            work_kind=work_kind,
            session=session,
            prefer_non_official=prefer_non_official,
            purpose=purpose,
            bot_id=bot_id,
            ensure_fleet=ensure_fleet,
        )
    )


@mcp.tool()
def orchestrator_enqueue_wait(
    agent_id: str,
    bot_id: str = "",
    purpose: str = "",
    work_kind: str = "any",
    role: str = "terminal",
    session: bool = True,
    allow_official: bool = False,
    fallback_official: bool = True,
    capabilities_csv: str = "",
) -> str:
    """Explicitly join the FIFO wait line (earlier arrivals get terminals first)."""
    caps = [c.strip() for c in capabilities_csv.split(",") if c.strip()] if capabilities_csv else []
    return _j(
        _engine.enqueue_wait(
            agent_id,
            bot_id=bot_id,
            purpose=purpose,
            work_kind=work_kind,
            role=role,
            session=session,
            allow_official=allow_official,
            fallback_official=fallback_official,
            capabilities=caps,
        )
    )


@mcp.tool()
def orchestrator_wait_status(agent_id: str) -> str:
    """Check if agent already has a lease (ready) or position in the FIFO line."""
    return _j(_engine.wait_status(agent_id))


@mcp.tool()
def orchestrator_cancel_wait(agent_id: str, wait_id: str = "") -> str:
    """Leave the FIFO wait line."""
    return _j(_engine.cancel_wait(agent_id, wait_id=wait_id))


@mcp.tool()
def orchestrator_list_wait_queue() -> str:
    """List FIFO waiters in order (seq ascending = earlier = higher priority)."""
    return _j(_engine.list_wait_queue())


@mcp.tool()
def orchestrator_dialogue_post(
    agent_id: str,
    body: str,
    topic: str = "coord",
    to_agent_id: str = "",
) -> str:
    """Post on the shared agent dialogue board to coordinate who does what."""
    return _j(_engine.dialogue_post(agent_id, body, topic=topic, to_agent_id=to_agent_id))


@mcp.tool()
def orchestrator_dialogue_list(
    agent_id: str = "",
    topic: str = "",
    since: float = 0.0,
    limit: int = 50,
) -> str:
    """Read recent dialogue messages (optionally filter by recipient/topic/time)."""
    return _j(_engine.dialogue_list(agent_id=agent_id, topic=topic, since=since, limit=limit))


@mcp.tool()
def orchestrator_dialogue_ack(agent_id: str, msg_id: str) -> str:
    """Acknowledge a dialogue message so peers know you read it."""
    return _j(_engine.dialogue_ack(agent_id, msg_id))


@mcp.tool()
def orchestrator_maintenance_enter(agent_id: str, reason: str = "") -> str:
    """Enter maintenance: other agents get maintenance.active and must wait/poll status."""
    return _j(_engine.maintenance_enter(agent_id, reason=reason))


@mcp.tool()
def orchestrator_maintenance_exit(agent_id: str = "") -> str:
    """Exit maintenance: generation bumps; waiting agents see ready on next status poll."""
    return _j(_engine.maintenance_exit(agent_id=agent_id))


@mcp.tool()
def orchestrator_enqueue_job(
    agent_id: str,
    bot_id: str = "",
    kind: str = "backtest",
    priority: int = 100,
    payload_json: str = "{}",
    notes: str = "",
    auto_dispatch: bool = True,
    work_kind: str = "",
    allow_official: bool = False,
    fallback_official: bool = True,
    session: bool = True,
) -> str:
    """Enqueue opaque work (payload_json). Lower priority runs sooner. Session leases on dispatch."""
    try:
        payload = json.loads(payload_json) if payload_json else {}
    except json.JSONDecodeError as exc:
        return _j({"ok": False, "error": f"invalid_payload_json: {exc}"})
    return _j(
        _engine.enqueue_job(
            agent_id,
            bot_id=bot_id,
            kind=kind,
            payload=payload,
            priority=priority,
            notes=notes,
            auto_dispatch=auto_dispatch,
            work_kind=work_kind,
            allow_official=allow_official,
            fallback_official=fallback_official,
            session=session,
        )
    )


@mcp.tool()
def orchestrator_claim_job(agent_id: str, terminal_id: str = "") -> str:
    """Claim next job for an agent that already holds a terminal lease."""
    return _j(_engine.claim_job(agent_id, terminal_id=terminal_id or None))


@mcp.tool()
def orchestrator_complete_job(job_id: str, agent_id: str, result_json: str = "{}") -> str:
    """Mark job done. Keeps the session lease."""
    try:
        result = json.loads(result_json) if result_json else {}
    except json.JSONDecodeError as exc:
        return _j({"ok": False, "error": f"invalid_result_json: {exc}"})
    return _j(_engine.complete_job(job_id, agent_id, result=result))


@mcp.tool()
def orchestrator_fail_job(job_id: str, agent_id: str, error: str = "", requeue: bool = False) -> str:
    """Mark job failed, optional requeue. Keeps the session lease."""
    return _j(_engine.fail_job(job_id, agent_id, error=error, requeue=requeue))


@mcp.tool()
def orchestrator_cancel_job(job_id: str, agent_id: str) -> str:
    """Cancel a queued/reserved job owned by agent_id."""
    return _j(_engine.cancel_job(job_id, agent_id))


@mcp.tool()
def orchestrator_list_jobs(status: str = "", agent_id: str = "", limit: int = 100) -> str:
    """List jobs filtered by status and/or agent_id."""
    return _j(_engine.list_jobs(status=status or None, agent_id=agent_id or None, limit=limit))


@mcp.tool()
def orchestrator_dispatch() -> str:
    """Promote FIFO waiters and dispatch queued jobs onto free online terminals."""
    return _j(_engine.dispatch())


@mcp.tool()
def orchestrator_terminal_connection(terminal_id: str) -> str:
    """Full terminal bundle: install path, MCP url/name, paired metaeditor (path/url/mcp_name). Tokens never returned."""
    return _j(_engine.terminal_connection(terminal_id))


@mcp.tool()
def orchestrator_terminal_process(
    terminal_id: str,
    component: str = "terminal",
    action: str = "status",
    reason: str = "",
    by: str = "",
) -> str:
    """
    Status/start/stop/restart the Windows exe for a registered terminal.
    component: terminal | metaeditor | both
    action: status | start | stop | restart
    stop = precise close: sets hold-down so auto-start will NOT relaunch until start/restart.
    start/restart clears hold-down. Otherwise health checks auto-start stopped fleet processes.
    """
    return _j(
        _engine.terminal_process(
            terminal_id,
            component=component,
            action=action,
            reason=reason,
            by=by,
        )
    )


@mcp.tool()
def orchestrator_ensure_fleet(force: bool = False) -> str:
    """Start any stopped terminal/metaeditor that is not explicitly held down."""
    return _j(_engine.ensure_fleet_running(force=bool(force)))


@mcp.tool()
def orchestrator_ping() -> str:
    """Instant liveness + version + active tester watches (no fleet probe)."""
    return _j(_engine.ping())


@mcp.tool()
def orchestrator_activity_log(limit: int = 40, kind: str = "") -> str:
    """Recent orchestrator activity (tester_done, mcp_tool, compile, …)."""
    return _j(_engine.activity_log(limit=limit, kind=kind))


@mcp.tool()
def orchestrator_mcp_tool(
    agent_id: str,
    tool: str,
    arguments_json: str = "{}",
    terminal_id: str = "",
    target: str = "terminal",
    timeout_sec: float = 0.0,
) -> str:
    """
    Proxy MCP tools/call to the leased terminal (target=terminal) or paired MetaEditor (target=metaeditor).
    Requires an active lease. arguments_json is a JSON object.
    """
    try:
        arguments = json.loads(arguments_json) if arguments_json else {}
    except json.JSONDecodeError as exc:
        return _j({"ok": False, "error": f"invalid_arguments_json: {exc}"})
    if not isinstance(arguments, dict):
        return _j({"ok": False, "error": "arguments_json_must_be_object"})
    return _j(
        _engine.mcp_tool(
            agent_id,
            tool,
            arguments,
            terminal_id=terminal_id,
            target=target,
            timeout_sec=timeout_sec if timeout_sec > 0 else None,
        )
    )


@mcp.tool()
def orchestrator_tester_status(agent_id: str, run_id: str = "", terminal_id: str = "") -> str:
    """One-shot Strategy Tester status. Empty run_id uses last remembered BT for this lease."""
    return _j(_engine.tester_status(agent_id, run_id, terminal_id=terminal_id))


@mcp.tool()
def orchestrator_tester_last(agent_id: str = "", terminal_id: str = "") -> str:
    """Last remembered Strategy Tester run_id per terminal (recover after MCP -32001)."""
    return _j(_engine.tester_last(agent_id=agent_id, terminal_id=terminal_id))


@mcp.tool()
def orchestrator_tester_await(
    agent_id: str,
    run_id: str,
    terminal_id: str = "",
    poll_sec: float = 0.0,
    timeout_sec: float = 0.0,
    slice_sec: float = 0.0,
    allow_long_block: bool = False,
    fetch_report: bool = False,
    heartbeat: bool = True,
) -> str:
    """
    Poll until Strategy Tester stops for run_id - returns THE INSTANT status=stopped (within slice).
    MCP-safe: each call blocks ~25s max (tester_await_slice_sec), hard-clamped ~30s even with
    allow_long_block (set ORCH_ALLOW_UNSAFE_LONG_AWAIT=1 to override). If continue_await=true, call AGAIN
    immediately with the same run_id - DO NOT sleep / AwaitShell. Loop until finished=true.
    fetch_report=true caches the report for orchestrator_tester_report later.
    """
    return _j(
        _engine.tester_await(
            agent_id,
            run_id,
            terminal_id=terminal_id,
            poll_sec=poll_sec if poll_sec > 0 else None,
            timeout_sec=timeout_sec if timeout_sec > 0 else None,
            slice_sec=slice_sec if slice_sec > 0 else None,
            allow_long_block=bool(allow_long_block),
            fetch_report=bool(fetch_report),
            heartbeat=bool(heartbeat),
        )
    )


@mcp.tool()
def orchestrator_tester_run_and_await(
    agent_id: str,
    config_path: str,
    inputs_path: str = "",
    terminal_id: str = "",
    poll_sec: float = 0.0,
    timeout_sec: float = 0.0,
    slice_sec: float = 0.0,
    allow_long_block: bool = False,
    fetch_report: bool = True,
) -> str:
    """
    Start tester_run_backtest then await one MCP-safe slice. Bare INI names resolve under
    Profiles\\Tester. If continue_await=true, loop orchestrator_tester_await(run_id).
    Returns tester_busy if a previous BT is still started. Prefer tester_run_suite for 2+ INIs.
    """
    return _j(
        _engine.tester_run_and_await(
            agent_id,
            config_path,
            inputs_path=inputs_path,
            terminal_id=terminal_id,
            poll_sec=poll_sec if poll_sec > 0 else None,
            timeout_sec=timeout_sec if timeout_sec > 0 else None,
            slice_sec=slice_sec if slice_sec > 0 else None,
            allow_long_block=bool(allow_long_block),
            fetch_report=bool(fetch_report),
        )
    )


@mcp.tool()
def orchestrator_tester_run_suite(
    agent_id: str,
    config_paths: Any,
    inputs_path: str = "",
    terminal_id: str = "",
    labels: Any = "",
    continue_on_day_fail: bool = False,
) -> str:
    """
    Run multiple Strategy Tester INIs sequentially in a background thread (v1.6.4+).
    config_paths: JSON array string, comma/newline-separated, OR native list (v1.6.7).
    Bare Profiles\\Tester names OK. labels same shape.
    Returns suite_id immediately - then LOOP orchestrator_tester_suite_await until finished=true.
    Preferred over looping tester_await for 2+ OOS windows (avoids Cursor loop detection).
    Auto-retries run_id=0 / bad reports with terminal restart (v1.6.7).
    continue_on_day_fail (v1.6.13): after 3 failed attempts, record day ok=false and continue
    (Master 136 sweeps) instead of aborting the whole suite.
    """
    return _j(
        _engine.tester_run_suite(
            agent_id,
            _coerce_path_arg(config_paths),
            inputs_path=inputs_path,
            terminal_id=terminal_id,
            labels=_coerce_path_arg(labels),
            continue_on_day_fail=bool(continue_on_day_fail),
        )
    )


@mcp.tool()
def orchestrator_tester_suite_status(
    agent_id: str = "",
    suite_id: str = "",
    include_reports: bool = False,
) -> str:
    """
    Instant poll of a background tester suite. Empty suite_id uses the latest suite for agent_id.
    Prefer orchestrator_tester_suite_await for waiting (MCP-safe slices; fewer Cursor loop flags).
    include_reports=false (default, v1.6.6): flat metrics only; full blob via orchestrator_tester_report(run_id).
    """
    return _j(
        _engine.tester_suite_status(
            agent_id=agent_id,
            suite_id=suite_id,
            include_reports=bool(include_reports),
        )
    )


@mcp.tool()
def orchestrator_tester_suite_await(
    agent_id: str = "",
    suite_id: str = "",
    slice_sec: float = 0.0,
    include_reports: bool = False,
) -> str:
    """
    Wait one MCP-safe ~25s slice for a background suite to finish (v1.6.5+).
    If continue_await=true, re-call IMMEDIATELY (no AwaitShell). Preferred waiter after run_suite.
    include_reports=false (default, v1.6.6): flat metrics only.
    """
    return _j(
        _engine.tester_suite_await(
            agent_id=agent_id,
            suite_id=suite_id,
            slice_sec=slice_sec if slice_sec > 0 else None,
            include_reports=bool(include_reports),
        )
    )


@mcp.tool()
def orchestrator_tester_suite_cancel(
    agent_id: str = "",
    suite_id: str = "",
    stop_tester: bool = True,
) -> str:
    """
    Cancel a running background suite (v1.6.12). Cooperative stop between days;
    optionally tester_stop the active run_id. Prefer this over thrashing tester_stop
    in a loop (which triggers restart/bad_report storms).
    """
    return _j(
        _engine.tester_suite_cancel(
            agent_id=agent_id,
            suite_id=suite_id,
            stop_tester=bool(stop_tester),
        )
    )


@mcp.tool()
def orchestrator_tester_report(
    agent_id: str,
    run_id: str,
    terminal_id: str = "",
) -> str:
    """
    Get Strategy Tester report for run_id from orchestrator cache (preferred) or live MCP.
    Use after await with fetch_report=true, or when live get_report fails because a newer BT started.
    """
    return _j(_engine.tester_report(agent_id, run_id, terminal_id=terminal_id))


@mcp.tool()
def orchestrator_compile_file(
    agent_id: str,
    path: str,
    terminal_id: str = "",
    timeout_sec: float = 0.0,
) -> str:
    """Compile an .mq5 via the leased terminal's paired MetaEditor MCP."""
    return _j(
        _engine.compile_file(
            agent_id,
            path,
            terminal_id=terminal_id,
            timeout_sec=timeout_sec if timeout_sec > 0 else None,
        )
    )


def main() -> None:
    _ = _boot
    transport = os.getenv("ORCH_TRANSPORT", "stdio").strip().lower()
    if transport in ("streamable-http", "http"):
        host = os.getenv("ORCH_HTTP_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = int(os.getenv("ORCH_HTTP_PORT", "22500"))
        path = os.getenv("ORCH_HTTP_PATH", "/mcp").strip() or "/mcp"
        mcp.run(transport="streamable-http", host=host, port=port, streamable_http_path=path)
        return
    if transport == "sse":
        host = os.getenv("ORCH_HTTP_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = int(os.getenv("ORCH_HTTP_PORT", "22500"))
        mcp.run(transport="sse", host=host, port=port)
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
