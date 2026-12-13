"""Windows process control for terminal64 and MetaEditor64."""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Optional

_PROC_CACHE: dict[str, Any] = {"at": 0.0, "rows": []}
_PROC_CACHE_TTL = 2.0

# Win32 ShowWindow / SetWindowPos (background start without focus steal).
_SW_SHOWNOACTIVATE = 4
_SW_SHOWMINNOACTIVE = 7
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_HWND_BOTTOM = 1
_STARTF_USESHOWWINDOW = 0x00000001
_CREATE_NEW_PROCESS_GROUP = 0x00000200


def _demote_windows_for_pid(pid: int, *, minimized: bool = True) -> dict[str, Any]:
    """Push all top-level windows of pid to background without activating them.

    Used after start/restart so satellite MT5 packages do not jump over the
    user's foreground apps (Cursor, browser, etc.).
    """
    if os.name != "nt" or int(pid or 0) <= 0:
        return {"ok": True, "skipped": True, "touched": 0, "pid": int(pid or 0)}

    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    show_cmd = _SW_SHOWMINNOACTIVE if minimized else _SW_SHOWNOACTIVATE
    touched = {"n": 0}
    target_pid = int(pid)

    @WNDENUMPROC
    def _enum_cb(hwnd, _lparam):  # type: ignore[misc]
        proc_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if int(proc_id.value) != target_pid:
            return True
        # Demote every top-level HWND so splash/main never steal focus.
        user32.ShowWindow(hwnd, show_cmd)
        user32.SetWindowPos(
            hwnd,
            _HWND_BOTTOM,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
        )
        touched["n"] += 1
        return True

    try:
        user32.EnumWindows(_enum_cb, 0)
        return {"ok": True, "touched": int(touched["n"]), "pid": target_pid, "minimized": bool(minimized)}
    except Exception as exc:
        return {
            "ok": False,
            "touched": int(touched["n"]),
            "pid": target_pid,
            "error": f"{type(exc).__name__}: {exc}",
        }


def foreground_info() -> dict[str, Any]:
    """Return the current foreground HWND + owning PID (Windows only)."""
    if os.name != "nt":
        return {"ok": True, "skipped": True, "pid": 0, "hwnd": 0}
    user32 = ctypes.windll.user32
    hwnd = int(user32.GetForegroundWindow() or 0)
    pid = wintypes.DWORD()
    if hwnd:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    title = ""
    if hwnd:
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value or ""
    return {
        "ok": True,
        "hwnd": hwnd,
        "pid": int(pid.value) if hwnd else 0,
        "title": title[:120],
    }


def demote_process_windows(install_path: str, exe_name: str, *, minimized: bool = True) -> dict[str, Any]:
    """Demote every running matching exe PID (no focus / preferably minimized)."""
    st = process_status(install_path, exe_name, refresh=True)
    results: list[dict[str, Any]] = []
    for row in st.get("processes") or []:
        pid = int(row.get("pid") or 0)
        if pid > 0:
            results.append(_demote_windows_for_pid(pid, minimized=minimized))
    fg = foreground_info()
    mt_pids = {int(p.get("pid") or 0) for p in (st.get("processes") or [])}
    stole = bool(fg.get("pid") and int(fg["pid"]) in mt_pids)
    return {
        "ok": True,
        "action": "demote_windows",
        "results": results,
        "touched_total": sum(int(r.get("touched") or 0) for r in results),
        "foreground": fg,
        "stole_focus": stole,
        **{k: st[k] for k in ("install_path", "exe_name", "exe_path", "running", "processes") if k in st},
    }


