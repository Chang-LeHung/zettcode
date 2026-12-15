"""The page ``/plugins`` opens: the plugins a reader can switch, the program's own first.

The rows come from the engine's catalog and the writing is the command's; what is tested here is the page — how it
groups, what it draws, and what a key or a click does to it.
"""

from __future__ import annotations

from zettcode.app.ui.widgets.plugins_page import LIST_TOP, OFF_IN_CONFIG, PluginRow, PluginsPage
from zettcode.tui import DARK, FocusEvent, MouseAction, MouseEvent
from zettcode.tui.testing import Harness, render_block

#: What a small installation looks like: two the program carries (each with its own setting), a compiled-in one that
#: failed, and four installed beside it — one failed (the switch file can still leave it out) and one held by the
#: configuration file (no switch).
ROWS = (
    PluginRow("skills", "skills", setting="skills.enabled"),
    PluginRow("mcp", "mcp", setting="mcp.enabled"),
    PluginRow(
        "coding",
        "coding",
        required=True,
        failure="no plugin provides the model",
        switchable=False,
        why="it could not load, so there is no switch to move",
    ),
    PluginRow("monitor", "zettcode-monitor"),
    PluginRow("acme", "zettcode-acme", enabled=False),
    PluginRow("search", "zettcode-search", failure="missing binary", why=""),
    PluginRow(
        "quiet",
        "zettcode-quiet",
        enabled=False,
        switchable=False,
        why="switched off in the configuration file",
    ),
)

#: The one row of the fixture the configuration file holds: the page draws it, without a switch.
FIXED = "zettcode-quiet"

#: The two rows without a switch, and what each one is: a failed compiled-in plugin, and one the file holds.
NO_SWITCH = ("coding", "quiet")


class Applied:
    """What the page handed over, and whether it was let go of instead."""

    def __init__(self) -> None:
        self.changes: dict[str, bool] | None = None
        self.cancelled = 0

    def apply(self, changes: dict[str, bool]) -> None:
        self.changes = changes

    def cancel(self) -> None:
        self.cancelled += 1


def _page(rows=ROWS) -> tuple[PluginsPage, Applied]:
    applied = Applied()
    page = PluginsPage(rows, on_apply=applied.apply, on_cancel=applied.cancel)
    return page, applied


def _harness(page: PluginsPage, size: tuple[int, int] = (84, 18)) -> Harness:
    harness = Harness(root=page, width=size[0], height=size[1], clock=lambda: 1_000.0)
    harness.render()
    return harness


def _text(page: PluginsPage) -> str:
    return render_block(page, width=84, height=18).split("-- styles --")[0]


def _wide(page: PluginsPage, width: int = 120) -> list[str]:
    """Return the page's lines at a width that has room for the description column and nothing else."""
    lines = render_block(page, width=width, height=18).split("-- styles --")[0].splitlines()
    return lines[:-2]  # the line under the list and the keys are not rows


def test_a_row_says_what_the_plugin_does_after_the_place_its_switch_writes():
    page, _ = _page(
        (
            PluginRow("skills", "skills", setting="skills.enabled", description="The slash commands"),
            PluginRow("monitor", "zettcode-monitor", description="Every model call, exported as HTML"),
        )
    )

    lines = _wide(page)

    skill = next(line for line in lines if "skills.enabled" in line)
    monitor = next(line for line in lines if "zettcode-monitor" in line)
    assert "The slash commands" in skill and "Every model call, exported as HTML" in monitor
    assert skill.index("skills.enabled") == monitor.index("zettcode-monitor"), "the setting column lines up"
    assert skill.index("The slash commands") == monitor.index("Every model call"), "and so does the one after it"


def test_a_page_with_no_room_for_both_columns_keeps_the_setting_and_leaves_the_rest_to_the_line_below():
    page, _ = _page((PluginRow("skills", "skills", setting="skills.enabled", description="The slash commands"),))

    text = _text(page)

    assert "skills.enabled" in text
    assert "The slash commands" not in text, "the row has no room for it; the marked plugin's line still can"
    page.mark = 0
    assert "skills (skills.enabled) loads at the next start" in _text(page)


