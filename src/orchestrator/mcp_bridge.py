# -*- coding: utf-8 -*-
"""Thin JSON-RPC MCP client for MetaTrader / MetaEditor HTTP endpoints."""
from __future__ import annotations

import json
import time
from typing import Any, Optional

import httpx

from orchestrator import __version__


class McpBridgeError(RuntimeError):
    def __init__(self, message: str, *, detail: Any = None) -> None:
        super().__init__(message)
        self.detail = detail


class McpBridge:
    """Session-scoped MCP client (initialize → tools/call)."""

    def __init__(
        self,
        url: str,
        token: str = "",
        *,
        timeout_sec: float = 30.0,
        client_name: str = "orchmt5",
    ) -> None:
        self.url = (url or "").rstrip("/")
        self.token = (token or "").strip()
        self.timeout_sec = float(timeout_sec)
        self.client_name = client_name
        self._session_id: str = ""
        self._req_id = 0

    def _headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-06-18",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _post(self, payload: dict[str, Any], *, timeout: Optional[float] = None) -> tuple[dict[str, Any], httpx.Response]:
        with httpx.Client(timeout=timeout or self.timeout_sec, headers=self._headers()) as client:
            r = client.post(self.url, json=payload)
        sid = r.headers.get("Mcp-Session-Id") or r.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        try:
            data = r.json()
        except Exception as exc:
            raise McpBridgeError(f"invalid_json_http_{r.status_code}", detail=r.text[:500]) from exc
        if not isinstance(data, dict):
            raise McpBridgeError("non_object_response", detail=data)
        return data, r

    def ensure_session(self) -> str:
        if self._session_id:
            return self._session_id
        data, _ = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": self.client_name, "version": __version__},
                },
            }
        )
        if "error" in data:
            raise McpBridgeError("initialize_failed", detail=data["error"])

        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            pass
        if not self._session_id:
            raise McpBridgeError("missing_session_id", detail=data)
        return self._session_id

    def call_tool(self, name: str, arguments: Optional[dict[str, Any]] = None, *, timeout: Optional[float] = None) -> dict[str, Any]:
        self.ensure_session()
        data, raw = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            },
            timeout=timeout,
        )
        if "error" in data:
            raise McpBridgeError(f"rpc_error:{name}", detail=data["error"])
        result = data.get("result")
        if not isinstance(result, dict):
            raise McpBridgeError(f"bad_result:{name}", detail=result)
        parsed = _parse_tool_result(result)
        parsed["_http_status"] = raw.status_code
        parsed["_tool"] = name
        return parsed


def _parse_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": not bool(result.get("isError")),
        "is_error": bool(result.get("isError")),
        "raw": result,
    }
    content = result.get("content")
    texts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(str(item.get("text") or ""))
    text = "\n".join(texts).strip()
    out["text"] = text
    if text:

        try:
            loaded = json.loads(text)
            out["data"] = loaded
        except Exception:

            out["data"] = None

            if text.startswith("{") and "tester_status" in text:
                try:

                    pass
                except Exception:
                    pass
    else:
        out["data"] = result.get("structuredContent") or result.get("structured_content")

    data = out.get("data")
    if isinstance(data, dict):
        # Flatten body fields, but never let the isError-only heuristic mask a
        # nested {"ok": false} from the terminal tool payload (v1.6.20).
        body_ok = data["ok"] if "ok" in data else None
        body_err = data.get("is_error")
        if body_err is None and "isError" in data:
            body_err = data.get("isError")
        out.update({k: v for k, v in data.items() if k not in out})
        if body_ok is not None:
            out["ok"] = bool(body_ok) and not bool(result.get("isError"))
        if body_err is not None:
            out["is_error"] = bool(body_err) or bool(result.get("isError"))
            if out["is_error"]:
                out["ok"] = False
    return out


def call_terminal_tool(
    url: str,
    token: str,
    tool: str,
    arguments: Optional[dict[str, Any]] = None,
    *,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    bridge = McpBridge(url, token, timeout_sec=timeout_sec)
    t0 = time.perf_counter()
    try:
        res = bridge.call_tool(tool, arguments or {}, timeout=timeout_sec)
        res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        res["session_id"] = bridge._session_id
        return res
    except McpBridgeError as exc:
        return {
            "ok": False,
            "is_error": True,
            "error": str(exc),
            "detail": exc.detail,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "tool": tool,
        }
