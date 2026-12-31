"""Tests for the SDK Bot registry, git worktree manager, task record store, and coordinator."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zettcode.sdk.bot_runner import (
    BotCoordinator,
    WorkerMessage,
    WorkerTranscript,
    format_worker_prompt,
    read_worker_transcript,
)
from zettcode.sdk.bot_tasks import VALID_TASK_STATUSES, BotTask, BotTaskStore, TaskStatus
from zettcode.sdk.bots import BotRecord, BotRegistry
from zettcode.sdk.errors import (
    BotNotFoundError,
    BotTaskNotFoundError,
    ConfigurationError,
    SendError,
    SessionNotFoundError,
    WorktreeError,
    ZettCodeError,
)
from zettcode.sdk.types import DaemonInfo
from zettcode.sdk.worktrees import WorktreeInfo, WorktreeManager, sanitize_branch_name


class _FakeSession:
    def __init__(self, session_id: str) -> None:
        self.id = session_id


class _FakeClient:
    """Minimal stand-in for a Client whose session hosts a Bot: only ``session.id`` and ``send``."""

    def __init__(self, session_id: str, *, direct: bool = True) -> None:
        self.session = _FakeSession(session_id)
        self.sent: list[tuple[str, str, bool, str]] = []
        self.direct = direct
        self.error: Exception | None = None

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
        if self.error is not None:
            raise self.error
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


def test_task_store_creates_lists_gets_updates_and_deletes_records(tmp_path: Path):
    now = [1_000.0]
    store = BotTaskStore(tmp_path / "tasks", clock=lambda: now[0])
    wt = tmp_path / "wt" / "t1"

    created = store.create_task(
        "bot-1",
        "Task One",
        "Do one",
        branch="feat/one",
        worktree_path=wt,
        daemon_session_id="d-1",
        model="gpt-5",
        effort="high",
        permission="full",
        base_ref="main",
    )
    assert re.fullmatch(r"t-[0-9a-f]{8}", created.task_id)
    assert created.bot_id == "bot-1"
    assert created.title == "Task One"
    assert created.prompt == "Do one"
    assert created.status == "running"
    assert created.note == ""
    assert created.branch == "feat/one"
    assert created.worktree_path == wt.resolve()
    assert created.daemon_session_id == "d-1"
    assert created.model == "gpt-5"
    assert created.effort == "high"
    assert created.permission == "full"
    assert created.base_ref == "main"
    assert created.created_at == 1_000.0 and created.updated_at == 1_000.0

    # Explicit ids are validated and unique; an automatic id never collides.
    now[0] = 1_005.0
    second = store.create_task("bot-1", "Task Two", "Do two", task_id="custom-1")
    assert second.task_id == "custom-1" and second.created_at == 1_005.0
    with pytest.raises(ConfigurationError):
        store.create_task("bot-1", "Dup", "Duplicate", task_id="custom-1")
    with pytest.raises(ConfigurationError):
        store.create_task("bot-1", "Bad", "Bad id", task_id="../escape")
    with pytest.raises(ConfigurationError):
        store.create_task("bot-1", "Bad", "Bad id", task_id=123)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        store.create_task("bot-1", " ", "No title")
    with pytest.raises(ConfigurationError):
        store.create_task("bot-1", "No prompt", "  ")

    # list_tasks is stable: created_at ascending, then task_id.
    now[0] = 1_002.0
    third = store.create_task("bot-1", "Task Mid", "Do mid", task_id="a-mid")
    assert [t.task_id for t in store.list_tasks("bot-1")] == [created.task_id, "a-mid", "custom-1"]

    # Only status and note change; created_at stays and updated_at moves.
    now[0] = 1_010.0
    updated = store.update_task("bot-1", "custom-1", status="completed", note="all green")
    assert updated.status == "completed" and updated.note == "all green"
    assert updated.created_at == 1_005.0 and updated.updated_at == 1_010.0
    now[0] = 1_020.0
    noted = store.update_task("bot-1", "custom-1", note="reviewed")
    assert noted.status == "completed" and noted.note == "reviewed" and noted.updated_at == 1_020.0
    # Invalid status rejected before any write.
    with pytest.raises(ConfigurationError):
        store.update_task("bot-1", "custom-1", status="pending")
    assert store.get_task("bot-1", "custom-1") == noted

    # Round trip through a fresh store from the versioned JSON schema.
    raw = json.loads((tmp_path / "tasks" / "bot-1.json").read_text(encoding="utf-8"))
    assert raw["version"] == 2
    assert isinstance(raw["tasks"], dict) and set(raw["tasks"]) == {created.task_id, "a-mid", "custom-1"}
    reloaded = BotTaskStore(tmp_path / "tasks")
    assert reloaded.list_tasks("bot-1") == [created, third, noted]
    assert reloaded.get_task("bot-1", "custom-1") == noted

    # Missing tasks raise BotTaskNotFoundError; deletes return the removed record.
    with pytest.raises(BotTaskNotFoundError):
        store.get_task("bot-1", "missing")
    with pytest.raises(BotTaskNotFoundError):
        store.update_task("bot-1", "missing", note="x")
    with pytest.raises(BotTaskNotFoundError):
        store.delete_task("bot-1", "missing")
    deleted = store.delete_task("bot-1", "custom-1")
    assert deleted.task_id == "custom-1"
    assert [t.task_id for t in store.list_tasks("bot-1")] == [created.task_id, "a-mid"]
    with pytest.raises(BotTaskNotFoundError):
        store.get_task("bot-1", "custom-1")

    # delete_bot_tasks removes the whole ledger (missing ledger is a no-op).
    store.delete_bot_tasks("bot-1")
    assert store.list_tasks("bot-1") == []
    assert not (tmp_path / "tasks" / "bot-1.json").exists()
    store.delete_bot_tasks("bot-1")


def test_task_store_ledger_stamp_tracks_each_atomic_write(tmp_path: Path):
    now = [1_000.0]
    store = BotTaskStore(tmp_path / "tasks", clock=lambda: now[0])
    other = BotTaskStore(tmp_path / "tasks", clock=lambda: now[0])

    # A missing ledger has no fingerprint, and reading the stamp creates nothing on disk.
    assert store.ledger_stamp("bot-1") is None
    assert not (tmp_path / "tasks").exists()
    assert store.ledger_stamp("   ") is None
    assert store.ledger_stamp("../escape") is None

    task = store.create_task("bot-1", "One", "Do it", task_id="t1")
    stamp = store.ledger_stamp("bot-1")
    assert stamp is not None and len(stamp) == 3
    # A fresh store over the same directory reads the same fingerprint without parsing the ledger.
    assert other.ledger_stamp("bot-1") == stamp
    assert store.ledger_stamp("bot-1") == stamp

    # A write from another store (same clock, so timestamps alone would not tell) changes the fingerprint.
    other.update_task("bot-1", task.task_id, status="completed", note="done")
    changed = store.ledger_stamp("bot-1")
    assert changed is not None and changed != stamp
    assert store.ledger_stamp("bot-1") == changed

    # Removing the ledger removes the fingerprint.
    store.delete_bot_tasks("bot-1")
    assert store.ledger_stamp("bot-1") is None


def test_task_record_roundtrip_statuses_and_malformed_records():
    assert VALID_TASK_STATUSES == frozenset({"running", "completed", "failed", "cancelled"})
    status: TaskStatus = "failed"
    assert status in VALID_TASK_STATUSES

    task = BotTask(
        bot_id="bot-1",
        task_id="t-abc12345",
        title="Title",
        prompt="Prompt",
        status="failed",
        note="worked around",
        branch="feat/x",
        worktree_path=Path("/tmp/wt"),
        daemon_session_id="d-1",
        model="gpt-5",
        effort="high",
        permission="safe",
        base_ref="main",
        created_at=10.0,
        updated_at=20.0,
    )
    assert set(task.to_dict()) == {
        "bot_id",
        "task_id",
        "title",
        "prompt",
        "status",
        "note",
        "branch",
        "worktree_path",
        "daemon_session_id",
        "model",
        "effort",
        "permission",
        "base_ref",
        "created_at",
        "updated_at",
    }
    assert BotTask.from_dict(task.to_dict()) == task

    assert BotTask.from_dict({"task_id": "t1"}) is None
    assert BotTask.from_dict({"bot_id": "bot-1", "task_id": "../bad", "title": "T", "prompt": "P"}) is None
    assert BotTask.from_dict({"bot_id": "bad id", "task_id": "t1", "title": "T", "prompt": "P"}) is None
    assert BotTask.from_dict("not a mapping") is None

    # Unknown statuses fall back to the default and fields of the old format are dropped.
    parsed = BotTask.from_dict(
        {
            "bot_id": "bot-1",
            "task_id": "t1",
            "title": "T",
            "prompt": "P",
            "status": "pending",
            "depends_on": ["t0"],
            "summary": "old",
        }
    )
    assert parsed is not None and parsed.status == "running" and parsed.note == ""
    assert not hasattr(parsed, "depends_on")

    # Wrong field types degrade to safe defaults instead of rejecting the whole record.
    tolerant = BotTask.from_dict(
        {
            "bot_id": "bot-1",
            "task_id": "t2",
            "title": "T",
            "prompt": "P",
            "branch": 5,
            "note": ["old"],
            "worktree_path": 12,
            "daemon_session_id": {"id": "d"},
            "model": "",
            "created_at": "yesterday",
            "updated_at": True,
        }
    )
    assert tolerant is not None
    assert tolerant.branch == "" and tolerant.note == "" and tolerant.worktree_path is None
    assert tolerant.daemon_session_id is None and tolerant.model is None
    assert tolerant.created_at == 0.0 and tolerant.updated_at == 0.0


def test_removed_bot_task_shims_stay_absent():
    from zettcode import paths as paths_module
    from zettcode.sdk import bot_runner as bot_runner_module
    from zettcode.sdk import bot_tasks as bot_tasks_module

    for name in ("BOT_WAKEUP_SENDER_ID", "TaskCancelWorktreeError"):
        assert not hasattr(bot_runner_module, name)
        assert name not in bot_runner_module.__all__
    for name in ("BotTaskCounts", "VALID_REVIEW_STATUSES"):
        assert not hasattr(bot_tasks_module, name)
        assert name not in bot_tasks_module.__all__
    assert not hasattr(paths_module, "DEFAULT_BOT_RESULTS_DIR")
    assert not hasattr(bot_runner_module, "format_completion_wakeup")
    for name in (
        "submit_task",
        "reconcile",
        "review_task",
        "deliver_pending_wakeups",
        "prime_worker_cache",
        "is_known_active_worker",
        "is_active_worker",
        "handle_worker_message",
    ):
        assert not hasattr(BotCoordinator, name)
    for name in ("review_task", "mark_cancelled", "refresh_claim", "enqueue", "claim_runnable"):
        assert not hasattr(BotTaskStore, name)


def test_task_store_discards_old_format_ledgers_and_corrupt_files(tmp_path: Path):
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir(parents=True)
    old_ledger = {
        "version": 1,
        "bot_id": "legacy",
        "tasks": [
            {
                "task_id": "t-old",
                "bot_id": "legacy",
                "title": "Old task",
                "prompt": "Old prompt",
                "status": "completed",
                "summary": "done",
                "review_status": "accepted",
            }
        ],
    }
    (tasks_dir / "legacy.json").write_text(json.dumps(old_ledger), encoding="utf-8")
    (tasks_dir / "unversioned.json").write_text(json.dumps({"tasks": old_ledger["tasks"]}), encoding="utf-8")
    store = BotTaskStore(tasks_dir)
    assert store.list_tasks("legacy") == [], "an old-format ledger is discarded, not migrated"
    assert store.list_tasks("unversioned") == [], "a ledger without a version marker is discarded"
    with pytest.raises(BotTaskNotFoundError):
        store.get_task("legacy", "t-old")

    # The next write replaces it with the current version and the new record only.
    fresh = store.create_task("legacy", "New task", "New prompt", task_id="t-new")
    raw = json.loads((tasks_dir / "legacy.json").read_text(encoding="utf-8"))
    assert raw["version"] == 2
    assert list(raw["tasks"]) == ["t-new"] and raw["tasks"]["t-new"]["status"] == "running"
    assert store.get_task("legacy", "t-new") == fresh

    # A v2 ledger keeps valid entries and drops unreadable or foreign ones.
    good = {**fresh.to_dict(), "bot_id": "mixed", "task_id": "t-good"}
    bad = {"task_id": "t-bad", "bot_id": "mixed", "title": 1, "prompt": "P"}
    wrong_bot = {**fresh.to_dict(), "bot_id": "other", "task_id": "t-wrong"}
    wrong_key = {**fresh.to_dict(), "bot_id": "mixed", "task_id": "t-other-key"}
    (tasks_dir / "mixed.json").write_text(
        json.dumps(
            {
                "version": 2,
                "tasks": {"t-good": good, "t-bad": bad, "t-wrong": wrong_bot, "t-key": wrong_key},
            }
        ),
        encoding="utf-8",
    )
    assert [t.task_id for t in store.list_tasks("mixed")] == ["t-good"]

    # A v2 ledger whose tasks is not a mapping is backed up as corrupt.
    (tasks_dir / "mixed.json").write_text(json.dumps({"version": 2, "tasks": []}), encoding="utf-8")
    assert store.list_tasks("mixed") == []
    assert list(tasks_dir.glob("mixed.json.corrupt.*"))


def test_task_store_handles_malformed_bot_id_corrupt_ledger_and_lock_timeout(tmp_path: Path, monkeypatch):
    from zettcode.filelock import SingletonLock

    tasks_dir = tmp_path / "tasks"
    store = BotTaskStore(tasks_dir)
    with pytest.raises(BotNotFoundError):
        store.create_task("bad id", "T", "P")
    with pytest.raises(ConfigurationError):
        store.list_tasks("   ")

    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / "b.json").write_bytes(b"\xff\xfe{not json")
    assert store.list_tasks("b") == []
    assert list(tasks_dir.glob("b.json.corrupt.*")), "the undecodable ledger was backed up"

    registry = BotRegistry(tmp_path / "bots.json")
    (tmp_path / "bots.json").write_bytes(b"\xff\xfe{not json")
    assert registry.list() == []
    assert list(tmp_path.glob("bots.json.corrupt.*")), "the undecodable registry was backed up"

    # A held lock times out with OSError rather than writing unlocked.
    ledger_path = store._ledger_path("b")
    held = SingletonLock(ledger_path.with_name(f".{ledger_path.name}.lock"))
    assert held.acquire() is True
    monkeypatch.setattr(SingletonLock, "acquire", lambda self, wait=0.0: False)
    try:
        with pytest.raises(OSError, match="Timed out waiting for lock"):
            store.create_task("b", "Blocked", "Should fail")
    finally:
        monkeypatch.undo()
        held.release()


def test_task_store_allocate_task_id_matches_worktree_safe_pattern(tmp_path: Path):
    store = BotTaskStore(tmp_path / "tasks")
    existing = store.create_task("bot-1", "T", "P")
    allocated = {store.allocate_task_id("bot-1") for _ in range(10)}
    assert all(re.fullmatch(r"t-[0-9a-f]{8}", item) for item in allocated)
    assert existing.task_id not in allocated


def test_bot_coordinator_crud_and_unbind_session(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    changes: list[str] = []
    coordinator = BotCoordinator(registry=registry, tasks=BotTaskStore(tmp_path / "tasks"), on_change=changes.append)

    assert coordinator.list_bots() == []
    bot = coordinator.create_bot("Crud", repo, bot_id="crud", session_id="sess-1")
    assert changes == ["crud"]
    assert coordinator.get_bot("crud") == bot
    assert coordinator.list_bots() == [bot]

    updated = coordinator.update_bot("crud", name="Crud Renamed", model="gpt-5")
    assert updated.name == "Crud Renamed" and updated.model == "gpt-5" and updated.session_id == "sess-1"
    assert changes == ["crud", "crud"]

    assert coordinator.unbind_session(repo, "sess-1") == ("crud",)
    assert coordinator.get_bot("crud").session_id is None
    assert changes == ["crud", "crud", "crud"]
    assert coordinator.unbind_session(repo, "unknown-session") == ()


def test_bind_host_and_hosted_track_the_bot_session(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    bot = registry.create("Hosted", repo, bot_id="hosted", session_id="bot-sess")
    other = registry.create("Other", repo, bot_id="other", session_id="other-sess")
    client = _FakeClient("bot-sess")
    coordinator = BotCoordinator(
        registry=registry,
        tasks=BotTaskStore(tmp_path / "tasks"),
        bot_client=lambda record: client if record.bot_id == bot.bot_id else None,
    )
    assert coordinator.hosted(bot)
    assert coordinator._hosting_client(bot) is client
    assert not coordinator.hosted(other), "a Bot bound to another session is not hosted here"

    coordinator.bind_host()
    assert not coordinator.hosted(bot), "binding no host clears the Bot client"

    coordinator.bind_host(bot_client=lambda record: client)
    assert coordinator.hosted(bot)

    # A client whose session id does not match the Bot's binding is not its host.
    coordinator.bind_host(bot_client=lambda _record: _FakeClient("different"))
    assert not coordinator.hosted(bot)

    # A stale or closed client whose session cannot be read is treated as no host rather than raising.
    class _StaleClient:
        @property
        def session(self) -> object:
            raise RuntimeError("client is closed")

    coordinator.bind_host(bot_client=lambda _record: _StaleClient())
    assert coordinator.hosted(bot) is False
    assert coordinator._hosting_client(bot) is None


async def test_dispatch_task_creates_worktree_spawns_worker_records_task_and_sends_brief(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create(
        "Core Orchestrator",
        repo,
        bot_id="core",
        session_id="bot-sess-1",
        worker_permission="safe",
        model="gpt-5",
        effort="high",
        base_branch="main",
    )
    client = _FakeClient(bot.session_id or "")
    spawned: list[tuple[Path, dict[str, Any]]] = []
    stopped: list[tuple[str, bool, bool]] = []
    changes: list[str] = []

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        spawned.append((workspace, kwargs))
        return DaemonInfo(
            session_id="d-1",
            workspace=str(workspace),
            status="working",
            name=str(kwargs.get("name", "")),
            title=str(kwargs.get("title", "")),
            permission=str(kwargs.get("permission", "")),
            parent_session_id=kwargs.get("parent_session_id"),
        )

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        stopped.append((session_id, force, keep))
        return "stopped"

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [],
        bot_client=lambda record: client if record.bot_id == bot.bot_id else None,
        on_change=changes.append,
    )
    changes.clear()

    task = await coordinator.dispatch_task(bot.bot_id, "Fix parser", "Fix the parser bug")

    assert re.fullmatch(r"t-[0-9a-f]{8}", task.task_id)
    assert task.bot_id == "core"
    assert task.title == "Fix parser"
    assert task.prompt == "Fix the parser bug"
    assert task.status == "running" and task.note == ""
    assert task.branch == f"bot/core/{task.task_id}"
    assert task.worktree_path == (tmp_path / "wt" / "core" / task.task_id).resolve()
    assert task.worktree_path is not None and task.worktree_path.is_dir()
    assert task.daemon_session_id == "d-1"
    assert task.model == "gpt-5" and task.effort == "high" and task.permission == "safe"
    assert task.base_ref == "main"

    assert len(spawned) == 1
    workspace, kwargs = spawned[0]
    assert workspace == task.worktree_path
    assert kwargs == {
        "name": f"bot-core-{task.task_id}",
        "title": "Core Orchestrator: Fix parser",
        "permission": "safe",
        "model": "gpt-5",
        "effort": "high",
        "parent_session_id": "bot-sess-1",
    }

    assert len(client.sent) == 1
    target, brief, direct, mode = client.sent[0]
    assert target == "d-1" and direct is True and mode == "followup"
    assert f"Task ID: {task.task_id}" in brief
    assert "Title: Fix parser" in brief
    assert str(task.worktree_path) in brief
    assert task.branch in brief
    assert "Fix the parser bug" in brief
    assert "stays available" in brief and "follow-up messages" in brief and "commit" in brief

    assert tasks.list_tasks("core") == [task]
    assert coordinator.list_tasks("core") == [task]
    assert coordinator.get_task("core", task.task_id) == task
    assert changes == ["core"]
    assert stopped == []


async def test_dispatch_task_applies_branch_base_ref_and_model_effort_overrides(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    subprocess.run(["git", "branch", "dev"], cwd=repo, check=True, capture_output=True)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create(
        "Override",
        repo,
        bot_id="override",
        session_id="bot-sess-2",
        worker_permission="safe",
        model="gpt-5",
        effort="low",
        base_branch="main",
    )
    client = _FakeClient(bot.session_id or "")
    spawned: list[dict[str, Any]] = []

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        spawned.append({"workspace": workspace, **kwargs})
        return DaemonInfo(session_id=f"d-{len(spawned)}", workspace=str(workspace), status="working")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del session_id, force, keep
        return "stopped"

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [],
        bot_client=lambda _record: client,
    )

    task = await coordinator.dispatch_task(
        bot.bot_id,
        "Work",
        "Do work",
        branch="feat/custom",
        base_ref="dev",
        permission="ask",
        model="gpt-6",
        effort="high",
    )
    assert task.branch == "feat/custom"
    assert task.base_ref == "dev"
    assert task.permission == "ask" and task.model == "gpt-6" and task.effort == "high"
    assert spawned[0]["permission"] == "ask"
    assert spawned[0]["model"] == "gpt-6" and spawned[0]["effort"] == "high"
    assert task.worktree_path is not None
    head = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=task.worktree_path, capture_output=True, text=True
    )
    assert head.stdout.strip() == "feat/custom"

    # Without overrides, the Bot's own settings and base branch apply.
    default_task = await coordinator.dispatch_task(bot.bot_id, "Default", "Use the defaults")
    assert default_task.branch == f"bot/override/{default_task.task_id}"
    assert default_task.base_ref == "main"
    assert default_task.permission == "safe"
    assert default_task.model == "gpt-5" and default_task.effort == "low"
    assert spawned[1]["permission"] == "safe"
    assert spawned[1]["model"] == "gpt-5" and spawned[1]["effort"] == "low"

    # An explicit `auto` permission is the old name of `full` and is normalized before it is stored or spawned.
    auto_task = await coordinator.dispatch_task(bot.bot_id, "Auto", "Use full", permission="auto")
    assert auto_task.permission == "full"
    assert spawned[2]["permission"] == "full"


@pytest.mark.parametrize("mode", ["no_session", "no_client", "wrong_session"])
async def test_dispatch_task_refuses_when_bot_session_is_not_hosted(tmp_path: Path, mode: str):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    session_id = None if mode == "no_session" else "bot-sess"
    bot = registry.create("Offline", repo, bot_id="offline", session_id=session_id)
    spawned: list[Path] = []
    stopped: list[str] = []
    client = None if mode != "wrong_session" else _FakeClient("someone-else")

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        spawned.append(workspace)
        return DaemonInfo(session_id="d-1", workspace=str(workspace), status="working")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(session_id)
        return "stopped"

    def client_for(_record: BotRecord) -> Any:
        return client

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [],
        bot_client=client_for,
    )
    with pytest.raises(SendError) as exc_info:
        await coordinator.dispatch_task(bot.bot_id, "No host", "Should not dispatch")
    assert exc_info.value.reason == "offline"
    assert "Bot session" in str(exc_info.value)
    assert spawned == [] and stopped == []
    assert tasks.list_tasks(bot.bot_id) == []
    assert not (tmp_path / "wt").exists()


async def test_dispatch_task_spawn_failure_cleans_up_worktree_and_writes_no_record(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    subprocess.run(["git", "branch", "existing-feat"], cwd=repo, check=True, capture_output=True)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("FailBot", repo, bot_id="failbot", session_id="bot-sess", worker_permission="full")
    client = _FakeClient("bot-sess")
    created_paths: list[Path] = []

    async def failing_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        created_paths.append(workspace)
        raise RuntimeError("spawn exploded")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del session_id, force, keep
        raise AssertionError("nothing was spawned to stop")

    changes: list[str] = []
    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=failing_spawn,
        stop_worker=fake_stop,
        bot_client=lambda _record: client,
        on_change=changes.append,
    )
    changes.clear()

    with pytest.raises(ZettCodeError) as exc_info:
        await coordinator.dispatch_task(bot.bot_id, "Will fail", "Trigger launch failure", branch="existing-feat")
    assert isinstance(exc_info.value, ConfigurationError)
    assert "spawn exploded" in str(exc_info.value)
    assert len(created_paths) == 1 and not created_paths[0].exists()
    assert tasks.list_tasks(bot.bot_id) == []
    assert client.sent == []
    assert changes == []
    branches = subprocess.run(["git", "branch", "--list", "existing-feat"], cwd=repo, capture_output=True, text=True)
    assert "existing-feat" in branches.stdout, "a pre-existing branch is never deleted by cleanup"


async def test_dispatch_task_failure_removes_a_branch_it_created(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("BranchBot", repo, bot_id="branchbot", session_id="bot-sess")
    client = _FakeClient("bot-sess")
    created_paths: list[Path] = []

    async def failing_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        created_paths.append(workspace)
        raise RuntimeError("spawn exploded")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del session_id, force, keep
        raise AssertionError("nothing was spawned to stop")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=failing_spawn,
        stop_worker=fake_stop,
        bot_client=lambda _record: client,
    )
    before = subprocess.run(["git", "branch", "--list"], cwd=repo, capture_output=True, text=True).stdout
    with pytest.raises(ConfigurationError):
        await coordinator.dispatch_task(bot.bot_id, "Will fail", "Trigger launch failure")
    after = subprocess.run(["git", "branch", "--list"], cwd=repo, capture_output=True, text=True).stdout
    assert after == before, "the branch created for the failed dispatch is removed"
    assert len(created_paths) == 1 and not created_paths[0].exists()
    assert tasks.list_tasks(bot.bot_id) == []


@pytest.mark.parametrize(("title", "prompt"), [("   ", "Do work"), ("Title", "  ")])
async def test_dispatch_task_validates_title_and_prompt_before_creating_anything(
    tmp_path: Path, title: str, prompt: str
):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Validate", repo, bot_id="validate", session_id="bot-sess")
    client = _FakeClient("bot-sess")
    spawned: list[Path] = []

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        spawned.append(workspace)
        return DaemonInfo(session_id="d-should-not", workspace=str(workspace), status="working")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del session_id, force, keep
        raise AssertionError("nothing was spawned to stop")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        bot_client=lambda _record: client,
    )
    with pytest.raises(ConfigurationError, match="must not be empty"):
        await coordinator.dispatch_task(bot.bot_id, title, prompt)
    assert spawned == [] and client.sent == []
    assert tasks.list_tasks(bot.bot_id) == []
    assert not worktrees.root.exists(), "validation fails before any worktree directory is made"


async def test_dispatch_task_worktree_failure_leaves_no_daemon_record_or_branch(tmp_path: Path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("NoGit", plain, bot_id="nogit", session_id="bot-sess")
    client = _FakeClient("bot-sess")
    spawned: list[Path] = []

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        spawned.append(workspace)
        return DaemonInfo(session_id="d-no", workspace=str(workspace), status="working")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del session_id, force, keep
        raise AssertionError("nothing was spawned to stop")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        bot_client=lambda _record: client,
    )
    with pytest.raises(WorktreeError):
        await coordinator.dispatch_task(bot.bot_id, "No repo", "Should fail before launch")
    assert spawned == [] and client.sent == []
    assert tasks.list_tasks(bot.bot_id) == []
    assert not (worktrees.root / bot.bot_id).exists()


async def test_dispatch_task_git_worktree_failure_leaves_no_worktree_or_branch(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("BadBase", repo, bot_id="badbase", session_id="bot-sess")
    client = _FakeClient("bot-sess")

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        raise AssertionError("no worker is spawned when the worktree fails")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del session_id, force, keep
        raise AssertionError("nothing was spawned to stop")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        bot_client=lambda _record: client,
    )
    before = subprocess.run(["git", "branch", "--list"], cwd=repo, capture_output=True, text=True).stdout
    with pytest.raises(WorktreeError):
        await coordinator.dispatch_task(bot.bot_id, "Bad base", "Does not exist", base_ref="does-not-exist")
    after = subprocess.run(["git", "branch", "--list"], cwd=repo, capture_output=True, text=True).stdout
    assert after == before
    assert tasks.list_tasks(bot.bot_id) == []
    assert client.sent == []
    assert not worktrees.root.exists(), "the failed worktree add leaves neither the worktree nor its empty parents"


async def test_dispatch_task_direct_delivery_rejection_cleans_up_daemon_worktree_and_record(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("RejectBot", repo, bot_id="rejectbot", session_id="bot-sess")
    client = _FakeClient("bot-sess", direct=False)
    spawned: list[Path] = []
    stopped: list[tuple[str, bool, bool]] = []

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        spawned.append(workspace)
        return DaemonInfo(
            session_id="d-reject",
            workspace=str(workspace),
            status="working",
            name=str(kwargs.get("name", "")),
        )

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        stopped.append((session_id, force, keep))
        return "stopped"

    changes: list[str] = []
    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        bot_client=lambda _record: client,
        on_change=changes.append,
    )
    changes.clear()

    with pytest.raises(SendError) as exc_info:
        await coordinator.dispatch_task(bot.bot_id, "Rejected", "Brief not accepted")
    assert exc_info.value.reason == "rejected"
    assert stopped == [("d-reject", True, False)]
    assert len(spawned) == 1 and not spawned[0].exists()
    assert tasks.list_tasks(bot.bot_id) == []
    assert len(client.sent) == 1
    assert changes == []


async def test_dispatch_task_send_failure_cleans_up_daemon_worktree_and_record(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("OfflineSend", repo, bot_id="offlinesend", session_id="bot-sess")
    client = _FakeClient("bot-sess")
    client.error = SendError("lost", "connection ended mid-send")
    spawned: list[Path] = []
    stopped: list[str] = []

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        spawned.append(workspace)
        return DaemonInfo(session_id="d-lost", workspace=str(workspace), status="working")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(session_id)
        return "stopped"

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        bot_client=lambda _record: client,
    )
    with pytest.raises(SendError) as exc_info:
        await coordinator.dispatch_task(bot.bot_id, "Lost", "Message lost")
    assert exc_info.value.reason == "lost"
    assert stopped == ["d-lost"]
    assert len(spawned) == 1 and not spawned[0].exists()
    assert tasks.list_tasks(bot.bot_id) == []


async def test_update_task_updates_status_note_and_emits_change(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    now = [100.0]
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks", clock=lambda: now[0])
    bot = registry.create("Updater", repo, bot_id="updater")
    changes: list[str] = []
    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        on_change=changes.append,
    )
    task = tasks.create_task(bot.bot_id, "T", "P")
    now[0] = 105.0
    updated = await coordinator.update_task(bot.bot_id, task.task_id, status="completed", note="tests pass")
    assert updated.status == "completed" and updated.note == "tests pass"
    assert updated.created_at == 100.0 and updated.updated_at == 105.0
    assert tasks.get_task(bot.bot_id, task.task_id) == updated
    assert changes == ["updater"]

    with pytest.raises(ConfigurationError):
        await coordinator.update_task(bot.bot_id, task.task_id, status="pending")
    with pytest.raises(BotTaskNotFoundError):
        await coordinator.update_task(bot.bot_id, "missing", note="x")
    assert tasks.get_task(bot.bot_id, task.task_id) == updated

    # Omitting note keeps it, an empty note clears it, and a missing Bot is refused like every other task method.
    changes.clear()
    kept = await coordinator.update_task(bot.bot_id, task.task_id)
    assert kept.status == "completed" and kept.note == "tests pass"
    assert changes == ["updater"]
    cleared = await coordinator.update_task(bot.bot_id, task.task_id, note="")
    assert cleared.status == "completed" and cleared.note == ""
    assert tasks.get_task(bot.bot_id, task.task_id) == cleared
    with pytest.raises(BotNotFoundError):
        await coordinator.update_task("missing-bot", task.task_id, note="x")
    assert changes == ["updater", "updater"], "a rejected update emits no change"


async def test_cancel_task_stops_worker_marks_cancelled_and_cleans_worktree_best_effort(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Cance", repo, bot_id="cancelbot")
    stopped: list[tuple[str, bool, bool]] = []
    stop_error: list[Exception | None] = [None]

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        stopped.append((session_id, force, keep))
        if stop_error[0] is not None:
            raise stop_error[0]
        return "stopped"

    changes: list[str] = []
    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        stop_worker=fake_stop,
        on_change=changes.append,
    )

    wt1 = await worktrees.create(bot.bot_id, "t1", repo)
    tasks.create_task(
        bot.bot_id,
        "One",
        "P1",
        task_id="t1",
        branch=wt1.branch,
        worktree_path=wt1.path,
        daemon_session_id="d-1",
    )
    cancelled = await coordinator.cancel_task(bot.bot_id, "t1")
    assert cancelled.status == "cancelled" and cancelled.note == ""
    assert stopped == [("d-1", True, False)]
    assert wt1.path.is_dir(), "cleanup_worktree defaults to False"
    assert changes == ["cancelbot"]

    # cleanup_worktree=True removes a worktree once its worker is stopped.
    wt2 = await worktrees.create(bot.bot_id, "t2", repo)
    tasks.create_task(
        bot.bot_id,
        "Two",
        "P2",
        task_id="t2",
        branch=wt2.branch,
        worktree_path=wt2.path,
        daemon_session_id="d-2",
    )
    cancelled2 = await coordinator.cancel_task(bot.bot_id, "t2", cleanup_worktree=True)
    assert cancelled2.status == "cancelled" and not wt2.path.exists()

    # A failure to remove the worktree is logged and never blocks the cancellation.
    wt3 = await worktrees.create(bot.bot_id, "t3", repo)
    tasks.create_task(
        bot.bot_id,
        "Three",
        "P3",
        task_id="t3",
        branch=wt3.branch,
        worktree_path=wt3.path,
        daemon_session_id="d-3",
    )
    original_remove = worktrees.remove

    async def failing_remove(*_args: object, **_kwargs: object) -> None:
        raise OSError("worktree busy")

    worktrees.remove = failing_remove  # type: ignore[method-assign]
    try:
        cancelled3 = await coordinator.cancel_task(bot.bot_id, "t3", cleanup_worktree=True)
    finally:
        worktrees.remove = original_remove  # type: ignore[method-assign]
    assert cancelled3.status == "cancelled" and wt3.path.is_dir()

    # A missing daemon is ignored, and a task with no daemon is cancelled without stopping anything.
    stop_error[0] = SessionNotFoundError("gone")
    tasks.create_task(bot.bot_id, "Gone", "P4", task_id="t4", daemon_session_id="d-gone")
    cancelled4 = await coordinator.cancel_task(bot.bot_id, "t4")
    assert cancelled4.status == "cancelled"
    stop_error[0] = None
    tasks.create_task(bot.bot_id, "NoDaemon", "P5", task_id="t5")
    before = list(stopped)
    cancelled5 = await coordinator.cancel_task(bot.bot_id, "t5")
    assert cancelled5.status == "cancelled" and stopped == before

    # Any other stop failure propagates and leaves the task running so the caller can retry.
    stop_error[0] = RuntimeError("permission denied")
    tasks.create_task(bot.bot_id, "Stuck", "P6", task_id="t6", daemon_session_id="d-stuck")
    with pytest.raises(RuntimeError, match="permission denied"):
        await coordinator.cancel_task(bot.bot_id, "t6")
    assert tasks.get_task(bot.bot_id, "t6").status == "running"
    stop_error[0] = None


async def test_delete_task_stops_worker_removes_record_and_optionally_removes_worktree(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Del", repo, bot_id="del")
    stopped: list[tuple[str, bool, bool]] = []
    stop_error: list[Exception | None] = [None]

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        stopped.append((session_id, force, keep))
        if stop_error[0] is not None:
            raise stop_error[0]
        return "stopped"

    changes: list[str] = []
    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        stop_worker=fake_stop,
        on_change=changes.append,
    )

    wt1 = await worktrees.create(bot.bot_id, "t1", repo)
    t1 = tasks.create_task(
        bot.bot_id,
        "One",
        "P1",
        task_id="t1",
        branch=wt1.branch,
        worktree_path=wt1.path,
        daemon_session_id="d-1",
    )
    deleted = await coordinator.delete_task(bot.bot_id, "t1")
    assert deleted == t1
    assert stopped == [("d-1", True, False)]
    assert wt1.path.is_dir(), "delete_task keeps the worktree unless asked"
    with pytest.raises(BotTaskNotFoundError):
        tasks.get_task(bot.bot_id, "t1")

    # Stopping a stale worker is best-effort: its failure never blocks the record or worktree cleanup.
    wt2 = await worktrees.create(bot.bot_id, "t2", repo)
    t2 = tasks.create_task(
        bot.bot_id,
        "Two",
        "P2",
        task_id="t2",
        branch=wt2.branch,
        worktree_path=wt2.path,
        daemon_session_id="d-2",
    )
    stop_error[0] = RuntimeError("worker already gone")
    deleted2 = await coordinator.delete_task(bot.bot_id, "t2", remove_worktree=True)
    assert deleted2 == t2 and not wt2.path.exists()
    stop_error[0] = None
    assert tasks.list_tasks(bot.bot_id) == []
    assert changes == ["del", "del"]
    with pytest.raises(BotTaskNotFoundError):
        await coordinator.delete_task(bot.bot_id, "t2")


async def test_delete_bot_stops_workers_cleans_worktrees_ledger_session_and_registry(tmp_path: Path):
    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.session_mode import MODE_BOT, MODE_GENERAL

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store_root = tmp_path / "store"
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("Delete Me", repo, bot_id="deleteme", session_id="bot-sess")
    session_store = SessionPersistenceMixin(workspace=repo, root=store_root)
    await session_store.append("bot-sess", "r1", UserMessage(content="hello"))
    session_store.set_mode("bot-sess", MODE_BOT, bot_id="deleteme")

    stopped: list[tuple[str, bool, bool]] = []
    remove_calls: list[Path] = []

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        stopped.append((session_id, force, keep))
        if session_id == "d-broken":
            raise RuntimeError("stuck")
        return "stopped"

    original_remove = worktrees.remove

    async def tracking_remove(
        workspace: Path, path: Path, *, force: bool = True, delete_branch: str | None = None
    ) -> None:
        del workspace, force, delete_branch
        remove_calls.append(path)
        await original_remove(repo, path, force=True)

    worktrees.remove = tracking_remove  # type: ignore[method-assign]

    changes: list[str] = []
    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        stop_worker=fake_stop,
        store_root=store_root,
        on_change=changes.append,
    )
    wt1 = await worktrees.create(bot.bot_id, "t1", repo)
    wt2 = await worktrees.create(bot.bot_id, "t2", repo)
    tasks.create_task(
        bot.bot_id,
        "One",
        "P1",
        task_id="t1",
        branch=wt1.branch,
        worktree_path=wt1.path,
        daemon_session_id="d-1",
    )
    tasks.create_task(
        bot.bot_id,
        "Two",
        "P2",
        task_id="t2",
        branch=wt2.branch,
        worktree_path=wt2.path,
        daemon_session_id="d-broken",
    )
    changes.clear()

    deleted = await coordinator.delete_bot(bot.bot_id, cleanup_worktrees=True)
    assert deleted.bot_id == "deleteme"
    assert stopped == [("d-1", True, False), ("d-broken", True, False)]
    assert remove_calls == [wt1.path, wt2.path]
    assert not wt1.path.exists() and not wt2.path.exists()
    assert tasks.list_tasks(bot.bot_id) == []
    assert not (tmp_path / "tasks" / f"{bot.bot_id}.json").exists()
    assert session_store.session_mode("bot-sess") == MODE_GENERAL
    assert session_store.session_bot_id("bot-sess") is None
    assert registry.find(bot.bot_id) is None
    assert coordinator.list_bots() == []
    assert changes == ["deleteme"]

    # Without cleanup_worktrees the worktrees stay behind while the ledger and Bot record are removed.
    keeper = registry.create("Keep Wt", repo, bot_id="keepwt")
    wt3 = await worktrees.create(keeper.bot_id, "t1", repo)
    tasks.create_task(
        keeper.bot_id,
        "One",
        "P1",
        task_id="t1",
        branch=wt3.branch,
        worktree_path=wt3.path,
        daemon_session_id="d-3",
    )
    deleted_keeper = await coordinator.delete_bot(keeper.bot_id)
    assert deleted_keeper.bot_id == "keepwt"
    assert wt3.path.is_dir()
    assert tasks.list_tasks(keeper.bot_id) == []
    assert registry.find(keeper.bot_id) is None

    # A worktree removal failure never blocks removing the ledger and registry entry.
    failing = registry.create("Fail Wt", repo, bot_id="failwt")
    wt4 = await worktrees.create(failing.bot_id, "t1", repo)
    tasks.create_task(
        failing.bot_id,
        "One",
        "P1",
        task_id="t1",
        branch=wt4.branch,
        worktree_path=wt4.path,
        daemon_session_id="d-4",
    )

    async def failing_remove(*_args: object, **_kwargs: object) -> None:
        raise OSError("worktree busy")

    worktrees.remove = failing_remove  # type: ignore[method-assign]
    try:
        deleted_failing = await coordinator.delete_bot(failing.bot_id, cleanup_worktrees=True)
    finally:
        worktrees.remove = original_remove  # type: ignore[method-assign]
    assert deleted_failing.bot_id == "failwt"
    assert registry.find(failing.bot_id) is None
    assert tasks.list_tasks(failing.bot_id) == []
    assert wt4.path.is_dir()

    # A Bot left marked deleting (an interrupted teardown or an older release) is still cleaned up by delete_bot.
    stale = registry.create("Stale Delete", repo, bot_id="staledelete")
    wt5 = await worktrees.create(stale.bot_id, "t1", repo)
    tasks.create_task(
        stale.bot_id,
        "One",
        "P1",
        task_id="t1",
        branch=wt5.branch,
        worktree_path=wt5.path,
        daemon_session_id="d-stale",
    )
    registry.mark_deleting(stale.bot_id)
    assert registry.get(stale.bot_id, include_deleting=True).deleting is True
    deleted_stale = await coordinator.delete_bot(stale.bot_id, cleanup_worktrees=True)
    assert deleted_stale.bot_id == "staledelete"
    assert changes[-1] == "staledelete"
    assert stopped[-1] == ("d-stale", True, False)
    assert not wt5.path.exists()
    assert tasks.list_tasks(stale.bot_id) == []
    assert registry.find(stale.bot_id, include_deleting=True) is None


async def test_delete_bot_marks_deleting_and_stays_retryable_after_a_failed_teardown(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    changes: list[str] = []
    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=WorktreeManager(tmp_path / "wt"),
        list_workers=lambda: [],
        on_change=changes.append,
    )
    bot = registry.create("Retry Delete", repo, bot_id="retry-delete")

    original_delete = tasks.delete_bot_tasks

    def failing_delete(_bot_id: str) -> None:
        raise OSError("ledger locked")

    tasks.delete_bot_tasks = failing_delete  # type: ignore[method-assign]
    try:
        with pytest.raises(ConfigurationError, match="Failed to remove task ledger"):
            await coordinator.delete_bot(bot.bot_id)
    finally:
        tasks.delete_bot_tasks = original_delete  # type: ignore[method-assign]

    still_there = registry.get(bot.bot_id, include_deleting=True)
    assert still_there.deleting is True
    assert [record.bot_id for record in coordinator.list_bots(include_deleting=True)] == [bot.bot_id]
    assert coordinator.list_bots() == []
    with pytest.raises(BotNotFoundError):
        coordinator.list_tasks(bot.bot_id)
    with pytest.raises(BotNotFoundError):
        await coordinator.dispatch_task(bot.bot_id, "Blocked", "Do not dispatch while deleting")
    assert changes == []

    deleted = await coordinator.delete_bot(bot.bot_id)
    assert deleted.bot_id == bot.bot_id and deleted.deleting is True
    assert registry.find(bot.bot_id, include_deleting=True) is None
    assert changes == [bot.bot_id]


async def test_read_worker_transcript_reads_custom_store_conversation(tmp_path: Path):
    from zett_agent.messages import AssistantMessage, ToolCall, ToolMessage, UserMessage

    from zettcode.engine.storage.store import SessionPersistenceMixin

    wt_dir = tmp_path / "wt" / "delta" / "t1"
    wt_dir.mkdir(parents=True)
    custom_store = tmp_path / "custom-store"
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

    store = BotTaskStore(tmp_path / "tasks")
    task = store.create_task(
        "delta",
        "Task 1",
        "Implement X",
        task_id="t1",
        worktree_path=wt_dir,
        daemon_session_id="d-transcript",
    )
    transcript = read_worker_transcript(task, store_root=custom_store)
    assert isinstance(transcript, WorkerTranscript)
    assert transcript.daemon_session_id == "d-transcript"
    assert len(transcript.messages) == 3
    assert transcript.messages[0] == WorkerMessage(role="user", text="Implement X")
    assert transcript.messages[1].role == "assistant" and transcript.messages[1].tool_calls
    assert transcript.messages[2].role == "tool" and transcript.messages[2].tool_name == "read"

    no_daemon = store.create_task("delta", "No daemon", "Nothing running")
    assert read_worker_transcript(no_daemon).daemon_session_id is None


def test_format_worker_prompt_keeps_the_brief_and_new_lifecycle_rules(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = BotRegistry(tmp_path / "bots.json").create("PromptBot", repo, bot_id="promptbot")
    task = BotTask(bot_id="promptbot", task_id="t-1", title="Ship it", prompt="Do the thing")
    worktree = WorktreeInfo(path=tmp_path / "wt" / "t-1", branch="bot/promptbot/t-1", base_ref="main", repo_root=repo)
    brief = format_worker_prompt(bot, task, worktree)
    assert "Task ID: t-1" in brief
    assert "Title: Ship it" in brief
    assert f"Worktree: {worktree.path}" in brief
    assert "Branch: bot/promptbot/t-1 (base: main)" in brief
    assert "Task instructions:\nDo the thing" in brief
    assert "final reply is automatically sent back to the orchestrator Bot" in brief
    assert "stays available" in brief and "follow-up messages" in brief
    assert "commit your changes" in brief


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


async def test_update_bot_detaches_custom_store_session_and_refuses_while_locked(tmp_path: Path):
    from zett_agent.messages import UserMessage

    from zettcode.engine.storage.locks import LOCK_FILE
    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.filelock import SingletonLock
    from zettcode.session_mode import MODE_BOT, MODE_GENERAL

    repo = tmp_path / "repo"
    repo.mkdir()
    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    custom_store = tmp_path / "custom-store"
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    registry.create("Gamma", repo, bot_id="gamma")
    old_store = SessionPersistenceMixin(workspace=repo, root=custom_store)
    await old_store.append("bot-sess-1", "r1", UserMessage(content="hello"))
    old_store.set_mode("bot-sess-1", MODE_BOT, bot_id="gamma")
    coordinator = BotCoordinator(registry=registry, tasks=tasks, worktrees=worktrees, store_root=custom_store)
    coordinator.update_bot("gamma", session_id="bot-sess-1")
    moved = coordinator.update_bot("gamma", workspace=repo2)
    assert moved.workspace == repo2.resolve() and moved.session_id is None
    assert old_store.session_mode("bot-sess-1") == MODE_GENERAL
    assert old_store.session_bot_id("bot-sess-1") is None

    # A locked old session refuses the move instead of orphaning it, and validation failures detach nothing.
    registry.create("Mover", repo, bot_id="mover")
    await old_store.append("locked-bot-sess", "r1", UserMessage(content="active"))
    old_store.set_mode("locked-bot-sess", MODE_BOT, bot_id="mover")
    coordinator.update_bot("mover", session_id="locked-bot-sess")
    held_lock = SingletonLock(old_store.session_dir("locked-bot-sess") / LOCK_FILE)
    assert held_lock.acquire() is True
    try:
        with pytest.raises(ConfigurationError, match="locked"):
            coordinator.update_bot("mover", workspace=repo2)
        assert registry.get("mover").workspace == repo.resolve()
        assert old_store.session_mode("locked-bot-sess") == MODE_BOT
    finally:
        held_lock.release()
    with pytest.raises(ConfigurationError):
        coordinator.update_bot("mover", workspace=tmp_path / "does-not-exist")
    assert old_store.session_mode("locked-bot-sess") == MODE_BOT
    with pytest.raises(ConfigurationError):
        coordinator.update_bot("mover", workspace=repo2, max_concurrency=999)
    assert old_store.session_mode("locked-bot-sess") == MODE_BOT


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


async def test_a_base_ref_git_would_read_as_an_option_is_refused(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    manager = WorktreeManager(root=tmp_path / "worktrees")
    with pytest.raises(WorktreeError, match="base ref"):
        await manager.create("bot-a", "t-1", repo, base_ref="--detach")
    assert not (tmp_path / "worktrees").exists()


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


async def test_foreground_session_delete_releases_writer_lock_when_summary_races(tmp_path: Path, monkeypatch):
    from zettcode.sdk import external_session
    from zettcode.sdk.errors import SessionNotFoundError
    from zettcode.sdk.external_history import ExternalHistory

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


async def test_client_sessions_delete_does_not_clobber_a_concurrent_new_session(tmp_path: Path):
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.engine.storage.locks import SessionLocked
    from zettcode.sdk import Client
    from zettcode.sdk.errors import SessionLockedError

    repo = tmp_path / "repo"
    _init_git_repo(repo)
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


async def test_client_sessions_delete_refuses_a_session_not_owned_by_the_bot(tmp_path: Path):
    from zett_agent.messages import UserMessage

    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.sdk import Client
    from zettcode.sdk.errors import ConfigurationError

    repo = tmp_path / "repo"
    _init_git_repo(repo)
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
        gen_sid = client.session.id
        await client._agent.runtime.persistence.append(gen_sid, "r1", UserMessage(content="hello"))
        client.sessions.new()
        with pytest.raises(ConfigurationError, match="Refusing to delete session"):
            await client.sessions.delete(gen_sid, expected_bot_id="alpha")
        assert client._agent.runtime.persistence.session_dir(gen_sid).is_dir()
    finally:
        await client.aclose()


async def test_bot_coordinator_supports_external_harness_creation_dispatch_and_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from uuid import uuid4

    from zettcode.daemon.external import history_for
    from zettcode.daemon.state import Registry
    from zettcode.harness import Prompt, ToolCall, ToolOutcome
    from zettcode.sdk.bot_runner import BotCoordinator, read_worker_transcript
    from zettcode.sdk.bot_tasks import BotTask, BotTaskStore
    from zettcode.sdk.bots import BotRegistry
    from zettcode.sdk.errors import ConfigurationError
    from zettcode.sdk.types import DaemonInfo, Delivered
    from zettcode.sdk.worktrees import WorktreeManager

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemons"))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "worktrees")

    # Creating an external-harness Bot picks the harness's default daemon permission and persists harness.
    ext_bot = registry.create("Claude Bot", repo, harness="claude-code")
    assert ext_bot.harness == "claude-code"
    assert ext_bot.worker_permission == "auto"
    assert registry.get(ext_bot.bot_id).harness == "claude-code"

    with pytest.raises(ConfigurationError, match="Unknown harness"):
        registry.create("Bad Harness", repo, harness="not-a-harness")
    with pytest.raises(ConfigurationError, match="Invalid worker permission"):
        registry.create("Bad Perm", repo, harness="claude-code", worker_permission="bogus")
    full_ext = registry.create("Claude Full", repo, harness="claude-code", worker_permission="full")
    assert full_ext.worker_permission == "full"
    registry.delete(full_ext.bot_id)

    # Switching harness updates incompatible permission to the new harness default.
    switched = registry.update(ext_bot.bot_id, harness="zettcode")
    assert switched.harness == "zettcode"
    assert switched.worker_permission == "full"

    # Dispatching a task from a native Bot with a one-off external harness override adapts permission & model.
    native_bot = registry.create("Native", repo, session_id="bot-sess-1", model="gpt-5", effort="high")
    spawned: list[dict[str, Any]] = []
    worker_sid = str(uuid4())

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        spawned.append({"workspace": workspace, **kwargs})
        return DaemonInfo(
            session_id=worker_sid, status="idle", workspace=str(workspace), harness=kwargs.get("harness", "zettcode")
        )

    class _FakeClient:
        session = type("_S", (), {"id": "bot-sess-1"})()

        async def send(self, _to: str, _text: str, *, direct: bool = False, mode: str = "followup") -> Delivered:
            del mode
            return Delivered("worker", "delivered", direct=direct)

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        bot_client=lambda _b: _FakeClient(),  # type: ignore[arg-type,return-value]
    )
    task = await coordinator.dispatch_task(native_bot.bot_id, "External task", "Audit module", harness="claude-code")
    assert task.harness == "claude-code"
    assert task.permission == "auto"
    assert task.model is None and task.effort is None
    assert spawned and spawned[0]["harness"] == "claude-code" and spawned[0]["permission"] == "auto"
    assert BotTask.from_dict(task.to_dict()) == task

    # read_worker_transcript reads ExternalHistory for external-harness worker daemons.
    assert task.worktree_path is not None
    journal = history_for(Registry(), str(task.worktree_path), worker_sid)
    journal.initialize(worker_sid, "claude-code", "sonnet")
    t1 = journal.begin(Prompt("Audit module"), sender="bot", via="agent", group=None)
    journal.append_tool(t1, ToolCall("c1", "Read", {"file_path": "a.py"}))
    journal.append_tool(t1, ToolOutcome("c1", "contents"))
    journal.append(t1, "assistant", text="All ")
    journal.append(t1, "assistant", text="clean.")
    journal.append(t1, "end", text="All clean.")

    transcript = read_worker_transcript(task)
    assert transcript.daemon_session_id == worker_sid
    assert any(m.role == "user" and "Audit module" in m.text for m in transcript.messages)
    assert any(m.role == "tool" and m.tool_name == "Read" and m.text == "contents" for m in transcript.messages)
    assert any(m.role == "assistant" and m.text == "All clean." for m in transcript.messages)

    # BotRecord.from_dict never assigns native "full" to an external bot if role/concurrency is malformed,
    # and falls back to the harness's valid daemon permission (e.g. Codex workspace-write/read-only).
    from zettcode.sdk.bots import BotRecord
    from zettcode.sdk.harnesses import daemon_default_permission

    bad_role_ext = BotRecord.from_dict(
        {
            "bot_id": "ext-role",
            "name": "Ext",
            "workspace": str(repo),
            "harness": "claude-code",
            "role": "INVALID ROLE!!!",
            "worker_permission": "auto",
        }
    )
    assert bad_role_ext is not None
    assert bad_role_ext.role == "orchestrator"
    assert bad_role_ext.worker_permission == "auto"

    bad_perm_claude = BotRecord.from_dict(
        {
            "bot_id": "ext-claude",
            "name": "Claude",
            "workspace": str(repo),
            "harness": "claude-code",
            "worker_permission": "bogus",
        }
    )
    assert bad_perm_claude is not None
    assert bad_perm_claude.worker_permission == daemon_default_permission("claude-code")

    bad_perm_codex = BotRecord.from_dict(
        {
            "bot_id": "ext-codex",
            "name": "Codex",
            "workspace": str(repo),
            "harness": "codex",
            "worker_permission": "bogus",
        }
    )
    assert bad_perm_codex is not None
    codex_default = daemon_default_permission("codex")
    if codex_default is not None:
        assert bad_perm_codex.worker_permission == codex_default
    else:
        # Codex daemons are POSIX-only; on Windows preserve the stored permission string.
        assert bad_perm_codex.worker_permission == "bogus"


async def test_dispatch_task_retries_transient_unknown_session_race_and_succeeds(tmp_path: Path):
    """A brief pre-delivery ``no active session is called '<uuid>'`` race is retried until the worker registers."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("RaceBot", repo, bot_id="racebot", session_id="bot-sess")
    worker_uuid = "01a2ca74-535a-759e-9c04-cce63e99c66a"
    attempts = 0

    class _FlakyClient:
        def __init__(self) -> None:
            self.session = _FakeSession("bot-sess")
            self.calls: list[tuple[str, bool]] = []

        async def send(
            self,
            to: str,
            text: str,
            *,
            direct: bool = False,
            mode: str = "steer",
            images: Any = (),
            exact: bool = False,
        ) -> Any:
            nonlocal attempts
            del text, mode, images
            attempts += 1
            self.calls.append((to, exact))
            if attempts == 1:
                raise SendError("unknown", f"no active session is called '{to}'")
            if attempts == 2:
                raise SendError("gone", "the addressed session ID is no longer registered")
            return SimpleNamespace(direct=direct)

    client = _FlakyClient()
    stopped: list[str] = []

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        return DaemonInfo(session_id=worker_uuid, workspace=str(workspace), status="idle")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(session_id)
        return "stopped"

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [DaemonInfo(session_id=worker_uuid, workspace=str(repo), status="idle")],
        bot_client=lambda _record: client,  # type: ignore[arg-type,return-value]
    )
    coordinator._dispatch_send_timeout = 1.0
    coordinator._dispatch_retry_delays = (0.01, 0.01, 0.01)

    task = await coordinator.dispatch_task(bot.bot_id, "Race task", "Execute once registered")
    assert task.daemon_session_id == worker_uuid
    assert attempts == 3
    assert client.calls == [(worker_uuid, True), (worker_uuid, True), (worker_uuid, True)]
    assert stopped == []


