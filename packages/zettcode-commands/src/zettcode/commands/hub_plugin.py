"""The optional ``hub`` terminal plugin: exposes ``/hub`` outside ``REQUIRED_TUI_PLUGINS``.

Unbundled from :class:`~zettcode.commands.plugin.CommandsPlugin` so readers may turn it off with
``[plugins] disable = ["hub"]`` without disturbing core commands (``/plugins``, ``/model``, ``/resume``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from zettcode.plugin_api import CommandContext, CommandResult, PluginContext, TuiPlugin

if TYPE_CHECKING:
    from .hub import HubCommand

__all__ = ["HubPlugin"]


class HubPlugin(TuiPlugin):
    """``/hub``: session graph, live sessions, daemons, subdaemons, and history."""

    name = "hub"
    description = "Sessions, daemons, and message graph (/hub)"
    tips = ("/hub shows the session graph, the running sessions, and every daemon on this machine.",)

    def __init__(self) -> None:
        self._command: HubCommand | None = None

    def activate(self, ctx: PluginContext) -> None:
        """Register ``/hub`` lazily so startup does not import the full hub page."""
        if ctx.tui is None:
            return
        ctx.tui.register_command(
            "hub",
            "sessions, daemons and message graph: /hub opens a panel",
            self.hub,
            when_busy="now",
        )

    async def hub(self, context: CommandContext) -> CommandResult:
        """Import and delegate to :class:`~zettcode.commands.hub.HubCommand` on first use."""
        if self._command is None:
            from .hub import HubCommand

            self._command = HubCommand()
        return await self._command.hub(context)
