"""Subprocess worker pool for multi-workspace native sessions over ``zettcode-server stdio``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("zettcode.terminal.workers")


class StdioServerError(RuntimeError):
    """Raised when a ``zettcode-server stdio`` request fails at the API or transport level."""

    def __init__(self, message: str, *, status: int = 500, code: str = "internal") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True, slots=True)
class StdioReply:
    """Non-streaming JSON-RPC reply envelope from ``zettcode-server stdio``."""

    status: int
    body: Any


class StdioTransport(ABC):
    """Abstract line-based JSON-RPC transport to one workspace server process."""

    @abstractmethod
    async def start(self) -> None:
        """Start the underlying transport and prepare I/O streams."""

    @abstractmethod
    async def write_line(self, payload: bytes) -> None:
        """Write one newline-terminated UTF-8 JSON line to the server."""

    @abstractmethod
    async def read_line(self) -> bytes:
        """Read the next line from the server, or ``b''`` on EOF."""

    @abstractmethod
    async def close(self) -> None:
        """Shut down the transport and release its process resources."""


_MAX_STDIO_LINE = 64 * 1024 * 1024


class SubprocessStdioTransport(StdioTransport):
    """Spawns ``python -m zettcode.server.cli stdio`` for a single workspace."""

    def __init__(
        self,
        workspace: Path,
        *,
        config_path: Path | None = None,
        permission: str | None = None,
        executable: str = sys.executable,
    ) -> None:
        self.workspace = workspace
        self.config_path = config_path
        self.permission = permission
        self.executable = executable
        self._process: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: list[str] = []
        self._start_lock = asyncio.Lock()

    async def start(self) -> None:
        async with self._start_lock:
            if self._process is not None:
                return
            args = [self.executable, "-m", "zettcode.server.cli", "stdio", "--workspace", str(self.workspace)]
            if self.config_path is not None:
                args.extend(["--config", str(self.config_path)])
            if self.permission is not None:
                args.extend(["--permission", self.permission])
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=_MAX_STDIO_LINE,
                )
            except OSError as error:
                raise StdioServerError(f"Could not start workspace worker: {error}", code="transport") from error
            self._process = process
            if process.stderr is not None:
                self._stderr_task = asyncio.create_task(self._drain_stderr(process.stderr, self._stderr_tail))

    @staticmethod
    async def _drain_stderr(stream: asyncio.StreamReader, tail: list[str]) -> None:
        try:
            while chunk := await stream.readline():
                text = chunk.decode("utf-8", "replace").rstrip()
                logger.debug("worker.stderr: %s", text)
                if text:
                    tail.append(text)
                    del tail[:-10]
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    @property
    def stderr_detail(self) -> str:
        """Return recent non-empty stderr lines from the worker process, if any."""
        return "; ".join(self._stderr_tail[-3:])

    async def write_line(self, payload: bytes) -> None:
        if self._process is None or self._process.stdin is None:
            raise StdioServerError("Worker stdin is not open", code="transport")
        try:
            self._process.stdin.write(payload)
            await self._process.stdin.drain()
        except OSError as error:
            raise StdioServerError(f"Workspace worker write failed: {error}", code="transport") from error

    async def read_line(self) -> bytes:
        if self._process is None or self._process.stdout is None:
            return b""
        return await self._process.stdout.readline()

    async def close(self) -> None:
        process, self._process = self._process, None
        stderr_task, self._stderr_task = self._stderr_task, None
        if process is None:
            return
        try:
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=0.25)
            except asyncio.TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=0.25)
                except asyncio.TimeoutError:
                    process.kill()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(process.wait(), timeout=0.25)
        finally:
            # Ensure even an outer CancelledError / shutdown timeout never leaks an orphaned worker subprocess.
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    process.kill()
            if stderr_task is not None:
                if not stderr_task.done():
                    stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.gather(stderr_task, return_exceptions=True)


TransportFactory = Callable[[Path, Path | None], StdioTransport]


def _default_transport(workspace: Path, config_path: Path | None) -> StdioTransport:
    return SubprocessStdioTransport(workspace, config_path=config_path)


class StdioServerClient:
    """Concurrent JSON-RPC 2.0 client over one workspace's ``zettcode-server stdio`` stream."""

    def __init__(self, transport: StdioTransport) -> None:
        self._transport = transport
        self._started = False
        self._closed = False
        self._failed: BaseException | None = None
        self._next_id = 0
        self._start_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._responses: dict[int, asyncio.Future[StdioReply]] = {}
        self._streams: dict[int, asyncio.Queue[tuple[str, dict[str, Any]] | None]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._inbox_task: asyncio.Task[None] | None = None

    @property
    def usable(self) -> bool:
        """Return whether this worker client is still alive and able to accept requests."""
        return not self._closed and self._failed is None and (self._reader_task is None or not self._reader_task.done())

    async def start(self) -> None:
        async with self._start_lock:
            if self._started or self._closed or self._failed is not None:
                return
            try:
                await self._transport.start()
            except OSError as error:
                err = StdioServerError(f"Could not start workspace worker: {error}", code="transport")
                self._failed = err
                raise err from error
            if self._closed:
                await self._transport.close()
                return
            self._started = True
            self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            while not self._closed:
                raw = await self._transport.read_line()
                if not raw:
                    break
                try:
                    frame = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    logger.warning("worker.invalid_json")
                    continue
                if not isinstance(frame, dict):
                    continue
                self._dispatch_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - reader failures surface to pending waiters
            logger.exception("worker.reader_failed")
        finally:
            detail = getattr(self._transport, "stderr_detail", "")
            msg = f"Workspace worker stream closed ({detail})" if detail else "Workspace worker stream closed"
            err = StdioServerError(msg, code="transport")
            if self._failed is None:
                self._failed = err
            self._fail_all(err)

    def _dispatch_frame(self, frame: dict[str, Any]) -> None:
        if frame.get("method") == "event":
            params = frame.get("params")
            if not isinstance(params, dict):
                return
            req_id = params.get("id")
            if isinstance(req_id, int) and (queue := self._streams.get(req_id)) is not None:
                event = str(params.get("event", "event"))
                data = params.get("data")
                queue.put_nowait((event, data if isinstance(data, dict) else {}))
            return

        req_id = frame.get("id")
        if not isinstance(req_id, int):
            return
        future = self._responses.pop(req_id, None)
        queue = self._streams.get(req_id)
        if "error" in frame:
            err = frame["error"]
            msg = err.get("message", "RPC error") if isinstance(err, dict) else str(err)
            error = StdioServerError(str(msg), code="rpc")
            if future is not None and not future.done():
                future.set_exception(error)
            if queue is not None:
                queue.put_nowait(("error", {"type": "error", "error": "rpc", "message": str(msg)}))
                queue.put_nowait(None)
            return

        result = frame.get("result")
        if not isinstance(result, dict):
            reply = StdioReply(500, None)
        else:
            reply = StdioReply(int(result.get("status", 500)), result.get("body"))
        if future is not None and not future.done():
            future.set_result(reply)
        if queue is not None:
            if reply.status >= 400:
                msg = (
                    str(reply.body.get("message", "Request failed"))
                    if isinstance(reply.body, dict)
                    else f"HTTP {reply.status}"
                )
                code = str(reply.body.get("error", "invalid")) if isinstance(reply.body, dict) else "invalid"
                queue.put_nowait(("error", {"type": "error", "error": code, "message": msg}))
            queue.put_nowait(None)

    def _fail_all(self, error: BaseException) -> None:
        for req_id, future in list(self._responses.items()):
            self._responses.pop(req_id, None)
            if not future.done():
                future.set_exception(error)
        for queue in self._streams.values():
            queue.put_nowait(("error", {"type": "error", "error": "transport", "message": str(error)}))
            queue.put_nowait(None)

    def _allocate_id(self) -> int:
        if self._closed:
            raise StdioServerError("Workspace worker is closed", code="closed")
        if self._failed is not None:
            raise StdioServerError(str(self._failed), code="transport")
        self._next_id += 1
        return self._next_id

    async def _send_rpc(self, req_id: int, method: str, path: str, body: object | None = None) -> None:
        if self._closed:
            raise StdioServerError("Workspace worker is closed", code="closed")
        if self._failed is not None:
            raise StdioServerError(str(self._failed), code="transport")
        await self.start()
        if self._closed:
            raise StdioServerError("Workspace worker is closed", code="closed")
        if self._failed is not None:
            raise StdioServerError(str(self._failed), code="transport")
        params: dict[str, Any] = {"method": method, "path": path}
        if body is not None:
            params["body"] = body
        envelope = {"jsonrpc": "2.0", "id": req_id, "method": "request", "params": params}
        line = (json.dumps(envelope, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            async with self._write_lock:
                await self._transport.write_line(line)
        except OSError as error:
            err = StdioServerError(f"Workspace worker write failed: {error}", code="transport")
            if self._failed is None:
                self._failed = err
            raise err from error

    async def _send_cancel_rpc(self, target_req_id: int) -> None:
        """Best-effort JSON-RPC cancel for an abandoned/interrupted streaming request."""
        if not self.usable or not self._started:
            return
        try:
            cancel_id = self._allocate_id()
            envelope = {"jsonrpc": "2.0", "id": cancel_id, "method": "cancel", "params": {"id": target_req_id}}
            line = (json.dumps(envelope, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
            async with self._write_lock:
                await asyncio.wait_for(self._transport.write_line(line), timeout=1.0)
        except Exception:  # noqa: BLE001 - best-effort stream cancellation
            pass

    async def request(
        self, method: str, path: str, body: object | None = None, *, timeout: float | None = 60.0
    ) -> StdioReply:
        """Send a non-streaming request and return its HTTP-shaped reply."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[StdioReply] = loop.create_future()
        req_id = self._allocate_id()
        # Register before awaiting send so an immediate reply during write yield is never dropped.
        self._responses[req_id] = future
        try:
            await self._send_rpc(req_id, method, path, body)
            if timeout is not None:
                try:
                    reply = await asyncio.wait_for(future, timeout=timeout)
                except asyncio.TimeoutError as error:
                    await self._send_cancel_rpc(req_id)
                    raise StdioServerError(f"Workspace worker timed out on {method} {path}", code="timeout") from error
            else:
                reply = await future
        except asyncio.CancelledError:
            if self.usable:
                asyncio.ensure_future(self._send_cancel_rpc(req_id))
            raise
        finally:
            self._responses.pop(req_id, None)
        if reply.status >= 400:
            msg = (
                str(reply.body.get("message", f"HTTP {reply.status}"))
                if isinstance(reply.body, dict)
                else f"HTTP {reply.status}"
            )
            code = str(reply.body.get("error", "invalid")) if isinstance(reply.body, dict) else "invalid"
            raise StdioServerError(msg, status=reply.status, code=code)
        return reply

    async def stream(
        self, method: str, path: str, body: object | None = None
    ) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
        """Send a streaming SSE-over-stdio request and yield ``(event_name, payload)`` pairs."""
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        req_id = self._allocate_id()
        self._streams[req_id] = queue
        completed = False
        try:
            await self._send_rpc(req_id, method, path, body)
            while True:
                item = await queue.get()
                if item is None:
                    completed = True
                    break
                yield item
        finally:
            self._streams.pop(req_id, None)
            if not completed and self.usable:
                asyncio.ensure_future(self._send_cancel_rpc(req_id))

    async def new_session(
        self,
        *,
        title: str | None = None,
        pin: bool = False,
        mode: str | None = None,
        bot_id: str | None = None,
    ) -> str:
        """Create a fresh session in this workspace and return its id."""
        payload: dict[str, Any] = {}
        if title:
            payload["title"] = title
        if pin:
            payload["pin"] = True
        if mode:
            payload["mode"] = mode
        if bot_id:
            payload["bot_id"] = bot_id
        reply = await self.request("POST", "/sessions", payload or None)
        assert isinstance(reply.body, dict)
        return str(reply.body["id"])

    async def open_session(self, session_id: str, *, pin: bool = False) -> dict[str, Any]:
        """Open a stored session on this workspace worker, optionally pinning its slot under the same lock."""
        reply = await self.request("POST", f"/sessions/{session_id}/open", {"pin": True} if pin else None)
        return reply.body if isinstance(reply.body, dict) else {}

    async def set_session_mode(
        self,
        session_id: str,
        mode: str,
        *,
        bot_id: str | None = None,
    ) -> dict[str, Any]:
        """Update the operating mode and optional Bot identity of a session on this workspace worker."""
        payload: dict[str, Any] = {"mode": mode, "bot_id": bot_id}
        reply = await self.request("POST", f"/sessions/{session_id}/mode", payload)
        return reply.body if isinstance(reply.body, dict) else {}

    async def close_session(self, session_id: str) -> bool:
        """Release the worker slot and OS lock for ``session_id`` when idle."""
        reply = await self.request("POST", f"/sessions/{session_id}/close", timeout=2.0)
        return bool(isinstance(reply.body, dict) and reply.body.get("closed"))

    async def delete_session(self, session_id: str) -> bool:
        """Permanently delete a stored session on this workspace worker."""
        reply = await self.request("DELETE", f"/sessions/{session_id}", timeout=15.0)
        return bool(isinstance(reply.body, dict) and reply.body.get("deleted"))

    async def pin_session(self, session_id: str) -> bool:
        """Keep ``session_id``'s worker slot open while the caller holds it, even when idle and aside."""
        reply = await self.request("POST", f"/sessions/{session_id}/pin", timeout=2.0)
        return bool(isinstance(reply.body, dict) and reply.body.get("pinned"))

    async def unpin_session(self, session_id: str) -> bool:
        """Stop pinning ``session_id`` so an idle slot can be tidied."""
        reply = await self.request("POST", f"/sessions/{session_id}/unpin", timeout=2.0)
        return bool(isinstance(reply.body, dict) and reply.body.get("pinned"))

    async def current_session(self, session_id: str | None = None) -> dict[str, Any]:
        """Inspect ``session_id`` (or current slot) status including lock state without mutating current."""
        from urllib.parse import urlencode

        suffix = f"?{urlencode({'session_id': session_id})}" if session_id else ""
        reply = await self.request("GET", f"/sessions/current{suffix}")
        return reply.body if isinstance(reply.body, dict) else {}

    async def session_state(self, session_id: str) -> dict[str, Any]:
        """Probe ``session_id``'s lock and live state without opening a conversation the server has no slot for."""
        from urllib.parse import quote

        reply = await self.request("GET", f"/sessions/{quote(session_id, safe='')}/state")
        return reply.body if isinstance(reply.body, dict) else {}

    def run_prompt(
        self,
        session_id: str,
        text: str,
        *,
        images: Sequence[Mapping[str, str]] = (),
        mentions: bool = True,
        instructions: str | None = None,
        cache: str | None = None,
        approvals_mode: str = "ask",
        questions_mode: str = "ask",
        answer_timeout: float | None = None,
    ) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
        """Stream a prompt turn targeted explicitly at ``session_id``."""
        body: dict[str, Any] = {
            "session_id": session_id,
            "text": text,
            "mentions": mentions,
            "approvals": {"mode": approvals_mode},
            "questions": questions_mode,
            "answer_timeout": answer_timeout,
        }
        if images:
            body["images"] = [dict(item) for item in images]
        if instructions is not None:
            body["instructions"] = instructions
        if cache is not None:
            body["cache"] = cache
        return self.stream("POST", "/prompts", body)

    def resume_run(
        self,
        session_id: str,
        *,
        approvals_mode: str = "ask",
        questions_mode: str = "ask",
        answer_timeout: float | None = None,
    ) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
        """Continue an interrupted turn on ``session_id`` via ``POST /runs/resume``."""
        body: dict[str, Any] = {
            "session_id": session_id,
            "approvals": {"mode": approvals_mode},
            "questions": questions_mode,
            "answer_timeout": answer_timeout,
        }
        return self.stream("POST", "/runs/resume", body)

    def ask_side_question_stream(
        self, question: str, *, session_id: str | None = None, ephemeral: bool = False
    ) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
        """Stream a ``/btw`` side question targeted explicitly at ``session_id`` (or isolated ephemeral lane)."""
        body: dict[str, Any] = {"question": question}
        if session_id is not None:
            body["session_id"] = session_id
        if ephemeral:
            body["ephemeral"] = True
        return self.stream("POST", "/sessions/current/ask/stream", body)

    async def ask_ephemeral_side(self, question: str, *, timeout: float | None = None) -> str:
        """Run an isolated ephemeral prompt in this worker's workspace without touching any session slot."""
        body: dict[str, Any] = {"question": question, "ephemeral": True}
        if timeout is not None:
            body["timeout"] = timeout
        rpc_timeout = (timeout + 5.0) if timeout is not None else 60.0
        reply = await self.request("POST", "/sessions/current/ask", body, timeout=rpc_timeout)
        return str(reply.body.get("answer", "")) if isinstance(reply.body, dict) else ""

    async def resolve_approval(self, session_id: str, call_id: str, approve: bool, remember: bool = False) -> bool:
        """Send an approval answer to ``session_id``."""
        reply = await self.request(
            "POST",
            "/runs/approvals",
            {"session_id": session_id, "call_id": call_id, "approve": approve, "remember": remember},
        )
        return bool(isinstance(reply.body, dict) and reply.body.get("resolved"))

    async def resolve_question(self, session_id: str, call_id: str, answer: str | None) -> bool:
        """Send an ``ask_user`` answer (or ``None`` to decline) to ``session_id``."""
        reply = await self.request(
            "POST",
            "/runs/questions",
            {"session_id": session_id, "call_id": call_id, "answer": answer},
        )
        return bool(isinstance(reply.body, dict) and reply.body.get("resolved"))

    async def steer(
        self,
        session_id: str,
        text: str,
        *,
        images: Sequence[Mapping[str, str]] = (),
        mentions: bool = True,
    ) -> str | None:
        """Steer a running turn on ``session_id``."""
        body: dict[str, Any] = {"session_id": session_id, "text": text, "mentions": mentions}
        if images:
            body["images"] = [dict(item) for item in images]
        reply = await self.request("POST", "/runs/steer", body)
        if isinstance(reply.body, dict) and reply.body.get("steered"):
            chosen = reply.body.get("text")
            return str(chosen) if chosen is not None else text
        return None

    async def get_settings(self, session_id: str | None = None) -> dict[str, Any]:
        """Inspect effective runtime settings for ``session_id`` (or current slot) via ``GET /settings``."""
        from urllib.parse import urlencode

        suffix = f"?{urlencode({'session_id': session_id})}" if session_id else ""
        reply = await self.request("GET", f"/settings{suffix}")
        return reply.body if isinstance(reply.body, dict) else {}

    async def patch_settings(
        self,
        *,
        session_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission: str | None = None,
        harness: str | None = None,
        compact_percent: float | None = None,
    ) -> dict[str, Any]:
        """Apply per-session runtime settings on the workspace worker via ``PATCH /settings``."""
        payload: dict[str, Any] = {}
        if session_id is not None:
            payload["session_id"] = session_id
        if model is not None:
            payload["model"] = model
        if effort is not None:
            payload["effort"] = effort
        if permission is not None:
            payload["permission"] = permission
        if harness is not None:
            payload["harness"] = harness
        if compact_percent is not None:
            payload["compact_percent"] = compact_percent
        if not payload or (len(payload) == 1 and "session_id" in payload):
            return {}
        reply = await self.request("PATCH", "/settings", payload)
        return reply.body if isinstance(reply.body, dict) else {}

    async def cancel(self, session_id: str) -> bool:
        """Cancel the running turn on ``session_id``."""
        reply = await self.request("POST", f"/runs/cancel?session_id={session_id}", timeout=2.0)
        return bool(isinstance(reply.body, dict) and reply.body.get("cancelled"))

    def answer_message(self, session_id: str, message_id: str) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
        """Run an incoming broker message on ``session_id``."""
        return self.stream("POST", f"/messages/{message_id}?session_id={session_id}")

    def start_inbox_watch(
        self,
        on_message: Callable[[str, dict[str, Any]], None],
        *,
        on_closed: Callable[[], None] | None = None,
    ) -> None:
        """Subscribe to incoming broker messages across all open slots of this worker."""
        if self._inbox_task is not None and not self._inbox_task.done():
            return

        async def _watch() -> None:
            try:
                async for event, payload in self.stream("GET", "/messages/stream"):
                    if event == "message":
                        owner = payload.get("session_id")
                        if isinstance(owner, str) and owner:
                            on_message(owner, payload)
            except asyncio.CancelledError:
                raise
            except StdioServerError:
                if not self._closed:
                    logger.debug("worker.inbox_watch_ended")
            finally:
                if on_closed is not None:
                    on_closed()

        self._inbox_task = asyncio.create_task(_watch())

    async def aclose(self) -> None:
        """Stop reader/inbox tasks and terminate the workspace server process."""
        if self._closed:
            await self._transport.close()
            return
        self._closed = True
        for task in (self._inbox_task, self._reader_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._inbox_task, self._reader_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._inbox_task = None
        self._reader_task = None
        self._fail_all(StdioServerError("Workspace worker closed", code="closed"))
        await self._transport.close()


class WorkspaceWorkerPool:
    """Lazy registry of ``StdioServerClient`` instances, one per active workspace path."""

    def __init__(
        self,
        *,
        config_path: Path | None = None,
        permission: str | None = None,
        transport_factory: TransportFactory | None = None,
        on_worker_started: Callable[[Path, StdioServerClient], None] | None = None,
    ) -> None:
        self.config_path = config_path
        self.permission = permission
        self._on_worker_started = on_worker_started
        if transport_factory is not None:
            self._transport_factory = transport_factory
        else:
            perm = permission
            self._transport_factory = lambda ws, cfg: SubprocessStdioTransport(ws, config_path=cfg, permission=perm)
        self._workers: dict[Path, StdioServerClient] = {}
        self._locks: dict[Path, asyncio.Lock] = {}
        self._warming: dict[Path, asyncio.Task[StdioServerClient]] = {}
        self._starting: dict[Path, StdioServerClient] = {}
        self._generations: dict[Path, int] = {}
        self._closed = False

    @staticmethod
    def normalize(workspace: Path) -> Path:
        return workspace.expanduser().resolve()

    def get(self, workspace: Path) -> StdioServerClient | None:
        """Return an already-started usable worker for ``workspace``, or ``None``."""
        worker = self._workers.get(self.normalize(workspace))
        return worker if worker is not None and worker.usable else None

    def warm(self, workspace: Path) -> asyncio.Task[StdioServerClient] | None:
        """Pre-spawn the ``StdioServerClient`` for ``workspace`` in the background without blocking.

        The background task also sends one authorized ``GET /settings`` so the server's routing and auth context is
        ready before the first session lock probe; a failed prewarm is logged and leaves the worker usable.
        """
        if self._closed:
            return None
        key = self.normalize(workspace)
        if (live := self._workers.get(key)) is not None and live.usable:
            return None
        existing = self._warming.get(key)
        if existing is not None and not existing.done():
            return existing
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None

        task = asyncio.create_task(self._warm_worker(key))

        def _done(done_task: asyncio.Task[StdioServerClient]) -> None:
            self._warming.pop(key, None)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    logger.debug("worker_pool.warm_failed workspace=%s error=%s", key, exc)

        task.add_done_callback(_done)
        self._warming[key] = task
        return task

    async def _warm_worker(self, key: Path) -> StdioServerClient:
        """Acquire the worker and warm the server's authenticated route context once before the first probe."""
        worker = await self.acquire(key)
        try:
            await worker.request("GET", "/settings", timeout=30.0)
        except Exception:  # noqa: BLE001 - prewarming is best effort and must not fail warm()
            logger.debug("worker_pool.prewarm_failed workspace=%s", key, exc_info=True)
        return worker

    async def acquire(self, workspace: Path) -> StdioServerClient:
        """Return a live ``StdioServerClient`` for ``workspace``, evicting dead workers and spawning fresh ones."""
        if self._closed:
            raise StdioServerError("Workspace worker pool is closed", code="closed")
        key = self.normalize(workspace)
        if (existing := self._workers.get(key)) is not None and existing.usable:
            return existing
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if self._closed:
                raise StdioServerError("Workspace worker pool is closed", code="closed")
            if (existing := self._workers.get(key)) is not None:
                if existing.usable:
                    return existing
                self._workers.pop(key, None)
                with contextlib.suppress(Exception):
                    await existing.aclose()
            gen = self._generations.get(key, 0)
            client = StdioServerClient(self._transport_factory(key, self.config_path))
            self._starting[key] = client
            try:
                await client.start()
                if self._closed or self._generations.get(key, 0) != gen or not client.usable:
                    raise StdioServerError("Workspace worker was closed during startup", code="closed")
            except BaseException:
                with contextlib.suppress(Exception):
                    await client.aclose()
                raise
            finally:
                if self._starting.get(key) is client:
                    self._starting.pop(key, None)
            self._workers[key] = client
            if self._on_worker_started is not None:
                self._on_worker_started(key, client)
            return client

    async def close_workspace(self, workspace: Path) -> None:
        """Close the worker for ``workspace`` if one is open, racing safely with any in-flight ``acquire``."""
        key = self.normalize(workspace)
        self._generations[key] = self._generations.get(key, 0) + 1
        warming = self._warming.pop(key, None)
        if warming is not None and not warming.done():
            warming.cancel()
            await asyncio.gather(warming, return_exceptions=True)
        starting = self._starting.pop(key, None)
        if starting is not None:
            with contextlib.suppress(Exception):
                await starting.aclose()
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            worker = self._workers.pop(key, None)
            if worker is not None:
                with contextlib.suppress(Exception):
                    await worker.aclose()

    async def close_all(self) -> None:
        """Gracefully close every running workspace worker."""
        self._closed = True
        warming = [task for task in self._warming.values() if not task.done()]
        self._warming.clear()
        for task in warming:
            task.cancel()
        if warming:
            await asyncio.gather(*warming, return_exceptions=True)
        starting = list(self._starting.values())
        self._starting.clear()
        workers = list(self._workers.values())
        self._workers.clear()
        targets = (*starting, *workers)
        if targets:
            await asyncio.gather(*(target.aclose() for target in targets), return_exceptions=True)
