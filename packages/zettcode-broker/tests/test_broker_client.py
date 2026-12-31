"""The client: connecting, registering, sending, receiving, and surviving a broker that comes and goes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from broker_helpers import Host, Inbox, RawPeer, Spawns, client_for, eventually, hold_lock, session
from zettcode.broker.client import BrokerClient, Incoming, Receipt, RosterEntry, SendError
from zettcode.broker.files import LOCK_FILE, NOTE_FILE, Note, write_note
from zettcode.broker.protocol import MAX_HOPS, MAX_TEXT, PROTOCOL_VERSION

A = "01a10b75-aaaa-7000-8000-000000000001"
B = "02b20c86-bbbb-7000-8000-000000000002"
C = "03c30d97-cccc-7000-8000-000000000003"


@pytest.fixture
async def host(tmp_path: Path):
    server = Host(tmp_path)
    await server.start()
    clients: list[BrokerClient] = []
    server.clients = clients  # type: ignore[attr-defined]
    yield server
    for client in clients:
        await client.close()
    await server.stop()


async def connected(host: Host, info, **options) -> BrokerClient:
    client = client_for(host.directory, **options)
    host.clients.append(client)  # type: ignore[attr-defined]
    client.set_session(info)
    await client.start()
    assert await client.wait_connected(3), client.last_error
    if info is not None:  # connected is not yet registered: the session is pushed just after the hello
        await eventually(lambda: any(e.session_id == info.session_id for e in host.broker.roster.entries()))
    return client


async def registered(client: BrokerClient, host: Host) -> None:
    await eventually(lambda: host.broker is not None and host.broker.roster.entries())


# -- connecting and registering -----------------------------------------------------------------------------


async def test_a_client_connects_registers_and_sees_the_roster(host):
    rosters: list[tuple[RosterEntry, ...]] = []
    client = await connected(host, session(A, "Alpha job"), on_roster=rosters.append)

    await eventually(lambda: client.roster)

    assert [e.handle for e in client.roster] == ["alpha-job"]
    assert rosters and rosters[-1][0].session_id == A
    assert client.connected and client.last_error is None


async def test_work_clocks_survive_real_broker_reconnect(host):
    from dataclasses import replace

    one = await connected(host, replace(session(A, "one"), status="working"))
    two = await connected(host, session(B, "two"))
    await eventually(lambda: any(e.session_id == A for e in two.others()))
    before = next(e for e in two.others() if e.session_id == A)
    assert before.work_started_at is not None and before.started_at is not None
    await host.stop()
    await eventually(lambda: not one.connected and not two.connected)
    await host.start()
    await eventually(lambda: one.connected and two.connected)
    await eventually(lambda: any(e.session_id == A for e in two.others()))
    after = next(e for e in two.others() if e.session_id == A)
    assert (after.started_at, after.work_started_at) == (before.started_at, before.work_started_at)


async def test_the_clients_own_session_is_not_among_the_others(host):
    one = await connected(host, session(A, "one"))
    two = await connected(host, session(B, "two"))
    await eventually(lambda: len(one.roster) == 2 and len(two.roster) == 2)

    assert [e.session_id for e in one.others()] == [B]
    assert [e.session_id for e in two.others()] == [A]


async def test_a_session_set_before_connecting_is_registered_on_connecting(host):
    client = client_for(host.directory)
    host.clients.append(client)
    client.set_session(session(A, "early bird"))

    await client.start()
    await client.wait_connected(3)

    await eventually(lambda: [e.title for e in host.broker.roster.entries()] == ["early bird"])


async def test_a_client_with_no_session_stays_connected_but_unregistered(host):
    client = client_for(host.directory)
    host.clients.append(client)
    await client.start()
    await client.wait_connected(3)

    await asyncio.sleep(0.05)

    assert client.connected and host.broker.roster.entries() == []


async def test_the_title_and_status_follow_the_session(host):
    client = await connected(host, session(A, "old"))

    client.set_session(session(A, "new name", "working"))

    await eventually(lambda: [(e.title, e.status) for e in host.broker.roster.entries()] == [("new name", "working")])


async def test_a_burst_of_changes_ends_with_the_last_one_at_the_broker(host):
    client = await connected(host, session(A, "t0"))

    for n in range(1, 30):
        client.set_session(session(A, f"t{n}", "working" if n % 2 else "idle"))

    await eventually(lambda: [e.title for e in host.broker.roster.entries()] == ["t29"])
    assert host.broker.roster.entries()[0].status == "working"


async def test_switching_to_another_session_moves_the_registration(host):
    client = await connected(host, session(A, "first"))

    client.set_session(session(B, "second"))

    await eventually(lambda: [e.session_id for e in host.broker.roster.entries()] == [B])


async def test_clearing_the_session_unregisters_without_disconnecting(host):
    client = await connected(host, session(A, "x"))
    await registered(client, host)

    client.set_session(None)

    await eventually(lambda: host.broker.roster.entries() == [])
    assert client.connected


async def test_a_second_process_holding_the_same_session_is_told_so_and_it_clears_when_it_moves_on(host):
    notices: list[str | None] = []
    first = await connected(host, session(A, "mine"))
    second = await connected(host, session(A, "also mine"), on_conflict=notices.append)

    await eventually(lambda: second.conflict)
    assert "already registered" in notices[-1] and first.conflict is None

    second.set_session(session(B, "my own"))
    await eventually(lambda: second.conflict is None)
    assert notices[-1] is None


# -- sending and receiving -----------------------------------------------------------------------------------


async def test_a_message_goes_from_one_client_to_another_and_the_answer_says_what_happened(host):
    inbox = Inbox(Receipt(True, "", "queued"))
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "Receiver Two"), on_message=inbox)
    await eventually(lambda: [e.handle for e in sender.others()])

    delivered = await sender.send("receiver-two", "hello there", hops=1, via="agent", mode="followup")

    assert delivered.disposition == "queued" and delivered.to.handle == "receiver-two"
    (message,) = inbox.messages
    assert (message.text, message.hops, message.via, message.mode) == ("hello there", 2, "agent", "followup")
    assert message.sender.session_id == A and message.sender.handle == "sender"


async def test_a_message_that_says_nothing_about_a_mode_steers_and_an_unknown_mode_is_refused(host):
    inbox = Inbox()
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "receiver"), on_message=inbox)
    await eventually(lambda: [e.handle for e in sender.others()])

    await sender.send("receiver", "hello")

    assert inbox.messages[0].mode == "steer"
    with pytest.raises(SendError) as refused:
        await sender.send("receiver", "hello", mode="later")
    assert refused.value.reason == "invalid" and len(inbox.messages) == 1


def test_a_delivery_with_a_mode_this_version_does_not_know_is_held_as_a_follow_up():
    seen: list[Incoming] = []

    def take(incoming: Incoming) -> Receipt:
        seen.append(incoming)
        return Receipt(True, "", "queued")

    client = BrokerClient(on_message=take)
    wire = {
        "session_id": A,
        "handle": "alpha",
        "title": "",
        "workspace": "/w",
        "status": "idle",
        "kind": "zettcode",
    }
    client.set_session(session(B))
    line = {"recipient_session_id": B, "from": wire, "text": "hi", "hops": 1, "via": "agent", "mode": "teleport"}

    client._deliver(line)

    assert seen[-1].mode == "followup", "the safe half, not the disruptive one"

    line.pop("mode")
    client._deliver(line)

    assert seen[-1].mode == "steer", "a peer that says nothing means the protocol's default"


@pytest.mark.parametrize("immediate", [False, True])
async def test_zero_request_timeout_accepts_only_an_already_completed_reply(immediate):
    client = BrokerClient(request_timeout=0)
    ack = {"op": "done"}
    delivered = asyncio.Event()

    class Wire:
        async def send(self, raw):
            reply = client._replies[json.loads(raw)["n"]]

            def deliver():
                if not reply.done():
                    reply.set_result(ack)
                delivered.set()

            if immediate:
                deliver()
            else:
                asyncio.get_running_loop().call_soon(deliver)

    client._ws = Wire()
    if immediate:
        assert await client._tell({"op": "leave"}) == ack
    else:
        with pytest.raises(asyncio.TimeoutError):
            await client._tell({"op": "leave"})
    await delivered.wait()
    assert not client._replies


async def test_a_send_right_after_connecting_waits_for_the_registration_it_depends_on(host, monkeypatch):
    inbox = Inbox()
    await connected(host, session(B, "receiver"), on_message=inbox)
    original = BrokerClient._tell

    async def slowly(self, line):
        await asyncio.sleep(0.3)
        return await original(self, line)

    monkeypatch.setattr(BrokerClient, "_tell", slowly)
    sender = client_for(host.directory)
    host.clients.append(sender)  # type: ignore[attr-defined]
    sender.set_session(session(A, "sender"))
    await sender.start()
    assert await sender.wait_connected(3)
    assert not any(e.session_id == A for e in host.broker.roster.entries()), "the registration is still in flight"
    await eventually(lambda: [e.handle for e in sender.others()])

    delivered = await sender.send("receiver", "as soon as connected")

    assert delivered.to.handle == "receiver" and inbox.messages[-1].text == "as soon as connected"


async def test_a_message_a_reader_typed_says_so(host):
    inbox = Inbox()
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=inbox)

    await sender.send("target", "typed by a person", via="user")

    assert inbox.messages[0].via == "user" and inbox.messages[0].hops == 1


async def test_a_refusal_carries_the_reason_to_the_sender(host):
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=Inbox(Receipt(False, "inbox full (8 waiting)")))

    with pytest.raises(SendError) as refused:
        await sender.send("target", "hi")

    assert refused.value.reason == "rejected" and "inbox full" in str(refused.value)


async def test_a_session_whose_handler_raises_refuses_and_stays_connected(host):
    def broken(incoming: Incoming) -> Receipt:
        raise RuntimeError("bug in the shell")

    sender = await connected(host, session(A, "sender"))
    target = await connected(host, session(B, "target"), on_message=broken)

    with pytest.raises(SendError) as refused:
        await sender.send("target", "hi")

    assert refused.value.reason == "rejected" and "RuntimeError" in str(refused.value)
    assert target.connected, "one bad handler does not cost the session its connection"


async def test_a_session_that_takes_no_messages_says_so(host):
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "deaf"))

    with pytest.raises(SendError) as refused:
        await sender.send("deaf", "hi")

    assert refused.value.reason == "rejected" and "not taking messages" in str(refused.value)


async def test_a_message_to_a_session_that_is_not_there_says_which_names_were_tried(host):
    sender = await connected(host, session(A, "sender"))

    with pytest.raises(SendError) as refused:
        await sender.send("ghost", "hi")

    assert refused.value.reason == "unknown" and "ghost" in str(refused.value)


async def test_a_message_to_oneself_is_refused(host):
    sender = await connected(host, session(A, "me"))

    with pytest.raises(SendError) as refused:
        await sender.send("me", "hi")

    assert refused.value.reason == "self"


@pytest.mark.parametrize("text", ["", "   ", "\n\n", "\x1b[0m"])
async def test_an_empty_message_is_refused_before_it_is_sent(host, text):
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=Inbox())

    with pytest.raises(SendError) as refused:
        await sender.send("target", text)

    assert refused.value.reason == "empty"


async def test_a_message_too_long_is_refused_before_it_is_sent(host):
    sender = await connected(host, session(A, "sender"))
    inbox = Inbox()
    await connected(host, session(B, "target"), on_message=inbox)

    with pytest.raises(SendError) as refused:
        await sender.send("target", "x" * (MAX_TEXT + 1))

    assert refused.value.reason == "too_long" and inbox.messages == []


async def test_the_chain_limit_reaches_the_sender_as_a_loop_error(host):
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=Inbox())

    with pytest.raises(SendError) as refused:
        await sender.send("target", "again", hops=MAX_HOPS)

    assert refused.value.reason == "loop"


async def test_text_with_a_lone_surrogate_is_sent_with_a_replacement_instead_of_failing(host):
    inbox = Inbox()
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=inbox)

    await sender.send("target", "broken \ud800 paste")

    assert inbox.messages[0].text == "broken \ufffd paste"


async def test_unicode_and_newlines_arrive_exactly(host):
    inbox = Inbox()
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=inbox)
    text = "第一行\n  second\twith tab\n\U0001f600 emoji — dash"

    await sender.send("target", text)

    assert inbox.messages[0].text == text


async def test_several_sends_at_once_are_each_answered_to_the_right_caller(host):
    inbox = Inbox(lambda incoming: Receipt(True, "", f"got {incoming.text}"))
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=inbox)

    results = await asyncio.gather(*(sender.send("target", f"m{n}") for n in range(10)))

    assert sorted(r.disposition for r in results) == sorted(f"got m{n}" for n in range(10))


async def test_a_handler_runs_on_the_loop_and_messages_are_handled_one_at_a_time_in_order(host):
    order: list[str] = []

    def handler(incoming: Incoming) -> Receipt:
        order.append(incoming.text)
        return Receipt(True, "", "started")

    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=handler)

    for n in range(6):
        await sender.send("target", f"n{n}")

    assert order == [f"n{n}" for n in range(6)]


# -- not connected -------------------------------------------------------------------------------------------


async def test_sending_without_a_connection_fails_at_once_and_says_offline(tmp_path: Path):
    client = client_for(tmp_path)

    with pytest.raises(SendError) as refused:
        await client.send("anyone", "hi")

    assert refused.value.reason == "offline"


async def test_sending_after_close_is_offline(host):
    client = await connected(host, session(A, "a"))
    await client.close()

    with pytest.raises(SendError) as refused:
        await client.send("b", "hi")

    assert refused.value.reason == "offline" and not client.connected


async def test_closing_is_quick_idempotent_and_leaves_no_task_behind(host):
    before = {t for t in asyncio.all_tasks() if not t.done()}
    client = await connected(host, session(A, "a"))

    await asyncio.wait_for(client.close(), 1)
    await asyncio.wait_for(client.close(), 1)
    await asyncio.sleep(0.05)

    leaked = [t for t in asyncio.all_tasks() if not t.done() and t not in before and "pytest" not in repr(t).lower()]
    assert [t for t in leaked if "BrokerClient" in repr(t) or "_supervise" in repr(t) or "_read_loop" in repr(t)] == []


async def test_a_client_that_is_closed_does_not_come_back(host):
    client = await connected(host, session(A, "a"))
    await client.close()

    await client.start()
    await asyncio.sleep(0.2)

    assert not client.connected


async def test_closing_while_still_trying_to_connect_is_quick(tmp_path: Path):
    client = client_for(tmp_path, spawn_wait=30)
    await client.start()
    await asyncio.sleep(0.1)

    await asyncio.wait_for(client.close(), 1)


# -- the broker comes and goes -------------------------------------------------------------------------------


async def test_when_the_broker_dies_the_client_says_so_and_empties_the_roster(host):
    rosters: list[int] = []
    client = await connected(host, session(A, "a"), on_roster=lambda r: rosters.append(len(r)))
    await eventually(lambda: client.roster)

    await host.stop()

    await eventually(lambda: not client.connected)
    assert client.roster == () and rosters[-1] == 0


async def test_a_client_reconnects_to_a_new_broker_and_registers_what_the_session_is_now(host):
    client = await connected(host, session(A, "before"))
    await host.stop()
    await eventually(lambda: not client.connected)
    client.set_session(session(A, "changed while offline", "working"))

    await host.start()

    await eventually(lambda: client.connected)
    await eventually(
        lambda: [(e.title, e.status) for e in host.broker.roster.entries()] == [("changed while offline", "working")]
    )


async def test_messages_work_again_after_a_reconnect(host):
    inbox = Inbox()
    sender = await connected(host, session(A, "sender"))
    await connected(host, session(B, "target"), on_message=inbox)
    await host.stop()
    await eventually(lambda: not sender.connected)

    await host.start()
    await eventually(lambda: sender.connected and any(e.handle == "target" for e in sender.others()))

    await sender.send("target", "after the restart")
    assert inbox.messages[-1].text == "after the restart"


async def test_a_send_in_flight_when_the_broker_dies_fails_instead_of_hanging(host):
    sender = await connected(host, session(A, "sender"))
    silent = await RawPeer.connect(host.broker.port, token=host.token)  # takes a delivery and never answers it
    try:
        await silent.register(B, "silent")
        pending = asyncio.ensure_future(sender.send("silent", "hi"))
        await silent.waiting()

        await host.stop()

        with pytest.raises(SendError) as failed:
            await asyncio.wait_for(pending, 3)
        assert failed.value.reason == "lost" and "may or may not" in str(failed.value)
    finally:
        await silent.close()


async def test_a_stale_note_pointing_at_nothing_starts_a_broker(tmp_path: Path):
    write_note(tmp_path, Note(pid=1, port=1, token="stale", version=PROTOCOL_VERSION))
    host = Host(tmp_path)
    spawns = Spawns(host)
    client = client_for(tmp_path, spawner=spawns, spawn_wait=2)
    client.set_session(session(A, "a"))
    try:
        await client.start()

        assert await client.wait_connected(5)
        assert len(spawns.calls) == 1
    finally:
        await client.close()
        await host.stop()


async def test_with_no_note_at_all_a_broker_is_started_and_joined(tmp_path: Path):
    host = Host(tmp_path)
    spawns = Spawns(host)
    client = client_for(tmp_path, spawner=spawns, spawn_wait=2)
    try:
        await client.start()

        assert await client.wait_connected(5)
        assert spawns.calls == [tmp_path]
    finally:
        await client.close()
        await host.stop()


async def test_a_broker_that_is_already_there_is_not_started_again(host):
    spawns = Spawns()
    client = client_for(host.directory, spawner=spawns)
    host.clients.append(client)  # type: ignore[attr-defined]
    await client.start()

    assert await client.wait_connected(3)
    assert spawns.calls == []


async def test_a_broker_that_cannot_be_started_is_retried_slowly_and_reported(tmp_path: Path):
    spawns = Spawns(fail=True)
    client = client_for(tmp_path, spawner=spawns, spawn_wait=0.1, backoff=(0.02,))
    try:
        await client.start()
        await asyncio.sleep(0.5)

        assert not client.connected and "could not start the session broker" in (client.last_error or "")
        assert len(spawns.calls) == 1, (
            "not once per attempt: a broker that dies at once must not be restarted in a loop"
        )
    finally:
        await client.close()


async def test_a_note_with_the_wrong_token_is_refused_and_a_corrected_note_is_picked_up(tmp_path: Path):
    host = Host(tmp_path)
    await host.start()
    write_note(tmp_path, Note(pid=1, port=host.broker.port, token="not the token", version=PROTOCOL_VERSION))
    client = client_for(tmp_path)
    client.set_session(session(A, "a"))
    try:
        await client.start()
        await asyncio.sleep(0.3)
        assert not client.connected

        write_note(tmp_path, Note(pid=1, port=host.broker.port, token=host.token, version=PROTOCOL_VERSION))

        assert await client.wait_connected(3)
    finally:
        await client.close()
        await host.stop()


async def test_a_note_that_vanishes_while_connected_does_not_disturb_the_connection(host):
    client = await connected(host, session(A, "a"))

    (host.directory / NOTE_FILE).unlink()
    await asyncio.sleep(0.2)

    assert client.connected


# -- a broker that misbehaves --------------------------------------------------------------------------------


class FakeBroker:
    """A broker that greets properly and then does whatever a test's script says: a real WebSocket, no rules."""

    def __init__(self, directory: Path, script=None, *, answer_hello: bool = True, version: int = PROTOCOL_VERSION):
        self.directory = directory
        self.script = script
        self.answer_hello = answer_hello
        self.version = version
        self.received: list[dict] = []
        self.sockets: list[Any] = []
        self.server: Any = None
        self.attempts = 0

    async def start(self) -> None:
        from websockets.asyncio.server import serve

        self.server = await serve(self._serve, "127.0.0.1", 0, ping_interval=None, compression=None)
        port = self.server.sockets[0].getsockname()[1]
        write_note(self.directory, Note(pid=1, port=port, token="fake", version=self.version))

    async def _serve(self, ws: Any) -> None:
        from websockets.exceptions import ConnectionClosed

        self.attempts += 1
        self.sockets.append(ws)
        try:
            if self.answer_hello:
                await self.say(ws, {"op": "hello", "protocol": PROTOCOL_VERSION, "key": "k", "limits": {}})
                if self.script is not None:
                    await self.script(ws)
            async for raw in ws:
                try:
                    received = json.loads(raw)
                except ValueError:
                    continue
                self.received.append(received)
                if received.get("op") in ("session", "leave"):
                    await self.say(ws, {"op": "done", "n": received["n"], "handle": "h"})
        except ConnectionClosed:
            pass

    @staticmethod
    async def say(ws: Any, line: Any) -> None:
        await ws.send(line if isinstance(line, (str, bytes)) else json.dumps(line))

    def answers(self) -> list[dict]:
        """Everything the client said that was an answer to a delivery."""
        return [x for x in self.received if x.get("op") == "ack"]

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()


