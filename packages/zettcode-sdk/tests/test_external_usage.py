import pytest

from zettcode.daemon.external_usage import ExternalUsage
from zettcode.harness import TurnTelemetry
from zettcode.wire import SessionCache


def test_external_cache_uses_weighted_turn_deltas_and_restores_only_counters():
    one = ExternalUsage(complete=True).observe(
        TurnTelemetry(model="one", context_tokens=0, context_window=200, input_tokens=200, cached_input_tokens=0)
    )
    assert (one.context, one.window) == (0, 200)
    assert one.cache == SessionCache(0, 200, 1, 1, True, "turn")
    two = ExternalUsage.from_wire(one.to_wire()).observe(
        TurnTelemetry(model="two", context_window=1000, input_tokens=800, cached_input_tokens=500)
    )
    assert (two.context, two.window) == (None, None)
    assert two.cache == SessionCache(500, 1000, 2, 2, True, "turn")
    missing = two.observe(TurnTelemetry(input_tokens=100))
    assert missing.cache == SessionCache(500, 1000, 2, 3, False, "turn")
    assert missing.sent == 1100
    assert missing.observe(None).cache == SessionCache(500, 1000, 2, 4, False, "turn")


def test_external_thread_snapshot_replaces_totals_and_never_invents_call_counts():
    update = TurnTelemetry(input_tokens=900, output_tokens=100, cached_input_tokens=200, thread_totals=True)
    one = ExternalUsage().observe(update)
    assert one == one.observe(update)
    assert SessionCache.from_wire(one.cache.to_wire()) == one.cache
    assert one.cache == SessionCache(200, 900, scope="thread")
    for report in (None, TurnTelemetry(model="codex-model")):
        gap = one.observe(report)
        assert (gap.context, gap.window) == (None, None)
        assert (gap.sent, gap.made, gap.cache) == (900, 100, one.cache)
        assert ExternalUsage.from_wire(gap.to_wire()).cache == one.cache
    assert one.observe(TurnTelemetry(thread_totals=True, context_tokens=True)).context is None
    invalid = one.observe(TurnTelemetry(input_tokens=40, cached_input_tokens=41, thread_totals=True))
    assert invalid.cache is None
    overflow = one.observe(TurnTelemetry(thread_totals=True))
    assert overflow.cache is None
    assert ExternalUsage.from_wire(overflow.to_wire()).cache is None
    assert (overflow.requests, overflow.output_rate) == (None, None)


def test_external_usage_accumulates_timed_output_and_model_calls_and_restores_them():
    one = ExternalUsage(complete=True).observe(
        TurnTelemetry(
            model="claude",
            input_tokens=100,
            cached_input_tokens=50,
            output_tokens=40,
            generation_seconds=2.0,
            requests=3,
        )
    )
    assert (one.timed_output, one.seconds, one.output_rate, one.requests) == (40, 2.0, 20.0, 3)
    restored = ExternalUsage.from_wire(one.to_wire())
    assert restored == one
    # A turn with no timing still counts its tokens and calls, but cannot move the measured rate.
    untimed = restored.observe(TurnTelemetry(input_tokens=100, cached_input_tokens=0, output_tokens=60, requests=2))
    assert (untimed.made, untimed.timed_output, untimed.seconds, untimed.requests) == (100, 40, 2.0, 5)
    assert untimed.output_rate == 20.0
    # A gap observation reports neither timing nor calls; it neither invents nor erases them.
    gap = untimed.observe(None)
    assert (gap.timed_output, gap.seconds, gap.requests, gap.output_rate) == (40, 2.0, 5, 20.0)
    # A second timed turn accumulates both the numerator and the denominator.
    two = gap.observe(
        TurnTelemetry(input_tokens=20, cached_input_tokens=10, output_tokens=20, generation_seconds=1.0, requests=1)
    )
    assert (two.made, two.timed_output, two.seconds, two.requests) == (120, 60, 3.0, 6)
    assert two.output_rate == 20.0


