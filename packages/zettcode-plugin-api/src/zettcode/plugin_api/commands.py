"""Slash commands shared by the application and coding agent."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeAlias

from zettcode.plugin_api.entries import ThinkingEntry
from zettcode.registry import Provider
from zettcode.tui import Host, Widget

from .subcommand import Subcommand, _normalized_modes

#: Screen name used for a modal page a command presented above the conversation.
PAGE_SCREEN = "page"

if TYPE_CHECKING:  # pragma: no cover - annotations only; the agent and the config are not imported by this module
    from zettcode.engine.core import ZettCodeEngine
    from zettcode.engine.plugins.commands import TurnCommandResult
    from zettcode.sdk.client import Client
    from zettcode.sdk.history import HistoryRead
    from zettcode.sdk.types import ModelInfo
    from zettcode.session_mode import BotRole


class CommandUi(ABC):
    """The surfaces a command may write to while it runs.

    A handler used to describe everything it wanted to show in the
    :class:`CommandResult` it returned, which meant a long command could not say
    anything until it finished. With this it can report as it goes — a heading
    before the slow part, a failure the moment one happens — and still return a
    result for whatever is left to do (a page to open, a re-layout).
    """

    @abstractmethod
    def markdown(self, text: str) -> None:
        """Append Markdown to the transcript, parsed like an answer."""

    @abstractmethod
    def notice(self, text: str) -> None:
        """Append a muted one-line remark."""

    @abstractmethod
    def error(self, text: str) -> None:
        """Append a one-line failure, painted as an error."""

    @abstractmethod
    def notify(self, text: str, *, level: str = "info") -> None:
        """Show a one-off toast, replacing any that is still on screen."""


class CommandAgent(ABC):
    """What a command may read of the application agent, without importing the terminal that implements it.

    A command needs to know which session it is in and where that session works; the rest of the agent is the
    shell's, and naming it here would put the terminal above the package every plugin depends on.
    """

    @property
    @abstractmethod
    def session_id(self) -> str:
        """Return the session this shell is working in."""

    @property
    @abstractmethod
    def workspace(self) -> Path:
        """Return the directory the session works in."""

    #: Set once when the agent is built. It stays a plain attribute because the engine's `AgentBase` declares it
    #: that way; a property here would need the agent to expose a backer, which is not this contract's to arrange.
    #: A command reads it and does not assign it.
    runtime: ZettCodeEngine

    @abstractmethod
    def require_session(self) -> None:
        """Refuse to go on when the active session is another process's.

        Raises:
            SessionLocked: The lock is not held, which the shell shows as a line in the conversation.
        """


class CommandTranscript(ABC):
    """What a command may add to the conversation: a note, an error, or a row of Markdown."""

    @abstractmethod
    def notice(self, text: str) -> object:
        """Add a line that says something happened."""

    @abstractmethod
    def error(self, text: str) -> object:
        """Add a line that says something failed."""

    @abstractmethod
    def markdown(self, text: str) -> object:
        """Add a row of Markdown, which a command's own answer is."""

    @abstractmethod
    def start_compaction(self) -> ThinkingEntry:
        """Open the row that shows a compaction working."""

    @abstractmethod
    def complete_compaction(self, text: str = "") -> None:
        """Close the running compaction row and stamp its elapsed time."""

    @abstractmethod
    def clear(self) -> None:
        """Forget every row: the conversation starts over on screen, as a new session's does."""


class HistoryViewer(Widget, ABC):
    """Read-only transcript viewer widget for inspecting a session's history snapshot."""

    error: str
    older: int | None
    task: asyncio.Task[None] | None

    @property
    @abstractmethod
    def focus_target(self) -> Widget:
        """Return the inner scrollable transcript widget that receives focus."""

    @abstractmethod
    def load(self) -> None:
        """Load the initial history snapshot or the next older page if available."""

    @abstractmethod
    def close(self) -> None:
        """Cancel any in-flight history load."""

    @abstractmethod
    def handle_history_event(self, event: object, key: str | None, host: Host | None) -> bool:
        """Handle history-specific navigation, copy, and older-page loading events."""


