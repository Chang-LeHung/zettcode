"""A run goes on in its own conversation while the reader looks at another one."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from server_fakes import FakeClient, FakeRun, FakeSession
from zettcode.sdk.events import TextDelta
from zettcode.sdk.types import RunResult
from zettcode.server.app import create_app
from zettcode.server.settings import Settings


class Pool:
    """Hands the runner a client of its own for every conversation it opens, as the real SDK does."""

    def __init__(self, first: FakeClient) -> None:
        self.made = [first]
        self._first = True
        #: What the real SDK keeps in each session's metadata file: the permission a client chose for it.
        self.disk: dict[str, str] = {}
        self._persist(first)

    def _persist(self, client: FakeClient) -> None:
        """Make the stand-in remember a chosen permission per session on "disk", and load it when it opens one."""
        choose, opened = client.use_permission, client.sessions.open

        def use_permission(name: str, *, remember: bool = True) -> str:
            chosen = choose(name, remember=remember)
            if remember:
                self.disk[client.session.id] = chosen
            return chosen

        async def open_session(session_id: str):
            session = await opened(session_id)
            if session_id in self.disk:
                client.permission = self.disk[session_id]
            return session

        client.use_permission = use_permission  # type: ignore[method-assign]
        client.sessions.open = open_session  # type: ignore[method-assign]

    def __call__(self) -> FakeClient:
        if self._first:
            self._first = False
            return self.made[0]
        client = FakeClient()
        client.session = FakeSession(f"session-{len(self.made) + 1}", None)
        self._persist(client)
        self.made.append(client)
        return client


@asynccontextmanager
async def serve(pool: Pool) -> AsyncIterator[tuple[httpx.AsyncClient, object]]:
    app = create_app(Settings(workspace=Path("/tmp/zettcode-server-test")), client_factory=pool)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10) as http:
            yield http, app.state.runner


async def until(condition, seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("waited for something that did not happen")


def running(listing: httpx.Response) -> dict[str, bool]:
    return {item["id"]: item["running"] for item in listing.json()["sessions"]}


async def test_a_new_session_can_be_started_while_a_run_goes_on_and_the_list_says_which_one_runs():
    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "working")], hold=hold)])
    async with serve(Pool(first)) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "the long one"}))
        await until(lambda: first.asked)

        created = await http.post("/sessions")
        listing = await http.get("/sessions")

        assert created.status_code == 201
        new_id = created.json()["id"]
        assert new_id != "session-1" and (await http.get("/sessions/current")).json()["id"] == new_id
        flags = running(listing)
        assert flags["session-1"] is True, "the run did not stop because the reader moved on"
        assert flags[new_id] is False
        assert {slot.session_id for slot in runner.slots} == {"session-1", new_id}

        hold.set()
        assert (await long).status_code == 200


async def test_the_new_conversation_can_run_at_the_same_time_as_the_old_one():
    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "slowly")], hold=hold)])
    pool = Pool(first)
    async with serve(pool) as (http, _):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "the long one"}))
        await until(lambda: first.asked)
        await http.post("/sessions")

        quick = await http.post("/prompts", json={"text": "meanwhile"})

        assert quick.status_code == 200 and "event: result" in quick.text
        assert pool.made[1].asked == ["meanwhile"] and first.asked == ["the long one"]
        hold.set()
        await long


async def test_opening_the_running_session_again_brings_back_the_same_run_and_not_a_copy():
    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "working")], hold=hold)])
    async with serve(Pool(first)) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "the long one"}))
        await until(lambda: first.asked)
        await http.post("/sessions")

        back = await http.post("/sessions/session-1/open")

        assert back.status_code == 200 and back.json()["id"] == "session-1"
        assert runner.busy, "it is the run that was going, not a fresh client"
        assert (await http.get("/runs/current")).json()["running"] is True
        refused = await http.post("/prompts", json={"text": "on top of it"})
        assert refused.status_code == 409
        hold.set()
        await long


async def test_a_conversation_put_aside_is_closed_once_its_run_ends_because_everything_it_held_is_stored():
    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "working")], hold=hold)])
    async with serve(Pool(first)) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "the long one"}))
        await until(lambda: first.asked)
        await http.post("/sessions")
        assert len(runner.slots) == 2 and not first.closed

        hold.set()
        await long
        await until(lambda: first.closed)

        assert len(runner.slots) == 1
        assert running(await http.get("/sessions")).get("session-1") is False


async def test_the_answer_to_an_approval_goes_to_the_conversation_that_is_looked_at():
    """A background run waits for its answer where it is; what the reader approves is what the view shows."""
    from zettcode.sdk.events import ApprovalRequested

    hold = asyncio.Event()
    event = ApprovalRequested("session-1", "c1", "pytest -q", remember_supported=True)
    first = FakeClient(runs=[FakeRun([event], hold=hold)])
    async with serve(Pool(first)) as (http, runner):
        long = asyncio.ensure_future(
            http.post("/prompts", json={"text": "run it", "approvals": {"mode": "ask"}, "answer_timeout": 5})
        )
        await until(lambda: runner.slots[0].pending is not None)
        await http.post("/sessions")

        assert (await http.get("/runs/current")).json() == {"running": False, "pending": None}, "this one is idle"
        wrong = await http.post("/runs/approvals", json={"call_id": "c1", "approve": True})
        assert wrong.json() == {"resolved": False}, "it is not waiting on this conversation"

        await http.post("/sessions/session-1/open")
        waiting = (await http.get("/runs/current")).json()
        assert waiting["running"] is True and waiting["pending"]["call_id"] == "c1"
        right = await http.post("/runs/approvals", json={"call_id": "c1", "approve": True})
        assert right.json() == {"resolved": True}
        hold.set()
        await long


async def test_messages_for_a_conversation_wait_in_that_conversation():
    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "working")], hold=hold)])
    async with serve(Pool(first)) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "the long one"}))
        await until(lambda: first.asked)
        from zettcode.sdk.types import IncomingMessage

        old = runner.slots[0]
        runner._received(old, IncomingMessage("peer", "api", "for the old one", mode="followup"))
        await http.post("/sessions")

        assert (await http.get("/messages")).json() == {"messages": []}, "not this conversation's"
        await http.post("/sessions/session-1/open")
        assert [m["text"] for m in (await http.get("/messages")).json()["messages"]] == ["for the old one"]
        hold.set()
        await long


async def test_opening_a_session_that_does_not_exist_leaves_the_run_and_the_view_where_they_were():
    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "working")], hold=hold)])
    pool = Pool(first)
    async with serve(pool) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "the long one"}))
        await until(lambda: first.asked)

        missing = await http.post("/sessions/nowhere/open")

        assert missing.status_code == 404
        assert (await http.get("/sessions/current")).json()["id"] == "session-1"
        assert len(runner.slots) == 1, "the client made for the attempt was closed again"
        assert pool.made[1].closed
        hold.set()
        await long


async def test_a_finished_run_leaves_the_slot_idle_and_a_second_prompt_is_allowed():
    first = FakeClient(
        runs=[FakeRun([TextDelta("session-1", "one")], result=RunResult(text="one", session_id="session-1"))]
    )
    async with serve(Pool(first)) as (http, runner):
        assert (await http.post("/prompts", json={"text": "first"})).status_code == 200
        assert not runner.busy
        assert (await http.post("/prompts", json={"text": "second"})).status_code == 200
        assert first.asked == ["first", "second"]


async def test_explicit_session_id_targets_background_approval_steer_and_cancel():
    from zettcode.sdk.events import ApprovalRequested

    hold = asyncio.Event()
    event = ApprovalRequested("session-1", "c-bg", "ls", remember_supported=True)
    first = FakeClient(runs=[FakeRun([event], hold=hold)])
    async with serve(Pool(first)) as (http, runner):
        long = asyncio.ensure_future(
            http.post("/prompts", json={"text": "run bg", "approvals": {"mode": "ask"}, "answer_timeout": None})
        )
        await until(lambda: runner.slots[0].pending is not None)
        created = await http.post("/sessions")
        current_id = created.json()["id"]

        state = (await http.get("/runs/current", params={"session_id": "session-1"})).json()
        assert state["running"] is True and state["pending"]["call_id"] == "c-bg"

        steered = await http.post("/runs/steer", json={"text": "be careful", "session_id": "session-1"})
        assert steered.json()["steered"] is True
        assert any("be careful" in item for item in first.session.steered)

        resolved = await http.post(
            "/runs/approvals", json={"call_id": "c-bg", "approve": True, "session_id": "session-1"}
        )
        assert resolved.json() == {"resolved": True}

        cancelled = await http.post("/runs/cancel", params={"session_id": "session-1"})
        assert cancelled.json() == {"cancelled": True}
        assert (await http.get("/sessions/current")).json()["id"] == current_id
        await long


async def test_prompt_and_messages_can_target_a_specific_slot_by_session_id():
    from zettcode.sdk.types import IncomingMessage

    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "bg")], hold=hold)])
    pool = Pool(first)
    async with serve(pool) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "first"}))
        await until(lambda: first.asked)

        second_id = (await http.post("/sessions")).json()["id"]
        runner._received(runner.slots[1], IncomingMessage("peer", "api", "ping bg", mode="followup"))

        all_msgs = (await http.get("/messages", params={"all_slots": True})).json()["messages"]
        assert len(all_msgs) == 1
        assert all_msgs[0]["session_id"] == "session-1"
        assert all_msgs[0]["text"] == "ping bg"

        # Prompt targets session-2 explicitly even though session-1 runs aside.
        prompt_2 = await http.post("/prompts", json={"text": "second prompt", "session_id": second_id})
        assert prompt_2.status_code == 200
        assert pool.made[1].asked == ["second prompt"]

        hold.set()
        await long


async def test_opening_another_session_on_idle_current_slot_clears_stale_messages():
    """Explicit open_session clears stale messages on idle current; slot_for_run(B) preserves current A and its mail."""
    from zettcode.sdk.types import IncomingMessage

    first = FakeClient()
    pool = Pool(first)
    async with serve(pool) as (_http, runner):
        runner._received(runner.slots[0], IncomingMessage("peer", "api", "for session 1", mode="followup"))
        assert len(runner.slot.messages) == 1
        # P1.5: Explicit slot_for_run("session-2") runs in an aside slot without mutating current or clearing A's mail.
        aside = await runner.slot_for_run("session-2")
        assert aside is not runner.slot
        assert runner.slot.session_id == "session-1"
        assert len(runner.slot.messages) == 1
        await runner.release_slot(aside)
        # Explicit open_session("session-2") switches idle current slot and clears stale mail.
        await runner.open_session("session-2")
        assert runner.slot.session_id == "session-2"
        assert runner.slot.messages == []


async def test_concurrent_slot_for_run_opens_once_and_tidy_preserves_unread_aside_slot():
    from zettcode.sdk.errors import SessionBusyError
    from zettcode.sdk.types import IncomingMessage

    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "busy")], hold=hold)])
    pool = Pool(first)
    async with serve(pool) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "busy"}))
        await until(lambda: first.asked)

        res_a, res_b = await asyncio.gather(
            runner.slot_for_run("session-2"),
            runner.slot_for_run("session-2"),
            return_exceptions=True,
        )
        slots = [item for item in (res_a, res_b) if not isinstance(item, BaseException)]
        errs = [item for item in (res_a, res_b) if isinstance(item, BaseException)]
        assert len(slots) == 1 and len(errs) == 1
        assert isinstance(errs[0], SessionBusyError)
        slot_a = slots[0]
        assert len(pool.made) == 2

        runner._received(slot_a, IncomingMessage("peer", "api", "keep me", mode="followup"))
        await runner.release_slot(slot_a)
        assert slot_a in runner.slots

        slot_a.messages.clear()
        await runner._tidy()
        assert slot_a not in runner.slots

        hold.set()
        await long


async def test_prompt_on_unopened_session_while_current_slot_is_busy_succeeds():
    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "busy")], hold=hold)])
    pool = Pool(first)
    async with serve(pool) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "first"}))
        await until(lambda: first.asked)

        second = await http.post("/prompts", json={"text": "aside run", "session_id": "session-2"})
        assert second.status_code == 200
        assert "event: result" in second.text
        assert pool.made[1].asked == ["aside run"]
        # Release hold; once idle, aside slot without unread mail tidies up cleanly.
        hold.set()
        await long
        await until(lambda: len(runner.slots) == 1)


async def test_usage_updated_event_includes_session_id():
    from zettcode.sdk.events import UsageUpdated
    from zettcode.sdk.types import Usage
    from zettcode.server.serialize import event_payload

    payload = event_payload(UsageUpdated("subagent-99", Usage(input_tokens=12, output_tokens=3)))
    assert payload["type"] == "usage_updated"
    assert payload["session_id"] == "subagent-99"
    assert payload["usage"]["input_tokens"] == 12


async def test_slot_for_run_and_open_session_are_serialized_without_session_cross_wiring():
    """F1: Interleaving slot_for_run(A) with open_session(C) on an idle current slot never executes A on C."""
    from datetime import datetime, timezone

    from zettcode.sdk.types import SessionInfo

    now = datetime.now(timezone.utc)
    first = FakeClient()
    first.sessions.stored.extend(
        [
            SessionInfo("session-A", "A", now, now),
            SessionInfo("session-C", "C", now, now),
        ]
    )
    pool = Pool(first)
    orig_open = first.sessions.open
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_open(sid: str):
        if sid == "session-A":
            entered.set()
            await release.wait()
        return await orig_open(sid)

    first.sessions.open = slow_open  # type: ignore[method-assign]
    async with serve(pool) as (_http, runner):
        # Also make sure spawned clients know about session-C.
        orig_call = pool.__call__

        def _pool_with_stored():
            c = orig_call()
            c.sessions.stored.extend(
                [
                    SessionInfo("session-A", "A", now, now),
                    SessionInfo("session-C", "C", now, now),
                ]
            )
            orig_c_open = c.sessions.open

            async def slow_c_open(sid: str):
                if sid == "session-A":
                    entered.set()
                    await release.wait()
                return await orig_c_open(sid)

            c.sessions.open = slow_c_open  # type: ignore[method-assign]
            return c

        runner._factory = _pool_with_stored  # type: ignore[assignment]
        t_run = asyncio.create_task(runner.slot_for_run("session-A"))
        await entered.wait()
        t_open = asyncio.create_task(runner.open_session("session-C"))
        await asyncio.sleep(0.02)
        release.set()
        slot_a = await t_run
        sess_c = await t_open
        assert slot_a.client.session.id == "session-A"
        assert sess_c.id == "session-C"
        await runner.release_slot(slot_a)


async def test_explicit_session_id_prevents_toctou_on_rename_and_preserves_mail_on_failed_open():
    """F2 + F6: Explicit session_id targets the right session without mutating current; failed open keeps unread mail."""
    from zettcode.sdk.errors import SessionNotFoundError
    from zettcode.sdk.types import IncomingMessage

    first = FakeClient()
    pool = Pool(first)
    async with serve(pool) as (http, runner):
        runner._received(runner.slot, IncomingMessage("peer", "api", "keep unread", mode="followup"))
        orig_open = first.sessions.open

        async def fail_missing(sid: str):
            if sid == "missing":
                raise SessionNotFoundError("no such session")
            return await orig_open(sid)

        first.sessions.open = fail_missing  # type: ignore[method-assign]
        try:
            await runner.slot_for_run("missing")
        except SessionNotFoundError:
            pass
        assert len(runner.slot.messages) == 1, "failed open must not destroy unread mail"

        # Explicit session_id renames session-2 without changing current (still session-1).
        renamed = await http.post("/sessions/current/rename", json={"title": "Scoped Title", "session_id": "session-2"})
        assert renamed.status_code == 200
        assert renamed.json()["id"] == "session-2" and renamed.json()["title"] == "Scoped Title"
        assert runner.slot.session_id == "session-1"

        # Successful open_session on idle slot clears stale mail from the old session.
        opened = await http.post("/sessions/session-2/open")
        assert opened.status_code == 200
        assert runner.slot.messages == []


async def test_concurrent_ask_stream_rejects_second_request_with_409_busy():
    """F5: Second concurrent /sessions/current/ask/stream gets 409 busy instead of silently waiting."""
    hold = asyncio.Event()
    first = FakeClient()
    first.session.side_hold = hold
    async with serve(Pool(first)) as (http, runner):
        req1 = asyncio.ensure_future(http.post("/sessions/current/ask/stream", json={"question": "q1"}))
        await until(lambda: runner.busy)
        req2 = await http.post("/sessions/current/ask/stream", json={"question": "q2"})
        assert req2.status_code == 409
        hold.set()
        assert (await req1).status_code == 200


async def test_patch_settings_on_unopened_session_persists_to_next_prompt():
    """3.1: PATCH /settings for an unopened session_id survives temporary slot tidying and applies on next prompt."""
    first = FakeClient()
    pool = Pool(first)
    async with serve(pool) as (http, runner):
        # Current slot is session-1; PATCH settings for unopened session-2.
        patched = await http.patch("/settings", json={"session_id": "session-2", "model": "fast", "permission": "full"})
        assert patched.status_code == 200
        assert patched.json()["model"]["name"] == "fast"
        assert patched.json()["permission"] == "full"
        # Temporary aside slot was tidied, and current slot stayed session-1.
        assert runner.slot.session_id == "session-1"
        assert runner._aside == []

        # Next prompt targeting session-2 opens it aside, restores recorded settings, and keeps current on session-1.
        reply = await http.post(
            "/prompts",
            json={"session_id": "session-2", "text": "hi", "approvals": {"mode": "auto"}},
        )
        assert reply.status_code == 200
        assert runner.slot.session_id == "session-1"
        spawned_for_s2 = [c for c in pool.made[1:] if c.session.id == "session-2"]
        assert spawned_for_s2
        assert spawned_for_s2[-1].model.name == "fast"
        assert spawned_for_s2[-1].permission == "full"


async def test_uniterated_streaming_responses_release_reserved_slot_and_preserve_messages():
    """3.2: Dropping StreamingResponse before body iteration releases slot.reserved and never pops waiting mail."""
    import gc

    from zettcode.sdk.types import IncomingMessage
    from zettcode.server.app import message_stream_of, stream_of
    from zettcode.server.schemas import PromptRequest

    first = FakeClient()
    async with serve(Pool(first)) as (http, runner):
        # 1. stream_of response never iterated -> GC clears slot.reserved so next prompt does not 409.
        resp = await stream_of(runner, PromptRequest(text="abandoned"))
        assert runner.slot.reserved is True
        del resp
        gc.collect()
        assert runner.slot.reserved is False
        ok = await http.post("/prompts", json={"text": "after drop"})
        assert ok.status_code == 200

        # 2. message_stream_of response never iterated -> GC clears slot.reserved AND preserves waiting message.
        runner._received(runner.slot, IncomingMessage("peer", "api", "important mail", mode="followup"))
        waiting = runner.slot.messages[-1]
        msg_resp = await message_stream_of(runner, waiting.id)
        assert runner.slot.reserved is True
        assert any(item.id == waiting.id for item in runner.slot.messages)
        del msg_resp
        gc.collect()
        assert runner.slot.reserved is False
        assert any(item.id == waiting.id for item in runner.slot.messages)


async def test_get_current_session_with_session_id_does_not_disturb_current_slot_or_mail():
    """3.3: GET /sessions/current?session_id=... checks another session without switching current or clearing mail."""
    from zettcode.sdk.types import IncomingMessage

    first = FakeClient()
    async with serve(Pool(first)) as (http, runner):
        runner._received(runner.slot, IncomingMessage("peer", "api", "stay put", mode="followup"))
        assert runner.slot.session_id == "session-1"
        assert len(runner.slot.messages) == 1

        inspected = await http.get("/sessions/current", params={"session_id": "session-2"})
        assert inspected.status_code == 200
        assert inspected.json()["id"] == "session-2"
        assert inspected.json()["locked"] is False
        assert runner.slot.session_id == "session-1"
        assert len(runner.slot.messages) == 1
        assert runner._aside == []


async def test_session_state_without_a_slot_probes_only_the_lock_and_leaves_current_untouched():
    """GET /sessions/{id}/state never opens a stored session when this server holds no slot for it."""
    first = FakeClient()
    async with serve(Pool(first)) as (http, runner):
        first.sessions.locked_elsewhere.add("session-2")

        async def forbidden_open(session_id: str):
            raise AssertionError(f"state probe opened {session_id!r}")

        first.sessions.open = forbidden_open  # type: ignore[method-assign]
        locked = await http.get("/sessions/session-2/state")
        unlocked = await http.get("/sessions/session-3/state")

        assert locked.status_code == 200 and unlocked.status_code == 200
        assert locked.json() == {
            "id": "session-2",
            "open": False,
            "locked": True,
            "usage": None,
            "mode": None,
            "bot_id": None,
        }
        assert unlocked.json()["id"] == "session-3"
        assert unlocked.json()["open"] is False and unlocked.json()["locked"] is False
        assert first.sessions.open_calls == []
        assert first.sessions.elsewhere_checks == ["session-2", "session-3"]
        assert first.session.id == "session-1"
        assert runner.slot.session_id == "session-1"
        assert runner._aside == [] and len(runner.slots) == 1


async def test_session_state_with_an_open_slot_returns_live_usage_mode_and_bot_id():
    from zettcode.sdk.types import Usage

    first = FakeClient()
    first.session = FakeSession("session-1", "A conversation", mode="bot", bot_id="bot-7")
    first.session.usage = Usage(input_tokens=42, output_tokens=7, cache_read_tokens=5, requests=3)
    async with serve(Pool(first)) as (http, _runner):
        reply = await http.get("/sessions/session-1/state")

    assert reply.status_code == 200
    body = reply.json()
    assert body["id"] == "session-1" and body["open"] is True and body["locked"] is False
    assert body["usage"]["input_tokens"] == 42 and body["usage"]["output_tokens"] == 7
    assert body["usage"]["cache_read_tokens"] == 5 and body["usage"]["requests"] == 3
    assert body["mode"] == "bot" and body["bot_id"] == "bot-7"
    assert first.sessions.elsewhere_checks == [], "an open slot answers from itself without a lock probe"
    assert first.sessions.open_calls == []


async def test_session_state_finds_an_aside_slot_without_switching_current():
    hold = asyncio.Event()
    first = FakeClient(runs=[FakeRun([TextDelta("session-1", "working")], hold=hold)])
    async with serve(Pool(first)) as (http, runner):
        long = asyncio.ensure_future(http.post("/prompts", json={"text": "the long one"}))
        await until(lambda: first.asked)
        created = await http.post("/sessions")
        current_id = created.json()["id"]
        assert current_id != "session-1"
        assert runner.slot.session_id == current_id
        assert any(slot.session_id == "session-1" for slot in runner._aside)

        reply = await http.get("/sessions/session-1/state")

        assert reply.status_code == 200
        body = reply.json()
        assert body["id"] == "session-1" and body["open"] is True and body["locked"] is False
        assert body["usage"]["input_tokens"] == 10 and body["usage"]["requests"] == 1
        assert runner.slot.session_id == current_id
        assert first.session.id == "session-1"
        assert first.sessions.elsewhere_checks == []

        hold.set()
        assert (await long).status_code == 200


async def test_session_state_retakes_a_locked_slot_and_reconciles_settings(tmp_path: Path):
    """A locked slot is retaken as opening does, and settings are reconciled against what the client loaded."""

    class _LockedSession(FakeSession):
        def __init__(self, name: str, *, unlock: bool) -> None:
            super().__init__(name)
            self.locked = True
            self.unlock = unlock
            self.retaken = 0

        def retake(self) -> bool:
            self.retaken += 1
            if self.unlock:
                self.locked = False
            return self.unlock

    first = FakeClient()
    first.session = _LockedSession("session-1", unlock=True)
    first.permission = "deny"
    first.effort = "low"
    app = create_app(Settings(workspace=tmp_path, permission=None), client_factory=lambda: first)
    async with app.router.lifespan_context(app):
        runner = app.state.runner
        runner.record_session_settings("session-1", permission="ask", effort="high")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10) as http:
            reply = await http.get("/sessions/session-1/state")

        assert reply.status_code == 200
        body = reply.json()
        assert body["id"] == "session-1" and body["open"] is True and body["locked"] is False
        assert first.session.retaken == 1
        assert first.permission == "deny" and first.effort == "low"
        overrides = runner._session_settings.get("session-1", {})
        assert overrides.get("permission") == "deny" and overrides.get("effort") == "low"


async def test_session_state_keeps_a_slot_locked_when_retake_is_refused(tmp_path: Path):
    """A retake that cannot claim the lock leaves the slot read-only and cached settings untouched."""

    class _LockedSession(FakeSession):
        def __init__(self, name: str) -> None:
            super().__init__(name)
            self.locked = True
            self.retaken = 0

        def retake(self) -> bool:
            self.retaken += 1
            return False

    first = FakeClient()
    first.session = _LockedSession("session-1")
    first.permission = "deny"
    first.effort = "low"
    app = create_app(Settings(workspace=tmp_path, permission=None), client_factory=lambda: first)
    async with app.router.lifespan_context(app):
        runner = app.state.runner
        runner.record_session_settings("session-1", permission="full", effort="high")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10) as http:
            reply = await http.get("/sessions/session-1/state")

        assert reply.status_code == 200
        body = reply.json()
        assert body["id"] == "session-1" and body["open"] is True and body["locked"] is True
        assert first.session.retaken == 1
        assert first.permission == "deny" and first.effort == "low"
        assert runner._session_settings.get("session-1") == {"permission": "full", "effort": "high"}


async def test_session_state_waits_for_an_in_flight_switch_before_retaking_the_old_slot():
    """A probe cannot retake or apply settings for a slot another request is switching away from."""

    class _LockedSession(FakeSession):
        def __init__(self, name: str) -> None:
            super().__init__(name)
            self.locked = True
            self.retaken = 0

        def retake(self) -> bool:
            self.retaken += 1
            self.locked = False
            return True

    gate = asyncio.Event()
    entered = asyncio.Event()
    first = FakeClient()
    locked = _LockedSession("session-1")
    first.session = locked
    async with serve(Pool(first)) as (_http, runner):
        original_open = first.sessions.open

        async def gated_open(session_id: str):
            entered.set()
            await gate.wait()
            return await original_open(session_id)

        first.sessions.open = gated_open  # type: ignore[method-assign]
        switching = asyncio.ensure_future(runner.open_session("session-2"))
        await entered.wait()

        probe = asyncio.ensure_future(runner.session_state("session-1"))
        await asyncio.sleep(0)

        assert not probe.done(), "the probe must wait for the switch that holds the slot"
        assert locked.retaken == 0, "a probe must not retake the slot mid-switch"
        gate.set()
        await switching
        state = await probe

    assert state.id == "session-1" and state.open is False and state.locked is False
    assert locked.retaken == 0
    assert first.session.id == "session-2"
    assert first.sessions.open_calls == ["session-2"]


async def test_session_state_without_a_client_reports_closed_and_unlocked(tmp_path: Path):
    """A fresh server with no model configured still answers a state probe, with no lock to claim."""
    app = create_app(
        Settings(workspace=tmp_path, config_path=tmp_path / "config.toml"),
        client_factory=lambda: None,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10) as http:
            reply = await http.get("/sessions/session-2/state")

    assert reply.status_code == 200
    assert reply.json() == {
        "id": "session-2",
        "open": False,
        "locked": False,
        "usage": None,
        "mode": None,
        "bot_id": None,
    }


async def test_failed_sse_cleanup_does_not_clear_subsequent_request_reservation():
    """P1.2: Request A's late finally cannot clear Request B's reservation token on the same slot."""
    from zettcode.server.app import stream_of
    from zettcode.server.schemas import PromptRequest

    first = FakeClient()

    def failing_prompt(*_args, **_kwargs):
        raise RuntimeError("boom on start")

    first.prompt = failing_prompt  # type: ignore[method-assign]
    async with serve(Pool(first)) as (http, runner):
        resp_a = await stream_of(runner, PromptRequest(text="fail-a"))
        error_frame_reached = asyncio.Event()
        release_a = asyncio.Event()

        async def send_a(msg):
            if msg["type"] == "http.response.body" and b"event: error" in msg.get("body", b""):
                error_frame_reached.set()
                await release_a.wait()

        async def recv_noop():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        task_a = asyncio.create_task(resp_a({"type": "http"}, recv_noop, send_a))
        await error_frame_reached.wait()

        # Request A has released slot.lock and is stalled sending its SSE error frame.
        # Request B reserves the slot and has not started streaming yet.
        resp_b = await stream_of(runner, PromptRequest(text="run-b"))
        assert runner.slot.reserved is True

        # Let Request A finish its cleanup; it must NOT clear Request B's reservation!
        release_a.set()
        await task_a
        assert runner.slot.reserved is True

        # A third request C must still be refused with 409 busy.
        req_c = await http.post("/prompts", json={"text": "run-c"})
        assert req_c.status_code == 409

        # Clean up B's reservation via its own token.
        del resp_b
        import gc

        gc.collect()
        assert runner.slot.reserved is False


async def test_sse_disconnect_closes_sdk_run_and_frees_slot_without_gc():
    """P1.3: Disconnecting during an SSE body closes the SDK run immediately without waiting for GC."""
    from zettcode.server.app import stream_of
    from zettcode.server.schemas import PromptRequest

    hold = asyncio.Event()
    run = FakeRun([TextDelta("session-1", "first chunk"), TextDelta("session-1", "second")], hold=hold)
    first = FakeClient(runs=[run])
    async with serve(Pool(first)) as (http, runner):
        resp = await stream_of(runner, PromptRequest(text="stream me"))

        class _ClientDisconnected(Exception):
            pass

        async def send_disconnect(msg):
            if msg["type"] == "http.response.body" and msg.get("body"):
                raise _ClientDisconnected()

        async def recv_noop():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        try:
            await resp({"type": "http"}, recv_noop, send_disconnect)
        except _ClientDisconnected:
            pass

        # Without any GC, the SDK run is already closed and the slot is free for reuse.
        assert run.closed is True
        assert runner.slot.run is None
        assert runner.slot.busy is False
        ok = await http.post("/prompts", json={"text": "next prompt"})
        assert ok.status_code == 200


async def test_session_slot_none_waits_for_switch_lock_during_open_session():
    """P1.4: Requests without session_id synchronize with open_session via _switch_lock."""
    first = FakeClient()
    pool = Pool(first)
    entered_open = asyncio.Event()
    release_open = asyncio.Event()
    orig_open = first.sessions.open

    async def slow_open(sid: str):
        entered_open.set()
        await release_open.wait()
        return await orig_open(sid)

    first.sessions.open = slow_open  # type: ignore[method-assign]
    async with serve(pool) as (_http, runner):
        t_open = asyncio.create_task(runner.open_session("session-2"))
        await entered_open.wait()

        entered_slot = asyncio.Event()
        seen_id: list[str] = []

        async def use_current():
            async with runner.session_slot(None) as slot:
                entered_slot.set()
                seen_id.append(slot.session_id)

        t_use = asyncio.create_task(use_current())
        await asyncio.sleep(0.02)
        assert not entered_slot.is_set(), "session_slot(None) must not enter slot while open_session is switching it"

        release_open.set()
        await asyncio.gather(t_open, t_use)
        assert seen_id == ["session-2"]


async def test_concurrent_tidy_does_not_double_remove_aside_slots():
    """P2.1: Concurrent _tidy() calls detach slots atomically before awaiting aclose()."""
    from zettcode.server.runner import Slot

    first = FakeClient()
    pool = Pool(first)
    async with serve(pool) as (_http, runner):
        close_entered = asyncio.Event()
        release_close = asyncio.Event()
        closed_counts = {"a": 0, "b": 0}

        client_a = FakeClient()
        client_b = FakeClient()

        async def slow_close_a():
            closed_counts["a"] += 1
            close_entered.set()
            await release_close.wait()

        async def close_b():
            closed_counts["b"] += 1

        client_a.aclose = slow_close_a  # type: ignore[method-assign]
        client_b.aclose = close_b  # type: ignore[method-assign]
        runner._aside.extend([Slot(client_a), Slot(client_b)])

        t1 = asyncio.create_task(runner._tidy())
        await close_entered.wait()
        t2 = asyncio.create_task(runner._tidy())
        release_close.set()
        await asyncio.gather(t1, t2)

        assert runner._aside == []
        assert closed_counts == {"a": 1, "b": 1}


async def test_concurrent_new_draft_sessions_preserve_both_ids_until_first_prompt():
    """P1.1: Two new drafts in the same workspace do not stomp each other's unpersisted session id."""
    from zettcode.sdk.errors import SessionNotFoundError

    first = FakeClient()
    pool = Pool(first)

    def _make_strict():
        client = FakeClient()
        # Simulate real disk behavior: an unpersisted draft cannot be opened from disk by id.
        orig_open = client.sessions.open

        async def _strict_open(sid: str):
            if sid.startswith("session-new-"):
                raise SessionNotFoundError(f"Unknown session: {sid}")
            return await orig_open(sid)

        client.sessions.open = _strict_open  # type: ignore[method-assign]
        return client

    pool.make = _make_strict  # type: ignore[method-assign]
    async with serve(pool) as (http, runner):
        draft_a = (await http.post("/sessions")).json()["id"]
        draft_b = (await http.post("/sessions")).json()["id"]
        assert draft_a != draft_b
        assert {slot.session_id for slot in runner.slots} >= {draft_a, draft_b}

        # Draft A patches settings and sends its first prompt after Draft B was created.
        patched = await http.patch("/settings", json={"session_id": draft_a, "effort": "high"})
        assert patched.status_code == 200
        prompted = await http.post("/prompts", json={"session_id": draft_a, "text": "hello from A"})
        assert prompted.status_code == 200
        assert "event: result" in prompted.text

        # Once Draft A's first prompt finishes, its aside slot tidies up cleanly while Draft B stays ready.
        assert draft_b in {slot.session_id for slot in runner.slots}
        assert draft_a not in {slot.session_id for slot in runner.slots}


