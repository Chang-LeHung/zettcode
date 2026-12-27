"""The floating overlay contract for terminal plugins.

A terminal plugin registers an :class:`OverlayProvider` (or ``(name, factory)``) through
``ctx.tui.register_overlay(...)``. The shell builds each registered overlay in ascending :attr:`OverlayProvider.priority`
order when constructing the root widget tree, and mounts the resulting widgets above the main body so they paint last
and receive pointer hits over their cells without hardcoding feature overlays in the shell.
"""

from __future__ import annotations

import inspect
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.tui import Rect, Widget

    from .commands import CommandHost

OVERLAY_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

__all__ = ["OVERLAY_NAME", "CallableOverlayProvider", "OverlayContext", "OverlayProvider"]


def _noop() -> None:
    return None


@dataclass(frozen=True, slots=True)
class OverlayContext:
    """Live layout bounds and shell callbacks passed to an :class:`OverlayProvider`.

    Attributes:
        area: Returns the main conversation/composer rectangle an overlay may float over.
        busy: Returns whether a request or command is currently in flight.
        scroll_target: The widget scroll wheel events over a transparent overlay can forward to.
        request_layout: Ask the shell to re-run layout after overlay visibility or bounds change.
        invalidate: Ask the shell to repaint after overlay state changes.
        host: The owning shell host, when available.
    """

    area: Callable[[], Rect]
    busy: Callable[[], bool]
    scroll_target: Widget | None = None
    request_layout: Callable[[], None] = _noop
    invalidate: Callable[[], None] = _noop
    host: CommandHost | None = None


class OverlayProvider(ABC):
    """Contract for a plugin-supplied floating overlay mounted above the terminal's main body.

    Subclasses declare a unique lowercase :attr:`name` and an integer :attr:`priority` (lower paints earlier; higher
    paints on top). :meth:`build` returns the :class:`~zettcode.tui.Widget` to mount, or ``None`` to skip mounting.

    Note:
        The root container passes the full terminal ``Rect`` into each overlay's ``layout(rect)``; overlay widgets
        must override ``layout(rect)`` to bound ``self.rect`` to their visible footprint (or ``Rect(0, 0, 0, 0)``
        when hidden) so pointer clicks and scrolls outside the overlay fall through to the main body.
    """

    name: str = ""
    priority: int = 100

    @abstractmethod
    def build(self, context: OverlayContext) -> Widget | None:
        """Construct the overlay widget mounted on the root for ``context``, or ``None`` to skip."""


class CallableOverlayProvider(OverlayProvider):
    """Adapter that turns ``ctx.tui.register_overlay(name, factory)`` into an :class:`OverlayProvider`."""

    def __init__(
        self,
        name: str,
        factory: Callable[..., Any],
        *,
        priority: int = 100,
    ) -> None:
        self.name = name
        self.priority = priority
        self._factory = factory
        self._takes_context = _accepts_context(factory)

    def build(self, context: OverlayContext) -> Widget | None:
        """Invoke the registered factory with or without ``context`` according to its signature."""
        widget: Widget | None = self._factory(context) if self._takes_context else self._factory()
        return widget


def _accepts_context(factory: Callable[..., Any]) -> bool:
    """Return whether ``factory`` accepts one positional argument (the :class:`OverlayContext`)."""
    try:
        parameters = list(inspect.signature(factory).parameters.values())
    except (TypeError, ValueError):
        return False
    for parameter in parameters:
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            return True
        if parameter.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            return True
    return False
