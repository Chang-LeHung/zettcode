"""The ``/usage`` page: how its numbers are drawn, how its keys move, and that the command opens it."""

from __future__ import annotations

import colorsys
from datetime import date, timedelta
from pathlib import Path

import pytest
from zett_agent.messages import AssistantMessage, UserMessage
from zett_agent.model import ModelUsage

from zettcode.app.plugins.loader import terminal_context
from zettcode.commands.plugin import CommandsPlugin
from zettcode.commands.usage import UsageCommand
from zettcode.commands.usage_page import UsagePage
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.engine.storage import SessionStore
from zettcode.plugin_api import USAGE_LEDGER
from zettcode.plugin_api.commands import CommandContext
from zettcode.presenters import usage_charts as charts
from zettcode.sdk.client import Client
from zettcode.sdk.types import (
    DayTotals,
    GlobalUsage,
    ModelTotals,
    SessionTotals,
    Totals,
    WorkspaceTotals,
    WorkspaceUsage,
)
from zettcode.tui import DARK, LIGHT, TuiApp
from zettcode.tui.core.events import MouseAction, MouseEvent
from zettcode.tui.render import blend, parse_hex
from zettcode.tui.testing import Harness
from zettcode.tui.testing.snapshot import render_block

TODAY = date(2026, 10, 16)  # a Friday


def tally(total_in: int, total_out: int = 0, requests: int = 1) -> Totals:
    return Totals(requests=requests, input_tokens=total_in, output_tokens=total_out)


def ledger_of(
    days: dict[date, Totals] | None = None, models: dict[str, Totals] | None = None, sessions=()
) -> WorkspaceUsage:
    from zettcode.sdk.translation import sum_totals

    counted = list((models or days or {}).values())
    total = sum_totals(counted)
    return WorkspaceUsage(
        sessions=tuple(sessions),
        models=tuple(ModelTotals(name, t) for name, t in (models or {}).items()),
        days=tuple(DayTotals(day, t) for day, t in (days or {}).items()),
        total=total,
    )


def text_of(line) -> str:
    return "".join(piece for piece, _ in line)


def hls(colour: str) -> tuple[float, float, float]:
    return colorsys.rgb_to_hls(*(channel / 255 for channel in parse_hex(colour)))


def distance(first: str, second: str) -> float:
    return sum((a - b) ** 2 for a, b in zip(parse_hex(first), parse_hex(second), strict=True)) ** 0.5


# -- numbers and bars --------------------------------------------------------
@pytest.mark.parametrize(
    ("count", "written"),
    [
        (0, "0"),
        (999, "999"),
        (1000, "1.00K"),
        (12_345, "12.3K"),
        (999_400, "999K"),
        (999_600, "1.00M"),
        (1_460_000_000, "1.46B"),
        (2_000_000_000_000, "2.00T"),
        (10**15, "1000T"),
    ],
)
def test_a_count_is_written_in_three_digits_with_a_unit(count, written):
    assert charts.compact(count) == written


def test_a_bar_is_whole_blocks_and_one_partial_and_never_longer_than_its_track():
    assert charts.bar(10, 10, 8) == "\u2588" * 8
    assert charts.bar(5, 10, 8) == "\u2588" * 4
    assert charts.bar(1, 8 * 8, 8) == "\u258f", "an eighth of a cell"
    assert charts.bar(99, 10, 8) == "\u2588" * 8, "a value past the maximum is held at the track"
    assert charts.bar(0, 10, 8) == "" and charts.bar(5, 0, 8) == "" and charts.bar(5, 10, 0) == ""


def test_a_tiny_value_still_shows_next_to_a_huge_one():
    assert charts.bar(1, 10**9, 20) == "\u258f"


def test_a_square_root_scale_lifts_small_values_off_the_floor():
    assert len(charts.bar(1, 100, 20, curve=0.5)) > len(charts.bar(1, 100, 20))


def test_a_meter_fills_its_track_so_columns_line_up():
    for value in (0, 1, 50, 100):
        line = charts.meter(value, 100, 12, "input")
        assert charts.line_width(line) == 12


# -- the calendar ------------------------------------------------------------
def test_a_calendar_week_opens_on_sunday():
    assert charts.week_start(TODAY) == date(2026, 10, 11)
    assert charts.week_start(date(2026, 10, 11)) == date(2026, 10, 11)
    assert charts.week_start(date(2026, 10, 17)) == date(2026, 10, 11)


def test_the_calendar_ends_on_the_week_of_today_and_fits_the_page():
    assert charts.weeks_that_fit(100) == 48
    assert charts.weeks_that_fit(1000) == charts.MAX_WEEKS
    assert charts.weeks_that_fit(2) == 1
    assert charts.first_day(TODAY, 1) == date(2026, 10, 11)
    assert charts.first_day(TODAY, 3) == date(2026, 9, 27)


def test_shades_follow_the_quartiles_of_the_days_that_were_used():
    days = {TODAY - timedelta(days=n): tally(100 * (n + 1)) for n in range(8)}
    days[TODAY - timedelta(days=20)] = tally(0)

    shades = charts.levels(days)

    assert TODAY - timedelta(days=20) not in shades, "a day that spent nothing has no shade"
    assert set(shades.values()) == {1, 2, 3, 4}
    assert shades[TODAY - timedelta(days=7)] == 4 and shades[TODAY] == 1


def test_a_single_used_day_is_shaded_and_no_day_is_not():
    assert charts.levels({TODAY: tally(5)}) == {TODAY: 1}
    assert charts.levels({}) == {}


def test_streaks_count_runs_of_used_days_and_do_not_break_at_midnight():
    used = {TODAY - timedelta(days=n): tally(1) for n in (1, 2, 3, 10, 11)}

    assert charts.streaks(used, TODAY) == (3, 3), "yesterday still carries the run into a day not yet used"
    used[TODAY] = tally(1)
    assert charts.streaks(used, TODAY) == (4, 4)
    del used[TODAY - timedelta(days=1)]
    assert charts.streaks(used, TODAY) == (2, 1)
    assert charts.streaks({}, TODAY) == (0, 0)


def test_the_calendar_draws_seven_rows_a_square_for_every_day_up_to_today_and_a_legend():
    days = {TODAY: tally(100), TODAY - timedelta(days=1): tally(1)}
    head, body, start, weeks = charts.calendar_tab(ledger_of(days=days), 60, TODAY, TODAY)

    rows = body[1:8]
    assert weeks == charts.weeks_that_fit(60) and start == charts.first_day(TODAY, weeks)
    assert all(line_cells(row) == weeks for row in rows[:5]), "Sunday to Thursday have a day in the last week"
    assert line_cells(rows[5]) == weeks, "Friday is today"
    assert line_cells(rows[6]) == weeks - 1, "Saturday has not happened yet"
    assert text_of(body[9]).strip().startswith("Less") and text_of(body[9]).strip().endswith("More")
    assert "Fri 16 Oct 2026" in text_of(body[11])
    assert "2 active days" in text_of(body[12])
    assert "All models" in text_of(head[0])


def line_cells(row) -> int:
    return sum(piece.count("\u25a0") for piece, _ in row)


def test_the_chosen_day_is_marked_and_the_others_are_not():
    days = {TODAY: tally(100)}
    _, body, _, _ = charts.calendar_tab(ledger_of(days=days), 40, TODAY, TODAY - timedelta(days=1))

    marked = [(piece, role) for row in body[1:8] for piece, role in row if role.endswith("*")]
    assert len(marked) == 1


def test_months_are_named_once_and_never_over_each_other():
    names = charts.month_labels(date(2025, 10, 5), 53)

    assert list(names.values())[0] == "Oct", "a calendar that opens mid-month says which"
    columns = sorted(names)
    assert all(later - earlier >= 2 for earlier, later in zip(columns, columns[1:], strict=False))
    assert list(names.values())[:3] == ["Oct", "Nov", "Dec"]


def test_an_opening_month_that_is_over_in_a_column_gives_way_to_the_next():
    names = charts.month_labels(date(2025, 10, 19), 10)

    assert list(names.values())[:2] == ["Nov", "Dec"], "October had one column and no room for its name"
    assert 0 not in names


def test_a_day_with_nothing_says_so_and_a_day_with_something_says_what():
    days = {TODAY: Totals(requests=2, input_tokens=900, output_tokens=100)}
    ledger = ledger_of(days=days)

    quiet = text_of(charts._facts(ledger, TODAY, TODAY - timedelta(days=3))[0])
    busy = text_of(charts._facts(ledger, TODAY, TODAY)[0])

    assert "nothing spent" in quiet
    assert "1.00K tokens" in busy and "in 900" in busy and "out 100" in busy and "2 requests" in busy


# -- the other two tabs ------------------------------------------------------
def test_the_models_tab_ranks_by_total_and_aligns_table_columns():
    models = {"small": tally(100, 10), "big": tally(10_000, 100)}
    _, body = charts.models_tab(ledger_of(models=models), 100)

    names = [piece for line in body for piece, role in line if role == "heading"]
    assert names == ["big", "small"]
    table_rows = [line for line in body if any(role == "heading" for _, role in line)]
    assert len(table_rows) == 2
    assert charts.line_width(table_rows[0]) == charts.line_width(table_rows[1]) <= 100

    def filled(line):
        return sum(len(piece) for piece, role in line if role in ("pie0", "pie1") and piece != "\u25cf ")

    assert filled(table_rows[0]) > filled(table_rows[1]) > 0, "the larger model gets a longer fine bar"


def test_the_models_tab_with_no_model_says_there_is_nothing():
    _, body = charts.models_tab(ledger_of(), 80)

    assert "No model replies" in text_of(body[0])


def test_session_bars_give_way_before_the_title_does():
    wide = charts.session_columns(120)
    narrow = charts.session_columns(60)
    tiny = charts.session_columns(30)

    assert wide[0] == 14 and narrow[0] < wide[0] and tiny[0] == 0
    for width in (120, 100, 80, 60, 40, 30):
        track, title = charts.session_columns(width)
        assert title >= 0, "a page too narrow for a title drops it rather than running over the edge"


