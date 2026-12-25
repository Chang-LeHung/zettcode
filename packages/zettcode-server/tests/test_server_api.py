"""The JSON API, driven through the application without a model or a provider."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from server_fakes import FakeClient
from zettcode.server.app import create_app
from zettcode.server.settings import Settings


@asynccontextmanager
async def serve(client: FakeClient, *, token: str | None = None) -> AsyncIterator[httpx.AsyncClient]:
    """Run the application's lifespan and hand back a client that speaks to it in-process."""
    app = create_app(Settings(workspace=Path("/tmp/zettcode-server-test"), token=token), client_factory=lambda: client)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            yield http


@asynccontextmanager
async def serve_runner(
    client: FakeClient, *, token: str | None = None
) -> AsyncIterator[tuple[httpx.AsyncClient, object]]:
    """Like :func:`serve`, also handing back the runner so slot state can be inspected."""
    app = create_app(Settings(workspace=Path("/tmp/zettcode-server-test"), token=token), client_factory=lambda: client)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            yield http, app.state.runner


async def test_health_says_which_session_and_workspace_it_serves_and_that_nothing_runs():
    async with serve(FakeClient()) as http:
        response = await http.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and body["busy"] is False
    assert body["session"] == "session-1" and body["workspace"] == str(Path("/tmp/zettcode-server-test"))
    assert body["version"]


async def test_a_configured_token_is_required_everywhere_but_on_health():
    async with serve(FakeClient(), token="s3cret") as http:
        assert (await http.get("/health")).status_code == 200

        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic s3cret"}):
            refused = await http.get("/models", headers=headers)
            assert refused.status_code == 401, headers
            assert refused.json()["error"] == "unauthorized"
            assert refused.headers["www-authenticate"] == "Bearer"

        accepted = await http.get("/models", headers={"Authorization": "Bearer s3cret"})
        assert accepted.status_code == 200

        lower = await http.get("/models", headers={"authorization": "bearer s3cret"})
        assert lower.status_code == 200, "the scheme is case-insensitive"

        state_refused = await http.get("/sessions/session-2/state")
        assert state_refused.status_code == 401 and state_refused.json()["error"] == "unauthorized"
        state_accepted = await http.get("/sessions/session-2/state", headers={"Authorization": "Bearer s3cret"})
        assert state_accepted.status_code == 200 and state_accepted.json()["open"] is False


async def test_without_a_configured_token_nothing_is_asked_for():
    async with serve(FakeClient()) as http:
        assert (await http.get("/models")).status_code == 200


async def test_the_models_endpoint_lists_them_and_marks_the_active_one():
    async with serve(FakeClient()) as http:
        body = (await http.get("/models")).json()

    assert [model["name"] for model in body["models"]] == ["gpt-5", "fast"]
    assert body["current"] == "gpt-5"
    assert body["models"][0]["active"] is True and body["models"][1]["active"] is False
    assert body["models"][0]["efforts"] == ["low", "medium", "high"]


async def test_settings_can_be_read_and_changed():
    async with serve(FakeClient()) as http:
        before = (await http.get("/settings")).json()
        assert before["model"]["name"] == "gpt-5" and before["effort"] == "medium"
        assert before["permission"] == "deny"
        assert set(before["permissions"]) == {"deny", "ask", "safe", "full"}
        assert before["harness"] is False, "the harness starts off"

        changed = await http.patch("/settings", json={"model": "fast", "effort": "low", "permission": "safe"})

    assert changed.status_code == 200
    body = changed.json()
    assert body["model"]["name"] == "fast" and body["effort"] == "low" and body["permission"] == "safe"
    assert body["model"]["active"] is True


async def test_the_old_name_of_the_full_level_is_still_taken_and_answered_as_the_new_one():
    async with serve(FakeClient()) as http:
        changed = await http.patch("/settings", json={"permission": "auto"})
        refused = await http.patch("/settings", json={"permission": "yolo"})

    assert changed.status_code == 200 and changed.json()["permission"] == "full"
    assert refused.status_code == 422


