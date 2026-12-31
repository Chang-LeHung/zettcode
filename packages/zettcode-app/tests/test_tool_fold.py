"""Tests for bash description presentation, compact tool-call folding, Ctrl+O shortcut, and config."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from zettcode.app.agent.conversation.external_tools import open_external_tool
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.ui.widgets.transcript import TranscriptSource
from zettcode.config import load_config
from zettcode.plugin_api.entries import (
    DeleteEntry,
    EditEntry,
    EntryStatus,
    MessageEntry,
    ReadEntry,
    ShellEntry,
    ToolEntry,
    WriteEntry,
)
from zettcode.plugin_api.presenters import ToolDisplayMode
from zettcode.presenters.labels import shortcut_choices
from zettcode.presenters.presenters import DEFAULT_PRESENTERS, render_entry
from zettcode.presenters.text import TOOL_PREVIEW_ROWS
from zettcode.tui import DARK, KeyEvent


def _lines(entry: ToolEntry, *, width: int = 80, mode: ToolDisplayMode = ToolDisplayMode.DETAILED) -> list[str]:
    presenters = DEFAULT_PRESENTERS.with_tool_display(mode)
    return [line.text for line in render_entry(entry, width, DARK, 0, presenters=presenters)]


# -- bash description and ShellPresenter -------------------------------------------------------------------------


def test_shell_tool_uses_description_in_title_and_renders_command_in_body():
    transcript = Transcript()
    transcript.start_tool(
        "c1",
        "bash",
        {"command": "pytest -q", "description": "Run unit tests", "work_dir": "packages/zettcode-app"},
    )
    transcript.complete_tool("c1", "31 passed in 1.2s")

    entry = transcript.entries[0]
    assert isinstance(entry, ShellEntry)
    assert entry.description == "Run unit tests"
    assert entry.command == "pytest -q"
    assert entry.work_dir == "packages/zettcode-app"
    assert entry.title.startswith("Bash Run unit tests")
    assert "packages/zettcode-app" in entry.title

    detailed = _lines(entry, mode=ToolDisplayMode.DETAILED)
    assert any("Bash Run unit tests" in row for row in detailed)
    assert any("$ pytest -q" in row for row in detailed)
    assert any("31 passed in 1.2s" in row for row in detailed)


def test_shell_tool_with_description_and_empty_output_is_still_foldable():
    transcript = Transcript()
    transcript.start_tool("c1", "bash", {"command": "mkdir -p build", "description": "Create build directory"})
    transcript.complete_tool("c1", "")

    entry = transcript.entries[0]
    assert isinstance(entry, ShellEntry)
    assert entry.foldable

    detailed = _lines(entry, mode=ToolDisplayMode.DETAILED)
    assert any("$ mkdir -p build" in row for row in detailed)

    compact = _lines(entry, mode=ToolDisplayMode.COMPACT)
    assert len(compact) == 2  # leading blank line + single heading row
    assert "Bash Create build directory" in compact[1]
    assert not any("$ mkdir -p build" in row for row in compact)


def test_shell_tool_without_description_keeps_command_as_title_without_duplicating():
    transcript = Transcript()
    transcript.start_tool("c1", "bash", {"command": "git status --short"})
    transcript.complete_tool("c1", "M README.md")

    entry = transcript.entries[0]
    assert isinstance(entry, ShellEntry)
    assert entry.description == ""
    assert entry.title == "Bash git status --short"

    detailed = _lines(entry, mode=ToolDisplayMode.DETAILED)
    assert not any("$ git status --short" in row for row in detailed)
    assert any("M README.md" in row for row in detailed)


def test_external_bash_tools_carry_description_into_shell_entry():
    claude = open_external_tool(
        "claude-code",
        "Bash",
        {"command": "git diff --stat", "description": "Inspect diff summary"},
        id=1,
        call_id="c1",
        now=0.0,
    )
    assert isinstance(claude, ShellEntry)
    assert claude.description == "Inspect diff summary"
    assert claude.command == "git diff --stat"
    assert "Inspect diff summary" in claude.title

    agy = open_external_tool(
        "agy",
        "run_command",
        {"CommandLine": "ruff check .", "toolSummary": "Run ruff lint"},
        id=2,
        call_id="c2",
        now=0.0,
    )
    assert isinstance(agy, ShellEntry)
    assert agy.description == "Run ruff lint"
    assert agy.command == "ruff check ."
    assert "Run ruff lint" in agy.title


# -- compact tool display mode across all tool presenters --------------------------------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        ShellEntry(
            id=1,
            call_id="c1",
            tool="bash",
            title="Bash Run tests",
            command="pytest",
            description="Run tests",
            text="line1\nline2\nline3",
            status=EntryStatus.COMPLETED,
        ),
        ReadEntry(
            id=2,
            call_id="c2",
            tool="read_file",
            title="Read app.py",
            text="import os\nprint(1)\n",
            lines=2,
            language="python",
            status=EntryStatus.COMPLETED,
        ),
        EditEntry(
            id=3,
            call_id="c3",
            tool="edit",
            title="Edit app.py",
            path="app.py",
            added=2,
            removed=1,
            diff=(("-", "old"), ("+", "new1"), ("+", "new2")),
            text="Updated app.py",
            status=EntryStatus.COMPLETED,
        ),
        WriteEntry(
            id=4,
            call_id="c4",
            tool="write_file",
            title="Write new.py",
            path="new.py",
            added=3,
            diff=(("+", "a"), ("+", "b"), ("+", "c")),
            text="Wrote new.py",
            status=EntryStatus.COMPLETED,
        ),
        DeleteEntry(
            id=5,
            call_id="c5",
            tool="delete_file",
            title="Deleted old.py",
            path="old.py",
            text="Deleted old.py",
            status=EntryStatus.COMPLETED,
        ),
        ToolEntry(
            id=6,
            call_id="c6",
            tool="grep",
            title="Searched TODO in src",
            text="src/a.py:1: TODO\nsrc/b.py:2: TODO",
            status=EntryStatus.COMPLETED,
        ),
        MessageEntry(
            id=7,
            call_id="c7",
            tool="send_message",
            title="Sent to @worker",
            to="worker",
            message="Please check the build",
            text="Delivered to worker",
            status=EntryStatus.COMPLETED,
        ),
        ToolEntry(
            id=8,
            call_id="c8",
            tool="custom_tool",
            title="Ran custom_tool",
            text="payload line 1\npayload line 2",
            status=EntryStatus.COMPLETED,
        ),
    ],
)
def test_compact_mode_folds_every_tool_presenter_to_a_single_line(entry: ToolEntry):
    compact = _lines(entry, width=80, mode=ToolDisplayMode.COMPACT)
    assert len(compact) == 2  # leading gap + single heading line

    # Individually expanding the entry shows its body even while compact mode is active.
    entry.expanded = True
    expanded = _lines(entry, width=80, mode=ToolDisplayMode.COMPACT)
    assert len(expanded) > 2


def test_compact_mode_keeps_single_line_error_summary_for_failed_tools():
    failed = ShellEntry(
        id=1,
        call_id="c1",
        tool="bash",
        title="Bash Run tests",
        command="pytest",
        description="Run tests",
        text="\nCommand exited with code 1\nFAILED test_foo.py::test_bar\ntraceback...",
        status=EntryStatus.FAILED,
    )

    compact = _lines(failed, width=80, mode=ToolDisplayMode.COMPACT)
    assert len(compact) == 3  # leading gap + heading + 1-line error summary
    assert "Bash Run tests" in compact[1]
    assert "Command exited with code 1" in compact[2]
    assert "traceback" not in "\n".join(compact)


def test_compact_mode_drops_ctrl_o_hint_when_width_is_tight():
    transcript = Transcript()
    transcript.start_tool("c1", "grep", {"pattern": "very_long_symbol_name", "path": "packages/zettcode-app"})
    transcript.complete_tool("c1", "match 1\nmatch 2", wait=False)
    transcript.set_tool_display(ToolDisplayMode.COMPACT)

    source = TranscriptSource(transcript, theme=DARK)
    wide = [source.line(i, 100).text for i in range(source.count(100))]
    assert any("(ctrl+o to expand)" in row for row in wide)

    narrow = [source.line(i, 30).text for i in range(source.count(30))]
    assert len(narrow) == 2
    assert not any("ctrl+o" in row for row in narrow)


# -- grouped multi-tool folding ----------------------------------------------------------------------------------


def _source_lines(transcript: Transcript, width: int = 100) -> list[str]:
    source = TranscriptSource(transcript, theme=DARK)
    return [source.line(i, width).text for i in range(source.count(width))]


def test_compact_mode_groups_consecutive_workflow_runs_with_single_trailing_hint():
    transcript = Transcript()
    # Explore run (read + grep + read)
    transcript.start_tool("e1", "read_file", {"file_path": "src/app.py"})
    transcript.complete_tool("e1", "a\nb\n", wait=False)
    transcript.start_tool("e2", "grep", {"pattern": "ToolPresenter", "path": "packages/"})
    transcript.complete_tool("e2", "hit 1\nhit 2", wait=False)
    transcript.start_tool("e3", "read_file", {"file_path": "src/keys.py"})
    transcript.complete_tool("e3", "c\nd\n", wait=False)
    # Change run (edit + write)
    transcript.start_tool("c1", "edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "a1\na2"})
    transcript.complete_tool("c1", "Updated src/app.py", wait=False)
    transcript.start_tool("c2", "write_file", {"file_path": "src/new.py", "content": "x = 1\ny = 2\n"})
    transcript.complete_tool("c2", "Wrote src/new.py", wait=False)
    # Shell run (3 commands)
    transcript.start_tool("s1", "bash", {"command": "git status", "description": "Check status"})
    transcript.complete_tool("s1", "clean", wait=False)
    transcript.start_tool("s2", "bash", {"command": "ruff check .", "description": "Lint code"})
    transcript.complete_tool("s2", "ok", wait=False)
    transcript.start_tool("s3", "bash", {"command": "pytest -q", "description": "Run unit tests"})
    transcript.complete_tool("s3", "61 passed", wait=False)

    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    rows = _source_lines(transcript, width=120)

    # Leading blank line + 3 tightly stacked group rows (no blank lines between them).
    assert len(rows) == 4
    assert rows[0] == ""
    assert "Explored 2 files, 1 search" in rows[1]
    assert "app.py" in rows[1]
    assert "Edited 2 files" in rows[2]
    assert "+4" in rows[2] and "-1" in rows[2]
    assert "Ran 3 commands" in rows[3]
    assert "Run unit tests · +2" in rows[3]

    # Trailing expand hint appears exactly once, on the last grouped row.
    hint_rows = [row for row in rows if "(ctrl+o to expand)" in row]
    assert len(hint_rows) == 1
    assert hint_rows[0] == rows[3]


def test_compact_mode_keeps_failed_and_running_tools_ungrouped():
    transcript = Transcript()
    transcript.start_tool("s1", "bash", {"command": "echo 1", "description": "Step 1"})
    transcript.complete_tool("s1", "1", wait=False)
    transcript.start_tool("s2", "bash", {"command": "echo 2", "description": "Step 2"})
    transcript.complete_tool("s2", "2", wait=False)
    transcript.start_tool("s3", "bash", {"command": "pytest", "description": "Run tests"})
    transcript.complete_tool("s3", "Command exited with code 1\nFAILED test_a", status=EntryStatus.FAILED, wait=False)
    transcript.start_tool("s4", "bash", {"command": "gh pr checks", "description": "Watch CI"})

    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    rows = _source_lines(transcript, width=120)

    # [blank, Ran 2 commands, failed heading, failed 1-line summary, running heading]
    assert len(rows) == 5
    assert "Ran 2 commands" in rows[1]
    assert "Bash Run tests" in rows[2]
    assert "Command exited with code 1" in rows[3]
    assert "Bash Watch CI" in rows[4]
    assert "(ctrl+o to expand)" in rows[4]
    assert "(ctrl+o to expand)" not in rows[1]


def test_expanding_one_group_in_compact_mode_leaves_other_groups_collapsed():
    transcript = Transcript()
    transcript.start_tool("r1", "read_file", {"file_path": "a.py"})
    transcript.complete_tool("r1", "line1\n", wait=False)
    transcript.start_tool("r2", "read_file", {"file_path": "b.py"})
    transcript.complete_tool("r2", "line2\n", wait=False)
    transcript.start_tool("s1", "bash", {"command": "echo 1", "description": "First"})
    transcript.complete_tool("s1", "1", wait=False)
    transcript.start_tool("s2", "bash", {"command": "echo 2", "description": "Second"})
    transcript.complete_tool("s2", "2", wait=False)

    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    source = TranscriptSource(transcript, theme=DARK)
    # Row 1 is the Read group, Row 2 is the Shell group.
    from zettcode.presenters.groups import ToolGroup

    read_group = source.target_at(1, 100)
    shell_group = source.target_at(2, 100)
    assert isinstance(read_group, ToolGroup) and read_group.key == "explore"
    assert isinstance(shell_group, ToolGroup) and shell_group.key == "shell"

    # Expand only the shell group.
    assert transcript.expand_group(shell_group.group_id) is True
    rows = _source_lines(transcript, width=100)
    assert any("Read 2 files" in row for row in rows)
    assert not any("Ran 2 commands" in row for row in rows)
    assert any("Bash First" in row for row in rows)
    assert any("Bash Second" in row for row in rows)
    assert any("$ echo 1" in row for row in rows)

    # Toggling back to DETAILED and COMPACT clears single-group expansions.
    transcript.toggle_tool_display()
    transcript.toggle_tool_display()
    recollapsed = _source_lines(transcript, width=100)
    assert any("Read 2 files" in row for row in recollapsed)
    assert any("Ran 2 commands" in row for row in recollapsed)


def test_compact_mode_groups_collab_and_custom_tools_and_preserves_ask_user():
    transcript = Transcript()
    transcript.start_tool("m1", "send_message", {"to": "worker", "message": "hi"})
    transcript.complete_tool("m1", "Delivered", wait=False)
    transcript.start_tool("m2", "send_message", {"to": "reviewer", "message": "review"})
    transcript.complete_tool("m2", "Delivered", wait=False)
    transcript.start_tool("q1", "ask_user", {"question": "Proceed?"})
    transcript.complete_tool("q1", "Yes", wait=False)
    transcript.start_tool("x1", "mcp_fetch", {"url": "https://a"})
    transcript.complete_tool("x1", "ok", wait=False)
    transcript.start_tool("x2", "mcp_fetch", {"url": "https://b"})
    transcript.complete_tool("x2", "ok", wait=False)

    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    rows = _source_lines(transcript, width=120)
    assert any("Collaborated 2 calls" in row for row in rows)
    assert any("Proceed?" in row for row in rows)
    assert any("Ran 2 mcp_fetch calls" in row for row in rows)


def test_expanding_child_entry_inside_expanded_group_keeps_siblings_expanded():
    transcript = Transcript()
    for i in range(3):
        transcript.start_tool(f"s{i}", "bash", {"command": f"echo {i}", "description": f"Step {i}"})
        transcript.complete_tool(f"s{i}", "\n".join(f"out {i}-{k}" for k in range(10)), wait=False)

    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    first, second, third = transcript.entries
    assert transcript.expand_group(first.id) is True

    # Expanding the first entry inside the expanded group must not re-collapse [second, third].
    assert transcript.toggle(first.id) is True
    rows = _source_lines(transcript, width=100)
    assert not any("Ran 2 commands" in row for row in rows)
    assert any("Bash Step 0" in row for row in rows)
    assert any("Bash Step 1" in row for row in rows)
    assert any("Bash Step 2" in row for row in rows)
    assert any("out 0-8" in row for row in rows)

    # Expanding the middle entry also keeps both neighbours expanded in detailed mode.
    assert transcript.toggle(first.id) is True
    assert transcript.toggle(second.id) is True
    rows = _source_lines(transcript, width=100)
    assert not any("Ran 2 commands" in row for row in rows)
    assert any("out 0-0" in row for row in rows)
    assert any("out 1-8" in row for row in rows)
    assert any("out 2-0" in row for row in rows)


def test_clear_and_replace_reset_expanded_groups():
    transcript = Transcript()
    transcript.start_tool("s1", "bash", {"command": "echo 1", "description": "One"})
    transcript.complete_tool("s1", "1", wait=False)
    transcript.start_tool("s2", "bash", {"command": "echo 2", "description": "Two"})
    transcript.complete_tool("s2", "2", wait=False)
    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    assert transcript.expand_group(transcript.entries[0].id) is True
    assert transcript.expanded_groups

    transcript.clear()
    assert not transcript.expanded_groups

    transcript.start_tool("s1", "bash", {"command": "echo 1", "description": "One"})
    transcript.complete_tool("s1", "1", wait=False)
    transcript.start_tool("s2", "bash", {"command": "echo 2", "description": "Two"})
    transcript.complete_tool("s2", "2", wait=False)
    assert transcript.expand_group(transcript.entries[0].id) is True
    transcript.replace([])
    assert not transcript.expanded_groups


def test_expanded_standalone_tool_does_not_steal_ctrl_o_hint():
    transcript = Transcript()
    transcript.start_tool("r1", "read_file", {"file_path": "a.py"})
    transcript.complete_tool("r1", "a\n", wait=False)
    transcript.start_tool("r2", "read_file", {"file_path": "b.py"})
    transcript.complete_tool("r2", "b\n", wait=False)
    transcript.start_tool("s1", "bash", {"command": "echo hi", "description": "Say hi"})
    transcript.complete_tool("s1", "hi", wait=False)

    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    standalone = transcript.entries[2]
    assert transcript.toggle(standalone.id) is True

    rows = _source_lines(transcript, width=120)
    read_row = next(row for row in rows if "Read 2 files" in row)
    bash_row = next(row for row in rows if "Bash Say hi" in row)
    assert "(ctrl+o to expand)" in read_row
    assert "(ctrl+o to expand)" not in bash_row


def test_skipped_tools_and_unmapped_external_tools_are_not_misgrouped():
    from zettcode.presenters.groups import ToolGroup, tool_group_key

    with pytest.raises(ValueError):
        ToolGroup(key="shell", entries=())

    transcript = Transcript()
    transcript.start_tool("e1", "edit", {"file_path": "a.py", "old_string": "a", "new_string": "b\nc"})
    transcript.complete_tool("e1", "Updated a.py", wait=False)
    transcript.start_tool("e2", "edit", {"file_path": "b.py", "old_string": "x", "new_string": "y\nz"})
    transcript.complete_tool("e2", "Declined", status=EntryStatus.SKIPPED, wait=False)
    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    rows = _source_lines(transcript, width=120)
    assert not any("Edited 2 files" in row for row in rows)

    unmapped = ToolEntry(
        id=99,
        call_id="ext1",
        tool="bash",
        title="bash",
        external_arguments='{"x": 1}',
        external_family=None,
        status=EntryStatus.COMPLETED,
    )
    assert tool_group_key(unmapped) == "tool:bash"


def test_transcript_view_click_expands_tool_group():
    from zettcode.app.ui.widgets.transcript import TranscriptView
    from zettcode.tui import MouseAction, MouseEvent, Rect

    transcript = Transcript()
    transcript.start_tool("s1", "bash", {"command": "echo 1", "description": "One"})
    transcript.complete_tool("s1", "1", wait=False)
    transcript.start_tool("s2", "bash", {"command": "echo 2", "description": "Two"})
    transcript.complete_tool("s2", "2", wait=False)
    transcript.set_tool_display(ToolDisplayMode.COMPACT)

    view = TranscriptView(transcript, theme=DARK)
    view.layout(Rect(0, 0, 100, 20))
    host = MagicMock()

    # Stationary click on row 1 (the collapsed "Ran 2 commands" group) expands that group.
    view.handle(MouseEvent(action=MouseAction.DOWN, x=4, y=1, button=0), host)
    assert view.handle(MouseEvent(action=MouseAction.UP, x=4, y=1, button=0), host) is True
    assert transcript.entries[0].id in transcript.expanded_groups


def test_expanding_group_following_individually_expanded_same_family_entry():
    transcript = Transcript()
    for i in range(3):
        transcript.start_tool(f"s{i}", "bash", {"command": f"echo {i}", "description": f"Step {i}"})
        transcript.complete_tool(f"s{i}", f"out {i}", wait=False)

    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    first, second, _third = transcript.entries
    # Individually expand the first entry; [second, third] form a collapsed ToolGroup(group_id=second.id).
    assert transcript.toggle(first.id) is True
    assert any("Ran 2 commands" in row for row in _source_lines(transcript, width=100))

    # Clicking that collapsed sub-group must expand [second, third].
    assert transcript.expand_group(second.id) is True
    rows = _source_lines(transcript, width=100)
    assert not any("Ran 2 commands" in row for row in rows)
    assert any("Bash Step 1" in row for row in rows)
    assert any("Bash Step 2" in row for row in rows)


def test_transcript_toggle_tool_display_switches_between_compact_and_preview():
    transcript = Transcript()
    transcript.start_tool("c1", "grep", {"pattern": "foo"})
    transcript.complete_tool("c1", "\n".join(f"match {i}" for i in range(20)), wait=False)
    entry = transcript.entries[0]
    assert isinstance(entry, ToolEntry)

    source = TranscriptSource(transcript, theme=DARK)
    # Default detailed mode shows preview rows + omission note.
    detailed_count = source.count(80)
    assert detailed_count == 2 + TOOL_PREVIEW_ROWS + 1

    # Manually expand, then toggle to compact: compact mode resets expanded and folds to 1 line.
    assert transcript.toggle(entry.id)
    assert entry.expanded is True
    assert transcript.toggle_tool_display() is ToolDisplayMode.COMPACT
    assert entry.expanded is False
    assert source.count(80) == 2

    # Toggle back to detailed: returns to preview mode (5 rows + omission note).
    assert transcript.toggle_tool_display() is ToolDisplayMode.DETAILED
    assert source.count(80) == detailed_count


# -- shortcut hints and configuration ----------------------------------------------------------------------------


def test_shortcut_choices_advertise_ctrl_o_in_both_modes():
    detailed = shortcut_choices(tools_compact=False)
    assert "Ctrl+O fold tools" in detailed
    assert "Ctrl+O expand tools" not in detailed

    compact = shortcut_choices(tools_compact=True)
    assert compact[0] == "Ctrl+O expand tools"
    assert "Ctrl+O fold tools" not in compact

    busy_compact = shortcut_choices(interrupt="Ctrl+C interrupt", tools_compact=True)
    assert busy_compact[0] == "Ctrl+C interrupt"
    assert busy_compact[1] == "Ctrl+O expand tools"


def test_shortcut_choices_lead_with_ctrl_o_when_the_conversation_has_tools():
    hints = shortcut_choices(tools=True)
    assert hints[0] == "Ctrl+O fold tools"
    assert "PgUp/PgDn scroll" in hints and "jump to message" in hints[1]
    compact = shortcut_choices(tools=True, tools_compact=True)
    assert compact[0] == "Ctrl+O expand tools"
    busy = shortcut_choices(interrupt="Ctrl+C interrupt", tools=True)
    assert busy[0] == "Ctrl+C interrupt" and busy[1] == "Ctrl+O fold tools"
    assert shortcut_choices(tools=False, tools_compact=False)[0].endswith("jump to message")


def test_the_transcript_keeps_its_foldable_tool_flag_in_step_with_edits():
    transcript = Transcript()
    assert transcript.has_foldable_tools is False

    transcript.start_tool("c1", "bash", {"command": "echo hi"})
    assert transcript.has_foldable_tools is False, "a running tool has no body to fold yet"
    transcript.complete_tool("c1", "hi", wait=False)
    assert transcript.has_foldable_tools is True

    transcript.start_tool("c2", "bash", {"command": "echo bye"})
    assert transcript.has_foldable_tools is True
    interrupted = Transcript()
    interrupted.start_tool("c3", "bash", {"command": "echo bye"})
    assert interrupted.has_foldable_tools is False
    interrupted.finish_running_rows("Result unavailable (session interrupted)")
    assert interrupted.has_foldable_tools is True, "closing a running tool gives it a body"

    trimmed = Transcript(max_entries=1)
    trimmed.start_tool("t1", "bash", {"command": "echo hi"})
    trimmed.complete_tool("t1", "hi", wait=False)
    assert trimmed.has_foldable_tools is True
    for index in range(12):
        trimmed.start_tool(f"x{index}", "read_file", {"file_path": "empty.py"})
        trimmed.complete_tool(f"x{index}", "", wait=False)
    assert all(entry.call_id != "t1" for entry in trimmed.entries), "the foldable row was trimmed away"
    assert trimmed.has_foldable_tools is False

    transcript.clear()
    assert transcript.has_foldable_tools is False


def test_config_reads_and_validates_transcript_tool_display(tmp_path: Path):
    cfg_file = tmp_path / "zettcode.toml"
    cfg_file.write_text(
        """