async def test_dispatch_task_stops_retrying_immediately_when_worker_exits_and_cleans_up(tmp_path: Path):
    """If the worker dies before registering on the broker, fail immediately and roll back worktree/branch/record."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("DeadWorkerBot", repo, bot_id="deadbot", session_id="bot-sess")
    worker_uuid = "01a2ca74-535a-759e-9c04-cce63e99c66a"
    client = _FakeClient("bot-sess")
    client.error = SendError("unknown", f"no active session is called '{worker_uuid}'")
    created_paths: list[Path] = []
    stopped: list[str] = []

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        created_paths.append(workspace)
        return DaemonInfo(session_id=worker_uuid, workspace=str(workspace), status="idle")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(session_id)
        raise SessionNotFoundError("already gone")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [DaemonInfo(session_id=worker_uuid, workspace=str(repo), status="dead")],
        bot_client=lambda _record: client,  # type: ignore[arg-type,return-value]
    )
    coordinator._dispatch_send_timeout = 10.0

    before = subprocess.run(["git", "branch", "--list"], cwd=repo, capture_output=True, text=True).stdout
    with pytest.raises(SendError) as exc_info:
        await coordinator.dispatch_task(bot.bot_id, "Dead worker", "Should fail fast")
    assert exc_info.value.reason == "unknown"
    assert "exited before receiving" in str(exc_info.value)
    assert len(client.sent) == 1, "stopped retrying as soon as worker reported dead"
    assert stopped == [worker_uuid]
    assert len(created_paths) == 1 and not created_paths[0].exists()
    assert tasks.list_tasks(bot.bot_id) == []
    after = subprocess.run(["git", "branch", "--list"], cwd=repo, capture_output=True, text=True).stdout
    assert after == before


@pytest.mark.parametrize(
    ("reason", "msg"),
    [
        ("timeout", "did not answer in time"),
        ("lost", "connection ended"),
        ("gone", "@worker is no longer connected"),
    ],
)
async def test_dispatch_task_never_retries_ambiguous_or_mid_delivery_send_errors(tmp_path: Path, reason: str, msg: str):
    """At-most-once delivery: never retry ``timeout``, ``lost``, or mid-delivery ``gone``."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("NoDupBot", repo, bot_id="nodup", session_id="bot-sess")
    client = _FakeClient("bot-sess")
    client.error = SendError(reason, msg)

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        return DaemonInfo(session_id="d-nodup", workspace=str(workspace), status="idle")

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del session_id, force, keep
        return "stopped"

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [DaemonInfo(session_id="d-nodup", workspace=str(repo), status="idle")],
        bot_client=lambda _record: client,  # type: ignore[arg-type,return-value]
    )
    coordinator._dispatch_send_timeout = 1.0
    coordinator._dispatch_retry_delays = (0.01,)

    with pytest.raises(SendError) as exc_info:
        await coordinator.dispatch_task(bot.bot_id, "No dup", "Do not duplicate")
    assert exc_info.value.reason == reason
    assert len(client.sent) == 1, "at-most-once error must never be retried"
    assert tasks.list_tasks(bot.bot_id) == []


