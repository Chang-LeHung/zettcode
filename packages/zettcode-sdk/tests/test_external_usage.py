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
