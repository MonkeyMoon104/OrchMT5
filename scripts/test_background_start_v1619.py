#!/usr/bin/env python3
"""v1.7.0: verify satellite start/restart does not steal foreground focus."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestrator import __version__  # noqa: E402
from orchestrator.config import load_settings  # noqa: E402
from orchestrator.processctl import (  # noqa: E402
    foreground_info,
    process_status,
    restart_process,
    start_process,
    stop_process,
)


def _pick_satellite(settings):
    terminals = list(settings.terminals or [])
    official = (settings.official_terminal_id or "official").strip().lower()
    for t in terminals:
        tid = (getattr(t, "id", None) or "").strip().lower()
        if tid and tid != official:
            return t
    raise SystemExit("no satellite terminal in config")


def main() -> int:
    assert __version__ == "1.7.0", __version__
    settings = load_settings()
    sat = _pick_satellite(settings)
    path = sat.path
    exe = sat.terminal_exe
    print(f"satellite={sat.id} path={path} exe={exe}")

    # Capture foreground before any MT action (expect Cursor / shell stays on top).
    fg_before = foreground_info()
    print("fg_before:", json.dumps(fg_before, ensure_ascii=False))

    # Ensure stopped first so we exercise a real cold start.
    stopped = stop_process(path, exe, timeout_sec=12.0)
    print("stop:", json.dumps({"ok": stopped.get("ok"), "action": stopped.get("action")}, ensure_ascii=False))
    time.sleep(1.0)

    fg_mid = foreground_info()
    started = start_process(path, exe, background=True, demote_wait_sec=8.0)
    print(
        "start:",
        json.dumps(
            {
                "ok": started.get("ok"),
                "running": started.get("running"),
                "started_pid": started.get("started_pid"),
                "background": started.get("background"),
                "demote": started.get("demote"),
            },
            ensure_ascii=False,
        ),
    )
    time.sleep(1.5)
    fg_after_start = foreground_info()
    st = process_status(path, exe, refresh=True)
    mt_pids = {int(p.get("pid") or 0) for p in (st.get("processes") or []) if int(p.get("pid") or 0) > 0}

    stole_start = int(fg_after_start.get("pid") or 0) in mt_pids
    print("fg_after_start:", json.dumps(fg_after_start, ensure_ascii=False))
    print(f"stole_focus_after_start={stole_start} mt_pids={sorted(mt_pids)}")

    # Restart path
    fg_pre_restart = foreground_info()
    restarted = restart_process(path, exe, background=True)
    print(
        "restart:",
        json.dumps(
            {
                "ok": restarted.get("ok"),
                "background": restarted.get("background"),
                "start_ok": (restarted.get("start") or {}).get("ok"),
                "demote_touched": (restarted.get("demote") or {}).get("touched_total"),
                "stole_focus": (restarted.get("demote") or {}).get("stole_focus"),
            },
            ensure_ascii=False,
        ),
    )
    time.sleep(1.5)
    fg_after_restart = foreground_info()
    st2 = process_status(path, exe, refresh=True)
    mt_pids2 = {int(p.get("pid") or 0) for p in (st2.get("processes") or []) if int(p.get("pid") or 0) > 0}
    stole_restart = int(fg_after_restart.get("pid") or 0) in mt_pids2
    print("fg_after_restart:", json.dumps(fg_after_restart, ensure_ascii=False))
    print(f"stole_focus_after_restart={stole_restart} mt_pids={sorted(mt_pids2)}")

    ok = bool(started.get("ok")) and bool(restarted.get("ok")) and (not stole_start) and (not stole_restart)
    # Soft check: foreground pid should preferably stay stable across start.
    stable_hint = (fg_mid.get("pid") == fg_after_start.get("pid")) or (fg_pre_restart.get("pid") == fg_after_restart.get("pid"))
    print(f"fg_stable_hint={stable_hint}")
    print(f"PASS={ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())



