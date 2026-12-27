"""Render-pass, bar, sidebar, key and effort-gauge caches: hits inside their window, never stale outside."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from zettcode.plugin_api.presenters import ToolDisplayMode
from zettcode.presenters.rows import ShellRows
from zettcode.session_mode import MODE_BOT
from zettcode.tui import (
    DARK,
    LIGHT,
    SPINNER,
    UNICODE_ICONS,
    Canvas,
    CompletionItem,
    MouseAction,
    MouseEvent,
    Rect,
    Screen,
    Style,
    TextArea,
    Widget,
)
from zettcode.tui.testing import Harness


def _shell_app(tmp_path: Path, *, plugins=None, config=None):
    """Build a real shell over the fakes, keeping every path under ``tmp_path``."""
    from test_zettcode_app import FakeClient, FakeConfig, FakeRuntime, rows_and_commands

    from zettcode.app.agent.agent import TerminalAgent
    from zettcode.app.ui.app import ZettCodeApp

    if config is None:
        config = FakeConfig(
            workspace=(tmp_path / "workspace").resolve(),
            store=(tmp_path / "sessions").resolve(),
            plugins_file=(tmp_path / "plugins.json").resolve(),
            plugins_dir=(tmp_path / "plugins").resolve(),
            harness_dir=(tmp_path / "harness").resolve(),
            update_file=(tmp_path / "update.json").resolve(),
            themes_dir=(tmp_path / "themes").resolve(),
        )
        config.workspace.mkdir(exist_ok=True)
    rows = plugins(config) if callable(plugins) else (plugins or rows_and_commands(config=config))
    app = ZettCodeApp(TerminalAgent(FakeRuntime(FakeClient([]), config=config, plugins=rows)))
    app.app.resize(100, 30)
    app.app.mount()
    return app


def _counting_shell_rows(monkeypatch, names: tuple[str, ...] = ("render_header_left", "render_header_right")):
    calls: list[str] = []
    for name in names:
        real = getattr(ShellRows, name)

        def wrapper(self, context, _real=real, _name=name):
            calls.append(_name)
            return _real(self, context)

        monkeypatch.setattr(ShellRows, name, wrapper)
    return calls


# -- render epoch ---------------------------------------------------------------------------------


def test_shell_context_is_built_once_per_render_pass_and_fresh_outside(tmp_path, monkeypatch):
    app = _shell_app(tmp_path)
    builds: list[int] = []
    real_build = app._build_shell_context

    def counting_build():
        builds.append(1)
        return real_build()

    monkeypatch.setattr(app, "_build_shell_context", counting_build)

    first = app._shell_context()
    second = app._shell_context()
    assert len(builds) == 2
    assert first is not second, "outside a render every read is fresh"

    builds.clear()
    app.app.render()
    assert len(builds) == 1, "every bar side in the pass shares one shell context"

    builds.clear()
    app.app.render()
    assert len(builds) == 1, "the next pass builds its own context, not the previous pass's"


def test_model_now_is_read_once_per_render_pass_and_fresh_outside(tmp_path, monkeypatch):
    from zettcode.app.ui.shell import ShellState

    app = _shell_app(tmp_path)
    reads: list[int] = []
    real_get = ShellState.model.fget

    def counting_get(self):
        reads.append(1)
        return real_get(self)

    monkeypatch.setattr(ShellState, "model", property(counting_get))

    app.app.render()
    assert len(reads) == 1, "one active-model read serves the header and status sides of a pass"

    reads.clear()
    app._model_now()
    app._model_now()
    assert len(reads) == 2, "outside a render the model is read every time"


# -- bar side caches ------------------------------------------------------------------------------


def test_static_builtin_header_sides_are_cached_across_frames_until_state_changes(tmp_path, monkeypatch):
    calls = _counting_shell_rows(monkeypatch)
    app = _shell_app(tmp_path)

    app.app.render()
    assert calls.count("render_header_left") == 1
    assert calls.count("render_header_right") == 1

    calls.clear()
    app.app.render()
    assert calls == [], "an unchanged frame reuses the static header sides instead of calling the builders"

    # Outside a render pass the side is painted fresh, never served from the render cache.
    app._header_left()
    app._header_left()
    assert calls.count("render_header_left") == 2

    # Displayed state changes invalidate the cached header side.
    app._session_title = "Renamed session"
    calls.clear()
    app.app.render()
    assert calls.count("render_header_left") == 1

    app.agent.runtime.config = replace(app.agent.runtime.config, statusline_hidden=("app",))
    calls.clear()
    app.app.render()
    assert calls.count("render_header_left") == 1
    assert calls.count("render_header_right") == 1


def test_plugin_segment_sides_are_never_cross_frame_cached(tmp_path, monkeypatch):
    plugin_calls: list[int] = []

    def plugin_header(context):
        plugin_calls.append(1)
        return "plug"

    calls = _counting_shell_rows(monkeypatch, ("render_header_left",))

    from test_zettcode_app import rows_and_commands

    def build(config):
        return rows_and_commands(extra=(("header", "right", plugin_header),), config=config)

    app = _shell_app(tmp_path, plugins=build)

    app.app.render()
    assert len(plugin_calls) == 1
    assert calls == ["render_header_left"]

    app.app.render()
    assert len(plugin_calls) == 2, "a custom plugin segment is rebuilt on every frame"
    assert calls == ["render_header_left"], "the builtin header left beside it stays cached"
    assert set(app._static_side_cache) == {("header", "left")}


def test_third_party_bar_segment_with_cache_key_reuses_painted_line_across_frames(tmp_path):
    from test_zettcode_app import rows_and_commands

    from zettcode.app.plugins import load_terminal_plugins
    from zettcode.plugin_api import PluginContext, TuiPlugin

    state = {"branch": "main"}
    calls: list[str] = []

    class CachedHeaderPlugin(TuiPlugin):
        name = "cached-header"

        def activate(self, ctx: PluginContext) -> None:
            assert ctx.tui is not None
            ctx.tui.register_header_right(
                lambda _ctx: (calls.append(state["branch"]), f"git:{state['branch']}")[1],
                name="git-branch",
                cache_key=lambda _ctx: state["branch"],
            )

    def build(config):
        from dataclasses import replace as dc_replace

        from zettcode.config import ModelConfig, ZettCodeConfig
        from zettcode.plugin_api.state import UiRow

        base = rows_and_commands(config=config)
        real_cfg = ZettCodeConfig(
            workspace=config.workspace,
            store=config.store,
            models=(ModelConfig(model="m", token="t"),),
            plugins_dir=config.plugins_dir,
            plugins_file=config.plugins_file,
        )
        loaded = load_terminal_plugins(real_cfg, builtins=(CachedHeaderPlugin,), entry_points=())

        rows = []
        for row in base.rows:
            if row.region == "header":
                extra_right = next(r.right for r in loaded.rows if r.region == "header")
                rows.append(UiRow("header", row.left, (*row.right, *extra_right)))
            else:
                rows.append(row)
        return dc_replace(base, rows=tuple(rows))

    app = _shell_app(tmp_path, plugins=build)

    app.app.render()
    assert calls == ["main"]
    assert ("header", "right") in app._static_side_cache

    # Unchanged cache_key reuses the cached line without calling the third-party builder again.
    app.app.render()
    app.app.render()
    assert calls == ["main"]

    # Changing the value returned by cache_key invalidates the side and repaints.
    state["branch"] = "feat/slots"
    app.app.render()
    assert calls == ["main", "feat/slots"]
    assert "git:feat/slots" in app._static_side_cache[("header", "right")][1].text

    # Returning None from cache_key opts out safely without crashing.
    state["branch"] = None  # type: ignore[assignment]
    app.app.render()
    app.app.render()
    assert len(calls) == 4


def test_side_is_reused_within_a_render_pass_but_not_outside(tmp_path, monkeypatch):
    holder: dict[str, object] = {}

    def plugin_header(context):
        app = holder["app"]
        holder["status"] = app._side("status", "left")
        return "plug"

    calls = _counting_shell_rows(monkeypatch, ("render_status_left",))

    from test_zettcode_app import rows_and_commands

    def build(config):
        return rows_and_commands(extra=(("header", "right", plugin_header),), config=config)

    app = _shell_app(tmp_path, plugins=build)
    holder["app"] = app

    app.app.render()
    assert calls == ["render_status_left"]
    assert holder["status"] is not None

    app.app.render()
    assert calls == ["render_status_left", "render_status_left"], "one build per pass, shared by both callers"

    # Outside a pass the epoch cache is dropped and every side call rebuilds its line.
    app._side("status", "left")
    assert app._side_epoch_cache is None
    app._side("status", "left")
    assert calls == ["render_status_left"] * 4


def test_bar_state_key_covers_every_displayed_field_and_ignores_the_animation_frame(tmp_path):
    from zettcode.plugin_api.state import Activity
    from zettcode.sdk.types import Usage

    app = _shell_app(tmp_path)
    base = app._shell_context()
    base_key = app._bar_state_key(base)
    other_theme = LIGHT if base.display.theme == DARK else DARK

    changes = [
        replace(base, config=replace(base.config, statusline_hidden=("app",))),
        replace(base, session=replace(base.session, id="other-id")),
        replace(base, session=replace(base.session, title="A title")),
        replace(base, session=replace(base.session, name="Other name")),
        replace(base, session=replace(base.session, workspace=Path("/elsewhere"))),
        replace(base, session=replace(base.session, handle="@other")),
        replace(base, session=replace(base.session, harness="codex")),
        replace(base, model=replace(base.model, config=None)),
        replace(base, model=replace(base.model, name="other-model")),
        replace(base, model=replace(base.model, effort="high")),
        replace(base, model=replace(base.model, efforts=("__other__",))),
        replace(base, activity=replace(base.activity, busy=not base.activity.busy)),
        replace(base, activity=replace(base.activity, status=Activity.RUNNING)),
        replace(base, activity=replace(base.activity, note="working")),
        replace(base, activity=replace(base.activity, auto_shell=not base.activity.auto_shell)),
        replace(base, activity=replace(base.activity, permission="full")),
        replace(base, activity=replace(base.activity, self_compact=not base.activity.self_compact)),
        replace(base, activity=replace(base.activity, usage=Usage(input_tokens=7))),
        replace(base, activity=replace(base.activity, tasks=(("pending", "step"),))),
        replace(base, activity=replace(base.activity, external_usage=(1, 2, 0.5))),
        replace(base, activity=replace(base.activity, external_mode="read-only")),
        replace(base, activity=replace(base.activity, external_tokens=(3, 4))),
        replace(base, activity=replace(base.activity, external_speed=12.0)),
        replace(base, display=replace(base.display, theme=other_theme)),
        replace(base, display=replace(base.display, width=base.display.width + 1)),
        replace(base, display=replace(base.display, height=base.display.height + 1)),
        replace(base, display=replace(base.display, screen="page")),
        replace(base, display=replace(base.display, scrolled_up=not base.display.scrolled_up)),
    ]
    for changed in changes:
        assert app._bar_state_key(changed) != base_key

    # The animation counter changes every tick and is deliberately not part of the header state.
    same_frame = replace(base, activity=replace(base.activity, frame=base.activity.frame + 1))
    assert app._bar_state_key(same_frame) == base_key


def test_bar_state_key_compares_the_workspace_as_displayed_text_not_by_path_equality(tmp_path):
    from pathlib import PureWindowsPath

    app = _shell_app(tmp_path)
    base = app._shell_context()
    upper = replace(base, session=replace(base.session, workspace=PureWindowsPath("Q:/ZettCase/Alpha")))
    lower = replace(base, session=replace(base.session, workspace=PureWindowsPath("q:/zettcase/alpha")))
    assert upper.session.workspace == lower.session.workspace, "Windows path equality ignores case"
    assert app._bar_state_key(upper) != app._bar_state_key(lower)


# -- effort gauge short-circuit --------------------------------------------------------------------


def test_effort_gauge_does_not_read_the_active_model_without_an_animation(tmp_path, monkeypatch):
    from zettcode.app.ui.shell import ShellState

    app = _shell_app(tmp_path)
    assert app._effort_animation is None

    def explode(self):
        raise AssertionError("the active model must not be read when no effort animation is running")

    monkeypatch.setattr(ShellState, "model", property(explode))
    assert app._effort_gauge() is None


def test_effort_gauge_with_an_animation_still_reads_the_model_and_returns_a_frame(tmp_path):
    from time import monotonic

    app = _shell_app(tmp_path)
    app._effort_animation = ("low", "high", monotonic())
    assert app._effort_gauge() is not None
    app._effort_animation = ("high", "max", monotonic())
    assert app._effort_gauge() is not None


# -- shortcut hint caches -------------------------------------------------------------------------


class _FakeTask:
    def __init__(self) -> None:
        self.finished = False

    def done(self) -> bool:
        return self.finished


def _assert_cache_invalidates(app, apply, undo, *, key_changes: bool = True) -> None:
    before_key = app._shortcut_state_key()
    before_hints = app._shortcut_hints()
    before_sidebar = app._sidebar_shortcut_hints()
    apply()
    try:
        if key_changes:
            assert app._shortcut_state_key() != before_key
        hints = app._shortcut_hints()
        assert hints == app._build_shortcut_hints()
        assert app._shortcut_hints() is hints, "an unchanged state reuses the cached tuple"
        sidebar = app._sidebar_shortcut_hints()
        assert sidebar == app._build_sidebar_shortcut_hints()
        assert app._sidebar_shortcut_hints() is sidebar
    finally:
        undo()
    assert app._shortcut_state_key() == before_key
    assert app._shortcut_hints() == before_hints
    assert app._sidebar_shortcut_hints() == before_sidebar


def _temporary_attribute(obj, name: str, value):
    missing = object()
    previous = obj.__dict__.get(name, missing) if hasattr(obj, "__dict__") else missing

    def apply() -> None:
        setattr(obj, name, value)

    def undo() -> None:
        if previous is missing:
            if name in getattr(obj, "__dict__", {}):
                delattr(obj, name)
        else:
            setattr(obj, name, previous)

    return apply, undo


def _temporary_method(obj, name: str, replacement):
    previous = obj.__dict__.get(name)

    def apply() -> None:
        setattr(obj, name, replacement)

    def undo() -> None:
        if previous is None:
            if name in obj.__dict__:
                delattr(obj, name)
        else:
            setattr(obj, name, previous)

    return apply, undo


def test_shortcut_hint_caches_hit_when_unchanged_and_rebuild_on_state_changes(tmp_path, monkeypatch):
    import zettcode.app.ui.keys as keys_module
    from zettcode.app.ui.shell import ASK_SCREEN, PAGE_SCREEN

    app = _shell_app(tmp_path)
    calls: list[int] = []
    real_choices = keys_module.shortcut_choices

    def counting_choices(**kwargs):
        calls.append(1)
        return real_choices(**kwargs)

    monkeypatch.setattr(keys_module, "shortcut_choices", counting_choices)

    first = app._shortcut_hints()
    assert app._shortcut_hints() is first
    assert len(calls) == 1, "unchanged frames do not rebuild the hint list"
    sidebar_first = app._sidebar_shortcut_hints()
    assert app._sidebar_shortcut_hints() is sidebar_first
    assert len(calls) == 1

    mutations: list[tuple] = []

    def add(apply, undo, key_changes: bool = True) -> None:
        mutations.append((apply, undo, key_changes))

    add(*_temporary_attribute(app, "_busy", True))
    add(*_temporary_attribute(app, "_updating", True))

    task = _FakeTask()

    def attach_task() -> None:
        app._busy = True
        app._task = task

    def detach_task() -> None:
        app._busy = False
        app._task = None

    add(attach_task, detach_task)

    def push_page() -> None:
        app.app.push_screen(Screen(Widget(), name=PAGE_SCREEN))

    def pop_page() -> None:
        while len(app.app.screens) > 1:
            app.app.pop_screen()

    add(push_page, pop_page)

    def push_ask() -> None:
        app.app.push_screen(Screen(Widget(), name=ASK_SCREEN, modal=True))

    add(push_ask, pop_page)

    def push_editor() -> None:
        app.app.push_screen(Screen(TextArea(), name=PAGE_SCREEN, modal=True))

    add(push_editor, pop_page)

    def focus_sidebar() -> None:
        app.app.focus(app._ensure_sidebar())

    def restore_focus() -> None:
        app.app.focus(app.composer)

    add(focus_sidebar, restore_focus)

    add(*_temporary_method(app, "_right_panel_focused", lambda: True))

    def open_menu() -> None:
        app.completions.set_items((CompletionItem("/help", "help"),))

    def close_menu() -> None:
        app.completions.set_items(())

    add(open_menu, close_menu)
    add(*_temporary_method(app.view, "has_selection", lambda: True))

    def scroll_up() -> None:
        app.view.follow_tail = False

    def follow_tail() -> None:
        app.view.follow_tail = True

    add(scroll_up, follow_tail)

    def add_follow_up() -> None:
        app._follow_ups.append(object())

    def remove_follow_up() -> None:
        app._follow_ups.pop()

    add(add_follow_up, remove_follow_up)
    add(*_temporary_attribute(app, "_follow_up_selected", 0))

    def rebind_quit() -> None:
        app._keybinds["quit"] = "ctrl_q"

    quit_before = app._keybinds["quit"]

    def restore_quit() -> None:
        app._keybinds["quit"] = quit_before

    add(rebind_quit, restore_quit)

    def unbind_quit() -> None:
        app._unbound_keybinds.add("quit")

    def bind_quit() -> None:
        app._unbound_keybinds.discard("quit")

    add(unbind_quit, bind_quit)

    focused = app.app.focused_widget()
    assert focused is not None

    def capture_key() -> None:
        focused.capturing = True

    def release_key() -> None:
        del focused.capturing

    add(capture_key, release_key)
    add(*_temporary_attribute(app, "_sidebar_visible", True))

    class _SummaryWorkbench:
        def global_summary(self):
            return (1, 0, 0)

        def active_session(self):
            return None

    def announce_alert() -> None:
        app._workbench = _SummaryWorkbench()

    def clear_alert() -> None:
        app._workbench = None

    add(announce_alert, clear_alert)

    for apply, undo, key_changes in mutations:
        _assert_cache_invalidates(app, apply, undo, key_changes=key_changes)


def test_shortcut_state_key_tracks_task_completion_and_hidden_hints(tmp_path):
    app = _shell_app(tmp_path)
    task = _FakeTask()
    app._busy = True
    app._task = task
    running_key = app._shortcut_state_key()
    running = app._shortcut_hints()
    assert running == app._build_shortcut_hints()
    assert any(hint.label == "interrupt" for hint in running)

    task.finished = True
    assert app._shortcut_state_key() != running_key
    finished = app._shortcut_hints()
    assert finished == app._build_shortcut_hints()
    assert not any(hint.label == "interrupt" for hint in finished)

    app._busy = False
    app._task = None

    # Keybind changes feed the enriched sidebar footer hints (thinking / paste image).
    before = app._sidebar_shortcut_hints()
    app._keybinds["toggle_thinking"] = ""
    after = app._sidebar_shortcut_hints()
    assert after is not before
    assert after == app._build_sidebar_shortcut_hints()
    assert not any(label == "thinking" for _, label in after[1])
    app._keybinds["toggle_thinking"] = "ctrl_t"

    app._keybinds["attach_image"] = "alt_v"
    repasted = app._sidebar_shortcut_hints()
    assert repasted == app._build_sidebar_shortcut_hints()
    assert any(label == "paste img" for _, label in repasted[1])


def test_shortcut_state_key_tracks_foldable_tools_and_tool_display(tmp_path):
    app = _shell_app(tmp_path)
    base_key = app._shortcut_state_key()
    base = app._shortcut_hints()
    assert base[0].label == "jump to message"

    app.transcript.start_tool("call-1", "bash", {"command": "echo hi"})
    app.transcript.complete_tool("call-1", "hi", wait=False)
    assert app.transcript.has_foldable_tools
    assert app._shortcut_state_key() != base_key
    with_tools = app._shortcut_hints()
    assert with_tools == app._build_shortcut_hints()
    assert with_tools != base
    assert with_tools[0].label == "fold tools"

    app.transcript.set_tool_display(ToolDisplayMode.COMPACT)
    compact = app._shortcut_hints()
    assert compact == app._build_shortcut_hints()
    assert compact != with_tools
    assert compact[0].label == "expand tools"


def test_a_followups_list_changes_the_shortcut_state_key_and_hints(tmp_path):
    app = _shell_app(tmp_path)
    before_key = app._shortcut_state_key()
    assert any(hint.label == "jump to message" for hint in app._shortcut_hints())

    app._follow_ups.append(object())
    assert app._shortcut_state_key() != before_key
    hints = app._shortcut_hints()
    assert hints == app._build_shortcut_hints()
    assert not any(hint.label == "jump to message" for hint in hints)


# -- sidebar session-row canvas cache -------------------------------------------------------------


def _make_sidebar(workbench, **kwargs):
    from zettcode.app.ui.widgets.workspace_sidebar import WorkspaceSidebar

    return WorkspaceSidebar(
        workbench,
        on_activate=lambda _key: None,
        on_new_session=lambda _ws: None,
        on_toggle_collapse=lambda _ws: None,
        on_toggle_show_all=lambda _ws: None,
        on_toggle_pin_workspace=lambda _ws: None,
        on_toggle_pin_session=lambda _key: None,
        on_close_session=lambda _key: None,
        on_add_workspace=lambda: None,
        on_leave=lambda: None,
        on_collapse_history=lambda _ws: None,
        on_collapse_all=lambda: None,
        on_resize=lambda _delta: None,
        **kwargs,
    )


def _session_workbench(tmp_path: Path):
    from zettcode.app.agent.workbench import TuiSessionState, WorkbenchState

    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    now = [1_000.0]
    workbench = WorkbenchState(workspace, now=now[0], clock=lambda: now[0])
    workbench.ensure_workspace(workspace, added_at=900.0)
    workbench.add_session(
        TuiSessionState("native:idle", workspace, session_id="idle", title="Idle session", last_activity_at=995.0)
    )
    workbench.add_session(
        TuiSessionState(
            "native:active",
            workspace,
            session_id="active",
            title="中文标题 mixed width and a long title that truncates in a narrow row",
            status="working",
            pinned=True,
            locked=True,
            last_activity_at=950.0,
        )
    )
    workbench.add_session(
        TuiSessionState(
            "native:attention",
            workspace,
            session_id="attention",
            title="Needs approval",
            status="waiting_approval",
            unread=True,
            last_activity_at=0.0,
        )
    )
    workbench.add_session(
        TuiSessionState(
            "native:external",
            workspace,
            session_id="external",
            title="External session",
            runtime_kind="external",
            harness_id="codex",
            status="idle",
            last_activity_at=900.0,
        )
    )
    workbench.add_session(
        TuiSessionState(
            "native:bot",
            workspace,
            session_id="bot",
            title="Bot session",
            mode=MODE_BOT,
            status="idle",
            last_activity_at=880.0,
        )
    )
    workbench.activate_session("native:active")
    return workbench, workspace, now


def _sidebar_pair(tmp_path: Path, *, width: int = 34, height: int = 18, theme=DARK, now=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    workbench, workspace, clock = _session_workbench(tmp_path)
    if now is not None:
        clock[0] = now
    cached = _make_sidebar(workbench)
    plain = _make_sidebar(workbench)
    plain._row_canvas_cache = None
    cached_harness = Harness(cached, width=width, height=height, theme=theme, clock=lambda: clock[0])
    plain_harness = Harness(plain, width=width, height=height, theme=theme, clock=lambda: clock[0])
    return workbench, workspace, clock, cached, plain, cached_harness, plain_harness


def _render_pair(cached, plain, cached_harness, plain_harness) -> list[list[object]]:
    """Tick and paint both sidebars with the same spinner frame and compare their frames cell by cell."""
    cached._spinner_index = plain._spinner_index
    cached._last_spinner_at = 0.0
    plain._last_spinner_at = 0.0
    cached_harness.render()
    plain_harness.render()
    cached_cells = cached_harness.app.render().cells
    assert cached_cells == plain_harness.app.render().cells
    return cached_cells


def _session_row_y(sidebar, session_key: str) -> int:
    rows = sidebar.build_rows()
    list_y, _list_height = sidebar._list_bounds()
    index = next(i for i, row in enumerate(rows) if row.kind == "session" and row.session_key == session_key)
    return list_y + index - sidebar._scroll_top


def test_cached_sidebar_rows_match_uncached_painting_across_states_and_themes(tmp_path):
    workbench, _workspace, clock, cached, plain, cached_harness, plain_harness = _sidebar_pair(tmp_path)

    def render_both() -> None:
        _render_pair(cached, plain, cached_harness, plain_harness)

    render_both()
    assert cached._row_canvas_cache, "a cold render fills the row cache"

    # Warm hits must be cell-for-cell identical to fresh painting.
    render_both()

    # Hover over a session row.
    y = _session_row_y(cached, "native:idle")
    hover = MouseEvent(action=MouseAction.MOVE, x=cached.rect.x + 2, y=y, button=3)
    cached_harness.dispatch(hover)
    plain_harness.dispatch(hover)
    render_both()

    # Focus the sidebar: selection styles and row selection change.
    cached_harness.focus(cached)
    plain_harness.focus(plain)
    render_both()

    # Age text changes with the clock.
    clock[0] += 120.0
    render_both()

    # Session state changes invalidate their cached rows.
    workbench.sessions["native:idle"].title = "Renamed idle session"
    workbench.sessions["native:idle"].unread = True
    workbench.sessions["native:active"].status = "idle"
    workbench.sessions["native:attention"].status = "idle"
    workbench.sessions["native:attention"].pinned = True
    render_both()

    # The palette and icon set identity are part of every row key.
    cached_harness.app.theme = LIGHT
    plain_harness.app.theme = LIGHT
    cached_harness.app.icons = UNICODE_ICONS
    plain_harness.app.icons = UNICODE_ICONS
    render_both()

    # A width change rewrites the row width and the age-column threshold.
    cached_harness.resize(24, 18)
    plain_harness.resize(24, 18)
    render_both()
    cached_harness.resize(40, 18)
    plain_harness.resize(40, 18)
    render_both()


def test_cached_sidebar_rows_match_uncached_painting_on_both_canvas_backends(tmp_path):
    for use_rust in (False, True):
        _workbench, _workspace, _clock, cached, plain, cached_harness, plain_harness = _sidebar_pair(
            tmp_path / f"backend-{int(use_rust)}", width=34, height=18, theme=LIGHT
        )

        def render_into(sidebar, _use_rust=use_rust) -> list[list[object]]:
            canvas = Canvas(sidebar.rect.width, sidebar.rect.height, _use_rust=_use_rust)
            if sidebar.theme.background is not None:
                canvas.fill(0, 0, canvas.width, canvas.height, Style(background=sidebar.theme.background))
            sidebar.layout(Rect(0, 0, canvas.width, canvas.height))
            sidebar.render(canvas)
            return canvas.cells

        assert render_into(cached) == render_into(plain)
        assert render_into(cached) == render_into(plain)  # warm hit agrees too
        cached_harness.app.close()
        plain_harness.app.close()


def test_cached_sidebar_rows_blit_whole_rows_and_invalidate_on_spinner_and_reduced_motion(tmp_path, monkeypatch):
    workbench, _workspace, _clock, cached, plain, cached_harness, plain_harness = _sidebar_pair(
        tmp_path, width=34, height=18
    )
    _render_pair(cached, plain, cached_harness, plain_harness)

    blits: list[tuple[int, int]] = []
    real_blit = Canvas.blit_row

    def counting_blit(self, source, x, y, *args, **kwargs):
        blits.append((x, y))
        return real_blit(self, source, x, y, *args, **kwargs)

    monkeypatch.setattr(Canvas, "blit_row", counting_blit)
    _render_pair(cached, plain, cached_harness, plain_harness)
    session_rows = sum(1 for row in cached.build_rows() if row.kind == "session")
    assert len(blits) >= session_rows, "a warm render copies cached session rows instead of repainting them"

    # Spinner index is part of a working row's key.
    current = cached_harness.app.render().cells
    cached._spinner_index = plain._spinner_index = (cached._spinner_index + 1) % len(SPINNER)
    after_cached = cached_harness.app.render().cells
    after_plain = plain_harness.app.render().cells
    assert after_cached != current
    assert after_cached == after_plain

    # Reduced motion swaps the spinner for the static working glyph.
    cached_harness.app.reduced_motion = True
    plain_harness.app.reduced_motion = True
    _render_pair(cached, plain, cached_harness, plain_harness)


def test_sidebar_row_canvas_cache_clears_when_it_reaches_its_bound(tmp_path):
    from zettcode.app.ui.widgets.workspace_sidebar import _ROW_CANVAS_CACHE_LIMIT

    workbench, _workspace, _clock, cached, _plain, cached_harness, _plain_harness = _sidebar_pair(tmp_path)
    cached._row_canvas_cache = {("stale", index): Canvas(1, 1) for index in range(_ROW_CANVAS_CACHE_LIMIT)}
    cached_harness.render()
    cache = cached._row_canvas_cache
    assert cache is not None
    assert len(cache) < _ROW_CANVAS_CACHE_LIMIT
    assert all(key[0] != "stale" for key in cache), "a full cache is cleared before the new rows are stored"
    assert len(cache) == sum(1 for row in cached.build_rows() if row.kind == "session")


def test_inactive_hint_groups_cache_tracks_hints_and_hint_keys(tmp_path):
    from zettcode.app.agent.workbench import WorkbenchState

    workbench = WorkbenchState(tmp_path, now=0.0, clock=lambda: 0.0)
    calls: list[int] = []
    pinned = (("Shift+Tab", "focus"), ("Ctrl+\\", "toggle"))
    sliding = (("Alt+↑/↓", "prev/next"), ("Ctrl+C/Esc", "interrupt"), ("Ctrl+X !", "next alert"))
    current = [(pinned, sliding)]

    def hints():
        calls.append(1)
        return current[0]

    sidebar = _make_sidebar(workbench, shortcut_hints=hints)
    first = sidebar._inactive_hint_groups()
    assert first[0] == pinned and first[1] == (("Ctrl+X !", "next alert"),)
    assert first[2][0] == ("Ctrl+X", "menu")
    assert ("Ctrl+C/Esc", "interrupt") in first[2]

    assert sidebar._inactive_hint_groups() is first
    assert len(calls) == 2, "the hint callback runs to form the key, the grouping work is reused"

    sidebar.set_keybind_hints(focus="Shift+Tab", toggle="Ctrl+\\", chord="Ctrl+Q")
    chord_changed = sidebar._inactive_hint_groups()
    assert chord_changed is not first
    assert chord_changed[2][0] == ("Ctrl+Q", "menu")

    current[0] = (pinned, (("F2", "next alert"), *sliding))
    hint_changed = sidebar._inactive_hint_groups()
    assert hint_changed is not chord_changed
    assert hint_changed[1] == (("F2", "next alert"), ("Ctrl+X !", "next alert"))

    # With no shortcut callback the raw focus/toggle/chord keys are the cache key.
    sidebar._shortcut_hints = None
    raw = sidebar._inactive_hint_groups()
    assert sidebar._inactive_hint_groups() is raw
    assert raw[0] == (("Shift+Tab", "focus"),)
    assert ("Ctrl+Q", "menu") in raw[2] and ("Ctrl+\\", "hide") in raw[2]
    sidebar.set_keybind_hints(focus="BackTab", toggle="Ctrl+\\", chord="Ctrl+Q")
    updated = sidebar._inactive_hint_groups()
    assert updated is not raw
    assert updated[0] == (("BackTab", "focus"),)
