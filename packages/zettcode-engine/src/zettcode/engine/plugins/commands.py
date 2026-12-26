"""The commands a plugin may offer that say nothing about a front end.

A plugin registers a *plain* command on :attr:`~zettcode.engine.plugins.context.PluginContext.commands` when the
result is text: a paragraph to show and a one-line remark, or a request to start a turn. No widget, no page, no question put to a person — those
belong to the terminal, which registers its own kind of command on ``ctx.tui`` (see
:class:`zettcode.app.plugins.groups.TuiGroups`). Keeping the two apart is what lets a command be shown by a front end
that has no terminal: the handler cannot reach for a shell it will not have.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

from zettcode.session_mode import MODE_BOT, MODE_GENERAL, normalize_session_mode

__all__ = [
    "CommandGroups",
    "PlainCommand",
    "PlainCommandContext",
    "PlainCommandHost",
    "PlainCommandResult",
    "PlainHandler",
    "TextCommandResult",
    "TurnCommandResult",
]


class PlainCommandHost(ABC):
    """What a front end offers a plain command that acts on the session rather than answering text.

    A command that only answers text needs nothing but its argument; one that acts on the conversation — compact it,
    name it, write it out, list who is here or what a recorded session did — says so here, and the front end that runs
    it supplies it. A front end with no host runs the command and the command answers that it cannot (see
    :class:`PlainCommandContext`). What a handler raises is the front end's to report: a busy or locked session and a
    refused argument keep the meaning the rest of the API gives them, so a host must not turn a failure into an answer.
    """

    @property
    @abstractmethod
    def locked(self) -> bool:
        """Whether another process holds the session, so a turn cannot start in it."""

    @property
    @abstractmethod
    def session_id(self) -> str:
        """The conversation the command runs in."""

    @property
    @abstractmethod
    def workspace(self) -> Path:
        """The directory the session works in, for a command that writes a file there."""

    @abstractmethod
    async def hub(self) -> Mapping[str, object]:
        """Return who is connected, the daemons recorded here, and the broker's message edges, as JSON-like data.

        The snapshot has ``you`` (the reader's session id), ``sessions`` (``session_id``, ``handle``, ``title``,
        ``workspace``, ``status``, ``kind``), ``daemons`` (``session_id``, ``name``, ``title``, ``workspace``,
        ``status``), ``edges`` (``a``, ``b``, ``count``) and ``error`` (a sentence when the graph could not be read,
        empty otherwise).
        """

    @abstractmethod
    async def compact(self) -> str:
        """Compact the conversation now, and say in one line what happened."""

    @abstractmethod
    async def title(self, name: str | None) -> str:
        """Read the session's title, or set it when ``name`` is given, and say what it is now."""

    @abstractmethod
    async def export(self, path: str | None) -> str:
        """Write the session to a file, and say where it went."""


@dataclass(frozen=True, slots=True)
class PlainCommandContext:
    """What a plain command's handler is handed.

    Attributes:
        argument: The words typed after the command's name.
        level: The shell level the session is running at (``deny``, ``ask``, ``safe`` or ``full``), filled by the
            front end that runs the command. A command that decides what to ask the model says it in these terms
            rather than reaching for a shell it may not have.
    """

    argument: str = ""
    level: str = "ask"
    #: The session, for a command that acts on it; ``None`` when the front end running it has no such reach, and the
    #: command then says so rather than failing.
    host: PlainCommandHost | None = None
    #: Active session mode (e.g. ``"general"`` or ``"bot"``) when invoked from a session-aware front end.
    mode: str = MODE_GENERAL
    #: Owning Bot id when ``mode == "bot"``, else ``None``.
    bot_id: str | None = None


@dataclass(frozen=True, slots=True)
class TextCommandResult:
    """Words: Markdown for the conversation, an optional document, and a one-line remark.

    ``message`` is what the conversation keeps, as before. ``markdown`` is a document for the front end to show on its
    own — the terminal opens it as a page, the editor as a preview — for an answer too long to sit between two turns
    or one a reader means to read rather than scroll past. It is a new field and not a new result type, so a front end
    that predates it still runs the command and still shows ``message``.

    Attributes:
        message: Markdown added to the conversation.
        notification: A one-line remark, as a toast.
        markdown: A Markdown document shown by the front end in its own view; empty when there is none.
    """

    message: str = ""
    notification: str = ""
    markdown: str = ""


