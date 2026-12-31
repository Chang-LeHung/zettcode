"""Native tool approval with a scripted model and the broker's real choice protocol (no sockets)."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from zett_agent.messages import ToolMessage
from zett_agent.model import ModelUsage

from broker_helpers import eventually
from sdk_helpers import ScriptedModel, asks_for, call, config_for, models, wire
from zettcode.broker.choices import MAX_APPROVAL_BODY, SHELL_APPROVAL_OPTIONS, Choice
from zettcode.broker.client import BrokerClient
from zettcode.broker.hub import Hub
from zettcode.daemon.run import Daemon, Options
from zettcode.engine import core as runtime_module
from zettcode.messaging.messenger import Messenger
from zettcode.sdk import Client, IncomingMessage
from zettcode.sdk.errors import RunTimeoutError
from zettcode.sdk.events import ApprovalRequested
from zettcode.wire import SessionCache


class ChoiceWire:
    """Deliver the broker client's JSON lines through a Hub without binding a TCP socket."""

    def __init__(self, hub: Hub, client: BrokerClient, session_id: str | None = None):
        self.hub, self.client = hub, client
        self.peer = hub.admit(lambda _code: None)
        client._ws = self
        client._connected = True
        if session_id is not None:
            hub.hear(self.peer, {"op": "session", "session_id": session_id})
        self.reading = asyncio.create_task(self._read())

    async def send(self, raw: str) -> None:
        self.hub.hear(self.peer, json.loads(raw))

    async def _read(self) -> None:
        while True:
            await self.client._heard(self, json.dumps(await self.peer.next_line()))

    async def close(self) -> None:
        if self.reading.done():
            return
        self.hub.release(self.peer)
        self.client._drop()
        self.reading.cancel()
        await asyncio.gather(self.reading, return_exceptions=True)


@pytest.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemons"))
    first, second = models("scripted", "other")
    config = config_for(tmp_path, models=(first, replace(second, context_window=64_000)))
    async with Client(config=config, permission="ask") as client:
        hub = Hub()
        messenger = client._messenger = Messenger(workspace=config.workspace)
        messenger.describe(client.session.id, "Native daemon", busy=False)
        owner = ChoiceWire(hub, messenger.client, client.session.id)
        reader = BrokerClient()
        viewer = ChoiceWire(hub, reader)
        daemon = Daemon(client, Options(config.workspace, "test", permission="ask"))
        try:
            # The wire replaces broker startup, not the daemon's claim of its own descriptor.
            await daemon.mark("starting")
            await daemon.mark("idle")
            yield daemon, reader, owner, viewer
        finally:
            await viewer.close()
            await owner.close()