async def test_the_harness_is_switched_through_the_settings_and_a_change_may_name_only_it():
    fake = FakeClient()
    async with serve(fake) as http:
        on = await http.patch("/settings", json={"harness": True})
        read = (await http.get("/settings")).json()
        off = await http.patch("/settings", json={"harness": False})
        nothing = await http.patch("/settings", json={})

    assert on.status_code == 200 and on.json()["harness"] is True and read["harness"] is True
    assert off.json()["harness"] is False and fake.harness is False
    assert nothing.status_code == 422 or nothing.status_code == 400
    assert "harness" in nothing.text


async def test_the_compaction_point_is_listed_and_can_be_moved_from_the_settings():
    fake = FakeClient()
    async with serve(fake) as http:
        before = (await http.get("/settings")).json()
        assert before["model"]["compact_percent"] == 80 and before["unsaved"] is None

        moved = await http.patch("/settings", json={"compact_percent": 55})
        listed = (await http.get("/models")).json()
        too_far = await http.patch("/settings", json={"compact_percent": 120})
        nothing = await http.patch("/settings", json={"compact_percent": 0})

    assert moved.status_code == 200
    assert moved.json()["model"]["compact_percent"] == 55 and moved.json()["unsaved"] is None
    assert listed["models"][0]["compact_percent"] == 55
    assert too_far.status_code == 422 and nothing.status_code == 422
    assert fake.model.compact_percent == 55


async def test_a_compaction_point_that_could_not_be_written_says_why():
    fake = FakeClient()
    fake.unwritten = "the model in use is not in the config file"
    async with serve(fake) as http:
        moved = await http.patch("/settings", json={"compact_percent": 40})

    assert moved.status_code == 200
    assert moved.json()["model"]["compact_percent"] == 40
    assert "not in the config file" in moved.json()["unsaved"]


async def test_a_setting_that_changes_nothing_is_a_client_error_and_so_is_an_unknown_value():
    async with serve(FakeClient()) as http:
        empty = await http.patch("/settings", json={})
        unknown = await http.patch("/settings", json={"model": "no-such-model"})
        wrong = await http.patch("/settings", json={"effort": "galaxy"})

    assert empty.status_code == 400 and empty.json()["error"] == "invalid"
    assert "at least one" in empty.json()["message"]
    assert unknown.status_code == 400 and "no-such-model" in unknown.json()["message"]
    assert wrong.status_code == 400 and "galaxy" in wrong.json()["message"]


async def test_the_settings_body_is_validated_with_the_field_that_was_wrong():
    async with serve(FakeClient()) as http:
        response = await http.patch("/settings", json={"permission": "whatever"})

    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid" and "permission" in body["message"]


async def test_sessions_are_listed_most_recent_first_and_the_current_one_is_marked():
    async with serve(FakeClient()) as http:
        body = (await http.get("/sessions")).json()

    assert [item["id"] for item in body["sessions"]] == ["session-1", "session-2"]
    assert body["sessions"][0]["current"] is True and body["sessions"][1]["current"] is False
    assert body["sessions"][0]["title"] == "A conversation"


async def test_the_list_takes_a_limit_and_refuses_a_nonsense_one():
    async with serve(FakeClient()) as http:
        limited = await http.get("/sessions", params={"limit": 1})
        too_many = await http.get("/sessions", params={"limit": 10_000})

    assert [item["id"] for item in limited.json()["sessions"]] == ["session-1"]
    assert too_many.status_code == 422


async def test_a_new_session_answers_201_and_becomes_the_current_one():
    async with serve(FakeClient()) as http:
        created = await http.post("/sessions", json={"title": "Fresh"})
        current = await http.get("/sessions/current")

    assert created.status_code == 201
    assert created.json()["title"] == "Fresh" and created.json()["current"] is True
    assert current.json()["id"] == created.json()["id"]


async def test_a_new_session_needs_no_body():
    async with serve(FakeClient()) as http:
        created = await http.post("/sessions")

    assert created.status_code == 201 and created.json()["title"] is None


