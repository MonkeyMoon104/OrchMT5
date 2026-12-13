"""Load fleet settings from terminals.yaml and tokens.env."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

from orchestrator.models import TerminalRole, TerminalSpec
from orchestrator.paths import (
    TERMINALS_EXAMPLE_YAML,
    TERMINALS_YAML,
    TOKENS_ENV,
    ensure_runtime_dirs,
)

log = logging.getLogger("orchestrator.config")


@dataclass
class Settings:
    """Runtime configuration for leases, awaits, Discord, and the terminal fleet."""

    lease_ttl_sec: int = 120
    session_ttl_sec: int = 900
    session_ttl_compile_sec: int = 3600
    session_ttl_optimize_sec: int = 7200
    session_ttl_backtest_sec: int = 2400
    lease_heartbeat_sec: int = 30
    lease_heartbeat_stale_sec: int = 600
    release_cooldown_sec: int = 12
    job_stale_sec: int = 1800
    dialogue_max_messages: int = 200
    health_cache_sec: float = 5.0
    fanout_max: int = 8
    tester_poll_sec: float = 0.35
    tester_await_timeout_sec: float = 7200.0
    tester_await_slice_sec: float = 25.0
    tester_await_mcp_safe_max_sec: float = 30.0
    reserve_await_slice_sec: float = 25.0
    session_await_slice_sec: float = 25.0
    suite_await_slice_sec: float = 25.0
    tester_stall_sec: float = 90.0
    suite_stall_sec: float = 120.0
    reserve_offline_fail_slices: int = 2
    tester_heartbeat_every_sec: float = 12.0
    mcp_tool_timeout_sec: float = 45.0
    activity_max_events: int = 250
    official_terminal_id: str = "official"
    discord_webhook_url: str = ""
    discord_enabled: bool = True
    discord_username: str = "OrchMT5"
    discord_debounce_sec: float = 8.0
    auto_start_fleet: bool = True
    auto_start_metaeditor: bool = True
    auto_start_min_interval_sec: float = 20.0
    state_path: Path | None = None
    terminals: list[TerminalSpec] | None = None
    config_path: Path | None = None


def resolve_terminals_config(config_path: Path | None = None) -> Path:
    """Resolve the terminals.yaml path (explicit, env, or default)."""
    if config_path is not None:
        return config_path
    env = os.getenv("ORCH_TERMINALS_CONFIG", "").strip()
    if env:
        return Path(env)
    return TERMINALS_YAML


def load_settings(config_path: Path | None = None) -> Settings:
    """Load Settings from YAML plus tokens.env / process environment."""
    ensure_runtime_dirs()
    if TOKENS_ENV.exists():
        load_dotenv(TOKENS_ENV, override=False)
    load_dotenv(override=False)

    path = resolve_terminals_config(config_path)
    raw: dict[str, Any] = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    else:
        log.warning(
            "No terminals config at %s - copy %s to config/terminals.yaml and customize.",
            path,
            TERMINALS_EXAMPLE_YAML.name,
        )

    terminals: list[TerminalSpec] = []
    for row in raw.get("terminals", []) or []:
        spec = TerminalSpec.model_validate(row)
        token = os.getenv(spec.token_env, "").strip() if spec.token_env else ""
        inline = str(row.get("token") or "").strip()
        if not token:
            token = inline
        if inline and os.getenv("ORCH_STRICT_SECRETS", "").strip().lower() in ("1", "true", "yes"):
            raise ValueError(
                f"terminal '{spec.id}' has inline YAML token but ORCH_STRICT_SECRETS=1 — "
                f"move secret to env {spec.token_env or 'ORCH_TOKEN_*'}"
            )
        spec.token = token
        if not spec.label:
            spec.label = spec.id
        if not str(spec.path or "").strip():
            raise ValueError(f"terminal '{spec.id}' is missing mandatory path")
        if spec.metaeditor is not None:
            me = spec.metaeditor
            me_token = os.getenv(me.token_env, "").strip() if me.token_env else ""
            if not me_token:
                me_token = str((row.get("metaeditor") or {}).get("token") or "").strip()
            if not me_token and me.token_env == spec.token_env:
                me_token = token
            me.token = me_token
            if not me.path:
                me.path = spec.path
            if not me.token:
                log.warning("Terminal %s metaeditor token missing (%s)", spec.id, me.token_env or "inline")
        else:
            log.warning(
                "Terminal %s has no paired metaeditor - strongly recommended for compile/restart coverage",
                spec.id,
            )
        terminals.append(spec)

    if not terminals:
        log.warning(
            "Terminal fleet is empty. Edit config/terminals.yaml (see terminals.example.yaml)."
        )

    from orchestrator.paths import ROOT, STATE_JSON

    state_rel = raw.get("state_path") or "data/state.json"
    state_path = Path(state_rel)
    if not state_path.is_absolute():
        state_path = (ROOT / state_rel).resolve()
    if state_rel in ("data/state.json", "./data/state.json"):
        state_path = STATE_JSON

    discord_url = (
        os.getenv("ORCH_DISCORD_WEBHOOK_URL", "").strip()
        or str(raw.get("discord_webhook_url") or "").strip()
    )
    official_id = (
        os.getenv("ORCH_OFFICIAL_TERMINAL_ID", "").strip()
        or str(raw.get("official_terminal_id") or "official").strip()
        or "official"
    )
    for t in terminals:
        if t.id == official_id:
            t.official = True

    discord_enabled_raw = raw.get("discord_enabled", True)
    if os.getenv("ORCH_DISCORD_ENABLED", "").strip().lower() in ("0", "false", "no", "off"):
        discord_enabled_raw = False
    elif os.getenv("ORCH_DISCORD_ENABLED", "").strip().lower() in ("1", "true", "yes", "on"):
        discord_enabled_raw = True

    auto_start_raw = raw.get("auto_start_fleet", True)
    if os.getenv("ORCH_AUTO_START_FLEET", "").strip().lower() in ("0", "false", "no", "off"):
        auto_start_raw = False
    elif os.getenv("ORCH_AUTO_START_FLEET", "").strip().lower() in ("1", "true", "yes", "on"):
        auto_start_raw = True
    auto_me_raw = raw.get("auto_start_metaeditor", True)
    if os.getenv("ORCH_AUTO_START_METAEDITOR", "").strip().lower() in ("0", "false", "no", "off"):
        auto_me_raw = False
    elif os.getenv("ORCH_AUTO_START_METAEDITOR", "").strip().lower() in ("1", "true", "yes", "on"):
        auto_me_raw = True

    return Settings(
        lease_ttl_sec=int(raw.get("lease_ttl_sec", 120)),
        session_ttl_sec=int(raw.get("session_ttl_sec", 900)),
        session_ttl_compile_sec=int(raw.get("session_ttl_compile_sec", 3600)),
        session_ttl_optimize_sec=int(raw.get("session_ttl_optimize_sec", 7200)),
        session_ttl_backtest_sec=int(raw.get("session_ttl_backtest_sec", 2400)),
        lease_heartbeat_sec=int(raw.get("lease_heartbeat_sec", 30)),
        lease_heartbeat_stale_sec=int(raw.get("lease_heartbeat_stale_sec", 600)),
        release_cooldown_sec=int(raw.get("release_cooldown_sec", 12)),
        job_stale_sec=int(raw.get("job_stale_sec", 1800)),
        dialogue_max_messages=int(raw.get("dialogue_max_messages", 200)),
        health_cache_sec=float(raw.get("health_cache_sec", 5.0)),
        fanout_max=int(raw.get("fanout_max", 8)),
        tester_poll_sec=float(raw.get("tester_poll_sec", 0.35)),
        tester_await_timeout_sec=float(raw.get("tester_await_timeout_sec", 7200.0)),
        tester_await_slice_sec=float(raw.get("tester_await_slice_sec", 25.0)),
        tester_await_mcp_safe_max_sec=float(raw.get("tester_await_mcp_safe_max_sec", 30.0)),
        reserve_await_slice_sec=float(
            raw.get("reserve_await_slice_sec", raw.get("tester_await_slice_sec", 25.0))
        ),
        session_await_slice_sec=float(
            raw.get("session_await_slice_sec", raw.get("tester_await_slice_sec", 25.0))
        ),
        suite_await_slice_sec=float(
            raw.get("suite_await_slice_sec", raw.get("tester_await_slice_sec", 25.0))
        ),
        tester_stall_sec=float(raw.get("tester_stall_sec", 90.0)),
        suite_stall_sec=float(raw.get("suite_stall_sec", 120.0)),
        reserve_offline_fail_slices=int(raw.get("reserve_offline_fail_slices", 2)),
        tester_heartbeat_every_sec=float(raw.get("tester_heartbeat_every_sec", 12.0)),
        mcp_tool_timeout_sec=float(raw.get("mcp_tool_timeout_sec", 45.0)),
        activity_max_events=int(raw.get("activity_max_events", 250)),
        official_terminal_id=official_id,
        discord_webhook_url=discord_url,
        discord_enabled=bool(discord_enabled_raw),
        discord_username=str(raw.get("discord_username") or "OrchMT5"),
        discord_debounce_sec=float(raw.get("discord_debounce_sec", 8.0)),
        auto_start_fleet=bool(auto_start_raw),
        auto_start_metaeditor=bool(auto_me_raw),
        auto_start_min_interval_sec=float(raw.get("auto_start_min_interval_sec", 20.0)),
        state_path=state_path,
        terminals=terminals,
        config_path=path,
    )


def terminals_by_role(settings: Settings, role: TerminalRole | None = None) -> list[TerminalSpec]:
    items = settings.terminals or []
    if role is None:
        return list(items)
    return [t for t in items if t.role == role]
