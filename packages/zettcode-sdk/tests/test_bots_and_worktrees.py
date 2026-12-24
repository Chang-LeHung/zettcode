"""Tests for Phase 3 SDK Bot registry, git worktree manager, task ledger, and coordinator."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.errors import BotNotFoundError, BotTaskNotFoundError, ConfigurationError, WorktreeError
from zettcode.sdk.types import DaemonInfo, IncomingMessage
from zettcode.sdk.worktrees import WorktreeManager, sanitize_branch_name


class _FakeSession:
    def __init__(self, session_id: str) -> None:
        self.id = session_id


class _FakeClient:
    """Minimal stand-in for a Client whose session hosts a Bot: only ``session.id`` and ``send``."""

    def __init__(self, session_id: str) -> None:
        self.session = _FakeSession(session_id)
        self.sent: list[tuple[str, str, bool, str]] = []
        self.direct = True

    async def send(
        self,
        to: str,
        text: str,
        *,
        direct: bool = False,
        mode: str = "steer",
        images: Any = (),
    ) -> Any:
        del images
        self.sent.append((to, text, direct, mode))
        return SimpleNamespace(direct=self.direct)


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


async def test_each_launch_owns_its_worktree_directory_and_default_branch(tmp_path: Path):
    repo = tmp_path / "project"
    _init_git_repo(repo)
    manager = WorktreeManager(root=tmp_path / "worktrees")

    # Without a generation or an attempt the plain layout is kept.
    plain = await manager.create("bot-a", "t-1", repo)
    assert plain.path == (tmp_path / "worktrees" / "bot-a" / "t-1").resolve()
    assert plain.branch == "bot/bot-a/t-1"

    # Two launches of one task — a Bot recreated under the same id, or the same task launched again — share neither
    # a directory nor a branch, so what one leaves behind can neither block nor be inherited by the next.
    first = await manager.create("bot-a", "t-1", repo, generation="gen1", attempt="a" * 32)
    recreated = await manager.create("bot-a", "t-1", repo, generation="gen2", attempt="b" * 32)
    relaunched = await manager.create("bot-a", "t-1", repo, generation="gen1", attempt="c" * 32)
    assert len({plain.path, first.path, recreated.path, relaunched.path}) == 4
    assert len({first.branch, recreated.branch, relaunched.branch}) == 3
    assert first.branch == f"bot/bot-a/t-1-gen1-{'a' * 32}"
    assert all(wt.branch_created for wt in (first, recreated, relaunched))

    # Each launch starts from `base_ref`: a commit one made is on its branch alone.
    (first.path / "only-first.txt").write_text("first\n", encoding="utf-8")
    subprocess.run(["git", "add", "only-first.txt"], cwd=first.path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "first"], cwd=first.path, check=True, capture_output=True)
    assert not (recreated.path / "only-first.txt").exists()
    assert not (relaunched.path / "only-first.txt").exists()

    # An explicit branch is taken as given, whatever the launch.
    explicit = await manager.create("bot-a", "t-1", repo, branch="feat/shared", generation="gen1", attempt="d" * 32)
    assert explicit.branch == "feat/shared" and explicit.branch_created is True
    await manager.remove(repo, explicit.path)
    again = await manager.create("bot-a", "t-1", repo, branch="feat/shared", generation="gen1", attempt="e" * 32)
    assert again.branch == "feat/shared" and again.branch_created is False

    # A generation or an attempt that is not a safe path segment is refused.
    with pytest.raises(WorktreeError):
        await manager.create("bot-a", "t-1", repo, generation="../escape")
    with pytest.raises(WorktreeError):
        await manager.create("bot-a", "t-1", repo, attempt="a/b")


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
            status="working",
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
    assert spawned[0]["parent_session_id"] == "bot-sess-1", "every worker is the Bot session's, whoever dispatches"
    assert spawned[1]["parent_session_id"] == "bot-sess-1"
    assert spawned[0]["result_file"] == t1.result_path
    assert spawned[0]["permission"] == "full"
    assert len(dispatched) == 2

    # Completing t1 via its worker reply stops daemon-1, starts t3 (FIFO), and wakes up the Bot session!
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
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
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
    tasks.enqueue(bot.bot_id, "Stuck", "Simulate dead worker", task_id="t2")
    tasks.mark_running(
        bot.bot_id,
        "t2",
        worktree_path=tmp_path / "worktrees" / "failbot" / "t2",
        branch="existing-feat",
        daemon_session_id="dead-d1",
    )
    res = await coordinator.reconcile_all()
    assert "failbot" in res
    assert coordinator.get_task("failbot", "t2").status == "failed"


async def test_client_sessions_delete_and_foreground_session_delete(tmp_path: Path, monkeypatch):
    from uuid import uuid4

    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.sdk import Client
    from zettcode.sdk.errors import SessionLockedError, SessionNotFoundError
    from zettcode.sdk.external_history import ExternalHistory
    from zettcode.sdk.external_session import delete_foreground_session

    repo = (tmp_path / "repo").resolve()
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
    async with Client(config=cfg) as client:
        s1 = client.sessions.new()
        await s1.rename("Session One")
        s1_dir = client._agent.runtime.persistence.session_dir(s1.id)
        assert s1_dir.is_dir()

        # Deleting the currently active session switches to a fresh session and deletes the old folder.
        await client.sessions.delete(s1.id)
        assert client.session.id != s1.id
        assert not s1_dir.exists()

        # Deleting a non-existent session raises SessionNotFoundError.
        with pytest.raises(SessionNotFoundError):
            await client.sessions.delete(s1.id)

    # Foreground external session deletion removes its journal folder and refuses while locked.
    monkeypatch.setenv("ZETTCODE_HOME", str(tmp_path / "home"))
    ext_sid = str(uuid4())
    from zettcode.sdk.external_session import _journal

    journal = _journal(repo, ext_sid)
    assert isinstance(journal, ExternalHistory)
    journal.path.parent.mkdir(parents=True, exist_ok=True)
    journal.initialize(ext_sid, "codex", "gpt-5", foreground=True)
    assert journal.path.parent.is_dir()

    lock = journal.writer_lock()
    assert lock.acquire() is True
    try:
        with pytest.raises(SessionLockedError):
            delete_foreground_session(repo, ext_sid)
    finally:
        lock.release()

    delete_foreground_session(repo, ext_sid)
    assert not journal.path.parent.exists()
    with pytest.raises(SessionNotFoundError):
        delete_foreground_session(repo, ext_sid)

    # Daemon external-history journal (foreground=False) MUST be refused by delete_foreground_session.
    daemon_sid = str(uuid4())
    daemon_journal = _journal(repo, daemon_sid)
    daemon_journal.path.parent.mkdir(parents=True, exist_ok=True)
    daemon_journal.initialize(daemon_sid, "codex", "gpt-5", foreground=False)
    with pytest.raises(SessionNotFoundError):
        delete_foreground_session(repo, daemon_sid)
    assert daemon_journal.path.parent.is_dir()

    # Deleting an unsaved empty active session raises SessionNotFoundError WITHOUT switching active session.
    async with Client(config=cfg) as client:
        empty_id = client.session.id
        with pytest.raises(SessionNotFoundError):
            await client.sessions.delete(empty_id)
        assert client.session.id == empty_id


async def test_coordinator_atomic_claim_lock_timeout_idle_reconcile_and_wakeup_buffer(tmp_path: Path, monkeypatch):
    from zettcode.filelock import SingletonLock

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    store_a = BotTaskStore(tmp_path / "tasks")
    store_b = BotTaskStore(tmp_path / "tasks")

    bot = registry.create("WorkerBot", repo, bot_id="wb", max_concurrency=1)
    store_a.enqueue(bot.bot_id, "Task 1", "Do 1", task_id="t1")
    store_a.enqueue(bot.bot_id, "Task 2", "Do 2", task_id="t2")

    # Two independent store instances (simulating two processes) cannot double-claim the same pending task.
    claimed_a = store_a.claim_next_runnable(bot.bot_id, max_concurrency=1)
    claimed_b = store_b.claim_next_runnable(bot.bot_id, max_concurrency=1)
    assert [t.task_id for t in claimed_a] == ["t1"]
    assert claimed_b == []

    # File lock timeout MUST raise OSError rather than silently proceeding unlocked.
    ledger_path = store_a._ledger_path(bot.bot_id)
    held = SingletonLock(ledger_path.with_name(f".{ledger_path.name}.lock"))
    assert held.acquire() is True
    monkeypatch.setattr(SingletonLock, "acquire", lambda self, wait=0.0: False)
    try:
        with pytest.raises(OSError, match="Timed out waiting for lock"):
            store_b.enqueue(bot.bot_id, "Blocked", "Should fail on timeout")
    finally:
        monkeypatch.undo()
        held.release()

    # Reconcile marks an orphaned IDLE daemon as failed (freeing concurrency slot), stops it, and starts t2!
    stopped: list[str] = []
    live: dict[str, DaemonInfo] = {
        "d-idle": DaemonInfo(session_id="d-idle", workspace=str(repo), status="idle", name="bot-wb-t1"),
    }
    store_a.mark_running(
        bot.bot_id,
        "t1",
        worktree_path=tmp_path / "wt" / "wb" / "t1",
        branch="bot/wb/t1",
        daemon_session_id="d-idle",
    )

    async def fake_spawn(ws: Path, **kwargs: Any) -> DaemonInfo:
        # Must NOT require parent_session_id so offline Bot sessions never fail startup reconcile.
        assert "parent_session_id" not in kwargs or kwargs["parent_session_id"] is None
        info = DaemonInfo(session_id="d-next", workspace=str(ws), status="working", name=str(kwargs.get("name", "")))
        live[info.session_id] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        live.pop(sid, None)
        return "stopped"

    delivered_wakeups: list[str] = []
    should_fail_notify = [True]

    async def flaky_notify(_bot: Any, text: str) -> None:
        if should_fail_notify[0]:
            raise RuntimeError("bot session offline")
        delivered_wakeups.append(text)

    coordinator = BotCoordinator(
        registry=registry,
        tasks=store_a,
        worktrees=WorktreeManager(tmp_path / "wt"),
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live.values()),
        dispatch_prompt=lambda *_args: asyncio.sleep(0),
        notify_bot=None,  # test real buffering path first via custom_notify=None with no session_id
    )
    dead = await coordinator.reconcile(bot.bot_id)
    assert [t.task_id for t in dead] == ["t1"]
    assert "idle" in dead[0].error.lower()
    assert "d-idle" in stopped
    assert store_a.get_task(bot.bot_id, "t2").status == "running"
    # Wakeup was buffered because bot.session_id is None.
    assert len(await asyncio.to_thread(coordinator.pending_wakeups, bot.bot_id)) == 1

    # Once Bot has a session & notify succeeds, deliver_pending_wakeups flushes buffered wakeups!
    coordinator._custom_notify = flaky_notify
    should_fail_notify[0] = False
    flushed = await coordinator.deliver_pending_wakeups(bot.bot_id)
    assert flushed == 1
    assert len(delivered_wakeups) == 1
    assert await asyncio.to_thread(coordinator.pending_wakeups, bot.bot_id) == []

    # Cross-process cache refresh: another store writes a running daemon -> coordinator.is_active_worker detects it!
    assert coordinator.is_active_worker("d-other-proc") is False
    store_b.enqueue(bot.bot_id, "External", "From proc 2", task_id="t3")
    store_b.mark_running(
        bot.bot_id,
        "t3",
        worktree_path=tmp_path / "wt" / "wb" / "t3",
        branch="bot/wb/t3",
        daemon_session_id="d-other-proc",
    )
    assert coordinator.is_active_worker("d-other-proc") is True
    await coordinator.aclose()


async def test_round6_bot_lifecycle_claim_cancel_delete_and_session_delete_races(tmp_path: Path, monkeypatch):
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.engine.storage.locks import SessionLocked
    from zettcode.sdk import Client, external_session
    from zettcode.sdk.errors import ConfigurationError, SessionLockedError, SessionNotFoundError
    from zettcode.sdk.external_history import ExternalHistory

    repo = tmp_path / "repo"
    repo2 = tmp_path / "repo2"
    _init_git_repo(repo)
    repo2.mkdir()

    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")

    # 1. Normalized lock & cross-generation protection (P1 #3) + workspace move detaches session_id (P2 #10).
    bot = registry.create("Planner", repo, bot_id="planner", session_id="s-old")
    assert bot.generation
    with pytest.raises(ConfigurationError, match="already bound"):
        registry.create("Dup", repo, bot_id="dup", session_id="s-old")
    moved = registry.update("planner", workspace=repo2)
    assert moved.session_id is None
    registry.update("planner", workspace=repo)

    # 2. delete_bot must NOT swallow worker stop failure or force-remove a still-running worktree, and stays retryable (P1 #2).
    fail_stop = [True]
    stopped: list[str] = []
    wt_dir = tmp_path / "wt" / "planner" / "t1"
    wt_dir.mkdir(parents=True)

    async def flaky_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        if fail_stop[0]:
            raise RuntimeError("daemon stuck")
        stopped.append(sid)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        stop_worker=flaky_stop,
        dispatch_prompt=lambda *_args: asyncio.sleep(0),
    )
    tasks.enqueue("planner", "Active", "Run", task_id="t1")
    tasks.mark_running("planner", "t1", worktree_path=wt_dir, branch="bot/planner/t1", daemon_session_id="d-stuck")
    assert coord._lock_for(" planner ") is coord._lock_for("planner")

    with pytest.raises(ConfigurationError, match="Partial failure"):
        await coord.delete_bot(" planner ", cleanup_worktrees=True)
    # Worktree was NOT force-removed while worker failed to stop; Bot is hidden in deleting state and blocks new tasks.
    assert wt_dir.exists()
    assert registry.find("planner") is None
    assert registry.find("planner", include_deleting=True) is not None
    with pytest.raises(BotNotFoundError):
        await coord.submit_task("planner", "Blocked", "Nope", auto_start=False)

    # Retry succeeds once worker stops.
    fail_stop[0] = False
    deleted = await coord.delete_bot("planner", cleanup_worktrees=False)
    assert deleted.bot_id == "planner"
    assert "d-stuck" in stopped
    assert registry.find("planner", include_deleting=True) is None

    # 3. CancelledError mid-launch rolls back current + remaining unstarted claims & reconcile respects active lease (P1 #4).
    recreated = coord.create_bot("Planner", repo, bot_id="planner", max_concurrency=2)
    assert recreated.generation != bot.generation
    await coord.submit_task("planner", "A", "Prompt A", task_id="ta", auto_start=False)
    await coord.submit_task("planner", "B", "Prompt B", task_id="tb", auto_start=False)

    entered_spawn = asyncio.Event()

    async def blocking_spawn(_ws: Path, **_kwargs: Any) -> DaemonInfo:
        entered_spawn.set()
        await asyncio.sleep(30)
        return DaemonInfo(session_id="never", workspace=str(_ws), status="working")

    coord._spawn_worker = blocking_spawn
    coord2 = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        list_workers=lambda: [],
        dispatch_prompt=lambda *_args: asyncio.sleep(0),
    )
    sched_task = asyncio.create_task(coord.schedule("planner"))
    await entered_spawn.wait()
    # While ta is actively launching within its lease, a parallel process's reconcile must NOT mark it failed.
    assert await coord2.reconcile("planner") == []
    await coord2.aclose()
    sched_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sched_task
    assert tasks.get_task("planner", "ta").status == "pending"
    assert tasks.get_task("planner", "tb").status == "pending"

    # 4. Reconcile leaves a healthy running worker alone and stops/fails one that returned to idle.
    tasks.mark_running(
        "planner",
        "ta",
        worktree_path=tmp_path / "wt" / "planner" / "ta",
        branch="bot/planner/ta",
        daemon_session_id="d-live-worker",
    )
    live_workers = [DaemonInfo(session_id="d-live-worker", workspace=str(repo), status="working")]
    coord._list_workers = lambda: list(live_workers)

    async def spawn_live(ws: Path, **_kw: Any) -> DaemonInfo:
        info = DaemonInfo(session_id="d-new", workspace=str(ws), status="working")
        live_workers.append(info)
        return info

    coord._spawn_worker = spawn_live
    assert await coord.reconcile("planner") == []
    assert tasks.get_task("planner", "ta").status == "running"
    live_workers[0] = DaemonInfo(session_id="d-live-worker", workspace=str(repo), status="idle")
    dead = await coord.reconcile("planner")
    assert [t.task_id for t in dead] == ["ta"]
    assert "d-live-worker" in stopped

    # 5. Persisted wakeups survive coordinator restart (P2 #12).
    await coord._safe_notify(recreated, "Persisted wakeup payload")
    restarted = BotCoordinator(registry=registry, tasks=tasks, worktrees=worktrees)
    assert "Persisted wakeup payload" in await asyncio.to_thread(restarted.pending_wakeups, "planner")

    # 6. Windows foreground delete exception inside lock must NOT leak writer lock (P1 #6).
    monkeypatch.setenv("ZETTCODE_HOME", str(tmp_path / "home"))
    ext_ws = tmp_path / "ext_ws"
    ext_ws.mkdir()
    sid = "11111111-1111-4111-8111-111111111111"
    journal = external_session._journal(ext_ws, sid)
    journal.initialize(sid, "codex", "gpt-5", foreground=True)
    orig_summary = ExternalHistory.summary
    calls = [0]

    def flip_summary(self: ExternalHistory, session_id: str):
        calls[0] += 1
        if calls[0] == 2:
            return None  # simulate concurrent replacement under lock
        return orig_summary(self, session_id)

    monkeypatch.setattr(external_session, "os_name", "nt")
    monkeypatch.setattr(ExternalHistory, "summary", flip_summary)
    with pytest.raises(SessionNotFoundError):
        external_session.delete_foreground_session(ext_ws, sid)
    # Writer lock MUST have been released despite folder still existing on Windows.
    check_lock = journal.writer_lock()
    assert check_lock.acquire() is True
    check_lock.release()
    monkeypatch.undo()

    # 7. Client.sessions.delete rollback does NOT clobber a concurrent sessions.new() (P1 #7).
    cfg = ZettCodeConfig(
        workspace=repo,
        store=tmp_path / "store",
        models=(ModelConfig(model="gpt-5", token="test-token"),),
        plugins_enabled=False,
        sessions_enabled=False,
        update_enabled=False,
    )
    client = Client(config=cfg)
    try:
        orig_id = client.session.id
        await client.session.rename("Persist me")

        def slow_locked_delete(_target: str, **_kwargs: Any) -> bool:
            import time

            time.sleep(0.05)
            raise SessionLocked()

        client._agent.delete_session = slow_locked_delete  # type: ignore[method-assign]
        del_task = asyncio.create_task(client.sessions.delete(orig_id))
        await asyncio.sleep(0.01)
        concurrent_new = client.sessions.new()
        with pytest.raises(SessionLockedError):
            await del_task
        # Concurrent caller's new session MUST survive rather than being rolled back to orig_id!
        assert client.session.id == concurrent_new.id
    finally:
        await client.aclose()
        await coord.aclose()
        await restarted.aclose()


async def test_round7_generation_cas_worker_reply_cas_cancel_stop_failure_and_atomic_ownership(tmp_path: Path):
    """Verify Round 7 P1 #1/#2/#4/#5/#6/#8: generation CAS, worker reply CAS, cancel stop error, atomic ownership."""
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.sdk import Client
    from zettcode.sdk.errors import ConfigurationError

    repo = (tmp_path / "repo").resolve()
    repo2 = (tmp_path / "repo2").resolve()
    _init_git_repo(repo)
    repo2.mkdir()

    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")

    # P1 #1: Generation-fenced delete_bot_tasks & registry.delete cannot delete a recreated generation.
    bot_v1 = registry.create("Alpha", repo, bot_id="alpha")
    tasks.enqueue("alpha", "V1 Task", "Old prompt", task_id="t1", bot_generation=bot_v1.generation)
    registry.delete("alpha", expected_generation=bot_v1.generation)
    tasks.delete_bot_tasks("alpha", expected_generation=bot_v1.generation)

    bot_v2 = registry.create("Alpha", repo, bot_id="alpha")
    assert bot_v2.generation != bot_v1.generation
    tasks.enqueue("alpha", "V2 Task", "New prompt", task_id="t1", bot_generation=bot_v2.generation)
    assert tasks.delete_bot_tasks("alpha", expected_generation=bot_v1.generation) is False
    assert tasks.get_task("alpha", "t1").title == "V2 Task"
    with pytest.raises(BotNotFoundError):
        registry.delete("alpha", expected_generation=bot_v1.generation)
    assert registry.get("alpha").generation == bot_v2.generation

    # P1 #2: Stale worker reply or late reply after cancel MUST NOT overwrite terminal state or stop new daemon.
    stopped: list[str] = []

    async def spy_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        stop_worker=spy_stop,
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
    )
    tasks.mark_running(
        "alpha", "t1", worktree_path=tmp_path / "wt" / "alpha" / "t1", branch="b1", daemon_session_id="d-new"
    )
    assert await coord.handle_worker_message("d-old", "Stale completion") is None
    assert tasks.get_task("alpha", "t1").status == "running"
    assert stopped == []

    cancelled = await coord.cancel_task("alpha", "t1", reason="user stopped")
    assert cancelled.status == "cancelled"
    assert (
        tasks.mark_completed(
            "alpha",
            "t1",
            summary="late",
            expected_daemon_session_id="d-new",
            require_running=True,
        )
        is None
    )
    assert tasks.get_task("alpha", "t1").status == "cancelled"

    # P1 #5: cancel_task MUST NOT swallow non-NotFound stop errors or force-remove worktree.
    wt_live = tmp_path / "wt" / "alpha" / "t2"
    wt_live.mkdir(parents=True)
    tasks.enqueue("alpha", "Live", "Run", task_id="t2", bot_generation=bot_v2.generation)
    tasks.mark_running("alpha", "t2", worktree_path=wt_live, branch="b2", daemon_session_id="d-stuck")

    async def fail_stop(_sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        raise RuntimeError("permission denied")

    coord._stop_worker = fail_stop
    with pytest.raises(ConfigurationError, match="Failed to stop worker daemon"):
        await coord.cancel_task("alpha", "t2", cleanup_worktree=True)
    assert wt_live.exists()
    assert tasks.get_task("alpha", "t2").status == "running"

    # P1 #8: Atomic expected_bot_id verification inside Client.sessions.delete refuses general or other-bot sessions.
    store = tmp_path / "store"
    cfg = ZettCodeConfig(
        workspace=repo,
        store=store,
        models=(ModelConfig(model="gpt-5", token="test-token"),),
        mcp_config=tmp_path / "no-mcp.json",
        sessions_enabled=True,
    )
    client = Client(config=cfg)
    try:
        from zett_agent.messages import UserMessage

        gen_sid = client.session.id
        await client._agent.runtime.persistence.append(gen_sid, "r1", UserMessage(content="hello"))
        client.sessions.new()
        with pytest.raises(ConfigurationError, match="Refusing to delete session"):
            await client.sessions.delete(gen_sid, expected_bot_id="alpha")
        assert client._agent.runtime.persistence.session_dir(gen_sid).is_dir()
    finally:
        await client.aclose()
    await coord.aclose()


async def test_round8_cancel_shield_confirm_dispatched_cas_and_custom_store_detach(tmp_path: Path):
    """Round 8 regressions:
    1. Cancelling `cancel_task` mid-`stop_worker` still finalizes `mark_cancelled` and advances the queue.
    2. `cancel_task(cleanup_worktree=True)` surfaces worktree removal failures instead of swallowing them.
    3. `mark_cancelled` CAS mismatch on a still-running task returns None (never an unchanged running task).
    4. `confirm_dispatched` returning None tears down the spawned worker and does not report the task as started.
    5. `update_bot` moving workspace with a custom `store_root` detaches the old session metadata in that store.
    6. `delete_bot` refuses to finalize registry deletion if task ledger generation mismatches.
    """
    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.sdk.worktrees import WorktreeInfo
    from zettcode.session_mode import MODE_BOT, MODE_GENERAL

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    _init_git_repo(repo2)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")

    bot = registry.create("Gamma", repo, bot_id="gamma", max_concurrency=1)

    # 1. Caller cancels `cancel_task` while `_stop_worker` awaits -> shielded finalizer still marks cancelled & schedules t2.
    stop_started = asyncio.Event()
    allow_stop = asyncio.Event()
    spawned: list[str] = []

    async def gated_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        if sid == "d-1":
            stop_started.set()
            await allow_stop.wait()
        return "stopped"

    async def fake_spawn(
        wt_path: Path,
        *,
        name: str,
        title: str,
        permission: str,
        model: str | None = None,
        effort: str | None = None,
        parent_session_id: str | None = None,
        result_file: str | None = None,
    ) -> DaemonInfo:
        del wt_path, title, permission, model, effort, parent_session_id, result_file
        sid = f"d-spawn-{len(spawned) + 1}"
        spawned.append(sid)
        return DaemonInfo(
            session_id=sid,
            name=name,
            workspace=str(repo),
            status="working",
        )

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=gated_stop,
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
    )

    tasks.enqueue("gamma", "Task 1", "Do 1", task_id="t1", bot_generation=bot.generation)
    tasks.mark_running(
        "gamma", "t1", worktree_path=tmp_path / "wt" / "gamma" / "t1", branch="b1", daemon_session_id="d-1"
    )
    tasks.enqueue("gamma", "Task 2", "Do 2", task_id="t2", bot_generation=bot.generation)

    cancel_caller = asyncio.create_task(coord.cancel_task("gamma", "t1", reason="caller cancelled"))
    await stop_started.wait()
    cancel_caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_caller
    allow_stop.set()
    # Allow shielded finalizer to finish mark_cancelled + _schedule_locked (including attaching t2's worktree).
    for _ in range(80):
        t2_cur = tasks.get_task("gamma", "t2")
        if tasks.get_task("gamma", "t1").status == "cancelled" and t2_cur.status == "running" and t2_cur.dispatched:
            break
        await asyncio.sleep(0.02)
    assert tasks.get_task("gamma", "t1").status == "cancelled"
    t2_running = tasks.get_task("gamma", "t2")
    assert t2_running.status == "running" and t2_running.worktree_path is not None

    # 2. `cleanup_worktree=True` surfaces real worktree removal errors after cancelling task.
    orig_remove = worktrees.remove

    async def fail_wt_remove(*_a: object, **_kw: object) -> None:
        raise OSError("worktree busy")

    worktrees.remove = fail_wt_remove  # type: ignore[method-assign]
    with pytest.raises(ConfigurationError, match="failed to remove worktree"):
        await coord.cancel_task("gamma", "t2", cleanup_worktree=True)
    assert tasks.get_task("gamma", "t2").status == "cancelled"
    worktrees.remove = orig_remove  # type: ignore[method-assign]

    # 3. `mark_cancelled` CAS mismatch on running task returns None instead of an unchanged running task.
    tasks.enqueue("gamma", "Task 3", "Do 3", task_id="t3", bot_generation=bot.generation)
    tasks.mark_running(
        "gamma", "t3", worktree_path=tmp_path / "wt" / "gamma" / "t3", branch="b3", daemon_session_id="d-3"
    )
    assert tasks.mark_cancelled("gamma", "t3", expected_daemon_session_id="d-wrong") is None
    assert tasks.get_task("gamma", "t3").status == "running"
    await coord.cancel_task("gamma", "t3")

    # 4. `confirm_dispatched` returning None stops the newly spawned worker and does NOT report started.
    stopped_cas: list[str] = []
    removed_cas: list[Path] = []

    async def stop_cas(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped_cas.append(sid)
        return "stopped"

    async def create_cas(*_a: object, **_kw: object) -> WorktreeInfo:
        p = tmp_path / "wt" / "gamma" / "t4"
        p.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=p, branch="bot/gamma/t4", base_ref="HEAD", repo_root=repo, branch_created=True)

    async def remove_cas(_repo: Path, path: Path, **_kw: object) -> None:
        removed_cas.append(path)

    async def dispatch_and_cancel_concurrently(_sid: str, _bot_sid: str | None, _prompt: str) -> None:
        # Simulate another process cancelling t4 while dispatch is in flight so confirm_dispatched returns None.
        tasks.mark_cancelled("gamma", "t4", reason="raced")

    coord_cas = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=stop_cas,
        dispatch_prompt=dispatch_and_cancel_concurrently,
    )
    worktrees.create = create_cas  # type: ignore[method-assign]
    worktrees.remove = remove_cas  # type: ignore[method-assign]
    tasks.enqueue("gamma", "Task 4", "Do 4", task_id="t4", bot_generation=bot.generation)
    started_cas = await coord_cas.schedule("gamma")
    assert started_cas == []
    assert len(stopped_cas) == 1
    assert len(removed_cas) == 1

    # 5. `update_bot` moving workspace with custom `store_root` detaches the old session's mode/bot_id in that store.
    custom_store = tmp_path / "custom-store"
    old_store = SessionPersistenceMixin(workspace=repo, root=custom_store)
    await old_store.append("bot-sess-1", "r1", UserMessage(content="hello"))
    old_store.set_mode("bot-sess-1", MODE_BOT, bot_id="gamma")
    coord_store = BotCoordinator(registry=registry, tasks=tasks, worktrees=worktrees, store_root=custom_store)
    coord_store.update_bot("gamma", session_id="bot-sess-1")
    moved = coord_store.update_bot("gamma", workspace=repo2)
    assert moved.workspace == repo2.resolve()
    assert moved.session_id is None
    assert old_store.session_mode("bot-sess-1") == MODE_GENERAL
    assert old_store.session_bot_id("bot-sess-1") is None

    # 6. `delete_bot` refuses to delete registry when task ledger generation mismatches.
    b_gen = registry.create("GenGuard", repo, bot_id="gen-guard")
    tasks.enqueue("gen-guard", "Foreign", "Task", task_id="tf", bot_generation="other-gen")
    with pytest.raises(ConfigurationError, match="generation mismatch"):
        await coord_store.delete_bot(b_gen.bot_id)
    assert registry.find(b_gen.bot_id, include_deleting=True) is not None

    await coord.aclose()
    await coord_cas.aclose()
    await coord_store.aclose()


