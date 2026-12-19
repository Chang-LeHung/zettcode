"""JSON-RPC over stdio, dispatching to the server's API in process (no HTTP socket)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from queue import SimpleQueue
from threading import Thread
from typing import TYPE_CHECKING, Any, BinaryIO, NoReturn
from urllib.parse import unquote

from .sse import SSEFrames

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Scope

    from .settings import Settings

_MAX_LINE = 64 * 1024 * 1024
_MAX_PENDING = 64
_LOG = logging.getLogger(__name__)
_RPC = {"jsonrpc": "2.0"}
Id = str | int
Emit = Callable[[dict[str, Any]], None]


def _error(id_: Id | None, code: int, message: str) -> dict[str, Any]:
    return {**_RPC, "id": id_, "error": {"code": code, "message": message}}


def _reject_constant(value: str) -> NoReturn:
    raise ValueError(f"Not a JSON number: {value}")


async def _request(
    app: ASGIApp,
    id_: Id,
    params: dict[str, Any],
    emit: Emit,
    disconnect: asyncio.Event | None = None,
    answered: set[Id] | None = None,
) -> None:
    def reply(payload: dict[str, Any]) -> None:
        if answered is not None:
            answered.add(id_)
        emit(payload)

    method, target = params.get("method"), params.get("path")
    if (
        not isinstance(method, str)
        or method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
        or not isinstance(target, str)
        or not target.startswith("/")
        or target.startswith("//")
        or "#" in target
        or not target.isascii()
        or any(ord(char) <= 32 or ord(char) == 127 for char in target)
    ):
        reply(_error(id_, -32602, "Expected a request method and an origin-relative path"))
        return
    try:
        body = json.dumps(params["body"], allow_nan=False).encode("ascii") if "body" in params else b""
    except (ValueError, RecursionError):
        reply(_error(id_, -32602, "Request body is not valid JSON"))
        return
    path, _, query = target.partition("?")
    headers = [(b"host", b"localhost")]
    if body:
        headers.append((b"content-type", b"application/json"))
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "root_path": "",
        "path": unquote(path),
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": headers,
        "server": ("localhost", 80),
        "client": ("127.0.0.1", 0),
    }
    received = False
    disconnect = disconnect if disconnect is not None else asyncio.Event()

    async def receive() -> Message:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    status = 500
    media = b""
    buffer = bytearray()
    frames = SSEFrames()

    async def send(message: Message) -> None:
        nonlocal status, media
        if message["type"] == "http.response.start":
            status = message["status"]
            media = dict(message.get("headers", ())).get(b"content-type", b"").partition(b";")[0]
            return
        if message["type"] != "http.response.body":
            return
        chunk = message.get("body", b"")
        if media == b"text/event-stream":
            for event, data in frames.feed(chunk):
                emit({**_RPC, "method": "event", "params": {"id": id_, "event": event, "data": data}})
        else:
            buffer.extend(chunk)

    replied = False
    try:
        await app(scope, receive, send)
        result: dict[str, Any] = {"status": status}
        if media == b"text/event-stream":
            frames.finish()
        elif not buffer:
            result["body"] = None
        elif media == b"application/json":
            result["body"] = json.loads(buffer)
        else:
            result["body"] = buffer.decode("utf-8")
        replied = True
        reply({**_RPC, "id": id_, "result": result})
    except asyncio.CancelledError:
        if not replied and disconnect.is_set():
            try:
                reply(_error(id_, -32002, "Request cancelled"))
            except OSError:
                pass
        raise
    except OSError:
        raise  # A closed protocol pipe ends the connection, not just this request.
    except Exception:  # noqa: BLE001 - never let a transport failure escape as protocol output
        _LOG.exception("stdio request failed")
        reply(_error(id_, -32603, "Internal transport error"))


async def serve(app: ASGIApp, readline: Callable[[], Awaitable[bytes]], emit: Emit) -> None:
    """Serve one connection. The caller owns the app lifespan and the streams."""
    pending: dict[Id, asyncio.Task[None]] = {}
    disconnects: dict[Id, asyncio.Event] = {}
    answered: set[Id] = set()
    eof_finishing = False
    gone = asyncio.Event()

    async def dispatch(id_: Id, params: dict[str, Any], disconnect: asyncio.Event) -> None:
        nonlocal eof_finishing
        try:
            await _request(app, id_, params, emit, disconnect, answered)
        except OSError:
            gone.set()
        finally:
            pending.pop(id_, None)
            disconnects.pop(id_, None)
            if not eof_finishing:
                answered.discard(id_)

    async def read_requests() -> None:
        while line := await readline():
            terminator = 2 if line.endswith(b"\r\n") else int(line.endswith(b"\n"))
            if len(line) - terminator > _MAX_LINE:
                emit(_error(None, -32700, "JSON line is too long"))
                return
            if not terminator:
                emit(_error(None, -32700, "JSON line is missing its newline"))
                return
            try:
                request = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                emit(_error(None, -32700, "Parse error"))
                continue
            if (
                not isinstance(request, dict)
                or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or type(request.get("id")) not in (str, int)
            ):
                emit(_error(None, -32600, "Expected a JSON-RPC 2.0 request with a string or integer id"))
                continue
            id_ = request["id"]
            if id_ in pending:
                emit(_error(None, -32600, "Request id is already in use"))
            elif request["method"] == "cancel":
                params = request.get("params")
                target_id = params.get("id") if isinstance(params, dict) else None
                if not isinstance(target_id, (str, int)) or isinstance(target_id, bool):
                    emit(_error(id_, -32602, "Expected params.id as a string or integer"))
                    continue
                target_task = pending.get(target_id)
                if (ev := disconnects.get(target_id)) is not None:
                    ev.set()
                if target_task is not None and not target_task.done():
                    target_task.cancel()
                emit({**_RPC, "id": id_, "result": {"cancelled": target_task is not None}})
            elif request["method"] != "request":
                emit(_error(id_, -32601, "Unknown method"))
            elif not isinstance(params := request.get("params"), dict):
                emit(_error(id_, -32602, "Expected named request parameters"))
            elif len(pending) >= _MAX_PENDING:
                emit(_error(id_, -32000, "Too many outstanding requests"))
            else:
                disconnect = asyncio.Event()
                disconnects[id_] = disconnect
                answered.discard(id_)
                pending[id_] = asyncio.create_task(dispatch(id_, params, disconnect))
                # Give a request a chance to start even when input is already buffered.
                await asyncio.sleep(0)

    reader, closed = asyncio.create_task(read_requests()), asyncio.create_task(gone.wait())
    input_closed = False
    try:
        await asyncio.wait((reader, closed), return_when=asyncio.FIRST_COMPLETED)
        if reader.done():
            await reader
            input_closed = not gone.is_set()
    except OSError:
        pass  # A failed read or write closes the connection.
    finally:
        reader.cancel()
        closed.cancel()
        eof_finishing = True
        remaining = tuple(pending.items())
        for _, task in remaining:
            task.cancel()
        await asyncio.gather(reader, closed, *(task for _, task in remaining), return_exceptions=True)
    if input_closed:
        for id_, _ in remaining:
            if id_ in answered:
                continue
            try:
                emit(_error(id_, -32001, "Connection ended before the request finished"))
            except OSError:
                break
    answered.clear()


@contextmanager
def _line_reader(stream: BinaryIO) -> Iterator[Callable[[], Awaitable[bytes]]]:
    # Pipe readiness APIs differ on Windows and POSIX. A daemon thread can be left waiting on the OS if the
    # process is interrupted, unlike asyncio's default executor (whose threads are joined at shutdown).
    loop = asyncio.get_running_loop()
    work: SimpleQueue[asyncio.Future[bytes] | None] = SimpleQueue()

    def finish(reply: asyncio.Future[bytes], result: bytes | OSError) -> None:
        if not reply.done():
            if isinstance(result, OSError):
                reply.set_exception(result)
            else:
                reply.set_result(result)

    def read() -> None:
        while (reply := work.get()) is not None:
            try:
                result: bytes | OSError = stream.readline(_MAX_LINE + 2)
            except OSError as error:
                result = error
            try:
                loop.call_soon_threadsafe(finish, reply, result)
            except RuntimeError:
                return  # The connection was interrupted and the loop has already closed.

    async def readline() -> bytes:
        reply = loop.create_future()
        work.put(reply)
        return await reply

    Thread(target=read, daemon=True, name="zettcode-stdio-reader").start()
    try:
        yield readline
    finally:
        work.put(None)


def run_stdio(settings: Settings) -> None:
    """Keep stdout for JSON only, including when a plugin writes directly to fd 1."""
    sys.stdout.flush()
    fd = sys.stdout.fileno()
    with os.fdopen(os.dup(fd), "wb") as output:
        os.dup2(sys.stderr.fileno(), fd)
        try:
            from zettcode.sdk.errors import ConfigurationError

            from .app import create_app

            level = 5 if settings.log_level == "trace" else settings.log_level.upper()
            logging.basicConfig(level=level, stream=sys.stderr)

            def emit(message: dict[str, Any]) -> None:
                output.write(json.dumps(message, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n")
                output.flush()

            async def run() -> None:
                app = create_app(settings)
                async with app.router.lifespan_context(app):
                    with _line_reader(sys.stdin.buffer) as readline:
                        await serve(app, readline, emit)

            try:
                asyncio.run(run())
            except ConfigurationError as error:
                raise SystemExit(f"zettcode-server stdio: {error}") from error
            except (KeyboardInterrupt, BrokenPipeError):
                pass
        finally:
            sys.stdout.flush()
            os.dup2(output.fileno(), fd)
