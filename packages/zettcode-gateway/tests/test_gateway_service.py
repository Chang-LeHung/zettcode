"""The gateway's logic over a backend that answers from memory: threads, unread marks, sending, daemons, events."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from collections import deque
from pathlib import Path

import pytest

from gateway_fakes import GATEWAY_ID, FakeBackend, model
from zettcode.gateway import service as service_module
from zettcode.gateway.agents import AgentManager, AgentPlugin
from zettcode.gateway.chat import REPLY_REQUEST, strip_reply_request
from zettcode.gateway.service import Gateway, GatewayError
from zettcode.gateway.settings import Settings
from zettcode.sdk.errors import DaemonStartError, SendError, SessionLockedError
from zettcode.sdk.external_history import HistoryEvent, HistoryPage
from zettcode.sdk.types import IncomingMessage, Message, Relay, SendLimits, ToolCallInfo

PEER = "01peerpeerpeer"
DAEMON = "01daemondaemon"
AGENT = "web-agentagent"


def settings(tmp_path: Path, **changes: object) -> Settings:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    values: dict[str, object] = {"token": "t", "roots": (work,), "directory": tmp_path / "gw"}
    values.update(changes)
    return Settings(**values)  # type: ignore[arg-type]


async def make(tmp_path: Path, **changes: object) -> tuple[Gateway, FakeBackend]:
    backend = FakeBackend()
    gateway = Gateway(backend, settings(tmp_path, **changes), clock=lambda: 1000.0)
    await gateway.start(watch=False)
    return gateway, backend


def ours(text: str) -> Message:
    return Message("user", text, relay=Relay(GATEWAY_ID, "web-gateway", "user", 1))


def reply(text: str, *, call_id: str = "c1") -> Message:
    call = ToolCallInfo(call_id, "send_message", {"to": GATEWAY_ID, "message": text})
    return Message("assistant", "", tool_calls=(call,))


def drained(queue: asyncio.Queue) -> list[dict]:
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events


# -- who is listed ---------------------------------------------------------------------------------------------
async def test_daemons_and_sessions_are_listed_with_what_each_is_and_the_gateway_itself_is_not(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w/api", name="reviewer", model_name="deep", permission="safe")
    backend.add_peer(PEER, "fix-parser", workspace="/w/parser", title="Fix the parser", status="working")
    backend.add_peer("01ci", "ci-bot", kind="external")
    backend.add_peer(GATEWAY_ID, "web-gateway")
    await gateway.refresh()

    by_id = {view["id"]: view for view in gateway.threads()}

    assert set(by_id) == {DAEMON, PEER, "01ci"}
    daemon, session, external = by_id[DAEMON], by_id[PEER], by_id["01ci"]
    assert (daemon["kind"], daemon["name"], daemon["status"], daemon["online"]) == ("daemon", "reviewer", "idle", True)
    assert (daemon["model"], daemon["permission"], daemon["workspace"]) == ("deep", "safe", "/w/api")
    assert (session["kind"], session["name"], session["status"], session["handle"]) == (
        "session",
        "Fix the parser",
        "working",
        "fix-parser",
    )
    assert (external["kind"], external["name"]) == ("external", "ci-bot")


async def test_a_daemon_just_started_and_not_yet_registered_is_starting_not_offline(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon("01fresh", "/w", status="idle", online=False, started_at=990.0)
    backend.add_daemon("01old", "/w", status="idle", online=False, started_at=100.0)
    await gateway.refresh()

    status = {view["id"]: view["status"] for view in gateway.threads()}

    assert status["01fresh"] == "starting" and status["01old"] == "offline"


async def test_a_daemon_the_broker_does_not_list_is_offline_or_dead_and_cannot_be_written_to(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon("01starting", "/w", status="starting", online=False)
    backend.add_daemon("01stopping", "/w", status="stopping")
    backend.add_daemon("01dead", "/w", status="dead", online=False)
    backend.add_daemon("01quiet", "/w", status="idle", online=False)
    await gateway.refresh()

    status = {view["id"]: view["status"] for view in gateway.threads()}

    assert status == {
        "01starting": "starting",
        "01stopping": "stopping",
        "01dead": "dead",
        "01quiet": "offline",
    }
    flags = [view["online"] for view in gateway.threads()]
    assert flags == sorted(flags, reverse=True) and flags[0] and not flags[-1], "the online ones come first"
    with pytest.raises(GatewayError) as refused:
        await gateway.send("01dead", "hello")
    assert (refused.value.status, refused.value.code) == (409, "offline")
    assert backend.sent == []


async def test_the_most_recently_active_thread_comes_first(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon("01a", "/w", name="a", started_at=100.0)
    backend.add_daemon("01b", "/w", name="b", started_at=200.0)
    await gateway.refresh()
    assert [view["id"] for view in gateway.threads()] == ["01b", "01a"]

    backend.say("01a", ours("hello"))
    await gateway.refresh()

    assert [view["id"] for view in gateway.threads()] == ["01a", "01b"]


# -- a thread --------------------------------------------------------------------------------------------------
async def test_a_thread_is_the_stored_conversation_as_chat_and_the_list_shows_its_last_words(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w/api", name="reviewer")
    backend.say(DAEMON, ours("check src/api.py\n\n" + REPLY_REQUEST.format(id=GATEWAY_ID)))
    backend.say(DAEMON, Message("assistant", "Reading it now."), reply("Found three problems."))
    await gateway.refresh()

    opened = await gateway.thread(DAEMON)

    assert [(item["kind"], item["text"]) for item in opened["items"]] == [
        ("out", "check src/api.py"),
        ("in", "Reading it now."),
        ("reply", "Found three problems."),
    ]
    assert opened["total"] == 3 and opened["truncated"] is False
    assert opened["thread"]["preview"] == "Found three problems."


async def test_a_long_conversation_returns_its_end_unless_all_of_it_is_asked_for(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.say(DAEMON, *[Message("assistant", f"line {number}") for number in range(450)])
    await gateway.refresh()

    short = await gateway.thread(DAEMON)
    everything = await gateway.thread(DAEMON, everything=True)

    assert len(short["items"]) == 400 and short["truncated"] and short["items"][-1]["text"] == "line 449"
    assert len(everything["items"]) == 450 and not everything["truncated"]


async def test_a_thread_nobody_listed_is_not_found(tmp_path):
    gateway, _ = await make(tmp_path)

    with pytest.raises(GatewayError) as refused:
        await gateway.thread("01nobody")

    assert refused.value.status == 404


async def test_a_session_with_no_stored_conversation_yet_is_an_empty_chat(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="fresh")
    await gateway.refresh()

    opened = await gateway.thread(DAEMON)

    assert opened["items"] == [] and opened["thread"]["preview"] == ""


# -- unread ----------------------------------------------------------------------------------------------------
async def test_what_a_session_said_before_the_gateway_saw_it_is_read_and_what_it_says_after_is_not(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.say(DAEMON, Message("assistant", "old news"))
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 0

    backend.say(DAEMON, Message("assistant", "new one"), reply("and another"))
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 2

    await gateway.read(DAEMON)
    assert gateway.threads()[0]["unread"] == 0


async def test_the_thread_says_where_the_unread_stretch_begins_so_the_page_can_scroll_to_it(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.say(DAEMON, Message("assistant", "old news"))
    await gateway.refresh()

    opened = await gateway.thread(DAEMON)
    assert opened["unread_from"] is None, "nothing is unread, so there is nowhere to scroll to"

    backend.say(DAEMON, Message("assistant", "new one"), reply("and another"))
    await gateway.refresh()

    opened = await gateway.thread(DAEMON)
    first = opened["items"][opened["unread_from"]]
    assert (first["kind"], first["text"]) == ("in", "new one"), "the first thing said since the read mark"
    assert opened["unread_from"] == 1 and opened["thread"]["unread"] == 2

    await gateway.read(DAEMON)
    assert (await gateway.thread(DAEMON))["unread_from"] is None


async def test_a_daemon_started_here_counts_everything_it_says_as_unread(tmp_path):
    gateway, backend = await make(tmp_path)
    answer = await gateway.spawn({"workspace": str(tmp_path / "work"), "name": "fresh"})
    started = answer["thread"]["id"]

    backend.say(started, reply("first words"))
    await gateway.refresh()

    assert next(view for view in gateway.threads() if view["id"] == started)["unread"] == 1


async def test_what_was_read_is_remembered_across_a_restart(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.say(DAEMON, Message("assistant", "seen"))
    await gateway.refresh()
    backend.say(DAEMON, Message("assistant", "unseen"))
    await gateway.refresh()
    assert gateway.threads()[0]["unread"] == 1

    again = Gateway(backend, settings(tmp_path))
    await again.start(watch=False)

    assert again.threads()[0]["unread"] == 1, "the baseline was kept, so the unseen message is still unread"
    await again.read(DAEMON)
    third = Gateway(backend, settings(tmp_path))
    await third.start(watch=False)
    assert third.threads()[0]["unread"] == 0


# -- sending ---------------------------------------------------------------------------------------------------
async def test_a_message_to_a_daemon_asks_for_an_answer_and_the_chat_shows_only_what_was_typed(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    await gateway.refresh()

    sent = await gateway.send(DAEMON, "  run the tests \r\n")

    assert sent == {"to": "d", "disposition": "started", "direct": False}
    ((to, body),) = backend.sent
    assert to == DAEMON and body.startswith("run the tests\n\n[Web gateway:") and GATEWAY_ID in body
    assert strip_reply_request(body) == "run the tests"
    assert (await gateway.thread(DAEMON))["items"] == [{"kind": "out", "text": "run the tests"}]


async def test_a_message_to_a_session_with_a_person_at_it_is_sent_as_typed_unless_an_answer_is_asked_for(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_peer(PEER, "fix-parser", workspace="/w/p")
    await gateway.refresh()

    await gateway.send(PEER, "got a minute?")
    await gateway.send(PEER, "reply please", reply=True)
    await gateway.send(PEER, "no need", reply=False)

    assert [body for _, body in backend.sent][0] == "got a minute?"
    assert "send_message" in backend.sent[1][1] and backend.sent[2][1] == "no need"


async def test_a_message_to_a_busy_daemon_is_queued_and_says_so(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.set_status(DAEMON, "working")
    await gateway.refresh()

    assert (await gateway.send(DAEMON, "next"))["disposition"] == "queued"


async def test_a_message_that_is_empty_or_too_long_is_refused_before_the_broker_hears_of_it(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.set_limits(SendLimits(max_text=200))
    await gateway.refresh()

    with pytest.raises(GatewayError) as empty:
        await gateway.send(DAEMON, "   \n ")
    with pytest.raises(GatewayError) as long:
        await gateway.send(DAEMON, "x" * 190)

    assert (empty.value.status, empty.value.code) == (400, "empty")
    assert (long.value.status, long.value.code) == (413, "too_long")
    assert 0 < long.value.extra["limit"] < 190, "the room left once the request for an answer is counted"
    assert backend.sent == []
    await gateway.send(DAEMON, "x" * 190, reply=False)


async def test_the_gateway_stops_at_what_the_broker_allows_before_the_broker_has_to_refuse(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.set_limits(SendLimits(rate_limit=2, rate_window=60.0))
    await gateway.refresh()

    await gateway.send(DAEMON, "one")
    await gateway.send(DAEMON, "two")
    with pytest.raises(GatewayError) as refused:
        await gateway.send(DAEMON, "three")

    assert (refused.value.status, refused.value.code) == (429, "rate")
    assert refused.value.extra["retry_after"] >= 1
    assert len(backend.sent) == 2
    assert gateway.status()["limits"]["used"] == 2


@pytest.mark.parametrize(
    ("reason", "status", "uncertain"),
    [
        ("busy", 503, False),
        ("gone", 410, False),
        ("rejected", 409, False),
        ("timeout", 504, True),
        ("lost", 504, True),
        ("offline", 503, False),
        ("surprise", 400, False),
    ],
)
async def test_a_send_the_broker_refused_keeps_its_reason_and_a_lost_one_says_it_may_have_arrived(
    tmp_path, reason, status, uncertain
):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    await gateway.refresh()
    backend.fail = SendError(reason, "the broker's words")

    with pytest.raises(GatewayError) as refused:
        await gateway.send(DAEMON, "hello")

    assert (refused.value.status, refused.value.code, str(refused.value)) == (status, reason, "the broker's words")
    assert refused.value.extra["uncertain"] is uncertain


async def test_the_page_sends_a_follow_up_so_it_never_steers_a_live_turn(tmp_path):
    from zettcode.gateway.backend import SdkBackend
    from zettcode.sdk.types import Delivered

    backend = SdkBackend(tmp_path / "work", tmp_path / "gw")
    calls: list[tuple[str, str, dict[str, object]]] = []

    class Client:
        async def send(self, to: str, text: str, **options: object) -> Delivered:
            calls.append((to, text, options))
            return Delivered("api", "queued")

    backend._client = Client()  # type: ignore[assignment]
    sent = await backend.send("api", "hello", direct=True)

    assert sent.disposition == "queued"
    assert calls == [("api", "hello", {"direct": True, "mode": "followup", "images": ()})]


# -- what arrives ----------------------------------------------------------------------------------------------
async def test_a_message_from_a_program_with_no_stored_conversation_is_a_chat_of_what_it_sent(tmp_path):
    gateway, backend = await make(tmp_path)
    queue = gateway.subscribe()
    drained(queue)

    receipt = backend.inbound("external:ci", "ci", "build 42 is red", via="external")
    await gateway.refresh()

    assert receipt.accepted and receipt.disposition == "delivered"
    (view,) = gateway.threads()
    assert (view["id"], view["kind"], view["name"], view["online"], view["unread"]) == (
        "external:ci",
        "external",
        "ci",
        False,
        1,
    )
    assert view["preview"] == "build 42 is red"
    opened = await gateway.thread("external:ci")
    assert opened["items"] == [{"kind": "in", "text": "build 42 is red", "via": "external", "sender": "ci"}]
    kinds = [event["type"] for event in drained(queue)]
    assert kinds[0] == "thread" and "inbound" in kinds and "threads" in kinds
    await gateway.read("external:ci")
    assert gateway.threads()[0]["unread"] == 0


async def test_what_a_daemon_sends_us_is_shown_once_from_its_conversation_and_not_again_from_the_message(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.say(DAEMON, Message("assistant", "baseline"))
    await gateway.refresh()

    backend.say(DAEMON, reply("the answer"))
    backend.inbound(DAEMON, "d", "the answer")
    await gateway.refresh()

    opened = await gateway.thread(DAEMON)
    assert [item["kind"] for item in opened["items"]] == ["in", "reply"]
    assert gateway.threads()[0]["unread"] == 1


# -- daemons ---------------------------------------------------------------------------------------------------
async def test_a_daemon_is_started_with_what_the_form_chose_and_listed_at_once(tmp_path):
    gateway, backend = await make(tmp_path)
    work = tmp_path / "work"
    (work / "api").mkdir()

    answer = await gateway.spawn(
        {
            "workspace": str(work / "api"),
            "model": "deep",
            "effort": "high",
            "name": "  Re\x07view   er ",
            "permission": "deny",
            "system_prompt": "  You review changes.\n",
        }
    )

    assert backend.spawned == [
        {
            "workspace": str((work / "api").resolve()),
            "model": "deep",
            "effort": "high",
            "resume": None,
            "name": "Review er",
            "permission": "deny",
            "system_prompt": "You review changes.",
            "harness": None,
            "collaboration_mode": None,
        }
    ]
    assert answer["thread"]["kind"] == "daemon" and answer["thread"]["name"] == "Review er"
    assert "first" not in answer


async def test_the_shell_level_defaults_to_safe_and_full_needs_the_command_line_to_have_allowed_it(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    await gateway.spawn({"workspace": work})
    assert backend.spawned[-1]["permission"] == "safe"

    with pytest.raises(GatewayError) as refused:
        await gateway.spawn({"workspace": work, "permission": "full"})
    assert (refused.value.status, refused.value.code) == (403, "forbidden")
    with pytest.raises(GatewayError) as unknown:
        await gateway.spawn({"workspace": work, "permission": "auto"})
    assert (unknown.value.status, unknown.value.code) == (400, "invalid")
    assert len(backend.spawned) == 1

    allowed, other = await make(tmp_path, allow_full=True)
    await allowed.spawn({"workspace": work, "permission": "full"})
    assert other.spawned[-1]["permission"] == "full"


async def test_a_daemon_cannot_be_started_outside_the_roots_or_where_there_is_no_directory(tmp_path):
    gateway, backend = await make(tmp_path)
    work = tmp_path / "work"
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (work / "link").symlink_to(outside)
    (work / "file.txt").write_text("x")

    for text, status in (
        ("", 400),
        ("\x00", 400),
        (str(outside), 403),
        (str(work / ".." / "elsewhere"), 403),
        (str(work / "link"), 403),
        (str(work / "missing"), 400),
        (str(work / "file.txt"), 400),
    ):
        with pytest.raises(GatewayError) as refused:
            await gateway.spawn({"workspace": text})
        assert refused.value.status == status, text
    assert backend.spawned == []


async def test_a_gateway_with_no_roots_starts_nothing(tmp_path):
    gateway, backend = await make(tmp_path, roots=())

    with pytest.raises(GatewayError) as refused:
        await gateway.spawn({"workspace": str(tmp_path)})

    assert refused.value.status == 403 and backend.spawned == []


async def test_a_model_or_a_level_the_configuration_does_not_have_is_refused(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")

    for form in (
        {"workspace": work, "model": "nonesuch"},
        {"workspace": work, "model": "fast", "effort": "medium"},
        {"workspace": work, "effort": "medium"},
        {"workspace": work, "resume": "../x"},
    ):
        with pytest.raises(GatewayError) as refused:
            await gateway.spawn(form)
        assert refused.value.status == 400, form
    await gateway.spawn({"workspace": work, "effort": "high"})
    assert backend.spawned[-1]["model"] is None and backend.spawned[-1]["effort"] == "high"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (DaemonStartError("no model is configured"), 502, "start_failed"),
        (SessionLockedError("open in another process"), 409, "locked"),
    ],
)
async def test_a_daemon_that_would_not_start_is_reported_with_what_it_said(tmp_path, error, status, code):
    gateway, backend = await make(tmp_path)
    backend.fail_spawn = error

    with pytest.raises(GatewayError) as refused:
        await gateway.spawn({"workspace": str(tmp_path / "work")})

    assert (refused.value.status, refused.value.code) == (status, code)


async def test_the_first_message_goes_once_the_daemon_is_reachable_and_a_failure_of_it_does_not_undo_the_start(
    tmp_path,
):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")

    answer = await gateway.spawn({"workspace": work, "message": "start with the tests"})
    assert answer["first"]["ok"] is True and answer["first"]["disposition"] == "started"
    assert backend.sent[0][1].startswith("start with the tests")

    backend.fail = SendError("busy", "too many waiting")
    failed = await gateway.spawn({"workspace": work, "message": "again"})
    assert failed["first"]["ok"] is False and failed["first"]["error"]["code"] == "busy"
    assert failed["thread"] is not None


async def test_a_stopped_daemon_is_started_again_in_one_call_as_it_was_on_its_own_conversation(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(
        DAEMON,
        work,
        name="reviewer",
        status="dead",
        online=False,
        permission="safe",
        system_prompt="You review changes. You do not edit files.",
    )
    backend.histories[DAEMON] = []
    await gateway.refresh()

    answer = await gateway.restart(DAEMON)

    assert backend.spawned == [
        {
            "workspace": work,
            "model": "fast",
            "effort": None,
            "resume": DAEMON,
            "name": "reviewer",
            "permission": "safe",
            "system_prompt": "You review changes. You do not edit files.",
            "harness": None,
            "collaboration_mode": None,
        }
    ]
    assert answer["thread"]["id"] == DAEMON and answer["thread"]["status"] != "dead" and "note" not in answer


async def test_a_restart_says_what_it_could_not_do_instead_of_starting_something_else(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon("01running0000000", work, name="up")
    backend.add_daemon("01nofolder000000", "", name="lost", status="dead", online=False)
    backend.add_daemon("01outside0000000", "/", name="out", status="dead", online=False)
    backend.add_daemon("01full0000000000", work, name="full", status="dead", online=False, permission="full")
    for stored in ("01outside0000000", "01full0000000000"):
        backend.histories[stored] = []
    await gateway.refresh()

    cases = [
        ("01nothere0000000", 404, "not_found"),
        ("../x", 400, "invalid"),
        ("01running0000000", 409, "running"),
        ("01nofolder000000", 409, "no_workspace"),
        ("01outside0000000", 403, "forbidden"),
        ("01full0000000000", 403, "forbidden"),
    ]
    for session_id, status, code in cases:
        with pytest.raises(GatewayError) as refused:
            await gateway.restart(session_id)
        assert (refused.value.status, refused.value.code) == (status, code), session_id
    assert backend.spawned == []


async def test_a_restart_keeps_a_reasoning_level_the_model_still_has_and_drops_one_it_no_longer_does(tmp_path):
    work = str(tmp_path / "work")
    for efforts, kept in ((("low", "high"), "high"), (("low",), None)):
        gateway, backend = await make(tmp_path)
        backend.model_list = [model("fast", *efforts)]
        info = backend.add_daemon(DAEMON, work, name="lvl", status="dead", online=False)
        backend.daemon_list[DAEMON] = dataclasses.replace(info, effort="high")
        backend.histories[DAEMON] = []
        await gateway.refresh()

        answer = await gateway.restart(DAEMON)

        assert backend.spawned[0]["effort"] == kept and backend.spawned[0]["model"] == "fast"
        assert ("note" in answer) is (kept is None)
        if kept is None:
            assert "high" in answer["note"]


async def test_a_second_restart_while_the_first_is_starting_is_told_so_and_starts_nothing_twice(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, str(tmp_path / "work"), name="slow", status="dead", online=False)
    backend.histories[DAEMON] = []
    await gateway.refresh()
    gate = asyncio.Event()
    real_spawn = backend.spawn

    async def slow_spawn(*args: object, **kwargs: object):
        await gate.wait()
        return await real_spawn(*args, **kwargs)  # type: ignore[arg-type]

    backend.spawn = slow_spawn  # type: ignore[method-assign]
    first = asyncio.create_task(gateway.restart(DAEMON))
    for _ in range(5):
        await asyncio.sleep(0)

    with pytest.raises(GatewayError) as second:
        await gateway.restart(DAEMON)
    with pytest.raises(GatewayError) as deletion:
        await gateway.delete(DAEMON)
    gate.set()
    await first

    assert (second.value.status, second.value.code) == (409, "starting")
    assert (deletion.value.status, deletion.value.code) == (409, "busy")
    assert len(backend.spawned) == 1 and not backend.deleted


async def test_a_restart_of_a_daemon_that_never_had_a_conversation_says_so_instead_of_starting_another(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, str(tmp_path / "work"), name="blank", status="dead", online=False)
    await gateway.refresh()

    with pytest.raises(GatewayError) as refused:
        await gateway.restart(DAEMON)

    assert (refused.value.status, refused.value.code) == (409, "nothing_to_resume")
    assert backend.spawned == []


async def test_a_restart_of_a_daemon_whose_model_was_removed_uses_the_default_and_says_so(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="old", status="dead", online=False, model_name="retired")
    backend.histories[DAEMON] = []
    await gateway.refresh()

    answer = await gateway.restart(DAEMON)

    assert backend.spawned[0]["model"] is None and backend.spawned[0]["effort"] is None
    assert "retired" in answer["note"]


# -- external harness bots ---------------------------------------------------------------------------------------
async def test_a_harness_bot_is_started_with_its_harness_mode_and_vendor_model(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    answer = await gateway.spawn(
        {
            "workspace": work,
            "harness": "codex",
            "model": "gpt-5-codex",
            "effort": "high",
            "name": "  Code   x ",
            "permission": "read-only",
            "collaboration_mode": "plan",
            "system_prompt": "  Review changes.\n",
        }
    )

    assert backend.spawned == [
        {
            "workspace": work,
            "model": "gpt-5-codex",
            "effort": "high",
            "resume": None,
            "name": "Code x",
            "permission": "read-only",
            "system_prompt": "Review changes.",
            "harness": "codex",
            "collaboration_mode": "plan",
        }
    ]
    assert answer["thread"]["kind"] == "daemon"
    assert answer["thread"]["harness"] == "codex"
    assert answer["thread"]["model"] == "gpt-5-codex"
    assert "provider" not in answer["thread"]


async def test_a_harness_bot_sends_its_first_message_as_typed_when_it_can_be_reached(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    answer = await gateway.spawn({"workspace": work, "harness": "codex", "name": "codex", "message": "check the tests"})

    assert answer["first"]["ok"] is True
    assert backend.sent[-1][1] == "check the tests" and backend.direct_sent == [True]
    assert backend.spawned[-1]["harness"] == "codex"


@pytest.mark.parametrize(
    ("harness", "permission"), [("codex", "workspace-write"), ("claude-code", "auto"), ("agy", "auto")]
)
async def test_a_harness_bot_defaults_to_its_harnesses_permission(tmp_path, harness, permission):
    gateway, backend = await make(tmp_path, allow_full=True)

    await gateway.spawn({"workspace": str(tmp_path / "work"), "harness": harness, "permission": "  "})

    assert backend.spawned[-1]["harness"] == harness
    assert backend.spawned[-1]["permission"] == permission
    assert backend.spawned[-1]["model"] is None and backend.spawned[-1]["effort"] is None
    assert backend.spawned[-1]["collaboration_mode"] is None


async def test_an_unknown_or_mistyped_harness_is_refused(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    with pytest.raises(GatewayError) as unknown:
        await gateway.spawn({"workspace": work, "harness": "nonesuch"})
    assert (unknown.value.status, unknown.value.code) == (400, "invalid")
    assert "nonesuch" in str(unknown.value)
    for raw in (" codex ", 5, False):
        with pytest.raises(GatewayError) as refused:
            await gateway.spawn({"workspace": work, "harness": raw})
        assert (refused.value.status, refused.value.code) == (400, "invalid"), raw
    assert backend.spawned == []


async def test_a_harness_permission_outside_its_modes_is_refused(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    with pytest.raises(GatewayError) as claude:
        await gateway.spawn({"workspace": work, "harness": "claude-code", "permission": "safe"})
    assert (claude.value.status, claude.value.code) == (400, "invalid")
    assert "Claude Code permission must be deny or auto" in str(claude.value)
    with pytest.raises(GatewayError) as agy:
        await gateway.spawn({"workspace": work, "harness": "agy", "permission": "deny"})
    assert "AGY permission must be auto" in str(agy.value)
    with pytest.raises(GatewayError) as codex:
        await gateway.spawn({"workspace": work, "harness": "codex", "permission": "auto"})
    assert "Codex permission must be read-only or workspace-write" in str(codex.value)
    assert backend.spawned == []


async def test_a_harness_collaboration_mode_is_default_or_plan(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    with pytest.raises(GatewayError) as refused:
        await gateway.spawn({"workspace": work, "harness": "codex", "collaboration_mode": "chat"})
    assert (refused.value.status, refused.value.code) == (400, "invalid")
    for harness in ("claude-code", "agy"):
        with pytest.raises(GatewayError) as unsupported:
            await gateway.spawn({"workspace": work, "harness": harness, "collaboration_mode": "plan"})
        assert (unsupported.value.status, unsupported.value.code) == (400, "invalid"), harness
        assert "do not support --collaboration-mode plan" in str(unsupported.value)
    assert backend.spawned == []
    await gateway.spawn({"workspace": work, "harness": "codex", "collaboration_mode": "  "})
    assert backend.spawned[-1]["collaboration_mode"] is None


async def test_an_explicit_default_collaboration_mode_is_left_to_the_daemons_own_default(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    for harness in ("codex", "claude-code", "agy"):
        await gateway.spawn({"workspace": work, "harness": harness, "collaboration_mode": "default"})
        assert backend.spawned[-1]["harness"] == harness
        assert backend.spawned[-1]["collaboration_mode"] is None, (
            "a daemon refuses --collaboration-mode default unless its adapter declares collaboration modes"
        )


async def test_a_harness_effort_only_starts_where_the_harness_supports_one(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    with pytest.raises(GatewayError) as refused:
        await gateway.spawn({"workspace": work, "harness": "claude-code", "effort": "high"})
    assert (refused.value.status, refused.value.code) == (400, "invalid")
    assert "Claude Code daemons do not support --effort" in str(refused.value)
    assert backend.spawned == []
    await gateway.spawn({"workspace": work, "harness": "codex", "effort": "high"})
    assert backend.spawned[-1]["effort"] == "high"


async def test_a_harness_model_and_effort_are_text(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    for key, said in (("model", "model must be text"), ("effort", "effort must be text")):
        with pytest.raises(GatewayError) as refused:
            await gateway.spawn({"workspace": work, "harness": "codex", key: 5})
        assert (refused.value.status, refused.value.code) == (400, "invalid"), key
        assert said in str(refused.value)
    with pytest.raises(GatewayError) as spaced:
        await gateway.spawn({"workspace": work, "harness": "codex", "effort": "high effort"})
    assert (spaced.value.status, spaced.value.code) == (400, "invalid")
    for bad_model in ("gpt 5", "gpt\x005"):
        with pytest.raises(GatewayError) as malformed:
            await gateway.spawn({"workspace": work, "harness": "codex", "model": bad_model})
        assert (malformed.value.status, malformed.value.code) == (400, "invalid"), bad_model
        assert "model is a single token" in str(malformed.value)
    assert backend.spawned == []
    await gateway.spawn({"workspace": work, "harness": "codex", "model": " ", "effort": " "})
    assert backend.spawned[-1]["model"] is None and backend.spawned[-1]["effort"] is None


async def test_no_spawn_argument_carries_a_null_character(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    for form in (
        {"workspace": work, "harness": "codex", "system_prompt": "Review\x00changes"},
        {"workspace": work, "system_prompt": "Review\x00changes"},
    ):
        with pytest.raises(GatewayError) as refused:
            await gateway.spawn(form)
        assert (refused.value.status, refused.value.code) == (400, "invalid"), form
        assert "null character" in str(refused.value)
    assert backend.spawned == []


async def test_no_spawn_argument_carries_an_unpaired_surrogate(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")

    for form in (
        {"workspace": work, "harness": "codex", "system_prompt": "Review\ud800changes"},
        {"workspace": work, "system_prompt": "Review\ud800changes"},
    ):
        with pytest.raises(GatewayError) as refused:
            await gateway.spawn(form)
        assert (refused.value.status, refused.value.code) == (400, "invalid"), form
        assert "unpaired surrogate" in str(refused.value)
    assert backend.spawned == []
    await gateway.spawn({"workspace": work, "harness": "codex", "name": "emoji", "system_prompt": "Review 😀"})
    assert backend.spawned[-1]["system_prompt"] == "Review 😀", "a real astral character is not a surrogate"


async def test_no_full_refuses_an_external_harness_bot(tmp_path):
    gateway, backend = await make(tmp_path)

    with pytest.raises(GatewayError) as refused:
        await gateway.spawn({"workspace": str(tmp_path / "work"), "harness": "codex"})

    assert (refused.value.status, refused.value.code) == (403, "forbidden")
    assert "--no-full" in str(refused.value)
    assert backend.spawned == []


async def test_no_full_refuses_to_restart_a_harness_bot(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", status="dead", online=False, harness="codex", permission="read-only")
    backend.external_pages[DAEMON] = HistoryPage((HistoryEvent(1, "user", {"text": "hi"}),), None)
    await gateway.refresh()

    with pytest.raises(GatewayError) as refused:
        await gateway.restart(DAEMON)

    assert (refused.value.status, refused.value.code) == (403, "forbidden")
    assert backend.spawned == []


async def test_the_native_harness_name_keeps_the_native_form(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")

    await gateway.spawn({"workspace": work, "harness": "zettcode"})
    assert backend.spawned[-1]["harness"] is None and backend.spawned[-1]["permission"] == "safe"
    with pytest.raises(GatewayError) as refused:
        await gateway.spawn({"workspace": work, "harness": "zettcode", "permission": "auto"})
    assert (refused.value.status, refused.value.code) == (400, "invalid")
    with pytest.raises(GatewayError) as full:
        await gateway.spawn({"workspace": work, "harness": "zettcode", "permission": "full"})
    assert (full.value.status, full.value.code) == (403, "forbidden")


async def test_a_harness_thread_exposes_its_harness_and_a_native_one_does_not(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon("01harness00", work, name="codex", harness="codex")
    backend.add_daemon(DAEMON, work, name="native")
    backend.add_peer(PEER, "claude", harness="claude-code")
    backend.add_peer("01plain", "plain", harness="zettcode")
    await gateway.refresh()

    by_id = {view["id"]: view for view in gateway.threads()}

    assert by_id["01harness00"]["kind"] == "daemon" and by_id["01harness00"]["harness"] == "codex"
    assert "provider" not in by_id["01harness00"] and not by_id["01harness00"]["agent"]
    assert by_id[PEER]["harness"] == "claude-code"
    assert by_id[DAEMON]["harness"] is None
    assert by_id["01plain"]["harness"] is None


async def test_a_stopped_harness_bot_restarts_with_its_harness_permission_and_vendor_model(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")
    backend.add_daemon(
        DAEMON,
        work,
        name="codex-bot",
        status="dead",
        online=False,
        model_name="gpt-5-codex",
        permission="read-only",
        harness="codex",
        system_prompt="You review changes.",
        effort="high",
        collaboration_mode="plan",
    )
    backend.external_pages[DAEMON] = HistoryPage((HistoryEvent(1, "user", {"text": "hi"}),), None)
    await gateway.refresh()

    answer = await gateway.restart(DAEMON)

    assert backend.external_asked == [(DAEMON, work, "codex", None, 1)]
    assert backend.spawned == [
        {
            "workspace": work,
            "model": "gpt-5-codex",
            "effort": "high",
            "resume": DAEMON,
            "name": "codex-bot",
            "permission": "read-only",
            "system_prompt": "You review changes.",
            "harness": "codex",
            "collaboration_mode": "plan",
        }
    ]
    assert answer["thread"]["harness"] == "codex" and "note" not in answer


async def test_a_restart_of_a_harness_bot_keeps_a_model_the_native_config_does_not_have(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")
    backend.add_daemon(
        DAEMON,
        work,
        name="claude-bot",
        status="dead",
        online=False,
        model_name="claude-sonnet-4-5",
        permission="auto",
        harness="claude-code",
    )
    backend.external_pages[DAEMON] = HistoryPage((HistoryEvent(1, "assistant", {"text": "hi"}),), None)
    await gateway.refresh()

    answer = await gateway.restart(DAEMON)

    assert backend.spawned[0]["harness"] == "claude-code"
    assert backend.spawned[0]["model"] == "claude-sonnet-4-5"
    assert backend.spawned[0]["effort"] is None
    assert backend.spawned[0]["collaboration_mode"] is None, "a default mode is left to the daemon's own record"
    assert "note" not in answer


async def test_a_restart_of_a_harness_bot_outside_the_roots_reads_nothing_and_says_forbidden(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    backend.add_daemon(DAEMON, "/", name="codex", status="dead", online=False, harness="codex", permission="read-only")
    backend.external_pages[DAEMON] = HistoryPage((HistoryEvent(1, "user", {"text": "hi"}),), None)
    await gateway.refresh()

    with pytest.raises(GatewayError) as refused:
        await gateway.restart(DAEMON)

    assert (refused.value.status, refused.value.code) == (403, "forbidden")
    assert backend.external_asked == [] and backend.spawned == []


async def test_a_restart_of_a_harness_bot_without_a_saved_permission_uses_the_harnesses_default(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")
    info = backend.add_daemon(DAEMON, work, name="codex", status="dead", online=False, harness="codex")
    backend.daemon_list[DAEMON] = dataclasses.replace(info, permission=None)
    backend.external_pages[DAEMON] = HistoryPage((HistoryEvent(1, "user", {"text": "hi"}),), None)
    await gateway.refresh()

    await gateway.restart(DAEMON)

    assert backend.spawned[0]["permission"] == "workspace-write"


async def test_a_restart_of_a_harness_bot_with_no_local_history_says_there_is_nothing_to_resume(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")
    backend.add_daemon(
        "01nojournal", work, name="codex", status="dead", online=False, harness="codex", permission="read-only"
    )
    backend.add_daemon(
        "01emptyjp", work, name="empty", status="dead", online=False, harness="codex", permission="read-only"
    )
    backend.external_pages["01emptyjp"] = HistoryPage((), None)
    await gateway.refresh()

    for session_id in ("01nojournal", "01emptyjp"):
        with pytest.raises(GatewayError) as refused:
            await gateway.restart(session_id)
        assert (refused.value.status, refused.value.code) == (409, "nothing_to_resume"), session_id
    assert backend.spawned == []
    assert backend.external_asked == [
        ("01nojournal", work, "codex", None, 1),
        ("01emptyjp", work, "codex", None, 1),
    ]


async def test_a_restart_whose_harness_journal_cannot_be_read_lets_the_start_report_it(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="codex", status="dead", online=False, harness="codex", permission="read-only")
    await gateway.refresh()

    async def unreadable(*args: object, **kwargs: object) -> HistoryPage:
        raise OSError("disk is gone")

    backend.external_history = unreadable  # type: ignore[method-assign]
    answer = await gateway.restart(DAEMON)

    assert answer["thread"]["id"] == DAEMON and len(backend.spawned) == 1


async def test_a_native_harness_record_restarts_through_the_native_path(tmp_path):
    gateway, backend = await make(tmp_path)
    work = str(tmp_path / "work")
    backend.add_daemon(DAEMON, work, name="native", status="dead", online=False, harness="zettcode")
    backend.histories[DAEMON] = []
    await gateway.refresh()

    answer = await gateway.restart(DAEMON)

    assert backend.external_asked == []
    assert backend.spawned[0]["harness"] is None and backend.spawned[0]["permission"] == "safe"
    assert answer["thread"]["harness"] is None


async def test_the_form_is_told_the_installed_external_harnesses(tmp_path):
    gateway, backend = await make(tmp_path, allow_full=True)

    config = await gateway.config()
    entries = {entry["id"]: entry for entry in config["harnesses"]}

    assert list(entries) == ["codex", "claude-code", "agy"]
    assert entries["codex"] == {
        "id": "codex",
        "title": "Codex",
        "permissions": ["read-only", "workspace-write"],
        "default_permission": "workspace-write",
        "models": [],
        "collaboration_modes": ["default", "plan"],
    }
    assert entries["claude-code"]["permissions"] == ["deny", "auto"]
    assert entries["claude-code"]["default_permission"] == "auto"
    assert entries["claude-code"]["models"] == [{"id": "sonnet", "label": "Claude Sonnet (fallback alias)"}]
    assert entries["claude-code"]["collaboration_modes"] == ["default"]
    assert entries["agy"]["permissions"] == ["auto"] and entries["agy"]["default_permission"] == "auto"
    assert config["permissions"] == ["deny", "ask", "safe", "full"], "the native levels stay for the native form"


async def test_harness_models_returns_its_choices_and_fallback_without_native_validation(tmp_path, monkeypatch):
    gateway, backend = await make(tmp_path)
    work = tmp_path / "work"
    backend.harness_model_answers["codex"] = ([("gpt-5", "GPT-5"), ("gpt-5-mini", "GPT-5 mini")], False)

    answer = await gateway.harness_models("codex", work)

    assert answer == {
        "models": [{"id": "gpt-5", "label": "GPT-5"}, {"id": "gpt-5-mini", "label": "GPT-5 mini"}],
        "fallback": False,
    }
    assert backend.harness_models_asked == [("codex", work)]
    with pytest.raises(GatewayError) as unknown:
        await gateway.harness_models("nonesuch", work)
    assert (unknown.value.status, unknown.value.code) == (404, "not_found")
    backend.harness_model_answers.pop("codex")
    with pytest.raises(GatewayError) as unreachable:
        await gateway.harness_models("codex", work)
    assert (unreachable.value.status, unreachable.value.code) == (404, "not_found")

    monkeypatch.setattr(service_module, "MODEL_CATALOG_TIMEOUT", 0.01)

    async def slow(harness: str, workspace: Path) -> tuple[list[tuple[str, str]], bool]:
        await asyncio.sleep(1)
        return [], False

    backend.harness_models = slow  # type: ignore[method-assign]
    with pytest.raises(GatewayError) as late:
        await gateway.harness_models("codex", work)
    assert (late.value.status, late.value.code) == (504, "model_catalog")

    async def broken(harness: str, workspace: Path) -> tuple[list[tuple[str, str]], bool]:
        raise RuntimeError("vendor secret")

    backend.harness_models = broken  # type: ignore[method-assign]
    with pytest.raises(GatewayError) as failed:
        await gateway.harness_models("codex", work)
    assert (failed.value.status, failed.value.code) == (502, "model_catalog")
    assert "secret" not in str(failed.value)


async def test_a_direct_harness_daemon_gets_the_text_as_typed_and_no_reply_request(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, str(tmp_path / "work"), name="codex", harness="codex", direct=True)
    await gateway.refresh()

    await gateway.send(DAEMON, "check the tests")

    assert backend.sent == [(DAEMON, "check the tests")]
    assert backend.direct_sent == [True]


async def test_an_online_harness_daemon_can_join_and_be_invited_to_a_group(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, str(tmp_path / "work"), name="codex", harness="codex")
    backend.graph_data["groups"] = [{"name": "review", "created": 1.0, "members": [], "last": None}]
    await gateway.refresh()

    invited = await gateway.invite_group("review", DAEMON)
    created = await gateway.create_group("team", [DAEMON])

    assert invited == {"group": "review", "member": DAEMON}
    assert created == {"group": "team", "members": [GATEWAY_ID, DAEMON]}
    assert backend.invited == [("review", DAEMON)]
    assert backend.created_groups == [("team", [GATEWAY_ID, DAEMON])]


async def test_a_daemon_is_stopped_by_its_id_and_stays_listed_until_it_is_deleted(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    await gateway.refresh()

    assert await gateway.stop(DAEMON) == {"result": "stopped; its record was kept"}
    [view] = gateway.threads()
    assert (view["status"], view["online"]) == ("dead", False) and backend.stopped == [DAEMON]
    for bad, status in (("01nothere", 404), ("../x", 400)):
        with pytest.raises(GatewayError) as refused:
            await gateway.stop(bad)
        assert refused.value.status == status

    assert await gateway.delete(DAEMON) == {"deleted": True, "result": "its record and its conversation were removed"}
    assert gateway.threads() == [] and backend.deleted == [DAEMON]
    with pytest.raises(GatewayError) as gone:
        await gateway.delete(DAEMON)
    assert gone.value.status == 404


async def test_a_working_daemon_is_not_stopped_without_force_and_a_running_one_is_not_deleted(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    await gateway.refresh()
    backend.peer_list[DAEMON] = dataclasses.replace(backend.peer_list[DAEMON], status="working")

    with pytest.raises(GatewayError) as busy:
        await gateway.stop(DAEMON)
    assert (busy.value.status, busy.value.code) == (409, "busy") and backend.stopped == []
    with pytest.raises(GatewayError) as running:
        await gateway.delete(DAEMON)
    assert running.value.status == 409 and backend.deleted == []

    assert await gateway.stop(DAEMON, force=True) == {"result": "stopped; its record was kept"}


async def test_online_threads_come_first_and_each_group_is_ordered_by_latest_activity(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon("01a", "/w", name="a", started_at=100.0)
    backend.add_daemon("01b", "/w", name="b", started_at=300.0, online=False)
    backend.add_daemon("01c", "/w", name="c", started_at=200.0)
    backend.add_daemon("01d", "/w", name="d", started_at=400.0, status="dead", online=False)
    await gateway.refresh()

    assert [view["id"] for view in gateway.threads()] == ["01c", "01a", "01d", "01b"]


async def test_a_daemons_log_is_read_and_an_unknown_daemon_has_none(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.logs[DAEMON] = "tool grep\n"

    assert await gateway.log(DAEMON) == {"text": "tool grep\n"}
    with pytest.raises(GatewayError) as refused:
        await gateway.log("01none")
    assert refused.value.status == 404


# -- configuration and folders ---------------------------------------------------------------------------------
async def test_the_form_is_told_the_models_the_roots_and_whether_full_is_allowed(tmp_path):
    gateway, _ = await make(tmp_path, allow_full=True)

    config = await gateway.config()

    assert [(model["name"], model["default"]) for model in config["models"]] == [("fast", True), ("deep", False)]
    assert config["models"][1]["efforts"] == ["low", "medium", "high"] and config["models"][1]["multimodal"]
    assert config["roots"] == [str((tmp_path / "work").resolve())]
    assert config["allow_full"] is True and config["permissions"] == ["deny", "ask", "safe", "full"]


async def test_the_folder_picker_lists_the_roots_then_their_folders_and_never_leaves_them(tmp_path):
    gateway, _ = await make(tmp_path)
    work = (tmp_path / "work").resolve()
    for name in ("beta", "Alpha", ".hidden"):
        (work / name).mkdir()
    (work / "alpha-file").write_text("x")
    (work / "Alpha" / "inner").mkdir()

    top = gateway.browse("")
    inside = gateway.browse(str(work))
    deeper = gateway.browse(str(work / "Alpha"))

    assert top == {"path": "", "parent": None, "dirs": [{"name": str(work), "path": str(work)}]}
    assert [entry["name"] for entry in inside["dirs"]] == ["Alpha", "beta"]
    assert inside["parent"] == "" and deeper["parent"] == str(work)
    assert [entry["name"] for entry in deeper["dirs"]] == ["inner"]
    with pytest.raises(GatewayError) as refused:
        gateway.browse(str(tmp_path))
    assert refused.value.status == 403


@pytest.mark.skipif(os.name == "nt", reason="one filesystem root is a POSIX idea: a Windows machine has one per drive")
async def test_with_the_whole_filesystem_allowed_the_picker_starts_at_home_and_can_go_up_to_the_top(tmp_path):
    gateway, _ = await make(tmp_path, roots=(Path("/"),))

    start = gateway.browse("")
    top = gateway.browse("/")

    assert start["path"] == str(Path.home().resolve()) and start["parent"] == str(Path.home().resolve().parent)
    assert top["parent"] is None


# -- events ----------------------------------------------------------------------------------------------------
async def test_a_page_is_given_everything_when_it_connects_and_what_changes_after(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    await gateway.refresh()
    queue = gateway.subscribe()

    (first,) = drained(queue)
    assert first["type"] == "threads" and [view["id"] for view in first["threads"]] == [DAEMON]
    assert first["status"]["gateway"]["id"] == GATEWAY_ID and first["status"]["broker"]["reachable"] is True

    await gateway.refresh()
    assert drained(queue) == [], "nothing changed, nothing is said"

    backend.say(DAEMON, Message("assistant", "hello"))
    await gateway.refresh()
    events = drained(queue)
    assert [event["type"] for event in events] == ["threads", "thread"] and events[1]["id"] == DAEMON

    backend.set_reachable(False)
    await gateway.refresh()
    (down,) = [event for event in drained(queue) if event["type"] == "threads"]
    assert down["status"]["broker"]["reachable"] is False

    gateway.unsubscribe(queue)
    backend.say(DAEMON, Message("assistant", "again"))
    await gateway.refresh()
    assert drained(queue) == []


async def test_a_page_that_stops_reading_is_dropped_and_the_others_go_on(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    slow, fast = gateway.subscribe(), gateway.subscribe()
    for number in range(300):
        backend.say(DAEMON, Message("assistant", f"m{number}"))
        await gateway.refresh()
        drained(fast)

    assert slow not in gateway._subscribers and fast in gateway._subscribers


async def test_the_watcher_looks_again_when_the_broker_says_something_moved(tmp_path):
    backend = FakeBackend()
    gateway = Gateway(backend, settings(tmp_path), poll=60.0)
    await gateway.start()
    try:
        queue = gateway.subscribe()
        drained(queue)

        backend.add_daemon(DAEMON, "/w", name="woken")
        for _ in range(100):
            if not queue.empty():
                break
            await asyncio.sleep(0.02)

        event = queue.get_nowait()
        assert event["type"] == "threads" and event["threads"][0]["name"] == "woken"
    finally:
        await gateway.close()
    assert backend.closed


async def test_a_session_that_takes_direct_prompts_gets_the_text_as_typed_and_is_not_asked_to_reply(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d", direct=True)
    await gateway.refresh()

    sent = await gateway.send(DAEMON, "run the tests")

    assert sent["direct"] is True and backend.sent == [(DAEMON, "run the tests")] and backend.direct_sent == [True]
    assert (await gateway.thread(DAEMON))["items"] == [{"kind": "user", "text": "run the tests"}]


async def test_a_session_that_cannot_take_one_falls_back_to_a_message_with_the_request_for_an_answer(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d", direct=False)
    await gateway.refresh()

    await gateway.send(DAEMON, "run the tests")

    assert backend.direct_sent == [False] and "[Web gateway:" in backend.sent[0][1]


async def test_an_unreachable_session_another_process_has_open_is_locked_until_that_process_lets_go(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d", status="dead", online=False)
    backend.say(DAEMON, Message("user", "hi"))
    backend.locked_ids.add(DAEMON)
    await gateway.refresh()
    assert gateway.threads()[0]["locked"] is True

    still = await gateway.recheck(DAEMON)
    backend.locked_ids.discard(DAEMON)
    freed = await gateway.recheck(DAEMON)

    assert still["locked"] is True and freed["locked"] is False
    with pytest.raises(GatewayError) as missing:
        await gateway.recheck("01nobody")
    assert missing.value.status == 404


async def test_a_session_with_a_person_at_it_shows_its_last_words_and_unread_without_being_opened_once(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.say(PEER, Message("assistant", "what it said before we looked"))
    backend.add_peer(PEER, "fix-parser", workspace="/w/p")
    await gateway.refresh()
    backend.say(PEER, Message("assistant", "a new thing it said"))

    await gateway.refresh()

    (view,) = [item for item in gateway.threads() if item["id"] == PEER]
    assert view["preview"] == "a new thing it said" and view["unread"] == 1


async def test_a_daemon_that_is_working_is_read_when_it_goes_quiet_too(tmp_path):
    """A running daemon is a peer; only a daemon nobody is running has a record and no roster entry to follow."""
    gateway, backend = await make(tmp_path)
    backend.add_daemon(DAEMON, "/w", name="d")
    backend.add_peer(DAEMON, "review-d", workspace="/w")
    await gateway.refresh()
    backend.set_status(DAEMON, "working")
    backend.say(DAEMON, Message("assistant", "partway"))
    await gateway.refresh()
    assert [item["preview"] for item in gateway.threads() if item["id"] == DAEMON] == [""]

    backend.set_status(DAEMON, "idle")
    await gateway.refresh()

    assert [item["preview"] for item in gateway.threads() if item["id"] == DAEMON] == ["partway"]


async def test_what_was_written_to_a_session_with_no_store_stays_in_the_conversation_and_is_not_unread(tmp_path):
    """An external agent has no store: the gateway's own record of the thread is all there is, and it must hold both sides."""
    gateway, backend = await make(tmp_path)
    backend.add_peer(AGENT, "claudecode", kind="external")
    await gateway.refresh()

    await gateway.send(AGENT, "你是谁")
    gateway._received(IncomingMessage(AGENT, "claudecode", "我是 Claude Code", via="external"))
    await gateway.refresh()

    opened = await gateway.thread(AGENT)
    assert [(item["kind"], item["text"]) for item in opened["items"]] == [
        ("out", "你是谁"),
        ("in", "我是 Claude Code"),
    ]
    assert opened["thread"]["preview"] == "我是 Claude Code", "the list shows what the session said last"
    assert opened["thread"]["unread"] == 1, "what this page wrote is not something to read"
    assert opened["unread_from"] == 1


