"""Ledger ``_row_of`` byte-path and native ``scan_ledger`` differential tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import session_core_support as support

from zettcode.engine.storage import ledger as ledger_module
from zettcode.engine.storage import session_core
from zettcode.engine.storage.ledger import _row_of, _scan

RUST_AVAILABLE = session_core.RUST_SESSION_CORE_AVAILABLE
requires_rust = pytest.mark.skipif(
    not RUST_AVAILABLE,
    reason="the optional _session_core extension is not built in this checkout",
)

HEADER = b'{"kind": "session", "version": 1, "session_id": "s", "created_at": "2026-01-01T00:00:00Z"}\n'


def record(**fields: object) -> bytes:
    """Serialize one ledger record as a single JSON line with a trailing newline."""
    return json.dumps(fields, ensure_ascii=False, allow_nan=False, sort_keys=True).encode() + b"\n"


def base_usage(**fields: object) -> dict[str, object]:
    """Return a minimal valid usage block with optional overrides."""
    return {"input_tokens": 10, "output_tokens": 2, **fields}


def message_record(
    *,
    request_id: object = "r1",
    created_at: object = "2026-01-01T00:00:00Z",
    usage: object = None,
    timing: object = None,
    message: object = None,
    kind: object = "message",
) -> dict[str, object]:
    """Build one valid message record dictionary."""
    return {
        "kind": kind,
        "request_id": request_id,
        "created_at": created_at,
        "usage": base_usage() if usage is None else usage,
        "timing": {"duration_ns": 1000, "reasoning_duration_ns": 200} if timing is None else timing,
        "message": ([{"kind": 3, "data": {"model": "m1", "content": "answer"}}] if message is None else message),
    }


def test_row_of_str_and_bytes_agree_across_edge_cases():
    lines: list[str] = [
        json.dumps(message_record()),
        json.dumps(message_record(usage={"input_tokens": 5, "ttft_any_ns": 0, "ttft_content_ns": 7})),
        json.dumps(message_record(usage={"input_tokens": 5, "ttft_any_ns": 3, "ttft_content_ns": 9})),
        json.dumps(message_record(usage={"input_tokens": 5, "cache_reported": False})),
        json.dumps(message_record(usage={"input_tokens": 5, "cache_reported": 0})),
        json.dumps(message_record(usage={"input_tokens": 5, "cache_reported": None})),
        json.dumps(message_record(usage={"input_tokens": 5, "cache_reported": "false"})),
        json.dumps(message_record(usage={"input_tokens": -1, "output_tokens": True, "cache_read_tokens": 1.0})),
        json.dumps(message_record(created_at="2026-01-01T00:00:00+02:00")),
        json.dumps(message_record(created_at="bad")),
        json.dumps(message_record(created_at=123)),
        json.dumps(message_record(request_id=5)),
        json.dumps(message_record(request_id=None)),
        json.dumps(message_record(request_id=True)),
        json.dumps(message_record(timing={"duration_ns": -5, "reasoning_duration_ns": True})),
        json.dumps(message_record(timing=[])),
        json.dumps(message_record(message="not a list")),
        json.dumps(message_record(message={"0": {"data": {"model": "nested"}}})),
        json.dumps(message_record(kind="session")),
        '{"kind":"message","request_id":"compact","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":1}}',
        '{"kind": "message", "request_id": "space-null", "created_at": "2026-01-01T00:00:00Z", "usage": null}',
        '{"kind": "message", "request_id": "tight-null", "created_at": "2026-01-01T00:00:00Z", "usage":null}',
        '{"kind": "message", "request_id": "no-usage", "created_at": "2026-01-01T00:00:00Z"}',
        "not json",
        '{"kind": "message", "usage": {"input_tokens": 3}, "created_at": "bad"}',
        '{"kind": "message", "usage": {"input_tokens": 3}, "created_at": "2026-01-01T00:00:00Z"}',
        '{"kind": "message", "request_id": "r", "usage": {"input_tokens": 3}, "created_at": "2026-01-01T00:00:00Z"}',
    ]
    for line in lines:
        from_str = _row_of(line)
        from_bytes = _row_of(line.encode())
        assert from_bytes == from_str, line
        assert from_str is None or len(from_str) == 13


def scan_file(tmp_path: Path, name: str, body: bytes, *, header: bytes = HEADER) -> tuple[Path, int]:
    """Write a ledger file and return it with the offset just past its header."""
    path = tmp_path / name / "data.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + body)
    return path, len(header)


@requires_rust
def test_scan_ledger_differential_table(tmp_path: Path):
    usage_blocks: list[dict[str, object]] = [
        base_usage(),
        {},
        {"input_tokens": 5, "ttft_any_ns": 0, "ttft_content_ns": 7},
        {"input_tokens": 5, "ttft_any_ns": 3, "ttft_content_ns": 9},
        {"input_tokens": 5, "ttft_any_ns": None, "ttft_content_ns": 9},
        {"input_tokens": 5, "ttft_any_ns": -1, "ttft_content_ns": -2},
        {"input_tokens": 5, "ttft_any_ns": True, "ttft_content_ns": 1.0},
        {"input_tokens": 5, "cache_reported": False},
        {"input_tokens": 5, "cache_reported": True},
        {"input_tokens": 5, "cache_reported": 0},
        {"input_tokens": 5, "cache_reported": None},
        {"input_tokens": 5, "cache_reported": "false"},
        {"input_tokens": -1, "output_tokens": True, "cache_read_tokens": 1.0},
        {"input_tokens": 5, "cache_write_tokens": 3, "reasoning_tokens": 2},
    ]
    usage_cases = [
        record(**message_record(request_id=f"u{index}", usage=block)) for index, block in enumerate(usage_blocks)
    ]
    timestamp_cases = [
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00+02:00",
        "2026-01-01T00:00:00-05:30",
        "2026-01-01T00:00:00.123456Z",
        "2026-01-01T00:00:00.123Z",
        "2026-01-01T00:00:00.123456-05:30",
        "2026-01-01T00:00:00-00:00",
        "2026-01-01T00:00:00+23:59",
        "2026-01-01 00:00:00Z",
        "2026-01-01T00:00:00",
        "2026-01-01",
        "1969-12-31T23:59:59.500000Z",
        "1969-12-31T23:59:59Z",
        "2024-02-29T00:00:00Z",
    ]
    lines: list[bytes] = []
    lines.extend(usage_cases)
    for index, stamp in enumerate(timestamp_cases):
        lines.append(record(**message_record(request_id=f"ts{index}", created_at=stamp)))
    for request_id in ("text", 5, None, True, False, -0, 'escaped\n"quote"'):
        if isinstance(request_id, int) and not isinstance(request_id, bool) and request_id == 0:
            # JSON `-0` is written as a raw token below to exercise Python's int normalisation.
            lines.append(
                b'{"kind":"message","request_id":-0,"created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":1}}\n'
            )
            continue
        lines.append(record(**message_record(request_id=request_id)))
    for index, message in enumerate(
        (
            [{"data": {"model": "nested-model"}}],
            [{"data": {"model": ""}}],
            [{"data": {"model": 5}}],
            [{"data": {}}],
            [],
            "string-message",
            {"0": {"data": {"model": "object-message"}}},
            [{"data": {"model": "first"}}, {"data": {"model": "second"}}],
        )
    ):
        lines.append(record(**message_record(request_id=f"model{index}", message=message)))
    for index, timing in enumerate(
        (None, [], {}, {"duration_ns": -5, "reasoning_duration_ns": True}, {"duration_ns": 1.5})
    ):
        lines.append(record(**message_record(request_id=f"timing{index}", timing=timing)))
    # Lines that count as entries but produce no row.
    lines.extend(
        [
            b'not json "kind": "message"\n',
            b'{"kind":"message","broken"\n',
            b'  "kind": "message"  garbage\n',
            b'{"kind": "message", "id": "no-usage"}\n',
            b'{"kind": "session", "usage": {"input_tokens": 99}, "created_at": "2026-01-01T00:00:00Z"}\n',
            b"plain line\n",
            b"\n",
            b'{"kind": "message", "request_id": "null-usage", "created_at": "2026-01-01T00:00:00Z", "usage": null}\n',
            b'{"kind": "message", "request_id": "tight-null", "created_at": "2026-01-01T00:00:00Z", "usage":null}\n',
            b'{"kind": "message", "request_id": "no-usage-2", "created_at": "2026-01-01T00:00:00Z"}\n',
            # A line without its trailing newline is left for the next scan.
            record(**message_record(request_id="tail-incomplete"))[:-1],
        ]
    )
    path, offset = scan_file(tmp_path, "table", b"".join(lines))

    expected = support.reference_scan(path, offset)
    assert expected is not None
    actual = session_core.scan_ledger(path, offset)
    assert actual == expected
    rows, entries, new_offset = actual
    complete = lines[:-1]  # the last line has no trailing newline and is left for the next scan
    assert entries == sum(1 for line in complete if b'"kind": "message"' in line or b'"kind":"message"' in line)
    assert len(rows) > 20
    assert all(len(row) == 13 for row in rows)
    # Spot-check the semantics the table is here to pin.
    cache_values = {row[0]: row[8] for row in rows}
    assert cache_values["u0"] is True
    assert cache_values["u7"] is False
    assert cache_values["u8"] is True
    assert cache_values["u9"] is True
    assert cache_values["u10"] is True
    assert cache_values["u11"] is True
    timestamps = {row[0]: (row[1], row[2]) for row in rows}
    assert timestamps["ts0"] == ("2026-01-01T00:00:00Z", 1767225600)
    assert timestamps["ts1"] == ("2026-01-01T00:00:00+02:00", 1767218400)
    assert timestamps["ts4"] == ("2026-01-01T00:00:00.123Z", 1767225600)
    assert timestamps["ts5"] == ("2026-01-01T00:00:00.123456-05:30", 1767245400)
    assert timestamps["ts6"] == ("2026-01-01T00:00:00-00:00", 1767225600)
    assert timestamps["ts7"] == ("2026-01-01T00:00:00+23:59", 1767139260)
    assert timestamps["ts11"] == ("1969-12-31T23:59:59.500000Z", 0)
    assert timestamps["ts12"] == ("1969-12-31T23:59:59Z", -1)
    models = {row[0]: row[3] for row in rows}
    assert models["model0"] == "nested-model"
    assert models["model1"] == "unknown"
    assert models["model2"] == "unknown"
    assert models["model4"] == "unknown"
    assert models["model5"] == "unknown"
    assert models["model7"] == "first"
    by_id = {row[0]: row for row in rows}
    assert by_id["u0"][10] == 1000 and by_id["u0"][11] == 200 and by_id["u0"][12] == 0
    assert by_id["u2"][12] == 7  # ttft_any_ns=0 falls back to ttft_content_ns
    assert by_id["u3"][12] == 3
    assert by_id["u5"][12] == 0
    assert by_id["u12"][4:8] == [0, 0, 0, 0]
    assert by_id["u13"][9] == 3 and by_id["u13"][7] == 2


@requires_rust
def test_scan_ledger_timestamp_forms_match_or_fall_back(tmp_path: Path):
    """Only the canonical timestamp is decided natively; every other digit-leading form goes back to Python.

    ``datetime.fromisoformat`` accepts week dates, short forms, whitespace before a zone and zero-digit fractions on
    some Python versions and rejects them on others, and Python 3.14+ normalizes day 00 with 24:00. A form starting
    with anything but a four-digit year is rejected by every supported version, so the scan may skip it directly.
    """
    canonical = [
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00+02:00",
        "2026-01-01T00:00:00-05:30",
        "2026-01-01T00:00:00.123Z",
        "2026-01-01T00:00:00.123456Z",
        "2026-01-01T00:00:00.123456-05:30",
        "2026-01-01 00:00:00Z",
        "2026-01-01T00:00:00",
        "2026-01-01",
        "1969-12-31T23:59:59.500000Z",
        "1969-12-31T23:59:59Z",
        "2024-02-29T00:00:00Z",
        # Inside the exact float-second bound, at both ends and exactly on them.
        "2514-05-30T01:53:03.999999Z",
        "2514-05-30T01:53:04Z",
        "1425-08-04T22:06:56Z",
        "1425-08-04T22:06:56.000001Z",
    ]
    for index, stamp in enumerate(canonical):
        line = record(**message_record(request_id="r", created_at=stamp))
        path, offset = scan_file(tmp_path, f"canonical-{index}", line)
        native = session_core.scan_ledger(path, offset)
        assert native == support.reference_scan(path, offset), stamp
        assert native is not None and [row[0] for row in native[0]] == ["r"], stamp

    fallback = [
        # Invalid dates and zones, which only Python may judge (formats can be normalized or rejected by version).
        "2026-02-29T00:00:00Z",
        "2026-13-01T00:00:00Z",
        "2026-01-01T00:00:00z",
        "2026-01-01T00:00:00ZZ",
        "2026-01-01T00:00:00Z ",
        "2026-01-01T00:00:60Z",
        "2026-01-01T00:00:00+24:00",
        "2026-01-01T00:00:00+05",
        "2026-01-01T00:00:00+0530",
        "2026-01-01T00:00:00+05:60",
        "2026-01-01T00:00:00.1Z",
        "2026-01-01T00:00:00.1234Z",
        "2026-01-01T00:00:00.1234567Z",
        "2026-01-01T00:00:00,123Z",
        "2026-01-01X00:00:00Z",
        "2026-01-01T24:00:00Z",
        "2026-01-01T00:00Z",
        # Whitespace and a zero-digit fraction before a zone, which CPython accepts on some versions.
        "2026-01-01T00:00:00 +05:30",
        "2026-01-01T00:00:00\tZ",
        "2026-01-01T00:00:00\nZ",
        "2026-01-01T00:00:00.Z",
        "2026-01-01T00:00:00.+05:30",
        "2026-01-01T00:00:00.123456 +05:30",
        "2026-01-01T00:00:00.123456\tZ",
        # Python 3.14+ normalizes day 00 through 24:00.
        "2026-01-00T24:00:00",
        "2026-01-00T24:00:00Z",
        # Short and week forms newer Pythons accept.
        "2026-W01",
        "2026-W01-1",
        "2026W01",
        "2026W011",
        "2026-W01Z",
        "20260101",
        "2026-001",
        # Exact timestamps beyond the bound where Python's float division can round across a second.
        "2514-05-30T01:53:04.000001Z",
        "1425-08-04T22:06:55.999999Z",
        "9999-12-31T23:59:59.999999Z",
        "0001-01-01T00:00:00Z",
    ]
    for index, stamp in enumerate(fallback):
        line = record(**message_record(request_id="r", created_at=stamp))
        path, offset = scan_file(tmp_path, f"fallback-{index}", line)
        native = session_core.scan_ledger(path, offset)
        expected = support.reference_scan(path, offset)
        assert native is None, f"{stamp}: must go back to Python instead of being decided natively"
        assert expected is not None
        python_row = _row_of(line.decode())
        assert expected[0] == ([] if python_row is None else [list(python_row)]), stamp

    for index, stamp in enumerate(("bad", "not-a-time", "", " 2026-01-01T00:00:00Z", "999-01-01")):
        line = record(**message_record(request_id="r", created_at=stamp))
        path, offset = scan_file(tmp_path, f"skip-{index}", line)
        native = session_core.scan_ledger(path, offset)
        assert native == support.reference_scan(path, offset), stamp
        assert native is not None and native[0] == [], stamp


@requires_rust
def test_scan_ledger_leaves_long_integer_literals_to_python(tmp_path: Path):
    """Python's ``json`` converts integers through ``int()``, which refuses literals past its digit limit."""
    # 641 digits passes the smallest limit Python lets `sys.set_int_max_str_digits` take (640), but the
    # native scanner still hands the line back instead of assuming which limit is in force.
    over_minimum = (
        b'{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z",'
        b'"usage":{"input_tokens":2},"extra":' + b"9" * 641 + b"}\n"
    )
    path, offset = scan_file(tmp_path, "over-minimum", over_minimum)
    assert session_core.scan_ledger(path, offset) is None
    expected = support.reference_scan(path, offset)
    assert expected is not None and [row[0] for row in expected[0]] == ["r"]

    # At that minimum the row is still read natively, as the default limits (none on 3.10, 4300 later) do.
    at_minimum = over_minimum.replace(b"9" * 641, b"9" * 640)
    path, offset = scan_file(tmp_path, "at-minimum", at_minimum)
    reference = support.reference_scan(path, offset)
    assert reference is not None and [row[0] for row in reference[0]] == ["r"]
    assert session_core.scan_ledger(path, offset) == reference

    # Past the interpreter's own limit (3.11+, default 4300) Python's `json` refuses the whole document, so
    # the full scan drops the row; the native scanner hands the line over either way.
    limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else 0
    if limit:
        too_long = over_minimum.replace(b"9" * 641, b"9" * (limit + 1))
        path, offset = scan_file(tmp_path, "too-long", too_long)
        assert session_core.scan_ledger(path, offset) is None
        assert _row_of(too_long.decode()) is None
        dropped = support.reference_scan(path, offset)
        assert dropped is not None and dropped[0] == [] and dropped[1] == 1