async def test_round9_transcript_late_delete_cancel_aclose_and_ack_wakeups(tmp_path: Path):
    """Round 9 regression: custom-store transcript read, late-worker delete scan, cancel aclose, ack-after-send wakeups."""
    from zett_agent.messages import AssistantMessage, ToolCall, ToolMessage, UserMessage

    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.sdk.bot_runner import (
        BotCoordinator,
        TaskCancelWorktreeError,
        read_worker_transcript,
    )
    from zettcode.sdk.bot_tasks import BotTaskStore
    from zettcode.sdk.bots import BotRecord, BotRegistry
    from zettcode.sdk.errors import ConfigurationError
    from zettcode.sdk.types import DaemonInfo
    from zettcode.sdk.worktrees import WorktreeManager

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    custom_store = tmp_path / "custom-store"
    wt_dir = tmp_path / "wt" / "delta" / "t1"
    wt_dir.mkdir(parents=True)

    # 1. `read_worker_transcript` reads User/Assistant/Tool messages from custom `store_root` in read-only mode.
    wt_store = SessionPersistenceMixin(workspace=wt_dir, root=custom_store)
    await wt_store.append("d-transcript", "r1", UserMessage(content="Implement X"))
    await wt_store.append(
        "d-transcript",
        "r1",
        AssistantMessage(
            content="Checking files",
            tool_calls=(ToolCall(id="tc1", name="read", arguments={"path": "a.py"}),),
        ),
    )
    await wt_store.append("d-transcript", "r1", ToolMessage(tool_call_id="tc1", name="read", content="print(1)"))
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Delta", repo, bot_id="delta", max_concurrency=2)
    tasks.enqueue("delta", "Task 1", "Implement X", task_id="t1", bot_generation=bot.generation)
    t1 = tasks.mark_running(
        "delta", "t1", worktree_path=wt_dir, branch="bot/delta/t1", daemon_session_id="d-transcript"
    )

    transcript = read_worker_transcript(t1, store_root=custom_store)
    assert len(transcript.messages) == 3
    assert transcript.messages[0].role == "user" and "Implement X" in transcript.messages[0].text
    assert transcript.messages[1].role == "assistant" and transcript.messages[1].tool_calls
    assert transcript.messages[2].role == "tool" and transcript.messages[2].tool_name == "read"

    # 2. `deliver_pending_wakeups` acks each persisted wakeup only after send succeeds, preserving remainder on error.
    tasks.add_pending_wakeup("delta", "Wakeup 1")
    tasks.add_pending_wakeup("delta", "Wakeup 2")
    delivered_texts: list[str] = []

    async def flaky_notify(_bot: BotRecord, text: str) -> None:
        if len(delivered_texts) == 1:
            raise RuntimeError("transient broker error")
        delivered_texts.append(text)

    coord_wake = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        notify_bot=flaky_notify,
        store_root=custom_store,
    )
    assert coord_wake.store_root == custom_store
    sent_count = await coord_wake.deliver_pending_wakeups("delta")
    assert sent_count == 1
    assert delivered_texts == ["Wakeup 1"]
    # Wakeup 1 was acked; Wakeup 2 stayed persisted on disk!
    assert tasks.peek_pending_wakeups("delta") == ["Wakeup 2"]
    await coord_wake.aclose()

    # 3. `cancel_task` raises `TaskCancelWorktreeError` (preserving cancelled task) & `aclose` awaits finalizer.
    stop_gate = asyncio.Event()
    stop_started = asyncio.Event()
    finalized_stop = False

    async def slow_stop(_sid: str, *, force: bool = True, keep: bool = False) -> str:
        nonlocal finalized_stop
        del force, keep
        stop_started.set()
        await stop_gate.wait()
        finalized_stop = True
        return "stopped"

    async def failing_remove(_repo: Path, _path: Path, **_kw: object) -> None:
        raise OSError("worktree busy")

    coord_cancel = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        stop_worker=slow_stop,
        list_workers=lambda: [],
    )
    worktrees.remove = failing_remove  # type: ignore[method-assign]
    cancel_caller = asyncio.create_task(coord_cancel.cancel_task("delta", "t1", cleanup_worktree=True))
    await asyncio.wait_for(stop_started.wait(), 2.0)
    cancel_caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_caller
    # Release stop_gate and verify `aclose()` awaits the in-flight cancel finalizer rather than dropping it.
    stop_gate.set()
    await coord_cancel.aclose()
    assert finalized_stop is True
    assert tasks.get_task("delta", "t1").status == "cancelled"

    # Also check direct `TaskCancelWorktreeError` carries the already-cancelled task.
    wt_dir2 = tmp_path / "wt" / "delta" / "t2"
    wt_dir2.mkdir(parents=True)
    tasks.enqueue("delta", "Task 2", "Work 2", task_id="t2", bot_generation=bot.generation)
    tasks.mark_running("delta", "t2", worktree_path=wt_dir2, branch="bot/delta/t2", daemon_session_id="d-2")

    async def fast_stop(_sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        return "stopped"

    coord_cancel2 = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        stop_worker=fast_stop,
        list_workers=lambda: [],
    )
    with pytest.raises(TaskCancelWorktreeError) as exc_info:
        await coord_cancel2.cancel_task("delta", "t2", cleanup_worktree=True)
    assert isinstance(exc_info.value, ConfigurationError)
    assert exc_info.value.task.status == "cancelled"
    await coord_cancel2.aclose()

    # 4. `delete_bot` exact `worker_name` late scan:
    #    - MUST NOT stop another Bot's worker with a colliding prefix (`a` vs `a-b`)
    #    - MUST stop a late worker matching this Bot's recorded `worker_name` BEFORE removing its worktree.
    bot_a = registry.create("Bot A", repo, bot_id="a")
    bot_ab = registry.create("Bot A-B", repo, bot_id="a-b")
    wt_a = tmp_path / "wt-late" / "a" / "t1"
    wt_a.mkdir(parents=True)
    tasks.enqueue("a", "Late Task", "Work", task_id="t1", bot_generation=bot_a.generation)
    claimed_a = tasks.claim_next_runnable("a", max_concurrency=2)
    assert len(claimed_a) == 1 and claimed_a[0].worker_name is not None
    late_worker_name = claimed_a[0].worker_name
    # Give the claimed task a worktree path while daemon_session_id is still None (pre-attach window).
    with tasks._lock:
        loaded_tasks, wakeups, gen = tasks._load_meta_bundle("a")
        from dataclasses import replace

        loaded_tasks["t1"] = replace(loaded_tasks["t1"], worktree_path=wt_a)
        tasks._save("a", loaded_tasks, pending_wakeups=wakeups, bot_generation=gen)

    events_order: list[str] = []
    list_calls = 0

    def list_with_late_and_sibling() -> list[DaemonInfo]:
        nonlocal list_calls
        list_calls += 1
        sibling = DaemonInfo(
            session_id="d-sibling-ab",
            name=f"bot-{bot_ab.bot_id}-t1-deadbeef",
            workspace=str(repo),
            status="working",
        )
        if list_calls == 1:
            return [sibling]
        return [
            sibling,
            DaemonInfo(
                session_id="d-late-a",
                name=late_worker_name,
                workspace=str(repo),
                status="working",
            ),
        ]

    async def stop_ordered(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        events_order.append(f"stop:{sid}")
        return "stopped"

    wt_mgr_late = WorktreeManager(tmp_path / "wt-late")

    async def remove_ordered(_repo: Path, path: Path, **_kw: object) -> None:
        events_order.append(f"remove:{path.name}")

    wt_mgr_late.remove = remove_ordered  # type: ignore[method-assign]
    coord_late = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=wt_mgr_late,
        list_workers=list_with_late_and_sibling,
        stop_worker=stop_ordered,
    )
    await coord_late.delete_bot(bot_a.bot_id, cleanup_worktrees=True)
    assert list_calls >= 2
    # Sibling bot `a-b`'s worker MUST NOT be stopped, and late worker `d-late-a` MUST stop BEFORE worktree removal!
    assert "stop:d-sibling-ab" not in events_order
    assert events_order == ["stop:d-late-a", "remove:t1"]
    await coord_late.aclose()

    # 5. Round 11 regressions:
    #    - `TaskCancelWorktreeError` is exported in `bot_runner.__all__`.
    #    - Stale launcher from gen1 MUST NOT remove a worktree/branch recreated by gen2.
    #    - `update_bot` moving workspace fails cleanly (no orphan) when previous session lock is held.
    import zettcode.sdk.bot_runner as bot_runner_mod
    from zettcode.engine.storage.locks import LOCK_FILE
    from zettcode.filelock import SingletonLock
    from zettcode.sdk.worktrees import WorktreeInfo
    from zettcode.session_mode import MODE_BOT

    assert "TaskCancelWorktreeError" in bot_runner_mod.__all__

    bot_g1 = registry.create("GenMove", repo, bot_id="gen-move")
    gen1_snapshot = bot_g1
    wt_shared = tmp_path / "wt-gen" / "gen-move" / "t1"
    wt_shared.mkdir(parents=True)
    # Delete gen1 and recreate gen2 with the same bot_id and task_id.
    registry.delete("gen-move", include_deleting=True)
    bot_g2 = registry.create("GenMove", repo, bot_id="gen-move")
    assert bot_g2.generation != gen1_snapshot.generation
    tasks.enqueue("gen-move", "Gen2 Task", "Work", task_id="t1", bot_generation=bot_g2.generation)
    tasks.mark_running("gen-move", "t1", worktree_path=wt_shared, branch="bot/gen-move/t1", daemon_session_id="d-g2")

    removed_by_stale: list[Path] = []
    wt_mgr_gen = WorktreeManager(tmp_path / "wt-gen")

    async def spy_remove(_repo: Path, path: Path, **_kw: object) -> None:
        removed_by_stale.append(path)

    wt_mgr_gen.remove = spy_remove  # type: ignore[method-assign]
    coord_gen = BotCoordinator(registry=registry, tasks=tasks, worktrees=wt_mgr_gen, store_root=custom_store)
    await coord_gen._safe_remove_launch_worktree(
        gen1_snapshot,
        "t1",
        "stale-claim",
        WorktreeInfo(path=wt_shared, branch="bot/gen-move/t1", base_ref="HEAD", repo_root=repo, branch_created=True),
    )
    assert removed_by_stale == []

    # Locked previous session refuses workspace move instead of leaving an orphaned `mode="bot"` session.
    repo_move = tmp_path / "repo-move"
    _init_git_repo(repo_move)
    move_store = SessionPersistenceMixin(workspace=repo, root=custom_store)
    await move_store.append("locked-bot-sess", "r1", UserMessage(content="active"))
    move_store.set_mode("locked-bot-sess", MODE_BOT, bot_id=bot_g2.bot_id)
    coord_gen.update_bot(bot_g2.bot_id, session_id="locked-bot-sess")
    held_lock = SingletonLock(move_store.session_dir("locked-bot-sess") / LOCK_FILE)
    assert held_lock.acquire() is True
    try:
        with pytest.raises(ConfigurationError, match="locked"):
            coord_gen.update_bot(bot_g2.bot_id, workspace=repo_move)
        # Bot workspace stayed unchanged and session remains owned until unlocked.
        assert registry.get(bot_g2.bot_id).workspace == repo.resolve()
        assert move_store.session_mode("locked-bot-sess") == MODE_BOT
    finally:
        held_lock.release()

    # 6. Round 12 regressions:
    #    - Invalid workspace / concurrency update MUST NOT detach the previous session before failing validation.
    with pytest.raises(ConfigurationError):
        coord_gen.update_bot(bot_g2.bot_id, workspace=tmp_path / "does-not-exist")
    assert move_store.session_mode("locked-bot-sess") == MODE_BOT
    assert move_store.session_bot_id("locked-bot-sess") == bot_g2.bot_id
    with pytest.raises(ConfigurationError):
        coord_gen.update_bot(bot_g2.bot_id, workspace=repo_move, max_concurrency=999)
    assert move_store.session_mode("locked-bot-sess") == MODE_BOT

    #    - Pre-attach stale rollback (`daemon_session_id=None`) MUST NOT remove an already-attached/dispatched task.
    assert (
        coord_gen._can_cleanup_launch_worktree(
            bot_g2.bot_id,
            bot_g2.generation,
            "t1",
            "stale-claim-token",
            wt_shared,
            daemon_session_id=None,
        )
        is False
    )

    #    - Cancelling a task waiting on `_hold_teardown_fence` MUST NOT leak the OS lock.
    blocker = coord_gen._teardown_lock(bot_g2.bot_id)
    assert blocker.acquire(wait=0.0) is True
    try:

        async def _wait_fence() -> None:
            async with coord_gen._hold_teardown_fence(bot_g2.bot_id, timeout=5.0):
                pass

        waiter = asyncio.create_task(_wait_fence())
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    finally:
        blocker.release()
    # Lock must be immediately re-acquirable with zero leak.
    async with coord_gen._hold_teardown_fence(bot_g2.bot_id, timeout=0.5):
        pass

    await coord_gen.aclose()


