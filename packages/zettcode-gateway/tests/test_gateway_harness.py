"""Harness daemon threads in the gateway: their journal as chat, their groups, their live turns and their usage."""

from __future__ import annotations

import asyncio
import base64
import dataclasses

import pytest
from test_gateway_service import DAEMON, PEER, drained, make

from gateway_fakes import GATEWAY_ID, FakeBackend
from zettcode.gateway import service as service_module
from zettcode.gateway.service import GatewayError
from zettcode.sdk.errors import SessionNotFoundError
from zettcode.sdk.external_history import HistoryEvent, HistoryPage
from zettcode.sdk.types import (
    DIRECT_EMPTY,
    DIRECT_FAILED,
    DIRECT_UNFINISHED,
    IncomingMessage,
    SessionStatsInfo,
)
from zettcode.wire import SessionCache


def journal(turn: int, kind: str, **payload: object) -> HistoryEvent:
    return HistoryEvent(turn, kind, payload)


def user(text: str, *, sender: str = "web-gateway", via: str = "user", turn: int = 1, **extra: object) -> HistoryEvent:
    return journal(turn, "user", text=text, sender=sender, via=via, group=None, **extra)


def said(text: str, *, turn: int = 1) -> HistoryEvent:
    return journal(turn, "assistant", text=text)


def end(turn: int = 1, **payload: object) -> HistoryEvent:
    return HistoryEvent(turn, "end", {"text": None, "error": None, "interrupted": False, **payload})


def a_harness_daemon(
    backend: FakeBackend,
    session_id: str,
    work: str,
    *,
    requests: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_reads: int | None = None,
    cache_inputs: int | None = None,
    cache_scope: str = "thread",
    cache_from_start: bool = False,
    cache_measured: int = 0,
    cache_observed: int = 0,
) -> None:
    """Add a stopped harness daemon whose record carries the counters its adapter reported."""
    info = backend.add_daemon(session_id, work, name="codex", harness="codex", status="dead", online=False)
    cache = None
    if cache_reads is not None:
        cache = SessionCache(
            read_tokens=cache_reads,
            input_tokens=(input_tokens or 0) if cache_inputs is None else cache_inputs,
            measured_calls=cache_measured,
            observed_calls=cache_observed,
            from_start=cache_from_start,
            scope=cache_scope,
        )
    backend.daemon_list[session_id] = dataclasses.replace(
        info, requests=requests, input_tokens=input_tokens, output_tokens=output_tokens, session_cache=cache
    )


# -- the journal as the thread's conversation ------------------------------------------------------------------
async def test_a_harness_thread_reads_its_journal_for_preview_and_unread_over_many_pages(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    events = [
        user("run the tests"),
        said("first answer"),
        journal(1, "tool_call", call_id="c1", name="bash", arguments={"command": "pytest -q"}),
        journal(1, "tool_result", call_id="c1", text="3 passed"),
        said("second answer", turn=2),
        said("third answer", turn=3),
    ]
    backend.set_external_history(DAEMON, events, page_size=2, stamp=(1_700_000_123_456_789_000, 42))
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["harness"], view["kind"], view["preview"], view["unread"]) == ("codex", "daemon", "third answer", 0)
    assert view["updated_at"] == pytest.approx(1_700_000_123.456789), "the journal's mtime, in seconds"
    assert backend.external_asked == [
        (DAEMON, work, "codex", None, 200),
        (DAEMON, work, "codex", 400, 200),
        (DAEMON, work, "codex", 200, 200),
    ], "learned from the newest page back to the journal's start"

    asked = list(backend.external_asked)
    await gateway.refresh()
    assert backend.external_asked == asked, "a journal that did not move is not read again"

    backend.set_external_history(DAEMON, [*events, said("fourth answer", turn=4)], page_size=2)
    await gateway.refresh()
    view = gateway.threads()[0]
    assert view["preview"] == "fourth answer" and view["unread"] == 1

    await gateway.read(DAEMON)
    assert gateway.threads()[0]["unread"] == 0


def test_gateway_chat_renders_agy_mcp_send_message_as_reply_and_compaction_as_note():
    from zettcode.gateway.chat import items_of_events

    events = [
        user("inspect", images=[{"media_type": "image/png", "data": "abc"}]),
        journal(1, "compaction", text="Compacted older context."),
        journal(
            1,
            "tool_call",
            call_id="c1",
            name="mcp_zettcode-0123456789abcdef_send_message",
            arguments={"to": GATEWAY_ID, "message": "All checks passed."},
        ),
        journal(
            1,
            "tool_call",
            call_id="c2",
            name="mcp_zettcode-other_send_message",
            arguments={"to": GATEWAY_ID, "message": "Not AGY."},
        ),
    ]
    items = items_of_events(events, GATEWAY_ID, handle="web-gateway")
    assert items[0] == {"kind": "out", "text": "inspect"}
    assert items[1] == {"kind": "note", "text": "Compacted older context."}
    assert items[2] == {"kind": "reply", "text": "All checks passed."}
    assert items[3]["kind"] == "tool"


