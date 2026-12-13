"""Ordered, bounded ACP stdio transport for one AGY child."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any, TypeGuard

from zettcode.harness import HarnessUnavailable

Json = dict[str, Any]


# Admission runs in wire order in the reader. Only waiting on an already bound request is deferred.
class Answer:
    def __init__(self, wait: Callable[[], Awaitable[Json]], release: Callable[[], None]) -> None:
        self.wait = wait
        self.release = release


Handler = Callable[[str, Json, int | str | None], Json | Answer | None]
# The reader invokes settlement before it can consume another frame. None means no successful result.
Settlement = Callable[[Json | None], None]
_LIMIT = 8 * 1024 * 1024


def _negative(method: str) -> Json | None:
    if method == "session/request_permission":
        return {"outcome": {"outcome": "cancelled"}}
    if method == "elicitation/create":
        return {"action": "decline"}
    return None


class _Incoming:
    def __init__(self) -> None:
        self.task: asyncio.Task[None] | None = None
        self.started = False
        self.withdrawn = False

    def withdraw(self) -> None:
        if not self.withdrawn:
            self.withdrawn = True
            if self.started and self.task is not None:
                self.task.cancel()


class RpcError(Exception):
    def __init__(self, code: object) -> None:
        self.code = code
        super().__init__(f"AGY ACP request failed ({code if type(code) is int else 'unknown code'})")


def _pairs(pairs: list[tuple[str, Any]]) -> Json:
    result: Json = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _bad_constant(value: str) -> object:
    raise ValueError("Invalid JSON constant")


def _request_id(value: object) -> TypeGuard[int | str]:
    return type(value) is int or (isinstance(value, str) and 0 < len(value) <= 256)


class Rpc:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, handle: Handler) -> None:
        self._reader = reader
        self._writer = writer
        self._handle = handle
        self._serial = 0
        self._outgoing: dict[int, tuple[asyncio.Future[Json], Settlement | None]] = {}
        self._incoming: dict[int | str, _Incoming] = {}
        self._closed = False
        self._loop = asyncio.create_task(self._read())

    async def _send(self, row: Json, *, sent: Callable[[], None] | None = None) -> None:
        if self._closed:
            raise HarnessUnavailable("connection", "AGY's ACP connection closed")
        wire = json.dumps({"jsonrpc": "2.0", **row}, ensure_ascii=True, allow_nan=False).encode() + b"\n"
        if len(wire) > _LIMIT:
            raise HarnessUnavailable("configuration", "AGY ACP request exceeds the frame limit")
        self._writer.write(wire)
        if sent is not None:
            sent()
        try:
            await asyncio.wait_for(self._writer.drain(), 2)
        except (OSError, asyncio.TimeoutError) as exc:
            self._abort()
            raise HarnessUnavailable("connection", "AGY stopped accepting ACP frames") from exc

    async def request(
        self,
        method: str,
        params: Json,
        *,
        sent: Callable[[], None] | None = None,
        settled: Settlement | None = None,
    ) -> Json:
        self._serial += 1
        ident = self._serial
        future: asyncio.Future[Json] = asyncio.get_running_loop().create_future()
        self._outgoing[ident] = future, settled
        try:
            await self._send({"id": ident, "method": method, "params": params}, sent=sent)
            return await future
        finally:
            self._outgoing.pop(ident, None)
            if future.done() and not future.cancelled():
                future.exception()
            future.cancel()

    async def notify(self, method: str, params: Json, *, sent: Callable[[], None] | None = None) -> None:
        await self._send({"method": method, "params": params}, sent=sent)

    def abort(self) -> None:
        self._abort()
        self._loop.cancel()

    async def _answer(self, method: str, ident: int | str, incoming: _Incoming, answer: Json | Answer | None) -> None:
        incoming.started = True
        try:
            try:
                if incoming.withdrawn:
                    result = _negative(method)
                else:
                    result = await answer.wait() if isinstance(answer, Answer) else answer
            except (Exception, asyncio.CancelledError):
                result = _negative(method)
            if incoming.withdrawn:
                result = _negative(method)
            incoming.started = False  # A subsequent withdrawal cannot retract a response already written.
            if not self._closed:
                if result is None:
                    await self._send({"id": ident, "error": {"code": -32601, "message": "Unsupported ACP request"}})
                else:
                    await self._send(
                        {"id": ident, "result": result}, sent=answer.release if isinstance(answer, Answer) else None
                    )
        except (OSError, HarnessUnavailable):
            self._abort()
        finally:
            if isinstance(answer, Answer):
                answer.release()

    def _abort(self) -> None:
        if self._closed:
            return
        self._closed = True
        for future, settled in self._outgoing.values():
            if not future.done():
                if settled is not None:
                    settled(None)
                future.set_exception(HarnessUnavailable("connection", "AGY's ACP stream closed or was malformed"))
        for incoming in self._incoming.values():
            incoming.withdraw()

    async def _read(self) -> None:
        try:
            while line := await self._reader.readline():
                if not line.endswith(b"\n") or len(line) > _LIMIT:
                    break
                row = json.loads(line, object_pairs_hook=_pairs, parse_constant=_bad_constant)
                if not isinstance(row, dict) or row.get("jsonrpc") != "2.0":
                    break
                ident = row.get("id")
                if "method" in row:
                    method, params = row["method"], row.get("params", {})
                    if not isinstance(method, str) or not isinstance(params, dict):
                        break
                    if "id" not in row:
                        if method == "$/cancel_request":
                            target = params.get("requestId")
                            if _request_id(target) and (incoming := self._incoming.get(target)) is not None:
                                incoming.withdraw()
                        else:
                            self._handle(method, params, None)
                    else:
                        if not _request_id(ident) or ident in self._incoming or len(self._incoming) >= 8:
                            break
                        incoming = self._incoming[ident] = _Incoming()
                        answer = self._handle(method, params, ident)
                        pending = incoming.task = asyncio.create_task(self._answer(method, ident, incoming, answer))
                        pending.add_done_callback(partial(self._retire, ident))
                    continue
                if type(ident) is not int or (outgoing := self._outgoing.get(ident)) is None:
                    break
                future, settled = outgoing
                if future.done():
                    break
                if isinstance(error := row.get("error"), dict) and "result" not in row:
                    if settled is not None:
                        settled(None)
                    future.set_exception(RpcError(error.get("code")))
                elif isinstance(result := row.get("result"), dict) and "error" not in row:
                    if settled is not None:
                        settled(result)
                    future.set_result(result)
                else:
                    break
        except (ValueError, RecursionError, OSError, asyncio.QueueFull):
            pass
        finally:
            self._abort()

    def _retire(self, key: int | str, task: asyncio.Task[None]) -> None:
        self._incoming.pop(key, None)
        if not task.cancelled():
            task.exception()

    async def close(self) -> None:
        self._abort()
        self._loop.cancel()
        self._writer.transport.abort()
        tasks = [self._loop, *(row.task for row in self._incoming.values() if row.task is not None)]
        _, remaining = await asyncio.wait(tasks, timeout=1)
        if remaining:
            raise HarnessUnavailable("connection", "AGY ACP handlers did not quiesce")


async def _discard(reader: asyncio.StreamReader) -> None:
    while await reader.read(65536):
        pass


async def _shutdown(process: asyncio.subprocess.Process, rpc: Rpc) -> None:
    try:
        await rpc.close()
    finally:
        # A leader exiting is not proof its process group is gone. Signal descendants even then.
        assert process.stdout is not None
        drain = asyncio.create_task(_discard(process.stdout))
        try:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), 1)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            try:
                await asyncio.wait_for(process.wait(), 1)
                await asyncio.wait_for(asyncio.shield(drain), 1)
            except asyncio.TimeoutError as exc:
                raise HarnessUnavailable("connection", "Could not stop the AGY ACP worker") from exc
        finally:
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)


@asynccontextmanager
async def connect(binary: str, cwd: Path, env: dict[str, str], handle: Handler) -> AsyncIterator[Rpc]:
    if os.name != "posix":
        raise HarnessUnavailable("unavailable", "AGY requires POSIX process and stdio isolation")
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            "acp",
            "--stdio",
            "--sandbox",
            "--process-per-session",
            "--disable-telemetry",
            "--include-default-customizations=false",
            env=env,
            cwd=cwd,
            start_new_session=True,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=_LIMIT,
        )
    except OSError as exc:
        raise HarnessUnavailable("unavailable", "Could not start local agy acp") from exc
    assert process.stdout is not None and process.stdin is not None
    rpc = Rpc(process.stdout, process.stdin, handle)
    try:
        yield rpc
    finally:
        task = asyncio.create_task(_shutdown(process, rpc))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
