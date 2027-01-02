"""Application runtime that composes AgentClient with coding extensions.

The runtime is built in two steps. :meth:`ZettCodeEngine.preview` assembles
everything that needs no provider — settings, the session store, this
application's own extensions — so the shell can paint its first frame;
:meth:`ZettCodeEngine.start` imports the provider SDK, builds the client, and
is what a turn or a command awaits before it reaches the model. That split is
worth a few hundred milliseconds of startup, and the modules that cost them
stay out of the import graph until they are needed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import sys
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeAlias
from urllib.parse import urlparse

from zett_agent.agent import AgentRunConfig
from zett_agent.client import AgentClient
from zett_agent.dispatcher import AgentEventDispatcher
from zett_agent.ids import new_uuid7
from zett_agent.model import ReasoningEffort

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zett_agent.extensions.shell_approval import ShellApprovalExtension
    from zett_agent.extensions.todo import TodoWriteExtension

from zettcode.config import (
    DEFAULT_ANTHROPIC_BASE_URL,
    KEYLESS_TOKEN,
    NO_MODEL_CHOSEN,
    NO_MODEL_REFUSAL,
    OPENAI_HOST,
    ModelConfig,
    ZettCodeConfig,
    model_index,
)
from zettcode.engine.extensions.context import ContextReport
from zettcode.engine.plugins import AgentBuild, Plugins, TriggerHost, TriggerStatus, load_plugins
from zettcode.engine.plugins.llm import ModelAccess
from zettcode.engine.plugins.services import (
    APPROVAL,
    COMPACTION,
    COMPACTION_COUNTER,
    CONTEXT,
    HARNESS,
    LLM,
    MODELS,
    PERSISTENCE,
    PLUGIN_CLI,
    POLICY,
    SELECTED_MODEL,
    SESSION_STORE,
    SIDES,
    TODOS,
    USAGE,
    USAGE_LEDGER,
)
from zettcode.engine.service_contracts import (
    CONTEXT_PAGE,
    CONTEXT_REPORT,
    ContextPageService,
    ContextPageSnapshot,
    ContextPageWriter,
    ContextReportService,
)
from zettcode.session_mode import (
    BOT_ID_KEY,
    MODE_GENERAL,
    SESSION_MODE_KEY,
    normalize_bot_id,
    normalize_session_mode,
)
from zettcode.version import __version__

from .delivery import DELIVERY
from .delivery_runtime import RuntimeDelivery
from .dialogue.side import SideQuestions
from .extensions.compaction import COUNTER_WAIT, CompactionCounter, OnDemandCompaction
from .extensions.context import ContextExtension, Tokenizer
from .extensions.harness_switch import HarnessSwitch
from .extensions.usage import UsageExtension
from .permission import Permission, ShellPolicy, parse_permission
from .permission.sandbox import ShellSandbox
from .pipeline import DaemonCall, ImportPipeline
from .provided import entries, merged
from .session_metadata import SessionMetadataBag
from .storage import NoLocks, SessionGuard, SessionLocked, SessionLocks, SessionStore

if TYPE_CHECKING:  # pragma: no cover - annotations only; the imports are the cost
    from zett_agent.providers.anthropic import AnthropicProvider
    from zett_agent.providers.openai import OpenAIProvider

    #: The adapters this runtime may own. Each is an ``AgentModel``; naming both
    #: is what also says they can be closed, which the runtime does at shutdown.
    Adapter: TypeAlias = OpenAIProvider | AnthropicProvider

#: Loads the plugins for a runtime from the configuration and what the runtime hands them by name.
PluginLoader: TypeAlias = Callable[[ZettCodeConfig, Mapping[str, object]], Plugins]


#: Modules imported ahead of the code that needs them, in this order. The model
#: SDKs are the cost — hundreds of milliseconds each, even with their bytecode
#: cached — and the zett-agent module is what :meth:`ZettCodeEngine._build`
#: would otherwise import on the event loop. A name added here moves its import
#: off the first turn and onto the pipeline's thread.
WARM_MODULES = ("zett_agent.client", "zettcode.engine.extensions.files")

#: What each model SDK needs imported before its first request, in order. ``openai`` alone is not
#: enough: its resource tree (``openai.resources``) is imported the first time a client touches
#: one, and that is five hundred modules — 430 ms measured — on whichever thread made the first
#: request, which is the event loop. ``anthropic`` has no such tree to speak of (15 ms).
OPENAI_WARM_MODULES = ("openai", "openai.resources")
ANTHROPIC_WARM_MODULES = ("anthropic",)

#: Namespace and keys inside :class:`SessionMetadataBag` for the engine's own lazily cached session settings.
_CORE_META_NS = "core"
_META_SELF_COMPACT = "self_compaction"
_META_PERMISSION = "permission"
_META_EFFORT = "effort"
_META_MODE = "mode"
_META_BOT_ID = "bot_id"


def _load_engine_plugins(config: ZettCodeConfig, shared: Mapping[str, object]) -> Plugins:
    """Load every installed plugin, and honour the switches that turn them off.

    The engine ships no plugin of its own: composing the agent (the tools, the store, the permission, the compaction,
    the MCP client) is done by plugins that distributions publish, found through their entry points like any other.
    A front end that has a screen, or that requires some of them by name, passes its own loader here.
    """
    return load_plugins(config, shared=shared)


DEFAULT_SYSTEM_PROMPT = """You are ZettCode, a focused coding agent working with the user in one local workspace.

Inspect relevant files before editing. Make focused changes, preserve unrelated work,
and run checks proportional to risk. Explain blockers concretely. Do not perform
destructive actions unless the user explicitly requests them.

Changing files: use the file tools, and only them. To edit a file that exists, call
edit directly: read the lines first, copy old_string exactly, and make one change a
call — call edit again for the next one. A read prefixes each line with its number and a
tab; the prefix is not in the file, so leave it out of old_string and write_file content.
Use write_file for a new file or a deliberate whole-file rewrite.
Never change a file's contents through the shell: no sed, awk, perl -i,
python -c, a script you write to do the editing, cat or echo with a redirection, a heredoc,
or tee. There is no delete tool: remove a file with rm in the shell, like any command.
The shell is for running things (tests, builds, git, searches, removing files), not for editing; the
file tools show the user exactly what changed and the shell commands do not. If
edit fails, read the file again and retry it with corrected old_string; do not fall
back to a shell command.

Reading files: call read tool, and do not shell out to cat, sed, head, tail, nl, awk or
python -c to look at a file. read takes file_path, offset and limit (2,000
lines a call and never more, or 50 KB, whichever comes first; pass a smaller
limit to read less), so a long file is read in the parts you need rather than
whole; the reply says where to continue when more remains. Those shell tools are for what read
cannot do — a binary, a file past its limits, a transformation no line range
expresses — and only then; say what read could not do. grep and glob are for finding
what to read — the matching lines — not for printing a file. A bash call starts in
the workspace and every call is a new shell, so give it work_dir instead of cd'ing.

Runtime environment:
- Workspace: {workspace}
- Today: {day}
- Operating system: {os}
- Architecture: {arch}
- Python: {python}
- Executable: {python_executable}
- Shell: {shell}

