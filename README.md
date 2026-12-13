# OrchMT5

**MCP MetaTrader Orchestrator** for MetaTrader 5 fleets.

OrchMT5 is an MCP service that gives multiple AI agents safe, exclusive access to your MT5 terminals and MetaEditor instances. Agents share a fleet without colliding on Strategy Tester, compile, journals, or charts.

| | |
|---|---|
| **Product** | OrchMT5 (MCP MetaTrader Orchestrator) |
| **Version** | 1.6.20 |
| **HTTP endpoint** | `http://127.0.0.1:22500/mcp` |
| **License** | MIT |
| **Repository** | https://github.com/MonkeyMoon104/OrchMT5 |

## Why OrchMT5

When several AI agents talk to MetaTrader MCP at the same time, work collides:

- Strategy Tester runs overwrite each other
- Compile jobs race MetaEditor
- Journals and charts become inconsistent
- Long blocking waits hit MCP client timeouts (~30 seconds)

OrchMT5 sits in front of your terminals and provides:

- Exclusive **session leases** (sticky TTL by work kind)
- Smart **routing** (compile on the official terminal; backtests prefer satellites)
- **MCP-safe await slices** (~25 seconds) so clients can poll safely
- Background **multi-INI suites** with contamination guards
- FIFO wait line, agent dialogue board, maintenance mode, optional Discord alerts

Any MCP-capable client can connect (IDE agents, desktop apps, custom bots, CI). OrchMT5 is not tied to one IDE or one Expert Advisor.

## How it works

```text
  AI Agent A  --+
  AI Agent B  --+-->  OrchMT5  :22500/mcp
  AI Agent C  --+         |
                          +-- lease / FIFO / heartbeat
                          +-- proxy compile / tester / charts
                          v
                 +--------------------------+
                 | official (MetaEditor)    |
                 | terminal1 .. terminalN   |
                 +--------------------------+
```

1. The agent checks status (or calls `ready_pack`).
2. OrchMT5 reserves one terminal with a sticky session lease.
3. Work goes through OrchMT5 tools (`compile_file`, `tester_run_suite`, and related APIs).
4. The agent sends heartbeats while holding the lease.
5. When the session is finished, the agent releases the lease.

Runtime state is stored in `data/state.json` (gitignored). Secrets live in `config/tokens.env` (gitignored).

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [AGENTS.md](AGENTS.md).

## Features

| Area | What you get |
|------|----------------|
| Leases | Sticky sessions by `work_kind` (backtest ~40m, compile ~60m, optimize ~120m) |
| Routing | Compile only on official; tests prefer non-official |
| Ready pack | One call: fleet wake + health + reserve + connection |
| Fanout | Reserve N free boxes for parallel backtests |
| Await slices | Short returns with `continue_await` so clients stay under MCP timeouts |
| Suites | Sequential multi-INI runs with restart, INI mirror, contamination checks |
| Guards | Reject bad EURUSD fallback days, sticky metrics, null-profit false successes |
| Process control | Start / stop / restart `terminal64` and MetaEditor |
| Ops | FIFO wait, dialogue board, maintenance mode, activity log, Discord |
| Cleanup | Fleet release, fleet shutdown, end-of-session script |

## Requirements

- Windows (MetaTrader 5 is Windows-first)
- Python 3.11 or newer
- One or more MT5 installs with MCP bridges already listening
- Loopback access to those MCP ports

## Quick start

```powershell
git clone https://github.com/MonkeyMoon104/OrchMT5.git
cd OrchMT5

python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

copy config\terminals.example.yaml config\terminals.yaml
copy config\tokens.env.example config\tokens.env
```

1. Edit `config/terminals.yaml` with install paths, MCP URLs, and unique ids.
2. Edit `config/tokens.env` with bearer tokens matching each `token_env`.
3. Smoke test:

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python scripts\smoke_test.py
```

4. Start the HTTP service:

```powershell
.\scripts\start_http.ps1
```

5. Point your MCP client at `http://127.0.0.1:22500/mcp`.

Stop cleanly:

```powershell
.\scripts\stop_http.ps1           # OrchMT5 only
.\scripts\shutdown_session.ps1    # OrchMT5 + all fleet MT packages
.\scripts\stop_satellites.ps1     # satellites only (keep official)
```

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
AGENTS.md                       # agent usage contract
```

### Fleet YAML (excerpt)

```yaml
lease_ttl_sec: 120
session_ttl_sec: 900
session_ttl_compile_sec: 3600
session_ttl_optimize_sec: 7200
session_ttl_backtest_sec: 2400
lease_heartbeat_stale_sec: 600
official_terminal_id: official
tester_await_slice_sec: 25
auto_start_fleet: true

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

Every terminal must have `path` (folder with `terminal64.exe`). A paired `metaeditor` block is strongly recommended.

Optional override: `ORCH_TERMINALS_CONFIG=/path/to/custom.yaml`.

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
| `test` / `backtest` / `optimize` | Prefer non-official; official only if needed or allowed |
| `compile` / `compile_and_test` | Official MetaEditor-paired terminal only |
| `any` | Latency-based |

## MCP client setup

### HTTP (recommended)

