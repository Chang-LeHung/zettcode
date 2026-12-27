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
        AssistantPreview,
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
        AssistantPreview("draft"),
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
    preview_seen: list[str | None] = []
    ephemeral_seen: list[object] = []

    result = await read_external_turn(
        ScriptedConversation(*stream),
        Prompt("hello"),
        history,
        turn,
        on_event=lambda ev: visible_seen.append((ev, list(history.events())[-1].kind)),
        on_preview=preview_seen.append,
        on_ephemeral=ephemeral_seen.append,
    )
    assert result.stop_reason == "end_turn"
    assert preview_seen == ["draft"]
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
    # AssistantPreview goes only to on_preview, never duplicated into on_ephemeral.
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
    # ExternalUsage preserves cost_usd, cost_total, cache_creation_tokens, reasoning_tokens across wire roundtrip.
    usage = ExternalUsage(complete=True).observe(result.telemetry)
    assert usage.cost_usd == pytest.approx(0.02)
    assert usage.cache_creation_tokens == 15
    assert usage.reasoning_tokens == 10
    roundtripped = ExternalUsage.from_wire(usage.to_wire())
    assert roundtripped == usage
    live = usage.with_live(UsageUpdated(context_tokens=4200, context_window=200_000))
    assert (live.context, live.window) == (4200, 200_000)
    assert live.sent == usage.sent


def test_external_usage_cumulative_cost_deltas_and_thread_total_invalidation():
    from zettcode.daemon.external_usage import ExternalUsage
    from zettcode.harness import TurnTelemetry

    # Multi-turn Claude running cost ledger (0.01 then 0.03) must yield 0.03 total, never 0.04.
    u1 = ExternalUsage(complete=True).observe(
        TurnTelemetry(model="claude", input_tokens=100, cached_input_tokens=0, output_tokens=20, cost_total_usd=0.01)
    )
    assert u1.cost_usd == pytest.approx(0.01) and u1.cost_total == pytest.approx(0.01)
    u2 = u1.observe(
        TurnTelemetry(model="claude", input_tokens=150, cached_input_tokens=50, output_tokens=30, cost_total_usd=0.03)
    )
    assert u2.cost_usd == pytest.approx(0.03) and u2.cost_total == pytest.approx(0.03)
    # Process restart resetting running ledger below prior cost_total adds the fresh process's spend.
    u3 = u2.observe(
        TurnTelemetry(model="claude", input_tokens=50, cached_input_tokens=0, output_tokens=10, cost_total_usd=0.005)
    )
    assert u3.cost_usd == pytest.approx(0.035) and u3.cost_total == pytest.approx(0.005)
    assert ExternalUsage.from_wire(u3.to_wire()) == u3

    # Interrupted / omitted-cost turns preserve cost_total so later turns never undercount spend.
    u_gap = u1.observe(None)
    assert u_gap.cost_total == pytest.approx(0.01)
    u_after_gap = u_gap.observe(
        TurnTelemetry(model="claude", input_tokens=100, cached_input_tokens=0, output_tokens=20, cost_total_usd=0.05)
    )
    assert u_after_gap.cost_usd == pytest.approx(0.05) and u_after_gap.cost_total == pytest.approx(0.05)

    # Interrupted first turn followed by first cumulative cost still records spend (never None).
    u_first_interrupted = ExternalUsage(complete=True).observe(None)
    u_second = u_first_interrupted.observe(
        TurnTelemetry(model="claude", input_tokens=100, cached_input_tokens=0, output_tokens=20, cost_total_usd=0.01)
    )
    assert u_second.cost_usd == pytest.approx(0.01) and u_second.cost_total == pytest.approx(0.01)

    # Zero-value cost/tokens are preserved rather than dropped.
    z = ExternalUsage(complete=True).observe(
        TurnTelemetry(
            model="m",
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            cache_creation_input_tokens=0,
            reasoning_output_tokens=0,
        )
    )
    assert z.cost_usd == 0.0 and z.cache_creation_tokens == 0 and z.reasoning_tokens == 0

    # Thread-total invalid snapshot clears reasoning_tokens (part of overflowed breakdown) but keeps cost_usd/cache_creation.
    t1 = ExternalUsage(complete=True).observe(
        TurnTelemetry(
            model="codex",
            input_tokens=500,
            cached_input_tokens=100,
            output_tokens=80,
            thread_totals=True,
            cost_usd=0.05,
            cache_creation_input_tokens=40,
            reasoning_output_tokens=25,
        )
    )
    assert (t1.cost_usd, t1.cache_creation_tokens, t1.reasoning_tokens) == (0.05, 40, 25)
    t_invalid = t1.observe(TurnTelemetry(thread_totals=True))
    assert t_invalid.cost_usd == pytest.approx(0.05)
    assert t_invalid.cache_creation_tokens == 40
    assert t_invalid.reasoning_tokens is None
