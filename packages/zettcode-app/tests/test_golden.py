"""Golden snapshots: any rendering change has to show up as a reviewable diff.

Expected blocks are kept inline on purpose. A golden test that wrote its own
reference file would need write access to the checkout, which tests must not
have; keeping the block in the source means the reference moves through review
like any other code.
"""

from zettcode.app import Transcript, TranscriptView
from zettcode.tui import (
    DARK,
    Column,
    CompletionItem,
    CompletionPopup,
    Dialog,
    DialogAction,
    ListItem,
    ListView,
    Span,
    StatusBar,
    Style,
    Table,
    Text,
    TextLine,
)
from zettcode.tui.testing import render_block
from zettcode.tui.widgets import Collapsible, MarkdownView
from zettcode.tui.widgets.diff import DiffView, build_unified


def test_golden_status_bar():
    assert render_block(StatusBar("left", "right"), width=16, height=1, theme=DARK) == (
        "left       right\n-- styles --\n0:0-4 fg#7a8478\n0:11-16 fg#7a8478"
    )


def test_golden_status_bar_keeps_plugin_styles():
    """A styled segment keeps its colours; a bare span inherits the bar style."""
    left = TextLine((Span("L", Style(foreground="#ff0000", bold=True)), Span("x")))

    assert render_block(StatusBar(left, "R"), width=6, height=1, theme=DARK) == (
        "Lx   R\n-- styles --\n0:0-1 b,fg#ff0000\n0:1-2 fg#7a8478\n0:5-6 fg#7a8478"
    )


def test_golden_list_view():
    view = ListView([ListItem("a", label="alpha"), ListItem("b", label="beta")])

    assert render_block(view, width=16, height=3, theme=DARK) == (
        "▸ alpha\n  beta\n\n-- styles --\n0:0-2 b,fg#83c092,bg#4a5f52\n0:2-7 b,fg#f2f5f3,bg#4a5f52\n1:0-6 fg#f2f5f3"
    )


def test_golden_table():
    table = Table([Column("Name"), Column("N", align="right")], [["alpha", "1"]])

    assert render_block(table, width=18, height=5, theme=DARK) == (
        "Name             N\n"
        "───────────   ────\n"
        "alpha            1\n"
        "───────────   ────\n"
        "\n"
        "-- styles --\n"
        "0:0-18 b,fg#f2f5f3\n"
        "1:0-18 fg#7a8478\n"
        "2:0-18 fg#f2f5f3\n"
        "3:0-18 fg#3d484d"
    )


def test_golden_dialog():
    dialog = Dialog(
        Text("rm -rf build"),
        title="Confirm",
        actions=(DialogAction("Run"), DialogAction("Abort")),
    )

    assert render_block(dialog, width=24, height=8, theme=DARK) == (
        "╭─ Confirm ────────────╮\n"
        "│rm -rf build          │\n"
        "│                      │\n"
        "│                      │\n"
        "│                      │\n"
        "│                      │\n"
        "│ Run   Abort          │\n"
        "╰──────────────────────╯\n"
        "-- styles --\n"
        "0:0-2 fg#3d484d,bg#2d353b\n"
        "0:2-11 b,fg#f2f5f3,bg#2d353b\n"
        "0:11-24 fg#3d484d,bg#2d353b\n"
        "1:0-1 fg#3d484d,bg#2d353b\n"
        "1:1-13 fg#f2f5f3,bg#2d353b\n"
        "1:13-23 bg#2d353b\n"
        "1:23-24 fg#3d484d,bg#2d353b\n"
        "2:0-1 fg#3d484d,bg#2d353b\n"
        "2:1-23 bg#2d353b\n"
        "2:23-24 fg#3d484d,bg#2d353b\n"
        "3:0-1 fg#3d484d,bg#2d353b\n"
        "3:1-23 bg#2d353b\n"
        "3:23-24 fg#3d484d,bg#2d353b\n"
        "4:0-1 fg#3d484d,bg#2d353b\n"
        "4:1-23 bg#2d353b\n"
        "4:23-24 fg#3d484d,bg#2d353b\n"
        "5:0-1 fg#3d484d,bg#2d353b\n"
        "5:1-23 bg#2d353b\n"
        "5:23-24 fg#3d484d,bg#2d353b\n"
        "6:0-1 fg#3d484d,bg#2d353b\n"
        "6:1-6 b,fg#2d353b,bg#a7c080\n"
        "6:6-7 bg#2d353b\n"
        "6:7-14 fg#9da9a0,bg#2d353b\n"
        "6:14-23 bg#2d353b\n"
        "6:23-24 fg#3d484d,bg#2d353b\n"
        "7:0-24 fg#3d484d,bg#2d353b"
    )


