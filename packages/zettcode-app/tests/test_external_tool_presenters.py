"""External rows reuse native drawing without interpreting vendor results as native payloads."""

from __future__ import annotations

import asyncio

import pytest
from test_zettcode_app import build_app

from zettcode.app.agent.conversation.external_replay import replay_external
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.ui.foreground import ForegroundChoice, draw_event
from zettcode.harness import ToolCall, ToolOutcome, TurnEnd
from zettcode.plugin_api.entries import EditEntry, EntryStatus, ReadEntry, ToolEntry, WriteEntry
from zettcode.presenters.presenters import render_entry
from zettcode.sdk.external_history import TOOL_CALL, TOOL_RESULT, HistoryEvent
from zettcode.sdk.external_session import ForegroundSession
from zettcode.tui import DARK

_CLAUDE_QUESTION = {
    "question": "Which file?",
    "header": "File",
    "multiSelect": False,
    "options": [{"label": "A", "description": "First file"}, {"label": "B", "description": "Second file"}],
}


def _render(entry: ToolEntry) -> str:
    return "\n".join(row.text for row in render_entry(entry, 100, DARK, 0))


@pytest.mark.parametrize(
    "harness, name, args, title, cls, expanded_key",
    [
        (
            "agy",
            "read_file",
            {"Path": "src/a.py", "StartLine": 3, "EndLine": 7},
            "Read src/a.py · lines 3–7",
            ReadEntry,
            '"EndLine": 7',
        ),
        (
            "agy",
            "read_file",
            {"Path": "src/a.py", "StartLine": 3},
            "Read src/a.py · from line 3",
            ReadEntry,
            '"StartLine": 3',
        ),
        (
            "agy",
            "read_file",
            {"Path": "src/a.py", "EndLine": 7},
            "Read src/a.py · through line 7",
            ReadEntry,
            '"EndLine": 7',
        ),
        (
            "agy",
            "run_command",
            {"CommandLine": "printf sample", "WaitMsBeforeAsync": 5000, "toolSummary": "Print sample"},
            "Bash printf sample",
            ToolEntry,
            '"WaitMsBeforeAsync"',
        ),
        ("claude-code", "Bash", {"command": "pwd", "description": "Print cwd"}, "Bash pwd", ToolEntry, '"description"'),
        ("claude-code", "Read", {"file_path": "a.py", "offset": 4}, "Read a.py", ReadEntry, '"offset"'),
        (
            "claude-code",
            "Edit",
            {"file_path": "a.py", "old_string": "before", "new_string": "after"},
            "Edit a.py",
            EditEntry,
            '"old_string"',
        ),
        (
            "claude-code",
            "Write",
            {"file_path": "a.py", "content": "fresh line\n"},
            "Write a.py",
            WriteEntry,
            '"content"',
        ),
        (
            "claude-code",
            "AskUserQuestion",
            {
                "questions": [
                    _CLAUDE_QUESTION,
                    {**_CLAUDE_QUESTION, "question": "Which format?", "header": "Format", "multiSelect": True},
                ]
            },
            "Ask-User: Which file? (+1 more)",
            ToolEntry,
            '"Which format?"',
        ),
        (
            "codex",
            "commandExecution",
            {"command": "cat a.py", "cwd": "/work"},
            "Bash cat a.py · /work",
            ToolEntry,
            '"cwd"',
        ),
    ],
)
@pytest.mark.parametrize("replayed", [False, True], ids=["live", "saved"])
def test_verified_tool_shapes(harness, name, args, title, cls, expanded_key, replayed):
    transcript = Transcript(clock=lambda: 0.0)
    # Even text resembling a native envelope is a raw vendor result, not a native user answer or read continuation.
    output = '{"payload": {"declined": true}}\n... [more lines]'
    if replayed:
        replay_external(
            transcript,
            [
                HistoryEvent(1, TOOL_CALL, {"call_id": "x", "name": name, "arguments": args}),
                HistoryEvent(1, TOOL_RESULT, {"call_id": "x", "text": output}),
            ],
            harness=harness,
            has_older=False,
        )
    else:
        draw_event(transcript, ToolCall("x", name, args), harness=harness)
        draw_event(transcript, ToolOutcome("x", output), harness=harness)
    (entry,) = transcript.entries
    assert type(entry) is cls and entry.tool == name and entry.title == title
    collapsed = _render(entry)
    assert title in collapsed and "Arguments:" not in collapsed and "You declined" not in collapsed
    if cls is ReadEntry:
        assert entry.language == "python" and entry.lines is None
    if cls is EditEntry:
        assert "+ after" in collapsed and "- before" in collapsed
    if cls is WriteEntry:
        assert "+ fresh line" in collapsed
    assert transcript.toggle(entry.id)
    expanded = _render(entry)
    assert expanded_key in expanded and "Arguments:" in expanded
    assert output.splitlines()[0] in expanded and "... [more lines]" in expanded


