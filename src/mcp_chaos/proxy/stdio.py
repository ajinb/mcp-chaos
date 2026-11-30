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


def _rewrite(line: bytes, transform) -> bytes:
    """Apply `transform` to a JSON-RPC line; anything unparseable passes through verbatim."""
    try:
        return (json.dumps(transform(json.loads(line))) + "\n").encode()
    except (json.JSONDecodeError, ValueError):
        return line


async def _pump_server_to_client(reader: asyncio.StreamReader, out, engine: ProxyEngine) -> None:
    while not reader.at_eof():
        line = await reader.readline()
        if not line:
            break
        out.write(_rewrite(line, engine.on_response_message))
        out.flush()


async def run_stdio_proxy(server_cmd: list[str], plan, strict: bool = False) -> int:
    """Wrap `server_cmd`, proxying this process's stdin/stdout through it."""
    if not server_cmd:
        raise SystemExit("mcp-chaos proxy stdio: give the server command after `--`")
    engine = ProxyEngine(plan, strict=strict)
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
