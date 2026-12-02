"""Contribute extra usage notes to the terminal's ``/help`` command."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from zettcode.engine.plugins.context import PluginContext

HELP = "help"


class HelpService(ABC):
    """The service provided by the terminal's ``help`` plugin."""

    @abstractmethod
    def add(self, ctx: PluginContext, command: str, text: str) -> None:
        """Stage a Markdown usage note in the contributing plugin's activation context."""

    @abstractmethod
    def merge(self, notes: tuple[tuple[str, str], ...]) -> None:
        """Commit accepted notes (terminal loader only; plugins should call :meth:`add`)."""


def add_help(ctx: PluginContext, command: str, text: str) -> None:
    """Add a Markdown usage note under an available slash command in terminal ``/help``.

    Call during ``activate`` and declare ``deps = ("help",)`` on the terminal plugin. The leading slash is optional.
    This does not register a command or change its description; notes for unavailable commands are not displayed.

    Raises:
        LookupError: The terminal's help plugin is not loaded. Use ``ctx.find`` for optional integration.
    """
    service = ctx.find(HELP, HelpService)  # type: ignore[type-abstract]
    if service is None:
        raise LookupError('add_help needs the terminal help plugin; declare deps = ("help",) or use ctx.find')
    service.add(ctx, command, text)