async def test_replying_to_broker_message_synchronizes_with_open_session_and_preserves_unread_mail():
    """P1.4: open_session never overwrites a slot with unread mail and reserve_message_slot shares _switch_lock."""
    from zettcode.sdk.types import IncomingMessage

    first = FakeClient()
    pool = Pool(first)
    entered_open = asyncio.Event()
    release_open = asyncio.Event()

    orig_pool_call = pool.__call__

    def _factory_with_slow_open():
        client = orig_pool_call()
        if client is not first:
            orig_open = client.sessions.open

            async def _slow_open(sid: str):
                entered_open.set()
                await release_open.wait()
                return await orig_open(sid)

            client.sessions.open = _slow_open  # type: ignore[method-assign]
        return client

    async with serve(_factory_with_slow_open) as (http, runner):
        runner._received(runner.slot, IncomingMessage("peer", "api", "unread mail on A", mode="followup"))
        waiting_id = runner.slot.messages[0].id

        open_task = asyncio.create_task(http.post("/sessions/session-2/open"))
        await entered_open.wait()

        # Reply to A's broker message while open_session("session-2") holds _switch_lock.
        reply_task = asyncio.create_task(http.post(f"/messages/{waiting_id}", params={"session_id": "session-1"}))
        await asyncio.sleep(0)
        assert not reply_task.done()

        release_open.set()
        open_resp, reply_resp = await asyncio.gather(open_task, reply_task)
        assert open_resp.status_code == 200
        assert reply_resp.status_code == 200
        assert "event: result" in reply_resp.text


