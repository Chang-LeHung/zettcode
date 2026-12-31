"""The optional ``inbox`` terminal plugin: wires the background watcher feeding the ``Needs you`` sidebar."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from zettcode.plugin_api.commands import CommandHost
from zettcode.plugin_api.host import HOST_LINK, HostLink
from zettcode.plugin_api.plugin import TuiPlugin

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext

__all__ = ["InboxPlugin"]


class InboxPlugin(TuiPlugin):
    """Background watcher for ``Needs you`` live broker choices, local notes, and reply history."""

    name = "inbox"
    description = "Background watcher for Needs you live approvals, local notes, and reply history"

    def __init__(self) -> None:
        self._unsub_attach: Callable[[], None] | None = None

    def activate(self, ctx: PluginContext) -> None:
        """Wire the background watcher startup hook when running in a terminal."""
        if ctx.tui is None:
            return
        link = ctx.find(HOST_LINK, HostLink)
        if link is not None:
            self._unsub_attach = link.on_attach(self._attach)

    async def aclose(self) -> None:
        if self._unsub_attach is not None:
            unsub = self._unsub_attach
            self._unsub_attach = None
            unsub()

    @staticmethod
    def _attach(host: CommandHost) -> None:
        from ..ui.app import ZettCodeApp

        if isinstance(host, ZettCodeApp):
            host._register_startup_hook("inbox", host._start_operator_inbox_watch)