def test_a_failed_row_says_why_where_the_description_would_be():
    page, _ = _page(
        (PluginRow("search", "zettcode-search", failure="missing binary", why=""),),
    )

    lines = _wide(page)

    failed = next(line for line in lines if "zettcode-search" in line)
    assert "could not load: missing binary" in failed


def test_a_plugin_that_lost_its_name_says_so_without_a_switch():
    note = "the file fake.py: presenters already has the name 'presenters'"
    page, _ = _page(
        (
            PluginRow("presenters", "presenters"),
            PluginRow("presenters", "presenters", enabled=False, switchable=False, note=note),
        )
    )

    text = _text(page)

    assert "name taken" in text
    assert page.changes == {}, "the note row does not overwrite the winner's switch"
    assert page.shown == {"presenters": True}, "only the winner has a switch"

    page.mark = 1
    assert "already has the name" in _text(page), "the line under the list says who wanted it"


def test_the_page_lists_every_plugin_in_one_list_and_says_which_setting_a_switch_writes():
    page, _ = _page()

    text = _text(page)

    assert text.index("skills") < text.index("monitor"), "one list, in the order the catalog gave"
    assert "skills.enabled" in text, "a plugin with a setting says which one its switch writes"
    assert "4 of 5 on" in text, "the count is of the switches the page can move"
    assert "could not load: missing" in text, "an installed plugin that failed says why"
    assert "could not load: no plugin" in text, "and so does a compiled-in one, as far as the column holds"
    assert OFF_IN_CONFIG in text, "a switch the configuration file owns says so"
    assert "Esc cancel" in text


def test_a_failed_plugin_keeps_its_switch_only_when_it_is_installed():
    """The switch file is what leaves an installed plugin out, so its row still has one; a compiled-in one has not."""
    page, _ = _page()
    harness = _harness(page)

    assert page.shown == {
        "skills": True,
        "mcp": True,
        "zettcode-monitor": True,
        "zettcode-acme": False,
        "zettcode-search": True,
    }, "the failed installed plugin is still switchable"

    search = next(index for index, row in enumerate(page.rows) if row.name == "search")
    page.mark = search
    harness.press("left")
    assert page.shown["zettcode-search"] is False, "its switch moves"

    coding = next(index for index, row in enumerate(page.rows) if row.name == "coding")
    page.mark = coding
    assert "could not load: no plugin provides the model" in _text(page), "the whole reason is on the line below"
    harness.press("left")
    assert page.note == "it could not load, so there is no switch to move"


def test_a_plugin_the_program_carries_is_switched_by_its_setting():
    page, applied = _page()
    harness = _harness(page)

    harness.press("left")
    harness.press("enter")

    assert page.note is None, "the switch moves: there is a setting behind it"
    assert applied.changes == {"skills": False}


def test_the_arrows_move_the_marker_and_the_switch_moves_with_left_and_right():
    page, _ = _page()
    harness = _harness(page)

    harness.press("down")
    harness.press("down")
    assert page.rows[page.mark].name == "monitor"

    harness.press("left")
    assert page.shown["zettcode-monitor"] is False

    text = _text(page)
    assert "not applied" in text, "the title says the switches have not been written down"
    assert "monitor: zettcode-monitor is left out of the next start" in text
    # The knob takes a moment to arrive; the word beside it has already changed.
    assert "off" in text

    harness.press("right")
    assert page.shown["zettcode-monitor"] is True


def test_the_space_bar_is_a_character_in_the_search_box_not_a_press_on_the_switch():
    """A description has spaces in it, so a space belongs to the query; the switch moves with Left, Right or a click."""
    page, _ = _page((PluginRow("monitor", "zettcode-monitor", description="Every model call, exported as HTML"),))

    _harness(page).write("model call")

    assert page.query == "model call"
    assert page.changes == {}, "the space bar did not press the switch under the marker"
    assert "monitor" in _text(page)


