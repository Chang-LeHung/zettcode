"""Exercise the tree through painted terminal frames and real keyboard input."""

from zettcode.app.ui.widgets.session_tree import SessionTreePage
from zettcode.sdk.session_tree import TreeSession, TreeTelemetry, project_tree
from zettcode.tui.core.theme import DARK, LIGHT
from zettcode.tui.input import InputDecoder, translate
from zettcode.tui.render import contrast, display_width
from zettcode.tui.testing import Harness
from zettcode.wire import SessionCache


def _panel(sessions, *, current=None, broker_error=None, width=80, height=15, theme=None):
    tree = project_tree(sessions, current_id=current, broker_error=broker_error)
    page = SessionTreePage(tree, on_cancel=lambda: None)
    return page, Harness(page, width=width, height=height, theme=theme)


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
    assert "└─ ▾ ○" in active and "├─ ▾ ○" not in active  # No phantom sibling from All.
    assert "▾ ?" in active and "unknown parent" in active

    terminal.press("tab")
    frame = terminal.render()
    lines = frame.lines
    header = next(line for line in lines if "HARNESS" in line)
    root = next(line for line in lines if "根會話" in line)
    child = next(line for line in lines if "Claude child" in line)
    nested = next(line for line in lines if "子會話" in line)
    history = next(line for line in lines if "Historical" in line)
    assert "├─ ▾ ○" in child
    assert "│ └─ · ○" in nested and "*" in nested
    assert "└─ · ◌" in history
    assert "▸" in nested and "▸" not in root
    columns = [_column(header, label) for label in ("STATE", "HARNESS", "WORKSPACE")]
    for row, fields in (
        (root, ("live", "ZettCode", "工作區")),
        (child, ("live", "Claude Code", "claude")),
        (nested, ("live", "外部", "跨語系")),
        (history, ("offline", "—", "—")),
    ):
        offset = 0
        for expected, value in zip(columns, fields, strict=True):
            offset = row.index(value, offset)
            assert display_width(row[:offset]) == expected
            offset += len(value)
    assert next(line for line in active.splitlines() if "HARNESS" in line) == header.rstrip()
    assert page.list.current.current
    terminal.press("up")
    assert "│ └─ · ○" in terminal.text() and not page.list.current.current


def test_tree_shrinks_id_to_leave_room_for_both_core_labels():
    _, terminal = _panel(
        [
            _session("root01", title="根會話", harness="zettcode", workspace="/repos/工作區"),
            _session("nested", parent="root01", title="子會話", harness="claude-code"),
        ],
        width=23,
    )
    frame = terminal.render()
    assert "▾ ○ 根會話" in frame.text
    assert "└─ · ○ 子會話" in frame.text
    assert "工作區" not in frame.text
    assert all(display_width(line) == 23 for line in frame.lines)


def test_tree_shows_rejected_parent_link_before_a_truncated_title():
    _, terminal = _panel(
        [_session("root01", parent="not a valid ID", title="Build tool refactor: " + "notes " * 20, harness="codex")],
    )
    row = next(line for line in terminal.render().lines if "invalid parent link" in line)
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
    assert "…" in narrow.text and "└─ · ○ 跨語系標題" in narrow.text
    assert "WORKSPACE" not in narrow.text and "工作區" not in narrow.text
    assert all(display_width(line) == 35 for line in narrow.lines)

    terminal.resize(110, 10)
    wide = terminal.render()
    row = next(line for line in wide.lines if "n01099" in line)
    assert "…" in row and "└─ · ○" in row and "Codex" in row
    assert "這是一個很長的工作區名稱"[:8] in row and "WORKSPACE" in wide.text
    assert all(display_width(line) == 110 for line in wide.lines)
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
    assert "▸ ○ Selected root" in folded.lines[before]
    assert "Current child" not in folded.text
    assert not page.list.current.current

    terminal.press("tab")
    terminal.press("enter")  # Plain Enter opens only the root.
    terminal.press("right")  # Plain Right enters the open branch's first child.
    text = terminal.text()
    assert "▸ ○ Current child *" in text and "Old branch" not in text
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