async def test_a_message_arriving_in_a_thread_with_no_store_tells_the_open_page_to_redraw_it(tmp_path):
    """There is no store to notice a change in, so a page with the chat open would otherwise never see the answer."""
    gateway, backend = await make(tmp_path)
    backend.add_peer(AGENT, "claudecode", kind="external")
    queue = gateway.subscribe()
    await gateway.refresh()

    gateway._received(IncomingMessage(AGENT, "claudecode", "我是 Claude Code", via="external"))

    announced = []
    while not queue.empty():
        event = queue.get_nowait()
        if event["type"] == "thread":
            announced.append(event["id"])
    assert announced == [AGENT], "the chat is told it moved, as well as being told a message arrived"


async def test_a_message_a_session_with_no_store_never_took_is_taken_back_out_of_the_conversation(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_peer(AGENT, "claudecode", kind="external")
    await gateway.refresh()
    backend.fail = SendError("lost", "the broker did not answer")

    with pytest.raises(GatewayError):
        await gateway.send(AGENT, "never mind")

    assert (await gateway.thread(AGENT))["items"] == []


async def test_a_send_stopped_before_it_could_arrive_leaves_the_thread_as_it_was(tmp_path):
    """The page closed, or the gateway is shutting down: nothing was delivered, and nothing may look as if it was."""
    gateway, backend = await make(tmp_path)
    backend.add_peer(AGENT, "claudecode", kind="external")
    await gateway.refresh()

    async def stopped(*args: object, **kwargs: object) -> object:
        raise asyncio.CancelledError

    backend.send = stopped  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await gateway.send(AGENT, "hello")

    assert (await gateway.thread(AGENT))["items"] == []


async def test_of_two_identical_messages_the_one_that_failed_is_the_one_taken_back(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_peer(AGENT, "claudecode", kind="external")
    await gateway.refresh()
    await gateway.send(AGENT, "hello")
    gateway._received(IncomingMessage(AGENT, "claudecode", "an answer", via="external"))

    backend.fail = SendError("lost", "the broker did not answer")
    with pytest.raises(GatewayError):
        await gateway.send(AGENT, "hello")

    opened = await gateway.thread(AGENT)
    assert [(item["kind"], item["text"]) for item in opened["items"]] == [
        ("out", "hello"),
        ("in", "an answer"),
    ], "the first copy stays where it was, not the one that never went"


async def test_a_session_that_is_working_is_read_when_it_goes_quiet_and_not_at_every_look(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_peer(PEER, "fix-parser", workspace="/w/p")
    await gateway.refresh()
    backend.set_status(PEER, "working")
    backend.say(PEER, Message("assistant", "partway"))
    await gateway.refresh()
    assert [item["preview"] for item in gateway.threads() if item["id"] == PEER] == [""]

    backend.set_status(PEER, "idle")
    await gateway.refresh()

    assert [item["preview"] for item in gateway.threads() if item["id"] == PEER] == ["partway"]


async def test_a_refresh_failure_is_recorded_once_until_it_recovers(tmp_path, monkeypatch):
    gateway, _ = await make(tmp_path)
    records: list[str] = []

    def failed(*args, **kwargs):
        records.append("failed")

    def recovered(*args, **kwargs):
        records.append("recovered")

    monkeypatch.setattr(service_module.logger, "exception", failed)
    monkeypatch.setattr(service_module.logger, "info", recovered)

    async def broken() -> None:
        raise RuntimeError("the broker is down")

    async def differently_broken() -> None:
        raise ValueError("the roster changed shape")

    async def healthy() -> None:
        return None

    monkeypatch.setattr(gateway, "refresh", broken)
    await gateway._poll_once()
    await gateway._poll_once()
    assert records == ["failed"]

    monkeypatch.setattr(gateway, "refresh", differently_broken)
    await gateway._poll_once()
    assert records == ["failed", "failed"]

    monkeypatch.setattr(gateway, "refresh", healthy)
    await gateway._poll_once()
    assert records == ["failed", "failed", "recovered"]


# -- pictures --------------------------------------------------------------------------------------------------
import base64  # noqa: E402

from zettcode.sdk.types import Image  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


def picture(data: bytes = PNG, media_type: str = "image/png") -> dict[str, str]:
    return {"media_type": media_type, "data": base64.b64encode(data).decode()}


async def with_daemon(tmp_path: Path, *, model: str = "deep", direct: bool = True):
    gateway, backend = await make(tmp_path)
    backend.add_daemon("01d", str(tmp_path), name="d", model_name=model, direct=direct)
    await gateway.refresh()
    return gateway, backend


async def test_a_picture_goes_to_a_session_that_takes_chat_prompts_on_a_model_that_reads_it(tmp_path):
    gateway, backend = await with_daemon(tmp_path)

    sent = await gateway.send("01d", "what is this?", images=[picture()])

    assert sent["direct"] is True
    assert backend.sent == [("01d", "what is this?")]
    assert backend.pictures_sent[-1] == (Image(PNG, "image/png"),)


async def test_a_picture_with_no_words_is_a_message(tmp_path):
    gateway, backend = await with_daemon(tmp_path)

    await gateway.send("01d", "   ", images=[picture()])
    assert backend.sent[-1][1] == "" and len(backend.pictures_sent[-1]) == 1

    with pytest.raises(GatewayError) as nothing:
        await gateway.send("01d", "  ")
    assert nothing.value.code == "empty"


async def test_a_model_that_does_not_read_pictures_is_refused_before_anything_is_sent(tmp_path):
    gateway, backend = await with_daemon(tmp_path, model="fast")

    with pytest.raises(GatewayError) as refused:
        await gateway.send("01d", "look", images=[picture()])

    assert (refused.value.status, refused.value.code) == (400, "no_pictures")
    assert "fast does not accept pictures" in str(refused.value) and backend.sent == []


async def test_a_session_that_does_not_run_chat_text_as_its_own_prompt_is_not_sent_pictures(tmp_path):
    gateway, backend = await with_daemon(tmp_path, direct=False)

    with pytest.raises(GatewayError) as refused:
        await gateway.send("01d", "look", images=[picture()])

    assert refused.value.code == "no_pictures" and backend.sent == []


@pytest.mark.parametrize(
    ("raw", "status", "code"),
    [
        ("a picture", 400, "invalid"),
        ([picture()] * 5, 413, "too_long"),
        ([{"media_type": "image/png"}], 400, "invalid"),
        ([{"media_type": "image/tiff", "data": "AAAA"}], 400, "invalid"),
        ([{"media_type": "image/png", "data": "***"}], 400, "invalid"),
        ([picture(b"x" * (5 << 20))], 413, "too_long"),
        ([picture(b"x" * (3 << 20))] * 3, 413, "too_long"),
    ],
)
async def test_what_a_page_sends_as_a_picture_is_checked_in_its_own_terms(tmp_path, raw, status, code):
    gateway, backend = await with_daemon(tmp_path)

    with pytest.raises(GatewayError) as refused:
        await gateway.send("01d", "look", images=raw)

    assert (refused.value.status, refused.value.code) == (status, code) and backend.sent == []


async def test_a_pictures_chat_item_names_it_and_the_picture_is_served_by_that_name(tmp_path):
    gateway, backend = await with_daemon(tmp_path)
    await gateway.send("01d", "what is this?", images=[picture()])

    detail = await gateway.thread("01d")
    item = next(i for i in detail["items"] if i.get("images"))
    name = item["images"][0]["id"]
    assert item["kind"] == "user" and item["images"] == [{"id": name, "media_type": "image/png", "bytes": len(PNG)}]
    assert PNG.hex() not in str(detail), "the bytes are fetched, not sent with every refresh"

    assert await gateway.picture("01d", name) == (PNG, "image/png")
    for missing in ("nope", name[::-1]):
        with pytest.raises(GatewayError) as gone:
            await gateway.picture("01d", missing)
        assert gone.value.status == 404
    with pytest.raises(GatewayError):
        await gateway.picture("unknown-session", name)


def test_the_page_may_send_exactly_what_the_broker_takes():
    from zettcode.broker.protocol import MAX_IMAGE_BYTES, MAX_IMAGES, MAX_IMAGES_BYTES, MAX_MESSAGE_BODY
    from zettcode.gateway.app import MAX_SEND_BODY

    limits = SendLimits()
    assert (limits.max_images, limits.max_image_bytes, limits.max_images_bytes) == (
        MAX_IMAGES,
        MAX_IMAGE_BYTES,
        MAX_IMAGES_BYTES,
    )
    assert MAX_SEND_BODY == MAX_MESSAGE_BODY


async def test_serving_a_chats_pictures_reads_its_conversation_once(tmp_path):
    gateway, backend = await with_daemon(tmp_path)
    for shade in (1, 2, 3):
        await gateway.send("01d", f"picture {shade}", images=[picture(PNG + bytes([shade]))])
    names = [item["images"][0]["id"] for item in (await gateway.thread("01d"))["items"] if item.get("images")]
    reads = 0
    original = backend.history

    async def counted(session_id, workspace):
        nonlocal reads
        reads += 1
        return await original(session_id, workspace)

    backend.history = counted  # type: ignore[method-assign]
    for name in names:
        assert (await gateway.picture("01d", name))[0].startswith(PNG)
    assert reads == 0, "the chat was read when its page was, and its pictures are kept from then"

    gateway._pictures.clear()  # a gateway that has just started
    await gateway.picture("01d", names[0])
    await gateway.picture("01d", names[1])
    assert reads == 1, "one read fills it for every picture after"


async def test_only_a_few_chats_keep_their_pictures(tmp_path):
    from zettcode.gateway.service import PICTURE_CHATS

    gateway, _ = await make(tmp_path)
    for number in range(PICTURE_CHATS + 2):
        gateway._keep_pictures(
            f"s{number}", [Message("user", "x", pictures=(Image(PNG + bytes([number]), "image/png"),))]
        )
    assert list(gateway._pictures) == [f"s{n}" for n in range(2, PICTURE_CHATS + 2)], "the oldest chats go first"
    gateway._keep_pictures("s2", [Message("user", "x")])
    assert gateway._pictures["s2"] == {} and list(gateway._pictures)[-1] == "s2", (
        "a chat with none is remembered as that"
    )


async def test_a_name_that_is_not_there_is_answered_without_reading_anything(tmp_path):
    gateway, backend = await with_daemon(tmp_path)
    await gateway.send("01d", "look", images=[picture()])
    await gateway.send("01d", "words only")
    reads = 0
    original = backend.history

    async def counted(session_id, workspace):
        nonlocal reads
        reads += 1
        return await original(session_id, workspace)

    backend.history = counted  # type: ignore[method-assign]
    gateway._pictures.clear()
    absent = "0" * 20
    for _ in range(3):
        with pytest.raises(GatewayError) as gone:
            await gateway.picture("01d", absent)
        assert gone.value.status == 404
    assert reads == 1, "the first asks the conversation, every later one is answered from what it said"
    for not_a_name in ("x", "../../etc", "A" * 20, "0" * 21, ""):
        with pytest.raises(GatewayError):
            await gateway.picture("01d", not_a_name)
    assert reads == 1, "what cannot be a name is refused before anything is looked at"

    # A chat that holds no picture at all is just as quickly answered once it has been read.
    gateway._pictures.clear()
    backend.histories["01e"] = [Message("user", "hi")]
    backend.add_daemon("01e", str(tmp_path), name="e", model_name="deep", direct=True)
    await gateway.refresh()
    gateway._pictures.clear()
    before = reads
    for _ in range(3):
        with pytest.raises(GatewayError):
            await gateway.picture("01e", absent)
    assert reads == before + 1


async def test_a_chat_of_heavy_pictures_keeps_their_names_and_reads_their_bytes_when_asked(tmp_path, monkeypatch):
    from zettcode.gateway import service as module

    gateway, backend = await with_daemon(tmp_path)
    monkeypatch.setattr(module, "PICTURE_BYTES", 10)
    await gateway.send("01d", "look", images=[picture()])
    name = next(i["images"][0]["id"] for i in (await gateway.thread("01d"))["items"] if i.get("images"))
    assert gateway._pictures["01d"][name][0] is None, "the bytes are not held"
    reads = 0
    original = backend.history

    async def counted(session_id, workspace):
        nonlocal reads
        reads += 1
        return await original(session_id, workspace)

    backend.history = counted  # type: ignore[method-assign]
    assert await gateway.picture("01d", name) == (PNG, "image/png")
    assert reads == 1
    for _ in range(2):
        with pytest.raises(GatewayError):
            await gateway.picture("01d", "f" * 20)
    assert reads == 1, "and a name it does not hold still costs nothing"


@pytest.mark.parametrize(
    "raw",
    [
        [{"data": "AAAA"}],  # no type at all
        [{"media_type": 5, "data": "AAAA"}],
        [{"media_type": "text/html", "data": "AAAA"}],
        [{"media_type": "image/png", "data": "A" * (6 << 20)}],  # too long to be worth decoding
    ],
)
async def test_a_picture_is_judged_by_its_type_and_length_before_it_is_decoded(tmp_path, raw, monkeypatch):
    gateway, backend = await with_daemon(tmp_path)
    decoded = []
    monkeypatch.setattr(service_module.base64, "b64decode", lambda *a, **k: decoded.append(1) or b"")

    with pytest.raises(GatewayError):
        await gateway.send("01d", "look", images=raw)
    assert decoded == [] and backend.sent == []


# -- group chats ---------------------------------------------------------------------------------------------------
def group_message(number: int, name: str, sender: str, text: str) -> dict:
    return {
        "id": number,
        "ts": 1000.0 + number,
        "from": {"session_id": sender, "handle": sender[:3], "title": ""},
        "to": {"kind": "group", "name": name},
        "recipients": [],
        "text": text,
        "via": "agent",
        "hops": 1,
        "mode": "followup",
        "status": "delivered",
        "disposition": "queued",
    }


async def test_a_groups_own_messages_are_read_newest_first_and_an_unknown_group_is_not_found(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.graph_data["groups"] = [{"name": "team", "members": ["aaa1", "bbb2"], "created": 1.0}]
    backend.graph_data["recent"] = [
        group_message(1, "team", "aaa1", "hello"),
        group_message(2, "other", "bbb2", "elsewhere"),
        group_message(3, "team", "bbb2", "hi back"),
    ]

    page = await gateway.older("", 50, "#team")

    assert [m["text"] for m in page["messages"]] == ["hello", "hi back"]
    with pytest.raises(GatewayError) as unknown:
        await gateway.older(0, 50, "nope")
    assert unknown.value.status == 404
    with pytest.raises(GatewayError) as plain:
        await gateway.older(0, 50)
    assert plain.value.status == 400, "without a group a message id is still needed"


async def test_writing_to_a_group_the_gateway_is_in_goes_straight_out(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.graph_data["groups"] = [{"name": "team", "members": [GATEWAY_ID, "bbb2"], "created": 1.0}]

    answer = await gateway.send_group("#team", "  hello all \r\n")

    assert backend.group_sent == [("team", "hello all")] and backend.joined == []
    assert answer["delivered"] == [{"to": "bbb2"[:4], "disposition": "queued"}]


async def test_writing_to_a_group_it_is_not_in_joins_it_first(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.graph_data["groups"] = [{"name": "team", "members": ["bbb2"], "created": 1.0}]

    await gateway.send_group("team", "may I?")

    assert backend.joined == ["team"] and backend.group_sent == [("team", "may I?")]


async def test_a_group_message_must_have_text_and_the_group_must_exist(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.graph_data["groups"] = [{"name": "team", "members": [GATEWAY_ID], "created": 1.0}]

    with pytest.raises(GatewayError) as empty:
        await gateway.send_group("team", "   ")
    with pytest.raises(GatewayError) as unknown:
        await gateway.send_group("nope", "hello")

    assert empty.value.status == 400 and unknown.value.status == 404 and backend.group_sent == []


async def test_an_external_agent_is_listed_with_its_type(tmp_path):
    class Session:
        session_id = "agent-1"
        title = "Scribe"
        kind = "external"
        handle = "agent-1"
        joined: list[str] = []

        async def connect(self) -> None:
            pass

        async def close(self) -> None:
            pass

        async def join_group(self, group: str) -> None:
            self.joined.append(group)

    class Plugin(AgentPlugin):
        name = "echo"
        title = "Echo"
        description = "Answers with what it hears"
        avatar = "data:image/png;base64,AAAA"

        def create(self, session_id: str, title: str) -> Session:  # type: ignore[override]
            return Session()

    backend = FakeBackend()
    backend.add_peer("agent-1", "agent", title="Scribe", kind="external")
    manager = AgentManager(tmp_path / "agents", [Plugin()])
    gateway = Gateway(backend, settings(tmp_path), clock=lambda: 1000.0, agents=manager)
    await gateway.start(watch=False)

    made = await gateway.create_agent({"kind": "echo", "title": "Scribe", "session_id": "agent-1"})

    assert made["thread"]["agent"] == "echo"
    assert made["thread"]["name"] == "Scribe"
    assert made["thread"]["avatar"] == "data:image/png;base64,AAAA", "the type's picture is kept as the profile's"
    assert gateway._profiles.read("agent-1") == {"avatar": "data:image/png;base64,AAAA"}
    assert manager.kind_of("agent-1") == "echo"


async def test_an_external_agent_is_not_put_in_a_group_however_it_is_asked(tmp_path):
    backend = FakeBackend()
    backend.add_daemon("01a", str(tmp_path), name="a", started_at=100.0)
    backend.add_peer("ext-1", "ext", title="Scribe", kind="external")
    backend.graph_data["groups"] = [{"name": "review", "created": 1.0, "members": [], "last": None}]
    gateway = Gateway(backend, settings(tmp_path), clock=lambda: 1000.0)
    await gateway.start(watch=False)

    with pytest.raises(GatewayError) as invited:
        await gateway.invite_group("review", "ext-1")
    with pytest.raises(GatewayError) as created:
        await gateway.create_group("team", ["01a", "ext-1"])
    with pytest.raises(GatewayError) as started:
        await gateway.create_agent({"kind": "echo", "group": "review"})
    await gateway.invite_group("review", "01a")

    assert {invited.value.status, created.value.status, started.value.status} == {400}
    assert invited.value.code == created.value.code == started.value.code == "external_in_group"
    assert backend.invited == [("review", "01a")] and backend.created_groups == []


async def test_an_agent_this_gateway_runs_is_refused_for_a_group_even_when_it_is_not_a_connected_external_peer(
    tmp_path,
):
    _Revivable.runs = True
    backend = FakeBackend()
    backend.graph_data["groups"] = [{"name": "review", "created": 1.0, "members": [], "last": None}]
    manager = AgentManager(tmp_path / "agents", [_Revivable()])
    gateway = Gateway(backend, settings(tmp_path), clock=lambda: 1000.0, agents=manager)
    await gateway.start(watch=False)
    await gateway.create_agent({"kind": "echo", "title": "Echo", "session_id": "web-aaa"})
    assert gateway._views["web-aaa"]["kind"] != "external", "no peer says it is external: only the roster knows"

    with pytest.raises(GatewayError) as invited:
        await gateway.invite_group("review", "web-aaa")
    with pytest.raises(GatewayError) as created:
        await gateway.create_group("team", ["web-aaa"])

    assert invited.value.code == created.value.code == "external_in_group"
    assert backend.invited == [] and backend.created_groups == []


async def test_pinned_and_archived_survive_a_restart(tmp_path):
    backend = FakeBackend()
    backend.add_daemon("01a", str(tmp_path), name="a", started_at=100.0)
    backend.add_daemon("01b", str(tmp_path), name="b", started_at=200.0)
    first = Gateway(backend, settings(tmp_path), clock=lambda: 1000.0)
    await first.start(watch=False)
    await first.update_profile("01a", {"pinned": True})
    await first.update_profile("01b", {"archived": True})

    second = Gateway(backend, settings(tmp_path), clock=lambda: 1000.0)
    await second.start(watch=False)

    listed = second.threads()
    assert [(item["id"], item["pinned"], item["archived"]) for item in listed] == [
        ("01a", True, False),
        ("01b", False, True),
    ]


async def test_pinned_and_archived_exclude_each_other_and_outlive_the_name_ttl(tmp_path):
    now = [1000.0]
    backend = FakeBackend()
    backend.add_daemon("01a", str(tmp_path), name="a", started_at=100.0)
    backend.add_daemon("01b", str(tmp_path), name="b", started_at=200.0)
    gateway = Gateway(backend, settings(tmp_path), clock=lambda: now[0])
    await gateway.start(watch=False)

    pinned = (await gateway.update_profile("01a", {"pinned": True}))["thread"]
    archived = (await gateway.update_profile("01a", {"archived": True}))["thread"]
    brought_back = (await gateway.update_profile("01a", {"pinned": True}))["thread"]

    assert (pinned["pinned"], pinned["archived"]) == (True, False)
    assert (archived["pinned"], archived["archived"]) == (False, True)
    assert (brought_back["pinned"], brought_back["archived"]) == (True, False)

    # A name is forgotten a day after its session leaves the list; a pin is a choice and stays.
    await gateway.update_profile("01b", {"name": "Bee"})
    del backend.daemon_list["01a"]
    del backend.daemon_list["01b"]
    backend.peer_list.clear()
    await gateway.refresh()
    now[0] += 3 * 24 * 3600
    await gateway.refresh()

    assert "01b" not in gateway._profiles
    assert gateway._profiles.read("01a") == {"pinned": "1"}


async def test_the_profile_ttl_follows_a_clock_that_was_replaced_after_the_gateway_was_built(tmp_path):
    now = [1000.0]
    backend = FakeBackend()
    backend.add_daemon("01b", str(tmp_path), name="b", started_at=200.0)
    gateway = Gateway(backend, settings(tmp_path), clock=lambda: 5.0)
    gateway.clock = lambda: now[0]
    await gateway.start(watch=False)
    await gateway.update_profile("01b", {"name": "Bee"})
    del backend.daemon_list["01b"]
    backend.peer_list.clear()
    await gateway.refresh()

    now[0] += 3 * 24 * 3600
    await gateway.refresh()

    assert "01b" not in gateway._profiles


async def test_what_the_gateway_kept_for_a_thread_with_no_store_survives_a_restart(tmp_path):
    """The history of an external agent is only the gateway's own record, so a restart must not empty it."""
    gateway, backend = await make(tmp_path)
    backend.add_peer(AGENT, "claudecode", kind="external")
    await gateway.refresh()
    await gateway.send(AGENT, "你好")
    gateway._received(IncomingMessage(AGENT, "claudecode", "你好，有什么可以帮你", via="external"))
    await gateway.read(AGENT)  # read: nothing unread across the restart

    again, other = await make(tmp_path)
    other.add_peer(AGENT, "claudecode", kind="external")
    await again.refresh()

    opened = await again.thread(AGENT)
    assert [(item["kind"], item["text"]) for item in opened["items"]] == [
        ("out", "你好"),
        ("in", "你好，有什么可以帮你"),
    ]
    assert opened["thread"]["unread"] == 0


async def test_a_damaged_inbox_file_is_ignored_and_the_file_written_is_private(tmp_path):
    (tmp_path / "inbox.json").write_text(
        '{"threads": {"a": {"items": [{"kind": "x", "text": "t"}, 3]}', encoding="utf-8"
    )
    gateway, backend = await make(tmp_path)  # starts although the file is cut off
    backend.add_peer(AGENT, "claudecode", kind="external")
    await gateway.refresh()

    await gateway.send(AGENT, "hi")

    path = gateway._inbox_path()
    if os.name == "posix":  # Windows has no such mode bits
        assert path.stat().st_mode & 0o777 == 0o600, "what people said is not readable by other accounts"
    assert [item["text"] for item in json.loads(path.read_text(encoding="utf-8"))["threads"][AGENT]["items"]] == ["hi"]


async def test_a_message_not_yet_taken_is_not_written_out(tmp_path):
    gateway, backend = await make(tmp_path)
    backend.add_peer(AGENT, "claudecode", kind="external")
    await gateway.refresh()
    gateway._inbox[AGENT] = deque([{"kind": "in", "text": "kept"}], maxlen=5)
    pending = {"kind": "out", "text": "on its way"}
    gateway._inbox[AGENT].append(pending)
    gateway._unsent.append(pending)

    gateway._save_inbox()

    saved = json.loads(gateway._inbox_path().read_text(encoding="utf-8"))["threads"][AGENT]["items"]
    assert [item["text"] for item in saved] == ["kept"]


async def test_an_agent_on_the_roster_is_listed_offline_with_its_type_so_a_page_can_start_it_again(tmp_path):
    class Plugin(AgentPlugin):
        name = "echo"
        title = "Echo"

        def probe(self) -> str:
            return "echo was not found"

        def create(self, session_id: str, title: str):  # type: ignore[override]
            raise AssertionError("never created: the probe refuses it")

    manager = AgentManager(tmp_path / "agents", [Plugin()])
    manager._write_roster({"web-aaa": {"kind": "echo", "title": "Echo"}})
    gateway = Gateway(FakeBackend(), settings(tmp_path), clock=lambda: 1000.0, agents=manager)
    await gateway.start(watch=False, restore_agents=True)

    listed = {view["id"]: view for view in gateway.threads()}

    assert listed["web-aaa"]["online"] is False and listed["web-aaa"]["agent"] == "echo"


class _Revivable(AgentPlugin):
    name = "echo"
    title = "Echo"
    runs = False

    def probe(self) -> str:
        return "" if type(self).runs else "echo was not found"

    def create(self, session_id: str, title: str):  # type: ignore[override]
        class Session:
            kind = "external"
            handle = "echo"

            def __init__(self) -> None:
                self.session_id = session_id

            async def connect(self) -> None:
                pass

            async def close(self) -> None:
                pass

        return Session()


async def test_a_listed_roster_agent_keeps_its_name_and_picture_and_a_plugin_that_is_gone_is_not_listed(tmp_path):
    _Revivable.avatar = "data:image/png;base64,AAAA"
    manager = AgentManager(tmp_path / "agents", [_Revivable()])
    manager._write_roster(
        {"web-aaa": {"kind": "echo", "title": "Echo one"}, "web-bbb": {"kind": "uninstalled", "title": "Gone"}}
    )
    gateway = Gateway(FakeBackend(), settings(tmp_path), clock=lambda: 1000.0, agents=manager)
    await gateway.start(watch=False, restore_agents=True)

    listed = {view["id"]: view for view in gateway.threads()}

    assert listed["web-aaa"]["name"] == "Echo one" and listed["web-aaa"]["title"] == "Echo one"
    assert listed["web-aaa"]["avatar"] == "data:image/png;base64,AAAA"
    assert "web-bbb" not in listed


async def test_the_keeper_brings_back_an_agent_once_it_can_run_and_stops_with_the_gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "AGENT_RETRY_SECONDS", 0.01)
    _Revivable.runs = False
    manager = AgentManager(tmp_path / "agents", [_Revivable()])
    manager._write_roster({"web-aaa": {"kind": "echo", "title": "Echo one"}})
    backend = FakeBackend()
    gateway = Gateway(backend, settings(tmp_path), clock=lambda: 1000.0, agents=manager)
    await gateway.start(restore_agents=True)
    try:
        await asyncio.sleep(0.05)
        assert manager.running() == {}, "it cannot run yet, and the keeper keeps trying"

        backend.set_reachable(False)
        _Revivable.runs = True
        await asyncio.sleep(0.05)
        assert manager.running() == {}, "nothing is started while the broker cannot be reached"

        backend.set_reachable(True)
        for _ in range(50):
            if manager.running():
                break
            await asyncio.sleep(0.02)
        assert list(manager.running()) == ["web-aaa"]
    finally:
        await gateway.close()
    assert gateway._keeper is None


async def test_starting_an_agent_that_already_runs_is_not_a_refusal(tmp_path):
    _Revivable.runs = True
    manager = AgentManager(tmp_path / "agents", [_Revivable()])
    gateway = Gateway(FakeBackend(), settings(tmp_path), clock=lambda: 1000.0, agents=manager)
    await gateway.start(watch=False)

    first = await gateway.create_agent({"kind": "echo", "title": "Echo", "session_id": "web-aaa"})
    again = await gateway.create_agent({"kind": "echo", "title": "other", "session_id": "web-aaa"})

    assert first["agent"]["session_id"] == again["agent"]["session_id"] == "web-aaa"
    assert manager._roster()["web-aaa"]["title"] == "Echo", "the title it was given is not overwritten"


async def test_starting_an_agent_again_keeps_what_the_person_made_of_it(tmp_path):
    _Revivable.runs = True
    _Revivable.avatar = "data:image/png;base64,BBBB"
    manager = AgentManager(tmp_path / "agents", [_Revivable()])
    gateway = Gateway(FakeBackend(), settings(tmp_path), clock=lambda: 1000.0, agents=manager)
    await gateway.start(watch=False)
    made = await gateway.create_agent({"kind": "echo", "title": "Echo", "session_id": "web-aaa"})
    await gateway.update_profile("web-aaa", {"name": "Docs bot", "pinned": True})

    again = await gateway.create_agent({"kind": "echo", "title": "Echo", "session_id": "web-aaa"})

    assert made["agent"]["session_id"] == again["agent"]["session_id"]
    profile = gateway._profiles.read("web-aaa")
    assert profile.get("name") == "Docs bot" and profile.get("pinned") == "1", "the person's own settings are theirs"
    with pytest.raises(GatewayError):
        await gateway.create_agent({"kind": "other", "session_id": "web-aaa"})
