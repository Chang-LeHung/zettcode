"""`/hub`: tabs, per-tab selection, row and graph actions, and the reading behind them."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import datetime, timezone
from pathlib import Path

import pytest

from zettcode.commands import hub_graph
from zettcode.commands.hub import (
    CHILDREN,
    DAEMONS,
    GRAPH,
    HISTORY,
    NEVER,
    SESSIONS,
    SUBDAEMONS,
    TABLE_TITLE_WIDTH,
    TABS,
    Daemon,
    HubCommand,
    HubData,
    HubPage,
    Peer,
)
from zettcode.commands.hub_graph import Link, Node
from zettcode.tui import EXPANDED, KeyEvent, MouseAction, MouseEvent, Rect, Theme, TuiApp
from zettcode.wire import BranchCache, SessionCache

#: The clock a page is read at in a test, so an age is a number and not whatever today is.
NOW = 1_800_000_000.0

#: The other end of a reading: a session nothing is known to have happened to.
EPOCH = datetime(2020, 1, 1, tzinfo=timezone.utc)


def at(seconds_ago: float) -> datetime:
    """Return the moment ``seconds_ago`` before :data:`NOW`, as a stored session's times are: UTC."""
    return datetime.fromtimestamp(NOW - seconds_ago, tz=timezone.utc)


def data(**changes: object) -> HubData:
    """A reading with one session and one daemon, read at :data:`NOW`."""
    base = HubData(
        peers=(Peer("main", "the parser", "working", "/work"),),
        daemons=(Daemon("d-1", "watcher", "idle", model="m", workspace="/work"),),
        now=NOW,
    )
    return dataclasses.replace(base, **changes)  # type: ignore[arg-type]


def page(**changes: object) -> HubPage:
    """A page over :func:`data`."""
    return HubPage(data(**changes), on_close=lambda: None)


def _key(name: str) -> object:
    """A key event with ``name``, as the page decodes one."""
    return KeyEvent(key=name)


def test_the_tabs_are_named_once_and_the_constants_agree_with_them():
    assert TABS == ("Graph", "Sessions", "Daemons", "Subdaemons", "History")
    assert (GRAPH, SESSIONS, DAEMONS, CHILDREN, HISTORY) == (0, 1, 2, 3, 4)
    assert CHILDREN == SUBDAEMONS
    assert page().tab == GRAPH


def test_the_sessions_tab_lists_only_the_sessions_that_are_running():
    opened = page()

    opened._show(SESSIONS)

    assert [item.label for item in opened.list.items] == ["main"]
    assert "offline" not in "".join(item.description for item in opened.list.items)


def test_tab_walks_the_five_and_keeps_a_mark_per_tab():
    opened = page(peers=(Peer("main", "t", "idle", "/w"), Peer("second", "t", "idle", "/w")))
    opened.capture_event(_key("tab"), None)
    opened.list.selected = 1

    opened.capture_event(_key("tab"), None)
    assert opened.tab == DAEMONS
    assert [item.label for item in opened.list.items] == ["watcher"]

    opened.capture_event(_key("tab"), None)
    assert opened.tab == CHILDREN and not opened.list.items
    opened.capture_event(_key("tab"), None)
    assert opened.tab == HISTORY and not opened.list.items, "nothing is only stored here"

    opened.capture_event(_key("tab"), None)
    assert opened.tab == GRAPH
    opened.capture_event(_key("tab"), None)
    assert opened.tab == SESSIONS and opened.list.selected == 1, "the sessions mark came back"


def test_shift_tab_walks_backwards():
    opened = page()

    opened.capture_event(_key("backtab"), None)

    assert opened.tab == len(TABS) - 1


def test_children_filters_by_exact_parent_and_keeps_daemon_actions():
    stopped: list[str] = []
    started: list[str] = []
    opened = HubPage(
        data(
            me_id="parent",
            daemons=(
                Daemon("live", "working child", "idle", workspace="/elsewhere", parent_session_id="parent"),
                Daemon("stopped", "stopped child", "dead", parent_session_id="parent"),
                Daemon("other", "another child", "idle", parent_session_id="parent-other"),
                Daemon("unlinked", "unlinked daemon", "idle", workspace="/work"),
            ),
        ),
        on_close=lambda: None,
        on_stop=stopped.append,
        on_start=started.append,
    )
    opened._show(CHILDREN)
    assert [row.value for row in opened.list.items] == ["live", "stopped"]
    assert "s stop" in opened.footer
    opened.capture_event(_key("s"), None)
    opened.list.selected = 1
    opened.capture_event(_key("enter"), None)
    assert stopped == ["live"] and started == ["stopped"]

    opened.set_data(dataclasses.replace(opened.data, me_id="parent-other"))
    assert [row.value for row in opened.list.items] == ["other"]
    opened.set_data(dataclasses.replace(opened.data, me_id=""))
    assert not opened.list.items


def test_stop_and_start_act_on_the_daemon_under_the_mark():
    stopped: list[str] = []
    started: list[str] = []
    opened = HubPage(
        data(daemons=(Daemon("d-1", "watcher", "idle", model="m", workspace="/work"),)),
        on_close=lambda: None,
        on_stop=stopped.append,
        on_start=started.append,
    )
    opened._show(DAEMONS)
    opened.capture_event(_key("s"), None)

    assert stopped == ["d-1"], "s stops the daemon under the mark"

    dead = HubPage(
        data(daemons=(Daemon("d-2", "old", "dead", workspace="/work"),)),
        on_close=lambda: None,
        on_start=started.append,
    )
    dead._show(DAEMONS)
    dead.capture_event(_key("enter"), None)

    assert started == ["d-2"], "enter starts an offline daemon"


def test_actions_are_refused_while_two_records_share_a_session_id():
    """The action callbacks take an ID, so a shared ID cannot say which record they mean: nothing is asked for."""
    session_id = "0195a2be-9ea0-7001-8000-abcdef000001"
    actions: list[str] = []
    opened = HubPage(
        data(
            daemons=(
                Daemon(session_id, "one", "dead", workspace="/work/one"),
                Daemon(session_id, "two", "dead", workspace="/work/two"),
            )
        ),
        on_close=lambda: None,
        on_stop=actions.append,
        on_restart=actions.append,
        on_start=actions.append,
        on_delete=actions.append,
    )
    opened._show(DAEMONS)
    opened.list.selected = 1
    assert opened._daemon().workspace == "/work/two"
    assert opened.set_data(opened.data)
    assert opened._daemon().workspace == "/work/two", "refresh keeps the exact source, not the first matching ID"

    for key in ("s", "t", "d", "d", "enter"):
        opened.capture_event(_key(key), None)
        assert actions == [], f"{key} must not guess which of two records it means"
        assert "another daemon record uses this session ID" in opened.data.note

    unique = HubPage(
        data(daemons=(Daemon(session_id, "one", "dead", workspace="/work/one"),)),
        on_close=lambda: None,
        on_delete=actions.append,
    )
    unique._show(DAEMONS)
    unique.capture_event(_key("d"), None)
    unique.capture_event(_key("d"), None)
    assert actions == [session_id], "a unique ID still deletes on the second d"


def test_a_session_row_has_no_action_only_a_daemon_can_be_started():
    started: list[str] = []
    opened = HubPage(data(), on_close=lambda: None, on_start=started.append, on_stop=started.append)
    opened._show(SESSIONS)

    for row in (0,):  # "main", running
        opened.list.selected = row
        opened.capture_event(_key("enter"), None)
        opened.capture_event(_key("s"), None)

    assert started == [], "neither Enter nor s does anything on the sessions tab"
    assert "enter" not in opened.footer, "and the footer does not offer it"


def test_a_reading_replaces_the_note_and_an_action_says_its_own_after_it():
    opened = page()
    opened.note("stopped d-1")

    opened.set_data(data())

    assert opened.subtitle is None, "a plain reading clears what an action said"

    opened.set_data(data(note="the broker cannot be read: offline"))
    assert opened.subtitle == "the broker cannot be read: offline"


def test_a_refresh_is_asked_for_and_a_note_is_shown():
    refreshed: list[bool] = []
    opened = HubPage(data(), on_close=lambda: None, on_refresh=lambda: refreshed.append(True))

    opened.capture_event(_key("r"), None)
    opened.note("stopped d-1")

    assert refreshed == [True]
    assert opened.subtitle == "stopped d-1"


def test_a_scheduled_action_is_kept_and_its_failure_reaches_the_page():
    """`r`, `s` and Enter schedule a task; a failure must say so on the page, not at the interpreter."""

    async def failing() -> None:
        raise RuntimeError("the daemon refused")

    async def scenario() -> HubPage:
        command = HubCommand()
        opened = page()
        command._page = opened
        command._start(failing(), opened)
        for _ in range(10):
            await asyncio.sleep(0)
        assert not command._actions, "a finished action is forgotten"
        return opened

    assert asyncio.run(scenario()).subtitle == "the daemon refused"


def test_a_cancelled_action_is_forgotten_without_complaint():
    async def forever() -> None:
        await asyncio.sleep(3600)

    async def scenario() -> HubPage:
        command = HubCommand()
        opened = page()
        command._page = opened
        command._start(forever(), opened)
        for _ in range(5):
            await asyncio.sleep(0)
        for task in list(command._actions):
            task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not command._actions
        return opened

    assert asyncio.run(scenario()).subtitle is None


# -- the rows ---------------------------------------------------------------------------------------


def test_a_daemon_row_says_its_state_once():
    opened = HubPage(
        data(daemons=(Daemon("a", "live", "working"), Daemon("b", "idle one", "idle"), Daemon("c", "gone", "dead"))),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)

    said = [item.description for item in opened.list.items]

    assert said[0].count("working") == 1 and said[1].count("idle") == 1
    assert said[2].count("offline") == 1 and "dead" not in said[2], "a stopped daemon is offline, said once"


def test_an_outsider_row_does_not_say_external_twice():
    opened = HubPage(data(peers=(Peer("bot", "ci", "idle", "/w", "external"),)), on_close=lambda: None)
    opened._show(SESSIONS)

    assert opened.list.items[0].description.count("external") == 1


# -- the graph tab ----------------------------------------------------------------------------------


def _graph_data() -> HubData:
    nodes = (
        Node("me", "main", "working", me=True),
        Node("a", "review", "idle"),
        Node("b", "docs", "idle"),
    )
    return data(nodes=nodes, links=(Link("me", "a", 55), Link("a", "b", 3)))


def crowd_nodes(count: int) -> tuple[tuple[Node, ...], tuple[Link, ...]]:
    """The reader's own session and ``count - 1`` others, all talking to it and some to each other."""
    nodes = (Node("me", "main", "working", me=True), *(Node(f"n{i}", f"node-{i}", "idle") for i in range(1, count)))
    links = tuple(Link("me", f"n{i}", i) for i in range(1, count)) + tuple(
        Link(f"n{i}", f"n{i + 1}", 2) for i in range(1, count - 1, 2)
    )
    return nodes, links


def _rendered(opened: HubPage, width: int, height: int) -> list[str]:
    from zettcode.tui import Canvas

    opened.layout(Rect(0, 0, width, height))
    canvas = Canvas(width, height)
    opened.render(canvas)
    return ["".join(cell.character or " " for cell in row) for row in canvas.cells]


def _columns(opened: HubPage) -> dict[str, tuple[int, int]]:
    """Where each visible column of the table under the mark starts, and how many cells it takes."""
    view = opened._column_view()
    x = opened.list.rect.x + opened.list.MARKER_WIDTH
    columns = {"NAME": (x, view.name)}
    x += view.name + opened.list.COLUMN_GAP
    for index in range(view.first, view.last):
        columns[view.table.titles[index + 1]] = (x, view.widths[index])
        x += view.widths[index] + opened.list.COLUMN_GAP
    return columns


def _cell_at(opened: HubPage, title: str) -> int:
    """The cell a column's data starts at: cells are padded to their column and left-aligned."""
    return _columns(opened)[title][0]


def _title_at(opened: HubPage, title: str) -> int:
    """The cell a title starts at: right-aligned for figures/ages, left-aligned for text."""
    from zettcode.commands.hub import _RIGHT_COLUMNS
    from zettcode.tui.render import display_width

    left, width = _columns(opened)[title]
    return left + max(0, width - display_width(title)) if title in _RIGHT_COLUMNS else left


@pytest.mark.parametrize("tab", [SESSIONS, DAEMONS, CHILDREN, HISTORY])
def test_hub_table_wheel_and_click_only_move_the_mark(tab):
    daemons = tuple(Daemon(f"d-{i}", f"daemon-{i}", "dead", parent_session_id="me") for i in range(12))
    peers = tuple(Peer(f"p-{i}", f"peer-{i}", "idle", "/work") for i in range(12))
    acted = []
    opened = HubPage(
        data(peers=peers, daemons=daemons, stored=daemons, me_id="me"),
        on_close=lambda: None,
        on_start=acted.append,
    )
    opened._show(tab)
    app = TuiApp(opened, width=80, height=10)
    app.mount()
    try:
        _rendered(opened, 80, 10)
        assert app.dispatch(MouseEvent(x=4, y=6, action=MouseAction.DOWN))
        assert opened.list.selected == 1
        for _ in range(6):
            assert app.dispatch(MouseEvent(x=4, y=6, action=MouseAction.SCROLL_DOWN))
        _rendered(opened, 80, 10)
        assert opened.list.selected == 7 and opened.list.top > 0
        assert app.dispatch(MouseEvent(x=4, y=6, action=MouseAction.SCROLL_UP))
        assert opened.list.selected == 6 and not acted
    finally:
        opened.unmount()


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
@pytest.mark.parametrize(
    "harness, name, args, title, raw_key",
    [
        ("agy", "read_file", {"Path": "app.py", "StartLine": 1, "EndLine": 2}, "Read app.py · lines 1–2", '"Path"'),
        ("claude-code", "Bash", {"command": "pwd", "description": "Show cwd"}, "Bash Show cwd", '"description"'),
        ("codex", "commandExecution", {"command": "pwd", "cwd": "/other"}, "Bash pwd · /other", '"cwd"'),
    ],
)
async def test_external_history_reads_older_events_and_does_not_run_daemon_actions(
    tmp_path, tab, harness, name, args, title, raw_key
):
    from zettcode.app.ui.widgets.history_view import HistoryView
    from zettcode.harness import ToolCall, ToolOutcome
    from zettcode.sdk.external_history import ExternalHistory, HistoryEvent, HistoryPage
    from zettcode.sdk.history import HistorySource

    journal = ExternalHistory(tmp_path / "external.jsonl")
    journal.initialize("external", harness, None)
    journal.append_tool(2, ToolCall("c", name, args))
    journal.append_tool(2, ToolOutcome("c", "denied", error=True))
    journal.append_tool(2, ToolCall("other", "send", {}))
    journal.append(2, "end", interrupted=True)

    async def read(source, before):
        assert source == HistorySource("external", "/other", harness)
        if before is None:
            saved = journal.page(session_id=source.session_id, harness=source.harness)
            return HistoryPage(saved.events, older=6)
        assert before == 6
        return HistoryPage((HistoryEvent(1, "tool", {"name": "legacy"}),), older=None)

    chosen = Daemon("external", "reviewer", "dead", workspace="/other", parent_session_id="me", harness=harness)
    acted: list[str] = []
    opened = HubPage(
        data(daemons=(chosen,), me_id="me"),
        on_close=lambda: acted.append("close"),
        on_start=acted.append,
        on_delete=acted.append,
        history_workspace="/current",
        read_history=read,
        create_history_viewer=HistoryView,
    )
    opened._show(tab)
    app = TuiApp(opened, width=88, height=24)
    app.mount()
    try:
        assert app.dispatch(KeyEvent(key="h"))
        view = opened._external_history
        assert view is not None and view.task is not None
        await view.task
        rows = _rendered(opened, 88, 24)
        screen = "\n".join(rows)
        for text in ("External history · reviewer", title, "Result not confirmed", "Interrupted"):
            assert text in screen
        assert raw_key not in screen
        tool = view.transcript.entries[0]
        assert tool.status == "failed" and "denied" in tool.text and not tool.expanded
        y = next(index for index, row in enumerate(rows) if title in row)
        assert app.dispatch(MouseEvent(x=4, y=y, action=MouseAction.DOWN))
        assert app.dispatch(MouseEvent(x=4, y=y, button=3, action=MouseAction.UP))
        assert tool.expanded
        assert raw_key in "\n".join(_rendered(opened, 88, 24))
        for key in ("enter", "d", "d", "tab"):
            assert app.dispatch(KeyEvent(key=key))
        assert app.dispatch(MouseEvent(x=4, y=4, action=MouseAction.SCROLL_UP))
        assert view.task is not None
        await view.task
        rows = _rendered(opened, 88, 24)
        assert "legacy (older record; no details)" in "\n".join(rows)
        assert any(title in row and EXPANDED in row for row in rows)
        assert view.view.top == 0
        assert view.view.badge_rect() is None
        assert app.dispatch(KeyEvent(key="escape"))
        assert app.focused_widget() is opened.list
        assert opened._external_history is None and opened.tab == tab and opened.list.selected == 0
        assert not acted
    finally:
        opened.unmount()


@pytest.mark.parametrize("tab,status", [(DAEMONS, "working"), (CHILDREN, "dead"), (HISTORY, "offline")])
async def test_native_history_uses_the_saved_workspace_without_resuming(tab, status):
    from zettcode.app.ui.widgets.history_view import HistoryView
    from zettcode.sdk.history import HistorySource, NativeHistory
    from zettcode.sdk.types import Message, Relay, ToolCallInfo

    async def read(source, before):
        assert source == HistorySource("native", "/other") and before is None
        return NativeHistory(
            (
                Message("user", "check the tests", relay=Relay("sender-id", "reviewer")),
                Message("assistant", "checking", tool_calls=(ToolCallInfo("call", "read", {"path": "tests.py"}),)),
                Message("tool", "missing file", tool_name="read", tool_call_id="call", ok=False),
                Message("assistant", "", tool_calls=(ToolCallInfo("pending", "list", {}),)),
            )
        )

    row = Daemon("native", "builder", status, workspace="/other", parent_session_id="me")
    started = []
    opened = HubPage(
        data(daemons=() if tab == HISTORY else (row,), stored=(row,) if tab == HISTORY else (), me_id="me"),
        on_close=lambda: None,
        on_start=started.append,
        read_history=read,
        create_history_viewer=HistoryView,
    )
    opened._show(tab)
    assert opened.capture_event(_key("h"), None)
    view = opened._external_history
    assert view is not None and view.task is not None
    await view.task
    screen = "\n".join(_rendered(opened, 90, 24))
    for text in (
        "ZettCode history · builder",
        "reviewer",
        "check the tests",
        "tests.py",
        "missing file",
    ):
        assert text in screen
    assert view.transcript.entries[-2].status == "failed"
    assert "Result not recorded in this snapshot" in screen
    assert "session interrupted" not in screen
    assert opened.capture_event(_key("enter"), None)
    assert opened.capture_event(_key("escape"), None)
    assert opened.tab == tab and opened._external_history is None and not started


@pytest.mark.parametrize("harness", ["zettcode", "claude-code"])
async def test_history_reuses_live_transcript_jump_and_copy(harness):
    from zettcode.app.ui.widgets.history_view import HistoryView
    from zettcode.sdk.external_history import ASSISTANT, USER, HistoryEvent, HistoryPage
    from zettcode.sdk.history import NativeHistory
    from zettcode.sdk.types import Message
    from zettcode.tui.testing import Harness

    turns = ("first prompt", "second prompt", "third prompt")
    answer = "wrapped answer " * 36

    async def read(source, before):
        assert before is None
        if harness == "zettcode":
            return NativeHistory(
                tuple(msg for text in turns for msg in (Message("user", text), Message("assistant", answer)))
            )
        return HistoryPage(
            tuple(
                event
                for i, text in enumerate(turns)
                for event in (HistoryEvent(i, USER, {"text": text}), HistoryEvent(i, ASSISTANT, {"text": answer}))
            ),
            older=None,
        )

    chosen = Daemon("saved", "reader", "offline", workspace="/work", harness=harness)
    actions: list[str] = []
    opened = HubPage(
        data(stored=(chosen,)),
        on_close=lambda: actions.append("close"),
        on_start=actions.append,
        read_history=read,
        create_history_viewer=HistoryView,
    )
    opened._show(HISTORY)
    copies: list[str] = []
    app = TuiApp(opened, width=48, height=12, on_copy=copies.append)
    app.commands.add("live_interrupt", lambda *_: actions.append("interrupt") or True)
    app.keymap.bind("ctrl_c", "live_interrupt", priority="capture")
    drive = Harness(app=app)
    try:
        assert drive.press("h")
        history = opened._external_history
        assert history is not None and history.task is not None
        await history.task
        drive.text()
        assert history.view.follow_tail
        starts = history.view.transcript_source.user_starts(history.view.line_width)
        for key, index in (("alt_up", 2), ("ctrl_up", 1), ("ctrl_up", 0), ("alt_down", 1), ("ctrl_down", 2)):
            assert drive.press(key)
            assert history.view.top == starts[index]
            assert turns[index] in drive.text().splitlines()[history.view.rect.y + 2]

        y = history.view.rect.y + 2
        row = drive.text().splitlines()[y]
        x = row.index(turns[2])
        drive.mouse_down(x, y)
        drive.mouse_move(x + len(turns[2]), y)
        drive.mouse_up(x + len(turns[2]), y)
        assert copies == [turns[2]]
        assert drive.press("ctrl_c")
        assert copies == [turns[2], turns[2]] and not history.view.has_selection()
        assert drive.press("ctrl_c") and not actions
        assert drive.press("alt_down")
        assert history.view.follow_tail
        assert drive.press("escape")
        assert opened._external_history is None and app.focused_widget() is opened.list and not actions
    finally:
        app.close()


def _centres(opened: HubPage) -> dict[str, tuple[float, float]]:
    return {key: (left + w / 2, top + 1.5) for key, (left, top, w) in opened._picture.boxes.items()}


def test_an_arrow_goes_to_the_nearest_node_that_way_and_the_first_one_selects_the_readers_own():
    nodes, links = crowd_nodes(9)
    opened = HubPage(data(nodes=nodes, links=links), on_close=lambda: None)
    _rendered(opened, 160, 40)
    centres = _centres(opened)
    assert len(centres) == 9

    opened.capture_event(_key("up"), None)
    assert opened.selected == "me", "nothing was selected, so the first vertical arrow selects the reader's own"

    moved = 0
    for arrow, ahead in (
        ("right", lambda here, there: there[0] > here[0]),
        ("left", lambda here, there: there[0] < here[0]),
        ("down", lambda here, there: there[1] > here[1]),
        ("up", lambda here, there: there[1] < here[1]),
    ):
        for start in centres:
            opened.selected = start
            opened.capture_event(_key(arrow), None)
            if opened.selected != start:
                moved += 1
                assert ahead(centres[start], centres[opened.selected]), f"{arrow} from {start} went the wrong way"
    assert moved >= 12, "most nodes have a neighbour in most directions"


def test_an_arrow_with_nothing_that_way_stays_put():
    nodes, links = crowd_nodes(5)
    opened = HubPage(data(nodes=nodes, links=links), on_close=lambda: None)
    _rendered(opened, 160, 40)
    centres = _centres(opened)
    leftmost = min(centres, key=lambda key: centres[key][0])
    opened.selected = leftmost

    opened.capture_event(_key("left"), None)

    assert opened.selected == leftmost


def test_sideways_arrows_switch_tabs_unless_a_graph_node_is_selected():
    opened = HubPage(_graph_data(), on_close=lambda: None)
    _rendered(opened, 110, 32)

    assert opened.capture_event(_key("right"), None)
    assert opened.tab == SESSIONS
    assert opened.capture_event(_key("right"), None)
    assert opened.tab == DAEMONS
    assert opened.capture_event(_key("left"), None)
    assert opened.tab == SESSIONS
    assert opened.capture_event(_key("left"), None)
    assert opened.tab == GRAPH

    assert opened.capture_event(_key("up"), None)
    assert opened.selected is not None
    assert opened.capture_event(_key("right"), None)
    assert opened.tab == GRAPH
    assert opened.capture_event(_key("tab"), None)
    assert opened.tab == SESSIONS
    assert opened.capture_event(_key("backtab"), None)
    assert opened.tab == GRAPH


def test_escape_deselects_a_node_and_only_then_closes():
    closed: list[bool] = []
    opened = HubPage(_graph_data(), on_close=lambda: closed.append(True))
    _rendered(opened, 110, 32)
    opened.capture_event(_key("down"), None)
    assert opened.selected is not None and "esc deselect" in opened.footer

    opened.capture_event(_key("escape"), None)
    assert opened.selected is None and closed == [] and "esc close" in opened.footer

    opened.capture_event(_key("escape"), None)
    assert closed == [True]