[transcript]
tool_display = "compact"
""",
        encoding="utf-8",
    )
    loaded = load_config(tmp_path, path=cfg_file, require_models=False)
    assert loaded.tool_display == "compact"

    cfg_file.write_text(
        """
[transcript]
tool_display = "invalid"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="tool_display"):
        load_config(tmp_path, path=cfg_file, require_models=False)


def test_ctrl_o_keybinding_toggles_tool_display_in_shell(tmp_path: Path):
    from zettcode.app.ui.app import ZettCodeApp
    from zettcode.app.ui.keys import KeysMixin
    from zettcode.app.ui.shell import PAGE_SCREEN, TOAST_SCREEN

    class FakeHost:
        def __init__(self) -> None:
            self.invalidated = 0

        def invalidate(self) -> None:
            self.invalidated += 1

    main_layer = MagicMock(name="main", interactive=True)
    main_layer.name = "main"
    page_layer = MagicMock(name=PAGE_SCREEN, interactive=True)
    page_layer.name = PAGE_SCREEN
    toast_layer = MagicMock(name=TOAST_SCREEN, interactive=False)
    toast_layer.name = TOAST_SCREEN

    shell = object.__new__(ZettCodeApp)
    shell._transcript = Transcript()
    shell._primary_transcript = shell._transcript
    shell._transcript.start_tool("c1", "bash", {"command": "echo hi", "description": "Say hi"})
    shell._transcript.complete_tool("c1", "hi", wait=False)
    shell.app = MagicMock()
    shell.app.screens = [main_layer]
    flashes: list[str] = []
    shell.flash = lambda text, **_kw: flashes.append(text)  # type: ignore[method-assign]
    host = FakeHost()

    assert KeysMixin._toggle_tool_display(shell, KeyEvent(key="ctrl_o"), host) is True  # type: ignore[arg-type]
    assert shell.transcript.presenters.tool_display is ToolDisplayMode.COMPACT
    assert flashes[-1] == "Tools folded — Ctrl+O to expand"
    assert host.invalidated == 1

    # A paint-only toast sitting above a modal page must not bypass the modal guard.
    shell.app.screens = [main_layer, page_layer, toast_layer]
    assert KeysMixin._toggle_tool_display(shell, KeyEvent(key="ctrl_o"), host) is False  # type: ignore[arg-type]
    assert shell.transcript.presenters.tool_display is ToolDisplayMode.COMPACT

    shell.app.screens = [main_layer]
    assert KeysMixin._toggle_tool_display(shell, KeyEvent(key="ctrl_o"), host) is True  # type: ignore[arg-type]
    assert shell.transcript.presenters.tool_display is ToolDisplayMode.DETAILED
    assert flashes[-1] == "Tools expanded — Ctrl+O to fold"
    assert host.invalidated == 2

    # A secondary session's transcript is the visible one: folding its tools moves the primary's display too.
    primary = shell._transcript
    secondary = Transcript()
    secondary_before = secondary.presenters.tool_display
    shell._primary_transcript = primary
    shell._transcript = secondary
    assert KeysMixin._toggle_tool_display(shell, KeyEvent(key="ctrl_o"), host) is True  # type: ignore[arg-type]
    assert secondary.presenters.tool_display is not secondary_before
    assert primary.presenters.tool_display is secondary.presenters.tool_display


