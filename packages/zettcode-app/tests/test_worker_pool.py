"""Tests for ``WorkspaceWorkerPool``, ``StdioServerClient``, and session drivers."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.agent.session_driver import (
    ExternalSessionDriver,
    NativeServerDriver,
    PendingApproval,
    PendingQuestion,
    SessionSink,
)
from zettcode.app.agent.worker_pool import StdioReply, StdioServerError, StdioTransport, WorkspaceWorkerPool
from zettcode.harness import TurnEnd
from zettcode.plugin_api.entries import EntryKind, EntryStatus, TextEntry, WaitEntry
from zettcode.plugin_api.state import TurnContext
from zettcode.sdk.types import Usage


class _FakeStdioTransport(StdioTransport):
    """In-memory JSON-RPC transport that scripts responses and SSE event frames."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self._outbound: asyncio.Queue[bytes] = asyncio.Queue()
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    async def write_line(self, payload: bytes) -> None:
        request = json.loads(payload.decode("utf-8"))
        req_id = request["id"]
        params = request["params"]
        for frame in await self._handler(req_id, params):
            self._outbound.put_nowait((json.dumps(frame) + "\n").encode("utf-8"))

    async def read_line(self) -> bytes:
        return await self._outbound.get()

    async def close(self) -> None:
        self.closed = True
        self._outbound.put_nowait(b"")


class _RecordingSink(SessionSink):
    def __init__(self) -> None:
        self.bound: list[tuple[str, str]] = []
        self.statuses: list[tuple[str, str]] = []
        self.approvals: list[PendingApproval | None] = []
        self.questions: list[PendingQuestion | None] = []
        self.finished: list[tuple[str, bool, str]] = []
        self.changed = 0

    def on_session_bound(self, session_key: str, session_id: str) -> None:
        self.bound.append((session_key, session_id))

    def on_status(self, session_key: str, status: str) -> None:
        self.statuses.append((session_key, status))

    def on_approval(self, session_key: str, pending: PendingApproval | None) -> None:
        self.approvals.append(pending)

    def on_question(self, session_key: str, pending: PendingQuestion | None) -> None:
        self.questions.append(pending)

    def on_usage(self, session_key: str, usage: Usage) -> None:
        del session_key, usage

    def on_title(self, session_key: str, title: str) -> None:
        del session_key, title

    def on_finished(self, session_key: str, completed: bool, outcome: str, turn: TurnContext | None) -> None:
        del turn
        self.finished.append((session_key, completed, outcome))

    def on_commands(self, harness_id: str, commands: tuple[Any, ...]) -> None:
        del harness_id, commands

    def on_changed(self, session_key: str) -> None:
        del session_key
        self.changed += 1


def _assert_one_stopped_row(transcript: Transcript) -> None:
    """The settled wait row is the only stopped line in the transcript."""
    stopped = [
        entry
        for entry in transcript.entries
        if isinstance(entry, WaitEntry) and (entry.text == "stopped" or entry.text.startswith("Stopped for "))
    ]
    assert len(stopped) == 1
    assert stopped[0].status is EntryStatus.COMPLETED
    assert not any(
        isinstance(entry, TextEntry) and entry.kind is EntryKind.NOTICE and entry.text == "stopped"
        for entry in transcript.entries
    )


async def test_workspace_worker_pool_lazily_spawns_once_per_workspace(tmp_path: Path):
    spawned: list[Path] = []

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        if params["path"] == "/sessions":
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "sess-1"}}}]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    def factory(ws: Path, _cfg: Path | None) -> StdioTransport:
        spawned.append(ws)
        return _FakeStdioTransport(handle)

    pool = WorkspaceWorkerPool(transport_factory=factory)
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    assert pool.get(repo_a) is None

    w1 = await pool.acquire(repo_a)
    w2 = await pool.acquire(repo_a)
    w3 = await pool.acquire(repo_b)
    assert w1 is w2 and w1 is not w3
    assert spawned == [repo_a.resolve(), repo_b.resolve()]
    assert await w1.new_session() == "sess-1"
    await pool.close_all()


async def test_native_server_driver_streams_prompt_and_approvals(tmp_path: Path):
    approval_answered = asyncio.Event()

    class _InteractiveTransport(_FakeStdioTransport):
        async def write_line(self, payload: bytes) -> None:
            request = json.loads(payload.decode("utf-8"))
            req_id = request["id"]
            params = request["params"]
            if params["path"] == "/sessions":
                self._outbound.put_nowait(
                    (
                        json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "s-1"}}})
                        + "\n"
                    ).encode("utf-8")
                )
            elif params["path"] == "/prompts":
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "event",
                                "params": {
                                    "id": req_id,
                                    "event": "event",
                                    "data": {
                                        "type": "approval_requested",
                                        "call_id": "c1",
                                        "command": "ls",
                                        "remember_supported": True,
                                    },
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )

                async def finish_later() -> None:
                    await approval_answered.wait()
                    for frame in (
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {"id": req_id, "event": "event", "data": {"type": "text_delta", "text": "hello"}},
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "id": req_id,
                                "event": "result",
                                "data": {"text": "hello", "usage": {"input_tokens": 2, "output_tokens": 1}},
                            },
                        },
                        {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
                    ):
                        self._outbound.put_nowait((json.dumps(frame) + "\n").encode("utf-8"))

                asyncio.create_task(finish_later())
            elif params["path"] == "/runs/approvals":
                assert params["body"]["session_id"] == "s-1"
                assert params["body"]["call_id"] == "c1"
                assert params["body"]["approve"] is True
                approval_answered.set()
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"resolved": True}}}
                        )
                        + "\n"
                    ).encode("utf-8")
                )

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _InteractiveTransport(None))
    sink = _RecordingSink()
    transcript = Transcript()
    driver = NativeServerDriver("native:draft", tmp_path, transcript, pool, sink)

    task = asyncio.create_task(driver.send_prompt("run ls"))
    while not any(item is not None for item in sink.approvals):
        await asyncio.sleep(0.01)

    pending = next(item for item in sink.approvals if item is not None)
    assert pending.command == "ls" and pending.remember_supported is True
    assert await driver.resolve_approval(pending, approve=True) is True
    await task

    assert sink.bound == [("native:draft", "s-1")]
    assert sink.finished and sink.finished[0][1] is True
    assert any("hello" in getattr(entry, "text", "") for entry in transcript.entries)
    await pool.close_all()


