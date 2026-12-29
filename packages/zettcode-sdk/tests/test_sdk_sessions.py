"""Sessions: many conversations in one client, reading them back, resuming, compacting, and the side channels."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import zettcode.sdk as zc
from sdk_helpers import ScriptedModel, asks_for, call, config_for, models, wire
from zettcode.sdk.errors import (
    ClientClosedError,
    NothingToDoError,
    RunError,
    RunTimeoutError,
    SessionBusyError,
    SessionLockedError,
    SessionNotFoundError,
)
from zettcode.sdk.types import Compaction, ContextReport, IncomingMessage, Message, ResumeInfo, SessionInfo
from zettcode.wire import SessionCache


def make(tmp_path: Path, **changes) -> zc.Client:
    return zc.Client(config=config_for(tmp_path, **changes))


def stored_context_in_python(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read the stored context with the reference reader when the optional native core is not built."""
    from zettcode.engine.agent import context as context_module
    from zettcode.engine.storage import session_core

    if session_core.RUST_SESSION_CORE_AVAILABLE:
        return
    import session_core_support as support

    def load(path: object) -> tuple[bytes, int]:
        return support.reference_context(Path(str(path)))

    monkeypatch.setattr(context_module, "load_session_context", load)


async def test_nodes_page_is_lazy_bounded_and_node_reads_only_selected_original(tmp_path, monkeypatch):
    from zett_agent.messages import ToolMessage, UserMessage

    wire(monkeypatch, ScriptedModel("answer"))
    async with make(tmp_path) as client:
        session = client.session
        await session.prompt("real prompt")
        store = client._agent.runtime.persistence
        await store.append(session.id, "side", UserMessage(content="internal", include_in_messages=False))
        await store.append(session.id, "tool", ToolMessage(content="x" * 100_000, tool_call_id="call", name="read"))
        original = store.read

        def forbidden(*args, **kwargs):
            pytest.fail("initial pagination called full read")

        monkeypatch.setattr(store, "read", forbidden)
        page = await session.nodes_page(limit=2)
        assert [node.message.role for node in page.nodes] == ["user", "tool"]
        assert not page.nodes[0].in_context
        assert all(node.active is None for node in page.nodes)
        assert len(page.nodes[-1].message.text) == 160
        assert page.nodes[-1].message.pictures == ()
        earlier = await session.nodes_page(cursor=page.cursor, limit=2)
        assert [node.message.role for node in earlier.nodes] == ["user", "assistant"]
        assert not {node.id for node in earlier.nodes} & {node.id for node in page.nodes}
        other = client.sessions.new()
        with pytest.raises(SessionNotFoundError, match="another session"):
            await other.nodes_page(cursor=page.cursor)
        monkeypatch.setattr(store, "read", original)
        chosen = await session.node(page.nodes[0].id)
        assert chosen.message.text == "internal" and not chosen.in_context
        assert await session.node("not-there") is None


async def test_nodes_page_filters_instructions_with_bounded_refill(tmp_path, monkeypatch):
    from zett_agent.messages import AgentMessage, AssistantMessage, SystemMessage, ToolMessage, UserMessage

    wire(monkeypatch, ScriptedModel("answer"))
    async with make(tmp_path) as client:
        session = client.session
        await session.prompt("start")
        store = client._agent.runtime.persistence
        expected = []
        hidden = []
        for index, message in enumerate(
            (
                UserMessage(content="question"),
                AssistantMessage(content="", tool_calls=[call("read", "r"), call("bash", "b")]),
                ToolMessage(content="result", tool_call_id="r", name="read"),
            )
        ):
            hidden.append(await store.append(session.id, str(index), SystemMessage(content="instructions")))
            expected.append(await store.append(session.id, str(index), message))
        for index in range(20):
            instruction = SystemMessage if index % 2 else AgentMessage
            hidden.append(await store.append(session.id, str(index), instruction(content="latest instructions")))
        original = store.read
        monkeypatch.setattr(store, "read", lambda *args: pytest.fail("pagination must not read full history"))
        page = await session.nodes_page(limit=3)
        assert page.nodes == () and page.cursor is not None
        nodes = list(page.nodes)
        while page.cursor is not None:
            page = await session.nodes_page(cursor=page.cursor, limit=3)
            nodes[0:0] = page.nodes
        assert len({node.id for node in nodes}) == len(nodes)
        assert set(expected) <= {node.id for node in nodes}
        assert not set(hidden) & {node.id for node in nodes}
        assert all(node.active is None for node in nodes)
        assert next(node for node in nodes if node.id == expected[1]).message.text == "[read, bash]"
        monkeypatch.setattr(store, "read", original)
        for identity in hidden:
            assert (await session.node(identity)).message is None


