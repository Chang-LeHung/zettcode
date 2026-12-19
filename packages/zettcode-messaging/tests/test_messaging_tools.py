"""The messenger and the two tools the model reaches the other sessions with."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from zett_agent.agent import AgentRunConfig, AgentRunContext, AgentState
from zett_agent.messages import SystemMessage

from broker_helpers import Host, Inbox, client_for, eventually, session
from zettcode.broker.client import BrokerClient, Receipt, SendError
from zettcode.broker.protocol import MAX_HOPS, MAX_TEXT
from zettcode.config import ModelConfig, ZettCodeConfig, load_config
from zettcode.engine.dialogue.side import SideQuestions, question
from zettcode.messaging.extension import (
    LIST_SESSIONS_TOOL_NAME,
    MANAGE_GROUP_TOOL_NAME,
    MESSAGE_HISTORY_TOOL_NAME,
    SEND_MESSAGE_TOOL_NAME,
    SessionMessagingExtension,
)
from zettcode.messaging.messenger import SESSION_LINK, Messenger
from zettcode.messaging.relayed import Relayed
from zettcode.sdk.builtins import load_agent_plugins
from zettcode.wire import SessionCache

ME = "01a10b75-aaaa-7000-8000-000000000001"
BOB = "02b20c86-bbbb-7000-8000-000000000002"
CAL = "03c30d97-cccc-7000-8000-000000000003"


@pytest.fixture
async def host(tmp_path: Path):
    server = Host(tmp_path)
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
async def world(host: Host):
    """This session's messenger, and a way to bring other sessions up beside it."""
    closers: list[BrokerClient] = []
    me = Messenger(client_for(host.directory), workspace="/work/me")
    me.describe(ME, "My session", busy=False)
    await me.start()
    assert await me.client.wait_connected(3)

    async def other(session_id: str, title: str, *, inbox: Inbox | None = None, status: str = "idle"):
        inbox = inbox or Inbox()
        client = client_for(host.directory, on_message=inbox)
        client.set_session(session(session_id, title, status))
        closers.append(client)
        await client.start()
        assert await client.wait_connected(3)
        await eventually(lambda: any(e.session_id == session_id for e in me.peers()), 3)
        return client, inbox

    me.other = other  # type: ignore[attr-defined]
    yield me
    await me.close()
    for client in closers:
        await client.close()


def context() -> AgentRunContext:
    state = AgentState()
    state._messages.append(SystemMessage(content="instructions"))
    return AgentRunContext(AgentRunConfig(session_id="s1"), state, {})


async def tools_of(messenger: Messenger):
    ctx = context()
    await SessionMessagingExtension(messenger).on_tool(ctx)
    return ctx


async def call(ctx, name: str, **arguments):
    return await ctx.tools[name].handler(**arguments)


# -- the tools themselves ------------------------------------------------------------------------------


async def test_both_tools_are_registered_with_what_a_model_needs_to_use_them(world):
    ctx = await tools_of(world)

    assert set(ctx.tools) == {
        LIST_SESSIONS_TOOL_NAME,
        SEND_MESSAGE_TOOL_NAME,
        MESSAGE_HISTORY_TOOL_NAME,
        MANAGE_GROUP_TOOL_NAME,
    }
    send = ctx.tools[SEND_MESSAGE_TOOL_NAME]
    assert send.parameters.get("required", []) == []
    assert {"to", "group"} <= set(send.parameters["properties"])
    assert "cannot see this conversation" in send.parameters["properties"]["message"]["description"]
    assert any("stands on its own" in g for g in send.guidelines)
    assert ctx.tools[LIST_SESSIONS_TOOL_NAME].parameters["properties"] == {}


async def test_every_messaging_tool_says_what_it_returns(world):
    """The model gets a sentence about the result, not only its JSON shape, because ``returns=True`` is on."""
    ctx = await tools_of(world)

    for tool in ctx.tools.values():
        assert tool.returns_description, tool.name


