"""The left-sidebar section contract for terminal plugins.

A terminal plugin registers a :class:`SidebarSectionProvider` through
``ctx.tui.register_sidebar_section(...)``. The left sidebar renders each registered section in ascending
:attr:`SidebarSectionProvider.priority` order above the built-in ``WORKSPACES`` tree, and omits any section
whose provider is not registered (for example, disabling ``bots-ui`` removes the ``BOTS`` section completely).
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from .commands import CommandHost

SIDEBAR_SECTION_ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

#: Section identifiers owned by the core sidebar that a plugin cannot claim.
RESERVED_SIDEBAR_SECTIONS = frozenset({"workspaces"})

__all__ = [
    "RESERVED_SIDEBAR_SECTIONS",
    "SIDEBAR_SECTION_ID",
    "SidebarSectionContext",
    "SidebarSectionItem",
    "SidebarSectionProvider",
]


def _noop() -> None:
    return None


@dataclass(frozen=True, slots=True)
class SidebarSectionItem:
    """One item row rendered inside a plugin-supplied left-sidebar section.

    Attributes:
        id: Stable item identifier unique within its section.
        label: Primary display text for the row.
        badge: Optional compact right-side badge (e.g. a running counter).
        icon: Optional leading icon glyph; defaults to a status glyph when omitted.
        active: Whether this item represents the currently active conversation/target.
        pinned: Whether this item is pinned to the top of its section.
        status: Live activity indicator state for the item.
        secondary: Optional muted right-side metadata shown when width allows.
        workspace: Optional associated workspace directory.
    """

    id: str
    label: str
    badge: str = ""
    icon: str = ""
    active: bool = False
    pinned: bool = False
    status: Literal["idle", "working", "attention", "unread"] = "idle"
    secondary: str = ""
    workspace: Path | None = None


@dataclass(frozen=True, slots=True)
class SidebarSectionContext:
    """Live shell and sidebar callbacks handed to a :class:`SidebarSectionProvider`.

    Attributes:
        request_refresh: Ask the sidebar to repaint after provider state changes.
        host: The owning shell host, when mounted inside a terminal shell.
    """

    request_refresh: Callable[[], None] = _noop
    host: CommandHost | None = None


class SidebarSectionProvider(ABC):
    """Contract for a plugin-supplied collapsible section in the terminal's left sidebar.

    Subclasses declare a unique lowercase slug :attr:`id`, a non-empty display :attr:`title`, and an integer
    :attr:`priority` (lower renders higher in the sidebar, above ``WORKSPACES``).

    Plugins supply rows via :meth:`items` and opt into interactive actions by overriding :attr:`can_create`,
    :attr:`can_edit`, :attr:`can_delete`, :attr:`can_pin`, and their matching ``on_*`` callbacks.
    """

    id: str = ""
    title: str = ""
    priority: int = 100
    icon: str = ""
    empty_action_label: str = ""

    @abstractmethod
    def items(self) -> Sequence[SidebarSectionItem]:
        """Return the ordered items currently displayed inside this section."""

    @property
    def can_create(self) -> bool:
        """Whether the section header offers a ``+`` / ``n`` create action."""
        return False

    @property
    def can_edit(self) -> bool:
        """Whether pressing ``e`` on an item row invokes :meth:`on_edit`."""
        return False

    @property
    def can_delete(self) -> bool:
        """Whether pressing ``d`` or ``Delete`` on an item row invokes :meth:`on_delete`."""
        return False

    @property
    def can_pin(self) -> bool:
        """Whether pressing ``p`` on an item row invokes :meth:`on_toggle_pin`."""
        return False

    def on_activate(self, item_id: str, context: SidebarSectionContext) -> None:
        """Handle clicking or pressing ``Enter`` on ``item_id``."""
        del item_id, context

    def on_new(self, context: SidebarSectionContext) -> None:
        """Handle clicking ``+`` or pressing ``n`` to create a new item in this section."""
        del context

    def on_edit(self, item_id: str, context: SidebarSectionContext) -> None:
        """Handle pressing ``e`` on ``item_id``."""
        del item_id, context

    def on_delete(self, item_id: str, context: SidebarSectionContext) -> None:
        """Handle pressing ``d`` or ``Delete`` on ``item_id``."""
        del item_id, context

    def on_toggle_pin(self, item_id: str, context: SidebarSectionContext) -> None:
        """Handle pressing ``p`` on ``item_id``."""
        del item_id, context

    def on_refresh(self, context: SidebarSectionContext) -> None:
        """Called when the sidebar attaches or requests a refresh for this section."""
        del context