async def test_native_client_reports_model_and_context_through_the_broker(world, monkeypatch):
    daemon, observer, owner, _ = world
    client = daemon.client
    session_id = client.session.id
    providers = {
        "scripted": ScriptedModel("done", usage=ModelUsage(input_tokens=1600, cache_read_tokens=1200)),
        "other": ScriptedModel("done again", usage=ModelUsage(input_tokens=2300, cache_reported=False)),
    }
    monkeypatch.setattr(runtime_module, "_build_provider", lambda selected: providers[selected.model])
    # This wire bypasses Messenger.start(), so mark it started for use_model's immediate update.
    monkeypatch.setattr(client._messenger, "_started", True)

    def observed():
        return next((peer for peer in observer.roster if peer.session_id == session_id), None)

    client.report_work(None)
    before = await eventually(lambda: (peer := observed()) and peer.model and peer)
    assert (before.model, before.context_tokens) == (client.model.name, None)

    await client.prompt("say hello")
    after = await eventually(lambda: (peer := observed()) and peer.context_tokens == 1600 and peer)
    assert (after.model, after.context_window) == (client.model.name, client.model.context_window)
    [row] = owner.hub.graph()["sessions"]
    assert (row["model"], row["context_tokens"], row["context_window"]) == (
        client.model.name,
        1600,
        client.model.context_window,
    )

    await daemon.mark("idle")
    assert after.cache_hit_rate == row["cache_hit_rate"] == daemon.record.state.cache_hit_rate == 0.75
    cache = SessionCache(1200, 1600, 1, 1, True)
    assert after.session_cache == daemon.record.state.session_cache == cache
    assert row["session_cache"] == cache.to_wire()
    assert after.branch_cache == daemon.record.state.branch_cache == client.branch_cache
    assert row["branch_cache"] == client.branch_cache.to_wire()
    assert after.branch_cache.rate == client.usage.cache_hit_rate
    assert daemon.record.state.context_tokens == 1600
    daemon.record.change(lambda state: replace(state, requested_model="other"))
    await daemon._apply_requests()
    switched = await eventually(lambda: (peer := observed()) and peer.model == "other" and peer)
    assert (switched.context_tokens, switched.context_window) == (None, 64_000)
    assert daemon.record.state.context_tokens is None
    # The next status write must not restore the stale level from cumulative usage.
    await daemon.mark("working")
    assert daemon.record.state.context_tokens is None
    assert daemon.record.state.input_tokens == 1600
    assert switched.cache_hit_rate == daemon.record.state.cache_hit_rate == 0.75

    await client.prompt("ask the other model")
    measured = await eventually(lambda: (peer := observed()) and peer.context_tokens == 2300 and peer)
    assert (measured.model, measured.context_window) == ("other", 64_000)
    await daemon.mark("idle")
    assert daemon.record.state.context_tokens == 2300
    assert measured.cache_hit_rate is daemon.record.state.cache_hit_rate is None


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell syntax")
@pytest.mark.parametrize("direct", [False, True])
async def test_native_shell_asks_for_each_exact_call_and_only_runs_the_allowed_one(world, monkeypatch, direct):
    daemon, reader, _, viewer = world
    # A relative path with spaces tests both the workspace anchor and the unnormalized work_dir argument.
    directory = daemon.client.workspace / " chosen dir "
    directory.mkdir()
    marker = directory / "marker"
    command = "  printf '%s\\n' hello >> marker\n"
    calls = [
        asks_for(call("bash", {"command": command, "work_dir": directory.name}, call_id=f"shell-{i}")) for i in range(2)
    ]
    model = wire(monkeypatch, ScriptedModel(*calls, "done"))
    seen: list[Choice] = []
    reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
    await eventually(lambda: viewer.peer.choosing)

    async def no_remote_reply(*args):
        return None

    monkeypatch.setattr(daemon.client, "send_back", no_remote_reply)
    work = asyncio.create_task(daemon._once(IncomingMessage("sender", "sender", "run", direct=direct)))
    try:
        first = await eventually(lambda: seen and seen[0])
        assert first.approval and first.options == SHELL_APPROVAL_OPTIONS
        assert not first.allow_text and not first.multiple
        fields = {line.split(": ", 1)[0]: json.loads(line.split(": ", 1)[1]) for line in first.body.splitlines()}
        assert fields == {
            "Workspace": str(daemon.client.workspace),
            "Working directory argument": directory.name,
            "Command (JSON string)": command,
        }
        assert not marker.exists(), "the real shell extension is holding the call"
        assert await reader.answer_choice(first, 1)
        second = await eventually(lambda: seen and seen[0].id != first.id and seen[0])
        assert second.body == first.body and marker.read_text(encoding="utf-8") == "hello\n"
        assert not await reader.answer_choice(first, 1)
        assert await reader.answer_choice(second, 0)
        await asyncio.wait_for(work, 3)
        assert marker.read_text(encoding="utf-8") == "hello\n"
        results = [m for m in model.requests[-1].messages if isinstance(m, ToolMessage)]
        assert [result.success for result in results] == [True, False]
        assert daemon.client.permission == "ask"
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell syntax")
@pytest.mark.parametrize(("selection", "expected_level"), [(2, "safe"), (3, "full")])
async def test_native_shell_approval_can_change_daemon_permission_live(world, monkeypatch, selection, expected_level):
    daemon, reader, _, viewer = world
    seen: list[Choice] = []
    reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
    await eventually(lambda: viewer.peer.choosing)
    session_id = daemon.client.session.id
    task = asyncio.create_task(daemon._approve(ApprovalRequested(session_id, "perm-1", "echo upgraded")))
    try:
        pending = await eventually(lambda: seen and seen[0])
        assert pending.options == SHELL_APPROVAL_OPTIONS
        assert await reader.answer_choice(pending, selection)
        assert await asyncio.wait_for(task, 2) is True
        assert daemon.client.permission == expected_level
        assert daemon.options.permission == expected_level
        assert daemon.record.state is not None and daemon.record.state.permission == expected_level
        saved_rev = daemon.record.state.permission_revision
        assert saved_rev
        # Session persisted permission must NOT be polluted by daemon live upgrades (remember=False)!
        assert daemon.client._agent.runtime.persistence.session_permission(session_id) is None
        # Subsequent mark("idle") must preserve both upgraded permission AND permission_revision!
        await daemon.mark("idle")
        assert daemon.record.state is not None
        assert daemon.record.state.permission == expected_level
        assert daemon.record.state.permission_revision == saved_rev
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_live_permission_upgrade_checks_ownership_and_fails_closed_on_errors(world, monkeypatch):
    daemon, reader, _, viewer = world
    seen: list[Choice] = []
    reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
    await eventually(lambda: viewer.peer.choosing)

    # 1. Foreign owner token in record -> MUST NOT overwrite foreign record, fails closed, rolls back!
    foreign_state = replace(daemon.record.state, token="other-launch-token", permission="ask")
    daemon.record.save(foreign_state)
    assert await daemon._apply_live_permission("full") is False
    assert daemon.client.permission == "ask"
    assert daemon.options.permission == "ask"
    assert daemon.record.state is not None and daemon.record.state.token == "other-launch-token"
    assert daemon.record.state.permission == "ask"

    # Restore ownership and clear stopping flag
    daemon.stopping.clear()
    daemon.record.save(replace(foreign_state, token=daemon.options.token))

    # 2. use_permission raising fails closed cleanly!
    monkeypatch.setattr(daemon.client, "use_permission", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("nope")))
    assert await daemon._apply_live_permission("full") is False
    assert daemon.options.permission == "ask"


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell syntax")
async def test_parallel_queued_shell_approvals_honor_live_full_upgrade(world, monkeypatch):
    daemon, reader, _, viewer = world
    calls = [call("bash", {"command": f"echo {word} > {word}"}, call_id=word) for word in ("p1", "p2")]
    model = wire(monkeypatch, ScriptedModel(asks_for(*calls), "done"))
    seen: list[Choice] = []
    reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
    await eventually(lambda: viewer.peer.choosing)
    work = asyncio.create_task(daemon._once(IncomingMessage("sender", "sender", "run")))
    try:
        first = await eventually(lambda: seen and seen[0])
        assert await reader.answer_choice(first, 3)  # Upgrade to Full access on first call!
        await asyncio.wait_for(work, 3)
        results = [m for m in model.requests[-1].messages if isinstance(m, ToolMessage)]
        assert {m.tool_call_id: m.success for m in results} == {"p1": True, "p2": True}
        assert Path("p1").exists() and Path("p2").exists()
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_a_concurrent_native_shell_approval_does_not_replace_or_share_the_pending_choice(world):
    daemon, reader, owner, viewer = world
    seen: list[Choice] = []
    reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
    await eventually(lambda: viewer.peer.choosing)
    session_id = daemon.client.session.id
    first = asyncio.create_task(daemon._approve(ApprovalRequested(session_id, "first", "echo first")))
    try:
        pending = await eventually(lambda: seen and seen[0])
        assert 'Command (JSON string): "echo first"' in pending.body
        second = ApprovalRequested(session_id, "second", "echo second")
        assert await asyncio.wait_for(daemon._approve(second), 2) is False
        assert not first.done() and seen == [pending] and owner.peer.choice == pending
        assert await reader.answer_choice(pending, 1)
        assert await asyncio.wait_for(first, 2) is True
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.parametrize("withdraw", [False, True])
async def test_parallel_model_calls_review_separately_until_withdrawn(world, monkeypatch, withdraw):
    daemon, reader, _, viewer = world
    calls = [call("bash", {"command": f"echo {word} > {word}"}, call_id=word) for word in ("first", "second")]
    model = wire(monkeypatch, ScriptedModel(asks_for(*calls), "done"))
    seen: list[Choice] = []
    reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
    await eventually(lambda: viewer.peer.choosing)
    daemon.inbox._busy = True  # Keep any accepted followup behind this turn.
    work = asyncio.create_task(daemon._turn(IncomingMessage("sender", "sender", "run")))
    try:
        first = await eventually(lambda: seen and seen[0])
        if withdraw:
            receipt = daemon.take(IncomingMessage("sender", "sender", "next", mode="followup"))
            assert receipt.accepted and receipt.disposition == "queued"
        else:
            assert await reader.answer_choice(first, 0)
            second = await eventually(lambda: seen and seen[0].id != first.id and seen[0])
            assert first.body != second.body
            assert not await reader.answer_choice(first, 1)
            assert await reader.answer_choice(second, 0)
        await asyncio.wait_for(work, 3)
        results = [m for m in model.requests[-1].messages if isinstance(m, ToolMessage)]
        assert {m.tool_call_id: m.success for m in results} == {"first": False, "second": False}
        assert not Path("first").exists() and not Path("second").exists()
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_native_shell_approval_is_routed_on_an_interrupted_runs_continuation(world, monkeypatch):
    daemon, reader, _, viewer = world
    client = daemon.client

    async def blocked(_request):
        await asyncio.Event().wait()
        return "unreachable"

    model = wire(monkeypatch, ScriptedModel(blocked, asks_for(call("bash", {"command": "echo hello"})), "continued"))
    with pytest.raises(RunTimeoutError):
        await client.session.prompt("original prompt", timeout=0.2)
    assert await client.session.resumable() is not None
    seen: list[Choice] = []
    reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
    await eventually(lambda: viewer.peer.choosing)

    work = asyncio.create_task(daemon._resume())
    try:
        pending = await eventually(lambda: seen and seen[0])
        assert pending.approval and 'Command (JSON string): "echo hello"' in pending.body
        assert await reader.answer_choice(pending, 0)
        assert await asyncio.wait_for(work, 3) == "continued"
        result = next(m for m in model.requests[-1].messages if isinstance(m, ToolMessage))
        assert not result.success
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_native_shell_reconnect_does_not_reopen_or_reuse_an_approval(world, monkeypatch):
    daemon, reader, owner, viewer = world
    approval = asks_for(call("bash", {"command": "echo hello > marker"}))
    wire(monkeypatch, ScriptedModel(approval, "first", approval, "second"))
    seen: list[Choice] = []
    reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
    await eventually(lambda: viewer.peer.choosing)
    incoming = IncomingMessage("sender", "sender", "run")

    first = asyncio.create_task(daemon._once(incoming))
    try:
        stale = await eventually(lambda: seen and seen[0])
        await owner.close()
        await asyncio.wait_for(first, 3)
        await eventually(lambda: not seen)
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)

    reconnected = ChoiceWire(owner.hub, owner.client, daemon.client.session.id)
    fresh = asyncio.create_task(daemon._once(incoming))
    try:
        pending = await eventually(lambda: seen and seen[0])
        assert pending.id != stale.id
        assert not await reader.answer_choice(stale, 1)
        assert await reader.answer_choice(pending, 0)
        await asyncio.wait_for(fresh, 3)
        assert not Path("marker").exists()
    finally:
        fresh.cancel()
        await asyncio.gather(fresh, return_exceptions=True)
        await reconnected.close()


