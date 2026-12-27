"""Project vendor observations without guessing defaults, counters, or cache coverage."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from unicodedata import category

from zettcode.harness import TurnTelemetry, UsageUpdated
from zettcode.sdk.external_effort import valid_effort_id
from zettcode.wire import SessionCache


def tokens(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**53 else None


def generation_seconds(value: object) -> float | None:
    """Accept a finite positive generation window in seconds; ignore booleans, zero, negatives and nonsense."""
    if type(value) is int or type(value) is float:
        seconds = float(value)
        if math.isfinite(seconds) and 0 < seconds < 2**53:
            return seconds
    return None


def nonnegative_float(value: object) -> float | None:
    """Accept a finite non-negative float (such as cost_usd); ignore booleans, negatives and NaN/Inf."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        amount = float(value)
        if math.isfinite(amount) and 0.0 <= amount < 1e9:
            return amount
    return None


def model_id(value: object) -> str | None:
    if (
        isinstance(value, str)
        and 0 < len(value) <= 256
        and value.strip() == value
        and not any(category(char).startswith("C") for char in value)
    ):
        return value
    return None


@dataclass(frozen=True, slots=True)
class ExternalUsage:
    """Session usage built only from what external vendors reported; missing readings stay ``None``.

    ``seconds`` and ``timed_output`` are the measured generation window and the output tokens produced in
    it, accumulated only from turns that reported both; :attr:`output_rate` divides them with the same
    meaning as ``Usage.output_rate``. A turn missing either reading contributes to neither, so a thread
    snapshot with no attributable output delta never invents a rate or lowers one with an unknown window.
    ``requests`` is the vendor-reported model-call count, never zero for an unreported count.

    ``generation_total`` is the last cumulative API-call time a vendor reported for its conversation (a
    running total rather than a turn window): only the positive increase over the previous total pairs
    with a turn's output tokens, and a turn that reports no total drops it so the next total is not
    attributed across the gap. ``output_baseline`` is the thread output total the next thread snapshot
    may delta against: a snapshot after a gap or an invalidation clears it while keeping ``made`` for
    display, so unmeasured output is never paired with another turn's generation window.

    ``cost_usd`` accumulates session USD spend from per-turn ``TurnTelemetry.cost_usd`` (or replaces it on
    ``thread_totals=True``) or from deltas of cumulative ``TurnTelemetry.cost_total_usd`` against
    ``cost_total`` (preventing double-counting when a vendor reports running session cost totals across turns).
    ``cache_creation_tokens`` and ``reasoning_tokens`` track optional cache-write and reasoning-output tokens;
    an invalid thread-total snapshot clears ``reasoning_tokens`` (part of the overflowed token breakdown) while
    preserving unaffected ``cost_usd`` and ``cache_creation_tokens``.
    """

    context: int | None = None
    window: int | None = None
    sent: int | None = None
    made: int | None = None
    cache: SessionCache | None = None
    complete: bool = False
    seconds: float | None = None
    timed_output: int | None = None
    requests: int | None = None
    generation_total: float | None = None
    output_baseline: int | None = None
    cost_usd: float | None = None
    cache_creation_tokens: int | None = None
    reasoning_tokens: int | None = None
    cost_total: float | None = None

    def with_live(self, update: UsageUpdated) -> ExternalUsage:
        """Apply a transient mid-turn context reading without mutating cumulative spend counters."""
        live_context = tokens(update.context_tokens)
        live_window = tokens(update.context_window) or None
        if live_context is None and live_window is None:
            return self
        return replace(
            self,
            context=live_context if live_context is not None else self.context,
            window=live_window if live_window is not None else self.window,
        )

    @property
    def output_rate(self) -> float | None:
        """Return generated tokens per second of measured generation time, or ``None`` when unmeasured."""
        if self.seconds is None or self.timed_output is None or self.seconds <= 0 or self.timed_output <= 0:
            return None
        rate = self.timed_output / self.seconds
        return rate if math.isfinite(rate) else None

    def cumulative_window(self, total: float | None) -> float | None:
        """Return the positive increase of a vendor cumulative generation total over the stored baseline.

        A fresh session whose usage has not been observed yet starts from zero. A resumed session with no
        stored total has no baseline, so its first total is only recorded and never paired with one turn.
        """
        if total is None:
            return None
        prior = self.generation_total
        if prior is None:
            if not (
                self.complete
                and self.sent is None
                and self.made is None
                and self.seconds is None
                and self.requests is None
            ):
                return None
            prior = 0.0
        increase = total - prior
        return increase if increase > 0 else None

    def thread_baseline(self) -> tuple[int, int] | None:
        """Return the stored ``(input, output)`` thread totals the next snapshot may delta against.

        A fresh session that has not seen a snapshot starts from zero; a gap, an invalidation or an unknown
        start leaves no baseline, so the next snapshot is re-based instead of paired with this turn's window.
        """
        if self.output_baseline is None:
            if (
                self.complete
                and self.sent is None
                and self.made is None
                and self.seconds is None
                and self.requests is None
            ):
                return 0, 0
            return None
        if self.sent is None:
            return None
        return self.sent, self.output_baseline

    def cumulative_cost_delta(self, total: float | None) -> float | None:
        """Return this turn's USD spend delta from a vendor's running session cost ledger.

        A fresh session starts from 0.0; a monotonically increasing running total yields only its delta;
        a lower running total after a vendor process reset contributes its full value; a resumed session
        with no stored ``cost_total`` baseline records the baseline without inventing a delta across the gap.
        """
        if total is None:
            return None
        prior = self.cost_total
        if prior is None:
            if not (
                self.complete
                and self.cost_usd is None
                and self.sent is None
                and self.made is None
                and self.seconds is None
                and self.requests is None
            ):
                return None
            prior = 0.0
        if total >= prior:
            return total - prior
        # Vendor process restarted with a fresh running ledger.
        return total

    def observe(self, report: TurnTelemetry | None) -> ExternalUsage:
        if not isinstance(report, TurnTelemetry):
            # Count the gap in turn coverage without adding an input denominator. A gap also drops both
            # pairing baselines: a later total or deltas may include the unmeasured turn's spend.
            if self.cache is not None and self.cache.scope == "turn":
                return self.observe(TurnTelemetry())
            cache = self.cache
            if cache is not None:
                cache = replace(cache, from_start=False)
            return replace(
                self,
                context=None,
                window=None,
                cache=cache,
                complete=False,
                generation_total=None,
                output_baseline=None,
                cost_total=None,
            )
        context = tokens(report.context_tokens)
        window = (tokens(report.context_window) or None) if context is not None else None
        sent, made, read = map(tokens, (report.input_tokens, report.output_tokens, report.cached_input_tokens))
        seconds = generation_seconds(report.generation_seconds)
        total = generation_seconds(report.generation_total_seconds)
        calls = tokens(report.requests)
        cost = nonnegative_float(report.cost_usd)
        cost_total = nonnegative_float(report.cost_total_usd)
        cache_created = tokens(report.cache_creation_input_tokens)
        reasoning = tokens(report.reasoning_output_tokens)
        cache = self.cache
        if report.thread_totals is True:
            if sent is None or read is None or read > sent:
                valid = False
                # An explicit invalid replacement (e.g. Codex overflow) cannot leave an older snapshot on display.
                cache = None
            else:
                valid = True
                # The protocol gives the measured thread counters, not a count of measured calls or proof
                # that every call was measured. Replace the previous snapshot; do not count repeats.
                cache = SessionCache(read, sent, scope="thread")
            # The token fields are a thread snapshot: pair this turn's window with the output-token delta
            # from the stored baseline. A first snapshot of a fresh session has a zero baseline; a snapshot
            # after a gap or an invalidation re-bases without timing, so it never pairs unmeasured output.
            baseline = self.thread_baseline()
            prior_output = baseline[1] if baseline is not None else None
            delta = (
                made - prior_output if made is not None and prior_output is not None and made > prior_output else None
            )
            timed_output, total_seconds = self._timed(self.timed_output, self.seconds, delta, seconds)
            # A vendor-reported thread count replaces the previous one; an absent or invalid count is ignored.
            requests = calls if calls is not None else self.requests
            if cost is not None:
                next_cost: float | None = cost
            elif cost_total is not None:
                next_cost = self._add_float(self.cost_usd, self.cumulative_cost_delta(cost_total))
            else:
                next_cost = self.cost_usd
            return ExternalUsage(
                context=context,
                window=window,
                sent=sent,
                made=made,
                cache=cache,
                seconds=total_seconds,
                timed_output=timed_output,
                requests=requests,
                generation_total=total,
                output_baseline=made if valid and made is not None else None,
                cost_usd=next_cost,
                cache_creation_tokens=cache_created if cache_created is not None else self.cache_creation_tokens,
                reasoning_tokens=reasoning if valid else None,
                cost_total=cost_total,
            )
        # A vendor that reports its conversation's cumulative generation time instead of a turn window is
        # paired by delta; an explicit per-turn window wins when both are supplied. Either way a turn with
        # no total drops the stored baseline so a later total is never paired across the gap.
        window_seconds = seconds
        if window_seconds is None and total is not None:
            window_seconds = self.cumulative_window(total)
        turn_cost = cost if cost is not None else self.cumulative_cost_delta(cost_total)
        if sent is None and made is None and (cache is None or cache.scope != "turn"):
            # Metadata-only adapters do not imply a cache observation, but a cumulative total still advances
            # the baseline so the next turn's increase stays attributable.
            requests = self._add(self.requests, calls)
            return ExternalUsage(
                context=context,
                window=window,
                sent=self.sent,
                made=self.made,
                cache=cache,
                seconds=self.seconds,
                timed_output=self.timed_output,
                requests=requests,
                generation_total=total,
                cost_usd=self._add_float(self.cost_usd, turn_cost),
                cache_creation_tokens=self._add(self.cache_creation_tokens, cache_created),
                reasoning_tokens=self._add(self.reasoning_tokens, reasoning),
                cost_total=cost_total,
            )
        prior_cache = cache if cache is not None and cache.scope == "turn" else SessionCache(scope="turn")
        measured = sent is not None and sent > 0 and read is not None and read <= sent
        complete = self.complete and (measured or (sent == 0 and read == 0))
        cache = replace(
            prior_cache,
            read_tokens=prior_cache.read_tokens + (read if measured and read is not None else 0),
            input_tokens=prior_cache.input_tokens + (sent if measured and sent is not None else 0),
            measured_calls=prior_cache.measured_calls + int(measured),
            observed_calls=prior_cache.observed_calls + 1,
            from_start=complete,
        )
        timed_output, total_seconds = self._timed(self.timed_output, self.seconds, made, window_seconds)
        requests = self._add(self.requests, calls)
        return ExternalUsage(
            context=context,
            window=window,
            sent=self._add(self.sent, sent),
            made=self._add(self.made, made),
            cache=cache,
            complete=complete,
            seconds=total_seconds,
            timed_output=timed_output,
            requests=requests,
            generation_total=total,
            cost_usd=self._add_float(self.cost_usd, turn_cost),
            cache_creation_tokens=self._add(self.cache_creation_tokens, cache_created),
            reasoning_tokens=self._add(self.reasoning_tokens, reasoning),
            cost_total=cost_total,
        )

    def _add(self, before: int | None, now: int | None) -> int | None:
        if now is None:
            return before
        return tokens((before or 0) + now)

    def _add_float(self, before: float | None, now: float | None) -> float | None:
        if now is None:
            return before
        return nonnegative_float((before or 0.0) + now)

    def _timed(
        self,
        timed_output: int | None,
        seconds: float | None,
        output: int | None,
        window: float | None,
    ) -> tuple[int | None, float | None]:
        """Add only a complete positive (output tokens, generation window) pair; never create a zero denominator."""
        if output is None or output <= 0 or window is None:
            return timed_output, seconds
        total_output = self._add(timed_output, output)
        total_seconds = (seconds or 0.0) + window
        if total_output is None or not math.isfinite(total_seconds) or not 0 < total_seconds < 2**53:
            return timed_output, seconds
        return total_output, total_seconds

    def to_wire(self) -> dict[str, object]:
        data: dict[str, object] = {
            "sent": self.sent,
            "made": self.made,
            "cache": self.cache.to_wire() if self.cache is not None else None,
            "complete": self.complete,
            "seconds": self.seconds,
            "timed_output": self.timed_output,
            "requests": self.requests,
            "generation_total": self.generation_total,
            "output_baseline": self.output_baseline,
        }
        if self.context is not None:
            data["context"] = self.context
        if self.window is not None:
            data["window"] = self.window
        if self.cost_usd is not None:
            data["cost_usd"] = self.cost_usd
        if self.cost_total is not None:
            data["cost_total"] = self.cost_total
        if self.cache_creation_tokens is not None:
            data["cache_creation_tokens"] = self.cache_creation_tokens
        if self.reasoning_tokens is not None:
            data["reasoning_tokens"] = self.reasoning_tokens
        return data

    @classmethod
    def from_wire(cls, raw: object) -> ExternalUsage:
        if not isinstance(raw, dict):
            return cls()
        cache = SessionCache.from_wire(raw.get("cache"))
        if cache is not None and cache.scope == "call":
            cache = None
        seconds = generation_seconds(raw.get("seconds"))
        timed_output = tokens(raw.get("timed_output"))
        if seconds is None or timed_output is None or timed_output <= 0:
            seconds = timed_output = None
        return cls(
            context=tokens(raw.get("context")),
            window=tokens(raw.get("window")),
            sent=tokens(raw.get("sent")),
            made=tokens(raw.get("made")),
            cache=cache,
            complete=raw.get("complete") is True,
            seconds=seconds,
            timed_output=timed_output,
            requests=tokens(raw.get("requests")),
            generation_total=generation_seconds(raw.get("generation_total")),
            output_baseline=tokens(raw.get("output_baseline")),
            cost_usd=nonnegative_float(raw.get("cost_usd")),
            cache_creation_tokens=tokens(raw.get("cache_creation_tokens")),
            reasoning_tokens=tokens(raw.get("reasoning_tokens")),
            cost_total=nonnegative_float(raw.get("cost_total")),
        )


def effort_id(value: str | None) -> str | None:
    return value if valid_effort_id(value) else None
