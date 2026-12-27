"""The composer-slot contract for terminal plugins.

A terminal plugin registers a :class:`ComposerSlotProvider` (or ``(name, factory)``) through
``ctx.tui.register_composer_slot(...)``. The shell builds each registered slot in ascending
:attr:`ComposerSlotProvider.priority` order and mounts the resulting widgets directly above the composer in the
main conversation pane without hardcoding feature panels in the shell.
"""

from __future__ import annotations

import inspect
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.tui import Widget

    from .commands import CommandHost

COMPOSER_SLOT_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

__all__ = [
    "COMPOSER_SLOT_NAME",
    "CallableComposerSlotProvider",
    "ComposerSlotContext",
    "ComposerSlotProvider",
]


def _noop() -> None:
    return None


@dataclass(frozen=True, slots=True)
class ComposerSlotContext:
    """Live shell callbacks handed to a :class:`ComposerSlotProvider`.

    Attributes:
        request_layout: Ask the shell to re-run layout after slot height or visibility changes.
        invalidate: Ask the shell to repaint after slot state changes.
        host: The owning shell host, when available.
    """

    request_layout: Callable[[], None] = _noop
    invalidate: Callable[[], None] = _noop
    host: CommandHost | None = None


class ComposerSlotProvider(ABC):
    """Contract for a plugin-supplied widget mounted above the composer in the main pane.

    Subclasses declare a unique lowercase slug :attr:`name` and an integer :attr:`priority` (lower mounts higher,
    closer to the transcript; higher mounts closer to the composer). :meth:`build` returns the
    :class:`~zettcode.tui.Widget` to mount, or ``None`` to skip mounting.

    Mounted widgets should expose ``preferred_height() -> int`` (or ``preferred_height(width: int) -> int``) or
    implement :meth:`~zettcode.tui.Widget.measure` returning height ``0`` when hidden so collapsed slots take no
    vertical space.
    """

    name: str = ""
    priority: int = 100

    @abstractmethod
    def build(self, context: ComposerSlotContext) -> Widget | None:
        """Construct the widget mounted above the composer for ``context``, or ``None`` to skip."""


class CallableComposerSlotProvider(ComposerSlotProvider):
    """Adapter that turns ``ctx.tui.register_composer_slot(name, factory)`` into a :class:`ComposerSlotProvider`."""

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

    def build(self, context: ComposerSlotContext) -> Widget | None:
        """Invoke the registered factory with or without ``context`` according to its signature."""
        widget: Widget | None = self._factory(context) if self._takes_context else self._factory()
        return widget


def _accepts_context(factory: Callable[..., Any]) -> bool:
    """Return whether ``factory`` accepts one positional argument (the :class:`ComposerSlotContext`)."""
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
