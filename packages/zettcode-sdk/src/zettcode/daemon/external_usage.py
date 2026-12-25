"""Project vendor observations without guessing defaults, counters, or cache coverage."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from unicodedata import category

from zettcode.harness import TurnTelemetry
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

    @property
    def output_rate(self) -> float | None:
        """Return generated tokens per second of measured generation time, or ``None`` when unmeasured."""
        if self.seconds is None or self.timed_output is None or self.seconds <= 0 or self.timed_output <= 0:
            return None
        return self.timed_output / self.seconds

    def observe(self, report: TurnTelemetry | None) -> ExternalUsage:
        if not isinstance(report, TurnTelemetry):
            # Count the gap in turn coverage without adding an input denominator.
            if self.cache is not None and self.cache.scope == "turn":
                return self.observe(TurnTelemetry())
            cache = self.cache
            if cache is not None:
                cache = replace(cache, from_start=False)
            return replace(self, context=None, window=None, cache=cache, complete=False)
        context = tokens(report.context_tokens)
        window = (tokens(report.context_window) or None) if context is not None else None
        sent, made, read = map(tokens, (report.input_tokens, report.output_tokens, report.cached_input_tokens))
        seconds = generation_seconds(report.generation_seconds)
        calls = tokens(report.requests)
        cache = self.cache
        if report.thread_totals is True:
            if sent is None or read is None or read > sent:
                # An explicit invalid replacement (e.g. Codex overflow) cannot leave an older snapshot on display.
                cache = None
            else:
                # The protocol gives the measured thread counters, not a count of measured calls or proof
                # that every call was measured. Replace the previous snapshot; do not count repeats.
                cache = SessionCache(read, sent, scope="thread")
            # The token fields are a thread snapshot, so pair this turn's measured window with the output-token
            # delta from the previous snapshot. A first snapshot of a fresh session (complete) has a zero
            # baseline; a snapshot after a resumed gap or an invalidation has none and contributes no timing.
            prior_output = self.made if self.made is not None else (0 if self.complete else None)
            delta = (
                made - prior_output if made is not None and prior_output is not None and made > prior_output else None
            )
            timed_output, total_seconds = self._timed(self.timed_output, self.seconds, delta, seconds)
            # A vendor-reported thread count replaces the previous one; an absent or invalid count is ignored.
            requests = calls if calls is not None else self.requests
            return ExternalUsage(
                context=context,
                window=window,
                sent=sent,
                made=made,
                cache=cache,
                seconds=total_seconds,
                timed_output=timed_output,
                requests=requests,
            )
        if sent is None and made is None and (cache is None or cache.scope != "turn"):
            # Metadata-only adapters do not imply a cache observation.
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
        timed_output, total_seconds = self._timed(self.timed_output, self.seconds, made, seconds)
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
        )

    def _add(self, before: int | None, now: int | None) -> int | None:
        if now is None:
            return before
        return tokens((before or 0) + now)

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
        return {
            "sent": self.sent,
            "made": self.made,
            "cache": self.cache.to_wire() if self.cache is not None else None,
            "complete": self.complete,
            "seconds": self.seconds,
            "timed_output": self.timed_output,
            "requests": self.requests,
        }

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
            sent=tokens(raw.get("sent")),
            made=tokens(raw.get("made")),
            cache=cache,
            complete=raw.get("complete") is True,
            seconds=seconds,
            timed_output=timed_output,
            requests=tokens(raw.get("requests")),
        )


def effort_id(value: str | None) -> str | None:
    return value if valid_effort_id(value) else None