@pytest.fixture
async def fake(tmp_path: Path):
    brokers: list[FakeBroker] = []
    clients: list[BrokerClient] = []

    async def make(script=None, **options) -> tuple[FakeBroker, BrokerClient]:
        broker = FakeBroker(
            tmp_path, script, **{k: options.pop(k) for k in ("answer_hello", "version") if k in options}
        )
        await broker.start()
        client = client_for(tmp_path, **options)
        brokers.append(broker)
        clients.append(client)
        return broker, client

    yield make
    for client in clients:
        await client.close()
    for broker in brokers:
        await broker.stop()


async def test_a_line_of_junk_from_the_broker_is_ignored_and_the_connection_survives(fake):
    async def script(ws):
        for junk in ("not json at all", "[1, 2]", "5", b"\xff", '{"op": "mystery"}', '{"op": "done", "n": 999}'):
            await FakeBroker.say(ws, junk)
        await FakeBroker.say(ws, {"op": "roster", "sessions": [{"session_id": "a", "handle": "ok"}]})

    broker, client = await fake(script)
    await client.start()

    await eventually(lambda: [e.handle for e in client.roster] == ["ok"])
    assert client.connected and broker.attempts == 1


async def test_a_roster_in_a_strange_shape_is_read_without_failing(fake):
    async def script(ws):
        for roster in ("not a list", [1, None, {"session_id": "a", "handle": "ok"}, {"handle": "x"}]):
            await FakeBroker.say(ws, {"op": "roster", "sessions": roster})

    broker, client = await fake(script)
    await client.start()

    await eventually(lambda: [e.handle for e in client.roster] == ["ok"])
    assert client.connected


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"from": None, "text": "x", "hops": 1},
        {"from": {"session_id": "s", "handle": "h"}, "hops": 1},
        {"from": {"session_id": "s", "handle": "h"}, "text": 5, "hops": 1},
        {"from": {"session_id": "s", "handle": "h"}, "text": "x"},
        {"from": {"session_id": "s", "handle": "h"}, "text": "x", "hops": True},
    ],
)
async def test_a_malformed_delivery_is_refused_and_never_reaches_the_session(fake, params):
    inbox = Inbox()

    async def script(ws):
        await FakeBroker.say(ws, {"op": "deliver", "id": 77, "recipient_session_id": B, **params})

    broker, client = await fake(script, on_message=inbox)
    client.set_session(session(B))
    await client.start()

    answer = await eventually(lambda: next((x for x in broker.answers() if x["id"] == 77), None))
    assert answer["accepted"] is False and answer["reason"] and not inbox.messages
    assert client.connected