@pytest.mark.parametrize("attached", [False, True])
async def test_launch_cancellation_writes_the_ledger_off_loop(tmp_path: Path, monkeypatch, attached: bool):
    import threading

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Launch", repo, bot_id="launch", max_concurrency=2)
    for task_id in ("t1", "t2"):
        tasks.enqueue("launch", task_id, "Work", task_id=task_id, bot_generation=bot.generation)

    loop_thread = threading.get_ident()
    started = asyncio.Event()
    mark_cancelled = tasks.mark_cancelled
    release_claim = tasks.release_claim

    def observe_cancel(*args: Any, **kwargs: Any) -> Any:
        assert threading.get_ident() != loop_thread
        return mark_cancelled(*args, **kwargs)

    def observe_release(*args: Any, **kwargs: Any) -> Any:
        assert threading.get_ident() != loop_thread
        return release_claim(*args, **kwargs)

    monkeypatch.setattr(tasks, "mark_cancelled", observe_cancel)
    monkeypatch.setattr(tasks, "release_claim", observe_release)

    async def pause() -> None:
        started.set()
        await asyncio.Future()

    async def spawn(wt_path: Path, **_kwargs: Any) -> DaemonInfo:
        if not attached:
            await pause()
        return DaemonInfo(session_id="d-1", workspace=str(wt_path), status="working")

    async def dispatch(*_args: Any) -> None:
        await pause()

    async def stop(_sid: str, **_kwargs: Any) -> str:
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        spawn_worker=spawn,
        stop_worker=stop,
        dispatch_prompt=dispatch,
    )
    launch = asyncio.create_task(coord.schedule("launch"))
    try:
        await asyncio.wait_for(started.wait(), 5.0)
    finally:
        launch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await launch
    assert tasks.get_task("launch", "t1").status == ("cancelled" if attached else "pending")
    assert tasks.get_task("launch", "t2").status == "pending", "the unused claim was also released"
    await coord.aclose()