def test_external_usage_ignores_invalid_generation_time():
    for bad in (0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, "2", 2**53, 1e300):
        usage = ExternalUsage(complete=True).observe(
            TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=5, generation_seconds=bad)
        )
        assert usage.made == 5
        assert (usage.seconds, usage.timed_output, usage.output_rate) == (None, None, None), bad


def test_external_usage_ignores_invalid_model_call_counts():
    for bad in (-1, -100, 1.5, True, "3", 2**53, None):
        usage = ExternalUsage(complete=True).observe(
            TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=5, requests=bad)
        )
        assert usage.requests is None, bad


def test_external_thread_total_timing_pairs_with_output_delta_and_never_double_counts():
    bare = ExternalUsage(complete=True).observe(
        TurnTelemetry(input_tokens=900, cached_input_tokens=200, output_tokens=100, thread_totals=True)
    )
    assert (bare.output_rate, bare.requests) == (None, None)
    timed = TurnTelemetry(
        input_tokens=900, cached_input_tokens=200, output_tokens=100, thread_totals=True, generation_seconds=2.0
    )
    one = ExternalUsage(complete=True).observe(timed)
    assert (one.made, one.timed_output, one.seconds, one.output_rate) == (100, 100, 2.0, 50.0)
    assert one.requests is None
    # Re-observing the same snapshot has no output delta and adds no generation time.
    assert one.observe(timed) == one
    # The next snapshot contributes only its output-token delta to the measured numerator.
    two = one.observe(
        TurnTelemetry(
            input_tokens=1000, cached_input_tokens=300, output_tokens=160, thread_totals=True, generation_seconds=1.5
        )
    )
    assert (two.made, two.timed_output, two.seconds) == (160, 160, 3.5)
    assert two.output_rate == 160 / 3.5
    # A thread snapshot arriving without a generation window replaces totals without creating a rate.
    no_window = two.observe(
        TurnTelemetry(input_tokens=1100, cached_input_tokens=400, output_tokens=200, thread_totals=True)
    )
    assert (no_window.made, no_window.timed_output, no_window.seconds) == (200, 160, 3.5)
    assert no_window.output_rate == 160 / 3.5
    # An invalid replacement clears the totals; a later snapshot has no known baseline, so it adds no timing.
    invalid = no_window.observe(TurnTelemetry(thread_totals=True))
    assert (invalid.sent, invalid.made, invalid.cache) == (None, None, None)
    assert (invalid.timed_output, invalid.seconds) == (160, 3.5)
    after = invalid.observe(
        TurnTelemetry(
            input_tokens=50, cached_input_tokens=0, output_tokens=500, thread_totals=True, generation_seconds=5.0
        )
    )
    assert (after.timed_output, after.seconds) == (160, 3.5), "a snapshot after a cleared baseline is unattributable"
    assert after.made == 500


def test_external_thread_total_call_count_replaces_and_invalid_value_keeps_previous():
    one = ExternalUsage(complete=True).observe(
        TurnTelemetry(input_tokens=100, cached_input_tokens=0, output_tokens=10, thread_totals=True, requests=4)
    )
    assert one.requests == 4
    replaced = one.observe(
        TurnTelemetry(input_tokens=100, cached_input_tokens=0, output_tokens=10, thread_totals=True, requests=7)
    )
    assert replaced.requests == 7
    invalid = replaced.observe(
        TurnTelemetry(input_tokens=100, cached_input_tokens=0, output_tokens=10, thread_totals=True, requests=-1)
    )
    assert invalid.requests == 7


