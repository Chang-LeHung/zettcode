"""Validated settings for the ZettCode runtime, and the file they come from.

``~/.zettcode/config.toml`` (or ``$ZETTCODE_CONFIG``) lists the models ZettCode
may call: an OpenAI-compatible chat-completions or Responses endpoint, or
Anthropic's Messages API, one entry each. The first model is active at startup;
``/model`` selects another for later requests. The same file says whether
project ``AGENTS.md`` files are read, whether the model may ask questions, where
skills live, which MCP server file to read, how much transcript to keep on
screen, and whether to look for a newer release; session storage and other
runtime settings keep code defaults.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar, overload

from zett_agent.extensions.shell_approval import ShellApprovalMode
from zett_agent.model import ReasoningEffort

from zettcode._compat import tomllib
from zettcode.keybinds import KEYBIND_KEYS, is_explicit_unbind, normalize_keybind
from zettcode.paths import (
    DEFAULT_HARNESS_DIR,
    DEFAULT_MCP_CONFIG,
    DEFAULT_PLUGINS_FILE,
    DEFAULT_STORE,
    DEFAULT_THEME_FILE,
    DEFAULT_THEMES_DIR,
    DEFAULT_UPDATE_FILE,
    check_config_path,
    plugins_dir,
)
from zettcode.providers import Api
from zettcode.statusline_parts import NAMES as STATUSLINE_NAMES
from zettcode.statusline_parts import TURN_PREFIX

#: The concrete type :func:`_typed` verifies a raw config value against.
T = TypeVar("T")

#: Top-level keys the config file may set; anything else is a typo.
CONFIGURABLE = frozenset(
    {
        "models",
        "transcript",
        "agents_md",
        "ask_user",
        "skills",
        "mcp",
        "plugins",
        "update",
        "harness",
        "shell",
        "sessions",
        "im",
        "compaction",
        "ui",
        "statusline",
        "keybinds",
    }
)

#: Keys one ``[[models]]`` entry may set.
MODEL_KEYS = frozenset(
    {
        "model",
        "display_model",
        "token",
        "base_url",
        "anthropic",
        "responses_api",
        "defer_loading",
        "chat",
        "multimodal",
        "temperature",
        "web_search",
        "web_search_name",
        "context_window",
        "compact_percent",
        "max_tokens",
        "reasoning_efforts",
        "system_prompt",
    }
)

#: Keys the ``[transcript]`` table may set.
TRANSCRIPT_KEYS = frozenset({"max_entries", "mouse_scroll_speed", "tips", "tool_display"})
TOOL_DISPLAY_MODES = frozenset({"detailed", "compact"})
DEFAULT_TOOL_DISPLAY = "detailed"

#: Keys the ``[agents_md]`` table may set.
AGENTS_MD_KEYS = frozenset({"enabled"})

#: Keys the ``[ask_user]`` table may set.
ASK_USER_KEYS = frozenset({"enabled"})

#: Keys the ``[skills]`` table may set.
SKILL_KEYS = frozenset({"enabled", "roots", "scope"})

#: Keys the ``[mcp]`` table may set.
MCP_KEYS = frozenset({"enabled", "config", "scope"})

#: Keys the ``[compaction]`` table may set.
COMPACTION_KEYS = frozenset({"self"})

#: Where a directory-backed feature is looked for: the user's own files, the workspace's, or both.
#: A workspace file sits beside the project and is reviewed with it; the user's is the fallback every
#: checkout shares.
SCOPES = frozenset({"global", "workspace", "both"})

#: The scope a ``[skills]`` or ``[mcp]`` table uses when it names none: both, merged. The user's own
#: files and the workspace's are used together, the workspace's winning a name inside that project. A
#: workspace MCP entry is a command that gets run and a skill is instructions the model follows, and both
#: come from whatever repository is open; a reader who does not want a checkout's files read says
#: ``scope = "global"``.
DEFAULT_SCOPE = "both"

#: Keys the ``[plugins]`` table may set.
PLUGIN_KEYS = frozenset({"enabled", "disable", "enable"})

#: Keys the ``[update]`` table may set.
UPDATE_KEYS = frozenset({"enabled"})

#: Keys the ``[sessions]`` table may set.
SESSIONS_KEYS = frozenset({"enabled", "trusted_foreground_harnesses"})
# Preserve the previously shipped AGY integration. No other external harness is trusted by default.
DEFAULT_TRUSTED_FOREGROUND_HARNESSES = ("agy",)

#: Keys the ``[im]`` table may set.
IM_KEYS = frozenset({"send_back"})
DEFAULT_IM_SEND_BACK = False

#: Keys the ``[ui]`` table may set.
UI_KEYS = frozenset(
    {
        "theme",
        "pet",
        "pet_position",
        "icons",
        "inline_images",
        "max_fps",
        "cpu_budget",
        "boost_cpu_budget",
        "animation_cpu_budget",
    }
)

#: Default and upper frame-rate ceiling (frames per second) configured under ``[ui] max_fps``.
DEFAULT_MAX_FPS = 60.0
MAX_FPS = 240.0

#: Default render CPU budgets configured under ``[ui]``.
DEFAULT_CPU_BUDGET = 0.50
DEFAULT_BOOST_CPU_BUDGET = 0.80
DEFAULT_ANIMATION_CPU_BUDGET = 0.25

#: Icon vocabularies accepted by ``[ui] icons``.
ICON_SETS = frozenset({"nerd", "unicode"})
DEFAULT_ICONS = "nerd"

#: The statusline parts that are hidden by default and made visible by choice.
OFF_BY_DEFAULT: frozenset[str] = frozenset({"pet", "turn-calls", "turn-tools"})

#: Keys the ``[statusline]`` table may set: the name of each part of the header and the status line.
STATUSLINE_KEYS = frozenset(STATUSLINE_NAMES)

#: Keys the ``[shell]`` table may set.
SHELL_KEYS = frozenset({"network"})

#: Keys the ``[harness]`` table may set.
HARNESS_KEYS = frozenset({"subagent", "subagent_max_iterations", "subagent_messaging", "todowrite", "jit", "use"})

#: Model calls one subagent may make for the task it was given. A child that is exploring or editing
#: a real codebase makes dozens (a search, a read, an edit, a re-read, for each file), and the framework's
#: own default of 18 ended such a task halfway with a half-finished report; this is a ceiling against a
#: child that never stops, not a target.
DEFAULT_SUBAGENT_MAX_ITERATIONS = 512

#: Where ZettCode's own skills live, searched after any ``[skills] roots`` and after the workspace's
#: own directory. The user-level fallback for every checkout.
DEFAULT_SKILL_ROOT = "~/.zettcode/skills"

#: The skills a workspace may ship, relative to it. Scanned for ``[skills] scope`` of ``workspace``
#: or ``both``, ahead of the user's own, so a project's version of a skill wins in that project.
WORKSPACE_SKILL_ROOT = ".zettcode/skills"

#: The same two places under the ``.agents`` directory that other coding agents share: ``~/.agents/skills`` for
#: the user and ``<workspace>/.agents/skills`` for a project. Each is scanned right after the ``.zettcode``
#: directory of its own scope, so a skill written for one of those tools is found with no copying, and a
#: ZettCode skill of the same name in the same scope still wins.
DEFAULT_AGENTS_SKILL_ROOT = "~/.agents/skills"
WORKSPACE_AGENTS_SKILL_ROOT = ".agents/skills"

#: The MCP server file a workspace may ship, relative to it. Read for ``[mcp] scope`` of
#: ``workspace`` or ``both``, and merged over the user's file by server name.
WORKSPACE_MCP_CONFIG = ".zettcode/mcp.json"

#: The same file under the shared ``.agents`` directory, for the workspace and for the user. Each is read right
#: after the ``.zettcode`` file of its own scope, so it only adds servers a ZettCode file does not name. The user's
#: is not read when ``[mcp] config`` names a file: whoever points at a team file means that file.
WORKSPACE_AGENTS_MCP_CONFIG = ".agents/mcp.json"
DEFAULT_AGENTS_MCP_CONFIG = "~/.agents/mcp.json"

#: API root of an Anthropic model whose entry names no ``base_url``. The
#: Messages API lives at the root itself, not under ``/v1``.
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"

#: The host of OpenAI's own API. An entry may leave ``base_url`` out or write this address out — both are the same
#: endpoint — and it is the one whose reasoning models refuse ``max_tokens`` for ``max_completion_tokens``.
OPENAI_HOST = "api.openai.com"

#: Routes a client appends to ``base_url`` itself. Writing one out is a common
#: reading of "the API address", and keeping it would double the path —
#: ``…/v1/messages/v1/messages``, which a gateway answers with 404 for a route it
#: does not serve — so the trailing route is removed and whatever comes before it
#: is kept as written.
CLIENT_ROUTES = ("/chat/completions", "/v1/messages", "/responses")

#: Tokens per model a request may carry before it is compacted, when the config
#: does not say otherwise; and the share of the trigger kept verbatim.
DEFAULT_CONTEXT_WINDOW = 128_000
DEFAULT_COMPACT_PERCENT = 80.0
KEEP_SHARE = 4

#: Tokens one reply may spend before the endpoint cuts it off, when the config does not say otherwise. The providers'
#: own defaults are much smaller — 4,096 on most chat endpoints, 16,384 on Anthropic — and a long answer hit that
#: limit, ended early, and cost the reader a `/continue` for what was one reply. Sixty-four thousand is under what
#: every current frontier model emits and over what a long answer needs, while still leaving a 128,000-token window
#: room for the request; an entry whose endpoint refuses a budget says so on its first request, where the fix is one
#: number in the file.
DEFAULT_MAX_TOKENS = 64_000

#: The sampling temperature a model may be given: 0 is the most deterministic. OpenAI-compatible endpoints take up to
#: 2; Anthropic's Messages API stops at 1, which is checked for an ``anthropic`` entry.
MAX_TEMPERATURE = 2.0
MAX_ANTHROPIC_TEMPERATURE = 1.0

#: The hosted search tool an entry gets when it switches ``web_search`` on and names no ``web_search_name``. The
#: type is the provider's own wire name, so it differs by API: Anthropic's carries a version, and DeepSeek's
#: Anthropic-compatible endpoint knows only the older one. Every other API is sent plain ``web_search``, which is what
#: OpenAI's Responses API and the gateways that copy it call it.
DEFAULT_WEB_SEARCH_NAME = "web_search"
DEFAULT_ANTHROPIC_WEB_SEARCH_NAME = "web_search_20260318"
DEFAULT_DEEPSEEK_ANTHROPIC_WEB_SEARCH_NAME = "web_search_20250305"

#: What is sent as the key of a model that has none: a local server (Ollama, LM Studio, vLLM) asks for no key, but
#: the clients that speak to it refuse to be built without one. A server that does want a key answers 401, which is
#: the message the reader needs.
KEYLESS_TOKEN = "none"

#: Conversation entries kept on screen before the oldest are dropped. The
#: session file keeps the whole tree, so this bounds scrollback, not history.
DEFAULT_TRANSCRIPT_MAX_ENTRIES = 1024

#: Rows one mouse-wheel event scrolls the transcript by: one, as Codex does, however fast they come.
DEFAULT_MOUSE_SCROLL_SPEED = 1.0

#: The fastest it may be set to: a notch of the wheel moves a page, and no more can be wanted.
MAX_MOUSE_SCROLL_SPEED = 20.0

#: What a path that needs a model is refused with on a machine that has none configured. One sentence for the
#: runtime, the SDK and the file editor, because the same state reached from three directions should read the same;
#: a shell that *paints* instead words its own (see invariant S23) — a first-run guide, not a refusal. The server
#: has a fourth wording, ``add one with POST /models``, because that is the instruction over HTTP.
NO_MODEL_REFUSAL = "No model is configured; add one with /config"

#: What a path that needs a model is refused with when one is available but none has been chosen — a plugin offers
#: models and the file lists none, so the instruction is the picker, not the file editor.
NO_MODEL_CHOSEN = "No model is chosen; pick one with /model"


@dataclass(frozen=True, slots=True)
class ModelConfig:
    """One configured model: what to call, where, with which token, over which API.

    Three request protocols are reachable from one entry. The default is an
    OpenAI-compatible chat-completions endpoint, which ``chat = true`` can also
    say outright; ``responses_api`` chooses the
    Responses protocol on such an endpoint; ``anthropic`` chooses Anthropic's
    Messages API, which is not OpenAI-compatible and is served by its own
    adapter. The three are alternatives, not layers.

    Attributes:
        model: Model id sent to the endpoint; must not be blank.
        token: Credential for the endpoint. May be empty: the entry then takes the key from
            ``OPENAI_API_KEY`` (``ANTHROPIC_API_KEY`` for an Anthropic model), and when there is none either, the
            model is called without one, as a local server wants.
        display_model: Name shown in the UI; ``None`` shows :attr:`model`.
        base_url: Address the client appends its route to; a trailing route the
            entry wrote out is dropped. ``None`` uses the client's default,
            which is the Anthropic address for an Anthropic model and the
            vendor's own for an OpenAI-compatible one.
        anthropic: Speak Anthropic's Messages API instead of an
            OpenAI-compatible one.
        responses_api: Use the Responses API rather than chat completions, on
            an OpenAI-compatible endpoint.
        chat: Say that the endpoint speaks chat completions. It is what an entry that sets neither of the other two
            already means; writing it makes the choice readable in the file and is refused beside either of them.
        multimodal: Whether the model accepts images as well as text.
        temperature: Sampling temperature sent with every request, from 0 (the most deterministic) to 2, or to 1 for
            an Anthropic model. ``None`` sends none, and the provider uses its own default.
        web_search: Let the provider search the web for the model. The search is hosted: the endpoint runs it and
            the model answers from the results, so ZettCode fetches nothing itself. DeepSeek is searched only over
            its Anthropic-compatible endpoint (``anthropic = true``); its chat endpoint is refused.
        web_search_name: The exact tool type the endpoint expects for that search, for a model whose provider names
            it differently. ``None`` takes :attr:`search_name`'s default for the API.
        context_window: Tokens the model can carry, which is what ``/context``
            measures against.
        compact_percent: Share of :attr:`context_window` at which a request is
            compacted, in percent.
        max_tokens: Tokens one reply may spend, sent as the request's output budget: ``max_tokens`` on a chat
            endpoint and on Anthropic's Messages API, ``max_output_tokens`` on the Responses API. ``0`` sends none,
            which leaves the endpoint's own default in force — the escape for a provider that refuses a budget,
            or counts the prompt against it. It is what stops an answer being cut off in the middle at the
            provider's default.
        reasoning_efforts: The reasoning levels this model accepts, cheapest first. The empty
            tuple, the default, means every level: a provider that cannot express one maps it
            onto its closest, which is what makes the default right for an endpoint whose
            support is unknown. An entry names the subset when the endpoint rejects the rest.
        provider: The name of the plugin host that offered this model, when it came from one; ``None`` for an entry
            the reader wrote. It is a record of where the entry came from, not something read to reach the host.
        token_env: The environment variable a plugin named for this model's token, when it was not set when the
            runtime was built; ``None`` when the entry carries its token, has no host to name one, or the variable
            was present. It is shown so a model that cannot work says which key is missing.
        system_prompt: Optional template replacing the built-in system prompt for this model. Blank uses the default.
        defer_loading: Load MCP tool definitions on demand through tool search.
    """

    model: str
    token: str = ""
    display_model: str | None = None
    base_url: str | None = None
    anthropic: bool = False
    responses_api: bool = False
    multimodal: bool = False
    context_window: int = DEFAULT_CONTEXT_WINDOW
    compact_percent: float = DEFAULT_COMPACT_PERCENT
    max_tokens: int = DEFAULT_MAX_TOKENS
    reasoning_efforts: tuple[ReasoningEffort, ...] = ()
    chat: bool = False
    temperature: float | None = None
    web_search: bool = False
    web_search_name: str | None = None
    provider: str | None = None
    token_env: str | None = None
    system_prompt: str | None = None
    defer_loading: bool = False

    def __post_init__(self) -> None:
        """Reject a model that cannot be called."""
        if self.token != self.token.strip():
            # Whitespace around a key is a paste that took the newline with it, never part of the key.
            object.__setattr__(self, "token", self.token.strip())
        if not self.model.strip():
            raise ValueError("Model cannot be empty")
        if self.anthropic and self.responses_api:
            raise ValueError(
                f"Model {self.model!r} cannot use both APIs: the Responses API is OpenAI-compatible only, "
                "so clear 'responses_api' or 'anthropic'"
            )
        if self.chat and (self.anthropic or self.responses_api):
            other = "anthropic" if self.anthropic else "responses_api"
            raise ValueError(
                f"Model {self.model!r} sets both 'chat' and {other!r}: they are alternatives, so keep one of them"
            )
        if self.defer_loading and not (self.anthropic or self.responses_api):
            raise ValueError(
                f"Model {self.model!r}: 'defer_loading' requires 'anthropic = true' or 'responses_api = true'; "
                "Chat Completions does not support it"
            )
        if self.temperature is not None:
            limit = MAX_ANTHROPIC_TEMPERATURE if self.anthropic else MAX_TEMPERATURE
            if isinstance(self.temperature, bool) or not 0.0 <= self.temperature <= limit:
                raise ValueError(
                    f"temperature must be from 0 to {limit:g} for model {self.model!r}, not {self.temperature!r}"
                )
        if self.web_search_name is not None:
            name = self.web_search_name.strip()
            object.__setattr__(self, "web_search_name", name or None)
        if self.web_search and self.deepseek and not self.anthropic:
            raise ValueError(
                f"Model {self.model!r} cannot search the web: DeepSeek serves web search only on its "
                "Anthropic-compatible endpoint, so set 'anthropic = true' with that base_url, or clear 'web_search'"
            )
        if self.base_url is not None:
            root = _without_client_route(self.base_url)
            if root != self.base_url:
                object.__setattr__(self, "base_url", root)
        if self.context_window < 1:
            raise ValueError(f"context_window must be positive for model {self.model!r}")
        if not 0 < self.compact_percent <= 100:
            raise ValueError(f"compact_percent must be between 0 and 100 for model {self.model!r}")
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int) or self.max_tokens < 0:
            raise ValueError(f"max_tokens must be 0 (the endpoint's own) or a positive number for model {self.model!r}")
        # Cheapest first, one of each: the order is the picker's rail, and a repeat would put two
        # nodes on one level.
        levels = tuple(sorted(set(self.reasoning_efforts), key=tuple(ReasoningEffort).index))
        if levels != self.reasoning_efforts:
            object.__setattr__(self, "reasoning_efforts", levels)

    @property
    def shown_name(self) -> str:
        """Return the name to display for the model."""
        return self.display_model or self.model

    @property
    def deepseek(self) -> bool:
        """Return whether this entry is a DeepSeek model, by its id or by the address it is served from."""
        return "deepseek" in self.model.lower() or "deepseek" in (self.base_url or "").lower()

    @property
    def search_name(self) -> str:
        """Return the hosted search tool type to send: the entry's own, or the default for its API."""
        if self.web_search_name:
            return self.web_search_name
        if not self.anthropic:
            return DEFAULT_WEB_SEARCH_NAME
        return DEFAULT_DEEPSEEK_ANTHROPIC_WEB_SEARCH_NAME if self.deepseek else DEFAULT_ANTHROPIC_WEB_SEARCH_NAME

    @property
    def can_search(self) -> bool:
        """Return whether the endpoint this entry names serves hosted web search at all.

        What a form shows as available: DeepSeek's chat endpoint does not, every other combination is left to the
        endpoint, since a gateway may serve what its vendor does not.
        """
        return not (self.deepseek and not self.anthropic)

    @property
    def api(self) -> Api:
        """Return which API this model speaks: ``anthropic``, ``responses``, or ``chat``.

        Named for the picker and for messages: the three are one model entry's
        whole choice of protocol, and a reader needs to see at a glance which
        one an entry they wrote actually selected.
        """
        if self.anthropic:
            return Api.ANTHROPIC
        return Api.RESPONSES if self.responses_api else Api.CHAT

    @property
    def efforts(self) -> tuple[ReasoningEffort, ...]:
        """Return the reasoning levels this model accepts, cheapest first.

        Every level when the entry names none: a provider maps one it cannot express onto its closest, so
        the widest choice is the honest default for an endpoint whose support the entry does not describe.
        """
        return self.reasoning_efforts or tuple(ReasoningEffort)

    def accepted_effort(self, level: ReasoningEffort) -> ReasoningEffort:
        """Return the level to send when ``level`` was asked for, moved to the nearest one that is accepted.

        A level the model does not take is moved, never refused: the levels are ordered, and the closest
        one is what a caller who asked for ``ultra`` on a model that stops at ``high`` means. A tie goes
        to the cheaper level, which is the one the endpoint is known to serve.

        Args:
            level: The level that was asked for.
        """
        accepted = self.efforts
        if level in accepted:
            return level
        order = tuple(ReasoningEffort)
        position = order.index(level)
        return min(accepted, key=lambda candidate: (abs(order.index(candidate) - position), order.index(candidate)))

    @property
    def compaction_max_tokens(self) -> int:
        """Return the estimated context size at which this model is compacted."""
        return max(1, round(self.context_window * self.compact_percent / 100))

    @property
    def compaction_keep_tokens(self) -> int:
        """Return the recent tokens a compaction keeps: the last quarter of the trigger."""
        return max(1, self.compaction_max_tokens // KEEP_SHARE)


@dataclass(frozen=True, slots=True)
class ZettCodeConfig:
    """All process-level settings needed to construct one coding runtime.

    Attributes:
        workspace: Directory the agent works in; must exist, and ``~`` is
            expanded before validation.
        store: Directory holding the JSONL session tree, one file per session;
            ``~`` is expanded. Set programmatically; it is not a TOML setting.
        models: Available models, in file order; the first is active at startup.
        theme_file: Optional TOML palette loaded on top of ``theme``.
        theme: Name of the palette to start in (``[ui] theme``): a built-in one, or a file of the reader's in
            ``themes_dir``. ``None`` follows the terminal's light or dark. A ``theme_file`` wins over it.
        themes_dir: Where the reader's own palettes are, one ``<name>.toml`` each.
        pet: Name of the pet to start with (``[ui] pet``): one the built-in plugin or another plugin offers.
            ``None`` is the default pet.
        pet_position: Where the pet stands, as the share of the free room it is at, left to right and top to
            bottom (``[ui] pet_position = [1.0, 0.5]``). Dragging the pet writes it, so the next start puts
            the pet back where it was left; ``None`` is the default place, the right edge halfway down.
        reasoning_effort: How much reasoning budget to request per turn.
        shell_approval: When the agent must ask before running a shell command.
        reduced_motion: Suppress decorative animation.
        parallel_tool_call: Let the agent issue tool calls in parallel.
        max_iterations: Tool-call rounds allowed in one turn.
        transcript_max_entries: Conversation entries the shell keeps on screen;
            older ones are dropped from the display while the session file
            keeps the whole tree.
        mouse_scroll_speed: Rows one mouse-wheel event scrolls the transcript
            by. A fraction is carried to the next event, so ``0.5`` is a row
            every second event and ``3`` is three rows a notch.
        tips: Show a small tip under the waiting row while a request runs.
        agents_md_enabled: Read the ``AGENTS.md`` files that apply to the
            workspace and give them to the model as project instructions.
        ask_user_enabled: Give the model the ``ask_user`` tool, which pauses a
            turn until the reader answers a question in the shell.
        skills_enabled: Discover local skills and advertise them to the model.
        skill_roots: Extra skill directories, searched before the directory :attr:`skills_scope`
            names; a relative entry is resolved against the workspace.
        skills_scope: Which of the workspace's ``.zettcode/skills`` and ``.agents/skills`` and the user's
            ``~/.zettcode/skills`` and ``~/.agents/skills`` to scan: ``"both"`` (the default) the project's first, so its version of
            a skill wins inside it; ``"workspace"`` the project's only, ``"global"`` the user's only.
        mcp_enabled: Load MCP servers from :attr:`mcp_config` and the workspace's ``.zettcode/mcp.json``.
        mcp_config: JSON file naming MCP servers; ``None`` uses ``~/.zettcode/mcp.json``.
        mcp_scope: Which MCP server files to read, with the same three words; ``"both"`` (the default)
            merges them, a server named in both taken from the workspace's file.
        self_compaction: Whether a session lets the model request compaction unless it says otherwise;
            the default a new session starts with; the terminal's ``/plugins`` switch writes it.
        statusline_hidden: The names of the header and status-line parts the reader switched off in the
            ``[statusline]`` table (``ctx = false``); see :mod:`zettcode.presenters.statusline`. Every part not named
            is shown.
        plugins_enabled: Load third-party plugins published under the
            ``zettcode.plugin`` entry-point group. The builtin rows always
            load, so switching this off leaves the shell looking the same.
        disabled_plugins: Entry-point names not to load when
            :attr:`plugins_enabled` is true; a way to switch off one plugin
            without uninstalling it. This is the configuration file's own
            ``[plugins] disable`` list; the names the older switch file adds are merged in by
            :attr:`off_names`, so a switch can tell the two apart.
        enabled_plugins: Entry-point names to load although the plugin itself says it is off by default
            (``Plugin.default_enabled``); this is the configuration file's ``[plugins] enable`` list. A switch that
            turns a plugin on writes it here as well as taking it out of ``disable``, so one press means the same
            for a plugin that is off until named and one that is on until dropped.
        plugin_settings: The ``[plugins.<name>]`` tables, by plugin name, exactly as written. A plugin declares
            what its own keys mean and what they default to (``ctx.settings``); the configuration only carries the
            reader's values, so a key no plugin knows is harmless and a plugin that ships later needs no change
            here.
        subagent_enabled: Offer the ``task`` tool, whose profiles run a child
            agent with its own context and session log.
        subagent_max_iterations: Model calls one such child may make for one task.
        subagent_messaging: Give the ``coding`` child ``list_sessions`` and ``send_message`` too. Off by default: a
            child works for one task of one session, and speaking to other sessions is that session's own business.
        todowrite_enabled: Offer the ``todo_write`` tool, whose list the shell
            shows in its plan panel. Off by default: a plan is a turn spent
            updating it, and not every session wants one.
        jit_harness: Start with the just-in-time harness on: the model may write small Python tools of its own
            and run them. On by default; what it writes runs in a child process of its own, and inside the shell's
            sandbox at every level below ``full``. ``[harness] jit = false`` (or the terminal's ``/plugins`` switch)
            turns it off for the next start.
        shell_network: Let a command that runs in the ``safe`` sandbox use the network. Off by default; ``[shell]
            network = true`` turns it on. ``full`` always has the network, and so does a machine with no sandbox.
        sessions_enabled: Register with the background session broker, so this session can be
            messaged by the others and message them: ``@name`` in the composer names a
            session for the model, and the ``send_message`` and ``list_sessions`` tools reach it.
        update_enabled: Ask PyPI, in the background, whether a newer release
            exists, and offer it on a later start.
        update_file: Where that check leaves what it found; one small JSON file.
        harness_dir: Where the just-in-time harness keeps each session's tools, one folder per session id. Directly
            under ``~/.zettcode`` by default, not inside the session store, so clearing sessions does not take them.
        harness_use: The name of a library harness (``zettcode harness``) that every session works in, in place of its
            own folder; empty by default. ``[harness] use`` sets it, and ``/harness use`` writes it.
        plugins_file: The older switch file. It is still read and merged with ``[plugins] disable``; a switch written
            now removes the name from it, so it cannot go on overriding the configuration.
        plugins_dir: Where single-file plugins live, one ``.py`` each; a file there is loaded at the next start
            instead of being installed into site-packages.
    """

    workspace: Path
    models: tuple[ModelConfig, ...]
    store: Path = DEFAULT_STORE
    theme_file: Path | None = None
    theme: str | None = None
    themes_dir: Path = DEFAULT_THEMES_DIR
    pet: str | None = None
    pet_position: tuple[float, float] | None = None
    icons: str = DEFAULT_ICONS
    inline_images: bool = True
    max_fps: float = DEFAULT_MAX_FPS
    cpu_budget: float = DEFAULT_CPU_BUDGET
    boost_cpu_budget: float = DEFAULT_BOOST_CPU_BUDGET
    animation_cpu_budget: float = DEFAULT_ANIMATION_CPU_BUDGET
    reasoning_effort: ReasoningEffort = ReasoningEffort.MEDIUM
    shell_approval: ShellApprovalMode = ShellApprovalMode.REVIEW
    reduced_motion: bool = False
    parallel_tool_call: bool = True
    max_iterations: int = 1024
    transcript_max_entries: int = DEFAULT_TRANSCRIPT_MAX_ENTRIES
    mouse_scroll_speed: float = DEFAULT_MOUSE_SCROLL_SPEED
    tips: bool = True
    tool_display: str = DEFAULT_TOOL_DISPLAY
    agents_md_enabled: bool = True
    ask_user_enabled: bool = True
    skills_enabled: bool = True
    skill_roots: tuple[Path, ...] = ()
    skills_scope: str = DEFAULT_SCOPE
    mcp_enabled: bool = True
    mcp_config: Path | None = None
    mcp_scope: str = DEFAULT_SCOPE
    self_compaction: bool = False
    statusline_hidden: tuple[str, ...] = ()
    plugins_enabled: bool = True
    disabled_plugins: tuple[str, ...] = ()
    #: Default-off plugins the reader asked to load; this is ``[plugins] enable``.
    enabled_plugins: tuple[str, ...] = ()
    #: The reader's own keys for a plugin, from its ``[plugins.<name>]`` table; the plugin supplies the defaults.
    plugin_settings: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    #: Raw top-level TOML tables (excluding ``[plugins]``) for plugins declaring ``table=`` settings.
    config_tables: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    subagent_enabled: bool = True
    subagent_max_iterations: int = DEFAULT_SUBAGENT_MAX_ITERATIONS
    subagent_messaging: bool = False
    todowrite_enabled: bool = False
    jit_harness: bool = True
    shell_network: bool = False
    sessions_enabled: bool = True
    im_send_back: bool = DEFAULT_IM_SEND_BACK
    update_enabled: bool = True
    update_file: Path = DEFAULT_UPDATE_FILE
    harness_dir: Path = DEFAULT_HARNESS_DIR
    #: The library harness every session works in (``[harness] use``); empty means each session's own.
    harness_use: str = ""
    #: Plugins the reader switched off from the shell; a JSON file, read at the next start.
    plugins_file: Path = DEFAULT_PLUGINS_FILE
    #: Single-file plugins: one ``.py`` each, loaded at the next start instead of being installed into site-packages.
    plugins_dir: Path = field(default_factory=plugins_dir)
    #: External foreground harnesses trusted to start turns from broker messages with normal vendor permissions.
    trusted_foreground_harnesses: tuple[str, ...] = DEFAULT_TRUSTED_FOREGROUND_HARNESSES
    #: User keybinding overrides from ``[keybinds]`` (action name -> canonical key id, or ``""`` for unbound).
    keybinds: Mapping[str, str] = field(default_factory=dict)
    #: Actions explicitly written as ``"none"`` (unbound), which suppresses their default aliases.
    keybinds_unbound: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        """Normalize the paths and reject settings that cannot build a runtime.

        No models is not refused here: the terminal starts on a machine that has never been set up, paints, and
        lets ``/config`` write the first entry, while :func:`load_config` still refuses a file with none for
        every caller that asked to (its default). What cannot build a runtime is the *build*, and the runtime
        says so from the one place that needs a model.
        """
        workspace = self.workspace.expanduser().resolve()
        store = self.store.expanduser().resolve()
        if not workspace.is_dir():
            raise ValueError(f"Workspace is not a directory: {workspace}")
        if self.max_iterations < 1:
            raise ValueError("max_iterations must be positive")
        if self.subagent_max_iterations < 1:
            raise ValueError("subagent_max_iterations must be positive")
        if self.transcript_max_entries < 1:
            raise ValueError("transcript_max_entries must be positive")
        if not 0 < self.mouse_scroll_speed <= MAX_MOUSE_SCROLL_SPEED:
            raise ValueError(f"mouse_scroll_speed must be greater than 0 and at most {MAX_MOUSE_SCROLL_SPEED:g}")
        if not 0 < self.max_fps <= MAX_FPS:
            raise ValueError(f"max_fps must be greater than 0 and at most {MAX_FPS:g}")
        if not 0 < self.cpu_budget <= 1.0:
            raise ValueError("cpu_budget must be greater than 0 and at most 1")
        if not 0 < self.boost_cpu_budget <= 1.0:
            raise ValueError("boost_cpu_budget must be greater than 0 and at most 1")
        if self.boost_cpu_budget < self.cpu_budget:
            object.__setattr__(self, "boost_cpu_budget", self.cpu_budget)
        if not 0 < self.animation_cpu_budget <= 1.0:
            raise ValueError("animation_cpu_budget must be greater than 0 and at most 1")
        if self.tool_display not in TOOL_DISPLAY_MODES:
            raise ValueError(f"tool_display must be one of {', '.join(sorted(TOOL_DISPLAY_MODES))}")
        if self.skills_scope not in SCOPES:
            raise ValueError(f"skills_scope must be one of {', '.join(sorted(SCOPES))}")
        if self.mcp_scope not in SCOPES:
            raise ValueError(f"mcp_scope must be one of {', '.join(sorted(SCOPES))}")
        if stray := [
            name for name in self.statusline_hidden if name not in STATUSLINE_KEYS and not name.startswith(TURN_PREFIX)
        ]:
            raise ValueError(f"statusline_hidden names no part: {', '.join(stray)}")
        object.__setattr__(
            self,
            "trusted_foreground_harnesses",
            _read_names(self.trusted_foreground_harnesses, "trusted_foreground_harnesses"),
        )
        if self.keybinds or self.keybinds_unbound:
            from .keybinds import KEYBIND_KEYS, is_explicit_unbind, normalize_keybind

            unbound = set(self.keybinds_unbound)
            normalized_kb: dict[str, str] = {}
            for kb_action, kb_val in self.keybinds.items():
                if not isinstance(kb_action, str) or kb_action not in KEYBIND_KEYS:
                    raise ValueError(
                        f"keybinds names unknown action {kb_action!r}; choose from {', '.join(sorted(KEYBIND_KEYS))}"
                    )
                if not isinstance(kb_val, str):
                    raise ValueError(f"keybinds[{kb_action!r}] must be a string")
                if is_explicit_unbind(kb_val):
                    unbound.add(kb_action)
                normalized_kb[kb_action] = normalize_keybind(kb_val)
            object.__setattr__(self, "keybinds", normalized_kb)
            object.__setattr__(self, "keybinds_unbound", frozenset(unbound))
        object.__setattr__(self, "workspace", workspace)
        object.__setattr__(self, "store", store)
        object.__setattr__(
            self,
            "skill_roots",
            tuple(_resolve_root(root, workspace) for root in self.skill_roots),
        )
        if self.theme_file is not None:
            object.__setattr__(self, "theme_file", self.theme_file.expanduser().resolve())
        if self.mcp_config is not None:
            object.__setattr__(self, "mcp_config", self.mcp_config.expanduser().resolve())
        object.__setattr__(self, "update_file", self.update_file.expanduser().resolve())
        object.__setattr__(self, "harness_dir", self.harness_dir.expanduser().resolve())
        object.__setattr__(self, "plugins_file", self.plugins_file.expanduser().resolve())
        object.__setattr__(self, "plugins_dir", self.plugins_dir.expanduser().resolve())
        object.__setattr__(self, "themes_dir", self.themes_dir.expanduser().resolve())

    def skill_search_roots(self) -> tuple[Path, ...]:
        """Return every skill directory to scan, most specific first.

        The configured roots come first so a run can point at a team directory or at a project-local
        one, then the directory :attr:`skills_scope` names: a project's skills ahead of the user's, so
        a name declared in both belongs to the project the reader is in. A name declared twice belongs
        to the earlier directory.
        """
        scope = self.skills_scope
        roots: list[Path] = list(self.skill_roots)
        if scope in ("workspace", "both"):
            roots.append(_resolve_root(WORKSPACE_SKILL_ROOT, self.workspace))
            roots.append(_resolve_root(WORKSPACE_AGENTS_SKILL_ROOT, self.workspace))
        if scope in ("global", "both"):
            roots.append(_resolve_root(DEFAULT_SKILL_ROOT, self.workspace))
            roots.append(_resolve_root(DEFAULT_AGENTS_SKILL_ROOT, self.workspace))
        # Ordered, one of each: a configured root may name the same directory a scope does.
        return tuple(dict.fromkeys(roots))

    def mcp_files(self) -> tuple[Path, ...]:
        """Return the MCP server files to read, the one that wins a server name first.

        The workspace's file comes first for the same reason its skills do, and a file ``[mcp] config``
        names replaces the user's own rather than joining it: a reader who points at a team file means
        that file.
        """
        scope = self.mcp_scope
        files: list[Path] = []
        if scope in ("workspace", "both"):
            files.append(_resolve_root(WORKSPACE_MCP_CONFIG, self.workspace))
            files.append(_resolve_root(WORKSPACE_AGENTS_MCP_CONFIG, self.workspace))
        if scope in ("global", "both"):
            files.append((self.mcp_config or Path(DEFAULT_MCP_CONFIG)).expanduser().resolve())
            if self.mcp_config is None:
                files.append(_resolve_root(DEFAULT_AGENTS_MCP_CONFIG, self.workspace))
        return tuple(dict.fromkeys(files))


def _default_theme_file() -> Path | None:
    """Return the conventional palette file when the user has created one."""
    return DEFAULT_THEME_FILE if DEFAULT_THEME_FILE.is_file() else None


def _without_client_route(base_url: str) -> str:
    """Return ``base_url`` without a trailing route the client appends itself.

    ``http://gw.test:8787/v1/messages`` is what a reader writes when they mean
    the Messages route, and the client adds that part; keeping it would send
    every request to ``…/v1/messages/v1/messages``, which a gateway answers with
    a 404 for a path it does not serve — a message about the request that gives
    no hint about the line of configuration behind it. Only the route goes: a
    prefix in front of it is part of where the API lives and stays. A value that
    is nothing but the route is left alone, having nothing in front of it to
    keep, so the request fails where the reader can see it.
    """
    stripped = base_url.rstrip("/")
    for route in CLIENT_ROUTES:
        prefix = stripped[: -len(route)]
        if stripped.endswith(route) and prefix:
            return prefix
    return base_url


def _typed(value: object, where: str, expected: type[T]) -> T:
    """Return one value, rejecting a wrong type with a located message."""
    if expected is int and isinstance(value, bool):
        raise ValueError(f"{where} must be int")
    if not isinstance(value, expected):
        raise ValueError(f"{where} must be {expected.__name__}")
    return value


def _number(value: object, where: str) -> float:
    """Return an int-or-float setting as a float, rejecting a bool and anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where} must be a number")
    return float(value)


def _read_boost_cpu_budget(ui: dict[str, object], cpu_budget: float, source: Path) -> float:
    """Return ``ui.boost_cpu_budget``, defaulting to ``max(DEFAULT_BOOST_CPU_BUDGET, cpu_budget)`` and rejecting lower explicit values."""
    if "boost_cpu_budget" not in ui:
        return max(DEFAULT_BOOST_CPU_BUDGET, cpu_budget)
    boost = _number(ui["boost_cpu_budget"], f"Config key 'ui.boost_cpu_budget' in {source}")
    if boost < cpu_budget:
        raise ValueError("boost_cpu_budget must be greater than or equal to cpu_budget")
    return boost


def _resolve_root(root: str | Path, workspace: Path) -> Path:
    """Return one configured directory: ``~`` expanded, a relative path against the workspace."""
    expanded = Path(root).expanduser()
    return (expanded if expanded.is_absolute() else workspace / expanded).resolve()


@overload
def _setting(data: dict[str, object], key: str, expected: type[T], default: T) -> T: ...


@overload
def _setting(data: dict[str, object], key: str, expected: type[T], default: None = None) -> T | None: ...


def _setting(data: dict[str, object], key: str, expected: type, default: object = None) -> object:
    """Return one model setting, rejecting a wrong type."""
    value = data.get(key, default)
    if value is None:
        return None
    return _typed(value, f"Config key {key!r}", expected)


def _entry_model(entry: dict[str, object], index: int, *, label: str | None = None) -> ModelConfig:
    """Build one model from a ``[[models]]`` table, rejecting unknown keys."""
    label = label or f"Config models[{index}]"
    unknown = sorted(set(entry) - MODEL_KEYS)
    if unknown:
        raise ValueError(f"Unknown config keys in {label}: {', '.join(unknown)}")
    model = entry.get("model")
    if model is None:
        raise ValueError(f"{label} is missing 'model'")
    anthropic = _setting(entry, "anthropic", bool, False)
    # The conventional variable for the API this entry speaks, so an Anthropic
    # model does not have to borrow a key named after OpenAI.
    variable = "ANTHROPIC_API_KEY" if anthropic else "OPENAI_API_KEY"
    token = entry.get("token") or os.getenv(variable, "")
    try:
        return ModelConfig(
            model=_typed(model, f"{label} key 'model'", str),
            token=_typed(token, f"{label} key 'token'", str),
            display_model=_setting(entry, "display_model", str, None),
            base_url=_setting(entry, "base_url", str, None),
            anthropic=anthropic,
            responses_api=_setting(entry, "responses_api", bool, False),
            defer_loading=_setting(entry, "defer_loading", bool, False),
            chat=_setting(entry, "chat", bool, False),
            multimodal=_setting(entry, "multimodal", bool, False),
            temperature=None
            if entry.get("temperature") is None
            else _number(entry["temperature"], f"{label} key 'temperature'"),
            web_search=_setting(entry, "web_search", bool, False),
            web_search_name=_setting(entry, "web_search_name", str, None),
            system_prompt=_setting(entry, "system_prompt", str, None),
            context_window=_typed(
                entry.get("context_window", DEFAULT_CONTEXT_WINDOW), f"{label} key 'context_window'", int
            ),
            compact_percent=_number(
                entry.get("compact_percent", DEFAULT_COMPACT_PERCENT), f"{label} key 'compact_percent'"
            ),
            max_tokens=_typed(entry.get("max_tokens", DEFAULT_MAX_TOKENS), f"{label} key 'max_tokens'", int),
            reasoning_efforts=_read_reasoning_efforts(
                entry.get("reasoning_efforts"), f"{label} key 'reasoning_efforts'"
            ),
        )
    except ValueError as error:
        # The same model id can be configured twice against different endpoints,
        # so which entry a rule refused has to be in the message.
        raise ValueError(f"{label}: {error}") from error


def model_from_entry(entry: dict[str, object], *, label: str = "The entry you are adding") -> ModelConfig:
    """Build one model through the same reader ``load_config`` uses, for a form validating its draft."""
    return _entry_model(entry, 1, label=label)


def _reject_shared_display_names(models: tuple[ModelConfig, ...], source: Path) -> None:
    """Refuse a configuration in which two models are shown by one name.

    The name a model is chosen by is the one the picker shows — ``display_model``, or the model's own id when it has
    none — and a session records it. Two entries under one name would make ``/model`` a guess, and the picker, the
    status line and the session's memory all name it, so it is refused while the file is read rather than when a
    reader first tries to use it.
    """
    seen: dict[str, int] = {}
    shared: list[str] = []
    for index, model in enumerate(models, start=1):
        name = model.shown_name
        if name in seen and name not in shared:
            shared.append(name)
        seen.setdefault(name, index)
    if shared:
        names = ", ".join(repr(name) for name in shared)
        raise ValueError(
            f"Two models share one name in {source}: {names}. A model is chosen by the name it is shown by, so give "
            "each entry its own display_model"
        )


def model_index(models: Sequence[ModelConfig], name: str) -> int | None:
    """Return the place of the configured model a name means, or ``None`` when no model has it.

    The name a reader sees — ``display_model``, or the model's own id — is looked for first, and the model's id only
    when no display name answers. Each step must find one entry: a display name two entries share is refused when the
    configuration is read, and an id two entries share is ambiguity this cannot resolve.

    Raises:
        ValueError: More than one model answers to the name.
    """
    shown = [index for index, model in enumerate(models) if model.shown_name == name]
    matches = shown or [index for index, model in enumerate(models) if model.model == name]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous model: {name}; use a unique display_model")
    return matches[0] if matches else None


def _read_models(raw: object, source: Path, *, required: bool = True) -> tuple[ModelConfig, ...]:
    """Build every configured model; ``required`` says whether a file that lists none is refused.

    The terminal asks for ``required=False``: a fresh machine has no models, and the shell can set one up from
    ``/config`` rather than refusing to start. What is left out is only the demand for one — an entry that is
    there and wrong is still refused here, because it would fail on the first request otherwise.
    """
    if raw is None or raw == []:
        if required:
            raise ValueError(f"No models configured in {source}; add at least one [[models]] entry")
        return ()
    if not isinstance(raw, list):
        raise ValueError("Config key 'models' must be an array of tables ([[models]])")
    if any(not isinstance(entry, dict) for entry in raw):
        raise ValueError("Config key 'models' must be an array of tables ([[models]])")
    models = [_entry_model(entry, index) for index, entry in enumerate(raw, start=1)]
    _reject_shared_display_names(tuple(models), source)
    return tuple(models)


def read_models(path: str | Path | None = None) -> tuple[ModelConfig, ...]:
    """Return the models a config file lists, and nothing else it holds.

    Unlike :func:`load_config`, no models is an answer (the file is new, or a program is being set up) and a
    missing file is an empty one. A model that is configured wrongly is still an error, because it would fail on
    the first request otherwise.

    Args:
        path: The file to read; ``$ZETTCODE_CONFIG`` or ``~/.zettcode/config.toml`` by default.

    Raises:
        ValueError: When the path exists and is not a file, or when what it holds cannot be read.
    """
    source = check_config_path(path)
    if not source.is_file():
        return ()
    try:
        data = tomllib.loads(source.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"Invalid config file {source}: {error}") from error
    return _read_models(data.get("models"), source, required=False)


def _read_table(raw: object, key: str, source: Path, allowed: frozenset[str]) -> dict[str, object]:
    """Return one optional config table, rejecting unknown keys and wrong shapes."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Config key {key!r} must be a table ([{key}])")
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"Unknown config keys in the [{key}] table of {source}: {', '.join(unknown)}")
    return raw


