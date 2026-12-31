"""A search the endpoint ran: one row, with the query, the pages, and no payload.

The call and its result are not messages — the framework reports them as events, and the store keeps them only as the
answer's opaque ``replay_blocks`` — so this is the pair of paths that have to agree: the live event flow, and the walk
of a stored branch after the session is reopened.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from zett_agent.events import AgentEvent, AgentEventType
from zett_agent.messages import AssistantMessage, UserMessage
from zett_agent.model import ServerToolCall, ServerToolInputDelta, ServerToolResult

from zettcode.app.agent.conversation.projection import TranscriptProjector
from zettcode.app.agent.conversation.replay import replay
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.engine.server_tools import (
    MAX_RESULTS,
    ServerToolRun,
    describe_output,
    describe_search,
    runs_in_blocks,
)
from zettcode.engine.storage import SessionStore
from zettcode.plugin_api.entries import EntryStatus

#: One answer as Anthropic records it: the query, ten pages, and the encrypted payloads between them.
BLOCKS = (
    {"type": "thinking", "thinking": "", "signature": "sig"},
    {
        "type": "server_tool_use",
        "id": "call-1",
        "name": "web_search",
        "input": {"query": "zettcode github"},
    },
    {
        "type": "web_search_tool_result",
        "tool_use_id": "call-1",
        "content": [
            {
                "type": "web_search_result",
                "title": f"Page {number}",
                "url": f"https://example.com/{number}",
                "encrypted_content": "SECRET-PAYLOAD",
            }
            for number in range(1, 11)
        ],
    },
    {"type": "text", "text": "Here is the answer."},
)


def _rows(transcript: Transcript) -> list[tuple[str, str, str]]:
    """Return each tool row as ``(tool, title, text)``, the parts a reader recognises."""
    return [
        (entry.tool, entry.title, getattr(entry, "text", ""))
        for entry in transcript.entries
        if getattr(entry, "kind", None) == "tool"
    ]


async def _live(streamed: bool = False) -> Transcript:
    """Run the events one hosted search emits through the projector the shell installs.

    Args:
        streamed: Open the call with no input and send the query in fragments, the way an endpoint may.
    """
    transcript = Transcript()
    projector = TranscriptProjector(transcript)
    projector.begin_turn("search for zettcode")
    opening = None if streamed else {"query": "zettcode github"}
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_STARTED,
            "s",
            server_tool_call=ServerToolCall("call-1", "web_search", opening),
        )
    )
    if streamed:
        for fragment in ('{"quer', 'y": "zett', 'code github"}'):
            await projector.dispatch(
                AgentEvent(
                    AgentEventType.SERVER_TOOL_INPUT_DELTA,
                    "s",
                    server_tool_input_delta=ServerToolInputDelta("call-1", fragment),
                )
            )
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_COMPLETED,
            "s",
            server_tool_result=ServerToolResult("call-1", "web_search", {"content": BLOCKS[2]["content"]}),
        )
    )
    await projector.dispatch(
        AgentEvent(AgentEventType.RUN_COMPLETED, "s", message=AssistantMessage(content="Here is the answer."))
    )
    return transcript


async def _stored(tmp_path: Path) -> Transcript:
    """Store the same answer as the runtime does, then walk the branch the way reopening a session does."""
    store = SessionStore(tmp_path)
    await store.append("s", "req", UserMessage(content="search for zettcode"))
    await store.append(
        "s",
        "req",
        AssistantMessage(
            content="Here is the answer.", provider="anthropic", model="deepseek-flash", replay_blocks=BLOCKS
        ),
    )
    return replay(store.read("s")).transcript


# -- the row -------------------------------------------------------------------------------------------------------


async def test_a_query_that_streams_in_still_reaches_the_row(tmp_path: Path):
    """An endpoint may open the call with no input and send the query in fragments; the row says what was searched."""
    rows = _rows(await _live(streamed=True))

    assert rows[0][1] == 'Searched the web for "zettcode github"'
    assert _rows(await _stored(tmp_path)) == rows, "and a reopened session reads the same"


async def test_live_the_row_says_what_was_searched_for_and_which_pages_came_back():
    rows = _rows(await _live())

    assert len(rows) == 1
    tool, title, text = rows[0]
    assert tool == "web_search" and title == 'Searched the web for "zettcode github"'
    assert text.startswith(f"{MAX_RESULTS + 5} page") and "Page 1 \u2014 https://example.com/1" in text


async def test_replayed_the_same_row_comes_back_from_the_stored_blocks(tmp_path: Path):
    live = await _live()
    again = await _stored(tmp_path)

    assert _rows(again) == _rows(live), "a reopened session shows what the run showed"
    assert not any("SECRET-PAYLOAD" in str(value) for row in _rows(again) for value in row)


async def test_the_pages_are_found_wherever_the_adapter_puts_them():
    """The adapter hands over the block's own ``content``: a bare list, which once read as no results at all."""
    pages = BLOCKS[2]["content"]

    assert describe_search(pages).startswith("10 pages")
    assert describe_search({"content": pages}).startswith("10 pages")
    assert describe_output(ServerToolRun("c", "web_search", {}, output=pages)).startswith("10 pages")


