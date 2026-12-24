"""Tests for the interactive `/hub` daemon editor modal and HubPage `e` wiring."""

from __future__ import annotations

import asyncio

import pytest

from zettcode.commands.hub import DAEMONS, GRAPH, HISTORY, SUBDAEMONS, Daemon, HubData, HubPage
from zettcode.commands.hub_edit import DaemonEditPage, DaemonEditTarget, DaemonPatch, ModelChoice
from zettcode.daemon import HARNESS_AGY
from zettcode.tui import Canvas, KeyEvent, MouseAction, MouseEvent, Rect, TextEvent, Theme
from zettcode.wire import HARNESS_CLAUDE_CODE, HARNESS_ZETTCODE

MODELS = (
    ModelChoice(
        name="alpha",
        model_id="alpha-1",
        efforts=("low", "medium", "high"),
        default_effort="medium",
        context_window=200_000,
    ),
    ModelChoice(
        name="kimi-k2",
        model_id="kimi-k2-id",
        efforts=("minimal", "max"),
        default_effort="minimal",
        context_window=1_000_000,
    ),
    ModelChoice(name="gamma", model_id="gamma-1", efforts=(), default_effort=None, context_window=128_000),
)


def _render_lines(widget: DaemonEditPage, width: int = 92, height: int = 24) -> list[str]:
    widget.layout(Rect(0, 0, width, height))
    canvas = Canvas(width, height)
    widget.render(canvas)
    return ["".join(cell.character for cell in row) for row in canvas.cells]


def _target(**changes: object) -> DaemonEditTarget:
    defaults: dict[str, object] = {
        "session_id": "01a1010f-1111-2222-3333-444444444444",
        "label": "reviewer",
        "status": "idle",
        "harness": HARNESS_ZETTCODE,
        "harness_title": "ZettCode",
        "workspace": "/tmp/project",
        "name": "reviewer",
        "title": "API review",
        "model": "alpha",
        "effort": "high",
        "permission": "safe",
        "system_prompt": "Check edge cases.",
    }
    defaults.update(changes)
    return DaemonEditTarget(**defaults)  # type: ignore[arg-type]


def test_edit_page_renders_grouped_sections_and_diff_badges() -> None:
    async def noop(_patch: DaemonPatch) -> None:
        return None

    page = DaemonEditPage(_target(), models=MODELS, on_save=noop, on_close=lambda: None)
    text = "\n".join(_render_lines(page))
    assert "IDENTITY" in text
    assert "RUNTIME" in text
    assert "ROLE" in text
    assert "reviewer" in text
    assert "ZettCode" in text
    assert "alpha" in text
    assert "200k ctx" in text
    assert not page.dirty

    page.name_editor.set_text("builder")
    assert page.dirty
    assert page.build_patch() == DaemonPatch(name="builder")
    dirty_text = "\n".join(_render_lines(page))
    assert "edited" in dirty_text


def test_switching_model_updates_effort_choices_and_reconciles_incompatible_effort() -> None:
    async def noop(_patch: DaemonPatch) -> None:
        return None

    page = DaemonEditPage(_target(model="alpha", effort="high"), models=MODELS, on_save=noop, on_close=lambda: None)
    assert page.available_efforts() == ("low", "medium", "high")

    # Focus model field and cycle right to kimi-k2.
    page._focus_field("model")
    assert page.capture_event(KeyEvent(key="right")) is True
    assert page.available_efforts() == ("minimal", "max")
    patch = page.build_patch()
    assert patch.model == "kimi-k2"
    assert patch.effort == "minimal"

    # Open inline model picker, type 'k' and 'i' (must not hijack j/k), then clear and filter to gamma.
    assert page.capture_event(KeyEvent(key="enter")) is True
    assert page._model_picker_open is True
    assert "SELECT MODEL" in "\n".join(_render_lines(page))
    assert page.capture_event(TextEvent(text="k")) is True
    assert page.capture_event(TextEvent(text="i")) is True
    assert page._model_picker_query == "ki"
    assert page.capture_event(KeyEvent(key="ctrl_u")) is True
    assert page.capture_event(TextEvent(text="g")) is True
    assert page.capture_event(KeyEvent(key="enter")) is True
    assert page._model_picker_open is False
    assert page.build_patch().model == "gamma"
    assert not page.can_edit("effort")


