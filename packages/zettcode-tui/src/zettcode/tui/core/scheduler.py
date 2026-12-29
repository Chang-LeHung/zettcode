"""Frame scheduling that coalesces repaints and caps render CPU usage."""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic

#: Default frame ceiling (frames per second) for both requested repaints and animations.
DEFAULT_MAX_FPS = 60.0

#: Maximum share of one CPU core a requested repaint may consume before it is slowed down.
DEFAULT_CPU_BUDGET = 0.50

#: Upper adaptive CPU share a requested repaint may temporarily expand to when recent frames
#: have been delayed or throttled, keeping interaction and streaming smooth.
DEFAULT_BOOST_CPU_BUDGET = 0.80

#: Maximum share of one CPU core an animation-only frame may consume before it is slowed down.
DEFAULT_ANIMATION_CPU_BUDGET = 0.25

#: Upper bound on the adaptive frame interval (seconds), preventing a single spike
#: from locking the UI below one frame per second.
DEFAULT_MAX_BUDGET = 1.2

#: Smoothing factor for the exponential moving average of paint CPU durations.
_PAINT_EMA_ALPHA = 0.35

#: How quickly recent frame lag raises the adaptive CPU budget toward ``boost_cpu_budget``,
#: and how gradually it settles back toward ``cpu_budget`` once frames finish cleanly on time.
_LAG_PRESSURE_STEP = 0.40
_LAG_PRESSURE_POLL_STEP = 0.30
_LAG_PRESSURE_DECAY = 0.85
_LAG_PRESSURE_FLOOR = 0.01