async def test_the_list_says_who_is_running_with_the_name_to_use_and_the_id(world):
    await world.other(BOB, "Fix the parser")
    await world.other(CAL, "", status="working")
    ctx = await tools_of(world)

    text = await call(ctx, LIST_SESSIONS_TOOL_NAME)

    assert text.splitlines()[0] == "2 other sessions:"
    assert f'- fix-the-parser (id {BOB}) "Fix the parser", idle, in /work' in text
    assert f"(id {CAL}) untitled, working, in /work" in text
    assert "My session" not in text, "this session is not among the others"


async def test_the_list_says_so_when_nobody_else_is_running(world):
    ctx = await tools_of(world)

    assert await call(ctx, LIST_SESSIONS_TOOL_NAME) == "No other ZettCode session is running."


async def test_the_list_says_the_broker_is_not_running_when_it_is_not(host):
    await host.stop()
    offline = Messenger(client_for(host.directory))
    ctx = await tools_of(offline)

    text = await call(ctx, LIST_SESSIONS_TOOL_NAME)

    assert "broker is not running" in text


async def test_a_message_is_delivered_and_the_model_is_told_what_the_other_session_will_do(world):
    _, inbox = await world.other(BOB, "bob")
    ctx = await tools_of(world)

    said = await call(ctx, SEND_MESSAGE_TOOL_NAME, to=BOB, message="rerun the tests please")

    assert said == f"Delivered to bob (id {BOB}); it started on it now."
    (message,) = inbox.messages
    assert (message.text, message.via, message.hops, message.mode, message.sender.session_id) == (
        "rerun the tests please",
        "agent",
        1,
        "steer",
        ME,
    )


async def test_a_message_asks_for_a_follow_up_only_when_the_model_says_so(world):
    _, inbox = await world.other(BOB, "bob")
    ctx = await tools_of(world)

    said = await call(ctx, SEND_MESSAGE_TOOL_NAME, to=BOB, message="after this", mode="followup")

    assert inbox.messages[-1].mode == "followup"
    assert "started on it now" in said


async def test_a_session_that_steered_the_message_says_so_to_the_model(world):
    await world.other(BOB, "bob", inbox=Inbox(Receipt(True, "", "steered")))
    ctx = await tools_of(world)

    said = await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="change course")

    assert "steered it into the request it was running" in said


async def test_a_chat_window_that_kept_the_message_says_so_to_the_model(world):
    await world.other(BOB, "bob", inbox=Inbox(Receipt(True, "", "delivered")))
    ctx = await tools_of(world)

    said = await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="hello")

    assert "delivered it to that session's chat window" in said


async def test_a_mode_nobody_knows_is_refused_before_anything_is_sent(world):
    _, inbox = await world.other(BOB, "bob")
    ctx = await tools_of(world)

    with pytest.raises(ValueError) as failure:
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to=BOB, message="hello", mode="later")

    assert "steer" in str(failure.value) and inbox.messages == []


async def test_a_session_that_queued_the_message_says_so_to_the_model(world):
    await world.other(BOB, "bob", inbox=Inbox(Receipt(True, "", "queued")))
    ctx = await tools_of(world)

    said = await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="when you can")

    assert "queued it until its current request ends" in said


@pytest.mark.parametrize("address", [BOB, BOB[:8], "bob-builder", "Bob Builder"])
async def test_a_session_can_be_addressed_by_id_prefix_name_or_title(world, address):
    _, inbox = await world.other(BOB, "Bob Builder")
    ctx = await tools_of(world)

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to=address, message="hello")

    assert inbox.messages[-1].text == "hello"


async def test_a_session_that_is_not_there_is_an_error_the_model_can_act_on(world):
    ctx = await tools_of(world)

    with pytest.raises(ValueError) as failure:
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="nobody", message="hello")

    assert "list_sessions" in str(failure.value)


async def test_a_message_to_oneself_is_an_error_that_says_so(world):
    ctx = await tools_of(world)

    with pytest.raises(ValueError) as failure:
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to=ME, message="hello")

    assert "this session" in str(failure.value)


