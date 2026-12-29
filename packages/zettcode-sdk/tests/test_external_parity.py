"""Tests for external cold handoff, daemon retry/batching/live-title, auto-title, and Markdown export."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from zettcode.broker.models import Incoming
from zettcode.broker.protocol import KIND_ZETTCODE, VIA_AGENT, VIA_USER, PeerInfo
from zettcode.daemon import external, process, state
from zettcode.daemon.run import EXIT_OK, Options
from zettcode.harness import (
    AssistantText,
    Capabilities,
    Conversation,
    Harness,
    HarnessDescriptor,
    Image,
    OpenOptions,
    Prompt,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    TurnTelemetry,
)
from zettcode.modes import MODE_FOLLOWUP
from zettcode.sdk import external_session
from zettcode.sdk.errors import SessionLockedError, SessionNotFoundError
from zettcode.sdk.external_history import ExternalHistory, concise_external_title
from zettcode.sdk.external_session import ForegroundSession, list_foreground_sessions
from zettcode.sdk.harnesses import ExternalBackend


def _peer(session_id: str, handle: str) -> PeerInfo:
    return PeerInfo(session_id, handle, handle.title(), "", "idle", kind=KIND_ZETTCODE)


def _incoming(
    text: str,
    *,
    sender_id: str = "peer-1",
    handle: str = "alice",
    direct: bool = False,
    mode: str = MODE_FOLLOWUP,
    via: str = VIA_AGENT,
    hops: int = 1,
    group: str = "",
) -> Incoming:
    return Incoming(_peer(sender_id, handle), text, hops, via, direct=direct, mode=mode, group=group)


class _ScriptedConversation(Conversation):
    def __init__(self, handle: str, responder, *, effort: str | None = None) -> None:
        self._handle = handle
        self._responder = responder
        self._effort = effort
        self.prompts: list[Prompt] = []

    @property
    def resume_handle(self) -> str | None:
        return self._handle

    @property
    def confirmed_effort(self) -> str | None:
        return self._effort

    async def turn(self, prompt: Prompt):
        self.prompts.append(prompt)
        async for event in self._responder(prompt):
            yield event


class _ScriptedHarness(Harness):
    id = "scripted"
    title = "Scripted"
    capabilities = Capabilities(
        resume=True,
        select_model=True,
        select_effort=True,
        interrupt_timeout=1.0,
        operator_approval=True,
        daemon_messaging=True,
        foreground_broker=True,
        foreground_preview=True,
    )

    def __init__(self, handle: str = "vendor:handle-1", responder=None) -> None:
        self.handle = handle
        self.opened: list[OpenOptions] = []
        self._responder = responder or self._default_responder

    async def _default_responder(self, prompt: Prompt):
        yield AssistantText(f"reply: {prompt.text}")
        yield TurnEnd(
            text=f"reply: {prompt.text}",
            telemetry=TurnTelemetry(
                model="model-a",
                context_tokens=1200,
                context_window=200_000,
                input_tokens=100,
                output_tokens=50,
            ),
        )

    @asynccontextmanager
    async def open(self, options: OpenOptions):
        self.opened.append(options)
        yield _ScriptedConversation(options.resume_handle or self.handle, self._responder, effort=options.effort)


def _install_backend(monkeypatch: pytest.MonkeyPatch, harness: _ScriptedHarness) -> None:
    backend = ExternalBackend(HarnessDescriptor(harness.id, harness.title, harness.capabilities), lambda: harness)
    mapping = {harness.id: backend}
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: mapping)
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: mapping)
    monkeypatch.setattr("zettcode.daemon.process.external_backends", lambda: mapping)


# -- 1. Cold handoff between foreground and daemon external sessions ------------------------------


async def test_cold_handoff_daemon_to_foreground_adopts_stopped_session_and_preserves_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()
    harness = _ScriptedHarness(handle="vendor:daemon-1")
    _install_backend(monkeypatch, harness)

    sid = str(uuid4())
    registry = state.Registry()
    record = registry.record(workspace, sid, create=True)
    # Stopped daemon record (pid=0, no heartbeat).
    record.save(
        state.State(
            session_id=sid,
            workspace=str(workspace),
            pid=0,
            status="idle",
            token="tok-1",
            started_at=1.0,
            model="model-a",
            title="Daemon Research",
            permission="auto",
            harness=harness.id,
        )
    )
    journal = external.history_for(registry, str(workspace), sid)
    journal.initialize(sid, harness.id, "model-a", foreground=False, handle="vendor:daemon-1", effort="high")
    turn = journal.begin(Prompt("from daemon"), sender="User", via=VIA_USER, group=None)
    journal.append(turn, "assistant", text="daemon answer")
    journal.append(turn, "end", text="daemon answer", error=None, interrupted=False)

    # Before handoff, ForegroundSession.read and list_foreground_sessions still ignore daemon journals.
    with pytest.raises(SessionNotFoundError):
        ForegroundSession.read(workspace, sid)
    assert list_foreground_sessions(workspace) == []

    # Cold handoff adopts the stopped daemon session into foreground ownership.
    adopted = ForegroundSession.adopt_daemon(workspace, sid)
    assert (adopted.id, adopted.harness, adopted.model) == (sid, harness.id, "model-a")
    assert adopted.saved_title() == "Daemon Research"
    assert adopted.saved_effort() == "high"
    assert [item.id for item in list_foreground_sessions(workspace)] == [sid]
    assert ForegroundSession.read(workspace, sid) == adopted

    # Next foreground turn resumes the exact saved vendor handle without starting a fresh session.
    end = await adopted.prompt(Prompt("follow up in TUI"))
    assert end.text == "reply: follow up in TUI"
    assert len(harness.opened) == 1
    assert harness.opened[0].resuming is True
    assert harness.opened[0].resume_handle == "vendor:daemon-1"


def test_cold_handoff_daemon_to_foreground_refuses_live_daemon_and_locked_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()
    harness = _ScriptedHarness()
    _install_backend(monkeypatch, harness)

    sid = str(uuid4())
    registry = state.Registry()
    record = registry.record(workspace, sid, create=True)
    record.save(
        state.State(
            session_id=sid,
            workspace=str(workspace),
            pid=os.getpid(),
            status="idle",
            token="live-tok",
            started_at=time.time(),
            model="model-a",
            permission="auto",
            harness=harness.id,
        )
    )
    record.beat()
    journal = external.history_for(registry, str(workspace), sid)
    journal.initialize(sid, harness.id, "model-a", foreground=False, handle="vendor:live")

    # Refused while daemon record is live.
    with pytest.raises(SessionLockedError, match="currently running"):
        ForegroundSession.adopt_daemon(workspace, sid)
    assert journal.foreground_binding() is None

    # Stop the daemon record, but hold the journal writer lock -> still refused strictly.
    record.end_beat()
    lock = journal.writer_lock()
    assert lock.acquire()
    try:
        with pytest.raises(SessionLockedError, match="open in another process"):
            ForegroundSession.adopt_daemon(workspace, sid)
        assert journal.foreground_binding() is None
    finally:
        lock.release()


async def test_cold_handoff_foreground_to_daemon_resumes_stopped_session_and_refuses_locked(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()
    harness = _ScriptedHarness(handle="vendor:fg-1")
    _install_backend(monkeypatch, harness)

    fg = ForegroundSession.create(workspace, harness.id, "model-a")
    await fg.prompt(Prompt("Initial foreground exploration"))
    assert fg.saved_title() == "Initial foreground exploration"

    # _resume_harness resolves the foreground journal cleanly when no daemon record exists.
    assert process._resume_harness(None, fg.id, None, workspace=workspace) == harness.id
    with pytest.raises(process.SpawnFailed, match="cannot resume a scripted session"):
        process._resume_harness("zettcode", fg.id, None, workspace=workspace)

    # Daemons.start refuses handoff when the foreground writer lock is held.
    journal = external_session._journal(workspace, fg.id)
    lock = journal.writer_lock()
    assert lock.acquire()
    try:
        with pytest.raises(process.SpawnFailed, match="currently open or busy"):
            process.Daemons().start(workspace, resume=fg.id)
    finally:
        lock.release()

    # Hand off to daemon via serve_external: opens exact handle, flips foreground=False, preserves title.
    options = Options(workspace, "tok-handoff", session=fg.id, harness=harness.id, permission="auto")
    daemon = external.ExternalDaemon(options, fg.id, harness)
    observed_locked_during_daemon = False

    async def work(_conversation):
        nonlocal observed_locked_during_daemon
        # While daemon holds writer_lock, foreground cannot adopt or prompt this session.
        try:
            ForegroundSession.adopt_daemon(workspace, fg.id)
        except SessionLockedError:
            observed_locked_during_daemon = True
        daemon.stopping.set()

    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda _: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())
    monkeypatch.setattr(daemon, "work", work)

    assert await external.serve_external(options, harness) == EXIT_OK
    assert observed_locked_during_daemon is True
    assert harness.opened[-1].resuming is True
    assert harness.opened[-1].resume_handle == "vendor:fg-1"
    assert journal.foreground_binding() is None
    assert journal.title() == "Initial foreground exploration"
    assert daemon.broker.title == "Initial foreground exploration"

    # After daemon exits, foreground can adopt it back cleanly.
    re_adopted = ForegroundSession.adopt_daemon(workspace, fg.id)
    assert re_adopted.id == fg.id
    assert re_adopted.saved_title() == "Initial foreground exploration"


# -- 2. External Daemon transient-error retry, batched follow-ups, and online --title -------------


async def test_external_daemon_retries_transient_error_before_visible_output_with_backoff(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()

    attempts = 0

    async def flaky(_prompt: Prompt):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            yield TurnEnd(error="HTTP 429 Too Many Requests", error_kind="rate_limit", conversation_closed=False)
            return
        yield AssistantText("recovered answer")
        yield TurnEnd(text="recovered answer")

    sleeps: list[float] = []
    harness = _ScriptedHarness(responder=flaky)
    options = Options(workspace, "tok", model="model-a", permission="auto", harness=harness.id)
    sid = str(uuid4())
    daemon = external.ExternalDaemon(options, sid, harness)
    daemon.history.initialize(sid, harness.id, "model-a", handle="vendor:h1")
    daemon.mark("starting", starting=True)
    daemon.accepting = True

    async def fake_wait(delay: float) -> bool:
        sleeps.append(delay)
        return True

    monkeypatch.setattr(daemon, "_wait_retry", fake_wait)
    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())

    conv = _ScriptedConversation("vendor:h1", flaky)
    end, interrupted = await daemon.turn(conv, _incoming("do work", direct=True))
    assert not interrupted
    assert end.error is None and end.text == "recovered answer"
    assert attempts == 3
    assert sleeps == [1.0, 2.0]
    # Only one USER record and one TURN_END record were committed (no duplicate user prompts).
    kinds = [ev.kind for ev in daemon.history.events() if ev.turn > 0]
    assert kinds == ["user", "assistant", "end"]


@pytest.mark.parametrize(
    "scenario",
    ["conversation_closed", "after_tool_call", "permission_refusal"],
)
async def test_external_daemon_does_not_retry_unsafe_or_non_transient_failures(tmp_path, monkeypatch, scenario):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()

    attempts = 0

    async def responder(_prompt: Prompt):
        nonlocal attempts
        attempts += 1
        if scenario == "conversation_closed":
            yield TurnEnd(error="429 rate limit", error_kind="rate_limit", conversation_closed=True)
        elif scenario == "after_tool_call":
            yield ToolCall("call-1", "bash", {"command": "echo once"})
            yield ToolOutcome("call-1", "once")
            yield TurnEnd(error="429 rate limit", error_kind="rate_limit", conversation_closed=False)
        else:
            yield TurnEnd(error="Auto mode is unavailable", error_kind="permission", conversation_closed=False)

    harness = _ScriptedHarness(responder=responder)
    options = Options(workspace, "tok", model="model-a", permission="auto", harness=harness.id)
    sid = str(uuid4())
    daemon = external.ExternalDaemon(options, sid, harness)
    daemon.history.initialize(sid, harness.id, "model-a", handle="vendor:h1")
    daemon.mark("starting", starting=True)
    daemon.accepting = True
    monkeypatch.setattr(external, "RETRY_DELAYS", (0.0, 0.0, 0.0))

    conv = _ScriptedConversation("vendor:h1", responder)
    end, interrupted = await daemon.turn(conv, _incoming("run once", direct=True))
    assert not interrupted
    assert end.error is not None
    assert attempts == 1, f"scenario {scenario} must never silently retry"


async def test_external_daemon_batches_queued_followups_and_isolates_direct_and_steer(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    seen_prompts: list[str] = []

    async def responder(prompt: Prompt):
        seen_prompts.append(prompt.text)
        if len(seen_prompts) == 1:
            first_started.set()
            await release_first.wait()
        yield AssistantText(f"ok #{len(seen_prompts)}")
        yield TurnEnd(text=f"ok #{len(seen_prompts)}")

    harness = _ScriptedHarness(responder=responder)
    options = Options(workspace, "tok", model="model-a", permission="auto", harness=harness.id)
    sid = str(uuid4())
    daemon = external.ExternalDaemon(options, sid, harness)
    daemon.history.initialize(sid, harness.id, "model-a", handle="vendor:h1")
    daemon.mark("starting", starting=True)
    daemon.accepting = True
    daemon.reply_tool_registered = True

    replies: list[tuple[Incoming, str]] = []

    async def capture_reply(msg: Incoming, text: str) -> None:
        replies.append((msg, text))

    monkeypatch.setattr(daemon.broker, "reply", capture_reply)
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())

    conv = _ScriptedConversation("vendor:h1", responder)
    worker = asyncio.create_task(daemon.work(conv))
    try:
        # Turn 1 (direct) starts immediately and blocks.
        direct_1 = _incoming("first direct", sender_id="user-1", handle="user", direct=True, via=VIA_USER)
        assert daemon.take(direct_1).disposition == "started"
        await asyncio.wait_for(first_started.wait(), 2)

        # While busy, queue two non-steer follow-ups from distinct senders, then a direct prompt.
        f1 = _incoming("check auth", sender_id="peer-a", handle="alice", direct=False, mode=MODE_FOLLOWUP)
        f2 = _incoming("check tests", sender_id="peer-b", handle="bob", direct=False, mode=MODE_FOLLOWUP)
        direct_2 = _incoming("second direct", sender_id="user-1", handle="user", direct=True, via=VIA_USER)
        assert daemon.take(f1).disposition == "queued"
        assert daemon.take(f2).disposition == "queued"
        assert daemon.take(direct_2).disposition == "queued"

        release_first.set()
        deadline = time.monotonic() + 3.0
        while len(seen_prompts) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        # Allow final idle transition.
        await asyncio.sleep(0.05)
    finally:
        daemon.stopping.set()
        daemon.ready.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    # 3 total turns: direct_1, combined [f1 + f2], direct_2.
    assert len(seen_prompts) == 3
    assert seen_prompts[0] == "first direct"
    assert "2 messages from other sessions waited" in seen_prompts[1]
    assert "check auth" in seen_prompts[1] and "check tests" in seen_prompts[1]
    assert 'to="peer-a"' in seen_prompts[1] and 'to="peer-b"' in seen_prompts[1]
    assert seen_prompts[2] == "second direct"

    # Distinct sender batch metadata is preserved in ExternalHistory.
    user_events = [ev for ev in daemon.history.events() if ev.kind == "user"]
    assert len(user_events) == 3
    batch_meta = user_events[1].payload.get("batch")
    assert isinstance(batch_meta, list) and len(batch_meta) == 2
    assert [(m["sender"], m["sender_id"], m["text"]) for m in batch_meta] == [
        ("alice", "peer-a", "check auth"),
        ("bob", "peer-b", "check tests"),
    ]


async def test_external_daemon_isolates_image_carrying_followups_into_separate_turns(tmp_path, monkeypatch):
    from zettcode.broker.protocol import ImageData

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    seen: list[Prompt] = []

    async def responder(prompt: Prompt):
        seen.append(prompt)
        if len(seen) == 1:
            first_started.set()
            await release_first.wait()
        yield AssistantText(f"ok #{len(seen)}")
        yield TurnEnd(text=f"ok #{len(seen)}")

    harness = _ScriptedHarness(responder=responder)
    options = Options(workspace, "tok", model="model-a", permission="auto", harness=harness.id)
    sid = str(uuid4())
    daemon = external.ExternalDaemon(options, sid, harness)
    daemon.history.initialize(sid, harness.id, "model-a", handle="vendor:h1")
    daemon.mark("starting", starting=True)
    daemon.accepting = True
    daemon.reply_tool_registered = True

    monkeypatch.setattr(daemon.broker, "reply", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    img_a = ImageData("image/png", png)
    img_b = ImageData("image/png", png + b"\x01")
    conv = _ScriptedConversation("vendor:h1", responder)
    worker = asyncio.create_task(daemon.work(conv))
    try:
        direct_1 = _incoming("first", sender_id="user-1", handle="user", direct=True, via=VIA_USER)
        assert daemon.take(direct_1).disposition == "started"
        await asyncio.wait_for(first_started.wait(), 2)

        pic_1 = Incoming(
            PeerInfo(session_id="im-hub", handle="im-hub", title="im-hub", workspace="", status="idle"),
            "photo one",
            1,
            VIA_USER,
            direct=False,
            mode=MODE_FOLLOWUP,
            images=(img_a,),
        )
        pic_2 = Incoming(
            PeerInfo(session_id="im-hub", handle="im-hub", title="im-hub", workspace="", status="idle"),
            "photo two",
            1,
            VIA_USER,
            direct=False,
            mode=MODE_FOLLOWUP,
            images=(img_b,),
        )
        assert daemon.take(pic_1).disposition == "queued"
        assert daemon.take(pic_2).disposition == "queued"

        release_first.set()
        deadline = time.monotonic() + 3.0
        while len(seen) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
    finally:
        daemon.stopping.set()
        daemon.ready.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    assert len(seen) == 3
    assert len(seen[1].images) == 1 and "photo one" in seen[1].text
    assert len(seen[2].images) == 1 and "photo two" in seen[2].text


async def test_external_daemon_batched_failure_notifies_all_senders(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()

    async def failing(_prompt: Prompt):
        yield TurnEnd(error="permission denied", error_kind="permission", conversation_closed=False)

    harness = _ScriptedHarness(responder=failing)
    options = Options(workspace, "tok", model="model-a", permission="auto", harness=harness.id)
    sid = str(uuid4())
    daemon = external.ExternalDaemon(options, sid, harness)
    daemon.history.initialize(sid, harness.id, "model-a", handle="vendor:h1")
    daemon.mark("starting", starting=True)
    daemon.accepting = True

    notified: list[str] = []

    async def capture_reply(msg: Incoming, _text: str) -> None:
        notified.append(msg.sender.handle)

    monkeypatch.setattr(daemon.broker, "reply", capture_reply)
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())

    # Pre-load two queued follow-ups before worker wakes up.
    daemon.followups.append(_incoming("a", sender_id="p1", handle="alice", mode=MODE_FOLLOWUP))
    daemon.followups.append(_incoming("b", sender_id="p2", handle="bob", mode=MODE_FOLLOWUP))
    daemon.ready.set()

    conv = _ScriptedConversation("vendor:h1", failing)
    worker = asyncio.create_task(daemon.work(conv))
    try:
        deadline = time.monotonic() + 2.0
        while len(notified) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    finally:
        daemon.stopping.set()
        daemon.ready.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    assert notified == ["alice", "bob"]


async def test_external_daemon_online_title_update_and_stopped_title_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()
    harness = _ScriptedHarness()
    _install_backend(monkeypatch, harness)

    sid = str(uuid4())
    options = Options(workspace, "tok-live", model="model-a", permission="auto", harness=harness.id)
    daemon = external.ExternalDaemon(options, sid, harness)
    daemon.history.initialize(sid, harness.id, "model-a", handle="vendor:h1")
    daemon.mark("starting", starting=True)
    daemon.mark("idle")
    daemon.accepting = True

    status_mock = AsyncMock()
    monkeypatch.setattr(daemon.broker, "set_status", status_mock)

    # While active is set (mid-turn), _apply_title defers cleanly.
    live_record = state.Record(daemon.record.folder)
    assert live_record.state is not None and live_record.state.live_title is True

    result_box: list[state.Record] = []
    error_box: list[BaseException] = []

    def run_update() -> None:
        try:
            result_box.append(process.Daemons().update(live_record, title="Online Renamed"))
        except BaseException as exc:  # noqa: BLE001
            error_box.append(exc)

    thread = threading.Thread(target=run_update)
    thread.start()

    # Wait until the title_update request lands in state.json.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        loaded = state.State.load(daemon.record.folder)
        if loaded is not None and loaded.title_update is not None:
            break
        await asyncio.sleep(0.02)

    # Simulate mid-turn: _apply_title must not mutate while a turn is active.
    daemon.active = _incoming("busy")
    await daemon._apply_title()
    assert daemon.history.title() is None

    # Turn finishes -> idle _apply_title acknowledges and updates state, ExternalHistory, and broker.
    daemon.active = None
    await daemon._apply_title()
    thread.join(timeout=3.0)
    assert not thread.is_alive()
    assert error_box == []
    assert len(result_box) == 1
    assert result_box[0].state is not None and result_box[0].state.title == "Online Renamed"
    assert daemon.history.title() == "Online Renamed"
    assert daemon.broker.title == "Online Renamed"
    assert status_mock.await_count >= 1

    # Stopped external daemon update also persists title to ExternalHistory.
    daemon.record.end_beat()
    stopped = state.Record(daemon.record.folder)
    updated_stopped = process.Daemons().update(stopped, title="Stopped Renamed")
    assert updated_stopped.state is not None and updated_stopped.state.title == "Stopped Renamed"
    assert daemon.history.title() == "Stopped Renamed"


# -- 3. Foreground auto-title and Markdown export -------------------------------------------------


async def test_foreground_auto_title_and_explicit_title_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()
    harness = _ScriptedHarness()
    _install_backend(monkeypatch, harness)

    # Untitled foreground session auto-titles from the first user prompt and does not overwrite on turn 2.
    fg = ForegroundSession.create(workspace, harness.id, "model-a")
    assert fg.saved_title() is None
    await fg.prompt(Prompt("  Investigate\tthe\nauth   regression  "))
    assert fg.saved_title() == "Investigate the auth regression"
    assert concise_external_title("  Investigate\tthe\nauth   regression  ") == "Investigate the auth regression"
    await fg.prompt(Prompt("Second prompt should not rename"))
    assert fg.saved_title() == "Investigate the auth regression"

    # Explicitly titled session keeps its explicit title.
    explicit = ForegroundSession.create(workspace, harness.id, "model-a", title="Explicit Title")
    await explicit.prompt(Prompt("First user message"))
    assert explicit.saved_title() == "Explicit Title"


async def test_foreground_export_markdown_renders_rich_external_history(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()
    harness = _ScriptedHarness()
    _install_backend(monkeypatch, harness)

    fg = ForegroundSession.create(workspace, harness.id, "model-a", title="Debug Session")
    # Empty session refuses export cleanly.
    with pytest.raises(ValueError, match="Nothing to export"):
        fg.export_markdown()

    journal = ExternalHistory(fg.journal_path)
    turn = journal.begin(
        Prompt("Check `foo.py` and run tests", (Image("image/png", "AAAA"),)),
        sender="User",
        via=VIA_USER,
        group=None,
    )
    journal.append(turn, "reasoning", text="Let me inspect foo.py first.")
    journal.append(turn, "plan", items=[["completed", "Read file"], ["in_progress", "Run tests"]])
    journal.append_tool(turn, ToolCall("c1", "bash", {"command": "pytest"}))
    journal.append(turn, "tool_update", call_id="c1", title="Run test suite", arguments={"cwd": "src"})
    journal.append_tool(turn, ToolOutcome("c1", "1 passed in 0.1s\n```nested```", error=False))
    journal.append(turn, "subagent_activity", agent_id="sub-1", name="reviewer", status="completed", detail="all clean")
    journal.append(turn, "compaction", text="Older turns summarized", tokens_before=120_000, tokens_after=18_000)
    journal.append(turn, "assistant", text="All tests passed!")
    journal.append(turn, "end", text="All tests passed!", error=None, interrupted=False)

    out_path = fg.export_markdown(Path("exports/debug.md"))
    assert out_path == (workspace / "exports/debug.md").resolve()
    md = out_path.read_text(encoding="utf-8")
    assert "# Debug Session" in md
    assert f"- **Session**: `{fg.id}`" in md
    assert "- **Harness**: `scripted`" in md
    assert "## Turn 1 — User" in md
    assert "*[1 image attachment]*" in md
    assert "<summary>Thinking</summary>" in md and "Let me inspect foo.py first." in md
    assert "- [x] Read file" in md and "- [~] Run tests" in md
    assert "### Tool: `bash` — Run test suite" in md
    assert '"cwd": "src"' in md
    assert "**Result (Completed):**" in md
    assert "````\n1 passed in 0.1s\n```nested```\n````" in md
    assert "**Subagent** `reviewer` (completed): all clean" in md
    assert "**Compaction**: Older turns summarized (120,000 → 18,000 tokens)" in md
    assert "All tests passed!" in md


async def test_handoff_title_canonicality_stopped_rename_isolation_fresh_agy_and_metadata_validation(
    tmp_path, monkeypatch
):
    import json

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()
    reg = state.Registry()

    # 1. Stopped daemon record must NOT overwrite a foreground-adopted journal title on Daemons.update.
    sid = str(uuid4())
    harness = _ScriptedHarness()
    _install_backend(monkeypatch, harness)
    journal = external.history_for(reg, workspace, sid)
    journal.initialize(sid, harness.id, "model-a", foreground=False, handle="vendor:h1", title="Daemon Old")
    rec = reg.record(workspace, sid, create=True)
    rec.save(
        state.State(
            session_id=sid,
            workspace=str(workspace),
            pid=0,
            token="old-tok",
            status="idle",
            started_at=1.0,
            model="model-a",
            title="Daemon Old",
            harness=harness.id,
            permission="auto",
            live_title=True,
        )
    )
    fg = ForegroundSession.adopt_daemon(workspace, sid)
    external_session.rename_foreground_session(workspace, sid, "Foreground New")
    assert fg.saved_title() == "Foreground New"
    process.Daemons(reg).update(rec, title="Stale Daemon Title")
    assert fg.saved_title() == "Foreground New"

    # 2. Handoff back to daemon with no --title override must sync canonical journal title into record & broker.
    seen_open: list[OpenOptions] = []

    class _RecordingHarness(_ScriptedHarness):
        @asynccontextmanager
        async def open(self, opening: OpenOptions):
            seen_open.append(opening)
            yield _ScriptedConversation(opening.resume_handle or "vendor:h1", self._responder)

    rec_harness = _RecordingHarness()
    orig_daemon_cls = external.ExternalDaemon
    daemon = orig_daemon_cls(
        Options(workspace, "tok-roundtrip", session=sid, model="model-a", permission="auto", harness=rec_harness.id),
        sid,
        rec_harness,
    )
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda *_: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())
    worker = asyncio.create_task(external.serve_external(daemon.options, rec_harness))
    try:
        for _ in range(200):
            if daemon.accepting or worker.done():
                break
            await asyncio.sleep(0.01)
        assert daemon.accepting
        assert daemon.broker.title == "Foreground New"
        loaded = state.State.load(daemon.record.folder)
        assert loaded is not None and loaded.title == "Foreground New"
    finally:
        daemon.stopping.set()
        assert await asyncio.wait_for(worker, 2) == EXIT_OK

    # 3. Fresh untitled/handle-less non-exact harness (AGY-like) handed off to daemon opens with resuming=False.
    fresh_sid = str(uuid4())
    fresh_journal = external.history_for(reg, workspace, fresh_sid)
    fresh_journal.initialize(fresh_sid, rec_harness.id, "model-a", foreground=True, handle=None)
    seen_open.clear()
    fresh_daemon = orig_daemon_cls(
        Options(workspace, "tok-fresh", session=fresh_sid, model="model-a", permission="auto", harness=rec_harness.id),
        fresh_sid,
        rec_harness,
    )
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: fresh_daemon)
    monkeypatch.setattr(fresh_daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(fresh_daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(fresh_daemon.broker, "set_status", AsyncMock())
    worker2 = asyncio.create_task(external.serve_external(fresh_daemon.options, rec_harness))
    try:
        for _ in range(200):
            if fresh_daemon.accepting or worker2.done():
                break
            await asyncio.sleep(0.01)
        assert fresh_daemon.accepting
        assert len(seen_open) == 1 and seen_open[0].resuming is False
    finally:
        fresh_daemon.stopping.set()
        assert await asyncio.wait_for(worker2, 2) == EXIT_OK

    # 4. Malformed metadata in summary() returns None and adopt_foreground() raises ValueError cleanly.
    bad_sid = str(uuid4())
    bad_journal = external.history_for(reg, workspace, bad_sid)
    bad_journal.path.parent.mkdir(parents=True, exist_ok=True)
    bad_journal.path.write_text("", encoding="utf-8")
    bad_journal._metadata_path.write_text(
        json.dumps(
            {
                "session_id": bad_sid,
                "harness": "agy",
                "model": 123,
                "foreground": False,
                "foreground_workspace_write": "false",
            }
        ),
        encoding="utf-8",
    )
    assert bad_journal.summary(bad_sid) is None
    with pytest.raises(ValueError, match="needs a model"):
        bad_journal.adopt_foreground(bad_sid)
