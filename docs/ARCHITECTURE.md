# OrchMT5 architecture

OrchMT5 (MCP MetaTrader Orchestrator) coordinates exclusive access to a MetaTrader 5 fleet for multiple AI agents.

## Goals

1. Mutual exclusion across AI agents sharing MetaTrader MCP terminals
2. Prefer satellites for backtests; keep compile on the official MetaEditor pair
3. Survive client MCP hard-timeouts (~30s) with slice awaits
4. Detect contaminated Strategy Tester reports before agents aggregate results

## Components

```text
MCP client
   |
   v
server.py          MCP tool surface (stdio or HTTP :22500)
   |
   v
engine.py          leases, FIFO, suites, await loops, guards
   |-- routing.py       work_kind selection
   |-- tester_guards.py report parse + contamination checks
   |-- store.py         data/state.json persistence
   |-- processctl       terminal64 / MetaEditor lifecycle
   |-- mcp_bridge       downstream JSON-RPC to terminal MCP
   '-- notify           optional Discord embeds
```

## Lease model

- Default `session=true`: one sticky lease for many jobs
- Heartbeat refreshes liveness without shrinking an extended deadline
- Stale heartbeat reclaim frees abandoned sticky sessions
- Cooldown after release reduces thrash between agents

## Suite pipeline

For each INI day:

1. Resolve or mirror the INI into the target terminal `Profiles\Tester`
2. Drain a busy tester if needed
3. Start the backtest; on `run_id=0`, restart, wait for MCP ready, then retry
4. Await stop with MCP-safe slices
5. Settle the report; reject contamination, sticky fingerprints, and null metrics
6. Flatten metrics into suite results (`tester_report` keeps the full blob)

## Contamination guards

Typical invalid days OrchMT5 refuses to treat as success:

- Report symbol does not match the INI symbol
- Zero trades with suspiciously low tick counts on a day that should trade
- Identical profit / trades / ticks fingerprint reused from a previous day
- `ok=true` with no usable report and no parsed ticks

## Process hold-down

An explicit stop sets hold-down so auto-start will not revive that component. This is intentional after end-of-session teardown. Clear it with start / restart, or an intentional fleet wake.

## Configuration sources

1. `config/terminals.yaml` (or `ORCH_TERMINALS_CONFIG`)
2. `config/tokens.env` via python-dotenv
3. Process environment overrides where documented
