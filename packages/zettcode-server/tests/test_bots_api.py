"""HTTP endpoint tests for ``/bot-roles``, ``/bots``, and ``/bots/{bot_id}/tasks``."""

from __future__ import annotations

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
            status="idle",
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


async def test_bot_roles_and_bots_crud_and_task_endpoints(tmp_path: Path):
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
        assert detail.json()["branch"] == "bot/planner/t1"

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

        # 404s for missing bot or task.
        assert (await http.get("/bots/unknown")).status_code == 404
        assert (await http.get("/bots/planner/tasks/unknown")).status_code == 404

        # Server Runner._received consumes active worker daemon replies without queueing raw turns.
        from zettcode.sdk.types import IncomingMessage
        from zettcode.server.runner import Runner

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
            import asyncio

            await asyncio.sleep(0.1)
            assert _coordinator.get_task("planner", "t2").status == "completed"
        finally:
            await runner.close()

        # Delete bot cleans up.
        deleted = await http.delete("/bots/planner", params={"cleanup_worktrees": True})
        assert deleted.status_code == 200
        assert (await http.get("/bots")).json()["bots"] == []
