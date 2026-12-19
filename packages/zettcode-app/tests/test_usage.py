"""Token accounting: the usage extension, its event payload, and its summary."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from zett_agent.events import AgentEvent, AgentEventType
from zett_agent.extensions.events import CompactionEvent, MessageTiming
from zett_agent.messages import AssistantMessage
from zett_agent.model import ModelEvent, ModelResponse, ModelUsage, ServerToolCall

from zettcode.config import ModelConfig
from zettcode.engine.extensions.usage import USAGE_EVENT_NAME, UsageExtension, UsageSnapshot, session_usage
from zettcode.presenters.statusline import compact_tokens, context_text, usage_text


class _Config:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id


class _State:
    """The conversation the runtime has assembled so far."""

    def __init__(self, messages: tuple[object, ...] = ()) -> None:
        self.messages = messages


class _Context:
    """Stand-in for the runtime context: one session, its conversation, and an event sink."""

    def __init__(self, session_id: str = "s-1", messages: tuple[object, ...] = ()) -> None:
        self.config = _Config(session_id)
        self.state = _State(messages)
        self.model = None
        self.emitted: list[AgentEvent] = []

    async def emit(self, event: AgentEvent) -> None:
        self.emitted.append(event)


class _Clock:
    """Return canned monotonic readings, one per call."""

    def __init__(self, *moments: float) -> None:
        self.moments = iter(moments)

    def __call__(self) -> float:
        return next(self.moments)


class _CountingClock(_Clock):
    """A canned clock that also says how many times it has been read."""

    def __init__(self, *moments: float) -> None:
        super().__init__(*moments)
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        return super().__call__()


def _response(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    ttft: float | None = 1.0,
    cache_reported: bool = True,
) -> ModelResponse:
    """Build the assistant response one model call returns.

    ``ttft`` is the wait for the first token, in seconds, as the runtime measured it; ``None`` is a call that streamed
    nothing, which is what a non-streaming provider reports.
    """
    return ModelResponse(
        message=AssistantMessage(content="done"),
        usage=ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_reported=cache_reported,
            ttft_any_ns=None if ttft is None else round(ttft * 1e9),
        ),
    )


async def _call(
    extension: UsageExtension, context: _Context, response: ModelResponse, *, data: bool = True, deltas: int = 1
) -> list[ModelEvent]:
    """Drive one model stream and its usage update; return the events the middleware yielded."""
    events = [ModelEvent.text("token") for _ in range(deltas)] if data else []
    seen: list[ModelEvent] = []

    async def source(request):
        for event in events:
            yield event
        yield ModelEvent.completed(response)

    async for event in extension.on_model_request(context, None, source):
        seen.append(event)
    await extension.after_model(context, response)
    return seen


async def test_the_extension_accumulates_each_call_and_publishes_the_total():
    extension = UsageExtension(clock=_Clock(1.0, 3.5, 10.0, 12.0))
    context = _Context()

    await _call(extension, context, _response(input_tokens=1_000, output_tokens=100, cache_read_tokens=600))
    await _call(extension, context, _response(input_tokens=2_000, output_tokens=300, cache_read_tokens=1_500))

    snapshot = extension.snapshot("s-1")
    assert (snapshot.input_tokens, snapshot.output_tokens) == (3_000, 400)
    assert snapshot.cache_read_tokens == 2_100
    assert snapshot.requests == 2
    # Each call's window is its whole span less the one-second wait it reported: (2.5 - 1) + (2.0 - 1).
    assert snapshot.seconds == pytest.approx(2.5)
    assert snapshot.context_tokens == 2_000  # the newest call's prompt, not the sum
    assert snapshot.cache_hit_rate == pytest.approx(0.7)
    assert snapshot.output_rate == pytest.approx(400 / 2.5), "the provider's count over the window"

    event = context.emitted[-1]
    assert event.type is AgentEventType.CUSTOM
    assert event.name == USAGE_EVENT_NAME
    assert event.payload == snapshot.to_payload()
    assert UsageSnapshot.from_payload(event.payload) == snapshot


async def test_a_call_that_reported_no_cache_leaves_the_share_unknown():
    extension = UsageExtension(clock=_Clock(1.0, 3.5, 10.0, 12.0))
    context = _Context()

    await _call(extension, context, _response(input_tokens=1_000, output_tokens=100, cache_read_tokens=600))
    await _call(extension, context, _response(input_tokens=2_000, output_tokens=300, cache_reported=False))

    snapshot = extension.snapshot("s-1")
    assert snapshot.cache_reported is False
    assert snapshot.cache_hit_rate is None, "one call that said nothing leaves the share unmeasured"
    assert UsageSnapshot.from_payload(snapshot.to_payload()).cache_reported is False


async def test_a_reported_zero_is_a_measured_miss():
    extension = UsageExtension(clock=_Clock(1.0, 3.5))

    await _call(extension, _Context(), _response(input_tokens=1_000, output_tokens=100, cache_read_tokens=0))

    assert extension.snapshot("s-1").cache_hit_rate == 0.0


async def test_the_wait_for_the_first_token_is_not_generation_time():
    """The window opens at the first token, not when the request went out."""
    extension = UsageExtension(clock=_Clock(5.0, 20.0))
    context = _Context()

    await _call(extension, context, _response(input_tokens=10, output_tokens=30, ttft=10.0))

    snapshot = extension.snapshot("s-1")
    assert snapshot.seconds == pytest.approx(5.0)
    assert snapshot.output_rate == pytest.approx(6.0)


async def test_the_numerator_is_the_count_the_provider_reported():
    """Every generated token counts, including the ones that arrived with the first one."""
    extension = UsageExtension(clock=_Clock(0.0, 4.0))
    context = _Context()

    await _call(extension, context, _response(input_tokens=10, output_tokens=30, ttft=1.0))

    snapshot = extension.snapshot("s-1")
    assert snapshot.seconds == pytest.approx(3.0)
    assert snapshot.output_rate == pytest.approx(30 / 3.0)


async def test_what_the_stream_carries_does_not_change_the_window():
    """A hosted tool starting before the first token is inside the wait the runtime measured, not a clock of ours."""
    extension = UsageExtension(clock=_Clock(2.0, 20.0))
    context = _Context()
    response = _response(input_tokens=10, output_tokens=30, ttft=6.0)
    events = [
        ModelEvent.server_tool_started(ServerToolCall(id="c-1", name="web_search")),
        ModelEvent.text("token"),
    ]

    async def source(request):
        for event in events:
            yield event
        yield ModelEvent.completed(response)

    async for _ in extension.on_model_request(context, None, source):
        pass
    await extension.after_model(context, response)

    snapshot = extension.snapshot("s-1")
    assert snapshot.seconds == pytest.approx(12.0)


async def test_a_reply_whose_first_token_came_at_the_end_has_no_rate():
    """The wait took the whole call, so there is no window to divide by."""
    extension = UsageExtension(clock=_Clock(5.0, 20.0))
    context = _Context()

    await _call(extension, context, _response(input_tokens=10, output_tokens=30, ttft=15.0))

    snapshot = extension.snapshot("s-1")
    assert snapshot.seconds == 0.0
    assert snapshot.output_rate is None


async def test_the_window_is_measured_from_the_request_going_out():
    """The clock is read before the stream starts, so the span covers the request and not just the streaming.

    Asked at 5s, answered at 20s, first token 2s in: the window is 13s. A counter that opened on the first delta
    would first read the clock once the stream had begun, which the source checks for: its body runs at the first
    ``__anext__``, so what it sees is whether the span was started before the stream was.
    """
    clock = _CountingClock(5.0, 20.0)
    extension = UsageExtension(clock=clock)
    context = _Context()
    response = _response(input_tokens=10, output_tokens=30, ttft=2.0)
    reads_when_streaming = []

    async def source(request):
        reads_when_streaming.append(clock.calls)
        yield ModelEvent.completed(response)

    async for _ in extension.on_model_request(context, None, source):
        pass
    await extension.after_model(context, response)

    assert reads_when_streaming and reads_when_streaming[0] >= 1, "the span started before the first event"
    assert extension.snapshot("s-1").seconds == pytest.approx(13.0)


async def test_the_window_ends_at_the_terminal_response():
    # Asked at 5s, answered at 7s, and the first token came one second in; a second delta does not move either end.
    extension = UsageExtension(clock=_Clock(5.0, 7.0))
    context = _Context()

    await _call(extension, context, _response(input_tokens=10, output_tokens=30, ttft=1.0), deltas=2)

    assert extension.snapshot("s-1").seconds == pytest.approx(1.0)


async def test_the_middleware_forwards_the_provider_events_unchanged():
    extension = UsageExtension(clock=_Clock(5.0, 20.0))
    context = _Context()
    response = _response(input_tokens=10, output_tokens=30)

    seen = await _call(extension, context, response)

    assert [event.type.value for event in seen] == ["text_delta", "response"]
    assert seen[-1].response is response


async def test_a_reply_with_no_streamed_data_has_no_rate():
    extension = UsageExtension(clock=_Clock(5.0, 20.0))
    context = _Context()

    await _call(extension, context, _response(input_tokens=10, output_tokens=30, ttft=None), data=False)

    snapshot = extension.snapshot("s-1")
    assert snapshot.seconds == 0.0
    assert snapshot.output_rate is None


def test_a_stored_reply_without_a_measurement_uses_its_streamed_span():
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    timing = MessageTiming(
        started_at=base,
        completed_at=base + timedelta(seconds=10),
        duration_ns=10_000_000_000,
        reasoning_started_at=base + timedelta(seconds=2),
        reasoning_completed_at=base + timedelta(seconds=7),
        reasoning_duration_ns=5_000_000_000,
        content_started_at=base + timedelta(seconds=3),
        content_completed_at=base + timedelta(seconds=8),
        content_duration_ns=5_000_000_000,
    )
    line = SimpleNamespace(usage=ModelUsage(output_tokens=60), timing=timing)

    snapshot = session_usage([line])

    assert snapshot.seconds == pytest.approx(6.0)
    assert snapshot.output_rate == pytest.approx(10.0)


def test_a_stored_reply_reads_the_window_it_recorded():
    """A reply stored with its first token's arrival divides by the call less that wait, as the live counter does.

    The segment marks are there too, and they would give 6 seconds: the recorded window is the one to read.
    """
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    timing = MessageTiming(
        started_at=base,
        completed_at=base + timedelta(seconds=10),
        duration_ns=10_000_000_000,
        reasoning_started_at=base + timedelta(seconds=2),
        reasoning_completed_at=base + timedelta(seconds=7),
        reasoning_duration_ns=5_000_000_000,
        content_started_at=base + timedelta(seconds=3),
        content_completed_at=base + timedelta(seconds=8),
        content_duration_ns=5_000_000_000,
    )
    usage = ModelUsage(output_tokens=60, ttft_any_ns=2_000_000_000)
    line = SimpleNamespace(usage=usage, timing=timing)

    snapshot = session_usage([line])

    assert snapshot.seconds == pytest.approx(8.0)
    assert snapshot.output_rate == pytest.approx(7.5)


def test_a_stored_reply_with_no_stream_marks_has_no_rate():
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    timing = MessageTiming(started_at=base, completed_at=base + timedelta(seconds=10), duration_ns=10_000_000_000)
    line = SimpleNamespace(usage=ModelUsage(output_tokens=60), timing=timing)

    snapshot = session_usage([line])

    assert snapshot.seconds == 0.0
    assert snapshot.output_rate is None


def test_a_stored_reasoning_only_reply_uses_its_reasoning_span():
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    timing = MessageTiming(
        started_at=base,
        completed_at=base + timedelta(seconds=10),
        duration_ns=10_000_000_000,
        reasoning_started_at=base + timedelta(seconds=2),
        reasoning_completed_at=base + timedelta(seconds=7),
        reasoning_duration_ns=5_000_000_000,
    )
    line = SimpleNamespace(usage=ModelUsage(output_tokens=30), timing=timing)

    snapshot = session_usage([line])

    assert snapshot.seconds == pytest.approx(5.0)
    assert snapshot.output_rate == pytest.approx(6.0)


def test_the_context_fragment_reports_the_newest_call_against_the_window():
    """The status line only claims a share once a request has been measured."""
    assert context_text(UsageSnapshot(), 128_000) == ""
    measured = UsageSnapshot(context_tokens=64_000, requests=1)

    assert context_text(measured, 128_000) == " \u00b7 ctx 50.0% (64.0k)"
    assert context_text(measured, 0) == ""  # a model without a declared window
    assert context_text(measured, 32_000) == " \u00b7 ctx 100.0% (64.0k)"  # never claims more than the window


async def test_each_session_keeps_its_own_totals():
    extension = UsageExtension(clock=_Clock(0.0, 1.0, 0.0, 2.0))
    first, second = _Context("a"), _Context("b")

    await _call(extension, first, _response(input_tokens=10, output_tokens=1))
    await _call(extension, second, _response(input_tokens=20, output_tokens=2))

    assert extension.snapshot("a").input_tokens == 10
    assert extension.snapshot("b").input_tokens == 20
    assert extension.snapshot("missing").requests == 0


def test_seeding_replaces_totals_instead_of_adding_to_them():
    extension = UsageExtension()
    seeded = UsageSnapshot(input_tokens=500, output_tokens=50, seconds=5.0, requests=1)

    extension.seed("s-1", seeded)
    extension.seed("s-1", seeded)

    assert extension.snapshot("s-1") == seeded


def test_payloads_with_junk_fall_back_to_zero():
    snapshot = UsageSnapshot.from_payload({"input_tokens": "many", "seconds": None, "requests": 3})

    assert snapshot.input_tokens == 0
    assert snapshot.seconds == 0.0
    assert snapshot.requests == 3


def test_usage_text_stays_quiet_until_a_model_call_lands():
    assert usage_text(UsageSnapshot()) == ""


def test_usage_text_reports_totals_cache_share_and_rate():
    snapshot = UsageSnapshot(
        input_tokens=22_000,
        output_tokens=600,
        cache_read_tokens=17_000,
        seconds=6.0,
        requests=2,
    )

    assert usage_text(snapshot) == "  \u219122.0k \u2193600 \u00b7 77.3% cached \u00b7 100 tok/s"


def test_compact_tokens_rounds_into_the_next_unit():
    assert compact_tokens(0) == "0"
    assert compact_tokens(999) == "999"
    assert compact_tokens(1_000) == "1.0k"
    assert compact_tokens(12_345) == "12.3k"
    assert compact_tokens(999_999) == "1.0M"


def test_a_call_that_reported_no_input_leaves_the_last_reading_of_the_context_in_place():
    """A gateway that drops the usage of one call must not hide the share until the next answer."""
    measured = UsageSnapshot().with_usage(ModelUsage(input_tokens=64_000, output_tokens=100), 1.0)
    silent = measured.with_usage(ModelUsage(input_tokens=0, output_tokens=0), 0.5)

    assert silent.context_tokens == 64_000
    assert silent.requests == 2
    assert context_text(silent, 128_000) == " \u00b7 ctx 50.0% (64.0k)"
    assert UsageSnapshot().with_usage(ModelUsage(), 0.1).context_tokens == 0, "and before any reading, none"


async def test_a_provider_that_stops_reporting_the_input_grows_the_context_instead_of_freezing_it():
    """A gateway that drops usage must not leave the share standing still while the conversation goes on."""
    counted: list[int] = []

    def count_context(messages):
        counted.append(len(messages))
        return 10 * len(messages)

    extension = UsageExtension(clock=_Clock(1.0, 2.0, 3.0, 4.0), count_context=count_context)
    # ``r1`` is the reply this very call returns: the runtime appends it before after_model runs, so the conversation
    # it leaves behind is the prompt it answered plus that answer.
    context = _Context(messages=("a", "b", "r1"))

    await _call(extension, context, _response(input_tokens=5_000, output_tokens=10))
    assert extension.snapshot("s-1").context_tokens == 5_000

    # A tool result and its follow-up answer arrive, and the next call reports no input count at all.
    context.state.messages = ("a", "b", "r1", "t1", "r2")
    await _call(extension, context, _response(input_tokens=0, output_tokens=10))

    assert extension.snapshot("s-1").context_tokens == 5_030, "the prompt and its answer, plus what arrived since"
    assert counted == [2], "only the messages after the baseline are counted"


@pytest.mark.parametrize("can_estimate", [False, True])
async def test_unresolved_provider_does_not_reset_the_context_baseline_or_publish_zero(can_estimate):
    model = ModelConfig(model="known", token="t")
    known = object()
    other = ModelConfig(model="other", token="t")
    switched = object()

    def config_of(provider):
        return model if provider is known else other if provider is switched else None

    extension = UsageExtension(
        model_config=config_of,
        count_context=(lambda messages: 10 * len(messages)) if can_estimate else None,
    )
    context = _Context(messages=("a", "b", "r1"))
    context.model = known
    await extension.after_model(context, _response(input_tokens=5_000, output_tokens=10))

    context.model = None
    context.state.messages += ("t1", "r2")
    await extension.after_model(context, _response(input_tokens=0, output_tokens=0))
    assert context.emitted[-1].payload["context_tokens"] == (5_030 if can_estimate else 5_000)
    assert extension.measured_context_tokens("s-1", model) == 5_000, "do not index the unresolved call's count"

    context.model = switched
    context.state.messages += ("t2", "r3")
    await extension.after_model(context, _response(input_tokens=0, output_tokens=0))
    assert context.emitted[-1].payload["context_tokens"] == (70 if can_estimate else 5_000)
    assert extension.measured_context_tokens("s-1", other) == (70 if can_estimate else None)
    assert extension.measured_context_tokens("s-1", model) is None


async def test_a_compaction_throws_the_baseline_away_and_counts_the_whole_conversation():
    """After the conversation is replaced, a count taken against the messages of the old one means nothing."""
    extension = UsageExtension(
        clock=_Clock(1.0, 2.0, 3.0, 4.0, 5.0, 6.0), count_context=lambda messages: 10 * len(messages)
    )
    context = _Context(messages=("a", "b", "r1"))

    await _call(extension, context, _response(input_tokens=5_000, output_tokens=10))
    context.state.messages = ("a", "b", "r1", "t1", "r2")
    await _call(extension, context, _response(input_tokens=0, output_tokens=10))
    assert extension.snapshot("s-1").context_tokens == 5_030

    # Five messages became two: the conversation did not grow, so the baseline no longer describes it.
    context.state.messages = ("summary", "r3")
    await _call(extension, context, _response(input_tokens=0, output_tokens=10))

    assert extension.snapshot("s-1").context_tokens == 20


async def test_a_compaction_event_recounts_the_context_without_counting_a_model_call():
    model = ModelConfig(model="known", token="t")
    provider = object()

    def config_of(candidate):
        return model if candidate is provider else None

    extension = UsageExtension(
        clock=_Clock(1.0, 2.0, 3.0, 4.0),
        count_context=lambda messages: 10 * len(messages),
        model_config=config_of,
    )
    context = _Context(messages=("a", "b", "r1"))
    context.model = provider
    await _call(extension, context, _response(input_tokens=5_000, output_tokens=10))
    assert extension.snapshot("s-1").context_tokens == 5_000

    context.state.messages = ("a", "summary", "recent")
    await extension.on_event(
        context,
        CompactionEvent(compressed_from=1, compressed_to=2, kept_from=3, kept_to=3, summary="summary"),
    )

    snapshot = extension.snapshot("s-1")
    assert snapshot.context_tokens == 30
    assert (snapshot.requests, snapshot.input_tokens, snapshot.output_tokens) == (1, 5_000, 10)
    assert extension.measured_context_tokens("s-1", model) == 30
    event = context.emitted[-1]
    assert event.type is AgentEventType.CUSTOM and event.name == USAGE_EVENT_NAME
    assert event.payload["context_tokens"] == 30

    context.state.messages = ("a", "summary", "recent", "r2")
    await _call(extension, context, _response(input_tokens=0, output_tokens=10))
    assert extension.snapshot("s-1").context_tokens == 40, "the next silent call grows from the new baseline"


async def test_a_session_that_never_reported_any_input_is_counted_whole():
    extension = UsageExtension(clock=_Clock(1.0, 2.0), count_context=lambda messages: 7 * len(messages))
    context = _Context(messages=("a", "b"))

    await _call(extension, context, _response(input_tokens=0, output_tokens=10))

    assert extension.snapshot("s-1").context_tokens == 14
