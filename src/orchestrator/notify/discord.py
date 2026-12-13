from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from orchestrator import __version__ as ORCH_VERSION

log = logging.getLogger("orchestrator.discord")

COLOR_GREEN = 0x57F287
COLOR_YELLOW = 0xFEE75C
COLOR_RED = 0xED4245
COLOR_BLUE = 0x5865F2
COLOR_GRAY = 0x95A5A6
COLOR_ORANGE = 0xE67E22
COLOR_PURPLE = 0x9B59B6


class DiscordNotifier:
    def __init__(
        self,
        webhook_url: str = "",
        *,
        enabled: bool = True,
        username: str = "OrchMT5",
        debounce_sec: float = 8.0,
    ) -> None:
        self.webhook_url = (webhook_url or "").strip()
        self.enabled = bool(enabled and self.webhook_url)
        self.username = username or "OrchMT5"
        self.debounce_sec = max(0.0, float(debounce_sec))
        self._last_keys: dict[str, float] = {}
        self._lock = threading.Lock()

    def orchestrator_started(self, terminals_total: int, online: int) -> None:
        self._send(
            title="🟢 Orchestrator Online",
            description=(
                "The multi-AI MetaTrader orchestrator is ready.\n"
                "Agents may health-check, join the FIFO wait line, and reserve session leases."
            ),
            color=COLOR_GREEN,
            fields=[
                {"name": "Fleet", "value": f"{online}/{terminals_total} terminals online", "inline": True},
                {"name": "Mode", "value": "Session leases · FIFO queue", "inline": True},
            ],
            event_key="boot",
        )

    def maintenance_enter(self, reason: str, started_by: str = "") -> None:
        self._send(
            title="🛠️ Maintenance Mode ON",
            description=(
                "Orchestrator updates are in progress.\n"
                "**Action for agents:** do not reserve terminals - poll `orchestrator_status` until "
                "`maintenance.active` is false (generation will bump when ready)."
            ),
            color=COLOR_ORANGE,
            fields=[
                {"name": "Reason", "value": (reason or "unspecified update")[:300], "inline": False},
                {"name": "Started by", "value": f"`{started_by}`" if started_by else " - ", "inline": True},
            ],
            event_key="maint_on",
        )

    def maintenance_exit(self, generation: int) -> None:
        self._send(
            title="✅ Maintenance Mode OFF",
            description=(
                "Orchestrator is ready again.\n"
                f"Agents waiting in FIFO (or polling) can resume - generation `{generation}`."
            ),
            color=COLOR_GREEN,
            fields=[
                {"name": "Next step", "value": "Call `orchestrator_reserve_terminal` or wait-line claim", "inline": False},
            ],
            event_key="maint_off",
        )

    def terminal_online(self, terminal_id: str, label: str = "", latency_ms: Optional[float] = None) -> None:
        lat = f"{latency_ms:.0f} ms" if latency_ms is not None else "n/a"
        self._send(
            title="✅ Terminal Online",
            description=(
                f"**{label or terminal_id}** responded to the health probe again.\n"
                "It is eligible for new session leases (subject to FIFO waiters)."
            ),
            color=COLOR_GREEN,
            fields=[
                {"name": "Terminal", "value": f"`{terminal_id}`", "inline": True},
                {"name": "Latency", "value": lat, "inline": True},
                {"name": "State", "value": "🟢 Free / Ready", "inline": True},
            ],
            event_key=f"online:{terminal_id}",
        )

    def terminal_offline(self, terminal_id: str, label: str = "", detail: str = "") -> None:
        self._send(
            title="🔴 Terminal Offline",
            description=(
                f"**{label or terminal_id}** stopped answering MCP health checks.\n"
                "New work will route to other online boxes; existing leases may expire."
            ),
            color=COLOR_RED,
            fields=[
                {"name": "Terminal", "value": f"`{terminal_id}`", "inline": True},
                {"name": "Probe detail", "value": (detail or "unreachable")[:200], "inline": True},
            ],
            event_key=f"offline:{terminal_id}",
        )

    def session_busy(
        self,
        terminal_id: str,
        *,
        label: str = "",
        agent_id: str = "",
        purpose: str = "",
        bot_id: str = "",
        work_kind: str = "",
        session: bool = True,
        expires_in_sec: Optional[int] = None,
        queue_pos: Optional[int] = None,
    ) -> None:
        fields = [
            {"name": "Terminal", "value": f"`{terminal_id}`", "inline": True},
            {"name": "Agent", "value": f"`{agent_id}`" if agent_id else " - ", "inline": True},
            {"name": "Hold", "value": "🔒 Full session" if session else "⏱️ Short lease", "inline": True},
        ]
        if work_kind:
            fields.append({"name": "Work kind", "value": work_kind, "inline": True})
        if purpose:
            fields.append({"name": "Purpose", "value": purpose[:140], "inline": True})
        if bot_id:
            fields.append({"name": "Bot", "value": f"`{bot_id}`", "inline": True})
        if expires_in_sec is not None:
            fields.append({"name": "TTL", "value": f"{expires_in_sec}s (renew via heartbeat)", "inline": True})
        if queue_pos is not None:
            fields.append({"name": "FIFO seq", "value": str(queue_pos), "inline": True})
        self._send(
            title="🟡 Terminal Busy",
            description=(
                f"**{label or terminal_id}** is reserved exclusively.\n"
                "Other agents should enqueue on the FIFO wait line instead of polling aggressively."
            ),
            color=COLOR_YELLOW,
            fields=fields,
            event_key=f"busy:{terminal_id}",
        )

    def session_free(
        self,
        terminal_id: str,
        *,
        label: str = "",
        agent_id: str = "",
        reason: str = "released",
        next_waiter: str = "",
    ) -> None:
        emoji = "🟢" if reason == "released" else "⚪"
        title = "🟢 Terminal Free" if reason == "released" else "⚪ Lease Expired"
        color = COLOR_GREEN if reason == "released" else COLOR_GRAY
        fields = [
            {"name": "Terminal", "value": f"`{terminal_id}`", "inline": True},
            {"name": "Last agent", "value": f"`{agent_id}`" if agent_id else " - ", "inline": True},
            {"name": "Reason", "value": f"{emoji} {reason}", "inline": True},
        ]
        if next_waiter:
            fields.append({"name": "FIFO next", "value": f"`{next_waiter}` promoted", "inline": False})
        self._send(
            title=title,
            description=(
                f"**{label or terminal_id}** is available again.\n"
                "If a FIFO waiter matches this box, they are promoted automatically."
            ),
            color=color,
            fields=fields,
            event_key=f"free:{terminal_id}:{reason}",
        )

    def wait_enqueued(self, agent_id: str, position: int, work_kind: str = "") -> None:
        self._send(
            title="⏳ Agent Joined FIFO Line",
            description=(
                f"`{agent_id}` is waiting for a free terminal.\n"
                "First-come, first-served: earlier `seq` wins when capacity frees."
            ),
            color=COLOR_BLUE,
            fields=[
                {"name": "Queue position", "value": f"#{position}", "inline": True},
                {"name": "Work kind", "value": work_kind or "any", "inline": True},
            ],
            event_key=f"wait:{agent_id}",
        )

    def tester_done(
        self,
        terminal_id: str,
        *,
        label: str = "",
        agent_id: str = "",
        run_id: str = "",
        elapsed_sec: float = 0.0,
        profit: Any = None,
        polls: int = 0,
    ) -> None:
        fields = [
            {"name": "Terminal", "value": f"`{terminal_id}`", "inline": True},
            {"name": "Agent", "value": f"`{agent_id}`" if agent_id else " - ", "inline": True},
            {"name": "Elapsed", "value": f"{elapsed_sec:.1f}s · {polls} polls", "inline": True},
        ]
        if run_id:
            fields.append({"name": "Run", "value": f"`{run_id[-16:]}`", "inline": True})
        if profit is not None:
            fields.append({"name": "Profit", "value": str(profit), "inline": True})
        self._send(
            title="⚡ Strategy Tester DONE",
            description=(
                f"**{label or terminal_id}** finished a backtest.\n"
                "Agents waiting on `orchestrator_tester_await` are woken **immediately** - no 2–3 min dead sleep."
            ),
            color=COLOR_GREEN,
            fields=fields,
            event_key=f"tester_done:{terminal_id}:{run_id[-12:] if run_id else 'x'}",
        )

    def dialogue_posted(self, agent_id: str, topic: str, preview: str) -> None:
        self._send(
            title="💬 Agent Dialogue",
            description="An agent posted on the shared coordination board.",
            color=COLOR_PURPLE,
            fields=[
                {"name": "From", "value": f"`{agent_id}`", "inline": True},
                {"name": "Topic", "value": topic[:80] or "coord", "inline": True},
                {"name": "Message", "value": preview[:280] or " - ", "inline": False},
            ],
            event_key=f"dlg:{agent_id}:{int(time.time()) // 30}",
        )

    def _send(
        self,
        *,
        title: str,
        description: str,
        color: int,
        fields: Optional[list[dict[str, Any]]] = None,
        event_key: str = "",
    ) -> None:
        if not self.enabled:
            return
        if event_key and not self._allow(event_key):
            return
        payload = {
            "username": self.username,
            "embeds": [
                {
                    "title": title,
                    "description": description,
                    "color": color,
                    "fields": fields or [],
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "footer": {"text": "OrchMT5"},
                }
            ],
        }
        threading.Thread(target=self._post, args=(payload,), daemon=True, name="orch-discord").start()

    def _allow(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            last = self._last_keys.get(key, 0.0)
            if self.debounce_sec and (now - last) < self.debounce_sec:
                return False
            self._last_keys[key] = now
            if len(self._last_keys) > 200:
                cutoff = now - max(60.0, self.debounce_sec * 4)
                self._last_keys = {k: v for k, v in self._last_keys.items() if v >= cutoff}
            return True

    def _post(self, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"OrchMT5/{ORCH_VERSION}",
        }
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                req = urllib.request.Request(
                    self.webhook_url,
                    data=data,
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if resp.status >= 300:
                        log.warning("Discord webhook HTTP %s", resp.status)
                    return
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < attempts:
                    retry_after = 1.0
                    try:
                        retry_after = float(exc.headers.get("Retry-After") or "1")
                    except (TypeError, ValueError):
                        retry_after = 1.0
                    time.sleep(min(max(0.2, retry_after), 5.0))
                    continue
                log.warning("Discord webhook HTTPError %s: %s", exc.code, exc.reason)
                return
            except Exception as exc:
                log.warning("Discord webhook failed: %s", exc)
                return
