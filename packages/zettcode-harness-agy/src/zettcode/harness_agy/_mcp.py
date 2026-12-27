"""Turn-gated stdio MCP bridge for one persistent AGY process and session.

MCP has no turn identity. The adapter must give this descriptor to only one ACP
process/session, arm just before each prompt, disarm immediately when a turn
settles, and permanently revoke before tearing down or using another process.
This is not isolation from malicious code running as the same user (which could,
for example, inspect the shim's command line).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from types import TracebackType

from zettcode.harness import Tool, ToolResult

_FRAME_LIMIT = 256 * 1024  # Includes the newline.
_CALL_LIMIT = 128
_AUTH_TIMEOUT = 2.0
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_CAPABILITY_BYTES = 32

# No imports from the checkout or installed packages. Relay bytes in both directions;
# the parent owns framing, MCP, and the tool closures. os.read avoids leaving a daemon
# thread holding a Python buffered-stdin lock when the socket closes first.
_SHIM = """\
import os
import socket
import sys
import threading


def forward(sock):
    try:
        while chunk := os.read(0, 16384):
            sock.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(sys.argv[1])
        sock.sendall(bytes.fromhex(sys.argv[2]))
        threading.Thread(target=forward, args=(sock,), daemon=True).start()
        while chunk := sock.recv(16384):
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
except OSError:
    sys.exit(1)