async def test_close_session_releases_idle_current_and_aside_slots():
    """P2.1: POST /sessions/{id}/close releases idle current or aside slots so OS locks are freed."""
    first = FakeClient()
    pool = Pool(first)
    async with serve(pool) as (http, runner):
        draft_a = (await http.post("/sessions")).json()["id"]
        draft_b = (await http.post("/sessions")).json()["id"]
        assert {slot.session_id for slot in runner.slots} >= {draft_a, draft_b}

        # Closing aside draft A closes its client immediately.
        resp_a = await http.post(f"/sessions/{draft_a}/close")
        assert resp_a.status_code == 200 and resp_a.json() == {"closed": True}
        assert draft_a not in {slot.session_id for slot in runner.slots}

        # Closing current draft B rotates current to a fresh empty session.
        resp_b = await http.post(f"/sessions/{draft_b}/close")
        assert resp_b.status_code == 200 and resp_b.json() == {"closed": True}
        assert runner.slot.session_id != draft_b


async def test_cancelled_tidy_still_closes_remaining_slots_on_shutdown():
    """P2.2: Slots detached by _tidy() stay tracked until closed so shutdown closes them even if _tidy() is cancelled."""
    from zettcode.server.runner import Slot

    first = FakeClient()
    pool = Pool(first)
    async with serve(pool) as (_http, runner):
        close_a_entered = asyncio.Event()
        release_a = asyncio.Event()
        client_a = FakeClient()
        client_b = FakeClient()

        async def _slow_close_a():
            close_a_entered.set()
            await release_a.wait()
            client_a.closed = True

        client_a.aclose = _slow_close_a  # type: ignore[method-assign]
        runner._aside.extend([Slot(client_a), Slot(client_b)])

        tidy_task = asyncio.create_task(runner._tidy())
        await close_a_entered.wait()
        tidy_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tidy_task

        assert client_b.closed is False
        release_a.set()
        await runner.close()
        assert client_b.closed is True


