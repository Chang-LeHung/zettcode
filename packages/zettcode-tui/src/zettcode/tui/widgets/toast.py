"""A transient notice that expires on the application clock."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from time import monotonic

from zettcode.tui import RULE

from ..core.focus import walk
from ..core.geometry import Constraints, Size
from ..core.widget import Widget
from ..render import Canvas, Style, blend, truncate
from ..render.text import display_width

LEVELS = ("info", "success", "warning", "error")


class Toast(Widget):
    """A framed notice that counts down while the application keeps painting.

    Shape::

        +-----------------------+
        | saved to disk         |  <- frame in the level's colour
        +-----------------------+

    The frame carries the level's colour; the message stays in the primary
    foreground so a one-line notice reads as text rather than as a warning.

    Mount schedules a one-shot event-loop timer when using the default wall
    clock so static toasts do not wake a 60 fps loop; ``on_tick`` also checks
    ``expired`` so headless and injected-clock tests dismiss deterministically,
    either by popping the toast's own screen or by calling ``on_expire``.
    """

    def __init__(
        self,
        message: str,
        *,
        level: str = "info",
        duration: float = 3.0,
        clock=monotonic,
        on_expire: Callable[[], None] | None = None,
    ) -> None:
        """Configure the message, the level, the countdown, and the expiry hook.

        Args:
            message: Single line of text; truncated to the toast width.
            level: Colour key, one of ``LEVELS``.
            duration: Seconds the toast stays up, floored at zero.
            clock: Time source for the countdown, injectable for tests.
            on_expire: Called once the countdown ends, instead of the toast
                popping its own screen. The toast then stays mounted until the
                owner removes it.
        """
        super().__init__()
        if level not in LEVELS:
            raise ValueError(f"Unknown toast level: {level!r}")
        self.message = message
        self.level = level
        self.duration = max(0.0, duration)
        self.clock = clock
        self.on_expire = on_expire
        self._token = f"toast:{id(self)}"
        self._deadline = 0.0
        self._timer: asyncio.TimerHandle | None = None
        self._dismissed = False

    @property
    def remaining(self) -> float:
        """Return the seconds left before the toast expires."""
        return max(0.0, self._deadline - self.clock())

    @property
    def expired(self) -> bool:
        """Return whether the countdown has run out."""
        return self.clock() >= self._deadline

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _dismiss(self) -> None:
        if self._dismissed:
            return
        if self.on_expire is not None:
            self._dismissed = True
            self._cancel_timer()
            self.on_expire()
            return
        if self.app is not None and any(widget is self for widget in walk(self.app.screens.top.widget)):
            self._dismissed = True
            self._cancel_timer()
            self.app.pop_screen()

    def _expire_from_timer(self) -> None:
        self._timer = None
        if self.app is None or self._dismissed:
            return
        if not self.expired:
            if self.clock is monotonic:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return
                self._timer = loop.call_later(self.remaining, self._expire_from_timer)
            return
        self._dismiss()
        if self.app is not None:
            self.app.invalidate()

    def on_mount(self) -> None:
        """Start the countdown via a one-shot timer instead of continuous 60fps polling."""
        self._dismissed = False
        self._deadline = self.clock() + self.duration
        self._cancel_timer()
        if self.clock is not monotonic:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            self._timer = loop.call_later(self.duration, self._expire_from_timer)

    def on_unmount(self) -> None:
        """Cancel any pending dismissal timer when the toast is removed."""
        self._cancel_timer()
        if self.app is not None:
            self.app.scheduler.animate(self._token, active=False)

    def on_tick(self) -> bool:
        """Dismiss once the countdown reaches zero, returning ``False`` while still waiting."""
        if not self.expired:
            return False
        self._dismiss()
        return True

    def measure(self, constraints: Constraints) -> Size:
        """Ask for the frame plus icon and one row of message."""
        return constraints.constrain(Size(display_width(self.message) + 6, 3))

    def render(self, canvas: Canvas) -> None:
        """Paint the frame and the message in the level's colour."""
        if self.rect.empty:
            return
        theme = self.theme
        # Fill with the raised surface so the toast floats crisply above the shell.
        bg = theme.surface
        canvas.fill(
            self.rect.x,
            self.rect.y,
            self.rect.width,
            self.rect.height,
            Style(background=bg),
            " ",
        )
        if self.rect.width < canvas.width or self.rect.height < canvas.height:
            canvas.draw_shadow(
                self.rect.x,
                self.rect.y,
                self.rect.width,
                self.rect.height,
                page_bg=theme.page_bg,
                amount=0.30 if theme.is_dark else 0.14,
            )
        color = {
            "info": theme.accent,
            "success": theme.accent_bright,
            "warning": theme.warning,
            "error": theme.error,
        }[self.level]
        icon = {
            "info": "\u25c8",
            "success": "\u2713",
            "warning": "\u26a0",
            "error": "\u00d7",
        }[self.level]
        frame = Style(foreground=blend(theme.border, color, 0.45), background=bg)
        width = self.rect.width
        if width < 4 or self.rect.height < 2:
            canvas.draw_text(
                self.rect.x,
                self.rect.y,
                truncate(self.message, width),
                Style(foreground=color, background=bg),
                max_width=width,
            )
            return
        rule = RULE * max(0, width - 2)
        canvas.draw_text(self.rect.x, self.rect.y, f"\u256d{rule}\u256e", frame, max_width=width)
        canvas.draw_text(self.rect.x, self.rect.y + 1, "\u2502", frame, max_width=1)
        msg_w = display_width(self.message)
        show_icon = width >= 7 and (msg_w + 6 <= width or (width >= 10 and msg_w + 4 > width))
        if show_icon:
            canvas.draw_text(
                self.rect.x + 2,
                self.rect.y + 1,
                icon,
                Style(foreground=color, background=bg, bold=True),
                max_width=1,
            )
            canvas.draw_text(
                self.rect.x + 4,
                self.rect.y + 1,
                truncate(self.message, max(0, width - 6)),
                Style(foreground=theme.text, background=bg),
                max_width=max(0, width - 6),
            )
        else:
            canvas.draw_text(
                self.rect.x + 2,
                self.rect.y + 1,
                truncate(self.message, max(0, width - 4)),
                Style(foreground=theme.text, background=bg),
                max_width=max(0, width - 4),
            )
        canvas.draw_text(self.rect.x + width - 1, self.rect.y + 1, "\u2502", frame, max_width=1)
        if self.rect.height > 2:
            canvas.draw_text(self.rect.x, self.rect.y + 2, f"\u2570{rule}\u256f", frame, max_width=width)