def test_a_session_row_is_the_width_of_the_page_it_was_drawn_for():
    from datetime import datetime, timezone

    row = SessionTotals(
        "s",
        "A title",
        datetime(2026, 10, 9, tzinfo=timezone.utc),
        datetime(2026, 10, 9, tzinfo=timezone.utc),
        tally(10, 2),
        ("m",),
    )
    ledger = ledger_of(models={"m": tally(10, 2)}, sessions=[row])
    for width in (120, 100, 60, 40, 30):
        _, body = charts.sessions_tab(ledger, width)
        assert charts.line_width(body[0]) <= width, width


# -- the page ----------------------------------------------------------------
def page_of(ledger: WorkspaceUsage, **options) -> UsagePage:
    return UsagePage(ledger, workspace="~/projects/api", today=TODAY, **options)


def sample() -> WorkspaceUsage:
    days = {TODAY - timedelta(days=n): tally(1000 * (n + 1), 10 * (n + 1)) for n in range(5)}
    models = {"alpha": tally(15_000, 150, requests=5)}
    return ledger_of(days=days, models=models)


def test_the_page_opens_on_the_tab_it_is_asked_for_and_falls_back_to_models():
    assert page_of(sample()).tab_name == "Models"
    assert page_of(sample(), tab="Calendar").tab_name == "Calendar"
    assert page_of(sample(), tab="nonsense").tab_name == "Models"