async def test_a_name_two_sessions_share_is_ambiguous_and_the_model_is_told_to_use_the_id(world):
    await world.other(BOB, "Parser work")
    await world.other(CAL, "Parser Work")
    ctx = await tools_of(world)

    with pytest.raises(ValueError) as failure:
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="Parser work", message="hello")

    assert "session id" in str(failure.value)


async def test_a_refusal_reaches_the_model_with_the_other_sessions_own_reason(world):
    await world.other(BOB, "bob", inbox=Inbox(Receipt(False, "bob has 16 messages waiting")))
    ctx = await tools_of(world)

    with pytest.raises(ValueError, match="16 messages waiting"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="hello")


@pytest.mark.parametrize("message", ["", "   ", "\n\t"])
async def test_an_empty_message_is_refused_before_anything_is_sent(world, message):
    _, inbox = await world.other(BOB, "bob")
    ctx = await tools_of(world)

    with pytest.raises(ValueError):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message=message)

    assert inbox.messages == []


async def test_a_message_over_the_limit_is_refused_and_one_at_the_limit_is_not(world):
    _, inbox = await world.other(BOB, "bob")
    ctx = await tools_of(world)

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="x" * MAX_TEXT)
    with pytest.raises(ValueError, match="limited to"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="x" * (MAX_TEXT + 1))

    assert len(inbox.messages) == 1


async def test_with_no_broker_a_send_says_so_plainly(host):
    await host.stop()
    offline = Messenger(client_for(host.directory))
    ctx = await tools_of(offline)

    with pytest.raises(ValueError, match="broker is not running"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="hello")


async def test_a_side_question_keeps_the_listing_and_loses_the_sending(world):
    ctx = await tools_of(world)
    ctx.input_message = question("who else is running?")

    await SideQuestions().before_turn(ctx)

    assert set(ctx.tools) == {LIST_SESSIONS_TOOL_NAME, MESSAGE_HISTORY_TOOL_NAME, "glob", "grep"}


# -- hops: what keeps two agents from answering each other for ever ------------------------------------


async def test_a_reply_to_a_message_carries_its_hops_so_a_conversation_between_agents_ends(world):
    bob, inbox = await world.other(BOB, "bob")
    ctx = await tools_of(world)
    world.answering = Relayed(BOB, "bob", "question", hops=MAX_HOPS - 1)

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="reply")  # hop MAX_HOPS: allowed
    world.answering = Relayed(BOB, "bob", "question", hops=MAX_HOPS)
    with pytest.raises(ValueError) as failure:
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="reply to the reply")

    assert inbox.messages[-1].hops == MAX_HOPS
    assert "stop replying" in str(failure.value)


async def test_the_tools_read_the_relay_of_the_request_they_were_registered_for(world):
    _, inbox = await world.other(BOB, "bob")
    ctx = context()
    ctx.input_message = Relayed(BOB, "bob", "question", hops=1).message()
    await SessionMessagingExtension(world).on_tool(ctx)
    world.answering = None  # a daemon never sets it; the request itself says what it answers

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="reply")

    assert inbox.messages[-1].hops == 2


async def test_a_resumed_request_answers_the_message_it_was_resuming(world):
    _, inbox = await world.other(BOB, "bob")
    ctx = context()
    await SessionMessagingExtension(world).on_tool(ctx)
    # A resume restores the conversation after the tools are registered.
    ctx.state._messages.append(Relayed(BOB, "bob", "question", hops=1).message())
    world.answering = None

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="reply")

    assert inbox.messages[-1].hops == 2


async def test_a_reader_send_cannot_claim_hops_even_when_it_asks(world, monkeypatch):
    _, inbox = await world.other(BOB, "bob")
    sent: dict[str, object] = {}
    broker_send = world.client.send

    async def spy(to, text, **arguments):
        sent.update(arguments)
        return await broker_send(to, text, **arguments)

    monkeypatch.setattr(world.client, "send", spy)

    await world.send(BOB, "typed by the reader", via="user", hops=5)

    assert sent["hops"] == 0, "the messenger never lets a reader's message claim a count"
    assert inbox.messages[-1].hops == 1 and inbox.messages[-1].via == "user"