Treat the workspace as the current working directory. Prefer relative paths in tool
calls. Verify mutable facts with tools instead of assuming this startup snapshot is current."""

# Only bare placeholders and doubled braces have meaning. Code and unknown names stay as written.
_PROMPT_TOKEN = re.compile(r"\{\{|\}\}|\{([a-zA-Z_][a-zA-Z_0-9]*)\}")


def build_system_prompt(
    config: ZettCodeConfig,
    *,
    model: ModelConfig | None = None,
    now: datetime | None = None,
    role: str | None = None,
) -> str:
    """Render the selected model's template or the built-in prompt, then append the literal run role.

    The local date is the only time-derived value so the provider's cache prefix does not change within a day.
    ``now`` lets tests supply that date. ``role`` is the optional SDK or daemon role, not a template.
    """
    moment = now or datetime.now().astimezone()
    template = model.system_prompt if model is not None else None
    python_version = platform.python_version()
    values = {
        "workspace": str(config.workspace),
        "day": moment.date().isoformat(),
        "os": platform.platform(),
        "arch": platform.machine() or "unknown",
        "python": f"{platform.python_implementation()} {python_version}",
        "python_version": python_version,
        "python_executable": sys.executable,
        "shell": os.getenv("SHELL", "unknown"),
        "version": __version__,
        "model": model.model if model is not None else "unknown",
    }

    def expand(match: re.Match[str]) -> str:
        token = match[0]
        if len(token) == 2:
            return token[0]
        return values.get(match[1], token)

    prompt = _PROMPT_TOKEN.sub(expand, template if template and template.strip() else DEFAULT_SYSTEM_PROMPT)
    role = (role or "").strip()
    if not role:
        return prompt
    return (
        f"{prompt}\n\n# Your role\n"
        "This session was started with a role for it. Follow it along with the instructions above:\n\n"
        f"{role}"
    )


def _build_provider(selected: ModelConfig) -> Adapter:
    """Build the adapter one model entry asks for, importing only its SDK.

    The import lives in this function rather than at module level because it is
    the cost the first frame may not pay; the runtime's import pipeline warms the
    same module on its own thread before this runs.

    A model with no key is called with :data:`KEYLESS_TOKEN`, because the adapters refuse to be built without one and a
    local server ignores what it is sent. The temperature is the adapter's own argument on an OpenAI-compatible
    endpoint; Anthropic's adapter has none, so it goes in the body of the request, where the API reads it.

    The output budget is :attr:`ModelConfig.max_tokens`: the adapter's own ``max_tokens`` where it has one, and a
    field of the request body where it does not. Which field is not one name: the Responses API calls it
    ``max_output_tokens``, OpenAI's own chat API calls it ``max_completion_tokens`` — its reasoning models refuse
    ``max_tokens`` — and every other chat endpoint (DeepSeek, GLM, a local server) calls it ``max_tokens``, so the
    name follows the endpoint: OpenAI's own address when the entry names none, the compatible spelling when it does.
    Zero sends none, so an endpoint whose own default is what the reader wants keeps it; every other entry spends the
    budget instead of the provider's smaller default, which is what used to end a long answer in the middle with
    ``max_tokens``.

    A budget larger than the window is sent as the window: a reply longer than the context that has to hold it is not
    a request any endpoint can serve, and the default of 64,000 would otherwise make every small-context entry
    impossible the moment it was read. The entry keeps the number it was given; only the request is bounded.
    """
    token = selected.token or KEYLESS_TOKEN
    budget = min(selected.max_tokens, selected.context_window) if selected.max_tokens > 0 else 0
    if selected.anthropic:
        from zett_agent.providers.anthropic import AnthropicProvider

        extra: dict[str, object] = {}
        body: dict[str, object] = {}
        if selected.temperature is not None:
            body["temperature"] = selected.temperature
        if body:
            extra["extra_body"] = body
        if budget > 0:
            extra["max_tokens"] = budget
        return AnthropicProvider(
            selected.model,
            token,
            base_url=selected.base_url or DEFAULT_ANTHROPIC_BASE_URL,
            **extra,  # type: ignore[arg-type]
        )
    from zett_agent.providers.openai import OpenAIProvider

    options: dict[str, object] = {}
    if selected.temperature is not None:
        options["temperature"] = selected.temperature
    if budget > 0:
        # The OpenAI SDK sends `extra_body` as fields of the request, which is where an output budget belongs.
        options["extra_body"] = {_budget_field(selected): budget}
    return OpenAIProvider(
        selected.model,
        token,
        base_url=selected.base_url,
        response=selected.responses_api,
        **options,  # type: ignore[arg-type]
    )


def _budget_field(selected: ModelConfig) -> str:
    """Return the field one endpoint reads the output budget from, by the API it speaks and whose it is.

    The Responses API names it ``max_output_tokens``. Chat completions has two spellings: OpenAI's own API takes
    ``max_completion_tokens``, which its reasoning models demand and its older ones accept, while the compatible
    endpoints (DeepSeek, GLM, a local server) take ``max_tokens``. A compatible endpoint that also refuses
    ``max_tokens`` sets ``max_tokens = 0`` and keeps its own default.

    Which of the two is decided by the *host*, not by whether the entry wrote an address: an entry that spells out
    ``https://api.openai.com/v1`` — the way the guide shows one — is the same endpoint as one that leaves ``base_url``
    out, and a test on "no address at all" would hand it the spelling its reasoning models refuse.
    """
    if selected.responses_api:
        return "max_output_tokens"
    host = "" if selected.base_url is None else (urlparse(selected.base_url).hostname or "")
    openai = host == OPENAI_HOST or host.endswith(f".{OPENAI_HOST}")
    return "max_completion_tokens" if selected.base_url is None or openai else "max_tokens"


class _ContextReportAdapter(ContextReportService):
    """A context report service bound to the runtime after its plugins have loaded."""

    def __init__(self) -> None:
        self._runtime: ZettCodeEngine | None = None

    def bind(self, runtime: ZettCodeEngine) -> None:
        self._runtime = runtime

    async def report(self, session_id: str) -> ContextReport | None:
        """Return the live report, or a stored one when nothing has been assembled here.

        What the runtime assembled for this session is the honest answer and is returned first, so a live
        conversation never reports from a file that may lag behind it. When nothing is assembled — a session
        this runtime has not restored — the stored fast path measures the file without opening or locking it;
        anything uncertain returns ``None`` as before.
        """
        if self._runtime is None:
            return None
        from zettcode.engine.agent.context import report_of, stored_context_report_of

        report = await report_of(self._runtime, session_id)
        if report is not None:
            return report
        return await stored_context_report_of(self._runtime, session_id)


class _ContextPageAdapter(ContextPageService):
    """The /context page's model/session values, bound to the runtime and its config writer after construction."""

    def __init__(self) -> None:
        self._runtime: ZettCodeEngine | None = None
        self._writer: ContextPageWriter | None = None

    def bind(self, runtime: ZettCodeEngine) -> None:
        self._runtime = runtime

    def bind_writer(self, writer: ContextPageWriter) -> None:
        self._writer = writer

    async def snapshot(self, session_id: str) -> ContextPageSnapshot:
        runtime = self._runtime
        if runtime is None or runtime.active_model is None:
            raise ValueError(NO_MODEL_REFUSAL if runtime is None else runtime.no_model_refusal)
        model = runtime.compaction_model(runtime.active_model)
        return ContextPageSnapshot(
            model_name=model.shown_name,
            context_window=model.context_window,
            compaction_max_tokens=model.compaction_max_tokens,
            compact_percent=model.compact_percent,
            session_path=str(runtime.persistence.session_path(session_id)),
        )

    def set_compact_percent(self, percent: float) -> tuple[str, str | None]:
        if self._writer is None:
            raise RuntimeError("The context page service is not bound to a config writer")
        name, reason = self._writer(percent)
        return name, reason


