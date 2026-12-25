"""Fallback and wrapper-shape tests for the optional session core (run with or without the extension)."""

from __future__ import annotations

from pathlib import Path

import session_core_support as support
from zett_agent.messages import AssistantMessage, UserMessage

from zettcode.engine.storage import ledger as ledger_module
from zettcode.engine.storage import session_core
from zettcode.engine.storage.store import SessionStore

_WINDOW_USAGE = {
    "input_tokens": 1,
    "output_tokens": 2,
    "cache_read_tokens": 0,
    "cache_write_tokens": 0,
    "cache_reported": True,
    "reasoning_tokens": 0,
    "seconds": 0.5,
    "requests": 1,
    "context_tokens": 1,
}


def large_sparse_file(tmp_path: Path) -> Path:
    """Return a sparse file whose size passes the wrapper's Rust threshold."""
    path = tmp_path / "large.jsonl"
    with path.open("wb") as handle:
        handle.truncate(session_core.MIN_RUST_BYTES + 1)
    return path


def test_available_flag_is_boolean():
    assert isinstance(session_core.RUST_SESSION_CORE_AVAILABLE, bool)


def test_disabled_extension_returns_none_and_creates_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", False)
    missing = tmp_path / "missing" / "data.jsonl"
    assert session_core.load_session_window(missing, max_entries=1, window_slack=0) is None
    assert session_core.load_session_context(missing) is None
    assert session_core.scan_ledger(missing, 0) is None
    assert not missing.parent.exists()
    assert list(tmp_path.iterdir()) == []


def test_small_file_stays_on_the_python_path(tmp_path):
    path = support.write_session(
        support.session_file(tmp_path),
        [support.header(), support.message("m1", None, [UserMessage(content="tiny")])],
    )
    assert path.stat().st_size < session_core.MIN_RUST_BYTES
    assert session_core.load_session_window(path, max_entries=1, window_slack=0) is None


def test_missing_paths_return_none_without_creating_anything(tmp_path):
    missing = tmp_path / "missing" / "data.jsonl"
    assert session_core.load_session_window(missing, max_entries=1, window_slack=0) is None
    assert session_core.load_session_context(missing) is None
    assert session_core.scan_ledger(missing, 0) is None
    assert not missing.parent.exists()
    assert list(tmp_path.iterdir()) == []


