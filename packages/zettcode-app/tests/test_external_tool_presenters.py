"""External rows reuse native drawing without interpreting vendor results as native payloads."""

from __future__ import annotations

import asyncio

import pytest
from test_zettcode_app import build_app

from zettcode.app.agent.conversation.external_replay import replay_external
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.app.ui.foreground import ForegroundChoice, draw_event
from zettcode.harness import ToolCall, ToolOutcome, TurnEnd
from zettcode.plugin_api.entries import EditEntry, EntryStatus, ReadEntry, ShellEntry, ToolEntry, WriteEntry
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
            "Bash Print sample",
            ShellEntry,
            '"WaitMsBeforeAsync"',
        ),
        (
            "claude-code",
            "Bash",
            {"command": "pwd", "description": "Print cwd"},
            "Bash Print cwd",
            ShellEntry,
            '"description"',
        ),
        ("claude-code", "Read", {"file_path": "a.py", "offset": 4}, "Read a.py · from line 4", ReadEntry, '"offset"'),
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
            ShellEntry,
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


@pytest.mark.parametrize(
    "harness, name, args, expected_title, expected_family",
    [
        ("claude-code", "Glob", {"pattern": "**/*.py"}, "Listed **/*.py", "glob"),
        ("claude-code", "Grep", {"pattern": "TODO", "path": "src"}, "Searched TODO in src", "grep"),
        ("claude-code", "WebSearch", {"query": "python 3.14"}, 'Searched the web for "python 3.14"', "web_search"),
        ("claude-code", "WebFetch", {"url": "https://example.com"}, "Fetched https://example.com", "web_search"),
        (
            "claude-code",
            "Agent",
            {"subagent_type": "research", "description": "Inspect presenters"},
            "Subagent research · Inspect presenters",
            "task",
        ),
        (
            "claude-code",
            "TodoWrite",
            {"todos": [{"content": "Ship it", "status": "in_progress"}]},
            "Updated 1 todo",
            "todo_write",
        ),
        ("claude-code", "Skill", {"skill": "find-skills"}, "Read skill find-skills", "read_skill"),
        ("claude-code", "mcp__github__list_prs", {"repo": "zettcode"}, "MCP github/list_prs repo=zettcode", None),
        ("agy", "write_file", {"Path": "new.py", "Content": "x = 1\n"}, "Write new.py", "write_file"),
        (
            "agy",
            "edit_file",
            {"Path": "app.py", "Target": "old", "Replacement": "new"},
            "Edit app.py",
            "edit",
        ),
        ("agy", "grep_search", {"Query": "needle", "SearchPath": "pkg"}, "Searched needle in pkg", "grep"),
        ("agy", "find_by_name", {"Pattern": "*.toml"}, "Listed *.toml", "glob"),
        ("agy", "search_web", {"query": "acp spec"}, 'Searched the web for "acp spec"', "web_search"),
        (
            "agy",
            "invoke_subagent",
            {"Role": "Code Reviewer", "Prompt": "Check diff"},
            "Subagent Code Reviewer · Check diff",
            "task",
        ),
        (
            "agy",
            "update_steps",
            {"steps": [{"title": "Run tests", "status": "in_progress"}]},
            "Updated 1 todo",
            "todo_write",
        ),
        (
            "agy",
            "mcp_zettcode-0123456789abcdef_send_message",
            {"to": "worker", "message": "hello"},
            "Message to worker",
            "send_message",
        ),
        ("codex", "webSearch", {"query": "ruff config"}, 'Searched the web for "ruff config"', "web_search"),
    ],
)
def test_extended_external_tool_mappings(harness, name, args, expected_title, expected_family):
    transcript = Transcript(clock=lambda: 0.0)
    draw_event(transcript, ToolCall("c1", name, args), harness=harness)
    draw_event(transcript, ToolOutcome("c1", "ok"), harness=harness)
    (entry,) = transcript.entries
    assert isinstance(entry, ToolEntry)
    assert entry.title == expected_title
    assert entry.external_family == expected_family
    assert entry.tool == name