def test_shell_restate_tool_normalizes_blank_and_removed_fields():
    transcript = Transcript()
    transcript.start_tool("c1", "bash", {"command": "echo a", "description": "Initial desc", "work_dir": "sub"})
    transcript.restate_tool("c1", {"command": "echo b", "description": "   "})
    transcript.complete_tool("c1", "b", wait=False)

    entry = transcript.entries[0]
    assert isinstance(entry, ShellEntry)
    assert entry.command == "echo b"
    assert entry.description == ""
    assert entry.work_dir == ""
    assert entry.title == "Bash echo b"

    detailed = _lines(entry, mode=ToolDisplayMode.DETAILED)
    assert not any("$ echo b" in row for row in detailed)


def test_shell_description_sanitizes_ansi_and_newlines():
    transcript = Transcript()
    transcript.start_tool(
        "c1",
        "bash",
        {"command": "echo hi", "description": "\x1b[31mLine one\nLine two\x1b[0m", "work_dir": "dir\nname"},
    )
    transcript.complete_tool("c1", "hi", wait=False)

    entry = transcript.entries[0]
    assert "\x1b" not in entry.title
    assert "\n" not in entry.title
    assert "Line one ⏎ Line two" in entry.title
    assert "dir ⏎ name" in entry.title


def test_shell_presenter_truncates_multiline_command_in_preview_and_handles_narrow_width():
    entry = ShellEntry(
        id=1,
        call_id="c1",
        tool="bash",
        title="Bash Run multi-line script",
        command="echo 1\necho 2\necho 3\necho 4",
        description="Run multi-line script",
        text="1\n2\n3\n4",
        status=EntryStatus.COMPLETED,
    )
    detailed = _lines(entry, width=80, mode=ToolDisplayMode.DETAILED)
    assert any("$ echo 1" in row for row in detailed)
    assert any("2 more rows" in row for row in detailed)

    entry.expanded = True
    expanded = _lines(entry, width=80, mode=ToolDisplayMode.DETAILED)
    assert any("echo 4" in row for row in expanded)

    entry.expanded = False
    narrow = _lines(entry, width=10, mode=ToolDisplayMode.COMPACT)
    assert len(narrow) == 2


