"""The optional ``task-panel`` terminal plugin: mounts :class:`TaskPanel` above the composer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from zettcode.plugin_api.composer_slot import ComposerSlotContext, ComposerSlotProvider
from zettcode.plugin_api.plugin import TuiPlugin

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext
    from zettcode.tui import Widget

__all__ = ["TaskPanelPlugin", "TaskPanelSlotProvider"]


class TaskPanelSlotProvider(ComposerSlotProvider):
    """Composer-slot provider that mounts the compact :class:`TaskPanel` above the composer."""

    name = "task-panel"
    priority = 50

    def build(self, context: ComposerSlotContext) -> Widget | None:
        """Build the :class:`TaskPanel` widget mounted above the composer."""
        del context
        from zettcode.tui import TaskPanel

        return TaskPanel()


class TaskPanelPlugin(TuiPlugin):
    """Compact plan checklist panel mounted above the composer via ``register_composer_slot``."""

    name = "task-panel"
    description = "Active plan checklist panel above the composer"

    def activate(self, ctx: PluginContext) -> None:
        """Register the ``task-panel`` composer slot when running in a terminal."""
        if ctx.tui is None:
            return
        ctx.tui.register_composer_slot(TaskPanelSlotProvider())