def test_selection_is_dropped_when_a_new_reading_no_longer_draws_the_node():
    opened = HubPage(_graph_data(), on_close=lambda: None)
    _rendered(opened, 110, 32)
    opened.selected = "b"

    opened.set_data(data(nodes=(Node("me", "main", "idle", me=True),), links=()))
    _rendered(opened, 110, 32)

    assert opened.selected is None
    assert "deselect" not in " ".join(_rendered(opened, 110, 32)[-2:]), "the footer stops offering Esc to deselect"
    assert "esc deselect" not in opened.footer


def test_the_footer_stops_offering_deselect_when_a_new_size_drops_the_selected_node():
    many = tuple(Node(f"n{i}", f"node-{i}", "idle", me=i == 0) for i in range(20))
    links = tuple(Link("n0", f"n{i}", 100 - i) for i in range(1, 20))
    opened = HubPage(data(nodes=many, links=links), on_close=lambda: None)
    _rendered(opened, 140, 40)
    big = {node.key for node in opened._picture.nodes}
    _rendered(opened, 76, 17)
    small = {node.key for node in opened._picture.nodes}
    assert small < big, "the smaller page draws fewer nodes"
    _rendered(opened, 140, 40)
    opened.selected = sorted(big - small)[0]
    opened.footer = opened._footer()
    assert "esc deselect" in opened.footer

    _rendered(opened, 76, 17)

    assert opened.selected is None
    assert "esc deselect" not in opened.footer, "Escape would close the page, so the footer must not say otherwise"


def test_the_graph_tab_draws_the_summary_the_legend_and_a_picture():
    opened = HubPage(_graph_data(), on_close=lambda: None)

    rows = _rendered(opened, 110, 32)
    text = "\n".join(rows)

    assert "Hub" in rows[1] and "Graph" in rows[1]
    assert "3 nodes" in rows[2] and "58 messages" in rows[2]
    assert "main (you)" in text and "review" in text and "docs" in text
    assert "n = messages" in rows[-2] and "offline" in rows[-2] and "stopped" not in rows[-2]
    assert "↑↓ select node" in rows[-1] and "Tab/←→ tabs" in rows[-1]


def test_selecting_a_node_says_what_it_is_part_of():
    opened = HubPage(_graph_data(), on_close=lambda: None)
    _rendered(opened, 110, 32)
    opened.selected = "a"

    row = _rendered(opened, 110, 32)[2]

    assert "review" in row and "2 lines" in row and "58 messages" in row


@pytest.mark.parametrize(
    "size", [(110, 32), (80, 24), (60, 20), (60, 12), (60, 9), (60, 8), (60, 5), (60, 4), (30, 8), (24, 4), (10, 3)]
)
def test_the_page_renders_at_any_size_and_keeps_its_tab_line_and_footer(size):
    width, height = size
    opened = HubPage(_graph_data(), on_close=lambda: None)
    opened.note("started abcdef12")

    rows = _rendered(opened, width, height)

    if height >= 5:
        assert "Graph" in rows[1] or width < 20, "nothing is written over the tab line"
        assert ("select" in rows[-1] or "Tab" in rows[-1]) or width < 20
        if width >= 60:
            assert all(name in rows[1] for name in ("Hub", *TABS))
    if height >= 6 and width >= 40:
        assert rows[2].lstrip().startswith("3 nodes"), "nor over the summary"
    if height >= 17 and width >= 44:
        assert "n = messages" in rows[-2], "the legend is its own row, never over the tab line"
    if height < 17 or width < 44:
        assert "n = messages" not in "\n".join(rows), "no legend where no picture is drawn to explain"
    for row in rows[:3]:
        assert "too small" not in row, "the note about the size has a row of its own, below the chrome"


def test_a_page_too_small_for_the_picture_says_so_instead_of_drawing_boxes_over_each_other():
    rows = _rendered(HubPage(_graph_data(), on_close=lambda: None), 30, 12)

    assert "too small for the graph" in "\n".join(rows)
    assert "╭" not in "\n".join(rows)


def test_a_window_too_small_for_the_picture_forgets_the_selection_so_no_arrow_moves_an_unseen_node():
    opened = HubPage(_graph_data(), on_close=lambda: None)
    _rendered(opened, 110, 32)
    opened.capture_event(_key("up"), None)
    assert opened.selected == "me"

    rows = _rendered(opened, 30, 12)

    assert opened.selected is None and not opened._picture.nodes
    assert "·" not in rows[2] or "main" not in rows[2], "the summary does not describe a selected node"
    opened.capture_event(_key("right"), None)
    assert opened.selected is None, "an arrow has nothing to move"
    assert "esc deselect" not in opened.footer and "esc close" in opened.footer, "the footer says what Esc does now"


def test_a_second_open_of_the_same_graph_reuses_the_laid_out_picture(monkeypatch):
    from zettcode.commands import hub_graph

    hub_graph.clear_layout_cache()
    calls: list[int] = []
    original = hub_graph._layout

    def counted(*args: object) -> object:
        calls.append(1)
        return original(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(hub_graph, "_layout", counted)
    try:
        first = _rendered(HubPage(_graph_data(), on_close=lambda: None), 110, 32)
        second = _rendered(HubPage(_graph_data(), on_close=lambda: None), 110, 32)
        assert second == first
        assert len(calls) == 1, "the second page reused the picture for the same nodes, links and size"
    finally:
        hub_graph.clear_layout_cache()


def test_a_running_loop_draws_the_first_frame_before_laying_the_graph_out(monkeypatch):
    from zettcode.commands import hub_graph

    reference = _rendered(HubPage(_graph_data(), on_close=lambda: None), 110, 32)
    hub_graph.clear_layout_cache()
    calls: list[int] = []
    original = hub_graph._layout

    def counted(*args: object) -> object:
        calls.append(1)
        return original(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(hub_graph, "_layout", counted)

    async def scenario() -> list[str]:
        opened = HubPage(_graph_data(), on_close=lambda: None)
        app = TuiApp(opened, width=110, height=32)
        app.mount()
        try:
            first = _rendered(opened, 110, 32)
            assert any("laying out the graph" in row for row in first)
            assert calls == [], "the first frame did not wait for the A* routing"
            task = opened._layout_task
            assert task is not None
            await task
            await asyncio.sleep(0)
            return _rendered(opened, 110, 32)
        finally:
            app.close()

    try:
        settled = asyncio.run(scenario())
    finally:
        hub_graph.clear_layout_cache()
    assert settled == reference, "the picture drawn after the worker finished is the same one"
    assert calls == [1], "the routing ran once, off the first frame"


def test_a_worker_layout_for_an_old_size_does_not_replace_the_newer_cached_picture(monkeypatch):
    import threading

    from zettcode.commands import hub as hub_module
    from zettcode.commands import hub_graph

    hub_graph.clear_layout_cache()
    full = _graph_data()
    nodes, links = full.nodes, full.links
    width, height = 110, 32
    wide = min(width - 4, hub_module.MAX_ROUTED_WIDTH)
    available = height - hub_module.TOP_ROWS - hub_module.BOTTOM_ROWS
    reserved = 2 if (height >= 14 and available - 2 >= hub_module.MIN_GRAPH_HEIGHT) else 0
    high = min(available - reserved, hub_module.MAX_ROUTED_HEIGHT)
    narrow = min(width - 10 - 4, hub_module.MAX_ROUTED_WIDTH)
    cached = hub_graph.layout(nodes, links, narrow, high)
    started, release = threading.Event(), threading.Event()
    original = hub_graph._layout

    def blocked(*args: object) -> object:
        if args[2] == wide:
            started.set()
            release.wait(10)
        return original(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(hub_graph, "_layout", blocked)

    async def scenario() -> None:
        opened = HubPage(full, on_close=lambda: None)
        app = TuiApp(opened, width=width, height=height)
        app.mount()
        try:
            first = _rendered(opened, width, height)
            assert any("laying out the graph" in row for row in first)
            assert await asyncio.to_thread(started.wait, 5), "the first layout started"
            task = opened._layout_task
            assert task is not None
            _rendered(opened, width - 10, height)
            assert opened._picture_key == (nodes, links, narrow, high) and opened._picture is cached
            release.set()
            await task
            await asyncio.sleep(0)
            assert opened._picture_key == (nodes, links, narrow, high), (
                "the worker for the old size was dropped instead of replacing the newer picture"
            )
        finally:
            release.set()
            app.close()

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        hub_graph.clear_layout_cache()


def test_the_empty_picture_says_whether_there_was_nothing_or_the_read_failed():
    assert "no session has talked" in "\n".join(_rendered(HubPage(HubData(), on_close=lambda: None), 80, 24))
    failed = HubData(graph_ok=False)
    assert "cannot be read" in "\n".join(_rendered(HubPage(failed, on_close=lambda: None), 80, 24))


def test_a_note_does_not_hide_the_summary_on_the_graph_tab():
    opened = HubPage(_graph_data(), on_close=lambda: None)
    opened.note("started abcdef12")

    rows = _rendered(opened, 110, 32)

    assert "3 nodes" in rows[2] and "started abcdef12" in rows[3]


# -- the reading ------------------------------------------------------------------------------------


class _Info:
    def __init__(self, name: str, updated_at: datetime) -> None:
        self.id = name
        self.title = "" if name.startswith("old") else name
        self.created_at = updated_at
        self.updated_at = updated_at


class _FakeSessions:
    """The store as the page reads it: a few records, the reader's own among them."""

    def __init__(self, ids: list[str], moments: dict[str, datetime] | None = None) -> None:
        self._ids = ids
        self._moments = moments or {}

    async def list(self, *, limit: int | None = None, repair: bool = True) -> list[object]:
        return [_Info(name, self._moments.get(name, at(365 * 86_400))) for name in self._ids][:limit]


class _FakeClient:
    """The slice of the SDK the reading uses."""

    def __init__(
        self,
        workspace: Path,
        graph: dict[str, object] | Exception | None = None,
        moments: dict[str, datetime] | None = None,
    ) -> None:
        self.session = type("Session", (), {"id": "self-1"})()
        self.sessions = _FakeSessions(["self-1", "p-1", "old-9", "run-1"], moments)
        self.workspace = workspace
        #: The stretch of messages each reading asked the broker for, oldest request first: one call per widening.
        self.asked: list[int] = []
        #: Whether each graph call was the brief routing-only form.
        self.briefs: list[bool] = []
        # The broker's roster agrees with the client's cached peers unless one has just disconnected.
        self._graph = (
            graph
            if graph is not None
            else {"sessions": [{"session_id": "p-1", "handle": "p-1", "status": "idle"}], "edges": []}
        )

    def peers(self) -> list[object]:
        return [
            type(
                "Peer",
                (),
                {
                    "handle": "p-1",
                    "title": "the parser",
                    "status": "idle",
                    "workspace": "/work",
                    "kind": "session",
                    "session_id": "p-1",
                },
            )()
        ]

    async def traffic_graph(self, window: int = 0, *, brief: bool = False) -> dict[str, object]:
        self.asked.append(window)
        self.briefs.append(brief)
        if isinstance(self._graph, Exception):
            raise self._graph
        return self._graph


def _daemon_info(
    session_id: str,
    status: str,
    workspace: str,
    name: str = "",
    *,
    started: float = NOW - 3600,
    wrote: float = 0.0,
    parent_session_id: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    output_rate: float | None = None,
    requests: int | None = None,
) -> object:
    """A record as `list_daemons` returns it: every field of `DaemonInfo` the page reads.

    ``started`` is when it started and ``wrote`` when its state file was last written; a record that never wrote one
    says ``0.0``, as the SDK does.
    """
    return type(
        "Info",
        (),
        {
            "session_id": session_id,
            "status": status,
            "workspace": workspace,
            "name": name,
            "title": "",
            "model": "m",
            "effort": None,
            "permission": "safe",
            "system_prompt": None,
            "started_at": started,
            "updated_at": wrote,
            "parent_session_id": parent_session_id,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "output_rate": output_rate,
            "requests": requests,
        },
    )()


@pytest.fixture
def daemons_on_disk(monkeypatch, tmp_path):
    """The machine's daemon records: one running here, one dead here, one dead in another project."""
    from zettcode.sdk import daemons

    here = str(tmp_path)
    records = [
        _daemon_info("run-1", "idle", here, "runner"),
        _daemon_info("dead-1", "dead", here, "worker"),
        _daemon_info("dead-9", "dead", "/some/other/project", "elsewhere"),
    ]
    monkeypatch.setattr(daemons, "list_daemons", lambda: records)
    return records


def _read(client: _FakeClient) -> HubData:
    return asyncio.run(HubCommand()._read(client))


def test_children_reads_parent_links_from_the_daemon_listing(tmp_path, daemons_on_disk):
    daemons_on_disk.append(_daemon_info("child-1", "dead", str(tmp_path), parent_session_id="self-1"))
    opened = HubPage(_read(_FakeClient(tmp_path)), on_close=lambda: None)
    opened._show(CHILDREN)

    assert [row.value for row in opened.list.items] == ["child-1"]


def test_read_maps_daemon_usage_onto_the_hub_row(tmp_path, monkeypatch):
    from zettcode.sdk import daemons
    from zettcode.tui.testing import Harness

    record = _daemon_info(
        "run-1",
        "idle",
        str(tmp_path),
        "runner",
        input_tokens=12_300,
        output_tokens=4_500,
        output_rate=62.0,
        requests=7,
    )
    monkeypatch.setattr(daemons, "list_daemons", lambda: [record])

    reading = _read(_FakeClient(tmp_path))

    daemon = reading.daemons[0]
    assert (daemon.input_tokens, daemon.output_tokens) == (12_300, 4_500)
    assert (daemon.output_rate, daemon.requests) == (62.0, 7)
    opened = HubPage(reading, on_close=lambda: None)
    opened._show(DAEMONS)
    drive = Harness(opened, width=80, height=50)
    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Tokens", "12.3k", "in", "\u00b7", "4.5k", "out"] in rows
    assert ["Speed", "62", "tok/s"] in rows
    assert ["Model", "calls", "7"] in rows


def test_hub_labels_claude_in_the_roster_and_daemon_records(tmp_path, daemons_on_disk):
    from zettcode.commands import hub

    graph = {
        "sessions": [
            {"session_id": "c-1", "handle": "review", "kind": "external", "harness": "claude-code"},
            {"session_id": "p-1", "handle": "parser", "kind": "zettcode"},
            {"session_id": "e-1", "handle": "bot", "kind": "external"},
        ],
        "edges": [],
    }
    info = _daemon_info("c-1", "dead", str(tmp_path), "review")
    info.harness = "claude-code"
    daemons_on_disk.append(info)
    reading = _read(_FakeClient(tmp_path, graph))
    sessions = hub._session_table(reading)
    assert "HARNESS" in sessions.titles
    found = {row.value: row.description for row in sessions.items}
    assert "Claude Code" in found["c-1"] and "external" in found["c-1"]
    assert "ZettCode" in found["p-1"]
    assert "External" in found["e-1"] and "ZettCode" not in found["e-1"]
    assert "HARNESS" in hub._session_table(_read(_FakeClient(tmp_path))).titles
    daemons = hub._daemon_table(reading)
    assert "HARNESS" in daemons.titles
    assert "Claude Code" in next(row.description for row in daemons.items if row.value == "c-1")


def test_hub_refresh_reads_the_daemon_title_and_the_roster_title_again(tmp_path, daemons_on_disk):
    peer = {"session_id": "run-1", "handle": "old", "title": "Old title", "status": "working"}
    client = _FakeClient(tmp_path, {"sessions": [peer], "edges": []})
    daemons_on_disk[0].title = "Old title"
    before = _read(client)
    assert before.daemons[0].title == before.peers[0].title == "Old title"

    daemons_on_disk[0].title = "New title"
    peer.update(title="New title", handle="new-title")
    after = _read(client)
    assert after.daemons[0].title == after.peers[0].title == "New title"
    assert after.peers[0].handle == "new-title"


def test_the_sessions_tab_is_the_roster_and_no_stored_session_is_added_to_it(tmp_path, daemons_on_disk):
    """The store has a session the roster does not (`old-9`); it is not listed, the reader has /resume for those."""
    reading = _read(_FakeClient(tmp_path))

    assert [peer.session_id for peer in reading.peers] == ["p-1"]
    assert not hasattr(reading, "offline")


def test_the_graph_is_read_without_the_message_bodies(tmp_path, daemons_on_disk):
    client = _FakeClient(tmp_path)

    reading = _read(client)

    assert client.briefs and all(client.briefs), "the Hub routes who talked to whom and never draws the message text"
    assert reading.graph_ok


def test_the_daemons_tab_lists_every_record_and_the_history_tab_the_stored_sessions_nothing_runs(
    tmp_path, daemons_on_disk
):
    """Offline: stored in this workspace, and nothing runs it. The reader's own session, a registered peer and the
    session of a daemon record (`run-1`, `dead-1`, whatever its status) are each accounted for already. A Daemons row
    is a record and nothing else; a stored session is only ever History's."""
    reading = _read(_FakeClient(tmp_path))

    by_id = {daemon.session_id: daemon.status for daemon in reading.daemons}

    assert by_id == {"run-1": "idle", "dead-1": "dead", "dead-9": "dead"}, "the Daemons tab is the records, only"
    stored = {daemon.session_id: daemon.status for daemon in reading.stored}
    assert stored == {"old-9": "offline"}, "the stored session nothing runs is the History tab's"
    assert [daemon.workspace for daemon in reading.stored] == [str(tmp_path.resolve())]


def test_a_peer_that_has_just_left_the_roster_is_offline_even_while_the_client_still_remembers_it(
    tmp_path, daemons_on_disk
):
    """The cached peers lag the broker by a moment; the live graph says who is in the roster, and every tab takes it."""
    client = _FakeClient(tmp_path, {"sessions": [], "edges": []})  # the graph no longer has `p-1`; `peers()` does

    reading = _read(client)

    assert [peer.session_id for peer in reading.peers] == [], "the Sessions tab does not call it idle"
    assert "p-1" in {daemon.session_id for daemon in reading.stored}, "while History says offline"


def test_the_cached_peers_stand_in_for_the_roster_only_when_the_graph_could_not_be_read(tmp_path, daemons_on_disk):
    reading = _read(_FakeClient(tmp_path, RuntimeError("no broker")))

    assert [peer.session_id for peer in reading.peers] == ["p-1"], "the Sessions tab shows what the client remembers"
    assert "p-1" not in {daemon.session_id for daemon in reading.daemons}, "the best word there is says it runs"
    assert "old-9" in {daemon.session_id for daemon in reading.stored}


def test_enter_and_s_act_on_the_row_under_the_mark_by_its_id_not_by_its_position_in_a_filtered_table():
    """H31: the third daemon is the first row once the table is filtered to it, and it is the third that is acted on.
    With one daemon left in the table a position would have passed, so there are three."""
    acted: list[str] = []
    opened = HubPage(
        data(
            daemons=(
                Daemon("id-one", "alpha", "idle"),
                Daemon("id-two", "bravo", "idle"),
                Daemon("id-three", "charlie", "dead", workspace="/w"),
            )
        ),
        on_close=lambda: None,
        on_stop=lambda session_id: acted.append(f"stop {session_id}"),
        on_start=lambda session_id: acted.append(f"start {session_id}"),
    )
    opened._show(DAEMONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "charlie")
    opened.capture_event(_key("enter"), None)  # hold the filter
    assert _labels(opened) == ["charlie"] and opened.list.selected == 0

    opened.capture_event(_key("enter"), None)
    opened.capture_event(_text("s"), None)

    assert acted == ["start id-three", "stop id-three"], "the third daemon, not the first one of the whole table"

    opened.capture_event(_key("escape"), None)  # the filter is cleared and the mark is on the first row of the three
    opened.capture_event(_key("enter"), None)
    assert acted == ["start id-three", "stop id-three"], "alpha is running, so Enter starts nothing"
    assert opened.subtitle == "alpha is running; enter starts an offline one"


def test_an_offline_session_is_started_end_to_end_from_the_reading_through_enter_to_the_spawn(
    monkeypatch, tmp_path, daemons_on_disk
):
    """H30: `_read` makes the offline row, `Enter` starts it, and `spawn_daemon` is called for its session in the
    reader's workspace, on the first model. Each half has its own test; this is the seam between them."""
    calls: list[tuple[object, dict[str, object]]] = []
    client = _FakeClient(tmp_path)

    async def scenario() -> HubPage:
        from zettcode.sdk import daemons

        async def spawn(workspace, **kwargs):
            calls.append((workspace, kwargs))
            return type("Info", (), {"session_id": "abcdef123456"})()

        monkeypatch.setattr(daemons, "spawn_daemon", spawn)
        command = HubCommand()
        reading = await command._read(client)
        opened = HubPage(reading, on_close=lambda: None)
        opened.on_start = lambda session_id: command._start(
            command._resume(opened, client, session_id, from_history=opened.tab == HISTORY), opened
        )
        opened._show(HISTORY)
        row = next(i for i, item in enumerate(opened.list.items) if item.value == "old-9")
        opened.list.selected = row

        opened.capture_event(_key("enter"), None)
        # the start asks the SDK on a thread whether another process holds the session, so yielding a fixed number of
        # times is not enough: wait for the page to say what happened
        for _ in range(500):
            await asyncio.sleep(0.01)
            if opened.subtitle != "starting\u2026" and calls:
                break
        return opened

    opened = asyncio.run(scenario())

    assert calls == [(str(tmp_path), {"model": None, "resume": "old-9", "harness": "zettcode"})], calls
    assert opened.subtitle is not None and opened.subtitle.startswith("started abcdef12")


def test_a_table_cut_at_the_limit_says_so_and_the_saying_is_not_a_row_anything_acts_on(tmp_path, daemons_on_disk):
    from zettcode.commands import hub

    many = [f"stored-{n:03d}" for n in range(hub.OFFLINE_LIMIT + 5)]
    client = _FakeClient(tmp_path)
    client.sessions = _FakeSessions(many)

    reading = _read(client)

    assert not [daemon for daemon in reading.daemons if daemon.status == "offline" and daemon.session_id in many]
    assert reading.offline_cut and len(reading.stored) == hub.OFFLINE_LIMIT, "one more was asked for, and not shown"

    started: list[str] = []
    opened = HubPage(reading, on_close=lambda: None, on_start=started.append)
    opened._show(HISTORY)
    last = opened.list.items[-1]
    assert last.disabled and str(hub.OFFLINE_LIMIT) in last.description
    opened.list.selected = len(opened.list.items) - 1
    opened.capture_event(_key("enter"), None)
    assert started == [] and "no daemon under the mark" in (opened.subtitle or "")

    whole = _read(_FakeClient(tmp_path))
    assert not whole.offline_cut, "nothing is said when nothing was left out"
    limited = dataclasses.replace(reading, offline_legacy_limited=True)
    nearly_full_page = HubPage(limited, on_close=lambda: None)
    nearly_full_page._show(HISTORY)
    assert "legacy history lookup limit reached" in _rendered(nearly_full_page, 100, 10)[2]


def test_a_stored_session_that_a_daemon_record_has_is_listed_once_not_as_offline_too(tmp_path, daemons_on_disk):
    client = _FakeClient(tmp_path)
    client.sessions = _FakeSessions(["dead-1", "run-1", "p-1", "self-1"])  # every one has a row already

    reading = _read(client)

    assert [daemon.session_id for daemon in reading.daemons] == ["run-1", "dead-1", "dead-9"]
    assert all(daemon.status != "offline" for daemon in reading.daemons)


def test_a_session_in_the_brokers_roster_is_not_offline_even_when_the_cached_peers_miss_it(tmp_path, daemons_on_disk):
    graph = {"sessions": [{"session_id": "old-9", "handle": "old", "status": "idle"}], "edges": []}

    reading = _read(_FakeClient(tmp_path, graph))

    assert "old-9" not in {daemon.session_id for daemon in reading.daemons}, "the broker's roster says it runs"


def test_an_offline_row_is_muted_and_enter_on_it_starts_a_daemon_on_that_session():
    started: list[str] = []
    opened = HubPage(
        data(
            daemons=(Daemon("run", "live", "idle"),),
            stored=(Daemon("off", "an old conversation", "offline", workspace="/work"),),
        ),
        on_close=lambda: None,
        on_start=started.append,
    )
    opened._show(DAEMONS)
    for action in ("enter start", "t restart", "s stop", "d delete"):
        assert action in opened.footer, f"Daemons offers {action}"
    opened.list.selected = 0
    opened.capture_event(_key("enter"), None)
    assert started == [] and "is running" in (opened.subtitle or "")

    opened._show(HISTORY)
    rows = {item.label: item for item in opened.list.items}
    assert "offline" in rows["an old conversation"].description
    assert rows["an old conversation"].parts(Theme())[0][1] == graph_colours()["offline"], "in the offline colour"
    assert "resume it in a daemon" in opened.footer and "s stop" not in opened.footer, "History offers no `s`"

    opened.list.selected = 0
    opened.capture_event(_key("enter"), None)
    assert started == ["off"] and opened.subtitle == "starting\u2026"


def test_starting_an_offline_session_resumes_it_in_the_readers_workspace_on_the_first_model(monkeypatch, tmp_path):
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path / "project"})()
    opened = page(stored=(Daemon("off", "an old conversation", "offline", workspace=str(tmp_path / "project")),))
    opened._show(HISTORY)

    asyncio.run(HubCommand()._resume(opened, client, "off", from_history=True))

    assert calls == [(str(tmp_path / "project"), {"model": None, "resume": "off", "harness": "zettcode"})]
    assert opened.subtitle == "started abcdef12; it is on the Daemons tab now"


def graph_colours() -> dict[str, str]:
    from zettcode.commands.hub_graph import colours

    return colours(Theme())


def test_a_stopped_daemon_stays_on_the_daemons_tab_as_offline_and_can_be_started():
    started: list[str] = []
    opened = HubPage(
        data(daemons=(Daemon("run", "live", "idle"), Daemon("off", "was running", "dead", model="m"))),
        on_close=lambda: None,
        on_start=started.append,
    )
    opened._show(DAEMONS)

    rows = {item.label: item.description for item in opened.list.items}
    assert "offline" in rows["was running"] and "idle" in rows["live"], "both are listed"
    assert "stopped" not in rows["was running"], "after a stop it is offline, the word a stored session has too"

    opened.list.selected = 1
    opened.capture_event(_key("enter"), None)
    assert started == ["off"], "and Enter starts the one whose process is gone"


def test_the_graph_becomes_nodes_and_links_with_the_reader_in_it(tmp_path, daemons_on_disk):
    """The picture holds the sessions its stretch of messages touches, and the reader's own whatever it has said: a
    dead daemon nothing has written to lately stays on the Daemons tab and is not drawn."""
    graph = {
        "sessions": [
            {"session_id": "self-1", "handle": "main", "status": "working"},
            {"session_id": "p-1", "handle": "parser", "status": "idle"},
        ],
        "edges": [{"a": "p-1", "b": "self-1", "count": 7}, {"a": "p-1", "b": "old-9", "count": 2}],
        "window": {"asked": 64, "more": False},
    }

    reading = _read(_FakeClient(tmp_path, graph))

    assert {node.key: (node.label, node.state, node.me) for node in reading.nodes} == {
        "self-1": ("main", "working", True),
        "p-1": ("parser", "idle", False),
        "old-9": ("old-9", "offline", False),
    }
    assert [(link.a, link.b, link.count) for link in reading.links] == [("p-1", "self-1", 7), ("p-1", "old-9", 2)]
    assert reading.graph_ok
    assert "dead-1" not in {node.key for node in reading.nodes}, "its record is on the Daemons tab, not in the picture"


def test_the_picture_widens_its_stretch_of_messages_until_it_has_enough_sessions(tmp_path, daemons_on_disk):
    """The newest 64 one-to-one messages, then 128, and so on, until the stretch would fill the picture: a picture
    chosen by the messages of the last few minutes rather than by every total the broker ever counted."""
    narrow = {
        "sessions": [{"session_id": "self-1", "handle": "main", "status": "working"}],
        "edges": [{"a": "self-1", "b": "a", "count": 1, "total": 40}],
        "window": {"asked": 64, "more": True},
    }
    wide = {
        "sessions": [{"session_id": "self-1", "handle": "main", "status": "working"}],
        "edges": [{"a": "self-1", "b": f"n{index}", "count": 1, "total": 2} for index in range(20)],
        "window": {"asked": 128, "more": True},
    }
    pages = {64: narrow, 128: wide}
    client = _FakeClient(tmp_path, narrow)

    async def traffic_graph(window: int = 0, *, brief: bool = False) -> dict[str, object]:
        client.asked.append(window)
        return pages[window]

    client.traffic_graph = traffic_graph  # type: ignore[method-assign]
    reading = _read(client)

    assert client.asked == [64, 128], "one step at a time, and no third step once the picture is full"
    assert len(reading.nodes) == 21, "the stretch that filled the picture is the one drawn"
    assert reading.links[0].count == 1 and reading.links[0].total == 2, "what the pair said in that stretch, and in all"


def test_the_picture_stops_widening_when_the_stored_messages_run_out(tmp_path, daemons_on_disk):
    graph = {
        "sessions": [{"session_id": "self-1", "handle": "main", "status": "idle"}],
        "edges": [{"a": "self-1", "b": "p-1", "count": 3}],
        "window": {"asked": 64, "more": False},
    }
    client = _FakeClient(tmp_path, graph)

    reading = _read(client)

    assert client.asked == [64], "the beginning of the file is where the widening ends, not a made-up count"
    assert {node.key for node in reading.nodes} == {"self-1", "p-1"}


def test_a_broker_that_does_not_know_the_window_is_read_once_like_before(tmp_path, daemons_on_disk):
    """An older broker answers without a ``window`` line: one reading, and the picture is the one it always sent."""
    graph = {"sessions": [{"session_id": "p-1", "handle": "p-1", "status": "idle"}], "edges": []}
    client = _FakeClient(tmp_path, graph)

    reading = _read(client)

    assert client.asked == [64] and reading.graph_ok
    assert {node.key for node in reading.nodes} == {"p-1", "dead-1"}, "every session it names, as before: no filtering"
    assert reading.total_nodes is None, "nothing is a slice of anything: there is no stretch to be part of"


def test_widening_stops_when_the_stretch_names_every_session_the_file_names(tmp_path, daemons_on_disk):
    """Two talkers are two sessions in all, so no wider stretch can name a third: one reading, not a walk back to the
    beginning of a file that holds hundreds of thousands of their messages."""
    page = {
        "sessions": [{"session_id": "self-1", "handle": "main", "status": "idle"}],
        "edges": [{"a": "self-1", "b": "a", "count": 4, "total": 900}],
        "window": {"asked": 64, "more": True, "sessions": 2},
    }
    client = _FakeClient(tmp_path, page)

    reading = _read(client)

    assert client.asked == [64], "there is nothing wider to find: the file names two sessions"
    assert {node.key for node in reading.nodes} == {"self-1", "a"}
    assert reading.total_nodes == 2


def test_widening_stops_at_the_widest_stretch_one_picture_reads(tmp_path, daemons_on_disk):
    """A hub whose newest messages still name three sessions is read no further than ``MAX_STRETCH``: sixteen steps at
    most, so one refresh cannot become thousands of reads of the file."""

    def page(window: int) -> dict[str, object]:
        return {
            "sessions": [{"session_id": "self-1", "handle": "main", "status": "idle"}],
            "edges": [{"a": "self-1", "b": "a", "count": 1, "total": 9}],
            "window": {"asked": window, "more": True, "sessions": 300},
        }

    client = _FakeClient(tmp_path, page(hub_graph.WINDOW_STEP))

    async def traffic_graph(window: int = 0, *, brief: bool = False) -> dict[str, object]:
        client.asked.append(window)
        return page(window)

    client.traffic_graph = traffic_graph  # type: ignore[method-assign]
    _read(client)

    assert client.asked == [hub_graph.WINDOW_STEP * step for step in range(1, len(client.asked) + 1)], (
        "one step at a time, and no gap"
    )
    assert client.asked[-1] == hub_graph.MAX_STRETCH and len(client.asked) == hub_graph.MAX_NODES


def test_a_session_working_now_is_drawn_even_when_the_stretch_never_touched_it(tmp_path, daemons_on_disk):
    """A stretch of old messages cannot say that a daemon is running now: that is the roster's word, and a box for it
    is what stops `/hub` hiding a session that was just started."""
    graph = {
        "sessions": [
            {"session_id": "self-1", "handle": "main", "status": "idle"},
            {"session_id": "busy-1", "handle": "builder", "status": "working"},
            {"session_id": "a", "handle": "a", "status": "idle"},
        ],
        "edges": [{"a": "a", "b": "b", "count": 3, "total": 8}],
        "window": {"asked": 64, "more": False, "sessions": 9},
    }

    reading = _read(_FakeClient(tmp_path, graph))

    assert {node.key for node in reading.nodes} == {"self-1", "busy-1", "a", "b"}
    assert reading.total_nodes == 9, "and the summary says how many sessions there are to be a slice of"


def test_a_reading_dates_a_peer_by_the_whole_history_the_slice_sends(tmp_path, daemons_on_disk):
    """A peer whose last message is older than the stretch is still dated: the picture may be a slice, the `LAST`
    column is not."""
    when = NOW - 120
    graph = {
        "sessions": [
            {"session_id": "self-1", "handle": "main", "status": "idle"},
            {"session_id": "p-1", "handle": "p-1", "status": "idle"},
        ],
        "edges": [{"a": "self-1", "b": "a", "count": 1, "total": 4}],
        "last": {"p-1": when},
        "window": {"asked": 64, "more": False, "sessions": 7},
    }

    reading = _read(_FakeClient(tmp_path, graph))

    assert reading.peers[0].activity == when, "the broker's whole history dates the row, not the slice drawn"


def test_only_this_workspaces_dead_daemons_are_in_the_picture_and_a_title_beats_a_daemons_name(
    tmp_path, daemons_on_disk
):
    graph = {"sessions": [], "edges": [{"a": "dead-1", "b": "dead-9", "count": 1}]}
    client = _FakeClient(tmp_path, graph)
    client.sessions = _FakeSessions(["dead-1"])
    client.sessions.list = _titled  # type: ignore[method-assign]

    reading = _read(client)

    states = {node.key: (node.label, node.state) for node in reading.nodes}
    assert states["dead-1"] == ("the stored title", "offline"), "the session's title wins over the daemon's name"
    assert states["dead-9"] == ("dead-9", "offline"), "another project's daemon is not named from its record: not ours"
    assert [daemon.session_id for daemon in reading.daemons] == ["run-1", "dead-1", "dead-9"], "the list shows all"


async def _titled(*, limit: int | None = None, repair: bool = True) -> list[object]:
    info = _Info("dead-1", at(60))
    info.title = "the stored title"
    return [info]


def test_a_graph_that_cannot_be_read_leaves_the_lists_and_says_why(tmp_path, daemons_on_disk):
    reading = _read(_FakeClient(tmp_path, RuntimeError("no broker")))

    assert not reading.graph_ok and reading.nodes == () and reading.links == (), "no lone stopped box"
    assert reading.note.startswith("the message graph cannot be read") and "no broker" in reading.note
    assert reading.peers, "the roster is still there"


def test_a_client_with_no_current_session_still_shows_the_roster(tmp_path, daemons_on_disk):
    client = _FakeClient(tmp_path)
    del client.session

    reading = _read(client)

    assert reading.peers and all(not node.me for node in reading.nodes)


# -- resuming ---------------------------------------------------------------------------------------


def test_a_start_with_no_stored_session_says_so_instead_of_the_stores_error(monkeypatch, tmp_path):
    from zettcode.sdk import daemons

    async def refuse(workspace, **kwargs):
        raise RuntimeError("zettcode daemon: Cannot open session 'x': Unknown session: x")

    async def read(self, client):
        return data()

    monkeypatch.setattr(daemons, "spawn_daemon", refuse)
    monkeypatch.setattr(HubCommand, "_read", read)
    client = type("Client", (), {"workspace": tmp_path})()
    opened = _stopped()

    asyncio.run(HubCommand()._resume(opened, client, "d-2"))

    assert opened.subtitle == "nothing to resume: its session is not stored in that workspace"


def test_a_failure_that_is_not_about_the_session_is_shown_as_it_is(monkeypatch, tmp_path):
    from zettcode.sdk import daemons

    async def refuse(workspace, **kwargs):
        raise RuntimeError("the model is not configured")

    async def read(self, client):
        return data()

    monkeypatch.setattr(daemons, "spawn_daemon", refuse)
    monkeypatch.setattr(HubCommand, "_read", read)
    opened = _stopped()

    asyncio.run(HubCommand()._resume(opened, type("Client", (), {"workspace": tmp_path})(), "d-2"))

    assert opened.subtitle == "the model is not configured"


def _fake_spawn(monkeypatch, calls, release=None):
    from zettcode.sdk import daemons

    async def spawn(workspace, **kwargs):
        calls.append((workspace, kwargs))
        if release is not None:
            await release.wait()
        return type("Info", (), {"session_id": "abcdef123456"})()

    async def read(self, client):
        return data()

    monkeypatch.setattr(daemons, "spawn_daemon", spawn)
    monkeypatch.setattr(HubCommand, "_read", read)


def _stopped(**changes: object) -> HubPage:
    """A page whose one daemon is dead: the thing Enter starts."""
    return page(daemons=(Daemon("d-2", "gone", "dead", model="m", workspace="/work"),), **changes)


def test_starting_a_dead_daemon_resumes_its_session_on_the_workspace_and_model_it_had(monkeypatch, tmp_path):
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path / "project"})()
    opened = _stopped()

    asyncio.run(HubCommand()._resume(opened, client, "d-2"))
    asyncio.run(HubCommand()._resume(opened, client, "nobody"))

    assert calls == [("/work", {"model": "m", "resume": "d-2"})], "its own workspace and model, nothing else"
    assert opened.subtitle == "started abcdef12", "already on the Daemons tab: nothing to say about where it went"