def test_the_search_caret_goes_out_when_the_terminal_window_loses_focus():
    page, _ = _page((PluginRow("monitor", "zettcode-monitor", description="Every model call, exported as HTML"),))
    harness = _harness(page)

    harness.write("mon")
    assert "\u2588" in harness.render().text, "the box has the keyboard, so its caret is lit"
    harness.dispatch(FocusEvent(focused=False))
    assert "\u2588" not in harness.render().text, "an unfocused window leaves no bright caret"
    harness.dispatch(FocusEvent(focused=True))
    assert "\u2588" in harness.render().text


def test_the_search_box_shows_no_caret_until_it_holds_the_keyboard():
    page, _ = _page((PluginRow("skills", "skills"), PluginRow("mcp", "mcp")))
    harness = _harness(page)
    layout = page._layout()

    def caret() -> bool:
        return "\u2588" in harness.render().text

    def click_search() -> None:
        page.handle(MouseEvent(x=6, y=page.rect.y + layout.search + 1, action=MouseAction.DOWN), None)

    assert not caret(), "the list opens with the keyboard, not the search box"

    harness.write("s")
    assert caret(), "typing puts the caret in the box"
    harness.press("escape")
    assert not page.query and caret(), "clearing the query keeps the box focused"

    harness.write("s")
    harness.press("down")
    assert not caret(), "moving the list takes the keyboard back"

    harness.paste("k")
    assert page.query == "sk" and caret(), "a paste focuses the box"
    harness.press("backspace")
    assert page.query == "s" and caret(), "so does Backspace"
    harness.press("left")
    assert not caret(), "switching a plugin hands the keyboard back to the list"

    harness.press("backspace")
    assert caret(), "Backspace on an empty box still focuses it"
    harness.press("right")
    assert not caret(), "the right switch key does too"

    harness.press("backspace")
    assert caret()
    page.handle(MouseEvent(x=6, y=page.rect.y + layout.list_top, action=MouseAction.SCROLL_DOWN), None)
    assert not caret(), "the wheel scrolls the list and takes the keyboard back"

    click_search()
    assert caret(), "a click inside the box puts the caret there"
    switch = page._switch_column()
    page.handle(MouseEvent(x=switch + 2, y=page.rect.y + layout.list_top, action=MouseAction.DOWN), None)
    assert not caret(), "a click on a switch is a list interaction"

    click_search()
    assert caret()
    page.handle(MouseEvent(x=6, y=page.rect.y + layout.list_top, action=MouseAction.DOWN), None)
    assert not caret(), "a click on a row gives the keyboard back to the list"


def test_the_marker_rounds_from_the_last_row_to_the_first_and_back():
    page, _ = _page()
    harness = _harness(page)

    harness.press("up")
    assert page.mark == len(ROWS) - 1
    harness.press("down")
    assert page.mark == 0


def test_enter_hands_over_only_what_changed_and_escape_hands_over_nothing():
    page, applied = _page()
    harness = _harness(page)

    harness.press("down")
    harness.press("down")
    harness.press("left")
    harness.press("down")
    harness.press("right")
    harness.press("enter")

    assert applied.changes == {"zettcode-monitor": False, "zettcode-acme": True}

    page, applied = _page()
    _harness(page).press("escape")

    assert applied.cancelled == 1 and applied.changes is None


def test_a_plugin_the_configuration_file_switched_off_cannot_be_switched_on_here():
    page, applied = _page()
    harness = _harness(page)
    for _ in range(len(ROWS) - 1):
        harness.press("down")
    assert page.rows[page.mark].name == "quiet"

    harness.press("right")
    harness.press("enter")

    assert page.note == "switched off in the configuration file", "the catalog's own reason, said again on the row"
    assert applied.changes == {}


def test_a_click_on_a_switch_flips_it_and_a_click_on_the_row_marks_it():
    page, _ = _page()
    _harness(page)
    switch = page._switch_column()

    # The list starts seven rows down, under the title, the search box, the heading and its rule: 0 skills, 1 mcp,
    # 2 monitor, 3 acme, 4 search, 5 coding, 6 quiet.
    page.handle(MouseEvent(x=switch + 2, y=LIST_TOP + 2, action=MouseAction.DOWN), None)
    assert page.rows[page.mark].name == "monitor"
    assert page.shown["zettcode-monitor"] is False, "a click on the switch is a press on it"

    page.handle(MouseEvent(x=6, y=LIST_TOP + 3, action=MouseAction.DOWN), None)
    assert page.rows[page.mark].name == "acme"
    assert page.shown["zettcode-acme"] is False, "a click on the name only moves the marker"

    page.handle(MouseEvent(x=6, y=LIST_TOP + 3, action=MouseAction.SCROLL_DOWN), None)
    assert page.rows[page.mark].name == "search"


