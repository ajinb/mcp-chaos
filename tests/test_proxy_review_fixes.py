"""Regression tests for the 2026-11 review of the live proxies."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from mcp_chaos.faults import FaultPlan
from mcp_chaos.proxy.common import ProxyEngine
from mcp_chaos.proxy.http import build_app

CALL = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "get_metrics", "arguments": {}}}

# --------------------------------------------------------------------------- engine


def test_engine_passes_non_object_messages_through():
    engine = ProxyEngine(FaultPlan(faults=[], seed=0))
    assert engine.on_request_message([CALL]) == [CALL]
    assert engine.on_response_message([1, 2]) == [1, 2]
    assert engine.on_response_message("junk") == "junk"


def test_engine_pending_map_is_bounded():
    engine = ProxyEngine(FaultPlan(faults=[], seed=0), max_pending=5)
    for i in range(50):
        engine.on_request_message({**CALL, "id": i})
    assert len(engine._pending) == 5
    assert list(engine._pending) == [45, 46, 47, 48, 49]


# --------------------------------------------------------------------------- http


def _app(handler):
    calls = []

    async def post(url, json=None, headers=None, **kw):
        calls.append({"json": json, "headers": headers or {}})
        return handler(json)

    @asynccontextmanager
    async def factory():
        client = AsyncMock()
        client.post = post
        yield client

    app = build_app("http://upstream.invalid/mcp", FaultPlan(faults=[], seed=0),
                    _http_client_factory=factory)
    return app, calls


async def _post(app, **kw):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return await c.post("/mcp", **kw)


async def test_invalid_json_is_a_parse_error_not_a_500():
    app, calls = _app(lambda m: httpx.Response(200, json={}))
    r = await _post(app, content=b"{not json", headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == -32700
    assert calls == []


async def test_auth_and_session_headers_are_forwarded_and_session_id_relayed():
    def upstream(msg):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {}},
                              headers={"Mcp-Session-Id": "sess-123"})

    app, calls = _app(upstream)
    r = await _post(app, json=CALL, headers={"Authorization": "Bearer t0k",
                                             "Mcp-Session-Id": "sess-123",
                                             "MCP-Protocol-Version": "2026-07-28",
                                             "Cookie": "not-forwarded=1"})
    sent = {k.lower(): v for k, v in calls[0]["headers"].items()}
    assert sent["authorization"] == "Bearer t0k"
    assert sent["mcp-session-id"] == "sess-123"
    assert sent["mcp-protocol-version"] == "2026-07-28"
    assert "cookie" not in sent
    assert r.headers["mcp-session-id"] == "sess-123"


async def test_notification_202_is_relayed_without_a_body():
    app, _ = _app(lambda m: httpx.Response(202))
    r = await _post(app, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r.status_code == 202
    assert r.content == b""


async def test_sse_response_is_relayed_untouched():
    body = b'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{}}\n\n'
    app, _ = _app(lambda m: httpx.Response(200, content=body,
                                           headers={"content-type": "text/event-stream"}))
    r = await _post(app, json=CALL)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.content == body


async def test_upstream_failure_forgets_the_pending_call():
    @asynccontextmanager
    async def factory():
        client = AsyncMock()
        client.post = AsyncMock(side_effect=RuntimeError("down"))
        yield client

    app = build_app("http://upstream.invalid/mcp", FaultPlan(faults=[], seed=0),
                    _http_client_factory=factory)
    # Reach the engine through the route's closure for an exact count.
    route = next(r for r in app.routes if getattr(r, "path", "") == "/mcp")
    engine = next(c.cell_contents for c in route.endpoint.__closure__
                  if isinstance(c.cell_contents, ProxyEngine))
    r = await _post(app, json=CALL)
    assert r.json()["error"]["code"] == -32603
    assert engine._pending == {}


# --------------------------------------------------------------------------- stdio, end to end

ECHO_SERVER = (
    "import sys\n"
    "for line in sys.stdin:\n"
    "    sys.stdout.write(line); sys.stdout.flush()\n"
)


def test_stdio_proxy_relays_lines_over_64k_and_exits_on_client_eof():
    big = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text",
                                                               "text": "x" * 200_000}]}}
    proc = subprocess.run(
        [sys.executable, "-m", "mcp_chaos.cli", "proxy", "stdio", "--",
         sys.executable, "-c", ECHO_SERVER],
        check=False,
        input=(json.dumps(big) + "\n").encode(),
        capture_output=True,
        timeout=30,  # the EOF bug made this hang forever
    )
    assert proc.returncode == 0, proc.stderr.decode()[-2000:]
    out = json.loads(proc.stdout.decode().strip())
    assert len(out["result"]["content"][0]["text"]) == 200_000


def test_stdio_proxy_without_a_command_is_a_clear_error():
    proc = subprocess.run([sys.executable, "-m", "mcp_chaos.cli", "proxy", "stdio"],
                          capture_output=True, timeout=30, input=b"", check=False)
    assert proc.returncode != 0
    assert b"server command" in proc.stderr


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__])