def test_starting_an_external_daemon_does_not_reapply_reported_model_or_effort(monkeypatch, tmp_path):
    calls = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path / "project"})()
    opened = page(daemons=(Daemon("d-2", "agy", "dead", "vendor-default", "/work", effort="high", harness="agy"),))

    asyncio.run(HubCommand()._resume(opened, client, "d-2"))

    assert calls == [("/work", {"model": None, "resume": "d-2"})]


def test_starting_a_daemon_again_keeps_the_role_and_the_level_it_was_started_with(monkeypatch, tmp_path):
    """A restart from the page is the same agent coming back: its part and its shell are what its record says."""
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path / "project"})()
    opened = page(
        daemons=(
            Daemon(
                "d-2",
                "reviewer",
                "dead",
                model="m",
                workspace="/work",
                permission="safe",
                system_prompt="You are a reviewer.",
            ),
        )
    )

    asyncio.run(HubCommand()._resume(opened, client, "d-2"))

    assert calls == [
        (
            "/work",
            {
                "model": "m",
                "resume": "d-2",
                "system_prompt": "You are a reviewer.",
            },
        )
    ]


def test_a_daemon_with_no_recorded_workspace_resumes_in_the_clients(monkeypatch, tmp_path):
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path / "project"})()
    opened = page(daemons=(Daemon("d-2", "gone", "dead"),))

    asyncio.run(HubCommand()._resume(opened, client, "d-2"))

    assert calls == [(str(tmp_path / "project"), {"model": None, "resume": "d-2"})]


def test_a_stored_session_is_not_something_resume_accepts(monkeypatch, tmp_path):
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path})()

    asyncio.run(HubCommand()._resume(page(), client, "old-id"))

    assert calls == [], "old-id is on disk with no daemon record, so there is nothing to start"


def test_a_second_enter_while_the_page_is_still_being_read_again_is_told_so_and_starts_nothing(monkeypatch, tmp_path):
    """The window after the spawn: the daemon is up but the page still lists it as dead until the read is done."""
    calls: list[tuple[object, dict[str, object]]] = []
    client = type("Client", (), {"workspace": tmp_path})()

    async def scenario() -> list[str]:
        _fake_spawn(monkeypatch, calls)
        reading = asyncio.Event()

        async def slow_read(self, client):
            await reading.wait()
            return data()

        monkeypatch.setattr(HubCommand, "_read", slow_read)
        command, opened = HubCommand(), _stopped()
        first = asyncio.ensure_future(command._resume(opened, client, "d-2"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(calls) == 1, "the spawn is done and the read is being waited for"
        await command._resume(opened, client, "d-2")
        said = [opened.subtitle or ""]
        reading.set()
        await first
        assert not command._starting, "the id is forgotten once the page shows the result"
        return said

    assert asyncio.run(scenario()) == ["already starting that one"]
    assert len(calls) == 1


def test_a_client_with_no_workspace_still_shows_the_roster(tmp_path, daemons_on_disk):
    client = _FakeClient(tmp_path)
    del client.workspace

    reading = _read(client)

    assert reading.peers


def test_a_second_enter_while_the_first_is_starting_is_told_so_and_starts_nothing(monkeypatch, tmp_path):
    calls: list[tuple[object, dict[str, object]]] = []
    client = type("Client", (), {"workspace": tmp_path})()

    async def scenario() -> list[str]:
        release = asyncio.Event()
        _fake_spawn(monkeypatch, calls, release)
        command, opened = HubCommand(), _stopped()
        first = asyncio.ensure_future(command._resume(opened, client, "d-2"))
        await asyncio.sleep(0)
        await command._resume(opened, client, "d-2")
        said = [opened.subtitle or ""]
        release.set()
        await first
        assert not command._starting, "the id is forgotten once the start has finished"
        return said

    assert asyncio.run(scenario()) == ["already starting that one"]
    assert len(calls) == 1


def test_a_daemon_that_is_running_is_not_started_again(monkeypatch, tmp_path):
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path})()
    opened = page(daemons=(Daemon("d-1", "watcher", "idle", workspace="/work"),))

    asyncio.run(HubCommand()._resume(opened, client, "d-1"))

    assert calls == [] and "running" in (opened.subtitle or "")


def test_every_key_that_acts_says_so_on_the_page_at_once():
    asked: list[str] = []
    opened = HubPage(
        data(daemons=(Daemon("d-1", "watcher", "idle"), Daemon("d-2", "gone", "dead"))),
        on_close=lambda: None,
        on_refresh=lambda: asked.append("r"),
        on_stop=lambda session_id: asked.append(f"s {session_id}"),
        on_start=lambda session_id: asked.append(f"enter {session_id}"),
    )

    opened.capture_event(_key("r"), None)
    assert opened.subtitle == "refreshing\u2026"

    opened._show(DAEMONS)
    opened.capture_event(_key("s"), None)
    assert opened.subtitle == "stopping\u2026"

    opened.list.selected = 0
    opened.capture_event(_key("enter"), None)
    assert "is running" in opened.subtitle and "enter" not in " ".join(asked), "a live daemon is not restarted"

    opened.list.selected = 1
    opened.capture_event(_key("enter"), None)
    assert opened.subtitle == "starting\u2026"
    assert asked == ["r", "s d-1", "enter d-2"]


STEPS = (("peers", 0), ("daemons", 3), ("sessions", 1), ("graph", 19), ("build", 0))


def test_a_refresh_replaces_refreshing_with_the_new_readings_time_and_keeps_a_failure(monkeypatch):
    async def read_ok(self, client):
        return data(began="12:34:56", took=23, steps=STEPS)

    async def read_bad(self, client):
        return data(note="the message graph cannot be read: no broker")

    opened = page()
    opened.note("refreshing\u2026")

    monkeypatch.setattr(HubCommand, "_read", read_ok)
    asyncio.run(HubCommand()._refresh(opened, object()))
    assert opened.subtitle is None, "refreshing is gone once the read is done"
    assert "read 12:34:56 \u00b7 23 ms" in _rendered(opened, 170, 32)[0], "and the time is at the top right"

    monkeypatch.setattr(HubCommand, "_read", read_bad)
    asyncio.run(HubCommand()._refresh(opened, object()))
    assert opened.subtitle == "the message graph cannot be read: no broker"


def test_the_stamp_uses_only_the_space_after_all_five_tabs():
    """Each form appears once the top bar has enough columns for it."""
    opened = HubPage(data(began="12:34:56", took=23, steps=STEPS), on_close=lambda: None)

    def top_line(width: int) -> str:
        return _rendered(opened, width, 32)[0].rstrip()

    def first_width(form: str) -> int:
        return next(width for width in range(12, 200) if top_line(width).endswith(form))

    named = "(peers 0 ms, daemons 3 ms, sessions 1 ms, graph 19 ms, build 0 ms)"
    assert first_width("read 23 ms") < first_width("read 12:34:56 \u00b7 23 ms")
    assert first_width("read 12:34:56 \u00b7 23 ms") < first_width("read 23 ms (p0 d3 s1 g19 b0)")
    assert first_width("read 23 ms (p0 d3 s1 g19 b0)") < first_width("read 12:34:56 \u00b7 23 ms (p0 d3 s1 g19 b0)")
    assert first_width("read 12:34:56 \u00b7 23 ms (p0 d3 s1 g19 b0)") < first_width(f"read 23 ms {named}")
    assert "12:34:56" in top_line(170)


def test_a_page_drops_steps_it_has_no_letter_for_to_three_characters_and_a_total_without_steps_is_still_shown():
    from zettcode.commands.hub import STEP_LETTERS

    opened = HubPage(data(began="12:34:56", took=9, steps=(("tail", 4), ("peers", 5))), on_close=lambda: None)

    assert "tail" not in STEP_LETTERS
    assert "tai4 p5" in _rendered(opened, 28, 32)[0]
    assert _rendered(HubPage(data(took=9), on_close=lambda: None), 80, 32)[0].rstrip().endswith("read 9 ms")


def test_a_real_reading_says_when_it_began_and_where_the_time_went_and_the_steps_add_up(tmp_path, daemons_on_disk):
    reading = _read(_FakeClient(tmp_path))

    assert [name for name, _ in reading.steps] == ["peers", "daemons", "sessions", "graph", "build"]
    assert len(reading.began) == 8 and reading.began.count(":") == 2
    assert abs(sum(ms for _, ms in reading.steps) - reading.took) <= len(reading.steps), "no part of it is untimed"


def test_a_slow_roster_is_blamed_on_the_roster_not_on_the_daemons(tmp_path, daemons_on_disk):
    import time

    client = _FakeClient(tmp_path)
    cached = client.peers

    def slow() -> list[object]:
        time.sleep(0.06)
        return cached()

    client.peers = slow  # type: ignore[method-assign]

    reading = _read(client)

    steps = dict(reading.steps)
    assert steps["peers"] >= 55 and steps["peers"] > steps["daemons"], steps


def test_the_one_second_clock_skips_a_repaint_when_nothing_visible_changed(monkeypatch):
    from zettcode.commands import hub as hub_module

    opened = HubPage(
        data(peers=(Peer("main", "t", "idle", "/w", activity=NOW - 30),), daemons=()),
        on_close=lambda: None,
    )
    opened._show(SESSIONS)

    class Loop:
        def __init__(self) -> None:
            self.callbacks: list = []

        def call_later(self, delay: float, callback: object) -> object:
            self.callbacks.append(callback)
            return type("Timer", (), {"cancel": lambda self: None})()

    loop = Loop()
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)
    opened.on_mount()
    tick = loop.callbacks[0]
    shown: list[int] = []
    monkeypatch.setattr(opened, "_show", lambda tab: shown.append(tab))
    now = NOW + 5
    monkeypatch.setattr(hub_module.time, "time", lambda: now)

    tick()
    assert shown == [], "30 seconds ago is still just now five seconds later"
    assert opened.data.now == NOW + 5
    assert len(loop.callbacks) == 2, "the clock keeps ticking after a skipped frame"

    now = NOW + 65
    tick()
    assert shown == [SESSIONS], "the LAST cell turns to 1m ago and the tab is shown again"

    opened.tab = GRAPH
    shown.clear()
    now = NOW + 130
    tick()
    assert shown == [], "the graph tab has no cell that reads the clock"


def test_workspace_matching_is_memoized_by_the_pair_of_paths(monkeypatch, tmp_path):
    from zettcode.commands import hub as hub_module

    here = tmp_path / "project"
    here.mkdir()
    resolved = here.resolve()
    calls: list[Path] = []
    original = Path.resolve

    def resolve(self: Path, *args: object, **kwargs: object) -> Path:
        calls.append(self)
        return original(self, *args, **kwargs)

    hub_module._is_in.cache_clear()
    monkeypatch.setattr(Path, "resolve", resolve)
    try:
        assert hub_module._is_in(str(here), resolved)
        assert hub_module._is_in(str(here), resolved)
        assert len(calls) == 1, "the later passes of a reading reuse the resolved workspace"
        assert not hub_module._is_in("", resolved)
    finally:
        hub_module._is_in.cache_clear()


def test_workspace_matching_relative_paths_follow_the_working_directory(monkeypatch, tmp_path):
    from zettcode.commands import hub as hub_module

    one = tmp_path / "one"
    two = tmp_path / "two"
    one.mkdir()
    two.mkdir()
    resolved = one.resolve()
    hub_module._is_in.cache_clear()
    try:
        monkeypatch.chdir(one)
        assert hub_module._is_in(".", resolved)
        monkeypatch.chdir(two)
        assert not hub_module._is_in(".", resolved)
        monkeypatch.chdir(one)
        assert hub_module._is_in(".", resolved)
    finally:
        hub_module._is_in.cache_clear()


def test_workspace_matching_expands_tilde_against_the_current_home(monkeypatch, tmp_path):
    from zettcode.commands import hub as hub_module

    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    (home_a / "project").mkdir(parents=True)
    (home_b / "project").mkdir(parents=True)
    resolved_a = (home_a / "project").resolve()
    hub_module._is_in.cache_clear()
    try:
        monkeypatch.setenv("HOME", str(home_a))
        monkeypatch.setenv("USERPROFILE", str(home_a))
        assert hub_module._is_in("~/project", resolved_a)
        monkeypatch.setenv("HOME", str(home_b))
        monkeypatch.setenv("USERPROFILE", str(home_b))
        assert not hub_module._is_in("~/project", resolved_a)
    finally:
        hub_module._is_in.cache_clear()


