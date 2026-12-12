"""Only daemon roles explicitly created by this gateway have private chats."""

from __future__ import annotations

import errno
import json
import os

import pytest
from starlette.testclient import TestClient

from gateway_fakes import FakeBackend
from zettcode.gateway import roles as roles_module
from zettcode.gateway.agents import ROSTER_FILE, AgentManager, BotSpec
from zettcode.gateway.app import create_app
from zettcode.gateway.roles import ROLE_FILE, ExternalRole, Roles
from zettcode.gateway.settings import Settings
from zettcode.sdk.errors import DaemonStartError

HEADERS = {"authorization": "Bearer secret"}


@pytest.fixture
def setup(tmp_path):
    backend = FakeBackend()
    backend.add_daemon("legacy", str(tmp_path), name="old reviewer", system_prompt="An existing role-like daemon")
    backend.add_peer("terminal", "terminal", workspace=str(tmp_path))
    backend.add_peer("external:old", "bot", kind="external")
    settings = Settings(token="secret", roots=(tmp_path,), directory=tmp_path / "gateway")
    return settings, backend, {"workspace": str(tmp_path), "name": " Reviewer ", "system_prompt": " Review changes. "}


def open_app(settings, backend):
    return TestClient(create_app(settings, backend), headers=HEADERS)


@pytest.mark.parametrize(
    "changes, error",
    [
        ({"name": None}, "name"),
        ({"name": "   "}, "name"),
        ({"name": "\x00"}, "name"),
        ({"system_prompt": 123}, "system prompt"),
        ({"system_prompt": False}, "system prompt"),
        ({"system_prompt": []}, "system prompt"),
        ({"system_prompt": {}}, "system prompt"),
        ({"resume": "legacy"}, "new session"),
    ],
)
def test_new_role_requires_a_name_and_rejects_a_non_text_prompt_or_existing_session(setup, changes, error):
    settings, backend, form = setup
    with open_app(settings, backend) as client:
        refused = client.post("/api/daemons", json=form | changes)
        assert refused.status_code == 400 and error in refused.json()["error"]["message"].lower()
        assert client.get("/api/threads").json()["threads"] == []
    assert backend.spawned == []
    assert not (settings.directory / ROLE_FILE).exists()


@pytest.mark.parametrize("prompt", [{}, {"system_prompt": None}, {"system_prompt": ""}, {"system_prompt": " \n\t "}])
def test_role_can_be_created_without_extra_instructions(setup, prompt):
    settings, backend, form = setup
    del form["system_prompt"]
    with open_app(settings, backend) as client:
        created = client.post("/api/daemons", json=form | prompt)
        assert created.status_code == 200, created.text
        session_id = created.json()["thread"]["id"]
        assert session_id in Roles(settings.directory)
        assert backend.daemon_list[session_id].system_prompt is None
        assert backend.spawned[-1]["system_prompt"] is None
    assert not backend.sent


def test_a_failed_daemon_start_does_not_register_a_role(setup):
    settings, backend, form = setup
    backend.fail_spawn = DaemonStartError("failed")
    with open_app(settings, backend) as client:
        assert client.post("/api/daemons", json=form).status_code == 502
        assert client.get("/api/threads").json()["threads"] == []
    assert not (settings.directory / ROLE_FILE).exists()


