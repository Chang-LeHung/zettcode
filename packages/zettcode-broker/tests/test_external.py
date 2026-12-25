"""The high-level external session: register, receive, answer, publish, and refuse a duplicate id."""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib

import httpx
import pytest

from broker_helpers import Host, Inbox, client_for, eventually, session
from zettcode.broker.client import BrokerClient
from zettcode.broker.external import (
    STREAM_BATCH,
    STREAM_CHUNK,
    ExternalConflict,
    ExternalNotConnected,
    ExternalPublisher,
    ExternalSession,
)
from zettcode.broker.files import read_note
from zettcode.broker.models import Incoming, Receipt, SendError, SessionInfo
from zettcode.broker.protocol import MAX_STREAM

A = "01a10b75-aaaa-7000-8000-000000000001"
B = "02b20c86-bbbb-7000-8000-000000000002"


@pytest.fixture
async def host(tmp_path: pathlib.Path):
    server = Host(tmp_path)
    await server.start()
    clients: list[BrokerClient] = []

    def track(client: BrokerClient) -> BrokerClient:
        clients.append(client)
        return client

    server.track = track  # type: ignore[attr-defined]
    try:
        yield server
    finally:
        for client in clients:
            await client.close()
        await server.stop()


async def sender(host, inbox: Inbox) -> BrokerClient:
    client = host.track(client_for(host.directory, on_message=inbox))  # type: ignore[attr-defined]
    client.set_session(session(B, "Sender"))
    await client.start()
    assert await client.wait_connected(3)
    assert await client.wait_registered(3)
    return client


async def test_an_external_session_registers_receives_and_replies(host):
    seen: list[Incoming] = []

    def handle(message: Incoming) -> Receipt:
        seen.append(message)
        return Receipt(True, disposition="started")

    async with ExternalSession(A, "Build bot", directory=host.directory, on_message=handle) as external:
        await eventually(lambda: external.handle)
        inbox = Inbox()
        other = await sender(host, inbox)

        delivered = await other.send(external.handle, "build failed")
        assert delivered.disposition == "started"

        await eventually(lambda: seen)
        assert seen[0].sender.handle == "sender"
        assert seen[0].text == "build failed"

        await external.reply(seen[0], "looking")
        assert inbox.messages[0].hops == seen[0].hops + 1


async def test_a_claude_harness_survives_status_relay_and_history_without_changing_permissions(host):
    inbox = Inbox()
    other = await sender(host, inbox)
    async with ExternalSession(A, "Reviewer", directory=host.directory, harness="claude-code") as claude:
        await claude.set_status("working")
        await eventually(lambda: any(peer.session_id == A and peer.status == "working" for peer in other.roster))
        peer = next(peer for peer in other.roster if peer.session_id == A)
        assert (peer.kind, peer.harness) == ("external", "claude-code")
        assert next(entry for entry in (await other.graph())["sessions"] if entry["session_id"] == A) == peer.to_wire()

        delivered = await other.send(A, "review this")
        assert delivered.to.harness == "claude-code"
        await claude.send(B, "review complete")
        assert (inbox.messages[0].sender.kind, inbox.messages[0].sender.harness) == ("external", "claude-code")
        assert inbox.messages[0].via == "external"

    messages, _ = await other.history()
    assert messages[0]["to"]["harness"] == messages[1]["from"]["harness"] == "claude-code"
    assert "harness" not in messages[0]["from"]
    assert "harness" not in messages[1]["to"]


async def test_external_session_manages_and_reads_groups_as_a_member(host):
    inbox = Inbox()
    other = await sender(host, inbox)
    async with ExternalSession(A, "Claude", directory=host.directory, kind="zettcode", harness="claude-code") as bot:
        await eventually(lambda: bot.handle)
        await other.manage_group("create", "private")
        with pytest.raises(SendError) as refused:
            await bot.manage_group("add", "private", [A])
        assert refused.value.reason == "denied"
        with pytest.raises(SendError) as refused:
            await bot.history(group="private")
        assert refused.value.reason == "denied"

        group = await bot.manage_group("create", "review", [B])
        assert group is not None and set(group.members) == {A, B}
        await bot.send_group("review", "group conversation")
        await bot.send(B, "direct conversation")
        group_messages, _ = await bot.history(group="review")
        direct_messages, _ = await bot.history(with_=B)
        assert [item["text"] for item in group_messages] == ["group conversation"]
        assert [item["text"] for item in direct_messages] == ["direct conversation"]
        assert await bot.manage_group("delete", "review") is None


