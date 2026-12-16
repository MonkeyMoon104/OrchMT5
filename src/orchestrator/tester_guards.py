"""Strategy Tester report parsing and contamination guards.

Pure helpers used by suite / await flows to reject EURUSD fallback days,
sticky reused metrics, and unusable report envelopes.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def dig_report_payload(rep: Any) -> dict[str, Any]:
    """Unwrap MCP/MetaTrader report envelopes to a flat metrics dict.

    Handles flattened bridge keys, data{}, raw.content[].text JSON, and text JSON.
    """
    if not isinstance(rep, dict):
        return {}
    if rep.get("is_error") or (
        rep.get("ok") is False and not isinstance(rep.get("data"), dict) and rep.get("profit") is None
    ):
        text = str(rep.get("text") or rep.get("error") or "")
        if "not found" in text.lower() or "is_error" in rep or rep.get("ok") is False:
            if rep.get("profit") is None and not isinstance(rep.get("data"), dict):
                return {}

    candidates: list[dict[str, Any]] = []
    if isinstance(rep.get("data"), dict):
        candidates.append(rep["data"])
    raw = rep.get("raw")
    if isinstance(raw, dict):
        content = raw.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    try:
                        loaded = json.loads(str(item.get("text") or ""))
                        if isinstance(loaded, dict):
                            candidates.append(loaded)
                    except Exception:
                        pass
    text = rep.get("text")
    if isinstance(text, str) and text.strip().startswith("{"):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, dict):
                candidates.append(loaded)
        except Exception:
            pass
    candidates.append(rep)

    keys = (
        "profit",
        "drawdown_percent_balance",
        "drawdown_percent_equity",
        "trades",
        "profit_factor",
        "recovery_factor",
        "expected_payoff",
        "generated_ticks",
        "generated_bars",
        "run_id",
        "symbol",
        "Symbol",
        "initial_deposit",
    )
    out: dict[str, Any] = {}
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        for k in keys:
            if k in cand and cand[k] is not None and k not in out:
                out[k] = cand[k]
    return out


def suite_metrics_from_report(rep: Any) -> dict[str, Any]:
    """Hoist flat Strategy Tester scalars from a cached or live report blob."""
    dug = dig_report_payload(rep)
    out: dict[str, Any] = {}
    for k in (
        "profit",
        "drawdown_percent_balance",
        "drawdown_percent_equity",
        "trades",
        "profit_factor",
        "recovery_factor",
        "expected_payoff",
        "generated_ticks",
        "generated_bars",
    ):
        if k in dug and dug[k] is not None:
            out[k] = dug[k]
    sym = dug.get("symbol") or dug.get("Symbol")
    if sym is not None:
        out["symbol"] = str(sym)
    if dug.get("run_id") is not None:
        out["report_run_id"] = str(dug["run_id"])
    return out


def normalize_symbol(sym: str) -> str:
    """Normalize a broker symbol string for comparison."""
    s = str(sym or "").strip().upper()
    for suf in (".A", ".R", ".I", ".M", "."):
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)]
            break
    return s


def ini_expected_symbol(ini_path: str) -> str:
    """Best-effort Symbol= from a Tester INI (empty if unreadable)."""
    p = Path(ini_path)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except Exception:
        try:
            text = p.read_text(encoding="cp1252", errors="replace")
        except Exception:
            return ""
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(";") or s.startswith("#"):
            continue
        if s.lower().startswith("symbol="):
            return normalize_symbol(s.split("=", 1)[1])
    return ""


def suite_metrics_fingerprint(metrics: dict[str, Any]) -> tuple[Any, ...] | None:
    """Fingerprint for sticky-report detection.

    Empty-ish days (ticks under 5k) may collide; live days must not reuse the
    same (profit, trades, ticks) tuple within one suite.
    """
    try:
        ticks = int(metrics.get("generated_ticks") or 0)
    except (TypeError, ValueError):
        ticks = 0
    if ticks < 5_000:
        return None
    try:
        trades = int(metrics.get("trades") or 0)
    except (TypeError, ValueError):
        trades = 0
    try:
        profit = float(metrics.get("profit") or 0.0)
    except (TypeError, ValueError):
        profit = 0.0
    return (round(profit, 2), trades, ticks)


def suite_day_looks_contaminated(
    metrics: dict[str, Any],
    *,
    expected_symbol: str = "",
) -> str:
    """Detect EURUSD fallback / ghost custom-symbol days.

    Returns an empty string when clean, otherwise a short reason code.
    """
    sym = normalize_symbol(str(metrics.get("symbol") or ""))
    exp = normalize_symbol(expected_symbol)
    # EURUSD is contamination only when the INI did NOT ask for EURUSD
    # (Market Pure validators intentionally use Symbol=EURUSD).
    if sym in {"EURUSD"} and exp != "EURUSD":
        return "symbol_eurusd_fallback"
    if exp and not sym:
        return "symbol_missing"
    if exp and sym and exp != sym:
        return f"symbol_mismatch_expected_{exp}_got_{sym}"
    try:
        ticks = int(metrics.get("generated_ticks") or 0)
    except (TypeError, ValueError):
        ticks = 0
    try:
        trades = int(metrics.get("trades") or 0)
    except (TypeError, ValueError):
        trades = 0
    if trades == 0 and 5_000 <= ticks < 120_000:
        return "low_ticks_zero_trades_suspect_eurusd"
    return ""


def report_is_usable(rep: Any, *, expect_run_id: str = "") -> bool:
    """True when report is a real tester payload (not 'not found' / wrong run)."""
    if not isinstance(rep, dict):
        return False
    if rep.get("is_error"):
        return False
    text = str(rep.get("text") or rep.get("error") or "")
    if "not found" in text.lower():
        return False
    dug = dig_report_payload(rep)
    metrics = suite_metrics_from_report(rep)
    if metrics.get("profit") is None and metrics.get("trades") is None:
        if dug.get("initial_deposit") is None and dug.get("generated_ticks") is None:
            return False
    rid = str(metrics.get("report_run_id") or dug.get("run_id") or "").strip()
    if expect_run_id:
        # Empty / sentinel run_id must NOT pass when we expect a specific start
        # (sticky previous-day reports without run_id used to look "usable").
        if not rid or rid in ("0", "None", "null"):
            return False
        if rid != str(expect_run_id).strip():
            return False
    return True