def test_codex_file_change_renders_diff_and_cancelled_status():
    from zettcode.plugin_api.entries import DeleteEntry, EntryStatus

    transcript = Transcript(clock=lambda: 0.0)
    diff = "@@ -1,2 +1,2 @@\n-old line\n+new line\n kept\n"
    draw_event(
        transcript,
        ToolCall("fc1", "fileChange", {"changes": [{"path": "src/a.py", "kind": "update", "diff": diff}]}),
        harness="codex",
    )
    draw_event(transcript, ToolOutcome("fc1", "Updated 1 file"), harness="codex")
    (entry,) = transcript.entries
    assert isinstance(entry, EditEntry) and entry.added == 1 and entry.removed == 1
    rendered = _render(entry)
    assert "Edit src/a.py" in rendered and "- old line" in rendered and "+ new line" in rendered

    draw_event(
        transcript,
        ToolCall("fc2", "fileChange", {"changes": [{"path": "old.py", "kind": "delete", "diff": ""}]}),
        harness="codex",
    )
    draw_event(transcript, ToolOutcome("fc2", "Codex file change declined.", cancelled=True), harness="codex")
    deleted = transcript.entries[-1]
    assert isinstance(deleted, DeleteEntry) and deleted.status is EntryStatus.SKIPPED


def test_external_reasoning_and_plan_events_project_to_transcript_and_tasks():
    from zettcode.harness import AssistantText, PlanUpdate, ReasoningText
    from zettcode.plugin_api.entries import EntryStatus, ThinkingEntry

    transcript = Transcript(clock=lambda: 0.0)
    plans: list[tuple[tuple[str, str], ...]] = []
    draw_event(transcript, ReasoningText("Checking files..."), harness="claude-code", on_plan=plans.append)
    draw_event(
        transcript,
        PlanUpdate((("in_progress", "Inspect presenters"), ("pending", "Run tests"))),
        harness="claude-code",
        on_plan=plans.append,
    )
    draw_event(transcript, AssistantText("Done."), harness="claude-code", on_plan=plans.append)
    thinking = next(entry for entry in transcript.entries if isinstance(entry, ThinkingEntry))
    assert thinking.text == "Checking files..." and thinking.status is EntryStatus.COMPLETED
    assert plans == [(("in_progress", "Inspect presenters"), ("pending", "Run tests"))]


def test_replay_merges_consecutive_reasoning_chunks_per_turn():
    from zettcode.plugin_api.entries import ThinkingEntry
    from zettcode.sdk.external_history import REASONING

    transcript = Transcript(clock=lambda: 0.0)
    replay_external(
        transcript,
        [
            HistoryEvent(1, REASONING, {"text": "Step 1 "}),
            HistoryEvent(1, REASONING, {"text": "details."}),
            HistoryEvent(2, REASONING, {"text": "Next turn."}),
        ],
        harness="agy",
        has_older=False,
    )
    thoughts = [entry for entry in transcript.entries if isinstance(entry, ThinkingEntry)]
    assert [entry.text for entry in thoughts] == ["Step 1 details.", "Next turn."]


def test_live_reasoning_closes_before_tool_call_and_opens_fresh_block_after():
    from zettcode.harness import ReasoningText
    from zettcode.plugin_api.entries import EntryStatus, ThinkingEntry

    transcript = Transcript(clock=lambda: 0.0)
    draw_event(transcript, ReasoningText("Before tool."), harness="agy")
    draw_event(transcript, ToolCall("c1", "run_command", {"CommandLine": "ls"}), harness="agy")
    draw_event(transcript, ToolOutcome("c1", "ok"), harness="agy")
    draw_event(transcript, ReasoningText("After tool."), harness="agy")
    thoughts = [entry for entry in transcript.entries if isinstance(entry, ThinkingEntry)]
    assert [entry.text for entry in thoughts] == ["Before tool.", "After tool."]
    assert thoughts[0].status is EntryStatus.COMPLETED and thoughts[1].running


def test_parse_unified_diff_truncates_on_context_limit_and_multi_file_codex_clears_path():
    from zettcode.app.agent.conversation.external_tools import _parse_unified_diff, extract_external_plan

    diff = "\n".join([" context"] * 5)
    added, removed, rows = _parse_unified_diff(diff, limit=3)
    assert (added, removed) == (0, 0) and rows[-1][0] == "@" and "truncated" in rows[-1][1]

    transcript = Transcript(clock=lambda: 0.0)
    draw_event(
        transcript,
        ToolCall(
            "fc-multi",
            "fileChange",
            {
                "changes": [
                    {"path": "a.py", "kind": "update", "diff": "+a\n"},
                    {"path": "b.py", "kind": "update", "diff": "+b\n"},
                ]
            },
        ),
        harness="codex",
    )
    draw_event(transcript, ToolOutcome("fc-multi", "Updated 2 files"), harness="codex")
    (entry,) = transcript.entries
    assert isinstance(entry, EditEntry) and entry.title == "Edit 2 files" and entry.path == ""
    assert extract_external_plan("claude-code", "TodoWrite", {"todos": b"not-a-list"}) is None