def test_the_tables_have_their_titles_centered_over_their_columns():
    opened = HubPage(
        data(
            peers=(
                Peer("main", "the parser", "working", "/work", activity=NOW - 120),
                Peer("a-longer-handle", "t", "idle", "/elsewhere", activity=NOW - 7200),
            ),
            daemons=(
                Daemon(
                    "d-1",
                    "watcher",
                    "idle",
                    model="the-model",
                    workspace="/work",
                    title="the-daemon-title",
                    activity=NOW - 60,
                    context_tokens=16_000,
                    context_window=128_000,
                ),
            ),
        ),
        on_close=lambda: None,
    )

    opened._show(SESSIONS)
    rows = _rendered(opened, 110, 24)
    head, first = rows[3], rows[5]
    assert head.split() == ["NAME", "STATE", "CTX", "CACHE", "UPTIME", "LAST", "MODEL", "TITLE", "HARNESS", "WORKSPACE"]
    assert head.index("HARNESS") == _title_at(opened, "HARNESS")
    assert first.index("ZettCode") == _cell_at(opened, "HARNESS")
    assert head.index("STATE") == _title_at(opened, "STATE")
    assert first.index("\u25cf") == _cell_at(opened, "STATE"), "STATE sits over the dot"
    assert head.index("LAST") == _title_at(opened, "LAST")
    assert "2m ago" in first, "LAST shows the age"
    assert head.index("TITLE") == _title_at(opened, "TITLE") and first.index("the parser") == _cell_at(opened, "TITLE")
    assert first.index("/work") == _cell_at(opened, "WORKSPACE")
    assert head.index("NAME") == _title_at(opened, "NAME") and first.index("main") == _cell_at(opened, "NAME")

    opened._show(DAEMONS)
    rows = _rendered(opened, 119, 24)
    assert rows[3].split() == [
        "NAME",
        "STATE",
        "CTX",
        "CACHE",
        "UPTIME",
        "LAST",
        "MODEL",
        "TITLE",
        "HARNESS",
        "WORKSPACE",
    ]
    for title in ("NAME", "STATE", "CTX", "CACHE", "UPTIME", "LAST", "MODEL", "TITLE", "HARNESS", "WORKSPACE"):
        assert rows[3].index(title) == _title_at(opened, title), title
    assert "12.5% (16.0k)" in rows[5]
    assert rows[5].index("ZettCode") == _cell_at(opened, "HARNESS")
    assert "1m ago" in rows[5]
    assert rows[5].index("the-daemon-title") == _cell_at(opened, "TITLE")
    assert rows[5].index("the-model") == _cell_at(opened, "MODEL")
    assert rows[5].index("/work") == _cell_at(opened, "WORKSPACE")


def test_the_model_column_carries_the_effort_the_record_reports_beside_the_model():
    """The level a daemon's process last reported comes after its model, in the column MODEL already had.

    A record that never reported one, and a stored session that has no record at all, keep the model name alone: the
    column is not a place to guess a level from the configuration or from what a session used to run on.
    """
    launched = Daemon(
        "d-1",
        "builder",
        "idle",
        model="gpt-6.2-sol",
        effort="high",
        workspace="/work",
        title="t",
        parent_session_id="me",
        activity=NOW - 60,
    )
    quiet = Daemon("d-2", "reader", "dead", model="plain-model", workspace="/work", title="t", activity=NOW - 120)
    stored = Daemon("s-1", "old", "offline", model="stored-model", effort="high", activity=NOW - 300)
    opened = HubPage(data(daemons=(launched, quiet), stored=(stored,), me_id="me"), on_close=lambda: None)

    opened._show(DAEMONS)
    rows = _rendered(opened, 140, 24)
    assert rows[5].index("gpt-6.2-sol · high") == _cell_at(opened, "MODEL")
    assert rows[6].index("plain-model") == _cell_at(opened, "MODEL") and "·" not in rows[6]
    assert [item.value for item in opened.table.filtered("high").items] == ["d-1"]

    opened._show(CHILDREN)
    rows = _rendered(opened, 140, 24)
    assert "gpt-6.2-sol · high" in rows[5], "Children draws the same rows"

    opened._show(HISTORY)
    rows = _rendered(opened, 140, 24)
    assert rows[5].index("stored-model") == _cell_at(opened, "MODEL") and "·" not in rows[5]
    assert [item.value for item in opened.table.filtered("stored-model").items] == ["s-1"]
    assert not opened.table.filtered("high").items, "a stored session has no reported level to find it by"


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
@pytest.mark.parametrize("width", [120, 140, 160])
def test_the_reported_level_stays_beside_the_model_at_normal_widths(tab, width):
    """A MODEL column in the window shows the whole reported level: narrow windows scroll instead of clipping it."""
    daemon = Daemon(
        "d-1",
        "builder",
        "working",
        model="DeepSeek-Flash-Search",
        effort="ultra",
        workspace="/work",
        title="t",
        parent_session_id="me",
        started_at=NOW - 3723,
        work_started_at=NOW - 192,
        activity=NOW - 12,
    )
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)

    rows = _rendered(opened, width, 24)

    assert rows[5].index("DeepSeek-Flash-Search · ultra") == _cell_at(opened, "MODEL")


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_a_narrow_window_scrolls_to_the_model_with_the_whole_level(tab):
    """A window too narrow for every column scrolls columns; once MODEL is on screen it keeps the whole level."""
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "d-1",
        "builder",
        "working",
        model="DeepSeek-Flash-Search",
        effort="ultra",
        workspace="/work",
        title="t",
        parent_session_id="me",
        started_at=NOW - 3723,
        work_started_at=NOW - 192,
        activity=NOW - 12,
    )
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=100, height=24)

    rows = drive.render().lines
    assert "[/] cols" in rows[-1], "the narrow window scrolls the columns"
    assert "▸ +" in rows[3], "the header says how many columns are hidden"
    assert "MODEL" not in rows[3], "MODEL itself is scrolled out of the initial view"
    assert "DeepSeek-Flash-Search · ultra" not in rows[5]
    model = opened.table.titles.index("MODEL") - 1
    for _ in range(len(opened.table.widths)):
        view = opened._column_view()
        if view.first <= model < view.last:
            break
        drive.write("]")
    rows = drive.render().lines
    view = opened._column_view()
    assert view.first <= model < view.last, "MODEL was scrolled into view"
    assert "DeepSeek-Flash-Search · ultra" in rows[5]


def test_a_narrow_window_hides_other_columns_and_keeps_the_level():
    """At a width short of every column, a trailing column scrolls out while the on-screen MODEL keeps the level."""
    from zettcode.commands.hub import COLUMN_GAP

    daemon = Daemon(
        "d-1",
        "builder",
        "idle",
        model="gpt-6.2-sol",
        effort="high",
        workspace="/work/zettcode/tools",
        title="a longer title",
        activity=NOW - 60,
    )
    opened = HubPage(data(daemons=(daemon,)), on_close=lambda: None)
    opened._show(DAEMONS)
    table = opened.table
    gaps = COLUMN_GAP * (len(table.widths) - 1)
    full = table.name_width + COLUMN_GAP + sum(table.widths) + gaps
    assert table.minimum_widths == table.widths, "the reported level is part of the required width, not a hint"
    _rendered(opened, 200, 24)  # the page's margins and marker do not depend on the width
    margin = opened.list.rect.width - opened._column_view().room

    rows = _rendered(opened, full + margin - (table.widths[-1] + COLUMN_GAP), 24)
    assert "[/] cols" in rows[-1], "the trailing column scrolls out of the window instead of the level being dropped"
    assert rows[5].index("gpt-6.2-sol · high") == _cell_at(opened, "MODEL")
    assert "WORKSPACE" not in rows[3], "this trailing column is outside the window"

    rows = _rendered(opened, full + margin, 24)
    assert rows[5].index("gpt-6.2-sol · high") == _cell_at(opened, "MODEL")
    assert "WORKSPACE" in rows[3]


def test_a_clipped_model_column_drops_the_level_whole_and_cuts_the_long_name():
    """Only a column too narrow for the model and level together drops the level, whole, before cutting the name."""
    from zettcode.tui.testing import Harness

    daemon = Daemon("id", "builder", "idle", model="a-very-long-model-name", effort="high", workspace="/work")
    opened = HubPage(data(daemons=(daemon,)), on_close=lambda: None)
    opened._show(DAEMONS)
    drive = Harness(opened, width=36, height=12)
    title = row = ""
    for _ in range(len(opened.table.widths)):
        rows = drive.render().lines
        if opened._column_view().first == opened.table.titles.index("MODEL") - 1:
            title, row = rows[3], rows[5]
            break
        drive.write("]")
    assert "MODEL" in title, "the column was scrolled to and is the only one left"
    assert "a-very-long-model" in row and "\u2026" in row, "a long model name is cut by its column like any value"
    assert "·" not in row and "high" not in row, "the clipped single column drops the level whole instead of cutting it"


def test_a_filtered_table_keeps_the_level_required_by_the_model_column():
    """A search keeps the columns where they were, so the required level stays beside the model."""
    from zettcode.commands.hub import COLUMN_GAP

    launched = Daemon(
        "d-1", "builder", "idle", model="gpt-6.2-sol", effort="high", workspace="/work", activity=NOW - 60
    )
    quiet = Daemon("d-2", "reader", "idle", model="plain-model", workspace="/work", activity=NOW - 120)
    opened = HubPage(data(daemons=(launched, quiet)), on_close=lambda: None)
    opened._show(DAEMONS)
    table = opened.table
    gaps = COLUMN_GAP * (len(table.widths) - 1)
    minimum = table.name_width + COLUMN_GAP + sum(table.minimum_widths) + gaps
    _rendered(opened, 200, 24)  # the page's margins and marker do not depend on the width
    margin = opened.list.rect.width - opened._column_view().room

    opened._set_query("high")
    rows = _rendered(opened, minimum + margin, 24)
    assert [item.value for item in opened.list.items] == ["d-1"], "only the row whose level matched is left"
    assert rows[5].index("gpt-6.2-sol · high") == _cell_at(opened, "MODEL")

    rows = _rendered(opened, minimum + margin - (table.widths[-1] + COLUMN_GAP), 24)
    assert "[/] cols" in rows[-1]
    assert rows[5].index("gpt-6.2-sol · high") == _cell_at(opened, "MODEL")


def test_a_short_model_name_keeps_the_model_title_whole():
    """A name shorter than the title must not pull the column below ``MODEL`` and cut its own header.

    ``o3`` is a real name, and the level beside it widens the column past the name; the column's required width is
    never below the title, so the header stays whole at every width that shows it.
    """
    daemon = Daemon(
        "id",
        "builder",
        "idle",
        model="o3",
        effort="high",
        workspace="/work",
        context_tokens=1_000,
        context_window=1_000_000,
        compaction_max_tokens=800_000,
        activity=NOW - 60,
    )
    opened = HubPage(data(daemons=(daemon,)), on_close=lambda: None)
    opened._show(DAEMONS)
    table = opened.table
    index = table.titles.index("MODEL") - 1

    assert table.minimum_widths[index] == max(len("MODEL"), len("o3 · high"))
    seen = set()
    for width in range(80, 141, 2):
        head = _rendered(opened, width, 12)[3]
        assert "MOD\u2026" not in head, f"{width} columns cut the title of a column that is on screen"
        seen.update(head.split())
    assert "MODEL" in seen


def test_the_compaction_threshold_waits_for_spare_room_after_the_level():
    """The reported level is required width; the optional threshold is written only where spare room holds it."""
    from zettcode.commands.hub import COLUMN_GAP

    daemon = Daemon(
        "id",
        "builder",
        "idle",
        model="gpt-6.2-sol",
        effort="high",
        workspace="/work",
        context_tokens=270_900,
        context_window=1_000_000,
        compaction_max_tokens=800_000,
        activity=NOW - 60,
    )
    opened = HubPage(data(daemons=(daemon,)), on_close=lambda: None)
    opened._show(DAEMONS)
    table = opened.table
    gaps = COLUMN_GAP * (len(table.widths) - 1)
    minimum = table.name_width + COLUMN_GAP + sum(table.minimum_widths) + gaps
    full = table.name_width + COLUMN_GAP + sum(table.widths) + gaps
    _rendered(opened, 200, 24)  # the page's margins and marker do not depend on the width
    overhead = 200 - (opened.list.rect.width - opened.list.MARKER_WIDTH)

    rows = _rendered(opened, minimum + overhead, 24)
    assert "gpt-6.2-sol · high" in rows[5], "the reported level is part of the required column width"
    assert "80%" not in rows[5], "the optional threshold waits for spare room"

    rows = _rendered(opened, full + overhead, 24)
    assert "80%" in rows[5], "the threshold has the spare room"
    assert "gpt-6.2-sol · high" in rows[5], "and the level stays whole beside it"


def test_only_the_daemon_tabs_and_their_model_column_gain_the_level():
    """The level is written inside MODEL: no table gains a column, and the other tabs keep their own rows."""
    daemon = Daemon("d", "builder", "idle", model="m", effort="high", workspace="/work")
    stored = Daemon("s", "old", "offline", model="m", effort="high")
    opened = HubPage(
        data(peers=(Peer("p", "t", "idle", "/work", model="m"),), daemons=(daemon,), stored=(stored,)),
        on_close=lambda: None,
    )
    expected = {
        SESSIONS: ("NAME", "STATE", "CTX", "CACHE", "UPTIME", "LAST", "MODEL", "TITLE", "HARNESS", "WORKSPACE"),
        DAEMONS: ("NAME", "STATE", "CTX", "CACHE", "UPTIME", "LAST", "MODEL", "TITLE", "HARNESS", "WORKSPACE"),
        CHILDREN: ("NAME", "STATE", "CTX", "CACHE", "UPTIME", "LAST", "MODEL", "TITLE", "HARNESS", "WORKSPACE"),
        HISTORY: ("NAME", "STATE", "CTX", "CACHE", "LAST", "MODEL", "TITLE", "HARNESS", "WORKSPACE"),
    }
    for tab, titles in expected.items():
        opened._show(tab)
        assert opened.table.titles == titles, TABS[tab]
        assert "EFFORT" not in opened.table.titles


@pytest.mark.parametrize("tab", [SESSIONS, DAEMONS, CHILDREN, HISTORY])
@pytest.mark.parametrize("width", [93, 129], ids=["paged", "all-columns"])
def test_live_values_keep_hub_column_positions_as_digits_change(tab, width):
    day = 86_400
    opened = page()
    opened._show(tab)

    def refresh(seconds, age, tokens, rate=None):
        clock = dict(
            work_started_at=NOW,
            started_at=NOW,
            activity=NOW - age,
            context_tokens=tokens,
            branch_cache=BranchCache(round(rate * 100), 100, 1) if rate is not None else None,
        )
        peer = Peer("worker", "test title", "working", "/work", model="test-model", context_window=1_000_000, **clock)
        daemon = Daemon(
            "id",
            "worker",
            "working",
            model="test-model",
            workspace="/work",
            title="test title",
            parent_session_id="me",
            context_window=1_000_000,
            **clock,
        )
        opened.set_data(
            data(
                now=NOW + seconds,
                peers=(peer,),
                daemons=(daemon,),
                me_id="me",
                stored=(dataclasses.replace(daemon, status="offline"),),
            )
        )
        rows = _rendered(opened, width, 12)
        assert ("[/] cols" in rows[-1]) == (width == 93)
        return rows[3], rows[5]

    baseline, _ = refresh(9, 9 * day, 9_000)
    assert ("WORKSPACE" in baseline) == (width == 129)
    for seconds, age, tokens, context, rate in (
        (9, 9, 9_000, "0.9% (9.0k)", None),
        (10, 9, 9_000, "0.9% (9.0k)", 0.0),
        (19, 9, 9_000, "0.9% (9.0k)", 0.05),
        (19, 10, 9_000, "0.9% (9.0k)", 0.35),
        (19, 100, 9_000, "0.9% (9.0k)", 1.0),
        (19, 100, 99_000, "9.9% (99.0k)", 0.51),
        (19, 100, 999_900, "100.0% (999.9k)", 0.5),
        (19, 100, 1_000_000, "1.0M", None),
    ):
        header, row = refresh(seconds, age * day, tokens, rate)
        assert header == baseline
        assert row.index("test-model") == _cell_at(opened, "MODEL")
        if width == 129:
            assert row.index("/work") == _cell_at(opened, "WORKSPACE")
        cache = NEVER if rate is None else f"{rate:.2%}"
        assert cache in row
        assert f"{age}d ago" in row and context in row
        if tab != HISTORY:
            assert f"working({seconds}s)" in row
            assert row[_cell_at(opened, "UPTIME") :].lstrip().startswith(f"{seconds}s ")


def test_the_sessions_tab_is_newest_first_and_says_how_long_ago_each_one_was():
    opened = HubPage(
        data(
            peers=(
                Peer("quiet", "t", "idle", "/work"),
                Peer("recent", "t", "working", "/work", activity=NOW - 30),
                Peer("older", "t", "idle", "/work", activity=NOW - 3 * 3600),
            )
        ),
        on_close=lambda: None,
    )
    opened._show(SESSIONS)

    rows = _rendered(opened, 110, 24)

    assert [item.label for item in opened.list.items] == ["recent", "older", "quiet"]
    assert "just now" in rows[5], "the newest session is first and says so"
    assert "3h ago" in rows[6]
    assert NEVER in rows[7], "a session nothing is known about says so and goes last"


def test_the_daemons_and_history_tabs_are_each_newest_first_and_a_row_with_no_time_goes_last():
    """Each tab is ordered by its rows' own last change, and only a row nothing says anything about falls to the
    end. A stored session is History's, never a Daemons row."""
    opened = HubPage(
        data(
            daemons=(
                Daemon("run", "run", "working", activity=NOW - 5),
                Daemon("dead", "dead", "dead", activity=NOW - 600),
                Daemon("unknown", "unknown", "idle"),
            ),
            stored=(
                Daemon("old", "old", "offline", activity=NOW - 10 * 86_400),
                Daemon("new", "new", "offline", activity=NOW - 60),
                Daemon("never", "never", "offline"),
            ),
        ),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)

    rows = _rendered(opened, 110, 24)

    assert [item.label for item in opened.list.items] == ["run", "dead", "unknown"], "records only"
    assert "just now" in rows[5] and "10m ago" in rows[6]
    assert NEVER in rows[7]

    opened._show(HISTORY)
    rows = _rendered(opened, 110, 24)

    assert [item.label for item in opened.list.items] == ["new", "old", "never"], "stored sessions, newest first"
    assert "1m ago" in rows[5] and "10d ago" in rows[6] and NEVER in rows[7]


def test_a_reading_dates_a_session_by_the_brokers_messages_or_its_own_conversation_whichever_is_newer(
    tmp_path, daemons_on_disk
):
    graph = {
        "sessions": [{"session_id": "p-1", "handle": "p-1", "status": "idle"}],
        "edges": [],
        "recent": [{"from": {"session_id": "p-1"}, "to": {"kind": "group", "name": "g"}, "ts": NOW - 300}],
    }

    sent = _read(_FakeClient(tmp_path, graph))
    wrote = _read(_FakeClient(tmp_path, graph, {"p-1": at(30)}))

    assert sent.peers[0].activity == NOW - 300, "a message the broker remembers is when it last did something"
    assert wrote.peers[0].activity == NOW - 30, "its conversation changing here is newer, and is the answer"
    assert sent.now and wrote.now, "a reading carries the clock its ages are counted from"


def test_a_reading_dates_a_daemon_by_its_record_or_its_sessions_conversation(monkeypatch, tmp_path):
    from zettcode.sdk import daemons

    here = str(tmp_path)
    records = [
        _daemon_info("run-1", "idle", here, "runner", wrote=NOW - 600),
        _daemon_info("run-2", "idle", here, "other", wrote=NOW - 9000),
        _daemon_info("run-3", "idle", here, "quiet", wrote=NOW - 20),
    ]
    monkeypatch.setattr(daemons, "list_daemons", lambda: records)
    client = _FakeClient(tmp_path, {"sessions": [], "edges": []})
    client.sessions = _FakeSessions(["run-1", "run-2"], {"run-1": at(60), "run-2": at(30)})

    reading = _read(client)

    activity = {daemon.session_id: daemon.activity for daemon in reading.daemons}
    assert activity["run-1"] == NOW - 60, "the conversation is newer than the record"
    assert activity["run-2"] == NOW - 30, "and so is this one"
    assert activity["run-3"] == NOW - 20, "a daemon with no conversation here is dated by its own last write"


@pytest.mark.parametrize("tab", [SESSIONS, DAEMONS, CHILDREN, HISTORY])
def test_name_width_is_capped_even_when_all_columns_fit(tab):
    from zettcode.commands.hub import TABLE_NAME_WIDTH

    name = "很长的名称" * 12
    daemon = Daemon("id", name, "idle", parent_session_id="me")
    opened = HubPage(
        data(peers=(Peer(name, "", "idle", ""),), daemons=(daemon,), stored=(daemon,), me_id="me"),
        on_close=lambda: None,
    )
    opened._show(tab)
    rows = _rendered(opened, 220, 12)
    assert "…" in rows[5] and "WORKSPACE" in rows[3]
    assert opened._column_view().name == TABLE_NAME_WIDTH
    assert opened.list.current.label == name