@requires_rust
def test_scan_ledger_leaves_deep_nesting_to_python(tmp_path: Path):
    """Python's ``json`` reader raises RecursionError past a version-dependent nesting depth."""

    def line(depth: int) -> bytes:
        return (
            b'{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z",'
            b'"usage":{"input_tokens":2},"extra":' + b"[" * depth + b"1" + b"]" * depth + b"}\n"
        )

    # Shallow nesting is decided natively and matches the Python reference.
    for depth in (50, 127):
        path, offset = scan_file(tmp_path, f"deep-ok-{depth}", line(depth))
        native = session_core.scan_ledger(path, offset)
        assert native is not None, depth
        assert native == support.reference_scan(path, offset), depth

    # Past the conservative bound the line is handed to Python, whose own recursion limit decides.
    for depth in (128, 200, 1000, 200_000):
        path, offset = scan_file(tmp_path, f"deep-fallback-{depth}", line(depth))
        assert session_core.scan_ledger(path, offset) is None, depth
        reference = support.reference_scan(path, offset)
        assert reference is not None and reference[1] == 1, depth


def test_deeply_nested_json_is_a_damaged_ledger_line_not_a_failure(tmp_path: Path):
    """``sys.getrecursionlimit`` is version- and user-dependent, so a reader that cannot descend drops the line."""
    line = (
        b'{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z",'
        b'"usage":{"input_tokens":2},"extra":' + b"[" * 200_000 + b"1" + b"]" * 200_000 + b"}\n"
    )
    row = _row_of(line.decode())
    assert row is None or row[0] == "r"

    # A header Python cannot descend is treated as unreadable rather than failing the workspace read.
    path = tmp_path / "deep-header" / "data.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"[" * 200_000 + b"1" + b"]" * 200_000 + b"\n")
    scanned = _scan(path, None)
    assert scanned is not None

    # A metadata file Python cannot descend is an unreadable title, not a failed listing.
    folder = tmp_path / "deep-title"
    folder.mkdir()
    (folder / ledger_module.SESSION_METADATA_FILE).write_text("[" * 200_000 + "1" + "]" * 200_000, encoding="utf-8")
    assert ledger_module._title_of(folder) is None