def _read_plugins(raw: object, source: Path) -> tuple[dict[str, object], dict[str, dict[str, object]]]:
    """Split the ``[plugins]`` table into its own keys and the settings of each plugin.

    ``[plugins]`` holds the switch (``enabled``, ``disable``) and, under any other name, a table of that plugin's own
    keys (``[plugins.recap] after_seconds = 180``). The configuration cannot know which plugins will be installed and
    which keys they read, so it keeps those values as written: a plugin declares their meaning and their default, and a
    table no plugin claims is harmless.

    Raises:
        ValueError: The table, a plugin's table, or a value in one is not what it must be.
    """
    if raw is None:
        return {}, {}
    if not isinstance(raw, dict):
        raise ValueError("Config key 'plugins' must be a table ([plugins])")
    own = {key: value for key, value in raw.items() if key in PLUGIN_KEYS}
    settings: dict[str, dict[str, object]] = {}
    for name, table in raw.items():
        if name in PLUGIN_KEYS:
            continue
        where = f"Config table '[plugins.{name}]' in {source}"
        if not isinstance(table, dict):
            raise ValueError(
                f"{where} must be a table for that plugin's settings (the [plugins] table itself takes "
                f"{', '.join(sorted(PLUGIN_KEYS))})"
            )
        values: dict[str, object] = {}
        for key, value in table.items():
            if isinstance(value, (dict, list)):
                raise ValueError(f"{where} key {key!r} must be a string, a number or a boolean")
            values[str(key)] = value
        settings[str(name)] = values
    return own, settings