async def test_a_message_sent_with_nothing_being_answered_starts_the_count_over(world):
    _, inbox = await world.other(BOB, "bob")
    ctx = await tools_of(world)
    world.answering = None

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="fresh")

    assert inbox.messages[-1].hops == 1


async def test_what_a_reader_sends_is_never_counted_against_the_chain(world):
    _, inbox = await world.other(BOB, "bob")
    world.answering = Relayed(BOB, "bob", "question", hops=MAX_HOPS)

    await world.send(BOB, "typed by the reader", via="user")

    assert inbox.messages[-1].hops == 1 and inbox.messages[-1].via == "user"


async def test_two_agents_that_keep_answering_each_other_are_stopped_by_the_broker(host):
    """The whole loop, with the two shells' real wiring: each answer carries on the count."""
    a = Messenger(client_for(host.directory))
    b = Messenger(client_for(host.directory))
    a.describe(ME, "a", busy=False)
    b.describe(BOB, "b", busy=False)
    seen: list[int] = []
    stopped: list[str] = []

    def answer(me: Messenger, to: str):
        def receiver(relayed: Relayed) -> Receipt:
            seen.append(relayed.hops)
            me.answering = relayed

            async def reply() -> None:
                try:
                    await me.send(to, "and again")
                except SendError as error:
                    stopped.append(error.reason)

            asyncio.ensure_future(reply())
            return Receipt(True, "", "started")

        return receiver

    a.receiver, b.receiver = answer(a, BOB), answer(b, ME)
    await a.start()
    await b.start()
    try:
        assert await a.client.wait_connected(3) and await b.client.wait_connected(3)
        await eventually(lambda: a.peers() and b.peers(), 3)
        await a.send(BOB, "start", via="user")
        await eventually(lambda: stopped, 5)

        assert stopped == ["loop"]
        assert seen == list(range(1, MAX_HOPS + 1))
    finally:
        await a.close()
        await b.close()


async def test_human_steering_a_relayed_turn_resets_hops_to_zero(world):
    from zett_agent.messages import UserMessage

    _, inbox = await world.other(BOB, "bob")
    ctx = context()
    relayed = Relayed(BOB, "bob", "last hop", hops=MAX_HOPS)
    ctx.input_message = relayed.message()
    await SessionMessagingExtension(world).on_tool(ctx)
    ctx.state._messages.append(ctx.input_message)
    world.answering = relayed
    # The human steers the running relayed turn with a fresh instruction.
    ctx.state._messages.append(UserMessage(content="Actually send bob a fresh update."))

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="fresh update")

    assert inbox.messages[-1].hops == 1


async def test_relayed_steering_a_human_turn_carries_its_hops(world):
    from zett_agent.messages import UserMessage

    await world.other(BOB, "bob")
    ctx = context()
    ctx.input_message = UserMessage(content="user turn")
    await SessionMessagingExtension(world).on_tool(ctx)
    ctx.state._messages.append(ctx.input_message)
    ctx.state._messages.append(Relayed(BOB, "bob", "loop end", hops=MAX_HOPS).message())

    with pytest.raises(ValueError, match="stop replying"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="reply")


async def test_normal_user_turn_ignores_stale_messenger_answering(world):
    from zett_agent.messages import UserMessage

    _, inbox = await world.other(BOB, "bob")
    ctx = context()
    ctx.input_message = UserMessage(content="normal prompt")
    await SessionMessagingExtension(world).on_tool(ctx)
    world.answering = Relayed(BOB, "bob", "stale", hops=MAX_HOPS)

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="hello")

    assert inbox.messages[-1].hops == 1