@requires_rust
def test_scan_ledger_offset_semantics(tmp_path: Path):
    body = b"".join(
        [
            record(**message_record(request_id="a")),
            record(**message_record(request_id="b")),
            record(**message_record(request_id="c"))[:-1],
        ]
    )
    path, header_end = scan_file(tmp_path, "offsets", body)
    data = path.read_bytes()

    whole = support.reference_scan(path, 0)
    assert session_core.scan_ledger(path, 0) == whole

    after_first = data.index(b"\n", header_end) + 1
    partial = support.reference_scan(path, after_first)
    assert session_core.scan_ledger(path, after_first) == partial
    rows, entries, offset = session_core.scan_ledger(path, after_first)
    assert [row[0] for row in rows] == ["b"]
    assert entries == 1
    assert offset == len(data) - (len(record(**message_record(request_id="c"))) - 1)

    # An offset in the middle of a line scans from that byte to the next newline, as Python's file iterator does.
    mid = header_end + 10
    midway = support.reference_scan(path, mid)
    assert session_core.scan_ledger(path, mid) == midway

    # At or past the end of complete data.
    assert session_core.scan_ledger(path, len(data)) == ([], 0, len(data))
    assert session_core.scan_ledger(path, len(data) - 1) == ([], 0, len(data) - 1)
    assert session_core.scan_ledger(path, len(data) + 1) is None
    assert session_core.scan_ledger(path, -1) is None

    # start_offset=0 includes the header line: it is not a message, so it contributes no row or entry.
    assert whole is not None and whole[1] == 2


