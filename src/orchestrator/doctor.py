"""orchmt5 doctor — config / probe / process sanity (Wave D)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from orchestrator import __version__
from orchestrator.config import load_settings
from orchestrator.processctl import process_status
from orchestrator.registry import probe_terminal


def run_doctor() -> dict[str, Any]:
    settings = load_settings()
    rows: list[dict[str, Any]] = []
    strict = os.getenv("ORCH_STRICT_SECRETS", "").strip() in ("1", "true", "yes")
    inline_tokens = 0
    for t in settings.terminals or []:
        if getattr(t, "token", None):
            # tokens from env are preferred; inline yaml still may populate .token
            inline_tokens += 1 if not os.getenv(f"ORCH_TOKEN_{t.id.upper()}", "") else 0
        health = probe_terminal(t, timeout_sec=2.5)
        pst = process_status(t.path, t.terminal_exe, refresh=True)
        rows.append(
            {
                "id": t.id,
                "path_ok": health.path_ok,
                "online": health.online,
                "detail": health.detail,
                "process_running": pst.get("running"),
                "scan_ok": pst.get("scan_ok"),
                "token_set": bool(t.token),
            }
        )
    ok = all(r.get("path_ok") for r in rows) and (not strict or inline_tokens == 0)
    return {
        "ok": ok,
        "version": __version__,
        "official_terminal_id": settings.official_terminal_id,
        "terminals": rows,
        "strict_secrets": strict,
        "inline_token_rows": inline_tokens,
        "state_path": str(settings.state_path) if settings.state_path else None,
        "hint": "Fix offline/path_ok=false rows before Master fanout.",
    }


def main() -> None:
    import json

    print(json.dumps(run_doctor(), indent=2))


if __name__ == "__main__":
    main()
