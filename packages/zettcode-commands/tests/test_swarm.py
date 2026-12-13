"""Swarm delegates through an ordinary agent turn without elevating permission."""

import pytest

from zettcode.commands.swarm import Swarm
from zettcode.plugin_api import PlainCommandContext, TextCommandResult, TurnCommandResult


def test_swarm_preserves_task_and_coordinates_through_existing_tools():
    task = '评审变更\n查 "空 格" 和 {literal}'
    result = Swarm().start(PlainCommandContext(argument=task, level="full"))
    assert isinstance(result, TurnCommandResult)
    assert result.shown == f"/swarm {task}"
    assert result.prompt.endswith(task)
    assert "at most four assignments" in result.prompt
    assert 'manage_group(action="create", group=NAME)' in result.prompt
    assert 'manage_group(action="add", group=NAME, members=WORKER_ID)' in result.prompt
    assert "--permission safe --parent-session-id self --json" in result.prompt
    assert "`ZETTCODE_SESSION_ID`" in result.prompt
    assert "--permission full" not in result.prompt
    assert 'send_message(to=WORKER_ID, mode="followup"' in result.prompt
    assert "Delivery is not completion" in result.prompt


@pytest.mark.parametrize("level", ["ask", "safe", "deny", "unknown"])
def test_swarm_does_not_elevate_permission(level):
    result = Swarm().start(PlainCommandContext(argument="review changes", level=level))
    assert isinstance(result, TextCommandResult)
    assert "/permission full" in result.notification
    assert "No task was sent" in result.notification


def test_swarm_requires_a_task():
    with pytest.raises(ValueError, match="Usage: /swarm <task>"):
        Swarm().start(PlainCommandContext(argument=" \n "))