async def test_a_delivery_is_cleaned_again_on_arrival_whatever_the_broker_did(fake):
    inbox = Inbox()

    async def script(ws):
        sender = {"session_id": "s", "handle": "h", "title": "t\x1b[31m", "kind": "external"}
        base = {"op": "deliver", "recipient_session_id": B, "from": sender, "hops": 1}
        await FakeBroker.say(ws, {**base, "id": 5, "text": "a\x1b[2Jb\x00"})
        await FakeBroker.say(ws, {**base, "id": 6, "text": "x", "via": "external"})
        await FakeBroker.say(ws, {**base, "id": 7, "text": "y", "via": "carrier pigeon"})

    broker, client = await fake(script, on_message=inbox)
    client.set_session(session(B))
    await client.start()

    await eventually(lambda: len(inbox.messages) == 3)
    assert inbox.messages[0].text == "ab" and inbox.messages[0].sender.title == "t"
    assert [m.via for m in inbox.messages] == ["agent", "external", "agent"]
    assert inbox.messages[0].sender.kind == "external"
    assert all(a["accepted"] is True for a in broker.answers())


async def test_a_session_whose_handler_raises_is_refused_without_its_detail_and_stays_connected(fake):
    def explode(incoming):
        raise RuntimeError("secret detail")

    async def script(ws):
        sender = {"session_id": "s", "handle": "h"}
        await FakeBroker.say(
            ws, {"op": "deliver", "id": 5, "recipient_session_id": B, "from": sender, "text": "x", "hops": 1}
        )

    broker, client = await fake(script, on_message=explode)
    client.set_session(session(B))
    await client.start()

    answer = await eventually(lambda: next((x for x in broker.answers() if x["id"] == 5), None))
    assert answer["accepted"] is False and "secret detail" not in answer["reason"] and client.connected


