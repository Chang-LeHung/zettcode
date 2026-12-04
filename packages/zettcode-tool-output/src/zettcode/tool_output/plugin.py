"""The plugin that captures shell output in the session's folder."""

from __future__ import annotations

from zettcode.engine.plugins.context import PluginContext
from zettcode.engine.plugins.plugin import Plugin
from zettcode.engine.plugins.services import PERSISTENCE
from zettcode.engine.storage import SessionStore

from .extension import ToolOutputExtension


class ToolOutput(Plugin[PluginContext]):
    """Tell ``bash`` where to capture its output before it starts running."""

    name = "tool-output"
    description = "The bash output a session keeps in its folder"

    def activate(self, ctx: PluginContext) -> None:
        """Register the extension over the session store."""
        ctx.agent.register_extension(ToolOutputExtension(ctx.service(PERSISTENCE, SessionStore)))
