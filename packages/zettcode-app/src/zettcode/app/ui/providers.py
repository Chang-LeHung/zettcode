"""``/config``: add, change and remove the models in the config file from inside the shell.

The pages are the shell's usual ones — a list to choose from, a form to fill in — stacked one after another; this
module is the order they come in. Each step replaces the page before it, Escape on any step abandons the whole thing,
and nothing is written until the last answer is in. What is written is decided by :mod:`.config_form` and
:mod:`zettcode.config_edit`; what this module adds is only the sequence and the sentence the reader is left with.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import replace as dataclass_replace
from typing import TYPE_CHECKING, TypeAlias, cast

from zettcode._compat import tomllib
from zettcode.config import (
    DEFAULT_COMPACT_PERCENT,
    DEFAULT_CONTEXT_WINDOW,
    MAX_FPS,
    MAX_MOUSE_SCROLL_SPEED,
    ZettCodeConfig,
    load_config,
    model_from_entry,
)
from zettcode.config_edit import (
    ConfigEditError,
    set_boolean,
    set_number,
    set_plugin_setting,
    set_string,
    toml_key_segment,
    write_text_atomically,
)
from zettcode.plugin_api import PluginSettings, PluginSettingSpec, SettingDescriptor
from zettcode.plugin_api.presenters import ToolDisplayMode
from zettcode.presenters.text import compact_path
from zettcode.providers import API_FLAG_KEYS, Api, check_url
from zettcode.sdk.errors import ConfigurationError
from zettcode.tui import SEPARATOR, ListItem, ListPage, Screen, Widget
from zettcode.tui.icons import icons_named
from zettcode.tui.render import set_inline_images_enabled

from ..agent.conversation.tips import TipDeck
from .config_form import (
    Draft,
    coerce_setting_value,
    describe,
    entry_for,
    format_setting_preview,
    format_table_header,
    limits_text,
    parse_add,
    parse_percent,
    parse_temperature,
    parse_tokens,
    read_toml_setting,
    whole_if_whole,
)
from .shell import PAGE_SCREEN, ShellState
from .widgets import (
    CONFIG_PANEL_ROWS,
    ConfigTabsPage,
    Field,
    FormPage,
    ModelSettingsPage,
    bottom_panel,
    form_rows,
    model_settings_rows,
)
from .widgets.model_settings_page import Action, Answer, Setting

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.types import ModelInfo

#: Rows the list pages take: the title, a blank, up to eight rows, the keys.
LIST_ROWS = 13

#: Columns the file's path may take under the title; a longer one keeps its end, where the name is.
SUBTITLE_COLUMNS = 70

#: Scalar value accepted by a plugin setting (matches ``zettcode.engine.plugins.settings.Value``).
_PluginValue: TypeAlias = bool | int | float | str

#: ``(table, key)`` pairs already surfaced on the Display, Agent, or Features tabs so built-in
#: ``Plugin.setting`` switches are not duplicated in the Plugins tab.
_CORE_CONFIG_KEYS: frozenset[tuple[str, str]] = frozenset(
    {
        ("ui", "inline_images"),
        ("ui", "icons"),
        ("ui", "max_fps"),
        ("ui", "cpu_budget"),
        ("ui", "boost_cpu_budget"),
        ("ui", "animation_cpu_budget"),
        ("transcript", "tool_display"),
        ("transcript", "max_entries"),
        ("transcript", "mouse_scroll_speed"),
        ("transcript", "tips"),
        ("harness", "subagent"),
        ("harness", "subagent_max_iterations"),
        ("harness", "subagent_messaging"),
        ("harness", "jit"),
        ("harness", "todowrite"),
        ("compaction", "self"),
        ("shell", "network"),
        ("agents_md", "enabled"),
        ("ask_user", "enabled"),
        ("skills", "enabled"),
        ("skills", "scope"),
        ("mcp", "enabled"),
        ("mcp", "scope"),
        ("sessions", "enabled"),
        ("plugins", "enabled"),
        ("update", "enabled"),
    }
)


class _Refused(Exception):
    """A change the file would not take, and the row of the panel that has to be corrected for it to be."""

    def __init__(self, key: str, reason: str) -> None:
        """Hold the key of the row (empty when it is none) and the sentence that says what is wrong."""
        super().__init__(reason)
        self.key = key
        self.reason = reason


class ConfigMixin(ShellState):
    """Walk the reader through changing the models, and apply the result to the running session."""

    # -- showing a page ------------------------------------------------------------------
    def _config_show(self, page: Widget, *, rows: int, replace: bool) -> None:
        """Put one step of the flow on screen, in place of the one before it when there is one."""
        if replace:
            self.app.pop_screen()
        self.app.push_screen(Screen(bottom_panel(page, rows=rows), name=PAGE_SCREEN, modal=True))
        self.app.request_layout()

    def _config_end(self, message: str | None = None, *, error: bool = False) -> None:
        """Close the flow and say how it ended."""
        self.close_page()
        if message:
            (self.transcript.error if error else self.transcript.notice)(message)
        self.app.invalidate()

    def _config_failed(self, error: Exception) -> None:
        """Close the flow on a refusal; the file was not touched."""
        self._config_end(f"/config: {error}", error=True)

    # -- the first page ------------------------------------------------------------------
    def _current_file_config(self) -> ZettCodeConfig:
        """Read the current file-backed settings, caching by ``(path, mtime_ns, size)``."""
        cfg = self.agent.runtime.config
        try:
            config_file = self.client.config_file
            st = config_file.stat()
            stamp = (str(config_file), str(self.client.workspace), st.st_mtime_ns, st.st_size)
            cached = getattr(self, "_cached_file_config", None)
            if cached is not None and cached[0] == stamp:
                return cached[1]
            loaded = load_config(self.client.workspace, path=config_file, require_models=False)
            self._cached_file_config = (stamp, loaded)
            return loaded
        except (OSError, ValueError):
            pass
        return cfg

    def config_page(self, *, active_tab: str = "models") -> Widget:
        """Return the tabbed ``/config`` overlay: Models, Display, Agent, Features, and Plugins.

        Tab 1 (``Models``) hosts the model ``ListPage`` read directly from the config file so
        existing keyboard flows and tests work identically; Tabs 2–4 edit display, agent, and
        feature settings; Tab 5 (``Plugins``) discovers every loaded plugin's declared settings
        (``ctx.settings.declare(...)``) so any built-in or third-party plugin can be configured here.
        """
        entries = self.client.model_entries()
        subtitle = compact_path(self.client.config_file, limit=SUBTITLE_COLUMNS)
        digits = len(str(len(entries)))
        rows = [
            ListItem(
                index,
                f"{index + 1:>{digits}}. {model.name}{' (current)' if model.active else ''}",
                f"{model.model} {SEPARATOR} {model.api} {SEPARATOR} {model.base_url or 'default address'}",
            )
            for index, (model, _) in enumerate(entries)
        ]
        rows.append(ListItem(None, "+ Add a model", "choose the API, then the model"))
        models_page = ListPage(
            rows,
            title="Models",
            subtitle=subtitle,
            on_select=self._config_chosen,
            on_cancel=self.close_page,
        )

        cfg = self._current_file_config()
        display_page = self._build_display_settings_page(cfg)
        agent_page = self._build_agent_settings_page(cfg)
        features_page = self._build_features_settings_page(cfg)
        plugins_page = self._build_plugins_list_page(cfg, subtitle=subtitle)

        tabs = (
            ("models", "Models", models_page),
            ("display", "Display", display_page),
            ("agent", "Agent", agent_page),
            ("features", "Features", features_page),
            ("plugins", "Plugins", plugins_page),
        )
        active_idx = next((idx for idx, (key, _, _) in enumerate(tabs) if key == active_tab), 0)
        container = ConfigTabsPage(tabs, active=active_idx, on_cancel=self.close_page)
        return bottom_panel(container, rows=CONFIG_PANEL_ROWS)

    def _build_display_settings_page(self, cfg: ZettCodeConfig) -> ModelSettingsPage:
        """Build the Display tab: inline images, icons, tool display, max entries, scroll speed, tips."""
        icon_words = ("nerd", "unicode")
        tool_words = ("detailed", "compact")

        def _format_budget_pct(ratio: float) -> str:
            pct = ratio * 100.0
            if pct >= 1e-4:
                return f"{pct:.6f}".rstrip("0").rstrip(".")
            return f"{pct:g}"

        settings = (
            Setting(
                "inline_images",
                "Inline images",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.inline_images else 0,
                hint="Show terminal image previews for Read and attached photos (applies immediately).",
            ),
            Setting(
                "icons",
                "Icon set",
                kind="choice",
                words=icon_words,
                value=icon_words.index(cfg.icons) if cfg.icons in icon_words else 0,
                hint="Glyph set used across the shell and sidebar (applies immediately).",
            ),
            Setting(
                "tool_display",
                "Tool display",
                kind="choice",
                words=tool_words,
                value=tool_words.index(cfg.tool_display) if cfg.tool_display in tool_words else 0,
                hint="Default tool layout in the transcript; Ctrl+O toggles at any time.",
            ),
            Setting(
                "transcript_max_entries",
                "Max entries",
                initial=str(cfg.transcript_max_entries),
                placeholder="1024",
                hint="Maximum conversation entries kept on screen (positive integer; applies immediately).",
                required=True,
            ),
            Setting(
                "mouse_scroll_speed",
                "Scroll speed",
                initial=str(whole_if_whole(cfg.mouse_scroll_speed)),
                placeholder="1",
                hint=f"Rows scrolled per mouse-wheel notch (greater than 0, up to {whole_if_whole(MAX_MOUSE_SCROLL_SPEED)}).",
                required=True,
            ),
            Setting(
                "tips",
                "Waiting tips",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.tips else 0,
                hint="Show a short tip below the waiting row while a request runs.",
            ),
            Setting(
                "max_fps",
                "Max FPS",
                initial=str(whole_if_whole(cfg.max_fps)),
                placeholder="60",
                hint=f"Maximum terminal refresh rate in frames per second (up to {whole_if_whole(MAX_FPS)}; applies immediately).",
                required=True,
            ),
            Setting(
                "cpu_budget",
                "CPU budget",
                initial=_format_budget_pct(cfg.cpu_budget),
                placeholder="50",
                hint="Base render CPU share % before throttling (1-100; default 50%; applies immediately).",
                required=True,
            ),
            Setting(
                "boost_cpu_budget",
                "Boost CPU %",
                initial=_format_budget_pct(cfg.boost_cpu_budget),
                placeholder="80",
                hint="Adaptive upper render CPU share % when recent frames lag (>= CPU budget, up to 100; default 80%).",
                required=True,
            ),
            Setting(
                "animation_cpu_budget",
                "Anim CPU %",
                initial=_format_budget_pct(cfg.animation_cpu_budget),
                placeholder="25",
                hint="Animation-only render CPU share % (1-100; default 25%; applies immediately).",
                required=True,
            ),
        )
        return ModelSettingsPage(
            "Display settings",
            settings,
            (Action("save", "Save display settings", "write to config.toml and apply immediately", saves=True),),
            on_save=lambda answers: self._save_display_settings(cfg, answers),
            on_action=lambda _action, answers: self._save_display_settings(cfg, answers),
            on_cancel=self.close_page,
        )

    def _build_agent_settings_page(self, cfg: ZettCodeConfig) -> ModelSettingsPage:
        """Build the Agent tab: subagent limits, JIT harness, todo tool, self compaction, shell network."""
        settings = (
            Setting(
                "subagent_enabled",
                "Subagents",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.subagent_enabled else 0,
                hint="Allow spawning child coding subagents via the task tool (takes effect on next session).",
            ),
            Setting(
                "subagent_max_iterations",
                "Subagent turns",
                initial=str(cfg.subagent_max_iterations),
                placeholder="512",
                hint="Maximum model calls one child subagent may make per task (positive integer).",
                required=True,
            ),
            Setting(
                "subagent_messaging",
                "Subagent msg",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.subagent_messaging else 0,
                hint="Let child subagents message sibling sessions via the broker.",
            ),
            Setting(
                "jit_harness",
                "JIT harness",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.jit_harness else 0,
                hint="Allow the model to write and run workspace Python helper tools.",
            ),
            Setting(
                "todowrite_enabled",
                "Todo tool",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.todowrite_enabled else 0,
                hint="Expose todo_write for in-turn task checklists.",
            ),
            Setting(
                "self_compaction",
                "Self compact",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.self_compaction else 0,
                hint="Allow the model to trigger context compaction itself when needed.",
            ),
            Setting(
                "shell_network",
                "Safe network",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.shell_network else 0,
                hint="Allow commands in the safe shell sandbox to use the network.",
            ),
        )
        return ModelSettingsPage(
            "Agent settings",
            settings,
            (Action("save", "Save agent settings", "write to config.toml", saves=True),),
            on_save=lambda answers: self._save_agent_settings(cfg, answers),
            on_action=lambda _action, answers: self._save_agent_settings(cfg, answers),
            on_cancel=self.close_page,
        )

    def _build_features_settings_page(self, cfg: ZettCodeConfig) -> ModelSettingsPage:
        """Build the Features tab: AGENTS.md, ask_user, skills, MCP, sessions broker, plugins, updates."""
        scope_words = ("both", "workspace", "global")
        settings = (
            Setting(
                "agents_md_enabled",
                "AGENTS.md",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.agents_md_enabled else 0,
                hint="Automatically read project AGENTS.md instructions for the model.",
            ),
            Setting(
                "ask_user_enabled",
                "Ask user tool",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.ask_user_enabled else 0,
                hint="Let the model pause and ask clarifying questions in the shell.",
            ),
            Setting(
                "skills_enabled",
                "Skills",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.skills_enabled else 0,
                hint="Discover local and workspace skills and advertise them to the model.",
            ),
            Setting(
                "skills_scope",
                "Skills scope",
                kind="choice",
                words=scope_words,
                value=scope_words.index(cfg.skills_scope) if cfg.skills_scope in scope_words else 0,
                hint="Scan both global & workspace skills, workspace only, or global only.",
            ),
            Setting(
                "mcp_enabled",
                "MCP servers",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.mcp_enabled else 0,
                hint="Load configured Model Context Protocol servers.",
            ),
            Setting(
                "mcp_scope",
                "MCP scope",
                kind="choice",
                words=scope_words,
                value=scope_words.index(cfg.mcp_scope) if cfg.mcp_scope in scope_words else 0,
                hint="Read both global & workspace MCP configs, workspace only, or global only.",
            ),
            Setting(
                "sessions_enabled",
                "Session broker",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.sessions_enabled else 0,
                hint="Register with the background session broker for @mentions and /hub.",
            ),
            Setting(
                "im_send_back",
                "IM auto-reply",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.im_send_back else 0,
                hint="Default IM auto-reply (send_back) for Bots; per-connection /connect policy can override.",
            ),
            Setting(
                "plugins_enabled",
                "Plugins",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.plugins_enabled else 0,
                hint="Load third-party plugins from entry points and ~/.zettcode/plugins.",
            ),
            Setting(
                "update_enabled",
                "Update checks",
                kind="switch",
                words=("off", "on"),
                value=1 if cfg.update_enabled else 0,
                hint="Check PyPI in the background for newer ZettCode releases.",
            ),
        )
        return ModelSettingsPage(
            "Feature settings",
            settings,
            (Action("save", "Save feature settings", "write to config.toml", saves=True),),
            on_save=lambda answers: self._save_features_settings(cfg, answers),
            on_action=lambda _action, answers: self._save_features_settings(cfg, answers),
            on_cancel=self.close_page,
        )

    def _write_config_edits(self, edits: list[tuple[str, str, str, object]], *, label: str) -> tuple[str, str] | None:
        """Apply ``(kind, table, key, value)`` edits atomically to ``config.toml``."""
        if not edits:
            return None
        path = self.client.config_file
        try:
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            updated = text
            for kind, table, key, value in edits:
                if kind == "bool":
                    updated = set_boolean(updated, table, key, bool(value), where=path, command="/config")
                elif kind == "str":
                    updated = set_string(updated, table, key, str(value), where=path, command="/config")
                elif kind == "num":
                    assert isinstance(value, (int, float)) and not isinstance(value, bool)
                    updated = set_number(updated, table, key, value, where=path, command="/config")
            write_text_atomically(path, updated)
        except (OSError, ConfigEditError) as error:
            return "", f"Could not save {label} settings: {error}"
        return None

    def _save_display_settings(self, previous: ZettCodeConfig, answers: dict[str, Answer]) -> tuple[str, str] | None:
        """Validate, persist, and immediately apply Display settings."""
        raw_max = str(answers.get("transcript_max_entries", "")).replace(",", "").strip()
        try:
            max_entries = int(raw_max)
        except ValueError:
            return "transcript_max_entries", "max entries must be a positive whole number"
        if max_entries < 1:
            return "transcript_max_entries", "max entries must be at least 1"

        raw_speed = str(answers.get("mouse_scroll_speed", "")).strip()
        try:
            scroll_speed = float(raw_speed)
        except ValueError:
            return (
                "mouse_scroll_speed",
                f"scroll speed must be a number up to {whole_if_whole(MAX_MOUSE_SCROLL_SPEED)}",
            )
        if not math.isfinite(scroll_speed) or not 0.0 < scroll_speed <= MAX_MOUSE_SCROLL_SPEED:
            return (
                "mouse_scroll_speed",
                f"scroll speed must be greater than 0 and at most {whole_if_whole(MAX_MOUSE_SCROLL_SPEED)}",
            )
        if scroll_speed.is_integer():
            scroll_speed = float(int(scroll_speed))

        raw_fps = str(answers.get("max_fps", whole_if_whole(previous.max_fps))).strip()
        try:
            max_fps = float(raw_fps)
        except ValueError:
            return "max_fps", f"max FPS must be a number up to {whole_if_whole(MAX_FPS)}"
        if not math.isfinite(max_fps) or not 0.0 < max_fps <= MAX_FPS:
            return "max_fps", f"max FPS must be greater than 0 and at most {whole_if_whole(MAX_FPS)}"
        if max_fps.is_integer():
            max_fps = float(int(max_fps))

        def _format_budget_pct(ratio: float) -> str:
            pct = ratio * 100.0
            if pct >= 1e-4:
                return f"{pct:.6f}".rstrip("0").rstrip(".")
            return f"{pct:g}"

        def _parse_budget_pct(field_key: str, label: str, fallback: float) -> float | tuple[str, str]:
            default_text = _format_budget_pct(fallback)
            raw = str(answers.get(field_key, default_text)).strip()
            if raw == default_text:
                return fallback
            if raw.endswith("%"):
                raw = raw[:-1].strip()
            try:
                value = float(raw)
            except ValueError:
                return field_key, f"{label} must be a percentage between 1 and 100"
            if not math.isfinite(value) or not 0.0 < value <= 100.0:
                return field_key, f"{label} must be greater than 0% and at most 100%"
            ratio = round(value / 100.0, 10)
            if not 0.0 < ratio <= 1.0:
                return field_key, f"{label} must be greater than 0% and at most 100%"
            return ratio

        parsed_cpu = _parse_budget_pct("cpu_budget", "CPU budget", previous.cpu_budget)
        if isinstance(parsed_cpu, tuple):
            return parsed_cpu
        cpu_budget = parsed_cpu

        parsed_boost = _parse_budget_pct("boost_cpu_budget", "Boost CPU %", previous.boost_cpu_budget)
        if isinstance(parsed_boost, tuple):
            return parsed_boost
        boost_cpu_budget = parsed_boost
        if boost_cpu_budget < cpu_budget:
            return "boost_cpu_budget", "boost CPU % must be greater than or equal to CPU budget"

        parsed_anim = _parse_budget_pct("animation_cpu_budget", "Anim CPU %", previous.animation_cpu_budget)
        if isinstance(parsed_anim, tuple):
            return parsed_anim
        animation_cpu_budget = parsed_anim

        inline_images = bool(answers.get("inline_images", True))
        icons = str(answers.get("icons", previous.icons))
        tool_display = str(answers.get("tool_display", previous.tool_display))
        tips = bool(answers.get("tips", True))

        edits: list[tuple[str, str, str, object]] = []
        if inline_images != previous.inline_images:
            edits.append(("bool", "ui", "inline_images", inline_images))
        if icons != previous.icons:
            edits.append(("str", "ui", "icons", icons))
        if max_fps != previous.max_fps:
            edits.append(("num", "ui", "max_fps", max_fps))
        if cpu_budget != previous.cpu_budget:
            edits.append(("num", "ui", "cpu_budget", cpu_budget))
        if boost_cpu_budget != previous.boost_cpu_budget:
            edits.append(("num", "ui", "boost_cpu_budget", boost_cpu_budget))
        if animation_cpu_budget != previous.animation_cpu_budget:
            edits.append(("num", "ui", "animation_cpu_budget", animation_cpu_budget))
        if tool_display != previous.tool_display:
            edits.append(("str", "transcript", "tool_display", tool_display))
        if max_entries != previous.transcript_max_entries:
            edits.append(("num", "transcript", "max_entries", max_entries))
        if scroll_speed != previous.mouse_scroll_speed:
            edits.append(("num", "transcript", "mouse_scroll_speed", scroll_speed))
        if tips != previous.tips:
            edits.append(("bool", "transcript", "tips", tips))

        if not edits:
            self._config_end("Display settings unchanged")
            return None

        refused = self._write_config_edits(edits, label="Display")
        if refused is not None:
            return refused

        self.agent.runtime.config = dataclass_replace(
            self.agent.runtime.config,
            inline_images=inline_images,
            icons=icons,
            max_fps=max_fps,
            cpu_budget=cpu_budget,
            boost_cpu_budget=boost_cpu_budget,
            animation_cpu_budget=animation_cpu_budget,
            tool_display=tool_display,
            transcript_max_entries=max_entries,
            mouse_scroll_speed=scroll_speed,
            tips=tips,
        )
        self.app.configure_scheduler(
            max_fps=max_fps,
            cpu_budget=cpu_budget,
            boost_cpu_budget=boost_cpu_budget,
            animation_cpu_budget=animation_cpu_budget,
        )
        set_inline_images_enabled(inline_images)
        self.app.icons = icons_named(icons)
        mode = ToolDisplayMode(tool_display)
        # Apply live display updates across active, primary, and every loaded workbench transcript
        # so switching sessions never exposes stale settings or cached image previews.
        transcripts = [self.transcript]
        primary = getattr(self, "_primary_transcript", None)
        if primary is not None:
            transcripts.append(primary)
        workbench = getattr(self, "_workbench", None)
        if workbench is not None:
            for session_state in workbench.sessions.values():
                if session_state.transcript is not None:
                    transcripts.append(session_state.transcript)
        seen_ids: set[int] = set()
        for transcript in transcripts:
            tid = id(transcript)
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            transcript.set_tool_display(mode)
            transcript.set_max_entries(max_entries)
            transcript.tip_deck = TipDeck(self.agent.plugin_tips) if tips else None
            transcript.invalidate_all()
        self.view.wheel_speed = scroll_speed
        if inline_images != previous.inline_images:
            self.app.refreshed = True
        self._config_end("saved Display settings (applied immediately)")
        return None

    def _save_agent_settings(self, previous: ZettCodeConfig, answers: dict[str, Answer]) -> tuple[str, str] | None:
        """Validate and persist Agent settings."""
        raw_iter = str(answers.get("subagent_max_iterations", "")).replace(",", "").strip()
        try:
            subagent_max = int(raw_iter)
        except ValueError:
            return "subagent_max_iterations", "subagent turns must be a positive whole number"
        if subagent_max < 1:
            return "subagent_max_iterations", "subagent turns must be at least 1"

        subagent_enabled = bool(answers.get("subagent_enabled", True))
        subagent_messaging = bool(answers.get("subagent_messaging", False))
        jit_harness = bool(answers.get("jit_harness", True))
        todowrite_enabled = bool(answers.get("todowrite_enabled", False))
        self_compaction = bool(answers.get("self_compaction", False))
        shell_network = bool(answers.get("shell_network", False))

        edits: list[tuple[str, str, str, object]] = []
        if subagent_enabled != previous.subagent_enabled:
            edits.append(("bool", "harness", "subagent", subagent_enabled))
        if subagent_max != previous.subagent_max_iterations:
            edits.append(("num", "harness", "subagent_max_iterations", subagent_max))
        if subagent_messaging != previous.subagent_messaging:
            edits.append(("bool", "harness", "subagent_messaging", subagent_messaging))
        if jit_harness != previous.jit_harness:
            edits.append(("bool", "harness", "jit", jit_harness))
        if todowrite_enabled != previous.todowrite_enabled:
            edits.append(("bool", "harness", "todowrite", todowrite_enabled))
        if self_compaction != previous.self_compaction:
            edits.append(("bool", "compaction", "self", self_compaction))
        if shell_network != previous.shell_network:
            edits.append(("bool", "shell", "network", shell_network))

        if not edits:
            self._config_end("Agent settings unchanged")
            return None

        refused = self._write_config_edits(edits, label="Agent")
        if refused is not None:
            return refused

        self.agent.runtime.config = dataclass_replace(
            self.agent.runtime.config,
            subagent_enabled=subagent_enabled,
            subagent_max_iterations=subagent_max,
            subagent_messaging=subagent_messaging,
            jit_harness=jit_harness,
            todowrite_enabled=todowrite_enabled,
            self_compaction=self_compaction,
            shell_network=shell_network,
        )
        self._config_end("saved Agent settings (restart ZettCode to rebuild agent tools)")
        return None

    def _save_features_settings(self, previous: ZettCodeConfig, answers: dict[str, Answer]) -> tuple[str, str] | None:
        """Persist Features settings."""
        agents_md_enabled = bool(answers.get("agents_md_enabled", True))
        ask_user_enabled = bool(answers.get("ask_user_enabled", True))
        skills_enabled = bool(answers.get("skills_enabled", True))
        skills_scope = str(answers.get("skills_scope", previous.skills_scope))
        mcp_enabled = bool(answers.get("mcp_enabled", True))
        mcp_scope = str(answers.get("mcp_scope", previous.mcp_scope))
        sessions_enabled = bool(answers.get("sessions_enabled", True))
        im_send_back = bool(answers.get("im_send_back", False))
        plugins_enabled = bool(answers.get("plugins_enabled", True))
        update_enabled = bool(answers.get("update_enabled", True))

        edits: list[tuple[str, str, str, object]] = []
        if agents_md_enabled != previous.agents_md_enabled:
            edits.append(("bool", "agents_md", "enabled", agents_md_enabled))
        if ask_user_enabled != previous.ask_user_enabled:
            edits.append(("bool", "ask_user", "enabled", ask_user_enabled))
        if skills_enabled != previous.skills_enabled:
            edits.append(("bool", "skills", "enabled", skills_enabled))
        if skills_scope != previous.skills_scope:
            edits.append(("str", "skills", "scope", skills_scope))
        if mcp_enabled != previous.mcp_enabled:
            edits.append(("bool", "mcp", "enabled", mcp_enabled))
        if mcp_scope != previous.mcp_scope:
            edits.append(("str", "mcp", "scope", mcp_scope))
        if sessions_enabled != previous.sessions_enabled:
            edits.append(("bool", "sessions", "enabled", sessions_enabled))
        if im_send_back != previous.im_send_back:
            edits.append(("bool", "im", "send_back", im_send_back))
        if plugins_enabled != previous.plugins_enabled:
            edits.append(("bool", "plugins", "enabled", plugins_enabled))
        if update_enabled != previous.update_enabled:
            edits.append(("bool", "update", "enabled", update_enabled))

        if not edits:
            self._config_end("Feature settings unchanged")
            return None

        refused = self._write_config_edits(edits, label="Feature")
        if refused is not None:
            return refused

        self.agent.runtime.config = dataclass_replace(
            self.agent.runtime.config,
            agents_md_enabled=agents_md_enabled,
            ask_user_enabled=ask_user_enabled,
            skills_enabled=skills_enabled,
            skills_scope=skills_scope,
            mcp_enabled=mcp_enabled,
            mcp_scope=mcp_scope,
            sessions_enabled=sessions_enabled,
            im_send_back=im_send_back,
            plugins_enabled=plugins_enabled,
            update_enabled=update_enabled,
        )
        self._config_end("saved Feature settings (restart ZettCode to apply)")
        return None

    @staticmethod
    def _coerce_plugin_value(raw: object, spec: PluginSettingSpec | SettingDescriptor) -> _PluginValue:
        """Return ``raw`` coerced to ``spec.default``'s scalar type, else ``spec.default``."""
        return coerce_setting_value(raw, spec.default)

    @staticmethod
    def _format_plugin_preview(spec: PluginSettingSpec | SettingDescriptor, value: _PluginValue) -> str:
        """Format one plugin setting as a concise ``key=value`` preview for the Plugins list."""
        return format_setting_preview(spec.key, value, secret=spec.secret)

    def _current_file_toml(self) -> Mapping[str, object]:
        """Read the raw TOML mapping from ``config.toml`` so custom ``[table]`` sections round-trip cleanly."""
        path = self.client.config_file
        try:
            if path.is_file():
                parsed = tomllib.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    return parsed
        except (OSError, ValueError):
            pass
        return {}

    def _plugin_setting_groups(self) -> dict[str, tuple[SettingDescriptor, ...]]:
        """Group declared settings from ``plugins.settings_schema`` by plugin name.

        Every key declared via ``ctx.settings.declare(...)`` (including explicit ``table=``) and every
        non-core ``Plugin.setting`` switch is surfaced here dynamically without hardcoding plugins.
        """
        declared = self.agent.plugin_settings
        raw_schema = getattr(self.agent, "plugin_settings_schema", None)
        if raw_schema is None:
            raw_schema = getattr(self.agent.runtime.plugins, "settings_schema", ())
        schema_items: tuple[SettingDescriptor, ...] = tuple(raw_schema) if raw_schema else ()
        grouped: dict[str, list[SettingDescriptor]] = {}
        for desc in schema_items:
            if not desc.plugin:
                continue
            ps = declared.get(desc.plugin)
            from_declare = ps is not None and desc.key in ps.defaults()
            if not from_declare and (desc.table, desc.key) in _CORE_CONFIG_KEYS:
                continue
            grouped.setdefault(desc.plugin, []).append(desc)
        return {name: tuple(items) for name, items in grouped.items() if items}

    def _plugin_setting_field(self, plugin_name: str, table: str, key: str) -> str | None:
        """Return the ``ZettCodeConfig`` field name when ``(table, key)`` comes from ``Plugin.setting``."""
        for plugin in getattr(self.agent.runtime.plugins, "plugins", ()):
            setting = getattr(plugin, "setting", None)
            if plugin.name != plugin_name or setting is None:
                continue
            setting_table = setting.table or f"plugins.{plugin.name}"
            if setting_table == table and setting.key == key:
                return str(setting.field)
        return None

    def _descriptor_current_value(
        self,
        desc: SettingDescriptor,
        *,
        cfg: ZettCodeConfig,
        file_toml: Mapping[str, object],
        schema: PluginSettings | None,
    ) -> _PluginValue:
        """Resolve the current effective value for one :class:`SettingDescriptor`."""
        found, raw = read_toml_setting(file_toml, table=desc.table, key=desc.key, plugin=desc.plugin)
        if found:
            return coerce_setting_value(raw, desc.default)
        if desc.table == f"plugins.{desc.plugin}":
            cfg_table = cfg.plugin_settings.get(desc.plugin, {})
            if desc.key in cfg_table:
                return coerce_setting_value(cfg_table[desc.key], desc.default)
        if schema is not None and desc.key in schema.defaults():
            return coerce_setting_value(schema.get(desc.key), desc.default)
        field_name = self._plugin_setting_field(desc.plugin, desc.table, desc.key)
        if field_name is not None and hasattr(cfg, field_name):
            return coerce_setting_value(getattr(cfg, field_name), desc.default)
        return desc.default

    def _build_plugins_list_page(self, cfg: ZettCodeConfig, *, subtitle: str) -> ListPage:
        """Build Tab 5 (Plugins): every loaded plugin's settings discovered from ``plugins.settings_schema``."""
        groups = self._plugin_setting_groups()
        declared = self.agent.plugin_settings
        file_toml = self._current_file_toml()
        rows: list[ListItem] = []
        for plugin_name, descriptors in groups.items():
            schema = declared.get(plugin_name)
            previews = [
                self._format_plugin_preview(
                    desc,
                    self._descriptor_current_value(desc, cfg=cfg, file_toml=file_toml, schema=schema),
                )
                for desc in descriptors[:3]
            ]
            summary = f" {SEPARATOR} ".join(previews)
            if len(descriptors) > 3:
                summary = f"{summary} {SEPARATOR} +{len(descriptors) - 3} more"
            count_word = f"{len(descriptors)} setting" if len(descriptors) == 1 else f"{len(descriptors)} settings"
            rows.append(ListItem(plugin_name, plugin_name, f"{count_word} {SEPARATOR} {summary}"))
        if not rows:
            rows.append(
                ListItem(
                    None,
                    "No loaded plugins declare settings",
                    "Plugins using ctx.settings.declare(...) appear here automatically",
                    disabled=True,
                )
            )
        return ListPage(
            rows,
            title="Plugin settings",
            subtitle=subtitle,
            on_select=self._config_plugin_chosen,
            on_cancel=self.close_page,
        )

    def _config_plugin_chosen(self, item: ListItem) -> None:
        """Open the dynamic settings editor for the chosen plugin."""
        if isinstance(item.value, str) and item.value:
            self._config_plugin_settings(item.value, replace=True)

    def _config_plugin_settings(self, plugin_name: str, *, replace: bool) -> None:
        """Show a dynamically generated settings page for every setting ``plugin_name`` declared."""
        descriptors = self._plugin_setting_groups().get(plugin_name)
        if not descriptors:
            self._config_back(active_tab="plugins")
            return
        schema = self.agent.plugin_settings.get(plugin_name)
        specs_by_key: dict[str, PluginSettingSpec] = (
            {spec.key: spec for spec in schema.specs()} if schema is not None else {}
        )
        cfg = self._current_file_config()
        file_toml = self._current_file_toml()
        key_counts: dict[str, int] = {}
        for desc in descriptors:
            key_counts[desc.key] = key_counts.get(desc.key, 0) + 1
        current_values: dict[str, _PluginValue] = {}
        field_descriptors: dict[str, SettingDescriptor] = {}
        settings: list[Setting] = []
        table_headers: list[str] = []
        for desc in descriptors:
            field_key = f"{desc.table}.{desc.key}" if key_counts[desc.key] > 1 else desc.key
            field_descriptors[field_key] = desc
            current = self._descriptor_current_value(desc, cfg=cfg, file_toml=file_toml, schema=schema)
            spec = specs_by_key.get(desc.key)
            if desc.choices and isinstance(current, str):
                if spec is not None:
                    canonical = spec.canonical_choice(current)
                    if canonical is not None:
                        current = canonical
                elif current not in desc.choices:
                    lowered = current.strip().lower()
                    matched = next((choice for choice in desc.choices if choice.lower() == lowered), None)
                    if matched is not None:
                        current = matched
            current_values[field_key] = current
            label = desc.label or desc.key.replace("_", " ").capitalize()
            if desc.secret:
                default_word = "set" if desc.default else "empty"
            elif isinstance(desc.default, bool):
                default_word = "on" if desc.default else "off"
            elif isinstance(desc.default, float):
                default_word = str(whole_if_whole(desc.default))
            else:
                default_word = str(desc.default) if desc.default != "" else "empty"
            table_display = format_table_header(desc.table, plugin=plugin_name)
            if table_display not in table_headers:
                table_headers.append(table_display)
            key_path = f"{table_display} {toml_key_segment(desc.key)}"
            hint_text = spec.hint if spec is not None and spec.hint else desc.summary
            hint = f"{hint_text} ({key_path})" if hint_text else f"{key_path} (default: {default_word})."
            if isinstance(desc.default, bool):
                settings.append(
                    Setting(
                        field_key,
                        label,
                        kind="switch",
                        words=("off", "on"),
                        value=1 if bool(current) else 0,
                        hint=hint,
                    )
                )
            elif desc.choices:
                current_text = str(current)
                choice_index = desc.choices.index(current_text) if current_text in desc.choices else 0
                settings.append(
                    Setting(
                        field_key,
                        label,
                        kind="choice",
                        words=desc.choices,
                        value=choice_index,
                        hint=hint,
                    )
                )
            elif desc.secret:
                settings.append(
                    Setting(
                        field_key,
                        label,
                        kind="secret",
                        initial="",
                        placeholder="unchanged (leave empty to keep)" if current else "empty",
                        hint=hint,
                    )
                )
            elif isinstance(desc.default, (int, float)):
                initial = str(whole_if_whole(current) if isinstance(current, float) else current)
                settings.append(
                    Setting(
                        field_key,
                        label,
                        initial=initial,
                        placeholder=str(default_word),
                        hint=hint,
                        required=True,
                    )
                )
            else:
                settings.append(
                    Setting(
                        field_key,
                        label,
                        initial=str(current),
                        placeholder=str(desc.default) or "empty",
                        hint=hint,
                    )
                )
        tables_text = ", ".join(table_headers)
        actions = (
            Action(
                "save",
                "Save settings",
                f"write {tables_text} to config.toml",
                saves=True,
            ),
        )
        page = ModelSettingsPage(
            f"Plugin: {plugin_name}",
            settings,
            actions,
            on_save=lambda answers: self._save_plugin_settings(
                plugin_name, schema, field_descriptors, current_values, answers
            ),
            on_action=lambda _action, answers: self._save_plugin_settings(
                plugin_name, schema, field_descriptors, current_values, answers
            ),
            on_cancel=lambda: self._config_back(active_tab="plugins"),
        )
        self._config_show(
            page, rows=max(CONFIG_PANEL_ROWS, model_settings_rows(len(settings), len(actions))), replace=replace
        )

    def _save_plugin_settings(
        self,
        plugin_name: str,
        schema: PluginSettings | None,
        descriptors: Mapping[str, SettingDescriptor],
        previous: Mapping[str, _PluginValue],
        answers: dict[str, Answer],
    ) -> tuple[str, str] | None:
        """Validate, persist ``[table]`` / ``[plugins.<name>]`` keys atomically, and notify live plugin hooks."""
        import math

        parsed: dict[str, _PluginValue] = {}
        for field_key, desc in descriptors.items():
            default = desc.default
            raw_answer = answers.get(field_key)
            if isinstance(default, bool):
                parsed[field_key] = bool(raw_answer)
            elif isinstance(default, int):
                raw_text = str(raw_answer or "").replace(",", "").strip()
                try:
                    value_int = int(raw_text)
                except ValueError:
                    return field_key, f"{desc.key} must be a whole number"
                if not -(1 << 63) <= value_int <= (1 << 63) - 1:
                    return field_key, f"{desc.key} is outside the 64-bit TOML integer range"
                if desc.minimum is not None:
                    too_low = value_int <= desc.minimum if desc.exclusive_minimum else value_int < desc.minimum
                    if too_low:
                        word = "greater than" if desc.exclusive_minimum else "at least"
                        return field_key, f"{desc.key} must be {word} {whole_if_whole(float(desc.minimum))}"
                if desc.maximum is not None and value_int > desc.maximum:
                    return field_key, f"{desc.key} must be at most {whole_if_whole(float(desc.maximum))}"
                parsed[field_key] = value_int
            elif isinstance(default, float):
                raw_text = str(raw_answer or "").strip()
                try:
                    value_float = float(raw_text)
                except ValueError:
                    return field_key, f"{desc.key} must be a number"
                if not math.isfinite(value_float):
                    return field_key, f"{desc.key} must be a finite number"
                if desc.minimum is not None:
                    too_low = value_float <= desc.minimum if desc.exclusive_minimum else value_float < desc.minimum
                    if too_low:
                        word = "greater than" if desc.exclusive_minimum else "at least"
                        return field_key, f"{desc.key} must be {word} {whole_if_whole(float(desc.minimum))}"
                if desc.maximum is not None and value_float > desc.maximum:
                    return field_key, f"{desc.key} must be at most {whole_if_whole(float(desc.maximum))}"
                parsed[field_key] = value_float
            else:
                raw_text = str(raw_answer if raw_answer is not None else "")
                if desc.secret and not raw_text:
                    parsed[field_key] = previous[field_key]
                else:
                    if desc.choices and raw_text not in desc.choices:
                        return field_key, f"{desc.key} must be one of {', '.join(desc.choices)}"
                    parsed[field_key] = raw_text

        schema_updates: dict[str, _PluginValue] = {}
        if schema is not None:
            declared_targets = {(desc.table, desc.key) for desc in schema.descriptors()}
            for field_key, desc in descriptors.items():
                if (desc.table, desc.key) in declared_targets:
                    schema_updates[desc.key] = parsed[field_key]
            refusal = schema.check(schema_updates)
            if refusal is not None:
                return "", refusal

        changed = [
            (descriptors[field_key], value)
            for field_key, value in parsed.items()
            if value != previous.get(field_key) or type(value) is not type(previous.get(field_key))
        ]
        if not changed:
            self._config_end(f"{plugin_name} settings unchanged")
            return None

        path = self.client.config_file
        try:
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            updated = text
            for desc, value in changed:
                if desc.table == f"plugins.{plugin_name}":
                    updated = set_plugin_setting(updated, plugin_name, desc.key, value, where=path, command="/config")
                elif desc.table.startswith("plugins."):
                    sub = desc.table.removeprefix("plugins.")
                    updated = set_plugin_setting(updated, sub, desc.key, value, where=path, command="/config")
                elif isinstance(value, bool):
                    updated = set_boolean(updated, desc.table, desc.key, value, where=path, command="/config")
                elif isinstance(value, (int, float)):
                    updated = set_number(updated, desc.table, desc.key, value, where=path, command="/config")
                else:
                    updated = set_string(updated, desc.table, desc.key, str(value), where=path, command="/config")
            write_text_atomically(path, updated)
        except (OSError, ConfigEditError) as error:
            return "", f"Could not save {plugin_name} settings: {error}"

        applied_live = False
        if schema is not None and schema_updates:
            try:
                applied_live = schema.apply(schema_updates)
            except Exception as error:  # noqa: BLE001 - keep running config aligned with live plugin state on hook failure
                self._config_end(
                    f"saved {plugin_name} settings to disk, but live reload failed ({error}); restart ZettCode to apply"
                )
                return None

        config_updates: dict[str, object] = {}
        plugin_table_changes = [
            (desc.table, desc.key, value) for desc, value in changed if desc.table.startswith("plugins.")
        ]
        if plugin_table_changes:
            merged_plugins: dict[str, dict[str, object]] = {
                name: dict(values) for name, values in self.agent.runtime.config.plugin_settings.items()
            }
            for table_name, key, value in plugin_table_changes:
                sub = table_name.removeprefix("plugins.")
                merged_plugins.setdefault(sub, {})[key] = value
            config_updates["plugin_settings"] = merged_plugins
        custom_table_changes = [
            (desc.table, desc.key, value) for desc, value in changed if not desc.table.startswith("plugins.")
        ]
        if custom_table_changes:
            merged_tables: dict[str, dict[str, object]] = {
                name: dict(values) for name, values in getattr(self.agent.runtime.config, "config_tables", {}).items()
            }
            for table_name, key, value in custom_table_changes:
                merged_tables.setdefault(table_name, {})[key] = value
            config_updates["config_tables"] = merged_tables
        for desc, value in changed:
            field_name = self._plugin_setting_field(plugin_name, desc.table, desc.key)
            if field_name is not None and hasattr(self.agent.runtime.config, field_name):
                config_updates[field_name] = value
        if config_updates:
            self.agent.runtime.config = dataclass_replace(self.agent.runtime.config, **config_updates)  # type: ignore[arg-type]

        suffix = "applied immediately" if applied_live else "restart ZettCode to apply"
        self._config_end(f"saved {plugin_name} settings ({suffix})")
        return None

    def _config_chosen(self, item: ListItem) -> None:
        """A row of the model list: a model to change, or the row that adds one."""
        if item.value is None:
            self._config_begin(replace=True)
        else:
            self._config_actions(int(item.value), replace=True)  # type: ignore[call-overload]

    # -- adding --------------------------------------------------------------------------
    def _config_back(self, *, active_tab: str = "models") -> None:
        """Go back to the tabbed ``/config`` overlay on ``active_tab``."""
        try:
            page = self.config_page(active_tab=active_tab)
        except ConfigurationError as error:
            self._config_failed(error)
            return
        self.app.pop_screen()
        self.app.push_screen(Screen(page, name=PAGE_SCREEN, modal=True))
        self.app.request_layout()

    def _config_begin(self, *, replace: bool) -> None:
        """Start a new model: the protocol is the first question, and the rest follows in one form."""
        draft = Draft()
        draft.from_panel = True
        self._config_ask(draft, replace=replace)

    def _config_step_back(self, draft: Draft) -> None:
        """Escape in the form: take back the last choice made before it and ask it again.

        That choice is the protocol, the one thing asked on a page of its own. With none behind it, Escape goes back
        to the model list when the flow came from there, and closes when it was started from a typed line, which has
        nothing behind it.
        """
        previous = draft.undo()
        if previous is not None:
            self._config_ask(draft)
        elif draft.from_panel:
            self._config_back()
        else:
            self._config_end()

    def _config_ask(self, draft: Draft, *, replace: bool = True) -> None:
        """Ask for what a draft is missing, or write it when nothing is.

        The protocol is asked on a list of its own, because that is a choice among three words and not text.
        Everything else is one form: the model id, the token, the address and a name, with the cursor moving
        between them by Tab and Enter saving all of it.

        Args:
            draft: What is known so far.
            replace: Whether a page of this flow is on screen to be replaced. The form of ``/config add`` typed with
                something left out has none.
        """
        wanted = draft.missing()
        if not wanted:
            self._config_write(draft)
        elif wanted[0] == "api":
            self._config_ask_api(draft, replace=replace)
        else:
            self._config_add_form(draft, replace=replace)

    def _config_add_form(self, draft: Draft, *, replace: bool) -> None:
        """Show the form that adds a model: only the model id has to be filled in."""
        fields = [
            Field(
                "model",
                "Model id",
                initial=draft.model,
                hint="The id the endpoint calls the model, exactly as its documentation writes it.",
                required=True,
            ),
            Field(
                "token",
                "Token",
                initial=draft.token,
                placeholder="optional",
                hint=f"Your key for this endpoint. Leave it empty for a local server, or to use the environment's. "
                f"It is written to {self.client.config_file}.",
                secret=True,
            ),
            Field(
                "url",
                "Address",
                initial=draft.url or "",
                placeholder="default address",
                hint="The address the client appends its route to, such as https://api.example.com/v1. "
                "Leave it empty for the API's own.",
            ),
        ]
        fields.append(
            Field(
                "name",
                "Shown name",
                initial=draft.name,
                placeholder="the model id",
                hint="What the header and /model show for it. Leave it empty to show the model id.",
            )
        )
        fields.append(
            Field(
                "temperature",
                "Temperature",
                initial="" if draft.temperature is None else f"{whole_if_whole(draft.temperature)}",
                placeholder="the provider's default",
                hint="How random the answers are, from 0 (the most deterministic) to "
                + ("1." if draft.api is Api.ANTHROPIC else "2.")
                + " Leave it empty to send none.",
            )
        )
        fields.append(
            Field(
                "multimodal",
                "Images",
                switch=("text only", "accepted"),
                value=1 if draft.multimodal else 0,
                hint="Left and Right turn it over; text only is the default.",
            )
        )
        fields.append(
            Field(
                "web_search",
                "Web search",
                switch=("off", "on"),
                value=1 if draft.web_search else 0,
                hint="Left and Right turn it over; off is the default.",
            )
        )
        fields.append(
            Field(
                "context_window",
                "Context window",
                initial="" if draft.context_window is None else f"{draft.context_window:,}",
                placeholder=f"{DEFAULT_CONTEXT_WINDOW:,} tokens",
                hint="Tokens the model can carry: 128000, 128k or 1m. Leave it empty for 128,000.",
            )
        )
        fields.append(
            Field(
                "compact_percent",
                "Compress at",
                initial="" if draft.compact_percent is None else f"{whole_if_whole(draft.compact_percent)}%",
                placeholder=f"{whole_if_whole(DEFAULT_COMPACT_PERCENT)}%",
                hint="Share of the window at which a conversation is summarized: 80 or 80%. Leave it empty for 80.",
            )
        )
        page = FormPage(
            f"Add a model \u2014 {draft.api.label}",
            fields,
            on_submit=lambda values: self._config_added(draft, values),
            on_cancel=lambda: self._config_step_back(draft),
            cancel_label="esc back" if draft.trail or draft.from_panel else "esc cancel",
        )
        self._config_show(page, rows=form_rows(len(fields)), replace=replace)

    def _config_added(self, draft: Draft, values: dict[str, str]) -> tuple[str, str] | None:
        """Take the form's answers into the draft and write it; answer which line is wrong when one is."""
        address = values.get("url", "")
        if address:
            try:
                checked = check_url(address, what="the address")
            except ValueError as error:
                return ("url", str(error))
            draft.url = checked
        else:
            draft.url = None
        draft.given.add("url")
        draft.model = values["model"]
        draft.token = values["token"]
        draft.name = values["name"]
        if values["temperature"]:
            try:
                draft.temperature = parse_temperature(values["temperature"], draft.api)
            except ValueError as error:
                return ("temperature", str(error))
        else:
            draft.temperature = None
        draft.multimodal = values["multimodal"] == "yes"
        draft.web_search = values["web_search"] == "yes"
        if values["context_window"].strip():
            try:
                draft.context_window = parse_tokens(values["context_window"])
            except ValueError as error:
                return ("context_window", str(error))
        else:
            draft.context_window = None
        if values["compact_percent"].strip():
            try:
                draft.compact_percent = parse_percent(values["compact_percent"])
            except ValueError as error:
                return ("compact_percent", str(error))
        else:
            draft.compact_percent = None
        shown = draft.name.strip() or draft.model.strip()
        if shown and any(model.name == shown for model, _ in self.client.model_entries()):
            return ("name", f"a model is already shown as {shown!r}; choose another shown name")
        try:
            entry = entry_for(draft)
            model_from_entry(entry)
        except ValueError as error:
            # The rules the loader will read (a DeepSeek chat endpoint cannot search, say) are asked before
            # anything is written, so the row that caused it keeps the form and everything typed into it.
            return (self._refusal_key(draft, error), str(error))
        draft.given.add("token")
        self._config_write(draft)
        return None

    @staticmethod
    def _refusal_key(draft: Draft, error: ValueError) -> str:
        """Return the form row a loader refusal belongs to, by the rule it names."""
        if (
            draft.web_search
            and draft.api is not Api.ANTHROPIC
            and ("deepseek" in draft.model.lower() or "deepseek" in (draft.url or "").lower())
        ):
            return "web_search"
        # The three parsers above refuse these values before the loader sees them; these are a floor for a
        # rule the form does not word yet.
        message = str(error).lower()
        if "context_window" in message or "context window" in message:
            return "context_window"
        if "compact_percent" in message or "compact percent" in message:
            return "compact_percent"
        if "max_tokens" in message or "output budget" in message:
            return "max_tokens"
        if "temperature" in message:
            return "temperature"
        return ""

    def _config_ask_api(self, draft: Draft, *, replace: bool = True) -> None:
        """Ask which protocol the endpoint speaks."""
        rows = [ListItem(api, api.label, api.description) for api in Api]
        page = ListPage(
            rows,
            title="Which API does the endpoint speak?",
            on_select=lambda item: self._config_api_chosen(draft, cast(Api, item.value)),
            on_cancel=lambda: self._config_step_back(draft),
        )
        self._config_show(page, rows=LIST_ROWS, replace=replace)

    def _config_api_chosen(self, draft: Draft, api: Api) -> None:
        """Take the protocol picked from the list and ask the rest on one form."""
        draft.api = Api.parse(api)
        draft.chat = draft.api is Api.CHAT
        draft.given.add("api")
        draft.trail.append(("api", api.value))
        self._config_ask(draft)

    def _config_write(self, draft: Draft) -> None:
        """Write the finished draft to the file, and announce it.

        The first model a machine ever has is the one requests go to from then on — there was nothing for it to
        be added beside — so that one is announced as being in use rather than as one more to switch to.
        """
        first = self.model is None
        try:
            entry = entry_for(draft)
            model = self.client.add_model(entry)
        except ValueError as error:  # ConfigurationError is one
            self._config_failed(error)
            return
        if first:
            self._warm_runtime()
            self._config_end(f"added {describe(entry)} \u2014 this is the model requests now use")
        elif model.name != self.client.model.name:
            self._config_end(f"added {describe(entry)} \u2014 /model switches to it")
        else:
            self._config_end(f"added {describe(entry)}")

    # -- changing one --------------------------------------------------------------------
    def _config_actions(self, index: int, *, replace: bool) -> None:
        """Show every setting of one model on one page, with what can be done to it under them.

        The names are on the left and the values on the right: what is typed is an editor, whether images are accepted
        and whether the provider searches the web are switches, the API is a choice among its three. Enter saves all of
        them at once; the two actions at the bottom are switching to the model and removing it.
        """
        try:
            model, entry = self.client.model_entries()[index]
        except (ConfigurationError, IndexError) as error:
            self._config_failed(error)
            return
        settings = [
            Setting(
                "token",
                "Token",
                "secret",
                placeholder="unchanged",
                hint="Your key. The current one is never shown; leave this empty to keep it.",
            ),
            Setting(
                "api",
                "API",
                "choice",
                words=tuple(api.value for api in Api),
                value=list(Api).index(Api.parse(model.api)),
                hint="The protocol the endpoint speaks. The address stays as it is; change it too if this host uses another.",
            ),
            Setting(
                "base_url",
                "Address",
                initial=str(entry.get("base_url", "")),
                placeholder="default address",
                hint="Where requests go, such as https://api.example.com/v1. Leave it empty for the API's own.",
            ),
            Setting(
                "model",
                "Model id",
                initial=str(entry.get("model", "")),
                hint="The id the provider calls the model, exactly as its documentation writes it.",
                required=True,
            ),
            Setting(
                "display_model",
                "Shown name",
                initial=str(entry.get("display_model", "")),
                placeholder="the model id",
                hint="What the header and /model show for it. Leave it empty to show the model id.",
            ),
            Setting(
                "multimodal",
                "Images",
                "switch",
                words=("text only", "accepted"),
                value=int(model.multimodal),
                hint="Only the model's documentation knows; a model that cannot read a picture fails the request.",
            ),
            Setting(
                "web_search",
                "Web search",
                "switch",
                words=("off", "on"),
                value=int(model.web_search),
                hint="The endpoint runs the search; ZettCode fetches nothing."
                + ("" if model.can_search else " DeepSeek searches only over the Anthropic API."),
            ),
            Setting(
                "web_search_name",
                "Search tool",
                initial=str(entry.get("web_search_name", "")),
                placeholder=f"the default: {model.search_name}",
                hint="The exact tool type the endpoint expects. Leave it empty to send the default for the API.",
            ),
            Setting(
                "temperature",
                "Temperature",
                initial=str(entry.get("temperature", "")),
                placeholder="the provider's default",
                hint=f"From 0 (the most deterministic) to {1 if model.api == 'anthropic' else 2}. Leave it empty to send none.",
            ),
            Setting(
                "context_window",
                "Context window",
                initial=str(entry.get("context_window", "")),
                placeholder="128,000 tokens",
                hint="How many tokens the model can carry: 128000, 128k or 1m. Leave it empty to use 128,000.",
            ),
            Setting(
                "compact_percent",
                "Compress at",
                initial=str(entry.get("compact_percent", "")),
                placeholder="80 (% of the window)",
                hint="When the conversation fills this share of the window it is summarized first: more than 0, at most 100.",
            ),
            Setting(
                "max_tokens",
                "Reply budget",
                initial=str(entry.get("max_tokens", "")),
                placeholder="64,000 tokens",
                hint="How long one reply may be: 32000, 32k or 1m. Leave it empty for 64,000; 0 sends none and uses the endpoint's own.",
            ),
        ]
        actions = [
            Action("use", "Use this model", "save any change, then switch to it now", saves=True),
            Action("remove", "Remove", "delete it from the file"),
        ]
        page = ModelSettingsPage(
            f"{model.name}{' (current)' if model.active else ''}",
            settings,
            actions,
            on_save=lambda values: self._config_saved(index, values),
            on_action=lambda action, values: self._config_acted(index, action, values),
            on_cancel=self._config_back,
        )
        self._config_show(page, rows=model_settings_rows(len(settings), len(actions)), replace=replace)

    def _config_saved(self, index: int, values: dict[str, Answer]) -> tuple[str, str] | None:
        """Write what the page holds, and close it; answer which row is wrong when one is."""
        try:
            model, entry, before = self._config_update(index, values)
        except _Refused as refused:
            return (refused.key, refused.reason)
        except (ConfigurationError, IndexError) as error:
            self._config_failed(error)
            return None
        if entry == before:
            self._config_end(f"{model.name}: nothing changed")
        else:
            limits = any(entry.get(key) != before.get(key) for key in ("context_window", "compact_percent"))
            self._config_end(f"updated {describe(entry)}" + (f" {SEPARATOR} {limits_text(model)}" if limits else ""))
        self.app.request_layout()
        return None

    def _config_acted(self, index: int, action: Action, values: dict[str, Answer]) -> tuple[str, str] | None:
        """Do what one of the page's actions says: switch to the model, after saving it, or ask about removing it."""
        try:
            if action.key == "remove":
                model, _ = self.client.model_entries()[index]
                self._config_confirm_remove(index, model)
                return None
            model, _, _ = self._config_update(index, values)
        except _Refused as refused:
            return (refused.key, refused.reason)
        except (ConfigurationError, IndexError) as error:
            self._config_failed(error)
            return None
        self._config_end()
        self.change_model(model)
        return None

    def _config_update(
        self, index: int, values: dict[str, Answer]
    ) -> tuple[ModelInfo, dict[str, object], Mapping[str, object]]:
        """Rewrite the entry the page was opened on with every answer it holds, in the file and in this session.

        Only what differs from the entry is touched: a key the reader never changed is not written, and an empty row
        removes its key so the default applies. The token is the exception to "empty clears": the current one is never
        shown, so an empty row means it was left alone.

        Returns:
            The model as it is now, the entry as written, and the entry as it was.

        Raises:
            _Refused: With the row to correct, when an answer is not one the model can take.
        """
        model, current = self.client.model_entries()[index]
        entry = dict(current)
        api = Api.parse(str(values["api"]))
        if api != Api.parse(model.api):
            for key in API_FLAG_KEYS:
                entry.pop(key, None)
            entry.update(api.keys)
            if api is Api.CHAT:
                entry["chat"] = True
                entry.pop("defer_loading", None)
        readers: dict[str, Callable[[str], object]] = {
            "base_url": lambda text: check_url(text, what="the address"),
            "temperature": lambda text: whole_if_whole(parse_temperature(text, api)),
            "context_window": parse_tokens,
            "compact_percent": lambda text: whole_if_whole(parse_percent(text)),
            "max_tokens": parse_tokens,
        }
        for key in (
            "base_url",
            "model",
            "display_model",
            "web_search_name",
            "temperature",
            "context_window",
            "compact_percent",
            "max_tokens",
        ):
            text = str(values[key])
            if text == str(current.get(key, "")):
                continue  # a row the reader did not touch is not rewritten, however the file happens to spell it
            try:
                self._set(entry, key, readers.get(key, str)(text) if text else None)
            except ValueError as error:
                raise _Refused(key, str(error)) from None
        if values["token"]:
            entry["token"] = str(values["token"])
        self._set(entry, "multimodal", True if values["multimodal"] else None)
        self._set(entry, "web_search", True if values["web_search"] else None)
        if entry == current:
            return model, entry, current
        try:
            # The page holds the whole entry it wants; the SDK takes what to change, and a key the entry no longer
            # has is one to remove.
            changes = {**entry, **{key: None for key in current if key not in entry}}
            return self.client.update_model(index, changes), entry, current
        except ValueError as error:
            sentence = str(error).lower()
            raise _Refused(
                next((key for key in ("temperature", "search") if key in sentence), ""), str(error)
            ) from None

    @staticmethod
    def _set(entry: dict[str, object], key: str, value: object | None) -> None:
        """Set a key, or take it out of the entry when there is nothing to say."""
        if value is None:
            entry.pop(key, None)
        else:
            entry[key] = value

    def _config_confirm_remove(self, index: int, model: ModelInfo) -> None:
        """Ask once before deleting, with the safe answer first."""
        rows = [
            ListItem(False, "Keep it", ""),
            ListItem(True, f"Remove {model.name}", "this edits the config file"),
        ]
        page = ListPage(
            rows,
            title="Remove this model?",
            on_select=lambda item: (
                self._config_remove(index, model) if item.value else self._config_actions(index, replace=True)
            ),
            on_cancel=lambda: self._config_actions(index, replace=True),
        )
        self._config_show(page, rows=LIST_ROWS, replace=True)

    def _config_remove(self, index: int, model: ModelInfo) -> None:
        """Remove the entry and tell the reader what is in use afterwards."""
        previous = self.model
        try:
            now = self.client.remove_model(index)
        except ValueError as error:
            self._config_failed(error)
            return
        if previous is not None and previous.name == model.name and now.name != model.name:
            self.transcript.model_changed(previous.name, now.name)
        self._config_end(f"removed {model.name}")
        self.app.request_layout()

    # -- the command line form -----------------------------------------------------------
    def config_add_from_line(self, argument: str) -> str | None:
        """Add a model from ``/config add ...``, asking only for what the line left out.

        Returns:
            A sentence when the model was added outright; ``None`` when a question was opened.

        Raises:
            ValueError: With the reason, when the line cannot be understood or the entry is refused.
        """
        draft = parse_add(argument)
        if draft.missing():
            self._config_ask(draft, replace=False)  # nothing of the flow is on screen yet
            return None
        first = self.model is None
        entry = entry_for(draft)
        self.client.add_model(entry)
        if first:
            self._warm_runtime()
            return f"added {describe(entry)} \u2014 this is the model requests now use"
        return f"added {describe(entry)} \u2014 /model switches to it"

    def config_remove_from_line(self, argument: str) -> str:
        """Remove the model a number or a name picks out, for ``/config remove``."""
        entries = self.client.model_entries()
        wanted = argument.strip()
        if not wanted:
            raise ValueError("Usage: /config remove <number|name>")
        if wanted.isdigit():
            index = int(wanted) - 1
            if not 0 <= index < len(entries):
                raise ValueError(f"There is no model number {wanted}; /config list shows them")
        else:
            matches = [i for i, (model, _) in enumerate(entries) if wanted in (model.name, model.model)]
            if not matches:
                raise ValueError(f"No model called {wanted!r}; /config list shows them")
            if len(matches) > 1:
                raise ValueError(f"{wanted!r} names more than one model; use its number from /config list")
            index = matches[0]
        model = entries[index][0]
        previous = self.model
        now = self.client.remove_model(index)
        if previous is not None and previous.name == model.name and now.name != model.name:
            self.transcript.model_changed(previous.name, now.name)
        self.app.request_layout()
        return f"removed {model.name}"

    def config_listing(self) -> str:
        """Return the models in the file as Markdown, with no token in it."""
        lines = [
            "| # | name | model | api | address | images | context window | compress at |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for index, (model, _) in enumerate(self.client.model_entries(), start=1):
            mark = " (current)" if model.active else ""
            lines.append(
                f"| {index} | {model.name}{mark} | `{model.model}` | {model.api} | {model.base_url or 'default'} "
                f"| {'yes' if model.multimodal else 'no'} | {model.context_window:,} "
                f"| {whole_if_whole(model.compact_percent)}% |"
            )
        return "\n".join(lines)
