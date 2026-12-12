# Trading Orchestrator

Multi-AI MCP service that arbitrates exclusive access to a fleet of MetaTrader 5 terminals (and paired MetaEditor instances). Concurrent AI agents never overlap Strategy Tester / compile / journal work, and idle boxes keep receiving jobs.

Works with any MCP-capable client (Cursor, Claude Desktop, custom agents, CI). Not tied to a single IDE or EA.

**Current version:** `1.6.18`  
**Default HTTP endpoint:** `http://127.0.0.1:22500/mcp`  
**License:** MIT

---

## Table of contents

1. [Why this exists](#why-this-exists)
2. [How it works](#how-it-works)
3. [Features](#features)
4. [Requirements](#requirements)
5. [Quick start](#quick-start)
6. [Configuration](#configuration)
7. [MCP client setup](#mcp-client-setup)
8. [Agent contract](#agent-contract)
9. [Strategy Tester suites](#strategy-tester-suites)
10. [Fleet process control](#fleet-process-control)
11. [Security](#security)
12. [Scripts](#scripts)
13. [Development](#development)
14. [Changelog](#changelog)

---

## Why this exists

Raw parallel MCP calls to MetaTrader collide when two agents share the same terminal:

- Strategy Tester starts overwrite each other
- Compile jobs race MetaEditor
- Journals / charts become inconsistent
- Agents invent long sleeps and hit MCP hard-timeouts (~30s)

This orchestrator sits in front of your terminals and provides:

- Exclusive **session leases** (sticky TTL by work kind)
- **Routing** (compile on official; backtests prefer satellites)
- **MCP-safe await slices** (~25s) so clients never block past hard-timeouts
- Background **multi-INI suites** with contamination guards
- FIFO wait line, dialogue board, maintenance mode, optional Discord embeds

---

## How it works

```text
  AI Agent A ──┐
  AI Agent B ──┼──> Orchestrator HTTP :22500/mcp
  AI Agent C ──┘         │
                         ├── lease / FIFO / heartbeat
                         ├── proxy compile / tester / charts
                         ▼
              ┌──────────────────────────┐
              │  official (MetaEditor)   │
              │  terminal1 .. terminalN  │
              └──────────────────────────┘
```

1. An agent calls `orchestrator_status` (or `ready_pack`).
2. The orchestrator reserves one terminal with a sticky session lease.
3. Work goes through orchestrator tools (`compile_file`, `tester_run_suite`, …) or, when needed, via `mcp_tool` proxy to the leased box.
4. The agent heartbeats while holding the lease; near TTL end it may `extend_session`.
5. When the whole session ends, the agent calls `release_terminal` / `release_all`.

State lives in `data/state.json` (gitignored). Secrets live in `config/tokens.env` (gitignored).

See also [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [AGENTS.md](AGENTS.md).

---

## Features

| Area | What you get |
|------|----------------|
| Leases | Sticky sessions by `work_kind` (backtest ~40m, compile ~60m, optimize ~120m) |
| Routing | Compile only on official; tests prefer non-official |
| Ready pack | One call: fleet wake + health + reserve + connection |
| Fanout | Reserve N free boxes for parallel backtests |
| Await slices | `tester_await` / `suite_await` / `reserve_await` return in ~25s with `continue_await` |
| Suites | Sequential multi-INI OOS with restart/retry, INI mirror, contamination reject |
| Guards | Reject EURUSD / low-tick ghosts, sticky identical metrics, null-profit "ok" days |
| Process | Start/stop/restart `terminal64` / MetaEditor; hold-down after explicit stop |
| Ops | FIFO wait, dialogue board, maintenance mode, activity log, Discord embeds |
| Cleanup | `release_fleet`, `fleet_shutdown`, `shutdown_session.ps1` |

---

## Requirements

- Windows (MetaTrader 5 is Windows-first)
- Python **3.11+**
- One or more MT5 installs with MCP bridges already listening (URLs you put in `terminals.yaml`)
- Network loopback access to those MCP ports

---

## Quick start

```powershell
git clone https://github.com/MonkeyMoon104/Orchestrator-terminalsmt5.git
cd Orchestrator-terminalsmt5

python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

copy config\terminals.example.yaml config\terminals.yaml
copy config\tokens.env.example config\tokens.env
```

1. Edit `config/terminals.yaml` with your install paths, MCP URLs, and unique `id`s.
2. Edit `config/tokens.env` with bearer tokens matching each `token_env`.
3. Smoke test:

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python scripts\smoke_test.py
```

4. Start always-on HTTP:

```powershell
.\scripts\start_http.ps1
```

5. Point your MCP client at `http://127.0.0.1:22500/mcp`.

Stop cleanly:

```powershell
.\scripts\stop_http.ps1              # orchestrator only
.\scripts\shutdown_session.ps1       # orchestrator + all fleet MT packages
.\scripts\stop_satellites.ps1        # satellites only (keep official)
```

---

## Configuration

### Layout

```text
config/terminals.example.yaml   # committed template
config/terminals.yaml           # your fleet (gitignored)
config/tokens.env.example       # committed template
config/tokens.env               # your secrets (gitignored)
data/                           # runtime state (gitignored except .gitkeep)
src/orchestrator/               # Python package
scripts/                        # start / stop / smoke / tests
docs/                           # architecture notes
AGENTS.md                       # mandatory agent contract
```

### Fleet YAML (excerpt)

```yaml
lease_ttl_sec: 120
session_ttl_sec: 900
session_ttl_compile_sec: 3600
session_ttl_optimize_sec: 7200
session_ttl_backtest_sec: 2400
lease_heartbeat_stale_sec: 600
release_cooldown_sec: 12
official_terminal_id: official
health_cache_sec: 5
fanout_max: 8
tester_poll_sec: 0.35
tester_await_slice_sec: 25
reserve_await_slice_sec: 25
suite_await_slice_sec: 25
auto_start_fleet: true
auto_start_metaeditor: true

terminals:
  - id: official
    role: terminal
    official: true
    label: MetaTrader Official
    path: C:\Program Files\MetaTrader 5
    terminal_exe: terminal64.exe
    url: http://127.0.0.1:22345/mcp
    mcp_name: metatrader-terminal-official
    token_env: ORCH_TERMINAL_OFFICIAL_TOKEN
    capabilities: [backtest, optimize, journal, charts, trade]
    metaeditor:
      url: http://127.0.0.1:22346/mcp
      mcp_name: metaeditor-terminal-official
      token_env: ORCH_METAEDITOR_OFFICIAL_TOKEN
      exe: metaeditor64.exe
```

Every terminal **must** have `path` (folder containing `terminal64.exe`). A paired `metaeditor` block is strongly recommended.

Optional env override: `ORCH_TERMINALS_CONFIG=/path/to/custom.yaml`.

### Tokens

```env
ORCH_TERMINAL_OFFICIAL_TOKEN=...
ORCH_METAEDITOR_OFFICIAL_TOKEN=...
ORCH_DISCORD_ENABLED=false
ORCH_DISCORD_WEBHOOK_URL=
```

Never commit real tokens. Discord is optional.

### Routing (`work_kind`)

| Kind | Behavior |
|------|----------|
| `test` / `backtest` / `optimize` | Prefer non-official; official only if necessary or `allow_official` |
| `compile` / `compile_and_test` | Official MetaEditor-paired terminal only |
| `any` | Latency-based |

---

## MCP client setup

### HTTP (recommended for multi-agent)

Register a streamable HTTP MCP server at:

`http://127.0.0.1:22500/mcp`

### Stdio

```json
"trading-orchestrator": {
  "command": "C:/path/to/Orchestrator-terminalsmt5/.venv/Scripts/python.exe",
  "args": ["-m", "orchestrator"],
  "cwd": "C:/path/to/Orchestrator-terminalsmt5",
  "env": {
    "PYTHONPATH": "C:/path/to/Orchestrator-terminalsmt5/src"
  }
}
```

---

## Agent contract

Full rules: [AGENTS.md](AGENTS.md). Short version:

1. `orchestrator_status` first. If `maintenance.active`, wait/poll.
2. Prefer `orchestrator_ready_pack(agent_id, work_kind=...)`.
3. Hold **one session lease** for the whole session. Heartbeat. Release once at the end.
4. For 2+ backtests: `tester_run_suite` then loop `tester_suite_await` until `finished=true`.
5. For single BT: loop `tester_await`. If `continue_await=true`, re-call immediately (no long sleeps).
6. Do not bypass the orchestrator with direct shared-fleet MCP calls.

---

## Strategy Tester suites

```text
r = orchestrator_tester_run_suite(agent_id=..., config_paths=["DayA.ini", "DayB.ini"])
while True:
    s = orchestrator_tester_suite_await(agent_id=..., suite_id=r.suite_id)
    if s.finished:
        break
    # continue_await -> call again now
```

Behavior highlights (v1.6.12+):

- Bare INI names resolve under the **target** terminal `MQL5\Profiles\Tester`
- Missing INIs can auto-mirror from other Terminal trees
- Foreign absolute paths remap into the leased box
- Suite rejects EURUSD / low-tick contamination, symbol mismatch, sticky identical metrics
- `empty_ok` requires a usable report with parsed ticks (null metrics are not "empty success")
- Optional `continue_on_day_fail=true` keeps Master sweeps alive after a bad day

---

## Fleet process control

| Tool / script | Purpose |
|---------------|---------|
| `orchestrator_terminal_process` | status / start / stop / restart (`terminal`, `metaeditor`, or `both`) |
| `orchestrator_ensure_fleet` | Start stopped packages that are not held down |
| `orchestrator_fleet_shutdown` | Release leases + stop packages (`keep_official=true` optional) |
| `scripts/shutdown_session.ps1` | Stop HTTP + close all MT packages |
| `scripts/stop_satellites.ps1` | Stop satellites only |

**Hold-down:** an explicit `stop` marks that component so auto-start will not revive it until you `start` / `restart` / clear hold. After `shutdown_session.ps1`, satellites may stay held down until you start them again intentionally.

---

## Security

- Do **not** commit `config/terminals.yaml`, `config/tokens.env`, `.env`, or `data/state.json`
- Only `*.example*` templates belong in git
- Bearer tokens protect local MetaTrader MCP endpoints: treat them as credentials
- Prefer loopback URLs; do not expose `:22500` or terminal MCP ports to the public internet without a reverse proxy and auth you control

See [SECURITY.md](SECURITY.md).

---

## Scripts

| Script | Purpose |
|--------|---------|
| `scripts/start_http.ps1` | Start orchestrator on `:22500` |
| `scripts/stop_http.ps1` | Stop listener + orphan python twins |
| `scripts/shutdown_session.ps1` | Full session teardown |
| `scripts/stop_satellites.ps1` | Stop non-official packages |
| `scripts/smoke_test.py` | Local lease / maintenance smoke |
| `scripts/test_*.py` | Guard / settle unit checks |

---

## Development

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python -m orchestrator          # stdio
.\scripts\start_http.ps1                        # HTTP
.\.venv\Scripts\python scripts\test_suite_guards_v1613.py
```

Package layout under `src/orchestrator/`:

| Module | Role |
|--------|------|
| `models.py` | Domain models |
| `routing.py` | `work_kind` / official selection |
| `engine.py` | Orchestration use-cases |
| `server.py` | MCP tool surface |
| `processctl.py` | Windows process start/stop |
| `mcp_bridge.py` | Downstream MCP client |
| `notify/discord.py` | Optional embeds |
| `store.py` | Persistent state |

Contributions: [CONTRIBUTING.md](CONTRIBUTING.md).

---

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for release notes (`v1.6.8` … `v1.6.18`).

---

## MCP tools (overview)

| Tool | Purpose |
|------|---------|
| `orchestrator_status` | Fleet + leases + maintenance |
| `orchestrator_health_check` | Probe terminals |
| `orchestrator_ready_pack` | Wake + reserve + connection |
| `orchestrator_reserve_terminal` | Session lease / FIFO |
| `orchestrator_reserve_fanout` | Parallel BT boxes |
| `orchestrator_reserve_await` | Slice-wait for a free box |
| `orchestrator_heartbeat` / `extend_session` | Keep sticky lease alive |
| `orchestrator_release_terminal` / `release_all` / `release_fleet` | Free leases |
| `orchestrator_tester_run_suite` / `suite_await` / `suite_status` / `suite_cancel` | Multi-INI OOS |
| `orchestrator_tester_run_and_await` / `tester_await` / `tester_report` | Single BT |
| `orchestrator_compile_file` | MetaEditor compile on official |
| `orchestrator_mcp_tool` | Generic proxy to leased MCP |
| `orchestrator_terminal_process` / `ensure_fleet` / `fleet_shutdown` | Process control |
| `orchestrator_dialogue_*` / `maintenance_*` / `activity_log` / `ping` | Ops extras |

---

## License

MIT. See [LICENSE](LICENSE).