def test_boot_frame_respects_compact_tool_display_config(tmp_path: Path):
    from zettcode.app.ui.boot import boot_tree
    from zettcode.presenters import labels
    from zettcode.tui import TuiApp

    cfg = tmp_path / "zettcode.toml"
    cfg.write_text('[transcript]\ntool_display = "compact"\n', encoding="utf-8")
    assert labels.tools_compact(cfg) is True

    app = TuiApp(boot_tree(tmp_path, tools_compact=labels.tools_compact(cfg)))
    app.resize(80, 24)
    app.mount()
    bottom = "".join(cell.character for cell in app.render().cells[-1])
    assert "Ctrl+O expand tools" in bottom


def test_compact_mode_hides_settled_thinking_and_streams_running_thinking_and_bash():
    transcript = Transcript()
    transcript.set_tool_display(ToolDisplayMode.COMPACT)

    # Running thinking shows a rolling live tail even in compact mode.
    transcript.start_thinking()
    transcript.append_thinking("\n".join(f"thought step {i}" for i in range(8)))
    running_think = _source_lines(transcript, width=80)
    assert any("thought step 7" in row and "┆" not in row for row in running_think)
    assert not any("thought step 0" in row for row in running_think)

    # Once thinking settles in compact mode, it collapses out of sight cleanly.
    transcript.complete_thinking()
    settled_think = _source_lines(transcript, width=80)
    assert not any("Thinking" in row or "Thought" in row for row in settled_think)

    # Switching back to detailed mode brings the collapsible Thought row back.
    transcript.set_tool_display(ToolDisplayMode.DETAILED)
    assert any("Thought" in row for row in _source_lines(transcript, width=80))
    transcript.set_tool_display(ToolDisplayMode.COMPACT)

    # Running bash streams live output tail in compact mode and folds cleanly once completed.
    transcript.start_tool("b1", "bash", {"command": "pytest -q", "description": "Run tests"})
    transcript.update_tool_progress("b1", "\n".join(f"test_{i} PASSED" for i in range(10)))
    running_bash = _source_lines(transcript, width=80)
    assert any("$ pytest -q" in row for row in running_bash)
    assert any("test_9 PASSED" in row and "┆" not in row for row in running_bash)
    assert any("live" in row for row in running_bash)

    transcript.complete_tool("b1", "10 passed", wait=False)
    settled_bash = _source_lines(transcript, width=80)
    assert not any("live" in row for row in settled_bash)
    assert not any("test_9 PASSED" in row for row in settled_bash)