def test_hub_context_reads_the_roster_and_history_metadata(tmp_path, daemons_on_disk):
    from zettcode.commands import hub
    from zettcode.sdk.types import SessionInfo

    client = _FakeClient(
        tmp_path,
        {
            "sessions": [
                {
                    "session_id": "online",
                    "handle": "review",
                    "model": "online-model",
                    "context_tokens": 16000,
                    "cache_hit_rate": 0.50,
                    "session_cache": SessionCache(0, 16, 2, 3).to_wire(),
                    "branch_cache": BranchCache(13, 16, 3).to_wire(),
                },
                {"session_id": "unknown", "handle": "legacy", "cache_hit_rate": 0.75},
                {"session_id": "external", "handle": "external", "harness": "claude-code"},
            ],
            "edges": [],
        },
    )

    class Listed:
        async def list(self, *, limit, repair):
            assert not repair
            return [
                SessionInfo("online", None, at(1), at(1), cache_hit_rate=0.5),
                SessionInfo("run-1", None, at(20), at(20), session_cache=SessionCache(25, 100, 1, 1)),
                SessionInfo(
                    "old",
                    None,
                    at(60),
                    at(60),
                    "stored-model",
                    32000,
                    128000,
                    session_cache=SessionCache(100, 100, 1, 1),
                ),
                SessionInfo("older", None, at(120), at(120), cache_hit_rate=1.0),
            ]

        async def saved_branch_cache(self, history, daemons):
            calls.append((tuple(history), tuple(daemons)))
            if history:
                assert tuple(history) == ("old", "older")
            assert (str(tmp_path), "run-1") not in daemons, "a native branch report wins even when it is a miss"
            return ({"old": BranchCache(100, 100, 1)} if history else {}), {}

    calls: list[tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = []
    client.sessions = Listed()
    daemons_on_disk[0].parent_session_id = "self-1"
    daemons_on_disk[0].cache_hit_rate = 0.99
    daemons_on_disk[0].branch_cache = BranchCache(0, 500, 1)
    daemons_on_disk[0].context_window = 100_000
    daemons_on_disk[0].compaction_max_tokens = 45_500
    graph_first = _read(client)
    assert [history for history, _ in calls] == [()], "a Graph-first reading does not ask for stored conversations"
    assert all(row.branch_cache is None for row in graph_first.stored)
    reading = asyncio.run(HubCommand()._read(client, history=True))
    assert calls[-1][0] == ("old", "older"), "the History reading asks for the stored rows' branch counters"
    live = hub._session_table(reading)
    history = hub._history_table(reading)
    assert [row.value for row in live.filtered("ONLINE-MODEL 16.0k").items] == ["online"]
    assert [row.value for row in history.filtered("STORED-MODEL 25.0% 32.0k").items] == ["old"]
    assert [row.value for row in live.items] == ["online", "unknown", "external"]
    assert [row.value for row in history.items] == ["old", "older"]
    assert [row.value for row in live.filtered("81.25%").items] == ["online"]
    assert [row.value for row in history.filtered("100.00%").items] == ["old"]
    assert [row.value for row in live.filtered("50.00%").items] == []
    for table in (hub._daemon_table(reading), hub._children_table(reading)):
        ctx = table.titles.index("CTX") - 1
        # A threshold with no measured request is a hint; an arrow would claim a conversion out of `—`.
        assert [cells[ctx] for cells in table.cells if "compact" in cells[ctx]] == [f"{NEVER} · compact at 45.5%"]
        assert [cells[ctx] for cells in table.cells if "→" in cells[ctx]] == []
        assert [row.value for row in table.filtered("0.00%").items] == ["run-1"]
        assert [row.value for row in table.filtered("25.00%").items] == []
    assert [cells[live.titles.index("CACHE") - 1] for cells in live.cells] == ["81.25%", NEVER, NEVER]
    assert [cells[history.titles.index("CACHE") - 1] for cells in history.cells] == ["100.00%", NEVER]
    for table, model, ctx in ((live, "online-model", "16.0k"), (history, "stored-model", "25.0% (32.0k)")):
        model_col, ctx_col = (table.titles.index(title) - 1 for title in ("MODEL", "CTX"))
        assert (table.cells[0][model_col], table.cells[0][ctx_col]) == (model, ctx)
        assert (table.cells[1][model_col], table.cells[1][ctx_col]) == (NEVER, NEVER)


def test_hub_routes_cache_by_harness_for_broker_and_daemon_reports(tmp_path, monkeypatch):
    from zettcode.commands import hub
    from zettcode.sdk import daemons

    sources = (
        ("native", "zettcode", SessionCache(100, 100, 1, 1), BranchCache(25, 100, 1), "25.00%"),
        ("codex", "codex", SessionCache(50, 100, scope="thread"), BranchCache(100, 100, 1), "50.00%"),
        ("claude", "claude-code", SessionCache(0, 100, 1, 2, scope="turn"), BranchCache(100, 100, 1), "0.00%"),
        ("agy", "agy", SessionCache(50, 100, scope="thread"), BranchCache(100, 100, 1), NEVER),
        ("wrong-scope", "codex", SessionCache(100, 100, 1, 1, scope="turn"), None, NEVER),
    )
    records, roster = [], []
    for sid, harness, tally, branch, _ in sources:
        record = _daemon_info(sid, "idle", str(tmp_path), sid, parent_session_id="self-1")
        record.harness, record.session_cache, record.branch_cache = harness, tally, branch
        records.append(record)
        roster.append(
            {
                "session_id": sid,
                "handle": sid,
                "harness": harness,
                "session_cache": tally.to_wire(),
                "branch_cache": branch.to_wire() if branch is not None else None,
            }
        )
    monkeypatch.setattr(daemons, "list_daemons", lambda: records)
    reading = _read(_FakeClient(tmp_path, {"sessions": roster, "edges": []}))
    expected = {sid: shown for sid, _, _, _, shown in sources}
    for table in (hub._session_table(reading), hub._daemon_table(reading), hub._children_table(reading)):
        column = table.titles.index("CACHE") - 1
        assert {item.value: cells[column] for item, cells in zip(table.items, table.cells, strict=True)} == expected
    for rows in (reading.peers, reading.daemons):
        coverage = {row.session_id: hub._row_cache_coverage(row) for row in rows}
        assert "Vendor thread totals" in coverage["codex"]
        assert "1 of 2 tracked turns measured" in coverage["claude"]
        assert "No vendor cache measurement" in coverage["agy"]


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_daemon_usage_marks_a_saved_context_and_explains_the_source(tmp_path, monkeypatch, tab):
    from zettcode.sdk import daemons
    from zettcode.sdk.types import SavedSessionUsage
    from zettcode.tui.testing import Harness

    session_id = "0195a2be-9ea0-7001-8000-abcdef000001"
    record = _daemon_info(session_id, "idle", str(tmp_path), "builder", parent_session_id="self-1")
    record.context_window, record.compaction_max_tokens = 100_000, 80_000
    monkeypatch.setattr(daemons, "list_daemons", lambda: [record])
    client = _FakeClient(tmp_path)

    async def saved_usage(targets):
        assert targets == ((str(tmp_path), session_id),)
        return {targets[0]: SavedSessionUsage("m", 25000, 100000, False, True)}

    client.sessions.saved_usage = saved_usage
    reading = _read(client)
    opened = HubPage(reading, on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=120, height=32)
    assert "25.0% (25.0k)*" in drive.text()
    assert "0.00%*" not in drive.text()
    cells = opened.table.cells[0]
    assert cells[opened.table.titles.index("CACHE") - 1] == NEVER, "CACHE is never filled by the saved index"
    assert "→" not in cells[opened.table.titles.index("CTX") - 1]
    assert drive.write("i")
    text = drive.text()
    assert "Last saved context snapshot (not a live reading)" in text
    assert "Freshness cannot be verified" not in text
    assert "No status-line cache counters reported" in text
    assert "Saved session cache tally" not in text
    assert "80% (80,000 tokens)" in text


def test_row_details_read_the_rows_own_workspace_when_two_share_a_session_id(tmp_path, monkeypatch):
    from zettcode.sdk import daemons
    from zettcode.sdk.types import SavedSessionUsage
    from zettcode.tui.testing import Harness

    session_id = "0195a2be-9ea0-7001-8000-abcdef000001"
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    records = [
        _daemon_info(session_id, "dead", str(first), "one", wrote=NOW - 10),
        _daemon_info(session_id, "dead", str(second), "two", wrote=NOW - 20),
    ]
    monkeypatch.setattr(daemons, "list_daemons", lambda: records)
    client = _FakeClient(tmp_path)

    async def saved_usage(targets):
        return {
            (str(first), session_id): SavedSessionUsage("m", 25000, 100000, False, True),
            (str(second), session_id): SavedSessionUsage("m", 9000, 100000, False, True),
        }

    client.sessions.saved_usage = saved_usage
    reading = _read(client)
    opened = HubPage(reading, on_close=lambda: None)
    opened._show(DAEMONS)
    second_row = next(index for index, row in enumerate(opened.table.daemon_rows) if row.workspace == str(second))
    opened.list.selected = second_row
    assert opened._daemon().workspace == str(second)
    drive = Harness(opened, width=40, height=30)
    assert drive.write("i")
    seen = set(drive.text().splitlines())
    for _ in range(40):
        drive.press("down")
        seen.update(drive.text().splitlines())
    assert any("(9.0k)" in line for line in seen), "this row's own reading is shown"
    assert not any("(25.0k)" in line for line in seen), "the other workspace's reading is not shown"


def test_a_real_saved_index_reaches_a_daemon_row_and_its_details(tmp_path, monkeypatch):
    """The whole read path with no stand-in between the store and the page: layout, index, projection, render."""
    import os

    from zettcode.engine.storage.layout import OWNER_FILE, workspace_key
    from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, SessionMetadata
    from zettcode.engine.storage.records import STORE_FILE
    from zettcode.sdk import daemons
    from zettcode.sdk.saved_usage import read_saved_usage
    from zettcode.tui.testing import Harness

    session_id = "0195a2be-9ea0-7001-8000-abcdef000001"
    root, project = tmp_path / "store", tmp_path / "project"
    project.mkdir()
    folder = root / workspace_key(project)
    (folder / session_id).mkdir(parents=True)
    (folder / OWNER_FILE).write_text(f"{project}\n", encoding="utf-8")
    conversation = folder / session_id / STORE_FILE
    # The conversation is never parsed by this path, so it only has to be a stamp the metadata can name.
    conversation.write_text("{}", encoding="utf-8")
    stamp = conversation.stat()
    (folder / session_id / SESSION_METADATA_FILE).write_text(
        SessionMetadata(
            session_id=session_id,
            created_at=at(0),
            updated_at=at(0),
            model="m",
            context_tokens=25_000,
            context_window=100_000,
            cache_hit_rate=0.99,
            session_cache=SessionCache(40, 200, 1, 2, True),
            context_revision=(stamp.st_mtime_ns, stamp.st_size),
        ).model_dump_json(),
        encoding="utf-8",
    )
    os.utime(conversation, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    record = _daemon_info(session_id, "dead", str(project), "builder")
    monkeypatch.setattr(daemons, "list_daemons", lambda: [record])
    client = _FakeClient(project)

    async def saved_usage(targets):
        return await asyncio.to_thread(read_saved_usage, root, targets)

    client.sessions.saved_usage = saved_usage
    reading = _read(client)
    assert reading.daemons[0].saved_context == (25_000, 100_000)
    assert reading.daemons[0].branch_cache is None, "the saved lifetime tally is not the CACHE column"
    opened = HubPage(reading, on_close=lambda: None)
    opened._show(DAEMONS)
    drive = Harness(opened, width=120, height=32)
    assert "25.0% (25.0k)*" in drive.text()
    cells = opened.table.cells[0]
    assert cells[opened.table.titles.index("CACHE") - 1] == NEVER, "a lifetime tally in the index is not shown as CACHE"
    assert drive.write("i")
    text = drive.text()
    assert "Last saved context snapshot (not a live reading)" in text
    assert "No status-line cache counters reported" in text
    assert "40 of 200" not in text


@pytest.mark.parametrize(
    ("model", "window", "count", "stale", "reason"),
    [
        ("other", 100_000, 25000, False, "different model"),
        ("m", 200_000, 25000, False, "different model or context window"),
        (None, 100_000, 25000, False, "model not known"),
        ("m", None, 25000, False, "No complete context reading"),
        ("m", 100_000, None, False, "No complete context reading"),
        ("m", 100_000, 25000, True, "Conversation changed"),
    ],
)
def test_saved_context_requires_a_compatible_fresh_pair_and_never_fills_cache(
    tmp_path, model, window, count, stale, reason
):
    from zettcode.commands.hub import _with_saved_usage
    from zettcode.sdk.types import SavedSessionUsage

    client = _FakeClient(tmp_path)
    daemon = Daemon(
        "0195a2be-9ea0-7001-8000-abcdef000001", "builder", "idle", "m", str(tmp_path), context_window=100_000
    )

    async def saved_usage(targets):
        return {targets[0]: SavedSessionUsage(model, count, window, stale)}

    client.sessions.saved_usage = saved_usage
    (row,) = asyncio.run(_with_saved_usage(client, (daemon,)))
    assert row.saved_context is None and reason in row.context_source
    assert row.branch_cache is None, "nothing about CACHE is taken from the saved index"


def test_an_older_saved_context_is_shown_with_its_freshness_called_unproven(tmp_path):
    from zettcode.commands.hub import _with_saved_usage
    from zettcode.sdk.types import SavedSessionUsage

    client = _FakeClient(tmp_path)
    daemon = Daemon(
        "0195a2be-9ea0-7001-8000-abcdef000001", "builder", "idle", "m", str(tmp_path), context_window=100_000
    )

    async def saved_usage(targets):
        # Written before a conversation revision was recorded, and not known to be stale.
        return {targets[0]: SavedSessionUsage("m", 25000, 100000, False, False)}

    client.sessions.saved_usage = saved_usage
    (row,) = asyncio.run(_with_saved_usage(client, (daemon,)))
    assert row.saved_context == (25000, 100000)
    assert "Last saved context snapshot (not a live reading)" in row.context_source
    assert "Freshness cannot be verified" in row.context_source


def test_daemon_usage_prefers_reports_and_skips_external_short_and_excess_lookups(tmp_path, monkeypatch):
    from zettcode.commands import hub
    from zettcode.sdk.types import SavedSessionUsage

    client = _FakeClient(tmp_path)
    baseline = Daemon("0195a2be-9ea0-7001-8000-abcdef000001", "builder", "idle", "m", str(tmp_path))
    complete = dataclasses.replace(
        baseline,
        session_id=baseline.session_id[:-1] + "2",
        context_tokens=7000,
        branch_cache=BranchCache(0, 100, 1),
    )
    external = dataclasses.replace(baseline, session_id=baseline.session_id[:-1] + "3", harness="codex")
    short = dataclasses.replace(baseline, session_id=baseline.session_id[:8])
    excess = dataclasses.replace(baseline, session_id=baseline.session_id[:-1] + "4")
    legacy = dataclasses.replace(baseline, session_id=baseline.session_id[:-1] + "5")
    # A reported count is the record's own reading: the saved pair is not consulted for it.
    reported_count = dataclasses.replace(baseline, context_tokens=7000)
    tally_only = dataclasses.replace(baseline, branch_cache=BranchCache(0, 100, 1))
    monkeypatch.setattr(hub, "SAVED_USAGE_LIMIT", 2)

    async def saved_usage(targets):
        assert targets == ((str(tmp_path), baseline.session_id), (str(tmp_path), legacy.session_id))
        return {
            targets[0]: SavedSessionUsage("m", 25000, 100000, False),
            targets[1]: SavedSessionUsage(None, None, None, False),
        }

    client.sessions.saved_usage = saved_usage
    rows = asyncio.run(
        hub._with_saved_usage(client, (reported_count, complete, external, short, tally_only, legacy, excess))
    )
    count_row, complete_row, external_row, short_row, tally_row, legacy_row, excess_row = rows
    assert count_row.context_tokens == 7000 and count_row.context_window is count_row.saved_context is None
    assert complete_row is complete
    assert "external harness" in external_row.context_source
    assert "full session ID" in short_row.context_source
    assert tally_row.branch_cache == BranchCache(0, 100, 1), "a reported branch snapshot is untouched"
    assert tally_row.saved_context == (25000, 100000)
    assert "No complete context reading" in legacy_row.context_source
    assert "lookup limit" in excess_row.context_source


@pytest.mark.parametrize("external_in_same_workspace", [False, True])
@pytest.mark.parametrize("windows_stat", [False, True], ids=["native-stat", "windows-stat"])
async def test_legacy_branch_cache_matches_the_statusline_after_resume_and_rewind(
    tmp_path, monkeypatch, external_in_same_workspace, windows_stat
):
    from zett_agent.messages import AssistantMessage, UserMessage
    from zett_agent.model import ModelUsage

    from sdk_helpers import ScriptedModel, config_for, wire
    from zettcode.commands import hub
    from zettcode.engine.storage import SessionStore
    from zettcode.engine.storage.metadata import SESSION_METADATA_FILE
    from zettcode.presenters.statusline import usage_parts
    from zettcode.sdk import Client, daemons

    config = config_for(tmp_path)
    store = SessionStore(config.store, config.workspace)
    session_id = "legacy-test"
    await store.append(session_id, "old", UserMessage(content="before the tally existed"))
    first = await store.append(
        session_id,
        "old",
        AssistantMessage(content="old reply"),
        usage=ModelUsage(input_tokens=100, cache_read_tokens=50),
    )
    metadata = store.session_dir(session_id) / SESSION_METADATA_FILE
    metadata.unlink()  # A pre-index native conversation, not a #453 tally.
    transcript = store.session_path(session_id)
    if windows_stat:
        import os

        from zettcode.engine.storage import index_io

        original_fstat = os.fstat
        identity = os.stat(transcript)

        def windows_fstat(fd):
            result = original_fstat(fd)
            if not os.path.samestat(identity, result):
                return result
            # CPython 3.14+ returns change time on the fd but creation time by path on Windows.
            fields = list(result)
            fields[9] += 1
            return os.stat_result(
                fields, {"st_mtime_ns": result.st_mtime_ns, "st_ctime_ns": result.st_ctime_ns + 1_000_000_000}
            )

        monkeypatch.setattr(index_io, "_WINDOWS", True)
        monkeypatch.setattr(os, "fstat", windows_fstat)
        crlf = transcript.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        transcript.write_bytes(crlf)
    original = transcript.read_bytes()
    unrelated_workspace = config.workspace if external_in_same_workspace else tmp_path / "other-workspace"
    foreign = _daemon_info(session_id, "dead", str(unrelated_workspace), "unrelated")
    foreign.branch_cache = BranchCache(100, 100, 1)
    if external_in_same_workspace:
        foreign.harness = "agy"
    monkeypatch.setattr(daemons, "list_daemons", lambda: [foreign])
    provider = wire(
        monkeypatch, ScriptedModel("modern reply", usage=ModelUsage(input_tokens=300, cache_read_tokens=50))
    )
    parsed = []
    read = SessionStore.parse_branch_cache

    def parse(*args):
        parsed.append(args[0])
        return read(*args)

    monkeypatch.setattr(SessionStore, "parse_branch_cache", staticmethod(parse))
    async with Client(config=config) as client:
        command = HubCommand()
        history = await command._read(client)
        assert parsed == [], "opening on Graph does not parse the stored conversation's branch"
        started = []
        page = HubPage(history, on_close=lambda: None, on_start=started.append)
        page._show(HISTORY)
        assert "50.00%" not in _rendered(page, 140, 12)[5], "the History row waits for its branch counters"
        await command._history(page, client)
        assert "50.00%" in _rendered(page, 140, 12)[5]
        assert parsed == [transcript]
        assert page._daemon().workspace == str(config.workspace)
        assert history.daemons[0].activity == foreign.updated_at
        page.capture_event(_key("enter"), None)
        assert not started and "another daemon record uses this session ID" in page.data.note
        refreshed = await command._reading(page, client)
        assert refreshed.stored[0].branch_cache == BranchCache(50, 100, 1)
        assert parsed == [transcript], "a refresh reuses the branch reader's parsed snapshot"
        assert transcript.read_bytes() == original and not metadata.exists()

        await client.sessions.open(session_id)

        def check(rate):
            assert usage_parts(client.usage)["cache"] == f"{rate:.1%} cached"
            peer = Peer("resumed", "", "idle", str(config.workspace), branch_cache=client.branch_cache)
            opened = HubPage(data(peers=(peer,)), on_close=lambda: None)
            opened._show(SESSIONS)
            assert f"{rate:.2%}" in _rendered(opened, 140, 12)[5]

        check(0.5)
        await client.prompt("continue the same branch")
        check(0.25)
        assert client.session_cache.rate == 1 / 6  # The older lifetime reading is deliberately different.
        assert await client.session.rewind(first)
        check(0.5)
        provider.usage = ModelUsage(input_tokens=500, cache_reported=False)
        await client.session.ask("side question with unreported cache")
        assert "cache" not in usage_parts(client.usage)
        assert hub._cache_cell(client.branch_cache) == NEVER


def test_history_reads_the_stored_branch_counters_only_when_its_tab_is_first_shown(tmp_path, daemons_on_disk):
    from zettcode.commands import hub

    class RecordingSessions(_FakeSessions):
        def __init__(self, ids: list[str]) -> None:
            super().__init__(ids)
            self.branch_calls: list[tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = []

        async def saved_branch_cache(self, history, daemons):
            self.branch_calls.append((tuple(history), tuple(daemons)))
            return ({"old-9": BranchCache(75, 100, 1)} if history else {}), {}

    client = _FakeClient(tmp_path)
    sessions = RecordingSessions(["self-1", "p-1", "old-9", "run-1"])
    client.sessions = sessions
    command = HubCommand()

    async def scenario() -> None:
        reading = await command._read(client)
        assert sessions.branch_calls and all(history == () for history, _ in sessions.branch_calls)
        assert reading.stored and all(row.branch_cache is None for row in reading.stored)
        pending: list = []
        page = HubPage(
            reading,
            on_close=lambda: None,
            on_history=lambda: pending.append(asyncio.ensure_future(command._history(page, client))),
        )
        for tab in (GRAPH, SESSIONS, DAEMONS, CHILDREN):
            page._show(tab)
            calls = len(sessions.branch_calls)
            await command._reading(page, client)
            assert all(history == () for history, _ in sessions.branch_calls[calls:]), TABS[tab]
        assert not pending, "no non-History tab asks for the stored branch counters"

        page._show(HISTORY)
        assert len(pending) == 1
        await pending[0]
        assert sessions.branch_calls[-1] == (("old-9",), ())
        stored = {row.session_id: row for row in page.data.stored}
        assert stored["old-9"].branch_cache == BranchCache(75, 100, 1) and page.data.history_cached
        table = hub._history_table(page.data)
        assert table.cells[0][table.titles.index("CACHE") - 1] == "75.00%"

        calls = len(sessions.branch_calls)
        refreshed = await command._reading(page, client)
        assert any(history == ("old-9",) for history, _ in sessions.branch_calls[calls:]), (
            "a refresh while History is in front reads its counters"
        )
        assert refreshed.stored[0].branch_cache == BranchCache(75, 100, 1)

        page._show(GRAPH)
        calls = len(sessions.branch_calls)
        graph_data = await command._reading(page, client)
        assert all(history == () for history, _ in sessions.branch_calls[calls:])
        assert page.set_data(graph_data)
        kept = next(row for row in page.data.stored if row.session_id == "old-9")
        assert kept.branch_cache == BranchCache(75, 100, 1), "leaving History keeps what it already showed"

    asyncio.run(scenario())


def test_a_late_history_read_does_not_replace_a_newer_reading(tmp_path):
    class SlowSessions(_FakeSessions):
        def __init__(self, ids: list[str]) -> None:
            super().__init__(ids)
            self.entered = asyncio.Event()
            self.gate = asyncio.Event()

        async def saved_branch_cache(self, history, daemons):
            if history:
                self.entered.set()
                await self.gate.wait()
                return {"old-9": BranchCache(1, 100, 1)}, {}
            return {}, {}

    client = _FakeClient(tmp_path)
    sessions = SlowSessions(["self-1", "p-1", "old-9", "run-1"])
    client.sessions = sessions
    command = HubCommand()

    async def scenario() -> None:
        reading = await command._read(client)
        page = HubPage(reading, on_close=lambda: None)
        page._show(HISTORY)
        task = asyncio.ensure_future(command._history(page, client))
        await sessions.entered.wait()
        newer = dataclasses.replace(
            reading,
            read_at=reading.read_at + 1,
            history_cached=True,
            stored=tuple(
                dataclasses.replace(
                    row,
                    branch_cache=BranchCache(75, 100, 1) if row.session_id == "old-9" else row.branch_cache,
                    cache_note="Saved selected conversation branch" if row.session_id == "old-9" else row.cache_note,
                )
                for row in reading.stored
            ),
        )
        assert page.set_data(newer)
        sessions.gate.set()
        await task
        row = next(row for row in page.data.stored if row.session_id == "old-9")
        assert row.branch_cache == BranchCache(75, 100, 1) and page.data.history_cached

    asyncio.run(scenario())


def test_a_history_read_survives_the_one_second_clock_ticking(tmp_path):
    class SlowSessions(_FakeSessions):
        def __init__(self, ids: list[str]) -> None:
            super().__init__(ids)
            self.entered = asyncio.Event()
            self.gate = asyncio.Event()

        async def saved_branch_cache(self, history, daemons):
            if history:
                self.entered.set()
                await self.gate.wait()
                return {"old-9": BranchCache(75, 100, 1)}, {}
            return {}, {}

    client = _FakeClient(tmp_path)
    sessions = SlowSessions(["self-1", "p-1", "old-9", "run-1"])
    client.sessions = sessions
    command = HubCommand()

    async def scenario() -> None:
        reading = await command._read(client)
        page = HubPage(reading, on_close=lambda: None)
        page._show(HISTORY)
        task = asyncio.ensure_future(command._history(page, client))
        await sessions.entered.wait()
        page.data = dataclasses.replace(page.data, now=page.data.now + 1)
        sessions.gate.set()
        await task
        stored = {row.session_id: row for row in page.data.stored}
        assert page.data.history_cached and stored["old-9"].branch_cache == BranchCache(75, 100, 1)

    asyncio.run(scenario())


def test_history_fallback_ids_use_shortest_visible_unique_prefix_or_tail():
    ids = (
        "0195a2be-9ea0-7001-8000-abcdef000001",
        "0195a2be-9ea0-7002-8000-abcdef000002",
        "0195a2be-9ea0-7003-8000-abcdef000003",
        "0195a2be-9ea0-7003-8000-abcdef000004",
    )
    opened = HubPage(data(stored=tuple(Daemon(sid, "", "offline") for sid in ids)), on_close=lambda: None)
    opened._show(HISTORY)
    _rendered(opened, 150, 12)
    labels = [item.label for item in opened._column_view().items]
    assert labels[:2] == [value[:18] for value in ids[:2]]
    assert all(label.startswith("…") for label in labels[2:])
    assert len(set(labels)) == len(ids)
    _rendered(opened, 37, 12)
    labels = [item.label for item in opened._column_view().items]
    assert len(set(labels)) == len(ids) and all(label.startswith("…") for label in labels)
    name_width = opened._column_view().name
    opened._set_query(labels[-1])
    assert [item.value for item in opened.list.items] == [ids[-1]]
    assert opened.list.current.label == ids[-1], "only the projection abbreviates the actionable row"
    view = opened._column_view()
    assert view.name == name_width and [item.label for item in view.items] == [labels[-1]]
    opened._set_query(ids[-1])
    assert opened.list.current.value == ids[-1]


def test_a_long_title_is_cut_so_the_other_columns_keep_their_room():
    opened = HubPage(
        data(
            daemons=(
                Daemon(
                    "d-1",
                    "watcher",
                    "idle",
                    model="the-model",
                    workspace="/work",
                    title="a very long title " * 10,
                ),
            )
        ),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)

    for width in (99, 119):
        rows = _rendered(opened, width, 24)
        assert rows[5].index("the-model") == _cell_at(opened, "MODEL")
        if width == 119:
            assert rows[5].index("/work") == _cell_at(opened, "WORKSPACE")
        else:
            assert "[/] cols" in rows[-1] and "HARNESS" not in rows[3]
        assert "\u2026" in rows[5]

    assert opened.table.widths[opened.table.titles.index("TITLE") - 1] == TABLE_TITLE_WIDTH
    for width in (40, 60):
        rows = _rendered(opened, width, 24)
        assert "NAME" in rows[3] and "STATE" in rows[3], "the first columns survive a narrow page"
        assert "[/] cols" in rows[-1] and "WORKSPACE" not in rows[3]


def test_narrow_hub_scrolls_columns_without_moving_the_mark_or_switching_tabs():
    from zettcode.tui.testing import Harness

    opened = HubPage(
        data(
            daemons=(
                Daemon(
                    "id",
                    "很长的名称" * 12,
                    "idle",
                    workspace="/work/末尾",
                    model="test-model",
                    branch_cache=BranchCache(100, 100, 1),
                ),
            )
        ),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)
    drive = Harness(app=TuiApp(opened, width=48, height=12))
    initial = drive.text().splitlines()
    assert "Daemons" in initial[1]
    assert "NAME" in initial[3] and "STATE" in initial[3] and "[/] cols" in initial[-1]
    mark = opened.list.current
    assert drive.press("f", alt=True)  # ESC f is Option+Right in some macOS terminals.
    assert "STATE" not in drive.text().splitlines()[3]
    assert drive.press("b", alt=True)
    assert "STATE" in drive.text().splitlines()[3]
    saw_cache = False
    for _ in range(12):
        drive.write("]")
        rows = drive.text().splitlines()
        saw_cache |= "CACHE" in rows[3] and "100.00%" in rows[5]
    assert saw_cache, "horizontal movement reveals the complete cache reading"
    assert "WORKSPACE" in rows[3] and "/work/末尾" in rows[5]
    assert "很长" in rows[5] and opened.tab == DAEMONS and opened.list.current is mark
    drive.press("right")
    drive.press("left")
    assert "WORKSPACE" in drive.text().splitlines()[3], "each tab remembers its position"
    for _ in range(12):
        drive.press("alt_left")
    assert "STATE" in drive.text().splitlines()[3]


@pytest.mark.parametrize("width", [34, 110])
def test_short_names_reserve_the_same_columns_as_the_name_heading(width):
    opened = HubPage(
        data(peers=(Peer("名", "first", "idle", "/work"), Peer("a", "second", "idle", "/work"))),
        on_close=lambda: None,
    )
    opened._show(SESSIONS)

    rows = _rendered(opened, width, 12)
    assert rows[3].index("STATE") == rows[5].index("○") == rows[6].index("○") == rows[3].index("NAME") + 6


@pytest.mark.parametrize("tab", [SESSIONS, DAEMONS, CHILDREN, HISTORY])
def test_marked_row_details_wrap_full_fields_and_return_to_the_same_row(tab):
    from zettcode.tui.testing import Harness

    name, title, workspace = "名称" * 25, "*literal-title*" * 8, "/work/" + "long-directory/" * 10 + "末尾"
    cache = BranchCache(0, 500, 2)
    peer = Peer(name, title, "idle", workspace, session_id="marked", branch_cache=cache)
    daemon = Daemon(
        "marked", name, "dead", workspace=workspace, title=title, parent_session_id="me", branch_cache=cache
    )
    actions = []
    opened = HubPage(
        data(peers=(Peer("other", "", "idle", ""), peer), daemons=(daemon,), stored=(daemon,), me_id="me"),
        on_close=lambda: None,
        on_start=actions.append,
    )
    opened._show(tab)
    opened._set_query("literal-title")
    mark = opened.list.current
    drive = Harness(opened, width=35, height=10)
    before = drive.render()
    assert before.lines[-1].lstrip().startswith("i details") and "Tab" in before.lines[-1]
    assert any(span.text == "i" and span.style.bold for span in before.styled[-1])
    assert drive.write("]")
    columns = opened._columns[tab]
    assert columns > 0
    assert not drive.write("v")
    assert drive.write("i")
    first = drive.render()
    assert "Row details" in first.text
    assert any(span.text == "Identity" and span.style.bold for row in first.styled for span in row)
    assert any(span.text.strip() == "Name" and not span.style.bold for row in first.styled for span in row)

    drive.resize(23, 10)  # the labels stack above the values on a narrower terminal
    seen = set(drive.text().splitlines())
    for _ in range(80):
        drive.press("down")
        seen.update(drive.text().splitlines())
    assert {"  Activity", "  Model & usage", "  Cache", "  0.00%", "  Session ID", "  marked"} <= seen
    assert any("*literal-title*" in line for line in seen), "show the title literally, not as Markdown"
    assert any("末尾" in line for line in seen), "the end of the oversized path can be read"
    assert any("Cache-read tokens" in line for line in seen)
    assert "  Cache coverage" in seen
    assert any("0 of 500 input" in line for line in seen)
    assert any("2 recorded model" in line for line in seen)
    drive.press("enter")
    assert not actions
    assert drive.press("escape")
    assert drive.focused_widget() is opened.list
    assert opened.tab == tab and opened.list.current is mark
    assert opened._columns[tab] == columns and opened.queries[tab] == "literal-title"


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_row_details_give_the_effort_its_own_line_and_the_model_alone(tab):
    from zettcode.tui.testing import Harness

    launched = Daemon(
        "marked",
        "builder",
        "idle",
        model="gpt-6.2-sol",
        effort="high",
        workspace="/work",
        title="t",
        parent_session_id="me",
        activity=NOW - 60,
    )
    quiet = Daemon(
        "other",
        "reader",
        "dead",
        workspace="/work",
        title="t",
        parent_session_id="me",
        activity=NOW - 120,
    )
    opened = HubPage(data(daemons=(launched, quiet), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=24)

    assert drive.write("i")
    lines = drive.text().splitlines()
    assert ["Model", "gpt-6.2-sol"] in (line.split() for line in lines), "the model keeps its line to itself"
    assert ["Effort", "high"] in (line.split() for line in lines)
    assert "gpt-6.2-sol · high" not in drive.text(), "the table's packed cell is not what the details say"

    assert drive.press("escape")
    assert drive.press("down")
    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Model", "no", "model"] in rows, "a record with no model says what the table says"
    assert ["Effort", NEVER] in rows, "a record with no level says so"


@pytest.mark.parametrize("tab", [SESSIONS, HISTORY])
def test_a_session_row_details_has_no_effort_line(tab):
    """Only a daemon record reports a level; a running session and a stored one have no line for one."""
    from zettcode.tui.testing import Harness

    peer = Peer("marked", "t", "idle", "/work", session_id="marked", model="m")
    stored = Daemon("marked", "old", "offline", model="m", effort="high", workspace="/work", title="t")
    opened = HubPage(data(peers=(peer,), stored=(stored,)), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=24)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Model", "m"] in rows
    assert not any(row[:1] == ["Effort"] for row in rows), "no record, no level"


#: One literal level per harness that reports one, paired with that harness: the details never map one harness's words
#: onto another's, so a mapping regression would change the pair and fail here. ZettCode's four levels, a Claude Code
#: mode, and Codex's two sandbox modes.
_REPORTED_PERMISSIONS = (
    ("zettcode", "deny"),
    ("zettcode", "ask"),
    ("zettcode", "safe"),
    ("zettcode", "full"),
    ("claude-code", "acceptEdits"),
    ("codex", "read-only"),
    ("codex", "workspace-write"),
)


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
@pytest.mark.parametrize(("harness", "permission"), _REPORTED_PERMISSIONS)
def test_daemon_row_details_show_the_permission_the_record_reports(tab, harness, permission):
    """The value is written as the record says it, in its harness's own words: never mapped, never capitalised."""
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "marked",
        "builder",
        "idle",
        workspace="/work",
        title="t",
        parent_session_id="me",
        harness=harness,
        permission=permission,
    )
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=24)

    assert drive.write("i")
    lines = drive.text().splitlines()
    rows = [line.split() for line in lines]
    assert ["Permission", permission] in rows, "the reported level stands on its own line, in the record's own words"
    # It is the last line of Identity: after Session ID, and before the Activity group it does not belong to.
    starts = {
        name: next(index for index, line in enumerate(lines) if line.strip().startswith(name))
        for name in ("Session ID", "Permission", "Activity")
    }
    assert starts["Session ID"] < starts["Permission"] < starts["Activity"]
    # A two-column row keeps its value in the one column every other label's value starts in.
    column = next(line for line in lines if line.strip().startswith("Session ID")).index("marked")
    assert next(line for line in lines if line.strip().startswith("Permission")).index(permission) == column

    drive.resize(23, 24)  # the labels stack above their values on a narrow terminal
    stacked = drive.text().splitlines()
    label = next(index for index, line in enumerate(stacked) if line.strip() == "Permission")
    assert stacked[label + 1].strip() == permission, "stacked, the level is the line under its label"


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_daemon_row_details_omit_agy_fixed_auto_mode(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon("marked", "builder", "idle", parent_session_id="me", harness="agy", permission="auto")
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=24)

    assert drive.write("i")
    assert "Session ID" in drive.text()
    assert all(not line.strip().startswith("Permission") for line in drive.text().splitlines())


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_daemon_row_details_say_not_reported_when_the_record_has_no_permission(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon("marked", "builder", "idle", workspace="/work", title="t", parent_session_id="me")
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=24)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Permission", "Not", "reported"] in rows, "a record that never reported one says so, and guesses nothing"
    assert ["Permission", NEVER] not in rows, "an unreported level is said in words, not left as the missing-value mark"


@pytest.mark.parametrize("tab", [SESSIONS, HISTORY])
def test_session_and_history_row_details_have_no_permission_line(tab):
    """The broker and the stored history report no permission, so neither tab grows a line for one."""
    from zettcode.tui.testing import Harness

    peer = Peer("marked", "t", "idle", "/work", session_id="marked", model="m")
    # Even a stored record that carries a level says nothing here: the History tab reads a conversation, not a daemon.
    stored = Daemon("marked", "old", "offline", model="m", workspace="/work", title="t", permission="safe")
    opened = HubPage(data(peers=(peer,), stored=(stored,)), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=24)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Model", "m"] in rows
    assert not any(row[:1] == ["Permission"] for row in rows), "no report, no line"
    assert "safe" not in drive.text()

    drive.resize(23, 24)  # nor does a stacked label appear where the terminal is narrow
    assert "Permission" not in (line.strip() for line in drive.text().splitlines())
    assert "safe" not in drive.text()


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_daemon_row_details_show_tokens_speed_and_model_calls(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "marked",
        "builder",
        "working",
        workspace="/work",
        title="t",
        parent_session_id="me",
        input_tokens=12_300,
        output_tokens=4_500,
        output_rate=62.0,
        requests=7,
    )
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=50)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Tokens", "12.3k", "in", "\u00b7", "4.5k", "out"] in rows
    assert ["Speed", "62", "tok/s"] in rows
    assert ["Model", "calls", "7"] in rows


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_external_harness_row_details_show_reported_speed_and_model_calls(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "external",
        "builder",
        "idle",
        workspace="/work",
        title="t",
        parent_session_id="me",
        harness="claude-code",
        input_tokens=12_300,
        output_tokens=4_500,
        output_rate=62.0,
        requests=3,
    )
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=50)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Tokens", "12.3k", "in", "\u00b7", "4.5k", "out"] in rows
    assert ["Speed", "62", "tok/s"] in rows
    assert ["Model", "calls", "3"] in rows


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_external_harness_without_speed_or_call_count_marks_them_unreported(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "external",
        "builder",
        "idle",
        workspace="/work",
        title="t",
        parent_session_id="me",
        harness="codex",
        input_tokens=12_300,
        output_tokens=4_500,
    )
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=50)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Tokens", "12.3k", "in", "\u00b7", "4.5k", "out"] in rows
    assert ["Speed", NEVER] in rows
    assert ["Model", "calls", NEVER] in rows


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_daemon_row_details_mark_unreported_usage_without_guessing(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon("marked", "builder", "idle", workspace="/work", title="t", parent_session_id="me")
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=50)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Tokens", NEVER] in rows
    assert ["Speed", NEVER] in rows
    assert ["Model", "calls", NEVER] in rows


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_daemon_row_details_show_a_reported_zero_model_call_count(tab):
    """A daemon that has made no model call reports 0; only an unreported count is the missing-value mark."""
    from zettcode.tui.testing import Harness

    daemon = Daemon("marked", "builder", "idle", parent_session_id="me", requests=0)
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=50)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Model", "calls", "0"] in rows


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
@pytest.mark.parametrize(
    ("sent", "made", "shown"),
    [(1_200, None, "1.2k in"), (None, 4_500, "4.5k out"), (0, 0, "0 in \u00b7 0 out")],
)
def test_daemon_row_details_show_only_the_token_sides_that_were_reported(tab, sent, made, shown):
    from zettcode.tui.testing import Harness

    daemon = Daemon("marked", "builder", "idle", parent_session_id="me", input_tokens=sent, output_tokens=made)
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=50)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    tokens_row = next(row for row in rows if row[:1] == ["Tokens"])
    assert tokens_row[1:] == shown.split()


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
@pytest.mark.parametrize(("rate", "shown"), [(None, NEVER), (0.5, NEVER), (4.25, "4.2 tok/s"), (12.6, "13 tok/s")])
def test_daemon_row_details_show_a_measured_speed_like_the_turn_stats_row(tab, rate, shown):
    from zettcode.tui.testing import Harness

    daemon = Daemon("marked", "builder", "idle", parent_session_id="me", output_rate=rate)
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=50)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Speed", *shown.split()] in rows


