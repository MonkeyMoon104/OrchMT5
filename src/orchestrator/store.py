from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

from orchestrator.models import OrchestratorState

log = logging.getLogger("orchmt5.store")

try:
    import orjson as _orjson
except Exception:  # pragma: no cover
    _orjson = None

try:
    import portalocker
except Exception:  # pragma: no cover
    portalocker = None  # type: ignore


def _dumps(state: OrchestratorState) -> bytes:
    payload = state.model_dump(mode="json")
    if _orjson is not None:
        return _orjson.dumps(payload, option=_orjson.OPT_INDENT_2)
    return json.dumps(payload, indent=2).encode("utf-8")


def _loads(raw: bytes | str) -> dict:
    if isinstance(raw, str):
        raw_b = raw.encode("utf-8")
    else:
        raw_b = raw
    if _orjson is not None:
        return _orjson.loads(raw_b)
    return json.loads(raw_b.decode("utf-8"))


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._dirty = False
        self._last_flush = 0.0
        self._flush_every = float(os.getenv("ORCH_STATE_FLUSH_SEC", "2") or 2)
        self.state = self._load()

    def _load(self) -> OrchestratorState:
        if not self.path.exists():
            st = OrchestratorState(started_at=time.time())
            self._write(st, force=True)
            return st
        try:
            data = _loads(self.path.read_bytes())
            return OrchestratorState.model_validate(data)
        except Exception as exc:
            bak = self.path.with_name(f"{self.path.name}.bak-{int(time.time())}")
            try:
                self.path.replace(bak)
                log.error("State file unreadable (%s); quarantined to %s", exc, bak)
            except Exception as move_exc:
                log.error(
                    "State file unreadable (%s); quarantine failed (%s) - starting empty",
                    exc,
                    move_exc,
                )
            st = OrchestratorState(started_at=time.time())
            self._write(st, force=True)
            return st

    def _write(self, state: OrchestratorState, *, force: bool = False) -> None:
        now = time.time()
        if not force and self._dirty and (now - self._last_flush) < self._flush_every:
            return
        tmp = self.path.with_suffix(".tmp")
        payload = _dumps(state)
        if portalocker is not None:
            with portalocker.Lock(str(self.path) + ".lock", timeout=5):
                tmp.write_bytes(payload)
                with open(tmp, "rb+") as fh:
                    fh.flush()
                    os.fsync(fh.fileno())
                tmp.replace(self.path)
        else:
            tmp.write_bytes(payload)
            with open(tmp, "rb+") as fh:
                fh.flush()
                os.fsync(fh.fileno())
            tmp.replace(self.path)
        self._dirty = False
        self._last_flush = now

    def mutate(self, fn, *, force_flush: bool = True):
        with self._lock:
            result = fn(self.state)
            self._dirty = True
            self._write(self.state, force=bool(force_flush))
            return result

    def snapshot(self) -> OrchestratorState:
        with self._lock:
            return OrchestratorState.model_validate(self.state.model_dump())

    def flush(self) -> None:
        with self._lock:
            self._write(self.state, force=True)