def test_expanded_tool_scrolls_in_place_on_wheel_and_bubbles_at_edges():
    from zettcode.app.ui.widgets.transcript import TranscriptView
    from zettcode.tui import MouseAction, MouseEvent
    from zettcode.tui.testing import Harness

    transcript = Transcript()
    transcript.user_message("check output")
    transcript.start_tool("b1", "bash", {"command": "seq 1 80", "description": "Print numbers"})
    transcript.complete_tool("b1", "\n".join(f"out-line-{i:02d}" for i in range(80)), wait=False)
    tool = next(e for e in transcript.entries if isinstance(e, ToolEntry))
    assert transcript.toggle(tool.id) is True

    view = TranscriptView(transcript, theme=DARK)
    harness = Harness(view, width=80, height=34)
    snap = harness.render()
    assert "out-line-00" in snap.text
    assert "scroll wheel" in snap.text
    assert tool.scroll_offset == 0

    body_y = next(i for i, line in enumerate(snap.lines) if "out-line-05" in line)
    harness.dispatch(MouseEvent(x=10, y=body_y, action=MouseAction.SCROLL_DOWN, button=0))
    assert tool.scroll_offset == 1
    assert "out-line-01" in harness.render().text

    # A 20-tick single-frame burst clamps travel so middle lines are never skipped in one frame.
    before = tool.scroll_offset
    for _ in range(20):
        harness.dispatch(MouseEvent(x=10, y=body_y, action=MouseAction.SCROLL_DOWN, button=0))
    assert tool.scroll_offset - before <= 6
    harness.render()

    # Scrolling across frames reaches the very bottom of the tool's output cleanly.
    for _ in range(15):
        for _ in range(6):
            harness.dispatch(MouseEvent(x=10, y=body_y, action=MouseAction.SCROLL_DOWN, button=0))
        harness.render()
    bottom_snap = harness.render()
    assert "out-line-79" in bottom_snap.text
    assert "At bottom" in bottom_snap.text
    assert tool.scroll_edge == "bottom"