@pytest.mark.parametrize("tab", [SESSIONS, HISTORY])
def test_session_and_history_row_details_show_usage_and_speed(tab):
    """Sessions and History row details expose token totals, decode speed, and model calls."""
    from zettcode.tui.testing import Harness

    peer = Peer(
        "marked",
        "t",
        "idle",
        "/work",
        session_id="marked",
        model="m",
        input_tokens=8_400,
        output_tokens=2_100,
        output_rate=48.0,
        requests=5,
    )
    stored = Daemon(
        "marked",
        "old",
        "offline",
        model="m",
        workspace="/work",
        title="t",
        input_tokens=8_400,
        output_tokens=2_100,
        output_rate=48.0,
        requests=5,
    )
    opened = HubPage(data(peers=(peer,), stored=(stored,)), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=80, height=30)

    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Tokens", "8.4k", "in", "\u00b7", "2.1k", "out"] in rows
    assert ["Speed", "48", "tok/s"] in rows
    assert ["Model", "calls", "5"] in rows


async def test_read_populates_history_row_usage_and_speed_from_session_stats_info(tmp_path, monkeypatch):
    """_read(history=True) maps real SessionStatsInfo (.id + .tokens_per_second) onto History rows."""
    from zettcode.sdk import daemons
    from zettcode.sdk.types import SessionStatsInfo

    monkeypatch.setattr(daemons, "list_daemons", lambda: [])
    stat = SessionStatsInfo(
        id="old-9",
        entries=6,
        requests=4,
        input_tokens=18_000,
        output_tokens=2_400,
        timed_output_tokens=2_400,
        timed_duration_ns=40_000_000_000,  # 60 tok/s
    )
    client = _FakeClient(tmp_path)

    async def _session_stats(session_ids):
        assert "old-9" in list(session_ids)
        return (stat,)

    client.session_stats = _session_stats  # type: ignore[attr-defined]
    read = await HubCommand()._read(client, history=True)
    row = next(item for item in read.stored if item.session_id == "old-9")
    assert row.input_tokens == 18_000
    assert row.output_tokens == 2_400
    assert row.requests == 4
    assert row.output_rate == pytest.approx(60.0)

    # Opening History from an initial Graph read (without history=True) also populates ledger stats via _history().
    cmd = HubCommand()
    initial = await cmd._read(client, history=False)
    page = HubPage(initial, on_close=lambda: None)
    await cmd._history(page, client)
    loaded = next(item for item in page.data.stored if item.session_id == "old-9")
    assert loaded.input_tokens == 18_000
    assert loaded.output_tokens == 2_400
    assert loaded.requests == 4
    assert loaded.output_rate == pytest.approx(60.0)

    # Refreshing while on another tab (Graph) must preserve previously fetched History ledger stats.
    page._show(GRAPH)
    refreshed = await cmd._reading(page, client)
    page.set_data(refreshed)
    kept = next(item for item in page.data.stored if item.session_id == "old-9")
    assert kept.input_tokens == 18_000
    assert kept.output_tokens == 2_400
    assert kept.requests == 4
    assert kept.output_rate == pytest.approx(60.0)

    # Graph-first _read(history=False) hydrates ledger stats for offline sessions referenced by graph nodes.
    graph_client = _FakeClient(
        tmp_path,
        {
            "sessions": [{"session_id": "self-1", "handle": "main", "title": "Main", "status": "idle"}],
            "edges": [{"a": "self-1", "b": "old-9", "a_to_b": 1, "b_to_a": 0, "last": NOW}],
        },
    )
    graph_client.session_stats = _session_stats  # type: ignore[attr-defined]
    graph_read = await cmd._read(graph_client, history=False)
    graph_stored = next(item for item in graph_read.stored if item.session_id == "old-9")
    assert graph_stored.input_tokens == 18_000
    assert graph_stored.output_rate == pytest.approx(60.0)


def test_graph_node_details_show_usage_and_speed_for_daemons_and_stored_rows():
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "d-1",
        "reviewer",
        "working",
        workspace="/work",
        title="Review PR",
        input_tokens=12_300,
        output_tokens=4_500,
        output_rate=62.0,
        requests=7,
    )
    stored = Daemon(
        "s-old",
        "archived",
        "offline",
        workspace="/work",
        title="Old run",
        input_tokens=120,
        output_tokens=45,
        output_rate=24.0,
        requests=3,
    )
    opened = HubPage(
        data(
            peers=(),
            daemons=(daemon,),
            stored=(stored,),
            nodes=(Node("d-1", "reviewer", "working"), Node("s-old", "archived", "offline")),
        ),
        on_close=lambda: None,
    )
    drive = Harness(opened, width=90, height=50)
    drive.render()
    opened.selected = "d-1"
    assert drive.write("i")
    rows = [line.split() for line in drive.text().splitlines()]
    assert ["Tokens", "12.3k", "in", "\u00b7", "4.5k", "out"] in rows
    assert ["Speed", "62", "tok/s"] in rows
    assert ["Model", "calls", "7"] in rows
    assert drive.press("escape")

    opened.selected = "s-old"
    assert drive.write("i")
    stored_rows = [line.split() for line in drive.text().splitlines()]
    assert ["Tokens", "120", "in", "\u00b7", "45", "out"] in stored_rows
    assert ["Speed", "24", "tok/s"] in stored_rows
    assert ["Model", "calls", "3"] in stored_rows


def test_history_view_renders_compaction_summary_as_collapsible_row():
    from zettcode.app.agent.conversation.transcript import Transcript
    from zettcode.app.ui.widgets.history_view import _native
    from zettcode.plugin_api.entries import EntryKind, ThinkingEntry
    from zettcode.sdk.types import Message

    transcript = Transcript()
    _native(
        transcript,
        [
            Message("user", "first prompt"),
            Message("summary", "Summarized earlier context"),
            Message("assistant", "continuing work"),
        ],
    )
    assert any(
        e.kind is EntryKind.ANNOUNCEMENT and "Context compacted" in getattr(e, "text", "") for e in transcript.entries
    )
    compactions = [e for e in transcript.entries if isinstance(e, ThinkingEntry) and e.title == "Compacting"]
    assert len(compactions) == 1
    assert compactions[0].text == "Summarized earlier context"


@pytest.mark.parametrize("window", [None, 0, -1, 64_000, 32_000])
def test_daemon_context_with_no_larger_window_shows_only_the_count(window):
    opened = HubPage(
        data(daemons=(Daemon("id", "worker", "idle", context_tokens=64_000, context_window=window),)),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)

    rows = _rendered(opened, 110, 12)
    assert "64.0k" in rows[5]
    assert "%" not in rows[5]


def test_daemon_context_aligns_percent_and_token_counts_and_uptime_shows_days():
    opened = HubPage(
        data(
            daemons=(
                Daemon("one", "one", "idle", context_tokens=9_000, context_window=1_000_000, started_at=NOW - 861_600),
                Daemon("two", "two", "idle", context_tokens=267_600, context_window=1_000_000),
                Daemon("three", "three", "idle", context_tokens=60_000),
            ),
        ),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)
    first, second, count_only = _rendered(opened, 110, 12)[5:8]
    assert first.index("%") == second.index("%")
    assert first.index("(") == second.index("(")
    assert first.index("k") == second.index("k") == count_only.index("k")
    assert "9d 23h 20m" in first

    from zettcode.tui.testing import Harness

    drive = Harness(opened, width=20, height=12)
    drive.text()
    drive.write("]")
    assert "60.0k" in drive.text().splitlines()[7]
    drive.press("end")
    drive.write("i")
    context = False
    for _ in range(8):
        context |= "  Context\n  60.0k" in drive.text()
        drive.press("page_down")
    assert context


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_daemon_compaction_point_renders_in_place_and_survives_horizontal_scroll(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "native",
        "builder",
        "idle",
        model="model",
        workspace="/work",
        parent_session_id="me",
        context_tokens=270_900,
        context_window=1_000_000,
        compaction_max_tokens=800_000,
        branch_cache=BranchCache(13, 16, 1),
    )
    override = dataclasses.replace(daemon, session_id="override", label="review", compaction_max_tokens=455_000)
    legacy = dataclasses.replace(daemon, session_id="legacy", label="legacy", compaction_max_tokens=None)
    external = dataclasses.replace(
        daemon,
        session_id="codex",
        label="external",
        harness="codex",
        session_cache=SessionCache(13, 16, scope="thread"),
    )
    reading = data(daemons=(daemon, override, legacy, external), me_id="me")
    opened = HubPage(reading, on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=120, height=24)
    frame = drive.render()
    header = frame.lines[3]
    first, second, third, fourth = frame.lines[5:9]
    assert "CTX" in header and "CACHE" in header and "COMPACT" not in header
    assert "27.1% (270.9k) → 80%" in first and "27.1% (270.9k) → 45.5%" in second
    assert first.index("→") == second.index("→")
    assert "→" not in third and "→" not in fourth
    assert all("81.25%" in row for row in (first, second, third, fourth))
    limit = next(span for span in frame.styled[5] if "→ 80%" in span.text)
    assert limit.style.background == opened.theme.selection
    assert limit.style.foreground == opened.theme.accent_bright

    for tokens in (None, 9_000, 1_000_000):
        changed = dataclasses.replace(daemon, context_tokens=tokens)
        opened.set_data(dataclasses.replace(reading, daemons=(changed, override, legacy, external)))
        updated = drive.render().lines
        assert updated[3] == header
        assert updated[5].index("81.25%") == first.index("81.25%")
        if tokens is None:
            # Nothing is measured yet, so the threshold is a hint and not an arrow out of `—`.
            assert "— · compact at 80%" in updated[5] and "→" not in updated[5]
        else:
            assert updated[5].index("→") == first.index("→")
    opened.set_data(reading)

    # The hint uses spare room; it must not displace a column that would otherwise fit.
    drive.resize(50, 12)
    medium = drive.render().lines
    assert medium[3].split()[:4] == ["NAME", "STATE", "CTX", "CACHE"]
    assert "27.1% (270.9k)" in medium[5] and "81.25%" in medium[5]
    drive.resize(42, 12)
    medium = drive.render().lines
    assert medium[3].split()[:3] == ["NAME", "STATE", "CTX"] and "27.1% (270.9k)" in medium[5]

    drive.resize(38, 12)
    name = drive.render().lines[5].index("builder")
    assert drive.write("]")
    narrow = drive.render().lines
    assert narrow[5].index("builder") == name
    assert "27.1% (270.9k) → 80%" in narrow[5]
    assert "→" not in narrow[7]
    drive.resize(34, 12)
    compact = drive.render().lines
    assert "27.1% (270.9k)→80%" in compact[5]
    assert "→" not in compact[6], "do not display a truncated 45.5% as a different number"
    drive.resize(29, 12)
    tiny = drive.render().lines
    assert "27.1% (270.9k)" in tiny[5] and "→" not in tiny[5]
    assert opened.list.current.value == "native"

    drive.resize(100, 28)
    assert drive.write("i")
    detail = drive.text()
    assert "Auto-compact at  80% (800,000 tokens)" in detail and "→" not in detail
    assert drive.press("escape") and drive.press("down") and drive.write("i")
    assert "Auto-compact at  45.5% (455,000 tokens)" in drive.text()
    assert drive.press("escape") and drive.press("down") and drive.write("i")
    assert "Auto-compact at  Not reported" in drive.text()
    # An external harness has no threshold of ours to report, which is not the same as a missing one.
    assert drive.press("escape") and drive.press("down") and drive.write("i")
    assert f"Auto-compact at  {NEVER}" in drive.text()


