"""``/compact``: the runtime's own compaction, asked for on demand."""

from __future__ import annotations

from zett_agent.agent import AgentRunConfig
from zett_agent.extensions.compaction import CompactedMessage
from zett_agent.messages import AssistantMessage, SystemMessage, ToolCall, ToolMessage, UserMessage
from zett_agent.model import ModelEvent, ModelResponse, RetryOptions

from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.engine.dialogue.side import question
from zettcode.engine.extensions.compaction import OnDemandCompaction
from zettcode.plugin_api.entries import EntryStatus, ThinkingEntry
from zettcode.presenters.text import COMPACTING_LABEL


class FakeModel:
    """The summarizer: one canned summary, no tools."""

    retry = RetryOptions(max_retries=0)

    def __init__(self, summary: str = "Earlier: the parser was fixed.") -> None:
        self.summary = summary
        self.requests: list[object] = []

    async def stream(self, request):
        self.requests.append(request)
        yield ModelEvent.text(self.summary)
        yield ModelEvent.completed(ModelResponse(AssistantMessage(content=self.summary)))


class FakeState:
    """Just the message list the extension reads and replaces."""

    def __init__(self, messages) -> None:
        self.messages = list(messages)


class FakeContext:
    """The slice of an ``AgentRunContext`` compaction touches."""

    def __init__(self, messages, model: FakeModel) -> None:
        self.state = FakeState(messages)
        # The real config, not a stub: the library reads more of it than one test happens to touch (the cache mode
        # is read when a checkpoint is summarized), and a stub drifts from it.
        self.config = AgentRunConfig(session_id="session-1")
        self.session_id = "session-1"
        self.model = model
        self.emitted: list[object] = []
        self.published: list[object] = []

    async def emit(self, event) -> None:
        self.emitted.append(event)

    async def publish(self, event) -> None:
        self.published.append(event)

    def replace_messages(self, messages, *, emit_new: bool = True) -> None:
        self.state.messages = list(messages)


def _dialogue() -> list[object]:
    """A conversation small enough that no threshold would ever touch it."""
    return [
        SystemMessage(content="You are ZettCode."),
        UserMessage(content="the parser crashes"),
        AssistantMessage(content="I fixed the escaping"),
        UserMessage(content="does the suite pass?"),
        AssistantMessage(content="yes, all green"),
    ]


async def test_a_side_question_is_never_compacted():
    """Compacting there would summarize a branch the question is not part of.

    The pass would also store a checkpoint whose boundary ignores that the
    exchange is a side one, so automatic compaction waits for an ordinary turn.
    """
    extension = OnDemandCompaction(None, max_tokens=1, keep_recent_tokens=1)
    context = FakeContext(_dialogue(), FakeModel())
    context.input_message = question("what does parse() do?")
    before = list(context.state.messages)

    await extension.before_model(context, request=None)

    assert context.state.messages == before

    # The control: the same budget compacts a turn that is not a side question.
    ordinary = FakeContext(_dialogue(), FakeModel())
    await extension.before_model(ordinary, request=None)

    assert len(ordinary.state.messages) < len(before)


async def test_a_forced_pass_compacts_a_context_the_threshold_would_ignore():
    """``on_compact`` runs whatever the size; ``before_model`` waits for the budget."""
    # A real budget: the automatic policy would keep a tail far larger than this
    # whole conversation, so only the manual pass can compact it.
    extension = OnDemandCompaction(None, max_tokens=1_000_000, keep_recent_tokens=200_000)
    context = FakeContext(_dialogue(), FakeModel())

    # The automatic path the runtime uses is a no-op this far below the budget.
    await extension.before_model(context, request=None)

    assert [message.content for message in context.state.messages] == [
        "You are ZettCode.",
        "the parser crashes",
        "I fixed the escaping",
        "does the suite pass?",
        "yes, all green",
    ]

    # ``Agent.compact`` reaches the manual pass through the ``on_compact`` hook;
    # it forces what the threshold would have skipped and keeps just one turn.
    await extension.on_compact(context)

    # The system instructions stay, the older dialogue is one checkpoint, and
    # the tail the policy keeps is still verbatim.
    messages = context.state.messages
    assert isinstance(messages[0], SystemMessage)
    assert "Conversation checkpoint" in messages[1].content
    assert "Earlier: the parser was fixed." in messages[1].content
    # The kept tail is a whole turn, not the single message the budget asked
    # for: with an earlier turn to compact, the extension keeps the current
    # turn whole instead of splitting it from the question that opened it.
    assert [message.content for message in messages[2:]] == ["does the suite pass?", "yes, all green"]
    assert context.published  # the checkpoint the persistence extension stores
    # The pass lent the one-turn tail to the manual call; the budget is back.
    assert (extension.max_tokens, extension.keep_recent_tokens) == (1_000_000, 200_000)


async def test_a_forced_pass_that_has_nothing_to_summarize_is_a_no_op():
    extension = OnDemandCompaction(None, max_tokens=1_000_000, keep_recent_tokens=32_000)
    context = FakeContext([UserMessage(content="hello")], FakeModel())

    await extension.on_compact(context)

    assert [message.content for message in context.state.messages] == ["hello"]
    assert (extension.max_tokens, extension.keep_recent_tokens) == (1_000_000, 32_000)
    assert context.emitted == []


