"""The stdio transport shares the API, but reads answers while it publishes events."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager

import pytest

from server_fakes import FakeClient, FakeRun
from zettcode.sdk.events import ApprovalRequested, QuestionAsked, TextDelta
from zettcode.server import stdio
from zettcode.server.app import create_app
from zettcode.server.settings import Settings
from zettcode.server.sse import SSEFrames
from zettcode.server.stdio import serve


def call(id_, path, method="GET", **params):
    return {"jsonrpc": "2.0", "method": "request", "id": id_, "params": {"method": method, "path": path, **params}}


class Wire:
    def __init__(self):
        self.input = asyncio.Queue()
        self.output = asyncio.Queue()

    def send(self, id_, path, method="GET", **params):
        self.input.put_nowait(json.dumps(call(id_, path, method, **params)).encode() + b"\n")

    async def recv(self):
        return await asyncio.wait_for(self.output.get(), 5)

    async def until(self, predicate):
        while not predicate(message := await self.recv()):
            assert message.get("method") == "event", message
        return message


@asynccontextmanager
async def connect(tmp_path, client):
    app = create_app(Settings(workspace=tmp_path, token=None), client_factory=lambda: client)
    wire = Wire()
    async with app.router.lifespan_context(app):
        task = asyncio.create_task(serve(app, wire.input.get, wire.output.put_nowait))
        try:
            yield wire, task, app.state.runner
        finally:
            wire.input.put_nowait(b"")
            await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("outcome", ["answer", "cancel", "eof"])
async def test_stdio_can_answer_or_cancel_a_waiting_run(tmp_path, outcome):
    approval = ApprovalRequested("session-1", "approval", "pytest -q")
    question = QuestionAsked("session-1", "question", "Which database?")
    run = FakeRun([approval, question])
    async with connect(tmp_path, FakeClient(runs=[run])) as (wire, task, runner):
        wire.send(
            "turn", "/prompts", "POST", body={"text": "test it", "approvals": {"mode": "ask"}, "questions": "ask"}
        )
        await wire.until(lambda msg: msg.get("params", {}).get("data", {}).get("type") == "approval_requested")
        wire.send(1, "/runs/approvals", "POST", body={"call_id": "approval", "approve": False})
        saw_answer = saw_question = False
        while not (saw_answer and saw_question):
            msg = await wire.recv()
            if msg.get("id") == 1:
                assert msg["result"] == {"status": 200, "body": {"resolved": True}}
                saw_answer = True
            elif msg.get("params", {}).get("data", {}).get("type") == "question_asked":
                assert msg["params"]["id"] == "turn"
                saw_question = True
        assert approval.answered and runner.busy

        if outcome == "eof":
            wire.input.put_nowait(b"")
            await asyncio.wait_for(task, 5)
            reply = await wire.recv()
            assert reply["id"] == "turn" and reply["error"]["code"] == -32001
        else:
            if outcome == "answer":
                wire.send(2, "/runs/questions", "POST", body={"call_id": "question", "answer": "sqlite"})
            else:
                wire.send(2, "/runs/cancel", "POST")
            replies = {}
            terminal = None
            while len(replies) < 2:
                msg = await wire.recv()
                if msg.get("method") == "event" and msg["params"]["event"] in ("result", "cancelled"):
                    terminal = msg["params"]
                elif "id" in msg:
                    replies[msg["id"]] = msg["result"]
                    if msg["id"] == "turn":
                        assert terminal is not None and terminal["id"] == "turn"
            assert replies["turn"] == {"status": 200}
            assert replies[2]["status"] == 200
            assert terminal["event"] == ("result" if outcome == "answer" else "cancelled")
        assert not runner.busy


async def test_stdio_reports_protocol_errors_without_losing_api_status(tmp_path):
    async with connect(tmp_path, None) as (wire, _, _):
        for line, code, id_ in [
            (b"{bad\n", -32700, None),
            (b"[]\n", -32600, None),
            (b"\xff\n", -32700, None),
            (
                b'{"jsonrpc":"2.0","method":"request","id":3,"params":{"method":"POST","path":"/prompts","body":1e400}}\n',
                -32602,
                3,
            ),
            (b'{"jsonrpc":"2.0","method":"missing","id":1}\n', -32601, 1),
            (json.dumps(call(2, "//localhost/health")).encode() + b"\n", -32602, 2),
        ]:
            wire.input.put_nowait(line)
            error = await wire.recv()
            assert error["id"] == id_ and error["error"]["code"] == code
        wire.send(3, "/not-here")
        assert (await wire.recv())["result"]["status"] == 404
        wire.send(4, "/health")
        reply = (await wire.recv())["result"]
        assert reply["status"] == 200 and not reply["body"]["ready"]
        wire.send(5, "/openapi.json")
        assert "/prompts" in (await wire.recv())["result"]["body"]["paths"]


def test_sse_frames_handle_chunked_crlf_comments_and_multiline_data():
    frames = SSEFrames()
    assert list(frames.feed(b": heartbeat\r\nevent: update\r")) == []
    assert list(frames.feed(b'\ndata: {\r\ndata: "text": "')) == []
    assert list(frames.feed('你好"}\r\n\r\n'.encode())) == [("update", {"text": "你好"})]
    frames.finish()


async def test_stdio_keeps_stream_errors_and_text_bodies_in_the_api_result(tmp_path):
    run = FakeRun([TextDelta("session-1", "你好")], error=ValueError("turn failed"))
    async with connect(tmp_path, FakeClient(runs=[run])) as (wire, _, _):
        wire.send(1, "/prompts", "POST", body={"text": "go"})
        delta = await wire.until(lambda msg: msg["params"]["data"].get("type") == "text_delta")
        assert delta["params"]["data"]["text"] == "你好"
        error = await wire.until(lambda msg: msg["params"]["event"] == "error")
        assert error["params"]["data"]["message"] == "turn failed"
        assert (await wire.recv())["result"] == {"status": 200}
        wire.send(2, "/sessions/current/export")
        exported = (await wire.recv())["result"]
        assert exported["status"] == 200 and isinstance(exported["body"], str)


async def test_stdio_rejects_duplicate_ids_and_bounds_pending_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(stdio, "_MAX_PENDING", 1)
    run = FakeRun([QuestionAsked("session-1", "call", "Which database?")])
    async with connect(tmp_path, FakeClient(runs=[run])) as (wire, _, _):
        wire.send(1, "/prompts", "POST", body={"text": "go", "questions": "ask"})
        await wire.until(lambda msg: msg["params"]["data"].get("type") == "question_asked")
        wire.send(1, "/health")
        wire.send(2, "/health")
        for id_, code in [(None, -32600), (2, -32000)]:
            error = await wire.recv()
            assert error["id"] == id_ and error["error"]["code"] == code


async def test_stdio_line_limit_excludes_the_line_terminator(tmp_path, monkeypatch):
    line = json.dumps(call(1, "/health")).encode()
    monkeypatch.setattr(stdio, "_MAX_LINE", len(line))
    async with connect(tmp_path, None) as (wire, task, _):
        wire.input.put_nowait(line + b"\r\n")
        assert (await wire.recv())["result"]["status"] == 200
        wire.input.put_nowait(line + b" \n")
        assert (await wire.recv())["error"]["code"] == -32700
        await asyncio.wait_for(task, 5)


async def test_stdio_rejects_an_unterminated_input_line(tmp_path):
    async with connect(tmp_path, None) as (wire, task, _):
        wire.input.put_nowait(json.dumps(call(1, "/health")).encode())
        reply = await wire.recv()
        assert reply["id"] is None
        assert reply["error"] == {"code": -32700, "message": "JSON line is missing its newline"}
        await asyncio.wait_for(task, 5)


async def test_stdio_reports_a_truncated_sse_frame_as_a_transport_error():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b"event: update\ndata: {}\n"})

    wire = Wire()
    task = asyncio.create_task(serve(app, wire.input.get, wire.output.put_nowait))
    try:
        wire.send(1, "/prompts", "POST")
        reply = await wire.recv()
        assert reply["id"] == 1 and reply["error"]["code"] == -32603
    finally:
        wire.input.put_nowait(b"")
        await asyncio.wait_for(task, 5)


async def test_stdio_stops_if_the_output_pipe_is_gone(tmp_path):
    def broken(message):
        raise BrokenPipeError

    wire = Wire()
    app = create_app(Settings(workspace=tmp_path, token=None), client_factory=lambda: None)
    async with app.router.lifespan_context(app):
        wire.send(1, "/health")
        await asyncio.wait_for(serve(app, wire.input.get, broken), 5)


async def test_stdio_cli_keeps_stdout_for_protocol_and_never_serves_a_socket(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_SERVER_TOKEN", "http-only")
    script = (
        "import os, uvicorn\n"
        "from zettcode.server import app\n"
        "from zettcode.server.cli import main\n"
        "create_app = app.create_app\n"
        "def build(settings):\n"
        "    print('python stdout noise', flush=True)\n"
        "    os.write(1, b'fd stdout noise\\n')\n"
        "    return create_app(settings, client_factory=lambda: None)\n"
        "app.create_app = build\n"
        "def no_server(*args, **kwargs):\n"
        "    raise AssertionError('stdio does not start uvicorn')\n"
        "uvicorn.Server = no_server\n"
        "main()\n"
        "print('stdout restored', flush=True)\n"
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        "stdio",
        "--workspace",
        str(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        child.stdin.write(json.dumps(call("models", "/models")).encode() + b"\n")
        await child.stdin.drain()
        line = await asyncio.wait_for(child.stdout.readline(), 45)
        assert json.loads(line)["result"]["status"] == 200
        # Older asyncio versions don't close stdin in communicate() when no input is supplied.
        child.stdin.close()
        stdout, stderr = await asyncio.wait_for(child.communicate(), 10)
        assert child.returncode == 0 and stdout.strip() == b"stdout restored"
        assert b"python stdout noise" in stderr and b"fd stdout noise" in stderr
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def test_runner_start_prewarms_stdio_client(tmp_path):
    client = FakeClient()
    warm_calls = 0

    def warm() -> None:
        nonlocal warm_calls
        warm_calls += 1

    client.warm = warm  # type: ignore[attr-defined]
    async with connect(tmp_path, client) as (_wire, _task, runner):
        assert runner.ready and warm_calls == 1


async def test_stdio_eof_answers_a_reused_request_id_even_after_an_earlier_reply():
    """The EOF dedupe is per live request, so reusing an already-completed id must still get -32001."""
    started = asyncio.Event()

    class _App:
        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                return
            while True:
                message = await receive()
                if message["type"] == "http.request" and not message.get("more_body"):
                    break
            if scope["path"] == "/quick":
                body = b"{}"
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            started.set()
            await asyncio.Event().wait()

    input_queue: asyncio.Queue[bytes] = asyncio.Queue()
    messages: list[dict[str, object]] = []

    def emit(message: dict[str, object]) -> None:
        messages.append(message)

    task = asyncio.create_task(serve(_App(), input_queue.get, emit))
    input_queue.put_nowait(json.dumps(call(1, "/quick")).encode() + b"\n")
    for _ in range(100):
        if any(message.get("id") == 1 and "result" in message for message in messages):
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("the quick request did not finish")
    input_queue.put_nowait(json.dumps(call(1, "/slow")).encode() + b"\n")
    await asyncio.wait_for(started.wait(), 2)
    input_queue.put_nowait(b"")
    await asyncio.wait_for(task, 2)

    replies = [message for message in messages if message.get("id") == 1]
    assert "result" in replies[0]
    assert len(replies) == 2 and replies[1]["error"]["code"] == -32001  # type: ignore[index]


async def test_stdio_explicit_cancel_and_eof_emit_only_one_terminal_error_for_request():
    """An explicit cancel whose cleanup suspends must not also get an EOF error for the same request id."""
    started = asyncio.Event()

    class _SlowCancelApp:
        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                return
            while True:
                message = await receive()
                if message["type"] == "http.request" and not message.get("more_body"):
                    break
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                try:
                    await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    pass
                raise

    input_queue: asyncio.Queue[bytes] = asyncio.Queue()
    messages: list[dict[str, object]] = []

    def emit(message: dict[str, object]) -> None:
        messages.append(message)

    task = asyncio.create_task(serve(_SlowCancelApp(), input_queue.get, emit))
    input_queue.put_nowait(json.dumps(call(1, "/wait")).encode() + b"\n")
    await asyncio.wait_for(started.wait(), 2)
    input_queue.put_nowait(
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "cancel", "params": {"id": 1}}).encode() + b"\n"
    )
    for _ in range(100):
        if any(message.get("id") == 2 for message in messages):
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("the cancel reply did not arrive")
    input_queue.put_nowait(b"")
    await asyncio.wait_for(task, 2)

    terminal = [message for message in messages if message.get("id") == 1]
    assert len(terminal) == 1 and terminal[0]["error"]["code"] == -32002  # type: ignore[index]
    assert not any(
        isinstance(message.get("error"), dict) and message["error"].get("code") == -32001 for message in messages
    )


async def test_stdio_cancel_emits_terminal_error_for_cancelled_request():
    """P2.2: JSON-RPC cancel replies to the cancel call AND emits a terminal error frame for the target request."""
    started = asyncio.Event()
    never = asyncio.Event()

    async def slow_app(scope, receive, send):
        started.set()
        await never.wait()

    wire = Wire()
    task = asyncio.create_task(serve(slow_app, wire.input.get, wire.output.put_nowait))
    try:
        wire.send(1, "/slow", "POST")
        await started.wait()
        wire.input.put_nowait(
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "cancel", "params": {"id": 1}}).encode() + b"\n"
        )
        frames = [await asyncio.wait_for(wire.recv(), 2.0), await asyncio.wait_for(wire.recv(), 2.0)]
        by_id = {frame["id"]: frame for frame in frames}
        assert by_id[2]["result"] == {"cancelled": True}
        assert by_id[1]["error"]["code"] == -32002
    finally:
        wire.input.put_nowait(b"")
        await asyncio.wait_for(task, 5)