async def test_non_streaming_ask_can_be_cancelled_via_runs_cancel():
    """P2.2: Non-streaming POST /sessions/current/ask registers a cancellable task for /runs/cancel."""
    first = FakeClient()
    ask_started = asyncio.Event()
    ask_hold = asyncio.Event()

    async def _slow_ask(question: str, **_kwargs):
        ask_started.set()
        await ask_hold.wait()
        return f"late {question}"

    first.session.ask = _slow_ask  # type: ignore[method-assign]
    async with serve(Pool(first)) as (http, _runner):
        ask_task = asyncio.create_task(http.post("/sessions/current/ask", json={"question": "stuck?"}))
        await ask_started.wait()

        state = (await http.get("/runs/current")).json()
        assert state["running"] is True

        cancelled = await http.post("/runs/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json() == {"cancelled": True}

        ask_resp = await asyncio.wait_for(ask_task, timeout=2.0)
        assert ask_resp.status_code == 502
        after = (await http.get("/runs/current")).json()
        assert after["running"] is False


async def test_locked_session_read_skips_persisting_cached_effort_and_permission():
    """P2.4: Opening a locked session does not replay disk-writing effort/permission overrides."""
    from zettcode.sdk.errors import SessionLockedError

    first = FakeClient()
    pool = Pool(first)
    orig_pool_call = pool.__call__

    def _factory():
        client = orig_pool_call()
        if client is not first:
            orig_open = client.sessions.open

            async def _open_locked(sid: str):
                sess = await orig_open(sid)
                sess.locked = True
                sess.retake = lambda: False  # type: ignore[attr-defined]
                return sess

            def _refuse_write(_value: str):
                if client.session.locked:
                    raise SessionLockedError("session is locked")
                return _value

            client.sessions.open = _open_locked  # type: ignore[method-assign]
            client.use_effort = _refuse_write  # type: ignore[method-assign]
            client.use_permission = _refuse_write  # type: ignore[method-assign]
        return client

    async with serve(_factory) as (http, runner):
        runner.record_session_settings("session-2", effort="high", permission="full")
        cur = await http.get("/sessions/current", params={"session_id": "session-2"})
        assert cur.status_code == 200
        assert cur.json()["locked"] is True
        hist = await http.get("/sessions/current/history", params={"session_id": "session-2"})
        assert hist.status_code == 200


async def test_ask_stream_forwards_cache_and_origin():
    """P2.6: POST /sessions/current/ask/stream forwards cache and origin to Session.ask_stream."""
    first = FakeClient()
    async with serve(Pool(first)) as (http, _runner):
        resp = await http.post(
            "/sessions/current/ask/stream",
            json={"question": "summarize", "cache": "off", "origin": "recap"},
        )
        assert resp.status_code == 200
        assert "event: result" in resp.text
        assert first.session.asked_side_with[-1] == ("recap", None)
        assert first.session.asked_side_cache[-1] == "off"


async def test_a_spawned_slot_uses_the_server_permission_not_the_current_session_grant(tmp_path: Path):
    """A session patched to full must not leak that grant into the next fresh slot."""
    from zettcode.server.runner import Runner

    like = FakeClient()
    like.permission = "full"
    captured: dict[str, object] = {}
    runner = Runner(Settings(workspace=tmp_path, permission="deny"), factory=lambda: FakeClient())

    async def capture_open_client(**kwargs: object):
        captured.update(kwargs)
        return FakeClient()

    runner._open_client = capture_open_client  # type: ignore[method-assign]
    await runner._spawn(like)  # type: ignore[arg-type]
    assert captured["permission"] == "deny"


class _ClampingClient(FakeClient):
    """A fake whose model switch clamps effort the way the real client does."""

    def use_model(self, name: str):
        model = super().use_model(name)
        self.efforts = tuple(model.efforts)
        if self.effort not in self.efforts:
            self.effort = self.efforts[-1]
        return model


class _ClampingPool(Pool):
    def __call__(self) -> FakeClient:
        if self._first:
            self._first = False
            return self.made[0]
        client = _ClampingClient()
        client.session = FakeSession(f"session-{len(self.made) + 1}", None)
        self.made.append(client)
        return client


async def test_a_model_only_patch_refreshes_the_cached_effort_after_clamping():
    """Changing only the model must not leave a cached effort the new model refuses to replay."""
    first = _ClampingClient()
    async with serve(_ClampingPool(first)) as (http, _runner):
        high = await http.patch("/settings", json={"session_id": "session-2", "effort": "high"})
        assert high.status_code == 200 and high.json()["effort"] == "high"
        switched = await http.patch("/settings", json={"session_id": "session-2", "model": "fast"})
        assert switched.status_code == 200 and switched.json()["effort"] == "medium"
        replay = await http.get("/settings", params={"session_id": "session-2"})
        assert replay.status_code == 200 and replay.json()["effort"] == "medium"


async def test_opening_a_fresh_draft_keeps_it_reachable_after_another_new_session():
    """Opening an unwritten draft must not mark it disposable when a later POST /sessions spawns another one."""
    first = FakeClient()
    async with serve(Pool(first)) as (http, runner):
        draft_a = (await http.post("/sessions")).json()["id"]
        opened = await http.post(f"/sessions/{draft_a}/open")
        assert opened.status_code == 200 and opened.json()["id"] == draft_a
        draft_b = (await http.post("/sessions")).json()["id"]
        assert draft_b != draft_a
        assert draft_a in {slot.session_id for slot in runner.slots}
        prompted = await http.post("/prompts", json={"session_id": draft_a, "text": "hello"})
        assert prompted.status_code == 200


async def test_a_pinned_aside_slot_stays_open_for_a_message_until_unpinned():
    """A TUI-held secondary session keeps its worker slot across another session's tidy, then closes on unpin."""
    first = FakeClient()
    async with serve(Pool(first)) as (http, runner):
        session_a = (await http.post("/sessions")).json()["id"]
        pinned = await http.post(f"/sessions/{session_a}/pin")
        assert pinned.status_code == 200 and pinned.json() == {"pinned": True}
        session_b = (await http.post("/sessions")).json()["id"]
        assert session_b != session_a
        assert session_a in {slot.session_id for slot in runner.slots}
        prompted = await http.post("/prompts", json={"session_id": session_a, "text": "hello"})
        assert prompted.status_code == 200
        assert session_a in {slot.session_id for slot in runner.slots}, (
            "a pinned idle aside survives tidying after its run"
        )
        unpinned = await http.post(f"/sessions/{session_a}/unpin")
        assert unpinned.status_code == 200 and unpinned.json() == {"pinned": False}
        assert session_a not in {slot.session_id for slot in runner.slots}


async def test_closing_or_reusing_the_current_slot_restores_server_startup_permission():
    """A PATCHed permission must not outlive the session identity that was granted it."""
    first = FakeClient()
    ids = iter(["fresh-1", "fresh-2", "fresh-3"])

    def new_session():
        first.session = FakeSession(next(ids), None)
        return first.session

    first.sessions.new = new_session  # type: ignore[method-assign]
    async with serve(Pool(first)) as (http, _runner):
        current = (await http.get("/sessions/current")).json()["id"]
        patched = await http.patch("/settings", json={"session_id": current, "permission": "full"})
        assert patched.status_code == 200 and patched.json()["permission"] == "full"
        closed = await http.post(f"/sessions/{current}/close")
        assert closed.status_code == 200 and closed.json() == {"closed": True}
        after_close = await http.get("/settings")
        assert after_close.status_code == 200 and after_close.json()["permission"] == "deny"

        patched = await http.patch("/settings", json={"permission": "full"})
        assert patched.status_code == 200 and patched.json()["permission"] == "full"
        created = await http.post("/sessions")
        assert created.status_code == 201
        after_new = await http.get("/settings")
        assert after_new.status_code == 200 and after_new.json()["permission"] == "deny"


async def test_opening_with_pin_keeps_the_slot_alive_across_another_open():
    """Open+pin is atomic, so another open cannot reuse or tidy the slot the caller just took."""
    first = FakeClient()
    async with serve(Pool(first)) as (http, runner):
        opened = await http.post("/sessions/session-1/open", json={"pin": True})
        assert opened.status_code == 200
        pinned = [slot for slot in runner.slots if slot.session_id == "session-1" and slot.pinned]
        assert len(pinned) == 1
        other = await http.post("/sessions/session-2/open")
        assert other.status_code == 200
        assert "session-1" in {slot.session_id for slot in runner.slots}
        created = await http.post("/sessions", json={"pin": True})
        assert created.status_code == 201
        new_slot = runner._slot_for(created.json()["id"])
        assert new_slot is not None and new_slot.pinned


async def test_a_deleted_remembered_model_does_not_block_replaying_or_correcting_a_session():
    """A cached model removed from configuration is dropped instead of making its session unreachable."""
    first = FakeClient()
    removed = False
    original_remove = first.remove_model

    def remove_model(which: str | int):
        nonlocal removed
        result = original_remove(which)
        removed = True
        return result

    first.remove_model = remove_model  # type: ignore[method-assign]

    class _Factory:
        def __init__(self) -> None:
            self.first = True
            self.made = [first]

        def __call__(self) -> FakeClient:
            if self.first:
                self.first = False
                return first
            client = FakeClient()
            if removed:
                client.models = tuple(model for model in client.models if model.name != "fast")
                if client.model.name == "fast":
                    client.model = client.models[0]
            client.session = FakeSession(f"session-{len(self.made) + 1}", None)
            self.made.append(client)
            return client

    async with serve(_Factory()) as (http, _runner):  # type: ignore[arg-type]
        remembered = await http.patch("/settings", json={"session_id": "session-2", "model": "fast"})
        assert remembered.status_code == 200 and remembered.json()["model"]["name"] == "fast"
        deleted = await http.delete("/models/fast")
        assert deleted.status_code == 200
        settings = await http.get("/settings", params={"session_id": "session-2"})
        assert settings.status_code == 200 and settings.json()["model"]["name"] == "gpt-5"
        corrected = await http.patch("/settings", json={"session_id": "session-2", "model": "gpt-5"})
        assert corrected.status_code == 200 and corrected.json()["model"]["name"] == "gpt-5"


async def test_compaction_edits_on_two_pinned_slots_do_not_overlap_config_writes():
    """The config file lock is runner-wide, so two slots' thresholds cannot lose each other's write."""
    import threading
    import time

    class _SlowCompactClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.finished = threading.Event()
            self.active = 0
            self.peak = 0
            self._guard = threading.Lock()

        def use_compact_percent(self, percent: float):
            with self._guard:
                self.active += 1
                self.peak = max(self.peak, self.active)
            self.entered.set()
            time.sleep(0.08)
            with self._guard:
                self.active -= 1
            self.finished.set()
            return super().use_compact_percent(percent)

    first = _SlowCompactClient()
    second = _SlowCompactClient()
    second.session = FakeSession("session-2", None)
    made = iter([first, second])

    class _Factory:
        def __call__(self) -> FakeClient:
            return next(made)

    async with serve(_Factory()) as (http, _runner):  # type: ignore[arg-type]
        assert (await http.post("/sessions/session-1/open", json={"pin": True})).status_code == 200
        assert (await http.post("/sessions/session-2/open", json={"pin": True})).status_code == 200

        first_patch = asyncio.create_task(
            http.patch("/settings", json={"session_id": "session-1", "compact_percent": 55})
        )
        await until(first.entered.is_set)
        second_patch = asyncio.create_task(
            http.patch("/settings", json={"session_id": "session-2", "compact_percent": 65})
        )
        await asyncio.sleep(0.03)
        assert not second.entered.is_set(), "the second slot must wait for the config-file write lock"

        first_reply, second_reply = await asyncio.gather(first_patch, second_patch)
        assert first_reply.status_code == 200 and second_reply.status_code == 200
        assert first.finished.is_set() and second.finished.is_set()
        assert first.peak == 1 and second.peak == 1


async def test_a_rejected_blank_prompt_keeps_an_unwritten_aside_draft_reachable():
    """A failed first prompt must not clear the draft before cleanup decides the slot can be closed."""

    class _StrictPool(Pool):
        def __call__(self) -> FakeClient:
            client = super().__call__()
            original = client.prompt

            def prompt(text: str, **options: object):
                if not text.strip():
                    raise ValueError("Prompt text cannot be empty")
                return original(text, **options)

            client.prompt = prompt  # type: ignore[method-assign]
            return client

    first = FakeClient()
    async with serve(_StrictPool(first)) as (http, runner):
        draft_a = (await http.post("/sessions")).json()["id"]
        draft_b = (await http.post("/sessions")).json()["id"]
        assert draft_a != draft_b
        rejected = await http.post("/prompts", json={"text": "   ", "session_id": draft_a})
        assert rejected.status_code == 200 and "event: error" in rejected.text
        assert runner._slot_for(draft_a) is not None, "the unwritten draft slot must survive the rejected start"

        retried = await http.post("/prompts", json={"text": "hello", "session_id": draft_a})
        assert retried.status_code == 200 and "event: result" in retried.text


async def test_retaking_a_locked_session_discards_stale_runner_permission_and_effort(tmp_path: Path):
    """Taking ownership from another process must not replay a cached ask/high over its deny/low."""
    from server_fakes import FakeSession

    class _LockedSession(FakeSession):
        def __init__(self, name: str) -> None:
            super().__init__(name)
            self.locked = True
            self.retaken = 0

        def retake(self) -> bool:
            self.retaken += 1
            self.locked = False
            return True

    first = FakeClient()
    first.session = _LockedSession("session-1")
    first.permission = "deny"
    first.effort = "low"
    settings = Settings(workspace=tmp_path, permission=None)
    app = create_app(settings, client_factory=lambda: first)
    async with app.router.lifespan_context(app):
        runner = app.state.runner
        runner.record_session_settings("session-1", permission="ask", effort="high")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=10) as http:
            reply = await http.get("/sessions/current", params={"session_id": "session-1"})

        assert reply.status_code == 200
        assert first.session.retaken == 1
        assert first.permission == "deny" and first.effort == "low"
        overrides = runner._session_settings.get("session-1", {})
        assert overrides.get("permission") == "deny" and overrides.get("effort") == "low"