def test_reported_threshold_does_not_hide_columns_before_first_usage():
    daemon = Daemon("id", "builder", "idle", context_window=1_000_000, branch_cache=BranchCache(13, 16, 1))
    opened = HubPage(data(daemons=(daemon,)), on_close=lambda: None)
    opened._show(DAEMONS)
    for width, columns in ((34, ["NAME", "STATE", "CTX"]), (42, ["NAME", "STATE", "CTX", "CACHE"])):
        for tokens in (None, 800_000):
            opened.set_data(data(daemons=(dataclasses.replace(daemon, compaction_max_tokens=tokens),)))
            rows = _rendered(opened, width, 12)
            assert rows[3].split()[: len(columns)] == columns
            assert NEVER in rows[5] and ("81.25%" in rows[5]) == ("CACHE" in columns)
            # The threshold hint is too long for these widths, so it is left out whole rather than cut.
            assert "compact" not in rows[5]


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_a_threshold_without_a_measurement_is_a_hint_and_not_an_arrow(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "native",
        "builder",
        "idle",
        model="model",
        parent_session_id="me",
        context_window=1_000_000,
        compaction_max_tokens=400_000,
        branch_cache=BranchCache(50, 100, 1),
    )
    legacy = dataclasses.replace(daemon, session_id="legacy", label="legacy", compaction_max_tokens=None)
    external = dataclasses.replace(
        daemon,
        session_id="codex",
        label="external",
        harness="codex",
        session_cache=SessionCache(50, 100, scope="thread"),
    )
    reading = data(daemons=(daemon, legacy, external), me_id="me")
    opened = HubPage(reading, on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=120, height=12)
    frame = drive.render()
    first, second, third = frame.lines[5:8]
    assert "— · compact at 40%" in first and "→" not in first
    cache = _cell_at(opened, "CACHE")
    assert first.index("50.00%") == second.index("50.00%") == third.index("50.00%")
    # The hint is the same information as the arrow, so it is painted like one.
    hint = next(span for span in frame.styled[5] if "compact at 40%" in span.text)
    assert hint.style.foreground == opened.theme.accent_bright
    # A legacy record and an external harness both show no threshold, and neither guesses one.
    assert "compact" not in second and "compact" not in third and "→" not in second

    opened.set_data(
        dataclasses.replace(reading, daemons=(dataclasses.replace(daemon, context_tokens=200_000), legacy, external))
    )
    assert "20.0% (200.0k) → 40%" in drive.render().lines[5]
    # The hint already reserved the measured slot, so the columns stay where they were when the first reading
    # lands: the reader sees a number appear, not the whole table shift right.
    assert _cell_at(opened, "CACHE") == cache

    opened.set_data(reading)
    for width in (34, 42, 50):
        drive.resize(width, 12)
        rows = drive.render().lines
        assert "CTX" in rows[3].split()
        assert NEVER in rows[5] and "compact" not in rows[5]


@pytest.mark.parametrize("tab", [DAEMONS, CHILDREN])
def test_titles_stay_centered_over_their_columns_when_narrow_or_scrolled(tab):
    from zettcode.tui.testing import Harness

    daemon = Daemon(
        "native",
        "builder",
        "idle",
        model="model",
        workspace="/work",
        parent_session_id="me",
        context_tokens=270_900,
        context_window=1_000_000,
        compaction_max_tokens=800_000,
        branch_cache=BranchCache(13, 16, 1),
    )
    opened = HubPage(data(daemons=(daemon,), me_id="me"), on_close=lambda: None)
    opened._show(tab)
    drive = Harness(opened, width=120, height=12)
    drive.render()

    def checked(rows: list[str]) -> None:
        view = opened._column_view()
        assert rows[3].index("NAME") == _title_at(opened, "NAME"), "the frozen NAME heads the names"
        assert rows[5].index("builder") == _cell_at(opened, "NAME"), "and the names themselves stay left"
        for index in range(view.first, view.last):
            title = view.table.titles[index + 1]
            assert rows[3].index(title) == _title_at(opened, title), title

    checked(drive.render().lines)
    for width in (80, 50, 42):
        drive.resize(width, 12)
        checked(drive.render().lines)

    drive.resize(50, 12)
    seen = set()
    for _ in range(6):
        drive.write("]")
        seen.add(opened._column_view().first)
        checked(drive.render().lines)
    assert len(seen) > 2, "the columns really moved under the titles"


def test_a_title_is_centered_in_its_whole_column_before_the_window_clips_it():
    from zettcode.tui.testing import Harness

    daemon = Daemon("id", "builder", "idle", context_tokens=270_900, context_window=1_000_000)
    opened = HubPage(data(daemons=(daemon,)), on_close=lambda: None)
    opened._show(DAEMONS)
    drive = Harness(opened, width=20, height=12)
    drive.render()
    drive.write("]")
    view = opened._column_view()
    assert (view.first, view.last) == (1, 2) and view.room < view.widths[1], "CTX alone, cut by the window"

    rows = drive.render().lines
    left = _cell_at(opened, "CTX")
    assert "27.1%" in rows[5][left:]


def test_table_projection_is_reused_until_table_width_or_offset_changes(monkeypatch):
    opened = page()
    opened._show(SESSIONS)
    project = opened._project_rows
    projections = []

    def count(*args):
        projections.append(args[:2])
        return project(*args)

    monkeypatch.setattr(opened, "_project_rows", count)
    _rendered(opened, 34, 12)
    first = opened._column_view()
    assert first.items is not opened.table.items and len(projections) == 1
    _rendered(opened, 34, 9)
    assert opened._column_view() is first and len(projections) == 1
    mark = opened.list.current
    assert opened.capture_event(MouseEvent(x=4, y=5, action=MouseAction.SCROLL_DOWN, shift=True), None)
    scrolled = opened._column_view()
    assert scrolled is not first and scrolled.first == 1 and len(projections) == 2
    assert opened.list.current is mark
    _rendered(opened, 35, 9)
    resized = opened._column_view()
    assert resized is not scrolled and len(projections) == 3
    opened._show(SESSIONS)
    assert opened._column_view() is not resized and len(projections) == 4


def test_a_note_does_not_overwrite_the_titles_and_the_graph_has_none():
    opened = page()
    opened.note("started abcdef12")
    opened._show(SESSIONS)

    rows = _rendered(opened, 110, 24)

    assert "started abcdef12" in rows[2] and "NAME" in rows[3]
    opened._show(GRAPH)
    assert "NAME" not in "\n".join(_rendered(opened, 110, 24))


def test_a_daemon_status_is_written_once_inside_the_state_column():
    opened = HubPage(
        data(daemons=(Daemon("a", "live", "working"), Daemon("b", "gone", "dead"), Daemon("c", "new", "starting"))),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)

    said = [item.description for item in opened.list.items]

    assert said[0].count("working") == 1
    assert said[1].count("offline") == 1 and "dead" not in said[1], "a stopped daemon is offline, said once"
    assert "idle (starting)" in said[2]


# -- a change that arrives from a task must reach the screen ------------------------------------------


def _mounted() -> tuple[HubPage, object]:
    from zettcode.tui.testing import Harness

    opened = HubPage(_graph_data(), on_close=lambda: None)
    harness = Harness(opened, width=110, height=32)
    harness.render()
    harness.app.scheduler.poll()  # the frame that was just drawn: nothing is pending now
    assert not harness.app.scheduler.pending
    return opened, harness


def test_a_note_written_by_a_task_asks_for_a_frame_or_it_stays_on_screen_until_the_next_key():
    """The bug: `r` showed "refreshing…", the read finished in 10 ms, and the screen kept the old line, because a task
    that changes the page is not an input event and nothing asked the loop for another frame."""
    opened, harness = _mounted()
    assert "refreshing" not in harness.text()

    opened.note("refreshing\u2026")  # what `r` writes, in the key handler

    assert harness.app.scheduler.pending, "the page asked the app for a frame"
    assert "refreshing\u2026" in harness.text()
    harness.app.scheduler.poll()

    opened.set_data(data())  # what the task writes when the read is done, with no key involved

    assert harness.app.scheduler.pending, "and again when the task finished, or the line above would stay"
    assert "refreshing" not in harness.text(), "the next frame no longer has it"


def test_a_reading_that_arrives_from_a_task_asks_for_a_frame():
    opened, harness = _mounted()

    opened.set_data(data(note="", nodes=(), links=()))

    assert harness.app.scheduler.pending


def test_the_page_off_screen_or_not_yet_mounted_can_still_be_changed_without_an_app():
    opened = page()

    opened.note("a note")
    opened.set_data(data())

    assert opened.app is None and opened.subtitle is None


def test_a_page_closed_while_a_task_is_reading_is_written_but_wakes_nothing():
    """The page keeps its `app` after it is closed, so closing is what has to say it is gone."""
    opened, harness = _mounted()
    command = HubCommand()
    command._page = opened
    closed: list[bool] = []

    class Host:
        def close_page(self) -> None:
            closed.append(True)

    command._closer(Host())()  # type: ignore[arg-type]
    assert opened.closed and command._page is None and closed == [True]
    assert opened.app is not None, "an unmounted page still has its app, which is why `closed` exists"

    opened.set_data(data())
    opened.note("started abcdef12")

    assert not harness.app.scheduler.pending, "nothing is asked of the loop for a page nobody sees"


def test_a_late_failure_does_not_land_on_the_page_that_was_opened_in_place_of_the_one_it_belongs_to():
    async def failing() -> None:
        raise RuntimeError("the daemon refused")

    async def scenario() -> tuple[HubPage, HubPage]:
        command = HubCommand()
        first, second = page(), page()
        command._page = first
        command._start(failing(), first)
        command._page = second  # the reader closed /hub and opened it again before the task ended
        for _ in range(10):
            await asyncio.sleep(0)
        return first, second

    first, second = asyncio.run(scenario())

    assert second.subtitle is None, "the new page is not told about the old one's failure"
    assert first.subtitle is None, "and the old one is not in front, so nothing is written there either"


def test_a_mark_that_a_refresh_leaves_on_the_cut_row_moves_to_the_last_session_before_it():
    five = tuple(Daemon(f"d{i}", f"daemon {i}", "offline") for i in range(5))
    opened = HubPage(data(stored=five, offline_cut=True), on_close=lambda: None)
    opened._show(HISTORY)
    opened.list.selected = 4
    opened.marks[HISTORY] = 4

    opened.set_data(data(stored=five[:4], offline_cut=True))  # 4 daemons and the cut row: index 4 is the words

    assert opened.list.items[-1].disabled
    assert opened.list.selected == 3, "the band is not drawn on the row nothing can act on"
    opened.capture_event(_key("enter"), None)
    assert "no daemon under the mark" not in (opened.subtitle or "")


# -- search ---------------------------------------------------------------------------------------------


def _text(value: str) -> object:
    from zettcode.tui import TextEvent

    return TextEvent(text=value)


def _typed(opened: HubPage, text: str) -> None:
    """What a terminal sends for each character of ``text``: a text event, not a named key."""
    for character in text:
        opened.capture_event(_text(character), None)


def _searchable() -> HubPage:
    peers = (
        Peer("review", "Reading the PR", "working", "/w", session_id="01a1-aaaa"),
        Peer("docs", "Writing the guide", "idle", "/w", session_id="01a2-bbbb"),
        Peer("ci-bot", "Reading CI", "idle", "/w", "external", session_id="01a3-cccc"),
    )
    daemons = (
        Daemon("01b1-1111", "code-review", "idle", workspace="/w"),
        Daemon("01b2-2222", "was running", "dead", workspace="/w"),
    )
    stored = (Daemon("01b3-3333", "an old conversation", "offline", workspace="/w"),)
    return HubPage(data(peers=peers, daemons=daemons, stored=stored), on_close=lambda: None)


def _labels(opened: HubPage) -> list[str]:
    return [item.label for item in opened.list.items]


def test_slash_starts_a_search_and_what_is_typed_keeps_the_rows_with_that_in_their_name_title_or_id():
    opened = _searchable()
    opened._show(SESSIONS)

    opened.capture_event(_text("/"), None)
    assert opened.searching and _labels(opened) == ["review", "docs", "ci-bot"], (
        "nothing is cut until something is typed"
    )

    _typed(opened, "read")
    assert _labels(opened) == ["review", "ci-bot"], "the title: Reading the PR, Reading CI"

    opened.capture_event(_key("backspace"), None)
    opened.capture_event(_key("backspace"), None)
    opened.capture_event(_key("backspace"), None)
    opened.capture_event(_key("backspace"), None)
    _typed(opened, "01A2")
    assert _labels(opened) == ["docs"], "the id, in any case"

    opened.capture_event(_key("backspace"), None)
    opened.capture_event(_key("backspace"), None)
    opened.capture_event(_key("backspace"), None)
    opened.capture_event(_key("backspace"), None)
    _typed(opened, "DOCS")
    assert _labels(opened) == ["docs"], "the name"


def test_every_word_has_to_match_and_the_order_does_not_matter():
    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)

    _typed(opened, "ci reading")
    assert _labels(opened) == ["ci-bot"]

    for _ in "ci reading":
        opened.capture_event(_key("backspace"), None)
    _typed(opened, "reading guide")
    assert _labels(opened) == [], "no row has both"


def test_the_history_tab_searches_stored_sessions_by_title_and_id_and_the_daemons_tab_does_not_have_them():
    opened = _searchable()
    opened._show(HISTORY)
    opened.capture_event(_text("/"), None)

    _typed(opened, "01b3")
    assert _labels(opened) == ["an old conversation"], "a stored session, by its id"
    opened.capture_event(_key("escape"), None)
    opened._show(DAEMONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "01b3")
    assert _labels(opened) == [], "not a record"
    for _ in "01b3":
        opened.capture_event(_key("backspace"), None)
    _typed(opened, "running")
    assert _labels(opened) == ["was running"], "a stopped daemon, by its name"


def test_while_typing_s_and_r_are_letters_and_after_enter_they_are_keys_again():
    asked: list[str] = []
    opened = HubPage(
        data(daemons=(Daemon("d-1", "sessions daemon", "idle"),)),
        on_close=lambda: None,
        on_stop=lambda session_id: asked.append(f"stop {session_id}"),
        on_refresh=lambda: asked.append("refresh"),
    )
    opened._show(DAEMONS)
    opened.capture_event(_text("/"), None)

    _typed(opened, "sr")
    assert asked == [] and opened.queries[DAEMONS] == "sr", "typed into the query, not acted on"
    _typed(opened, "e")
    opened.capture_event(_key("backspace"), None)
    opened.capture_event(_key("backspace"), None)
    opened.capture_event(_key("backspace"), None)
    _typed(opened, "sess")
    opened.capture_event(_key("enter"), None)

    assert not opened.searching and opened.queries[DAEMONS] == "sess", "enter stops typing and keeps the filter"
    opened.capture_event(_text("s"), None)
    opened.capture_event(_text("r"), None)
    assert asked == ["stop d-1", "refresh"], "and the keys act again, on the row the filter left"


def test_escape_clears_the_search_and_only_then_closes_the_page():
    closed: list[bool] = []
    opened = HubPage(
        data(peers=(Peer("a", "t", "idle", "/w"), Peer("b", "t", "idle", "/w"))),
        on_close=lambda: closed.append(True),
    )
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "a")
    assert _labels(opened) == ["a"]

    opened.capture_event(_key("escape"), None)  # while typing: clears and leaves typing
    assert not opened.searching and opened.queries[SESSIONS] == "" and _labels(opened) == ["a", "b"] and closed == []

    opened.capture_event(_text("/"), None)
    _typed(opened, "b")
    opened.capture_event(_key("enter"), None)  # the filter is held
    assert _labels(opened) == ["b"] and "esc clear the filter" in opened.footer
    opened.capture_event(_key("escape"), None)
    assert _labels(opened) == ["a", "b"] and closed == [], "the first Escape clears the filter"

    opened.capture_event(_key("escape"), None)
    assert closed == [True], "the next one closes the page"


def test_each_tab_has_its_own_search_and_leaving_a_tab_ends_the_typing_but_keeps_the_filter():
    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "docs")

    opened.capture_event(_key("tab"), None)  # to the daemons tab
    assert not opened.searching and opened.tab == DAEMONS
    assert _labels(opened) == ["code-review", "was running"], "its own table, not filtered"

    opened.capture_event(_key("backtab"), None)
    assert opened.tab == SESSIONS and _labels(opened) == ["docs"], "the sessions filter is where it was left"


def test_the_graph_tab_has_no_search_and_slash_does_nothing_there():
    opened = _searchable()

    opened.capture_event(_text("/"), None)

    assert opened.tab == GRAPH and not opened.searching


def test_the_titles_still_line_up_with_the_cells_while_typing_and_the_search_has_a_row_of_its_own():
    opened = _searchable()
    opened._show(DAEMONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "was")

    rows = _rendered(opened, 110, 24)

    assert rows[2].lstrip().startswith("/ was") and "1 of 2" in rows[2], "the search and how many it keeps"
    assert rows[3].split()[:2] == ["NAME", "STATE"], "the titles are where they were: the row under the search"
    assert rows[3].index("STATE") == _title_at(opened, "STATE")
    assert rows[5].index("\u25cc") == _cell_at(opened, "STATE"), "and over the cells of the rows that are left"
    assert rows[3].index("MODEL") == _title_at(opened, "MODEL")
    assert rows[5].index("no model") == _cell_at(opened, "MODEL")
    assert "was running" in rows[5] and "an old conversation" not in "\n".join(rows)
    assert "type filter" in rows[-1]


def test_a_note_and_the_search_share_the_row_and_nothing_matching_is_said_in_words():
    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "zzz")
    opened.note("refreshing\u2026")

    rows = _rendered(opened, 110, 24)

    assert "/ zzz" in rows[2] and "0 of 3" in rows[2] and "refreshing" in rows[2], "one row, both of them"
    assert any("nothing matches" in row and "zzz" in row for row in rows)


def test_a_refresh_keeps_the_mark_on_the_row_it_was_on_when_the_order_changes():
    """The rows move as things happen: stopping a daemon writes its record, which puts it at the top. The mark is on
    the daemon the reader chose, not on the place it happened to occupy in the reading before."""
    opened = HubPage(
        data(
            daemons=(
                Daemon("busy", "busy", "working", activity=NOW - 10),
                Daemon("quiet", "quiet", "idle", activity=NOW - 900),
            )
        ),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)
    opened.list.selected = 1
    assert opened.list.items[1].label == "quiet"

    opened.set_data(
        data(
            daemons=(
                Daemon("quiet", "quiet", "idle", activity=NOW),
                Daemon("busy", "busy", "idle", activity=NOW - 600),
            )
        )
    )

    assert _labels(opened) == ["quiet", "busy"], "its own write put it first"
    assert opened.list.selected == 0 and opened.list.items[0].label == "quiet", "and the mark went with it"


def test_a_refresh_drops_the_mark_to_the_same_place_only_when_the_row_is_gone():
    opened = HubPage(
        data(
            peers=(
                Peer("one", "t", "idle", "/w", activity=NOW - 10),
                Peer("two", "t", "idle", "/w", activity=NOW - 20),
                Peer("three", "t", "idle", "/w", activity=NOW - 30),
            )
        ),
        on_close=lambda: None,
    )
    opened._show(SESSIONS)
    opened.list.selected = 2
    assert opened.list.items[2].label == "three"

    opened.set_data(data(peers=(Peer("one", "t", "idle", "/w", activity=NOW - 10), Peer("two", "t", "idle", "/w"))))

    assert _labels(opened) == ["one", "two"] and opened.list.selected == 1, "the place stood in, off the last row"


def test_a_renamed_session_keeps_its_mark_because_the_row_carries_its_id():
    """A handle is the slug of a title; a session the model retitles between two readings is the same session."""
    opened = HubPage(
        data(
            peers=(
                Peer("old-handle", "t", "idle", "/w", session_id="s-1", activity=NOW - 10),
                Peer("other", "t", "idle", "/w", session_id="s-2", activity=NOW - 20),
            )
        ),
        on_close=lambda: None,
    )
    opened._show(SESSIONS)
    opened.list.selected = 0

    opened.set_data(
        data(
            peers=(
                Peer("other", "t", "idle", "/w", session_id="s-2", activity=NOW - 5),
                Peer("new-handle", "t", "idle", "/w", session_id="s-1", activity=NOW - 60),
            )
        )
    )

    assert _labels(opened) == ["other", "new-handle"]
    assert opened.list.selected == 1, "the mark is on s-1, whatever it is called now"


def test_a_refresh_keeps_the_search_and_filters_the_new_reading():
    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "read")
    opened.capture_event(_key("enter"), None)

    fresh = data(
        peers=(
            Peer("review", "Reading the PR", "working", "/w"),
            Peer("newcomer", "Reading about search", "idle", "/w"),
            Peer("docs", "Writing", "idle", "/w"),
        )
    )
    opened.set_data(fresh)

    assert opened.queries[SESSIONS] == "read" and _labels(opened) == ["review", "newcomer"]
    assert opened.total == 3


def test_pasting_into_the_search_takes_the_text_as_one_line_of_words():
    from zettcode.tui import PasteEvent

    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)

    opened.capture_event(PasteEvent(text="  01a2-bbbb\n"), None)

    assert opened.queries[SESSIONS] == "01a2-bbbb" and _labels(opened) == ["docs"], "a pasted id finds its session"

    opened.capture_event(PasteEvent(text="x\n\ty"), None)
    assert opened.queries[SESSIONS] == "01a2-bbbbx y", "newlines and tabs never reach the query line"
    assert "\n" not in opened.queries[SESSIONS] and "\t" not in opened.queries[SESSIONS]


def test_a_query_longer_than_the_row_keeps_its_tail_the_cursor_and_the_count():
    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)
    long = "a-very-long-search-query-that-runs-well-past-the-end-of-the-row"
    _typed(opened, long)

    row = _rendered(opened, 60, 24)[2]

    assert "\u258f" in row, "the cursor is on the row"
    assert "0 of 3" in row, "and so is how many rows the search keeps"
    assert long[-12:] in row, "the end of what is being typed, not the beginning"
    assert long[:12] not in row and "\u2026" in row, "the head is what went, and an ellipsis says so"
    assert len(row.rstrip()) <= 60 - 2


def test_a_wide_query_is_cut_by_columns_not_characters():
    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "评审机器人评审机器人评审机器人评审机器人评审机器人评审机器人")

    row = _rendered(opened, 50, 24)[2]

    assert "\u258f" in row and "0 of 3" in row and "\u2026" in row


def test_a_long_note_after_a_search_is_cut_with_an_ellipsis_and_does_not_hide_the_search():
    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "read")
    opened.note("the message graph cannot be read: connection refused by the session broker on port 65076")

    row = _rendered(opened, 80, 24)[2]

    assert "/ read" in row and "2 of 3" in row, "the search comes first"
    assert "\u2026" in row and row.rstrip().endswith("\u2026"), "the note is cut where it ends, and says so"


def test_a_row_too_narrow_for_the_count_gives_the_query_all_of_it():
    opened = _searchable()
    opened._show(SESSIONS)
    opened.capture_event(_text("/"), None)
    _typed(opened, "docs")

    row = _rendered(opened, 14, 24)[2]

    assert "/ docs" in row and "\u258f" in row


def test_the_tail_helper_counts_columns_and_always_leaves_the_end():
    from zettcode.commands.hub import _tail
    from zettcode.tui.render import display_width

    assert _tail("abc", 10) == "abc" and _tail("abc", 3) == "abc"
    assert _tail("abcdefgh", 4) == "\u2026fgh" and _tail("abcdefgh", 1) == "\u2026" and _tail("abc", 0) == ""
    assert _tail("评审机器人", 5) == "\u2026器人", "an ellipsis (1 column) and two wide glyphs (2 + 2)"
    assert _tail("评审机器人评审", 6) == "\u2026评审", "the end is kept, whatever the head was"
    assert _tail("评审机器人", 4) == "\u2026人", "a second glyph would not fit, and half of one is never drawn"
    for width in range(1, 12):
        assert display_width(_tail("评审机器人评审abc", width)) <= width, width


def test_the_notice_that_older_sessions_were_left_out_keeps_the_lists_the_same_length_and_no_search_keeps_it():
    from zettcode.commands import hub

    many = tuple(Daemon(f"o{n}", f"stored {n}", "offline", workspace="/w") for n in range(3))
    whole = hub._history_table(data(stored=many, offline_cut=True))
    assert hub._daemon_table(data(daemons=(), stored=many, offline_cut=True)).items == [], "Daemons counts daemons"

    assert len(whole.items) == len(whole.finds) == 4, "three sessions and the notice, each with a `find`"
    assert whole.items[-1].disabled and whole.finds[-1] == ""
    assert [item.label for item in whole.filtered("stored").items] == ["stored 0", "stored 1", "stored 2"]
    assert whole.filtered("older").items == [], "the notice is not a match for what it says"
    assert whole.filtered("   ") is whole, "a blank search is the whole table, notice included"


def test_a_table_that_is_only_the_notice_marks_nothing_and_enter_has_no_daemon_to_start():
    started: list[str] = []
    opened = HubPage(data(stored=(), offline_cut=True), on_close=lambda: None, on_start=started.append)

    opened._show(HISTORY)

    assert [item.disabled for item in opened.list.items] == [True], "the only row is the notice"
    assert opened.list.selected == -1, "and it is not marked"
    opened.capture_event(_key("enter"), None)
    assert started == [] and opened.subtitle == "no daemon under the mark"