def test_clicking_a_tab_pill_switches_to_that_tab():
    page = page_of(sample(), tab="Models")
    app = TuiApp(page, width=90, height=20, theme=DARK)
    app.mount()
    app.render()

    assert len(page._tab_hitboxes) == 3
    cal_start, cal_end, cal_idx = page._tab_hitboxes[2]
    assert cal_idx == 2
    assert page.handle(MouseEvent(x=(cal_start + cal_end) // 2, y=page.rect.y + 1, action=MouseAction.DOWN), app)
    assert page.tab_name == "Calendar"


@pytest.mark.parametrize("tab", ["Models", "Sessions", "Calendar"])
@pytest.mark.parametrize("size", [(100, 30), (60, 16), (20, 8), (8, 4)])
def test_every_tab_paints_at_every_size_without_error(tab, size):
    block = render_block(page_of(sample(), tab=tab), width=size[0], height=size[1])

    assert "Usage" in block or tab in block or size[0] < 10


@pytest.mark.parametrize("theme", [DARK, LIGHT])
def test_the_calendar_shades_are_five_distinct_colours_in_either_theme(theme):
    page = page_of(sample(), tab="Calendar")
    app = TuiApp(page, width=60, height=20, theme=theme)
    app.mount()

    colours = {page.style_of(f"heat{level}").foreground for level in range(5)}

    assert len(colours) == 5
    chosen = page.style_of("heat2*")
    assert chosen.background != page.style_of("heat2").background and chosen.bold, (
        "the chosen day is lifted off the page"
    )
    assert chosen.foreground == page.style_of("heat2").foreground, "and keeps its own shade"


@pytest.mark.parametrize("theme", [DARK, LIGHT])
def test_the_calendar_is_orange_gold_and_told_apart_from_an_empty_day_and_from_its_neighbours(theme):
    page = page_of(sample(), tab="Calendar")
    TuiApp(page, width=60, height=20, theme=theme).mount()

    empty = page.style_of("heat0").foreground
    shades = [page.style_of(f"heat{level}").foreground for level in range(1, charts.LEVELS)]

    for shade in shades:
        hue = hls(shade)[0] * 360
        assert 20 <= hue <= 45, f"{theme.name}: {shade} is hue {hue:.0f}, not orange-gold"
    assert distance(empty, shades[0]) >= 40, "the quietest active day is not mistaken for an empty one"
    steps = [distance(first, second) for first, second in zip(shades, shades[1:], strict=False)]
    assert min(steps) >= 22, f"{theme.name}: neighbouring levels are {steps} apart"


@pytest.mark.parametrize("theme", [DARK, LIGHT])
def test_every_calendar_level_stands_deeper_and_further_from_the_page_than_the_one_below(theme):
    page = page_of(sample(), tab="Calendar")
    TuiApp(page, width=60, height=20, theme=theme).mount()

    shades = [page.style_of(f"heat{level}").foreground for level in range(1, charts.LEVELS)]
    distances = [distance(theme.surface_alt, shade) for shade in shades]

    assert distances == sorted(distances) and len(set(shades)) == len(shades)
    base = blend(theme.warning, theme.tools.write, 0.5)
    assert hls(shades[-1])[1] < hls(base)[1], "the busiest day is deeper than the colour it is made from"
    assert hls(shades[-1])[2] > hls(base)[2], "and more saturated"


def test_tab_and_the_number_keys_switch_views_and_start_each_at_its_top():
    harness = Harness(page_of(sample()), width=80, height=20)

    harness.press("tab")
    assert harness.root.tab_name == "Sessions"
    harness.press("tab")
    assert harness.root.tab_name == "Calendar"
    harness.press("tab")
    assert harness.root.tab_name == "Models"
    harness.press("backtab")
    assert harness.root.tab_name == "Calendar"
    harness.write("1")
    assert harness.root.tab_name == "Models"
    harness.write("3")
    assert harness.root.tab_name == "Calendar"


def test_the_arrow_keys_choose_a_day_and_stop_at_both_ends():
    harness = Harness(page_of(sample(), tab="Calendar"), width=100, height=30)
    page = harness.root
    harness.render()

    harness.press("left")
    assert page.selected == TODAY - timedelta(days=7)
    harness.press("up")
    assert page.selected == TODAY - timedelta(days=8)
    harness.press("down")
    harness.press("right")
    assert page.selected == TODAY
    harness.press("right")
    assert page.selected == TODAY, "no day after today"
    harness.press("home")
    assert page.selected == charts.first_day(TODAY, charts.weeks_that_fit(page.rect.width - 4))
    harness.press("left")
    assert page.selected == charts.first_day(TODAY, charts.weeks_that_fit(page.rect.width - 4)), "nor before the first"
    harness.press("end")
    assert page.selected == TODAY


def test_a_long_list_scrolls_by_key_page_and_wheel_and_never_past_its_ends():
    rows = [SessionTotals(f"s{n}", f"session {n}", _t(n), _t(n), tally(n + 1, 1), ("m",)) for n in range(40)]
    harness = Harness(page_of(ledger_of(models={"m": tally(100)}, sessions=rows), tab="Sessions"), width=80, height=14)
    page = harness.root
    harness.render()

    harness.press("down")
    harness.press("down")
    assert page.offset == 2
    harness.press("up")
    assert page.offset == 1
    harness.press("page_down")
    assert page.offset == 1 + page._body_rows - 1
    harness.press("end")
    furthest = page.offset
    assert furthest == 40 - page._body_rows
    harness.press("down")
    assert page.offset == furthest
    harness.press("home")
    assert page.offset == 0
    harness.press("up")
    assert page.offset == 0
    harness.dispatch(MouseEvent(x=10, y=5, action=MouseAction.SCROLL_DOWN))
    assert page.offset == 3
    harness.dispatch(MouseEvent(x=10, y=5, action=MouseAction.SCROLL_UP))
    assert page.offset == 0
    assert "session 0" in harness.render().text
    harness.press("tab")
    assert page.offset == 0, "another tab starts at its top"


def _t(day: int):
    from datetime import datetime, timezone

    return datetime(2026, 9, 1, tzinfo=timezone.utc) + timedelta(days=day)


def test_escape_and_q_leave_through_the_owners_callback():
    left: list[str] = []
    harness = Harness(page_of(sample(), on_cancel=lambda: left.append("closed")), width=60, height=14)

    harness.press("escape")
    harness.write("q")

    assert left == ["closed", "closed"]


def test_keys_the_page_does_not_use_are_left_for_others():
    harness = Harness(page_of(sample()), width=60, height=14)

    assert harness.press("f5") is False
    assert harness.write("x") is False
    assert harness.press("a", control=True) is False


# -- the command -------------------------------------------------------------
class Silent:
    def markdown(self, text): ...
    def notice(self, text): ...
    def error(self, text): ...
    def notify(self, text, *, level="info"): ...


def host_for(config: ZettCodeConfig):
    """A stand-in for the shell that has what the command asks of it: a client over a configuration."""
    from types import SimpleNamespace

    agent = SimpleNamespace(runtime=SimpleNamespace(config=config, session_id="s"))
    return SimpleNamespace(client=Client._around(agent))  # type: ignore[arg-type]


def command_over(tmp_path: Path):
    (tmp_path / "work").mkdir(exist_ok=True)
    config = ZettCodeConfig(
        workspace=tmp_path / "work",
        store=tmp_path / "sessions",
        models=(ModelConfig(model="m", token="t"),),
        plugins_enabled=False,
        skills_enabled=False,
        mcp_enabled=False,
    )
    ctx = terminal_context(config)
    ctx.agent.provide(USAGE_LEDGER, SessionStore(config.store, config.workspace))
    UsageCommand().activate(ctx)
    return config, ctx.tui.registered_commands[0]


def record_ledger_readers(monkeypatch, usage_module) -> list[tuple[Path, object]]:
    """Record every reader ``UsageCommand`` makes through ``LedgerReader.at``."""
    made: list[tuple[Path, object]] = []
    real_at = usage_module.LedgerReader.at.__func__

    def at(cls, folder, *, index=True):
        reader = real_at(cls, folder, index=index)
        made.append((Path(folder), reader))
        return reader

    monkeypatch.setattr(usage_module.LedgerReader, "at", classmethod(at))
    return made


def test_usage_is_its_own_plugin_and_a_command_that_may_run_beside_a_request(tmp_path: Path):
    assert not any(isinstance(group, UsageCommand) for group in CommandsPlugin().groups)
    ctx = terminal_context(ZettCodeConfig(workspace=tmp_path, models=(ModelConfig(model="m", token="t"),)))
    ctx.agent.provide(USAGE_LEDGER, SessionStore(tmp_path / "s", tmp_path))
    UsageCommand().activate(ctx)

    (command,) = ctx.tui.registered_commands
    assert command.name == "/usage" and command.when_busy == "now"
    assert command.description


async def test_the_command_opens_an_empty_page_without_creating_the_store(tmp_path: Path):
    config, command = command_over(tmp_path)

    result = await command.handler(CommandContext(argument="", ui=Silent(), host=host_for(config)))

    assert isinstance(result.widget, UsagePage)
    assert result.widget.ledger.total.requests == 0
    assert not (tmp_path / "sessions").exists(), "looking must not create the store"


async def test_the_command_opens_a_page_of_what_the_workspace_spent(tmp_path: Path):
    config, command = command_over(tmp_path)
    store = SessionStore(config.store, config.workspace)
    await store.append("a", "r", UserMessage(content="q"))
    await store.append(
        "a",
        "r",
        AssistantMessage(content="x", model="alpha"),
        usage=ModelUsage(
            input_tokens=500, output_tokens=50, cache_read_tokens=0, cache_write_tokens=0, reasoning_tokens=0
        ),
    )

    result = await command.handler(CommandContext(argument="", ui=Silent(), host=host_for(config)))

    assert isinstance(result.widget, UsagePage)
    assert result.widget.ledger.total.total_tokens == 550
    assert [entry.model for entry in result.widget.ledger.models] == ["alpha"]
    assert "work" in result.widget.workspace


async def test_a_second_look_sees_what_was_spent_in_between(tmp_path: Path):
    config, command = command_over(tmp_path)
    store = SessionStore(config.store, config.workspace)
    usage = ModelUsage(
        input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0, reasoning_tokens=0
    )
    await store.append("a", "r1", AssistantMessage(content="x", model="m"), usage=usage)
    host = host_for(config)
    first = await command.handler(CommandContext(argument="", ui=Silent(), host=host))
    await store.append("a", "r2", AssistantMessage(content="y", model="m"), usage=usage)

    second = await command.handler(CommandContext(argument="", ui=Silent(), host=host))

    assert (first.widget.ledger.total.total_tokens, second.widget.ledger.total.total_tokens) == (110, 220)


async def test_the_page_reads_what_the_reader_produced(tmp_path: Path):
    config, _ = command_over(tmp_path)
    ledger = await host_for(config).client.usage_ledger()

    assert UsagePage(ledger).ledger is ledger


def test_the_sessions_tab_shows_both_when_a_session_began_and_when_it_last_changed():
    """The order is the last change, so the page has to say what that was, next to the start."""
    from datetime import datetime

    from zettcode.sdk.types import SessionTotals

    row = SessionTotals(
        "s",
        "A title",
        datetime(2026, 10, 9, 8, 0),
        datetime(2026, 10, 16, 17, 5),
        tally(10, 2),
        ("m",),
    )
    head, body = charts.sessions_tab(ledger_of(models={"m": tally(10, 2)}, sessions=[row]), 100)

    assert "Began" in text_of(head[1]) and "Updated" in text_of(head[1])
    line = text_of(body[0])
    assert "Oct  9 08:00" in line and "Oct 16 17:05" in line


def test_a_narrow_sessions_tab_keeps_the_last_change_and_drops_the_start():
    """A row is still a row at forty columns; the created time is what gives way, not the order's own time."""
    from datetime import datetime

    from zettcode.sdk.types import SessionTotals

    row = SessionTotals("s", "A title", datetime(2026, 10, 9), datetime(2026, 10, 16), tally(10, 2), ("m",))
    head, body = charts.sessions_tab(ledger_of(models={"m": tally(10, 2)}, sessions=[row]), 40)

    assert "Updated" in text_of(head[1]) and "Began" not in text_of(head[1])
    assert "Oct 16" in text_of(body[0]) and "Oct  9" not in text_of(body[0])


def test_a_truncated_cjk_title_does_not_push_the_token_columns_out_by_a_column():
    """The columns are read down the page: a row one column wide breaks the table.

    A title cut at the column budget used to come out one column wider when the character at
    the cut was a wide one, because the truncation kept it whole and then appended the ellipsis.
    Every CJK title longer than its column shifted the bars and the counts of that row right by
    one, which is why some rows lined up and others did not.
    """
    from datetime import datetime

    from zettcode.sdk.types import SessionTotals
    from zettcode.tui.render import display_width

    def row(session_id: str, title: str) -> SessionTotals:
        return SessionTotals(session_id, title, datetime(2026, 10, 9), datetime(2026, 10, 16), tally(10, 2), ("m",))

    rows = [row("a", "A title long enough to be cut"), row("b", "档位切换滑动动画代码很长很长")]
    _, body = charts.sessions_tab(ledger_of(models={"m": tally(10, 2)}, sessions=rows), 60)
    lines = [text_of(line) for line in body]

    assert "…" in lines[0] and "…" in lines[1], "both titles were cut, which is the point"
    # A code-point index counts a CJK title by characters, not columns, so measure the columns.
    starts = [display_width(line[: line.index("10")]) for line in lines]
    assert starts[0] == starts[1], "the counts start in the same column"


def test_the_sessions_tab_shows_each_sessions_cache_hit_rate():
    """Cached input is most of a long session's input; the row says how much, to two decimals."""
    from datetime import datetime

    from zettcode.sdk.types import SessionTotals

    row = SessionTotals("s", "A title", datetime(2026, 10, 9), datetime(2026, 10, 16), Totals(1, 1000, 10, 750), ("m",))
    head, body = charts.sessions_tab(ledger_of(models={"m": row.tokens}, sessions=[row]), 100)

    assert "Cached" in text_of(head[1])
    assert "75.00%" in text_of(body[0])


def test_a_cache_rate_is_written_to_two_decimals_everywhere_in_usage():
    from datetime import datetime

    from zettcode.sdk.types import SessionTotals

    row = SessionTotals("s", "A title", datetime(2026, 10, 9), datetime(2026, 10, 16), Totals(1, 1000, 10, 0), ("m",))
    ledger = ledger_of(models={"m": row.tokens}, sessions=[row])
    head, body = charts.sessions_tab(ledger, 100)
    models_head, models_body = charts.models_tab(ledger, 100)

    assert "0.00%" in text_of(head[0]), "the workspace total"
    assert "0.00%" in text_of(body[0]), "the session"
    assert any("0.00%" in text_of(line) for line in models_body), "each model"


def test_the_cache_column_gives_way_before_the_counts_on_a_narrow_page():
    """Two decimals need seven columns; the row keeps its counts and its title instead."""
    from datetime import datetime

    from zettcode.sdk.types import SessionTotals

    row = SessionTotals("s", "A title", datetime(2026, 10, 9), datetime(2026, 10, 16), Totals(1, 1000, 10, 750), ("m",))
    head, _ = charts.sessions_tab(ledger_of(models={"m": row.tokens}, sessions=[row]), 40)

    assert "Cached" not in text_of(head[1]), "no room for it here"
    assert "Input" in text_of(head[1]) and "Output" in text_of(head[1])


def test_the_cache_column_draws_a_bar_that_can_be_compared_across_rows():
    """A share is read against a whole, so the bar is 0-100% and not scaled to the busiest row."""
    from datetime import datetime

    from zettcode.sdk.types import SessionTotals

    def session(name: str, cached: int) -> SessionTotals:
        return SessionTotals(
            name, name, datetime(2026, 10, 9), datetime(2026, 10, 16), Totals(1, 1000, 10, cached), ("m",)
        )

    rows = [session("none", 0), session("half", 500), session("most", 900), session("all", 1000)]
    _, body = charts.sessions_tab(ledger_of(models={"m": Totals(4, 4000, 40, 2400)}, sessions=rows), 120)

    def cached_bar(line) -> str:
        """The cells of the bar that is painted with the cache role, filled part only."""
        return "".join(piece for piece, role in line if role == "cached")

    bars = {
        name: cached_bar(line) for line in body for name in ("none", "half", "most", "all") if name in text_of(line)
    }
    assert bars["none"] == "" and bars["half"] != "" and len(bars["all"]) == charts.cache_track(14)
    assert len(bars["none"]) < len(bars["half"]) < len(bars["most"]) <= len(bars["all"])
    assert len(bars["half"]) * 2 == len(bars["all"]), "half is half the bar"
    assert all(charts.line_width(line) <= 120 for line in body)


def test_the_cache_bar_goes_with_the_other_bars_on_a_page_without_room_for_them():
    from datetime import datetime

    from zettcode.sdk.types import SessionTotals

    row = SessionTotals("s", "A title", datetime(2026, 10, 9), datetime(2026, 10, 16), Totals(1, 1000, 10, 750), ("m",))
    _, body = charts.sessions_tab(ledger_of(models={"m": row.tokens}, sessions=[row]), 80)

    assert not any(role == "cached" for _, role in body[0]), "numbers alone, as for the token bars"
    assert "75.00%" in text_of(body[0])


# -- global usage & workspaces tab -------------------------------------------
def global_sample() -> GlobalUsage:
    ws_entries = tuple(
        WorkspaceTotals(
            workspace=f"/tmp/ws-{idx}",
            sessions=idx + 1,
            started=_t(idx),
            updated=_t(10 - idx),
            tokens=Totals(
                requests=(7 - idx) * 2,
                input_tokens=(7 - idx) * 1000,
                output_tokens=(idx + 1) * 100,
                cache_read_tokens=(7 - idx) * 500,
                reasoning_tokens=(idx + 1) * 20,
                cache_write_tokens=(7 - idx) * 100,
                duration_ns=(idx + 1) * 2_000_000_000,
                reasoning_duration_ns=(idx + 1) * 400_000_000,
                timed_output_tokens=(idx + 1) * 100,
                timed_duration_ns=(idx + 1) * 1_500_000_000,
                ttft_ns_sum=(7 - idx) * 1_000_000_000,
                ttft_count=(7 - idx) * 2,
            ),
            models=("alpha",),
            model_totals=(
                ModelTotals(
                    "alpha",
                    Totals(
                        requests=(7 - idx) * 2,
                        input_tokens=(7 - idx) * 1000,
                        output_tokens=(idx + 1) * 100,
                        cache_read_tokens=(7 - idx) * 500,
                        reasoning_tokens=(idx + 1) * 20,
                    ),
                ),
            ),
            days=(
                DayTotals(
                    TODAY - timedelta(days=idx * 5),
                    Totals(
                        requests=(7 - idx) * 2,
                        input_tokens=(7 - idx) * 1000,
                        output_tokens=(idx + 1) * 100,
                        cache_read_tokens=(7 - idx) * 500,
                        reasoning_tokens=(idx + 1) * 20,
                    ),
                    models=(
                        ModelTotals(
                            "alpha",
                            Totals(
                                requests=(7 - idx) * 2,
                                input_tokens=(7 - idx) * 1000,
                                output_tokens=(idx + 1) * 100,
                            ),
                        ),
                    ),
                    hours=((22 - idx, (7 - idx) * 1000 + (idx + 1) * 100),),
                ),
            ),
        )
        for idx in range(7)
    )
    sessions = tuple(
        SessionTotals(
            f"s{idx}",
            f"work {idx}",
            _t(idx),
            _t(10 - idx),
            ws_entries[idx].tokens,
            ("alpha",),
            workspace=ws_entries[idx].workspace,
        )
        for idx in range(7)
    )
    total = Totals(
        requests=sum(w.tokens.requests for w in ws_entries),
        input_tokens=sum(w.tokens.input_tokens for w in ws_entries),
        output_tokens=sum(w.tokens.output_tokens for w in ws_entries),
        cache_read_tokens=sum(w.tokens.cache_read_tokens for w in ws_entries),
        reasoning_tokens=sum(w.tokens.reasoning_tokens for w in ws_entries),
        cache_write_tokens=sum(w.tokens.cache_write_tokens for w in ws_entries),
        duration_ns=sum(w.tokens.duration_ns for w in ws_entries),
        reasoning_duration_ns=sum(w.tokens.reasoning_duration_ns for w in ws_entries),
        timed_output_tokens=sum(w.tokens.timed_output_tokens for w in ws_entries),
        timed_duration_ns=sum(w.tokens.timed_duration_ns for w in ws_entries),
        ttft_ns_sum=sum(w.tokens.ttft_ns_sum for w in ws_entries),
        ttft_count=sum(w.tokens.ttft_count for w in ws_entries),
    )
    days = tuple(
        DayTotals(
            day=w.days[0].day,
            tokens=w.days[0].tokens,
            models=w.days[0].models,
            workspaces=((w.workspace, w.days[0].tokens),),
            hours=w.days[0].hours,
        )
        for w in reversed(ws_entries)
    )
    return GlobalUsage(
        workspaces=ws_entries,
        sessions=sessions,
        models=(ModelTotals("alpha", total),),
        days=days,
        total=total,
    )


def test_donut_chart_renders_braille_ring_with_center_label_and_distinct_slice_roles():
    slices = [
        ("~/empty", 0, "pie_other", "/tmp/empty"),
        ("~/ws-0", 600, "pie0", "/tmp/ws-0"),
        ("~/ws-1", 300, "pie1", "/tmp/ws-1"),
        ("~/ws-2", 100, "pie2", "/tmp/ws-2"),
    ]
    rows = charts.donut_chart(slices, center_text="1.00K", cols=18, rows=9)

    assert len(rows) == 9
    assert all(charts.line_width(row) == 18 for row in rows)
    roles = {role for row in rows for _, role in row}
    assert {"pie0", "pie1", "pie2", "value"} <= roles
    assert "pie_other" not in roles, "a zero-value slice must never paint any dot"
    assert "1.00K" in text_of(rows[4])


def test_stacked_share_bar_fills_exact_width():
    slices = [
        ("~/ws-0", 700, "pie0", "/tmp/ws-0"),
        ("~/ws-1", 250, "pie1", "/tmp/ws-1"),
        ("~/ws-2", 50, "pie2", "/tmp/ws-2"),
    ]
    bar = charts.stacked_share_bar(slices, 40)

    assert charts.line_width(bar) == 40
    assert {role for _, role in bar} == {"pie0", "pie1", "pie2"}


def test_workspaces_tab_draws_donut_groups_other_highlights_current_and_supports_all_sorts():
    data = global_sample()
    head, body = charts.workspaces_tab(data, 104, current_workspace="/tmp/ws-0", sort_by="tokens")
    rendered = "\n".join(text_of(line) for line in [*head, *body])

    assert "Global" in rendered
    assert "7 workspaces" in rendered
    assert "Other (2)" in rendered, "more than 6 workspaces fold the tail into Other"
    assert "*" in rendered

    # Every workspace table row has identical aligned width <= available width.
    rule_idx = next(i for i, line in enumerate(body) if text_of(line).startswith(charts.FINE_EMPTY * 10))
    table_rows = body[rule_idx + 1 :]
    assert len(table_rows) == 7
    assert len({charts.line_width(row) for row in table_rows}) == 1
    assert charts.line_width(table_rows[0]) <= 104

    # Narrow terminal falls back to stacked bar cleanly and stays within width.
    narrow_head, narrow_body = charts.workspaces_tab(data, 44, current_workspace="/tmp/ws-0", sort_by="tokens")
    assert any("\u2588" in text_of(line) for line in narrow_body)
    assert "Global" in text_of(narrow_head[0]) and "7 workspaces" in text_of(narrow_head[0])

    # Every sort mode orders by its metric.
    for sort_by, _ in charts.WORKSPACE_SORTS:
        _, sorted_body = charts.workspaces_tab(data, 104, current_workspace="/tmp/ws-0", sort_by=sort_by)
        sep = next(i for i, line in enumerate(sorted_body) if text_of(line).startswith(charts.FINE_EMPTY * 10))
        rows = [text_of(line) for line in sorted_body[sep + 1 :]]
        assert len(rows) == 7
        if sort_by == "output":
            assert "ws-6" in rows[0], "ws-6 has the largest output"
        elif sort_by == "sessions":
            assert "ws-6" in rows[0], "ws-6 has the most sessions"
        elif sort_by == "recent":
            assert "ws-0" in rows[0], "ws-0 is the most recently updated"


def test_global_sessions_tab_includes_workspace_column_and_respects_width():
    data = global_sample()
    head, body = charts.sessions_tab(data, 120, show_workspace=True, scope_label="All workspaces", workspaces=7)

    assert "Workspace" in text_of(head[1])
    assert "ws-0" in text_of(body[0])
    for width in (120, 100, 80, 60, 40, 30):
        _, rows = charts.sessions_tab(data, width, show_workspace=True)
        assert charts.line_width(rows[0]) <= width, width


@pytest.mark.parametrize("tab", ["Models", "Sessions", "Calendar", "All Models", "Workspaces"])
@pytest.mark.parametrize("size", [(100, 30), (60, 16), (20, 8), (8, 4)])
def test_global_usage_page_paints_every_tab_at_every_size_without_error(tab, size):
    page = UsagePage(
        sample(),
        workspace="~/ws-0",
        workspace_path="/tmp/ws-0",
        global_ledger=global_sample(),
        today=TODAY,
        tab=tab,
    )
    block = render_block(page, width=size[0], height=size[1])

    assert "Usage" in block or tab in block or size[0] < 10


def test_models_tab_draws_donut_chart_and_supports_sort_modes():
    models = {
        "claude-sonnet": Totals(requests=10, input_tokens=5000, output_tokens=200, cache_read_tokens=4000),
        "gpt-5": Totals(requests=50, input_tokens=2000, output_tokens=900, cache_read_tokens=1000),
    }
    head, body = charts.models_tab(
        ledger_of(models=models), 100, scope_label="~/api", scope_tag="Workspace", sort_by="tokens"
    )
    rendered = "\n".join(text_of(line) for line in [*head, *body])
    assert "Workspace" in text_of(head[0])
    assert "Share by model (tokens)" in rendered
    assert any(role == "pie0" for line in body for _, role in line)

    # Sort by output puts gpt-5 first and aligns row share % with pie share % (900 / 1100 = 81.8%).
    _, out_body = charts.models_tab(ledger_of(models=models), 104, sort_by="output")
    names = [piece for line in out_body for piece, role in line if role == "heading"]
    assert names == ["gpt-5", "claude-sonnet"]
    table_rows = [text_of(line) for line in out_body if any(role == "heading" for _, role in line)]
    assert "81.8%" in table_rows[0] and "18.2%" in table_rows[1]

    # Sort by requests puts gpt-5 first (50 / 60 = 83.3%).
    _, req_body = charts.models_tab(ledger_of(models=models), 104, sort_by="requests")
    names = [piece for line in req_body for piece, role in line if role == "heading"]
    assert names == ["gpt-5", "claude-sonnet"]
    req_rows = [text_of(line) for line in req_body if any(role == "heading" for _, role in line)]
    assert "83.3%" in req_rows[0]

    # Narrow terminal degrades cleanly to stacked share bar.
    _, narrow_body = charts.models_tab(ledger_of(models=models), 44)
    assert any("\u2588" in text_of(line) for line in narrow_body)


def _pie_legend(body) -> list[tuple[str, str]]:
    legend: list[tuple[str, str]] = []
    for line in body:
        rendered = "".join(text for text, _ in line)
        if "Share" in rendered and "Total" in rendered:
            break
        start = next(
            (idx for idx, (text, role) in enumerate(line) if text.startswith("\u25cf") and role.startswith("pie")),
            None,
        )
        if start is not None:
            legend.append((line[start][1], line[start + 1][0].strip()))
    return legend


def test_models_tab_speed_sort_aligns_pie_and_share_with_speed():
    models = {
        "slow-big": Totals(
            requests=10,
            input_tokens=90_000,
            output_tokens=10_000,
            duration_ns=20_000_000_000,
            timed_output_tokens=10_000,
            timed_duration_ns=10_000_000_000,  # 1,000 tok/s
        ),
        "fast-tiny": Totals(
            requests=1,
            input_tokens=995,
            output_tokens=5,
            duration_ns=1_000_000_000,
            timed_output_tokens=5,
            timed_duration_ns=1_000_000,  # 5,000 tok/s
        ),
    }
    _, body = charts.models_tab(ledger_of(models=models), 120, sort_by="speed")

    headings = [piece for line in body for piece, role in line if role == "heading"]
    assert headings[:2] == ["fast-tiny", "slow-big"], "the table is sorted by speed"
    assert _pie_legend(body) == [("pie0", "fast-tiny"), ("pie1", "slow-big")], "the pie follows speed order"
    rendered = "\n".join(text_of(line) for line in body)
    assert "Share by model (speed)" in rendered
    table_rows = [text_of(line) for line in body if any(role == "heading" for _, role in line)]
    assert "83.3%" in table_rows[0] and "16.7%" in table_rows[1], "the Share column follows the speed sort"
    assert "5.00K/s" in rendered and "1.00K/s" in rendered
    assert "6.00K/s" not in rendered, "the donut center is not the meaningless sum of model rates"
    assert "1.00K/s" in text_of(body[4]), "the donut center shows the weighted aggregate decode speed"


def test_models_tab_speed_legend_uses_the_same_rounded_rate_as_the_table():
    slow = Totals(
        requests=1,
        input_tokens=1_000,
        output_tokens=496,
        timed_output_tokens=496,
        timed_duration_ns=10_000_000_000_000,  # 0.0496 tok/s
    )
    _, body = charts.models_tab(ledger_of(models={"slow": slow}), 120, sort_by="speed")
    rendered = "\n".join(text_of(line) for line in body)

    assert rendered.count("0.1/s") >= 2, "the table and the pie legend round the same rate identically"
    assert "0.0/s" in text_of(body[4]), "the aggregate center keeps full-rate rounding separately"


def test_models_tab_speed_sort_keeps_untimed_models_out_of_the_pie():
    models = {
        "timed": Totals(
            requests=1,
            input_tokens=10,
            output_tokens=100,
            timed_output_tokens=100,
            timed_duration_ns=1_000_000_000,
        ),
        "untimed": Totals(requests=1, input_tokens=10_000, output_tokens=1_000),
    }
    _, body = charts.models_tab(ledger_of(models=models), 120, sort_by="speed")

    table_rows = [text_of(line) for line in body if any(role == "heading" for _, role in line)]
    assert "timed" in table_rows[0] and "untimed" in table_rows[1]
    assert "0.0%" in table_rows[1]
    assert _pie_legend(body) == [("pie0", "timed")], "an untimed model has no speed slice"


def test_models_tab_unmeasured_timing_sorts_fall_back_to_tokens_pie():
    models = {
        "big": Totals(requests=1, input_tokens=10_000, output_tokens=100),
        "small": Totals(requests=1, input_tokens=100, output_tokens=10),
    }
    for sort_by in ("speed", "time"):
        _, body = charts.models_tab(ledger_of(models=models), 120, sort_by=sort_by)
        rendered = "\n".join(text_of(line) for line in body)
        assert "Share by model (tokens)" in rendered
        assert _pie_legend(body) == [("pie0", "big"), ("pie1", "small")]


def test_workspaces_tab_recent_sort_keeps_the_tokens_pie_in_token_order():
    recent_small = WorkspaceTotals(
        workspace="/tmp/recent-small",
        sessions=1,
        started=_t(1),
        updated=_t(9),
        tokens=Totals(requests=1, input_tokens=100),
        models=("a",),
        model_totals=(),
        days=(),
    )
    old_big = WorkspaceTotals(
        workspace="/tmp/old-big",
        sessions=1,
        started=_t(0),
        updated=_t(0),
        tokens=Totals(requests=1, input_tokens=1000),
        models=("a",),
        model_totals=(),
        days=(),
    )
    usage = GlobalUsage(
        workspaces=(recent_small, old_big),
        sessions=(),
        models=(),
        days=(),
        total=Totals(requests=2, input_tokens=1100),
    )
    _, body = charts.workspaces_tab(usage, 120, sort_by="recent")

    sep = next(i for i, line in enumerate(body) if text_of(line).startswith(charts.FINE_EMPTY * 10))
    rows = []
    for line in body[sep + 1 :]:
        start = next((idx for idx, (text, _role) in enumerate(line) if text.startswith("\u25cf")), None)
        if start is not None:
            rows.append(line[start + 1][0].strip())
    assert [name.replace("\\", "/").rsplit("/", 1)[-1] for name in rows[:2]] == ["recent-small", "old-big"], (
        "the table is sorted by recent"
    )
    assert [(role, name.replace("\\", "/").rsplit("/", 1)[-1]) for role, name in _pie_legend(body)] == [
        ("pie0", "old-big"),
        ("pie1", "recent-small"),
    ], "the tokens share stays descending"


def test_global_usage_page_switches_tabs_toggles_scope_and_cycles_sorts():
    page = UsagePage(
        sample(),
        workspace="~/ws-0",
        workspace_path="/tmp/ws-0",
        global_ledger=global_sample(),
        today=TODAY,
    )
    harness = Harness(page, width=110, height=28)
    first_frame = harness.render().text

    assert page.scope == "workspace" and page.tab_name == "Models"
    assert len(page._tab_hitboxes) == 5
    assert page._scope_hitbox is not None
    assert "Workspace" in first_frame

    # Pressing `g` on Models jumps to All Models without mutating Sessions/Calendar scope.
    harness.write("g")
    assert page.tab_name == "All Models" and page.scope == "workspace"
    all_models_frame = harness.render().text
    assert "Global" in all_models_frame and "7 workspaces" in all_models_frame

    # Pressing `s` on All Models cycles model sort.
    assert page.model_sort_by == "tokens"
    harness.write("s")
    assert page.model_sort_by == "input"

    # Clicking the right-hand scope hitbox from All Models returns to workspace Models.
    assert page._scope_hitbox is not None
    s_start, s_end = page._scope_hitbox
    harness.dispatch(MouseEvent(x=(s_start + s_end) // 2, y=page.rect.y + 1, action=MouseAction.DOWN))
    assert page.tab_name == "Models" and page.scope == "workspace"

    # On Sessions tab, `g` toggles scope in-place between Workspace and Global.
    harness.write("2")
    assert page.tab_name == "Sessions" and page.scope == "workspace"
    harness.write("g")
    assert page.tab_name == "Sessions" and page.scope == "global"
    harness.write("g")
    assert page.tab_name == "Sessions" and page.scope == "workspace"

    # Jump to Workspaces tab via key `5`, cycle workspace sort via `s`.
    harness.write("5")
    assert page.tab_name == "Workspaces"
    assert page.sort_by == "tokens"
    harness.write("s")
    assert page.sort_by == "input"
    harness.write("s")
    assert page.sort_by == "output"

    # Pressing `g` on Workspaces returns to current workspace Models view.
    harness.write("g")
    assert page.scope == "workspace" and page.tab_name == "Models"


async def test_usage_page_lazy_loads_global_data_once_on_demand():
    import asyncio

    calls = 0

    async def loader() -> GlobalUsage:
        nonlocal calls
        calls += 1
        return global_sample()

    page = UsagePage(sample(), workspace="~/ws-0", workspace_path="/tmp/ws-0", load_global=loader, today=TODAY)
    harness = Harness(page, width=110, height=28)
    harness.render()
    assert calls == 0, "opening current workspace must not trigger global load"

    harness.write("4")
    assert page.tab_name == "All Models"
    await asyncio.sleep(0.02)
    assert calls == 1 and page.global_ledger is not None
    assert "Global" in harness.render().text

    # Switching to Workspaces (`5`) reuses cached global data without reloading.
    harness.write("5")
    await asyncio.sleep(0.02)
    assert calls == 1
    assert "Other (2)" in harness.render().text


async def test_a_failed_global_usage_load_waits_for_retry_instead_of_retrying_on_every_paint():
    import asyncio

    calls = 0

    async def failing() -> GlobalUsage:
        nonlocal calls
        calls += 1
        raise RuntimeError("ledger unavailable")

    page = UsagePage(sample(), workspace="~/ws-0", workspace_path="/tmp/ws-0", load_global=failing, today=TODAY)
    harness = Harness(page, width=110, height=28)
    harness.write("4")
    await asyncio.sleep(0.02)
    assert calls == 1
    text = harness.render().text
    assert "Could not load global usage" in text and "ledger unavailable" in text

    harness.render()
    harness.render()
    await asyncio.sleep(0.02)
    assert calls == 1, "a failed load must not start again merely because the page repainted"
    assert "Loading usage across all workspaces" not in harness.render().text

    harness.write("g")
    await asyncio.sleep(0.02)
    assert calls == 2, "pressing g is the explicit retry"


async def test_usage_reuses_one_reader_per_remote_workspace_folder_and_keeps_its_cache(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from zettcode.commands import usage as usage_module

    work_one = tmp_path / "work-one"
    work_two = tmp_path / "work-two"
    work_one.mkdir()
    work_two.mkdir()
    config = ZettCodeConfig(
        workspace=work_one,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="m", token="t"),),
        plugins_enabled=False,
        skills_enabled=False,
        mcp_enabled=False,
    )
    ctx = terminal_context(config)
    UsageCommand().activate(ctx)
    (command,) = ctx.tui.registered_commands
    made = record_ledger_readers(monkeypatch, usage_module)

    usage = ModelUsage(
        input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0, reasoning_tokens=0
    )
    store_one = SessionStore(config.store, work_one)
    await store_one.append("s-one", "r1", AssistantMessage(content="x", model="m"), usage=usage)
    store_two = SessionStore(config.store, work_two)
    await store_two.append("s-two", "r2", AssistantMessage(content="y", model="m"), usage=usage)

    async def worker_ledger():
        raise AssertionError("a local store folder exists, so the worker ledger must not be asked")

    client = SimpleNamespace(workspace=work_one, usage_ledger=worker_ledger)
    host = SimpleNamespace(is_remote=True, client=client)

    first = await command.handler(CommandContext(argument="", ui=Silent(), host=host))
    await store_one.append("s-one", "r2", AssistantMessage(content="z", model="m"), usage=usage)
    second = await command.handler(CommandContext(argument="", ui=Silent(), host=host))

    assert len(made) == 1, "the same folder reuses its reader"
    reader = made[0][1]
    assert reader.directory == made[0][0]
    assert first.widget.ledger.total.requests == 1
    assert second.widget.ledger.total.requests == 2, "the reused reader still sees appended replies"

    # A reader reused for the folder must not reload its index — its in-memory state is warm.
    reloaded: list[bool] = []
    monkeypatch.setattr(reader, "_load_index", lambda: reloaded.append(True) or {})
    third = await command.handler(CommandContext(argument="", ui=Silent(), host=host))
    assert reloaded == [] and third.widget.ledger.total.requests == 2

    client.workspace = work_two
    other = await command.handler(CommandContext(argument="", ui=Silent(), host=host))

    assert len(made) == 2, "a different folder gets its own reader"
    assert made[0][1] is not made[1][1]
    assert other.widget.ledger.total.requests == 1


async def test_usage_remote_falls_back_to_the_worker_when_the_local_folder_is_missing(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from zettcode.commands import usage as usage_module

    work = tmp_path / "remote-only"
    work.mkdir()
    config = ZettCodeConfig(
        workspace=work,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="m", token="t"),),
        plugins_enabled=False,
        skills_enabled=False,
        mcp_enabled=False,
    )
    ctx = terminal_context(config)
    UsageCommand().activate(ctx)
    (command,) = ctx.tui.registered_commands
    made = record_ledger_readers(monkeypatch, usage_module)
    calls: list[str] = []

    async def worker_ledger() -> WorkspaceUsage:
        calls.append("worker")
        return WorkspaceUsage(sessions=(), models=(), days=(), total=Totals(requests=5, input_tokens=50))

    host = SimpleNamespace(is_remote=True, client=SimpleNamespace(workspace=work, usage_ledger=worker_ledger))
    result = await command.handler(CommandContext(argument="", ui=Silent(), host=host))

    assert calls == ["worker"] and made == [], "no local reader is made for a folder that does not exist"
    assert result.widget.ledger.total.requests == 5


async def test_usage_without_a_service_reads_the_configured_store_and_reuses_its_reader(tmp_path: Path, monkeypatch):
    from zettcode.commands import usage as usage_module

    work = tmp_path / "work"
    work.mkdir()
    config = ZettCodeConfig(
        workspace=work,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="m", token="t"),),
        plugins_enabled=False,
        skills_enabled=False,
        mcp_enabled=False,
    )
    ctx = terminal_context(config)
    UsageCommand().activate(ctx)
    (command,) = ctx.tui.registered_commands
    host = host_for(config)
    made = record_ledger_readers(monkeypatch, usage_module)

    empty = await command.handler(CommandContext(argument="", ui=Silent(), host=host))
    assert empty.widget is not None and empty.widget.ledger.total.requests == 0
    assert len(made) == 1 and made[0][1].directory == made[0][0]
    assert not (tmp_path / "sessions").exists(), "reading an empty store creates nothing"

    usage = ModelUsage(
        input_tokens=100, output_tokens=10, cache_read_tokens=0, cache_write_tokens=0, reasoning_tokens=0
    )
    store = SessionStore(config.store, work)
    await store.append("s-a", "r1", AssistantMessage(content="x", model="m"), usage=usage)
    first = await command.handler(CommandContext(argument="", ui=Silent(), host=host))
    await store.append("s-a", "r2", AssistantMessage(content="y", model="m"), usage=usage)
    second = await command.handler(CommandContext(argument="", ui=Silent(), host=host))

    assert len(made) == 1, "the local fallback keeps one reader for the configured folder"
    assert first.widget.ledger.total.requests == 1 and second.widget.ledger.total.requests == 2


