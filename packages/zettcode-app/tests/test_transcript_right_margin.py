"""The transcript keeps the same breathing margin on its right edge as on its left.

A long line wraps inside the inner width instead of running into or being clipped by the frame's edge; the last two
columns of the viewport stay empty at every width wide enough to hold the margin, and a narrow terminal clamps the
margin rather than squeezing the content away.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from zettcode.app import Transcript, TranscriptSource, TranscriptView
from zettcode.plugin_api.entries import (
    ChangesEntry,
    EditEntry,
    EntryKind,
    EntryStatus,
    FileSummary,
    MarkdownEntry,
    MessageEntry,
    NoticeLevel,
    ReadEntry,
    RelayEntry,
    ShellEntry,
    TaskEntry,
    TextEntry,
    ThinkingEntry,
    ToolEntry,
    WaitEntry,
)
from zettcode.plugin_api.presenters import (
    CONTENT_INDENT,
    CONTENT_RIGHT_MARGIN,
    ToolDisplayMode,
    right_margin,
)
from zettcode.presenters.presenters import DEFAULT_PRESENTERS, MESSAGE_FOLLOW_HINT
from zettcode.tui import DARK, SEPARATOR, MouseAction, MouseEvent, Rect, TuiApp
from zettcode.tui.render import DEFAULT_STYLE, display_width

LONG_EN = "The quick brown fox jumps over the lazy dog and keeps running far past the edge of the frame. " * 3
LONG_ZH = "中文文本继续延伸并且需要换行而不能碰到右边缘，还要保持左侧同样的留白。" * 5
MARKDOWN = """# Heading with a long title 中文文本 and more words

