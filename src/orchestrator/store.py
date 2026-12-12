from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from orchestrator.models import OrchestratorState


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.state = self._load()

    def _load(self) -> OrchestratorState:
        if not self.path.exists():
            st = OrchestratorState(started_at=time.time())
            self._write(st)
            return st
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return OrchestratorState.model_validate(data)
        except Exception:
            st = OrchestratorState(started_at=time.time())
            self._write(st)
            return st

    def _write(self, state: OrchestratorState) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def mutate(self, fn):
        with self._lock:
            result = fn(self.state)
            self._write(self.state)
            return result

    def snapshot(self) -> OrchestratorState:
        with self._lock:
            return OrchestratorState.model_validate(self.state.model_dump())