def _poll_demote_after_start(
    install_path: str,
    exe_name: str,
    *,
    started_pid: int,
    wait_sec: float = 6.0,
    minimized: bool = True,
) -> dict[str, Any]:
    """MT5 creates the main window a bit after CreateProcess; retry demote briefly."""
    deadline = time.time() + max(0.5, float(wait_sec))
    last: dict[str, Any] = {"ok": True, "touched": 0, "pid": int(started_pid or 0)}
    attempts = 0
    while time.time() < deadline:
        attempts += 1
        st = process_status(install_path, exe_name, refresh=True)
        pids = [int(p.get("pid") or 0) for p in (st.get("processes") or []) if int(p.get("pid") or 0) > 0]
        if not pids and started_pid > 0:
            pids = [int(started_pid)]
        touched = 0
        for pid in pids:
            last = _demote_windows_for_pid(pid, minimized=minimized)
            touched += int(last.get("touched") or 0)
        if touched > 0:
            return {
                "ok": True,
                "touched": touched,
                "attempts": attempts,
                "pids": pids,
                "last": last,
            }
        time.sleep(0.35)
    return {
        "ok": True,
        "touched": 0,
        "attempts": attempts,
        "pids": [int(started_pid)] if started_pid else [],
        "last": last,
        "note": "no_hwnd_yet",
    }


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


def start_process(
    install_path: str,
    exe_name: str,
    *,
    background: bool = True,
    demote_wait_sec: float = 6.0,
) -> dict[str, Any]:
    """Start a package executable if not already running.

    On Windows, ``background=True`` (default) launches with
    ``SW_SHOWMINNOACTIVE`` so the new MT5/MetaEditor window does not steal
    foreground focus from Cursor or other apps, then polls briefly to demote
    any HWND that appears after CreateProcess.
    """
    st = process_status(install_path, exe_name, refresh=True)
    if not st["exe_exists"]:
        return {"ok": False, "error": "exe_not_found", **st}
    if st["running"]:
        return {
            "ok": True,
            "action": "start",
            "already_running": True,
            "background": bool(background),
            **st,
        }
    exe = Path(st["exe_path"])
    try:
        popen_kwargs: dict[str, Any] = {
            "cwd": str(exe.parent),
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "shell": False,
        }
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= _STARTF_USESHOWWINDOW
            si.wShowWindow = _SW_SHOWMINNOACTIVE if background else _SW_SHOWNOACTIVATE
            popen_kwargs["startupinfo"] = si
            popen_kwargs["creationflags"] = _CREATE_NEW_PROCESS_GROUP

        proc = subprocess.Popen([str(exe)], **popen_kwargs)
        time.sleep(1.2)
        demote: dict[str, Any] | None = None
        if background and os.name == "nt":
            demote = _poll_demote_after_start(
                install_path,
                exe_name,
                started_pid=int(proc.pid or 0),
                wait_sec=float(demote_wait_sec),
                minimized=True,
            )
        st2 = process_status(install_path, exe_name, refresh=True)
        return {
            "ok": bool(st2["running"]),
            "action": "start",
            "started_pid": proc.pid,
            "background": bool(background),
            "demote": demote,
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


def restart_process(
    install_path: str,
    exe_name: str,
    *,
    background: bool = True,
) -> dict[str, Any]:
    stopped = stop_process(install_path, exe_name, timeout_sec=12.0)
    st_mid = process_status(install_path, exe_name, refresh=True)
    if st_mid.get("running"):
        stopped2 = stop_process(install_path, exe_name, timeout_sec=8.0)
        stopped = {"first": stopped, "second": stopped2}
    time.sleep(1.0)
    started = start_process(install_path, exe_name, background=background)
    dedupe = _dedupe_processes(install_path, exe_name)
    # Twin-kill can leave the survivor raised; demote again after dedupe.
    demote = demote_process_windows(install_path, exe_name, minimized=True) if background else None
    return {
        "ok": bool(started.get("ok")),
        "action": "restart",
        "background": bool(background),
        "stop": stopped,
        "start": started,
        "dedupe": dedupe,
        "demote": demote,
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
        return start_process(install_path, exe_name, background=True)
    if act == "stop":
        return stop_process(install_path, exe_name)
    if act == "restart":
        return restart_process(install_path, exe_name, background=True)
    if act in ("demote", "background", "minimize"):
        return demote_process_windows(install_path, exe_name, minimized=True)
    return {"ok": False, "error": "unknown_action", "action": act}
