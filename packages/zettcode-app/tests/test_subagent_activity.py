"""A subagent updates its own running row, never the transcript or the tool's result."""

import pytest
from zett_agent.events import AgentEvent, AgentEventType

from zettcode.app.agent.conversation.projection import TranscriptProjector
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.ui.widgets.transcript import TranscriptSource
from zettcode.engine.extensions.relay import SUBAGENT_ACTIVITY
from zettcode.plugin_api.entries import EntryStatus, TaskEntry
from zettcode.plugin_api.presenters import ToolDisplayMode
from zettcode.sdk.events import ToolFinished, ToolStarted
from zettcode.tui import DARK
from zettcode.tui.render import display_width


@pytest.mark.parametrize("mode", tuple(ToolDisplayMode))
async def test_activity_replaces_one_line_on_the_matching_running_task(mode):
    transcript = Transcript()
    transcript.set_tool_display(mode)
    projector = TranscriptProjector(transcript)
    projector.begin_turn("delegate")
    for call in ("a", "b"):
        projector.project(ToolStarted("parent", call, "task", {"subagent_type": "explore", "description": call}))
    left, right = (entry for entry in transcript.entries if isinstance(entry, TaskEntry))
    source = TranscriptSource(transcript, theme=DARK)

    def rows(width=80):
        return [source.line(index, width).text for index in range(source.count(width))]

    async def activity(call, text):
        await projector.dispatch(
            AgentEvent(
                AgentEventType.CUSTOM,
                "parent",
                name=SUBAGENT_ACTIVITY,
                payload={"call_id": call, "activity": text},
            )
        )

    opening = rows()
    assert sum("Starting subagent" in row for row in opening) == 2
    await activity("b", "Reading src/app.py")
    updated = rows()
    assert len(updated) == len(opening)
    assert [new.strip() for old, new in zip(opening, updated, strict=True) if old != new] == ["└ Reading src/app.py"]
    assert left.activity == "" and right.text == ""
    await activity("b", "Searching files")
    assert any("Searching files" in row for row in rows()) and not any("Reading" in row for row in rows())
    # A fast tool may start and finish before the view next paints. Its work still shows on that frame.
    await activity("b", "Reading src/app.py")
    await activity("b", "Read src/app.py · Waiting for model")
    waiting = rows()
    assert len(waiting) == len(opening)
    assert any("Read src/app.py · Waiting for model" in row for row in waiting)
    assert any("Read src/app.py" in row for row in rows(24)), "prefer the recent action at narrow widths"
    assert all(display_width(row) <= 16 for row in rows(16))

    await activity("a", "Waiting for model\nsecond line")
    assert left.activity == "", "malformed events must not break the one-line promise"
    await activity("a", "Waiting for model")
    projector.project(ToolFinished("parent", "b", "task", '{"content": "child report"}', True))
    await activity("b", "late activity")
    assert right.text == "child report" and right.activity == ""
    assert not any("Read src/app.py" in row or "late activity" in row for row in rows())
    if mode is ToolDisplayMode.DETAILED:
        assert any("child report" in row for row in rows())

    transcript.finish_running_rows("Interrupted")
    assert left.status is EntryStatus.SKIPPED and left.activity == "" and left.text == "Interrupted"
    assert not any("Waiting for model" in row for row in rows())