def test_external_turn_usage_guards_overflow_and_invalid_counters():
    from zettcode.app.ui.app import ZettCodeApp
    from zettcode.daemon.external_usage import ExternalUsage
    from zettcode.harness import TurnTelemetry

    before = ExternalUsage(sent=1000, made=100, cache=None, output_baseline=100)
    telemetry = TurnTelemetry(input_tokens=1100, cached_input_tokens=800, output_tokens=120, thread_totals=True)
    usage = ZettCodeApp._external_turn_usage(before, telemetry)
    assert usage.input_tokens == 100 and usage.output_tokens == 20 and not usage.cache_reported
    assert usage.cache_read_tokens == 0
    # A thread snapshot after a gap or an unknown start has no attributable delta for the turn line.
    assert ZettCodeApp._external_turn_usage(ExternalUsage(sent=1000, made=100), telemetry).requests == 0

    bogus = TurnTelemetry(input_tokens=-5, cached_input_tokens=10, output_tokens=None)
    assert ZettCodeApp._external_turn_usage(ExternalUsage(), bogus).requests == 0


def test_external_turn_usage_reports_measured_speed_and_model_calls():
    from zettcode.app.ui.app import ZettCodeApp
    from zettcode.daemon.external_usage import ExternalUsage
    from zettcode.harness import TurnTelemetry

    # A per-turn telemetry window: output over generation seconds, plus the vendor call count.
    per_turn = ZettCodeApp._external_turn_usage(
        ExternalUsage(),
        TurnTelemetry(
            input_tokens=1000,
            cached_input_tokens=500,
            output_tokens=40,
            generation_seconds=2.0,
            requests=3,
        ),
    )
    assert (per_turn.output_tokens, per_turn.cache_hit_rate, per_turn.output_rate, per_turn.requests) == (
        40,
        0.5,
        20.0,
        3,
    )
    # Claude-style cumulative API time: a fresh session starts at zero, and a resumed one pairs only the
    # increase over the baseline the previous turn stored.
    cumulative = TurnTelemetry(
        input_tokens=120,
        cached_input_tokens=60,
        output_tokens=30,
        generation_total_seconds=3.5,
        requests=2,
    )
    fresh_total = ZettCodeApp._external_turn_usage(
        ExternalUsage(complete=True),
        TurnTelemetry(
            input_tokens=100,
            cached_input_tokens=50,
            output_tokens=40,
            generation_total_seconds=2.0,
            requests=3,
        ),
    )
    assert (fresh_total.output_tokens, fresh_total.output_rate, fresh_total.requests) == (40, 20.0, 3)
    before = ExternalUsage(
        sent=100,
        made=40,
        complete=True,
        seconds=2.0,
        timed_output=40,
        requests=3,
        generation_total=2.0,
    )
    resumed = ZettCodeApp._external_turn_usage(before, cumulative)
    assert (resumed.output_tokens, resumed.output_rate, resumed.requests) == (30, 20.0, 2)
    # A cumulative total with no stored baseline (a resumed legacy session) never invents a rate.
    legacy = ZettCodeApp._external_turn_usage(ExternalUsage(sent=100, made=40), cumulative)
    assert legacy.output_rate is None and legacy.requests == 2
    # Codex-style thread totals: the settled line uses this turn's deltas and window, never the thread total;
    # the vendor reports no model-call count, so the segment shows no count.
    codex = ZettCodeApp._external_turn_usage(
        ExternalUsage(sent=1000, made=100, output_baseline=100),
        TurnTelemetry(
            input_tokens=1100,
            cached_input_tokens=600,
            output_tokens=140,
            thread_totals=True,
            generation_seconds=2.0,
            requests=7,
        ),
    )
    assert (codex.input_tokens, codex.output_tokens, codex.output_rate, codex.cache_hit_rate) == (
        100,
        40,
        20.0,
        None,
    )
    assert codex.requests == 1, "a thread-total call count is not this turn's model calls"
    # Missing or invalid generation time never invents a rate.
    untimed = ZettCodeApp._external_turn_usage(
        ExternalUsage(),
        TurnTelemetry(input_tokens=10, cached_input_tokens=0, output_tokens=20, generation_seconds=0),
    )
    assert untimed.output_rate is None and untimed.requests == 1
