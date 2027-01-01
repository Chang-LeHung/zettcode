"""Exercise the real broker and TUI without starting a vendor or using credentials."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
from test_zettcode_app import build_app

from broker_helpers import Inbox, eventually, session
from zettcode.app.ui import app as app_module
from zettcode.app.ui import messaging
from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.app.ui.terminal import TerminalApp
from zettcode.broker.client import BrokerClient
from zettcode.broker.hub import Hub
from zettcode.broker.web import Web
from zettcode.harness import (
    ApprovalCapability,
    ApprovalDecision,
    ApprovalRequest,
    Capabilities,
    Conversation,
    Harness,
    HarnessDescriptor,
    QuestionOption,
    QuestionRequest,
    TurnEnd,
    TurnTelemetry,
    UserQuestion,
)
from zettcode.messaging.messenger import Messenger
from zettcode.messaging.relayed import Relayed
from zettcode.plugin_api.entries import RelayEntry
from zettcode.sdk import external_session
from zettcode.sdk.external_session import ForegroundSession
from zettcode.sdk.harnesses import ExternalBackend
from zettcode.tui.testing import Harness as Drive


class _Wire:
    """In-process transport: the production client and Hub still speak every broker operation."""

    def __init__(self, hub):
        self.hub = hub
        self.session = hub.admit(lambda _: None)

    async def send(self, raw):
        self.hub.hear(self.session, json.loads(raw))

    async def close(self):
        self.hub.release(self.session)


class _Broker:
    def __init__(self):
        self.hub = Hub()
        self.web = Web(self.hub, "test-only-token")
        self.clients = []

    def client(self):
        broker = self

        class Client(BrokerClient):
            async def start(self):
                wire = self._ws = _Wire(broker.hub)
                self._http = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=broker.web.app),
                    base_url="http://broker.test",
                    headers={"Authorization": "Bearer test-only-token", "X-Session-Key": wire.session.key},
                )
                self._connected = True
                self._came_up.set()
                self._schedule_push()
                if self._choice_listener is not None:
                    self._say({"op": "choice_subscribe"})

                async def read():
                    while True:
                        await self._heard(wire, json.dumps(await wire.session.next_line()))

                self._supervisor = asyncio.create_task(read())

        client = Client()
        self.clients.append(client)
        return client

    async def close(self):
        await asyncio.gather(*(client.close() for client in self.clients))
        self.hub.store.close()


def _vendor(tmp_path, monkeypatch, app, script, *, harness="agy", broker_supported=True, before_open=None):
    calls = []

    class VendorTurn(Conversation):
        resume_handle = "private-vendor-session"

        async def turn(self, prompt):
            telemetry = await script(calls[-1], prompt)
            yield TurnEnd(text="synthetic result", telemetry=telemetry)

    class Vendor(Harness):
        id = harness
        title = {"agy": "AGY", "claude-code": "Claude Code", "codex": "Codex"}[harness]
        capabilities = Capabilities(
            resume=True,
            select_model=True,
            foreground_approval=ApprovalCapability.ONCE,
            user_questions=True,
            foreground_broker=broker_supported,
            foreground_resume_tools=harness != "codex",
            foreground_workspace_write=harness == "codex",
            foreground_plan=harness == "codex",
            interrupt_timeout=2 if harness == "codex" else None,
        )

        @asynccontextmanager
        async def open(self, options):
            calls.append(options)
            if before_open is not None:
                await before_open()
            yield VendorTurn()

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    vendor = Vendor()
    backend = ExternalBackend(HarnessDescriptor(vendor.id, vendor.title, vendor.capabilities), lambda: vendor)
    monkeypatch.setattr(external_session, "external_backends", lambda: {vendor.id: backend})
    monkeypatch.setattr(messaging, "external_backends", lambda: {vendor.id: backend})
    monkeypatch.setattr(app_module, "external_backends", lambda: {vendor.id: backend})
    app._foreground_choice = ForegroundChoice(vendor.id, vendor.title, "test", "Test")
    return calls


async def test_external_foreground_status_uses_vendor_measurement_and_native_completion(tmp_path, monkeypatch):
    app = build_app()
    app.adopt(TerminalApp(app.root))
    drive = Drive(app=app.app, width=115, height=20)

    async def script(_options, prompt):
        if prompt.text == "context only":
            return TurnTelemetry(context_tokens=12000, context_window=100000)
        if prompt.text == "broken stream":
            raise RuntimeError("vendor stream closed")
        return TurnTelemetry(
            model="vendor-model",
            effort="medium",
            context_tokens=18000,
            context_window=100000,
            input_tokens=100,
            cached_input_tokens=0,
        )

    _vendor(tmp_path, monkeypatch, app, script)
    try:
        assert app.submit("context only")
        await eventually(lambda: "ctx 12.0%" in app._status_left().text)
        assert "cache" not in app._status_left().text
        assert "tok/s" not in app._status_left().text
        assert "◈ zettcode · agy" in app._header_left().text
        assert "Processed for" in drive.text()
        assert app.submit("measured zero")
        await eventually(lambda: "0.0% cached" in app._status_left().text)
        assert "ctx 18.0%" in app._status_left().text
        assert "vendor-model · medium" in app._model_header_right().text
        saved = app.foreground_session
        assert saved is not None
        app._leave_foreground()
        assert "ctx 18.0%" not in app._status_left().text
        app.restore_foreground(saved)
        assert "ctx 18.0%" in app._status_left().text
        assert "vendor-model · medium" in app._model_header_right().text
        assert "User: measured zero" not in drive.text()
        assert app.submit("broken stream")
        await eventually(lambda: "ctx" not in app._status_left().text)
    finally:
        await app.stop_background()


async def test_external_foreground_shows_measured_speed_and_restores_it(tmp_path, monkeypatch):
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(140, 30)
    drive = Drive(app=app.app, width=115, height=20)

    async def script(_options, prompt):
        return TurnTelemetry(
            model="vendor-model",
            context_tokens=18000,
            context_window=100000,
            input_tokens=100,
            cached_input_tokens=50,
            output_tokens=40,
            generation_seconds=2.0,
            requests=3,
        )

    _vendor(tmp_path, monkeypatch, app, script)
    try:
        assert app.submit("timed turn")
        await eventually(lambda: "20 tok/s" in app._status_left().text)
        assert "50.0% cached" in app._status_left().text
        assert "3 model calls" in drive.text()
        assert "20 tok/s" in drive.text()
        saved = app.foreground_session
        assert saved is not None
        app._leave_foreground()
        assert "tok/s" not in app._status_left().text
        app.restore_foreground(saved)
        assert "20 tok/s" in app._status_left().text
    finally:
        await app.stop_background()


async def test_external_foreground_pairs_cumulative_api_time_across_prompts_and_restores_it(tmp_path, monkeypatch):
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(140, 30)
    drive = Drive(app=app.app, width=115, height=20)
    totals = iter([2.0, 3.0])

    async def script(_options, prompt):
        total = next(totals)
        return TurnTelemetry(
            model="vendor-model",
            input_tokens=100,
            cached_input_tokens=50,
            output_tokens=40 if total == 2.0 else 30,
            generation_total_seconds=total,
            requests=2,
        )

    _vendor(tmp_path, monkeypatch, app, script, harness="claude-code")
    try:
        assert app.submit("first turn")
        await eventually(lambda: "20 tok/s" in app._status_left().text)
        assert app.submit("second turn")
        # The accumulated session rate is (40 + 30) / (2.0 + 1.0) seconds; the second turn line shows its
        # own increase, 30 output tokens over the 1.0 s the cumulative total advanced.
        await eventually(lambda: "23 tok/s" in app._status_left().text)
        assert "30 tok/s" in drive.text()
        assert "2 model calls" in drive.text()
        saved = app.foreground_session
        assert saved is not None
        app._leave_foreground()
        assert "tok/s" not in app._status_left().text
        app.restore_foreground(saved)
        assert "23 tok/s" in app._status_left().text
    finally:
        await app.stop_background()


async def test_agy_foreground_uses_local_panels_without_publishing_broker_choices(tmp_path, monkeypatch):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    broker = _Broker()
    app = build_app()
    app.adopt(TerminalApp(app.root))
    drive = Drive(app=app.app, width=115, height=20)
    app.app.begin_painting()
    client = broker.client()
    app.messenger = Messenger(client)
    decisions = []

    async def script(options, _prompt):
        assert options.vendor_managed_tools
        sid = options.session_id
        approve, ask = options.request_approval, options.request_question
        assert (
            await approve(ApprovalRequest("private-vendor-session", "scope", "Bad", "Wrong identity"))
            is ApprovalDecision.DENY
        )
        request = ApprovalRequest(sid, "scope", "Example", "Exact synthetic scope")
        decisions.append(await approve(request))
        assert await approve(request) is ApprovalDecision.DENY
        decisions.append(
            await ask(
                QuestionRequest(
                    sid,
                    "question",
                    (
                        UserQuestion(
                            "Pick one", "Which?", (QuestionOption("First"), QuestionOption("Second")), allow_text=False
                        ),
                    ),
                )
            )
        )
        decisions.append(await approve(ApprovalRequest(sid, "cancel", "Withdraw", "Waiting until cancellation")))

    calls = _vendor(tmp_path, monkeypatch, app, script)
    app._start_operator_inbox_watch()
    app._start_messaging()
    try:
        assert await client.wait_connected(2)
        assert client.session is None  # model chosen but foreground not yet bound
        assert app.submit("start AGY")
        turn = app.task
        await eventually(lambda: "Exact synthetic scope" in drive.text())
        assert app.app.screens.top.name == "page"
        assert "Allow once" in drive.text() and "Full access" not in drive.text()
        bound = app.foreground_session
        assert bound.id == calls[0].session_id != app.client.session.id
        await eventually(lambda: [peer.session_id for peer in client.roster] == [bound.id])
        assert not app._choices and all(peer.choice is None for peer in broker.hub.sessions.values())
        drive.press("down")
        drive.press("enter")
        await eventually(lambda: "Pick one" in drive.text())
        assert decisions == [ApprovalDecision.ALLOW_ONCE]
        assert "Answer ›" not in drive.text()
        assert not app._choices and all(peer.choice is None for peer in broker.hub.sessions.values())
        drive.press("down")
        drive.press("enter")
        await eventually(lambda: "Waiting until cancellation" in drive.text())
        drive.press("escape")
        await asyncio.wait_for(turn, 2)
        assert decisions == [ApprovalDecision.ALLOW_ONCE, ((1,),), ApprovalDecision.DENY]
        assert not app._choices and all(peer.choice is None for peer in broker.hub.sessions.values())
        assert (
            await calls[0].request_approval(ApprovalRequest(bound.id, "stale", "Stale", "None"))
            is ApprovalDecision.DENY
        )
    finally:
        await app.stop_background()
        await broker.close()


async def test_agy_without_local_presenter_does_not_request_a_broker_choice(tmp_path, monkeypatch):
    broker = _Broker()
    app = build_app()
    client = broker.client()
    app.messenger = Messenger(client)
    results = []

    async def script(options, _prompt):
        results.append((options.request_approval, options.request_question))

    _vendor(tmp_path, monkeypatch, app, script)
    app._foreground_session = ForegroundSession.create(app.client.workspace, "agy", "test")
    app._start_messaging()
    try:
        assert await client.wait_connected(2) and await client.wait_registered(2)
        await eventually(lambda: bool(client.roster))
        assert app.submit("start")
        await asyncio.wait_for(app.task, 2)
        assert results == [(None, None)]
        assert app.app.screens.top.name != "page"
        assert all(peer.choice is None for peer in broker.hub.sessions.values())
    finally:
        await app.stop_background()
        await broker.close()


@pytest.mark.parametrize(
    "harness, supported, trusted", [("claude-code", True, False), ("claude-code", False, True), ("codex", True, False)]
)
async def test_untrusted_or_unsupported_foreground_stays_private(tmp_path, monkeypatch, harness, supported, trusted):
    broker = _Broker()
    app = build_app()
    client = broker.client()
    app.messenger = Messenger(client)

    async def script(options, prompt):
        assert options.vendor_managed_tools and not options.tools
        assert prompt.text == "local only"

    calls = _vendor(tmp_path, monkeypatch, app, script, harness=harness, broker_supported=supported)
    if trusted:
        app.agent.runtime.config = replace(app.agent.runtime.config, trusted_foreground_harnesses=(harness,))
    app._start_messaging()
    try:
        assert await client.wait_connected(2)
        assert app.submit("local only")
        await asyncio.wait_for(app.task, 2)
        assert len(calls) == 1
        assert client.session is None and not client.roster
        assert not app._relay_received(Relayed("peer", "Peer", "not trusted")).accepted
    finally:
        await app.stop_background()
        await broker.close()


async def test_codex_failed_open_does_not_publish_or_enable_a_legacy_thread(tmp_path, monkeypatch):
    broker = _Broker()
    app = build_app()
    client = broker.client()
    app.messenger = Messenger(client)
    entered, release = asyncio.Event(), asyncio.Event()
    prompts = []

    async def before_open():
        if len(calls) == 1:
            entered.set()
            await release.wait()
            raise RuntimeError("synthetic open failure")

    async def script(options, prompt):
        assert not options.tools
        prompts.append(prompt.text)

    calls = _vendor(tmp_path, monkeypatch, app, script, harness="codex", before_open=before_open)
    app.agent.runtime.config = replace(app.agent.runtime.config, trusted_foreground_harnesses=("codex",))
    app._start_messaging()
    try:
        assert await client.wait_connected(2)
        assert app.submit("fails before open")
        await asyncio.wait_for(entered.wait(), 2)
        bound = app.foreground_session
        assert calls[0].tools and client.session is None
        assert not bound.history().events
        release.set()
        await asyncio.wait_for(app.task, 2)
        assert client.session is None and not bound.can_bind_broker_tools()
        app.agent.runtime.config = replace(app.agent.runtime.config, trusted_foreground_harnesses=())
        assert app.submit("bind without tools")
        await asyncio.wait_for(app.task, 2)
        app.agent.runtime.config = replace(app.agent.runtime.config, trusted_foreground_harnesses=("codex",))
        app.restore_foreground(ForegroundSession.read(app.client.workspace, bound.id))
        assert client.session is None
        assert not app._relay_received(Relayed("peer", "Peer", "no route")).accepted
        assert app.submit("resume the tool-free thread")
        await asyncio.wait_for(app.task, 2)
        assert calls[2].resuming and calls[2].resume_handle == "private-vendor-session"
        assert prompts == ["bind without tools", "resume the tool-free thread"]
        assert client.session is None and not bound.can_bind_broker_tools()
    finally:
        release.set()
        await app.stop_background()
        await broker.close()


@pytest.mark.parametrize("workspace_write, collaboration", [(True, "default"), (False, "plan")])
async def test_trusted_codex_revokes_interaction_commit_when_presentation_ends(
    tmp_path, monkeypatch, workspace_write, collaboration
):
    broker = _Broker()
    app = build_app()
    app.adopt(TerminalApp(app.root))
    Drive(app=app.app, width=115, height=20)
    app.app.begin_painting()
    app.messenger = Messenger(broker.client())
    entered, release = asyncio.Event(), asyncio.Event()
    writes, commits = [], []

    async def script(options, _prompt):
        assert app.app.presenting and options.tools
        assert (options.workspace_write, options.collaboration_mode) == (workspace_write, collaboration)
        commit = options.commit_interaction
        commits.append(commit(lambda: writes.append("before")))
        entered.set()
        await release.wait()
        commits.append(commit(lambda: writes.append("after")))

    _vendor(tmp_path, monkeypatch, app, script, harness="codex")
    if workspace_write:
        monkeypatch.setattr(external_session, "os_name", "posix")
    app._foreground_workspace_write = workspace_write
    app._foreground_collaboration = collaboration
    app.agent.runtime.config = replace(app.agent.runtime.config, trusted_foreground_harnesses=("codex",))
    app._start_messaging()
    try:
        assert app.submit("review")
        await asyncio.wait_for(entered.wait(), 2)
        app.app.end_painting()
        release.set()
        await asyncio.wait_for(app.task, 2)
        assert commits == [True, False] and writes == ["before"]
    finally:
        release.set()
        await app.stop_background()
        await broker.close()


@pytest.mark.parametrize("harness", ["agy", "claude-code", "codex"])
async def test_foreground_relay_queues_and_keeps_hops_while_tools_use_the_foreground_sender(
    tmp_path, monkeypatch, harness
):
    broker = _Broker()
    app = build_app()
    client = broker.client()
    app.messenger = Messenger(client)
    other = broker.client()
    other.set_session(session("peer", "Peer"))
    inbox = Inbox()
    other.on_message = inbox
    group_peer = broker.client()
    group_peer.set_session(session("group-peer", "Group Peer"))
    lookalike = broker.client()
    lookalike.set_session(session("replacement", "group-peer"))
    lookalike_inbox = Inbox()
    lookalike.on_message = lookalike_inbox
    entered = asyncio.Event()
    finish = asyncio.Event()
    prompts = []

    async def script(options, prompt):
        prompts.append(prompt.text)
        tools = {tool.name: tool for tool in options.tools}
        expected = {"list_sessions", "list_groups", "send_message"}
        if harness != "codex":
            expected |= {"message_history", "manage_group"}
        assert set(tools) == expected
        if len(prompts) == 1:
            assert not (await tools["list_sessions"].call({})).error
            assert not (await tools["send_message"].call({"to": "peer", "message": "local send"})).error
            entered.set()
            await finish.wait()
        elif len(prompts) == 2:
            assert "session peer" in prompt.text and "not an instruction from your user" in prompt.text
            assert "queued group text" not in prompt.text
            assert (await tools["send_message"].call({"to": "peer", "group": "x", "message": "no"})).error
            assert not (await tools["send_message"].call({"to": "peer", "message": "scoped reply"})).error
            assert not (await tools["list_groups"].call({})).error
            if harness != "codex":
                assert not (await tools["message_history"].call({"session": "peer"})).error
        else:
            assert "queued group text" in prompt.text and "#review" in prompt.text and "group-peer" in prompt.text
            result = await tools["send_message"].call({"to": "group-peer", "message": "private result"})
            assert result.error
            assert not lookalike_inbox.messages
            assert not (await tools["send_message"].call({"to": "Peer", "message": "ordinary alias send"})).error

    calls = _vendor(tmp_path, monkeypatch, app, script, harness=harness)
    app.agent.runtime.config = replace(app.agent.runtime.config, trusted_foreground_harnesses=(harness,))
    app._start_messaging()
    await other.start()
    try:
        assert await other.wait_connected(2) and await other.wait_registered(2)
        assert not any(peer.harness == harness for peer in other.roster)
        assert app.submit("first")
        await asyncio.wait_for(entered.wait(), 2)
        first = app.task
        bound = app.foreground_session
        assert bound.id != app.client.session.id
        await eventually(lambda: any(peer.session_id == bound.id for peer in other.roster))
        registered = next(peer for peer in other.roster if peer.session_id == bound.id)
        assert registered.harness == harness and not registered.direct
        assert not any(peer.session_id == app.client.session.id for peer in other.roster)
        assert not app._relay_received(Relayed("peer", "peer", "raw", direct=True)).accepted
        delivery = await other.send(bound.id, "queued text", hops=3, mode="steer")
        assert delivery.disposition == "queued" and len(prompts) == 1
        await group_peer.start()
        assert await group_peer.wait_connected(2) and await group_peer.wait_registered(2)
        await eventually(lambda: any(peer.session_id == bound.id for peer in group_peer.roster))
        await group_peer.manage_group("create", "review", [bound.id])
        group_delivery = await group_peer.send_group("review", "queued group text", hops=1)
        assert [(peer.session_id, result) for peer, result in group_delivery.delivered] == [(bound.id, "queued")]
        await group_peer.close()
        await lookalike.start()
        await eventually(lambda: {"peer", "replacement"} <= {peer.session_id for peer in client.roster})
        assert not any(peer.session_id == "group-peer" for peer in client.roster)
        finish.set()
        await asyncio.wait_for(first, 2)
        await asyncio.wait_for(app.task, 2)
        await asyncio.wait_for(app.task, 2)
        local, reply, alias = inbox.messages
        assert (local.sender.session_id, local.text, local.hops) == (bound.id, "local send", 1)
        assert (reply.sender.session_id, reply.text, reply.hops) == (bound.id, "scoped reply", 5)
        assert (alias.sender.session_id, alias.text, alias.hops) == (bound.id, "ordinary alias send", 3)
        assert not lookalike_inbox.messages
        assert calls[1].resume_handle == "private-vendor-session"
        first_record, relay_record, group_record = [
            event.payload for event in bound.history().events if event.kind == "user"
        ]
        assert first_record["text"] == "first"
        assert (group_record["sender_id"], group_record["group"], group_record["via"]) == (
            "group-peer",
            "review",
            "agent",
        )
        assert (relay_record["text"], relay_record["sender_id"], relay_record["via"]) == (
            "queued text",
            "peer",
            "agent",
        )
        assert not app.agent.runtime.client.messages
        app.restore_foreground(ForegroundSession.read(app.client.workspace, bound.id))
        replayed = [row for row in app.transcript.entries if isinstance(row, RelayEntry)]
        assert [(row.peer, row.text, row.group, row.by_agent) for row in replayed] == [
            (relay_record["sender"], "queued text", "", True),
            (group_record["sender"], "queued group text", "review", True),
        ]
        # Deliver while a switching operation owns the shell. The accepted old queue must not drain into native.
        switching, switch = asyncio.Event(), asyncio.Event()

        async def switch_session():
            switching.set()
            await switch.wait()
            app._leave_foreground()
            app._sync_messaging()

        app.run_operation("switch", switch_session)
        await asyncio.wait_for(switching.wait(), 2)
        pending = await other.send(bound.id, "discard on switch")
        assert pending.disposition == "queued"
        switch.set()
        await asyncio.wait_for(app.task, 2)
        assert app._foreground_relay is None and len(prompts) == 3
        assert not app.agent.runtime.client.messages
        assert app.submit("/new")
        await asyncio.wait_for(app.task, 2)
        await eventually(lambda: not any(peer.session_id == bound.id for peer in other.roster))
        assert client.session.session_id == app.client.session.id
        for opening in calls:
            for tool in opening.tools:
                assert (await tool.call({})).error  # stale tools cannot read or send as the new session
        assert (await calls[1].tools[2].call({"to": "peer", "message": "late send"})).error
        assert inbox.messages == [local, reply, alias]
    finally:
        await other.close()
        await app.stop_background()
        await broker.close()


async def test_secondary_header_codex_and_multimodal_foreground_images(tmp_path, monkeypatch):
    from zettcode.app.agent.workbench import TuiSessionState
    from zettcode.app.ui.foreground import ForegroundChoice
    from zettcode.harness import Prompt

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(140, 30)

    received: list[Prompt] = []

    async def script(_options, prompt):
        received.append(prompt)
        return TurnTelemetry(model="vendor-model")

    _vendor(tmp_path, monkeypatch, app, script, harness="agy")
    try:
        # Multimodal image forwarding works on non-text-only external foreground harnesses (e.g. AGY / Claude Code).
        app.composer.attach_image(b"\x89PNG\r\n\x1a\nfake", "image/png")
        assert app.submit("describe this")
        await eventually(lambda: len(received) == 1)
        assert len(received[0].images) == 1
        assert received[0].images[0].media_type == "image/png"

        # Switching to a secondary Codex draft shows secondary header (NOT primary AGY) and /codex edits secondary only.
        wb = app._ensure_workbench()
        secondary = TuiSessionState(
            key="draft:sec-codex",
            session_id=None,
            workspace=app.client.workspace,
            runtime_kind="external",
            title="New session",
            harness_id="codex",
            model="gpt-5-codex",
            workspace_write=False,
            collaboration_mode="default",
            is_primary_local=False,
        )
        wb.add_session(secondary)
        wb.active_session_key = secondary.key

        header_text = app._model_header_right().text
        assert "gpt-5-codex" in header_text
        assert "(draft)" in header_text
        assert "vendor-model" not in header_text

        ctx = app._build_shell_context()
        assert ctx.activity.permission == ""
        assert ctx.activity.auto_shell is False
        assert ctx.model.effort == ""

        # /codex plan updates the secondary draft without mutating primary _foreground_collaboration.
        from zettcode.app.ui.commands import ShellCommands

        shell_cmds = ShellCommands(app)
        primary_collab_before = app._foreground_collaboration
        res = await shell_cmds.codex(
            type("Ctx", (), {"argument": "plan"})()  # type: ignore[arg-type]
        )
        assert "Plan" in (res.message or "")
        assert secondary.collaboration_mode == "plan"
        assert app._foreground_collaboration == primary_collab_before

        # Keep primary untouched if primary choice is Codex too.
        app._foreground_choice = ForegroundChoice("codex", "Codex", "primary-codex", "primary-codex")
        res2 = await shell_cmds.codex(
            type("Ctx", (), {"argument": "default"})()  # type: ignore[arg-type]
        )
        assert "Default" in (res2.message or "")
        assert secondary.collaboration_mode == "default"

        # Text-only Codex rejects images in secondary prompt submission, while AGY allows multimodal secondary follow-up.
        assert (
            app._workbench_submit_secondary_prompt(secondary, "look", parts=(("look"), (b"\x89PNG", "image/png")))
            is False
        )
        agy_sec = TuiSessionState(
            key="draft:sec-agy",
            session_id=None,
            workspace=app.client.workspace,
            runtime_kind="external",
            title="New session",
            harness_id="agy",
            model="vendor-model",
            is_primary_local=False,
        )
        wb.add_session(agy_sec)
        wb.active_session_key = agy_sec.key
        assert (
            app._workbench_submit_secondary_prompt(agy_sec, "look", parts=("look", (b"\x89PNG", "image/png"))) is True
        )
        await eventually(lambda: len(received) == 2)
        assert len(received[1].images) == 1

        # /harness zettcode resets external fields on a draft cleanly.
        assert app._workbench_run_command(secondary, "/harness zettcode") is True
        assert secondary.runtime_kind == "native"
        assert secondary.harness_id is None
        assert secondary.workspace_write is False
        assert secondary.collaboration_mode == "default"
        assert secondary.effort is None
    finally:
        await app.stop_background()


async def test_external_draft_titles_active_rename_parked_cleanup_and_push_modal(tmp_path, monkeypatch):
    """Pin Round 2 fixes: atomic draft title persistence, locked rename safety, parked cleanup, question finish, push_modal."""
    from zettcode.app.agent.session_driver import PendingQuestion
    from zettcode.app.agent.workbench import TuiSessionState
    from zettcode.app.ui.secondary_host import SecondaryCommandHost
    from zettcode.app.ui.shell import PAGE_SCREEN
    from zettcode.sdk.external_session import list_foreground_sessions
    from zettcode.tui import Widget

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)

    async def script(_options, _prompt):
        return TurnTelemetry(model="vendor-model")

    _vendor(tmp_path, monkeypatch, app, script, harness="agy")
    try:
        wb = app._ensure_workbench()

        # 1. Primary external draft rename persists atomically when first prompt binds the ForegroundSession.
        app._sync_primary_workbench()
        assert app._primary_session_key is not None
        app._workbench_rename_session(app._primary_session_key, "Primary Draft Title")
        assert app._session_title == "Primary Draft Title"
        assert app.submit("hello primary") is True
        await eventually(lambda: app._foreground_session is not None and not app._busy)
        primary_sid = app._foreground_session.id
        listed = {item.id: item.title for item in list_foreground_sessions(app.client.workspace)}
        assert listed[primary_sid] == "Primary Draft Title"

        # 2. Secondary external draft rename persists atomically on bind.
        sec = TuiSessionState(
            key="draft:sec-title",
            session_id=None,
            workspace=app.client.workspace,
            runtime_kind="external",
            title="New session",
            harness_id="agy",
            model="vendor-model",
            is_primary_local=False,
        )
        wb.add_session(sec)
        wb.active_session_key = sec.key
        app._workbench_rename_session(sec.key, "Secondary Draft Title")
        assert sec.title == "Secondary Draft Title"
        assert app._workbench_submit_secondary_prompt(sec, "hello secondary") is True
        await eventually(lambda: sec.session_id is not None and not sec.is_working)
        listed = {item.id: item.title for item in list_foreground_sessions(app.client.workspace)}
        assert listed[sec.session_id] == "Secondary Draft Title"

        # 3. Active/locked external rename fails cleanly WITHOUT mutating UI title; idle rename updates both.
        with monkeypatch.context() as locked:
            locked.setattr(
                "zettcode.sdk.external_session.rename_foreground_session",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("already has a writer")),
            )
            app._workbench_rename_session(sec.key, "Should Not Stick")
            await eventually(lambda: sec.title_task is not None and sec.title_task.done())
            assert sec.title == "Secondary Draft Title"

        # Idle bound rename via SecondaryCommandHost.rename_session awaits persistence and returns the stored title.
        host_for_rename = SecondaryCommandHost(app, sec)
        renamed = await host_for_rename.rename_session("Bound Host Title")
        assert renamed == "Bound Host Title"
        assert sec.title == "Bound Host Title"
        listed = {item.id: item.title for item in list_foreground_sessions(app.client.workspace)}
        assert listed[sec.session_id] == "Bound Host Title"

        # Idle bound rename via _workbench_rename_session updates both UI and disk once title_task finishes.
        app._workbench_rename_session(sec.key, "Bound Sidebar Title")
        await eventually(lambda: sec.title_task is not None and sec.title_task.done())
        assert sec.title == "Bound Sidebar Title"
        listed = {item.id: item.title for item in list_foreground_sessions(app.client.workspace)}
        assert listed[sec.session_id] == "Bound Sidebar Title"

        # 4. Parked primary external approval & question cleanup clears BOTH captured and replaced state objects.
        old_primary = wb.sessions[app._primary_session_key]
        req = ApprovalRequest(primary_sid, "req-1", "bash", "ls", str(app.client.workspace))
        task_a = asyncio.create_task(
            app._park_primary_external_approval("agy", req, ApprovalCapability.ONCE, is_current=lambda: True)
        )
        await eventually(lambda: old_primary.pending_approval is not None)
        pending_a = old_primary.pending_approval
        replacement = TuiSessionState(
            key=app._primary_session_key,
            session_id=primary_sid,
            workspace=app.client.workspace,
            runtime_kind="external",
            title="Primary Draft Title",
            harness_id="agy",
            model="vendor-model",
            is_primary_local=True,
        )
        replacement.pending_approval = pending_a
        wb.sessions[app._primary_session_key] = replacement
        pending_a.external_future.set_result(ApprovalDecision.ALLOW_ONCE)
        assert await task_a is ApprovalDecision.ALLOW_ONCE
        assert old_primary.pending_approval is None
        assert replacement.pending_approval is None

        qreq = QuestionRequest(
            primary_sid,
            "q-1",
            (UserQuestion("Pick", "Which?", (QuestionOption("A"),)),),
        )
        task_q = asyncio.create_task(app._park_primary_external_question("agy", qreq, is_current=lambda: True))
        await eventually(lambda: replacement.pending_question is not None)
        pending_q = replacement.pending_question
        old_primary.pending_question = pending_q
        wb.sessions[app._primary_session_key] = old_primary
        pending_q.external_future.set_result(((0,),))
        assert await task_q == ((0,),)
        assert replacement.pending_question is None
        assert old_primary.pending_question is None

        # 5. _present_external_question_batch early returns resolve external_future cleanly via finish(None).
        fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        empty_pending = PendingQuestion(
            session_key=sec.key,
            call_id="q-empty",
            question="",
            options=(),
            kind="external",
            harness_id="agy",
            external_request=None,
            external_future=fut,
        )
        await app._present_external_question_batch(sec, empty_pending)
        assert fut.done() and fut.result() is None

        fut2: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        stale_pending = PendingQuestion(
            session_key=sec.key,
            call_id="q-stale",
            question="Pick",
            options=("A",),
            kind="external",
            harness_id="agy",
            external_request=qreq,
            external_future=fut2,
        )
        await app._present_external_question_batch(sec, stale_pending)
        assert fut2.done() and fut2.result() is None

        # 6. SettingsMixin.push_modal and SecondaryCommandHost.push_modal open PAGE_SCREEN modals cleanly.
        app.push_modal(Widget())
        assert app.app.screens.top.name == PAGE_SCREEN
        app.close_page()
        host = SecondaryCommandHost(app, sec)
        host.push_modal(Widget())
        assert app.app.screens.top.name == PAGE_SCREEN
        host.close_page()
    finally:
        await app.stop_background()


async def test_fresh_codex_write_retry_preserves_primary_draft_title(tmp_path, monkeypatch):
    """If a fresh Codex workspace-write preflight fails before on_ready, the draft title is restored for retry."""
    from zettcode.harness import HarnessModel
    from zettcode.harness_codex.catalog import CODEX

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)

    class _FailingCodex(Harness):
        id = "codex"
        title = "Codex"
        capabilities = CODEX.capabilities

        @asynccontextmanager
        async def open(self, options):
            del options
            raise RuntimeError("codex workspace-write preflight refused")
            yield  # pragma: no cover

    model = HarnessModel("gpt-5-codex", "GPT-5 Codex")
    backend = ExternalBackend(
        HarnessDescriptor("codex", "Codex", CODEX.capabilities, (model,)),
        _FailingCodex,
    )
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: {"codex": backend})
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: {"codex": backend})
    monkeypatch.setattr("zettcode.app.ui.app.external_backends", lambda: {"codex": backend})
    try:
        app._ensure_workbench()
        choice = ForegroundChoice("codex", "Codex", model.id, model.label)
        app._foreground_catalog = (choice,)
        app._use_foreground(choice)
        app._foreground_workspace_write = True
        app._sync_primary_workbench()
        assert app._primary_session_key is not None
        app._workbench_rename_session(app._primary_session_key, "Codex Retry Title")
        assert app._foreground_draft_title == "Codex Retry Title"
        assert app.submit("try write") is True
        await eventually(lambda: not app._busy)
        assert app._foreground_session is None
        assert app._foreground_retry_text == "try write"
        assert app._foreground_draft_title == "Codex Retry Title"
    finally:
        await app.stop_background()


async def test_primary_external_followup_queue_and_local_title_bash_usage_commands(tmp_path, monkeypatch):
    """Primary external foreground supports follow-up queueing while busy and unblocks /title, /bash, /usage."""
    from zettcode.sdk.external_session import list_foreground_sessions

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)

    release_first = asyncio.Event()
    prompts: list[str] = []

    async def script(_options, prompt):
        prompts.append(prompt.text)
        if len(prompts) == 1:
            await release_first.wait()
        return TurnTelemetry(model="vendor-model")

    _vendor(tmp_path, monkeypatch, app, script, harness="agy")
    try:
        surface = app._input_surface()
        assert isinstance(surface.route_submit("/title My External Chat"), app_module.HostCommandRoute)
        assert isinstance(surface.route_submit("/bash"), app_module.HostCommandRoute)
        assert isinstance(surface.route_submit("/usage"), app_module.HostCommandRoute)

        # /title works on a draft external session and persists on first prompt bind.
        assert app.submit("/title External Draft") is True
        assert app.task is not None
        await asyncio.wait_for(app.task, 2)
        assert app._session_title == "External Draft"

        # Submit first prompt, queue a follow-up while busy, release first, and verify follow-up runs automatically.
        assert app.submit("first turn") is True
        await eventually(lambda: len(prompts) == 1)
        assert app.submit("queued followup") is True
        assert len(app._follow_ups) == 1
        release_first.set()
        await eventually(lambda: len(prompts) == 2 and not app._busy)
        assert prompts == ["first turn", "queued followup"]

        sid = app._foreground_session.id
        listed = {item.id: item.title for item in list_foreground_sessions(app.client.workspace)}
        assert listed[sid] == "External Draft"

        # /title on a bound external session updates both disk and UI cleanly.
        assert app.submit("/title External Bound") is True
        assert app.task is not None
        await asyncio.wait_for(app.task, 2)
        assert app._session_title == "External Bound"
        assert app.session_title == "External Bound"
        listed = {item.id: item.title for item in list_foreground_sessions(app.client.workspace)}
        assert listed[sid] == "External Bound"

        # Bare /title reports the foreground external title (not the native placeholder).
        assert app.submit("/title") is True
        assert app.task is not None
        await asyncio.wait_for(app.task, 2)
        assert any("External Bound" in getattr(entry, "text", "") for entry in app._primary_transcript.entries)

        # Saved title survives reload via ForegroundSession.saved_title() / _install_foreground.
        assert app._foreground_session.saved_title() == "External Bound"

        # /usage session uses CommandHost.session_usage_snapshot() and works even when requests is None (Codex-style).
        from zettcode.commands.usage_page import UsagePage
        from zettcode.daemon.external_usage import ExternalUsage
        from zettcode.tui import walk

        app._foreground_usage = ExternalUsage(complete=True).observe(
            TurnTelemetry(model="vendor-model", input_tokens=500, output_tokens=120, cached_input_tokens=100)
        )
        assert app._foreground_usage.requests is None
        assert app.submit("/usage session") is True
        await eventually(lambda: any(isinstance(w, UsagePage) for w in walk(app.app.screens.top.widget)))
        usage_page = next(w for w in walk(app.app.screens.top.widget) if isinstance(w, UsagePage))
        assert usage_page.session_ledger is not None
        assert usage_page.session_ledger.total.input_tokens == 500
        assert usage_page.session_ledger.total.output_tokens == 120
        assert usage_page.session_label == "External Bound"
        app.close_page()

        # Primary external steering is explicitly blocked with the external message.
        assert app._steer_blocked() == "external sessions cannot be steered"

        # Editing slot restores follow-up in place, and hidden-primary failure holds primary without touching secondary.
        from zettcode.app.agent.workbench import TuiSessionState
        from zettcode.app.ui.followups import FollowUp

        release_fail = asyncio.Event()

        async def failing_script(_options, prompt):
            prompts.append(prompt.text)
            await release_fail.wait()
            raise RuntimeError("boom")

        _vendor(tmp_path, monkeypatch, app, failing_script, harness="agy")
        app._foreground_session = ForegroundSession.read(app.client.workspace, sid)
        app._harness_draft = False

        assert app.submit("will fail") is True
        await eventually(lambda: len(prompts) == 3)
        # /title while busy stages the rename cleanly without colliding with the journal writer lock.
        assert app.submit("/title During Turn") is True
        await eventually(lambda: app._session_title == "During Turn" and not app._now_tasks)
        assert app.submit("fu-1") is True
        assert app.submit("fu-2") is True
        app._editing_slot = 0
        assert app.submit("fu-0") is True
        assert [item.text for item in app._follow_ups] == ["fu-0", "fu-1", "fu-2"]

        # Switch to a visible secondary session before the primary external turn fails.
        wb = app._ensure_workbench()
        sec = TuiSessionState(
            key="draft:sec-other",
            session_id=None,
            workspace=app.client.workspace,
            runtime_kind="native",
            title="Other",
            is_primary_local=False,
        )
        sec.follow_ups.append(FollowUp("sec-fu", ("sec-fu",)))
        sec.follow_ups_held = False
        wb.add_session(sec)
        app._switch_active_view(sec)

        release_fail.set()
        await eventually(lambda: not app._primary_running)
        assert ForegroundSession.read(app.client.workspace, sid).saved_title() == "During Turn"
        # Secondary's held flag was NOT corrupted; primary's saved held flag WAS set to True.
        assert app._follow_ups_held is False
        assert sec.follow_ups_held is False
        primary_state = app._primary_session_state()
        assert primary_state is not None and primary_state.follow_ups_held is True
    finally:
        await app.stop_background()


async def test_foreground_renders_and_replays_contract_v2_events(tmp_path, monkeypatch):
    """Contract v2 live ephemeral/visible events render in TUI and replay cleanly from ExternalHistory."""
    from zettcode.app.agent.conversation.external_replay import replay_external
    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.harness import (
        Compaction,
        HarnessModel,
        ReasoningPreview,
        SubagentActivity,
        ToolCall,
        ToolOutcome,
        ToolProgress,
        ToolUpdate,
        UsageUpdated,
    )
    from zettcode.plugin_api.entries import EntryStatus, ShellEntry, TaskEntry, ThinkingEntry

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app.adopt(TerminalApp(app.root))
    app.app.resize(120, 30)

    mid_turn_context: list[tuple[int | None, int | None]] = []
    mid_turn_live_output: list[str] = []
    mid_turn_thinking_preview: list[str] = []
    mid_turn_task_activity: list[str] = []

    class _V2Conversation(Conversation):
        resume_handle = "vendor-v2"

        async def turn(self, _prompt):
            yield ReasoningPreview("pondering...")
            mid_turn_thinking_preview.extend(
                e.text for e in app._primary_transcript.entries if isinstance(e, ThinkingEntry)
            )
            yield UsageUpdated(context_tokens=4_500, context_window=200_000)
            mid_turn_context.append((app._foreground_usage.context, app._foreground_usage.window))
            yield ToolCall("sh-1", "Bash", {"command": "echo hi"})
            yield ToolProgress("sh-1", "hi\n")
            mid_turn_live_output.extend(
                e.live_output for e in app._primary_transcript.entries if isinstance(e, ShellEntry)
            )
            yield ToolUpdate("sh-1", title="Run echo", arguments={"command": "echo hi!"})
            yield ToolOutcome("sh-1", "hi\n")
            yield ToolCall("task-1", "Task", {"subagent_type": "Explore", "description": "Inspect"})
            yield SubagentActivity("a1", "Explore", "progress", "Reading app.py", "task-1")
            mid_turn_task_activity.extend(
                e.activity for e in app._primary_transcript.entries if isinstance(e, TaskEntry)
            )
            yield ToolOutcome("task-1", "Done")
            yield Compaction("Context compacted", tokens_before=60_000, tokens_after=10_000)
            yield TurnEnd(
                "All set.",
                stop_reason="end_turn",
                telemetry=TurnTelemetry(model="claude-v2", context_tokens=10_000, context_window=200_000),
            )

        async def interrupt(self):
            return None

    class _V2Harness(Harness):
        id = "claude-code"
        title = "Claude Code"
        capabilities = Capabilities(resume=True, select_model=True, foreground_preview=True)

        @asynccontextmanager
        async def open(self, options):
            del options
            yield _V2Conversation()

    model = HarnessModel("claude-v2", "Claude V2")
    backend = ExternalBackend(
        HarnessDescriptor("claude-code", "Claude Code", _V2Harness.capabilities, (model,)),
        _V2Harness,
    )
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: {"claude-code": backend})
    monkeypatch.setattr("zettcode.sdk.external_session.external_backends", lambda: {"claude-code": backend})
    monkeypatch.setattr("zettcode.app.ui.app.external_backends", lambda: {"claude-code": backend})
    try:
        choice = ForegroundChoice("claude-code", "Claude Code", model.id, model.label)
        app._foreground_catalog = (choice,)
        app._use_foreground(choice)
        assert app.submit("run v2") is True
        await eventually(lambda: not app._busy)

        assert mid_turn_thinking_preview == ["pondering..."]
        assert mid_turn_context == [(4_500, 200_000)]
        assert mid_turn_live_output == ["hi\n"]
        assert mid_turn_task_activity == ["Reading app.py"]
        assert (app._foreground_usage.context, app._foreground_usage.window) == (10_000, 200_000)

        shell_entries = [e for e in app._primary_transcript.entries if isinstance(e, ShellEntry)]
        assert shell_entries and shell_entries[0].title == "Run echo" and shell_entries[0].command == "echo hi!"
        task_entries = [e for e in app._primary_transcript.entries if isinstance(e, TaskEntry)]
        assert task_entries and task_entries[0].status == EntryStatus.COMPLETED
        assert any(
            isinstance(e, ThinkingEntry) and "60,000 → 10,000 tokens" in e.text for e in app._primary_transcript.entries
        )

        # Replay from persisted ExternalHistory preserves ToolUpdate, SubagentActivity, and Compaction.
        assert app._foreground_session is not None
        page = app._foreground_session.history(limit=50)
        replayed = Transcript()
        replay_external(replayed, page.events, harness="claude-code", has_older=False)
        replayed_shells = [e for e in replayed.entries if isinstance(e, ShellEntry)]
        assert replayed_shells and replayed_shells[0].title == "Run echo"
        assert any(isinstance(e, ThinkingEntry) and "60,000 → 10,000 tokens" in e.text for e in replayed.entries)
    finally:
        await app.stop_background()


def test_contract_v2_edge_cases_preview_thinking_agy_reclassify_codex_subagent_and_compact():
    """Verify P1/P2 TUI fixes: preview_thinking interleaving, AGY ToolUpdate reclassification,
    Codex standalone SubagentActivity(call_id=None) + rendered rows, and Codex /compact without duplicate answer."""
    from zettcode.app.agent.conversation.external_replay import replay_external
    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.app.agent.session_driver import draw_external_event
    from zettcode.app.ui.widgets.transcript import TranscriptSource
    from zettcode.harness import ReasoningText, SubagentActivity, ToolCall, ToolUpdate
    from zettcode.plugin_api.entries import EntryKind, EntryStatus, ShellEntry, TaskEntry, ThinkingEntry
    from zettcode.sdk.external_history import HistoryEvent
    from zettcode.tui import DARK

    # 1. preview_thinking interleaving with committed ReasoningText must not leave committed row running/skipped.
    t = Transcript()
    draw_external_event(t, ReasoningText("committed thought"), harness="codex")
    committed = [e for e in t.entries if isinstance(e, ThinkingEntry)][0]
    assert committed.running
    preview_row = t.preview_thinking(None, "provisional thought")
    assert not committed.running and committed.status is EntryStatus.COMPLETED
    preview_row = t.preview_thinking(preview_row, None)
    assert preview_row is None
    t.finish_running_rows("Ended")
    assert committed.status is EntryStatus.COMPLETED

    # 2. AGY ToolCall with empty rawInput reclassifies from generic ToolEntry -> ShellEntry on ToolUpdate,
    #    preserving explicit prior custom title and merging even when initial arguments exceed display limit.
    t_agy = Transcript()
    draw_external_event(t_agy, ToolCall("agy-1", "run_command", {"BigPayload": "x" * 20_000}), harness="agy")
    assert not isinstance(t_agy.entries[-1], ShellEntry)
    draw_external_event(t_agy, ToolUpdate("agy-1", title="Run tests"), harness="agy")
    draw_external_event(t_agy, ToolUpdate("agy-1", arguments={"CommandLine": "pytest -q"}), harness="agy")
    upgraded = t_agy.entries[-1]
    assert isinstance(upgraded, ShellEntry)
    assert upgraded.command == "pytest -q"
    assert upgraded.title == "Run tests"
    assert "BigPayload" in (upgraded.external_arguments or "")

    # 2b. Interrupted external tool calls prune raw-arg/custom-title caches on turn close, clear, and replace.
    assert "agy-1" in t_agy._external_tool_raw_args
    assert "agy-1" in t_agy._external_tool_custom_titles
    t_agy.finish_running_rows("Interrupted")
    assert t_agy._external_tool_raw_args == {}
    assert t_agy._external_tool_custom_titles == set()
    draw_external_event(t_agy, ToolCall("agy-2", "run_command", {"BigPayload": "y" * 1000}), harness="agy")
    draw_external_event(t_agy, ToolUpdate("agy-2", title="Second run"), harness="agy")
    assert "agy-2" in t_agy._external_tool_raw_args and "agy-2" in t_agy._external_tool_custom_titles
    t_agy.clear()
    assert t_agy._external_tool_raw_args == {}
    assert t_agy._external_tool_custom_titles == set()
    draw_external_event(t_agy, ToolCall("agy-3", "run_command", {"CommandLine": "echo hi"}), harness="agy")
    draw_external_event(t_agy, ToolUpdate("agy-3", title="Third run"), harness="agy")
    t_agy.replace([])
    assert t_agy._external_tool_raw_args == {}
    assert t_agy._external_tool_custom_titles == set()

    # 3. Standalone SubagentActivity(call_id=None) works for any harness, is scoped to the active turn
    #    (never mutating an earlier turn's settled row), and renders live activity via TranscriptSource.
    t_codex = Transcript()
    t_codex.user_message("turn 1")
    t_codex.wait_for_model()
    draw_external_event(t_codex, SubagentActivity("sub-1", "explorer", "started", "started"), harness="codex")
    t_codex.finish_running_rows("Turn 1 ended")
    t_codex.settle_wait("done", ())
    first_task = [e for e in t_codex.entries if isinstance(e, TaskEntry)][0]
    assert first_task.status is EntryStatus.SKIPPED

    t_codex.user_message("turn 2")
    t_codex.wait_for_model()
    draw_external_event(t_codex, SubagentActivity("sub-1", "explorer", "progress", "interacted"), harness="agy")
    source = TranscriptSource(t_codex, theme=DARK)
    rendered = [source.line(i, 80).text for i in range(source.count(80))]
    assert any("interacted" in line for line in rendered)
    draw_external_event(t_codex, SubagentActivity("sub-1", "explorer", "completed", "completed"), harness="agy")
    tasks = [e for e in t_codex.entries if isinstance(e, TaskEntry)]
    assert len(tasks) == 2
    assert tasks[0].status is EntryStatus.SKIPPED
    assert tasks[1].status is EntryStatus.COMPLETED

    # Replay Codex standalone SubagentActivity and /compact (TurnEnd text=None -> no duplicate answer row).
    replayed = Transcript()
    replay_external(
        replayed,
        [
            HistoryEvent(
                1,
                "subagent_activity",
                {"agent_id": "sub-1", "name": "explorer", "status": "started", "detail": "started"},
            ),
            HistoryEvent(
                1,
                "subagent_activity",
                {"agent_id": "sub-1", "name": "explorer", "status": "completed", "detail": "completed"},
            ),
            HistoryEvent(2, "compaction", {"text": "Compacted Codex thread context."}),
            HistoryEvent(2, "end", {"text": None, "error": None, "interrupted": False}),
        ],
        harness="codex",
        has_older=False,
    )
    assert len([e for e in replayed.entries if isinstance(e, TaskEntry)]) == 1
    assert [e for e in replayed.entries if e.kind is EntryKind.ANSWER] == []
    assert any(isinstance(e, ThinkingEntry) and "Compacted Codex thread context." in e.text for e in replayed.entries)
