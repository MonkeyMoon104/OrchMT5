"""Pooled sync MCP gateway for MetaTrader / MetaEditor HTTP endpoints (v1.7.3)."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Optional

import httpx

from orchestrator import __version__
from orchestrator.circuit import FLEET_CIRCUIT
from orchestrator.mcp_bridge import McpBridgeError, _parse_tool_result

try:
    from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

    def _with_retry(fn):
        return retry(
            reraise=True,
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=0.2, min=0.2, max=2.0),
            retry=retry_if_exception_type(McpBridgeError),
        )(fn)

except Exception:  # pragma: no cover
    def _with_retry(fn):  # type: ignore
        return fn

_POOL_LOCK = threading.Lock()
_BRIDGES: dict[tuple[str, str], "PooledMcpBridge"] = {}


def _parse_sse_or_json(text: str, status_code: int) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        raise McpBridgeError(f"empty_http_{status_code}")
    if raw.startswith("event:") or "\ndata:" in raw or raw.startswith("data:"):
        payloads: list[str] = []
        for line in raw.splitlines():
            if line.startswith("data:"):
                payloads.append(line[5:].lstrip())
        if not payloads:
            raise McpBridgeError(f"sse_no_data_http_{status_code}", detail=raw[:500])
        raw = payloads[-1]
    try:
        data = json.loads(raw)
    except Exception as exc:
        raise McpBridgeError(f"invalid_json_http_{status_code}", detail=raw[:500]) from exc
    if not isinstance(data, dict):
        raise McpBridgeError("non_object_response", detail=data)
    return data


class PooledMcpBridge:
    """Long-lived httpx client + MCP session per (url, token)."""

    def __init__(
        self,
        url: str,
        token: str = "",
        *,
        timeout_sec: float = 30.0,
        client_name: str = "orchmt5",
        terminal_id: str = "",
    ) -> None:
        self.url = (url or "").rstrip("/")
        self.token = (token or "").strip()
        self.timeout_sec = float(timeout_sec)
        self.client_name = client_name
        self.terminal_id = terminal_id or self.url
        self._session_id: str = ""
        self._req_id = 0
        self._lock = threading.RLock()
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_sec),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            headers=self._base_headers(),
        )

    def _base_headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-06-18",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _headers(self) -> dict[str, str]:
        h = dict(self._base_headers())
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _post_once(self, payload: dict[str, Any], *, timeout: Optional[float] = None) -> tuple[dict[str, Any], httpx.Response]:
        r = self._client.post(
            self.url,
            json=payload,
            headers=self._headers(),
            timeout=timeout or self.timeout_sec,
        )
        sid = r.headers.get("Mcp-Session-Id") or r.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        if r.status_code >= 400:
            raise McpBridgeError(f"http_{r.status_code}", detail=r.text[:500])
        ctype = (r.headers.get("content-type") or "").lower()
        text = r.text
        if "text/event-stream" in ctype or text.lstrip().startswith(("event:", "data:")):
            data = _parse_sse_or_json(text, r.status_code)
        else:
            try:
                data = r.json()
            except Exception:
                data = _parse_sse_or_json(text, r.status_code)
        if not isinstance(data, dict):
            raise McpBridgeError("non_object_response", detail=data)
        return data, r

    def _post(self, payload: dict[str, Any], *, timeout: Optional[float] = None) -> tuple[dict[str, Any], httpx.Response]:
        return _with_retry(self._post_once)(payload, timeout=timeout)

    def ensure_session(self) -> str:
        with self._lock:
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
            try:
                from orchestrator.metrics import BRIDGE_INIT

                BRIDGE_INIT.inc()
            except Exception:
                pass
            return self._session_id

    def call_tool(
        self,
        name: str,
        arguments: Optional[dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        with self._lock:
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

    def reset_session(self) -> None:
        """Drop MCP session id so the next call re-runs initialize."""
        with self._lock:
            self._session_id = ""

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


def get_bridge(
    url: str,
    token: str = "",
    *,
    timeout_sec: float = 30.0,
    terminal_id: str = "",
) -> PooledMcpBridge:
    key = ((url or "").rstrip("/"), (token or "").strip())
    with _POOL_LOCK:
        br = _BRIDGES.get(key)
        if br is None:
            br = PooledMcpBridge(
                url,
                token,
                timeout_sec=timeout_sec,
                terminal_id=terminal_id,
            )
            _BRIDGES[key] = br
        return br


def drop_bridge(url: str, token: str = "") -> bool:
    """Close and remove one pooled bridge (url, token)."""
    key = ((url or "").rstrip("/"), (token or "").strip())
    with _POOL_LOCK:
        br = _BRIDGES.pop(key, None)
    if br is None:
        return False
    try:
        br.close()
    except Exception:
        pass
    return True


def drop_bridges_for_urls(*urls: str) -> int:
    """Close/remove every pooled bridge whose URL matches any of the given endpoints."""
    targets = {(u or "").rstrip("/") for u in urls if (u or "").strip()}
    if not targets:
        return 0
    dropped = 0
    with _POOL_LOCK:
        keys = [k for k in list(_BRIDGES.keys()) if k[0] in targets]
        for key in keys:
            br = _BRIDGES.pop(key, None)
            if br is None:
                continue
            try:
                br.close()
            except Exception:
                pass
            dropped += 1
    return dropped


def pool_size() -> int:
    with _POOL_LOCK:
        return len(_BRIDGES)


def _stale_session_error(exc: McpBridgeError) -> bool:
    err = str(exc)
    return (
        err.startswith("http_404")
        or err.startswith("http_401")
        or err.startswith("http_410")
        or "missing_session" in err
        or err.startswith("initialize_failed")
    )


def call_terminal_tool(
    url: str,
    token: str,
    tool: str,
    arguments: Optional[dict[str, Any]] = None,
    *,
    timeout_sec: float = 30.0,
    terminal_id: str = "",
) -> dict[str, Any]:
    """Drop-in replacement for mcp_bridge.call_terminal_tool with pooling + SSE + retry.

    v1.7.3: on stale MCP session (http_404/401 after terminal restart), drop the pooled
    bridge and retry tools/call once with a fresh initialize — avoids orch HTTP restart.
    """
    tid = terminal_id or url
    if FLEET_CIRCUIT.is_open(tid):
        return {
            "ok": False,
            "is_error": True,
            "error": "circuit_open",
            "terminal_id": tid,
            "tool": tool,
            "circuit": FLEET_CIRCUIT.snapshot(),
        }
    t0 = time.perf_counter()
    retried = False
    last_exc: Optional[McpBridgeError] = None
    for attempt in range(2):
        bridge = get_bridge(url, token, timeout_sec=timeout_sec, terminal_id=tid)
        try:
            res = bridge.call_tool(tool, arguments or {}, timeout=timeout_sec)
            res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            res["session_id"] = bridge._session_id
            res["pooled"] = True
            if retried:
                res["bridge_reinit"] = True
            FLEET_CIRCUIT.record_success(tid)
            try:
                from orchestrator.metrics import observe_mcp

                observe_mcp(tid, tool, bool(res.get("ok", True)))
            except Exception:
                pass
            return res
        except McpBridgeError as exc:
            last_exc = exc
            if attempt == 0 and _stale_session_error(exc):
                drop_bridge(url, token)
                retried = True
                continue
            break
    assert last_exc is not None
    FLEET_CIRCUIT.record_failure(tid)
    try:
        from orchestrator.metrics import observe_mcp

        observe_mcp(tid, tool, False)
    except Exception:
        pass
    return {
        "ok": False,
        "is_error": True,
        "error": str(last_exc),
        "detail": last_exc.detail,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "tool": tool,
        "pooled": True,
        "bridge_reinit": retried,
        "circuit_open": FLEET_CIRCUIT.is_open(tid),
    }
