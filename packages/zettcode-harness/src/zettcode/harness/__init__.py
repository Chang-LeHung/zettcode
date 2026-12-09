"""Host-neutral contract for external agent conversations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True, slots=True)
class Image:
    media_type: str
    data: str  # Base64.


@dataclass(frozen=True, slots=True)
class Prompt:
    text: str
    images: tuple[Image, ...] = ()


@dataclass(frozen=True, slots=True)
class ToolResult:
    text: str
    error: bool = False


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    schema: dict[str, object]
    call: Callable[[Mapping[str, object]], Awaitable[ToolResult]]


@dataclass(frozen=True, slots=True)
class OpenOptions:
    session_id: str
    workspace: Path
    model: str | None = None
    instructions: str | None = None
    resuming: bool = False
    resume_handle: str | None = None
    tools: tuple[Tool, ...] = ()
    # The host recorded at least one submitted turn. Do not silently replace lost vendor state.
    has_turns: bool = False


@dataclass(frozen=True, slots=True)
class AssistantText:
    text: str


@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, object]  # JSON-compatible values.


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    call_id: str
    text: str | None
    error: bool = False


FailureKind = Literal[
    "unavailable", "authentication", "permission", "quota", "rate_limit", "configuration", "connection", "unknown"
]


class HarnessUnavailable(RuntimeError):
    """The adapter cannot open or safely continue this conversation."""

    def __init__(self, kind: FailureKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True, slots=True)
class TurnEnd:
    text: str | None = None
    error: str | None = None
    error_kind: FailureKind | None = None
    interrupted: bool = False
    # This result is complete, but the vendor connection cannot accept another turn.
    conversation_closed: bool = False


TurnEvent = AssistantText | ToolCall | ToolOutcome | TurnEnd


class Conversation(ABC):
    """One open conversation. Only one turn may run at once.

    A turn has exactly one terminal event, emitted last. An exception or missing terminal event poisons the stream.
    After requesting an interrupt, the host must wait for both its acknowledgement and the turn's terminal event
    before starting another turn. Closing a conversation never deletes its vendor state.

    Tool call IDs are unique within a turn. A ToolOutcome follows its matching ToolCall at most once.
    A call without an outcome is unconfirmed, even if the turn has a terminal event.
    """

    @property
    @abstractmethod
    def resume_handle(self) -> str | None:
        """Opaque vendor state reference, independent of the host session id."""

    @abstractmethod
    def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        """Send a prompt and read visible events until the terminal event."""

    async def interrupt(self) -> None:
        """Request interruption concurrently with the current turn, if supported."""
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class Capabilities:
    resume: bool = False
    select_model: bool = False
    interrupt_timeout: float | None = None


class Harness(ABC):
    id: str
    title: str
    capabilities: Capabilities

    @abstractmethod
    def open(self, options: OpenOptions) -> AbstractAsyncContextManager[Conversation]:
        """Open and close the vendor connection in the caller's task."""
