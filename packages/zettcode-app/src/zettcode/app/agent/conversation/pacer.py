"""Adaptive rate-tracking stream pacer for smooth thinking and answer reveal.

Decouples token ingestion (producer) from terminal frame presentation (consumer) so bursty
chunks render at a visually steady pace that tracks the model's true arrival rate — fast when
tokens arrive fast, slow when they arrive slow — without ever delaying network reception,
tool execution, persistence, or turn completion.

See ``docs/internal/stream-pacing.md`` for the full mathematical model and invariants (R30).
"""

from __future__ import annotations

import math
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

Channel = Literal["thinking", "answer"]

#: Target jitter-buffer cushion (seconds): absorbs bursty SSE/proxy chunks with negligible visual lag.
TARGET_CUSHION_SECONDS = 0.14
#: Proportional catch-up horizon (seconds): smoothly converges backlog toward target cushion.
CATCHUP_HORIZON_SECONDS = 0.20
#: Hard upper bound on visual lag (seconds): guarantees screen never falls further behind than this.
MAX_LAG_SECONDS = 0.38
#: EWMA smoothing factor for upstream arrival rate (chars/s).
RATE_EWMA_ALPHA = 0.30
#: Minimum arrival-rate sampling window (seconds) so microsecond chunk bursts do not spike estimates.
SAMPLE_WINDOW_MIN_SECONDS = 0.04
#: Half-life (seconds) for gently decaying estimated arrival rate during upstream pauses.
IDLE_DECAY_HALFLIFE_SECONDS = 0.35
#: Minimum reveal rate (chars/s) so tiny tail fragments finish cleanly without stalling.
MIN_RATE_CPS = 12.0
#: Maximum per-second multiplicative acceleration / deceleration (slew-rate limiter).
MAX_ACCEL_PER_SECOND = 5.0
MAX_DECEL_PER_SECOND = 6.0
#: Clamp frame dt (seconds) so a GC pause or tab switch cannot produce a giant single-frame jump.
MAX_STEP_DT_SECONDS = 0.10
#: Scheduler animation token owned by the stream pacer (released immediately when buffers drain).
STREAM_PACE_TOKEN = "stream_pace"


def _is_grapheme_extender(ch: str) -> bool:
    """Return whether ``ch`` attaches to the preceding grapheme cluster and must not be split off."""
    code = ord(ch)
    if code in (0x200D, 0xFE0E, 0xFE0F):  # ZWJ, text/emoji variation selectors
        return True
    if 0x1F3FB <= code <= 0x1F3FF:  # Emoji Fitzpatrick skin-tone modifiers
        return True
    return unicodedata.category(ch) in ("Mn", "Mc", "Me")


def safe_grapheme_cut(text: str, budget: int) -> int:
    """Return a slice end ``>= min(len(text), max(1, budget))`` that never splits a grapheme cluster."""
    length = len(text)
    if budget <= 0 or length == 0:
        return 0
    if budget >= length:
        return length
    cut = budget
    # Include any trailing combining marks, variation selectors, skin-tone modifiers, or ZWJ sequences.
    while cut < length:
        if text[cut - 1] == "\u200d":
            # Never leave a trailing ZWJ on the left side of a cut: pull the joined character across too.
            cut += 1
            continue
        ch = text[cut]
        if _is_grapheme_extender(ch):
            cut += 1
            continue
        # Regional indicator pairs (flags): avoid splitting an odd count if next char is also regional indicator.
        if 0x1F1E6 <= ord(ch) <= 0x1F1FF and 0x1F1E6 <= ord(text[cut - 1]) <= 0x1F1FF:
            run = 0
            pos = cut - 1
            while pos >= 0 and 0x1F1E6 <= ord(text[pos]) <= 0x1F1FF:
                run += 1
                pos -= 1
            if run % 2 == 1:
                cut += 1
                continue
        break
    return cut