async def test_the_providers_encrypted_payload_is_never_shown():
    text = describe_search({"content": BLOCKS[2]["content"]})

    assert "SECRET-PAYLOAD" not in text and "encrypted" not in text
    assert "Page 2" in text and "https://example.com/2" in text


async def test_a_search_that_found_nothing_says_so_instead_of_an_empty_row():
    assert describe_search({"content": []}) == "No pages"
    assert describe_output(ServerToolRun("c", "web_search", {}, output={"content": []})) == "No pages"
    assert describe_output(ServerToolRun("c", "web_search_preview", {}, output={"content": []})) == "No pages"
    assert describe_output(ServerToolRun("c", "web_search_20250305", {}, output={"content": []})) == "No pages"


async def test_a_failed_search_shows_the_providers_error_code():
    run = ServerToolRun("c", "web_search", {"query": "x"}, output=None, error="max_uses_exceeded")

    assert describe_output(run) == "max_uses_exceeded"


async def test_blocks_pair_each_result_with_its_call_and_leave_everything_else_alone():
    runs = runs_in_blocks(BLOCKS)

    assert [(run.call_id, run.name, run.arguments["query"]) for run in runs] == [
        ("call-1", "web_search", "zettcode github")
    ]
    assert runs[0].output is not None, "the result block, not only the call"


async def test_a_result_without_its_call_in_the_same_answer_is_left_out():
    assert runs_in_blocks(({"type": "web_search_tool_result", "tool_use_id": "ghost", "content": []},)) == []


async def test_the_window_counts_a_hosted_tool_row():
    from zettcode.app.agent.conversation.replay import entries_added_by

    with_search = AssistantMessage(content="x", replay_blocks=BLOCKS)

    assert entries_added_by(with_search) == entries_added_by(AssistantMessage(content="x")) + 1


async def test_a_hosted_call_the_provider_left_open_says_nothing_was_reported():
    """`zett-agent` 0.2.2 closes an abandoned hosted call with `{"status": "not_reported"}`: the call ended, its
    result is unknown, and the row must not read as a search that found nothing (or, worse, as `Completed`)."""
    from zett_agent.model import NOT_REPORTED_STATUS

    run = ServerToolRun("c", "web_search", {"query": "x"}, output={"status": NOT_REPORTED_STATUS})

    assert describe_output(run) == "The provider did not report what this call returned"