class Scheduler:
    """Decide when the application should paint its next frame.

    Both explicit repaint requests and animations share a frame ceiling so rapid
    bursts of streaming tokens coalesce into one frame per interval instead of
    saturating the event loop. When a frame takes longer than expected on a slow
    machine or a huge terminal, :meth:`record_paint` widens the effective interval
    to keep rendering inside the CPU budget for that kind of frame.

    Fluency takes priority over strict CPU throttling: when recent frames have
    experienced lag or backoff beyond the base ``cpu_budget``, the effective
    budget temporarily boosts up toward ``boost_cpu_budget`` (default 80%) and
    decays smoothly back to ``cpu_budget`` (default 50%) once frames stay fast.

    Requested repaints and animation-only frames keep separate paint-time averages
    and CPU budgets: a request has a reader waiting on it and keeps a larger budget,
    while motion alone backs off sooner so a long wait stays cheap.
    """

    def __init__(
        self,
        *,
        max_fps: float = DEFAULT_MAX_FPS,
        cpu_budget: float = DEFAULT_CPU_BUDGET,
        boost_cpu_budget: float | None = None,
        animation_cpu_budget: float = DEFAULT_ANIMATION_CPU_BUDGET,
        max_budget: float = DEFAULT_MAX_BUDGET,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        """Configure the frame budget and the clock used to time frames.

        Args:
            max_fps: Ceiling for frames per second; must be positive.
            cpu_budget: Base fraction of one core reserved for requested repaints, in ``(0, 1]``.
            boost_cpu_budget: Adaptive upper fraction in ``[cpu_budget, 1]`` used when recent
                frames experience lag; defaults to ``max(DEFAULT_BOOST_CPU_BUDGET, cpu_budget)``.
            animation_cpu_budget: Fraction of one core reserved for animation-only frames, in ``(0, 1]``.
            max_budget: Hard ceiling in seconds on the adaptive frame interval.
            clock: Monotonic time source, injectable so tests can step time.
        """
        resolved_boost = max(DEFAULT_BOOST_CPU_BUDGET, cpu_budget) if boost_cpu_budget is None else boost_cpu_budget
        self._validate(
            max_fps=max_fps,
            cpu_budget=cpu_budget,
            boost_cpu_budget=resolved_boost,
            animation_cpu_budget=animation_cpu_budget,
            max_budget=max_budget,
        )
        self.max_fps = max_fps
        self.interval = 1.0 / max_fps
        self.cpu_budget = cpu_budget
        self.boost_cpu_budget = resolved_boost
        self.animation_cpu_budget = animation_cpu_budget
        self.max_budget = max(max_budget, self.interval)
        self.clock = clock
        self.on_request: Callable[[], None] | None = None
        self._last_frame = float("-inf")
        self._smoothed_paint = 0.0
        self._has_paint_sample = False
        self._animation_paint = 0.0
        self._has_animation_paint = False
        #: Recent frame-delay pressure in ``[0.0, 1.0]`` driving adaptive budget boost.
        self._lag_pressure = 0.0
        #: Monotonic timestamp when ``_dirty`` became true, used to detect delayed repaints.
        self._dirty_since: float | None = None
        self._dirty = True
        #: Whether the pending repaint was triggered by direct user input and should bypass
        #: the adaptive CPU cooldown (still bounded by ``max_fps``) so interaction stays snappy.
        self._urgent = False
        #: Whether the frame the last :meth:`poll` returned was asked for, as opposed to
        #: falling due on an animation's interval alone.
        self.requested = True
        self._animations: set[str] = set()

    @staticmethod
    def _validate(
        *,
        max_fps: float,
        cpu_budget: float,
        boost_cpu_budget: float,
        animation_cpu_budget: float,
        max_budget: float,
    ) -> None:
        if max_fps <= 0:
            raise ValueError("max_fps must be positive")
        if not 0 < cpu_budget <= 1.0:
            raise ValueError("cpu_budget must be in (0, 1]")
        if not 0 < boost_cpu_budget <= 1.0:
            raise ValueError("boost_cpu_budget must be in (0, 1]")
        if boost_cpu_budget < cpu_budget:
            raise ValueError("boost_cpu_budget must be greater than or equal to cpu_budget")
        if not 0 < animation_cpu_budget <= 1.0:
            raise ValueError("animation_cpu_budget must be in (0, 1]")
        if max_budget <= 0:
            raise ValueError("max_budget must be positive")

    def configure(
        self,
        *,
        max_fps: float | None = None,
        cpu_budget: float | None = None,
        boost_cpu_budget: float | None = None,
        animation_cpu_budget: float | None = None,
        max_budget: float | None = None,
    ) -> None:
        """Update frame ceiling and CPU budget settings live without resetting animations or timers."""
        next_fps = self.max_fps if max_fps is None else max_fps
        next_cpu = self.cpu_budget if cpu_budget is None else cpu_budget
        if boost_cpu_budget is None:
            next_boost = max(self.boost_cpu_budget, next_cpu)
        else:
            next_boost = boost_cpu_budget
        next_anim = self.animation_cpu_budget if animation_cpu_budget is None else animation_cpu_budget
        next_max = self.max_budget if max_budget is None else max_budget
        self._validate(
            max_fps=next_fps,
            cpu_budget=next_cpu,
            boost_cpu_budget=next_boost,
            animation_cpu_budget=next_anim,
            max_budget=next_max,
        )
        self.max_fps = next_fps
        self.interval = 1.0 / next_fps
        self.cpu_budget = next_cpu
        self.boost_cpu_budget = next_boost
        self.animation_cpu_budget = next_anim
        self.max_budget = max(next_max, self.interval)
        self._notify()

    @property
    def effective_cpu_budget(self) -> float:
        """Return the active requested-frame CPU budget, boosted toward ``boost_cpu_budget`` under lag."""
        return self.cpu_budget + (self.boost_cpu_budget - self.cpu_budget) * self._lag_pressure

    @property
    def effective_animation_cpu_budget(self) -> float:
        """Return the active animation-frame CPU budget, modestly lifted while under lag."""
        if self._lag_pressure <= 0.0:
            return self.animation_cpu_budget
        headroom = max(0.0, self.boost_cpu_budget - self.cpu_budget)
        lift = min(headroom * 0.5 * self._lag_pressure, max(0.0, self.boost_cpu_budget - self.animation_cpu_budget))
        return self.animation_cpu_budget + lift

    @property
    def budget(self) -> float:
        """Return the adaptive interval for the kind of frame the last :meth:`poll` returned."""
        return self._budget_for(self.requested)

    def _budget_for(self, requested: bool) -> float:
        """Return the minimum seconds between frames for a requested or animation-only frame."""
        if requested:
            if not self._has_paint_sample:
                return self.interval
            adaptive = self._smoothed_paint / self.effective_cpu_budget
        else:
            if not self._has_animation_paint:
                return self.interval
            adaptive = self._animation_paint / self.effective_animation_cpu_budget
        return min(self.max_budget, max(self.interval, adaptive))

    @property
    def animating(self) -> bool:
        """Return whether any animation token is registered."""
        return bool(self._animations)

    @property
    def pending(self) -> bool:
        """Return whether a repaint has been requested and not yet taken."""
        return self._dirty

    @property
    def urgent(self) -> bool:
        """Return whether the pending repaint is an interactive request bypassing EMA cooldown."""
        return self._urgent

    @property
    def animations(self) -> tuple[str, ...]:
        """Return the registered animation tokens, sorted."""
        return tuple(sorted(self._animations))

    def record_paint(self, duration: float) -> None:
        """Record CPU seconds spent painting a frame, smoothed into that frame kind's average."""
        sample = max(0.0, duration)
        if self.requested:
            if not self._has_paint_sample:
                self._smoothed_paint = sample
                self._has_paint_sample = True
            else:
                self._smoothed_paint = _PAINT_EMA_ALPHA * sample + (1.0 - _PAINT_EMA_ALPHA) * self._smoothed_paint
            # If this paint exceeded the base budget's per-frame allowance, raise lag pressure so
            # subsequent frames can expand toward ``boost_cpu_budget`` for smoother responsiveness.
            if sample > self.interval * self.cpu_budget:
                self._lag_pressure = min(1.0, self._lag_pressure + _LAG_PRESSURE_STEP)
            else:
                decayed = self._lag_pressure * _LAG_PRESSURE_DECAY
                self._lag_pressure = 0.0 if decayed < _LAG_PRESSURE_FLOOR else decayed
            return
        if not self._has_animation_paint:
            self._animation_paint = sample
            self._has_animation_paint = True
        else:
            self._animation_paint = _PAINT_EMA_ALPHA * sample + (1.0 - _PAINT_EMA_ALPHA) * self._animation_paint

    def request_repaint(self, *, urgent: bool = False) -> None:
        """Mark the frame as stale even if no animation is running.

        Args:
            urgent: Direct user interaction (typing, panel resize, scrolling, clicking).
                Urgent repaints still respect ``max_fps`` (:attr:`interval`) so event bursts
                coalesce, but never wait behind an adaptive EMA cooldown left over from an
                earlier heavy frame.
        """
        if not self._dirty:
            self._dirty_since = self.clock()
        self._dirty = True
        if urgent:
            self._urgent = True
        self._notify()

    def animate(self, token: str, *, active: bool = True) -> None:
        """Register or release one animation token.

        Args:
            token: Stable identity for one animation source, e.g.
                ``f"spinner:{id(self)}"``; registering the same token twice is
                harmless because the set collapses duplicates.
            active: ``True`` keeps the frame loop alive for this token, ``False``
                releases it without disturbing any other animation.
        """
        if not token:
            raise ValueError("Animation token cannot be empty")
        if active:
            self._animations.add(token)
            self._notify()
        else:
            self._animations.discard(token)

    def poll(self, *, now: float | None = None) -> bool:
        """Return whether a frame is due, recording it as painted.

        Args:
            now: Overrides the clock; tests use it to pin the frame time.
        """
        if not self._dirty and not self._animations:
            return False
        moment = self.clock() if now is None else now
        requested = self._dirty
        required = self.interval if self._urgent else self._budget_for(requested)
        if moment - self._last_frame < required:
            return False
        if requested and self._dirty_since is not None and moment - self._dirty_since > self.interval * 1.5:
            self._lag_pressure = min(1.0, self._lag_pressure + _LAG_PRESSURE_POLL_STEP)
        self.requested = requested
        self._dirty = False
        self._dirty_since = None
        self._urgent = False
        self._last_frame = moment
        return True

    def delay(self, *, now: float | None = None) -> float | None:
        """Return seconds until the next frame, or None when fully idle.

        Args:
            now: Overrides the clock, matching ``poll``.
        """
        if not self._dirty and not self._animations:
            return None
        moment = self.clock() if now is None else now
        required = self.interval if self._urgent else self._budget_for(self._dirty)
        return max(0.0, required - (moment - self._last_frame))

    def _notify(self) -> None:
        """Wake a sleeping driver, which would otherwise miss a late request."""
        if self.on_request is not None:
            self.on_request()