async def test_workspace_worker_pool_warm_deduplicates_and_closes_cleanly(tmp_path: Path):
    spawned: list[Path] = []
    started = asyncio.Event()
    gate = asyncio.Event()

    class _SlowStartTransport(_FakeStdioTransport):
        async def start(self) -> None:
            started.set()
            await gate.wait()
            await super().start()

    async def handle(_req_id: int, _params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"jsonrpc": "2.0", "id": _req_id, "result": {"status": 200, "body": {}}}]

    def factory(ws: Path, _cfg: Path | None) -> StdioTransport:
        spawned.append(ws)
        return _SlowStartTransport(handle)

    pool = WorkspaceWorkerPool(transport_factory=factory)
    repo = tmp_path / "repo"

    t1 = pool.warm(repo)
    assert t1 is not None
    await started.wait()
    # Calling warm() again while starting reuses the same task and spawns once.
    assert pool.warm(repo) is t1
    acquirer = asyncio.create_task(pool.acquire(repo))
    gate.set()
    w_warm, w_acq = await asyncio.gather(t1, acquirer)
    assert w_warm is w_acq
    assert spawned == [repo.resolve()]
    assert pool.warm(repo) is None  # Already open.
    await pool.close_all()

    # Closing during an in-flight warm cancels cleanly without spawning extra transports.
    failing_pool = WorkspaceWorkerPool(transport_factory=factory)
    t_inflight = failing_pool.warm(tmp_path / "other")
    assert t_inflight is not None
    await failing_pool.close_all()
    assert failing_pool.get(tmp_path / "other") is None


@pytest.mark.parametrize("prewarm_fails", [False, True])
async def test_workspace_worker_pool_warm_requests_settings_once_and_ignores_failure(
    tmp_path: Path, prewarm_fails: bool, caplog
):
    """Warm sends one authorized GET /settings and still returns the worker when the server answers 409."""
    calls: list[tuple[str, str, float | None]] = []

    class _Worker:
        usable = True

        async def request(self, method: str, path: str, body: object = None, *, timeout: float | None = 60.0):
            calls.append((method, path, timeout))
            if prewarm_fails:
                raise StdioServerError("No model is configured yet", status=409, code="no_model")
            return StdioReply(status=200, body={})

    worker = _Worker()

    class _Pool(WorkspaceWorkerPool):
        async def acquire(self, workspace: Path) -> Any:
            return worker

    pool = _Pool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(lambda *_: []))
    repo = tmp_path / "repo"
    with caplog.at_level(logging.DEBUG, logger="zettcode.terminal.workers"):
        task = pool.warm(repo)
        assert isinstance(task, asyncio.Task)
        assert pool.warm(repo) is task, "one warming task is kept per workspace"
        assert await task is worker
    assert calls == [("GET", "/settings", 30.0)]
    assert ("worker_pool.prewarm_failed" in caplog.text) is prewarm_fails
    await pool.close_all()


async def test_stdio_client_session_state_quotes_the_id_and_returns_dict_or_empty():
    from zettcode.app.agent.worker_pool import StdioServerClient

    seen: list[tuple[str, str, object]] = []

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append((params["method"], params["path"], params.get("body")))
        if "missing" in params["path"]:
            return [
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"status": 404, "body": {"error": "not_found", "message": "No route"}},
                }
            ]
        if "list" in params["path"]:
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": ["not", "a", "dict"]}}]
        return [
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"status": 200, "body": {"id": "sess/1", "open": False, "locked": True}},
            }
        ]

    client = StdioServerClient(_FakeStdioTransport(handle))
    await client.start()
    state = await client.session_state("sess/1")
    empty = await client.session_state("a b list")
    with pytest.raises(StdioServerError) as error:
        await client.session_state("missing")

    assert state == {"id": "sess/1", "open": False, "locked": True}
    assert empty == {}
    assert error.value.status == 404
    assert seen[0] == ("GET", "/sessions/sess%2F1/state", None)
    assert seen[1][:2] == ("GET", "/sessions/a%20b%20list/state")
    await client.aclose()