@requires_rust
def test_scan_ledger_falls_back_on_unmodelled_values(tmp_path: Path):
    # Positive integers beyond u64 are counted exactly by Python, so the native scan gives up.
    huge = (
        b'{"kind":"message","request_id":"huge","created_at":"2026-01-01T00:00:00Z",'
        b'"usage":{"input_tokens":999999999999999999999999999999}}\n'
    )
    path, offset = scan_file(tmp_path, "huge", huge)
    assert _row_of(huge.decode().strip())[4] > 2**64  # Python keeps the big integer
    assert session_core.scan_ledger(path, offset) is None

    for name, raw in (
        ("float-request-id", record(**message_record(request_id=1.5))),
        ("list-request-id", record(**message_record(request_id=[1, 2]))),
        ("object-request-id", record(**message_record(request_id={"a": 1}))),
        ("week-timestamp", record(**message_record(created_at="2026-W01-1"))),
        ("compact-timestamp", record(**message_record(created_at="20260101"))),
    ):
        path, offset = scan_file(tmp_path, name, raw)
        assert session_core.scan_ledger(path, offset) is None, name
        assert support.reference_scan(path, offset) is not None, name

    invalid_utf8 = (
        b'{"kind":"message","request_id":"bad\xff","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2}}\n'
    )
    path, offset = scan_file(tmp_path, "invalid-utf8", invalid_utf8)
    assert session_core.scan_ledger(path, offset) is None

    nan = (
        b'{"kind":"message","request_id":"nan","created_at":"2026-01-01T00:00:00Z",'
        b'"usage":{"input_tokens":2},"extra":NaN}\n'
    )
    path, offset = scan_file(tmp_path, "nan", nan)
    assert session_core.scan_ledger(path, offset) is None
    assert support.reference_scan(path, offset) is not None  # Python's json accepts NaN; fall back to it


