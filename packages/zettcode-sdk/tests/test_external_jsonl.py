"""External history persists visible JSONL records independently of session metadata."""

from __future__ import annotations

import json

import pytest

from zettcode.harness import Prompt
from zettcode.sdk import external_history
from zettcode.sdk.external_history import ExternalHistory, HistoryEvent, HistoryPage


def _begin(history: ExternalHistory, text: str) -> int:
    return history.begin(Prompt(text), sender="User", via="user", group=None)


def test_page_offsets_are_exclusive_utf8_byte_offsets(tmp_path, monkeypatch):
    monkeypatch.setattr(external_history, "_CHUNK_SIZE", 11)
    history = ExternalHistory(tmp_path / "conversation.jsonl")
    history.initialize("session", "fake", "first")
    turn = _begin(history, "你好 🐈\nfirst")
    history.append(turn, "assistant", text="réponse\n" * 20)
    history.initialize("session", "fake", "second")
    assert _begin(history, "もう一つ") == 2
    history.append(2, "end", interrupted=True)
    visible = tuple(event for event in history.events() if event.turn > 0)
    raw = history.path.read_bytes()
    lines = raw.splitlines(keepends=True)
    assert [json.loads(line)["kind"] for line in lines] == ["open", "user", "assistant", "open", "user", "end"]

    latest = history.page(session_id="session", harness="fake", limit=2)
    assert latest == HistoryPage(visible[-2:], sum(map(len, lines[:4])))
    assert _begin(history, "later") == 3
    older = history.page(session_id="session", harness="fake", before=latest.older, limit=1)
    assert older == HistoryPage(visible[1:2], sum(map(len, lines[:2])))
    oldest = history.page(session_id="session", harness="fake", before=older.older, limit=1)
    assert oldest == HistoryPage(visible[:1], None)
    with pytest.raises(ValueError, match="another session or harness"):
        history.page(session_id="session", harness="other")
    with pytest.raises(ValueError, match="another session or harness"):
        history.page(session_id="other", harness="fake")


def test_page_does_not_read_the_older_prefix(tmp_path, monkeypatch):
    monkeypatch.setattr(external_history, "_CHUNK_SIZE", 64)
    history = ExternalHistory(tmp_path / "conversation.jsonl")
    history.initialize("session", "fake", None)
    turn = _begin(history, "old" * 100_000)
    prefix_end = history.path.stat().st_size
    for marker in range(10):
        history.append(turn, "assistant", text=str(marker))

    original = external_history._tail_chunks

    def chunks(journal, end):
        for offset, data in original(journal, end):
            assert offset >= prefix_end
            yield offset, data

    monkeypatch.setattr(external_history, "_tail_chunks", chunks)
    page = history.page(session_id="session", harness="fake", limit=2)
    assert [event.payload["text"] for event in page.events] == ["8", "9"]
    assert page.older is not None
    page = history.page(session_id="session", harness="fake", before=page.older, limit=2)
    assert [event.payload["text"] for event in page.events] == ["6", "7"]
    assert page.older is not None


def test_readers_ignore_torn_tail_and_next_append_repairs_it(tmp_path, monkeypatch):
    monkeypatch.setattr(external_history, "_CHUNK_SIZE", 19)
    history = ExternalHistory(tmp_path / "conversation.jsonl")
    history.initialize("session", "fake", None)
    turn = _begin(history, "complete")
    complete = history.path.read_bytes()
    visible = tuple(event for event in history.events() if event.turn > 0)
    # Even parseable JSON is uncommitted until the record's newline is present.
    torn = json.dumps({"turn": turn, "kind": "assistant", "payload": {"text": "réponse" * 30}}, ensure_ascii=False)
    with history.path.open("ab") as journal:
        journal.write(torn.encode("utf-8"))

    events = history.events()
    assert next(events) == HistoryEvent(0, "open", {"model": None})
    original = external_history._tail_chunks

    def append_after_snapshot(journal, end):
        with history.path.open("ab") as writer:
            writer.write(b"\n")
        yield from original(journal, end)

    with monkeypatch.context() as patch:
        patch.setattr(external_history, "_tail_chunks", append_after_snapshot)
        assert history.page(session_id="session", harness="fake") == HistoryPage(visible, None)
    assert tuple(events) == visible
    assert len(list(history.events())) == 3  # A later snapshot sees the now complete record.

    # Simulate an interrupted write ending inside a UTF-8 code point and spanning chunks.
    with history.path.open("r+b") as journal:
        journal.truncate(len(complete))
        journal.seek(0, 2)
        journal.write(torn[:-3].encode("utf-8") + b"\xf0\x9f")
    assert history.page(session_id="session", harness="fake") == HistoryPage(visible, None)
    assert _begin(history, "after repair") == 2
    assert history.path.read_bytes().startswith(complete)
    assert [event.kind for event in history.events()] == ["open", "user", "user"]


