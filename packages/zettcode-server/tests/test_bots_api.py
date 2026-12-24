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
from zettcode.sdk.types import DaemonInfo, IncomingMessage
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
) -> AsyncIterator[tuple[httpx.AsyncClient, BotCoordinator, FakeClient, list[str], object]]:
    client = FakeClient()
    client.bot_roles = roles
    counter = 0
    stopped: list[str] = []

    async def fake_spawn(workspace: Path, **kwargs):
        nonlocal counter
        counter += 1
        return DaemonInfo(
            session_id=f"daemon-{counter}",
            workspace=str(workspace),
            status="working",
            name=str(kwargs.get("name", "")),
            permission=str(kwargs.get("permission", "full")),
            parent_session_id=kwargs.get("parent_session_id"),
        )

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(session_id)
        return "stopped"

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [],
        bot_client=lambda bot: client if bot.session_id and bot.session_id == client.session.id else None,
    )
    app = create_app(
        Settings(workspace=repo, token=None),
        client_factory=lambda: client,
        bot_coordinator=coordinator,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            yield http, coordinator, client, stopped, app


async def test_bot_roles_bots_crud_and_task_lifecycle(tmp_path: Path):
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

    async with _serve_with_bots(repo, tmp_path, roles=(orch,)) as (http, coordinator, client, stopped, app):
        roles_resp = await http.get("/bot-roles")
        assert roles_resp.status_code == 200
        assert [r["name"] for r in roles_resp.json()["roles"]] == ["orchestrator"]

        # Create a Bot, then the Bot-mode conversation that hosts its dispatch.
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
        assert bot_body["counts"] == {"running": 0, "completed": 0, "failed": 0, "cancelled": 0, "total": 0}
        assert "pending" not in bot_body["counts"]

        session = await http.post("/sessions", json={"mode": "bot", "bot_id": "planner"})
        assert session.status_code == 201
        sid = session.json()["id"]
        bound = await http.patch("/bots/planner", json={"session_id": sid})
        assert bound.status_code == 200 and bound.json()["session_id"] == sid

        # List & fetch & update.
        listed = await http.get("/bots")
        assert listed.status_code == 200
        assert [b["bot_id"] for b in listed.json()["bots"]] == ["planner"]
        assert (await http.get("/bots/planner")).json()["counts"]["total"] == 0

        patched = await http.patch("/bots/planner", json={"pinned": True, "max_concurrency": 1})
        assert patched.status_code == 200
        assert patched.json()["pinned"] is True
        assert patched.json()["max_concurrency"] == 1
        # Explicit null on non-nullable fields is a validation error, a missing workspace is refused, and unknown
        # Bots and tasks are 404s on every route that names one.
        assert (await http.patch("/bots/planner", json={"name": None})).status_code == 422
        assert (await http.patch("/bots/planner", json={"workspace": None})).status_code == 422
        assert (
            await http.post("/bots", json={"name": "BadWS", "workspace": str(tmp_path / "missing-dir")})
        ).status_code == 400
        assert (await http.get("/bots/unknown")).status_code == 404
        assert (await http.delete("/bots/unknown")).status_code == 404
        assert (await http.get("/bots/planner/tasks/unknown")).status_code == 404
        assert (await http.patch("/bots/planner/tasks/unknown", json={"note": "x"})).status_code == 404
        assert (await http.delete("/bots/planner/tasks/unknown")).status_code == 404
        assert (await http.post("/bots/planner/tasks/unknown/cancel")).status_code == 404

        # Dispatch: the coordinator creates the worktree, the worker daemon, and the record, then sends the brief
        # from the Bot's own hosted session as a direct prompt.
        t1 = await http.post(
            "/bots/planner/tasks",
            json={
                "title": "Implement API",
                "prompt": "Add endpoints",
                "branch": "feat/api",
                "base_ref": "main",
                "permission": "safe",
                "model": "gpt-5",
                "effort": "high",
            },
        )
        assert t1.status_code == 201, t1.text
        task1 = t1.json()
        assert task1["status"] == "running" and task1["note"] == ""
        assert task1["title"] == "Implement API" and task1["prompt"] == "Add endpoints"
        assert task1["branch"] == "feat/api" and task1["base_ref"] == "main"
        assert task1["permission"] == "safe" and task1["model"] == "gpt-5" and task1["effort"] == "high"
        assert task1["daemon_session_id"] == "daemon-1"
        assert Path(task1["worktree_path"]).is_dir()
        assert client.sent[-1][0] == "daemon-1" and client.sent[-1][2] == "followup"
        assert client.sent_direct[-1] is True
        assert f"Task ID: {task1['task_id']}" in client.sent[-1][1]
        assert "Add endpoints" in client.sent[-1][1]

        t2 = await http.post(
            "/bots/planner/tasks",
            json={"title": "Write docs", "prompt": "Document endpoints", "permission": "auto"},
        )
        assert t2.status_code == 201
        task2 = t2.json()
        assert task2["status"] == "running"
        assert task2["permission"] == "full", "auto is the old alias for full on task dispatch too"
        assert task2["branch"] == f"bot/planner/{task2['task_id']}"
        assert task2["daemon_session_id"] == "daemon-2"

        # List: new records in creation order, with a summary summed from the ledger.
        listed_tasks = await http.get("/bots/planner/tasks")
        assert listed_tasks.status_code == 200
        body = listed_tasks.json()
        assert [t["task_id"] for t in body["tasks"]] == [task1["task_id"], task2["task_id"]]
        assert body["counts"] == {"running": 2, "completed": 0, "failed": 0, "cancelled": 0, "total": 2}

        # The Bot records its own outcome through PATCH; status filtering keeps the full summary.
        updated = await http.patch(
            f"/bots/planner/tasks/{task1['task_id']}", json={"status": "completed", "note": "tests pass"}
        )
        assert updated.status_code == 200
        assert updated.json()["status"] == "completed" and updated.json()["note"] == "tests pass"
        assert updated.json()["prompt"] == "Add endpoints"
        completed_only = await http.get("/bots/planner/tasks", params={"status": "completed"})
        assert [t["task_id"] for t in completed_only.json()["tasks"]] == [task1["task_id"]]
        assert completed_only.json()["counts"] == {
            "running": 1,
            "completed": 1,
            "failed": 0,
            "cancelled": 0,
            "total": 2,
        }
        # Note-only PATCH clears the note with an empty string; explicit null, an empty body and an unknown status
        # are refused.
        noted = await http.patch(f"/bots/planner/tasks/{task1['task_id']}", json={"note": ""})
        assert noted.status_code == 200 and noted.json()["note"] == "" and noted.json()["status"] == "completed"
        assert (await http.patch(f"/bots/planner/tasks/{task1['task_id']}", json={"status": None})).status_code == 422
        assert (await http.patch(f"/bots/planner/tasks/{task1['task_id']}", json={})).status_code == 400
        assert (
            await http.patch(f"/bots/planner/tasks/{task1['task_id']}", json={"status": "pending"})
        ).status_code == 422

        # The detail payload carries the task record fields and none of the removed queue/review ones.
        detail = await http.get(f"/bots/planner/tasks/{task1['task_id']}")
        assert detail.status_code == 200
        detail_body = detail.json()
        for old in (
            "depends_on",
            "review_status",
            "review_note",
            "summary",
            "output_excerpt",
            "error",
            "warning",
            "started_at",
            "finished_at",
        ):
            assert old not in detail_body
        assert detail_body["prompt"] == "Add endpoints"

        # Cancel stops the daemon, marks the record cancelled, and removes the worktree when asked.
        cancelled = await http.post(f"/bots/planner/tasks/{task2['task_id']}/cancel", json={"cleanup_worktree": True})
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert stopped == ["daemon-2"]
        assert not Path(task2["worktree_path"]).exists()
        counts = (await http.get("/bots/planner/tasks")).json()["counts"]
        assert counts == {"running": 0, "completed": 1, "failed": 0, "cancelled": 1, "total": 2}

        # Deleting a task keeps its worktree unless remove_worktree is set.
        t3 = (await http.post("/bots/planner/tasks", json={"title": "Cleanup", "prompt": "Tidy"})).json()
        deleted3 = await http.delete(f"/bots/planner/tasks/{t3['task_id']}")
        assert deleted3.status_code == 200 and deleted3.json()["task_id"] == t3["task_id"]
        assert Path(t3["worktree_path"]).is_dir(), "delete keeps the worktree unless remove_worktree=true"
        assert (await http.get(f"/bots/planner/tasks/{t3['task_id']}")).status_code == 404

        t4 = (await http.post("/bots/planner/tasks", json={"title": "Gone", "prompt": "Remove"})).json()
        deleted4 = await http.delete(f"/bots/planner/tasks/{t4['task_id']}", params={"remove_worktree": True})
        assert deleted4.status_code == 200 and not Path(t4["worktree_path"]).exists()
        assert stopped[-1] == t4["daemon_session_id"]

        # A worker reply arrives at the Bot session as an ordinary incoming message: it is held in the inbox, the
        # program leaves the task record alone, and answering it runs a normal turn in the Bot conversation.
        runner = app.state.runner
        receipt = runner.received(
            IncomingMessage(sender_id=task1["daemon_session_id"], sender="worker", text="Implemented it")
        )
        assert receipt.accepted and receipt.disposition == "queued"
        messages = (await http.get("/messages")).json()["messages"]
        assert [(m["sender_id"], m["text"]) for m in messages] == [(task1["daemon_session_id"], "Implemented it")]
        assert coordinator.get_task("planner", task1["task_id"]).status == "completed"
        async with http.stream("POST", f"/messages/{messages[0]['id']}") as answer:
            stream_body = "".join([chunk async for chunk in answer.aiter_text()])
        assert answer.status_code == 200 and "event: result" in stream_body
        assert client.relayed[0].text == "Implemented it"
        assert (await http.get("/messages")).json() == {"messages": []}

        # A partial teardown must remain discoverable so another DELETE can retry it, with counts from the ledger.
        coordinator.registry.mark_deleting("planner")
        listed = await http.get("/bots")
        rows = listed.json()["bots"]
        assert [(row["bot_id"], row["deleting"]) for row in rows] == [("planner", True)]
        assert rows[0]["counts"]["total"] == 2
        assert (await http.get("/bots/planner")).status_code == 200
        assert (await http.get("/bots/planner/tasks")).status_code == 404
        assert (await http.patch("/bots/planner", json={"name": "Nope"})).status_code == 404
        assert (
            await http.post("/bots/planner/tasks", json={"title": "No", "prompt": "No dispatch while deleting"})
        ).status_code == 404
        deleted = await http.delete("/bots/planner", params={"cleanup_worktrees": True})
        assert deleted.status_code == 200
        assert deleted.json()["deleting"] is True
        assert deleted.json()["counts"]["total"] == 2
        assert not Path(task1["worktree_path"]).exists()
        assert (await http.get("/bots")).json()["bots"] == []


async def test_dispatch_requires_a_hosted_bot_and_rolls_back_a_failed_worktree(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    plain = tmp_path / "plain"
    plain.mkdir()

    async with _serve_with_bots(repo, tmp_path) as (http, coordinator, client, _stopped, _app):
        # A Bot with no session cannot dispatch: the SDK refuses with SendError("offline"), mapped to 404.
        solo = await http.post("/bots", json={"name": "Solo", "bot_id": "solo"})
        assert solo.status_code == 201
        offline = await http.post("/bots/solo/tasks", json={"title": "No host", "prompt": "Should not run"})
        assert offline.status_code == 404
        assert offline.json()["error"] == "unreachable"
        assert coordinator.tasks.list_tasks("solo") == []

        # Host a Bot through its open Bot-mode conversation.
        session = await http.post("/sessions", json={"mode": "bot", "bot_id": "planner"})
        sid = session.json()["id"]
        assert (await http.post("/bots", json={"name": "Planner", "bot_id": "planner"})).status_code == 201
        assert (await http.patch("/bots/planner", json={"session_id": sid})).status_code == 200

        # A whitespace-only title is refused by the coordinator as 400 invalid, with nothing created.
        blank = await http.post("/bots/planner/tasks", json={"title": "   ", "prompt": "Run"})
        assert blank.status_code == 400 and blank.json()["error"] == "invalid"
        assert coordinator.tasks.list_tasks("planner") == []

        # Switching the current session away from the Bot's makes the Bot unhosted again.
        assert (await http.post("/sessions/session-2/open")).status_code == 200
        unhosted = await http.post("/bots/planner/tasks", json={"title": "Away", "prompt": "Should not run"})
        assert unhosted.status_code == 404 and unhosted.json()["error"] == "unreachable"
        assert coordinator.tasks.list_tasks("planner") == []
        assert (await http.post(f"/sessions/{sid}/open")).status_code == 200

        # A worktree failure is mapped to 409 worktree_error and leaves no task record behind.
        coordinator.create_bot("No Git", plain, bot_id="nogit", session_id=sid)
        failed = await http.post("/bots/nogit/tasks", json={"title": "No repo", "prompt": "Fail"})
        assert failed.status_code == 409
        assert failed.json()["error"] == "worktree_error"
        assert coordinator.tasks.list_tasks("nogit") == []
        assert client.sent == [], "nothing is sent to a worker when the worktree cannot be created"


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

                task = coordinator.tasks.create_task(bot_id, "Keep running", "Run", task_id="t-1")
                for arg in (f"tasks {bot_id}", f"cancel {bot_id} t-1", f"dispatch --bot-id {bot_id} Try :: Run"):
                    blocked = await http.post("/commands/bot", json={"argument": arg})
                    assert blocked.json()["notification"].endswith("is only available in bot sessions.")
                assert coordinator.get_task(bot_id, task.task_id).status == "running"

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

                # Cancelling with cleanup_worktree answers the cancelled task even when removing the worktree fails:
                # the cleanup failure is logged by the coordinator, not raised to the client.
                wt_task = coordinator.tasks.create_task(
                    bot_id, "CancelCleanup", "Run", task_id="twarn", worktree_path=tmp_path / "wt" / "twarn"
                )
                original_remove = coordinator.worktrees.remove

                async def failing_remove(*_args: object, **_kwargs: object) -> None:
                    raise OSError("worktree locked")

                coordinator.worktrees.remove = failing_remove  # type: ignore[method-assign]
                try:
                    warn_resp = await http.post(
                        f"/bots/{bot_id}/tasks/{wt_task.task_id}/cancel",
                        json={"cleanup_worktree": True},
                    )
                finally:
                    coordinator.worktrees.remove = original_remove  # type: ignore[method-assign]
                assert warn_resp.status_code == 200
                assert warn_resp.json()["status"] == "cancelled"
                assert "warning" not in warn_resp.json()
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
