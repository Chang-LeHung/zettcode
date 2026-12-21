"""Process-shared :class:`~zettcode.sdk.bot_runner.BotCoordinator` accessor for the Bot plugins.

Delegates directly to :func:`zettcode.sdk.bot_runner.get_default_coordinator` so the TUI plugin, agent extension,
plain ``/bot`` command, and ``zettcode-server`` Runner always operate on the exact same coordinator instance.
"""

from __future__ import annotations

from zettcode.sdk.bot_runner import (
    BotCoordinator,
    get_default_coordinator,
    reset_default_coordinator,
    set_default_coordinator,
)

__all__ = [
    "get_bot_coordinator",
    "reset_bot_coordinator",
    "set_bot_coordinator",
]


def get_bot_coordinator() -> BotCoordinator:
    """Return the shared in-process :class:`BotCoordinator`."""
    return get_default_coordinator()


def set_bot_coordinator(coordinator: BotCoordinator) -> BotCoordinator:
    """Replace the shared in-process :class:`BotCoordinator`."""
    return set_default_coordinator(coordinator)


def reset_bot_coordinator() -> None:
    """Reset the shared in-process :class:`BotCoordinator`."""
    reset_default_coordinator()