def _read_reasoning_efforts(raw: object, where: str) -> tuple[ReasoningEffort, ...]:
    """Return the levels one model accepts, cheapest first; none written means every level."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(entry, str) for entry in raw):
        raise ValueError(f"{where} must be an array of level names")
    known = {level.value: level for level in ReasoningEffort}
    chosen: list[ReasoningEffort] = []
    for entry in raw:
        level = known.get(entry.strip().lower())
        if level is None:
            raise ValueError(f"{where} names {entry!r}, which is not one of {', '.join(known)}")
        chosen.append(level)
    if not chosen:
        raise ValueError(f"{where} must name at least one level, or be left out for all of them")
    return tuple(sorted(set(chosen), key=tuple(ReasoningEffort).index))


def _read_scope(raw: object, source: Path, table: str) -> str:
    """Return a ``[skills]``/``[mcp]`` scope, rejecting a word that names none of the three."""
    if raw is None:
        return DEFAULT_SCOPE
    if not isinstance(raw, str) or raw.strip().lower() not in SCOPES:
        words = ", ".join(sorted(SCOPES))
        raise ValueError(f"Config key '{table}.scope' in {source} must be one of {words}, not {raw!r}")
    return raw.strip().lower()


def _read_skill_roots(raw: object, source: Path) -> tuple[Path, ...]:
    """Return the extra skill directories, requiring strings in an array."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(entry, str) for entry in raw):
        raise ValueError(f"Config key 'skills.roots' in {source} must be an array of strings")
    return tuple(Path(entry) for entry in raw)