def test_wrapper_validates_native_shapes(tmp_path, monkeypatch):
    large = large_sparse_file(tmp_path)
    calls: list[tuple[object, ...]] = []

    class FakeExtension:
        def __init__(self) -> None:
            self.window_result: object = {"window": b"raw\nline", "usage": dict(_WINDOW_USAGE)}
            self.context_result: object = {"context": b"ctx", "context_tokens": 7}
            self.scan_result: object = {
                "rows": [["r", "2026-01-01T00:00:00Z", 1, "m", 1, 2, 0, 0, True, 0, 3, 0, 0]],
                "entries": 2,
                "offset": 10,
            }

        def load_session_window(self, path: str, max_entries: int, window_slack: int) -> object:
            calls.append(("window", path, max_entries, window_slack))
            if isinstance(self.window_result, Exception):
                raise self.window_result
            return self.window_result

        def load_session_context(self, path: str) -> object:
            calls.append(("context", path))
            if isinstance(self.context_result, Exception):
                raise self.context_result
            return self.context_result

        def scan_ledger(self, path: str, start_offset: int) -> object:
            calls.append(("scan", path, start_offset))
            if isinstance(self.scan_result, Exception):
                raise self.scan_result
            return self.scan_result

    fake = FakeExtension()
    monkeypatch.setattr(session_core, "_EXTENSION", fake)
    monkeypatch.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", True)

    result = session_core.load_session_window(large, max_entries=12, window_slack=64)
    assert result == (b"raw\nline", _WINDOW_USAGE)
    assert calls[-1] == ("window", str(large), 12, 64)
    assert result is not None and result[1] is not fake.window_result["usage"]  # type: ignore[index]
    assert session_core.load_session_context(large) == (b"ctx", 7)
    rows, entries, offset = session_core.scan_ledger(large, 5)
    assert rows == fake.scan_result["rows"]  # type: ignore[index]
    assert entries == 2 and offset == 10
    assert calls[-1] == ("scan", str(large), 5)

    bad_windows: list[object] = [
        None,
        [],
        {"window": "text", "usage": dict(_WINDOW_USAGE)},
        {"window": b"x"},
        {"window": b"x", "usage": {**_WINDOW_USAGE, "input_tokens": True}},
        {"window": b"x", "usage": {**_WINDOW_USAGE, "input_tokens": -1}},
        {"window": b"x", "usage": {key: value for key, value in _WINDOW_USAGE.items() if key != "requests"}},
        {"window": b"x", "usage": {**_WINDOW_USAGE, "cache_reported": 1}},
        {"window": b"x", "usage": {**_WINDOW_USAGE, "seconds": -1}},
        RuntimeError("boom"),
    ]
    for bad in bad_windows:
        fake.window_result = bad
        assert session_core.load_session_window(large, max_entries=1, window_slack=0) is None

    for bad in (
        None,
        {"context": "text", "context_tokens": 1},
        {"context": b"x", "context_tokens": True},
        {"context": b"x", "context_tokens": -1},
        {"context": b"x"},
        KeyError("boom"),
    ):
        fake.context_result = bad
        assert session_core.load_session_context(large) is None

    valid_row = ["r", "2026-01-01T00:00:00Z", 1, "m", 1, 2, 0, 0, True, 0, 3, 0, 0]
    for bad in (
        None,
        {"rows": [], "entries": 0},
        {"rows": "no", "entries": 0, "offset": 0},
        {"rows": [valid_row[:-1]], "entries": 0, "offset": 0},
        {"rows": [[*valid_row[:2], True, *valid_row[3:]]], "entries": 0, "offset": 0},
        {"rows": [[*valid_row[:8], 1, *valid_row[9:]]], "entries": 0, "offset": 0},
        {"rows": [[*valid_row[:4], True, *valid_row[5:]]], "entries": 0, "offset": 0},
        {"rows": [valid_row], "entries": -1, "offset": 0},
        {"rows": [valid_row], "entries": 0, "offset": True},
        {"rows": ["row"], "entries": 0, "offset": 0},
        ValueError("boom"),
    ):
        fake.scan_result = bad
        assert session_core.scan_ledger(large, 0) is None

    assert session_core.scan_ledger(large, -1) is None


def test_large_file_call_raises_falls_back(tmp_path, monkeypatch):
    large = large_sparse_file(tmp_path)

    class Broken:
        def load_session_window(self, path: str, max_entries: int, window_slack: int) -> object:
            raise OSError("unreadable")

        def load_session_context(self, path: str) -> object:
            raise OSError("unreadable")

        def scan_ledger(self, path: str, start_offset: int) -> object:
            raise OSError("unreadable")

    monkeypatch.setattr(session_core, "_EXTENSION", Broken())
    monkeypatch.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", True)
    assert session_core.load_session_window(large, max_entries=1, window_slack=0) is None
    assert session_core.load_session_context(large) is None
    assert session_core.scan_ledger(large, 0) is None


async def test_forced_fallback_ledger_scan_still_matches(tmp_path, monkeypatch):
    store = SessionStore(tmp_path, tmp_path / "work")
    await store.append("s1", "req1", UserMessage(content="question"))
    await store.append("s1", "req1", AssistantMessage(content="answer", model="m"), usage=support.usage(10, 2))
    path = store.session_path("s1")

    monkeypatch.setattr(session_core, "RUST_SESSION_CORE_AVAILABLE", False)
    forced = ledger_module._scan(path, None)
    monkeypatch.setattr(ledger_module, "scan_ledger", lambda target, offset: None)
    python_only = ledger_module._scan(path, None)

    assert forced is not None and python_only is not None
    assert forced.rows == python_only.rows
    assert forced.entries == python_only.entries
    assert forced.offset == python_only.offset
    assert forced.head == python_only.head and forced.tail == python_only.tail
