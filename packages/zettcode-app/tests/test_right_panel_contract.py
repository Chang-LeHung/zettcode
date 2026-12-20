"""Tests for RightPanelProvider contract, TuiGroups registration, and TerminalLoader merging."""

from __future__ import annotations

from pathlib import Path

import pytest

from zettcode.app.plugins.loader import load_terminal_plugins
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.plugin_api import (
    MODE_BOT,
    MODE_GENERAL,
    BotRole,
    PluginContext,
    RightPanelContext,
    RightPanelProvider,
    TuiPlugin,
)
from zettcode.tui import Text, Widget


def _config(tmp_path: Path) -> ZettCodeConfig:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return ZettCodeConfig(
        workspace=ws,
        store=tmp_path / "store",
        models=(ModelConfig(model="fake-model", token="test-token"),),
    )


class _DummyPanel(RightPanelProvider):
    def __init__(self, name: str, *, modes: tuple[str, ...] = (MODE_BOT,), priority: int = 100) -> None:
        self.name = name
        self.title = name.title()
        self.modes = modes
        self.priority = priority

    def build(self, context: RightPanelContext) -> Widget:
        return Text(f"{self.name}:{context.mode}:{context.bot_id or '-'}")


def test_right_panel_provider_is_abc_and_matches_modes(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        RightPanelProvider()  # type: ignore[abstract]

    provider = _DummyPanel("bot-tasks", modes=(MODE_BOT,))
    bot_ctx = RightPanelContext(
        session_id="s1",
        mode=MODE_BOT,
        bot_id="bot-1",
        workspace=tmp_path,
        open_modal=lambda _w: None,
        notify=lambda _msg: None,
        request_refresh=lambda: None,
    )
    gen_ctx = RightPanelContext(
        session_id="s2",
        mode=MODE_GENERAL,
        bot_id=None,
        workspace=tmp_path,
        open_modal=lambda _w: None,
        notify=lambda _msg: None,
        request_refresh=lambda: None,
    )
    assert provider.matches(bot_ctx) is True
    assert provider.matches(gen_ctx) is False
    widget = provider.build(bot_ctx)
    assert isinstance(widget, Text)


def test_terminal_loader_merges_right_panels_by_priority_and_detects_clashes(tmp_path: Path) -> None:
    low_priority = _DummyPanel("panel-later", priority=200)
    high_priority = _DummyPanel("panel-first", priority=10)
    duplicate = _DummyPanel("panel-first", priority=50)
    role = BotRole(name="orchestrator", title="Orchestrator", description="Runs tasks", system_prompt="Delegate.")

    class _PluginOne(TuiPlugin):
        name = "p-one"

        def activate(self, ctx: PluginContext) -> None:
            ctx.agent.register_bot_role(role)
            assert ctx.tui is not None
            ctx.tui.register_right_panel(low_priority)

    class _PluginTwo(TuiPlugin):
        name = "p-two"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_right_panel(high_priority)

    class _PluginClash(TuiPlugin):
        name = "p-clash"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_right_panel(duplicate)

    bundle = load_terminal_plugins(
        _config(tmp_path),
        builtins=(_PluginOne, _PluginTwo, _PluginClash),
        entry_points=(),
    )
    assert bundle.bot_roles == (role,)
    assert [panel.name for panel in bundle.right_panels] == ["panel-first", "panel-later"]
    assert any("right panel panel-first is already registered" in reason for _, reason in bundle.failed)


def test_tui_groups_rejects_invalid_right_panel_registration(tmp_path: Path) -> None:
    bad_cases = [
        ("bad-name", _DummyPanel("Bad Name!"), "Right panel name"),
        ("padded-name", _DummyPanel(" bot-tasks "), "Right panel name"),
        ("bool-priority", _DummyPanel("panel-a", priority=True), "Right panel priority"),  # type: ignore[arg-type]
        ("none-priority", _DummyPanel("panel-b", priority=None), "Right panel priority"),  # type: ignore[arg-type]
        ("str-modes", _DummyPanel("panel-c", modes="bot"), "Right panel modes"),  # type: ignore[arg-type]
        ("upper-modes", _DummyPanel("panel-d", modes=("BOT",)), "Right panel mode"),
    ]
    bad_title = _DummyPanel("panel-title")
    bad_title.title = 123  # type: ignore[assignment]
    bad_cases.append(("int-title", bad_title, "Right panel title"))
    bad_auto = _DummyPanel("panel-auto")
    bad_auto.auto_open = "yes"  # type: ignore[assignment]
    bad_cases.append(("str-auto", bad_auto, "Right panel auto_open"))
    for plugin_name, panel, expected in bad_cases:

        class _BadPanelPlugin(TuiPlugin):
            name = plugin_name

            def activate(self, ctx: PluginContext, _panel: RightPanelProvider = panel) -> None:
                assert ctx.tui is not None
                ctx.tui.register_right_panel(_panel)

        bundle = load_terminal_plugins(_config(tmp_path), builtins=(_BadPanelPlugin,), entry_points=())
        assert bundle.right_panels == ()
        assert any(expected in reason for _, reason in bundle.failed), (plugin_name, bundle.failed)

    class _IntraDupPlugin(TuiPlugin):
        name = "intra-dup"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_right_panel(_DummyPanel("same-panel"))
            ctx.tui.register_right_panel(_DummyPanel("same-panel"))

    dup_bundle = load_terminal_plugins(_config(tmp_path), builtins=(_IntraDupPlugin,), entry_points=())
    assert dup_bundle.right_panels == ()
    assert any("Right panel already registered: same-panel" in reason for _, reason in dup_bundle.failed)
