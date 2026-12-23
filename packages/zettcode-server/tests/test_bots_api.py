"""HTTP endpoint tests for ``/bot-roles``, ``/bots``, and ``/bots/{bot_id}/tasks``."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from server_fakes import FakeClient
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.types import DaemonInfo
from zettcode.sdk.worktrees import WorktreeManager
from zettcode.server.app import create_app
from zettcode.server.settings import Settings
from zettcode.session_mode import BotRole


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


@asynccontextmanager
async def _serve_with_bots(
    repo: Path,
    tmp_path: Path,
    *,
    roles: tuple[BotRole, ...] = (),
) -> AsyncIterator[tuple[httpx.AsyncClient, BotCoordinator]]:
    client = FakeClient()
    client.bot_roles = roles
    counter = 0

    async def fake_spawn(workspace: Path, **kwargs):
        nonlocal counter
        counter += 1
        return DaemonInfo(
            session_id=f"daemon-{counter}",
            workspace=str(workspace),
            status="working",
            name=str(kwargs.get("name", "")),
            permission=str(kwargs.get("permission", "full")),
        )

    async def fake_stop(_sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        return "stopped"

    async def fake_dispatch(_daemon: str, _bot: str | None, _prompt: str) -> None:
        return None

    async def fake_notify(_bot, _text: str) -> None:
        return None

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        dispatch_prompt=fake_dispatch,
        notify_bot=fake_notify,
    )
    app = create_app(
        Settings(workspace=repo, token=None),
        client_factory=lambda: client,
        bot_coordinator=coordinator,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            yield http, coordinator


async def test_bot_roles_and_bots_crud_and_task_endpoints(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = BotRole(
        name="orchestrator",
        title="Orchestrator",
        description="Delegates tasks to git worktree daemons",
        system_prompt="Plan and dispatch.",
        default_worker_permission="full",
        default_max_concurrency=3,
    )

    async with _serve_with_bots(repo, tmp_path, roles=(orch,)) as (http, _coordinator):
        roles_resp = await http.get("/bot-roles")
        assert roles_resp.status_code == 200
        assert [r["name"] for r in roles_resp.json()["roles"]] == ["orchestrator"]

        # Create a Bot.
        created = await http.post(
            "/bots",
            json={
                "name": "Planner",
                "bot_id": "planner",
                "role": "orchestrator",
                "worker_permission": "full",
                "max_concurrency": 2,
            },
        )
        assert created.status_code == 201
        bot_body = created.json()
        assert bot_body["bot_id"] == "planner"
        assert bot_body["counts"]["total"] == 0

        # List & fetch & update.
        listed = await http.get("/bots")
        assert listed.status_code == 200
        assert [b["bot_id"] for b in listed.json()["bots"]] == ["planner"]

        patched = await http.patch("/bots/planner", json={"pinned": True, "max_concurrency": 1})
        assert patched.status_code == 200
        assert patched.json()["pinned"] is True
        assert patched.json()["max_concurrency"] == 1

        # Submit two tasks: concurrency=1 starts t1 and leaves t2 pending.
        t1 = await http.post(
            "/bots/planner/tasks",
            json={"task_id": "t1", "title": "Implement API", "prompt": "Add endpoints"},
        )
        assert t1.status_code == 201
        assert t1.json()["status"] == "running"

        t2 = await http.post(
            "/bots/planner/tasks",
            json={"task_id": "t2", "title": "Write docs", "prompt": "Document endpoints"},
        )
        assert t2.status_code == 201
        assert t2.json()["status"] == "pending"

        # Filter tasks by status.
        pending_only = await http.get("/bots/planner/tasks", params={"status": "pending"})
        assert pending_only.status_code == 200
        assert [t["task_id"] for t in pending_only.json()["tasks"]] == ["t2"]
        assert pending_only.json()["counts"]["running"] == 1
        assert pending_only.json()["counts"]["pending"] == 1

        # Inspect single task & cancel running t1 -> auto-starts t2.
        detail = await http.get("/bots/planner/tasks/t1")
        assert detail.status_code == 200
        assert detail.json()["branch"].startswith("bot/planner/t1-")

        cancelled = await http.post("/bots/planner/tasks/t1/cancel", json={"reason": "superseded"})
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        t2_after = await http.get("/bots/planner/tasks/t2")
        assert t2_after.status_code == 200
        assert t2_after.json()["status"] == "running"

        # Explicit null on non-nullable fields returns 422 (never 500); missing workspace dir returns 400.
        assert (await http.patch("/bots/planner", json={"name": None})).status_code == 422
        assert (await http.patch("/bots/planner", json={"workspace": None})).status_code == 422
        assert (
            await http.post("/bots", json={"name": "BadWS", "workspace": str(tmp_path / "missing-dir")})
        ).status_code == 400

        from zettcode.sdk.errors import WorktreeError

        async def fail_submit(*args, **kwargs):
            raise WorktreeError("Could not create worktree")

        with monkeypatch.context() as patch:
            patch.setattr(_coordinator, "submit_task", fail_submit)
            failure = await http.post("/bots/planner/tasks", json={"title": "Try worktree", "prompt": "Run"})
        assert failure.status_code == 409
        assert failure.json()["error"] == "worktree_error"

        # 404s for missing bot or task.
        assert (await http.get("/bots/unknown")).status_code == 404
        assert (await http.delete("/bots/unknown")).status_code == 404
        assert (await http.get("/bots/planner/tasks/unknown")).status_code == 404

        # Server Runner._received consumes active worker daemon replies without queueing raw turns.
        from zettcode.sdk.types import IncomingMessage
        from zettcode.server.runner import Runner

        def block_disk_worker_check(*args, **kwargs):
            raise AssertionError("Broker delivery must not scan the task ledger inline")

        monkeypatch.setattr(_coordinator, "is_active_worker", block_disk_worker_check)
        runner = Runner(Settings(workspace=repo, token=None), lambda: FakeClient(), bot_coordinator=_coordinator)
        await runner.start()
        try:
            running_t2 = _coordinator.get_task("planner", "t2")
            assert running_t2.daemon_session_id is not None
            receipt = runner.received(
                IncomingMessage(sender_id=running_t2.daemon_session_id, sender="worker", text="Docs written!")
            )
            assert receipt.accepted is True and receipt.disposition == "consumed"
            assert list(runner.waiting_entries()) == []
        finally:
            # Shutdown drains the in-flight worker response instead of cancelling it mid-transition.
            await runner.close()
        assert _coordinator.get_task("planner", "t2").status == "completed"

        # A partial teardown must remain discoverable so another DELETE can retry it.
        _coordinator.registry.mark_deleting("planner")
        listed = await http.get("/bots")
        assert [(row["bot_id"], row["deleting"]) for row in listed.json()["bots"]] == [("planner", True)]
        detail = await http.get("/bots/planner")
        assert detail.status_code == 200 and detail.json()["deleting"] is True
        deleted = await http.delete("/bots/planner", params={"cleanup_worktrees": True})
        assert deleted.status_code == 200
        assert (await http.get("/bots")).json()["bots"] == []


async def test_delete_session_endpoint_closes_slot_and_removes_disk_folder(tmp_path: Path):
    from httpx import ASGITransport, AsyncClient

    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.sdk import Client
    from zettcode.server import Settings, create_app

    repo = tmp_path / "repo"
    repo.mkdir()
    store = tmp_path / "store"
    cfg = ZettCodeConfig(
        workspace=repo,
        store=store,
        models=(ModelConfig(model="gpt-5", token="test-token"),),
        sessions_enabled=False,
        update_enabled=False,
        plugins_enabled=False,
    )
    app = create_app(Settings(workspace=repo, token=None), client_factory=lambda: Client(config=cfg))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            created = await http.post("/sessions", json={"title": "Disposable"})
            assert created.status_code == 201
            sid = created.json()["id"]
            # Ensure session folder exists on disk (rename created metadata.json).
            deleted = await http.delete(f"/sessions/{sid}")
            assert deleted.status_code == 200
            assert deleted.json() == {"deleted": True}

            # Deleting the same session again returns 404.
            missing = await http.delete(f"/sessions/{sid}")
            assert missing.status_code == 404

            # POST /sessions/{id}/mode updates mode and bot_id, and deleting a Bot-linked session unlinks BotRecord.
            bot_resp = await http.post("/bots", json={"name": "ModeBot", "workspace": str(repo)})
            assert bot_resp.status_code == 201
            bot_id = bot_resp.json()["bot_id"]

            sess2 = await http.post("/sessions", json={"title": "Linked"})
            assert sess2.status_code == 201
            sid2 = sess2.json()["id"]
            invalid = await http.post(f"/sessions/{sid2}/mode", json={"mode": "not/a-mode"})
            assert invalid.status_code == 400
            mode_resp = await http.post(f"/sessions/{sid2}/mode", json={"mode": "bot", "bot_id": bot_id})
            assert mode_resp.status_code == 200
            assert mode_resp.json()["mode"] == "bot"
            assert mode_resp.json()["bot_id"] == bot_id

            patch_bot = await http.patch(f"/bots/{bot_id}", json={"session_id": sid2})
            assert patch_bot.status_code == 200
            assert patch_bot.json()["session_id"] == sid2

            del_linked = await http.delete(f"/sessions/{sid2}")
            assert del_linked.status_code == 200
            bot_after = await http.get(f"/bots/{bot_id}")
            assert bot_after.status_code == 200
            assert bot_after.json()["session_id"] is None

            # Deleting an unsaved empty active session returns 404 without switching away from the active session.
            fresh = await http.post("/sessions", json={})
            assert fresh.status_code == 201
            fresh_id = fresh.json()["id"]
            assert (await http.delete(f"/sessions/{fresh_id}")).status_code == 404
            current_after = await http.get("/sessions/current")
            assert current_after.status_code == 200
            assert current_after.json()["id"] == fresh_id

            # P1 #1: PATCH /bots/{id} rejects binding an unrelated general session.
            gen = await http.post("/sessions", json={"title": "General only"})
            assert gen.status_code == 201
            gen_id = gen.json()["id"]
            bad_bind = await http.patch(f"/bots/{bot_id}", json={"session_id": gen_id})
            assert bad_bind.status_code == 400

    # P2 #11: Fresh Runner where `/bots` has NEVER been accessed still unbinds BotRecord on DELETE /sessions/{id}.
    from zettcode.sdk.bot_runner import BotCoordinator, reset_default_coordinator, set_default_coordinator
    from zettcode.sdk.bot_tasks import BotTaskStore
    from zettcode.sdk.bots import BotRegistry
    from zettcode.sdk.worktrees import WorktreeManager

    isolated_coord = BotCoordinator(
        registry=BotRegistry(tmp_path / "fresh_bots.json"),
        tasks=BotTaskStore(tmp_path / "fresh_tasks"),
        worktrees=WorktreeManager(tmp_path / "fresh_wt"),
    )
    set_default_coordinator(isolated_coord)
    try:
        app2 = create_app(Settings(workspace=repo, token=None), client_factory=lambda: Client(config=cfg))
        async with app2.router.lifespan_context(app2):
            async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as http2:
                s = await http2.post("/sessions", json={"title": "LazyUnbind"})
                assert s.status_code == 201
                sid_lazy = s.json()["id"]
                await http2.post(f"/sessions/{sid_lazy}/mode", json={"mode": "bot", "bot_id": "lazybot"})
                isolated_coord.create_bot("LazyBot", repo, bot_id="lazybot", session_id=sid_lazy)
                # Without any prior request to /bots, deletion still clears the persisted binding.
                resp = await http2.delete(f"/sessions/{sid_lazy}")
                assert resp.status_code == 200
                assert isolated_coord.get_bot("lazybot").session_id is None
    finally:
        reset_default_coordinator()


async def test_round8_server_commands_respect_session_mode(tmp_path: Path, monkeypatch):
    """Round 8 regression: GET /commands filters by session mode and POST /commands/{name} enforces mode."""
    from httpx import ASGITransport, AsyncClient

    from zettcode.bots.runtime import reset_default_coordinator, set_default_coordinator
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.sdk import Client
    from zettcode.sdk.bot_runner import BotCoordinator
    from zettcode.sdk.bot_tasks import BotTaskStore
    from zettcode.sdk.bots import BotRegistry
    from zettcode.sdk.worktrees import WorktreeManager
    from zettcode.server import Settings, create_app

    repo = tmp_path / "repo"
    repo.mkdir()
    store = tmp_path / "store"
    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "wt"),
    )
    fallback = BotCoordinator(registry=BotRegistry(tmp_path / "fallback-bots.json"))
    set_default_coordinator(fallback)
    try:
        cfg = ZettCodeConfig(
            workspace=repo,
            store=store,
            models=(ModelConfig(model="gpt-5", token="test-token"),),
            sessions_enabled=False,
            update_enabled=False,
            plugins_enabled=True,
            plugins_dir=tmp_path / "plugins",
        )
        app = create_app(
            Settings(workspace=repo, token=None),
            client_factory=lambda: Client(config=cfg),
            bot_coordinator=coordinator,
        )
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                # General session: /tasks and /cancel are hidden from GET /commands and rejected by POST /commands/*.
                gen_cmds = await http.get("/commands")
                assert gen_cmds.status_code == 200
                gen_names = {c["name"] for c in gen_cmds.json()["commands"]}
                assert "/bot" in gen_names
                assert "/tasks" not in gen_names
                assert "/cancel" not in gen_names

                blocked_tasks = await http.post("/commands/tasks", json={"argument": ""})
                assert blocked_tasks.status_code == 400
                blocked_cancel = await http.post("/commands/cancel", json={"argument": "t-1"})
                assert blocked_cancel.status_code == 400

                # Bot session: /tasks and /cancel appear and execute using the session's bot_id automatically.
                created_bot = await http.post("/commands/bot", json={"argument": "new SrvBot --id srvbot"})
                assert created_bot.status_code == 200
                assert "Created Bot" in created_bot.json()["message"]
                bot_id = "srvbot"
                assert (await http.get(f"/bots/{bot_id}")).status_code == 200
                assert fallback.list_bots() == []

                def contended(*args, **kwargs):
                    raise OSError("Bot registry lock timed out")

                with monkeypatch.context() as patch:
                    patch.setattr(coordinator, "create_bot", contended)
                    timed_out = await http.post("/commands/bot", json={"argument": "new Waiting"})
                assert timed_out.status_code == 200
                assert timed_out.json()["notification"] == "Bot registry lock timed out"

                task = coordinator.tasks.enqueue(bot_id, "Keep pending", "Run", task_id="t-1")
                for arg in (f"tasks {bot_id}", f"cancel {bot_id} t-1", f"dispatch --bot-id {bot_id} Try :: Run"):
                    blocked = await http.post("/commands/bot", json={"argument": arg})
                    assert blocked.json()["notification"].endswith("is only available in bot sessions.")
                assert coordinator.get_task(bot_id, task.task_id).status == "pending"

                bot_sess = await http.post("/sessions", json={"mode": "bot", "bot_id": bot_id})
                assert bot_sess.status_code == 201
                bot_sid = bot_sess.json()["id"]

                bot_cmds = await http.get("/commands", params={"session_id": bot_sid})
                assert bot_cmds.status_code == 200
                bot_names = {c["name"] for c in bot_cmds.json()["commands"]}
                assert {"/bot", "/tasks", "/cancel"} <= bot_names

                ok_tasks = await http.post("/commands/tasks", json={"argument": "", "session_id": bot_sid})
                assert ok_tasks.status_code == 200
                assert "SrvBot" in (ok_tasks.json().get("message") or "")

                # Round 9 #1: Unopened persisted Bot & General sessions resolve their own persisted mode in GET /commands.
                from zett_agent.messages import UserMessage

                from zettcode.engine.storage.store import SessionPersistenceMixin

                disk_store = SessionPersistenceMixin(workspace=repo, root=store)
                await disk_store.append("unopened-bot", "r1", UserMessage(content="bot hi"))
                disk_store.set_mode("unopened-bot", "bot", bot_id=bot_id)
                await disk_store.append("unopened-gen", "r1", UserMessage(content="gen hi"))

                # Current primary slot is `bot_sid` (bot mode); querying unopened general session MUST hide Bot commands.
                unopened_gen_cmds = await http.get("/commands", params={"session_id": "unopened-gen"})
                assert unopened_gen_cmds.status_code == 200
                unopened_gen_names = {c["name"] for c in unopened_gen_cmds.json()["commands"]}
                assert "/tasks" not in unopened_gen_names
                assert "/cancel" not in unopened_gen_names

                # Switch primary back to a general session; querying unopened Bot session MUST expose Bot commands.
                gen2 = await http.post("/sessions", json={"title": "BackToGen"})
                assert gen2.status_code == 201
                unopened_bot_cmds = await http.get("/commands", params={"session_id": "unopened-bot"})
                assert unopened_bot_cmds.status_code == 200
                unopened_bot_names = {c["name"] for c in unopened_bot_cmds.json()["commands"]}
                assert {"/bot", "/tasks", "/cancel"} <= unopened_bot_names

                # Cancelling a delete request must not release its reservation on slot switches.
                import pytest

                del_sess = await http.post("/sessions", json={"title": "CancelDelete"})
                assert del_sess.status_code == 201
                del_sid = del_sess.json()["id"]
                await http.post(f"/sessions/{del_sid}/mode", json={"mode": "bot", "bot_id": bot_id})
                coordinator.update_bot(bot_id, session_id=del_sid)
                runner = app.state.runner
                runner.record_session_settings(del_sid, model="gpt-5")

                from threading import Event

                loop = asyncio.get_running_loop()
                orig_delete = runner.client._agent.delete_session
                gate = Event()
                started = asyncio.Event()

                def slow_delete(target_id: str, **kwargs: object) -> bool:
                    loop.call_soon_threadsafe(started.set)
                    assert gate.wait(10), "Timed out waiting to finish the disk delete"
                    return orig_delete(target_id, **kwargs)

                monkeypatch.setattr(runner.client._agent, "delete_session", slow_delete)
                del_task = asyncio.create_task(runner.delete_session(del_sid))
                await asyncio.wait_for(started.wait(), 2.0)
                del_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await del_task
                from zettcode.sdk.types import IncomingMessage

                switching = asyncio.Event()

                async def new_with_message() -> str:
                    switching.set()
                    new = await runner.new_session()
                    assert runner.received(IncomingMessage("peer", "test peer", "Keep this message")).accepted
                    return new.id

                switch = asyncio.create_task(new_with_message())
                try:
                    await asyncio.wait_for(switching.wait(), 5)
                    assert not switch.done()
                finally:
                    gate.set()
                new_id = await asyncio.wait_for(switch, 5)
                assert [(sid, waiting.message.text) for sid, waiting in runner.waiting_entries()] == [
                    (new_id, "Keep this message")
                ]
                assert del_sid not in runner._session_settings
                assert coordinator.get_bot(bot_id).session_id is None

                # Round 10 #4: POST /bots/{id}/tasks/{id}/cancel returns 200 + warning when worktree cleanup fails.
                from zettcode.sdk.bot_runner import TaskCancelWorktreeError

                wt_task = coordinator.tasks.enqueue(bot_id, "WarnCancel", "Run", task_id="twarn")
                cancelled_task = coordinator.tasks.mark_cancelled(bot_id, wt_task.task_id, reason="user")
                assert cancelled_task is not None

                async def raise_wt_cancel(*_a: object, **_kw: object) -> object:
                    raise TaskCancelWorktreeError(cancelled_task, OSError("worktree locked"))

                orig_cancel = coordinator.cancel_task
                coordinator.cancel_task = raise_wt_cancel  # type: ignore[method-assign]
                try:
                    warn_resp = await http.post(
                        f"/bots/{bot_id}/tasks/{wt_task.task_id}/cancel",
                        json={"cleanup_worktree": True},
                    )
                    assert warn_resp.status_code == 200
                    body = warn_resp.json()
                    assert body["status"] == "cancelled"
                    assert body["warning"] and "worktree locked" in body["warning"]
                finally:
                    coordinator.cancel_task = orig_cancel  # type: ignore[method-assign]
    finally:
        reset_default_coordinator()
        await coordinator.aclose()


async def test_bot_binding_and_move_use_target_workspace_store(tmp_path: Path, monkeypatch):
    from zett_agent.messages import UserMessage

    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.sdk import Client

    local = tmp_path / "local"
    remote = tmp_path / "remote"
    destination = tmp_path / "destination"
    for workspace in (local, remote, destination):
        workspace.mkdir()
    local_config = ZettCodeConfig(
        workspace=local,
        store=tmp_path / "local-store",
        models=(ModelConfig(model="gpt-5", token="test-token"),),
        sessions_enabled=False,
        plugins_enabled=False,
        update_enabled=False,
    )
    remote_store = tmp_path / "remote-store"
    config = ZettCodeConfig(workspace=remote, store=remote_store, models=())
    monkeypatch.setattr("zettcode.config.load_config", lambda *args, **kwargs: config)
    storage = SessionPersistenceMixin(workspace=remote, root=remote_store)
    await storage.append("remote-session", "r1", UserMessage(content="Existing conversation"))
    storage.set_mode("remote-session", "bot", bot_id="remote-bot")
    coordinator = BotCoordinator(registry=BotRegistry(tmp_path / "bots.json"), tasks=BotTaskStore(tmp_path / "tasks"))
    app = create_app(
        Settings(workspace=local, token=None),
        client_factory=lambda: Client(config=local_config),
        bot_coordinator=coordinator,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            created = await http.post(
                "/bots",
                json={
                    "name": "Remote",
                    "bot_id": "remote-bot",
                    "workspace": str(remote),
                    "session_id": "remote-session",
                },
            )
            assert created.status_code == 201, created.text
            updated = await http.patch("/bots/remote-bot", json={"workspace": str(destination)})
            assert updated.status_code == 200, updated.text
            assert updated.json()["session_id"] is None
    assert storage.session_mode("remote-session") == "general"
    assert storage.session_bot_id("remote-session") is None
