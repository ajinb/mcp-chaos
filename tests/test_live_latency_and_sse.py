"""Live-mode latency is actually felt by the client, and SSE responses get the
same faults as plain JSON ones."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from mcp_chaos.faults import DropToolFault, FaultPlan, LatencyFault
from mcp_chaos.proxy import common
from mcp_chaos.proxy.common import ProxyEngine
from mcp_chaos.proxy.http import build_app
from mcp_chaos.proxy.stdio import _pump_server_to_client


def _call(rid, tool="get_metrics"):
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": tool, "arguments": {}}}


def _ok(rid):
    return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "ok"}]}}


# --------------------------------------------------------------------------- engine


def test_engine_returns_the_injected_delay():
    engine = ProxyEngine(FaultPlan(faults=[LatencyFault(added_ms=250)], seed=0))
    engine.on_request_message(_call(1))
    _msg, delay = engine.process_response(_ok(1))
    assert delay == pytest.approx(0.25)


def test_no_latency_records_but_does_not_delay():
    engine = ProxyEngine(FaultPlan(faults=[LatencyFault(added_ms=250)], seed=0),
                         apply_latency=False)
    engine.on_request_message(_call(1))
    _msg, delay = engine.process_response(_ok(1))
    assert delay == 0.0
    assert engine.metrics.summary_dict()  # still recorded


def test_injected_delay_is_capped(monkeypatch):
    monkeypatch.setattr(common, "MAX_INJECTED_DELAY_S", 1.5)
    engine = ProxyEngine(FaultPlan(faults=[LatencyFault(added_ms=9e9)], seed=0))
    engine.on_request_message(_call(1))
    assert engine.process_response(_ok(1))[1] == 1.5


def test_untracked_messages_are_never_delayed():
    engine = ProxyEngine(FaultPlan(faults=[LatencyFault(added_ms=250)], seed=0))
    assert engine.process_response({"jsonrpc": "2.0", "method": "notifications/progress"}) == (
        {"jsonrpc": "2.0", "method": "notifications/progress"}, 0.0)


# --------------------------------------------------------------------------- SSE


def test_sse_tools_call_result_is_faulted_and_framing_kept():
    engine = ProxyEngine(FaultPlan(faults=[DropToolFault(tools=["get_metrics"])], seed=0))
    engine.on_request_message(_call(7))
    progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"p": 1}}
    body = (
        f"event: message\nid: 1\ndata: {json.dumps(progress)}\n\n"
        f"event: message\nid: 2\ndata: {json.dumps(_ok(7))}\n\n"
    ).encode()
    out, delay = engine.process_sse(body)
    events = out.decode().split("\n\n")
    assert events[0] == f"event: message\nid: 1\ndata: {json.dumps(progress)}"
    assert events[1].startswith("event: message\nid: 2\ndata: ")
    faulted = json.loads(events[1].split("data: ", 1)[1])
    assert faulted["id"] == 7 and "error" in faulted
    assert delay == 0.0


def test_sse_multiline_data_and_crlf_are_handled():
    engine = ProxyEngine(FaultPlan(faults=[DropToolFault(tools=["get_metrics"])], seed=0))
    engine.on_request_message(_call(3))
    payload = json.dumps(_ok(3), indent=1).splitlines()
    body = ("\r\n".join(["event: message", *(f"data: {ln}" for ln in payload)]) + "\r\n\r\n").encode()
    out, _ = engine.process_sse(body)
    data = out.decode().split("data: ", 1)[1].strip()
    assert "error" in json.loads(data)


def test_sse_junk_passes_through():
    engine = ProxyEngine(FaultPlan(faults=[], seed=0))
    body = b": keep-alive\n\ndata: not json\n\n"
    assert engine.process_sse(body) == (body, 0.0)


# --------------------------------------------------------------------------- http


def _app(plan, handler, **kw):
    async def post(url, json=None, **_):
        return handler(json)

    @asynccontextmanager
    async def factory():
        client = AsyncMock()
        client.post = post
        yield client

    return build_app("http://upstream.invalid/mcp", plan, _http_client_factory=factory, **kw)


async def _post(app, payload):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        started = time.monotonic()
        r = await c.post("/mcp", json=payload)
        return r, time.monotonic() - started


async def test_http_proxy_holds_the_response_for_the_injected_latency():
    app = _app(FaultPlan(faults=[LatencyFault(added_ms=200)], seed=0),
               lambda m: httpx.Response(200, json=_ok(m["id"])))
    r, elapsed = await _post(app, _call(1))
    assert r.status_code == 200 and elapsed >= 0.19


async def test_http_proxy_no_latency_flag():
    app = _app(FaultPlan(faults=[LatencyFault(added_ms=500)], seed=0),
               lambda m: httpx.Response(200, json=_ok(m["id"])), apply_latency=False)
    _r, elapsed = await _post(app, _call(1))
    assert elapsed < 0.4


async def test_http_proxy_faults_sse_responses():
    def upstream(m):
        body = f"event: message\ndata: {json.dumps(_ok(m['id']))}\n\n"
        return httpx.Response(200, content=body.encode(),
                              headers={"content-type": "text/event-stream"})

    app = _app(FaultPlan(faults=[DropToolFault(tools=["get_metrics"])], seed=0), upstream)
    r, _ = await _post(app, _call(9))
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "error" in json.loads(r.text.split("data: ", 1)[1])


# --------------------------------------------------------------------------- stdio


class _Out:
    def __init__(self):
        self.lines: list[dict] = []

    def write(self, data: bytes):
        self.lines.append(json.loads(data))

    def flush(self):
        pass


async def test_stdio_delays_one_response_without_blocking_the_next():
    engine = ProxyEngine(FaultPlan(faults=[LatencyFault(added_ms=200)], seed=0))
    engine.on_request_message(_call(1))  # tracked: will be delayed
    reader = asyncio.StreamReader()
    reader.feed_data((json.dumps(_ok(1)) + "\n").encode())
    reader.feed_data((json.dumps({"jsonrpc": "2.0", "method": "notifications/x"}) + "\n").encode())
    reader.feed_eof()
    out = _Out()
    started = time.monotonic()
    await _pump_server_to_client(reader, out, engine)
    assert time.monotonic() - started >= 0.19  # waited for the delayed write
    assert [m.get("id") for m in out.lines] == [None, 1]  # the notification was not held back
