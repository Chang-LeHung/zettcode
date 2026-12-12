"""The relay's delivery contract for a conversation started by the terminal shell."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from zettcode.engine.delivery import Delivery

if TYPE_CHECKING:
    from zett_agent.messages import UserMessage


class ForegroundDelivery(Delivery):
    """Only the shell can start these turns, draining the queue when its busy flag clears."""

    @property
    def busy(self) -> bool:
        return False  # The starter checks the shell's busy flag itself.

    def steer(self, message: str | UserMessage) -> str | None:
        return None

    def when_idle(self, callback: Callable[[], None]) -> Callable[[], None]:
        callback()
        return lambda: None
