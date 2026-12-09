"""Source identity and structured results for :meth:`Sessions.read_history`.

Native messages and external journal events are intentionally not converted into each other: a native branch
can contain compaction summaries, and an external page can start in the middle of a turn or tool call.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.wire import HARNESS_ZETTCODE

from .external_history import HistoryPage

if TYPE_CHECKING:
    from .types import Message


@dataclass(frozen=True, slots=True)
class HistorySource:
    """Local identity, not a vendor resume handle. Omit the workspace to use the client's workspace."""

    session_id: str
    workspace: str | Path | None = None
    harness: str = HARNESS_ZETTCODE

    def __post_init__(self) -> None:
        if isinstance(self.workspace, str) and not self.workspace.strip():
            object.__setattr__(self, "workspace", None)
        if not self.harness:
            object.__setattr__(self, "harness", HARNESS_ZETTCODE)


@dataclass(frozen=True, slots=True)
class NativeHistory:
    """A snapshot of the active native branch, including its compacted messages."""

    messages: tuple[Message, ...]


HistoryRead = NativeHistory | HistoryPage
