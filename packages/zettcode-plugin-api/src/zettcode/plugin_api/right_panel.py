"""The right-sidebar panel contract for terminal plugins.

A terminal plugin registers a :class:`RightPanelProvider` through ``ctx.tui.register_right_panel(...)``.
The shell selects the highest-priority matching provider for the active session's :class:`RightPanelContext`
(such as ``mode="bot"``), mounts the widget returned by :meth:`RightPanelProvider.build` into the right sidebar
slot, refreshes it on session switches via :meth:`RightPanelProvider.update`, and tears it down via
:meth:`RightPanelProvider.on_unmount` when hidden or replaced.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.tui import Widget

PANEL_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

__all__ = ["PANEL_NAME", "RightPanelContext", "RightPanelProvider"]


def _noop_close() -> None:
    return None


@dataclass(frozen=True, slots=True)
class RightPanelContext:
    """Live session metadata and shell callbacks passed to a :class:`RightPanelProvider`.

    Attributes:
        session_id: Active session identifier.
        mode: Active session operating mode (``"general"``, ``"bot"``, ...).
        bot_id: Owning Bot identifier when ``mode == "bot"``, or ``None``.
        workspace: Resolved workspace directory of the active session.
        open_modal: Ask the shell to push a modal/overlay widget (e.g., task detail view).
        notify: Display a one-line flash/toast notification in the shell.
        request_refresh: Ask the shell to repaint and re-evaluate layout after background state changes.
        close_modal: Ask the shell to dismiss the currently open modal/overlay widget.
        open_session: Ask the shell to switch to a stored session by id, returning whether the switch was accepted,
            or ``None`` when this host cannot open sessions. A host that accepts closes this panel's overlays
            itself, so the panel must not close them again.
    """

    session_id: str
    mode: str
    bot_id: str | None
    workspace: Path
    open_modal: Callable[[Widget], None]
    notify: Callable[[str], None]
    request_refresh: Callable[[], None]
    close_modal: Callable[[], None] = _noop_close
    open_session: Callable[[str], bool] | None = None


class RightPanelProvider(ABC):
    """Contract for a plugin-supplied panel rendered inside the terminal's right sidebar.

    Subclasses declare a unique lowercase :attr:`name`, a display :attr:`title`, and the session :attr:`modes`
    they serve (e.g. ``("bot",)``). Lower :attr:`priority` wins when multiple providers match the same session.
    """

    name: str = ""
    title: str = ""
    modes: tuple[str, ...] = ()
    auto_open: bool = True
    priority: int = 100

    def matches(self, context: RightPanelContext) -> bool:
        """Return whether this provider applies to ``context``."""
        return not self.modes or context.mode in self.modes

    @abstractmethod
    def build(self, context: RightPanelContext) -> Widget:
        """Construct the widget mounted inside the right sidebar for ``context``."""

    def update(self, widget: Widget, context: RightPanelContext) -> None:
        """Refresh an already-mounted widget when the active session or its metadata changes."""
        del widget, context

    def on_unmount(self, widget: Widget) -> None:
        """Clean up subscriptions or timers when the right sidebar hides or switches providers."""
        del widget