async def test_a_call_closed_without_a_result_is_not_drawn_as_completed():
    """The line says nothing was reported; the row's status has to agree, or it wears a completed marker over it."""
    from zett_agent.model import NOT_REPORTED_STATUS

    transcript = Transcript()
    projector = TranscriptProjector(transcript)
    projector.begin_turn("search for zettcode")
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_STARTED,
            "s",
            server_tool_call=ServerToolCall("call-1", "web_search", {"query": "zettcode github"}),
        )
    )
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_COMPLETED,
            "s",
            server_tool_result=ServerToolResult("call-1", "web_search", {"status": NOT_REPORTED_STATUS}),
        )
    )
    await projector.dispatch(
        AgentEvent(AgentEventType.RUN_COMPLETED, "s", message=AssistantMessage(content="Here is the answer."))
    )

    (entry,) = [row for row in transcript.entries if getattr(row, "kind", None) == "tool"]
    assert entry.status is EntryStatus.FAILED
    assert entry.text == "The provider did not report what this call returned"


async def test_a_call_the_runtime_dropped_has_no_row_when_the_session_is_reopened(tmp_path: Path):
    """The API refuses a hosted call without its result, so the runtime strips that block before storing.

    The live row is therefore the only one there is: a reopened session shows the answer alone, and the stored
    answer is what the next request carries. What this pins is the shape the runtime stores — an answer whose
    ``replay_blocks`` hold no such call — and how the replayer reads it; the stripping itself is the dependency's
    (``zett-agent`` drops the block when the adapter closes a call with ``NOT_REPORTED_STATUS``), so a change there
    shows up as a different stored shape, not as a silent row appearing.
    """
    store = SessionStore(tmp_path)
    await store.append("s", "req", UserMessage(content="search for zettcode"))
    await store.append(
        "s",
        "req",
        AssistantMessage(
            content="Here is the answer.",
            replay_blocks=({"type": "text", "text": "Here is the answer."},),
        ),
    )

    assert _rows(replay(store.read("s")).transcript) == []


# -- live spinner animation ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["detailed", "compact"])
async def test_running_server_search_spins_across_frames_before_query_during_streaming_and_stops_when_finished(
    mode: str,
):
    """A hosted search waits on the endpoint, so its row spins from start through streaming until completion."""
    from zettcode.app.ui.widgets.transcript import TranscriptSource
    from zettcode.plugin_api.presenters import ToolDisplayMode
    from zettcode.presenters.presenters import DEFAULT_PRESENTERS
    from zettcode.presenters.pulse import SPINNER_GLYPHS, SPINNER_STEP_SECONDS
    from zettcode.tui import DARK, DONE

    now = [0.0]
    transcript = Transcript(
        clock=lambda: now[0],
        presenters=DEFAULT_PRESENTERS.with_tool_display(ToolDisplayMode(mode)),
    )
    projector = TranscriptProjector(transcript)
    source = TranscriptSource(transcript, theme=DARK, frame=lambda: transcript.frame)

    def tool_heading() -> str:
        return next(
            source.line(idx, 80).text
            for idx in range(source.count(80))
            if "Searched the web" in source.line(idx, 80).text
        )

    projector.begin_turn("search for zettcode")
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_STARTED,
            "s",
            server_tool_call=ServerToolCall("call-1", "web_search", None),
        )
    )

    # Before any query fragment arrives, the spinner already rotates across ticks (including during
    # the wait row's rest window and past 60s when duration_text only updates once per second).
    before_query_glyphs = [tool_heading()[0]]
    for step in (1, 2, 11, 12, 601, 602):
        now[0] = step * SPINNER_STEP_SECONDS
        assert transcript.advance_frame() is True
        before_query_glyphs.append(tool_heading()[0])
    assert before_query_glyphs[0] == SPINNER_GLYPHS[0]
    assert before_query_glyphs[1] == SPINNER_GLYPHS[1]
    assert before_query_glyphs[2] == SPINNER_GLYPHS[2]
    assert before_query_glyphs[-2] != before_query_glyphs[-1], "keeps spinning even past 60s"

    # Partial JSON fragments keep the row running and spinning; once complete, the query shows live.
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_INPUT_DELTA,
            "s",
            server_tool_input_delta=ServerToolInputDelta("call-1", '{"quer'),
        )
    )
    now[0] = 603 * SPINNER_STEP_SECONDS
    assert transcript.advance_frame() is True
    assert tool_heading().startswith(f"{SPINNER_GLYPHS[603 % len(SPINNER_GLYPHS)]} Searched the web")

    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_INPUT_DELTA,
            "s",
            server_tool_input_delta=ServerToolInputDelta("call-1", 'y": "zettcode github"}'),
        )
    )
    now[0] = 604 * SPINNER_STEP_SECONDS
    assert transcript.advance_frame() is True
    live_with_query = tool_heading()
    assert live_with_query.startswith(
        f'{SPINNER_GLYPHS[604 % len(SPINNER_GLYPHS)]} Searched the web for "zettcode github"'
    )

    # Completion stops the spinner cleanly and replaces it with the completed checkmark.
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_COMPLETED,
            "s",
            server_tool_result=ServerToolResult("call-1", "web_search", {"content": BLOCKS[2]["content"]}),
        )
    )
    settled = tool_heading()
    assert settled.startswith(f'{DONE} Searched the web for "zettcode github"')

    now[0] = 610 * SPINNER_STEP_SECONDS
    transcript.advance_frame()
    assert tool_heading() == settled, "settled search row no longer animates"


