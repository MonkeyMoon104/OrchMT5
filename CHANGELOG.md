# Changelog

## 1.7.6

- `suite_day_looks_contaminated`: allow intentional `Symbol=EURUSD` when the Tester
  INI expected symbol is EURUSD (Market Pure validators). Still flags EURUSD when the
  INI asked for gold/MASTER (true fallback contamination).

## 1.7.5

- `tester_run_and_await` missing_run_id soft-settle: shorter bridge wait (≤12s) so
  Cursor MCP calls do not opaque-timeout during cold-tester storms (F213)
- Clearer `hint` on missing_run_id return (re-call after MW sync / process restart)

## 1.7.4

- Fix CI `test_routing_mismatch_held_lease`: empty fleet map no longer treats every
  sticky renew as a fit — use `official_terminal_id` when TerminalSpec is missing

## 1.7.3

- Fix stale pooled MCP sessions after `terminal_process` start/stop/restart: drop
  bridge(s) for terminal + MetaEditor URLs so the next `tools/call` re-initializes
  instead of returning persistent `http_404` (no more orch HTTP restart workaround)
- `call_terminal_tool`: one automatic reinit retry on `http_404` / `http_401` / dead session
- `tester_run_and_await`: prefer soft settle on `missing_run_id` / start 404 (attempts 1–2);
  process restart only on final attempt to avoid re-poisoning the pool

## 1.7.2

- Demote skip/hide GDI+ helper HWNDs (`GDI+ Window`) so satellite MetaEditor/terminal
  no longer appear twice on the taskbar after background start

## 1.7.1

- Platform: structlog JSON logs, prometheus `/metrics` ops port + `orchestrator_metrics`
- `ORCH_HTTP_TOKEN` on ops companion; `ORCH_STRICT_SECRETS`; PidFileLock for HTTP singleton
- Suite day checkpoints + `aborted_on_restart` on boot; `orchestrator_doctor` / `python -m orchestrator.doctor`
- Discord UA `OrchMT5/<ver>` + 429 Retry-After; pytest CI offline

## 1.7.0

- SOLID service facades: Lease/Process/Tester/Suite/Ops under orchestrator.services
- Unified work_kind sets in routing.py (single source of truth)

## 1.6.22

- McpGateway pooled httpx + SSE parse + tenacity retry
- Parallel ensure_fleet; one-probe tester_await; honest health; in-house circuit
- portalocker + orjson + fsync state store

## 1.6.21

- Fanout-safe session_end (wake only when zero leases remain or scoped terminal)
- Refuse silent dual-hold on routing mismatch (require allow_multi)
- Suite mutex per agent+terminal; stall/dead cancel suite + tester_stop
- Cancel token in _await_until_done; claim_job ownership; ambiguous lease on HB/release/extend
- Heartbeat allowed during maintenance; suite_ok vs ok envelope; fleet_shutdown ok aggregation
- Stall map lock; FIFO promote while holding official for test kinds
All notable changes to OrchMT5 (MCP MetaTrader Orchestrator) are documented here.

## 1.6.20

- Fix MCP bridge masking nested `{"ok":false}` as success
- Fix sticky `reserve` renew wiping `extend_session` TTL (use `_touch_lease`)
- Fix sticky renew pinning official for backtest; fall through to satellite
- Fix `list_terminals` expire side-effects on snapshot copies
- Fix `ensure_fleet(force=true)` blocked by hold-downs; demote only started PIDs
- Fix `report_is_usable` accepting empty run_id when expect_run_id is set
- Fix missing-symbol contamination gap; reject sentinel `run_id` remembers
- Fix `tester_await` `ok=true` on unusable reports; ambiguous multi-lease require `terminal_id`
- Fix `release_all`/`release_fleet` always reporting ok; quarantine corrupt state.json
- Faster process scan via EnumProcesses (no twin starts on WMI failure)
- Demote poll settles full window (splash then main HWND); Win32 BOOL ABI fix
- `start_http.ps1` refuses twin start when port still held after reclaim

## 1.6.19

- Background fleet start/restart: `SW_SHOWMINNOACTIVE` + post-start HWND demote so
  satellites do not steal focus from Cursor or other apps
- `orchestrator_terminal_process` action `demote` (minimize without activate)
- `ensure_fleet` late demote sweep after any package start
- Process start uses `CREATE_NEW_PROCESS_GROUP` + STARTUPINFO show flags on Windows

## 1.6.18

- Public brand: OrchMT5 / MCP MetaTrader Orchestrator
- Repository renamed to https://github.com/MonkeyMoon104/OrchMT5
- Clean commit history and public docs
- Extract Strategy Tester guards into `tester_guards.py`
- Documentation comments kept as docstrings only

## 1.6.17

- Suite `empty_ok` requires a usable report with parsed ticks
- Reject `ok=true` days that have all-null metrics (ghost empty success)

## 1.6.16

- Restart dedupe keeps newest `terminal64` PID only (twin process after restart)
- Longer soft-wait after `missing_run_id` plus MCP-ready probe on cold satellites

## 1.6.15

- `tester_await` continues settling the report after stop when profit is still null
- `stop_http.ps1` kills orphan twin orchestrator Python processes on the same repo

## 1.6.14

- Wait until terminal MCP accepts `initialize` after restart
- Soft-settle `missing_run_id` on first attempt before kill
- Suite restart uses `component=both` plus ready probe

## 1.6.13

- Sticky metrics fingerprint reject (identical profit/trades/ticks)
- INI Symbol vs report Symbol mismatch reject
- `continue_on_day_fail` plus suite `ok_count` / `fail_count` / `sigma_ok`

## 1.6.12

- Per-terminal INI resolve and auto-mirror into target `Profiles\Tester`
- `tester_suite_cancel`
- Reject EURUSD / low-tick contamination

## 1.6.11

- Suite rejects sticky or reused `run_id`s
- Requires usable report (or a true empty day)

## 1.6.10

- Wrap whole suite day-attempt so `ReadTimeout` cannot abort remaining days

## 1.6.9

- Fail-fast: `terminal_process_dead`, `tester_stalled`, `suite_stalled`, `fleet_offline`
- `fleet_shutdown(keep_official=true)`

## 1.6.8

- `run_and_await` auto `ensure_fleet` plus `run_id=0` restart retries
- `release_fleet` clears all agents' leases
- `shutdown_session.ps1` end-of-session helper

## Earlier

Session leases, FIFO, dialogue board, maintenance mode, Discord embeds, `ready_pack`, fanout, and MCP-safe await slices landed in the 1.6.x line before the entries above.