async def test_a_broker_that_never_greets_times_out_the_attempt_not_the_client(fake):
    broker, client = await fake(answer_hello=False, request_timeout=0.2)
    await client.start()

    await eventually(lambda: broker.attempts >= 2, 5)
    assert not client.connected and "does not answer" in (client.last_error or "")


async def test_a_broker_that_closes_right_after_the_greeting_is_reconnected_to(fake):
    async def script(ws):
        await ws.close()

    broker, client = await fake(script)
    await client.start()

    await eventually(lambda: broker.attempts >= 3, 5)


async def test_a_broker_that_says_goodbye_is_looked_for_again_at_once_not_after_the_backoff(fake):
    async def script(ws):
        await ws.close(1012)

    broker, client = await fake(script, backoff=(30.0,))
    await client.start()

    await eventually(lambda: broker.attempts >= 3, 3)


async def test_a_broker_that_just_closes_is_waited_for_by_the_backoff(fake):
    async def script(ws):
        await ws.close(1000)

    broker, client = await fake(script, backoff=(30.0,))
    await client.start()
    await eventually(lambda: broker.attempts >= 1)
    await asyncio.sleep(0.5)

    assert broker.attempts == 1


async def test_a_broker_that_speaks_another_protocol_in_its_greeting_is_reported_and_waited_out(fake):
    problems: list[str | None] = []

    async def script(ws):
        pass

    broker, client = await fake(script, on_problem=problems.append, incompatible_delay=30.0)
    original = FakeBroker.say

    async def other(ws, line):
        if isinstance(line, dict) and line.get("op") == "hello":
            line = {**line, "protocol": PROTOCOL_VERSION + 1}
        await original(ws, line)

    FakeBroker.say = staticmethod(other)  # type: ignore[method-assign]
    try:
        await client.start()
        await eventually(lambda: problems, 3)
    finally:
        FakeBroker.say = staticmethod(original)  # type: ignore[method-assign]

    assert "another protocol" in str(problems[0]) and not client.connected