def test_expanded_tool_edge_highlight_detent_and_intentional_passthrough():
    from zettcode.app.ui.widgets.transcript import (
        TOOL_EDGE_GESTURE_GAP,
        TranscriptView,
    )
    from zettcode.tui import MouseAction, MouseEvent
    from zettcode.tui.testing import Harness

    transcript = Transcript()
    for idx in range(12):
        transcript.user_message(f"above-msg-{idx}")
    transcript.start_tool("b1", "bash", {"command": "seq 1 40", "description": "Print lines"})
    transcript.complete_tool("b1", "\n".join(f"line-{i:02d}" for i in range(40)), wait=False)
    for idx in range(12):
        transcript.user_message(f"below-msg-{idx}")
    tool = next(e for e in transcript.entries if isinstance(e, ToolEntry))
    assert transcript.toggle(tool.id) is True

    now = [10.0]
    view = TranscriptView(transcript, theme=DARK)
    view._clock = lambda: now[0]
    harness = Harness(view, width=80, height=30)
    harness.render()

    # Position the expanded tool in view with scrollable conversation both above and below it.
    tool_line = next(
        i
        for i in range(view.transcript_source.count(view.line_width))
        if "line-00" in view.transcript_source.line(i, view.line_width).text
    )
    view.scroll_to(max(0, tool_line - 2))
    snap = harness.render()
    body_y = next(i for i, line in enumerate(snap.lines) if "line-05" in line)
    initial_outer_top = view.top
    assert initial_outer_top > 0

    # Bumping the top edge immediately highlights "At top" and holds the outer transcript steady.
    harness.dispatch(MouseEvent(x=10, y=body_y, action=MouseAction.SCROLL_UP, button=0))
    top_snap = harness.render()
    assert tool.scroll_edge == "top"
    assert view.top == initial_outer_top
    assert "At top" in top_snap.text
    assert "\u25b2" in top_snap.text

    # Rapid momentum ticks within the detent window stay blocked (outer transcript does not fly away).
    for _ in range(3):
        now[0] += 0.03
        harness.dispatch(MouseEvent(x=10, y=body_y, action=MouseAction.SCROLL_UP, button=0))
    assert view.top == initial_outer_top
    assert tool.scroll_edge == "top"

    # Reversing direction scrolls inside the tool and immediately clears the top edge highlight.
    now[0] += 0.05
    harness.dispatch(MouseEvent(x=10, y=body_y, action=MouseAction.SCROLL_DOWN, button=0))
    assert tool.scroll_offset == 1
    assert tool.scroll_edge is None
    harness.render()

    # Scrolling down across frames to the bottom highlights "At bottom" and holds momentum ticks.
    for _ in range(5):
        for _ in range(5):
            now[0] += 0.02
            harness.dispatch(MouseEvent(x=10, y=body_y, action=MouseAction.SCROLL_DOWN, button=0))
        harness.render()
    bottom_snap = harness.render()
    assert tool.scroll_edge == "bottom"
    assert view.top == initial_outer_top
    assert "line-39" in bottom_snap.text
    assert "At bottom" in bottom_snap.text
    assert "\u25bc" in bottom_snap.text

    # After a brief deliberate pause, scrolling down again clears the highlight and scrolls the outer transcript.
    now[0] += TOOL_EDGE_GESTURE_GAP + 0.05
    harness.dispatch(MouseEvent(x=10, y=body_y, action=MouseAction.SCROLL_DOWN, button=0))
    assert tool.scroll_edge is None
    assert view.top > initial_outer_top

    # Collapsing the tool also resets any active edge highlight.
    assert transcript.set_tool_scroll_edge(tool.id, "bottom") is True
    assert transcript.toggle(tool.id) is True
    assert tool.scroll_offset == 0
    assert tool.scroll_edge is None


