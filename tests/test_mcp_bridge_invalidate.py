# -*- coding: utf-8 -*-
"""v1.7.3: pooled MCP bridge drop/reinit helpers."""
from __future__ import annotations

from orchestrator import mcp_gateway as gw


def test_drop_bridge_removes_pooled_entry() -> None:
    url = "http://127.0.0.1:39999/mcp"
    token = "t"
    br = gw.get_bridge(url, token, terminal_id="unit-test")
    assert gw.pool_size() >= 1
    assert br is gw.get_bridge(url, token, terminal_id="unit-test")
    assert gw.drop_bridge(url, token) is True
    assert gw.drop_bridge(url, token) is False
    br2 = gw.get_bridge(url, token, terminal_id="unit-test")
    assert br2 is not br
    gw.drop_bridge(url, token)


def test_drop_bridges_for_urls_multi() -> None:
    u1 = "http://127.0.0.1:39991/mcp"
    u2 = "http://127.0.0.1:39992/mcp"
    gw.get_bridge(u1, "", terminal_id="a")
    gw.get_bridge(u2, "tok", terminal_id="b")
    n = gw.drop_bridges_for_urls(u1, u2, "")
    assert n == 2
    assert gw.drop_bridges_for_urls(u1) == 0


def test_reset_session_clears_id() -> None:
    url = "http://127.0.0.1:39993/mcp"
    br = gw.get_bridge(url, "", terminal_id="c")
    br._session_id = "dead-session"
    br.reset_session()
    assert br._session_id == ""
    gw.drop_bridge(url, "")


def test_stale_session_error_classifier() -> None:
    from orchestrator.mcp_bridge import McpBridgeError

    assert gw._stale_session_error(McpBridgeError("http_404"))
    assert gw._stale_session_error(McpBridgeError("http_401"))
    assert gw._stale_session_error(McpBridgeError("missing_session_id"))
    assert not gw._stale_session_error(McpBridgeError("rpc_error:foo"))