async def test_a_harness_bot_started_here_counts_what_it_says_as_unread(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")
    answer = await gateway.spawn({"workspace": work, "harness": "codex", "name": "codex"})
    started = answer["thread"]["id"]

    backend.set_external_history(started, [user("first words"), said("first words")])
    await gateway.refresh()

    view = next(view for view in gateway.threads() if view["id"] == started)
    assert (view["harness"], view["kind"], view["unread"], view["preview"]) == ("codex", "daemon", 1, "first words")


async def test_a_long_harness_journal_returns_its_end_unless_all_of_it_is_asked_for(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_external_history(DAEMON, [said(f"line {number}", turn=number + 1) for number in range(450)])
    await gateway.refresh()

    short = await gateway.thread(DAEMON)
    everything = await gateway.thread(DAEMON, everything=True)

    assert len(short["items"]) == 400 and short["truncated"]
    assert short["total"] == 400
    assert short["items"][0]["text"] == "line 50" and short["items"][-1]["text"] == "line 449"
    assert len(everything["items"]) == 450 and everything["total"] == 450 and not everything["truncated"]
    assert everything["items"][0]["text"] == "line 0"
    assert gateway.threads()[0]["preview"] == "line 449" and gateway.threads()[0]["unread"] == 0


async def test_a_harness_thread_reading_pages_past_the_item_limit_returns_the_newest_400_and_says_it_is_cut(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    events = [journal(1, "tool_result", call_id="oldest", text="no call")]
    for number in range(450):
        events.append(said(f"line {number}", turn=number + 1))
        if number % 3 == 2:
            events.append(journal(number + 1, "tool_result", call_id=f"gone{number}", text="no call"))
    backend.set_external_history(DAEMON, events, page_size=200)
    await gateway.refresh()

    short = await gateway.thread(DAEMON)
    everything = await gateway.thread(DAEMON, everything=True)

    assert len(short["items"]) == 400 and short["truncated"]
    assert short["total"] == 450, "three pages held 450 items; the page returns its last 400"
    assert short["items"][0]["text"] == "line 50" and short["items"][-1]["text"] == "line 449"
    assert len(everything["items"]) == 450 and everything["total"] == 450 and not everything["truncated"]
    assert everything["items"][0]["text"] == "line 0"


async def test_unread_in_a_long_harness_journal_stays_counted_while_the_chat_shows_the_last_page(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    events = [said(f"line {number}", turn=number + 1) for number in range(450)]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()

    backend.set_external_history(DAEMON, [*events, said("new one", turn=451), said("new two", turn=452)])
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 2

    opened = await gateway.thread(DAEMON)

    assert len(opened["items"]) == 400 and opened["truncated"]
    assert opened["unread_from"] == 398, "the two newest lines are the unread stretch"
    assert opened["items"][398]["text"] == "new one"
    assert opened["thread"]["unread"] == 2

    await gateway.read(DAEMON)
    assert gateway.threads()[0]["unread"] == 0
    assert (await gateway.thread(DAEMON))["unread_from"] is None


async def test_opening_a_working_harness_thread_whose_journal_was_never_learned_counts_the_whole_journal(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_status(DAEMON, "working")
    events = [said(f"line {number}", turn=number + 1) for number in range(450)]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()

    assert gateway.threads()[0]["preview"] == "", "a working thread nobody opened is not read"
    assert backend.external_asked == []

    opened = await gateway.thread(DAEMON)

    assert len(opened["items"]) == 400 and opened["truncated"]
    assert opened["unread_from"] is None, "the whole journal was counted for the baseline, so nothing looks unread"
    assert backend.external_asked, "the thread read its journal when it was opened"
    await gateway.refresh()
    view = gateway.threads()[0]
    assert view["preview"] == "line 449" and view["unread"] == 0

    backend.set_external_history(DAEMON, [*events, said("new one", turn=451)])
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 1
    opened = await gateway.thread(DAEMON)
    assert opened["unread_from"] == len(opened["items"]) - 1


async def test_learning_a_huge_harness_journal_stops_at_the_bound_and_asking_for_everything_reads_it_all(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(service_module, "JOURNAL_LEARN_EVENTS", 4)
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_external_history(DAEMON, [said(f"line {number}", turn=number + 1) for number in range(6)], page_size=2)
    await gateway.refresh()

    view = gateway.threads()[0]
    assert view["preview"] == "line 5" and view["unread"] == 0
    assert len(backend.external_asked) == 2, "the newest two pages (the bound's four events) are all that is learned"

    everything = await gateway.thread(DAEMON, everything=True)

    assert [item["text"] for item in everything["items"]] == [f"line {number}" for number in range(6)]
    assert everything["total"] == 6 and not everything["truncated"]
    assert everything["unread_from"] is None, "answers older than the learned window do not become unread"
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 0


async def test_a_harness_thread_with_an_empty_journal_shows_its_direct_turn_once_from_the_journal(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_external_history(DAEMON, [])
    await gateway.refresh()

    empty = await gateway.thread(DAEMON)
    assert empty["items"] == [] and empty["truncated"] is False and empty["thread"]["preview"] == ""

    sent = await gateway.send(DAEMON, "  run the tests \r\n")

    assert sent == {"to": "codex", "disposition": "started", "direct": True}
    assert backend.sent == [(DAEMON, "run the tests")], "the harness runs the text as typed, with no reply request"
    assert backend.direct_sent == [True]

    # The daemon journals its turn and then sends the same answer back to this gateway's inbox.
    backend.set_external_history(DAEMON, [user("run the tests"), said("All green."), end(text="All green.")])
    receipt = backend.inbound(DAEMON, "codex", "All green.")
    await gateway.refresh()

    assert receipt.accepted and not gateway._inbox.get(DAEMON), "the journal shows it, so no second copy is kept"
    opened = await gateway.thread(DAEMON)
    assert opened["items"] == [{"kind": "out", "text": "run the tests"}, {"kind": "in", "text": "All green."}]
    assert opened["total"] == 2 and not opened["truncated"]
    view = gateway.threads()[0]
    assert view["preview"] == "All green." and view["unread"] == 1


async def test_a_harness_journal_that_cannot_be_read_is_an_empty_conversation(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)

    for error in (OSError("disk is gone"), SessionNotFoundError("no journal"), ValueError("damaged record")):

        async def unreadable(*args: object, _error: BaseException = error, **kwargs: object) -> HistoryPage:
            raise _error

        backend.external_history = unreadable  # type: ignore[method-assign]
        backend.set_external_history(DAEMON, [])  # a moved stamp, so the refresh reads the journal again
        await gateway.refresh()

        view = gateway.threads()[0]
        assert (view["preview"], view["unread"]) == ("", 0), type(error).__name__
        assert (await gateway.thread(DAEMON))["items"] == []


async def test_a_journal_that_could_not_be_read_does_not_make_its_answers_unread_once_it_can(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    readable = backend.external_history

    async def broken(*args: object, **kwargs: object) -> HistoryPage:
        raise OSError("the journal is busy")

    backend.external_history = broken  # type: ignore[method-assign]
    backend.set_external_history(DAEMON, [])
    await gateway.refresh()

    assert gateway.threads()[0]["unread"] == 0 and DAEMON not in gateway._seen, "no baseline from a journal nobody read"

    await gateway.read(DAEMON)
    assert DAEMON not in gateway._seen, "marking read takes no baseline from a journal nobody could read"

    backend.external_history = readable  # type: ignore[method-assign]
    backend.set_external_history(DAEMON, [user("hi"), said("hello")])
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("hello", 0)


async def test_marking_read_while_a_journal_failed_its_first_look_waits_for_it_to_be_readable(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    readable = backend.external_history
    backend.set_external_history(DAEMON, [user("hi"), said("one"), said("two", turn=2), said("three", turn=3)])

    async def broken(*args: object, **kwargs: object) -> HistoryPage:
        raise OSError("the journal is busy")

    backend.external_history = broken  # type: ignore[method-assign]
    await gateway.refresh()
    backend.inbound(DAEMON, "codex", "from the inbox")
    await gateway.refresh()

    opened = await gateway.thread(DAEMON)
    assert opened["items"] == [{"kind": "in", "text": "from the inbox", "via": "agent", "sender": "codex"}]
    assert (opened["unread_from"], opened["thread"]["unread"]) == (0, 1)

    await gateway.read(DAEMON)
    assert DAEMON not in gateway._seen, "a journal that exists but failed to read takes no inbox baseline"

    backend.external_history = readable  # type: ignore[method-assign]
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("three", 0), "the repaired journal does not resurrect older answers"


async def test_marking_read_after_the_journal_stopped_reading_keeps_the_unread_it_counted(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    readable = backend.external_history
    events = [user("hi"), said("one"), said("two", turn=2)]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    await gateway.read(DAEMON)
    assert gateway._seen.get(DAEMON) == 2

    backend.set_external_history(DAEMON, [*events, said("three", turn=3), said("four", turn=4)])
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 2

    async def broken(*args: object, **kwargs: object) -> HistoryPage:
        raise OSError("the journal is busy")

    backend.external_history = broken  # type: ignore[method-assign]
    await gateway.thread(DAEMON)
    await gateway.read(DAEMON)
    assert gateway._seen.get(DAEMON) == 2, "a look that could not read the journal is not a baseline to mark read"

    backend.external_history = readable  # type: ignore[method-assign]
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("four", 2), "the answers already read stay read, the new ones stay"


async def test_marking_read_while_the_journal_is_unreadable_keeps_the_last_baseline(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    readable = backend.external_history
    events = [user("hi"), said("hello")]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    await gateway.read(DAEMON)

    events = [*events, user("again", turn=2), said("new", turn=2)]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 1

    async def broken(*args: object, **kwargs: object) -> HistoryPage:
        raise OSError("the journal is busy")

    backend.external_history = broken  # type: ignore[method-assign]
    backend.set_external_history(DAEMON, [*events, user("third", turn=3)])
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 0, "a journal that cannot be read says nothing"

    await gateway.read(DAEMON)

    backend.external_history = readable  # type: ignore[method-assign]
    backend.set_external_history(DAEMON, [*events, user("third", turn=3), said("newer", turn=3)])
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("newer", 2), "the answers since last read, not the read ones"


async def test_marking_read_while_the_journal_has_no_stamp_keeps_the_last_baseline(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    stamp = backend.external_stamp
    events = [user("hi"), said("hello")]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    await gateway.read(DAEMON)

    events = [*events, user("again", turn=2), said("new", turn=2)]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 1

    backend.external_stamp = lambda *args: None  # type: ignore[method-assign]
    await gateway.refresh()
    await gateway.read(DAEMON)

    backend.external_stamp = stamp  # type: ignore[method-assign]
    backend.set_external_history(DAEMON, [*events, user("third", turn=3), said("newer", turn=3)])
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("newer", 2), "the answers since last read, not the read ones"


@pytest.mark.parametrize("answers", [2, 450])
async def test_marking_a_working_harness_thread_read_keeps_the_baseline_the_thread_counted(tmp_path, answers):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_status(DAEMON, "working")
    backend.set_external_history(DAEMON, [said(f"line {number}", turn=number + 1) for number in range(answers)])
    await gateway.refresh()

    opened = await gateway.thread(DAEMON)
    assert opened["unread_from"] is None and gateway._seen.get(DAEMON) == answers

    await gateway.read(DAEMON)

    view = gateway.threads()[0]
    assert (view["unread"], view["preview"]) == (0, f"line {answers - 1}"), "what the thread counted stays read"


async def test_marking_read_while_the_journal_is_gone_with_an_inbox_message_keeps_the_last_baseline(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    stamp = backend.external_stamp
    events = [user("hi"), said("one"), said("two", turn=2)]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    await gateway.read(DAEMON)
    assert gateway._seen.get(DAEMON) == 2

    backend.external_stamp = lambda *args: None  # type: ignore[method-assign]
    await gateway.refresh()
    backend.inbound(DAEMON, "codex", "from the inbox")
    await gateway.refresh()
    await gateway.read(DAEMON)
    assert gateway._seen.get(DAEMON) == 2, "one message from the inbox does not lower the journal's baseline"

    backend.external_stamp = stamp  # type: ignore[method-assign]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("two", 0), "the old answers are still read"


async def test_opening_and_marking_a_journal_after_a_failed_look_keeps_the_count_it_knows(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    readable = backend.external_history
    events = [user("hi"), said("first", turn=1), said("second", turn=2)]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    await gateway.read(DAEMON)
    assert gateway._seen.get(DAEMON) == 2

    events = [*events, said("third", turn=3)]
    backend.set_external_history(DAEMON, events)

    async def broken(*args: object, **kwargs: object) -> HistoryPage:
        raise OSError("the journal is busy")

    backend.external_history = broken  # type: ignore[method-assign]
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 0, "a journal that cannot be read says nothing"

    backend.external_history = readable  # type: ignore[method-assign]
    opened = await gateway.thread(DAEMON)
    assert opened["items"][-1] == {"kind": "in", "text": "third"}
    assert opened["unread_from"] == len(opened["items"]) - 1, "the answer added since last read is still unread"

    await gateway.read(DAEMON)

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("third", 0), "marking read takes the whole journal's count"


async def test_a_journal_whose_read_failed_is_read_again_when_it_can_be(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    readable = backend.external_history
    events = [user("hi"), said("hello")]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    await gateway.read(DAEMON)

    events = [*events, user("again", turn=2), said("new", turn=2)]
    backend.set_external_history(DAEMON, events)

    async def broken(*args: object, **kwargs: object) -> HistoryPage:
        raise OSError("the journal is busy")

    backend.external_history = broken  # type: ignore[method-assign]
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 0, "a journal that cannot be read says nothing"

    backend.external_history = readable  # type: ignore[method-assign]
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("new", 1), "the stamp that failed is tried again, so nothing is hidden"


@pytest.mark.parametrize("cursors", [(5, 5), (5, 9)])
async def test_a_journal_cursor_that_does_not_move_back_stops_the_read(tmp_path, cursors):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_external_history(DAEMON, [])
    first, second = cursors
    asked: list[int | None] = []

    async def stuck(
        session_id: str, workspace: str, harness: str, *, before: int | None = None, limit: int = 200
    ) -> HistoryPage:
        asked.append(before)
        if len(asked) > 4:
            raise AssertionError("the cursor did not stop the read")
        if before is None:
            return HistoryPage((HistoryEvent(2, "assistant", {"text": "newer"}),), first)
        return HistoryPage((HistoryEvent(1, "assistant", {"text": "older"}),), second)

    backend.external_history = stuck  # type: ignore[method-assign]
    await gateway.refresh()
    opened = await gateway.thread(DAEMON, everything=True)

    assert asked == [None, first, None, first], "a refresh and an everything read each stop after one bad cursor"
    assert opened["items"] == [{"kind": "in", "text": "older"}, {"kind": "in", "text": "newer"}]
    assert opened["truncated"] is True


async def test_a_long_harness_journal_keeps_its_preview_when_the_newest_events_say_nothing(tmp_path, monkeypatch):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_external_history(DAEMON, [user("hi"), said("hello")])
    await gateway.refresh()
    assert gateway.threads()[0]["preview"] == "hello"

    monkeypatch.setattr(service_module, "JOURNAL_LEARN_EVENTS", 2)
    backend.set_external_history(
        DAEMON,
        [
            user("hi"),
            said("hello"),
            journal(2, "tool_result", call_id="x", text="no call"),
            journal(2, "tool_result", call_id="y", text="no call"),
        ],
        page_size=1,
    )
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("hello", 0), "the newest events are tools; the last words stay shown"


async def test_a_harness_thread_window_of_only_tools_keeps_the_last_words_as_preview(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    events = [user("hi"), said("hello")]
    events += [
        journal(2, "tool_call", call_id=f"c{number}", name="bash", arguments={"command": f"echo {number}"})
        for number in range(401)
    ]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()
    assert gateway.threads()[0]["preview"] == "hello"

    opened = await gateway.thread(DAEMON)
    everything = await gateway.thread(DAEMON, everything=True)

    assert len(opened["items"]) == 400 and opened["items"][0]["kind"] == "tool" and opened["truncated"]
    assert gateway.threads()[0]["preview"] == "hello", "a window of tools does not blank the last words"
    assert everything["items"][1] == {"kind": "in", "text": "hello"} and not everything["truncated"]


async def test_a_harness_answer_recorded_a_delta_at_a_time_is_one_chat_line_and_one_unread(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    events = [user("hi"), said("All "), said("green."), end(text="All green.")]
    backend.set_external_history(DAEMON, events)
    await gateway.refresh()

    assert gateway.threads()[0]["preview"] == "All green."
    await gateway.read(DAEMON)
    backend.set_external_history(DAEMON, [*events, user("again", turn=2), said("Hel", turn=2), said("lo", turn=2)])
    await gateway.refresh()

    view = gateway.threads()[0]
    assert (view["preview"], view["unread"]) == ("Hello", 1)
    assert (await gateway.thread(DAEMON))["items"][-1] == {"kind": "in", "text": "Hello"}


async def test_a_harness_thread_with_no_journal_falls_back_to_what_reached_the_gateway(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    await gateway.refresh()

    assert backend.external_asked == [], "a daemon with no journal has no stamp to read"
    backend.inbound(DAEMON, "codex", "a message from a daemon that keeps no journal")
    await gateway.refresh()

    opened = await gateway.thread(DAEMON)

    assert opened["items"] == [
        {"kind": "in", "text": "a message from a daemon that keeps no journal", "via": "agent", "sender": "codex"}
    ]
    assert opened["unread_from"] == 0 and not opened["truncated"]
    view = gateway.threads()[0]
    assert view["preview"] == "a message from a daemon that keeps no journal" and view["unread"] == 1

    await gateway.read(DAEMON)

    assert gateway.threads()[0]["unread"] == 0, "a thread with no journal marks what reached the inbox read"


@pytest.mark.parametrize("notice", [f"{DIRECT_FAILED}the model stopped", DIRECT_UNFINISHED, DIRECT_EMPTY])
async def test_a_direct_turn_that_failed_on_a_harness_bot_is_a_note_once_and_not_a_chat_line(tmp_path, notice):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_external_history(DAEMON, [user("run it")])
    await gateway.refresh()

    gateway._received(IncomingMessage(DAEMON, "codex", notice, via="agent"))
    opened = await gateway.thread(DAEMON)

    assert opened["items"] == [{"kind": "out", "text": "run it"}, {"kind": "note", "text": notice}]
    assert opened["total"] == 2
    assert [item["text"] for item in opened["items"]].count(notice) == 1, "shown once, not twice"
    assert gateway.threads()[0]["unread"] == 0, "a note is not something the session said"

    await gateway.send(DAEMON, "try again")
    assert all(item["kind"] != "note" for item in (await gateway.thread(DAEMON))["items"])


async def test_a_harness_thread_never_reads_the_native_store_and_serves_no_pictures(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", status="dead", online=False, harness="codex")
    image = base64.b64encode(b"\x89PNG\r\n\x1a\n fake").decode("ascii")
    backend.set_external_history(
        DAEMON,
        [
            journal(
                1,
                "user",
                text="look",
                sender="web-gateway",
                via="user",
                images=[{"media_type": "image/png", "data": image}],
            ),
            said("I see it."),
        ],
    )
    asked: list[tuple[str, str]] = []
    original_history, original_stamp, original_locked = backend.history, backend.stamp, backend.locked

    async def history(session_id: str, workspace: str) -> object:
        asked.append(("history", session_id))
        return await original_history(session_id, workspace)

    def stamp(session_id: str, workspace: str) -> tuple[int, int] | None:
        asked.append(("stamp", session_id))
        return original_stamp(session_id, workspace)

    def locked(session_id: str, workspace: str) -> bool:
        asked.append(("locked", session_id))
        return original_locked(session_id, workspace)

    backend.history = history  # type: ignore[method-assign]
    backend.stamp = stamp  # type: ignore[method-assign]
    backend.locked = locked  # type: ignore[method-assign]
    await gateway.refresh()
    opened = await gateway.thread(DAEMON)

    assert asked == [], "the journal is the conversation; the ZettCode store is not looked in"
    assert opened["items"] == [{"kind": "out", "text": "look"}, {"kind": "in", "text": "I see it."}]
    assert opened["thread"]["harness"] == "codex" and opened["thread"]["locked"] is False
    assert DAEMON not in gateway._pictures
    with pytest.raises(GatewayError) as refused:
        await gateway.picture(DAEMON, "0" * 20)
    assert refused.value.status == 404
    assert asked == [], "asking for a picture reads nothing either"


async def test_a_harness_peer_with_no_daemon_record_shows_its_journal_too(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_peer(PEER, "claude", workspace=work, harness="claude-code", direct=True)
    backend.set_external_history(PEER, [user("hello"), said("hi there")])
    await gateway.refresh()

    view = next(view for view in gateway.threads() if view["id"] == PEER)
    assert (view["kind"], view["harness"], view["preview"]) == ("session", "claude-code", "hi there")
    opened = await gateway.thread(PEER)
    assert opened["items"] == [{"kind": "out", "text": "hello"}, {"kind": "in", "text": "hi there"}]


# -- groups ----------------------------------------------------------------------------------------------------
async def test_a_harness_bot_in_a_group_is_invited_and_receives_group_messages(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_external_history(DAEMON, [])
    backend.graph_data["groups"] = [{"name": "team", "created": 1.0, "members": [], "last": None}]
    await gateway.refresh()

    invited = await gateway.invite_group("team", DAEMON)
    created = await gateway.create_group("review", [DAEMON])
    await gateway.join_group("team")
    sent = await gateway.send_group("team", "hello all")

    assert invited == {"group": "team", "member": DAEMON}
    assert created == {"group": "review", "members": [GATEWAY_ID, DAEMON]}
    assert backend.invited == [("team", DAEMON)]
    assert backend.created_groups == [("review", [GATEWAY_ID, DAEMON])]
    assert backend.group_sent == [("team", "hello all")]
    assert sent["delivered"] == [{"to": DAEMON[:4], "disposition": "queued"}]
    view = next(view for view in gateway.threads() if view["id"] == DAEMON)
    assert (view["kind"], view["harness"], "provider" in view) == ("daemon", "codex", False)
    assert not view["agent"], "a harness bot is a daemon thread, not a plugin external agent"

    # The daemon's journal records the group turn it ran and another member's words to the group.
    backend.set_external_history(
        DAEMON,
        [
            journal(1, "user", text="hello all", sender="web-gateway", via="user", group="team"),
            said("hi team", turn=1),
            journal(2, "user", text="status?", sender="fix-parser", via="agent", group="team", sender_id=PEER),
            said("all green", turn=2),
        ],
    )
    await gateway.refresh()
    opened = await gateway.thread(DAEMON)

    assert opened["items"] == [
        {"kind": "out", "text": "hello all"},
        {"kind": "in", "text": "hi team"},
        {"kind": "from", "text": "status?", "sender": "fix-parser", "via": "agent"},
        {"kind": "in", "text": "all green"},
    ]


# -- live turns ------------------------------------------------------------------------------------------------
async def test_a_live_harness_turn_streams_and_the_journal_is_read_before_the_live_one_goes(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", direct=True)
    backend.set_external_history(DAEMON, [])
    await gateway.refresh()
    queue = gateway.subscribe()
    drained(queue)

    backend.stream(DAEMON, "begin")
    backend.stream(DAEMON, "thinking")
    backend.stream(DAEMON, "tool", call_id="c1", name="bash", brief="pytest")
    backend.stream(DAEMON, "tool_end", call_id="c1", ok=True)
    backend.stream(DAEMON, "text", text="Hel")
    backend.stream(DAEMON, "text", text="lo")

    live = (await gateway.thread(DAEMON))["live"]
    assert live["text"] == "Hello" and live["thinking"] is False
    assert live["tools"] == [{"id": "c1", "name": "bash", "brief": "pytest", "ok": True}]
    kinds = [item["event"]["kind"] for item in drained(queue) if item["type"] == "stream"]
    assert kinds == ["begin", "thinking", "tool", "tool_end", "text", "text"]

    backend.set_external_history(DAEMON, [user("run it"), said("Done."), end(text="Done.")])
    backend.stream(DAEMON, "end")
    await asyncio.gather(*tuple(gateway._finishing))

    shown = await gateway.thread(DAEMON)
    assert shown["live"] is None
    assert shown["items"] == [{"kind": "out", "text": "run it"}, {"kind": "in", "text": "Done."}]
    seen = [(item["type"], item.get("event", {}).get("kind")) for item in drained(queue)]
    assert seen.index(("thread", None)) < seen.index(("stream", "end")), "the journal is read before the live one goes"


# -- usage -----------------------------------------------------------------------------------------------------
async def test_usage_counts_a_harness_daemons_record_once_in_its_row_its_group_and_the_total(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    a_harness_daemon(backend, DAEMON, work, requests=4, input_tokens=1000, output_tokens=200, cache_reads=750)
    native = "01native00"
    backend.add_daemon(native, work, name="native")
    backend.totals = {
        native: SessionStatsInfo(native, requests=2, input_tokens=500, output_tokens=100, cache_read_tokens=100)
    }
    backend.graph_data = {
        "sessions": [],
        "groups": [{"name": "team", "members": [GATEWAY_ID, DAEMON, native], "created": 1.0, "last": None}],
        "edges": [],
        "recent": [],
    }
    await gateway.refresh()

    body = await gateway.usage()

    assert backend.totals_asked == {work: [native]}, "the native ledger is not asked for a harness daemon"
    rows = {row["id"]: row for row in body["sessions"]}
    codex = rows[DAEMON]
    assert (codex["kind"], codex["requests"], codex["input_tokens"], codex["output_tokens"]) == ("daemon", 4, 1000, 200)
    assert (codex["cache_read_tokens"], codex["cache_rate"], codex["cache_input_tokens"]) == (750, 0.75, 1000)
    assert codex["reasoning_tokens"] == 0
    assert rows[native]["requests"] == 2 and rows[native]["cache_rate"] == pytest.approx(0.2)
    assert [row["id"] for row in body["sessions"]] == [DAEMON, native], "the bigger spender is first"

    team = body["groups"][0]
    assert (team["members"], team["measured"]) == (2, 2), "the gateway itself is never one of the members counted"
    assert (team["requests"], team["input_tokens"], team["output_tokens"]) == (6, 1500, 300)
    assert team["cache_read_tokens"] == 850 and team["cache_input_tokens"] == 1500
    assert team["cache_rate"] == pytest.approx(850 / 1500)
    assert body["total"] == {
        "requests": 6,
        "input_tokens": 1500,
        "output_tokens": 300,
        "cache_read_tokens": 850,
        "reasoning_tokens": 0,
        "cache_rate": pytest.approx(850 / 1500),
        "cache_input_tokens": 1500,
    }


async def test_a_harness_daemon_without_a_cache_snapshot_has_no_cache_rate_and_does_not_dilute_a_group(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    a_harness_daemon(backend, DAEMON, work, requests=2, input_tokens=800, output_tokens=50, cache_reads=None)
    native = "01native00"
    backend.add_daemon(native, work, name="native")
    backend.totals = {
        native: SessionStatsInfo(native, requests=1, input_tokens=1000, output_tokens=10, cache_read_tokens=900)
    }
    backend.graph_data = {
        "sessions": [],
        "groups": [{"name": "team", "members": [DAEMON, native], "created": 1.0, "last": None}],
        "edges": [],
        "recent": [],
    }
    await gateway.refresh()

    body = await gateway.usage()

    codex = next(row for row in body["sessions"] if row["id"] == DAEMON)
    assert (codex["requests"], codex["input_tokens"], codex["cache_rate"]) == (2, 800, None)
    assert (codex["cache_read_tokens"], codex["cache_input_tokens"]) == (0, 0), "no snapshot, so nothing is claimed"
    team = body["groups"][0]
    assert (team["input_tokens"], team["cache_input_tokens"]) == (1800, 1000)
    assert team["cache_rate"] == pytest.approx(0.9), "the cached share is over the input that was measured"
    assert body["total"]["cache_rate"] == pytest.approx(0.9) and body["total"]["input_tokens"] == 1800


async def test_a_harness_daemons_turn_cache_over_all_the_input_it_counts_is_measured_even_resumed(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    a_harness_daemon(
        backend,
        DAEMON,
        work,
        requests=None,
        input_tokens=1000,
        output_tokens=80,
        cache_reads=400,
        cache_scope="turn",
        cache_from_start=False,
        cache_measured=2,
        cache_observed=2,
    )
    await gateway.refresh()

    body = await gateway.usage()

    codex = body["sessions"][0]
    assert codex["requests"] == 0, "this adapter reports no call count yet"
    assert (codex["cache_read_tokens"], codex["cache_rate"], codex["cache_input_tokens"]) == (400, 0.4, 1000)


@pytest.mark.parametrize(("cache_reads", "cache_inputs"), [(300, 500), (900, 1100), (1200, 1000)])
async def test_a_harness_cache_snapshot_that_does_not_cover_the_rows_input_claims_no_share(
    tmp_path, cache_reads, cache_inputs
):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    a_harness_daemon(
        backend,
        DAEMON,
        work,
        requests=2,
        input_tokens=1000,
        output_tokens=50,
        cache_reads=cache_reads,
        cache_inputs=cache_inputs,
        cache_scope="turn",
        cache_from_start=False,
        cache_measured=1,
        cache_observed=2,
    )
    native = "01native00"
    backend.add_daemon(native, work, name="native")
    backend.totals = {native: SessionStatsInfo(native, requests=1, input_tokens=1000, cache_read_tokens=250)}
    backend.graph_data = {
        "sessions": [],
        "groups": [{"name": "team", "members": [DAEMON, native], "created": 1.0, "last": None}],
        "edges": [],
        "recent": [],
    }
    await gateway.refresh()

    body = await gateway.usage()

    codex = next(row for row in body["sessions"] if row["id"] == DAEMON)
    assert (codex["input_tokens"], codex["cache_read_tokens"], codex["cache_rate"]) == (1000, 0, None)
    assert codex["cache_input_tokens"] == 0, "a partial or mismatched snapshot is not divided by the row's input"
    team = body["groups"][0]
    assert (team["input_tokens"], team["cache_read_tokens"], team["cache_input_tokens"]) == (2000, 250, 1000)
    assert team["cache_rate"] == pytest.approx(0.25)
    assert body["total"]["cache_rate"] == pytest.approx(0.25)


async def test_usage_keeps_a_native_daemons_context_tokens_when_no_harness_thread_is_listed(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    info = backend.add_daemon(DAEMON, work, name="native")
    backend.daemon_list[DAEMON] = dataclasses.replace(info, context_tokens=32_000, context_window=128_000)
    await gateway.refresh()

    body = await gateway.usage()

    row = next(row for row in body["sessions"] if row["id"] == DAEMON)
    assert (row["context_tokens"], row["context_window"]) == (32_000, 128_000), "the dashboard ring reads the record"


async def test_a_harness_daemon_that_reported_nothing_and_a_harness_peer_without_a_record_are_rows_of_zeros(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", harness="codex", status="dead", online=False)
    backend.add_peer(PEER, "claude", workspace=work, harness="claude-code")
    await gateway.refresh()

    body = await gateway.usage()

    assert backend.totals_asked == {}, "neither harness thread is looked up in the native ledger"
    rows = {row["id"]: row for row in body["sessions"]}
    assert set(rows) == {DAEMON, PEER}
    for session_id in (DAEMON, PEER):
        assert (rows[session_id]["requests"], rows[session_id]["input_tokens"]) == (0, 0)
        assert (rows[session_id]["output_tokens"], rows[session_id]["reasoning_tokens"]) == (0, 0)
        assert rows[session_id]["cache_rate"] is None
    assert body["total"]["requests"] == 0 and body["total"]["cache_rate"] is None
