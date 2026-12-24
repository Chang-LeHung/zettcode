"""Server JSON serialization of Bot task records and their status counts."""

from __future__ import annotations

from pathlib import Path

from zettcode.sdk.bot_tasks import BotTask, TaskStatus
from zettcode.server.serialize import bot_task_counts_out, bot_task_out


def test_bot_task_out_serializes_the_task_record_fields():
    task = BotTask(
        task_id="t1",
        bot_id="orchestrator",
        title="Build API",
        prompt="Add endpoints",
        status="completed",
        note="merged after checks",
        branch="bot/orchestrator/t1",
        worktree_path=Path("/tmp/wt/t1"),
        daemon_session_id="d-1",
        model="gpt-5",
        effort="high",
        permission="safe",
        base_ref="main",
        created_at=10.0,
        updated_at=20.0,
    )
    payload = bot_task_out(task).model_dump()
    assert payload == {
        "task_id": "t1",
        "bot_id": "orchestrator",
        "title": "Build API",
        "prompt": "Add endpoints",
        "status": "completed",
        "note": "merged after checks",
        "branch": "bot/orchestrator/t1",
        "base_ref": "main",
        "worktree_path": str(Path("/tmp/wt/t1")),
        "daemon_session_id": "d-1",
        "permission": "safe",
        "model": "gpt-5",
        "effort": "high",
        "created_at": 10.0,
        "updated_at": 20.0,
    }

    plain = bot_task_out(BotTask(task_id="t2", bot_id="orchestrator", title="Task", prompt="Do it")).model_dump()
    assert plain["status"] == "running"
    assert plain["note"] == ""
    assert plain["branch"] == ""
    assert plain["base_ref"] is None
    assert plain["worktree_path"] is None
    for old in (
        "depends_on",
        "summary",
        "output_excerpt",
        "error",
        "review_status",
        "review_note",
        "warning",
        "started_at",
        "finished_at",
        "pending",
    ):
        assert old not in plain


def test_bot_task_counts_out_tallies_the_four_stored_statuses():
    statuses: tuple[TaskStatus, ...] = ("running", "running", "completed", "failed", "cancelled")
    tasks = [
        BotTask(task_id=f"t{i}", bot_id="b", title="T", prompt="P", status=status) for i, status in enumerate(statuses)
    ]
    counts = bot_task_counts_out(tasks).model_dump()
    assert counts == {"running": 2, "completed": 1, "failed": 1, "cancelled": 1, "total": 5}
    assert bot_task_counts_out(()).model_dump() == {
        "running": 0,
        "completed": 0,
        "failed": 0,
        "cancelled": 0,
        "total": 0,
    }
