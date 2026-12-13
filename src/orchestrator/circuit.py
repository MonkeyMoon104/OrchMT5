"""In-house per-terminal circuit breaker (sync, no pybreaker)."""
from __future__ import annotations

import threading
import time
from typing import Any


class TerminalCircuit:
    """Simple fail-max / reset-timeout breaker keyed by terminal_id."""

    def __init__(self, *, fail_max: int = 5, reset_sec: float = 60.0) -> None:
        self.fail_max = max(1, int(fail_max))
        self.reset_sec = max(1.0, float(reset_sec))
        self._lock = threading.Lock()
        self._fails: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}

    def is_open(self, terminal_id: str) -> bool:
        tid = (terminal_id or "").strip()
        if not tid:
            return False
        with self._lock:
            opened = self._opened_at.get(tid)
            if opened is None:
                return False
            if (time.time() - opened) >= self.reset_sec:
                self._opened_at.pop(tid, None)
                self._fails[tid] = 0
                return False
            return True

    def record_success(self, terminal_id: str) -> None:
        tid = (terminal_id or "").strip()
        if not tid:
            return
        with self._lock:
            self._fails[tid] = 0
            self._opened_at.pop(tid, None)

    def record_failure(self, terminal_id: str) -> bool:
        """Record failure; return True if circuit just opened / is open."""
        tid = (terminal_id or "").strip()
        if not tid:
            return False
        with self._lock:
            n = int(self._fails.get(tid) or 0) + 1
            self._fails[tid] = n
            if n >= self.fail_max:
                self._opened_at.setdefault(tid, time.time())
                return True
            return tid in self._opened_at

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            open_ids = [
                tid
                for tid, at in self._opened_at.items()
                if (now - at) < self.reset_sec
            ]
            return {
                "fail_max": self.fail_max,
                "reset_sec": self.reset_sec,
                "open": open_ids,
                "fails": dict(self._fails),
            }


# Process-wide breaker used by gateway + routing.
FLEET_CIRCUIT = TerminalCircuit(fail_max=5, reset_sec=60.0)