@pytest.mark.parametrize("permission", [None, "ask"])
def test_role_keeps_its_session_prompt_and_shell_level_across_stop_and_restart(setup, permission):
    settings, backend, form = setup
    if permission is not None:
        form["permission"] = permission
    expected_permission = permission or "safe"
    with open_app(settings, backend) as client:
        config = client.get("/api/config").json()
        assert config["allow_full"] is False and "ask" in config["permissions"]
        response = client.post("/api/daemons", json=form | {"message": "First review"})
        assert response.status_code == 200, response.text
        thread = response.json()["thread"]
        session_id = thread["id"]
        assert (thread["name"], thread["kind"]) == ("Reviewer", "daemon")
        assert thread["permission"] == backend.spawned[-1]["permission"] == expected_permission
        assert response.json()["first"]["ok"] is True
        assert backend.daemon_list[session_id].system_prompt == "Review changes."
        assert [entry["id"] for entry in client.get("/api/threads").json()["threads"]] == [session_id]
        assert client.delete(f"/api/daemons/{session_id}").status_code == 409
        assert session_id in Roles(settings.directory)
        assert client.post(f"/api/daemons/{session_id}/stop").status_code == 200

    with open_app(settings, backend) as client:
        (stopped,) = client.get("/api/threads").json()["threads"]
        assert stopped["id"] == session_id and not stopped["online"]
        assert client.get(f"/api/threads/{session_id}?all=1").status_code == 200
        assert stopped["permission"] == expected_permission
        restarted = client.post(f"/api/daemons/{session_id}/restart", json={"permission": "deny"})
        assert restarted.status_code == 200, restarted.text
        assert restarted.json()["thread"]["id"] == session_id
        assert restarted.json()["thread"]["permission"] == backend.spawned[-1]["permission"] == expected_permission
        assert backend.spawned[-1]["resume"] == session_id
        assert backend.spawned[-1]["system_prompt"] == "Review changes."
        assert client.post(f"/api/daemons/{session_id}/stop").status_code == 200
        deleted = client.delete(f"/api/daemons/{session_id}")
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True, "result": "its record and its conversation were removed"}
        assert client.get(f"/api/threads/{session_id}").status_code == 404

    # Even the reappearance of that ID in the daemon registry no longer makes it a role.
    backend.add_daemon(session_id, form["workspace"], name="Reviewer")
    with open_app(settings, backend) as client:
        assert client.get("/api/threads").json()["threads"] == []
        assert client.get(f"/api/threads/{session_id}").status_code == 404
        assert session_id not in Roles(settings.directory)


def test_unowned_sessions_are_not_private_but_groups_and_graph_still_see_them(setup):
    settings, backend, _ = setup
    ids = ["legacy", "terminal", "external:old"]
    backend.graph_data["sessions"] = [{"id": session_id} for session_id in ids]
    backend.graph_data["groups"] = [{"name": "review", "members": [*ids, backend.gateway_id]}]
    with open_app(settings, backend) as client:
        assert client.get("/api/threads").json()["threads"] == []
        assert client.get("/api/graph").json() == backend.graph_data
        assert client.post("/api/groups/review/send", json={"text": "all members"}).status_code == 200
        for session_id in ids:
            for method, path in (
                ("GET", f"/api/threads/{session_id}?all=1"),
                ("GET", f"/api/threads/{session_id}/pictures/test"),
                ("POST", f"/api/threads/{session_id}/send"),
                ("POST", f"/api/threads/{session_id}/read"),
                ("POST", f"/api/threads/{session_id}/recheck"),
                ("PATCH", f"/api/threads/{session_id}/profile"),
                ("GET", f"/api/daemons/{session_id}/log"),
                ("POST", f"/api/daemons/{session_id}/stop"),
                ("POST", f"/api/daemons/{session_id}/restart"),
                ("DELETE", f"/api/daemons/{session_id}"),
            ):
                result = client.request(method, path, json={"text": "private", "name": "overwrite"})
                assert result.status_code == 404 and result.json()["error"]["code"] == "not_found", path
    assert not (backend.sent or backend.stopped or backend.spawned or backend.deleted)
    assert backend.group_sent == [("review", "all members")]


def test_socket_only_shows_role_lists_and_private_events_but_keeps_broker_traffic(setup):
    settings, backend, form = setup
    with open_app(settings, backend) as client, client.websocket_connect("/api/events") as socket:
        first = socket.receive_json()
        assert first["type"] == "threads" and first["threads"] == []
        role_id = client.post("/api/daemons", json=form).json()["thread"]["id"]
        gateway = client.app.state.gateway
        message = {"from": "external:old", "to": "terminal", "group": "review", "text": "group traffic"}

        def emit():
            for session_id in ("legacy", "terminal", "external:old", role_id):
                for kind in ("thread", "inbound"):
                    gateway._publish({"type": kind, "id": session_id})
                backend.stream(session_id, "begin")
                backend.stream(session_id, "text", text=f"private {session_id}")
            backend.traffic({"kind": "graph"})
            backend.traffic({"kind": "message", "message": message})

        client.portal.call(emit)
        kinds = []
        while True:
            event = socket.receive_json()
            kinds.append(event["type"])
            if event["type"] == "threads":
                assert [row["id"] for row in event["threads"]] == [role_id]
            elif event["type"] in ("thread", "inbound", "stream"):
                assert event["id"] == role_id
            elif event["type"] == "traffic":
                assert event["message"] == message
                break
        assert {"threads", "thread", "inbound", "stream", "graph", "traffic"} <= set(kinds)