Register a streamable HTTP MCP server at:

`http://127.0.0.1:22500/mcp`

### Stdio

```json
"orchmt5": {
  "command": "C:/path/to/OrchMT5/.venv/Scripts/python.exe",
  "args": ["-m", "orchestrator"],
  "cwd": "C:/path/to/OrchMT5",
  "env": {
    "PYTHONPATH": "C:/path/to/OrchMT5/src"
  }
}
```

Tool names keep the `orchestrator_*` prefix for API stability.

## Agent contract

Full rules: [AGENTS.md](AGENTS.md). Short version:

1. Call `orchestrator_status` first. If maintenance is active, wait.
2. Prefer `orchestrator_ready_pack(agent_id, work_kind=...)`.
3. Hold one session lease for the whole session. Heartbeat. Release once at the end.
4. For 2+ backtests: `tester_run_suite`, then loop `tester_suite_await` until finished.
5. For a single backtest: loop `tester_await`. If `continue_await` is true, call again immediately.
6. Do not bypass OrchMT5 with direct shared-fleet MCP calls.

## Strategy Tester suites

```text
r = orchestrator_tester_run_suite(agent_id=..., config_paths=["DayA.ini", "DayB.ini"])
while True:
    s = orchestrator_tester_suite_await(agent_id=..., suite_id=r.suite_id)
    if s.finished:
        break
```

Highlights:

- Bare INI names resolve under the target terminal `MQL5\Profiles\Tester`
- Missing INIs can auto-mirror from other Terminal trees
- Foreign absolute paths remap into the leased box
- Contaminated or sticky reports are rejected
- Optional `continue_on_day_fail=true` keeps multi-day sweeps alive after a bad day

## Fleet process control

| Tool / script | Purpose |
|---------------|---------|
| `orchestrator_terminal_process` | status / start / stop / restart |
| `orchestrator_ensure_fleet` | Start stopped packages that are not held down |
| `orchestrator_fleet_shutdown` | Release leases and stop packages |
| `scripts/shutdown_session.ps1` | Stop OrchMT5 HTTP and close all MT packages |
| `scripts/stop_satellites.ps1` | Stop satellites only |

An explicit stop sets hold-down so auto-start will not revive that component until you start it again on purpose.

## Security

- Do not commit `config/terminals.yaml`, `config/tokens.env`, `.env`, or `data/state.json`
- Only example templates belong in git
- Treat MCP bearer tokens and Discord webhooks as secrets
- Keep OrchMT5 and terminal MCP ports on loopback unless you add auth you control

See [SECURITY.md](SECURITY.md).

## Scripts

| Script | Purpose |
|--------|---------|
| `scripts/start_http.ps1` | Start OrchMT5 on `:22500` |
| `scripts/stop_http.ps1` | Stop the listener and orphan processes |
| `scripts/shutdown_session.ps1` | Full session teardown |
| `scripts/stop_satellites.ps1` | Stop non-official packages |
| `scripts/smoke_test.py` | Local lease / maintenance smoke test |
| `scripts/test_*.py` | Guard and settle checks |

## Development

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python -m orchestrator
.\scripts\start_http.ps1
.\.venv\Scripts\python scripts\test_suite_guards_v1613.py
```

Python package layout under `src/orchestrator/`:

| Module | Role |
|--------|------|
| `models.py` | Domain models |
| `routing.py` | Work-kind selection |
| `engine.py` | Orchestration use-cases |
| `tester_guards.py` | Report parsing and contamination checks |
| `server.py` | MCP tool surface |
| `processctl.py` | Windows process control |
| `mcp_bridge.py` | Downstream MCP client |
| `notify/discord.py` | Optional Discord embeds |
| `store.py` | Persistent state |

Contributions: [CONTRIBUTING.md](CONTRIBUTING.md).

## Changelog

See [CHANGELOG.md](CHANGELOG.md).

## MCP tools (overview)

| Tool | Purpose |
|------|---------|
| `orchestrator_status` | Fleet, leases, maintenance |
| `orchestrator_health_check` | Probe terminals |
| `orchestrator_ready_pack` | Wake + reserve + connection |
| `orchestrator_reserve_terminal` | Session lease / FIFO |
| `orchestrator_reserve_fanout` | Parallel backtest boxes |
| `orchestrator_reserve_await` | Slice-wait for a free box |
| `orchestrator_heartbeat` / `extend_session` | Keep the sticky lease alive |
| `orchestrator_release_terminal` / `release_all` / `release_fleet` | Free leases |
| `orchestrator_tester_run_suite` / `suite_await` / `suite_status` / `suite_cancel` | Multi-INI runs |
| `orchestrator_tester_run_and_await` / `tester_await` / `tester_report` | Single backtest |
| `orchestrator_compile_file` | MetaEditor compile on official |
| `orchestrator_mcp_tool` | Generic proxy to the leased MCP |
| `orchestrator_terminal_process` / `ensure_fleet` / `fleet_shutdown` | Process control |
| `orchestrator_dialogue_*` / `maintenance_*` / `activity_log` / `ping` | Ops extras |

## License

MIT. See [LICENSE](LICENSE).
