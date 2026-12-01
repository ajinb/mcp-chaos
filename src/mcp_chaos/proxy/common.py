"""Transport-independent proxy engine: maps JSON-RPC tools/call traffic onto the
core ToolCall/ToolResult vocabulary, applies the interceptor, records metrics,
and rewrites the JSON-RPC response to reflect injected faults.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from ..interceptor import Interceptor
from ..metrics import MetricsCollector
from ..types import CallRecord, FaultTag, ToolCall, ToolResult

#: Upper bound on tools/call requests awaiting a response. A request whose
#: response never arrives (client gave up, server crashed) used to stay in the
#: map forever; past this many, the oldest are forgotten.
MAX_PENDING = 10_000


class ProxyEngine:
    def __init__(self, plan, strict: bool = False, max_pending: int = MAX_PENDING):
        self.ix = Interceptor(plan)
        self.metrics = MetricsCollector()
        self.strict = strict
        self.max_pending = max_pending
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
        if not isinstance(msg, dict):
            # A JSON array or scalar from the server used to raise AttributeError
            # here, which escaped the stdio pump and killed the proxy.
            return msg
        rid = msg.get("id")
        call = self._pending.pop(rid, None)
        if call is None:
            return msg  # not a tools/call response we are tracking
        try:
            base = ToolResult(content=msg.get("result"), latency_ms=0.0)
            faulted = self.ix.on_response(call, base)
            self.metrics.record_call(CallRecord(call=call, result=faulted))
            self.metrics.record_task(call.task_id, success=faulted.injected == FaultTag.NONE)
            return self._rewrite(msg, faulted)
        except Exception:
            if self.strict:
                raise
            return msg  # fail safe: forward original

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