async def test_opening_a_stored_session_continues_it_and_an_unknown_one_is_a_404():
    async with serve(FakeClient()) as http:
        opened = await http.post("/sessions/session-2/open")
        missing = await http.post("/sessions/nope/open")

    assert opened.status_code == 200 and opened.json()["id"] == "session-2"
    assert missing.status_code == 404
    assert missing.json()["error"] == "not_found" and "nope" in missing.json()["message"]


async def test_the_current_session_can_be_read_renamed_forked_and_compacted():
    client = FakeClient()
    async with serve(client) as http:
        current = (await http.get("/sessions/current")).json()
        renamed = (await http.post("/sessions/current/rename", json={"title": "Renamed"})).json()
        forked = (await http.post("/sessions/current/fork")).json()
        compacted = (await http.post("/sessions/current/compact")).json()

    assert current["id"] == "session-1" and current["usage"]["input_tokens"] == 10
    assert current["locked"] is False
    assert renamed["id"] == "session-1" and renamed["title"] == "Renamed" and renamed["current"] is True
    assert forked["id"] == "session-fork"
    assert compacted == {"applied": False, "summary": "", "compressed": 0, "kept": 0}


async def test_a_rename_needs_a_name():
    async with serve(FakeClient()) as http:
        empty = await http.post("/sessions/current/rename", json={"title": ""})
        missing = await http.post("/sessions/current/rename", json={})

    assert empty.status_code == 422 and missing.status_code == 422


async def test_the_context_report_and_the_history_of_the_current_session():
    async with serve(FakeClient()) as http:
        context = (await http.get("/sessions/current/context")).json()
        history = (await http.get("/sessions/current/history")).json()

    assert context["window"] == 200_000 and context["shares"][0]["name"] == "System"
    assert history["messages"][0]["role"] == "user" and history["messages"][0]["text"] == "hello"


async def test_the_full_history_includes_what_a_compaction_folded_away_and_the_default_does_not():
    async with serve(FakeClient()) as http:
        default = (await http.get("/sessions/current/history")).json()
        full = (await http.get("/sessions/current/history", params={"full": "true"})).json()

    assert [m["role"] for m in default["messages"]] == ["user"]
    assert [m["role"] for m in full["messages"]] == ["user", "summary"]


async def test_a_user_message_comes_back_with_its_pictures_encoded():
    from zettcode.sdk.types import Image, Message

    client = FakeClient()
    client.session.messages = [
        Message(role="user", text="look", images=1, pictures=(Image(b"\x89PNG1234", "image/png"),))
    ]
    async with serve(client) as http:
        (message,) = (await http.get("/sessions/current/history")).json()["messages"]

    assert message["images"] == 1
    assert message["pictures"] == [{"data": "iVBORzEyMzQ=", "media_type": "image/png"}]


async def test_before_anything_was_measured_the_context_report_is_null_and_not_an_error():
    client = FakeClient()
    client.session.report = None
    async with serve(client) as http:
        response = await http.get("/sessions/current/context")

    assert response.status_code == 200 and response.json() is None


async def test_a_context_request_for_a_session_with_no_slot_uses_the_stored_fast_path_without_opening_it():
    from zettcode.sdk.types import ContextReport, ContextShare

    stored = ContextReport(
        window=123_000,
        used=456,
        measured_by="tokenizer",
        shares=(ContextShare("User messages", 456, 2),),
        partial=True,
        from_provider=False,
    )
    fast = FakeClient()
    fast.session.report = ContextReport(window=9, used=1, measured_by="live", shares=())
    calls: list[str] = []
    opened: list[str] = []
    original_open = fast.sessions.open

    async def context_of(session_id: str):
        calls.append(session_id)
        return stored

    async def open_session(session_id: str):
        opened.append(session_id)
        return await original_open(session_id)

    fast.sessions.context_of = context_of  # type: ignore[attr-defined]
    fast.sessions.open = open_session  # type: ignore[method-assign]
    async with serve_runner(fast) as (http, runner):
        response = await http.get("/sessions/current/context", params={"session_id": "session-2"})
        padded = await http.get("/sessions/current/context", params={"session_id": "  session-2  "})
        current = (await http.get("/sessions/current")).json()
        slots = [slot.session_id for slot in runner.slots]

    assert response.status_code == 200
    assert padded.status_code == 200 and padded.json() == response.json()
    assert calls == ["session-2", "session-2"], "the server trims the id before asking the store"
    assert opened == [], "the stored fast path opens nothing"
    assert current["id"] == "session-1", "the current conversation is untouched"
    assert slots == ["session-1"], "no aside slot was created"

    full = FakeClient()
    full_original_open = full.sessions.open

    async def full_open(session_id: str):
        session = await full_original_open(session_id)
        session.report = stored
        return session

    full.sessions.open = full_open  # type: ignore[method-assign]
    async with serve(full) as http:
        full_response = await http.get("/sessions/current/context", params={"session_id": "session-2"})

    assert full_response.status_code == 200
    assert response.json() == full_response.json()


