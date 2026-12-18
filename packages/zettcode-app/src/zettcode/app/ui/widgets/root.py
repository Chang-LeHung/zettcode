"""The shell's root widget, which drives the activity animation tick."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from zettcode.tui import AnyEvent, Host, VBox, Widget

if TYPE_CHECKING:  # pragma: no cover - the shell imports this module at runtime
    from ..app import ZettCodeApp
    from .pet import PetView


SHORTCUT_INTERVAL = 5.0
ULTRA_BREATHE_INTERVAL = 0.08


class ZettCodeRoot(Widget):
    """Thin root that advances the activity frame while a request runs.

    It holds the controller only to read ``busy`` and advance the transcript's
    frame on every tick; the type is imported under ``TYPE_CHECKING`` so the
    shell can import this module without a cycle. The pet stands on top of the
    body, so it is painted last and is the first thing a click on its cells finds.
    """

    def __init__(self, controller: ZettCodeApp, body: VBox, pet: PetView | None = None) -> None:
        """Keep the controller reachable from the tick hook."""
        super().__init__()
        self.controller = controller
        self.body = body
        self.pet = pet
        self.shortcut_index = 0
        self._shortcut_timer: asyncio.TimerHandle | None = None
        self._breathe_timer: asyncio.TimerHandle | None = None

    def on_mount(self) -> None:
        """Wake the status row periodically without keeping the animation loop running."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # Static renders have no event loop and show the first shortcut.
        self._shortcut_timer = loop.call_later(SHORTCUT_INTERVAL, self._advance_shortcut)
        self.sync_ultra_breathe()

    def on_unmount(self) -> None:
        """Cancel the pending wake when the root leaves the screen."""
        if self._shortcut_timer is not None:
            self._shortcut_timer.cancel()
            self._shortcut_timer = None
        if self._breathe_timer is not None:
            self._breathe_timer.cancel()
            self._breathe_timer = None

    def _should_breathe_ultra(self) -> bool:
        return (
            self.app is not None
            and not self.app.reduced_motion
            and self.controller._active_effort() == "ultra"
            and self.controller._effort_animation is None
            and not self.controller.busy
        )

    def sync_ultra_breathe(self) -> None:
        """Start or stop the gentle resting ``ultra`` breathing timer without holding the 120fps scheduler."""
        if not self._should_breathe_ultra():
            if self._breathe_timer is not None:
                self._breathe_timer.cancel()
                self._breathe_timer = None
            return
        if self._breathe_timer is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._breathe_timer = loop.call_later(ULTRA_BREATHE_INTERVAL, self._breathe_tick)

    def _breathe_tick(self) -> None:
        self._breathe_timer = None
        if not self._should_breathe_ultra():
            return
        if self.app is not None:
            self.app.invalidate()
        self.sync_ultra_breathe()

    def _advance_shortcut(self) -> None:
        self.shortcut_index += 1
        if self.app is not None:
            self.app.invalidate()
        self._shortcut_timer = asyncio.get_running_loop().call_later(SHORTCUT_INTERVAL, self._advance_shortcut)

    @property
    def children(self) -> tuple[Widget, ...]:
        """Expose the body widget the root lays out, and the pet over it."""
        return (self.body,) if self.pet is None else (self.body, self.pet)

    def layout(self, rect) -> None:
        """Give the body the full application rectangle, then let the pet stand in the conversation it left."""
        super().layout(rect)
        self.body.layout(rect)
        if self.pet is not None:
            self.pet.layout(rect)

    def render(self, canvas) -> None:
        """Paint the body into the shared canvas, and the pet over it."""
        self.sync_ultra_breathe()
        self.body.render(canvas)
        if self.pet is not None:
            self.pet.render(canvas)

    def cursor(self):
        """Forward the cursor request to the body."""
        return self.body.cursor()

    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Intercept pending ``Ctrl+X`` chord keystrokes and pointer-leave transitions."""
        if hasattr(self.controller, "_sync_sidebar_pointer_state"):
            self.controller._sync_sidebar_pointer_state(event, host)
        return self.controller._capture_workbench_chord(event)

    def on_tick(self) -> bool:
        """Advance the activity frame while a request is running.

        A flash in the row above the composer asks for the next frame too: it
        expires on the clock rather than on an event, so something has to keep
        painting until it does. The flash and the effort gauge ask by invalidating,
        which the loop sees for itself; what this reports is the animation.

        Returns:
            Whether the activity animation's picture is different from the last one
            drawn. ``False`` for most of the steps of a long wait: they repeat.
        """
        self.controller.settle_flash()
        self.controller.settle_effort_animation()
        changed = False
        if self.controller._sidebar is not None and (self.app is None or not self.app.reduced_motion):
            changed = self.controller._sidebar.advance_spinner()
        if self.controller.busy and (self.app is None or not self.app.reduced_motion):
            return self.controller.transcript.advance_frame() or changed
        return changed