def _read_mcp_config(raw: object, source: Path) -> Path | None:
    """Return the MCP server file the config points at, if it points at one."""
    if raw is None:
        return None
    return Path(_typed(raw, f"Config key 'mcp.config' in {source}", str))


def read_disabled_plugins(path: Path | None = None) -> tuple[str, ...]:
    """Return the plugins the reader switched off with ``/plugins disable``, as that file records them.

    Read here, while the configuration is built, so everything downstream sees one list: the loaders never open a
    file of their own, and a test that builds its own config is unaffected by the machine it runs on. A file that is
    missing, unreadable or not a list of names disables nothing.
    """
    target = path if path is not None else DEFAULT_PLUGINS_FILE
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    names = raw.get("disabled") if isinstance(raw, dict) else None
    if not isinstance(names, list):
        return ()
    return tuple(name.strip() for name in names if isinstance(name, str) and name.strip())


def _read_plugin_names(raw: object, source: Path, key: str) -> tuple[str, ...]:
    """Return the entry-point names a ``[plugins]`` list holds, validating the shape."""
    if raw is None:
        return ()
    return _read_names(raw, f"Config key 'plugins.{key}' in {source}")


def _read_names(raw: object, where: str) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)) or any(not isinstance(entry, str) or not entry.strip() for entry in raw):
        raise ValueError(f"{where} must be an array of non-empty strings")
    return tuple(entry.strip() for entry in raw)