async def test_a_context_request_for_a_session_with_a_slot_reports_its_live_request():
    from zettcode.sdk.types import ContextReport, ContextShare

    fake = FakeClient()
    live = ContextReport(window=321, used=12, measured_by="live", shares=(ContextShare("Live", 12, 1),))
    stored = ContextReport(window=999, used=99, measured_by="stored", shares=(ContextShare("Stored", 99, 1),))
    calls: list[str] = []

    async def context_of(session_id: str):
        calls.append(session_id)
        return stored

    fake.sessions.context_of = context_of  # type: ignore[attr-defined]
    async with serve(fake) as http:
        opened = await http.post("/sessions/session-2/open")
        assert opened.status_code == 200
        fake.session.report = live
        response = await http.get("/sessions/current/context", params={"session_id": "session-2"})
        padded = await http.get("/sessions/current/context", params={"session_id": "  session-2  "})

    assert calls == [], "a session with an open slot reports its live request, never the stored file"
    assert response.status_code == 200 and response.json()["window"] == 321
    assert response.json()["used"] == 12 and response.json()["measured_by"] == "live"
    assert padded.status_code == 200 and padded.json() == response.json()


async def test_a_context_request_falls_back_to_the_full_open_when_the_stored_read_is_none_or_fails():
    fake = FakeClient()
    calls: list[str] = []

    async def missing(session_id: str):
        calls.append(session_id)
        return None

    fake.sessions.context_of = missing  # type: ignore[attr-defined]
    async with serve(fake) as http:
        absent = await http.get("/sessions/current/context", params={"session_id": "session-2"})

    assert calls == ["session-2"] and absent.status_code == 200
    assert absent.json()["window"] == 200_000 and absent.json()["used"] == 1_000

    broken_fake = FakeClient()

    async def broken(session_id: str):
        raise RuntimeError("the conversation could not be measured")

    broken_fake.sessions.context_of = broken  # type: ignore[attr-defined]
    async with serve(broken_fake) as http:
        recovered = await http.get("/sessions/current/context", params={"session_id": "session-2"})
        unknown = await http.get("/sessions/current/context", params={"session_id": "nope"})

    assert recovered.status_code == 200 and recovered.json()["used"] == 1_000
    assert unknown.status_code == 404 and unknown.json()["error"] == "not_found"


async def test_the_context_endpoint_requires_the_configured_token_before_using_the_fast_path():
    from zettcode.sdk.types import ContextReport, ContextShare

    fake = FakeClient()
    calls: list[str] = []

    async def context_of(session_id: str):
        calls.append(session_id)
        return ContextReport(window=99, used=7, measured_by="t", shares=(ContextShare("User", 7, 1),))

    fake.sessions.context_of = context_of  # type: ignore[attr-defined]
    async with serve(fake, token="s3cret") as http:
        refused = await http.get("/sessions/current/context", params={"session_id": "session-2"})
        assert calls == [], "an unauthorized request must not reach the stored read"
        accepted = await http.get(
            "/sessions/current/context",
            params={"session_id": "session-2"},
            headers={"Authorization": "Bearer s3cret"},
        )

    assert refused.status_code == 401 and refused.json()["error"] == "unauthorized"
    assert accepted.status_code == 200 and accepted.json()["window"] == 99
    assert calls == ["session-2"]