async def test_usage_command_supports_all_and_workspaces_arguments_across_multiple_workspaces(tmp_path: Path):
    ws_one = tmp_path / "work"
    ws_two = tmp_path / "other"
    ws_one.mkdir()
    ws_two.mkdir()
    config, command = command_over(tmp_path)
    usage_big = ModelUsage(
        input_tokens=4000, output_tokens=400, cache_read_tokens=1000, cache_write_tokens=0, reasoning_tokens=0
    )
    usage_small = ModelUsage(
        input_tokens=500, output_tokens=50, cache_read_tokens=0, cache_write_tokens=0, reasoning_tokens=0
    )
    await SessionStore(config.store, ws_one).append(
        "a", "r1", AssistantMessage(content="x", model="m1"), usage=usage_small
    )
    await SessionStore(config.store, ws_two).append(
        "b", "r2", AssistantMessage(content="y", model="m2"), usage=usage_big
    )

    host = host_for(config)
    all_result = await command.handler(CommandContext(argument="all", ui=Silent(), host=host))
    assert isinstance(all_result.widget, UsagePage)
    assert all_result.widget.tab_name == "All Models"
    assert all_result.widget.scope == "global"
    assert all_result.widget.global_ledger is not None
    assert all_result.widget.global_ledger.total.total_tokens == 4950
    assert [w.workspace for w in all_result.widget.global_ledger.workspaces] == [
        str(ws_two.resolve()),
        str(ws_one.resolve()),
    ]

    ws_result = await command.handler(CommandContext(argument="workspaces", ui=Silent(), host=host))
    assert isinstance(ws_result.widget, UsagePage)
    assert ws_result.widget.tab_name == "Workspaces"
    assert ws_result.widget.global_ledger is not None
    assert len(ws_result.widget.global_ledger.workspaces) == 2

    sessions_result = await command.handler(CommandContext(argument="sessions", ui=Silent(), host=host))
    assert isinstance(sessions_result.widget, UsagePage)
    assert sessions_result.widget.tab_name == "Sessions" and sessions_result.widget.scope == "workspace"

    bad_result = await command.handler(CommandContext(argument="bogus", ui=Silent(), host=host))
    assert bad_result.widget is None and "Usage: /usage" in bad_result.message