"""


def _error(ident: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def _encode(message: dict[str, object]) -> bytes:
    return (json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n").encode()


def _reject_constant(value: str) -> object:
    raise ValueError(f"Invalid JSON constant: {value}")


class McpBridge:
    """Expose only the supplied tools, over one authenticated stdio connection."""

    def __init__(self, tools: tuple[Tool, ...]) -> None:
        self._tools = {tool.name: tool for tool in tools}
        if len(self._tools) != len(tools):
            raise ValueError("Duplicate MCP tool names")
        self._name = f"zettcode-{secrets.token_hex(8)}"
        self._capability = secrets.token_bytes(_CAPABILITY_BYTES)
        self._digest = hashlib.sha256(self._capability).digest()
        self._directory: tempfile.TemporaryDirectory[str] | None = None
        self._listener: asyncio.AbstractServer | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._peer: asyncio.Task[None] | None = None
        self._tool_task: asyncio.Task[ToolResult] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._claimed = False
        self._initialized = False
        self._armed = False
        self._closed = False
        self._calls = 0

    @property
    def alive(self) -> bool:
        """Whether the bridge is still open and its peer connection has not exited."""
        return not self._closed and (self._peer is None or not self._peer.done())

    @property
    def busy(self) -> bool:
        """Whether a host tool closure is currently executing."""
        return self._tool_task is not None and not self._tool_task.done()

    def is_active_message_tool(self, name: str) -> bool:
        """Recognize send_message on this turn's own authenticated bridge, never an external MCP server."""
        return (
            self._armed
            and not self._closed
            and "send_message" in self._tools
            and name == f"mcp_{self._name}_send_message"
        )

    @property
    def server(self) -> dict[str, object]:
        """ACP stdio descriptor for session/new or session/resume. Do not log it."""
        if self._directory is None or self._listener is None or self._closed:
            raise RuntimeError("MCP bridge is not open")
        return {
            "name": self._name,
            "command": "/usr/bin/env",
            "args": [
                "-i",
                os.path.abspath(sys.executable),
                "-I",
                "-S",
                "-c",
                _SHIM,
                str(Path(self._directory.name) / "mcp.sock"),
                self._capability.hex(),
            ],
            "env": [],
        }

    async def __aenter__(self) -> McpBridge:
        if self._directory is not None or self._closed:
            raise RuntimeError("MCP bridge is single-use")
        if os.name != "posix" or not sys.executable or not os.access("/usr/bin/env", os.X_OK):
            raise OSError("AGY MCP requires POSIX, an executable Python and /usr/bin/env")
        # Use a short local path even when TMPDIR exceeds the AF_UNIX path limit.
        # TemporaryDirectory creates the directory with mode 0700 before binding.
        self._directory = tempfile.TemporaryDirectory(prefix="zc-agy-", dir="/tmp")
        try:
            self._listener = await asyncio.start_unix_server(
                self._accept,
                path=Path(self._directory.name) / "mcp.sock",
                limit=_FRAME_LIMIT,
                backlog=1,
                start_serving=False,
            )
            await self._listener.start_serving()
        except BaseException:
            await self.revoke()
            raise
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.revoke()

    def arm(self) -> None:
        """Allow tools for the active prompt. Cannot be called while armed or after revocation."""
        if self._listener is None or self._closed or self._armed:
            raise RuntimeError("MCP bridge cannot be armed")
        self._armed = True
        self._calls = 0

    def disarm(self) -> None:
        """Close tool admission for the ended turn and cancel any in-flight tool immediately."""
        self._armed = False
        if self._tool_task is not None and not self._tool_task.done():
            self._tool_task.cancel()

    def _begin_close(self) -> None:
        if self._closing is None:
            self._closed = True
            self._armed = False
            if self._listener is not None:
                self._listener.close()
            if self._writer is not None:
                self._writer.transport.abort()
            tool_task = self._tool_task
            if tool_task is not None and not tool_task.done():
                tool_task.cancel()
            if self._peer is not None:
                self._peer.cancel()
            self._closing = asyncio.create_task(self._finish_close(tool_task))

    async def revoke(self) -> None:
        """Permanently disarm and join the connection/tool task."""
        self._begin_close()
        assert self._closing is not None
        # A canceled waiter must not cancel cleanup or return while an old tool
        # closure could still be running against the host's active turn.
        interrupted = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                interrupted = True
        self._closing.result()
        if interrupted:
            raise asyncio.CancelledError

    async def _finish_close(self, tool_task: asyncio.Task[ToolResult] | None) -> None:
        try:
            if tool_task is not None:
                await asyncio.gather(tool_task, return_exceptions=True)
            if self._peer is not None:
                await asyncio.gather(self._peer, return_exceptions=True)
            if self._writer is not None:
                with suppress(OSError):
                    await self._writer.wait_closed()
            if self._listener is not None:
                await self._listener.wait_closed()
        finally:
            self._capability = b""
            if self._directory is not None:
                self._directory.cleanup()

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # No task per rejected connection, and a peer that stalls before auth only
        # holds the one slot for _AUTH_TIMEOUT. Auth success consumes it forever.
        if self._closed or self._claimed or (self._peer is not None and not self._peer.done()):
            writer.transport.abort()
            return
        self._writer = writer
        self._peer = asyncio.create_task(self._serve(reader, writer))

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            cap = await asyncio.wait_for(reader.readexactly(_CAPABILITY_BYTES), _AUTH_TIMEOUT)
            if self._closed or not hmac.compare_digest(hashlib.sha256(cap).digest(), self._digest):
                return
            self._claimed = True
            # Process one request at a time: the connection task itself owns the
            # tool await, so revocation joins it without leaving any queued calls.
            while not self._closed:
                frame = await reader.readline()
                if not frame.endswith(b"\n") or len(frame) > _FRAME_LIMIT:
                    return
                response: dict[str, object] | None
                try:
                    request = json.loads(frame.decode("utf-8"), parse_constant=_reject_constant)
                except (ValueError, RecursionError):
                    response = _error(None, -32700, "Parse error")
                else:
                    response = await self._dispatch(request)
                if response is not None and not self._closed:
                    wire = _encode(response)
                    if len(wire) > _FRAME_LIMIT:
                        wire = _encode(_error(response["id"], -32603, "Response exceeds frame limit"))
                        if len(wire) > _FRAME_LIMIT:
                            return
                    writer.write(wire)
                    await writer.drain()
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError):
            # Disconnect, failed authentication or oversized input frame.
            pass
        finally:
            writer.transport.abort()
            with suppress(OSError):
                await writer.wait_closed()

    async def _dispatch(self, request: object) -> dict[str, object] | None:
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(method := request.get("method"), str)
        ):
            return _error(None, -32600, "Invalid request")
        if "id" not in request:
            return None  # Notifications never invoke tools.
        ident = request["id"]
        if type(ident) not in (int, str):
            return _error(None, -32600, "Invalid request ID")
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _error(ident, -32602, "Expected object params")
        result: dict[str, object]
        if method == "initialize":
            version = params.get("protocolVersion")
            if self._initialized or not isinstance(version, str):
                return _error(ident, -32602, "Invalid initialize")
            self._initialized = True
            result = {
                "protocolVersion": version if version in _VERSIONS else "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": self._name, "version": "1"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            if not self._initialized:
                return _error(ident, -32000, "MCP server not initialized")
            result = {
                "tools": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "inputSchema": {"type": "object", **tool.schema},
                    }
                    for tool in self._tools.values()
                ]
            }
        elif method == "tools/call":
            if not self._initialized or not self._armed or self._closed:
                return _error(ident, -32000, "MCP tools are not active")
            name = params.get("name")
            arguments = params.get("arguments", {})
            tool = self._tools.get(name) if isinstance(name, str) else None
            if tool is None or not isinstance(arguments, dict):
                return _error(ident, -32602, "Unknown tool or invalid arguments")
            if self._calls >= _CALL_LIMIT:
                return _error(ident, -32000, "MCP tool call limit reached")
            self._calls += 1

            async def _invoke() -> ToolResult:
                return await tool.call(arguments)

            task: asyncio.Task[ToolResult] = asyncio.create_task(_invoke())
            self._tool_task = task
            try:
                outcome = await task
            except asyncio.CancelledError:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if self._closed:
                    raise
                return _error(ident, -32000, "MCP tools are not active")
            except Exception:
                return _error(ident, -32603, "Tool failed")
            finally:
                if self._tool_task is task:
                    self._tool_task = None
            if not self._armed or self._closed:
                return _error(ident, -32000, "MCP tools are not active")
            if len(outcome.text) > _FRAME_LIMIT:
                return _error(ident, -32603, "Tool result exceeds frame limit")
            result = {"content": [{"type": "text", "text": outcome.text}], "isError": outcome.error}
        else:
            return _error(ident, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": ident, "result": result}