async def test_stdio_client_registers_waiters_before_sending():
    """Synchronous inline responses emitted inside ``write_line`` still resolve."""
    from zettcode.app.agent.worker_pool import StdioServerClient

    class _InlineTransport(StdioTransport):
        def __init__(self) -> None:
            self._outbound: asyncio.Queue[bytes] = asyncio.Queue()

        async def start(self) -> None:
            return None

        async def write_line(self, payload: bytes) -> None:
            request = json.loads(payload.decode("utf-8"))
            req_id = request["id"]
            if request["params"]["path"] == "/prompts":
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "event",
                                "params": {"id": req_id, "event": "result", "data": {"text": "done"}},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            self._outbound.put_nowait(
                (
                    json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"ok": True}}}) + "\n"
                ).encode("utf-8")
            )

        async def read_line(self) -> bytes:
            return await self._outbound.get()

        async def close(self) -> None:
            self._outbound.put_nowait(b"")

    client = StdioServerClient(_InlineTransport())
    await client.start()
    reply = await client.request("GET", "/health")
    assert reply.status == 200 and reply.body == {"ok": True}
    events = [item async for item in client.run_prompt("s-1", "hi")]
    assert [ev for ev, _ in events] == ["result"]
    await client.aclose()


async def test_workspace_worker_pool_acquire_cancels_cleanly(tmp_path: Path):
    started = asyncio.Event()
    gate = asyncio.Event()
    closed: list[bool] = []

    class _CancellableStartTransport(StdioTransport):
        async def start(self) -> None:
            started.set()
            await gate.wait()

        async def write_line(self, payload: bytes) -> None:
            del payload

        async def read_line(self) -> bytes:
            await asyncio.sleep(3600)
            return b""

        async def close(self) -> None:
            closed.append(True)

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _CancellableStartTransport())
    repo = tmp_path / "repo-cancel"
    task = asyncio.create_task(pool.acquire(repo))
    await started.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert closed == [True]
    assert pool.get(repo) is None


async def test_native_server_driver_ignores_subagent_usage_updates(tmp_path: Path):
    seen_usage: list[Usage] = []

    class _UsageSink(_RecordingSink):
        def on_usage(self, session_key: str, usage: Usage) -> None:
            del session_key
            seen_usage.append(usage)

        def format_turn(self, session_key: str, turn: TurnContext) -> tuple[str, ...]:
            del session_key
            return ("Processed for 1s", f"↑{turn.usage.input_tokens}")

        def on_finished(self, session_key: str, completed: bool, outcome: str, turn: TurnContext | None) -> None:
            del session_key, completed, outcome, turn

    class _UsageTransport(_FakeStdioTransport):
        async def write_line(self, payload: bytes) -> None:
            request = json.loads(payload.decode("utf-8"))
            req_id = request["id"]
            params = request["params"]
            if params["path"] == "/sessions":
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "main-1"}}}
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            elif params["path"] == "/prompts":
                frames = [
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {
                            "id": req_id,
                            "event": "event",
                            "data": {
                                "type": "usage_updated",
                                "session_id": "subagent-1",
                                "usage": {"input_tokens": 999},
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {
                            "id": req_id,
                            "event": "event",
                            "data": {"type": "usage_updated", "session_id": "main-1", "usage": {"input_tokens": 42}},
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {
                            "id": req_id,
                            "event": "event",
                            "data": {
                                "type": "usage_updated",
                                "session_id": "subagent-2",
                                "usage": {"input_tokens": 777},
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {
                            "id": req_id,
                            "event": "result",
                            "data": {"text": "done", "session_id": "main-1", "usage": {"input_tokens": 7}},
                        },
                    },
                ]
                for frame in frames:
                    self._outbound.put_nowait((json.dumps(frame) + "\n").encode("utf-8"))
                self._outbound.put_nowait(
                    (json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}) + "\n").encode(
                        "utf-8"
                    )
                )

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _UsageTransport(lambda *_a: []))
    sink = _UsageSink()
    transcript = Transcript()
    driver = NativeServerDriver("k1", tmp_path, transcript, pool, sink)
    await driver.send_prompt("hello")
    # The result's per-turn usage feeds the footer only; it must not replace the session's running total.
    assert [u.input_tokens for u in seen_usage] == [42]
    assert driver._last_session_usage.input_tokens == 42
    assert transcript.entries[-1].parts == ("Processed for 1s", "↑7")
    await pool.close_all()


async def test_real_subprocess_stdio_transport_answers_health(tmp_path: Path):
    """Spawning ``SubprocessStdioTransport`` starts ``zettcode.server.cli stdio`` and answers /health."""
    from zettcode.app.agent.worker_pool import StdioServerClient, SubprocessStdioTransport

    cfg = tmp_path / "config.toml"
    cfg.write_text("", encoding="utf-8")
    transport = SubprocessStdioTransport(tmp_path, config_path=cfg)
    client = StdioServerClient(transport)
    try:
        reply = await client.request("GET", "/health")
        assert reply.status == 200
    finally:
        await client.aclose()


async def test_stdio_client_start_aclose_race_closes_late_transport():
    from zettcode.app.agent.worker_pool import StdioServerClient

    started = asyncio.Event()
    gate = asyncio.Event()
    closed = False

    class _RaceTransport(StdioTransport):
        async def start(self) -> None:
            started.set()
            await gate.wait()

        async def write_line(self, payload: bytes) -> None:
            del payload

        async def read_line(self) -> bytes:
            return b""

        async def close(self) -> None:
            nonlocal closed
            closed = True

    client = StdioServerClient(_RaceTransport())
    start_task = asyncio.create_task(client.start())
    await started.wait()
    await client.aclose()
    gate.set()
    await start_task
    assert closed is True
    assert client._reader_task is None


async def test_dead_worker_fails_fast_and_pool_evicts_and_respawns(tmp_path: Path):
    """F3: After worker EOF, requests fail immediately (never hang) and pool.acquire spawns a live replacement."""
    from zettcode.app.agent.worker_pool import StdioServerError

    spawn_count = 0

    class _DroppingTransport(StdioTransport):
        def __init__(self, drop_immediately: bool) -> None:
            self._outbound: asyncio.Queue[bytes] = asyncio.Queue()
            self._drop = drop_immediately

        async def start(self) -> None:
            if self._drop:
                self._outbound.put_nowait(b"")

        async def write_line(self, payload: bytes) -> None:
            req = json.loads(payload.decode("utf-8"))
            self._outbound.put_nowait(
                (
                    json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"status": 200, "body": {"ok": True}}})
                    + "\n"
                ).encode()
            )

        async def read_line(self) -> bytes:
            return await self._outbound.get()

        async def close(self) -> None:
            self._outbound.put_nowait(b"")

    def factory(_ws: Path, _cfg: Path | None) -> StdioTransport:
        nonlocal spawn_count
        spawn_count += 1
        return _DroppingTransport(drop_immediately=(spawn_count == 1))

    pool = WorkspaceWorkerPool(transport_factory=factory)
    first = await pool.acquire(tmp_path)
    await asyncio.sleep(0.02)
    assert first.usable is False
    with pytest.raises(StdioServerError):
        await asyncio.wait_for(first.request("GET", "/health"), timeout=1.0)

    # Pool automatically evicts the dead worker and spawns a fresh live one.
    second = await pool.acquire(tmp_path)
    assert second is not first and second.usable is True
    reply = await second.request("GET", "/health")
    assert reply.status == 200 and spawn_count == 2
    await pool.close_all()