def test_external_usage_old_wire_payloads_have_no_speed_or_call_count():
    old = {"sent": 120, "made": 20, "cache": None, "complete": True}
    restored = ExternalUsage.from_wire(old)
    assert (restored.sent, restored.made, restored.complete) == (120, 20, True)
    assert (restored.seconds, restored.timed_output, restored.requests, restored.output_rate) == (
        None,
        None,
        None,
        None,
    )
    assert (restored.generation_total, restored.output_baseline) == (None, None)
    for broken in (
        {"seconds": 2.0},
        {"timed_output": 40},
        {"seconds": -1.0, "timed_output": 40},
        {"seconds": 2.0, "timed_output": 0},
        {"seconds": "2", "timed_output": 40},
        {"seconds": float("nan"), "timed_output": 40},
        {"seconds": 2.0, "timed_output": 2**53},
    ):
        loaded = ExternalUsage.from_wire({**old, **broken})
        assert (loaded.seconds, loaded.timed_output, loaded.output_rate) == (None, None, None), broken
    for bad_requests in (-3, True, 2.5, "4", 2**60):
        loaded = ExternalUsage.from_wire({**old, "seconds": 2.0, "timed_output": 40, "requests": bad_requests})
        assert (loaded.timed_output, loaded.seconds, loaded.output_rate) == (40, 2.0, 20.0)
        assert loaded.requests is None, bad_requests
    good = ExternalUsage.from_wire({**old, "seconds": 2.0, "timed_output": 40, "requests": 3})
    assert (good.seconds, good.timed_output, good.output_rate, good.requests) == (2.0, 40, 20.0, 3)
    for bad_total in (0, -1, -0.5, float("nan"), float("inf"), True, "2", 2**53):
        loaded = ExternalUsage.from_wire({**old, "generation_total": bad_total})
        assert loaded.generation_total is None, bad_total
    for bad_baseline in (-1, True, 2.5, "4", 2**53):
        loaded = ExternalUsage.from_wire({**old, "output_baseline": bad_baseline})
        assert loaded.output_baseline is None, bad_baseline
    zero = ExternalUsage.from_wire({**old, "output_baseline": 0})
    assert zero.output_baseline == 0


def test_external_cumulative_generation_total_pairs_only_its_increase_with_a_turn():
    one = ExternalUsage(complete=True).observe(
        TurnTelemetry(
            input_tokens=100,
            cached_input_tokens=50,
            output_tokens=40,
            requests=3,
            generation_total_seconds=2.0,
        )
    )
    assert (one.timed_output, one.seconds, one.output_rate, one.generation_total) == (40, 2.0, 20.0, 2.0)
    restored = ExternalUsage.from_wire(one.to_wire())
    assert restored == one
    # Claude's duration_api_ms is the conversation's cumulative API time: only the increase over the stored
    # total is this turn's window, paired with this turn's output tokens.
    two = restored.observe(
        TurnTelemetry(
            input_tokens=120,
            cached_input_tokens=60,
            output_tokens=30,
            requests=2,
            generation_total_seconds=3.5,
        )
    )
    assert (two.timed_output, two.seconds, two.output_rate, two.generation_total, two.requests) == (
        70,
        3.5,
        20.0,
        3.5,
        5,
    )
    # Re-observing the same total adds no window and leaves the accumulated rate alone.
    repeated = two.observe(
        TurnTelemetry(input_tokens=0, cached_input_tokens=0, output_tokens=0, generation_total_seconds=3.5)
    )
    assert (repeated.timed_output, repeated.seconds, repeated.requests) == (70, 3.5, 5)
    # A decreased total (a reset vendor conversation) contributes no window and becomes the new baseline.
    reset = repeated.observe(
        TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=5, generation_total_seconds=0.5)
    )
    assert (reset.timed_output, reset.seconds, reset.generation_total) == (70, 3.5, 0.5)
    resumed = reset.observe(
        TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=20, generation_total_seconds=2.0)
    )
    assert (resumed.timed_output, resumed.seconds, resumed.output_rate, resumed.generation_total) == (
        90,
        5.0,
        18.0,
        2.0,
    )