def test_product_does_not_restore_or_keep_legacy_agents(setup, monkeypatch):
    settings, backend, _ = setup
    settings.directory.mkdir()
    path = settings.directory / ROSTER_FILE
    roster = '{"external:old":{"kind":"echo","title":"Legacy"}}'
    path.write_text(roster, encoding="utf-8")
    calls = []

    async def restore(self):
        calls.append(self)
        return []

    monkeypatch.setattr(AgentManager, "restore", restore)
    with open_app(settings, backend) as client:
        assert client.app.state.gateway._keeper is None
        assert client.get("/api/threads").json()["threads"] == []
    assert calls == []
    assert path.read_text(encoding="utf-8") == roster


@pytest.mark.parametrize("stop_fails", [False, True])
def test_role_save_failure_force_stops_only_the_new_daemon(setup, monkeypatch, stop_fails):
    settings, backend, form = setup
    attempted = []
    stop = backend.stop

    async def tracked_stop(session_id, *, force=False):
        attempted.append((session_id, force))
        if stop_fails:
            raise OSError("unable to signal daemon")
        return await stop(session_id, force=force)

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(backend, "stop", tracked_stop)
    monkeypatch.setattr(roles_module, "write_json", fail_write)
    with open_app(settings, backend) as client:
        failed = client.post("/api/daemons", json=form | {"message": "do not send"})
        assert failed.status_code == 500
        assert client.get("/api/threads").json()["threads"] == []
    (session_id,) = backend.daemon_list.keys() - {"legacy"}
    error = failed.json()["error"]
    assert session_id in error["message"] and "roles.json" in error["message"]
    assert attempted == [(session_id, True)] and not (backend.deleted or backend.sent)
    assert not (settings.directory / ROLE_FILE).exists()
    if stop_fails:
        assert error["code"] == "role_cleanup_failed"
        assert f"zettcode daemon stop {session_id} --force" in error["message"]
    else:
        assert error["code"] == "role_save_failed" and backend.daemon_list[session_id].status == "dead"
        assert f"zettcode daemon kill {session_id}`" in error["message"]


def test_role_discard_failure_reports_success_with_warning_and_revokes_access(setup, monkeypatch):
    settings, backend, form = setup

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    with open_app(settings, backend) as client:
        session_id = client.post("/api/daemons", json=form).json()["thread"]["id"]
        assert client.post(f"/api/daemons/{session_id}/stop").status_code == 200
        monkeypatch.setattr(roles_module, "write_json", fail_write)
        deleted = client.delete(f"/api/daemons/{session_id}")
        assert deleted.status_code == 200 and backend.deleted == [session_id]
        assert deleted.json()["deleted"] is True
        assert session_id in deleted.json()["warning"] and "roles.json" in deleted.json()["warning"]
        assert session_id in Roles(settings.directory), "the failed write did not change the disk"
        backend.add_daemon(session_id, form["workspace"])
        client.portal.call(client.app.state.gateway.refresh)
        assert client.get("/api/threads").json()["threads"] == []
        assert client.get(f"/api/threads/{session_id}").status_code == 404
        assert client.delete(f"/api/daemons/{session_id}").status_code == 404