async def test_usage_page_unmount_cancels_in_flight_global_load():
    import asyncio

    gate = asyncio.Event()

    async def slow_loader() -> GlobalUsage:
        await gate.wait()
        return global_sample()

    page = UsagePage(sample(), workspace="~/ws-0", workspace_path="/tmp/ws-0", load_global=slow_loader, today=TODAY)
    harness = Harness(page, width=100, height=24)
    harness.write("4")
    task = page._load_task
    assert task is not None and not task.done()

    page.on_unmount()
    await asyncio.sleep(0)
    assert task.cancelled() and page._load_task is None


def test_time_window_slicing_and_t_key_filter_models_and_workspaces():
    from zettcode.sdk.translation import slice_global_usage

    data = global_sample()
    today_only = slice_global_usage(data, "today", TODAY)
    assert [w.workspace for w in today_only.workspaces] == ["/tmp/ws-0"]
    last_7d = slice_global_usage(data, "7d", TODAY)
    assert [w.workspace for w in last_7d.workspaces] == ["/tmp/ws-0", "/tmp/ws-1"]

    page = UsagePage(
        sample(),
        workspace="~/ws-0",
        workspace_path="/tmp/ws-0",
        global_ledger=data,
        tab="Workspaces",
        today=TODAY,
    )
    harness = Harness(page, width=116, height=28)
    assert page.window == "all"
    assert "7 workspaces" in harness.render().text

    harness.write("t")
    assert page.window == "30d"
    harness.write("t")
    assert page.window == "7d"
    assert "2 workspaces" in harness.render().text
    harness.write("t")
    assert page.window == "today"
    assert "1 workspace" in harness.render().text
    harness.write("t")
    assert page.window == "all"


