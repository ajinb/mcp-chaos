"""stdio transport proxy: spawn the real MCP server as a subprocess and sit on
its newline-delimited JSON-RPC stream, applying faults via ProxyEngine.
"""

from __future__ import annotations

import asyncio
import json
import sys

from .common import ProxyEngine

#: Max bytes in one JSON-RPC line. asyncio's default StreamReader limit is
#: 64 KiB; one larger tool result (a file, a log dump) raised
#: LimitOverrunError in readline() and took the whole proxy down.
LINE_LIMIT = 16 * 1024 * 1024


async def _pump_client_to_server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                                 engine: ProxyEngine) -> None:
    while not reader.at_eof():
        line = await reader.readline()
        if not line:
            break
        try:
            msg = json.loads(line)
            msg = engine.on_request_message(msg)
            line = (json.dumps(msg) + "\n").encode()
        except (json.JSONDecodeError, ValueError):
            pass  # forward non-JSON / unparseable lines verbatim
        writer.write(line)
        await writer.drain()
    # Propagate the client's EOF. Without this the server never sees stdin
    # close, never exits, and the proxy hangs on shutdown.
    if writer.can_write_eof():
        writer.write_eof()
    writer.close()


def _rewrite(line: bytes, engine: ProxyEngine) -> tuple[bytes, float]:
    """Fault one JSON-RPC line. Returns (line to forward, seconds to delay it).

    Anything unparseable passes through verbatim with no delay.
    """
    try:
        msg, delay = engine.process_response(json.loads(line))
        return (json.dumps(msg) + "\n").encode(), delay
    except (json.JSONDecodeError, ValueError):
        return line, 0.0


async def _pump_server_to_client(reader: asyncio.StreamReader, out, engine: ProxyEngine) -> None:
    delayed: set[asyncio.Task] = set()

    async def write_later(data: bytes, delay: float) -> None:
        await asyncio.sleep(delay)
        out.write(data)
        out.flush()

    while not reader.at_eof():
        line = await reader.readline()
        if not line:
            break
        data, delay = _rewrite(line, engine)
        if delay > 0:
            # Delay this response only. Sleeping inline would hold back every
            # later message (head-of-line blocking), which is not what a slow
            # tool looks like; JSON-RPC responses are matched by id, so the
            # client copes with them arriving out of order.
            task = asyncio.create_task(write_later(data, delay))
            delayed.add(task)
            task.add_done_callback(delayed.discard)
        else:
            out.write(data)
            out.flush()
    if delayed:
        await asyncio.gather(*delayed)


async def run_stdio_proxy(server_cmd: list[str], plan, strict: bool = False,
                          apply_latency: bool = True) -> int:
    """Wrap `server_cmd`, proxying this process's stdin/stdout through it."""
    if not server_cmd:
        raise SystemExit("mcp-chaos proxy stdio: give the server command after `--`")
    engine = ProxyEngine(plan, strict=strict, apply_latency=apply_latency)
    proc = await asyncio.create_subprocess_exec(
        *server_cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        limit=LINE_LIMIT,
    )

    loop = asyncio.get_running_loop()
    client_reader = asyncio.StreamReader(limit=LINE_LIMIT)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(client_reader), sys.stdin)

    await asyncio.gather(
        _pump_client_to_server(client_reader, proc.stdin, engine),
        _pump_server_to_client(proc.stdout, sys.stdout.buffer, engine),
    )
    return await proc.wait()