@dataclass
class _ChannelState:
    """Independent pacing state for one stream channel (``thinking`` or ``answer``)."""

    buffer: list[str] = field(default_factory=list)
    buffered_chars: int = 0
    # Arrival-rate sampling window
    window_start: float | None = None
    window_chars: int = 0
    last_arrival: float | None = None
    # Smoothed arrival rate (chars/s) & current slew-limited output rate (chars/s)
    rate_in: float = 0.0
    rate_out: float = 0.0
    # Fractional character carry across frames
    carry: float = 0.0
    last_step: float | None = None

    def append(self, text: str, now: float) -> None:
        n = len(text)
        if n <= 0:
            return
        self.buffer.append(text)
        self.buffered_chars += n
        prev_arrival = self.last_arrival
        if prev_arrival is not None and self.buffered_chars == n:
            # Buffer was empty (either naturally drained or after a barrier flush): decay rates across the
            # elapsed idle gap so a fast-to-slow transition paces smoothly from the first new chunk.
            gap_anchor = prev_arrival if self.last_step is None else max(prev_arrival, self.last_step)
            gap = max(0.0, now - gap_anchor)
            if gap > SAMPLE_WINDOW_MIN_SECONDS:
                if self.rate_in > 0.0:
                    self.rate_in = max(MIN_RATE_CPS, self.rate_in * math.pow(0.5, gap / IDLE_DECAY_HALFLIFE_SECONDS))
                if self.rate_out > self.rate_in > 0.0:
                    target_floor = max(MIN_RATE_CPS, self.rate_in)
                    self.rate_out = max(target_floor, self.rate_out / math.pow(MAX_DECEL_PER_SECOND, gap))
        if self.window_start is None:
            self.window_start = now
            self.window_chars = n
            if self.rate_in <= 0.0:
                # Bootstrap estimate so first frames start smoothly without waiting for a second chunk.
                self.rate_in = max(MIN_RATE_CPS, n / TARGET_CUSHION_SECONDS)
            if self.rate_out <= 0.0:
                self.rate_out = self.rate_in
        else:
            self.window_chars += n
            elapsed = now - self.window_start
            if elapsed >= SAMPLE_WINDOW_MIN_SECONDS:
                sample_rate = self.window_chars / elapsed
                if self.rate_in <= 0.0:
                    self.rate_in = sample_rate
                else:
                    self.rate_in = (1.0 - RATE_EWMA_ALPHA) * self.rate_in + RATE_EWMA_ALPHA * sample_rate
                self.window_start = now
                self.window_chars = 0
        self.last_arrival = now
        if self.last_step is None or self.buffered_chars == n:
            self.last_step = now

    def take_all(self) -> str:
        if self.buffered_chars <= 0:
            return ""
        text = "".join(self.buffer)
        self.buffer.clear()
        self.buffered_chars = 0
        self.window_start = None
        self.window_chars = 0
        self.carry = 0.0
        self.last_step = None
        return text

    def reset(self) -> None:
        self.buffer.clear()
        self.buffered_chars = 0
        self.window_start = None
        self.window_chars = 0
        self.last_arrival = None
        self.rate_in = 0.0
        self.rate_out = 0.0
        self.carry = 0.0
        self.last_step = None

    def step(self, now: float) -> str:
        if self.buffered_chars <= 0:
            self.carry = 0.0
            self.last_step = None
            return ""
        prev_step = self.last_step if self.last_step is not None else now
        real_dt = max(0.0, now - prev_step)
        dt = min(MAX_STEP_DT_SECONDS, real_dt)
        self.last_step = now
        if real_dt <= 0.0:
            return ""

        # Account for any recent sample window if enough time passed since last arrival.
        idle = max(0.0, now - self.last_arrival) if self.last_arrival is not None else 0.0
        decay = math.pow(0.5, idle / IDLE_DECAY_HALFLIFE_SECONDS) if idle > SAMPLE_WINDOW_MIN_SECONDS else 1.0
        r_eff = max(MIN_RATE_CPS, self.rate_in * decay)

        # Target cushion scales with arrival rate: steady state yields r_out ~= r_eff.
        backlog = float(self.buffered_chars)
        target_backlog = r_eff * TARGET_CUSHION_SECONDS
        ff_p_rate = r_eff + (backlog - target_backlog) / CATCHUP_HORIZON_SECONDS
        hard_lag_rate = backlog / MAX_LAG_SECONDS
        r_desired = max(MIN_RATE_CPS, ff_p_rate, hard_lag_rate)

        # Slew-rate limit rate_out toward r_desired for visual smoothness (while still honoring hard_lag_rate).
        if self.rate_out <= 0.0:
            self.rate_out = r_desired
        else:
            max_up = self.rate_out * math.pow(MAX_ACCEL_PER_SECOND, dt)
            max_down = self.rate_out / math.pow(MAX_DECEL_PER_SECOND, dt)
            slewed = min(max_up, max(max_down, r_desired))
            self.rate_out = max(slewed, hard_lag_rate, MIN_RATE_CPS)

        # Enforce hard lag ceiling against real elapsed frame spacing even when CPU-budget throttling
        # widens frame intervals beyond MAX_STEP_DT_SECONDS.
        hard_lag_budget = backlog * min(1.0, real_dt / MAX_LAG_SECONDS)
        budget_float = max(self.rate_out * dt, hard_lag_budget) + self.carry
        count = int(budget_float)
        if count <= 0:
            self.carry = budget_float
            return ""
        self.carry = budget_float - count

        joined = "".join(self.buffer)
        cut = safe_grapheme_cut(joined, count)
        emitted = joined[:cut]
        remainder = joined[cut:]
        if remainder:
            self.buffer = [remainder]
            self.buffered_chars = len(remainder)
        else:
            self.buffer.clear()
            self.buffered_chars = 0
            self.carry = 0.0
            self.last_step = now
        return emitted