@pytest.mark.parametrize(
    "lost", ["no listener", "owner", "terminal", "inbound", "inbound after answer", "run closed", "oversize"]
)
async def test_native_shell_approval_loss_never_runs_the_command(world, monkeypatch, lost):
    daemon, reader, owner, viewer = world
    command = "echo hello > marker"
    if lost == "oversize":
        command += " " * MAX_APPROVAL_BODY
    wire(monkeypatch, ScriptedModel(asks_for(call("bash", {"command": command})), "done"))
    seen: list[Choice] = []
    if lost != "no listener":
        reader.subscribe_choices(lambda choices: seen.__setitem__(slice(None), choices))
        await eventually(lambda: viewer.peer.choosing)

    work = asyncio.create_task(daemon._once(IncomingMessage("sender", "sender", "run")))
    try:
        if lost not in ("no listener", "oversize"):
            pending = await eventually(lambda: seen and seen[0])
            assert not Path("marker").exists()
            if lost == "terminal":
                await viewer.close()
            elif lost == "owner":
                await owner.close()
            elif lost.startswith("inbound"):
                if lost == "inbound after answer":
                    # Finish the broker request without yielding back to the SDK's approval handler yet.
                    pending_task = daemon._choice_task
                    assert pending_task is not None
                    assert await reader.answer_choice(pending, 1)
                    assert await pending_task == 1
                    assert daemon._choice_task is pending_task
                daemon.inbox._busy = True
                receipt = daemon.take(IncomingMessage("sender", "sender", "next", mode="followup"))
                assert receipt.accepted and receipt.disposition == "queued"
            else:
                assert daemon.client._stream is not None
                await daemon.client._stream.aclose()
            await eventually(lambda: not seen)
            assert not await reader.answer_choice(pending, 1)
        await asyncio.wait_for(work, 3)
        assert not Path("marker").exists()
        assert daemon._choice_task is None and owner.peer.choice is None
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_live_permission_retries_on_oserror_lock_contention(world, monkeypatch):
    daemon, _, _, _ = world
    original_editing = daemon.record.editing
    attempts = 0

    def flaky_editing(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError("Resource temporarily unavailable")
        return original_editing(*args, **kwargs)

    monkeypatch.setattr(daemon.record, "editing", flaky_editing)
    assert await daemon._apply_live_permission("safe") is True
    assert attempts == 3
    assert daemon.client.permission == "safe"
    persisted = daemon.record.state
    assert persisted is not None and persisted.permission == "safe" and persisted.permission_revision


async def test_mark_starting_preserves_permission_revision(world):
    daemon, _, _, _ = world
    assert await daemon._apply_live_permission("safe") is True
    persisted = daemon.record.state
    assert persisted is not None and persisted.permission_revision
    saved_rev = persisted.permission_revision

    # Simulate previous daemon stopping cleanly, then a restart/resume marking "starting"
    daemon.record.save(replace(persisted, status="stopping"))
    daemon.record.end_beat()
    daemon._permission_revision = ""
    await daemon.mark("starting")
    after = daemon.record.state
    assert after is not None and after.permission_revision == saved_rev
    assert daemon._permission_revision == saved_rev
