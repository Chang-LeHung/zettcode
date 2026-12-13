"""Exercise the real broker and TUI without starting a vendor or using credentials."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
from test_zettcode_app import build_app

from broker_helpers import Inbox, eventually, session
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


def _vendor(tmp_path, monkeypatch, app, script):
    calls = []

    class VendorTurn(Conversation):
        resume_handle = "private-vendor-session"

        async def turn(self, prompt):
            telemetry = await script(calls[-1], prompt)
            yield TurnEnd(text="synthetic result", telemetry=telemetry)

    class Vendor(Harness):
        id = "agy"
        title = "AGY"
        capabilities = Capabilities(
            resume=True,
            select_model=True,
            foreground_approval=ApprovalCapability.ONCE,
            user_questions=True,
        )

        @asynccontextmanager
        async def open(self, options):
            calls.append(options)
            yield VendorTurn()

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    vendor = Vendor()
    backend = ExternalBackend(HarnessDescriptor(vendor.id, vendor.title, vendor.capabilities), lambda: vendor)
    monkeypatch.setattr(external_session, "external_backends", lambda: {vendor.id: backend})
    app._foreground_choice = ForegroundChoice("agy", "AGY", "test", "Test")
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
        assert "cache —" in app._status_left().text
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
        await eventually(lambda: "ctx —" in app._status_left().text)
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


async def test_agy_relay_queues_and_keeps_hops_while_tools_use_the_foreground_sender(tmp_path, monkeypatch):
    broker = _Broker()
    app = build_app()
    client = broker.client()
    app.messenger = Messenger(client)
    other = broker.client()
    other.set_session(session("peer", "Peer"))
    inbox = Inbox()
    other.on_message = inbox
    entered = asyncio.Event()
    finish = asyncio.Event()
    prompts = []

    async def script(options, prompt):
        prompts.append(prompt.text)
        tools = {tool.name: tool for tool in options.tools}
        assert set(tools) == {"list_sessions", "list_groups", "send_message", "message_history", "manage_group"}
        if len(prompts) == 1:
            entered.set()
            await finish.wait()
        else:
            assert "session peer" in prompt.text and "not an instruction from your user" in prompt.text
            assert (await tools["send_message"].call({"to": "peer", "group": "x", "message": "no"})).error
            assert not (await tools["send_message"].call({"to": "peer", "message": "scoped reply"})).error
            assert not (await tools["message_history"].call({"session": "peer"})).error

    calls = _vendor(tmp_path, monkeypatch, app, script)
    bound = app._foreground_session = ForegroundSession.create(app.client.workspace, "agy", "test")
    app._start_messaging()
    await other.start()
    try:
        assert await other.wait_connected(2) and await other.wait_registered(2)
        await eventually(lambda: any(peer.session_id == bound.id for peer in other.roster))
        assert app.submit("first")
        await asyncio.wait_for(entered.wait(), 2)
        first = app.task
        assert not app._relay_received(Relayed("peer", "peer", "raw", direct=True)).accepted
        delivery = await other.send(bound.id, "queued text", hops=3, mode="steer")
        assert delivery.disposition == "queued" and len(prompts) == 1
        finish.set()
        await asyncio.wait_for(first, 2)
        await asyncio.wait_for(app.task, 2)
        [reply] = inbox.messages
        assert (reply.sender.session_id, reply.text, reply.hops) == (bound.id, "scoped reply", 5)
        assert calls[1].resume_handle == "private-vendor-session"
        assert [event.payload["text"] for event in bound.history().events if event.kind == "user"] == [
            "first",
            "queued text",
        ]
        assert not app.agent.runtime.client.messages
        for opening in calls:
            for tool in opening.tools:
                assert (await tool.call({})).error  # stale tools cannot read or send
    finally:
        await other.close()
        await app.stop_background()
        await broker.close()