async def test_a_command_answers_with_a_document_beside_the_old_fields():
    """`markdown` is a new field on the same answer: the document, and the message a command already had."""
    async with serve(FakeClient()) as http:
        listed = await http.get("/commands")
        document = await http.post("/commands/notes", json={"argument": "today"})
        words = await http.post("/commands/hello", json={"argument": ""})
        unknown = await http.post("/commands/missing", json={"argument": ""})

    assert [entry["name"] for entry in listed.json()["commands"]] == ["/notes", "/hello", "/brief"]
    assert document.status_code == 200
    body = document.json()
    assert body["markdown"] == "# Notes\n\ntoday" and body["message"] == ""
    assert words.json()["markdown"] == "" and words.json()["message"] == "hello"
    assert unknown.status_code == 404 and unknown.json()["error"] == "not_found"


async def test_a_command_that_refuses_is_busy_while_a_run_holds_the_slot():
    """The shell refuses a `when_busy="refuse"` command; the server must too, before its handler moves anything."""
    from zettcode.sdk.errors import SessionBusyError
    from zettcode.server.runner import Runner

    runner = Runner(Settings(workspace=Path("/tmp/zettcode-server-test")), factory=lambda: FakeClient())
    await runner.start()
    try:
        await runner.slot.lock.acquire()
        with pytest.raises(SessionBusyError):
            await runner.run_command("/hello", "")
    finally:
        runner.slot.lock.release()
        await runner.close()


async def test_a_command_preset_hands_its_cache_mode_to_the_client_that_runs_it():
    """A preset that one-off caching is right for says so, and the answer carries it to the client."""
    async with serve(FakeClient()) as http:
        preset = await http.post("/commands/brief", json={"argument": ""})
        words = await http.post("/commands/notes", json={"argument": ""})

    assert preset.json()["prompt"] == "the brief" and preset.json()["cache"] == "read"
    assert words.json()["cache"] == "", "a command without a preference leaves the turn its default"


async def test_usage_reports_the_session_totals():
    async with serve(FakeClient()) as http:
        body = (await http.get("/usage")).json()

    assert body["input_tokens"] == 100 and body["output_tokens"] == 20 and body["requests"] == 2


async def test_an_unexpected_failure_is_a_500_in_the_same_shape(monkeypatch):
    client = FakeClient()

    async def explode(*args, **kwargs):
        raise RuntimeError("the store is on fire")

    client.sessions.list = explode  # type: ignore[method-assign]
    async with serve(client) as http:
        response = await http.get("/sessions")

    assert response.status_code == 500
    assert response.json() == {"error": "internal", "message": "the store is on fire"}


async def test_the_openapi_schema_lists_the_endpoints():
    app = create_app(Settings(workspace=Path("/tmp/zettcode-server-test")), client_factory=FakeClient)
    schema = app.openapi()

    assert {"/health", "/models", "/settings", "/sessions", "/prompts", "/runs/cancel"} <= set(schema["paths"])
    assert schema["info"]["title"] == "ZettCode server"


@pytest.mark.parametrize("path", ["/", "/openapi.json", "/docs"])
async def test_the_usual_fastapi_surface_is_there(path: str):
    async with serve(FakeClient()) as http:
        response = await http.get(path)

    assert response.status_code == 200


