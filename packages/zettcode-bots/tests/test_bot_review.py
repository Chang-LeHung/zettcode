"""Review workflow for Bot tasks: guarded persistence, model tool, and roles."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zettcode.bots import ORCHESTRATOR_ROLE
from zettcode.bots.extension import BOT_REVIEW_TASK_TOOL, BotOrchestratorExtension
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTask, BotTaskStore
from zettcode.sdk.bots import BotRecord, BotRegistry
from zettcode.sdk.errors import BotNotFoundError, BotTaskNotFoundError, ConfigurationError
from zettcode.sdk.worktrees import WorktreeManager


def _make_coordinator(tmp_path: Path, changes: list[str] | None = None) -> BotCoordinator:
    return BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        on_change=changes.append if changes is not None else None,
    )


def _complete_task(
    coordinator: BotCoordinator,
    tmp_path: Path,
    bot: BotRecord,
    *,
    task_id: str = "t1",
    generation: str | None = None,
) -> BotTask:
    store = coordinator.tasks
    store.enqueue(
        bot.bot_id,
        "Implement feature",
        "Implement it and run tests.",
        task_id=task_id,
        bot_generation=bot.generation if generation is None else generation,
    )
    store.mark_running(
        bot.bot_id,
        task_id,
        worktree_path=tmp_path / "worktree",
        branch="bot/reviewer/t1",
        daemon_session_id="daemon-1",
    )
    completed = store.mark_completed(
        bot.bot_id,
        task_id,
        summary="Implemented and tests pass",
        expected_daemon_session_id="daemon-1",
        require_running=True,
    )
    assert completed is not None
    return completed


def test_review_status_and_note_persist_across_store_reloads(tmp_path: Path):
    now = [100.0]
    store = BotTaskStore(tmp_path / "tasks", clock=lambda: now[0])
    store.enqueue("reviewer", "Task", "Prompt", task_id="t1", bot_generation="gen-1")

    # Only completed tasks can be reviewed.
    with pytest.raises(ConfigurationError, match="only completed tasks"):
        store.review_task("reviewer", "t1", review_status="accepted")
    assert store.get_task("reviewer", "t1").review_status is None

    store.mark_running(
        "reviewer",
        "t1",
        worktree_path=tmp_path / "wt",
        branch="b1",
        daemon_session_id="d1",
    )
    completed = store.mark_completed("reviewer", "t1", summary="done", require_running=True)
    assert completed is not None

    now[0] = 250.0
    reviewed = store.review_task(
        "reviewer",
        "t1",
        review_status="needs_changes",
        review_note="  Add regression coverage.  ",
        expected_bot_generation="gen-1",
    )
    assert reviewed is not None
    assert reviewed.review_status == "needs_changes"
    assert reviewed.review_note == "Add regression coverage."
    assert reviewed.updated_at == 250.0

    reloaded = BotTaskStore(tmp_path / "tasks").get_task("reviewer", "t1")
    assert reloaded.review_status == "needs_changes"
    assert reloaded.review_note == "Add regression coverage."
    assert reloaded.to_dict()["review_status"] == "needs_changes"
    assert reloaded.to_dict()["review_note"] == "Add regression coverage."

    # A later review replaces the verdict.
    now[0] = 300.0
    accepted = store.review_task("reviewer", "t1", review_status="accepted", review_note="Verified")
    assert accepted is not None
    assert accepted.review_status == "accepted"
    assert accepted.review_note == "Verified"


def test_review_rejects_bad_status_other_tasks_and_uncommitted_generation(tmp_path: Path):
    store = BotTaskStore(tmp_path / "tasks")
    store.enqueue("alpha", "Task", "Prompt", task_id="t1", bot_generation="gen-1")
    store.mark_running("alpha", "t1", worktree_path=tmp_path / "wt", branch="b1", daemon_session_id="d1")
    store.mark_completed("alpha", "t1", summary="done", require_running=True)
    store.enqueue("beta", "Other", "Prompt", task_id="t2", bot_generation="gen-2")
    store.mark_running("beta", "t2", worktree_path=tmp_path / "wt2", branch="b2", daemon_session_id="d2")
    store.mark_completed("beta", "t2", summary="done", require_running=True)

    with pytest.raises(ConfigurationError, match="Invalid review status"):
        store.review_task("alpha", "t1", review_status="approved")
    with pytest.raises(BotTaskNotFoundError):
        store.review_task("alpha", "t2", review_status="accepted")
    with pytest.raises(BotTaskNotFoundError):
        store.review_task("alpha", "missing", review_status="accepted")

    # A stale expected generation returns None and leaves the task untouched.
    assert (
        store.review_task(
            "alpha",
            "t1",
            review_status="accepted",
            review_note="stale",
            expected_bot_generation="gen-old",
        )
        is None
    )
    assert store.get_task("alpha", "t1").review_status is None

    # A failed liveness guard prevents the write atomically.
    def _deleted() -> None:
        raise BotNotFoundError("Bot 'alpha' is deleted or being deleted")

    with pytest.raises(BotNotFoundError):
        store.review_task("alpha", "t1", review_status="accepted", verify_bot=_deleted)
    assert store.get_task("alpha", "t1").review_status is None


async def test_bot_review_task_tool_records_verdict_and_notifies_listeners(tmp_path: Path):
    changes: list[str] = []
    coordinator = _make_coordinator(tmp_path, changes)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Reviewer", repo, bot_id="reviewer")
    _complete_task(coordinator, tmp_path, bot)
    changes.clear()

    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    tool = ext._review_tool(bot.bot_id)
    assert tool.name == BOT_REVIEW_TASK_TOOL

    payload = json.loads(
        await tool.handler(
            task_id="t1",
            review_status="needs_changes",
            review_note="Missing unit test for the error path.",
        )
    )
    assert payload["task_id"] == "t1"
    assert payload["status"] == "completed"
    assert payload["review_status"] == "needs_changes"
    assert payload["review_note"] == "Missing unit test for the error path."
    assert coordinator.get_task(bot.bot_id, "t1").review_status == "needs_changes"
    assert changes == [bot.bot_id]

    # Re-reviewing with accepted updates the stored verdict and emits another change.
    accepted = json.loads(await tool.handler(task_id="t1", review_status="accepted", review_note="All checks pass"))
    assert accepted["review_status"] == "accepted"
    assert coordinator.get_task(bot.bot_id, "t1").review_note == "All checks pass"
    assert changes == [bot.bot_id, bot.bot_id]


async def test_bot_review_task_tool_refuses_invalid_incomplete_and_stale_targets(tmp_path: Path):
    changes: list[str] = []
    coordinator = _make_coordinator(tmp_path, changes)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Reviewer", repo, bot_id="reviewer")
    coordinator.tasks.enqueue(bot.bot_id, "Pending", "Wait", task_id="pending", bot_generation=bot.generation)
    _complete_task(coordinator, tmp_path, bot, task_id="done")
    changes.clear()

    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    tool = ext._review_tool(bot.bot_id)

    invalid = json.loads(await tool.handler(task_id="done", review_status="maybe"))
    assert "Invalid review_status" in invalid["error"]
    pending = json.loads(await tool.handler(task_id="pending", review_status="accepted"))
    assert "only completed tasks" in pending["error"]
    missing = json.loads(await tool.handler(task_id="nope", review_status="accepted"))
    assert "Unknown task" in missing["error"]
    assert changes == []
    assert coordinator.get_task(bot.bot_id, "done").review_status is None

    # Recreate the Bot under the same id: the completed task keeps its old generation and cannot be reviewed.
    coordinator.registry.delete(bot.bot_id)
    recreated = coordinator.create_bot("Reviewer", repo, bot_id="reviewer")
    assert recreated.generation != bot.generation
    stale = json.loads(await tool.handler(task_id="done", review_status="accepted"))
    assert "older Bot generation" in stale["error"]
    assert coordinator.get_task(bot.bot_id, "done").review_status is None

    # A deleting Bot is refused before the ledger write.
    coordinator.registry.mark_deleting(recreated.bot_id)
    deleting = json.loads(await tool.handler(task_id="done", review_status="accepted"))
    assert "Unknown bot" in deleting["error"] or "deleted or being deleted" in deleting["error"]
    assert coordinator.tasks.get_task(bot.bot_id, "done").review_status is None


def test_orchestrator_role_prompt_teaches_bot_review_task():
    assert "bot_review_task" in ORCHESTRATOR_ROLE.system_prompt
    assert "needs_changes" in ORCHESTRATOR_ROLE.system_prompt
