"""The pinned SDK's synchronous App Server transport and its restricted request handler."""

from __future__ import annotations

from collections.abc import Callable
from subprocess import TimeoutExpired
from threading import Event, Lock

from openai_codex import CodexConfig, CodexError, TransportClosedError
from openai_codex.client import CodexClient
from openai_codex.generated.v2_all import TurnStartResponse, TurnStatus
from openai_codex.models import JsonObject, JsonValue, TurnCompletedNotification
from pydantic import ValidationError

from zettcode.harness import ToolCall, ToolOutcome

from ._requests import refusal
from ._tools import TOOL_METHOD, TurnTools, refused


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
        super().__init__(config, approval_handler=self._handle_request)

    def _reject(self, reason: str) -> CodexError:
        self._reader_stopped.set()
        self.protocol_error.set()
        if self.on_protocol_error is not None:
            self.on_protocol_error()
        return CodexError(reason)

    def _handle_request(self, method: str, params: JsonObject | None) -> JsonObject:
        if method == TOOL_METHOD and self.turn_tools is not None:
            return self._call_tool(params)
        if (response := refusal(method)) is not None:
            return response
        # The public SDK callback can only return a JSON-RPC result, not an error. Do not return a
        # fabricated result for unknown methods, credential refresh, or attestation.
        raise self._reject("Unsupported Codex server request; refusing to continue")

    def _call_tool(self, params: JsonObject | None) -> JsonObject:
        tools = self.turn_tools
        assert tools is not None
        with self._turn_guard:
            if (
                params is None
                or self._turn_revoked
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

    def _read_message(self) -> dict[str, JsonValue]:
        # SDK 0.174.0 has no sticky reader failure: protect calls made after it has failed the last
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
                ident = message["id"]
                if not (isinstance(ident, str) or (type(ident) is int and -(2**63) <= ident < 2**63)):
                    raise self._reject("Malformed Codex App Server request ID")
            else:
                params = message.get("params")
                thread_id = params.get("threadId") if isinstance(params, dict) else None
                if self.thread_id is not None and thread_id is not None and thread_id != self.thread_id:
                    raise self._reject("Codex returned an event for another thread")
                if message["method"] == "turn/completed":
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
        if payload.get("method") == "turn/start" and self.turn_tools is not None:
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
            if self.turn_tools is not None:
                self.turn_tools.begin()

    def _revoke_locked(self) -> None:
        self._turn_revoked = True
        if self.turn_tools is not None:
            self.turn_tools.revoke()

    def revoke_tools(self) -> None:
        with self._turn_guard:
            self._revoke_locked()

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
        self.revoke_tools()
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
            super().close()
