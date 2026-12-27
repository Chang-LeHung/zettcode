"""The interface of ``ctx.tui``: what a plugin may register when the process has a screen.

The terminal's group implements this; the context is typed with it so a plugin author sees the surface from the type
checker, and the guard ``if ctx.tui is None`` narrows it. It lives here, in a leaf module both layers may import, so the
engine can name it without importing the terminal — and the terminal can implement it without the engine importing the
terminal's own types.

The parameter types are deliberately loose: a command handler, a theme, a pet, a presenter and a row builder are the
terminal's own classes, which this module does not import. The docstrings say what each argument is, and
:class:`zettcode.app.plugins.groups.TuiGroups` is the implementation that takes the real ones.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

__all__ = ["TuiGroup"]


class TuiGroup(ABC):
    """What only the terminal can hold, as ``ctx.tui``.

    A process without a screen has ``ctx.tui is None``; a plugin that only adds these starts its ``activate`` with
    ``if ctx.tui is None: return``.
    """

    @property
    @abstractmethod
    def registered_commands(self) -> Any:
        """Return the commands registered so far, in registration order."""

    @property
    @abstractmethod
    def themes(self) -> Any:
        """Return the palettes registered so far, in registration order."""

    @property
    @abstractmethod
    def pets(self) -> Any:
        """Return the pets registered so far, in registration order."""

    @property
    @abstractmethod
    def presenters(self) -> Any:
        """Return the presenters registered so far, in registration order."""

    @property
    @abstractmethod
    def turn_segments(self) -> Any:
        """Return the items of the line a request ends on, in the order they stand."""

    @abstractmethod
    def register_command(
        self,
        name: str,
        description: str,
        handler: Any,
        *,
        when_busy: Any = "refuse",
        subcommands: Any = (),
        background: bool = False,
        modes: Any = (),
        external_visible: bool = False,
        preview: Any = None,
    ) -> Any:
        """Add a command that may open a page, ask the shell to act, or wait for a request to end.

        ``handler`` is called with a :class:`~zettcode.plugin_api.CommandContext` and returns a
        :class:`~zettcode.plugin_api.CommandResult`. A command whose whole answer is text belongs on
        ``ctx.commands`` instead, where a process without a screen can run it too. Pass ``modes=("bot",)``
        (or use :meth:`register_bot_command`) to restrict visibility and execution to specific session modes.
        Set ``external_visible=True`` only if the command should also be exposed inside external harnesses.
        """

    def register_bot_command(
        self,
        name: str,
        description: str,
        handler: Any,
        *,
        when_busy: Any = "refuse",
        subcommands: Any = (),
        background: bool = False,
        external_visible: bool = False,
    ) -> Any:
        """Register a slash command visible and executable only inside ``mode="bot"`` sessions."""
        from zettcode.session_mode import MODE_BOT

        return self.register_command(
            name,
            description,
            handler,
            when_busy=when_busy,
            subcommands=subcommands,
            background=background,
            modes=(MODE_BOT,),
            external_visible=external_visible,
        )

    def register_help(self, command: str, text: str) -> None:
        """Stage a usage note for the help service to receive when this activation is accepted."""
        raise NotImplementedError("This terminal group does not support help notes")

    @abstractmethod
    def register_command_provider(self, provider: Any) -> Any:
        """Add commands that are worked out when the menu is built, from the current state."""

    @abstractmethod
    def register_theme(self, name: str, theme: Any, *, description: Any = "") -> Any:
        """Offer a palette under its name; ``/theme`` lists, previews and switches to it."""

    @abstractmethod
    def register_pet(self, name: str, pet: Any, *, description: Any = "") -> Any:
        """Offer a companion under its name; ``/pet`` lists, previews and switches to it."""

    @abstractmethod
    def register_presenter(self, presenter: Any) -> Any:
        """Add a presenter to the chain; its ``handle`` claims a row or passes it to the next presenter."""

    @abstractmethod
    def register_header_left(
        self, builder: Any, *, name: str = "", override: bool = False, cache_key: Any = None
    ) -> tuple[Any, bool]:
        """Draw a segment on the header's left side."""

    @abstractmethod
    def register_header_right(
        self, builder: Any, *, name: str = "", override: bool = False, cache_key: Any = None
    ) -> tuple[Any, bool]:
        """Draw a segment on the header's right side."""

    @abstractmethod
    def register_status_left(
        self, builder: Any, *, name: str = "", override: bool = False, cache_key: Any = None
    ) -> tuple[Any, bool]:
        """Draw a segment on the status line's left side."""

    @abstractmethod
    def register_status_right(
        self, builder: Any, *, name: str = "", override: bool = False, cache_key: Any = None
    ) -> tuple[Any, bool]:
        """Draw a segment on the status line's right side."""

    @abstractmethod
    def register_turn_segment(self, name: str, summary: str, builder: Any) -> Any:
        """Add one item to the line a request ends on."""

    @property
    def right_panels(self) -> Any:
        """Return the right-sidebar panel providers registered so far, in registration order."""
        return ()

    def register_right_panel(self, provider: Any) -> Any:
        """Register a right-sidebar panel provider (see ``zettcode.plugin_api.RightPanelProvider``)."""
        raise NotImplementedError("This terminal group does not support right-sidebar panels")

    @property
    def overlays(self) -> Any:
        """Return the floating overlay providers registered so far, in registration order."""
        return ()

    def register_overlay(
        self,
        name_or_provider: Any,
        factory: Any = None,
        *,
        priority: int = 100,
    ) -> Any:
        """Register a floating overlay rendered above the main body on the terminal root.

        Accepts either an :class:`~zettcode.plugin_api.OverlayProvider` instance or ``(name, factory)`` where
        ``factory`` takes zero arguments or an :class:`~zettcode.plugin_api.OverlayContext` and returns a
        :class:`~zettcode.tui.Widget` (or ``None`` to skip mounting).
        """
        raise NotImplementedError("This terminal group does not support overlays")

    @property
    def sidebar_sections(self) -> Any:
        """Return the left-sidebar section providers registered so far, in registration order."""
        return ()

    def register_sidebar_section(self, provider: Any) -> Any:
        """Register a left-sidebar section provider (see ``zettcode.plugin_api.SidebarSectionProvider``)."""
        raise NotImplementedError("This terminal group does not support sidebar sections")

    @property
    def composer_slots(self) -> Any:
        """Return the composer-slot providers registered so far, in registration order."""
        return ()

    def register_composer_slot(
        self,
        name_or_provider: Any,
        factory: Any = None,
        *,
        priority: int = 100,
    ) -> Any:
        """Register a widget mounted above the composer in the main pane.

        Accepts either a :class:`~zettcode.plugin_api.ComposerSlotProvider` instance or ``(name, factory)`` where
        ``factory`` takes zero arguments or a :class:`~zettcode.plugin_api.ComposerSlotContext` and returns a
        :class:`~zettcode.tui.Widget` (or ``None`` to skip mounting).
        """
        raise NotImplementedError("This terminal group does not support composer slots")

    @abstractmethod
    def register_focus_handler(self, handler: Any) -> Any:
        """Be told when the terminal window gains or loses focus: ``handler(focused: bool)``.

        The terminal asks for focus reports (DECSET 1004) when it starts, so a plugin can tell a reader who stepped
        away from one who is watching — which is what a recap, a notification or a pause waits for. A terminal that
        does not report focus never calls it, and nothing else changes.
        """

    @abstractmethod
    def register_turn_start_handler(self, handler: Any) -> Any:
        """Be told when a turn of the conversation starts: ``handler()``, before the request is sent.

        The counterpart of :meth:`register_turn_end_handler`, and what makes an idle wait possible: work that waits
        for the reader to stop asking cancels on the start and is armed by the end. A side question and a resumed
        request are not turns; a turn a command starts with ``host.prompt`` is.
        """

    @abstractmethod
    def register_turn_end_handler(self, handler: Any) -> Any:
        """Be told when a turn of the conversation ends: ``handler(completed: bool)``, after the row it ended on.

        ``completed`` is false for a turn that was stopped or that failed; both are ends, and a plugin that only
        cares about answered requests tests it. A request the reader sent is a turn, and so is one a command started
        with ``host.prompt``; running a command is not itself a turn, and neither is a side question or a resume. It is
        called from inside the run that just ended, before the shell is free again, and nothing guards two turns at
        once: a handler that starts work schedules it instead of running a turn from there.
        """
