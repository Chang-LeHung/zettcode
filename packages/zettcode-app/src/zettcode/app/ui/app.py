"""The ZettCode application shell: the controller behind the terminal UI.

It owns the agent, the widget tree, the keymap, and the slash commands, and it
is the only place that decides what a command result looks like on screen. The
widgets themselves live in :mod:`zettcode.app.ui.widgets`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from time import monotonic, time
from typing import TYPE_CHECKING, Any, cast

from zettcode import logging_setup
from zettcode.config_edit import ConfigEditError
from zettcode.paths import DEFAULT_LOG
from zettcode.plugin_api.state import (
    Activity,
    TurnContext,
    UiRow,
)
from zettcode.tui import (
    DARK,
    DONE,
    ELLIPSIS,
    PROMPT,
    SEPARATOR,
    ColorDepth,
    CompletionItem,
    CompletionPopup,
    FocusEvent,
    HBox,
    Rect,
    RichText,
    Screen,
    Span,
    StatusBar,
    Style,
    TaskPanel,
    TextArea,
    TextLine,
    Theme,
    TuiApp,
    VBox,
    Widget,
    degraded_color_notice,
    icons_named,
    walk,
)
from zettcode.tui.clipboard import copy_route
from zettcode.tui.layout import Slot
from zettcode.tui.render import blend, display_width
from zettcode.tui.widgets import Rule

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.client import Client
from zettcode.app.errors import COMMAND_ERRORS
from zettcode.daemon.external_usage import ExternalUsage
from zettcode.error_text import describe_error
from zettcode.harness import HarnessCommand, HarnessInputCatalog, HarnessUnavailable
from zettcode.mention import MentionProvider
from zettcode.mentions import MentionRegistry, SessionMentions
from zettcode.messaging.relay import Relay
from zettcode.messaging.relayed import Relayed
from zettcode.plugin_api.commands import (
    BusyPolicy,
    Command,
    CommandContext,
    CommandHost,
    CommandList,
    CommandResult,
)
from zettcode.plugin_api.overlay import OverlayContext
from zettcode.plugin_api.pets import DEFAULT_PET_NAME, IDLE, Pet
from zettcode.plugin_api.presenters import ToolDisplayMode
from zettcode.presenters.text import clock_text, elapsed_text
from zettcode.prompt import PromptPart, carries_image, mention_parts
from zettcode.registry import Registry
from zettcode.sdk.errors import SessionBusyError
from zettcode.sdk.events import (
    Finished,
    ModelStopped,
    QuestionAsked,
    ReasoningFinished,
    ReasoningStarted,
    ServerToolFinished,
    ServerToolStarted,
    TextDelta,
    ToolFinished,
    ToolStarted,
)
from zettcode.sdk.harnesses import external_backends, sanitize_commands
from zettcode.sdk.relay import incoming_of
from zettcode.sdk.types import CacheMode, Usage
from zettcode.session_mode import MODE_BOT
from zettcode.wording import UNTITLED_SESSION

if TYPE_CHECKING:
    from zettcode.harness import (
        ApprovalCapability,
        ApprovalDecision,
        ApprovalRequest,
        QuestionAnswer,
        QuestionRequest,
        Tool,
    )
    from zettcode.plugin_api.entries import MarkdownEntry
    from zettcode.sdk.external_session import ForegroundSession
    from zettcode.sdk.session import Session

from ..agent.agent import SessionLink, TerminalAgent
from ..agent.conversation.effort_gauge import EFFORT_SECONDS, EffortFrame, effort_frame
from ..agent.conversation.projection import TranscriptProjector
from ..agent.conversation.shimmer import (
    SHIMMER_LEVELS,
    ShimmerFrame,
    shimmer_frame,
    shimmer_seconds,
    shimmer_width,
)
from ..agent.conversation.tips import TipDeck
from ..agent.conversation.transcript import Transcript
from ..operator_inbox import InboxStore
from .bars import BarsMixin
from .commands import ShellCommands
from .followups import FollowUp, FollowUpsMixin
from .foreground import (
    ForegroundChoice,
    codex_workspace_write_supported,
    discover_foreground_catalogs,
    discover_foreground_choices,
    draw_event,
    foreground_choices,
)
from .foreground_tools import messaging_tools
from .gc_policy import CollectorPolicy, freeze_long_lived
from .inbox import OperatorInboxMixin
from .input_surface import (
    HOST_RESERVED_COMMANDS,
    BlockedCommandRoute,
    ExternalInputSurface,
    HarnessCommandRoute,
    HostCommandRoute,
    InputSurface,
    NativeInputSurface,
    PromptRoute,
)
from .keys import KeysMixin
from .messaging import MessagingMixin
from .notices import NoticesMixin
from .providers import ConfigMixin
from .sessions import SessionMixin
from .settings import SettingsMixin
from .shell import (
    EFFORT_TOKEN,
    EMPTY_REPLY,
    FLASH_SECONDS,
    NO_MODEL_ASKED,
    NO_MODEL_CHOSEN_ASKED,
    NO_MODEL_CHOSEN_QUESTION,
    NO_MODEL_CHOSEN_START,
    NO_MODEL_QUESTION,
    NO_MODEL_START,
    PAGE_SCREEN,
)
from .terminal import TerminalApp
from .turns import RUN_IN_PROGRESS, TurnTally, failure_line, plan_rows, prompt_pieces, turn_parts
from .updating import UpdateMixin
from .widgets import (
    EFFORT_ROWS,
    WELCOME,
    CommandCompleter,
    Composer,
    EffortPage,
    FollowUpQueue,
    ModelPage,
    PetView,
    SteeringQueue,
    TranscriptView,
    ZettCodeRoot,
    bottom_panel,
)
from .widgets.completer import COMMAND_PREFIX
from .widgets.side_answer import SideAnswer, SideAnswerPanel
from .workbench_mixin import WorkbenchMixin

logger = logging.getLogger("zettcode.terminal")
_DEFAULT_DISCOVER_FOREGROUND_CHOICES = discover_foreground_choices

# Do not run native prompt commands through an external conversation.
FOREGROUND_COMMANDS = HOST_RESERVED_COMMANDS


class _PrimaryTranscriptHost:
    """The shell as a command sees it while a secondary is visible: its transcript is still the primary's."""

    def __init__(self, shell: Any, transcript: Transcript) -> None:
        self._shell = shell
        self._primary = transcript

    @property
    def transcript(self) -> Transcript:
        return self._primary

    def __getattr__(self, name: str) -> Any:
        return getattr(self._shell, name)


