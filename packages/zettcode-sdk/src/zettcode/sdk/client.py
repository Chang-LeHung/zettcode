"""The entry point: a client for one workspace, its settings, and the sessions in it.

::

    import zettcode.sdk as zc

    async with zc.Client("~/project", model="gpt-5", permission="safe") as client:
        result = await client.prompt("find the failing test and fix it", on_approval=zc.approve_commands("pytest"))
        print(result.text, result.usage.total_tokens)

A client is the terminal application without the terminal: the same agent, tools, plugins, MCP servers, skills,
project instructions, session store and permission levels, driven from code. It reads the same config file unless
it is given a configuration of its own (see :class:`Client`).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import difflib
import functools
import os
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

from zettcode.modes import MODE_FOLLOWUP, MODE_STEER
from zettcode.session_mode import MODE_GENERAL, BotRole
from zettcode.wire import HARNESS_ZETTCODE, BranchCache, SessionCache

from .errors import (
    ClientClosedError,
    ConfigurationError,
    SendError,
    SessionBusyError,
    SessionLockedError,
    SessionNotFoundError,
    WorkspaceConflictError,
)
from .events import AnyEvent, ReasoningDelta, TextDelta, ToolFinished, ToolStarted
from .handlers import ApprovalHandler, QuestionHandler
from .session import EventCallback, Prompt, RunStream, Session, messages_of
from .types import (
    CacheMode,
    ContextReport,
    Delivered,
    GlobalUsage,
    Image,
    IncomingMessage,
    MentionInfo,
    Message,
    ModelCheck,
    ModelInfo,
    Peer,
    PluginEntry,
    Receipt,
    RunResult,
    SavedSessionUsage,
    SendLimits,
    SessionInfo,
    SessionStatsInfo,
    StoredSession,
    StreamEvent,
    Usage,
    WorkspaceUsage,
    brief_of,
)

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zett_agent.extensions.shell_approval import ShellApprovalMode
    from zett_agent.model import ReasoningEffort

    from zettcode.broker.models import Receipt as BrokerReceipt
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.engine.agent import ZettCodeAgent
    from zettcode.engine.core import ZettCodeEngine
    from zettcode.engine.inbox import Inbox
    from zettcode.engine.plugins.commands import PlainCommand
    from zettcode.mentions import MentionRegistry
    from zettcode.messaging.messenger import Messenger
    from zettcode.messaging.relayed import Relayed

    from .branch_cache import BranchCacheReader
    from .history import HistoryRead, HistorySource
    from .types import DaemonInfo

__all__ = ["Client", "PluginReport", "SETTINGS", "Sessions", "TriggerInfo", "prompt", "prompt_sync"]

_T = TypeVar("_T")


class _Missing:
    """The default of a setting that was not given.

    ``None`` cannot be it: several settings take ``None`` as a value (``theme = "none"`` is the file's way of
    saying it, and ``mcp_config = None`` means there is no file), so a setting that was left out has to be told
    apart from one that was set to nothing.
    """

    def __repr__(self) -> str:  # pragma: no cover - debugging only
        return "UNSET"


_UNSET: Any = _Missing()

#: The configuration fields :class:`Client` takes by name, laid over whatever it read. `tests/test_sdk_config.py`
#: holds the signature to this list, so a field added to the configuration is either taken here or fails a test.
SETTINGS: tuple[str, ...] = (
    "store",
    "theme_file",
    "theme",
    "themes_dir",
    "pet",
    "pet_position",
    "icons",
    "inline_images",
    "max_fps",
    "cpu_budget",
    "boost_cpu_budget",
    "animation_cpu_budget",
    "reasoning_effort",
    "shell_approval",
    "reduced_motion",
    "parallel_tool_call",
    "max_iterations",
    "transcript_max_entries",
    "mouse_scroll_speed",
    "tips",
    "tool_display",
    "agents_md_enabled",
    "ask_user_enabled",
    "skills_enabled",
    "skill_roots",
    "skills_scope",
    "mcp_enabled",
    "mcp_config",
    "mcp_scope",
    "self_compaction",
    "statusline_hidden",
    "plugins_enabled",
    "disabled_plugins",
    "enabled_plugins",
    "plugin_settings",
    "config_tables",
    "plugins_file",
    "plugins_dir",
    "subagent_enabled",
    "subagent_max_iterations",
    "subagent_messaging",
    "todowrite_enabled",
    "jit_harness",
    "shell_network",
    "sessions_enabled",
    "im_send_back",
    "trusted_foreground_harnesses",
    "update_enabled",
    "update_file",
    "harness_dir",
    "harness_use",
    "keybinds",
    "keybinds_unbound",
)

#: What a client switches off unless it is told otherwise. The terminal application joins the broker that lets
#: sessions message each other and checks for a release in the background; a program embedding the agent should
#: not do either of those behind its back.
EMBEDDED_DEFAULTS: dict[str, object] = {"sessions_enabled": False, "update_enabled": False}

#: Maximum seconds an inbox-triggered turn waits for an in-flight stream to release its busy slot before requeuing.
_INBOX_IDLE_TIMEOUT = 5.0


@functools.cache
def _settings() -> frozenset[str]:
    """Return the names of the settings a client accepts. Read from the config class on first use, which imports it."""
    from zettcode.config import ZettCodeConfig

    return frozenset(field.name for field in dataclasses.fields(ZettCodeConfig))


@functools.cache
def _path_settings() -> tuple[frozenset[str], frozenset[str]]:
    """Return the settings that hold a path, and the ones that hold several, so a string can stand for either."""
    import typing

    from zettcode.config import ZettCodeConfig

    single: set[str] = set()
    several: set[str] = set()
    for name, hint in typing.get_type_hints(ZettCodeConfig).items():
        text = str(hint)
        if "Path" not in text:
            continue
        (several if text.startswith("tuple") else single).add(name)
    return frozenset(single), frozenset(several)


@functools.cache
def _enum_settings() -> dict[str, type]:
    """Return the settings that hold one of a fixed set of values, by the enum that lists them."""
    import enum
    import typing

    from zettcode.config import ZettCodeConfig

    return {
        name: hint
        for name, hint in typing.get_type_hints(ZettCodeConfig).items()
        if isinstance(hint, type) and issubclass(hint, enum.Enum)
    }


def _coerced(settings: Mapping[str, object]) -> dict[str, object]:
    """Return the settings read the way a config file's strings are: paths as paths, choices as their enum.

    The configuration stores whatever it is given for these, so a misspelt ``reasoning_effort`` would be accepted
    here and fail on the first request; checking it now is what turns it into an error that lists the valid values.
    """
    single, several = _path_settings()
    choices = _enum_settings()
    values: dict[str, object] = {}
    for name, value in settings.items():
        if name in single and isinstance(value, str):
            value = Path(value).expanduser()
        elif name in several and isinstance(value, (list, tuple)):
            value = tuple(Path(item).expanduser() if isinstance(item, str) else item for item in value)
        elif name in choices:
            value = _choice(name, value, choices[name])
        values[name] = value
    return values


def _incoming(relayed: Relayed) -> IncomingMessage:
    """Return one message another session sent as the value this SDK hands a program (see :meth:`Client.join_sessions`)."""
    from .relay import incoming_of

    return incoming_of(relayed)


def _choice(name: str, value: object, kind: type) -> object:
    """Return ``value`` as a member of ``kind``, accepting a member, or its value in any case."""
    if isinstance(value, kind):
        return value
    if isinstance(value, str):
        try:
            return kind(value.strip().lower())
        except ValueError:
            pass
    allowed = ", ".join(str(member.value) for member in kind)  # type: ignore[attr-defined]
    raise ConfigurationError(f"{name} must be one of: {allowed} (got {value!r})")


#: The clients that are open in this process, and the working directory the process had before the first one.
_OPEN: weakref.WeakSet[Client] = weakref.WeakSet()
_ORIGINAL_CWD: list[str] = []


@dataclass(frozen=True, slots=True)
class TriggerInfo:
    """Where one trigger a plugin registered is.

    Attributes:
        name: The trigger's name.
        scope: ``"process"`` (one per process) or ``"machine"`` (one on the whole machine).
        state: ``pending``, ``standby`` (another process holds the machine's lock), ``running``, ``skipped`` (another
            runtime in this process runs it), ``finished``, ``failed`` or ``stopped``.
        detail: Why, for ``standby``, ``skipped`` and ``failed``; empty otherwise.
    """

    name: str
    scope: str
    state: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class PluginReport:
    """The plugins a client loaded.

    Attributes:
        loaded: Their names, in the order they take part (built-in ones first).
        failures: One message per plugin that could not be loaded; what fails is reported, never fatal.
        plain_commands: The commands the plugins registered for every front end — text, a Markdown document, or a
            preset for a turn — in registration order, so a client with no terminal can offer them.
        entries: The same plugins as a list shows them: what loaded, what the next start will leave out, and what could
            not load, each with the origin a switch is written with. A front end with a panel reads this; `loaded`
            and `failures` stay for the callers that only want the names.
        triggers: Where each trigger the plugins registered is, and what it is doing; empty until the runtime has
            started.
    """

    loaded: tuple[str, ...]
    failures: tuple[str, ...]
    plain_commands: tuple[PlainCommand, ...] = ()
    entries: tuple[PluginEntry, ...] = ()
    triggers: tuple[TriggerInfo, ...] = ()


def _plugin_entry(entry: Any) -> PluginEntry:
    """Return an engine-side plugin entry as the plain value the SDK hands out."""
    return PluginEntry(
        name=entry.name,
        origin=entry.origin,
        required=entry.required,
        enabled=entry.enabled,
        failure=entry.failure,
        setting=entry.setting,
        switchable=entry.switchable,
        why=entry.why,
        note=entry.note,
        description=entry.description,
    )


def build_config(
    workspace: str | Path | None,
    config: ZettCodeConfig | None,
    config_path: str | Path | None,
    models: Sequence[ModelConfig | Mapping[str, object]] | None,
    settings: Mapping[str, object],
) -> ZettCodeConfig:
    """Return the configuration a client runs with.

    Where it comes from, in order: ``config`` as given; else ``models`` on top of the defaults, the config file not
    read at all; else the config file (``config_path``, ``$ZETTCODE_CONFIG`` or ``~/.zettcode/config.toml``).
    ``settings`` are then laid over it by field name.

    Raises:
        ConfigurationError: The workspace is not a directory, a setting name is unknown (with a suggestion), a model
            entry is malformed, or the file is unreadable or holds no model.
    """
    if "workspace" in settings:
        raise ConfigurationError("Pass the workspace as the first argument, not as a setting")
    from zettcode.config import ZettCodeConfig, load_config

    known = _settings()
    unknown = sorted(name for name in settings if name not in known)
    if unknown:
        hints = []
        for name in unknown:
            close = difflib.get_close_matches(name, sorted(known), n=1)
            hints.append(f"{name!r}" + (f" (did you mean {close[0]!r}?)" if close else ""))
        raise ConfigurationError(f"Unknown setting: {', '.join(hints)}")
    chosen = workspace if workspace is not None else (config.workspace if config is not None else Path.cwd())
    try:
        root = Path(chosen).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ConfigurationError(f"The workspace {str(chosen)!r} does not exist") from error
    if not root.is_dir():
        raise ConfigurationError(f"The workspace {str(root)!r} is not a directory")
    try:
        if config is not None:
            base = replace(config, workspace=root)
            embedded: dict[str, object] = {}
        elif models is not None:
            base = ZettCodeConfig(workspace=root, models=_models(models))
            embedded = dict(EMBEDDED_DEFAULTS)
        else:
            # A file with no `[[models]]` is not a machine with no model: a plugin can offer one, and the runtime
            # starts on the first it finds. Nothing available at all refuses the first request, with one sentence.
            base = load_config(root, path=config_path, require_models=False)
            embedded = dict(EMBEDDED_DEFAULTS)
        coerced = _coerced(settings)
        if (
            "cpu_budget" in coerced
            and "boost_cpu_budget" in coerced
            and isinstance(coerced["cpu_budget"], (int, float))
            and isinstance(coerced["boost_cpu_budget"], (int, float))
            and not isinstance(coerced["cpu_budget"], bool)
            and not isinstance(coerced["boost_cpu_budget"], bool)
            and float(coerced["boost_cpu_budget"]) < float(coerced["cpu_budget"])
        ):
            raise ValueError("boost_cpu_budget must be greater than or equal to cpu_budget")
        if (
            "boost_cpu_budget" in coerced
            and "cpu_budget" not in coerced
            and isinstance(coerced["boost_cpu_budget"], (int, float))
            and not isinstance(coerced["boost_cpu_budget"], bool)
            and float(coerced["boost_cpu_budget"]) < base.cpu_budget
        ):
            raise ValueError("boost_cpu_budget must be greater than or equal to cpu_budget")
        return replace(base, **cast("dict[str, Any]", {**embedded, **coerced}))
    except ConfigurationError:
        raise
    except (ValueError, TypeError, AttributeError) as error:
        # AttributeError is what a value of the wrong kind raises inside the configuration's own checks.
        raise ConfigurationError(f"Invalid configuration: {error}") from error


def _models(entries: Sequence[ModelConfig | Mapping[str, object]]) -> tuple[ModelConfig, ...]:
    """Return the model entries as :class:`ModelConfig`, accepting plain mappings of the same fields."""
    from zettcode.config import ModelConfig

    if isinstance(entries, (str, bytes)) or not isinstance(entries, Sequence) or not entries:
        raise ConfigurationError("models must be a non-empty list of ModelConfig or dicts")
    built: list[ModelConfig] = []
    for entry in entries:
        if isinstance(entry, ModelConfig):
            built.append(entry)
        elif isinstance(entry, Mapping):
            try:
                built.append(ModelConfig(**entry))  # type: ignore[arg-type]
            except (TypeError, ValueError) as error:
                raise ConfigurationError(f"Invalid model entry {dict(entry)!r}: {error}") from error
        else:
            raise ConfigurationError(f"A model entry is a ModelConfig or a dict, not {type(entry).__name__}")
    return tuple(built)


class Client:
    """The agent for one workspace.

    Args:
        workspace: The directory the agent works in; ``None`` is the current one (or ``config.workspace``).
        config: A ready configuration. Nothing is read from disk, and the embedding defaults are not applied.
        config_path: A config file to read instead of the default one. Ignored when ``config`` or ``models`` is given.
        models: Models to use without any config file: :class:`~zettcode.config.ModelConfig` entries or dicts of the
            same fields (``{"model": "gpt-5", "token": "sk-..."}``). The first is the active one.
        model: The model to start on, by the name :attr:`models` lists.
        effort: The reasoning level to start on.
        permission: The shell permission level: ``deny``, ``ask``, ``safe`` (every command in a sandbox) or ``full``.
        resume: A session id to continue instead of starting a new conversation.
        system_prompt: A role for this client's runs, appended to the system prompt of every request it makes — how a
            program sets the part it plays. The process's, not the session's: a stored conversation opened by another
            client runs without it, and it is no configuration field, so a client that sets none sends the usual
            prompt.
        compact_percent: Automatic compaction threshold for this client, as a percentage of the active model's
            context window. ``None`` uses the configured model threshold. Never written to disk.
        shared: Services handed to the plugins before activation, by name; a front end uses this for values its
            plugin flags parsed. A name the runtime owns is refused.
        store, theme_file, theme, themes_dir, pet, pet_position, icons, inline_images, max_fps, cpu_budget,
        boost_cpu_budget, animation_cpu_budget, reasoning_effort, shell_approval, reduced_motion,
        parallel_tool_call, max_iterations, transcript_max_entries, mouse_scroll_speed, tips, agents_md_enabled,
        ask_user_enabled, skills_enabled, skill_roots, skills_scope, mcp_enabled, mcp_config, mcp_scope,
        self_compaction, statusline_hidden, plugins_enabled, disabled_plugins, enabled_plugins, plugin_settings, config_tables, plugins_file, plugins_dir, subagent_enabled,
        subagent_max_iterations, subagent_messaging, todowrite_enabled, jit_harness, shell_network,
        sessions_enabled, im_send_back, trusted_foreground_harnesses, update_enabled, update_file, harness_dir, harness_use: One
            :class:`~zettcode.config.ZettCodeConfig` field each, laid over the configuration this client read. Every
            one is named and typed here, so a misspelt setting is a ``TypeError`` from Python rather than a
            configuration error; a value of the wrong type is still a ``ConfigurationError``. ``None`` is a value
            for the fields that take one, and leaving a field out is the only way to keep the configured value.

    The client defaults to ``sessions_enabled=False`` and ``update_enabled=False``: a program embedding the agent
    neither joins the broker that lets terminal sessions message one another nor checks PyPI. Turning sessions on and
    calling :meth:`join_sessions` makes this client one of the sessions the others can address.

    Use it as ``async with Client(...) as client`` (or call :meth:`aclose`) so the provider connection and the session
    lock are released. The coding tools work relative to the process's working directory, so creating a client
    changes it to the workspace and closing the last client puts it back; clients on two different workspaces cannot
    be open at once in one process.

    Raises:
        ConfigurationError: The configuration, or a model, effort or permission chosen from it, is not usable.
        WorkspaceConflictError: Another open client works in a different directory.
        SessionNotFoundError: ``resume`` names a session that cannot be read.
    """

    workspace: Path

    def __init__(
        self,
        workspace: str | Path | None = None,
        *,
        config: ZettCodeConfig | None = None,
        config_path: str | Path | None = None,
        models: Sequence[ModelConfig | Mapping[str, object]] | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission: str | None = None,
        resume: str | None = None,
        system_prompt: str | None = None,
        compact_percent: float | None = None,
        shared: Mapping[str, object] | None = None,
        # The configuration fields, named and typed rather than taken as any keyword: a misspelt one is then a
        # TypeError from Python at the call, not a configuration error raised once the client is being built.
        store: str | Path = _UNSET,
        theme_file: str | Path | None = _UNSET,
        theme: str | None = _UNSET,
        themes_dir: str | Path = _UNSET,
        pet: str | None = _UNSET,
        pet_position: tuple[float, float] | None = _UNSET,
        icons: str = _UNSET,
        inline_images: bool = _UNSET,
        max_fps: float = _UNSET,
        cpu_budget: float = _UNSET,
        boost_cpu_budget: float = _UNSET,
        animation_cpu_budget: float = _UNSET,
        reasoning_effort: ReasoningEffort | str = _UNSET,
        shell_approval: ShellApprovalMode | str = _UNSET,
        reduced_motion: bool = _UNSET,
        parallel_tool_call: bool = _UNSET,
        max_iterations: int = _UNSET,
        transcript_max_entries: int = _UNSET,
        mouse_scroll_speed: float = _UNSET,
        tips: bool = _UNSET,
        tool_display: str = _UNSET,
        agents_md_enabled: bool = _UNSET,
        ask_user_enabled: bool = _UNSET,
        skills_enabled: bool = _UNSET,
        skill_roots: Sequence[str | Path] = _UNSET,
        skills_scope: str = _UNSET,
        mcp_enabled: bool = _UNSET,
        mcp_config: str | Path | None = _UNSET,
        mcp_scope: str = _UNSET,
        self_compaction: bool = _UNSET,
        statusline_hidden: Sequence[str] = _UNSET,
        plugins_enabled: bool = _UNSET,
        disabled_plugins: Sequence[str] = _UNSET,
        enabled_plugins: Sequence[str] = _UNSET,
        plugin_settings: Mapping[str, Mapping[str, object]] = _UNSET,
        config_tables: Mapping[str, Mapping[str, object]] = _UNSET,
        plugins_file: str | Path = _UNSET,
        plugins_dir: str | Path = _UNSET,
        subagent_enabled: bool = _UNSET,
        subagent_max_iterations: int = _UNSET,
        subagent_messaging: bool = _UNSET,
        todowrite_enabled: bool = _UNSET,
        jit_harness: bool = _UNSET,
        shell_network: bool = _UNSET,
        sessions_enabled: bool = _UNSET,
        im_send_back: bool = _UNSET,
        trusted_foreground_harnesses: tuple[str, ...] = _UNSET,
        update_enabled: bool = _UNSET,
        update_file: str | Path = _UNSET,
        harness_dir: str | Path = _UNSET,
        harness_use: str = _UNSET,
        keybinds: Mapping[str, str] = _UNSET,
        keybinds_unbound: frozenset[str] | Sequence[str] = _UNSET,
    ) -> None:
        self._closed = False
        self._work_started_at: float | None = None
        self._stream: RunStream | None = None
        self._idle_event: asyncio.Event | None = None
        self._side_run: RunStream | None = None
        #: Compaction points chosen while a run was in progress, one per model: the file was written on the spot,
        #: and these keep each model's pending point so the live refresh at the run's end lands on that model even
        #: if another one has since been selected, and several models' edits are all adopted.
        self._pending_compact: dict[ModelConfig, float] = {}
        #: Last projected model and the engine entry, pending compactions and override it was built from.
        self._active_model_cache: tuple[tuple[object, ...], ModelInfo | None] | None = None
        self._handles: dict[str, Session] = {}
        self._switching = asyncio.Lock()
        self._messenger: Messenger | None = None
        given: dict[str, object] = {}
        # A plain loop, not a comprehension: a comprehension has a scope of its own before Python 3.12 inlines it,
        # and `locals()` inside one is then the comprehension's, not this constructor's.
        for name in SETTINGS:
            value = locals()[name]
            if value is not _UNSET:
                given[name] = value
        if compact_percent is not None and not 0 < compact_percent <= 100:
            raise ConfigurationError("The compaction percentage must be greater than 0 and at most 100")
        resolved = build_config(workspace, config, config_path, models, given)
        self._register(resolved.workspace)
        # Imported here, not at the top of the module: importing the SDK costs nothing until a client is made.
        from zettcode.engine.agent import ZettCodeAgent
        from zettcode.engine.core import ZettCodeEngine
        from zettcode.engine.plugins.loader import PluginActivationError
        from zettcode.messaging.messenger import SESSION_LINK, Messenger

        from .builtins import load_agent_plugins
        from .translation import AgentBridge

        try:
            runtime = ZettCodeEngine.preview(resolved, load_agent_plugins, shared=shared, system_prompt=system_prompt)
        except PluginActivationError as error:
            self._unregister()
            raise ConfigurationError(str(error)) from error
        except BaseException:
            self._unregister()
            raise
        # The plugin built the line from the configuration; the client is what tells it about this session and what
        # sends through it. Read after preview, because that is when the plugins activate.
        self._messenger = runtime.plugins.find(SESSION_LINK, Messenger)
        self._agent = ZettCodeAgent(runtime)
        self._bind_context_page(runtime)
        self._bridge = AgentBridge(self._agent)
        #: The turns this client started from the inbox, kept so a task is not collected while it runs.
        self._delivering: set[asyncio.Task[object]] = set()
        self._inbox_start()
        self._fresh = {runtime.session_id}
        self._session_epoch: int = 0
        try:
            runtime.compact_percent_override = compact_percent
            if model is not None:
                self.use_model(model)
            elif compact_percent is not None and runtime.active_model is not None:
                runtime.resize_compaction(runtime.active_model)
            if effort is not None:
                # The client's setting, not a decision about the session: a daemon started with `--effort` thinks
                # as hard as it was told for as long as it runs, and must not leave that in the conversation for
                # the next reader of it.
                try:
                    self._agent.runtime.use_effort(effort, remember=False)
                except ValueError as error:
                    raise ConfigurationError(str(error)) from error
            if permission is not None:
                # The client's setting, not a decision about the session: a prompt that asks for `deny` must not
                # leave the session on `deny` for the next reader of it.
                try:
                    self._agent.runtime.use_permission(permission, remember=False)
                except ValueError as error:
                    raise ConfigurationError(str(error)) from error
            if resume is not None:
                self._resume_now(resume)
        except BaseException:
            self._dispose()
            raise
        self.sessions = Sessions(self)
        from .harness_library import HarnessLibrary

        #: The user-level library of named harnesses (see :class:`~zettcode.sdk.harness_library.HarnessLibrary`).
        self.harnesses = HarnessLibrary(
            lambda: self.config, settings_file=lambda: self.config_file, check_open=self._check_open
        )
        self._bind_llm()
        #: One reader for the workspace's ledger, so a second look at the usage reads only what changed.
        self._ledger_reader: Any = None
        #: One reader for the store's global ledger, shared across looks at all workspaces.
        self._global_ledger_reader: Any = None

    # -- process-wide bookkeeping --
    def _bind_llm(self) -> None:
        """Give the plugin model service the conversation's side-question entry point."""
        from zettcode.engine.plugins import LLM, ModelAccess

        bundle = getattr(self._agent.runtime, "plugins", None)
        access = None if bundle is None else bundle.find(LLM, ModelAccess)
        if access is not None:
            access.bind(lambda question, **options: self.session.ask(question, **options))

    def _bind_context_page(self, runtime: ZettCodeEngine) -> None:
        """Give the page service the client's own compact-percent write, so it shares the open check and errors."""
        from zettcode.engine.service_contracts import CONTEXT_PAGE, ContextPageService

        bundle = getattr(runtime, "plugins", None)
        if bundle is None:
            return
        page = bundle.find(CONTEXT_PAGE, ContextPageService)

        def writer(percent: float) -> tuple[str, str | None]:
            model, reason = self.use_compact_percent(percent)
            return model.name, reason

        if page is not None:
            page.bind_writer(writer)

    @classmethod
    def _around(cls, agent: ZettCodeAgent) -> Client:
        """Return a client over an agent that a front end built itself, a subclass with parts of its own.

        For the terminal, which adds slash commands and preferences to the engine's agent and then drives that agent
        through the SDK like any other program. It is not public: a program builds a client from a configuration. The
        front end keeps closing its agent, so the client takes no part in the process-wide bookkeeping of open
        workspaces (the agent's engine already moved the process into its workspace).
        """
        from .translation import AgentBridge

        client = cls.__new__(cls)
        client._closed = False
        client._stream = None
        client._idle_event = None
        client._side_run = None
        client._pending_compact = {}
        client._active_model_cache = None
        client._handles = {}
        client._switching = asyncio.Lock()
        # The plugin built the line and provides it by name; a client over an agent the front end built has no
        # configuration of its own to build one from, so it reads the one the plugins already hold.
        from zettcode.messaging.messenger import SESSION_LINK, Messenger

        bundle = getattr(agent.runtime, "plugins", None)
        client._messenger = None if bundle is None else bundle.find(SESSION_LINK, Messenger)
        client.workspace = agent.runtime.config.workspace
        client._agent = agent
        client._bind_context_page(agent.runtime)
        client._bridge = AgentBridge(agent)
        client._fresh = {agent.runtime.session_id}
        client.sessions = Sessions(client)
        client._bind_llm()
        client._ledger_reader = None
        client._global_ledger_reader = None
        return client

    @property
    def _link(self) -> Messenger | None:
        """Return the line to the other sessions, as the messaging plugin built it.

        The plugin provides it by name once it activates, and the client reads it back after preview; this is the
        client's handle for telling the session's state and sending through it.
        """
        return self._messenger

    # -- process-wide bookkeeping --
    def _register(self, workspace: Path) -> None:
        """Refuse a second workspace in this process, and remember the working directory to restore."""
        for other in list(_OPEN):
            if not other._closed and other.workspace != workspace:
                raise WorkspaceConflictError(
                    f"A client for {other.workspace} is open; this process's working directory is shared, "
                    f"so {workspace} must wait until it is closed"
                )
        self.workspace = workspace
        if not _OPEN:
            _ORIGINAL_CWD[:] = [os.getcwd()]
        _OPEN.add(self)

    def _unregister(self) -> None:
        _OPEN.discard(self)
        if not _OPEN and _ORIGINAL_CWD:
            original = _ORIGINAL_CWD.pop()
            try:
                os.chdir(original)
            except OSError:
                pass  # the directory it started in is gone; staying in the workspace is the lesser evil

    def _dispose(self) -> None:
        """Release what a client holds without awaiting anything; the path a failed construction takes."""
        self._closed = True
        try:
            self._agent.runtime.session_locks.release()
        finally:
            self._unregister()

    # -- the life of the client --
    async def __aenter__(self) -> Client:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.aclose()

    @property
    def closed(self) -> bool:
        """Return whether :meth:`aclose` has run."""
        return self._closed

    async def aclose(self) -> None:
        """Stop a run in progress and release the provider connections, the session store and the session lock.

        Safe to call twice, and to call while a run is in progress: the run is closed first.
        """
        if self._closed:
            return
        self._closed = True
        if self._idle_event is not None:
            self._idle_event.set()
        # The turns the inbox started are this client's too: one still running would be closed inside its own generator
        # when the runtime lets go (`aclose(): asynchronous generator is already running`), so they are stopped first.
        delivering, self._delivering = self._delivering, set()
        for task in delivering:
            task.cancel()
        if delivering:
            await asyncio.gather(*delivering, return_exceptions=True)
        # The plugin built the line and closes it with the runtime; a client that is leaving also closes it now, so
        # the broker drops this session before the slower teardown. Closing twice is safe, and the first one counts.
        messenger, self._messenger = self._messenger, None
        stream = self._stream
        try:
            if messenger is not None:
                await messenger.close()
            if stream is not None:
                await stream.aclose()
        finally:
            try:
                if self._side_run is not None:
                    await self._side_run.aclose()
            finally:
                await self._close_runtime()

    def warm(self) -> asyncio.Task[Any] | None:
        """Pre-warm runtime imports, provider client, and tokenizer without waiting for the first turn.

        Safe to call multiple times or before a model is configured; returns the background build task when
        started, or ``None`` when closed or still unconfigured.
        """
        if self._closed:
            return None
        runtime = self._agent.runtime
        if runtime.active_model is None:
            return None
        try:
            task = runtime.start()
        except (ValueError, RuntimeError):
            return None

        def _observe(done_task: asyncio.Task[Any]) -> None:
            if not done_task.cancelled():
                done_task.exception()

        task.add_done_callback(_observe)
        return task

    async def _close_runtime(self) -> None:
        try:
            await self._agent.runtime.aclose()
        finally:
            try:
                self._agent.runtime.session_locks.release()
            finally:
                self._unregister()

    def _check_open(self) -> None:
        if self._closed:
            raise ClientClosedError("This client was closed")

    @property
    def busy(self) -> bool:
        """Return whether a run is in progress on this client.

        One run at a time is the client's contract: a turn, a side question or a resume takes it until it ends, and
        asking for another raises :class:`SessionBusyError`. A front end that keeps a busy flag of its own wants this
        as well, because something other than that front end can take the slot — a plugin asking the model for itself,
        as a recap does.
        """
        return self._stream is not None

    def _check_free(self) -> None:
        if self._stream is not None:
            raise SessionBusyError(
                "A run is already in progress on this client. Wait for it, or close it: leave the `async with "
                "session.stream(...)` block, `await run.aclose()`, or cancel the task"
            )

    def _claim(self, stream: RunStream) -> None:
        if self._stream is not None and self._stream is not stream:
            self._check_free()
        if self._pending_compact:
            self._apply_pending_compact()
        self._stream = stream
        if self._idle_event is not None:
            self._idle_event.clear()
        self._describe(busy=True)
        self._stream_mark("begin")

    def _release(self, stream: RunStream) -> None:
        if self._stream is stream:
            self._stream = None
            if self._idle_event is not None:
                self._idle_event.set()
            if self._side_run is None:
                self._apply_pending_compact()
            self._describe(busy=False)
            self._stream_mark("end")

    async def _wait_until_free(self, timeout: float) -> bool:
        """Wait until the busy stream slot is released, returning ``False`` if ``timeout`` elapses or closed."""
        if self._closed:
            return False
        if self._stream is None:
            return True
        if timeout <= 0:
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        if self._idle_event is None:
            self._idle_event = asyncio.Event()
        while self._stream is not None and not self._closed:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            self._idle_event.clear()
            if self._stream is None or self._closed:
                break
            try:
                await asyncio.wait_for(self._idle_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return self._stream is None and not self._closed
        return self._stream is None and not self._closed

    @staticmethod
    def _same_compact_model(entry: ModelConfig, target: ModelConfig) -> bool:
        """Return whether two model entries name the same model, ignoring their compaction points."""
        return entry == target or replace(entry, compact_percent=target.compact_percent) == target

    def _apply_pending_compact(self) -> None:
        """Refresh the live model lists with compaction points chosen during a run, now that no turn is running.

        The file was already written for each model that was in use when its point was chosen. This never writes it
        again: another model may be in use by now, and a second write through the active model would land on that
        one. Every pending model is applied, so changing two models during one run keeps both edits live.
        """
        pending, self._pending_compact = self._pending_compact, {}
        for model, percent in pending.items():
            try:
                self._agent.apply_pending_compact_percent(model, percent)
            except Exception:  # noqa: BLE001 - the file was already written; a live refresh must not break teardown
                pass

    def _check_side_free(self) -> None:
        if self._side_run is not None:
            raise SessionBusyError("A side question is already in progress on this client")

    def _claim_side(self, stream: RunStream) -> None:
        self._check_side_free()
        if self._stream is None and self._pending_compact:
            self._apply_pending_compact()
        self._side_run = stream

    def _release_side(self, stream: RunStream) -> None:
        if self._side_run is stream:
            self._side_run = None
            if self._stream is None:
                self._apply_pending_compact()

    # -- sessions --
    @property
    def config(self) -> ZettCodeConfig:
        """Return the configuration in force."""
        return self._agent.runtime.config

    @property
    def session(self) -> Session:
        """Return the current conversation, which a new client starts empty."""
        return self._handle(self._agent.session_id)

    async def spawn_daemon(
        self,
        workspace: str | Path | None = None,
        *,
        model: str | None = None,
        effort: str | None = None,
        resume: str | None = None,
        name: str | None = None,
        title: str | None = None,
        permission: str | None = None,
        system_prompt: str | None = None,
        harness: str | None = None,
        collaboration_mode: Literal["default", "plan"] | None = None,
        result_file: str | Path | None = None,
    ) -> DaemonInfo:
        """Spawn from this active client, inheriting its plugins and current shell policy.

        An omitted permission keeps a recorded daemon's saved level. Without a record, it uses the current policy,
        with ``ask`` mapped to ``deny`` so a live inbox is not required. Trusted callers may explicitly choose
        another level, including ``ask`` for live inbox approvals. Model and effort keep the module helper's
        defaults; the workspace defaults to this one. ``harness`` and ``collaboration_mode`` are forwarded to
        the module helper; omitting them preserves the saved values on resume.
        """
        from .daemons import spawn_daemon

        self._check_open()
        inherited = "deny" if self.permission == "ask" else self.permission
        return await spawn_daemon(
            self.workspace if workspace is None else workspace,
            model=model,
            effort=effort,
            resume=resume,
            name=name,
            title=title,
            permission=permission,
            collaboration_mode=collaboration_mode,
            harness=harness,
            system_prompt=system_prompt,
            plugin_state=self._export_daemon_state(),
            _inherited_permission=inherited,
            result_file=result_file,
        )

    def _export_daemon_state(self) -> dict[str, dict[str, Any]]:
        """Snapshot the actual active plugins for a new daemon or its durable record.

        Export failures are fatal to inheritance, never replaced with an empty/local backend.
        """
        from zettcode.engine.plugins.children import ChildSession

        from .errors import DaemonStartError

        self._check_open()
        try:
            return self._agent.runtime.plugins.export_child(ChildSession("daemon"))
        except Exception as error:
            raise DaemonStartError(f"Plugin child state could not be exported: {error}") from error

    # -- the other sessions --
    async def join_sessions(self, on_message: Callable[[IncomingMessage], Receipt], *, direct: bool = False) -> bool:
        """Join the session broker, so other ZettCode sessions can find this one and send it messages.

        The terminal joins it too; a program embedding the agent does not unless it is built with
        ``sessions_enabled=True``, which is what this call needs to have anything to join.

        Args:
            on_message: Called on the event loop with every message another session sends. It must not block; what
                it returns is the answer the sender's agent is given — whether the message was taken, and whether
                the turn it starts has begun or is waiting.
            direct: Say that this client runs a message with ``IncomingMessage.direct`` set as its reader's own
                prompt, and answers it with :meth:`send_back`; a chat window then talks to it as a reader would.

        Returns:
            Whether this client is reachable now; ``False`` when sessions are switched off for it.

        Raises:
            ClientClosedError: The client was closed.
        """
        self._check_open()
        messenger = self._link
        if messenger is None:
            return False
        self._messenger = messenger
        messenger.direct = direct
        messenger.receiver = lambda relayed: self._receipt(on_message(_incoming(relayed)))
        self._describe(busy=self._stream is not None)
        await messenger.start()
        return True

    def relay(
        self,
        message: IncomingMessage,
        *,
        on_approval: ApprovalHandler | None = None,
        on_question: QuestionHandler | None = None,
        on_event: EventCallback | None = None,
        timeout: float | None = None,
        raw: bool = False,
        keep_events: bool = False,
        defer_answers: bool = False,
    ) -> RunStream:
        """Run one turn for a message another session sent, as the terminal does when one arrives.

        The message is what the model reads, framed with where it came from; the answer belongs to this session's
        own reader, and the sender sees nothing of it unless the model replies with ``send_message``.
        """
        return self.session.relay(
            message,
            on_approval=on_approval,
            on_question=on_question,
            on_event=on_event,
            timeout=timeout,
            raw=raw,
            keep_events=keep_events,
            defer_answers=defer_answers,
        )

    @property
    def reachable(self) -> bool:
        """Return whether the session broker is connected right now: the line every send and every peer rides on."""
        messenger = self._link
        return messenger is not None and messenger.connected

    @property
    def handle(self) -> str:
        """Return the name the other sessions call this one by, or an empty string before it is registered."""
        messenger = self._link
        return messenger.handle if messenger is not None else ""

    def peers(self) -> tuple[Peer, ...]:
        """Return the other sessions that are registered with the broker now, from memory (nothing is asked).

        A front end that lists who can be written to repaints from :meth:`watch_peers` and reads this. It is empty
        without a broker, and a client that never joined the sessions sees nobody.
        """
        messenger = self._link
        if messenger is None:
            return ()
        return tuple(
            Peer(
                entry.session_id,
                entry.handle,
                entry.title,
                entry.workspace,
                entry.status,
                entry.kind,
                entry.direct,
                entry.work_started_at,
                entry.started_at,
                entry.harness,
                entry.model,
                entry.context_tokens,
                entry.context_window,
                entry.cache_hit_rate,
                entry.session_cache,
                entry.branch_cache,
            )
            for entry in messenger.peers()
        )

    def watch_peers(self, callback: Callable[[], None] | None) -> None:
        """Call ``callback`` on the event loop whenever the peers change or the broker is lost or found again.

        It takes no arguments: read :meth:`peers` and :attr:`reachable` for the state. ``None`` stops the calls.
        There is one listener; a second call replaces the first.
        """
        messenger = self._link
        if messenger is None:
            return
        messenger.on_change = callback
        messenger.on_problem = None if callback is None else (lambda _said: callback())

    def watch_traffic(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        """Call ``callback`` on the event loop with every message that passes through the broker (``None`` stops).

        A line is ``{"kind": "message", "message": {...}}`` for a message that was handed over (who sent it, who
        took it, when, and the text), or ``{"kind": "graph"}`` when who is here or which groups exist changed. This
        is a view of the whole broker for a front end that draws who talks to whom; it is not this session's mail.
        """
        messenger = self._link
        if messenger is not None:
            messenger.client.observe(callback)

    async def traffic_graph(self, window: int = 0, *, brief: bool = False) -> dict[str, Any]:
        """Return the broker's picture: ``sessions``, ``groups``, ``edges`` (messages per pair) and ``recent``.

        With ``window``, only the newest that many one-to-one messages are counted: an edge's ``count`` is what the
        two said in that stretch and ``total`` what they have said since the broker opened its file. The answer then
        also carries ``window`` — ``asked``, ``more`` (whether older messages remain) and ``sessions`` (how many
        sessions this broker has recorded one for) — and ``last``, a map from a session id to when it last took part
        in a one-to-one message. A page that draws the recent past widens its stretch with ``more`` until it holds
        enough sessions to fill its picture, instead of ranking every session ever seen, and dates its list rows by
        ``last`` rather than by the stretch. With ``brief``, ``recent`` leaves out the message text and delivery
        details, keeping the routing fields a graph of who talked to whom needs. :mod:`zettcode.broker.protocol` is
        the shape itself.

        Raises:
            ConfigurationError: This client did not join the sessions.
            SendError: The broker is not reachable.
        """
        return await self._traffic("graph", window, brief)

    async def traffic_older(self, before: int, limit: int = 50, group: str = "") -> dict[str, Any]:
        """Return the stored messages before the one with id ``before``, oldest first, and whether ``more`` remain.

        With ``group`` they are that group's own messages, and ``before`` of ``0`` asks for its newest.
        """
        return await self._traffic("older", before, limit, group)

    async def traffic_timeline(self, since: float, until: float, limit: int = 500) -> dict[str, Any]:
        """Return the messages the broker stored between two times (epoch seconds), oldest first.

        Nothing is sent again: this is what a front end replays on screen. The answer also says ``span`` (the times of
        the oldest and newest stored message) and ``now``.
        """
        return await self._traffic("timeline", since, until, limit)

    async def _traffic(self, what: str, *args: Any) -> dict[str, Any]:
        from zettcode.broker.models import SendError as BrokerSendError

        self._check_open()
        messenger = self._messenger
        if messenger is None:
            raise ConfigurationError("This client has not joined the sessions; call join_sessions first")
        try:
            client = messenger.client
            if what == "graph":
                window, brief = args
                return await client.graph(window, brief=brief) if brief else await client.graph(window)
            return await (client.older(*args) if what == "older" else client.timeline(*args))
        except BrokerSendError as error:
            raise SendError(error.reason, str(error)) from error

    def watch(self, session_id: str) -> None:
        """Ask to be told, as it happens, what the turns of another session say (see :meth:`watch_streams`).

        Kept while the client lives, and asked again when the broker connection is lost and found. Watching costs the
        watched session nothing while it is idle, and a few lines a second while it works.
        """
        messenger = self._link
        if messenger is not None:
            messenger.watch(session_id)

    def unwatch(self, session_id: str) -> None:
        """Stop being told what a session's turns say."""
        messenger = self._link
        if messenger is not None:
            messenger.unwatch(session_id)

    def watch_streams(self, callback: Callable[[StreamEvent], None] | None) -> None:
        """Call ``callback`` on the event loop with every :class:`~zettcode.sdk.types.StreamEvent` of a watched session.

        What is streamed is a view of the turn, not a record: pieces can be missed by a reader that falls behind, and
        the stored conversation (:meth:`Sessions.history_of`) is what is true once the turn has ended. ``None`` stops the
        calls; there is one listener.
        """
        messenger = self._link
        if messenger is None:
            return
        if callback is None:
            messenger.on_stream = None
            return

        def relay(session_id: str, wire: dict[str, Any]) -> None:
            event = StreamEvent.from_wire(session_id, wire)
            if event is not None:
                callback(event)

        messenger.on_stream = relay

    def _stream_event(self, event: Any) -> None:
        """Say what a running turn just did to whoever watches it; nothing happens when nobody does."""
        messenger = self._link
        if messenger is None or not messenger.client.watched:
            return
        if isinstance(event, TextDelta):
            messenger.stream("text", text=event.text)
        elif isinstance(event, ReasoningDelta):
            messenger.stream("thinking")
        elif isinstance(event, ToolStarted):
            messenger.stream("tool", id=event.call_id, name=event.name, brief=brief_of(event.arguments))
        elif isinstance(event, ToolFinished):
            messenger.stream("tool_end", id=event.call_id, ok=event.ok)

    def _stream_mark(self, kind: str) -> None:
        messenger = self._link
        if messenger is not None:
            messenger.stream(kind)

    @property
    def send_limits(self) -> SendLimits:
        """Return what the broker accepts from a sender, as it announced it (the defaults before it has)."""
        messenger = self._link
        if messenger is None:
            return SendLimits()
        limits = messenger.client.limits
        return SendLimits(limits.max_text, limits.rate_limit, limits.rate_window, limits.max_hops)

    async def send(
        self,
        to: str,
        text: str,
        *,
        direct: bool = False,
        mode: str = MODE_STEER,
        images: Sequence[Image] = (),
        exact: bool = False,
    ) -> Delivered:
        """Send a message to another ZettCode session without going through this session's model.

        Args:
            to: The session's handle, or its id.
            text: What to say; the sender's own words, so the receiving agent is told its reader typed it. It may be
                empty when ``images`` is not.
            direct: Ask a session that can (``Peer.direct``) to run the text as its own reader's prompt, and to send
                its final answer back with :meth:`send_back`. For any other session the flag is ignored.
            mode: What a busy recipient does with it: ``"steer"`` (the default) hands it to the request that is
                running so it changes course, and ``"followup"`` waits until that request ends. An idle recipient
                starts a turn either way.
            images: Pictures to send with it (at most four, 4 MiB each, 8 MiB together). Allowed on a ``direct``
                message or on a reader-originated (``via="user"``, non-external) message to a session that accepts
                direct prompts (``Peer.direct``); a group, an agent's message, an external sender or a non-direct
                target is refused ``invalid``. On a direct turn, or on daemon/external front ends, a non-multimodal
                model/harness refuses them; on a native relayed or steered turn, ``Session.relay``/``_steer_incoming``
                omits them with a model-only note.
            exact: Treat ``to`` only as an exact registered session ID, never falling back to handles, prefixes, or
                titles.

        Returns:
            What the receiving session answered: who took it, and whether the turn started, was steered into the
            running request, or is queued.

        Raises:
            ConfigurationError: This client did not join the sessions, so it has no line to send on.
            SendError: Nobody was reached, and why (``reason``).
        """
        from zettcode.broker.protocol import VIA_USER, ImageData

        self._check_open()
        messenger = self._messenger
        if messenger is None:
            raise ConfigurationError(
                "This client has not joined the sessions; build it with sessions_enabled=True and call join_sessions"
            )
        from zettcode.broker.models import SendError as BrokerSendError

        send_kwargs: dict[str, Any] = {
            "via": VIA_USER,
            "direct": direct,
            "mode": mode,
            "images": [ImageData(item.media_type, bytes(item.data)) for item in images],
        }
        if exact:
            send_kwargs["exact"] = True
        try:
            delivered = await messenger.send(to, text, **send_kwargs)
        except BrokerSendError as error:
            raise SendError(error.reason, str(error)) from error
        return Delivered(delivered.to.handle, delivered.disposition, delivered.direct)

    async def send_group(self, group: str, text: str, *, mode: str = MODE_FOLLOWUP) -> list[Delivered]:
        """Write to a group chat as this session's reader and return who took it.

        Every other member that is connected is handed the message. The session must be a member (see
        :meth:`join_group`).

        Raises:
            ConfigurationError: This client has not joined the sessions.
            SendError: The group is unknown, this session is not in it, nobody else is connected, or nobody took it.
        """
        self._check_open()
        messenger = self._messenger
        if messenger is None:
            raise ConfigurationError(
                "This client has not joined the sessions; build it with sessions_enabled=True and call join_sessions"
            )
        from zettcode.broker.models import SendError as BrokerSendError
        from zettcode.broker.protocol import VIA_USER

        try:
            reply = await messenger.send_group(group, text, via=VIA_USER, mode=mode)
        except BrokerSendError as error:
            raise SendError(error.reason, str(error)) from error
        return [Delivered(peer.handle, disposition) for peer, disposition in reply.delivered]

    async def join_group(self, group: str) -> None:
        """Make this session a member of a group chat, so that it can write to it.

        Raises:
            ConfigurationError: This client has not joined the sessions.
            SendError: The group is unknown or full.
        """
        self._check_open()
        messenger = self._messenger
        if messenger is None:
            raise ConfigurationError(
                "This client has not joined the sessions; build it with sessions_enabled=True and call join_sessions"
            )
        from zettcode.broker.models import SendError as BrokerSendError

        try:
            await messenger.join_group(group)
        except BrokerSendError as error:
            raise SendError(error.reason, str(error)) from error

    async def send_back(self, message: IncomingMessage, text: str) -> Delivered | None:
        """Send a turn's answer — or the reason it failed — back to the message's sender.

        A chat window's ``direct`` message is the common case; a daemon also answers the agent that messaged it when
        its turn failed. It goes as this session's agent speaking (not the reader), carrying the message's hop count
        on, so two sessions cannot keep answering each other. A sender that has gone, a refusal or a lost connection
        is not an error: the text is in this session's own conversation whatever happens to this copy, so ``None``
        says it was not sent — an external sender has no session to receive it.
        """
        from zettcode.broker.models import SendError as BrokerSendError
        from zettcode.broker.protocol import VIA_AGENT

        messenger = self._messenger
        if messenger is None or not text.strip():
            return None
        try:
            limit = messenger.client.limits.max_text
            # An answer is not "change what you are doing": it must never steer the recipient's running turn.
            delivered = await messenger.client.send(
                message.sender_id, text[:limit], hops=message.hops, via=VIA_AGENT, mode=MODE_FOLLOWUP
            )
        except BrokerSendError:
            return None
        return Delivered(delivered.to.handle, delivered.disposition)

    @staticmethod
    def _receipt(receipt: Receipt) -> BrokerReceipt:
        """Return the broker's copy of what the program answered a message with."""
        from zettcode.broker.models import Receipt as BrokerReceipt

        return BrokerReceipt(receipt.accepted, receipt.reason, receipt.disposition, receipt.busy)

    def report_work(self, work_started_at: float | None) -> None:
        """Report an enclosing turn's start (or its end) across individual runs, retries and naming.

        Background drivers own that turn's lifecycle; a run releasing its slot must not report idle mid-turn.
        """
        self._work_started_at = work_started_at
        self._describe(busy=self.busy)

    def _describe_switch(self) -> None:
        """Tell the broker which conversation is current the moment it changes, so mail for the old one is refused."""
        self._session_epoch = getattr(self, "_session_epoch", 0) + 1
        if self._messenger is not None:
            self._describe(busy=self.busy)

    def _describe(self, *, busy: bool) -> None:
        """Tell the broker what this session is, when there is a connection to tell it."""
        messenger = self._messenger
        if messenger is None:
            return
        session = self.session
        started = getattr(self, "_work_started_at", None)
        model = self.active_model
        usage = self.usage
        has_usage = usage.requests > 0 or usage.input_tokens > 0 or usage.output_tokens > 0
        messenger.describe(
            session.id,
            session.title,
            busy=busy or started is not None,
            work_started_at=started,
            model=model.name if model is not None else None,
            context_tokens=self.measured_context_tokens,
            context_window=model.context_window if model is not None else None,
            cache_hit_rate=self.last_cache_hit_rate,
            session_cache=self.session_cache,
            branch_cache=self.branch_cache,
            input_tokens=usage.input_tokens if has_usage else None,
            output_tokens=usage.output_tokens if has_usage else None,
            output_rate=usage.output_rate if has_usage else None,
            requests=usage.requests if has_usage else None,
        )

    def _handle(self, session_id: str) -> Session:
        handle = self._handles.get(session_id)
        if handle is None:
            handle = self._handles[session_id] = Session(self, session_id)
        return handle

    def _resume_now(self, session_id: str) -> None:
        """Continue a stored session at construction, where nothing else can be running."""
        try:
            stored = self._agent.load_session(session_id)
            self._agent.install_session(stored)
        except (ValueError, OSError) as error:
            raise SessionNotFoundError(f"Cannot open session {session_id!r}: {error}") from error

    async def _switch_to(self, session_id: str, by: RunStream | None = None) -> None:
        """Make ``session_id`` the conversation the agent works on, reading it from the store if it is stored.

        ``by`` is the run that is starting and already holds the busy slot; it may switch, nobody else may.
        """
        self._check_open()
        async with self._switching:
            if self._agent.session_id == session_id:
                return
            if self._stream is not None and self._stream is not by:
                self._check_free()
            try:
                stored = await asyncio.to_thread(self._agent.load_session, session_id)
            except (ValueError, OSError) as error:
                if session_id not in self._fresh:
                    raise SessionNotFoundError(f"Cannot open session {session_id!r}: {error}") from error
                self._agent.use_session(session_id)  # started here and never written: there is nothing to read
                self._describe_switch()
                return
            try:
                self._agent.install_session(stored)
            except (ValueError, OSError) as error:
                raise SessionNotFoundError(f"Cannot open session {session_id!r}: {error}") from error
            self._describe_switch()

    # -- what to run on --
    @property
    def models(self) -> tuple[ModelInfo, ...]:
        """Return the available models with effective compaction settings and mark the active one.

        Use :meth:`model_entries` to see the values written in the configuration file.
        """
        from .models import model_info

        runtime = self._agent.runtime
        active = self._agent.active_model
        out: list[ModelInfo] = []
        pending = self._pending_compact
        for entry in self._agent.models:
            is_active = entry is active or entry == active
            for target, percent in pending.items():
                if self._same_compact_model(entry, target):
                    entry = replace(entry, compact_percent=percent)
                    break
            out.append(model_info(runtime.compaction_model(entry), active=is_active))
        return tuple(out)

    @property
    def model(self) -> ModelInfo:
        """Return the model the next run uses.

        Raises:
            ConfigurationError: No model is configured or chosen. A front end that paints before there is one asks
                :attr:`active_model`, which answers ``None`` instead.
        """
        from zettcode.config import NO_MODEL_CHOSEN, NO_MODEL_REFUSAL

        active = self.active_model
        if active is None:
            raise ConfigurationError(NO_MODEL_CHOSEN if self._agent.models else NO_MODEL_REFUSAL)
        return active

    @property
    def active_model(self) -> ModelInfo | None:
        """Return the model the next run uses, or ``None`` on a machine that has none configured yet."""
        from .models import model_info

        entry = self._agent.active_model
        if entry is None:
            self._active_model_cache = None
            return None
        runtime = self._agent.runtime
        pending = tuple(
            (target.shown_name, target.model, target.base_url, percent)
            for target, percent in self._pending_compact.items()
        )
        key = (entry, pending, getattr(runtime, "compact_percent_override", None))
        cached = self._active_model_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        for target, percent in self._pending_compact.items():
            if self._same_compact_model(entry, target):
                entry = replace(entry, compact_percent=percent)
                break
        info = model_info(runtime.compaction_model(entry), active=True)
        self._active_model_cache = (key, info)
        return info

    @property
    def _compaction_max_tokens(self) -> int:
        """Read the live automatic compaction policy for the native daemon record."""
        return self._agent.runtime.compaction.max_tokens

    def use_model(self, name: str | ModelInfo) -> ModelInfo:
        """Choose the model for later runs, by the name :attr:`models` lists.

        Raises:
            ConfigurationError: No such model, or two share the name (give one a ``display_model``).
        """
        self._check_open()
        wanted = name.name if isinstance(name, ModelInfo) else name
        try:
            self._agent.use_model(wanted)
        except ValueError as error:
            raise ConfigurationError(f"{error}. Configured: {', '.join(info.name for info in self.models)}") from error
        if self._messenger is not None and self._messenger.started:
            self._describe(busy=self.busy)
        return self.model

    # -- the models the configuration file lists, edited while the client runs --
    @property
    def config_file(self) -> Path:
        """Return the configuration file the models are read from and written to."""
        return self._agent.config_file

    def model_entries(self) -> tuple[tuple[ModelInfo, Mapping[str, object]], ...]:
        """Return each model the file lists with the keys the file writes for it, in the file's order.

        The file is the source of truth for editing, not the models the client started with: a person may have changed
        it by hand since. The keys are what is *written*: a token left to an environment variable is absent, and the
        token a model has is never in them.

        Raises:
            ConfigurationError: The file cannot be read, is not valid, or lays its models out in a way that cannot be
                changed safely.
        """
        from .models import model_info

        self._check_open()
        active = self._agent.active_model
        try:
            found = self._agent.file_models()
        except ValueError as error:
            raise ConfigurationError(str(error)) from error

        def is_active(model: Any) -> bool:
            # The file's model and the one in use are read separately, so they are the same entry by what names it
            # (the token may differ, e.g. when it comes from the environment), not by being the same object.
            if active is None:
                return False
            return (model.shown_name, model.model, model.base_url) == (active.shown_name, active.model, active.base_url)

        return tuple((model_info(model, active=is_active(model)), entry) for model, entry in found)

    @property
    def _store_root(self) -> Path:
        """Return the root directory where this client's session store persists conversations."""
        self._check_open()
        return self._agent.runtime.persistence.root

    def _reconcile_session_settings(
        self,
        session_id: str,
        overrides: dict[str, str] | None = None,
    ) -> None:
        """Refresh cached session metadata from disk and reconcile server-remembered overrides."""
        if self._closed:
            return
        runtime = self._agent.runtime
        for key in ("mode", "bot_id"):
            runtime.delete_session_attr(session_id, "core", key)
        if runtime.session_id == session_id:
            with contextlib.suppress(Exception):
                runtime._adopt_mode()
        if not overrides:
            return
        for key in ("permission", "effort"):
            runtime.delete_session_attr(session_id, "core", key)
        if runtime.session_id == session_id:
            with contextlib.suppress(Exception):
                runtime._adopt_permission()
            with contextlib.suppress(Exception):
                runtime.adopt_effort()
        if "permission" in overrides:
            stored = runtime.permission_choice(session_id)
            if stored is None:
                default = runtime.default_permission
                if str(getattr(default, "value", default)) != str(overrides["permission"]):
                    overrides.pop("permission", None)
            else:
                overrides["permission"] = str(stored)
        if "effort" in overrides:
            stored_effort = runtime.effort_choice(session_id)
            if stored_effort is None:
                default_effort = runtime.default_effort
                if str(getattr(default_effort, "value", default_effort)) != str(overrides["effort"]):
                    overrides.pop("effort", None)
            else:
                overrides["effort"] = str(stored_effort)

    def _refresh_models(self) -> tuple[ModelInfo, ...]:
        """Adopt the model list the configuration file currently holds, without writing it.

        Another client or process may have added, edited or removed an entry; a pinned session's client
        must see those changes before a targeted settings request names one of them.

        Raises:
            ConfigurationError: The file cannot be read, is not valid, or leaves no model configured.
        """
        self._check_open()
        try:
            found = self._agent.file_models()
            models = tuple(model for model, _entry in found)
            if models or self._agent.runtime.provided_models:
                self._agent.runtime.replace_models(models)
                # The file now holds the authoritative thresholds; a deferred live update queued before this read
                # would put an older one back when the run ends.
                # Only entries the file holds: a live-only edit (a plugin's model) was never on disk.
                kept = {(m.shown_name, m.model, m.base_url) for m in models}
                self._pending_compact = {
                    model: percent
                    for model, percent in self._pending_compact.items()
                    if (model.shown_name, model.model, model.base_url) not in kept
                }
        except ValueError as error:
            raise ConfigurationError(str(error)) from error
        return self.models

    def add_model(self, entry: Mapping[str, object]) -> ModelInfo:
        """Add one model to the file and to this client, and return it. The model in use does not change.

        The entry uses the file's own keys (see :func:`zettcode.sdk.add_model`). The file is written first, so a write
        that fails leaves the client as it was.

        Raises:
            ConfigurationError: The entry is not a model that can be called, or the file cannot be edited.
        """
        from .models import model_info

        self._check_open()
        try:
            return model_info(self._agent.add_configured_model(entry))
        except ValueError as error:
            raise ConfigurationError(str(error)) from error

    def update_model(self, which: str | int, changes: Mapping[str, object]) -> ModelInfo:
        """Change one model in the file and in this client; keys not named stay as they are.

        As :func:`zettcode.sdk.update_model` does for the file alone: the token is kept unless a new one is given,
        and a key whose value is ``None`` is removed from the entry.

        Args:
            which: The model's name (its display name, or its id), or its place in :meth:`model_entries` counted from
                zero, which tells apart two entries that share a name.
            changes: The file's keys to set, or to remove with ``None``.

        Raises:
            ConfigurationError: No such model, or the result is not usable.
        """
        from .models import model_info

        self._check_open()
        try:
            index = self._file_index(which)
            entry = dict(self._agent.file_models()[index][1])
            for key, value in changes.items():
                if value is None:
                    entry.pop(key, None)
                else:
                    entry[key] = value
            if changes.get("chat") is True and "defer_loading" not in changes:
                entry.pop("defer_loading", None)
            return model_info(self._agent.update_configured_model(index, entry))
        except ValueError as error:
            raise ConfigurationError(str(error)) from error

    def remove_model(self, which: str | int) -> ModelInfo:
        """Remove one model from the file and this client; return the model in use afterwards.

        Args:
            which: The model's name, or its place in :meth:`model_entries` counted from zero.

        Raises:
            ConfigurationError: No such model, or it is the only one.
        """
        from .models import model_info

        self._check_open()
        try:
            now = self._agent.remove_configured_model(self._file_index(which))
        except ValueError as error:
            raise ConfigurationError(str(error)) from error
        return model_info(now, active=True)

    def _file_index(self, which: str | int) -> int:
        """Return the place in the file of a model named by its display name, its id, or its place."""
        from zettcode.config import model_index

        models = [model for model, _entry in self._agent.file_models()]
        if isinstance(which, int) and not isinstance(which, bool):
            if 0 <= which < len(models):
                return which
            raise ValueError(f"There is no model number {which}; the file lists {len(models)}")
        if not isinstance(which, str):
            raise ValueError(f"{which!r} is not a model name or a model number")
        index = model_index(models, which)
        if index is None:
            raise ValueError(f"No model called {which!r}; configured: {', '.join(m.shown_name for m in models)}")
        return index

    def use_compact_percent(self, percent: float) -> tuple[ModelInfo, str | None]:
        """Summarize the conversation at ``percent`` of the active model's window, from the next request on.

        This is the terminal's ``/context`` slider. The running session changes at once; the configuration file is
        rewritten too, so the point survives a restart. While a run is in progress the file is written now and the
        live policy changes when that run ends, so the current turn is never compacted at a threshold chosen under it.

        Args:
            percent: Share of the window, more than 0 and at most 100.

        Returns:
            The active model as it is now, and why the file was not written (``None`` when it was): the change then
            holds for this run only.

        Raises:
            ConfigurationError: The percentage is invalid, no model is selected, or the client was started with
                a ``compact_percent`` override.
        """
        self._check_open()
        busy = self._stream is not None or self._side_run is not None
        try:
            model, unwritten = self._agent.change_compact_percent(percent, apply=not busy)
        except ValueError as error:
            raise ConfigurationError(str(error)) from error
        if busy:
            for existing in list(self._pending_compact):
                if self._same_compact_model(existing, model):
                    del self._pending_compact[existing]
            self._pending_compact[model] = percent
            from .models import model_info

            return model_info(model, active=True), unwritten
        return self.model, unwritten

    @property
    def effort(self) -> str:
        """Return the reasoning level the next run uses."""
        return self._agent.effort

    @property
    def efforts(self) -> tuple[str, ...]:
        """Return the levels the active model accepts."""
        return self._agent.efforts

    def use_effort(self, name: str, *, remember: bool = True) -> str:
        """Choose how much reasoning later runs may spend, and remember it for this session.

        The level is written to the session, so opening it again reasons as much as it last did; a session set
        back to the level a run starts at follows the configuration again. ``remember=False`` applies the level to
        this client for now and leaves the session's own level alone, which is what ``effort=`` on the client
        itself does: a daemon started with ``--effort`` is a process told how hard to think, not a decision about
        the conversation.

        Raises:
            ConfigurationError: The level does not exist, the active model does not take it (the message lists the
                ones it does), or another process has the session open and the level is part of the session.
        """
        self._check_open()
        try:
            return self._agent.use_effort(name, remember=remember)
        except ValueError as error:
            raise ConfigurationError(str(error)) from error

    @property
    def permission(self) -> str:
        """Return how much of the shell may run without asking: ``deny``, ``ask``, ``safe`` or ``full``."""
        return str(self._agent.permission.value)

    @property
    def permissions(self) -> tuple[str, ...]:
        """Return the permission levels there are."""
        return self._agent.permissions

    def use_permission(self, name: str, *, remember: bool = True) -> str:
        """Choose how much of the shell may run without asking, from the next command on.

        ``safe`` runs every command in an operating-system sandbox that writes only the workspace and ``/tmp`` (where
        the machine has one); ``full`` runs them with the user's own access. ``auto``, the old name of ``full``, is
        still taken. The level is remembered by the session, so opening it again starts there; ``permission=`` on the
        client itself is for that client's runs and is not written down. ``remember=False`` applies the level to this
        client for now and leaves the session's remembered level alone, for a decision made for one run only (the
        terminal's "stop asking" in an approval).

        Raises:
            ConfigurationError: Not one of the levels.
            SessionLockedError: Another process has the session open; the level is part of the session.
        """
        self._check_open()
        if remember and self.session.locked:
            raise SessionLockedError("This session is open in another ZettCode process, so it is read-only here.")
        try:
            return str(self._agent.use_permission(name, remember=remember).value)
        except ValueError as error:
            raise ConfigurationError(str(error)) from error

    @property
    def harness(self) -> bool:
        """Return whether the just-in-time harness is on: the model may write small Python tools and run them."""
        return self._agent.harness

    def use_harness(self, on: bool) -> bool:
        """Turn the just-in-time harness on or off, from the next prompt on. It starts off."""
        self._check_open()
        return self._agent.use_harness(on)

    # -- what is loaded --
    def deliver(
        self,
        prompt: Prompt,
        *,
        mode: str = MODE_STEER,
        images: Sequence[Image] = (),
        mentions: bool = False,
        instructions: str | None = None,
        origin: str = "event",
    ) -> str:
        """Hand a message to this session from something that is not the reader.

        The same two ways a reader's message has: a steer goes into the request that is running, and a follow-up (or a
        message that arrives while nothing runs) becomes the next turn. What arrives from another session, a timer or a
        webhook all come through here, so a program that watches for events starts no turns of its own.

        Args:
            prompt: What to say, as a prompt is: text and pictures in order.
            mode: ``"steer"`` (the default) or ``"followup"``, as for a message between sessions.
            images: Pictures to send with the text.
            mentions: Resolve ``@`` references in the text, as a reader's draft does.
            instructions: Text appended after a follow-up turn, as for :meth:`prompt`.
            origin: Where the message came from, for the transcript and the stored message.

        Returns:
            ``"steered"``, ``"queued"`` or ``"started"``.

        Raises:
            ConfigurationError: No model is configured or chosen, or a picture is sent to a model that cannot see.
            ClientClosedError: The client was closed.
            ValueError: The message is empty, or ``mode`` is neither ``"steer"`` nor ``"followup"``.
        """
        from .session import _prompt_parts

        self._check_open()
        inbox = self._inbox()
        if inbox is None:
            raise ConfigurationError("This client has no inbox: the messaging plugin did not load")
        entry = self._agent.active_model
        if entry is None:
            raise ConfigurationError("No model is configured; add one with /config before delivering a message")
        registry = self._mention_registry() if mentions else None
        parts, hint = _prompt_parts(
            prompt, images, mentions=registry, multimodal=entry.multimodal, model_name=entry.shown_name
        )
        message = self._agent.turn(parts, hint=hint)
        return inbox.deliver(message, mode=mode, hint=instructions, origin=origin)

    def _inbox(self) -> Inbox | None:
        """Return the runtime's inbox, checked to be the contract the messaging plugin implements.

        ``find`` takes a concrete class, and the contract is an abstract base, so the lookup asks for ``object`` and
        the check here is what tells a wrong provider from an absent one.
        """
        from zettcode.engine.inbox import INBOX, Inbox

        found = self._agent.runtime.plugins.find(INBOX, object)
        return found if isinstance(found, Inbox) else None

    def _inbox_start(self) -> None:
        """Give the inbox this client's starter, so a waiting message becomes a turn the way a prompt does."""
        inbox = self._inbox()
        if inbox is not None:
            inbox.start_with(self._start_waiting)

    def _start_waiting(self, item: object) -> bool:
        """Start a turn from one message the inbox held, and say whether it is under way."""
        from zettcode.engine.inbox import Waiting
        from zettcode.messaging.relayed import Relayed

        if self._closed or not isinstance(item, Waiting):
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False  # no loop to run it on: the message waits for one
        text = item.message if isinstance(item.message, str) else item.message.text
        relayed = item.payload if isinstance(item.payload, Relayed) else None

        async def drive() -> None:
            """Run the waiting message as a turn, once this client lets go of the run it just finished.

            A message another session sent runs through :meth:`Session.relay`, which frames it with who sent it; one
            from anywhere else is an ordinary prompt. The inbox says the runtime has no request left at the moment the
            agent's stream ends, and this client clears the run it holds a moment later; waiting on the idle event
            wakes immediately on release without busy-polling.
            """
            deadline = loop.time() + _INBOX_IDLE_TIMEOUT
            while not self._closed:
                if self._stream is not None:
                    remaining = deadline - loop.time()
                    if remaining <= 0 or not await self._wait_until_free(remaining):
                        break
                    if self._closed:
                        return
                try:
                    if relayed is not None:
                        await self.session.relay(_incoming(relayed))
                    else:
                        await self.prompt(text, instructions=item.hint)
                    return
                except SessionBusyError:
                    remaining = deadline - loop.time()
                    if remaining <= 0 or self._stream is None or not await self._wait_until_free(remaining):
                        break
            if self._closed:
                return
            # It never became free: put the message back rather than lose it, so the next end of a request starts it.
            inbox = self.inbox
            deliver = getattr(inbox, "deliver", None)
            if deliver is not None:
                deliver(item.message, mode="followup", hint=item.hint, origin=item.origin, payload=relayed)

        task = loop.create_task(drive())
        self._delivering.add(task)
        task.add_done_callback(self._delivering.discard)
        return True

    @property
    def inbox(self) -> object | None:
        """Return the inbox a front end registers its starter with, or ``None`` when the messaging part did not load.

        The object is the engine's ``INBOX`` contract (``zettcode.engine.inbox.Inbox``); it is handed out untyped so
        the SDK's public surface never names an engine type. A front end that wants the methods annotated asks the
        plugin contract for the class, which is where a plugin gets it too.
        """
        return self._inbox()

    @property
    def usage(self) -> Usage:
        """Return what the current session has spent."""
        from .translation import usage_from

        return usage_from(self._agent.usage)

    @property
    def last_cache_hit_rate(self) -> float | None:
        """Return the latest main-conversation model call's cache-read share, or ``None`` if unknown."""
        return self._agent.runtime.usage.last_cache_hit_rate(self._agent.session_id)

    @property
    def session_cache(self) -> SessionCache | None:
        """Return the current session's indexed main-conversation cache accounting, when available."""
        try:
            return self._agent.runtime.persistence.session_cache(self._agent.session_id)
        except (OSError, ValueError):
            return None

    @property
    def branch_cache(self) -> BranchCache:
        """Return the cache counters for the same usage snapshot that feeds the status line."""
        return self._agent.usage.branch_cache

    @property
    def measured_context_tokens(self) -> int | None:
        """Return the last context count only if it describes the currently selected model and window."""
        runtime = self._agent.runtime
        return runtime.usage.measured_context_tokens(self._agent.session_id, runtime.active_model)

    @property
    def plugins(self) -> PluginReport:
        """Return the plugins that loaded, the ones the next start leaves out, and the ones that did not load."""
        bundle = self._agent.runtime.plugins
        return PluginReport(
            tuple(plugin.name for plugin in bundle.plugins),
            tuple(bundle.failures),
            plain_commands=cast("tuple[PlainCommand, ...]", tuple(bundle.plain_commands)),
            entries=tuple(_plugin_entry(entry) for entry in self._plugin_catalog()),
            triggers=tuple(
                TriggerInfo(status.name, status.scope.value, status.state.value, status.detail)
                for status in self._agent.runtime.trigger_statuses()
            ),
        )

    @property
    def services(self) -> tuple[str, ...]:
        """Return every service the runtime and the loaded plugins provide, by name, sorted."""
        self._check_open()
        return tuple(sorted(self._agent.runtime.plugins.services))

    def service(self, name: str, kind: type[_T]) -> _T:
        """Return the object provided under ``name``, as a plugin gets it from its context.

        The runtime provides the session state a plugin builds on, and a plugin provides what it creates; this is
        how a page plugin or a program using the SDK reaches either without importing the provider.

        Raises:
            LookupError: When no loaded plugin provides the name.
            TypeError: When the object there is not a ``kind``.
        """
        self._check_open()
        from zettcode.engine.plugins.services import require

        return require(self._agent.runtime.plugins.services, name, kind)

    def find(self, name: str, kind: type[_T]) -> _T | None:
        """Return the service called ``name`` as a ``kind``, or ``None`` when nothing provides it."""
        self._check_open()
        from zettcode.engine.plugins.services import lookup

        return lookup(self._agent.runtime.plugins.services, name, kind)

    def set_plugin_enabled(self, name: str, enabled: bool) -> PluginEntry:
        """Record whether the next start does the work of one plugin, and return it as the list now shows it.

        Nothing loads or unloads in this process: a switch is read once, when a program starts, which is why the entry
        says what the *next* start does. A compiled-in plugin is switched by a configuration key, an installed one by
        `[plugins] disable` in the configuration; which key is written is the plugin's own business.

        Args:
            name: The plugin's origin — the distribution's entry-point name, or a compiled-in plugin's own name.
            enabled: True to let it work next time, False to leave it out.

        Returns:
            The plugin's entry, with the switch applied.

        Raises:
            ValueError: When the name is not one this installation has, is compiled into the program with no setting,
                is switched off in the configuration file, or the file cannot be written.
        """
        from zettcode.engine.plugins import applied, set_enabled
        from zettcode.engine.plugins.switches import applied_installed

        runtime = self._agent.runtime
        result = set_enabled(self.config, name, enabled=enabled, bundle=runtime.plugins)
        if result is not None:
            runtime.config = applied(runtime.config, result, enabled)
            if enabled:
                # Turning a setting plugin on also clears a `[plugins] disable` line that held it.
                runtime.config = applied_installed(runtime.config, {name: True})
        else:
            runtime.config = applied_installed(
                runtime.config, {name: enabled}, by_default=set(runtime.plugins.default_off) & {name}
            )
        found = next(
            (entry for entry in self._plugin_catalog() if name in (entry.origin, entry.name)),
            None,
        )
        if found is None:  # pragma: no cover - set_enabled refuses a name it cannot find
            raise ValueError(f"No plugin is called {name!r}")
        return _plugin_entry(found)

    def _plugin_catalog(self) -> tuple[Any, ...]:
        """Return every plugin this client knows, as the engine works it out."""
        from zettcode.engine.plugins import catalog

        return catalog(self.config, self._agent.runtime.plugins)

    @property
    def bot_roles(self) -> tuple[BotRole, ...]:
        """Return the Bot role templates registered by loaded plugins, in load order."""
        self._check_open()
        return self._agent.runtime.plugins.bot_roles

    def mentions(self, query: str = "", *, limit: int = 50) -> tuple[MentionInfo, ...]:
        """Return the ``@`` resources whose name matches ``query``, for a completion menu.

        The same resources a prompt resolves: the workspace's files, the skills on the search paths, and whatever a
        plugin offers. The query is what follows the ``@`` (``"cli"`` for ``@cli``); an empty one lists what the
        providers consider likeliest. The result is capped, because a menu shows a screenful and a large workspace
        has more files than one.

        Args:
            query: What was typed after the ``@``, without it.
            limit: Most entries to return; a positive integer.

        Raises:
            ValueError: ``limit`` is not positive.
        """
        self._check_open()
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        registry = self._mention_registry()
        return tuple(
            MentionInfo(mention.token, mention.kind, mention.name, mention.description)
            for mention in registry.candidates(query)[:limit]
        )

    def _mention_registry(self) -> MentionRegistry:
        """Return the ``@`` providers: the other sessions first, then what the plugins offer.

        The order is the terminal's, and it decides more than a menu: a draft that names a session means that
        session even when a file happens to have the same name.
        """
        from zettcode.mentions import MentionRegistry, SessionMentions

        providers = self._agent.plugin_mentions
        messenger = self._link
        if messenger is not None:
            providers = (SessionMentions(messenger.peers), *providers)
        return MentionRegistry(providers)

    # -- what the workspace spent, and what a session holds --
    def _ledger(self) -> Any:
        """Return the reader of this workspace's ledger, made once."""
        if self._ledger_reader is None:
            from zettcode.engine.storage.ledger import LedgerReader

            self._ledger_reader = LedgerReader(self.config.store, self.config.workspace)
            if self._global_ledger_reader is not None:
                self._global_ledger_reader.share(self._ledger_reader)
        return self._ledger_reader

    async def usage_ledger(self) -> WorkspaceUsage:
        """Return what every stored session of this workspace has spent, as the ``/usage`` page shows it.

        The numbers are read back from the stored conversations, so they cover the whole workspace and not only
        this conversation, and they agree with the files rather than with what this process remembers. The read runs
        off the event loop and reads only what changed since the last call on this client.
        """
        from .translation import ledger_from

        self._check_open()
        return ledger_from(await asyncio.to_thread(self._ledger().read))

    async def global_usage(self) -> GlobalUsage:
        """Return what every owned workspace under this client's store root has spent, as ``/usage all`` shows it.

        The read runs off the event loop and re-reads only workspaces whose session files changed since the last look.
        """
        from .translation import global_ledger_from

        self._check_open()
        if self._global_ledger_reader is None:
            from zettcode.engine.storage.ledger import GlobalLedgerReader

            shared = (self._ledger_reader,) if self._ledger_reader is not None else ()
            self._global_ledger_reader = GlobalLedgerReader(self.config.store, readers=shared)
        return global_ledger_from(await asyncio.to_thread(self._global_ledger_reader.read))

    async def session_stats(self, session_ids: Sequence[str] | None = None) -> tuple[SessionStatsInfo, ...]:
        """Return the stored totals of some sessions: entries, replies, tokens and the cached share.

        This is what the ``/resume`` panel's columns are made of, and it reads a session's file only when that file
        has changed since it was summarized. The current session is read when no ids are given.
        """
        from .translation import stats_from

        self._check_open()
        wanted = list(session_ids) if session_ids is not None else [self.session.id]
        if not wanted:
            return ()
        found = await asyncio.to_thread(self._ledger().stats, wanted)
        return tuple(stats_from(found[session_id]) for session_id in wanted if session_id in found)

    # -- self-compaction --
    @property
    def self_compaction(self) -> bool:
        """Return whether the model may compact this session's context itself."""
        return self._agent.runtime.self_compacting(self.session.id)

    @property
    def self_compaction_choice(self) -> bool | None:
        """Return this session's own choice (``None`` when it follows the configuration's default)."""
        return self._agent.runtime.self_compaction_choice(self.session.id)

    def use_self_compaction(self, choice: bool | None) -> bool:
        """Let the model compact this session itself (``True``), stop it (``False``), or follow the default (``None``).

        The choice is stored in the session, so it is there when the session is reopened, and it applies to the next
        request (the tool is offered when one starts).

        Raises:
            SessionLockedError: Another process has the session open; the choice is part of the session.
            OSError: The choice could not be written; the one in force is unchanged.
        """
        self._check_open()
        if self.session.locked:
            raise SessionLockedError("This session is open in another ZettCode process, so it is read-only here.")
        self._agent.runtime.choose_self_compaction(self.session.id, choice)
        return self.self_compaction

    @property
    def self_compaction_default(self) -> bool:
        """Return what a session that has made no choice does: ``[compaction] self`` in the configuration."""
        return self._agent.self_compaction_default

    def use_self_compaction_default(self, enabled: bool) -> Path:
        """Write the default every session without a choice follows into the configuration file, and apply it now.

        The file is written first and the running configuration changed second, so a failed write leaves both as
        they were. A file that does not exist is not created.

        Returns:
            The file written.

        Raises:
            ConfigurationError: There is no configuration file, or it cannot be read, edited safely or written.
        """
        self._check_open()
        try:
            return self._agent.remember_self_compaction(enabled)
        except ValueError as error:
            raise ConfigurationError(str(error)) from error

    async def check_models(self, *, timeout: float = 30.0) -> tuple[ModelCheck, ...]:
        """Ask every available model one short question, as ``zettcode doctor`` does, and report which answer.

        The file's models and the ones plugins offer are both asked. The questions go to the provider adapters
        directly: no session is written, no tool is offered, and no extension runs, so what is measured is the entry
        and the endpoint. They are asked at once, and a model that does not answer within ``timeout`` seconds is
        reported as not answering rather than raised.
        """
        from zettcode.doctor import diagnose

        from .translation import checks_from

        self._check_open()
        return checks_from(await diagnose(self._agent.models, timeout=timeout))

    # -- running, on the current session --
    def prompt(
        self,
        prompt: Prompt,
        *,
        images: Sequence[Image] = (),
        mentions: bool = False,
        instructions: str | None = None,
        on_approval: ApprovalHandler | None = None,
        on_question: QuestionHandler | None = None,
        on_event: Callable[[AnyEvent], object] | None = None,
        timeout: float | None = None,
        raw: bool = False,
        keep_events: bool = False,
        defer_answers: bool = False,
        cache: CacheMode | None = None,
        relay: IncomingMessage | None = None,
    ) -> RunStream:
        """Send a prompt on the current session. Await the call for the result, or iterate it for the events.

        ::

            result = await client.prompt("explain this module")
            async with client.prompt("explain this module") as run:
                async for event in run:
                    ...

        Takes the arguments, and raises the errors, of :meth:`Session.prompt`.
        """
        return self.session.prompt(
            prompt,
            images=images,
            mentions=mentions,
            instructions=instructions,
            on_approval=on_approval,
            on_question=on_question,
            on_event=on_event,
            timeout=timeout,
            raw=raw,
            keep_events=keep_events,
            defer_answers=defer_answers,
            cache=cache,
            relay=relay,
        )

    #: The same method as :meth:`prompt`, for code that says "stream" when it means to iterate.
    stream = prompt

    async def run(
        self,
        prompt: Prompt,
        *,
        images: Sequence[Image] = (),
        mentions: bool = False,
        instructions: str | None = None,
        on_approval: ApprovalHandler | None = None,
        on_question: QuestionHandler | None = None,
        on_event: Callable[[AnyEvent], object] | None = None,
        timeout: float | None = None,
        keep_events: bool = False,
        cache: CacheMode | None = None,
    ) -> RunResult:
        """Send a prompt and wait for the result; ``await client.prompt(...)`` spelled as a call."""
        return await self.prompt(
            prompt,
            images=images,
            mentions=mentions,
            instructions=instructions,
            on_approval=on_approval,
            on_question=on_question,
            on_event=on_event,
            timeout=timeout,
            keep_events=keep_events,
            cache=cache,
        )

    def __repr__(self) -> str:
        state = "closed" if self._closed else f"session={self._agent.session_id!r}"
        return f"Client({str(self.workspace)!r}, {state})"


class Sessions:
    """The conversations stored for the client's workspace."""

    def __init__(self, client: Client) -> None:
        self._client = client
        #: A store per other workspace, kept so a conversation read again is parsed only when its file changed.
        self._stores: dict[Path, Any] = {}
        self._branch_cache_reader: BranchCacheReader | None = None

    async def saved_branch_cache(
        self, history: Sequence[str], daemons: Sequence[tuple[str, str]]
    ) -> tuple[dict[str, BranchCache], dict[tuple[str, str], BranchCache]]:
        """Read a bounded batch of selected-branch counters without updating the native store.

        History IDs are local to this client. Daemon keys are exact (workspace, ID) pairs from the local registry.
        Returned data describes the saved conversation, not a daemon's process. Do not pass broker peer identities.
        """
        from .branch_cache import BranchCacheReader

        self._client._check_open()
        own = self._client._agent.runtime.persistence
        if self._branch_cache_reader is None:
            self._branch_cache_reader = BranchCacheReader()
        return await asyncio.to_thread(self._branch_cache_reader.read, own.root, own.workspace, history, daemons)

    def _store(self, workspace: str | Path | None) -> Any:
        """Return the store of a workspace: this client's own, or one opened to read another project's sessions."""
        own = self._client._agent.runtime.persistence
        if workspace is None or not str(workspace).strip():
            return own
        target = Path(workspace).expanduser().resolve()
        if target == own.workspace:
            return own
        store = self._stores.get(target)
        if store is None:
            from zettcode.engine.storage.store import SessionStore

            store = self._stores[target] = SessionStore(own.root, target)
        return store

    async def saved_usage(self, targets: Sequence[tuple[str, str]]) -> dict[tuple[str, str], SavedSessionUsage]:
        """Read existing native usage by (absolute workspace, full session UUID) in this client's store.

        Missing or untrusted entries are omitted. Only exact paths are probed, on a worker thread; this never
        opens a session store for another workspace, reads the conversation body, or repairs the index.
        """
        from .saved_usage import read_saved_usage

        self._client._check_open()
        root = self._client._agent.runtime.persistence.root
        return await asyncio.to_thread(read_saved_usage, root, tuple(targets))

    async def context_of(self, session_id: str) -> ContextReport | None:
        """Return what a stored session's next request would carry, without opening it.

        The report is measured from the conversation file directly, so ``session_id`` is never made current,
        its lock is not taken, and no session is opened, installed or spawned. ``None`` is returned for a
        blank id, a session the store cannot measure, or an uncertain read; the caller then opens the
        session and reports its live request instead.

        Raises:
            ClientClosedError: The client was closed.
        """
        self._client._check_open()
        if not isinstance(session_id, str) or not session_id.strip():
            return None
        agent = getattr(self._client, "_agent", None)
        stored = getattr(agent, "stored_context_report", None)
        if not callable(stored):
            return None
        from .translation import context_report_from

        try:
            report = await stored(session_id.strip())
        except Exception:  # noqa: BLE001 - the stored fast path is optional; the caller falls back to opening
            return None
        return context_report_from(report)

    async def history_of(
        self, session_id: str, *, workspace: str | Path | None = None, full: bool = True
    ) -> list[Message]:
        """Return the messages of any stored session by its id, without making it current or taking its lock.

        Args:
            session_id: The session to read.
            workspace: The project the session belongs to; ``None`` is this client's own. Sessions are stored per
                project, so a session of another directory is found only when its directory is named.
            full: The whole conversation, compacted messages included, rather than what the model is working with.

        Raises:
            SessionNotFoundError: No such session, or it has no messages yet, or its file cannot be read.
            ClientClosedError: The client was closed.
        """
        self._client._check_open()
        store = self._store(workspace)
        try:
            stored = await asyncio.to_thread(store.read, session_id)
        except (ValueError, OSError) as error:
            raise SessionNotFoundError(f"Cannot read session {session_id}: {error}") from error
        if stored.header is None:
            raise SessionNotFoundError(f"Session {session_id} has no messages yet")
        return messages_of(stored, full=full)

    async def read_history(self, source: HistorySource, *, before: int | None = None) -> HistoryRead:
        """Read local history by workspace, session ID and harness, without opening the conversation.

        Native history is a snapshot of the active branch, including compacted messages. External history is a page
        of chronological journal events. To read older events, pass the page's ``older`` cursor as ``before`` with
        the same source. Native snapshots do not accept a cursor. A missing history raises SessionNotFoundError;
        a different harness never falls back to the native store. An omitted or blank workspace uses the client's
        workspace. An omitted or empty harness ID selects the native store.
        """
        self._client._check_open()
        workspace = source.workspace if source.workspace is not None else self._client.workspace
        if source.harness == HARNESS_ZETTCODE:
            from .history import NativeHistory

            if before is not None:
                raise ValueError("native history does not accept a page cursor")
            messages = await self.history_of(source.session_id, workspace=workspace)
            return NativeHistory(tuple(messages))

        from .daemons import daemon_history_page

        return await daemon_history_page(workspace, source.session_id, source.harness, before=before)

    def stamp(self, session_id: str, *, workspace: str | Path | None = None) -> tuple[int, int] | None:
        """Return a value that changes whenever a stored session's file does, or ``None`` when it has none.

        It costs one ``stat``, so a front end can ask for it often and read the conversation only when it moved.
        """
        try:
            seen = self._store(workspace).session_path(session_id).stat()
        except (OSError, ValueError):
            return None
        return (seen.st_mtime_ns, seen.st_size)

    def open_elsewhere(self, session_id: str, *, workspace: str | Path | None = None) -> bool:
        """Return whether some process has a stored session open, which is what holds its lock.

        A snapshot: the lock is taken for an instant to find out, and a process that opens the session in that instant
        may be told to try again (a terminal keeps trying). ``False`` for a session that has no folder yet.
        """
        from zettcode.engine.storage.locks import LOCK_FILE
        from zettcode.filelock import is_held

        try:
            path = self._store(workspace).session_dir(session_id) / LOCK_FILE
        except ValueError:
            return False
        return path.exists() and is_held(path)

    async def list(self, *, limit: int = 20, repair: bool = True) -> list[SessionInfo]:
        """Return the stored sessions, most recently active first.

        With ``repair=False``, read existing metadata or a bounded legacy header without writing metadata.

        Raises:
            ValueError: ``limit`` is not a positive number.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        self._client._check_open()
        from zettcode.engine.storage.metadata import SessionListing

        stored = await self._client._agent.list_sessions(limit=limit, repair=repair)
        return SessionListing(
            (
                SessionInfo(
                    item.session_id,
                    item.title,
                    item.created_at,
                    item.updated_at,
                    item.model,
                    item.context_tokens,
                    item.context_window,
                    item.cache_hit_rate,
                    item.session_cache,
                    item.mode,
                    item.bot_id,
                )
                for item in stored
            ),
            legacy_limited=isinstance(stored, SessionListing) and stored.legacy_limited,
        )

    def new(self, *, mode: str = MODE_GENERAL, bot_id: str | None = None) -> Session:
        """Start an empty conversation and make it current.

        Args:
            mode: Operating mode for the new session (``"general"`` by default, ``"bot"`` for Bot sessions).
            bot_id: Optional owning Bot identity when ``mode == "bot"``.

        Raises:
            SessionBusyError: A run is in progress.
            ValueError: ``mode`` or ``bot_id`` is invalid.
        """
        client = self._client
        client._check_open()
        client._check_free()
        session_id = client._agent.new_session(mode=mode, bot_id=bot_id)
        client._fresh.add(session_id)
        client._describe_switch()
        return client._handle(session_id)

    async def delete(
        self,
        session_id: str,
        *,
        workspace: str | Path | None = None,
        expected_bot_id: str | None = None,
    ) -> None:
        """Permanently delete a stored native session from disk.

        If ``session_id`` is this client's currently active session, the client first switches to a fresh empty
        session (releasing its lock) before deleting the old session directory.

        Args:
            session_id: The session to delete.
            workspace: The project the session belongs to; ``None`` uses this client's own workspace.
            expected_bot_id: When set, atomically verifies under the session lifecycle lock that the stored
                session is ``mode="bot"`` owned by ``expected_bot_id`` before removing it.

        Raises:
            SessionNotFoundError: No such stored session exists (or ``session_id`` is invalid).
            SessionBusyError: Deleting the currently active session while a run is in progress.
            SessionLockedError: Another process holds the session open.
            ConfigurationError: ``expected_bot_id`` did not match the stored session's mode/owner.
            ClientClosedError: The client was closed.
        """
        from zettcode.engine.storage.locks import LOCK_FILE, SessionLocked
        from zettcode.session_mode import MODE_BOT, normalize_bot_id

        client = self._client
        client._check_open()
        if not isinstance(session_id, str) or not session_id.strip():
            raise SessionNotFoundError("A session id is required")
        target = session_id.strip()
        norm_expected_bot = normalize_bot_id(expected_bot_id) if expected_bot_id else None
        persistence = client._agent.runtime.persistence
        session_dir_fn = getattr(persistence, "session_dir", None)
        if session_dir_fn is None:
            raise SessionNotFoundError(f"Unknown session: {target}")
        own = persistence.workspace
        target_ws = Path(workspace).expanduser().resolve() if workspace is not None and str(workspace).strip() else own
        is_own = target_ws == own

        def _make_ownership_verifier(store_obj: Any) -> Callable[[], None] | None:
            if norm_expected_bot is None:
                return None

            def _verify() -> None:
                mode_fn = getattr(store_obj, "session_mode", None)
                bot_fn = getattr(store_obj, "session_bot_id", None)
                mode = mode_fn(target) if callable(mode_fn) else None
                owner = normalize_bot_id(bot_fn(target)) if callable(bot_fn) else None
                if mode != MODE_BOT or owner != norm_expected_bot:
                    raise ConfigurationError(
                        f"Refusing to delete session {target!r}: expected bot {norm_expected_bot!r}, "
                        f"found mode={mode!r}, bot_id={owner!r}"
                    )

            return _verify

        if is_own and target == client.session.id:
            client._check_free()
            try:
                folder = session_dir_fn(target)
            except ValueError as error:
                raise SessionNotFoundError(str(error)) from error
            if folder.is_symlink():
                raise SessionNotFoundError(f"Refusing to delete symlinked session directory: {target!r}")
            # Verify the active session has persisted files beyond a bare lock before switching away.
            has_data = folder.is_dir() and any(entry.name != LOCK_FILE for entry in folder.iterdir())
            if not has_data:
                raise SessionNotFoundError(f"Unknown session: {target}")
            verifier = _make_ownership_verifier(persistence)
            if verifier is not None:
                verifier()
            previous_id = target
            self.new()
            switch_epoch = client._session_epoch
            delete_task = asyncio.create_task(
                asyncio.to_thread(client._agent.delete_session, previous_id, verify=verifier)
            )
            try:
                deleted = await asyncio.shield(delete_task)
            except asyncio.CancelledError:
                # Let the in-flight disk delete settle in the background and clean up caches without leaving stale state.
                def _reconcile_cancelled(done: asyncio.Task[bool]) -> None:
                    with contextlib.suppress(Exception):
                        if not done.cancelled() and done.exception() is None:
                            client._fresh.discard(previous_id)
                            client._handles.pop(previous_id, None)

                delete_task.add_done_callback(_reconcile_cancelled)
                raise
            except SessionLocked as error:
                if client._session_epoch == switch_epoch and not client.busy:
                    with contextlib.suppress(Exception):
                        client._agent.use_session(previous_id)
                        client._describe_switch()
                raise SessionLockedError(str(error)) from error
            except ConfigurationError:
                if client._session_epoch == switch_epoch and not client.busy:
                    with contextlib.suppress(Exception):
                        client._agent.use_session(previous_id)
                        client._describe_switch()
                raise
            except (ValueError, OSError) as error:
                if client._session_epoch == switch_epoch and not client.busy:
                    with contextlib.suppress(Exception):
                        client._agent.use_session(previous_id)
                        client._describe_switch()
                if isinstance(error, ValueError):
                    raise SessionNotFoundError(str(error)) from error
                raise
            if not deleted:
                client._fresh.discard(previous_id)
                client._handles.pop(previous_id, None)
                raise SessionNotFoundError(f"Unknown session: {previous_id}")
            client._fresh.discard(previous_id)
            client._handles.pop(previous_id, None)
            return
        if is_own:
            verifier = _make_ownership_verifier(persistence)
            try:
                deleted = await asyncio.to_thread(client._agent.delete_session, target, verify=verifier)
            except SessionLocked as error:
                raise SessionLockedError(str(error)) from error
            except ConfigurationError:
                raise
            except ValueError as error:
                raise SessionNotFoundError(str(error)) from error
            if not deleted:
                client._fresh.discard(target)
                client._handles.pop(target, None)
                raise SessionNotFoundError(f"Unknown session: {target}")
            client._fresh.discard(target)
            client._handles.pop(target, None)
            return

        store = self._store(target_ws)
        verifier = _make_ownership_verifier(store)

        def _delete_other() -> bool:
            return store.delete_session(target, verify=verifier)

        try:
            deleted = await asyncio.to_thread(_delete_other)
        except SessionLocked as error:
            raise SessionLockedError(str(error)) from error
        except ConfigurationError:
            raise
        except ValueError as error:
            raise SessionNotFoundError(str(error)) from error
        if not deleted:
            raise SessionNotFoundError(f"Unknown session: {target}")

    async def open(self, session_id: str) -> Session:
        """Continue a stored conversation and make it current.

        The session continues on the model it last used, when the configuration still has that model.

        Raises:
            SessionNotFoundError: No such session, or its file cannot be read (an id that would leave the store
                is also reported this way).
            SessionBusyError: A run is in progress.
        """
        client = self._client
        client._check_open()
        if not isinstance(session_id, str) or not session_id.strip():
            raise SessionNotFoundError("A session id is required")
        client._check_free()
        await client._switch_to(session_id.strip())
        return client._handle(session_id.strip())

    async def read(self, session_id: str) -> StoredSession:
        """Read a stored conversation without making it current: the expensive half of :meth:`open`.

        Parsing the file is most of what opening a long conversation costs, and it touches nothing the client is
        using, so it is safe to run while a run is going or on a worker thread of your own. The result is a value:
        draw it, measure it, or hand it to :meth:`install` on the loop that owns the client.

        Raises:
            SessionNotFoundError: No such session, or its file cannot be read.
            ClientClosedError: The client was closed.
        """
        self._client._check_open()
        return await asyncio.to_thread(self.read_blocking, session_id)

    def read_blocking(self, session_id: str) -> StoredSession:
        """Read a stored conversation on the calling thread: :meth:`read` for code that is already on a worker.

        A front end that prepares what it will draw on a thread of its own (or before it has an event loop at all)
        reads here, so one thread does the read and the preparation. Do not call it on the loop.

        Raises:
            SessionNotFoundError: No such session, or its file cannot be read.
            ClientClosedError: The client was closed.
        """
        self._client._check_open()
        if not isinstance(session_id, str) or not session_id.strip():
            raise SessionNotFoundError("A session id is required")
        wanted = session_id.strip()
        try:
            stored = self._client._agent.load_session(wanted)
        except (ValueError, OSError) as error:
            raise SessionNotFoundError(f"Cannot open session {wanted!r}: {error}") from error
        return self._stored(stored)

    def install(self, stored: StoredSession) -> Session:
        """Make a conversation that :meth:`read` returned the current one: the cheap half of :meth:`open`.

        Everything it does is assignment (the session, its totals, the model it last used), so it can run where the rest
        of a front end does, between two frames.

        Raises:
            SessionBusyError: A run is in progress.
            ClientClosedError: The client was closed.
        """
        client = self._client
        client._check_open()
        client._check_free()
        client._agent.install_session(stored._engine)
        client._describe_switch()
        return client._handle(stored.id)

    def _stored(self, stored: Any) -> StoredSession:
        """Return the SDK's value for what the engine read."""
        from .translation import usage_from

        return StoredSession(
            id=stored.session_id,
            title=stored.title,
            model=stored.model,
            usage=usage_from(stored.usage),
            records=stored.session,
            _engine=stored,
            effort=stored.effort,
            mode=stored.mode,
            bot_id=stored.bot_id,
        )

    async def latest(self) -> Session | None:
        """Continue the most recently active session, or return ``None`` when the workspace has none."""
        found = await self.list(limit=1)
        return await self.open(found[0].id) if found else None


async def prompt(
    text: Prompt,
    /,
    *,
    workspace: str | Path | None = None,
    config: ZettCodeConfig | None = None,
    config_path: str | Path | None = None,
    models: Sequence[ModelConfig | Mapping[str, object]] | None = None,
    model: str | None = None,
    effort: str | None = None,
    permission: str | None = None,
    resume: str | None = None,
    images: Sequence[Image] = (),
    mentions: bool = False,
    instructions: str | None = None,
    on_approval: ApprovalHandler | None = None,
    on_question: QuestionHandler | None = None,
    on_event: Callable[[AnyEvent], object] | None = None,
    timeout: float | None = None,
    cache: CacheMode | None = None,
    **settings: Any,
) -> RunResult:
    """Send one prompt and close everything again: a client, a run, the result.

    Takes the arguments of :class:`Client` and of :meth:`Session.run`. For more than one prompt, keep a
    :class:`Client` open instead, so the conversation carries on.

    The configuration settings are the ones :class:`Client` names, passed straight through; they are typed there,
    not here, because this form takes a prompt and a run's options beside them and one more list would bury it.
    """
    async with Client(
        workspace,
        config=config,
        config_path=config_path,
        models=models,
        model=model,
        effort=effort,
        permission=permission,
        resume=resume,
        **settings,
    ) as client:
        return await client.run(
            text,
            images=images,
            mentions=mentions,
            instructions=instructions,
            on_approval=on_approval,
            on_question=on_question,
            on_event=on_event,
            timeout=timeout,
            cache=cache,
        )


def prompt_sync(text: Prompt, /, **options: object) -> RunResult:
    """Send one prompt from code that is not async; the blocking form of :func:`prompt`.

    Raises:
        RuntimeError: Called from inside a running event loop, where blocking would stall it; ``await prompt(...)``.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(prompt(text, **options))  # type: ignore[arg-type]
    raise RuntimeError("prompt_sync() cannot be called from a running event loop; use `await zettcode.sdk.prompt(...)`")