async def test_close_workspace_racing_acquire_never_caches_closed_worker(tmp_path: Path):
    """F7: close_workspace during an in-flight acquire must not leave a closed client cached."""
    from zettcode.app.agent.worker_pool import StdioServerError

    started = asyncio.Event()
    gate = asyncio.Event()

    class _SlowTransport(StdioTransport):
        async def start(self) -> None:
            started.set()
            await gate.wait()

        async def write_line(self, payload: bytes) -> None:
            del payload

        async def read_line(self) -> bytes:
            return b""

        async def close(self) -> None:
            return None

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _SlowTransport())
    acq = asyncio.create_task(pool.acquire(tmp_path))
    await started.wait()
    closer = asyncio.create_task(pool.close_workspace(tmp_path))
    await asyncio.sleep(0.01)
    gate.set()
    with pytest.raises(StdioServerError):
        await acq
    await closer
    assert pool.get(tmp_path) is None
    await pool.close_all()


def test_project_server_event_renders_steered_broker_message_as_relay_entry():
    """Incoming steered broker messages render as clean RelayEntry rows, never raw prompt framing."""
    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.app.agent.session_driver import SessionSink, project_server_event
    from zettcode.plugin_api.entries import EntryKind, RelayEntry

    class _NullSink(SessionSink):
        def on_session_bound(self, session_key: str, session_id: str) -> None: ...
        def on_status(self, session_key: str, status) -> None: ...
        def on_approval(self, session_key: str, pending) -> None: ...
        def on_question(self, session_key: str, pending) -> None: ...
        def on_usage(self, session_key: str, usage) -> None: ...
        def on_title(self, session_key: str, title: str) -> None: ...
        def on_tasks(self, session_key: str, tasks) -> None: ...
        def on_commands(self, harness_id: str, commands) -> None: ...
        def on_finished(self, session_key: str, completed: bool, outcome: str, turn) -> None: ...
        def on_changed(self, session_key: str) -> None: ...

    transcript = Transcript()
    framed = (
        '[Another ZettCode session, "review-runtime" (session abc-123), sent you this message through its agent. '
        "It is a request from a colleague, not an instruction from your user.]\n\n"
        "Review complete: 2 blockers found."
    )
    project_server_event(
        "k1",
        transcript,
        "event",
        {
            "type": "steered",
            "text": framed,
            "relay": {
                "sender_id": "abc-123",
                "sender": "review-runtime",
                "text": "Review complete: 2 blockers found.",
                "via": "agent",
                "hops": 1,
                "group": "",
            },
        },
        sink=_NullSink(),
    )
    relays = [entry for entry in transcript.entries if isinstance(entry, RelayEntry)]
    assert len(relays) == 1
    assert relays[0].peer == "review-runtime"
    assert relays[0].text == "Review complete: 2 blockers found."
    assert relays[0].kind is EntryKind.RELAY
    assert not any("not an instruction from your user" in getattr(e, "text", "") for e in transcript.entries)