# The contract is last on purpose: the mixins above implement its methods and must be found first.
class ZettCodeApp(
    BarsMixin,
    KeysMixin,
    FollowUpsMixin,
    MessagingMixin,
    NoticesMixin,
    OperatorInboxMixin,
    SessionMixin,
    SettingsMixin,
    ConfigMixin,
    UpdateMixin,
    WorkbenchMixin,
    CommandHost,
):
    """Own the application agent, widget tree, keymap, and slash commands."""

    #: The concrete types, narrower than the ``CommandHost`` contract: a view of this shell uses the terminal's
    #: agent and transcript, not the few members a plugin's command is allowed to see.
    _agent: TerminalAgent
    _foreground_inputs: dict[str, HarnessInputCatalog]
    _foreground_input_discovered: set[str]
    _foreground_input_tasks: dict[str, asyncio.Task[None]]
    _client: Client
    _transcript: Transcript
    _commands: tuple[Command, ...]

    @property
    def agent(self) -> TerminalAgent:
        """Return the application agent this shell owns."""
        return self._agent

    @property
    def client(self) -> Client:
        """Return the SDK client over that agent."""
        return self._client

    @property
    def native_session_visible(self) -> bool:
        """Return whether the visible conversation is the primary native session."""
        return self._visible_is_primary() and self._foreground_choice is None

    @property
    def foreground_session(self) -> ForegroundSession | None:
        """The saved external binding, if the visible conversation has one."""
        return self._foreground_session

    @property
    def transcript(self) -> Transcript:
        """Return the conversation as drawn."""
        return self._transcript

    @property
    def commands(self) -> tuple[Command, ...]:
        """Return the slash commands available on the active input surface."""
        if hasattr(self, "_native_surface"):
            return self._input_surface().help_commands()
        return self._commands

    @commands.setter
    def commands(self, commands: tuple[Command, ...]) -> None:
        """Replace the command list, as a test that adds one does."""
        self._commands = commands

    def __init__(
        self,
        agent: TerminalAgent,
        *,
        theme: Theme = DARK,
        auto_theme: bool = True,
        fresh_session: bool = False,
    ) -> None:
        """Wire the agent into the transcript, composer, panel, and keymap.

        Args:
            agent: Application agent that owns turns, sessions, and models.
            theme: Initial palette; ``/theme`` replaces it at runtime.
            auto_theme: Let the terminal's own background choose between the
                light and dark palettes at startup; a configured theme file
                passes ``False``, because then the palette was a choice.
            fresh_session: The launcher created the native placeholder and did not restore a session.
        """
        self._agent = agent
        self._client = agent.client
        self._busy = False
        #: Whether :meth:`start_background` ran: the warm-up belongs to a shell with a first frame to warm behind.
        self._background_started = False
        self._startup_hooks: dict[str, Callable[[], None]] = {}
        self._init_operator_inbox(InboxStore())
        self._harness_draft = fresh_session
        # The launcher builds this shell off the input loop. A restored native shell defers static catalog
        # loading until /new. The live probe is a separate task that only starts on demand.
        self._foreground_catalog: tuple[ForegroundChoice, ...] | None = foreground_choices() if fresh_session else None
        self._foreground_catalog_task: asyncio.Task[None] | None = None
        self._foreground_catalog_fallback = False
        self._foreground_inputs: dict[str, HarnessInputCatalog] = {}
        self._foreground_input_discovered: set[str] = set()
        self._foreground_input_tasks: dict[str, asyncio.Task[None]] = {}
        self._foreground_choice = None
        self._foreground_session: ForegroundSession | None = None
        self._foreground_retry_text = None
        self._foreground_usage = ExternalUsage(complete=True)
        self._foreground_tasks: tuple[tuple[str, str], ...] = ()
        self._foreground_model: str | None = None
        self._foreground_effort: str | None = None
        self._foreground_draft_title: str | None = None
        self._foreground_workspace_write = False
        self._foreground_collaboration = "default"
        self._foreground_stop = None
        self._plugin_rows: tuple[UiRow, ...] = agent.plugin_rows
        # The plugins' commands are listed first, then the shell's, then the agent's. A name the shell or the agent
        # already has is theirs: a plugin can add a command and can never shadow one of those.
        shell = ShellCommands(self)
        own = {command.name for command in (*shell.items, *agent.commands)}
        self._commands = Registry(
            [
                CommandList(tuple(command for command in agent.plugin_commands if command.name not in own)),
                shell,
                CommandList(agent.commands),
            ]
        ).items()
        #: The line to the other sessions, when the configuration has one; a session name it offers for ``@``
        #: comes first, so it wins over a file or plugin resource of the same name.
        self.messenger: SessionLink | None = agent.messenger
        self.mentions = MentionRegistry(
            agent.plugin_mentions
            if self.messenger is None
            else (SessionMentions(self.messenger.peers), *agent.plugin_mentions)
        )
        self._workspace_mentions: dict[Path, MentionRegistry] = {}
        from zettcode.tui.render import set_inline_images_enabled

        set_inline_images_enabled(bool(getattr(agent.runtime.config, "inline_images", True)))
        tool_display = ToolDisplayMode(getattr(agent.runtime.config, "tool_display", ToolDisplayMode.DETAILED))
        self._transcript = Transcript(
            presenters=agent.presenters.with_tool_display(tool_display),
            max_entries=agent.runtime.config.transcript_max_entries,
            workspace=self.client.workspace,
        )
        self._init_workbench()
        if agent.runtime.config.tips:
            self._transcript.tip_deck = TipDeck(agent.plugin_tips)
        self._transcript.welcome(WELCOME)
        if agent.runtime.active_model is None:
            # The first thing the conversation says on a machine that has never been set up, under the banner and
            # above anything the reader does next: the shell runs, and this is the one command it is waiting for.
            chosen = NO_MODEL_CHOSEN_START if self.client.models else NO_MODEL_START
            self.transcript.notice(chosen)
        for failure in agent.plugin_failures:
            self.transcript.error(f"plugin: {failure}")
        self.projector = TranscriptProjector(
            self.transcript,
            on_usage=self._usage_updated,
            on_steering_started=self._steering_started,
            on_steering_interrupted=self._steering_interrupted,
            side_running=self._side_question_running,
        )
        self.agent.set_event_dispatcher(self.projector)
        self.view = TranscriptView(
            self.transcript,
            theme=theme,
            wheel_speed=agent.runtime.config.mouse_scroll_speed,
            on_scroll_above=self._load_older_foreground,
            on_scroll_state_change=self._sync_pointer_hover_tracking,
        )
        self._native_surface = NativeInputSurface(
            lambda: self._commands,
            lambda: self._active_mentions(),
            subcommand_items=self._subcommand_items,
            session_mode=self._active_session_mode,
        )
        self.composer = Composer(
            prompt=f"{PROMPT} ",
            placeholder="Ask ZettCode to do anything",
            completer=CommandCompleter(surface=self._input_surface),
            max_height=8,
            on_submit=self.submit,
            on_change=self._composer_changed,
            surface=True,
        )
        # What is painted and taken whole as a command or a reference is only what exists.
        self.composer.is_command = lambda name: self._input_surface().is_command(name)
        self.composer.is_mention = lambda token: self._input_surface().is_mention(token)
        self.composer.on_locked_enter = self._retry_lock
        #: The row between the conversation and the composer: blank until something
        #: the reader just did needs saying, then a centred line that expires.
        self.flash_line = RichText(self._flash_line, align="center", wrap=False)
        self.completions = CompletionPopup(max_height=6)
        self.steering = SteeringQueue()
        self.follow_ups = FollowUpQueue()
        self.header = StatusBar(self._header_left, self._header_right, gap_fill=self._header_gap)
        self.status = StatusBar(self._status_left, self._status_right, fit_left=self._fit_status_left, surface=True)
        self.side_answer_panel = SideAnswerPanel()
        self.panel = TaskPanel()
        #: The companion over the conversation and the composer, contributed by the ``pet-overlay`` plugin via
        #: ``ctx.tui.register_overlay(...)``. ``None`` when that plugin is disabled.
        self._pet_before: Pet | None = None
        #: Whether the pet's place failed to be saved and the reader was told, so it is said once.
        self._pet_unsaved = False
        self._overlays: dict[str, Widget] = self._build_overlays()
        pet_overlay = self._overlays.get("pet")
        self.pet: PetView | None = pet_overlay if isinstance(pet_overlay, PetView) else None
        self._main_pane = main_pane = VBox(
            [
                Slot(self.view, flex=1),
                Slot(self.panel, size=lambda width: self.panel.preferred_height()),
                Slot(self.flash_line, size=1),
                Slot(self.completions, size=lambda available: self.completions.visible_height),
                Slot(self.steering, size=lambda width: self.steering.preferred_height()),
                Slot(self.follow_ups, size=lambda width: self.follow_ups.preferred_height()),
                # The question panel's editor replaces the composer without clearing its draft.
                Slot(self.composer, size=lambda width: 0 if self._asks else self.composer.preferred_height(width)),
                Slot(self.side_answer_panel, size=self._side_answer_height),
            ]
        )
        content = HBox(
            [
                Slot(self._sidebar_slot, size=self._sidebar_slot_width),
                Slot(self._sidebar_vrule, size=self._vrule_slot_width),
                Slot(main_pane, flex=1),
                Slot(self._right_vrule, size=self._right_vrule_slot_width),
                Slot(self._right_panel_slot, size=self._right_panel_slot_width),
            ]
        )
        body = VBox(
            [
                Slot(self.header, size=1),
                Slot(Rule(), size=1),
                Slot(content, flex=1),
                Slot(self.status, size=1),
            ]
        )
        self.root = ZettCodeRoot(self, body, overlays=tuple(self._overlays.values()))
        # The listener is installed here for a shell that runs its own app, and
        # again by :meth:`adopt` for one that hands its tree to the boot frame's:
        # the copy is handled by whichever app ends up running. Installing it
        # twice is a no-op, because a handler is not chained onto itself.
        self.app = terminal = TerminalApp(
            self.root,
            theme=theme,
            icons=icons_named(agent.icons),
            reduced_motion=agent.reduced_motion,
            auto_theme=auto_theme,
            on_copy=self._copied,
        )
        terminal.inbox_badge = self._inbox_badge
        terminal.copy_flash = self._panel_copy_flash
        terminal.on_color_depth_upgrade = self._on_color_depth_upgraded
        # The terminal tab says what this session is about, like any editor tab.
        self.app.title = self._terminal_title
        # Focus reports are about the window, not the widget under the pointer: watch them here, before routing.
        self.app.add_listener(self._window_event)
        #: The plugins whose hook failed once already, by ``id``: told once, not on every event.
        self._failed_hooks: set[int] = set()
        #: Whether the task in flight is a command rather than a turn, and the draft typed while it worked.
        self._command_working = False
        self._next_draft: tuple[str, bool] | None = None
        self._task: asyncio.Task[None] | None = None
        self._side_task: asyncio.Task[None] | None = None
        self._title_task: asyncio.Task[None] | None = None
        self._title_tasks: dict[str, asyncio.Task[None]] = {}
        self._title_questions: dict[str, str] = {}
        self._title_attempts: dict[str, int] = {}
        #: A short-lived message for the row above the composer: the text and the
        #: moment it stops being true. It lives here rather than in the status line
        #: because the status line is a standing report of what the shell is doing,
        #: while this answers something the reader just did.
        self._flash: tuple[str, float, str] | None = None
        self._copy_flash_screen: Screen | None = None
        self._effort_animation: tuple[str, str, float] | None = None
        #: The context re-measure a restore started, replaced by the next restore.
        self._measure_task: asyncio.Task[None] | None = None
        #: Caches for the bar sides and shortcut hints (see ``BarsMixin`` and ``KeysMixin``): the
        #: per-pass ones key on the TuiApp render epoch and the cross-frame ones on displayed state.
        self._model_now_cache = None
        self._shell_context_cache = None
        self._side_epoch_cache = None
        self._side_epoch_cache_epoch = None
        self._static_side_cache = {}
        self._shortcut_hints_cache = None
        self._sidebar_shortcut_hints_cache = None
        #: The release check or upgrade in flight. Set here, not only where one is
        #: started: the shutdown drops it whatever the configuration, and a shell
        #: that never started one — because the update check is off, or because it
        #: is leaving before the background work began — has nothing else to drop.
        self._update_task: asyncio.Task[None] | None = None
        self._updating = False
        self._theme_before = None
        self._previewing = None
        #: The runtime warm-up this shell started, released on the way out.
        self._warm: asyncio.Task[object] | None = None
        self._color_degraded_noticed = False
        #: When the garbage collector may run: while work is in flight, and not while the reader types.
        self.collector = CollectorPolicy()
        self._steering: list[str] = []
        self._steering_meta: list[tuple[str, FollowUp]] = []
        self._steering_sent = 0
        self._follow_ups: list[FollowUp] = []
        self._follow_up_selected: int | None = None
        self._editing_slot: int | None = None
        self._follow_ups_held = False
        self._turn_running = False
        # What arrives from another session: the queue is the runtime's inbox, and the two answers it needs from this
        # shell are whether a request is running and how to hand a message to it.
        self._relay = Relay(
            busy=lambda: self._busy,
            steer=self._steer_relayed,
            inbox=self._runtime_inbox,
            start=self._start_relayed,
            on_waiting=self._relayed_waits,
        )
        self._turn_answer: str | None = None
        self._lock_watch: asyncio.Task[None] | None = None
        self._lock_said: str | None = None
        self._messaging_live = False
        self._messaging_connected = False
        self._messaging_trouble = False
        self._messaging_session: str | None = None
        self._messaging_start: asyncio.Future[None] | None = None
        self._asks: list[QuestionAsked] = []
        self._ask_total = 0
        self._ask_screen: Screen | None = None
        #: Drafts typed while a request was in flight, in arrival order: only
        #: commands that declare ``when_busy="queue"`` land here.
        self._pending: list[str] = []
        #: Commands running beside a request (``when_busy="now"``), held so they are not collected
        #: while they run and can be cancelled when the shell leaves.
        self._now_tasks: set[asyncio.Task[None]] = set()
        self._activity = Activity.READY
        self._note: str | None = None
        self._session_title: str | None = None
        self._usage = Usage()
        self._install_keymap()
        # Attach after the shell, TUI app, workbench, and keymap are fully constructed so plugin attach callbacks
        # (e.g. syncing persisted Bots into the sidebar) never observe half-initialized shell attributes.
        agent.attach_host(self)
        if self._registered_right_panels():
            self._sync_right_panel()

    def _build_overlays(self) -> dict[str, Widget]:
        """Build every floating overlay contributed by loaded plugins, isolating plugin errors."""
        context = OverlayContext(
            area=self._pet_area,
            busy=lambda: getattr(self, "_busy", False),
            scroll_target=self.view,
            request_layout=lambda: self.app.request_layout() if hasattr(self, "app") else None,
            invalidate=lambda: self.app.invalidate() if hasattr(self, "app") else None,
            host=self,
        )
        mounted: dict[str, Widget] = {}
        for provider in self.agent.plugin_overlays:
            try:
                widget = provider.build(context)
            except Exception as error:  # noqa: BLE001 - isolate plugin overlay failures from shell startup
                logger.warning("overlay.build_failed", extra={"overlay": provider.name, "reason": str(error)})
                continue
            if isinstance(widget, Widget):
                mounted[provider.name] = widget
        return mounted

    def _register_startup_hook(self, name: str, hook: Callable[[], None]) -> None:
        """Register a named callback invoked once when :meth:`start_background` runs (or immediately if already started)."""
        if name in self._startup_hooks:
            return
        self._startup_hooks[name] = hook
        if self._background_started:
            try:
                hook()
            except Exception as error:  # noqa: BLE001 - isolate plugin startup failures from shell startup
                logger.warning("startup_hook.failed", extra={"hook": name, "reason": str(error)})

    def _run_startup_hooks(self) -> None:
        """Run plugin-registered background startup hooks, isolating failures."""
        for name, hook in tuple(self._startup_hooks.items()):
            try:
                hook()
            except Exception as error:  # noqa: BLE001 - isolate plugin startup failures from shell startup
                logger.warning("startup_hook.failed", extra={"hook": name, "reason": str(error)})

    @property
    def busy(self) -> bool:
        """Return whether a turn or command is in flight."""
        return self._busy

    def _pet_area(self) -> Rect:
        """Return where the pet may stand: from the top of the conversation to the bottom of the composer.

        That takes in the rows between them (the flash line, the menu, the queued messages) and the composer itself,
        so the pet can sit on the box the reader types in, in the empty space to the right of the draft. It stops at
        the bars: the header and the status line are not its ground. A panel that is open covers it, as it covers
        everything under it, because the panel is a screen above this one.
        """
        view, composer = self.view.rect, self.composer.rect
        if composer.empty or composer.bottom <= view.y:
            return view
        return Rect(view.x, view.y, view.width, max(view.height, composer.bottom - view.y))

    def _remember_pet_position(self, across: float, down: float) -> None:
        """Keep where the pet was left in the config file, so the next start puts it back.

        A pet is not worth an error, so a failure is a notice and not an error row, and it is said once a session: a
        reader whose configuration is the environment has no file to write it to, and a file that cannot be edited
        safely is theirs to fix by hand. Said nothing, they would only find the pet at its usual place the next
        time and not know why.
        """
        try:
            self.agent.remember_pet_position(across, down)
        except ConfigEditError as error:
            if not self._pet_unsaved:
                self._pet_unsaved = True
                self.transcript.notice(f"The pet's place was not saved: {error}")
                self.app.invalidate()

    def _starting_pet(self) -> Pet:
        """Return the pet the configuration names, or the default one when it names none that exists.

        A name nobody offers is the reader's typo, or a plugin that was uninstalled; it is said in the conversation
        rather than ending the start, because a pet is not worth a refusal to run.
        """
        catalog = self.agent.pets
        wanted = self.agent.runtime.config.pet
        if wanted:
            try:
                return catalog.load(wanted)
            except ValueError as error:
                self.transcript.error(f"pet: {error}")
        try:
            return catalog.load(DEFAULT_PET_NAME)
        except ValueError:
            # No plugin offers the default (the pets plugin is off or not installed): a pet of one empty cell, so the
            # companion is simply not there rather than the shell refusing to start.
            return Pet("none", {}, {IDLE: ((".", "."),)})

    @property
    def task(self) -> asyncio.Task[None] | None:
        """Return the command or turn currently in flight, if any."""
        return self._task

    async def run(self) -> None:
        """Own the terminal until the application exits.

        The runtime is started in the background as the first frame appears:
        its provider SDK costs a few hundred milliseconds, nothing on screen
        waits for it, and the first turn awaits the same task. The release
        check is a background task for the same reason, and the panel it may
        deserve is drawn from the file the *last* check left, so no start waits
        on the network.
        """
        from zettcode.tui import Terminal, TerminalRunner

        logging_setup.setup("terminal")
        logging_setup.rotate_text(DEFAULT_LOG)
        runner = TerminalRunner(self.app, terminal=Terminal(diagnostics=DEFAULT_LOG))
        runner.after_next_paint(self.start_background)
        try:
            await runner.run()
        finally:
            await self.stop_background()

    def _copied(self, text: str) -> None:
        """Say how much was copied, wherever the copy came from.

        Every copy passes through the host: a drag that selects and releases, a
        drag over a panel's painted cells, and Ctrl-C all end in ``copy``.
        Announcing it from there is what keeps them from drifting — the first
        version of this spoke only on the key, so a reader who dragged, which is
        the way the guide teaches, saw nothing at all.

        Over ``ssh`` it says "sent", and to the terminal's clipboard, rather than
        "copied": the text was handed to the terminal, which puts it on the clipboard
        of the machine the reader is sitting at — and a terminal may refuse, which the
        program cannot see. "Copied to clipboard" would be a claim about a machine this
        program is not on and a result it cannot check; "sent" is only what it did.
        """
        n = len(text)
        if copy_route() == "terminal":
            message = f"sent {n} chars to your terminal's clipboard"
        else:
            message = f"copied {n} chars to clipboard"
        self.flash(message, level="success")
        self._copy_flash_screen = next(
            (screen for screen in reversed(self.app.screens) if screen.interactive and screen.modal), None
        )

    def _panel_copy_flash(self) -> TextLine:
        """Use the chat's own success pill above a modal page, without a new screen."""
        if self._copy_flash_screen is not None:
            top = next(screen for screen in reversed(self.app.screens) if screen.interactive)
            if top is self._copy_flash_screen:
                return self._flash_line(in_panel=True)
        return TextLine(())

    def _end_effort_animation(self) -> None:
        """Drop any effort switch animation and release the frame-loop token it held."""
        self._effort_animation = None
        self.app.scheduler.animate(EFFORT_TOKEN, active=False)
        self.root.sync_ultra_breathe()
        self.app.request_layout()

    def start_effort_animation(self, previous: str, current: str) -> None:
        """Animate the native model's effort slot for a few seconds, when the moment is right for it.

        Plays beside a running request: the waiting row and the header's gauge
        hold separate frame-loop tokens and are painted in the same frame, so a
        switch made while the model answers is seen as well as announced. Skipped
        only under reduced motion, which asks for no motion at all; a gauge that
        was already running is ended rather than left holding its token. That flag
        is read from the running app rather than from the config it came from, so
        this reads the same snapshot every other animation in the tree reads;
        `adopt` is what keeps them in step. The transcript's own row reports the
        change either way, so nothing is lost when the gauge does not appear.
        """
        if self.app.reduced_motion:
            self._end_effort_animation()
            return
        self._effort_animation = (previous, current, monotonic())
        self.app.scheduler.animate(EFFORT_TOKEN, active=True)
        self.root.sync_ultra_breathe()
        self.app.request_layout()

    def _effort_gauge(self) -> EffortFrame | ShimmerFrame | None:
        """Return the gauge for this paint, or None when the switch is over.

        The clock and the state are read here, in the module that set them: an
        animation whose start and whose frame come from two import sites is one
        clock in a running shell and two in a test. Progress is a fraction of
        elapsed time, not a frame count, so the motion is as smooth as the loop
        that paints it and a slow terminal drops frames instead of slowing down.
        A switch to the top of the scale is a different animation, and a longer one:
        light crossing the whole row from right to left, which needs to know how wide
        the row is, so it is told where the gauge starts.
        """
        animation = self._effort_animation
        if animation is None:
            return None
        model = self.model
        if model is None:
            return None
        previous, current, started = animation
        if current in SHIMMER_LEVELS:
            lead = display_width(model.name) + len(f" {SEPARATOR} ")
            reach = max(self.app.width, shimmer_width(lead, len(self.client.efforts), current))
            progress = (monotonic() - started) / shimmer_seconds(current, reach)
            return shimmer_frame(current, self.client.efforts, lead=lead, reach=reach, progress=progress)
        progress = (monotonic() - started) / EFFORT_SECONDS
        return effort_frame(previous, current, self.client.efforts, progress=progress)

    def settle_effort_animation(self) -> None:
        """Repaint while the switch animates, and release the token when it ends."""
        if self._effort_animation is None:
            return
        if self._effort_gauge() is None:
            # Past the last frame: the header goes back to the segments a plugin
            # registered, and the token goes with the animation.
            self._end_effort_animation()
            return
        self.app.invalidate()

    _flash_timer: asyncio.TimerHandle | None = None

    def _cancel_flash_timer(self) -> None:
        timer = self._flash_timer
        if timer is not None:
            timer.cancel()
            self._flash_timer = None

    def _expire_flash(self) -> None:
        self._flash_timer = None
        if self._flash is None:
            return
        if not self._flash_text():
            self.app.invalidate()
        elif self._flash is not None:
            remaining = max(0.0, self._flash[1] - monotonic())
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self._flash_timer = loop.call_later(remaining, self._expire_flash)

    def flash(self, message: str, *, seconds: float = FLASH_SECONDS, level: str = "info") -> None:
        """Say something in the row above the composer, for a few seconds.

        Args:
            message: One line, drawn centred; the row is blank again when it ends.
            seconds: How long it stays.
            level: ``"info"`` is plain accent text, the way a hint reads. ``"success"`` is a
                pill — the text on a raised fill with a check in front — for the one kind of
                message that answers something the reader just did and should be seen to
                have worked.
        """
        self._copy_flash_screen = None
        delay = max(0.0, seconds)
        self._flash = (message, monotonic() + delay, level)
        self._cancel_flash_timer()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            self._flash_timer = loop.call_later(delay, self._expire_flash)
        self.app.request_layout()

    def _flash_line(self, *, in_panel: bool = False) -> TextLine:
        """Return the flash as a styled line, which is what that row paints.

        A plain flash is the accent rather than the muted grey the hints use, and
        nothing more: bold would make the row shout for two seconds. A success is the
        one that has to be *seen* — a copy leaves nothing else on screen to show it
        happened — so it is a pill: the text on the theme's emphasis fill, with a check
        in front. The row's width is the text's, so the fill covers the words and the
        space around them and stops there, which is what makes it a pill rather than a
        stripe across the screen.
        """
        message = self._flash_text()
        if not message or (self._copy_flash_screen is not None and not in_panel):
            return TextLine(())
        theme = self.app.theme
        level = self._flash[2] if self._flash is not None else "info"
        if level == "success":
            fill = theme.selection
            return TextLine(
                (
                    Span(f" {DONE} ", Style(foreground=theme.accent_bright, background=fill, bold=True)),
                    Span(f"{message} ", Style(foreground=theme.text, background=fill)),
                )
            )
        if level == "error":
            fill = blend(theme.surface, theme.error, 0.18)
            return TextLine(
                (
                    Span(" \u2715 ", Style(foreground=theme.error, background=fill, bold=True)),
                    Span(f"{message} ", Style(foreground=theme.text, background=fill)),
                )
            )
        if level == "warning":
            fill = blend(theme.surface, theme.warning, 0.16)
            return TextLine(
                (
                    Span(" ! ", Style(foreground=theme.warning, background=fill, bold=True)),
                    Span(f"{message} ", Style(foreground=theme.text, background=fill)),
                )
            )
        return TextLine((Span(message, Style(foreground=theme.accent)),))

    def _flash_text(self) -> str:
        """Return the flash while it lasts, which is what that row paints."""
        if self._flash is None:
            return ""
        message, expires, _ = self._flash
        if monotonic() >= expires:
            self._flash = None
            self._copy_flash_screen = None
            return ""
        return message

    def settle_flash(self) -> bool:
        """Clear an expired flash and request one repaint; never poll while it is still active."""
        if self._flash is None:
            return False
        if self._flash_text():
            return False
        self._cancel_flash_timer()
        self.app.invalidate()
        return True

    def start_background(self) -> None:
        """Begin the work that belongs behind the first frame.

        The runtime warms — its provider SDK costs a few hundred milliseconds,
        and it starts loading its token counter with it — and the release check
        runs, nothing on screen waits for either, and the first turn awaits the
        same task. Called once the interface is up, whether :meth:`run` put it
        there or the command line painted a frame before this application
        existed.
        """
        self.collector.rest()
        self._background_started = True
        self._announce_degraded_color()
        self._warm_runtime()
        self._run_startup_hooks()
        if self.client.session.locked:
            self._start_lock_watch()
        self._start_messaging()
        self._warm_mentions(self.mentions)
        self._run_workbench_startup()

    def _announce_degraded_color(self) -> None:
        """Warn once on startup when the attached terminal degraded below 256 colours."""
        if self._color_degraded_noticed or self.app.color_depth is None:
            return
        message = degraded_color_notice(self.app.color_depth)
        if message is None:
            return
        self._color_degraded_noticed = True
        self.warning(message)
        self.app.invalidate()

    def _on_color_depth_upgraded(self, depth: ColorDepth) -> None:
        """Note recovery when late XTVERSION probing upgrades a previously warned 16-color session."""
        if not self._color_degraded_noticed or depth < ColorDepth.ANSI256:
            return
        self._color_degraded_noticed = False
        self.notice("terminal identified \u2014 color upgraded to full color")
        self.app.invalidate()

    def _warm_mentions(self, registry: MentionRegistry) -> None:
        """Pre-warm mention providers off the UI thread."""
        for provider in registry.mention_providers:
            provider.warm(on_ready=self._on_mentions_ready)

    def _on_mentions_ready(self) -> None:
        """Refresh the completion menu when a background mention listing finishes, without undoing Escape."""
        cursor_state = (self.composer.text, self.composer.position)
        if getattr(self, "_completions_dismissed_at", None) == cursor_state:
            return
        token = self.composer.text[self.composer.token_start() : self.composer.position]
        if self.completions.visible or token.startswith("@"):
            self._refresh_completions(keep_selection=True)
            self.app.invalidate()

    def _warm_runtime(self) -> None:
        """Start the runtime behind the first frame: its provider, its client, its token counter.

        A machine with no model configured has nothing to build — ``start`` builds a provider from the model in
        use — so the warm-up waits until ``/config`` adds the first one and calls this again. Starting it anyway
        would leave a failed task that the first turn would find, and a build that failed does not build again.
        A shell whose background work never began (a tree driven directly, in a test) has no first frame to warm
        behind, so it waits for its first turn like any other caller.
        """
        if not self._background_started or self._warm is not None or self.model is None:
            return
        self._warm = asyncio.ensure_future(self.agent.runtime.start())
        # Once the SDKs are loaded and the client is built, that heap is permanent: the collector has
        # no reason to walk it again. A warm-up that failed freezes what it did load, which is as true.
        self._warm.add_done_callback(lambda _: freeze_long_lived())

    async def stop_background(self) -> None:
        """Release what :meth:`start_background` began, and end a request still in flight."""
        # Keep the broker socket alive to receive any outstanding approval acknowledgement,
        # but reject inbound chat from the moment shutdown starts.
        self._messaging_live = False
        side = self._clear_side_answer()
        if self._foreground_stop is not None and (
            self._foreground_workspace_write or self._foreground_collaboration == "plan"
        ):
            self._foreground_stop.set()  # Revoke local vendor replies before shutdown first yields.
        await self._stop_operator_inbox()
        history = self._cancel_foreground_history()
        if history is not None:
            await asyncio.gather(history, return_exceptions=True)
        await self._stop_messaging()
        self._stop_lock_watch()
        await self._stop_title_task()
        await self._stop_update_task()
        catalog = self._foreground_catalog_task
        if catalog is not None and not catalog.done():
            catalog.cancel()
            await asyncio.gather(catalog, return_exceptions=True)
        input_tasks = list(self._foreground_input_tasks.values())
        self._foreground_input_tasks.clear()
        for task in input_tasks:
            if not task.done():
                task.cancel()
        if input_tasks:
            await asyncio.gather(*input_tasks, return_exceptions=True)
        self.collector.close()
        self._cancel_flash_timer()
        self._effort_animation = None
        self.app.scheduler.animate(EFFORT_TOKEN, active=False)
        measure, self._measure_task = self._measure_task, None
        if measure is not None:
            # A re-measure still in flight is a wait for the counter, which S8
            # says nothing on screen may pay for and nothing on the way out may
            # hold on to.
            measure.cancel()
            await asyncio.gather(measure, return_exceptions=True)
        await self._stop_turn()
        await self._stop_workbench()
        if side is not None:
            await asyncio.gather(side, return_exceptions=True)
        warm, self._warm = self._warm, None
        if warm is not None:
            # A warm-up still in flight is not worth waiting for: it is a launch
            # that ends before its first turn, and the imports it is running
            # belong to that turn. Cancelling reaches the runtime's own shutdown,
            # which asks the import thread to give up at its next module.
            warm = asyncio.ensure_future(warm)
            warm.cancel()
            # A start that failed is the first turn's error to report, not a
            # reason to keep the process alive or to raise on the way out.
            await asyncio.gather(warm, return_exceptions=True)

    async def _stop_turn(self) -> None:
        """End the turn in flight, if there is one, without waiting for the answer.

        The shell exits when the reader says so, whether or not a request is still
        streaming: that turn was for someone who has already left, and the session
        keeps everything it had already written. Letting it run on is what makes
        leaving feel like it did not work.
        """
        turn, self._task = self._task, None
        if turn is not None and not turn.done():
            turn.cancel()
        if turn is not None:
            await asyncio.gather(turn, return_exceptions=True)
        beside = list(self._now_tasks)
        for task in beside:
            task.cancel()
        await asyncio.gather(*beside, return_exceptions=True)

    def adopt(self, tui: TuiApp) -> None:
        """Move this application's interface into a shell that is already running.

        The command line paints the composer through a ``TuiApp`` it owns, then
        hands that same app here: the tree, the keymap, the command registry,
        and the title move over, so the widgets built here drive the terminal
        that is already taken. The palette is left alone when this application
        lets the terminal choose it, because the runner has already adopted the
        one the terminal asked for.

        What the reader typed into the placeholder's composer comes with it. The box on
        screen is the placeholder's until the swap, a keystroke lands wherever the box is,
        and the application takes a few hundred milliseconds to build — seven hundred to
        twelve hundred on a first run after an install — so a reader who starts typing the
        moment the frame appears would otherwise watch their words vanish when it is replaced.
        The swap happens on the event loop, so no key can arrive between reading the draft and
        writing it.

        Args:
            tui: Running app whose placeholder this application replaces.
        """
        placeholder = self.app
        typed = self._typed_into(tui)
        self.app = tui
        tui.commands = placeholder.commands
        tui.keymap = placeholder.keymap
        # The copy listener travels too: this application installs one to say what
        # was copied, the placeholder carries none, and a copy is handled by the
        # app that ends up running rather than by the one that built the tree.
        tui.set_copy_handler(self._copied)
        if isinstance(tui, TerminalApp):
            tui.inbox_badge = self._inbox_badge
            tui.copy_flash = self._panel_copy_flash
        tui.on_color_depth_upgrade = self._on_color_depth_upgraded
        tui.title = self._terminal_title
        tui.reduced_motion = placeholder.reduced_motion
        tui.icons = placeholder.icons
        tui.auto_theme = placeholder.auto_theme
        if not placeholder.auto_theme:
            tui.theme = placeholder.theme
        tui.set_root(self.root)
        self._sync_pointer_hover_tracking()
        if typed:
            self.composer.set_text(typed)

    @staticmethod
    def _typed_into(tui: TuiApp) -> str:
        """Return the draft in the composer the placeholder tree has, or nothing if it has none."""
        for widget in walk(tui.root):
            if isinstance(widget, TextArea):
                return widget.text
        return ""

    async def dry_run(self, *, width: int = 120, height: int = 40) -> None:
        """Run the whole start, paint one frame, and return.

        Profiling the shell means paying for everything the first frame pays
        for — the widget tree, the keymap, the runtime warming in the
        background, and one paint — without a terminal to sit in. The frame
        goes to a canvas that is thrown away; nothing reaches the screen.

        Args:
            width: Columns to lay the discarded frame out at.
            height: Rows to lay the discarded frame out at.
        """
        # A machine with no model has nothing to warm, and `start` refuses without one: the dry run is about the
        # startup — the tree, the keymap, one paint — so it paints that and leaves the provider alone.
        warm = self.agent.runtime.start() if self.model is not None else None
        self.app.resize(width, height)
        self.app.mount()
        self.app.render()
        # A warm-up that failed is the first turn's to report, exactly as it is
        # when the shell really runs.
        if warm is not None:
            await asyncio.gather(warm, return_exceptions=True)

    # -- commands -----------------------------------------------------------
    @staticmethod
    def _refused_line(error: Exception) -> str:
        """Return what a refused command is shown as, in a reader's words.

        A run already in progress is the SDK's own refusal; the rest are the command's own sentences, which are written
        for a reader already.
        """
        return RUN_IN_PROGRESS if isinstance(error, SessionBusyError) else str(error)

    async def run_side_question(self, question: str, *, draft: str | None = None) -> None:
        """Start a /btw answer without taking the main turn or projector."""
        question = question.strip()
        if not question:
            self.transcript.notice("ask something: /btw <question>")
            return
        if self._side_task is not None and not self._side_task.done():
            self.flash("a /btw question is already running", level="error")
            if draft is not None and not self.composer.text:
                self.composer.set_text(draft)
            return
        if self.model is None:
            self.transcript.error(NO_MODEL_CHOSEN_QUESTION if self.client.models else NO_MODEL_QUESTION)
            self.app.invalidate()
            return
        answer = SideAnswer(question)
        if (primary := self._primary_session_state()) is not None:
            primary.side_answer = answer
        if self._visible_is_primary():
            self.side_answer_panel.set_answer(answer)
        self._side_task = asyncio.create_task(self._stream_side_answer(self.client.session, answer))
        self._side_task.add_done_callback(self._side_answer_done)

    async def _stream_side_answer(self, session: Session, answer: SideAnswer) -> None:
        panel = self.side_answer_panel
        stop: ModelStopped | None = None
        try:
            async with session.side_stream(answer.question) as run:
                async for event in run:
                    primary = self._primary_session_state()
                    if primary is not None:
                        if primary.side_answer is not answer:
                            return
                    elif panel.answer is not answer:
                        return
                    if isinstance(event, TextDelta):
                        answer.body += event.text
                        if panel.answer is answer:
                            panel.body.append(event.text)
                        answer.activity = "Writing answer"
                    elif isinstance(event, (ToolStarted, ServerToolStarted)):
                        answer.tools[event.call_id] = event.name
                    elif isinstance(event, (ToolFinished, ServerToolFinished)):
                        answer.tools.pop(event.call_id, None)
                        answer.activity = "Waiting for model"
                    elif isinstance(event, ReasoningStarted):
                        answer.activity = "Thinking"
                    elif isinstance(event, ReasoningFinished):
                        answer.activity = "Waiting for model"
                    elif isinstance(event, ModelStopped):
                        stop = event
                    elif isinstance(event, Finished) and event.text and stop is None:
                        if answer.body != event.text:
                            answer.body = event.text
                            if panel.answer is answer:
                                panel.body.set_text(event.text)
                    else:
                        continue
                    if panel.answer is answer:
                        panel.refresh()
        except asyncio.CancelledError:
            answer.state = "stopped"
            answer.activity = ""
            raise
        except Exception as error:
            logger.exception("side.failed", extra={"session": session.id})
            answer.state = "failed"
            answer.activity = describe_error(error)
        else:
            if stop is None:
                answer.state = "answered"
                answer.activity = ""
            else:
                answer.state = "stopped"
                answer.activity = stop.message or stop.reason.replace("_", " ")
        finally:
            answer.ended = monotonic()
            if panel.answer is answer:
                panel.refresh()

    def _side_answer_done(self, task: asyncio.Task[None]) -> None:
        # A task cancelled before its first step never enters the stream's finally block.
        if self._side_task is task and (answer := self.side_answer_panel.answer) is not None and answer.ended is None:
            answer.state = "stopped"
            answer.activity = ""
            answer.ended = monotonic()
            self.side_answer_panel.refresh()

    def _interrupt_side_question(self) -> bool:
        task = self._side_task
        if task is None or task.done():
            return False
        task.cancel()
        return True

    def _side_answer_height(self, width: int) -> int:
        preferred = self.side_answer_panel.preferred_height(width)
        if not preferred:
            return 0
        # The box shrinks fixed slots proportionally on overflow. Bound this optional slot first so it cannot
        # crowd out the composer or status row on short terminals.
        height = self.root.rect.height
        outer_slots = [slot for slot in self.root.body.slots if slot.flex == 0]
        inner_slots = [slot for slot in self._main_pane.slots if slot.widget is not self.side_answer_panel]
        other_rows = sum(slot.track().fixed(height, width) for slot in (*outer_slots, *inner_slots))
        available = height - other_rows - 1
        return min(preferred, available) if available >= self.side_answer_panel.minimum_visible_height else 0

    def _has_side_answer(self) -> bool:
        return self.side_answer_panel.answer is not None

    def _clear_side_answer(self) -> asyncio.Task[None] | None:
        # Keep the task reachable until it unwinds, so shutdown can join it and a replacement
        # cannot race the old stream's cleanup.
        if not self._visible_is_primary() and self._workbench is not None:
            active = self._workbench.active_session()
            if active is not None and not active.is_primary_local:
                active.side_answer = None
                side_task = active.side_task
                if side_task is not None and not side_task.done():
                    side_task.cancel()
                if self.side_answer_panel.answer is not None:
                    self.side_answer_panel.set_answer(None)
                return side_task
        if (primary := self._primary_session_state()) is not None:
            primary.side_answer = None
        if self.side_answer_panel.answer is not None:
            self._interrupt_side_question()
            self.side_answer_panel.set_answer(None)
        return self._side_task

    async def _stop_side_answer(self) -> None:
        task = self._clear_side_answer()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
            if self._side_task is task:
                self._side_task = None

    def _clear_primary_side_answer(self) -> asyncio.Task[None] | None:
        """Clear only the primary session's side answer, leaving a visible secondary's answer untouched."""
        if (primary := self._primary_session_state()) is not None:
            primary.side_answer = None
        task = self._side_task
        if task is not None and not task.done():
            self._interrupt_side_question()
        if self._visible_is_primary() and self.side_answer_panel.answer is not None:
            self.side_answer_panel.set_answer(None)
        return task

    async def _stop_primary_side_answer(self) -> None:
        task = self._clear_primary_side_answer()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
            if self._side_task is task:
                self._side_task = None

    def _side_question_running(self) -> bool:
        """Keep legacy plugin asks out of the transcript while retaining their SDK behavior."""
        return self.agent.runtime.sides.pending

    async def prompt(self, text: str, *, shown: str | None = None, cache: str | None = None) -> bool:
        """Run ``text`` as one turn of this conversation, as if the reader had typed it.

        The draft path is taken whole — the echo, ``@`` references, the transcript, the session, the row the
        request ends on — rather than a run of its own, so a command that asks the model something produces a turn
        a reader could have produced. What the command decides is the text; everything after that is the ordinary
        one.

        With ``shown``, the reader sees one thing and the model reads another: the shown text is what the turn
        draws in the transcript, and the text is the instructions the model reads after it. Both are in the message
        the session keeps — the instructions are not dropped, they are only kept out of what is displayed — so a
        later turn, and a restored session, still have them in front of the model.

        The turn is awaited, so the request slot stays the command's until the answer is in: a second draft cannot
        start behind it, and the command reports what it did once it is done.

        ``cache`` is the turn's cache mode (``"read"``, ``"read_write"`` or ``"off"``); a command whose answer nobody
        follows passes ``"read"`` so the request does not extend the provider's cache.
        """
        if not text.strip():
            return False
        if self._updating:
            self.flash("updating ZettCode \u2014 this window takes no input until it is done", level="info")
            return False
        if self.client.session.locked:
            self.flash("this session is open in another ZettCode process; it is read-only here", level="error")
            return False
        display = (shown if shown is not None else text).strip() or text.strip()
        if display == text.strip():
            # No `@` pass here: the SDK resolves the references itself (it is asked for them below), and doing
            # both is how the same instructions once reached the model twice.
            await self._run_prompt(text, (), advance=False, cache=cache)
        else:
            # The brief is not the reader's message: it rides after the shown text, which is what the transcript
            # draws. The SDK keeps both in the message and shows the reader the first.
            await self._run_prompt(display, (), instructions=text, advance=False, cache=cache)
        return True

    async def wait_for_frame(self) -> None:
        """Let the shell draw the row a command has just put up.

        A command such as ``/compact`` adds its working row and then calls into
        code that does a long synchronous stretch before its first ``await``.
        Waiting for the frame here is what turns that row from something in the
        model into something on screen before the stretch starts.
        """
        await self.app.wait_for_frame()

    async def run_continue(self) -> None:
        """Pick up the request that was interrupted, where it stopped, as a turn of the conversation.

        A request can end without finishing: the connection dropped, the reader pressed Esc, the process was killed,
        the model hit its output limit. The history says which, and the library knows what each calls for (see
        :class:`zett_agent.resume.ResumeKind`), so this asks it, tells the reader what it is about to do, and runs
        it. A tool is never run again on its own: the model is told which ones were cut short and decides.

        Like ``/btw`` this is run by the command that owns it, so the busy flag and the request slot are the command
        path's. Unlike ``/btw`` it is part of the conversation, so it may be steered and what it ends on is a reply:
        the follow-ups a stop held go out behind it.
        """
        transcript = self._primary_transcript
        opened = transcript.wait_for_model()
        session = self.client.session.id
        logger.info("continue.start", extra={"session": session})
        try:
            await self.wait_for_frame()
            info = await self.client.session.resumable()
            if info is None:
                message = await self.agent.resume_blocker() or "There is nothing to continue."
                if opened:
                    transcript.settle_wait(message)
                else:
                    transcript.notice(message)
                logger.info("continue.nothing", extra={"session": session})
                return
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError):
                logger.info("continue.stopped", extra={"session": session})
            else:
                logger.exception("continue.preflight_failed", extra={"session": session})
            if opened:
                stopped = isinstance(error, asyncio.CancelledError)
                transcript.settle_wait("Continue stopped" if stopped else "Continue failed")
            raise
        transcript.notice(info.description)
        started = monotonic()
        completed = False
        tally = TurnTally(self.client.usage)
        self._turn_running = True
        self.app.invalidate()
        try:
            if self.messenger is not None:
                self.messenger.answering = None
            self._refresh_tasks()
            await self._wait_for_client()
            async with self.client.session.resume_stream(**self._answers()) as run:
                async for event in run:
                    tally.see(event)
                    self._refresh_tasks()
                    self.app.invalidate()
        except asyncio.CancelledError:
            logger.info("continue.stopped", extra={"session": session})
            transcript.complete_thinking()
            transcript.notice("stopped")
            raise
        except Exception as error:
            logger.exception("continue.failed", extra={"session": session})
            transcript.complete_thinking()
            transcript.error(failure_line(error))
        else:
            completed = True
            if self._visible_is_primary():
                self._follow_ups_held = False
            elif (primary := self._primary_session_state()) is not None:
                primary.follow_ups_held = False
            if transcript.turn_said_nothing():
                transcript.notice(EMPTY_REPLY)
            self._title_session_later(self.client.session.id)
        finally:
            if self.messenger is not None:
                self.messenger.answering = None
            self._close_run()
            if completed:
                transcript.summarize_changes(self.client.workspace)
            seconds = monotonic() - started
            logger.info(
                "continue.end",
                extra={"session": session, "seconds": round(seconds, 3), "completed": completed},
            )
            self._settle_wait(
                f"Continued for {elapsed_text(seconds)} {SEPARATOR} {clock_text()}",
                tally.context(self.client.usage, label="Continued", seconds=seconds, clock=clock_text()),
            )
            self._drop_ask()
            self._turn_running = False
            self._refresh_tasks()
            self.app.invalidate()

    def _model_draft_active(self) -> bool:
        """Return whether the visible or shell draft can still choose a harness model."""
        return self._harness_draft or self._active_workbench_draft() is not None

    def _start_model_discovery(self, *, retry: bool = False) -> None:
        """Probe on demand; only explicitly opening the picker retries a failed probe."""
        if not self._model_draft_active():
            return
        task = self._foreground_catalog_task
        if task is not None:
            if not task.done():
                return
            if not task.cancelled() and not (retry and self._foreground_catalog_fallback):
                return
        if not any(backend.model_discovery or backend.catalog_discovery for backend in external_backends().values()):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._foreground_catalog_task = loop.create_task(self._discover_model_catalog())

    async def _discover_model_catalog(self) -> None:
        draft = self._active_workbench_draft()
        workspace = draft.workspace if draft is not None else self.client.workspace
        if discover_foreground_choices is _DEFAULT_DISCOVER_FOREGROUND_CHOICES:
            catalog, self._foreground_catalog_fallback, discovered_inputs = await discover_foreground_catalogs(
                workspace
            )
            for harness_id, input_catalog in discovered_inputs.items():
                self._record_discovered_input(harness_id, workspace, input_catalog)
        else:
            catalog, self._foreground_catalog_fallback = await discover_foreground_choices(workspace)
        prefix = COMMAND_PREFIX.fullmatch(self.composer.text[: self.composer.token_start()])
        # Refresh an open inline model menu, or one whose prefix matched no rows yet. Do not undo Escape.
        refresh_inline = bool(
            self._model_draft_active()
            and prefix
            and prefix.group(1) == "/model"
            and (self.completions.visible or not self.composer.completion_candidates())
        )
        self._foreground_catalog = catalog
        if not self._model_draft_active():
            return  # The first submitted turn (or a resume) already fixed the binding.
        if self._harness_draft:
            current = self._foreground_choice
            if current is not None:
                updated = next((item for item in self._foreground_catalog if item.argument == current.argument), None)
                if updated is not None:
                    self._foreground_choice = updated
                else:
                    # Do not silently send the next draft to a different model or to the native provider.
                    self.flash(f"{current.argument} is no longer offered. Use /model to choose again.", level="error")
        pages = [
            widget for screen in self.app.screens for widget in walk(screen.widget) if isinstance(widget, ModelPage)
        ]
        # Refresh only the picker of the surface being looked at: a hidden draft or a bound secondary
        # session keeps its own choices even if a probe started before the view changed.
        draft = self._active_workbench_draft()
        if pages:
            if draft is not None:
                from .secondary_host import SecondaryCommandHost

                client = SecondaryCommandHost(self, draft).client
                workbench_current = self._workbench_draft_choice(draft)
                for widget in pages:
                    widget.update_choices(client, self._foreground_catalog, current=workbench_current, bound=False)
            elif self._visible_is_primary() and self._harness_draft:
                for widget in pages:
                    widget.update_choices(
                        self.client, self._foreground_catalog, current=self._foreground_choice, bound=False
                    )
        self.composer._hits = None
        if refresh_inline:
            self._refresh_completions(keep_selection=True)
        self.app.request_layout()

    def _external_model_choices(self) -> tuple[ForegroundChoice, ...]:
        """Offer the same external choices inline, in the picker, and as command arguments."""
        if not self._harness_draft:
            return (self._foreground_choice,) if self._foreground_choice is not None else ()
        return self._foreground_catalog or ()

    def _subcommand_items(self, command: Command, items: tuple[CompletionItem, ...]) -> tuple[CompletionItem, ...]:
        """Keep native command words unless the conversation is already bound to an external harness."""
        if command.name != "/model":
            return items
        if not self._visible_is_primary():
            draft = self._active_workbench_draft()
            if draft is not None:
                self._start_model_discovery()
                current = self._workbench_draft_choice(draft)
                external = tuple(
                    CompletionItem(
                        choice.argument,
                        label=choice.label,
                        description=f"using {choice.title} harness · draft model",
                        final=True,
                        current=choice == current,
                    )
                    for choice in self._draft_model_choices()
                )
                return (*items, *external)
            active = self._workbench.active_session() if self._workbench is not None else None
            if active is not None and active.runtime_kind == "external" and active.harness_id and active.model:
                choice = self._workbench_draft_choice(active)
                if choice is not None:
                    return (
                        CompletionItem(
                            choice.argument,
                            label=choice.label,
                            description=f"using {choice.title} harness · session model · fixed for this session",
                            final=True,
                            current=True,
                        ),
                    )
            return items
        self._start_model_discovery()
        current = self._foreground_choice
        bound = current is not None and not self._harness_draft
        native = () if bound else tuple(item for item in items if not self._external_model_argument(item.value))
        external = tuple(
            CompletionItem(
                choice.argument,
                label=choice.label,
                description=f"using {choice.title} harness · session model"
                + (" · fixed for this session" if bound else ""),
                final=True,
                current=choice == current,
            )
            for choice in self._external_model_choices()
        )
        return (*native, *external)

    @staticmethod
    def _external_model_argument(argument: str) -> bool:
        """Reserve installed harness prefixes; other colons can occur in native model names."""
        prefix, separator, _ = argument.partition(":")
        return bool(separator and prefix in external_backends())

    async def _harness_model(self, argument: str) -> CommandResult | None:
        """Handle external model selection; leave native-only behavior to the registered command."""
        current = self._foreground_choice
        bound = current is not None and not self._harness_draft
        if not argument:
            self._start_model_discovery(retry=True)
        elif self._external_model_argument(argument):
            self._start_model_discovery()
        if (
            argument
            and self._harness_draft
            and self._external_model_argument(argument)
            and not any(choice.argument == argument for choice in self._external_model_choices())
        ):
            # A dynamic catalog (Codex, AGY) may still be probing: a qualified ID given directly
            # must wait for that probe instead of being rejected as unknown.
            task = self._foreground_catalog_task
            if task is None and any(
                backend.model_discovery or backend.catalog_discovery for backend in external_backends().values()
            ):
                self._start_model_discovery()
                task = self._foreground_catalog_task
            if task is not None:
                try:
                    # The probe belongs to the shell, not to this one command: Ctrl-C cancels the
                    # command and must leave the catalog probe running for the next open.
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    if not task.cancelled():
                        raise
        choices = self._external_model_choices()
        if argument:
            if current is not None and not self._harness_draft:
                if argument == current.argument:
                    return CommandResult()
                raise ValueError(f"{current.title} cannot switch models in this session. Use /new.")
            if not self._external_model_argument(argument):
                return None
            if not self._harness_draft:
                raise ValueError("This session is bound to ZettCode. Use /new to choose another harness.")
            choice = next((choice for choice in choices if choice.argument == argument), None)
            if choice is None:
                title = external_backends()[argument.partition(":")[0]].title
                raise ValueError(f"Unknown or unavailable {title} model: {argument}")
            self._use_foreground(choice)
            return CommandResult(relayout=True)
        if not choices:
            return None
        page = ModelPage(
            self.client,
            on_select=self.select_model,
            on_cancel=self.close_page,
            external=choices,
            on_external=self._select_foreground,
            current=current,
            bound=bound,
        )
        return CommandResult(widget=bottom_panel(page, rows=14))

    def _select_foreground(self, choice: ForegroundChoice) -> None:
        """Apply an actual external picker row, never a guess from a native model name."""
        self.close_page()
        if not self._harness_draft:
            if choice != self._foreground_choice:
                self.flash("The harness is already bound. Use /new to choose another.", level="error")
            return
        try:
            if self._busy:
                raise ValueError(f"Cannot choose {choice.title} while the native session is busy or read-only.")
            self._use_foreground(choice)
        except ValueError as error:
            self.transcript.error(str(error))

    def _use_foreground(self, choice: ForegroundChoice) -> None:
        """Apply an unbound external choice without changing the native placeholder's model."""
        if self.client.busy or self.client.session.locked:
            raise ValueError(f"Cannot choose {choice.title} while the native session is busy or read-only.")
        if self._foreground_choice is None or self._foreground_choice.harness != choice.harness:
            self._foreground_workspace_write = choice.harness == "codex" and codex_workspace_write_supported()
            self._foreground_collaboration = "default"
        if self._foreground_choice != choice:
            self._foreground_retry_text = None
        self._foreground_choice = choice
        # Native turn hooks are not fired by a picker or a foreground turn: their host client still
        # points at the native placeholder, not the vendor conversation.
        self._sync_messaging()
        self.composer._hits = None
        self._refresh_completions()
        self._sync_primary_workbench()

    def _mentions_for_workspace(self, workspace: Any) -> MentionRegistry:
        """Return the mention registry with its file provider scoped to ``workspace``."""
        try:
            norm = Path(workspace).expanduser().resolve()
        except (TypeError, OSError):
            return self.mentions
        cached = self._workspace_mentions.get(norm)
        if cached is not None:
            return cached
        primary = Path(self.client.workspace).expanduser().resolve()
        if norm == primary:
            return self.mentions
        providers: list[Any] = []
        for provider in self.mentions.providers:
            if isinstance(provider, MentionProvider) and provider.kind == "file":
                try:
                    provider_type: Any = type(provider)
                    providers.append(provider_type(norm))
                except Exception:  # noqa: BLE001 - a custom provider that cannot be rebuilt keeps the primary
                    providers.append(provider)
            else:
                providers.append(provider)
        registry = MentionRegistry(providers)
        self._workspace_mentions[norm] = registry
        if self._background_started:
            self._warm_mentions(registry)
        return registry

    def _active_mentions(self) -> MentionRegistry:
        workbench = self._workbench
        active = workbench.active_session() if workbench is not None else None
        if active is not None and not active.is_primary_local:
            return self._mentions_for_workspace(active.workspace)
        return self.mentions

    def _foreground_input_key(self, harness_id: str, workspace: Path | None = None) -> str:
        """Return the cache key for an external harness's input catalog, scoped by workspace when secondary."""
        if workspace is None:
            return harness_id
        try:
            resolved = workspace.resolve()
            primary = self.client.workspace.resolve()
        except OSError:
            resolved = workspace
            primary = self.client.workspace
        if resolved == primary:
            return harness_id
        return f"{harness_id}@{resolved}"

    def _active_external_harness(self) -> tuple[str, Path] | None:
        """Return ``(harness_id, workspace)`` when the currently visible session uses an external harness."""
        active = self._workbench.active_session() if self._workbench is not None else None
        if active is not None and not active.is_primary_local:
            if active.runtime_kind == "external" and active.harness_id:
                return (active.harness_id, active.workspace)
            return None
        if self._foreground_choice is not None:
            return (self._foreground_choice.harness, self.client.workspace)
        return None

    def _input_surface(self) -> InputSurface:
        """Return the slash-command and ``@``-mention surface for the active harness."""
        active = self._workbench.active_session() if self._workbench is not None else None
        harness_id: str | None = None
        harness_title = ""
        workspace = self.client.workspace
        session_mode = self._active_session_mode()
        if active is not None and not active.is_primary_local:
            if active.runtime_kind == "external" and active.harness_id:
                harness_id = active.harness_id
                workspace = active.workspace
                backend = external_backends().get(harness_id)
                harness_title = backend.title if backend is not None else harness_id
            else:
                return self._native_surface
        else:
            choice = self._foreground_choice
            if choice is None:
                return self._native_surface
            harness_id = choice.harness
            harness_title = choice.title
        assert harness_id is not None
        cache_key = self._foreground_input_key(harness_id, workspace)
        catalog = self._foreground_inputs.get(cache_key)
        if catalog is None:
            backend = external_backends().get(harness_id)
            catalog = (
                HarnessInputCatalog(commands=backend.descriptor.commands)
                if backend is not None
                else HarnessInputCatalog()
            )
        file_mentions = next(
            (
                provider
                for provider in self._active_mentions().providers
                if isinstance(provider, MentionProvider) and provider.kind == "file"
            ),
            None,
        )

        def _discover() -> None:
            self._start_input_discovery(harness_id, workspace=workspace)

        return ExternalInputSurface(
            harness_id,
            harness_title,
            self._commands,
            catalog,
            file_mentions=file_mentions,
            subcommand_items=self._subcommand_items,
            on_discover=_discover,
            session_mode=session_mode,
        )

    def _start_input_discovery(self, harness_id: str, *, workspace: Path | None = None) -> None:
        """Probe an external harness's workspace commands and mentions in the background."""
        target_ws = workspace if workspace is not None else self.client.workspace
        cache_key = self._foreground_input_key(harness_id, target_ws)
        if cache_key in self._foreground_input_discovered:
            return
        task = self._foreground_input_tasks.get(cache_key)
        if task is not None and not task.done():
            return
        backend = external_backends().get(harness_id)
        if backend is None or (
            getattr(backend, "input_discovery", None) is None and getattr(backend, "catalog_discovery", None) is None
        ):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._foreground_input_tasks[cache_key] = loop.create_task(
            self._discover_harness_input(harness_id, workspace=target_ws)
        )

    def _record_discovered_input(self, harness_id: str, workspace: Path, discovered: HarnessInputCatalog) -> None:
        cache_key = self._foreground_input_key(harness_id, workspace)
        self._foreground_input_discovered.add(cache_key)
        existing = self._foreground_inputs.get(cache_key)
        if existing is not None:
            merged_commands = sanitize_commands((*discovered.commands, *existing.commands))
            merged_mentions = discovered.mentions or existing.mentions
            catalog = HarnessInputCatalog(commands=merged_commands, mentions=merged_mentions)
        else:
            catalog = discovered
        self._foreground_inputs[cache_key] = catalog

    async def _discover_harness_input(self, harness_id: str, *, workspace: Path | None = None) -> None:
        target_ws = workspace if workspace is not None else self.client.workspace
        cache_key = self._foreground_input_key(harness_id, target_ws)
        catalog_task = self._foreground_catalog_task
        if catalog_task is not None and not catalog_task.done():
            try:
                await asyncio.shield(catalog_task)
            except Exception:  # noqa: BLE001 - fall back to dedicated input probe
                pass
            if cache_key in self._foreground_input_discovered:
                return
        backend = external_backends().get(harness_id)
        if backend is None:
            return
        discover_input_fn = getattr(backend, "discover_input", None)
        discover_catalog_fn = getattr(backend, "discover_catalog", None)
        if callable(discover_input_fn) and getattr(backend, "input_discovery", None) is not None:
            discovered = await discover_input_fn(target_ws)
        elif callable(discover_catalog_fn) and getattr(backend, "catalog_discovery", None) is not None:
            _, _, discovered = await discover_catalog_fn(target_ws)
        else:
            return
        self._record_discovered_input(harness_id, target_ws, discovered)
        active_ext = self._active_external_harness()
        if active_ext is not None and self._foreground_input_key(active_ext[0], active_ext[1]) == cache_key:
            self.composer._hits = None
            self._refresh_completions(keep_selection=True)
            self.app.invalidate()

    def _update_foreground_commands(
        self, harness_id: str, commands: tuple[HarnessCommand, ...], *, workspace: Path | None = None
    ) -> None:
        """Merge commands announced by a live external conversation into its cached catalog."""
        if not commands:
            return
        target_ws = workspace if workspace is not None else self.client.workspace
        cache_key = self._foreground_input_key(harness_id, target_ws)
        backend = external_backends().get(harness_id)
        static = backend.descriptor.commands if backend is not None else ()
        existing = self._foreground_inputs.get(cache_key)
        merged = sanitize_commands((*static, *(existing.commands if existing is not None else ()), *commands))
        mentions = existing.mentions if existing is not None else ()
        if existing is not None and existing.commands == merged:
            return
        self._foreground_inputs[cache_key] = HarnessInputCatalog(commands=merged, mentions=mentions)
        active_ext = self._active_external_harness()
        if active_ext is not None and self._foreground_input_key(active_ext[0], active_ext[1]) == cache_key:
            self.composer._hits = None
            if self.completions.visible:
                self._refresh_completions(keep_selection=True)
            self.app.invalidate()

    async def _harness_export(self, argument: str) -> CommandResult:
        """Export the bound foreground external session's local history to Markdown."""
        session = self._foreground_session
        if session is None:
            raise ValueError("Nothing to export yet — send a message first.")
        target = argument.strip() or None
        written = await asyncio.to_thread(session.export_markdown, target)
        return CommandResult(message=f"Exported to `{written}`")

    async def _harness_effort(self, argument: str) -> CommandResult:
        """Use the vendor's choices and confirm while the ordinary command slot is held."""
        from zettcode.sdk.external_session import ForegroundSession

        choice = self._foreground_choice
        assert choice is not None
        session = self._foreground_session
        if (
            session is None
            and self._harness_draft
            and not any(item.argument == choice.argument for item in self._external_model_choices())
        ):
            raise ValueError(f"{choice.argument} is no longer offered. Use /model to choose again.")
        if argument:
            if session is None:
                draft_title = self._normalized_draft_title(self._foreground_draft_title)
                title_kw: dict[str, Any] = {"title": draft_title} if draft_title is not None else {}
                session = await ForegroundSession.create_with_effort(
                    self.client.workspace,
                    choice.harness,
                    choice.model,
                    argument,
                    workspace_write=self._foreground_workspace_write,
                    collaboration_mode=self._foreground_collaboration,
                    **title_kw,
                )
                self._bind_foreground_effort_session(session)
            else:
                await session.use_effort(argument)
            self._foreground_effort = argument
            self.root.sync_ultra_breathe()
            self.transcript.notice(f"{choice.title} confirmed reasoning effort {argument} for the next turn.")
            return CommandResult(relayout=True)

        if session is None:
            backend = external_backends().get(choice.harness)
            if backend is not None and backend.descriptor.capabilities.bound_effort:
                draft_title = self._normalized_draft_title(self._foreground_draft_title)
                title_kw = {"title": draft_title} if draft_title is not None else {}
                session, levels = await ForegroundSession.bind_efforts(
                    self.client.workspace,
                    choice.harness,
                    choice.model,
                    workspace_write=self._foreground_workspace_write,
                    collaboration_mode=self._foreground_collaboration,
                    **title_kw,
                )
                self._bind_foreground_effort_session(session)
            else:
                levels = await ForegroundSession.draft_efforts(
                    self.client.workspace,
                    choice.harness,
                    choice.model,
                    workspace_write=self._foreground_workspace_write,
                    collaboration_mode=self._foreground_collaboration,
                )
            current = levels.current
        else:
            levels = await session.efforts()
            current = session.saved_effort()
            if current is not None and all(level.id != current for level in levels.options):
                self.transcript.notice(f"Saved reasoning effort {current} is no longer offered; choose another level.")
            if current is None:
                current = levels.current
        if not levels.options:
            return CommandResult(message=f"{choice.title} does not offer reasoning effort for {choice.model}.")

        def select(level: str) -> None:
            self.close_page()
            # Route through the same idle guard as a typed choice. No announcement before the awaited result.
            if self._foreground_choice == choice and self._foreground_session is session:
                self.submit(f"/effort {level}", command=True)

        page = EffortPage(
            tuple(level.id for level in levels.options),
            current,
            notes={level.id: level.description for level in levels.options},
            on_select=select,
            on_cancel=self.close_page,
        )
        return CommandResult(widget=bottom_panel(page, rows=EFFORT_ROWS))

    def _bind_foreground_effort_session(self, session: ForegroundSession) -> None:
        self._foreground_session = session
        self._foreground_draft_title = None
        self._harness_draft = False
        self._sync_messaging()
        self.composer._hits = None
        self._refresh_completions()
        self._sync_primary_workbench()

    def _lookup(self, value: str) -> tuple[Command | None, str]:
        """Split a typed line into the host command it names and its argument.

        The one place a draft is cut apart, so the composer, the router, and the
        queue all agree on what ``/name argument`` means. An unknown name answers
        ``None`` and the whole tail as the argument.
        """
        name, argument = (value.split(None, 1) + [""])[:2] if value.strip() else ("", "")
        return next((item for item in self._commands if item.name == name), None), argument.strip()

    def _is_command(self, value: str) -> bool:
        """Return whether a draft is a command: it opens with the name of one the active surface has.

        ``/usr/bin`` or ``/tmp is full`` or a typo is not one. It is text, and goes to the model like any other.
        This is the same test the composer paints a command by, so what is drawn as a command is what runs as one.
        """
        if not value.startswith("/") or not value.strip():
            return False
        return self._input_surface().is_command(value.split(None, 1)[0])

    def stop_working_command(self) -> bool:
        """Stop a command that handed over work, as Escape does; report whether one was working.

        Enter on an empty draft means this: the reader has nothing to say and is not waiting behind a summary. The
        row settles ``stopped``, and what was queued behaves as it does after Escape.
        """
        if not (self._busy and self._command_working):
            return False
        if self._task is not None and not self._task.done():
            self._task.cancel()
        return True

    def _command_policy(self, command: Command, argument: str) -> BusyPolicy | None:
        try:
            return command.busy_policy(argument)
        except Exception as error:  # noqa: BLE001 - keep a plugin's policy bug out of key dispatch
            logger.exception("command.policy_failed", extra={"command": command.name})
            self.transcript.error(f"{command.name}: {describe_error(error)}")
            self.app.invalidate()
            return None

    def _run_command_now(self, command: Command, argument: str, *, draft: str) -> None:
        """Run a command beside the request in flight, without taking the busy state.

        ``_run_command`` owns everything about a run being in progress: it sets the busy flag,
        the activity and the task, and when it ends it clears them and settles the waiting
        messages. Done for a command typed during a request, that would end the request's
        busy state under it and hand the unread steering back as if the request were over. So
        this does none of that. The handler runs on a task of its own, its result is shown the
        way any command's is, and Ctrl-C and Escape still mean the request.

        A failure is reported in the conversation: a command that did nothing and said nothing is
        worse than one that failed.

        Args:
            command: The command, whose ``when_busy`` is ``"now"``.
            argument: What followed its name.
        """
        task = asyncio.create_task(self._execute_now(command, argument, draft=draft))
        self._now_tasks.add(task)
        task.add_done_callback(self._now_tasks.discard)

    def _interrupt_background_commands(self) -> bool:
        tasks = [task for task in self._now_tasks if not task.done()]
        for task in tasks:
            task.cancel()
        return bool(tasks)

    async def _execute_now(self, command: Command, argument: str, *, draft: str) -> None:
        """Await one handler and show what it returned, or why it could not."""
        target_transcript = self.transcript
        origin_key = self._workbench.active_session_key if self._workbench is not None else None
        try:
            result = await self._harness_model(argument) if command.name == "/model" else None
            if result is None:
                result = await command.handler(CommandContext(argument=argument, ui=self, host=self, draft=draft))
            if result.run is not None:
                if result.intro:
                    self.flash(result.intro)
                result = await result.run
        except COMMAND_ERRORS as error:
            logger.warning("command.refused", extra={"command": command.name, "reason": str(error)})
            target_transcript.error(self._refused_line(error))
        except Exception as error:  # noqa: BLE001 - a command's bug is reported, never swallowed
            logger.exception("command.failed", extra={"command": command.name})
            target_transcript.error(f"{command.name}: {describe_error(error)}")
        else:
            still_visible = (
                origin_key is None or self._workbench is None or self._workbench.active_session_key == origin_key
            )
            self._apply_result(result, transcript=target_transcript, show_widget=still_visible)
        self.app.invalidate()

    def _queue_command(self, value: str) -> None:
        """Hold one typed command until the request in flight is done."""
        self._pending.append(value)
        self.transcript.notice(f"queued for after this request ({len(self._pending)} waiting)")
        self.app.invalidate()

    def _start_next_command(self) -> None:
        """Run what was typed while the finished request was busy: a command, then follow-ups.

        A queued command goes first. It was typed as a command, and a command such as
        ``/btw`` does not join the conversation, so it cannot put a follow-up's answer out of
        order. Follow-ups then go out one at a time: each is a turn of its own, and the next
        waits for that turn to end. They go out only while the list is not held: after a
        request that was stopped or failed it is, and it stays so until a reply completes.

        The queues go in that order, and the relay's batch is the third: a message another session sent waits behind
        what the reader queued. The inbox is last because its own wake-up lands while this shell is still marked busy
        — the runtime counts a request as ended before the shell does — so it is asked again here, where nothing runs
        and :meth:`~zettcode.messaging.inbox.Inbox.start_with` drains what waited.
        """
        if self._primary_running or not self._visible_is_primary():
            return
        if self._foreground_choice is not None:
            if self._follow_ups and not self._follow_ups_held:
                self._start_follow_up()
            else:
                self._start_next_relayed()
            return
        if self._pending:
            self._task = asyncio.create_task(self._run_command(self._pending.pop(0)))
        elif self._follow_ups and not self._follow_ups_held:
            self._start_follow_up()
        else:
            self._start_next_relayed()
            if not self._busy:
                self._start_inbox()

    def submit(self, value: str, *, command: bool | None = None) -> bool | None:
        """Start a turn or a slash command, or take a message typed while one runs.

        Plain text typed during a request is not refused. The reader is asked
        whether it should steer — handed to the agent now, adopted at its next
        model or tool boundary — or follow up, held and sent as a turn of its own
        when the request ends; either way a list above the composer shows it until
        then. A slash command is refused while one runs, because there is no
        running request to steer — unless the command itself says otherwise with
        ``when_busy``: ``"queue"`` holds the draft and runs it the moment the request
        in flight ends, and ``"now"`` runs it at once, beside the request.

        Args:
            value: Draft text from the composer.
            command: Whether the draft is a slash command. Only a command is looked up and run as one; any
                other text, whatever it starts with, is a message and is never checked against the commands.
                Left out, it is worked out from the draft (see :meth:`_is_command`).

        Returns:
            False when the draft was refused; returning a true value also
            clears the composer.
        """
        explicit_command = command
        if command is None:
            command = self._is_command(value)
        if self._updating:
            # The installation is being replaced under this process: nothing typed now can be run against it, and a
            # half-installed package is not a thing to hand a prompt to.
            self.flash("updating ZettCode \u2014 this window takes no input until it is done", level="info")
            return False
        # A visible secondary uses its own harness surface; allow unbound drafts to run `/harness <name>`.
        if (
            explicit_command is not False
            and value.startswith("/")
            and (self._foreground_choice is None or not self._visible_is_primary())
        ):
            active = self._workbench.active_session() if self._workbench is not None else None
            first_word = value.strip().split(None, 1)[0].lower() if value.strip() else ""
            is_draft_harness = (
                first_word == "/harness"
                and active is not None
                and not active.is_primary_local
                and active.session_id is None
            )
            if not is_draft_harness:
                route = self._input_surface().route_submit(value)
                if isinstance(route, BlockedCommandRoute):
                    self.flash(route.reason, level="error")
                    return False
        if (handled := self._workbench_submit(value, command=command)) is not None:
            return handled
        if command and not self._visible_is_primary():
            # Shell-global commands (/quit, /keybinds, /theme, /sidebar, /config, /statusline, /pet, /inbox)
            # must stay available even while a secondary session is busy.
            chosen, argument = self._lookup(value)
            if chosen is not None:
                if chosen.name in ("/quit", "/exit") and self._workbench_confirm_exit():
                    return True
                self._run_command_now(chosen, argument, draft=value)
                return True
        if not self._busy and (self._harness_draft or self._foreground_choice is not None):
            if self._task is not None and not self._task.done() and self._task is not asyncio.current_task():
                self._refuse_busy()
                return False
        if (choice := self._foreground_choice) is not None:
            if self._busy:
                if command and self._turn_running:
                    chosen, argument = self._lookup(value)
                    if (
                        chosen is not None
                        and chosen.name in ("/inbox", "/tree", "/bash", "/usage")
                        and chosen.busy_policy(argument) == "now"
                    ):
                        from .widgets.harness_approval_page import HarnessApprovalPage
                        from .widgets.live_question_page import LiveQuestionPage

                        widget = next(screen.widget for screen in reversed(self.app.screens) if screen.interactive)
                        if not any(
                            (isinstance(child, LiveQuestionPage) and child.foreground)
                            or (choice.harness == "codex" and isinstance(child, HarnessApprovalPage))
                            for child in walk(widget)
                        ):
                            self._run_command_now(chosen, argument, draft=value)
                            return True
                if not command and self._turn_running and self._foreground_session is not None:
                    parts = tuple(self.composer.parts())
                    if value.strip() or carries_image(parts):
                        backend = external_backends().get(choice.harness)
                        if carries_image(parts) and (backend is None or backend.descriptor.capabilities.text_only):
                            self.flash(
                                f"{choice.title} foreground sessions take plain text only (no images).", level="error"
                            )
                            return False
                        return self._queue_follow_up(FollowUp(value, parts or (value,)), slot=self._editing_slot)
                self._refuse_busy()
                return False
            if explicit_command is False:
                return self._submit_foreground(value)
            route = self._input_surface().route_submit(value)
            if isinstance(route, HostCommandRoute):
                command = True
            elif isinstance(route, BlockedCommandRoute):
                self.flash(route.reason, level="error")
                return False
            elif isinstance(route, (HarnessCommandRoute, PromptRoute)):
                return self._submit_foreground(value)
        if self.client.session.locked and not command:
            # Only commands are taken, which is how a reader leaves: the composer does not let anything else be
            # typed, and this is for what arrives some other way (a draft that was there already, a recall).
            self.flash("this session is open in another ZettCode process; it is read-only here", level="error")
            return False
        if command and (not self._busy or self._command_working):
            chosen, argument = self._lookup(value)
            if chosen is not None and chosen.background:
                if self._busy and self._command_policy(chosen, argument) != "now":
                    self._refuse_busy()
                    return False
                self._run_command_now(chosen, argument, draft=value)
                return True
        if self._busy and self._command_working:
            # A command is working, not a request: the reader is not steering anything, and waiting for a summary
            # they no longer want is worse than stopping it. The draft is taken once the command has stopped.
            self._next_draft = (value, bool(command))
            if self._task is not None and not self._task.done():
                self._task.cancel()
            return True
        if self._busy:
            if command:
                # Which commands are taken mid-request is the command's own
                # decision, not a name the shell knows: a queued one runs the
                # moment the request in flight ends.
                chosen, argument = self._lookup(value)
                if chosen is None:
                    self._refuse_busy()
                    return False
                policy = self._command_policy(chosen, argument)
                if policy is None:
                    return False
                if policy == "prompt" and chosen.build_prompt is not None:
                    return self._send_while_busy(value, command=True)
                if policy not in ("now", "queue"):
                    self._refuse_busy()
                    return False
                if policy == "now":
                    if not self._turn_running:
                        # "Now" means beside a request, and there is none: a resume, a fork or a new session is
                        # holding the shell, and it is about to replace the conversation this command would act
                        # on. Refusing is what happened before the command asked for "now" at all.
                        self._refuse_busy()
                        return False
                    self._run_command_now(chosen, argument, draft=value)
                    return True
                self._queue_command(value)
                return True
            if not value.strip():
                self._refuse_busy()
                return False
            # Plain text during a request is one of two things, and the text does not say
            # which: see :mod:`zettcode.app.ui.followups`.
            return self._send_while_busy(value)
        if command:
            self._task = asyncio.create_task(self._run_command(value))
        else:
            # A machine with no model runs nothing that is asked of it, and says what to set up instead of taking
            # the draft away: the words stay in the box, so setting the model up is all that is left to do. This is
            # checked before the parts are taken, because nothing downstream of here has a model to ask about.
            if self.model is None:
                self.transcript.error(NO_MODEL_CHOSEN_ASKED if self.client.models else NO_MODEL_ASKED)
                self.app.invalidate()
                return False
            # The parts are taken before the composer is cleared, and keep the
            # order the chips sit in, so text and pictures stay interleaved.
            parts = mention_parts(self.composer.parts(), self.mentions)
            if carries_image(parts) and not self.model.multimodal:
                # A pasted base64 image reaches the composer without the shell
                # having seen the clipboard, so the model's own limits are
                # checked again here rather than only when Ctrl-V runs.
                self.transcript.error(f"{self.model.name} does not take images")
                self.app.invalidate()
                return False
            self._task = asyncio.create_task(self._run_prompt(value, parts, instructions=None))
        return True

    def _submit_foreground(self, value: str) -> bool:
        """Validate without expanding host references, then reserve the foreground request slot."""
        parts = tuple(self.composer.parts())
        if not value.strip() and not carries_image(parts):
            return False
        choice = self._foreground_choice
        assert choice is not None
        if self._harness_draft and not any(item.argument == choice.argument for item in self._external_model_choices()):
            self.flash(f"{choice.argument} is no longer offered. Use /model to choose again.", level="error")
            return False
        backend = external_backends().get(choice.harness)
        if carries_image(parts) and (backend is None or backend.descriptor.capabilities.text_only):
            self.flash(f"{choice.title} foreground sessions take plain text only (no images).", level="error")
            return False
        self._harness_draft = False
        self._foreground_retry_text = None
        self._refresh_completions()
        self._start_foreground(value, parts=parts)
        return True

    def _start_foreground_relay(self, relayed: Relayed) -> None:
        self._start_foreground(relayed.text, relayed=relayed)

    def _start_foreground(
        self, value: str, *, relayed: Relayed | None = None, parts: Sequence[PromptPart] = ()
    ) -> None:
        choice = self._foreground_choice
        assert choice is not None
        from zettcode.sdk.external_session import ForegroundStop

        backend = external_backends().get(choice.harness)
        live_review = self._foreground_workspace_write or self._foreground_collaboration == "plan"
        self._foreground_stop = (
            (ForegroundStop() if live_review else asyncio.Event())
            if backend is not None
            and (
                backend.descriptor.capabilities.foreground_interrupt
                or backend.descriptor.capabilities.daemon_read_only
                or (
                    backend.descriptor.capabilities.foreground_broker
                    and choice.harness in self.agent.runtime.config.trusted_foreground_harnesses
                )
            )
            and backend.descriptor.capabilities.interrupt_timeout is not None
            else None
        )
        self._turn_running = True
        self._set_busy(True)
        if self._visible_is_primary():
            self._activity = Activity.RUNNING
        turn = (
            self._run_foreground(value, parts=parts)
            if relayed is None
            else self._run_foreground(value, relayed=relayed)
        )
        self._task = asyncio.create_task(turn)
        self._task.add_done_callback(self._foreground_done)
        self.app.invalidate()

    def _foreground_done(self, task: asyncio.Task[None]) -> None:
        # A cancellation before the coroutine first runs cannot execute its finally block.
        if task.cancelled() and self._task is task:
            self._settle_queues(completed=False, turn=True)
            if (choice := self._foreground_choice) is not None:
                self._settle_wait(f"{choice.title} stopped")
            self._finish_foreground()

    def _finish_foreground(self) -> None:
        self._foreground_stop = None
        self._turn_running = False
        self._set_busy(False)
        if self._visible_is_primary():
            self._activity = Activity.READY
        self._clear_primary_pending()
        self.app.invalidate()
        if self._visible_is_primary() and self._follow_ups and not self._follow_ups_held:
            self._start_follow_up()
        elif self._foreground_relay is not None and self._visible_is_primary():
            self._start_next_relayed()

    async def _run_foreground(
        self, value: str, *, relayed: Relayed | None = None, parts: Sequence[PromptPart] = ()
    ) -> None:
        """Open the bound harness and stream into the transcript without calling the native client."""
        import base64

        from zettcode.harness import (
            ApprovalDecision,
            AssistantText,
            EphemeralEvent,
            Prompt,
            ReasoningPreview,
            ToolCall,
            ToolOutcome,
            ToolProgress,
            UsageUpdated,
            VisibleEvent,
        )
        from zettcode.harness import Image as HarnessImage
        from zettcode.plugin_api.entries import ThinkingEntry
        from zettcode.sdk.external_session import ForegroundSession, ForegroundStop

        raw_images = tuple(part for part in parts if isinstance(part, tuple))
        prompt_images = tuple(
            HarnessImage(media_type=media_type, data=base64.b64encode(data).decode("ascii"))
            for data, media_type in raw_images
        )
        prompt_payload = Prompt(value, prompt_images)

        task = asyncio.current_task()
        choice = self._foreground_choice
        assert choice is not None
        started = monotonic()
        outcome = f"{choice.title} failed"
        completed = False
        streamed = False
        preview: MarkdownEntry | None = None
        thinking_preview: ThinkingEntry | None = None
        tool_calls = 0
        failed_tools = 0
        before_usage = self._foreground_usage
        turn_summary: TurnContext | None = None

        def on_preview(delta: str | None) -> None:
            nonlocal preview
            if preview is not None or delta is not None:
                preview = self._primary_transcript.preview_answer(preview, delta)
                self.app.invalidate()

        def clear_thinking_preview() -> None:
            nonlocal thinking_preview
            if thinking_preview is not None:
                thinking_preview = self._primary_transcript.preview_thinking(thinking_preview, None)
                self.app.invalidate()

        def on_ephemeral(event: EphemeralEvent) -> None:
            nonlocal thinking_preview
            if isinstance(event, ReasoningPreview):
                if thinking_preview is not None or event.delta is not None:
                    thinking_preview = self._primary_transcript.preview_thinking(thinking_preview, event.delta)
                    self.app.invalidate()
            elif isinstance(event, ToolProgress):
                self._primary_transcript.append_tool_progress(event.call_id, event.text)
                self.app.invalidate()
            elif isinstance(event, UsageUpdated):
                if session is not None and self._foreground_session is session:
                    updated = self._foreground_usage.with_live(event)
                    if updated != self._foreground_usage:
                        self._foreground_usage = updated
                        self.app.invalidate()

        def on_plan(items: tuple[tuple[str, str], ...]) -> None:
            if self._foreground_choice is choice:
                self._foreground_tasks = items
                self._refresh_tasks()

        def on_event(event: VisibleEvent) -> None:
            nonlocal streamed, tool_calls, failed_tools
            on_preview(None)
            clear_thinking_preview()
            streamed |= isinstance(event, AssistantText) and bool(event.text)
            if isinstance(event, ToolCall):
                tool_calls += 1
            elif isinstance(event, ToolOutcome) and event.error:
                failed_tools += 1
            draw_event(self._primary_transcript, event, harness=choice.harness, on_plan=on_plan)
            self.app.invalidate()

        messenger: SessionLink | None = None
        detach: Callable[[], None] | None = None
        session: ForegroundSession | None = None
        created_draft_title: str | None = self._foreground_draft_title
        fresh_codex_write = (
            choice.harness == "codex" and self._foreground_workspace_write and self._foreground_session is None
        )
        observed = False

        def sync_auto_title() -> None:
            if relayed is not None or session is None or self._foreground_session is not session:
                return
            read_title = getattr(session, "saved_title", None)
            saved = read_title() if callable(read_title) else None
            if not saved:
                return
            placeholders = (None, "", "New session", UNTITLED_SESSION, choice.title)
            if self._visible_is_primary() and self._session_title in placeholders:
                self._session_title = saved
            if self._workbench is not None and self._primary_session_key is not None:
                primary = self._workbench.sessions.get(self._primary_session_key)
                if primary is not None and primary.title in placeholders:
                    primary.title = saved
            self._sync_messaging()
            self._invalidate_workbench()

        def ready() -> None:
            nonlocal fresh_codex_write
            fresh_codex_write = False
            sync_auto_title()
            self._sync_messaging()

        def on_commands(commands: tuple[HarnessCommand, ...]) -> None:
            self._update_foreground_commands(choice.harness, commands)

        try:
            if relayed is None:
                self._primary_transcript.user_message(value, images=raw_images)
            else:
                self._primary_transcript.relayed_message(relayed)
            self._primary_transcript.wait_for_model(choice.title, tips=False)
            session = self._foreground_session
            if session is None:
                draft_title = self._normalized_draft_title(self._foreground_draft_title)
                created_draft_title = draft_title
                title_kw: dict[str, Any] = {"title": draft_title} if draft_title is not None else {}
                session = ForegroundSession.create(
                    self.client.workspace,
                    choice.harness,
                    choice.model,
                    workspace_write=self._foreground_workspace_write,
                    collaboration_mode=self._foreground_collaboration,
                    **title_kw,
                )
                self._foreground_session = session
                self._foreground_draft_title = None
                self._sync_messaging()
                self._sync_primary_workbench()

            def is_current() -> bool:
                return self._task is task and self._foreground_session is session and self._foreground_choice is choice

            async def approve(request: ApprovalRequest, capability: ApprovalCapability) -> ApprovalDecision:
                if choice.harness == "codex" and any(not task.done() for task in self._now_tasks):
                    return ApprovalDecision.DENY
                return await self._foreground_approval(
                    choice.title, request, capability, is_current=is_current, codex=choice.harness == "codex"
                )

            async def ask(request: QuestionRequest) -> tuple[QuestionAnswer, ...] | None:
                # A busy /inbox command may be loading its page off-thread. Do not open a
                # question underneath a panel that is already on its way.
                if any(not task.done() for task in self._now_tasks):
                    self._primary_transcript.notice("External question declined because another panel is opening.")
                    self.app.invalidate()
                    return None
                return await self._foreground_question(
                    choice.title, request, is_current=is_current, codex=choice.harness == "codex"
                )

            backend = external_backends().get(choice.harness)
            present_preview = (
                on_preview if backend is not None and backend.descriptor.capabilities.foreground_preview else None
            )
            stop = self._foreground_stop
            if isinstance(stop, ForegroundStop) and self.app.presenting:
                detach = self.app.on_presentation_end(stop.revoke)
            if relayed is not None and not (self._foreground_broker_binding() is session and self._messaging_live):
                raise RuntimeError("This foreground session is no longer accepting broker messages")
            if self._foreground_broker_binding(allow_unbound=relayed is None) is session:
                messenger = self.messenger if self._messaging_live else None

                def messaging_current() -> bool:
                    return (
                        self._messaging_live
                        and self.messenger is messenger
                        and is_current()
                        and self._foreground_broker_binding() is session
                    )

                tools: tuple[Tool, ...] = ()
                if messenger is not None:
                    messenger.answering = relayed
                    tools = messaging_tools(
                        messenger, session.id, messaging_current, messaging_only=choice.harness == "codex"
                    )
                end = await session.prompt(
                    prompt_payload,
                    on_event=on_event,
                    stop=stop,
                    on_approval=approve if self.app.presenting else None,
                    on_question=ask if self.app.presenting else None,
                    is_current=messaging_current if relayed is not None else is_current,
                    tools=tools,
                    relayed=relayed,
                    on_preview=present_preview,
                    on_ephemeral=on_ephemeral,
                    on_ready=ready,
                    on_commands=on_commands,
                )
            elif stop is not None:
                end = await session.prompt(
                    prompt_payload,
                    on_event=on_event,
                    on_approval=approve if self.app.presenting else None,
                    on_question=ask if self.app.presenting else None,
                    stop=stop,
                    on_preview=present_preview,
                    on_ephemeral=on_ephemeral,
                    on_ready=ready,
                    on_commands=on_commands,
                )
            elif self.app.presenting:
                end = await session.prompt(
                    prompt_payload,
                    on_event=on_event,
                    on_approval=approve,
                    on_question=ask,
                    on_preview=present_preview,
                    on_ephemeral=on_ephemeral,
                    on_ready=ready,
                    on_commands=on_commands,
                )
            else:
                end = await session.prompt(
                    prompt_payload,
                    on_event=on_event,
                    on_preview=present_preview,
                    on_ephemeral=on_ephemeral,
                    on_ready=ready,
                    on_commands=on_commands,
                )
            on_preview(None)
            clear_thinking_preview()
            sync_auto_title()
            if self._foreground_session is session:
                self._foreground_usage = before_usage.observe(end.telemetry)
                if end.telemetry is not None:
                    self._foreground_model = end.telemetry.model or self._foreground_model
                    self._foreground_effort = end.telemetry.effort or self._foreground_effort
                observed = True
            if end.interrupted:
                outcome = f"{choice.title} stopped"
            elif end.error:
                self._primary_transcript.error(end.error)
            else:
                elapsed = monotonic() - started
                clock = clock_text()
                outcome = f"Processed for {elapsed_text(elapsed)} {SEPARATOR} {clock}"
                completed = True
                self._primary_transcript.complete_thinking()
                if end.text and not streamed:
                    self._primary_transcript.append_answer(end.text)
                if self._primary_transcript.turn_said_nothing():
                    self._primary_transcript.notice(f"{choice.title} returned no reply.")
                self._primary_transcript.summarize_changes(self.client.workspace)
                turn_usage = self._external_turn_usage(before_usage, end.telemetry)
                turn_summary = TurnContext("Processed", elapsed, clock, turn_usage, tool_calls, failed_tools)
        except asyncio.CancelledError:
            outcome = f"{choice.title} stopped"
        except Exception as error:
            logger.exception("foreground_turn.failed")
            self._primary_transcript.error(f"{choice.title}: {describe_error(error)}")
            if (
                fresh_codex_write
                and relayed is None
                and self._task is task
                and self._foreground_choice is choice
                and self._foreground_session is session
            ):
                # Before on_ready the SDK has not submitted the prompt. Drop only the active shell
                # binding; never delete or rewrite a journal another process may already have seen.
                self._foreground_session = None
                self._foreground_draft_title = created_draft_title
                self._harness_draft = True
                self._foreground_retry_text = value
                self.composer._hits = None
                self._refresh_completions()
                self._sync_primary_workbench()
                self._primary_transcript.notice(
                    "Your prompt is saved. Run /codex read-only, then press Enter to resubmit."
                )
        finally:
            on_preview(None)
            clear_thinking_preview()
            if not observed and session is not None and self._foreground_session is session:
                self._foreground_usage = before_usage.observe(None)
            if detach is not None:
                detach()
            if messenger is not None:
                messenger.answering = None
            self._close_run()
            self._settle_queues(completed=completed, turn=True)
            self._settle_wait(outcome, turn=turn_summary)
            self._clear_primary_pending()
            self._finish_foreground()

    @staticmethod
    def _external_turn_usage(before: ExternalUsage, telemetry: object) -> Usage:
        """Build a per-turn Usage snapshot from external TurnTelemetry for the settled turn line."""
        from zettcode.daemon.external_usage import generation_seconds, tokens
        from zettcode.harness import TurnTelemetry

        if not isinstance(telemetry, TurnTelemetry):
            return Usage()
        inp = tokens(telemetry.input_tokens)
        out = tokens(telemetry.output_tokens)
        cached = tokens(telemetry.cached_input_tokens)
        if telemetry.thread_totals:
            baseline = before.thread_baseline()
            if baseline is None:
                # A snapshot after a gap or an unknown start has no attributable delta for this turn.
                return Usage()
            inp = max(0, inp - baseline[0]) if inp is not None else None
            out = max(0, out - baseline[1]) if out is not None else None
            if before.cache is None and baseline[0] > 0:
                cached = None
            elif cached is not None:
                prev_cached = before.cache.read_tokens if before.cache is not None else 0
                cached = max(0, cached - prev_cached)
        if inp is None and out is None:
            return Usage()
        input_total = inp or 0
        cache_ok = cached is not None and input_total > 0 and cached <= input_total
        # A vendor's cumulative API time is paired only with a known baseline; a per-turn window is used as
        # reported. A thread-total snapshot carries the thread's cumulative count, which is not this turn's
        # model calls; only a per-turn report is shown, else the observed turn keeps tokens visible.
        seconds = generation_seconds(telemetry.generation_seconds)
        if seconds is None and not telemetry.thread_totals:
            seconds = before.cumulative_window(generation_seconds(telemetry.generation_total_seconds))
        calls = tokens(telemetry.requests)
        requests = calls if calls is not None and calls > 0 and not telemetry.thread_totals else 1
        return Usage(
            input_tokens=input_total,
            output_tokens=out or 0,
            cache_read_tokens=cached if cache_ok and cached is not None else 0,
            seconds=seconds or 0.0,
            requests=requests,
            cache_reported=cache_ok,
        )

    def _steer_command(self, value: str) -> bool:
        """Expand an opted-in command without starting a turn or running a UI handler."""
        command, argument = self._lookup(value)
        if command is None or command.build_prompt is None:
            return False
        try:
            result = command.build_prompt(CommandContext(argument=argument, ui=self, host=self, draft=value))
            if not result.prompt.strip():
                return False
            shown = result.shown or value
            instructions = result.prompt if shown != result.prompt else None
            key = self.client.session.steer(shown, mentions=True, instructions=instructions)
        except Exception as error:  # noqa: BLE001 - report failed plugin builders without losing the draft
            self.transcript.error(f"{command.name}: {describe_error(error)}")
            return False
        if key is None:
            return False
        self._queue_steering(value, key, (value,), command=True)
        if result.notification:
            self.notify(result.notification, level="success")
        return True

    def _queue_steering(
        self, value: str, key: str | None = None, parts: Sequence[PromptPart] = (), *, command: bool = False
    ) -> None:
        """Show one message waiting for the agent to adopt it.

        Args:
            value: The message as the list shows it.
            key: What the agent will call it when it adopts it. For text that is the text; for a
                message with pictures it is not, because the pictures split the text into runs
                that the agent's own ``text`` joins with line breaks, and matching on the typed
                text would leave the row in the list for good.
            parts: The message as the parts of a turn, kept so that a message the agent never
                read can be handed back with its pictures.
        """
        self._steering.append(value)
        self._steering_meta.append((value if key is None else key, FollowUp(value, tuple(parts) or (value,), command)))
        self._steering_sent += 1
        self.steering.set_messages(self._steering)
        self.app.request_layout()
        self.app.invalidate()

    def _refuse_busy(self) -> None:
        """Tell the reader a draft cannot be taken while a request runs."""
        self.transcript.notice("busy \u2014 Ctrl-C stops the current request")
        self.app.invalidate()

    def _close_run(self) -> None:
        """Close any row the request left open when it ended.

        A tool call whose result never arrives — the reader stopped the request,
        or it failed — would otherwise keep saying ``Running…`` for the rest of
        the session, with a timer an animation step keeps bringing up.
        """
        self._primary_transcript.finish_running_rows("Result unavailable (request ended)")

    def _settle_wait(self, text: str, turn: TurnContext | None = None) -> None:
        """Leave the line a request ended on in the pinned row, or as a notice.

        The wait row is the last line of the transcript while the request runs,
        so it is where a reader looks for the outcome, and it is settled whether
        the run answered, failed, or was stopped. A run that never opened one —
        a command working on its own — still gets the line, as a notice.

        Args:
            text: The line to leave behind, such as ``Processed for 12s · 22:53``.
            turn: What the request came to. The line is then made of the items the plugins registered for it
                (the program's own, and any a plugin added), less the ones switched off in ``/statusline``;
                ``text`` stands when no item is left to say anything.
        """
        parts = turn_parts(self.agent.turn_segments, turn, self.agent.statusline_hidden) if turn else ()
        if not self._primary_transcript.settle_wait(text, parts):
            self._primary_transcript.notice(f" {SEPARATOR} ".join(parts) or text)

    def _clear_steering(self) -> None:
        """Drop the queue, for instance when the turn it belonged to ended."""
        self._steering_sent = 0
        if not self._steering:
            return
        self._steering.clear()
        self._steering_meta.clear()
        self.steering.set_messages(())
        self.app.request_layout()

    def _steering_index(self, text: str) -> int | None:
        """Return the place in the queue of the message the agent reports by ``text``, if it is there."""
        for index, value in enumerate(self._steering):
            key = self._steering_meta[index][0] if index < len(self._steering_meta) else value
            if key == text:
                return index
        return None

    def _drop_steering(self, text: str) -> None:
        """Take one message out of the queue, wherever the agent's name for it puts it."""
        if not self._visible_is_primary():
            if (primary := self._primary_session_state()) is not None:
                self._drop_session_steering(primary, text)
            return
        index = self._steering_index(text)
        if index is not None:
            del self._steering[index]
            if index < len(self._steering_meta):
                del self._steering_meta[index]
            self.steering.set_messages(self._steering)
            self.app.request_layout()
        self.app.invalidate()

    def _steering_started(self, text: str) -> Relayed | str | None:
        """Drop the adopted message; echo commands as typed, without their expanded prompt."""
        if not self._visible_is_primary():
            primary = self._primary_session_state()
            item = self._drop_session_steering(primary, text) if primary is not None else None
            relayed = self._adopted_relayed(text)
            if self.messenger is not None:
                self.messenger.answering = relayed
            return relayed if relayed is not None else (item.text if item is not None and item.command else None)
        index = self._steering_index(text)
        item = self._steering_meta[index][1] if index is not None and index < len(self._steering_meta) else None
        self._drop_steering(text)
        relayed = self._adopted_relayed(text)
        if self.messenger is not None:
            self.messenger.answering = relayed
        return relayed if relayed is not None else (item.text if item is not None and item.command else None)

    def _steering_interrupted(self, text: str) -> None:
        """Drop a queued message a newer steering message superseded.

        A message the run had adopted has already left the queues, and one it never adopted is recovered when the
        run ends; nothing here goes back to the inbox, because an interrupted message was read.
        """
        self._drop_steering(text)

    def _answers(self) -> dict[str, Any]:
        """Return what a run is started with so that the shell's panels answer for it.

        The panels open from the handlers and the reader chooses later, from the panel, so the requests are left open
        past their event (``defer_answers``) and answered with the event's own ``approve``, ``deny``, ``answer`` and
        ``decline``. The projector draws the transcript; it does not ask.
        """
        return {
            "on_approval": self._approval_requested,
            "on_question": self._ask_requested,
            "defer_answers": True,
        }

    async def _run_prompt(
        self,
        prompt: str,
        parts: Sequence[PromptPart] = (),
        *,
        instructions: str | None = None,
        relayed: Relayed | None = None,
        advance: bool = True,
        cache: str | None = None,
    ) -> None:
        """Stream one agent turn, keeping the task panel and transcript current.

        Args:
            prompt: What the user typed, image chips included, as it is echoed
                into the transcript.
            parts: The same turn as ordered text and image parts; an empty
                sequence falls back to the prompt alone.
            instructions: What the model reads after the prompt but the reader does not: the SDK resolves the
                draft's ``@`` references itself, so this carries only what a command adds (see
                :meth:`CommandHost.prompt`). The stored message keeps ``prompt``.
            relayed: The turn answers a message another session sent, which the transcript draws as
                that, the model is told where it came from, and the session stores as that.
            cache: How the turn may use the provider's prompt cache; see :meth:`CommandHost.prompt`.
        """
        if self._foreground_choice is not None:
            raise ValueError(f"A native turn cannot run in a {self._foreground_choice.title} conversation.")
        if self._harness_draft:
            self._harness_draft = False
            self._refresh_completions()
        attached_images = tuple(part for part in parts if isinstance(part, tuple))[:4]
        if relayed is None:
            self.projector.begin_turn(prompt, images=attached_images)
        else:
            self.projector.begin_turn(prompt, relayed=relayed)
        # Before the request goes out: a plugin that waits for the reader to stop asking cancels that wait here.
        self._tell_plugins(self.agent.plugin_turn_start_handlers)
        session = self.client.session.id
        logger.info(
            "turn.start",
            extra={
                "session": session,
                "relayed": relayed is not None,
                "model": self.model.name if self.model is not None else None,
            },
        )
        started = monotonic()
        completed = False
        tally = TurnTally(self.client.usage)
        self._turn_running = True
        self._set_busy(True)
        if self._visible_is_primary():
            self._activity = Activity.RUNNING
            self._note = None
        if self.client.session.title is None:
            self._title_session_later(session, question=prompt)
        self.app.invalidate()
        try:
            if self.messenger is not None:
                # What this turn answers decides how many hops an answer sent from it carries.
                self.messenger.answering = relayed
            self._refresh_tasks()
            await self._wait_for_client()
            # A turn is a message the reader wrote (text, pictures, and ``@`` references the SDK resolves with the same
            # registry the composer completes from), or one another session sent.
            if relayed is not None:
                run = self.client.session.relay(incoming_of(relayed), **self._answers())
            else:
                run = self.client.session.prompt(
                    prompt_pieces(parts or (prompt,)),
                    mentions=True,
                    instructions=instructions,
                    # The word is checked by the engine, which raises ValueError for one it does not know; a command
                    # gets that as its error line rather than a turn that quietly caches the wrong way.
                    cache=cast("CacheMode | None", cache),
                    **self._answers(),
                )
            self._turn_answer = None
            async with run:
                async for event in run:
                    tally.see(event)
                    self._refresh_tasks()
                    self.app.invalidate()
            self._turn_answer = run.result.text if run.result is not None else None
        except asyncio.CancelledError:
            self._primary_transcript.complete_thinking()
            self._primary_transcript.notice("stopped")
        except Exception as error:
            logger.exception("turn.failed", extra={"session": session})
            self._primary_transcript.complete_thinking()
            self._primary_transcript.error(failure_line(error))
        else:
            completed = True
            if self._primary_transcript.turn_said_nothing():
                self._primary_transcript.notice(EMPTY_REPLY)
            primary_title = self.client.session.title
            if (
                primary_title is None
                and self._visible_is_primary()
                and self._session_title not in (None, UNTITLED_SESSION)
            ):
                primary_title = self._session_title
            if (
                primary_title is None
                and self._workbench is not None
                and self._primary_session_key is not None
                and (primary_state := self._workbench.sessions.get(self._primary_session_key)) is not None
            ):
                primary_title = primary_state.title if primary_state.title != UNTITLED_SESSION else None
            if primary_title is None:
                self._title_session_later(session, question=prompt)
        finally:
            seconds = monotonic() - started
            logger.info(
                "turn.end",
                extra={"session": session, "seconds": round(seconds, 3), "completed": completed},
            )
            took = elapsed_text(seconds)
            if self.messenger is not None:
                self.messenger.answering = None
            # Before the pinned row is settled, not after: what happened to the waiting
            # messages is part of how the request ended, and the line that says how long it
            # ran stays the last thing in the transcript, where a reader looks for it.
            self._settle_queues(completed, turn=True)
            self.projector.end_turn()
            self._close_run()
            # Which files this request changed, said once and only when there are any, above the
            # line that says how long it took.
            self._primary_transcript.summarize_changes(self.client.workspace)
            self._settle_wait(
                f"Processed for {took} {SEPARATOR} {clock_text()}",
                tally.context(self.client.usage, label="Processed", seconds=seconds, clock=clock_text()),
            )
            self._drop_ask()
            self._clear_primary_pending()
            self._turn_running = False
            self._set_busy(False)
            if self._visible_is_primary():
                self._activity = Activity.READY
                self._note = None
                self._refresh_tasks()
                self.app.invalidate()
            # After the row the turn ended on is settled, so a plugin that reads the session or asks the model sees
            # the state the reader does.
            self._tell_plugins(self.agent.plugin_turn_end_handlers, completed)
            if advance:
                # A turn a command asked for leaves this to the command: it is still running, and what was queued
                # waits for it to end, not for the turn inside it.
                self._start_next_command()

    def _window_event(self, event: object) -> None:
        """Tell the plugins when the window gains or loses focus.

        A focus report has no widget to route to, and a plugin that waits for the reader to step away (a recap, a
        notification) needs it before the next key arrives.
        """
        if isinstance(event, FocusEvent):
            self._tell_plugins(self.agent.plugin_focus_handlers, event.focused)

    def _tell_plugins(self, handlers: Sequence[Callable[..., None]], *args: object) -> None:
        """Call the plugin hooks of one kind, telling a handler that raises once and carrying on."""
        for handler in handlers:
            try:
                handler(*args)
            except Exception as error:  # a plugin's hook must not end the session
                logger.exception("plugin.hook", extra={"session": self.client.session.id})
                with suppress(Exception):  # the bookkeeping must not be what escapes
                    if id(handler) not in self._failed_hooks:
                        self._failed_hooks.add(id(handler))
                        self.transcript.error(f"a plugin hook failed: {error}")

    def _set_busy(self, busy: bool) -> None:
        """Track in-flight work and keep the frame loop alive while it runs.

        Rows that are still waiting animate from the frame counter: the sweep
        travels through their label and the status dot blinks. Frames only
        arrive while something asks for them, and work can be started by a plain
        command — `/compact` summarizes for seconds before its row is done — so
        the flag that says "busy" is what holds the animation token.
        """
        self._primary_running = busy
        if self._workbench is not None and self._primary_session_key is not None:
            if (primary := self._workbench.sessions.get(self._primary_session_key)) is not None:
                if busy:
                    primary.status = "working"
                    if self._turn_running and primary.turn_started_at is None:
                        primary.turn_started_at = primary.last_activity_at = time()
                        primary.activity_estimated = False
                else:
                    primary.status = "idle"
                    if primary.turn_started_at is not None:
                        primary.last_activity_at = time()
                        primary.activity_estimated = False
                        self._refresh_conversation_bytes(primary)
                    primary.turn_started_at = None
                    if not self._visible_is_primary():
                        primary.unread = True
                any_working = any(s.is_working for s in self._workbench.sessions.values())
                self.app.scheduler.animate("workbench", active=any_working)
                self._invalidate_workbench()
        if self._visible_is_primary():
            self._busy = busy
            self.app.scheduler.animate("activity", active=busy)
        self._sync_messaging()
        # The collector runs while there is work and is off while there is none, so an idle shell
        # and the reader's typing are never interrupted by it.
        if busy:
            self.collector.work_started()
        else:
            self.collector.work_ended()
        self.root.sync_ultra_breathe()
        if self._visible_is_primary() and self._follow_ups:
            # The list's keys line says what it is waiting for, which is a different thing
            # while a request runs and while none does.
            self._sync_follow_ups()

    def _refresh_tasks(self) -> None:
        """Mirror the agent's current plan into the panel above the composer."""
        if self._foreground_choice is not None:
            tasks = self._foreground_tasks
        else:
            tasks = plan_rows(self.client.session.tasks())
        if not self._visible_is_primary():
            if self._workbench is not None and self._primary_session_key is not None:
                if (primary := self._workbench.sessions.get(self._primary_session_key)) is not None:
                    primary.tasks = tasks
            return
        if self.panel.set_tasks(tasks):
            self.app.request_layout()

    async def _run_command(self, value: str) -> None:
        """Execute the matching command's handler and present its result on the primary session."""
        command, argument = self._lookup(value)
        # An unknown name still needs one for the status note and the error, and
        # there is no command to borrow it from.
        name = command.name if command is not None else value.partition(" ")[0]
        # Bind the primary transcript up front so switching to a secondary session mid-command never
        # redirects output, errors, or /new clears into the visible secondary view.
        target_transcript = self._primary_transcript
        if self._visible_is_primary():
            self._activity = Activity.RUNNING
            self._note = f"{name} {ELLIPSIS}"
        # A command may take a while — `/compact` summarizes the conversation —
        # so it holds the same busy flag a turn does: the status glyph spins,
        # another submit is refused, and Ctrl-C cancels what is running.
        self._set_busy(True)
        self.app.invalidate()
        completed = False
        result: CommandResult | None
        try:
            previous_session = self.client.session.id
            if command is None:
                target_transcript.error(f"Unknown command: {name}. Try /help.")
                completed = True
            else:
                try:
                    if name in {"/new", "/clear"}:
                        await self._stop_primary_side_answer()
                    if name == "/new" and self._foreground_catalog is None:
                        # Discover before changing the visible session so cancellation cannot leave it half reset.
                        self._foreground_catalog = await asyncio.to_thread(foreground_choices)
                    if name == "/effort" and self._foreground_choice is not None:
                        result = await self._harness_effort(argument)
                    elif name == "/export" and self._foreground_choice is not None:
                        result = await self._harness_export(argument)
                    else:
                        if (
                            name == "/new"
                            and self.client.session.mode == MODE_BOT
                            and self._foreground_choice is not None
                            and not self._harness_draft
                        ):
                            self.flash(
                                f"Cannot reset an external {self._foreground_choice.title} Bot session in place while keeping its session ID.",
                                level="error",
                            )
                            return
                        result = await self._harness_model(argument) if name == "/model" else None
                        if result is None:
                            host: Any = _PrimaryTranscriptHost(self, target_transcript)
                            result = await command.handler(
                                CommandContext(argument=argument, ui=self, host=host, draft=value)
                            )
                    result = await self._finish_command(result, transcript=target_transcript)
                    if name == "/clear" or self.client.session.id != previous_session:
                        await self._stop_primary_side_answer()
                    bot_context_reset = (
                        name == "/new"
                        and self.client.session.id == previous_session
                        and self.client.session.mode == MODE_BOT
                    )
                    if name == "/new" and (self.client.session.id != previous_session or bot_context_reset):
                        self._reset_foreground_draft()
                        target_transcript.clear()
                        target_transcript.welcome(WELCOME)
                        if self._visible_is_primary():
                            self.composer._hits = None
                            self._refresh_completions()
                            self.view.scroll_end()
                            self.view.clear_selection()
                            self._remember_session_title()
                            self._sync_lock()
                            self._usage = self.client.usage
                            self._return_follow_ups_to_draft()
                        elif (primary := self._primary_session_state()) is not None:
                            primary.follow_tail = True
                            primary.scroll_top = 0
                            primary.usage = self.client.usage
                            primary.locked = self.client.session.locked
                            primary.title = self.client.session.title or UNTITLED_SESSION
                            if primary.follow_ups:
                                texts = [item.text for item in primary.follow_ups]
                                primary.follow_ups.clear()
                                primary.follow_up_selected = None
                                primary.editing_slot = None
                                restored = "\n\n".join(texts)
                                primary.draft = f"{primary.draft}\n\n{restored}" if primary.draft.strip() else restored
                                noun = "held follow-up" if len(texts) == 1 else "held follow-ups"
                                target_transcript.notice(
                                    f"{len(texts)} {noun} {'is' if len(texts) == 1 else 'are'} back in the draft"
                                )
                        self._refresh_tasks()
                        self._sync_primary_workbench()
                        self.app.request_layout()
                except COMMAND_ERRORS as error:
                    logger.warning("command.refused", extra={"command": name, "reason": str(error)})
                    target_transcript.error(self._refused_line(error))
                    cause = error.__cause__
                    if (
                        name == "/effort"
                        and self._harness_draft
                        and self._foreground_choice is not None
                        and self._foreground_choice.harness == "codex"
                        and self._foreground_workspace_write
                        and isinstance(cause, HarnessUnavailable)
                        and cause.kind == "permission"
                    ):
                        target_transcript.notice("To proceed read-only, run /codex read-only and retry /effort.")
                    completed = True
                except Exception as error:  # noqa: BLE001 - a command's bug must be reported and logged
                    logger.exception("command.failed", extra={"command": name})
                    target_transcript.error(f"{name}: {describe_error(error)}")
                else:
                    self._apply_result(result, transcript=target_transcript, show_widget=self._visible_is_primary())
                    completed = True
        finally:
            # A command stopped part-way is stopped like a turn is: what was queued behind
            # it was written for something that did not finish, and goes back to the draft.
            self._settle_queues(completed, turn=False)
            self._set_busy(False)
            if self._visible_is_primary():
                self._activity = Activity.READY
                self._note = None
            self._command_working = False
            self.app.invalidate()
            # A draft typed while this command worked is what the reader meant instead; it starts before anything
            # that was queued behind the command.
            if self._next_draft is not None and self._visible_is_primary():
                value, was_command = self._next_draft
                self._next_draft = None
                self.submit(value, command=was_command)
            else:
                # A queued command waited for whatever was running; with the busy
                # flag down again, this is where it starts.
                self._start_next_command()

    async def _finish_command(self, result: CommandResult, *, transcript: Transcript | None = None) -> CommandResult:
        """Await the rest of a command that returned work to do, showing what it is doing meanwhile.

        A command that takes seconds — a recap asks the model — returns ``run`` instead of awaiting it, so the
        pinned row says what is happening and the reader can stop it with Ctrl-C or Escape. A failure settles the
        row as an error line and is reported like any other command's; a stop settles it with ``stopped``.
        """
        if result.run is None:
            return result
        dest = transcript if transcript is not None else self._primary_transcript
        intro = result.intro or "Working"
        opened = dest.wait_for_model(intro, tips=False)
        # A command that has handed over work is the one case where the composer is not the reader's to lose: a
        # finished command of milliseconds is not worth cancelling, a recap of twenty seconds is.
        self._command_working = True
        self.app.invalidate()
        try:
            done = await result.run
        except asyncio.CancelledError:
            if opened:
                dest.settle_wait(f"{intro} {SEPARATOR} stopped")
            raise
        except Exception:
            # The row is what the reader is watching; a failure that leaves it spinning is worse than the failure.
            if opened:
                dest.settle_wait(f"{intro} {SEPARATOR} failed")
            raise
        else:
            if opened:
                dest.settle_wait(f"{intro} {SEPARATOR} done")
            return done
        finally:
            self._command_working = False

    def _apply_result(
        self,
        result: CommandResult,
        *,
        transcript: Transcript | None = None,
        show_widget: bool = True,
    ) -> None:
        """Show what a command returned: Markdown, a toast, a widget, a re-layout.

        The order mirrors how the screen stack paints: transcript content and
        the toast go up first, then the widget is stacked on top of them, and
        the re-layout happens last so it measures what was actually added.
        """
        dest = transcript if transcript is not None else self.transcript
        if result.message:
            dest.markdown(result.message)
        if result.notification:
            self.notify(result.notification, level="success")
        if result.widget is not None and show_widget:
            self.app.push_screen(Screen(result.widget, name=PAGE_SCREEN, modal=True))
        if result.relayout:
            self.app.request_layout()
