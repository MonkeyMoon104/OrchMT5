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
_SW_HIDE = 0
_SW_SHOWNOACTIVATE = 4
_SW_SHOWMINNOACTIVE = 7
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_HWND_BOTTOM = 1
_STARTF_USESHOWWINDOW = 0x00000001
_CREATE_NEW_PROCESS_GROUP = 0x00000200


def is_helper_top_level_window(title: str, class_name: str) -> bool:
    """True for non-UI HWNDs (GDI+ hook, IME, tooltips) that must never be shown.

    v1.6.19 demoted *every* top-level HWND of terminal64/metaeditor64. Showing
    the hidden ``GDI+ Window`` with SW_SHOWMINNOACTIVE puts a second taskbar
    tile next to MetaEditor.
    """
    t = (title or "").strip().lower()
    c = (class_name or "").strip().lower()
    if "gdi+" in t or "gdi+" in c or t.startswith("gdi+"):
        return True
    if "hook window" in c:
        return True
    if c in ("msctls_statusbar32", "tooltip", "tooltips_class32"):
        return True
    if t in ("default ime", "msctfime ui"):
        return True
    return False


def _hwnd_title(user32, hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value or ""


def _hwnd_class(user32, hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value or ""


def _demote_windows_for_pid(pid: int, *, minimized: bool = True) -> dict[str, Any]:
    """Push real app windows of pid to background without activating them.

    Skips (and re-hides) GDI+/IME helper HWNDs so they never appear as a
    second taskbar button.
    """
    if os.name != "nt" or int(pid or 0) <= 0:
        return {"ok": True, "skipped": True, "touched": 0, "pid": int(pid or 0)}

    user32 = ctypes.windll.user32
    # Win32 BOOL is 4 bytes (c_int); c_bool is 1 byte and breaks EnumWindows ABI.
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    show_cmd = _SW_SHOWMINNOACTIVE if minimized else _SW_SHOWNOACTIVATE
    stats = {"n": 0, "hidden_helpers": 0, "skipped": 0}
    target_pid = int(pid)

    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

    @WNDENUMPROC
    def _enum_cb(hwnd, _lparam):  # type: ignore[misc]
        proc_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if int(proc_id.value) != target_pid:
            return True
        title = _hwnd_title(user32, hwnd)
        cls = _hwnd_class(user32, hwnd)
        if is_helper_top_level_window(title, cls):
            # If a previous demote already leaked the GDI+ HWND onto the taskbar, hide it.
            if user32.IsWindowVisible(hwnd):
                user32.ShowWindow(hwnd, _SW_HIDE)
                stats["hidden_helpers"] += 1
            else:
                stats["skipped"] += 1
            return True
        visible = bool(user32.IsWindowVisible(hwnd))
        # Never ShowWindow() a hidden helper/splash-less HWND — that is what
        # materialized "GDI+ Window" on the taskbar.
        if not visible and not title.strip():
            stats["skipped"] += 1
            return True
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
        stats["n"] += 1
        return True

    try:
        user32.EnumWindows(_enum_cb, 0)
        return {
            "ok": True,
            "touched": int(stats["n"]),
            "hidden_helpers": int(stats["hidden_helpers"]),
            "skipped_helpers": int(stats["skipped"]),
            "pid": target_pid,
            "minimized": bool(minimized),
        }
    except Exception as exc:
        return {
            "ok": False,
            "touched": int(stats["n"]),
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
    """MT5 creates splash then main HWND; keep demoting until deadline (no early exit).

    v1.6.19 returned on first touched>0, so the main window appearing later could
    still steal focus. v1.6.20 demotes ``started_pid`` for the whole settle window
    without re-scanning the full process table each tick.
    """
    del install_path, exe_name  # reserved for callers / future path checks
    deadline = time.time() + max(0.5, float(wait_sec))
    pid = int(started_pid or 0)
    last: dict[str, Any] = {"ok": True, "touched": 0, "pid": pid}
    attempts = 0
    max_touched = 0
    while time.time() < deadline:
        attempts += 1
        if pid > 0:
            last = _demote_windows_for_pid(pid, minimized=minimized)
            max_touched = max(max_touched, int(last.get("touched") or 0))
        time.sleep(0.45)
    return {
        "ok": True,
        "touched": max_touched,
        "attempts": attempts,
        "pids": [pid] if pid else [],
        "last": last,
        "note": "settled" if max_touched else "no_hwnd_yet",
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


def _query_image_path(pid: int) -> str:
    """Resolve full executable path for a PID (Windows)."""
    if pid <= 0:
        return ""
    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        # QueryFullProcessImageNameW
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value or ""
    except Exception:
        return ""
    finally:
        kernel32.CloseHandle(handle)
    return ""


def _all_processes_fast_win() -> list[dict[str, Any]]:
    """EnumProcesses + QueryFullProcessImageNameW (avoids slow Win32_Process WMI)."""
    psapi = ctypes.windll.psapi
    arr_len = 4096
    while True:
        arr = (wintypes.DWORD * arr_len)()
        bytes_needed = wintypes.DWORD(0)
        if not psapi.EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr), ctypes.byref(bytes_needed)):
            raise OSError("EnumProcesses failed")
        count = int(bytes_needed.value) // ctypes.sizeof(wintypes.DWORD)
        if count < arr_len:
            pids = list(arr)[:count]
            break
        arr_len *= 2

    rows: list[dict[str, Any]] = []
    for pid in pids:
        if int(pid) <= 0:
            continue
        ep = _query_image_path(int(pid))
        if not ep:
            continue
        name = Path(ep).name
        rows.append(
            {
                "pid": int(pid),
                "name": name,
                "exe": ep,
                "exe_norm": _norm(ep),
            }
        )
    return rows


def _all_processes_wmi_fallback() -> list[dict[str, Any]]:
    """Legacy PowerShell CIM scan (slow; used only if EnumProcesses fails)."""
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
    rows: list[dict[str, Any]] = []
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
    return rows


def _all_processes(force: bool = False) -> list[dict[str, Any]]:
    now = time.time()
    cached = list(_PROC_CACHE["rows"] or [])
    cache_ok = bool(cached) and not any(r.get("error") for r in cached if isinstance(r, dict))
    if not force and cache_ok and (now - float(_PROC_CACHE["at"])) < _PROC_CACHE_TTL:
        return list(cached)
    rows: list[dict[str, Any]] = []
    if os.name != "nt":
        _PROC_CACHE["at"] = now
        _PROC_CACHE["rows"] = rows
        return rows
    try:
        rows = _all_processes_fast_win()
    except Exception:
        try:
            rows = _all_processes_wmi_fallback()
        except Exception as exc:
            # Never cache a failed scan as "nothing running" — that spawns twin MT5.
            if cache_ok:
                return list(cached)
            return [{"error": f"{type(exc).__name__}: {exc}", "pid": 0}]
    _PROC_CACHE["at"] = now
    _PROC_CACHE["rows"] = rows
    return list(rows)


def list_matching_processes(exe_path: Path, *, refresh: bool = False) -> list[dict[str, Any]]:
    target = _norm(exe_path)
    rows = []
    for row in _all_processes(force=refresh):
        if row.get("error"):
            continue
        if not row.get("pid"):
            continue
        if row.get("exe_norm") == target:
            rows.append({"pid": row["pid"], "name": row.get("name") or "", "exe": row.get("exe") or ""})
    return rows


def process_status(install_path: str, exe_name: str, *, refresh: bool = False) -> dict[str, Any]:
    exe = resolve_exe(install_path, exe_name)
    all_rows = _all_processes(force=refresh) if exe.exists() else []
    scan_error = next((str(r.get("error")) for r in all_rows if r.get("error")), None)
    running = []
    if not scan_error and exe.exists():
        target = _norm(exe)
        for row in all_rows:
            if not row.get("pid"):
                continue
            if row.get("exe_norm") == target:
                running.append(
                    {"pid": row["pid"], "name": row.get("name") or "", "exe": row.get("exe") or ""}
                )
    return {
        "install_path": install_path,
        "exe_name": exe_name,
        "exe_path": str(exe),
        "exe_exists": exe.exists(),
        "running": bool(running),
        "processes": running,
        "scan_ok": scan_error is None,
        "scan_error": scan_error,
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
    if st.get("scan_error"):
        return {"ok": False, "error": "process_scan_failed", "action": "start", **st}
    if st["running"]:
        demote = (
            demote_process_windows(install_path, exe_name, minimized=True) if background else None
        )
        return {
            "ok": True,
            "action": "start",
            "already_running": True,
            "background": bool(background),
            "demote": demote,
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
