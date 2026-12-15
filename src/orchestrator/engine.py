"""Orchestration engine: leases, FIFO, tester suites, process control, MCP proxy."""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from pathlib import Path as _FSPath
from typing import Any, Optional

from orchestrator import __version__
from orchestrator import tester_guards
from orchestrator.config import Settings
from orchestrator.mcp_gateway import call_terminal_tool, drop_bridges_for_urls
from orchestrator.models import (
    DialogueMessage,
    HoldDownInfo,
    Job,
    JobStatus,
    Lease,
    MaintenanceInfo,
    OrchestratorState,
    TerminalSpec,
    WaitRequest,
)
from orchestrator.notify import DiscordNotifier
from orchestrator.registry import probe_all, probe_http
from orchestrator.routing import (
    BACKTEST_KINDS as _BACKTEST_KINDS,
    COMPILE_KINDS as _COMPILE_KINDS,
    OPTIMIZE_KINDS as _OPTIMIZE_KINDS,
    TEST_KINDS as _TEST_KINDS,
    is_official,
    normalize_work_kind,
    pick_candidates,
)
from orchestrator.store import StateStore


def _now() -> float:
    """Return current unix time."""
    return time.time()


def _new_id(prefix: str) -> str:
    """Build a short unique id with a stable prefix."""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _fmt_remaining(sec: float) -> str:
    """Format remaining seconds as a short human string."""
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, sec_i = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {sec_i}s"
    if m:
        return f"{m}m {sec_i}s"
    return f"{sec_i}s"


