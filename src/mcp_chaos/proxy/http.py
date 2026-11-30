"""HTTP transport proxy: a FastAPI app that forwards JSON-RPC to an upstream MCP
HTTP endpoint, applying faults via ProxyEngine on the request and response.
"""

from __future__ import annotations

import asyncio
import json

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .common import ProxyEngine

#: Request headers forwarded upstream. Without Authorization an authenticated
#: server cannot be fronted at all, and without Mcp-Session-Id a Streamable
#: HTTP server rejects every request after `initialize`.
_FORWARD_REQUEST_HEADERS = ("authorization", "mcp-session-id", "mcp-protocol-version",
                            "accept", "last-event-id")
#: Response headers relayed back to the client (the session id is minted on
#: the initialize response).
_FORWARD_RESPONSE_HEADERS = ("mcp-session-id", "www-authenticate", "retry-after")


def _rpc_error(rid, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}},
                        status_code=status)


def build_app(upstream: str, plan, strict: bool = False,
              _http_client_factory=None, apply_latency: bool = True) -> FastAPI:
    """Build the FastAPI proxy app.

    Args:
        upstream: URL of the upstream MCP HTTP endpoint.
        plan: FaultPlan to apply.
        strict: Raise on internal errors instead of failing safe.
        apply_latency: Hold responses back by the injected latency (default).
            False records latency faults in metrics without sleeping.
        _http_client_factory: Optional callable returning an async context manager
            that behaves like ``httpx.AsyncClient(timeout=30)``. Used in tests to
            inject a fake HTTP client without patching the global class.
    """
    app = FastAPI(title="mcp-chaos http proxy")
    engine = ProxyEngine(plan, strict=strict, apply_latency=apply_latency)
    _make_client = _http_client_factory or (lambda: httpx.AsyncClient(timeout=30))

    @app.post("/mcp")
    async def proxy(request: Request) -> Response:
        try:
            msg = json.loads(await request.body())
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Was an unhandled 500. JSON-RPC defines a parse error for this.
            return _rpc_error(None, -32700, "mcp-chaos: request body is not valid JSON", 400)
        msg = engine.on_request_message(msg)
        rid = msg.get("id") if isinstance(msg, dict) else None
        headers = {k: v for k, v in request.headers.items() if k.lower() in _FORWARD_REQUEST_HEADERS}
        try:
            async with _make_client() as client:
                upstream_resp = await client.post(upstream, json=msg, headers=headers)
            relay = {k: v for k, v in upstream_resp.headers.items()
                     if k.lower() in _FORWARD_RESPONSE_HEADERS}
            ctype = upstream_resp.headers.get("content-type", "")
            if upstream_resp.content and ctype.startswith("text/event-stream"):
                # Streamable HTTP may answer a tools/call as SSE. The body is
                # buffered, faulted event by event, then relayed.
                body, delay = engine.process_sse(upstream_resp.content)
                engine.forget(msg)  # no-op when the stream carried the response
                if delay:
                    await asyncio.sleep(delay)
                return Response(content=body, status_code=upstream_resp.status_code,
                                media_type=ctype, headers=relay)
            if not upstream_resp.content or not ctype.startswith("application/json"):
                # 202 for notifications, or another body type: nothing to
                # fault-inject on, so relay it as-is.
                engine.forget(msg)
                return Response(content=upstream_resp.content,
                                status_code=upstream_resp.status_code,
                                media_type=ctype or None, headers=relay)
            out, delay = engine.process_response(upstream_resp.json())
            if delay:
                await asyncio.sleep(delay)
            return JSONResponse(out, status_code=upstream_resp.status_code, headers=relay)
        except Exception:
            engine.forget(msg)
            if engine.strict:
                raise
            return _rpc_error(rid, -32603, "mcp-chaos: upstream error (fail-safe)")

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> dict:
        return engine.metrics.summary_dict()

    return app
