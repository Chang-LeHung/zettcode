"""The application runtime: screens, focus, routing, layout, and painting."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from time import monotonic

from ..icons import NERD_ICONS, IconSet, use_icons
from ..render import Canvas, ColorDepth, Style
from .events import AnyEvent, FocusEvent, MouseAction, MouseEvent, ResizeEvent
from .focus import FocusManager, walk
from .geometry import Point, Rect
from .host import Host
from .keymap import CommandRegistry, Keymap
from .scheduler import (
    DEFAULT_ANIMATION_CPU_BUDGET,
    DEFAULT_CPU_BUDGET,
    DEFAULT_MAX_FPS,
    Scheduler,
)
from .screen import Screen, ScreenStack
from .theme import DARK, Theme
from .widget import Widget

#: Seconds a caller waits for its next frame before treating the frame as missed.
#: A runner normally paints in milliseconds; the bound is insurance against a
#: future paint path that forgets to report one, which would wedge a command.
FRAME_WAIT = 5.0


def _unique_refcount() -> int:
    """Return ``sys.getrefcount`` of a uniquely owned local object on this interpreter.

    CPython 3.10–3.13 reports 2 (local + argument); CPython 3.14+ with borrowed stack
    references may report 1. Measuring once keeps double-buffer ownership checks exact
    across all supported Python versions.
    """
    probe = object()
    return sys.getrefcount(probe)


_UNIQUE_REFCOUNT = _unique_refcount()


class TuiApp(Host):
    """Own one widget tree and everything that drives it.

    It is the only :class:`~zettcode.tui.core.host.Host`, so widgets
    reach the outside world only through it. It never touches a terminal:
    callers hand it a size and paint the returned canvas, which is what lets
    the same tree run under a real TTY or a headless test.
    """

    def __init__(
        self,
        root: Widget,
        *,
        width: int = 80,
        height: int = 24,
        theme: Theme | None = None,
        title: str | Callable[[], str] = "",
        auto_theme: bool = False,
        clock: Callable[[], float] = monotonic,
        max_fps: float = DEFAULT_MAX_FPS,
        cpu_budget: float = DEFAULT_CPU_BUDGET,
        boost_cpu_budget: float | None = None,
        animation_cpu_budget: float = DEFAULT_ANIMATION_CPU_BUDGET,
        keymap: Keymap | None = None,
        commands: CommandRegistry | None = None,
        on_copy: Callable[[str], None] | None = None,
        reduced_motion: bool = False,
        icons: IconSet | None = None,
        color_depth: ColorDepth | None = None,
    ) -> None:
        """Build an app around ``root`` at the given size, theme, and frame budget.

        Args:
            root: Widget at the base of the tree; it is wrapped in a ``"main"``
                screen, so callers never build that layer themselves.
            width: Initial width in cells, floored at 1; a real terminal
                overwrites it through ``resize``.
            height: Initial height in cells, floored at 1.
            theme: Active palette; defaults to ``DARK``.
            title: Text the terminal shows in its window or tab name; a callable
                is read once per frame, so a title that changes with the session
                needs no extra plumbing
            auto_theme: Let the runner replace the palette with the one the
                terminal's own background asks for, once it can ask
            clock: Time source shared with the scheduler and the widgets.
            max_fps: Ceiling for animation frames, enforced by the scheduler.
            keymap: Bindings to use; a fresh empty one is created when omitted.
            commands: Commands the bindings may name; same default as ``keymap``.
            on_copy: Sink that mirrors copied text to the system clipboard.
            reduced_motion: Suppress decorative animation for the whole tree.
            icons: Icon set widgets and presenters draw with; defaults to ``NERD_ICONS``.
            color_depth: Effective terminal colour depth attached by ``TerminalRunner``,
                or ``None`` when running headlessly.
        """
        self.root = root
        self.width = max(1, width)
        self.height = max(1, height)
        self._theme = theme or DARK
        self._icons = icons or NERD_ICONS
        self.title = title
        self.auto_theme = auto_theme
        self.clock = clock
        self.max_fps = max_fps
        self.keymap = keymap or Keymap()
        self.commands = commands or CommandRegistry()
        self.focus_manager = FocusManager()
        self.scheduler = Scheduler(
            max_fps=max_fps,
            cpu_budget=cpu_budget,
            boost_cpu_budget=boost_cpu_budget,
            animation_cpu_budget=animation_cpu_budget,
            clock=clock,
        )
        self._main = Screen(root, name="main")
        self.screens = ScreenStack(self._main)
        self.clipboard = ""
        self.refreshed = False
        self.running = True
        self.reduced_motion = reduced_motion
        #: Effective terminal colour depth attached by :class:`~zettcode.tui.TerminalRunner`, or ``None`` when headless.
        self.color_depth: ColorDepth | None = color_depth
        #: Optional hook notified when active terminal probing upgrades ``color_depth``.
        self.on_color_depth_upgrade: Callable[[ColorDepth], None] | None = None
        #: Whether the terminal window holds focus (DECSET 1004 reports it). The
        #: cursor is hidden while it is false, so leaving the window darkens it.
        self.window_focused = True
        self._on_copy = on_copy
        self._on_control: Callable[[str], None] | None = None
        self._pointer_shape: str | None = None
        self._hover_tracking: bool = False
        self._mouse_capture: Widget | None = None
        self._frame: Canvas | None = None
        #: Double-buffered render canvases reused across frames when size matches and no external
        #: caller or renderer still holds the inactive buffer.
        self._back_buffers: list[Canvas | None] = [None, None]
        self._back_index = 0
        #: Counter of render passes started so far, and whether one is in progress. Components
        #: that cache per-frame values key them on the epoch and only hit inside this window.
        self._render_epoch = 0
        self._rendering = False
        self._select_anchor: tuple[int, int] | None = None
        self._select_head: tuple[int, int] | None = None
        self._layout_dirty = True
        self._mounted = False
        #: Whether a runner is painting this app. A headless tree has no frame to
        #: wait for, so a caller that wants one is not left waiting forever.
        self._painting = False
        #: Callers waiting for the next frame to reach the terminal. The runner
        #: resolves them after it writes the frame, not when it starts drawing it.
        self._frame_waiters: list[asyncio.Future[None]] = []
        self._presentation_end: list[Callable[[], None]] = []
        #: Watchers of every event that arrives, before any widget sees it. A resize or a focus report has no widget
        #: target of its own, so this is where an application learns about it.
        self._listeners: list[Callable[[AnyEvent], None]] = []
        self._tickable: list[Widget] | None = None

    def _invalidate_tickables(self) -> None:
        """Drop the cached tickable-widget list after any tree topology change."""
        self._tickable = None

    def configure_scheduler(
        self,
        *,
        max_fps: float | None = None,
        cpu_budget: float | None = None,
        boost_cpu_budget: float | None = None,
        animation_cpu_budget: float | None = None,
    ) -> None:
        """Update the scheduler's frame ceiling and CPU budget settings live."""
        self.scheduler.configure(
            max_fps=max_fps,
            cpu_budget=cpu_budget,
            boost_cpu_budget=boost_cpu_budget,
            animation_cpu_budget=animation_cpu_budget,
        )
        self.max_fps = self.scheduler.max_fps

    @property
    def theme(self) -> Theme:
        """Return the palette every widget reads while painting."""
        return self._theme

    @theme.setter
    def theme(self, value: Theme) -> None:
        """Adopt a new palette, forcing the next frame to repaint from scratch.

        Widgets read ``theme`` at paint time, but their caches and the
        differential renderer may still hold the previous colours; dropping the
        previous frame is what guarantees a switch cannot leave half the screen
        in the old palette.
        """
        if value == self._theme:
            return
        self._theme = value
        self.refreshed = True
        self.scheduler.request_repaint()

    @property
    def icons(self) -> IconSet:
        """Return the icon set every widget and presenter reads while painting."""
        return self._icons

    @icons.setter
    def icons(self, value: IconSet) -> None:
        """Adopt a new icon set, forcing the next frame to repaint from scratch."""
        if value == self._icons:
            return
        self._icons = value
        self.refreshed = True
        self.scheduler.request_repaint()

    @property
    def render_epoch(self) -> int:
        """Return the number of render passes started so far."""
        return self._render_epoch

    @property
    def rendering(self) -> bool:
        """Return whether :meth:`render` is currently painting the tree."""
        return self._rendering

    # -- lifecycle ----------------------------------------------------------
    def mount(self) -> None:
        """Attach every screen and give each widget a reference back to the app."""
        if self._mounted:
            return
        for screen in self.screens:
            screen.widget.app = self
            screen.widget.mount()
        self._mounted = True
        self._tickable = None
        if self.focus_manager.focused is None:
            candidates = self.focus_manager.focusables(self.screens.top.widget)
            if candidates:
                self.focus_manager.focus(candidates[0])
        self.request_layout()

    def close(self) -> None:
        """Detach every screen, running the unmount hooks once."""
        if not self._mounted:
            return
        self._end_presentation()
        for screen in self.screens:
            screen.widget.unmount()
        self._mounted = False
        self._tickable = None

    def set_root(self, root: Widget) -> None:
        """Replace the base widget, mounting the new tree where the old one stood.

        A shell can put something cheap up first — the composer, while the
        application's own modules are still loading — and then hand this running
        app the real tree. Focus moves into the new tree and every cell is
        repainted, so a swap cannot leave a mixture of the two on screen.

        Args:
            root: Widget to install as the base of the ``"main"`` screen.
        """
        previous = self._main.widget
        self.root = root
        self._main.widget = root
        self._tickable = None
        if not self._mounted:
            return
        root.app = self
        root.mount()
        if previous is not None:
            previous.unmount()
        candidates = self.focus_manager.focusables(root)
        self.focus_manager.focus(candidates[0] if candidates else None)
        self.refresh()

    # -- Host ---------------------------------------------------------------
    def focus(self, widget: Widget | None) -> None:
        """Move focus and repaint, running the blur and focus hooks.

        Args:
            widget: New focus target, or ``None`` to clear focus.
        """
        self.focus_manager.focus(widget)
        self.invalidate()

    def focused_widget(self) -> Widget | None:
        """Return the widget that receives keyboard input, if any."""
        return self.focus_manager.focused

    def add_listener(self, listener: Callable[[AnyEvent], None]) -> Callable[[AnyEvent], None]:
        """Call ``listener`` with every event that arrives, before routing.

        The listener cannot consume an event; it observes. It is how an application hears about a ``FocusEvent`` or a
        ``ResizeEvent``, which are about the window and not about the widget under the pointer.
        """
        self._listeners.append(listener)
        return listener

    def invalidate(self) -> None:
        """Request a repaint on the next frame."""
        self.scheduler.request_repaint()

    @property
    def presenting(self) -> bool:
        """Whether a live runner is painting the mounted UI."""
        return self.running and self._mounted and self._painting

    def begin_painting(self) -> None:
        """Mark the app as driven by a runner that will report painted frames.

        A headless tree, and the boot tree before its runner starts, has nothing
        painting it: :meth:`wait_for_frame` returns after one scheduling turn
        instead of waiting for a frame that cannot come.
        """
        self._painting = True

    def on_presentation_end(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a one-shot callback before the current interactive presentation closes."""
        self._presentation_end.append(callback)

        def detach() -> None:
            if callback in self._presentation_end:
                self._presentation_end.remove(callback)

        return detach

    def _end_presentation(self) -> None:
        callbacks, self._presentation_end = self._presentation_end, []
        for callback in callbacks:
            callback()

    def end_painting(self) -> None:
        """Stop waiting for a runner and release callers that were waiting on one."""
        self._end_presentation()
        self._painting = False
        waiters, self._frame_waiters = self._frame_waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    def frame_painted(self) -> None:
        """Release everyone waiting for the frame the runner has just written."""
        waiters, self._frame_waiters = self._frame_waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def wait_for_frame(self) -> None:
        """Wait until the next frame has reached the terminal.

        A command that is about to do work with no ``await`` in it asks for this
        first: the row saying what it is doing is in the model, and this gives
        the runner the turn it needs to draw that row before the work starts.
        The repaint request here is required, not a nudge: changing the
        transcript bumps its version but does not invalidate the app itself.
        With no runner painting the tree there is no frame to wait for, so one
        scheduling turn is the whole wait. A frame that never arrives is a
        missed frame, not a reason to leave a command wedged with its spinner up.
        """
        if not self._painting or not self.running:
            await asyncio.sleep(0)
            return
        waiter = asyncio.get_running_loop().create_future()
        self._frame_waiters.append(waiter)
        self.scheduler.request_repaint()
        try:
            await asyncio.wait_for(waiter, FRAME_WAIT)
        except asyncio.TimeoutError:
            pass
        finally:
            if waiter in self._frame_waiters:
                self._frame_waiters.remove(waiter)

    def request_layout(self) -> None:
        """Mark the geometry stale so the next paint measures the tree again."""
        self._layout_dirty = True
        self._tickable = None
        self.scheduler.request_repaint()

    @property
    def layout_pending(self) -> bool:
        """Return whether the next frame must re-measure the widget tree."""
        return self._layout_dirty

    @property
    def waiting_for_frame(self) -> bool:
        """Return whether a caller is waiting for the next frame to be written."""
        return bool(self._frame_waiters)

    def copy(self, text: str) -> None:
        """Store text on the clipboard and mirror it to the copy handler.

        Args:
            text: Text to copy; an empty string is ignored so a stray copy never
                wipes the clipboard.
        """
        if not text:
            return
        self.clipboard = text
        if self._on_copy is not None:
            self._on_copy(text)

    def set_copy_handler(self, handler: Callable[[str], None] | None) -> None:
        """Add a sink for copied text, keeping the sinks already installed."""
        if handler is None or self._on_copy is None or self._on_copy is handler:
            self._on_copy = handler
            return
        # Handlers chain in the order they were installed: the runner installs the
        # one that reaches the system clipboard, and a shell that wants to say what
        # was copied installs its own — neither has to know about the other, and
        # whichever installs last does not take the clipboard away from the first.
        previous = self._on_copy

        def chained(text: str) -> None:
            previous(text)
            handler(text)

        self._on_copy = chained

    def set_control_handler(self, handler: Callable[[str], None] | None) -> None:
        """Install the terminal control sequence sink (e.g. OSC 22 pointer shape, DECSET 1003)."""
        self._on_control = handler

    def set_pointer_shape(self, shape: str | None) -> None:
        """Request a pointer shape (OSC 22) when running inside a mouse-capable terminal."""
        normalized = shape or None
        if normalized == self._pointer_shape:
            return
        self._pointer_shape = normalized
        if self._on_control is not None:
            self._on_control(f"\x1b]22;{normalized or ''}\x1b\\")

    def set_hover_tracking(self, enabled: bool) -> None:
        """Enable or disable any-event pointer tracking (DECSET 1003) on demand."""
        if enabled == self._hover_tracking:
            return
        self._hover_tracking = enabled
        if self._on_control is not None:
            self._on_control("\x1b[?1003h" if enabled else "\x1b[?1003l\x1b[?1002h")

    def refresh(self) -> None:
        """Repaint from scratch, discarding the renderer's previous frame."""
        self.refreshed = True
        self.request_layout()

    def exit(self) -> None:
        """Ask the terminal loop to stop after the current frame."""
        self._end_presentation()
        self.running = False
        self.invalidate()

    # -- screens ------------------------------------------------------------
    def push_screen(self, screen: Screen) -> Screen:
        """Stack a layer on top and move focus into it.

        Args:
            screen: Layer to stack; when it holds no focusable widget the layer
                below keeps the keyboard focus.
        """
        if screen.interactive:
            routable = self._routable()
            if routable:
                routable[0].remembered_focus = self.focus_manager.focused
        self.screens.push(screen)
        self._tickable = None
        if self._mounted:
            screen.widget.app = self
            screen.widget.mount()
        if screen.interactive:
            candidates = self.focus_manager.focusables(screen.widget)
            if candidates:
                # A screen without focusable widgets (a toast, a hint) must not steal
                # focus from whatever the user was already typing into.
                self.focus_manager.focus(candidates[0])
        self.request_layout()
        return screen

    def pop_screen(self) -> Screen | None:
        """Remove the topmost layer and restore the focus it covered."""
        screen = self.screens.pop()
        if screen is None:
            return None
        self._tickable = None
        if self._mounted:
            screen.widget.unmount()
        focused = self.focus_manager.focused
        if screen.interactive or (focused is not None and _holds(screen.widget, focused)):
            routable = self._routable()
            if routable:
                restored = routable[0]
                self.focus_manager.focus(restored.remembered_focus or self.focus_manager.first(restored.widget))
        self.request_layout()
        return screen

    def remove_screen(self, screen: Screen) -> bool:
        """Remove a specific non-base screen (e.g. an expired toast buried under a modal)."""
        routable_before = self._routable()
        was_active = bool(routable_before) and routable_before[0] is screen
        if not self.screens.remove(screen):
            return False
        self._tickable = None
        if self._mounted:
            screen.widget.unmount()
        focused = self.focus_manager.focused
        if was_active or (focused is not None and _holds(screen.widget, focused)):
            routable = self._routable()
            if routable:
                restored = routable[0]
                self.focus_manager.focus(restored.remembered_focus or self.focus_manager.first(restored.widget))
        self.request_layout()
        return True

    def focus_next(self, direction: int = 1) -> Widget | None:
        """Move focus to the next or previous Tab stop in the active interactive scope.

        Args:
            direction: Positive moves forward, negative moves backward; the
                scope is the topmost interactive screen, so a paint-only toast
                never blocks Tab traversal while a modal layer still traps it.
        """
        routable = self._routable()
        if not routable:
            return None
        scope = routable[0].widget
        widget = self.focus_manager.move(scope, direction)
        self.invalidate()
        return widget

    # -- geometry -----------------------------------------------------------
    def resize(self, width: int, height: int) -> None:
        """Adopt a new terminal size and re-measure the tree.

        Args:
            width: New width in cells, floored at 1.
            height: New height in cells, floored at 1.
        """
        self.width = max(1, width)
        self.height = max(1, height)
        self.request_layout()

    def layout(self) -> None:
        """Assign rectangles for every screen at the current size."""
        self._ensure_mounted()
        rect = Rect(0, 0, self.width, self.height)
        # Measuring is where a widget asks a presenter for its rows, so the icon set has to be the app's here as
        # much as it is while painting: a row built during layout and cached would otherwise keep the default.
        with use_icons(self._icons):
            for screen in self.screens:
                screen.widget.layout(rect)
        self._layout_dirty = False

    def _visible_screens(self) -> tuple[Screen, ...]:
        """Return screens from the topmost full-viewport opaque screen upward.

        When a full-screen page (``ContextPage``, ``HubPage``, ``UsagePage``, etc.)
        fills the entire canvas with an opaque surface, painting layers completely
        hidden behind it is pure wasted work.
        """
        screens = tuple(self.screens)
        for index in range(len(screens) - 1, -1, -1):
            screen = screens[index]
            widget = screen.widget
            if (screen.opaque or getattr(widget, "opaque", False)) and (
                widget.rect.x <= 0
                and widget.rect.y <= 0
                and widget.rect.width >= self.width
                and widget.rect.height >= self.height
            ):
                return screens[index:]
        return screens

    def render(self) -> Canvas:
        """Paint every screen in order into one fresh canvas.

        The canvas starts filled with the palette's page colour when it names
        one, because a light palette has to paint its own page: the terminal's
        background is somebody else's dark. A palette with no page colour —
        the dark one — leaves those cells to the terminal, so only the widgets
        that draw a surface of their own change what is underneath.

        The pass number is bumped and the rendering flag raised before anything
        is measured or painted, and the flag is cleared in a ``finally`` so an
        exception from a widget still leaves the tree outside a render.
        """
        self._render_epoch += 1
        self._rendering = True
        try:
            if self._layout_dirty:
                self.layout()
            canvas = self._acquire_canvas()
            with use_icons(self._icons):
                for screen in self._visible_screens():
                    screen.widget.render(canvas)
            if len(self.screens) > 1 and any(
                screen.interactive for screen in self.screens if screen is not self.screens.base
            ):
                # Never let native terminal graphics bleed over an open modal/panel screen.
                canvas.clear_images()
            self._frame = canvas
            self._paint_selection(canvas)
            return canvas
        finally:
            self._rendering = False

    def _acquire_canvas(self) -> Canvas:
        """Return a cleared canvas for this frame, reusing the inactive back buffer when safe."""
        idx = self._back_index
        self._back_index = 1 - idx
        candidate = self._back_buffers[idx]
        self._back_buffers[idx] = None
        if (
            candidate is not None
            and candidate is not self._frame
            and candidate.width == self.width
            and candidate.height == self.height
            and sys.getrefcount(candidate) == _UNIQUE_REFCOUNT
        ):
            canvas = candidate
            if self.theme.background is not None:
                canvas.clear(Style(background=self.theme.background))
            else:
                canvas.clear()
        else:
            canvas = Canvas(self.width, self.height)
            if self.theme.background is not None:
                canvas.fill(0, 0, self.width, self.height, Style(background=self.theme.background))
        self._back_buffers[idx] = canvas
        return canvas

    def _paint_selection(self, canvas: Canvas) -> None:
        """Mark the cells a screen selection covers, leaving their glyphs alone."""
        if self._select_anchor is None or self._select_head is None:
            return
        (first_x, first_y), (last_x, last_y) = sorted((self._select_anchor, self._select_head))
        for y in range(first_y, last_y + 1):
            left = first_x if y == first_y else 0
            right = last_x if y == last_y else canvas.width
            if right > left:
                canvas.invert_range(left, y, right - left)

    def cursor(self) -> Point | None:
        """Return the cursor the focused widget wants, if any; none while the window is unfocused."""
        if not self.window_focused:
            return None
        focused = self.focus_manager.focused
        if focused is not None:
            return focused.cursor()
        return self.screens.top.widget.cursor()

    def tick(self) -> bool:
        """Give every mounted widget a chance to react to the clock.

        Returns:
            Whether any widget may have changed what is on screen. Every widget is asked,
            whatever the first one said: each reacts to the clock whether or not another did.
        """
        changed = False
        tickable = self._tickable
        if tickable is None:
            default_tick = Widget.on_tick
            tickable = [
                widget
                for screen in self.screens
                for widget in walk(screen.widget)
                if type(widget).on_tick is not default_tick or "on_tick" in widget.__dict__
            ]
            self._tickable = tickable
        with use_icons(self._icons):
            for widget in tuple(tickable):
                if widget.on_tick() is not False:
                    changed = True
        return changed

    # -- input --------------------------------------------------------------
    def dispatch(self, event: AnyEvent) -> bool:
        """Route one event through capture, keymap, target, and bubble phases.

        Args:
            event: Input to route; a resize is applied directly instead of being
                delivered to the tree.

        Returns:
            Whether some widget or binding consumed the event.
        """
        # A handler may measure or rebuild rows (a click hit-tests the transcript), so it reads the app's icons too.
        with use_icons(self._icons):
            return self._dispatch(event)

    def _dispatch(self, event: AnyEvent) -> bool:
        """Route one event to the widgets, with the app's icon set already bound."""
        if self._layout_dirty:
            self.layout()
        for listener in self._listeners:
            try:
                listener(event)
            except Exception:  # a watcher is not allowed to take the input path down with it
                continue
        if isinstance(event, ResizeEvent):
            self.resize(event.width or self.width, event.height or self.height)
            return True
        if isinstance(event, FocusEvent):
            if event.focused != self.window_focused:
                self.window_focused = event.focused
                self.invalidate()
            return False

        # A global binding wins over every widget: it is how a key such as quit leaves from any focus.
        if self._run_binding(event, "global"):
            return True

        target = self._target(event)
        if target is None:
            return False
        path = self._path(target)

        if isinstance(event, MouseEvent):
            self._track_mouse(event, target)
            self._track_selection(event, path)

        for widget in path:
            if widget.capture_event(event, self):
                self.invalidate()
                return True

        if self._run_binding(event, "capture"):
            return True

        if target.handle(event, self):
            self.invalidate()
            return True

        if self._run_binding(event, "bubble"):
            return True

        for widget in reversed(path[:-1]):
            if widget.bubble_event(event, self):
                self.invalidate()
                return True
        return False

    def _track_mouse(self, event: MouseEvent, target: Widget) -> None:
        """Keep a drag with the widget that started it, until the button is up.

        A pointer that leaves the widget mid-drag — over the composer, past the
        edge of a list — would otherwise hand every later movement, and the
        release, to whatever is under it: the drag stops extending and the copy
        that happens on release never runs. The press names the owner and the
        release ends it.
        """
        if event.action is MouseAction.DOWN:
            self._mouse_capture = target
        elif event.action is MouseAction.UP or (event.action is MouseAction.MOVE and event.button == 3):
            self._mouse_capture = None

    def _track_selection(self, event: MouseEvent, path: list[Widget]) -> None:
        """Select the painted frame when a drag starts on text no widget owns.

        Panels, the header, and the status line draw text without modelling it,
        so the frame is the source: the drag marks cells, and the characters
        they hold are copied on release. A widget that selects its own text —
        the transcript — keeps the drag and this stays out of the way.
        """
        if event.action is MouseAction.DOWN and event.button == 0:
            if any(widget.selects_text for widget in path):
                self._select_anchor = None
                self._select_head = None
            else:
                self._select_anchor = (event.x, event.y)
                self._select_head = (event.x, event.y)
        elif (
            event.action is MouseAction.MOVE
            and self._select_anchor is not None
            and self._mouse_capture is not None
            and event.button == 0
        ):
            clamped = self._clamp_to_screen(event.x, event.y)
            if clamped != self._select_head:
                self._select_head = clamped
                # The mark has to follow the pointer; nothing else will ask for a
                # frame while the button is held.
                self.invalidate()
        elif event.action is MouseAction.UP and event.button == 0 and self._select_anchor is not None:
            selected = self.screen_selection_text()
            if selected:
                self.copy(selected)
                # The mark stays, the way a terminal keeps its selection: it is
                # the only sign of what was just copied, and Ctrl-C clears it.
                self.invalidate()

    def _clamp_to_screen(self, x: int, y: int) -> tuple[int, int]:
        """Return one cell of the frame, however far outside the pointer went."""
        return min(max(0, x), self.width - 1), min(max(0, y), self.height - 1)

    def screen_selection_text(self) -> str:
        """Return the frame text the current drag covers, or an empty string."""
        frame = self._frame
        if frame is None or self._select_anchor is None or self._select_head is None:
            return ""
        (first_x, first_y), (last_x, last_y) = sorted((self._select_anchor, self._select_head))
        rows: list[str] = []
        height = frame.height
        if height == 0 or last_y >= height:
            return ""
        # The decoder clamps to the screen; these two keep a hand-built event
        # from naming a row above the frame.
        first_y = max(0, first_y)
        if first_y > last_y:
            return ""
        for y in range(first_y, last_y + 1):
            left = first_x if y == first_y else 0
            # The head cell is the one under the pointer, and a selection names
            # the text it was dragged over, so the row ends before it.
            right = last_x if y == last_y else frame.width
            rows.append(_frame_row(frame, y, left, right).rstrip())
        while rows and not rows[0]:
            rows.pop(0)
        while rows and not rows[-1]:
            rows.pop()
        return "\n".join(rows)

    def clear_screen_selection(self) -> None:
        """Drop the frame selection and repaint without its mark."""
        if self._select_anchor is None and self._select_head is None:
            return
        self._select_anchor = None
        self._select_head = None
        self.invalidate()

    def _run_binding(self, event: AnyEvent, priority: str) -> bool:
        """Run the command bound to this event at one priority, if any."""
        command = self.keymap.resolve(event, priority=priority)
        if command is None or not self.commands.run(command, event, self):
            return False
        self.invalidate()
        return True

    def _routable(self) -> list[Screen]:
        """Return screens that may receive input, topmost first.

        Paint-only layers are skipped, so a toast drawn over the shell never
        swallows a wheel notch or a keystroke meant for what is underneath.
        """
        screens = [screen for screen in self.screens if screen.interactive]
        for index in range(len(screens) - 1, -1, -1):
            if screens[index].modal:
                screens = screens[index:]
                break
        return list(reversed(screens))

    def _target(self, event: AnyEvent) -> Widget | None:
        """Return the widget an event is addressed to before any bubbling."""
        if isinstance(event, MouseEvent):
            if event.action in (MouseAction.MOVE, MouseAction.UP):
                captured = self._captured_widget()
                if captured is not None:
                    return captured
            if event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN):
                return self._hit_scroll(event.x, event.y)
            return self._hit(event.x, event.y)
        focused = self.focus_manager.focused
        return focused if focused is not None else self.screens.top.widget

    def _captured_widget(self) -> Widget | None:
        """Return the widget holding the mouse, dropping it once its screen is gone."""
        widget = self._mouse_capture
        if widget is None:
            return None
        if any(_holds(screen.widget, widget) for screen in self._routable()):
            return widget
        self._mouse_capture = None
        return None

    def _hit(self, x: int, y: int) -> Widget:
        """Return the topmost widget under one cell, skipping covered screens."""
        routable = self._routable()
        for screen in routable:
            hit = _hit_test(screen.widget, x, y)
            if hit is not None:
                return hit
        return routable[0].widget

    def _hit_scroll(self, x: int, y: int) -> Widget:
        """Return the topmost scrollable target at ``(x, y)``.

        Wheel events that land on the uncovered backdrop of a non-scrim overlay
        (such as a bottom panel) pass through to the visible screen underneath,
        while scrolling inside the panel itself stays in the panel and dimmed
        scrim dialogs or full-screen modals still trap scrolling.
        """
        interactive = [screen for screen in reversed(self.screens) if screen.interactive]
        for screen in interactive:
            hit = _hit_test(screen.widget, x, y)
            if hit is not None:
                if screen is not self.screens.base and _passes_scroll_through(hit, screen.widget):
                    continue
                return hit
            if screen.modal:
                break
        return self._routable()[0].widget

    @staticmethod
    def _path(widget: Widget) -> list[Widget]:
        """Return the root-to-widget chain used for capture and bubble phases."""
        path: list[Widget] = []
        node: Widget | None = widget
        while node is not None:
            path.append(node)
            node = node.parent
        path.reverse()
        return path

    def _ensure_mounted(self) -> None:
        """Mount the tree on first use so callers need not mount it themselves."""
        if not self._mounted:
            self.mount()


def _frame_row(frame: Canvas, y: int, left: int, right: int) -> str:
    """Return the characters one frame row holds between two columns."""
    return frame.row_text(y, left, right)


def _holds(root: Widget, widget: Widget) -> bool:
    """Return whether ``widget`` is ``root`` or one of its descendants."""
    node: Widget | None = widget
    while node is not None:
        if node is root:
            return True
        node = node.parent
    return False


def _passes_scroll_through(hit: Widget, screen_root: Widget) -> bool:
    """Return whether ``hit`` and every ancestor up to ``screen_root`` pass backdrop scroll through."""
    node: Widget | None = hit
    while node is not None:
        if not node.passes_backdrop_scroll:
            return False
        if node is screen_root:
            return True
        node = node.parent
    return False


def _hit_test(widget: Widget, x: int, y: int) -> Widget | None:
    """Return the deepest widget containing one cell, searching paint order."""
    if not widget.rect.contains(x, y):
        return None
    for child in reversed(widget.children):
        hit = _hit_test(child, x, y)
        if hit is not None:
            return hit
    return widget