@dataclass(frozen=True, slots=True)
class TurnCommandResult:
    """A request to start rather than an answer: the text the model reads, and what the reader sees for it.

    A command that is a preset for a turn — `/code-review` is the first — says so by returning this. The front end
    that ran the command starts the turn with ``prompt``; ``shown`` is the short form the conversation keeps, which is
    what the reader typed.

    Attributes:
        prompt: What the model reads.
        shown: What the conversation keeps, when it is not ``prompt``.
        notification: A one-line remark, as a toast.
        cache: How the turn may use the provider's prompt cache: ``"read"`` for a one-off whose answer nobody will
            follow, ``"read_write"`` to extend the cached prefix, ``"off"`` for no directive at all. Empty leaves the
            front end's own default, which is ``"read_write"`` for a turn.
    """

    prompt: str
    shown: str = ""
    notification: str = ""
    cache: str = ""


#: What a plain command's handler answers with. A failure is not a third case: it raises ``ValueError``, which every
#: front end already reports as the command's error line.
PlainCommandResult: TypeAlias = TextCommandResult | TurnCommandResult


#: A plain command's handler: sync or async, and it never needs a UI.
PlainHandler: TypeAlias = Callable[[PlainCommandContext], Awaitable[PlainCommandResult] | PlainCommandResult]


@dataclass(frozen=True, slots=True)
class PlainCommand:
    """One registered plain command: the name typed, the summary shown, and what runs it.

    ``when_busy`` is what a front end does with the command while a request is in flight (``"refuse"``,
    ``"queue"``, ``"now"`` or ``"prompt"``), and ``subcommands`` are the words it takes first, for a menu that offers
    them. ``"prompt"`` means the handler synchronously builds a :class:`TurnCommandResult` without side effects,
    so the front end can use it either as steering or as a new turn.
    """

    name: str
    summary: str
    handler: PlainHandler
    when_busy: str = "refuse"
    subcommands: tuple[object, ...] = ()
    modes: tuple[str, ...] = ()
    #: Whether this command is also exposed when an external harness is active (default False).
    external_visible: bool = False

    def matches_mode(self, mode: str) -> bool:
        """Return whether this command is available in ``mode``."""
        return not self.modes or mode in self.modes


class CommandGroups:
    """The plain commands one plugin offers, kept in registration order and unique by name."""

    def __init__(self) -> None:
        self._commands: dict[str, PlainCommand] = {}

    @property
    def commands(self) -> tuple[PlainCommand, ...]:
        """Return the commands registered so far, in registration order."""
        return tuple(self._commands.values())

    def register(
        self,
        name: str,
        summary: str,
        handler: PlainHandler,
        *,
        when_busy: str = "refuse",
        subcommands: tuple[object, ...] = (),
        modes: Sequence[str] = (),
        external_visible: bool = False,
    ) -> PlainCommand:
        """Add one command that any front end can run.

        Args:
            name: The way it is typed, with its leading slash (``"/usage"``).
            summary: One line for the command list.
            handler: Runs with a :class:`PlainCommandContext` and returns a :class:`PlainCommandResult`.
            when_busy: What a front end does when it is typed while a request is in flight.
            subcommands: The words it takes first, offered by a menu that has one.
            modes: Optional session modes (e.g. ``("bot",)``) in which this command is offered.
            external_visible: Whether to also expose this command inside external harness sessions (default False).

        Raises:
            ValueError: When the name or the summary is blank, or the name is already taken.
        """
        command = name.strip()
        if not command or not command.startswith("/"):
            raise ValueError(f"A command is typed with a leading slash, not {name!r}")
        if not summary.strip():
            raise ValueError(f"Command {command} needs a summary")
        if command in self._commands:
            raise ValueError(f"Command already registered: {command}")
        norm_modes = tuple(normalize_session_mode(m) for m in modes) if modes else ()
        registered = PlainCommand(
            command,
            summary.strip(),
            handler,
            when_busy,
            tuple(subcommands),
            norm_modes,
            external_visible=bool(external_visible),
        )
        self._commands[command] = registered
        return registered

    def register_bot_command(
        self,
        name: str,
        summary: str,
        handler: PlainHandler,
        *,
        when_busy: str = "refuse",
        subcommands: tuple[object, ...] = (),
        external_visible: bool = False,
    ) -> PlainCommand:
        """Register a plain slash command scoped exclusively to ``mode="bot"`` sessions."""
        return self.register(
            name,
            summary,
            handler,
            when_busy=when_busy,
            subcommands=subcommands,
            modes=(MODE_BOT,),
            external_visible=external_visible,
        )