async def test_a_recreated_bot_and_a_relaunch_never_inherit_an_earlier_launchs_worktree(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    gen1 = registry.create("Scoper", repo, bot_id="scoper", max_concurrency=2)

    spawned: list[Path] = []

    async def fake_spawn(
        wt_path: Path,
        *,
        name: str,
        title: str,
        permission: str,
        model: str | None = None,
        effort: str | None = None,
        parent_session_id: str | None = None,
        result_file: str | None = None,
    ) -> DaemonInfo:
        del title, permission, model, effort, parent_session_id, result_file
        spawned.append(wt_path)
        return DaemonInfo(session_id=f"d-{len(spawned)}", name=name, workspace=str(wt_path), status="working")

    async def fake_stop(_sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
    )

    # Generation 1 launches t1 and its worker commits to the task's branch.
    tasks.enqueue("scoper", "Task", "Do it", task_id="t1", bot_generation=gen1.generation)
    assert [t.task_id for t in await coord.schedule("scoper")] == ["t1"]
    first = tasks.get_task("scoper", "t1")
    assert first.worktree_path is not None and first.branch
    (first.worktree_path / "gen1.txt").write_text("gen1\n", encoding="utf-8")
    subprocess.run(["git", "add", "gen1.txt"], cwd=first.worktree_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "gen1 work"], cwd=first.worktree_path, check=True, capture_output=True)

    # The Bot is deleted without cleaning its worktree and recreated under the same id; the new generation submits
    # the same task id. It neither trips over the leftover directory nor inherits the old branch.
    registry.delete("scoper")
    tasks.delete_bot_tasks("scoper", expected_generation=gen1.generation)
    gen2 = registry.create("Scoper", repo, bot_id="scoper", max_concurrency=2)
    tasks.enqueue("scoper", "Task again", "Do it again", task_id="t1", bot_generation=gen2.generation)
    assert [t.task_id for t in await coord.schedule("scoper")] == ["t1"]
    second = tasks.get_task("scoper", "t1")
    assert second.worktree_path is not None and second.branch != first.branch
    assert second.worktree_path != first.worktree_path
    assert first.worktree_path.is_dir(), "the old generation's worktree was left alone"
    assert not (second.worktree_path / "gen1.txt").exists(), "the new generation started from base_ref"

    # A relaunch of one task in one generation starts in a directory of its own, even when the previous attempt
    # could not remove what it created.
    tasks.enqueue("scoper", "Relaunch", "Do it", task_id="t2", bot_generation=gen2.generation)
    entered = asyncio.Event()
    cleanup_attempted = asyncio.Event()
    leaked: list[Path] = []
    original_remove = worktrees.remove

    async def blocking_spawn(wt_path: Path, **_kwargs: Any) -> DaemonInfo:
        leaked.append(wt_path)
        entered.set()
        await asyncio.sleep(30)
        return DaemonInfo(session_id="never", workspace=str(wt_path), status="working")

    async def failing_remove(*_a: object, **_kw: object) -> None:
        cleanup_attempted.set()
        raise OSError("worktree busy")

    coord._spawn_worker = blocking_spawn  # type: ignore[method-assign]
    worktrees.remove = failing_remove  # type: ignore[method-assign]
    cancelled = asyncio.create_task(coord.schedule("scoper"))
    await entered.wait()
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    await asyncio.wait_for(cleanup_attempted.wait(), 5)
    worktrees.remove = original_remove  # type: ignore[method-assign]
    coord._spawn_worker = fake_spawn  # type: ignore[method-assign]
    assert tasks.get_task("scoper", "t2").status == "pending"
    assert leaked and leaked[0].is_dir(), "the attempt that could not clean up left its worktree behind"

    assert [t.task_id for t in await coord.schedule("scoper")] == ["t2"]
    third = tasks.get_task("scoper", "t2")
    assert third.worktree_path is not None and third.worktree_path != leaked[0]
    assert leaked[0].is_dir(), "the relaunch left the previous attempt's worktree alone"
    await coord.aclose()