@requires_rust
def test_scan_ledger_falls_back_on_forms_python_versions_disagree_about(tmp_path: Path):
    """Timestamps that ``datetime.fromisoformat`` takes on one Python version and not another go to Python."""
    ambiguous = [
        "2026-01-01T00:00:00-0530",
        "2026-01-01T00:00:00+05",
        "2026-01-01T00:00:00+05:60",
        "2026-01-01T00:00:00+05:30:00",
        "2026-01-01T00:00:00+05:30:00.5",
        "2026-01-01T00:00:00+053000.5",
        "2026-01-01T00:00:00.1Z",
        "2026-01-01T00:00:00.12Z",
        "2026-01-01T00:00:00.1234567Z",
        "2026-01-01T24:00:00Z",
        "2026-01-01T00:00Z",
        "2026-01-01X00:00:00Z",
        # `int(datetime.timestamp())` is a float division; beyond these bounds it can round across a second.
        "9999-12-31T23:59:59.999999Z",
        "0001-01-01T00:00:00Z",
    ]
    for index, stamp in enumerate(ambiguous):
        path, offset = scan_file(tmp_path, f"ambiguous-{index}", record(**message_record(created_at=stamp)))
        assert session_core.scan_ledger(path, offset) is None, stamp
        assert support.reference_scan(path, offset) is not None, stamp


