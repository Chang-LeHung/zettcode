"""A stored session replays into the same rows the live event flow builds."""

from __future__ import annotations

from pathlib import Path

from zett_agent.events import AgentEvent, AgentEventType
from zett_agent.extensions.events import MessageTiming
from zett_agent.messages import (
    AssistantMessage,
    ImageBytesSource,
    ImageContent,
    TextContent,
    ToolCall,
    ToolMessage,
    UserMessage,
)

from zettcode.app.agent.conversation.projection import TranscriptProjector
from zettcode.app.agent.conversation.replay import replay, replay_window, window_start
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.engine.extensions.usage import session_usage
from zettcode.engine.storage import SessionStore


def _rows(transcript: Transcript) -> list[tuple[str, str]]:
    """Return each entry as ``(kind, text)``, the part a reader recognises."""
    return [(entry.kind, getattr(entry, "text", "")) for entry in transcript.entries]


async def test_a_replayed_edit_row_keeps_the_counts_it_was_phrased_with(tmp_path: Path):
    """The row is phrased from the call's arguments in both paths.

    A live call and a stored one carry the same arguments, so a resumed session
    must show the same `(+1 -3)`. A row that counted the lines only while the
    call was live would be exactly the difference the parity rule exists to
    prevent.
    """
    edits = [{"old_text": "a\nb\nc", "new_text": "one"}]
    store = SessionStore(tmp_path)
    await store.append("s", "req", UserMessage(content="tighten the parser"))
    await store.append(
        "s",
        "req",
        AssistantMessage(tool_calls=(ToolCall("call-1", "replace_in_file", {"path": "app.py", "edits": edits}),)),
    )
    await store.append(
        "s",
        "req",
        ToolMessage(tool_call_id="call-1", name="replace_in_file", content="Replaced 1 occurrence in app.py"),
    )

    replayed = replay(store.read("s"))

    tool_rows = [entry for entry in replayed.transcript.entries if getattr(entry, "kind", None) == "tool"]

    assert [(entry.title, entry.added, entry.removed) for entry in tool_rows] == [("Edit app.py", 1, 3)]


async def test_a_replayed_read_row_keeps_the_count_it_was_given(tmp_path: Path):
    """The count comes from the stored result, through the same hook the live path runs."""
    store = SessionStore(tmp_path)
    await store.append("s", "req", UserMessage(content="read the parser"))
    await store.append(
        "s",
        "req",
        AssistantMessage(tool_calls=(ToolCall("call-1", "read", {"path": "app.py"}),)),
    )
    await store.append(
        "s",
        "req",
        ToolMessage(tool_call_id="call-1", name="read", content="one\ntwo\nthree"),
    )

    replayed = replay(store.read("s"))

    rows = [entry for entry in replayed.transcript.entries if getattr(entry, "kind", None) == "tool"]
    assert [(entry.title, entry.lines) for entry in rows] == [("Read app.py", 3)]


async def test_replay_builds_the_rows_the_live_events_built(tmp_path: Path):
    """The two paths must agree, or a resumed session looks different from the run."""
    live = Transcript()
    projector = TranscriptProjector(live)
    projector.begin_turn("find the bug")
    await projector.dispatch(
        AgentEvent(
            AgentEventType.TOOL_STARTED,
            "s",
            tool_calls=(ToolCall("call-1", "read_file", {"path": "app.py"}),),
        )
    )
    await projector.dispatch(
        AgentEvent(
            AgentEventType.TOOL_COMPLETED,
            "s",
            tool_calls=(ToolCall("call-1", "read_file", {"path": "app.py"}),),
            message=ToolMessage(tool_call_id="call-1", name="read_file", content="one\ntwo"),
        )
    )
    await projector.dispatch(AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="Fixed it."))

    store = SessionStore(tmp_path)
    await store.append("s", "req", UserMessage(content="find the bug"))
    await store.append(
        "s",
        "req",
        AssistantMessage(tool_calls=(ToolCall("call-1", "read_file", {"path": "app.py"}),)),
    )
    await store.append("s", "req", ToolMessage(tool_call_id="call-1", name="read_file", content="one\ntwo"))
    await store.append("s", "req", AssistantMessage(content="Fixed it."))

    replayed = replay(store.read("s"))

    # The live transcript still holds its pinned wait row — a request is open
    # there — while a replayed one has no request in flight, so the turn's own
    # rows are what the two paths must agree on.
    assert _rows(live)[:-1] == _rows(replayed.transcript)
    assert live.entries[-1].kind == "wait"


