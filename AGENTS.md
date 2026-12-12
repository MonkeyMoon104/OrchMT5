# Multi-AI agent guide

Any MCP-capable AI runtime can use this service. Follow this contract so agents do not collide on MetaTrader terminals.

## Mandatory gate

1. Call `orchestrator_status` (prefer `slim=true`) or `orchestrator_health_check`.
2. If `maintenance.active` is true: do **not** reserve. Poll until `active` is false (watch `generation`).
3. **Fast path:** `orchestrator_ready_pack(agent_id, work_kind=...)` for fleet wake + health + reserve + connection.
4. Or classic: `orchestrator_reserve_terminal(session=true, work_kind=...)`. Hold one lease for the whole session.
5. Heartbeat while working. Silence longer than `lease_heartbeat_stale_sec` (default **600s**) reclaims the box even if sticky TTL remains. Near TTL end use `orchestrator_extend_session` (headroom survives heartbeat).
6. If busy: LOOP `orchestrator_reserve_await` (MCP-safe ~25s slices). When `continue_await=true`, re-call immediately. Ghost holders: `orchestrator_reclaim_stale` or `orchestrator_release_terminal(..., force=true)`.
7. `orchestrator_session_remaining` for TTL left. Optional: LOOP `orchestrator_session_await` for end-of-session push.
8. Release only when the **whole session** ends (`release_terminal` / `release_all`). `complete_job` does not free the box.

## Parallel power

| Tool | Use when |
|------|----------|
| `orchestrator_ready_pack` | Start of any session |
| `orchestrator_reserve_fanout(count=N)` | N parallel backtests (not for compile) |
| `orchestrator_release_all` | Cleanup after fanout |
| `orchestrator_reserve_await` | Fleet / official busy: slice-wait |
| `orchestrator_extend_session` | Long BT / opt needs more sticky TTL |
| `orchestrator_tester_run_suite` | Preferred for 2+ INIs |
| `orchestrator_tester_suite_await` | Preferred waiter after `run_suite` |
| `orchestrator_tester_await` | Single BT waiter (loop until finished) |
| `orchestrator_compile_file` | Compile via leased MetaEditor |
| `orchestrator_release_fleet` | Force-release every lease (any agent) |
| `orchestrator_fleet_shutdown` | Release + stop packages (`keep_official` optional) |
| `orchestrator_mcp_tool` | Generic MCP proxy on leased box |
| `orchestrator_reclaim_stale` | Drop heartbeat-stale / TTL-expired leases |

## Strategy Tester

### Multi-window OOS (2+ INIs)

```text
r = orchestrator_tester_run_suite(agent_id=..., config_paths=["A.ini", "B.ini"])
while True:
    s = orchestrator_tester_suite_await(agent_id=..., suite_id=r.suite_id)
    if s.finished:
        break
    # continue_await -> call again now (no long sleep)
```

### Single BT

```text
while True:
    r = orchestrator_tester_await(agent_id=..., run_id=..., fetch_report=true)
    if r.finished:
        break
    # continue_await -> call again now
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

- Bare INI / SET names resolve under `MQL5\Profiles\Tester` of the **target** terminal.
- If `tester_busy` / `tester_still_started`: await `previous_run_id` first (or use `run_suite`, which drains).
- Do **not** blind-sleep 60 to 180 seconds waiting for tester.
- Do **not** pass unsafe long blocks from clients that hard-timeout around 30s.
- Recover lost `run_id` with `tester_last` / `tester_status(run_id="")` / `activity_log(kind="tester")`.
- HTTP is **`http://127.0.0.1:22500/mcp`** (not `:22400`).

Sticky TTL defaults: backtest **2400s**, compile **3600s**, optimize **7200s**, other **900s**. Heartbeat-stale default **600s**.

## Known failure modes (productized)

These were production incidents turned into orchestrator guards. Names are generic on purpose.

| Symptom | Cause | Fix in orchestrator |
|---------|-------|---------------------|
| MCP `-32001` on long `reserve_await` | Tool blocked for minutes past client hard-timeout | Slice awaits + `continue_await` |
| Agent used long sleep while official held | Client-side sleep instead of re-call | Always re-call when `continue_await=true` |
| Client "looping" flags on multi-day seals | Tight status poll storms | Prefer `run_suite` + `suite_await` |
| Docs said `:22400` | Port rename drift | HTTP is `:22500/mcp` only |
| `extend_session` then snapped shorter | Heartbeat reset `expires_at` to sticky window | `_touch_lease` keeps max(old, now+sticky) |
| Suite payloads huge mid-run | Full tester reports embedded in every result | Flat metrics; full via `tester_report` |
| Suite `ok=true` with `profit=null` | Null metrics treated as empty day | `empty_ok` needs usable report + parsed ticks |
| Cold satellites `missing_run_id` / `run_id=0` | MCP up but tester bridge cold; twin `terminal64` | MCP-ready wait; restart dedupe newest PID |
| Finished day with false flat PnL | Await returned before report usable | Post-stop report settle until profit present |
| `stop_http` left port in use | Orphan twin python on `:22500` | Kill listen PIDs and repo orphans, retry |
| `config_paths` list rejected | Schema was string-only | Accept native list / JSON array string |
| Day B showed Day A metrics | Sticky / reused report fingerprint | Match run_id; reject identical profit/trades/ticks |
| `ReadTimeout` aborted whole suite | Error escaped outer day try | Wrap whole day-attempt; retry + restart |
| Await spun while boxes cold | No fail-fast on dead process | `terminal_process_dead` / `tester_stalled` / `fleet_offline` |
| Ghost leases across agent ids | Multi-agent fanout abandoned sessions | `release_fleet` force-clears every lease |
| Satellite `access prohibited` on INI | INI only on official Profiles\Tester | Per-terminal resolve + auto-mirror |

## Fleet paths and MetaEditor

Every terminal must have install `path`. Paired `metaeditor` is strongly recommended.

- `orchestrator_terminal_connection` returns path, MCP names, paired MetaEditor bundle
- `orchestrator_terminal_process(component=terminal|metaeditor|both, action=status|start|stop|restart)`
- Auto-start starts stopped packages unless held down by explicit `stop`
- End-of-session: `scripts/shutdown_session.ps1` (HTTP off + close all MT packages)

## Routing (`work_kind`)

| Kind | Behavior |
|------|----------|
| `test` / `backtest` / `optimize` | Prefer non-official |
| `compile` / `compile_and_test` | Official only (no fanout) |
| `any` | Latency-based |

## Agent dialogue

Use `orchestrator_dialogue_post` / `_list` / `_ack` to negotiate compile vs test, share bot IDs, or hand off work. Prefer a shared `topic` such as `coord` or your project name.

## Maintenance

Operators call `orchestrator_maintenance_enter` before upgrading the orchestrator, then `orchestrator_maintenance_exit` when ready. Agents learn readiness from status without blind sleeps.