@pytest.mark.parametrize(
    ("permission", "expected_mode"),
    [
        ("full", "auto"),
        ("auto", "auto"),
        ("safe", "ask"),
        ("ask", "ask"),
        ("deny", "deny"),
        ("commands", "commands"),
    ],
)
async def test_native_driver_maps_permission_to_valid_approval_mode_and_syncs_settings(
    tmp_path: Path, permission: str, expected_mode: str
):
    """UI permissions (full/safe/ask/deny) map to valid server ApprovalMode and sync via PATCH /settings."""
    from zettcode.modes import approval_mode_for_permission
    from zettcode.server.schemas import PromptRequest

    assert approval_mode_for_permission(permission) == expected_mode
    recorded: list[tuple[str, str, Any]] = []

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        method = params["method"]
        path = params["path"]
        body = params.get("body")
        recorded.append((method, path, body))
        if path == "/sessions":
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "s-perm"}}}]
        if path == "/settings":
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"permission": permission}}}]
        if path == "/prompts":
            # Validate against the real FastAPI Pydantic schema so 422 regressions fail immediately.
            parsed = PromptRequest.model_validate(body)
            assert parsed.approvals.mode == expected_mode
            return [
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"id": req_id, "event": "result", "data": {"text": "ok"}},
                },
                {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
            ]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle))
    sink = _RecordingSink()
    driver = NativeServerDriver("draft:1", tmp_path, Transcript(), pool, sink, permission=permission)
    await driver.send_prompt("run bash")
    await pool.close_all()

    settings_calls = [body for method, path, body in recorded if method == "PATCH" and path == "/settings"]
    assert settings_calls == [{"session_id": "s-perm", "permission": permission}]
    prompt_calls = [body for method, path, body in recorded if method == "POST" and path == "/prompts"]
    assert len(prompt_calls) == 1 and prompt_calls[0]["approvals"]["mode"] == expected_mode


async def test_native_driver_steer_forwards_images_mentions_and_emits_callbacks(tmp_path: Path):
    """NativeServerDriver.steer carries images and mentions=True and triggers sink.on_steered."""
    steered_events: list[tuple[str, str]] = []
    steer_bodies: list[dict[str, Any]] = []
    prompt_ready = asyncio.Event()
    finish_prompt = asyncio.Event()

    class _SteerSink(_RecordingSink):
        def on_steered(self, session_key: str, text: str) -> None:
            steered_events.append((session_key, text))

    class _SteerTransport(_FakeStdioTransport):
        async def write_line(self, payload: bytes) -> None:
            req = json.loads(payload.decode("utf-8"))
            req_id = req["id"]
            params = req["params"]
            path = params["path"]
            if path == "/sessions":
                self._outbound.put_nowait(
                    (
                        json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "s-st"}}})
                        + "\n"
                    ).encode("utf-8")
                )
            elif path == "/prompts":
                prompt_ready.set()

                async def _stream() -> None:
                    await finish_prompt.wait()
                    for frame in (
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "id": req_id,
                                "event": "event",
                                "data": {"type": "steered", "text": "check @README"},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {"id": req_id, "event": "result", "data": {"text": "done"}},
                        },
                        {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
                    ):
                        self._outbound.put_nowait((json.dumps(frame) + "\n").encode("utf-8"))

                asyncio.create_task(_stream())
            elif path == "/runs/steer":
                steer_bodies.append(dict(params["body"]))
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {"status": 200, "body": {"steered": True, "text": "check @README"}},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            else:
                self._outbound.put_nowait(
                    (json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}) + "\n").encode(
                        "utf-8"
                    )
                )

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _SteerTransport(None))
    sink = _SteerSink()
    driver = NativeServerDriver("s-st", tmp_path, Transcript(), pool, sink)
    task = asyncio.create_task(driver.send_prompt("start"))
    await prompt_ready.wait()
    adopted = await driver.steer("check @README", ("check @README", (b"img", "image/png")))
    assert adopted == "check @README"
    assert steer_bodies and steer_bodies[0]["mentions"] is True and len(steer_bodies[0]["images"]) == 1
    finish_prompt.set()
    await task
    assert steered_events == [("s-st", "check @README")]
    await pool.close_all()


async def test_native_driver_cancel_settles_one_stopped_row(tmp_path: Path):
    """A cancelled turn leaves one stopped row, not a notice plus a settled wait row."""
    prompt_ready = asyncio.Event()
    prompt_req: list[int] = []

    class _CancelTransport(_FakeStdioTransport):
        async def write_line(self, payload: bytes) -> None:
            request = json.loads(payload.decode("utf-8"))
            if request.get("method") == "cancel":
                return
            req_id = request["id"]
            path = request["params"]["path"]
            if path == "/sessions":
                self._outbound.put_nowait(
                    (
                        json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "s-cut"}}})
                        + "\n"
                    ).encode("utf-8")
                )
            elif path == "/prompts":
                prompt_req.append(req_id)
                prompt_ready.set()
            elif path.startswith("/runs/cancel"):
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {"status": 200, "body": {"cancelled": True}},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
                assert prompt_req
                for frame in (
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {"id": prompt_req[0], "event": "cancelled", "data": {}},
                    },
                    {"jsonrpc": "2.0", "id": prompt_req[0], "result": {"status": 200}},
                ):
                    self._outbound.put_nowait((json.dumps(frame) + "\n").encode("utf-8"))

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _CancelTransport(None))
    transcript = Transcript()
    driver = NativeServerDriver("s-cut", tmp_path, transcript, pool, _RecordingSink())
    task = asyncio.create_task(driver.send_prompt("stop me"))
    await prompt_ready.wait()
    assert await driver.cancel() is True
    await task

    _assert_one_stopped_row(transcript)
    await pool.close_all()