def test_hub_style_tabs_summary_and_selection_remain_distinct_in_both_palettes():
    for theme in (DARK, LIGHT):
        page, terminal = _panel(
            [
                _session("root", title="Parent"),
                _session("child", parent="root", status="working", title="Marked child"),
                _session("old", title="Earlier run", active=False),
            ],
            width=100,
            current="root",
            theme=theme,
        )
        frame = terminal.render()
        assert "Session tree" in frame.lines[1] and "Active 2" in frame.lines[1] and "All 3" in frame.lines[1]
        active = next(span for span in frame.styled[1] if "Active" in span.text)
        assert active.style.background == theme.accent
        assert contrast(active.style.foreground, active.style.background) >= 4.5
        assert "2 sessions" in frame.lines[1] and "* current" in frame.lines[2]
        terminal.press("down")
        frame = terminal.render()
        index = next(i for i, line in enumerate(frame.lines) if "Marked child" in line)
        assert any(
            "Marked child" in span.text and span.style.background == theme.selection for span in frame.styled[index]
        )
        assert any(
            "working" in span.text and span.style.foreground == theme.accent_bright for span in frame.styled[index]
        )
        assert "▾ ○ Parent *" in frame.text and "i details" in frame.lines[-1]
        [back_tab] = InputDecoder().feed(b"\x1b[Z")
        assert terminal.dispatch(translate(back_tab))
        frame = terminal.render()
        assert "3 sessions" in frame.lines[1] and "Earlier run" in frame.text
        all_tab = next(span for span in frame.styled[1] if "All" in span.text)
        assert all_tab.style.background == theme.accent
        terminal.press("left")  # The selected child returns to its parent.
        terminal.press("enter")
        assert "1 folded" in terminal.text()
        assert page.list.current.current


def test_columns_and_details_show_only_available_metadata_and_keep_cursor():
    identity = "0194be61-95d8-7e80-9c1b-000000123456"
    parent = "0194be61-95d8-7e80-9c1b-000000000001"
    page, terminal = _panel(
        [
            _session(parent, title="Parent", harness="zettcode"),
            _session(
                identity,
                parent=parent,
                active=False,
                title="**Literal child**",
                name="worker",
                workspace="/full/path/工作區",
                kind="daemon",
                harness="codex",
                telemetry=TreeTelemetry(
                    model="GPT-6.2-sol",
                    effort="high",
                    context_tokens=0,
                    context_window=80_000,
                    session_cache=SessionCache(1, 4, 1, 2),
                ),
            ),
        ],
        width=90,
        height=23,
    )
    assert "MODEL" not in terminal.text()  # Only the history row reports one.
    terminal.press("tab")
    terminal.press("down")
    frame = terminal.render()
    header = next(line for line in frame.lines if "MODEL" in line)
    child = next(line for line in frame.lines if "Literal child" in line)
    for column, value in (("STATE", "offline"), ("MODEL", "GPT-6.2-sol · high"), ("WORKSPACE", "工作區")):
        assert _column(header, column) == _column(child, value)
    assert terminal.write("i")
    details = terminal.text()
    terminal.press("end")
    details += "\n" + terminal.text()
    for value in (
        identity,
        parent,
        "**Literal child**",
        "worker",
        "daemon attachment",
        "/full/path/工作區",
        "Codex (read-only)",
        "high",
        "0 / 80,000 tokens",
        "25.0% (1/2 calls measured)",
    ):
        assert value in details
    terminal.resize(25, 10)
    assert "scroll" in terminal.text()
    terminal.press("end")
    assert "(1/2 calls measured)" in "".join(line.strip() for line in terminal.render().lines)
    terminal.press("escape")
    narrow = terminal.render()
    assert "MODEL" not in narrow.text and "WORKSPACE" not in narrow.text
    assert all(display_width(line) == 25 for line in narrow.lines)
    assert page.include_history and page.list.current.value.session.session_id == identity
    terminal.press("up")
    assert terminal.write("i")
    assert "Model" not in terminal.text() or "GPT-6.2-sol" not in terminal.text()
    assert "Context" not in terminal.text()