async def test_model_crud_refreshes_other_pinned_slots():
    """A model added or removed on B's current client must appear/disappear in pinned A too."""
    from server_fakes import FakeSession

    catalog: list[object] = []

    class _CatalogClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.refresh_calls = 0

        def _refresh_models(self):
            self.refresh_calls += 1
            self.models = tuple(catalog)  # type: ignore[arg-type]
            return self.models

        def add_model(self, entry):
            model = super().add_model(entry)
            catalog[:] = list(self.models)
            return model

        def remove_model(self, which):
            model = super().remove_model(which)
            catalog[:] = list(self.models)
            return model

    first = _CatalogClient()
    second = _CatalogClient()
    second.session = FakeSession("session-2", None)
    catalog[:] = list(first.models)
    second.models = tuple(catalog)
    made = iter([first, second])

    class _Factory:
        def __call__(self) -> FakeClient:
            return next(made)

    async with serve(_Factory()) as (http, _runner):  # type: ignore[arg-type]
        assert (await http.post("/sessions/session-1/open", json={"pin": True})).status_code == 200
        assert (await http.post("/sessions/session-2/open", json={"pin": True})).status_code == 200

        added = await http.post("/models", json={"model": "c-model", "display_model": "C"})
        assert added.status_code == 201
        assert first.refresh_calls >= 1
        assert any(model.name == "C" for model in first.models)
        selected = await http.patch("/settings", json={"session_id": "session-1", "model": "C"})
        assert selected.status_code == 200 and selected.json()["model"]["name"] == "C"

        removed = await http.delete("/models/C")
        assert removed.status_code == 200
        assert not any(model.name == "C" for model in first.models)
        rejected = await http.patch("/settings", json={"session_id": "session-1", "model": "C"})
        assert rejected.status_code == 400