async def test_merged_batch_carries_only_the_matching_recipients_hops(world):
    from zettcode.messaging.relayed import merge

    _, bob_inbox = await world.other(BOB, "bob")
    alice_id = "00000000-0000-0000-0000-000000000003"
    charlie_id = "00000000-0000-0000-0000-000000000004"
    await world.other(alice_id, "alice")
    _, charlie_inbox = await world.other(charlie_id, "charlie")

    merged = merge(
        [
            Relayed(alice_id, "alice", "end of chain", hops=MAX_HOPS),
            Relayed(BOB, "bob", "fresh question", hops=1),
        ]
    )
    ctx = context()
    ctx.input_message = merged.message()
    await SessionMessagingExtension(world).on_tool(ctx)
    ctx.state._messages.append(ctx.input_message)

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="answer to bob")
    assert bob_inbox.messages[-1].hops == 2

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="charlie", message="notify charlie")
    assert charlie_inbox.messages[-1].hops == 2

    with pytest.raises(ValueError, match="stop replying"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="alice", message="loop reply to alice")

    # Broker-style @handle and 8-char ID prefix also match the high-hop sender in the batch.
    with pytest.raises(ValueError, match="stop replying"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="@alice", message="loop via @handle")
    with pytest.raises(ValueError, match="stop replying"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to=alice_id[:8], message="loop via prefix")


async def test_subagent_sharing_extension_inherits_parent_hops(world):
    from zett_agent.agent import AgentRunConfig, AgentRunContext, AgentState
    from zett_agent.messages import UserMessage

    await world.other(BOB, "bob")
    ext = SessionMessagingExtension(world)
    parent = context()
    parent.input_message = Relayed(BOB, "bob", "from parent", hops=MAX_HOPS).message()
    await ext.on_tool(parent)
    parent.state._messages.append(parent.input_message)
    world.answering = None  # simulate native daemon where messenger.answering is unset

    child = AgentRunContext(
        config=AgentRunConfig(session_id="subagent-child-session", parent_session_id=parent.session_id),
        state=AgentState(),
        tools={},
    )
    child.input_message = UserMessage(content="subagent task prompt")
    await ext.on_tool(child)
    child.state._messages.append(child.input_message)

    with pytest.raises(ValueError, match="stop replying"):
        await call(child, SEND_MESSAGE_TOOL_NAME, to="bob", message="child reply")


async def test_contiguous_steering_burst_matches_target_hops(world):
    from zett_agent.messages import UserMessage

    _, bob_inbox = await world.other(BOB, "bob")
    alice_id = "00000000-0000-0000-0000-000000000005"
    await world.other(alice_id, "alice")

    ctx = context()
    ctx.input_message = UserMessage(content="initial turn")
    await SessionMessagingExtension(world).on_tool(ctx)
    ctx.state._messages.append(ctx.input_message)
    # Two relayed steering messages arrive consecutively before the next model step.
    ctx.state._messages.append(Relayed(alice_id, "alice", "loop end", hops=MAX_HOPS).message())
    ctx.state._messages.append(Relayed(BOB, "bob", "fresh steer", hops=1).message())

    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="reply to bob")
    assert bob_inbox.messages[-1].hops == 2

    with pytest.raises(ValueError, match="stop replying"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="alice", message="reply to alice")


# -- the messenger ---------------------------------------------------------------------------------------


async def test_describing_the_same_session_twice_tells_the_broker_once(host):
    pushes: list[object] = []
    messenger = Messenger(client_for(host.directory))
    original = messenger.client.set_session
    messenger.client.set_session = lambda info: (pushes.append(info), original(info))[1]  # type: ignore[method-assign]

    messenger.describe(ME, "title", busy=False)
    messenger.describe(ME, "title", busy=False)
    messenger.describe(ME, "title", busy=True)
    messenger.describe(ME, None, busy=True)
    messenger.describe(ME, "", busy=True)

    assert [(p.title, p.status) for p in pushes] == [("title", "idle"), ("title", "working"), ("", "working")]


def test_description_is_sent_when_only_the_session_cache_changes(monkeypatch):
    messenger = Messenger()
    pushes = []
    monkeypatch.setattr(messenger.client, "_schedule_push", lambda: pushes.append(messenger.client.session))

    started = SessionCache(from_start=True)
    missed = SessionCache(0, 100, 1, 1, True)
    for cache in (started, started, missed, missed, None):
        messenger.describe(ME, "title", busy=False, session_cache=cache)

    assert [info.session_cache for info in pushes] == [started, missed, None]


