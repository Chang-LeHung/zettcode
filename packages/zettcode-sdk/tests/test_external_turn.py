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
