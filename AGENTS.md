# OrchMT5 agent guide

OrchMT5 (MCP MetaTrader Orchestrator) is the gate in front of your MetaTrader 5 fleet. Any MCP-capable AI runtime can use it. Follow this contract so agents do not collide on terminals.

Tool names keep the `orchestrator_*` prefix for API stability.

## Mandatory gate

1. Call `orchestrator_status` (prefer `slim=true`) or `orchestrator_health_check`.
2. If `maintenance.active` is true: do not reserve. Poll until it clears (watch `generation`).
3. Fast path: `orchestrator_ready_pack(agent_id, work_kind=...)` for fleet wake + health + reserve + connection.
4. Or classic: `orchestrator_reserve_terminal(session=true, work_kind=...)`. Hold one lease for the whole session.
5. Heartbeat while working. Silence longer than `lease_heartbeat_stale_sec` (default 600s) reclaims the box even if sticky TTL remains. Near TTL end use `orchestrator_extend_session`.
6. If busy: loop `orchestrator_reserve_await` (about 25s slices). When `continue_await=true`, call again immediately. Ghost holders: `orchestrator_reclaim_stale` or `orchestrator_release_terminal(..., force=true)`.
7. `orchestrator_session_remaining` for TTL left. Optional: loop `orchestrator_session_await` for end-of-session notification.
8. Release only when the whole session ends (`release_terminal` / `release_all`). Completing a job does not free the box.

## Parallel power

| Tool | Use when |
|------|----------|
| `orchestrator_ready_pack` | Start of any session |
| `orchestrator_reserve_fanout(count=N)` | N parallel backtests (not for compile) |
| `orchestrator_release_all` | Cleanup after fanout |
| `orchestrator_reserve_await` | Fleet or official busy: slice-wait |
| `orchestrator_extend_session` | Long backtest or optimize needs more sticky TTL |
| `orchestrator_tester_run_suite` | Preferred for 2+ INIs |
| `orchestrator_tester_suite_await` | Preferred waiter after `run_suite` |
| `orchestrator_tester_await` | Single backtest waiter |
| `orchestrator_compile_file` | Compile via leased MetaEditor |
| `orchestrator_release_fleet` | Force-release every lease |
| `orchestrator_fleet_shutdown` | Release and stop packages |
| `orchestrator_mcp_tool` | Generic MCP proxy on the leased box |
| `orchestrator_reclaim_stale` | Drop heartbeat-stale or TTL-expired leases |

## Strategy Tester

### Multi-window runs (2+ INIs)

```text
r = orchestrator_tester_run_suite(agent_id=..., config_paths=["A.ini", "B.ini"])
while True:
    s = orchestrator_tester_suite_await(agent_id=..., suite_id=r.suite_id)
    if s.finished:
        break
```

### Single backtest

```text
while True:
    r = orchestrator_tester_await(agent_id=..., run_id=..., fetch_report=true)
    if r.finished:
        break
```

### Compile wait (official busy)

```text
while True:
    r = orchestrator_reserve_await(
        agent_id=...,
        work_kind="compile_and_test",
        terminal_id="official",
        timeout_sec=600,
    )
    if r.ok and r.lease:
        break
    if not r.continue_await:
        break
```

Rules:

- Bare INI / SET names resolve under `MQL5\Profiles\Tester` of the target terminal.
- If the tester is busy, await the previous run first (or use `run_suite`).
- Do not blind-sleep for one to three minutes waiting for the tester.
- Recover a lost `run_id` with `tester_last`, `tester_status(run_id="")`, or `activity_log(kind="tester")`.
- HTTP endpoint: `http://127.0.0.1:22500/mcp`.

Sticky TTL defaults: backtest 2400s, compile 3600s, optimize 7200s, other 900s. Heartbeat-stale default 600s.

## Common failure modes (already handled)

| Symptom | Cause | What OrchMT5 does |
|---------|-------|-------------------|
| MCP timeout on long waits | Client hard-timeout around 30s | Slice awaits + `continue_await` |
| Agent used long sleep while a terminal was held | Client-side sleep instead of re-call | Re-call when `continue_await=true` |
| Suite marked ok with null profit | Null metrics treated as empty success | Require usable report + parsed ticks |
| Cold satellites return `run_id=0` | MCP up but tester bridge still cold | MCP-ready wait and restart retries |
| Day B shows Day A metrics | Sticky reused report | Fingerprint and run_id checks |
| Satellite cannot open an INI | File only on another Profiles tree | Per-terminal resolve and auto-mirror |
| Await spins while boxes are cold | No fail-fast on dead process | Dead / stalled / fleet-offline errors |

## Fleet paths and MetaEditor

Every terminal must have an install `path`. A paired MetaEditor block is strongly recommended.

- `orchestrator_terminal_connection` returns path, MCP names, and the paired MetaEditor bundle
- `orchestrator_terminal_process` can start, stop, or restart terminal / metaeditor / both
- Auto-start skips components that were explicitly stopped (hold-down)
- End of session: `scripts/shutdown_session.ps1`

## Routing (`work_kind`)

| Kind | Behavior |
|------|----------|
| `test` / `backtest` / `optimize` | Prefer non-official |
| `compile` / `compile_and_test` | Official only (no fanout) |
| `any` | Latency-based |

## Agent dialogue

Use `orchestrator_dialogue_post` / `_list` / `_ack` to negotiate compile vs test, share bot ids, or hand off work. Prefer a shared `topic` such as `coord` or your project name.

## Maintenance

Operators call `orchestrator_maintenance_enter` before upgrading OrchMT5, then `orchestrator_maintenance_exit` when ready. Agents learn readiness from status without blind sleeps.