async def test_a_scoped_coordinator_override_wins_over_the_process_shared_one(tmp_path: Path):
    from zettcode.sdk import bot_runner as bot_runner_mod

    def _coordinator(name: str) -> BotCoordinator:
        return BotCoordinator(
            registry=BotRegistry(tmp_path / f"{name}-bots.json"),
            tasks=BotTaskStore(tmp_path / f"{name}-tasks"),
        )

    async def _lookup() -> object:
        return bot_runner_mod.get_default_coordinator()

    shared = _coordinator("shared")
    own = _coordinator("own")
    previous = bot_runner_mod._DEFAULT_COORDINATOR
    bot_runner_mod.set_default_coordinator(shared)
    try:
        assert bot_runner_mod.get_default_coordinator() is shared
        started_outside = asyncio.create_task(_lookup())
        with bot_runner_mod.use_bot_coordinator(own):
            assert bot_runner_mod.get_default_coordinator() is own
            assert await asyncio.create_task(_lookup()) is own, "a task started inside sees the override"
            with bot_runner_mod.use_bot_coordinator(None):
                assert bot_runner_mod.get_default_coordinator() is shared
        assert bot_runner_mod.get_default_coordinator() is shared, "the override ended with the block"
        assert await started_outside is shared, "a task started outside never sees it"
    finally:
        if previous is None:
            bot_runner_mod.reset_default_coordinator()
        else:
            bot_runner_mod.set_default_coordinator(previous)


def test_the_in_memory_worker_check_never_touches_the_disk(tmp_path: Path):
    def _coordinator(name: str) -> BotCoordinator:
        return BotCoordinator(
            registry=BotRegistry(tmp_path / f"{name}-bots.json"),
            tasks=BotTaskStore(tmp_path / f"{name}-tasks"),
        )

    def _forbidden(*_a: object, **_kw: object) -> dict[str, tuple[str, str]]:
        raise AssertionError("the in-memory check must not refresh from disk")

    # With nothing tracked it answers no without loading the ledgers.
    fresh = _coordinator("fresh")
    fresh._ensure_active_daemons = _forbidden  # type: ignore[method-assign]
    assert fresh.is_known_active_worker("d-1") is False
    assert fresh.is_known_active_worker(None) is False

    coord = _coordinator("tracked")
    coord._track_daemon("d-1", "bot-a", "t1")
    coord._ensure_active_daemons = _forbidden  # type: ignore[method-assign]
    assert coord.is_known_active_worker("d-1") is True
    assert coord.is_known_active_worker("d-2") is False
    coord._untrack_daemon("d-1")
    assert coord.is_known_active_worker("d-1") is False

    # The full check is the one that may refresh from disk; the in-memory one is what a synchronous receipt can ask.
    with pytest.raises(AssertionError):
        coord.is_active_worker("d-2")