def test_golden_collapsible():
    assert render_block(Collapsible("Steps", Text("body")), width=16, height=3, theme=DARK) == (
        "▸ Steps\n\n\n-- styles --\n0:0-7 b,fg#a7c080"
    )


def test_golden_markdown():
    view = MarkdownView("# Title\n\n- one\n- **two**")

    assert render_block(view, width=24, height=6, theme=DARK) == (
        "Title\n"
        "\n"
        "\n"
        "  · one\n"
        "  · two\n"
        "\n"
        "-- styles --\n"
        "0:0-5 b,fg#f2f5f3\n"
        "3:0-4 fg#a7c080\n"
        "3:4-7 fg#f2f5f3\n"
        "4:0-4 fg#a7c080\n"
        "4:4-7 b,fg#f2f5f3"
    )


def test_golden_diff_gutter_and_word_emphasis():
    view = DiffView(build_unified("a\nb\nc", "a\nB\nc"))

    assert render_block(view, width=30, height=8, theme=DARK) == (
        "         │  --- a\n"
        "         │  +++ b\n"
        "         │  @@ -1,3 +1,3 @@\n"
        "   1    1│  a\n"
        "   2     │ -b\n"
        "        2│ +B\n"
        "   3    3│  c\n"
        "\n"
        "-- styles --\n"
        "0:0-9 fg#7a8478\n"
        "0:9-10 fg#3d484d\n"
        "0:11-17 fg#7a8478\n"
        "1:0-9 fg#7a8478\n"
        "1:9-10 fg#3d484d\n"
        "1:11-17 fg#7a8478\n"
        "2:0-9 fg#7a8478,bg#344042\n"
        "2:9-10 fg#5a6560,bg#344042\n"
        "2:10-11 bg#344042\n"
        "2:11-27 fg#83c092,bg#344042\n"
        "2:27-30 bg#344042\n"
        "3:0-9 fg#7a8478\n"
        "3:9-10 fg#3d484d\n"
        "3:11-13 fg#9da9a0\n"
        "4:0-9 fg#7a8478,bg#4b4146\n"
        "4:9-10 fg#656662,bg#4b4146\n"
        "4:10-11 bg#4b4146\n"
        "4:11-12 fg#e67e80,bg#4b4146\n"
        "4:12-13 fg#e67e80,bg#6a4d52\n"
        "4:13-30 bg#4b4146\n"
        "5:0-9 fg#7a8478,bg#414b46\n"
        "5:9-10 fg#606a62,bg#414b46\n"
        "5:10-11 bg#414b46\n"
        "5:11-12 fg#a7c080,bg#414b46\n"
        "5:12-13 fg#a7c080,bg#556252\n"
        "5:13-30 bg#414b46\n"
        "6:0-9 fg#7a8478\n"
        "6:9-10 fg#3d484d\n"
        "6:11-13 fg#9da9a0"
    )


