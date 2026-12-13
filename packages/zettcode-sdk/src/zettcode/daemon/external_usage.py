"""Project vendor observations without guessing defaults, counters, or cache coverage."""

from __future__ import annotations

from dataclasses import dataclass, replace
from unicodedata import category

from zettcode.harness import TurnTelemetry
from zettcode.sdk.external_effort import valid_effort_id
from zettcode.wire import SessionCache


def tokens(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**53 else None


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
    context: int | None = None
    window: int | None = None
    sent: int | None = None
    made: int | None = None
    cache: SessionCache | None = None
    complete: bool = False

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
        cache = self.cache
        if report.thread_totals is True:
            if sent is None or read is None or read > sent:
                # An explicit invalid replacement (e.g. Codex overflow) cannot leave an older snapshot on display.
                cache = None
            else:
                # The protocol gives the measured thread counters, not a count of measured calls or proof
                # that every call was measured. Replace the previous snapshot; do not count repeats.
                cache = SessionCache(read, sent, scope="thread")
            return ExternalUsage(context, window, sent, made, cache)
        if sent is None and made is None and (cache is None or cache.scope != "turn"):
            # Metadata-only adapters do not imply a cache observation.
            return ExternalUsage(context, window, self.sent, self.made, cache, False)
        prior = cache if cache is not None and cache.scope == "turn" else SessionCache(scope="turn")
        measured = sent is not None and sent > 0 and read is not None and read <= sent
        complete = self.complete and (measured or (sent == 0 and read == 0))
        cache = replace(
            prior,
            read_tokens=prior.read_tokens + (read if measured and read is not None else 0),
            input_tokens=prior.input_tokens + (sent if measured and sent is not None else 0),
            measured_calls=prior.measured_calls + int(measured),
            observed_calls=prior.observed_calls + 1,
            from_start=complete,
        )
        return ExternalUsage(context, window, self._add(self.sent, sent), self._add(self.made, made), cache, complete)

    def _add(self, before: int | None, now: int | None) -> int | None:
        if now is None:
            return before
        return tokens((before or 0) + now)

    def to_wire(self) -> dict[str, object]:
        return {
            "sent": self.sent,
            "made": self.made,
            "cache": self.cache.to_wire() if self.cache is not None else None,
            "complete": self.complete,
        }

    @classmethod
    def from_wire(cls, raw: object) -> ExternalUsage:
        if not isinstance(raw, dict):
            return cls()
        cache = SessionCache.from_wire(raw.get("cache"))
        if cache is not None and cache.scope == "call":
            cache = None
        return cls(
            sent=tokens(raw.get("sent")),
            made=tokens(raw.get("made")),
            cache=cache,
            complete=raw.get("complete") is True,
        )


def effort_id(value: str | None) -> str | None:
    return value if valid_effort_id(value) else None