async def test_a_string_from_a_handler_is_sent_back(host):
    async def handle(message: Incoming) -> str:
        return f"echo: {message.text}"

    async with ExternalSession(A, "Echo", directory=host.directory, on_message=handle) as external:
        await eventually(lambda: external.handle)
        inbox = Inbox()
        other = await sender(host, inbox)

        delivered = await other.send(external.handle, "ping")
        assert delivered.disposition == "queued"
        await eventually(lambda: inbox.messages)
        assert (inbox.messages[0].text, inbox.messages[0].hops) == ("echo: ping", 2)


async def test_the_default_handler_queues_and_receives(host):
    async with ExternalSession(A, "Queue", directory=host.directory) as external:
        await eventually(lambda: external.handle)
        other = await sender(host, Inbox())
        await other.send(external.handle, "queued")

        message = await asyncio.wait_for(external.receive(), 3)
        assert message.text == "queued"


async def test_two_external_sessions_are_two_roster_entries(host):
    async with (
        ExternalSession(A, "Build bot", directory=host.directory) as first,
        ExternalSession(B, "Alert bot", directory=host.directory) as second,
    ):
        await eventually(lambda: len(first.roster) == 2 and len(second.roster) == 2)
        assert {entry.session_id for entry in first.roster} == {A, B}
        assert first.handle != second.handle


async def test_a_closed_session_does_not_wait_or_change_status(host):
    session = ExternalSession(A, "Closed", directory=host.directory)
    await session.connect()
    await session.close()

    with pytest.raises(ExternalNotConnected):
        await session.receive()
    with pytest.raises(ExternalNotConnected):
        await session.set_status("working")
    with pytest.raises(ExternalNotConnected):
        await session.connect()


async def test_a_trusted_external_session_joins_and_writes_to_a_group(host):
    async with (
        ExternalSession(A, "Build bot", directory=host.directory) as first,
        ExternalSession(B, "Alert bot", directory=host.directory) as second,
    ):
        note = read_note(host.directory)
        assert note is not None
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{note.port}",
            headers={"Authorization": f"Bearer {note.token}"},
            trust_env=False,
        ) as owner:
            created = await owner.post("/groups", json={"action": "create", "name": "review", "members": [A]})
            assert created.status_code == 200
        await second.join_group("review")
        await eventually(lambda: [group.name for group in first.groups] == ["review"])
        await eventually(lambda: [group.name for group in second.groups] == ["review"])

        delivered = await first.send_group("review", "hello group", hops=2)
        assert [peer.handle for peer, _ in delivered.delivered] == ["alert-bot"]
        message = await asyncio.wait_for(second.receive(), 3)
        assert (message.group, message.text, message.hops) == ("review", "hello group", 3)


async def test_a_duplicate_id_is_reported(host):
    async with ExternalSession(A, "First", directory=host.directory):
        second = ExternalSession(A, "Second", directory=host.directory)
        with pytest.raises(ExternalConflict):
            await second.connect()
        await second.close()


async def test_a_missing_broker_is_reported(tmp_path):
    with pytest.raises(ExternalNotConnected):
        await ExternalSession(
            A, "Nowhere", directory=tmp_path, spawner=lambda path: None, connect_timeout=0.1
        ).connect()


async def test_an_async_handler_cannot_refuse_after_the_ack(host, caplog):
    async def handle(message: Incoming) -> Receipt:
        return Receipt(False, "not now")

    caplog.set_level(logging.WARNING, logger="zettcode.broker")
    async with ExternalSession(A, "Late", directory=host.directory, on_message=handle) as external:
        await eventually(lambda: external.handle)
        other = await sender(host, Inbox())

        delivered = await other.send(external.handle, "hello")
        assert delivered.disposition == "queued"
        await eventually(lambda: any(record.message == "external.late_receipt" for record in caplog.records))