def test_a_page_with_no_row_for_the_line_under_the_list_keeps_its_one_row():
    page, _ = _page()

    text = render_block(page, width=60, height=7).split("-- styles --")[0]

    assert "1. skills" in text, "the line under the list would be the row itself on a page this short"


def test_a_list_longer_than_the_screen_scrolls_to_the_marked_row():
    rows = tuple(PluginRow(f"plugin-{index}", f"third-party-{index}") for index in range(30))
    page, _ = _page(rows)
    harness = _harness(page, (84, 14))

    harness.press("end")

    text = _text(page)
    assert page.mark == len(rows) - 1
    assert "third-party-29" in text, "the last row is on screen"
    assert "plugin-0 " not in text, "and the first is not"
    assert "\u25b2" in text, "a mark at the edge says there is more list above"


def test_the_rows_a_reader_can_switch_come_first_and_the_fixed_ones_after_them():
    """The top of the list is the part a reader can act on; a row nothing here can move goes under it."""
    page, _ = _page()

    assert [row.name for row in page.rows] == [
        "skills",
        "mcp",
        "monitor",
        "acme",
        "search",
        "coding",
        "quiet",
    ], "the switchable rows keep the catalog's order, the failed-but-switchable one included"

    text = _text(page)
    assert text.index("5. search") < text.index("6. coding") < text.index("7. quiet")


def test_every_row_carries_its_number_from_the_top_of_the_list():
    page, _ = _page()

    text = _text(page)

    for number, name in enumerate(("skills", "mcp", "monitor", "acme", "search", "coding", "quiet"), 1):
        assert f"{number}. {name}" in text, f"{name} is row {number}"
    assert page.digits == 1


def test_typing_narrows_the_list_to_the_names_and_descriptions_that_hold_it():
    page, _ = _page(
        (
            PluginRow("skills", "skills", setting="skills.enabled", description="The slash commands"),
            PluginRow("monitor", "zettcode-monitor", description="Every model call, exported as HTML"),
            PluginRow("quiet", "zettcode-quiet", enabled=False, switchable=False, why="the file holds it"),
        )
    )
    harness = _harness(page)

    harness.write("model")

    assert page.query == "model"
    text = _text(page)
    assert "monitor" in text and "skills" not in text, "a description is enough to find a plugin by"
    assert "Esc clear" in text, "Escape has the box to clear before it can close the page"

    harness.press("backspace")
    assert page.query == "mode"
    harness.press("escape")
    harness.write("html")
    assert "monitor" in _text(page) and "skills" not in _text(page), "any word of it finds the plugin"

    harness.press("escape")
    harness.write("slash")
    assert "skills" in _text(page) and "monitor" not in _text(page), "and so does a name"


def test_a_match_keeps_the_number_it_has_in_the_whole_list():
    page, _ = _page()
    harness = _harness(page)

    harness.write("mon")

    text = _text(page)
    assert "3. monitor" in text, "a search narrows the rows but does not renumber them"
    assert "1. skills" not in text


def test_a_distribution_name_finds_a_plugin_whose_name_and_description_miss():
    page, _ = _page(
        (
            PluginRow("todos", "zettcode-todos", description="The plan"),
            PluginRow("skills", "skills", description="The slash commands"),
        )
    )

    _harness(page).write("zettcode-")

    assert page.query == "zettcode-"
    assert "todos" in _text(page) and "skills" not in _text(page), "the origin decides the match"