def test_tree_details_label_vendor_cache_scope_without_inventing_call_coverage():
    for harness, cache, coverage in (
        (
            "codex",
            SessionCache(0, 100, scope="thread"),
            "0.0% (vendor thread totals; call coverage not reported)",
        ),
        (
            "claude-code",
            SessionCache(25, 100, 1, 2, scope="turn"),
            "25.0% (1/2 tracked vendor turns measured; incomplete history)",
        ),
    ):
        _, terminal = _panel(
            [_session("vendor", harness=harness, telemetry=TreeTelemetry(session_cache=cache))], width=110
        )
        assert terminal.write("i")
        details = terminal.text()
        assert "Session cache hit" in details and coverage in details
        assert "calls measured" not in details


def test_local_only_view_explains_roster_failure_without_claiming_history_is_offline():
    _, terminal = _panel(
        [_session("old", active=False, title="Saved history")],
        width=49,
        height=12,
        broker_error="Broker protocol 13 ≠ client 14; run `zettcode broker restart` when safe",
    )
    empty = terminal.text()
    assert "Local records only" in empty and "No active sessions" in empty
    assert "Broker protocol 13 ≠ client 14" in empty
    assert "zettcode broker restart" in " ".join(line.strip() for line in empty.splitlines())
    assert "i details" not in empty and not terminal.write("i")
    terminal.press("tab")
    all_rows = terminal.text()
    assert "· ?" in all_rows and "unseen" in all_rows and "Saved history" in all_rows
    terminal.resize(23, 6)
    short = terminal.text()
    assert "Local records only" in short and "b" in short.splitlines()[-1]
    terminal.resize(80, 5)
    assert "b broker" in terminal.render().lines[-1]
    assert terminal.write("b")
    assert "Broker protocol 13 ≠ client 14; run `zettcode broker restart` when safe" in terminal.text()
    terminal.press("escape")
    terminal.resize(80, 6)
    assert "Saved history" in terminal.text()


def test_tree_search_filters_while_keeping_ancestors():
    page, terminal = _panel(
        [
            _session("root", title="Coordinator"),
            _session("mid", parent="root", title="Reviewer"),
            _session("leaf", parent="mid", title="Needle task"),
            _session("other", parent="root", title="Unrelated"),
        ],
        width=100,
        height=14,
    )
    assert terminal.write("/")
    assert terminal.write("needle")
    filtered = terminal.text()
    assert "Coordinator" in filtered and "Reviewer" in filtered and "Needle task" in filtered
    assert "Unrelated" not in filtered
    terminal.press("escape")
    assert not page.searching and not page.query and "Unrelated" in terminal.text()


def test_tree_search_handles_space_collapsed_branches_and_broker_error():
    page, terminal = _panel(
        [
            _session("root", title="Coordinator"),
            _session("child", parent="root", title="Hidden needle task"),
        ],
        width=80,
        height=14,
        broker_error="Broker offline",
    )
    page.collapsed.add("root")
    page._rebuild()
    assert "Hidden needle task" not in terminal.text()

    assert terminal.write("/")
    assert terminal.write("needle")
    terminal.press("space")
    assert terminal.write("task")
    text = terminal.text()
    assert "Hidden needle task" in text
    assert "Broker offline" in text


def test_chrome_detail_page_pads_cjk_labels_by_display_width():
    from zettcode.app.ui.widgets.chrome import DetailPage, accent_ink, tail_text

    for theme in (DARK, LIGHT):
        assert contrast(accent_ink(theme), theme.accent) >= 4.5
    assert tail_text("abcdef", 4) == "…def"
    assert tail_text("中文測試", 4) == "…試" and display_width(tail_text("中文測試", 4)) <= 4

    detail = DetailPage([("資訊", [("名稱", "alpha"), ("ID", "beta")])], title="Details")
    frame = Harness(detail, width=40, height=10).render()
    row_a = next(line for line in frame.lines if "alpha" in line)
    row_b = next(line for line in frame.lines if "beta" in line)
    assert display_width(row_a[: row_a.index("alpha")]) == display_width(row_b[: row_b.index("beta")])
