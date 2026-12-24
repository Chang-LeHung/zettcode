"""Server JSON serialization of Bot tasks carries the review verdict and note."""

from __future__ import annotations

from zettcode.sdk.bot_tasks import BotTask
from zettcode.server.serialize import bot_task_out


def test_bot_task_out_serializes_review_status_and_note():
    task = BotTask(
        task_id="t1",
        bot_id="reviewer",
        title="Review API",
        prompt="Review it",
        status="completed",
        review_status="needs_changes",
        review_note="Add regression coverage",
    )
    payload = bot_task_out(task).model_dump()
    assert payload["review_status"] == "needs_changes"
    assert payload["review_note"] == "Add regression coverage"

    plain = bot_task_out(BotTask(task_id="t2", bot_id="reviewer", title="Task", prompt="Do it")).model_dump()
    assert plain["review_status"] is None
    assert plain["review_note"] == ""