def test_editability_respects_stopped_working_and_external_daemons() -> None:
    async def noop(_patch: DaemonPatch) -> None:
        return None

    stopped = DaemonEditPage(_target(status="dead"), models=MODELS, on_save=noop, on_close=lambda: None)
    assert stopped.can_edit("name") and stopped.can_edit("title")
    assert not stopped.can_edit("model") and stopped.lock_reason("model") == "start first"
    assert not stopped.can_edit("effort") and stopped.lock_reason("effort") == "start first"
    assert stopped.can_edit("permission") and stopped.can_edit("system_prompt")

    working = DaemonEditPage(_target(status="working"), models=MODELS, on_save=noop, on_close=lambda: None)
    assert working.can_edit("model") and working.can_edit("effort")
    assert not working.can_edit("permission") and "busy" in working.lock_reason("permission")
    assert not working.can_edit("system_prompt") and "busy" in working.lock_reason("system_prompt")

    live_claude = DaemonEditPage(
        _target(status="idle", harness=HARNESS_CLAUDE_CODE, harness_title="Claude Code", permission="deny"),
        models=MODELS,
        on_save=noop,
        on_close=lambda: None,
    )
    assert live_claude.can_edit("name")
    assert not live_claude.can_edit("title") and live_claude.lock_reason("title") == "stop first"
    assert not live_claude.can_edit("model") and not live_claude.can_edit("permission")
    assert not live_claude.can_edit("system_prompt")

    stopped_claude = DaemonEditPage(
        _target(status="dead", harness=HARNESS_CLAUDE_CODE, harness_title="Claude Code", permission="deny"),
        models=MODELS,
        on_save=noop,
        on_close=lambda: None,
    )
    assert (
        stopped_claude.can_edit("name")
        and stopped_claude.can_edit("title")
        and stopped_claude.can_edit("system_prompt")
    )

    stopped_agy = DaemonEditPage(
        _target(status="dead", harness=HARNESS_AGY, harness_title="AGY", permission="auto"),
        models=MODELS,
        on_save=noop,
        on_close=lambda: None,
    )
    assert "permission" not in stopped_agy._fields
    assert not stopped_agy.can_edit("system_prompt")


