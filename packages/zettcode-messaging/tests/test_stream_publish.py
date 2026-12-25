"""What a running turn says to the sessions watching it: batched, ordered, and nothing at all when nobody watches."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from broker_helpers import Host, client_for, eventually, session
from zettcode.broker.protocol import MAX_STREAM
from zettcode.messaging.messenger import STREAM_BATCH, STREAM_CHUNK, Messenger
from zettcode.sdk.client import Client
from zettcode.sdk.events import ReasoningDelta, TextDelta, ToolFinished, ToolStarted
from zettcode.sdk.types import brief_of

ME = "01a10b75-aaaa-7000-8000-000000000001"
WATCHER = "02b20c86-bbbb-7000-8000-000000000002"


class Wire:
    """A stand-in for the broker client: whether anybody watches, and what was published."""

    def __init__(self, watched: bool = True) -> None:
        self.watched = watched
        self.published: list[dict[str, Any]] = []
        self.on_stream = None

    def publish(self, event: dict[str, Any]) -> None:
        self.published.append(event)


async def test_pieces_of_text_go_as_one_and_anything_else_sends_what_was_gathered_first():
    wire = Wire()
    messenger = Messenger(wire)  # type: ignore[arg-type]

    for piece in ("Hel", "lo", ", wor", "ld"):
        messenger.stream("text", text=piece)
    messenger.stream("tool", id="c1", name="bash", brief="ls")
    messenger.stream("text", text="after")
    await asyncio.sleep(STREAM_BATCH * 3)

    assert wire.published == [
        {"t": "text", "text": "Hello, world"},
        {"t": "tool", "id": "c1", "name": "bash", "brief": "ls"},
        {"t": "text", "text": "after"},
    ]


async def test_reasoning_is_said_once_without_its_content():
    wire = Wire()
    messenger = Messenger(wire)  # type: ignore[arg-type]

    for _ in range(5):
        messenger.stream("thinking", text="secret thoughts")
    messenger.stream("end")

    assert wire.published == [{"t": "thinking"}, {"t": "end"}]


async def test_nothing_is_gathered_or_sent_when_nobody_watches():
    wire = Wire(watched=False)
    messenger = Messenger(wire)  # type: ignore[arg-type]

    messenger.stream("text", text="x")
    messenger.stream("begin")
    await asyncio.sleep(STREAM_BATCH * 2)

    assert wire.published == [] and messenger._piece is None


def test_the_sdk_says_text_reasoning_and_tool_events_and_nothing_else():
    said: list[tuple[str, dict[str, Any]]] = []
    messenger = SimpleNamespace(
        client=SimpleNamespace(watched=True), stream=lambda kind, **fields: said.append((kind, fields))
    )
    client = SimpleNamespace()
    client._link = messenger  # the property the client reads, which the fake stands in for

    for event in (
        TextDelta("s", "hi"),
        ReasoningDelta("s", "hmm"),
        ToolStarted("s", "c1", "bash", {"command": "ls  -la"}),
        ToolFinished("s", "c1", "bash", "out", True),
    ):
        Client._stream_event(client, event)  # type: ignore[arg-type]

    assert said == [
        ("text", {"text": "hi"}),
        ("thinking", {}),
        ("tool", {"id": "c1", "name": "bash", "brief": "ls -la"}),
        ("tool_end", {"id": "c1", "ok": True}),
    ]
    assert brief_of({"command": "x" * 300}).endswith("...") and brief_of({}) == ""


async def test_a_long_burst_of_text_is_cut_into_lines_the_broker_will_pass_and_nothing_is_lost():
    wire = Wire()
    messenger = Messenger(wire)  # type: ignore[arg-type]
    burst = "x" * (STREAM_CHUNK * 2 + 10)

    messenger.stream("text", text=burst)
    messenger.stream("end")

    texts = [line["text"] for line in wire.published if line["t"] == "text"]
    assert [len(line) for line in texts] == [STREAM_CHUNK, STREAM_CHUNK, 10]
    assert "".join(texts) == burst
    assert wire.published[-1] == {"t": "end"}
    assert all(len(json.dumps(line)) <= MAX_STREAM for line in wire.published)


async def test_multibyte_text_is_cut_to_the_escaped_json_weight_and_reassembles_exactly():
    wire = Wire()
    messenger = Messenger(wire)  # type: ignore[arg-type]
    burst = "汉" * STREAM_CHUNK + "🙂" * 600 + 'quote " slash \\ newline\n tab\t nul\x00 ' + "tail"

    messenger.stream("text", text=burst)
    messenger.stream("end")

    assert wire.published[-1] == {"t": "end"}
    texts = [event["text"] for event in wire.published[:-1]]
    assert len(texts) > 1 and all(event["t"] == "text" for event in wire.published[:-1])
    assert all(len(text) <= STREAM_CHUNK for text in texts)
    assert all(len(json.dumps({"t": "text", "text": text})) <= MAX_STREAM for text in texts)
    assert "".join(texts) == burst


def test_escaped_weight_matches_what_a_character_weighs_in_json():
    from zettcode.messaging.messenger import _escaped_weight

    for char in ("a", '"', "\\", "\b", "\f", "\n", "\r", "\t", "\x00", "\x1f", "\x7f", "汉", "😀", "\ud800"):
        assert _escaped_weight(char) == len(json.dumps(char)) - 2, repr(char)


async def test_empty_text_sends_nothing_and_a_full_ascii_line_stays_one_line():
    wire = Wire()
    messenger = Messenger(wire)  # type: ignore[arg-type]

    messenger.stream("text", text="")
    messenger.stream("end")
    assert wire.published == [{"t": "end"}]

    wire.published.clear()
    line = "x" * STREAM_CHUNK
    messenger.stream("text", text=line)
    messenger.stream("end")
    assert wire.published == [{"t": "text", "text": line}, {"t": "end"}]


async def test_pending_multibyte_text_flushes_before_a_tool_and_thinking_is_still_one_marker():
    wire = Wire()
    messenger = Messenger(wire)  # type: ignore[arg-type]
    left, right = "汉" * 2000, "🙂" * 500

    messenger.stream("text", text=left)
    messenger.stream("text", text=right)
    messenger.stream("tool", id="c1", name="bash", brief="ls")
    messenger.stream("thinking", text="secret one")
    messenger.stream("thinking", text="secret two")
    messenger.stream("text", text="after")
    messenger.stream("end")

    events = wire.published
    pre_tool = events[:-4]
    assert len(pre_tool) > 1 and all(event["t"] == "text" for event in pre_tool)
    assert "".join(event["text"] for event in pre_tool) == left + right
    assert events[-4:] == [
        {"t": "tool", "id": "c1", "name": "bash", "brief": "ls"},
        {"t": "thinking"},
        {"t": "text", "text": "after"},
        {"t": "end"},
    ]
    assert all(len(json.dumps(event)) <= MAX_STREAM for event in events)


async def test_a_watched_long_multibyte_burst_reaches_the_watcher_under_the_broker_limit(tmp_path: Path):
    host = Host(tmp_path)
    await host.start()
    worker = Messenger(client_for(host.directory), workspace="/work/worker")
    worker.describe(ME, "Worker", busy=True)
    watcher = client_for(host.directory)
    watcher.set_session(session(WATCHER, "Watcher"))
    heard: list[tuple[str, dict[str, Any]]] = []
    watcher.on_stream = lambda session_id, event: heard.append((session_id, event))
    try:
        await worker.start()
        await watcher.start()
        assert await worker.client.wait_connected(3), worker.client.last_error
        assert await watcher.wait_connected(3), watcher.last_error
        await eventually(lambda: any(entry.session_id == ME for entry in watcher.roster), 3)
        watcher.watch(ME)
        await eventually(lambda: worker.client.watched, 3)

        burst = "汉字" * 1200 + "🙂" * 700 + 'quote " slash \\ newline\n tab\t nul\x00 ' + "ascii" * 250
        worker.stream("text", text=burst)
        worker.stream("end")

        def received() -> bool:
            mine = [event for session_id, event in heard if session_id == ME]
            texts = "".join(event.get("text", "") for event in mine if event.get("t") == "text")
            return texts == burst and any(event.get("t") == "end" for event in mine)

        await eventually(received, 3)
    finally:
        await worker.close()
        await watcher.close()
        await host.stop()

    mine = [event for session_id, event in heard if session_id == ME]
    texts = [event for event in mine if event.get("t") == "text"]
    assert len(texts) > 1
    assert all(len(event["text"]) <= STREAM_CHUNK for event in texts)
    assert all(len(json.dumps(event)) <= MAX_STREAM for event in texts)
    assert "".join(event["text"] for event in texts) == burst
    assert mine[-1] == {"t": "end"}


async def test_a_timer_left_by_a_turn_nobody_watches_any_more_does_not_hold_up_the_next():
    wire = Wire()
    messenger = Messenger(wire)  # type: ignore[arg-type]
    messenger.stream("text", text="a")
    wire.watched = False
    messenger.stream("text", text="b")
    wire.watched = True

    messenger.stream("text", text="c")
    await asyncio.sleep(STREAM_BATCH * 3)

    assert wire.published == [{"t": "text", "text": "c"}]
