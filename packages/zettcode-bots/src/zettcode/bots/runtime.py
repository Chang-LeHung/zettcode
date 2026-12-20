"""Process-shared :class:`~zettcode.sdk.bot_runner.BotCoordinator` accessor for the Bot plugins."""

from __future__ import annotations

import threading

from zettcode.sdk.bot_runner import BotCoordinator

__all__ = [
    "get_bot_coordinator",
    "reset_bot_coordinator",
    "set_bot_coordinator",
]

_LOCK = threading.Lock()
_COORDINATOR: BotCoordinator | None = None


def get_bot_coordinator() -> BotCoordinator:
    """Return the shared in-process :class:`BotCoordinator`, creating it lazily on first use."""
    global _COORDINATOR
    with _LOCK:
        if _COORDINATOR is None:
            _COORDINATOR = BotCoordinator()
        return _COORDINATOR


def set_bot_coordinator(coordinator: BotCoordinator) -> BotCoordinator:
    """Replace the shared in-process :class:`BotCoordinator` (used by tests and custom hosts)."""
    global _COORDINATOR
    with _LOCK:
        _COORDINATOR = coordinator
        return coordinator


def reset_bot_coordinator() -> None:
    """Reset the shared :class:`BotCoordinator` so the next lookup constructs a fresh instance."""
    global _COORDINATOR
    with _LOCK:
        _COORDINATOR = None