@dataclass(slots=True)
class ZettCodeEngine:
    """Own the model, the persistence and approval extensions, the client, and the active session.

    Before :meth:`start` runs, ``client`` and ``model`` are ``None``: everything
    that does not need a provider is already here, which is what lets the shell
    paint. :attr:`started` and :attr:`provider` are the readers that insist the
    runtime is ready.
    """

    config: ZettCodeConfig
    persistence: SessionStore
    #: The permission level, shared with the approval memory and the deny extension.
    policy: ShellPolicy
    #: The level a run starts at, and what a session that never chose one goes back to when it is opened again.
    default_permission: Permission
    tokenizer: Tokenizer
    effort: ReasoningEffort
    session_id: str
    #: The model the next request goes to, or ``None`` on a machine with no model configured yet. The shell
    #: paints and runs every command with ``None``; only a request insists on one, and says where to add it.
    active_model: ModelConfig | None
    #: What the compaction counts the context with; loaded on a thread of its own so that the
    #: first turn does not load it on the event loop. See :class:`CompactionCounter`.
    compaction_counter: CompactionCounter
    #: The reasoning level a run starts at — the configuration's ``reasoning_effort`` as the first model takes it —
    #: and what a session that never chose one goes back to when it is opened again. Here rather than beside
    #: :attr:`effort` because every field after it already has a default.
    default_effort: ReasoningEffort = ReasoningEffort.MEDIUM
    plugins: Plugins = field(default_factory=Plugins)
    #: The lock on the session this process has open: only the process that holds it writes to the session.
    #: A runtime that was not given one (a test's) shares nothing, so every claim is granted.
    session_locks: SessionGuard = field(default_factory=NoLocks)
    #: A role this process was started with, appended to the system prompt of every request it makes: what a client's
    #: ``system_prompt`` sets, and what ``daemon spawn --system`` hands a daemon. ``None`` adds nothing. It belongs to
    #: the process and not to the session — a stored conversation resumed elsewhere runs without it.
    system_prompt: str | None = None
    #: Process-only automatic compaction threshold; None follows the selected model's configuration.
    compact_percent_override: float | None = None
    event_dispatcher: AgentEventDispatcher | None = None
    client: AgentClient | None = None
    model: Adapter | None = None
    _starting: asyncio.Task[ZettCodeEngine] | None = field(default=None, repr=False)
    #: Whether :meth:`aclose` has begun: a close is not repeated, even one that failed partway through.
    _closed: bool = field(default=False, repr=False)
    _counter: asyncio.Task[None] | None = field(default=None, repr=False)
    #: The sweep for empty session folders a killed process left behind, run once at the start on a thread.
    _tidying: asyncio.Task[int | None] | None = field(default=None, repr=False)
    #: Requests running now, counted by the agent's ``stream``; an external event steers only while this is above zero.
    _runs: int = field(default=0, repr=False)
    #: What waits for the last request to end: a follow-up queue draining itself, see :meth:`on_idle`.
    _idle: list[Callable[[], None]] = field(default_factory=list, repr=False)
    #: The plugins' triggers, started with the runtime (see :meth:`start`) and stopped by :meth:`aclose`.
    _triggers: TriggerHost | None = field(default=None, repr=False)
    _models: dict[ModelConfig, Adapter] = field(default_factory=dict)
    #: The models the configuration file holds, in file order: what `/config` lists and edits.
    file_models: tuple[ModelConfig, ...] = ()
    #: The models plugins offered, which can be chosen but are not in the file.
    provided_models: tuple[ModelConfig, ...] = field(default_factory=tuple, repr=False)
    #: Unified namespaced per-session runtime metadata bag (replaces scattered per-feature session caches).
    _session_metadata: SessionMetadataBag = field(default_factory=SessionMetadataBag, repr=False)
    #: Active session operating mode (``"general"`` by default, ``"bot"`` for Bot sessions).
    session_mode: str = MODE_GENERAL
    #: Optional owning Bot identity for the active session.
    bot_id: str | None = None
    #: Whether a level was chosen for this process rather than for a session (``--full``, a client's
    #: ``permission=``): while it is set, opening a session does not put that session's level back.
    _permission_override: bool = field(default=False, repr=False)
    #: The same for the reasoning level: a client built with ``effort=`` runs at that level whatever the session
    #: recorded, and does not write it down.
    _effort_override: bool = field(default=False, repr=False)
    #: The warm-up imports, running on a daemon thread, and the loop-side event
    #: that releases whoever is waiting for them.
    _imports: ImportPipeline | None = field(default=None, repr=False)
    _ready: asyncio.Event | None = field(default=None, repr=False)

    @classmethod
    def preview(
        cls,
        config: ZettCodeConfig,
        load: PluginLoader | None = None,
        *,
        shared: Mapping[str, object] | None = None,
        system_prompt: str | None = None,
    ) -> ZettCodeEngine:
        """Build the session side of the runtime, without a provider.

        Everything here is cheap: paths, a session identity, and the
        extensions this application owns. The provider SDK, the MCP client,
        and the tokenizer's vocabulary stay unimported until :meth:`start`.

        Args:
            config: Settings for the workspace and the session.
            load: How the plugins are loaded, given the configuration and what the runtime hands them. A front
                end that has plugins of its own passes its loader; the default loads the installed distributions
                and no built-in plugin.
            shared: Services the caller hands the plugins besides the runtime's own, by name. A name the runtime
                hands over itself is refused. A name another plugin provides fails that plugin unless the plugin
                is written to keep what it is given — the messaging plugin keeps a supplied ``INBOX`` or
                ``SESSION_LINK``, which is how a front end hands over its line or replaces the queue.
            system_prompt: A role for this run, appended to the system prompt of every request; ``None`` adds none.

        Raises:
            ValueError: ``shared`` names a service the runtime hands over itself (``DELIVERY``, ``PERSISTENCE``, ...).
        """
        reserved = {
            POLICY,
            HARNESS,
            PERSISTENCE,
            MODELS,
            COMPACTION_COUNTER,
            DELIVERY,
            SELECTED_MODEL,
            SESSION_STORE,
            USAGE_LEDGER,
            CONTEXT_REPORT,
            CONTEXT_PAGE,
            LLM,
        }
        taken = sorted(name for name in (shared or {}) if name in reserved)
        if taken:
            raise ValueError(
                "ZettCodeEngine.preview(shared=...) may not replace the runtime's own services: " + ", ".join(taken)
            )
        os.chdir(config.workspace)
        file_models = config.models
        # A machine that has never been set up has no model to start on; the shell opens anyway and says so (see
        # the invariant S23), and `use_model` sizes this runtime the moment `/config` writes the first entry. The
        # first entry is also the one a run starts on: the file's, or — when it has none — the first model a plugin
        # offers, chosen below once the plugins have been loaded.
        selected = file_models[0] if file_models else None
        effort = config.reasoning_effort if selected is None else selected.accepted_effort(config.reasoning_effort)
        # One policy, read by everything that decides whether a command is asked
        # about: the memory lets `safe` and `auto` through, the deny extension
        # refuses for `deny`, and the shell changes it from `/permission`.
        policy = ShellPolicy.from_mode(
            config.shell_approval, config.workspace, ShellSandbox(config.workspace, network=config.shell_network)
        )
        counter = CompactionCounter()
        persistence = SessionStore(config.store, config.workspace)
        models: dict[ModelConfig, Adapter] = {}
        harness = HarnessSwitch(on=config.jit_harness)
        # What the built-in agent plugins build on, handed over by name: they own the extensions, the
        # runtime owns this state and goes on using it. See `zettcode.engine.plugins.services`.
        # The runtime's own delivery of external events: made empty here because a plugin activates before the runtime
        # exists, bound the moment it does, so what a plugin keeps is the live one.
        delivery = RuntimeDelivery()
        context_reports = _ContextReportAdapter()
        context_page = _ContextPageAdapter()
        access = ModelAccess(config.models)
        provided: dict[str, object] = {
            POLICY: policy,
            HARNESS: harness,
            PERSISTENCE: persistence,
            SESSION_STORE: persistence,
            USAGE_LEDGER: persistence,
            MODELS: models,
            COMPACTION_COUNTER: counter,
            DELIVERY: delivery,
            CONTEXT_REPORT: context_reports,
            CONTEXT_PAGE: context_page,
            LLM: access,
            PLUGIN_CLI: {},
        }
        if selected is not None:
            # A plugin that sizes something for the model asks for this one; a machine with no model provides
            # nothing under the name, so the same plugins build their defaults and are sized on the first switch.
            provided[SELECTED_MODEL] = selected
        if shared:
            provided.update(shared)
        plugins = (load or _load_engine_plugins)(config, provided)
        offered = entries(plugins.providers)
        # The file is the reader's own order, so its first entry is the one a run starts on. With no entry there, the
        # first model a plugin offers takes that place: a key in the environment is then enough to type at once,
        # instead of the shell asking for a `/model` choice before it will do anything.
        first_offered: ModelConfig | None = None
        if selected is None and offered:
            first_offered = offered[0]
            selected = first_offered
            effort = selected.accepted_effort(config.reasoning_effort)
        session_locks = SessionLocks(persistence.session_dir)
        persistence.bind_lock_guard(session_locks)
        runtime = cls(
            config=config,
            persistence=persistence,
            session_locks=session_locks,
            policy=policy,
            default_permission=policy.level,
            tokenizer=Tokenizer(),
            effort=effort,
            default_effort=effort,
            session_id=new_uuid7(),
            active_model=selected,
            compaction_counter=counter,
            plugins=plugins,
            system_prompt=system_prompt,
            _models=models,
            file_models=file_models,
            provided_models=offered,
        )
        if first_offered is not None:
            # The compaction policy asked for the selected model while it activated and was given none: this is the
            # same sizing a switch does. A runtime whose plugins provide no policy (an engine preview with no agent
            # parts) has nothing to size, and `use_model` would look it up in vain.
            if runtime.plugins.find(COMPACTION, OnDemandCompaction) is not None:
                runtime.use_model(first_offered)
        context_reports.bind(runtime)
        context_page.bind(runtime)
        # The plugins are loaded, so the models they offered are known: a plugin that lists the models sees its own.
        access.replace(runtime.models)
        # The session a launch starts in is a new one, so this always succeeds; a launch that resumes
        # another moves the lock when it installs it.
        runtime.session_locks.claim(runtime.session_id)
        # The plugins kept the delivery by name; from here it reaches this runtime.
        delivery.bind(runtime)
        # Asked for every request, so a choice made in the middle of a conversation applies to its next one.
        runtime.compaction.self_compact = runtime.self_compacting
        return runtime

    @property
    def models(self) -> tuple[ModelConfig, ...]:
        """Return every model that can be chosen: the file's, then the ones plugins offered."""
        return merged(self.file_models or self.config.models, self.provided_models)

    @property
    def no_model_refusal(self) -> str:
        """Return the sentence for a path that needs a model and has none in use.

        A machine with nothing available is told to configure one; one that has models a plugin offers is told
        to pick one, because ``/config`` edits only the file.
        """
        return NO_MODEL_CHOSEN if self.models else NO_MODEL_REFUSAL

    def start(self) -> asyncio.Task[ZettCodeEngine]:
        """Build the provider and the client once, whoever asks first.

        The task is kept, so a background warm-up and the first turn cannot
        build two clients, and every later caller gets the same answer. What the
        build needs imported starts here as well, on a thread nobody waits for:
        a launch that ends before its first turn ends without paying for them.

        The token counter starts loading beside them, on the daemon thread its own
        deadline allows, so the vocabulary is there by the time a reader asks for
        `/context` instead of being fetched on that keystroke. Nothing waits for
        it here either: the load belongs to this runtime rather than to whoever
        needed it first, and :meth:`aclose` releases the wait.

        Raises:
            ValueError: No model is configured. Everything built here is built from one, and a build that failed
                is never retried (the task is kept), so a machine that has not been set up is refused before a
                build task that could not finish is left behind. The plugins' triggers need no model and have already
                started by then; they keep running until :meth:`aclose`. ``/config`` is what changes it.
        """
        if self._triggers is None and self.plugins.triggers:
            # With the runtime, once: a trigger watches for as long as this process is open, and its scope (one per
            # process, one per machine) decides whether this runtime is the one that runs it. Before the model check:
            # a trigger needs no model, and a refused start leaves them running until :meth:`aclose`.
            self._triggers = TriggerHost(self.plugins.triggers, self.config.store.parent / "triggers")
            self._triggers.start()
        if self.active_model is None:
            raise ValueError(self.no_model_refusal)
        if self._starting is None:
            self._begin_imports()
            self.compaction_counter.start()
            self._starting = asyncio.ensure_future(self._build())
            self._counter = asyncio.ensure_future(self.tokenizer.prepare())
            # Folders that held no conversation and that no process has open: what a launch that was killed
            # leaves. Run on a daemon thread (not the default executor) so exiting early never stalls waiting for it.
            tidy_call = DaemonCall(self.persistence.prune_empty)
            tidy_call.start()
            self._tidying = asyncio.ensure_future(tidy_call.wait(5.0))
        return self._starting

    def trigger_statuses(self) -> tuple[TriggerStatus, ...]:
        """Return where each of the plugins' triggers is; empty until :meth:`start` has run."""
        return self._triggers.statuses if self._triggers is not None else ()

    def warm_modules(self) -> tuple[str, ...]:
        """Return the modules to import ahead of the first turn, in order.

        The shell calls :meth:`start` once the first frame is painted, so what
        this list costs is paid while the reader reads that screen. A module
        belongs here when a turn needs it on the way to its first request and
        the first frame does not: the model SDKs, the zett-agent client, and the
        extensions the configuration turns on.
        """
        config = self.config
        # The SDKs of every configured model, not only the active one: `/model` can select an
        # entry that speaks the other API, and its adapter imports its SDK when it is built. An
        # entry that is not configured cannot be selected, so its SDK is left alone — a run that
        # only talks to OpenAI-compatible endpoints does not import `anthropic` on a thread that
        # competes with the interface for the interpreter.
        sdks: list[str] = []
        if any(not model.anthropic for model in self.models):
            sdks.extend(OPENAI_WARM_MODULES)
        if any(model.anthropic for model in self.models):
            sdks.extend(ANTHROPIC_WARM_MODULES)
        return tuple(dict.fromkeys((*sdks, *WARM_MODULES, *self.plugins.warm_modules(config))))

    def _begin_imports(self) -> None:
        """Start the import pipeline, and the loop-side signal that releases its waiters.

        The signal is an :class:`asyncio.Event` set from the pipeline's thread,
        so the build waits for the imports without occupying a thread of its
        own: the default executor's threads are joined while the interpreter
        shuts down, which is what would keep a launch that ends early alive for
        the whole import.

        Only the active model's provider SDK gates ``_ready``; any secondary configured
        provider SDK (for ``/model`` switching) warms immediately afterwards on the same
        background thread so mixed-provider configs never stall the first prompt.
        """
        loop = asyncio.get_running_loop()
        self._ready = asyncio.Event()

        def finished() -> None:
            """Release the build, from whichever thread the pipeline reports on."""
            loop.call_soon_threadsafe(self._imports_done)

        all_warm = self.warm_modules()
        active = self.active_model
        deferred_sdks: tuple[str, ...] = ()
        if active is not None:
            deferred_set = set(OPENAI_WARM_MODULES if active.anthropic else ANTHROPIC_WARM_MODULES)
            primary = tuple(name for name in all_warm if name not in deferred_set)
            deferred_sdks = tuple(name for name in all_warm if name in deferred_set)
        else:
            primary = all_warm
        secondary = tuple(dict.fromkeys((*deferred_sdks, *self.secondary_warm_modules())))
        self._imports = ImportPipeline(primary, secondary=secondary)
        self._imports.start(on_finish=finished)

    def secondary_warm_modules(self) -> tuple[str, ...]:
        """Return command/storage modules warmed after primary turn imports finish."""
        return (
            "zettcode.engine.agent.context",
            "zettcode.engine.storage.records",
            "zettcode.engine.storage.session_core",
            "zettcode.engine.storage.metadata",
            "zettcode.engine.plugins.switches",
        )

    def _imports_done(self) -> None:
        """Release whoever waits on the imports; runs on the event loop."""
        if self._ready is not None:
            self._ready.set()

    @property
    def _waiting_for_imports(self) -> bool:
        """Return whether a build is still parked on the import pipeline."""
        return self._ready is not None and not self._ready.is_set()

    async def _build(self) -> ZettCodeEngine:
        """Wait for the imports, then hand the client its extensions.

        The imports block for a few hundred milliseconds — a model SDK alone is
        most of it on a cold cache — and they are already running on the
        pipeline's thread, so waiting here usually finds them finished and costs
        nothing. The event loop keeps painting through it, and the provider
        built at the end of the wait finds its SDK cached instead of importing
        it here; everything the loop owns is still built on the loop.
        """
        # Overlap import-pipeline readiness and compaction encoding load (both run on separate
        # background threads), bounded by COUNTER_WAIT so an offline first run falls back quickly.
        if self._ready is not None:
            await asyncio.gather(self._ready.wait(), self.compaction_counter.wait(COUNTER_WAIT))
        else:
            await self.compaction_counter.wait(COUNTER_WAIT)

        from zett_agent.client import create_agent

        selected = self.active_model
        if selected is None:
            # Nothing to build a provider for. The shell refuses a request before it gets this far; anything
            # else that asked anyway is told the one thing that changes it.
            raise ValueError(self.no_model_refusal)
        model = self._provider(selected)
        # Every extension the agent runs is a plugin's: the built-in ones (the coding tools, the session
        # store, the shell approval, the compaction ... see `zettcode.sdk.builtins`) in the order
        # they are listed there, then any a third-party plugin brings, and last the one host that drives
        # the plugins' hooks, which places itself at the earliest priority any plugin asked for.
        extensions = [
            *self.plugins.agent_extensions(AgentBuild(model=model, plugins=self.plugins)),
            *self.plugins.extensions,
        ]
        client = await create_agent(
            model,
            config=AgentRunConfig(session_id=self.session_id),
            system_prompt=self.prompt_for(selected),
            extensions=extensions,
            reasoning_effort=self.config.reasoning_effort,
            parallel_tool_call=self.config.parallel_tool_call,
            max_iterations=self.config.max_iterations,
        )
        client.event_dispatcher = self.event_dispatcher
        self.model = model
        self.client = client
        return self

    def prompt_for(self, model: ModelConfig | None) -> str:
        """Build the base instructions for a model in this runtime, including the run's role."""
        return build_system_prompt(self.config, model=model, role=self.system_prompt)

    def _provider(self, selected: ModelConfig) -> Adapter:
        """Return the provider for one configured model, building it if needed.

        Which adapter the entry gets is the entry's own choice: ``anthropic``
        speaks the Messages API through its own SDK, and every other entry
        speaks an OpenAI-compatible one, over chat completions or, when
        ``responses_api`` is set, the Responses API.
        """
        provider = self._models.get(selected)
        if provider is None:
            provider = _build_provider(selected)
            self._models[selected] = provider
        return provider

    @property
    def started(self) -> AgentClient:
        """Return the client, insisting that :meth:`start` has been awaited."""
        if self.client is None:
            raise RuntimeError("Runtime has not started; await start() first")
        return self.client

    @property
    def provider(self) -> Adapter:
        """Return the provider for the active model, insisting the runtime started."""
        if self.model is None:
            raise RuntimeError("Runtime has not started; await start() first")
        return self.model

    @property
    def running(self) -> bool:
        """Return whether a request of this session is running now (a side question is not one)."""
        return self._runs > 0

    def run_started(self) -> None:
        """Count a request as running; the agent's ``stream`` calls it and its end calls :meth:`run_finished`."""
        self._runs += 1

    def run_finished(self) -> None:
        """Count a request as done, and tell whoever waits for the conversation to be free.

        A waiter runs inside the run's own ``finally``, so one that raises must not replace what the run was ending
        with (a cancellation included) or keep the waiters behind it from hearing that the conversation is free.
        """
        self._runs = max(0, self._runs - 1)
        if self._runs:
            return
        waiters, self._idle = self._idle, []
        for callback in waiters:
            try:
                callback()
            except Exception as error:  # noqa: BLE001 - one waiter's defect is not the run's ending
                logging.getLogger("zettcode.engine").warning(
                    "delivery.idle_failed", exc_info=error, extra={"callback": repr(callback)}
                )

    def on_idle(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Call ``callback`` when the last request ends; it is called at once when nothing runs.

        Returns:
            What forgets the callback again, for a caller that stops waiting before the request ends.
        """
        if not self.running:
            callback()
            return lambda: None
        self._idle.append(callback)

        def forget() -> None:
            if callback in self._idle:
                self._idle.remove(callback)

        return forget

    @property
    def required_model(self) -> ModelConfig:
        """Return the model the next request goes to, refusing on a machine that has none.

        The readers that only make sense with a model — a turn, a title, an export's tag — say so here, in one
        place, with the one instruction that changes it. A shell that paints instead asks
        :attr:`active_model` and draws its own state for ``None``.

        Raises:
            ValueError: No model is configured.
        """
        if self.active_model is None:
            raise ValueError(self.no_model_refusal)
        return self.active_model

    def set_event_dispatcher(self, dispatcher: AgentEventDispatcher | None) -> None:
        """Send streamed events to ``dispatcher``, now or as soon as there is a client."""
        self.event_dispatcher = dispatcher
        if self.client is not None:
            self.client.event_dispatcher = dispatcher

    @classmethod
    async def create(
        cls, config: ZettCodeConfig, load: PluginLoader | None = None, *, shared: Mapping[str, object] | None = None
    ) -> ZettCodeEngine:
        """Build and start a runtime, for callers with nothing to paint."""
        runtime = cls.preview(config, load, shared=shared)
        await runtime.start()
        return runtime

    @property
    def todos(self) -> TodoWriteExtension | None:
        """Return the extension that keeps the model's plan, or ``None`` when no plugin provides one."""
        from zett_agent.extensions.todo import TodoWriteExtension

        return self.plugins.find(TODOS, TodoWriteExtension)

    @property
    def approval(self) -> ShellApprovalExtension:
        """Return the shell approval extension, whose memory the shell reads and resets."""
        from zett_agent.extensions.shell_approval import ShellApprovalExtension

        return self.plugins.service(APPROVAL, ShellApprovalExtension)

    @property
    def usage(self) -> UsageExtension:
        """Return the token accounting the status line and ``/usage`` read."""
        return self.plugins.service(USAGE, UsageExtension)

    @property
    def context(self) -> ContextExtension:
        """Return the recorder of what each session's last request was made of."""
        return self.plugins.service(CONTEXT, ContextExtension)

    @property
    def sides(self) -> SideQuestions:
        """Return the read-only boundary a side question runs behind; the shell marks the run it starts."""
        return self.plugins.service(SIDES, SideQuestions)

    @property
    def compaction(self) -> OnDemandCompaction:
        """Return the compaction policy, which a model switch resizes."""
        return self.plugins.service(COMPACTION, OnDemandCompaction)

    @property
    def harness(self) -> HarnessSwitch:
        """Return the switch of the just-in-time harness, which the next request reads."""
        return self.plugins.service(HARNESS, HarnessSwitch)

    def use_harness(self, on: bool) -> bool:
        """Turn the just-in-time harness on or off for later requests, and return whether it is on.

        Like the permission level this is per run and not written to the configuration: ``[harness] jit`` is the
        default a run starts with. It takes effect on the next request, because a request mounts the harness's
        tools when it starts.
        """
        self.harness.on = bool(on)
        return self.harness.on

    # -- extensible per-session metadata bag --

    def get_session_attr(self, session_id: str, namespace: str, key: str, default: Any = None) -> Any:
        """Return the runtime metadata value stored for ``(session_id, namespace, key)``, or ``default``."""
        return self._session_metadata.get(session_id, namespace, key, default)

    def set_session_attr(self, session_id: str, namespace: str, key: str, value: Any) -> None:
        """Store a runtime metadata ``value`` under ``(session_id, namespace, key)``."""
        self._session_metadata.set(session_id, namespace, key, value)

    def delete_session_attr(self, session_id: str, namespace: str, key: str) -> bool:
        """Delete ``(session_id, namespace, key)`` if present, returning whether an entry was removed."""
        return self._session_metadata.delete(session_id, namespace, key)

    def clear_session_attrs(self, session_id: str, *, namespace: str | None = None) -> None:
        """Clear all runtime metadata for ``session_id`` (or only ``namespace`` when given)."""
        self._session_metadata.clear(session_id, namespace=namespace)

    def session_attrs(self, session_id: str, namespace: str) -> dict[str, Any]:
        """Return a shallow copy of all key-value pairs stored in ``namespace`` for ``session_id``."""
        return self._session_metadata.attrs(session_id, namespace)

    @property
    def _self_choices(self) -> MutableMapping[str, Any]:
        return self._session_metadata.key_view(_CORE_META_NS, _META_SELF_COMPACT)

    @property
    def _permissions(self) -> MutableMapping[str, Any]:
        return self._session_metadata.key_view(_CORE_META_NS, _META_PERMISSION)

    @property
    def _efforts(self) -> MutableMapping[str, Any]:
        return self._session_metadata.key_view(_CORE_META_NS, _META_EFFORT)

    @property
    def _modes(self) -> MutableMapping[str, Any]:
        return self._session_metadata.key_view(_CORE_META_NS, _META_MODE)

    @property
    def _bot_ids(self) -> MutableMapping[str, Any]:
        return self._session_metadata.key_view(_CORE_META_NS, _META_BOT_ID)

    @property
    def permission(self) -> Permission:
        """Return how much of the shell may run without asking, right now."""
        return self.policy.level

    def use_permission(self, name: str | Permission, *, remember: bool = True) -> Permission:
        """Set how much of the shell may run without asking, and remember it for this session.

        The level is written to the session's own metadata, so opening the session again puts it back in force
        instead of asking all over again; a session set back to the level a run starts at forgets the choice and
        follows the default. A new session begins at the default, so one job's decision does not leak into the
        next. It takes effect on the next command, including one in the request that is running now.

        Args:
            name: A level, or its name; case and surrounding space do not matter.
            remember: Whether the level belongs to the session. ``False`` is for a decision that covers this run
                only, such as "approve every command" from the approval panel.

        Raises:
            ValueError: The name is not one of the four levels.
            SessionLocked: Another process has the session open, and the level is part of the session.
            OSError: The level could not be written to the session; nothing changed, so a caller that reported
                success would be reporting a setting that is not on disk.
        """
        selected = name if isinstance(name, Permission) else parse_permission(name)
        if remember:
            # The level is stored in the session, so it is a write, and only the process holding the session may
            # write to it. The other settings that are the session's own ask the same question first.
            if self.session_locked:
                raise SessionLocked()
            self.persistence.set_permission(self.session_id, selected.value, default=self.default_permission.value)
            self._session_metadata.set(self.session_id, _CORE_META_NS, _META_PERMISSION, selected.value)
            # The level belongs to the session again, so opening another one puts that one's level back.
            self._permission_override = False
        else:
            # A level chosen for this process wins over what a session remembers, for as long as it runs.
            self._permission_override = True
        self.policy.level = selected
        return selected

    def permission_choice(self, session_id: str) -> str | None:
        """Return the level one session last ran at, ``None`` when it never chose one.

        Read from the session's file once and remembered: opening a session asks for it on every start, and the
        only writer is the process holding the session's lock.
        """
        if not self._session_metadata.has(session_id, _CORE_META_NS, _META_PERMISSION):
            self._session_metadata.set(
                session_id, _CORE_META_NS, _META_PERMISSION, self.persistence.session_permission(session_id)
            )
        value = self._session_metadata.get(session_id, _CORE_META_NS, _META_PERMISSION)
        return None if value is None else str(value)

    def _adopt_permission(self) -> None:
        """Put the active session's own level in force, or the one a run starts at when it has none."""
        if self._permission_override:
            return
        stored = self.permission_choice(self.session_id)
        try:
            self.policy.level = self.default_permission if stored is None else Permission(stored)
        except ValueError:
            # A level a newer version wrote, or a damaged file: the default is the honest answer.
            self.policy.level = self.default_permission

    def approve_all_shell_commands(self) -> None:
        """Stop asking for shell approval for the rest of this process."""
        self.use_permission(Permission.FULL, remember=False)

    def self_compaction_choice(self, session_id: str) -> bool | None:
        """Return the choice one session made about self-compaction, ``None`` when it follows the default.

        Read from the session's file once and remembered: the status line asks on every repaint, and only
        the process that holds the session's lock writes it, so what was read stays true until this
        runtime changes it.
        """
        if not self._session_metadata.has(session_id, _CORE_META_NS, _META_SELF_COMPACT):
            self._session_metadata.set(
                session_id, _CORE_META_NS, _META_SELF_COMPACT, self.persistence.session_self_compact(session_id)
            )
        value = self._session_metadata.get(session_id, _CORE_META_NS, _META_SELF_COMPACT)
        return None if value is None else bool(value)

    def choose_self_compaction(self, session_id: str, choice: bool | None) -> None:
        """Save one session's choice about self-compaction, and remember it only once it is saved.

        Raises:
            OSError: The choice could not be written; the remembered one is unchanged.
        """
        self.persistence.set_self_compact(session_id, choice, default=self.config.self_compaction)
        self._session_metadata.set(session_id, _CORE_META_NS, _META_SELF_COMPACT, choice)

    def self_compacting(self, session_id: str) -> bool:
        """Return whether the model may request compaction in one session.

        The session's own choice when it made one, else the configuration's ``[compaction] self``.
        """
        choice = self.self_compaction_choice(session_id)
        return self.config.self_compaction if choice is None else choice

    def use_effort(self, name: str | ReasoningEffort, *, remember: bool = True) -> ReasoningEffort:
        """Select how much reasoning the model may spend on later requests, and remember it for this session.

        A level the active model does not take is refused, naming the ones it does: a reader who typed
        ``/effort ultra`` should hear that this model stops at ``high``, not get ``high`` unannounced.
        (A level that is *inherited* — the one in force when the model changes — is moved, by
        :meth:`use_model`, because nobody asked for it.)

        The level is written to the session's own metadata, so opening the session again reasons as much as it
        last did instead of going back to what a new session starts at; a session set back to the level a run
        starts at forgets the choice and follows the default. A new session begins at the default, so one job's
        choice does not leak into the next.

        Args:
            name: One of zett-agent's levels, by value (``"high"``) or as the
                enum itself; case and surrounding space are ignored.
            remember: Whether the level belongs to the session. ``False`` is for a level this *process* runs
                at — a client built with ``effort=``, a daemon told ``--effort`` — which then survives opening
                another session and leaves every session's own level as it was.

        Returns:
            The level now in force.

        Raises:
            ValueError: The name is not a level, or the active model does not take it, or no model is configured.
            SessionLocked: Another process has the session open, and the level is part of the session.
            OSError: The level could not be written to the session; nothing changed, so a caller that reported
                success would be reporting a setting that is not on disk.
        """
        if isinstance(name, ReasoningEffort):
            level = name
        else:
            try:
                level = ReasoningEffort(name.strip().lower())
            except ValueError:
                levels = ", ".join(known.value for known in ReasoningEffort)
                raise ValueError(f"Unknown reasoning effort: {name}. Try one of: {levels}") from None
        active = self.active_model
        if active is None:
            raise ValueError(self.no_model_refusal)
        accepted = active.efforts
        if level not in accepted:
            levels = ", ".join(known.value for known in accepted)
            raise ValueError(f"{active.shown_name} does not take {level.value}. Try one of: {levels}")
        if remember:
            # The level is stored in the session, so it is a write, and only the process holding the session may
            # write to it. The other settings that are the session's own ask the same question first.
            if self.session_locked:
                raise SessionLocked()
            self.persistence.set_effort(self.session_id, level.value, default=self.default_effort.value)
            self._session_metadata.set(self.session_id, _CORE_META_NS, _META_EFFORT, level.value)
            # The level belongs to the session again, so opening another one puts that one's level back.
            self._effort_override = False
        else:
            # A level chosen for this process wins over what a session remembers, for as long as it runs.
            self._effort_override = True
        self.effort = level
        return level

    def effort_choice(self, session_id: str) -> str | None:
        """Return the level one session last ran at, ``None`` when it never chose one.

        Read from the session's file once and remembered: opening a session asks on every start, and the only
        writer is the process holding the session's lock.
        """
        if not self._session_metadata.has(session_id, _CORE_META_NS, _META_EFFORT):
            self._session_metadata.set(
                session_id, _CORE_META_NS, _META_EFFORT, self.persistence.session_effort(session_id)
            )
        value = self._session_metadata.get(session_id, _CORE_META_NS, _META_EFFORT)
        return None if value is None else str(value)

    def adopt_effort(self) -> None:
        """Put the active session's own level in force, or the one a run starts at when it has none.

        The stored level is moved to the nearest one the model in use takes, as :meth:`use_model` does: a session
        recorded against a model that went away, or a configuration that narrowed ``reasoning_efforts`` since,
        must not send a request with a level its endpoint rejects.

        Called when a session is selected — and again by whoever switches to the session's own model afterwards, which
        is the order :meth:`install_session` uses: the level must be read against the model the session ran on, not
        against whichever one the shell happened to be on, or a level the narrow model cannot take is lost on the way
        back to the model that can.
        """
        if self._effort_override:
            return
        stored = self.effort_choice(self.session_id)
        try:
            chosen = self.default_effort if stored is None else ReasoningEffort(stored)
        except ValueError:
            # A level a newer version wrote, or a damaged file: the default is the honest answer.
            chosen = self.default_effort
        active = self.active_model
        self.effort = chosen if active is None else active.accepted_effort(chosen)

    def find_model(self, name: str) -> ModelConfig | None:
        """Return the configured model a recorded name stands for, if exactly one does.

        The name a session records is the one the picker showed. It is looked for first as that, and only when no
        display name answers, as a model id — ``/model`` takes a name the same way, so a session and a reader
        always mean the same model by one word. A name that two entries answer to is not a choice this can make
        for the reader, and is reported as not found: the configuration is no longer the one the session was saved
        with, and guessing would move the model under the reader without saying so.
        """
        try:
            index = model_index(self.models, name)
        except ValueError:
            return None
        return None if index is None else self.models[index]

    def use_model(self, name: str | ModelConfig) -> ModelConfig:
        """Select a model for subsequent requests without changing sessions."""
        models = self.models
        if isinstance(name, ModelConfig):
            # The very entry first, so two entries that hold the same settings stay two choices; an
            # equal one is accepted too, because a model read back from the config file is a new
            # object holding what the session's entry holds, and is the same model to a reader.
            chosen = next((entry for entry in models if entry is name), None) or next(
                (entry for entry in models if entry == name), None
            )
            if chosen is None:
                raise ValueError("Unknown model selection")
        else:
            index = model_index(models, name)
            if index is None:
                raise ValueError(f"Unknown model: {name}")
            chosen = models[index]
        previous = self.active_model
        # A preview runtime has no provider yet; the model it names is what :meth:`_build` starts from.
        # Resolve the new provider and prompt before publishing its model or changing its compaction policy.
        if self.client is not None:
            provider = self._provider(chosen)
            if chosen != previous and (chosen.system_prompt or (previous and previous.system_prompt)):
                # The agent copies these instructions into each fresh request. An in-flight request keeps its own.
                self.client.agent.system_prompt = self.prompt_for(chosen)
            self.model = provider
        self.active_model = chosen
        # Context size is a property of the model, so switching models moves
        # the point at which a request is compacted with it.
        self.resize_compaction(chosen)
        # The level in force follows the model to the nearest one it takes, so a request is never sent
        # with a level its endpoint would reject.
        self.effort = chosen.accepted_effort(self.effort)
        return chosen

    def compaction_model(self, model: ModelConfig) -> ModelConfig:
        """Return the effective compaction settings without changing the configured model."""
        percent = self.compact_percent_override
        return model if percent is None else replace(model, compact_percent=percent)

    def resize_compaction(self, model: ModelConfig) -> None:
        """Size automatic compaction for the active model, including a process override."""
        effective = self.compaction_model(model)
        self.compaction.max_tokens = effective.compaction_max_tokens
        self.compaction.keep_recent_tokens = effective.compaction_keep_tokens

    def _refresh_models_service(self) -> None:
        """Keep the plugin model service in step with the list a front end would show."""
        access = self.plugins.find(LLM, ModelAccess)
        if access is not None:
            access.replace(self.models)

    def replace_models(self, models: tuple[ModelConfig, ...]) -> ModelConfig:
        """Adopt a new list of models in this running session, keeping the one in use if it is still there.

        This is what ``/config`` calls after it has written the file: the entries a reader added or
        removed take effect without a restart, and the model a conversation is using is not
        changed under it unless it was the one removed. An entry is the same entry when it is equal
        by value — what is read back from the file is a new object holding the same settings — and
        the one in use is looked for that way. When it is not there — it was removed, or it was the
        entry that was edited — the entry now at its old place takes over: the edited one stays in
        use, and a removed one is replaced by its neighbour rather than by whichever came first.

        Args:
            models: The configured models, in file order; must not be empty. Adding the first one to a
                machine that had none is how ``/config`` sets this program up: that entry becomes the
                model in use, because there is nothing it would otherwise be added beside.

        Returns:
            The model in use afterwards, which is the previous one unless it was removed.
        """
        if not models and not self.provided_models:
            raise ValueError("At least one model must stay configured")
        previous = self.active_model
        old = self.models
        place = old.index(previous) if previous is not None and previous in old else 0
        self.file_models = models
        self.config = replace(self.config, models=models)
        current = self.models
        # The adapters already built stay in the cache even for an entry that is gone: the cache is
        # what shutdown walks to close each client, so dropping one here would leak its connection.
        chosen = next((entry for entry in current if entry == previous), current[min(place, len(current) - 1)])
        self._refresh_models_service()
        return self.use_model(chosen)

    def replace_provided(self, models: tuple[ModelConfig, ...]) -> ModelConfig:
        """Adopt a new list of plugin-provided models, keeping the one in use if it is still there.

        This is the same rule as :meth:`replace_models` for the models that are not in the file; a reader who
        changes one of their settings (the compaction share, say) changes it for this run only.
        """
        previous = self.active_model
        old = self.models
        place = old.index(previous) if previous is not None and previous in old else 0
        current = merged(self.file_models or self.config.models, models)
        if not current:
            raise ValueError("At least one model must stay available")
        self.provided_models = models
        chosen = next((entry for entry in current if entry == previous), current[min(place, len(current) - 1)])
        self._refresh_models_service()
        return self.use_model(chosen)

    def new_session(self, *, mode: str = MODE_GENERAL, bot_id: str | None = None) -> str:
        """Switch future requests to a fresh session identity, lock it, and apply its mode."""
        normalized_mode = normalize_session_mode(mode)
        normalized_bot = normalize_bot_id(bot_id)
        self.session_id = new_uuid7()
        self.session_locks.claim(self.session_id)
        self._adopt_permission()
        self.adopt_effort()
        # Reset in-memory mode state before attempting persistence so an OSError cannot leak
        # the previous session's mode/bot_id onto the brand-new session.
        self._session_metadata.set(self.session_id, _CORE_META_NS, _META_MODE, MODE_GENERAL)
        self._session_metadata.set(self.session_id, _CORE_META_NS, _META_BOT_ID, None)
        self.session_mode = MODE_GENERAL
        self.bot_id = None
        if normalized_mode != MODE_GENERAL or normalized_bot is not None:
            self.use_mode(normalized_mode, bot_id=normalized_bot)
        return self.session_id

    def use_session(self, session_id: str) -> None:
        """Select a persisted or new explicit session for the next request, and try to lock it.

        Whether the lock was had is :attr:`session_locked`: a session another process has open is still
        selected, so the reader can read it, and is not written to.
        """
        if not session_id.strip():
            raise ValueError("Session ID cannot be empty")
        target = session_id.strip()
        switching = target != self.session_id or self.session_locked
        self.session_id = target
        self.session_locks.claim(self.session_id)
        if switching:
            self._session_metadata.delete(self.session_id, _CORE_META_NS, _META_MODE)
            self._session_metadata.delete(self.session_id, _CORE_META_NS, _META_BOT_ID)
        self._adopt_permission()
        self.adopt_effort()
        self._adopt_mode()

    def use_mode(self, mode: str, *, bot_id: str | None = None, remember: bool = True) -> str:
        """Set the operating mode (and optional Bot identity) for the active session."""
        normalized_mode = normalize_session_mode(mode)
        normalized_bot = normalize_bot_id(bot_id)
        if self.session_locked:
            raise SessionLocked()
        if remember:
            self.persistence.set_mode(self.session_id, normalized_mode, bot_id=normalized_bot)
            self._session_metadata.set(self.session_id, _CORE_META_NS, _META_MODE, normalized_mode)
            self._session_metadata.set(self.session_id, _CORE_META_NS, _META_BOT_ID, normalized_bot)
        self.session_mode = normalized_mode
        self.bot_id = normalized_bot
        return normalized_mode

    def set_session_mode(
        self,
        session_id: str,
        mode: str,
        *,
        bot_id: str | None = None,
        remember: bool = True,
    ) -> str:
        """Set the operating mode for ``session_id``, enforcing single-writer locking even off-current."""
        if session_id == self.session_id:
            return self.use_mode(mode, bot_id=bot_id, remember=remember)
        normalized_mode = normalize_session_mode(mode)
        normalized_bot = normalize_bot_id(bot_id)
        if not remember:
            raise ValueError("Cannot set an unremembered mode on a non-current session")
        session_dir = self.persistence.session_dir(session_id)
        if normalized_mode == MODE_GENERAL and normalized_bot is None and not session_dir.exists():
            self._session_metadata.delete(session_id, _CORE_META_NS, _META_MODE)
            self._session_metadata.delete(session_id, _CORE_META_NS, _META_BOT_ID)
            return normalized_mode
        with self.session_locks.temporary(session_id):
            self.persistence.set_mode(session_id, normalized_mode, bot_id=normalized_bot)
        self._session_metadata.delete(session_id, _CORE_META_NS, _META_MODE)
        self._session_metadata.delete(session_id, _CORE_META_NS, _META_BOT_ID)
        return normalized_mode

    def mode_of(self, session_id: str) -> str:
        """Return the persisted operating mode of ``session_id``, defaulting to ``"general"``."""
        if session_id == self.session_id and not self.session_locked:
            if not self._session_metadata.has(session_id, _CORE_META_NS, _META_MODE):
                self._session_metadata.set(
                    session_id, _CORE_META_NS, _META_MODE, self.persistence.session_mode(session_id)
                )
            return str(self._session_metadata.get(session_id, _CORE_META_NS, _META_MODE))
        return self.persistence.session_mode(session_id)

    def bot_id_of(self, session_id: str) -> str | None:
        """Return the persisted Bot identity of ``session_id``, or ``None`` when unset."""
        if session_id == self.session_id and not self.session_locked:
            if not self._session_metadata.has(session_id, _CORE_META_NS, _META_BOT_ID):
                self._session_metadata.set(
                    session_id, _CORE_META_NS, _META_BOT_ID, self.persistence.session_bot_id(session_id)
                )
            value = self._session_metadata.get(session_id, _CORE_META_NS, _META_BOT_ID)
            return None if value is None else str(value)
        return self.persistence.session_bot_id(session_id)

    def _adopt_mode(self) -> None:
        """Restore the active session's mode and Bot identity from metadata."""
        self.session_mode = self.mode_of(self.session_id)
        self.bot_id = self.bot_id_of(self.session_id)

    def run_metadata(self, session_id: str | None = None) -> dict[str, str]:
        """Return the ``AgentRunContext.metadata`` payload for one request.

        Always includes ``"mode"`` (default ``"general"``), plus ``"bot_id"`` when the session belongs
        to a Bot, so every plugin hook can dynamically inspect the operating mode.
        """
        target = self.session_id if session_id is None else session_id
        if target == self.session_id and not self.session_locked:
            mode, bot = self.session_mode, self.bot_id
        else:
            mode, bot = self.mode_of(target), self.bot_id_of(target)
        data: dict[str, str] = {SESSION_MODE_KEY: mode}
        if bot is not None:
            data[BOT_ID_KEY] = bot
        return data

    @property
    def session_locked(self) -> bool:
        """Return whether the active session is held by another process, so that this one only reads it."""
        return not self.session_locks.holds(self.session_id)

    def retake_session(self) -> bool:
        """Try again to lock the active session, and say whether this process holds it now."""
        was_unlocked = self.session_locked
        claimed = self.session_locks.claim(self.session_id)
        if was_unlocked and claimed:
            # Another process owned the session while we read it and may have changed its own settings;
            # reread the stored levels now that their writes are ours to see and report.
            self._session_metadata.delete(self.session_id, _CORE_META_NS, _META_PERMISSION)
            self._session_metadata.delete(self.session_id, _CORE_META_NS, _META_EFFORT)
            self._session_metadata.delete(self.session_id, _CORE_META_NS, _META_MODE)
            self._session_metadata.delete(self.session_id, _CORE_META_NS, _META_BOT_ID)
            self._adopt_permission()
            self.adopt_effort()
            self._adopt_mode()
        return claimed

    async def aclose(self) -> None:
        """Release all resources owned by this runtime.

        A build that is still parked on its imports is cancelled rather than
        awaited: those modules are for a turn that will not happen now, and the
        thread importing them is a daemon this process does not wait for either.
        A build that is past them is awaited, because it is already creating the
        client this method has to close.
        """
        if self._closed:
            return
        self._closed = True
        # Nobody is left to start a turn: a waiter woken while this closes would try to start one on a closing runtime.
        self._idle.clear()
        triggers, self._triggers = self._triggers, None
        if triggers is not None:
            # First, so a machine-wide lock is let go before anything slow below: another process is waiting for it.
            await triggers.stop()
        if self._waiting_for_imports and self._starting is not None:
            self._starting.cancel()
        if self._imports is not None:
            # Whether or not a build is waiting, the imports have no reader left.
            self._imports.stop()
        counter, self._counter = self._counter, None
        if counter is not None:
            counter.cancel()
        tidying, self._tidying = self._tidying, None
        if tidying is not None:
            tidying.cancel()
        pending_bg = [t for t in (self._starting, counter, tidying) if t is not None]
        if pending_bg:
            await asyncio.gather(*pending_bg, return_exceptions=True)
        # Close model transports concurrently first (so plugins still see closed providers cleanly),
        # then close plugins before flushing persistence and releasing locks.
        model_tasks = [model.aclose() for model in self._models.values()]
        if model_tasks:
            results = await asyncio.gather(*model_tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    if not isinstance(result, Exception):
                        raise result
                    logging.getLogger("zettcode.engine").warning("model close failed: %s", result)
        await self.plugins.aclose()
        await self.persistence.close()
        self.session_locks.release()