def test_external_cumulative_generation_total_without_a_baseline_or_after_a_gap_never_invents_a_rate():
    # A resumed legacy snapshot has no stored total: its first total is only the new baseline.
    legacy = ExternalUsage(sent=100, made=40, complete=True)
    first = legacy.observe(
        TurnTelemetry(input_tokens=50, cached_input_tokens=10, output_tokens=30, generation_total_seconds=9.0)
    )
    assert (first.timed_output, first.seconds, first.output_rate, first.generation_total) == (None, None, None, 9.0)
    second = first.observe(
        TurnTelemetry(input_tokens=50, cached_input_tokens=10, output_tokens=20, generation_total_seconds=11.0)
    )
    assert (second.timed_output, second.seconds, second.output_rate, second.generation_total) == (20, 2.0, 10.0, 11.0)
    # A gap drops the baseline while keeping the accumulated rate; the next total re-bases without a window.
    gap = second.observe(None)
    assert (gap.generation_total, gap.timed_output, gap.seconds) == (None, 20, 2.0)
    after_gap = gap.observe(
        TurnTelemetry(input_tokens=50, cached_input_tokens=10, output_tokens=40, generation_total_seconds=15.0)
    )
    assert (after_gap.timed_output, after_gap.seconds, after_gap.generation_total) == (20, 2.0, 15.0)
    following = after_gap.observe(
        TurnTelemetry(input_tokens=50, cached_input_tokens=10, output_tokens=10, generation_total_seconds=16.0)
    )
    assert (following.timed_output, following.seconds, following.output_rate) == (30, 3.0, 10.0)
    # A metadata-only turn (merged or injected result) can still advance the baseline for the next exact turn.
    merged = ExternalUsage(complete=True).observe(TurnTelemetry(generation_total_seconds=1.5))
    assert (merged.seconds, merged.generation_total) == (None, 1.5)
    timed = merged.observe(
        TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=20, generation_total_seconds=2.0)
    )
    assert (timed.timed_output, timed.seconds, timed.output_rate) == (20, 0.5, 40.0)
    # A fresh session (complete, nothing observed) starts from zero.
    fresh = ExternalUsage(complete=True).observe(
        TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=40, generation_total_seconds=2.0)
    )
    assert (fresh.timed_output, fresh.seconds, fresh.output_rate) == (40, 2.0, 20.0)


def test_external_cumulative_generation_total_ignores_invalid_values():
    for bad in (0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, "2", 2**53, 1e300):
        usage = ExternalUsage(complete=True).observe(
            TurnTelemetry(
                input_tokens=10,
                cached_input_tokens=0,
                output_tokens=5,
                generation_total_seconds=bad,
            )
        )
        assert usage.made == 5
        assert (usage.generation_total, usage.seconds, usage.timed_output, usage.output_rate) == (
            None,
            None,
            None,
            None,
        ), bad
    # An invalid total on a later turn drops the baseline instead of keeping an older one.
    one = ExternalUsage(complete=True).observe(
        TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=5, generation_total_seconds=2.0)
    )
    broken = one.observe(
        TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=5, generation_total_seconds=-1.0)
    )
    assert (broken.generation_total, broken.seconds, broken.timed_output) == (None, 2.0, 5)


def test_external_thread_gap_drops_the_output_baseline_until_rebased():
    one = ExternalUsage(complete=True).observe(
        TurnTelemetry(
            input_tokens=900, cached_input_tokens=200, output_tokens=100, thread_totals=True, generation_seconds=2.0
        )
    )
    assert (one.output_baseline, one.timed_output, one.seconds) == (100, 100, 2.0)
    # A gap keeps the displayed thread totals but drops the baseline: the next snapshot's delta may include the
    # unmeasured turn's output, so it re-bases without pairing that delta with its own generation window.
    gap = one.observe(None)
    assert (gap.made, gap.output_baseline, gap.timed_output, gap.seconds) == (100, None, 100, 2.0)
    rebased = gap.observe(
        TurnTelemetry(
            input_tokens=1100, cached_input_tokens=300, output_tokens=170, thread_totals=True, generation_seconds=3.0
        )
    )
    assert (rebased.made, rebased.output_baseline, rebased.timed_output, rebased.seconds) == (170, 170, 100, 2.0)
    after = rebased.observe(
        TurnTelemetry(
            input_tokens=1200, cached_input_tokens=350, output_tokens=200, thread_totals=True, generation_seconds=1.0
        )
    )
    assert (after.timed_output, after.seconds, after.output_rate, after.output_baseline) == (130, 3.0, 130 / 3.0, 200)
    # Resume from the wire keeps the baseline, so the first turn after a clean resume still pairs its delta.
    resumed = ExternalUsage.from_wire(one.to_wire()).observe(
        TurnTelemetry(
            input_tokens=1000, cached_input_tokens=300, output_tokens=160, thread_totals=True, generation_seconds=1.5
        )
    )
    assert (resumed.timed_output, resumed.seconds, resumed.output_rate) == (160, 3.5, 160 / 3.5)
    # An older snapshot without the baseline re-bases once rather than pairing an unknown delta.
    old = ExternalUsage.from_wire({"sent": 900, "made": 100, "cache": {**one.cache.to_wire()}, "complete": False})
    assert old.output_baseline is None
    first = old.observe(
        TurnTelemetry(
            input_tokens=1000, cached_input_tokens=300, output_tokens=160, thread_totals=True, generation_seconds=1.5
        )
    )
    assert (first.timed_output, first.seconds, first.output_baseline) == (None, None, 160)