def test_golden_transcript_blocks():
    transcript = Transcript(clock=lambda: 0.0)
    transcript.welcome("hi")
    transcript.begin_turn("find the bug")
    transcript.start_thinking()
    transcript.append_thinking("weighing options")
    transcript.complete_thinking()
    transcript.start_tool("1", "read_file", {"path": "app.py"})
    transcript.complete_tool("1", "line one\nline two")
    transcript.append_answer("# Result\n\nFixed `parse`.")
    transcript.settle_wait("Processed for 1.2 s \u00b7 09:41")

    assert render_block(TranscriptView(transcript, theme=DARK), width=44, height=18, theme=DARK) == (
        "    ◈ hi\n"
        "\n"
        "\n"
        "› find the bug\n"
        "\n"
        "\n"
        "▸ Thought for 0.0 s\n"
        "\n"
        "✓ Read app.py · 2 lines  0.0 s ▸\n"
        "  │ line one\n"
        "  └ line two\n"
        "\n"
        "  Result\n"
        "\n"
        "\n"
        "  Fixed parse.\n"
        "\n"
        "  Processed for 1.2 s \u00b7 09:41\n"
        "-- styles --\n"
        "0:0-6 b,fg#a7c080\n"
        "0:6-8 b,fg#f2f5f3\n"
        "2:0-44 fg#f2f5f3,bg#343f44\n"
        "3:0-1 b,fg#a7c080,bg#343f44\n"
        "3:1-44 fg#f2f5f3,bg#343f44\n"
        "4:0-44 fg#f2f5f3,bg#343f44\n"
        "6:0-2 fg#7a8478\n"
        "6:2-9 fg#9da9a0\n"
        "6:9-19 fg#7a8478\n"
        "8:0-2 fg#a7c080\n"
        "8:2-6 b,fg#f9e2af\n"
        "8:6-13 fg#f2f5f3\n"
        "8:13-23 fg#9da9a0\n"
        "8:23-30 fg#7a8478\n"
        "8:30-32 fg#9da9a0\n"
        "9:0-4 fg#3d484d\n"
        "9:4-12 fg#f2f5f3\n"
        "10:0-4 fg#3d484d\n"
        "10:4-12 fg#f2f5f3\n"
        "12:0-8 b,fg#f2f5f3\n"
        "15:0-8 fg#f2f5f3\n"
        "15:8-13 fg#9bddad\n"
        "15:13-14 fg#f2f5f3\n"
        "17:0-2 fg#7a8478\n"
        "17:2-21 fg#9da9a0\n"
        "17:21-24 fg#3d484d\n"
        "17:24-29 fg#7a8478"
    )


def test_user_prompt_surface_wraps_and_spans_full_width():
    transcript = Transcript(clock=lambda: 0.0)
    transcript.begin_turn("abcdef" * 2)
    source = TranscriptView(transcript, theme=DARK).transcript_source
    user_rows = [source.line(index, 12) for index in range(5)]

    # The arrow sits flush left and the highlighted bar spans the full viewport
    # width edge-to-edge (no right margin gap), keeping inner text padding inside.
    assert [line.text.strip() for line in user_rows] == ["", "", "\u203a abcdefab", "cdef", ""]
    assert all(len(line.text) == 12 for line in user_rows[1:])
    assert all(line.spans[0].style.background == DARK.surface_alt for line in user_rows[1:])


def test_golden_completion_popup():
    """The slash menu: a command column, a muted description, a full-width band."""
    popup = CompletionPopup(
        [
            CompletionItem("/new", description="start a fresh session"),
            CompletionItem("/resume", description="resume a session: /resume [id]"),
        ]
    )

    assert render_block(popup, width=44, height=4, theme=DARK) == (
        "\u258e/new     start a fresh session\n"
        " /resume  resume a session: /resume [id]\n"
        "\n"
        "\n"
        "-- styles --\n"
        "0:0-1 fg#83c092,bg#4a5f52\n"
        "0:1-10 b,fg#f2f5f3,bg#4a5f52\n"
        "0:10-31 fg#c8cfca,bg#4a5f52\n"
        "0:31-44 b,fg#f2f5f3,bg#4a5f52\n"
        "1:0-8 fg#f2f5f3,bg#2d353b\n"
        "1:8-10 bg#2d353b\n"
        "1:10-40 fg#9da9a0,bg#2d353b\n"
        "1:40-44 bg#2d353b"
    )