def test_workspaces_cursor_drilldown_and_escape_returns_to_workspaces_before_closing():
    closed: list[str] = []
    page = UsagePage(
        sample(),
        workspace="~/ws-0",
        workspace_path="/tmp/ws-0",
        global_ledger=global_sample(),
        tab="Workspaces",
        today=TODAY,
        on_cancel=lambda: closed.append("closed"),
    )
    harness = Harness(page, width=116, height=28)
    harness.render()

    assert page.selected_workspace == 0
    harness.press("down")
    assert page.selected_workspace == 1

    harness.press("enter")
    assert page.inspected_workspace == "/tmp/ws-1"
    assert page.tab_name == "Models"
    frame = harness.render().text
    assert "Inspect" in frame and "ws-1" in frame

    # First Escape leaves drill-down and returns to Workspaces at the same cursor.
    harness.press("escape")
    assert page.inspected_workspace is None and page.tab_name == "Workspaces" and page.selected_workspace == 1
    assert closed == []

    # Second Escape closes the page.
    harness.press("escape")
    assert closed == ["closed"]


def test_leaving_workspace_inspect_for_all_models_clears_inspect_and_resets_global_scope():
    page = UsagePage(
        sample(),
        workspace="~/ws-0",
        workspace_path="/tmp/ws-0",
        global_ledger=global_sample(),
        tab="Workspaces",
        today=TODAY,
    )
    harness = Harness(page, width=116, height=28)
    harness.render()
    harness.press("down")
    harness.press("enter")
    assert page.inspected_workspace == "/tmp/ws-1" and page.tab_name == "Models"

    harness.write("4")
    assert page.tab_name == "All Models" and page.inspected_workspace is None
    frame = harness.render().text
    assert "Inspect" not in frame and "Global" in frame

    # Returning from All Models restores workspace scope for Sessions/Calendar too.
    page.scope = "global"
    harness.write("g")
    assert page.tab_name == "Models" and page.scope == "workspace"


def test_inspected_workspace_sessions_omit_the_redundant_workspace_column():
    page = UsagePage(
        sample(),
        workspace="~/ws-0",
        workspace_path="/tmp/ws-0",
        global_ledger=global_sample(),
        tab="Workspaces",
        today=TODAY,
    )
    harness = Harness(page, width=116, height=28)
    harness.render()
    harness.press("down")
    harness.press("enter")
    harness.write("2")
    assert page.tab_name == "Sessions" and page.inspected_workspace == "/tmp/ws-1"
    head, body = page.lines(110)
    assert not any("Workspace" in text_of(line) for line in [*head, *body])