def _one_turn_with_tools() -> list[object]:
    """One user turn running two tool calls and finishing, spanning the whole dialogue."""
    return [
        SystemMessage(content="You are ZettCode."),
        UserMessage(content="read both files"),
        AssistantMessage(tool_calls=(ToolCall("a", "read"),)),
        ToolMessage(tool_call_id="a", name="read", content="one"),
        AssistantMessage(tool_calls=(ToolCall("b", "read"),)),
        ToolMessage(tool_call_id="b", name="read", content="two"),
        AssistantMessage(content="both read"),
    ]


async def test_a_single_oversized_turn_with_tool_calls_is_split_at_a_safe_boundary():
    """One long turn has no earlier turn to summarize; zett-agent 0.3.8 splits inside it.

    The cutoff lands on a tool result, so the boundary walks back to the
    assistant call that produced it: the kept tail starts with a call, no result
    is left without its call, and the message counts the CompactionEvent
    reports are the ones the store maps onto its stored context.
    """
    # ``len`` counts messages, so six dialogue messages cross max_tokens=1 and
    # keep_recent_tokens=2 puts the cutoff on the second call's result.
    extension = OnDemandCompaction(None, max_tokens=1, keep_recent_tokens=2, count_tokens=len)
    before = _one_turn_with_tools()
    context = FakeContext(before, FakeModel())

    await extension.before_model(context, request=None)

    messages = context.state.messages
    assert isinstance(messages[0], SystemMessage)
    assert isinstance(messages[1], CompactedMessage)
    assert "Earlier: the parser was fixed." in messages[1].content
    kept = messages[2:]
    assert kept == before[4:], "the assistant call, its result and the answer stay verbatim"
    assert isinstance(kept[0], AssistantMessage) and [call.id for call in kept[0].tool_calls] == ["b"]
    assert isinstance(kept[1], ToolMessage) and kept[1].tool_call_id == "b", "a result stays beside its call"
    (compaction,) = context.published
    assert (compaction.compressed_from, compaction.compressed_to) == (1, 3)
    assert (compaction.kept_from, compaction.kept_to) == (4, 6)


async def test_a_single_turn_without_tool_calls_is_left_whole():
    """No earlier turn and no local tool exchange to split: the old no-split rule still holds."""
    extension = OnDemandCompaction(None, max_tokens=1, keep_recent_tokens=1, count_tokens=len)
    before = [UserMessage(content="hello"), AssistantMessage(content="hi")]
    context = FakeContext(before, FakeModel())

    await extension.before_model(context, request=None)

    assert context.state.messages == before
    assert context.published == [] and context.emitted == []


async def test_a_turn_paused_on_an_open_hosted_tool_call_is_left_whole():
    """A trailing hosted call continues in the next request, so zett-agent does not split around it."""
    hosted = AssistantMessage(replay_blocks=({"type": "web_search_tool_use", "id": "srv-1"},))
    before: list[object] = [
        SystemMessage(content="You are ZettCode."),
        UserMessage(content="search the web"),
        AssistantMessage(tool_calls=(ToolCall("a", "read"),)),
        ToolMessage(tool_call_id="a", name="read", content="one"),
        hosted,
    ]
    extension = OnDemandCompaction(None, max_tokens=1, keep_recent_tokens=1, count_tokens=len)
    context = FakeContext(before, FakeModel())

    await extension.before_model(context, request=None)

    assert context.state.messages == before
    assert context.published == [] and context.emitted == []


def test_the_summarizer_gets_its_own_animated_row():
    """A compaction streams like reasoning, under its own label."""
    ticks = iter([10.0, 12.5])
    transcript = Transcript(clock=lambda: next(ticks))

    transcript.start_compaction()
    transcript.append_compaction("Earlier: ")
    transcript.append_compaction("the parser was fixed.")
    running = transcript.entries[-1]

    assert isinstance(running, ThinkingEntry)
    assert running.title == COMPACTING_LABEL
    assert running.status is EntryStatus.RUNNING

    transcript.complete_compaction()

    assert running.text == "Earlier: the parser was fixed."
    assert running.status is EntryStatus.COMPLETED
    assert running.duration == 2.5  # the row times itself, like a thinking row


def test_a_compaction_never_borrows_the_reasoning_row():
    """Both rows can be open at once, and each keeps its own text."""
    transcript = Transcript()

    transcript.start_thinking()
    transcript.append_thinking("weighing options")
    transcript.start_compaction()
    transcript.append_compaction("a checkpoint")
    transcript.complete_compaction()
    transcript.append_thinking(", still weighing")

    rows = [entry for entry in transcript.entries if isinstance(entry, ThinkingEntry)]
    assert [row.title for row in rows] == ["Thinking", COMPACTING_LABEL, "Thinking"]
    assert rows[0].text == "weighing options"
    assert rows[1].text == "a checkpoint"
    assert rows[2].text == ", still weighing"


def test_a_stopped_compaction_puts_its_note_on_the_face_of_the_row():
    """A collapsed row would hide the stop note behind a click."""
    transcript = Transcript()

    transcript.start_compaction()
    transcript.complete_compaction("Compacting stopped")

    row = transcript.entries[-1]
    assert isinstance(row, ThinkingEntry)
    assert row.text == "Compacting stopped"
    assert row.expanded is True
    assert row.status is EntryStatus.COMPLETED