@pytest.mark.parametrize("discard_fails", [False, True])
def test_delete_owned_id_with_no_daemon_only_forgets_ownership(setup, monkeypatch, discard_fails):
    settings, backend, form = setup

    async def refuse_any_delete(session_id):
        pytest.fail(f"No daemon record remains, so do not ask the backend to delete {session_id}")

    monkeypatch.setattr(backend, "delete", refuse_any_delete)
    with open_app(settings, backend) as client:
        session_id = client.post("/api/daemons", json=form).json()["thread"]["id"]
        gateway = client.app.state.gateway

        async def lose_daemon_record():
            backend.daemon_list.pop(session_id)
            await gateway.refresh()

        client.portal.call(lose_daemon_record)
        assert session_id in backend.peer_list, "a non-daemon peer with that ID still exists"
        assert client.get(f"/api/threads/{session_id}").status_code == 404
        if discard_fails:

            def fail_write(*args, **kwargs):
                raise OSError("disk full")

            monkeypatch.setattr(roles_module, "write_json", fail_write)
        deleted = client.delete(f"/api/daemons/{session_id}")
        assert deleted.status_code == 200
        answer = deleted.json()
        assert answer["deleted"] is False
        assert answer["result"] == "No daemon record remains; the bot was forgotten without deleting a session"
        if discard_fails:
            assert session_id in answer["warning"] and "roles.json" in answer["warning"]
        else:
            assert "warning" not in answer
        assert (session_id in Roles(settings.directory)) is discard_fails
        assert session_id in backend.peer_list and not (backend.deleted or backend.stopped)
        assert client.delete(f"/api/daemons/{session_id}").status_code == 404


def test_registry_updates_preserve_own_changes_without_overwriting_live_hand_edits(tmp_path):
    roles = Roles(tmp_path)
    roles.add("first")
    roles.add("second")
    roles.discard("first")
    path = tmp_path / ROLE_FILE
    assert path.read_text(encoding="utf-8") == '["second"]'
    path.write_text('["edited"]', encoding="utf-8")
    with pytest.raises(OSError, match="changed"):
        roles.add("third")
    assert path.read_text(encoding="utf-8") == '["edited"]'
    assert "third" not in roles and "edited" not in roles


def test_external_role_round_trips_without_claiming_a_daemon_or_using_the_legacy_roster(setup):
    settings, backend, form = setup
    roles = Roles(settings.directory)
    roles.add("legacy")
    session_id = "bot-" + "a" * 24
    spec = BotSpec(settings.roots[0], "read", model="chosen-model", system_prompt="Review only.")
    role = ExternalRole(session_id, "codex", "Reviewer", spec)
    roles.add_external(role)
    with pytest.raises(OSError, match="already registered"):
        roles.add(session_id)
    backend.add_daemon(session_id, form["workspace"], name="unrelated daemon")

    restored = Roles(settings.directory)
    assert restored.is_native("legacy") and not restored.is_native(session_id)
    assert restored.external_roles() == (role,)
    assert not (settings.directory / ROSTER_FILE).exists()
    with open_app(settings, backend) as client:
        assert [thread["id"] for thread in client.get("/api/threads").json()["threads"]] == ["legacy"]
        assert client.get(f"/api/threads/{session_id}").status_code == 404
        assert client.delete(f"/api/daemons/{session_id}").status_code == 404
    with pytest.raises(OSError, match="external bots must be removed with remove_external"):
        restored.discard(session_id)
    assert restored.external(session_id) == role
    restored.remove_external(session_id)
    assert (settings.directory / ROLE_FILE).read_text(encoding="utf-8") == '["legacy"]'


@pytest.mark.parametrize("bad", [{"permission": []}, {"workspace": "relative"}, {"provider": "legacy"}, {}])
def test_invalid_external_records_fail_closed_without_rewriting_ownership(tmp_path, bad):
    role = ExternalRole("bot-" + "b" * 24, "claude", "Reviewer", BotSpec(tmp_path, "read"))
    # With no overrides the second record duplicates the first one's ID.
    records = ["native", role.to_record(), role.to_record() | bad]
    path = tmp_path / ROLE_FILE
    path.write_text(json.dumps(records), encoding="utf-8")
    roles = Roles(tmp_path)
    assert not roles.is_native("native") and roles.external_roles() == ()
    with pytest.raises(OSError, match="unreadable or invalid"):
        roles.add("new")
    assert json.loads(path.read_text(encoding="utf-8")) == records