class OrchestratorEngine:
    """Core use-cases for fleet leasing, Strategy Tester suites, and compile proxy."""

    def __init__(self, settings: Settings) -> None:
        assert settings.state_path is not None
        self.settings = settings
        self.store = StateStore(settings.state_path)
        self.terminals: dict[str, TerminalSpec] = {t.id: t for t in (settings.terminals or [])}
        self.notify = DiscordNotifier(
            settings.discord_webhook_url,
            enabled=settings.discord_enabled,
            username=settings.discord_username,
            debounce_sec=settings.discord_debounce_sec,
        )
        self._prev_online: dict[str, bool] = {}
        self._session_lock = threading.Lock()
        self._session_waiters: dict[str, list[tuple[threading.Event, dict[str, Any]]]] = {}
        self._session_end_cache: dict[str, dict[str, Any]] = {}
        self._reserve_waiters: list[tuple[threading.Event, dict[str, Any]]] = []
        self._health_cache: dict[str, Any] = {"at": 0.0, "health": {}}
        self._activity: deque[dict[str, Any]] = deque(maxlen=max(50, int(settings.activity_max_events)))
        self._tester_watches: dict[str, dict[str, Any]] = {}
        self._watch_lock = threading.Lock()

        self._tester_reports: dict[str, dict[str, Any]] = {}
        self._report_lock = threading.Lock()

        self._last_tester_by_terminal: dict[str, dict[str, Any]] = {}
        self._last_tester_lock = threading.Lock()

        self._suites: dict[str, dict[str, Any]] = {}
        self._suite_lock = threading.Lock()
        self._suite_by_agent: dict[str, str] = {}


        self._reserve_await_state: dict[str, dict[str, Any]] = {}
        self._session_await_state: dict[str, dict[str, Any]] = {}

        self._tester_progress_state: dict[str, dict[str, Any]] = {}
        self._suite_progress_state: dict[str, dict[str, Any]] = {}
        self._progress_stall_lock = threading.Lock()

        def _boot(st: OrchestratorState) -> None:
            if not st.started_at:
                st.started_at = _now()
            if st.maintenance is None:
                st.maintenance = MaintenanceInfo()

        self.store.mutate(_boot)
        # SOLID facades (v1.7.0) — same MCP API; services delegate into this engine.
        from orchestrator.services import (
            LeaseService,
            OpsService,
            ProcessService,
            SuiteRunner,
            TesterService,
        )

        self.leases = LeaseService(self)
        self.processes = ProcessService(self)
        self.tester = TesterService(self)
        self.suites = SuiteRunner(self)
        self.ops = OpsService(self)
        try:
            from orchestrator.suite_checkpoint import abort_incomplete_on_boot

            for crow in abort_incomplete_on_boot():
                sid = str(crow.get("suite_id") or "")
                if not sid:
                    continue
                with self._suite_lock:
                    self._suites[sid] = crow
                    aid = str(crow.get("agent_id") or "")
                    if aid:
                        self._suite_by_agent[aid] = sid
        except Exception:
            pass
        online = sum(1 for h in self.store.snapshot().health.values() if h.online)
        self.notify.orchestrator_started(len(self.terminals), online)

    def _checkpoint_suite(self, row: dict[str, Any]) -> None:
        try:
            from orchestrator.suite_checkpoint import write_checkpoint

            write_checkpoint(row)
        except Exception:
            pass

    def _ttl_for(self, session: bool, work_kind: str = "any") -> int:
        if not session:
            return self.settings.lease_ttl_sec
        kind = normalize_work_kind(work_kind)
        if kind in _COMPILE_KINDS:
            return int(self.settings.session_ttl_compile_sec)
        if kind in _OPTIMIZE_KINDS:
            return int(self.settings.session_ttl_optimize_sec)
        if kind in _BACKTEST_KINDS:
            return int(self.settings.session_ttl_backtest_sec)
        return int(self.settings.session_ttl_sec)

    def _touch_lease(self, lease: Lease) -> None:
        """Refresh heartbeat; never shrink an extend_session deadline below sticky floor.

        v1.6.6: heartbeat / quiet renew used to set expires_at = now + sticky TTL,
        wiping multi-hour extend_session headroom (Phase 263 compile_and_test suites).
        """
        lease.heartbeat_at = _now()
        floor = _now() + self._ttl_for(lease.session, lease.work_kind)
        lease.expires_at = max(float(lease.expires_at or 0.0), float(floor))

    def _held_lease_fits_request(
        self,
        lease: Lease,
        *,
        work_kind: str,
        allow_official: bool,
        prefer_non_official: bool,
    ) -> bool:
        """True when renewing ``lease`` satisfies the new work_kind / routing flags.

        v1.7.4: when the fleet map is empty (CI / missing terminals.yaml), still apply
        official-id routing via ``settings.official_terminal_id`` instead of blindly
        returning True (that renewed official for backtest and broke the golden test).
        """
        spec = self.terminals.get(lease.terminal_id)
        wk = normalize_work_kind(work_kind)
        if spec is None:
            off_id = (self.settings.official_terminal_id or "official").strip()
            off = lease.terminal_id == off_id
        else:
            off = is_official(spec, self.settings.official_terminal_id)
        if wk in _COMPILE_KINDS:
            return bool(off)
        if wk in _TEST_KINDS or prefer_non_official:
            if off and (prefer_non_official or not allow_official):
                return False
            return True
        return True

    @staticmethod
    def _dig_report_payload(rep: Any) -> dict[str, Any]:
        """Unwrap MCP/MetaTrader report envelopes to a flat metrics dict."""
        return tester_guards.dig_report_payload(rep)

    @classmethod
    def _suite_metrics_from_report(cls, rep: Any) -> dict[str, Any]:
        """Hoist flat Strategy Tester scalars from a cached or live report blob."""
        return tester_guards.suite_metrics_from_report(rep)

    @staticmethod
    def _normalize_symbol(sym: str) -> str:
        """Normalize a broker symbol string for comparison."""
        return tester_guards.normalize_symbol(sym)

    @classmethod
    def _ini_expected_symbol(cls, ini_path: str) -> str:
        """Best-effort Symbol= from a Tester INI (empty if unreadable)."""
        return tester_guards.ini_expected_symbol(ini_path)

    @classmethod
    def _suite_metrics_fingerprint(cls, metrics: dict[str, Any]) -> tuple[Any, ...] | None:
        """Fingerprint for sticky-report detection within a suite."""
        return tester_guards.suite_metrics_fingerprint(metrics)

    @classmethod
    def _suite_day_looks_contaminated(
        cls,
        metrics: dict[str, Any],
        *,
        expected_symbol: str = "",
    ) -> str:
        """Detect EURUSD fallback or symbol-mismatch contaminated days."""
        return tester_guards.suite_day_looks_contaminated(
            metrics, expected_symbol=expected_symbol
        )

    @classmethod
    def _report_is_usable(cls, rep: Any, *, expect_run_id: str = "") -> bool:
        """True when report is a real tester payload (not 'not found' / wrong run)."""
        return tester_guards.report_is_usable(rep, expect_run_id=expect_run_id)

    def _signal_reserve_waiters(self) -> None:
        with self._session_lock:
            waiters = list(self._reserve_waiters)
            self._reserve_waiters.clear()
        for event, box in waiters:
            box["woke"] = True
            box["at"] = _now()
            event.set()

    def _label(self, terminal_id: str) -> str:
        spec = self.terminals.get(terminal_id)
        return (spec.label if spec and spec.label else terminal_id) or terminal_id

    def _maintenance_block(self, st: OrchestratorState) -> Optional[dict[str, Any]]:
        m = st.maintenance
        if not m or not m.active:
            return None
        return {
            "ok": False,
            "error": "maintenance",
            "action": "wait_and_poll_orchestrator_status",
            "maintenance": m.model_dump(),
            "hint": "Orchestrator is under maintenance. Poll status until maintenance.active is false.",
        }

    def refresh_health(self, *, force: bool = False) -> dict[str, Any]:
        cache_ttl = max(0.0, float(self.settings.health_cache_sec))
        now = _now()
        if (
            not force
            and cache_ttl > 0
            and self._health_cache.get("health")
            and (now - float(self._health_cache.get("at") or 0.0)) < cache_ttl
        ):

            health = self._health_cache["health"]
            autostart = {"ok": True, "skipped": True, "reason": "health_cache", "actions": []}
        else:
            autostart = self.ensure_fleet_running(force=False)
            health = probe_all(self.terminals.values())
            self._health_cache = {"at": now, "health": health}
        transitions: list[tuple[str, bool, Any]] = []

        def _apply(st: OrchestratorState) -> dict[str, Any]:
            expired = self._expire_locked(st)
            st.health = health
            st.last_reconcile_at = _now()
            for tid, h in health.items():
                prev = self._prev_online.get(tid)
                if prev is None:
                    self._prev_online[tid] = h.online
                    continue
                if prev != h.online:
                    transitions.append((tid, h.online, h))
                self._prev_online[tid] = h.online
            promoted = self._promote_waiters_locked(st)
            status = self._status_locked(st)
            status["expired_leases"] = expired
            status["promoted"] = promoted
            status["autostart"] = autostart
            status["health_cached"] = bool(autostart.get("reason") == "health_cache")
            return status

        result = self.store.mutate(_apply)
        if result.get("promoted") or result.get("expired_leases"):
            self._signal_reserve_waiters()
        for tid, online, h in transitions:
            if online:
                self.notify.terminal_online(tid, label=self._label(tid), latency_ms=h.latency_ms)
            else:
                self.notify.terminal_offline(tid, label=self._label(tid), detail=h.detail)
        for row in result.get("expired_leases") or []:
            self.notify.session_free(
                row["terminal_id"],
                label=self._label(row["terminal_id"]),
                agent_id=row.get("agent_id", ""),
                reason="expired",
            )
        return result

    @staticmethod
    def _hold_key(terminal_id: str, component: str) -> str:
        return f"{terminal_id}:{component}"

    def ensure_fleet_running(self, *, force: bool = False) -> dict[str, Any]:
        """Start any stopped terminal/metaeditor unless explicitly held down."""
        import time as _time

        from orchestrator.processctl import process_status, start_process

        _t0 = _time.perf_counter()
        if not self.settings.auto_start_fleet and not force:
            return {"ok": True, "skipped": True, "reason": "auto_start_fleet_disabled", "actions": []}

        snap = self.store.snapshot()
        now = _now()
        min_interval = max(5.0, float(self.settings.auto_start_min_interval_sec))
        if (
            not force
            and snap.last_autostart_at
            and (now - float(snap.last_autostart_at)) < min_interval
        ):
            return {
                "ok": True,
                "skipped": True,
                "reason": "min_interval",
                "retry_in_sec": round(min_interval - (now - float(snap.last_autostart_at)), 1),
                "actions": [],
            }

        actions: list[dict[str, Any]] = []
        cleared_holds: list[str] = []
        if force:
            # force=True must actually wake packages after explicit stop / fleet_shutdown.
            def _clear_holds(st: OrchestratorState) -> dict[str, Any]:
                removed = []
                for key in list(st.hold_downs.keys()):
                    st.hold_downs.pop(key, None)
                    removed.append(key)
                return {"cleared": removed}

            cleared_holds = list(self.store.mutate(_clear_holds).get("cleared") or [])
            snap = self.store.snapshot()

        jobs: list[tuple[str, str, str, str]] = []
        for spec in self.terminals.values():
            for component, path, exe in (
                ("terminal", spec.path, spec.terminal_exe),
                (
                    "metaeditor",
                    (spec.metaeditor.path if spec.metaeditor else ""),
                    (spec.metaeditor.exe if spec.metaeditor else ""),
                ),
            ):
                if component == "metaeditor":
                    if spec.metaeditor is None:
                        continue
                    if not self.settings.auto_start_metaeditor and not force:
                        continue
                key = self._hold_key(spec.id, component)
                held = snap.hold_downs.get(key)
                if held is not None:
                    actions.append(
                        {
                            "terminal_id": spec.id,
                            "component": component,
                            "action": "skipped_hold_down",
                            "hold": held.model_dump(),
                        }
                    )
                    continue
                jobs.append((spec.id, component, path, exe))

        def _start_one(job: tuple[str, str, str, str]) -> dict[str, Any]:
            tid, component, path, exe = job
            st = process_status(path, exe)
            if st.get("scan_error"):
                return {
                    "terminal_id": tid,
                    "component": component,
                    "action": "start_failed",
                    "error": "process_scan_failed",
                    "scan_error": st.get("scan_error"),
                }
            if st.get("running"):
                return {
                    "terminal_id": tid,
                    "component": component,
                    "action": "already_running",
                    "exe_path": st.get("exe_path"),
                }
            # Shorter demote wait — background thread finishes demote; MCP returns sooner.
            started = start_process(path, exe, background=True, demote_wait_sec=2.0)
            return {
                "terminal_id": tid,
                "component": component,
                "action": "started" if started.get("ok") else "start_failed",
                "result": started,
            }

        if jobs:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            with ThreadPoolExecutor(max_workers=min(6, max(1, len(jobs)))) as pool:
                futs = [pool.submit(_start_one, j) for j in jobs]
                for fut in as_completed(futs):
                    try:
                        actions.append(fut.result())
                    except Exception as exc:
                        actions.append(
                            {
                                "action": "start_failed",
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                        )

        started_n = sum(1 for a in actions if a.get("action") == "started")
        failed_n = sum(1 for a in actions if a.get("action") == "start_failed")
        attempted = started_n + failed_n > 0 or any(
            a.get("action") == "already_running" for a in actions
        )
        if attempted:

            def _mark(st: OrchestratorState) -> dict[str, Any]:
                st.last_autostart_at = _now()
                return {"ok": True}

            self.store.mutate(_mark)

        # Demote ONLY packages we just started — never minimize an already-open official.
        from orchestrator.processctl import demote_process_windows

        demote_sweep: list[dict[str, Any]] = []
        for a in actions:
            if a.get("action") != "started":
                continue
            tid = str(a.get("terminal_id") or "")
            spec = self.terminals.get(tid)
            if spec is None:
                continue
            if a.get("component") == "metaeditor" and spec.metaeditor is not None:
                demote_sweep.append(
                    {
                        "terminal_id": tid,
                        "component": "metaeditor",
                        **demote_process_windows(
                            spec.metaeditor.path or spec.path,
                            spec.metaeditor.exe,
                            minimized=True,
                        ),
                    }
                )
            else:
                demote_sweep.append(
                    {
                        "terminal_id": tid,
                        "component": "terminal",
                        **demote_process_windows(spec.path, spec.terminal_exe, minimized=True),
                    }
                )
        out = {
            "ok": failed_n == 0,
            "forced": force,
            "started": started_n,
            "failed": failed_n,
            "actions": actions,
            "demote_sweep": demote_sweep,
            "cleared_holds": cleared_holds,
            "background_start": True,
            "elapsed_ms": round((_time.perf_counter() - _t0) * 1000.0, 1),
        }
        try:
            from orchestrator.metrics import ENSURE_FLEET

            ENSURE_FLEET.observe((_time.perf_counter() - _t0))
        except Exception:
            pass
        return out


    def _terminal_process_running(self, terminal_id: str, *, refresh: bool = False) -> dict[str, Any]:
        """Cheap process liveness for a configured terminal install path."""
        from orchestrator.processctl import process_status

        spec = self.terminals.get(terminal_id)
        if spec is None:
            return {"ok": False, "error": "unknown_terminal", "running": False, "terminal_id": terminal_id}
        st = process_status(spec.path, spec.terminal_exe, refresh=refresh)
        return {
            "ok": True,
            "terminal_id": terminal_id,
            "running": bool(st.get("running")),
            "exe_path": st.get("exe_path"),
            "processes": st.get("processes") or [],
        }

    def _fleet_process_snapshot(self, *, refresh: bool = False) -> dict[str, Any]:
        """How many fleet terminals have terminal64 running (ignores MCP health cache)."""
        rows: list[dict[str, Any]] = []
        running = 0
        for tid in self.terminals:
            row = self._terminal_process_running(tid, refresh=refresh)
            rows.append(row)
            if row.get("running"):
                running += 1
        return {
            "ok": True,
            "running": running,
            "total": len(self.terminals),
            "all_stopped": running == 0 and len(self.terminals) > 0,
            "terminals": rows,
        }

    def _track_progress_stall(
        self,
        store: dict[str, dict[str, Any]],
        key: str,
        signature: str,
        *,
        stall_sec: float,
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Cross-slice progress signature tracker. Returns stalled=True when frozen too long."""
        now = _now()
        stall_sec = max(15.0, float(stall_sec))
        with self._progress_stall_lock:
            prev = store.get(key) or {}
            if not signature:
                signature = prev.get("signature") or ""
            if signature and signature == prev.get("signature"):
                since = float(prev.get("since") or now)
            else:
                since = now
            row = {
                "signature": signature,
                "since": since,
                "updated_at": now,
                "frozen_sec": round(max(0.0, now - since), 1),
            }
            if extra:
                row.update(extra)
            store[key] = row
            stalled = bool(signature) and (now - since) >= stall_sec
            return {"stalled": stalled, **row}

    def _clear_progress_stall(self, store: dict[str, dict[str, Any]], key: str) -> None:
        with self._progress_stall_lock:
            store.pop(key, None)


    def _set_hold_downs(
        self,
        terminal_id: str,
        components: list[str],
        *,
        hold: bool,
        reason: str = "",
        by: str = "",
    ) -> list[dict[str, Any]]:
        changed: list[dict[str, Any]] = []

        def _mut(st: OrchestratorState) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for comp in components:
                key = self._hold_key(terminal_id, comp)
                if hold:
                    info = HoldDownInfo(
                        terminal_id=terminal_id,
                        component=comp,
                        reason=reason or "explicit_stop",
                        by=by or "orchestrator_terminal_process",
                        at=_now(),
                    )
                    st.hold_downs[key] = info
                    out.append({"key": key, "held": True, "hold": info.model_dump()})
                else:
                    prev = st.hold_downs.pop(key, None)
                    out.append(
                        {
                            "key": key,
                            "held": False,
                            "cleared": prev.model_dump() if prev else None,
                        }
                    )
            return out

        return self.store.mutate(_mut)

    def list_terminals(self, role: Optional[str] = None, only_online: bool = False) -> list[dict[str, Any]]:
        # Expire on the live store — never call _expire_locked on a snapshot copy
        # (that fired session-end side effects without removing leases) (v1.6.20).
        self.store.mutate(lambda st: {"expired": self._expire_locked(st)})
        snap = self.store.snapshot()
        rows = []
        now = _now()
        for spec in self.terminals.values():
            if role and spec.role.value != role:
                continue
            h = snap.health.get(spec.id)
            lease = snap.leases.get(spec.id)
            online = bool(h and h.online)
            if only_online and not online:
                continue
            cooldown_until = snap.cooldowns.get(spec.id, 0.0)
            me = spec.metaeditor
            hold_term = snap.hold_downs.get(self._hold_key(spec.id, "terminal"))
            hold_me = snap.hold_downs.get(self._hold_key(spec.id, "metaeditor"))
            rows.append(
                {
                    "id": spec.id,
                    "label": spec.label,
                    "role": spec.role.value,
                    "url": spec.url,
                    "path": spec.path,
                    "terminal_exe": spec.terminal_exe,
                    "mcp_name": spec.mcp_name,
                    "capabilities": spec.capabilities,
                    "official": bool(spec.official or spec.id == self.settings.official_terminal_id),
                    "online": online,
                    "latency_ms": h.latency_ms if h else None,
                    "health_detail": h.detail if h else "unchecked",
                    "path_ok": h.path_ok if h else None,
                    "hold_down": hold_term.model_dump() if hold_term else None,
                    "metaeditor": None
                    if me is None
                    else {
                        "id": me.id,
                        "label": me.label,
                        "url": me.url,
                        "path": me.path or spec.path,
                        "exe": me.exe,
                        "mcp_name": me.mcp_name,
                        "token_configured": bool(me.token),
                        "online": h.metaeditor_online if h else None,
                        "latency_ms": h.metaeditor_latency_ms if h else None,
                        "path_ok": h.metaeditor_path_ok if h else None,
                        "detail": h.metaeditor_detail if h else "unchecked",
                        "hold_down": hold_me.model_dump() if hold_me else None,
                    },
                    "busy": lease is not None and lease.expires_at > now,
                    "cooldown_until": cooldown_until if cooldown_until > now else None,
                    "lease": lease.model_dump() if lease and lease.expires_at > now else None,
                }
            )
        return rows

    def terminal_connection(self, terminal_id: str) -> dict[str, Any]:
        spec = self.terminals.get(terminal_id)
        if spec is None:
            return {"ok": False, "error": "unknown_terminal"}
        snap = self.store.snapshot()
        lease = snap.leases.get(terminal_id)
        h = snap.health.get(terminal_id)
        me = spec.metaeditor
        return {
            "ok": True,
            "id": spec.id,
            "label": spec.label,
            "role": spec.role.value,
            "official": bool(spec.official or spec.id == self.settings.official_terminal_id),
            "url": spec.url,
            "path": spec.path,
            "terminal_exe": spec.terminal_exe,
            "mcp_name": spec.mcp_name,
            "mcp_hint": spec.mcp_name,
            "token_configured": bool(spec.token),
            "capabilities": spec.capabilities,
            "metaeditor": None
            if me is None
            else {
                "id": me.id,
                "label": me.label,
                "url": me.url,
                "path": me.path or spec.path,
                "exe": me.exe,
                "mcp_name": me.mcp_name,
                "token_configured": bool(me.token),
                "capabilities": me.capabilities,
            },
            "lease": lease.model_dump() if lease else None,
            "health": h.model_dump() if h else None,
            "hint": "Use mcp_name / metaeditor.mcp_name in Cursor MCP. path is mandatory install folder for restart/start.",
        }

    def _invalidate_terminal_mcp_bridges(self, terminal_id: str) -> int:
        """Drop pooled MCP sessions for terminal (+ paired MetaEditor) after process churn.

        v1.7.3: terminal64 restart leaves OrchMT5 holding a dead Mcp-Session-Id; subsequent
        tools/call then return http_404 until the HTTP daemon is restarted. Clearing the
        pool forces a fresh initialize on the next call.
        """
        spec = self.terminals.get(terminal_id)
        if spec is None:
            return 0
        urls = [spec.url]
        if spec.metaeditor is not None and getattr(spec.metaeditor, "url", ""):
            urls.append(spec.metaeditor.url)
        return drop_bridges_for_urls(*urls)

    def terminal_process(
        self,
        terminal_id: str,
        *,
        component: str = "terminal",
        action: str = "status",
        reason: str = "",
        by: str = "",
    ) -> dict[str, Any]:
        from orchestrator.processctl import run_component_action

        spec = self.terminals.get(terminal_id)
        if spec is None:
            return {"ok": False, "error": "unknown_terminal"}
        comp = (component or "terminal").strip().lower()
        act = (action or "status").strip().lower()
        comps: list[str]
        if comp in ("both", "all"):
            comps = ["terminal"]
            if spec.metaeditor is not None:
                comps.append("metaeditor")
        elif comp in ("metaeditor", "editor"):
            comps = ["metaeditor"]
        else:
            comps = ["terminal"]

        if act == "stop":
            hold_info = self._set_hold_downs(
                terminal_id,
                comps,
                hold=True,
                reason=reason or "explicit_stop",
                by=by or "orchestrator_terminal_process",
            )
        elif act in ("start", "restart"):
            hold_info = self._set_hold_downs(terminal_id, comps, hold=False)
        else:
            # status/demote: report current holds (do not imply cleared).
            snap = self.store.snapshot()
            hold_info = []
            for c in comps:
                key = self._hold_key(terminal_id, c)
                held = snap.hold_downs.get(key)
                hold_info.append(
                    {
                        "key": key,
                        "held": held is not None,
                        "hold": held.model_dump() if held else None,
                    }
                )

        bridges_dropped = 0
        if act in ("stop", "start", "restart"):
            # Invalidate before/after process churn so callers never reuse a dead session.
            bridges_dropped = self._invalidate_terminal_mcp_bridges(terminal_id)

        if comp in ("both", "all"):
            term = run_component_action(spec.path, spec.terminal_exe, act)
            me_out: Optional[dict[str, Any]] = None
            if spec.metaeditor is not None:
                me_out = run_component_action(spec.metaeditor.path or spec.path, spec.metaeditor.exe, act)
            elif act != "status":
                me_out = {"ok": False, "error": "metaeditor_not_configured"}
            if act in ("stop", "start", "restart"):
                bridges_dropped = max(
                    bridges_dropped, self._invalidate_terminal_mcp_bridges(terminal_id)
                )
            ok = bool(term.get("ok")) and (me_out is None or bool(me_out.get("ok")) or act == "status")
            return {
                "ok": ok,
                "terminal_id": terminal_id,
                "component": "both",
                "action": act,
                "terminal": term,
                "metaeditor": me_out,
                "hold_downs": hold_info,
                "bridges_dropped": bridges_dropped,
                "hint": "stop marks hold-down (no auto-start). start/restart clears it.",
            }
        if comp in ("metaeditor", "editor"):
            if spec.metaeditor is None:
                return {"ok": False, "error": "metaeditor_not_configured", "terminal_id": terminal_id}
            out = run_component_action(spec.metaeditor.path or spec.path, spec.metaeditor.exe, act)
            if act in ("stop", "start", "restart"):
                bridges_dropped = max(
                    bridges_dropped, self._invalidate_terminal_mcp_bridges(terminal_id)
                )
            out["terminal_id"] = terminal_id
            out["component"] = "metaeditor"
            out["hold_downs"] = hold_info
            out["bridges_dropped"] = bridges_dropped
            out["hint"] = "stop marks hold-down (no auto-start). start/restart clears it."
            return out
        out = run_component_action(spec.path, spec.terminal_exe, act)
        if act in ("stop", "start", "restart"):
            bridges_dropped = max(
                bridges_dropped, self._invalidate_terminal_mcp_bridges(terminal_id)
            )
        out["terminal_id"] = terminal_id
        out["component"] = "terminal"
        out["hold_downs"] = hold_info
        out["bridges_dropped"] = bridges_dropped
        out["hint"] = "stop marks hold-down (no auto-start). start/restart clears it."
        return out

    def _wait_terminal_mcp_ready(
        self,
        terminal_id: str,
        *,
        timeout_sec: float = 45.0,
        poll_sec: float = 1.5,
    ) -> dict[str, Any]:
        """Block until the terminal MCP HTTP answers initialize (post-restart settle).

        v1.6.14: after terminal64 restart, Strategy Tester starts often return run_id=0
        for 10–30s while the MCP sidecar is still binding. Blind sleep(14) was not enough
        on cold satellites (missing_run_id storms).
        """
        spec = self.terminals.get(terminal_id)
        if spec is None:
            return {"ok": False, "error": "unknown_terminal", "terminal_id": terminal_id}
        deadline = _now() + max(5.0, float(timeout_sec))
        last_detail = "unchecked"
        probes = 0
        while _now() < deadline:
            probes += 1
            online, latency, detail = probe_http(
                spec.url, spec.token, timeout_sec=min(3.0, poll_sec + 1.0)
            )
            last_detail = detail
            if online:

                self._health_cache = {"at": 0.0, "health": {}}
                return {
                    "ok": True,
                    "terminal_id": terminal_id,
                    "ready": True,
                    "probes": probes,
                    "latency_ms": latency,
                    "detail": detail,
                    "waited_sec": round(max(0.0, float(timeout_sec) - (deadline - _now())), 2),
                }
            time.sleep(max(0.4, float(poll_sec)))
        return {
            "ok": False,
            "error": "mcp_not_ready",
            "terminal_id": terminal_id,
            "ready": False,
            "probes": probes,
            "detail": last_detail,
            "timeout_sec": timeout_sec,
        }

    def reserve_terminal(
        self,
        agent_id: str,
        *,
        purpose: str = "",
        bot_id: str = "",
        terminal_id: Optional[str] = None,
        role: str = "terminal",
        require_online: bool = True,
        capabilities: Optional[list[str]] = None,
        work_kind: str = "any",
        session: bool = True,
        allow_official: bool = False,
        fallback_official: bool = True,
        auto_wait: bool = True,
        allow_multi: bool = False,
        prefer_non_official: bool = False,
        exclude_terminal_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        if not agent_id.strip():
            raise ValueError("agent_id is required")
        work_kind = normalize_work_kind(work_kind)
        notify_busy: Optional[Lease] = None
        notify_wait: Optional[tuple[str, int, str]] = None
        notify_expired: list[dict[str, Any]] = []
        exclude_ids = list(exclude_terminal_ids or [])

        def _reserve(st: OrchestratorState) -> dict[str, Any]:
            nonlocal notify_busy, notify_wait
            block = self._maintenance_block(st)
            if block:
                return block
            notify_expired.extend(self._expire_locked(st))
            for lease in list(st.leases.values()):
                if lease.agent_id == agent_id and (not terminal_id or lease.terminal_id == terminal_id):
                    if allow_multi and not terminal_id:
                        break
                    # Sticky renew only when the held box still matches routing.
                    # Holding official then reserve_await(backtest) used to "succeed"
                    # by renewing official and never waiting for a satellite (v1.6.20).
                    if not terminal_id and not self._held_lease_fits_request(
                        lease,
                        work_kind=work_kind,
                        allow_official=allow_official,
                        prefer_non_official=prefer_non_official,
                    ):
                        # v1.6.21: no silent dual-hold — require allow_multi for second lease.
                        if allow_multi:
                            break
                        return {
                            "ok": False,
                            "error": "routing_mismatch_held_lease",
                            "held_lease": lease.model_dump(),
                            "requested_work_kind": work_kind,
                            "hint": (
                                "Held terminal does not match requested work_kind. "
                                "Pass allow_multi=true to hold both, or release the held lease first."
                            ),
                        }
                    lease.session = bool(session)
                    if work_kind and work_kind != "any":
                        lease.work_kind = work_kind
                    # Preserve extend_session headroom (same as heartbeat).
                    self._touch_lease(lease)
                    if purpose:
                        lease.purpose = purpose
                    if bot_id:
                        lease.bot_id = bot_id
                    return {
                        "ok": True,
                        "renewed": True,
                        "lease": lease.model_dump(),
                        "routing": {
                            "work_kind": lease.work_kind,
                            "official_terminal_id": self.settings.official_terminal_id,
                            "session": lease.session,
                            "session_ttl_sec": self._ttl_for(lease.session, lease.work_kind),
                        },
                    }

            candidates = pick_candidates(
                st,
                self.terminals,
                official_terminal_id=self.settings.official_terminal_id,
                terminal_id=terminal_id,
                role=role,
                require_online=require_online,
                capabilities=capabilities or [],
                work_kind=work_kind,
                allow_official=allow_official,
                fallback_official=fallback_official,
                prefer_non_official=prefer_non_official,
                exclude_terminal_ids=exclude_ids,
                respect_cooldown=True,
                now=_now(),
            )
            if not candidates:
                if auto_wait:
                    wait = self._enqueue_wait_locked(
                        st,
                        agent_id=agent_id,
                        bot_id=bot_id,
                        purpose=purpose,
                        work_kind=work_kind,
                        role=role,
                        session=session,
                        allow_official=allow_official,
                        fallback_official=fallback_official,
                        capabilities=capabilities or [],
                    )
                    pos = self._wait_position(st, wait.wait_id)
                    notify_wait = (agent_id, pos, work_kind)
                    return {
                        "ok": False,
                        "error": "no_terminal_available",
                        "queued": True,
                        "wait": wait.model_dump(),
                        "queue_position": pos,
                        "queue_hint": "FIFO wait line - keep heartbeat via orchestrator_wait_status; do not release/reserve thrash",
                        "free_online": self._count_free(st, role=role),
                        "routing": {
                            "work_kind": work_kind,
                            "official_terminal_id": self.settings.official_terminal_id,
                            "allow_official": allow_official,
                            "fallback_official": fallback_official,
                        },
                    }
                return {
                    "ok": False,
                    "error": "no_terminal_available",
                    "queued": False,
                    "queue_hint": "orchestrator_enqueue_wait or retry later",
                    "free_online": self._count_free(st, role=role),
                }

            if not allow_multi:
                st.wait_queue = [w for w in st.wait_queue if w.agent_id != agent_id]
            spec = candidates[0]
            ttl = self._ttl_for(session, work_kind)
            st.queue_seq += 1
            lease = Lease(
                terminal_id=spec.id,
                agent_id=agent_id,
                purpose=purpose,
                bot_id=bot_id,
                created_at=_now(),
                expires_at=_now() + ttl,
                heartbeat_at=_now(),
                lease_id=_new_id("lease"),
                session=bool(session),
                work_kind=work_kind,
                queue_seq=st.queue_seq,
            )
            st.leases[spec.id] = lease
            st.cooldowns.pop(spec.id, None)
            notify_busy = lease
            term = spec.model_dump()
            term.pop("token", None)
            return {
                "ok": True,
                "renewed": False,
                "lease": lease.model_dump(),
                "terminal": term,
                "routing": {
                    "work_kind": work_kind,
                    "picked_official": bool(spec.official or spec.id == self.settings.official_terminal_id),
                    "official_terminal_id": self.settings.official_terminal_id,
                    "session_ttl_sec": ttl if session else None,
                    "lease_ttl_sec": ttl,
                    "fifo_seq": lease.queue_seq,
                    "sticky_ttl": True,
                },
            }

        result = self.store.mutate(_reserve)
        for row in notify_expired:
            self.notify.session_free(
                row["terminal_id"],
                label=self._label(row["terminal_id"]),
                agent_id=row.get("agent_id", ""),
                reason="expired",
            )
        if notify_busy is not None and result.get("ok") and not result.get("renewed"):
            self.notify.session_busy(
                notify_busy.terminal_id,
                label=self._label(notify_busy.terminal_id),
                agent_id=notify_busy.agent_id,
                purpose=notify_busy.purpose,
                bot_id=notify_busy.bot_id,
                work_kind=notify_busy.work_kind,
                session=notify_busy.session,
                expires_in_sec=int(notify_busy.expires_at - _now()),
                queue_pos=notify_busy.queue_seq,
            )
        if notify_wait is not None:
            self.notify.wait_enqueued(notify_wait[0], notify_wait[1], notify_wait[2])
        return result

    def heartbeat_lease(self, agent_id: str, terminal_id: Optional[str] = None, lease_id: Optional[str] = None) -> dict[str, Any]:
        def _hb(st: OrchestratorState) -> dict[str, Any]:
            # v1.6.21: heartbeat allowed during maintenance (freeze TTL); only reserve/start blocked.
            self._expire_locked(st)
            matches = self._find_leases(
                st, agent_id=agent_id, terminal_id=terminal_id, lease_id=lease_id
            )
            if not matches:
                return {"ok": False, "error": "lease_not_found"}
            if len(matches) > 1 and not terminal_id and not lease_id:
                return {
                    "ok": False,
                    "error": "ambiguous_lease",
                    "terminals": [m.terminal_id for m in matches],
                    "hint": "Pass terminal_id (or lease_id) when holding multiple fanout leases.",
                }
            lease = matches[0]
            self._touch_lease(lease)
            remaining = max(0.0, lease.expires_at - _now())
            return {
                "ok": True,
                "lease": lease.model_dump(),
                "remaining_sec": int(remaining),
                "remaining_human": _fmt_remaining(remaining),
                "session_ttl_sec": self._ttl_for(lease.session, lease.work_kind),
                "listeners": self._listener_count(agent_id),
                "maintenance_active": bool(st.maintenance and st.maintenance.active),
            }

        return self.store.mutate(_hb)


    def heartbeat(self, agent_id: str, terminal_id: Optional[str] = None, lease_id: Optional[str] = None) -> dict[str, Any]:
        return self.heartbeat_lease(agent_id, terminal_id=terminal_id, lease_id=lease_id)

    def reclaim_stale_leases(self, agent_id: str = "") -> dict[str, Any]:
        """Force a heartbeat-stale + TTL expiry pass and promote FIFO waiters."""

        def _rc(st: OrchestratorState) -> dict[str, Any]:
            expired = self._expire_locked(st)
            return {
                "ok": True,
                "reclaimed": expired,
                "count": len(expired),
                "lease_heartbeat_stale_sec": int(
                    getattr(self.settings, "lease_heartbeat_stale_sec", 600) or 600
                ),
                "caller": agent_id or None,
                "free_online_hint": "call orchestrator_status / ready_pack after reclaim",
            }

        result = self.store.mutate(_rc)
        if result.get("count"):
            self._signal_reserve_waiters()
        return result

    def session_remaining(
        self,
        agent_id: str,
        terminal_id: Optional[str] = None,
        lease_id: Optional[str] = None,
    ) -> dict[str, Any]:
        def _rem(st: OrchestratorState) -> dict[str, Any]:
            self._expire_locked(st)
            lease = self._find_lease(st, agent_id=agent_id, terminal_id=terminal_id, lease_id=lease_id)
            if lease is None:
                ended = self._peek_session_end(agent_id)
                if ended:
                    return {
                        "ok": True,
                        "active": False,
                        "finished": True,
                        "remaining_sec": 0,
                        "remaining_human": "0s",
                        "end": ended,
                        "hint": "session already ended - call orchestrator_session_await only while holding a lease to be pushed at finish",
                    }
                return {"ok": False, "error": "lease_not_found", "active": False, "finished": False}
            remaining = max(0.0, lease.expires_at - _now())
            return {
                "ok": True,
                "active": True,
                "finished": False,
                "remaining_sec": int(remaining),
                "remaining_human": _fmt_remaining(remaining),
                "expires_at": lease.expires_at,
                "lease": lease.model_dump(),
                "listeners": self._listener_count(agent_id),
                "hint": "use orchestrator_session_await to block until release/expiry (push only if you keep listening)",
            }

        return self.store.mutate(_rem)

    def _mcp_safe_slice_cap(self, slice_sec: Optional[float], default_slice: float) -> float:
        """Clamp one MCP tool-call block so Cursor clients never hit -32001 (~30–40s)."""
        mcp_safe_max = max(
            5.0,
            float(getattr(self.settings, "tester_await_mcp_safe_max_sec", 30.0) or 30.0),
        )
        raw = float(slice_sec if slice_sec is not None and slice_sec > 0 else default_slice)
        return min(mcp_safe_max, max(5.0, raw))

    def session_await(
        self,
        agent_id: str,
        terminal_id: Optional[str] = None,
        lease_id: Optional[str] = None,
        timeout_sec: float = 900.0,
        slice_sec: Optional[float] = None,
        wait_deadline_at: float = 0.0,
    ) -> dict[str, Any]:
        """
        Listen until session ends - MCP-safe slices (v1.6.5).
        Each call blocks ≤~25s; if continue_await=true re-call immediately (no AwaitShell).
        """
        if not agent_id.strip():
            raise ValueError("agent_id is required")
        aid = agent_id.strip()
        timeout_sec = max(1.0, float(timeout_sec))
        slice_cap = self._mcp_safe_slice_cap(
            slice_sec,
            float(getattr(self.settings, "session_await_slice_sec", 25.0) or 25.0),
        )
        now = _now()
        prev = self._session_await_state.get(aid) or {}
        if wait_deadline_at and float(wait_deadline_at) > now:
            deadline = float(wait_deadline_at)
        elif prev.get("deadline_at") and float(prev["deadline_at"]) > now:
            deadline = float(prev["deadline_at"])
        else:
            deadline = now + timeout_sec
        self._session_await_state[aid] = {
            "deadline_at": deadline,
            "terminal_id": terminal_id,
            "lease_id": lease_id,
            "updated_at": now,
        }

        def _prep(st: OrchestratorState) -> dict[str, Any]:
            self._expire_locked(st)
            lease = self._find_lease(st, agent_id=aid, terminal_id=terminal_id, lease_id=lease_id)
            if lease is None:
                ended = self._peek_session_end(aid)
                if ended:
                    return {"ok": True, "finished": True, "pushed": False, "already_ended": True, "end": ended}
                return {"ok": False, "error": "lease_not_found", "finished": False}
            remaining = max(0.0, lease.expires_at - _now())
            return {
                "ok": True,
                "finished": False,
                "listen": True,
                "lease_id": lease.lease_id,
                "terminal_id": lease.terminal_id,
                "remaining_sec": int(remaining),
            }

        prep = self.store.mutate(_prep)
        if not prep.get("ok") or prep.get("finished") or not prep.get("listen"):
            self._session_await_state.pop(aid, None)
            if isinstance(prep, dict):
                prep["continue_await"] = False
            return prep

        event = threading.Event()
        box: dict[str, Any] = {}
        with self._session_lock:
            self._session_waiters.setdefault(aid, []).append((event, box))

        overall_left = max(0.0, deadline - _now())
        lease_left = max(1.0, float(prep.get("remaining_sec", 1)) + 2.0)
        wait_budget = min(slice_cap, overall_left, lease_left)
        got = event.wait(timeout=max(0.1, wait_budget))
        with self._session_lock:
            lst = self._session_waiters.get(aid, [])
            self._session_waiters[aid] = [(e, b) for e, b in lst if e is not event]
            if not self._session_waiters.get(aid):
                self._session_waiters.pop(aid, None)

        if got and box:
            self._session_await_state.pop(aid, None)
            return {
                "ok": True,
                "finished": True,
                "pushed": True,
                "continue_await": False,
                "listening": True,
                "message": "session finished",
                "end": dict(box),
                "slice_sec": slice_cap,
            }

        def _after(st: OrchestratorState) -> dict[str, Any]:
            self._expire_locked(st)
            lease = self._find_lease(st, agent_id=aid, terminal_id=terminal_id, lease_id=lease_id)
            if lease is None:
                ended = self._peek_session_end(aid) or {
                    "reason": "ended_unobserved",
                    "agent_id": aid,
                    "ended_at": _now(),
                }
                self._session_await_state.pop(aid, None)
                return {
                    "ok": True,
                    "finished": True,
                    "pushed": False,
                    "continue_await": False,
                    "timed_out": False,
                    "end": ended,
                }
            remaining = max(0.0, lease.expires_at - _now())
            overall_left = max(0.0, deadline - _now())
            if overall_left <= 0.05:
                self._session_await_state.pop(aid, None)
                return {
                    "ok": True,
                    "finished": False,
                    "pushed": False,
                    "continue_await": False,
                    "timed_out": True,
                    "remaining_sec": int(remaining),
                    "remaining_human": _fmt_remaining(remaining),
                    "lease": lease.model_dump(),
                    "wait_deadline_at": deadline,
                    "hint": "overall wait timeout - session still active; re-call with a new timeout_sec if needed",
                }
            return {
                "ok": True,
                "finished": False,
                "pushed": False,
                "continue_await": True,
                "slice_elapsed": True,
                "timed_out": False,
                "remaining_sec": int(remaining),
                "remaining_human": _fmt_remaining(remaining),
                "deadline_remaining_sec": int(overall_left),
                "wait_deadline_at": deadline,
                "slice_sec": slice_cap,
                "lease": lease.model_dump(),
                "hint": (
                    "still active - call orchestrator_session_await AGAIN immediately "
                    f"(continue_await; slice≤{int(slice_cap)}s; no AwaitShell)"
                ),
            }

        return self.store.mutate(_after)

    def release_terminal(
        self,
        agent_id: str,
        terminal_id: Optional[str] = None,
        lease_id: Optional[str] = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        released_lease: Optional[Lease] = None
        promoted: list[dict[str, Any]] = []

        def _rel(st: OrchestratorState) -> dict[str, Any]:
            nonlocal released_lease, promoted
            self._expire_locked(st)
            matches = self._find_leases(
                st, agent_id=agent_id, terminal_id=terminal_id, lease_id=lease_id
            )
            if len(matches) > 1 and not terminal_id and not lease_id and not force:
                return {
                    "ok": False,
                    "error": "ambiguous_lease",
                    "terminals": [m.terminal_id for m in matches],
                    "hint": "Pass terminal_id (or lease_id) when releasing one of multiple fanout leases.",
                }
            lease = matches[0] if matches else None
            if lease is None and force:

                if terminal_id and terminal_id in st.leases:
                    lease = st.leases.get(terminal_id)
                elif not terminal_id and len(st.leases) == 1:
                    lease = next(iter(st.leases.values()))
                elif terminal_id:
                    return {
                        "ok": False,
                        "error": "lease_not_found",
                        "hint": f"no active lease on {terminal_id}",
                    }
                else:
                    holders = [
                        {"terminal_id": t, "agent_id": L.agent_id, "purpose": L.purpose}
                        for t, L in st.leases.items()
                    ]
                    return {
                        "ok": False,
                        "error": "force_requires_terminal_id",
                        "holders": holders,
                        "hint": "pass force=true with terminal_id to reclaim a foreign/ghost lease",
                    }
            if lease is None:
                holders = []
                if terminal_id and terminal_id in st.leases:
                    L = st.leases[terminal_id]
                    holders.append(
                        {
                            "terminal_id": terminal_id,
                            "agent_id": L.agent_id,
                            "purpose": L.purpose,
                            "heartbeat_age_sec": int(_now() - float(L.heartbeat_at or 0.0)),
                        }
                    )
                return {
                    "ok": False,
                    "error": "lease_not_found",
                    "holders": holders,
                    "hint": "use force=true + terminal_id to reclaim a ghost lease held by another agent_id",
                }
            released_lease = lease
            owner = lease.agent_id
            st.leases.pop(lease.terminal_id, None)
            remaining = self._agent_lease_count(st, owner)
            if self.settings.release_cooldown_sec > 0:
                st.cooldowns[lease.terminal_id] = _now() + self.settings.release_cooldown_sec
            promoted = self._promote_waiters_locked(st)
            dispatched = self._dispatch_locked(st)
            return {
                "ok": True,
                "released": lease.terminal_id,
                "forced": bool(force and lease.agent_id != agent_id),
                "previous_agent_id": lease.agent_id,
                "remaining_leases": remaining,
                "promoted": promoted,
                "dispatched": dispatched,
                "cooldown_sec": self.settings.release_cooldown_sec,
            }

        result = self.store.mutate(_rel)
        if result.get("ok"):
            self._signal_reserve_waiters()
        if released_lease is not None and result.get("ok"):
            self._signal_session_end(
                released_lease.agent_id,
                {
                    "reason": "released",
                    "agent_id": released_lease.agent_id,
                    "terminal_id": released_lease.terminal_id,
                    "lease_id": released_lease.lease_id,
                    "ended_at": _now(),
                    "purpose": released_lease.purpose,
                    "bot_id": released_lease.bot_id,
                },
                remaining_leases=int(result.get("remaining_leases") or 0),
            )
            next_w = ""
            if result.get("promoted"):
                next_w = result["promoted"][0].get("agent_id", "")
            self.notify.session_free(
                released_lease.terminal_id,
                label=self._label(released_lease.terminal_id),
                agent_id=released_lease.agent_id,
                reason="released",
                next_waiter=next_w,
            )
            for p in result.get("promoted") or []:
                lease = p.get("lease") or {}
                tid = lease.get("terminal_id") or p.get("terminal_id")
                if tid:
                    self.notify.session_busy(
                        tid,
                        label=self._label(tid),
                        agent_id=p.get("agent_id", ""),
                        purpose=lease.get("purpose", "fifo_promote"),
                        bot_id=lease.get("bot_id", ""),
                        work_kind=lease.get("work_kind", ""),
                        session=bool(lease.get("session", True)),
                        expires_in_sec=int(
                            self._ttl_for(
                                bool(lease.get("session", True)),
                                str(lease.get("work_kind") or "any"),
                            )
                        ),
                        queue_pos=lease.get("queue_seq"),
                    )
        return result

    def release_all(self, agent_id: str) -> dict[str, Any]:
        """Release every lease held by agent_id (fanout cleanup)."""
        if not agent_id.strip():
            raise ValueError("agent_id is required")
        snap = self.store.snapshot()
        tids = [tid for tid, lease in snap.leases.items() if lease.agent_id == agent_id]
        released: list[dict[str, Any]] = []
        for tid in tids:
            released.append(self.release_terminal(agent_id=agent_id, terminal_id=tid))
        ok = all(bool(r.get("ok")) for r in released) if released else True
        failed = sum(1 for r in released if not r.get("ok"))
        return {"ok": ok, "count": len(released), "failed": failed, "released": released}

    def release_fleet(self, agent_id: str = "operator") -> dict[str, Any]:
        """Force-release EVERY active lease (any agent). End-of-session / ghost cleanup.

        v1.6.8: multi-agent seal sessions needed release_all(agentC/agentB/...) loops;
        one operator call clears the board without knowing holder ids.
        """
        snap = self.store.snapshot()
        holders = [
            {"terminal_id": tid, "agent_id": L.agent_id, "purpose": L.purpose, "work_kind": L.work_kind}
            for tid, L in snap.leases.items()
        ]
        released: list[dict[str, Any]] = []
        for row in holders:
            released.append(
                self.release_terminal(
                    agent_id=str(agent_id or "operator"),
                    terminal_id=str(row["terminal_id"]),
                    force=True,
                )
            )

        reclaim = self.reclaim_stale_leases(agent_id=str(agent_id or "operator"))
        ok = all(bool(r.get("ok")) for r in released) if released else True
        failed = sum(1 for r in released if not r.get("ok"))
        return {
            "ok": ok,
            "count": len(released),
            "failed": failed,
            "released": released,
            "holders_before": holders,
            "reclaim": reclaim,
            "hint": "All leases force-released. Prefer release_fleet over per-agent release_all loops.",
        }

    def fleet_shutdown(
        self,
        agent_id: str = "operator",
        *,
        stop_processes: bool = True,
        hold: bool = False,
        keep_official: bool = False,
        keep_terminal_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Release all leases and optionally stop terminal+metaeditor packages.

        hold=False (default): stop processes without hold-down so the next start_http /
        ensure_fleet can auto-wake the fleet. hold=True: mark hold-downs (maintenance).
        keep_official=True / keep_terminal_ids: leave those packages running (v1.6.9).
        """
        released = self.release_fleet(agent_id=agent_id)
        keep: set[str] = set(str(x) for x in (keep_terminal_ids or []) if str(x).strip())
        if keep_official:
            keep.add(str(self.settings.official_terminal_id or "official"))
        stopped: list[dict[str, Any]] = []
        skipped: list[str] = []
        if stop_processes:
            for tid in list(self.terminals.keys()):
                if tid in keep:
                    skipped.append(tid)
                    continue
                stopped.append(
                    self.terminal_process(
                        tid,
                        component="both",
                        action="stop",
                        reason="fleet_shutdown",
                        by=str(agent_id or "operator"),
                    )
                )
            if not hold:

                def _clear(st: OrchestratorState) -> dict[str, Any]:
                    cleared = list(st.hold_downs.keys())
                    st.hold_downs.clear()
                    return {"cleared": cleared}

                clear_info = self.store.mutate(_clear)
            else:
                clear_info = {"held": True}
        else:
            clear_info = {"skipped": True}
        stop_ok = all(bool(s.get("ok")) for s in stopped) if stopped else True
        rel_ok = bool(released.get("ok")) if isinstance(released, dict) else True
        return {
            "ok": bool(rel_ok and stop_ok),
            "released": released,
            "stopped": stopped,
            "kept": sorted(keep),
            "skipped_keep": skipped,
            "hold_downs": clear_info,
            "hint": "Orchestrator HTTP still running - call scripts/stop_http.ps1 or shutdown_session.ps1 to stop it.",
        }

    def extend_session(
        self,
        agent_id: str,
        terminal_id: Optional[str] = None,
        extra_sec: Optional[int] = None,
    ) -> dict[str, Any]:
        """Extend sticky session TTL without a full re-reserve."""

        def _ext(st: OrchestratorState) -> dict[str, Any]:
            expired = self._expire_locked(st)
            matches = self._find_leases(st, agent_id=agent_id, terminal_id=terminal_id)
            if not matches:
                lease = None
            elif len(matches) > 1 and not terminal_id:
                return {
                    "ok": False,
                    "error": "ambiguous_lease",
                    "terminals": [m.terminal_id for m in matches],
                    "hint": "Pass terminal_id when holding multiple fanout leases.",
                    "expired": expired,
                }
            else:
                lease = matches[0]
            if not lease:
                return {"ok": False, "error": "no_lease", "expired": expired}
            add = int(extra_sec) if extra_sec and extra_sec > 0 else self._ttl_for(lease.session, lease.work_kind)
            lease.expires_at = max(lease.expires_at, _now()) + add
            lease.heartbeat_at = _now()
            remaining = max(0.0, lease.expires_at - _now())
            return {
                "ok": True,
                "lease": lease.model_dump(),
                "added_sec": add,
                "remaining_sec": int(remaining),
                "remaining_human": _fmt_remaining(remaining),
            }

        return self.store.mutate(_ext)

    def reserve_fanout(
        self,
        agent_id: str,
        count: int = 2,
        purpose: str = "",
        bot_id: str = "",
        work_kind: str = "any",
        session: bool = True,
        prefer_non_official: bool = True,
        exclude_terminal_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Reserve up to N free terminals in one shot for parallel backtests."""
        if not agent_id.strip():
            raise ValueError("agent_id is required")
        work_kind = normalize_work_kind(work_kind)
        if work_kind in _COMPILE_KINDS:
            return {
                "ok": False,
                "error": "fanout_not_allowed_for_compile",
                "hint": "compile|compile_and_test must stay on the official MetaEditor-paired terminal",
            }
        want = max(1, min(int(count), int(self.settings.fanout_max)))
        exclude = list(exclude_terminal_ids or [])
        leases_out: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        self.refresh_health(force=False)
        for _ in range(want):
            got = self.reserve_terminal(
                agent_id=agent_id,
                purpose=purpose,
                bot_id=bot_id,
                work_kind=work_kind,
                session=session,
                prefer_non_official=prefer_non_official,
                exclude_terminal_ids=exclude,
                auto_wait=False,
                allow_multi=True,
                allow_official=not prefer_non_official,
                fallback_official=True,
            )
            if not got.get("ok"):
                errors.append(got)
                break
            lease = got.get("lease") or {}
            tid = lease.get("terminal_id")
            if tid:
                exclude.append(str(tid))
            leases_out.append(got)
        return {
            "ok": bool(leases_out),
            "requested": want,
            "granted": len(leases_out),
            "leases": leases_out,
            "errors": errors,
            "routing": {
                "work_kind": work_kind,
                "fanout_max": int(self.settings.fanout_max),
                "session_ttl_sec": self._ttl_for(session, work_kind),
            },
        }

    def reserve_await(
        self,
        agent_id: str,
        purpose: str = "",
        bot_id: str = "",
        work_kind: str = "any",
        terminal_id: Optional[str] = None,
        session: bool = True,
        prefer_non_official: bool = True,
        exclude_terminal_ids: Optional[list[str]] = None,
        timeout_sec: float = 120.0,
        poll_sec: float = 0.5,
        slice_sec: Optional[float] = None,
        wait_deadline_at: float = 0.0,
    ) -> dict[str, Any]:
        """
        Block until a terminal is reserved - MCP-safe slices (v1.6.5).

        Each tool call blocks ≤~25s (Cursor-safe). If continue_await=true, re-call IMMEDIATELY
        with the same agent_id (deadline remembered server-side / echoed as wait_deadline_at).
        Long timeout_sec no longer causes MCP -32001 - that was the fleet FIFO wait failure mode.
        """
        if not agent_id.strip():
            raise ValueError("agent_id is required")
        aid = agent_id.strip()
        timeout_sec = max(1.0, float(timeout_sec))
        slice_cap = self._mcp_safe_slice_cap(
            slice_sec,
            float(getattr(self.settings, "reserve_await_slice_sec", 25.0) or 25.0),
        )
        now = _now()
        prev = self._reserve_await_state.get(aid) or {}
        if wait_deadline_at and float(wait_deadline_at) > now:
            deadline = float(wait_deadline_at)
        elif prev.get("deadline_at") and float(prev["deadline_at"]) > now:
            deadline = float(prev["deadline_at"])
        else:
            deadline = now + timeout_sec
        self._reserve_await_state[aid] = {
            "deadline_at": deadline,
            "purpose": purpose,
            "bot_id": bot_id,
            "work_kind": work_kind,
            "terminal_id": terminal_id,
            "updated_at": now,
        }


        fleet_snap = self._fleet_process_snapshot(refresh=False)
        wake_info: dict[str, Any] | None = None
        reclaim_info: dict[str, Any] | None = None
        if fleet_snap.get("all_stopped") or int(fleet_snap.get("running") or 0) == 0:
            reclaim_info = self.reclaim_stale_leases(agent_id=aid)
            wake_info = self.ensure_fleet_running(force=True)
            fleet_snap = self._fleet_process_snapshot(refresh=True)
            offline_slices = int(self._reserve_await_state.get(aid, {}).get("offline_slices") or 0) + 1
            st = self._reserve_await_state.setdefault(aid, {"deadline_at": deadline})
            st["offline_slices"] = offline_slices
            fail_after = max(1, int(getattr(self.settings, "reserve_offline_fail_slices", 2) or 2))
            if fleet_snap.get("all_stopped") and offline_slices >= fail_after:
                self._reserve_await_state.pop(aid, None)
                return {
                    "ok": False,
                    "error": "fleet_offline",
                    "continue_await": False,
                    "finished": False,
                    "await_attempts": 0,
                    "slice_sec": slice_cap,
                    "wait_deadline_at": deadline,
                    "fleet_processes": fleet_snap,
                    "ensure_fleet": wake_info,
                    "reclaim": reclaim_info,
                    "hint": (
                        "ALL terminal packages are STOPPED - refuse to burn more wait slices. "
                        "Call orchestrator_ensure_fleet(force=true) / terminal_process(start), "
                        "then reserve again. Do NOT loop continue_await while the fleet is cold."
                    ),
                }
        else:
            st = self._reserve_await_state.setdefault(aid, {"deadline_at": deadline})
            st["offline_slices"] = 0

        slice_end = now + slice_cap
        attempts = 0
        last: dict[str, Any] = {}
        while _now() < slice_end and _now() < deadline:
            attempts += 1
            # v1.6.21: if holding official and wanting satellite, allow_multi.
            allow_multi = False
            if prefer_non_official and not terminal_id:
                snap = self.store.snapshot()
                for L in snap.leases.values():
                    if L.agent_id != aid or L.expires_at <= _now():
                        continue
                    spec = self.terminals.get(L.terminal_id)
                    if spec and is_official(spec, self.settings.official_terminal_id):
                        allow_multi = True
                        break
            last = self.reserve_terminal(
                agent_id=aid,
                purpose=purpose,
                bot_id=bot_id,
                work_kind=work_kind,
                terminal_id=terminal_id,
                session=session,
                prefer_non_official=prefer_non_official,
                exclude_terminal_ids=exclude_terminal_ids,
                allow_official=not prefer_non_official,
                fallback_official=True,
                auto_wait=True,
                allow_multi=allow_multi,
            )
            if last.get("error") == "routing_mismatch_held_lease" and not allow_multi:
                last = self.reserve_terminal(
                    agent_id=aid,
                    purpose=purpose,
                    bot_id=bot_id,
                    work_kind=work_kind,
                    terminal_id=terminal_id,
                    session=session,
                    prefer_non_official=prefer_non_official,
                    exclude_terminal_ids=exclude_terminal_ids,
                    allow_official=not prefer_non_official,
                    fallback_official=True,
                    auto_wait=True,
                    allow_multi=True,
                )
            if last.get("ok") and last.get("lease"):
                self._reserve_await_state.pop(aid, None)
                last["await_attempts"] = attempts
                last["awaited"] = attempts > 1 or bool(prev)
                last["continue_await"] = False
                last["slice_sec"] = slice_cap
                last["wait_deadline_at"] = deadline
                return last
            remaining_slice = slice_end - _now()
            remaining_overall = deadline - _now()
            if remaining_slice <= 0 or remaining_overall <= 0:
                break
            event = threading.Event()
            box: dict[str, Any] = {}
            with self._session_lock:
                self._reserve_waiters.append((event, box))
            event.wait(timeout=min(max(0.1, float(poll_sec)), remaining_slice, remaining_overall))
            with self._session_lock:
                try:
                    self._reserve_waiters.remove((event, box))
                except ValueError:
                    pass

        overall_left = max(0.0, deadline - _now())
        wait_info: dict[str, Any] = {}
        try:
            ws = self.wait_status(aid)
            if isinstance(ws, dict) and ws.get("ok"):
                wait_row = ws.get("wait") if isinstance(ws.get("wait"), dict) else {}
                wait_info = {
                    "fifo_position": ws.get("queue_position"),
                    "wait_id": wait_row.get("wait_id") if isinstance(wait_row, dict) else None,
                    "waiters_ahead": ws.get("waiters_ahead"),
                }
        except Exception:
            wait_info = {}

        last = last or {"ok": False, "error": "waiting"}
        last["ok"] = False
        last["await_attempts"] = attempts
        last["awaited"] = True
        last["slice_sec"] = slice_cap
        last["wait_deadline_at"] = deadline
        last["deadline_remaining_sec"] = int(overall_left)
        last.update({k: v for k, v in wait_info.items() if v is not None})

        if overall_left <= 0.05:
            self._reserve_await_state.pop(aid, None)
            last["error"] = last.get("error") if last.get("error") not in (None, "waiting") else "timeout"
            last["continue_await"] = False
            last["timeout_sec"] = timeout_sec
            last["hint"] = (
                "overall wait timeout - re-call orchestrator_reserve_await with a fresh timeout_sec, "
                "or check orchestrator_wait_status / reclaim_stale"
            )
            return last

        last["error"] = "continue_await"
        last["continue_await"] = True
        last["slice_elapsed"] = True
        last["hint"] = (
            "STILL WAITING for a free terminal - call orchestrator_reserve_await AGAIN immediately "
            f"(continue_await; slice≤{int(slice_cap)}s; deadline_remaining≈{int(overall_left)}s; "
            "no AwaitShell / no blind sleep). Server remembers wait_deadline_at for this agent_id."
        )
        self._note(
            "reserve_await_slice",
            agent_id=aid,
            work_kind=work_kind,
            terminal_id=terminal_id or "",
            deadline_remaining_sec=int(overall_left),
            slice_sec=slice_cap,
        )
        return last

    def ready_pack(
        self,
        agent_id: str,
        work_kind: str = "backtest",
        session: bool = True,
        prefer_non_official: bool = True,
        purpose: str = "",
        bot_id: str = "",
        ensure_fleet: bool = True,
    ) -> dict[str, Any]:
        """One-shot: health + optional fleet wake + reserve + connection + process status."""
        if ensure_fleet:
            fleet = self.ensure_fleet_running(force=False)
        else:
            fleet = {"ok": True, "skipped": True, "actions": []}
        health = self.refresh_health(force=True)
        reserved = self.reserve_terminal(
            agent_id=agent_id,
            purpose=purpose or f"ready_pack:{normalize_work_kind(work_kind)}",
            bot_id=bot_id,
            work_kind=work_kind,
            session=session,
            prefer_non_official=prefer_non_official,
            allow_official=not prefer_non_official,
            fallback_official=True,
            auto_wait=True,
        )
        pack: dict[str, Any] = {
            "ok": bool(reserved.get("ok")),
            "version": __version__,
            "fleet": fleet,
            "health_summary": {
                "online": health.get("terminals_online"),
                "busy": health.get("terminals_busy"),
                "free": health.get("terminals_free_online"),
                "health_cached": health.get("health_cached"),
            },
            "reserve": reserved,
        }
        if reserved.get("ok") and reserved.get("lease"):
            tid = reserved["lease"]["terminal_id"]
            pack["connection"] = self.terminal_connection(tid)
            pack["process"] = self.terminal_process(tid, action="status")
            pack["hint"] = (
                "Use connection.mcp_terminal / mcp_metaeditor; heartbeat while holding; "
                "extend_session if near TTL; release when done."
            )
        return pack

    def enqueue_wait(
        self,
        agent_id: str,
        *,
        bot_id: str = "",
        purpose: str = "",
        work_kind: str = "any",
        role: str = "terminal",
        session: bool = True,
        allow_official: bool = False,
        fallback_official: bool = True,
        capabilities: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        if not agent_id.strip():
            raise ValueError("agent_id is required")
        notify: Optional[tuple[str, int, str]] = None

        def _enq(st: OrchestratorState) -> dict[str, Any]:
            nonlocal notify
            block = self._maintenance_block(st)
            if block:
                return block
            wait = self._enqueue_wait_locked(
                st,
                agent_id=agent_id,
                bot_id=bot_id,
                purpose=purpose,
                work_kind=normalize_work_kind(work_kind),
                role=role,
                session=session,
                allow_official=allow_official,
                fallback_official=fallback_official,
                capabilities=capabilities or [],
            )
            pos = self._wait_position(st, wait.wait_id)
            notify = (agent_id, pos, wait.work_kind)
            return {"ok": True, "wait": wait.model_dump(), "queue_position": pos}

        result = self.store.mutate(_enq)
        if notify:
            self.notify.wait_enqueued(notify[0], notify[1], notify[2])
        return result

    def wait_status(self, agent_id: str) -> dict[str, Any]:
        snap = self.store.snapshot()
        block = self._maintenance_block(snap)
        if block:
            return block
        lease = self._find_lease(snap, agent_id=agent_id)
        if lease:
            return {"ok": True, "ready": True, "lease": lease.model_dump(), "queue_position": None}
        for i, w in enumerate(sorted(snap.wait_queue, key=lambda x: (x.seq, x.created_at))):
            if w.agent_id == agent_id:
                return {
                    "ok": True,
                    "ready": False,
                    "queue_position": i + 1,
                    "wait": w.model_dump(),
                    "waiters_ahead": i,
                }
        return {"ok": False, "error": "not_waiting", "ready": False}

    def cancel_wait(self, agent_id: str, wait_id: str = "") -> dict[str, Any]:
        def _c(st: OrchestratorState) -> dict[str, Any]:
            before = len(st.wait_queue)
            st.wait_queue = [
                w
                for w in st.wait_queue
                if not (w.agent_id == agent_id and (not wait_id or w.wait_id == wait_id))
            ]
            return {"ok": True, "removed": before - len(st.wait_queue)}

        return self.store.mutate(_c)

    def list_wait_queue(self) -> list[dict[str, Any]]:
        snap = self.store.snapshot()
        rows = sorted(snap.wait_queue, key=lambda x: (x.seq, x.created_at))
        return [w.model_dump() for w in rows]

    def dialogue_post(
        self,
        agent_id: str,
        body: str,
        *,
        topic: str = "coord",
        to_agent_id: str = "",
    ) -> dict[str, Any]:
        if not agent_id.strip() or not body.strip():
            raise ValueError("agent_id and body are required")
        notify_preview = body.strip()[:200]

        def _p(st: OrchestratorState) -> dict[str, Any]:
            msg = DialogueMessage(
                msg_id=_new_id("msg"),
                agent_id=agent_id,
                to_agent_id=to_agent_id,
                topic=(topic or "coord")[:80],
                body=body.strip()[:4000],
                created_at=_now(),
            )
            st.dialogue.append(msg)
            max_n = max(20, self.settings.dialogue_max_messages)
            if len(st.dialogue) > max_n:
                st.dialogue = st.dialogue[-max_n:]
            return {"ok": True, "message": msg.model_dump()}

        result = self.store.mutate(_p)
        self.notify.dialogue_posted(agent_id, topic or "coord", notify_preview)
        return result

    def dialogue_list(
        self,
        *,
        agent_id: str = "",
        topic: str = "",
        since: float = 0.0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        snap = self.store.snapshot()
        rows = list(snap.dialogue)
        if since > 0:
            rows = [m for m in rows if m.created_at >= since]
        if topic:
            rows = [m for m in rows if m.topic == topic]
        if agent_id:
            rows = [
                m
                for m in rows
                if m.to_agent_id == "" or m.to_agent_id == agent_id or m.agent_id == agent_id
            ]
        rows.sort(key=lambda m: m.created_at)
        return [m.model_dump() for m in rows[-max(1, limit) :]]

    def dialogue_ack(self, agent_id: str, msg_id: str) -> dict[str, Any]:
        def _a(st: OrchestratorState) -> dict[str, Any]:
            for m in st.dialogue:
                if m.msg_id == msg_id:
                    if agent_id not in m.acked_by:
                        m.acked_by.append(agent_id)
                    return {"ok": True, "message": m.model_dump()}
            return {"ok": False, "error": "message_not_found"}

        return self.store.mutate(_a)

    def maintenance_enter(self, agent_id: str, reason: str = "") -> dict[str, Any]:
        def _e(st: OrchestratorState) -> dict[str, Any]:
            st.maintenance.active = True
            st.maintenance.reason = reason or "orchestrator update"
            st.maintenance.started_at = _now()
            st.maintenance.started_by = agent_id
            st.maintenance.generation += 1
            st.maintenance.ended_at = 0.0
            return {"ok": True, "maintenance": st.maintenance.model_dump()}

        result = self.store.mutate(_e)
        self.notify.maintenance_enter(reason or "orchestrator update", started_by=agent_id)
        return result

    def maintenance_exit(self, agent_id: str = "") -> dict[str, Any]:
        gen = 0

        def _x(st: OrchestratorState) -> dict[str, Any]:
            nonlocal gen
            st.maintenance.active = False
            st.maintenance.ended_at = _now()
            st.maintenance.generation += 1
            gen = st.maintenance.generation
            promoted = self._promote_waiters_locked(st)
            return {"ok": True, "maintenance": st.maintenance.model_dump(), "promoted": promoted, "exited_by": agent_id}

        result = self.store.mutate(_x)
        self.notify.maintenance_exit(gen)
        return result

    def enqueue_job(
        self,
        agent_id: str,
        *,
        bot_id: str = "",
        kind: str = "backtest",
        payload: Optional[dict[str, Any]] = None,
        priority: int = 100,
        notes: str = "",
        auto_dispatch: bool = True,
        work_kind: str = "",
        allow_official: bool = False,
        fallback_official: bool = True,
        session: bool = True,
    ) -> dict[str, Any]:
        if not agent_id.strip():
            raise ValueError("agent_id is required")
        kind_n = normalize_work_kind(kind)
        wk = normalize_work_kind(work_kind or kind_n)
        notify_busy: list[Lease] = []

        def _enq(st: OrchestratorState) -> dict[str, Any]:
            block = self._maintenance_block(st)
            if block:
                return block
            self._expire_locked(st)
            job = Job(
                job_id=_new_id("job"),
                agent_id=agent_id,
                bot_id=bot_id,
                kind=kind_n,
                priority=int(priority),
                payload=payload or {},
                status=JobStatus.queued,
                created_at=_now(),
                updated_at=_now(),
                notes=notes,
                work_kind=wk,
                allow_official=allow_official,
                fallback_official=fallback_official,
            )
            st.jobs[job.job_id] = job
            dispatched = (
                self._dispatch_locked(st, session=session, notify_busy=notify_busy) if auto_dispatch else []
            )
            return {"ok": True, "job": job.model_dump(), "dispatched": dispatched}

        result = self.store.mutate(_enq)
        for lease in notify_busy:
            self.notify.session_busy(
                lease.terminal_id,
                label=self._label(lease.terminal_id),
                agent_id=lease.agent_id,
                purpose=lease.purpose,
                bot_id=lease.bot_id,
                work_kind=lease.work_kind,
                session=lease.session,
                expires_in_sec=int(lease.expires_at - _now()),
            )
        return result

    def claim_job(self, agent_id: str, terminal_id: Optional[str] = None) -> dict[str, Any]:
        def _claim(st: OrchestratorState) -> dict[str, Any]:
            block = self._maintenance_block(st)
            if block:
                return block
            self._expire_locked(st)
            lease = self._find_lease(st, agent_id=agent_id, terminal_id=terminal_id)
            if lease is None:
                return {"ok": False, "error": "lease_required"}
            for job in st.jobs.values():
                if job.agent_id == agent_id and job.terminal_id == lease.terminal_id and job.status in (
                    JobStatus.reserved,
                    JobStatus.running,
                ):
                    job.status = JobStatus.running
                    job.updated_at = _now()
                    self._touch_lease(lease)
                    return {"ok": True, "job": job.model_dump(), "lease": lease.model_dump()}
            queued = sorted(
                [j for j in st.jobs.values() if j.status == JobStatus.queued],
                key=lambda j: (j.priority, j.created_at),
            )
            # v1.6.21: never steal another agent's queued job.
            same = [j for j in queued if j.agent_id == agent_id]
            pick = same[0] if same else None
            if pick is None:
                return {
                    "ok": False,
                    "error": "queue_empty",
                    "hint": "No queued jobs for this agent_id (claim_job does not steal foreign jobs).",
                }
            pick.status = JobStatus.running
            pick.terminal_id = lease.terminal_id
            pick.lease_id = lease.lease_id
            pick.updated_at = _now()
            lease.purpose = pick.kind
            lease.bot_id = pick.bot_id or lease.bot_id
            lease.work_kind = pick.work_kind or pick.kind or lease.work_kind
            self._touch_lease(lease)
            return {"ok": True, "job": pick.model_dump(), "lease": lease.model_dump()}

        return self.store.mutate(_claim)

    def complete_job(self, job_id: str, agent_id: str, result: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        def _done(st: OrchestratorState) -> dict[str, Any]:
            self._expire_locked(st)
            job = st.jobs.get(job_id)
            if job is None:
                return {"ok": False, "error": "job_not_found"}
            if job.agent_id != agent_id and not self._agent_holds_job_terminal(st, agent_id, job):
                return {"ok": False, "error": "agent_mismatch"}
            job.status = JobStatus.done
            job.result = result or {}
            job.updated_at = _now()
            if job.terminal_id:
                lease = st.leases.get(job.terminal_id)
                if lease and lease.agent_id == agent_id:
                    self._touch_lease(lease)
            dispatched = self._dispatch_locked(st)
            return {"ok": True, "job": job.model_dump(), "dispatched": dispatched, "session_held": True}

        return self.store.mutate(_done)

    def fail_job(self, job_id: str, agent_id: str, error: str = "", requeue: bool = False) -> dict[str, Any]:
        def _fail(st: OrchestratorState) -> dict[str, Any]:
            self._expire_locked(st)
            job = st.jobs.get(job_id)
            if job is None:
                return {"ok": False, "error": "job_not_found"}
            if job.agent_id != agent_id and not self._agent_holds_job_terminal(st, agent_id, job):
                return {"ok": False, "error": "agent_mismatch"}
            if requeue:
                job.status = JobStatus.queued
                job.terminal_id = None
                job.lease_id = None
                job.error = error or job.error
            else:
                job.status = JobStatus.failed
                job.error = error or "failed"
            job.updated_at = _now()
            if job.terminal_id:
                lease = st.leases.get(job.terminal_id)
                if lease and lease.agent_id == agent_id:
                    self._touch_lease(lease)
            dispatched = self._dispatch_locked(st)
            return {"ok": True, "job": job.model_dump(), "dispatched": dispatched, "session_held": True}

        return self.store.mutate(_fail)

    def cancel_job(self, job_id: str, agent_id: str) -> dict[str, Any]:
        def _cancel(st: OrchestratorState) -> dict[str, Any]:
            job = st.jobs.get(job_id)
            if job is None:
                return {"ok": False, "error": "job_not_found"}
            if job.agent_id != agent_id:
                return {"ok": False, "error": "agent_mismatch"}
            if job.status not in (JobStatus.queued, JobStatus.reserved):
                return {"ok": False, "error": f"cannot_cancel_{job.status.value}"}
            job.status = JobStatus.cancelled
            job.updated_at = _now()
            return {"ok": True, "job": job.model_dump()}

        return self.store.mutate(_cancel)

    def list_jobs(self, status: Optional[str] = None, agent_id: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        snap = self.store.snapshot()
        rows = list(snap.jobs.values())
        if status:
            rows = [j for j in rows if j.status.value == status]
        if agent_id:
            rows = [j for j in rows if j.agent_id == agent_id]
        rows.sort(key=lambda j: (j.priority, j.created_at))
        return [j.model_dump() for j in rows[: max(1, limit)]]

    def status(self, *, slim: bool = False) -> dict[str, Any]:
        def _st(st: OrchestratorState) -> dict[str, Any]:
            self._expire_locked(st)
            return self._status_locked(st, slim=slim)

        return self.store.mutate(_st)

    def dispatch(self) -> dict[str, Any]:
        notify_busy: list[Lease] = []

        def _d(st: OrchestratorState) -> dict[str, Any]:
            block = self._maintenance_block(st)
            if block:
                return block
            self._expire_locked(st)
            promoted = self._promote_waiters_locked(st)
            dispatched = self._dispatch_locked(st, notify_busy=notify_busy)
            return {
                "ok": True,
                "promoted": promoted,
                "dispatched": dispatched,
                "status": self._status_locked(st),
            }

        result = self.store.mutate(_d)
        for lease in notify_busy:
            self.notify.session_busy(
                lease.terminal_id,
                label=self._label(lease.terminal_id),
                agent_id=lease.agent_id,
                purpose=lease.purpose,
                bot_id=lease.bot_id,
                work_kind=lease.work_kind,
                session=lease.session,
                expires_in_sec=int(lease.expires_at - _now()),
            )
        return result

    def _enqueue_wait_locked(
        self,
        st: OrchestratorState,
        *,
        agent_id: str,
        bot_id: str,
        purpose: str,
        work_kind: str,
        role: str,
        session: bool,
        allow_official: bool,
        fallback_official: bool,
        capabilities: list[str],
    ) -> WaitRequest:
        for w in st.wait_queue:
            if w.agent_id == agent_id:
                w.bot_id = bot_id or w.bot_id
                w.purpose = purpose or w.purpose
                w.work_kind = work_kind
                w.role = role
                w.session = session
                w.allow_official = allow_official
                w.fallback_official = fallback_official
                w.capabilities = capabilities
                return w
        st.queue_seq += 1
        wait = WaitRequest(
            wait_id=_new_id("wait"),
            agent_id=agent_id,
            bot_id=bot_id,
            purpose=purpose,
            work_kind=work_kind,
            role=role,
            session=session,
            allow_official=allow_official,
            fallback_official=fallback_official,
            capabilities=capabilities,
            created_at=_now(),
            seq=st.queue_seq,
        )
        st.wait_queue.append(wait)
        return wait

    def _wait_position(self, st: OrchestratorState, wait_id: str) -> int:
        rows = sorted(st.wait_queue, key=lambda x: (x.seq, x.created_at))
        for i, w in enumerate(rows):
            if w.wait_id == wait_id:
                return i + 1
        return 0

    def _promote_waiters_locked(self, st: OrchestratorState) -> list[dict[str, Any]]:
        if st.maintenance and st.maintenance.active:
            return []
        promoted: list[dict[str, Any]] = []
        ordered = sorted(st.wait_queue, key=lambda x: (x.seq, x.created_at))
        remaining: list[WaitRequest] = []
        for wait in ordered:
            held = [
                l
                for l in st.leases.values()
                if l.agent_id == wait.agent_id and l.expires_at > _now()
            ]
            if held:
                # v1.6.21: allow promote to satellite while holding official for test kinds.
                wk = normalize_work_kind(wait.work_kind)
                held_official_only = all(
                    is_official(self.terminals[l.terminal_id], self.settings.official_terminal_id)
                    for l in held
                    if l.terminal_id in self.terminals
                )
                if not (wk in _TEST_KINDS and held_official_only and not wait.allow_official):
                    continue
            candidates = pick_candidates(
                st,
                self.terminals,
                official_terminal_id=self.settings.official_terminal_id,
                terminal_id=None,
                role=wait.role,
                require_online=True,
                capabilities=wait.capabilities,
                work_kind=wait.work_kind,
                allow_official=wait.allow_official,
                fallback_official=wait.fallback_official,
                prefer_non_official=normalize_work_kind(wait.work_kind) in _TEST_KINDS,
                respect_cooldown=True,
                now=_now(),
            )
            if not candidates:
                remaining.append(wait)
                continue
            spec = candidates[0]
            ttl = self._ttl_for(wait.session, wait.work_kind)
            lease = Lease(
                terminal_id=spec.id,
                agent_id=wait.agent_id,
                purpose=wait.purpose or "fifo_promote",
                bot_id=wait.bot_id,
                created_at=_now(),
                expires_at=_now() + ttl,
                heartbeat_at=_now(),
                lease_id=_new_id("lease"),
                session=wait.session,
                work_kind=wait.work_kind,
                queue_seq=wait.seq,
            )
            st.leases[spec.id] = lease
            st.cooldowns.pop(spec.id, None)
            wait.notified_ready = True
            promoted.append(
                {
                    "wait_id": wait.wait_id,
                    "agent_id": wait.agent_id,
                    "terminal_id": spec.id,
                    "lease": lease.model_dump(),
                }
            )
        st.wait_queue = remaining
        return promoted

    def _listener_count(self, agent_id: str) -> int:
        with self._session_lock:
            return len(self._session_waiters.get(agent_id, []))

    def _peek_session_end(self, agent_id: str) -> Optional[dict[str, Any]]:
        with self._session_lock:
            ended = self._session_end_cache.get(agent_id)
            if not ended:
                return None
            if _now() - float(ended.get("ended_at", 0)) > 120.0:
                self._session_end_cache.pop(agent_id, None)
                return None
            return dict(ended)

    def _agent_lease_count(self, st: OrchestratorState, agent_id: str) -> int:
        now = _now()
        return sum(
            1
            for L in st.leases.values()
            if L.agent_id == agent_id and float(L.expires_at or 0) > now
        )

    def _signal_session_end(
        self,
        agent_id: str,
        payload: dict[str, Any],
        *,
        remaining_leases: int = 0,
    ) -> None:
        """Wake session_await listeners.

        v1.6.21: agent-global waiters only finish when remaining_leases==0 so fanout
        releasing one of N boxes does not end the whole session early.
        """
        payload = dict(payload)
        payload["remaining_leases"] = int(remaining_leases)
        wake: list[tuple[threading.Event, dict[str, Any]]] = []
        with self._session_lock:
            self._session_end_cache[agent_id] = dict(payload)
            waiters = list(self._session_waiters.get(agent_id) or [])
            if not waiters:
                return
            st_await = self._session_await_state.get(agent_id) or {}
            want_tid = st_await.get("terminal_id")
            want_lid = st_await.get("lease_id")
            tid = payload.get("terminal_id")
            lid = payload.get("lease_id")
            keep: list[tuple[threading.Event, dict[str, Any]]] = []
            for event, box in waiters:
                scoped = bool(want_tid or want_lid)
                if scoped:
                    match = (want_tid and want_tid == tid) or (want_lid and want_lid == lid)
                    if match:
                        wake.append((event, box))
                    else:
                        keep.append((event, box))
                elif int(remaining_leases) <= 0:
                    wake.append((event, box))
                else:
                    keep.append((event, box))
            if keep:
                self._session_waiters[agent_id] = keep
            else:
                self._session_waiters.pop(agent_id, None)
        for event, box in wake:
            box.clear()
            box.update(payload)
            event.set()

    def _expire_locked(self, st: OrchestratorState) -> list[dict[str, Any]]:
        now = _now()
        expired_rows: list[dict[str, Any]] = []
        base_stale = max(30.0, float(getattr(self.settings, "lease_heartbeat_stale_sec", 600) or 600))
        expired: list[str] = []
        for tid, lease in st.leases.items():
            if lease.expires_at <= now:
                expired.append(tid)
                continue


            stale_sec = base_stale
            if lease.session:
                ttl = float(self._ttl_for(True, lease.work_kind))
                stale_sec = max(base_stale, min(ttl * 0.5, 1200.0))
            hb_age = now - float(lease.heartbeat_at or lease.created_at or 0.0)
            if hb_age > stale_sec:
                expired.append(tid)
        for tid in expired:
            lease = st.leases.pop(tid, None)
            if lease:
                reason = "expired"
                if lease.expires_at > now:
                    reason = "heartbeat_stale"
                expired_rows.append(
                    {
                        "terminal_id": tid,
                        "agent_id": lease.agent_id,
                        "lease_id": lease.lease_id,
                        "reason": reason,
                        "heartbeat_age_sec": int(now - float(lease.heartbeat_at or 0.0)),
                    }
                )
                if self.settings.release_cooldown_sec > 0:
                    st.cooldowns[tid] = now + self.settings.release_cooldown_sec
                remaining = self._agent_lease_count(st, lease.agent_id)
                self._signal_session_end(
                    lease.agent_id,
                    {
                        "reason": reason,
                        "agent_id": lease.agent_id,
                        "terminal_id": lease.terminal_id,
                        "lease_id": lease.lease_id,
                        "ended_at": now,
                        "purpose": lease.purpose,
                        "bot_id": lease.bot_id,
                    },
                    remaining_leases=remaining,
                )
        st.cooldowns = {tid: ts for tid, ts in st.cooldowns.items() if ts > now}
        for job in st.jobs.values():
            if job.status in (JobStatus.running, JobStatus.reserved):
                age = now - job.updated_at
                if age > self.settings.job_stale_sec:
                    job.status = JobStatus.queued
                    job.terminal_id = None
                    job.lease_id = None
                    job.error = f"stale_requeued_after_{int(age)}s"
                    job.updated_at = now
        if expired_rows and not (st.maintenance and st.maintenance.active):
            self._promote_waiters_locked(st)
        return expired_rows

    def _find_leases(
        self,
        st: OrchestratorState,
        *,
        agent_id: str,
        terminal_id: Optional[str] = None,
        lease_id: Optional[str] = None,
    ) -> list[Lease]:
        out: list[Lease] = []
        for lease in st.leases.values():
            if lease.agent_id != agent_id:
                continue
            if terminal_id and lease.terminal_id != terminal_id:
                continue
            if lease_id and lease.lease_id != lease_id:
                continue
            if lease.expires_at <= _now():
                continue
            out.append(lease)
        return out

    def _find_lease(
        self,
        st: OrchestratorState,
        *,
        agent_id: str,
        terminal_id: Optional[str] = None,
        lease_id: Optional[str] = None,
    ) -> Optional[Lease]:
        matches = self._find_leases(
            st, agent_id=agent_id, terminal_id=terminal_id, lease_id=lease_id
        )
        return matches[0] if matches else None

    def _agent_holds_job_terminal(self, st: OrchestratorState, agent_id: str, job: Job) -> bool:
        if not job.terminal_id:
            return False
        lease = st.leases.get(job.terminal_id)
        return bool(lease and lease.agent_id == agent_id and lease.expires_at > _now())

    def _count_free(self, st: OrchestratorState, role: str = "terminal") -> int:
        return len(
            pick_candidates(
                st,
                self.terminals,
                official_terminal_id=self.settings.official_terminal_id,
                terminal_id=None,
                role=role,
                require_online=True,
                capabilities=[],
                work_kind="any",
                allow_official=True,
                fallback_official=True,
                respect_cooldown=True,
                now=_now(),
            )
        )

    def _dispatch_locked(
        self,
        st: OrchestratorState,
        *,
        session: bool = True,
        notify_busy: Optional[list[Lease]] = None,
    ) -> list[dict[str, Any]]:
        if st.maintenance and st.maintenance.active:
            return []
        dispatched: list[dict[str, Any]] = []
        queued = sorted(
            [j for j in st.jobs.values() if j.status == JobStatus.queued],
            key=lambda j: (j.priority, j.created_at),
        )
        for job in queued:
            wk = normalize_work_kind(job.work_kind or job.kind)
            existing = self._find_lease(st, agent_id=job.agent_id)
            if existing is not None:
                if wk in _COMPILE_KINDS:
                    held = self.terminals.get(existing.terminal_id)
                    if held and not (held.official or held.id == self.settings.official_terminal_id):
                        continue
                spec_id = existing.terminal_id
                lease = existing
                lease.work_kind = wk
                lease.purpose = job.kind
                lease.bot_id = job.bot_id or lease.bot_id
                self._touch_lease(lease)
            else:
                free = pick_candidates(
                    st,
                    self.terminals,
                    official_terminal_id=self.settings.official_terminal_id,
                    terminal_id=None,
                    role="terminal",
                    require_online=True,
                    capabilities=[],
                    work_kind=wk,
                    allow_official=job.allow_official,
                    fallback_official=job.fallback_official,
                    respect_cooldown=True,
                    now=_now(),
                )
                if not free:
                    continue
                spec = free[0]
                st.queue_seq += 1
                ttl = self._ttl_for(session, wk)
                lease = Lease(
                    terminal_id=spec.id,
                    agent_id=job.agent_id,
                    purpose=job.kind,
                    bot_id=job.bot_id,
                    created_at=_now(),
                    expires_at=_now() + ttl,
                    heartbeat_at=_now(),
                    lease_id=_new_id("lease"),
                    session=bool(session),
                    work_kind=wk,
                    queue_seq=st.queue_seq,
                )
                st.leases[spec.id] = lease
                st.cooldowns.pop(spec.id, None)
                if notify_busy is not None:
                    notify_busy.append(lease)
                spec_id = spec.id

            job.status = JobStatus.reserved
            job.terminal_id = spec_id
            job.lease_id = lease.lease_id
            job.updated_at = _now()
            dispatched.append({"job_id": job.job_id, "terminal_id": spec_id, "agent_id": job.agent_id})
        return dispatched

    def _status_locked(self, st: OrchestratorState, *, slim: bool = False) -> dict[str, Any]:
        by_status: dict[str, int] = {}
        for j in st.jobs.values():
            by_status[j.status.value] = by_status.get(j.status.value, 0) + 1
        online = sum(1 for h in st.health.values() if h.online)
        busy = sum(1 for lease in st.leases.values() if lease.expires_at > _now())
        waiters = sorted(st.wait_queue, key=lambda x: (x.seq, x.created_at))
        now = _now()
        lease_rows: list[dict[str, Any]] = []
        for lease in st.leases.values():
            if lease.expires_at <= now:
                continue
            remaining = max(0.0, lease.expires_at - now)
            hb_age = int(now - float(lease.heartbeat_at or 0.0))
            if slim:
                lease_rows.append(
                    {
                        "terminal_id": lease.terminal_id,
                        "agent_id": lease.agent_id,
                        "work_kind": lease.work_kind,
                        "session": lease.session,
                        "remaining_sec": int(remaining),
                        "remaining_human": _fmt_remaining(remaining),
                        "heartbeat_age_sec": hb_age,
                    }
                )
            else:
                row = lease.model_dump()
                row["remaining_sec"] = int(remaining)
                row["remaining_human"] = _fmt_remaining(remaining)
                row["heartbeat_age_sec"] = hb_age
                row["listeners"] = self._listener_count(lease.agent_id)
                lease_rows.append(row)
        base = {
            "version": __version__,
            "audience": "multi-ai",
            "started_at": st.started_at,
            "last_reconcile_at": st.last_reconcile_at,
            "official_terminal_id": self.settings.official_terminal_id,
            "session_ttl_sec": self.settings.session_ttl_sec,
            "session_ttl_compile_sec": self.settings.session_ttl_compile_sec,
            "session_ttl_optimize_sec": self.settings.session_ttl_optimize_sec,
            "session_ttl_backtest_sec": self.settings.session_ttl_backtest_sec,
            "lease_heartbeat_stale_sec": int(
                getattr(self.settings, "lease_heartbeat_stale_sec", 600) or 600
            ),
            "tester_await_mcp_safe_max_sec": float(
                getattr(self.settings, "tester_await_mcp_safe_max_sec", 30.0) or 30.0
            ),
            "reserve_await_slice_sec": float(
                getattr(self.settings, "reserve_await_slice_sec", 25.0) or 25.0
            ),
            "suite_await_slice_sec": float(
                getattr(self.settings, "suite_await_slice_sec", 25.0) or 25.0
            ),
            "health_cache_sec": self.settings.health_cache_sec,
            "fanout_max": self.settings.fanout_max,
            "maintenance": (st.maintenance or MaintenanceInfo()).model_dump(),
            "terminals_total": len(self.terminals),
            "terminals_online": online,
            "terminals_busy": busy,
            "terminals_free_online": max(0, online - busy),
            "fifo_waiters": len(waiters),
            "leases": lease_rows,
            "jobs_by_status": by_status,
        }
        if slim:
            base["fifo_queue"] = [
                {"seq": w.seq, "agent_id": w.agent_id, "work_kind": w.work_kind}
                for w in waiters[:8]
            ]
            return base
        base.update(
            {
                "config_path": str(self.settings.config_path) if self.settings.config_path else None,
                "release_cooldown_sec": self.settings.release_cooldown_sec,
                "discord_enabled": bool(self.settings.discord_enabled and self.settings.discord_webhook_url),
                "fifo_queue": [
                    {"seq": w.seq, "agent_id": w.agent_id, "work_kind": w.work_kind, "wait_id": w.wait_id}
                    for w in waiters[:20]
                ],
                "lease_ttl_sec": self.settings.lease_ttl_sec,
                "auto_start_fleet": self.settings.auto_start_fleet,
                "auto_start_metaeditor": self.settings.auto_start_metaeditor,
                "hold_downs": [h.model_dump() for h in st.hold_downs.values()],
                "last_autostart_at": st.last_autostart_at,
                "tester_poll_sec": self.settings.tester_poll_sec,
                "tester_await_slice_sec": self.settings.tester_await_slice_sec,
                "active_tester_watches": self._active_watch_count(),
                "hint": None
                if self.terminals
                else "Empty fleet - copy config/terminals.example.yaml to config/terminals.yaml and customize.",
            }
        )
        return base


    def _note(self, kind: str, **fields: Any) -> None:
        row = {"at": _now(), "kind": kind, **fields}
        self._activity.appendleft(row)

    def _active_watch_count(self) -> int:
        with self._watch_lock:
            return sum(1 for w in self._tester_watches.values() if not w.get("done"))

    def activity_log(self, limit: int = 40, kind: str = "") -> dict[str, Any]:
        rows = list(self._activity)
        if kind:
            k = kind.strip().lower()

            rows = [
                r
                for r in rows
                if str(r.get("kind") or "").lower() == k
                or str(r.get("kind") or "").lower().startswith(k + "_")
            ]
        return {
            "ok": True,
            "count": len(rows[: max(1, int(limit))]),
            "events": rows[: max(1, int(limit))],
            "active_tester_watches": self._active_watch_count(),
        }

    def _remember_tester_start(
        self,
        *,
        terminal_id: str,
        run_id: str,
        agent_id: str,
        config_path: str = "",
    ) -> None:
        if not terminal_id or not run_id:
            return
        with self._last_tester_lock:
            self._last_tester_by_terminal[terminal_id] = {
                "terminal_id": terminal_id,
                "run_id": run_id,
                "agent_id": agent_id,
                "config_path": config_path,
                "started_at": _now(),
            }

    def tester_last(self, agent_id: str = "", terminal_id: str = "") -> dict[str, Any]:
        """
        Return the last Strategy Tester run_id remembered for a leased terminal.
        Recovers after Cursor MCP -32001 mid run_and_await / long allow_long_block.
        Lease-scoped: requires agent_id; only returns terminals that agent currently leases
        (or last row if agent_id matches remembered agent_id after lease ended).
        """
        aid = agent_id.strip()
        tid = (terminal_id or "").strip()
        if not aid:
            return {
                "ok": False,
                "error": "agent_id_required",
                "hint": "tester_last is lease-scoped - pass agent_id (optional terminal_id)",
            }
        lease, err = self._require_lease(aid, terminal_id=tid or None)
        owned_tids: list[str] = []
        if lease is not None:
            owned_tids = [lease.terminal_id]
            if not tid:
                tid = lease.terminal_id
        with self._last_tester_lock:
            if tid:
                row = self._last_tester_by_terminal.get(tid)
                if row and row.get("agent_id") not in (None, aid) and lease is None:
                    return {
                        "ok": False,
                        "error": "lease_not_found",
                        "hint": "no live lease and last run belongs to another agent",
                        "last": None,
                    }
                if lease is None and err:

                    if not row or row.get("agent_id") != aid:
                        return err
                return {
                    "ok": True,
                    "terminal_id": tid,
                    "last": row,
                    "owned_terminals": owned_tids or None,
                }

            mine = {
                k: v
                for k, v in self._last_tester_by_terminal.items()
                if v.get("agent_id") == aid
            }
            return {
                "ok": True,
                "terminal_id": None,
                "last": next(iter(mine.values()), None) if len(mine) == 1 else None,
                "mine": mine,
            }

    def _require_lease(
        self,
        agent_id: str,
        terminal_id: Optional[str] = None,
        lease_id: Optional[str] = None,
    ) -> tuple[Optional[Lease], Optional[dict[str, Any]]]:
        def _find(st: OrchestratorState) -> dict[str, Any]:
            self._expire_locked(st)
            matches = self._find_leases(
                st, agent_id=agent_id, terminal_id=terminal_id, lease_id=lease_id
            )
            if not matches:
                return {"ok": False, "error": "lease_not_found"}
            if len(matches) > 1 and not terminal_id and not lease_id:
                return {
                    "ok": False,
                    "error": "ambiguous_lease",
                    "terminals": [m.terminal_id for m in matches],
                    "hint": "Pass terminal_id (or lease_id) when holding multiple fanout leases.",
                }
            lease = matches[0]
            self._touch_lease(lease)
            return {"ok": True, "lease": lease.model_dump()}

        res = self.store.mutate(_find)
        if not res.get("ok"):
            return None, res
        lease = Lease.model_validate(res["lease"])
        return lease, None

    def _renew_lease_quiet(self, agent_id: str, terminal_id: str) -> None:
        def _hb(st: OrchestratorState) -> dict[str, Any]:
            self._expire_locked(st)
            lease = self._find_lease(st, agent_id=agent_id, terminal_id=terminal_id)
            if lease is None:
                return {"ok": False}
            self._touch_lease(lease)
            return {"ok": True}

        self.store.mutate(_hb)

    def mcp_tool(
        self,
        agent_id: str,
        tool: str,
        arguments: Optional[dict[str, Any]] = None,
        *,
        terminal_id: str = "",
        target: str = "terminal",
        timeout_sec: Optional[float] = None,
    ) -> dict[str, Any]:
        """Proxy a tools/call to the leased terminal or its paired MetaEditor."""
        if not agent_id.strip() or not tool.strip():
            return {"ok": False, "error": "agent_id_and_tool_required"}
        lease, err = self._require_lease(agent_id, terminal_id=terminal_id or None)
        if err:
            return err
        assert lease is not None
        spec = self.terminals.get(lease.terminal_id)
        if spec is None:
            return {"ok": False, "error": "unknown_terminal"}
        tgt = (target or "terminal").strip().lower()
        if tgt in ("metaeditor", "editor"):
            me = spec.metaeditor
            if me is None:
                return {"ok": False, "error": "no_paired_metaeditor"}
            url, token = me.url, me.token
            endpoint = "metaeditor"
        else:
            url, token = spec.url, spec.token
            endpoint = "terminal"
        timeout = float(timeout_sec if timeout_sec is not None else self.settings.mcp_tool_timeout_sec)
        res = call_terminal_tool(url, token, tool, arguments or {}, timeout_sec=timeout)
        self._note(
            "mcp_tool",
            agent_id=agent_id,
            terminal_id=lease.terminal_id,
            target=endpoint,
            tool=tool,
            ok=bool(res.get("ok")),
        )

        if endpoint == "terminal" and tool.strip() == "tester_run_backtest" and res.get("ok"):
            rid = str(res.get("run_id") or "").strip()
            if not rid and isinstance(res.get("data"), dict):
                rid = str(res["data"].get("run_id") or "").strip()
            # Reject sentinel run_ids (same filter as suite start) — "0"/"None" poisoned busy guard.
            if rid and rid not in {"0", "None", "null"}:
                args = arguments or {}
                self._remember_tester_start(
                    terminal_id=lease.terminal_id,
                    run_id=rid,
                    agent_id=agent_id,
                    config_path=str(args.get("config_path") or ""),
                )
                self._note(
                    "tester_started",
                    agent_id=agent_id,
                    terminal_id=lease.terminal_id,
                    run_id=rid,
                    via="mcp_tool",
                )
        res["terminal_id"] = lease.terminal_id
        res["target"] = endpoint
        return res

    def tester_status(self, agent_id: str, run_id: str = "", terminal_id: str = "") -> dict[str, Any]:

        rid = run_id.strip()
        if not rid:
            last = self.tester_last(agent_id=agent_id, terminal_id=terminal_id)
            row = last.get("last") if isinstance(last, dict) else None
            if not isinstance(row, dict) or not row.get("run_id"):
                return {
                    "ok": False,
                    "error": "run_id_required",
                    "hint": "pass run_id or start a BT first - orchestrator_tester_last lists remembered runs",
                    "last": last,
                }
            rid = str(row["run_id"])
        res = self.mcp_tool(
            agent_id,
            "tester_get_status",
            {"run_id": rid},
            terminal_id=terminal_id,
            target="terminal",
            timeout_sec=min(20.0, float(self.settings.mcp_tool_timeout_sec)),
        )
        status = res.get("tester_status") or (res.get("data") or {}).get("tester_status") if isinstance(res.get("data"), dict) else None
        if status is None and isinstance(res.get("text"), str) and "tester_status" in res["text"]:

            pass
        res["tester_status"] = status or res.get("tester_status")
        res["run_id"] = rid
        return res

    def _cache_tester_report(
        self,
        run_id: str,
        report: dict[str, Any] | None,
        *,
        terminal_id: str = "",
    ) -> bool:
        """Cache only usable reports. Returns True if stored.

        v1.6.7: never cache 'not found' / wrong-run payloads (prevents cross-day contamination).
        """
        if not run_id or not isinstance(report, dict):
            return False
        if not self._report_is_usable(report, expect_run_id=run_id):
            return False
        with self._report_lock:
            self._tester_reports[run_id] = {
                "run_id": run_id,
                "terminal_id": terminal_id,
                "cached_at": _now(),
                "report": report,
                "metrics": self._suite_metrics_from_report(report),
            }
        return True

    def _fetch_report_verified(
        self,
        agent_id: str,
        run_id: str,
        *,
        terminal_id: str,
        attempts: int = 5,
        pause_sec: float = 1.2,
    ) -> dict[str, Any] | None:
        """Live tester_get_report with retries until metrics match run_id."""
        tid = terminal_id
        last: dict[str, Any] | None = None
        for i in range(1, max(1, attempts) + 1):
            live = self.mcp_tool(
                agent_id,
                "tester_get_report",
                {"run_id": run_id},
                terminal_id=tid,
                target="terminal",
                timeout_sec=float(self.settings.mcp_tool_timeout_sec),
            )
            last = live if isinstance(live, dict) else None
            if last and self._report_is_usable(last, expect_run_id=run_id):
                self._cache_tester_report(run_id, last, terminal_id=tid)
                return last
            if i < attempts:
                time.sleep(pause_sec * i)
        return last

    def tester_report(self, agent_id: str, run_id: str, terminal_id: str = "") -> dict[str, Any]:
        """
        Return cached report for run_id, else try live tester_get_report.
        Fixes 'run_id does not match last tester job' after the next BT already started.
        """
        if not agent_id.strip() or not run_id.strip():
            return {"ok": False, "error": "agent_id_and_run_id_required"}
        lease, err = self._require_lease(agent_id, terminal_id=terminal_id or None)
        if err:
            return err
        assert lease is not None
        with self._report_lock:
            cached = self._tester_reports.get(run_id)
        if cached:
            rep = cached.get("report")
            out = {
                "ok": True,
                "source": "cache",
                "run_id": run_id,

                "terminal_id": cached.get("terminal_id") or lease.terminal_id,
                "cached_at": cached.get("cached_at"),
                "report": rep,
            }
            out.update(self._suite_metrics_from_report(rep))
            return out
        live = self._fetch_report_verified(
            agent_id, run_id, terminal_id=lease.terminal_id
        )
        if live is None:
            return {
                "ok": False,
                "error": "report_not_found",
                "run_id": run_id,
                "terminal_id": lease.terminal_id,
                "source": "live",
            }
        out = {
            "ok": bool(self._report_is_usable(live, expect_run_id=run_id)),
            "source": "live",
            "run_id": run_id,
            "terminal_id": lease.terminal_id,
            "report": live,
        }
        out.update(self._suite_metrics_from_report(live))
        return out

    def tester_await(
        self,
        agent_id: str,
        run_id: str,
        terminal_id: str = "",
        *,
        poll_sec: Optional[float] = None,
        timeout_sec: Optional[float] = None,
        slice_sec: Optional[float] = None,
        allow_long_block: bool = False,
        fetch_report: bool = False,
        heartbeat: bool = True,
    ) -> dict[str, Any]:
        """
        Poll Strategy Tester until stopped, returning the instant it finishes.

        MCP-safe by default: each tool call blocks at most tester_await_slice_sec (~25s),
        then returns continue_await=True so Cursor/clients never hit hard -32001 timeouts.
        Agents must re-call immediately (zero sleep) until finished=True.
        Set allow_long_block=True only for non-Cursor clients that can hold the HTTP stream.
        """
        if not agent_id.strip() or not run_id.strip():
            return {"ok": False, "error": "agent_id_and_run_id_required"}
        lease, err = self._require_lease(agent_id, terminal_id=terminal_id or None)
        if err:
            return err
        assert lease is not None
        tid = lease.terminal_id
        spec = self.terminals.get(tid)
        if spec is None:
            return {"ok": False, "error": "unknown_terminal"}

        poll = max(0.15, float(poll_sec if poll_sec is not None else self.settings.tester_poll_sec))
        slice_cap = max(5.0, float(slice_sec if slice_sec is not None else self.settings.tester_await_slice_sec))
        hard_cap = max(5.0, float(self.settings.tester_await_timeout_sec))
        mcp_safe_max = max(
            5.0,
            float(getattr(self.settings, "tester_await_mcp_safe_max_sec", 30.0) or 30.0),
        )
        unsafe_ok = os.getenv("ORCH_ALLOW_UNSAFE_LONG_AWAIT", "").strip() in ("1", "true", "yes")
        clamped_long = False
        if allow_long_block:
            timeout = min(hard_cap, max(5.0, float(timeout_sec if timeout_sec is not None else hard_cap)))

            if not unsafe_ok and timeout > mcp_safe_max:
                timeout = mcp_safe_max
                clamped_long = True
        else:

            requested = float(timeout_sec) if timeout_sec is not None and timeout_sec > 0 else slice_cap
            timeout = min(slice_cap, max(5.0, requested))
            if timeout > mcp_safe_max:
                timeout = mcp_safe_max
        hb_every = max(5.0, float(self.settings.tester_heartbeat_every_sec))
        deadline = _now() + timeout
        t0 = _now()
        last_hb = 0.0
        polls = 0
        seen_started = False
        last_status = ""
        last_progress = ""
        watch_id = _new_id("twatch")
        with self._watch_lock:
            self._tester_watches[watch_id] = {
                "watch_id": watch_id,
                "agent_id": agent_id,
                "terminal_id": tid,
                "run_id": run_id,
                "started_at": t0,
                "done": False,
                "slice_sec": timeout,
            }
        self._note(
            "tester_await_start",
            agent_id=agent_id,
            terminal_id=tid,
            run_id=run_id,
            watch_id=watch_id,
            slice_sec=timeout,
            allow_long_block=bool(allow_long_block),
            mcp_clamped=clamped_long,
        )

        mcp_fail_streak = 0
        try:

            alive = self._terminal_process_running(tid, refresh=True)
            if not alive.get("running"):
                self._clear_progress_stall(self._tester_progress_state, run_id)
                self._note(
                    "tester_await_process_dead",
                    agent_id=agent_id,
                    terminal_id=tid,
                    run_id=run_id,
                )
                return {
                    "ok": False,
                    "finished": False,
                    "continue_await": False,
                    "error": "terminal_process_dead",
                    "run_id": run_id,
                    "terminal_id": tid,
                    "agent_id": agent_id,
                    "process": alive,
                    "hint": (
                        "terminal64 is NOT running on this lease - do NOT keep awaiting. "
                        "Call orchestrator_terminal_process(action=restart) or ensure_fleet, "
                        "then re-run the backtest."
                    ),
                }
            while _now() < deadline:
                polls += 1
                st = call_terminal_tool(
                    spec.url,
                    spec.token,
                    "tester_get_status",
                    {"run_id": run_id},
                    timeout_sec=min(20.0, float(self.settings.mcp_tool_timeout_sec)),
                )
                if isinstance(st, dict) and (
                    st.get("is_error")
                    or str(st.get("error") or "").lower().find("connect") >= 0
                    or str(st.get("detail") or "").lower().find("connect") >= 0
                ):
                    mcp_fail_streak += 1
                    if mcp_fail_streak >= 3:
                        self._clear_progress_stall(self._tester_progress_state, run_id)
                        return {
                            "ok": False,
                            "finished": False,
                            "continue_await": False,
                            "error": "tester_mcp_unreachable",
                            "run_id": run_id,
                            "terminal_id": tid,
                            "agent_id": agent_id,
                            "mcp_fail_streak": mcp_fail_streak,
                            "last": st,
                            "hint": (
                                "tester_get_status failed repeatedly - terminal MCP likely down. "
                                "Restart the package; do not loop continue_await."
                            ),
                        }
                    time.sleep(poll)
                    continue
                mcp_fail_streak = 0
                status = str(st.get("tester_status") or "")
                if not status and isinstance(st.get("data"), dict):
                    status = str(st["data"].get("tester_status") or "")
                progress = str(st.get("progress_description") or "")
                if not progress and isinstance(st.get("data"), dict):
                    progress = str(st["data"].get("progress_description") or "")
                last_status, last_progress = status, progress


                if status == "started":
                    seen_started = True
                    stall = self._track_progress_stall(
                        self._tester_progress_state,
                        run_id,
                        f"{status}|{progress}",
                        stall_sec=float(getattr(self.settings, "tester_stall_sec", 90.0) or 90.0),
                        extra={"terminal_id": tid, "agent_id": agent_id},
                    )
                    if stall.get("stalled"):
                        self._clear_progress_stall(self._tester_progress_state, run_id)
                        self._note(
                            "tester_await_stalled",
                            agent_id=agent_id,
                            terminal_id=tid,
                            run_id=run_id,
                            frozen_sec=stall.get("frozen_sec"),
                            progress=progress,
                        )
                        return {
                            "ok": False,
                            "finished": False,
                            "continue_await": False,
                            "error": "tester_stalled",
                            "stalled": True,
                            "run_id": run_id,
                            "terminal_id": tid,
                            "agent_id": agent_id,
                            "tester_status": status,
                            "progress_description": progress,
                            "frozen_sec": stall.get("frozen_sec"),
                            "hint": (
                                "Strategy Tester progress frozen - stop awaiting. "
                                "Restart terminal / kill hung tester, then re-run. "
                                "Do NOT burn more continue_await slices."
                            ),
                        }
                elif status == "stopped":
                    self._clear_progress_stall(self._tester_progress_state, run_id)
                if status == "stopped":
                    elapsed = _now() - t0
                    report = None
                    metrics: dict[str, Any] = {}
                    if fetch_report:


                        report = None
                        cand: dict[str, Any] | None = None
                        for attempt in range(1, 6):
                            cand = call_terminal_tool(
                                spec.url,
                                spec.token,
                                "tester_get_report",
                                {"run_id": run_id},
                                timeout_sec=float(self.settings.mcp_tool_timeout_sec),
                            )
                            if isinstance(cand, dict) and self._report_is_usable(
                                cand, expect_run_id=run_id
                            ):
                                report = cand
                                self._cache_tester_report(
                                    run_id, report, terminal_id=tid
                                )
                                break
                            time.sleep(min(0.8 * attempt, 3.0))
                        if report is None and isinstance(cand, dict):

                            report = cand
                        metrics = self._suite_metrics_from_report(report)
                        if metrics.get("profit") is None:
                            for settle in range(1, 9):
                                time.sleep(min(0.4 * settle, 2.0))
                                cand2 = call_terminal_tool(
                                    spec.url,
                                    spec.token,
                                    "tester_get_report",
                                    {"run_id": run_id},
                                    timeout_sec=float(self.settings.mcp_tool_timeout_sec),
                                )
                                if isinstance(cand2, dict) and self._report_is_usable(
                                    cand2, expect_run_id=run_id
                                ):
                                    m2 = self._suite_metrics_from_report(cand2)
                                    if m2.get("profit") is not None:
                                        report = cand2
                                        metrics = m2
                                        self._cache_tester_report(
                                            run_id, report, terminal_id=tid
                                        )
                                        break
                    profit = metrics.get("profit")
                    report_usable = (not fetch_report) or (
                        report is not None
                        and self._report_is_usable(report, expect_run_id=run_id)
                    )
                    out = {
                        "ok": bool(report_usable),
                        "finished": True,
                        "continue_await": False,
                        "pushed": True,
                        "tester_status": "stopped",
                        "already_stopped": not seen_started and polls <= 2,
                        "seen_started": seen_started,
                        "run_id": run_id,
                        "terminal_id": tid,
                        "agent_id": agent_id,
                        "elapsed_sec": round(elapsed, 3),
                        "polls": polls,
                        "poll_sec": poll,
                        "slice_sec": timeout,
                        "progress_description": progress,
                        "report": report if fetch_report else None,
                        "error": None if report_usable else "report_unusable",
                        "report_cached": bool(
                            fetch_report
                            and report is not None
                            and self._report_is_usable(report, expect_run_id=run_id)
                        ),
                        "watch_id": watch_id,
                        "hint": "tester finished - continue immediately (no extra sleep)",
                    }
                    out.update(
                        {
                            k: metrics[k]
                            for k in (
                                "profit",
                                "trades",
                                "drawdown_percent_balance",
                                "generated_ticks",
                            )
                            if k in metrics
                        }
                    )
                    with self._watch_lock:
                        w = self._tester_watches.get(watch_id)
                        if w:
                            w["done"] = True
                            w["result"] = {
                                "elapsed_sec": out["elapsed_sec"],
                                "polls": polls,
                                "profit": profit,
                            }
                            w["finished_at"] = _now()
                    self._note(
                        "tester_done",
                        agent_id=agent_id,
                        terminal_id=tid,
                        run_id=run_id,
                        elapsed_sec=out["elapsed_sec"],
                        polls=polls,
                    )
                    self.notify.tester_done(
                        tid,
                        label=self._label(tid),
                        agent_id=agent_id,
                        run_id=run_id,
                        elapsed_sec=float(out["elapsed_sec"]),
                        profit=profit,
                        polls=polls,
                    )
                    if heartbeat:
                        self._renew_lease_quiet(agent_id, tid)
                    return out

                if heartbeat and (_now() - last_hb) >= hb_every:
                    self._renew_lease_quiet(agent_id, tid)
                    last_hb = _now()
                # v1.6.22: default one-probe — no sleep on MCP request thread.
                if not allow_long_block:
                    break
                time.sleep(poll)


            out_slice = {
                "ok": True,
                "finished": False,
                "continue_await": True,
                "slice_elapsed": True,
                "timed_out": False,
                "tester_status": last_status or "started",
                "run_id": run_id,
                "terminal_id": tid,
                "agent_id": agent_id,
                "elapsed_sec": round(_now() - t0, 3),
                "polls": polls,
                "poll_sec": poll,
                "slice_sec": timeout,
                "progress_description": last_progress,
                "last_status": last_status,
                "last_progress": last_progress,
                "watch_id": watch_id,
                "mcp_clamped": clamped_long,
                "hint": (
                    "STILL RUNNING - call orchestrator_tester_await AGAIN immediately "
                    "with the same run_id (zero sleep). Do NOT AwaitShell."
                    + (
                        " (allow_long_block was MCP-clamped; set ORCH_ALLOW_UNSAFE_LONG_AWAIT=1 to override)"
                        if clamped_long
                        else ""
                    )
                ),
            }
            return out_slice
        finally:
            with self._watch_lock:
                w = self._tester_watches.get(watch_id)
                if w and not w.get("done"):

                    w["done"] = True
                    w["sliced"] = True
                    w["finished_at"] = _now()

    def _probe_mql5_folder(self, agent_id: str, terminal_id: str = "") -> tuple[str, dict[str, Any]]:
        """Resolve leased MetaEditor mql5_folder (shared by compile + tester path helpers)."""
        meta: dict[str, Any] = {}
        ws = self.mcp_tool(
            agent_id,
            "get_workspace_info",
            {},
            terminal_id=terminal_id,
            target="metaeditor",
            timeout_sec=30.0,
        )
        mql5 = ""
        if isinstance(ws, dict):
            nested = ws.get("workspace") if isinstance(ws.get("workspace"), dict) else {}
            mql5 = str(
                nested.get("mql5_folder")
                or ws.get("mql5_folder")
                or (ws.get("data") or {}).get("mql5_folder")
                or ""
            )
            if not mql5 and isinstance(ws.get("data"), dict):
                w2 = ws["data"].get("workspace") if isinstance(ws["data"].get("workspace"), dict) else {}
                mql5 = str(w2.get("mql5_folder") or "")
            meta["workspace_ok"] = bool(ws.get("ok") or mql5)
        meta["mql5_folder"] = mql5 or None
        return mql5, meta

    @staticmethod
    def _tester_ini_roaming_roots() -> list[_FSPath]:
        """All MetaQuotes Terminal/*/MQL5/Profiles/Tester folders under AppData Roaming."""
        base = _FSPath(os.environ.get("APPDATA") or "") / "MetaQuotes" / "Terminal"
        if not base.is_dir():
            return []
        out: list[_FSPath] = []
        try:
            for child in base.iterdir():
                tester = child / "MQL5" / "Profiles" / "Tester"
                if tester.is_dir():
                    out.append(tester)
        except OSError:
            return []
        return out

    def _mirror_tester_ini_into(
        self, dest_tester_dir: _FSPath, filename: str, *, prefer_src: str = ""
    ) -> tuple[str, str]:
        """
        Copy filename into dest Profiles/Tester from prefer_src or any roaming Tester tree.
        Returns (dest_abs_path, via) or ("", reason).
        """
        name = _FSPath(filename).name
        if not name:
            return "", "empty_name"
        dest_tester_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_tester_dir / name
        sources: list[_FSPath] = []
        if prefer_src:
            ps = _FSPath(prefer_src)
            if ps.is_file():
                sources.append(ps)
            elif ps.is_dir():
                cand = ps / name
                if cand.is_file():
                    sources.append(cand)
        for root in self._tester_ini_roaming_roots():
            cand = root / name
            if cand.is_file():
                sources.append(cand)
        for src in sources:
            try:
                if src.resolve() == dest.resolve():
                    return str(dest.resolve()), "already_local"
                shutil.copy2(src, dest)
                return str(dest.resolve()), f"mirrored_from:{src}"
            except OSError:
                continue
        return "", "mirror_source_missing"

    def _resolve_tester_path(
        self,
        agent_id: str,
        path: str,
        terminal_id: str = "",
        *,
        role: str = "config",
    ) -> tuple[str, dict[str, Any]]:
        """
        Resolve Strategy Tester config/inputs paths **for the target terminal**.
        Bare filenames → that terminal's MQL5\\Profiles\\Tester\\<name>.
        Absolute paths that belong to another terminal are remapped/mirrored into
        the target Profiles\\Tester (v1.6.12 - fixes satellite 'access prohibited').
        If missing on target, mirror from any Terminal/*/Profiles/Tester copy.
        """
        from pathlib import Path as _P

        raw = path.strip().strip('"')
        meta: dict[str, Any] = {"requested": raw, "role": role}
        if not raw:
            meta["resolved_via"] = "empty"
            return "", meta

        mql5, ws_meta = self._probe_mql5_folder(agent_id, terminal_id)
        meta.update({k: v for k, v in ws_meta.items() if k != "mql5_folder" or v})
        meta["mql5_folder"] = mql5 or None
        dest_tester = (_P(mql5) / "Profiles" / "Tester") if mql5 else None
        name = _P(raw).name

        p = _P(raw)
        if p.is_file():
            abs_path = p.resolve()
            if dest_tester is not None:
                try:
                    abs_path.relative_to(_P(mql5).resolve())
                    meta["resolved_via"] = "absolute_in_target_mql5"
                    return str(abs_path), meta
                except ValueError:
                    mirrored, via = self._mirror_tester_ini_into(
                        dest_tester, name, prefer_src=str(abs_path)
                    )
                    if mirrored:
                        meta["resolved_via"] = via
                        meta["foreign_absolute_remapped"] = str(abs_path)
                        return mirrored, meta
                    meta["resolved_via"] = "foreign_absolute_mirror_failed"
                    meta["error"] = via
                    return "", meta
            meta["resolved_via"] = "absolute_exists"
            return str(abs_path), meta

        if mql5:
            alt = raw.replace("/", "\\")
            for prefix in (
                "MQL5\\",
                "MQL5/",
                "mql5\\",
                "mql5/",
                "Profiles\\Tester\\",
                "Profiles/Tester/",
            ):
                if alt.lower().startswith(prefix.lower()):
                    alt = alt[len(prefix) :]
                    break
            candidates = [
                _P(mql5) / "Profiles" / "Tester" / name,
                _P(mql5) / "Profiles" / "Tester" / alt,
                _P(mql5) / raw.replace("/", "\\"),
                _P(mql5) / alt,
            ]
            for cand in candidates:
                try:
                    if cand.is_file():
                        via = (
                            "mql5_profiles_tester"
                            if "Profiles" in cand.parts and "Tester" in cand.parts
                            else "mql5_join"
                        )
                        meta["resolved_via"] = via
                        return str(cand.resolve()), meta
                except OSError:
                    continue

            if dest_tester is not None and name.lower().endswith(".ini"):
                mirrored, via = self._mirror_tester_ini_into(dest_tester, name)
                if mirrored:
                    meta["resolved_via"] = via
                    return mirrored, meta
                meta["mirror_attempt"] = via

        meta["resolved_via"] = "unresolved_passthrough"
        meta["hint"] = (
            "INI not found under target terminal Profiles\\Tester and mirror failed. "
            "Copy the INI to that terminal or pass an absolute path under its MQL5 tree."
        )
        return raw, meta

    def _tester_busy_guard(self, agent_id: str, terminal_id: str = "") -> Optional[dict[str, Any]]:
        """Block overlapping BT starts (tester_still_started race) with a clear previous_run_id."""
        last = self.tester_last(agent_id=agent_id, terminal_id=terminal_id)
        row = last.get("last") if isinstance(last, dict) else None
        if not isinstance(row, dict) or not row.get("run_id"):
            return None
        rid = str(row["run_id"])
        st = self.tester_status(agent_id, rid, terminal_id=terminal_id)
        status = str(st.get("tester_status") or "")
        if status != "started":
            return None
        progress = st.get("progress_description") or st.get("last_progress") or ""
        return {
            "ok": False,
            "error": "tester_busy",
            "previous_run_id": rid,
            "tester_status": status,
            "progress_description": progress,
            "hint": (
                f"Previous BT still running (run_id={rid}). "
                "Call orchestrator_tester_await on that run_id until finished=true, then retry. "
                "Prefer orchestrator_tester_run_suite for sequential multi-INI (no race)."
            ),
        }

    def _await_until_done(
        self,
        agent_id: str,
        run_id: str,
        terminal_id: str = "",
        *,
        fetch_report: bool = True,
        max_sec: Optional[float] = None,
        on_slice: Optional[Any] = None,
        cancel_check: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Server-side loop of MCP-safe slices until finished (used by suites / internal drain)."""
        hard = float(max_sec if max_sec is not None else self.settings.tester_await_timeout_sec)
        deadline = _now() + max(30.0, hard)
        last: dict[str, Any] = {}
        while _now() < deadline:
            if callable(cancel_check):
                try:
                    if cancel_check():
                        return {
                            "ok": False,
                            "error": "cancelled",
                            "finished": True,
                            "continue_await": False,
                            "run_id": run_id,
                            "terminal_id": terminal_id,
                        }
                except Exception:
                    pass
            last = self.tester_await(
                agent_id,
                run_id,
                terminal_id=terminal_id,
                fetch_report=fetch_report,
                heartbeat=True,
            )
            if callable(on_slice):
                try:
                    on_slice(last)
                except Exception:
                    pass
            if last.get("finished"):
                return last
            if not last.get("ok"):
                return last
            if not last.get("continue_await"):
                return last
        last = dict(last or {})
        last["ok"] = False
        last["error"] = "await_deadline"
        last["finished"] = False
        return last

    @staticmethod
    def _parse_path_list(raw: Any) -> list[str]:
        """Accept JSON array string, comma/newline list, or native list/tuple (v1.6.7)."""
        if raw is None:
            return []
        if isinstance(raw, (list, tuple)):
            return [str(x).strip() for x in raw if str(x).strip()]
        text = str(raw).strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                arr = json.loads(text)
                if isinstance(arr, list):
                    return [str(x).strip() for x in arr if str(x).strip()]
            except Exception:
                pass
        parts: list[str] = []
        for chunk in text.replace("\r", "\n").replace(";", "\n").replace(",", "\n").split("\n"):
            c = chunk.strip().strip('"').strip("'")
            if c:
                parts.append(c)
        return parts

    def tester_run_and_await(
        self,
        agent_id: str,
        config_path: str,
        inputs_path: str = "",
        terminal_id: str = "",
        *,
        poll_sec: Optional[float] = None,
        timeout_sec: Optional[float] = None,
        slice_sec: Optional[float] = None,
        allow_long_block: bool = False,
        fetch_report: bool = True,
    ) -> dict[str, Any]:
        """Start a backtest then await one MCP-safe slice (re-call tester_await if continue_await)."""
        if not config_path.strip():
            return {"ok": False, "error": "config_path_required"}


        try:
            self.ensure_fleet_running(force=False)
        except Exception:
            pass

        busy = self._tester_busy_guard(agent_id, terminal_id=terminal_id)
        if busy is not None:
            return busy

        resolved_cfg, cfg_meta = self._resolve_tester_path(
            agent_id, config_path, terminal_id=terminal_id, role="config"
        )
        resolved_inp = ""
        inp_meta: dict[str, Any] = {}
        if inputs_path.strip():
            resolved_inp, inp_meta = self._resolve_tester_path(
                agent_id, inputs_path, terminal_id=terminal_id, role="inputs"
            )

        lease, _lease_err = self._require_lease(agent_id, terminal_id=terminal_id or None)
        tid_pref = (terminal_id or (lease.terminal_id if lease else "") or "").strip()

        started: dict[str, Any] = {}
        run_id = ""
        last_fail: dict[str, Any] = {}

        for attempt in range(1, 4):
            args: dict[str, Any] = {"config_path": resolved_cfg, "wait": False}
            if resolved_inp:
                args["inputs_path"] = resolved_inp
            started = self.mcp_tool(
                agent_id,
                "tester_run_backtest",
                args,
                terminal_id=tid_pref or terminal_id,
                target="terminal",
                timeout_sec=float(self.settings.mcp_tool_timeout_sec),
            )
            if not started.get("ok") and started.get("is_error"):
                text = str(started.get("text") or "")
                err = {
                    "ok": False,
                    "error": "tester_start_failed",
                    "start": started,
                    "config_path_requested": config_path,
                    "config_path_resolved": resolved_cfg,
                    "config_path_meta": cfg_meta,
                    "attempt": attempt,
                }
                if "still" in text.lower() or "busy" in text.lower() or "already" in text.lower():
                    err["error"] = "tester_still_started"
                    err["hint"] = (
                        "Terminal tester still busy - await previous run via orchestrator_tester_last "
                        "+ orchestrator_tester_await, or restart the leased terminal process."
                    )
                    return err
                if "does not exist" in text.lower() or "prohibited" in text.lower():
                    err["hint"] = (
                        "config_path missing or outside allowed folders. Pass a bare INI name under "
                        "Profiles\\Tester (auto-resolved) or a full path under the terminal MQL5 tree."
                    )
                    return err
                last_fail = err
                err_name = str(started.get("error") or "")
                if tid_pref:
                    # v1.7.3: stale-session 404 → drop bridges + soft wait (no process restart).
                    # Process restart is last resort (attempt>=3) because it re-poisons the pool.
                    if attempt < 3 and (
                        err_name.startswith("http_404")
                        or err_name.startswith("http_401")
                        or started.get("bridge_reinit")
                    ):
                        self._invalidate_terminal_mcp_bridges(tid_pref)
                        time.sleep(3.0 + attempt)
                        self._wait_terminal_mcp_ready(tid_pref, timeout_sec=30.0, poll_sec=1.25)
                    elif attempt >= 3:
                        try:
                            self.terminal_process(
                                tid_pref,
                                component="both",
                                action="restart",
                                reason=f"run_and_await_start_failed_attempt_{attempt}",
                                by=agent_id,
                            )
                        except Exception:
                            pass
                        time.sleep(6.0)
                        self._wait_terminal_mcp_ready(tid_pref, timeout_sec=40.0, poll_sec=1.5)
                    else:
                        self._invalidate_terminal_mcp_bridges(tid_pref)
                        time.sleep(4.0)
                        self._wait_terminal_mcp_ready(tid_pref, timeout_sec=30.0, poll_sec=1.25)
                continue
            run_id = str(started.get("run_id") or "")
            if not run_id and isinstance(started.get("data"), dict):
                run_id = str(started["data"].get("run_id") or "")
            if run_id and run_id.strip() not in {"0", "None", "null"}:
                break
            last_fail = {
                "ok": False,
                "error": "missing_run_id",
                "start": started,
                "config_path_resolved": resolved_cfg,
                "attempt": attempt,
            }
            if tid_pref:
                # v1.7.5: keep soft settle short so Cursor MCP tool calls do not time out
                # (F213: long 35s+ sleeps × attempts made run_and_await return opaque tool_error).
                # Prefer bridge invalidate + brief ready wait; process restart only on final attempt.
                if attempt < 3:
                    self._invalidate_terminal_mcp_bridges(tid_pref)
                    time.sleep(2.0 + attempt)
                    self._wait_terminal_mcp_ready(tid_pref, timeout_sec=12.0, poll_sec=1.0)
                else:
                    try:
                        self.terminal_process(
                            tid_pref,
                            component="both",
                            action="restart",
                            reason=f"run_and_await_missing_run_id_attempt_{attempt}",
                            by=agent_id,
                        )
                    except Exception:
                        pass
                    time.sleep(5.0)
                    self._wait_terminal_mcp_ready(tid_pref, timeout_sec=25.0, poll_sec=1.25)
        if not run_id or run_id.strip() in {"0", "None", "null"}:
            out = last_fail or {
                "ok": False,
                "error": "missing_run_id",
                "start": started,
                "config_path_resolved": resolved_cfg,
            }
            out.setdefault(
                "hint",
                "Tester returned run_id=0. Soft-settled bridges; re-call after MW sync / "
                "orchestrator_terminal_process restart if cold. Prefer suite for multi-day.",
            )
            return out
        tid_use = tid_pref or terminal_id or str(started.get("terminal_id") or "")
        if not tid_use:
            lease, _err = self._require_lease(agent_id, terminal_id=None)
            if lease is not None:
                tid_use = lease.terminal_id
        self._remember_tester_start(
            terminal_id=tid_use,
            run_id=run_id,
            agent_id=agent_id,
            config_path=resolved_cfg,
        )
        self._note(
            "tester_started",
            agent_id=agent_id,
            terminal_id=tid_use,
            run_id=run_id,
            config_path=resolved_cfg,
        )
        waited = self.tester_await(
            agent_id,
            run_id,
            terminal_id=tid_use,
            poll_sec=poll_sec,
            timeout_sec=timeout_sec,
            slice_sec=slice_sec,
            allow_long_block=allow_long_block,
            fetch_report=fetch_report,
            heartbeat=True,
        )
        waited["start"] = {
            "ok": started.get("ok"),
            "run_id": run_id,
            "status": started.get("status"),
            "text": started.get("text"),
        }
        waited["start_raw_ok"] = bool(started.get("ok"))
        waited["run_id"] = run_id
        waited["config_path_requested"] = config_path
        waited["config_path_resolved"] = resolved_cfg
        waited["config_path_meta"] = cfg_meta
        if inputs_path.strip():
            waited["inputs_path_requested"] = inputs_path
            waited["inputs_path_resolved"] = resolved_inp
            waited["inputs_path_meta"] = inp_meta
        if waited.get("continue_await"):
            waited["hint"] = (
                f"BT started run_id={run_id} - still running after first slice. "
                "Call orchestrator_tester_await(run_id) immediately in a loop until finished=true. "
                "If MCP timed out, recover via orchestrator_tester_last / orchestrator_tester_status(run_id=''). "
                "For 2+ INIs prefer orchestrator_tester_run_suite (background, no Cursor loop)."
            )
        return waited

    def tester_run_suite(
        self,
        agent_id: str,
        config_paths: Any,
        inputs_path: str = "",
        terminal_id: str = "",
        labels: Any = "",
        continue_on_day_fail: bool = False,
    ) -> dict[str, Any]:
        """
        Run multiple Strategy Tester INIs sequentially in a background thread.
        Agents poll orchestrator_tester_suite_status(suite_id) - avoids Cursor await-loop flags.
        config_paths: JSON array string, comma/newline list, or native list (v1.6.7).
        continue_on_day_fail (v1.6.13): after 3 failed attempts, record the day as ok=false
        and proceed to the next INI (Master 136 sweeps) instead of aborting the suite.
        """
        paths = self._parse_path_list(config_paths)
        if not paths:
            return {"ok": False, "error": "config_paths_required"}

        try:
            self.ensure_fleet_running(force=False)
        except Exception:
            pass
        lease, err = self._require_lease(agent_id, terminal_id=terminal_id or None)
        if err:
            return err
        assert lease is not None
        tid = lease.terminal_id
        label_list = self._parse_path_list(labels)
        with self._suite_lock:
            for sid, srow in self._suites.items():
                if (
                    srow.get("agent_id") == agent_id
                    and srow.get("terminal_id") == tid
                    and not srow.get("finished")
                    and str(srow.get("status") or "") in ("running", "cancelling")
                ):
                    return {
                        "ok": False,
                        "error": "suite_already_running",
                        "suite_id": sid,
                        "terminal_id": tid,
                        "hint": "Cancel or await the running suite before starting another on this terminal.",
                    }
        suite_id = _new_id("suite")
        t0 = _now()
        row: dict[str, Any] = {
            "suite_id": suite_id,
            "agent_id": agent_id,
            "terminal_id": tid,
            "status": "running",
            "started_at": t0,
            "finished_at": None,
            "index": 0,
            "total": len(paths),
            "current_config": None,
            "current_label": None,
            "current_run_id": None,
            "progress_description": "starting",
            "results": [],
            "error": None,
            "ok": True,
            "suite_ok": True,
            "finished": False,
            "cancel_requested": False,
            "continue_on_day_fail": bool(continue_on_day_fail),
            "failed_labels": [],
            "ok_count": 0,
            "fail_count": 0,
            "sigma_ok": 0.0,
        }
        with self._suite_lock:
            self._suites[suite_id] = row
            self._suite_by_agent[agent_id] = suite_id

        def _cancelled() -> bool:
            with self._suite_lock:
                return bool(row.get("cancel_requested"))

        def _restart_box(why: str) -> None:
            if _cancelled():
                return
            with self._suite_lock:
                row["progress_description"] = f"restarting terminal ({why})"
            try:

                self.terminal_process(
                    tid,
                    component="both",
                    action="restart",
                    reason=f"suite:{suite_id}:{why}",
                    by=agent_id,
                )
            except Exception:
                pass

            time.sleep(8.0)
            ready = self._wait_terminal_mcp_ready(tid, timeout_sec=60.0, poll_sec=1.5)
            with self._suite_lock:
                row["progress_description"] = (
                    f"restarted ({why}) mcp_ready={ready.get('ok')} detail={ready.get('detail')}"
                )
            self._renew_lease_quiet(agent_id, tid)

        def _worker() -> None:
            try:


                seen_run_ids: set[str] = set()
                seen_fps: set[tuple[Any, ...]] = set()
                for i, cfg in enumerate(paths):
                    if _cancelled():
                        with self._suite_lock:
                            row["status"] = "cancelled"
                            row["ok"] = False
                            row["error"] = "suite_cancelled"
                            row["finished"] = True
                            row["finished_at"] = _now()
                            row["progress_description"] = (
                                f"cancelled before {i + 1}/{len(paths)}"
                            )
                        return
                    label = label_list[i] if i < len(label_list) else _P_name(cfg)
                    day_ok = False
                    last_fail: dict[str, Any] = {}
                    for attempt in range(1, 4):
                        if _cancelled():
                            break


                        try:
                            with self._suite_lock:
                                row["index"] = i
                                row["current_config"] = cfg
                                row["current_label"] = label
                                row["current_run_id"] = None
                                row["progress_description"] = (
                                    f"resolving {label} ({i + 1}/{len(paths)}) attempt={attempt}"
                                )
                            self._renew_lease_quiet(agent_id, tid)

                            busy = self._tester_busy_guard(agent_id, terminal_id=tid)
                            if busy is not None:
                                prev = str(busy.get("previous_run_id") or "")
                                with self._suite_lock:
                                    row["progress_description"] = f"draining previous {prev}"
                                if prev and prev not in ("0", "None", "null"):
                                    drained = self._await_until_done(
                                        agent_id,
                                        prev,
                                        terminal_id=tid,
                                        fetch_report=True,
                                        cancel_check=_cancelled,
                                    )
                                    if not drained.get("finished"):
                                        last_fail = {
                                            "error": "tester_busy_drain_failed",
                                            "drain": drained,
                                        }
                                        _restart_box("busy_drain")
                                        continue
                                else:
                                    _restart_box("busy_no_prev")
                                    continue

                            resolved_cfg, cfg_meta = self._resolve_tester_path(
                                agent_id, cfg, terminal_id=tid, role="config"
                            )
                            if not str(resolved_cfg or "").strip() or cfg_meta.get(
                                "resolved_via"
                            ) in {
                                "foreign_absolute_mirror_failed",
                                "empty",
                            }:
                                last_fail = {
                                    "error": "config_path_unresolved",
                                    "config_path_meta": cfg_meta,
                                }

                                time.sleep(0.5)
                                continue
                            if cfg_meta.get("resolved_via") == "unresolved_passthrough":


                                last_fail = {
                                    "error": "config_path_unresolved_passthrough",
                                    "config_path_meta": cfg_meta,
                                }
                                time.sleep(0.5)
                                continue
                            expected_sym = self._ini_expected_symbol(str(resolved_cfg))
                            resolved_inp = ""
                            if str(inputs_path or "").strip():
                                resolved_inp, _inp_meta = self._resolve_tester_path(
                                    agent_id, inputs_path, terminal_id=tid, role="inputs"
                                )
                            args: dict[str, Any] = {"config_path": resolved_cfg, "wait": False}
                            if resolved_inp:
                                args["inputs_path"] = resolved_inp
                            with self._suite_lock:
                                row["progress_description"] = (
                                    f"starting {label} ({i + 1}/{len(paths)}) attempt={attempt}"
                                )
                            started = self.mcp_tool(
                                agent_id,
                                "tester_run_backtest",
                                args,
                                terminal_id=tid,
                                target="terminal",
                                timeout_sec=float(self.settings.mcp_tool_timeout_sec),
                            )
                            if not started.get("ok") and started.get("is_error"):
                                last_fail = {
                                    "error": "tester_start_failed",
                                    "start": started,
                                    "config_path_resolved": resolved_cfg,
                                }
                                _restart_box("start_failed")
                                continue
                            run_id = str(started.get("run_id") or "")
                            if not run_id and isinstance(started.get("data"), dict):
                                run_id = str(started["data"].get("run_id") or "")

                            if not run_id or run_id.strip() in {"0", "None", "null"}:
                                last_fail = {
                                    "error": "missing_run_id",
                                    "start": started,
                                    "config_path_resolved": resolved_cfg,
                                    "config_path_meta": cfg_meta,
                                    "attempt": attempt,
                                }


                                if attempt == 1:
                                    with self._suite_lock:
                                        row["progress_description"] = (
                                            f"missing_run_id soft-wait {label} attempt=1"
                                        )

                                    time.sleep(8.0)
                                    self._wait_terminal_mcp_ready(
                                        tid, timeout_sec=45.0, poll_sec=1.25
                                    )
                                else:
                                    _restart_box("missing_run_id")
                                continue
                            if run_id in seen_run_ids:
                                last_fail = {
                                    "error": "sticky_run_id",
                                    "run_id": run_id,
                                    "start": started,
                                    "config_path_resolved": resolved_cfg,
                                }
                                _restart_box("sticky_run_id")
                                time.sleep(2.0)
                                continue
                            self._remember_tester_start(
                                terminal_id=tid,
                                run_id=run_id,
                                agent_id=agent_id,
                                config_path=resolved_cfg,
                            )
                            with self._suite_lock:
                                row["current_run_id"] = run_id
                                row["progress_description"] = (
                                    f"running {label} run_id={run_id} attempt={attempt}"
                                )

                            def _on_slice(slice_res: dict[str, Any]) -> None:
                                with self._suite_lock:
                                    row["progress_description"] = str(
                                        slice_res.get("progress_description")
                                        or slice_res.get("last_progress")
                                        or row.get("progress_description")
                                    )
                                    row["last_slice_at"] = _now()

                            waited = self._await_until_done(
                                agent_id,
                                run_id,
                                terminal_id=tid,
                                fetch_report=True,
                                on_slice=_on_slice,
                                cancel_check=_cancelled,
                            )

                            rep = waited.get("report") if isinstance(waited, dict) else None

                            if (
                                isinstance(waited, dict)
                                and waited.get("finished")
                                and not self._report_is_usable(rep, expect_run_id=run_id)
                            ):
                                verified = self._fetch_report_verified(
                                    agent_id, run_id, terminal_id=tid
                                )
                                if verified is not None:
                                    rep = verified
                            metrics = self._suite_metrics_from_report(rep)
                            usable = self._report_is_usable(rep, expect_run_id=run_id)
                            try:
                                _ticks = int(metrics.get("generated_ticks") or 0)
                            except (TypeError, ValueError):
                                _ticks = 0
                            try:
                                _trades = int(metrics.get("trades") or 0)
                            except (TypeError, ValueError):
                                _trades = 0


                            _ticks_raw = metrics.get("generated_ticks")
                            empty_ok = (
                                bool(usable)
                                and _ticks_raw is not None
                                and (
                                    metrics.get("profit") == 0
                                    or metrics.get("profit") == 0.0
                                )
                                and _trades == 0
                                and _ticks < 5_000
                            )
                            contaminated = self._suite_day_looks_contaminated(
                                metrics, expected_symbol=expected_sym
                            )
                            fp = self._suite_metrics_fingerprint(metrics)
                            sticky_metrics = bool(fp and fp in seen_fps and not empty_ok)
                            if sticky_metrics and not contaminated:
                                contaminated = "sticky_report_metrics"


                            item_ok = bool(
                                waited.get("finished")
                                and waited.get("ok")
                                and (usable or empty_ok)
                                and not contaminated
                                and (empty_ok or metrics.get("profit") is not None)
                            )


                            item = {
                                "index": i,
                                "label": label,
                                "config_path_requested": cfg,
                                "config_path_resolved": resolved_cfg,
                                "run_id": run_id,
                                "ok": item_ok,
                                "finished": bool(waited.get("finished")),
                                "attempt": attempt,
                                "profit": metrics.get("profit"),
                                "drawdown_percent_balance": metrics.get(
                                    "drawdown_percent_balance"
                                ),
                                "drawdown_percent_equity": metrics.get(
                                    "drawdown_percent_equity"
                                ),
                                "trades": metrics.get("trades"),
                                "profit_factor": metrics.get("profit_factor"),
                                "recovery_factor": metrics.get("recovery_factor"),
                                "expected_payoff": metrics.get("expected_payoff"),
                                "generated_ticks": metrics.get("generated_ticks"),
                                "symbol": metrics.get("symbol"),
                                "expected_symbol": expected_sym or None,
                                "report_usable": bool(usable),
                                "report_cached": False,
                            }
                            if not item_ok:
                                last_fail = {
                                    "error": (
                                        contaminated
                                        or "await_failed_or_bad_report"
                                    ),
                                    "run_id": run_id,
                                    "waited_ok": waited.get("ok"),
                                    "usable": usable,
                                    "metrics": metrics,
                                    "expected_symbol": expected_sym or None,
                                }
                                _restart_box(
                                    contaminated or "bad_report"
                                )
                                continue

                            profit = metrics.get("profit")
                            seen_run_ids.add(run_id)
                            if fp:
                                seen_fps.add(fp)
                            with self._suite_lock:
                                row["results"].append(item)
                                row["index"] = i + 1
                                row["ok_count"] = int(row.get("ok_count") or 0) + 1
                                try:
                                    row["sigma_ok"] = float(row.get("sigma_ok") or 0.0) + float(
                                        profit or 0.0
                                    )
                                except (TypeError, ValueError):
                                    pass
                                row["progress_description"] = (
                                    f"done {label} ({i + 1}/{len(paths)}) profit={profit}"
                                )
                            self._checkpoint_suite(row)
                            try:
                                from orchestrator.metrics import observe_suite_day

                                observe_suite_day("ok")
                            except Exception:
                                pass
                            day_ok = True

                            time.sleep(1.25)
                            break
                        except Exception as attempt_exc:
                            last_fail = {
                                "error": f"attempt_exception:{type(attempt_exc).__name__}",
                                "exception": str(attempt_exc),
                            }
                            _restart_box("attempt_exception")
                            continue

                    if not day_ok:
                        if _cancelled():
                            with self._suite_lock:
                                row["status"] = "cancelled"
                                row["ok"] = False
                                row["error"] = "suite_cancelled"
                                row["last_fail"] = last_fail
                                row["finished"] = True
                                row["finished_at"] = _now()
                                row["progress_description"] = (
                                    f"cancelled during {label}"
                                )
                            return
                        fail_item = {
                            "index": i,
                            "label": label,
                            "config_path_requested": cfg,
                            "run_id": last_fail.get("run_id"),
                            "ok": False,
                            "finished": True,
                            "attempt": 3,
                            "profit": None,
                            "trades": None,
                            "generated_ticks": None,
                            "symbol": (last_fail.get("metrics") or {}).get("symbol")
                            if isinstance(last_fail.get("metrics"), dict)
                            else None,
                            "error": str(last_fail.get("error") or "suite_day_failed"),
                            "report_cached": False,
                            "report_usable": False,
                        }
                        if continue_on_day_fail:
                            with self._suite_lock:
                                row["results"].append(fail_item)
                                row["index"] = i + 1
                                row["fail_count"] = int(row.get("fail_count") or 0) + 1
                                fails = list(row.get("failed_labels") or [])
                                fails.append(label)
                                row["failed_labels"] = fails
                                row["last_fail"] = last_fail
                                row["progress_description"] = (
                                    f"skip-fail {label} ({i + 1}/{len(paths)}) "
                                    f"err={fail_item['error']}"
                                )
                            self._checkpoint_suite(row)
                            try:
                                from orchestrator.metrics import observe_suite_day

                                observe_suite_day("fail")
                            except Exception:
                                pass

                            time.sleep(1.0)
                            continue
                        with self._suite_lock:
                            row["status"] = "failed"
                            row["ok"] = False
                            row["error"] = str(
                                last_fail.get("error") or "suite_day_failed"
                            )
                            row["last_fail"] = last_fail
                            row["results"].append(fail_item)
                            row["fail_count"] = int(row.get("fail_count") or 0) + 1
                            fails = list(row.get("failed_labels") or [])
                            fails.append(label)
                            row["failed_labels"] = fails
                            row["finished"] = True
                            row["finished_at"] = _now()
                        self._checkpoint_suite(row)
                        try:
                            from orchestrator.metrics import observe_suite_day

                            observe_suite_day("fail")
                        except Exception:
                            pass
                        return
                with self._suite_lock:
                    fails_n = int(row.get("fail_count") or 0)
                    row["status"] = "done" if fails_n == 0 else "done_with_failures"
                    row["ok"] = fails_n == 0
                    row["finished"] = True
                    row["finished_at"] = _now()
                    row["progress_description"] = (
                        f"suite complete ({len(paths)}/{len(paths)}) "
                        f"ok={row.get('ok_count', 0)} fail={fails_n} "
                        f"sigma_ok={row.get('sigma_ok', 0)}"
                    )
                    row["current_run_id"] = None
                    if fails_n and not row.get("error"):
                        row["error"] = "suite_partial_failures"
                self._checkpoint_suite(row)
            except Exception as exc:
                with self._suite_lock:
                    row["status"] = "failed"
                    row["ok"] = False
                    row["error"] = f"suite_exception:{type(exc).__name__}"
                    row["exception"] = str(exc)
                    row["finished"] = True
                    row["finished_at"] = _now()

        def _P_name(cfg: str) -> str:
            from pathlib import Path as _P

            return _P(cfg).stem or cfg

        threading.Thread(target=_worker, name=f"orch-suite-{suite_id}", daemon=True).start()
        self._note(
            "tester_suite_started",
            agent_id=agent_id,
            terminal_id=tid,
            suite_id=suite_id,
            total=len(paths),
        )
        return {
            "ok": True,
            "suite_id": suite_id,
            "agent_id": agent_id,
            "terminal_id": tid,
            "total": len(paths),
            "configs": paths,
            "continue_on_day_fail": bool(continue_on_day_fail),
            "finished": False,
            "hint": (
                "Suite running in background. LOOP orchestrator_tester_suite_await"
                f"(suite_id={suite_id}) until finished=true (MCP-safe slices; "
                "prefer over tight suite_status; do not loop tester_await). "
                "Cancel with orchestrator_tester_suite_cancel(suite_id). "
                "v1.6.13: continue_on_day_fail keeps Master sweeps alive after a bad day."
            ),
        }

    def tester_suite_cancel(
        self,
        agent_id: str = "",
        suite_id: str = "",
        stop_tester: bool = True,
    ) -> dict[str, Any]:
        """
        Request cooperative cancel of a background suite (v1.6.12).
        Stops between days; optionally stops the active tester run_id immediately.
        """
        sid = suite_id.strip()
        if not sid and agent_id.strip():
            with self._suite_lock:
                sid = self._suite_by_agent.get(agent_id.strip(), "") or ""
        if not sid:
            return {
                "ok": False,
                "error": "suite_id_required",
                "hint": "pass suite_id from tester_run_suite",
            }
        with self._suite_lock:
            row = self._suites.get(sid)
            if row is None:
                return {"ok": False, "error": "suite_not_found", "suite_id": sid}
            if agent_id.strip() and row.get("agent_id") and row["agent_id"] != agent_id.strip():
                return {"ok": False, "error": "suite_agent_mismatch", "suite_id": sid}
            if row.get("finished"):
                return {
                    "ok": True,
                    "suite_id": sid,
                    "already_finished": True,
                    "status": row.get("status"),
                }
            row["cancel_requested"] = True
            row["progress_description"] = "cancel requested"
            tid = str(row.get("terminal_id") or "")
            rid = str(row.get("current_run_id") or "")
            owner = str(row.get("agent_id") or agent_id)
        stopped = None
        if stop_tester and tid and rid and rid not in {"", "0", "None", "null"}:
            try:
                stopped = self.mcp_tool(
                    owner or agent_id,
                    "tester_stop",
                    {"run_id": rid},
                    terminal_id=tid,
                    target="terminal",
                    timeout_sec=30.0,
                )
            except Exception as exc:
                stopped = {"ok": False, "error": str(exc)}
        self._note(
            "tester_suite_cancel",
            agent_id=owner or agent_id,
            terminal_id=tid,
            suite_id=sid,
            run_id=rid or None,
        )
        return {
            "ok": True,
            "suite_id": sid,
            "cancel_requested": True,
            "current_run_id": rid or None,
            "tester_stop": stopped,
            "hint": "Suite will finish with status=cancelled; poll suite_await/status.",
        }

    def tester_suite_status(
        self,
        agent_id: str = "",
        suite_id: str = "",
        include_reports: bool = False,
    ) -> dict[str, Any]:
        """Poll a background tester suite. Empty suite_id → latest suite for agent_id.

        v1.6.6: include_reports=False (default) omits nested results[].report blobs;
        use orchestrator_tester_report(run_id) for full reports.
        """
        sid = suite_id.strip()
        if not sid and agent_id.strip():
            with self._suite_lock:
                sid = self._suite_by_agent.get(agent_id.strip(), "") or ""
        if not sid:
            return {
                "ok": False,
                "error": "suite_id_required",
                "hint": "pass suite_id from tester_run_suite, or agent_id to use the latest suite",
            }
        with self._suite_lock:
            row = self._suites.get(sid)
            if row is None:
                return {"ok": False, "error": "suite_not_found", "suite_id": sid}
            out = dict(row)
            raw_results = list(row.get("results") or [])
        if agent_id.strip() and out.get("agent_id") and out["agent_id"] != agent_id.strip():
            return {"ok": False, "error": "suite_agent_mismatch", "suite_id": sid}

        if agent_id.strip() and out.get("terminal_id") and not out.get("finished"):
            self._renew_lease_quiet(agent_id.strip(), str(out["terminal_id"]))
        if include_reports:
            out["results"] = raw_results
        else:
            slim: list[dict[str, Any]] = []
            for item in raw_results:
                if not isinstance(item, dict):
                    slim.append(item)
                    continue
                row_i = {k: v for k, v in item.items() if k != "report"}

                if "report_cached" not in row_i:
                    row_i["report_cached"] = False
                slim.append(row_i)
            out["results"] = slim
        out["include_reports"] = bool(include_reports)
        elapsed = None
        if out.get("started_at"):
            end = out.get("finished_at") or _now()
            elapsed = round(float(end) - float(out["started_at"]), 3)
        # v1.6.21: ok = tool envelope; suite_ok = domain outcome.
        tool_miss = out.get("error") in (
            "suite_not_found",
            "suite_id_required",
            "suite_agent_mismatch",
        )
        domain_ok = bool(out.get("suite_ok", out.get("ok", True)))
        if out.get("error") and not tool_miss:
            domain_ok = False
        if int(out.get("fail_count") or 0) > 0 and out.get("finished"):
            domain_ok = False
        out["suite_ok"] = domain_ok and not tool_miss
        out["ok"] = not tool_miss
        out["elapsed_sec"] = elapsed
        out["continue_poll"] = not bool(out.get("finished"))
        out["continue_await"] = not bool(out.get("finished"))
        out["suggested_poll_sec"] = 8.0 if not out.get("finished") else 0.0
        if out.get("finished"):
            out["hint"] = (
                "suite finished - read results[].profit / drawdown_* / trades / pf / rf; "
                "full report via orchestrator_tester_report(run_id)"
            )
        else:
            out["hint"] = (
                f"suite running {out.get('index', 0)}/{out.get('total', '?')} - "
                "prefer orchestrator_tester_suite_await (MCP-safe slice) over tight status loops"
            )
        return out

    def tester_suite_await(
        self,
        agent_id: str = "",
        suite_id: str = "",
        slice_sec: Optional[float] = None,
        include_reports: bool = False,
    ) -> dict[str, Any]:
        """
        Wait one MCP-safe slice for a background suite to finish (v1.6.5+).

        Preferred over rapid suite_status polling (Cursor await-loop flags during PPI+CPI seals).
        If continue_await=true, re-call IMMEDIATELY - no AwaitShell.
        v1.6.6: include_reports=False by default (flat metrics only).
        """
        slice_cap = self._mcp_safe_slice_cap(
            slice_sec,
            float(getattr(self.settings, "suite_await_slice_sec", 25.0) or 25.0),
        )
        poll = max(0.2, float(self.settings.tester_poll_sec))
        deadline = _now() + slice_cap
        last = self.tester_suite_status(
            agent_id=agent_id, suite_id=suite_id, include_reports=include_reports
        )
        if not last.get("ok") and last.get("error"):
            last["continue_await"] = False
            last["slice_sec"] = slice_cap
            return last
        while _now() < deadline:
            if last.get("finished"):
                last["continue_await"] = False
                last["continue_poll"] = False
                last["slice_sec"] = slice_cap
                last["hint"] = (
                    "suite finished - read results[].profit / drawdown_* / trades / pf / rf; "
                    "full report via orchestrator_tester_report(run_id)"
                )
                return last
            time.sleep(min(poll, max(0.05, deadline - _now())))
            last = self.tester_suite_status(
                agent_id=agent_id, suite_id=suite_id, include_reports=include_reports
            )
            if not last.get("ok") and last.get("error") in ("suite_not_found", "suite_id_required", "suite_agent_mismatch"):
                last["continue_await"] = False
                last["slice_sec"] = slice_cap
                return last
        last["continue_await"] = not bool(last.get("finished"))
        last["continue_poll"] = last["continue_await"]
        last["slice_elapsed"] = not bool(last.get("finished"))
        last["slice_sec"] = slice_cap
        sid = str(suite_id or last.get("suite_id") or "").strip()
        if last.get("finished"):
            if sid:
                self._clear_progress_stall(self._suite_progress_state, sid)
            last["hint"] = (
                "suite finished - read results[].profit / drawdown_* / trades / pf / rf; "
                "full report via orchestrator_tester_report(run_id)"
            )
        else:

            tid = str(last.get("terminal_id") or "")
            if tid:
                alive = self._terminal_process_running(tid, refresh=False)
                if not alive.get("running"):
                    if sid:
                        self._clear_progress_stall(self._suite_progress_state, sid)
                        with self._suite_lock:
                            srow = self._suites.get(sid)
                            if srow and not srow.get("finished"):
                                srow["cancel_requested"] = True
                                srow["error"] = "terminal_process_dead"
                                srow["suite_ok"] = False
                                srow["ok"] = False
                                srow["status"] = "cancelling"
                    last["ok"] = False
                    last["suite_ok"] = False
                    last["continue_await"] = False
                    last["continue_poll"] = False
                    last["error"] = "terminal_process_dead"
                    last["process"] = alive
                    last["hint"] = (
                        "suite terminal64 is STOPPED - abort await; restart package / ensure_fleet, "
                        "then re-run suite. Do not loop continue_await on a cold box."
                    )
                    return last
            sig = (
                f"{last.get('status')}|{last.get('index')}|{last.get('current_label')}|"
                f"{last.get('current_run_id')}|{last.get('progress_description')}|{last.get('error')}"
            )
            if sid:
                stall = self._track_progress_stall(
                    self._suite_progress_state,
                    sid,
                    sig,
                    stall_sec=float(getattr(self.settings, "suite_stall_sec", 120.0) or 120.0),
                    extra={"terminal_id": tid, "agent_id": agent_id},
                )
                if stall.get("stalled"):
                    self._clear_progress_stall(self._suite_progress_state, sid)
                    with self._suite_lock:
                        srow = self._suites.get(sid)
                        if srow and not srow.get("finished"):
                            srow["cancel_requested"] = True
                            srow["error"] = "suite_stalled"
                            srow["suite_ok"] = False
                            srow["ok"] = False
                            srow["status"] = "cancelling"
                    try:
                        rid = str(last.get("current_run_id") or "")
                        if rid and rid not in {"0", "None", "null"}:
                            self.mcp_tool(
                                agent_id,
                                "tester_stop",
                                {"run_id": rid},
                                terminal_id=tid,
                                target="terminal",
                                timeout_sec=30.0,
                            )
                    except Exception:
                        pass
                    last["ok"] = False
                    last["suite_ok"] = False
                    last["continue_await"] = False
                    last["continue_poll"] = False
                    last["error"] = "suite_stalled"
                    last["stalled"] = True
                    last["frozen_sec"] = stall.get("frozen_sec")
                    last["hint"] = (
                        "suite progress frozen - stop awaiting. Inspect terminal / restart, "
                        "then re-run. Do NOT burn more continue_await slices."
                    )
                    return last
            last["hint"] = (
                f"suite still running {last.get('index', 0)}/{last.get('total', '?')} - "
                "call orchestrator_tester_suite_await AGAIN immediately "
                f"(continue_await; slice≤{int(slice_cap)}s; no AwaitShell)"
            )
        return last

    def _resolve_compile_path(self, agent_id: str, path: str, terminal_id: str = "") -> tuple[str, dict[str, Any]]:
        """Resolve relative Experts\\... paths via MetaEditor get_workspace_info."""
        from pathlib import Path as _P

        raw = path.strip().strip('"')
        meta: dict[str, Any] = {"requested": raw}
        p = _P(raw)
        if p.is_file():
            meta["resolved_via"] = "absolute_exists"
            return str(p.resolve()), meta

        mql5, ws_meta = self._probe_mql5_folder(agent_id, terminal_id)
        meta.update(ws_meta)
        if mql5:
            cand = _P(mql5) / raw.replace("/", "\\")
            if cand.is_file():
                meta["resolved_via"] = "mql5_join"
                return str(cand.resolve()), meta
            alt = raw
            for prefix in ("MQL5\\", "MQL5/", "mql5\\", "mql5/"):
                if alt.lower().startswith(prefix.lower()):
                    alt = alt[len(prefix) :]
                    break
            cand2 = _P(mql5) / alt.replace("/", "\\")
            if cand2.is_file():
                meta["resolved_via"] = "mql5_join_stripped"
                return str(cand2.resolve()), meta
        meta["resolved_via"] = "unresolved_passthrough"
        return raw, meta

    def compile_file(
        self,
        agent_id: str,
        path: str,
        terminal_id: str = "",
        *,
        timeout_sec: Optional[float] = None,
    ) -> dict[str, Any]:
        """Compile via the leased terminal's paired MetaEditor (official for compile_and_test)."""
        if not path.strip():
            return {"ok": False, "error": "path_required"}
        resolved, path_meta = self._resolve_compile_path(agent_id, path, terminal_id=terminal_id)
        res = self.mcp_tool(
            agent_id,
            "compile_file",
            {"path": resolved},
            terminal_id=terminal_id,
            target="metaeditor",
            timeout_sec=timeout_sec if timeout_sec is not None else max(120.0, float(self.settings.mcp_tool_timeout_sec)),
        )
        if isinstance(res, dict):
            res["path_requested"] = path
            res["path_resolved"] = resolved
            res["path_meta"] = path_meta

            blob = json.dumps(res, default=str)
            m = re.search(
                r"Compilation succeeded:\s*(\d+)\s*errors?,\s*(\d+)\s*warnings?",
                blob,
                re.I,
            )
            if not m:
                m = re.search(r"(\d+)\s*errors?,\s*(\d+)\s*warnings?\s*found", blob, re.I)
            if m:
                res["errors"] = int(m.group(1))
                res["warnings"] = int(m.group(2))
                res["compile_ok"] = res["errors"] == 0
            elif "errors" not in res:

                if res.get("ok") and not res.get("is_error"):
                    res.setdefault("errors", 0)
                    res.setdefault("warnings", 0)
                    res.setdefault("compile_ok", True)
        self._note(
            "compile_file",
            agent_id=agent_id,
            path=resolved,
            requested=path,
            ok=bool(res.get("ok")),
            errors=res.get("errors") if isinstance(res, dict) else None,
        )
        return res

    def ping(self) -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "pong": True,
            "ts": _now(),
            "tester_poll_sec": self.settings.tester_poll_sec,
            "tester_await_slice_sec": self.settings.tester_await_slice_sec,
            "tester_await_mcp_safe_max_sec": float(
                getattr(self.settings, "tester_await_mcp_safe_max_sec", 30.0) or 30.0
            ),
            "reserve_await_slice_sec": float(
                getattr(self.settings, "reserve_await_slice_sec", 25.0) or 25.0
            ),
            "suite_await_slice_sec": float(
                getattr(self.settings, "suite_await_slice_sec", 25.0) or 25.0
            ),
            "active_tester_watches": self._active_watch_count(),
            "cached_reports": len(self._tester_reports),
            "active_reserve_awaits": len(self._reserve_await_state),
            "tester_stall_sec": float(getattr(self.settings, "tester_stall_sec", 90.0) or 90.0),
            "suite_stall_sec": float(getattr(self.settings, "suite_stall_sec", 120.0) or 120.0),
            "terminals": len(self.terminals),
            "http_hint": "http://127.0.0.1:22500/mcp (NOT :22400)",
        }
