"""The shell snapshot and segment types a plugin draws against.

A segment builder is called once per paint with a :class:`ShellContext`: a
snapshot of everything the shell's own rows read, grouped by what it describes
(``session``, ``model``, ``activity``, ``display``) with the resolved ``config``
beside them. The same module carries the segment types a plugin registers, so a
builder and what it registers are described in one place.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypeAlias

from zettcode._compat import StrEnum

if TYPE_CHECKING:  # pragma: no cover - annotations only, so the imports stay lazy
    from pathlib import Path

    from zettcode.config import ZettCodeConfig
    from zettcode.sdk.types import ModelInfo, Usage
    from zettcode.tui import TextLine, Theme

    from .rows import Row


#: Which row a plugin draws into: the header above the transcript, or the
#: status line under the composer.
UiRegion: TypeAlias = Literal["header", "status"]

#: Which side of a row a segment gathers on. A plugin never chooses it: the
#: registration method it calls, or the builtin segment it replaces, does.
UiSide: TypeAlias = Literal["left", "right"]

#: What one segment paints: a styled line, a plain string, a :class:`~zettcode.plugin_api.rows.Row` of
#: named parts the reader may switch off, or nothing. The alias quotes its members because
#: :class:`TextLine` is imported only for the checker; an alias evaluates eagerly, so the names must stay strings.
UiSegmentValue: TypeAlias = "TextLine | Row | str | None"

#: What a builder returns: a value, or ``(value, override)`` when the segment
#: wants its side to itself. With ``override`` the segments registered before it
#: are dropped for that paint, so the side shows this segment (and anything
#: registered after it) instead of what the builtins put there.
UiBuilderResult: TypeAlias = "UiSegmentValue | tuple[UiSegmentValue, bool]"

#: One plugin-drawn segment: the callable that paints it.
UiBuilder: TypeAlias = Callable[["ShellContext"], UiBuilderResult]

#: Optional cache-key selector for a UI segment: returns a hashable snapshot key, or ``None`` to opt out of caching.
UiCacheKey: TypeAlias = Callable[["ShellContext"], object]


@dataclass(frozen=True, slots=True)
class SessionState:
    """Which conversation the shell is showing.

    Attributes:
        id: Active session identity.
        title: Stored session title, or ``None`` before the first reply.
        name: Title to show, falling back to ``"New session"``.
        workspace: Workspace directory the agent runs in.
        handle: The name other sessions address this one by with ``@``, or ``""`` when messaging is off or
            the session is not registered yet.
    """

    id: str
    title: str | None
    name: str
    workspace: Path
    handle: str = ""
    #: Active external harness id (e.g. ``"claude-code"``, ``"codex"``, ``"agy"``), or ``""`` for native.
    harness: str = ""


@dataclass(frozen=True, slots=True)
class ModelState:
    """What the next request will ask for.

    Attributes:
        config: The active model, with its id, display name, context window, and
            multimodal flag; ``None`` on a machine with no model configured yet,
            where ``name`` is empty, ``efforts`` is empty, and anything that needs
            a window has none to measure against.
        name: Display name, the short form of ``config.name``.
        effort: Reasoning effort as its string value.
        efforts: Every reasoning level the runtime accepts, cheapest first.
    """

    config: ModelInfo | None
    name: str
    effort: str
    efforts: tuple[str, ...]


class Activity(StrEnum):
    """What the shell is doing between requests, as the status line words it."""

    READY = "ready"
    RUNNING = "running"


@dataclass(frozen=True, slots=True)
class ActivityState:
    """What the agent is doing right now, and what it has spent.

    Attributes:
        busy: Whether a turn or a command is in flight.
        status: The shell's own state next to the activity glyph.
        note: One-off text that takes the status word's place, such as the
            running command's name or ``"copied 12 characters"``; ``None``
            shows the status word itself.
        auto_shell: Whether shell commands are approved for the rest of the run.
            ``True`` exactly when ``permission`` is ``"full"``; kept for plugins
            written before the other levels existed.
        usage: Cumulative token counters for the active session.
        tasks: The session's plan as ``(status, content)`` pairs, empty when the
            model has not published one.
        frame: Animation frame counter; it advances only while something is
            busy, which is what a plugin animates against.
        permission: How much of the shell may run unasked: ``"deny"``, ``"ask"``,
            ``"safe"``, or ``"full"``.
        self_compact: Whether the model may compact its own context in this session.
    """

    busy: bool
    status: Activity
    note: str | None
    auto_shell: bool
    usage: Usage
    tasks: tuple[tuple[str, str], ...]
    frame: int
    permission: str = "ask"
    self_compact: bool = False
    #: External foreground measurements; unlike native Usage, missing counters are not zero.
    external_usage: tuple[int | None, int | None, float | None] | None = None
    #: External foreground mode badge (e.g. Codex sandbox/collaboration mode), shown in the status ``mode`` slot.
    external_mode: str = ""
    #: External foreground cumulative ``(input_tokens, output_tokens)``, when reported by the adapter.
    external_tokens: tuple[int | None, int | None] | None = None
    #: External foreground measured generation speed in output tokens per second, when reported.
    external_speed: float | None = None

    @property
    def label(self) -> str:
        """Return the word the status line shows: the note, else the state."""
        return self.note or self.status


@dataclass(frozen=True, slots=True)
class DisplayState:
    """The terminal and the palette a shell row is drawn into.

    Attributes:
        theme: Active palette, so a plugin styles with the same colours as the
            rest of the shell instead of hardcoding its own.
        width: Current terminal width in columns.
        height: Current terminal height in rows.
        screen: Name of the topmost screen (``"main"``, ``"page"``, ``"toast"``),
            so a plugin can tell an overlay from the composer.
        scrolled_up: Whether the transcript is showing history rather than the
            newest line, which is what the "back to bottom" badge tracks.
    """

    theme: Theme
    width: int
    height: int
    screen: str
    scrolled_up: bool


@dataclass(frozen=True, slots=True)
class ShellContext:
    """What a plugin reads when it draws one header or status row.

    The state is rebuilt for every paint, so a builder always sees the current
    session, model, counters, and terminal size; it is a snapshot, not a
    subscription. It is deliberately everything the shell's own rows read —
    a plugin should not have to guess at the shell's state to draw beside it —
    grouped so a builder names the part it wants instead of one long field list.

    Attributes:
        config: Resolved settings the runtime was built from.
        session: The conversation on screen.
        model: What the next request will ask for.
        activity: What the agent is doing and what it has spent.
        display: The terminal, palette, and scroll position it draws into.
    """

    config: ZettCodeConfig
    session: SessionState
    model: ModelState
    activity: ActivityState
    display: DisplayState


@dataclass(frozen=True, slots=True)
class UiSegment:
    """One named piece of a shell row.

    Attributes:
        name: Identity within its row. Registering a segment under a name that
            already exists replaces that one in place, which is how a plugin
            takes a slot over from the builtin rows.
        builder: Called once per paint with the current :class:`ShellContext`.
        cache_key: Optional callable ``(ShellContext) -> Hashable | None`` declaring the
            inputs that determine this segment's rendered output. When every segment on a bar
            side supplies a ``cache_key`` returning a non-``None`` hashable key, the shell
            reuses the painted line across unchanged frames instead of calling ``builder``.
    """

    name: str
    builder: UiBuilder
    cache_key: UiCacheKey | None = None


@dataclass(frozen=True, slots=True)
class TurnContext:
    """What a request came to, for the items of the line it ends on.

    Attributes:
        label: How the request ended, as the line's first word: ``Processed``, ``Stopped``, ``Failed``, or
            ``Continued`` for a ``/continue``.
        seconds: Wall time of the request.
        clock: The time of day it ended, as ``HH:MM``.
        usage: What the request spent: the session's usage after it, less before it.
        tools: Tool calls the request made.
        failed_tools: How many of them failed.
    """

    label: str
    seconds: float
    clock: str
    usage: Usage
    tools: int = 0
    failed_tools: int = 0


#: Called once when a request ends with its :class:`TurnContext`; returns the item's text, or nothing to leave it out.
TurnBuilder: TypeAlias = Callable[[TurnContext], "str | None"]


@dataclass(frozen=True, slots=True)
class TurnSegment:
    """One named item of the line a request ends on.

    Attributes:
        name: Identity, and the switch it has in ``[statusline]`` and ``/statusline``; it starts with ``turn-``.
            Registering a segment under a name that exists replaces that one in place.
        summary: One line saying what it shows, for the ``/statusline`` panel.
        builder: Called once per request with a :class:`TurnContext`.
    """

    name: str
    summary: str
    builder: TurnBuilder


@dataclass(frozen=True, slots=True)
class UiRow:
    """One shell row: its two sides, each painted left to right.

    The sides are the shell's frame, not a plugin's choice; ``left`` is drawn at
    the left edge and ``right`` flush to the right, with ``StatusBar`` settling
    which one wins when the terminal is narrow.
    """

    region: UiRegion
    left: tuple[UiSegment, ...] = ()
    right: tuple[UiSegment, ...] = ()
