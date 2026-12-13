"""The things a message from another session, and the session itself, carry that the broker and the application share.

The broker carries a message and a roster of sessions; the application stores and draws one and completes names from
the other. Both need to say how a message arrived (``via``), carry a picture for a direct message, and describe a
session as the roster lists it. The words, the picture and the roster shape live here — a leaf with no imports of ours
— so the broker can speak them without importing the message type, which pulls in the agent runtime.
"""

from __future__ import annotations

import base64
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import asdict, dataclass

#: How a message reached its recipient: a reader typed it into another session, an agent used its tool, or it came
#: from something that is not a ZettCode session at all. The broker speaks the same words when it carries one, so a
#: relayed message and the wire cannot drift apart.
VIA_USER = "user"
VIA_AGENT = "agent"
VIA_EXTERNAL = "external"

# Harness identifies the program running the session, not its broker permissions.
HARNESS_ZETTCODE = "zettcode"
HARNESS_CLAUDE_CODE = "claude-code"


def cache_hit_fraction(value: object) -> float | None:
    """Accept a measured cache share, including zero; ignore invalid or missing optional metadata."""
    if (type(value) is int or type(value) is float) and 0 <= value <= 1:
        return float(value)
    return None


@dataclass(frozen=True, slots=True)
class SessionCache:
    """Main-conversation cache accounting, independent of the selected transcript branch.

    Only calls with both counters enter the token sums. ``observed_calls`` also counts completed calls
    without a usable measurement; ``from_start`` is false when earlier coverage is unknown.
    """

    read_tokens: int = 0
    input_tokens: int = 0
    measured_calls: int = 0
    observed_calls: int = 0
    from_start: bool = False
    # External protocols may report coverage per prompt turn or only an aggregate thread snapshot.
    scope: str = "call"

    @property
    def rate(self) -> float | None:
        """The weighted cache-hit rate, or None when there was no measured input."""
        return self.read_tokens / self.input_tokens if self.input_tokens else None

    def to_wire(self) -> dict[str, int | bool | str]:
        """Return the bounded summary, not the old single-call ratio."""
        data = asdict(self)
        if self.scope == "call":
            data.pop("scope")
        return data

    @classmethod
    def from_wire(cls, raw: object) -> SessionCache | None:
        """Ignore broken or absent optional accounting without dropping the enclosing record."""
        if not isinstance(raw, Mapping):
            return None
        read, sent, measured, observed = (
            raw.get(key) for key in ("read_tokens", "input_tokens", "measured_calls", "observed_calls")
        )
        if not (type(read) is type(sent) is type(measured) is type(observed) is int):
            return None
        from_start = raw.get("from_start")
        scope = raw.get("scope", "call")
        if (
            type(from_start) is not bool
            or not isinstance(scope, str)
            or scope not in ("call", "turn", "thread")
            or not 0 <= read <= sent <= 2**53 - 1
            or not 0 <= measured <= min(observed, sent)
            or observed > 2**53 - 1
            or (scope == "thread" and (measured or observed))
            or (scope != "thread" and bool(measured) != bool(sent))
        ):
            return None
        return cls(read, sent, measured, observed, from_start, scope)


@dataclass(frozen=True, slots=True)
class BranchCache:
    """Cache counters from the cumulative usage the status line reads.

    The distinct wire shape is intentional: neither a last-call percentage nor a #453 lifetime tally describes
    the selected branch. Older readers do not mistake this for a lifetime tally, even when all calls reported.
    """

    cache_read_tokens: int = 0
    input_tokens: int = 0
    requests: int = 0
    cache_reported: bool = True

    @property
    def rate(self) -> float | None:
        """Return the share when the counted calls measured their cache reads and there was input."""
        return branch_cache_rate(self.cache_read_tokens, self.input_tokens, self.cache_reported)

    def to_wire(self) -> dict[str, int | bool]:
        """Return the compact status-line counters."""
        return asdict(self)

    @classmethod
    def from_wire(cls, raw: object) -> BranchCache | None:
        """Read only the active-branch shape, not older cache fields or partially reported counters."""
        if not isinstance(raw, Mapping):
            return None
        read, sent, requests, reported = (
            raw.get(key) for key in ("cache_read_tokens", "input_tokens", "requests", "cache_reported")
        )
        if not (type(read) is type(sent) is type(requests) is int and type(reported) is bool):
            return None
        if not (0 <= read <= sent <= 2**53 - 1 and 0 <= requests <= 2**53 - 1 and (requests or not sent)):
            return None
        return cls(read, sent, requests, reported)


def branch_cache_rate(read: int, sent: int, reported: bool) -> float | None:
    """One cache-share rule for replay, SDK usage, the status line, and Hub."""
    return read / sent if reported and sent else None


class RosterPeer(ABC):
    """Another session as completion and addressing read it.

    The broker's roster entry and the SDK's plain ``Peer`` are the same shape on opposite sides of the application;
    both inherit this, so a caller can name one type without either side importing the other. The properties are
    satisfied by the slotted dataclass fields both classes define.
    """

    __slots__ = ()

    @property
    @abstractmethod
    def session_id(self) -> str:
        """The session's id."""

    @property
    @abstractmethod
    def handle(self) -> str:
        """The word that follows an ``@`` to address it."""

    @property
    @abstractmethod
    def workspace(self) -> str:
        """The directory it works in."""

    @property
    @abstractmethod
    def title(self) -> str:
        """What the session is about, as its reader would call it."""

    @property
    @abstractmethod
    def status(self) -> str:
        """``idle`` or ``working``."""

    @property
    def work_started_at(self) -> float | None:
        """Epoch seconds when the current turn began, or ``None`` when unknown or idle."""
        return None

    @property
    def started_at(self) -> float | None:
        """Epoch seconds when the reporting client started, or ``None`` for legacy peers."""
        return None

    @property
    def harness(self) -> str:
        """The harness running the peer, independently of its broker permissions."""
        return HARNESS_ZETTCODE

    @property
    def model(self) -> str | None:
        """The model the peer reports, if known."""
        return None

    @property
    def context_tokens(self) -> int | None:
        """The peer's last measured context count, if known."""
        return None

    @property
    def context_window(self) -> int | None:
        """The context window the peer reports, if known."""
        return None


@dataclass(frozen=True, slots=True)
class ImageData:
    """One picture a message carries: its media type and the encoded file (not decoded pixels)."""

    media_type: str
    data: bytes

    def to_wire(self) -> dict[str, str]:
        """Return the picture as a line carries it: the media type and the file in base64."""
        return {"media_type": self.media_type, "data": base64.b64encode(self.data).decode("ascii")}