async def test_a_message_when_nothing_has_taken_the_receiver_is_refused_not_lost_silently(world):
    bob, _ = await world.other(BOB, "bob")
    world.receiver = None

    with pytest.raises(SendError, match="not taking messages yet"):
        await bob.send(ME, "hello")


async def test_a_receiver_that_raises_is_a_refusal_not_a_crash_of_the_connection(world):
    bob, _ = await world.other(BOB, "bob")

    def broken(relayed: Relayed) -> Receipt:
        raise RuntimeError("bug")

    world.receiver = broken

    with pytest.raises(SendError):
        await bob.send(ME, "hello")
    assert world.connected


async def test_closing_leaves_the_broker_and_forgets_the_receiver_and_can_be_done_twice(world, host):
    await world.close()
    await world.close()

    assert world.receiver is None and not world.started
    await eventually(lambda: not any(e.session_id == ME for e in host.broker.roster.entries()), 3)


def test_the_configuration_decides_whether_there_is_a_messenger(tmp_path):
    models = (ModelConfig(model="m", token="t"),)
    on = ZettCodeConfig(workspace=tmp_path, models=models)
    off = ZettCodeConfig(workspace=tmp_path, models=models, sessions_enabled=False)

    assert isinstance(Messenger.create(on), Messenger)
    assert Messenger.create(off) is None


def test_the_sessions_table_is_read_and_is_on_by_default(tmp_path):
    def load(text: str):
        path = tmp_path / "config.toml"
        path.write_text('[[models]]\nmodel = "m"\ntoken = "t"\n' + text, encoding="utf-8")
        return load_config(tmp_path, path=path)

    assert load("").sessions_enabled is True
    assert load("[sessions]\nenabled = false\n").sessions_enabled is False
    with pytest.raises(ValueError, match="enabled"):
        load('[sessions]\nenabled = "no"\n')
    with pytest.raises(ValueError, match="nobody"):
        load("[sessions]\nnobody = 1\n")


# -- how the runtime hands the tools to the agent ----------------------------------------------------------


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_runtime_gives_the_agent_the_tools_only_when_the_configuration_asks_for_them(
    tmp_path, monkeypatch, enabled
):
    from test_runtime_models import _config_with

    from zettcode.engine import core as runtime_module

    given: list[object] = []

    async def fake_create_agent(model, **kwargs):
        given.extend(kwargs["extensions"])
        return type("FakeClient", (), {"event_dispatcher": None})()

    monkeypatch.setattr("zett_agent.client.create_agent", fake_create_agent)
    monkeypatch.setattr(runtime_module.os, "chdir", lambda path: None)
    config = _config_with(tmp_path, sessions_enabled=enabled)
    # The runtime does not build the line to the other sessions: the messaging plugin does, from the configuration,
    # and provides it by name, which is how the engine stays free of the broker.
    runtime = runtime_module.ZettCodeEngine.preview(config, load_agent_plugins)
    await runtime.start()
    try:
        link = runtime.plugins.find(SESSION_LINK, Messenger)
        assert (link is not None) is enabled
        extension = [e for e in given if isinstance(e, SessionMessagingExtension)]
        assert bool(extension) is enabled
        if enabled:
            assert extension[0].messenger is link
    finally:
        await runtime.aclose()


# -- group chats and the history ------------------------------------------------------------------------


async def test_a_group_is_made_listed_written_to_and_read_back_by_the_tools(world):
    _, bob_inbox = await world.other(BOB, "bob")
    _, cal_inbox = await world.other(CAL, "cal")
    ctx = await tools_of(world)

    made = await call(ctx, MANAGE_GROUP_TOOL_NAME, action="create", group="Review", members="bob, cal")
    assert made.startswith("Group #review has 3 members")
    await eventually(lambda: world.groups(), 3)

    listed = await call(ctx, LIST_SESSIONS_TOOL_NAME)
    assert "1 group chat you may write to:" in listed and "- #review: " in listed

    said = await call(ctx, SEND_MESSAGE_TOOL_NAME, group="review", message="round one is done")
    assert said == "Delivered to #review: bob, cal."
    await eventually(lambda: bob_inbox.messages and cal_inbox.messages, 3)
    assert bob_inbox.messages[0].group == "review" and bob_inbox.messages[0].text == "round one is done"

    history = await call(ctx, MESSAGE_HISTORY_TOOL_NAME, group="review")
    assert "you -> #review: round one is done" in history