def test_models_tab_renders_cache_strip_timing_strip_and_perf_columns():
    models = {
        "fast-model": Totals(
            requests=10,
            input_tokens=5000,
            output_tokens=1000,
            cache_read_tokens=4000,
            cache_write_tokens=500,
            reasoning_tokens=200,
            duration_ns=15_000_000_000,
            reasoning_duration_ns=3_000_000_000,
            timed_output_tokens=1000,
            timed_duration_ns=10_000_000_000,  # 100 tok/s
            ttft_ns_sum=12_000_000_000,  # 1.2s avg
            ttft_count=10,
        ),
        "slow-model": Totals(
            requests=5,
            input_tokens=2000,
            output_tokens=400,
            cache_read_tokens=1000,
            cache_write_tokens=200,
            duration_ns=20_000_000_000,
            timed_output_tokens=400,
            timed_duration_ns=16_000_000_000,  # 25 tok/s
            ttft_ns_sum=10_000_000_000,  # 2.0s avg
            ttft_count=5,
        ),
    }
    _, body = charts.models_tab(ledger_of(models=models), 130, sort_by="speed")
    rendered = "\n".join(text_of(line) for line in body)
    assert "Cache" in rendered and "Read" in rendered and "Write" in rendered and "Fresh" in rendered
    assert "Timing" in rendered and "avg TTFT" in rendered and "decode" in rendered
    assert "TTFT" in rendered and "Speed" in rendered and "Time" in rendered
    assert "100/s" in rendered and "1.2s" in rendered
    names = [piece for line in body for piece, role in line if role == "heading"]
    assert names == ["fast-model", "slow-model"]


def test_models_tab_speed_column_fits_a_four_digit_rate_and_row_width_matches_the_header():
    fast = Totals(
        requests=10,
        input_tokens=1000,
        output_tokens=2000,
        duration_ns=1_000_000_000,
        timed_output_tokens=2000,
        timed_duration_ns=1_000_000_000,  # 2000 tok/s -> 2.00K/s
    )
    _, body = charts.models_tab(ledger_of(models={"fast-model": fast}), 130, sort_by="speed")
    rendered = "\n".join(text_of(line) for line in body)
    assert "2.00K/s" in rendered
    header = next(line for line in body if "Model" in text_of(line) and "Share" in text_of(line))
    row = next(line for line in body if any(role == "heading" for _, role in line))
    assert charts.line_width(row) == charts.line_width(header)


def test_calendar_tab_renders_selected_day_breakdown_30d_trend_and_hourly_weekday_charts():
    data = global_sample()
    _, body, _, _ = charts.calendar_tab(
        data, 110, TODAY, TODAY, scope_label="7 workspaces", scope_tag="Global", workspaces=7
    )
    rendered = "\n".join(text_of(line) for line in body)

    assert "Models" in rendered and "alpha" in rendered
    assert "Workspaces" in rendered and "ws-0" in rendered
    assert "Last 26d" in rendered and "avg" in rendered
    assert "By hour" in rendered and "peak 22:00" in rendered
    assert "By day" in rendered and "peak" in rendered


def test_long_workspace_path_fits_without_truncation_on_wide_terminal():
    long_ws = "/Users/me/Desktop/workdir/changhu-site"
    entry = WorkspaceTotals(
        workspace=long_ws,
        sessions=7,
        started=_t(0),
        updated=_t(1),
        tokens=Totals(requests=100, input_tokens=612_000_000, output_tokens=1_220_000, cache_read_tokens=604_000_000),
        models=("m",),
    )
    data = GlobalUsage(workspaces=(entry,), sessions=(), models=(), days=(), total=entry.tokens)
    _, body = charts.workspaces_tab(data, 120, current_workspace=long_ws, selected_index=0)
    rendered = "\n".join(text_of(line) for line in body).replace("\\", "/")
    assert "Desktop/workdir/changhu-site" in rendered
    assert "\u2026" not in rendered


async def test_usage_command_accepts_time_window_shortcuts(tmp_path: Path):
    config, command = command_over(tmp_path)
    result = await command.handler(CommandContext(argument="7d", ui=Silent(), host=host_for(config)))
    assert isinstance(result.widget, UsagePage)
    assert result.widget.window == "7d"


def test_format_duration_and_speed_stay_compact_at_large_values():
    assert charts.format_duration(0) == "\u2014"
    assert charts.format_duration(0.42) == "420ms"
    assert charts.format_duration(12.34) == "12.3s"
    assert charts.format_duration(1800) == "30.0m"
    assert charts.format_duration(3600 * 42.3) == "42.3h"
    assert charts.format_duration(3600 * 142.4) == "142h"
    assert charts.format_duration(3600 * 1000) == "1000h"
    assert len(charts.format_duration(3600 * 1000)) <= 6
    assert charts.format_speed(1500.0) == "1.50K/s"


def test_calendar_trends_adapt_to_active_time_window():
    data = global_sample()
    _, body_7d, _, _ = charts.calendar_tab(data, 110, TODAY, TODAY, window="7d")
    text_7d = "\n".join(text_of(line) for line in body_7d)
    assert "Last 6d" in text_7d and "Last 30d" not in text_7d
    assert "00    06    12    18  23" in text_7d
    assert "Mon Tue Wed Thu Fri Sat Sun" in text_7d
    # Every category sits on its own row (By hour and By day are never side-by-side on the same line).
    assert not any("By hour" in text_of(line) and "By day" in text_of(line) for line in body_7d)

    _, body_today, _, _ = charts.calendar_tab(data, 110, TODAY, TODAY, window="today")
    text_today = "\n".join(text_of(line) for line in body_today)
    assert "Last " not in text_today
    assert "By hour" in text_today


def test_model_sort_skips_timing_modes_when_unmeasured_and_drilldown_restores_scroll():
    # sample() has no timing data, so pressing `s` cycles only tokens -> input -> output -> requests -> tokens.
    page_untimed = page_of(sample(), tab="Models")
    harness_u = Harness(page_untimed, width=100, height=20)
    seen = [page_untimed.model_sort_by]
    for _ in range(4):
        harness_u.write("s")
        seen.append(page_untimed.model_sort_by)
    assert seen == ["tokens", "input", "output", "requests", "tokens"]

    # Drill down from a scrolled row in Workspaces, then Escape back: offset keeps that row visible.
    page = UsagePage(
        sample(),
        workspace="~/ws-0",
        workspace_path="/tmp/ws-0",
        global_ledger=global_sample(),
        tab="Workspaces",
        today=TODAY,
    )
    harness = Harness(page, width=100, height=16)
    harness.render()
    harness.press("end")
    assert page.selected_workspace == 6
    offset_before = page.offset
    assert offset_before > 0

    harness.press("enter")
    assert page.inspected_workspace == "/tmp/ws-6"
    harness.press("escape")
    assert page.tab_name == "Workspaces" and page.selected_workspace == 6
    assert page.offset > 0, "returning from drill-down must keep the selected workspace scrolled into view"


def test_slice_workspace_usage_respects_upper_date_bound():
    from zettcode.sdk.translation import slice_workspace_usage

    future_day = TODAY + timedelta(days=3)
    usage = WorkspaceUsage(
        sessions=(),
        models=(ModelTotals("m", tally(200, 20, requests=2)),),
        days=(
            DayTotals(TODAY, tally(100, 10), models=(ModelTotals("m", tally(100, 10)),)),
            DayTotals(future_day, tally(100, 10), models=(ModelTotals("m", tally(100, 10)),)),
        ),
        total=tally(200, 20, requests=2),
    )
    today_only = slice_workspace_usage(usage, "today", TODAY)
    assert [d.day for d in today_only.days] == [TODAY]
    assert today_only.total.total_tokens == 110


def test_time_window_slices_session_totals_by_day_and_drops_sessions_without_spend_in_it():
    from dataclasses import replace

    from zettcode.sdk.translation import slice_global_usage, slice_workspace_usage

    old = TODAY - timedelta(days=40)
    recent = TODAY - timedelta(days=1)
    mixed = SessionTotals(
        "s1",
        "Long running",
        _t(40),
        _t(0),
        tally(300, 30, requests=3),
        ("a", "b"),
        days=(
            DayTotals(old, tally(200, 20, requests=2), models=(ModelTotals("a", tally(200, 20, requests=2)),)),
            DayTotals(recent, tally(100, 10), models=(ModelTotals("b", tally(100, 10)),)),
        ),
    )
    touched_today = SessionTotals(
        "s2",
        "Old work",
        _t(50),
        _t(0),
        tally(50, 5),
        ("a",),
        days=(DayTotals(old, tally(50, 5), models=(ModelTotals("a", tally(50, 5)),)),),
    )
    days = (
        DayTotals(old, tally(250, 25), models=(ModelTotals("a", tally(250, 25)),)),
        DayTotals(recent, tally(100, 10), models=(ModelTotals("b", tally(100, 10)),)),
    )
    models = (ModelTotals("a", tally(250, 25)), ModelTotals("b", tally(100, 10)))
    ws = WorkspaceUsage(
        sessions=(mixed, touched_today),
        models=models,
        days=days,
        total=tally(350, 35, requests=3),
    )

    sliced = slice_workspace_usage(ws, "7d", TODAY)
    assert [row.id for row in sliced.sessions] == ["s1"], "a session touched today has no spend in the window"
    assert sliced.sessions[0].tokens == tally(100, 10)
    assert sliced.sessions[0].models == ("b",)
    assert [day.day for day in sliced.sessions[0].days] == [recent]
    assert sliced.total == tally(100, 10)

    global_usage = GlobalUsage(
        workspaces=(
            WorkspaceTotals(
                workspace="/tmp/ws",
                sessions=2,
                started=_t(50),
                updated=_t(0),
                tokens=ws.total,
                models=("a", "b"),
                model_totals=models,
                days=days,
            ),
        ),
        sessions=(replace(mixed, workspace="/tmp/ws"), replace(touched_today, workspace="/tmp/ws")),
        models=models,
        days=days,
        total=ws.total,
    )
    sliced_global = slice_global_usage(global_usage, "7d", TODAY)
    assert [row.id for row in sliced_global.sessions] == ["s1"]
    assert sliced_global.sessions[0].tokens == tally(100, 10)
    assert sliced_global.workspaces[0].sessions == 1
    assert sliced_global.workspaces[0].tokens == tally(100, 10)


