"""The optional ``inbox`` terminal plugin: exposes ``/inbox`` and wires the background inbox watcher."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from zettcode.plugin_api.commands import CommandContext, CommandHost, CommandResult
from zettcode.plugin_api.host import HOST_LINK, HostLink
from zettcode.plugin_api.plugin import TuiPlugin

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext

    from ..ui.app import ZettCodeApp

__all__ = ["InboxPlugin"]


def _resolve_shell(context: CommandContext, link: HostLink | None) -> ZettCodeApp:
    from ..ui.app import ZettCodeApp

    if isinstance(context.host, ZettCodeApp):
        return context.host
    if link is not None and isinstance(link.host, ZettCodeApp):
        return link.host
    raise RuntimeError("/inbox requires the terminal shell")


class InboxPlugin(TuiPlugin):
    """``/inbox``: pending local notes, live choices, and approval history."""

    name = "inbox"
    description = "Local operator inbox and live approval queue (/inbox)"

    def __init__(self) -> None:
        self._unsub_attach: Callable[[], None] | None = None

    def activate(self, ctx: PluginContext) -> None:
        """Register ``/inbox`` and its background watcher startup hook when running in a terminal."""
        if ctx.tui is None:
            return
        link = ctx.find(HOST_LINK, HostLink)
        if link is not None:
            self._unsub_attach = link.on_attach(self._attach)

        async def inbox(context: CommandContext) -> CommandResult:
            if context.argument:
                raise ValueError("Usage: /inbox")
            shell = _resolve_shell(context, link)
            return CommandResult(widget=await shell.operator_inbox_page())

        ctx.tui.register_command(
            "inbox",
            "read and handle local inbox items: /inbox opens a panel",
            inbox,
            when_busy="now",
        )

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
