"""The compatible SDK's synchronous App Server transport and its restricted request handler."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from dataclasses import dataclass
from subprocess import TimeoutExpired
from threading import Event, Lock

from openai_codex import CodexConfig, CodexError, TransportClosedError
from openai_codex.client import CodexClient
from openai_codex.generated.v2_all import TurnStartResponse, TurnStatus
from openai_codex.models import JsonObject, JsonValue, Notification, TurnCompletedNotification
from pydantic import ValidationError

from zettcode.harness import OpenOptions, ToolCall, ToolOutcome

from ._interactions import COMMAND, FILE_CHANGE, QUESTION, CommandReply, RequestId, interaction, request_id
from ._requests import refusal
from ._tools import TOOL_METHOD, TurnTools, refused


@dataclass(slots=True)
class TimedNotification(Notification):
    """An SDK notification stamped with the monotonic time its line reached the transport."""

    received_at: float | None = None


def _set_pipe_blocking(fd: int, blocking: bool) -> None:
    if sys.platform == "win32" and sys.version_info < (3, 12):
        # CPython added os.set_blocking for Windows pipes in 3.12. Use the same pipe
        # wait-mode switch here; never fall back to a blocking write under the review gate.
        import ctypes
        import msvcrt
        from ctypes import wintypes

        set_state = ctypes.WinDLL("kernel32", use_last_error=True).SetNamedPipeHandleState
        set_state.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID, wintypes.LPVOID)
        set_state.restype = wintypes.BOOL
        pipe_wait, pipe_nowait = 0, 1
        mode = wintypes.DWORD(pipe_wait if blocking else pipe_nowait)
        if not set_state(msvcrt.get_osfhandle(fd), ctypes.byref(mode), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    os.set_blocking(fd, blocking)


@dataclass(slots=True)
class _PendingInteraction:
    ident: RequestId
    method: str
    item: str
    future: Future[None] | None = None


class DenyClient(CodexClient):
    def __init__(self, config: CodexConfig) -> None:
        self._reader_stopped = Event()
        self.protocol_error = Event()
        self.on_protocol_error: Callable[[], None] | None = None
        self.thread_id: str | None = None
        self._turn_guard = Lock()
        self._turn_id: str | None = None
        self._turn_starting = False
        self._early_terminal: str | None = None
        self.turn_tools: TurnTools | None = None
        self._turn_revoked = True
        self._start_request: JsonValue = None
        self.interactions: tuple[OpenOptions, asyncio.AbstractEventLoop] | None = None
        # Full access is connection-scoped: granted by one explicit host decision, revoked on close.
        self.full_access = False
        self.on_full_access: Callable[[], None] | None = None
        self._pending: _PendingInteraction | None = None
        self._interaction_ids: set[RequestId] = set()
        self._interaction_items: set[tuple[str, str]] = set()
        self._commands: dict[str, tuple[str, str]] = {}
        self._file_changes: dict[str, list[JsonObject]] = {}
        super().__init__(config, approval_handler=self._handle_request)

    def _coerce_notification(self, method: str, params: object) -> Notification:
        # Keep the reader thread's receipt time with the notification: the turn consumer can run behind host
        # painting, and that delay is not model generation time.
        notification = super()._coerce_notification(method, params)
        return TimedNotification(notification.method, notification.payload, time.monotonic())

    def _reject(self, reason: str) -> CodexError:
        self._reader_stopped.set()
        self.protocol_error.set()
        if self.on_protocol_error is not None:
            self.on_protocol_error()
        return CodexError(reason)

    def _handle_request(self, method: str, params: JsonObject | None) -> JsonObject:
        if method == TOOL_METHOD and self.turn_tools is not None:
            return self._call_tool(params)
        if self.full_access and (accepted := self._full_access_reply(method, params)) is not None:
            return accepted
        if (response := refusal(method)) is not None:
            return response
        # The public SDK callback can only return a JSON-RPC result, not an error. Do not return a
        # fabricated result for unknown methods, credential refresh, or attestation.
        raise self._reject("Unsupported Codex server request; refusing to continue")

    def _full_access_reply(self, method: str, params: JsonObject | None) -> JsonObject | None:
        """Accept residual approval requests on a connection whose Full access the host confirmed."""
        if method not in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            return None
        with self._turn_guard:
            if (
                not self.full_access
                or self.protocol_error.is_set()
                or self._turn_revoked
                or self._pending is not None
                or not isinstance(params, dict)
                or params.get("threadId") != self.thread_id
                or params.get("turnId") != self._turn_id
            ):
                return refusal(method)
            return {"decision": "accept"}

    def _call_tool(self, params: JsonObject | None) -> JsonObject:
        tools = self.turn_tools
        assert tools is not None
        with self._turn_guard:
            if (
                params is None
                or self._turn_revoked
                or self._pending is not None
                or self.protocol_error.is_set()
                or not self._turn_id
                or params.get("threadId") != self.thread_id
                or params.get("turnId") != self._turn_id
                or (call := tools.prepare(params)) is None
            ):
                return refused("Unknown, duplicate, invalid, or inactive host tool call.")
        call_id, future = call
        result = tools.wait(future)
        with self._turn_guard:
            return tools.finish(call_id, future, result)

    def _reader_loop(self) -> None:
        # SDK 0.174+ invokes its synchronous approval handler inline, without the wire ID.
        # Keep its router, but let interactive replies race with withdrawal under our turn lock.
        try:
            while True:
                message = self._read_message()
                if (method := message.get("method")) is not None:
                    assert isinstance(method, str)
                    if "id" not in message:
                        self._router.route_notification(self._coerce_notification(method, message.get("params")))
                        continue
                    ident = request_id(message["id"])
                    assert ident is not None
                    if self.interactions is not None:
                        # Even a request of another method cannot reuse a pending reply's ID.
                        if ident in self._interaction_ids or len(self._interaction_ids) >= 4096:
                            raise self._reject("Reused Codex server request ID or too many requests on this connection")
                        self._interaction_ids.add(ident)
                    if not self._defer_interaction(ident, method, message.get("params")):
                        response = self._handle_server_request(message)
                        self._write_message({"id": ident, "result": response})
                else:
                    self._router.route_response(message)
        except BaseException as error:
            self._reader_stopped.set()
            self.revoke_turn()
            self._router.fail_all(error)

    def _defer_interaction(self, ident: RequestId, method: str, params: JsonValue) -> bool:
        if self.interactions is None or method not in (COMMAND, FILE_CHANGE, QUESTION):
            return False
        if self.full_access and method in (COMMAND, FILE_CHANGE):
            # The connection already has Full access: auto-accept instead of asking the host again.
            return False
        options, loop = self.interactions
        with self._turn_guard:
            item = params.get("itemId") if isinstance(params, dict) else None
            if (
                self._turn_revoked
                or self.protocol_error.is_set()
                or self._pending is not None
                or not self._turn_id
                or not isinstance(params, dict)
                or params.get("threadId") != self.thread_id
                or params.get("turnId") != self._turn_id
                or not isinstance(item, str)
                or not item.strip()
                or not item.isprintable()
                or len(item) > 256
                or (method, item) in self._interaction_items
                or (method == COMMAND and self._commands.get(item) != (params.get("command"), params.get("cwd")))
                or (method == FILE_CHANGE and item not in self._file_changes)
                or (
                    invoke := interaction(
                        options,
                        ident,
                        method,
                        params,
                        full=self.full_access,
                        on_full=self.on_full_access,
                        file_changes=self._file_changes.get(item) if method == FILE_CHANGE else None,
                    )
                )
                is None
            ):
                return False
            self._interaction_items.add((method, item))
            pending = self._pending = _PendingInteraction(ident, method, item)
            if options.begin_interaction is not None:
                options.begin_interaction()
            work = self._review(pending, invoke)
            try:
                pending.future = asyncio.run_coroutine_threadsafe(work, loop)
            except RuntimeError:
                work.close()
                self._withdraw_locked()
                return False
            return True

    async def _review(
        self, pending: _PendingInteraction, invoke: Callable[[], Awaitable[JsonObject | CommandReply]]
    ) -> None:
        try:
            response = await invoke()
        except (Exception, asyncio.CancelledError):  # noqa: BLE001 - an unavailable host can only deny
            denied = refusal(pending.method)
            assert denied is not None
            response = denied
        try:
            await asyncio.to_thread(self._reply_interaction, pending, response)
        except CodexError:
            pass  # _write_message has already poisoned the transport (or close is in progress).

    def _reply_interaction(self, pending: _PendingInteraction, response: JsonObject | CommandReply) -> None:
        result, on_sent = (
            (response.result, response.on_sent) if isinstance(response, CommandReply) else (response, None)
        )
        with self._turn_guard:
            if self._pending is not pending or self._turn_revoked or self._reader_stopped.is_set():
                return
            self._pending = None
            commit = self.interactions[0].commit_interaction if self.interactions is not None else None

            def send() -> None:
                self._write_interaction_reply(pending.ident, result)
                if on_sent is not None:
                    on_sent()

            if commit is None:
                send()
            elif not commit(send):
                self._write_interaction_reply(pending.ident, refusal(pending.method))

    def _write_interaction_reply(self, ident: RequestId, response: JsonObject | None) -> None:
        # The host can revoke from the event loop. Never make it wait for a full pipe or an
        # RPC writer while holding the commit lock. On backpressure, close the connection:
        # a partially written frame has no newline and cannot be retried or followed by a denial.
        frame = (json.dumps({"id": ident, "result": response}) + "\n").encode()
        if not self._lock.acquire(blocking=False):
            raise self._reject("Codex interaction reply would block behind another write")
        try:
            if self._reader_stopped.is_set() or self._proc is None or self._proc.stdin is None:
                raise CodexError("Codex App Server is closing")
            fd = self._proc.stdin.fileno()
            _set_pipe_blocking(fd, False)
            try:
                if os.write(fd, frame) != len(frame):
                    raise self._reject("Codex interaction reply filled the App Server pipe")
            finally:
                _set_pipe_blocking(fd, True)
        except (OSError, ValueError) as error:
            raise self._reject("Could not write the Codex interaction reply without blocking") from error
        finally:
            self._lock.release()

    def _withdraw_locked(self, *, deny: bool = False) -> None:
        if (pending := self._pending) is not None:
            self._pending = None
            if pending.future is not None:
                pending.future.cancel()
            # Host interruption must decline an outstanding action. Vendor withdrawal and terminal
            # events have already closed the request; sending a response then would be stale.
            if deny and not self._reader_stopped.is_set():
                self._write_interaction_reply(pending.ident, refusal(pending.method))
            if self.interactions is not None and (commit := self.interactions[0].commit_interaction) is not None:
                commit(None)

    def _observe_item(self, method: str, params: JsonObject) -> None:
        item = params.get("item")
        ident = item.get("id") if isinstance(item, dict) else None
        if not isinstance(item, dict) or not isinstance(ident, str) or not 0 < len(ident) <= 256:
            return
        with self._turn_guard:
            if self._turn_revoked or params.get("threadId") != self.thread_id or params.get("turnId") != self._turn_id:
                return
            if method == "item/completed":
                self._commands.pop(ident, None)
                self._file_changes.pop(ident, None)
                if self._pending is not None and ident == self._pending.item:
                    self._withdraw_locked()
            elif item.get("type") == "commandExecution" and self.interactions is not None:
                command, cwd = item.get("command"), item.get("cwd")
                if ident in self._commands:
                    raise self._reject("Duplicate Codex command item")
                if (
                    item.get("status") == "inProgress"
                    and len(self._commands) < 256
                    and isinstance(command, str)
                    and len(command) <= 4096
                    and isinstance(cwd, str)
                    and len(cwd) <= 4096
                ):
                    self._commands[ident] = command, cwd
            elif item.get("type") == "fileChange" and self.interactions is not None:
                if ident in self._file_changes:
                    raise self._reject("Duplicate Codex fileChange item")
                changes = self._copy_file_changes(item.get("changes"))
                if item.get("status") == "inProgress" and len(self._file_changes) < 256 and changes is not None:
                    self._file_changes[ident] = changes

    @staticmethod
    def _copy_file_changes(changes: JsonValue) -> list[JsonObject] | None:
        if not isinstance(changes, list) or not 0 < len(changes) <= 64:
            return None
        copied: list[JsonObject] = []
        for change in changes:
            if not isinstance(change, dict):
                return None
            copied.append(dict(change))
        return copied

    def _observe_file_change_patch(self, params: JsonObject) -> None:
        ident = params.get("itemId")
        if not isinstance(ident, str) or not 0 < len(ident) <= 256:
            return
        with self._turn_guard:
            if self._turn_revoked or params.get("threadId") != self.thread_id or params.get("turnId") != self._turn_id:
                return
            if self._pending is not None and ident == self._pending.item:
                self._withdraw_locked(deny=True)
            changes = self._copy_file_changes(params.get("changes"))
            if ident in self._file_changes and changes is not None:
                self._file_changes[ident] = changes
                # Allow a fresh approval request for the updated patch to be presented.
                self._interaction_items.discard((FILE_CHANGE, ident))
            else:
                self._file_changes.pop(ident, None)

    def _read_message(self) -> dict[str, JsonValue]:
        # SDK 0.174+ has no sticky reader failure: protect calls made after it has failed the last
        # pending waiter, including when an unsolicited request arrived while no call was in flight.
        try:
            message = super()._read_message()
        except TransportClosedError:
            self._reader_stopped.set()
            raise
        except (CodexError, OSError, UnicodeError) as error:
            raise self._reject("Invalid Codex App Server message") from error
        if "method" in message:
            if not isinstance(message["method"], str):
                raise self._reject("Malformed Codex App Server method")
            if "id" in message:
                if request_id(message["id"]) is None:
                    raise self._reject("Malformed Codex App Server request ID")
            else:
                params = message.get("params")
                thread_id = params.get("threadId") if isinstance(params, dict) else None
                # Unknown/future notifications are ignored by the turn consumer. Known turn-scoped
                # events validate their own thread below (terminal events, withdrawals, items and
                # deltas), so an additive notification mentioning another thread cannot poison us.
                if message["method"] == "serverRequest/resolved":
                    resolved = request_id(params.get("requestId")) if isinstance(params, dict) else None
                    if resolved is None or not thread_id or thread_id != self.thread_id:
                        raise self._reject("Invalid Codex request withdrawal")
                    with self._turn_guard:
                        if self._pending is not None and resolved == self._pending.ident:
                            self._withdraw_locked()
                elif message["method"] in ("item/started", "item/completed") and isinstance(params, dict):
                    self._observe_item(message["method"], params)
                elif message["method"] == "item/fileChange/patchUpdated" and isinstance(params, dict):
                    self._observe_file_change_patch(params)
                elif message["method"] == "turn/completed":
                    try:
                        completed = TurnCompletedNotification.model_validate(params)
                    except ValidationError as error:
                        raise self._reject("Invalid Codex terminal event") from error
                    ident = completed.turn.id
                    if not ident or completed.thread_id != self.thread_id:
                        raise self._reject("Invalid Codex terminal event")
                    with self._turn_guard:
                        if self._turn_starting and self._early_terminal is None:
                            self._early_terminal = ident
                        elif ident != self._turn_id:
                            raise self._reject("Unexpected Codex terminal event")
                        self._revoke_locked()
        else:
            # The sole reader can receive a tool request immediately after the turn/start reply,
            # before the async consumer has confirmed it. Learn the ID from that exact RPC reply.
            with self._turn_guard:
                if self._start_request is not None and message.get("id") == self._start_request:
                    self._start_request = None
                    if "result" in message and "error" not in message:
                        try:
                            started = TurnStartResponse.model_validate(message["result"])
                        except ValidationError as error:
                            raise self._reject("Invalid Codex turn start reply") from error
                        self._turn_id = started.turn.id
                        if started.turn.status is not TurnStatus.in_progress:
                            self._revoke_locked()
        if "method" not in message and "error" in message:
            # The SDK removes its waiter before decoding codes; an invalid code would strand it.
            error_payload = message["error"]
            if not isinstance(error_payload, dict) or type(error_payload.get("code")) is not int:
                raise self._reject("Malformed Codex App Server error response")
        return message

    def _write_message(self, payload: JsonObject) -> None:
        # The SDK registers the waiter before writing. Checking here covers both sides of the race
        # with fail_all(). These two private SDK seams must be rechecked on any SDK upgrade.
        if self._reader_stopped.is_set():
            raise CodexError("Codex App Server reader has stopped")
        if payload.get("method") == "turn/start":
            with self._turn_guard:
                self._start_request = payload["id"]
        try:
            super()._write_message(payload)
        except (OSError, ValueError, CodexError) as error:
            raise self._reject("Could not write to the Codex App Server") from error

    def expect_turn(self) -> None:
        with self._turn_guard:
            self._turn_id = None
            self._turn_starting = True
            self._turn_revoked = False
            self._start_request = None
            self._interaction_items.clear()
            self._commands.clear()
            self._file_changes.clear()
            if self.turn_tools is not None:
                self.turn_tools.begin()

    def _revoke_locked(self, *, deny: bool = False) -> None:
        self._turn_revoked = True
        if self.turn_tools is not None:
            self.turn_tools.revoke()
        self._withdraw_locked(deny=deny)

    def revoke_turn(self, *, deny: bool = False) -> None:
        with self._turn_guard:
            self._revoke_locked(deny=deny)

    def tool_events(self) -> list[ToolCall | ToolOutcome]:
        with self._turn_guard:
            if self.turn_tools is None:
                return []
            events, self.turn_tools.events = self.turn_tools.events, []
            return events

    def confirm_turn(self, turn_id: str) -> None:
        with self._turn_guard:
            self._turn_id = turn_id
            self._turn_starting = False
            if not turn_id or self._early_terminal not in (None, turn_id):
                raise self._reject("Codex completed a different turn")
            self._early_terminal = None

    def close(self) -> None:
        # Unlike SDK close(), terminate before closing a pipe on which another thread may be
        # blocked writing, and reap even after a forced kill. This client is single-use.
        self._reader_stopped.set()
        self._router.fail_all(TransportClosedError("Codex connection closed"))
        try:
            if (proc := self._proc) is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        finally:
            self.revoke_turn()
            super().close()
