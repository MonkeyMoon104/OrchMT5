"""Windows process control for terminal64 and MetaEditor64."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

_PROC_CACHE: dict[str, Any] = {"at": 0.0, "rows": []}
_PROC_CACHE_TTL = 2.0


def _norm(p: str | Path) -> str:
    """Normalize a filesystem path for case-insensitive comparison."""
    return os.path.normcase(os.path.abspath(str(p)))


def resolve_exe(install_path: str, exe_name: str) -> Path:
    """Resolve an executable under an MT5 install folder."""
    folder = Path(install_path)
    wanted = exe_name.strip() or "terminal64.exe"
    direct = folder / wanted
    if direct.exists():
        return direct
    lower = wanted.lower()
    try:
        for child in folder.iterdir():
            if child.is_file() and child.name.lower() == lower:
                return child
    except OSError:
        return direct
    aliases = {
        "metaeditor64.exe": ["MetaEditor64.exe", "metaeditor64.exe"],
        "terminal64.exe": ["terminal64.exe", "Terminal64.exe"],
    }
    for alt in aliases.get(lower, []):
        cand = folder / alt
        if cand.exists():
            return cand
    return direct


def _all_processes(force: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    if not force and _PROC_CACHE["rows"] and (now - float(_PROC_CACHE["at"])) < _PROC_CACHE_TTL:
        return list(_PROC_CACHE["rows"])
    rows: list[dict[str, Any]] = []
    if os.name != "nt":
        _PROC_CACHE["at"] = now
        _PROC_CACHE["rows"] = rows
        return rows
    try:
        cmd = [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.ExecutablePath } | "
            "Select-Object ProcessId,Name,ExecutablePath | ConvertTo-Json -Compress",
        ]
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=25)
        data = json.loads(out or "[]")
        if isinstance(data, dict):
            data = [data]
        for row in data or []:
            ep = row.get("ExecutablePath") or ""
            if not ep:
                continue
            rows.append(
                {
                    "pid": int(row.get("ProcessId") or 0),
                    "name": row.get("Name") or "",
                    "exe": ep,
                    "exe_norm": _norm(ep),
                }
            )
    except Exception as exc:
        rows = [{"error": f"{type(exc).__name__}: {exc}", "pid": 0}]
    _PROC_CACHE["at"] = now
    _PROC_CACHE["rows"] = rows
    return list(rows)


def list_matching_processes(exe_path: Path, *, refresh: bool = False) -> list[dict[str, Any]]:
    target = _norm(exe_path)
    rows = []
    for row in _all_processes(force=refresh):
        if not row.get("pid"):
            continue
        if row.get("exe_norm") == target:
            rows.append({"pid": row["pid"], "name": row.get("name") or "", "exe": row.get("exe") or ""})
    return rows


def process_status(install_path: str, exe_name: str, *, refresh: bool = False) -> dict[str, Any]:
    exe = resolve_exe(install_path, exe_name)
    running = list_matching_processes(exe, refresh=refresh) if exe.exists() else []
    return {
        "install_path": install_path,
        "exe_name": exe_name,
        "exe_path": str(exe),
        "exe_exists": exe.exists(),
        "running": bool(running),
        "processes": running,
    }


def stop_process(install_path: str, exe_name: str, timeout_sec: float = 8.0) -> dict[str, Any]:
    st = process_status(install_path, exe_name, refresh=True)
    if not st["exe_exists"]:
        return {"ok": False, "error": "exe_not_found", **st}
    pids = [p["pid"] for p in st["processes"]]
    if not pids:
        return {"ok": True, "action": "stop", "already_stopped": True, **st}
    killed: list[int] = []
    errors: list[str] = []
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            killed.append(pid)
        except Exception as exc:
            errors.append(f"{pid}:{type(exc).__name__}:{exc}")
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        st2 = process_status(install_path, exe_name, refresh=True)
        if not st2["running"]:
            return {
                "ok": True,
                "action": "stop",
                "killed": killed,
                "errors": errors,
                **st2,
            }
        time.sleep(0.25)
    st2 = process_status(install_path, exe_name, refresh=True)
    return {
        "ok": not st2["running"],
        "action": "stop",
        "killed": killed,
        "errors": errors or (["still_running"] if st2["running"] else []),
        **st2,
    }


def start_process(install_path: str, exe_name: str) -> dict[str, Any]:
    st = process_status(install_path, exe_name, refresh=True)
    if not st["exe_exists"]:
        return {"ok": False, "error": "exe_not_found", **st}
    if st["running"]:
        return {"ok": True, "action": "start", "already_running": True, **st}
    exe = Path(st["exe_path"])
    try:
        proc = subprocess.Popen(
            [str(exe)],
            cwd=str(exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
        )

        time.sleep(2.0)
        st2 = process_status(install_path, exe_name, refresh=True)
        return {
            "ok": True,
            "action": "start",
            "started_pid": proc.pid,
            **st2,
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", **st}


def _dedupe_processes(install_path: str, exe_name: str) -> dict[str, Any]:
    """v1.6.16: keep newest PID only - twin terminal64 after restart breaks MCP tester."""
    st = process_status(install_path, exe_name, refresh=True)
    procs = list(st.get("processes") or [])
    if len(procs) <= 1:
        return {"ok": True, "deduped": 0, **st}

    procs_sorted = sorted(procs, key=lambda p: int(p.get("pid") or 0), reverse=True)
    keep = procs_sorted[0]
    killed: list[int] = []
    for p in procs_sorted[1:]:
        pid = int(p.get("pid") or 0)
        if pid <= 0:
            continue
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            killed.append(pid)
        except Exception:
            pass
    time.sleep(0.5)
    st2 = process_status(install_path, exe_name, refresh=True)
    return {
        "ok": True,
        "deduped": len(killed),
        "kept_pid": keep.get("pid"),
        "killed": killed,
        **st2,
    }


def restart_process(install_path: str, exe_name: str) -> dict[str, Any]:

    stopped = stop_process(install_path, exe_name, timeout_sec=12.0)
    st_mid = process_status(install_path, exe_name, refresh=True)
    if st_mid.get("running"):
        stopped2 = stop_process(install_path, exe_name, timeout_sec=8.0)
        stopped = {"first": stopped, "second": stopped2}
    time.sleep(1.0)
    started = start_process(install_path, exe_name)
    dedupe = _dedupe_processes(install_path, exe_name)
    return {
        "ok": bool(started.get("ok")),
        "action": "restart",
        "stop": stopped,
        "start": started,
        "dedupe": dedupe,
    }


def run_component_action(
    install_path: str,
    exe_name: str,
    action: str,
) -> dict[str, Any]:
    act = (action or "status").strip().lower()
    if act == "status":
        return {"ok": True, "action": "status", **process_status(install_path, exe_name, refresh=True)}
    if act == "start":
        return start_process(install_path, exe_name)
    if act == "stop":
        return stop_process(install_path, exe_name)
    if act == "restart":
        return restart_process(install_path, exe_name)
    return {"ok": False, "error": "unknown_action", "action": act}
