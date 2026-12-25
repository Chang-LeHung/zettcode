"""Native session-core differential tests against the Python reference readers.

The module skips cleanly when ``_session_core`` has not been built. Each comparison checks the
exact window bytes, branch length, window start and the nine usage fields against the Python
records/replay/usage code this checkout would use without the extension.
"""

from __future__ import annotations

import copy
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import session_core_support as support
from zett_agent.extensions.compaction import CompactedMessage
from zett_agent.messages import (
    AssistantMessage,
    ImageBytesSource,
    ImageContent,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from zett_agent.stop import StopInfo, StopReason

from zettcode.engine.storage import session_core

pytestmark = pytest.mark.skipif(
    not session_core.RUST_SESSION_CORE_AVAILABLE,
    reason="the optional _session_core extension is not built in this checkout",
)

EXTENSION = session_core._EXTENSION


def direct_window(path: Path, max_entries: int, window_slack: int) -> dict[str, object] | None:
    """Call the Rust extension directly, bypassing the 2 MiB wrapper threshold."""
    return EXTENSION.load_session_window(str(path), max_entries, window_slack)


def direct_context(path: Path) -> dict[str, object] | None:
    """Call the Rust context entry point directly."""
    return EXTENSION.load_session_context(str(path))


def assert_window_matches(path: Path, max_entries: int, window_slack: int) -> dict[str, object]:
    """Compare one native window result with the Python reference."""
    expected_window, expected_usage, expected_start = support.reference_window(path, max_entries, window_slack)
    raw = direct_window(path, max_entries, window_slack)
    assert raw is not None, "native window should parse this session"
    assert raw["window"] == expected_window
    assert raw["window_start"] == expected_start
    session = support.parse_session(path)
    assert raw["branch_len"] == len(session.branch())
    assert raw["usage"] == expected_usage
    return raw


def assert_context_matches(path: Path) -> dict[str, object]:
    """Compare one native context result with the Python reference."""
    expected_bytes, expected_tokens = support.reference_context(path)
    raw = direct_context(path)
    assert raw is not None, "native context should parse this session"
    assert raw["context"] == expected_bytes
    assert raw["context_tokens"] == expected_tokens
    return raw


def test_simple_chain_window_and_usage_match_python(tmp_path: Path):
    path = support.write_session(
        support.session_file(tmp_path),
        [
            support.header(),
            support.message("m1", None, [UserMessage(content="hello")]),
            support.message(
                "m2",
                "m1",
                [
                    AssistantMessage(
                        content="hi", reasoning="thinking", tool_calls=(ToolCall("c1", "read", {"path": "a"}),)
                    )
                ],
                usage_value=support.usage(100, 40, cache_read=60, cache_write=10, reasoning=15, ttft_any_ns=250_000),
                timing_value=support.timing(1_000_000),
            ),
            support.message("m3", "m2", [ToolMessage(tool_call_id="c1", name="read", content="body", success=False)]),
            support.message(
                "m4",
                "m3",
                [AssistantMessage(content="done")],
                usage_value=support.usage(120, 20, ttft_any_ns=200_000),
                timing_value=support.timing(2_000_000),
            ),
        ],
    )

    for max_entries, slack in ((0, 0), (1, 0), (2, 1), (3, 0), (10, 0), (100, 64)):
        assert_window_matches(path, max_entries, slack)
    assert_context_matches(path)


def test_branching_head_overrides_and_abandoned_usage_match_python(tmp_path: Path):
    path = support.write_session(
        support.session_file(tmp_path, "branched"),
        [
            support.header("branched"),
            support.message(
                "m1",
                None,
                [UserMessage(content="root")],
                session_id="branched",
                usage_value=support.usage(10, 1),
                timing_value=support.timing(1_000_000),
            ),
            support.message(
                "m2",
                "m1",
                [AssistantMessage(content="abandoned answer")],
                session_id="branched",
                usage_value=support.usage(999, 99),
                timing_value=support.timing(1_000_000),
            ),
            support.message(
                "m3",
                "m2",
                [UserMessage(content="abandoned question")],
                session_id="branched",
                usage_value=support.usage(888, 88),
                timing_value=support.timing(1_000_000),
            ),
            support.head("m1"),
            support.message(
                "f1",
                "m1",
                [AssistantMessage(content="forked answer")],
                session_id="branched",
                usage_value=support.usage(20, 2),
                timing_value=support.timing(1_000_000),
            ),
        ],
    )

    session = support.parse_session(path)
    assert [line.id for line in session.branch()] == ["m1", "f1"]
    raw = assert_window_matches(path, 0, 0)
    assert raw["branch_len"] == 2
    assert raw["usage"]["input_tokens"] == 30
    assert raw["usage"]["requests"] == 2
    assert_context_matches(path)


def test_head_to_empty_root_and_unknown_head_fall_back(tmp_path: Path):
    empty_root = support.write_session(
        support.session_file(tmp_path, "empty-root"),
        [
            support.header("empty-root"),
            support.message("m1", None, [UserMessage(content="one")], session_id="empty-root"),
            support.head(None),
        ],
    )
    raw = assert_window_matches(empty_root, 5, 64)
    assert raw["window"] == b""
    assert raw["usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cache_reported": True,
        "reasoning_tokens": 0,
        "seconds": 0.0,
        "requests": 0,
        "context_tokens": 0,
    }

    unknown_head = support.write_session(
        support.session_file(tmp_path, "bad-head"),
        [
            support.header("bad-head"),
            support.message("m1", None, [UserMessage(content="one")], session_id="bad-head"),
            support.head("missing"),
        ],
    )
    with pytest.raises(ValueError):
        support.parse_session(unknown_head)
    assert direct_window(unknown_head, 5, 64) is None
    assert direct_context(unknown_head) is None


def test_compactions_and_abandoned_checkpoints_match_python(tmp_path: Path):
    path = support.write_session(
        support.session_file(tmp_path, "compact"),
        [
            support.header("compact"),
            support.message("m1", None, [UserMessage(content="q1")], session_id="compact"),
            support.message(
                "m2",
                "m1",
                [AssistantMessage(content="a1")],
                session_id="compact",
                usage_value=support.usage(100, 10),
                timing_value=support.timing(1_000_000),
            ),
            support.message("m3", "m2", [UserMessage(content="q2")], session_id="compact"),
            support.compaction("c1", "m2", 1, session_id="compact", summary="early"),
            support.message(
                "m4",
                "m3",
                [AssistantMessage(content="a2")],
                session_id="compact",
                usage_value=support.usage(200, 20),
                timing_value=support.timing(1_000_000),
            ),
            support.compaction("c2", "m3", 2, session_id="compact", summary="latest"),
            support.head("m1"),
            support.message(
                "f1",
                "m1",
                [AssistantMessage(content="fork")],
                session_id="compact",
                usage_value=support.usage(300, 30),
                timing_value=support.timing(1_000_000),
            ),
            support.compaction("c3", "m2", 9, session_id="compact", summary="abandoned"),
        ],
    )

    raw = assert_window_matches(path, 2, 1)
    assert raw["usage"]["input_tokens"] == 300
    assert raw["usage"]["requests"] == 1
    assert_context_matches(path)
    session = support.parse_session(path)
    checkpoint, tail = session.active()
    assert checkpoint is None and [line.id for line in tail] == ["m1", "f1"]


def test_checkpoint_tie_uses_first_and_whole_tail(tmp_path: Path):
    path = support.write_session(
        support.session_file(tmp_path, "tie"),
        [
            support.header("tie"),
            support.message("m1", None, [UserMessage(content="q1")], session_id="tie"),
            support.message("m2", "m1", [AssistantMessage(content="a1")], session_id="tie"),
            support.compaction("c1", "m2", 3, session_id="tie", summary="first"),
            support.compaction("c2", "m2", 3, session_id="tie", summary="second"),
            support.message("m3", "m2", [UserMessage(content="q2")], session_id="tie"),
        ],
    )

    assert_context_matches(path)
    assert_window_matches(path, 0, 0)


def test_context_without_checkpoint_and_empty_file(tmp_path: Path):
    no_checkpoint = support.write_session(
        support.session_file(tmp_path, "plain"),
        [
            support.header("plain"),
            support.message("m1", None, [UserMessage(content="q1")], session_id="plain"),
            support.message("m2", "m1", [AssistantMessage(content="a1")], session_id="plain"),
        ],
    )
    assert_context_matches(no_checkpoint)
    assert_window_matches(no_checkpoint, 0, 0)

    empty = support.write_session_bytes(support.session_file(tmp_path, "empty"), b"")
    raw = assert_window_matches(empty, 5, 64)
    assert raw["window"] == b""
    assert raw["branch_len"] == 0 and raw["window_start"] == 0
    assert raw["usage"]["cache_reported"] is True
    raw_context = assert_context_matches(empty)
    assert raw_context["context"] == b"" and raw_context["context_tokens"] == 0


def test_side_watched_and_entries_added_by_variants_match_python(tmp_path: Path):
    t0 = support.utc(2026, 1, 1, 0, 0, 0)
    t1 = support.utc(2026, 1, 1, 0, 0, 2)
    t2 = support.utc(2026, 1, 1, 0, 0, 1)
    t3 = datetime(2026, 1, 1, 2, 0, 3, 500_000, tzinfo=timezone(timedelta(hours=2)))
    lines = [
        support.header(),
        support.message("m1", None, [UserMessage(content="q1")]),
        support.message(
            "side-unwatched",
            "m1",
            [AssistantMessage(content="hidden", reasoning="r", tool_calls=(ToolCall("t1", "read", {}),))],
            usage_value=support.usage(5, 1),
            tags={"side": True, "origin": "recap"},
        ),
        support.message(
            "side-watched",
            "side-unwatched",
            [AssistantMessage(content="watched", reasoning="r", tool_calls=(ToolCall("t1", "read", {}),))],
            usage_value=support.usage(6, 2),
            tags={"side": True, "watched": True},
        ),
        support.message(
            "side-string-false",
            "side-watched",
            [AssistantMessage(content="string is truthy")],
            tags={"side": "false"},
        ),
        support.message("m2", "side-string-false", [SystemMessage(content="instructions")]),
        support.message("m3", "m2", [ToolMessage(tool_call_id="t1", name="read", content="x")]),
        support.message(
            "m4",
            "m3",
            [AssistantMessage(reasoning="only reasoning")],
        ),
        support.message(
            "m5",
            "m4",
            [
                AssistantMessage(
                    content="answer",
                    reasoning="why",
                    tool_calls=(ToolCall("c1", "read", {"path": "a"}), ToolCall("c2", "grep", {"q": "x"})),
                )
            ],
        ),
        support.message(
            "m6",
            "m5",
            [
                AssistantMessage(
                    content="with hosted",
                    replay_blocks=(
                        {"type": "server_tool_use", "id": "call-1", "name": "web_search", "input": {}},
                        {"type": "web_search_tool_result", "tool_use_id": "call-1", "content": []},
                        {"type": "server_tool_use", "id": "call-2", "name": "web_fetch", "input": {}},
                    ),
                )
            ],
        ),
        support.message(
            "m7",
            "m6",
            [AssistantMessage(content="cut off", stop=StopInfo(reason=StopReason.MAX_OUTPUT))],
        ),
        support.message(
            "m8",
            "m7",
            [AssistantMessage(content="", stop=StopInfo(reason=StopReason.REFUSAL))],
        ),
        support.message("m9", "m8", [CompactedMessage(content="checkpoint in a message line")]),
        support.message(
            "m10",
            "m9",
            [AssistantMessage(content="a", reasoning="b")],
            timing_value=support.timing(1_000_000, reasoning=(t0, t2, 2_000_000), content=(t2, t1, 1_000_000)),
        ),
        support.message(
            "m11",
            "m10",
            [AssistantMessage(content="end")],
            timing_value=support.timing(
                500_000,
                reasoning=(t0, t1, 2_000_000),
                content=(t2, t3, 2_500_000),
            ),
        ),
    ]
    path = support.write_session(support.session_file(tmp_path), lines)

    for max_entries, slack in ((0, 0), (1, 0), (2, 0), (3, 1), (5, 0), (10, 64), (50, 64)):
        assert_window_matches(path, max_entries, slack)
    assert_context_matches(path)


def test_float_zero_tags_are_falsy_like_python(tmp_path: Path):
    """A JSON ``0.0`` tag is false to Python: serde must not read a number as a non-empty object."""
    path = support.write_session(
        support.session_file(tmp_path, "floats"),
        [
            support.header("floats"),
            support.message(
                "m1",
                None,
                [AssistantMessage(content="a", reasoning="r")],
                session_id="floats",
                tags={"side": 0.0},
            ),
            support.message(
                "m2",
                "m1",
                [AssistantMessage(content="b")],
                session_id="floats",
                tags={"side": True, "watched": 0.0},
            ),
            support.message("m3", "m2", [AssistantMessage(content="c")], session_id="floats"),
        ],
    )
    for max_entries, slack in ((0, 0), (1, 0), (2, 0), (3, 0), (10, 64)):
        assert_window_matches(path, max_entries, slack)
    assert_context_matches(path)


def test_numeric_values_never_stand_for_objects_and_ambiguous_dates_fall_back(tmp_path: Path):
    """Numbers are not objects to pydantic, and dates the Python versions disagree on are left to Python."""
    header = _header_record()
    message = _valid_message_record()
    cases: dict[str, list[object]] = {
        "metadata float": [header, {**message, "metadata": 1.5}],
        "metadata huge int": [header, {**message, "metadata": 123456789012345678901234567890}],
        "tags float": [header, {**message, "tags": 1.5}],
        "attributes float": [
            header,
            {**message, "message": [{"kind": 2, "data": {"content": "hi", "attributes": 1.5}}]},
        ],
        "tool arguments float": [
            header,
            {
                **message,
                "message": [
                    {"kind": 3, "data": {"content": "x", "tool_calls": [{"id": "1", "name": "n", "arguments": 1.5}]}}
                ],
            },
        ],
        "stop detail float": [
            header,
            {
                **message,
                "message": [{"kind": 3, "data": {"content": "x", "stop": {"reason": "other", "detail": 1.5}}}],
            },
        ],
        "hour 24 created_at": [header, {**message, "created_at": "2026-01-01T24:00:00Z"}],
        "hour-only offset created_at": [header, {**message, "created_at": "2026-01-01T00:00:00+05"}],
        "other separator created_at": [header, {**message, "created_at": "2026-01-01X00:00:00Z"}],
        "hour 24 timing": [
            header,
            {**message, "timing": {**message["timing"], "started_at": "2026-01-01T24:00:00Z"}},
        ],
    }
    for label, records in cases.items():
        path = support.write_session(support.session_file(tmp_path, label.replace(" ", "-")), records)
        rejected = False
        try:
            for raw in path.read_bytes().split(b"\n"):
                if not raw.strip():
                    continue
                parsed = support.LINES.validate_json(raw)
                if isinstance(parsed, support.MessageLine):
                    _ = parsed.message[0]
                elif isinstance(parsed, support.CompactionLine):
                    _ = parsed.message
        except Exception:
            rejected = True
        assert rejected, f"{label}: pydantic should reject the record"
        assert direct_window(path, 0, 0) is None, f"{label}: window should fall back"
        assert direct_context(path) is None, f"{label}: context should fall back"

    # A compact offset is one pydantic takes; the native parser still hands it to Python rather than guess.
    compact = support.write_session(
        support.session_file(tmp_path, "compact-offset"),
        [header, {**message, "created_at": "2026-01-01T00:00:00+0530"}],
    )
    compact_line = support.line_json({**message, "created_at": "2026-01-01T00:00:00+0530"}).encode()
    assert isinstance(support.LINES.validate_json(compact_line), support.MessageLine)
    assert direct_window(compact, 0, 0) is None
    assert direct_context(compact) is None


def test_array_shaped_records_and_bytes_markers_fall_back(tmp_path: Path):
    """Serde's array-positional structs and Python's bytes-marker decoding may not disagree with pydantic."""
    header = _header_record()
    message = _valid_message_record()
    marker = {"__kcs_bytes__": "YQ=="}
    bad_marker = {"__kcs_bytes__": "bad!!"}

    def data(**fields: object) -> dict[str, object]:
        return {**message, "message": [{"kind": 3, "data": {"content": "x", **fields}}]}

    cases: dict[str, list[object]] = {
        "root array": [header, ["message"]],
        "usage array": [header, {**message, "usage": []}],
        "timing array": [header, {**message, "timing": []}],
        "data array": [header, {**message, "message": [{"kind": 3, "data": []}]}],
        "data marker": [header, {**message, "message": [{"kind": 3, "data": marker}]}],
        "data unknown bad marker": [header, data(extra=bad_marker)],
        "attributes marker": [header, data(attributes=marker)],
        "tool item marker": [header, data(tool_calls=[marker])],
        "tool arguments bad marker": [
            header,
            data(tool_calls=[{"id": "1", "name": "n", "arguments": bad_marker}]),
        ],
        "replay block marker": [header, data(replay_blocks=[marker])],
        "text bad source marker": [
            header,
            data(content=[{"text": "x", "source": {"data": bad_marker}}]),
        ],
        "source marker": [header, data(content=[{"source": marker}])],
        "source unknown bad marker": [
            header,
            data(content=[{"source": {"url": "https://x", "extra": bad_marker}}]),
        ],
        "source url bad marker": [
            header,
            data(content=[{"text": "x", "source": {"url": bad_marker}}]),
        ],
    }
    for label, records in cases.items():
        path = support.write_session(support.session_file(tmp_path, label.replace(" ", "-")), records)
        rejected = False
        try:
            for raw in path.read_bytes().split(b"\n"):
                if not raw.strip():
                    continue
                parsed = support.LINES.validate_json(raw)
                if isinstance(parsed, support.MessageLine):
                    _ = parsed.message[0]
                elif isinstance(parsed, support.CompactionLine):
                    _ = parsed.message
        except Exception:
            rejected = True
        assert rejected, f"{label}: pydantic should reject the record"
        assert direct_window(path, 0, 0) is None, f"{label}: window should fall back"
        assert direct_context(path) is None, f"{label}: context should fall back"

    # A valid marker in a skipped extra field is accepted by pydantic; the native parser still hands it back.
    accepted = support.write_session(support.session_file(tmp_path, "data-extra-marker"), [header, data(extra=marker)])
    parsed = support.LINES.validate_json(support.line_json(data(extra=marker)).encode())
    assert isinstance(parsed, support.MessageLine) and parsed.message[0].content == "x"
    assert direct_window(accepted, 0, 0) is None
    assert direct_context(accepted) is None

    # A non-object envelope passes through the lazy Messages reader; the native window still refuses it.
    positional = support.write_session(
        support.session_file(tmp_path, "envelope-positional"),
        [header, {**message, "message": [[3, {"content": "x"}]]}],
    )
    assert direct_window(positional, 0, 0) is None
    assert direct_context(positional) is None

    # Python keeps the last value of a repeated object key, so a repeated `__kcs_bytes__` key is still a marker.
    line = support.line_json(data(attributes=marker)).encode()
    field = b'"__kcs_bytes__": "YQ=="'
    assert line.count(field) == 1
    duplicate = line.replace(field, b'"__kcs_bytes__": "YQ==", "__kcs_bytes__": "YQ=="')
    rejected = False
    try:
        _ = support.LINES.validate_json(duplicate).message[0]
    except Exception:
        rejected = True
    assert rejected, "Python treats the repeated marker key as one marker object"
    repeated = support.write_session_bytes(
        support.session_file(tmp_path, "repeated-marker-key"),
        support.line_json(header).encode() + b"\n" + duplicate + b"\n",
    )
    assert direct_window(repeated, 0, 0) is None
    assert direct_context(repeated) is None


def test_lines_python_json_reader_refuses_fall_back(tmp_path: Path):
    """A line pydantic's JSON reader refuses is never accepted natively, even where serde would skip it.

    Skipping a value without reading its strings or numbers lets a lone surrogate escape, invalid UTF-8, an
    integer literal past Python's digit limit or nesting past its reader pass the native parse while
    ``LINES.validate_json`` refuses the whole line; each must hand the file back to Python. A conservative
    fallback for a line Python accepts is fine: the full read still answers.
    """
    header = support.line_json(_header_record()).encode()
    message = _valid_message_record()
    line = support.line_json(message).encode()

    def timing_with(extra: bytes) -> bytes:
        marker = b'"timing": {'
        assert line.count(marker) == 1
        return line.replace(marker, marker + extra + b", ")

    def replacing(fragment: bytes, replacement: bytes) -> bytes:
        assert line.count(fragment) == 1
        return line.replace(fragment, replacement)

    # Each splice writes the malformed bytes after serialization, so no encoder repairs the escape.
    # Fields are replaced in place rather than appended as a second key: a repeated key is refused by serde's
    # derive on its own, which would hide whether the skipped value itself was validated.
    raw_cases: dict[str, bytes] = {
        "surrogate unknown top": line[:-1] + b', "unknown_top": "\\ud800"}',
        "surrogate tags value": replacing(b'"tags": {}', b'"tags": {"other": "\\ud800"}'),
        "surrogate tags side array": replacing(b'"tags": {}', b'"tags": {"side": [1, "\\ud800"]}'),
        "surrogate tags side object": replacing(b'"tags": {}', b'"tags": {"side": {"x": "\\ud800"}}'),
        "surrogate timing extra": timing_with(b'"extra": "\\ud800"'),
        "surrogate usage extra": replacing(b'"usage": {', b'"usage": {"extra": "\\ud800", '),
        "surrogate cache flag": replacing(b'"cache_reported": true', b'"cache_reported": {"x": "\\ud800"}'),
        "surrogate cache list": replacing(b'"cache_reported": true', b'"cache_reported": ["\\ud800"]'),
        "invalid utf8 unknown top": line[:-1] + b', "unknown_top": "\xff"}',
        "invalid utf8 tags value": replacing(b'"tags": {}', b'"tags": {"other": "\xff"}'),
        "tags nested 200 deep": replacing(b'"tags": {}', b'"tags": {"other": ' + b"[" * 200 + b"1" + b"]" * 200 + b"}"),
    }
    for label, raw in raw_cases.items():
        with pytest.raises(ValueError):
            support.LINES.validate_json(raw)
        path = support.write_session_bytes(
            support.session_file(tmp_path, label.replace(" ", "-")), header + b"\n" + raw + b"\n"
        )
        assert direct_window(path, 0, 0) is None, f"{label}: window should fall back"
        assert direct_context(path) is None, f"{label}: context should fall back"

    # An integer literal past the interpreter's digit limit (3.11+, default 4300) makes Python's `int()` refuse
    # the value; whether pydantic's reader refuses it too, the native parser hands the line back.
    limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else 0
    if limit:
        huge = replacing(b'"tags": {}', b'"tags": {"other": ' + b"9" * (limit + 1) + b"}")
        path = support.write_session_bytes(
            support.session_file(tmp_path, "huge-integer"), header + b"\n" + huge + b"\n"
        )
        assert direct_window(path, 0, 0) is None
        assert direct_context(path) is None

    # The same malformed escape inside a side exchange or off the active branch still reaches pydantic's JSON
    # reader, which refuses the whole line, so neither is skipped natively just because nothing decodes it.
    side = (
        support.line_json({**message, "id": "s1", "tags": {"side": True}})
        .encode()
        .replace(b'"content": "hi"', b'"content": "hi", "extra": "\\ud800"')
    )
    with pytest.raises(ValueError):
        support.LINES.validate_json(side)
    path = support.write_session_bytes(
        support.session_file(tmp_path, "side-envelope"),
        header + b"\n" + line + b"\n" + side + b"\n",
    )
    assert direct_window(path, 0, 0) is None
    assert direct_context(path) is None

    off_branch = (
        support.line_json({**message, "id": "off", "parent": "m1"})
        .encode()
        .replace(b'"content": "hi"', b'"content": "hi", "extra": "\\ud800"')
    )
    with pytest.raises(ValueError):
        support.LINES.validate_json(off_branch)
    path = support.write_session_bytes(
        support.session_file(tmp_path, "off-branch"),
        header + b"\n" + line + b"\n" + off_branch + b"\n" + support.line_json(support.head("m1")).encode() + b"\n",
    )
    assert direct_window(path, 0, 0) is None
    assert direct_context(path) is None

    # Fields pydantic ignores, numbers past f64 (but below Python's digit limit) and deep-but-valid nesting are
    # all accepted by the full read; the native parser hands those lines back instead of guessing.
    accepted_fallbacks = [
        line[:-1] + b', "unknown_top": 1}',
        timing_with(b'"extra": 1'),
        replacing(b'"usage": {', b'"usage": {"extra": 1, '),
        replacing(b'"tags": {}', b'"tags": {"other": ' + b"9" * 400 + b"}"),
        replacing(b'"metadata": {}', b'"metadata": {"deep": ' + b"[" * 150 + b"1" + b"]" * 150 + b"}"),
    ]
    for index, raw in enumerate(accepted_fallbacks):
        support.LINES.validate_json(raw)
        path = support.write_session_bytes(
            support.session_file(tmp_path, f"accepted-{index}"), header + b"\n" + raw + b"\n"
        )
        assert direct_window(path, 0, 0) is None
        assert direct_context(path) is None

    # Valid escapes and ordinary nesting stay native: ASCII-escaped Unicode text and nested metadata are read
    # and matched against the Python reference.
    escaped = json.dumps(
        json.loads(support.line_json({**message, "metadata": {"text": "中文\nline", "nested": {"a": [1, {"b": 2}]}}})),
        ensure_ascii=True,
        sort_keys=True,
    ).encode()
    path = support.write_session_bytes(
        support.session_file(tmp_path, "escaped-unicode"), header + b"\n" + escaped + b"\n"
    )
    assert_window_matches(path, 0, 0)
    assert_context_matches(path)


def test_usage_timing_and_cache_reporting_variants_match_python(tmp_path: Path):
    t0 = support.utc(2026, 1, 1, 0, 0, 0)
    t1 = support.utc(2026, 1, 1, 0, 0, 2)
    t2 = support.utc(2026, 1, 1, 0, 0, 1)
    t3 = datetime(2026, 1, 1, 2, 0, 3, 500_000, tzinfo=timezone(timedelta(hours=2)))
    lines = [
        support.header(),
        support.message(
            "m1",
            None,
            [AssistantMessage(content="one")],
            usage_value=support.usage(10, 5, cache_read=4, cache_write=1, ttft_any_ns=0),
            timing_value=support.timing(1_000_000),
        ),
        support.message(
            "m2",
            "m1",
            [AssistantMessage(content="two")],
            usage_value=support.usage(0, 3, reasoning=1, ttft_any_ns=None),
            timing_value=support.timing(9_000_000, reasoning=(t0, t1, 2_000_000), content=(t2, t3, 2_500_000)),
        ),
        support.message(
            "m3",
            "m2",
            [AssistantMessage(content="three")],
            usage_value=support.usage(7, 2, cache_reported=False, ttft_any_ns=500_000),
            timing_value=support.timing(2_000_000),
        ),
        support.message(
            "m4",
            "m3",
            [AssistantMessage(content="four")],
            usage_value=support.usage(0, 1),
            timing_value=support.timing(1_000_000, content=(t2, t3, 2_500_000)),
        ),
        support.message(
            "m5",
            "m4",
            [AssistantMessage(content="five")],
            usage_value=support.usage(9, 1, cache_reported=True, ttft_content_ns=100),
            timing_value=support.timing(1_000_000),
        ),
    ]
    path = support.write_session(support.session_file(tmp_path), lines)

    raw = assert_window_matches(path, 0, 0)
    usage = raw["usage"]
    assert usage["input_tokens"] == 26
    assert usage["output_tokens"] == 12
    assert usage["cache_read_tokens"] == 4
    assert usage["cache_write_tokens"] == 1
    assert usage["reasoning_tokens"] == 1
    assert usage["cache_reported"] is False
    assert usage["requests"] == 5
    assert usage["context_tokens"] == 9
    # ttft_any_ns=0 is present and takes the duration window; the next line falls back to its segments.
    expected_seconds = 0.001 + 3.5 + 0.0015 + 2.5 + 0.0
    assert usage["seconds"] == pytest.approx(expected_seconds, rel=0, abs=1e-12)

    # Hand-written records cover the before-validator that treats a missing or non-bool cache_reported as False.
    base = json.loads(support.line_json(lines[1]))
    raw_records = [json.loads(support.line_json(lines[0]))]
    for index, cache_reported in enumerate((None, 0, "false", True, False), start=1):
        record = copy.deepcopy(base)
        record["id"] = f"r{index}"
        record["parent"] = None if index == 1 else f"r{index - 1}"
        record["request_id"] = f"req{index}"
        usage_block = record["usage"]
        if cache_reported is None:
            usage_block.pop("cache_reported")
        else:
            usage_block["cache_reported"] = cache_reported
        raw_records.append(record)
    hand_path = support.write_session(support.session_file(tmp_path, "hand"), raw_records)
    hand = assert_window_matches(hand_path, 0, 0)
    assert hand["usage"]["requests"] == 5


def test_far_apart_segment_timestamps_round_like_python(tmp_path: Path):
    """``timedelta.total_seconds()`` divides the exact microsecond span once; the native core must agree."""
    start = datetime(1900, 1, 1, tzinfo=timezone.utc)
    end = datetime(2300, 1, 1, 0, 0, 0, 123457, tzinfo=timezone.utc)
    path = support.write_session(
        support.session_file(tmp_path, "far"),
        [
            support.header("far"),
            support.message(
                "m1",
                None,
                [AssistantMessage(content="answer")],
                session_id="far",
                usage_value=support.usage(10, 2),
                timing_value=support.timing(1_000_000, reasoning=(start, end, 1)),
            ),
        ],
    )
    raw = assert_window_matches(path, 0, 0)
    assert raw["usage"]["seconds"] == (end - start).total_seconds()


def test_images_and_multimodal_content_match_python(tmp_path: Path):
    user = UserMessage(
        content=[
            TextContent(text="look at this"),
            ImageContent(
                source=ImageBytesSource(data=b"\x89PNG\r\n\x1a\nfake", media_type="image/png"),
                detail="high",
                alt_text="a fake screenshot",
            ),
        ]
    )
    path = support.write_session(
        support.session_file(tmp_path),
        [
            support.header(),
            support.message("m1", None, [user]),
            support.message("m2", "m1", [AssistantMessage(content="nice")]),
        ],
    )

    raw = assert_window_matches(path, 10, 0)
    decoded = [support.LINES.validate_json(line) for line in raw["window"].split(b"\n")]
    assert decoded[0].message[0].content[1].source.data == b"\x89PNG\r\n\x1a\nfake"
    assert_context_matches(path)


def test_large_session_wrapper_uses_parallel_and_cache(tmp_path: Path):
    lines: list[object] = [support.header("big")]
    parent: str | None = None
    for index in range(140):
        node = f"m{index}"
        if index % 2 == 0:
            message = UserMessage(content=f"question {index} " + ("q" * 12_000))
            usage_value = None
        else:
            message = AssistantMessage(content=f"answer {index} " + ("a" * 20_000))
            usage_value = support.usage(100 + index, 20 + index, cache_read=50, ttft_any_ns=125_000)
        lines.append(
            support.message(
                node,
                parent,
                [message],
                session_id="big",
                usage_value=usage_value,
                timing_value=support.timing(1_250_000),
            )
        )
        parent = node
    path = support.write_session(support.session_file(tmp_path, "big"), lines)
    assert path.stat().st_size > session_core.MIN_RUST_BYTES

    # Profile first, before any other call has populated the process cache for this key.
    profile = EXTENSION.load_session_window_profile(str(path), 12, support.WINDOW_SLACK)
    assert profile is not None
    timings = profile["timings"]
    for key in (
        "read_ms",
        "range_ms",
        "parse_ms",
        "combine_ms",
        "branch_ms",
        "usage_ms",
        "window_select_ms",
        "window_copy_ms",
        "lines",
        "window_lines",
        "cache_hit",
    ):
        assert key in timings
    assert timings["cache_hit"] is False
    assert timings["lines"] == 141
    assert timings["window_lines"] == profile["branch_len"] - profile["window_start"]
    assert all(
        math.isfinite(timings[key]) and timings[key] >= 0
        for key in (
            "read_ms",
            "range_ms",
            "parse_ms",
            "combine_ms",
            "branch_ms",
            "usage_ms",
            "window_select_ms",
            "window_copy_ms",
        )
    )

    expected_window, expected_usage, expected_start = support.reference_window(path, 12, support.WINDOW_SLACK)
    fast = session_core.load_session_window(path, max_entries=12, window_slack=support.WINDOW_SLACK)
    assert fast is not None
    window, usage = fast
    assert window == expected_window
    assert usage == expected_usage
    session = support.parse_session(path)
    direct = direct_window(path, 12, support.WINDOW_SLACK)
    assert direct is not None
    assert direct["window_start"] == expected_start
    assert direct["branch_len"] == len(session.branch())
    assert direct["window"] == expected_window

    cached = EXTENSION.load_session_window_profile(str(path), 12, support.WINDOW_SLACK)
    assert cached is not None and cached["timings"]["cache_hit"] is True
    assert cached["window"] == expected_window

    small = support.write_session(
        support.session_file(tmp_path, "small"),
        [support.header("small"), support.message("m1", None, [UserMessage(content="tiny")], session_id="small")],
    )
    assert session_core.load_session_window(small, max_entries=1, window_slack=0) is None


def test_cache_keeps_at_most_eight_entries_and_clears_on_overflow(tmp_path: Path):
    path = support.write_session(
        support.session_file(tmp_path),
        [
            support.header(),
            support.message("m1", None, [UserMessage(content="q1")]),
            support.message("m2", "m1", [AssistantMessage(content="a1")]),
        ],
    )

    def profile(max_entries: int) -> bool:
        raw = EXTENSION.load_session_window_profile(str(path), max_entries, 0)
        assert raw is not None
        return bool(raw["timings"]["cache_hit"])

    # Eight distinct keys: first visits always miss because the path is unique to this test.
    for index in range(8):
        assert profile(200 + index) is False
    # The key inserted last is still present.
    assert profile(207) is True
    # Eight more distinct keys cannot fit beside it; at least one clear must drop it.
    for index in range(8):
        assert profile(300 + index) is False
    assert profile(207) is False
    assert profile(207) is True


def test_cache_invalidation_after_append_and_rewrite(tmp_path: Path):
    path = support.write_session(
        support.session_file(tmp_path),
        [
            support.header(),
            support.message(
                "m1",
                None,
                [UserMessage(content="q1")],
                usage_value=support.usage(1, 1),
                timing_value=support.timing(1_000_000),
            ),
        ],
    )
    first = assert_window_matches(path, 1, 0)
    assert first["usage"]["requests"] == 1

    with path.open("ab") as handle:
        handle.write(support.line_json(support.message("m2", "m1", [AssistantMessage(content="a2")])).encode() + b"\n")
    second = assert_window_matches(path, 1, 0)
    assert second["usage"]["requests"] == 1
    assert second["branch_len"] == 2
    assert first["window"] != second["window"]

    # Same length, different content and an explicit newer mtime must miss the cache.
    data = path.read_bytes()
    rewritten = data.replace(b'"id": "m2"', b'"id": "x2"', 1)
    assert len(rewritten) == len(data) and rewritten != data
    path.write_bytes(rewritten)
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    third = assert_window_matches(path, 1, 0)
    assert b'"id": "x2"' in third["window"]


def test_cache_detects_same_size_same_mtime_rewrite_and_replacement(tmp_path: Path):
    path = support.write_session(
        support.session_file(tmp_path),
        [
            support.header(),
            support.message("m1", None, [UserMessage(content="q1")]),
            support.message("m2", "m1", [AssistantMessage(content="AAAA")]),
        ],
    )
    first = assert_window_matches(path, 2, 0)
    assert b"AAAA" in first["window"]
    original = path.stat()

    # Rewrite in place with the same size and restored mtime: only the bytes say the file changed.
    rewritten = path.read_bytes().replace(b"AAAA", b"BBBB")
    assert len(rewritten) == original.st_size
    path.write_bytes(rewritten)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    second = assert_window_matches(path, 2, 0)
    assert b"BBBB" in second["window"]

    # A new inode with the same size and mtime is a different file even if the bytes had matched.
    path.unlink()
    replaced = rewritten.replace(b"BBBB", b"CCCC")
    assert len(replaced) == original.st_size
    path.write_bytes(replaced)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    third = assert_window_matches(path, 2, 0)
    assert b"CCCC" in third["window"]


def test_cache_identity_catches_rewrite_outside_the_sample_and_same_bytes_replacement(tmp_path: Path):
    """On Unix the change time and inode catch a file whose sampled bytes and timestamps were kept."""
    if os.name != "posix":
        pytest.skip("stable std exposes no Unix change time or file index on Windows")
    content = "A" * 20_000
    path = support.write_session(
        support.session_file(tmp_path),
        [
            support.header(),
            support.message("m1", None, [UserMessage(content="q1")]),
            support.message("m2", "m1", [AssistantMessage(content=content)]),
        ],
    )
    first = assert_window_matches(path, 2, 0)
    original = path.stat()
    data = path.read_bytes()
    offset = data.index(b"A" * 20_000) + 10_000
    assert 4096 < offset < len(data) - 4096
    changed = data[:offset] + b"B" + data[offset + 1 :]
    assert len(changed) == len(data)
    path.write_bytes(changed)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    second = assert_window_matches(path, 2, 0)
    assert second["window"] != first["window"]
    assert b"B" in second["window"]

    # A replacement with the same bytes, size and timestamps is still a different file on Unix.
    current = path.stat()
    copy = tmp_path / "replacement.jsonl"
    copy.write_bytes(changed)
    os.utime(copy, ns=(current.st_atime_ns, current.st_mtime_ns))
    os.replace(copy, path)
    cached = EXTENSION.load_session_window_profile(str(path), 2, 0)
    assert cached is not None and cached["timings"]["cache_hit"] is False


def test_native_follows_symlinks_and_rejects_non_file_paths(tmp_path: Path):
    path = support.write_session(
        support.session_file(tmp_path),
        [
            support.header(),
            support.message("m1", None, [UserMessage(content="q1")]),
            support.message("m2", "m1", [AssistantMessage(content="a1")]),
        ],
    )
    link = tmp_path / "linked.jsonl"
    scan = session_core.scan_ledger(path, 0)
    assert scan is not None
    try:
        link.symlink_to(path)
    except (OSError, NotImplementedError):
        pass  # Symlinks need a privilege this runner does not have (Windows without developer mode).
    else:
        assert_window_matches(link, 2, 0)
        assert_context_matches(link)
        assert session_core.scan_ledger(link, 0) == scan
        broken = tmp_path / "broken.jsonl"
        broken.symlink_to(tmp_path / "missing.jsonl")
        assert direct_window(broken, 2, 0) is None
        assert direct_context(broken) is None
        assert session_core.scan_ledger(broken, 0) is None

    missing = tmp_path / "missing.jsonl"
    assert direct_window(missing, 2, 0) is None
    assert direct_context(missing) is None
    assert session_core.scan_ledger(missing, 0) is None
    directory = tmp_path / "directory"
    directory.mkdir()
    assert direct_window(directory, 2, 0) is None
    assert direct_context(directory) is None
    assert session_core.scan_ledger(directory, 0) is None
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "fifo.jsonl"
        os.mkfifo(fifo)
        assert direct_window(fifo, 2, 0) is None
        assert direct_context(fifo) is None
        assert session_core.scan_ledger(fifo, 0) is None


def test_final_line_without_newline_and_blank_trailing_bytes(tmp_path: Path):
    lines = [
        support.header(),
        support.message("m1", None, [UserMessage(content="q1")]),
        support.message("m2", "m1", [AssistantMessage(content="a1")]),
    ]
    full = support.write_session(support.session_file(tmp_path, "full"), lines)
    complete_tail = support.write_session_bytes(
        support.session_file(tmp_path, "complete-tail"),
        support.session_file(tmp_path, "full").read_bytes().rstrip(b"\n"),
    )
    assert_window_matches(complete_tail, 10, 0)
    assert_context_matches(complete_tail)

    blank_tail = support.write_session_bytes(
        support.session_file(tmp_path, "blank-tail"),
        full.read_bytes() + b"   \t",
    )
    assert_window_matches(blank_tail, 10, 0)

    torn = support.write_session_bytes(
        support.session_file(tmp_path, "torn"),
        full.read_bytes() + b'{"kind": "message", "id": "half',
    )
    # Python ignores the torn final line; the native parser refuses and lets Python handle it.
    assert support.parse_session(torn).branch()[-1].id == "m2"
    assert direct_window(torn, 10, 0) is None
    assert direct_context(torn) is None


def _valid_message_record() -> dict[str, object]:
    return json.loads(
        support.line_json(
            support.message(
                "m1",
                None,
                [UserMessage(content="hi")],
                usage_value=support.usage(10, 2),
                timing_value=support.timing(1_000_000),
            )
        )
    )


def _header_record() -> dict[str, object]:
    return json.loads(support.line_json(support.header()))


def test_corrupt_and_constraint_failures_return_none(tmp_path: Path):
    header = _header_record()
    message = _valid_message_record()

    cases: dict[str, list[object]] = {}

    cases["invalid json"] = [header, b"not json", message]
    cases["unknown kind"] = [header, {**message, "kind": "bogus"}]
    cases["missing message field"] = [header, {key: value for key, value in message.items() if key != "message"}]
    cases["message null"] = [header, {**message, "message": None}]
    cases["message object"] = [header, {**message, "message": {"a": 1}}]
    cases["message string"] = [header, {**message, "message": "hi"}]
    cases["invalid created_at"] = [header, {**message, "created_at": "not-a-date"}]
    cases["missing timing"] = [header, {key: value for key, value in message.items() if key != "timing"}]
    cases["negative duration"] = [
        header,
        {**message, "timing": {**message["timing"], "duration_ns": -1}},  # type: ignore[dict-item]
    ]
    cases["partial timing span"] = [
        header,
        {
            **message,
            "timing": {
                **message["timing"],  # type: ignore[dict-item]
                "reasoning_started_at": "2026-01-01T00:00:00Z",
            },
        },
    ]
    cases["usage constraint"] = [
        header,
        {**message, "usage": {**message["usage"], "cache_read_tokens": 999}},  # type: ignore[dict-item]
    ]
    cases["usage wrong type"] = [header, {**message, "usage": "lots"}]
    cases["negative usage"] = [
        header,
        {**message, "usage": {**message["usage"], "input_tokens": -1}},  # type: ignore[dict-item]
    ]
    cases["bad timing timestamp"] = [
        header,
        {
            **message,
            "timing": {**message["timing"], "started_at": "nope"},  # type: ignore[dict-item]
        },
    ]
    cases["unknown parent"] = [header, message, {**message, "id": "m2", "parent": "missing"}]
    cases["compaction unknown parent"] = [
        header,
        message,
        json.loads(support.line_json(support.compaction("c1", "missing", 1, summary="summary"))),
    ]
    cases["compaction wrong message kind"] = [
        header,
        message,
        {
            "kind": "compaction",
            "id": "c1",
            "parent": "m1",
            "version": 1,
            "message": [{"kind": 2, "data": {"content": "not compacted"}}],
            "created_at": "2026-01-01T00:00:00Z",
        },
    ]
    cases["cycle"] = [
        header,
        {**message, "id": "m1", "parent": "m2"},
        {**message, "id": "m2", "parent": "m1"},
    ]
    for label, records in cases.items():
        path = support.write_session(support.session_file(tmp_path, label.replace(" ", "-").replace("/", "-")), records)
        assert direct_window(path, 0, 0) is None, f"{label}: window should fall back"
        assert direct_context(path) is None, f"{label}: context should fall back"


def test_corrupt_envelopes_in_window_fall_back_but_context_stays_raw(tmp_path: Path):
    """Message decoding is lazy: a bad envelope rejects the window, while raw context lines still match."""
    header = _header_record()
    message = _valid_message_record()
    cases: dict[str, list[object]] = {}
    cases["unknown envelope kind"] = [
        header,
        message,
        {**message, "id": "bad", "parent": "m1", "message": [{"kind": 99, "data": {}}]},
    ]
    cases["malformed image marker"] = [
        header,
        message,
        {
            **message,
            "id": "m2",
            "parent": "m1",
            "message": [
                {
                    "kind": 2,
                    "data": {
                        "content": [
                            {
                                "source": {
                                    "data": {"__kcs_bytes__": "not-base64!!"},
                                    "media_type": "image/png",
                                },
                                "detail": "auto",
                                "alt_text": None,
                            }
                        ]
                    },
                }
            ],
        },
    ]
    cases["malformed content part"] = [
        header,
        message,
        {
            **message,
            "id": "m2",
            "parent": "m1",
            "message": [{"kind": 2, "data": {"content": [5]}}],
        },
    ]
    cases["unknown stop reason"] = [
        header,
        message,
        {
            **message,
            "id": "m2",
            "parent": "m1",
            "message": [{"kind": 3, "data": {"content": "x", "stop": {"reason": "bogus"}}}],
        },
    ]

    for label, records in cases.items():
        path = support.write_session(support.session_file(tmp_path, label.replace(" ", "-")), records)
        assert direct_window(path, 0, 0) is None, f"{label}: window should fall back"
        assert direct_context(path) is None, f"{label}: context should fall back"


def test_unknown_envelope_older_than_window_stays_lazy(tmp_path: Path):
    """A corrupt envelope nobody looks into does not prevent the native window from being built."""
    header = _header_record()
    message = _valid_message_record()
    bad = {**message, "id": "bad", "parent": "m1", "message": [{"kind": 99, "data": {}}]}
    good = {
        **message,
        "id": "m2",
        "parent": "bad",
        "message": [{"kind": 2, "data": {"content": "hello"}}],
    }
    path = support.write_session(support.session_file(tmp_path), [header, message, bad, good])
    # max_entries=0, slack=0 looks only at m2 (one user entry), never at bad.
    assert_window_matches(path, 0, 0)