async def test_provider_suffixed_server_search_name_also_spins_and_phrases_as_web_search():
    """Endpoints reporting a dated or preview web_search tool name still get WebSearchTool and the spinner."""
    from zettcode.presenters.presenters import render_entry
    from zettcode.presenters.pulse import SPINNER_GLYPHS, SPINNER_STEP_FRAMES
    from zettcode.tui import DARK

    transcript = Transcript(clock=lambda: 0.0)
    projector = TranscriptProjector(transcript)
    projector.begin_turn("search")
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_STARTED,
            "s",
            server_tool_call=ServerToolCall("call-p", "web_search_preview", {"query": "python"}),
        )
    )
    (entry,) = [row for row in transcript.entries if getattr(row, "kind", None) == "tool"]
    assert entry.title == 'Searched the web for "python"'
    frame0 = render_entry(entry, 80, DARK, 0)[1].text
    frame1 = render_entry(entry, 80, DARK, SPINNER_STEP_FRAMES)[1].text
    assert frame0.startswith(f"{SPINNER_GLYPHS[0]} ")
    assert frame1.startswith(f"{SPINNER_GLYPHS[1]} ")


async def test_streamed_server_tool_deltas_skip_non_closing_json_loads_and_unchanged_restate(monkeypatch):
    """Input deltas only attempt json.loads when ending with '}' and restate_tool skips redundant version bumps."""
    import json

    loads_calls: list[str] = []
    real_loads = json.loads

    def counting_loads(s: str, *args, **kwargs):
        loads_calls.append(s)
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr("zettcode.app.agent.conversation.projection.json.loads", counting_loads)

    transcript = Transcript()
    projector = TranscriptProjector(transcript)
    projector.begin_turn("search")
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_STARTED,
            "s",
            server_tool_call=ServerToolCall("call-1", "web_search", None),
        )
    )
    for ch in '{"query": "zettcode"}':
        await projector.dispatch(
            AgentEvent(
                AgentEventType.SERVER_TOOL_INPUT_DELTA,
                "s",
                server_tool_input_delta=ServerToolInputDelta("call-1", ch),
            )
        )
    assert len(loads_calls) == 1
    (entry,) = [row for row in transcript.entries if getattr(row, "kind", None) == "tool"]
    assert entry.title == 'Searched the web for "zettcode"'

    version_after_parse = transcript.version
    # Re-stating with identical arguments (or extra whitespace delta after '}') must not bump transcript.version.
    transcript.restate_tool("call-1", {"query": "zettcode"})
    await projector.dispatch(
        AgentEvent(
            AgentEventType.SERVER_TOOL_INPUT_DELTA,
            "s",
            server_tool_input_delta=ServerToolInputDelta("call-1", "  "),
        )
    )
    assert transcript.version == version_after_parse