async def test_a_claim_lease_is_renewed_when_its_launch_begins(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    now = [1_000.0]
    tasks = BotTaskStore(tmp_path / "tasks", clock=lambda: now[0])
    bot = registry.create("Lease", repo, bot_id="lease", max_concurrency=2)
    spawned: list[str] = []
    dispatched: list[str] = []

    async def fake_spawn(wt_path: Path, **_kw: Any) -> DaemonInfo:
        spawned.append(str(wt_path))
        return DaemonInfo(session_id=f"d-{len(spawned)}", workspace=str(wt_path), status="working")

    async def slow_first_dispatch(sid: str, _bot_sid: str | None, _prompt: str) -> None:
        if not dispatched:
            now[0] += 70.0  # the first launch's dispatch outlasts the batch's shared 60 s lease
        dispatched.append(sid)

    async def fake_stop(_sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        dispatch_prompt=slow_first_dispatch,
    )
    tasks.enqueue("lease", "A", "a", task_id="ta", bot_generation=bot.generation)
    tasks.enqueue("lease", "B", "b", task_id="tb", bot_generation=bot.generation)
    started = await coord.schedule("lease")
    assert sorted(t.task_id for t in started) == ["ta", "tb"], "the late launch kept its lease"
    assert all(tasks.get_task("lease", tid).dispatched for tid in ("ta", "tb"))
    await coord.aclose()


async def test_a_launch_whose_lease_expired_fails_the_task_and_tells_the_bot(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    now = [1_000.0]
    tasks = BotTaskStore(tmp_path / "tasks", clock=lambda: now[0])
    bot = registry.create("Lease", repo, bot_id="lease")
    stopped: list[str] = []
    wakeups: list[str] = []

    async def slow_spawn(wt_path: Path, **_kw: Any) -> DaemonInfo:
        now[0] += 70.0  # this launch alone outlasts its own 60 s lease
        return DaemonInfo(session_id="d-slow", workspace=str(wt_path), status="working")

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    async def notify(_bot: Any, text: str) -> None:
        wakeups.append(text)

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        spawn_worker=slow_spawn,
        stop_worker=fake_stop,
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=notify,
    )
    tasks.enqueue("lease", "A", "a", task_id="ta", bot_generation=bot.generation)
    assert await coord.schedule("lease") == []
    task = tasks.get_task("lease", "ta")
    assert task.status == "failed" and "lease expired" in task.error
    assert stopped == ["d-slow"], "the worker it spawned was stopped"
    assert wakeups and "[Bot Task FAILED] ta:" in wakeups[0], "the Bot was told"
    assert tasks.counts("lease").running == 0, "the slot is free again"
    assert not list((tmp_path / "wt" / "lease").glob("ta-*")), "its worktree was removed"
    await coord.aclose()


async def test_cancelling_a_task_a_worker_attached_to_since_is_refused_and_retried(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Race", repo, bot_id="race")
    tasks.enqueue("race", "T", "P", task_id="t1", bot_generation=bot.generation)
    (claimed,) = tasks.claim_next_runnable("race", max_concurrency=1)
    token = claimed.claim_token or ""
    stopped: list[str] = []

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        list_workers=lambda: [],
        stop_worker=fake_stop,
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
    )
    real_mark_cancelled = tasks.mark_cancelled

    def racing_mark_cancelled(*args: Any, **kwargs: Any) -> Any:
        # Another process attaches and dispatches after the cancel read the task and before its CAS.
        tasks.attach_running(
            "race",
            "t1",
            claim_token=token,
            worktree_path=tmp_path / "wt" / "race" / "t1",
            branch="bot/race/t1",
            daemon_session_id="d-late",
        )
        tasks.confirm_dispatched("race", "t1", daemon_session_id="d-late", expected_bot_generation=bot.generation)
        return real_mark_cancelled(*args, **kwargs)

    tasks.mark_cancelled = racing_mark_cancelled  # type: ignore[method-assign]
    try:
        with pytest.raises(ConfigurationError, match="changed state concurrently"):
            await coord.cancel_task("race", "t1")
    finally:
        tasks.mark_cancelled = real_mark_cancelled  # type: ignore[method-assign]
    still = tasks.get_task("race", "t1")
    assert still.status == "running" and still.daemon_session_id == "d-late"
    assert stopped == [], "nobody stopped the daemon that attached since"

    cancelled = await coord.cancel_task("race", "t1")
    assert cancelled.status == "cancelled"
    assert stopped == ["d-late"], "the retry saw the daemon and stopped it"
    await coord.aclose()


async def test_moving_a_bot_with_a_new_session_detaches_the_old_workspace_session(tmp_path: Path):
    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.session_mode import MODE_BOT, MODE_GENERAL

    old_ws = tmp_path / "old"
    new_ws = tmp_path / "new"
    old_ws.mkdir()
    new_ws.mkdir()
    store_root = tmp_path / "store"
    old_store = SessionPersistenceMixin(workspace=old_ws, root=store_root)
    await old_store.append("old-sess", "r1", UserMessage(content="bot work"))
    old_store.set_mode("old-sess", MODE_BOT, bot_id="mover")
    registry = BotRegistry(tmp_path / "bots.json")
    coord = BotCoordinator(registry=registry, tasks=BotTaskStore(tmp_path / "tasks"), store_root=store_root)
    coord.create_bot("Mover", old_ws, bot_id="mover")
    coord.update_bot("mover", session_id="old-sess")

    moved = coord.update_bot("mover", workspace=new_ws, session_id="new-sess")
    assert moved.workspace == new_ws.resolve() and moved.session_id == "new-sess"
    assert old_store.session_mode("old-sess") == MODE_GENERAL, "the old workspace's session is no longer the Bot's"
    assert old_store.session_bot_id("old-sess") is None


async def test_a_scheduling_failure_after_a_committed_change_keeps_its_notification(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Sched", repo, bot_id="sched")
    wakeups: list[str] = []

    async def notify(_bot: Any, text: str) -> None:
        wakeups.append(text)

    async def fake_stop(_sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        stop_worker=fake_stop,
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=notify,
    )
    tasks.enqueue("sched", "Done", "P", task_id="t1", bot_generation=bot.generation)
    tasks.mark_running(
        "sched", "t1", worktree_path=tmp_path / "wt" / "sched" / "t1", branch="b", daemon_session_id="d-1"
    )
    tasks.enqueue("sched", "Next", "P", task_id="t2", bot_generation=bot.generation)

    async def failing_schedule(_bot_id: str) -> list[Any]:
        raise OSError("ledger lock timed out")

    coord._schedule_locked = failing_schedule  # type: ignore[method-assign]
    finished = await coord.handle_worker_message("d-1", "all done")
    assert finished is not None and finished.status == "completed", "the committed completion stands"
    assert wakeups and "[Bot Task COMPLETED] t1:" in wakeups[0], "and the Bot was told"
    assert tasks.get_task("sched", "t2").status == "pending"
    await coord.aclose()


@pytest.mark.parametrize("cancel_during_write", [False, True])
async def test_worker_reply_finishes_after_handler_cancellation(tmp_path: Path, monkeypatch, cancel_during_write: bool):
    import threading

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Finish", repo, bot_id="finish", max_concurrency=1)
    tasks.enqueue("finish", "Done", "P", task_id="t1", bot_generation=bot.generation)
    tasks.mark_running("finish", "t1", worktree_path=repo, branch="b", daemon_session_id="d-1")
    tasks.enqueue("finish", "Next", "P", task_id="t2", bot_generation=bot.generation)

    reached_gate = asyncio.Event()
    allow_write_return = threading.Event()
    allow_stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    stopped: list[str] = []
    wakeups: list[str] = []
    changes_after_wakeup: list[str] = []
    mark_failed = tasks.mark_failed
    find_by_daemon = tasks.find_by_daemon
    loop_thread = threading.get_ident()

    def find_off_loop(sid: str):
        assert threading.get_ident() != loop_thread
        return find_by_daemon(sid)

    def unexpected_cache_scan():
        pytest.fail("handling a cold worker reply should not initialize the running-worker cache")

    monkeypatch.setattr(tasks, "find_by_daemon", find_off_loop)
    monkeypatch.setattr(tasks, "list_running_daemons", unexpected_cache_scan)

    def gated_mark_failed(*args: Any, **kwargs: Any) -> Any:
        finished = mark_failed(*args, **kwargs)
        loop.call_soon_threadsafe(reached_gate.set)
        if not allow_write_return.wait(5.0):
            raise TimeoutError("test did not release ledger write")
        return finished

    if cancel_during_write:
        monkeypatch.setattr(tasks, "mark_failed", gated_mark_failed)

    async def gated_stop(sid: str, **_kwargs: Any) -> str:
        if not cancel_during_write:
            reached_gate.set()
            await allow_stop.wait()
        stopped.append(sid)
        return "stopped"

    async def spawn(wt_path: Path, **_kwargs: Any) -> DaemonInfo:
        return DaemonInfo(session_id="d-2", workspace=str(wt_path), status="working")

    async def notify(_bot: Any, text: str) -> None:
        wakeups.append(text)

    def on_change(bot_id: str) -> None:
        if wakeups:
            changes_after_wakeup.append(bot_id)

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        spawn_worker=spawn,
        stop_worker=gated_stop,
        dispatch_prompt=lambda *_args: asyncio.sleep(0),
        notify_bot=notify,
        on_change=on_change,
    )
    handler = asyncio.create_task(coord.handle_worker_message("d-1", "Result", failed=cancel_during_write))
    expected_status = "failed" if cancel_during_write else "completed"
    try:
        await asyncio.wait_for(reached_gate.wait(), 5.0)
        assert tasks.get_task("finish", "t1").status == expected_status
        handler.cancel()
        await asyncio.sleep(0)  # Deliver cancellation before letting the finalizer proceed.
    finally:
        allow_write_return.set()
        allow_stop.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(handler, 5.0)
    await coord.aclose()
    assert stopped == ["d-1"]
    assert not coord.is_known_active_worker("d-1")
    assert tasks.get_task("finish", "t2").dispatched
    assert len(wakeups) == 1 and f"[Bot Task {expected_status.upper()}] t1:" in wakeups[0]
    assert changes_after_wakeup == ["finish"]


async def test_a_base_ref_git_would_read_as_an_option_is_refused(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    manager = WorktreeManager(root=tmp_path / "worktrees")
    with pytest.raises(WorktreeError, match="base ref"):
        await manager.create("bot-a", "t-1", repo, base_ref="--detach")


async def test_a_leftover_directory_that_is_no_worktree_is_removed(tmp_path: Path):
    import shutil

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    manager = WorktreeManager(root=tmp_path / "worktrees")
    wt = await manager.create("bot-a", "t-1", repo, generation="g1", attempt="a" * 32)

    # The registration is pruned out of band (a recreated repository, a hand-run `git worktree prune`): what is
    # left is a plain directory, and removing it must not fail.
    shutil.rmtree(repo / ".git" / "worktrees" / wt.path.name)
    await manager.remove(repo, wt.path)
    assert not wt.path.exists()

    # The workspace is no longer a repository at all: there is nothing to ask git, and the directory still goes.
    wt2 = await manager.create("bot-a", "t-2", repo, generation="g1", attempt="b" * 32)
    await manager.remove(tmp_path / "not-a-repo", wt2.path)
    assert not wt2.path.exists()


def test_a_malformed_bot_id_and_an_undecodable_file_are_handled(tmp_path: Path):
    tasks = BotTaskStore(tmp_path / "tasks")
    with pytest.raises(BotNotFoundError):
        tasks.enqueue("bad id", "T", "P")

    (tmp_path / "tasks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tasks" / "b.json").write_bytes(b"\xff\xfe{not json")
    assert tasks.list_tasks("b") == []
    assert list((tmp_path / "tasks").glob("b.json.corrupt.*")), "the undecodable ledger was backed up"

    registry = BotRegistry(tmp_path / "bots.json")
    (tmp_path / "bots.json").write_bytes(b"\xff\xfe{not json")
    assert registry.list() == []
    assert list(tmp_path.glob("bots.json.corrupt.*")), "the undecodable registry was backed up"


async def test_deleting_a_bot_never_stops_another_bots_legacy_fallback_worker(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot_a = registry.create("A", repo, bot_id="a")
    registry.create("A-B", repo, bot_id="a-b")
    # A legacy task of Bot `a` whose worker was named `bot-a-b-t1` — the name Bot `a-b`'s own task `t1` would have.
    tasks.enqueue("a", "T", "P", task_id="b-t1", bot_generation=bot_a.generation)

    live = [
        DaemonInfo(
            session_id="d-mine", name="bot-a-b-t1", workspace=str(tmp_path / "wt" / "a" / "b-t1"), status="working"
        ),
        DaemonInfo(
            session_id="d-theirs", name="bot-a-b-t1", workspace=str(tmp_path / "wt" / "a-b" / "t1"), status="working"
        ),
    ]
    stopped: list[str] = []

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        list_workers=lambda: list(live),
        stop_worker=fake_stop,
    )
    await coord.delete_bot("a")
    assert stopped == ["d-mine"], "only the worker inside this Bot's own worktrees was stopped"
    assert registry.find("a-b") is not None
    await coord.aclose()


async def test_a_pre_attach_rollback_cleans_up_while_a_teardown_holds_the_fence(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Roll", repo, bot_id="roll")
    tasks.enqueue("roll", "T", "P", task_id="t1", bot_generation=bot.generation)
    (claimed,) = tasks.claim_next_runnable("roll", max_concurrency=1)
    token = claimed.claim_token or ""
    worktree = await worktrees.create("roll", "t1", repo, generation=bot.generation, attempt=token)

    coord = BotCoordinator(registry=registry, tasks=tasks, worktrees=worktrees)
    blocker = coord._teardown_lock("roll")
    assert blocker.acquire(wait=0.0) is True
    try:
        await coord._safe_remove_launch_worktree(bot, "t1", token, worktree, daemon_session_id=None)
    finally:
        blocker.release()
    assert not worktree.path.exists(), "a launch that never attached does not wait for the fence"


def test_task_store_result_paths_stay_inside_results_dir(tmp_path: Path):
    store = BotTaskStore(tmp_path / "tasks")
    assert store.results_dir == (tmp_path / "bot-results").resolve()
    explicit = BotTaskStore(tmp_path / "tasks", results_dir=tmp_path / "results")
    assert explicit.results_dir == (tmp_path / "results").resolve()

    path = store.result_path("bot-1", "t1", "token-1")
    assert path.is_relative_to(store.results_dir)
    with pytest.raises(ConfigurationError):
        store.result_path("bot-1", "t1", "../escape")
    with pytest.raises(ConfigurationError):
        store.result_path("bot-1", "bad/task", "token-1")
    with pytest.raises(BotNotFoundError):
        store.result_path("bad id", "t1", "token-1")


async def test_tasks_queue_while_unhosted_and_a_bound_client_dispatches_directly(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")

    spawned: list[tuple[Path, dict[str, Any]]] = []
    stopped: list[str] = []
    live: dict[str, DaemonInfo] = {}

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        info = DaemonInfo(
            session_id=f"d-{len(spawned) + 1}",
            workspace=str(workspace),
            status="working",
            name=str(kwargs.get("name", "")),
        )
        spawned.append((workspace, kwargs))
        live[info.session_id] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        live.pop(sid, None)
        return "stopped"

    wakeups: list[tuple[str, str]] = []

    async def notify(bot: Any, text: str) -> None:
        wakeups.append((bot.bot_id, text))

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live.values()),
    )
    bot = coord.create_bot("Hosted", repo, bot_id="hosted", session_id="bot-sess-1", max_concurrency=1)
    queued = await coord.submit_task(bot.bot_id, "Queued", "Do the thing", task_id="t1")
    assert queued.status == "pending", "nothing starts while the Bot session is not hosted"
    assert spawned == []
    assert await coord.schedule(bot.bot_id) == []

    client = _FakeClient(bot.session_id or "")
    coord.bind_host(bot_client=lambda record: client if record.bot_id == bot.bot_id else None, notify_bot=notify)
    assert coord.hosted(bot)
    started = await coord.schedule(bot.bot_id)
    assert [t.task_id for t in started] == ["t1"]
    running = tasks.get_task(bot.bot_id, "t1")
    assert running.status == "running" and running.daemon_session_id == "d-1"
    assert len(spawned) == 1
    workspace, kwargs = spawned[0]
    assert workspace == running.worktree_path
    assert kwargs["parent_session_id"] == bot.session_id, "a client-hosted worker carries the Bot session as parent"
    assert kwargs["result_file"] == running.result_path
    result_path = Path(str(kwargs["result_file"]))
    assert result_path.is_relative_to(tasks.results_dir)
    assert len(client.sent) == 1
    target, text, direct, mode = client.sent[0]
    assert target == "d-1"
    assert direct is True
    assert mode == "followup"
    assert "Do the thing" in text
    assert wakeups == []

    coord.bind_host()
    assert not coord.hosted(bot), "binding no host clears the Bot client"
    await coord.aclose()


async def test_a_bot_that_stops_being_hosted_mid_launch_returns_the_task_to_pending(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Flapping", repo, bot_id="flap", session_id="bot-sess-2", max_concurrency=1)

    available = [True]
    unhost_on_spawn = [True]
    client = _FakeClient(bot.session_id or "")
    created: list[Path] = []
    spawned: list[str] = []
    stopped: list[str] = []
    live: dict[str, DaemonInfo] = {}

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        del kwargs
        created.append(workspace)
        if unhost_on_spawn[0]:
            available[0] = False
            unhost_on_spawn[0] = False
        info = DaemonInfo(session_id=f"d-{len(spawned) + 1}", workspace=str(workspace), status="working")
        spawned.append(info.session_id)
        live[info.session_id] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        live.pop(sid, None)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live.values()),
        bot_client=lambda record: client if available[0] and record.bot_id == bot.bot_id else None,
    )
    task = await coord.submit_task(bot.bot_id, "Flappy", "Do it", task_id="t1")
    assert task.status == "pending", "an unhosted launch returns the task to pending instead of failing it"
    assert task.error == "" and task.claim_token is None and task.worktree_path is None
    assert spawned == ["d-1"]
    assert stopped == ["d-1"], "the spawned worker was stopped"
    assert client.sent == []
    assert created and not created[0].exists(), "the launch worktree was removed"

    available[0] = True
    started = await coord.schedule(bot.bot_id)
    assert [t.task_id for t in started] == ["t1"]
    assert tasks.get_task(bot.bot_id, "t1").status == "running"
    assert len(client.sent) == 1 and client.sent[0][2] is True
    await coord.aclose()


async def test_the_default_notifier_buffers_wakeups_and_delivery_requires_a_notifier(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Buf", repo, bot_id="buf", session_id="bot-sess")
    coord = BotCoordinator(registry=registry, tasks=tasks, worktrees=WorktreeManager(tmp_path / "wt"))

    await coord._safe_notify(bot, "No notifier wakeup")
    assert await asyncio.to_thread(coord.pending_wakeups, bot.bot_id) == ["No notifier wakeup"]
    assert await coord.deliver_pending_wakeups(bot.bot_id) == 0
    assert await asyncio.to_thread(coord.pending_wakeups, bot.bot_id) == ["No notifier wakeup"]

    async def failing_notify(_bot: Any, _text: str) -> None:
        raise RuntimeError("host unavailable")

    coord.bind_host(notify_bot=failing_notify)
    await coord._safe_notify(bot, "Failed notifier wakeup")
    assert await asyncio.to_thread(coord.pending_wakeups, bot.bot_id) == [
        "No notifier wakeup",
        "Failed notifier wakeup",
    ]

    delivered: list[str] = []

    async def good_notify(_bot: Any, text: str) -> None:
        delivered.append(text)

    coord.bind_host(notify_bot=good_notify)
    assert await coord.deliver_pending_wakeups(bot.bot_id) == 2
    assert delivered == ["No notifier wakeup", "Failed notifier wakeup"]
    assert await asyncio.to_thread(coord.pending_wakeups, bot.bot_id) == []
    await coord.aclose()


@pytest.mark.parametrize("worker_state", ["idle", "dead"])
@pytest.mark.parametrize("result_status", ["completed", "failed"])
async def test_reconcile_applies_a_result_file_for_an_idle_or_dead_worker(
    tmp_path: Path, worker_state: str, result_status: str
):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Result", repo, bot_id="result", session_id="bot-sess", max_concurrency=1)
    tasks.enqueue("result", "Finished", "Work", task_id="t1", bot_generation=bot.generation)
    (claimed,) = tasks.claim_next_runnable("result", max_concurrency=1)
    token = claimed.claim_token or ""
    result_path = tasks.result_path("result", "t1", token)
    attached = tasks.attach_running(
        "result",
        "t1",
        claim_token=token,
        worktree_path=tmp_path / "wt" / "result" / "t1",
        branch="bot/result/t1",
        daemon_session_id="d-done",
        result_path=str(result_path),
    )
    assert attached is not None and attached.result_path == str(result_path)
    tasks.confirm_dispatched("result", "t1", daemon_session_id="d-done", expected_bot_generation=bot.generation)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_text = "All done and tests pass." if result_status == "completed" else "The turn failed: tests broke"
    result_path.write_text(
        json.dumps(
            {
                "status": result_status,
                "text": result_text,
                "daemon_session_id": "d-done",
                "sender_id": bot.session_id,
                "finished_at": 1.0,
            }
        ),
        encoding="utf-8",
    )

    live = [DaemonInfo(session_id="d-done", workspace=str(repo), status="idle")] if worker_state == "idle" else []
    stopped: list[str] = []
    wakeups: list[str] = []

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    async def notify(_bot: Any, text: str) -> None:
        wakeups.append(text)

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        stop_worker=fake_stop,
        list_workers=lambda: list(live),
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=notify,
    )
    reconciled = await coord.reconcile("result")
    assert [t.task_id for t in reconciled] == ["t1"]
    finished = tasks.get_task("result", "t1")
    assert finished.status == result_status
    if result_status == "completed":
        assert "All done" in finished.summary
        assert any("[Bot Task COMPLETED] t1:" in text for text in wakeups)
    else:
        assert "tests broke" in finished.error
        assert any("[Bot Task FAILED] t1:" in text for text in wakeups)
    assert not result_path.exists(), "the applied result file was deleted"
    assert stopped == (["d-done"] if worker_state == "idle" else [])
    await coord.aclose()


async def test_reconcile_skips_a_bot_with_no_host(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Offline", repo, bot_id="offline", session_id="bot-sess", max_concurrency=1)
    tasks.enqueue("offline", "Stuck", "Work", task_id="t1", bot_generation=bot.generation)
    tasks.mark_running(
        "offline",
        "t1",
        worktree_path=tmp_path / "wt" / "offline" / "t1",
        branch="bot/offline/t1",
        daemon_session_id="d-dead",
    )
    stopped: list[str] = []

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        stop_worker=fake_stop,
        list_workers=lambda: [],
    )
    assert coord.hosted(bot) is False
    assert await coord.reconcile(bot.bot_id) == []
    assert await coord.reconcile_all() == {}
    assert tasks.get_task("offline", "t1").status == "running"
    assert stopped == []

    queued = await coord.submit_task(bot.bot_id, "Queued", "Later", task_id="t2")
    assert queued.status == "pending"
    assert stopped == []
    await coord.aclose()


async def test_an_unhosted_launch_whose_worker_cannot_be_stopped_records_it_and_fails_the_task(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Stuck", repo, bot_id="stuck", session_id="bot-sess-3", max_concurrency=1)

    available = [True]
    client = _FakeClient(bot.session_id or "")
    live: dict[str, DaemonInfo] = {}
    stopped: list[str] = []
    refuse_stop = [True]

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        del kwargs
        available[0] = False
        info = DaemonInfo(session_id="d-1", workspace=str(workspace), status="working")
        live[info.session_id] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        if refuse_stop[0]:
            refuse_stop[0] = False
            raise RuntimeError("worker refuses to stop")
        stopped.append(sid)
        live.pop(sid, None)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live.values()),
        bot_client=lambda record: client if available[0] and record.bot_id == bot.bot_id else None,
    )
    task = await coord.submit_task(bot.bot_id, "Stuck", "Do it", task_id="t1")
    assert task.status == "failed", "a worker that cannot be stopped is recorded and its task failed, not forgotten"
    assert task.daemon_session_id == "d-1"
    assert task.worktree_path is not None and task.worktree_path.exists()
    assert "could not be stopped" in task.error
    assert "d-1" in live and stopped == []

    available[0] = True
    await coord.reconcile(bot.bot_id)
    assert stopped == ["d-1"], "reconcile stops a worker recorded on a task that already ended"
    await coord.aclose()