A paragraph with **bold** and `code` and a [link](https://example.com/very/long/path) with 中文 wide characters and many words to wrap across rows.

| Name | Description | Count |
| --- | --- | --- |
| alpha | a long cell describing something 中文 | 1234567890 |
| beta | another long cell with even more words | 42 |

```python
def a_very_long_function_name(argument_one, argument_two, argument_three):
    payload = "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
    return "中文" * 60
```

> A quote with a long body that should wrap and keep its bar on every row 中文文本继续。

---

- list item with a long body that wraps under its text and has 中文 characters
"""


def _markdown_entry() -> MarkdownEntry:
    entry = MarkdownEntry(id=900, kind=EntryKind.ANSWER)
    entry.markdown.append(MARKDOWN)
    entry.text = MARKDOWN
    return entry


def _sample_entries() -> list:
    """One entry of every kind, with long English, wide characters, tables, code, diff and prompt text."""
    return [
        TextEntry(id=1, kind=EntryKind.WELCOME, text="Welcome 欢迎使用 " + LONG_EN),
        TextEntry(id=2, kind=EntryKind.NOTICE, text="Notice " + LONG_EN + LONG_ZH),
        TextEntry(id=3, kind=EntryKind.NOTICE, text="Error " + LONG_ZH, level=NoticeLevel.ERROR),
        TextEntry(
            id=4,
            kind=EntryKind.ANNOUNCEMENT,
            text="Model changed from a long name to another long name 中文文本 " + LONG_EN,
        ),
        TextEntry(id=5, kind=EntryKind.USER, text=LONG_EN + LONG_ZH),
        TextEntry(id=6, kind=EntryKind.USER, text=LONG_EN, side=True),
        RelayEntry(id=7, peer="fix-the-parser-and-more", text=LONG_EN + LONG_ZH, by_agent=True, outgoing=False),
        RelayEntry(id=8, peer="worker", text=LONG_EN, outgoing=True, note="queued"),
        WaitEntry(
            id=9, started_at=0.0, duration=12.3, tips=("a very long tip sentence with English and 中文 words " * 4,)
        ),
        WaitEntry(
            id=10,
            started_at=0.0,
            duration=8.0,
            text="Processed for 8s " + LONG_ZH + " · 09:41",
            status=EntryStatus.COMPLETED,
        ),
        ThinkingEntry(id=11, text=LONG_EN + LONG_ZH, expanded=True, duration=12.3, status=EntryStatus.COMPLETED),
        ReadEntry(
            id=12,
            call_id="c1",
            tool="read_file",
            title="Read " + "a/very/long/path/" * 8 + "app.py",
            language="python",
            lines=12,
            text="\n".join(["def f(): pass", "x" * 250, "中文" * 80]),
            duration=1.2,
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        ShellEntry(
            id=13,
            call_id="c2",
            tool="bash",
            title="Bash " + "long title " * 12,
            description="Run a very long command description " + "b" * 100,
            command="echo " + "a" * 200,
            text=LONG_EN + "\n" + LONG_ZH,
            duration=2.0,
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        EditEntry(
            id=14,
            call_id="c3",
            tool="edit",
            title="Edit " + "d/" * 60 + "app.py",
            path="src/app.py",
            added=3,
            removed=2,
            diff=(("+", "x" * 250), ("-", "y" * 250), ("@", "context line " * 30), (" ", "中文" * 80)),
            text="Updated",
            duration=1.0,
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        MessageEntry(
            id=15,
            call_id="c4",
            tool="send_message",
            title="Message to worker",
            to="worker",
            message="word " * 60 + "中文" * 30,
            text="Delivered to worker (id abc); it started a turn.",
            duration=1.0,
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        TaskEntry(
            id=16,
            call_id="c5",
            tool="task",
            title="Subagent " + "very long task title " * 8,
            activity="subagent activity " + "z" * 150,
            text=LONG_EN,
            duration=1.0,
            status=EntryStatus.RUNNING,
        ),
        ToolEntry(
            id=17,
            call_id="c6",
            tool="custom-tool",
            title="Ran " + "custom " * 30,
            text=LONG_EN,
            duration=1.0,
            status=EntryStatus.COMPLETED,
            expanded=True,
        ),
        ChangesEntry(id=18, files=(FileSummary("very/deep/" * 20 + "file.py", added=2, removed=1),)),
        ChangesEntry(
            id=19,
            files=tuple(
                FileSummary(f"very/deep/path/number/{i}/" * 4 + f"file{i}.py", added=2, removed=1) for i in range(12)
            ),
        ),
        _markdown_entry(),
    ]


def _transcript() -> Transcript:
    transcript = Transcript(clock=lambda: 0.0)
    transcript.replace(_sample_entries())
    return transcript


def _limit(entry, width: int) -> int:
    """Return the widest row this entry may paint at a viewport ``width`` columns wide."""
    presenter = DEFAULT_PRESENTERS.for_entry(entry)
    if presenter.full_width:
        return width
    left = 0 if presenter.gutter else min(CONTENT_INDENT, max(0, width - 1))
    return width - right_margin(width, left=left)


@pytest.mark.parametrize("width", [120, 60, 32, 16, 8, 5, 1])
def test_no_transcript_row_paints_inside_the_right_margin(width: int):
    transcript = _transcript()
    source = TranscriptSource(transcript, theme=DARK)

    rows = source.count(width)
    assert rows > 0
    for index in range(rows):
        row = source.line(index, width)
        entry = source.entry_at(index, width)
        assert entry is not None
        assert row.width <= _limit(entry, width), (width, index, type(entry).__name__, row.text)


@pytest.mark.parametrize("width", [1, 2, 3, 4, 5, 6, 7])
def test_the_right_margin_clamps_on_narrow_widths_without_overrunning_the_viewport(width: int):
    assert right_margin(width) <= max(0, width - 1)
    assert width - right_margin(width) >= 1
    transcript = _transcript()
    source = TranscriptSource(transcript, theme=DARK)

    for index in range(source.count(width)):
        row = source.line(index, width)
        assert 0 <= row.width <= width, (width, index, row.text)


@pytest.mark.parametrize("width", [100, 48, 24, 12])
def test_the_rendered_viewport_leaves_the_last_two_columns_untouched(width: int):
    transcript = _transcript()
    source = TranscriptSource(transcript, theme=DARK)
    height = max(1, source.count(width))
    view = TranscriptView(transcript, theme=DARK)
    app = TuiApp(view, width=width, height=height, theme=DARK)
    app.mount()
    canvas = app.render()

    assert (canvas.width, canvas.height) == (width, height)
    for y, row in enumerate(canvas.cells):
        entry = source.entry_at(y, width)
        if entry is not None and DEFAULT_PRESENTERS.for_entry(entry).full_width:
            continue
        for x in (width - 2, width - 1):
            cell = row[x]
            assert cell.character == " " and cell.style == DEFAULT_STYLE and not cell.continuation, (
                width,
                y,
                x,
                cell,
            )
    assert any(row[width - 3].character != " " for row in canvas.cells), "content uses the inner width"


def test_markdown_prose_wraps_at_the_inner_width_and_keeps_every_character():
    paragraph = " ".join(f"word{index:02d}" for index in range(80))
    entry = MarkdownEntry(id=1, kind=EntryKind.ANSWER)
    entry.markdown.append(paragraph)
    entry.text = paragraph
    transcript = Transcript(clock=lambda: 0.0)
    transcript.replace([entry])

    for width in (60, 32, 16):
        source = TranscriptSource(transcript, theme=DARK)
        content = [source.line(index, width) for index in range(source.count(width))]
        content = [row for row in content if row.text.strip()]

        assert len(content) > 1
        assert all(row.width <= width - CONTENT_RIGHT_MARGIN for row in content)
        assert "".join(row.text[CONTENT_INDENT:] for row in content) == paragraph
        assert all("…" not in row.text for row in content)


def test_wide_markdown_wraps_without_splitting_glyphs_or_passing_the_margin():
    chinese = "中文宽字符" * 20
    entry = MarkdownEntry(id=1, kind=EntryKind.ANSWER)
    entry.markdown.append(chinese)
    entry.text = chinese
    transcript = Transcript(clock=lambda: 0.0)
    transcript.replace([entry])

    for width in (40, 24, 12):
        source = TranscriptSource(transcript, theme=DARK)
        content = [source.line(index, width) for index in range(source.count(width))]
        content = [row for row in content if row.text.strip()]

        assert len(content) > 1
        assert all(row.width <= width - CONTENT_RIGHT_MARGIN for row in content)
        assert "".join(row.text[CONTENT_INDENT:] for row in content) == chinese
        assert all("…" not in row.text for row in content)


def test_markdown_tables_code_rules_and_quotes_fit_and_wrap():
    transcript = Transcript(clock=lambda: 0.0)
    transcript.replace([_markdown_entry()])

    for width in (80, 40, 24):
        source = TranscriptSource(transcript, theme=DARK)
        content = [source.line(index, width) for index in range(source.count(width))]
        content = [row for row in content if row.text.strip()]

        assert all(row.width <= width - CONTENT_RIGHT_MARGIN for row in content)
        # The thematic rule fills the inner width exactly, leaving both margins clear.
        rules = [row for row in content if set(row.text.strip()) == {"─"} and row.text.strip()]
        assert any(row.width == width - CONTENT_RIGHT_MARGIN for row in rules), (width, [row.text for row in rules])
        # The code block wraps instead of cutting: every z in the long payload survives across rows.
        assert sum(row.text.count("z") for row in content) == 80
        assert any("Name" in row.text for row in content)
        assert any("中" in row.text for row in content)
        if width >= 40:
            assert any("alpha" in row.text for row in content)
        quote = [row for row in content if row.text.strip().startswith("│")]
        assert len(quote) > 1 and all(row.width <= width - CONTENT_RIGHT_MARGIN for row in quote)


def test_long_notice_wraps_between_words_inside_the_inner_width():
    notice = " ".join(f"note{index:02d}" for index in range(40))
    transcript = Transcript(clock=lambda: 0.0)
    transcript.notice(notice)

    width = 30
    source = TranscriptSource(transcript, theme=DARK)
    rows = [source.line(index, width) for index in range(source.count(width)) if source.line(index, width).text.strip()]

    assert len(rows) > 1
    assert all(row.width <= width - CONTENT_RIGHT_MARGIN for row in rows)
    assert " ".join(row.text.strip() for row in rows) == notice
    assert all("…" not in row.text for row in rows)


def test_user_prompt_spans_full_width_while_text_keeps_inner_padding():
    text = "u" * 30
    transcript = Transcript(clock=lambda: 0.0)
    transcript.user_message(text)

    width = 30
    source = TranscriptSource(transcript, theme=DARK)
    rows = [source.line(index, width) for index in range(source.count(width))]

    assert all(row.width == width for row in rows if row.spans)
    content = [row for row in rows if row.text.strip()]
    # The surface bar spans the full viewport width (no outer right margin), while
    # text wraps past the two-cell prompt gutter.
    assert len(content) == 2
    assert "".join(row.text[2:].rstrip() for row in content) == text


def test_relay_surface_spans_full_width_while_text_keeps_inner_padding():
    text = "r" * 30
    entry = RelayEntry(id=1, peer="peer", text=text, by_agent=True, outgoing=False)
    transcript = Transcript(clock=lambda: 0.0)
    transcript.replace([entry])

    width = 30
    source = TranscriptSource(transcript, theme=DARK)
    rows = [source.line(index, width) for index in range(source.count(width))]

    assert all(row.width == width for row in rows if row.spans)
    content = [row for row in rows if row.text.strip()]
    body = content[1:]
    assert len(body) == 2
    assert "".join(row.text[2:].rstrip() for row in body) == text


def test_session_message_outcome_and_follow_hint_spend_the_whole_inner_width():
    outcome = "Delivered to worker: " + "reason " * 30
    long = MessageEntry(
        id=1,
        call_id="c1",
        tool="send_message",
        title="Message to worker",
        to="worker",
        message="word " * 40,
        text=outcome,
        duration=1.0,
        status=EntryStatus.COMPLETED,
        expanded=True,
    )
    transcript = Transcript(clock=lambda: 0.0)
    transcript.replace([long])
    width = 80
    source = TranscriptSource(transcript, theme=DARK)
    rows = [source.line(index, width) for index in range(source.count(width))]
    limit = width - CONTENT_RIGHT_MARGIN

    assert all(row.width <= limit for row in rows)
    outcomes = [row for row in rows if row.text.lstrip().startswith("\u2192")]
    assert outcomes and max(row.width for row in outcomes) == limit, [row.text for row in outcomes]

    # The inline follow hint fills the same body width as the message and outcome rows at the exact fit,
    # and moves to its own row one column narrower instead of intruding on the right margin.
    hint = MessageEntry(
        id=2,
        call_id="c2",
        tool="send_message",
        title="Message to worker",
        to="worker",
        message="hi",
        text="ok",
        duration=1.0,
        status=EntryStatus.COMPLETED,
        expanded=True,
    )
    transcript = Transcript(clock=lambda: 0.0)
    transcript.replace([hint])
    suffix = display_width(f" {SEPARATOR} {MESSAGE_FOLLOW_HINT}")
    fit = CONTENT_RIGHT_MARGIN + CONTENT_INDENT * 2 + display_width("ok") + suffix
    source = TranscriptSource(transcript, theme=DARK)
    rows = [source.line(index, fit) for index in range(source.count(fit))]
    outcome = next(row for row in rows if "\u2192 ok" in row.text)
    assert "Follow in /hub" in outcome.text
    assert outcome.width == fit - CONTENT_RIGHT_MARGIN

    source = TranscriptSource(transcript, theme=DARK)
    rows = [source.line(index, fit - 1) for index in range(source.count(fit - 1))]
    outcome = next(row for row in rows if "\u2192 ok" in row.text)
    assert "Follow in /hub" not in outcome.text
    assert rows[-1].text.strip() == MESSAGE_FOLLOW_HINT
    assert all(row.width <= fit - 1 - CONTENT_RIGHT_MARGIN for row in rows)


def test_compact_tool_groups_and_the_expand_hint_keep_the_right_margin():
    transcript = Transcript(clock=lambda: 0.0)
    for index in range(4):
        transcript.start_tool(
            f"s{index}", "bash", {"command": f"echo {index}", "description": "Run " + "very long description " * 6}
        )
        transcript.complete_tool(f"s{index}", "output " * 40, wait=False)
    transcript.set_tool_display(ToolDisplayMode.COMPACT)

    for width in (120, 60, 32, 12):
        source = TranscriptSource(transcript, theme=DARK)
        rows = [source.line(index, width) for index in range(source.count(width))]
        assert all(row.width <= width - right_margin(width) for row in rows), (width, [row.text for row in rows])
    source = TranscriptSource(transcript, theme=DARK)
    wide = [source.line(index, 120) for index in range(source.count(120))]
    assert any("(ctrl+o to expand)" in row.text for row in wide)

    transcript.start_tool("r", "bash", {"command": "echo running", "description": "Run " + "single " * 30})
    for width in (120, 60, 32):
        source = TranscriptSource(transcript, theme=DARK)
        rows = [source.line(index, width) for index in range(source.count(width))]
        assert all(row.width <= width - right_margin(width) for row in rows), (width, [row.text for row in rows])


def test_dragging_and_copying_keeps_only_the_row_text_inside_the_margin():
    text = "abcdefghij"
    transcript = Transcript(clock=lambda: 0.0)
    transcript.user_message(text)
    view = TranscriptView(transcript, theme=DARK)
    view.layout(Rect(0, 0, 20, 6))
    host = MagicMock()

    row_y = 2
    view.handle(MouseEvent(action=MouseAction.DOWN, x=2, y=row_y, button=0), host)
    view.handle(MouseEvent(action=MouseAction.MOVE, x=12, y=row_y), host)
    view.handle(MouseEvent(action=MouseAction.UP, x=12, y=row_y, button=0), host)

    assert view.selected_text() == text
    host.copy.assert_called_once_with(text)


def test_scrolled_up_transcript_draws_quiet_scrollbar_and_sets_pointer_on_hover():
    from zettcode.tui.render import Canvas

    transcript = Transcript(clock=lambda: 0.0)
    for index in range(25):
        transcript.notice(f"line {index}")
    view = TranscriptView(transcript, theme=DARK)
    view.layout(Rect(0, 0, 40, 8))
    host = MagicMock()

    # At live tail, no scrollbar clutters the right margin.
    tail_canvas = Canvas(40, 8)
    view.render(tail_canvas)
    assert all(tail_canvas.cells[row][39].character == " " for row in range(8))

    # Scrolled up: quiet 1-cell scrollbar appears on rightmost column (skipping the badge row).
    view.scroll_to(0)
    up_canvas = Canvas(40, 8)
    view.render(up_canvas)
    bar_chars = [up_canvas.cells[row][39].character for row in range(7)]
    assert "\u2503" in bar_chars and "\u2502" in bar_chars
    assert up_canvas.cells[7][39].character == " "

    # Hovering the return badge highlights it and requests a pointer cursor.
    badge = view.badge_rect()
    assert badge is not None
    view.handle(MouseEvent(action=MouseAction.MOVE, x=badge.x + 1, y=badge.y, button=3), host)
    assert view._badge_hovered is True
    host.set_pointer_shape.assert_called_with("pointer")

    # Moving onto ordinary transcript text clears the pointer cursor and badge hover.
    host.set_pointer_shape.reset_mock()
    view.handle(MouseEvent(action=MouseAction.MOVE, x=5, y=1, button=3), host)
    assert view._badge_hovered is False
    host.set_pointer_shape.assert_called_with(None)

    # Moving directly off the badge outside the transcript clears hover via clear_hover().
    host.set_pointer_shape.reset_mock()
    view.handle(MouseEvent(action=MouseAction.MOVE, x=badge.x + 1, y=badge.y, button=3), host)
    assert view._badge_hovered is True
    host.set_pointer_shape.assert_called_with("pointer")
    host.set_pointer_shape.reset_mock()
    view.clear_hover(host)
    assert view._badge_hovered is False
    host.set_pointer_shape.assert_called_with(None)

    # Scrolling to the tail via scroll_to() clears badge hover and pointer shape, and notifies scroll-state owners.
    state_events: list[bool] = []
    view._on_scroll_state_change = lambda: state_events.append(view.scrolled_up)
    app = TuiApp(view, width=40, height=8, theme=DARK)
    app.mount()
    app.render()
    view.scroll_to(0)
    badge = view.badge_rect()
    assert badge is not None
    view.handle(MouseEvent(action=MouseAction.MOVE, x=badge.x + 1, y=badge.y, button=3), app)
    assert view._badge_hovered is True and view._pointer_cursor_active is True
    view.scroll_to(10_000)
    assert view.scrolled_up is False
    assert view._badge_hovered is False
    assert view._pointer_cursor_active is False
    assert state_events[-1] is False


def test_hover_move_off_cell_cancels_pending_fold_press_and_scrolled_up_enables_hover_tracking(tmp_path, monkeypatch):
    from zettcode.app.agent.agent import TerminalAgent
    from zettcode.app.ui import ZettCodeApp
    from zettcode.cli import resolve_config

    transcript = Transcript(clock=lambda: 0.0)
    transcript.start_tool("c1", "bash", {"command": "echo hi"})
    transcript.complete_tool("c1", "line1\nline2\nline3\nline4\nline5\n", wait=False)
    tool = transcript._find_tool("c1")
    assert tool is not None and tool.expanded is False

    view = TranscriptView(transcript, theme=DARK)
    view.layout(Rect(0, 0, 50, 8))
    host = MagicMock()
    header_y = next(y for y in range(8) if view.transcript_source.target_at(view.top + y, view.line_width) is tool)
    view.handle(MouseEvent(action=MouseAction.DOWN, x=5, y=header_y, button=0), host)
    assert view._fold_press is not None
    # Passive hover move at a different cell cancels the pending fold press.
    view.handle(MouseEvent(action=MouseAction.MOVE, x=20, y=header_y + 1, button=3), host)
    assert view._fold_press is None
    view.handle(MouseEvent(action=MouseAction.UP, x=5, y=header_y, button=3), host)
    assert tool.expanded is False

    # In the default layout (sidebars hidden), scrolling up activates DECSET 1003h hover tracking
    # and returning to tail restores DECSET 1002h.
    cfg = tmp_path / "config.toml"
    cfg.write_text("[skills]\nenabled = false\n[mcp]\nenabled = false\n", encoding="utf-8")
    monkeypatch.setenv("ZETTCODE_CONFIG", str(cfg))
    shell = ZettCodeApp(TerminalAgent.preview(resolve_config(["-w", str(tmp_path)])), auto_theme=False)
    controls: list[str] = []
    shell.app.set_control_handler(controls.append)
    shell.app.resize(80, 20)
    shell.app.mount()
    shell.transcript.start_tool("c2", "bash", {"command": "echo hi"})
    shell.transcript.complete_tool("c2", "l1\nl2\nl3\nl4\nl5\n", wait=False)
    for i in range(40):
        shell.transcript.notice(f"row {i}")
    shell.app.render()
    assert shell._sidebar_visible is False
    # At live tail with both sidebars hidden, DECSET 1003 stays off to avoid idle mouse-motion wakeups.
    assert "\x1b[?1003h" not in controls
    shell.view.scroll_to(0)
    assert "\x1b[?1003h" in controls
    # While scrolled up (1003h active), hovering a foldable tool header emits OSC 22 pointer and resets on leave.
    shell.app.render()
    tool2 = shell.transcript._find_tool("c2")
    assert tool2 is not None
    fold_y = next(
        shell.view.rect.y + row
        for row in range(shell.view.rect.height)
        if shell.view.transcript_source.target_at(shell.view.top + row, shell.view.line_width) is tool2
    )
    controls.clear()
    shell.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=shell.view.rect.x + 4, y=fold_y, button=3))
    assert "\x1b]22;pointer\x1b\\" in controls
    controls.clear()
    shell.app.dispatch(MouseEvent(action=MouseAction.MOVE, x=shell.view.rect.x + 4, y=shell.view.rect.y, button=3))
    assert "\x1b]22;\x1b\\" in controls
    controls.clear()
    shell.view.scroll_end()
    assert "\x1b[?1003l\x1b[?1002h" in controls
