"""The optional ``updater`` terminal plugin: drives background release checks and the upgrade panel."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from zettcode.plugin_api.commands import CommandHost
from zettcode.plugin_api.host import HOST_LINK, HostLink
from zettcode.plugin_api.plugin import TuiPlugin

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext

__all__ = ["UpdaterPlugin"]


class UpdaterPlugin(TuiPlugin):
    """Background release check and in-app upgrade prompt.

    Disabling ``updater`` via ``[plugins] disable = ["updater"]`` suppresses startup release checks and the
    upgrade offer panel while keeping the ``zettcode update`` CLI command intact.
    """

    name = "updater"
    description = "Background release check and in-app upgrade prompt"

    def __init__(self) -> None:
        self._unsub_attach: Callable[[], None] | None = None

    def activate(self, ctx: PluginContext) -> None:
        """Attach the startup release-check and upgrade-offer hook when running in a terminal."""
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

            def _start() -> None:
                host.start_update_check()
                host.offer_update()

            host._register_startup_hook("updater", _start)