async def test_concurrent_resumes_deliver_each_wakeup_once(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Dup", repo, bot_id="dup", session_id="bot-sess")
    coord = BotCoordinator(registry=registry, tasks=tasks, worktrees=WorktreeManager(tmp_path / "wt"))
    for text in ("first", "second", "third"):
        await coord._safe_notify(bot, text)

    delivered: list[str] = []

    async def slow_notify(_bot: Any, text: str) -> None:
        await asyncio.sleep(0.02)
        delivered.append(text)

    coord.bind_host(notify_bot=slow_notify)
    counts = await asyncio.gather(coord.deliver_pending_wakeups(bot.bot_id), coord.deliver_pending_wakeups(bot.bot_id))
    assert sorted(delivered) == ["first", "second", "third"]
    assert sum(counts) == 3
    assert await asyncio.to_thread(coord.pending_wakeups, bot.bot_id) == []
    await coord.aclose()


async def test_a_completion_whose_wakeup_was_never_recorded_is_replayed_from_its_result_file(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Crash", repo, bot_id="crash", session_id="bot-sess", max_concurrency=1)
    for task_id, terminal in (("t1", "completed"), ("t2", "cancelled")):
        tasks.enqueue("crash", task_id, "Work", task_id=task_id, bot_generation=bot.generation)
        (claimed,) = tasks.claim_next_runnable("crash", max_concurrency=1)
        token = claimed.claim_token or ""
        result_path = tasks.result_path("crash", task_id, token)
        daemon_id = f"d-{task_id}"
        tasks.attach_running(
            "crash",
            task_id,
            claim_token=token,
            worktree_path=tmp_path / "wt" / task_id,
            branch=f"bot/crash/{task_id}",
            daemon_session_id=daemon_id,
            result_path=str(result_path),
        )
        tasks.confirm_dispatched("crash", task_id, daemon_session_id=daemon_id, expected_bot_generation=bot.generation)
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(
            json.dumps(
                {
                    "status": "completed",
                    "text": "done",
                    "daemon_session_id": daemon_id,
                    "sender_id": bot.session_id,
                    "finished_at": 1.0,
                }
            ),
            encoding="utf-8",
        )
        # The terminal write landed; the process died before the wakeup was recorded.
        if terminal == "completed":
            tasks.mark_completed("crash", task_id, summary="done", expected_daemon_session_id=daemon_id)
        else:
            tasks.mark_cancelled("crash", task_id, reason="stop", expected_daemon_session_id=daemon_id)

    wakeups: list[str] = []

    async def notify(_bot: Any, text: str) -> None:
        wakeups.append(text)

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        list_workers=lambda: [],
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=notify,
    )
    assert await coord.reconcile("crash") == []
    assert len(wakeups) == 1 and "[Bot Task COMPLETED] t1:" in wakeups[0]
    assert not any((tasks.results_dir / "crash").iterdir()), "both result files are gone once handled"
    await coord.aclose()


async def test_reconcile_applies_a_result_for_a_working_worker_and_drops_stale_files(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Mixed", repo, bot_id="mixed", session_id="bot-sess", max_concurrency=3)
    for task_id in ("t1", "t2", "t3"):
        tasks.enqueue("mixed", task_id, "Work", task_id=task_id, bot_generation=bot.generation)
    claimed = tasks.claim_next_runnable("mixed", max_concurrency=3)
    assert len(claimed) == 3
    paths: dict[str, Path] = {}
    for task in claimed:
        token = task.claim_token or ""
        path = tasks.result_path("mixed", task.task_id, token)
        daemon_id = f"d-{task.task_id}"
        tasks.attach_running(
            "mixed",
            task.task_id,
            claim_token=token,
            worktree_path=tmp_path / "wt" / task.task_id,
            branch=f"bot/mixed/{task.task_id}",
            daemon_session_id=daemon_id,
            result_path=str(path),
        )
        tasks.confirm_dispatched(
            "mixed", task.task_id, daemon_session_id=daemon_id, expected_bot_generation=bot.generation
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        paths[task.task_id] = path
    paths["t1"].write_text(
        json.dumps(
            {
                "status": "completed",
                "text": "done",
                "daemon_session_id": "d-t1",
                "sender_id": bot.session_id,
                "finished_at": 1.0,
            }
        ),
        encoding="utf-8",
    )
    paths["t2"].write_text(
        json.dumps(
            {
                "status": "completed",
                "text": "other",
                "daemon_session_id": "someone-else",
                "sender_id": bot.session_id,
                "finished_at": 1.0,
            }
        ),
        encoding="utf-8",
    )
    paths["t3"].write_text("{not json", encoding="utf-8")

    live = [
        DaemonInfo(session_id=f"d-{task_id}", workspace=str(repo), status="working") for task_id in ("t1", "t2", "t3")
    ]
    stopped: list[str] = []
    wakeups: list[str] = []

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    async def notify(_bot: Any, text: str) -> None:
        wakeups.append(text)

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        stop_worker=fake_stop,
        list_workers=lambda: list(live),
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=notify,
    )
    reconciled = await coord.reconcile("mixed")
    assert [t.task_id for t in reconciled] == ["t1"]
    assert tasks.get_task("mixed", "t1").status == "completed"
    assert stopped == ["d-t1"], "a worker that already reported is stopped even though it was working again"
    assert not paths["t1"].exists()
    assert not paths["t2"].exists() and not paths["t3"].exists(), "results that can never apply are removed"
    assert tasks.get_task("mixed", "t2").status == "running"
    assert tasks.get_task("mixed", "t3").status == "running"
    assert len(wakeups) == 1
    await coord.aclose()


def test_prime_worker_cache_tracks_workers_from_the_ledger(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Primed", repo, bot_id="primed", session_id="bot-sess", max_concurrency=1)
    tasks.enqueue("primed", "Running", "Work", task_id="t1", bot_generation=bot.generation)
    tasks.mark_running("primed", "t1", worktree_path=tmp_path / "wt", branch="bot/primed/t1", daemon_session_id="d-old")
    coord = BotCoordinator(registry=registry, tasks=tasks, worktrees=WorktreeManager(tmp_path / "wt"))

    assert coord.is_known_active_worker("d-old") is False
    assert coord.prime_worker_cache() == 1
    assert coord.is_known_active_worker("d-old") is True


def _running_task_with_result(tasks: BotTaskStore, bot: Any, task_id: str, daemon_id: str, payload: dict[str, Any]):
    """Enqueue, claim, attach and dispatch one task, then write ``payload`` as its result file."""
    tasks.enqueue(bot.bot_id, task_id, "Work", task_id=task_id, bot_generation=bot.generation)
    (claimed,) = tasks.claim_next_runnable(bot.bot_id, max_concurrency=1)
    token = claimed.claim_token or ""
    result_path = tasks.result_path(bot.bot_id, task_id, token)
    tasks.attach_running(
        bot.bot_id,
        task_id,
        claim_token=token,
        worktree_path=result_path.parent / "wt" / task_id,
        branch=f"bot/{bot.bot_id}/{task_id}",
        daemon_session_id=daemon_id,
        result_path=str(result_path),
    )
    tasks.confirm_dispatched(bot.bot_id, task_id, daemon_session_id=daemon_id, expected_bot_generation=bot.generation)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    return result_path


async def test_a_replay_skips_a_finished_task_whose_wakeup_is_already_in_the_ledger(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Crash", repo, bot_id="crash", session_id="bot-sess", max_concurrency=1)
    result_path = _running_task_with_result(
        tasks,
        bot,
        "t1",
        "d-t1",
        {
            "status": "completed",
            "text": "done",
            "daemon_session_id": "d-t1",
            "sender_id": bot.session_id,
            "finished_at": 1.0,
        },
    )
    finished = tasks.mark_completed("crash", "t1", summary="done", expected_daemon_session_id="d-t1")
    assert finished is not None
    # The crash came after the wakeup was written and before it was delivered or the file was removed.
    recorded = "[Bot Task COMPLETED] t1: t1\nSummary: done"
    tasks.add_pending_wakeup("crash", recorded)

    wakeups: list[str] = []

    async def notify(_bot: Any, text: str) -> None:
        wakeups.append(text)

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        list_workers=lambda: [],
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=notify,
    )
    assert await coord.reconcile("crash") == []
    assert not result_path.exists(), "a wakeup that is already waiting is not written twice, and the file goes"
    assert await asyncio.to_thread(coord.pending_wakeups, "crash") == [recorded]
    assert await coord.deliver_pending_wakeups("crash") == 1
    assert wakeups == [recorded]
    await coord.aclose()


async def test_a_wakeup_the_ledger_cannot_forget_is_delivered_again_later_instead_of_raising(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Ack", repo, bot_id="ack", session_id="bot-sess")
    coord = BotCoordinator(registry=registry, tasks=tasks, worktrees=WorktreeManager(tmp_path / "wt"))

    delivered: list[str] = []

    async def notify(_bot: Any, text: str) -> None:
        delivered.append(text)

    def broken_ack(bot_id: str, text: str) -> bool:
        del bot_id, text
        raise OSError("ledger is read-only")

    coord.bind_host(notify_bot=notify)
    monkeypatch.setattr(tasks, "ack_pending_wakeup", broken_ack)

    text = "[Bot Task COMPLETED] t1: Done"
    assert await coord._safe_notify(bot, text) is True
    assert delivered == [text]
    assert await asyncio.to_thread(coord.pending_wakeups, bot.bot_id) == [text]
    assert await coord.deliver_pending_wakeups(bot.bot_id) == 1, "the forgotten wakeup is delivered again, not raised"
    await coord.aclose()


async def test_reconcile_stops_only_a_worker_whose_stop_was_recorded_as_failed(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Reuse", repo, bot_id="reuse", session_id="bot-sess", max_concurrency=2)
    for task_id in ("t1", "t2"):
        tasks.enqueue("reuse", task_id, "Work", task_id=task_id, bot_generation=bot.generation)
    for claimed in tasks.claim_next_runnable("reuse", max_concurrency=2):
        token = claimed.claim_token or ""
        tasks.attach_running(
            "reuse",
            claimed.task_id,
            claim_token=token,
            worktree_path=tmp_path / "wt" / claimed.task_id,
            branch=f"bot/reuse/{claimed.task_id}",
            daemon_session_id="d-old" if claimed.task_id == "t1" else "d-2",
        )
    tasks.mark_completed("reuse", "t1", summary="done", expected_daemon_session_id="d-old")
    tasks.mark_completed("reuse", "t2", summary="done", expected_daemon_session_id="d-2")
    assert tasks.flag_worker_stop_pending("reuse", "t2", daemon_session_id="d-2") is not None

    # ``d-old`` ended long ago; a session that merely reuses its id is somebody else's.
    live = [
        DaemonInfo(session_id="d-old", workspace=str(repo), status="working"),
        DaemonInfo(session_id="d-2", workspace=str(repo), status="working"),
    ]
    stopped: list[str] = []

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        stop_worker=fake_stop,
        list_workers=lambda: list(live),
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=lambda *_a: asyncio.sleep(0),
    )
    assert coord.needs_reconcile("reuse") is True
    await coord.reconcile("reuse")
    assert stopped == ["d-2"]
    assert tasks.get_task("reuse", "t1").stop_pending is False
    assert tasks.get_task("reuse", "t2").stop_pending is False
    assert coord.needs_reconcile("reuse") is False

    # A mark whose worker is gone is cleared too, so a later session with that id is never taken for it.
    tasks.flag_worker_stop_pending("reuse", "t2", daemon_session_id="d-2")
    live.pop()
    await coord.reconcile("reuse")
    assert stopped == ["d-2"]
    assert tasks.get_task("reuse", "t2").stop_pending is False
    await coord.aclose()


async def test_a_worker_reply_whose_stop_fails_marks_the_task_for_reconcile(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    live: dict[str, DaemonInfo] = {}
    stopped: list[str] = []
    refuse_stop = [True]

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        del kwargs
        info = DaemonInfo(session_id="d-1", workspace=str(workspace), status="working")
        live[info.session_id] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        if refuse_stop[0]:
            raise RuntimeError("worker refuses to stop")
        stopped.append(sid)
        live.pop(sid, None)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live.values()),
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=lambda *_a: asyncio.sleep(0),
    )
    bot = coord.create_bot("Reply", repo, bot_id="reply", session_id="bot-sess", max_concurrency=1)
    await coord.submit_task(bot.bot_id, "Task", "Do it", task_id="t1")
    finished = await coord.handle_worker_message("d-1", "All done")
    assert finished is not None and finished.status == "completed"
    assert stopped == [] and "d-1" in live
    assert tasks.get_task("reply", "t1").stop_pending is True
    assert coord.needs_reconcile("reply") is True

    refuse_stop[0] = False
    await coord.reconcile("reply")
    assert stopped == ["d-1"]
    assert tasks.get_task("reply", "t1").stop_pending is False
    await coord.aclose()


async def test_a_result_without_a_sender_never_closes_the_task(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    bot = registry.create("Sender", repo, bot_id="sender", session_id="bot-sess", max_concurrency=1)
    result_path = _running_task_with_result(
        tasks,
        bot,
        "t1",
        "d-1",
        {
            "status": "completed",
            "text": "a turn nobody can account for",
            "daemon_session_id": "d-1",
            "finished_at": 1.0,
        },
    )
    live = [DaemonInfo(session_id="d-1", workspace=str(repo), status="working")]
    stopped: list[str] = []

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        return "stopped"

    coord = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        stop_worker=fake_stop,
        list_workers=lambda: list(live),
        dispatch_prompt=lambda *_a: asyncio.sleep(0),
        notify_bot=lambda *_a: asyncio.sleep(0),
    )
    assert await coord.reconcile("sender") == []
    assert tasks.get_task("sender", "t1").status == "running"
    assert not result_path.exists()
    assert stopped == []
    await coord.aclose()
