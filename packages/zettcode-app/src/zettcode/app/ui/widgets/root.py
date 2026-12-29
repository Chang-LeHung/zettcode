"""The shell's root widget, which drives the activity animation tick."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING

from zettcode.tui import AnyEvent, HBox, Host, Overlay, Padding, Rect, TuiApp, VBox, Widget

if TYPE_CHECKING:  # pragma: no cover - the shell imports this module at runtime
    from ..app import ZettCodeApp
    from .pet import PetView


SHORTCUT_INTERVAL = 5.0

#: Prefix of the frame-loop token the resting ``ultra`` label's breathing holds while it is on screen, and
#: releases when the label is not breathing. It shares the scheduler's frame cadence with every other
#: animation so the breath is as smooth as the header's gauge and never queues a second, out-of-phase
#: repaint. Each root instance carries its own token so a new tree mounted before the old one unmounts
#: (``TuiApp.set_root``) cannot have the old root's release cancel the new root's breath.
ULTRA_BREATHE_TOKEN = "ultra-breathe"


class ZettCodeRoot(Widget):
    """Thin root that advances the activity frame while a request runs.

    It holds the controller only to read ``busy`` and advance the transcript's
    frame on every tick; the type is imported under ``TYPE_CHECKING`` so the
    shell can import this module without a cycle. The pet stands on top of the
    body, so it is painted last and is the first thing a click on its cells finds.
    """

    def __init__(
        self,
        controller: ZettCodeApp,
        body: VBox,
        pet: PetView | None = None,
        *,
        overlays: Sequence[Widget] = (),
        composer_slots: Sequence[Widget] = (),
    ) -> None:
        """Keep the controller reachable from the tick hook and mount floating overlays above ``body``."""
        super().__init__()
        self.controller = controller
        self.body = body
        self.pet = pet
        mounted: list[Widget] = []
        if pet is not None:
            mounted.append(pet)
        for overlay in overlays:
            if overlay not in mounted:
                mounted.append(overlay)
        self.overlays: tuple[Widget, ...] = tuple(mounted)
        self.composer_slots: tuple[Widget, ...] = tuple(composer_slots)
        self.shortcut_index = 0
        self._shortcut_timer: asyncio.TimerHandle | None = None
        self._breathe_token = f"{ULTRA_BREATHE_TOKEN}:{id(self)}"
        self._breathing = False

    def on_mount(self) -> None:
        """Wake the status row periodically without keeping the animation loop running."""
        self.sync_ultra_breathe()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # Static renders have no event loop and show the first shortcut.
        self._shortcut_timer = loop.call_later(SHORTCUT_INTERVAL, self._advance_shortcut)

    def on_unmount(self) -> None:
        """Cancel the pending wake when the root leaves the screen."""
        if self._shortcut_timer is not None:
            self._shortcut_timer.cancel()
            self._shortcut_timer = None
        self._breathing = False
        if self.app is not None:
            self.app.scheduler.animate(self._breathe_token, active=False)

    #: Layout containers that paint only their children and nothing of their own rectangle.
    _TRANSPARENT_CONTAINERS = (Overlay, VBox, HBox, Padding)

    def _layer_covers(self, widget: Widget, rect: Rect) -> bool:
        """Return whether ``widget`` paints over ``rect``.

        An :class:`Overlay`, :class:`VBox`, :class:`HBox` or :class:`Padding` paints only its children, so
        its own full-screen rectangle must not count as covering — that is how a bottom panel or a page
        whose content is inset below the header leaves the header row visible. A page draws its own
        rectangle (``ListPage`` fills it even though its list sits inset), so any other widget whose
        rectangle intersects ``rect`` counts.
        """
        if isinstance(widget, self._TRANSPARENT_CONTAINERS):
            return any(self._layer_covers(child, rect) for child in widget.children)
        return not widget.rect.empty and not widget.rect.intersection(rect).empty

    def _header_visible(self, app: TuiApp) -> bool:
        """Return whether no screen above the main one paints over the shell's header row.

        Bottom-panel pages (``bottom_panel`` overlays anchored at the bottom) leave the header in view, while
        a full-screen page paints over it; the layers above the base screen decide which, so the breath
        pauses only when the label it animates is actually covered.
        """
        layers = list(app.screens)
        base = app.screens.base
        if base not in layers:
            return False
        header = self.controller.header.rect
        return not any(self._layer_covers(layer.widget, header) for layer in layers[layers.index(base) + 1 :])

    def _should_breathe_ultra(self) -> bool:
        app = self.app
        if app is None:
            return False
        return (
            not app.reduced_motion
            and app.window_focused
            and self.controller._active_effort() == "ultra"
            and self.controller._effort_animation is None
            and not self.controller.busy
            and self._header_visible(app)
            and self.controller._rests_on_ultra()
        )

    def sync_ultra_breathe(self) -> bool:
        """Hold the frame-loop token while the resting ``ultra`` label breathes, and return whether it does.

        The breath is painted on the scheduler's own frame cadence rather than by a timer of its own, so it
        moves as smoothly as the header's other animations and coalesces with them into one frame instead of
        making a second, out-of-phase repaint cadence. It does not hold a token of its own while the label is
        not visible or wanted (reduced motion, an unfocused window, or a screen painting over the header row)
        or while another animation already paints those frames (the switch show, or a running request's
        activity token, under which the resting label still breathes).
        """
        app = self.app
        want = self._should_breathe_ultra()
        if want != self._breathing:
            self._breathing = want
            if not want:
                self._last_ultra_step: int | None = None
            if app is not None:
                app.scheduler.animate(self._breathe_token, active=want)
        return want

    def _advance_shortcut(self) -> None:
        self.shortcut_index += 1
        if self.app is not None:
            self.app.invalidate()
        self._shortcut_timer = asyncio.get_running_loop().call_later(SHORTCUT_INTERVAL, self._advance_shortcut)

    @property
    def children(self) -> tuple[Widget, ...]:
        """Expose the body widget the root lays out, and any floating overlays mounted above it."""
        return (self.body, *self.overlays)

    def layout(self, rect) -> None:
        """Give the body the full application rectangle, then lay out each floating overlay over it."""
        super().layout(rect)
        self.body.layout(rect)
        for overlay in self.overlays:
            overlay.layout(rect)

    def render(self, canvas) -> None:
        """Paint the body into the shared canvas, then each floating overlay over it."""
        self.sync_ultra_breathe()
        self.body.render(canvas)
        for overlay in self.overlays:
            overlay.render(canvas)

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
        changed = self.controller.settle_flash()
        changed = self.controller.settle_effort_animation() or changed
        if hasattr(self.controller, "advance_stream_pacer"):
            changed = self.controller.advance_stream_pacer() or changed
        if self.sync_ultra_breathe():
            now = self.app.clock() if self.app is not None else 0.0
            step = int(now / 0.2)
            if step != getattr(self, "_last_ultra_step", None):
                self._last_ultra_step = step
                changed = True
        if self.controller._sidebar is not None and (self.app is None or not self.app.reduced_motion):
            changed = self.controller._sidebar.advance_spinner() or changed
        if self.controller.busy and (self.app is None or not self.app.reduced_motion):
            return self.controller.transcript.advance_frame() or changed
        return changed
