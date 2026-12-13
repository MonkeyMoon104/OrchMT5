from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Iterable, Optional

import httpx

from orchestrator import __version__
from orchestrator.models import MetaEditorSpec, TerminalHealth, TerminalSpec


def _path_ok(path: str, exe_name: str) -> bool:
    if not path:
        return False
    folder = Path(path)
    if not folder.is_dir():
        return False
    wanted = (exe_name or "").lower()
    if not wanted:
        return True
    for child in folder.iterdir():
        if child.is_file() and child.name.lower() == wanted:
            return True
    return (folder / exe_name).exists()


def probe_http(url: str, token: str = "", timeout_sec: float = 3.0, client_name: str = "orchmt5") -> tuple[bool, Optional[float], str]:
    started = time.perf_counter()
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with httpx.Client(timeout=timeout_sec, headers=headers) as client:
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": client_name, "version": __version__},
                },
            }
            r = client.post(url, json=payload)
            latency = (time.perf_counter() - started) * 1000.0
            # v1.6.22: honest health — 4xx / JSON-RPC error are offline.
            if r.status_code >= 400:
                return False, round(latency, 1), f"http_{r.status_code}"
            try:
                data = r.json()
            except Exception:
                return False, round(latency, 1), f"http_{r.status_code}_non_json"
            if isinstance(data, dict) and data.get("error"):
                return False, round(latency, 1), "rpc_error"
            online = isinstance(data, dict) and ("result" in data or "id" in data)
            return online, round(latency, 1), f"http_{r.status_code}"
    except Exception as exc:
        return False, None, f"{type(exc).__name__}: {exc}"


def probe_terminal(spec: TerminalSpec, timeout_sec: float = 3.0) -> TerminalHealth:
    online, latency, detail = probe_http(spec.url, spec.token, timeout_sec=timeout_sec)
    health = TerminalHealth(
        id=spec.id,
        online=online,
        latency_ms=latency,
        detail=detail,
        checked_at=time.time(),
        path_ok=_path_ok(spec.path, spec.terminal_exe),
    )
    me: Optional[MetaEditorSpec] = spec.metaeditor
    if me is not None:
        me_online, me_lat, me_detail = probe_http(me.url, me.token, timeout_sec=timeout_sec)
        health.metaeditor_id = me.id
        health.metaeditor_online = me_online
        health.metaeditor_latency_ms = me_lat
        health.metaeditor_detail = me_detail
        health.metaeditor_path_ok = _path_ok(me.path or spec.path, me.exe)
    return health


def probe_all(
    terminals: Iterable[TerminalSpec],
    timeout_sec: float = 3.0,
    *,
    max_workers: int = 8,
) -> dict[str, TerminalHealth]:
    specs = list(terminals)
    if not specs:
        return {}
    if len(specs) == 1:
        return {specs[0].id: probe_terminal(specs[0], timeout_sec=timeout_sec)}
    out: dict[str, TerminalHealth] = {}
    workers = max(1, min(int(max_workers), len(specs)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(probe_terminal, spec, timeout_sec): spec.id for spec in specs}
        for fut in as_completed(futs):
            tid = futs[fut]
            try:
                out[tid] = fut.result()
            except Exception as exc:
                out[tid] = TerminalHealth(
                    id=tid,
                    online=False,
                    detail=f"probe_error:{type(exc).__name__}:{exc}",
                    checked_at=time.time(),
                )
    return out