def read_plugins_table(
    raw: object, source: Path
) -> tuple[bool, tuple[str, ...], tuple[str, ...], dict[str, dict[str, object]]]:
    """Return ``[plugins]`` as ``(enabled, disable, enable, settings)``: the one reading of that table.

    The configuration and ``zettcode plugin`` both need it, and the second must not build the whole settings object
    (that insists on a model). They used to each write the rules down, and the copies drifted: the command refused a
    ``[plugins.recap]`` table the configuration accepts. Both call this now, so a file one reads, the other reads.

    Args:
        raw: What the file holds under ``plugins``; ``None`` when it has no such table.
        source: The file, for messages.

    Returns:
        Whether installed plugins load at all, the entry-point names left out, the default-off names asked for, and
        each plugin's own settings table by name.

    Raises:
        ValueError: The table, a plugin's table, or a value in one is not what it must be.
    """
    own, settings = _read_plugins(raw, source)
    enabled = _typed(own.get("enabled", True), f"Config key 'plugins.enabled' in {source}", bool)
    return (
        enabled,
        _read_plugin_names(own.get("disable"), source, "disable"),
        _read_plugin_names(own.get("enable"), source, "enable"),
        settings,
    )


def _read_theme_name(raw: object, source: Path) -> str | None:
    """Return the palette name ``[ui] theme`` asks for, rejecting what could not be typed after ``/theme``."""
    return _read_word(raw, "ui.theme", "a palette name", source)


