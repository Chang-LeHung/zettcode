"""The app's native session snapshot fast path: the same snapshot as Python, or the Python reader unchanged.

The Rust session core returns the active branch's window lines and the usage of the whole branch.
The app validates those lines, replays them through the same ``replay_window`` the Python full path
uses, and reads the same metadata. Everything else has to fall back to the Python reader with its
exact behavior: an absent extension, a small file, a torn or corrupt file, a file changing while
it is read, a malformed window or usage block, and any failure while building the rows.
"""

from __future__ import annotations

from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from zett_agent.extensions.compaction import CompactedMessage
from zett_agent.extensions.events import MessageTiming
from zett_agent.messages import (
    AssistantMessage,
    ImageBytesSource,
    ImageContent,
    TextContent,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from zett_agent.model import ModelUsage
from zett_agent.stop import StopInfo, StopReason

from zettcode.app.agent import workbench as workbench_module
from zettcode.app.agent.conversation.replay import WINDOW_SLACK
from zettcode.app.agent.workbench import NativeSessionSnapshot, load_native_session_snapshot
from zettcode.config import DEFAULT_TRANSCRIPT_MAX_ENTRIES
from zettcode.engine.dialogue.side import ORIGIN, READER, SIDE, WATCHED, question
from zettcode.engine.extensions.usage import session_usage
from zettcode.engine.storage import SessionStore, session_core
from zettcode.engine.storage.records import LINES, MessageLine, now
from zettcode.messaging.relayed import Relayed
from zettcode.sdk.translation import usage_from

NATIVE = session_core.RUST_SESSION_CORE_AVAILABLE
requires_native = pytest.mark.skipif(
    not NATIVE,
    reason="the optional _session_core extension is not built in this checkout",
)

#: One hosted search answer, as Anthropic records it in the answer's replay blocks.
_HOSTED_BLOCKS = (
    {"type": "server_tool_use", "id": "hosted-1", "name": "web_search", "input": {"query": "zettcode"}},
    {
        "type": "web_search_tool_result",
        "tool_use_id": "hosted-1",
        "content": [
            {"type": "web_search_result", "title": "Page", "url": "https://example.com/1", "encrypted_content": "x"}
        ],
    },
    {"type": "text", "text": "Here is the answer."},
)

#: Fields that differ between two replays of the same lines because they read the clock or hold live state.
_CLOCK_FIELDS = frozenset({"id", "block", "block_key", "started_at", "duration", "markdown"})


def _timing(*, duration_ns: int = 0, reasoning_ns: int | None = None) -> MessageTiming:
    """Return a stored timing record, optionally with a completed reasoning span."""
    stamp = datetime.now(timezone.utc)
    if reasoning_ns is None:
        return MessageTiming(started_at=stamp, completed_at=stamp, duration_ns=duration_ns)
    return MessageTiming(
        started_at=stamp,
        completed_at=stamp,
        duration_ns=max(duration_ns, reasoning_ns),
        reasoning_started_at=stamp,
        reasoning_completed_at=stamp,
        reasoning_duration_ns=reasoning_ns,
    )


def _usage_dict(**overrides: object) -> dict[str, object]:
    """Return one native usage block with all nine fields."""
    values: dict[str, object] = {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 40,
        "cache_write_tokens": 5,
        "cache_reported": True,
        "reasoning_tokens": 4,
        "seconds": 0.5,
        "requests": 2,
        "context_tokens": 100,
    }
    values.update(overrides)
    return values


def _entry_shape(transcript: Any) -> list[tuple[str, tuple[tuple[str, object], ...]]]:
    """Return every drawn field of every entry, without ids and clock readings."""
    shape: list[tuple[str, tuple[tuple[str, object], ...]]] = []
    for entry in transcript.entries:
        values = tuple(
            (item.name, getattr(entry, item.name)) for item in fields(type(entry)) if item.name not in _CLOCK_FIELDS
        )
        shape.append((type(entry).__name__, values))
    return shape


def _snapshot_shape(snapshot: NativeSessionSnapshot) -> dict[str, object]:
    """Return everything the snapshot is made of, in a form two replays can be compared by."""
    return {
        "entries": _entry_shape(snapshot.transcript),
        "version": snapshot.transcript.version,
        "max_entries": snapshot.transcript.max_entries,
        "frame": snapshot.transcript.frame,
        "usage": {item.name: getattr(snapshot.usage, item.name) for item in fields(snapshot.usage)},
        "title": snapshot.title,
        "model": snapshot.model,
        "effort": snapshot.effort,
        "updated_at": snapshot.updated_at,
        "conversation_bytes": snapshot.conversation_bytes,
        "mode": snapshot.mode,
        "bot_id": snapshot.bot_id,
    }


def _direct_load_window(path: Any, *, max_entries: int, window_slack: int) -> tuple[bytes, dict[str, object]] | None:
    """Call the extension directly, bypassing the wrapper's 2 MiB threshold for synthetic small sessions."""
    if not NATIVE:
        return None
    raw = session_core._EXTENSION.load_session_window(str(path), max_entries, window_slack)
    if not isinstance(raw, dict):
        return None
    window, usage = raw.get("window"), raw.get("usage")
    if not isinstance(window, bytes) or not isinstance(usage, dict):
        return None
    return window, usage


def _python_snapshot(
    monkeypatch: pytest.MonkeyPatch, workspace: Path, session_id: str, *, store: Path, **kwargs: Any
) -> NativeSessionSnapshot:
    """Return the snapshot through the Python reader only, as if the extension were absent."""
    with monkeypatch.context() as context:
        context.setattr(session_core, "load_session_window", lambda *args, **options: None)
        return load_native_session_snapshot(workspace, session_id, store=store, **kwargs)


def _direct_snapshot(
    monkeypatch: pytest.MonkeyPatch, workspace: Path, session_id: str, *, store: Path, **kwargs: Any
) -> NativeSessionSnapshot:
    """Return the snapshot through the native window, even on a file below the Rust size threshold."""
    with monkeypatch.context() as context:
        context.setattr(session_core, "load_session_window", _direct_load_window)
        return load_native_session_snapshot(workspace, session_id, store=store, **kwargs)


def _store_at(tmp_path: Path) -> tuple[Path, Path]:
    """Return a workspace folder and a session store root under the temporary directory."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    return workspace, tmp_path / "store"


async def _simple_session(tmp_path: Path) -> tuple[Path, Path, str]:
    """Return a small session with a tool round, reasoning, usage and metadata."""
    workspace, store_root = _store_at(tmp_path)
    store = SessionStore(store_root, workspace)
    sid = "simple"
    await store.append(sid, "r1", UserMessage(content="hello"))
    await store.append(
        sid,
        "r1",
        AssistantMessage(
            reasoning="thinking",
            tool_calls=(ToolCall("c1", "read_file", {"path": "a.py"}),),
        ),
        timing=_timing(duration_ns=900_000_000, reasoning_ns=300_000_000),
        usage=ModelUsage(
            input_tokens=200,
            output_tokens=30,
            cache_read_tokens=100,
            reasoning_tokens=5,
            ttft_any_ns=400_000_000,
        ),
    )
    await store.append(sid, "r1", ToolMessage(tool_call_id="c1", name="read_file", content="body"))
    await store.append(
        sid,
        "r1",
        AssistantMessage(content="done"),
        timing=_timing(duration_ns=500_000_000),
        usage=ModelUsage(input_tokens=300, output_tokens=10, ttft_any_ns=100_000_000),
    )
    await store.set_title(sid, "Simple session")
    return workspace, store_root, sid


async def _rich_session(tmp_path: Path) -> tuple[Path, Path, str]:
    """Return a small session covering branches, compaction, sides, images, relays and hosted tools.

    The padding turns make the branch long enough that a small transcript cap selects a window
    inside it, while the branch, checkpoint and side exchanges keep every shape a replay has.
    """
    workspace, store_root = _store_at(tmp_path)
    store = SessionStore(store_root, workspace)
    sid = "rich"
    await store.append(
        sid,
        "r1",
        UserMessage(
            content=[
                TextContent("look at this"),
                ImageContent(source=ImageBytesSource(data=b"\x89PNG\r\n\x1a\n", media_type="image/png")),
            ]
        ),
    )
    first = await store.append(
        sid,
        "r1",
        AssistantMessage(reasoning="thinking about it", tool_calls=(ToolCall("c1", "read_file", {"path": "a.py"}),)),
        timing=_timing(duration_ns=800_000_000, reasoning_ns=500_000_000),
        usage=ModelUsage(
            input_tokens=100,
            output_tokens=20,
            cache_read_tokens=60,
            reasoning_tokens=5,
            ttft_any_ns=200_000_000,
        ),
    )
    await store.append(sid, "r1", ToolMessage(tool_call_id="c1", name="read_file", content="one\ntwo"))
    # This first answer sits on the branch the fork below abandons.
    await store.append(
        sid,
        "r1",
        AssistantMessage(content="abandoned hosted answer", provider="anthropic", replay_blocks=_HOSTED_BLOCKS),
        usage=ModelUsage(input_tokens=120, output_tokens=10),
    )
    # The fork restarts from the first reply, so everything below is the active branch.
    await store.append(
        sid,
        "r2",
        AssistantMessage(content="forked answer", provider="anthropic", replay_blocks=_HOSTED_BLOCKS),
        parent=first,
        timing=_timing(duration_ns=1_000_000_000),
        usage=ModelUsage(input_tokens=80, output_tokens=9, ttft_any_ns=300_000_000),
    )
    watched_tags = {SIDE: True, WATCHED: True, ORIGIN: READER}
    await store.append(sid, "side-1", question("watched side?"), tags=watched_tags)
    await store.append(
        sid,
        "side-1",
        AssistantMessage(content="watched side answer"),
        tags=watched_tags,
        usage=ModelUsage(input_tokens=40, output_tokens=8),
    )
    unwatched_tags = {SIDE: True, WATCHED: False, ORIGIN: "recap"}
    await store.append(sid, "side-2", question("unwatched side?", origin="recap"), tags=unwatched_tags)
    await store.append(
        sid,
        "side-2",
        AssistantMessage(content="unwatched side answer"),
        tags=unwatched_tags,
        usage=ModelUsage(input_tokens=30, output_tokens=4),
    )
    relayed = Relayed(sender_id="peer-1", sender="peer", text="relayed prompt")
    await store.append(
        sid,
        "r-relay",
        UserMessage(content="relayed prompt", attributes={"prompt": "relayed prompt", "relay": relayed.mark()}),
    )
    await store.append(
        sid,
        "r-relay",
        AssistantMessage(content="relayed answer"),
        usage=ModelUsage(input_tokens=50, output_tokens=6),
    )
    for index in range(30):
        await store.append(sid, f"pad-{index}", UserMessage(content=f"padding question {index}"))
        await store.append(
            sid,
            f"pad-{index}",
            AssistantMessage(content=f"padding answer {index}"),
            usage=ModelUsage(input_tokens=10 + index, output_tokens=2),
        )
    last_pad = store.read(sid).branch()[-1].id
    await store.append(sid, "r3", UserMessage(content="continue after padding"))
    await store.append(
        sid,
        "r3",
        AssistantMessage(content="stopped answer", stop=StopInfo(reason=StopReason.MAX_OUTPUT)),
        usage=ModelUsage(input_tokens=90, output_tokens=12),
    )
    await store.checkpoint(sid, CompactedMessage(content="summary"), last_pad, 0)
    await store.set_title(sid, "Native title")
    store.set_model(sid, "model-x")
    store.set_effort(sid, "high", default="medium")
    store.set_mode(sid, "bot", bot_id="bot-1")
    return workspace, store_root, sid


async def _large_session(tmp_path: Path) -> tuple[Path, Path, str]:
    """Return a session above :data:`MIN_RUST_BYTES`, large enough for the wrapper to call the extension."""
    workspace, store_root = _store_at(tmp_path)
    store = SessionStore(store_root, workspace)
    sid = "large"
    body = "0123456789" * 4000
    await store.append(sid, "r0", UserMessage(content="start"))
    for index in range(60):
        request = f"turn-{index}"
        call = ToolCall(f"call-{index}", "read_file", {"path": f"module_{index}.py"})
        await store.append(
            sid,
            request,
            AssistantMessage(reasoning=f"thinking {index}", tool_calls=(call,)),
            timing=_timing(duration_ns=1_500_000_000, reasoning_ns=600_000_000),
            usage=ModelUsage(
                input_tokens=1000 + index,
                output_tokens=50,
                cache_read_tokens=400,
                reasoning_tokens=10,
                ttft_any_ns=500_000_000,
            ),
        )
        await store.append(sid, request, ToolMessage(tool_call_id=call.id, name="read_file", content=f"{index}:{body}"))
        await store.append(
            sid,
            request,
            AssistantMessage(content=f"answer {index}"),
            usage=ModelUsage(input_tokens=1200 + index, output_tokens=30, ttft_any_ns=100_000_000),
        )
    await store.set_title(sid, "Large session")
    store.set_model(sid, "model-large")
    store.set_effort(sid, "high", default="medium")
    assert store.session_path(sid).stat().st_size > session_core.MIN_RUST_BYTES
    return workspace, store_root, sid


# -- the Python reader is the untouched fallback ------------------------------------------------


async def test_the_python_fallback_restores_every_snapshot_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """With the extension unavailable the snapshot is the one the Python reader always built."""
    workspace, store_root, sid = await _rich_session(tmp_path)

    expected = _python_snapshot(monkeypatch, workspace, sid, store=store_root)
    with monkeypatch.context() as context:
        context.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", False)
        snapshot = load_native_session_snapshot(workspace, sid, store=store_root)

    assert _snapshot_shape(snapshot) == _snapshot_shape(expected)
    assert snapshot.title == "Native title"
    assert snapshot.model == "model-x"
    assert snapshot.effort == "high"
    assert snapshot.mode == "bot" and snapshot.bot_id == "bot-1"
    assert snapshot.conversation_bytes == SessionStore(store_root, workspace).session_path(sid).stat().st_size

    store = SessionStore(store_root, workspace)
    expected_usage = usage_from(session_usage(store.read(sid).branch()))
    assert snapshot.usage == expected_usage
    assert snapshot.usage.requests > 0 and snapshot.usage.input_tokens > 0
    assert snapshot.usage.context_tokens > 0
    assert snapshot.transcript.entries, "the transcript was replayed"
    # The watched side question is restored, the unwatched one is not, and the fork replaced the old branch.
    assert any(getattr(entry, "side", False) for entry in snapshot.transcript.entries)
    assert not any("unwatched" in getattr(entry, "text", "") for entry in snapshot.transcript.entries)
    assert not any("abandoned hosted answer" in getattr(entry, "text", "") for entry in snapshot.transcript.entries)


async def test_a_missing_session_file_yields_the_empty_snapshot(tmp_path: Path):
    """A session folder with no conversation file reads as the empty session, not an error."""
    workspace, store_root = _store_at(tmp_path)

    snapshot = load_native_session_snapshot(workspace, "missing", store=store_root)

    assert snapshot.transcript.entries == []
    assert snapshot.usage.requests == 0
    assert snapshot.usage.input_tokens == 0
    assert snapshot.usage.context_tokens == 0
    assert snapshot.title is None and snapshot.model is None and snapshot.effort is None
    assert snapshot.mode == "general" and snapshot.bot_id is None
    assert snapshot.conversation_bytes is None
    assert snapshot.updated_at == 0.0


async def test_a_metadata_only_session_matches_the_python_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A session with a header and metadata but no messages is built the same on both paths."""
    workspace, store_root = _store_at(tmp_path)
    store = SessionStore(store_root, workspace)
    await store.set_title("meta", "Only metadata")
    data_path = store.session_path("meta")

    expected = _python_snapshot(monkeypatch, workspace, "meta", store=store_root)
    assert expected.title == "Only metadata"
    assert expected.transcript.entries == []
    assert expected.usage.requests == 0
    assert expected.conversation_bytes == data_path.stat().st_size
    assert expected.updated_at > 0

    with monkeypatch.context() as context:
        context.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", False)
        fallback = load_native_session_snapshot(workspace, "meta", store=store_root)
    assert _snapshot_shape(fallback) == _snapshot_shape(expected)

    if NATIVE:
        fast = _direct_snapshot(monkeypatch, workspace, "meta", store=store_root)
        assert _snapshot_shape(fast) == _snapshot_shape(expected)


async def test_a_metadata_file_without_a_conversation_file_matches_the_python_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Metadata survives a missing data file; the file's own times and size are simply absent."""
    workspace, store_root = _store_at(tmp_path)
    store = SessionStore(store_root, workspace)
    await store.set_title("orphan", "Orphan metadata")
    store.session_path("orphan").unlink()

    expected = _python_snapshot(monkeypatch, workspace, "orphan", store=store_root)
    snapshot = load_native_session_snapshot(workspace, "orphan", store=store_root)

    assert _snapshot_shape(snapshot) == _snapshot_shape(expected)
    assert snapshot.title == "Orphan metadata"
    assert snapshot.transcript.entries == []
    assert snapshot.conversation_bytes is None
    assert snapshot.updated_at > 0, "the saved metadata time stands in for the missing file"


async def test_a_torn_final_line_is_tolerated_like_the_python_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A half-written final line is ignored, so both paths replay the complete lines before it."""
    workspace, store_root, sid = await _simple_session(tmp_path)
    original = _python_snapshot(monkeypatch, workspace, sid, store=store_root)
    data_path = SessionStore(store_root, workspace).session_path(sid)
    with data_path.open("ab") as handle:
        handle.write(b'{"kind": "message", "id": "half-written')
    torn = _python_snapshot(monkeypatch, workspace, sid, store=store_root)
    with monkeypatch.context() as context:
        context.setattr(session_core, "load_session_window", _direct_load_window)
        snapshot = load_native_session_snapshot(workspace, sid, store=store_root)

    assert _snapshot_shape(snapshot) == _snapshot_shape(torn)
    assert _entry_shape(torn.transcript) == _entry_shape(original.transcript)
    assert torn.usage == original.usage
    assert torn.conversation_bytes == data_path.stat().st_size


async def test_a_corrupt_middle_line_raises_the_python_reader_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A damaged line that is not the file's torn tail falls back to the Python reader and its exception."""
    workspace, store_root, sid = await _simple_session(tmp_path)
    data_path = SessionStore(store_root, workspace).session_path(sid)
    original = data_path.read_bytes()
    header, rest = original.split(b"\n", 1)
    data_path.write_bytes(header + b"\n" + b"{not json}\n" + rest)

    with pytest.raises(ValueError, match="Corrupt session file"):
        _python_snapshot(monkeypatch, workspace, sid, store=store_root)
    with monkeypatch.context() as context:
        context.setattr(session_core, "load_session_window", _direct_load_window)
        with pytest.raises(ValueError, match="Corrupt session file"):
            load_native_session_snapshot(workspace, sid, store=store_root)


# -- malformed or failing native answers fall back whole ----------------------------------------


async def test_every_malformed_native_result_falls_back_to_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A half-shaped native answer is treated like a missing extension, never trusted as a snapshot."""
    workspace, store_root, sid = await _simple_session(tmp_path)
    expected = _python_snapshot(monkeypatch, workspace, sid, store=store_root)
    data_path = SessionStore(store_root, workspace).session_path(sid)
    lines = data_path.read_bytes().split(b"\n")
    header = lines[0]
    first_message, third_message = lines[1], lines[3]
    usage = _usage_dict()

    def raising(*args: Any, **options: Any) -> Any:
        raise RuntimeError("the extension went away")

    bad_results: list[tuple[str, Any, Any]] = [
        ("missing", None, None),
        ("list-not-tuple", [b"", usage], None),
        ("triple", (b"", usage, 1), None),
        ("usage-missing", (b"", None), None),
        ("window-not-bytes", ("text", usage), None),
        ("window-invalid-json", (b"not json", usage), None),
        ("window-not-message", (header, usage), None),
        ("window-broken-chain", (first_message + b"\n" + third_message, usage), None),
        ("usage-not-mapping", (b"", "usage"), None),
        ("usage-missing-field", (b"", {key: value for key, value in usage.items() if key != "requests"}), None),
        ("usage-negative", (b"", _usage_dict(input_tokens=-1)), None),
        ("usage-bool-int", (b"", _usage_dict(output_tokens=True)), None),
        ("usage-float-int", (b"", _usage_dict(reasoning_tokens=1.0)), None),
        ("usage-str-int", (b"", _usage_dict(context_tokens="10")), None),
        ("usage-bad-cache-flag", (b"", _usage_dict(cache_reported=1)), None),
        ("usage-str-seconds", (b"", _usage_dict(seconds="0.5")), None),
        ("usage-bool-seconds", (b"", _usage_dict(seconds=True)), None),
        ("usage-negative-seconds", (b"", _usage_dict(seconds=-0.1)), None),
        ("raises", None, raising),
    ]

    for label, result, error in bad_results:
        with monkeypatch.context() as context:
            if error is not None:
                context.setattr(session_core, "load_session_window", error)
            else:
                context.setattr(session_core, "load_session_window", lambda *args, _r=result, **options: _r)
            snapshot = load_native_session_snapshot(workspace, sid, store=store_root)
        assert _snapshot_shape(snapshot) == _snapshot_shape(expected), label


async def test_a_failure_while_building_the_native_snapshot_falls_back_to_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Any exception while validating or replaying the window leaves the Python reader to build the snapshot."""
    workspace, store_root, sid = await _simple_session(tmp_path)
    expected = _python_snapshot(monkeypatch, workspace, sid, store=store_root)

    def boom(*args: Any, **options: Any) -> Any:
        raise RuntimeError("boom")

    for helper in ("_native_window_lines", "_native_usage"):
        with monkeypatch.context() as context:
            context.setattr(session_core, "load_session_window", lambda *args, **options: (b"", _usage_dict()))
            context.setattr(workbench_module, helper, boom)
            snapshot = load_native_session_snapshot(workspace, sid, store=store_root)
        assert _snapshot_shape(snapshot) == _snapshot_shape(expected), helper


async def test_a_file_that_changes_while_read_falls_back_to_the_python_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """When the native reader refuses a racing file, the Python reader sees what is on disk now."""
    workspace, store_root, sid = await _simple_session(tmp_path)
    store = SessionStore(store_root, workspace)
    head = store.read(sid).head_id
    data_path = store.session_path(sid)

    def racing(path: Path, *, max_entries: int, window_slack: int) -> Any:
        line = MessageLine(
            id="appended-while-reading",
            parent=head,
            session_id=sid,
            request_id="race",
            message=(UserMessage(content="appended while reading"),),
            timing=MessageTiming.instant(),
            created_at=now(),
        )
        with data_path.open("ab") as handle:
            handle.write(LINES.dump_json(line) + b"\n")
        return None

    with monkeypatch.context() as context:
        context.setattr(session_core, "load_session_window", racing)
        snapshot = load_native_session_snapshot(workspace, sid, store=store_root)

    expected = _python_snapshot(monkeypatch, workspace, sid, store=store_root)
    assert _snapshot_shape(snapshot) == _snapshot_shape(expected)
    assert snapshot.transcript.entries[-1].kind == "user"
    assert snapshot.transcript.entries[-1].text == "appended while reading"
    assert snapshot.conversation_bytes == data_path.stat().st_size


async def test_invalid_transcript_caps_keep_the_python_reader_behavior(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A cap the transcript refuses is refused the same way, without trying the native path first."""
    workspace, store_root, sid = await _simple_session(tmp_path)
    calls: list[int] = []

    def counting(*args: Any, **options: Any) -> Any:
        calls.append(1)
        return b"", _usage_dict()

    with monkeypatch.context() as context:
        context.setattr(session_core, "load_session_window", counting)
        with pytest.raises(ValueError, match="max_entries must be positive"):
            load_native_session_snapshot(workspace, sid, store=store_root, max_entries=0)
        with pytest.raises(TypeError):
            load_native_session_snapshot(workspace, sid, store=store_root, max_entries="10")  # type: ignore[arg-type]

    assert calls == [], "the native window is not asked for a cap the transcript cannot accept"


# -- differential: the native window and the Python branch build the same snapshot --------------


@requires_native
async def test_the_native_window_matches_python_for_each_transcript_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Every cap replays the same rows, usage, metadata and sizes through both paths."""
    workspace, store_root, sid = await _rich_session(tmp_path)

    for max_entries in (None, 1, 5, 12, 64, 1024):
        expected = _python_snapshot(monkeypatch, workspace, sid, store=store_root, max_entries=max_entries)
        fast = _direct_snapshot(monkeypatch, workspace, sid, store=store_root, max_entries=max_entries)

        assert _snapshot_shape(fast) == _snapshot_shape(expected), f"cap {max_entries}"
        assert fast.usage == expected.usage
        assert fast.title == "Native title" and fast.model == "model-x" and fast.effort == "high"
        assert fast.mode == "bot" and fast.bot_id == "bot-1"
        assert fast.conversation_bytes == expected.conversation_bytes
        expected_cap = DEFAULT_TRANSCRIPT_MAX_ENTRIES if max_entries is None else max_entries
        assert fast.transcript.max_entries == expected_cap
        if max_entries == 1:
            full = _python_snapshot(monkeypatch, workspace, sid, store=store_root, max_entries=1024)
            assert len(fast.transcript.entries) < len(full.transcript.entries), "the window really was trimmed"
            assert fast.usage == full.usage, "usage still counts the replies before the window"


@requires_native
async def test_a_large_session_takes_the_native_fast_path_without_reading_the_full_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The real wrapper hands back a window for a file above the threshold, and Python never reads it whole."""
    workspace, store_root, sid = await _large_session(tmp_path)
    expected = _python_snapshot(monkeypatch, workspace, sid, store=store_root, max_entries=20)

    real = session_core.load_session_window
    calls: list[tuple[int, int, object]] = []

    def spy(path: Any, *, max_entries: int, window_slack: int) -> Any:
        result = real(path, max_entries=max_entries, window_slack=window_slack)
        calls.append((max_entries, window_slack, result))
        return result

    with monkeypatch.context() as context:
        context.setattr(session_core, "load_session_window", spy)
        context.setattr(SessionStore, "read", lambda self, session_id: (_ for _ in ()).throw(AssertionError("read")))
        fast = load_native_session_snapshot(workspace, sid, store=store_root, max_entries=20)

    assert len(calls) == 1, "one native window for the requested cap"
    assert calls[0][0] == 20 and calls[0][1] == WINDOW_SLACK
    assert calls[0][2] is not None, "the file is above the wrapper's threshold"
    assert _snapshot_shape(fast) == _snapshot_shape(expected)
    assert fast.usage == expected.usage
    assert fast.title == "Large session" and fast.model == "model-large" and fast.effort == "high"
    assert fast.transcript.entries, "the window was replayed"
    assert fast.transcript.max_entries == 20

    # The default cap is the configured transcript cap, measured on the same file.
    with monkeypatch.context() as context:
        context.setattr(session_core, "load_session_window", spy)
        default = load_native_session_snapshot(workspace, sid, store=store_root)
    full = _python_snapshot(monkeypatch, workspace, sid, store=store_root, max_entries=1024)
    assert calls[-1][0] == DEFAULT_TRANSCRIPT_MAX_ENTRIES
    assert calls[-1][1] == WINDOW_SLACK
    assert _snapshot_shape(default) == _snapshot_shape(full)
    assert len(default.transcript.entries) > len(fast.transcript.entries), "the small cap dropped earlier rows"
    assert default.usage == expected.usage, "usage counts the whole branch whatever the transcript cap"


@requires_native
async def test_a_large_session_falls_back_when_the_extension_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A file big enough for Rust still uses the Python reader when the optional extension is off."""
    workspace, store_root, sid = await _large_session(tmp_path)
    expected = _python_snapshot(monkeypatch, workspace, sid, store=store_root, max_entries=20)

    with monkeypatch.context() as context:
        context.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", False)
        snapshot = load_native_session_snapshot(workspace, sid, store=store_root, max_entries=20)

    assert _snapshot_shape(snapshot) == _snapshot_shape(expected)