async def test_a_handler_that_raises_is_refused(host):
    def handle(message: Incoming) -> None:
        raise RuntimeError("bad handler")

    async with ExternalSession(A, "Broken", directory=host.directory, on_message=handle) as external:
        await eventually(lambda: external.handle)
        other = await sender(host, Inbox())

        with pytest.raises(SendError, match="the handler failed"):
            await other.send(external.handle, "hello")


async def test_the_publisher_reports_a_broker_refusal(host):
    await sender(host, Inbox())

    async with ExternalPublisher("ci", directory=host.directory) as publisher:
        with pytest.raises(SendError) as caught:
            await publisher.send("@nobody", "hello")

    assert caught.value.reason == "unknown"


async def test_the_publisher_sends_without_registering(host):
    inbox = Inbox()
    receiver = await sender(host, inbox)

    async with ExternalPublisher("ci", directory=host.directory) as publisher:
        delivered = await publisher.send(receiver.session.session_id, "one way")

    assert delivered.disposition == "started"
    await eventually(lambda: inbox.messages)
    assert inbox.messages[0].text == "one way"
    assert inbox.messages[0].via == "external"


async def test_a_raw_message_reaches_a_direct_session_as_its_own_prompt_through_the_real_client(host):
    """The whole path: the page's external session -> the broker -> a real client that takes direct prompts."""
    got: list = []

    def take(message):
        got.append(message)
        return Receipt(True, disposition="started")

    daemon = host.track(client_for(host.directory, on_message=take))  # type: ignore[attr-defined]
    daemon.set_session(SessionInfo(session_id=B, title="daemon", workspace="/w", status="idle", direct=True))
    await daemon.start()
    assert await daemon.wait_connected(3)
    async with ExternalSession(A, "web", directory=host.directory) as web:
        await eventually(lambda: any(e.session_id == B for e in web.roster))
        sent = await web.send(B, "list the files", raw=True)
        await eventually(lambda: got)
        assert sent.direct is True
        assert got[0].direct is True and got[0].text == "list the files", "no frame, no wrapper"


async def test_an_external_session_that_takes_direct_prompts_is_sent_a_readers_text_untouched(host):
    seen: list[Incoming] = []

    def handle(message: Incoming) -> Receipt:
        seen.append(message)
        return Receipt(True, disposition="started")

    async with (
        ExternalSession(A, "Wrapped CLI", directory=host.directory, on_message=handle, direct=True) as cli,
        ExternalSession(B, "Page", directory=host.directory) as page,
    ):
        await eventually(lambda: cli.handle and page.handle)
        await eventually(lambda: any(peer.direct for peer in page.roster))

        delivered = await page.send(cli.handle, "你好", raw=True)

        assert delivered.direct is True, "the recipient said it runs a reader's text as its own prompt"
        await eventually(lambda: seen)
        assert seen[0].direct is True and seen[0].text == "你好"


async def test_an_ordinary_external_session_is_not_sent_raw_text(host):
    async with (
        ExternalSession(A, "Plain", directory=host.directory) as plain,
        ExternalSession(B, "Page", directory=host.directory) as page,
    ):
        await eventually(lambda: plain.handle and page.handle)

        delivered = await page.send(plain.handle, "hi", raw=True)

        assert delivered.direct is False


# -- streaming a turn to its watchers -------------------------------------------------------------


async def test_a_watched_external_session_streams_its_turn_events_in_order(host):
    async with (
        ExternalSession(A, "Worker", directory=host.directory) as worker,
        ExternalSession(B, "Watcher", directory=host.directory) as watcher,
    ):
        heard: list[tuple[str, dict[str, object]]] = []
        watcher.on_stream(lambda session_id, event: heard.append((session_id, event)))
        watcher.watch(worker.session_id)
        await eventually(lambda: worker.watched)

        worker.stream("begin")
        worker.stream("text", text="Hel")
        worker.stream("text", text="lo")
        worker.stream("thinking", text="secret thoughts")
        worker.stream("tool", id="c1", name="bash", brief="ls -la")
        worker.stream("tool_end", id="c1", ok=True)
        worker.stream("text", text="done")
        worker.stream("end")

        await eventually(lambda: len(heard) == 7)
        assert heard == [
            (A, {"t": "begin"}),
            (A, {"t": "text", "text": "Hello"}),
            (A, {"t": "thinking"}),
            (A, {"t": "tool", "id": "c1", "name": "bash", "brief": "ls -la"}),
            (A, {"t": "tool_end", "id": "c1", "ok": True}),
            (A, {"t": "text", "text": "done"}),
            (A, {"t": "end"}),
        ]