@pytest.mark.asyncio
async def test_async_save_keeps_edits_on_error_and_closes_on_success() -> None:
    calls: list[DaemonPatch] = []
    closed: list[bool] = []
    fail_once = True

    async def save(patch: DaemonPatch) -> str | None:
        nonlocal fail_once
        calls.append(patch)
        if fail_once:
            fail_once = False
            raise RuntimeError("daemon is busy")
        return "updated"

    page = DaemonEditPage(_target(), models=MODELS, on_save=save, on_close=lambda: closed.append(True))
    page.title_editor.set_text("New title")
    page._focus_field("permission")
    page.capture_event(KeyEvent(key="right"))  # safe -> full

    assert "Save & Restart" in "\n".join(_render_lines(page))
    page.capture_event(KeyEvent(key="ctrl_s"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # First attempt failed: modal stays open with error banner and edits preserved.
    assert not closed
    assert page._error == "daemon is busy"
    assert "daemon is busy" in "\n".join(_render_lines(page))
    assert page.title_editor.text == "New title"

    # Second attempt succeeds and closes.
    page.capture_event(KeyEvent(key="ctrl_s"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert closed == [True]
    assert len(calls) == 2
    assert calls[-1] == DaemonPatch(title="New title", permission="full")


def test_hub_page_e_key_triggers_edit_and_respects_guards() -> None:
    edited: list[Daemon] = []
    daemon = Daemon(
        "01a1010f", "reviewer", "idle", model="alpha", workspace="/w", name="reviewer", parent_session_id="me"
    )
    stored = Daemon("01b2020f", "old", "offline", workspace="/w")
    page = HubPage(
        HubData(daemons=(daemon,), stored=(stored,), me_id="me"),
        on_close=lambda: None,
        on_edit=edited.append,
    )

    page._show(DAEMONS)
    assert page.capture_event(KeyEvent(key="e"), None) is True
    assert edited == [daemon]

    page._show(SUBDAEMONS)
    assert page.capture_event(KeyEvent(key="e"), None) is True
    assert len(edited) == 2

    # History has no daemon record to edit.
    page._show(HISTORY)
    assert page.capture_event(KeyEvent(key="e"), None) is True
    assert len(edited) == 2
    assert "no daemon to edit" in (page.subtitle or "")

    # Duplicate session ID across workspaces is refused (H34).
    dup = Daemon("01a1010f", "other", "idle", model="alpha", workspace="/w2", name="other")
    dup_page = HubPage(HubData(daemons=(daemon, dup)), on_close=lambda: None, on_edit=edited.append)
    dup_page._show(DAEMONS)
    assert dup_page.capture_event(KeyEvent(key="e"), None) is True
    assert len(edited) == 2
    assert "another daemon record uses this session id" in (dup_page.subtitle or "").lower()

    # Searching types 'e' into the query instead of opening edit.
    page._show(DAEMONS)
    page.capture_event(KeyEvent(key="/"), None)
    page.capture_event(KeyEvent(key="e"), None)
    assert page.queries[DAEMONS] == "e"
    assert len(edited) == 2
    assert GRAPH == 0
    assert Theme() is not None


def test_model_id_initial_starts_clean_and_mouse_clicks_and_narrow_layout_work() -> None:
    async def noop(_patch: DaemonPatch) -> None:
        return None

    # Matched by model_id ("kimi-k2-id") must start clean, not dirty.
    page = DaemonEditPage(
        _target(model="kimi-k2-id", effort="minimal"), models=MODELS, on_save=noop, on_close=lambda: None
    )
    assert not page.dirty

    # Multiline role editor renders all 3 rows aligned with "Role".
    page.role_editor.set_text("line1\nline2\nline3")
    lines = _render_lines(page, width=92, height=24)
    role_y = next(i for i, row in enumerate(lines) if "Role" in row)
    assert "line1" in lines[role_y]
    assert "line2" in lines[role_y + 1]
    assert "line3" in lines[role_y + 2]

    # Left-click (button=0) selects permission pill and triggers Save/Cancel.
    full_hit = next(h for h in page._option_hits if h.key == "permission" and h.value == "full")
    assert page.capture_event(MouseEvent(action=MouseAction.DOWN, x=full_hit.x, y=full_hit.y, button=0)) is True
    assert page.build_patch().permission == "full"

    # Locked editor on a working daemon gets empty Rect so mouse clicks cannot focus it.
    working = DaemonEditPage(_target(status="working"), models=MODELS, on_save=noop, on_close=lambda: None)
    _render_lines(working, width=92, height=24)
    assert working.role_editor.rect.empty

    # Wrapped single-paragraph role prompt navigates visual rows before leaving field.
    wrap_page = DaemonEditPage(_target(system_prompt="word " * 40), models=MODELS, on_save=noop, on_close=lambda: None)
    _render_lines(wrap_page, width=60, height=24)
    wrap_page._focus_field("system_prompt")
    wrap_page.role_editor.position = 0
    assert wrap_page.capture_event(KeyEvent(key="down")) is False  # stays inside wrapped editor
    assert wrap_page.focused_field == "system_prompt"

    # Narrow 40x12 layout keeps both Save and Cancel clickable.
    narrow = DaemonEditPage(_target(), models=MODELS, on_save=noop, on_close=lambda: None)
    narrow._focus_field("actions")
    _render_lines(narrow, width=40, height=12)
    action_values = {h.value for h in narrow._option_hits if h.key == "actions"}
    assert action_values == {"save", "cancel"}