def test_invalid_external_role_is_not_written(tmp_path):
    roles = Roles(tmp_path)
    roles.add("native")
    role = ExternalRole("bot-" + "d" * 24, "codex", "Reviewer", BotSpec(tmp_path, "read", model=" "))
    with pytest.raises(ValueError, match="invalid external bot record"):
        roles.add_external(role)
    assert roles.external(role.session_id) is None
    assert (tmp_path / ROLE_FILE).read_text(encoding="utf-8") == '["native"]'


def test_failed_external_role_removal_does_not_change_ownership(tmp_path, monkeypatch):
    role = ExternalRole("bot-" + "c" * 24, "codex", "Reviewer", BotSpec(tmp_path, "read"))
    roles = Roles(tmp_path)
    roles.add_external(role)

    def fail_write(*args, **kwargs):
        raise OSError("not writable")

    monkeypatch.setattr(roles_module, "write_json", fail_write)
    with pytest.raises(OSError, match="not writable"):
        roles.remove_external(role.session_id)
    assert roles.external(role.session_id) == Roles(tmp_path).external(role.session_id) == role


@pytest.mark.parametrize("contents", [b"", b" \n", None])
def test_empty_or_missing_registry_can_accept_a_new_role(setup, contents):
    settings, backend, form = setup
    path = settings.directory / ROLE_FILE
    if contents is not None:
        settings.directory.mkdir()
        path.write_bytes(contents)
    with open_app(settings, backend) as client:
        assert client.get("/api/threads").json()["threads"] == []
        created = client.post("/api/daemons", json=form)
        assert created.status_code == 200, created.text
        assert created.json()["thread"]["id"] in Roles(settings.directory)


def test_damaged_role_registry_neither_grants_access_nor_starts_a_daemon(setup):
    settings, backend, form = setup
    settings.directory.mkdir()
    path = settings.directory / ROLE_FILE
    path.write_bytes(b'{"legacy":')
    with open_app(settings, backend) as client:
        assert client.get("/api/threads").json()["threads"] == []
        assert client.get("/api/threads/legacy").status_code == 404
        invalid = client.post("/api/daemons", json=form | {"system_prompt": 123})
        assert invalid.status_code == 400 and "A system prompt is text" in invalid.json()["error"]["message"]
        failed = client.post("/api/daemons", json=form | {"system_prompt": ""})
        assert failed.status_code == 500
        error = failed.json()["error"]
        assert error["code"] == "role_save_failed"
        assert "roles.json was unreadable or invalid" in error["message"]
        assert "No bot was started" in error["message"]
    assert not (backend.spawned or backend.stopped or backend.deleted)
    assert path.read_bytes() == b'{"legacy":'


def test_registry_read_error_reports_a_reason_without_the_path(setup, monkeypatch):
    settings, backend, form = setup
    path = settings.directory / ROLE_FILE

    def unreadable(_):
        raise PermissionError(errno.EACCES, "raw detail", str(path))

    with open_app(settings, backend) as client:
        monkeypatch.setattr(Roles, "_read", unreadable)
        failed = client.post("/api/daemons", json=form)
        assert failed.status_code == 500
        error = failed.json()["error"]
        assert error["code"] == "role_save_failed"
        assert f"roles.json could not be read: {os.strerror(errno.EACCES)}" in error["message"]
        assert "No bot was started" in error["message"]
        assert str(path) not in error["message"] and "raw detail" not in error["message"]
    assert not (backend.spawned or backend.stopped or backend.deleted)


def test_registry_edit_during_spawn_rolls_back_without_overwriting_the_edit(setup, monkeypatch):
    settings, backend, form = setup
    path = settings.directory / ROLE_FILE
    original_spawn = backend.spawn

    async def edit_during_spawn(*args, **kwargs):
        daemon = await original_spawn(*args, **kwargs)
        path.write_bytes(b"[]")
        return daemon

    monkeypatch.setattr(backend, "spawn", edit_during_spawn)
    with open_app(settings, backend) as client:
        failed = client.post("/api/daemons", json=form | {"message": "do not send"})
        assert failed.status_code == 500 and failed.json()["error"]["code"] == "role_save_failed"
        assert client.get("/api/threads").json()["threads"] == []
    (session_id,) = backend.daemon_list.keys() - {"legacy"}
    assert backend.stopped == [session_id] and not (backend.deleted or backend.sent)
    assert path.read_bytes() == b"[]"