async def test_session_nodes_and_rewind_endpoints():
    from zettcode.sdk.session import NodeCursor, NodePage, TreeNode
    from zettcode.sdk.types import Message

    client = FakeClient()
    sample = TreeNode(id="m1", parent_id=None, message=Message(role="user", text="hello"), active=True)
    rewound: list[str | None] = []

    async def nodes_page(*, cursor=None, limit=50):
        del cursor, limit
        return NodePage(nodes=(sample,), cursor=NodeCursor("sess-1", 42))

    async def node(message_id: str):
        return sample if message_id == "m1" else None

    async def rewind(message_id: str | None) -> bool:
        rewound.append(message_id)
        return True

    client.session.nodes_page = nodes_page  # type: ignore[attr-defined]
    client.session.node = node  # type: ignore[attr-defined]
    client.session.rewind = rewind  # type: ignore[attr-defined]

    async with serve(client) as http:
        page_resp = await http.get("/sessions/current/nodes?limit=10")
        assert page_resp.status_code == 200
        page = page_resp.json()
        assert len(page["nodes"]) == 1 and page["nodes"][0]["id"] == "m1"
        assert page["cursor"] == {"session_id": "sess-1", "offset": 42}

        one_resp = await http.get("/sessions/current/nodes/m1")
        assert one_resp.status_code == 200 and one_resp.json()["message"]["text"] == "hello"

        missing = await http.get("/sessions/current/nodes/does-not-exist")
        assert missing.status_code == 404

        rewind_resp = await http.post("/sessions/current/rewind", json={"message_id": None})
        assert rewind_resp.status_code == 200 and rewind_resp.json() == {"changed": True}
        assert rewound == [None]


async def test_sessions_endpoints_accept_and_report_mode_and_bot_id():
    async with serve(FakeClient()) as http:
        initial = (await http.get("/sessions/current")).json()
        assert initial["mode"] == "general"
        assert initial["bot_id"] is None

        invalid = await http.post("/sessions", json={"mode": "Invalid Mode!"})
        assert invalid.status_code == 422

        created = await http.post("/sessions", json={"title": "Architect", "mode": "bot", "bot_id": "bot-1"})
        assert created.status_code == 201
        body = created.json()
        assert body["mode"] == "bot"
        assert body["bot_id"] == "bot-1"
        assert body["title"] == "Architect"

        current = (await http.get("/sessions/current")).json()
        assert current["mode"] == "bot"
        assert current["bot_id"] == "bot-1"

        listed = (await http.get("/sessions")).json()["sessions"]
        by_id = {item["id"]: item for item in listed}
        assert by_id[body["id"]]["mode"] == "bot"
        assert by_id[body["id"]]["bot_id"] == "bot-1"

        reopened = await http.post(f"/sessions/{body['id']}/open")
        assert reopened.status_code == 200
        assert reopened.json()["mode"] == "bot"
        assert reopened.json()["bot_id"] == "bot-1"

        renamed = await http.post("/sessions/current/rename", json={"title": "Renamed Bot"})
        assert renamed.status_code == 200
        assert renamed.json()["mode"] == "bot"
        assert renamed.json()["bot_id"] == "bot-1"

        named = await http.post("/sessions/current/name")
        assert named.status_code == 200
        assert named.json()["mode"] == "bot"
        assert named.json()["bot_id"] == "bot-1"

        forked = await http.post("/sessions/current/fork")
        assert forked.status_code == 200
        assert forked.json()["mode"] == "bot"
        assert forked.json()["bot_id"] == "bot-1"


async def test_new_session_spawn_branch_sets_mode_and_closes_client_on_failure():
    clients = [FakeClient(), FakeClient(), FakeClient()]
    idx = 0

    def factory() -> FakeClient:
        nonlocal idx
        chosen = clients[idx]
        idx += 1
        return chosen

    # Second POST /sessions triggers _spawn() because the first slot is marked draft=True.
    # Make the third spawned client's set_mode raise to ensure aclose() is called on error.
    def _fail_set_mode(*_args: object, **_kwargs: object) -> str:
        raise OSError("cannot persist mode")

    clients[2].session.set_mode = _fail_set_mode  # type: ignore[method-assign]

    app = create_app(Settings(workspace=Path("/tmp/zettcode-server-test")), client_factory=factory)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            first = await http.post("/sessions", json={"mode": "bot", "bot_id": "bot-a"})
            assert first.status_code == 201 and first.json()["bot_id"] == "bot-a"

            second = await http.post("/sessions", json={"mode": "bot", "bot_id": "bot-b"})
            assert second.status_code == 201
            assert second.json()["mode"] == "bot"
            assert second.json()["bot_id"] == "bot-b"

            third = await http.post("/sessions", json={"mode": "bot", "bot_id": "bot-c"})
            assert third.status_code >= 500
            assert clients[2].closed is True