def test_metadata_persists_handle_and_model_without_entering_pages(tmp_path):
    history = ExternalHistory(tmp_path / "conversation.jsonl")
    history.initialize("session", "fake", "first")
    assert not history.has_turns()
    assert history.foreground_binding() is None
    raw = history.path.read_bytes()
    handle = "vendor:session/秘密?opaque=1"
    history.set_resume_handle(handle)
    assert history.path.read_bytes() == raw

    reopened = ExternalHistory(history.path)
    assert reopened.resume_handle() == handle
    reopened.initialize("session", "fake", "second")
    assert reopened.resume_handle() == handle
    assert list(reopened.events()) == [HistoryEvent(0, "open", {"model": model}) for model in ("first", "second")]
    assert reopened.page(session_id="session", harness="fake") == HistoryPage((), None)
    metadata = json.loads(history.path.with_name("conversation.jsonl.meta.json").read_text(encoding="utf-8"))
    assert metadata["model"] == "second"
    assert handle.encode("utf-8") not in history.path.read_bytes()
    reopened.set_resume_handle(None)
    assert ExternalHistory(history.path).resume_handle() is None


def test_daemon_configuration_survives_reinitialize_and_handle_updates(tmp_path):
    history = ExternalHistory(tmp_path / "conversation.jsonl")
    history.initialize("session", "fake", "first")
    path = history.path.with_name("conversation.jsonl.meta.json")
    legacy = json.loads(path.read_text(encoding="utf-8"))
    del legacy["daemon_messaging"], legacy["parent_session_id"], legacy["effort"]
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert not history.has_daemon_messaging() and history.effort() is None
    assert history.summary("session").parent_session_id is None

    history.initialize(
        "session",
        "fake",
        "second",
        handle="first-handle",
        effort="high",
        daemon_messaging=True,
        parent_session_id="parent",
    )
    reopened = ExternalHistory(history.path)
    saved = reopened.daemon_resume("session", "fake", require_existing=True)
    assert (saved.handle, saved.effort, saved.daemon_messaging, saved.parent_session_id) == (
        "first-handle",
        "high",
        True,
        "parent",
    )
    reopened.initialize("session", "fake", "second")
    reopened.set_resume_handle("second-handle")
    assert reopened.has_daemon_messaging() and reopened.effort() == "high"
    assert reopened.resume_handle() == "second-handle"
    assert reopened.summary("session").parent_session_id == "parent"
    assert reopened.summary("session").handle is None

    reopened.set_effort("low")
    reopened.set_resume_handle(None, daemon_messaging=False)
    assert not reopened.has_daemon_messaging() and reopened.effort() == "low"
    assert reopened.summary("session").parent_session_id == "parent"


def test_missing_journal_with_existing_metadata_is_not_recreated(tmp_path):
    history = ExternalHistory(tmp_path / "conversation.jsonl")
    history.initialize("session", "fake", "first")
    history.path.unlink()
    with pytest.raises(ValueError, match="journal is missing; refusing to recreate it"):
        history.initialize("session", "fake", "second")
    assert not history.path.exists()


def test_an_entirely_torn_journal_is_repaired_at_offset_zero(tmp_path):
    history = ExternalHistory(tmp_path / "conversation.jsonl")
    history.initialize("session", "fake", None)
    history.path.write_bytes(b'{"turn":0,')
    assert not history.has_turns()
    assert _begin(history, "first") == 1
    assert [event.kind for event in history.events()] == ["user"]


def test_foreground_metadata_cannot_be_reinitialized(tmp_path):
    history = ExternalHistory(tmp_path / "foreground.jsonl")
    history.initialize("session", "fake", "model", foreground=True)
    history.set_resume_handle("saved")
    reopened = ExternalHistory(history.path)
    assert reopened.foreground_binding() == ("session", "fake", "model", False, "default")
    assert reopened.resume_handle() == "saved"
    with pytest.raises(ValueError, match="cannot be reinitialized"):
        reopened.initialize("session", "fake", "other")
    with pytest.raises(ValueError, match="cannot be reinitialized"):
        reopened.initialize("session", "fake", "model", foreground=True)
    with pytest.raises(ValueError, match="another session or harness"):
        reopened.initialize("other", "fake", "model")
    assert list(reopened.events()) == [HistoryEvent(0, "open", {"model": "model"})]