# -- replaying only the window the transcript keeps ------------------------------


async def _long_session(tmp_path: Path, turns: int) -> SessionStore:
    """Return a store holding a session of ``turns`` turns, each with a tool round and an answer."""
    from zett_agent.model import ModelUsage

    store = SessionStore(tmp_path)
    for turn in range(turns):
        request = f"req-{turn}"
        await store.append("s", request, UserMessage(content=f"question {turn}"))
        call = ToolCall(f"call-{turn}", "read_file", {"path": f"module_{turn}.py"})
        await store.append(
            "s",
            request,
            AssistantMessage(reasoning=f"thinking about {turn}", tool_calls=(call,)),
            usage=ModelUsage(input_tokens=100 + turn, output_tokens=10),
        )
        await store.append("s", request, ToolMessage(tool_call_id=call.id, name="read_file", content=f"body {turn}"))
        await store.append(
            "s",
            request,
            AssistantMessage(content=f"answer {turn}"),
            usage=ModelUsage(input_tokens=200, output_tokens=20),
        )
    return store


def _shape(transcript: Transcript) -> list[tuple]:
    """Return what each entry looks like, without the ids that depend on how many came before."""
    from zettcode.plugin_api.presenters import _look_fields

    return [
        (
            str(entry.kind),
            *(
                getattr(entry, name)
                for name in _look_fields(type(entry))
                # The clock readings a restored row is stamped with differ run to run.
                if name not in {"markdown", "started_at", "duration"}
            ),
        )
        for entry in transcript.entries
    ]


async def test_a_long_branch_is_replayed_from_the_window_and_the_window_matches_a_full_replay(tmp_path: Path):
    """The entries a long session shows are the newest ones, and they are the same ones a full walk makes.

    The transcript drops its oldest entries past its cap, so walking the whole branch
    builds rows nobody will see. Starting where the kept entries begin must not change
    what the reader sees: the newest rows are identical to the ones a full replay ends
    with, and the usage the status line shows still counts every reply on the branch.
    """
    store = await _long_session(tmp_path, turns=120)
    session = store.read("s")

    windowed = replay(session, max_entries=40)
    full = replay(SessionStore(tmp_path).read("s"), max_entries=10_000)

    kept = windowed.transcript.entries
    assert len(kept) >= 40, "at least the entries the cap keeps"
    assert len(kept) < len(full.transcript.entries), "and not the whole branch"
    assert _shape(windowed.transcript)[-40:] == _shape(full.transcript)[-40:]
    assert windowed.usage == full.usage, "usage counts the replies before the window as well"
    assert windowed.usage.input_tokens > 0


