"""Own a real terminal and drive a TuiApp until it exits.

The loop has one job: paint when a frame is due, and sleep otherwise without
missing a repaint that a background task asked for while it slept. Two sources
wake it — terminal input and the scheduler's wake-up callback — plus a timeout
that bounds animation.

Lifecycle and steady state:

    streaming task      TuiApp / Scheduler       TerminalRunner        AsyncInput       TTY
         |                    |                     |                   |             |
    -----+--------------------+---------------------+-------------------+-------------+----- startup
         |                    |      with terminal: raw mode, alternate screen,
         |                    |      bracketed paste, button-event mouse tracking
         |                    |<-- resize(size) ----|------------------>|             |
         |                    |<-- set_copy_handler-|                   |             |
         |                    |<-- mount() ---------|  attach + focus first Tab stop  |
         |                    |<-- on_request = wakeup.set              |             |
         |                    |                     |-- start() ------->| add_reader  |
         |                    |                     |                   | (SIGWINCH;  |
         |                    |                     |                   |  a thread on|
         |                    |                     |                   |  Windows)   |
    -----+--------------------+---------------------+-------------------+-------------+----- frame
         |                    |<-- poll(now) -------|                   |             |
         |                    |--- due ------------>|                   |             |
         |                    |<-- tick(), render() |                   |             |
         |                    |--- Canvas --------->|-- ANSI diff ------------------->|
         |                    |<-- delay() ---------|  (None when idle) |             |
         |                    |                     |                   |             |
    -----+--------------------+---------------------+-------------------+-------------+----- idle
         |                    |                     |== await wait {input, wakeup}, timeout
         |                    |                     |                   |             |
    key press ----------------|---------------------|<-- InputEvent ----|             |
         |                    |<-- dispatch(event) -|  (translated)     |             |
         |                    |                     |                   |             |
    append + invalidate ----->|-- request_repaint()>|                   |             |
         |                    |--- wakeup.set() --->|  wait returns     |             |
         |                    |<-- poll(now) -------|  back to frame    |             |
         |                    |                     |                   |             |
    -----+--------------------+---------------------+-------------------+-------------+----- shutdown
         |                    |<-- close() ---------|  cancel input task, clear on_request,
         |                    |                     |  reader.close(), app.close(),
         |                    |                     |  terminal restored

Without the wake-up callback the loop would park on an empty input queue with an
infinite timeout and stay there until the user pressed a key, so a streamed
answer would never appear. ``TuiApp.invalidate`` is therefore wired to the same
event the loop is already waiting on.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Mapping
from time import monotonic, thread_time

import pyperclip

from .capabilities import identify_terminal_version
from .clipboard import copy_route, osc52
from .core.app import TuiApp
from .core.events import AnyEvent, KeyEvent, MouseAction, MouseEvent, PasteEvent, ResizeEvent, TextEvent
from .core.theme import scheme_named, theme_named
from .input import AsyncInput, EventType, InputEvent, translate
from .render import DifferentialRenderer, set_probed_image_capabilities
from .terminal import Terminal, parse_background, parse_version, title_sequence

#: Most queued events applied before the next frame is drawn. Large enough that a burst of wheel notches
#: or a held key is one frame, small enough that a flood of input still gets painted.
MAX_BATCH = 256


def _is_urgent_input(event: AnyEvent) -> bool:
    """Return whether ``event`` is a direct user action that should bypass adaptive EMA cooldown.

    Keyboard input, paste, terminal resizes, clicks, wheel scrolls, and active pointer drags
    ask for immediate feedback; passive hover motion (``button == 3``) and window focus changes
    stay on the normal adaptive budget so continuous hover traffic cannot disable CPU throttling.
    """
    if isinstance(event, (KeyEvent, TextEvent, PasteEvent, ResizeEvent)):
        return True
    if isinstance(event, MouseEvent):
        return event.action is not MouseAction.MOVE or event.button != 3
    return False


class _WakeupEvent(asyncio.Event):
    """An ``asyncio.Event`` that wakes a pending runner future directly without spawning a Task."""

    def __init__(self) -> None:
        super().__init__()
        self._waiter: asyncio.Future[None] | None = None

    def set(self) -> None:
        super().set()
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)


class TerminalRunner:
    """Drive one TuiApp from a real terminal, owning every resource it needs."""

    def __init__(self, app: TuiApp, *, terminal: Terminal | None = None) -> None:
        """Bind the app to a terminal renderer, an input queue, and a wake-up event.

        Args:
            app: The tree to drive; it is mounted inside ``run``.
            terminal: Terminal to own; a default one wraps stdin and stdout.
        """
        self.app = app
        self.terminal = terminal or Terminal()
        self.app.color_depth = self.terminal.capabilities.color_depth
        self.renderer = DifferentialRenderer(
            self.terminal.output,
            color_depth=self.terminal.capabilities.color_depth,
            image_settle_delay=0.12,
            clock=app.clock,
        )
        self.queue: asyncio.Queue[InputEvent] = asyncio.Queue()
        self.wakeup: _WakeupEvent = _WakeupEvent()
        self.reader: AsyncInput | None = None
        self._input: asyncio.Task[InputEvent] | None = None
        self._title = ""
        self._after_paint: list[Callable[[], None]] = []
        self._in_cooldown = False
        self._probed_version = False

    def after_next_paint(self, callback: Callable[[], None]) -> None:
        """Run ``callback`` once, right after the next frame has been written.

        For work that must not compete with a frame the reader is waiting for. The
        interpreter runs one thread's Python at a time, so a worker that starts
        before the frame is drawn takes turns with the drawing, and the frame is
        what pays: each time the loop wakes it queues behind the worker for the
        lock. Starting the worker from here lets the frame finish first.

        Args:
            callback: Called on the loop, after the terminal has the frame. An
                exception it raises propagates out of the paint like any other.
        """
        self._after_paint.append(callback)

    async def run(self) -> None:
        """Enter raw mode and loop until the application exits."""
        app = self.app
        with self.terminal:
            app.resize(*self.terminal.size)
            app.set_copy_handler(clipboard_writer(self.terminal))
            app.set_control_handler(lambda seq: self.terminal.write(seq) if self.terminal.capabilities.mouse else None)
            app.mount()
            app.begin_painting()
            app.scheduler.on_request = self._on_scheduler_request
            # The interface goes up before the terminal is asked anything. A
            # terminal that does not answer the background query — multiplexers
            # and editors commonly do not — costs a full timeout, and that wait
            # must not be the blank screen a reader stares at. Adopting a scheme
            # afterwards repaints every cell, so the palette still lands.
            self.paint()
            # The queries go out now and their answers come back as input, so a
            # terminal that never answers delays nothing on screen.
            self._ask_terminal_scheme()
            self._ask_terminal_version()
            self.reader = AsyncInput(self.terminal, self.queue.put_nowait)
            self.reader.start()
            # One long-lived reader task: cancelling a pending queue.get() can
            # drop an item, so the loop keeps the same task and replaces it only
            # after it delivers.
            self._input = asyncio.ensure_future(self.queue.get())
            try:
                while app.running:
                    now = app.clock()
                    img_delay = self.renderer.pending_image_delay(now=now)
                    img_due = img_delay is not None and img_delay <= 0.0
                    if app.scheduler.poll(now=now) or img_due:
                        self.paint(animation_only=not app.scheduler.requested and not img_due)
                    if not app.running:
                        break
                    await self.wait_for_work()
                    if self._input.done():
                        raw = self._input.result()
                        self._input = asyncio.ensure_future(self.queue.get())
                        self._deliver_batch(raw)
            finally:
                app.set_pointer_shape(None)
                app.set_hover_tracking(False)
                await self._shutdown()

    @staticmethod
    def _coalesce_moves(batch: list[InputEvent]) -> list[InputEvent]:
        """Collapse consecutive hover mouse MOVE bursts (no button held) to the latest position.

        Drag moves (e.g. ``button == 0``) are delivered individually so edge auto-scrolling and
        stationary-click cancellation never miss intermediate pointer excursions.
        """
        if len(batch) < 2:
            return batch
        out: list[InputEvent] = []
        for item in batch:
            if (
                out
                and item.type is EventType.MOUSE
                and item.action is MouseAction.MOVE
                and item.button == 3
                and out[-1].type is EventType.MOUSE
                and out[-1].action is MouseAction.MOVE
                and out[-1].button == 3
                and item.shift == out[-1].shift
                and item.alt == out[-1].alt
                and item.control == out[-1].control
            ):
                out[-1] = item
            else:
                out.append(item)
        return out

    def _deliver_batch(self, first: InputEvent) -> None:
        """Deliver ``first`` plus any already-queued events, coalescing high-rate mouse MOVE bursts."""
        batch: list[InputEvent] = [first]
        for _ in range(MAX_BATCH):
            try:
                batch.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        for item in self._coalesce_moves(batch):
            if not self.app.running:
                return
            self.deliver(item)

    def _deliver_pending(self) -> None:
        """Hand over every event that is already waiting, so one frame answers all of them.

        A wheel flick or a held key reaches the queue as a burst, and delivering one event per trip
        round the loop paints between each: a hundred and twenty notches measured a hundred and twenty
        full frames and three quarters of a second before the view stopped moving, the screen crawling
        through positions the reader had already scrolled past. What is queued has all happened, so
        it is applied together and drawn once. The batch is bounded, so a flood cannot starve the
        frame it is waiting for, and it stops the moment the app is leaving.
        """
        batch: list[InputEvent] = []
        for _ in range(MAX_BATCH):
            try:
                batch.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        for item in self._coalesce_moves(batch):
            if not self.app.running:
                return
            self.deliver(item)

    def paint(self, *, animation_only: bool = False) -> None:
        """Draw one frame into the terminal, unless it would only repeat the last one.

        Args:
            animation_only: The frame is due because an animation's interval ran out and
                nothing else asked for it. The widgets are still given the clock, because
                that is how an animation moves; when none of them reports a change, nothing
                else is pending and no one is waiting on the frame, it is skipped whole —
                no canvas, no diff, no write. Most frames of a long wait are skipped this
                way: the picture changes a few dozen times a second where the frames come a
                hundred and twenty, and building every one cost a third of a core.
        """
        refreshed = self.app.refreshed
        if refreshed:
            self.app.refreshed = False
            self.renderer.reset()
        changed = self.app.tick()
        if (
            animation_only
            and not (refreshed or changed or self._after_paint)
            and not (self.app.scheduler.pending or self.app.layout_pending or self.app.waiting_for_frame)
        ):
            return
        measure_cpu = self.app.clock is monotonic
        started_cpu = thread_time() if measure_cpu else 0.0
        self._sync_title()
        canvas = self.app.render()
        cursor = self.app.cursor()
        self.renderer.render(canvas, cursor=None if cursor is None else (cursor.x, cursor.y))
        if measure_cpu:
            self.app.scheduler.record_paint(thread_time() - started_cpu)
        self.app.frame_painted()
        callbacks, self._after_paint = self._after_paint, []
        for callback in callbacks:
            callback()

    def _ask_terminal_scheme(self) -> None:
        """Ask the terminal which palette its background calls for, when allowed."""
        if self.app.auto_theme:
            self.terminal.query_background()

    def _ask_terminal_version(self) -> None:
        """Ask the terminal for its name and version so SSH sessions can upgrade capabilities."""
        if os.environ.get("TERM", "").strip().lower() != "dumb":
            self.terminal.query_version()

    def _adopt_terminal_version(self, version: str) -> None:
        """Upgrade colour depth and inline image capabilities from an XTVERSION reply."""
        identity = identify_terminal_version(version)
        if identity is None:
            return
        changed = False
        protocol_reset = False
        if identity.color_depth is not None and identity.color_depth > self.renderer.color_depth:
            self.renderer.color_depth = identity.color_depth
            self.app.color_depth = identity.color_depth
            if self.app.on_color_depth_upgrade is not None:
                self.app.on_color_depth_upgrade(identity.color_depth)
            changed = True
        if self.renderer._image_protocol_override is None:
            self._probed_version = True
            if set_probed_image_capabilities(
                protocol=identity.graphics_protocol,
                sextants=identity.sextants,
                output=self.terminal.output,
            ):
                changed = True
            if self.renderer.refresh_image_protocol():
                changed = True
                protocol_reset = True
        if changed:
            if not protocol_reset:
                self.renderer.reset()
            self.app.refresh()

    def _adopt_terminal_scheme(self, reply: str) -> None:
        """Take the palette the terminal's answer names, when it names one.

        A terminal that answers something else, or nothing at all, leaves the
        app on the palette it was built with: this is a preference, not a
        requirement.
        """
        scheme = scheme_named(parse_background(reply))
        if scheme is not None:
            self.app.theme = theme_named(scheme)
        self.renderer.reset()

    def _sync_title(self) -> None:
        """Name the terminal window after what the app is working on.

        The name is written once per change and handed back on shutdown, so a
        tabbed terminal shows the session instead of the command that started it.
        """
        wanted = self.app.title() if callable(self.app.title) else self.app.title
        if wanted == self._title:
            return
        self._title = wanted
        self.terminal.write(title_sequence(wanted))

    def deliver(self, raw: InputEvent) -> None:
        """Translate one decoded terminal event and hand it to the app."""
        if raw.type is EventType.REPLY:
            if raw.text.startswith(">|"):
                version = parse_version(raw.text)
                if version is not None:
                    self._adopt_terminal_version(version)
            else:
                self._adopt_terminal_scheme(raw.text)
            return
        event = translate(raw)
        if isinstance(event, ResizeEvent):
            width, height = self.terminal.size
            self.renderer.reset()
            self.app.dispatch(ResizeEvent(width=width, height=height))
            if self.app.scheduler.pending:
                self.app.scheduler.request_repaint(urgent=True)
            return
        if event is not None:
            consumed = self.app.dispatch(event)
            if consumed and _is_urgent_input(event) and self.app.scheduler.pending:
                self.app.scheduler.request_repaint(urgent=True)

    def _on_scheduler_request(self) -> None:
        """Wake the loop, suppressing redundant repaint wakeups during an active cooldown.

        ``app.exit()`` clears ``app.running`` and urgent user-input repaints always wake
        the loop immediately.
        """
        if self._in_cooldown and self.app.running and not self.app.scheduler.urgent:
            return
        self.wakeup.set()

    async def wait_for_work(self) -> None:
        """Sleep until input arrives, a repaint is requested, or a frame is due."""
        now = self.app.clock()
        delay = self.app.scheduler.delay(now=now)
        img_delay = self.renderer.pending_image_delay(now=now)
        if img_delay is not None and (delay is None or img_delay < delay):
            delay = img_delay
        self.wakeup.clear()
        if self._input is not None and self._input.done():
            return
        if delay is not None and delay <= 0:
            await asyncio.sleep(0)
            return
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        self.wakeup._waiter = waiter

        def _wake(_fut: object = None) -> None:
            if not waiter.done():
                waiter.set_result(None)

        if self._input is not None:
            self._input.add_done_callback(_wake)
        timer = loop.call_later(delay, _wake) if delay is not None else None
        self._in_cooldown = self.app.scheduler.pending and delay is not None and delay > 0
        try:
            await waiter
        finally:
            self._in_cooldown = False
            if self.wakeup._waiter is waiter:
                self.wakeup._waiter = None
            self.wakeup.clear()
            if self._input is not None:
                self._input.remove_done_callback(_wake)
            if timer is not None:
                timer.cancel()

    async def _shutdown(self) -> None:
        """Cancel the reader task and release the terminal and the widget tree."""
        self.app.end_painting()
        if self._input is not None:
            self._input.cancel()
            await asyncio.gather(self._input, return_exceptions=True)
            self._input = None
        self.app.scheduler.on_request = None
        if self.reader is not None:
            self.reader.close()
            self.reader = None
        if self._probed_version:
            self._probed_version = False
            set_probed_image_capabilities(protocol=None, sextants=None, output=self.terminal.output)
        self._title = ""
        self.terminal.write(title_sequence(""))
        self.app.close()


async def run_app(app: TuiApp, *, terminal: Terminal | None = None) -> None:
    """Convenience wrapper for the common case of running one app once.

    Args:
        app: The tree to drive.
        terminal: Terminal to own; a default one is built when omitted.
    """
    await TerminalRunner(app, terminal=terminal).run()


def clipboard_writer(
    terminal: Terminal,
    *,
    environ: Mapping[str, str] | None = None,
    system: Callable[[str], object] = pyperclip.copy,
) -> Callable[[str], None]:
    """Copy to the clipboard the reader will paste from.

    Which one that is depends on where the program runs (see :mod:`zettcode.tui.clipboard`):
    over ``ssh`` the terminal's, reached with OSC 52, because a tool on the server would put the
    text where the reader cannot paste it; anywhere else the system clipboard, with OSC 52 as the
    fallback for a headless session that has no tool to reach.

    Args:
        terminal: Where an OSC 52 sequence is written.
        environ: Environment to read; defaults to ``os.environ``, looked at on every copy.
        system: Writes the system clipboard; injectable so a test needs no desktop.
    """

    def write(text: str) -> None:
        """Handle one copy request from the app."""
        env = os.environ if environ is None else environ
        if copy_route(env) == "terminal":
            terminal.write(osc52(text, env))
            return
        try:
            system(text)
        except (pyperclip.PyperclipException, OSError):
            # Either the machine has no clipboard tool, or the one it has could not be run.
            # A copy must never take the session down, and the terminal is a way out.
            terminal.write(osc52(text, env))

    return write