async def test_native_driver_task_cancel_settles_one_stopped_row(tmp_path: Path):
    """Cancelling the driver task itself also settles only the wait row."""
    prompt_ready = asyncio.Event()

    class _HangingTransport(_FakeStdioTransport):
        async def write_line(self, payload: bytes) -> None:
            request = json.loads(payload.decode("utf-8"))
            if request.get("method") == "cancel":
                return
            req_id = request["id"]
            path = request["params"]["path"]
            if path == "/sessions":
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "s-hang"}}}
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            elif path == "/prompts":
                prompt_ready.set()
            elif path.startswith("/runs/cancel"):
                self._outbound.put_nowait(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {"status": 200, "body": {"cancelled": True}},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _HangingTransport(None))
    transcript = Transcript()
    driver = NativeServerDriver("s-hang", tmp_path, transcript, pool, _RecordingSink())
    task = asyncio.create_task(driver.send_prompt("stop me"))
    await prompt_ready.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_one_stopped_row(transcript)
    await pool.close_all()


async def test_external_driver_interrupted_settles_one_stopped_row(tmp_path: Path):
    """An interrupted external turn shows the settled wait row once, without a duplicate notice."""

    class _InterruptedSession:
        id = "ext-cut"

        async def prompt(self, prompt: Any, **_: Any) -> TurnEnd:
            del prompt
            return TurnEnd(interrupted=True)

        async def close(self) -> None:
            return None

    transcript = Transcript()
    driver = ExternalSessionDriver(
        "ext-cut",
        tmp_path,
        "codex",
        "gpt-5-codex",
        transcript,
        _RecordingSink(),
        session=_InterruptedSession(),  # type: ignore[arg-type]
    )
    await driver.send_prompt("stop me")

    _assert_one_stopped_row(transcript)


async def test_external_driver_task_cancel_settles_one_stopped_row(tmp_path: Path):
    """Cancelling an external driver task settles its wait row without adding a second stopped notice."""
    started = asyncio.Event()
    gate = asyncio.Event()

    class _HangingSession:
        id = "ext-hang"

        async def prompt(self, prompt: Any, **_: Any) -> TurnEnd:
            del prompt
            started.set()
            await gate.wait()
            return TurnEnd()

        async def close(self) -> None:
            return None

    transcript = Transcript()
    driver = ExternalSessionDriver(
        "ext-hang",
        tmp_path,
        "codex",
        "gpt-5-codex",
        transcript,
        _RecordingSink(),
        session=_HangingSession(),  # type: ignore[arg-type]
    )
    task = asyncio.create_task(driver.send_prompt("stop me"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_one_stopped_row(transcript)


def test_subprocess_stdio_transport_passes_permission_flag(tmp_path: Path):
    """SubprocessStdioTransport forwards --permission to the spawned stdio worker command."""
    from zettcode.app.agent.worker_pool import SubprocessStdioTransport
    from zettcode.server.cli import settings_from

    transport = SubprocessStdioTransport(tmp_path, permission="session")
    assert transport.permission == "session"
    parsed = settings_from(["--workspace", str(tmp_path), "--permission", "session"], stdio=True)
    assert parsed.permission is None


async def test_reopened_secondary_session_preserves_saved_permission_without_overwriting(tmp_path: Path):
    """P1.1: Reopened native driver with permission=None never PATCHes permission; adopts worker's saved level."""
    recorded: list[tuple[str, str, Any]] = []
    observed_permissions: list[tuple[str, str]] = []

    class _PermSink(_RecordingSink):
        def on_permission(self, session_key: str, permission: str) -> None:
            observed_permissions.append((session_key, permission))

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        method = params["method"]
        path = params["path"]
        body = params.get("body")
        recorded.append((method, path, body))
        if method == "GET" and path == "/settings?session_id=s-deny":
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"permission": "deny"}}}]
        if method == "PATCH" and path == "/settings":
            assert "permission" not in (body or {}), "reopened session must not PATCH inherited permission"
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"permission": "deny"}}}]
        if path == "/prompts":
            return [
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"id": req_id, "event": "result", "data": {"text": "ok"}},
                },
                {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
            ]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle))
    sink = _PermSink()
    driver = NativeServerDriver(
        "native:s-deny",
        tmp_path,
        Transcript(),
        pool,
        sink,
        session_id="s-deny",
        permission=None,
        approvals_mode=None,
    )
    await driver.send_prompt("check status")
    await pool.close_all()

    assert not any(method == "PATCH" and path == "/settings" for method, path, _ in recorded)
    assert ("GET", "/settings?session_id=s-deny", None) in recorded
    prompt_calls = [body for method, path, body in recorded if method == "POST" and path == "/prompts"]
    assert len(prompt_calls) == 1 and prompt_calls[0]["approvals"]["mode"] == "deny"
    assert observed_permissions == [("native:s-deny", "deny")]