@requires_rust
def test_scan_ledger_falls_back_on_strings_python_json_takes(tmp_path: Path):
    """Lone surrogate escapes are valid to Python's json and not to serde; the line is left to Python."""
    lines = {
        "model": b'{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2},"message":[{"kind":3,"data":{"model":"\\ud800"}}]}\n',
        "top-level key": b'{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2},"\\ud800":1}\n',
        "usage key": b'{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2,"\\ud800":1}}\n',
        "timing key": b'{"kind":"message","request_id":"r","created_at":"2026-01-01T00:00:00Z","usage":{"input_tokens":2},"timing":{"duration_ns":1,"\\ud800":1}}\n',
    }
    for name, raw in lines.items():
        path, offset = scan_file(tmp_path, name.replace(" ", "-"), raw)
        assert _row_of(raw.decode()) is not None, name
        assert session_core.scan_ledger(path, offset) is None, name
        assert support.reference_scan(path, offset) is not None, name


@requires_rust
def test_scan_ledger_matches_python_on_missing_and_empty_files(tmp_path: Path):
    missing = tmp_path / "missing" / "data.jsonl"
    assert session_core.scan_ledger(missing, 0) is None

    empty = tmp_path / "empty" / "data.jsonl"
    empty.parent.mkdir(parents=True)
    empty.write_bytes(b"")
    assert session_core.scan_ledger(empty, 0) == ([], 0, 0)
    assert session_core.scan_ledger(empty, 1) is None

    header_only, offset = scan_file(tmp_path, "header-only", b"")
    assert session_core.scan_ledger(header_only, offset) == ([], 0, offset)
    assert session_core.scan_ledger(header_only, offset) == support.reference_scan(header_only, offset)


