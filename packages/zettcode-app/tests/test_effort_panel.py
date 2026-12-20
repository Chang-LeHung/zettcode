"""The ``/effort`` panel: a knob that slides along a rail of levels, and applies the one it stops on."""

from __future__ import annotations

import asyncio

import pytest
from test_zettcode_app import (
    EFFORT_SECONDS,
    _announcements,
    _effort_page,
    _harness,
    _start_a_request,
    _stop,
    _type_command,
    _typed_while_running,
    app_module,
    build_app,
)

from zettcode.app.ui.widgets.effort_page import KNOB, LIT, SLIDE_SECONDS

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


class Clock:
    """A clock the test moves, standing in for the application's."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


async def open_panel(app=None, *, steps: Clock | None = None):
    app = app or build_app()
    harness = _harness(app)
    harness.render()
    if steps is not None:
        app.app.clock = steps
    await _type_command(app, harness, "/effort")
    return app, harness


def knob_column(harness) -> int:
    row = next(line for line in harness.render().text.splitlines() if KNOB in line)
    return row.index(KNOB)


def lit_cells(harness) -> int:
    row = next(line for line in harness.render().text.splitlines() if KNOB in line)
    return row.count(LIT)


async def test_the_panel_is_a_rail_with_a_node_and_a_name_for_every_level():
    app, harness = await open_panel()

    text = harness.render().text

    assert app.app.screens.top.name == "page"
    assert app.composer.text == "", "no menu and no subcommand: the panel is the choice"
    assert _effort_page(app).levels == LEVELS
    assert all(level in text for level in LEVELS)
    assert text.count(KNOB) == 1
    assert "now" in text, "the level in force is marked"
    assert _effort_page(app).level == "medium"


async def test_external_effort_picker_waits_for_confirmation_without_touching_native_effort(monkeypatch):
    from zettcode.harness import EffortOption, EffortOptions
    from zettcode.sdk.external_session import ForegroundSession

    app = build_app(fresh_session=True)
    harness = _harness(app)
    choice = next(item for item in app._external_model_choices() if item.model == "sonnet")
    app._use_foreground(choice)
    release = asyncio.Event()
    started = asyncio.Event()

    async def levels(workspace, vendor, model, *, workspace_write, collaboration_mode):
        assert (workspace_write, collaboration_mode) == (False, "default")
        assert (vendor, model) == (choice.harness, choice.model)
        return EffortOptions((EffortOption("low"), EffortOption("medium-high")))

    class Session:
        effort = "medium-high"

        async def efforts(self):
            return EffortOptions((EffortOption("low"), EffortOption("medium-high")))

        async def use_effort(self, effort):
            if effort == "unsupported":
                raise ValueError("vendor rejected effort")
            self.effort = effort

        def saved_effort(self):
            return self.effort

    session = Session()

    async def choose(workspace, vendor, model, effort, *, workspace_write, collaboration_mode):
        assert (workspace_write, collaboration_mode) == (False, "default")
        assert (vendor, model, effort) == (choice.harness, choice.model, "medium-high")
        started.set()
        await release.wait()
        return session

    monkeypatch.setattr(ForegroundSession, "draft_efforts", levels)
    monkeypatch.setattr(ForegroundSession, "create_with_effort", choose)
    native = app.client.effort
    await _type_command(app, harness, "/effort")
    page = _effort_page(app)
    assert page.levels == ("low", "medium-high") and page.current is None
    harness.press("right")
    harness.press("enter")
    await asyncio.wait_for(started.wait(), 2)
    assert app.foreground_session is None and not any("confirmed reasoning" in e.text for e in app.transcript.entries)
    assert app.submit("/effort low") is False
    release.set()
    await asyncio.wait_for(app.task, 2)
    assert app.foreground_session is session and app.client.effort == native
    assert any("confirmed reasoning effort medium-high" in e.text for e in app.transcript.entries)

    await _type_command(app, harness, "/effort unsupported")
    assert session.effort == "medium-high" and app.foreground_session is session
    assert any("vendor rejected effort" in e.text for e in app.transcript.entries)
    await _type_command(app, harness, "/effort")
    assert _effort_page(app).current == 1
    harness.press("left")
    harness.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert session.effort == "low" and app.client.effort == native


async def test_agy_picker_binds_without_selecting_and_keeps_title_on_rejection(monkeypatch):
    from types import SimpleNamespace

    from zettcode.app.ui.foreground import ForegroundChoice
    from zettcode.harness import EffortOption, EffortOptions
    from zettcode.harness_agy.catalog import AGY
    from zettcode.sdk.external_session import ForegroundSession

    app = build_app(fresh_session=True)
    drive = _harness(app)
    choice = ForegroundChoice("agy", "AGY", "vendor-model", "Vendor Model")
    app._foreground_catalog = (choice,)
    app._use_foreground(choice)
    app._session_title = "Previous title"
    monkeypatch.setattr(app_module, "external_backends", lambda: {"agy": SimpleNamespace(descriptor=AGY)})
    offered = EffortOptions((EffortOption("low"), EffortOption("medium")), "low")
    changes = []

    class Session:
        harness = "agy"
        id = "bound"
        model = "vendor-model"

        def saved_effort(self):
            return changes[-1] if changes else None

        def can_bind_broker_tools(self, *, allow_unbound=False):
            return True

        async def use_effort(self, level):
            if level not in {choice.id for choice in offered.options}:
                raise ValueError("AGY did not offer the requested thought_level option")
            changes.append(level)

        async def efforts(self):
            return offered

    bound = Session()

    async def bind(workspace, harness, model, *, workspace_write, collaboration_mode):
        assert (workspace, harness, model) == (app.client.workspace, choice.harness, choice.model)
        assert (workspace_write, collaboration_mode) == (False, "default")
        return bound, offered

    monkeypatch.setattr(ForegroundSession, "bind_efforts", bind)
    await _type_command(app, drive, "/effort")
    assert app.foreground_session is bound and not app._harness_draft
    assert _effort_page(app).levels == ("low", "medium") and not changes
    drive.press("right")
    drive.press("enter")
    await asyncio.wait_for(app.task, 2)
    assert changes == ["medium"] and app._foreground_effort == "medium"
    await _type_command(app, drive, "/effort unsupported")
    assert changes == ["medium"] and app._foreground_effort == "medium"
    assert app._session_title == "Previous title"
    assert any("did not offer" in entry.text for entry in app.transcript.entries)
    await _type_command(app, drive, "/effort")
    assert _effort_page(app).current == 1


async def test_the_arrows_only_slide_the_knob_and_change_nothing():
    app, harness = await open_panel()

    harness.press("right")
    harness.press("right")

    assert _effort_page(app).level == "xhigh"
    assert app.agent.effort == "medium", "nothing is applied until Enter"
    assert app._effort_animation is None, "and the header does not play its gauge for a preview"
    assert _announcements(app) == []


async def test_the_knob_travels_there_and_lights_the_rail_behind_it():
    clock = Clock()
    app, harness = await open_panel(steps=clock)
    page = _effort_page(app)
    start = knob_column(harness)
    lit_before = lit_cells(harness)

    harness.press("right")
    harness.press("right")
    harness.press("right")
    assert page.moving
    assert "effort-panel" in "".join(app.app.scheduler.animations), "the frame loop is kept awake while it moves"
    assert knob_column(harness) == start, "it sets off from where it was"

    clock.now += SLIDE_SECONDS * 0.4
    middle = knob_column(harness)
    assert start < middle, "on its way"
    assert lit_cells(harness) > lit_before, "the stretch behind it is lit as it goes"

    clock.now += SLIDE_SECONDS
    app.app.tick()
    arrived = knob_column(harness)
    assert middle < arrived
    assert not page.moving
    assert page._token not in app.app.scheduler.animations, "the slide token is given back when the knob arrives"
    assert page._fx_token in app.app.scheduler.animations, "while the max preview keeps its own token"


@pytest.mark.parametrize(
    ("level", "keys"),
    [("max", ("end", "left")), ("ultra", ("end",))],
)
async def test_the_max_and_ultra_preview_flows_on_the_frame_loop_and_gives_it_back(level: str, keys: tuple[str, ...]):
    """The live preview on ``max``/``ultra`` animates on the scheduler's own cadence, and stops cleanly.

    It holds the frame loop on its own token while the selected level has a preview (not only while the knob
    slides), so the rail wave and sparkles run at the same smooth rate as the knob; selecting an ordinary
    level, putting the panel away, covering the panel with another screen or unfocusing the window releases
    the token (reduced motion's release is pinned in ``test_under_reduced_motion_the_knob_jumps``).
    """
    from zettcode.tui import FocusEvent, Screen, Text

    clock = Clock()
    app, harness = await open_panel(steps=clock)
    page = _effort_page(app)
    assert page._fx_token not in app.app.scheduler.animations

    for key in keys:
        harness.press(key)
    assert page.level == level
    assert page._fx_token in app.app.scheduler.animations, "the preview keeps the frame loop awake"
    clock.now += SLIDE_SECONDS * 2
    app.app.tick()
    assert not page.moving
    assert page._token not in app.app.scheduler.animations, "the slide token is released when the knob arrives"
    assert page._fx_token in app.app.scheduler.animations, "and the preview token stays while it flows"
    assert page.on_tick() is True, "the preview changes every frame"

    app.app.dispatch(FocusEvent(focused=False))
    assert page.on_tick() is False
    assert page._fx_token not in app.app.scheduler.animations, "an unfocused window releases the preview token"
    app.app.dispatch(FocusEvent(focused=True))
    assert page.on_tick() is True
    assert page._fx_token in app.app.scheduler.animations, "and refocusing brings it back"

    covering = app.app.push_screen(Screen(Text("covering"), name="page", modal=True))
    assert page.on_tick() is False
    assert page._fx_token not in app.app.scheduler.animations, "a screen above the panel releases the preview token"
    app.app.pop_screen()
    assert app.app.screens.top is not covering
    assert page.on_tick() is True
    assert page._fx_token in app.app.scheduler.animations, "and uncovering the panel brings it back"

    app.app.reduced_motion = True
    assert page.on_tick() is False
    assert page._fx_token not in app.app.scheduler.animations, "turning reduced motion on releases the preview token"
    app.app.reduced_motion = False
    assert page.on_tick() is True
    assert page._fx_token in app.app.scheduler.animations

    harness.press("home")
    assert page.level == "off"
    assert page._token in app.app.scheduler.animations, "the slide token is held while the knob is moving"
    covering = app.app.push_screen(Screen(Text("covering"), name="page", modal=True))
    assert page.on_tick() is False
    assert page._token not in app.app.scheduler.animations, "a screen above the panel pauses the slide token too"
    app.app.pop_screen()
    assert page.on_tick() is True
    assert page._token in app.app.scheduler.animations, "and uncovering the panel resumes the slide"
    clock.now += SLIDE_SECONDS * 2
    app.app.tick()
    assert page._token not in app.app.scheduler.animations
    assert page._fx_token not in app.app.scheduler.animations, "an ordinary level releases the preview token"

    harness.press("end")
    assert page._fx_token in app.app.scheduler.animations
    harness.press("escape")
    assert page._fx_token not in app.app.scheduler.animations, "putting the panel away releases it too"


async def test_a_second_press_mid_slide_carries_on_from_where_the_knob_is():
    clock = Clock()
    app, harness = await open_panel(steps=clock)
    page = _effort_page(app)
    harness.press("right")
    clock.now += SLIDE_SECONDS * 0.5
    here = page.position()
    assert 3.0 < here < 4.0

    harness.press("right")

    assert page.position() == here, "no jump back to the node it was leaving"
    clock.now += SLIDE_SECONDS * 2
    assert page.position() == 5.0


async def test_it_stops_at_both_ends_of_the_scale():
    app, harness = await open_panel()
    page = _effort_page(app)

    for _ in range(12):
        harness.press("right")
    assert page.level == "ultra"
    for _ in range(12):
        harness.press("left")
    assert page.level == "off"
    harness.press("end")
    assert page.level == "ultra"
    harness.press("home")
    assert page.level == "off"


async def test_enter_applies_the_level_and_only_then_the_header_plays_its_gauge(monkeypatch):
    app = build_app()
    harness = _harness(app)
    harness.render()
    clock = [5_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    await _type_command(app, harness, "/effort")
    harness.press("right")
    assert app._effort_animation is None

    harness.press("enter")

    assert app.app.screens.top.name == "main"
    assert app.agent.effort == "high"
    assert app._effort_animation is not None, "the header's own animation starts once it is selected"
    assert "effort" in app.app.scheduler.animations
    clock[0] += EFFORT_SECONDS * 0.4
    middle = app._header_right().text
    assert middle.count("\u2501") + middle.count("\u2578") >= 1, middle
    assert _announcements(app) == ["Reasoning effort changed from medium to high."]

    clock[0] += EFFORT_SECONDS * 2
    app.settle_effort_animation()
    assert app._effort_animation is None
    assert app._header_right().text.strip().endswith("high")


async def test_enter_without_moving_changes_nothing():
    app, harness = await open_panel()

    harness.press("enter")

    assert app.app.screens.top.name == "main"
    assert app.agent.effort == "medium"
    assert _announcements(app) == []
    assert app._effort_animation is None


async def test_escape_puts_the_panel_away_and_applies_nothing():
    app, harness = await open_panel()
    harness.press("right")
    harness.press("right")

    harness.press("escape")

    assert app.app.screens.top.name == "main"
    assert app.agent.effort == "medium"
    assert _announcements(app) == []
    assert app._effort_animation is None
    assert not any(token.startswith("effort-panel") for token in app.app.scheduler.animations)


async def test_putting_the_panel_away_mid_slide_gives_the_frame_loop_back():
    app, harness = await open_panel(steps=Clock())
    harness.press("right")
    assert any(token.startswith("effort-panel") for token in app.app.scheduler.animations)

    harness.press("escape")

    assert not any(token.startswith("effort-panel") for token in app.app.scheduler.animations)


async def test_a_click_sends_the_knob_to_the_nearest_level():
    app, harness = await open_panel()
    harness.render()
    page = _effort_page(app)
    left, right = page._rail()
    column = page._column(page.levels.index("max"), left, right)

    harness.click(column + 1, page.rect.y + 5)

    assert page.level == "max"
    assert app.agent.effort == "medium"


async def test_under_reduced_motion_the_knob_jumps():
    app = build_app()
    app.app.reduced_motion = True
    app, harness = await open_panel(app)
    page = _effort_page(app)

    harness.press("right")

    assert not page.moving
    assert page.position() == 4.0
    assert not any(token.startswith("effort-panel") for token in app.app.scheduler.animations)

    harness.press("end")
    assert page.level == "ultra"
    assert not any(token.startswith("effort-panel") for token in app.app.scheduler.animations), (
        "reduced motion turns the live preview off and holds no frame-loop token"
    )


async def test_turning_on_reduced_motion_mid_slide_snaps_and_releases_the_slide_token():
    clock = Clock()
    app, harness = await open_panel(steps=clock)
    page = _effort_page(app)

    harness.press("right")
    assert page._token in app.app.scheduler.animations

    app.app.reduced_motion = True

    assert page.on_tick() is True, "the snapped knob is painted on the frame the toggle is seen"
    assert not page.moving
    assert page.position() == float(page.selected)
    assert page._token not in app.app.scheduler.animations
    assert page._fx_token not in app.app.scheduler.animations


async def test_over_a_running_request_enter_applies_the_level_and_plays_the_header_animation_beside_the_waiting_row(
    monkeypatch,
):
    app = build_app(block=True)
    harness = _harness(app)
    clock = [5_000.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    app.transcript.clock = lambda: clock[0]
    harness.render()
    await _start_a_request(harness)

    await _typed_while_running(app, harness, "/effort")
    harness.press("right")
    harness.press("enter")

    assert app.agent.effort == "high"
    assert app._effort_animation is not None, "the header's gauge plays beside the waiting row"
    assert {"activity", "effort"} <= set(app.app.scheduler.animations)
    before_frame = app.transcript.frame
    clock[0] += 0.5
    frame = harness.render().text
    assert "Processing" in frame, "the waiting row keeps painting"
    assert "\u2501" in frame or "\u2578" in frame, "and the gauge paints in the same frame"
    assert app.transcript.frame != before_frame, "the waiting row advanced through the tick loop"
    assert not app.task.done()
    clock[0] += EFFORT_SECONDS
    harness.render()
    assert app._effort_animation is None and "effort" not in app.app.scheduler.animations
    assert "activity" in app.app.scheduler.animations
    await _stop(app)


async def test_on_a_narrow_screen_the_knobs_name_is_always_written_and_nothing_runs_off_the_edge():
    app = build_app()
    app.app.resize(30, 14)
    app, harness = await open_panel(app)

    for _ in range(7):
        harness.press("right")
    text = harness.render().text

    assert _effort_page(app).level == "ultra"
    assert "ultra" in text
    assert all(len(line) <= 30 for line in text.splitlines())


async def test_a_typed_level_still_switches_at_once_without_a_panel():
    app = build_app()
    harness = _harness(app)

    await _type_command(app, harness, "/effort ultra")

    assert app.agent.effort == "ultra"
    assert app.app.screens.top.name == "main"
    asyncio.get_event_loop()  # the command has finished; nothing is left running