async def test_nodes_page_unknown_envelope_kind_is_conservative_preview(tmp_path):
    import json
    from dataclasses import asdict

    from zett_agent.storage import MessageKind

    async with make(tmp_path) as client:
        session = client.session
        session.path.parent.mkdir(parents=True, exist_ok=True)
        future_kind = max(int(kind) for kind in MessageKind) + 1
        from zett_agent.extensions.events import MessageTiming

        session.path.write_text(
            json.dumps(
                {
                    "kind": "message",
                    "id": "future",
                    "parent": None,
                    "request_id": "r",
                    "session_id": session.id,
                    "timing": asdict(MessageTiming.instant()),
                    "created_at": "2026-01-01T00:00:00Z",
                    "message": [{"kind": future_kind, "data": {"content": "future text"}}],
                },
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
        page = await session.nodes_page()
        assert len(page.nodes) == 1
        assert page.nodes[0].message.role == "unknown"
        assert page.nodes[0].message.text == "future text"
        assert page.nodes[0].active is None


async def test_rewind_same_head_and_empty_root_do_not_write_or_install(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("answer"))
    async with make(tmp_path) as client:
        session = client.session
        await session.prompt("question")
        store = client._agent.runtime.persistence
        head = store.read(session.id).head_id
        before = session.path.read_bytes()
        install = client._agent.install_session
        monkeypatch.setattr(client._agent, "install_session", lambda *args: pytest.fail("no-op installed context"))
        assert await session.rewind(head) is False
        assert session.path.read_bytes() == before
        assert not client.busy
        monkeypatch.setattr(client._agent, "install_session", install)
        assert await session.rewind(None) is True
        before = session.path.read_bytes()
        monkeypatch.setattr(client._agent, "install_session", lambda *args: pytest.fail("empty root installed context"))
        assert await session.rewind(None) is False
        assert session.path.read_bytes() == before
        assert not client.busy


# -- several conversations ------------------------------------------------------------------------


async def test_a_new_session_is_empty_and_becomes_current_and_the_old_one_is_kept(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("in the first", "in the second"))
    async with make(tmp_path) as client:
        first = client.session
        await first.prompt("one")
        second = client.sessions.new()
        await second.prompt("two")

        assert second.id != first.id and client.session.id == second.id and second.current and not first.current
        assert [m.text for m in await first.history() if m.role == "user"] == ["one"]
        assert [m.text for m in await second.history() if m.role == "user"] == ["two"]


async def test_prompting_a_session_that_is_not_current_switches_back_to_it_with_its_conversation(tmp_path, monkeypatch):
    model = wire(monkeypatch, ScriptedModel("a1", "b1", "a2"))
    async with make(tmp_path) as client:
        a = client.session
        await a.prompt("alpha question")
        b = client.sessions.new()
        await b.prompt("beta question")

        await a.prompt("alpha again")

        assert client.session.id == a.id
        seen = str(model.requests[2].messages)
        assert "alpha question" in seen and "a1" in seen and "beta question" not in seen


async def test_each_sessions_usage_stays_its_own_when_switching(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("a", "b", "c"))
    async with make(tmp_path) as client:
        a = client.session
        await a.prompt("1")
        await a.prompt("2")
        b = client.sessions.new()
        await b.prompt("3")

        assert a.usage.requests == 2 and b.usage.requests == 1
        await a.prompt("4")
        assert client.usage.requests == 3, "client.usage is the current session's"


async def test_an_empty_session_that_was_never_written_can_be_switched_to_and_back(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as client:
        a = client.session
        b = client.sessions.new()
        c = client.sessions.new()
        await a.prompt("go")

        assert client.session.id == a.id
        await b.prompt("go")
        assert client.session.id == b.id and c.id not in {s.id for s in await client.sessions.list()}


async def test_a_handle_for_the_same_session_is_the_same_object(tmp_path):
    async with make(tmp_path) as client:
        assert client.session is client.session
        assert client.sessions.new() is client.session


async def test_session_handles_have_a_readable_repr(tmp_path):
    async with make(tmp_path) as client:
        assert client.session.id in repr(client.session)


# -- listing and opening --------------------------------------------------------------------------


async def test_listing_shows_written_sessions_most_recent_first_with_titles_and_times(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("a", "b"))
    async with make(tmp_path) as client:
        first = client.session
        await first.prompt("one")
        await first.rename("The first")
        second = client.sessions.new()
        await second.prompt("two")

        listed = await client.sessions.list()

    assert [s.id for s in listed] == [second.id, first.id]
    assert all(isinstance(s, SessionInfo) for s in listed)
    assert listed[1].title == "The first" and listed[0].title is None
    assert listed[0].updated_at >= listed[0].created_at


async def test_listing_respects_the_limit_and_refuses_a_bad_one(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as client:
        for _ in range(3):
            await client.sessions.new().prompt("hi")

        assert len(await client.sessions.list(limit=2)) == 2
        for bad in (0, -1, True, 1.5, "2", None):
            with pytest.raises(ValueError, match="limit"):
                await client.sessions.list(limit=bad)


async def test_an_empty_workspace_lists_nothing_and_has_no_latest(tmp_path):
    async with make(tmp_path) as client:
        assert await client.sessions.list() == [] and await client.sessions.latest() is None


async def test_a_stored_session_can_be_opened_by_a_new_client_and_continued_with_its_history(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("remembered"))
    async with make(tmp_path) as client:
        await client.prompt("the code word is plum")
        old = client.session.id

    model = wire(monkeypatch, ScriptedModel("plum"))
    async with make(tmp_path) as later:
        reopened = await later.sessions.open(old)
        result = await reopened.prompt("what was it")

    assert result.text == "plum" and "the code word is plum" in str(model.requests[0].messages)
    assert result.usage.requests == 1, "the run's usage is the run's, even on a resumed session"


async def test_latest_continues_the_most_recent_session(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("a", "b"))
    async with make(tmp_path) as client:
        await client.sessions.new().prompt("old")
        newest = client.sessions.new()
        await newest.prompt("new")

    async with make(tmp_path) as later:
        assert (await later.sessions.latest()).id == newest.id and later.session.id == newest.id


async def test_a_client_can_be_made_straight_onto_a_stored_session(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("one"))
    async with make(tmp_path) as client:
        await client.prompt("hello")
        stored = client.session.id

    async with zc.Client(config=config_for(tmp_path), resume=stored) as again:
        assert again.session.id == stored and len(await again.session.history()) == 2


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "nope",
        "../../etc/passwd",
        "a/b",
        "..",
        ".",
        "\x00",
        "x" * 5000,
        "01a14ec9-0000-0000-0000-000000000000",
    ],
)
async def test_opening_a_session_that_does_not_exist_or_cannot_be_one_is_a_not_found_error(tmp_path, bad):
    async with make(tmp_path) as client:
        before = client.session.id

        with pytest.raises(SessionNotFoundError):
            await client.sessions.open(bad)

        assert client.session.id == before, "a failed open changes nothing"


@pytest.mark.parametrize("bad", [None, 5, b"id", ["id"]])
async def test_opening_with_something_that_is_not_an_id_is_a_not_found_error_not_a_crash(tmp_path, bad):
    async with make(tmp_path) as client:
        with pytest.raises(SessionNotFoundError):
            await client.sessions.open(bad)


async def test_resuming_a_session_that_does_not_exist_fails_the_construction_cleanly(tmp_path):
    import os

    before = os.getcwd()

    with pytest.raises(SessionNotFoundError):
        zc.Client(config=config_for(tmp_path), resume="no-such-session")

    assert os.getcwd() == before


async def test_opening_while_a_run_is_in_progress_is_refused(tmp_path, monkeypatch):
    gate = asyncio.Event()

    async def hold(request):
        await gate.wait()
        return "x"

    wire(monkeypatch, ScriptedModel("seed", hold))
    async with make(tmp_path) as client:
        await client.prompt("seed")
        stored = client.session.id
        task = asyncio.create_task(client.run("slow"))
        await asyncio.sleep(0.05)

        with pytest.raises(SessionBusyError):
            await client.sessions.open(stored)
        gate.set()
        await task


async def test_a_session_continues_on_the_model_it_last_used(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("on b"))
    async with make(tmp_path, models=models("alpha", "beta")) as client:
        client.use_model("beta")
        await client.prompt("hello")
        stored = client.session.id

    async with make(tmp_path, models=models("alpha", "beta")) as later:
        assert later.model.name == "alpha"
        await later.sessions.open(stored)
        assert later.model.name == "beta"


async def test_a_session_continues_at_the_reasoning_level_it_last_used(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("on high"))
    async with make(tmp_path) as client:
        client.use_effort("high")
        await client.prompt("hello")
        stored = client.session.id

    async with make(tmp_path) as later:
        assert later.effort == "medium", "a client that has opened nothing reasons at what its configuration says"
        read = await later.sessions.read(stored)
        assert read.effort == "high", "a session read without opening it says where it stood"
        await later.sessions.open(stored)
        assert later.effort == "high"


async def test_a_level_the_client_was_started_with_is_not_written_into_the_session(tmp_path, monkeypatch):
    """``effort=`` is what this process runs at, not a decision about the conversation."""
    wire(monkeypatch, ScriptedModel("done"))
    async with zc.Client(config=config_for(tmp_path), effort="high") as client:
        await client.prompt("hello")
        stored = client.session.id

    async with make(tmp_path) as later:
        assert (await later.sessions.read(stored)).effort is None


# -- history --------------------------------------------------------------------------------------


async def test_history_is_what_was_said_in_order_with_tool_calls_and_results(tmp_path, monkeypatch):
    (tmp_path / "project").mkdir(exist_ok=True)
    (tmp_path / "project" / "n.txt").write_text("contents")
    wire(monkeypatch, ScriptedModel(asks_for(call("read_file", {"file_path": "n.txt"}, call_id="r1")), "done reading"))
    async with make(tmp_path) as client:
        await client.prompt("read n.txt")
        history = await client.session.history()

    assert [m.role for m in history] == ["user", "assistant", "tool", "assistant"]
    assert history[0].text == "read n.txt" and all(isinstance(m, Message) for m in history)
    assert history[1].tool_calls[0].name == "read_file" and history[1].tool_calls[0].arguments == {"file_path": "n.txt"}
    assert history[2].tool_call_id == "r1" and history[2].tool_name == "read_file" and history[2].ok
    assert "contents" in history[2].text and history[3].text == "done reading"


async def test_history_carries_what_each_reply_spent_and_how_long_it_took(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("an answer"))
    async with make(tmp_path) as client:
        await client.prompt("hello")
        history = await client.session.history()

    user, reply = history
    assert user.usage is None and user.seconds == 0.0
    assert reply.usage is not None and reply.usage.requests == 1
    assert reply.usage.input_tokens > 0 and reply.usage.output_tokens > 0
    assert reply.seconds >= 0.0 and reply.usage.seconds == reply.seconds


async def test_history_of_a_session_never_written_is_a_not_found_error(tmp_path):
    async with make(tmp_path) as client:
        with pytest.raises(SessionNotFoundError):
            await client.session.history()


async def test_history_reads_a_session_another_client_has_open(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("kept"))
    async with make(tmp_path) as owner:
        await owner.prompt("hello")
        async with zc.Client(config=config_for(tmp_path), resume=owner.session.id) as reader:
            assert [m.text for m in await reader.session.history()] == ["hello", "kept"]


async def test_a_side_question_reads_the_cache_without_extending_it(tmp_path, monkeypatch):
    """The answer is never replayed, so the request marks only the stable prefix; a prompt still extends it."""
    wire(monkeypatch, ScriptedModel("main answer", "side answer", "another"))
    async with make(tmp_path) as client:
        seen: list[object] = []
        original = client._agent.stream

        def spy(*args, **kwargs):
            seen.append(kwargs.get("cache", "unset"))
            return original(*args, **kwargs)

        monkeypatch.setattr(client._agent, "stream", spy)
        await client.prompt("main question")
        await client.session.ask("what about the side")
        await client.prompt("and now", cache="off")
        # `ask` takes the same `cache` word and must pass it on: it used to drop it and always ask at "read".
        await client.session.ask("one that writes the cache", cache="read_write", watched=False)

    assert seen == [None, "read", "off", "read_write"]


async def test_history_does_not_include_side_questions(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("main answer", "side answer"))
    async with make(tmp_path) as client:
        await client.prompt("main question")
        assert await client.session.ask("what about the side") == "side answer"
        texts = [m.text for m in await client.session.history()]

    assert texts == ["main question", "main answer"]


async def test_a_prompt_with_a_resolved_mention_is_shown_in_history_as_it_was_typed(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("ok"))
    async with make(tmp_path) as client:
        await client.prompt("plain words")

        assert (await client.session.history())[0].text == "plain words"


async def test_a_user_message_in_history_carries_its_pictures_back(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("a dot"))
    data = b"\x89PNG" + b"1" * 20
    async with make(tmp_path, models=models("eyes", multimodal=True)) as client:
        await client.prompt(["look ", zc.Image(data, "image/png")])
        user = (await client.session.history())[0]

    assert user.images == 1 and user.text.startswith("look")
    assert user.pictures == (zc.Image(data, "image/png"),)


# -- naming, forking, exporting -------------------------------------------------------------------


async def test_rewind_keeps_same_session_tree_and_reseeds_context(tmp_path, monkeypatch):
    model = wire(monkeypatch, ScriptedModel("first answer", "old answer", "new answer"))
    async with make(tmp_path) as client:
        session = client.session
        await session.prompt("shared question")
        await session.prompt("abandoned question")
        nodes = await session.tree()
        users = [node for node in nodes if node.message and node.message.role == "user"]
        await session.rewind(users[1].parent_id)
        assert client.session.id == session.id and not client.busy
        assert [m.text for m in await session.history() if m.role == "user"] == ["shared question"]
        assert len(await session.tree()) == len(nodes)
        from zettcode.engine.storage import SessionStore

        persistence = client._agent.runtime.persistence
        fresh = SessionStore(persistence.root, workspace=client.workspace)
        assert fresh.read(session.id).head_id == users[1].parent_id
        await session.prompt("different question")
        assert "abandoned question" not in str(model.requests[2].messages)
        assert "shared question" in str(model.requests[2].messages)
        assert any(not node.active for node in await session.tree())
        await session.rewind(None)
        assert await session.history() == []


async def test_tree_marks_side_requests_out_of_context_and_defaults_for_old_constructors(tmp_path, monkeypatch):
    from zett_agent.messages import UserMessage

    from zettcode.sdk.session import TreeNode

    wire(monkeypatch, ScriptedModel("answer"))
    async with make(tmp_path) as client:
        session = client.session
        await session.prompt("hello")
        await client._agent.runtime.persistence.append(
            session.id, "side", UserMessage(content="internal recap prompt", include_in_messages=False)
        )
        nodes = await session.tree()
        assert all(node.in_context for node in nodes[:-1] if node.message and node.message.role == "user")
        assert nodes[-1].message.role == "user" and not nodes[-1].in_context
        assert TreeNode("legacy", None, None, False).in_context is True
        assert TreeNode("legacy", None, None, False).created_at is None


async def test_tree_propagates_stored_message_timestamps_on_active_and_old_branches(tmp_path, monkeypatch):
    from zettcode.engine.storage import SessionStore

    wire(monkeypatch, ScriptedModel("old answer", "new answer"))
    async with make(tmp_path) as client:
        session = client.session
        await session.prompt("old question")
        await session.rewind(None)
        await session.prompt("new question")
        persistence = client._agent.runtime.persistence
        stored = SessionStore(persistence.root, workspace=client.workspace).read(session.id)
        nodes = await session.tree()

        assert {node.active for node in nodes} == {True, False}
        assert {node.message.role for node in nodes if node.message} == {"user", "assistant"}
        assert {node.id: node.created_at for node in nodes} == {line.id: line.created_at for line in stored.messages}
        assert all(node.created_at is not None and node.created_at.utcoffset().total_seconds() == 0 for node in nodes)


async def test_tree_empty_and_corrupt_sessions(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("answer"))
    async with make(tmp_path) as client:
        session = client.session
        assert await session.tree() == []
        await session.prompt("hello")
        session.path.write_text('{"type":"message","parent":"missing"}\n{}\n', encoding="utf-8")
        with pytest.raises(SessionNotFoundError, match="Cannot read session"):
            await session.tree()


async def test_rewind_cancellation_waits_for_worker_installs_head_and_releases_slot(tmp_path, monkeypatch):
    from threading import Event

    wire(monkeypatch, ScriptedModel("answer"))
    async with make(tmp_path) as client:
        session = client.session
        await session.prompt("hello")
        entered, release = Event(), Event()
        persistence = client._agent.runtime.persistence
        original = persistence.rewind
        install = client._agent.install_session
        installed = []

        def record_install(stored):
            installed.append(stored)
            install(stored)

        monkeypatch.setattr(client._agent, "install_session", record_install)

        def blocked(session_id, head_id):
            entered.set()
            assert release.wait(5)
            return original(session_id, head_id)

        monkeypatch.setattr(persistence, "rewind", blocked)
        task = asyncio.create_task(session.rewind(None))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert client.busy
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert not client.busy
        assert client._agent.runtime.persistence.read(session.id).head_id is None
        assert await session.history() == []
        assert installed and installed[-1].session.head_id is None
        assert client.usage.requests == 0


async def test_rewind_refuses_busy_and_locked_sessions(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("answer"))
    async with make(tmp_path) as client:
        await client.prompt("hello")
        session = client.session
        nodes = await session.tree()
        run = session.prompt("busy")
        client._claim(run)
        try:
            with pytest.raises(SessionBusyError):
                await session.rewind(nodes[0].id)
        finally:
            client._release(run)
            await run.aclose()
        async with zc.Client(config=config_for(tmp_path), resume=session.id) as other:
            assert other.session.locked
            with pytest.raises(SessionLockedError):
                await other.session.rewind(None)
            assert not other.busy


async def test_renaming_stores_the_trimmed_title_and_shows_it_on_the_handle(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as client:
        await client.prompt("hi")

        assert await client.session.rename("  Parser bug  ") == "Parser bug"
        assert client.session.title == "Parser bug"


@pytest.mark.parametrize("bad", ["", "   ", "x" * 5000])
async def test_a_blank_or_absurdly_long_title_is_refused(tmp_path, monkeypatch, bad):
    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as client:
        await client.prompt("hi")

        with pytest.raises(ValueError):
            await client.session.rename(bad)
        assert client.session.title is None


async def test_the_title_of_an_unnamed_session_is_none_and_never_raises(tmp_path):
    async with make(tmp_path) as client:
        assert client.session.title is None


async def test_the_model_can_be_asked_to_name_a_session_and_will_not_rename_one_that_has_a_title(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("Fix the parser", "Fix the parser", "A different title"))
    async with make(tmp_path) as client:
        await client.prompt("the parser crashes")

        assert await client.session.name_it() == "Fix the parser"
        assert await client.session.name_it() == "Fix the parser", "already named: the title stands"


async def test_a_manual_title_wins_while_the_model_is_naming_the_session(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def suggested_title(_request):
        entered.set()
        await release.wait()
        return "Suggested title"

    wire(monkeypatch, ScriptedModel("First answer", suggested_title))
    async with make(tmp_path) as client:
        await client.prompt("First question")
        naming = asyncio.create_task(client.session.name_it())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await client.session.rename("Manual title")
        finally:
            release.set()
            assert await asyncio.wait_for(naming, 2) == "Manual title"
        assert client.session.title == "Manual title"


async def test_a_fork_is_a_new_session_with_the_same_context_and_the_original_is_untouched(tmp_path, monkeypatch):
    model = wire(monkeypatch, ScriptedModel("first answer", "fork answer"))
    async with make(tmp_path) as client:
        original = client.session
        await original.prompt("shared question")
        fork = await original.fork()

        assert fork.id != original.id
        await fork.prompt("only in the fork")

        assert "shared question" in str(model.requests[1].messages)
        assert [m.text for m in await original.history() if m.role == "user"] == ["shared question"]
        assert [m.text for m in await fork.history() if m.role == "user"] == ["shared question", "only in the fork"]


async def test_forking_a_session_with_nothing_in_it_is_a_clear_error(tmp_path):
    async with make(tmp_path) as client:
        with pytest.raises(SessionNotFoundError):
            await client.session.fork()


async def test_exporting_writes_a_page_to_the_path_given_and_returns_it(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("an answer"))
    async with make(tmp_path) as client:
        await client.prompt("a question")
        target = tmp_path / "out" / "page.html"
        target.parent.mkdir()

        written = await client.session.export(target)

    assert written == target and "a question" in target.read_text(encoding="utf-8")
    assert "an answer" in target.read_text(encoding="utf-8")


async def test_exporting_to_a_place_that_cannot_be_written_is_an_error_not_a_hang(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    blocker = tmp_path / "a-file"
    blocker.write_text("not a folder")
    async with make(tmp_path) as client:
        await client.prompt("hi")

        with pytest.raises((OSError, ValueError)):
            await client.session.export(blocker / "page.html")


async def test_native_model_prefix_is_stable_across_sessions(tmp_path, monkeypatch):
    import json

    from zett_agent.messages import SystemMessage, UserMessage

    config = config_for(tmp_path, agents_md_enabled=True)
    (config.workspace / "AGENTS.md").write_text("Project instruction for the prefix test.", encoding="utf-8")
    monkeypatch.chdir(config.workspace)
    role = "You are the prefix test reviewer."
    model = wire(monkeypatch, ScriptedModel("first", "second"))
    async with zc.Client(config=config, system_prompt=role) as client:
        first = client.session
        await first.prompt("First question.")
        second = client.sessions.new()
        await second.prompt("Second question.")

        assert first.id != second.id
        a, b = model.requests
        assert a.messages[:-1] == b.messages[:-1]
        assert a.messages[:-1] and all(isinstance(m, SystemMessage) for m in a.messages[:-1])
        instructions = "\n".join(m.content for m in a.messages if isinstance(m, SystemMessage))
        assert "Project instruction for the prefix test." in instructions and role in instructions
        cwd = json.dumps(str(config.workspace.resolve()), ensure_ascii=False)
        assert f"Current working directory: {cwd}." in instructions
        assert "ZETTCODE_SESSION_ID" in instructions
        assert isinstance(a.messages[-1], UserMessage) and isinstance(b.messages[-1], UserMessage)
        assert a.tools == b.tools
        assert a.cache_key == first.id and b.cache_key == second.id
        for request in (a, b):
            assert first.id not in repr((request.messages, request.tools))
            assert second.id not in repr((request.messages, request.tools))
            assert "Your current session ID" not in instructions


# -- side questions and steering ------------------------------------------------------------------


async def test_a_side_question_sees_the_conversation_and_adds_nothing_to_it(tmp_path, monkeypatch):
    model = wire(monkeypatch, ScriptedModel("main", "the side reply", "next main"))
    async with make(tmp_path) as client:
        await client.prompt("the project is called Zeta")
        answer = await client.session.ask("what is the project called")
        await client.prompt("continue")

        assert answer == "the side reply"
        assert "Zeta" in str(model.requests[1].messages)
        assert "what is the project called" not in str(model.requests[2].messages)
        assert "the side reply" not in str(model.requests[2].messages)


@pytest.mark.parametrize("empty", ["", "  ", "\n"])
async def test_an_empty_side_question_is_refused(tmp_path, empty):
    async with make(tmp_path) as client:
        with pytest.raises(ValueError, match="empty"):
            await client.session.ask(empty)


async def test_a_side_question_can_be_streamed_and_still_adds_nothing_to_the_conversation(tmp_path, monkeypatch):
    from zettcode.sdk.events import TextDelta

    wire(monkeypatch, ScriptedModel("main", "the side reply", "next main"))
    async with make(tmp_path) as client:
        await client.prompt("the project is called Zeta")
        stream = client.session.ask_stream("what is the project called")
        written = [event.text async for event in stream if isinstance(event, TextDelta)]
        await client.prompt("continue")

        assert "".join(written) == "the side reply"
        assert stream.result is not None and stream.result.text == "the side reply"
        assert [m.text for m in await client.session.history() if m.role == "user"] == [
            "the project is called Zeta",
            "continue",
        ]


async def test_ephemeral_side_runs_beside_main_without_writing_or_dispatching(tmp_path, monkeypatch):
    from zettcode.engine.dialogue.side import ephemeral_session_id
    from zettcode.engine.storage.records import SAFE_SESSION_ID
    from zettcode.sdk.events import UsageUpdated
    from zettcode.sdk.types import Usage

    started, release = asyncio.Event(), asyncio.Event()

    async def hold(request):
        started.set()
        await release.wait()
        return "main done"

    model = wire(monkeypatch, ScriptedModel("saved answer", hold, "private answer", "another private answer"))
    async with make(tmp_path) as client:
        session = client.session
        await session.prompt("saved prompt")
        observed = []
        monkeypatch.setattr(client, "_stream_event", observed.append)
        main_events = []

        class Dispatcher:
            async def dispatch(self, event):
                main_events.append(event)

        client._agent.set_event_dispatcher(Dispatcher())
        main = asyncio.create_task(client.run("main in flight"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            store = client._agent.runtime.persistence
            path = store.session_path(session.id)
            before = path.read_bytes()
            usage = session.usage
            observed.clear()
            main_events.clear()
            async with session.side_stream("private question") as side:
                await asyncio.wait_for(anext(side), 5)
                with pytest.raises(SessionBusyError, match="side question"):
                    session.side_stream("second while running")
                assert not [event async for event in side if isinstance(event, UsageUpdated)]
                result = side.result
            assert result is not None and result.text == "private answer"
            assert result.usage == Usage()
            assert client.busy and session.usage == usage
            assert not observed and not main_events
            assert path.read_bytes() == before
            side_id = ephemeral_session_id(session.id)
            assert not SAFE_SESSION_ID.fullmatch(side_id)
            assert not (path.parent.parent / side_id).exists()
            request = model.requests[2]
            assert "saved prompt" in str(request.messages)
            assert {tool.name for tool in request.tools} == {"read_file", "glob", "grep"}
        finally:
            release.set()
            await main
        result = await session.side_stream("replacement")
        assert result.text == "another private answer"
        assert "private question" not in str(model.requests[3].messages)
        assert "private answer" not in str(model.requests[3].messages)
        assert not client.busy


async def test_ephemeral_side_omits_skill_catalog_and_loader(tmp_path, monkeypatch):
    model = wire(monkeypatch, ScriptedModel("main answer", "aside"))
    root = tmp_path / "skills"
    skill = root / "example-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: example-skill\ndescription: Example workflow\n---\nInstructions.\n")
    async with make(tmp_path, skills_enabled=True, skills_scope="workspace", skill_roots=(root,)) as client:
        await client.prompt("hello")
        await client.session.side_stream("explain")
    main, side = model.requests
    assert "read_skill" in {tool.name for tool in main.tools}
    assert "Example workflow" in str(main.messages)
    assert "read_skill" not in {tool.name for tool in side.tools}
    assert "Example workflow" not in str(side.messages)
    assert "read_skill" not in str(side.messages)


async def test_ephemeral_snapshot_omits_unfinished_tool_batches_and_hosted_tools(tmp_path, monkeypatch):
    from dataclasses import replace

    model = wire(monkeypatch, ScriptedModel("saved", "aside"))
    config = replace(models("scripted")[0], web_search=True)
    async with make(tmp_path, models=(config,)) as client:
        session = client.session
        await session.prompt("saved prompt")
        store = client._agent.runtime.persistence
        await store.append(session.id, "interrupted", asks_for(call("read_file", call_id="unfinished")))
        assert (await session.side_stream("explain")).text == "aside"
        main, side = model.requests
        assert main.server_tools and not side.server_tools
        assert "saved prompt" in str(side.messages)
        assert "unfinished" not in str(side.messages)


async def test_ephemeral_side_checks_the_named_sessions_lock(tmp_path, monkeypatch):
    model = wire(monkeypatch, ScriptedModel("saved answer", "aside"))
    async with make(tmp_path) as owner:
        await owner.prompt("saved prompt")
        async with make(tmp_path) as other:
            current = other.session
            locked = other._handle(owner.session.id)
            assert current.current and not current.locked and not locked.current
            with pytest.raises(SessionLockedError):
                await locked.side_stream("locked target")
            assert (await current.side_stream("local question")).text == "aside"
            assert current.current
            assert len(model.requests) == 2


async def test_ephemeral_side_leaves_main_tools_intact_and_holds_its_slot_during_close(tmp_path, monkeypatch):
    from zettcode.sdk.events import TextDelta

    closing, release = asyncio.Event(), asyncio.Event()

    class Model(ScriptedModel):
        async def stream(self, request):
            if "private question" not in str(request.messages):
                async for event in super().stream(request):
                    yield event
                return
            from zett_agent.model import ModelEvent

            yield ModelEvent.text("partial")
            await asyncio.Future()

    model = wire(monkeypatch, Model("main answer", "replacement answer"))
    async with make(tmp_path) as client:
        from contextlib import aclosing

        original = client._agent.side_stream

        async def hold_cleanup(session_id, text, **kwargs):
            try:
                async with aclosing(original(session_id, text, **kwargs)) as events:
                    async for event in events:
                        yield event
            finally:
                if text == "private question":
                    closing.set()
                    await release.wait()

        monkeypatch.setattr(client._agent, "side_stream", hold_cleanup)
        session = client.session
        async with session.side_stream("private question") as side:
            async for event in side:
                if isinstance(event, TextDelta):
                    break
            assert not client.busy
            assert (await client.run("main prompt")).text == "main answer"
            names = {tool.name for tool in model.requests[0].tools}
            assert {"write_file", "edit", "bash"} <= names
            assert not names & {"glob", "grep"}
            task = asyncio.create_task(side.aclose())
            try:
                await asyncio.wait_for(closing.wait(), 5)
                with pytest.raises(SessionBusyError, match="side question"):
                    session.side_stream("too early")
            finally:
                release.set()
                await task
        assert (await session.side_stream("replacement")).text == "replacement answer"


async def test_a_streamed_side_question_that_is_empty_is_refused_before_anything_starts(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as client:
        with pytest.raises(ValueError, match="empty"):
            client.session.ask_stream("  ")


async def test_a_side_question_is_not_a_conversation_and_does_not_leave_the_side_mode_on(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("a", "b", "c"))
    async with make(tmp_path) as client:
        await client.prompt("one")
        await client.session.ask("aside")
        await client.prompt("two")

        assert [m.text for m in await client.session.history() if m.role == "user"] == ["one", "two"]


async def test_steering_with_nothing_running_is_false_and_queues_nothing(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as client:
        assert client.session.steer("hurry") is None
        await client.prompt("go")
        assert client.session.steer("too late") is None


@pytest.mark.parametrize("blank", ["", "   "])
async def test_steering_with_a_blank_message_is_refused(tmp_path, monkeypatch, blank):
    gate = asyncio.Event()

    async def hold(request):
        await gate.wait()
        return "done"

    wire(monkeypatch, ScriptedModel(hold))
    async with make(tmp_path) as client:
        task = asyncio.create_task(client.run("slow"))
        await asyncio.sleep(0.05)

        assert client.session.steer(blank) is None
        gate.set()
        await task


@pytest.mark.parametrize("bad", [None, 5, b"x"])
async def test_steering_with_a_non_text_message_is_a_type_error(tmp_path, monkeypatch, bad):
    gate = asyncio.Event()

    async def hold(request):
        await gate.wait()
        return "done"

    wire(monkeypatch, ScriptedModel(hold))
    async with make(tmp_path) as client:
        task = asyncio.create_task(client.run("slow"))
        await asyncio.sleep(0.05)

        with pytest.raises(TypeError):
            client.session.steer(bad)
        gate.set()
        await task


@pytest.mark.parametrize("instructions", [None, "Review the changes without editing them."])
async def test_steering_a_running_request_is_accepted_and_reaches_the_model(tmp_path, monkeypatch, instructions):
    gate = asyncio.Event()
    started = asyncio.Event()

    async def first(request):
        started.set()
        await gate.wait()
        return asks_for(call("read_file", {"file_path": "x"}, call_id="r"))

    model = wire(monkeypatch, ScriptedModel(first, "adjusted"))
    async with make(tmp_path) as client:
        task = asyncio.create_task(client.run("start"))
        await asyncio.wait_for(started.wait(), 2.0)

        shown = "actually do it differently"
        accepted = client.session.steer(shown, instructions=instructions)
        gate.set()
        result = await task

    expected = f"{shown}\n\n{instructions}" if instructions else shown
    assert accepted == expected and result.text == "adjusted"
    steered = model.requests[1].messages[-1]
    assert steered.text == expected
    if instructions:
        assert steered.attributes["prompt"] == shown


@pytest.mark.parametrize("tool_boundary", [False, True])
async def test_pending_steering_messages_share_the_next_model_request(tmp_path, monkeypatch, tool_boundary):
    from zett_agent.messages import UserMessage

    gate = asyncio.Event()
    started = asyncio.Event()

    async def first(request):
        started.set()
        await gate.wait()
        return asks_for(call("read_file", {"file_path": "x"}, call_id="r")) if tool_boundary else "initial"

    model = wire(monkeypatch, ScriptedModel(first, "adjusted"))
    async with make(tmp_path) as client:
        task = asyncio.create_task(client.run("start"))
        await asyncio.wait_for(started.wait(), 2.0)
        assert client.session.steer("first direction") == "first direction"
        relayed = UserMessage(
            content="[from another session]\n\nsecond direction", attributes={"prompt": "second direction"}
        )
        assert client.session._steer_message(relayed) == relayed.text
        gate.set()
        result = await task

    assert result.text == "adjusted"
    assert len(model.requests) == 2, "all pending steering must be answered in one request, not separate turns"
    pending = model.requests[1].messages[-2:]
    assert [message.text for message in pending] == ["first direction", relayed.text]
    assert pending[1].attributes.get("prompt") == "second direction"


async def test_a_message_that_says_where_it_came_from_can_be_steered_as_it_is(tmp_path, monkeypatch):
    from zett_agent.messages import UserMessage

    gate = asyncio.Event()
    started = asyncio.Event()

    async def first(request):
        started.set()
        await gate.wait()
        return asks_for(call("read_file", {"file_path": "x"}, call_id="r"))

    model = wire(monkeypatch, ScriptedModel(first, "adjusted"))
    async with make(tmp_path) as client:
        task = asyncio.create_task(client.run("start"))
        await asyncio.wait_for(started.wait(), 2.0)

        message = UserMessage(content="[from another session]\n\nstop that", attributes={"prompt": "stop that"})
        taken = client.session._steer_message(message)
        gate.set()
        await task

    assert taken == message.text
    assert "from another session" in str(model.requests[1].messages), "the model reads who sent it"
    assert model.requests[1].messages[-1].attributes.get("prompt") == "stop that"


async def test_the_sdk_frames_a_message_from_another_session_when_it_steers(tmp_path, monkeypatch):
    gate = asyncio.Event()
    started = asyncio.Event()

    async def first(request):
        started.set()
        await gate.wait()
        return asks_for(call("read_file", {"file_path": "x"}, call_id="r"))

    model = wire(monkeypatch, ScriptedModel(first, "adjusted"))
    async with make(tmp_path) as client:
        task = asyncio.create_task(client.run("start"))
        await asyncio.wait_for(started.wait(), 2.0)

        taken = client.session._steer_incoming(IncomingMessage(sender_id="peer-1", sender="bob", text="stop that"))
        gate.set()
        await task

    assert taken is not None and taken.endswith("stop that"), "the run reports the message it read"
    read = str(model.requests[1].messages)
    assert "Another ZettCode session" in read, "the model reads where the message came from"
    assert 'send_message(to="peer-1"' in read, "and how to answer its sender"


async def test_messages_that_wait_are_one_turn_when_the_sdk_starts_it(tmp_path, monkeypatch):
    gate = asyncio.Event()
    started = asyncio.Event()

    async def first(request):
        started.set()
        await gate.wait()
        return asks_for(call("read_file", {"file_path": "x"}, call_id="r"))

    model = wire(monkeypatch, ScriptedModel(first, "adjusted", "merged"))
    async with make(tmp_path) as client:
        task = asyncio.create_task(client.run("start"))
        await asyncio.wait_for(started.wait(), 2.0)

        from zettcode.engine.inbox import Inbox
        from zettcode.messaging.relayed import Relayed

        inbox = client.inbox
        assert isinstance(inbox, Inbox)
        alice = Relayed(sender_id="id-alice", sender="alice", text="check the parser")
        bob = Relayed(sender_id="id-bob", sender="bob", text="and the lexer")
        inbox.deliver(alice.text, mode="followup", payload=alice)
        inbox.deliver(bob.text, mode="followup", payload=bob)

        gate.set()
        await task
        found = False
        for _ in range(500):
            if any("2 messages from other sessions" in str(request.messages) for request in model.requests):
                found = True
                break
            await asyncio.sleep(0.01)
        assert found, "the merged turn never started"

    read = str(model.requests[-1].messages)
    assert "2 messages from other sessions" in read
    assert 'send_message(to="id-alice"' in read and 'send_message(to="id-bob"' in read
    assert "check the parser" in read and "and the lexer" in read


async def test_a_waiting_message_with_a_payload_of_its_own_is_an_ordinary_prompt(tmp_path, monkeypatch):
    model = wire(monkeypatch, ScriptedModel("answered"))
    async with make(tmp_path) as client:
        from zettcode.engine.inbox import Inbox

        inbox = client.inbox
        assert isinstance(inbox, Inbox)
        inbox.deliver("just text", payload=object())

        for _ in range(500):
            if model.requests:
                break
            await asyncio.sleep(0.01)

    assert model.requests, "the prompt never started"
    read = str(model.requests[0].messages)
    assert "just text" in read
    assert "Another ZettCode session" not in read, "a payload of a plugin's own is not a relayed message"


async def test_a_message_with_nothing_running_is_not_steered(tmp_path, monkeypatch):
    from zett_agent.messages import UserMessage

    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as client:
        assert client.session._steer_message(UserMessage(content="stop that")) is None


async def test_a_steering_message_can_carry_a_picture_and_is_reported_by_the_text_it_was_built_with(
    tmp_path, monkeypatch
):
    from zett_agent.messages import ImageContent

    gate = asyncio.Event()
    started = asyncio.Event()

    async def first(request):
        started.set()
        await gate.wait()
        return asks_for(call("read_file", {"file_path": "x"}, call_id="r"))

    model = wire(monkeypatch, ScriptedModel(first, "adjusted"))
    async with make(tmp_path, models=models("eyes", multimodal=True)) as client:
        task = asyncio.create_task(client.run("start"))
        await asyncio.wait_for(started.wait(), 2.0)

        taken = client.session.steer("look at this", images=[zc.Image(b"\x89PNG", "image/png")])
        gate.set()
        await task

    assert taken == "look at this"
    steered = model.requests[1].messages[-1]
    assert any(isinstance(part, ImageContent) for part in steered.parts)


async def test_relay_and_steer_incoming_forward_pictures_on_multimodal_and_omit_with_model_note_on_text_only(
    tmp_path, monkeypatch
):
    from zett_agent.messages import ImageContent

    pic = zc.Image(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png")
    incoming = IncomingMessage(sender_id="im-hub", sender="im-hub", text="inspect this", via="user", images=(pic,))

    # 1. Multimodal model receives ImageContent via both Session.relay() and _steer_incoming().
    mm_dir = tmp_path / "mm"
    mm_dir.mkdir()
    mm_gate = asyncio.Event()
    mm_started = asyncio.Event()

    async def mm_first(request):
        mm_started.set()
        await mm_gate.wait()
        return asks_for(call("read_file", {"file_path": "x"}, call_id="r0"))

    mm_model = wire(monkeypatch, ScriptedModel("saw relay", mm_first, "saw steer"))
    async with make(mm_dir, models=models("eyes", multimodal=True)) as client:
        async with client.session.relay(incoming) as run:
            async for _ in run:
                pass
        mm_task = asyncio.create_task(client.run("start"))
        await asyncio.wait_for(mm_started.wait(), 2.0)
        assert client.session._steer_incoming(incoming) is not None
        mm_gate.set()
        await mm_task
    for req_idx in (0, 2):
        relayed_msg = mm_model.requests[req_idx].messages[-1]
        assert any(isinstance(part, ImageContent) for part in relayed_msg.parts)

    # 2. Text-only model omits ImageContent, adds a model-only note in framed text, and keeps display prompt clean.
    txt_dir = tmp_path / "txt"
    txt_dir.mkdir()
    gate = asyncio.Event()
    started = asyncio.Event()

    async def first(request):
        started.set()
        await gate.wait()
        return asks_for(call("read_file", {"file_path": "x"}, call_id="r"))

    txt_model = wire(monkeypatch, ScriptedModel("relayed text-only", first, "steered text-only"))
    async with make(txt_dir, models=models("plain", multimodal=False)) as client:
        async with client.session.relay(incoming) as run:
            async for _ in run:
                pass
        task = asyncio.create_task(client.run("start"))
        await asyncio.wait_for(started.wait(), 2.0)
        taken = client.session._steer_incoming(incoming)
        gate.set()
        await task
        history = await client.session.history()

    assert taken is not None
    for req_idx in (0, 2):
        sent_msg = txt_model.requests[req_idx].messages[-1]
        assert not any(isinstance(part, ImageContent) for part in sent_msg.parts)
        assert "1 picture(s) omitted" in sent_msg.text
        assert sent_msg.attributes.get("prompt") == "inspect this"
    user_texts = [m.text for m in history if m.role == "user"]
    assert user_texts.count("inspect this") >= 1
    assert all("picture(s) omitted" not in t for t in user_texts)


async def test_steering_another_session_than_the_running_one_is_false(tmp_path, monkeypatch):
    gate = asyncio.Event()

    async def hold(request):
        await gate.wait()
        return "done"

    wire(monkeypatch, ScriptedModel(hold))
    async with make(tmp_path) as client:
        other = client.session
        task = asyncio.create_task(client.run("slow"))
        await asyncio.sleep(0.05)
        stranger = type(other)(client, "some-other-session")

        assert stranger.steer("hey") is None
        gate.set()
        await task


# -- resuming an interrupted request --------------------------------------------------------------


async def test_a_session_that_finished_has_nothing_to_resume(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("done"))
    async with make(tmp_path) as client:
        await client.prompt("go")

        assert await client.session.resumable() is None
        with pytest.raises(NothingToDoError):
            await client.session.resume()


async def test_a_run_cut_short_can_be_picked_up_where_it_stopped(tmp_path, monkeypatch):
    never = asyncio.Event()

    async def stuck(request):
        await never.wait()
        return "never"

    model = wire(monkeypatch, ScriptedModel(stuck, "picked up"))
    async with make(tmp_path) as client:
        with pytest.raises(RunTimeoutError):
            await client.prompt("a task that gets interrupted", timeout=0.2)

        point = await client.session.resumable()
        assert isinstance(point, ResumeInfo) and point.description
        result = await client.session.resume()

    assert result.text == "picked up" and "a task that gets interrupted" in str(model.requests[1].messages)


async def test_resuming_a_session_with_no_messages_is_nothing_to_do_and_says_why(tmp_path):
    async with make(tmp_path) as client:
        with pytest.raises(NothingToDoError) as caught:
            await client.session.resume()

    assert str(caught.value)


@pytest.mark.parametrize("failure", [RuntimeError("provider down"), asyncio.CancelledError()])
async def test_resume_without_a_model_response_keeps_the_indexed_model_and_context(tmp_path, monkeypatch, failure):
    from zett_agent.model import ModelUsage

    from zettcode.engine import core as runtime_module

    providers = {
        "first": ScriptedModel(
            "done", RuntimeError("interrupted"), usage=ModelUsage(input_tokens=1600, cache_read_tokens=400)
        ),
        "second": ScriptedModel(failure, "continued", tokens=(2300, 40)),
    }
    monkeypatch.setattr(runtime_module, "_build_provider", lambda selected: providers[selected.model])
    async with make(tmp_path, models=models("first", "second")) as client:
        await client.prompt("first reply")
        with pytest.raises(RunError, match="interrupted"):
            await client.prompt("an unfinished turn")
        assert await client.session.resumable() is not None
        window = client.model.context_window

        client.use_model("second")
        if isinstance(failure, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await client.session.resume()
        else:
            with pytest.raises(RunError, match="provider down"):
                await client.session.resume()
        [row] = await client.sessions.list()
        assert (row.model, row.context_tokens, row.context_window) == ("first", 1600, window)
        assert row.cache_hit_rate == 0.25
        assert row.session_cache == SessionCache(400, 1600, 1, 1, True)

        await client.session.resume()
        [row] = await client.sessions.list()
        assert (row.model, row.context_tokens, row.context_window) == ("second", 2300, window)
        assert row.cache_hit_rate == 0.0
        assert row.session_cache == SessionCache(400, 3900, 2, 2, True)


async def test_session_cache_is_projected_from_the_index_without_rereading_the_list(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("done"))
    async with make(tmp_path) as client:
        await client.prompt("hello")
        [row] = await client.sessions.list()
        assert isinstance(row.session_cache, SessionCache)
        assert client.session_cache == row.session_cache

        def unreadable(session_id):
            assert session_id == client.session.id
            raise OSError("index unavailable")

        monkeypatch.setattr(client._agent.runtime.persistence, "session_cache", unreadable)
        assert client.session_cache is None
        assert (await client.sessions.list())[0].session_cache == row.session_cache


async def test_optional_index_failure_does_not_mask_a_failed_turn(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel(RuntimeError("provider failed"), "done"))
    async with make(tmp_path) as client:
        persistence = client._agent.runtime.persistence

        def fail_index(*args, **kwargs):
            raise LookupError("index service unavailable")

        monkeypatch.setattr(persistence, "set_model", fail_index)
        with pytest.raises(RunError, match="provider failed"):
            await client.prompt("fail")
        assert (await client.prompt("try again")).text == "done"


# -- context and compaction -----------------------------------------------------------------------


async def test_the_context_is_unknown_before_the_first_reply_and_measured_after(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("hello there"))
    async with make(tmp_path) as client:
        assert await client.session.context() is None
        await client.prompt("hi")
        report = await client.session.context()

    assert isinstance(report, ContextReport) and report.window > 0 and report.used > 0
    assert 0 < report.fraction < 1 and report.free == report.window - report.used
    assert {share.name for share in report.shares} >= {"User messages"}


async def test_the_context_of_a_resumed_session_is_measured_too(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("one"))
    async with make(tmp_path) as client:
        await client.prompt("hi")
        stored = client.session.id

    async with zc.Client(config=config_for(tmp_path), resume=stored) as again:
        report = await again.session.context()

    assert report is not None and report.used > 0


async def test_context_of_reads_a_stored_session_without_opening_or_switching(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("first reply", "second reply"))
    stored_context_in_python(monkeypatch)
    async with make(tmp_path) as client:
        first = client.session
        await first.prompt("hello")
        stored_id = first.id
        second = client.sessions.new()
        await second.prompt("another conversation")
        current_id = client.session.id
        assert current_id != stored_id

        runtime = client._agent.runtime

        def refuse(*args, **kwargs):
            raise AssertionError("the stored fast path must not switch, open, install or lock a session")

        with monkeypatch.context() as guard:
            guard.setattr(client.sessions, "open", refuse)
            guard.setattr(client._agent, "install_session", refuse)
            guard.setattr(type(runtime), "use_session", refuse)
            guard.setattr(type(runtime.session_locks), "claim", refuse)
            guard.setattr(client, "_switch_to", refuse)
            report = await client.sessions.context_of(stored_id)

        assert isinstance(report, ContextReport) and report.window > 0 and report.used > 0
        assert {share.name for share in report.shares} >= {"User messages"}
        assert client.session.id == current_id, "the current session is untouched"
        assert not client.busy

        # The full open path on this same runtime produces the identical breakdown.
        full = await (await client.sessions.open(stored_id)).context()
        assert report == full
        assert await client.sessions.context_of(f"  {stored_id}  ") == report
        assert client.session.id == stored_id


async def test_context_of_returns_none_when_the_stored_report_is_unavailable(tmp_path, monkeypatch):
    async with make(tmp_path) as client:
        assert await client.sessions.context_of("") is None
        assert await client.sessions.context_of("   ") is None
        assert await client.sessions.context_of("missing") is None
        assert await client.sessions.context_of("../escape") is None

        async def broken(session_id: str) -> None:
            raise RuntimeError("the file could not be measured")

        monkeypatch.setattr(client._agent, "stored_context_report", broken)
        assert await client.sessions.context_of("any-session") is None

        async def silent(session_id: str) -> None:
            return None

        monkeypatch.setattr(client._agent, "stored_context_report", silent)
        assert await client.sessions.context_of("any-session") is None


async def test_context_of_refuses_a_closed_client_and_a_missing_agent(tmp_path):
    from types import SimpleNamespace

    from zettcode.sdk.client import Sessions

    async with make(tmp_path) as client:
        pass
    with pytest.raises(ClientClosedError):
        await client.sessions.context_of("any-session")

    without_agent = SimpleNamespace(_check_open=lambda: None, _agent=None)
    assert await Sessions(without_agent).context_of("any-session") is None  # type: ignore[arg-type]


async def test_restored_context_uses_its_own_model_prompt_after_another_request(tmp_path, monkeypatch):
    from zettcode.config import ModelConfig

    wire(monkeypatch, ScriptedModel("first reply", "second reply"))
    config = config_for(
        tmp_path,
        models=(
            ModelConfig("one", system_prompt="Prompt for {model}."),
            ModelConfig("two", system_prompt="Other prompt."),
        ),
    )
    async with zc.Client(config=config) as client:
        await client.prompt("First conversation")
        stored = client.session.id
        client.sessions.new()
        client.use_model("two")
        await client.prompt("Unrelated conversation")
        await client.sessions.open(stored)
        runtime = client._agent.runtime
        messages, _ = runtime.context.assembled(stored)

    assert messages[0].content == "Prompt for one."
    assert "First conversation" in str(messages)
    assert "Unrelated conversation" not in str(messages)


async def test_compacting_replaces_the_older_messages_with_a_summary(tmp_path, monkeypatch):
    steps = []
    for number in range(6):
        steps.append(f"reply {number}")
    steps.append("SUMMARY of the work so far")
    steps.append("after")
    model = wire(monkeypatch, ScriptedModel(*steps))
    async with make(tmp_path) as client:
        for number in range(6):
            await client.prompt(f"question {number} " + "padding " * 30)

        compaction = await client.session.compact()

        assert isinstance(compaction, Compaction) and "SUMMARY" in compaction.summary
        assert compaction.compressed >= 1 and compaction.kept >= 0
        await client.prompt("what now")

    assert "SUMMARY of the work so far" in str(model.requests[-1].messages)


async def test_compacting_refreshes_the_context_count_and_context_report(tmp_path, monkeypatch):
    from zett_agent.events import AgentEventType

    steps = [f"reply {number}" for number in range(6)] + ["SUMMARY of the work so far"]
    wire(monkeypatch, ScriptedModel(*steps, tokens=(4_000, 20)))
    async with make(tmp_path) as client:
        for number in range(6):
            await client.prompt(f"question {number} " + "padding " * 30)
        before_usage = client.session.usage
        before_context = await client.session.context()
        assert before_usage.context_tokens == 4_000
        assert before_context is not None and before_context.used == 4_000
        dispatched = []

        class Dispatcher:
            async def dispatch(self, event):
                dispatched.append(event)

        client._agent.runtime.set_event_dispatcher(Dispatcher())
        compaction = await client.session.compact()

        after_usage = client.session.usage
        after_context = await client.session.context()
        assert compaction is not None
        assert after_usage.context_tokens < before_usage.context_tokens
        assert after_usage.requests == before_usage.requests, "a compaction is not a model call"
        assert client.measured_context_tokens == after_usage.context_tokens
        assert after_context is not None and after_context.used == after_usage.context_tokens
        assert after_context.used < before_context.used
        assert any(share.name == "Compaction summary" for share in after_context.shares)
        assert not any(share.name == "Assistant messages" and share.items == 6 for share in after_context.shares)
        updates = [
            event for event in dispatched if event.type is AgentEventType.CUSTOM and event.name == "session_usage"
        ]
        assert updates and updates[-1].payload["context_tokens"] == after_usage.context_tokens


async def test_the_history_of_a_compacted_session_starts_with_the_summary_not_a_user_message(tmp_path, monkeypatch):
    steps = [f"reply {number}" for number in range(6)] + ["SUMMARY of the work so far", "after"]
    wire(monkeypatch, ScriptedModel(*steps))
    async with make(tmp_path) as client:
        for number in range(6):
            await client.prompt(f"question {number} " + "padding " * 30)
        await client.session.compact()

        history = await client.session.history()

    assert history[0].role == "summary" and "SUMMARY of the work so far" in history[0].text
    assert [m.role for m in history].count("summary") == 1


async def test_the_full_history_of_a_compacted_session_keeps_what_was_folded_away(tmp_path, monkeypatch):
    steps = [f"reply {number}" for number in range(6)] + ["SUMMARY of the work so far", "after"]
    wire(monkeypatch, ScriptedModel(*steps))
    async with make(tmp_path) as client:
        for number in range(6):
            await client.prompt(f"question {number} " + "padding " * 30)
        await client.session.compact()
        await client.prompt("what now")

        working = await client.session.history()
        full = await client.session.history(full=True)

    typed = [m.text.split(" padding")[0] for m in full if m.role == "user"]
    assert typed == [f"question {n}" for n in range(6)] + ["what now"], "nothing the person said is lost"
    roles = [m.role for m in full]
    assert roles.count("summary") == 1
    marker = roles.index("summary")
    assert 0 < marker < roles.index("user", marker) < len(roles), "the summary stands where the compaction happened"
    assert len(full) > len(working), "the model's own list is the shorter one"
    assert [m.role for m in working].count("user") < 7


async def test_compacting_twice_in_a_row_says_it_is_already_compacted(tmp_path, monkeypatch):
    steps = [f"reply {n}" for n in range(6)] + ["a summary", "unused"]
    wire(monkeypatch, ScriptedModel(*steps))
    async with make(tmp_path) as client:
        for number in range(6):
            await client.prompt(f"question {number} " + "padding " * 30)
        await client.session.compact()

        with pytest.raises(NothingToDoError, match="Already compacted"):
            await client.session.compact()


async def test_compacting_a_session_with_almost_nothing_in_it_does_not_crash(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("only reply", "summary"))
    async with make(tmp_path) as client:
        await client.prompt("hi")

        result = await client.session.compact()

    assert result is None or isinstance(result, Compaction)


async def test_compacting_a_session_another_client_has_open_is_refused(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as owner:
        await owner.prompt("hi")
        async with zc.Client(config=config_for(tmp_path), resume=owner.session.id) as other:
            with pytest.raises(SessionLockedError):
                await other.session.compact()
            with pytest.raises(SessionLockedError):
                await other.session.rename("mine now")
            with pytest.raises(SessionLockedError):
                await other.prompt("write")


# -- reading a stored conversation and making it current, in two steps -----------------------------


async def test_reading_a_stored_conversation_changes_nothing_and_installing_it_makes_it_current(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("a1", "b1"))
    async with make(tmp_path) as client:
        first = client.session
        await first.prompt("alpha question")
        second = client.sessions.new()
        await second.prompt("beta question")

        stored = await client.sessions.read(first.id)

        assert client.session.id == second.id, "reading is not opening"
        assert stored.id == first.id and stored.records is not None
        assert stored.usage.requests == 1 and stored.title == first.title

        installed = client.sessions.install(stored)

        assert installed.id == first.id and client.session.id == first.id
        assert [m.text for m in await client.session.history() if m.role == "user"] == ["alpha question"]


async def test_open_is_a_read_and_an_install(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("a1", "b1"))
    async with make(tmp_path) as client:
        first = client.session
        await first.prompt("one")
        client.sessions.new()
        by_hand = client.sessions.install(await client.sessions.read(first.id))

        opened = await client.sessions.open(first.id)

        assert by_hand.id == opened.id == client.session.id


async def test_reading_a_session_that_is_not_there_says_so_and_a_run_in_progress_refuses_the_install(
    tmp_path, monkeypatch
):
    wire(monkeypatch, ScriptedModel("a1", "never"))
    async with make(tmp_path) as client:
        await client.prompt("hi")
        other = client.sessions.new()
        await other.prompt("hello")
        stored = await client.sessions.read(client.session.id)

        with pytest.raises(SessionNotFoundError):
            await client.sessions.read("no-such-session")
        with pytest.raises(SessionNotFoundError):
            await client.sessions.read("  ")
        async with client.prompt("again") as run:
            await run.__anext__()  # a run holds the client from its first event
            with pytest.raises(SessionBusyError):
                client.sessions.install(stored)


async def test_a_session_another_client_had_open_can_be_taken_back_once_it_lets_go(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("x"))
    async with make(tmp_path) as owner:
        await owner.prompt("hi")
        owner_id = owner.session.id
        async with zc.Client(config=config_for(tmp_path), resume=owner_id) as other:
            assert other.session.locked and other.session.retake() is False, "still somebody else's"

            await owner.aclose()

            assert other.session.retake() is True and not other.session.locked
            assert other.session.retake() is True, "and asking again changes nothing"


async def test_the_current_session_can_be_named_beside_a_run_but_another_one_cannot(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("a", "b"))
    async with make(tmp_path) as client:
        current = client.session
        await current.prompt("hi")
        other = client.sessions.new()
        await other.prompt("hello")
        async with client.prompt("again") as run:
            await run.__anext__()

            assert await other.rename("named while running") == "named while running"
            with pytest.raises(SessionBusyError):
                await current.rename("would switch to it")
