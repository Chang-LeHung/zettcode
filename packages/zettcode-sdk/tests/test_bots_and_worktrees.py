"""Tests for Phase 3 SDK Bot registry, git worktree manager, task ledger, and coordinator."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.errors import BotNotFoundError, BotTaskNotFoundError, ConfigurationError, WorktreeError
from zettcode.sdk.types import DaemonInfo, IncomingMessage
from zettcode.sdk.worktrees import WorktreeManager, sanitize_branch_name


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


def test_bot_registry_crud_persistence_and_validation(tmp_path: Path):
    bots_file = tmp_path / "bots.json"
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    now = 100.0
    registry = BotRegistry(bots_file, clock=lambda: now)

    assert registry.list() == []

    first = registry.create("Release Bot", repo, role="orchestrator", worker_permission="auto", max_concurrency=4)
    assert first.bot_id == "release-bot"
    assert first.worker_permission == "full"
    assert first.max_concurrency == 4
    assert first.workspace == repo

    # Duplicate display name gets an automatic collision suffix when bot_id is omitted.
    second = registry.create("Release Bot", repo, pinned=True)
    assert second.bot_id == "release-bot-2"
    assert second.pinned is True

    # Pinned bots sort first, persisted across fresh BotRegistry instances.
    reloaded = BotRegistry(bots_file)
    assert [b.bot_id for b in reloaded.list()] == ["release-bot-2", "release-bot"]

    # Update supports clearing optional fields explicitly while preserving unspecified ones.
    updated = reloaded.update(
        "release-bot",
        session_id="sess-bot-1",
        model="gpt-5",
        custom_prompt="Delegate all work.",
    )
    assert updated.session_id == "sess-bot-1"
    assert updated.model == "gpt-5"
    cleared = reloaded.update("release-bot", model=None)
    assert cleared.model is None
    assert cleared.session_id == "sess-bot-1"

    # Validation errors: duplicate id, bad permission, bad concurrency, missing workspace dir, explicit None on update.
    with pytest.raises(ConfigurationError):
        reloaded.create("Dup", repo, bot_id="release-bot")
    with pytest.raises(ConfigurationError):
        reloaded.create("Bad", repo, worker_permission="yolo")
    with pytest.raises(ConfigurationError):
        reloaded.create("Bad", repo, max_concurrency=0)
    with pytest.raises(ConfigurationError):
        reloaded.create("MissingDir", tmp_path / "does-not-exist")
    with pytest.raises(ConfigurationError):
        reloaded.update("release-bot", name=None)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        reloaded.update("release-bot", workspace=None)  # type: ignore[arg-type]
    with pytest.raises(BotNotFoundError):
        reloaded.get("missing-bot")

    # Corrupt JSON is backed up before a fresh write instead of silently destroyed.
    corrupt_file = tmp_path / "corrupt_bots.json"
    corrupt_file.write_text("{broken json", encoding="utf-8")
    corrupt_reg = BotRegistry(corrupt_file)
    assert corrupt_reg.list() == []
    backups = list(tmp_path.glob("corrupt_bots.json.corrupt.*"))
    assert len(backups) == 1

    deleted = reloaded.delete("release-bot")
    assert deleted.bot_id == "release-bot"
    assert [b.bot_id for b in reloaded.list()] == ["release-bot-2"]


async def test_worktree_manager_creates_inspects_and_removes_git_worktrees(tmp_path: Path):
    repo = tmp_path / "project"
    _init_git_repo(repo)
    manager = WorktreeManager(root=tmp_path / "worktrees")

    assert await manager.repo_root(repo) == repo.resolve()
    assert await manager.current_branch(repo) == "main"

    wt = await manager.create("bot-a", "t-1", repo)
    assert wt.path == (tmp_path / "worktrees" / "bot-a" / "t-1").resolve()
    assert wt.branch == "bot/bot-a/t-1"
    assert wt.path.is_dir()
    assert (wt.path / "README.md").read_text(encoding="utf-8") == "# Demo\n"

    # Modifying the worktree does not pollute the primary checkout.
    (wt.path / "feature.txt").write_text("hello\n", encoding="utf-8")
    assert not (repo / "feature.txt").exists()
    summary = await manager.status_summary(wt.path)
    assert "feature.txt" in summary

    listed = await manager.list_worktrees(repo)
    assert any(item.path == wt.path and item.branch == "bot/bot-a/t-1" for item in listed)

    # Remove worktree while keeping the branch by default.
    await manager.remove(repo, wt.path)
    assert not wt.path.exists()
    branches = subprocess.run(["git", "branch", "--list", "bot/bot-a/t-1"], cwd=repo, capture_output=True, text=True)
    assert "bot/bot-a/t-1" in branches.stdout

    # Creating again with explicit branch deletion cleans up both.
    wt2 = await manager.create("bot-a", "t-2", repo, branch="feat/custom")
    await manager.remove(repo, wt2.path, delete_branch=wt2.branch)
    branches2 = subprocess.run(["git", "branch", "--list", "feat/custom"], cwd=repo, capture_output=True, text=True)
    assert branches2.stdout.strip() == ""

    # Non-git directory raises WorktreeError.
    non_git = tmp_path / "plain"
    non_git.mkdir()
    with pytest.raises(WorktreeError):
        await manager.create("bot-a", "t-3", non_git)

    # remove() refuses paths outside the managed worktrees root.
    with pytest.raises(WorktreeError):
        await manager.remove(repo, repo)

    assert sanitize_branch_name("feat//my branch..1") == "feat/my-branch-1"


def test_task_store_dependencies_concurrency_and_failure_cascade(tmp_path: Path):
    store = BotTaskStore(tmp_path / "tasks")

    t1 = store.enqueue("bot-1", "Task 1", "Do 1", task_id="t1")
    t2 = store.enqueue("bot-1", "Task 2", "Do 2", task_id="t2")
    t3 = store.enqueue("bot-1", "Task 3", "Do 3", task_id="t3", depends_on=["t1"])
    t4 = store.enqueue("bot-1", "Task 4", "Do 4", task_id="t4", depends_on=["t3"])

    # Invalid dependencies rejected.
    with pytest.raises(ConfigurationError):
        store.enqueue("bot-1", "Bad", "Prompt", depends_on=["nonexistent"])
    with pytest.raises(ConfigurationError):
        store.enqueue("bot-1", "Self", "Prompt", task_id="self-1", depends_on=["self-1"])

    # Max concurrency = 1 returns only t1 (FIFO, t3/t4 blocked by deps).
    assert [t.task_id for t in store.next_runnable("bot-1", max_concurrency=1)] == [t1.task_id]
    assert [t.task_id for t in store.next_runnable("bot-1", max_concurrency=3)] == [t1.task_id, t2.task_id]

    store.mark_running("bot-1", "t1", worktree_path=tmp_path / "wt1", branch="b1", daemon_session_id="daemon-1")
    assert store.find_by_daemon("daemon-1") is not None
    assert [t.task_id for t in store.next_runnable("bot-1", max_concurrency=1)] == []
    assert [t.task_id for t in store.next_runnable("bot-1", max_concurrency=2)] == ["t2"]

    # Failing t1 cascades to t3 and t4.
    store.mark_failed("bot-1", "t1", error="unit tests failed")
    cascaded = store.fail_blocked_dependents("bot-1")
    assert {t.task_id for t in cascaded} == {t3.task_id, t4.task_id}
    assert store.get_task("bot-1", "t4").status == "failed"
    assert store.counts("bot-1").failed == 3
    assert store.counts("bot-1").pending == 1

    with pytest.raises(BotTaskNotFoundError):
        store.get_task("bot-1", "missing")


async def test_bot_coordinator_orchestrates_concurrency_dependencies_wakeups_and_cancel(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "worktrees")

    spawned: list[dict[str, object]] = []
    dispatched: list[tuple[str, str | None, str]] = []
    stopped: list[str] = []
    wakeups: list[tuple[str, str]] = []
    changes: list[str] = []
    live_daemons: dict[str, DaemonInfo] = {}

    async def fake_spawn(workspace: Path, **kwargs):
        sid = f"daemon-{len(spawned) + 1}"
        info = DaemonInfo(
            session_id=sid,
            workspace=str(workspace),
            status="idle",
            name=str(kwargs.get("name", "")),
            title=str(kwargs.get("title", "")),
            permission=str(kwargs.get("permission", "full")),
            parent_session_id=kwargs.get("parent_session_id"),
        )
        spawned.append({"session_id": sid, "workspace": workspace, **kwargs})
        live_daemons[sid] = info
        return info

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(session_id)
        live_daemons.pop(session_id, None)
        return "stopped"

    async def fake_dispatch(daemon_sid: str, bot_sid: str | None, prompt: str) -> None:
        dispatched.append((daemon_sid, bot_sid, prompt))

    async def fake_notify(bot, text: str) -> None:
        wakeups.append((bot.bot_id, text))

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live_daemons.values()),
        dispatch_prompt=fake_dispatch,
        notify_bot=fake_notify,
        on_change=changes.append,
    )

    bot = coordinator.create_bot(
        "Core Orchestrator",
        repo,
        bot_id="core",
        session_id="bot-sess-1",
        worker_permission="full",
        max_concurrency=2,
    )

    # Submit 3 independent tasks + 1 dependent task: concurrency cap = 2 starts only t1 & t2.
    t1 = await coordinator.submit_task(bot.bot_id, "Fix parser", "Fix the parser bug", task_id="t1")
    t2 = await coordinator.submit_task(bot.bot_id, "Add tests", "Add parser tests", task_id="t2")
    t3 = await coordinator.submit_task(bot.bot_id, "Update docs", "Update docs", task_id="t3")
    t4 = await coordinator.submit_task(bot.bot_id, "Final review", "Review parser fix", task_id="t4", depends_on=["t1"])

    assert t1.status == "running" and t1.daemon_session_id == "daemon-1"
    assert t2.status == "running" and t2.daemon_session_id == "daemon-2"
    assert t3.status == "pending"
    assert t4.status == "pending"
    assert len(spawned) == 2
    assert spawned[0]["parent_session_id"] == "bot-sess-1"
    assert spawned[0]["permission"] == "full"
    assert len(dispatched) == 2

    # Completing t1 via broker message stops daemon-1, starts t3 (FIFO), and wakes up the Bot session!
    assert t1.worktree_path is not None
    (t1.worktree_path / "parser.py").write_text("fixed = True\n", encoding="utf-8")
    finished = await coordinator.on_broker_message(
        IncomingMessage(sender_id="daemon-1", sender="bot-core-t1", text="Fixed parser and all tests pass.")
    )
    assert finished is not None and finished.status == "completed"
    assert "daemon-1" in stopped
    assert coordinator.get_task("core", "t3").status == "running"
    assert coordinator.get_task("core", "t4").status == "pending"  # Concurrency=2 full (t2 + t3 running).
    assert any("Fixed parser" in msg and "parser.py" in msg and "t3" in msg for _, msg in wakeups)

    # Cancelling running t2 stops daemon-2, frees a slot, and immediately starts dependent t4!
    cancelled = await coordinator.cancel_task("core", "t2", reason="No longer needed")
    assert cancelled.status == "cancelled"
    assert "daemon-2" in stopped
    assert coordinator.get_task("core", "t4").status == "running"

    # Simulate daemon-3 dying unexpectedly -> reconcile marks t3 failed and notifies the Bot.
    live_daemons.pop("daemon-3", None)
    dead = await coordinator.reconcile("core")
    assert [item.task_id for item in dead] == ["t3"]
    assert coordinator.get_task("core", "t3").status == "failed"

    # Deleting the Bot stops remaining running daemons and removes ledger + registry entry.
    await coordinator.delete_bot("core", cleanup_worktrees=True)
    assert "daemon-4" in stopped
    assert coordinator.list_bots() == []
    assert len(changes) >= 4

    # Stray invalid JSON filename in tasks_dir never breaks find_by_daemon, and late worker messages after delete_bot are safe.
    (tmp_path / "tasks" / "bad name!.json").write_text("{}", encoding="utf-8")
    assert tasks.find_by_daemon("daemon-4") is None
    assert await coordinator.handle_worker_message("daemon-4", "late reply") is None


async def test_bot_coordinator_launch_failure_notifies_and_preserves_existing_branch(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    # Create a pre-existing branch before scheduling.
    subprocess.run(["git", "branch", "existing-feat"], cwd=repo, check=True, capture_output=True)

    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "worktrees")
    changes: list[str] = []

    async def failing_spawn(_workspace: Path, **_kwargs):
        raise RuntimeError("spawn exploded")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=failing_spawn,
        on_change=changes.append,
    )
    bot = coordinator.create_bot("FailBot", repo, bot_id="failbot", max_concurrency=1)
    changes.clear()

    task = await coordinator.submit_task(
        bot.bot_id,
        "Will fail",
        "Trigger launch failure",
        task_id="t1",
        branch="existing-feat",
    )
    assert task.status == "failed"
    assert "spawn exploded" in task.error
    # Listener MUST be notified on launch failure (enqueue + failure transition).
    assert len(changes) >= 2
    # Pre-existing branch MUST NOT be deleted by launch-failure rollback!
    branches = subprocess.run(["git", "branch", "--list", "existing-feat"], cwd=repo, capture_output=True, text=True)
    assert "existing-feat" in branches.stdout

    # reconcile_all() reconciles dead running tasks and resumes queued pending work.
    tasks.mark_running(
        bot.bot_id,
        "t1",
        worktree_path=tmp_path / "worktrees" / "failbot" / "t1",
        branch="existing-feat",
        daemon_session_id="dead-d1",
    )
    res = await coordinator.reconcile_all()
    assert "failbot" in res
    assert coordinator.get_task("failbot", "t1").status == "failed"