async def test_the_lines_before_the_window_are_never_decoded(tmp_path: Path):
    """Skipping the old rows only pays if their messages are left as stored."""
    await _long_session(tmp_path, turns=120)
    session = SessionStore(tmp_path).read("s")
    assert not any(line.message.decoded for line in session.messages), "a read decodes nothing"

    replay(session, max_entries=40)

    lines = session.branch()
    decoded = [line.message.decoded for line in lines]
    assert decoded[-1] and decoded[-100], "the window's lines were decoded"
    assert not decoded[0] and not decoded[len(lines) // 4], "the old ones were not"
    assert decoded.count(True) < len(lines) // 2


async def test_a_branch_shorter_than_the_window_is_replayed_whole(tmp_path: Path):
    store = await _long_session(tmp_path, turns=5)

    windowed = replay(store.read("s"), max_entries=1024)
    full = replay(SessionStore(tmp_path).read("s"), max_entries=10_000)

    assert _shape(windowed.transcript) == _shape(full.transcript)
    assert len(windowed.transcript.entries) == 5 * 4


async def test_the_history_a_request_would_carry_is_still_the_whole_branch(tmp_path: Path):
    """The window is about what is shown; the messages the model gets are another matter."""
    store = await _long_session(tmp_path, turns=30)

    windowed = replay(store.read("s"), max_entries=10)
    full = replay(SessionStore(tmp_path).read("s"), max_entries=10_000)

    assert windowed.history == full.history
    assert len(windowed.history) == 30 * 4


async def test_the_window_follows_the_cap_the_transcript_was_given(tmp_path: Path):
    """A cap of five thousand restores more than the default cap of a thousand, not the same."""
    store = await _long_session(tmp_path, turns=400)  # 1600 entries

    small = replay(store.read("s"), max_entries=100)
    large = replay(SessionStore(tmp_path).read("s"), max_entries=3000)

    assert len(small.transcript.entries) < 300
    assert len(large.transcript.entries) == 1600


async def test_a_tool_result_whose_call_is_before_the_window_adds_no_row(tmp_path: Path):
    """The window may start between a call and its result; the orphan is dropped, not drawn."""
    store = await _long_session(tmp_path, turns=60)
    lines = store.read("s").branch()
    # Find a start that lands on a tool result, so its call sits just before the window.
    tool_result = next(
        index for index in range(len(lines) // 2, len(lines)) if isinstance(lines[index].message[0], ToolMessage)
    )

    from zettcode.app.agent.conversation import replay as replay_module

    original = replay_module.window_start
    replay_module.window_start = lambda lines, entries: tool_result
    try:
        replayed = replay(store.read("s"), max_entries=40)
    finally:
        replay_module.window_start = original

    tools = [entry for entry in replayed.transcript.entries if entry.kind == "tool"]
    assert all(entry.text.startswith("body ") for entry in tools), "no tool row is left without its result"


async def test_a_bot_task_snapshot_attached_to_a_user_turn_replays_the_text_the_reader_typed(tmp_path: Path):
    """The mutable task block is model-only context: the stored turn keeps it, the transcript shows what was typed."""
    store = SessionStore(tmp_path)
    snapshot = (
        "## Current Worktree Tasks\n"
        "(Attached automatically as current task context — not typed by the user.)\n"
        "- `t-00000001` [running] Fix bug"
    )
    content = f"Check the worker\n\n{snapshot}"
    await store.append(
        "s",
        "req",
        UserMessage(content=content, attributes={"prompt": "Check the worker", "bot_tasks": "digest-1"}),
    )

    replayed = replay(store.read("s"))

    assert [entry.text for entry in replayed.transcript.entries if entry.kind == "user"] == ["Check the worker"]
    assert [message.content for message in replayed.history] == [content], "the model still reads the attached snapshot"
    assert replayed.history[0].attributes["bot_tasks"] == "digest-1"


async def test_an_image_only_bot_turn_replays_an_empty_prompt_not_the_attached_snapshot(tmp_path: Path):
    """An image-only turn carries an empty ``prompt`` attribute; the transcript must not show the task block."""
    store = SessionStore(tmp_path)
    snapshot = (
        "## Current Worktree Tasks\n"
        "(Attached automatically as current task context — not typed by the user.)\n"
        "- `t-00000001` [running] Fix bug"
    )
    image = ImageContent(source=ImageBytesSource(data=b"\x89PNG\r\n\x1a\n" + b"0" * 8, media_type="image/png"))
    content = [image, TextContent(snapshot)]
    await store.append(
        "s",
        "req",
        UserMessage(content=content, attributes={"prompt": "", "bot_tasks": "digest-1"}),
    )

    replayed = replay(store.read("s"))

    assert [entry.text for entry in replayed.transcript.entries if entry.kind == "user"] == [""]
    assert [message.content for message in replayed.history] == [content]
    assert replayed.history[0].attributes["prompt"] == ""


# -- the window walk on its own -----------------------------------------------


def _timing(*, reasoning_ns: int | None = None) -> MessageTiming:
    """Return a stored timing record, optionally with a completed reasoning span."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    if reasoning_ns is None:
        return MessageTiming(started_at=now, completed_at=now, duration_ns=0)
    return MessageTiming(
        started_at=now,
        completed_at=now,
        duration_ns=reasoning_ns,
        reasoning_started_at=now,
        reasoning_completed_at=now,
        reasoning_duration_ns=reasoning_ns,
    )


#: One hosted search answer, as Anthropic records it in the answer's replay blocks.
_HOSTED_BLOCKS = (
    {"type": "server_tool_use", "id": "hosted-1", "name": "web_search", "input": {"query": "zettcode"}},
    {
        "type": "web_search_tool_result",
        "tool_use_id": "hosted-1",
        "content": [
            {"type": "web_search_result", "title": "Page", "url": "https://example.com/1", "encrypted_content": "x"}
        ],
    },
    {"type": "text", "text": "Here is the answer."},
)


async def _representative_session(tmp_path: Path) -> SessionStore:
    """Return a store holding every shape a replayed window has to agree on.

    A fork keeps an abandoned branch out of context, a checkpoint summarizes part of the
    active one, side exchanges are stored both watched and unwatched, and the replies carry
    reasoning, tool calls, an image, a relayed message, a hosted search block, and a stop reason.
    """
    from zett_agent.extensions.compaction import CompactedMessage
    from zett_agent.messages import ImageBytesSource, ImageContent, TextContent
    from zett_agent.model import ModelUsage
    from zett_agent.stop import StopInfo, StopReason

    from zettcode.engine.dialogue.side import ORIGIN, READER, SIDE, WATCHED, question
    from zettcode.messaging.relayed import Relayed

    store = SessionStore(tmp_path)
    sid = "s"
    await store.append(
        sid,
        "r1",
        UserMessage(
            content=[
                TextContent("look at this"),
                ImageContent(source=ImageBytesSource(data=b"\x89PNG\r\n\x1a\n", media_type="image/png")),
            ]
        ),
    )
    first = await store.append(
        sid,
        "r1",
        AssistantMessage(reasoning="thinking about it", tool_calls=(ToolCall("c1", "read_file", {"path": "a.py"}),)),
        timing=_timing(reasoning_ns=500_000_000),
        usage=ModelUsage(input_tokens=100, output_tokens=20, reasoning_tokens=5, cache_read_tokens=60),
    )
    await store.append(sid, "r1", ToolMessage(tool_call_id="c1", name="read_file", content="one\ntwo"))
    # This first answer sits on the branch the fork below abandons.
    await store.append(
        sid,
        "r1",
        AssistantMessage(content="abandoned hosted answer", provider="anthropic", replay_blocks=_HOSTED_BLOCKS),
        usage=ModelUsage(input_tokens=120, output_tokens=10),
    )
    # The fork restarts from the first reply, so everything below is the active branch.
    await store.append(
        sid,
        "r2",
        AssistantMessage(content="forked answer", provider="anthropic", replay_blocks=_HOSTED_BLOCKS),
        parent=first,
        timing=_timing(),
        usage=ModelUsage(input_tokens=80, output_tokens=9),
    )
    watched_tags = {SIDE: True, WATCHED: True, ORIGIN: READER}
    await store.append(sid, "side-1", question("watched side?"), tags=watched_tags)
    await store.append(
        sid,
        "side-1",
        AssistantMessage(content="watched side answer"),
        tags=watched_tags,
        usage=ModelUsage(input_tokens=40, output_tokens=8),
    )
    unwatched_tags = {SIDE: True, WATCHED: False, ORIGIN: "recap"}
    await store.append(sid, "side-2", question("unwatched side?", origin="recap"), tags=unwatched_tags)
    await store.append(
        sid,
        "side-2",
        AssistantMessage(content="unwatched side answer"),
        tags=unwatched_tags,
        usage=ModelUsage(input_tokens=30, output_tokens=4),
    )
    relayed = Relayed(sender_id="peer-1", sender="peer", text="relayed prompt")
    await store.append(
        sid,
        "r-relay",
        UserMessage(content="relayed prompt", attributes={"prompt": "relayed prompt", "relay": relayed.mark()}),
    )
    await store.append(
        sid,
        "r-relay",
        AssistantMessage(content="relayed answer"),
        usage=ModelUsage(input_tokens=50, output_tokens=6),
    )
    for index in range(40):
        await store.append(sid, f"pad-{index}", UserMessage(content=f"padding question {index}"))
        await store.append(
            sid,
            f"pad-{index}",
            AssistantMessage(content=f"padding answer {index}"),
            usage=ModelUsage(input_tokens=10 + index, output_tokens=2),
        )
    last_pad = store.read(sid).branch()[-1].id
    await store.append(sid, "r3", UserMessage(content="continue after padding"))
    await store.append(
        sid,
        "r3",
        AssistantMessage(
            content="stopped answer",
            tool_calls=(ToolCall("orphan-1", "read_file", {"path": "orphan.py"}),),
            stop=StopInfo(reason=StopReason.MAX_OUTPUT),
        ),
        usage=ModelUsage(input_tokens=90, output_tokens=12),
    )
    await store.checkpoint(sid, CompactedMessage(content="summary"), last_pad, 0)
    return store


async def test_replay_equals_window_selection_plus_replay_window_on_a_representative_branch(tmp_path: Path):
    """The two halves of the walk compose to the same transcript the full replay builds."""
    store = await _representative_session(tmp_path)
    session = store.read("s")
    branch = session.branch()

    for max_entries in (1, 5, 12, 64, 1024):
        replayed = replay(session, max_entries=max_entries)
        start = window_start(branch, max_entries, compactions=session.compactions)
        transcript = replay_window(branch[start:], compactions=session.compactions, max_entries=max_entries)

        assert _shape(transcript) == _shape(replayed.transcript)
        assert len(transcript.entries) == len(replayed.transcript.entries)
        assert replayed.usage == session_usage(branch)
        assert replayed.lines == branch
        if max_entries == 1:
            assert start > 0, "a small cap starts inside the branch rather than at its first line"

    # The representative branch really covers the shapes this pins: reasoning, tool rows,
    # hosted tools, images (through the user row), side rows, a relay, a stop notice and a fork.
    full = replay(session, max_entries=1024).transcript
    kinds = {entry.kind for entry in full.entries}
    assert {"user", "thinking", "tool", "answer", "notice", "relay"} <= kinds
    assert any(getattr(entry, "side", False) for entry in full.entries), "the watched side question is restored"
    assert not any("unwatched" in getattr(entry, "text", "") for entry in full.entries)
    assert not any("abandoned hosted answer" in getattr(entry, "text", "") for entry in full.entries)
    assert any("forked answer" in getattr(entry, "text", "") for entry in full.entries), "the fork is kept"
    assert sum(1 for entry in full.entries if entry.kind == "tool") >= 2, "a tool call row and the hosted search row"


async def test_replay_window_walks_only_the_lines_it_is_given(tmp_path: Path):
    """The helper selects nothing and sums nothing: a subset replays as that subset alone."""
    store = await _representative_session(tmp_path)
    session = store.read("s")
    branch = session.branch()

    empty = replay_window([])
    assert empty.entries == []

    tail = replay_window(branch[-2:])
    full = replay(session, max_entries=1024).transcript
    # The last two lines are the continuation after the padding: the user row, the answer,
    # its unfinished tool call (closed as skipped by the restored-tools pass) and the stop notice.
    assert _shape(tail) == _shape(full)[-4:]
    assert len(tail.entries) < len(full.entries)
    skipped = [entry for entry in tail.entries if entry.kind == "tool"]
    assert [entry.status for entry in skipped] == ["skipped"], "an unfinished stored call never stays running"