async def test_a_wrong_token_is_reported_with_the_status_the_broker_answered(tmp_path: Path):
    host = Host(tmp_path)
    await host.start()
    write_note(tmp_path, Note(pid=1, port=host.broker.port, token="not the token", version=PROTOCOL_VERSION))
    client = client_for(tmp_path, spawn_wait=0.2)
    try:
        await client.start()
        await eventually(lambda: client.last_error, 3)

        assert "403" in client.last_error and not client.connected
    finally:
        await client.close()
        await host.stop()


async def test_the_client_never_goes_through_a_proxy_named_in_the_environment(host, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    receiver = Inbox()
    await connected(host, session(B, "receiver"), on_message=receiver)
    sender = await connected(host, session(A, "sender"))

    delivered = await sender.send("receiver", "straight to the broker")

    assert delivered.to.handle == "receiver" and receiver.messages[0].text == "straight to the broker"


async def test_a_send_that_the_broker_never_answers_fails_with_a_timeout_and_the_client_stays_up(host, monkeypatch):
    await connected(host, session(B, "receiver"))
    sender = await connected(host, session(A, "sender"), reply_timeout=0.3)

    async def never(self, key, body):
        await asyncio.sleep(30)

    monkeypatch.setattr(type(host.broker.hub), "send", never)
    with pytest.raises(SendError) as failed:
        await sender.send("receiver", "hi")

    assert failed.value.reason == "timeout" and "may or may not" in str(failed.value) and sender.connected


async def test_a_session_does_not_import_the_web_libraries_until_it_connects():
    import subprocess
    import sys

    code = (
        "import sys; import zettcode.broker.client; "
        "print(*(name in sys.modules for name in ('websockets', 'httpx', 'starlette', 'uvicorn')))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)

    assert out.stdout.split() == ["False", "False", "False", "False"], out.stderr


async def test_a_broker_out_of_reach_for_a_while_is_reported_once_and_its_return_is_reported_too(tmp_path: Path):
    problems: list[str | None] = []
    client = client_for(tmp_path, on_problem=problems.append, problem_after=0.2, spawn_wait=0.1)
    broker = FakeBroker(tmp_path)
    try:
        await client.start()
        await eventually(lambda: problems, 5)
        await asyncio.sleep(0.3)
        assert len(problems) == 1 and problems[0]

        await broker.start()
        await eventually(lambda: problems[-1] is None, 5)
        assert client.connected and len(problems) == 2
    finally:
        await client.close()
        await broker.stop()


async def test_a_broker_that_holds_the_lock_but_does_not_answer_is_not_replaced_and_is_reported(tmp_path: Path):
    spawns, problems = Spawns(), []
    holder = hold_lock(tmp_path / LOCK_FILE)
    write_note(tmp_path, Note(pid=holder.pid, port=1, token="x", version=PROTOCOL_VERSION))
    client = client_for(tmp_path, spawner=spawns, on_problem=problems.append, problem_after=0.1, spawn_wait=0.2)
    try:
        await client.start()
        await eventually(lambda: problems, 5)

        assert f"pid {holder.pid}" in problems[0] and "does not answer" in problems[0]
        assert spawns.calls == [], "a second broker would only exit, and would hide that the first is stuck"
    finally:
        await client.close()
        holder.kill()
        holder.wait()


async def test_a_broker_of_a_newer_protocol_is_reported_at_once_and_not_hammered(tmp_path: Path):
    holder = hold_lock(tmp_path / LOCK_FILE)
    write_note(tmp_path, Note(pid=holder.pid, port=1, token="x", version=PROTOCOL_VERSION + 1))
    spawns, problems = Spawns(), []
    reads = []
    client = client_for(
        tmp_path, spawner=spawns, on_problem=problems.append, spawn_wait=0.1, incompatible_delay=0.3, problem_after=60
    )
    from zettcode.broker import finder as client_module

    real_read = client_module.read_note
    client_module.read_note = lambda directory: (reads.append(1), real_read(directory))[1]  # type: ignore[assignment]
    try:
        await client.start()
        await eventually(lambda: problems, 3)
        await asyncio.sleep(0.7)

        assert "another protocol" in problems[0] and spawns.calls == []
        assert len(reads) < 40, "one look each half second or so, not fifty a second"
    finally:
        client_module.read_note = real_read  # type: ignore[assignment]
        await client.close()
        holder.kill()
        holder.wait()


async def test_a_note_of_another_protocol_whose_broker_is_gone_is_replaced(tmp_path: Path):
    write_note(tmp_path, Note(pid=1, port=1, token="x", version=PROTOCOL_VERSION - 1))
    spawns = Spawns()
    client = client_for(tmp_path, spawner=spawns, spawn_wait=0.2)
    try:
        await client.start()
        await eventually(lambda: spawns.calls, 3)
    finally:
        await client.close()


async def test_a_replacement_that_did_not_free_the_lock_is_tried_again_and_then_left_alone(tmp_path: Path, monkeypatch):
    """Recognising the process can fail for a reason that is not its own: the command-line lookup on Windows is a
    PowerShell call that can time out on a busy machine. One such failure must not leave the pid marked as tried, so
    that the session reports "another protocol" for ever while the old broker keeps the next one out."""
    from zettcode.broker import finder as broker_finder

    holder = hold_lock(tmp_path / LOCK_FILE)
    write_note(tmp_path, Note(pid=holder.pid, port=1, token="x", version=PROTOCOL_VERSION - 1))
    attempts: list[int] = []

    def never_ends(pid: int, module: str, *, released: Any) -> bool:
        attempts.append(pid)
        return False

    monkeypatch.setattr(broker_finder.process, "end", never_ends)
    monkeypatch.setattr(broker_finder, "REPLACE_RETRY", 0.0)
    finder = broker_finder.Finder(directory=tmp_path, spawn_wait=0.05)
    try:
        for _ in range(broker_finder.REPLACE_ATTEMPTS):
            with pytest.raises(ConnectionError):
                await finder.open(lambda: True)
        assert attempts == [holder.pid] * broker_finder.REPLACE_ATTEMPTS
        assert not finder.incompatible, "an older broker that is being ended is not a protocol to wait on"

        with pytest.raises(ConnectionError):
            await finder.open(lambda: True)
        assert len(attempts) == broker_finder.REPLACE_ATTEMPTS, "a process that has refused this often is left alone"
    finally:
        holder.kill()
        holder.wait()


async def test_reconnecting_over_and_over_leaves_no_tasks_or_connections_behind(host):
    before = {t for t in asyncio.all_tasks() if not t.done()}
    client = await connected(host, session(A, "a"))
    for _ in range(4):
        for open_session in list(host.broker.hub.sessions.values()):
            open_session.close(1012)
        await eventually(lambda: not client.connected, 2)
        assert await client.wait_connected(3)
    await client.close()
    await asyncio.sleep(0.1)

    leaked = [t for t in asyncio.all_tasks() if not t.done() and t not in before and "pytest" not in repr(t).lower()]
    assert [t for t in leaked if "BrokerClient" in repr(t)] == []
    assert len(host.broker.hub.sessions) == 0


async def test_a_session_that_is_closed_leaves_the_roster_at_once_not_after_a_timeout(host):
    client = await connected(host, session(A, "a"))
    watcher = await connected(host, session(B, "b"))
    await eventually(lambda: len(watcher.roster) == 2)

    await client.close()

    await eventually(lambda: [e.session_id for e in watcher.roster] == [B], 1)


# -- watching a turn ---------------------------------------------------------------------------------------


async def test_a_watched_sessions_turn_reaches_its_watcher_and_only_while_it_is_watched(host):
    worker = await connected(host, session(A, "worker"))
    watcher = await connected(host, session(B, "watcher"))
    heard: list[tuple[str, dict[str, Any]]] = []
    watcher.on_stream = lambda session_id, event: heard.append((session_id, event))

    worker.publish({"t": "text", "text": "dropped: nobody watches yet"})
    watcher.watch(A)
    await eventually(lambda: worker.watched)
    worker.publish({"t": "begin"})
    worker.publish({"t": "text", "text": "hello"})
    await eventually(lambda: len(heard) == 2)
    watcher.unwatch(A)
    await eventually(lambda: not worker.watched)
    worker.publish({"t": "end"})
    await asyncio.sleep(0.05)

    assert heard == [(A, {"t": "begin"}), (A, {"t": "text", "text": "hello"})]


async def test_a_watch_is_asked_for_again_when_the_connection_is_lost_and_found(host):
    worker = await connected(host, session(A, "worker"))
    watcher = await connected(host, session(B, "watcher"))
    watcher.watch(A)
    await eventually(lambda: worker.watched)

    await host.stop()
    await host.start()
    await eventually(lambda: worker.connected and watcher.connected)
    await eventually(lambda: worker.watched)


async def test_a_watch_the_broker_refuses_is_not_kept(host):
    from zettcode.broker.hub import MAX_WATCHING

    watcher = await connected(host, session(B, "watcher"))
    for number in range(MAX_WATCHING):
        watcher.watch(f"s{number}")
    owner = host.broker.hub.roster.owner_of(B)
    held = host.broker.hub.sessions[owner]
    await eventually(lambda: len(held.watching) == MAX_WATCHING)

    watcher.watch("one-too-many")
    await eventually(lambda: "one-too-many" not in watcher._watching)

    assert len(watcher._watching) == MAX_WATCHING == len(held.watching)


async def test_a_watch_and_an_unwatch_made_one_after_the_other_reach_the_broker_in_that_order(host):
    await connected(host, session(A, "worker"))
    watcher = await connected(host, session(B, "watcher"))
    asked: list[tuple[str, str]] = []
    real = watcher._tell

    async def recording(line):
        if line["op"] in ("watch", "unwatch"):  # a ``leave`` or a ``session`` line has no session to name here
            asked.append((line["op"], line["session_id"]))
        return await real(line)

    watcher._tell = recording  # type: ignore[method-assign]

    watcher.watch(A)
    watcher.unwatch(A)
    await eventually(lambda: len(asked) == 2)

    assert asked == [("watch", A), ("unwatch", A)] and A not in watcher._watching


def test_a_delivery_queued_for_the_previous_session_never_reaches_the_new_session():
    inbox = Inbox()
    client = BrokerClient(on_message=inbox)
    client.set_session(session(A, "Previous"))
    delivery = {"from": {"session_id": "s", "handle": "sender"}, "text": "queued", "hops": 1}
    client.set_session(session(B, "Active"))
    assert not client._deliver(delivery)["accepted"]
    assert not client._deliver({**delivery, "recipient_session_id": A})["accepted"]
    assert not inbox.messages
    assert client._deliver({**delivery, "recipient_session_id": B})["accepted"]
    assert [message.text for message in inbox.messages] == ["queued"]


def test_pictures_arrive_only_with_a_chat_message_and_only_if_they_are_what_they_say():
    import base64

    from zettcode.broker.protocol import ImageData

    seen: list[Incoming] = []

    def take(incoming: Incoming) -> Receipt:
        seen.append(incoming)
        return Receipt(True, "", "started")

    client = BrokerClient(on_message=take)
    sender = {"session_id": A, "handle": "alpha", "title": "", "workspace": "/w", "status": "idle", "kind": "zettcode"}
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    picture = {"media_type": "image/png", "data": base64.b64encode(png).decode()}
    client.set_session(session(B))
    chat = {
        "recipient_session_id": B,
        "from": sender,
        "text": "see",
        "hops": 1,
        "via": "user",
        "direct": True,
        "images": [picture],
    }

    assert client._deliver(chat)["accepted"] is True
    assert seen[-1].images == (ImageData("image/png", png),)

    assert client._deliver({**chat, "direct": False})["accepted"] is True
    assert seen[-1].images == (), "a message that is not a chat window's carries no pictures to a session"
    assert client._deliver({**chat, "via": "agent"})["accepted"] is True
    assert seen[-1].images == ()

    before = len(seen)
    for broken in (
        [{"media_type": "image/png", "data": "!!"}],
        [{"media_type": "image/jpeg", "data": picture["data"]}],
    ):
        answer = client._deliver({**chat, "images": broken})
        assert answer["accepted"] is False and "pictures" in answer["reason"]
    assert len(seen) == before, "a message with a broken picture never reaches the session"


async def test_a_broker_that_comes_back_as_old_as_the_one_ended_is_not_ended_again(tmp_path: Path, monkeypatch):
    """A process that speaks a newer protocol than the code installed would end every broker that code starts, for ever,
    and no session on the machine could keep one. After the first replacement comes back the same, it stops."""
    from zettcode.broker import finder as broker_finder

    old = PROTOCOL_VERSION - 1
    ended: list[int] = []
    holders = []

    def end(pid: int, module: str, *, released: Any) -> bool:
        ended.append(pid)
        holders[-1].kill()
        holders[-1].wait()
        return True

    def next_old_broker() -> None:
        holder = hold_lock(tmp_path / LOCK_FILE)
        holders.append(holder)
        write_note(tmp_path, Note(pid=holder.pid, port=1, token="x", version=old))

    monkeypatch.setattr(broker_finder.process, "end", end)
    monkeypatch.setattr(broker_finder, "REPLACE_RETRY", 0.0)
    finder = broker_finder.Finder(directory=tmp_path, spawn_wait=0.05)
    try:
        next_old_broker()
        with pytest.raises(ConnectionError):
            await finder.open(lambda: True)
        assert len(ended) == 1

        next_old_broker()  # started from the installed code, so it is as old as the first
        with pytest.raises(ConnectionError):
            await finder.open(lambda: True)
        assert len(ended) == 1, "it is not ended a second time"
        assert finder.incompatible and "restart this program" in finder.last_error
    finally:
        for holder in holders:
            holder.kill()
            holder.wait()


async def test_wait_registered_reports_false_on_refusal_timeout_or_no_session_and_retries_dirty_push(fake):
    """``wait_registered`` must only return ``True`` after the broker actually acknowledges ``op='session'``."""
    from zettcode.broker.protocol import Refused

    # 1. No session set: connected, yet nothing is registered.
    _, no_session = await fake()
    await no_session.start()
    assert await no_session.wait_connected(2)
    assert await no_session.wait_registered(0.2) is False

    # 2. A non-duplicate refusal (e.g. invalid) does not falsely report registered.
    _, refused_client = await fake()
    refused_client.set_session(session(B))
    calls = 0

    async def refuse_then_accept(line: dict[str, Any]) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise Refused("invalid", "rejected for test")
        return {"op": "done", "n": 1, "handle": "b"}

    refused_client._tell = refuse_then_accept  # type: ignore[method-assign]
    await refused_client.start()
    assert await refused_client.wait_connected(2)
    await eventually(lambda: calls >= 1)
    assert refused_client._registered_session is None
    # A subsequent wait_registered re-triggers push because _registered_session != target_id.
    assert await refused_client.wait_registered(2) is True
    assert refused_client._registered_session == B

    # 3. A timeout during push keeps _dirty=True so wait_registered returns False and a retry succeeds.
    _, timeout_client = await fake(request_timeout=0.1)
    timeout_client.set_session(session(A))
    attempts = 0

    async def timeout_then_accept(line: dict[str, Any]) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise asyncio.TimeoutError
        return {"op": "done", "n": 1, "handle": "a"}

    timeout_client._tell = timeout_then_accept  # type: ignore[method-assign]
    await timeout_client.start()
    assert await timeout_client.wait_connected(2)
    await eventually(lambda: attempts >= 1 and timeout_client._pusher is not None and timeout_client._pusher.done())
    assert timeout_client._registered_session is None
    assert timeout_client._dirty is True
    assert await timeout_client.wait_registered(2) is True
    assert timeout_client._registered_session == A and attempts == 2


async def test_external_session_ensure_registered_recovers_after_broker_restart(tmp_path: Path):
    """After a broker restart during slow startup, ``ensure_registered`` waits for reconnect and re-registration."""
    from broker_helpers import Host
    from zettcode.broker.external import ExternalSession

    host = Host(tmp_path)
    await host.start()
    ext = ExternalSession("ext-reconnect", "Ext Reconnect", directory=tmp_path, connect_timeout=3.0)
    try:
        await ext.connect()
        assert await ext.ensure_registered(2.0) is True
        # Restart the broker while the external session is open (simulating a drop during slow harness.open).
        await host.stop()
        await eventually(lambda: not ext.connected, 3.0)
        restarted = Host(tmp_path)
        await restarted.start()
        try:
            assert await ext.ensure_registered(4.0) is True
            assert ext.connected
            assert restarted.broker.roster.owner_of("ext-reconnect") is not None
        finally:
            await restarted.stop()
    finally:
        await ext.close()
        await host.stop()


async def test_push_ignores_stale_reply_when_connection_drops_or_replaces():
    """A reply resolved for an old WebSocket must never mark ``_registered_session`` after ``_drop`` or reconnect."""
    # 1. Connection drops after reply is resolved on the old socket, before _push resumes.
    client = BrokerClient()
    ws1 = object()
    client._ws = ws1
    client._connected = True
    client._conflict = "duplicate session"
    client._session = session(A, "alpha")
    client._dirty = True

    async def tell_then_drop(line: dict[str, Any]) -> dict[str, Any]:
        del line
        client._drop()
        return {"op": "done", "n": 1, "handle": "alpha"}

    client._tell = tell_then_drop  # type: ignore[method-assign]
    await client._push()

    assert client._registered_session is None
    assert client._dirty is True
    assert client._conflict == "duplicate session"

    # 2. Connection is replaced while _tell is in flight: stale ws1 ack triggers a fresh push on ws2.
    client2 = BrokerClient()
    ws_old = object()
    ws_new = object()
    client2._ws = ws_old
    client2._connected = True
    client2._session = session(B, "beta")
    client2._dirty = True
    pushed_on: list[object] = []

    async def tell_with_swap(line: dict[str, Any]) -> dict[str, Any]:
        del line
        current = client2._ws
        pushed_on.append(current)
        if current is ws_old:
            client2._drop()
            client2._ws = ws_new
            client2._connected = True
        return {"op": "done", "n": len(pushed_on), "handle": "beta"}

    client2._tell = tell_with_swap  # type: ignore[method-assign]
    await client2._push()

    assert pushed_on == [ws_old, ws_new]
    assert client2._registered_session == B
    assert client2._dirty is False


async def test_push_continues_on_new_socket_after_exception_on_old_socket():
    """An exception from an old WebSocket must not abandon a freshly reconnected WebSocket."""
    client = BrokerClient()
    ws_old = object()
    ws_new = object()
    client._ws = ws_old
    client._connected = True
    client._session = session(A, "alpha")
    client._dirty = True
    pushed_on: list[object] = []

    async def tell_raise_then_ok(line: dict[str, Any]) -> dict[str, Any]:
        del line
        current = client._ws
        pushed_on.append(current)
        if current is ws_old:
            client._drop()
            client._ws = ws_new
            client._connected = True
            raise ConnectionError("old socket closed")
        return {"op": "done", "n": 2, "handle": "alpha"}

    client._tell = tell_raise_then_ok  # type: ignore[method-assign]
    await client._push()

    assert pushed_on == [ws_old, ws_new]
    assert client._registered_session == A
    assert client._dirty is False


async def test_wait_registered_fast_path_and_subscribe_roster():
    """``wait_registered`` returns immediately when already clean/registered, and ``subscribe_roster`` notifies."""
    client = BrokerClient()
    client._connected = True
    client._session = session(A, "alpha")
    client._registered_session = A
    client._dirty = False
    client._conflict = None

    async def must_not_run() -> None:
        raise AssertionError("fast path should not await _registered")

    client._registered = must_not_run  # type: ignore[method-assign]
    assert await client.wait_registered(0.1) is True

    seen_primary: list[int] = []
    seen_sub: list[int] = []
    client.on_roster = lambda entries: seen_primary.append(len(entries))
    unsub = client.subscribe_roster(lambda entries: seen_sub.append(len(entries)))
    client._notify_roster()
    unsub()
    client._notify_roster()

    assert seen_primary == [0, 0]
    assert seen_sub == [0]