async def test_dispatch_task_falls_back_from_exact_on_older_broker_protocol_error(tmp_path: Path):
    """When an older broker refuses ``/messages/exact`` with ``protocol``, fall back to ordinary send once."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("CompatBot", repo, bot_id="compat", session_id="bot-sess")
    seen_exact: list[bool] = []

    class _CompatClient:
        session = _FakeSession("bot-sess")

        async def send(
            self,
            to: str,
            text: str,
            *,
            direct: bool = False,
            mode: str = "steer",
            images: Any = (),
            exact: bool = False,
        ) -> Any:
            del to, text, mode, images
            seen_exact.append(exact)
            if exact:
                raise SendError("protocol", "this broker does not support exact-ID sends; no message was sent")
            return SimpleNamespace(direct=direct)

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        return DaemonInfo(session_id="d-compat", workspace=str(workspace), status="idle")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        bot_client=lambda _record: _CompatClient(),  # type: ignore[arg-type,return-value]
    )

    task = await coordinator.dispatch_task(bot.bot_id, "Compat", "Run compat")
    assert task.daemon_session_id == "d-compat"
    assert seen_exact == [True, False]


async def test_dispatch_task_waits_for_bot_broker_registration_and_fails_before_creating_worktree(tmp_path: Path):
    """If the hosting Bot client is still connecting to the broker, wait before spawning; if unreachable, fail cleanly."""
    from broker_helpers import Host, client_for, session

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("ServerBot", repo, bot_id="srvbot", session_id="bot-live-sess")

    # 1. Offline broker client fails fast with SendError("offline") before creating any worktree or spawning.
    offline_bc = client_for(tmp_path / "no-broker")
    offline_bc.set_session(session("bot-live-sess"))
    offline_bc._supervisor = asyncio.create_task(asyncio.sleep(10))
    offline_client = SimpleNamespace(session=_FakeSession("bot-live-sess"), _link=SimpleNamespace(client=offline_bc))
    spawned: list[Path] = []

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        spawned.append(workspace)
        return DaemonInfo(session_id="worker-1", workspace=str(workspace), status="idle")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        bot_client=lambda _record: offline_client,  # type: ignore[arg-type,return-value]
    )
    coordinator._bot_broker_ready_timeout = 0.15
    try:
        with pytest.raises(SendError) as exc_info:
            await coordinator.dispatch_task(bot.bot_id, "Offline", "Do work")
        assert exc_info.value.reason == "offline"
        assert "not registered on the session broker" in str(exc_info.value)
        assert spawned == []
        assert not worktrees.root.exists(), "no worktree created when Bot broker link is offline"
    finally:
        offline_bc._supervisor.cancel()
        await asyncio.gather(offline_bc._supervisor, return_exceptions=True)

    # 2. Live broker: Bot client finishes registering AND worker registers slightly late -> dispatch succeeds!
    from zettcode.broker.models import Receipt as BrokerReceipt
    from zettcode.broker.models import SessionInfo as BrokerSessionInfo

    host = Host(tmp_path / "broker")
    await host.start()
    bot_bc = client_for(host.directory)
    bot_bc.set_session(session("bot-live-sess", "ServerBot"))
    worker_uuid = "01a2ca74-535a-759e-9c04-cce63e99c66a"
    worker_bc = client_for(host.directory)
    received: list[str] = []
    worker_bc.on_message = lambda inc: received.append(inc.text) or BrokerReceipt(True, disposition="started")
    worker_bc.set_session(BrokerSessionInfo(worker_uuid, "Worker", str(repo), "idle", direct=True))
    try:
        await bot_bc.start()  # Not awaited yet: dispatch_task must wait for Bot registration itself.

        class _LiveBotClient:
            def __init__(self) -> None:
                self.session = _FakeSession("bot-live-sess")
                self._link = SimpleNamespace(client=bot_bc)

            async def send(
                self,
                to: str,
                text: str,
                *,
                direct: bool = False,
                mode: str = "followup",
                exact: bool = False,
            ) -> Any:
                from zettcode.broker.models import SendError as BrokerSendError
                from zettcode.broker.protocol import VIA_USER

                try:
                    return await bot_bc.send(to, text, via=VIA_USER, direct=direct, mode=mode, exact=exact)
                except BrokerSendError as err:
                    raise SendError(err.reason, str(err)) from err

        async def delayed_worker_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
            # Simulate a worker whose broker registration finishes 120ms after spawn returns.
            async def register_soon() -> None:
                await asyncio.sleep(0.12)
                await worker_bc.start()

            asyncio.create_task(register_soon())
            return DaemonInfo(session_id=worker_uuid, workspace=str(workspace), status="idle")

        live_coordinator = BotCoordinator(
            registry=registry,
            tasks=tasks,
            worktrees=worktrees,
            spawn_worker=delayed_worker_spawn,
            stop_worker=lambda *_a, **_k: asyncio.sleep(0, result="stopped"),
            list_workers=lambda: [DaemonInfo(session_id=worker_uuid, workspace=str(repo), status="idle")],
            bot_client=lambda _record: _LiveBotClient(),  # type: ignore[arg-type,return-value]
        )
        task = await live_coordinator.dispatch_task(bot.bot_id, "Delayed worker", "Run end-to-end")
        assert task.daemon_session_id == worker_uuid
        assert len(received) == 1 and "Run end-to-end" in received[0]
    finally:
        await worker_bc.close()
        await bot_bc.close()
        await host.stop()


@pytest.mark.parametrize("mode", ["disconnected", "conflicted"])
async def test_dispatch_task_not_registered_retry_backs_off_without_busy_spinning(tmp_path: Path, mode: str):
    """When ``wait_registered`` returns ``False`` immediately, ``not_registered`` retries back off instead of spinning."""
    import time

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")

    send_calls = 0
    wait_connected_calls = 0
    wait_registered_calls = 0

    class _ImmediateFalseBroker:
        def __init__(self, connected: bool) -> None:
            self.connected = connected
            self.conflict = "duplicate session" if connected else None
            self.last_error: str | None = None
            self._supervisor = None
            self._pusher = None
            self._closing = False

        async def wait_connected(self, timeout: float) -> bool:
            nonlocal wait_connected_calls
            del timeout
            wait_connected_calls += 1
            return False

        async def wait_registered(self, timeout: float) -> bool:
            nonlocal wait_registered_calls
            del timeout
            wait_registered_calls += 1
            return False

    broker_stub = _ImmediateFalseBroker(connected=(mode == "conflicted"))

    class _SpinClient:
        def __init__(self) -> None:
            self.session = _FakeSession("bot-spin-sess")
            self._link = SimpleNamespace(client=broker_stub)

        async def send(
            self,
            to: str,
            text: str,
            *,
            direct: bool = False,
            mode: str = "steer",
            exact: bool = False,
        ) -> Any:
            nonlocal send_calls
            del to, text, direct, mode, exact
            send_calls += 1
            raise SendError("not_registered", "session is not registered")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        list_workers=lambda: [DaemonInfo(session_id="d-spin", workspace=str(repo), status="idle")],
    )
    coordinator._dispatch_send_timeout = 0.22
    coordinator._dispatch_retry_delays = (0.05, 0.05, 0.05)

    started = time.monotonic()
    with pytest.raises(SendError) as exc_info:
        await coordinator._send_worker_brief(
            _SpinClient(),  # type: ignore[arg-type]
            DaemonInfo(session_id="d-spin", workspace=str(repo), status="idle"),
            "hello",
        )
    elapsed = time.monotonic() - started
    assert exc_info.value.reason == "not_registered"
    # With 0.05s backoff over 0.22s, we should attempt ~5-6 times, never hundreds/thousands of busy-spin iterations.
    assert 2 <= send_calls <= 8, f"mode={mode}: unexpected send_calls={send_calls} in {elapsed:.3f}s"
    assert elapsed >= 0.20, f"mode={mode}: exited too early ({elapsed:.3f}s)"
    if mode == "disconnected":
        assert wait_connected_calls == send_calls - 1
        assert wait_registered_calls == 0
    else:
        assert wait_connected_calls == 0
        assert wait_registered_calls == send_calls - 1


async def test_dispatch_task_fails_fast_when_broker_client_is_closed_before_creating_worktree(tmp_path: Path):
    """A closed ``BrokerClient`` must fail fast with ``SendError('offline')`` before creating a worktree or worker."""
    import time

    from broker_helpers import client_for, session

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("ClosedBot", repo, bot_id="closedbot", session_id="bot-closed-sess")

    closed_bc = client_for(tmp_path / "no-broker")
    closed_bc.set_session(session("bot-closed-sess"))
    await closed_bc.close()
    assert closed_bc._closing is True
    assert closed_bc._supervisor is None and closed_bc._pusher is None and not closed_bc.connected

    closed_client = SimpleNamespace(
        session=_FakeSession("bot-closed-sess"),
        _link=SimpleNamespace(client=closed_bc),
    )
    spawned: list[Path] = []

    async def fake_spawn(workspace: Path, **_kwargs: Any) -> DaemonInfo:
        spawned.append(workspace)
        return DaemonInfo(session_id="worker-never", workspace=str(workspace), status="idle")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        spawn_worker=fake_spawn,
        bot_client=lambda _record: closed_client,  # type: ignore[arg-type,return-value]
    )
    coordinator._bot_broker_ready_timeout = 5.0

    started = time.monotonic()
    with pytest.raises(SendError) as exc_info:
        await coordinator.dispatch_task(bot.bot_id, "Closed", "Should not create worktree")
    elapsed = time.monotonic() - started

    assert exc_info.value.reason == "offline"
    assert "closed" in str(exc_info.value)
    assert elapsed < 0.5, f"closed BrokerClient should fail fast, took {elapsed:.3f}s"
    assert spawned == []
    assert not worktrees.root.exists(), "no worktree created when BrokerClient is closed"
    assert tasks.list_tasks(bot.bot_id) == []


async def test_send_worker_brief_stale_roster_and_stale_registered_never_zero_delay_spin(tmp_path: Path):
    """Stale roster (``gone``) and stale ``wait_registered() -> True`` (``not_registered``) must not busy-spin."""
    import time

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")

    # 1. Stale roster: session_id is already present in local roster while HTTP /messages/exact returns ``gone``.
    gone_calls = 0

    class _StaleRosterBroker:
        def __init__(self) -> None:
            self.connected = True
            self.roster = (SimpleNamespace(session_id="d-stale"),)
            self._listeners: set[Any] = set()

        def subscribe_roster(self, listener: Any) -> Any:
            self._listeners.add(listener)
            return lambda: self._listeners.discard(listener)

    stale_roster_broker = _StaleRosterBroker()

    class _GoneClient:
        def __init__(self) -> None:
            self.session = _FakeSession("bot-stale-roster")
            self._link = SimpleNamespace(client=stale_roster_broker)

        async def send(
            self,
            to: str,
            text: str,
            *,
            direct: bool = False,
            mode: str = "steer",
            exact: bool = False,
        ) -> Any:
            nonlocal gone_calls
            del to, text, direct, mode, exact
            gone_calls += 1
            raise SendError("gone", "the addressed session ID is no longer registered")

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        list_workers=lambda: [DaemonInfo(session_id="d-stale", workspace=str(repo), status="idle")],
    )
    coordinator._dispatch_send_timeout = 0.22
    coordinator._dispatch_retry_delays = (0.05, 0.05, 0.05)

    started = time.monotonic()
    with pytest.raises(SendError) as gone_exc:
        await coordinator._send_worker_brief(
            _GoneClient(),  # type: ignore[arg-type]
            DaemonInfo(session_id="d-stale", workspace=str(repo), status="idle"),
            "hello",
        )
    gone_elapsed = time.monotonic() - started
    assert gone_exc.value.reason == "gone"
    assert 2 <= gone_calls <= 8, f"stale roster spun: gone_calls={gone_calls} in {gone_elapsed:.3f}s"
    assert gone_elapsed >= 0.20, f"stale roster exited too early ({gone_elapsed:.3f}s)"

    # 2. Absent -> present transition via ``subscribe_roster`` still wakes early and unsubscribes cleanly.
    class _TransitionBroker:
        def __init__(self) -> None:
            self.roster: tuple[Any, ...] = ()
            self._listeners: set[Any] = set()

        def subscribe_roster(self, listener: Any) -> Any:
            self._listeners.add(listener)
            return lambda: self._listeners.discard(listener)

        def publish(self, entries: tuple[Any, ...]) -> None:
            self.roster = entries
            for listener in tuple(self._listeners):
                listener(entries)

    transition_broker = _TransitionBroker()

    async def arrive_soon() -> None:
        await asyncio.sleep(0.03)
        transition_broker.publish((SimpleNamespace(session_id="d-wake"),))

    wake_task = asyncio.create_task(arrive_soon())
    try:
        t0 = time.monotonic()
        await coordinator._wait_for_peer_or_delay(transition_broker, "d-wake", 0.5)
        wake_elapsed = time.monotonic() - t0
    finally:
        await wake_task
    assert wake_elapsed < 0.25, f"absent -> present should wake early, took {wake_elapsed:.3f}s"
    assert not transition_broker._listeners, "roster listener must be unsubscribed"

    # 3. Stale local registration: ``wait_registered`` returns ``True`` in 0 ms while HTTP returns ``not_registered``.
    not_reg_calls = 0

    class _ImmediateTrueBroker:
        connected = True
        conflict = None
        _closing = False

        async def wait_registered(self, timeout: float) -> bool:
            del timeout
            return True

    class _NotRegisteredClient:
        def __init__(self) -> None:
            self.session = _FakeSession("bot-stale-reg")
            self._link = SimpleNamespace(client=_ImmediateTrueBroker())

        async def send(
            self,
            to: str,
            text: str,
            *,
            direct: bool = False,
            mode: str = "steer",
            exact: bool = False,
        ) -> Any:
            nonlocal not_reg_calls
            del to, text, direct, mode, exact
            not_reg_calls += 1
            raise SendError("not_registered", "session is not registered")

    started = time.monotonic()
    with pytest.raises(SendError) as nr_exc:
        await coordinator._send_worker_brief(
            _NotRegisteredClient(),  # type: ignore[arg-type]
            DaemonInfo(session_id="d-stale", workspace=str(repo), status="idle"),
            "hello",
        )
    nr_elapsed = time.monotonic() - started
    assert nr_exc.value.reason == "not_registered"
    assert 2 <= not_reg_calls <= 8, f"stale wait_registered spun: calls={not_reg_calls} in {nr_elapsed:.3f}s"
    assert nr_elapsed >= 0.20, f"stale wait_registered exited too early ({nr_elapsed:.3f}s)"


async def test_send_worker_brief_retries_transient_offline_and_fails_fast_when_unrecoverable(tmp_path: Path):
    """Pre-delivery ``offline`` retries when the broker can reconnect, and fails fast when closed/conflicted/absent."""
    import time

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")

    # 1. Recoverable transient broker restart: retries via wait_connected + wait_registered and succeeds.
    class _ReconnectingBroker:
        def __init__(self) -> None:
            self.connected = False
            self.conflict: str | None = None
            self._closing = False
            self._finder = SimpleNamespace(incompatible=False)
            self.wait_connected_calls = 0
            self.wait_registered_calls = 0

        async def wait_connected(self, timeout: float) -> bool:
            del timeout
            self.wait_connected_calls += 1
            await asyncio.sleep(0.02)
            self.connected = True
            return True

        async def wait_registered(self, timeout: float) -> bool:
            del timeout
            self.wait_registered_calls += 1
            await asyncio.sleep(0.01)
            return True

    reconnecting = _ReconnectingBroker()
    send_attempts = 0

    class _ReconnectingClient:
        def __init__(self) -> None:
            self.session = _FakeSession("bot-reconn")
            self._link = SimpleNamespace(client=reconnecting)

        async def send(
            self,
            to: str,
            text: str,
            *,
            direct: bool = False,
            mode: str = "steer",
            exact: bool = False,
        ) -> Any:
            nonlocal send_attempts
            del to, text, mode, exact
            send_attempts += 1
            if not reconnecting.connected:
                raise SendError("offline", "not connected to the session broker")
            return SimpleNamespace(direct=direct)

    coordinator = BotCoordinator(
        registry=registry,
        tasks=tasks,
        worktrees=worktrees,
        list_workers=lambda: [DaemonInfo(session_id="d-reconn", workspace=str(repo), status="idle")],
    )
    coordinator._dispatch_send_timeout = 1.0
    coordinator._dispatch_retry_delays = (0.05, 0.05)

    delivered = await coordinator._send_worker_brief(
        _ReconnectingClient(),  # type: ignore[arg-type]
        DaemonInfo(session_id="d-reconn", workspace=str(repo), status="idle"),
        "brief",
    )
    assert delivered.direct is True
    assert send_attempts == 2
    assert reconnecting.wait_connected_calls == 1
    assert reconnecting.wait_registered_calls == 1

    # 2. Unrecoverable offline states (no broker client, _closing, conflict, incompatible) fail fast on attempt 1.
    cases: list[tuple[str, Any]] = [
        ("absent", None),
        ("closing", SimpleNamespace(connected=False, _closing=True, conflict=None, _finder=None)),
        ("conflict", SimpleNamespace(connected=False, _closing=False, conflict="duplicate session", _finder=None)),
        (
            "incompatible",
            SimpleNamespace(
                connected=False,
                _closing=False,
                conflict=None,
                _finder=SimpleNamespace(incompatible=True),
            ),
        ),
    ]
    for label, broker_obj in cases:
        calls = 0

        class _OfflineClient:
            def __init__(self, bc: Any, name: str) -> None:
                self.session = _FakeSession(f"bot-{name}")
                if bc is not None:
                    self._link = SimpleNamespace(client=bc)

            async def send(
                self,
                to: str,
                text: str,
                *,
                direct: bool = False,
                mode: str = "steer",
                exact: bool = False,
            ) -> Any:
                nonlocal calls
                del to, text, direct, mode, exact
                calls += 1
                raise SendError("offline", "not connected to the session broker")

        t0 = time.monotonic()
        with pytest.raises(SendError) as exc_info:
            await coordinator._send_worker_brief(
                _OfflineClient(broker_obj, label),  # type: ignore[arg-type]
                DaemonInfo(session_id="d-reconn", workspace=str(repo), status="idle"),
                "brief",
            )
        elapsed = time.monotonic() - t0
        assert exc_info.value.reason == "offline", label
        assert calls == 1, f"{label}: expected 1 attempt without retry, got {calls}"
        assert elapsed < 0.2, f"{label}: expected fail-fast, took {elapsed:.3f}s"