def test_the_steps_of_a_reading_are_named_once_and_each_has_its_letter():
    from zettcode.commands.hub import STEP_LETTERS, STEPS

    assert tuple(STEP_LETTERS) == STEPS and len(set(STEP_LETTERS.values())) == len(STEPS)


# -- what a start gives back to the daemon it starts again ------------------------------------------------


def test_starting_a_stopped_daemon_does_not_override_a_newer_shell_level_with_a_stale_row(monkeypatch, tmp_path):
    """Enter passes no shell override; the SDK reads the record even if the row still says `full`."""
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path})()
    denied = Daemon(
        "d-deny", "reviewer", "dead", model="m", workspace="/w", name="reviewer", effort="high", permission="deny"
    )
    trusted = Daemon("d-full", "builder", "dead", model="m", workspace="/w", name="builder", permission="full")

    # a page each: the fake reading that follows a start replaces the page's data with its own
    asyncio.run(HubCommand()._resume(page(daemons=(denied,)), client, "d-deny"))
    asyncio.run(HubCommand()._resume(page(daemons=(trusted,)), client, "d-full"))

    assert calls == [
        ("/w", {"model": "m", "resume": "d-deny", "effort": "high", "name": "reviewer"}),
        ("/w", {"model": "m", "resume": "d-full", "name": "builder"}),
    ], "no override from the potentially stale row"


def test_a_stored_session_with_no_record_starts_on_the_sdks_defaults(monkeypatch, tmp_path):
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    client = type("Client", (), {"workspace": tmp_path})()
    opened = page(stored=(Daemon("off", "an old conversation", "offline", workspace=str(tmp_path)),))
    opened._show(HISTORY)

    asyncio.run(HubCommand()._resume(opened, client, "off", from_history=True))

    assert calls == [(str(tmp_path), {"model": None, "resume": "off", "harness": "zettcode"})], (
        "no shell level, level or label invented"
    )


def test_a_session_another_process_has_open_is_not_started_and_the_page_says_why(monkeypatch, tmp_path):
    calls: list[tuple[object, dict[str, object]]] = []
    _fake_spawn(monkeypatch, calls)
    asked: list[tuple[str, object]] = []

    class Sessions:
        def open_elsewhere(self, session_id: str, *, workspace: object = None) -> bool:
            asked.append((session_id, workspace))
            return session_id == "held"

    client = type("Client", (), {"workspace": tmp_path, "sessions": Sessions()})()
    opened = page(
        stored=(
            Daemon("held", "open in a terminal", "offline", workspace=str(tmp_path)),
            Daemon("free", "not open anywhere", "offline", workspace=str(tmp_path)),
        )
    )

    opened._show(HISTORY)
    asyncio.run(HubCommand()._resume(opened, client, "held", from_history=True))
    assert calls == [] and "open in another ZettCode process" in (opened.subtitle or ""), (
        "said, and nothing was spawned"
    )

    asyncio.run(
        HubCommand()._resume(
            page(daemons=(Daemon("free", "not open anywhere", "offline", workspace=str(tmp_path)),)), client, "free"
        )
    )
    assert [call[1]["resume"] for call in calls] == ["free"], "a free one starts as before"
    assert asked == [("held", str(tmp_path)), ("free", str(tmp_path))], "asked of the workspace the row belongs to"


def test_a_daemon_is_found_by_its_title_as_well_as_its_name_and_id():
    opened = HubPage(
        data(
            daemons=(
                Daemon("id-1", "nightly", "idle", name="nightly", title="Reviewing the broker changes"),
                Daemon("id-2", "scratch", "idle", name="scratch", title="Untitled"),
            )
        ),
        on_close=lambda: None,
    )
    opened._show(DAEMONS)
    opened.capture_event(_text("/"), None)

    _typed(opened, "broker")
    assert _labels(opened) == ["nightly"], "the title, though the row is called by its name"
    for _ in "broker":
        opened.capture_event(_key("backspace"), None)
    _typed(opened, "scratch")
    assert _labels(opened) == ["scratch"], "and the name"


# -- stopping -------------------------------------------------------------------------------------------


def test_s_on_a_stored_session_no_daemon_ever_had_says_so_and_does_not_ask_the_sdk():
    asked: list[str] = []
    opened = HubPage(
        data(stored=(Daemon("off", "an old conversation", "offline"),)),
        on_close=lambda: None,
        on_stop=asked.append,
    )
    opened._show(HISTORY)

    opened.capture_event(_text("s"), None)

    assert asked == [], "nothing to stop, so the SDK is not asked about a daemon that does not exist"
    assert opened.subtitle == "no daemon to stop on a stored session; enter starts one"


def test_the_first_s_on_a_working_daemon_says_what_stopping_costs_and_the_second_stops_it_anyway(monkeypatch):
    from zettcode.sdk import daemons
    from zettcode.sdk.errors import ConfigurationError

    asked: list[bool] = []

    async def stop(session_id, *, force=False, keep=False):
        asked.append(force)
        if not force:
            raise ConfigurationError("it is working on a turn; stop it anyway with --force, or wait until it is idle")
        return "stopped; its record was kept"

    async def read(self, client):
        return data()

    monkeypatch.setattr(daemons, "stop_daemon", stop)
    monkeypatch.setattr(HubCommand, "_read", read)
    command = HubCommand()
    opened = page(daemons=(Daemon("busy", "the builder", "working"),))

    asyncio.run(command._stop(opened, object(), "busy"))
    assert asked == [False] and "press s or t again" in (opened.subtitle or ""), "told, and nothing stopped yet"
    assert "--force" not in (opened.subtitle or ""), "the page does not name a flag it cannot pass"

    asyncio.run(command._stop(opened, object(), "busy"))
    assert asked == [False, True], "the second s forces it"
    assert opened.subtitle == "stopped; its record was kept" and not command._forced


@pytest.mark.parametrize("action", ["_stop", "_restart"])
async def test_unnamed_legacy_daemon_has_a_searchable_label_and_stop_confirmation(
    tmp_path, daemons_on_disk, monkeypatch, action
):
    from zettcode.sdk import daemons
    from zettcode.sdk.errors import ConfigurationError

    session_id = "0195a2be-9ea0-7001-8000-abcdef000001"
    legacy = _daemon_info(session_id, "working", str(tmp_path))
    legacy.model = "legacy-provider"
    daemons_on_disk.append(legacy)
    client = _FakeClient(tmp_path)
    command = HubCommand()
    opened = HubPage(await command._read(client), on_close=lambda: None)
    opened._show(DAEMONS)
    _rendered(opened, 100, 12)

    opened._set_query(f"{session_id[:8]} LEGACY-PROVIDER")
    assert [row.value for row in opened.list.items] == [session_id]
    [shown] = opened._column_view().items
    assert shown.label == session_id[:8]
    [cells] = opened.table.cells
    assert cells[opened.table.titles.index("MODEL") - 1] == "legacy-provider"
    assert cells[opened.table.titles.index("CTX") - 1] == NEVER

    async def stop(chosen, *, keep, force):
        assert chosen == session_id and keep and not force
        raise ConfigurationError("busy")

    monkeypatch.setattr(daemons, "stop_daemon", stop)
    await getattr(command, action)(opened, client, session_id)
    assert opened.subtitle.startswith(f"{session_id[:8]} is working on a turn: press s or t again")


def test_d_asks_first_and_deletes_a_stopped_daemon_on_the_second_press_of_the_same_row():
    deleted: list[str] = []
    opened = HubPage(
        data(daemons=(Daemon("d-1", "old", "dead", workspace="/w"), Daemon("d-2", "other", "dead", workspace="/w"))),
        on_close=lambda: None,
        on_delete=deleted.append,
    )
    opened._show(DAEMONS)

    opened.capture_event(_key("d"), None)
    assert deleted == [] and "press d again" in (opened.subtitle or ""), "the first d only asks"

    opened.capture_event(_key("s"), None)  # any other key forgets the question
    opened.capture_event(_key("d"), None)
    assert deleted == [] and "press d again" in (opened.subtitle or ""), "with a key between, it asks again"

    opened.list.selected = 1  # another row is asked about on its own
    opened.capture_event(_key("d"), None)
    assert deleted == [], "a different row is asked about first"

    opened.capture_event(_key("d"), None)
    assert deleted == ["d-2"], "the second d on the same row deletes it"


def test_d_does_not_delete_a_running_daemon_and_says_to_stop_it_first_and_history_has_none():
    deleted: list[str] = []
    opened = HubPage(
        data(daemons=(Daemon("d-1", "watcher", "idle", workspace="/w"),), stored=(Daemon("s-1", "old", "offline"),)),
        on_close=lambda: None,
        on_delete=deleted.append,
        on_restart=deleted.append,
    )
    opened._show(DAEMONS)
    opened.capture_event(_key("d"), None)
    opened.capture_event(_key("d"), None)
    assert deleted == [] and "stop it with s" in (opened.subtitle or "")

    opened._show(HISTORY)
    for key in ("d", "t"):
        opened.capture_event(_key(key), None)
        assert deleted == [] and "no daemon to restart or delete" in (opened.subtitle or "")


def test_t_restarts_the_daemon_under_the_mark_whether_it_runs_or_not():
    restarted: list[str] = []
    for status in ("dead", "idle"):
        opened = HubPage(
            data(daemons=(Daemon("d-1", "watcher", status, workspace="/w"),)),
            on_close=lambda: None,
            on_restart=restarted.append,
        )
        opened._show(DAEMONS)
        opened.capture_event(_key("t"), None)
    assert restarted == ["d-1", "d-1"]


def test_restarting_a_running_daemon_stops_it_then_starts_it_and_a_working_one_is_warned_first(monkeypatch):
    from zettcode.sdk import daemons
    from zettcode.sdk.errors import ConfigurationError

    calls: list[str] = []

    async def stop(session_id, *, force=False, keep=False):
        calls.append(f"stop force={force} keep={keep}")
        if not force and session_id == "busy":
            raise ConfigurationError("it is working on a turn")
        return "stopped; its record was kept"

    async def read(self, client):
        return data()

    async def resume(self, page, client, session_id):
        calls.append(f"start {session_id}")

    monkeypatch.setattr(daemons, "stop_daemon", stop)
    monkeypatch.setattr(HubCommand, "_read", read)
    monkeypatch.setattr(HubCommand, "_resume", resume)
    command = HubCommand()

    opened = page(daemons=(Daemon("up", "up", "idle"),))
    asyncio.run(command._restart(opened, object(), "up"))
    assert calls == ["stop force=False keep=True", "start up"], "stopped with its record kept, then started"

    calls.clear()
    busy = page(daemons=(Daemon("busy", "builder", "working"),))
    asyncio.run(command._restart(busy, object(), "busy"))
    assert calls == ["stop force=False keep=True"] and "press s or t again" in (busy.subtitle or "")
    asyncio.run(command._restart(busy, object(), "busy"))
    assert calls[1:] == ["stop force=True keep=True", "start busy"], "the second t goes ahead"

    calls.clear()
    stale = page(daemons=(Daemon("up", "up", "dead"),))
    asyncio.run(command._restart(stale, object(), "up"))
    assert calls == ["stop force=False keep=True", "start up"], "a row that reads dead is stopped too: it may run now"


async def test_switching_to_history_during_restart_still_resumes_the_daemon(monkeypatch, tmp_path):
    from zettcode.sdk import daemons

    live = Daemon("up", "up", "idle", workspace=str(tmp_path))
    opened = page(daemons=(live,))
    opened._show(DAEMONS)
    stopped = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def stop(session_id, *, force, keep):
        stopped.set()
        await release.wait()

    async def refresh(self, page, client):
        page.set_data(data(daemons=(dataclasses.replace(live, status="dead"),)))

    monkeypatch.setattr(daemons, "stop_daemon", stop)
    monkeypatch.setattr(HubCommand, "_refresh", refresh)
    _fake_spawn(monkeypatch, calls)
    task = asyncio.create_task(HubCommand()._restart(opened, _FakeClient(tmp_path), "up"))
    await asyncio.wait_for(stopped.wait(), timeout=1)
    opened._show(HISTORY)
    release.set()
    await task

    assert calls == [(str(tmp_path), {"model": None, "resume": "up"})]


def test_a_second_t_while_the_first_is_restarting_does_not_stop_what_the_first_started(monkeypatch):
    from zettcode.sdk import daemons

    calls: list[str] = []

    async def stop(session_id, *, force=False, keep=False):
        calls.append("stop")
        return "stopped"

    async def read(self, client):
        return data()

    async def resume(self, page, client, session_id):
        calls.append("start")

    monkeypatch.setattr(daemons, "stop_daemon", stop)
    monkeypatch.setattr(HubCommand, "_read", read)
    monkeypatch.setattr(HubCommand, "_resume", resume)
    command = HubCommand()
    opened = page(daemons=(Daemon("up", "up", "idle"),))
    command._starting.add("up")  # the first press is on its way

    asyncio.run(command._restart(opened, object(), "up"))

    assert calls == [] and "already restarting" in (opened.subtitle or ""), "the second press does nothing"


def test_d_and_t_are_letters_while_a_search_is_typed_and_do_not_keep_a_delete_armed():
    deleted: list[str] = []
    restarted: list[str] = []
    opened = HubPage(
        data(daemons=(Daemon("d-1", "old", "dead", workspace="/w"),)),
        on_close=lambda: None,
        on_delete=deleted.append,
        on_restart=restarted.append,
    )
    opened._show(DAEMONS)
    opened.capture_event(_key("d"), None)  # armed
    opened.capture_event(_key("/"), None)
    for letter in "dt":
        opened.capture_event(_key(letter), None)
    assert opened.queries[DAEMONS] == "dt" and deleted == [] and restarted == [], "letters, not actions"

    opened.capture_event(_key("enter"), None)  # keeps the filter, and nothing is left armed
    opened.queries[DAEMONS] = ""
    opened._show(DAEMONS)
    opened.capture_event(_key("d"), None)
    assert deleted == [] and "press d again" in (opened.subtitle or ""), "asks again: a d typed into a search is no yes"

    # that last d armed it again: now to History and back, where going away is another key
    opened.capture_event(_key("tab"), None)
    opened.capture_event(_key("backtab"), None)
    opened.capture_event(_key("d"), None)
    assert deleted == [], "leaving the tab and coming back does not keep the question open"


def test_d_on_a_daemon_that_is_stopping_says_so_rather_than_that_it_is_running():
    opened = HubPage(
        data(daemons=(Daemon("d-1", "old", "stopping", workspace="/w"),)),
        on_close=lambda: None,
        on_delete=lambda session_id: None,
    )
    opened._show(DAEMONS)
    opened.capture_event(_key("d"), None)
    assert "is stopping" in (opened.subtitle or "")


def test_deleting_a_daemon_says_what_was_removed_or_why_it_was_not(monkeypatch):
    from zettcode.sdk import daemons
    from zettcode.sdk.errors import ConfigurationError

    async def delete(session_id):
        if session_id == "open":
            raise ConfigurationError("another process has the session open")
        return "its record and its conversation were removed"

    async def read(self, client):
        return data()

    monkeypatch.setattr(daemons, "delete_daemon", delete)
    monkeypatch.setattr(HubCommand, "_read", read)
    command = HubCommand()

    done = page(daemons=(Daemon("gone", "old", "dead"),))
    asyncio.run(command._delete(done, object(), "gone"))
    assert done.subtitle == "deleted: its record and its conversation were removed"

    refused = page(daemons=(Daemon("open", "old", "dead"),))
    asyncio.run(command._delete(refused, object(), "open"))
    assert "not deleted: another process has the session open" in (refused.subtitle or "")


def test_a_refresh_forgets_which_working_daemons_were_warned(monkeypatch):
    async def read(self, client):
        return data()

    monkeypatch.setattr(HubCommand, "_read", read)
    command = HubCommand()
    command._forced.add("busy")

    asyncio.run(command._refresh(page(), object()))

    assert not command._forced, "an s pressed long after the warning is a first s again"


# -- who the reader is, at the top left -------------------------------------------------------------------


def test_the_top_left_names_the_reader_by_name_and_title_each_cut_to_its_own_width():
    from zettcode.commands.hub import ME_NAME_WIDTH, ME_TITLE_WIDTH

    opened = HubPage(data(me_name="main", me_title="Fixing the broker"), on_close=lambda: None)
    assert _rendered(opened, 110, 32)[0].strip() == "main \u00b7 Fixing the broker"

    long_name, long_title = "n" * 60, "t" * 200
    opened = HubPage(data(me_name=long_name, me_title=long_title), on_close=lambda: None)
    top = _rendered(opened, 160, 32)[0].strip()
    name, title = top.split(" \u00b7 ")
    assert len(name) == ME_NAME_WIDTH and name.endswith("\u2026"), "the name is cut with an ellipsis"
    assert len(title) == ME_TITLE_WIDTH and title.endswith("\u2026"), "so is the title, at its own limit"

    narrow = _rendered(opened, 30, 32)[0]
    assert len(narrow.rstrip()) <= 30 - 2, "and the whole is cut to the room there is"


def test_the_top_left_leaves_out_what_is_empty():
    assert _rendered(HubPage(data(me_title="Only a title"), on_close=lambda: None), 80, 32)[0].strip() == "Only a title"
    assert _rendered(HubPage(data(me_name="only-name"), on_close=lambda: None), 80, 32)[0].strip() == "only-name"
    assert _rendered(HubPage(data(), on_close=lambda: None), 80, 32)[0].strip() == ""


def test_a_reading_takes_the_readers_name_from_the_roster_and_falls_back_to_the_handle_and_the_stored_title(
    tmp_path, daemons_on_disk
):
    client = _FakeClient(
        tmp_path,
        {
            "sessions": [{"session_id": "self-1", "handle": "main", "title": "From the roster", "status": "idle"}],
            "edges": [],
        },
    )
    reading = _read(client)
    assert (reading.me_name, reading.me_title) == ("main", "From the roster")

    client = _FakeClient(tmp_path, RuntimeError("no broker"))
    client.handle = "fallback"
    reading = _read(client)
    assert reading.me_name == "fallback", "without the roster, the client's own handle"


@pytest.mark.parametrize("tab", [SESSIONS, DAEMONS])
def test_working_state_counts_the_current_turn_not_last_activity(tab):
    opened = page(
        peers=(Peer("main", "t", "working", "/w", activity=NOW, work_started_at=NOW - 192, started_at=NOW - 3723),),
        daemons=(Daemon("d", "main", "working", activity=NOW, work_started_at=NOW - 192, started_at=NOW - 3723),),
    )
    opened._show(tab)
    assert "UPTIME" in opened.table.titles
    assert "1h 2m 3s" in opened.list.items[0].description
    assert "working(3m 12s)" in opened.list.items[0].description
    assert "just now" in opened.list.items[0].description
    opened.set_data(dataclasses.replace(opened.data, now=NOW + 1))
    assert "working(3m 13s)" in opened.list.items[0].description


@pytest.mark.parametrize("started", [None, 0, True, NOW + 10, float("nan"), float("inf"), 10**400])
def test_working_with_a_legacy_or_unusable_clock_has_no_bogus_duration(started):
    opened = page(peers=(Peer("main", "t", "working", "/w", work_started_at=started),))
    opened._show(SESSIONS)
    assert opened.list.items[0].description.startswith("● working  ")


async def test_the_open_page_timer_updates_and_unmount_cancels_it(monkeypatch):
    import zettcode.commands.hub as module

    opened = page(peers=(Peer("main", "t", "working", "/w", work_started_at=NOW - 192),))
    opened._show(SESSIONS)
    monkeypatch.setattr(module.time, "time", lambda: NOW + 1)
    opened.on_mount()
    timer = opened._timer
    callback = timer._callback
    timer.cancel()
    callback()
    assert "working(3m 13s)" in opened.list.items[0].description
    pending = opened._timer
    opened.on_unmount()
    assert pending.cancelled() and opened.closed


async def test_automatic_refresh_preserves_action_notes_and_the_stop_warning(monkeypatch):
    import zettcode.commands.hub as module

    opened = page(peers=(Peer("main", "t", "working", "/w", work_started_at=NOW - 192),))
    opened.note("press s again to stop this working turn")
    command = module.HubCommand()
    command._forced.add("main")
    calls = []

    async def sleep(seconds):
        calls.append(seconds)
        if len(calls) > 1:
            opened.closed = True

    async def read(client):
        return dataclasses.replace(opened.data, now=NOW + 5, note="")

    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    monkeypatch.setattr(command, "_read", read)
    await command._follow(opened, object())
    assert opened.data.now == NOW + 5
    assert opened.data.note == "press s again to stop this working turn"
    assert command._forced == {"main"}


@pytest.mark.parametrize("seconds,text", [(0, "0s"), (60, "1m"), (3600, "1h"), (3605, "1h 5s"), (192, "3m 12s")])
def test_duration_omits_zero_units(seconds, text):
    from zettcode.commands.hub import _duration

    assert _duration(NOW - seconds, NOW) == text


def test_monotonic_read_order_survives_a_wall_clock_correction():
    opened = page()
    assert opened.set_data(dataclasses.replace(opened.data, now=NOW, read_at=100))
    assert opened.set_data(
        dataclasses.replace(opened.data, now=NOW - 60, read_at=101, peers=(Peer("fresh", "", "idle", "/w"),))
    )
    assert opened.data.peers[0].handle == "fresh"
    assert not opened.set_data(dataclasses.replace(opened.data, read_at=100))


def test_external_working_session_shows_its_turn_clock():
    opened = page(peers=(Peer("external", "t", "working", "/w", kind="external", work_started_at=NOW - 192),))
    opened._show(SESSIONS)
    assert "external(3m 12s)" in opened.list.items[0].description


def test_old_reading_cannot_overwrite_a_new_reading_or_rewind_the_display_clock():
    opened = page(peers=(Peer("old", "", "idle", "/w"),))
    opened.set_data(dataclasses.replace(opened.data, now=NOW + 5, peers=(Peer("new", "", "idle", "/w"),)))
    opened.set_data(dataclasses.replace(opened.data, now=NOW + 1, peers=(Peer("stale", "", "working", "/w"),)))
    assert opened.data.peers[0].handle == "new"
    opened.data = dataclasses.replace(opened.data, now=NOW + 10)
    opened.set_data(dataclasses.replace(opened.data, now=NOW + 6))
    assert opened.data.now == NOW + 10


async def test_automatic_refresh_recovers_after_a_read_error(monkeypatch):
    import zettcode.commands.hub as module

    opened = page()
    command = module.HubCommand()
    reads = []

    async def sleep(seconds):
        if len(reads) == 2:
            opened.closed = True

    async def read(client):
        reads.append(True)
        if len(reads) == 1:
            raise OSError("temporarily unavailable")
        assert "temporarily unavailable" in opened.data.note
        return dataclasses.replace(opened.data, now=NOW + 5, note="")

    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    monkeypatch.setattr(command, "_read", read)
    await command._follow(opened, object())
    assert len(reads) == 2
    assert opened.data.note == ""


def test_graph_node_details_and_enter_jump_prefer_daemons_and_clear_hidden_filter():
    from zettcode.tui.testing import Harness

    peer = Peer("reviewer", "Review PR", "working", "/work", session_id="d-1", model="gpt-5.4")
    daemon = Daemon(
        "d-1",
        "reviewer",
        "working",
        model="gpt-5.4",
        effort="high",
        permission="safe",
        workspace="/work",
        title="Review PR",
    )
    stored = Daemon("s-old", "archived", "offline", model="claude-sonnet-4-6", workspace="/work", title="Old run")
    opened = HubPage(
        data(
            peers=(peer,),
            daemons=(daemon,),
            stored=(stored,),
            nodes=(
                Node("d-1", "reviewer", "working"),
                Node("s-old", "archived", "offline"),
            ),
            links=(Link("d-1", "s-old", 2, 2),),
        ),
        on_close=lambda: None,
    )
    drive = Harness(opened, width=90, height=24)
    drive.render()
    opened.selected = "d-1"
    assert drive.write("i")
    details = drive.text()
    assert "Graph · Row details" in details
    assert "high" in details and "safe" in details and "●" in details
    assert drive.press("escape")

    opened.queries[DAEMONS] = "nonexistent-filter"
    assert drive.press("enter")
    assert opened.tab == DAEMONS
    assert opened.queries[DAEMONS] == ""
    assert opened.list.current is not None and opened.list.current.value == "d-1"

    opened._show(GRAPH)
    opened.selected = "s-old"
    assert drive.press("enter")
    assert opened.tab == HISTORY
    assert opened.list.current is not None and opened.list.current.value == "s-old"


def test_hub_short_terminal_heights_never_collide_with_footer():
    opened = _searchable()
    opened._show(DAEMONS)
    opened._set_query("zzz")
    for height in (3, 4, 5, 7):
        rows = _rendered(opened, 80, height)
        assert "Esc" in rows[-1]
        assert "─" not in rows[-1]
        assert "nothing matches" not in rows[-1]
