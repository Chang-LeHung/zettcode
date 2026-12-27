from __future__ import annotations

import asyncio
import errno
import json
import os
import stat
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import pytest

from zettcode.harness import Tool, ToolResult
from zettcode.harness_agy import _mcp

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX stdio relay")
_VERSION = "2025-03-26"


def _request(method, params=None, ident=1):
    request = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if ident is not None:
        request["id"] = ident
    return request


def _wire(request):
    return json.dumps(request).encode() + b"\n"


class _Listener:
    def __init__(self):
        self.closed = False

    async def start_serving(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        assert self.closed


class _Writer:
    def __init__(self):
        self.transport = self
        self.closed = False
        self.responses = asyncio.Queue()

    def abort(self):
        self.closed = True

    async def wait_closed(self):
        assert self.closed

    def write(self, message):
        assert not self.closed
        self.responses.put_nowait(json.loads(message))

    async def drain(self):
        pass


def test_tool_closures_and_one_shot_teardown(monkeypatch):
    async def run():
        started, cancel_seen, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []
        listener = _Listener()

        async def listen(accept, **options):
            assert options["path"].parent.stat().st_mode & 0o777 == 0o700
            return listener

        async def exact_tool(arguments: Mapping[str, object]) -> ToolResult:
            calls.append(arguments)
            if arguments.get("wait"):
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancel_seen.set()
                    await finish.wait()
                    raise
            return ToolResult("tool said no", error=True)

        monkeypatch.setattr(asyncio, "start_unix_server", listen)
        monkeypatch.setattr(_mcp, "_CALL_LIMIT", 2)
        tool = Tool("exact", "A host tool", {}, exact_tool)
        bridge = _mcp.McpBridge((tool,))
        with pytest.raises(RuntimeError):
            bridge.arm()
        async with bridge:
            descriptor = bridge.server
            assert descriptor["name"].startswith("zettcode-")
            assert descriptor["env"] == []
            directory = Path(descriptor["args"][-2]).parent
            async with _mcp.McpBridge(()) as other:
                foreign_reader, foreign_writer = asyncio.StreamReader(), _Writer()
                bridge._accept(foreign_reader, foreign_writer)
                foreign_reader.feed_data(bytes.fromhex(other.server["args"][-1]))
                await asyncio.wait_for(bridge._peer, 2)
                assert foreign_writer.closed and not bridge._claimed

            reader, writer = asyncio.StreamReader(), _Writer()
            bridge._accept(reader, writer)
            reader.feed_data(bytes.fromhex(descriptor["args"][-1]))

            async def rpc(method, params=None):
                reader.feed_data(_wire(_request(method, params)))
                return await asyncio.wait_for(writer.responses.get(), 2)

            params = {"name": "exact"}
            assert (await rpc("server/discover"))["error"]["code"] == -32601
            assert (await rpc("tools/call", params))["error"]["code"] == -32000
            initialized = (await rpc("initialize", {"protocolVersion": _VERSION}))["result"]
            assert initialized == {
                "protocolVersion": _VERSION,
                "serverInfo": {"name": descriptor["name"], "version": "1"},
                "capabilities": {"tools": {}},
            }
            reader.feed_data(_wire(_request("notifications/initialized", ident=None)))
            assert (await rpc("tools/list"))["result"]["tools"] == [
                {"name": "exact", "description": "A host tool", "inputSchema": {"type": "object"}}
            ]
            assert (await rpc("tools/call", params))["error"]["code"] == -32000
            assert not calls
            bridge.arm()
            with pytest.raises(RuntimeError):
                bridge.arm()
            reader.feed_data(_wire(_request("tools/call", params, ident=None)))
            assert (await rpc("tools/call", {"name": "not-offered"}))["error"]["code"] == -32602
            assert (await rpc("tools/call", {**params, "arguments": [1]}))["error"]["code"] == -32602
            assert (await rpc("tools/call", {**params, "arguments": {"n": 3}}))["result"] == {
                "content": [{"type": "text", "text": "tool said no"}],
                "isError": True,
            }
            reader.feed_data(_wire(_request("tools/call", {**params, "arguments": {"wait": True}})))
            reader.feed_data(_wire(_request("tools/call", params)))
            await asyncio.wait_for(started.wait(), 2)
            teardown = asyncio.create_task(bridge.revoke())
            try:
                await asyncio.wait_for(cancel_seen.wait(), 2)
                teardown.cancel()
                await asyncio.sleep(0)
                assert not teardown.done()
                assert listener.closed and writer.closed
                with pytest.raises(RuntimeError):
                    bridge.arm()
            finally:
                finish.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(teardown, 2)
            assert not directory.exists()
            assert calls == [{"n": 3}, {"wait": True}]
            assert writer.responses.empty()
            assert (await bridge._dispatch(_request("tools/call", params)))["error"]["code"] == -32000
            with pytest.raises(RuntimeError):
                _ = bridge.server
        with pytest.raises(RuntimeError):
            async with bridge:
                pytest.fail("revoked bridge reopened")

    asyncio.run(run())


def test_shim_python_does_not_inherit_environment(monkeypatch):
    async def run():
        async def listen(*_args, **_kwargs):
            return _Listener()

        monkeypatch.setattr(asyncio, "start_unix_server", listen)
        async with _mcp.McpBridge(()) as bridge:
            desc = bridge.server
            command = await asyncio.create_subprocess_exec(
                desc["command"],
                *desc["args"][:5],
                # CPython/macOS may synthesize locale settings from an empty env.
                "import os; assert not (os.environ.keys() - {'LC_CTYPE', '__CF_USER_TEXT_ENCODING'})",
                env={"BROKER_TOKEN": "test-canary", "PYTHONPATH": "/untrusted", "HOME": "/untrusted"},
            )
            try:
                assert await asyncio.wait_for(command.wait(), 2) == 0
            finally:
                if command.returncode is None:
                    command.kill()
                    await command.wait()

    asyncio.run(run())


def test_call_budget_and_generic_tool_exception(monkeypatch):
    async def run():
        async def fail(_arguments):
            raise RuntimeError("should not escape")

        async def listen(*_args, **_kwargs):
            return _Listener()

        monkeypatch.setattr(asyncio, "start_unix_server", listen)
        monkeypatch.setattr(_mcp, "_CALL_LIMIT", 1)
        async with _mcp.McpBridge((Tool("fail", "", {}, fail),)) as bridge:
            bridge.arm()
            await bridge._dispatch(_request("initialize", {"protocolVersion": _VERSION}))
            request = _request("tools/call", {"name": "fail"})
            assert (await bridge._dispatch(request))["error"] == {"code": -32603, "message": "Tool failed"}
            assert (await bridge._dispatch(request))["error"]["message"] == "MCP tool call limit reached"

    asyncio.run(run())


@asynccontextmanager
async def _open_bridge(tools=()):
    bridge = _mcp.McpBridge(tools)
    try:
        await bridge.__aenter__()
    except OSError as error:
        if error.errno in (errno.EPERM, errno.EACCES):
            pytest.skip(f"AF_UNIX bind unavailable: {error}")
        raise
    try:
        yield bridge
    finally:
        await bridge.revoke()


async def _rejected(path, data):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(data)
        await writer.drain()
        assert await asyncio.wait_for(reader.read(1), 2) == b""
    except (BrokenPipeError, ConnectionResetError):
        pass  # The server may abort before the client's first write completes.
    finally:
        writer.close()
        with suppress(ConnectionResetError, BrokenPipeError):
            await writer.wait_closed()


def test_real_stdio_shim_and_socket_authentication():
    async def run():
        async def echo(arguments):
            return ToolResult(str(arguments["text"]))

        async with _open_bridge((Tool("echo", "", {}, echo),)) as first, _open_bridge() as second:
            desc = first.server
            path, cap = desc["args"][-2:]
            assert stat.S_IMODE(Path(path).parent.stat().st_mode) == 0o700
            assert desc["name"] != second.server["name"]
            other_cap = second.server["args"][-1]
            assert cap != other_cap
            init = _wire(_request("initialize", {"protocolVersion": _VERSION}))
            await _rejected(path, bytes.fromhex(other_cap) + init)
            shim = await asyncio.create_subprocess_exec(
                desc["command"], *desc["args"], stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
            )
            try:

                async def rpc(request):
                    shim.stdin.write(request)
                    await shim.stdin.drain()
                    return json.loads(await asyncio.wait_for(shim.stdout.readline(), 2))

                assert (await rpc(init))["result"]["protocolVersion"] == _VERSION
                assert (await rpc(_wire(_request("tools/list"))))["result"]["tools"][0]["name"] == "echo"
                first.arm()
                call = _wire(_request("tools/call", {"name": "echo", "arguments": {"text": "café"}}))
                await _rejected(path, bytes.fromhex(cap) + init + call)
                assert (await rpc(call))["result"]["content"][0]["text"] == "café"
                shim.stdin.close()
                assert await asyncio.wait_for(shim.wait(), 2) == 0
                await _rejected(path, bytes.fromhex(cap) + init + call)
                await first.revoke()
                assert not Path(path).exists()
            finally:
                if shim.returncode is None:
                    shim.kill()
                    await shim.wait()

    asyncio.run(run())


def test_oversized_frame_closes_authenticated_connection():
    async def run():
        async with _open_bridge() as bridge:
            path, cap = bridge.server["args"][-2:]
            await _rejected(path, bytes.fromhex(cap) + b" " * _mcp._FRAME_LIMIT + b"\n")
            assert bridge._claimed
            assert not bridge._initialized

    asyncio.run(run())


def test_bridge_rearms_across_turns_blocks_while_disarmed_and_cancels_inflight(monkeypatch):
    async def run():
        started = asyncio.Event()
        calls = []

        async def listen(*_args, **_kwargs):
            return _Listener()

        async def echo(arguments: Mapping[str, object]) -> ToolResult:
            calls.append(dict(arguments))
            if arguments.get("block"):
                started.set()
                await asyncio.Future()
            return ToolResult(str(arguments.get("v", "ok")))

        monkeypatch.setattr(asyncio, "start_unix_server", listen)
        monkeypatch.setattr(_mcp, "_CALL_LIMIT", 1)
        async with _mcp.McpBridge((Tool("echo", "", {}, echo),)) as bridge:
            reader, writer = asyncio.StreamReader(), _Writer()
            bridge._accept(reader, writer)
            reader.feed_data(bytes.fromhex(bridge.server["args"][-1]))

            async def rpc(method, params=None):
                reader.feed_data(_wire(_request(method, params)))
                return await asyncio.wait_for(writer.responses.get(), 2)

            await rpc("initialize", {"protocolVersion": _VERSION})

            # Turn 1: arm, call succeeds, budget enforces 1 call, disarm blocks further calls.
            bridge.arm()
            assert (await rpc("tools/call", {"name": "echo", "arguments": {"v": "one"}}))["result"]["content"][0][
                "text"
            ] == "one"
            assert (await rpc("tools/call", {"name": "echo", "arguments": {"v": "over"}}))["error"]["code"] == -32000
            bridge.disarm()
            assert bridge.alive and not bridge.busy
            assert (await rpc("tools/call", {"name": "echo", "arguments": {"v": "idle"}}))["error"]["code"] == -32000

            # Turn 2: re-arm resets budget and allows tool calls again on the same bridge.
            bridge.arm()
            assert (await rpc("tools/call", {"name": "echo", "arguments": {"v": "two"}}))["result"]["content"][0][
                "text"
            ] == "two"
            bridge.disarm()

            # Turn 3: disarming mid-tool cancels the in-flight closure without killing the peer.
            bridge.arm()
            reader.feed_data(_wire(_request("tools/call", {"name": "echo", "arguments": {"block": True}})))
            await asyncio.wait_for(started.wait(), 2)
            assert bridge.busy
            bridge.disarm()
            response = await asyncio.wait_for(writer.responses.get(), 2)
            assert response["error"]["code"] == -32000
            assert not bridge.busy and bridge.alive
        assert not bridge.alive
        assert calls == [{"v": "one"}, {"v": "two"}, {"block": True}]

    asyncio.run(run())