@pytest.mark.parametrize(
    "harness, name, args",
    [
        ("agy", "read_file", {"Path": ["x"], "StartLine": 1}),
        ("agy", "read_file", {"Path": "a.py", "StartLine": 7, "EndLine": 3}),
        ("agy", "read_file", {"Path": "a.py", "StartLine": 0}),
        ("agy", "read_file", {"Path": "a.py", "EndLine": True}),
        ("agy", "read_file", {"Path": "a.py", "StartLine": "3", "EndLine": 7}),
        ("agy", "run_command", {"CommandLine": False}),
        ("claude-code", "Edit", {"file_path": "app.py", "old_string": "old", "new_string": None}),
        ("claude-code", "AskUserQuestion", {"questions": [{"question": "Which file?"}]}),
        ("claude-code", "AskUserQuestion", {"questions": [_CLAUDE_QUESTION] * 5}),
        ("claude-code", "AskUserQuestion", {"questions": [{**_CLAUDE_QUESTION, "multiSelect": "false"}]}),
        (
            "claude-code",
            "AskUserQuestion",
            {"questions": [{**_CLAUDE_QUESTION, "options": [{"label": "A"}, {"label": "B"}]}]},
        ),
        ("codex", "commandExecution", {"command": "pwd", "cwd": False}),
        ("codex", "read_file", {"file_path": "not-a-native-read.py"}),
        ("another-harness", "Bash", {"command": "pwd"}),
        ("another-harness", "unknown", {"value": "one\ntwo\x1b[31m", "nested": {"raw": [1, 2]}}),
    ],
)
def test_unverified_shapes_are_generic_and_disclose_args_without_output(harness, name, args):
    transcript = Transcript(clock=lambda: 0.0)
    draw_event(transcript, ToolCall("g", name, args), harness=harness)
    draw_event(transcript, ToolOutcome("g", None), harness=harness)
    (entry,) = transcript.entries
    assert type(entry) is ToolEntry and entry.title.startswith(name + " ") and entry.external_family is None
    assert "\n" not in entry.title and "\x1b" not in entry.title
    assert "Arguments:" not in _render(entry)
    assert transcript.toggle(entry.id) and f'"{next(iter(args))}"' in _render(entry)


def test_unmatched_and_failed_rows_keep_raw_details_without_a_success_diff():
    transcript = Transcript(clock=lambda: 0.0)
    result = HistoryEvent(2, TOOL_RESULT, {"call_id": "reused", "text": "orphan result", "error": True})
    call = HistoryEvent(
        3,
        TOOL_CALL,
        {"call_id": "reused", "name": "Write", "arguments": {"file_path": "file.py", "content": "not written"}},
    )
    anchors = {}
    replay_external(transcript, [result, call], harness="claude-code", has_older=True, anchors=anchors)
    orphan, pending = transcript.entries
    assert orphan.status is EntryStatus.FAILED and "orphan result" in _render(orphan)
    assert pending.status is EntryStatus.SKIPPED and "Result not confirmed" in _render(pending)
    assert "+ not written" not in _render(pending)
    assert transcript.toggle(pending.id) and '"content": "not written"' in _render(pending)
    assert anchors == {"2:reused": orphan, "3:reused": pending}


@pytest.mark.parametrize(
    "harness, name, args, title",
    [
        ("agy", "read_file", {"Path": "a.py", "StartLine": 1, "EndLine": 3}, "Read a.py · lines 1–3"),
        ("claude-code", "Write", {"file_path": "a.py", "content": "hello"}, "Write a.py"),
        ("codex", "commandExecution", {"command": "pwd", "cwd": "/w"}, "Bash pwd · /w"),
    ],
)
async def test_foreground_live_and_resumed_rows_use_the_session_harness(
    tmp_path, monkeypatch, harness, name, args, title
):
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    app = build_app()
    app._foreground_choice = ForegroundChoice(harness, harness, "model", "Model")

    async def prompt(self, prompt, *, on_event, **_options):
        from zettcode.sdk.external_session import _journal

        journal = _journal(app.client.workspace, self.id)
        turn = journal.begin(prompt, sender="User", via="user", group=None)
        for event in (ToolCall("x", name, args), ToolOutcome("x", "actual result")):
            journal.append_tool(turn, event)
            on_event(event)
        journal.append(turn, "end")
        return TurnEnd()

    monkeypatch.setattr(ForegroundSession, "prompt", prompt)
    assert app.submit("run tool")
    await asyncio.wait_for(app.task, 2)
    (live,) = [row for row in app.transcript.entries if isinstance(row, ToolEntry)]
    assert live.title == title and live.text == "actual result"
    await app.resume_session(app._foreground_session.id, allow_foreground=True)
    (saved,) = [row for row in app.transcript.entries if isinstance(row, ToolEntry)]
    assert (saved.title, saved.tool, saved.external_arguments, saved.text) == (
        live.title,
        live.tool,
        live.external_arguments,
        live.text,
    )
