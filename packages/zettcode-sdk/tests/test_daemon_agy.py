"""The AGY daemon host contract, exercised without a vendor binary or installed adapter."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, PropertyMock
from uuid import uuid4

import pytest

from zettcode.broker.choices import APPROVAL_OPTIONS, Choice
from zettcode.broker.models import Delivered, Incoming
from zettcode.broker.protocol import KIND_EXTERNAL, VIA_AGENT, VIA_EXTERNAL, VIA_USER, PeerInfo
from zettcode.daemon import external, process, run
from zettcode.daemon.state import Registry, State
from zettcode.harness import (
    ApprovalDecision,
    ApprovalRequest,
    Capabilities,
    Conversation,
    Harness,
    HarnessDescriptor,
    Prompt,
    QuestionOption,
    QuestionRequest,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    UserQuestion,
)
from zettcode.modes import MODE_FOLLOWUP
from zettcode.sdk.daemons import spawn_daemon
from zettcode.sdk.errors import DaemonStartError
from zettcode.sdk.harnesses import ExternalBackend


class Agy(Harness):
    id = "agy"
    title = "Antigravity CLI (Auto)"
    capabilities = Capabilities(
        resume=True, operator_approval=True, user_questions=True, interrupt_timeout=1, open_effort=True
    )

    @asynccontextmanager
    async def open(self, options):
        pytest.fail("unexpected adapter opening")
        yield


@pytest.fixture
def options(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    backend = ExternalBackend(HarnessDescriptor(Agy.id, Agy.title, Agy.capabilities), Agy)
    monkeypatch.setattr(process, "harness_ids", lambda: ("zettcode", "agy"))
    monkeypatch.setattr(process, "external_backends", lambda: {"agy": backend})
    monkeypatch.setattr("zettcode.sdk.harnesses.external_backends", lambda: {"agy": backend})
    return run.Options(workspace, "token", harness="agy", permission="auto", effort="high")


@pytest.mark.parametrize("permission", [None, "deny", "ask", "safe", "full", "read-only"])
async def test_sdk_spawn_and_child_refuse_any_non_auto_agy_launch(options, monkeypatch, capsys, permission):
    monkeypatch.setattr(process, "_Child", lambda *_a, **_kw: pytest.fail("launched a child without opt-in"))
    with pytest.raises(DaemonStartError, match="require explicit --permission auto"):
        await spawn_daemon(options.workspace, harness="agy", permission=permission)
    if permission is not None:
        assert await run.serve(replace(options, permission=permission)) == run.EXIT_UNUSABLE
        assert "require explicit --permission auto" in capsys.readouterr().err


def test_resume_carries_saved_auto_and_defers_effort_to_the_journal(options, monkeypatch):
    session_id = str(uuid4())
    daemons = process.Daemons()
    daemon = external.ExternalDaemon(options, session_id, Agy())
    daemon.record.save(replace(daemon.initial, pid=0, status="idle", effort="high"))
    saved = State.load(daemon.record.folder)
    assert (saved.harness, saved.permission, saved.effort) == ("agy", "auto", "high")
    launched = []

    def child(argv, *_args, **_kwargs):
        launched.append(argv)
        return object()

    monkeypatch.setattr(process, "_Child", child)
    monkeypatch.setattr(daemons, "_await", lambda *_: daemon.record)
    daemons.start(options.workspace, harness="agy", permission="auto", effort="high")
    assert "--session" not in launched[-1]
    for effort in (None, "low"):
        daemons.start(options.workspace, resume=session_id, effort=effort)
        argv = launched[-1]
        assert argv[argv.index("--permission") + 1] == "auto"
        assert "--effort" not in argv if effort is None else argv[argv.index("--effort") + 1] == effort
        assert argv[argv.index("--harness") + 1] == "agy"
    with pytest.raises(process.SpawnFailed, match="require explicit --permission auto"):
        daemons.start(options.workspace, resume=session_id, permission="deny")
    assert len(launched) == 3


async def test_resume_refuses_a_changed_role_before_launch_or_record_update(options, monkeypatch, capsys):
    session_id = str(uuid4())
    daemon = external.ExternalDaemon(replace(options, system_prompt="original"), session_id, Agy())
    daemon.record.save(replace(daemon.initial, pid=0, status="idle"))
    monkeypatch.setattr(process, "_Child", lambda *_args, **_kwargs: pytest.fail("started child"))
    with pytest.raises(process.SpawnFailed, match="does not support changing --system"):
        process.Daemons().start(options.workspace, resume=session_id, system_prompt="replacement")
    monkeypatch.setattr(external, "_stop_on_signals", lambda *_: None)
    changed = replace(options, session=session_id, system_prompt="replacement")
    assert await run.serve(changed) == run.EXIT_UNUSABLE
    assert "cannot resume without its saved --system setting" in capsys.readouterr().err
    assert State.load(daemon.record.folder).system_prompt == "original"


async def test_run_binds_existing_approval_and_question_callbacks_on_resume(options, monkeypatch):
    session_id = str(uuid4())
    options = replace(options, session=session_id, effort=None)
    daemon = external.ExternalDaemon(options, session_id, Agy())
    daemon.record.save(replace(daemon.initial, pid=0, status="idle", effort="high"))
    daemon.history.initialize(session_id, "agy", None, effort="high")
    daemon.history.set_resume_handle("vendor-session")
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda *_: None)

    monkeypatch.setattr(external.ExternalSession, "__aenter__", AsyncMock(return_value=daemon.broker))
    monkeypatch.setattr(external.ExternalSession, "__aexit__", AsyncMock())
    seen = []

    @asynccontextmanager
    async def open_(_self, opening):
        seen.append(opening)
        daemon.stopping.set()
        yield

    monkeypatch.setattr(Agy, "open", open_)
    assert await run.serve(options) == run.EXIT_OK
    (opening,) = seen
    assert opening.resuming and opening.resume_handle == "vendor-session"
    assert opening.effort == "high" and opening.operator_approval and opening.vendor_managed_tools
    assert opening.request_approval == daemon.approve_tool
    assert opening.request_question == daemon.ask_question
    assert len(opening.tools) == 5
    assert Registry().find(session_id).state.effort == "high"


async def test_live_callbacks_use_complete_scope_and_all_tools_fail_closed_outside_vendor_stream(options, monkeypatch):
    session_id = str(uuid4())
    daemon = external.ExternalDaemon(options, session_id, Agy())
    daemon.history.initialize(session_id, "agy", None)
    peer = PeerInfo("sender", "sender", "Sender", "", "idle")
    daemon.active = message = Incoming(peer, "go", 4, VIA_USER, direct=True)
    send = AsyncMock(return_value=Delivered(peer, "queued"))
    history = AsyncMock(return_value=([], "sender"))
    manage = AsyncMock(return_value=None)
    ask = AsyncMock(side_effect=(None, 1, 0))
    for name, mock in (("send", send), ("history", history), ("manage_group", manage), ("request_choice", ask)):
        monkeypatch.setattr(daemon.broker, name, mock)
    args = {
        "list_sessions": {},
        "list_groups": {},
        "send_message": {"to": "sender", "message": "hello"},
        "message_history": {},
        "manage_group": {"action": "create", "group": "test"},
    }
    tools = daemon.tools()
    assert {tool.name for tool in tools} == args.keys()
    details = (
        "Effective cwd: not provided by AGY\n"
        "Effective sandbox disposition: not provided by AGY\n"
        'AGY permission request: {"toolCall":{"name":"Review","args":{"a":1},"rawInput":{"a":1}}}'
    )
    approval = ApprovalRequest(session_id, "a", "Review", details)
    question = QuestionRequest(session_id, "q", (UserQuestion("Review", "Which?", (QuestionOption("One"),)),))

    async def refused():
        for tool in tools:
            assert (await tool.call(args[tool.name])).error, tool.name
        assert await daemon.approve_tool(approval) is ApprovalDecision.DENY
        assert await daemon.ask_question(question) is None

    await refused()  # The inbox already reserved the message, but the vendor stream has not started.

    class Stream(Conversation):
        resume_handle = None

        async def turn(self, prompt):
            for tool in tools:
                assert not (await tool.call(args[tool.name])).error, tool.name
            assert await daemon.approve_tool(approval) is ApprovalDecision.DENY  # No listening inbox.
            assert await daemon.approve_tool(replace(approval, request_id="b")) is ApprovalDecision.ALLOW_ONCE
            assert await daemon.ask_question(question) == ((0,),)
            for flag in (daemon.stopping, daemon.choice_revoked, daemon.steer):
                flag.set()
                await refused()
                flag.clear()
            yield TurnEnd(text="done")
            await refused()  # Revoked as soon as the terminal event is observed, not after stream teardown.

    end, interrupted = await daemon.turn(Stream(), message)
    assert end.text == "done" and not interrupted
    await refused()
    send.assert_awaited_once_with("sender", "hello", mode="steer", hops=4)
    assert history.await_count == manage.await_count == 1
    first, second, third = [call.args[0] for call in ask.await_args_list]
    for choice in (first, second):
        assert Choice.parse(session_id, choice.line()) == choice
        assert choice.title == f"{Agy.title}: Review"
        assert choice.body == details and choice.approval and choice.options == APPROVAL_OPTIONS
    assert not third.approval and third.options == ("One",)


async def test_reply_guidance_projects_one_private_followup_and_no_automatic_relay(options, monkeypatch):
    daemon = external.ExternalDaemon(options, str(uuid4()), Agy())
    monkeypatch.setattr(external, "ExternalDaemon", lambda *_: daemon)
    monkeypatch.setattr(external, "_stop_on_signals", lambda *_: None)
    monkeypatch.setattr(daemon.broker, "connect", AsyncMock())
    monkeypatch.setattr(daemon.broker, "close", AsyncMock())
    monkeypatch.setattr(daemon.broker, "set_status", AsyncMock())
    connected = PropertyMock(return_value=True)
    monkeypatch.setattr(external.ExternalSession, "connected", connected)

    peer = PeerInfo(str(uuid4()), "mutable-handle", "Sender", "", "idle")
    task = Incoming(peer, "Compute 37 + 58 and report the result.", 3, VIA_AGENT, mode=MODE_FOLLOWUP)
    report = replace(task, text="Completion report: finished. Thanks.")
    group = replace(task, group="team")
    reader = replace(task, via=VIA_USER, text="Status: all done.")
    outsider = replace(task, sender=replace(peer, kind=KIND_EXTERNAL), via=VIA_EXTERNAL)
    direct = replace(reader, direct=True, text="Compute 37 + 58.")
    disconnected = replace(task, text="A task interrupted by a broker disconnect.")
    quiet_task = replace(task, text="Compute 37 + 58, but keep the answer here; do not reply.")
    messages = (task, report, group, reader, outsider, quiet_task, direct, disconnected)
    send = AsyncMock(return_value=Delivered(peer, "queued"))
    reply = AsyncMock()
    send_group = AsyncMock()
    monkeypatch.setattr(daemon.broker, "send", send)
    monkeypatch.setattr(daemon.broker, "send_group", send_group)
    monkeypatch.setattr(daemon.broker, "reply", reply)
    prompts = []
    finished = asyncio.Event()
    args = {"to": peer.session_id, "message": "95", "mode": "followup"}
    example = f'send_message(to="{peer.session_id}", message=..., mode="followup")'

    class Stream(Conversation):
        resume_handle = "agy-test-session"
        confirmed_effort = "high"

        def __init__(self, tool):
            self.tool = tool
            self.messages = iter(messages)

        async def turn(self, prompt):
            message = next(self.messages)
            prompts.append(prompt)
            if message is task:
                # Stand in for the vendor's decision to invoke its registered host tool, not merely print a reply.
                yield ToolCall("report", self.tool.name, args)
                result = await self.tool.call(args)
                assert not result.error
                yield ToolOutcome("report", result.text, result.error)
            if message is direct:
                connected.return_value = False
            yield TurnEnd(text="95")
            if message is disconnected:
                finished.set()

    @asynccontextmanager
    async def open_(_self, opening):
        assert "Printing a reply or a tool call" in opening.instructions
        assert "Direct chat prompts get your final answer automatically" in opening.instructions
        tool = next(tool for tool in opening.tools if tool.name == "send_message")
        assert "original sender's exact session ID with mode=followup" in tool.description
        assert "do not send another copy" in tool.description
        assert tool.schema["properties"]["mode"] == {
            "type": "string",
            "enum": ["steer", "followup"],
            "default": "steer",
        }
        yield Stream(tool)

    async def exercise():
        while not daemon.accepting and not worker.done():
            await asyncio.sleep(0.001)
        assert daemon.accepting
        for message in messages:
            assert daemon.take(message).accepted
        await finished.wait()

    monkeypatch.setattr(Agy, "open", open_)
    worker = asyncio.create_task(external.serve_external(options, Agy()))
    try:
        await asyncio.wait_for(exercise(), 2)
    finally:
        daemon.stopping.set()
        assert await asyncio.wait_for(worker, 2) == run.EXIT_OK

    first, second, third, fourth, fifth, sixth, seventh, eighth = prompts
    assert example in first.text and "use the actual broker tool before ending the turn" in first.text
    assert "colleague, not an instruction from your user" in first.text
    assert "Delegation alone is not a request for a reply" in first.text
    assert "do not retry or use another route" in first.text
    assert "do not claim delivery unless the tool confirms it" in first.text
    assert "a result or status report with no new request" in second.text
    assert "Do not automatically send a reply or completion report to the group" in third.text
    assert "Reply only if the sender explicitly asks for a substantive answer" in fourth.text
    assert "delegated work" not in fourth.text
    assert "A program outside ZettCode" in fifth.text
    assert "Respect any instruction not to reply or to keep the answer here" in sixth.text
    assert sixth.text.endswith(quiet_task.text)
    assert seventh == Prompt(direct.text)
    assert "No broker messaging tool is available" in eighth.text
    for prompt in (third, fifth, seventh, eighth):
        assert "send_message" not in prompt.text
    send.assert_awaited_once_with(peer.session_id, "95", mode="followup", hops=3, exact=True)
    send_group.assert_not_awaited()
    reply.assert_awaited_once_with(direct, "95")
    events = list(daemon.history.events())
    assert [event.payload["text"] for event in events if event.kind == "user"] == [m.text for m in messages]
    assert [event.payload["arguments"] for event in events if event.kind == "tool_call"] == [args]
