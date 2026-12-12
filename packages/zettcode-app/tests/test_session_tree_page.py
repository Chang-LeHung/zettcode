"""Exercise the tree through painted terminal frames and real keyboard input."""

from zettcode.app.ui.widgets.session_tree import SessionTreePage
from zettcode.sdk.session_tree import TreeSession, project_tree
from zettcode.tui.input import InputDecoder, translate
from zettcode.tui.render import display_width
from zettcode.tui.testing import Harness


def _panel(sessions, *, current=None, width=80, height=15):
    page = SessionTreePage(project_tree(sessions, current_id=current), on_cancel=lambda: None)
    return page, Harness(page, width=width, height=height)


def _session(sid, *, parent=None, active=True, **fields):
    return TreeSession(session_id=sid, daemon_parent_session_id=parent, active=active, **fields)


def _column(line, text):
    return display_width(line[: line.index(text)])


def test_tree_renders_connectors_and_cell_aligned_fields_across_views():
    page, terminal = _panel(
        [
            _session("root01", title="根會話", harness="zettcode", workspace="/repos/工作區"),
            _session("a", parent="root01", title="Claude child", harness="claude-code", workspace="/repos/claude"),
            _session("nested", parent="a", title="子會話", harness="外部", workspace=r"C:\repos\跨語系"),
            _session("b", parent="root01", title="Historical", active=False),
            _session("orphan", parent="absent", title="Other root", harness="codex"),
        ],
        current="nested",
    )
    active = terminal.text()
    assert "└─ ●▾" in active and "├─ ●▾" not in active  # No phantom sibling from All.
    assert "?▾" in active and "unknown parent" in active

    terminal.press("tab")
    frame = terminal.render()
    lines = frame.lines
    header = next(line for line in lines if "HARNESS" in line)
    root = next(line for line in lines if "root01" in line)
    child = next(line for line in lines if "Claude child" in line)
    nested = next(line for line in lines if "nested" in line)
    history = next(line for line in lines if "Historical" in line)
    assert "├─ ●▾" in child
    assert "│ └─*●·" in nested
    assert "└─ ○·" in history
    assert "▸" in nested and "▸" not in root
    columns = [_column(header, label) for label in ("ID", "HARNESS", "TITLE", "WORKSPACE")]
    for row, fields in (
        (root, ("root01", "zettcode", "根會話", "工作區")),
        (child, ("a", "claude-code", "Claude child", "claude")),
        (nested, ("nested", "外部", "子會話", "跨語系")),
        (history, ("b", "—", "Historical", "—")),
    ):
        offset = 0
        for expected, value in zip(columns, fields, strict=True):
            offset = row.index(value, offset)
            assert display_width(row[:offset]) == expected
            offset += len(value)
    assert next(line for line in active.splitlines() if "HARNESS" in line) == header.rstrip()
    assert page.list.current.current
    terminal.press("up")
    assert "│ └─*●·" in terminal.text() and not page.list.current.current


def test_tree_shrinks_id_to_leave_room_for_both_core_labels():
    _, terminal = _panel(
        [
            _session("root01", title="根會話", harness="zettcode", workspace="/repos/工作區"),
            _session("nested", parent="root01", title="子會話", harness="claude-code"),
        ],
        width=23,
    )
    frame = terminal.render()
    assert "t01 ze… 根…" in frame.text
    assert "└─ ●· ted cl… 子…" in frame.text
    assert "工作區" not in frame.text
    assert all(display_width(line) == 23 for line in frame.lines)


def test_tree_shows_rejected_parent_link_before_a_truncated_title():
    _, terminal = _panel(
        [_session("root01", parent="not a valid ID", title="Build tool refactor: " + "notes " * 20, harness="codex")],
    )
    row = next(line for line in terminal.render().lines if "root01" in line)
    assert "invalid parent link · Build tool refactor:" in row
    assert "…" in row


def test_tree_compresses_a_deep_narrow_prefix_before_title_or_harness():
    sessions = [
        _session(
            f"n{i:05d}",
            parent=f"n{i - 1:05d}" if i else None,
            title="跨語系標題與更多細節" * 6,
            harness="codex",
            workspace="/repos/這是一個很長的工作區名稱",
        )
        for i in range(1100)
    ]
    page, terminal = _panel(sessions, current="n01099", width=35, height=10)
    narrow = terminal.render()
    assert "…└─*●· n01099 codex   跨語系…" in narrow.text
    assert "WORKSPACE" not in narrow.text and "工作區" not in narrow.text
    assert all(display_width(line) == 35 for line in narrow.lines)

    terminal.resize(105, 10)
    wide = terminal.render()
    row = next(line for line in wide.lines if "n01099" in line)
    assert "…" in row and "└─*●·" in row and "codex" in row
    assert "這是一個很長的工作區名稱" in row and "WORKSPACE" in wide.text
    assert all(display_width(line) == 105 for line in wide.lines)
    assert page.list.current.current

    terminal.press("home")
    terminal.press("left", shift=True)
    assert len(page.collapsed) == 1099 and len(page.list.items) == 1
    terminal.press("right", shift=True)
    assert not page.collapsed and len(page.list.items) == 1100


def test_tree_recursive_keys_use_validated_history_and_keep_cursor_and_viewports():
    page, terminal = _panel(
        [
            *(_session(f"after{i}", title=f"Other session {i}") for i in range(6)),
            _session("root", title="Selected root"),
            _session("live", parent="root", title="Current child"),
            _session("old", parent="live", active=False, title="Old branch"),
            _session("leaf", parent="old", active=False, title="Old leaf"),
            _session("unrelated", title="Another root"),
            _session("outside", parent="unrelated", title="Another branch"),
            _session("detached", parent="old", workspace="/a", title="Detached"),
            _session("detached", parent="old", workspace="/b", active=False),
        ],
        current="live",
        height=10,
    )
    terminal.text()
    terminal.press("left")  # Active leaf -> parent, not a recursive fold.
    before = next(i for i, line in enumerate(terminal.render().lines) if "Selected root" in line)
    terminal.press("left", control=True, shift=True)
    assert not page.collapsed

    def send(raw):
        [decoded] = InputDecoder().feed(raw)
        assert terminal.dispatch(translate(decoded))

    send(b"\x1b[1;2D")
    assert page.collapsed == {"root", "live", "old"}
    folded = terminal.render()
    assert "●▸" in folded.lines[before] and "Selected root" in folded.lines[before]
    assert "Current child" not in folded.text
    assert not page.list.current.current

    terminal.press("tab")
    terminal.press("enter")  # Plain Enter opens only the root.
    terminal.press("right")  # Plain Right enters the open branch's first child.
    text = terminal.text()
    assert "*●▸" in text and "Current child" in text and "Old branch" not in text
    assert page.list.current.current
    terminal.press("right")  # Open Current child, then enter Old branch.
    terminal.press("right")
    assert "Old branch" in terminal.text() and "Old leaf" not in terminal.text()
    terminal.press("left")  # Parent of the already-folded Old branch.
    terminal.press("left")  # Refold Current child before returning to Active.
    terminal.press("tab")
    active = terminal.render()
    assert "Selected root" in active.lines[before] and "Old branch" not in active.text
    terminal.press("right")
    assert page.list.current.current  # This is a leaf in Active even with history.
    send(b"\x1b[1;2C")
    assert not page.collapsed and page.list.current.current
    terminal.press("tab")
    assert page.list.current.current
    terminal.press("right")
    terminal.press("right")
    assert "Old leaf" in terminal.text()