async def test_long_streamed_text_is_cut_into_chunks_the_broker_passes(host):
    async with (
        ExternalSession(A, "Worker", directory=host.directory) as worker,
        ExternalSession(B, "Watcher", directory=host.directory) as watcher,
    ):
        heard: list[dict[str, object]] = []
        watcher.on_stream(lambda _session_id, event: heard.append(event))
        watcher.watch(worker.session_id)
        await eventually(lambda: worker.watched)

        burst = "x" * (STREAM_CHUNK * 2 + 10)
        worker.stream("text", text=burst)
        await eventually(lambda: len(heard) == 3)

        assert [event["t"] for event in heard] == ["text", "text", "text"]
        pieces = [event["text"] for event in heard]
        assert all(isinstance(piece, str) for piece in pieces)
        assert [len(piece) for piece in pieces] == [STREAM_CHUNK, STREAM_CHUNK, 10]
        assert all(len(piece) <= STREAM_CHUNK for piece in pieces)
        assert "".join(piece for piece in pieces if isinstance(piece, str)) == burst


async def test_a_pending_text_piece_is_flushed_before_a_following_tool_event(host):
    async with (
        ExternalSession(A, "Worker", directory=host.directory) as worker,
        ExternalSession(B, "Watcher", directory=host.directory) as watcher,
    ):
        heard: list[dict[str, object]] = []
        watcher.on_stream(lambda _session_id, event: heard.append(event))
        watcher.watch(worker.session_id)
        await eventually(lambda: worker.watched)

        worker.stream("text", text="before the tool")
        assert worker._piece is not None, "the text is waiting for its batch timer"
        worker.stream("tool", id="c1", name="read", brief="notes.md")

        await eventually(lambda: len(heard) == 2)
        assert heard == [
            {"t": "text", "text": "before the tool"},
            {"t": "tool", "id": "c1", "name": "read", "brief": "notes.md"},
        ]


async def test_streaming_does_nothing_when_nobody_watches(host):
    async with (
        ExternalSession(A, "Worker", directory=host.directory) as worker,
        ExternalSession(B, "Watcher", directory=host.directory) as watcher,
    ):
        heard: list[tuple[str, dict[str, object]]] = []
        watcher.on_stream(lambda session_id, event: heard.append((session_id, event)))
        watcher.watch(worker.session_id)
        await eventually(lambda: worker.watched)
        watcher.unwatch(worker.session_id)
        await eventually(lambda: not worker.watched)

        worker.stream("begin")
        worker.stream("text", text="not sent")
        worker.stream("thinking")
        worker.stream("tool", id="c1", name="bash", brief="ls")
        worker.stream("tool_end", id="c1", ok=True)
        worker.stream("end")
        await asyncio.sleep(STREAM_BATCH * 3)

        assert heard == [] and worker._piece is None and worker._flush is None


async def test_close_drops_a_pending_piece_and_leaves_no_timer_behind(host):
    worker = ExternalSession(A, "Worker", directory=host.directory)
    watcher = ExternalSession(B, "Watcher", directory=host.directory)
    heard: list[dict[str, object]] = []
    try:
        await worker.connect()
        await watcher.connect()
        watcher.on_stream(lambda _session_id, event: heard.append(event))
        watcher.watch(worker.session_id)
        await eventually(lambda: worker.watched)

        worker.stream("text", text="pending when closed")
        assert worker._piece is not None and worker._flush is not None
        await worker.close()
        assert worker._piece is None and worker._flush is None and not worker.watched

        worker.stream("text", text="after close")
        await asyncio.sleep(STREAM_BATCH * 3)
        assert heard == [] and worker._piece is None and worker._flush is None
    finally:
        await worker.close()
        await watcher.close()


