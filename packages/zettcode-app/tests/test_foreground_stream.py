"""Exercise the Claude adapter, foreground journal, and painted terminal with a gated SDK stream."""

import asyncio

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from test_zettcode_app import _harness, build_app

from zettcode import harness_claude
from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.plugin_api.entries import EntryStatus, MarkdownEntry, ToolEntry
from zettcode.sdk import external_session
from zettcode.sdk.harnesses import ExternalBackend


@pytest.mark.parametrize("outcome", ["complete", "interrupt", "disconnect"])
async def test_claude_paints_deltas_before_commit_and_replays_only_committed_blocks(tmp_path, monkeypatch, outcome):
    received, release = asyncio.Event(), asyncio.Event()

    class Wire:
        def __init__(self, *, options):
            assert options.include_partial_messages is True
            assert options.permission_mode == "auto"
            self.session_id = options.session_id

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def get_server_info(self):
            return {"current_permission_mode": "auto"}

        async def query(self, prompt):
            async for frame in prompt:
                assert frame["message"]["content"] == "first prompt"
                self.prompt_id = frame["uuid"]

        def stream(self, kind, *, scope=None, session=None, parent=None, **event):
            return StreamEvent(
                "event", session or self.session_id, {"type": kind, **event}, parent, user_message_uuid=scope
            )

        async def receive_messages(self):
            def start(index, block_type="text"):
                return self.stream("content_block_start", index=index, content_block={"type": block_type})

            def delta(index, text, **scope):
                return self.stream(
                    "content_block_delta", index=index, delta={"type": "text_delta", "text": text}, **scope
                )

            yield self.stream("message_start", message={"id": "old"}, scope="unrelated-prompt")
            yield start(0)
            yield delta(0, "BAD unrelated")
            yield self.stream("message_start", message={"id": "first"})
            yield start(0, "thinking")
            yield delta(0, "BAD thinking")
            yield start(1)
            yield delta(0, "BAD index")
            yield delta(1, "BAD child", parent="child")
            yield delta(1, "BAD session", session="other")
            yield delta(1, "BAD before attribution")
            yield delta(1, "first fragment", scope=self.prompt_id)
            received.set()
            await release.wait()
            if outcome == "disconnect":
                return
            if outcome == "interrupt":
                yield ResultMessage(
                    "error_during_execution", 1, 1, True, 1, self.session_id, terminal_reason="aborted_streaming"
                )
                return
            yield delta(1, " continued")
            yield AssistantMessage(
                [TextBlock("first fragment continued"), ToolUseBlock("tool", "Read", {"file_path": "note.md"})],
                "sonnet",
                message_id="first",
            )
            yield delta(1, "BAD late")
            yield self.stream("content_block_stop", index=1)
            yield self.stream("message_stop")
            yield UserMessage([ToolResultBlock("tool", "contents")])
            yield self.stream("message_start", message={"id": "second"})
            yield start(0)
            yield delta(0, "last")
            yield self.stream("content_block_stop", index=0)
            yield self.stream("message_stop")
            yield AssistantMessage([TextBlock("last answer")], "sonnet", message_id="second")
            yield ResultMessage("success", 1, 1, False, 1, self.session_id, result="last answer")

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", Wire)
    descriptor = harness_claude.CLAUDE_CODE
    backend = ExternalBackend(descriptor, harness_claude.ClaudeHarness)
    monkeypatch.setattr(external_session, "external_backends", lambda: {descriptor.id: backend})
    app = build_app()
    app.agent.runtime.config.workspace = tmp_path
    draw = _harness(app)
    app._foreground_choice = ForegroundChoice(descriptor.id, descriptor.title, "sonnet", "Sonnet")

    def rows():
        return [
            row.text if isinstance(row, MarkdownEntry) else row.status
            for row in app.transcript.entries
            if isinstance(row, (MarkdownEntry, ToolEntry)) and row.kind in ("answer", "tool")
        ]

    assert app.submit("first prompt")
    try:
        await asyncio.wait_for(received.wait(), 2)
        session = app.foreground_session
        assert session is not None and app.busy
        frame = draw.text()
        assert "first fragment" in frame and "BAD" not in frame and "last answer" not in frame
        assert rows() == ["first fragment"]
        assert [event.kind for event in session.history().events] == ["user"]
    finally:
        release.set()
        await asyncio.wait_for(app.task, 2)

    expected = ["first fragment continued", EntryStatus.COMPLETED, "last answer"] if outcome == "complete" else []
    assert rows() == expected
    history = session.history().events
    kinds = {
        "complete": ["user", "assistant", "tool_call", "tool_result", "assistant", "end"],
        "interrupt": ["user", "end"],
        "disconnect": ["user"],
    }
    assert [event.kind for event in history] == kinds[outcome]
    app._leave_foreground()
    app.restore_foreground(session)
    assert rows() == expected


async def test_ctrl_c_interrupts_a_claude_foreground_turn_and_keeps_the_conversation(tmp_path, monkeypatch):
    received, interrupted = asyncio.Event(), asyncio.Event()

    class Wire:
        def __init__(self, *, options):
            self.session_id = options.session_id

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def get_server_info(self):
            return {"current_permission_mode": "auto"}

        async def query(self, prompt):
            async for _frame in prompt:
                pass

        async def receive_messages(self):
            received.set()
            await interrupted.wait()
            yield ResultMessage(
                "error_during_execution", 1, 1, True, 1, self.session_id, terminal_reason="aborted_streaming"
            )

        async def interrupt(self):
            interrupted.set()

    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", Wire)
    descriptor = harness_claude.CLAUDE_CODE
    backend = ExternalBackend(descriptor, harness_claude.ClaudeHarness)
    monkeypatch.setattr(external_session, "external_backends", lambda: {descriptor.id: backend})
    app = build_app()
    app.agent.runtime.config.workspace = tmp_path
    draw = _harness(app)
    app._foreground_choice = ForegroundChoice(descriptor.id, descriptor.title, "sonnet", "Sonnet")

    assert app.submit("first prompt")
    await asyncio.wait_for(received.wait(), 2)
    draw.press("ctrl_c")
    await asyncio.wait_for(app.task, 2)

    assert interrupted.is_set(), "Ctrl-C asks Claude Code to interrupt instead of cancelling the stream"
    session = app.foreground_session
    assert session is not None
    assert [event.kind for event in session.history().events] == ["user", "end"]
    assert session.history().events[-1].payload["interrupted"] is True
    assert app._foreground_choice is not None and app._foreground_choice.harness == descriptor.id
