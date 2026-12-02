"""The plugin that offers the slash commands that act on the application.

The command groups register in the order ``/help`` lists them. The terminal requires this plugin to provide
``/plugins`` and ``/model``, and it loads after the separate ``help`` plugin.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from zettcode.plugin_api.plugin import TuiPlugin

from .handlers import (
    BashCommand,
    ModelCommands,
    PluginCommand,
    SessionCommands,
    ShellControl,
    SideQuestion,
)
from .hub import HubCommand

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext


class CommandsPlugin(TuiPlugin):
    """``/plugins``, ``/resume``, ``/model``, ``/btw``, ``/bash``, ``/clear``…"""

    name = "commands"
    deps = ("help",)
    description = "The slash commands that act on the application"
    tips: tuple[str, ...] = ("/compact summarizes the conversation now, instead of waiting for the window to fill.",)

    def __init__(self) -> None:
        #: The command groups, in the order ``/help`` lists them. ``/code-review`` is not here: it is a preset for a
        #: turn rather than a page, so the SDK registers it for every front end (see `zettcode.sdk.review`).
        self.groups: tuple[TuiPlugin, ...] = (
            PluginCommand(),
            SessionCommands(),
            ModelCommands(),
            SideQuestion(),
            BashCommand(),
            ShellControl(),
            HubCommand(),
        )

    def activate(self, ctx: PluginContext) -> None:
        """Register every group's commands, in order, on this plugin's own context."""
        if ctx.tui is None:
            self.tips = ()
            return
        for group in self.groups:
            group.activate(ctx)
        # An explicit subclass declaration replaces the whole deck, including nested groups.
        if type(self).tips is CommandsPlugin.tips:
            self.tips = (*[tip for group in self.groups for tip in group.tips], *CommandsPlugin.tips)