async def test_stream_before_connecting_is_a_no_op(tmp_path):
    session = ExternalSession(A, "Unconnected", directory=tmp_path)

    session.stream("begin")
    session.stream("text", text="nowhere")
    session.stream("end")

    assert session._piece is None and session._flush is None
    await session.close()


async def test_long_multibyte_text_is_cut_into_lines_the_broker_passes(host):
    async with (
        ExternalSession(A, "Worker", directory=host.directory) as worker,
        ExternalSession(B, "Watcher", directory=host.directory) as watcher,
    ):
        heard: list[dict[str, object]] = []
        watcher.on_stream(lambda _session_id, event: heard.append(event))
        watcher.watch(worker.session_id)
        await eventually(lambda: worker.watched)

        burst = "汉" * (STREAM_CHUNK + 10) + "😀" * STREAM_CHUNK
        worker.stream("text", text=burst)
        worker.stream("end")
        await eventually(lambda: heard and heard[-1]["t"] == "end")

        lines = heard[:-1]
        assert lines and all(event["t"] == "text" for event in lines)
        pieces = [event["text"] for event in lines]
        assert all(isinstance(piece, str) and piece for piece in pieces)
        assert all(len(piece) <= STREAM_CHUNK for piece in pieces)
        assert all(len(json.dumps(event)) <= MAX_STREAM for event in lines)
        assert "".join(piece for piece in pieces if isinstance(piece, str)) == burst


def test_escaped_weight_matches_what_a_character_weighs_in_json():
    from zettcode.broker.external import _escaped_weight

    for char in ("a", '"', "\\", "\b", "\f", "\n", "\r", "\t", "\x00", "\x1f", "\x7f", "汉", "😀", "\ud800"):
        assert _escaped_weight(char) == len(json.dumps(char)) - 2, repr(char)


async def test_long_text_full_of_escapes_is_cut_into_lines_the_broker_passes(host):
    async with (
        ExternalSession(A, "Worker", directory=host.directory) as worker,
        ExternalSession(B, "Watcher", directory=host.directory) as watcher,
    ):
        heard: list[dict[str, object]] = []
        watcher.on_stream(lambda _session_id, event: heard.append(event))
        watcher.watch(worker.session_id)
        await eventually(lambda: worker.watched)

        burst = 'line\n\t"\\\x00' * (STREAM_CHUNK // 2)
        worker.stream("text", text=burst)
        worker.stream("end")
        await eventually(lambda: heard and heard[-1]["t"] == "end")

        lines = heard[:-1]
        assert lines and all(event["t"] == "text" for event in lines)
        pieces = [event["text"] for event in lines]
        assert all(isinstance(piece, str) and piece for piece in pieces)
        assert all(len(piece) <= STREAM_CHUNK for piece in pieces)
        assert all(len(json.dumps(event)) <= MAX_STREAM for event in lines)
        assert "".join(piece for piece in pieces if isinstance(piece, str)) == burst


async def test_a_pending_piece_is_dropped_when_the_last_watcher_leaves(host, monkeypatch):
    from zettcode.broker import external as broker_external

    monkeypatch.setattr(broker_external, "STREAM_BATCH", 30.0)
    async with (
        ExternalSession(A, "Worker", directory=host.directory) as worker,
        ExternalSession(B, "Watcher", directory=host.directory) as watcher,
    ):
        heard: list[dict[str, object]] = []
        watcher.on_stream(lambda _session_id, event: heard.append(event))
        watcher.watch(worker.session_id)
        await eventually(lambda: worker.watched)

        worker.stream("text", text="pending when the watcher leaves")
        assert worker._piece is not None and worker._flush is not None
        watcher.unwatch(worker.session_id)
        await eventually(lambda: not worker.watched)
        worker.stream("end")

        assert worker._piece is None and worker._flush is None
        await asyncio.sleep(STREAM_BATCH * 3)
        assert heard == []