def test_a_name_as_wide_as_its_column_keeps_its_last_letter_before_the_switch():
    rows = (
        PluginRow("a" * 24, "zettcode-long"),
        *(PluginRow(f"plugin-{index}", f"third-party-{index}") for index in range(10)),
    )
    page, _ = _page(rows)
    assert page.digits == 2, "eleven rows: the numbers take two columns"

    first = next(line for line in _wide(page) if "aaaa" in line)

    assert "a" * 24 + "\u2501" in first, "the switch starts after the name, not on its last letter"
    assert page._switch_column() == page._name_column() + 24


def test_a_click_on_a_narrowed_list_marks_the_line_under_it():
    rows = tuple(PluginRow(f"plugin-{index}", f"third-party-{index}") for index in range(20))
    page, _ = _page(rows)
    harness = _harness(page, (84, 14))
    harness.write("plugin-1")
    assert len(page._lines) == 11, "the query really narrows the list: plugin-1 and plugin-10 through plugin-19"
    harness.press("end")
    harness.render()  # the list only scrolls when it is painted

    page.handle(MouseEvent(x=6, y=LIST_TOP, action=MouseAction.DOWN), None)
    assert page.rows[page.mark].name == f"plugin-{page._lines[page.top]}", "the first line the filter shows"

    page.handle(MouseEvent(x=6, y=LIST_TOP + page._view() - 1, action=MouseAction.DOWN), None)
    assert page.rows[page.mark].name == f"plugin-{page._lines[page.top + page._view() - 1]}", "and the last one"


def test_a_switch_for_a_plugin_the_query_hides_shows_the_rows_again():
    page, _ = _page()
    harness = _harness(page)
    harness.write("monitor")

    page.set("zettcode-quiet", False)

    assert page.query == "", "a row the box hides has nowhere to show its reason"
    assert page.rows[page.mark].name == "quiet"
    assert "quiet: switched off in the configuration file" in _text(page)


def test_a_search_with_no_match_says_so_and_takes_the_query_back_before_it_closes():
    page, applied = _page()
    harness = _harness(page)

    harness.write("zzz")

    assert "No plugin matches \u201czzz\u201d" in _text(page)
    harness.press("escape")
    assert page.query == "" and applied.cancelled == 0, "the box is cleared before the page is given up"
    assert "1. skills" in _text(page)
    harness.press("escape")
    assert applied.cancelled == 1


def test_a_plugin_the_search_finds_is_switched_here():
    page, applied = _page()
    harness = _harness(page)

    harness.write("moni")
    harness.press("left")
    harness.press("enter")

    assert applied.changes == {"zettcode-monitor": False}


async def test_the_command_opens_the_page_and_escape_leaves_it_unwritten(tmp_path, monkeypatch):
    """`/plugins` on its own is the page, not a paragraph: Escape closes it and writes nothing."""
    from test_zettcode_app import _harness as app_harness
    from test_zettcode_app import _type_command, build_app, walk

    app = build_app()
    harness = app_harness(app)
    harness.render()

    await _type_command(app, harness, "/plugins")

    page = next(widget for widget in walk(app.app.screens.top.widget) if isinstance(widget, PluginsPage))
    names = {row.origin for row in page.rows}
    assert {"memory", "daemon-guide", "skills", "pets"} <= names, "every plugin has a row, loaded or not"
    assert app.app.screens.top.name == "page"
    harness.press("escape")
    assert not [entry for entry in app.transcript.entries if entry.kind == "notice"]


def test_the_column_headings_line_up_with_the_columns_the_rows_use():
    page, _ = _page(
        (PluginRow("skills", "skills", setting="skills.enabled", description="The slash commands"),),
    )
    harness = _harness(page, (120, 18))

    lines = harness.render().text.splitlines()
    heading = next(line for line in lines if "Switch" in line)

    assert heading.index("Plugin") == page._name_column()
    assert heading.index("Switch") == page._switch_column()
    assert heading.index("Writes") == page._setting_column()
    assert heading.index("About") == page._description_column()