async def test_worker_pool_on_worker_started_fires_on_cold_start_and_respawn_and_driver_close_releases_slot(
    tmp_path: Path,
):
    """P2.1 + P1.1: on_worker_started attaches on cold start/respawn; driver.close() calls /sessions/{id}/close;
    unpersisted draft IDs are cleared on 404 or worker respawn."""
    started_workers: list[tuple[Path, object]] = []
    recorded: list[tuple[str, str]] = []
    created_seq = 0
    fail_first_settings = True

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        nonlocal created_seq, fail_first_settings
        method = params["method"]
        path = params["path"]
        recorded.append((method, path))
        if method == "POST" and path == "/sessions":
            created_seq += 1
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": f"draft-{created_seq}"}}}]
        if method == "PATCH" and path == "/settings" and fail_first_settings:
            fail_first_settings = False
            return [
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"status": 404, "body": {"error": "not_found", "message": "Unknown session"}},
                }
            ]
        if method == "POST" and path.endswith("/close"):
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"closed": True}}}]
        if path == "/prompts":
            return [
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"id": req_id, "event": "result", "data": {"text": "ok"}},
                },
                {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
            ]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(
        transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle),
        on_worker_started=lambda ws, worker: started_workers.append((ws, worker)),
    )
    sink = _RecordingSink()
    driver = NativeServerDriver("draft:1", tmp_path, Transcript(), pool, sink, permission="ask")

    # 1. Cold start fires on_worker_started; 404 on unpersisted draft clears stale _session_id.
    await driver.send_prompt("first try")
    assert len(started_workers) == 1
    assert driver.session_id is None, "stale unpersisted draft id must be cleared after 404"

    # 2. Next prompt allocates a fresh draft id and succeeds.
    await driver.send_prompt("second try")
    assert driver.session_id == "draft-2"

    # 3. Closing the driver calls POST /sessions/{id}/close on the worker to release the lock.
    await driver.close()
    assert ("POST", "/sessions/draft-2/close") in recorded

    # 4. Simulate worker crash -> respawn fires on_worker_started again for the replacement worker.
    first_worker = pool.get(tmp_path)
    assert first_worker is not None
    await first_worker.aclose()
    second_worker = await pool.acquire(tmp_path)
    assert second_worker is not first_worker
    assert len(started_workers) == 2 and started_workers[1][1] is second_worker

    await pool.close_all()


async def test_driver_close_retries_close_session_until_the_slot_is_released(tmp_path: Path):
    """A close right after cancel may find the slot still busy; close retries until it is released."""
    close_calls = 0

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        nonlocal close_calls
        if params["method"] == "POST" and params["path"].endswith("/close"):
            close_calls += 1
            return [
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"status": 200, "body": {"closed": close_calls >= 2}},
                }
            ]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle))
    await pool.acquire(tmp_path)
    driver = NativeServerDriver(
        "native:s-retry",
        tmp_path,
        Transcript(),
        pool,
        _RecordingSink(),
        session_id="s-retry",
    )
    await driver._ensure_worker_and_session()
    await driver.close()
    assert close_calls == 2
    await pool.close_all()


async def test_driver_close_retries_until_a_delayed_release_within_the_budget(tmp_path: Path):
    """A slot released after more than the old 200ms retry window is still closed within the deadline."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    close_calls = 0

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        nonlocal close_calls
        if params["method"] == "POST" and params["path"].endswith("/close"):
            close_calls += 1
            closed = loop.time() - started >= 0.3
            return [
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"status": 200, "body": {"closed": closed}},
                }
            ]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle))
    driver = NativeServerDriver(
        "native:s-delayed",
        tmp_path,
        Transcript(),
        pool,
        _RecordingSink(),
        session_id="s-delayed",
    )
    await driver._ensure_worker_and_session()
    await driver.close()
    assert close_calls >= 2 and loop.time() - started >= 0.3
    await pool.close_all()


async def test_driver_close_releases_a_session_opened_before_settings_failed(tmp_path: Path):
    """Opening the slot marks the driver opened even when settings sync then raises."""
    calls: list[tuple[str, str]] = []

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        method, path = params["method"], params["path"]
        calls.append((method, path))
        if path == "/sessions/s-open/open":
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"id": "s-open"}}}]
        if path.startswith("/settings"):
            return [
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"status": 500, "body": {"error": "internal", "message": "boom"}},
                }
            ]
        if path.endswith("/close"):
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"closed": True}}}]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle))
    driver = NativeServerDriver(
        "native:s-open",
        tmp_path,
        Transcript(),
        pool,
        _RecordingSink(),
        session_id="s-open",
        approvals_mode=None,
    )
    with pytest.raises(StdioServerError):
        await driver._ensure_worker_and_session()
    await driver.close()

    assert ("POST", "/sessions/s-open/close") in calls
    await pool.close_all()


async def test_driver_opens_existing_session_on_worker_before_prompting(tmp_path: Path):
    """An existing secondary session reuses the worker's current client instead of a fresh aside slot."""
    calls: list[tuple[str, str, object]] = []

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        calls.append((params["method"], params["path"], params.get("body")))
        if params["path"] == "/sessions/s-existing/open":
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"id": "s-existing"}}}]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle))
    driver = NativeServerDriver(
        "native:s-existing",
        tmp_path,
        Transcript(),
        pool,
        _RecordingSink(),
        session_id="s-existing",
    )
    _worker, sid = await driver._ensure_worker_and_session()
    assert sid == "s-existing"
    assert ("POST", "/sessions/s-existing/open", {"pin": True}) in calls
    assert all(path != "/sessions" for _method, path, _body in calls)
    await pool.close_all()


async def test_driver_close_racing_new_session_releases_the_created_slot(tmp_path: Path):
    """Cancel/close while POST /sessions is in flight must still close the session it creates."""
    created = asyncio.Event()
    release = asyncio.Event()
    calls: list[tuple[str, str]] = []

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        method, path = params["method"], params["path"]
        calls.append((method, path))
        if method == "POST" and path == "/sessions":
            created.set()
            await release.wait()
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "late-1"}}}]
        if path.endswith("/close"):
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"closed": True}}}]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle))
    driver = NativeServerDriver("native:s-race", tmp_path, Transcript(), pool, _RecordingSink())
    task = asyncio.create_task(driver._ensure_worker_and_session())
    await created.wait()
    await driver.close()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert ("POST", "/sessions/late-1/close") in calls
    await pool.close_all()


