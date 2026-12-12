# Architecture

## Goals

1. Mutual exclusion across AI agents sharing MetaTrader MCP terminals
2. Prefer satellites for backtests; keep compile on the official MetaEditor pair
3. Survive client MCP hard-timeouts (~30s) via slice awaits
4. Detect contaminated Strategy Tester reports before agents aggregate PnL

## Components

```text
MCP client
   |
   v
server.py          MCP tool surface (stdio or HTTP :22500)
   |
   v
engine.py          leases, FIFO, suites, await loops, guards
   |-- routing.py  work_kind selection
   |-- store.py    data/state.json persistence
   |-- processctl  terminal64 / MetaEditor lifecycle
   |-- mcp_bridge  downstream JSON-RPC to terminal MCP
   '-- notify      optional Discord embeds
```

## Lease model

- Default `session=true`: one sticky lease for many jobs
- Heartbeat refreshes liveness without shrinking an extended deadline
- Stale heartbeat reclaim frees abandoned sticky sessions
- Cooldown after release reduces thrash between agents

## Suite pipeline

For each INI day:

1. Resolve / mirror INI into the target terminal `Profiles\Tester`
2. Drain busy tester if needed
3. Start backtest; on `run_id=0`, restart + MCP-ready + retry
4. Await stop with MCP-safe slices
5. Settle report; reject contamination / sticky fingerprints / null metrics
6. Flatten metrics into suite results (`tester_report` keeps full blob)

## Contamination guards

Typical invalid days the suite refuses to treat as success:

- Report symbol does not match INI symbol (example: INI asks custom symbol, report is EURUSD)
- Zero trades with suspiciously low tick counts on a day that should trade
- Identical profit/trades/ticks fingerprint reused from a previous day
- `ok=true` with no usable report and no parsed ticks

## Process hold-down

Explicit `stop` sets hold-down so auto-start will not revive that component. This is intentional after end-of-session teardown. Clear it with `start` / `restart` or an intentional fleet wake.

## Configuration sources

1. `config/terminals.yaml` (or `ORCH_TERMINALS_CONFIG`)
2. `config/tokens.env` via python-dotenv
3. Process environment overrides where documented