def test_time_window_drops_a_modern_session_with_no_spend_even_when_it_was_touched_in_it():
    from datetime import datetime, timezone

    from zettcode.sdk.translation import slice_global_usage, slice_workspace_usage

    today = datetime(2026, 10, 16, tzinfo=timezone.utc)
    old = TODAY - timedelta(days=40)
    empty = SessionTotals("empty", "Never answered", today, today, Totals(), (), days=())
    old_spend_touched_today = SessionTotals(
        "old-today",
        "Old work",
        old,
        today,
        tally(50, 5),
        ("a",),
        days=(DayTotals(old, tally(50, 5), models=(ModelTotals("a", tally(50, 5)),)),),
    )
    legacy = SessionTotals("legacy", "Before days", old, today, tally(40, 4), ("a",))
    days = (DayTotals(old, tally(90, 9), models=(ModelTotals("a", tally(90, 9)),)),)
    models = (ModelTotals("a", tally(90, 9)),)
    ws = WorkspaceUsage(
        sessions=(empty, old_spend_touched_today, legacy),
        models=models,
        days=days,
        total=tally(90, 9, requests=2),
    )

    sliced = slice_workspace_usage(ws, "today", TODAY)
    assert [row.id for row in sliced.sessions] == ["legacy"], "zero-spend and old-spend sessions are dropped"

    global_usage = GlobalUsage(
        workspaces=(
            WorkspaceTotals(
                workspace="/tmp/ws",
                sessions=3,
                started=old,
                updated=today,
                tokens=ws.total,
                models=("a",),
                model_totals=models,
                days=days,
            ),
        ),
        sessions=tuple(row for row in ws.sessions),
        models=models,
        days=days,
        total=ws.total,
    )
    sliced_global = slice_global_usage(global_usage, "today", TODAY)
    assert [row.id for row in sliced_global.sessions] == ["legacy"]


def test_style_of_is_cached_per_role_and_rebuilt_when_the_theme_changes(monkeypatch):
    from zettcode.commands.usage_page import HEAT, heat_colour

    page = page_of(ledger_of(days={TODAY: tally(10)}))
    first = page.style_of("heat2")
    assert page.style_of("heat2") is first
    assert page._style_cache is not None and page._style_cache[0] is page.theme

    selected = page.style_of("sel:heat2")
    assert page.style_of("sel:heat2") is selected
    assert selected.foreground == first.foreground

    monkeypatch.setattr(type(page), "theme", property(lambda self: LIGHT))
    light = page.style_of("heat2")
    assert light is not first
    assert light.foreground == blend(LIGHT.surface_alt, heat_colour(LIGHT), HEAT[2])
    assert light.background == LIGHT.surface_alt
    assert page._style_cache[0] is LIGHT
    assert page.style_of("sel:heat2").foreground == light.foreground


def test_usage_page_supports_current_session_scope_and_cycle():
    from zettcode.sdk.translation import session_usage_for

    day_a = DayTotals(TODAY, tally(500, 100), models=(ModelTotals("deepseek-v4", tally(500, 100)),))
    day_b = DayTotals(TODAY, tally(2000, 400), models=(ModelTotals("claude-sonnet", tally(2000, 400)),))
    sess_a = SessionTotals("sess-a", "Current fix", _t(0), _t(0), tally(500, 100), ("deepseek-v4",), 2, (day_a,))
    sess_b = SessionTotals("sess-b", "Other work", _t(0), _t(0), tally(2000, 400), ("claude-sonnet",), 4, (day_b,))
    ws = WorkspaceUsage(
        sessions=(sess_a, sess_b),
        models=(ModelTotals("claude-sonnet", tally(2000, 400)), ModelTotals("deepseek-v4", tally(500, 100))),
        days=(
            DayTotals(
                TODAY,
                tally(2500, 500),
                models=(ModelTotals("claude-sonnet", tally(2000, 400)), ModelTotals("deepseek-v4", tally(500, 100))),
            ),
        ),
        total=tally(2500, 500),
    )
    sess_ledger = session_usage_for(ws, "sess-a")
    assert sess_ledger.total.total_tokens == 600
    assert [m.model for m in sess_ledger.models] == ["deepseek-v4"]

    global_usage = GlobalUsage(workspaces=(), sessions=(sess_a, sess_b), models=ws.models, days=ws.days, total=ws.total)
    page = UsagePage(
        ws,
        workspace="~/proj",
        session_ledger=sess_ledger,
        session_label="Current fix",
        global_ledger=global_usage,
        scope="session",
        today=TODAY,
    )
    harness = Harness(page, width=100, height=24)
    snap = harness.render().text
    assert "Session" in snap and "Current fix" in snap
    assert "deepseek-v4" in snap
    assert "claude-sonnet" not in snap

    # Pressing 'g' from Session returns to Workspace, then Global, then back to Session.
    harness.press("g")
    assert page.scope == "workspace"
    assert "claude-sonnet" in harness.render().text

    harness.press("g")
    assert page.tab_name == "All Models"

    harness.press("g")
    assert page.scope == "session" and page.tab_name == "Models"

    # Pressing 'c' toggles directly between Workspace and Current Session.
    harness.press("c")
    assert page.scope == "workspace"
    harness.press("c")
    assert page.scope == "session"


def test_usage_page_renders_logged_in_5h_and_weekly_quotas_and_omits_when_logged_out():
    from zettcode.sdk.external_quotas import HarnessQuota, QuotaGroup, QuotaWindow

    now_ts = 1_800_000_000.0
    quotas = (
        HarnessQuota(
            harness="agy",
            title="AGY",
            groups=(
                QuotaGroup(
                    name="Gemini Models",
                    five_hour=QuotaWindow("5h", "5h", 6.2, resets_at=now_ts + 3600 + 46 * 60),
                    weekly=QuotaWindow("weekly", "7d", 44.0, resets_at=now_ts + 2 * 86_400 + 10 * 3600),
                ),
                QuotaGroup(
                    name="Claude and GPT models",
                    five_hour=QuotaWindow("5h", "5h", 0.0),
                    weekly=QuotaWindow("weekly", "7d", 0.0),
                ),
            ),
        ),
        HarnessQuota(
            harness="codex",
            title="Codex",
            plan="Plus",
            groups=(
                QuotaGroup(
                    name="Codex",
                    five_hour=QuotaWindow("5h", "5h", 18.0, resets_at=now_ts + 3 * 3600 + 12 * 60),
                    weekly=QuotaWindow(
                        "weekly", "7d", 82.0, resets_at=now_ts + 4 * 86_400 + 5 * 3600, status="warning"
                    ),
                ),
            ),
        ),
        HarnessQuota(
            harness="claude-code",
            title="Claude Code",
            plan="Max",
            groups=(
                QuotaGroup(
                    name="Claude Code",
                    five_hour=QuotaWindow("5h", "5h", 95.0, resets_at=now_ts + 25 * 60, status="rejected"),
                    weekly=QuotaWindow("weekly", "7d", 71.0, resets_at=now_ts + 5 * 86_400),
                ),
            ),
        ),
    )

    # Even in an empty workspace with zero model replies, logged-in 5h and 7d quotas render cleanly.
    empty_page = UsagePage(ledger_of(), workspace="~/fresh", quotas=quotas, now_epoch=now_ts, today=TODAY)
    wide_text = render_block(empty_page, width=108, height=22)
    assert "Account quota (used)" in wide_text
    assert "AGY \u00b7 Gemini Models" in wide_text
    assert "Codex (Plus)" in wide_text
    assert "Claude Code (Max)" in wide_text
    assert "5h" in wide_text and "7d" in wide_text
    assert "1h 46m" in wide_text and "2d 10h" in wide_text
    assert "82%" in wide_text and "95%" in wide_text

    # When not logged in (quotas=()), no Account quota section appears anywhere.
    logged_out_page = UsagePage(ledger_of(), workspace="~/fresh", quotas=(), now_epoch=now_ts, today=TODAY)
    assert "Account quota" not in render_block(logged_out_page, width=108, height=18)

    # Invariant U24: renders without overflow or crash across narrow/extreme terminal sizes down to 1x1.
    from zettcode.commands.usage_page import _responsive_quota_section

    for w in (120, 84, 76, 52, 36, 18, 4, 1):
        q_lines = _responsive_quota_section(quotas, w, now_epoch=now_ts)
        assert all(charts.line_width(line) <= w for line in q_lines)
    for width, height in ((120, 26), (84, 22), (76, 20), (52, 22), (36, 20), (18, 12), (6, 4), (1, 1)):
        render_block(empty_page, width=width, height=height)


async def test_usage_page_streams_async_quotas_on_mount_and_cancels_on_close():
    import asyncio

    from zettcode.sdk.external_quotas import HarnessQuota, QuotaGroup, QuotaWindow

    gate = asyncio.Event()
    cancelled = False

    async def slow_quotas():
        nonlocal cancelled
        try:
            await gate.wait()
            return (
                HarnessQuota(
                    harness="agy",
                    title="AGY",
                    groups=(
                        QuotaGroup(
                            name="Gemini Models",
                            five_hour=QuotaWindow("5h", "5h", 15.0),
                            weekly=QuotaWindow("weekly", "7d", 40.0),
                        ),
                    ),
                ),
            )
        except asyncio.CancelledError:
            cancelled = True
            raise

    page = UsagePage(ledger_of(), workspace="~/ws", load_quotas=slow_quotas, today=TODAY)
    harness = Harness(page, width=96, height=18)
    assert "Account quota" not in harness.render().text

    gate.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    rendered = harness.render().text
    assert "Account quota (used)" in rendered
    assert "15%" in rendered and "40%" in rendered

    # Closing while a refresh is in flight cancels the background task cleanly.
    never = asyncio.Event()
    page2 = UsagePage(ledger_of(), workspace="~/ws", load_quotas=never.wait, on_cancel=lambda: None, today=TODAY)  # type: ignore[arg-type]
    harness2 = Harness(page2, width=80, height=14)
    harness2.render()
    assert page2._quota_task is not None
    harness2.press("escape")
    await asyncio.sleep(0)
    assert page2._quota_task is None and cancelled is False
