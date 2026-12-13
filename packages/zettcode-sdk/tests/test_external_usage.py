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