async def test_cancelling_a_model_edit_holds_the_config_lock_until_its_thread_finishes():
    """A cancelled PATCH /models must not let the next edit run while its stale config snapshot is still unwritten."""
    import threading

    class _BlockingClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()
            self.guard = threading.Lock()
            self.calls = 0
            self.active = 0
            self.peak = 0

        def update_model(self, which, changes):
            with self.guard:
                self.calls += 1
                self.active += 1
                self.peak = max(self.peak, self.active)
                first = self.calls == 1
            if first:
                self.entered.set()
                assert self.release.wait(2)
            with self.guard:
                self.active -= 1
            return super().update_model(which, changes)

    client = _BlockingClient()

    class _Factory:
        def __call__(self) -> FakeClient:
            return client

    async with serve(_Factory()) as (http, _runner):  # type: ignore[arg-type]
        first = asyncio.create_task(http.patch("/models/gpt-5", json={"display_model": "Renamed"}))
        await until(client.entered.is_set)
        first.cancel()
        await asyncio.sleep(0.02)
        second = asyncio.create_task(http.patch("/models/fast", json={"display_model": "Fast2"}))
        await asyncio.sleep(0.05)
        assert client.calls == 1, "the second edit must wait while the cancelled edit's thread is still paused"
        assert not first.done(), "cancellation waits for the configuration write thread"
        client.release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1].status_code == 200  # type: ignore[union-attr]
        assert client.calls == 2 and client.peak == 1
