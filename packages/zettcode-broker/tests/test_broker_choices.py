"""Structured option selection over the real broker socket."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from broker_helpers import Host, RawPeer, client_for, eventually, reason, session
from zettcode.broker.choices import HARNESS_APPROVAL_OPTIONS, SHELL_APPROVAL_OPTIONS, Choice
from zettcode.broker.client import BrokerClient


def test_harness_approvals_accept_a_third_full_access_choice_only():
    line = {
        "id": str(uuid4()),
        "title": "Review",
        "body": "Exact scope",
        "options": list(HARNESS_APPROVAL_OPTIONS),
        "approval": True,
    }
    parsed = Choice.parse("daemon", line)
    assert parsed is not None and parsed.options == HARNESS_APPROVAL_OPTIONS
    assert parsed.parse_answer({"selection": 2}) == 2
    assert Choice.parse("daemon", {**line, "allow_text": True}) is None
    assert Choice.parse("daemon", {**line, "options": [*HARNESS_APPROVAL_OPTIONS, "More"]}) is None


def test_shell_approvals_accept_sandbox_and_full_access_permission_choices():
    line = {
        "id": str(uuid4()),
        "title": "ZettCode: shell command",
        "body": 'Command (JSON string): "ls"',
        "options": list(SHELL_APPROVAL_OPTIONS),
        "approval": True,
    }
    parsed = Choice.parse("daemon", line)
    assert parsed is not None and parsed.options == SHELL_APPROVAL_OPTIONS
    assert parsed.parse_answer({"selection": 0}) == 0
    assert parsed.parse_answer({"selection": 1}) == 1
    assert parsed.parse_answer({"selection": 2}) == 2
    assert parsed.parse_answer({"selection": 3}) == 3
    assert parsed.parse_answer({"selection": 4}) is None
    assert parsed.parse_answer({"selections": [1]}) is None
    assert Choice.parse("daemon", {**line, "allow_text": True}) is None
    assert Choice.parse("daemon", {**line, "multiple": True}) is None


async def test_shell_approval_four_options_round_trip_through_broker_hub(tmp_path):
    host = Host(tmp_path / "broker")
    broker = await host.start()
    owner = client_for(host.directory)
    owner.set_session(session("daemon"))
    viewer = await RawPeer.connect(broker.port, token=host.token)
    await owner.start()
    try:
        assert await owner.wait_connected(2) and await owner.wait_registered(2)
        assert (await viewer.call("choice_subscribe"))["op"] == "done"
        choice = Choice(
            "daemon",
            str(uuid4()),
            "ZettCode: shell command",
            'Command (JSON string): "git status"',
            SHELL_APPROVAL_OPTIONS,
            approval=True,
        )
        task = asyncio.create_task(owner.request_choice(choice))
        await eventually(lambda: viewer.pushes("choice_open"))
        assert viewer.pushes("choice_open") == [choice.line()]
        dest = {"session_id": choice.session_id, "id": choice.id}
        assert reason(await viewer.call("choice_answer", **dest, selection=4)) == "invalid"
        assert (await viewer.call("choice_answer", **dest, selection=2))["op"] == "done"
        assert await asyncio.wait_for(task, 2) == 2
    finally:
        await viewer.close()
        await owner.close()
        await host.stop()


async def test_withdrawal_wins_when_the_open_acknowledgement_arrives_with_cancellation():
    client = BrokerClient()
    client.set_session(session("daemon"))
    choice = Choice("daemon", str(uuid4()), "Title", "Body", ("A", "B"))
    sent = []

    class Wire:
        async def send(self, raw):
            line = json.loads(raw)
            sent.append(line)
            loop = asyncio.get_running_loop()
            loop.call_soon(client._replies[line["n"]].set_result, {"op": "done"})
            if line["op"] == "choice_open":
                # Deliver the reply and then cancel before the request task can resume.
                loop.call_soon(pending.cancel)

    client._ws = Wire()
    pending = asyncio.create_task(client.request_choice(choice))
    try:
        # If cancellation is swallowed, this would otherwise wait for an operator answer that never arrives.
        done, _ = await asyncio.wait((pending,), timeout=1)
        assert done and pending.cancelled()
        assert [(line["op"], line["id"]) for line in sent] == [("choice_open", choice.id), ("choice_cancel", choice.id)]
        assert client._choice_result is None and not client._replies
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_first_valid_selection_is_bound_to_owner_and_request(tmp_path):
    host = Host(tmp_path / "broker")
    broker = await host.start()
    owner = client_for(host.directory)
    owner.set_session(session("daemon"))
    first = await RawPeer.connect(broker.port, token=host.token)
    second = await RawPeer.connect(broker.port, token=host.token)
    outsider = await RawPeer.connect(broker.port, token=host.token)
    await owner.start()
    try:
        assert await owner.wait_connected(2) and await owner.wait_registered(2)
        choice = Choice("daemon", str(uuid4()), "Select a color", "Choose one", ("red", "blue"))
        assert await owner.request_choice(choice) is None
        assert (await first.call("choice_subscribe"))["op"] == "done"
        task = asyncio.create_task(owner.request_choice(choice))
        await eventually(lambda: first.pushes("choice_open"))
        assert (await second.call("choice_subscribe"))["op"] == "done"  # Late subscriber sees pending choice.
        assert first.pushes("choice_open") == second.pushes("choice_open") == [choice.line()]
        assert not outsider.pushes("choice_open") and not task.done()
        dest = {"session_id": choice.session_id, "id": choice.id}
        assert reason(await outsider.call("choice_answer", **dest, selection=0)) == "gone"
        assert reason(await first.call("choice_answer", **dest, selection=True)) == "invalid"
        assert reason(await first.call("choice_answer", **dest, selection=2)) == "invalid"
        assert reason(await first.call("choice_answer", **dest, text="red")) == "invalid"
        assert reason(await first.call("choice_answer", session_id="unknown", id=choice.id, selection=0)) == "gone"
        assert reason(await first.call("choice_answer", session_id="daemon", id=str(uuid4()), selection=0)) == "gone"
        assert (await second.call("choice_answer", **dest, selection=1))["op"] == "done"
        assert reason(await first.call("choice_answer", **dest, selection=0)) == "gone"
        assert await asyncio.wait_for(task, 2) == 1
        assert first.pushes("choice_close") == [{"op": "choice_close", **dest}]
        assert not broker.hub.history(None, {"a": "daemon", "b": "daemon"})["messages"]
    finally:
        await first.close()
        await second.close()
        await outsider.close()
        await owner.close()
        await host.stop()


async def test_multiple_indices_are_distinct_bounded_and_first_answer_wins(tmp_path):
    host = Host(tmp_path / "broker")
    broker = await host.start()
    owner = client_for(host.directory)
    owner.set_session(session("daemon"))
    viewer = await RawPeer.connect(broker.port, token=host.token)
    await owner.start()
    try:
        assert await owner.wait_connected(2) and await owner.wait_registered(2)
        assert (await viewer.call("choice_subscribe"))["op"] == "done"
        choice = Choice("daemon", str(uuid4()), "Question", "Which ones?", ("Red", "Blue"), True, multiple=True)
        assert Choice.parse("daemon", {**choice.line(), "multiple": 1}) is None
        assert Choice.parse("daemon", {**choice.line(), "options": []}) is None
        approval = {**choice.line(), "approval": True, "options": ["Deny", "Allow once"], "allow_text": False}
        assert Choice.parse("daemon", approval) is None
        single = Choice.parse("daemon", {**approval, "multiple": False})
        assert single is not None and single.parse_answer({"selections": [1]}) is None
        assert single.parse_answer({"selection": 1, "selections": [1]}) is None

        task = asyncio.create_task(owner.request_choice(choice))
        await eventually(lambda: viewer.pushes("choice_open"))
        assert viewer.pushes("choice_open") == [choice.line()]
        dest = {"session_id": choice.session_id, "id": choice.id}
        for fields in (
            {"selection": 1},
            {"selections": 1},
            {"selections": []},
            {"selections": [True]},
            {"selections": [1.0]},
            {"selections": [[1]]},
            {"selections": [0, 0]},
            {"selections": [2]},
            {"selections": [-1]},
            {"selections": [1], "selection": 1},
            {"selections": [1], "text": "both"},
        ):
            assert reason(await viewer.call("choice_answer", **dest, **fields)) == "invalid"
            assert not task.done()
        assert (await viewer.call("choice_answer", **dest, selections=[1, 0]))["op"] == "done"
        assert await asyncio.wait_for(task, 2) == (1, 0)
        assert reason(await viewer.call("choice_answer", **dest, text="too late")) == "gone"
    finally:
        await viewer.close()
        await owner.close()
        await host.stop()


async def test_literal_text_only_resolves_after_a_valid_answer(tmp_path):
    host = Host(tmp_path / "broker")
    broker = await host.start()
    owner = client_for(host.directory)
    owner.set_session(session("daemon"))
    viewer = await RawPeer.connect(broker.port, token=host.token)
    await owner.start()
    try:
        assert await owner.wait_connected(2) and await owner.wait_registered(2)
        assert (await viewer.call("choice_subscribe"))["op"] == "done"
        choice = Choice("daemon", str(uuid4()), "Question", "What name?", (), allow_text=True)
        assert Choice.parse("daemon", {**choice.line(), "allow_text": 1}) is None
        assert Choice.parse("daemon", {**choice.line(), "allow_text": False}) is None
        task = asyncio.create_task(owner.request_choice(choice))
        await eventually(lambda: viewer.pushes("choice_open"))
        dest = {"session_id": choice.session_id, "id": choice.id}
        for fields in (
            {},
            {"selection": 0},
            {"text": ""},
            {"text": "\n \t"},
            {"text": 42},
            {"text": "x" * 4097},
            {"text": "\x1b x"},
            {"text": "yes", "selection": None},
        ):
            assert reason(await viewer.call("choice_answer", **dest, **fields)) == "invalid"
            assert not task.done()
        answer = "  literal $text\nwith Unicode 猫  "
        assert (await viewer.call("choice_answer", **dest, text=answer))["op"] == "done"
        assert await asyncio.wait_for(task, 2) == answer
        assert reason(await viewer.call("choice_answer", **dest, text="another")) == "gone"
    finally:
        await viewer.close()
        await owner.close()
        await host.stop()


async def test_withdrawal_and_last_subscriber_disconnect_end_live_choice(tmp_path):
    host = Host(tmp_path / "broker")
    broker = await host.start()
    owner = client_for(host.directory)
    owner.set_session(session("daemon"))
    first = await RawPeer.connect(broker.port, token=host.token)
    second = await RawPeer.connect(broker.port, token=host.token)
    await owner.start()
    try:
        assert await owner.wait_connected(2) and await owner.wait_registered(2)
        for viewer in (first, second):
            assert (await viewer.call("choice_subscribe"))["op"] == "done"
        choice = Choice("daemon", str(uuid4()), "Title", "Body", ("A", "B"))
        task = asyncio.create_task(owner.request_choice(choice))
        await eventually(lambda: second.pushes("choice_open"))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await eventually(lambda: second.pushes("choice_close"))
        assert reason(await first.call("choice_answer", session_id="daemon", id=choice.id, selection=0)) == "gone"

        choice = Choice("daemon", str(uuid4()), "Title", "Body", ("A", "B"))
        task = asyncio.create_task(owner.request_choice(choice))
        await eventually(lambda: len(first.pushes("choice_open")) == 2)
        await first.close()
        await eventually(lambda: sum(viewer.choosing for viewer in broker.hub.sessions.values()) == 1)
        assert not task.done()
        await second.close()
        assert await asyncio.wait_for(task, 2) is None
    finally:
        await first.close()
        await second.close()
        await owner.close()
        await host.stop()