def test_compact_mode_folds_consecutive_tools_separated_by_hidden_settled_thinking():
    """Hidden settled Thinking rows between tools must not break consecutive ToolGroup folding."""
    transcript = Transcript()
    transcript.set_tool_display(ToolDisplayMode.COMPACT)

    transcript.start_thinking()
    transcript.append_thinking("checking file a")
    transcript.complete_thinking()
    transcript.start_tool("r1", "read_file", {"file_path": "a.py"})
    transcript.complete_tool("r1", "x = 1\n", wait=False)

    transcript.start_thinking()
    transcript.append_thinking("now checking file b")
    transcript.complete_thinking()
    transcript.start_tool("r2", "read_file", {"file_path": "b.py"})
    transcript.complete_tool("r2", "y = 2\n", wait=False)

    transcript.start_thinking()
    transcript.append_thinking("searching references")
    transcript.complete_thinking()
    transcript.start_tool("g1", "grep", {"pattern": "foo", "path": "src"})
    transcript.complete_tool("g1", "src/a.py:1: foo", wait=False)

    transcript.start_thinking()
    transcript.append_thinking("running tests")
    transcript.complete_thinking()
    transcript.start_tool("s1", "bash", {"command": "pytest -q", "description": "Run tests"})
    transcript.complete_tool("s1", "ok", wait=False)

    transcript.start_thinking()
    transcript.append_thinking("running lint")
    transcript.complete_thinking()
    transcript.start_tool("s2", "bash", {"command": "ruff check .", "description": "Lint"})
    transcript.complete_tool("s2", "ok", wait=False)

    rows = _source_lines(transcript, width=120)
    assert len(rows) == 3  # leading gap + 1 Explored group + 1 Ran commands group (no phantom gaps!)
    assert rows[0] == ""
    assert "Explored 2 files, 1 search" in rows[1]
    assert "Ran 2 commands" in rows[2]


def test_live_rolling_tail_shows_newest_characters_of_single_long_line():
    """A single very long line with no newlines must stream its newest end, not the start."""
    transcript = Transcript()
    transcript.set_tool_display(ToolDisplayMode.COMPACT)
    long_chunk = ("alpha-" * 200) + "NEWEST_END_MARKER"

    transcript.start_thinking()
    transcript.append_thinking(long_chunk)
    think_text = "\n".join(_source_lines(transcript, width=60))
    assert "NEWEST_END_MARKER" in think_text

    transcript.complete_thinking()
    transcript.start_tool("b1", "bash", {"command": "long", "description": "Long stream"})
    transcript.update_tool_progress("b1", long_chunk)
    bash_text = "\n".join(_source_lines(transcript, width=60))
    assert "NEWEST_END_MARKER" in bash_text