#: Factory constructing a :class:`HistoryViewer` for one session history snapshot.
HistoryViewerFactory: TypeAlias = Callable[
    [str, str, Callable[[], None], Callable[[int | None], Awaitable["HistoryRead"]]],
    HistoryViewer | None,
]


class CommandHost(ABC):
    """What a command that acts on the application, and not only on the agent, may ask of the shell.

    A command that opens a panel, switches the session or changes the model needs more than a place to write:
    it needs the agent, the transcript it is drawn into, and the few shell operations that change what is on
    screen. This is that list and no more. The shell is what a plugin's command gets (it is the object the
    context calls ``host``), so a plugin can provide ``/resume`` or ``/model`` without importing the shell, and
    the shell stays free to change everything that is not named here.

    Attributes:
        agent: The application agent: models, sessions, effort, permission, the context report.
        client: The SDK client over that agent, which is how a command reaches what the SDK offers.
        transcript: The conversation as drawn; a command reports into it with ``notice`` and ``error``.
        commands: Every command the shell knows, in the order ``/help`` lists them.
    """

    @property
    @abstractmethod
    def client(self) -> Client:
        """Return the SDK client over the application agent."""

    @property
    def native_session_visible(self) -> bool:
        """Whether the visible conversation is the session exposed by ``client``."""
        return True

    @property
    def is_remote(self) -> bool:
        """Whether this host proxies a secondary/remote session instead of the in-process primary runtime."""
        return False

    @property
    @abstractmethod
    def commands(self) -> tuple[Command, ...]:
        """Return every command the shell knows, in the order ``/help`` lists them."""

    @property
    @abstractmethod
    def agent(self) -> CommandAgent:
        """Return the application agent, read-only."""

    @property
    @abstractmethod
    def transcript(self) -> CommandTranscript:
        """Return the conversation as drawn, read-only."""

    @abstractmethod
    def close_page(self) -> None:
        """Close the page a command presented and return to the composer."""

    @abstractmethod
    def request_layout(self) -> None:
        """Ask for the screen to be laid out again, after a change in what it shows."""

    @abstractmethod
    async def wait_for_frame(self) -> None:
        """Wait until the next frame has reached the terminal.

        A command that has just put a row on screen and is about to start work
        with no ``await`` in it asks for this first: the row is drawn before the
        work begins instead of after it.
        """

    @abstractmethod
    def offer(self, command: str) -> None:
        """Put ``command`` and a space in the draft, which opens the menu of the words it takes."""

    @abstractmethod
    def quit(self) -> None:
        """Leave the application."""

    @abstractmethod
    def select_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        """Close the picker and resume. Opt in when the picker explicitly switches foreground sessions."""

    @abstractmethod
    async def resume_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        """Restore a stored session. Opt in when the command explicitly switches foreground sessions."""

    @abstractmethod
    async def fork_session(self) -> str:
        """Carry this conversation into a new session and continue there; return the new id."""

    @abstractmethod
    def run_operation(self, label: str, operation: Callable[[], Awaitable[None] | None]) -> None:
        """Close the panel and run the operation exclusively, or decline without closing or queuing it."""

    @property
    @abstractmethod
    def draft(self) -> str:
        """Return the current composer text without sending it."""

    @abstractmethod
    def set_draft(self, text: str) -> None:
        """Replace composer text without sending it."""

    @abstractmethod
    async def rename_session(self, title: str) -> str:
        """Name the active session and return the name as stored."""

    @abstractmethod
    async def run_continue(self) -> None:
        """Carry on the request that was interrupted."""

    @abstractmethod
    async def run_side_question(self, question: str, *, draft: str | None = None) -> None:
        """Answer a question that is kept out of the conversation."""

    @abstractmethod
    async def prompt(self, text: str, *, shown: str | None = None, cache: str | None = None) -> bool:
        """Run ``text`` as one turn of this conversation, exactly as if the reader had typed it.

        The text reaches the model the way a draft does: stored in the session, streamed as it is answered, and
        settled by the same row. ``@`` references are resolved.

        A command whose instructions are longer than what it wants to show passes the two apart: ``text`` is what
        the model reads, ``shown`` is what the transcript draws in its place. A reader who typed ``/code-review``
        sees that, not the brief it stands for — while the model reads the brief with that turn, then and in every
        later turn, because the brief is part of the message the session keeps. Only its display is short.

        The turn is awaited, so the command that asked for it holds the request slot until it has been answered,
        and the row the shell shows is the command's own.

        Args:
            text: What to ask. With no ``shown``, this is also what the reader sees.
            shown: What the transcript shows, when it differs from ``text``. The message the session keeps is
                the same either way: ``text`` is in it, and ``shown`` is what a reader is shown of it.

            cache: How the turn may use the provider's prompt cache: ``"read_write"`` (the default) extends it for
                the next turn, ``"read"`` reuses a warm prefix without marking this turn's new content, and
                ``"off"`` sends no cache directive. A one-off report a reader is not going to follow is worth
                ``"read"``.

        Returns:
            Whether a turn was started and has ended. A request already running, a blank text and a session held
            by another process answer ``False``, and nothing is started. A command that means to be usable
            mid-request says ``when_busy="queue"``, and this then runs when the request in flight has ended.
        """

    @abstractmethod
    def change_model(self, name: ModelInfo | str) -> ModelInfo:
        """Switch models and announce the change in the transcript."""

    @abstractmethod
    def select_model(self, name: ModelInfo) -> None:
        """Apply a model picked in a panel and close the panel."""

    @abstractmethod
    def change_effort(self, name: str) -> str:
        """Switch reasoning effort and announce the change."""

    @abstractmethod
    def change_permission(self, name: str) -> str:
        """Set how much of the shell may run unasked and announce the change."""

    @property
    def session_title(self) -> str | None:
        """Return the active session's title, supporting both native and external foreground sessions."""
        return self.client.session.title

    def session_usage_snapshot(self) -> tuple[str | None, str, str, object | None]:
        """Return ``(session_id, title, model_name, live_usage)`` for the active session."""
        client = self.client
        session_obj = getattr(client, "session", None)
        session_id = getattr(session_obj, "id", None)
        session_title = self.session_title or ""
        live_usage = getattr(self, "usage", None)
        if live_usage is None:
            live_usage = getattr(client, "usage", None)
        active_model = getattr(client, "model", None)
        model_name = getattr(active_model, "name", "") if active_model is not None else ""
        return session_id, session_title, model_name, live_usage

    def flash(self, message: str, *, level: str = "info") -> None:
        """Show a transient pill notification on the shell chrome."""
        del message, level

    def push_modal(self, widget: Widget) -> None:
        """Open a modal overlay widget above the conversation."""
        del widget

    @property
    def screen_height(self) -> int:
        """Return the current terminal height in rows, or ``0`` when headless."""
        return 0

    @property
    def top_modal(self) -> object | None:
        """Return an opaque token identifying the topmost modal screen, or ``None``."""
        return None

    def close_modal(self, token: object | None = None) -> None:
        """Close the active modal page if ``token`` is ``None`` or still matches :attr:`top_modal`."""
        if token is None or self.top_modal is token:
            self.close_page()

    @property
    def session_store_root(self) -> Path | None:
        """Return the session store root directory for the host's workspace, if configured."""
        config = getattr(self.client, "config", None)
        store = getattr(config, "store", None)
        return store if isinstance(store, Path) else None

    @property
    def bot_roles(self) -> tuple[BotRole, ...]:
        """Return the Bot roles available on this host, or an empty tuple when none are registered."""
        return tuple(getattr(self.client, "bot_roles", ()))

    def add_workbench_startup(self, callback: Callable[[], None]) -> None:
        """Register a callback to run once the event loop is active (or immediately if already running)."""
        del callback

    def add_workbench_cleanup(self, callback: Callable[[], None]) -> None:
        """Register a synchronous teardown callback run when the shell stops its workbench."""
        del callback

    def add_workbench_async_cleanup(self, callback: Callable[[], Awaitable[None] | None]) -> None:
        """Register an async teardown callback awaited when the shell stops its workbench."""
        del callback

    def set_on_session_deleted(self, callback: Callable[[str, Path], None] | None) -> None:
        """Register or clear a callback notified after a session is deleted."""
        del callback

    def set_on_bot_session_bound(self, callback: Callable[[str, str], None] | None) -> None:
        """Register or clear a callback notified when a Bot draft binds its persisted session id."""
        del callback

    def notify_session_title(self, session_id: str, title: str) -> None:
        """Notify the shell that ``session_id``'s persisted title changed (e.g. via ``bot_set_title``)."""
        del session_id, title

    def set_on_new_bot(self, callback: Callable[[], None] | None) -> None:
        """Register or clear the handler invoked by the ``BOTS`` sidebar section's create affordance."""
        del callback

    def set_on_edit_bot(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear the handler invoked when editing a Bot row in the left sidebar."""
        del callback

    def set_on_delete_bot(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear the handler invoked when deleting a Bot row in the left sidebar."""
        del callback

    def set_on_activate_bot(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear the handler invoked when activating a Bot row with no loaded session."""
        del callback

    def set_on_toggle_pin_bot(self, callback: Callable[[str, bool], None] | None) -> None:
        """Register or clear a callback notified when a Bot row is pinned or unpinned in the sidebar."""
        del callback

    def sync_bot_entries(self, bots: Sequence[tuple[str, str, Path, str, str | None, int, int, bool]]) -> None:
        """Synchronize registered Bot definitions and live task counts into the sidebar."""
        del bots

    async def open_bot_session(
        self,
        bot_id: str,
        *,
        workspace: Path | None = None,
        name: str | None = None,
        session_id: str | None = None,
    ) -> str | None:
        """Open or create the persistent ``mode="bot"`` conversation for ``bot_id``.

        Returns the opened session id (or draft key), or ``None`` when this host cannot open Bot sessions.
        """
        del bot_id, workspace, name, session_id
        return None

    def is_bot_session_busy(self, bot_id: str) -> bool:
        """Return whether ``bot_id``'s conversation currently has an active turn or side question."""
        del bot_id
        return False

    async def leave_deleted_bot_session(
        self,
        bot_id: str,
        *,
        session_id: str | None = None,
        workspace: Path | None = None,
    ) -> str | None:
        """Detach, switch away from, and delete a deleted Bot's session.

        Returns an error message if cleanup failed, or ``None`` when clean.
        """
        del bot_id, session_id, workspace
        return None

    def bot_session_client(self, bot_id: str) -> Client | None:
        """Return the SDK client hosting ``bot_id`` as this process's primary session, or ``None``."""
        del bot_id
        return None

    def ensure_bot_hosted(self, bot_id: str) -> None:
        """Ensure an open secondary Bot session for ``bot_id`` is hosted on its workspace server and broker."""
        del bot_id

    def is_bot_session_online(self, bot_id: str, session_id: str | None = None) -> bool:
        """Return whether ``bot_id``'s session is currently online in this process or on the broker roster."""
        del session_id
        return self.bot_session_client(bot_id) is not None

    def create_history_viewer(
        self,
        harness: str,
        label: str,
        repaint: Callable[[], None],
        read_history: Callable[[int | None], Awaitable[HistoryRead]],
    ) -> HistoryViewer | None:
        """Construct a read-only transcript viewer widget for a session history snapshot.

        Shells that provide a transcript view override this to return a :class:`HistoryViewer`
        backed by their transcript renderer; headless hosts return ``None``.
        """
        del harness, label, repaint, read_history
        return None

    async def ask_external_ephemeral(self, prompt: str, *, timeout: float | None = None) -> str:
        """Run an isolated ephemeral prompt on the host's native model provider without mutating any session."""
        return await self.client.session.ask(prompt, cache="off", timeout=timeout, origin="recap")


@dataclass(frozen=True, slots=True)
class CommandContext:
    """What one command handler is handed.

    Attributes:
        argument: Trimmed text after the command name; ``""`` when none.
        ui: Surfaces the command may write to while it runs.
        host: The shell, for a command that acts on the application itself; ``None`` where there is no shell,
            such as a handler called directly in a test. Use :meth:`require_host` in a command that needs it.
    """

    argument: str
    ui: CommandUi
    host: CommandHost | None = None
    #: The submitted line, when the terminal is dispatching a typed command.
    draft: str | None = None

    def require_host(self) -> CommandHost:
        """Return the shell, or raise ``RuntimeError`` when the command was run without one."""
        if self.host is None:
            raise RuntimeError("This command acts on the application and needs the shell to run it")
        return self.host


#: Signature of a slash-command handler: its context in, what to show next out.
CommandHandler: TypeAlias = Callable[[CommandContext], Awaitable["CommandResult"]]

#: What the shell does with a command typed while a request is in flight.
#:
#: ``"refuse"`` is the default: the draft is turned away, exactly as a prompt
#: that cannot steer is. ``"queue"`` takes the draft and runs it the moment the
#: request in flight finishes — for a command whose whole point is to be usable
#: mid-reply, such as ``/btw``. ``"now"`` runs it at once, beside the request: for a
#: command that only looks at the session or changes a setting the request reads when it
#: needs it, so waiting for the request to end would be waiting for nothing (``/context``,
#: ``/title``, ``/theme``). A command that touches what a running request is built on — the
#: transcript it is writing into, the session, the model it started with — must not say
#: ``"now"``; it never gets the busy state to itself, because it runs without taking it.
#: ``"prompt"`` offers the same steering/follow-up choice as text, using a synchronous prompt builder.
BusyPolicy: TypeAlias = Literal["refuse", "queue", "now", "prompt"]


@dataclass(frozen=True, slots=True)
class CommandResult:
    """What a command wants the application to display or open.

    A handler returns this instead of touching widgets, so a command describes
    its effect and the application decides when and how to paint it. Every field
    is optional; the default result changes nothing.

    Attributes:
        message: Markdown appended to the transcript when the command wants to
            report something. It is parsed and rendered like an answer, so a
            command can use headings, lists, and inline code instead of plain
            text.
        notification: One-line toast shown after a successful run; ``None``
            shows no toast.
        widget: Widget to present over the conversation after the result. The
            handler composes it, including its own panel or full-screen layout,
            and the application only pushes it as a screen.
        relayout: Re-measure the widget tree after applying the result. Set it
            when the change affects geometry a fixed-height row already
            measured, such as the header showing a new model name.
        intro: What a result that is still working is doing, in one line. The shell shows it in the pinned row
            while it waits, which is how a command that takes seconds says so.
        run: The rest of a result, when the command has not finished. The shell opens the pinned row with
            ``intro``, awaits this, and shows what it returned; Ctrl-C, Escape, sending the next line, and Enter on an
            empty draft stop it — a command that is working does not hold the composer. A command returns
            this instead of awaiting the slow part itself, so the reader sees it working. When dispatched in the
            background, ``intro`` is a brief status message instead of a pinned row, and Ctrl-C stops the work when
            no foreground request or side answer takes priority. In either case, only what ``run`` answers is applied.
    """

    message: str = ""
    notification: str | None = None
    widget: Widget | None = None
    relayout: bool = False
    intro: str = ""
    run: Awaitable[CommandResult] | None = None


#: What a command offers after its name: a fixed list, or a function asked each time the menu opens, for a
#: list that depends on the session (the models configured, the reasoning levels the model takes). A bare
#: string is a subcommand with no description.
Subcommands: TypeAlias = Sequence[Subcommand | str] | Callable[[], Sequence[Subcommand | str]]


def subcommand_words(names: Sequence[str], notes: dict[str, str], current: str = "") -> tuple[Subcommand, ...]:
    """Offer each name a command takes, with its note and a mark on the one in force."""
    return tuple(Subcommand(name, notes.get(name, ""), current=name == current) for name in names)


@dataclass(frozen=True, slots=True)
class Command:
    """One slash command: how the menu shows it and what runs it.

    Attributes:
        name: The command as typed, including the leading slash (``"/model"``);
            it is also the completion value inserted into the composer.
        description: One-line summary shown in the completion menu and in
            ``/help``.
        type: Which layer owns the command. ``"app"`` is a local UI action such
            as ``/theme`` or ``/quit``; ``"agent"`` acts on the conversation,
            its sessions, or the model, and is handled by
            :class:`~zettcode.app.agent.TerminalAgent`; ``"plugin"`` comes from
            an installed plugin, registered through
            :class:`~zettcode.engine.plugins.context.PluginContext`.
        handler: Runs the command with a :class:`CommandContext` — the trimmed
            argument and the UI surfaces it may write to while it works — and
            returns a :class:`CommandResult` describing anything left to show.
            Raising ``ValueError`` reports a usage error instead of changing
            state.
        when_busy: How to handle the command during a request, as a fixed policy or a pure synchronous function
            of the trimmed argument. ``"refuse"`` (the default) turns the draft away, ``"queue"`` waits for the
            request to end, ``"now"`` runs beside it, and ``"prompt"`` uses ``build_prompt`` to offer the
            same choices as a message (see :data:`BusyPolicy`).
        subcommands: The words the command takes first (``/config add``), offered by the
            completion menu once the command and a space are typed. A function is asked each
            time the menu opens. They only suggest: the handler still receives whatever was
            typed as its ``argument`` and decides what it means.
        preview: Called with the highlighted word as the reader walks the subcommand menu, to show its effect without
            choosing it (``/theme`` repaints in the palette), and with ``None`` when the menu goes away without the
            word having been run, to put things back. Only the menu's own movement calls it; a command typed out in
            full is simply run.
    """

    name: str
    description: str
    type: Literal["app", "agent", "plugin"]
    handler: CommandHandler
    when_busy: BusyPolicy | Callable[[str], BusyPolicy] = "refuse"
    subcommands: Subcommands = ()
    preview: Callable[[str | None], None] | None = None
    #: A side-effect-free synchronous builder required by the ``"prompt"`` busy policy.
    build_prompt: Callable[[CommandContext], TurnCommandResult] | None = None
    #: Run without the foreground slot even when idle or another command is working.
    background: bool = False
    #: Session modes in which this command is visible and executable (empty = all modes; e.g. ``("bot",)``).
    modes: tuple[str, ...] = ()
    #: Whether this command is also exposed while talking to an external harness (default False: vendor commands only).
    external_visible: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "modes", _normalized_modes(self.modes))

    def matches_mode(self, mode: str) -> bool:
        """Return whether this command is available in ``mode``."""
        return not self.modes or mode in self.modes

    def busy_policy(self, argument: str) -> BusyPolicy:
        """Resolve the policy for the argument that will be handed to the handler."""
        policy = self.when_busy
        return policy(argument) if callable(policy) else policy

    def options(self) -> tuple[Subcommand, ...]:
        """Return the subcommands to offer now."""
        source = self.subcommands
        return tuple(
            Subcommand(item) if isinstance(item, str) else item for item in (source() if callable(source) else source)
        )


class CommandProvider(Provider[Command]):
    """One source of slash commands, merged with the others by the shell."""

    @property
    def commands(self) -> tuple[Command, ...]:
        """Return this source's commands, in display order."""
        return tuple(self.items)


class CommandList(CommandProvider):
    """A provider over commands that already exist."""

    def __init__(self, commands: Sequence[Command] = ()) -> None:
        """Keep the commands exactly as given, order included."""
        self._commands = tuple(commands)

    @property
    def items(self) -> Sequence[Command]:
        """Return the stored commands."""
        return self._commands


def bot_command(
    name: str,
    description: str,
    handler: CommandHandler,
    *,
    when_busy: BusyPolicy | Callable[[str], BusyPolicy] = "refuse",
    subcommands: Subcommands = (),
    preview: Callable[[str | None], None] | None = None,
    build_prompt: Callable[[CommandContext], TurnCommandResult] | None = None,
    background: bool = False,
    external_visible: bool = False,
) -> Command:
    """Build a plugin slash command scoped exclusively to ``mode="bot"`` sessions.

    By default ``external_visible`` is ``False``, so the command is hidden while an external harness
    (Claude Code, Codex, AGY) owns the conversation.
    """
    from zettcode.session_mode import MODE_BOT

    cleaned = name.strip()
    if not cleaned or cleaned == "/":
        raise ValueError("Command name cannot be empty")
    if not cleaned.startswith("/"):
        cleaned = f"/{cleaned}"
    return Command(
        name=cleaned,
        description=description,
        type="plugin",
        handler=handler,
        when_busy=when_busy,
        subcommands=subcommands,
        preview=preview,
        build_prompt=build_prompt,
        background=background,
        modes=(MODE_BOT,),
        external_visible=external_visible,
    )