def test_the_writes_heading_is_drawn_only_when_the_rows_show_the_setting_column():
    for width in (58, 59, 70, 71, 84, 92, 93, 120):
        page, _ = _page(
            (PluginRow("skills", "skills", setting="skills.enabled", description="The slash commands"),),
        )
        harness = _harness(page, (width, 18))
        lines = harness.render().lines
        layout = page._layout()
        heading = lines[page.rect.y + layout.heading]
        row = lines[page.rect.y + layout.list_top]

        assert ("Writes" in heading) == ("skills.enabled" in row), f"width {width}: heading and column disagree"
        assert "Wri\u2026" not in heading and "Writ\u2026" not in heading


def test_the_marked_row_is_banded_across_the_list_with_the_selection_colour():
    page, _ = _page(
        (
            PluginRow("skills", "skills", setting="skills.enabled"),
            PluginRow("mcp", "mcp", setting="mcp.enabled"),
        )
    )
    harness = _harness(page, (120, 18))
    snapshot = harness.render()
    layout = page._layout()
    marked_y = page.rect.y + layout.list_top
    plain_y = marked_y + 1

    def backgrounds(y: int) -> list[str | None]:
        cells: list[str | None] = []
        for span in snapshot.styled[y]:
            cells.extend([span.style.background] * len(span.text))
        return cells

    marked = backgrounds(marked_y)
    plain = backgrounds(plain_y)
    for column in (2, 4, page._name_column(), page._switch_column()):
        assert marked[column] == DARK.selection, "the whole marked row sits on the selection band"
        assert plain[column] == DARK.surface_alt, "and the rows beside it keep the page surface"


def test_every_part_of_the_page_keeps_its_own_row_at_short_heights():
    rows = (PluginRow("skills", "skills", setting="skills.enabled"), PluginRow("mcp", "mcp", setting="mcp.enabled"))
    for height in range(1, 13):
        page, _ = _page(rows)
        harness = _harness(page, (60, height))
        snapshot = harness.render()
        layout = page._layout()
        assert page.rect.height == height
        used: dict[int, str] = {}
        for name in ("title", "search", "heading", "rule", "description", "bottom_rule", "footer"):
            row = getattr(layout, name)
            if row is None:
                continue
            assert 0 <= row < height, f"height {height}: {name} at {row} is outside the page"
            assert row not in used, f"height {height}: {name} shares row {row} with {used[row]}"
            used[row] = name
        for offset in range(layout.view):
            row = layout.list_top + offset
            assert 0 <= row < height, f"height {height}: list row {row} is outside the page"
            assert row not in used, f"height {height}: list row {row} shares its row with {used[row]}"
        if layout.footer is not None:
            assert "\u25bc" not in snapshot.lines[layout.footer], "a scroll mark never lands on the keys"
        if height >= 5 and layout.view:
            assert "1. skills" in snapshot.lines[layout.list_top]


def test_a_click_in_the_compact_layout_hits_the_list_row_and_not_the_footer():
    page, _ = _page((PluginRow("skills", "skills"), PluginRow("mcp", "mcp")))
    _harness(page, (84, 8))
    layout = page._layout()
    assert layout.list_top == 5 and layout.view == 1

    assert page.handle(MouseEvent(x=6, y=layout.footer, action=MouseAction.DOWN), None) is False
    assert page.handle(MouseEvent(x=6, y=layout.list_top + layout.view, action=MouseAction.DOWN), None) is False
    assert page.handle(MouseEvent(x=6, y=layout.list_top, action=MouseAction.DOWN), None) is True
    assert page.mark == page._lines[page.top]


def test_the_footer_falls_back_to_fewer_keys_on_a_narrow_page():
    page, _ = _page((PluginRow("skills", "skills", setting="skills.enabled"),))
    wide = _harness(page, (120, 18)).render().text
    assert "Type search" in wide and "Esc cancel" in wide

    narrow_page, _ = _page((PluginRow("skills", "skills", setting="skills.enabled"),))
    narrow = _harness(narrow_page, (52, 18)).render().text
    assert "Esc cancel" in narrow and "Type search" not in narrow

    searching_page, _ = _page((PluginRow("skills", "skills", setting="skills.enabled"),))
    searching = _harness(searching_page, (120, 18))
    searching.write("s")
    searching_text = searching.render().text
    assert "Esc clear" in searching_text and "Esc cancel" not in searching_text