class StreamPacer:
    """Two-channel (thinking + answer) adaptive stream pacer wired to the TUI frame loop."""

    def __init__(
        self,
        *,
        emit_thinking: Callable[[str], None],
        emit_answer: Callable[[str], None],
        enabled: Callable[[], bool] | bool = True,
        clock: Callable[[], float] = time.monotonic,
        on_active_changed: Callable[[bool], None] | None = None,
    ) -> None:
        self._emit: dict[Channel, Callable[[str], None]] = {
            "thinking": emit_thinking,
            "answer": emit_answer,
        }
        self._enabled = enabled
        self._clock = clock
        self._on_active_changed = on_active_changed
        self._channels: dict[Channel, _ChannelState] = {
            "thinking": _ChannelState(),
            "answer": _ChannelState(),
        }
        self._active = False

    @property
    def enabled(self) -> bool:
        return self._enabled() if callable(self._enabled) else bool(self._enabled)

    @enabled.setter
    def enabled(self, value: Callable[[], bool] | bool) -> None:
        self._enabled = value
        if not self.enabled and self.has_pending:
            self.flush()

    @property
    def has_pending(self) -> bool:
        return any(state.buffered_chars > 0 for state in self._channels.values())

    def buffered_chars(self, channel: Channel | None = None) -> int:
        if channel is not None:
            return self._channels[channel].buffered_chars
        return sum(state.buffered_chars for state in self._channels.values())

    def current_rate(self, channel: Channel) -> float:
        """Return the current smoothed output rate (chars/s) for ``channel`` (for telemetry/tests)."""
        return self._channels[channel].rate_out

    def _sync_active(self) -> None:
        now_active = self.has_pending
        if now_active != self._active:
            self._active = now_active
            if self._on_active_changed is not None:
                self._on_active_changed(now_active)

    def push(self, channel: Channel, delta: str, *, now: float | None = None) -> None:
        """Accept one streamed text fragment from the model without blocking."""
        if not delta:
            return
        if not self.enabled:
            if self.has_pending:
                self.flush()
            self._emit[channel](delta)
            return
        # Switching from thinking to answer flushes any trailing thinking first so ordering is exact.
        if channel == "answer" and self._channels["thinking"].buffered_chars > 0:
            self.flush("thinking")
        ts = self._clock() if now is None else now
        self._channels[channel].append(delta, ts)
        self._sync_active()

    def step(self, *, now: float | None = None) -> bool:
        """Advance all pending channels for one rendered frame; return whether any text was emitted."""
        if not self.has_pending:
            self._sync_active()
            return False
        if not self.enabled:
            return self.flush()
        ts = self._clock() if now is None else now
        emitted_any = False
        for channel in ("thinking", "answer"):
            chunk = self._channels[channel].step(ts)
            if chunk:
                self._emit[channel](chunk)
                emitted_any = True
        self._sync_active()
        return emitted_any

    def flush(self, channel: Channel | None = None) -> bool:
        """Immediately drain buffered text on a semantic barrier (tool call, phase change, turn end)."""
        targets: tuple[Channel, ...] = (channel,) if channel is not None else ("thinking", "answer")
        emitted_any = False
        for name in targets:
            chunk = self._channels[name].take_all()
            if chunk:
                self._emit[name](chunk)
                emitted_any = True
        self._sync_active()
        return emitted_any

    def reset(self) -> None:
        """Flush nothing and reset rate estimators between turns."""
        for state in self._channels.values():
            state.reset()
        self._sync_active()
