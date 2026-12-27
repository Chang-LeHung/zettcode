"""Ordered, bounded ACP stdio transport for one AGY child."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any, TypeGuard
from unicodedata import category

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
_STDERR_MAX_BYTES = 4096
_STDERR_MAX_LINES = 40
_STDERR_EXCERPT_CHARS = 512
_ERROR_MESSAGE_LIMIT = 256
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")


def sanitize_diagnostic(value: object, *, limit: int = _ERROR_MESSAGE_LIMIT) -> str:
    """Return a single-line, control-character-free, bounded diagnostic string."""
    if not isinstance(value, str):
        return ""
    stripped = _ANSI_RE.sub("", value)
    cleaned = "".join(" " if category(ch).startswith("C") else ch for ch in stripped)
    compact = " ".join(cleaned.split())
    if not compact:
        return ""
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)].rstrip() + "…"


class _StderrTail:
    """Continuously drain subprocess stderr while retaining only a bounded tail."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        *,
        max_bytes: int = _STDERR_MAX_BYTES,
        max_lines: int = _STDERR_MAX_LINES,
    ) -> None:
        self._reader = reader
        self._max_bytes = max_bytes
        self._max_lines = max_lines
        self._buf = bytearray()
        self._task = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        try:
            while chunk := await self._reader.read(4096):
                if len(chunk) >= self._max_bytes:
                    self._buf = bytearray(chunk[-self._max_bytes :])
                else:
                    self._buf.extend(chunk)
                    overflow = len(self._buf) - self._max_bytes
                    if overflow > 0:
                        del self._buf[:overflow]
        except (OSError, asyncio.CancelledError):
            pass

    def excerpt(self, *, max_chars: int = _STDERR_EXCERPT_CHARS) -> str:
        if not self._buf:
            return ""
        text = self._buf.decode("utf-8", errors="replace")
        lines = [clean for raw in text.splitlines() if (clean := sanitize_diagnostic(raw, limit=self._max_bytes))]
        if not lines:
            return ""
        joined = " | ".join(lines[-self._max_lines :])
        if len(joined) <= max_chars:
            return joined
        return "…" + joined[-(max_chars - 1) :].lstrip()

    async def settle(self, timeout: float = 0.05) -> None:
        if self._task.done():
            return
        with suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(self._task), timeout=timeout)

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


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
    def __init__(self, code: object, message: object = None) -> None:
        self.code = code
        self.message = sanitize_diagnostic(message, limit=_ERROR_MESSAGE_LIMIT)
        detail = f": {self.message}" if self.message else ""
        super().__init__(f"AGY ACP request failed ({code if type(code) is int else 'unknown code'}){detail}")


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
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handle: Handler,
        *,
        stderr: asyncio.StreamReader | None = None,
        process: asyncio.subprocess.Process | None = None,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._handle = handle
        self._stderr = _StderrTail(stderr) if stderr is not None else None
        self._process = process
        self._serial = 0
        self._outgoing: dict[int, tuple[asyncio.Future[Json], Settlement | None]] = {}
        self._incoming: dict[int | str, _Incoming] = {}
        self._closed = False
        self._loop = asyncio.create_task(self._read())

    @property
    def closed(self) -> bool:
        return self._closed or (self._process is not None and self._process.returncode is not None)

    def stderr_excerpt(self) -> str:
        return self._stderr.excerpt() if self._stderr is not None else ""

    def _disconnect_message(self, base: str) -> str:
        parts: list[str] = []
        code = self._process.returncode if self._process is not None else None
        if code is not None and code != 0:
            parts.append(f"exit {code}")
        excerpt = self.stderr_excerpt()
        if excerpt:
            parts.append(f"stderr: {excerpt}")
        return f"{base} ({'; '.join(parts)})" if parts else base

    async def _send(self, row: Json, *, sent: Callable[[], None] | None = None) -> None:
        if self._closed:
            raise HarnessUnavailable("connection", self._disconnect_message("AGY's ACP connection closed"))
        wire = json.dumps({"jsonrpc": "2.0", **row}, ensure_ascii=True, allow_nan=False).encode() + b"\n"
        if len(wire) > _LIMIT:
            raise HarnessUnavailable("configuration", "AGY ACP request exceeds the frame limit")
        self._writer.write(wire)
        if sent is not None:
            sent()
        try:
            await asyncio.wait_for(self._writer.drain(), 2)
        except (OSError, asyncio.TimeoutError) as exc:
            message = self._disconnect_message("AGY stopped accepting ACP frames")
            self._abort()
            raise HarnessUnavailable("connection", message) from exc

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
        message = self._disconnect_message("AGY's ACP stream closed or was malformed")
        for future, settled in self._outgoing.values():
            if not future.done():
                if settled is not None:
                    settled(None)
                future.set_exception(HarnessUnavailable("connection", message))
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
                    future.set_exception(RpcError(error.get("code"), error.get("message")))
                elif isinstance(result := row.get("result"), dict) and "error" not in row:
                    if settled is not None:
                        settled(result)
                    future.set_result(result)
                else:
                    break
        except (ValueError, RecursionError, OSError, asyncio.QueueFull):
            pass
        finally:
            if not self._closed:
                if self._stderr is not None:
                    await self._stderr.settle()
                if self._process is not None and self._process.returncode is None:
                    with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                        await asyncio.wait_for(self._process.wait(), timeout=0.05)
            self._abort()

    def _retire(self, key: int | str, task: asyncio.Task[None]) -> None:
        self._incoming.pop(key, None)
        if not task.cancelled():
            task.exception()

    async def close(self) -> None:
        self._abort()
        self._loop.cancel()
        transport = self._writer.transport
        if not getattr(transport, "is_closing", lambda: False)():
            transport.abort()
        tasks = [self._loop, *(row.task for row in self._incoming.values() if row.task is not None)]
        _, remaining = await asyncio.wait(tasks, timeout=1)
        if self._stderr is not None:
            await self._stderr.close()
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
        drains = [asyncio.create_task(_discard(process.stdout))]
        if process.stderr is not None:
            drains.append(asyncio.create_task(_discard(process.stderr)))
        try:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), 1)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            try:
                await asyncio.wait_for(process.wait(), 1)
                await asyncio.wait_for(asyncio.shield(asyncio.gather(*drains)), 1)
            except asyncio.TimeoutError as exc:
                raise HarnessUnavailable("connection", "Could not stop the AGY ACP worker") from exc
        finally:
            for drain in drains:
                drain.cancel()
            await asyncio.gather(*drains, return_exceptions=True)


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
            stderr=asyncio.subprocess.PIPE,
            limit=_LIMIT,
        )
    except OSError as exc:
        raise HarnessUnavailable("unavailable", "Could not start local agy acp") from exc
    assert process.stdout is not None and process.stdin is not None and process.stderr is not None
    rpc = Rpc(process.stdout, process.stdin, handle, stderr=process.stderr, process=process)
    try:
        yield rpc
    finally:
        task = asyncio.create_task(_shutdown(process, rpc))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