async def test_a_message_names_a_session_or_a_group_and_not_both_or_neither(world):
    await world.other(BOB, "bob")
    ctx = await tools_of(world)

    for arguments in ({}, {"to": "bob", "group": "review"}):
        with pytest.raises(ValueError, match="exactly one"):
            await call(ctx, SEND_MESSAGE_TOOL_NAME, message="hi", **arguments)


async def test_a_session_outside_a_group_cannot_write_to_it_or_read_it(world):
    bob, _ = await world.other(BOB, "bob")
    await bob.manage_group("create", "secret", [])
    ctx = await tools_of(world)

    with pytest.raises(ValueError, match="not a member"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, group="secret", message="let me in")
    with pytest.raises(ValueError, match="not a member|only a member"):
        await call(ctx, MESSAGE_HISTORY_TOOL_NAME, group="secret")
    assert "secret" not in await call(ctx, LIST_SESSIONS_TOOL_NAME)


async def test_the_history_between_two_sessions_is_what_each_said_to_the_other(world):
    bob, _ = await world.other(BOB, "bob")
    world.receiver = lambda relayed: Receipt(True, "", "started")
    ctx = await tools_of(world)
    await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob", message="first question")
    await bob.send(ME, "the answer", hops=0)
    await bob.send(ME, "x" * 601, hops=0)

    text = await call(ctx, MESSAGE_HISTORY_TOOL_NAME, session="bob")

    lines = text.splitlines()
    assert lines[0] == "3 messages, oldest first:"
    assert lines[1].endswith("you -> @bob: first question")
    assert lines[2].endswith("@bob -> you: the answer")
    assert lines[3].endswith("@bob -> you: " + "x" * 600 + "... [601 characters]")


async def test_the_history_with_nobody_yet_says_so(world):
    await world.other(BOB, "bob")
    ctx = await tools_of(world)

    assert await call(ctx, MESSAGE_HISTORY_TOOL_NAME, session="bob") == "No messages yet."


async def test_send_message_lists_to_then_message_as_it_always_did_and_needs_some_text(world):
    await world.other(BOB, "bob")
    ctx = await tools_of(world)

    assert list(ctx.tools[SEND_MESSAGE_TOOL_NAME].parameters["properties"])[:2] == ["to", "message"]
    with pytest.raises(ValueError, match="needs some text"):
        await call(ctx, SEND_MESSAGE_TOOL_NAME, to="bob")


async def test_the_plugin_closes_the_line_it_built_and_leaves_one_it_was_given(tmp_path, monkeypatch):
    from test_runtime_models import _config_with

    from zettcode.engine import core as runtime_module

    class Built:
        closed = 0

        async def close(self) -> None:
            self.closed += 1

    config = _config_with(tmp_path, sessions_enabled=True)
    given = Messenger.create(config)
    assert given is not None

    built = Built()
    monkeypatch.setattr(Messenger, "create", classmethod(lambda cls, config: built))
    runtime = runtime_module.ZettCodeEngine.preview(config, load_agent_plugins)
    assert runtime.plugins.failures == ()

    await runtime.aclose()

    assert built.closed == 1, "the plugin made it, so the plugin closed it"

    closed: list[int] = []

    async def close() -> None:
        closed.append(1)

    given.close = close  # type: ignore[method-assign]
    monkeypatch.setattr(Messenger, "create", classmethod(lambda cls, config: None))
    runtime = runtime_module.ZettCodeEngine.preview(config, load_agent_plugins, shared={SESSION_LINK: given})
    assert runtime.plugins.failures == ()

    await runtime.aclose()

    assert closed == [], "the front end built it, so the front end closes it"
