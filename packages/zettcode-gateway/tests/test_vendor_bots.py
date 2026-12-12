"""The owned vendor lifecycle through the HTTP API, without a vendor runtime."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

from gateway_fakes import GATEWAY_ID, FakeBackend
from zettcode.gateway.agents import AgentError, AgentManager, BotSpec
from zettcode.gateway.app import create_app
from zettcode.gateway.bots import VendorBots
from zettcode.gateway.roles import ExternalRole, Roles
from zettcode.gateway.service import Gateway
from zettcode.gateway.settings import Settings

URL = "/api/bots/vendor"
WRITER = {"Authorization": "Bearer write-secret"}


@pytest.fixture
def parts(tmp_path, monkeypatch):
    settings = Settings(
        token="write-secret",
        read_token="read-secret",
        directory=tmp_path / "gateway",
        roots=(tmp_path,),
        allow_full=True,
    )
    sessions = {}

    async def start(_manager, provider, title, session_id, spec):
        assert Roles(settings.directory).external(session_id).spec == replace(spec, gateway_id="")
        assert spec.gateway_id == GATEWAY_ID
        session = SimpleNamespace(connected=True, handle=session_id)
        sessions[session_id] = session
        return session

    async def stop(_manager, session_id):
        return sessions.pop(session_id, None) is not None

    start_calls, stop_calls = AsyncMock(side_effect=start), AsyncMock(side_effect=stop)
    monkeypatch.setattr(AgentManager, "has_bot_provider", lambda manager, provider: True)
    monkeypatch.setattr(AgentManager, "start_bot", lambda manager, *args: start_calls(manager, *args))
    monkeypatch.setattr(AgentManager, "stop_bot", lambda manager, *args: stop_calls(manager, *args))
    monkeypatch.setattr(AgentManager, "running", lambda _: dict(sessions))

    async def close(_manager):
        sessions.clear()

    monkeypatch.setattr(AgentManager, "close", close)
    return settings, start_calls, stop_calls


def client_for(settings, backend=None):
    return TestClient(create_app(settings, backend if backend is not None else FakeBackend()), headers=WRITER)


def form_for(settings):
    return {
        "provider": "codex",
        "name": " Reviewer ",
        "workspace": str(settings.roots[0]),
        "permission": "read",
        "model": " chosen ",
        "system_prompt": " Review only. ",
    }


def test_vendor_catalog_lists_sdk_choices_without_starting_a_bot(parts, monkeypatch):
    settings, start, _ = parts
    discover = AsyncMock(return_value=[("sonnet", "Sonnet")])
    monkeypatch.setattr(AgentManager, "bot_models", discover)
    with client_for(settings) as client:
        url = f"{URL}/models/claude"
        assert client.get(url).json() == {"models": [{"id": "sonnet", "label": "Sonnet"}]}
        assert client.get(url, headers={"Authorization": "Bearer read-secret"}).status_code == 403
        assert client.get(f"{URL}/models/unknown").status_code == 404
    discover.assert_awaited_once_with("claude")
    start.assert_not_awaited()


def test_vendor_catalog_hides_sdk_errors_and_uninstalled_providers_cannot_create_bots(parts, monkeypatch):
    settings, start, _ = parts
    monkeypatch.setattr(AgentManager, "has_bot_provider", lambda _, name: name == "codex")
    monkeypatch.setattr(AgentManager, "bot_models", AsyncMock(side_effect=RuntimeError("secret SDK error")))
    with client_for(settings) as client:
        assert client.get("/api/config").json()["vendor_providers"] == ["codex"]
        failure = client.get(f"{URL}/models/codex")
        assert failure.status_code == 502
        assert "secret" not in failure.text
        assert client.get(f"{URL}/models/gemini").status_code == 503
        assert client.post(URL, json=form_for(settings) | {"provider": "gemini"}).status_code == 503
        assert client.get(URL).json() == {"bots": []}
    start.assert_not_awaited()


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_native_ask_is_not_a_vendor_permission(parts, provider):
    settings, start, _ = parts
    with client_for(settings) as client:
        refused = client.post(URL, json=form_for(settings) | {"provider": provider, "permission": "ask"})
        assert refused.status_code == 400
        assert client.get(URL).json() == {"bots": []}
    start.assert_not_awaited()


def test_create_stop_restart_and_delete_owned_vendor_bot(parts):
    settings, start, stop = parts
    with client_for(settings) as client:
        created = client.post(URL, json=form_for(settings))
        assert created.status_code == 200, created.text
        bot = created.json()["bot"]
        session_id = bot["id"]
        assert bot == {"id": session_id, "provider": "codex", "name": "Reviewer", "online": True}
        assert start.await_args.args[1:] == (
            "codex",
            "Reviewer",
            session_id,
            BotSpec(settings.roots[0].resolve(), "read", "chosen", "Review only.", gateway_id=GATEWAY_ID),
        )
        assert client.post(f"{URL}/{session_id}/stop").json()["bot"]["online"] is False
    with client_for(settings) as client:
        assert client.get(URL).json() == {"bots": [bot | {"online": False}]}
        start.assert_awaited_once()
        assert client.post(f"{URL}/{session_id}/restart").json()["bot"] == bot
        assert client.delete(f"{URL}/{session_id}").json() == {"deleted": True}
        assert client.post(f"{URL}/{session_id}/restart").status_code == 404
    assert start.await_count == 2 and stop.await_count == 3
    assert Roles(settings.directory).external_roles() == ()


def test_gemini_registers_and_restores_without_workspace_access(parts):
    settings, start, _ = parts
    with client_for(settings) as client:
        form = form_for(settings) | {"provider": "gemini"}
        del form["workspace"]
        assert client.post(URL, json=form | {"permission": "full"}).status_code == 400
        bot = client.post(URL, json=form).json()["bot"]
        assert bot["provider"] == "gemini"
        assert bot["online"]
    roles = Roles(settings.directory)
    saved = roles.external(bot["id"])
    assert saved is not None and saved.provider == "gemini"
    roles.remove_external(saved.session_id)
    missing = settings.roots[0] / "missing-workspace"
    roles.add_external(replace(saved, spec=replace(saved.spec, workspace=missing)))
    with client_for(settings) as client:
        assert client.get(URL).json() == {"bots": [bot]}
    assert start.await_count == 2


def test_app_restores_only_saved_running_bots(parts):
    settings, start, _ = parts
    with client_for(settings) as client:
        running = client.post(URL, json=form_for(settings)).json()["bot"]["id"]
        stopped = client.post(URL, json=form_for(settings)).json()["bot"]["id"]
        assert client.post(f"{URL}/{stopped}/stop").status_code == 200
    roles = Roles(settings.directory)
    assert roles.external(running).running is True
    assert roles.external(stopped).running is False
    old = "bot-" + "c" * 24
    roles.add_external(ExternalRole(old, "claude", "Old", BotSpec(settings.roots[0].resolve(), "read")))
    start.reset_mock()
    with client_for(settings) as client:
        assert {row["id"]: row["online"] for row in client.get(URL).json()["bots"]} == {
            running: True,
            stopped: False,
            old: False,
        }
    start.assert_awaited_once()
    assert start.await_args.args[3] == running
    with client_for(replace(settings, allow_full=False)) as client:
        assert not any(row["online"] for row in client.get(URL).json()["bots"])
    start.assert_awaited_once()


async def test_restore_rechecks_workspace_and_isolates_start_failures(parts):
    settings, start, _ = parts
    roles = Roles(settings.directory)
    root = settings.roots[0].resolve()
    out, failed, valid = ("bot-" + name * 24 for name in "abc")
    for bot, workspace in ((out, root.parent), (failed, root), (valid, root)):
        roles.add_external(ExternalRole(bot, "codex", "Reviewer", BotSpec(workspace, "read"), running=True))
    original = start.side_effect

    async def boot(manager, provider, title, session_id, spec):
        if session_id == failed:
            raise AgentError("unavailable")
        return await original(manager, provider, title, session_id, spec)

    start.side_effect = boot
    bots = VendorBots(Gateway(FakeBackend(), settings), roles)
    await bots.restore()
    assert [call.args[3] for call in start.await_args_list] == [failed, valid]
    assert {bot["id"] for bot in bots.list()["bots"] if bot["online"]} == {valid}
    assert roles.external(failed).running


def test_owned_vendor_chat_uses_direct_text_and_persists_its_transcript(parts, monkeypatch):
    monkeypatch.setattr(AgentManager, "avatar", lambda _, kind: f"data:image/svg+xml;base64,{kind}")
    settings, _, _ = parts
    backend = FakeBackend()
    with client_for(settings, backend) as client, client.websocket_connect("/api/events") as socket:
        assert socket.receive_json()["threads"] == []
        session_id = client.post(URL, json=form_for(settings)).json()["bot"]["id"]
        [offline] = client.get("/api/threads").json()["threads"]
        assert offline["id"] == session_id and offline["provider"] == "codex" and not offline["online"]
        assert offline["avatar"] == "data:image/svg+xml;base64,codex"
        client.portal.call(
            lambda: backend.add_peer(
                session_id, session_id, kind="external", direct=True, workspace=str(settings.roots[0])
            )
        )
        assert client.post(f"/api/threads/{session_id}/recheck").json()["thread"]["online"]
        sent = client.post(f"/api/threads/{session_id}/send", json={"text": "Review this"})
        assert sent.status_code == 200, sent.text
        assert backend.direct_sent == [True]
        assert not client.portal.call(backend.inbound, session_id, "wrong-handle", "not our bot").accepted
        group_reply = client.portal.call(lambda: backend.inbound(session_id, session_id, "Group reply", group="review"))
        assert group_reply.accepted and group_reply.disposition == "delivered"
        assert [item["text"] for item in client.get(f"/api/threads/{session_id}").json()["items"]] == ["Review this"]
        assert client.portal.call(backend.inbound, session_id, session_id, "Reviewed").accepted
        while (event := socket.receive_json())["type"] != "inbound":
            if event["type"] == "threads":
                assert all(row["id"] == session_id for row in event["threads"])
        assert event["id"] == session_id and event["text"] == "Reviewed"
        assert client.get(f"/api/daemons/{session_id}/log").status_code == 404
        assert client.post(f"{URL}/{session_id}/stop").status_code == 200
        thread = client.get(f"/api/threads/{session_id}").json()["thread"]
        assert not thread["online"] and thread["updated_at"] > 0
    with client_for(settings) as client:
        chat = client.get(f"/api/threads/{session_id}").json()
        assert chat["thread"]["updated_at"] == thread["updated_at"]
        assert [item["text"] for item in chat["items"]] == ["Review this", "Reviewed"]
        assert client.delete(f"{URL}/{session_id}").status_code == 200
        assert client.get(f"/api/threads/{session_id}").status_code == 404


def test_only_matching_online_owned_bots_with_group_support_can_be_added(parts, monkeypatch):
    settings, _, _ = parts
    backend = FakeBackend()
    monkeypatch.setattr(AgentManager, "supports_gateway_groups", lambda _, provider: provider == "codex")
    with client_for(settings, backend) as client:
        session_id = client.post(URL, json=form_for(settings)).json()["bot"]["id"]
        assert client.post("/api/groups", json={"name": "review", "members": [session_id]}).status_code == 409
        client.portal.call(lambda: backend.add_peer(session_id, "wrong-handle", kind="external", direct=True))
        assert client.post("/api/groups", json={"name": "review", "members": [session_id]}).status_code == 409
        client.portal.call(lambda: backend.add_peer(session_id, session_id, kind="external", direct=True))
        client.portal.call(lambda: backend.add_peer("other", "other", kind="external", direct=True))
        assert client.post("/api/groups", json={"name": "review", "members": [session_id, "other"]}).status_code == 400
        response = client.post("/api/groups", json={"name": "review", "members": [session_id]})
        assert response.status_code == 200, response.text
        assert response.json()["members"] == [GATEWAY_ID, session_id]
        assert client.post("/api/groups", json={"name": "team"}).status_code == 200
        invite = "/api/groups/team/members"
        read_headers = {"Authorization": "Bearer read-secret"}
        assert client.post(invite, json={"member": session_id}, headers=read_headers).status_code == 403
        assert client.post(invite, json={"member": session_id}).status_code == 200
        assert backend.invited == [("team", session_id)]
        assert client.get(f"/api/threads/{session_id}").json()["thread"]["group_eligible"]
        assert client.post(f"{URL}/{session_id}/stop").status_code == 200
        assert client.post(invite, json={"member": session_id}).status_code == 409
        assert client.delete(f"{invite}/{session_id}").status_code == 200
        assert client.delete(f"{URL}/{session_id}").status_code == 200
        assert client.post(invite, json={"member": session_id}).status_code == 400


def test_vendor_bot_requires_a_workspace(parts):
    settings, start, _ = parts
    form = form_for(settings)
    del form["workspace"]
    with client_for(settings) as client:
        response = client.post(URL, json=form)
        assert response.status_code == 400
        assert response.json()["error"]["message"] == "A bot needs a workspace"
        assert client.get(URL).json() == {"bots": []}
    start.assert_not_awaited()


def test_vendor_launch_policy_is_rechecked_and_cannot_claim_an_existing_id(parts, tmp_path):
    settings, start, stop = parts
    with client_for(settings) as client:
        assert client.post(URL, json=form_for(settings) | {"session_id": "existing"}).status_code == 400
        assert client.post(URL, json=form_for(settings) | {"workspace": str(tmp_path.parent)}).status_code == 403
        read_headers = {"Authorization": "Bearer read-secret"}
        assert client.post(URL, json=form_for(settings), headers=read_headers).status_code == 403
        start.assert_not_awaited()
        session_id = client.post(URL, json=form_for(settings)).json()["bot"]["id"]
        client.post(f"{URL}/{session_id}/stop")
    with client_for(replace(settings, allow_full=False)) as client:
        assert client.post(URL, json=form_for(settings)).status_code == 403
        assert client.post(f"{URL}/{session_id}/restart").status_code == 403
        assert client.get(URL).json()["bots"][0]["id"] == session_id
    start.assert_awaited_once()
    stop.assert_awaited_once()


def test_failed_launch_leaves_a_recoverable_offline_record(parts):
    settings, start, _ = parts
    start.side_effect = AgentError("runtime unavailable")
    with client_for(settings) as client:
        response = client.post(URL, json=form_for(settings))
        assert response.status_code == 502, response.text
        [bot] = client.get(URL).json()["bots"]
        assert bot["online"] is False
        assert response.json()["error"]["bot_id"] == bot["id"]
        assert client.post(f"{URL}/{bot['id']}/restart").status_code == 502
        assert client.get(URL).json()["bots"] == [bot]
        assert client.delete(f"{URL}/{bot['id']}").status_code == 200


async def test_cancelled_delete_finishes_teardown(parts):
    settings, _, stop = parts
    roles = Roles(settings.directory)
    bots = VendorBots(Gateway(FakeBackend(), settings), roles)
    session_id = (await bots.create(form_for(settings)))["bot"]["id"]
    begin, finish = asyncio.Event(), asyncio.Event()
    original_stop = stop.side_effect

    async def paused_stop(manager, target):
        assert Roles(settings.directory).external(target) is None
        begin.set()
        await finish.wait()
        return await original_stop(manager, target)

    stop.side_effect = paused_stop
    task = asyncio.create_task(bots.delete(session_id))
    await asyncio.wait_for(begin.wait(), timeout=2)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bots.gateway.agents.running() == {}
    assert bots.list() == {"bots": []}


def test_existing_native_id_and_read_only_writer_cannot_control_vendor_bots(parts):
    settings, start, stop = parts
    Roles(settings.directory).add("native")
    with client_for(settings) as client:
        session_id = client.post(URL, json=form_for(settings)).json()["bot"]["id"]
        reader = {"Authorization": "Bearer read-secret"}
        for operation in ("restart", "stop"):
            assert client.post(f"{URL}/native/{operation}").status_code == 404
            assert client.post(f"{URL}/{session_id}/{operation}", headers=reader).status_code == 403
        assert client.delete(f"{URL}/native").status_code == 404
        assert client.delete(f"{URL}/{session_id}", headers=reader).status_code == 403
    start.assert_awaited_once()
    stop.assert_not_awaited()
