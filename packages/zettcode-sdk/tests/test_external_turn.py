from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from zettcode.harness import AssistantText, Conversation, Prompt, ToolCall, ToolOutcome, TurnEnd, TurnEvent
from zettcode.sdk.external_history import ExternalHistory
from zettcode.sdk.external_turn import read_external_turn


class ScriptedConversation(Conversation):
    resume_handle = None

    def __init__(self, *events: TurnEvent) -> None:
        self.events = events

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        assert prompt.text == "hello"
        for event in self.events:
            yield event


@pytest.fixture
def journal(tmp_path):
    history = ExternalHistory(tmp_path / "conversation.jsonl")
    history.initialize("session", "scripted", None)
    turn = history.begin(Prompt("hello"), sender="user", via="user", group=None)
    return history, turn


async def test_visible_events_are_recorded_before_delivery_and_terminal_commit_belongs_to_the_caller(journal):
    history, turn = journal
    visible = (AssistantText("hi"), ToolCall("c", "read", {"path": "notes.md"}), ToolOutcome("c", "denied", True))
    end = TurnEnd(interrupted=True)
    observed = []

    def receive(event):
        observed.append((event, list(history.events())[-1].kind))

    result = await read_external_turn(
        ScriptedConversation(*visible, end), Prompt("hello"), history, turn, on_event=receive
    )
    assert result is end
    assert observed == list(zip(visible, ("assistant", "tool_call", "tool_result"), strict=True))
    assert [event.kind for event in history.events()] == ["open", "user", "assistant", "tool_call", "tool_result"]


@pytest.mark.parametrize(
    "tail, error", [((), "without a result"), ((TurnEnd(), AssistantText("late")), "after its terminal result")]
)
async def test_malformed_stream_does_not_record_a_terminal_result(journal, tail, error):
    history, turn = journal
    conversation = ScriptedConversation(AssistantText("partial"), *tail)
    with pytest.raises(RuntimeError, match=error):
        await read_external_turn(conversation, Prompt("hello"), history, turn)
    assert [event.kind for event in history.events()] == ["open", "user", "assistant"]


async def test_contract_v2_visible_and_ephemeral_events_respect_record_before_delivery(journal):
    from zettcode.daemon.external_usage import ExternalUsage
    from zettcode.harness import (
        Compaction,
        ReasoningPreview,
        SubagentActivity,
        ToolProgress,
        ToolUpdate,
        TurnTelemetry,
        UsageUpdated,
    )

    history, turn = journal
    stream = (
        ReasoningPreview("thinking"),
        UsageUpdated(context_tokens=1200, context_window=100_000),
        ToolCall("c1", "Bash", {"command": "pytest"}),
        ToolProgress("c1", "passed\n"),
        ToolUpdate("c1", title="Run suite", status="in_progress", arguments={"command": "pytest -q"}),
        ToolOutcome("c1", "ok"),
        SubagentActivity("a1", "Explore", "started", "scan", "t1"),
        Compaction("Context compacted", tokens_before=50_000, tokens_after=8_000),
        TurnEnd(
            "done",
            stop_reason="end_turn",
            telemetry=TurnTelemetry(
                model="m",
                input_tokens=100,
                cached_input_tokens=20,
                output_tokens=40,
                cost_usd=0.02,
                cache_creation_input_tokens=15,
                reasoning_output_tokens=10,
            ),
        ),
    )
    visible_seen: list[tuple[object, str]] = []
    ephemeral_seen: list[object] = []

    result = await read_external_turn(
        ScriptedConversation(*stream),
        Prompt("hello"),
        history,
        turn,
        on_event=lambda ev: visible_seen.append((ev, list(history.events())[-1].kind)),
        on_ephemeral=ephemeral_seen.append,
    )
    assert result.stop_reason == "end_turn"
    assert [ev for ev, _ in visible_seen] == [
        ToolCall("c1", "Bash", {"command": "pytest"}),
        ToolUpdate("c1", title="Run suite", status="in_progress", arguments={"command": "pytest -q"}),
        ToolOutcome("c1", "ok"),
        SubagentActivity("a1", "Explore", "started", "scan", "t1"),
        Compaction("Context compacted", tokens_before=50_000, tokens_after=8_000),
    ]
    assert [kind for _, kind in visible_seen] == [
        "tool_call",
        "tool_update",
        "tool_result",
        "subagent_activity",
        "compaction",
    ]
    assert ephemeral_seen == [
        ReasoningPreview("thinking"),
        UsageUpdated(context_tokens=1200, context_window=100_000),
        ToolProgress("c1", "passed\n"),
    ]
    # Ephemeral events are never persisted to the journal.
    assert [event.kind for event in history.events()] == [
        "open",
        "user",
        "tool_call",
        "tool_update",
        "tool_result",
        "subagent_activity",
        "compaction",
    ]
    # ExternalUsage preserves cost_usd, cache_creation_tokens, reasoning_tokens across wire roundtrip and live updates.
    usage = ExternalUsage(complete=True).observe(result.telemetry)
    assert usage.cost_usd == pytest.approx(0.02)
    assert usage.cache_creation_tokens == 15
    assert usage.reasoning_tokens == 10
    roundtripped = ExternalUsage.from_wire(usage.to_wire())
    assert roundtripped == usage
    live = usage.with_live(UsageUpdated(context_tokens=4200, context_window=200_000))
    assert (live.context, live.window) == (4200, 200_000)
    assert live.sent == usage.sent
