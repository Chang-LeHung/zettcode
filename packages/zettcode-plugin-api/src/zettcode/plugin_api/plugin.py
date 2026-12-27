"""The terminal's plugin base class and the bundle of what the loaded plugins produced for the terminal.

:class:`TuiPlugin` is the engine's :class:`~zettcode.engine.plugins.plugin.Plugin` with the shell's row hooks, and
it is activated with a :class:`~zettcode.engine.plugins.context.PluginContext`. :class:`TuiPlugins` is the
engine's bundle plus what only a terminal reads: commands, palettes, pets, presenters and rows.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from zettcode.engine.plugins.context import PluginContext
from zettcode.engine.plugins.plugin import Plugin, Plugins
from zettcode.plugin_api.groups import TuiGroup
from zettcode.plugin_api.mixins import PluginUiMixin
from zettcode.plugin_api.state import TurnSegment, UiRow

if TYPE_CHECKING:  # pragma: no cover - annotations only, so the imports stay lazy
    from zettcode.plugin_api.commands import Command
    from zettcode.plugin_api.composer_slot import ComposerSlotProvider
    from zettcode.plugin_api.overlay import OverlayProvider
    from zettcode.plugin_api.presenters import Presenter
    from zettcode.plugin_api.right_panel import RightPanelProvider
    from zettcode.plugin_api.sidebar import SidebarSectionProvider
    from zettcode.tui import ThemeSource

    from .pets import PetSource


def require_tui(ctx: PluginContext) -> TuiGroup:
    """Return the terminal's group, or raise when this process has no screen.

    For a plugin whose whole purpose is the terminal — every builtin here — registering nothing silently would leave a
    session with no commands and no explanation. A third-party plugin that is useful in more than one process reads
    ``ctx.tui`` and returns early instead; this one is the loud version.
    """
    if ctx.tui is None:
        raise RuntimeError("this plugin needs the terminal, and this process has no screen")
    if not isinstance(ctx.tui, TuiGroup):
        raise RuntimeError("this terminal group does not implement zettcode.plugin_api.TuiGroup")
    return ctx.tui


class TuiPlugin(Plugin[PluginContext], PluginUiMixin):
    """A plugin that fills shell slots by overriding a method; ``PluginUiMixin`` holds the four.

    It is the same :class:`~zettcode.engine.plugins.plugin.Plugin` with the row hooks mixed in. Nothing about it says
    "terminal only": whether a plugin has a screen to draw on is ``ctx.tui is not None``, which is what its
    ``activate`` should test before registering a command, a palette, a pet, a presenter or a row.
    """


@dataclass(frozen=True, slots=True)
class TuiPlugins(Plugins):
    """Everything the installed plugins contributed, for the terminal: the agent's side and the shell's.

    Attributes:
        commands: Commands the plugins registered, in load and registration
            order, each typed ``"plugin"``.
        themes: Palettes the plugins offered by name, in load and registration order; the built-in plugin's come
            first. ``/theme`` lists, previews and switches to them, after ``dark`` and ``light``.
        presenters: How plugins asked for entries to be drawn, in load and registration order; the built-in
            presenters come first, at the lowest priority, so a plugin's claim on the same rows wins.
        pets: Pets the plugins offered by name, in load and registration order; the built-in plugin's come first.
            ``/pet`` lists, previews and switches to them.
        rows: The header and status rows the plugins fill, each with its left
            and right segments in paint order. The builtin rows are merged in
            first, so an overridden segment keeps its place.
        turn_segments: The items of the line a request ends on, in the order they stand; the built-in plugin's come
            first, so a name a plugin reuses replaces that item in place.
        focus_handlers: Told when the terminal window gains or loses focus, in load order.
        turn_start_handlers: Told when a turn of the conversation starts, in load order.
        turn_end_handlers: Told when a turn of the conversation ends, in load order.
    """

    commands: tuple[Command, ...] = ()
    themes: tuple[ThemeSource, ...] = ()
    pets: tuple[PetSource, ...] = ()
    presenters: tuple[Presenter, ...] = ()
    rows: tuple[UiRow, ...] = ()
    turn_segments: tuple[TurnSegment, ...] = ()
    focus_handlers: tuple[Callable[[bool], None], ...] = ()
    turn_start_handlers: tuple[Callable[[], None], ...] = ()
    turn_end_handlers: tuple[Callable[[bool], None], ...] = ()
    right_panels: tuple[RightPanelProvider, ...] = ()
    overlays: tuple[OverlayProvider, ...] = ()
    sidebar_sections: tuple[SidebarSectionProvider, ...] = ()
    composer_slots: tuple[ComposerSlotProvider, ...] = ()
