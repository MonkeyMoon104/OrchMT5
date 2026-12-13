"""Suite day-boundary checkpoints + abort incomplete on restart (Wave D)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from orchestrator.paths import DATA_DIR

CHECKPOINT_DIR = DATA_DIR / "suite_checkpoints"


def _path(suite_id: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in (suite_id or "unknown"))
    return CHECKPOINT_DIR / f"{safe}.json"


def write_checkpoint(row: dict[str, Any]) -> Path:
    CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
    sid = str(row.get("suite_id") or "")
    payload = {
        "suite_id": sid,
        "agent_id": row.get("agent_id"),
        "terminal_id": row.get("terminal_id"),
        "status": row.get("status"),
        "finished": bool(row.get("finished")),
        "index": row.get("index"),
        "total": row.get("total"),
        "ok_count": row.get("ok_count"),
        "fail_count": row.get("fail_count"),
        "sigma_ok": row.get("sigma_ok"),
        "failed_labels": list(row.get("failed_labels") or []),
        "results": list(row.get("results") or []),
        "error": row.get("error"),
        "checkpoint_at": time.time(),
        "progress_description": row.get("progress_description"),
    }
    path = _path(sid)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return path


def abort_incomplete_on_boot() -> list[dict[str, Any]]:
    """Mark unfinished suite checkpoint files as aborted_on_restart; return rows for in-memory restore."""
    CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
    aborted: list[dict[str, Any]] = []
    for path in CHECKPOINT_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("finished"):
            continue
        data["status"] = "aborted_on_restart"
        data["finished"] = True
        data["ok"] = False
        data["suite_ok"] = False
        data["error"] = "aborted_on_restart"
        data["finished_at"] = time.time()
        data["progress_description"] = "aborted_on_restart (orchestrator boot)"
        try:
            path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        except Exception:
            pass
        aborted.append(data)
    return aborted
