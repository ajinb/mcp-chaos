"""Transport-independent proxy engine: maps JSON-RPC tools/call traffic onto the
core ToolCall/ToolResult vocabulary, applies the interceptor, records metrics,
and rewrites the JSON-RPC response to reflect injected faults.

``process_response`` also returns how long the transport should hold the
response back, so an injected latency is felt by the client, not just
recorded in metrics. ``process_sse`` applies the same to every JSON-RPC
message inside a ``text/event-stream`` body.
"""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from typing import Any

from ..interceptor import Interceptor
from ..metrics import MetricsCollector
from ..types import CallRecord, FaultTag, ToolCall, ToolResult

#: Upper bound on tools/call requests awaiting a response. A request whose
#: response never arrives (client gave up, server crashed) used to stay in the
#: map forever; past this many, the oldest are forgotten.
MAX_PENDING = 10_000

#: Ceiling on one injected delay, so a typo in a plan (added_ms: 9e9) cannot
#: wedge a live session.
MAX_INJECTED_DELAY_S = 120.0

_SSE_EVENT_SPLIT = re.compile(r"(\r\n\r\n|\n\n|\r\r)")


class ProxyEngine:
    def __init__(self, plan, strict: bool = False, max_pending: int = MAX_PENDING,
                 apply_latency: bool = True):
        self.ix = Interceptor(plan)
        self.metrics = MetricsCollector()
        self.strict = strict
        self.max_pending = max_pending
        #: When False, latency faults are recorded in metrics but not slept
        #: (the v0.1 behaviour; `--no-latency` on the CLI).
        self.apply_latency = apply_latency
        self._pending: OrderedDict[Any, ToolCall] = OrderedDict()  # JSON-RPC id -> ToolCall
        self._task_seq = 0

    def _next_task_id(self) -> str:
        self._task_seq += 1
        return f"live-{self._task_seq}"

    def forget(self, msg: Any) -> None:
        """Drop tracking for a request whose response will never be processed."""
        if isinstance(msg, dict):
            self._pending.pop(msg.get("id"), None)

    def on_request_message(self, msg: Any) -> Any:
        if not isinstance(msg, dict):
            return msg  # batches and non-object JSON pass through untouched
        try:
            if msg.get("method") == "tools/call":
                params = msg.get("params", {})
                call = ToolCall(
                    tool=params.get("name", ""),
                    arguments=params.get("arguments", {}) or {},
                    call_id=str(msg.get("id")),
                    task_id=self._next_task_id(),
                    deadline_ms=1000.0,
                )
                self._pending[msg.get("id")] = self.ix.on_request(call)
                self._pending.move_to_end(msg.get("id"))
                while len(self._pending) > self.max_pending:
                    self._pending.popitem(last=False)
        except Exception:
            if self.strict:
                raise
        return msg

    def on_response_message(self, msg: Any) -> Any:
        return self.process_response(msg)[0]

    def process_response(self, msg: Any) -> tuple[Any, float]:
        """Apply faults to one server message.

        Returns ``(message to forward, seconds to delay it)``. The delay is the
        injected latency, zero when none was injected or ``apply_latency`` is off.
        """
        if not isinstance(msg, dict):
            # A JSON array or scalar from the server used to raise AttributeError
            # here, which escaped the stdio pump and killed the proxy.
            return msg, 0.0
        rid = msg.get("id")
        call = self._pending.pop(rid, None)
        if call is None:
            return msg, 0.0  # not a tools/call response we are tracking
        try:
            base = ToolResult(content=msg.get("result"), latency_ms=0.0)
            faulted = self.ix.on_response(call, base)
            self.metrics.record_call(CallRecord(call=call, result=faulted))
            self.metrics.record_task(call.task_id, success=faulted.injected == FaultTag.NONE)
            delay = 0.0
            if self.apply_latency and faulted.latency_ms > base.latency_ms:
                delay = min((faulted.latency_ms - base.latency_ms) / 1000.0, MAX_INJECTED_DELAY_S)
            return self._rewrite(msg, faulted), delay
        except Exception:
            if self.strict:
                raise
            return msg, 0.0  # fail safe: forward original

    def process_sse(self, body: bytes) -> tuple[bytes, float]:
        """Apply faults to each JSON-RPC message in a ``text/event-stream`` body.

        Events are rewritten in place: ``event:``/``id:``/``retry:`` lines and
        comments are kept, the ``data:`` payload is replaced with the faulted
        message. Returns ``(body, seconds to delay)``; the delay is the largest
        latency injected into any event. Anything unparseable passes through.
        """
        text = body.decode("utf-8", errors="surrogateescape")
        parts = _SSE_EVENT_SPLIT.split(text)
        delay = 0.0
        out: list[str] = []
        for i, part in enumerate(parts):
            if i % 2 == 1:  # a captured separator
                out.append(part)
                continue
            new_part, event_delay = self._process_sse_event(part)
            delay = max(delay, event_delay)
            out.append(new_part)
        return "".join(out).encode("utf-8", errors="surrogateescape"), delay

    def _process_sse_event(self, event: str) -> tuple[str, float]:
        lines = event.splitlines()
        data = [ln[5:].removeprefix(" ") for ln in lines if ln.startswith("data:")]
        if not data:
            return event, 0.0
        try:
            msg = json.loads("\n".join(data))
        except json.JSONDecodeError:
            return event, 0.0
        new_msg, delay = self.process_response(msg)
        if new_msg is msg:
            return event, delay
        others = [ln for ln in lines if not ln.startswith("data:")]
        return "\n".join([*others, f"data: {json.dumps(new_msg)}"]), delay

    @staticmethod
    def _rewrite(msg: dict, result: ToolResult) -> dict:
        if result.error is not None:
            return {"jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32000, "message": result.error}}
        if not result.schema_ok or not result.usable:
            # Mark degraded results so downstream sees reduced fidelity.
            out = dict(msg)
            out.setdefault("_mcp_chaos", {})
            out["_mcp_chaos"] = {"injected": result.injected.value}
            return out
        return msg