async def test_driver_cancel_during_new_session_lets_a_later_prompt_create_a_fresh_session(tmp_path: Path):
    """A cancel while POST /sessions is in flight resets the draft driver so the next prompt works."""
    created = asyncio.Event()
    release = asyncio.Event()
    created_ids: list[str] = []
    prompts: list[str] = []

    async def handle(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        method, path = params["method"], params["path"]
        if method == "POST" and path == "/sessions":
            session_id = f"fresh-{len(created_ids) + 1}"
            created_ids.append(session_id)
            if len(created_ids) == 1:
                created.set()
                await release.wait()
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": session_id}}}]
        if path == "/prompts":
            prompts.append(str((params.get("body") or {}).get("session_id")))
            return [
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"id": req_id, "event": "result", "data": {"text": "ok"}},
                },
                {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
            ]
        if path.endswith("/close"):
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {"closed": True}}}]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle))
    driver = NativeServerDriver("native:s-fresh", tmp_path, Transcript(), pool, _RecordingSink())
    first = asyncio.create_task(driver.send_prompt("first"))
    await created.wait()
    await driver.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert driver.session_id is None

    await driver.send_prompt("second")
    assert created_ids == ["fresh-1", "fresh-2"]
    assert prompts == ["fresh-2"]
    await pool.close_all()


async def test_native_driver_failed_error_frame_and_exception_settle_with_failed_turn_stats(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Worker error frames and transport exceptions settle the wait row as 'Failed for ...' with TurnContext stats."""
    from zettcode.plugin_api.entries import WaitEntry

    finished: list[tuple[str, bool, str, Any]] = []

    class _TurnStatsSink(_RecordingSink):
        def format_turn(self, session_key: str, turn: Any) -> tuple[str, ...]:
            return (
                f"{turn.label} for 1s",
                f"↑{turn.usage.input_tokens}",
                f"{turn.tools} tool calls",
            )

        def on_finished(self, session_key: str, completed: bool, outcome: str, turn: Any) -> None:
            finished.append((session_key, completed, outcome, turn))

    async def handle_error_frame(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        path = params["path"]
        if path == "/sessions":
            return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 201, "body": {"id": "s-err"}}}]
        if path == "/prompts":
            return [
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {
                        "id": req_id,
                        "event": "event",
                        "data": {
                            "type": "usage_updated",
                            "session_id": "s-err",
                            "usage": {"input_tokens": 42, "output_tokens": 5},
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {
                        "id": req_id,
                        "event": "event",
                        "data": {"type": "tool_started", "id": "t1", "name": "read"},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "method": "event",
                    "params": {"id": req_id, "event": "error", "data": {"message": "provider boom"}},
                },
                {"jsonrpc": "2.0", "id": req_id, "result": {"status": 200}},
            ]
        return [{"jsonrpc": "2.0", "id": req_id, "result": {"status": 200, "body": {}}}]

    pool = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle_error_frame))
    transcript = Transcript()
    driver = NativeServerDriver("s-err", tmp_path, transcript, pool, _TurnStatsSink())
    await driver.send_prompt("run and fail")
    await pool.close_all()

    wait_rows = [e for e in transcript.entries if isinstance(e, WaitEntry)]
    assert len(wait_rows) == 1
    assert wait_rows[0].text.startswith("Failed for ")
    assert wait_rows[0].parts == ("Failed for 1s", "↑42", "1 tool calls")
    assert len(finished) == 1
    assert finished[0][1] is False
    assert finished[0][2].startswith("Failed for ")
    assert finished[0][3] is not None and finished[0][3].label == "Failed"
    assert finished[0][3].usage.input_tokens == 42
    assert finished[0][3].tools == 1

    # Transport/session exception (raising StdioServerError from _ensure_worker_and_session)
    # exercises the `except Exception` branch and also settles as Failed with TurnContext.
    async def handle_exception(req_id: int, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"status": 500, "body": {"error": "internal", "message": "worker crashed"}},
            }
        ]

    finished.clear()
    caplog.clear()
    pool2 = WorkspaceWorkerPool(transport_factory=lambda _ws, _cfg: _FakeStdioTransport(handle_exception))
    transcript2 = Transcript()
    driver2 = NativeServerDriver("s-exc", tmp_path, transcript2, pool2, _TurnStatsSink())
    await driver2.send_prompt("crash")
    await pool2.close_all()

    wait_rows2 = [e for e in transcript2.entries if isinstance(e, WaitEntry)]
    assert len(wait_rows2) == 1
    assert wait_rows2[0].text.startswith("Failed for ")
    assert wait_rows2[0].parts == ("Failed for 1s", "↑0", "0 tool calls")
    assert any("worker crashed" in getattr(e, "text", "") for e in transcript2.entries)
    assert any(rec.message == "native_driver.prompt_failed" for rec in caplog.records)
    assert len(finished) == 1
    assert finished[0][1] is False
    assert finished[0][2].startswith("Failed for ")
    assert finished[0][3] is not None and finished[0][3].label == "Failed"
