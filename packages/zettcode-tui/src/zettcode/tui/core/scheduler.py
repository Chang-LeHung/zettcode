"""Frame scheduling that coalesces repaints and caps render CPU usage."""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic

#: Default frame ceiling (frames per second) for both requested repaints and animations.
DEFAULT_MAX_FPS = 60.0

#: Maximum share of one CPU core a requested repaint may consume before it is slowed down.
DEFAULT_CPU_BUDGET = 0.08

#: Maximum share of one CPU core an animation-only frame may consume before it is slowed down.
DEFAULT_ANIMATION_CPU_BUDGET = 0.04

#: Upper bound on the adaptive frame interval (seconds), preventing a single spike
#: from locking the UI below one frame per second.
DEFAULT_MAX_BUDGET = 1.2

#: Smoothing factor for the exponential moving average of paint CPU durations.
_PAINT_EMA_ALPHA = 0.35


class Scheduler:
    """Decide when the application should paint its next frame.

    Both explicit repaint requests and animations share a frame ceiling so rapid
    bursts of streaming tokens coalesce into one frame per interval instead of
    saturating the event loop. When a frame takes longer than expected on a slow
    machine or a huge terminal, :meth:`record_paint` widens the effective interval
    to keep rendering inside the CPU budget for that kind of frame.

    Requested repaints and animation-only frames keep separate paint-time averages
    and CPU budgets: a request has a reader waiting on it and keeps a larger budget,
    while motion alone backs off sooner so a long wait stays cheap.
    """

    def __init__(
        self,
        *,
        max_fps: float = DEFAULT_MAX_FPS,
        cpu_budget: float = DEFAULT_CPU_BUDGET,
        animation_cpu_budget: float = DEFAULT_ANIMATION_CPU_BUDGET,
        max_budget: float = DEFAULT_MAX_BUDGET,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        """Configure the frame budget and the clock used to time frames.

        Args:
            max_fps: Ceiling for frames per second; must be positive.
            cpu_budget: Fraction of one core reserved for requested repaints, in ``(0, 1]``.
            animation_cpu_budget: Fraction of one core reserved for animation-only frames, in ``(0, 1]``.
            max_budget: Hard ceiling in seconds on the adaptive frame interval.
            clock: Monotonic time source, injectable so tests can step time.
        """
        if max_fps <= 0:
            raise ValueError("max_fps must be positive")
        if not 0 < cpu_budget <= 1.0:
            raise ValueError("cpu_budget must be in (0, 1]")
        if not 0 < animation_cpu_budget <= 1.0:
            raise ValueError("animation_cpu_budget must be in (0, 1]")
        if max_budget <= 0:
            raise ValueError("max_budget must be positive")
        self.max_fps = max_fps
        self.interval = 1.0 / max_fps
        self.cpu_budget = cpu_budget
        self.animation_cpu_budget = animation_cpu_budget
        self.max_budget = max(max_budget, self.interval)
        self.clock = clock
        self.on_request: Callable[[], None] | None = None
        self._last_frame = float("-inf")
        self._smoothed_paint = 0.0
        self._has_paint_sample = False
        self._animation_paint = 0.0
        self._has_animation_paint = False
        self._dirty = True
        #: Whether the pending repaint was triggered by direct user input and should bypass
        #: the adaptive CPU cooldown (still bounded by ``max_fps``) so interaction stays snappy.
        self._urgent = False
        #: Whether the frame the last :meth:`poll` returned was asked for, as opposed to
        #: falling due on an animation's interval alone.
        self.requested = True
        self._animations: set[str] = set()

    @property
    def budget(self) -> float:
        """Return the adaptive interval for the kind of frame the last :meth:`poll` returned."""
        return self._budget_for(self.requested)

    def _budget_for(self, requested: bool) -> float:
        """Return the minimum seconds between frames for a requested or animation-only frame."""
        if requested:
            if not self._has_paint_sample:
                return self.interval
            adaptive = self._smoothed_paint / self.cpu_budget
        else:
            if not self._has_animation_paint:
                return self.interval
            adaptive = self._animation_paint / self.animation_cpu_budget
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
        self.requested = requested
        self._dirty = False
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