def _read_icons(raw: object, source: Path) -> str:
    """Return the icon set name ``[ui] icons`` asks for (``"nerd"`` or ``"unicode"``)."""
    if raw is None:
        return DEFAULT_ICONS
    word = _read_word(raw, "ui.icons", "'nerd' or 'unicode'", source)
    assert word is not None
    cleaned = word.lower()
    if cleaned not in ICON_SETS:
        choices = " or ".join(f"'{name}'" for name in sorted(ICON_SETS))
        raise ValueError(f"Config key 'ui.icons' in {source} must be {choices}, not {raw!r}")
    return cleaned


def _read_word(raw: object, key: str, what: str, source: Path) -> str | None:
    """Return a name the reader typed into the config, rejecting what could not be typed after its command."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip() or any(character.isspace() for character in raw.strip()):
        raise ValueError(f"Config key '{key}' in {source} must be {what} without spaces")
    return raw.strip()


def _read_pet_position(raw: object, source: Path) -> tuple[float, float] | None:
    """Return where the pet was left, as two shares from 0 to 1, or ``None`` when the file says nothing."""
    if raw is None:
        return None
    shares = raw if isinstance(raw, list) and len(raw) == 2 else None
    if shares is None or any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in shares):
        raise ValueError(f"Config key 'ui.pet_position' in {source} must be two numbers from 0 to 1: [across, down]")
    across, down = float(shares[0]), float(shares[1])
    if not (0.0 <= across <= 1.0 and 0.0 <= down <= 1.0):
        raise ValueError(f"Config key 'ui.pet_position' in {source} must be two numbers from 0 to 1: [across, down]")
    return across, down


def load_config(
    workspace: str | Path,
    *,
    path: str | Path | None = None,
    reduced_motion_default: bool = False,
    require_models: bool = True,
) -> ZettCodeConfig:
    """Build the runtime settings from the config file, falling back to defaults.

    Args:
        workspace: Directory the agent works in; the one value still passed on
            the command line.
        path: Config file to read; ``None`` uses ``$ZETTCODE_CONFIG`` or
            ``~/.zettcode/config.toml``.
        reduced_motion_default: Value for ``reduced_motion`` when the file does
            not set it; the caller passes the terminal/environment detection.
        require_models: Refuse a file that lists no models. The terminal passes
            ``False``, so a machine that has never been set up reaches the shell
            and its ``/config`` instead of an error; everything that has to run a
            request still refuses to.

    Raises:
        ValueError: For a path that is not a file, an unreadable file, an unknown
            key, a wrong type, or a missing model when one is required.
    """
    source = check_config_path(path)
    data: dict[str, object] = {}
    if source.is_file():
        try:
            data = tomllib.loads(source.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"Invalid config file {source}: {error}") from error
        unknown = sorted(k for k in set(data) - CONFIGURABLE if not isinstance(data.get(k), dict))
        if unknown:
            raise ValueError(f"Unknown config keys in {source}: {', '.join(unknown)}")

    agents_md = _read_table(data.get("agents_md"), "agents_md", source, AGENTS_MD_KEYS)
    ask_user = _read_table(data.get("ask_user"), "ask_user", source, ASK_USER_KEYS)
    skills = _read_table(data.get("skills"), "skills", source, SKILL_KEYS)
    mcp = _read_table(data.get("mcp"), "mcp", source, MCP_KEYS)
    plugins_enabled, disabled_plugins, enabled_plugins, plugin_settings = read_plugins_table(
        data.get("plugins"), source
    )
    transcript = _read_table(data.get("transcript"), "transcript", source, TRANSCRIPT_KEYS)
    update = _read_table(data.get("update"), "update", source, UPDATE_KEYS)
    harness = _read_table(data.get("harness"), "harness", source, HARNESS_KEYS)
    shell = _read_table(data.get("shell"), "shell", source, SHELL_KEYS)
    compaction = _read_table(data.get("compaction"), "compaction", source, COMPACTION_KEYS)
    sessions = _read_table(data.get("sessions"), "sessions", source, SESSIONS_KEYS)
    im = _read_table(data.get("im"), "im", source, IM_KEYS)
    ui = _read_table(data.get("ui"), "ui", source, UI_KEYS)
    raw_statusline = data.get("statusline")
    # An item of the request line may be added by a plugin, which the config cannot know yet; its key is a switch
    # all the same, so any key with the prefix is taken, and one no plugin has is harmless.
    extra_parts = (
        frozenset(key for key in raw_statusline if isinstance(key, str) and key.startswith(TURN_PREFIX))
        if isinstance(raw_statusline, dict)
        else frozenset()
    )
    statusline = _read_table(raw_statusline, "statusline", source, STATUSLINE_KEYS | extra_parts)
    raw_keybinds = _read_table(data.get("keybinds"), "keybinds", source, KEYBIND_KEYS)
    keybinds: dict[str, str] = {}
    keybinds_unbound: set[str] = set()
    for action, raw_key in raw_keybinds.items():
        text_key = _typed(raw_key, f"Config key 'keybinds.{action}' in {source}", str)
        try:
            keybinds[action] = normalize_keybind(text_key)
        except ValueError as error:
            raise ValueError(f"Config key 'keybinds.{action}' in {source}: {error}") from error
        if is_explicit_unbind(text_key):
            keybinds_unbound.add(action)

    return ZettCodeConfig(
        workspace=Path(workspace),
        models=_read_models(data.get("models"), source, required=require_models),
        theme_file=_default_theme_file(),
        theme=_read_theme_name(ui.get("theme"), source),
        pet=_read_word(ui.get("pet"), "ui.pet", "a pet name", source),
        pet_position=_read_pet_position(ui.get("pet_position"), source),
        icons=_read_icons(ui.get("icons"), source),
        inline_images=_typed(ui.get("inline_images", True), f"Config key 'ui.inline_images' in {source}", bool),
        max_fps=_number(ui.get("max_fps", DEFAULT_MAX_FPS), f"Config key 'ui.max_fps' in {source}"),
        cpu_budget=(
            cpu_budget_val := _number(
                ui.get("cpu_budget", DEFAULT_CPU_BUDGET), f"Config key 'ui.cpu_budget' in {source}"
            )
        ),
        boost_cpu_budget=_read_boost_cpu_budget(ui, cpu_budget_val, source),
        animation_cpu_budget=_number(
            ui.get("animation_cpu_budget", DEFAULT_ANIMATION_CPU_BUDGET),
            f"Config key 'ui.animation_cpu_budget' in {source}",
        ),
        reduced_motion=reduced_motion_default,
        transcript_max_entries=_typed(
            transcript.get("max_entries", DEFAULT_TRANSCRIPT_MAX_ENTRIES),
            f"Config key 'transcript.max_entries' in {source}",
            int,
        ),
        mouse_scroll_speed=_number(
            transcript.get("mouse_scroll_speed", DEFAULT_MOUSE_SCROLL_SPEED),
            f"Config key 'transcript.mouse_scroll_speed' in {source}",
        ),
        tips=bool(_setting(transcript, "tips", bool, True)),
        tool_display=_typed(
            transcript.get("tool_display", DEFAULT_TOOL_DISPLAY),
            f"Config key 'transcript.tool_display' in {source}",
            str,
        ),
        agents_md_enabled=bool(_setting(agents_md, "enabled", bool, True)),
        ask_user_enabled=bool(_setting(ask_user, "enabled", bool, True)),
        skills_enabled=bool(_setting(skills, "enabled", bool, True)),
        skill_roots=_read_skill_roots(skills.get("roots"), source),
        skills_scope=_read_scope(skills.get("scope"), source, "skills"),
        mcp_enabled=bool(_setting(mcp, "enabled", bool, True)),
        mcp_config=_read_mcp_config(mcp.get("config"), source),
        mcp_scope=_read_scope(mcp.get("scope"), source, "mcp"),
        self_compaction=bool(_setting(compaction, "self", bool, False)),
        statusline_hidden=tuple(
            name
            for name in (*STATUSLINE_NAMES, *sorted(extra_parts - STATUSLINE_KEYS))
            if not _typed(
                statusline.get(name, name not in OFF_BY_DEFAULT), f"Config key 'statusline.{name}' in {source}", bool
            )
        ),
        plugins_enabled=plugins_enabled,
        # The configuration file's own list. The legacy switch file's names are read where they are needed
        # (`zettcode.engine.plugins.switches`), so a switch can tell which list it may write.
        disabled_plugins=disabled_plugins,
        enabled_plugins=enabled_plugins,
        plugin_settings=plugin_settings,
        config_tables={
            name: dict(table) for name, table in data.items() if name != "plugins" and isinstance(table, dict)
        },
        subagent_enabled=bool(_setting(harness, "subagent", bool, True)),
        subagent_max_iterations=_typed(
            harness.get("subagent_max_iterations", DEFAULT_SUBAGENT_MAX_ITERATIONS),
            f"Config key 'harness.subagent_max_iterations' in {source}",
            int,
        ),
        subagent_messaging=bool(_setting(harness, "subagent_messaging", bool, False)),
        todowrite_enabled=bool(_setting(harness, "todowrite", bool, False)),
        jit_harness=bool(_setting(harness, "jit", bool, True)),
        harness_use=str(_setting(harness, "use", str, "")).strip(),
        shell_network=bool(_setting(shell, "network", bool, False)),
        sessions_enabled=bool(_setting(sessions, "enabled", bool, True)),
        im_send_back=bool(_setting(im, "send_back", bool, DEFAULT_IM_SEND_BACK)),
        trusted_foreground_harnesses=_read_names(
            sessions.get("trusted_foreground_harnesses", list(DEFAULT_TRUSTED_FOREGROUND_HARNESSES)),
            f"Config key 'sessions.trusted_foreground_harnesses' in {source}",
        ),
        update_enabled=bool(_setting(update, "enabled", bool, True)),
        keybinds=keybinds,
        keybinds_unbound=frozenset(keybinds_unbound),
    )
