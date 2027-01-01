"""End-to-end tests for the ZettCode application layer."""

from __future__ import annotations

import asyncio
import base64
import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from zett_agent.agent import AgentRunConfig, AgentRunContext, AgentState
from zett_agent.events import AgentEvent, AgentEventType
from zett_agent.extensions.ask_user import ASK_USER_EVENT_NAME
from zett_agent.extensions.compaction import CompactedMessage
from zett_agent.extensions.events import MessageTiming
from zett_agent.extensions.shell_approval import SHELL_APPROVAL_EVENT_NAME
from zett_agent.extensions.todo import TodoItem, TodoStatus, TodoWriteResult
from zett_agent.messages import (
    AssistantMessage,
    ImageBytesSource,
    ImageContent,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from zett_agent.model import ModelRequest, ModelUsage, ReasoningEffort, ToolDefinition

from zettcode._compat import ExceptionGroup
from zettcode.app import Transcript, TranscriptSource, TranscriptView, ZettCodeApp
from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.agent.conversation.effort_gauge import EFFORT_SECONDS
from zettcode.app.agent.conversation.projection import TranscriptProjector
from zettcode.app.agent.conversation.shimmer import shimmer_seconds, shimmer_width
from zettcode.app.plugins import (
    HOST_LINK,
    HostLink,
    ShellContext,
    TuiPlugins,
    UiBuilder,
)
from zettcode.app.plugins.builtins import BuiltinThemes
from zettcode.app.plugins.inbox import InboxPlugin
from zettcode.app.plugins.loader import plain_commands, terminal_context
from zettcode.app.plugins.pet_overlay import PetOverlayPlugin
from zettcode.app.plugins.task_panel import TaskPanelPlugin
from zettcode.app.plugins.tree import TreePlugin
from zettcode.app.plugins.updater import UpdaterPlugin
from zettcode.app.ui import app as app_module
from zettcode.app.ui import demo
from zettcode.app.ui import keys as keys_module
from zettcode.app.ui import updating as updating_module
from zettcode.app.ui.boot import boot_tree
from zettcode.app.ui.followups import FollowUp
from zettcode.app.ui.shell import MAX_FOLLOW_UPS, MAX_STEERING
from zettcode.app.ui.widgets import (
    SEND_KIND_ROWS,
    WELCOME,
    ApprovalChoice,
    ApprovalPage,
    AskUserPage,
    CommandCompleter,
    EffortPage,
    FollowUpQueue,
    SendKind,
    SendKindPage,
    SteeringQueue,
    UpdatePage,
    bottom_panel,
    format_ago,
)
from zettcode.app.ui.widgets.follow_up import OPTION
from zettcode.commands.context import ContextPagePlugin
from zettcode.commands.context_page import ContextPage
from zettcode.commands.help import HelpCommand, help_text
from zettcode.commands.hub_plugin import HubPlugin
from zettcode.commands.plugin import CommandsPlugin
from zettcode.commands.sessions_page import SessionsPage
from zettcode.commands.usage import UsageCommand
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.core import ZettCodeEngine
from zettcode.engine.delivery import Delivery
from zettcode.engine.dialogue.side import SideQuestions
from zettcode.engine.extensions.context import IMAGE_TOKENS, SOURCES, ContextExtension, Tokenizer
from zettcode.engine.extensions.harness_switch import HarnessSwitch
from zettcode.engine.extensions.usage import USAGE_EVENT_NAME, UsageExtension, UsageSnapshot
from zettcode.engine.permission import Permission, parse_permission
from zettcode.engine.storage import STORE_FILE, SessionInfo, SessionStore
from zettcode.jit_harness_tui.command import HarnessCommand
from zettcode.mentions import Mention, MentionProvider, MentionRegistry
from zettcode.messaging.inbox import INBOX, Inbox
from zettcode.messaging.relayed import Relayed
from zettcode.pets.plugin import PetsPlugin
from zettcode.plugin_api import USAGE_LEDGER
from zettcode.plugin_api.commands import Command, CommandContext, CommandResult
from zettcode.plugin_api.entries import EntryStatus
from zettcode.plugin_api.state import TurnSegment
from zettcode.presenters.brand import LOGO_LINES, LOGO_PALETTE, LOGO_PIXELS
from zettcode.presenters.plugin import PresentersPlugin
from zettcode.presenters.pulse import (
    ANIMATION_SECONDS,
    PULSE_FRAMES,
    RUNNING_GLYPHS,
    STATUS_BLINK_FRAMES,
    activity_glyph,
    move_frames,
    sweep_column,
)
from zettcode.presenters.rows import ShellRows, TurnLine
from zettcode.presenters.statusline import context_text
from zettcode.presenters.text import (
    STOP_HINT,
    clock_text,
    compact_path,
    duration_text,
    elapsed_text,
    terminal_safe,
)
from zettcode.sdk.commandline import CommandLine
from zettcode.sdk.review import CodeReview
from zettcode.sdk.types import ModelInfo
from zettcode.sdk.types import SessionInfo as ListedSession
from zettcode.tui import (
    DARK,
    LIGHT,
    PROMPT,
    SEPARATOR,
    Canvas,
    InputDecoder,
    KeyEvent,
    ListItem,
    ListPage,
    MouseAction,
    MouseEvent,
    Rect,
    Screen,
    Span,
    Style,
    Text,
    TextEvent,
    TextLine,
    Toast,
    TuiApp,
    walk,
)
from zettcode.tui.input import translate
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness, render_block
from zettcode.update import UpdateState, display_command, in_background, read_state, running_from, write_state
from zettcode.version import __version__


class FakeAgent:
    def __init__(self) -> None:
        self.emitted: list[tuple[object, object]] = []

    def emit_external_event(self, event, *, config=None) -> list[str]:
        self.emitted.append((event, config))
        return ["shell_approval"]


class FakeClient:
    def __init__(self, events: list[AgentEvent] | None = None, *, block: bool = False, hold: bool = False) -> None:
        self.agent = FakeAgent()
        self.events = events or []
        self.block = block
        #: With ``hold`` a run does not end until :attr:`released` is set, and every run after
        #: that ends at once. ``block`` never ends and is for tests that cancel; this is for the
        #: ones that need a request to finish, at a moment they choose.
        self.hold = hold
        self.released = asyncio.Event()
        self.event_dispatcher = None
        self.models: list[object] = []
        self.configs: list[object] = []
        self.efforts: list[object] = []
        self.messages: list[object] = []
        self.metadatas: list[object] = []
        self.compactions: list[tuple[object, object]] = []

    async def stream(self, message, *, config=None, model=None, reasoning_effort=None, metadata=None, tags=None):
        del tags
        self.models.append(model)
        self.configs.append(config)
        self.efforts.append(reasoning_effort)
        self.messages.append(message)
        self.metadatas.append(metadata)
        # The real client does not echo turns: the shell begins the turn it draws, before the run goes out. A
        # compaction run's message is not a turn at all, and the shell draws its row from the events below.
        for event in self.events:
            if self.event_dispatcher is not None:
                await self.event_dispatcher.dispatch(event)
            yield event
        if self.block:
            await asyncio.sleep(3600)
        if self.hold:
            await self.released.wait()

    async def compact(self, *, config=None, model=None, metadata=None, tags=None):
        """Mirror ``AgentClient.compact``: one pass, its events dispatched in order."""
        self.compactions.append((config, model))
        session_id = config.session_id if config is not None else "session-0001"
        if self.event_dispatcher is not None:
            await self.event_dispatcher.dispatch(AgentEvent(AgentEventType.COMPACTION_STARTED, session_id))
            await self.event_dispatcher.dispatch(
                AgentEvent(AgentEventType.COMPACTION_TEXT_DELTA, session_id, delta="the parser was fixed")
            )
            await self.event_dispatcher.dispatch(
                AgentEvent(AgentEventType.COMPACTION_COMPLETED, session_id, applied=True)
            )
        if self.block:
            await asyncio.sleep(3600)
        if self.hold:
            await self.released.wait()
        return None


class FakePersistence:
    #: Store root the fake writes its session paths under; the real one is
    #: ``~/.zettcode/sessions`` and the layout below it is the store's own.
    root: Path = Path("/tmp/zettcode-sessions")

    def __init__(self) -> None:
        self.sessions: list[SessionInfo] = []
        self.store: SessionStore | None = None
        self.models: dict[str, str] = {}

    def session_path(self, session_id: str) -> Path:
        """Mirror the store's layout: one directory per session, one file in it."""
        if self.store is not None:
            return self.store.session_path(session_id)
        return self.root / "workspace" / session_id / STORE_FILE

    async def list_sessions(self, limit: int | None = None, *, repair: bool = True):
        assert repair, "the shell lists sessions with the metadata repair it has always used"
        return self.sessions[:limit] if limit is not None else list(self.sessions)

    async def session_stats(self, session_ids):
        """The real store's totals when the test gave it one, and none otherwise (a row then shows dashes)."""
        return await self.store.session_stats(session_ids) if self.store is not None else {}

    def nodes_page(self, session_id: str, *, cursor=None, limit=50):
        from zettcode.engine.storage.pages import read_node_page

        return read_node_page(self.session_path(session_id), session_id, cursor=cursor, limit=limit)

    def read(self, session_id: str):
        if self.store is None:
            raise ValueError(f"Unknown session: {session_id}")
        return self.store.read(session_id)

    def session_title(self, session_id: str) -> str | None:
        if self.store is not None:
            return self.store.session_title(session_id)
        return next((info.title for info in self.sessions if info.session_id == session_id), None)

    def session_model(self, session_id: str) -> str | None:
        """The model a session last used: the store's answer, or what ``set_model`` was told."""
        if self.store is not None:
            return self.store.session_model(session_id)
        return self.models.get(session_id)

    def session_model_context(self, session_id: str):
        if self.store is not None:
            return self.store.session_model_context(session_id)
        return self.session_model(session_id), None, None

    def session_cache_hit_rate(self, session_id: str):
        return self.store.session_cache_hit_rate(session_id) if self.store is not None else None

    def session_cache(self, session_id: str):
        return self.store.session_cache(session_id) if self.store is not None else None

    def set_model(self, session_id: str, model: str, **context) -> bool:
        """Record a session's model the way the store does, and say whether anything was written."""
        if self.store is not None:
            return self.store.set_model(session_id, model, **context)
        written = self.models.get(session_id) != model
        self.models[session_id] = model
        return written

    def session_effort(self, session_id: str) -> str | None:
        """The level a session last ran at: the store's answer, or ``None`` when there is no store to ask."""
        return None if self.store is None else self.store.session_effort(session_id)

    def session_mode(self, session_id: str) -> str:
        """The operating mode of one session: the store's answer, or ``"general"`` when there is no store."""
        return "general" if self.store is None else self.store.session_mode(session_id)

    def session_bot_id(self, session_id: str) -> str | None:
        """The Bot identity of one session: the store's answer, or ``None`` when there is no store."""
        return None if self.store is None else self.store.session_bot_id(session_id)

    def set_mode(self, session_id: str, mode: str | None, *, bot_id: str | None = None) -> None:
        if self.store is not None:
            self.store.set_mode(session_id, mode, bot_id=bot_id)

    def rewind(self, session_id: str, head_id: str | None) -> bool:
        if self.store is None:
            raise ValueError(f"Unknown session: {session_id}")
        return self.store.rewind(session_id, head_id)

    def fork(self, session_id: str) -> str:
        """Copy one session's context the way the real store does, through the store it holds."""
        if self.store is None:
            raise ValueError(f"Unknown session: {session_id}")
        return self.store.fork(session_id)

    async def set_title(self, session_id: str, title: str) -> None:
        if self.store is None:
            raise ValueError(f"Unknown session: {session_id}")
        await self.store.set_title(session_id, title)


class FakeTodos:
    def __init__(self) -> None:
        self.result = None
        self.queries: list[str] = []

    def todos(self, session_id: str):
        self.queries.append(session_id)
        return self.result


class MapMentions(MentionProvider):
    """A ``@`` provider over a fixed name-to-text table."""

    kind = "note"

    def __init__(self, entries: dict[str, str]) -> None:
        self.entries = entries

    def candidates(self, query: str) -> tuple[Mention, ...]:
        return tuple(
            Mention(token=f"@{name}", kind=self.kind, name=name, description="")
            for name in self.entries
            if name.startswith(query)
        )

    def expand(self, name: str) -> str | None:
        return self.entries.get(name)


@dataclass
class FakeConfig:
    workspace: Path = Path("/tmp/workspace")
    store: Path = Path("/tmp/zettcode-sessions")
    models: tuple[ModelConfig, ...] = (
        ModelConfig(model="gpt-5-mini", token="test-token"),
        ModelConfig(model="gpt-4o", display_model="GPT-4o", token="test-token", multimodal=True),
    )
    reduced_motion: bool = False
    compaction_max_tokens: int = 128_000
    transcript_max_entries: int = 1024
    mouse_scroll_speed: float = 1.0
    tips: bool = False
    skills_enabled: bool = False
    ask_user_enabled: bool = False
    agents_md_enabled: bool = False
    todowrite_enabled: bool = False
    self_compaction: bool = False
    statusline_hidden: tuple[str, ...] = ()
    pet: str | None = None
    pet_position: tuple[float, float] | None = None
    plugins_enabled: bool = True
    disabled_plugins: tuple[str, ...] = ()
    enabled_plugins: tuple[str, ...] = ()
    plugins_file: Path = Path("/tmp/zettcode-plugins.json")
    plugins_dir: Path = Path("/tmp/zettcode-plugins")
    harness_dir: Path = Path("/tmp/zettcode-harness")
    sessions_enabled: bool = True
    trusted_foreground_harnesses: tuple[str, ...] = ("agy",)
    update_enabled: bool = True
    update_file: Path = Path("/tmp/zettcode-update.json")
    themes_dir: Path = Path("/tmp/zettcode-no-themes")
    keybinds: dict[str, str] = field(default_factory=dict)
    keybinds_unbound: frozenset[str] = frozenset()

    def skill_search_roots(self) -> tuple[Path, ...]:
        """Return no roots: the fake runs without a skills directory."""
        return ()


def _no_encoder(name: str):
    """Refuse to build an encoder, so the fake runtime always estimates."""
    raise RuntimeError("the fake runtime has no tokenizer")


@dataclass
class FakeRuntime:
    client: object
    session_id: str = "session-0001"
    persistence: FakePersistence = field(default_factory=FakePersistence)
    todos: FakeTodos = field(default_factory=FakeTodos)
    usage: UsageExtension = field(default_factory=UsageExtension)
    context: ContextExtension = field(default_factory=ContextExtension)
    sides: SideQuestions = field(default_factory=SideQuestions)
    effort: ReasoningEffort = ReasoningEffort.MEDIUM
    #: The level a run starts at, as the real runtime takes it from the configuration.
    default_effort: ReasoningEffort = ReasoningEffort.MEDIUM
    #: What each session last reasoned at, as the real runtime writes it into the session's own file.
    efforts_by_session: dict[str, str] = field(default_factory=dict)
    # The fake is offline and always estimating: a loader that refuses is what
    # makes that true whatever the deadline does, now that a late answer is
    # adopted and a zero deadline would race with it.
    tokenizer: Tokenizer = field(default_factory=lambda: Tokenizer(deadline=0.0, loader=_no_encoder))
    config: FakeConfig = field(default_factory=FakeConfig)
    #: The role a client may set for the run, as the real runtime keeps it: none here.
    system_prompt: str | None = None
    plugins: TuiPlugins = field(default_factory=TuiPlugins)
    #: The sessions another process has open: the fake's lock. A session in here is shown and not written to.
    held_elsewhere: set[str] = field(default_factory=set)
    #: The sessions this runtime holds the lock of, as the real one does: it changes when a session is
    #: selected or the lock is retaken, and not when the other process lets go.
    _mine: set[str] = field(default_factory=set, init=False)
    _self_choices: dict[str, bool | None] = field(default_factory=dict, init=False)
    active_model: ModelConfig = field(init=False)
    model: object = field(init=False)
    auto_approved: bool = field(default=False, init=False)
    permission: Permission = field(default=Permission.ASK, init=False)
    harness: HarnessSwitch = field(default_factory=HarnessSwitch, init=False)
    session_mode: str = field(default="general", init=False)
    bot_id: str | None = field(default=None, init=False)
    start_calls: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.active_model = self.config.models[0]
        self.model = self.active_model.model
        self._mine.add(self.session_id)

    def _claim(self) -> None:
        """Take the lock of the active session unless another process has it, and let go of the one before."""
        self._mine.clear()
        if self.session_id not in self.held_elsewhere:
            self._mine.add(self.session_id)

    @property
    def session_locked(self) -> bool:
        """Mirror the real runtime: this process does not hold the active session's lock."""
        return self.session_id not in self._mine

    @property
    def models(self) -> tuple[ModelConfig, ...]:
        """Mirror the real runtime: the file's models, with no plugin offering any here."""
        return tuple(self.config.models)

    def compaction_model(self, model: ModelConfig) -> ModelConfig:
        """This runtime always uses the model's configured compaction settings."""
        return model

    def retake_session(self) -> bool:
        """Mirror the real runtime: take the lock again, and say whether it is held now."""
        self._claim()
        return not self.session_locked

    def self_compaction_choice(self, session_id: str) -> bool | None:
        """Mirror the real runtime: the session's own choice, or ``None`` to follow the default."""
        return self._self_choices.get(session_id)

    def choose_self_compaction(self, session_id: str, choice: bool | None) -> None:
        """Mirror the real runtime: remember the choice."""
        self._self_choices[session_id] = choice

    def self_compacting(self, session_id: str) -> bool:
        """Mirror the real runtime: the session's choice, else the configuration's default."""
        choice = self.self_compaction_choice(session_id)
        return self.config.self_compaction if choice is None else choice

    @property
    def required_model(self) -> ModelConfig:
        """Mirror the real runtime: the model the next request goes to, which this fake always has."""
        return self.active_model

    async def start(self) -> FakeRuntime:
        """A real runtime builds its provider and client here; this one is ready."""
        self.start_calls += 1
        return self

    @property
    def started(self) -> object:
        """Mirror the real runtime's client accessor."""
        return self.client

    def run_started(self) -> None:
        """Mirror the real runtime: count the request the agent's stream is running."""

    def run_finished(self) -> None:
        """Mirror the real runtime: the request is over, so a follow-up may start."""

    @property
    def provider(self) -> object:
        """Mirror the real runtime's provider accessor."""
        return self.model

    def set_event_dispatcher(self, dispatcher: object) -> None:
        """Mirror the real runtime's dispatcher seam."""
        self.client.event_dispatcher = dispatcher

    #: The real lookup, borrowed rather than rewritten: it only needs ``config.models``, which
    #: the fake has, and a second copy here would test itself.
    find_model = ZettCodeEngine.find_model

    def use_model(self, name: str | ModelConfig) -> ModelConfig:
        entry = next(
            (
                entry
                for entry in self.config.models
                if entry is name or (isinstance(name, str) and name in (entry.model, entry.display_model))
            ),
            None,
        )
        if entry is None:
            raise ValueError(f"Unknown model: {name}")
        self.active_model = entry
        self.model = entry.model
        return entry

    def new_session(self, *, mode: str = "general", bot_id: str | None = None) -> str:
        self.session_id = "session-0002"
        self._claim()
        self.adopt_effort()
        self.session_mode = mode
        self.bot_id = bot_id
        return self.session_id

    def use_session(self, session_id: str) -> None:
        self.session_id = session_id
        self._claim()
        self.adopt_effort()
        self.session_mode = self.persistence.session_mode(session_id)
        self.bot_id = self.persistence.session_bot_id(session_id)

    def mode_of(self, session_id: str) -> str:
        return self.session_mode if session_id == self.session_id else self.persistence.session_mode(session_id)

    def bot_id_of(self, session_id: str) -> str | None:
        return self.bot_id if session_id == self.session_id else self.persistence.session_bot_id(session_id)

    def use_mode(self, mode: str, *, bot_id: str | None = None, remember: bool = True) -> str:
        if remember:
            self.persistence.set_mode(self.session_id, mode, bot_id=bot_id)
        self.session_mode = mode
        self.bot_id = bot_id
        return mode

    def set_session_mode(self, session_id: str, mode: str, *, bot_id: str | None = None, remember: bool = True) -> str:
        if session_id == self.session_id:
            return self.use_mode(mode, bot_id=bot_id, remember=remember)
        if not remember:
            raise ValueError("Cannot set an unremembered mode on a non-current session")
        self.persistence.set_mode(session_id, mode, bot_id=bot_id)
        return mode

    def run_metadata(self, session_id: str | None = None) -> dict[str, str]:
        target = self.session_id if session_id is None else session_id
        data: dict[str, str] = {"mode": self.mode_of(target)}
        bot = self.bot_id_of(target)
        if bot is not None:
            data["bot_id"] = bot
        return data

    def effort_choice(self, session_id: str) -> str | None:
        """Mirror the real runtime: the level a session last ran at, or ``None`` to follow the default."""
        if session_id in self.efforts_by_session:
            return self.efforts_by_session[session_id]
        return None if self.persistence.store is None else self.persistence.store.session_effort(session_id)

    def adopt_effort(self) -> None:
        """Mirror the real runtime: opening a session puts back the level it last ran at."""
        stored = self.effort_choice(self.session_id)
        try:
            self.effort = self.default_effort if stored is None else ReasoningEffort(stored)
        except ValueError:
            self.effort = self.default_effort

    def approve_all_shell_commands(self) -> None:
        self.auto_approved = True
        self.permission = Permission.AUTO

    def use_permission(self, name, *, remember: bool = True):
        self.permission = name if isinstance(name, Permission) else parse_permission(name)
        self.remembered_permission = name if remember else None
        self.auto_approved = self.permission is Permission.FULL
        return self.permission

    def use_harness(self, on):
        self.harness.on = bool(on)
        return self.harness.on

    def use_effort(self, name, *, remember: bool = True):
        try:
            self.effort = ReasoningEffort(name.strip().lower())
        except ValueError:
            levels = ", ".join(level.value for level in ReasoningEffort)
            raise ValueError(f"Unknown reasoning effort: {name}. Try one of: {levels}") from None
        self.remembered_effort = name if remember else None
        if remember:
            self.efforts_by_session[self.session_id] = self.effort.value
        return self.effort


class IdleDelivery(Delivery):
    """A runtime that never reports a request: these tests gate on the shell's own ``_busy``."""

    @property
    def busy(self) -> bool:
        """Nothing here is running as far as the delivery knows; the shell asks the inbox again each turn end."""
        return False

    def steer(self, message):
        """Never reached: the relay steers only while the shell is busy, and this never is."""
        return None

    def when_idle(self, callback):
        """Nothing runs, so what waits is free now."""
        callback()
        return lambda: None


def rows_and_commands(
    *,
    extra: tuple[tuple[str, str, UiBuilder], ...] = (),
    override: tuple[tuple[str, str, str, UiBuilder], ...] = (),
    commands: tuple[Command, ...] = (),
    failures: tuple[str, ...] = (),
    presenters: tuple[object, ...] = (),
    config: object | None = None,
    inbox_cap: int = 64,
) -> TuiPlugins:
    """The shell's builtin rows plus the segments and commands one test adds.

    ``extra`` appends a segment to a side; ``override`` registers under a name
    the builtin already uses, which replaces it in place — the same merge the
    loader performs when a plugin loads after the builtins.
    """
    link = HostLink()
    ctx = terminal_context(config or FakeConfig(), {HOST_LINK: link})  # type: ignore[arg-type]
    usage_store = SessionStore(config.store, config.workspace) if getattr(config, "store", None) else None
    if usage_store is not None:
        ctx.agent.provide(USAGE_LEDGER, usage_store)
    # `/harness` belongs to the harness part now; the fixture provides its choices store directly because it does not
    # build the agent the part's extension needs.
    from zettcode.jit_harness.selection import HARNESS_CHOICES, HarnessChoices

    harness_dir = getattr(config, "harness_dir", None)
    ctx.agent.provide(
        HARNESS_CHOICES,
        HarnessChoices(harness_dir / ".active") if harness_dir is not None else HarnessChoices(),
    )
    tips: list[str] = []
    for plugin in (
        ShellRows(),
        TurnLine(),
        HelpCommand(),
        CommandsPlugin(),
        HubPlugin(),
        UsageCommand(),
        ContextPagePlugin(),
        HarnessCommand(),
        BuiltinThemes(),
        PetsPlugin(),
        PetOverlayPlugin(),
        TaskPanelPlugin(),
        InboxPlugin(),
        TreePlugin(),
        UpdaterPlugin(),
        PresentersPlugin(),
    ):
        plugin.activate(ctx)
        tips.extend(plugin.tips)
        for region, side, name, builder in plugin.ui_slots():
            ctx.tui.slots.add(region, side, name, builder, cache_key=plugin.slot_cache_key(region, side))
    # `/code-review` is the SDK's plain command now: it has no rows, so it is activated outside the TUI loop.
    commandline = CommandLine()
    commandline.activate(ctx)
    from zettcode.commands.bgagent import BackgroundAgent
    from zettcode.commands.swarm import Swarm

    BackgroundAgent().activate(ctx)
    Swarm().activate(ctx)
    for region, side, builder in extra:
        getattr(ctx.tui, f"register_{region}_{side}")(builder)
    for region, side, name, builder in override:
        ctx.tui.slots.add(region, side, name, builder)
    for presenter in presenters:
        ctx.tui.register_presenter(presenter)  # type: ignore[arg-type]
    plain = plain_commands(ctx)
    return TuiPlugins(
        tips=tuple(dict.fromkeys((*tips, *commandline.tips))),
        commands=(*ctx.tui.registered_commands, *plain, *commands),
        rows=ctx.tui.rows,
        failed=tuple((origin, why) for origin, _, why in (line.partition(": ") for line in failures)),
        themes=ctx.tui.themes,
        pets=ctx.tui.pets,
        presenters=ctx.tui.presenters,
        turn_segments=ctx.tui.turn_segments,
        overlays=ctx.tui.overlays,
        composer_slots=ctx.tui.composer_slots,
        services={
            HOST_LINK: link,
            INBOX: Inbox(IdleDelivery(), cap=inbox_cap),
            **({USAGE_LEDGER: usage_store} if usage_store is not None else {}),
        },
        required=("presenters", "help", "commands"),
    )


def build_app(
    events: list[AgentEvent] | None = None,
    *,
    block: bool = False,
    hold: bool = False,
    plugins: TuiPlugins | None = None,
    fresh_session: bool = False,
) -> ZettCodeApp:
    app = ZettCodeApp(
        TerminalAgent(FakeRuntime(FakeClient(events, block=block, hold=hold), plugins=plugins or rows_and_commands())),
        fresh_session=fresh_session,
    )
    app.app.resize(60, 14)
    app.app.mount()
    return app


def _presented_page(app: ZettCodeApp) -> ListPage:
    """Return the page on top of the stack, wherever the shell wrapped it."""
    return next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, ListPage))


def _context_rows(page: ContextPage, width: int = 100) -> dict[str, str]:
    """Return each source's row of the context page by name, as the text a reader sees."""
    rows: dict[str, str] = {}
    for line in page.lines(width):
        text = "".join(piece for piece, _ in line)
        for name in SOURCES:
            if text[2:].startswith(name):
                rows[name] = text
    return rows


def _approval_page(app: ZettCodeApp) -> ApprovalPage:
    """Return the approval panel on top of the stack."""
    return next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, ApprovalPage))


def _sessions_page(app: ZettCodeApp) -> SessionsPage:
    """Return the session panel on top of the stack."""
    return next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, SessionsPage))


@pytest.fixture(autouse=True)
def _no_release_check(monkeypatch):
    """Keep every shell in this file off the network.

    ``FakeConfig`` leaves the release check on, so a test that starts the background
    work — four of them do, for the runtime — used to start a thread that asked the real
    package index and wrote ``/tmp/zettcode-update.json``: a test depending on the
    network and sharing a file with every other run. Worse, the thread outlives the
    test, and an answer arriving after the loop closed took the interpreter down at
    exit on CI. The shell's own call is replaced by one that answers at once; a test
    that wants a particular check sets its own, as ``test_stopping_an_upgrade...`` does.
    """

    async def offline(path):
        return None

    monkeypatch.setattr(updating_module, "check_for_update", offline)


async def _send_during_run(harness, text: str, kind: str = "s") -> None:
    """Type a message while a request runs, press Enter, and answer the question it asks.

    The kind is typed as a character, the way a terminal delivers it: ``s`` steers and ``f``
    follows up. Every test that sends a message mid-request goes through here, so the question
    is part of what each of them exercises rather than something they step around.
    """
    harness.write(text)
    harness.press("enter")
    harness.write(kind)
    await asyncio.sleep(0)


def _update_page(app: ZettCodeApp) -> UpdatePage:
    """Return the newer-release panel on top of the stack."""
    return next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, UpdatePage))


def _offer_update(app: ZettCodeApp, tmp_path: Path, latest: str = "99.0.0") -> Path:
    """Store a newer release where the shell reads it, and offer it."""
    path = tmp_path / "update.json"
    app.agent.runtime.config.update_file = path
    write_state(UpdateState(checked_at=datetime.now(timezone.utc), latest=latest), path)
    assert app.offer_update() is not None
    return path


def test_welcome_mark_is_compact_and_readable_in_both_themes():
    assert len(WELCOME.splitlines()) == 4
    for theme in (DARK, LIGHT):
        transcript = Transcript()
        transcript.welcome(WELCOME)
        source = TranscriptSource(transcript, theme=theme)
        title, tagline, subtitle, hint = (source.line(index, 100) for index in range(4))
        assert (
            title.text.index("ZettCode")
            == tagline.text.index("Finish tasks")
            == subtitle.text.index("Type a task")
            == hint.text.index("/help")
        )
        name = next(span for span in title.spans if span.text == "ZettCode")
        assert name.style.foreground == theme.text and name.style.bold
        assert title.text.endswith(f"ZettCode  v{__version__}")
        assert title.spans[-1].style.foreground == theme.muted
        assert not title.spans[-1].style.bold
        assert tagline.spans[-1].style.foreground == theme.text
        assert subtitle.spans[-1].style.foreground == theme.muted
        assert hint.text.endswith("/help  ·  Shift+Tab sidebar  ·  Ctrl+\\ toggle  ·  Ctrl+X k switch")


def test_brand_pixel_map_is_even_height_fixed_width_and_uses_every_palette_colour():
    assert len(LOGO_PIXELS) == 12
    assert len(LOGO_LINES) == 6
    assert all(len(row) == 18 for row in LOGO_PIXELS)
    assert all(line.width == 18 for line in LOGO_LINES)
    assert {pixel for row in LOGO_PIXELS for pixel in row} == {".", *LOGO_PALETTE}
    assert LOGO_PIXELS[3].count("I") == 4
    assert LOGO_PIXELS[5].count("m") == 2


@pytest.mark.parametrize("width", [1, 8, 19, 40, 60, 80])
def test_welcome_labels_fit_narrow_windows(width):
    from zettcode.plugin_api.entries import TextEntry
    from zettcode.presenters.presenters import WelcomePresenter

    rows = WelcomePresenter().lines(TextEntry(id=0, kind="welcome", text=WELCOME), width, DARK, 0)
    assert all(row.width <= width for row in rows)
    assert len(rows) >= 4
    if width >= 80:
        assert rows[0].text.startswith("  ◈ ZettCode")
        assert rows[-1].text.endswith("/help  ·  Shift+Tab sidebar  ·  Ctrl+\\ toggle  ·  Ctrl+X k switch")


def test_brand_half_blocks_preserve_every_pixel_and_transparent_margin():
    colours = {colour: pixel for pixel, colour in LOGO_PALETTE.items()}
    decoded = []
    for line in LOGO_LINES:
        upper, lower = [], []
        for span in line.spans:
            foreground = colours.get(span.style.foreground, ".")
            background = colours.get(span.style.background, ".")
            for character in span.text:
                if character == "█":
                    upper.append(foreground)
                    lower.append(foreground)
                elif character == "▀":
                    upper.append(foreground)
                    lower.append(background)
                elif character == "▄":
                    upper.append(background)
                    lower.append(foreground)
                else:
                    assert character == " "
                    upper.append(background)
                    lower.append(background)
        decoded.extend(("".join(upper), "".join(lower)))
    assert tuple(decoded) == LOGO_PIXELS


async def test_agent_stream_uses_selected_session_and_model():
    runtime = FakeRuntime(FakeClient())
    agent = TerminalAgent(runtime)
    agent.use_session("session-0003")
    agent.use_model("GPT-4o")

    async for _ in agent.stream(("hello",)):
        pass

    assert runtime.client.configs[-1].session_id == "session-0003"
    assert runtime.client.models[-1] == "gpt-4o"
    assert agent.models == runtime.config.models
    assert agent.workspace == runtime.config.workspace


async def test_a_turn_extends_the_cache_and_a_side_question_only_reads_it():
    """Caching is for what a later request will read: a turn extends it, a side question's answer never is replayed."""
    from zett_agent.model import CacheMode

    runtime = FakeRuntime(FakeClient())
    agent = TerminalAgent(runtime)

    async for _ in agent.stream(("hello",)):
        pass
    assert runtime.client.configs[-1].cache_mode is CacheMode.READ_WRITE, "a turn is what the next turn reads"

    async for _ in agent.stream(("what did I ask?",), side=True):
        pass
    assert runtime.client.configs[-1].cache_mode is CacheMode.READ

    async for _ in agent.stream(("what did I ask?",), side=True, cache="read_write"):
        pass
    assert runtime.client.configs[-1].cache_mode is CacheMode.READ_WRITE, "asked for explicitly, it wins"

    async for _ in agent.stream(("hello",), cache="off"):
        pass
    assert runtime.client.configs[-1].cache_mode is CacheMode.OFF

    with pytest.raises(ValueError, match="cache must be off, read or read_write"):
        async for _ in agent.stream(("hello",), cache="sometimes"):
            pass


async def test_projector_maps_events_into_ordered_blocks():
    transcript = Transcript()
    projector = TranscriptProjector(transcript)
    projector.begin_turn("inspect the project")
    await projector.dispatch(AgentEvent(AgentEventType.REASONING_DELTA, "s", delta="checking"))
    await projector.dispatch(
        AgentEvent(
            AgentEventType.TOOL_STARTED,
            "s",
            tool_calls=[ToolCall("1", "glob", {"pattern": "*.py"}), ToolCall("2", "grep", {"pattern": "x"})],
        )
    )
    await projector.dispatch(
        AgentEvent(
            AgentEventType.TOOL_COMPLETED,
            "s",
            message=ToolMessage(tool_call_id="1", name="glob", content="a.py\nb.py"),
        )
    )
    await projector.dispatch(AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="done"))

    assert [entry.kind for entry in transcript.entries] == ["user", "thinking", "tool", "tool", "answer", "wait"]

    collapsed = "\n".join(_rendered(transcript, 40))

    assert "inspect the project" in collapsed
    assert "checking" not in collapsed
    # The chain phrases the rows instead of repeating the tool names.
    assert "Listed *.py" in collapsed
    assert "Searched x" in collapsed
    assert "done" in collapsed

    assert transcript.toggle_latest_thinking()
    assert "checking" in "\n".join(_rendered(transcript, 40))


def test_a_placeholder_is_shown_before_anything_is_known():
    transcript = Transcript(clock=lambda: 0.0)

    transcript.begin_turn("slow question")
    rendered = "\n".join(_rendered(transcript, 40))

    assert [entry.kind for entry in transcript.entries] == ["user", "wait"]
    assert "Processing" in rendered

    thinking = transcript.start_thinking()
    transcript.append_thinking("now it is reasoning")

    # The reasoning joins the wait row rather than replacing it.
    assert [entry.kind for entry in transcript.entries] == ["user", "thinking", "wait"]
    assert thinking.kind == "thinking"

    assert transcript.toggle_latest_thinking()
    assert "now it is reasoning" in "\n".join(_rendered(transcript, 40))


def test_the_wait_row_stays_pinned_until_the_request_is_settled():
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("question")
    transcript.append_answer("an answer")

    # Streaming an answer does not end the request, so the row stays: removing
    # it here is what made a stopped request look like it had never run.
    assert [entry.kind for entry in transcript.entries] == ["user", "answer", "wait"]
    assert "Processing" in "\n".join(_rendered(transcript, 40))

    assert transcript.settle_wait("Processed for 3.2 s \u00b7 09:41")
    rendered = "\n".join(_rendered(transcript, 40))

    assert [entry.kind for entry in transcript.entries] == ["user", "answer", "wait"]
    assert "Processed for 3.2 s \u00b7 09:41" in rendered
    assert "Processing" not in rendered

    # A run that never reasoned through a row of its own still leaves one line.
    quiet = Transcript(clock=lambda: 0.0)
    quiet.begin_turn("question")
    quiet.complete_thinking()
    assert quiet.settle_wait("Processed for 0s \u00b7 09:41")
    assert [entry.kind for entry in quiet.entries] == ["user", "wait"]


def test_one_wait_row_spans_the_whole_request():
    """A tool batch does not open a second row; the pinned one already says so."""
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("question")
    pending = transcript.entries[-1]

    transcript.start_tool("1", "read_file", {"path": "a.py"})
    assert [entry.kind for entry in transcript.entries] == ["user", "tool", "wait"]

    transcript.complete_tool("1", "content")

    # The loop calls the model again once the batch has results, and the row it
    # would open is the same one, still below the rows it belongs to.
    assert [entry.kind for entry in transcript.entries] == ["user", "tool", "wait"]
    assert transcript.entries[-1] is pending
    assert pending.status is EntryStatus.RUNNING

    transcript.append_answer("done")

    assert [entry.kind for entry in transcript.entries] == ["user", "tool", "answer", "wait"]


def test_a_wait_row_waits_for_the_whole_tool_batch():
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("question")
    pending = transcript.entries[-1]
    transcript.start_tool("1", "read_file", {"path": "a.py"})
    transcript.start_tool("2", "read_file", {"path": "b.py"})

    transcript.complete_tool("1", "content")

    # One result is not the batch: the model is not called until they all land,
    # and the pinned row has been saying so the whole time.
    assert [entry.kind for entry in transcript.entries] == ["user", "tool", "tool", "wait"]

    transcript.complete_tool("2", "content")

    assert [entry.kind for entry in transcript.entries] == ["user", "tool", "tool", "wait"]
    assert transcript.entries[-1] is pending


def test_terminal_safe_normalises_line_endings_before_replacing_controls():
    # CRLF and a lone carriage return are line breaks here, not stray bytes: a
    # tool that shells out to curl would otherwise end every line with a glyph.
    assert terminal_safe("a\r\nb\rc") == "a\nb\nc"
    assert terminal_safe("HTTP/1.1 200 OK\r\nServer: x\r\n") == "HTTP/1.1 200 OK\nServer: x\n"
    assert terminal_safe("coloured \x1b[31mred\x1b[0m") == "coloured red"
    assert terminal_safe("tab\there") == "tab here"
    assert terminal_safe("x\ty") == "x   y"
    assert "\ufffd" in terminal_safe("bell\x07")
    assert "\ufffd" not in terminal_safe("ok\r\n")


def test_a_tool_row_prints_crlf_output_without_replacement_glyphs():
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("question")
    transcript.start_tool("1", "bash", {"command": "curl -i localhost"})
    transcript.complete_tool("1", "HTTP/1.1 200 OK\r\nServer: ZettCode/1.0\r\n\r\nbody\r\n")

    rendered = "\n".join(_rendered(transcript, 60))

    assert "HTTP/1.1 200 OK" in rendered
    assert "Server: ZettCode/1.0" in rendered
    assert "\ufffd" not in rendered


def test_provider_wrappers_and_chat_preambles_never_reach_the_transcript():
    transcript = Transcript()
    transcript.begin_turn("question")
    transcript.append_thinking("<thinking>weighing options</thinking>")
    transcript.toggle_latest_thinking()
    transcript.append_answer("Assistant: ")  # the fragment that opens the answer
    transcript.append_answer("here is the fix")

    rendered = "\n".join(_rendered(transcript, 60))

    assert "weighing options" in rendered
    assert "thinking>" not in rendered
    assert "Assistant:" not in rendered
    assert "here is the fix" in rendered


async def test_a_waiting_row_appears_as_soon_as_a_turn_starts():
    app = build_app(block=True)
    harness = _harness(app)

    harness.write("slow question")
    harness.press("enter")
    await asyncio.sleep(0.02)
    text = harness.render().text

    assert "slow question" in text
    assert "Processing" in text
    assert app.transcript.frame > 0
    assert "running" not in text


def test_the_status_icon_blinks_on_a_period_of_its_own():
    """The icon alternates every second and a half, with no rest to sit through."""
    bright = activity_glyph(0)
    faint = activity_glyph(STATUS_BLINK_FRAMES // 2)

    assert STATUS_BLINK_FRAMES * ANIMATION_SECONDS == pytest.approx(1.5)
    assert bright != faint
    assert all(activity_glyph(frame) == bright for frame in range(STATUS_BLINK_FRAMES // 2))
    assert all(
        activity_glyph(STATUS_BLINK_FRAMES // 2 + frame) == faint
        for frame in range(STATUS_BLINK_FRAMES - STATUS_BLINK_FRAMES // 2)
    )
    assert activity_glyph(STATUS_BLINK_FRAMES) == bright
    assert display_width(bright) == display_width(faint) == 1


def test_the_waiting_wording_carries_a_travelling_highlight():
    """The waiting row is the one row that moves, so its label is lit as it goes."""
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("question")
    source = TranscriptView(transcript, theme=DARK).transcript_source

    def wording(frame: int) -> list:
        transcript.frame = frame
        transcript.version += 1
        rows = [source.line(index, 50) for index in range(source.count(50))]
        row = next(row for row in rows if "Processing" in row.text)
        # The first run is the left margin merged with the marker; the rest is
        # the wording, split into one run per brightness step.
        return list(row.spans[1:])

    def peak_column(frame: int) -> int:
        column = 0
        for span in wording(frame):
            if span.style.foreground == DARK.text:
                return column
            column += display_width(span.text)
        return -1

    # The highlight sets off from the left edge, crosses the label while the row
    # moves, and stands still while it rests, so one pass takes the moving part of
    # a pulse whatever the label's length.
    columns = [peak_column(frame) for frame in range(PULSE_FRAMES * 2)]
    width = display_width("Processing")

    assert columns[0] == -1  # the highlight is still off the left edge
    assert max(columns[: move_frames()]) >= width - 2  # it reached the end of the label
    assert all(column == -1 for column in columns[move_frames() : PULSE_FRAMES])  # and rests there
    assert columns[PULSE_FRAMES:] == columns[:PULSE_FRAMES]  # the next pulse repeats it

    # Nothing ever goes dark: every run keeps a colour from the bright end of
    # the palette, and the text itself never changes or shifts.
    for frame in range(PULSE_FRAMES * 2):
        runs = wording(frame)
        assert all(run.style.dim is False for run in runs)
        assert all(run.style.foreground != DARK.muted for run in runs)
        assert "".join(run.text for run in runs) == "Processing"


def test_a_pass_crosses_the_label_in_the_moving_part_of_the_pulse():
    """A fixed period, not a fixed speed: a long row is not crossed more slowly."""
    narrow, wide = 10, 60

    # A second of movement and a second of rest, in seconds.
    assert move_frames() * ANIMATION_SECONDS == pytest.approx(1.0)
    assert PULSE_FRAMES * ANIMATION_SECONDS == pytest.approx(2.0)
    assert sweep_column(0, narrow) == sweep_column(0, wide) == 0
    assert sweep_column(PULSE_FRAMES, wide) == 0  # the next pulse starts over
    # A frame moves the highlight the same fraction of either row — sixty columns
    # is six times ten — which is what makes both take the pulse to cross. A fifth of
    # the way in, so the highlight has left the first column on both.
    fifth = move_frames() // 5
    assert sweep_column(fifth, wide) == 6 * sweep_column(fifth, narrow)
    assert sweep_column(move_frames() - 1, narrow) >= narrow - 2
    assert sweep_column(move_frames() - 1, wide) >= wide - 4


def test_the_waiting_row_marker_moves_and_rests_with_its_highlight():
    """The row's own marker holds the sparkle while it moves and rests quiet."""
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("question")
    source = TranscriptView(transcript, theme=DARK).transcript_source

    def marker(frame: int) -> tuple[str, str | None]:
        transcript.frame = frame
        transcript.version += 1
        rows = [source.line(index, 50) for index in range(source.count(50))]
        row = next(row for row in rows if "Processing" in row.text)
        return row.text.strip()[0], row.spans[0].style.foreground

    # Moving: the sparkle in the row's ink. Resting: the dot in the quiet ink, so
    # the pause reads as one instead of as another blink.
    assert marker(0) == (RUNNING_GLYPHS[0], DARK.accent_bright)
    assert marker(move_frames()) == (RUNNING_GLYPHS[1], DARK.muted)
    assert marker(PULSE_FRAMES) == marker(0)
    assert display_width(RUNNING_GLYPHS[0]) == display_width(RUNNING_GLYPHS[1]) == 1


def test_a_reasoning_row_is_painted_flat_at_every_frame():
    """A reasoning row that is still running paints the same cells at any step.

    Only the waiting row sweeps, so a step through the transcript leaves a live
    reasoning row exactly as it was: nothing in it is lit in the body colour the
    sweep peaks with, and no span changes.
    """
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("question")
    transcript.start_thinking()
    source = TranscriptView(transcript, theme=DARK).transcript_source

    def painted(frame: int) -> list[tuple[str, object]]:
        transcript.frame = frame
        transcript.version += 1
        rows = [source.line(index, 50) for index in range(source.count(50))]
        row = next(row for row in rows if "Thinking" in row.text)
        return [(span.text, span.style) for span in row.spans]

    assert painted(0) == painted(13)
    assert all(style.foreground != DARK.text for _, style in painted(7))


def test_the_blink_demo_keeps_frames_coming_and_advances_the_blink():
    transcript = Transcript(clock=lambda: 12.34)
    # A running row is what the blink belongs to; without one the frame may
    # still advance but nothing needs repainting, so the version stays put.
    transcript.begin_turn("prompt")
    app = demo.build(transcript)
    root = app.screens.top.widget

    assert isinstance(root, demo.Blinking)
    before = transcript.version
    root.on_tick()

    # The counter is derived from the clock, one step per ANIMATION_SECONDS,
    # rather than counted per tick: the pace cannot depend on the frame rate.
    assert transcript.frame == int(12.34 / ANIMATION_SECONDS)
    assert transcript.version == before + 1


async def test_the_blink_demo_script_walks_a_turn():
    transcript = Transcript()
    turn = asyncio.create_task(demo.script(transcript))
    try:
        await asyncio.sleep(0)
        assert [entry.kind for entry in transcript.entries] == ["user", "wait"]
        assert transcript.entries[-1].status == "running"
    finally:
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)


def test_the_blink_demo_can_be_slowed_down_while_it_runs(monkeypatch):
    # The pace is a period: a key is half a second, whatever the step is.
    notch = demo.frames(demo.PACE_STEP_SECONDS)
    monkeypatch.setattr(demo.pulse_module, "PULSE_FRAMES", 4 * notch)
    harness = Harness(app=demo.build())

    harness.press("]")
    assert demo.pulse_module.PULSE_FRAMES == 3 * notch
    assert "one pass per 0.8 s" in harness.render().text

    harness.press("[")
    harness.press("[")
    assert demo.pulse_module.PULSE_FRAMES == 5 * notch


def test_the_demo_keeps_the_pace_between_a_second_and_five(monkeypatch):
    monkeypatch.setattr(demo.pulse_module, "PULSE_FRAMES", demo.pulse_module.PULSE_FRAMES)  # restored afterwards
    notch = demo.frames(demo.PACE_STEP_SECONDS)
    for _ in range(40):
        demo.nudge_pace(-notch)
    assert demo.pulse_module.PULSE_FRAMES == demo.frames(1.0)
    for _ in range(40):
        demo.nudge_pace(notch)
    assert demo.pulse_module.PULSE_FRAMES == demo.frames(5.0)


def test_the_animation_step_rate_aligns_with_the_scheduler_frame_ceiling():
    """The animation counter is derived from wall-clock time while the loop paints within its frame budget.

    ``Scheduler`` coalesces frames at 60 FPS by default (with adaptive CPU budgeting) so rapid streaming
    bursts never saturate the event loop, while ``ANIMATION_SECONDS`` keeps the sweep and blink timers
    anchored to wall-clock periods rather than frame counts.
    """
    from zettcode.presenters.pulse import ANIMATION_FPS
    from zettcode.tui.core.scheduler import DEFAULT_MAX_FPS, Scheduler

    assert 1 / ANIMATION_SECONDS == pytest.approx(ANIMATION_FPS)
    assert Scheduler().max_fps == DEFAULT_MAX_FPS
    assert ANIMATION_FPS % int(Scheduler().max_fps) == 0


async def test_app_streams_a_prompt_into_the_transcript():
    events = [
        AgentEvent(AgentEventType.REASONING_STARTED, "s"),
        AgentEvent(AgentEventType.REASONING_DELTA, "s", delta="weighing options"),
        AgentEvent(AgentEventType.REASONING_COMPLETED, "s"),
        AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="# Result\n"),
        AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="**bold** finding"),
        AgentEvent(AgentEventType.RUN_COMPLETED, "s", message=AssistantMessage(content="done")),
    ]
    app = build_app(events)
    harness = _harness(app)

    harness.write("find the bug")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    text = harness.render().text

    # The turn footer pushes the prompt out of the short test viewport, so the
    # prompt is checked in the model and the answer in what is on screen.
    assert any(entry.kind == "user" and entry.text == "find the bug" for entry in app.transcript.entries)
    assert "Result" in text
    assert "bold finding" in text
    assert "Processed for " in text
    assert app.busy is False


async def test_a_turn_that_thinks_again_after_answering_shows_both_segments(tmp_path):
    """A service may answer, run a hosted tool and think again: 0.2.1 reports that as a second segment.

    The reader watches two thinking rows in the order they happened, and the answer between them stays where it
    was written — the transcript does not merge the second thought into the first.
    """
    events = [
        AgentEvent(AgentEventType.REASONING_STARTED, "s"),
        AgentEvent(AgentEventType.REASONING_DELTA, "s", delta="first thought"),
        AgentEvent(AgentEventType.REASONING_COMPLETED, "s"),
        AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="an answer, then a search"),
        AgentEvent(AgentEventType.REASONING_STARTED, "s"),
        AgentEvent(AgentEventType.REASONING_DELTA, "s", delta="second thought"),
        AgentEvent(AgentEventType.REASONING_COMPLETED, "s"),
        AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="the real answer"),
        AgentEvent(AgentEventType.RUN_COMPLETED, "s", message=AssistantMessage(content="the real answer")),
    ]
    app = build_app(events)
    harness = _harness(app)

    harness.write("find the bug")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    thinking = [entry.text for entry in app.transcript.entries if entry.kind == "thinking"]
    assert thinking == ["first thought", "second thought"], thinking
    kinds = [entry.kind for entry in app.transcript.entries if entry.kind in ("thinking", "answer")]
    assert kinds == ["thinking", "answer", "thinking", "answer"], "each thought sits where it happened"
    assert app.busy is False


async def test_a_resumed_session_shows_one_thinking_row_before_the_answer(tmp_path):
    """The alternation is live-only: the stored turn keeps one reasoning text, so a reopen shows one block.

    zett-agent's ``AssistantMessage.reasoning`` is a single string. Recording where each segment began would be a
    storage format of our own; until then a reopened session shows the thoughts as one block above the answer, and
    this pins that rather than letting it drift silently into two invented ones.
    """
    from zett_agent.messages import AssistantMessage as Message
    from zett_agent.messages import UserMessage

    from zettcode.app.agent.conversation.replay import replay
    from zettcode.engine.storage import SessionStore

    store = SessionStore(tmp_path)
    await store.append("s", "req", UserMessage(content="find the bug"))
    await store.append("s", "req", Message(content="the real answer", reasoning="first thought\n\nsecond thought"))

    replayed = replay(store.read("s"))
    kinds = [entry.kind for entry in replayed.transcript.entries if entry.kind in ("thinking", "answer")]

    assert kinds == ["thinking", "answer"], "one stored reasoning text, one row"


async def test_leaving_before_the_warm_up_ends_does_not_wait_for_it(monkeypatch):
    """A shell closed while the runtime is still warming must not sit through it.

    The warm-up is the launch that never reached a turn: the imports it is
    running belong to that turn, and the thread they run on is a daemon nothing
    waits for either. Waiting here instead is what makes opening the shell and
    closing it again cost the whole model SDK.
    """
    app = build_app()
    never = asyncio.ensure_future(asyncio.Event().wait())
    monkeypatch.setattr(type(app.agent.runtime), "start", lambda self: never)
    app.start_background()

    started = time.perf_counter()
    await asyncio.wait_for(app.stop_background(), 2.0)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.5, f"the shutdown waited {elapsed:.2f}s for the warm-up"
    assert never.cancelled()


async def test_ctrl_d_quits_while_a_request_is_running():
    """A turn in flight does not hold the quit key back: leaving is the reader's call, from any focus.

    The key reaches the quit command whatever is running. It does not cancel the turn itself; stopping the shell
    ends the turn rather than waiting for it, which is the same code path a closed terminal window takes.
    """
    events = [AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="working on it")]
    app = build_app(events, block=True)
    app.start_background()
    harness = _harness(app)
    harness.write("something long")
    harness.press("enter")
    await asyncio.sleep(0)
    assert app.busy is True

    exits: list[bool] = []
    original_exit = app.app.exit
    app.app.exit = lambda: exits.append(True)  # type: ignore[method-assign]
    harness.press("ctrl_d")
    app.app.exit = original_exit  # type: ignore[method-assign]

    assert exits == [True], "the quit key leaves even while a turn is in flight"
    assert app.busy is True, "the key itself does not interrupt the request"
    # Stopping the shell has to end the turn rather than wait for it: a terminal
    # window closed under a streaming answer is the same code path.
    started = time.perf_counter()
    await asyncio.wait_for(app.stop_background(), 2.0)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.5, f"stopping waited {elapsed:.2f}s for the answer"
    assert app.busy is False and app.task is None


async def test_the_runtime_starts_with_the_first_turn_not_before():
    """The shell paints from the preview; the provider waits for a message."""
    app = build_app()
    harness = _harness(app)
    runtime = app.agent.runtime

    assert runtime.start_calls == 0

    harness.write("hello")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert runtime.start_calls == 1


def _text_of(message: object) -> str:
    """Return what the model reads of a message the fake was handed: a string, or a message's content."""
    if isinstance(message, str):
        return message
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(str(getattr(part, "text", "")) for part in content)


@pytest.mark.parametrize("name", ["/bgagent", "/daemon"])
async def test_bgagent_runs_the_daemon_handoff_as_a_turn(name):
    app = build_app([])
    harness = _harness(app)
    typed = f"{name} implement a cache and test it"

    await _type_command(app, harness, typed)

    shown = "/bgagent implement a cache and test it"
    assert any(entry.kind == "user" and entry.text == shown for entry in app.transcript.entries)
    read = _text_of(app.agent.runtime.client.messages[-1])
    assert read.startswith(f"{shown}\n\nDelegate the task below to a background daemon")
    assert f"{CodeReview.command()} spawn --name BG_NAME --permission" in read
    assert read.endswith("implement a cache and test it")
    assert f"`{name}`" in help_text(app.commands)


async def test_swarm_runs_task_group_handoff():
    app = build_app([])
    harness = _harness(app)
    await _type_command(app, harness, "/permission full")
    typed = "/swarm review the changes"

    await _type_command(app, harness, typed)

    assert any(entry.kind == "user" and entry.text == typed for entry in app.transcript.entries)
    read = _text_of(app.agent.runtime.client.messages[-1])
    assert read.startswith(f"{typed}\n\nCoordinate a team")
    assert "manage_group" in read and "--permission safe" in read
    assert read.endswith("review the changes")
    help_page = help_text(app.commands)
    assert "`/swarm` — Create a fresh task group and start up to four ZettCode daemons" in help_page
    assert "assigns work privately, returns after dispatch" in help_page
    assert "Requires full shell access for the lead; workers run at safe" in help_page
    assert "Usage: `/swarm <task>`" in help_page


async def test_code_review_runs_a_turn_that_asks_for_a_review_of_the_change():
    """`/code-review` is a preset: the conversation shows the command, the model reads the brief behind it."""
    app = build_app([])
    harness = _harness(app)
    typed = "/code-review the error handling"

    await _type_command(app, harness, typed)

    assert any(entry.kind == "user" and entry.text == typed for entry in app.transcript.entries)
    read = _text_of(app.agent.runtime.client.messages[-1])
    assert read.startswith(f"{typed}\n\nReview the uncommitted changes")
    assert "git diff HEAD" in read
    assert CodeReview.command() in read, "the daemon is named by this interpreter, not by a `zettcode` on the path"
    assert sys.executable in read and "-m zettcode.daemon" in read
    assert "reads and does not change" in read, "the reviewer is told the edits are the main agent's"
    assert "reuse it rather than starting another" in read, "an earlier reviewer of this workspace is preferred"
    assert f"{CodeReview.command()} list --json" in read, "the model can match its own id exactly"
    assert "--parent-session-id self" in read
    assert f"{CodeReview.command()} spawn --name REVIEW_NAME" in read, "the daemon's name is a token it fills in"
    assert "spawn --name <name>" not in read, "angle brackets in a shell word are a redirect, not a placeholder"
    assert "spawn --name code-review" not in read, "one fixed name made every daemon in the list read the same"
    assert "choose a short name for this reviewer" in read, "the model chooses a name that says what it reviews"
    assert "same name for every review" in read, "and it is told not to reuse the same name for all of them"
    assert "round after round, until nothing it found is left" in read
    assert "Keep the reviewer running" in read
    assert "reply once with `send_message`" in read and "`clean` if there are none" in read
    assert "Do not poll message history" in read
    assert "resume when the reply arrives" in read
    assert "Repeat until it replies `clean`" in read
    assert "data.jsonl" not in read, "the review resumes on delivery rather than reading the reviewer's log"
    assert read.rstrip().endswith("the error handling"), "what the reader typed is the focus"


async def test_code_review_starts_the_reviewer_at_the_readers_own_shell_level():
    """A reviewer never runs above the reader: `ask` becomes `safe`, `full` stays `full`."""
    app = build_app([])
    review = next(command for command in app.commands if command.name == "/code-review")
    host = app

    for level, expected in (("full", "full"), ("safe", "safe"), ("ask", "safe")):
        host.client.use_permission(level)
        harness = _harness(app)
        await _type_command(app, harness, "/code-review")
        read = _text_of(app.agent.runtime.client.messages[-1])
        assert f"--permission {expected}" in read, level
        assert "reads and does not change" in read
        assert review is not None


async def test_code_review_without_a_shell_asks_for_a_reading_review_instead():
    """Under `deny` neither the diff nor a reviewer can be gathered, so the brief does not pretend otherwise."""
    app = build_app([])
    app.client.use_permission("deny")
    harness = _harness(app)

    await _type_command(app, harness, "/code-review")

    read = _text_of(app.agent.runtime.client.messages[-1])
    assert "spawn --name" not in read, "no reviewer is suggested where it could not collect anything"
    assert "reading tools" in read


async def test_code_review_without_a_focus_still_asks_for_one():
    """Bare `/code-review` reviews the change rather than refusing: the focus is a default sentence."""
    app = build_app([])
    harness = _harness(app)

    await _type_command(app, harness, "/code-review")

    assert any(entry.kind == "user" and entry.text == "/code-review" for entry in app.transcript.entries)
    assert "anything that would make this change wrong" in _text_of(app.agent.runtime.client.messages[-1])


async def test_code_review_is_offered_by_help():
    app = build_app([])

    assert any(command.name == "/code-review" for command in app.commands)
    assert "`/code-review`" in help_text(app.commands)


async def test_tree_opens_a_read_only_page_at_the_exact_current_session(monkeypatch):
    from uuid import uuid4

    from zettcode.app.ui.widgets.session_tree import SessionTreePage
    from zettcode.sdk import session_tree
    from zettcode.sdk.session_tree import TreeSession, project_tree

    current, parent, other = (str(uuid4()) for _ in range(3))
    app = ZettCodeApp(TerminalAgent(FakeRuntime(FakeClient([]), session_id=current, plugins=rows_and_commands())))
    app.app.resize(60, 14)
    app.app.mount()
    harness = _harness(app)

    def read_tree(*, store, current_id, local):
        assert store == app.client.config.store
        assert current_id == current == local.session_id and local.active and local.harness == "zettcode"
        return project_tree(
            [
                TreeSession(session_id=parent, title="Offline parent"),
                TreeSession(
                    session_id=current,
                    parent_session_id=parent,
                    title="In this window",
                    harness=local.harness,
                    active=True,
                ),
                TreeSession(session_id=other, parent_session_id=parent, title="Only in All"),
            ],
            current_id=current_id,
        )

    monkeypatch.setattr(session_tree, "read_session_tree", read_tree)
    await _type_command(app, harness, "/tree")
    page = app.app.screens.top.widget
    assert isinstance(page, SessionTreePage)
    assert page.list.current.current and "In this window" in harness.render().text
    harness.press("up")
    assert not page.list.current.current and any(item.current for item in page.list.items)
    harness.press("left")
    assert len(page.list.items) == 1 and parent in page.collapsed
    harness.press("tab")
    assert page.include_history and len(page.list.items) == 1
    harness.press("right")
    assert len(page.list.items) == 3 and "Only in All" in harness.render().text
    harness.press("end")
    all_cursor = page.list.current.value
    harness.press("tab")
    assert page.list.current.value.session.session_id == parent
    harness.press("tab")
    assert page.list.current.value == all_cursor
    harness.resize(17, 9)
    narrow = harness.render().text
    assert "◌" in narrow and "○" in narrow and "*" in narrow
    assert "├─" in narrow and "└─" in narrow  # Branches survive even when a full-width label would not fit.
    assert page.list.current.value == all_cursor
    harness.press("escape")
    assert app.app.screens.top.name == "main"


async def test_plugin_commands_join_the_shell_and_run():
    """A command a plugin registered is offered with the others and handled like any other."""

    async def greet(context: CommandContext) -> CommandResult:
        return CommandResult(notification=f"hello {context.argument}".strip())

    plugins = rows_and_commands(commands=(Command("/greet", "say hello", "plugin", greet),))
    app = build_app(plugins=plugins)
    harness = _harness(app)

    assert "/greet" in [command.name for command in app.commands]
    assert "- `/greet` — say hello (`plugin`)" in help_text(app.commands)

    harness.write("/greet world")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert "hello world" in harness.render().text


def test_only_one_pinned_wait_row_can_be_open():
    """A command's row and a request's row are the same row, so the shell opens it once and settles what it opened."""
    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.plugin_api.entries import EntryKind

    transcript = Transcript()

    assert transcript.wait_for_model("Processing") is True
    assert transcript.wait_for_model("Recap \u2026 writing") is False, "the first row is the one being watched"

    waits = [entry for entry in transcript.entries if entry.kind == EntryKind.WAIT]
    assert len(waits) == 1


async def test_a_command_that_returns_work_shows_what_it_is_doing_until_it_answers():
    """A command that takes seconds hands the waiting to the shell, which says what is happening in the pinned row."""
    gate = asyncio.Event()

    async def slow(context: CommandContext) -> CommandResult:
        async def work() -> CommandResult:
            await gate.wait()
            return CommandResult(message="the recap is here")

        return CommandResult(intro="Recap \u2026 writing", run=work())

    plugins = rows_and_commands(commands=(Command("/slow", "take a while", "plugin", slow),))
    app = build_app(plugins=plugins)
    harness = _harness(app)

    harness.write("/slow")
    harness.press("enter")
    await asyncio.sleep(0.02)
    assert "Recap \u2026 writing" in harness.render().text, "the row says what is happening"

    gate.set()
    await asyncio.wait_for(app.task, 2.0)

    text = harness.render().text
    assert "the recap is here" in text
    assert "Recap \u2026 writing \u00b7 done" in text, "and settles into what it came to"


async def test_a_command_whose_work_fails_settles_the_row_and_says_why():
    """The row is what the reader is watching, so a failure ends it as `failed` and the error line follows."""

    async def broken(context: CommandContext) -> CommandResult:
        async def work() -> CommandResult:
            raise ValueError("the model refused")

        return CommandResult(intro="Recap \u2026 writing", run=work())

    plugins = rows_and_commands(commands=(Command("/broken", "fail while working", "plugin", broken),))
    app = build_app(plugins=plugins)
    harness = _harness(app)

    harness.write("/broken")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    text = harness.render().text
    assert "Recap \u2026 writing \u00b7 failed" in text
    assert "the model refused" in text
    assert not app._busy


async def test_enter_stops_a_working_command_and_takes_the_draft():
    """A command working is not a request being steered: the reader's next line wins, and the row says it stopped."""
    never = asyncio.Event()

    async def slow(context: CommandContext) -> CommandResult:
        async def work() -> CommandResult:
            await never.wait()
            return CommandResult()

        return CommandResult(intro="Recap \u2026 writing", run=work())

    plugins = rows_and_commands(commands=(Command("/slow", "take a while", "plugin", slow),))
    app = build_app(plugins=plugins)
    harness = _harness(app)

    harness.write("/slow")
    harness.press("enter")
    await asyncio.sleep(0.02)

    harness.write("and now something else")
    harness.press("enter")
    await asyncio.sleep(0.05)

    assert any(
        entry.kind == "wait" and entry.text == "Recap \u2026 writing \u00b7 stopped" for entry in app.transcript.entries
    ), "the command's row says it stopped"
    assert any(entry.kind == "user" and "and now something else" in entry.text for entry in app.transcript.entries), (
        "the draft ran"
    )
    assert not app._busy
    never.set()


async def test_enter_on_an_empty_draft_stops_a_working_command():
    """Nothing typed and Enter pressed: the row goes away because the reader is not waiting behind it."""
    never = asyncio.Event()

    async def slow(context: CommandContext) -> CommandResult:
        async def work() -> CommandResult:
            await never.wait()
            return CommandResult()

        return CommandResult(intro="Recap \u2026 writing", run=work())

    plugins = rows_and_commands(commands=(Command("/slow", "take a while", "plugin", slow),))
    app = build_app(plugins=plugins)
    harness = _harness(app)

    harness.write("/slow")
    harness.press("enter")
    await asyncio.sleep(0.02)
    harness.press("enter")
    await asyncio.sleep(0.02)

    assert any(
        entry.kind == "wait" and entry.text == "Recap \u2026 writing \u00b7 stopped" for entry in app.transcript.entries
    )
    assert not app._busy
    assert app.composer.text == ""
    never.set()


async def test_escape_stops_a_command_that_is_still_working():
    """The pinned row is what the reader is looking at, so stopping the command settles it, not leaves it spinning."""
    never = asyncio.Event()

    async def slow(context: CommandContext) -> CommandResult:
        async def work() -> CommandResult:
            await never.wait()
            return CommandResult()

        return CommandResult(intro="Recap \u2026 writing", run=work())

    plugins = rows_and_commands(commands=(Command("/slow", "take a while", "plugin", slow),))
    app = build_app(plugins=plugins)
    harness = _harness(app)

    harness.write("/slow")
    harness.press("enter")
    await asyncio.sleep(0.02)
    harness.press("escape")
    await asyncio.sleep(0.02)

    text = harness.render().text
    assert "Recap \u2026 writing \u00b7 stopped" in text
    assert not app._busy


async def test_a_command_can_run_its_argument_as_a_turn_of_the_conversation():
    """A command that asks the model something produces the turn a reader would have produced."""
    events = [AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="looks fine to me")]

    async def review(context: CommandContext) -> CommandResult:
        assert await context.require_host().prompt(f"Review the change: {context.argument}")
        return CommandResult()

    plugins = rows_and_commands(commands=(Command("/review", "review something", "plugin", review),))
    app = build_app(events, plugins=plugins)
    harness = _harness(app)

    await _type_command(app, harness, "/review the parser")

    said = "Review the change: the parser"
    assert any(entry.kind == "user" and entry.text == said for entry in app.transcript.entries)
    assert app.agent.runtime.client.messages[-1] == said, "the model is asked exactly what the reader sees"
    assert "/review" not in "\n".join(entry.text for entry in app.transcript.entries if entry.kind == "user")
    assert not any("Review the change" in entry.text for entry in app.transcript.entries if entry.kind == "notice")
    assert "looks fine to me" in harness.render().text


async def test_a_command_running_a_prompt_while_busy_is_refused_not_queued_hidden():
    """Without ``when_busy``, a request in flight refuses the command, so no prompt is started behind its back."""

    async def review(context: CommandContext) -> CommandResult:
        await context.require_host().prompt("never mind")
        return CommandResult()

    plugins = rows_and_commands(commands=(Command("/review", "review something", "plugin", review),))
    app = build_app(block=True, plugins=plugins)
    harness = _harness(app)

    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0.05)
    harness.write("/review now")
    harness.press("enter")
    await asyncio.sleep(0.05)

    assert not any(entry.text == "never mind" for entry in app.transcript.entries)
    assert any("busy" in entry.text for entry in app.transcript.entries if entry.kind == "notice")

    harness.press("ctrl_c")
    await asyncio.wait_for(app.task, 2.0)


async def test_prompt_treats_a_blank_shown_as_no_shown_and_a_shown_equal_to_the_text_as_plain():
    """`shown` never changes what a turn is: blank falls back to the text, equal text starts one turn."""

    async def review(context: CommandContext) -> CommandResult:
        host = context.require_host()
        assert await host.prompt("the text", shown="   ") is True
        return CommandResult()

    plugins = rows_and_commands(commands=(Command("/review", "review something", "plugin", review),))
    app = build_app([], plugins=plugins)
    harness = _harness(app)

    await _type_command(app, harness, "/review")

    assert app.agent.runtime.client.messages[-1] == "the text"
    assert any(entry.kind == "user" and entry.text == "the text" for entry in app.transcript.entries)


async def test_a_plugin_command_asking_for_nothing_starts_no_turn():
    """A blank text — or a command whose argument was left out — is not a turn."""
    ran: list[str] = []

    async def review(context: CommandContext) -> CommandResult:
        ran.append(context.argument)
        assert await context.require_host().prompt(context.argument) is False
        return CommandResult()

    plugins = rows_and_commands(commands=(Command("/review", "review something", "plugin", review),))
    app = build_app([], plugins=plugins)
    harness = _harness(app)

    await _type_command(app, harness, "/review")

    assert ran == [""]
    assert app.agent.runtime.client.messages == []


async def test_plugin_load_failures_are_shown_at_startup():
    """A plugin that cannot load is reported instead of disappearing silently."""
    app = build_app(plugins=rows_and_commands(failures=("greeter: bad config",)))

    assert any(entry.text == "plugin: greeter: bad config" for entry in app.transcript.entries)


async def test_plugin_segments_join_the_header_and_status_rows():
    """A segment is drawn where it asked to be, and reads the current state."""
    seen: list[ShellContext] = []

    def header(context: ShellContext) -> str:
        seen.append(context)
        return "plug-header"

    def status(context: ShellContext) -> TextLine:
        muted = Style(foreground=context.display.theme.muted, bold=True)
        return TextLine((Span("plug-status", muted),))

    plugins = rows_and_commands(extra=(("header", "right", header), ("status", "right", status)))
    app = build_app(plugins=plugins)
    text = _harness(app).render().text
    status_line = app._status_right().text

    assert "plug-header" in text
    # A plugin segment follows the built-in content of its row.
    assert text.index("gpt-5-mini") < text.index("plug-header")
    assert status_line.index("jump to message") < status_line.index("plug-status")
    context = seen[0]
    assert context.model.name == "gpt-5-mini" and context.model.config.model == "gpt-5-mini"
    assert context.session.workspace == app.agent.workspace
    assert context.session.name == "New session" and context.session.title is None
    assert context.display.theme is app.app.theme
    assert context.model.efforts and context.model.effort in context.model.efforts
    assert context.activity.auto_shell is False and context.activity.busy is False
    assert context.activity.status == "ready" and context.activity.tasks == ()
    assert context.display.scrolled_up is False
    assert (context.display.width, context.display.height) == (60, 14)
    assert context.display.screen == "main"
    assert context.config is app.agent.runtime.config


async def test_a_broken_plugin_segment_only_drops_itself():
    """A builder that raises loses its own segment, not the frame."""

    def boom(context: ShellContext) -> str:
        raise RuntimeError("nope")

    plugins = rows_and_commands(extra=(("status", "right", boom), ("status", "right", lambda context: "still here")))
    app = build_app(plugins=plugins)

    assert "still here" in _harness(app).render().text


async def test_a_segment_that_returns_nothing_leaves_the_row_untouched():
    """None or an empty string draws no separator either."""
    plugins = rows_and_commands(extra=(("header", "right", lambda context: None),))
    decorated = build_app(plugins=plugins)._header_left()
    plain = build_app()._header_left()

    assert decorated.text == plain.text
    assert decorated.spans == plain.spans


async def test_a_plugin_can_take_a_builtin_row_side_over():
    """Registering under the builtin's slot name replaces it, side by side."""
    plugins = rows_and_commands(override=(("status", "left", "status_left", lambda context: "mine"),))
    app = build_app(plugins=plugins)

    assert app._status_left().text == "mine"
    # The slots it did not touch keep their builtin content.
    assert "gpt-5-mini" in app._header_right().text
    assert "jump to message" in app._status_right().text


async def test_a_declared_builder_can_take_the_side_over():
    """Returning ``(line, True)`` drops what the segments before it painted."""

    def drawn(context: ShellContext) -> tuple[str, bool]:
        return "mine", True

    plugins = rows_and_commands(extra=(("status", "left", drawn), ("status", "left", lambda context: "beside")))
    app = build_app(plugins=plugins)

    assert app._status_left().text == "mine · beside"
    assert "New session" not in app._status_left().text  # the builtin segment went away


async def test_the_compact_command_compacts_now():
    """`/compact` asks the client for one pass, and the pass keeps out of the session."""
    app = build_app()
    harness = _harness(app)

    harness.write("/compact")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    runtime = app.agent.runtime
    ((config, model),) = runtime.client.compactions
    assert config.session_id == app.agent.session_id  # the pass runs on the active session
    assert model is runtime.provider
    assert runtime.start_calls == 1
    # The pass dispatches its own events, so the row animates like every other run.
    assert any(entry.kind == "thinking" and entry.text == "the parser was fixed" for entry in app.transcript.entries)
    # It is not a turn: nothing was echoed as a user message.
    assert not any(entry.kind == "user" for entry in app.transcript.entries)
    assert runtime.client.messages == []


async def test_the_compact_command_waits_for_the_current_request():
    app = build_app(hold=True)
    harness = _harness(app)
    client = app.agent.runtime.client
    await _start_a_request(harness)
    turn = app.task

    harness.write("/compact")
    harness.press("enter")

    assert app._pending == ["/compact"]
    assert app.composer.text == ""
    assert app.task is turn and not turn.done()
    assert client.compactions == []

    client.released.set()
    await asyncio.wait_for(turn, 2.0)
    assert app.task is not turn
    await asyncio.wait_for(app.task, 2.0)
    assert len(client.compactions) == 1
    assert app._pending == []


async def test_the_compact_command_puts_its_row_up_before_the_pass(monkeypatch):
    """The row is a placeholder for work with no await in it, so it exists before the pass starts."""
    app = build_app()
    seen: list[bool] = []
    order: list[str] = []

    async def wait_for_frame() -> None:
        running = any(
            entry.kind == "thinking" and getattr(entry, "title", "") == "Compacting" and entry.running
            for entry in app.transcript.entries
        )
        order.append("wait-with-row" if running else "wait-without-row")

    async def compact(self):
        order.append("work")
        seen.append(
            any(
                entry.kind == "thinking" and getattr(entry, "title", "") == "Compacting" and entry.running
                for entry in app.transcript.entries
            )
        )
        return None

    monkeypatch.setattr(app.app, "wait_for_frame", wait_for_frame)
    monkeypatch.setattr(type(app.agent), "_compact_pass", compact)
    harness = _harness(app)

    harness.write("/compact")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert order == ["wait-with-row", "work"], "the row has to be drawn before the pass starts"
    assert seen == [True]
    row = next(
        entry
        for entry in app.transcript.entries
        if entry.kind == "thinking" and getattr(entry, "title", "") == "Compacting"
    )
    assert not row.running, "the placeholder is closed even when the pass reports nothing"


async def test_a_second_compact_without_a_new_message_is_refused(tmp_path):
    """Nothing new since the checkpoint: the command reports it instead of running."""
    store = SessionStore(tmp_path)
    node = await store.append("session-0001", "request-1", UserMessage(content="the parser crashes"))
    await store.checkpoint("session-0001", CompactedMessage(content="summary"), node, 0)

    app = build_app()
    app.agent.runtime.persistence.store = store
    harness = _harness(app)

    harness.write("/compact")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    errors = [entry for entry in app.transcript.entries if entry.kind == "notice" and entry.text.startswith("Already")]
    assert [entry.text for entry in errors] == ["Already compacted; send a message before compacting again"]
    assert app.agent.runtime.client.compactions == []  # the pass never ran
    assert not any(
        entry.kind == "thinking" and getattr(entry, "title", "") == "Compacting" for entry in app.transcript.entries
    ), "a refusal must not leave an empty working row"


@pytest.mark.parametrize("busy", [False, True])
async def test_the_export_command_writes_an_html_file(tmp_path, busy):
    """`/export <path>` writes the session after any active turn and says where it landed."""
    store = SessionStore(tmp_path)
    timing = MessageTiming(
        started_at=datetime.now(timezone.utc), completed_at=datetime.now(timezone.utc), duration_ns=2_000_000_000
    )
    await store.append("session-0001", "r1", UserMessage(content="fix <the> parser"), timing=timing)
    await store.append("session-0001", "r1", AssistantMessage(content="Fixed it."), timing=timing)

    app = build_app(hold=busy)
    app.agent.runtime.persistence.store = store
    harness = _harness(app)
    target = tmp_path / "session.html"
    if busy:
        await _start_a_request(harness)
    turn = app.task

    harness.write(f"/export {target}")
    harness.press("enter")
    if busy:
        assert app._pending == [f"/export {target}"]
        assert app.task is turn and not turn.done()
        assert not target.exists()
        app.agent.runtime.client.released.set()
        await asyncio.wait_for(turn, 2.0)
        assert app.task is not turn
    await asyncio.wait_for(app.task, 2.0)

    page = target.read_text(encoding="utf-8")
    assert "<!doctype html>" in page
    assert "LLM interaction trace" in page and "Turn 1" in page and "Current request" in page
    assert "fix &lt;the&gt; parser" in page  # the message is escaped, not markup
    assert str(target.resolve()) in app.transcript.entries[-1].text  # the path is reported


async def test_export_refuses_a_session_that_was_never_stored(tmp_path):
    app = build_app()
    app.agent.runtime.persistence.store = SessionStore(tmp_path / "empty")
    target = tmp_path / "never.html"

    with pytest.raises(ValueError, match="Nothing to export"):
        await app.agent.export_session(target)

    assert not target.exists()  # the file is only written once the page exists


async def test_busy_work_keeps_the_frames_coming():
    """A waiting row animates from the frame counter, so work holds the token."""
    app = build_app(block=True)
    harness = _harness(app)

    harness.write("/compact")
    harness.press("enter")
    await asyncio.sleep(0)

    assert "activity" in app.app.scheduler.animations

    app.task.cancel()
    await asyncio.gather(app.task, return_exceptions=True)

    assert app.app.scheduler.animations == ()


async def test_the_projector_streams_a_compaction_into_its_own_row():
    """Compaction events drive a row like reasoning, plus the outcome notice."""
    app = build_app()

    await app.projector.dispatch(AgentEvent(AgentEventType.COMPACTION_STARTED, "session-0001"))
    await app.projector.dispatch(
        AgentEvent(AgentEventType.COMPACTION_TEXT_DELTA, "session-0001", delta="the parser was fixed")
    )
    await app.projector.dispatch(AgentEvent(AgentEventType.COMPACTION_COMPLETED, "session-0001", applied=True))

    rows = [entry for entry in app.transcript.entries if entry.kind == "thinking"]
    assert [row.title for row in rows] == ["Compacting"]
    assert rows[0].text == "the parser was fixed"
    assert rows[0].status == "completed"
    assert rows[0].duration is not None
    assert any(
        entry.kind == "notice" and "Context compaction applied" in entry.text for entry in app.transcript.entries
    )


async def test_a_failed_request_shows_the_reason_not_the_task_group():
    """An MCP server that is down fails the turn inside a task group."""
    app = build_app()
    harness = _harness(app)

    async def failing(parts, **options):
        raise ExceptionGroup(
            "unhandled errors in a TaskGroup",
            [ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("All connection attempts failed")])],
        )
        yield  # pragma: no cover - unreachable, and what makes this a generator

    app.agent.stream = failing

    harness.write("你有哪些 skill")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    notices = [entry.text for entry in app.transcript.entries if entry.kind == "notice"]
    assert any(text.startswith("error: All connection attempts failed. /continue") for text in notices), notices
    assert not any("TaskGroup" in text for text in notices)
    failed = [entry for entry in app.transcript.entries if entry.kind == "notice" and entry.level == "error"]
    assert any(entry.text.startswith("error: ") for entry in failed)


def test_elapsed_text_shows_hours_minutes_and_seconds():
    assert elapsed_text(0.4) == "0s"
    assert elapsed_text(3.2) == "3s"
    assert elapsed_text(59.6) == "1m 0s"
    assert elapsed_text(22 * 60 + 30) == "22m 30s"
    assert elapsed_text(59 * 60 + 59) == "59m 59s"
    assert elapsed_text(3600) == "1h 0m 0s"
    assert elapsed_text(2 * 3600 + 5 * 60 + 7) == "2h 5m 7s"
    assert elapsed_text(24 * 3600 + 1) == "24h 0m 1s"
    assert elapsed_text(-5) == "0s"


def test_row_durations_count_tenths_of_a_second_under_a_minute():
    # A tenth is enough to see a row move, and milliseconds would change the
    # column's width on every repaint.
    assert duration_text(0.0) == "0.0 s"
    assert duration_text(0.34) == "0.3 s"
    assert duration_text(12.36) == "12.4 s"
    assert duration_text(59.94) == "59.9 s"
    assert duration_text(None) == "done"

    now = [0.0]
    transcript = Transcript(clock=lambda: now[0])
    transcript.begin_turn("question")
    now[0] = 1.25
    transcript.advance_frame()

    # 44 columns leave the transcript's two-cell right margin and still hold the whole line.
    assert f"Processing (1s {SEPARATOR} {STOP_HINT})" in "\n".join(_rendered(transcript, 44))

    # The reasoning row is read the same way, running or finished.
    now[0] = 0.0
    thinking = Transcript(clock=lambda: now[0])
    thinking.begin_turn("question")
    thinking.start_thinking()
    now[0] = 1.25
    thinking.advance_frame()

    assert "Thinking  1.2 s" in "\n".join(_rendered(thinking, 40))

    thinking.complete_thinking()

    assert "Thought for 1.2 s" in "\n".join(_rendered(thinking, 40))


def test_a_row_switches_to_minutes_once_a_minute_is_past():
    """Nobody reads 134.5 s: past a minute the row counts in minutes and hours."""
    assert duration_text(60.0) == "1m 0s"
    assert duration_text(100.4) == "1m 40s"
    assert duration_text(134.5) == "2m 14s"
    assert duration_text(59 * 60 + 59.4) == "59m 59s"
    assert duration_text(3600) == "1h 0m"
    assert duration_text(2 * 3600 + 5 * 60 + 7) == "2h 5m"
    # The tenth that would round up to a minute is the minute, not "60.0 s".
    assert duration_text(59.96) == "1m 0s"

    # The pinned row is read the same way while it runs.
    now = [0.0]
    transcript = Transcript(clock=lambda: now[0])
    transcript.begin_turn("question")
    now[0] = 100.4
    transcript.heard()  # the model has been talking, so this is a long run and not a silent one
    transcript.advance_frame()

    # Wide enough for the aside, which names both keys that stop a run.
    assert f"Processing (1m 40s {SEPARATOR} {STOP_HINT})" in "\n".join(_rendered(transcript, 48))


def test_clock_text_formats_a_local_reading():
    assert clock_text(datetime(2026, 10, 3, 9, 5)) == "09:05"
    assert clock_text(datetime(2026, 10, 3, 23, 59)) == "23:59"


async def test_a_stopped_request_closes_the_rows_it_left_running():
    """A tool whose result never comes stops with the request, not hours later."""
    events = [AgentEvent(AgentEventType.TOOL_STARTED, "s", tool_calls=(ToolCall("1", "read_file", {"path": "a.py"}),))]
    app = build_app(events, block=True)
    harness = _harness(app)
    harness.write("read it")
    harness.press("enter")
    await asyncio.sleep(0)

    harness.press("ctrl_c")
    await asyncio.wait_for(app.task, 2.0)

    tool = next(entry for entry in app.transcript.entries if entry.kind == "tool")
    assert tool.status is EntryStatus.SKIPPED
    assert tool.text == "Result unavailable (request ended)"
    assert not [entry for entry in app.transcript.entries if getattr(entry, "status", None) is EntryStatus.RUNNING]
    assert "Running" not in harness.render().text


async def test_the_composer_prompt_lines_up_with_the_message_above_it():
    """The arrow the reader types under sits in the column of the one they sent."""
    app = build_app()
    harness = _harness(app)
    harness.write("fix the parser")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    frame = harness.render()
    arrows = [row.index(PROMPT) for row in frame.lines if PROMPT in row]

    assert len(arrows) == 2  # the message and the composer
    assert arrows[0] == arrows[1]
    # And the caret waits where that message's own text begins.
    message = next(row for row in frame.lines if "fix the parser" in row)
    assert frame.cursor is not None and frame.cursor.x == message.index("fix")


async def test_each_turn_reports_how_long_it_took(monkeypatch):
    app = build_app()
    harness = _harness(app)
    monkeypatch.setattr(app_module, "monotonic", iter([100.0, 131.5]).__next__)
    monkeypatch.setattr(app_module, "clock_text", lambda: "13:14")

    harness.write("find the bug")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    settled = app.transcript.entries[-1]
    assert settled.kind == "wait" and settled.status is EntryStatus.COMPLETED
    assert settled.text == "Processed for 32s \u00b7 13:14"
    assert "Processed for 32s \u00b7 13:14" in harness.render().text


async def test_app_steers_a_second_prompt_and_ctrl_c_stops_the_first():
    app = build_app(block=True)
    harness = _harness(app)

    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    await _send_during_run(harness, "second")

    assert app.busy is True
    # A second prompt while busy is queued to steer the running turn once the reader
    # says that is what it is, so it is shown in the queue rather than refused.
    assert app.steering.messages == ("second",)
    assert not any("busy" in entry.text for entry in app.transcript.entries if entry.kind == "notice")

    harness.press("ctrl_c")
    await asyncio.wait_for(app.task, 2.0)

    assert app.busy is False
    assert any("stopped" in entry.text for entry in app.transcript.entries if entry.kind == "notice")
    assert app.steering.messages == ()
    # The steering message the agent never adopted is not lost with the request.
    assert app.composer.text == "second"

    # The pinned row is settled, not left running and not removed: a stopped
    # request still says how long it ran and where it stopped, which is what a
    # reader looks for after interrupting one.
    settled = app.transcript.entries[-1]
    assert settled.kind == "wait" and settled.status is EntryStatus.COMPLETED
    assert settled.text.startswith("Stopped for ")
    assert not any(getattr(entry, "status", None) is EntryStatus.RUNNING for entry in app.transcript.entries)


async def test_a_steering_message_is_echoed_when_the_agent_adopts_it():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    await _send_during_run(harness, "second")
    await _send_during_run(harness, "third")
    assert app.steering.messages == ("second", "third")

    for text in ("second", "third"):
        await app.projector.dispatch(
            AgentEvent(AgentEventType.STEERING_STARTED, "session-0001", steering_message=UserMessage(content=text))
        )

    assert app.steering.messages == ()
    assert [entry.text for entry in app.transcript.entries if entry.kind == "user"] == ["first", "second", "third"]

    app.task.cancel()
    await asyncio.gather(app.task, return_exceptions=True)


async def test_interrupting_a_steering_batch_shows_one_notice_and_settles_each_message():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    try:
        for text in ("second", "third"):
            await _send_during_run(harness, text)
            await app.projector.dispatch(
                AgentEvent(AgentEventType.STEERING_STARTED, "session-0001", steering_message=UserMessage(content=text))
            )
        interrupted = []
        app.projector.on_steering_interrupted = interrupted.append
        for text in ("second", "third"):
            await app.projector.dispatch(
                AgentEvent(
                    AgentEventType.STEERING_INTERRUPTED, "session-0001", steering_message=UserMessage(content=text)
                )
            )
        notice = "steering superseded by a newer message"
        assert interrupted == ["second", "third"]
        assert app.steering.messages == ()
        assert sum(entry.kind == "notice" and entry.text == notice for entry in app.transcript.entries) == 1
        # A later interrupted batch is a new notice, not swallowed by permanent deduplication.
        await app.projector.dispatch(
            AgentEvent(AgentEventType.STEERING_STARTED, "session-0001", steering_message=UserMessage(content="fourth"))
        )
        await app.projector.dispatch(
            AgentEvent(
                AgentEventType.STEERING_INTERRUPTED, "session-0001", steering_message=UserMessage(content="fourth")
            )
        )
        assert sum(entry.kind == "notice" and entry.text == notice for entry in app.transcript.entries) == 2
    finally:
        app.task.cancel()
        await asyncio.gather(app.task, return_exceptions=True)


async def test_steering_emits_the_external_event_the_agent_listens_for():
    runtime = FakeRuntime(FakeClient())
    agent = TerminalAgent(runtime)

    assert agent.steer("   ") is False
    assert agent.steer("stop and explain") is True

    event, _config = runtime.client.agent.emitted[-1]
    assert event.name == "steering_message"
    assert event.payload == {"content": "stop and explain"}


async def test_a_mention_expands_for_the_model_but_the_transcript_keeps_the_typed_text():
    app = build_app()
    harness = _harness(app)
    note = MapMentions({"note": "The injected note."})
    app.mentions = MentionRegistry([note])
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, mentions=(note,))
    harness.write("@note fix the parser")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    sent = app.agent.runtime.client.messages[-1]
    assert isinstance(sent, UserMessage)
    assert sent.text.count("The injected note.") == 1, "the reference is explained once, not by both layers"
    assert sent.attributes["prompt"] == "@note fix the parser"
    assert any(entry.kind == "user" and entry.text == "@note fix the parser" for entry in app.transcript.entries)


def test_accepting_a_mention_keeps_the_rest_of_the_draft():
    app = build_app()
    note = MapMentions({"note": "The injected note."})
    app.mentions = MentionRegistry([note])
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, mentions=(note,))
    app.composer.completer = CommandCompleter(app.commands, app.mentions)
    harness = _harness(app)
    harness.write("你好 @no")
    harness.render()
    assert [item.value for item in app.completions.items] == ["@note"]

    harness.press("enter")

    assert app.composer.text == "你好 @note "


async def test_a_mention_also_applies_to_a_turn_that_carries_an_image():
    app = build_app()
    app.agent.runtime.use_model("GPT-4o")
    harness = _harness(app)
    note = MapMentions({"note": "The injected note."})
    app.mentions = MentionRegistry([note])
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, mentions=(note,))
    app.composer.attach_image(b"png-bytes", "image/png")
    harness.write("@note look at this")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    sent = app.agent.runtime.client.messages[-1]
    assert isinstance(sent, UserMessage)
    assert "The injected note." in sent.text
    assert "@note" in sent.attributes["prompt"]


async def test_steering_stops_at_the_limit_and_the_message_becomes_a_follow_up():
    """The ninth steering message cannot be steered, and is not lost: it waits as a follow-up."""
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)

    queued = tuple(f"steer {index}" for index in range(MAX_STEERING))
    for message in queued:
        await _send_during_run(harness, message)

    assert app.steering.messages == queued

    harness.write("one too many")
    harness.press("enter")
    await asyncio.sleep(0)

    assert app.steering.messages == queued, "nothing more was steered"
    assert app._steering_sent == MAX_STEERING
    assert app.follow_ups.messages == ("one too many",), "no question to ask: only a follow-up is possible"
    assert any(
        entry.kind == "notice" and "steering limit reached" in entry.text and "follow-up" in entry.text
        for entry in app.transcript.entries
    )
    assert app.composer.text == "", "the draft was taken"

    app.task.cancel()
    await asyncio.gather(app.task, return_exceptions=True)


def test_the_steering_queue_shows_pending_messages_and_collapses_when_empty():
    queue = SteeringQueue()
    assert queue.preferred_height() == 0
    assert queue.set_messages(["stop editing", "then explain"]) is True
    assert queue.set_messages(["stop editing", "then explain"]) is False

    lines = Harness(queue, width=60, height=3).text().splitlines()

    assert lines[0].lstrip().startswith("\u21b3 stop editing")
    assert lines[1].lstrip().startswith("\u21b3 then explain")
    # The right-aligned badge names each row as a steering message.
    assert lines[0].endswith("steer")
    assert lines[1].endswith("steer")
    # The note says when the agent will actually adopt them.
    assert "sent when the running tool call or assistant message ends" in lines[2]


def _palette(theme) -> set[str]:
    """Return every colour one palette can paint, code tokens included."""
    values = {getattr(theme, attribute.name) for attribute in fields(theme) if attribute.name != "code"}
    values |= {getattr(theme.code, attribute.name) for attribute in fields(theme.code)}
    return {value for value in values if isinstance(value, str)}


def _run_context(session_id: str = "session-0001") -> AgentRunContext:
    """Build the run context a hook receives, for tests that call one directly."""
    return AgentRunContext(AgentRunConfig(session_id=session_id), AgentState(), {})


def test_the_terminal_title_follows_the_session():
    """The tab says what the session is about, like an editor tab does."""
    app = build_app()

    assert app.app.title() == "◈ zettcode · New session"

    app._session_title = "Fix the parser crash"

    assert app.app.title() == "◈ zettcode · Fix the parser crash"

    app._session_title = "修复解析器"
    assert app.app.title() == "◈ zettcode · 修复解析器"

    app._session_title = None
    assert app.app.title() == "◈ zettcode · New session"


async def test_ctrl_v_attaches_the_clipboard_image_to_the_prompt(monkeypatch):
    app = build_app()
    app.agent.runtime.active_model = app.agent.runtime.config.models[1]  # GPT-4o takes images
    harness = _harness(app)
    monkeypatch.setattr(keys_module, "read_image", lambda: (b"png-bytes", "image/png"))

    harness.write("what is wrong here?")
    harness.press("ctrl_v")

    assert app.composer.text == "what is wrong here?[image #1]"
    assert harness.render().text.count("[image #1]") >= 1

    harness.press("enter")
    await asyncio.sleep(0.05)

    message = app.agent.runtime.client.messages[-1]
    assert isinstance(message, UserMessage)
    assert message.text == "what is wrong here?[image #1]"
    assert len(message.parts) == 2
    assert message.parts[1].source.data == b"png-bytes"


async def test_a_prompt_keeps_images_where_the_chips_were_written(monkeypatch):
    app = build_app()
    app.agent.runtime.active_model = app.agent.runtime.config.models[1]
    harness = _harness(app)
    monkeypatch.setattr(keys_module, "read_image", lambda: (b"png-bytes", "image/png"))

    harness.write("this ")
    harness.press("ctrl_v")
    harness.write(" is broken")
    harness.press("enter")
    await asyncio.sleep(0.05)

    message = app.agent.runtime.client.messages[-1]
    assert isinstance(message, UserMessage)
    assert [part.text if isinstance(part, TextContent) else "image" for part in message.parts] == [
        "this [image #1]",
        "image",
        " is broken",
    ]


async def test_a_second_ctrl_v_adds_a_second_image(monkeypatch):
    app = build_app()
    app.agent.runtime.active_model = app.agent.runtime.config.models[1]
    harness = _harness(app)
    pending = [(b"first", "image/png"), (b"second", "image/png")]
    monkeypatch.setattr(keys_module, "read_image", lambda: pending.pop(0))

    harness.press("ctrl_v")
    harness.press("ctrl_v")
    harness.write("compare")
    harness.press("enter")
    await asyncio.sleep(0.05)

    message = app.agent.runtime.client.messages[-1]
    assert isinstance(message, UserMessage)
    assert [part.source.data for part in message.parts if isinstance(part, ImageContent)] == [
        b"first",
        b"second",
    ]


async def test_attaching_says_so_when_there_is_nothing_to_attach(monkeypatch):
    app = build_app()
    app.agent.runtime.active_model = app.agent.runtime.config.models[1]
    harness = _harness(app)
    monkeypatch.setattr(keys_module, "read_image", lambda: None)

    harness.press("ctrl_v")

    assert app.composer.text == ""
    assert any("no image on the clipboard" in getattr(entry, "text", "") for entry in app.transcript.entries)


async def test_a_model_without_image_input_refuses_an_attachment(monkeypatch):
    app = build_app()  # the default model is text-only
    harness = _harness(app)
    monkeypatch.setattr(keys_module, "read_image", lambda: (b"png-bytes", "image/png"))

    harness.press("ctrl_v")

    assert app.composer.text == ""
    refused = [entry for entry in app.transcript.entries if "does not take images" in getattr(entry, "text", "")]
    assert refused and all(entry.level == "error" for entry in refused)


async def test_a_pasted_image_is_refused_by_a_model_that_cannot_read_it():
    """A base64 paste never goes past the clipboard, so the model is checked here."""
    app = build_app()  # the default model is text-only
    harness = _harness(app)
    data = b"\x89PNG\r\n\x1a\n" + b"pixels" * 60
    harness.paste("data:image/png;base64," + base64.b64encode(data).decode())

    harness.press("enter")
    await asyncio.sleep(0.05)

    assert app.agent.runtime.client.messages == []
    assert app.composer.text == "[image #1]"  # the draft is kept so it can be removed
    refused = [entry for entry in app.transcript.entries if "does not take images" in getattr(entry, "text", "")]
    assert refused and all(entry.level == "error" for entry in refused)


async def test_the_title_command_names_the_session(tmp_path):
    store = SessionStore(tmp_path)
    app = build_app()
    app.agent.runtime.persistence.store = store
    harness = _harness(app)

    harness.write("/title")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert any("no title yet" in entry.text for entry in app.transcript.entries)

    harness.write("/title  Fix the parser crash  ")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    # Trimmed, stored, and shown without waiting for the next turn.
    assert store.session_title("session-0001") == "Fix the parser crash"
    assert "Fix the parser crash" in app._header_left().text
    assert app.app.title() == "◈ zettcode · Fix the parser crash"

    harness.write("/title")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert any("Fix the parser crash" in entry.text for entry in app.transcript.entries)

    harness.write("/title " + "x" * 300)
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert any("between 1 and" in entry.text for entry in app.transcript.entries)


async def test_a_resumed_session_with_pictures_never_shows_their_payload(tmp_path):
    """The case a reader actually meets: a session with a pasted screenshot in it.

    Two megabytes of base64 live in the stored message, and the panel must count
    them as one image each — not as text — display nothing of them, and answer the
    same way the second time it is opened. The provider's count is still the total.
    """
    app = build_app()
    app.agent.runtime.active_model = replace(app.agent.runtime.active_model, context_window=1_000_000)
    store = SessionStore(tmp_path / "sessions")
    app.agent.runtime.persistence.store = store
    question = "the question before the picture " * 3
    caption = "what is in this screenshot? " * 2
    await store.append("session-0014", "r1", UserMessage(content=question))
    await store.append(
        "session-0014",
        "r1",
        AssistantMessage(content="an answer"),
        usage=ModelUsage(input_tokens=326_277, output_tokens=20, cache_read_tokens=320_000),
    )
    await store.append(
        "session-0014",
        "r2",
        UserMessage(
            content=[
                TextContent(text=caption),
                ImageContent(source=ImageBytesSource(data=b"A" * 2_000_000, media_type="image/png")),
            ]
        ),
    )
    harness = _harness(app)

    def estimated(text: str) -> int:
        """What the fake runtime's counter answers for a string, exactly."""
        return max(1, round(len(text) / 4))

    app.restore_session("session-0014")
    opened: list[tuple[str, str]] = []
    for _ in range(2):
        harness.write("/context")
        harness.press("enter")
        await asyncio.wait_for(app.task, 2.0)
        page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, ContextPage))
        rows = _context_rows(page)
        opened.append((page.title, rows["User messages"]))
        assert "base64" not in harness.render().text, "the payload is not on screen"
        harness.press("escape")

    assert opened[0] == opened[1], "the same session answers the same way twice"
    title, users_row = opened[0]
    assert title == "Context  326,277 / 1,000,000 tokens"

    report = await app.agent.context_report()
    counted = {share.name: share.tokens for share in report.shares}
    expected = estimated(question) + estimated(caption + "\n[image]") + IMAGE_TOKENS
    assert counted["User messages"] == expected, f"the two messages and their picture, {counted}"

    # And the row says the share of the measured total that number is.
    share = expected / report.measured * 100
    assert f"{share:.1f}%" in users_row, users_row
    # A restored session has no tool schemas yet, so the provider's total is not divided between the rows:
    # the tokens in the row are the local count itself.
    assert f"{expected:,}" in users_row, users_row


async def test_a_resumed_session_shows_the_rows_a_store_can_answer(tmp_path):
    """The whole panel, row by row, for the case a reader meets most often.

    A session resumed from disk has: the instructions, the dialogue a compaction
    kept, the summary that replaced the rest — and no environment notes and no tool
    schemas, which only exist inside a request this process has not sent. Its total
    is the count the provider billed for the last call the session really made.
    """
    app = build_app()
    app.agent.runtime.active_model = replace(app.agent.runtime.active_model, context_window=1_000_000)
    store = SessionStore(tmp_path / "sessions")
    app.agent.runtime.persistence.store = store
    await store.append("session-0013", "r1", UserMessage(content="an earlier question " * 10))
    await store.append(
        "session-0013",
        "r1",
        AssistantMessage(content="an earlier answer"),
        usage=ModelUsage(input_tokens=326_277, output_tokens=20, cache_read_tokens=320_000),
    )
    await store.append("session-0013", "r2", CompactedMessage(content="what the summary kept " * 5))
    await store.append("session-0013", "r2", UserMessage(content="the question that followed"))
    harness = _harness(app)

    app.restore_session("session-0013")
    harness.write("/context")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, ContextPage))

    assert page.title == "Context  326,277 / 1,000,000 tokens", "the total is what the provider billed"
    rows = _context_rows(page)
    assert list(rows) == [
        "System prompt",
        "Environment notes",
        "Tool schemas",
        "User messages",
        "Assistant messages",
        "Compaction summary",
    ]
    pending = [name for name, row in rows.items() if "pending" in row]
    assert pending == ["Environment notes", "Tool schemas"]
    shares = [float(row.split("%")[0].split()[-1]) for name, row in rows.items() if name not in pending]
    assert 99.0 <= sum(shares) <= 101.0, "the rows that can be answered still add up"
    body = "\n".join("".join(piece for piece, _ in line) for line in page.lines(100))
    assert "provider" in body and "cannot be seen" in body, "and the page says which number came from where"


async def test_every_panel_shows_its_list_and_the_arrows_move_it():
    """A panel's keys are only felt if its list has rows on screen to move through.

    The failure this catches is a selection that moves while the list has no
    height: the marker is somewhere, nothing on screen changes, and the panel
    reads as one where Up and Down do nothing at all. Every picker the shell
    builds is checked.
    """

    def marked(harness) -> list[str]:
        return [line.strip() for line in harness.render().text.splitlines() if "\u25b8" in line]

    for command in ("/model",):
        app = build_app()
        harness = _harness(app)
        harness.render()
        harness.write(command)
        harness.press("enter")
        await asyncio.wait_for(app.task, 2.0)

        page = _presented_page(app)
        before = marked(harness)
        assert page.list.rect.height > 0, f"{command}: the list was given no rows"
        assert before, f"{command}: nothing on screen carries the selection"

        harness.press("down")
        assert marked(harness) != before, f"{command}: Down moved nothing on screen"
        harness.press("escape")


async def test_a_report_uses_the_providers_count_for_a_request_it_answered():
    """`/context`'s title is what the provider billed for; the rows stay measured."""
    app = build_app()
    session_id = app.agent.session_id
    # The same 1,000,000-token window the entry that reported this count declares:
    # a count that reached the window would be refused as another request's.
    app.agent.runtime.active_model = replace(app.agent.runtime.active_model, context_window=1_000_000)
    app.agent.runtime.usage.seed(session_id, UsageSnapshot(input_tokens=598_606, context_tokens=599_165))
    request = ModelRequest(
        messages=[SystemMessage(content="You are ZettCode. " * 40), UserMessage(content="hi")],
        tools=(ToolDefinition(name="read_file", description="read a file", parameters={"type": "object"}),),
    )
    await app.agent.runtime.context.before_model(
        AgentRunContext(AgentRunConfig(session_id=session_id), AgentState(), {}), request
    )

    report = await app.agent.context_report()

    assert report.from_provider is True
    assert report.used == 599_165, "the total is the provider's count of this very request"
    assert report.measured < report.used, "while the shares are the tokenizer's"


async def test_another_sessions_counters_never_paint_this_status_line():
    """A subagent works in a session of its own; its totals are not this one's.

    The usage event says which session it belongs to, and a handler that dropped
    that would put another conversation's context size on this status line — a
    child that read a large tree reports a request this shell never sent.
    """
    app = build_app()
    app._usage = UsageSnapshot(input_tokens=1_000, context_tokens=4_000, requests=1)
    theirs = AgentEvent(
        type=AgentEventType.CUSTOM,
        session_id="a-child-session",
        name=USAGE_EVENT_NAME,
        payload=UsageSnapshot(input_tokens=5_000_000, context_tokens=1_200_000, requests=9).to_payload(),
    )

    await app.projector.dispatch(theirs)

    assert app._usage.requests == 1 and app._usage.context_tokens == 4_000
    assert app._measure_task is None, "and nothing is re-measured for it either"


async def test_a_billed_size_at_or_past_the_window_is_not_this_requests_size():
    """A request cannot be larger than the window it is measured against.

    A figure that reaches it describes something else — another call, or a
    provider counting to a rule of its own — and reporting it as a share pins the
    status line at a hundred: 1,050,000 against the 128,000 the entry declares is
    exactly how `ctx 100%` appears next to a `/context` panel saying 24%.
    """
    app = build_app()
    session_id = app.agent.session_id
    window = app.agent.active_model.context_window
    app.agent.runtime.usage.seed(
        session_id, UsageSnapshot(input_tokens=window + 50_000, context_tokens=window + 50_000)
    )
    await app.agent.runtime.context.before_model(
        AgentRunContext(AgentRunConfig(session_id=session_id), AgentState(), {}),
        ModelRequest(messages=[UserMessage(content="hi")], tools=()),
    )

    report = await app.agent.context_report()

    assert report.from_provider is False, "the count is refused, not reported"
    assert report.used == report.measured < window, "so both figures are the measured request"

    await app.projector.dispatch(
        AgentEvent(
            type=AgentEventType.CUSTOM,
            session_id=session_id,
            name=USAGE_EVENT_NAME,
            payload=UsageSnapshot(
                input_tokens=window + 50_000, context_tokens=window + 50_000, requests=1
            ).to_payload(),
        )
    )
    assert app._measure_task is not None, "the status line asks for a measurement instead"
    await app._measure_task
    assert app._usage.context_tokens == report.used


async def test_a_restored_session_takes_the_count_of_the_call_that_was_made():
    """The stored usage counts a real request; a rebuilt list counts messages the
    live request no longer carries.

    On this machine's own session the rebuilt list measured 1.65 M tokens against
    a provider that billed 326 k for the same conversation, so the stored count is
    the total and the measurement only supplies the shares. `ContextReport` says
    which is which, and only a count that reaches the window is refused.
    """
    app = build_app()
    # The window the entry that made this call declares.
    app.agent.runtime.active_model = replace(app.agent.runtime.active_model, context_window=1_000_000)
    session_id = app.agent.session_id
    app.agent.runtime.usage.seed(session_id, UsageSnapshot(input_tokens=326_277, context_tokens=326_277))
    app.agent.runtime.context.remember(
        session_id,
        (SystemMessage(content="instructions " * 40), UserMessage(content="an earlier question " * 40)),
    )

    report = await app.agent.context_report()

    assert report.from_provider is True, "the store holds a provider's count of a real request"
    assert report.used == 326_277
    assert report.measured != report.used, "and the rebuilt list is measured separately"
    assert report.share(sum(share.tokens for share in report.shares)) == pytest.approx(100.0)


async def test_a_restore_from_a_worker_thread_schedules_nothing(tmp_path):
    """`--resume` reaches this from a thread with no loop, and it must not raise.

    The command line builds the application on a worker thread to keep the first
    frame moving. Reaching for a loop there — as a deferred measurement once did —
    raises before the interface exists and leaves `--resume` broken entirely; the
    figure a restore publishes is the provider's stored one, which needs no loop.
    """
    app = build_app()
    store = SessionStore(tmp_path / "sessions")
    app.agent.runtime.persistence.store = store
    await store.append("session-0011", "r1", UserMessage(content="an earlier question " * 10))

    await asyncio.to_thread(app.restore_session, "session-0011")

    assert app.agent.session_id == "session-0011"
    assert app._measure_task is None, "nothing is scheduled from a thread that has no loop"


async def test_restoring_a_session_keeps_the_size_the_provider_billed(tmp_path):
    """A rebuilt list is not the request, so the stored count stays the total.

    Locally counting the messages a restore put together came to 1.65 M tokens on
    this machine's own session, against a provider that billed 326 k for it: the
    rebuilt list still holds messages the live request no longer carries. The
    stored count belongs to a real request, so the status line and the panel's
    title show it — the same number — and no measurement replaces it.
    """
    app = build_app()
    # The window the entry that made this call declares. The fake's own 128,000
    # would put the stored count past it, and a count past the window is refused.
    app.agent.runtime.active_model = replace(app.agent.runtime.active_model, context_window=1_000_000)
    store = SessionStore(tmp_path / "sessions")
    app.agent.runtime.persistence.store = store
    await store.append("session-0009", "r1", UserMessage(content="an earlier question " * 10))
    await store.append(
        "session-0009",
        "r1",
        AssistantMessage(content="an answer"),
        usage=ModelUsage(input_tokens=326_277, output_tokens=20, cache_read_tokens=320_000),
    )

    app.restore_session("session-0009")
    report = await app.agent.context_report()

    assert app._measure_task is None, "a restore measures nothing"
    assert report.from_provider is True
    assert report.used == app.agent.usage.context_tokens == 326_277, "the call the session really made"
    assert context_text(app._usage, app.agent.active_model.context_window), "the status line still reports"


async def test_the_context_command_reports_what_the_request_carries():
    app = build_app()
    harness = _harness(app)

    harness.write("/context")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    # Nothing has been assembled yet, so the command says so instead of showing a page of zeroes.
    assert app.app.screens.top.name != app_module.PAGE_SCREEN
    assert any("No request yet" in entry.text for entry in app.transcript.entries)

    request = ModelRequest(
        messages=(
            SystemMessage(content="You are ZettCode, a focused coding agent. " * 20),
            SystemMessage(content="# Filesystem environment"),
            UserMessage(content="add a --json flag"),
        ),
        tools=(ToolDefinition(name="read_file", description="read a file", parameters={"type": "object"}),),
    )
    await app.agent.runtime.context.before_model(_run_context(), request)

    harness.write("/context")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, ContextPage))
    rows = _context_rows(page)
    assert list(rows) == ["System prompt", "Environment notes", "Tool schemas", "User messages"]
    text = harness.render().text
    assert "Context" in text and "tokens" in text
    # The title carries the window; the rows carry shares of the context.
    assert page.title.startswith("Context  ") and page.title.endswith(" / 128,000 tokens")
    # Under it, the file this session is stored in: the reader's way from the
    # numbers to the conversation on disk.
    assert str(page.path).endswith(STORE_FILE)
    # The tail comes from the fake's own store, and the page keeps a path's end, so
    # this assertion holds wherever the platform puts its path separators.
    assert str(Path("workspace") / "session-0001" / STORE_FILE) in text
    # The window share is not repeated in the title; the rows carry the context shares,
    # which add up to the whole of what the next request would send.
    assert "%" not in page.title
    shares = [float(row.split("%")[0].split()[-1]) for row in rows.values()]
    assert 99.0 <= sum(shares) <= 101.0
    # The gauge says where a request is compacted, because that is what it is read against.
    assert "compacts at" in text
    # The fake runtime never loads tiktoken, so the page has to admit the estimate, and only that.
    body = "\n".join("".join(piece for piece, _ in line) for line in page.lines(100))
    assert "estimates" in body and "chars/token" not in body


async def test_resuming_a_session_makes_it_measurable_before_the_next_reply(tmp_path):
    """`/context` answers for a restored session, not just one that ran here.

    Two of its rows cannot be answered yet: the environment notes an extension
    appends and the tool schemas the runtime offers only exist inside an assembled
    request. They are shown as pending in the list — one row each, in source
    order — rather than left out, and they stay in the list on a narrow page.
    """
    store = SessionStore(tmp_path)
    await store.append("previous", "req", UserMessage(content="an earlier question"))
    await store.append("previous", "req", AssistantMessage(content="an earlier answer"))
    app = build_app()
    app.agent.runtime.persistence.store = store
    harness = _harness(app)

    harness.write("/resume previous")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    harness.write("/context")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, ContextPage))
    rows = _context_rows(page)
    assert list(rows) == [
        "System prompt",
        "Environment notes",
        "Tool schemas",
        "User messages",
        "Assistant messages",
    ]
    pending = {name: row for name, row in rows.items() if "pending" in row}
    assert list(pending) == ["Environment notes", "Tool schemas"]
    assert all("\u2014" in row for row in pending.values()), "an unknown share says so"

    # On a page as narrow as a small terminal, the rows still carry the answer.
    narrow = _context_rows(page, width=40)
    assert "pending" in narrow["Environment notes"] and "pending" in narrow["Tool schemas"]


async def test_the_model_picker_right_aligns_its_row_numbers():
    """Ten models must not start their names one column later than nine do.

    The session picker pads its numbers to the widest; the model picker counted up
    from one without a column of its own, so the tenth row stepped out of line.
    """
    app = build_app()
    models = tuple(
        replace(
            app.agent.active_model,
            model=f"model-{index}",
            display_model=f"Model {index}",
        )
        for index in range(1, 13)
    )
    app.agent.runtime.config = replace(app.agent.runtime.config, models=models)
    app.agent.runtime.active_model = models[0]
    harness = _harness(app)

    harness.write("/model")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    page = _presented_page(app)
    labels = [item.label for item in page.list.items]
    assert labels[0].startswith(" 1. Model 1"), labels[0]
    assert labels[9].startswith("10. Model 10"), labels[9]
    assert len({label.index(".") for label in labels}) == 1, "every number ends in the same column"


def test_switching_effort_animates_the_header_while_the_gauge_runs(monkeypatch):
    """The one thing a reader just changed gets the motion, and gives it back.

    The header's right side is the plugins' for as long as the gauge runs, and the
    animation registers one frame-loop token that it releases when its time is up —
    a token left behind would keep the shell painting at the frame rate for nothing.
    Progress is a fraction of elapsed time, so a slow terminal drops frames rather
    than stretching the animation, and how long it lasts is `EFFORT_SECONDS`.
    """
    app = build_app()
    harness = _harness(app)
    harness.render()
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])

    app.change_effort("xhigh")

    assert app._effort_animation is not None
    assert "effort" in app.app.scheduler.animations, "the frame loop is kept awake for it"

    clock[0] += EFFORT_SECONDS * 0.4
    middle = app._header_right().text
    assert middle.count("\u2501") + middle.count("\u2578") >= 1, middle
    assert middle.strip().endswith("xhigh"), "the word is beside it"
    assert app._effort_animation is not None, "well inside its time, it is still running"

    clock[0] += EFFORT_SECONDS
    app.settle_effort_animation()

    assert app._effort_animation is None
    assert "effort" not in app.app.scheduler.animations, "and the token is released"
    assert app._header_right().text.strip().endswith("xhigh"), "the header is the plugins' again"
    assert "\u2501" not in app._header_right().text, "with no gauge left in it"
    assert harness.render().text.strip() != "", "and the frame still paints"


def test_the_effort_gauge_is_painted_in_a_ramp_that_follows_the_theme(monkeypatch):
    """Colour is a position on the scale, taken from the theme and blended per cell.

    A fixed hue would be wrong on half the palettes, and a stepped one would look
    like a progress bar. The cheap end is the theme's accent, the dear end its error
    colour, and every cell between is a blend — so a light palette gets the darker
    ends of the same story and `/theme` changes the gauge with everything else.
    """
    app = build_app()
    harness = _harness(app)
    harness.render()
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.change_effort("medium")
    clock[0] += 2.0
    app.settle_effort_animation()
    app.change_effort("xhigh")
    clock[0] += EFFORT_SECONDS * 0.5

    colours = [span.style.foreground for span in app._header_right().spans if span.text in ("\u2501", "\u2578")]

    assert len(set(colours)) >= len(colours) // 2, "a ramp, not two or three stops"
    assert app._heat(0.0) == app.app.theme.accent
    assert app._heat(1.0) == app.app.theme.error
    assert app._heat(0.5) not in (app.app.theme.accent, app.app.theme.error)


def test_the_effort_gauge_carries_a_travelling_glow(monkeypatch):
    """A soft highlight moves over the gauge; a gauge that only filled would be a bar.

    It costs one repaint of one row, because the header is a line of spans and the
    glow is a different blend on each of them.
    """
    app = build_app()
    harness = _harness(app)
    harness.render()
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.change_effort("off")
    clock[0] += EFFORT_SECONDS * 2
    app.settle_effort_animation()
    started = clock[0]
    app.change_effort("xhigh")

    def brightest(fraction: float) -> int:
        """Return the index of the span the glow is on at one moment of the animation."""
        clock[0] = started + EFFORT_SECONDS * fraction
        spans = [span for span in app._header_right().spans if span.text in ("\u2501", "\u2578")]
        return max(
            range(len(spans)),
            key=lambda index: sum(int(spans[index].style.foreground[1:], 16) >> shift & 255 for shift in (0, 8, 16)),
        )

    first, later = brightest(0.2), brightest(0.5)

    assert later > first, "the glow moves toward the dear end"


def test_reduced_motion_asks_for_no_gauge(monkeypatch):
    """Reduced motion is a request for no decorative movement, and it is honoured.

    The level still changes and the transcript still records it: what the reader
    asked for is that nothing moves, not that nothing happens. The flag is read
    from the running app, which is the snapshot every animation in the tree reads.
    """
    app = build_app()
    app.app.reduced_motion = True
    monkeypatch.setattr(app_module, "monotonic", lambda: 1_000.0)

    app.change_effort("ultra")

    assert app._effort_animation is None
    assert "effort" not in app.app.scheduler.animations, "no token, so no frames for it"
    assert "ultra" in app._header_right().text, "the level still changes"


def test_reduced_motion_ends_a_running_gauge_and_releases_its_token(monkeypatch):
    """A switch under reduced motion clears an animation that was already running."""
    app = build_app()
    harness = _harness(app)
    harness.render()
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.change_effort("xhigh")
    assert app._effort_animation is not None and "effort" in app.app.scheduler.animations

    app.app.reduced_motion = True
    app.change_effort("high")

    assert app._effort_animation is None
    assert "effort" not in app.app.scheduler.animations, "no token is left holding the frame loop"
    assert app._header_right().text.strip() == "gpt-5-mini \u00b7 high"


async def test_a_running_request_and_an_effort_switch_animate_together(monkeypatch):
    """A switch mid-request plays beside the waiting row, and the tick loop settles it.

    The waiting row and the header's gauge hold separate frame-loop tokens and
    are painted in the same frame, so the reader sees the change they just made
    while the answer is still coming. The real tick path settles the gauge while
    the request stays busy, leaving the waiting row's token alone.
    """
    app = build_app(block=True)
    harness = _harness(app)
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.transcript.clock = lambda: clock[0]
    harness.render()
    harness.write("a question")
    harness.press("enter")
    await asyncio.sleep(0)
    assert app.busy is True
    before_frame = app.transcript.frame

    app.change_effort("high")

    assert app._effort_animation is not None
    assert {"activity", "effort"} <= set(app.app.scheduler.animations)

    clock[0] += EFFORT_SECONDS * 0.4
    frame = harness.render().text
    assert "Processing" in frame, "the waiting row is still painted"
    assert "\u2501" in frame or "\u2578" in frame, "and the gauge is painted in the same frame"
    assert app.transcript.frame != before_frame, "the waiting row advanced through the tick loop"

    clock[0] += EFFORT_SECONDS
    after = harness.render().text
    assert app.busy is True, "the turn is still running"
    assert app._effort_animation is None
    assert "effort" not in app.app.scheduler.animations
    assert "activity" in app.app.scheduler.animations, "the waiting row's animation is untouched"
    assert "Processing" in after, "the waiting row keeps painting"
    assert "\u2501" not in app._header_right().text, "and the header is at rest"

    app.task.cancel()
    await app.task


async def test_a_request_started_mid_effort_animation_keeps_both_moving(monkeypatch):
    """Starting a turn while the gauge runs registers activity without stealing effort."""
    app = build_app(block=True)
    harness = _harness(app)
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.transcript.clock = lambda: clock[0]
    harness.render()

    app.change_effort("high")
    assert app._effort_animation is not None and "effort" in app.app.scheduler.animations

    harness.write("a question")
    harness.press("enter")
    await asyncio.sleep(0)

    assert app.busy is True
    assert {"activity", "effort"} <= set(app.app.scheduler.animations)
    before_frame = app.transcript.frame
    clock[0] += EFFORT_SECONDS * 0.4
    frame = harness.render().text
    assert "Processing" in frame and ("\u2501" in frame or "\u2578" in frame)
    assert app.transcript.frame != before_frame

    clock[0] += EFFORT_SECONDS
    harness.render()
    assert app._effort_animation is None
    assert "effort" not in app.app.scheduler.animations
    assert "activity" in app.app.scheduler.animations

    app.task.cancel()
    await app.task


async def test_a_request_ending_keeps_a_running_effort_animation_until_it_settles(monkeypatch):
    """A turn ending takes its own token; the header's gauge finishes on its timer."""
    app = build_app(block=True)
    harness = _harness(app)
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.transcript.clock = lambda: clock[0]
    harness.render()
    harness.write("a question")
    harness.press("enter")
    await asyncio.sleep(0)
    app.change_effort("high")
    assert {"activity", "effort"} <= set(app.app.scheduler.animations)

    await _stop(app)

    assert app.busy is False
    assert app._effort_animation is not None
    assert "activity" not in app.app.scheduler.animations
    assert "effort" in app.app.scheduler.animations, "the gauge finishes on its own clock"

    clock[0] += EFFORT_SECONDS
    harness.render()

    assert app._effort_animation is None
    assert "effort" not in app.app.scheduler.animations
    assert "\u2501" not in app._header_right().text


async def test_ultra_breathe_waits_for_the_show_and_the_request_to_end(monkeypatch):
    """The resting ultra shimmer starts only after busy is false and the switch has settled."""
    from zettcode.app.ui.widgets import bottom_panel
    from zettcode.tui import FocusEvent, ListItem, ListPage, Padding, Screen, Slot, Text, VBox

    app = build_app(block=True)
    harness = _harness(app)
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.app.clock = lambda: clock[0]
    app.transcript.clock = lambda: clock[0]
    harness.render()
    harness.write("a question")
    harness.press("enter")
    await asyncio.sleep(0)

    app.change_effort("ultra")
    assert app._effort_animation is not None
    assert app.root._breathe_token not in app.app.scheduler.animations, "the show already holds the motion"

    await _stop(app)
    assert app.busy is False
    assert app._effort_animation is not None
    assert app.root._breathe_token not in app.app.scheduler.animations, (
        "and it does not breathe while the show is still running"
    )

    model = app.model
    assert model is not None
    lead = display_width(model.name) + len(f" {SEPARATOR} ")
    reach = max(app.app.width, shimmer_width(lead, len(app.client.efforts), "ultra"))
    clock[0] += shimmer_seconds("ultra", reach)
    harness.render()

    assert app._effort_animation is None
    assert app.root._breathe_token in app.app.scheduler.animations, "once both are over, the resting label breathes"
    assert app.root.on_tick() is True, "and asks the loop to paint its next frame"

    # The frame budget is driven by the tick hook itself: no manual sync and no paint is involved.
    app.app.dispatch(FocusEvent(focused=False))
    app.app.tick()
    assert app.root._breathe_token not in app.app.scheduler.animations, "an unfocused window stops the breath"
    app.app.dispatch(FocusEvent(focused=True))
    app.app.tick()
    assert app.root._breathe_token in app.app.scheduler.animations, "and refocusing restores it"
    harness.render()

    app.app.push_screen(Screen(Text("covering"), name="page", modal=True))
    harness.render()
    assert app.root._breathe_token not in app.app.scheduler.animations, "a page covering the header stops the breath"
    app.app.pop_screen()
    harness.render()
    assert app.root._breathe_token in app.app.scheduler.animations

    app.app.push_screen(Screen(ListPage([ListItem("row", "Row")], title="List"), name="page", modal=True))
    harness.render()
    assert app.root._breathe_token not in app.app.scheduler.animations, "a full-screen list page covers the header too"
    app.app.pop_screen()
    harness.render()
    assert app.root._breathe_token in app.app.scheduler.animations

    app.app.push_screen(Screen(bottom_panel(Text("bottom"), rows=3), name="page", modal=True))
    harness.render()
    assert app.root._breathe_token in app.app.scheduler.animations, "a bottom panel leaves the header in view"
    app.app.pop_screen()
    harness.render()
    assert app.root._breathe_token in app.app.scheduler.animations

    app.app.push_screen(Screen(VBox([Slot(Padding(Text("content"), 4), flex=1)]), name="page", modal=True))
    harness.render()
    assert app.root._breathe_token in app.app.scheduler.animations, (
        "a transparent container with inset content leaves the header in view"
    )
    app.app.pop_screen()
    harness.render()
    assert app.root._breathe_token in app.app.scheduler.animations
    app.root.on_unmount()


async def test_the_effort_command_sets_the_level_the_next_request_carries(monkeypatch):
    app = build_app()
    harness = _harness(app)
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])

    harness.write("/effort XHIGH")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.effort == "xhigh"
    assert app._effort_animation is not None, "the typed command plays the gauge too"
    header = app._header_right().text
    assert header.count("\u2501") + header.count("\u2578") >= 1, header
    assert header.strip().endswith("xhigh"), "the header carries it"
    clock[0] += EFFORT_SECONDS
    app.settle_effort_animation()
    assert app._effort_animation is None and "effort" not in app.app.scheduler.animations
    assert app._header_right().text.strip() == "gpt-5-mini \u00b7 xhigh"

    harness.write("go")
    harness.press("enter")
    await asyncio.sleep(0.05)
    assert app.agent.runtime.client.efforts[-1] is ReasoningEffort.XHIGH

    harness.write("/effort faster")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert any("Unknown reasoning effort: faster" in getattr(entry, "text", "") for entry in app.transcript.entries)
    assert app.agent.effort == "xhigh"  # a refused level leaves the current one alone


async def test_the_top_effort_levels_are_offered_and_sent(monkeypatch):
    """The runtime's ladder ends at max and ultra; both must reach the request."""
    app = build_app()
    harness = _harness(app)
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])

    harness.write("/effort ULTRA")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.effort == "ultra"
    assert app._effort_animation is not None, "the typed command plays the show too"
    header = app._header_right().text
    assert "\u2500" in header or "\u2501" in header, header
    assert header.strip().endswith("ultra")
    model = app.model
    assert model is not None
    lead = display_width(model.name) + len(f" {SEPARATOR} ")
    reach = max(app.app.width, shimmer_width(lead, len(app.client.efforts), "ultra"))
    clock[0] += shimmer_seconds("ultra", reach)
    app.settle_effort_animation()
    assert app._effort_animation is None and "effort" not in app.app.scheduler.animations
    assert app._header_right().text.strip() == "gpt-5-mini \u00b7 ultra"

    harness.write("go")
    harness.press("enter")
    await asyncio.sleep(0.05)
    assert app.agent.runtime.client.efforts[-1] is ReasoningEffort.ULTRA


def test_the_effort_picker_lists_every_level_the_runtime_knows():
    """A hand-written list would drift; the picker reads the runtime's own."""
    app = build_app()

    assert list(app.agent.efforts) == [level.value for level in ReasoningEffort]
    assert list(app.agent.efforts)[-2:] == ["max", "ultra"]


async def _type_command(app, harness, line: str) -> None:
    """Type one slash command, run it, and wait for it to finish."""
    harness.write(line)
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)


def _announcements(app) -> list[str]:
    return [entry.text for entry in app.transcript.entries if entry.kind == "announcement"]


async def test_the_permission_command_sets_a_level_and_says_so():
    """`/permission <name>` is the keyboard path to the same four levels as the picker."""
    app = build_app()
    harness = _harness(app)
    assert app.agent.permission is Permission.ASK, "a run starts by asking"

    await _type_command(app, harness, "/permission SAFE")

    assert app.agent.permission is Permission.SAFE
    assert _announcements(app) == ["Shell permission changed from ask to safe."]
    assert "safe" in harness.render().text.strip().splitlines()[-1], "the status line names it"

    # Naming the level already in force adds no second row.
    await _type_command(app, harness, "/permission safe")
    assert _announcements(app) == ["Shell permission changed from ask to safe."]


async def test_a_wrong_permission_name_lists_the_right_ones_and_changes_nothing():
    app = build_app()
    harness = _harness(app)
    await _type_command(app, harness, "/permission safe")

    await _type_command(app, harness, "/permission yolo")

    assert app.agent.permission is Permission.SAFE
    assert any(
        "Unknown permission: yolo. Try one of: deny, ask, safe, full" in getattr(entry, "text", "")
        for entry in app.transcript.entries
    )


async def test_the_harness_command_opens_the_panel_and_changes_nothing():
    app = build_app()
    harness = _harness(app)
    assert app.agent.harness is False, "off unless asked for"

    await _type_command(app, harness, "/harness")

    assert app.agent.harness is False, "the panel changes nothing"
    said = harness.render().text
    assert (
        "Harnesses" in said
        and "No workspace or library harnesses" in said
        and "\u25cb off" in said
        and "Esc close" in said
    )

    harness.press("escape")
    assert "Harnesses" not in harness.render().text


async def test_enter_straight_after_the_space_on_harness_stays_the_panel(tmp_path):
    """Both words say `needs_more`, so a menu Enter cannot run one: no turn is spent and nothing is switched."""
    app = build_app()
    harness = _harness(app)
    app.agent.runtime.config.harness_dir = tmp_path / "harness"

    await _type_command(app, harness, "/harness ")

    assert app.agent.harness is False, "no word ran"
    assert app.agent.runtime.client.messages == [], "no turn was started for a menu Enter"
    assert "Harnesses" in harness.render().text and "No workspace or library harnesses" in harness.render().text, (
        "the bare command is what it was: the panel"
    )


async def test_the_harness_command_asks_for_a_tool_when_gen_is_the_word(tmp_path):
    """`/harness gen` moves the switch and starts one ordinary turn; the reader sees the command, not the brief."""
    from zettcode.jit_harness.brief import GEN_BRIEF

    app = build_app([AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="built it")])
    harness = _harness(app)
    app.agent.runtime.config.harness_dir = tmp_path / "harness"

    await _type_command(app, harness, "/harness gen")

    assert app.agent.harness is True, "the turn mounts the harness's tools, so the switch went on first"
    shown = [entry.text for entry in app.transcript.entries if entry.kind == "user"]
    assert shown == ["/harness gen"], shown
    assert len(app.agent.runtime.client.messages) == 1, "exactly one turn was started"
    assert GEN_BRIEF.splitlines()[0] in repr(app.agent.runtime.client.messages[-1])
    assert "built it" in harness.render().text


async def test_the_harness_command_carries_the_description_the_reader_typed(tmp_path):
    """The rest of the line is the reader's requirement: the transcript shows the command, the model reads the
    collapsed command first, then the brief, then the description verbatim."""
    from zettcode.jit_harness.brief import GEN_BRIEF, GEN_FLOOR_LAST

    app = build_app([AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="built it")])
    harness = _harness(app)
    app.agent.runtime.config.harness_dir = tmp_path / "harness"
    asked = 'a tool that lists "TODO" markers, and do not touch src/'

    await _type_command(app, harness, f"/harness gen {asked}")

    shown = [entry.text for entry in app.transcript.entries if entry.kind == "user"]
    assert shown == [f"/harness gen {asked}"], shown
    (message,) = app.agent.runtime.client.messages
    content = message.content  # what the model reads, not the stored attributes
    assert content.startswith(f"/harness gen {asked}"), "the turn's head line is the command the reader typed"
    heading = content.index("What follows is what the person asking added")
    assert content.index(GEN_BRIEF.splitlines()[0]) < heading, "the brief, then the reader's words"
    assert content.rindex(asked) > heading, "verbatim, under that heading"
    assert content.endswith(GEN_FLOOR_LAST.strip()), "and the floor is the last thing said"


def test_the_harness_command_is_registered_by_the_part_only_where_the_shell_is(tmp_path):
    """The part owns the command, and registers it only where a terminal and the shell's link exist.

    The command asks the host for the shell when it runs, so a process with no terminal — the SDK, the server, a
    browser — must not register it at all, and neither must a terminal that has not attached the link yet.
    """
    from plugin_helpers import runtime_state
    from sdk_helpers import config_for
    from zettcode.engine.plugins.context import PluginContext
    from zettcode.jit_harness.plugin import Harness
    from zettcode.jit_harness_tui.command import HarnessCommand
    from zettcode.plugin_api.host import HOST_LINK, HostLink

    config = config_for(tmp_path)
    services = runtime_state(config)

    plain = PluginContext(config, services)
    Harness().activate(plain)
    assert plain.tui is None, "a process with no terminal holds no TUI command"
    assert [command.name for command in plain.commands.commands] == ["/harness"]

    screen_only = terminal_context(config, services)
    Harness().activate(screen_only)
    HarnessCommand().activate(screen_only)
    assert screen_only.tui is not None and screen_only.tui.registered_commands == ()

    with_shell = terminal_context(config, {**services, HOST_LINK: HostLink()})
    Harness().activate(with_shell)
    HarnessCommand().activate(with_shell)
    assert with_shell.tui is not None
    assert [command.name for command in with_shell.tui.registered_commands] == ["/harness"]


async def test_the_permission_command_offers_the_four_levels_with_the_current_one_marked():
    app = build_app()
    harness = _harness(app)
    await _type_command(app, harness, "/permission safe")

    await _type_command(app, harness, "/permission")

    assert app.app.screens.top.name == "main", "no panel: the menu is the choice"
    assert app.composer.text == "/permission "
    items = app.completions.items
    assert [item.value for item in items] == ["deny", "ask", "safe", "full"]
    assert [item.value for item in items if "(current)" in item.description] == ["safe"]
    text = harness.render().text
    assert "every command runs with your own access" in text, "each row says what happens to a command"
    assert app.completions.current.value == "safe", "the highlight starts on what is in force"

    harness.press("up")
    harness.press("up")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.permission is Permission.DENY
    assert app.app.screens.top.name == "main", "choosing closes the picker"
    assert _announcements(app)[-1] == "Shell permission changed from safe to deny."


async def test_the_status_line_names_every_level_but_the_default():
    app = build_app()
    harness = _harness(app)

    def status() -> str:
        return harness.render().text.strip().splitlines()[-1]

    assert all(word not in status() for word in ("deny", "safe", "full")), "ask is the unmarked default"
    for level in ("deny", "safe", "full"):
        app.agent.use_permission(level)
        app.app.invalidate()
        assert level in status(), level
    app.agent.use_permission("ask")
    app.app.invalidate()
    assert all(word not in status() for word in ("deny", "safe", "full"))


async def test_the_prompt_says_which_level_it_is_asking_at():
    app = build_app()
    harness = _harness(app)
    app.agent.use_permission("safe")

    await _show_request(app, _approval_event())

    assert "Permission: safe" in harness.render().text


async def test_the_prompts_s_row_moves_the_level_up_to_safe():
    """Its rows are the `/permission` ladder seen from one command."""
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event())
    harness.press("s")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-1", "decision": "execute", "remember": False}
    assert app.agent.permission is Permission.SAFE
    assert _announcements(app) == ["Shell permission changed from ask to safe."]
    assert app.app.screens.top.name == "main"


async def test_the_prompt_leaves_out_the_rung_it_is_already_standing_on():
    """At `safe` an `s` row would change nothing, and a row that does nothing misleads."""
    app = build_app()
    harness = _harness(app)
    app.agent.use_permission("safe")

    await _show_request(app, _approval_event())

    page = _approval_page(app)
    assert [option.key for option in page.options] == ["y", "p", "a", "escape"]
    harness.press("s")
    assert app.agent.runtime.client.agent.emitted == [], "the key does nothing at this level"
    harness.press("a")
    assert app.agent.permission is Permission.AUTO


@pytest.mark.parametrize(
    ("key", "level"),
    [("s", "safe"), ("a", "full")],
)
async def test_a_prompt_choice_lands_where_the_command_of_that_name_does(key: str, level: str):
    """The prompt and `/permission` are two doors to one setting.

    Whatever the prompt's row leaves behind — the level, the announcement, the
    status line — is exactly what typing the command would have left.
    """
    prompted = build_app()
    await _show_request(prompted, _approval_event())
    _harness(prompted).press(key)

    typed = build_app()
    await _type_command(typed, _harness(typed), f"/permission {level}")

    assert prompted.agent.permission is typed.agent.permission
    assert _announcements(prompted) == _announcements(typed)


async def test_a_permission_command_is_not_taken_while_a_request_runs():
    """The prompt's rows are the way to change it mid-request; a typed command waits."""
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("a question")
    harness.press("enter")
    await asyncio.sleep(0)
    assert app.busy is True

    harness.write("/permission auto")
    harness.press("enter")

    assert app.agent.permission is Permission.ASK
    app.task.cancel()
    await app.task


async def test_the_effort_panel_offers_max_and_ultra():
    app = build_app()
    harness = _harness(app)

    await _type_command(app, harness, "/effort")

    page = _effort_page(app)
    assert list(page.levels) == [level.value for level in ReasoningEffort]
    assert {"max", "ultra"} <= set(page.levels)


async def test_switching_effort_announces_it_in_the_conversation():
    app = build_app()
    harness = _harness(app)

    harness.write("/effort high")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert any(
        entry.kind == "announcement" and entry.text == "Reasoning effort changed from medium to high."
        for entry in app.transcript.entries
    )

    # Picking the level already in force adds no second row.
    harness.write("/effort HIGH")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert [entry.text for entry in app.transcript.entries if entry.kind == "announcement"] == [
        "Reasoning effort changed from medium to high."
    ]


def _effort_page(app) -> EffortPage:
    return next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, EffortPage))


async def test_the_theme_command_moves_to_a_menu_and_enter_applies_the_choice():
    app = build_app()
    harness = _harness(app)

    await _type_command(app, harness, "/theme")

    assert app.app.screens.top.name == "main"
    assert app.composer.text == "/theme "
    names = [item.value for item in app.completions.items]
    assert names[:2] == ["dark", "light"], "the two the terminal's own light or dark maps to come first"
    assert "nord" in names and "catppuccin-mocha" in names, "and the palettes that ship follow"
    assert [item.value for item in app.completions.items if "(current)" in item.description] == ["dark"]
    assert harness.render().text.count("green-leaning") == 2
    assert app.completions.current.value == "dark"

    harness.press("down")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.app.theme.name == "light" and app.app.theme.background == "#f7f8f5"
    assert app.app.screens.top.name == "main"
    assert app.app.focused_widget() is app.composer


async def test_switching_the_theme_repaints_every_view():
    """No view keeps a cached colour from the palette that was active before."""
    app = build_app()
    harness = _harness(app)
    app.transcript.notice("hello")
    app.transcript.begin_turn("a question")
    app.transcript.append_answer("## Title\n\nbody with `code`")

    harness.write("/theme light")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    while len(app.app.screens) > 1:
        app.app.pop_screen()  # the success toast is its own screen
    harness.render()

    canvas = Canvas(app.app.width, app.app.height)
    app.app.screens.top.widget.render(canvas)
    painted = {
        colour
        for row in canvas.cells
        for cell in row
        for colour in (cell.style.foreground, cell.style.background)
        if colour is not None
    }

    assert app.app.theme.name == "light" and app.app.theme.background == "#f7f8f5"
    assert not painted & (_palette(DARK) - _palette(LIGHT))


async def test_the_page_is_left_to_the_terminal_and_only_surfaces_are_painted():
    """A palette that names no page colour must not paint one.

    Mixing the two is what leaves patches: a filled page with foreground-only
    glyphs on top shows the terminal through them. Both built-in palettes leave
    the page to the terminal, so the only backgrounds on screen are the surfaces
    the shell means to raise; a palette that does name a page fills everything.
    """
    app = build_app()
    harness = _harness(app)
    app.transcript.begin_turn("a question")
    app.transcript.start_thinking()
    app.transcript.append_thinking("looking around")
    app.transcript.complete_thinking()
    app.transcript.append_answer("## Title\n\nprose with `code`")
    app.transcript.notice("Processed 1.0s")
    harness.render()

    for theme in (DARK, LIGHT):
        app.app.theme = theme
        harness.render()
        canvas = app.app.render()
        backgrounds = {cell.style.background for row in canvas.cells for cell in row}

        assert theme.background is None
        assert backgrounds == {None, theme.surface_alt, theme.surface}

        # A theme file may name a page, and then it is painted everywhere.
        app.app.theme = replace(theme, background="#123456")
        harness.render()
        painted = {cell.style.background for row in app.app.render().cells for cell in row}

        assert painted == {"#123456", theme.surface_alt, theme.surface}


async def test_app_slash_commands_change_theme_sessions_and_exit():
    app = build_app()
    harness = _harness(app)

    harness.write("/theme light")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.app.theme.name == "light" and app.app.theme.background == "#f7f8f5"

    harness.write("/new")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.session_id == "session-0002"

    harness.write("/help")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert any(entry.kind == "message" and "/resume" in entry.text for entry in app.transcript.entries)

    harness.press("ctrl_d")
    assert app.app.running is False


async def test_new_session_clears_the_previous_visible_conversation():
    app = build_app()
    app.transcript.user_message("previous conversation")
    harness = _harness(app)

    harness.write("/new")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == "session-0002"
    assert "previous conversation" not in "\n".join(_rendered(app.transcript, 60))
    assert any(entry.kind == "welcome" for entry in app.transcript.entries)


async def test_model_command_lists_and_switches_models_for_the_next_request():
    app = build_app()
    harness = _harness(app)
    harness.render()

    harness.write("/model")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.app.screens.top.name == "page"
    assert "Select Model · using ZettCode harness" in harness.render().text
    assert "GPT-4o" in harness.render().text
    harness.press("down")
    harness.press("enter")
    assert app.agent.active_model.model == "gpt-4o"
    assert app._header_right().text == "GPT-4o \u00b7 medium  "
    assert app.app._layout_dirty is True
    rendered = harness.render().text
    assert "Model changed from gpt-5-mini to GPT-4o." in rendered
    assert "GPT-4o" in rendered

    harness.write("hello")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.runtime.client.models[-1] == "gpt-4o"


@pytest.mark.parametrize("fresh_at_launch", [False, True])
async def test_foreground_picker_binds_only_on_first_text_and_new_resets(monkeypatch, fresh_at_launch):
    from zettcode.app.ui.foreground import ForegroundChoice, foreground_choices
    from zettcode.harness import AssistantText, TurnEnd
    from zettcode.sdk.external_session import ForegroundSession

    choices = foreground_choices()
    assert [(choice.harness, choice.model) for choice in choices] == [
        ("claude-code", "sonnet"),
        ("claude-code", "opus"),
        ("claude-code", "haiku"),
    ]
    app = build_app(fresh_session=fresh_at_launch)
    # Unlike the legacy fake (whose one expected /new result is always 0002), every /new gets a new ID.
    native_ids = iter(("session-0002", "session-0003"))
    runtime = app.agent.runtime

    def new_session():
        session_id = next(native_ids)
        runtime.use_session(session_id)
        return session_id

    monkeypatch.setattr(runtime, "new_session", new_session)
    harness = _harness(app)
    original = app.model
    created = []
    prompts = []
    seen = asyncio.Event()
    release = asyncio.Event()

    class External:
        async def prompt(
            self, prompt, *, on_event, on_preview, on_approval=None, on_question=None, on_commands=None, **kwargs
        ):
            assert on_preview is not None
            prompts.append(prompt.text)
            on_event(AssistantText("external answer"))
            seen.set()
            await release.wait()
            return TurnEnd("external answer")

    def create(workspace, backend, model, *, workspace_write, collaboration_mode):
        assert (workspace_write, collaboration_mode) == (False, "default")
        created.append((workspace, backend, model))
        return External()

    monkeypatch.setattr(ForegroundSession, "create", create)

    async def command(line):
        assert app.submit(line)
        await asyncio.wait_for(app.task, 2)

    async def choose(model):
        await command("/model")
        page = _presented_page(app)
        index = next(i for i, item in enumerate(page.list.items) if getattr(item.value, "model", None) == model)
        page.list.select(index)
        harness.press("enter")

    if not fresh_at_launch:
        await command("/new")
    await choose("opus")
    assert not created
    assert app.model == original
    assert "opus (draft)" in app._header_right().text
    assert app.submit("/compact") is False
    assert app.submit("   ") is False
    assert not created
    assert app.submit("first")
    assert app.submit("duplicate") is False
    await asyncio.wait_for(seen.wait(), 2)
    assert any(entry.text == "external answer" for entry in app.transcript.entries)
    assert app.submit("/new") is False
    release.set()
    await asyncio.wait_for(app.task, 2)
    assert app.model == original
    assert not app.agent.runtime.client.models
    await command("/model GPT-4o")
    assert app.model == original
    await command("/model")
    current = ForegroundChoice("claude-code", "Claude Code", "opus", "Claude Opus (fallback alias)")
    assert [item.value for item in _presented_page(app).list.items] == list(choices)
    assert _presented_page(app).list.current.value == current
    harness.press("enter")
    assert app._foreground_choice == current

    await command("/model")
    app._select_foreground(ForegroundChoice("codex", "Codex", "gpt-5.4", "GPT-5.4"))
    assert app._foreground_choice == current
    assert "bound to Claude Code" in app._flash_text()
    await command("explain @media and @native")
    assert prompts == ["first", "explain @media and @native"]
    assert created == [(app.client.workspace, "claude-code", "opus")]
    await command("/new")
    await choose("haiku")
    await command("/model GPT-4o")
    assert app.model.name == "GPT-4o"
    await command("native now")
    assert app.agent.runtime.client.models == ["gpt-4o"]
    await command("/model")
    assert all(not isinstance(item.value, ForegroundChoice) for item in _presented_page(app).list.items)


async def test_cancelling_foreground_before_start_releases_busy_but_keeps_binding(monkeypatch):
    from zettcode.app.ui.foreground import ForegroundChoice
    from zettcode.sdk.external_session import ForegroundSession

    monkeypatch.setattr(
        app_module,
        "foreground_choices",
        lambda: (ForegroundChoice("claude-code", "Claude Code", "sonnet", "Claude Sonnet"),),
    )
    app = build_app(fresh_session=True)
    harness = _harness(app)

    def unexpected_create(*args):
        pytest.fail("a turn cancelled before startup must not create its journal")

    monkeypatch.setattr(ForegroundSession, "create", unexpected_create)
    assert app.submit("/model")
    await asyncio.wait_for(app.task, 2)
    page = _presented_page(app)
    page.list.select(len(page.list.items) - 1)
    harness.press("enter")
    assert app.submit("first")
    assert app.busy
    app.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await app.task
    assert not app.busy
    assert "sonnet (draft)" not in app._header_right().text
    assert app.submit("/model")
    await asyncio.wait_for(app.task, 2)
    assert len(_presented_page(app).list.items) == 1


def test_the_model_picker_says_where_a_model_came_from():
    from zettcode.app.ui.widgets.model_page import _subtitle

    file_model = ModelInfo("gpt-5-mini", "gpt-5-mini", 128_000, False, ("low",))
    plugin_model = ModelInfo("acme-large", "acme-large", 128_000, False, ("low",), provider="acme")

    assert _subtitle(file_model).startswith("file \u00b7")
    assert _subtitle(plugin_model).startswith("plugin acme \u00b7")


async def test_the_model_picker_names_the_api_of_every_entry():
    """A row says which protocol its entry speaks, which its name cannot tell you."""
    app = build_app()
    harness = _harness(app)
    claude = ModelConfig(model="claude-sonnet-4-5", display_model="Claude", token="test-token", anthropic=True)
    runtime = app.agent.runtime
    runtime.config.models = (runtime.config.models[0], claude)
    runtime.active_model = claude

    harness.write("/model")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    text = harness.render().text
    assert "file \u00b7 chat \u00b7 text" in text
    # The panel is 60 columns wide, so a long id clips its last segment; the API
    # comes before that one, which is where a reader comparing rows looks.
    assert "file \u00b7 anthropic \u00b7 text" in text


@pytest.mark.parametrize("height", [24, 32])
async def test_model_page_esc_restores_composer_without_selecting(height):
    app = build_app()
    app.app.resize(60, height)
    harness = _harness(app)

    harness.write("/model")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.app.screens.top.name == "page"
    page = _presented_page(app)
    assert app.app.focused_widget() is page.list
    # The panel sits at the bottom, so the conversation above it stays visible.
    text = harness.render().text
    assert page.rect.y > 0
    assert "ZettCode" in text
    if height == 32:
        assert "Type a task to get started." in text
    assert "Select Model" in text

    harness.press("down")
    harness.press("escape")
    assert app.app.screens.top.name == "main"
    assert app.app.focused_widget() is app.composer
    assert app.agent.active_model.model == "gpt-5-mini"
    assert "Ask ZettCode" in harness.render().text


async def test_a_command_can_compose_its_own_panel():
    app = build_app()
    harness = _harness(app)

    async def show(context: CommandContext) -> CommandResult:
        page = ListPage([ListItem("a", "alpha")], title="Panel", on_cancel=app.close_page)
        return CommandResult(widget=bottom_panel(page, rows=6))

    app.commands = (*app.commands, Command("/panel", "show a panel", "app", show))
    app.composer.completer = type(app.composer.completer)(app.commands)
    harness.write("/panel")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    page = _presented_page(app)
    harness.render()

    assert app.app.screens.top.name == "page"
    # The handler asked for six rows and a panel is not framed, so the page
    # fills them and the conversation above stays visible.
    assert page.rect.height == 6
    assert page.rect.bottom == app.app.height

    harness.press("escape")
    assert app.app.screens.top.name == "main"


async def test_ctrl_c_returns_from_the_model_page_without_cancelling_a_turn():
    app = build_app()
    harness = _harness(app)
    harness.write("/model")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    harness.press("ctrl_c")

    assert app.app.screens.top.name == "main"
    assert app.app.focused_widget() is app.composer
    assert app.agent.active_model.model == "gpt-5-mini"


async def test_model_can_still_be_selected_by_command_argument():
    app = build_app()
    harness = _harness(app)

    harness.write("/model GPT-4o")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.active_model.model == "gpt-4o"
    assert app.app.screens.top.name != "page"
    assert "Model changed from gpt-5-mini to GPT-4o." in harness.render().text


async def test_reselecting_the_current_model_adds_no_change_row():
    app = build_app()
    harness = _harness(app)

    harness.write("/model gpt-5-mini")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert not any(entry.kind == "announcement" for entry in app.transcript.entries)


def test_blank_row_replaces_the_rule_above_completions():
    app = build_app()
    harness = _harness(app)
    harness.write("/")
    harness.render()

    spacer = app._main_pane.slots[2].widget
    # The row belongs to the shell rather than to a rule: it is the line a copy
    # notice is written on, and blank the rest of the time.
    assert spacer.rect.height == 1
    assert app.completions.rect.y == spacer.rect.bottom
    assert harness.render().lines[spacer.rect.y].strip() == ""


async def test_model_page_scrolls_many_entries_and_selects_offscreen_one():
    app = build_app()
    app.agent.runtime.config.models = tuple(
        ModelConfig(model=f"model-{index}", token="test-token") for index in range(16)
    )
    app.agent.runtime.active_model = app.agent.runtime.config.models[0]
    harness = _harness(app)

    harness.write("/model")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _presented_page(app)
    harness.render()
    # The panel is 14 rows tall: 1 row is the live search bar, leaving 8 rows for the list.
    assert page.list.rect.height == 8
    for _ in range(12):
        harness.press("down")
    assert page.list.selected == 12
    harness.render()
    assert page.list.top > 0
    assert "model-12" in harness.render().text
    assert "model-0" not in harness.render().text
    harness.press("enter")
    assert app.agent.active_model.model == "model-12"
    assert app.app.screens.top.name != "page"


async def test_unknown_model_keeps_the_current_model():
    app = build_app()
    harness = _harness(app)

    harness.write("/model nonexistent")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.active_model.model == "gpt-5-mini"
    assert any("Unknown model" in entry.text for entry in app.transcript.entries)


async def _show_request(app, raw) -> None:
    """Do what a run does when the agent asks: translate the event, and hand the request to the shell's handler.

    The shell's panels open from the handlers a run is given, and the reader answers later with the event's own
    ``approve``, ``deny``, ``answer`` or ``decline``; this is that first step, without a model behind it.
    """
    from zettcode.sdk.events import ApprovalRequested
    from zettcode.sdk.translation import AgentBridge, translate

    (event,) = translate(raw, AgentBridge(app.agent))
    if isinstance(event, ApprovalRequested):
        app._approval_requested(event)
    else:
        app._ask_requested(event)


def _approval_event(
    command: str = "rm -rf build",
    *,
    call_id: str = "call-1",
    remember_supported: bool = True,
    work_dir: str | None = None,
) -> AgentEvent:
    """Build the CUSTOM event the shell approval extension emits for one command."""
    return AgentEvent(
        AgentEventType.CUSTOM,
        "session-0001",
        name=SHELL_APPROVAL_EVENT_NAME,
        # The call beside the payload is where the directory a command runs in comes from.
        tool_calls=[] if work_dir is None else [ToolCall(call_id, "bash", {"command": command, "work_dir": work_dir})],
        payload={
            "tool_call_id": call_id,
            "session_id": "session-0001",
            "command": command,
            "remember_supported": remember_supported,
        },
    )


async def test_app_asks_for_approval_in_a_bottom_panel():
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event())

    page = _approval_page(app)
    assert app.app.screens.top.name == "page"
    text = harness.render().text
    # The panel is anchored to the bottom edge of the screen.
    assert page.rect.bottom == app.app.height
    assert "Would you like to run the following command?" in text
    assert "Environment: local \u00b7 Permission: ask" in text
    assert "$ rm -rf build" in text
    assert "1. Yes, proceed (y)" in text
    assert "2. Yes, and don't ask again for this command (p)" in text
    assert "3. Yes, and stop asking; run commands sandboxed (s)" in text
    assert "4. Yes, and stop asking; full access, no sandbox (a)" in text
    assert "5. No, and say what to do differently (esc)" in text

    harness.press("enter")

    event, config = app.agent.runtime.client.agent.emitted[0]
    assert event.name == "shell_approval_response"
    assert event.payload == {"tool_call_id": "call-1", "decision": "execute", "remember": False}
    assert config.session_id == "session-0001"
    assert app.app.screens.top.name == "main"


async def test_the_approval_panel_says_which_directory_the_command_runs_in():
    """A command is not the same thing to approve from one directory as from another."""
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event("npm test -- --run", work_dir="clients/web"))

    text = harness.render().text
    assert "$ npm test -- --run" in text and "in clients/web" in text


async def test_the_approval_panel_says_nothing_about_a_directory_when_the_call_names_none():
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event("npm test"))

    text = harness.render().text
    assert "$ npm test" in text and "\n  in " not in text


async def test_always_allow_remembers_only_the_exact_command():
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event())
    harness.press("p")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-1", "decision": "execute", "remember": True}
    assert app.agent.runtime.auto_approved is False


async def test_the_approval_panel_answers_to_arrows_numbers_and_letter_keys():
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event())

    page = _approval_page(app)
    harness.press("down")
    assert page.choice is ApprovalChoice.ALWAYS
    harness.press("up")
    assert page.choice is ApprovalChoice.RUN
    harness.press("3")
    assert page.choice is ApprovalChoice.RUN_SAFE


@pytest.mark.parametrize("work_dir", [None, "clients/web"], ids=["no-directory", "with-directory"])
async def test_clicking_an_approval_option_answers_the_prompt(work_dir: str | None):
    """The directory line moves every option down one row, so the click has to land on the row it names."""
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event(work_dir=work_dir))
    page = _approval_page(app)
    rows = harness.render().text.splitlines()
    target = next(index for index, line in enumerate(rows) if "2. Yes, and don't ask again" in line)

    harness.click(page.rect.x + 6, target)

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-1", "decision": "execute", "remember": True}
    assert app.app.screens.top.name == "main"


async def test_auto_mode_approves_every_later_command():
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event())
    harness.press("a")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-1", "decision": "execute", "remember": False}
    assert app.agent.runtime.auto_approved is True
    assert app.agent.runtime.remembered_permission == "full", "the rung is the session's level too"
    assert any("permission changed from ask to full" in entry.text for entry in app.transcript.entries)
    assert "full" in harness.render().text.strip().splitlines()[-1]


async def test_the_approval_panel_hides_always_when_the_runtime_cannot_remember():
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event(remember_supported=False))

    text = harness.render().text
    assert "don't ask again for this command" not in text
    assert "2. Yes, and stop asking; run commands sandboxed (s)" in text
    assert "3. Yes, and stop asking; full access, no sandbox (a)" in text


async def test_escape_aborts_the_pending_command():
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _approval_event())
    harness.press("escape")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-1", "decision": "abort", "remember": False}
    assert app.app.screens.top.name == "main"


def _ask_event(
    question: str = "Which format?",
    *,
    options: tuple[str, ...] = ("Markdown", "Plain text"),
    allow_multiple: bool = False,
    call_id: str = "call-9",
) -> AgentEvent:
    """Build the CUSTOM event the ask_user extension emits for one question."""
    return AgentEvent(
        AgentEventType.CUSTOM,
        "session-0001",
        name=ASK_USER_EVENT_NAME,
        payload={
            "session_id": "session-0001",
            "tool_call_id": call_id,
            "question": question,
            "options": list(options),
            "allow_multiple": allow_multiple,
            "response_event": "ask_user_response",
        },
    )


def _ask_page(app: ZettCodeApp) -> AskUserPage:
    """Return the question panel on top of the stack."""
    return next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, AskUserPage))


async def test_a_question_from_the_model_opens_a_panel():
    app = build_app()
    harness = _harness(app)

    await _show_request(app, _ask_event())

    page = _ask_page(app)
    text = harness.render().text
    assert app.app.screens.top.name == "ask"
    # A panel, not a page: the conversation stays visible above the question.
    assert page.rect.bottom == app.app.height
    assert "Which format?" in text
    assert "1. Markdown" in text
    assert "2. Plain text" in text
    # The panel is as tall as its content, not a fixed slab.
    assert page.rect.height == page.preferred_height(page.rect.width)
    # The answer line has the focus, so typing lands in it.
    assert app.app.focused_widget() is page.answer


async def test_typing_an_answer_sends_it_to_the_suspended_call():
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _ask_event())

    harness.write("Markdown, but keep the tables")
    harness.press("enter")

    event, config = app.agent.runtime.client.agent.emitted[0]
    assert event.name == "ask_user_response"
    assert event.payload == {"tool_call_id": "call-9", "answer": "Markdown, but keep the tables"}
    assert config.session_id == "session-0001"
    assert app.app.screens.top.name == "main"


async def test_enter_on_a_row_sends_that_choice():
    """A single-choice question works like every other picker in the shell."""
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _ask_event())

    harness.press("down")
    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "Plain text"}
    assert app.app.screens.top.name == "main"


async def test_enter_on_a_row_sends_that_row_not_the_draft_beside_it():
    """The marker says what Enter acts on: a row sends the row, never the draft left in the line."""
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _ask_event())

    harness.write("something of my own")
    harness.press("down")  # moving to the choices leaves the text in place
    assert "something of my own" in harness.render().text
    assert _ask_page(app).selected == 1

    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "Plain text"}
    assert app.app.screens.top.name == "main"


async def test_several_choices_are_ticked_and_unticked():
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event(options=("Markdown", "Plain text"), allow_multiple=True))
    page = _ask_page(app)

    harness.press("enter")
    harness.press("down")
    harness.press("enter")

    assert page.chosen == ["Markdown", "Plain text"]
    text = harness.render().text
    assert "✓  1. Markdown" in text
    assert "✓  2. Plain text" in text
    assert "send (2 chosen)" in text
    # The answer line is there too: its text is added to the ticks.
    assert page.answer in page.children

    # Ticking it again takes it back out.
    harness.press("enter")

    assert page.chosen == ["Markdown"]
    assert "✓  2. Plain text" not in harness.render().text


async def test_typing_keeps_the_choices_on_screen_and_moves_the_marker_to_the_line():
    """Both kinds of question keep their rows: only the marker and the band move while writing."""
    for allow_multiple in (False, True):
        app = build_app()
        harness = _harness(app)
        app.app.resize(80, 22)
        await _show_request(app, _ask_event(options=("Markdown", "Plain text"), allow_multiple=allow_multiple))

        harness.write("my own words")
        frame = harness.render()
        text = frame.text
        page = _ask_page(app)

        # The rows stay put, and none of them wears the marker while the line writes.
        assert "1. Markdown" in text and "2. Plain text" in text
        rows = frame.lines[page._choices.rect.y : page._choices.rect.bottom]
        assert all("\u25b8" not in row for row in rows)
        assert "my own words" in text
        assert page.answer.prompt.startswith("\u25b8")
        assert frame.cursor is not None and page.answer.rect.contains(frame.cursor.x, frame.cursor.y)

        # Arrows give the marker back to the choices, with the text still in the line.
        harness.press("up")
        frame = harness.render()
        assert "\u25b8    1. Markdown" in frame.text
        assert "my own words" in frame.text
        assert page.answer.text == "my own words"

        # Typing again goes back to the draft, which is still there to go on writing.
        harness.write("!")
        assert page.answer.text == "my own words!"
        assert page._typing


async def test_tab_moves_between_the_choices_and_the_draft():
    """Tab and Shift-Tab are the explicit ways across, without changing the row the arrows are on."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event())
    page = _ask_page(app)

    harness.write("half done")
    harness.press("backtab")
    assert not page._typing
    assert page.answer.text == "half done"

    harness.press("down")  # the row moves; the draft does not
    assert page.selected == 1
    assert "half done" in harness.render().text

    harness.press("tab")
    assert page._typing
    assert page.answer.text == "half done"
    harness.write("!")
    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "half done!"}


async def test_a_shell_shortcut_does_not_take_the_marker_back_to_the_draft():
    """Ctrl-L redraws; it does not edit, so Enter still sends the marked row."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event())
    page = _ask_page(app)

    harness.write("a draft")
    harness.press("backtab")
    assert not page._typing

    for key in ("ctrl_l", "page_down", "f5"):
        harness.press(key)
        assert not page._typing, key

    # ESC q is Alt+Q, which the editor does not handle; it must not arm the draft.
    harness.press("q", alt=True)
    assert not page._typing

    # Alt+B is one of its legacy word motions, so that one does move the marker.
    harness.press("b", alt=True)
    assert page._typing
    harness.press("backtab")

    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "Markdown"}


async def test_editing_keys_take_the_marker_back_to_the_draft():
    """Backspace and a paste edit the line, so they put the marker there before the edit lands."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event())
    page = _ask_page(app)

    harness.write("half done")
    harness.press("backtab")
    assert not page._typing

    harness.press("backspace")
    assert page._typing
    assert page.answer.text == "half don"

    harness.press("backtab")
    harness.paste(" paste")
    assert page._typing
    assert page.answer.text == "half don paste"

    harness.press("enter")
    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "half don paste"}


async def test_a_multiple_choice_answer_is_its_ticks_and_the_typed_text():
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event(options=("Markdown", "Plain text"), allow_multiple=True))

    harness.press("enter")
    harness.write("and a note")
    harness.press("enter")  # typing, so this sends

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "Markdown, and a note"}


async def test_ticks_written_first_or_afterwards_make_the_same_answer():
    """The ticks lead the answer and the typed words follow, whatever the order."""
    for actions in (
        (("press", "enter"), ("press", "down"), ("press", "enter"), ("write", "and a note")),
        (("write", "and a note"), ("press", "up"), ("press", "enter"), ("press", "down"), ("press", "enter")),
    ):
        app = build_app()
        harness = _harness(app)
        app.app.resize(80, 22)
        await _show_request(app, _ask_event(options=("Markdown", "Plain text"), allow_multiple=True))
        for action, value in actions:
            harness.press(value) if action == "press" else harness.write(value)

        harness.press("down")  # back to the choices
        harness.press("down")  # past them, onto the send row
        harness.press("enter")

        event, _ = app.agent.runtime.client.agent.emitted[0]
        assert event.payload["answer"] == "Markdown, Plain text, and a note"


async def test_a_word_typed_that_is_already_ticked_is_not_repeated():
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event(options=("Markdown", "Plain text"), allow_multiple=True))

    harness.press("enter")
    harness.write("Markdown")
    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload["answer"] == "Markdown"


async def test_a_written_answer_leaves_no_row_marked():
    """The reader must be able to tell what the answer is: their words, not a row."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event(options=("Markdown", "Plain text")))

    harness.write("something of my own")
    text = harness.render().text

    assert "✓" not in text
    assert "something of my own" in text


async def test_a_multiple_choice_question_finishes_on_its_send_row():
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event(options=("Markdown", "Plain text"), allow_multiple=True))

    harness.press("enter")
    harness.press("down")
    harness.press("down")  # past the choices, onto "send"
    text = harness.render().text
    assert "\u27a4 send (1 chosen)" in text

    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "Markdown"}
    assert app.app.screens.top.name == "main"


async def test_a_long_option_label_does_not_hide_the_rows_after_it():
    """Each option is one row, cut rather than wrapped, so the window's rows are the drawn rows."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(40, 6)
    await _show_request(app, _ask_event("Pick:", options=("first option " * 14, "second option", "third option")))

    harness.press("down")
    text = harness.render().text

    assert "▸ ✓  2. second option" in text
    assert "3. third option" in text

    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "second option"}


async def test_an_option_label_is_one_row_even_if_it_carries_a_newline():
    """An option is a row: a newline in a label may not spend a row the window did not budget."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(40, 8)
    await _show_request(app, _ask_event("Pick:", options=("first\nsecond", "third")))

    text = harness.render().text

    assert "1. first second" in text
    assert "2. third" in text


async def test_the_send_row_is_drawn_even_when_the_keys_line_is_not():
    """Five blocks in four rows: the hint yields, because an undrawn send row cannot be chosen."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(40, 4)
    await _show_request(app, _ask_event("Pick:", options=("Markdown", "Plain text"), allow_multiple=True))

    harness.press("enter")  # tick the first row
    harness.press("down")
    harness.press("down")  # past the choices, onto send
    frame = harness.render()

    assert "▸ ➤ send (1 chosen)" in frame.text
    assert "up/down move" not in frame.text

    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "Markdown"}


async def test_a_scrolling_draft_keeps_the_band_on_the_visible_rows():
    """The prompt row scrolls away with a long draft; the band still says the line has the focus."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(40, 8)
    await _show_request(app, _ask_event())

    harness.write("draft " * 25)
    frame = harness.render()
    page = _ask_page(app)

    assert page.answer.rect.height > 1
    assert "\u25b8" not in frame.lines[page.answer.rect.y]
    for row in range(page.answer.rect.y, page.answer.rect.bottom):
        assert any(span.style.background == page.theme.selection for span in frame.styled[row]), row


async def test_the_keys_line_names_the_key_that_actually_moves_the_focus():
    """Tab reaches the line, Shift-Tab the choices, and a single-choice row says Enter sends."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event())

    harness.write("x")
    assert "shift-tab for choices" in harness.render().text
    harness.press("backtab")
    assert "type or tab to edit" in harness.render().text


async def test_the_keys_line_follows_a_multiple_choice_from_ticks_to_send():
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 22)
    await _show_request(app, _ask_event(options=("Markdown", "Plain text"), allow_multiple=True))

    harness.write("x")
    typing = harness.render().text
    assert "shift-tab for choices" in typing
    assert "ticks + yours" in typing

    harness.press("backtab")
    assert "enter ticks" in harness.render().text

    harness.press("down")
    harness.press("down")  # onto send
    assert "enter sends" in harness.render().text
    assert "up/down moves" in harness.render().text


async def test_a_long_option_list_windows_around_the_highlight():
    """The model may offer twenty options; the panel can only show a few."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(80, 20)
    await _show_request(app, _ask_event("Pick:", options=tuple(f"choice {n}" for n in range(1, 10))))

    for _ in range(7):
        harness.press("down")
    text = harness.render().text

    assert "▸ ✓  8. choice 8" in text
    assert "… 2 above" in text
    assert "… 1 below" not in text  # the window has room for the last row as well
    assert "1. choice 1" not in text


async def test_a_short_panel_windows_the_choices_around_the_marked_row():
    """A long question in a short terminal used to clip the row Enter would send."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(40, 10)
    question = "这是一个很长很长的问题，需要说明我们应该采用哪一种输出格式，特别长特别长，长到一行放不下。"
    options = tuple(f"Option{n}" for n in range(1, 8))
    await _show_request(app, _ask_event(question, options=options))
    page = _ask_page(app)

    for _ in range(6):
        harness.press("down")
    assert page.selected == 6
    frame = harness.render()
    # The panel gave the choices fewer rows than the window would like, and the
    # row the marker is on is one of the rows it kept.
    assert page._option_view is not None and page._option_view < 8
    assert "▸ ✓  7. Option7" in frame.text

    # Typing keeps the rows on screen and the marker on the line.
    harness.write("自定义草稿")
    frame = harness.render()
    assert "▸ 自定义草稿" in frame.text
    assert "7. Option7" in frame.text

    # Up hands the marker back to the row above, which the window must show.
    harness.press("up")
    frame = harness.render()
    assert page.selected == 5
    assert "▸    6. Option6" in frame.text
    assert "自定义草稿" in frame.text

    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "Option6"}


async def test_a_panel_with_room_for_two_choices_still_shows_the_marked_one():
    """Even the smallest panel spends its rows on the choices rather than on announcements."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(40, 5)
    await _show_request(app, _ask_event("Pick:", options=tuple(f"Option{n}" for n in range(1, 8))))

    for _ in range(4):
        harness.press("down")
    text = harness.render().text

    assert "▸ ✓  5. Option5" in text


async def test_a_panel_grows_back_when_the_terminal_does():
    """The rows a short panel gave the choices must not become the height it keeps asking for."""
    app = build_app()
    harness = _harness(app)
    question = "这是一个很长很长的问题，需要说明我们应该采用哪一种输出格式，特别长特别长，长到一行放不下。"
    app.app.resize(40, 10)
    await _show_request(app, _ask_event(question, options=tuple(f"Option{n}" for n in range(1, 8))))
    page = _ask_page(app)

    harness.render()
    short = page.rect.height
    assert short < page.preferred_height(40)

    harness.resize(40, 24)
    harness.render()
    assert page.rect.height > short
    assert page.rect.height == page.preferred_height(40)
    assert all(f"{n}. Option{n}" in harness.render().text for n in range(1, 8))


async def test_a_row_the_panel_did_not_draw_cannot_be_chosen():
    """At three rows the send row has no space; the arrows stop at the last drawn row."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(40, 3)
    await _show_request(app, _ask_event("Pick:", options=("Markdown", "Plain text"), allow_multiple=True))
    page = _ask_page(app)

    harness.press("enter")  # tick the first row
    harness.press("down")
    harness.press("down")  # the send row is not drawn, so this must not reach it
    assert page.selected == 1
    assert "➤ send" not in harness.render().text

    harness.press("enter")  # ticks the second row, submits nothing
    assert app.agent.runtime.client.agent.emitted == []
    assert page.chosen == ["Markdown", "Plain text"]

    # The line can still finish the answer: the ticks are the answer even with no words beside them.
    harness.press("tab")
    harness.press("enter")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "Markdown, Plain text"}


async def test_a_panel_with_no_room_for_the_choices_does_not_act_on_them():
    """With two rows the choices are not drawn; Enter submits nothing the reader cannot see."""
    app = build_app()
    harness = _harness(app)
    app.app.resize(40, 2)
    await _show_request(app, _ask_event("Pick:", options=("Markdown", "Plain text")))
    page = _ask_page(app)

    harness.press("down")
    assert page.selected == 0
    assert page._choices.rect.height == 0

    harness.press("enter")
    assert app.agent.runtime.client.agent.emitted == []

    # The line still works: its own words are what Enter sends, and the arrows
    # that have no drawn row cannot take the marker away from a working draft.
    harness.write("my own words")
    for key in ("up", "down", "backtab"):
        harness.press(key)
        assert page._typing, key
    harness.press("enter")
    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": "my own words"}


async def test_a_question_without_options_echoes_the_answer_in_its_panel():
    app = build_app()
    harness = _harness(app)
    harness.resize(80, 24)
    await _show_request(app, _ask_event("What should I call it?", options=()))
    page = _ask_page(app)

    frame = harness.render()
    assert page.rect.height == 3
    assert frame.lines[page.rect.y].strip() == "What should I call it?"
    assert frame.lines[page.answer.rect.y].strip() == "Answer ›"
    assert "Enter to send · Esc to cancel" in frame.lines[page.answer.rect.bottom]
    assert "Ask ZettCode to do anything" not in frame.text

    harness.write("A")
    frame = harness.render()
    assert page.answer.rect.height == 1
    assert frame.lines[page.answer.rect.y].strip() == "Answer › A"
    assert "Enter to send · Esc to cancel" in frame.lines[page.answer.rect.bottom]
    assert frame.cursor is not None and page.answer.rect.contains(frame.cursor.x, frame.cursor.y)

    draft = "An answer long enough to wrap when the terminal becomes narrower"
    harness.write(draft[1:])
    harness.resize(32, 24)
    frame = harness.render()
    assert page.rect.bottom == app.app.height
    assert page.answer.rect.height > 1
    answer_rows = frame.lines[page.answer.rect.y : page.answer.rect.bottom]
    assert "".join(answer_rows).rstrip() == f"Answer › {draft}"
    assert frame.cursor is not None and page.answer.rect.contains(frame.cursor.x, frame.cursor.y)

    harness.resize(80, 24)
    frame = harness.render()
    assert page.answer.rect.height == 1
    assert frame.lines[page.answer.rect.y].rstrip() == f"Answer › {draft}"

    harness.press("enter")
    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload == {"tool_call_id": "call-9", "answer": draft}


async def test_a_short_question_panel_keeps_the_answer_visible():
    app = build_app()
    harness = _harness(app)
    harness.resize(80, 7)
    await _show_request(app, _ask_event(options=tuple(f"choice {n}" for n in range(1, 7))))
    page = _ask_page(app)

    harness.render()
    assert page.answer.rect.height == 1
    harness.write("My answer")
    frame = harness.render()
    assert "My answer" in frame.lines[page.answer.rect.y]
    assert frame.cursor is not None and page.answer.rect.contains(frame.cursor.x, frame.cursor.y)


async def test_a_short_question_panel_gives_spare_rows_back_to_the_answer():
    app = build_app()
    harness = _harness(app)
    harness.resize(20, 6)
    await _show_request(app, _ask_event("What should I call it?", options=()))
    page = _ask_page(app)

    harness.write("This long answer wraps onto three rows while I type it")
    frame = harness.render()
    assert page.preferred_height(20) > page.rect.height
    assert sum(child.rect.height for child in page.children) == page.rect.height
    assert page.answer.rect.height > 1
    assert frame.cursor is not None and page.answer.rect.contains(frame.cursor.x, frame.cursor.y)


async def test_a_question_hides_the_composer_without_discarding_its_draft():
    app = build_app()
    harness = _harness(app)
    harness.write("/")
    assert app.completions.visible

    await _show_request(app, _ask_event(options=()))
    harness.render()
    assert app.composer.rect.empty
    assert not app.completions.visible
    assert app.app.focused_widget() is _ask_page(app).answer

    harness.press("tab")
    assert app.composer.text == "/"
    harness.press("escape")
    assert "› /" in harness.render().text
    assert app.app.focused_widget() is app.composer


async def test_a_question_ends_the_composer_menu_preview():
    app = build_app()
    harness = _harness(app)
    original = app.app.theme
    harness.write("/theme ")
    harness.press("down")
    assert app.app.theme is not original

    await _show_request(app, _ask_event(options=()))
    assert app.app.theme is original
    assert not app.completions.visible


async def test_an_empty_answer_is_refused():
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _ask_event(options=()))

    harness.press("enter")

    assert app.app.screens.top.name == "ask"
    assert app.agent.runtime.client.agent.emitted == []
    assert "type an answer first" in harness.render().text

    harness.write("something")
    assert "type an answer first" not in harness.render().text


async def test_escape_declines_the_question_so_the_model_can_carry_on():
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _ask_event())

    harness.press("escape")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.name == "ask_user_response"
    assert event.payload["declined"] is True
    assert event.payload["answer"] is None
    assert app.app.screens.top.name == "main"
    assert any("question declined" in entry.text for entry in app.transcript.entries)


async def test_ctrl_c_declines_instead_of_leaving_the_call_suspended():
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _ask_event())

    harness.press("ctrl_c")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload["declined"] is True
    assert app.app.screens.top.name == "main"


async def test_a_finished_run_closes_a_question_that_was_left_open():
    app = build_app()
    _harness(app)
    await _show_request(app, _ask_event())

    app._drop_ask()

    assert app.app.screens.top.name == "main"
    assert app.agent.runtime.client.agent.emitted == []


async def test_questions_from_one_response_are_asked_one_after_another():
    """The model may ask several in a turn; each suspends the same run."""
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _ask_event("First?", call_id="call-1"))
    await _show_request(app, _ask_event("Second?", call_id="call-2"))

    first = harness.render().text
    assert "1 of 2" in first
    assert "First?" in first
    harness.write("one")
    harness.press("enter")

    second = harness.render().text
    assert "2 of 2" in second
    assert "Second?" in second
    harness.write("two")
    harness.press("enter")

    answered = [
        (event.payload["tool_call_id"], event.payload["answer"]) for event, _ in app.agent.runtime.client.agent.emitted
    ]
    assert answered == [("call-1", "one"), ("call-2", "two")]
    assert app.app.screens.top.name == "main"


async def _submit_btw(app, harness, text):
    harness.write(text)
    harness.press("enter")
    await asyncio.gather(*app._now_tasks)
    return app._side_task


async def test_btw_without_a_question_says_how_to_ask_one():
    app = build_app()
    harness = _harness(app)

    assert await _submit_btw(app, harness, "/btw") is None
    assert any("ask something: /btw <question>" in entry.text for entry in app.transcript.entries)
    assert app.agent.runtime.client.messages == []


def _fake_side_stream(monkeypatch, events, *, release=None, error=None):
    from zettcode.sdk.session import Session

    questions = []

    @asynccontextmanager
    async def stream(session, question):
        questions.append(question)

        async def answers():
            for event in events:
                yield event
            if release is not None:
                await release.wait()
            if error is not None:
                raise error

        yield answers()

    monkeypatch.setattr(Session, "side_stream", stream, raising=False)
    return questions


async def test_btw_uses_one_panel_without_changing_the_conversation(monkeypatch):
    from zettcode.sdk.events import Finished, TextDelta, UsageUpdated
    from zettcode.sdk.types import Usage

    app = build_app()
    harness = _harness(app)
    before = tuple(app.transcript.entries)
    usage = app._usage
    questions = _fake_side_stream(
        monkeypatch,
        [
            UsageUpdated("side", Usage(input_tokens=200)),
            TextDelta("side", "**an aside**"),
            Finished("side", "**an aside**"),
        ],
    )
    harness.render()
    assert app.side_answer_panel.rect.height == 0

    task = await _submit_btw(app, harness, "/btw what does parse() do?")
    assert task is not None
    await asyncio.wait_for(task, 2.0)

    frame = harness.render().text
    assert "btw › what does parse() do?" in frame and "an aside" in frame and "answered ·" in frame
    assert "Esc to close" in frame
    assert "**an aside**" not in frame
    assert app.composer.rect.bottom == app.side_answer_panel.rect.y
    assert app.side_answer_panel.rect.bottom == app.status.rect.y
    assert tuple(app.transcript.entries) == before and app._usage is usage
    assert app.task is None and not app.busy and app._title_task is None
    assert questions == ["what does parse() do?"]


async def test_btw_still_dismisses_in_a_short_narrow_terminal(monkeypatch):
    from zettcode.sdk.events import TextDelta

    _fake_side_stream(monkeypatch, [TextDelta("side", "A long answer. " * 100)])
    app = build_app()
    harness = _harness(app)
    side = await _submit_btw(app, harness, "/btw explain")
    await asyncio.wait_for(side, 2)
    harness.resize(17, 7)
    frame = harness.render().text
    assert "Esc to close" not in frame
    assert app.composer.rect.height > 0 and app.status.rect.height > 0
    assert app.side_answer_panel.rect.height == 0
    assert app.side_answer_panel.answer is not None
    harness.press("escape")
    assert app.side_answer_panel.answer is None
    harness.render()
    assert app.side_answer_panel.rect.height == 0


@pytest.mark.parametrize("surface", ["selection", "menu", "page", "follow-up"])
async def test_btw_escape_preserves_the_panel_when_another_surface_owns_escape(monkeypatch, surface):
    _fake_side_stream(monkeypatch, [])
    app = build_app()
    harness = _harness(app)
    await _run_turn(app, harness, "main question with selectable text")
    side = await _submit_btw(app, harness, "/btw explain")
    await asyncio.wait_for(side, 2)
    harness.render()
    if surface == "selection":
        view = app.view
        target = next(
            index
            for index in range(view.top, min(view.top + view.rect.height, view.line_count()))
            if view.source.line(index, view.line_width).text.strip()
        )
        y = view.rect.y + target - view.top
        harness.mouse_down(view.rect.x + 2, y)
        harness.mouse_up(view.rect.x + 6, y)
        assert view.has_selection()
    elif surface == "menu":
        harness.write("/")
        assert app._menu_open()
    elif surface == "page":
        app.app.push_screen(
            Screen(
                ListPage([ListItem("a", "alpha")], title="Panel", on_cancel=app.close_page),
                name=app_module.PAGE_SCREEN,
                modal=True,
            )
        )
        harness.render()
    else:
        app._follow_up_selected = 0

    harness.press("escape")

    assert app.side_answer_panel.answer is not None
    if surface == "menu":
        assert not app._menu_open()
    elif surface == "page":
        assert app.app.screens.top.name != app_module.PAGE_SCREEN
    elif surface == "follow-up":
        assert not app._follow_up_selecting


async def test_btw_escape_returns_scrolled_transcript_to_tail_first(monkeypatch):
    _fake_side_stream(monkeypatch, [])
    app = build_app()
    harness = _harness(app)
    await _run_turn(app, harness, "main question")
    for index in range(60):
        app.transcript.notice(f"history line {index}")
    side = await _submit_btw(app, harness, "/btw explain")
    await asyncio.wait_for(side, 2)
    harness.render()
    harness.press("page_up")
    assert app._transcript_scrolled_up()
    harness.press("escape")
    assert not app._transcript_scrolled_up()
    assert app.side_answer_panel.answer is not None
    harness.press("escape")
    assert app.side_answer_panel.answer is None


@pytest.mark.parametrize("running", [False, True])
async def test_escape_dismisses_btw_without_stopping_main_or_clearing_draft(monkeypatch, running):
    from zettcode.sdk.events import TextDelta

    release = asyncio.Event() if running else None
    _fake_side_stream(monkeypatch, [TextDelta("side", "answer")], release=release)
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("main question")
    harness.press("enter")
    await asyncio.sleep(0)
    main = app.task
    side = await _submit_btw(app, harness, "/btw explain")
    assert side is not None
    if not running:
        await asyncio.wait_for(side, 2)
    harness.write("keep this draft")
    harness.press("escape")
    await asyncio.gather(side, return_exceptions=True)
    harness.render()
    assert app.side_answer_panel.answer is None
    assert app.side_answer_panel.rect.height == 0
    assert side.cancelled() is running
    assert app.composer.text == "keep this draft"
    assert main is not None and not main.done()
    await _stop(app)


async def test_btw_runs_beside_the_main_turn_and_ctrl_c_stops_main_first(monkeypatch):
    from zettcode.sdk.events import TextDelta, ToolStarted

    release = asyncio.Event()
    questions = _fake_side_stream(
        monkeypatch, [TextDelta("side", "partial"), ToolStarted("side", "1", "read_file", {})], release=release
    )
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("a long task")
    harness.press("enter")
    await asyncio.sleep(0)
    main = app.task

    side = await _submit_btw(app, harness, "/btw what does parse() do?")
    assert main is app.task and app.busy and app._pending == []
    assert side is not None and not side.done()
    assert "read_file" in harness.render().text
    assert await _submit_btw(app, harness, "/btw too soon") is side
    assert questions == ["what does parse() do?"]
    assert "already running" in harness.render().text
    assert app.composer.text == "/btw too soon"
    app.composer.clear()

    harness.press("ctrl_c")
    await asyncio.gather(main, return_exceptions=True)
    assert not side.done()
    harness.write("keep my draft")
    harness.press("ctrl_c")
    await asyncio.gather(side, return_exceptions=True)
    assert app.composer.text == "keep my draft"
    assert app.side_answer_panel.answer.state == "stopped"
    assert "partial" in harness.render().text

    app.composer.clear()
    release.set()
    replacement = await _submit_btw(app, harness, "/btw new question")
    assert replacement is not side
    await asyncio.wait_for(replacement, 2.0)
    assert app.side_answer_panel.answer.question == "new question"


async def test_typing_during_btw_starts_a_normal_turn(monkeypatch):
    release = asyncio.Event()
    _fake_side_stream(monkeypatch, [], release=release)
    app = build_app()
    harness = _harness(app)
    side = await _submit_btw(app, harness, "/btw what does parse() do?")

    await _run_turn(app, harness, "and change it")

    assert app.agent.runtime.client.messages == ["and change it"]
    assert app.follow_ups.messages == ()
    assert side is not None and not side.done()
    release.set()
    await asyncio.wait_for(side, 2.0)


async def test_btw_failure_keeps_partial_text_in_the_panel(monkeypatch):
    from zettcode.sdk.events import TextDelta

    app = build_app()
    harness = _harness(app)
    before = tuple(app.transcript.entries)
    _fake_side_stream(monkeypatch, [TextDelta("side", "partial markdown")], error=RuntimeError("provider down"))

    side = await _submit_btw(app, harness, "/btw why?")
    await asyncio.wait_for(side, 2.0)

    frame = harness.render().text
    assert "partial markdown" in frame and "failed ·" in frame and "provider down" in frame
    assert tuple(app.transcript.entries) == before


@pytest.mark.parametrize("action", ["/clear", "/new", "exit"])
async def test_btw_is_cancelled_and_cleared_when_leaving_its_context(monkeypatch, action):
    from zettcode.sdk.events import TextDelta

    app = build_app()
    harness = _harness(app)
    _fake_side_stream(monkeypatch, [TextDelta("side", "partial")], release=asyncio.Event())
    side = await _submit_btw(app, harness, "/btw still running")
    assert side is not None and not side.done()

    if action == "exit":
        await app.stop_background()
    else:
        harness.write(action)
        harness.press("enter")
        await asyncio.wait_for(app.task, 2.0)
    await asyncio.gather(side, return_exceptions=True)

    assert side.cancelled()
    assert app.side_answer_panel.answer is None
    harness.render()
    assert app.side_answer_panel.rect.height == 0


async def test_btw_wheel_scroll_is_local_and_suspends_follow_tail(monkeypatch):
    from zettcode.sdk.events import TextDelta
    from zettcode.sdk.session import Session

    release = asyncio.Event()

    @asynccontextmanager
    async def stream(session, question):
        async def answers():
            yield TextDelta("side", "\n\n".join(f"Paragraph {i}: " + "wrapped prose " * 10 for i in range(20)))
            await release.wait()
            yield TextDelta("side", "\n\nLatest paragraph")

        yield answers()

    monkeypatch.setattr(Session, "side_stream", stream, raising=False)
    app = build_app()
    harness = _harness(app)
    harness.resize(62, 28)
    side = await _submit_btw(app, harness, "/btw explain")
    harness.render()
    panel = app.side_answer_panel
    body = panel.body
    before = app.view.top
    tail = body.top
    assert 0 < body.rect.height < body.line_count() and panel.rect.height <= 13
    assert body.rect.y == panel.rect.y + 3  # one gap row, then two header rows
    assert body.rect.bottom == panel.rect.bottom - 2  # panel padding, then the outer gap
    assert tail == body.line_count() - body.rect.height
    assert not panel.focusable and not body.focusable
    assert harness.scroll(body.rect.x, body.rect.y)
    harness.render()
    top = body.top
    assert top < tail and not body.follow_tail and app.view.top == before
    assert harness.focused_widget() is app.composer

    release.set()
    await asyncio.wait_for(side, 2.0)
    assert "Latest paragraph" not in harness.render().text and body.top == top
    for _ in range(8):
        harness.scroll(body.rect.x, body.rect.y, up=False)
        frame = harness.render().text
        if body.follow_tail:
            break
    assert body.follow_tail and "Latest paragraph" in frame


async def test_a_slash_command_runs_through_the_handler_its_name_resolves_to():
    """Nothing is special-cased by name: the registry decides what a draft runs."""
    app = build_app()
    harness = _harness(app)
    arguments: list[str] = []

    async def spy(context: CommandContext) -> CommandResult:
        arguments.append(context.argument)
        return CommandResult()

    app.commands = tuple(
        replace(command, name="/aside", handler=spy) if command.name == "/btw" else command for command in app.commands
    )
    assert await _submit_btw(app, harness, "/aside what does parse() do?") is None
    assert app.task is None and not app.busy

    assert arguments == ["what does parse() do?"]
    # The spy replaced the real handler, so nothing reached the agent: had the
    # shell matched the name instead, the side question would have run anyway.
    assert app.agent.runtime.client.messages == []


async def test_background_command_runs_deferred_work_and_ctrl_c_cancels_it():
    app = build_app()
    harness = _harness(app)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def work() -> CommandResult:
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
        return CommandResult()

    async def handler(context: CommandContext) -> CommandResult:
        return CommandResult(intro="Background work", run=work())

    app.commands = (*app.commands, Command("/bg-check", "test", "app", handler, background=True))
    harness.write("/bg-check")
    harness.press("enter")
    await asyncio.wait_for(started.wait(), 2)
    assert not app.busy and "Background work" in harness.render().text
    harness.press("ctrl_c")
    await asyncio.wait_for(cancelled.wait(), 2)


async def test_a_command_declaring_itself_queued_runs_when_the_reply_ends():
    app = build_app(block=True)
    harness = _harness(app)
    ran: list[str] = []

    async def queued(context: CommandContext) -> CommandResult:
        ran.append(context.argument)
        return CommandResult()

    app.commands = (*app.commands, Command("/later", "run after the reply", "app", queued, when_busy="queue"))
    harness.write("a long task")
    harness.press("enter")
    await asyncio.sleep(0)

    harness.write("/later now")
    harness.press("enter")
    assert app._pending == ["/later now"]
    assert ran == []

    app.task.cancel()
    await asyncio.gather(app.task, return_exceptions=True)
    # The turn it waited for is over, so it runs as the next request.
    await asyncio.wait_for(app.task, 2.0)

    assert ran == ["now"]
    assert app._pending == []


async def test_a_command_that_does_not_ask_to_run_while_busy_is_refused_while_busy():
    """The default is to refuse: a command is not safe beside a request unless it says it is."""
    app = build_app(block=True)
    harness = _harness(app)

    harness.write("a long task")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("/clear")  # touches the transcript the request is writing into
    harness.press("enter")

    assert app._pending == []
    assert any("busy" in entry.text for entry in app.transcript.entries if entry.kind == "notice")
    assert any(entry.kind == "user" for entry in app.transcript.entries), "and nothing was cleared"

    app.task.cancel()
    await asyncio.gather(app.task, return_exceptions=True)


async def test_a_stored_newer_release_is_offered_in_a_bottom_panel(tmp_path):
    app = build_app()
    harness = _harness(app)

    _offer_update(app, tmp_path, latest="99.0.0")

    page = _update_page(app)
    text = harness.render().text
    assert app.app.screens.top.name == "page"
    # A panel, not a page: the conversation stays visible above it.
    assert page.rect.bottom == app.app.height
    assert "ZettCode 99.0.0 is available, you have" in text
    assert "Upgrade now" in text
    assert "Skip this version" in text
    assert "Not now" in text
    assert "esc not now" in text
    # The command is shown before it can run, in the form a reader would type; the row is too narrow for the URL,
    # so the index it installs from has a line of its own under the title.
    command = display_command(updating_module.upgrade_command())
    assert command.split(" --index")[0] in text, command
    assert "installs from PyPI" in text and "https://pypi.org/simple" in text


async def test_skipping_a_release_is_remembered_until_the_next_one(tmp_path):
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path, latest="99.0.0")

    harness.press("down")  # the panel opens on "Upgrade now"
    harness.press("enter")

    assert app.app.screens.top.name == "main"
    assert read_state(path).skipped == "99.0.0"
    assert any("skipping ZettCode 99.0.0" in entry.text for entry in app.transcript.entries)
    # Asking again in the same run says nothing: the skip is on disk now.
    assert app.offer_update() is None


async def test_dismissing_for_now_asks_again_on_the_next_start(tmp_path):
    """``Esc`` is the gentler no: it writes nothing, so the offer comes back."""
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path, latest="99.0.0")
    before = read_state(path)

    harness.press("escape")

    assert app.app.screens.top.name == "main"
    assert read_state(path) == before
    assert app.offer_update() is not None


async def test_the_offer_disappears_once_the_running_version_is_the_newest(tmp_path):
    app = build_app()
    path = tmp_path / "update.json"
    app.agent.runtime.config.update_file = path
    write_state(UpdateState(checked_at=datetime.now(timezone.utc), latest="0.0.1"), path)

    assert app.offer_update() is None
    assert app.app.screens.top.name == "main"


def _upgrade_that_exits_zero(monkeypatch, installed: str | None, *, index: str | None = "99.0.0"):
    """An upgrade command that succeeds, what the index says now, and what a fresh interpreter reports."""
    monkeypatch.setattr(updating_module, "upgrade_command", lambda: (sys.executable, "-c", "print('did something')"))

    async def read_back(*args, **kwargs):
        return installed

    def latest() -> str:
        if index is None:
            raise OSError("offline")
        return index

    monkeypatch.setattr(updating_module, "fetch_latest", latest)
    monkeypatch.setattr(updating_module, "installed_version", read_back)


async def _choose_upgrade(app, harness):
    harness.press("enter")
    await app._update_task


def _said(app) -> list[str]:
    return [entry.text for entry in app.transcript.entries if entry.kind == "notice"]


async def _hold_the_client(app):
    """Take the client's one run slot from outside the shell, as a plugin's own question does."""
    run = app.client.session.prompt("a plugin's question")
    async with run:
        async for _event in run:
            pass
    return run


async def test_a_message_that_arrives_while_a_plugin_asks_the_model_waits_its_turn(tmp_path):
    """A recap's question holds the client while the shell's own busy flag says idle.

    The shell starts a turn for the received message and the SDK refuses with "a run is already in progress on this
    client" — the error a reader saw most often when another session wrote while a recap was being written. The turn
    belongs to the reader either way, so it waits for the slot instead.
    """
    app = build_app(hold=True)
    app._messaging_live = True
    app._start_inbox()  # the runtime's inbox starts its turn through this shell, as in a running shell

    holder = asyncio.create_task(_hold_the_client(app))
    for _ in range(50):
        await asyncio.sleep(0)
        if app.client.busy:
            break
    assert app.client.busy, "the plugin's question holds the slot"

    receipt = app._relay_received(Relayed(sender_id="peer", sender="peer", text="hello"))
    assert receipt.accepted is True and receipt.disposition == "started", receipt

    app.agent.runtime.client.released.set()
    await holder
    await app._task

    assert not any("already in progress" in entry.text for entry in app.transcript.entries), [
        entry.text for entry in app.transcript.entries
    ]
    # The received message ran as a turn of its own, drawn as the other session's.
    assert any(entry.kind == "relay" and entry.text == "hello" for entry in app.transcript.entries), [
        (entry.kind, entry.text) for entry in app.transcript.entries
    ]


async def test_a_title_is_written_beside_a_plugin_question_rather_than_waiting_for_it(tmp_path):
    """`/title` names the current conversation, which is a store write the SDK allows beside a run.

    `/fork` is the command that met the busy slot (it switches conversations); a rename that waited for a recap's ask
    would delay a write that needs nothing, for up to the recap's own timeout. So this one does not wait, and it does
    not fail either.
    """
    app = build_app(hold=True)
    # A session has to exist in the store for a title to be written to it.
    app.agent.runtime.persistence.store = SessionStore(tmp_path)

    holder = asyncio.create_task(_hold_the_client(app))
    for _ in range(50):
        await asyncio.sleep(0)
        if app.client.busy:
            break
    assert app.client.busy, "the plugin's question holds the slot"

    assert await asyncio.wait_for(app.rename_session("a name"), 1.0) == "a name"
    assert app.client.busy, "and the plugin's question is still running"

    app.agent.runtime.client.released.set()
    await holder
    assert not any("already in progress" in entry.text for entry in app.transcript.entries), [
        entry.text for entry in app.transcript.entries
    ]


def test_a_refused_run_is_worded_for_the_reader_and_not_for_a_program():
    """The SDK's sentence tells a program to leave an `async with` block; a terminal says what helps instead."""
    from zettcode.app.ui.turns import failure_line
    from zettcode.sdk.errors import SessionBusyError

    refused = SessionBusyError(
        "A run is already in progress on this client. Wait for it, or close it: leave the `async with "
        "session.stream(...)` block, `await run.aclose()`, or cancel the task"
    )

    assert failure_line(refused) == "error: another run is finishing; try again in a moment"
    assert "async with" not in failure_line(refused)
    # The command path (`/fork`, `/title`) shows a refusal without the `error:` prefix of a turn.
    assert build_app()._refused_line(refused) == "another run is finishing; try again in a moment"


async def test_the_window_takes_no_input_while_the_upgrade_runs(tmp_path, monkeypatch):
    """The code this window would run is being replaced, so the composer is locked until the install is over."""
    app = build_app()
    harness = _harness(app)
    _offer_update(app, tmp_path)
    gate = asyncio.Event()
    installed = asyncio.Event()
    monkeypatch.setattr(updating_module, "upgrade_command", lambda: (sys.executable, "-c", "print('did something')"))

    async def slow_upgrade(*args, **kwargs):
        installed.set()
        await gate.wait()
        return True, ""

    async def read_back(*args, **kwargs):
        return "99.0.0"

    monkeypatch.setattr(updating_module, "run_upgrade", slow_upgrade)
    monkeypatch.setattr(updating_module, "installed_version", read_back)
    monkeypatch.setattr(updating_module, "fetch_latest", lambda: "99.0.0")

    harness.press("enter")  # Upgrade now
    await asyncio.wait_for(installed.wait(), 2.0)

    assert app.composer.locked, "the composer says why it takes nothing"
    assert "updating ZettCode" in app.composer.lock_captions[0], app.composer.lock_captions
    assert app.submit("anything at all") is False
    assert not any(entry.kind == "user" for entry in app.transcript.entries)
    assert any("takes no input until it is done" in text for text in _said(app))
    assert not any("another ZettCode process" in text for text in _said(app)), "the lock is not another process's"

    # Nothing else starts a turn either: a message from another session, or ^D.
    app._messaging_live = True
    refused = app._relay_received(Relayed(sender_id="peer", sender="peer", text="hello"))
    assert refused.accepted is False and "installing an update" in refused.reason
    assert not any(entry.kind == "user" for entry in app.transcript.entries)
    harness.press("ctrl_d")
    assert app.app.running is True, "a quit waits for the install"

    gate.set()
    await app._update_task

    assert not app.composer.locked, "and it is back when the install is over"
    assert any("ZettCode 99.0.0 installed" in text for text in _said(app))


async def test_the_version_the_panel_offered_is_checked_against_the_index_before_installing(tmp_path, monkeypatch):
    """The file is a note from an older check: what an install is measured against is what PyPI says now."""
    app = build_app()
    harness = _harness(app)
    _offer_update(app, tmp_path, latest="99.0.0")
    _upgrade_that_exits_zero(monkeypatch, "99.0.1", index="99.0.1")

    await _choose_upgrade(app, harness)

    errors = [e.text for e in app.transcript.entries if getattr(e, "level", None) == "error"]
    assert not errors, errors
    assert any("PyPI now names 99.0.1" in text for text in _said(app)), "the jump from the panel is said once"
    assert any("ZettCode 99.0.1 installed" in text for text in _said(app))


async def test_an_index_that_names_nothing_newer_installs_nothing(tmp_path, monkeypatch):
    """The file may be a week old, or the release yanked: the running version is never replaced by an older one."""
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path, latest="99.0.0")
    before = read_state(path)
    _upgrade_that_exits_zero(monkeypatch, "0.1.11", index=__version__)

    await _choose_upgrade(app, harness)

    assert any("nothing installed" in text for text in _said(app))
    assert not any("installed — restart" in text for text in _said(app))
    assert read_state(path) == before


async def test_an_index_that_cannot_be_asked_falls_back_to_what_the_panel_offered(tmp_path, monkeypatch):
    app = build_app()
    harness = _harness(app)
    _offer_update(app, tmp_path, latest="99.0.0")
    _upgrade_that_exits_zero(monkeypatch, "99.0.0", index=None)

    await _choose_upgrade(app, harness)

    assert any("ZettCode 99.0.0 installed" in text for text in _said(app))


async def test_an_upgrade_that_installed_the_release_says_so_and_writes_it_down(tmp_path, monkeypatch):
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path)
    _upgrade_that_exits_zero(monkeypatch, "99.0.0")

    await _choose_upgrade(app, harness)

    # The panel is gone and the confirmation is a toast, not another page.
    assert not any(isinstance(widget, UpdatePage) for widget in walk(app.app.screens.top.widget))
    assert any(isinstance(widget, Toast) for screen in app.app.screens for widget in walk(screen.widget))
    assert any("ZettCode 99.0.0 installed" in text for text in _said(app))
    state = read_state(path)
    assert (state.installed, state.installed_by) == ("99.0.0", sys.executable)
    assert state.latest == "99.0.0", "and what the last check found is kept"


async def test_an_upgrade_that_exits_zero_but_left_the_old_version_is_not_reported_as_done(tmp_path, monkeypatch):
    """`uv tool upgrade` says "Nothing to upgrade" and exits 0: that is not an install."""
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path)
    before = read_state(path)
    _upgrade_that_exits_zero(monkeypatch, "0.1.5")

    await _choose_upgrade(app, harness)

    errors = [e.text for e in app.transcript.entries if getattr(e, "level", None) == "error"]
    assert any("still 0.1.5, not 99.0.0" in text for text in errors)
    assert not any("installed — restart" in text for text in _said(app))
    assert any("may be yanked" in text for text in _said(app))
    assert read_state(path) == before, "nothing is written, so the next start offers it again"
    assert not any(isinstance(widget, Toast) for screen in app.app.screens for widget in walk(screen.widget))


async def test_an_upgrade_whose_result_cannot_be_read_back_is_not_called_done_and_not_recorded(tmp_path, monkeypatch):
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path)
    before = read_state(path)
    _upgrade_that_exits_zero(monkeypatch, None)

    await _choose_upgrade(app, harness)

    assert any("could not be read back" in text and "zettcode --version" in text for text in _said(app))
    assert not any("installed — restart" in text for text in _said(app))
    assert read_state(path) == before


async def test_an_index_that_moved_on_while_upgrading_still_counts_as_installed(tmp_path, monkeypatch):
    """Installing something newer than the version that was offered is not a failure."""
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path, latest="99.0.0")
    _upgrade_that_exits_zero(monkeypatch, "99.1.0")

    await _choose_upgrade(app, harness)

    assert any("ZettCode 99.1.0 installed" in text for text in _said(app))
    assert read_state(path).installed == "99.1.0"


async def test_a_state_file_that_cannot_be_written_does_not_turn_an_install_into_a_failure(tmp_path, monkeypatch):
    app = build_app()
    harness = _harness(app)
    _offer_update(app, tmp_path)
    _upgrade_that_exits_zero(monkeypatch, "99.0.0")

    def refuse(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(updating_module, "record_install", refuse)

    await _choose_upgrade(app, harness)

    assert any("ZettCode 99.0.0 installed" in text for text in _said(app))
    assert not any(getattr(e, "level", None) == "error" for e in app.transcript.entries)


async def test_after_a_confirmed_upgrade_the_next_start_does_not_offer_it_again(tmp_path, monkeypatch):
    """The report: upgraded, restarted, and asked to upgrade again. Nothing is offered, in a new shell."""
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path)
    _upgrade_that_exits_zero(monkeypatch, "99.0.0")
    await _choose_upgrade(app, harness)

    monkeypatch.setattr(updating_module, "__version__", "99.0.0")  # what the restarted program reports
    restarted = build_app()
    restarted.agent.runtime.config.update_file = path

    assert restarted.offer_update() is None
    assert restarted.app.screens.top.name == "main"


async def test_an_upgrade_that_did_not_take_is_offered_again_on_the_next_start(tmp_path, monkeypatch):
    app = build_app()
    harness = _harness(app)
    path = _offer_update(app, tmp_path)
    _upgrade_that_exits_zero(monkeypatch, "0.1.5")
    await _choose_upgrade(app, harness)

    again = build_app()
    again.agent.runtime.config.update_file = path

    assert again.offer_update() is not None, "an honest failure must not silence the offer"


async def test_an_upgrade_that_worked_but_is_not_what_runs_is_explained_once_and_not_offered(tmp_path, monkeypatch):
    """An editable checkout or PYTHONPATH shadows the install: upgrading again cannot help."""
    app = build_app()
    path = tmp_path / "update.json"
    app.agent.runtime.config.update_file = path
    write_state(
        UpdateState(
            checked_at=datetime.now(timezone.utc), latest="99.0.0", installed="99.0.0", installed_by=sys.executable
        ),
        path,
    )

    assert app.offer_update() is None and app.app.screens.top.name == "main"
    explanation = [text for text in _said(app) if "is installed, but this session runs" in text]
    assert len(explanation) == 1 and "99.0.0" in explanation[0] and running_from() in explanation[0]
    assert read_state(path).noted == "99.0.0"

    second = build_app()
    second.agent.runtime.config.update_file = path
    assert second.offer_update() is None
    assert not any("is installed, but this session runs" in text for text in _said(second)), (
        "said once, not every start"
    )


async def test_a_record_from_another_interpreter_does_not_silence_this_one(tmp_path):
    app = build_app()
    path = tmp_path / "update.json"
    app.agent.runtime.config.update_file = path
    write_state(
        UpdateState(
            checked_at=datetime.now(timezone.utc),
            latest="99.0.0",
            installed="99.0.0",
            installed_by="/some/other/venv/bin/python",
        ),
        path,
    )

    assert app.offer_update() is not None, "that other copy was upgraded; this one is old and says so"


async def test_a_failed_upgrade_is_reported_with_the_command_to_run(tmp_path, monkeypatch):
    app = build_app()
    harness = _harness(app)
    _offer_update(app, tmp_path)
    monkeypatch.setattr(
        updating_module,
        "upgrade_command",
        lambda: (sys.executable, "-c", "import sys; sys.stderr.write('no space left'); sys.exit(1)"),
    )
    monkeypatch.setattr(updating_module, "fetch_latest", lambda: "99.0.0")

    harness.press("enter")
    await app._update_task

    assert any("upgrade failed: no space left" in entry.text for entry in app.transcript.entries)
    assert any("run it yourself" in entry.text for entry in app.transcript.entries)


async def test_the_check_and_the_offer_both_answer_to_the_configuration(tmp_path):
    app = build_app()
    app.agent.runtime.config.update_enabled = False
    app.agent.runtime.config.update_file = tmp_path / "update.json"

    assert app.start_update_check() is None
    assert app.offer_update() is None
    assert app.app.screens.top.name == "main"


async def test_a_quit_does_not_wait_for_a_check_still_in_flight(tmp_path, monkeypatch):
    app = build_app()
    app.agent.runtime.config.update_file = tmp_path / "update.json"
    started = threading.Event()
    # The check is held until this test says so: a `sleep(5.0)` would leave a live `zettcode-background` thread behind
    # for up to five seconds after the test ends, and every test that looks at those threads would meet it.
    release = threading.Event()
    before = set(threading.enumerate())

    def slow() -> str:
        started.set()
        release.wait(5.0)
        return "0.1.3"

    monkeypatch.setattr(updating_module, "check_for_update", lambda path: in_background(slow))
    task = app.start_update_check()
    assert task is not None
    await asyncio.sleep(0)  # let the task reach the thread it waits on
    assert started.wait(2.0)

    began = time.monotonic()
    await app._stop_update_task()
    # Measured before the thread is let go: the point is how long the quit took, not how long the cleanup does.
    quit_took = time.monotonic() - began

    # Let it finish before the suite moves on, and before an assertion below can fail: a test that fails must not
    # also leave the thread it started for the next one to meet.
    release.set()
    started_threads = [
        thread for thread in threading.enumerate() if thread not in before and thread.name == "zettcode-background"
    ]
    assert len(started_threads) == 1, started_threads
    started_threads[0].join(2.0)
    assert not started_threads[0].is_alive()

    assert task.cancelled()
    # The request is still in its thread; the quit does not wait for it.
    assert quit_took < 1.0


async def test_ctrl_c_clears_the_composer_when_idle():
    app = build_app()
    harness = _harness(app)
    harness.write("draft text")

    harness.press("ctrl_c")

    assert app.composer.text == ""
    assert harness.exited is False


async def test_the_transcript_scrolls_with_the_mouse_wheel():
    app = build_app()
    harness = _harness(app)
    for index in range(60):
        app.transcript.notice(f"line {index}")
    harness.render()
    view = app.view
    x = view.rect.x + 1
    y = view.rect.y + 1
    tail = view.top

    assert view.follow_tail is True
    harness.scroll(x, y, up=True)

    assert view.top < tail
    assert view.follow_tail is False

    harness.scroll(x, y, up=False)

    assert view.top == tail
    assert view.follow_tail is True


async def test_the_wheel_speed_from_the_configuration_is_what_the_transcript_scrolls_by():
    app = build_app()
    harness = _harness(app)
    for index in range(200):
        app.transcript.notice(f"line {index}")
    harness.render()
    view = app.view
    assert view.wheel_speed == 1.0
    x, y = view.rect.x + 1, view.rect.y + 1
    start = view.top

    harness.scroll(x, y, up=True)
    harness.render()
    assert start - view.top == 1, "one row an event, as Codex does"

    view.wheel_speed = 3
    before = view.top
    harness.scroll(x, y, up=True)
    assert before - view.top == 3


async def test_a_burst_of_wheel_events_never_moves_the_transcript_more_than_half_a_window_in_one_frame():
    app = build_app()
    harness = _harness(app)
    for index in range(400):
        app.transcript.notice(f"line {index}")
    harness.render()
    view = app.view
    x, y = view.rect.x + 1, view.rect.y + 1
    start = view.top

    for _ in range(100):
        harness.scroll(x, y, up=True)

    assert 0 < start - view.top <= view.rect.height // 2


async def test_a_toast_does_not_block_scrolling_the_transcript():
    """A toast is a paint-only layer: the wheel must still reach the transcript."""
    app = build_app()
    harness = _harness(app)
    for index in range(60):
        app.transcript.notice(f"line {index}")
    harness.render()
    view = app.view
    x = view.rect.x + 1
    y = view.rect.y + 1
    tail = view.top

    app.notify("using session 01a10c8a")
    toast = app.app.screens.top.widget.slots[0].widget
    # Short enough not to linger; the old 2.5s did.
    assert toast.duration <= 2.0
    harness.render()

    harness.scroll(x, y, up=True)

    assert view.top < tail
    assert view.follow_tail is False


async def test_a_scrolled_transcript_offers_back_to_bottom_by_click_and_escape():
    app = build_app()
    harness = _harness(app)
    for index in range(60):
        app.transcript.notice(f"line {index}")
    harness.render()
    view = app.view

    assert view.badge_rect() is None

    harness.press("page_up")
    harness.render()

    badge = view.badge_rect()
    assert badge is not None
    assert view.scrolled_up is True
    assert harness.render().text.splitlines()[badge.y].strip().endswith("back to bottom \u00b7 Esc")

    harness.mouse_down(badge.x + 1, badge.y)
    harness.mouse_up(badge.x + 1, badge.y)

    assert view.follow_tail is True
    assert view.badge_rect() is None

    harness.press("page_up")
    harness.render()
    assert view.scrolled_up is True

    harness.press("escape")

    assert view.follow_tail is True


async def test_escape_stops_a_running_turn():
    """The key that means "get me out of this" does not depend on which one it is.

    Ctrl-C has always stopped a turn and the hint beside the clock says so; a
    reader who reaches for Escape instead should get the same answer rather than a
    jump to the tail of a conversation they are trying to leave.
    """
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("a question that will take a while")
    harness.press("enter")
    await asyncio.sleep(0)
    assert app.busy is True

    harness.press("escape")

    await _settle_escape()
    try:
        assert app.task.done(), "Escape cancels the running turn"
    finally:
        if not app.task.done():
            app.task.cancel()
            await app.task

    assert app.busy is False
    assert any("stopped" in entry.text for entry in app.transcript.entries), "and the shell says so"


async def test_a_valid_selection_keeps_escape_from_stopping_the_turn():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("a question that will take a while")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.render()
    view = app.view
    target = next(
        index
        for index in range(view.top, min(view.top + view.rect.height, view.line_count()))
        if view.source.line(index, view.line_width).text.strip()
    )
    harness.mouse_down(view.rect.x + 2, view.rect.y + target - view.top)
    harness.mouse_up(view.rect.x + 6, view.rect.y + target - view.top)
    assert view.has_selection() is True

    harness.press("escape")

    await _settle_escape()
    assert app.busy is True
    app.task.cancel()
    await app.task


async def test_escape_still_stops_a_turn_when_the_selection_is_stale():
    """A selection whose lines no longer exist must not turn Escape into a crash."""
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("a question that will take a while")
    harness.press("enter")
    await asyncio.sleep(0)
    assert app.busy is True
    harness.render()
    view = app.view
    target = next(
        index
        for index in range(view.top, min(view.top + view.rect.height, view.line_count()))
        if view.source.line(index, view.line_width).text.strip()
    )
    harness.mouse_down(view.rect.x + 2, view.rect.y + target - view.top)
    harness.mouse_up(view.rect.x + 6, view.rect.y + target - view.top)
    app.transcript.clear()

    harness.press("escape")

    await _settle_escape()
    assert app.busy is False
    harness.render()
    assert app.view.selection_bounds() is None


async def test_escape_leaves_the_keys_other_jobs_alone_while_a_turn_runs():
    """A panel, a scrolled transcript, and a selection keep Escape while they use it."""
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("a question that will take a while")
    harness.press("enter")
    await asyncio.sleep(0)
    assert app.busy is True
    # A panel is pushed the way the shell pushes one — for a command that needs
    # approval, or a question the model is waiting on, both of which happen while
    # a turn is in flight.
    app.app.push_screen(
        Screen(
            ListPage([ListItem("a", "alpha")], title="Panel", on_cancel=app.close_page),
            name=app_module.PAGE_SCREEN,
            modal=True,
        )
    )
    harness.render()

    harness.press("escape")

    assert app.app.screens.top.name != app_module.PAGE_SCREEN, "the panel took the key"
    assert app.busy is True, "and the turn is still running"
    app.task.cancel()
    await app.task


def _transcript_gesture_fixture(*, thinking=False, scrolled=False):
    """Use the real shell's routing, pointer capture, paint and clipboard."""
    app = build_app()
    app.transcript.clear()
    if scrolled:
        for index in range(12):
            app.transcript.notice(f"earlier {index}")
    if thinking:
        app.transcript.start_thinking()
        app.transcript.append_thinking("first body line\nsecond body line\nthird body line")
        entry = next(entry for entry in app.transcript.entries if entry.kind == "thinking")
    else:
        app.transcript.start_tool("selection", "bash", {"command": "echo selectable"})
        app.transcript.complete_tool("selection", "\n".join(f"body line {index}" for index in range(8)))
        entry = next(entry for entry in app.transcript.entries if entry.kind == "tool")
    assert app.transcript.toggle(entry.id)
    if scrolled:
        for index in range(20):
            app.transcript.notice(f"later {index}")
    harness = _harness(app)
    harness.render()
    view = app.view
    header = next(
        index
        for index in range(view.line_count())
        if view.transcript_source.content_at(index, view.line_width) is entry
    )
    view.scroll_to(header if scrolled else 0)
    harness.render()
    # A deterministic clock keeps consecutive test gestures from accidentally
    # becoming double clicks unless a test explicitly asks for one.
    view.double_click_seconds = -1
    return app, harness, entry, view.rect.x + 2, view.rect.y + header - view.top


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("scrolled", [False, True])
def test_transcript_header_click_folds_only_on_release(thinking, scrolled):
    app, harness, entry, x, y = _transcript_gesture_fixture(thinking=thinking, scrolled=scrolled)
    version = app.transcript.version
    harness.mouse_down(x, y)
    harness.render()
    assert entry.expanded and app.transcript.version == version
    harness.mouse_up(x, y)
    assert not entry.expanded
    assert app.transcript.version == version + 1
    assert not app.view.has_selection() and not harness.clipboard
    harness.render()
    harness.mouse_down(x, y)
    assert not entry.expanded
    harness.mouse_up(x, y)
    assert entry.expanded


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("scrolled", [False, True])
@pytest.mark.parametrize("body", [False, True])
def test_transcript_header_and_body_drag_select_and_copy(thinking, scrolled, body):
    app, harness, entry, x, y = _transcript_gesture_fixture(thinking=thinking, scrolled=scrolled)
    y += int(body)
    version = app.transcript.version
    harness.mouse_down(x, y)
    harness.mouse_move(x + 12, y)
    painted = harness.render()
    assert app.view.has_selection()
    assert any(span.style.reverse for span in painted.styled[y])
    harness.mouse_up(x + 12, y)
    assert entry.expanded and app.transcript.version == version
    assert app.view.selected_text() and harness.clipboard == app.view.selected_text()
    harness.press("ctrl_c")
    assert harness.clipboard and not app.view.has_selection()


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("scrolled", [False, True])
def test_transcript_body_click_toggles_the_entry_on_release(thinking, scrolled):
    app, harness, entry, x, y = _transcript_gesture_fixture(thinking=thinking, scrolled=scrolled)
    harness.mouse_down(x, y + 1)
    assert entry.expanded
    harness.mouse_up(x, y + 1)
    assert not entry.expanded
    assert not app.view.has_selection() and not harness.clipboard
    if not thinking:  # A collapsed tool still shows a preview that can be clicked.
        harness.render()
        harness.mouse_down(x, y + 1)
        harness.mouse_up(x, y + 1)
        assert entry.expanded


@pytest.mark.parametrize("row", [-1, 9, 10])
def test_transcript_padding_clicks_do_not_fold(row):
    app, harness, entry, x, y = _transcript_gesture_fixture()
    version = app.transcript.version
    harness.mouse_down(x, y + row)
    harness.mouse_up(x, y + row)
    assert entry.expanded and app.transcript.version == version


@pytest.mark.parametrize("destination", ["header", "body", "outside"])
def test_transcript_drag_leaving_and_returning_never_folds(destination):
    app, harness, entry, x, y = _transcript_gesture_fixture(scrolled=True)
    harness.mouse_down(x, y)
    if destination == "header":
        harness.mouse_move(x + 8, y)
    elif destination == "body":
        harness.mouse_move(x, y + 1)
    else:
        harness.mouse_move(x, app.view.rect.y - 1)
    harness.mouse_move(x, y)
    harness.mouse_up(x, y)
    assert entry.expanded


@pytest.mark.parametrize("modifier", ["button", "shift", "alt", "control", "meta"])
@pytest.mark.parametrize("edge", ["press", "release", "both"])
def test_transcript_right_and_modified_clicks_never_fold(modifier, edge):
    app, harness, entry, x, y = _transcript_gesture_fixture()
    flags = {modifier: 2 if modifier == "button" else True}
    harness.dispatch(MouseEvent(x=x, y=y, action=MouseAction.DOWN, **(flags if edge != "release" else {})))
    harness.dispatch(MouseEvent(x=x, y=y, action=MouseAction.UP, **(flags if edge != "press" else {})))
    assert entry.expanded


@pytest.mark.parametrize("change", ["scroll", "resize", "clear", "selection", "wheel", "tail"])
def test_transcript_changed_view_cancels_fold_press(change):
    app, harness, entry, x, y = _transcript_gesture_fixture(scrolled=True)
    view = app.view
    harness.mouse_down(x, y)
    if change == "scroll":
        top = view.top
        view.scroll_to(top + 1)
        view.scroll_to(top)
    elif change == "resize":
        rect = view.rect
        view.layout(Rect(rect.x, rect.y, rect.width - 1, rect.height))
        view.layout(rect)
    elif change == "tail":
        view.scroll_end()
    elif change == "clear":
        app.transcript.clear()
    elif change == "selection":
        view.clear_selection()
    else:
        harness.dispatch(MouseEvent(x=x, y=y, action=MouseAction.SCROLL_DOWN))
        harness.dispatch(MouseEvent(x=x, y=y, action=MouseAction.SCROLL_UP))
    harness.mouse_up(x, y)
    assert entry.expanded


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("scrolled", [False, True])
@pytest.mark.parametrize("update", ["append", "stream"])
def test_transcript_updates_keep_the_original_header_click(thinking, scrolled, update):
    app, harness, entry, x, y = _transcript_gesture_fixture(thinking=thinking, scrolled=scrolled)
    view = app.view
    if scrolled:
        app.transcript.append_answer("an answer already streaming")
        harness.render()
    if not scrolled:
        harness.resize(60, 40)
        harness.render()
        # Fill enough of the viewport that streaming will move the tail top,
        # and leave the pressed header visible before the press.
        app.transcript.append_answer("\n".join("stream row" for _ in range(view.rect.height - 12)))
        view.scroll_end()
        harness.render()
        header = next(
            index
            for index in range(view.line_count())
            if view.transcript_source.content_at(index, view.line_width) is entry
        )
        y = view.rect.y + header - view.top
        assert view.rect.contains(x, y)
    top = view.top
    row = y - view.rect.y
    pressed_text = view.source.line(top + row, view.line_width).text
    harness.mouse_down(x, y)
    if update == "append":
        app.transcript.notice("\n".join("new transcript content" for _ in range(8)))
    else:
        app.transcript.append_answer("\n" + "\n".join("streamed answer" for _ in range(8)))
    harness.render()
    if scrolled:
        assert view.top == top
    else:
        assert view.top > top
        assert view.source.line(view.top + row, view.line_width).text != pressed_text
    harness.mouse_move(x, y)
    harness.mouse_up(x, y)
    assert not entry.expanded
    assert not view.has_selection() and not harness.clipboard


@pytest.mark.parametrize("replacement", [False, True])
def test_transcript_removed_header_never_folds_a_reused_id(replacement):
    app, harness, entry, x, y = _transcript_gesture_fixture()
    harness.mouse_down(x, y)
    other = replace(entry, expanded=True)
    app.transcript.replace([other] if replacement else [])
    harness.render()
    harness.mouse_up(x, y)
    assert entry.expanded and other.expanded
    assert app.transcript.entry(entry.id) is (other if replacement else None)


def test_transcript_no_button_release_finishes_a_primary_fold_press():
    app, harness, entry, x, y = _transcript_gesture_fixture()
    harness.mouse_down(x, y)
    harness.dispatch(MouseEvent(x=x, y=y, action=MouseAction.UP, button=3))
    assert not entry.expanded


@pytest.mark.parametrize("button", [1, 2, 3])
def test_transcript_nonprimary_press_cancels_a_pending_fold(button):
    app, harness, entry, x, y = _transcript_gesture_fixture()
    harness.mouse_down(x, y)
    harness.dispatch(MouseEvent(x=x, y=y, action=MouseAction.DOWN, button=button))
    harness.dispatch(MouseEvent(x=x, y=y, action=MouseAction.UP, button=3))
    assert entry.expanded


def test_transcript_return_badge_preserves_the_previous_selection():
    app, harness, entry, x, y = _transcript_gesture_fixture(scrolled=True)
    harness.mouse_down(x, y + 1)
    harness.mouse_move(x + 12, y + 1)
    harness.mouse_up(x + 12, y + 1)
    selected = app.view.selected_text()
    assert selected
    badge = app.view.badge_rect()
    assert badge is not None
    harness.mouse_down(badge.x, badge.y)
    harness.mouse_up(badge.x, badge.y)
    harness.render()
    assert app.view.follow_tail and entry.expanded
    assert app.view.selected_text() == selected
    assert harness.clipboard == selected


@pytest.mark.parametrize("body", [False, True])
def test_transcript_double_click_selects_the_whole_line_without_second_fold(body):
    app, harness, entry, x, y = _transcript_gesture_fixture()
    old_top = app.view.top
    if body:
        harness.resize(60, 14)
        app.view.scroll_end()
        harness.render()
        old_top = app.view.top
        y = app.view.rect.y + 4
        assert "body line" in app.view.source.line(old_top + 4, app.view.line_width).text
    app.view.clock = lambda: 0.0
    app.view.double_click_seconds = 0.4
    harness.mouse_down(x, y)
    harness.mouse_up(x, y)
    assert not entry.expanded
    harness.render()
    if body:
        assert app.view.top < old_top
    line = app.view.source.line(app.view.top + y - app.view.rect.y, app.view.line_width).text
    assert line.strip()
    harness.mouse_down(x, y)
    harness.mouse_up(x, y)
    assert not entry.expanded
    assert app.view.selected_text() == line
    assert harness.clipboard == line


@pytest.mark.parametrize("destination", ["body", "outside", "horizontal"])
def test_transcript_release_away_from_press_never_folds(destination):
    app, harness, entry, x, y = _transcript_gesture_fixture()
    harness.mouse_down(x, y)
    end_x = x + 8 if destination == "horizontal" else x
    end_y = app.view.rect.bottom if destination == "outside" else y + int(destination == "body")
    harness.mouse_up(end_x, end_y)
    assert entry.expanded


def test_transcript_drag_from_header_through_body_copies_both():
    app, harness, entry, x, y = _transcript_gesture_fixture()
    harness.mouse_down(x, y)
    harness.mouse_move(x + 12, y + 2)
    harness.mouse_up(x + 12, y + 2)
    assert entry.expanded
    assert "Bash echo selectable" in harness.clipboard
    assert "body line 0" in harness.clipboard
    assert harness.clipboard == app.view.selected_text()


@pytest.mark.parametrize("running", [False, True])
def test_transcript_nonfoldable_header_remains_selectable(running):
    app = build_app()
    app.transcript.clear()
    app.transcript.start_tool("short", "bash", {"command": "echo short"})
    if not running:
        app.transcript.complete_tool("short", "")
    entry = next(entry for entry in app.transcript.entries if entry.kind == "tool")
    harness = _harness(app)
    harness.render()
    view = app.view
    view.double_click_seconds = -1
    header = next(
        index
        for index in range(view.line_count())
        if "Bash echo short" in view.source.line(index, view.line_width).text
    )
    x, y = view.rect.x + 2, view.rect.y + header - view.top
    version = app.transcript.version
    harness.mouse_down(x, y)
    harness.mouse_up(x, y)
    assert not entry.expanded and app.transcript.version == version
    harness.mouse_down(x, y)
    harness.mouse_move(x + 12, y)
    harness.mouse_up(x + 12, y)
    assert harness.clipboard == view.selected_text() and harness.clipboard
    assert not entry.expanded


def test_transcript_stale_selection_does_not_block_a_new_header_click():
    app, harness, entry, x, y = _transcript_gesture_fixture()
    app.view._selection_start = (1000, 0)
    app.view._selection_end = (1001, 20)
    harness.mouse_down(x, y)
    harness.mouse_up(x, y)
    assert not entry.expanded and app.view.selection_bounds() is None


def test_transcript_source_hit_testing_accepts_content_but_not_spacers_or_invalid_indexes():
    app, harness, entry, x, y = _transcript_gesture_fixture()
    source = app.view.transcript_source
    width = app.view.line_width
    header = app.view.top + y - app.view.rect.y
    assert source.content_at(header, width) is entry
    assert source.entry_at(header + 1, width) is entry
    assert source.content_at(header + 1, width) is entry
    assert source.content_at(header - 1, width) is None
    for index in (-1, source.count(width), source.count(width) + 10):
        assert source.entry_at(index, width) is None
        assert source.content_at(index, width) is None


async def test_ctrl_c_copies_the_transcript_selection():
    app = build_app()
    harness = _harness(app)
    for index in range(40):
        app.transcript.notice(f"line {index}")
    harness.render()
    view = app.view
    target = next(
        index for index in range(view.line_count()) if view.source.line(index, view.line_width).text.strip() == "line 3"
    )
    view.scroll_to(target)
    harness.render()
    x = view.rect.x + 2
    y = view.rect.y

    harness.mouse_down(x, y)
    harness.mouse_up(x + 6, y)

    selected = view.selected_text()
    assert selected == "line 3"
    assert harness.clipboard == selected

    app.app.clipboard = ""
    harness.press("ctrl_c")

    assert harness.clipboard == selected
    assert view.selected_text() == ""
    assert app.composer.text == ""


async def test_a_drag_over_a_panel_copies_the_rows_it_covered():
    """Panels draw text without owning it, so the drag copies the painted cells."""
    app = build_app()
    harness = _harness(app)
    harness.write("/model")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _presented_page(app)
    harness.render()
    first = page.list.rect

    harness.mouse_down(first.x, first.y)
    harness.mouse_move(first.x + 24, first.y + 1)
    harness.mouse_up(first.x + 24, first.y + 1)

    assert "gpt-5-mini" in harness.clipboard
    assert "GPT-4o" in harness.clipboard


async def test_ctrl_c_copies_a_panel_selection_instead_of_closing_the_page():
    app = build_app()
    harness = _harness(app)
    harness.write("/model")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _presented_page(app)
    harness.render()
    first = page.list.rect

    # The drag never reports a release, as when the pointer leaves the terminal.
    harness.mouse_down(first.x, first.y)
    harness.mouse_move(first.x + 24, first.y)
    harness.press("ctrl_c")

    assert "gpt-5-mini" in harness.clipboard
    assert _presented_page(app) is page


async def test_app_mirrors_the_agent_plan_into_the_panel():
    app = build_app(
        [
            AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="working"),
            AgentEvent(AgentEventType.RUN_COMPLETED, "s", message=AssistantMessage(content="done")),
        ]
    )
    app.agent.runtime.todos.result = TodoWriteResult(
        todos=(
            TodoItem(content="inspect the repo", status=TodoStatus.COMPLETED),
            TodoItem(content="write the fix", status=TodoStatus.IN_PROGRESS),
            TodoItem(content="run the tests", status=TodoStatus.PENDING),
        ),
        in_progress_index=1,
        in_progress=TodoItem(content="write the fix", status=TodoStatus.IN_PROGRESS),
        completed=False,
    )
    harness = _harness(app)

    harness.write("go")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.panel.tasks[0] == ("completed", "inspect the repo")
    assert app.panel.tasks[1][0] == "in_progress"
    # Three tasks: a separator row, the card header, and the rows themselves.
    assert app.panel.preferred_height() == 5

    text = harness.render().text

    assert "inspect the repo" in text
    assert "run the tests" in text


async def test_the_slash_menu_lists_and_filters_commands():
    app = build_app()
    harness = _harness(app)

    harness.write("/")

    assert [item.value for item in app.completions.items][:5] == [
        "/help",
        "/plugins",
        "/resume",
        "/continue",
        "/fork",
    ]
    assert "show the commands and the keys" in harness.text()
    assert "[plugin]" in harness.text()
    assert app.completions.items[0].type == "plugin"
    assert {item.type for item in app.completions.items} == {"app", "agent", "plugin"}

    harness.write("cl")

    assert [item.value for item in app.completions.items] == ["/clear"]
    assert "clear the transcript" in harness.text()

    harness.write(" ")

    # Once the draft leaves the bare command token the menu gets out of the way.
    assert app.completions.visible is False


async def test_app_and_agent_commands_are_routed_to_their_owners():
    app = build_app()
    harness = _harness(app)
    owners = {item.name: item.type for item in app.commands}
    # The program's own plugins provide most of the commands; the shell keeps the ones that preview as they are walked.
    assert owners["/help"] == "plugin"
    assert owners["/model"] == "plugin"
    assert owners["/theme"] == "app"
    assert owners["/new"] == "agent"
    assert owners["/compact"] == "agent"

    harness.write("/new")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.session_id == "session-0002"

    harness.write("/help")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    help_messages = [entry.text for entry in app.transcript.entries if entry.kind == "message"]
    assert any("/model" in message and "(`agent`)" in message and "(`app`)" in message for message in help_messages)


def test_slash_menu_caps_rows_and_scrolls_many_commands():
    app = build_app()

    async def no_op(context: CommandContext) -> CommandResult:
        return CommandResult()

    extra = tuple(Command(f"/agent-{index}", f"action {index}", "agent", no_op) for index in range(15))
    app.commands = (*app.commands, *extra)
    app.composer.completer = type(app.composer.completer)(app.commands)
    harness = _harness(app)
    harness.write("/")

    assert len(app.completions.items) == len(app.commands)
    assert app.completions.visible_height == 6
    for _ in range(12):
        harness.press("down")
    assert app.completions.selected == 12
    harness.render()
    assert app.completions.top > 0
    # The highlighted row is scrolled into view; which command it is depends on
    # how many the shell registers, so read it back instead of naming it.
    assert app.commands[app.completions.selected].name in harness.render().text


async def test_a_registered_command_runs_its_own_handler():
    app = build_app()
    harness = _harness(app)
    arguments: list[str] = []

    async def custom_handler(context: CommandContext) -> CommandResult:
        arguments.append(context.argument)
        return CommandResult(message=f"custom: {context.argument}", relayout=True)

    app.commands = (*app.commands, Command("/custom", "run a custom action", "app", custom_handler))
    app.composer.completer = type(app.composer.completer)(app.commands)
    harness.write("/custom hello")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert arguments == ["hello"]
    assert any("custom: hello" in entry.text for entry in app.transcript.entries)
    assert app.app._layout_dirty


async def test_command_output_is_rendered_as_markdown():
    app = build_app()
    harness = _harness(app)

    harness.write("/help")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    (entry,) = [item for item in app.transcript.entries if item.kind == "message"]
    rendered = "\n".join(_rendered(app.transcript, 60))

    assert entry.markdown is not None
    assert "**Commands**" in entry.text  # the handler returns Markdown source
    assert "Commands" in rendered and "\u00b7 /help" in rendered  # parsed, not raw
    assert "**" not in rendered  # the emphasis markers are consumed


async def test_a_command_can_present_its_own_widget():
    app = build_app()
    harness = _harness(app)

    async def show_page(context: CommandContext) -> CommandResult:
        page = ListPage([ListItem("a", "alpha")], title="Custom Page", on_cancel=app.close_page)
        return CommandResult(widget=page)

    app.commands = (*app.commands, Command("/panel", "show a custom page", "app", show_page))
    app.composer.completer = type(app.composer.completer)(app.commands)
    harness.write("/panel")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    page = _presented_page(app)
    assert app.app.screens.top.name == "page"
    assert "Custom Page" in harness.render().text
    assert page.rect == Rect(0, 0, 60, 14)  # nothing wraps it, so it covers the screen

    harness.press("escape")
    assert app.app.screens.top.name == "main"


async def test_the_slash_menu_answers_to_arrows_and_escape():
    app = build_app()
    harness = _harness(app)

    harness.write("/")
    harness.press("down")
    assert app.completions.current.value == "/plugins"

    harness.press("up")
    assert app.completions.current.value == "/help"

    harness.press("escape")

    assert app.completions.visible is False
    assert app.composer.text == "/"


async def test_enter_completes_the_highlighted_command_once_then_runs_it():
    app = build_app()
    harness = _harness(app)

    harness.write("/re")
    assert [item.value for item in app.completions.items] == ["/resume", "/rewind"]

    harness.press("enter")

    assert app.composer.text == "/resume "
    assert app.completions.visible is False

    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.composer.text == ""
    assert any(entry.kind == "message" for entry in app.transcript.entries)


async def test_enter_runs_a_fully_typed_command_instead_of_completing_it():
    app = build_app()
    harness = _harness(app)

    harness.write("/help")
    assert app.completions.visible is True

    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert any(entry.kind == "message" and "/resume" in entry.text for entry in app.transcript.entries)
    assert app.composer.text == ""
    assert app.completions.visible is False


async def test_history_still_works_while_the_menu_is_closed():
    app = build_app()
    harness = _harness(app)

    harness.write("/help")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    harness.press("up")

    assert app.composer.text == "/help"
    # Recalled, not typed: a menu here would own Up and Down and end the walk at the first command.
    assert app.completions.visible is False


async def test_a_wrapping_draft_grows_the_composer_and_shrinks_the_transcript():
    """The composer's height is geometry: the boxes have to be laid out again."""
    app = build_app()
    harness = _harness(app)
    harness.render()
    composer_before, view_before = app.composer.rect, app.view.rect

    harness.write("x" * 200)
    harness.render()

    assert app.composer.rect.height == app.composer.preferred_height(app.composer.rect.width)
    assert app.composer.rect.height > composer_before.height
    assert app.composer.rect.height <= 8
    # The row above and the row below keep their size; the flexible transcript
    # absorbs the difference, which is what a re-layout is for.
    assert app.header.rect == Rect(0, 0, 60, 1)
    assert app.view.rect.height == view_before.height - (app.composer.rect.height - composer_before.height)


def test_format_ago_uses_the_coarsest_unit_that_fits():
    now = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)

    assert format_ago(now - timedelta(seconds=5), now=now) == "just now"
    assert format_ago(now - timedelta(seconds=90), now=now) == "1m ago"
    assert format_ago(now - timedelta(hours=3), now=now) == "3h ago"
    assert format_ago(now - timedelta(days=2), now=now) == "2d ago"
    # A clock skew must not produce a negative age.
    assert format_ago(now + timedelta(minutes=1), now=now) == "just now"


def test_the_header_trims_a_wide_path_by_display_width():
    trimmed = compact_path(Path("/tmp") / ("\u6df1" * 30), limit=10)

    assert trimmed.startswith("\u2026")
    assert display_width(trimmed) <= 10


def test_the_sessions_panel_lines_wide_titles_up_in_one_column():
    now = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
    sessions = [
        ListedSession("01a1010f", "Flask 实现 Python 服务器", now - timedelta(minutes=17), now - timedelta(minutes=17)),
        ListedSession(
            "01a10119", "Python 实现 HTTP 服务器框架", now - timedelta(minutes=19), now - timedelta(minutes=19)
        ),
        ListedSession("01a10116", None, now - timedelta(hours=3), now - timedelta(hours=3)),
    ]
    page = SessionsPage(sessions, on_select=lambda _: None, on_cancel=lambda: None, now=now)
    rows = [row for row in render_block(page, width=64, height=14, theme=DARK).splitlines() if "01a10" in row]

    assert len(rows) == 3
    # A wide title is padded by the columns it draws, so every age starts in the
    # same column however long the title above it is ...
    assert len({display_width(row[: row.index("ago")]) for row in rows}) == 1
    # ... and the ages are right-aligned, so "3h ago" lines up with "17m ago"
    # and the short id after them never steps in and out of column.
    assert len({display_width(row[: row.index("01a10")]) for row in rows}) == 1


async def test_switching_sessions_replaces_the_transcript_with_stored_history(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("previous", "req-1", UserMessage(content="old question"))
    await store.append("previous", "req-1", AssistantMessage(content="**old answer**"))
    await store.append("another", "req-2", UserMessage(content="different question"))
    app = build_app()
    app.agent.runtime.persistence.store = store
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    app.transcript.notice("from the current session")
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    harness.render()
    page.list.select(next(index for index, item in enumerate(page.list.items) if item.value == "previous"))
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == "previous"
    assert [entry.kind for entry in app.transcript.entries] == ["user", "answer"]
    rendered = "\n".join(_rendered(app.transcript, 60))
    assert "old question" in rendered
    assert "old answer" in rendered
    assert "different question" not in rendered
    assert "from the current session" not in rendered
    assert app.app.screens.top.name != "page"

    harness.write("follow up")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.runtime.client.configs[-1].session_id == "previous"


async def test_restoring_history_keeps_message_and_tool_order(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("previous", "req-1", UserMessage(content="first question"))
    await store.append("previous", "req-1", AssistantMessage(content="first answer"))
    await store.append("previous", "req-2", UserMessage(content="inspect app.py"))
    await store.append(
        "previous",
        "req-2",
        AssistantMessage(tool_calls=(ToolCall("call-1", "read_file", {"path": "app.py"}),)),
    )
    await store.append(
        "previous",
        "req-2",
        ToolMessage(tool_call_id="call-1", name="read_file", content="def parse():\n    return 42"),
    )
    await store.append("previous", "req-2", AssistantMessage(content="**fixed**"))
    app = build_app()
    app.agent.runtime.persistence.store = store
    app.restore_session("previous")

    assert [entry.kind for entry in app.transcript.entries] == ["user", "answer", "user", "tool", "answer"]
    rendered = "\n".join(_rendered(app.transcript, 60))
    assert rendered.index("first question") < rendered.index("first answer") < rendered.index("inspect app.py")
    assert rendered.index("Read app.py") < rendered.index("return 42") < rendered.index("fixed")
    assert all(entry.kind != "pending" for entry in app.transcript.entries)


async def test_restoring_an_interrupted_tool_does_not_show_it_as_running(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("previous", "req", UserMessage(content="inspect app.py"))
    await store.append(
        "previous",
        "req",
        AssistantMessage(tool_calls=(ToolCall("call-1", "read_file", {"path": "app.py"}),)),
    )
    app = build_app()
    app.agent.runtime.persistence.store = store
    app.restore_session("previous")

    tool = next(entry for entry in app.transcript.entries if entry.kind == "tool")
    assert tool.status == "skipped"
    assert "Result unavailable" in tool.text
    assert "Running…" not in "\n".join(_rendered(app.transcript, 60))


async def test_restoring_a_fork_excludes_the_abandoned_branch(tmp_path):
    store = SessionStore(tmp_path)
    root = await store.append("forked", "req", UserMessage(content="root question"))
    await store.append("forked", "req", AssistantMessage(content="abandoned answer"))
    await store.append("forked", "req", AssistantMessage(content="active answer"), parent=root)
    app = build_app()
    app.agent.runtime.persistence.store = store
    app.restore_session("forked")

    assert [entry.kind for entry in app.transcript.entries] == ["user", "answer"]
    rendered = "\n".join(_rendered(app.transcript, 60))
    assert "root question" in rendered
    assert "active answer" in rendered
    assert "abandoned answer" not in rendered


async def test_use_command_restores_history_and_rejects_missing_session(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("previous", "req", UserMessage(content="saved question"))
    app = build_app()
    app.agent.runtime.persistence.store = store
    harness = _harness(app)

    harness.write("/resume previous")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == "previous"
    assert any(entry.kind == "user" and entry.text == "saved question" for entry in app.transcript.entries)

    harness.write("/resume missing")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == "previous"
    assert any(entry.kind == "notice" and "Unknown session: missing" in entry.text for entry in app.transcript.entries)


async def test_sessions_argument_restores_the_selected_history(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("previous", "req", UserMessage(content="direct selection"))
    app = build_app()
    app.agent.runtime.persistence.store = store
    harness = _harness(app)

    harness.write("/resume previous")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == "previous"
    assert any(entry.kind == "user" and entry.text == "direct selection" for entry in app.transcript.entries)


def _read_totals_from(app, store) -> None:
    """Point the shell's client at the store a test wrote, which is where the panel reads each session's totals."""
    app.agent.runtime.config.store = store.root
    app.agent.runtime.config.workspace = store.workspace


async def test_sessions_command_opens_a_panel_with_titles_and_ages(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("alpha-1", "req", UserMessage(content="hi"))
    await store.append("beta-2", "req", UserMessage(content="hi"))
    await store.set_title("alpha-1", "Fix the parser crash")
    app = build_app()
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    app.agent.runtime.persistence.store = store
    _read_totals_from(app, store)
    app.app.resize(110, 14)  # wide enough for every column: the default 60 gives up the right-hand ones
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    page = _sessions_page(app)
    text = harness.render().text
    assert page.rect.bottom == app.app.height
    # The panel asks for 16 rows; a 14-row screen caps it rather than pushing the title off the top.
    assert page.rect.y == 0 and page.rect.height == 14
    assert "Sessions" in text and "Search" in text
    assert "Fix the parser crash" in text
    assert text.count("just now") == 2
    # A session without a title reads as New session but still shows its id.
    assert "beta-2" in text
    assert "Entries" in text and "Cached" in text
    assert [item.value for item in page.list.items] == ["beta-2", "alpha-1"]

    harness.press("down")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == "alpha-1"
    assert app.app.screens.top.name != "page"
    # Resuming a session puts its stored title, not its id, in the header.
    assert "Fix the parser crash" in app._header_left().text
    assert app.app.title() == "◈ zettcode · Fix the parser crash"


async def test_sessions_panel_in_a_narrow_terminal_gives_up_right_hand_columns_then_cuts_the_title(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("alpha-1", "req", UserMessage(content="hi"))
    await store.set_title("alpha-1", "Fix the parser crash")
    app = build_app()  # 60 columns
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    app.agent.runtime.persistence.store = store
    _read_totals_from(app, store)
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    text = harness.render().text

    # The two right-hand columns went first; then the title, which has MIN_TITLE columns left, is cut.
    assert "Updated" in text and "Entries" in text and "Cached" not in text
    assert "Fix the parser c\u2026" in text


async def test_typing_in_the_sessions_panel_narrows_it_and_enter_opens_the_match(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("alpha-1", "req", UserMessage(content="hi"))
    await store.append("beta-2", "req", UserMessage(content="hi"))
    await store.set_title("alpha-1", "Fix the parser crash")
    app = build_app()
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    app.agent.runtime.persistence.store = store
    _read_totals_from(app, store)
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    assert page.query == ""

    assert harness.write("parser"), "the panel takes the typing, not the composer behind it"
    harness.render()

    assert page.query == "parser"
    assert [item.value for item in page.list.items] == ["alpha-1"]
    assert "Esc clear" in harness.render().text

    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == "alpha-1"


async def test_typing_filters_while_the_list_keeps_the_keyboard_and_the_arrows_still_move_it(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("alpha-1", "req", UserMessage(content="hi"))
    await store.append("beta-2", "req", UserMessage(content="hi"))
    await store.set_title("alpha-1", "Parser rewrite")
    await store.set_title("beta-2", "Parser tests")
    app = build_app()
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    app.agent.runtime.persistence.store = store
    _read_totals_from(app, store)
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    harness.write("parser")
    harness.render()
    assert page.query == "parser" and len(page.list.items) == 2

    target = page.list.items[1].value
    harness.press("down")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == target


async def test_up_from_the_first_row_puts_the_caret_in_the_box_and_up_again_wraps_to_the_bottom(tmp_path):
    store = SessionStore(tmp_path)
    for identity in ("one", "two", "three"):
        await store.append(identity, "req", UserMessage(content="hi"))
    app = build_app()
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    app.agent.runtime.persistence.store = store
    _read_totals_from(app, store)
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    assert app.app.focused_widget() is page.list and page.list.selected == 0

    harness.press("up")
    assert app.app.focused_widget() is page and page.focused, "the caret is in the search box"

    harness.press("up")
    assert app.app.focused_widget() is page.list
    assert page.list.selected == len(page.list.items) - 1, "Up in the box wraps round to the bottom row"

    harness.press("down")
    assert app.app.focused_widget() is page

    harness.press("down")
    assert app.app.focused_widget() is page.list and page.list.selected == 0


async def test_enter_in_the_box_opens_the_row_the_list_still_highlights(tmp_path):
    store = SessionStore(tmp_path)
    for identity in ("one", "two", "three"):
        await store.append(identity, "req", UserMessage(content="hi"))
    app = build_app()
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    app.agent.runtime.persistence.store = store
    _read_totals_from(app, store)
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    page.list.select(len(page.list.items) - 1, notify=False)

    harness.press("down")  # the bottom row hands the keyboard back to the box, keeping its row
    assert app.app.focused_widget() is page

    target = page.list.items[-1].value
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == target


async def test_escape_in_the_sessions_panel_clears_the_search_before_closing_it(tmp_path):
    store = SessionStore(tmp_path)
    await store.append("alpha-1", "req", UserMessage(content="hi"))
    await store.append("beta-2", "req", UserMessage(content="hi"))
    app = build_app()
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    app.agent.runtime.persistence.store = store
    _read_totals_from(app, store)
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    harness.write("alpha")

    harness.press("escape")
    harness.render()
    assert page.query == "" and len(page.list.items) == 2
    assert app.app.screens.top.name == "page", "the search was cleared, the panel is still open"

    harness.press("escape")
    harness.render()
    assert app.app.screens.top.name != "page"


async def test_sessions_command_reports_an_empty_store():
    app = build_app()
    harness = _harness(app)

    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.app.screens.top.name == "main"
    assert any("No persisted sessions" in entry.text for entry in app.transcript.entries)


async def test_the_first_reply_names_the_session_in_the_background():
    app = build_app()
    harness = _harness(app)
    calls: list[str] = []

    async def fake_title(session_id: str, *, question: str | None = None) -> str | None:
        del question
        calls.append(session_id)
        return "Fix the parser crash"

    app.agent.title_session = fake_title
    harness.write("please fix the parser")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app._title_task is not None
    await asyncio.wait_for(app._title_task, 2.0)

    assert calls == ["session-0001"]
    # Naming stays out of the transcript: the status line is where the title lands.
    assert not any("Fix the parser crash" in getattr(entry, "text", "") for entry in app.transcript.entries)
    assert "Fix the parser crash" in app._header_left().text
    assert "session-0001" not in app._header_left().text
    assert app.app.title() == "◈ zettcode · Fix the parser crash"


async def test_the_first_user_message_names_the_session_before_the_reply_finishes():
    app = build_app(hold=True)
    harness = _harness(app)
    calls: list[tuple[str, str | None]] = []
    entered = asyncio.Event()

    async def fake_title(session_id: str, *, question: str | None = None) -> str | None:
        calls.append((session_id, question))
        entered.set()
        return "Fix the parser crash"

    app.agent.title_session = fake_title
    harness.write("please fix the parser")
    harness.press("enter")
    await asyncio.wait_for(entered.wait(), 1.0)

    assert calls == [("session-0001", "please fix the parser")]
    assert not app.task.done(), "the title starts while the assistant's reply is still pending"

    app.agent.runtime.client.released.set()
    await asyncio.wait_for(app.task, 2.0)
    assert app._title_task is not None
    await asyncio.wait_for(app._title_task, 2.0)
    assert "Fix the parser crash" in app._header_left().text


async def test_a_slow_title_for_one_session_does_not_block_naming_the_next():
    app = build_app()
    calls: list[tuple[str, str | None]] = []
    entered_a = asyncio.Event()
    release_a = asyncio.Event()

    async def fake_title(session_id: str, *, question: str | None = None) -> str | None:
        calls.append((session_id, question))
        if session_id == "session-0001":
            entered_a.set()
            await release_a.wait()
        return f"Title {session_id[-4:]}"

    app.agent.title_session = fake_title
    app._title_session_later("session-0001", question="first")
    await asyncio.wait_for(entered_a.wait(), 1.0)

    app.client.sessions.new()
    assert app.client.session.id == "session-0002"
    app._title_session_later("session-0002", question="second")
    for _ in range(50):
        if len(calls) >= 2:
            break
        await asyncio.sleep(0.01)

    assert calls == [("session-0001", "first"), ("session-0002", "second")]
    release_a.set()
    await app._stop_title_task()


async def test_an_unnamed_session_reads_as_a_new_session(tmp_path):
    """A fresh session has no title yet, and a blank status line reads like a bug."""
    app = build_app()
    app.agent.runtime.persistence.store = SessionStore(tmp_path)
    harness = _harness(app)

    assert "New session" in app._header_left().text

    harness.write("/title  Fix the parser crash  ")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert "Fix the parser crash" in app._header_left().text
    assert "New session" not in app._header_left().text


def test_the_sessions_panel_names_an_untitled_session():
    now = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
    sessions = [ListedSession("01a1010f", None, now - timedelta(minutes=17), now - timedelta(minutes=17))]

    page = SessionsPage(sessions, on_select=lambda _: None, on_cancel=lambda: None, now=now)

    assert [item.label for item in page.list.items] == ["1. New session"]


def test_the_sessions_panel_numbers_its_rows_and_fills_the_panel():
    now = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
    sessions = [ListedSession(f"01a1010{index}", f"session {index}", now, now) for index in range(12)]
    page = SessionsPage(sessions, on_select=lambda _: None, on_cancel=lambda: None, now=now)

    # Numbers are right-aligned in the width of the widest one, so the titles
    # stay in a single column once the list passes nine.
    assert [item.label for item in page.list.items][:2] == [" 1. session 0", " 2. session 1"]
    assert page.list.items[9].label == "10. session 9"

    # The list fills the panel it is given rather than stopping at six rows: the page's height less its top
    # margin, title, boxed search field, the heading over the figures, a blank row and the footer.
    page.layout(Rect(0, 0, 40, 16))

    assert page.list.rect.height == 7


async def test_the_status_line_mirrors_the_usage_extension():
    app = build_app()
    app.app.resize(200, 14)
    payload = UsageSnapshot(
        input_tokens=22_000,
        output_tokens=600,
        cache_read_tokens=17_000,
        seconds=6.0,
        requests=2,
        context_tokens=64_000,  # half of the 128k window the fake model declares
    ).to_payload()

    await app.projector.dispatch(
        AgentEvent(
            type=AgentEventType.CUSTOM,
            session_id="session-0001",
            name=USAGE_EVENT_NAME,
            payload=payload,
        )
    )

    status = app._status_left().text
    assert "\u219122.0k \u2193600" in status
    assert "77.3% cached" in status
    assert "100 tok/s" in status
    assert "\u00b7 ctx 50.0%" in status


async def test_resuming_a_session_restores_its_token_totals(tmp_path):
    store = SessionStore(tmp_path)
    started = datetime.now(timezone.utc)
    finished = started + timedelta(seconds=2)
    timing = MessageTiming(
        started_at=started,
        completed_at=finished,
        duration_ns=2_000_000_000,
        content_started_at=started,
        content_completed_at=finished,
        content_duration_ns=2_000_000_000,
    )
    await store.append(
        "previous",
        "req",
        AssistantMessage(content="stored answer"),
        timing=timing,
        usage=ModelUsage(input_tokens=10_000, output_tokens=500, cache_read_tokens=8_000),
    )
    app = build_app()
    app.app.resize(200, 14)
    app.agent.runtime.persistence.store = store
    harness = _harness(app)

    harness.write("/resume previous")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    status = app._status_left().text
    assert "\u219110.0k \u2193500" in status
    assert "80.0% cached" in status
    assert "250 tok/s" in status


async def test_a_new_session_starts_the_token_totals_over():
    app = build_app()
    app._usage = UsageSnapshot(input_tokens=900, output_tokens=90, seconds=3.0, requests=1)
    harness = _harness(app)

    harness.write("/new")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id != "session-0001"
    assert "\u2191" not in app._status_left().text


def test_a_segment_that_raises_is_dropped_for_that_frame_only():
    """A failing builder loses its frame, not its slot: the neighbours still paint."""
    calls: list[int] = []

    def sometimes(context: ShellContext) -> str:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("nope")
        return "recovered"

    def stable(context: ShellContext) -> str:
        return "still here"

    plugins = rows_and_commands(extra=(("status", "left", sometimes), ("status", "left", stable)))
    app = build_app(plugins=plugins)

    first = app._status_left().text
    assert "still here" in first
    assert "recovered" not in first

    second = app._status_left().text
    assert "recovered" in second
    assert "still here" in second


def test_a_command_result_is_applied_in_order():
    """Message, then toast, then page: a page never covers its own announcement."""
    app = build_app()
    pushed: list[str] = []
    original = app.app.push_screen
    app.app.push_screen = lambda screen: (pushed.append(screen.name), original(screen))[1]  # type: ignore[method-assign]

    app._apply_result(CommandResult(message="the note", notification="saved", widget=Text("page")))

    assert pushed == ["toast", "page"]
    assert any(entry.kind == "message" and entry.text == "the note" for entry in app.transcript.entries)


async def test_a_command_reports_through_its_context_while_it_runs():
    """``context.ui`` writes land during the command, not in its result."""
    app = build_app()
    harness = _harness(app)

    async def noisy(context: CommandContext) -> CommandResult:
        context.ui.markdown("### working")
        context.ui.error("it broke")
        context.ui.notify("done", level="success")
        return CommandResult()

    app.commands = (*app.commands, Command("/noisy", "report as it goes", "app", noisy))
    harness.write("/noisy")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    # Nothing came back in the result, so these rows can only have been written
    # by the handler itself.
    rows = [(entry.kind, getattr(entry, "text", "")) for entry in app.transcript.entries]
    assert ("message", "### working") in rows
    assert ("notice", "it broke") in rows
    assert any(isinstance(widget, Toast) for screen in app.app.screens for widget in walk(screen.widget))


def _harness(app: ZettCodeApp) -> Harness:
    return Harness(app=app.app)


async def _settle_escape() -> None:
    """Let Escape's cancel reach the task, then let the turn's cleanup finish."""
    for _ in range(10):
        await asyncio.sleep(0)


def _rendered(transcript: Transcript, width: int) -> list[str]:
    source = TranscriptSource(transcript, theme=DARK)
    return [source.line(index, width).text for index in range(source.count(width))]


async def test_the_copy_listener_survives_the_swap_into_the_boot_frame(tmp_path):
    """The launch that runs is the boot frame's app, so the listener must move to it.

    `cli.launch` paints a placeholder `TuiApp`, then hands the shell's tree to it.
    A listener installed on the app the shell *built* is installed on an app nobody
    runs: the copy is handled by the placeholder, so the flash never fired in the
    real shell while every test — which builds the app directly — passed.
    """
    config = ZettCodeConfig(
        workspace=tmp_path,
        models=(ModelConfig(model="m", token="t"),),
        store=tmp_path / "sessions",
        plugins_enabled=False,
        skills_enabled=False,
        mcp_enabled=False,
    )
    app = ZettCodeApp(TerminalAgent.preview(config), auto_theme=False)
    boot = TuiApp(boot_tree(tmp_path.resolve()), theme=DARK, auto_theme=True, width=100, height=30)
    boot.mount()
    app.adopt(boot)
    harness = Harness(app=boot)
    harness.render()

    written: list[str] = []
    boot.set_copy_handler(written.append)  # what the runner does, last
    boot.copy("six chars")

    assert written == ["six chars"], "the system clipboard still gets the text"
    assert app._flash_text() == "copied 9 chars to clipboard"
    assert "copied 9 chars to clipboard" in harness.render().text, "and the row says it"


async def test_the_runners_clipboard_writer_does_not_silence_the_flash():
    """The regression that made the flash invisible in the real shell.

    `TerminalRunner.run` installs the writer that reaches the system clipboard
    when it starts, which is after the shell installed its own sink — and a
    handler that replaced rather than chained left the shell mute. The harness
    has no runner, so only a test that installs one the same way catches it.
    """
    app = build_app()
    copied: list[str] = []

    app.app.set_copy_handler(copied.append)  # what the runner does, after the fact
    app.app.copy("six chars")

    assert copied == ["six chars"], "the system clipboard still gets the text"
    assert app._flash_text() == "copied 9 chars to clipboard"


async def test_every_copy_says_so_in_the_row_above_the_composer():
    """A copy is announced wherever it came from, on the row above the composer.

    The path a reader uses most is a drag: select, release, copied. The first
    version of this announced only Ctrl-C, so dragging — the way the guide
    teaches — copied silently. Both go through the host, and the host tells the
    shell.
    """
    app = build_app()
    harness = _harness(app)
    for index in range(40):
        app.transcript.notice(f"line {index}")
    harness.render()
    view = app.view
    target = next(
        index for index in range(view.line_count()) if view.source.line(index, view.line_width).text.strip() == "line 3"
    )
    view.scroll_to(target)
    harness.render()

    # The drag itself: down, release, copied.
    harness.mouse_down(view.rect.x + 2, view.rect.y)
    harness.mouse_up(view.rect.x + 8, view.rect.y)

    message = "copied 6 chars to clipboard"
    lines = harness.render().text.splitlines()
    row = next((line for line in lines if message in line), None)
    assert row is not None, f"the drag said nothing: {lines[-4:]}"
    width = len(lines[0])
    padding = len(row) - len(row.lstrip())
    assert abs(padding - (width - len(message)) // 2) <= 1, f"centred: {padding} of {width}"
    assert app.flash_line.rect.y == app.composer.rect.y - 1, "on the row the composer sits under"
    painted = [
        span
        for spans in harness.render().styled[app.flash_line.rect.y : app.flash_line.rect.y + 1]
        for span in spans
        if message in span.text
    ]
    assert painted, "the frame paints the message"
    assert painted[0].style.background == app.app.theme.selection, (
        "on the emphasis fill, where the muted grey hints would not be noticed"
    )

    # And the key, with a selection of its own.
    app.flash("", seconds=0.0)
    harness.mouse_down(view.rect.x + 2, view.rect.y)
    harness.mouse_up(view.rect.x + 8, view.rect.y)
    harness.press("ctrl_c")
    assert app._flash_text() == message, "Ctrl-C copies through the same door"

    app.flash("gone", seconds=0.0)
    assert "gone" not in harness.render().text, "a flash with no time left is not drawn"


async def test_copy_confirmation_is_visible_over_a_full_screen_reader(monkeypatch):
    from zettcode.tui import ListPage, Screen

    app = build_app()
    drive = _harness(app)
    page = ListPage([], title="Read-only snapshot", footer="Esc back", on_cancel=app.close_page)
    screen = app.app.push_screen(Screen(page, name="history", modal=True))
    written: list[str] = []
    app.app.set_copy_handler(written.append)
    assert "Esc back" in drive.text()
    app.app.copy("saved text")
    frame = drive.render()
    assert written == ["saved text"] and app.app.screens.top is screen
    assert "Read-only snapshot" in frame.text
    assert frame.text.splitlines()[-1].strip() == "✓ copied 10 chars to clipboard"
    assert any(
        "copied 10 chars to clipboard" in span.text and span.style.background == app.app.theme.selection
        for span in frame.styled[-1]
    )
    monkeypatch.setattr("zettcode.app.ui.app.monotonic", lambda: float("inf"))
    assert drive.text().splitlines()[-1].strip() == "Esc back"
    assert drive.press("escape")
    assert app.app.screens.top is app.app.screens.base
    assert "copied 10 chars to clipboard" not in drive.text()


# -- resuming behind the interface -----------------------------------------------


async def _seeded_app(tmp_path, turns: int = 30) -> ZettCodeApp:
    """Return an app whose store holds a session called ``previous`` of ``turns`` turns."""
    store = SessionStore(tmp_path)
    for turn in range(turns):
        await store.append("previous", f"r{turn}", UserMessage(content=f"question {turn}"))
        await store.append(
            "previous",
            f"r{turn}",
            AssistantMessage(content=f"answer {turn}"),
            usage=ModelUsage(input_tokens=1_000, output_tokens=10),
        )
    app = build_app()
    app.agent.runtime.persistence.store = store
    app.agent.runtime.persistence.sessions = await store.list_sessions()
    return app


@pytest.mark.parametrize("installed", [True, False])
async def test_resume_foreground_from_mixed_picker_and_return_to_native(tmp_path, monkeypatch, installed):
    from zettcode.harness import AssistantText, Capabilities, Conversation, Harness, HarnessDescriptor, Prompt, TurnEnd
    from zettcode.sdk import external_session
    from zettcode.sdk.external_session import ForegroundSession
    from zettcode.sdk.harnesses import ExternalBackend

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = await _seeded_app(tmp_path / "native", turns=1)
    harness = _harness(app)
    workspace = app.client.workspace
    session_id = "00112233-4455-6677-8899-aabbccddeeff"
    daemon_id = "00112233-4455-6677-8899-aabbccddeeee"
    journal = external_session._journal(workspace, session_id)
    journal.initialize(session_id, "scripted", "fixed", foreground=True)
    journal.set_resume_handle("saved-vendor-handle")
    turn = journal.begin(Prompt("previous external question"), sender="User", via="user", group=None)
    journal.append(turn, "end", text="previous external answer")
    daemon = external_session._journal(workspace, daemon_id)
    daemon.initialize(daemon_id, "scripted", "fixed")
    calls = []

    class ScriptedConversation(Conversation):
        resume_handle = "saved-vendor-handle"

        async def turn(self, prompt):
            calls.append(prompt.text)
            yield AssistantText("fresh external reply")
            yield TurnEnd()

    class ScriptedHarness(Harness):
        id = "scripted"
        title = "Scripted"
        capabilities = Capabilities(resume=True, select_model=True)

        @asynccontextmanager
        async def open(self, options):
            calls.append((options.model, options.resuming, options.resume_handle))
            yield ScriptedConversation()

    def load():
        calls.append("load")
        return ScriptedHarness()

    descriptor = HarnessDescriptor("scripted", "Scripted", ScriptedHarness.capabilities)
    backends = {"scripted": ExternalBackend(descriptor, load)} if installed else {}
    monkeypatch.setattr(external_session, "external_backends", lambda: backends)

    async def submit(line):
        assert app.submit(line)
        await asyncio.wait_for(app.task, 2)

    await submit("/resume")
    page = _sessions_page(app)
    assert {item.value for item in page.list.items} == {"previous", session_id}
    assert any("scripted" in item.label for item in page.list.items if item.value == session_id)
    harness.render()
    page.list.select(next(index for index, item in enumerate(page.list.items) if item.value == session_id))
    harness.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert not calls
    assert not app.native_session_visible
    assert app._foreground_session == ForegroundSession.read(workspace, session_id)
    assert [entry.text for entry in app.transcript.entries] == [
        "previous external question",
        "previous external answer",
    ]
    assert app.submit("/compact") is False
    assert app.submit("/continue") is False
    await submit("/resume missing")
    assert not app.native_session_visible
    await submit(f"/resume {session_id}")
    assert not calls
    await submit("next question")
    assert not app.agent.runtime.client.models
    if installed:
        assert calls == ["load", ("fixed", True, "saved-vendor-handle"), "next question"]
        assert any(entry.text == "fresh external reply" for entry in app.transcript.entries)
    else:
        assert not calls
        assert any("Unknown external harness: scripted" in entry.text for entry in app.transcript.entries)
    await submit("/resume")
    page = _sessions_page(app)
    harness.render()
    page.list.select(next(index for index, item in enumerate(page.list.items) if item.value == "previous"))
    harness.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert app.native_session_visible
    assert app._foreground_session is None
    assert app.client.session.id == "previous"
    assert any(entry.text == "answer 0" for entry in app.transcript.entries)
    await submit("back to native")
    assert app.agent.runtime.client.models


async def _approval_vendor(app, tmp_path, monkeypatch, capability, script):
    from zettcode.app.ui.foreground import ForegroundChoice
    from zettcode.harness import Capabilities, Conversation, Harness, HarnessDescriptor, TurnEnd
    from zettcode.sdk import external_session
    from zettcode.sdk.external_session import ForegroundSession
    from zettcode.sdk.harnesses import ExternalBackend

    opened = []

    class VendorTurn(Conversation):
        resume_handle = "opaque-vendor-state"

        async def turn(self, prompt):
            opening = opened[-1]
            await script(opening)
            yield TurnEnd()
            if opening.request_approval is not None:
                from zettcode.harness import ApprovalDecision, ApprovalRequest

                late = ApprovalRequest(opening.session_id, "after-terminal", "Late request", "No longer active")
                assert await opening.request_approval(late) is ApprovalDecision.DENY

    class Vendor(Harness):
        id = "approval-test"
        title = "Synthetic vendor"
        capabilities = Capabilities(resume=True, select_model=True, foreground_approval=capability)

        @asynccontextmanager
        async def open(self, options):
            opened.append(options)
            yield VendorTurn()

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    vendor = Vendor()
    descriptor = HarnessDescriptor(vendor.id, vendor.title, vendor.capabilities)
    backend = ExternalBackend(descriptor, lambda: vendor)
    monkeypatch.setattr(external_session, "external_backends", lambda: {vendor.id: backend})
    app._foreground_session = ForegroundSession.create(app.client.workspace, vendor.id, "model")
    app._foreground_choice = ForegroundChoice(vendor.id, vendor.title, "model", "Model")
    return opened


async def _vendor_page(app):
    async def find():
        while app.app.screens.top.name != "page":
            await asyncio.sleep(0)
        return _presented_page(app)

    return await asyncio.wait_for(find(), 2)


def _review_scope(drive: Harness, page: ListPage) -> None:
    """Page through a compact approval until it has painted every scope row.

    The panel is anchored over the conversation rather than covering it, so a
    scope longer than the panel is read a page at a time; the gate refuses a
    positive answer until the last row has been on screen.
    """
    drive.render()
    for _ in range(len(page.rows) + 4):
        if page.ready:
            return
        drive.press("page_down")
        drive.render()
    raise AssertionError("the approval scope was never painted in full")


async def test_foreground_harness_approval_is_scoped_to_the_visible_request(tmp_path, monkeypatch):
    from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest

    app = build_app()
    app.app.begin_painting()
    drive = _harness(app)
    app.app.resize(100, 24)
    decisions = []
    callbacks = []

    async def script(opening):
        ask = opening.request_approval
        assert ask is not None
        sid = opening.session_id
        # Wraps to more rows than the old bottom strip, but fits on the full screen.
        details = "scope\nexact\x1b " + "review " * 144 + "end of scope"
        request = ApprovalRequest(sid, "same-id", "Review item", details, "project", "requested")
        decisions.append(await ask(ApprovalRequest("some-other-session", "same-id", "Not this session", "invalid")))
        if opening.resuming:
            decisions.append(await callbacks[0](request))  # The old connection cannot even ask on a new one.
        callbacks.append(ask)
        decisions.append(await ask(request))
        decisions.append(await ask(request))  # A duplicated ID must not show a new panel.

    original_permission = app.client.permission
    opened = await _approval_vendor(app, tmp_path, monkeypatch, ApprovalCapability.FULL, script)
    assert app.submit("request a synthetic action")
    page = await _vendor_page(app)
    text = drive.render().text
    for shown in (
        "Synthetic vendor · Approve escalation?",
        "Action: Review item",
        r"Details: scope\nexact\x1b",
        "Deny",
        "Allow once",
        "Full access",
    ):
        assert shown in text
    # The panel sits at the bottom edge rather than covering the shell: the tail
    # of this scope is one page down, and the conversation stays above it.
    assert page.rect.bottom == app.app.height and page.rect.height < app.app.height
    assert "end of scope" not in text
    assert decisions == [ApprovalDecision.DENY]
    drive.press("down")
    drive.press("down")
    drive.press("enter")  # Full access before the scope is reviewed does nothing.
    assert not app.task.done()
    _review_scope(drive, page)
    text = drive.render().text
    for shown in ("end of scope", "Directory: project", "Reason: requested"):
        assert shown in text
    drive.press("enter")
    drive.press("enter", repeat=True)  # An input burst cannot decide before the confirmation paints.
    assert not app.task.done()
    assert "Confirm Full access?" in drive.text()
    drive.press("enter")  # Deny is selected by default on the visible confirmation.
    await asyncio.wait_for(app.task, 2)
    assert decisions == [ApprovalDecision.DENY] * 3

    assert app.submit("explicitly confirm")
    confirm = await _vendor_page(app)
    assert confirm is not page and opened[-1].resuming
    page.list.on_select(page.list.items[1])  # Old widget's answer cannot answer the new request.
    drive.render()
    _review_scope(drive, confirm)
    drive.press("up")
    drive.press("enter")
    text = drive.render().text
    assert "Confirm Full access?" in text and "all future actions on this connection" in text
    assert "Never carried on resume" in text
    _review_scope(drive, confirm)  # The confirmation starts its own full review.
    drive.press("down")
    drive.press("enter")
    assert not app.task.done()
    drive.write("F")
    await asyncio.wait_for(app.task, 2)
    assert decisions[-4:] == [
        ApprovalDecision.DENY,
        ApprovalDecision.DENY,
        ApprovalDecision.FULL,
        ApprovalDecision.DENY,
    ]

    assert app.submit("resume once more")
    resumed = await _vendor_page(app)
    assert opened[-1].resuming
    assert "Approve escalation?" in drive.render().text
    _review_scope(drive, resumed)
    drive.press("down")
    drive.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert decisions[-4:] == [
        ApprovalDecision.DENY,
        ApprovalDecision.DENY,
        ApprovalDecision.ALLOW_ONCE,
        ApprovalDecision.DENY,
    ]
    assert app.client.permission == original_permission
    assert not app.agent.runtime.client.agent.emitted
    assert {item.kind for item in app._foreground_session.history().events} == {"user", "end"}


async def test_foreground_approval_requires_every_scope_row_to_be_painted(tmp_path, monkeypatch):
    from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest

    app = build_app()
    app.app.begin_painting()
    drive = _harness(app)
    drive.resize(65, 11)
    decisions = []

    async def script(opening):
        ask = opening.request_approval
        assert ask is not None
        details = "scope " * 140 + "End of exact scope"
        decisions.append(await ask(ApprovalRequest(opening.session_id, "long", "Review", details)))

    await _approval_vendor(app, tmp_path, monkeypatch, ApprovalCapability.ONCE, script)
    assert app.submit("review a long synthetic request")
    page = await _vendor_page(app)
    assert "Read all to allow" in drive.text()
    drive.press("down")
    for _ in range(20):
        drive.press("page_down", repeat=True)
    drive.press("enter")  # A key burst cannot skip or approve a part not yet painted.
    assert not decisions and "Read all to allow" in drive.text()
    assert "End of exact scope" not in drive.text()
    for _ in range(20):
        frame = drive.text()
        if "Read all to allow" not in frame:
            break
        drive.press("page_down")
    assert "exact scope" in frame and "Read all to allow" not in frame
    drive.resize(60, 11)
    assert "Read all to allow" in drive.text()  # Rewrapped scope is reviewed from the start.
    drive.press("enter")
    assert not decisions
    for _ in range(20):
        if "Read all to allow" not in drive.text():
            break
        drive.press("page_down")
    assert page.ready
    drive.press("page_up")
    drive.text()
    drive.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert decisions == [ApprovalDecision.ALLOW_ONCE]


async def test_inbox_opens_during_foreground_turn_and_approval_cannot_displace_it(tmp_path, monkeypatch):
    from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest

    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    app = build_app()
    drive = _harness(app)
    app.app.begin_painting()
    ready = asyncio.Event()
    decisions = []

    async def script(opening):
        await ready.wait()
        decisions.append(
            await opening.request_approval(ApprovalRequest(opening.session_id, "only", "Review item", "secret scope"))
        )

    await _approval_vendor(app, tmp_path, monkeypatch, ApprovalCapability.ONCE, script)
    assert app.submit("request a synthetic action")
    turn = app.task
    app._open_needs_you(tab="pending")
    await asyncio.sleep(0)
    assert app.task is turn and not turn.done()
    inbox = app.app.screens.top.widget
    assert "Pending" in drive.render().text and "History" in drive.render().text

    ready.set()
    await asyncio.wait_for(turn, 2)
    assert decisions == [ApprovalDecision.DENY]
    assert app.app.screens.top.widget is inbox
    drive.press("escape")
    assert any("approval denied because another panel is open" in entry.text for entry in app.transcript.entries)
    assert "secret scope" not in drive.render().text


async def test_a_delayed_tree_does_not_cover_a_pending_foreground_approval(tmp_path, monkeypatch):
    import threading

    from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
    from zettcode.sdk import session_tree

    app = build_app()
    app.app.begin_painting()
    drive = _harness(app)
    read_started = asyncio.Event()
    finish_read = threading.Event()
    loop = asyncio.get_running_loop()
    decisions = []

    def read_tree(**kwargs):
        assert kwargs["current_id"] == app.foreground_session.id
        loop.call_soon_threadsafe(read_started.set)
        assert finish_read.wait(2)
        return session_tree.project_tree(())

    async def script(opening):
        await read_started.wait()
        decisions.append(
            await opening.request_approval(ApprovalRequest(opening.session_id, "only", "Review item", "scope"))
        )

    monkeypatch.setattr(session_tree, "read_session_tree", read_tree)
    await _approval_vendor(app, tmp_path, monkeypatch, ApprovalCapability.ONCE, script)
    assert app.submit("request a synthetic action")
    turn = app.task
    try:
        assert app.submit("/tree")
        approval = await _vendor_page(app)
        finish_read.set()
        await asyncio.wait_for(asyncio.gather(*app._now_tasks), 2)
        assert _presented_page(app) is approval and not decisions
        drive.press("escape")
        await asyncio.wait_for(turn, 2)
        assert decisions == [ApprovalDecision.DENY]
    finally:
        finish_read.set()


async def test_codex_approval_escape_wins_over_enter_in_the_same_input_burst():
    from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest

    app = build_app()
    drive = _harness(app)
    app.app.begin_painting()
    decision = asyncio.create_task(
        app._foreground_approval(
            "Codex",
            ApprovalRequest("session", "request", "Review item", "Command: synthetic\nAccess: workspace"),
            ApprovalCapability.ONCE,
            is_current=lambda: True,
            codex=True,
        )
    )
    page = await _vendor_page(app)
    frame = drive.render().text
    assert "Command: synthetic" in frame
    assert "Full access" not in frame
    if "Access: workspace" not in frame:
        drive.press("page_down")
        assert "Access: workspace" in drive.render().text
    assert page.ready
    page.list.select(1)
    drive.press("enter")
    drive.press("escape")
    assert await asyncio.wait_for(decision, 2) is ApprovalDecision.DENY
    assert app.app.screens.top is app.app.screens.base


@pytest.mark.parametrize("outcome", ["escape", "ctrl-c", "close", "cancel", "timeout", "headless", "resize"])
async def test_foreground_harness_approval_fails_closed(tmp_path, monkeypatch, outcome):
    from zettcode.harness import ApprovalCapability, ApprovalDecision, ApprovalRequest
    from zettcode.sdk import external_session

    app = build_app()
    drive = _harness(app)
    decisions = []

    async def script(opening):
        ask = opening.request_approval
        if outcome == "headless":
            assert ask is None
            return
        assert ask is not None
        decisions.append(await ask(ApprovalRequest(opening.session_id, "only", "Review item", "scope")))

    if outcome != "headless":
        app.app.begin_painting()
    if outcome == "timeout":
        monkeypatch.setattr(external_session, "_APPROVAL_TIMEOUT", 0)
    await _approval_vendor(app, tmp_path, monkeypatch, ApprovalCapability.ONCE, script)
    assert app.submit("request a synthetic action")
    if outcome not in {"headless", "timeout"}:
        page = await _vendor_page(app)
        assert "Full access" not in drive.render().text
        if outcome == "cancel":
            app.task.cancel()
        elif outcome == "escape":
            drive.press("escape")
        elif outcome == "ctrl-c":
            drive.press("ctrl_c")
        elif outcome == "close":
            app.app.close()
        elif outcome == "resize":
            page.list.select(1)
            app.app.resize(15, 8)
            drive.press("enter")  # The old selected row is no longer visible.
            assert not app.task.done()
            drive.press("escape")
    await asyncio.wait_for(app.task, 2)
    assert decisions == ([] if outcome in {"cancel", "headless"} else [ApprovalDecision.DENY])
    assert app.app.screens.top is app.app.screens.base


@pytest.mark.parametrize("outcome", ["answer", "escape", "ctrl-c", "close", "cancel", "timeout", "busy", "headless"])
async def test_foreground_harness_question_batch_stays_local(tmp_path, monkeypatch, outcome):
    from zettcode.app.ui.foreground import ForegroundChoice
    from zettcode.app.ui.widgets.live_question_page import LiveQuestionPage
    from zettcode.harness import (
        Capabilities,
        Conversation,
        HarnessDescriptor,
        QuestionOption,
        QuestionRequest,
        TurnEnd,
        UserQuestion,
    )
    from zettcode.harness import Harness as ExternalHarness
    from zettcode.sdk import external_session
    from zettcode.sdk.external_session import ForegroundSession
    from zettcode.sdk.harnesses import ExternalBackend

    inbox_db = tmp_path / "inbox.sqlite3"
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(inbox_db))
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    if outcome != "headless":
        app.app.begin_painting()
    drive = _harness(app)
    app.app.resize(100, 24)
    gate = asyncio.Event()
    answers = []
    question = "Which release?\n" + "More context.\n" * 28 + "End of question."
    options = (QuestionOption("alpha", "Exact first option"), QuestionOption("beta", "Exact second option"))
    questions = (
        UserQuestion("Release", question, options),
        UserQuestion("Includes", "Which includes?", (*options, QuestionOption("gamma")), True),
        UserQuestion("Details", "Anything else?", options),
    )

    class VendorTurn(Conversation):
        resume_handle = "opaque-vendor-state"

        def __init__(self, opening):
            self.opening = opening

        async def turn(self, prompt):
            await gate.wait()
            ask = self.opening.request_question
            if outcome == "headless":
                assert ask is None
            else:
                assert ask is not None
                answers.append(await ask(QuestionRequest(self.opening.session_id, "questions", questions)))
            yield TurnEnd()

    class Vendor(ExternalHarness):
        id = "question-test"
        title = "Synthetic vendor"
        capabilities = Capabilities(resume=True, select_model=True, user_questions=True)

        @asynccontextmanager
        async def open(self, options):
            yield VendorTurn(options)

    async def visible(previous=None):
        async def find():
            while True:
                for page in walk(app.app.screens.top.widget):
                    if isinstance(page, LiveQuestionPage) and page is not previous:
                        return page
                await asyncio.sleep(0)

        return await asyncio.wait_for(find(), 2)

    vendor = Vendor()
    descriptor = HarnessDescriptor(vendor.id, vendor.title, vendor.capabilities)
    monkeypatch.setattr(external_session, "external_backends", lambda: {vendor.id: ExternalBackend(descriptor, Vendor)})
    app._foreground_choice = ForegroundChoice(vendor.id, vendor.title, "model", "Model")
    session = app._foreground_session = ForegroundSession.create(app.client.workspace, vendor.id, "model")
    permission = app.client.permission
    if outcome == "timeout":
        monkeypatch.setattr(external_session, "_QUESTION_TIMEOUT", 0.05)
    assert app.submit("ask the vendor")
    if outcome == "busy":
        drive.resize(72, 18)
        app._open_needs_you(tab="pending")
        await asyncio.sleep(0)
        inbox = app.app.screens.top.widget
    gate.set()
    if outcome not in {"headless", "busy"}:
        first = await visible()
        drive.press("enter")  # A burst of keys cannot send an unpainted question.
        frame = drive.render()
        assert "Synthetic vendor · Question 1/3" in frame.text
        assert "ask the vendor" in "\n".join(frame.lines[: first.rect.y])
        assert app.app.screens.top.modal and first.rect.bottom == frame.height
        for _ in range(15):
            if "Exact second option" in drive.render().text:
                break
            drive.press("page_down")
        assert "End of question." in drive.render().text
        assert "Exact second option" in drive.render().text
        assert app.submit("/help") is False
        assert not app._choices and not inbox_db.exists()
        if outcome != "timeout":
            drive.press("down")
            drive.press("enter")
            second = await visible(first)
            first.options.on_select(first.options.items[0])  # A retired page cannot answer the next one.
            assert "Synthetic vendor · Question 2/3" in drive.render().text
            if outcome == "answer":
                drive.press("enter", repeat=True)
                drive.write(" ")
                drive.press("down")
                drive.press("down")
                drive.write(" ")
                drive.press("enter")
                await visible(second)
                assert "Synthetic vendor · Question 3/3" in drive.render().text
                drive.press("tab")
                drive.paste("  beta, literally  ")
                drive.press("enter")
            elif outcome == "close":
                app.app.close()
            elif outcome == "cancel":
                app.task.cancel()
            else:
                drive.press("escape" if outcome == "escape" else "ctrl_c")
    await asyncio.wait_for(app.task, 2)
    if outcome == "busy":
        assert app.app.screens.top.widget is inbox
        drive.press("escape")
        assert any("another panel is open" in entry.text for entry in app.transcript.entries)
    expected = [((1,), (0, 2), "  beta, literally  ")] if outcome == "answer" else [None]
    assert answers == ([] if outcome in {"cancel", "headless"} else expected)
    assert app.app.screens.top is app.app.screens.base
    assert not app._choices and app.client.permission == permission
    assert not app.agent.runtime.client.agent.emitted
    assert {event.kind for event in session.history().events} <= {"user", "end"}


def _saved_foreground_pages(app, tmp_path, monkeypatch):
    from zettcode.harness import Prompt, ToolCall, ToolOutcome
    from zettcode.sdk import external_session

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr("zettcode.app.ui.sessions.FOREGROUND_REPLAY_LIMIT", 4)
    session_id = "00112233-4455-6677-8899-aabbccddeeff"
    journal = external_session._journal(app.client.workspace, session_id)
    journal.initialize(session_id, "scripted", "fixed", foreground=True)
    turn = journal.begin(Prompt("old question"), sender="User", via="user", group=None)
    journal.append(turn, "end", text="old answer")
    turn = journal.begin(Prompt("recent question"), sender="User", via="user", group=None)
    journal.append_tool(turn, ToolCall("call", "inspect", {"path": "saved"}))
    journal.append_tool(turn, ToolOutcome("call", "\n".join(f"result {i}" for i in range(40))))
    journal.append(turn, "assistant", text="recent answer")
    journal.append(turn, "end", text="recent answer")
    return session_id


async def test_scrolling_foreground_history_orders_pages_and_keeps_the_visible_tool(tmp_path, monkeypatch):
    from zettcode.plugin_api.entries import ToolEntry

    app = await _seeded_app(tmp_path, turns=1)
    session_id = _saved_foreground_pages(app, tmp_path, monkeypatch)
    await app.resume_session(session_id, allow_foreground=True)
    harness = _harness(app)
    harness.render()
    tool = next(row for row in app.transcript.entries if isinstance(row, ToolEntry))
    assert app.transcript.toggle(tool.id)
    harness.render()
    app.view.scroll_to(0)
    harness.press("page_up")
    task = app._foreground_history_task
    assert task is not None
    await asyncio.wait_for(task, 2)
    assert app._foreground_history.older is None
    assert [row.text for row in app.transcript.entries if row.kind in ("user", "answer")] == [
        "old question",
        "old answer",
        "recent question",
        "recent answer",
    ]
    tools = [row for row in app.transcript.entries if isinstance(row, ToolEntry)]
    assert len(tools) == 1 and tools[0].expanded and tools[0].tool == "inspect"
    assert app.view.transcript_source.entry_at(app.view.top, app.view.line_width) is tools[0]
    app.view.scroll_to(0)
    harness.press("page_up")
    assert app._foreground_history_task is None


@pytest.mark.parametrize("leave", ["switch", "close", None])
async def test_foreground_page_in_flight_keeps_live_turn_or_is_discarded(tmp_path, monkeypatch, leave):
    import threading

    from zettcode.harness import AssistantText, TurnEnd
    from zettcode.sdk.external_session import ForegroundSession

    app = await _seeded_app(tmp_path, turns=1)
    session_id = _saved_foreground_pages(app, tmp_path, monkeypatch)
    await app.resume_session(session_id, allow_foreground=True)
    harness = _harness(app)
    harness.render()
    started, release = threading.Event(), threading.Event()
    original = ForegroundSession.history

    def history(self, **kwargs):
        if kwargs.get("before") is not None:
            started.set()
            assert release.wait(2)
        return original(self, **kwargs)

    async def prompt(self, prompt, *, on_event, on_preview=None, on_commands=None, **_kwargs):
        on_event(AssistantText(f"answer to {prompt.text}"))
        return TurnEnd()

    monkeypatch.setattr(ForegroundSession, "history", history)
    monkeypatch.setattr(ForegroundSession, "prompt", prompt)
    app.view.scroll_to(0)
    harness.dispatch(MouseEvent(x=app.view.rect.x, y=app.view.rect.y, action=MouseAction.SCROLL_UP))
    task = app._foreground_history_task
    assert task is not None
    try:
        assert await asyncio.to_thread(started.wait, 2)
        if leave == "switch":
            await app.resume_session("previous", allow_foreground=True)
        elif leave == "close":
            await app.stop_background()
        else:
            for question in ("first live", "second live"):
                assert app.submit(question)
                await asyncio.wait_for(app.task, 2)
    finally:
        release.set()
    await asyncio.gather(task, return_exceptions=True)
    texts = [getattr(row, "text", "") for row in app.transcript.entries]
    if leave is None:
        assert texts.count("old answer") == 1
        for question in ("first live", "second live"):
            assert texts.count(question) == texts.count(f"answer to {question}") == 1
    else:
        assert task.cancelled()
        assert "old answer" not in texts
        assert app.native_session_visible == (leave == "switch")


async def test_resuming_from_the_panel_reads_the_session_off_the_event_loop(tmp_path):
    """The parse and the rebuilding of rows run on a worker, so the interface keeps turning.

    Doing them in the handler held the loop for as long as the session was long: no
    keys, no repaint, no spinner, for the better part of a second on a real one.
    """
    import threading

    app = await _seeded_app(tmp_path)
    loop_thread = threading.get_ident()
    seen: list[int] = []
    real = app.agent.load_session

    def spy(session_id):
        seen.append(threading.get_ident())
        return real(session_id)

    app.agent.load_session = spy
    harness = _harness(app)
    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    harness.render()
    page.list.select(next(index for index, item in enumerate(page.list.items) if item.value == "previous"))

    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert seen and seen[0] != loop_thread, "the file was read and replayed on a worker thread"
    assert app.agent.session_id == "previous"
    assert [entry.kind for entry in app.transcript.entries][-2:] == ["user", "answer"]


async def test_the_loop_keeps_turning_while_a_session_is_being_loaded(tmp_path):
    """Hold the worker still and the loop must still run: that is what off the loop means."""
    import threading

    app = await _seeded_app(tmp_path)
    release = threading.Event()
    real = app.agent.load_session

    def slow(session_id):
        release.wait(5.0)
        return real(session_id)

    app.agent.load_session = slow
    harness = _harness(app)
    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    harness.render()
    page.list.select(next(index for index, item in enumerate(page.list.items) if item.value == "previous"))
    harness.press("enter")

    ticks = 0
    for _ in range(5):
        await asyncio.sleep(0.01)
        ticks += 1
    assert not app.task.done(), "the load is still waiting on the worker"
    assert ticks == 5, "and the loop went on turning"
    assert app._busy and "resume" in (app._note or ""), "the status line says what is happening"
    assert app.agent.session_id != "previous", "nothing is installed until the load is done"

    release.set()
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.session_id == "previous"
    assert not app._busy and app._note is None


async def test_nothing_can_be_submitted_while_a_session_is_loading(tmp_path):
    """A draft sent into the gap would be answered in the conversation that is about to be replaced."""
    import threading

    app = await _seeded_app(tmp_path)
    release = threading.Event()
    real = app.agent.load_session
    app.agent.load_session = lambda session_id: (release.wait(5.0), real(session_id))[1]
    harness = _harness(app)
    harness.write("/resume")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = _sessions_page(app)
    harness.render()
    page.list.select(next(index for index, item in enumerate(page.list.items) if item.value == "previous"))
    harness.press("enter")
    await asyncio.sleep(0.01)

    assert app.submit("/model") is False, "a command is refused while the load runs"

    release.set()
    await asyncio.wait_for(app.task, 2.0)


async def test_a_session_that_cannot_be_read_is_reported_and_leaves_the_conversation_alone(tmp_path):
    app = await _seeded_app(tmp_path)
    app.transcript.notice("from the current session")
    app.select_session("no-such-session")
    await asyncio.wait_for(app.task, 2.0)

    texts = [getattr(entry, "text", "") for entry in app.transcript.entries]
    assert any("Unknown session: no-such-session" in text for text in texts)
    assert "from the current session" in texts
    assert app.agent.session_id != "no-such-session"
    assert not app._busy, "the busy flag is not left up by the failure"


async def test_cancelling_a_resume_installs_nothing(tmp_path):
    """Ctrl-C while the file is being read must not leave half of a session behind."""
    import threading

    app = await _seeded_app(tmp_path)
    release = threading.Event()
    real = app.agent.load_session
    app.agent.load_session = lambda session_id: (release.wait(5.0), real(session_id))[1]
    before = [entry.id for entry in app.transcript.entries]
    app.select_session("previous")
    await asyncio.sleep(0.01)

    app.task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await app.task

    assert app.agent.session_id != "previous"
    assert [entry.id for entry in app.transcript.entries] == before
    assert not app._busy, "the flag comes down however the task ends"


async def test_the_rows_of_a_resumed_session_are_measured_before_the_loop_sees_them(tmp_path, monkeypatch):
    """The worker pays for the first measuring, so the first frame after a resume is a cache hit.

    Laying out a long transcript for the first time is as expensive as parsing it, and
    it used to happen in the frame that followed the swap.
    """
    app = await _seeded_app(tmp_path, turns=40)
    _harness(app).render()  # lay the window out, so the view has the width it will paint at
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    assert app.view.line_width > 1

    drawn: list[int] = []
    for presenter in app.transcript.presenters.presenters:
        real = type(presenter).lines

        def spy(self, entry, *args, _real=real):
            drawn.append(entry.id)
            return _real(self, entry, *args)

        monkeypatch.setattr(type(presenter), "lines", spy)

    app.view.transcript_source.count(app.view.line_width)

    assert drawn == [], "no row is rendered again: the worker's blocks are the ones the view reads"


async def test_a_second_pick_while_one_is_loading_does_not_start_another(tmp_path):
    """Two loads in flight would install in whichever order they happened to finish."""
    import threading

    app = await _seeded_app(tmp_path)
    release = threading.Event()
    loads: list[str] = []
    real = app.agent.load_session

    def slow(session_id):
        loads.append(session_id)
        release.wait(5.0)
        return real(session_id)

    app.agent.load_session = slow
    app.select_session("previous")
    first = app.task
    await asyncio.sleep(0.01)

    app.select_session("previous")
    await asyncio.sleep(0.01)

    assert app.task is first, "the second pick started nothing"
    release.set()
    await asyncio.wait_for(first, 2.0)
    assert loads == ["previous"], "the session was loaded once"


async def test_stopping_the_shell_works_when_the_update_check_was_never_started():
    """A quit must not depend on which background work happened to start.

    The release check is skipped when the update setting is off, so its task was only
    ever created by the path that starts it; a shutdown that read it anyway raised
    `AttributeError` and printed a traceback over the reader's terminal as they left.
    """
    app = build_app()
    object.__setattr__(app.agent.runtime.config, "update_enabled", False)
    app.start_background()

    assert app._update_task is None, "nothing to check, so nothing was started"
    await asyncio.wait_for(app.stop_background(), 2.0)


async def test_stopping_a_shell_that_never_started_its_background_work_is_clean():
    """The launch can be left in the gap between the swap and the frame that starts them.

    The frame that draws the real tree is the one that starts the warm-up, so a reader
    who leaves before it — Ctrl-D as soon as the content appears — shuts down a shell
    whose background work has not begun. Every slot the shutdown drops has to exist by
    then, not only after the work that fills it.
    """
    app = build_app()

    await asyncio.wait_for(app.stop_background(), 2.0)

    assert app._warm is None and app._update_task is None and app._task is None


# -- /fork: carrying a conversation into a session of its own ----------------------


async def test_plugin_operation_reserves_the_slot_and_releases_it_if_cancelled_before_start():
    app = build_app()
    calls = []

    app.run_operation("first", lambda: calls.append("first"))
    task = app.task
    assert app.busy
    app.run_operation("second", lambda: calls.append("second"))
    assert app.task is task
    await _stop(app)
    assert not calls and not app.busy


async def test_cancelling_a_started_plugin_operation_releases_its_slot_once(monkeypatch):
    app = build_app()
    started = asyncio.Event()
    releases = []
    set_busy = app._set_busy

    def track_busy(busy):
        if not busy:
            releases.append(busy)
        set_busy(busy)

    async def operation():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(app, "_set_busy", track_busy)
    app.run_operation("test", operation)
    await asyncio.wait_for(started.wait(), 2.0)
    await _stop(app)
    assert releases == [False] and not app.busy


async def test_failed_plugin_operation_runs_queued_command():
    app = build_app()
    harness = _harness(app)
    gate = asyncio.Event()
    ran = []

    async def queued(context):
        ran.append(context.argument)
        return CommandResult()

    async def failing():
        await gate.wait()
        raise OSError("operation failed")

    app.commands = (*app.commands, Command("/later", "queued", "app", queued, when_busy="queue"))
    app.run_operation("test", failing)
    operation = app.task
    await asyncio.sleep(0)
    harness.write("/later now")
    harness.press("enter")
    assert app._pending == ["/later now"]
    gate.set()
    await operation
    await asyncio.wait_for(app.task, 2.0)
    assert ran == ["now"] and app._pending == []
    assert not app._busy


def _select_rewind(app, identity):
    from zettcode.commands.rewind import select_prompt

    session = app.client.session
    app.run_operation("rewind", lambda: select_prompt(app, session, identity))


async def test_rewind_panel_starts_at_latest_prompt_and_enter_replays_ancestors_with_prefill(tmp_path):
    from zettcode.commands.rewind import RewindPage

    app = await _seeded_app(tmp_path, turns=3)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    nodes = await app.client.session.tree()
    users = [node for node in nodes if node.message and node.message.role == "user"]
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    harness.render()
    assert page.list.current.value == users[-1].id
    assert "question 2" in page.list.items[-1].description
    assert [item.value for item in page.list.items] == [node.id for node in users]
    assert all(not item.disabled for item in page.list.items)
    assert "assistant:" not in harness.render().text
    harness.press("up")
    assert page.list.current.value == users[1].id
    harness.press("enter")
    assert not any(isinstance(widget, RewindPage) for widget in walk(app.app.screens.top.widget))
    await asyncio.wait_for(app.task, 2.0)
    assert app.client.session.id == "previous"
    assert app.composer.text == users[1].message.text
    assert app.agent.runtime.persistence.read("previous").head_id == users[1].parent_id
    texts = [getattr(entry, "text", "") for entry in app.transcript.entries]
    assert "question 0" in texts and "answer 0" in texts
    assert "question 1" not in texts and "answer 2" not in texts
    assert len(await app.client.session.tree()) == len(nodes)
    assert not app._busy and app._note is None

    # Reopen: raw file chronology still includes the abandoned branch.
    app.composer.set_text("")
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    harness.render()
    assert page.list.current.value == users[-1].id
    old = next(index for index, item in enumerate(page.list.items) if item.value == users[-1].id)
    assert not page.list.items[old].disabled
    page.list.select(old)
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.composer.text == "question 2"
    assert "answer 1" in [getattr(entry, "text", "") for entry in app.transcript.entries]

    await app.client.session.rewind(users[-1].id)
    assert app.agent.runtime.persistence.read("previous").head_id == users[-1].id


@pytest.mark.parametrize("side_prompt", ["/btw internal prompt", "recap internal prompt"])
async def test_rewind_side_prompt_is_omitted_and_callback_rejected(tmp_path, side_prompt):
    from zettcode.commands.rewind import RewindPage

    app = await _seeded_app(tmp_path, turns=3)
    await app.agent.runtime.persistence.store.append(
        "previous", "side", UserMessage(content=side_prompt, include_in_messages=False)
    )
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    nodes = await app.client.session.tree()
    side = nodes[-1]
    assert side.message.role == "user" and not side.in_context
    actual = [node for node in nodes if node.in_context and node.message and node.message.role == "user"][-1]
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    harness.render()
    assert page.list.current.value == actual.id
    assert side.id not in [item.value for item in page.list.items]
    assert side_prompt not in harness.render().text
    app.composer.set_text("keep my draft")
    app._queue_follow_up(FollowUp("followup", ("followup",)))
    before = app.agent.runtime.persistence.session_path("previous").read_bytes()
    _select_rewind(app, side.id)
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.runtime.persistence.session_path("previous").read_bytes() == before
    assert app.composer.text == "keep my draft"
    assert app.follow_ups.messages and not app._follow_ups_held
    assert not app._busy
    _select_rewind(app, actual.id)
    await asyncio.wait_for(app.task, 2.0)
    assert app.composer.text == "question 2\n\nkeep my draft\n\nfollowup"
    assert side_prompt not in app.composer.text


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("existing", ["", "unfinished draft", "question 2"])
async def test_rewind_preserves_existing_draft_and_queued_or_held_followups(tmp_path, held, existing):
    app = await _seeded_app(tmp_path, turns=3)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    users = [node for node in await app.client.session.tree() if node.message and node.message.role == "user"]
    app.composer.set_text(existing)
    app._queue_follow_up(FollowUp("first follow-up", ("first follow-up",)))
    app._queue_follow_up(FollowUp("second follow-up", ("second follow-up",)))
    if held:
        app._settle_queues(False, turn=True)
    assert app._follow_ups_held is held
    _select_rewind(app, users[-1].id)
    await asyncio.wait_for(app.task, 2.0)
    expected = "question 2"
    if existing and existing != expected:
        expected += "\n\n" + existing
    assert app.composer.text == expected + "\n\nfirst follow-up\n\nsecond follow-up"
    assert app.follow_ups.messages == ()
    assert not app._busy


async def test_rewind_tool_rows_omitted_and_callbacks_rejected(tmp_path):
    from zett_agent.messages import ToolCall

    from zettcode.commands.rewind import RewindPage

    app = await _seeded_app(tmp_path, turns=1)
    store = app.agent.runtime.persistence.store
    await store.append(
        "previous",
        "r",
        AssistantMessage(
            tool_calls=[ToolCall(id="one", name="read", arguments={}), ToolCall(id="two", name="read", arguments={})]
        ),
    )
    await store.append("previous", "r", ToolMessage(tool_call_id="one", name="read", content="first"))
    await store.append("previous", "r", ToolMessage(tool_call_id="two", name="read", content="second"))
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    nodes = await app.client.session.tree()
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    assert page.list.current.value == nodes[0].id
    assert [item.value for item in page.list.items] == [nodes[0].id]
    screen = harness.render().text
    assert "assistant:" not in screen and "tool:" not in screen
    app.composer.set_text("keep draft")
    app._queue_follow_up(FollowUp("followup", ("followup",)))
    before = store.session_path("previous").read_bytes()
    for node in nodes[1:]:
        _select_rewind(app, node.id)
        await asyncio.wait_for(app.task, 2.0)
        assert store.session_path("previous").read_bytes() == before
        assert app.composer.text == "keep draft" and not app._busy
        assert app.follow_ups.messages and not app._follow_ups_held
    assert any("Only conversation user prompts" in getattr(entry, "text", "") for entry in app.transcript.entries)


@pytest.mark.parametrize("role", ["system", "agent"])
async def test_rewind_instruction_callback_rejected_without_mutation(tmp_path, role):
    from zett_agent.messages import AgentMessage, SystemMessage

    app = await _seeded_app(tmp_path, turns=1)
    store = app.agent.runtime.persistence.store
    message_type = SystemMessage if role == "system" else AgentMessage
    identity = await store.append("previous", "r", message_type(content="internal instructions"))
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    app.composer.set_text("keep draft")
    app._queue_follow_up(FollowUp("followup", ("followup",)))
    before = store.session_path("previous").read_bytes()
    _select_rewind(app, identity)
    await asyncio.wait_for(app.task, 2.0)
    assert store.session_path("previous").read_bytes() == before
    assert app.composer.text == "keep draft"
    assert app.follow_ups.messages and not app._follow_ups_held
    assert not app._busy
    assert any("Only conversation user prompts" in getattr(entry, "text", "") for entry in app.transcript.entries)


async def test_rewind_latest_assistant_rejected_without_replay_or_repaint(tmp_path, monkeypatch):
    app = await _seeded_app(tmp_path, turns=3)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    head = app.agent.runtime.persistence.read("previous").head_id
    before = app.agent.runtime.persistence.session_path("previous").read_bytes()
    app.composer.set_text("keep draft")
    app._queue_follow_up(FollowUp("followup", ("followup",)))
    monkeypatch.setattr(app, "_load_session", lambda *args: pytest.fail("no-op replayed history"))
    monkeypatch.setattr(app, "_install_session", lambda *args: pytest.fail("no-op replaced transcript"))
    _select_rewind(app, head)
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.runtime.persistence.session_path("previous").read_bytes() == before
    assert app.composer.text == "keep draft"
    assert app.follow_ups.messages
    assert not app._busy
    assert any("Only conversation user prompts" in getattr(entry, "text", "") for entry in app.transcript.entries)
    assert not app._follow_ups_held
    assert app.agent.runtime.persistence.rewind("previous", None) is True
    before = app.agent.runtime.persistence.session_path("previous").read_bytes()
    assert await app.client.session.rewind(None) is False
    assert app.agent.runtime.persistence.session_path("previous").read_bytes() == before


async def test_rewind_earlier_assistant_callback_preserves_draft_and_followups(tmp_path):
    from zettcode.commands.rewind import RewindPage

    app = await _seeded_app(tmp_path, turns=3)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    nodes = await app.client.session.tree()
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    assert [item.value for item in page.list.items] == [nodes[index].id for index in (0, 2, 4)]
    assert nodes[3].id not in [item.value for item in page.list.items]
    app.composer.set_text("keep draft")
    app._queue_follow_up(FollowUp("followup", ("followup",)))
    before = app.agent.runtime.persistence.session_path("previous").read_bytes()
    _select_rewind(app, nodes[3].id)
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.runtime.persistence.session_path("previous").read_bytes() == before
    assert app.composer.text == "keep draft"
    assert app.follow_ups.messages and not app._follow_ups_held
    assert "question 2" in [getattr(entry, "text", "") for entry in app.transcript.entries]


async def test_rewind_initial_picker_does_not_call_full_read_and_up_loads_earlier(tmp_path, monkeypatch):
    from zettcode.commands.rewind import RewindPage

    app = await _seeded_app(tmp_path, turns=60)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)

    def forbidden(*args, **kwargs):
        pytest.fail("picker called full read/tree/branch")

    monkeypatch.setattr(app.agent.runtime.persistence, "read", forbidden)
    monkeypatch.setattr(type(app.client.session), "tree", forbidden)
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    harness.render()
    assert len(page.list.items) == 25 and "question 59" in page.list.current.description
    first = page.list.items[0].value
    page.list.select(0)
    harness.render()
    top = page.list.top
    harness.press("up")
    await asyncio.wait_for(page._load_task, 2.0)
    assert len(page.list.items) == 50
    assert page.list.current.value == first
    assert page.list.top == top + 25
    assert len({item.value for item in page.list.items}) == 50
    assert all(
        "question " in item.description and "user:" not in item.description and not item.disabled
        for item in page.list.items
    )
    harness.press("up")
    assert "question 34" in page.list.current.description
    harness.press("escape")


async def test_rewind_initial_load_crosses_tool_only_pages_without_full_read(tmp_path, monkeypatch):
    from zettcode.commands.rewind import RewindPage

    app = await _seeded_app(tmp_path, turns=1)
    store = app.agent.runtime.persistence.store
    for index in range(105):
        await store.append("previous", "r", AssistantMessage(content=f"working {index}"))
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)

    def forbidden(*args, **kwargs):
        pytest.fail("picker called full read/tree")

    monkeypatch.setattr(app.agent.runtime.persistence, "read", forbidden)
    monkeypatch.setattr(type(app.client.session), "tree", forbidden)
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    assert len(page.list.items) == 1
    assert "question 0" in page.list.current.description
    assert "assistant:" not in harness.render().text
    harness.render()
    assert page.list.top <= page.list.selected < page.list.top + page.list.rect.height
    harness.press("escape")


@pytest.mark.parametrize("instructions", [False, True])
async def test_rewind_initial_huge_disabled_history_is_bounded(tmp_path, monkeypatch, instructions):
    from pathlib import Path

    from zett_agent.messages import SystemMessage

    from zettcode.commands.rewind import RewindPage
    from zettcode.engine.storage.pages import CHUNK_BYTES

    app = await _seeded_app(tmp_path, turns=1)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    store = app.agent.runtime.persistence.store
    path = store.session_path("previous")
    message = (
        SystemMessage(content="instructions")
        if instructions
        else UserMessage(content="internal", include_in_messages=False)
    )
    # Append after resume, so setup does not replay the deliberately huge tail.
    for index in range(3000):
        await store.append("previous", str(index), message)
    original_open = Path.open
    reads = []

    class Watched:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size=-1):
            assert 0 <= size <= CHUNK_BYTES
            data = self.handle.read(size)
            reads.append(len(data))
            return data

    def opened(self, *args, **kwargs):
        handle = original_open(self, *args, **kwargs)
        return Watched(handle) if self == path else handle

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(store, "read", lambda *args: pytest.fail("initial picker read full history"))
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    assert page.list.current is None and page._cursor is not None
    assert "↑ load older" in page.footer
    assert page.list.items == ()
    assert sum(reads) <= 36 * CHUNK_BYTES
    assert sum(reads) < path.stat().st_size // 2
    harness.press("escape")


async def test_rewind_compacted_prompt_is_still_actionable(tmp_path):
    from zettcode.commands.rewind import RewindPage

    app = await _seeded_app(tmp_path, turns=3)
    store = app.agent.runtime.persistence.store
    head = store.read("previous").head_id
    await store.checkpoint("previous", CompactedMessage(content="summary"), head, 0)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    page.list.select(0)
    assert not page.list.current.disabled and "question 0" in page.list.current.description
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.composer.text == "question 0"
    assert store.read("previous").head_id is None


async def test_rewind_arguments_do_not_select_a_head(tmp_path):
    app = await _seeded_app(tmp_path, turns=3)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    before = app.agent.runtime.persistence.read("previous").head_id
    harness = _harness(app)
    harness.write("/rewind root")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.runtime.persistence.read("previous").head_id == before
    assert any("without arguments" in getattr(entry, "text", "") for entry in app.transcript.entries)


async def test_rewind_escape_leaves_history_and_draft_untouched(tmp_path):
    app = await _seeded_app(tmp_path, turns=3)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    before = [(entry.id, getattr(entry, "text", "")) for entry in app.transcript.entries]
    stored = app.agent.runtime.persistence.read("previous")
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    app.composer.set_text("unfinished draft")
    harness.render()
    harness.press("up")
    harness.press("escape")
    assert app.composer.text == "unfinished draft"
    assert [(entry.id, getattr(entry, "text", "")) for entry in app.transcript.entries] == before
    assert app.agent.runtime.persistence.read("previous").head_id == stored.head_id
    from zettcode.commands.rewind import RewindPage

    assert not any(isinstance(widget, RewindPage) for widget in walk(app.app.screens.top.widget))


@pytest.mark.parametrize("side_prompt", [None, "/btw internal prompt", "recap internal prompt"])
async def test_rewind_without_conversation_prompts_is_friendly(tmp_path, side_prompt):
    app = await _seeded_app(tmp_path, turns=0)
    if side_prompt is not None:
        await app.agent.runtime.persistence.store.append(
            "previous", "side", UserMessage(content=side_prompt, include_in_messages=False)
        )
        app.select_session("previous")
        await asyncio.wait_for(app.task, 2.0)
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert "No user prompts to rewind to." in [getattr(entry, "text", "") for entry in app.transcript.entries]
    assert not app._busy


async def test_rewind_panel_reports_invalid_selection_and_releases_busy_flag(tmp_path):
    app = await _seeded_app(tmp_path, turns=3)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    app.composer.set_text("keep my draft")
    before = await app.client.session.history()
    _select_rewind(app, "no-such-prompt")
    await asyncio.wait_for(app.task, 2.0)
    assert not app._busy and app._note is None
    assert app.composer.text == "keep my draft"
    assert await app.client.session.history() == before
    assert any("no longer available" in getattr(entry, "text", "") for entry in app.transcript.entries)


async def test_rewind_long_history_keeps_selection_and_latest_prompt_visible(tmp_path):
    from zettcode.commands.rewind import RewindPage

    app = await _seeded_app(tmp_path, turns=40)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    harness = _harness(app)
    harness.write("/rewind")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, RewindPage))
    harness.render()
    assert page.list.top > 0
    assert page.list.top <= page.list.selected < page.list.top + page.list.rect.height
    assert len(page.list.items) - 1 < page.list.top + page.list.rect.height
    for _ in range(12):
        harness.press("up")
        harness.render()
        assert page.list.top <= page.list.selected < page.list.top + page.list.rect.height
    assert "question 27" in page.list.current.description


async def test_fork_carries_the_conversation_into_a_new_session_and_continues_there(tmp_path):
    """The reader takes a different direction without losing where they came from.

    The conversation is installed in the fork the way a resumed one is, so the screen
    holds the same rows; the session being left keeps every message it had, and the
    next turn goes to the fork.
    """
    app = await _seeded_app(tmp_path, turns=3)
    assert app.agent.runtime.persistence.store is not None
    await app.agent.runtime.persistence.store.set_title("previous", "Fix the parser")
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    before = [(entry.kind, getattr(entry, "text", "")) for entry in app.transcript.entries]
    harness = _harness(app)

    harness.write("/fork")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    forked = app.agent.session_id
    assert forked != "previous"
    rows = [(entry.kind, getattr(entry, "text", "")) for entry in app.transcript.entries]
    assert rows[:-1] == before, "the same conversation, with the fork's own line after it"
    assert rows[-1][0] == "notice"
    notice = rows[-1][1].splitlines()
    assert notice[0] == f'Forked into a new session: "Fix the parser (fork)" {SEPARATOR} {forked}'
    assert notice[1] == f"resume this session: /resume {forked}"
    assert notice[2] == f'back to the previous session: /resume previous {SEPARATOR} "Fix the parser"'
    assert notice[3] == f"from a shell: zettcode --resume <session id> --workspace {app.agent.workspace}"
    assert app._session_title == "Fix the parser (fork)"
    assert "Fix the parser (fork)" in app.app.title()

    stored = app.agent.runtime.persistence.read(forked)
    assert len(stored.messages) == 6 and stored.parent_session_id == "previous"
    assert len(app.agent.runtime.persistence.read("previous").messages) == 6, "the source is untouched"

    # The next turn is aimed at the fork, not at the conversation it came from.
    harness.write("try the other approach")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.runtime.client.configs[-1].session_id == forked


async def test_fork_writes_the_copy_off_the_event_loop(tmp_path):
    """Copying a conversation is file work over everything it carries, so it goes to a worker."""
    import threading

    app = await _seeded_app(tmp_path, turns=20)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    loop_thread = threading.get_ident()
    seen: list[int] = []
    real = app.agent.fork_session

    def spy():
        seen.append(threading.get_ident())
        return real()

    app.agent.fork_session = spy
    harness = _harness(app)
    harness.write("/fork")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert seen and seen[0] != loop_thread
    assert app.agent.session_id != "previous"


async def test_fork_says_so_in_the_status_line_while_it_writes(tmp_path):
    """A fork of a long conversation is a wait, so the reader is told what the wait is."""
    import threading

    app = await _seeded_app(tmp_path, turns=5)
    release = threading.Event()
    real = app.agent.fork_session
    app.agent.fork_session = lambda: (release.wait(5.0), real())[1]
    harness = _harness(app)
    harness.write("/fork")
    harness.press("enter")

    await asyncio.sleep(0.02)
    assert app._busy and "fork" in (app._note or "")

    release.set()
    await asyncio.wait_for(app.task, 2.0)
    assert not app._busy and app._note is None


async def test_forking_a_session_with_nothing_in_it_says_so(tmp_path):
    app = build_app()
    harness = _harness(app)
    app.agent.runtime.persistence.store = SessionStore(tmp_path)

    harness.write("/fork")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    texts = [getattr(entry, "text", "") for entry in app.transcript.entries]
    assert any("Nothing to fork yet" in text for text in texts)
    assert not app._busy, "the busy flag comes down after a refusal too"


async def test_fork_is_refused_while_a_request_is_running(tmp_path):
    app = build_app([AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="working")], block=True)
    app.start_background()
    harness = _harness(app)
    harness.write("something long")
    harness.press("enter")
    await asyncio.sleep(0)
    assert app.busy is True
    before = app.agent.session_id

    harness.write("/fork")
    harness.press("enter")
    await asyncio.sleep(0.02)

    assert app.agent.session_id == before, "a fork mid-request would copy a conversation still being written"
    await asyncio.wait_for(app.stop_background(), 2.0)


def test_the_fork_notice_names_both_sessions_and_how_to_reach_either(tmp_path):
    """The line a fork leaves: where the reader now is, where they were, and either way back.

    A fork is the one command that moves the reader somewhere they did not ask to go, so
    the session they left is named with it — that is where the work which led here lives,
    and going back is one `/resume` away. The command line is the form that still works
    from another directory later, and it carries a placeholder rather than one of the two
    ids, because either fits.
    """
    from zettcode.app.ui.sessions import fork_notice

    notice = fork_notice(
        "01a12dde-033f-7116", "Parser rewrite (fork)", "01a1210a-0d15-73a5", "Parser rewrite", tmp_path
    ).splitlines()

    assert len(notice) == 4, "one command to a line: a hard wrap inside --resume reads as a typo"
    assert notice[0] == f'Forked into a new session: "Parser rewrite (fork)" {SEPARATOR} 01a12dde-033f-7116'
    assert notice[1] == "resume this session: /resume 01a12dde-033f-7116"
    assert notice[2] == f'back to the previous session: /resume 01a1210a-0d15-73a5 {SEPARATOR} "Parser rewrite"'
    assert notice[3] == f"from a shell: zettcode --resume <session id> --workspace {tmp_path}"


def test_the_fork_notice_leaves_out_a_name_either_session_does_not_have(tmp_path):
    from zettcode.app.ui.sessions import fork_notice

    notice = fork_notice("01a12dde-033f-7116", None, "01a1210a-0d15-73a5", None, tmp_path).splitlines()

    assert notice[0] == "Forked into a new session: 01a12dde-033f-7116", "no title, no quotes"
    assert notice[2] == "back to the previous session: /resume 01a1210a-0d15-73a5"


async def test_the_fork_notice_lands_under_the_rows_it_describes(tmp_path):
    """Installing a session replaces every entry, so the line has to be written after it."""
    app = await _seeded_app(tmp_path, turns=2)
    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)
    rows = len(app.transcript.entries)
    harness = _harness(app)

    harness.write("/fork")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    notices = [entry for entry in app.transcript.entries if entry.kind == "notice"]
    assert len(notices) == 1
    assert app.transcript.entries[-1] is notices[0], "last, after the rows it talks about"
    assert len(app.transcript.entries) == rows + 1


async def test_starting_the_background_work_does_not_ask_the_index_or_write_a_file(tmp_path):
    """The release check is the one background task that leaves the process; tests keep it home."""
    app = build_app()
    path = tmp_path / "update.json"
    app.agent.runtime.config.update_file = path

    app.start_background()
    assert app._update_task is not None
    await asyncio.wait_for(app._update_task, 2.0)

    assert not path.exists(), "nothing was fetched, so nothing was stored"
    await asyncio.wait_for(app.stop_background(), 2.0)


# -- the prompt's shortcuts, sent the way a terminal sends them ------------------------


async def test_the_approval_prompts_shortcuts_work_when_they_arrive_as_typed_characters():
    """A terminal has no "y" key: it sends the character, and the decoder calls that text.

    The prompt advertises ``(y)`` beside a row, so the shortcut has to answer the event a real
    keypress produces — a test that only sends a key event passes while the shortcut is dead.
    """
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _approval_event())

    harness.write("y")

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload["decision"] == "execute"
    assert app.app.screens.top.name == "main"


async def test_the_approval_prompts_row_numbers_work_as_typed_characters_too():
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _approval_event())
    page = _approval_page(app)

    harness.write(str(len(page.options)))

    event, _ = app.agent.runtime.client.agent.emitted[0]
    assert event.payload["decision"] == "abort", "the last row is the refusal"


async def test_a_character_that_is_not_an_ascii_digit_is_not_a_row_number():
    """``"²".isdigit()`` is true and ``int("²")`` raises: a stray keystroke must not crash the page."""
    app = build_app()
    harness = _harness(app)
    await _show_request(app, _approval_event())

    for character in ("\u00b2", "\u0663", "x"):
        harness.write(character)

    assert app.agent.runtime.client.agent.emitted == [], "none of them chose a row"
    assert app.app.screens.top.name == "page"


# -- follow-ups: the ctx, and the question a message typed mid-request asks ---------


def _send_kind_page(app: ZettCodeApp) -> SendKindPage:
    """Return the steer-or-follow-up panel on top of the stack."""
    return next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, SendKindPage))


async def _until_idle(app: ZettCodeApp) -> None:
    """Wait for the run in flight and for every follow-up that goes out behind it.

    A finished run starts the next waiting message from its own ``finally``, so by the time
    the task has been awaited ``app.task`` is already the next one; the loop ends when
    awaiting a task starts nothing new.
    """
    while True:
        task = app.task
        assert task is not None
        await asyncio.wait_for(task, 2.0)
        if app.task is task:
            return


def _press_bytes(harness: Harness, raw: bytes) -> None:
    """Send raw terminal bytes the way the runner does: decode them, translate, dispatch."""
    for event in InputDecoder().feed(raw):
        translated = translate(event)
        assert translated is not None
        harness.dispatch(translated)


async def _running_with(*follow_ups: str, hold: bool = True) -> tuple[ZettCodeApp, Harness]:
    """Return an app mid-request with these messages waiting behind it as follow-ups."""
    app = build_app(hold=hold, block=not hold)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    for message in follow_ups:
        await _send_during_run(harness, message, "f")
    assert app.follow_ups.messages == follow_ups
    return app, harness


async def _stop(app: ZettCodeApp) -> None:
    """End a run a test left blocked, without letting it drain anything."""
    assert app.task is not None
    app.task.cancel()
    await asyncio.gather(app.task, return_exceptions=True)


def test_the_follow_up_queue_lists_messages_in_order_and_collapses_when_empty():
    queue = FollowUpQueue()
    assert queue.preferred_height() == 0
    assert queue.set_messages(["then run the tests", "and open a pull request"]) is True
    assert queue.set_messages(["then run the tests", "and open a pull request"]) is False

    lines = Harness(queue, width=70, height=3).text().splitlines()

    assert lines[0].lstrip().startswith("\u2022 then run the tests")
    assert lines[1].lstrip().startswith("\u2022 and open a pull request")
    assert lines[0].endswith("follow-up") and lines[1].endswith("follow-up")
    assert queue.preferred_height() == 3, "one row per message and the keys line"


def test_the_follow_up_queue_says_which_keys_use_it_and_the_line_follows_the_highlight():
    """The shortcuts are only worth having if a reader can find them: the row under the list
    names the one that starts, and once something is highlighted, all the rest."""
    queue = FollowUpQueue()
    queue.set_messages(["a", "b"])
    idle = Harness(queue, width=90, height=3).text().splitlines()[2]

    assert f"{OPTION}+\u2191/\u2193 to select" in idle and "after a reply completes" in idle
    assert "enter" not in idle, "nothing to edit yet"

    queue.set_messages(["a", "b"], selected=1)
    chosen = Harness(queue, width=90, height=3).text().splitlines()[2]

    for key in ("\u2191/\u2193 select", f"{OPTION}+\u2191/\u2193 reorder", "enter edit", "del remove", "esc done"):
        assert key in chosen


def test_the_keys_line_says_the_list_is_held_when_nothing_is_running():
    queue = FollowUpQueue()
    queue.set_messages(["a"], held=True)

    line = Harness(queue, width=90, height=2).text().splitlines()[1]

    assert "held until your next reply completes" in line and "after a reply completes" not in line


def test_the_modifier_is_named_the_way_the_keyboard_in_front_of_the_reader_names_it():
    """The same key is "option" on a Mac and "alt" everywhere else, and a hint should not need translating."""
    import zettcode.app.ui.widgets.follow_up as module

    assert module.OPTION == ("option" if sys.platform == "darwin" else "alt")


def test_the_highlighted_follow_up_is_banded_and_marked():
    queue = FollowUpQueue()
    queue.set_messages(["a", "b", "c"], selected=1)
    snapshot = Harness(queue, width=40, height=4).render()

    def banded(row: int) -> bool:
        return any(span.style.background == DARK.selection for span in snapshot.styled[row])

    def bold(row: int) -> bool:
        return any(span.style.bold and span.text.strip() for span in snapshot.styled[row])

    assert snapshot.lines[1].lstrip().startswith("\u25b8 b") and snapshot.lines[0].lstrip().startswith("\u2022 a")
    assert banded(1) and not banded(0) and not banded(2), "only the highlighted row is banded"
    assert bold(1) and not bold(0)


def test_a_highlight_past_the_end_of_the_list_is_no_highlight():
    queue = FollowUpQueue()
    queue.set_messages(["a"], selected=1)

    assert queue.selected is None


def test_a_follow_up_row_is_one_line_however_long_the_message_is():
    queue = FollowUpQueue()
    queue.set_messages(["first line\nsecond line\nthird"])

    row = Harness(queue, width=60, height=2).text().splitlines()[0]

    assert "first line \u2026" in row and "second line" not in row


def test_a_narrow_follow_up_row_drops_the_badge_before_the_message():
    queue = FollowUpQueue()
    queue.set_messages(["run the whole test suite"])

    row = Harness(queue, width=18, height=2).text().splitlines()[0]

    assert "run the whole" in row and "follow-up" not in row
    assert "follow-up" in Harness(queue, width=40, height=2).text().splitlines()[0], "with room, it is there"


def test_the_send_kind_page_offers_follow_up_first_and_highlights_it():
    """The first row is the one that cannot interrupt anything, so an unread Enter is safe."""
    chosen: list[SendKind] = []
    page = SendKindPage("and open a pull request", on_choice=chosen.append, on_cancel=lambda: None)

    assert [option.kind for option in page.options] == [SendKind.FOLLOW_UP, SendKind.STEER]
    assert page.choice is SendKind.FOLLOW_UP
    text = Harness(page, width=100, height=SEND_KIND_ROWS).text()
    assert "and open a pull request" in text, "the question is about something visible"
    assert "send it after this request finishes (f)" in text
    assert "replaces the rest of the current task (s)" in text


@pytest.mark.parametrize(
    ("send", "expected"),
    [
        (lambda h: h.write("f"), SendKind.FOLLOW_UP),
        (lambda h: h.write("s"), SendKind.STEER),
        (lambda h: h.press("f"), SendKind.FOLLOW_UP),
        (lambda h: h.press("enter"), SendKind.FOLLOW_UP),
        (lambda h: (h.press("down"), h.press("enter")), SendKind.STEER),
        (lambda h: (h.press("up"), h.press("enter")), SendKind.STEER),
        (lambda h: h.write("2"), SendKind.STEER),
        (lambda h: h.write("1"), SendKind.FOLLOW_UP),
    ],
)
def test_the_send_kind_page_answers_to_keys_however_they_arrive(send, expected):
    """Letters reach a page as typed text from a terminal and as keys from a test; both count."""
    chosen: list[SendKind] = []
    page = SendKindPage("message", on_choice=chosen.append, on_cancel=lambda: None)

    send(Harness(page, width=100, height=SEND_KIND_ROWS))

    assert chosen == [expected]


def test_the_send_kind_page_cancels_on_escape_and_ignores_other_keys():
    chosen: list[SendKind] = []
    cancelled: list[bool] = []
    page = SendKindPage("message", on_choice=chosen.append, on_cancel=lambda: cancelled.append(True))
    harness = Harness(page, width=100, height=SEND_KIND_ROWS)

    for stray in ("x", "3", "\u00b2"):
        harness.write(stray)
    assert chosen == [] and cancelled == []

    harness.press("escape")
    assert cancelled == [True] and chosen == []


def test_clicking_a_row_of_the_send_kind_page_picks_it():
    chosen: list[SendKind] = []
    page = SendKindPage("message", on_choice=chosen.append, on_cancel=lambda: None)
    harness = Harness(page, width=100, height=SEND_KIND_ROWS)

    harness.mouse_down(10, 6)

    assert chosen == [SendKind.STEER]


async def test_a_message_typed_during_a_request_asks_which_kind_and_keeps_the_draft():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)

    harness.write("also open a pull request")
    harness.press("enter")

    page = _send_kind_page(app)
    assert page.choice is SendKind.FOLLOW_UP
    assert app.composer.text == "also open a pull request", "asking costs the reader nothing: the draft is still there"
    assert app.steering.messages == () and app.follow_ups.messages == ()
    await _stop(app)


async def test_escape_closes_the_question_and_leaves_the_draft_to_be_changed():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("not yet")
    harness.press("enter")

    harness.press("escape")

    assert app.app.screens.top.name == "main"
    assert app.composer.text == "not yet"
    assert app.busy is True, "Escape closed the question, it did not stop the request"
    assert app.steering.messages == () and app.follow_ups.messages == ()
    await _stop(app)


async def test_choosing_follow_up_holds_the_message_clears_the_draft_and_remembers_it():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)

    await _send_during_run(harness, "then run the tests", "f")

    assert app.follow_ups.messages == ("then run the tests",)
    assert app.steering.messages == (), "a follow-up is not handed to the agent"
    assert app.agent.runtime.client.agent.emitted == []
    assert app.composer.text == ""
    assert app.composer.history[-1] == "then run the tests", "Up recalls it, as for any message sent"
    assert app.app.screens.top.name == "main"
    await _stop(app)


async def test_choosing_steer_hands_the_message_to_the_agent_and_clears_the_draft():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)

    await _send_during_run(harness, "stop and explain", "s")

    assert app.steering.messages == ("stop and explain",)
    assert app.follow_ups.messages == ()
    event, _ = app.agent.runtime.client.agent.emitted[-1]
    assert event.payload == {"content": "stop and explain"}
    assert app.composer.text == "" and app.composer.history[-1] == "stop and explain"
    await _stop(app)


async def test_review_follow_up_waits_in_order_before_building_its_prompt(monkeypatch):
    built = []
    review = CodeReview.review

    def record(self, context):
        built.append(context.argument)
        return review(self, context)

    monkeypatch.setattr(CodeReview, "review", record)
    app = build_app(hold=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    await _send_during_run(harness, "add a test", "f")
    await _send_during_run(harness, "/code-review error handling", "f")

    assert app.follow_ups.messages == ("add a test", "/code-review error handling")
    assert built == []
    model = app.agent.runtime.client
    model.released.set()
    await _until_idle(app)

    assert built == ["error handling"]
    assert model.messages[:2] == ["first", "add a test"]
    assert "Review the uncommitted changes" in _text_of(model.messages[2])


@pytest.mark.parametrize("queued_first", [False, True])
async def test_review_steers_with_the_brief_without_starting_a_second_turn(queued_first):
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    typed = "/code-review error handling"
    await _send_during_run(harness, typed, "f" if queued_first else "s")
    if queued_first:
        harness.press("alt_up")
        harness.press("ctrl_s")

    model = app.agent.runtime.client
    assert model.messages == ["first"]
    assert app.steering.messages == (typed,) and app.follow_ups.messages == ()
    event, _ = model.agent.emitted[-1]
    steered = event.payload["message"]
    assert steered.attributes["prompt"] == typed
    assert "Review the uncommitted changes" in steered.text
    assert steered.text.endswith("error handling")
    await app.projector.dispatch(AgentEvent(AgentEventType.STEERING_STARTED, "session-0001", steering_message=steered))
    assert app.steering.messages == ()
    assert [entry.text for entry in app.transcript.entries if entry.kind == "user"] == ["first", typed]
    await _stop(app)


async def test_unread_review_steering_still_runs_as_a_command_after_the_turn():
    app = build_app(hold=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    await _send_during_run(harness, "/code-review parser", "s")
    model = app.agent.runtime.client
    model.released.set()
    await _until_idle(app)
    assert len(model.messages) == 2
    assert "Review the uncommitted changes" in _text_of(model.messages[-1])


async def test_enter_alone_answers_the_question_with_the_safe_kind():
    """The highlighted row is the one that interrupts nothing."""
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("later")
    harness.press("enter")

    harness.press("enter")

    assert app.follow_ups.messages == ("later",) and app.steering.messages == ()
    await _stop(app)


async def test_a_request_that_ends_while_the_question_is_open_just_sends_the_message():
    """With nothing running there is nothing to steer or to follow, and asking is over."""
    app = build_app(hold=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("next")
    harness.press("enter")
    _send_kind_page(app)
    first = app.task

    app.agent.runtime.client.released.set()
    await asyncio.wait_for(first, 2.0)
    harness.write("f")
    await _until_idle(app)

    assert app.agent.runtime.client.messages == ["first", "next"]
    assert app.follow_ups.messages == () and app.composer.text == ""


async def test_a_command_running_is_not_a_turn_so_only_a_follow_up_is_possible():
    """`/compact` cannot be steered, so there is nothing to ask: the message waits, and goes after."""
    app = build_app(hold=True)
    harness = _harness(app)
    harness.write("/compact")
    harness.press("enter")
    await asyncio.sleep(0)

    harness.write("and then summarize")
    harness.press("enter")

    assert app.app.screens.top.name == "main", "no question: one answer is possible"
    assert app.follow_ups.messages == ("and then summarize",)
    assert not any(entry.kind == "notice" and "queued as a follow-up" in entry.text for entry in app.transcript.entries)
    app.agent.runtime.client.released.set()
    await _until_idle(app)
    assert app.agent.runtime.client.messages == ["and then summarize"]


async def test_follow_ups_stop_at_the_limit_and_keep_the_draft():
    app, harness = await _running_with(*(f"later {index}" for index in range(MAX_FOLLOW_UPS)))

    harness.write("one too many")
    harness.press("enter")
    harness.write("f")

    assert len(app.follow_ups.messages) == MAX_FOLLOW_UPS
    assert app.composer.text == "one too many", "refused, so the draft stays"
    assert any(entry.level == "error" and "follow-up limit reached" in entry.text for entry in app.transcript.entries)
    await _stop(app)


async def test_follow_ups_go_out_one_turn_each_in_order_when_the_request_ends():
    app, _ = await _running_with("one", "two", "three")

    app.agent.runtime.client.released.set()
    await _until_idle(app)

    assert app.agent.runtime.client.messages == ["first", "one", "two", "three"]
    # (The fake client echoes each turn as well, so the rows are compared by what they say, once.)
    shown = [entry.text for entry in app.transcript.entries if entry.kind == "user"]
    assert [text for text in dict.fromkeys(shown)] == ["first", "one", "two", "three"]
    assert app.follow_ups.messages == () and app.busy is False


async def test_a_follow_up_waits_for_the_one_before_it_to_finish():
    """One at a time: the second goes out when the first's turn ends, not beside it."""
    app, _ = await _running_with("one", "two")
    client = app.agent.runtime.client
    client.released.set()
    await asyncio.wait_for(app.task, 2.0)

    # ``one`` is running and ``two`` is still waiting; the runs never overlap.
    assert app.busy or client.messages == ["first", "one", "two"]
    await _until_idle(app)
    assert client.messages == ["first", "one", "two"]


async def test_a_stopped_request_keeps_its_follow_ups_and_sends_none_of_them():
    """Escape is only ever "stop this": it must not cost the reader their list, and it must not
    send messages that were written for the task that was just stopped."""
    app, harness = await _running_with("one", "two")
    harness.write("half a thought")

    await _stop(app)

    assert app.agent.runtime.client.messages == ["first"], "nothing went out"
    assert app.follow_ups.messages == ("one", "two"), "and nothing was given up"
    assert app.composer.text == "half a thought", "the draft is the reader's, and untouched"
    assert any(
        "2 follow-ups are held and will be sent after your next reply completes" in e.text
        for e in app.transcript.entries
    )
    assert app.busy is False


async def test_the_note_about_held_follow_ups_comes_before_the_line_that_says_how_the_request_ended():
    """The settled wait row stays the last line, where a reader looks for the outcome."""
    app, _ = await _running_with("one")

    await _stop(app)

    last = app.transcript.entries[-1]
    assert last.kind == "wait" and last.text.startswith("Stopped for ")
    assert any(
        "1 follow-up is held and will be sent after your next reply completes" in e.text for e in app.transcript.entries
    )


async def test_a_steering_message_nobody_read_is_added_after_the_draft_already_there():
    """It was typed a moment ago to redirect a request that has just ended: it is not held, and
    it is not dropped either — it is text the reader typed, so it goes back where they type."""
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    await _send_during_run(harness, "change course", "s")
    harness.write("half a thought")

    await _stop(app)

    assert app.composer.text == "half a thought\n\nchange course"
    assert any(
        "1 steering message was never read by the agent and is back in the draft" in e.text
        for e in app.transcript.entries
    )


async def test_a_request_that_failed_holds_its_follow_ups_like_one_that_was_stopped():
    app = build_app(hold=True)
    harness = _harness(app)
    real = app.agent.stream

    async def failing(*args, **kwargs):
        async for event in real(*args, **kwargs):
            yield event
        raise RuntimeError("provider down")

    app.agent.stream = failing
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    await _send_during_run(harness, "later", "f")

    app.agent.runtime.client.released.set()
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.runtime.client.messages == ["first"], "a failed request is not a conversation that ended well"
    assert app.follow_ups.messages == ("later",)
    assert any(entry.level == "error" and "provider down" in entry.text for entry in app.transcript.entries)


async def test_a_command_stopped_part_way_holds_what_waited_behind_it():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("/compact")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("afterwards")
    harness.press("enter")
    assert app.follow_ups.messages == ("afterwards",)

    await _stop(app)

    assert app.follow_ups.messages == ("afterwards",) and app.composer.text == ""
    assert app.agent.runtime.client.messages == []


async def test_a_queued_command_runs_before_the_follow_ups_behind_it():
    app, harness = await _running_with("one")
    ran: list[str] = []

    async def spy(context: CommandContext) -> CommandResult:
        ran.append(f"queued:{app.follow_ups.messages}")
        return CommandResult()

    app.commands = (*app.commands, Command("/later", "queued", "app", spy, when_busy="queue"))
    harness.write("/later what is parse()?")
    harness.press("enter")
    app.agent.runtime.client.released.set()
    await _until_idle(app)

    assert ran == ["queued:('one',)"], "the command ran while the follow-up was still waiting"
    assert app.agent.runtime.client.messages == ["first", "one"]


def test_a_steering_message_the_agent_never_adopted_is_not_lost_when_a_request_completes():
    """Defensive: a request that answered normally with one still waiting hands it on."""
    app = build_app()
    app._steering = ["adopted never"]

    app._settle_queues(True, turn=True)

    assert app.steering.messages == ()
    assert app.follow_ups.messages == ("adopted never",), "it goes out next, as a message of its own"


async def test_option_up_enters_the_list_from_the_composer_side_and_the_arrow_walks_toward_the_first():
    app, harness = await _running_with("a", "b", "c")
    assert app.follow_ups.selected is None

    harness.press("alt_up")
    assert app.follow_ups.selected == 2, "the row nearest the composer"
    assert app.follow_ups.messages == ("a", "b", "c"), "entering does not move anything"
    harness.press("up")
    assert app.follow_ups.selected == 1
    harness.press("up")
    harness.press("up")
    assert app.follow_ups.selected == 0, "the first row is the end of the list going up"
    assert app.follow_ups.messages == ("a", "b", "c"), "walking never reorders"
    await _stop(app)


async def test_option_down_enters_at_the_first_row_and_the_arrow_leaves_the_list_past_the_last():
    app, harness = await _running_with("a", "b")

    harness.press("alt_down")
    assert app.follow_ups.selected == 0
    harness.press("down")
    assert app.follow_ups.selected == 1
    harness.press("down")
    assert app.follow_ups.selected is None, "back to the composer"
    assert app.follow_ups.messages == ("a", "b")
    await _stop(app)


async def test_option_arrows_move_the_highlighted_message_and_the_highlight_goes_with_it():
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_down")  # a

    harness.press("alt_down")
    assert app.follow_ups.messages == ("b", "a", "c") and app.follow_ups.selected == 1
    harness.press("alt_down")
    assert app.follow_ups.messages == ("b", "c", "a") and app.follow_ups.selected == 2
    harness.press("alt_down")
    assert app.follow_ups.messages == ("b", "c", "a"), "the last row cannot go later"
    harness.press("alt_up")
    harness.press("alt_up")
    harness.press("alt_up")
    assert app.follow_ups.messages == ("a", "b", "c") and app.follow_ups.selected == 0
    await _stop(app)


async def test_the_order_the_reader_made_is_the_order_the_messages_are_sent_in():
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_up")  # enters at c
    harness.press("alt_up")
    harness.press("alt_up")  # c, a, b

    harness.press("escape")
    app.agent.runtime.client.released.set()
    await _until_idle(app)

    assert app.agent.runtime.client.messages == ["first", "c", "a", "b"]


async def test_enter_on_a_highlighted_message_takes_it_out_and_into_the_composer():
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_up")  # c
    harness.press("up")  # b

    harness.press("enter")

    assert app.composer.text == "b"
    assert app.follow_ups.messages == ("a", "c") and app.follow_ups.selected is None
    assert app.app.screens.top.name == "main", "no question: it is going back where it came from"
    await _stop(app)


async def test_a_message_that_was_edited_goes_back_to_the_slot_it_left():
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_up")
    harness.press("up")
    harness.press("enter")
    harness.write(" and more")

    harness.press("enter")

    assert app.follow_ups.messages == ("a", "b and more", "c"), "in the middle, not at the end"
    assert app.app.screens.top.name == "main", "still a follow-up, so nothing is asked again"
    assert app.composer.text == "" and app._editing_slot is None
    await _stop(app)


async def test_enter_does_not_overwrite_a_draft_that_is_already_there():
    app, harness = await _running_with("a", "b")
    harness.write("half a thought")
    harness.press("alt_up")

    harness.press("enter")

    assert app.composer.text == "half a thought"
    assert app.follow_ups.messages == ("a", "b"), "nothing was taken out"
    assert "clear the draft" in app._flash[0]
    await _stop(app)


async def test_clearing_the_draft_abandons_an_edit_and_the_message_is_gone():
    app, harness = await _running_with("a", "b")
    harness.press("alt_up")
    harness.press("enter")
    assert app.composer.text == "b"

    app.composer.clear()

    assert app.follow_ups.messages == ("a",) and app._editing_slot is None


async def test_typing_lets_go_of_the_highlight():
    app, harness = await _running_with("a", "b")
    harness.press("alt_up")
    assert app.follow_ups.selected == 1

    harness.write("x")

    assert app.follow_ups.selected is None
    assert app.composer.text == "x"
    await _stop(app)


async def test_escape_lets_go_of_the_highlight_without_stopping_the_request():
    """Escape stops a running request, so it must not do that while it is being used to let go."""
    app, harness = await _running_with("a", "b")
    harness.press("alt_up")

    harness.press("escape")

    assert app.follow_ups.selected is None
    assert app.busy is True and not app.task.done(), "the request is still running"
    assert app.follow_ups.messages == ("a", "b")

    harness.press("escape")
    await asyncio.wait_for(asyncio.gather(app.task, return_exceptions=True), 2.0)
    assert app.busy is False, "with nothing highlighted, the second Escape stops it as it always did"


async def test_the_keys_do_nothing_when_there_is_nothing_to_select():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("draft")

    for key in ("alt_up", "alt_down", "delete"):
        harness.press(key)

    assert app.composer.text == "draft", "Delete with nothing highlighted is still the composer's"
    assert app.follow_ups.selected is None
    await _stop(app)


async def test_the_plain_arrows_and_enter_belong_to_the_composer_when_nothing_is_highlighted():
    """Up and Down are history and the cursor until a message is highlighted; Enter still sends."""
    app, harness = await _running_with("a", "b")

    harness.press("up")
    harness.press("down")
    assert app.follow_ups.messages == ("a", "b") and app.follow_ups.selected is None
    harness.write("typed")
    harness.press("enter")
    assert app.app.screens.top.name == "page", "Enter asked what the typed message is"
    await _stop(app)


async def test_the_follow_up_keys_are_off_while_a_question_is_on_screen():
    app, harness = await _running_with("a", "b")
    harness.write("another")
    harness.press("enter")
    assert app.app.screens.top.name == "page"

    harness.press("alt_up")

    assert app.follow_ups.selected is None, "the question has the keys"
    await _stop(app)


async def test_the_highlight_stays_on_the_same_message_when_the_first_one_is_sent():
    """The head goes out and every row moves up one; the highlight moves with its message."""
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_up")  # c
    assert app.follow_ups.selected == 2

    app._start_follow_up()  # what the end of the running request does

    assert app.follow_ups.messages == ("b", "c")
    assert app.follow_ups.selected == 1, "still on c"
    app._start_follow_up()
    assert app.follow_ups.messages == ("c",) and app.follow_ups.selected == 0
    app._start_follow_up()
    assert app.follow_ups.messages == () and app.follow_ups.selected is None, "its message was sent"
    app.agent.runtime.client.released.set()
    await _until_idle(app)


async def test_the_keys_line_is_on_screen_and_changes_when_a_message_is_highlighted():
    """The point of the hint: a reader who never read the docs can see what to press."""
    app, harness = await _running_with("a", "b")
    harness.resize(110, 24)

    idle = harness.render().text
    assert f"{OPTION}+\u2191/\u2193 to select" in idle and "\u2022 a" in idle and "follow-up" in idle

    harness.press("alt_up")
    chosen = harness.render().text
    for shown in ("\u2191/\u2193 select", f"{OPTION}+\u2191/\u2193 reorder", "enter edit", "del remove", "esc done"):
        assert shown in chosen
    assert "\u25b8 b" in chosen
    await _stop(app)


async def test_option_and_plain_arrows_work_from_the_bytes_a_terminal_sends():
    """The whole path: terminal bytes, decoder, bridge, keymap — in each spelling a terminal uses."""
    app, harness = await _running_with("a", "b", "c")

    _press_bytes(harness, b"\x1b[1;3A")  # option+up, xterm modifiers: walks in, at c
    assert app.follow_ups.selected == 2
    _press_bytes(harness, b"\x1b[A")  # plain up: the highlight, to b
    assert app.follow_ups.selected == 1 and app.follow_ups.messages == ("a", "b", "c")
    _press_bytes(harness, b"\x1b\x1b[A")  # option+up as "Option sends Esc+": moves b, never Escape then Up
    assert app.follow_ups.messages == ("b", "a", "c") and app.follow_ups.selected == 0
    assert app.busy is True and not app.task.done(), "the second spelling did not stop the request"
    _press_bytes(harness, b"\x1b[1;3B")  # option+down: back
    assert app.follow_ups.messages == ("a", "b", "c") and app.follow_ups.selected == 1
    await _stop(app)


async def test_delete_removes_the_highlighted_follow_up_and_the_highlight_stays_in_its_place():
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_down")  # a
    harness.press("down")  # b

    harness.press("delete")

    assert app.follow_ups.messages == ("a", "c")
    assert app.follow_ups.selected == 1, "c moved up into the place b left, and is highlighted"
    await _stop(app)


async def test_deleting_the_last_row_moves_the_highlight_to_the_one_before_it():
    app, harness = await _running_with("a", "b")
    harness.press("alt_up")  # b, the last

    harness.press("delete")

    assert app.follow_ups.messages == ("a",) and app.follow_ups.selected == 0
    await _stop(app)


async def test_deleting_the_only_follow_up_empties_the_list_and_gives_the_rows_back():
    app, harness = await _running_with("only")
    harness.press("alt_up")

    harness.press("delete")

    assert app.follow_ups.messages == () and app.follow_ups.selected is None
    assert app.follow_ups.preferred_height() == 0, "the ctx collapses"
    await _stop(app)


@pytest.mark.parametrize("key", ["backspace", "delete"])
async def test_both_the_key_a_mac_calls_delete_and_the_one_everywhere_else_remove_it(key):
    app, harness = await _running_with("a", "b")
    harness.press("alt_up")

    harness.press(key)

    assert app.follow_ups.messages == ("a",)
    await _stop(app)


async def test_a_removed_follow_up_is_never_sent():
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_down")  # a
    harness.press("down")  # b
    harness.press("delete")

    app.agent.runtime.client.released.set()
    await _until_idle(app)

    assert app.agent.runtime.client.messages == ["first", "a", "c"]


async def test_the_line_above_the_composer_names_what_was_removed():
    app, harness = await _running_with("a long message that says what it was for and then goes on and on")
    harness.press("alt_up")

    harness.press("delete")

    shown = app._flash[0]
    assert shown.startswith("removed follow-up: a long message that says what it was")
    assert shown.endswith("\u2026"), "long messages are cut, the way the row cuts them"
    await _stop(app)


async def test_removing_a_row_above_a_message_being_edited_keeps_its_slot_right():
    """The edited message goes back where it was *among the others*, and the others moved."""
    app, harness = await _running_with("a", "b", "c", "d")
    harness.press("alt_up")  # d
    harness.press("up")  # c
    harness.press("enter")  # c is in the composer, slot 2, list a b d
    assert app._editing_slot == 2
    harness.press("alt_down")  # walks in at a
    harness.press("delete")  # a is gone: b d, and b is highlighted
    assert app.follow_ups.selected == 0
    harness.press("escape")  # let go, so that Enter sends the draft instead of editing b

    harness.press("enter")  # send c back

    assert app.follow_ups.messages == ("b", "c", "d"), "still between b and d"
    await _stop(app)


async def test_backspace_still_edits_the_draft_when_nothing_is_highlighted():
    """The keys are the list's only while a message is highlighted."""
    app, harness = await _running_with("a")
    harness.write("typed")

    harness.press("backspace")
    harness.press("delete")

    assert app.composer.text == "type"
    assert app.follow_ups.messages == ("a",)
    await _stop(app)


async def test_delete_works_from_the_bytes_a_terminal_sends():
    """Backspace is 0x7f and forward delete is CSI 3~: both arrive as keys the list binds."""
    app, harness = await _running_with("a", "b", "c")
    _press_bytes(harness, b"\x1b[1;3A")  # alt+up: c
    _press_bytes(harness, b"\x7f")
    assert app.follow_ups.messages == ("a", "b")
    _press_bytes(harness, b"\x1b[3~")
    assert app.follow_ups.messages == ("a",)
    await _stop(app)


async def test_the_keys_line_lists_delete_beside_edit():
    app, harness = await _running_with("a", "b")
    harness.resize(110, 24)
    harness.press("alt_up")

    text = harness.render().text
    assert "enter edit" in text and "del remove" in text
    assert text.index("enter edit") < text.index("^S steer") < text.index("del remove")
    await _stop(app)


async def test_after_a_stop_the_next_reply_that_completes_releases_the_held_follow_ups_behind_it():
    """The whole shape of it: stop, say something else, and when *that* finishes, the list goes on."""
    app, harness = await _running_with("one", "two")
    await _stop(app)
    assert app.follow_ups.messages == ("one", "two")

    harness.write("do this instead")
    harness.press("enter")
    app.agent.runtime.client.released.set()
    await _until_idle(app)

    assert app.agent.runtime.client.messages == ["first", "do this instead", "one", "two"]
    assert app.follow_ups.messages == () and app.busy is False


async def test_the_list_waits_while_nothing_is_running_and_says_what_it_is_waiting_for():
    app, harness = await _running_with("one")
    harness.resize(110, 24)
    assert "sent in order after a reply completes" in harness.render().text

    await _stop(app)

    assert "held until your next reply completes" in harness.render().text
    assert "sent in order after a reply completes" not in harness.render().text


async def test_stopping_a_follow_ups_own_turn_leaves_the_rest_held():
    """Stopped is stopped, whether the turn was typed or released from the list."""
    app, _ = await _running_with("one", "two", "three")
    client = app.agent.runtime.client
    original = app.task

    # The end of a reply: "first" finishes and "one" goes out as a turn of its own, which then does not end.
    client.hold = False
    client.block = True
    client.released.set()
    await asyncio.wait_for(original, 2.0)
    for _ in range(50):
        if client.messages[-1:] == ["one"]:
            break
        await asyncio.sleep(0)
    assert client.messages == ["first", "one"]
    assert app.follow_ups.messages == ("two", "three") and app._turn_running

    await _stop(app)  # the reader stops that turn

    assert client.messages == ["first", "one"], "two and three never went out"
    assert app.follow_ups.messages == ("two", "three"), "and are not given up"
    assert app._follow_ups_held


async def test_a_message_edited_while_the_list_is_held_is_sent_now_and_the_rest_follow_it():
    """With nothing running Enter means send, so an edited follow-up becomes the next reply."""
    app, harness = await _running_with("one", "two")
    await _stop(app)
    harness.press("alt_up")  # two
    harness.press("enter")
    assert app.composer.text == "two" and app.follow_ups.messages == ("one",)
    harness.write(" first, please")

    harness.press("enter")
    app.agent.runtime.client.released.set()
    await _until_idle(app)

    assert app.agent.runtime.client.messages == ["first", "two first, please", "one"]
    assert app._editing_slot is None


async def test_a_command_queued_behind_a_stopped_request_still_runs_but_the_list_stays_held():
    app, harness = await _running_with("one")
    ran: list[str] = []

    async def spy(context: CommandContext) -> CommandResult:
        ran.append(context.argument)
        return CommandResult()

    app.commands = (*app.commands, Command("/later", "queued", "app", spy, when_busy="queue"))
    harness.write("/later what is parse()?")
    harness.press("enter")

    await _stop(app)
    if app.task is not None:
        await asyncio.gather(app.task, return_exceptions=True)

    assert ran == ["what is parse()?"], "it was typed as a command and asked for"
    assert app.follow_ups.messages == ("one",) and app.agent.runtime.client.messages == ["first"]


async def test_a_new_session_hands_the_held_follow_ups_back_because_their_conversation_is_over():
    app, harness = await _running_with("one", "two")
    await _stop(app)

    harness.write("/new")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.follow_ups.messages == ()
    assert app.composer.text == "one\n\ntwo"
    assert any("2 held follow-ups are back in the draft" in e.text for e in app.transcript.entries)
    assert app.agent.runtime.client.messages == ["first"], "nothing was sent into the new conversation"


async def test_resuming_another_session_hands_the_held_follow_ups_back_too(tmp_path):
    app = await _seeded_app(tmp_path, turns=2)
    harness = _harness(app)
    app.agent.runtime.client.hold = True
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    await _send_during_run(harness, "a follow-up", "f")
    await _stop(app)
    assert app.follow_ups.messages == ("a follow-up",)

    app.select_session("previous")
    await asyncio.wait_for(app.task, 2.0)

    assert app.follow_ups.messages == () and app.composer.text == "a follow-up"
    assert any("1 held follow-up is back in the draft" in e.text for e in app.transcript.entries)


async def test_a_completed_command_releases_the_follow_ups_that_waited_for_it():
    app = build_app(hold=True)
    harness = _harness(app)
    harness.write("/compact")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("and then summarize")
    harness.press("enter")

    app.agent.runtime.client.released.set()
    await _until_idle(app)

    assert app.agent.runtime.client.messages == ["and then summarize"]


async def test_a_list_emptied_while_held_does_not_hold_the_messages_that_come_after():
    """The hold is about the messages that were waiting at the stop, not about the session."""
    app, harness = await _running_with("one")
    await _stop(app)
    harness.press("alt_up")
    harness.press("delete")
    assert app.follow_ups.messages == ()

    app.agent.runtime.client.hold = True
    harness.write("/compact")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("and then summarize")
    harness.press("enter")
    assert app.follow_ups.messages == ("and then summarize",)
    app.agent.runtime.client.released.set()
    await _until_idle(app)

    assert app.agent.runtime.client.messages == ["first", "and then summarize"]


async def test_sending_an_edited_follow_up_while_idle_leaves_no_stale_slot_behind():
    """Otherwise the next message typed during a request is taken for the edited one, put into
    the list without asking, and never offered the choice of steering."""
    app, harness = await _running_with("one", "two")
    await _stop(app)
    harness.press("alt_up")
    harness.press("enter")  # "two" is in the composer, with its slot remembered
    harness.press("enter")  # nothing is running: it is simply sent
    await asyncio.sleep(0)  # and its turn starts
    assert app.busy and app._editing_slot is None

    harness.write("another thought")
    harness.press("enter")

    assert app.app.screens.top.name == "page", "a new message during a request is asked about again"
    await _stop(app)


# -- the copy pill, and what it says about where the text went --------------------------------


def _flash_row(app: ZettCodeApp, harness: Harness) -> tuple[str, tuple[Span, ...]]:
    """Return the flash row as drawn: its text, and the styled pieces it is made of."""
    snapshot = harness.render()
    y = app.flash_line.rect.y
    return snapshot.lines[y], snapshot.styled[y]


@pytest.mark.parametrize("theme", [DARK, LIGHT], ids=["dark", "light"])
async def test_a_copy_is_a_pill_on_the_themes_emphasis_fill_with_a_check_in_front(theme):
    """A copy leaves nothing else on screen to show it happened, so it is seen: the words on
    a fill, a check mark in front, the mark in the brighter accent."""
    app = build_app()
    app.app.theme = theme
    harness = _harness(app)

    app.app.copy("six chars")
    line, spans = _flash_row(app, harness)

    pieces = [span for span in spans if span.text.strip()]
    assert [span.text.strip() for span in pieces] == ["\u2713", "copied 9 chars to clipboard"]
    mark, words = pieces
    assert mark.style.background == words.style.background == theme.selection
    assert mark.style.foreground == theme.accent_bright and mark.style.bold
    assert words.style.foreground == theme.text, "the words are the body colour, not the accent"
    assert "\u2713 copied 9 chars to clipboard" in line


async def test_the_pills_fill_covers_the_words_and_the_space_around_them_and_stops_there():
    """A pill, not a stripe: the cells either side of it keep the terminal's own background."""
    app = build_app()
    harness = _harness(app)

    app.app.copy("six chars")
    line, spans = _flash_row(app, harness)
    fill = app.app.theme.selection

    painted = "".join(span.text for span in spans if span.style.background == fill)
    assert painted == " \u2713 copied 9 chars to clipboard ", "one space of padding each side"
    unpainted = "".join(span.text for span in spans if span.style.background != fill)
    assert unpainted.strip() == "", "nothing else on the row has the fill"
    assert line.index(painted) > 10 and line.rstrip().endswith("clipboard"), "and it is centred, not full width"


async def test_a_pill_is_the_same_width_as_its_words_so_it_never_clips_a_narrow_row():
    app = build_app()
    app.app.resize(30, 14)
    harness = _harness(app)

    app.app.copy("six chars")
    line, _ = _flash_row(app, harness)

    assert "copied 9 chars" in line


async def test_a_plain_flash_is_still_the_accents_text_without_a_fill():
    """Only a success is a pill; a hint such as "finish the draft first" stays quiet."""
    app = build_app()
    harness = _harness(app)

    app.flash("finish or clear the draft")
    _, spans = _flash_row(app, harness)

    shown = [span for span in spans if span.text.strip()]
    assert [span.text for span in shown] == ["finish or clear the draft"]
    assert shown[0].style.background is None and shown[0].style.foreground == app.app.theme.accent


async def test_over_ssh_the_line_says_the_text_was_sent_to_your_terminal_not_that_it_was_copied(monkeypatch):
    """The program is on another machine and a terminal may refuse, so "copied to clipboard"
    would claim a result it cannot check on a machine it is not on."""
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 51234 10.0.0.9 22")
    app = build_app()
    harness = _harness(app)

    app.app.copy("six chars")

    assert app._flash_text() == "sent 9 chars to your terminal's clipboard"
    assert "\u2713 sent 9 chars to your terminal's clipboard" in _flash_row(app, harness)[0]


async def test_the_override_decides_the_wording_as_well_as_the_route(monkeypatch):
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 51234 10.0.0.9 22")
    monkeypatch.setenv("ZETTCODE_CLIPBOARD", "system")
    app = build_app()

    app.app.copy("six chars")

    assert app._flash_text() == "copied 9 chars to clipboard", "the line is about the route actually taken"


async def test_removing_a_follow_up_uses_the_same_pill():
    app, harness = await _running_with("a")
    harness.press("alt_up")
    harness.press("delete")

    _, spans = _flash_row(app, harness)

    assert any(span.style.background == app.app.theme.selection for span in spans)
    await _stop(app)


async def test_a_hint_flash_is_not_a_success():
    """ "finish or clear the draft" is the shell asking for something, not something that worked."""
    app, harness = await _running_with("a", "b")
    harness.write("draft")
    harness.press("alt_up")
    harness.press("enter")

    assert app._flash[2] == "info"
    await _stop(app)


async def test_over_ssh_ctrl_v_does_not_look_at_the_servers_clipboard_and_says_why(monkeypatch):
    """The clipboard this process can read is the server's: an image copied on the reader's own
    machine can never be there, and a server rarely has a clipboard tool. So it does not look —
    which is also what keeps a missing tool, or a stuck one, from mattering."""
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 51234 10.0.0.9 22")
    looked: list[bool] = []
    monkeypatch.setattr(keys_module, "read_image", lambda: looked.append(True))
    app = build_app()
    harness = _harness(app)

    harness.press("ctrl_v")

    assert looked == [], "the server's clipboard was not read"
    notice = next(e.text for e in app.transcript.entries if e.kind == "notice")
    assert "over ssh" in notice and "terminal carries text, not pictures" in notice
    assert "by path" in notice and "ZETTCODE_CLIPBOARD=system" in notice, "and it says what to do instead"


async def test_over_ssh_the_reader_can_still_ask_for_the_servers_clipboard(monkeypatch):
    """An X display forwarded over ssh makes it the right one, and the reader can say so."""
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 51234 10.0.0.9 22")
    monkeypatch.setenv("ZETTCODE_CLIPBOARD", "system")
    looked: list[bool] = []
    monkeypatch.setattr(keys_module, "read_image", lambda: looked.append(True))
    app = build_app()
    harness = _harness(app)

    harness.press("ctrl_v")

    assert looked == [True]
    assert [e.text for e in app.transcript.entries if e.kind == "notice"] == ["no image on the clipboard"]


async def test_a_clipboard_read_that_fails_is_an_error_row_not_the_end_of_the_session(monkeypatch):
    """The crash from a real session: the exception left the key handler, crossed the event
    loop, and the program exited with a traceback — the reader's whole conversation with it."""

    def broken():
        raise FileNotFoundError(2, "No such file or directory", "wl-paste")

    monkeypatch.setattr(keys_module, "read_image", broken)
    app = build_app()
    harness = _harness(app)

    harness.press("ctrl_v")  # does not raise

    errors = [e.text for e in app.transcript.entries if e.level == "error"]
    assert len(errors) == 1 and errors[0].startswith("could not read the clipboard: ")
    assert "wl-paste" in errors[0], "and it says what failed"
    harness.write("still here")
    assert app.composer.text == "still here", "the shell keeps working"
    assert not harness.exited


async def test_on_the_readers_own_machine_an_empty_image_paste_stays_short(monkeypatch):
    monkeypatch.setattr(keys_module, "read_image", lambda: None)
    app = build_app()
    harness = _harness(app)

    harness.press("ctrl_v")

    assert [e.text for e in app.transcript.entries if e.kind == "notice"] == ["no image on the clipboard"]


# -- a message longer than its row says so, in both queues, and Option-Up works in VS Code --------


def _first_row(queue, message: str, width: int) -> str:
    """Return the row a queue draws for one message, with the badge and the margin taken off."""
    queue.set_messages([message])
    row = Harness(queue, width=width, height=2).text().splitlines()[0]
    return row.strip()


@pytest.mark.parametrize("queue_type", [FollowUpQueue, SteeringQueue], ids=["follow-up", "steering"])
def test_a_message_that_runs_past_the_end_of_its_row_is_cut_with_an_ellipsis(queue_type):
    message = "please refactor the whole storage layer so that every session keeps its own metadata file"

    row = _first_row(queue_type(), message, width=50)

    assert "\u2026" in row, "something was cut, and the row says so"
    assert message not in row and "please refactor the whole" in row


@pytest.mark.parametrize("queue_type", [FollowUpQueue, SteeringQueue], ids=["follow-up", "steering"])
def test_a_message_with_more_lines_than_one_shows_its_first_line_and_an_ellipsis(queue_type):
    """The bug: the steering list showed a pasted block as its first line alone, and nothing said
    the rest was there. The follow-up list always did; they now agree."""
    message = "first line of a pasted block\nsecond line\nthird line"

    row = _first_row(queue_type(), message, width=80)

    assert "first line of a pasted block \u2026" in row
    assert "second line" not in row and "third line" not in row
    assert "\n" not in row


@pytest.mark.parametrize("queue_type", [FollowUpQueue, SteeringQueue], ids=["follow-up", "steering"])
def test_a_one_line_message_that_fits_is_shown_whole_with_no_ellipsis(queue_type):
    row = _first_row(queue_type(), "run the tests", width=80)

    assert "run the tests" in row and "\u2026" not in row


@pytest.mark.parametrize("queue_type", [FollowUpQueue, SteeringQueue], ids=["follow-up", "steering"])
def test_leading_blank_lines_and_windows_line_endings_do_not_hide_the_message(queue_type):
    """The first *line with something on it* is what the row shows."""
    leading = _first_row(queue_type(), "\n\n  fix the parser\nthen the lexer", width=80)
    windows = _first_row(queue_type(), "fix the parser\r\nthen the lexer", width=80)

    assert "fix the parser \u2026" in leading and "fix the parser \u2026" in windows


@pytest.mark.parametrize("queue_type", [FollowUpQueue, SteeringQueue], ids=["follow-up", "steering"])
def test_a_wide_character_message_is_cut_by_columns_not_by_characters(queue_type):
    """Each of these takes two columns, so counting characters would draw past the row."""
    message = "\u8bf7\u628a\u6240\u6709\u4f1a\u8bdd\u7684\u5143\u6570\u636e\u5355\u72ec\u5b58\u6210\u4e00\u4e2a\u6587\u4ef6\u5e76\u66f4\u65b0\u6240\u6709\u6d4b\u8bd5"
    queue = queue_type()
    queue.set_messages([message])

    lines = Harness(queue, width=40, height=2).text().splitlines()

    assert "\u2026" in lines[0] and all(display_width(line) <= 40 for line in lines)


@pytest.mark.parametrize("queue_type", [FollowUpQueue, SteeringQueue], ids=["follow-up", "steering"])
def test_a_queue_asks_for_the_width_of_the_one_line_it_will_draw_not_of_the_whole_message(queue_type):
    """Measuring the raw text counted a line break as a column and the lines after the first as width."""
    from zettcode.tui import Constraints

    plain, multi = queue_type(), queue_type()
    plain.set_messages(["first line of a block \u2026"])
    multi.set_messages(["first line of a block\n" + "x" * 200])

    wide = Constraints(max_width=500, max_height=10)

    assert multi.measure(wide).width == plain.measure(wide).width


def test_the_two_queues_draw_the_same_text_for_the_same_message():
    """One rule for "this message is longer than its row", kept in one place.

    The badges differ in width (``follow-up`` and ``steer``), so a message too long for the row is
    cut in a different place in each; what must agree is everything that does not depend on that.
    """

    def drawn(queue, badge: str, marker: str, message: str) -> str:
        return _first_row(queue, message, 70).replace(badge, "").strip().lstrip(marker).strip()

    for message in ("short", "line one\nline two", "\n\n  padded\nmore"):
        follow = drawn(FollowUpQueue(), "follow-up", "\u2022", message)
        steer = drawn(SteeringQueue(), "steer", "\u21b3", message)
        assert follow == steer, message.replace("\n", "\\n")

    follow = drawn(FollowUpQueue(), "follow-up", "\u2022", "x" * 300)
    steer = drawn(SteeringQueue(), "steer", "\u21b3", "x" * 300)
    assert follow.endswith("\u2026") and steer.endswith("\u2026"), "both say it was cut"
    short, long = sorted((follow, steer), key=len)
    assert long.startswith(short.rstrip("\u2026")), "and both show the start of the same text"


async def test_vscode_sends_control_for_option_up_and_down_and_they_work_the_same():
    """VS Code's terminal has a keybinding that sends the bytes of Ctrl-Up and Ctrl-Down when
    Option-Up and Option-Down are pressed, so the program is told Ctrl and never Alt there. iTerm2
    sends the Alt form. The same key, in both spellings, has to do the same thing."""
    app, harness = await _running_with("a", "b", "c")

    _press_bytes(harness, b"\x1b[1;5A")  # VS Code: Option-Up arrives as Ctrl-Up; walks in at the last row
    assert app.follow_ups.selected == 2
    _press_bytes(harness, b"\x1b[A")  # plain Up moves the highlight to b
    _press_bytes(harness, b"\x1b[1;5A")  # VS Code Option-Up moves b ahead of a
    assert app.follow_ups.messages == ("b", "a", "c") and app.follow_ups.selected == 0
    _press_bytes(harness, b"\x1b[1;5B")  # VS Code Option-Down moves it back
    assert app.follow_ups.messages == ("a", "b", "c") and app.follow_ups.selected == 1
    assert app.busy is True and not app.task.done(), "none of it stopped the request"
    await _stop(app)


async def test_the_alt_and_control_spellings_end_in_exactly_the_same_place():
    """Same keys through both spellings from the same start: the result must not depend on the terminal."""
    ends = []
    for up, down in ((b"\x1b[1;3A", b"\x1b[1;3B"), (b"\x1b[1;5A", b"\x1b[1;5B")):
        app, harness = await _running_with("a", "b", "c", "d")
        for raw in (up, b"\x1b[A", up, down, down, down):
            _press_bytes(harness, raw)
        ends.append((app.follow_ups.messages, app.follow_ups.selected))
        await _stop(app)

    assert ends[0] == ends[1]


async def test_message_navigation_hint_is_at_the_bottom_right_when_the_keys_are_available():
    from zettcode.tui import OPTION

    hint = f"{OPTION.capitalize()}+↑/↓ jump to message"
    app = build_app([])
    harness = _harness(app)
    harness.resize(120, 24)
    assert harness.render().text.splitlines()[-1].rstrip().endswith(hint)

    harness.resize(26, 24)
    bottom = harness.render().text.splitlines()[-1]
    assert "PgUp/PgDn scroll" in bottom and hint not in bottom

    queued, queued_harness = await _running_with("follow-up")
    queued_harness.resize(120, 24)
    assert hint not in queued_harness.render().text.splitlines()[-1]
    await _stop(queued)
    queued.app.close()
    app.app.close()


async def test_ctrl_o_is_at_the_bottom_right_only_while_a_foldable_tool_is_present():
    app = build_app([])
    harness = _harness(app)
    harness.resize(120, 24)

    def hint() -> str:
        return harness.render().text.splitlines()[-1].rstrip()

    app.transcript.start_tool("c1", "bash", {"command": "echo hi"})
    assert not hint().endswith("Ctrl+O fold tools"), "a running tool has no body to fold yet"
    app.transcript.complete_tool("c1", "hi", wait=False)
    assert hint().endswith("Ctrl+O fold tools")
    app.transcript.clear()
    assert not hint().endswith("Ctrl+O fold tools"), "clearing the conversation drops the tool rows too"
    app.app.close()


async def test_status_shortcuts_rotate_without_continuous_frames_and_stop_on_close(monkeypatch):
    from zettcode.app.ui.widgets.root import ZettCodeRoot

    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    callbacks = []

    def schedule(delay, callback, *args, **kwargs):
        if getattr(callback, "__func__", None) is ZettCodeRoot._advance_shortcut:
            assert delay == 5
            callbacks.append(callback)
            delay = 3600  # This test drives the registered callback, not the wall clock.
        return call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", schedule)
    app = build_app([])
    harness = _harness(app)
    harness.resize(80, 24)
    app._usage = UsageSnapshot(
        input_tokens=22_000, output_tokens=600, cache_read_tokens=17_000, seconds=6.0, requests=2, context_tokens=64_000
    )
    root = app.root
    scheduler = app.app.scheduler
    wake = asyncio.Event()
    scheduler.on_request = wake.set
    left = app._status_left().text
    right_width = app._status_right().width

    def next_hint(expected):
        scheduler.poll()
        wake.clear()
        assert len(callbacks) == 1
        assert root._shortcut_timer is not None
        root._shortcut_timer.cancel()
        callbacks.pop()()
        assert wake.is_set() and scheduler.pending and not scheduler.animating
        bottom = harness.render().text.splitlines()[-1].rstrip()
        assert bottom.endswith(expected)
        assert (
            sum(key in bottom for key in ("PgUp/PgDn", "Shift+Tab", "Ctrl+\\", "Ctrl+O", "Ctrl+L", "Ctrl+D", "+↑/↓"))
            <= 1
        )
        assert "Ctrl+T" not in bottom

    try:
        for expected in (
            "PgUp/PgDn scroll",
            "Ctrl+Shift+←/→ prev/next",
            "Ctrl+X k switch",
            "Ctrl+X n new",
            "Shift+Tab sidebar",
            "Ctrl+\\ toggle",
            "Ctrl+O fold tools",
            "Ctrl+L redraw",
            "Ctrl+D exit",
            "jump to message",
        ):
            next_hint(expected)
            assert app._status_right().width == right_width
            assert app._status_left().text == left

        harness.write("draft")
        # A draft no longer hides the exit hint: the quit key leaves from any focus, so the same ten hints rotate.
        for expected in (
            "PgUp/PgDn scroll",
            "Ctrl+Shift+←/→ prev/next",
            "Ctrl+X k switch",
            "Ctrl+X n new",
            "Shift+Tab sidebar",
            "Ctrl+\\ toggle",
            "Ctrl+O fold tools",
            "Ctrl+L redraw",
            "Ctrl+D exit",
            "jump to message",
        ):
            next_hint(expected)
    finally:
        timer = root._shortcut_timer
        app.app.close()
    assert timer is not None and timer.cancelled()
    assert root._shortcut_timer is None


async def test_control_up_is_the_lists_while_there_is_one_and_otherwise_walks_back_through_the_messages():
    """The list takes Ctrl-Up only while it has something in it; with none, the key goes back a message.

    A handler that was always on would say "handled" with nothing done. These two uses of the key share it, and which
    one applies is decided by whether there is a list: with one, the list; without, the jump (which handles the key
    even at the top of a short conversation, where there is no further to go, so that it is never the composer's
    history and never reaches a binding below).
    """
    app, harness = await _running_with("a", "b")
    heard: list[str] = []

    def probe(event, host) -> bool:
        heard.append("probe")
        return True

    app.app.commands.add("probe_control_up", probe)
    app.app.keymap.bind("ctrl_up", "probe_control_up")  # an ordinary binding: below the list's capture one

    _press_bytes(harness, b"\x1b[1;5A")
    assert heard == [] and app.follow_ups.selected == 1, "with a list, the list takes it"

    await _stop(app)
    app2 = build_app(block=True)
    harness2 = _harness(app2)
    app2.app.commands.add("probe_control_up", probe)
    app2.app.keymap.bind("ctrl_up", "probe_control_up")
    harness2.write("first")
    harness2.press("enter")
    await asyncio.sleep(0)

    _press_bytes(harness2, b"\x1b[1;5A")

    assert heard == [], "with no list, the key is the jump to the previous message, not anyone else's"
    assert app2.follow_ups.selected is None
    await _stop(app2)
    await _stop(app2)


async def test_control_up_is_the_composers_own_when_there_is_no_follow_up_list():
    """The binding applies only while a list exists; otherwise the key is left to whoever else wants it."""
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("a draft")

    _press_bytes(harness, b"\x1b[1;5A")
    _press_bytes(harness, b"\x1b[1;5B")

    assert app.composer.text == "a draft" and app.follow_ups.selected is None
    assert app.busy is True, "and it did not stop the request"
    await _stop(app)


# -- the model a session last used: recorded when a turn ends, restored when the session is resumed --


def _recorded(app: ZettCodeApp) -> dict[str, str]:
    """What the fake store was told each session used."""
    return dict(app.agent.runtime.persistence.models)


async def _one_turn(app: ZettCodeApp, harness: Harness, text: str = "hello") -> None:
    harness.write(text)
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)


async def test_a_turn_records_the_model_it_used_in_its_session():
    app = build_app()
    harness = _harness(app)

    await _one_turn(app, harness)

    assert _recorded(app) == {"session-0001": "gpt-5-mini"}


async def test_the_name_recorded_is_the_one_the_model_picker_shows():
    """`display_model` when there is one, because that is what the reader chose and what a later
    start has to find again."""
    app = build_app()
    harness = _harness(app)
    app.change_model("GPT-4o")

    await _one_turn(app, harness)

    assert _recorded(app) == {"session-0001": "GPT-4o"}


async def test_a_model_chosen_part_way_through_is_what_the_next_turn_records():
    app = build_app()
    harness = _harness(app)
    await _one_turn(app, harness, "first")
    app.change_model("GPT-4o")
    assert _recorded(app) == {"session-0001": "gpt-5-mini"}, "choosing is not using: nothing is written yet"

    await _one_turn(app, harness, "second")

    assert _recorded(app) == {"session-0001": "GPT-4o"}


async def test_a_turn_that_was_stopped_still_records_the_model_it_used():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)

    await _stop(app)

    assert _recorded(app) == {"session-0001": "gpt-5-mini"}


async def test_a_turn_that_failed_still_records_the_model_it_used():
    app = build_app()
    harness = _harness(app)

    real_stream = app.agent.runtime.client.stream
    app.agent.runtime.client.stream = lambda *args, **kwargs: _fail_after(real_stream, args, kwargs)
    harness.write("first")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert _recorded(app) == {"session-0001": "gpt-5-mini"}


async def _fail_after(real_stream, args, kwargs):
    async for event in real_stream(*args, **kwargs):
        yield event
    raise RuntimeError("provider down")


async def test_a_side_question_records_nothing_because_it_is_not_part_of_the_conversation():
    app = build_app()

    async for _ in app.agent.stream(("what does parse() do?",), side=True):
        pass

    assert _recorded(app) == {}


async def test_the_same_model_turn_after_turn_is_recorded_each_time_without_complaint():
    app = build_app()
    harness = _harness(app)

    for index in range(3):
        await _one_turn(app, harness, f"turn {index}")

    assert _recorded(app) == {"session-0001": "gpt-5-mini"}


async def test_a_store_that_fails_while_recording_does_not_fail_the_turn(tmp_path):
    app = build_app()
    harness = _harness(app)

    def broken(session_id: str, model: str, **context) -> bool:
        raise OSError("read-only store")

    app.agent.runtime.persistence.set_model = broken

    await _one_turn(app, harness)

    errors = [entry.text for entry in app.transcript.entries if getattr(entry, "level", None) == "error"]
    assert errors == [], "a store that cannot be written is not the conversation's problem"
    assert app.busy is False
    assert any(entry.kind == "wait" and entry.text.startswith("Processed for ") for entry in app.transcript.entries)


async def _app_whose_stored_session_used(tmp_path, model: str | None) -> ZettCodeApp:
    app = await _seeded_app(tmp_path, turns=2)
    if model is not None:
        app.agent.runtime.persistence.store.set_model("previous", model)
    return app


async def test_resuming_a_session_switches_to_the_model_it_last_used(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, "GPT-4o")
    assert app.agent.active_model.shown_name == "gpt-5-mini"

    await app.resume_session("previous")

    assert app.agent.active_model.shown_name == "GPT-4o"
    assert app.agent.runtime.active_model.shown_name == "GPT-4o"


async def test_the_reader_is_told_the_model_was_switched_on_resume(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, "GPT-4o")

    await app.resume_session("previous")

    announcements = [entry.text for entry in app.transcript.entries if entry.kind == "announcement"]
    assert announcements == ["Model set to GPT-4o, the one this session last used."]


async def test_the_next_turn_after_a_resume_goes_out_on_the_restored_model(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, "GPT-4o")
    await app.resume_session("previous")
    harness = _harness(app)

    harness.write("continue")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.runtime.client.models[-1] == "gpt-4o", "the provider the turn was sent to is the restored one"


async def test_the_header_shows_the_restored_model(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, "GPT-4o")
    app.app.resize(100, 20)
    harness = _harness(app)

    await app.resume_session("previous")

    assert "GPT-4o" in harness.render().text.splitlines()[0]


async def test_resuming_with_the_model_already_in_use_says_nothing(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, "gpt-5-mini")

    await app.resume_session("previous")

    assert app.agent.active_model.shown_name == "gpt-5-mini"
    assert not [e for e in app.transcript.entries if e.kind in ("announcement", "notice")]


async def test_resuming_a_session_that_never_recorded_a_model_keeps_the_one_in_use(tmp_path):
    """An older session, or one that has not had a turn yet: nothing to restore, so nothing is changed."""
    app = await _app_whose_stored_session_used(tmp_path, None)
    app.change_model("GPT-4o")

    await app.resume_session("previous")

    assert app.agent.active_model.shown_name == "GPT-4o"
    assert not [e for e in app.transcript.entries if e.kind == "announcement"]
    assert not [e for e in app.transcript.entries if e.kind == "notice"]


async def test_resuming_a_session_switches_to_the_level_it_last_ran_at(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, None)
    app.agent.runtime.persistence.store.set_effort("previous", "high", default="medium")
    app.change_effort("low")

    await app.resume_session("previous")

    assert app.agent.runtime.effort is ReasoningEffort.HIGH
    announcements = [entry.text for entry in app.transcript.entries if entry.kind == "announcement"]
    assert announcements == ["Reasoning set to high, the level this session last used."]


async def test_resuming_at_the_level_already_in_force_says_nothing(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, None)
    app.agent.runtime.persistence.store.set_effort("previous", "high", default="medium")
    app.change_effort("high")

    await app.resume_session("previous")

    assert not [e for e in app.transcript.entries if e.kind == "announcement"]


async def test_a_model_no_longer_in_the_configuration_is_not_guessed_at_and_the_reader_is_told(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, "gpt-3-retired")

    await app.resume_session("previous")

    assert app.agent.active_model.shown_name == "gpt-5-mini"
    notices = [entry.text for entry in app.transcript.entries if entry.kind == "notice"]
    assert notices == [
        "This session last used gpt-3-retired, which is not in your configuration; staying on gpt-5-mini."
    ]


async def test_a_name_that_two_entries_share_is_not_guessed_at_either(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, "twin")
    twins = (
        ModelConfig(model="gpt-5-mini", token="t"),
        ModelConfig(model="a", display_model="twin", token="t"),
        ModelConfig(model="b", display_model="twin", token="t"),
    )
    app.agent.runtime.config.models = twins
    app.agent.runtime.active_model = twins[0]

    await app.resume_session("previous")

    assert app.agent.active_model is twins[0], "choosing between them would be a guess"
    assert any("twin" in entry.text and "not in your configuration" in entry.text for entry in app.transcript.entries)


async def test_restoring_at_startup_applies_the_model_the_same_way(tmp_path):
    """`--resume` goes through `restore_session`, not the panel; the model must follow there too."""
    app = await _app_whose_stored_session_used(tmp_path, "GPT-4o")

    app.restore_session("previous")

    assert app.agent.active_model.shown_name == "GPT-4o"
    assert [e.text for e in app.transcript.entries if e.kind == "announcement"] == [
        "Model set to GPT-4o, the one this session last used."
    ]


async def test_resuming_then_resuming_another_session_follows_each_ones_own_model(tmp_path):
    app = await _app_whose_stored_session_used(tmp_path, "GPT-4o")
    store = app.agent.runtime.persistence.store
    await store.append("other", "r", UserMessage(content="hi"))
    store.set_model("other", "gpt-5-mini")

    await app.resume_session("previous")
    assert app.agent.active_model.shown_name == "GPT-4o"
    await app.resume_session("other")

    assert app.agent.active_model.shown_name == "gpt-5-mini"


async def test_a_session_recorded_under_the_raw_model_name_still_finds_its_model_after_a_display_name_is_added(
    tmp_path,
):
    """It was recorded when the entry had no `display_model`, so it holds the raw name; the entry
    is shown as "GPT-4o" now. The configuration may be edited between runs."""
    app = await _app_whose_stored_session_used(tmp_path, "gpt-4o")

    await app.resume_session("previous")

    assert app.agent.active_model.shown_name == "GPT-4o"
    assert [e.text for e in app.transcript.entries if e.kind == "announcement"] == [
        "Model set to GPT-4o, the one this session last used."
    ]


def test_the_name_the_picker_showed_wins_over_a_model_that_happens_to_be_called_the_same():
    """A is shown as "b"; B's raw name is "b". Looking only by raw or display name would find both."""
    from zettcode.engine.core import ZettCodeEngine

    a = ModelConfig(model="a", display_model="b", token="t")
    b = ModelConfig(model="b", display_model="c", token="t")
    holder = type("Holder", (), {"config": type("C", (), {"models": (a, b)})(), "models": (a, b)})()

    assert ZettCodeEngine.find_model(holder, "b") is a
    assert ZettCodeEngine.find_model(holder, "c") is b, "and a display name is still found"
    assert ZettCodeEngine.find_model(holder, "a") is a, "and so is a raw one"


def test_a_name_two_entries_answer_to_in_the_second_step_is_not_guessed():
    from zettcode.engine.core import ZettCodeEngine

    a = ModelConfig(model="x", display_model="one", token="t")
    b = ModelConfig(model="x", display_model="two", token="t")
    holder = type("Holder", (), {"config": type("C", (), {"models": (a, b)})(), "models": (a, b)})()

    assert ZettCodeEngine.find_model(holder, "x") is None
    assert ZettCodeEngine.find_model(holder, "one") is a
    assert ZettCodeEngine.find_model(holder, "missing") is None


# -- what was typed before the application arrived is not lost when it does ----------------------------


def _placeholder_and_shell(tmp_path):
    """The placeholder the command line paints first, and the shell that is about to replace it."""
    shell = build_app()
    placeholder = TuiApp(boot_tree(tmp_path.resolve()), theme=DARK, auto_theme=False, width=60, height=14)
    placeholder.mount()
    return placeholder, shell


def _type_into(placeholder: TuiApp, text: str) -> None:
    for character in text:
        placeholder.dispatch(TextEvent(text=character))


def test_what_was_typed_into_the_placeholder_is_in_the_shells_composer_after_the_swap(tmp_path):
    """The bug: keystrokes land in the box that is on screen, and the shell takes 130 ms (700 to 1200
    after an install) to build; the draft was in the old box, which the swap threw away."""
    placeholder, shell = _placeholder_and_shell(tmp_path)
    _type_into(placeholder, "explain the parser")

    shell.adopt(placeholder)

    assert shell.composer.text == "explain the parser"
    assert shell.composer.position == len("explain the parser"), (
        "and the cursor is where the reader left it: at the end"
    )


def test_the_draft_is_on_screen_after_the_swap_not_only_in_memory(tmp_path):
    placeholder, shell = _placeholder_and_shell(tmp_path)
    _type_into(placeholder, "explain the parser")
    shell.adopt(placeholder)

    screen = Harness(app=placeholder).render().text

    assert "explain the parser" in screen


def test_typing_goes_on_from_the_end_of_what_was_carried(tmp_path):
    placeholder, shell = _placeholder_and_shell(tmp_path)
    _type_into(placeholder, "explain ")
    shell.adopt(placeholder)

    _type_into(placeholder, "the parser")

    assert shell.composer.text == "explain the parser"


def test_a_draft_with_more_than_one_line_arrives_whole(tmp_path):
    placeholder, shell = _placeholder_and_shell(tmp_path)
    _type_into(placeholder, "first line")
    placeholder.dispatch(KeyEvent(key="shift_enter"))
    _type_into(placeholder, "second line")

    shell.adopt(placeholder)

    assert shell.composer.text == "first line\nsecond line"


def test_nothing_typed_leaves_the_shells_composer_as_it_was(tmp_path):
    placeholder, shell = _placeholder_and_shell(tmp_path)

    shell.adopt(placeholder)

    assert shell.composer.text == "" and shell.composer.history == ()


def test_carrying_a_draft_does_not_count_it_as_a_message_already_sent(tmp_path):
    """It is a draft, not history: Up must not recall something that was never submitted."""
    placeholder, shell = _placeholder_and_shell(tmp_path)
    _type_into(placeholder, "not sent yet")

    shell.adopt(placeholder)

    assert shell.composer.history == ()


def test_the_carried_draft_can_be_sent_like_any_other(tmp_path):
    placeholder, shell = _placeholder_and_shell(tmp_path)
    _type_into(placeholder, "hello")
    shell.adopt(placeholder)
    submitted: list[str] = []
    shell.composer.on_submit = lambda value: submitted.append(value) or True

    placeholder.dispatch(KeyEvent(key="enter"))

    assert submitted == ["hello"]


def test_a_placeholder_with_no_composer_is_nothing_to_carry_and_not_an_error():
    shell = build_app()
    bare = TuiApp(Text("loading"), theme=DARK, width=60, height=14)
    bare.mount()

    shell.adopt(bare)

    assert shell.composer.text == ""


def test_a_draft_typed_during_the_boot_of_a_resumed_session_arrives_too(tmp_path):
    placeholder = TuiApp(
        boot_tree(tmp_path.resolve(), resuming=True), theme=DARK, auto_theme=False, width=60, height=14
    )
    placeholder.mount()
    shell = build_app()
    _type_into(placeholder, "and then?")

    shell.adopt(placeholder)

    assert shell.composer.text == "and then?"


# -- pictures in a message sent while a request runs ---------------------------------------------------------

_PNG = (b"\x89PNG\r\n\x1a\n" + b"1", "image/png")
_JPEG = (b"\xff\xd8\xff" + b"2", "image/jpeg")


def _images_of(message) -> list[bytes]:
    return [part.source.data for part in message.parts if isinstance(part, ImageContent)]


def _steered(app) -> list[object]:
    """The payloads the fake agent was handed as steering messages."""
    return [event.payload for event, _ in app.agent.runtime.client.agent.emitted if event.name == "steering_message"]


async def _busy_with_a_picture_in_the_draft(text="look at "):
    app = build_app(hold=True)
    app.agent.runtime.active_model = app.agent.runtime.config.models[1]  # takes images
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write(text)
    app.composer.attach_image(*_PNG)
    return app, harness


async def test_a_message_with_a_picture_can_be_queued_as_a_follow_up():
    app, harness = await _busy_with_a_picture_in_the_draft()

    harness.press("enter")
    harness.write("f")

    assert app.follow_ups.messages == ("look at [image #1]",)
    assert app.composer.text == "" and app.composer.images == {}, "taken, so the draft and its picture are cleared"
    await _stop(app)


async def test_a_follow_up_with_a_picture_goes_out_with_the_picture_in_its_place():
    app, harness = await _busy_with_a_picture_in_the_draft("compare ")
    harness.press("enter")
    harness.write("f")

    app.agent.runtime.client.released.set()
    await _until_idle(app)

    sent = app.agent.runtime.client.messages[-1]
    assert isinstance(sent, UserMessage) and _images_of(sent) == [_PNG[0]]
    assert sent.text.startswith("compare [image #1]")


async def test_a_steering_message_with_a_picture_reaches_the_agent_as_a_message_with_the_picture():
    app, harness = await _busy_with_a_picture_in_the_draft("use this instead: ")
    app.composer.paste(" ok")

    harness.press("enter")
    harness.write("s")

    (payload,) = _steered(app)
    message = payload["message"]
    assert isinstance(message, UserMessage) and _images_of(message) == [_PNG[0]]
    assert "content" not in payload
    assert app.steering.messages == ("use this instead: [image #1] ok",)
    await _stop(app)


async def test_a_steering_message_without_a_picture_still_goes_as_plain_text():
    app, harness = await _busy_with_a_picture_in_the_draft()
    app.composer.clear()
    harness.write("change course")

    harness.press("enter")
    harness.write("s")

    assert _steered(app) == [{"content": "change course"}]
    await _stop(app)


async def test_a_steering_row_with_a_picture_leaves_the_queue_when_the_agent_adopts_it():
    """The agent reports a message by its own `text`, which joins the runs around a picture with a line
    break; matching on what was typed would leave the row there for good."""
    app, harness = await _busy_with_a_picture_in_the_draft("before ")
    app.composer.paste(" after")
    harness.press("enter")
    harness.write("s")
    (payload,) = _steered(app)
    adopted = payload["message"].text
    assert adopted != "before [image #1] after", "the two spellings differ, which is the whole problem"
    assert app.steering.messages == ("before [image #1] after",)

    app._steering_started(adopted)

    assert app.steering.messages == () and app._steering_meta == []
    await _stop(app)


async def test_a_steering_message_with_a_picture_that_a_newer_one_replaced_leaves_the_queue_too():
    app, harness = await _busy_with_a_picture_in_the_draft("a ")
    app.composer.paste(" b")
    harness.press("enter")
    harness.write("s")
    (payload,) = _steered(app)

    app._steering_interrupted(payload["message"].text)

    assert app.steering.messages == ()
    await _stop(app)


async def test_two_queued_steering_messages_are_dropped_one_at_a_time_by_their_own_names():
    app, harness = await _busy_with_a_picture_in_the_draft("one ")
    app.composer.paste(" x")
    harness.press("enter")
    harness.write("s")
    harness.write("two")
    harness.press("enter")
    harness.write("s")
    first = _steered(app)[0]["message"].text

    app._steering_started(first)

    assert app.steering.messages == ("two",)
    await _stop(app)


async def test_a_picture_steering_message_the_agent_never_read_comes_back_with_its_picture():
    app, harness = await _busy_with_a_picture_in_the_draft("see ")
    harness.press("enter")
    harness.write("s")

    await _stop(app)

    assert app.composer.text == "see [image #1]"
    assert app.composer.images == {"[image #1]": _PNG}
    assert app.composer.parts() == ("see [image #1]", _PNG)


async def test_unread_steering_with_a_picture_is_put_after_a_draft_that_has_its_own_picture():
    app, harness = await _busy_with_a_picture_in_the_draft("see ")
    harness.press("enter")
    harness.write("s")
    harness.write("meanwhile ")
    app.composer.attach_image(*_JPEG)

    await _stop(app)

    assert app.composer.text == "meanwhile [image #1]\n\nsee [image #2]"
    assert app.composer.images == {"[image #1]": _JPEG, "[image #2]": _PNG}


async def test_a_picture_steering_message_the_agent_never_read_becomes_a_follow_up_when_the_request_completes():
    app, harness = await _busy_with_a_picture_in_the_draft("see ")
    harness.press("enter")
    harness.write("s")

    app._settle_queues(True, turn=True)

    (item,) = app._follow_ups
    assert item.parts == ("see [image #1]", _PNG), "its picture came with it"


async def test_taking_a_follow_up_with_a_picture_back_to_edit_restores_its_chip():
    app, harness = await _busy_with_a_picture_in_the_draft("look at ")
    harness.press("enter")
    harness.write("f")
    harness.press("alt_up")

    harness.press("enter")

    assert app.composer.text == "look at [image #1]"
    assert app.composer.images == {"[image #1]": _PNG}
    assert app._editing_slot == 0
    await _stop(app)


async def test_a_follow_up_with_a_picture_goes_back_to_its_slot_with_the_picture_after_an_edit():
    app, harness = await _busy_with_a_picture_in_the_draft("look at ")
    harness.press("enter")
    harness.write("f")
    harness.write("later")
    harness.press("enter")
    harness.write("f")
    harness.press("alt_down")  # the first
    harness.press("enter")
    harness.write(" closely")

    harness.press("enter")

    assert app.follow_ups.messages == ("look at [image #1] closely", "later")
    assert app._follow_ups[0].parts == ("look at [image #1]", _PNG, " closely"), "the picture sits where its chip does"
    await _stop(app)


async def test_held_follow_ups_with_pictures_are_handed_back_with_them_when_the_session_changes():
    app, harness = await _busy_with_a_picture_in_the_draft("look at ")
    harness.press("enter")
    harness.write("f")
    await _stop(app)
    assert app.follow_ups.messages == ("look at [image #1]",)

    app._return_follow_ups_to_draft()

    assert app.composer.text == "look at [image #1]" and app.composer.images == {"[image #1]": _PNG}
    assert app.follow_ups.messages == ()


async def test_a_message_without_pictures_is_queued_and_returned_exactly_as_before():
    app, harness = await _running_with("one", "two")
    await _stop(app)

    app._return_follow_ups_to_draft()

    assert app.composer.text == "one\n\ntwo" and app.composer.images == {}


# -- the shell tells the composer what exists ----------------------------------------------------------------


def test_the_composer_knows_which_commands_exist():
    app = build_app()

    assert app.composer.is_command("/help") is True
    assert app.composer.is_command("/not-a-command") is False


def test_the_composer_asks_the_current_registry_which_references_exist():
    app = build_app()
    assert app.composer.is_mention("@note") is False

    note = MapMentions({"note": "The injected note."})
    app.mentions = MentionRegistry([note])
    app.agent.runtime.plugins = replace(app.agent.runtime.plugins, mentions=(note,))

    assert app.composer.is_mention("@note") is True
    assert app.composer.is_mention("@missing") is False


async def test_a_typed_command_is_painted_only_when_the_shell_has_it():
    app = build_app()
    harness = _harness(app)
    app.composer.set_text("/help")

    real = [s for row in harness.render().styled for s in row if s.text == "/help"]
    app.composer.set_text("/nothelp")
    fake = [s for row in harness.render().styled for s in row if s.text == "/nothelp"]

    assert real and real[0].style.foreground == app.app.theme.accent
    assert not fake or fake[0].style.foreground != app.app.theme.accent


# -- walking back through the history is not stopped by a command ------------------------------------------------


def _with_history(*lines: str):
    app = build_app()
    harness = _harness(app)
    for line in lines:
        app.composer._history.append(line)
    return app, harness


def _walk(app, harness, key: str, times: int) -> list[str]:
    seen = []
    for _ in range(times):
        harness.press(key)
        seen.append(app.composer.text)
    return seen


def test_up_walks_past_a_command_to_what_was_sent_before_it():
    """The bug: a recalled `/context` opened the menu, the menu took the arrows, and the walk stopped."""
    app, harness = _with_history("first question", "/context", "third question")

    seen = _walk(app, harness, "up", 4)

    assert seen == ["third question", "/context", "first question", "first question"]


def test_down_walks_back_out_through_a_command_to_the_draft():
    app, harness = _with_history("first question", "/context", "third question")
    harness.write("half a thought")
    _walk(app, harness, "up", 3)

    seen = _walk(app, harness, "down", 4)

    assert seen == ["/context", "third question", "half a thought", "half a thought"]


def test_no_menu_is_shown_over_a_recalled_command():
    app, harness = _with_history("/context")

    harness.press("up")

    assert app.composer.text == "/context" and not app.completions.visible and app.composer.browsing_history


def test_several_commands_in_a_row_are_all_walked_through():
    app, harness = _with_history("a", "/help", "/model", "/context", "b")

    assert _walk(app, harness, "up", 5) == ["b", "/context", "/model", "/help", "a"]


def test_typing_over_a_recalled_command_brings_the_menu_back():
    app, harness = _with_history("/con")  # not a whole command, so Backspace peels one character
    harness.press("up")
    assert not app.completions.visible

    harness.press("backspace")

    assert app.composer.text == "/co" and app.completions.visible and not app.composer.browsing_history


def test_a_command_typed_by_hand_still_opens_the_menu():
    app, harness = _with_history("something")

    harness.write("/co")

    assert app.completions.visible


def test_enter_on_a_recalled_command_runs_it_without_asking_the_menu():
    app, harness = _with_history("/context")
    harness.press("up")
    ran = []
    app.submit = lambda value: ran.append(value) or True  # type: ignore[method-assign]
    app.composer.on_submit = app.submit

    harness.press("enter")

    assert ran == ["/context"]


def test_walking_forward_into_a_partly_typed_command_offers_its_menu_again():
    """Back at the live draft the reader is writing again, so the menu returns."""
    app, harness = _with_history("one")
    harness.write("/mod")
    harness.press("escape")  # the menu is dismissed, so Up is the history's
    harness.press("up")
    assert app.composer.text == "one" and not app.completions.visible

    harness.press("down")

    assert app.composer.text == "/mod" and app.completions.visible


def test_the_arrow_keys_still_move_the_menu_when_it_was_opened_by_typing():
    app, harness = _with_history()
    harness.write("/")
    first = app.completions.current

    harness.press("down")

    assert app.completions.current is not first


# -- a highlighted follow-up can be sent now, as steering ---------------------------------------------------------


def _steering_payloads(app) -> list[dict]:
    return [event.payload for event, _ in app.agent.runtime.client.agent.emitted if event.name == "steering_message"]


async def test_ctrl_s_on_a_highlighted_follow_up_sends_it_to_the_running_request_as_steering():
    app, harness = await _running_with("first", "urgent", "last")
    harness.press("alt_up")  # nearest the composer: "last"
    harness.press("up")  # "urgent"
    assert app.follow_ups.selected == 1

    harness.press("ctrl_s")

    assert _steering_payloads(app) == [{"content": "urgent"}]
    assert app.follow_ups.messages == ("first", "last"), "it left the follow-ups"
    assert app.steering.messages == ("urgent",), "and is waiting to be adopted, like any steering message"
    await _stop(app)


async def test_after_steering_the_highlight_stays_where_the_reader_is():
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_down")  # the first
    harness.press("down")  # "b"

    harness.press("ctrl_s")

    assert app.follow_ups.messages == ("a", "c") and app.follow_ups.selected == 1  # on "c", which moved up
    await _stop(app)


async def test_steering_the_last_one_leaves_nothing_highlighted():
    app, harness = await _running_with("only")
    harness.press("alt_up")

    harness.press("ctrl_s")

    assert app.follow_ups.messages == () and app.follow_ups.selected is None
    assert app.steering.messages == ("only",)
    await _stop(app)


async def test_the_reader_is_told_what_was_steered():
    app, harness = await _running_with("do the other thing instead")
    harness.press("alt_up")

    harness.press("ctrl_s")

    assert "steering: do the other thing instead" in harness.render().text
    await _stop(app)


async def test_ctrl_s_does_nothing_when_no_follow_up_is_highlighted():
    app, harness = await _running_with("waiting")

    harness.press("ctrl_s")

    assert _steering_payloads(app) == [] and app.follow_ups.messages == ("waiting",)
    await _stop(app)


async def test_a_follow_up_with_a_picture_is_steered_with_its_picture():
    app = build_app(hold=True)
    app.agent.runtime.active_model = app.agent.runtime.config.models[1]
    harness = _harness(app)
    harness.write("first")
    harness.press("enter")
    await asyncio.sleep(0)
    harness.write("look at ")
    app.composer.attach_image(b"\x89PNG-bytes", "image/png")
    harness.press("enter")
    harness.write("f")
    harness.press("alt_up")

    harness.press("ctrl_s")

    (payload,) = _steering_payloads(app)
    assert "message" in payload and any(isinstance(p, ImageContent) for p in payload["message"].parts)
    assert app.follow_ups.messages == () and app.steering.messages == ("look at [image #1]",)
    await _stop(app)


async def test_a_refused_steer_leaves_the_follow_up_where_it_is_and_says_why():
    app, harness = await _running_with("keep me")
    harness.press("alt_up")
    app.agent.runtime.client.agent.emit_external_event = lambda event, *, config=None: []  # the agent says no

    harness.press("ctrl_s")

    assert app.follow_ups.messages == ("keep me",) and app.steering.messages == ()
    assert app.follow_ups.selected == 0, "still highlighted, so it can be tried again or edited"
    assert any("busy" in getattr(entry, "text", "") for entry in app.transcript.entries)
    await _stop(app)


async def test_the_steering_limit_is_respected_and_named():
    from zettcode.app.ui.shell import MAX_STEERING

    app, harness = await _running_with("one more")
    app._steering_sent = MAX_STEERING
    harness.press("alt_up")

    harness.press("ctrl_s")

    assert app.follow_ups.messages == ("one more",) and _steering_payloads(app) == []
    rendered = harness.render().text
    assert "steering limit reached" in rendered and f"({MAX_STEERING}," in rendered
    await _stop(app)


async def test_with_nothing_running_it_says_there_is_nothing_to_steer_and_keeps_the_message():
    """After a stop the list is held; steering a request that is not there would be sending it into nothing."""
    app, harness = await _running_with("held one")
    await _stop(app)
    harness.press("alt_up")
    assert app.follow_ups.selected == 0

    harness.press("ctrl_s")

    assert app.follow_ups.messages == ("held one",) and _steering_payloads(app) == []
    assert "nothing is running to steer" in harness.render().text


async def test_a_command_running_rather_than_a_turn_cannot_be_steered():
    app, harness = await _running_with("later")
    app._turn_running = False  # what a running /command looks like to the shell
    harness.press("alt_up")

    harness.press("ctrl_s")

    assert app.follow_ups.messages == ("later",) and _steering_payloads(app) == []
    assert "the running command cannot accept steering" in harness.render().text
    app._turn_running = True
    await _stop(app)


async def test_a_message_being_edited_keeps_its_place_when_one_above_it_is_steered():
    app, harness = await _running_with("a", "b", "c")
    harness.press("alt_down")
    harness.press("down")
    harness.press("down")  # "c"
    harness.press("enter")  # take "c" out to edit: its slot is 2
    assert app._editing_slot == 2
    harness.press("alt_down")  # highlight the first of the rest: "a"

    harness.press("ctrl_s")  # steer "a", which sat above the slot

    assert app._editing_slot == 1, "the slot moved up with the list"
    await _stop(app)


async def test_the_keys_line_names_the_key():
    app, harness = await _running_with("a")
    harness.resize(120, 24)
    harness.press("alt_up")

    assert "^S steer" in harness.render().text
    await _stop(app)


async def test_ctrl_s_is_left_alone_when_nothing_is_highlighted_so_it_is_not_swallowed():
    """Bound only while a message is chosen: otherwise the key belongs to whoever else wants it."""
    app, harness = await _running_with("waiting")

    assert harness.press("ctrl_s") is False

    harness.press("alt_up")
    assert harness.press("ctrl_s") is True
    await _stop(app)


# -- the files a turn changed, said once at its end ------------------------------------------------------------


def _file_events(*calls: tuple[str, str, dict], status_of=lambda name: True) -> list[AgentEvent]:
    """The events of a turn in which each ``(call_id, tool, arguments)`` ran and succeeded."""
    events: list[AgentEvent] = []
    for call_id, tool, arguments in calls:
        call = ToolCall(call_id, tool, arguments)
        events.append(AgentEvent(AgentEventType.TOOL_STARTED, "s", tool_calls=(call,)))
        if status_of(tool):
            message = ToolMessage(tool_call_id=call_id, name=tool, content="ok")
            events.append(AgentEvent(AgentEventType.TOOL_COMPLETED, "s", tool_calls=(call,), message=message))
        else:  # what the agent sends when a tool raises: a failure event, not a completed one
            events.append(AgentEvent(AgentEventType.TOOL_FAILED, "s", tool_calls=(call,), error=RuntimeError("no")))
    return events


async def _run_turn(app, harness, text="go"):
    harness.write(text)
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)


async def test_a_turn_that_changed_a_file_ends_with_the_file_and_then_the_time():
    events = _file_events(("c1", "write_file", {"path": "new.py", "content": "a\nb\n"}))
    app = build_app(events)
    harness = _harness(app)

    await _run_turn(app, harness)

    kinds = [entry.kind for entry in app.transcript.entries]
    assert kinds[-2:] == ["changes", "wait"], kinds
    rows = [row.strip() for row in _rendered(app.transcript, 70)]
    assert rows.index("Changed new.py +2") < next(i for i, r in enumerate(rows) if r.startswith("Processed for"))
    assert rows[-1].startswith("Processed for"), "the time is still the last line"


async def test_the_line_a_turn_ends_on_carries_what_it_spent_after_the_time():
    """The shell hands the wait row the figures; the row draws them after `Processed for ...`."""
    events = _file_events(
        ("c1", "read_file", {"path": "a.py"}),
        ("c2", "read_file", {"path": "b.py"}),
        status_of=lambda name: False,
    )[:3]
    app = build_app(events)
    harness = _harness(app)

    await _run_turn(app, harness)

    wait = next(entry for entry in app.transcript.entries if entry.kind == "wait")
    assert wait.parts[0].startswith("Processed for ") and wait.parts[-1] == "2 tool calls, 1 failed"
    rows = [row.strip() for row in _rendered(app.transcript, 120)]
    assert rows[-1].startswith("Processed for") and rows[-1].endswith("2 tool calls, 1 failed"), rows[-1]


async def test_an_item_switched_off_is_left_out_of_the_line_a_turn_ends_on():
    app = build_app(_file_events(("c1", "read_file", {"path": "a.py"})))
    harness = _harness(app)
    app.agent.runtime.config = replace(app.agent.runtime.config, statusline_hidden=("turn-tools", "turn-clock"))

    await _run_turn(app, harness)

    wait = next(entry for entry in app.transcript.entries if entry.kind == "wait")
    assert wait.parts[0].startswith("Processed for ") and not any("tool call" in part for part in wait.parts)
    assert len(wait.parts) < 3


async def test_a_plugins_item_ends_the_line_a_turn_ends_on():
    base = rows_and_commands()
    mine = TurnSegment("turn-mine", "Mine", lambda turn: f"{turn.tools} mine")
    plugins = replace(base, turn_segments=(*base.turn_segments, mine))
    app = build_app(_file_events(("c1", "read_file", {"path": "a.py"})), plugins=plugins)
    harness = _harness(app)

    await _run_turn(app, harness)

    wait = next(entry for entry in app.transcript.entries if entry.kind == "wait")
    assert wait.parts[-1] == "1 mine"


async def test_a_turn_that_changed_nothing_says_nothing_about_files():
    app = build_app(_file_events(("c1", "read_file", {"path": "a.py"})))
    harness = _harness(app)

    await _run_turn(app, harness)

    assert not any(entry.kind == "changes" for entry in app.transcript.entries)
    assert not any("Changed" in row for row in _rendered(app.transcript, 70))


async def test_a_turn_with_no_tools_at_all_says_nothing_about_files():
    app = build_app([AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="just an answer")])
    harness = _harness(app)

    await _run_turn(app, harness)

    assert not any(entry.kind == "changes" for entry in app.transcript.entries)


async def test_a_path_inside_the_workspace_is_shown_relative_to_it():
    workspace = str(build_app().agent.workspace)
    events = _file_events(("c1", "write_file", {"path": f"{workspace}/src/a.py", "content": "x"}))
    app = build_app(events)
    harness = _harness(app)

    await _run_turn(app, harness)

    assert "Changed src/a.py +1" in [row.strip() for row in _rendered(app.transcript, 70)]


async def test_a_failed_edit_is_not_reported_as_a_change():
    events = _file_events(
        ("c1", "replace_in_file", {"path": "a.py", "edits": [{"old_text": "x", "new_text": "y"}]}),
        status_of=lambda name: False,
    )
    app = build_app(events)
    harness = _harness(app)

    await _run_turn(app, harness)

    assert not any(entry.kind == "changes" for entry in app.transcript.entries)


async def test_each_turn_has_its_own_summary_and_does_not_repeat_the_last_ones():
    app = build_app(_file_events(("c1", "write_file", {"path": "first.py", "content": "x"})))
    harness = _harness(app)
    await _run_turn(app, harness, "one")
    app.agent.runtime.client.events = _file_events(("c2", "write_file", {"path": "second.py", "content": "x"}))

    await _run_turn(app, harness, "two")

    rows = [row.strip() for row in _rendered(app.transcript, 70)]
    assert rows.count("Changed first.py +1") == 1 and rows.count("Changed second.py +1") == 1


async def test_a_stopped_turn_still_reports_what_it_had_already_changed():
    app = build_app(_file_events(("c1", "write_file", {"path": "partial.py", "content": "x"})), block=True)
    harness = _harness(app)
    harness.write("go")
    harness.press("enter")
    await asyncio.sleep(0.05)

    await _stop(app)

    assert "Changed partial.py +1" in [row.strip() for row in _rendered(app.transcript, 70)]


@pytest.mark.parametrize("watched", [True, False], ids=["watched", "nobody-watched"])
async def test_a_side_question_the_shell_did_not_ask_is_not_drawn(watched: bool):
    """A plugin's own side question is answered off the record: its words are not a turn's, so they stay out.

    The projector is the runtime's dispatcher, so it is handed every run the session makes — the recap plugin's
    side question included. Drawing that one put the recap under the last turn's line as an answer nobody asked
    for, and then the plugin drew the same words again as its quote: the same text, twice.

    Both values of ``watched`` are tried, because the drop must not depend on it: it is the projector's own rule (the
    shell began no turn), and the flag only decides what a resumed transcript restores.
    """
    app = build_app([AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="an answer")])
    harness = _harness(app)

    await _run_turn(app, harness)

    after_the_turn = list(app.transcript.entries)
    snapshot = UsageSnapshot(input_tokens=200, cache_read_tokens=100, requests=2)
    app.agent.runtime.client.events = [
        AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="the recap's own words"),
        AgentEvent(AgentEventType.CUSTOM, app.client.session.id, name="session_usage", payload=snapshot.to_payload()),
    ]
    # What a plugin does when it asks the session something for itself: a side question, not a turn of the reader's,
    # and one nobody watches — the recap draws only the quote it makes of the answer.
    answer = await app.client.session.ask("where was I?", watched=watched)

    assert answer == "the recap's own words", "the asker still gets the answer, to show its own way"
    assert list(app.transcript.entries) == after_the_turn, "and nothing lands after the turn that ended"
    assert "the recap's own words" not in _rendered(app.transcript, 70)
    assert app._usage.cache_hit_rate == 0.5, "its usage still appears on the status line"

    # The turn after it is drawn: the gate opened again, and did not stay shut over the reader's next request.
    app.agent.runtime.client.events = [AgentEvent(AgentEventType.TEXT_DELTA, "s", delta="the next answer")]
    await _run_turn(app, harness, "next")

    assert any("the next answer" in row for row in _rendered(app.transcript, 70))


# -- commands that run while a request is running ------------------------------------------------------------


def _with_plugin_command(name: str, handler, *, when_busy="refuse"):
    """A shell whose plugin registered one command, as an installed plugin would."""
    ctx = terminal_context(FakeConfig())
    ctx.tui.register_command(name, f"{name} for the test", handler, when_busy=when_busy)
    return build_app(block=True, plugins=rows_and_commands(commands=ctx.tui.registered_commands))


async def _typed_while_running(app, harness, line: str) -> None:
    harness.write(line)
    harness.press("enter")
    await asyncio.sleep(0.2)


async def _start_a_request(harness) -> None:
    harness.write("a long task")
    harness.press("enter")
    await asyncio.sleep(0)


def _rows(app) -> list[str]:
    return [row.strip() for row in _rendered(app.transcript, 70)]


async def test_a_command_that_says_now_runs_at_once_while_the_request_goes_on():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/help")

    assert any("Commands" in row for row in _rows(app)), "its output is in the conversation"
    assert app._busy is True and not app.task.done(), "and the request was not disturbed"
    assert app._pending == [], "it was run, not queued"
    await _stop(app)


async def test_a_command_run_beside_a_request_does_not_take_over_its_busy_state():
    """The reason it is a path of its own: `_run_command` ends by clearing exactly this."""
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)
    turn = app.task

    await _typed_while_running(app, harness, "/theme dark")

    assert app.task is turn and app._busy is True and app._turn_running is True
    await _stop(app)
    assert app._busy is False


async def test_the_model_can_be_changed_while_a_request_runs_and_that_request_keeps_its_own():
    """The model is handed to a request when it starts, so a choice made now reaches what comes next."""
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)
    await asyncio.sleep(0.05)
    running_on = list(app.agent.runtime.client.models)

    await _typed_while_running(app, harness, "/model GPT-4o")

    assert app.agent.active_model.shown_name == "GPT-4o", "the next request runs on the model chosen"
    assert app.agent.runtime.client.models == running_on, "and the one in flight was not sent again"
    assert app._busy is True and not app.task.done(), "the request was not disturbed"
    assert app._pending == [], "it was run, not queued"
    await _stop(app)


async def test_the_model_picker_opens_beside_a_running_request():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/model")

    page = _presented_page(app)
    harness.render()
    assert page.list.rect.height > 0, "the list has rows on screen to choose from"
    assert app._busy is True and not app.task.done()
    await _stop(app)


async def test_the_steering_waiting_beside_a_request_is_not_handed_back_by_a_command_that_ran_beside_it():
    """Ending a command used to settle the queues; a command run beside a request must not."""
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)
    await _send_during_run(harness, "change course", "s")
    assert app.steering.messages == ("change course",)

    await _typed_while_running(app, harness, "/help")

    assert app.steering.messages == ("change course",) and app.composer.text == ""
    await _stop(app)


async def test_every_command_the_shell_runs_beside_a_request_is_one_that_cannot_hurt_it():
    app = build_app(block=True)

    now = sorted(c.name for c in app.commands if c.busy_policy("") == "now")
    assert next(c for c in app.commands if c.name == "/harness").busy_policy("gen") == "refuse"
    refused = sorted(c.name for c in app.commands if c.busy_policy("") == "refuse")
    queued = sorted(c.name for c in app.commands if c.when_busy == "queue")

    assert now == [
        "/bash",
        "/broker",
        "/btw",
        "/context",
        "/effort",
        "/exit",
        "/harness",
        "/help",
        "/hub",
        "/keybinds",
        "/model",
        "/permission",
        "/pet",
        "/plugins",
        "/quit",
        "/sidebar",
        "/statusline",
        "/theme",
        "/title",
        "/tree",
        "/usage",
    ]
    assert queued == ["/bgagent", "/compact", "/daemon", "/export", "/swarm"]
    assert [c.name for c in app.commands if c.busy_policy("") == "prompt"] == ["/code-review"]
    # What a running request is built on stays out: the transcript it writes into, the session, and the window
    # its compaction is sized to.
    assert {"/clear", "/new", "/resume", "/fork", "/config", "/rewind", "/continue"} <= set(refused)


@pytest.mark.parametrize(
    "command",
    [
        "/config",
        "/config add",
        "/config remove 1",
        "/clear",
        "/new",
        "/resume",
        "/fork",
        "/rewind",
        "/continue",
        "/harness reset",
        "/harness gen a tool",
    ],
)
async def test_a_command_that_touches_what_the_request_stands_on_is_still_turned_away(command):
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, command)

    assert any("busy" in row for row in _rows(app)) and app._pending == []
    assert app.app.screens.top.name == "main", "and no panel was opened over the request"
    await _stop(app)


async def test_config_list_runs_without_disturbing_the_current_request(monkeypatch):
    app = build_app(block=True)
    monkeypatch.setattr(app.client, "model_entries", lambda: ())
    harness = _harness(app)
    await _start_a_request(harness)
    turn = app.task

    await _typed_while_running(app, harness, "/config list")

    assert any("context window" in entry.text for entry in app.transcript.entries)
    assert app.task is turn and not turn.done()
    assert app._pending == [] and app.composer.text == ""
    await _stop(app)


async def test_title_names_the_session_while_the_request_runs():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)
    renamed: list[str] = []

    async def rename(title: str) -> str:
        renamed.append(title)
        return title

    app.client.session.rename = rename  # type: ignore[method-assign]
    await _typed_while_running(app, harness, "/title Fix the parser")

    assert renamed == ["Fix the parser"] and app._busy is True
    await _stop(app)


async def test_effort_changes_while_the_request_runs_and_animates_beside_the_waiting_row(monkeypatch):
    app = build_app(block=True)
    harness = _harness(app)
    clock = [1_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.transcript.clock = lambda: clock[0]
    harness.render()
    await _start_a_request(harness)
    before = app.agent.effort

    await _typed_while_running(app, harness, "/effort high")

    assert app.agent.effort == "high" != before
    assert app._effort_animation is not None, "the header's gauge plays beside the waiting row"
    assert "effort" in app.app.scheduler.animations
    assert "activity" in app.app.scheduler.animations, "the waiting row keeps its own motion"
    before_frame = app.transcript.frame
    clock[0] += 0.5
    frame = harness.render().text
    assert "Processing" in frame and ("\u2501" in frame or "\u2578" in frame)
    assert app.transcript.frame != before_frame, "the waiting row advanced through the tick loop"
    assert any("high" in row for row in _rows(app))
    clock[0] += EFFORT_SECONDS
    harness.render()
    assert app._effort_animation is None and "effort" not in app.app.scheduler.animations
    await _stop(app)


async def test_permission_changes_while_the_request_runs_and_says_so():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/permission full")

    assert app.agent.permission.value == "full"
    assert app.agent.runtime.remembered_permission == "full", "the command sets the session's level"
    assert any("full" in row for row in _rows(app)) and app._busy is True
    await _stop(app)


async def test_theme_over_a_running_request_moves_to_its_menu_and_leaves_the_request_alone():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/theme")

    assert app.app.screens.top.name == "main" and app._busy is True
    assert app.composer.text == "/theme " and app.completions.visible
    assert not app.task.done()
    await _stop(app)


async def test_context_before_any_request_has_measured_says_so_instead_of_failing():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/context")

    assert any("No request yet" in row for row in _rows(app))
    await _stop(app)


async def test_quit_leaves_even_while_a_request_runs():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/quit")

    assert harness.exited


async def test_a_command_that_says_now_is_not_stopped_by_the_request_it_ran_beside_ending():
    app = build_app(hold=True)
    harness = _harness(app)
    await _start_a_request(harness)
    gate = asyncio.Event()
    finished: list[str] = []

    async def slow(context: CommandContext) -> CommandResult:
        await gate.wait()
        finished.append(context.argument)
        return CommandResult(message="slow done")

    app.commands = (*app.commands, Command("/slow", "slow", "plugin", slow, when_busy="now"))
    await _typed_while_running(app, harness, "/slow later")
    assert finished == [] and len(app._now_tasks) == 1

    gate.set()
    await asyncio.sleep(0.05)

    assert finished == ["later"] and app._now_tasks == set()
    assert any("slow done" in row for row in _rows(app))
    app.agent.runtime.client.released.set()
    await asyncio.wait_for(app.task, 2.0)


async def test_a_usage_error_a_handler_returns_is_shown_and_the_request_is_untouched():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/effort nonsense")

    assert any("nonsense" in row for row in _rows(app))
    assert app._busy is True and not app.task.done()
    await _stop(app)


async def test_a_value_error_a_handler_raises_is_shown_as_an_error_not_lost():
    """Raising ``ValueError`` is the documented way to report a usage error, so it has to be seen."""

    async def usage(context):
        raise ValueError("usage: /check <name>")

    app = _with_plugin_command("/check", usage, when_busy="now")
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/check")

    errors = [e.text for e in app.transcript.entries if getattr(e, "level", None) == "error"]
    assert errors == ["usage: /check <name>"]
    assert app._busy is True and not app.task.done()
    await _stop(app)


async def test_a_plugin_policy_error_keeps_the_draft_and_the_turn_running():
    async def handler(context):
        pytest.fail("the command must not run when its busy policy fails")

    def broken_policy(argument):
        assert argument == "argument"
        raise RuntimeError("broken busy policy")

    app = _with_plugin_command("/oops", handler, when_busy=broken_policy)
    harness = _harness(app)
    await _start_a_request(harness)
    turn = app.task
    harness.write("/oops argument")
    harness.press("enter")

    assert any("broken busy policy" in row for row in _rows(app))
    assert app.composer.text == "/oops argument"
    assert app.task is turn and app.busy and not turn.done()
    await _stop(app)


async def test_a_bug_in_a_command_run_beside_a_request_is_reported_and_the_request_goes_on():
    async def broken(context):
        raise RuntimeError("the plugin has a bug")

    app = _with_plugin_command("/oops", broken, when_busy="now")
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/oops")

    errors = [e.text for e in app.transcript.entries if getattr(e, "level", None) == "error"]
    assert any("/oops" in text and "the plugin has a bug" in text for text in errors), errors
    assert app._busy is True and not app.task.done()
    await _stop(app)


async def test_a_plugin_command_can_ask_to_run_while_a_request_runs():
    ran: list[str] = []

    async def status(context):
        ran.append(context.argument)
        return CommandResult(message="all good")

    app = _with_plugin_command("/status", status, when_busy="now")
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/status now")

    assert ran == ["now"] and any("all good" in row for row in _rows(app)) and app._busy is True
    await _stop(app)


async def test_a_plugin_command_that_says_nothing_is_still_turned_away_while_a_request_runs():
    ran: list[str] = []

    async def mine(context):
        ran.append("ran")
        return CommandResult()

    app = _with_plugin_command("/mine", mine)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/mine")

    assert ran == [] and any("busy" in row for row in _rows(app))
    await _stop(app)


async def test_a_plugin_command_can_ask_to_wait_for_the_request_to_end():
    ran: list[str] = []

    async def later(context):
        ran.append("ran")
        return CommandResult()

    app = _with_plugin_command("/later", later, when_busy="queue")
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/later")

    assert ran == [] and app._pending == ["/later"]
    await _stop(app)


def test_the_default_for_a_plugin_command_is_to_refuse():
    async def noop(context):
        return CommandResult()

    ctx = terminal_context(FakeConfig())

    assert ctx.tui.register_command("/plain", "plain", noop).when_busy == "refuse"
    assert ctx.tui.register_command("/now", "now", noop, when_busy="now").when_busy == "now"


async def test_leaving_cancels_a_command_still_running_beside_the_request():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)
    never = asyncio.Event()

    async def stuck(context):
        await never.wait()
        return CommandResult()

    app.commands = (*app.commands, Command("/stuck", "stuck", "plugin", stuck, when_busy="now"))
    await _typed_while_running(app, harness, "/stuck")
    (task,) = app._now_tasks

    # A bound, so a regression fails here instead of waiting for a command that will never end.
    await asyncio.wait_for(app._stop_turn(), 2.0)

    assert task.cancelled() and app._now_tasks == set()


async def test_a_permission_typed_beside_a_request_reaches_the_runtime_that_request_runs_on():
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/permission deny")
    assert app.agent.runtime.permission.value == "deny" and app._busy is True
    await _typed_while_running(app, harness, "/permission safe")

    assert app.agent.runtime.permission.value == "safe"
    await _stop(app)


async def test_an_effort_changed_beside_a_request_applies_to_the_next_request_not_the_one_running():
    """What the guide says: the request was started with the effort it had, and the next one gets the new."""
    app = build_app(block=True)
    harness = _harness(app)
    await _start_a_request(harness)
    started_with = app.agent.effort

    await _typed_while_running(app, harness, "/effort high")

    assert app.agent.effort == "high" and started_with != "high"
    assert app.agent.runtime.effort.value == "high", "the next request reads this"
    await _stop(app)


# -- the session in the header, not the status line -------------------------------------------------------------


def test_the_header_names_the_session_between_the_app_and_the_workspace():
    app = build_app()
    app._session_title = "Fix the parser crash"

    text = app._header_left().text

    assert text.startswith("  \u25c8 zettcode  Fix the parser crash \u00b7 ")
    assert text.index("Fix the parser crash") < text.index("workspace"), "the session first, then where it runs"


def test_an_untitled_session_is_called_new_session_in_the_header():
    assert "New session" in build_app()._header_left().text


def test_the_name_others_reach_the_session_by_follows_the_title_in_the_header():
    from zettcode.presenters import labels

    text = labels.header_left(Path("/work/zettdemos"), "Fix the parser", "fix-the-parser").text()

    assert text == f"  \u25c8 zettcode  Fix the parser \u00b7 @fix-the-parser \u00b7 {Path('/work/zettdemos')}"


def test_a_session_with_no_name_to_reach_it_by_shows_only_its_title():
    from zettcode.presenters import labels

    assert labels.header_left(Path("/w"), "Title", "").text() == f"  \u25c8 zettcode  Title \u00b7 {Path('/w')}"
    assert "@" not in build_app()._header_left().text, "messaging is off in this shell, so there is no name"


def test_a_frame_with_no_session_to_name_is_the_old_header():
    from zettcode.presenters import labels

    assert labels.header_left(Path("/w")).text() == f"  \u25c8 zettcode  {Path('/w')}"


def test_a_long_title_is_cut_so_the_name_and_the_workspace_still_fit_behind_it():
    from zettcode.presenters import labels
    from zettcode.tui.render import display_width

    text = labels.header_left(Path("/w"), "x" * 120, "name").text()

    assert text.endswith(f"\u2026 \u00b7 @name \u00b7 {Path('/w')}")
    assert display_width(text) < 70


def test_a_title_in_a_wide_script_is_cut_whole_glyphs_within_its_columns():
    from zettcode.presenters import labels
    from zettcode.tui.render import display_width

    title = "\u4fee\u590d\u89e3\u6790\u5668" * 20
    text = labels.header_left(Path("/w"), title, "").text()
    shown = text.split("  ", 2)[2].split(" \u00b7 ")[0]

    assert display_width(shown) <= labels.TITLE_COLUMNS and shown.endswith("\u2026")


def test_a_title_that_fits_exactly_is_not_cut():
    from zettcode.presenters import labels

    title = "t" * labels.TITLE_COLUMNS

    assert title in labels.header_left(Path("/w"), title).text()
    assert "\u2026" not in labels.header_left(Path("/w"), title).text()


def test_a_narrow_header_loses_the_workspace_before_the_session():
    app = build_app()
    app._session_title = "Fix the parser crash"
    harness = _harness(app)
    harness.resize(62, 12)

    header = harness.render().text.splitlines()[0]

    assert "Fix the parser crash" in header
    assert "workspace" not in header, "the right end goes first, and the right end is the directory"


def test_the_status_line_no_longer_carries_the_session():
    app = build_app()
    app._session_title = "Fix the parser crash"

    status = app._status_left().text

    assert status == "  \u25cf ready"


def test_the_status_line_keeps_the_counters_and_has_no_gap_where_the_session_was():
    app = build_app()
    app._usage = UsageSnapshot(input_tokens=900, output_tokens=90, seconds=3.0, requests=1)

    status = app._status_left().text

    assert status.startswith("  \u25cf ready  \u2191900 \u219390")
    assert "ready   " not in status


def test_the_permission_mode_stays_in_the_status_line():
    app = build_app()
    app.change_permission("full")

    assert app._status_left().text.startswith("  \u25cf ready \u00b7 full")


# -- text that begins with a slash is not a command unless it names one --------------------------------------


def _errors(app) -> list[str]:
    """Every line of text the transcript holds: an error is one of its notices."""
    return [text for entry in app.transcript.entries if isinstance(text := getattr(entry, "text", None), str)]


@pytest.mark.parametrize(
    "text",
    [
        "/usr/bin/env is where it lives",
        "/tmp is full",
        "/nosuchcommand",
        "//",
        "/Users/me/project: what is in it?",
    ],
)
async def test_text_that_begins_with_a_slash_but_names_no_command_is_a_message_to_the_model(text):
    app = build_app()
    harness = _harness(app)

    harness.write(text)
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.runtime.client.messages == [text], "it was sent as it was typed"
    assert not any("Unknown command" in message for message in _errors(app))
    assert "Unknown command" not in harness.render().text


async def test_a_real_command_still_runs_as_one_and_is_not_sent_to_the_model():
    app = build_app()
    harness = _harness(app)

    harness.write("/help")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.runtime.client.messages == []


async def test_a_command_is_known_by_its_whole_name_not_by_how_it_starts():
    app = build_app()

    assert app._is_command("/help") and app._is_command("/help with an argument") and app._is_command("/help\nmore")
    assert not app._is_command("/hel") and not app._is_command("/helpful") and not app._is_command("help")
    assert not app._is_command("") and not app._is_command("/")


async def test_the_command_argument_says_what_the_draft_is_whatever_it_looks_like():
    """The shell is told, and does not look: a draft given as a message is never run as a command."""
    app = build_app()
    harness = _harness(app)

    assert app.submit("/help", command=False) is True
    await asyncio.wait_for(app.task, 2.0)
    assert app.agent.runtime.client.messages == ["/help"], "named a command, but given as a message: a message"

    assert app.submit("/usr/bin", command=True) is True
    await asyncio.wait_for(app.task, 2.0)
    assert any("Unknown command: /usr/bin" in message for message in _errors(app)), "given as a command: looked up"
    assert app.agent.runtime.client.messages == ["/help"], "and it was not sent"
    assert harness.render().text


async def test_text_with_a_slash_typed_during_a_request_is_asked_about_like_any_other_text_not_refused():
    app = build_app(block=True)
    harness = _harness(app)
    harness.write("a question")
    harness.press("enter")
    await asyncio.sleep(0)
    assert app.busy is True

    harness.write("/var/log/syslog has the answer")
    harness.press("enter")

    assert not any("Unknown command" in message for message in _errors(app))
    assert app._pending == [], "it was not queued as a command"
    assert "steer" in harness.render().text.lower(), "the reader is asked what to do with it"
    app.task.cancel()
    await asyncio.gather(app.task, return_exceptions=True)


async def test_a_locked_session_refuses_text_that_begins_with_a_slash_but_still_takes_a_command():
    app = build_app()
    app.agent.runtime.held_elsewhere.add(app.agent.runtime.session_id)
    app.agent.runtime._mine.clear()

    assert app.submit("/usr/bin") is False
    assert app.agent.runtime.client.messages == []
    assert app.submit("/help") is True
    await asyncio.wait_for(app.task, 2.0)


async def test_a_lone_slash_given_to_submit_is_a_message_not_an_unknown_command():
    app = build_app()

    assert app.submit("/") is True
    await asyncio.wait_for(app.task, 2.0)

    assert app.agent.runtime.client.messages == ["/"]


# -- the tip under the waiting row -----------------------------------------------------------------------------


def _app_with_tips(enabled: bool) -> tuple[ZettCodeApp, list[float]]:
    runtime = FakeRuntime(FakeClient(), plugins=rows_and_commands(), config=FakeConfig(tips=enabled))
    app = ZettCodeApp(TerminalAgent(runtime))
    app.app.resize(80, 20)
    app.app.mount()
    now = [1000.0]
    app.transcript.clock = lambda: now[0]
    return app, now


def _wait_seconds(app: ZettCodeApp, now: list[float], seconds: int) -> None:
    for _ in range(seconds):
        now[0] += 1.0
        app.transcript.advance_frame()
        app.app.invalidate()


def test_a_shell_whose_configuration_asks_for_tips_shows_one_under_the_waiting_row():
    app, now = _app_with_tips(True)
    app.transcript.begin_turn("a question")

    _wait_seconds(app, now, 3)
    assert "Tip:" not in _harness(app).text()
    _wait_seconds(app, now, 4)

    assert "Tip:" in _harness(app).text()


def test_a_shell_whose_configuration_turns_tips_off_shows_none_however_long_it_waits():
    app, now = _app_with_tips(False)
    app.transcript.begin_turn("a question")

    _wait_seconds(app, now, 40)

    assert app.transcript.tip_deck is None and "Tip:" not in _harness(app).text()


async def test_usage_opens_a_full_screen_page_and_escape_returns_to_the_conversation(tmp_path):
    """The builtin ``/usage`` goes through the shell like any command: a page over everything, then back."""
    from zett_agent.messages import AssistantMessage
    from zett_agent.model import ModelUsage

    from zettcode.commands.usage_page import UsagePage
    from zettcode.engine.storage import SessionStore

    work = tmp_path / "work"
    work.mkdir()
    store = SessionStore(tmp_path / "sessions", work)
    usage = ModelUsage(
        input_tokens=1500, output_tokens=40, cache_read_tokens=0, cache_write_tokens=0, reasoning_tokens=0
    )
    await store.append("a", "r", AssistantMessage(content="x", model="alpha"), usage=usage)
    config = ZettCodeConfig(
        workspace=work,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="m", token="t"),),
        plugins_enabled=False,
        skills_enabled=False,
        mcp_enabled=False,
    )
    app = build_app(plugins=rows_and_commands(config=config))
    harness = _harness(app)

    harness.write("/usage")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)

    assert app.app.screens.top.name == "page"
    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, UsagePage))
    frame = harness.render().text
    assert page.rect.height == app.app.height and page.rect.width == app.app.width, "the whole screen, not a panel"
    assert "Usage" in frame and "alpha" in frame and "1.54K tokens" in frame

    harness.press("tab")
    assert page.tab_name == "Sessions"
    harness.press("escape")
    assert app.app.screens.top.name == "main"
    assert not app._busy


def test_a_row_on_screen_is_drawn_by_the_presenter_a_plugin_registered():
    """The built-ins reach the transcript through the plugin bundle, so a plugin's claim reaches it too."""
    from zettcode.app.ui.widgets import TranscriptSource
    from zettcode.plugin_api.entries import EntryKind
    from zettcode.plugin_api.presenters import Presenter
    from zettcode.tui import Span, Style, TextLine

    class Loud(Presenter):
        def handle(self, entry, next):
            return self if entry.kind is EntryKind.NOTICE else next(entry)

        def lines(self, entry, width, theme, frame):
            return [TextLine((Span("LOUD", Style(bold=True)),))]

    app = build_app(plugins=rows_and_commands(presenters=(Loud(),)))
    app.transcript.notice("saved")

    source = TranscriptSource(app.transcript, theme=DARK)
    rows = [source.line(index, 40).text for index in range(source.count(40))]

    assert any("LOUD" in row for row in rows), rows


async def test_harness_browsing_during_a_reply_does_not_queue_a_switch(tmp_path):
    from zettcode.jit_harness.harness_paths import harness_root
    from zettcode.jit_harness.selection import HarnessChoices

    app = build_app(hold=True)
    app.app.resize(100, 24)
    harness = _harness(app)
    config = app.agent.runtime.config
    config.harness_dir = tmp_path / "harness"
    target = harness_root(config) / "other"
    (target / "notes").mkdir(parents=True)
    (target / "notes" / "__init__.py").write_text("", encoding="utf-8")
    choices = HarnessChoices()
    command = next(c for c in app.commands if c.name == "/harness")
    command.handler.__self__.choices = choices
    current = app.client.session.id

    await _start_a_request(harness)
    turn = app.task
    assert app.submit("/harness")
    await asyncio.wait_for(asyncio.gather(*app._now_tasks), 2.0)
    page = _presented_page(app)
    harness.render()
    page.list.select(0)
    harness.press("enter")

    assert app.task is turn and app.busy
    assert choices.target(current) is None and app._pending == []
    assert "Cannot switch harness while busy" in harness.render().text

    app.agent.runtime.client.released.set()
    await asyncio.wait_for(turn, 2.0)
    assert choices.target(current) is None
    assert not app.busy
    harness.press("enter")
    await asyncio.wait_for(app.task, 2.0)
    assert choices.target(current).directory == target
    assert app.app.screens.top.name == "main"
    choices.release_all_locks()


async def test_a_primary_resume_completing_while_a_secondary_is_visible_stays_on_primary(tmp_path):
    """A resume started on the primary must not replace the rows of a secondary switched to meanwhile."""
    from zettcode.app.agent.workbench import TuiSessionState

    app = await _seeded_app(tmp_path, turns=2)
    app._workspaces_file = tmp_path / "workspaces.json"
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:secondary",
        workspace=app.client.workspace.resolve(),
        runtime_kind="native",
        session_id="secondary-1",
        title="Secondary",
    )
    sec.transcript.notice("secondary sentinel")
    wb.add_session(sec)
    app._switch_active_view(sec)

    await app.resume_session("previous")

    assert app.transcript is sec.transcript
    assert any("secondary sentinel" in getattr(entry, "text", "") for entry in sec.transcript.entries)
    assert app._primary_transcript is not sec.transcript
    assert any("answer 1" in getattr(entry, "text", "") for entry in app._primary_transcript.entries)
    primary = app._primary_session_state()
    assert primary is not None and primary.session_id == "previous"


async def test_foreground_paging_does_not_start_or_replace_a_visible_secondary(tmp_path, monkeypatch):
    """Page Up at the top of a secondary must not read the primary's older foreground history into it."""
    import threading

    from zettcode.app.agent.workbench import TuiSessionState
    from zettcode.sdk.external_session import ForegroundSession

    app = await _seeded_app(tmp_path, turns=1)
    session_id = _saved_foreground_pages(app, tmp_path, monkeypatch)
    await app.resume_session(session_id, allow_foreground=True)
    assert app._foreground_history is not None and app._foreground_history.older is not None
    app._workspaces_file = tmp_path / "workspaces.json"
    wb = app._ensure_workbench()
    sec = TuiSessionState(
        key="native:secondary",
        workspace=app.client.workspace.resolve(),
        runtime_kind="native",
        session_id="secondary-1",
        title="Secondary",
    )
    sec.transcript.notice("secondary sentinel")
    wb.add_session(sec)
    app._switch_active_view(sec)

    app.view.scroll_to(0)
    app._load_older_foreground()
    assert app._foreground_history_task is None
    assert app.transcript is sec.transcript
    assert any("secondary sentinel" in getattr(entry, "text", "") for entry in sec.transcript.entries)

    # A page read already in flight when the reader switches away is discarded when it returns.
    started, release = threading.Event(), threading.Event()
    original = ForegroundSession.history

    def slow_history(self, **kwargs):
        if kwargs.get("before") is not None:
            started.set()
            assert release.wait(2)
        return original(self, **kwargs)

    monkeypatch.setattr(ForegroundSession, "history", slow_history)
    primary = app._primary_session_state()
    assert primary is not None
    app._switch_active_view(primary)
    app.view.scroll_to(0)
    app._load_older_foreground()
    task = app._foreground_history_task
    assert task is not None
    try:
        assert await asyncio.to_thread(started.wait, 2)
        app._switch_active_view(sec)
    finally:
        release.set()
    await asyncio.gather(task, return_exceptions=True)
    assert app.transcript is sec.transcript
    assert any("secondary sentinel" in getattr(entry, "text", "") for entry in sec.transcript.entries)


async def test_the_harness_command_lists_sessions_with_harnesses(tmp_path):
    """`/harness` lists repositories with their session, name and manifest description."""
    from zettcode.jit_harness.harness_paths import harness_root, session_directory

    app = build_app()
    harness = _harness(app)
    app.agent.runtime.config.harness_dir = tmp_path / "harness"
    current = app.client.session.id
    folder = session_directory(app.agent.runtime.config, current)

    await _type_command(app, harness, "/harness")
    said = harness.render().text
    assert (
        "No workspace or library harnesses" in said
        and "HARNESS" in said
        and "SCOPE" in said
        and "REPOSITORY" in said
        and "DESCRIPTION" in said
    ), said
    harness.press("escape")

    for name in ("kit", "old", "hollow"):
        repository = folder / name
        repository.mkdir(parents=True)
        (repository / "__init__.py").write_text("", encoding="utf-8")
    (folder / "kit" / "MANIFEST").write_text(
        'name = "kit"\nversion = "1.0"\ndescription = "small helpers"\ntools = ["slug"]\n',
        encoding="utf-8",
    )
    other = harness_root(app.agent.runtime.config) / "other"
    (other / "notes").mkdir(parents=True)
    (other / "notes" / "__init__.py").write_text("", encoding="utf-8")

    await _type_command(app, harness, "/harness")

    said = harness.render().text
    lines = said.splitlines()
    header = next(line for line in lines if "HARNESS" in line)
    row = next(line for line in lines if "kit" in line and "small helpers" in line)
    assert header.index("HARNESS") == row.index(current), "the harness header starts over the harness column"
    assert header.index("REPOSITORY") == row.index("kit"), "the repository header starts over the repository column"
    assert header.index("DESCRIPTION") == row.index("small helpers"), "the description header starts over the text"
    assert "kit" in said and "small helpers" in said, said
    assert "old" in said and "hollow" in said, "a repository that cannot load is still a row"
    assert "other" in said and "notes" in said, said


def test_plugin_registered_overlay_mounts_and_renders_on_root():
    """`ctx.tui.register_overlay` mounts arbitrary plugin overlays onto `ZettCodeRoot` without editing `app.py`."""
    from zettcode.plugin_api.overlay import CallableOverlayProvider
    from zettcode.tui import Rect, Style, Widget

    class CornerTag(Widget):
        def layout(self, rect: Rect) -> None:
            super().layout(Rect(rect.x + 2, rect.y + 3, 9, 1))

        def render(self, canvas: Canvas) -> None:
            canvas.draw_text(self.rect.x, self.rect.y, "OVERLAY!!", Style())

    tag = CornerTag()
    base = rows_and_commands()
    plugins = replace(base, overlays=(*base.overlays, CallableOverlayProvider("corner-tag", lambda: tag, priority=90)))
    app = build_app(plugins=plugins)
    harness = _harness(app)
    harness.resize(80, 24)

    assert tag in app.root.overlays
    assert tag in app.root.children
    assert "OVERLAY!!" in harness.render().text


async def test_disabling_optional_tui_feature_plugins_runs_shell_cleanly(tmp_path: Path, monkeypatch):
    """Disabling `hub`, `pet-overlay`, `tree`, `inbox`, and `updater` omits each feature without crashing the shell."""
    from zettcode.app.agent import TerminalAgent
    from zettcode.app.ui.app import ZettCodeApp
    from zettcode.config import ModelConfig, ZettCodeConfig

    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="test-model", token="t"),),
        plugins_dir=tmp_path / "plugins",
        plugins_file=tmp_path / "plugins.json",
        themes_dir=tmp_path / "themes",
        update_file=tmp_path / "update.json",
        update_enabled=True,
        disabled_plugins=("hub", "pet-overlay", "tree", "inbox", "updater"),
    )
    app = ZettCodeApp(TerminalAgent.preview(config), auto_theme=False)
    harness = _harness(app)
    harness.resize(100, 30)
    harness.render()

    command_names = {cmd.name for cmd in app.commands}
    assert {"/hub", "/pet", "/tree", "/inbox"}.isdisjoint(command_names)
    assert {"/plugins", "/model", "/help"} <= command_names
    assert app.pet is None
    assert app.root.overlays == ()

    # Calling pet helpers defensively when pet-overlay is disabled must not crash.
    app.preview_pet("cat")
    app.preview_pet(None)

    # Background startup must neither start the inbox watcher nor trigger the updater check/offer.
    update_calls: list[str] = []
    monkeypatch.setattr(app, "start_update_check", lambda: update_calls.append("check") or None)
    monkeypatch.setattr(app, "offer_update", lambda: update_calls.append("offer") or None)
    monkeypatch.setattr(app, "_warm_runtime", lambda: None)
    monkeypatch.setattr(app, "_start_messaging", lambda: None)
    monkeypatch.setattr(app, "_warm_mentions", lambda registry: None)
    monkeypatch.setattr(app, "_run_workbench_startup", lambda: None)

    app.start_background()
    try:
        assert app._operator_inbox_watch is None
        assert update_calls == []
    finally:
        await app.stop_background()


async def test_composer_slot_plugin_mounts_above_composer_and_disabling_task_panel_is_safe(tmp_path: Path):
    """Registered composer slots mount above the composer in priority order, and disabling `task-panel` omits `app.panel`."""
    from zettcode.app.agent import TerminalAgent
    from zettcode.app.ui.app import ZettCodeApp
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.plugin_api import ComposerSlotContext, ComposerSlotProvider
    from zettcode.tui import Widget

    class BannerWidget(Widget):
        def __init__(self, label: str) -> None:
            super().__init__()
            self.label = label

        def preferred_height(self) -> int:
            return 1

        def render(self, canvas: Canvas) -> None:
            if not self.rect.empty:
                canvas.draw_text(self.rect.x, self.rect.y, self.label, Style())

    class FirstSlot(ComposerSlotProvider):
        name = "banner-top"
        priority = 10

        def build(self, context: ComposerSlotContext) -> Widget:
            return BannerWidget("TOP-SLOT")

    class SecondSlot(ComposerSlotProvider):
        name = "banner-bottom"
        priority = 80

        def build(self, context: ComposerSlotContext) -> Widget:
            return BannerWidget("BOTTOM-SLOT")

    base = rows_and_commands()
    plugins = replace(base, composer_slots=(FirstSlot(), *base.composer_slots, SecondSlot()))
    app = build_app(plugins=plugins)
    harness = _harness(app)
    harness.resize(80, 24)
    rendered = harness.render().text

    assert [name for name in app._composer_slots] == ["banner-top", "task-panel", "banner-bottom"]
    assert app.panel is not None
    assert "TOP-SLOT" in rendered and "BOTTOM-SLOT" in rendered
    assert rendered.index("TOP-SLOT") < rendered.index("BOTTOM-SLOT")

    # Disabling `task-panel` leaves `app.panel is None` and `_refresh_tasks()` remains a clean no-op.
    config = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="test-model", token="t"),),
        plugins_dir=tmp_path / "plugins",
        plugins_file=tmp_path / "plugins.json",
        themes_dir=tmp_path / "themes",
        update_file=tmp_path / "update.json",
        disabled_plugins=("task-panel",),
    )
    shell_no_tasks = ZettCodeApp(TerminalAgent.preview(config), auto_theme=False)
    assert shell_no_tasks.panel is None
    assert "task-panel" not in shell_no_tasks._composer_slots
    shell_no_tasks._refresh_tasks()