def test_external_usage_output_rate_is_none_when_the_measured_ratio_overflows():
    usage = ExternalUsage(complete=True).observe(
        TurnTelemetry(input_tokens=1, cached_input_tokens=0, output_tokens=2**53 - 1, generation_seconds=1e-300)
    )
    assert (usage.seconds, usage.timed_output) == (1e-300, 2**53 - 1)
    assert usage.output_rate is None


def test_external_usage_wire_roundtrip_preserves_context_and_window():
    one = ExternalUsage(complete=True).observe(
        TurnTelemetry(model="agy-model", context_tokens=24_000, context_window=200_000)
    )
    assert (one.context, one.window) == (24_000, 200_000)
    restored = ExternalUsage.from_wire(one.to_wire())
    assert restored == one
    assert (restored.context, restored.window) == (24_000, 200_000)


async def test_read_external_turn_reuses_single_writer_handle_while_recording_before_delivery(tmp_path, monkeypatch):
    from pathlib import Path

    from zettcode.harness import AssistantText, Conversation, Prompt, ReasoningText, ToolCall, TurnEnd
    from zettcode.sdk.external_history import ExternalHistory
    from zettcode.sdk.external_turn import read_external_turn

    class ChunkyConversation(Conversation):
        resume_handle = "chunky"

        async def turn(self, prompt: Prompt):
            del prompt
            yield ReasoningText("think ")
            yield ReasoningText("hard")
            yield AssistantText("hel")
            yield AssistantText("lo ")
            yield AssistantText("world")
            yield ToolCall("c1", "bash", {"command": "ls"})
            yield AssistantText("done")
            yield TurnEnd("hello worlddone")

    history = ExternalHistory(tmp_path / "events.jsonl")
    history.initialize("s1", "agy", "m1")

    write_opens = 0
    real_open = Path.open

    def counting_open(self, mode="r", *args, **kwargs):
        nonlocal write_opens
        if self == history.path and "r+" in str(mode):
            write_opens += 1
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)

    seen = []

    def receive(event):
        seen.append((event, list(history.events())[-1].kind))

    end = await read_external_turn(ChunkyConversation(), Prompt("hi"), history, 1, on_event=receive)
    assert end.text == "hello worlddone"
    assert len(seen) == 7
    assert write_opens == 1
    assert seen[0][1] == "reasoning"
    assert seen[2][1] == "assistant"
    assert seen[5][1] == "tool_call"

    # Torn tail is truncated on open_writer entry, nested open_writer is re-entrant, and errors clean up _active_writer.
    with history.path.open("ab") as f:
        f.write(b'{"turn": 1, "kind": "assistant", "payload": {"text": "torn')
    with history.open_writer():
        with history.open_writer():
            history.append(2, "assistant", text="after-torn")
    assert history._active_writer is None
    assert list(history.events())[-1].payload == {"text": "after-torn"}

    with pytest.raises(RuntimeError, match="boom"):
        with history.open_writer():
            raise RuntimeError("boom")
    assert history._active_writer is None