async def test_python_scan_integration_uses_native_only_for_full_rescans(tmp_path: Path, monkeypatch):
    """``_scan`` calls the native scanner on a full rescan, keeps Python for appends, and matches it."""
    from zett_agent.messages import AssistantMessage, UserMessage

    from zettcode.engine.storage.store import SessionStore

    store = SessionStore(tmp_path, tmp_path / "work")
    await store.append("s1", "req1", UserMessage(content="question"))
    await store.append("s1", "req1", AssistantMessage(content="answer", model="m"), usage=support.usage(10, 2))
    path = store.session_path("s1")

    native = _scan(path, None)
    assert native is not None and native.counted and len(native.rows) == 1

    calls: list[tuple[Path, int]] = []
    real = ledger_module.scan_ledger

    def counting(target: Path, offset: int):
        calls.append((target, offset))
        return real(target, offset)

    monkeypatch.setattr(ledger_module, "scan_ledger", counting)
    with_native = _scan(path, None)
    assert with_native is not None and len(calls) == 1

    monkeypatch.setattr(ledger_module, "scan_ledger", lambda target, offset: None)
    with_python = _scan(path, None)
    assert with_native is not None and with_python is not None
    assert with_native.rows == with_python.rows
    assert with_native.entries == with_python.entries
    assert with_native.offset == with_python.offset
    assert with_native.tail == with_python.tail
    assert with_native.head == with_python.head

    # An append continues from the previous reading in Python; the native scanner is not called.
    calls.clear()
    monkeypatch.setattr(ledger_module, "scan_ledger", counting)
    await store.append("s1", "req2", AssistantMessage(content="second", model="m"), usage=support.usage(3, 1))
    appended = _scan(path, with_native)
    assert appended is not None and len(appended.rows) == 2
    assert calls == [], "incremental appends stay on the Python path"

    # A file whose header names an agent is not counted and is never scanned.
    sub = SessionStore(tmp_path, tmp_path / "work")
    await sub.append("sub", "req", UserMessage(content="child question"), parent_session_id="s1", agent_name="coding")
    sub_path = sub.session_path("sub")
    calls.clear()
    uncounted = _scan(sub_path, None)
    assert uncounted is not None and uncounted.counted is False and calls == []
