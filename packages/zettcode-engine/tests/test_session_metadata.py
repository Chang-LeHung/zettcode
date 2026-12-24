"""Session metadata: one small file per session, constant in size, and old sessions carried over."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from zett_agent.messages import AssistantMessage, UserMessage
from zett_agent.model import ModelUsage

from zettcode.engine.storage import SessionStore
from zettcode.engine.storage import metadata as metadata_module
from zettcode.engine.storage import store as store_module
from zettcode.engine.storage.metadata import (
    SESSION_METADATA_FILE,
    SessionActivity,
    SessionMetadata,
    SessionStarted,
    SessionTitle,
    read_session_metadata,
    write_session_metadata,
)
from zettcode.wire import SessionCache

LONG_AGO = datetime(2020, 1, 1, tzinfo=timezone.utc)
RECENTLY = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
#: Later than any session these tests create, so that a conversation file given this time is the
#: newest thing the store knows about it. (A session cannot have been active before it began.)
FUTURE = datetime(2040, 1, 1, tzinfo=timezone.utc)


def _store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path, workspace="/work/project")


def _file(store: SessionStore, session_id: str) -> Path:
    return store.session_dir(session_id) / SESSION_METADATA_FILE


def _log_line(path: Path, record) -> None:
    """Write one line of the OLD workspace log, as versions before this one did."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record.model_dump(mode="json"), sort_keys=True) + "\n")


async def _old_session(
    store: SessionStore,
    session_id: str,
    *,
    title: str | None = None,
    started: datetime = LONG_AGO,
    active: datetime = RECENTLY,
    messages: int = 2,
) -> None:
    """Make a session the way an older version left it: a conversation and a line in the log."""
    for index in range(messages):
        await store.append(session_id, f"r{index}", UserMessage(content=f"message {index}"))
    _file(store, session_id).unlink()
    log = store.legacy_metadata_path
    _log_line(log, SessionStarted(session_id=session_id, created_at=started))
    _log_line(log, SessionActivity(session_id=session_id, updated_at=active))
    if title is not None:
        _log_line(log, SessionTitle(session_id=session_id, title=title))


def _age(store: SessionStore, session_id: str, when: datetime) -> None:
    """Set the conversation file's modification time, which is when the session last changed."""
    stamp = when.timestamp()
    os.utime(store.session_path(session_id), (stamp, stamp))


# -- the file: written on creation and rename, and never on a message ------------------------------


async def test_a_new_session_gets_a_metadata_file_in_its_own_folder(tmp_path: Path):
    store = _store(tmp_path)

    await store.append("s1", "req", UserMessage(content="hello"))

    metadata = read_session_metadata(_file(store, "s1"), "s1")
    assert metadata is not None and metadata.title is None
    assert metadata.created_at == metadata.updated_at
    assert _file(store, "s1").parent == store.session_dir("s1")


async def test_indexed_parent_survives_a_fork_and_metadata_repair(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    await store.append("parent", "req", UserMessage(content="hello"))
    await store.append("child", "req", UserMessage(content="hello"), parent_session_id="parent")
    fork = store.fork("child")
    await store.set_title(fork, "Fork title")
    store.index_daemon_parent(fork, "live-broker-parent")
    assert store.read(fork).parent_session_id == "child"
    assert read_session_metadata(_file(store, "child"), "child").parent_session_id == "parent"
    assert read_session_metadata(_file(store, fork), fork).parent_session_id == "child"

    _file(store, "child").unlink()
    _log_line(store.legacy_metadata_path, SessionStarted(session_id="child", created_at=LONG_AGO))
    _log_line(store.legacy_metadata_path, SessionTitle(session_id="child", title="Legacy title"))
    with monkeypatch.context() as patch:

        def no_header(*args):
            pytest.fail("tree listing must not open a transcript")

        patch.setattr(SessionStore, "_header", no_header)
        rows = {
            sid: (workspace, title, index)
            for workspace, sid, title, index in metadata_module.indexed_sessions(tmp_path)
        }
        assert rows["child"] == (str(store.workspace), "Legacy title", None)
        workspace, title, index = rows[fork]
        assert (workspace, title) == (str(store.workspace), "Fork title")
        assert index is not None and (index.parent_session_id, index.daemon_parent_session_id) == (
            "child",
            "live-broker-parent",
        )
        assert not _file(store, "child").exists()
    await store.list_sessions()
    assert read_session_metadata(_file(store, "child"), "child").parent_session_id == "parent"


@pytest.mark.parametrize("field", ["context_tokens", "context_window"])
@pytest.mark.parametrize("bad", [True, "16000", 16000.0, 0, -1, 10**400, {"tokens": 16000}])
def test_malformed_context_leaves_the_rest_of_session_metadata_intact(tmp_path, field, bad):
    original = SessionMetadata(
        session_id="s1",
        created_at=LONG_AGO,
        updated_at=RECENTLY,
        title="Review parser",
        model="model-a",
        permission="safe",
        effort="high",
        self_compact=True,
        context_tokens=16_000,
        context_window=128_000,
    )
    path = tmp_path / SESSION_METADATA_FILE
    path.write_text(json.dumps({**original.model_dump(mode="json"), field: bad}), encoding="utf-8")

    assert read_session_metadata(path, "s1") == original.model_copy(update={field: None})


async def test_session_cache_does_not_backfill_old_usage_or_replace_old_observations(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="old question"))
    await store.append(
        "s1",
        "req",
        AssistantMessage(content="old answer"),
        usage=ModelUsage(input_tokens=1000, cache_read_tokens=750),
    )
    assert store.set_model("s1", "m", answered=True, cache_hit_rate=0.75)
    path = _file(store, "s1")
    metadata = json.loads(path.read_text(encoding="utf-8"))
    del metadata["session_cache"]
    path.write_text(json.dumps(metadata), encoding="utf-8")

    assert store.session_cache("s1") is None
    store.record_session_cache("s1", ModelUsage(input_tokens=900, cache_reported=False))
    assert store.session_cache("s1") == SessionCache(observed_calls=1)
    assert store.session_cache("s1").rate is None
    store.record_session_cache("s1", ModelUsage(input_tokens=300, cache_read_tokens=100, cache_write_tokens=150))
    store.record_session_cache("s1", ModelUsage(input_tokens=500, cache_read_tokens=400, cache_write_tokens=400))
    [row] = await store.list_sessions()
    assert row.session_cache == SessionCache(100, 300, 1, 3, False)
    assert row.cache_hit_rate == 0.75
    assert store.rewind("s1", None)
    assert store.session_cache("s1") == row.session_cache


async def test_saved_context_is_bound_to_the_conversation_revision_it_was_measured_on(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="old question"))
    await store.append("s1", "req", AssistantMessage(content="old answer"))
    assert store.set_model("s1", "m", context_tokens=12_000, context_window=64_000, answered=True)
    folder = store.session_dir("s1")
    saved = metadata_module.read_saved_metadata(folder, "s1")
    assert saved is not None and saved[0].context_revision is not None and saved[1] is False

    # A rename rewrites the file and keeps the observation: it is of the branch that is still selected.
    await store.set_title("s1", "Renamed")
    assert metadata_module.read_saved_metadata(folder, "s1")[1] is False

    # The reader then goes back to an earlier branch. The old branch's reading may not come back with a rename.
    assert store.rewind("s1", None)
    assert metadata_module.read_saved_metadata(folder, "s1")[1] is True
    await store.set_title("s1", "Renamed again")
    assert metadata_module.read_saved_metadata(folder, "s1")[1] is True

    # A later measured turn stamps the conversation it measured again. The count and window are the same as the
    # first turn's, so only the revision itself can be what makes the file worth writing.
    await store.append("s1", "req", UserMessage(content="new question"))
    await store.append("s1", "req", AssistantMessage(content="new answer"))
    assert store.set_model("s1", "m", context_tokens=12_000, context_window=64_000, answered=True)
    stored, outdated = metadata_module.read_saved_metadata(folder, "s1")
    assert outdated is False and stored.context_tokens == 12_000


async def test_a_saved_context_without_a_revision_is_reported_stale_only_when_its_conversation_moved(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="question"))
    assert store.set_model("s1", "m", context_tokens=12_000, context_window=64_000, answered=True)
    path = _file(store, "s1")
    metadata = json.loads(path.read_text(encoding="utf-8"))
    del metadata["context_revision"]
    path.write_text(json.dumps(metadata), encoding="utf-8")

    # Written before the revision existed: the conversation has not moved since, so it is a historical observation.
    assert metadata_module.read_saved_metadata(store.session_dir("s1"), "s1")[1] is False
    _age(store, "s1", FUTURE)
    assert metadata_module.read_saved_metadata(store.session_dir("s1"), "s1")[1] is True


async def test_an_unindexable_model_still_replaces_the_cache_observation(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    assert store.set_model("s1", "good-model", answered=True, cache_hit_rate=0.75)
    assert store.set_model("s1", "long-model" * 100, answered=True, cache_hit_rate=None)
    assert store.session_model("s1") == "good-model"
    assert store.session_cache_hit_rate("s1") is None


async def test_rewind_cannot_leave_a_cache_observation_on_the_wrong_branch(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    head = await store.append("s1", "req", UserMessage(content="hello"))
    assert store.set_model("s1", "m", answered=True, cache_hit_rate=0.75)
    monkeypatch.setattr("zettcode.engine.storage.store.write_session_metadata", lambda *_, **__: False)
    with pytest.raises(OSError, match="cache observation"):
        store.rewind("s1", None)
    assert store.read("s1").head_id == head
    assert store.session_cache_hit_rate("s1") == 0.75


async def test_rewind_retries_cache_invalidation_after_a_post_replace_failure(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    head = await store.append("s1", "req", UserMessage(content="hello"))
    assert store.set_model("s1", "m", answered=True, cache_hit_rate=0.75)
    from zettcode.engine.storage import metadata

    synced = metadata._replace_and_sync
    attempts = []

    def fail_once(source: str, target: Path) -> None:
        attempts.append(target)
        if len(attempts) == 1:
            os.replace(source, target)
            raise OSError("sync barrier failed after rename")
        synced(source, target)

    monkeypatch.setattr(metadata, "_replace_and_sync", fail_once)
    with pytest.raises(OSError, match="cache observation"):
        store.rewind("s1", None)
    assert store.read("s1").head_id == head
    assert store.session_cache_hit_rate("s1") is None
    assert store.rewind("s1", None)
    assert attempts == [_file(store, "s1")] * 2


async def test_rewind_refuses_temporarily_unreadable_cache_metadata(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    head = await store.append("s1", "req", UserMessage(content="hello"))
    assert store.set_model("s1", "m", answered=True, cache_hit_rate=0.75)
    path = _file(store, "s1")
    read_bytes = Path.read_bytes

    def fail_metadata_read(file: Path) -> bytes:
        if file == path:
            raise PermissionError("metadata unreadable")
        return read_bytes(file)

    with monkeypatch.context() as blocked:
        blocked.setattr(Path, "read_bytes", fail_metadata_read)
        with pytest.raises(PermissionError, match="metadata unreadable"):
            store.rewind("s1", None)
    assert store.read("s1").head_id == head
    assert store.session_cache_hit_rate("s1") == 0.75


async def test_a_message_writes_nothing_to_the_metadata_file(tmp_path: Path):
    """The old log took a line per message; this file is the same bytes after two hundred."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="first"))
    before = _file(store, "s1").read_bytes()
    stamp = _file(store, "s1").stat().st_mtime_ns

    for index in range(200):
        await store.append("s1", f"r{index}", UserMessage(content=f"message {index}"))

    assert _file(store, "s1").read_bytes() == before
    assert _file(store, "s1").stat().st_mtime_ns == stamp, "not even rewritten with the same text"


async def test_the_metadata_stays_small_whatever_the_conversation_does(tmp_path: Path):
    """What grew without bound was the log: a line for every message ever sent."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="first"))
    await store.set_title("s1", "A reasonably long title for a session about the parser")
    store.record_session_cache("s1", ModelUsage(input_tokens=1000, cache_read_tokens=750))
    small = _file(store, "s1").stat().st_size

    for index in range(500):
        await store.append("s1", f"r{index}", UserMessage(content=f"message {index}"))

    assert _file(store, "s1").stat().st_size == small and small < 768
    assert not store.legacy_metadata_path.exists()


async def test_a_checkpoint_does_not_write_the_metadata_either(tmp_path: Path):
    from zett_agent.extensions.compaction import CompactedMessage

    store = _store(tmp_path)
    ids = [await store.append("s1", f"r{i}", UserMessage(content=f"message {i}")) for i in range(4)]
    before = _file(store, "s1").read_bytes()

    await store.checkpoint("s1", CompactedMessage(content="summary"), ids[1], 0)

    assert _file(store, "s1").read_bytes() == before


async def test_naming_a_session_rewrites_its_file_and_the_title_is_read_back(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    assert store.session_title("s1") is None

    await store.set_title("s1", "  Fix the parser  ")

    assert store.session_title("s1") == "Fix the parser"
    await store.set_title("s1", "Fix the lexer")
    assert store.session_title("s1") == "Fix the lexer", "the newest name replaces the older one"


async def test_a_title_does_not_move_the_age_the_list_shows(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    _age(store, "s1", FUTURE)
    before = (await store.list_sessions())[0].updated_at
    assert before == FUTURE

    await store.set_title("s1", "A name")

    assert (await store.list_sessions())[0].updated_at == before


async def test_a_session_named_before_its_first_message_is_created_by_the_name(tmp_path: Path):
    store = _store(tmp_path)

    await store.set_title("fresh", "Planned work")

    assert store.session_title("fresh") == "Planned work"
    assert [info.session_id for info in await store.list_sessions()] == ["fresh"]


async def test_each_session_has_a_file_of_its_own_and_they_do_not_share(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("a", "req", UserMessage(content="hello"))
    await store.append("b", "req", UserMessage(content="hello"))

    await store.set_title("a", "First")

    assert store.session_title("a") == "First" and store.session_title("b") is None
    assert _file(store, "a") != _file(store, "b")


# -- the age a list shows comes from the conversation file -----------------------------------------


async def test_the_age_is_when_the_conversation_file_last_changed(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("old", "req", UserMessage(content="hello"))
    await store.append("new", "req", UserMessage(content="hello"))
    _age(store, "old", FUTURE)
    _age(store, "new", FUTURE + timedelta(days=1))

    listed = await store.list_sessions()

    assert [(info.session_id, info.updated_at) for info in listed] == [
        ("new", FUTURE + timedelta(days=1)),
        ("old", FUTURE),
    ]


async def test_a_message_moves_the_session_to_the_top_of_the_list(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("a", "req", UserMessage(content="hello"))
    await store.append("b", "req", UserMessage(content="hello"))
    _age(store, "a", FUTURE)
    _age(store, "b", FUTURE + timedelta(days=1))
    assert [info.session_id for info in await store.list_sessions()] == ["b", "a"]

    # "again" is written now, which is before FUTURE: a real message is always newer than the
    # file it lands in, so the file is touched to the present and has to be moved back to show it.
    await store.append("a", "req", UserMessage(content="again"))
    stamp = store.session_path("a").stat().st_mtime
    _age(store, "b", datetime.fromtimestamp(stamp - 100, tz=timezone.utc))
    _age(store, "a", datetime.fromtimestamp(stamp, tz=timezone.utc))

    assert [info.session_id for info in await store.list_sessions()] == ["a", "b"]


async def test_the_list_pages_by_limit_and_offset(tmp_path: Path):
    store = _store(tmp_path)
    for index, name in enumerate("abc"):
        await store.append(name, "req", UserMessage(content="hello"))
        _age(store, name, FUTURE + timedelta(days=index))

    assert [i.session_id for i in await store.list_sessions(limit=2)] == ["c", "b"]
    assert [i.session_id for i in await store.list_sessions(limit=2, offset=1)] == ["b", "a"]
    with pytest.raises(ValueError):
        await store.list_sessions(limit=0)
    with pytest.raises(ValueError):
        await store.list_sessions(offset=-1)


async def test_a_listing_never_parses_a_conversation(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("indexed", "req", UserMessage(content="hi"))
    await store.set_title("indexed", "Fix the parser crash")
    store.session_path("indexed").write_text("torn", encoding="utf-8")

    listed = await store.list_sessions()

    assert [(info.session_id, info.title) for info in listed] == [("indexed", "Fix the parser crash")]


async def test_a_folder_deleted_by_hand_has_no_row(tmp_path: Path):
    import shutil

    store = _store(tmp_path)
    await store.append("gone", "req", UserMessage(content="hi"))
    await store.append("kept", "req", UserMessage(content="hi"))
    shutil.rmtree(store.session_dir("gone"))

    assert [info.session_id for info in await store.list_sessions()] == ["kept"]
    assert store.session_title("gone") is None


# -- writes replace the file whole -----------------------------------------------------------------


def test_a_write_that_fails_leaves_the_old_file_and_no_temporary_one_behind(tmp_path: Path, monkeypatch):
    path = tmp_path / "s1" / SESSION_METADATA_FILE
    first = SessionMetadata(session_id="s1", created_at=RECENTLY, updated_at=RECENTLY, title="old")
    assert write_session_metadata(path, first) is True

    def fail(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(metadata_module.os, "replace", fail)

    written = write_session_metadata(path, first.model_copy(update={"title": "new"}))

    assert written is False
    assert read_session_metadata(path, "s1") == first, "a reader still sees the old file whole"
    assert not list(path.parent.glob("*.tmp")), "and no temporary file is left"


def test_a_read_only_store_does_not_stop_a_conversation(tmp_path: Path):
    """Metadata is never worth failing a conversation for."""
    path = tmp_path / "no" / "such" / "dir" / SESSION_METADATA_FILE
    blocked = tmp_path / "no"
    blocked.write_text("a file where a folder would have to be")

    assert (
        write_session_metadata(path, SessionMetadata(session_id="s", created_at=RECENTLY, updated_at=RECENTLY)) is False
    )


async def test_title_and_cache_updates_do_not_clobber_each_other(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    path = _file(store, "s1")
    write = store_module.write_session_metadata
    usage = ModelUsage(input_tokens=1000, cache_read_tokens=750)

    def race_title(target, stale, **options):
        # The title writer already read its snapshot; a different writer takes the lock first.
        assert write(target, stale.model_copy(update={"session_cache": SessionCache(100, 200, 1, 1, True)}))
        return write(target, stale, **options)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "write_session_metadata", race_title)
        await store.set_title("s1", "Delayed title")
    assert store.session_cache("s1") == SessionCache(100, 200, 1, 1, True)

    def race_cache(target, stale, **options):
        assert write(target, stale.model_copy(update={"title": "Concurrent title"}))
        return write(target, stale, **options)

    with monkeypatch.context() as patch:
        patch.setattr(store_module, "write_session_metadata", race_cache)
        store.record_session_cache("s1", usage)
    found = read_session_metadata(path, "s1")
    assert found.title == "Concurrent title"
    assert found.session_cache == SessionCache(850, 1200, 2, 2, True)


async def test_a_failed_cache_write_surfaces_a_gap_and_the_next_write_preserves_it(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    usage = ModelUsage(input_tokens=400, cache_read_tokens=100)
    store.record_session_cache("s1", usage)

    def fail_sync(*_):
        raise OSError("cannot replace the file")

    with monkeypatch.context() as patch:
        patch.setattr(metadata_module, "_replace_and_sync", fail_sync)
        store.record_session_cache("s1", usage)
    partial = SessionCache(100, 400, 1, 1, False)
    assert store.session_cache("s1") == (await store.list_sessions())[0].session_cache == partial
    await store.close()
    reopened = _store(tmp_path)
    assert reopened.session_cache("s1") == partial
    reopened.record_session_cache("s1", usage)
    assert _store(tmp_path).session_cache("s1") == SessionCache(200, 800, 2, 2, False)


async def test_a_racing_metadata_repair_cannot_clobber_a_new_title(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    path = _file(store, "s1")
    original = read_session_metadata(path, "s1")
    path.unlink()
    real = store_module.write_session_metadata

    def race(path, metadata, *, repair=False):
        if repair:
            assert real(path, original.model_copy(update={"title": "Owner's edit"}))
        return real(path, metadata, repair=repair)

    monkeypatch.setattr(store_module, "write_session_metadata", race)
    assert (await store.list_sessions())[0].title == "Owner's edit"
    assert read_session_metadata(path, "s1").title == "Owner's edit"


# -- a file that is missing, damaged, or wrong is rebuilt, not trusted -----------------------------


@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.write_text('{"version": 1, "session_id": "s1", "created_at"', encoding="utf-8"),
        lambda path: path.write_text("not json at all", encoding="utf-8"),
        lambda path: path.write_text("", encoding="utf-8"),
        lambda path: path.write_text("[1, 2, 3]", encoding="utf-8"),
        lambda path: path.write_text('{"version": 99, "session_id": "s1"}', encoding="utf-8"),
        lambda path: path.write_bytes(b"\xff\xfe\x00 binary"),
    ],
    ids=["torn", "not-json", "empty", "wrong-shape", "unknown-version", "binary"],
)
async def test_a_damaged_metadata_file_is_rebuilt_and_the_session_stays_usable(tmp_path: Path, damage):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    damage(_file(store, "s1"))

    listed = await store.list_sessions()

    assert [info.session_id for info in listed] == ["s1"]
    assert read_session_metadata(_file(store, "s1"), "s1") is not None, "and it is whole again"


async def test_a_file_that_names_another_session_is_not_trusted(tmp_path: Path):
    """A folder copied under a new name still carries the old name's file."""
    import shutil

    store = _store(tmp_path)
    await store.append("original", "req", UserMessage(content="hello"))
    await store.set_title("original", "The original")
    shutil.copytree(store.session_dir("original"), store.session_dir("copy"))

    assert store.session_title("copy") is None, "the copy is not given the original's name"
    assert read_session_metadata(_file(store, "copy"), "copy") is not None
    assert store.session_title("original") == "The original"


async def test_a_session_with_a_conversation_and_no_metadata_anywhere_is_listed_from_its_header(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    header = store.read("s1").header
    assert header is not None
    _file(store, "s1").unlink()

    (info,) = await store.list_sessions()

    assert (info.session_id, info.title, info.created_at) == ("s1", None, header.created_at)


# -- old sessions: carried over once, then read from their own folder ------------------------------


async def test_an_old_session_is_carried_over_the_first_time_it_is_looked_at(tmp_path: Path):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Fix the parser")
    assert not _file(store, "legacy").exists()

    title = store.session_title("legacy")

    assert title == "Fix the parser"
    assert read_session_metadata(_file(store, "legacy"), "legacy") is not None, "saved into the session"


async def test_after_the_carry_over_the_old_log_is_not_needed_again(tmp_path: Path):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Fix the parser")
    store.session_title("legacy")
    store.legacy_metadata_path.unlink()
    fresh = _store(tmp_path)

    assert fresh.session_title("legacy") == "Fix the parser"
    assert [info.session_id for info in await fresh.list_sessions()] == ["legacy"]


async def test_after_the_carry_over_the_old_log_is_never_read_again(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Fix the parser")
    store.session_title("legacy")
    folded: list[Path] = []
    monkeypatch.setattr(store_module, "read_metadata", lambda path: folded.append(path) or [])

    fresh = _store(tmp_path)
    for _ in range(5):
        fresh.session_title("legacy")
    await fresh.list_sessions()

    assert folded == [], "a session with its own file never consults the old log"


async def test_listing_carries_over_every_old_session_and_folds_the_log_once(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    for index in range(5):
        await _old_session(store, f"old{index}", title=f"Session {index}", active=RECENTLY + timedelta(days=index))
    folded: list[Path] = []
    real = store_module.read_metadata
    monkeypatch.setattr(store_module, "read_metadata", lambda path: folded.append(path) or real(path))

    listed = await store.list_sessions()

    assert [info.session_id for info in listed] == [f"old{index}" for index in (4, 3, 2, 1, 0)]
    assert [info.title for info in listed] == [f"Session {index}" for index in (4, 3, 2, 1, 0)]
    assert len(folded) == 1, "five old sessions, one read of the log"
    assert all(_file(store, f"old{index}").is_file() for index in range(5)), "each saved into its own folder"


async def test_an_old_sessions_recorded_times_survive_the_carry_over(tmp_path: Path):
    """The conversation file may be newer than the log (a copy, a touch) or older (a restore);
    what the log recorded must not be lost, and the list's order must not change."""
    store = _store(tmp_path)
    await _old_session(store, "legacy", started=LONG_AGO, active=RECENTLY)
    _age(store, "legacy", LONG_AGO)

    (info,) = await store.list_sessions()

    assert info.created_at == LONG_AGO
    assert info.updated_at == RECENTLY, "the later of what the log said and what the file says"


async def test_naive_saved_timestamp_falls_back_to_conversation_mtime(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("naive", "r1", UserMessage(content="hi"))
    path = _file(store, "naive")
    metadata = read_session_metadata(path, "naive")
    assert metadata is not None
    assert write_session_metadata(path, metadata.model_copy(update={"updated_at": datetime(2023, 11, 1, 12, 0, 0)}))
    when = RECENTLY + timedelta(days=1)
    _age(store, "naive", when)

    info = next(item for item in await store.list_sessions() if item.session_id == "naive")

    assert info.updated_at == when


async def test_listing_mixes_naive_and_aware_rows_when_a_conversation_stat_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = _store(tmp_path)
    await store.append("healthy", "r1", UserMessage(content="healthy"))
    await store.append("naive", "r1", UserMessage(content="naive"))
    meta_path = _file(store, "naive")
    metadata = read_session_metadata(meta_path, "naive")
    assert metadata is not None
    naive = datetime(2023, 11, 1, 12, 0, 0)
    assert write_session_metadata(meta_path, metadata.model_copy(update={"updated_at": naive}))
    ids = list(store.session_ids())
    monkeypatch.setattr(store, "session_ids", lambda: iter(ids))
    naive_path = store.session_path("naive")
    original_stat = Path.stat

    def failing_stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == naive_path:
            raise FileNotFoundError(str(self))
        return original_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", failing_stat)

    listed = await store.list_sessions()
    by_id = {item.session_id: item for item in listed}

    assert set(by_id) == {"healthy", "naive"}
    assert by_id["naive"].updated_at == naive.replace(tzinfo=timezone.utc)
    assert all(item.updated_at.tzinfo is not None for item in listed)
    assert listed[0].session_id == "healthy"


async def test_an_old_session_that_was_never_named_stays_unnamed(tmp_path: Path):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title=None)

    assert store.session_title("legacy") is None
    assert [info.title for info in await store.list_sessions()] == [None]


async def test_the_old_log_is_never_written_to_or_changed(tmp_path: Path):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Old name")
    before = store.legacy_metadata_path.read_bytes()

    store.session_title("legacy")
    await store.list_sessions()
    await store.set_title("legacy", "New name")
    await store.append("legacy", "req", UserMessage(content="more"))
    await store.append("brand-new", "req", UserMessage(content="hello"))

    assert store.legacy_metadata_path.read_bytes() == before


async def test_renaming_an_old_session_keeps_the_times_the_log_recorded(tmp_path: Path):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Old name", started=LONG_AGO, active=RECENTLY)
    _age(store, "legacy", LONG_AGO)

    await store.set_title("legacy", "New name")

    metadata = read_session_metadata(_file(store, "legacy"), "legacy")
    assert metadata is not None and metadata.title == "New name"
    assert (metadata.created_at, metadata.updated_at) == (LONG_AGO, RECENTLY)


async def test_a_log_row_with_no_conversation_does_not_invent_a_session(tmp_path: Path):
    store = _store(tmp_path)
    _log_line(store.legacy_metadata_path, SessionStarted(session_id="ghost", created_at=RECENTLY))
    _log_line(store.legacy_metadata_path, SessionTitle(session_id="ghost", title="Nothing here"))

    assert store.session_title("ghost") is None
    assert await store.list_sessions() == []
    assert not _file(store, "ghost").exists(), "and nothing is written for it"


async def test_a_damaged_old_log_is_reported_only_to_the_sessions_that_need_it(tmp_path: Path):
    """A session with its own file never needs the log, so a bad log cannot touch it; one that
    does need it hears about the damage instead of silently losing its title."""
    store = _store(tmp_path)
    await store.append("modern", "req", UserMessage(content="hello"))
    await store.set_title("modern", "Has its own file")
    await _old_session(store, "legacy", title="Needs the log")
    log = store.legacy_metadata_path
    log.write_text("this line is damaged\n" + log.read_text(encoding="utf-8"), encoding="utf-8")

    assert store.session_title("modern") == "Has its own file"
    with pytest.raises(ValueError, match="Corrupt metadata file"):
        store.session_title("legacy")


async def test_a_torn_last_line_of_the_old_log_is_still_ignored(tmp_path: Path):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Intact")
    with store.legacy_metadata_path.open("a", encoding="utf-8") as handle:
        handle.write('{"kind": "title", "session_id": "legacy"')

    assert store.session_title("legacy") == "Intact"


async def test_the_carry_over_survives_a_store_that_cannot_be_written(tmp_path: Path, monkeypatch):
    """Not saved is not lost: the row is still answered, and the next look tries again."""
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Fix the parser")

    def fail(source, target):
        raise OSError("read-only")

    monkeypatch.setattr(metadata_module.os, "replace", fail)

    assert store.session_title("legacy") == "Fix the parser"
    assert (await store.list_sessions())[0].title == "Fix the parser"
    assert not _file(store, "legacy").exists()


# -- forking, and the other things that read a title -----------------------------------------------


async def test_a_fork_of_an_old_session_carries_its_title_over_from_the_log(tmp_path: Path):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Parser work")

    forked = store.fork("legacy")

    assert store.session_title(forked) == "Parser work (fork)"
    assert read_session_metadata(_file(store, forked), forked) is not None
    assert not store.legacy_metadata_path.read_text(encoding="utf-8").count(forked)


async def test_a_fork_writes_its_metadata_once_with_its_title(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    await store.set_title("s1", "Parser work")
    writes: list[str | None] = []
    real = store_module.write_session_metadata

    def spy(path, metadata):
        writes.append(metadata.title)
        return real(path, metadata)

    monkeypatch.setattr(store_module, "write_session_metadata", spy)

    store.fork("s1")

    assert writes == ["Parser work (fork)"]


async def test_looking_up_a_title_does_not_read_the_old_log_for_a_session_with_its_own_file(tmp_path: Path):
    """The cost this replaces: every `session_title` re-read and folded the whole log."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    await store.set_title("s1", "Named")
    store.legacy_metadata_path.write_text("garbage that would raise if it were read\n" * 3, encoding="utf-8")

    for _ in range(20):
        assert store.session_title("s1") == "Named"


async def test_a_session_that_has_no_conversation_yet_has_no_title_and_costs_no_log_read(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    folded: list[Path] = []
    monkeypatch.setattr(store_module, "read_metadata", lambda path: folded.append(path) or [])

    assert store.session_title("not-started-yet") is None
    assert folded == [], "the shell asks this for a fresh session on every frame"


async def test_a_complete_file_in_a_layout_this_version_does_not_know_is_rebuilt_not_half_read(tmp_path: Path):
    """Every field present and valid; only the version differs. A newer layout is not guessed at."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    await store.set_title("s1", "Named by this version")
    record = json.loads(_file(store, "s1").read_text(encoding="utf-8"))
    record["version"] = 99
    record["title"] = "Written by a future version"
    _file(store, "s1").write_text(json.dumps(record), encoding="utf-8")

    assert read_session_metadata(_file(store, "s1"), "s1") is None
    assert store.session_title("s1") is None, "rebuilt from what this store knows, not read as v1"
    assert read_session_metadata(_file(store, "s1"), "s1") is not None


async def test_read_only_listing_caps_legacy_header_and_metadata_reads(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import store as storage

    monkeypatch.setattr(storage, "_LISTING_HEADER_PROBES", 1)
    monkeypatch.setattr(storage, "_LISTING_METADATA_BYTES", 16)
    store = _store(tmp_path)
    await _old_session(store, "old-a", title="old title a", messages=1)
    await _old_session(store, "old-b", title="old title b", messages=1)
    await store.append("indexed", "req", UserMessage(content="hello"))
    _age(store, "old-a", LONG_AGO)
    _age(store, "old-b", RECENTLY)

    first = await store.list_sessions(repair=False)
    assert first.legacy_limited
    assert {row.session_id for row in first} == {"indexed", "old-b"}
    assert all(row.title is None for row in first), "the oversized legacy index was not read"
    second = await store.list_sessions(repair=False)
    assert {row.session_id for row in second} == {"indexed", "old-a", "old-b"}, "cache hits cost no header probes"
    assert not any(_file(store, sid).exists() for sid in ("old-a", "old-b"))
    assert {row.title for row in await store.list_sessions()} == {None, "old title a", "old title b"}


async def test_a_read_only_listing_opens_only_the_rows_that_can_reach_the_page(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    for index in range(40):
        session_id = f"s{index:02d}"
        await store.append(session_id, "r", UserMessage(content="hello"))
        _age(store, session_id, FUTURE + timedelta(days=index // 2))
    # A copy whose conversation is older than its saved metadata: the row time is the saved one, and the metadata
    # file's own mtime (which is when the saved time was written) is its upper bound.
    await store.append("saved-newer", "r", UserMessage(content="hello"))
    metadata_path = _file(store, "saved-newer")
    saved = read_session_metadata(metadata_path, "saved-newer")
    assert saved is not None
    saved_when = FUTURE + timedelta(days=200)
    assert write_session_metadata(metadata_path, saved.model_copy(update={"updated_at": saved_when}))
    stamp = saved_when.timestamp() + 100
    os.utime(metadata_path, (stamp, stamp))
    _age(store, "saved-newer", LONG_AGO)

    original_read = store._readonly_metadata
    opened: list[str] = []

    def spy(session_id: str, budget) -> object:
        opened.append(session_id)
        return original_read(session_id, budget)

    monkeypatch.setattr(store, "_readonly_metadata", spy)
    limited = await store.list_sessions(limit=5, repair=False)
    reads = list(opened)

    budget = store_module._ListingBudget(store_module._LISTING_HEADER_PROBES)
    rows = []
    for session_id in store.session_ids():
        metadata = original_read(session_id, budget)
        if metadata is not None:
            rows.append(metadata_module.info_of(metadata, store.session_path(session_id)))
    rows.sort(key=lambda info: (info.updated_at, info.session_id), reverse=True)

    assert [(row.session_id, row.updated_at) for row in limited] == [
        (row.session_id, row.updated_at) for row in rows[:5]
    ], "the bounded read selects and orders the same rows as reading every metadata file"
    assert [row.session_id for row in limited][:3] == ["saved-newer", "s39", "s38"], "saved time wins, ties by id"
    assert len(reads) <= 6, "only the rows that could reach the page are opened"
    assert len(reads) < len(list(store.session_ids())) // 2

    opened.clear()
    paged = await store.list_sessions(limit=5, offset=3, repair=False)
    assert [row.session_id for row in paged] == [row.session_id for row in rows[3:8]]
    assert len(opened) <= 10


async def test_a_read_only_listing_orders_a_short_page_by_activity_not_by_file_stamp(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("a", "r", UserMessage(content="hello"))
    await store.append("b", "r", UserMessage(content="hello"))
    _age(store, "a", LONG_AGO)
    _age(store, "b", LONG_AGO)
    for session_id, when in (("a", RECENTLY), ("b", RECENTLY + timedelta(days=1))):
        path = _file(store, session_id)
        metadata = read_session_metadata(path, session_id)
        assert metadata is not None
        assert write_session_metadata(path, metadata.model_copy(update={"updated_at": when}))
    # a's metadata file is newer (its file stamp sorts first), while b is the more recently active row.
    for session_id, stamp in (("a", RECENTLY + timedelta(days=3)), ("b", RECENTLY + timedelta(days=2))):
        seconds = stamp.timestamp()
        os.utime(_file(store, session_id), (seconds, seconds))

    listed = await store.list_sessions(limit=10, repair=False)
    assert [info.session_id for info in listed] == ["b", "a"]
    offset = await store.list_sessions(limit=10, offset=1, repair=False)
    assert [info.session_id for info in offset] == ["a"]


async def test_the_listing_runs_off_the_event_loop(tmp_path: Path, monkeypatch):
    """It reads a file per session — a fifth of a second for five thousand — and is awaited from the
    interface, so it must not hold the loop while it does."""
    import threading

    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    seen: list[int] = []
    real = store._metadata

    def read_metadata(session_id, **kwargs):
        seen.append(threading.get_ident())
        return real(session_id, **kwargs)

    monkeypatch.setattr(store, "_metadata", read_metadata)

    await store.list_sessions()

    assert seen and all(ident != threading.get_ident() for ident in seen)


# -- the model a session last used ------------------------------------------------------------------


async def test_the_model_a_session_used_is_recorded_and_read_back(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    assert store.session_model("s1") is None, "nothing is recorded until a turn says what it used"

    assert store.set_model("s1", "gpt-5-mini") is True

    assert store.session_model("s1") == "gpt-5-mini"
    assert read_session_metadata(_file(store, "s1"), "s1").model == "gpt-5-mini"  # type: ignore[union-attr]


async def test_recording_the_same_model_again_writes_nothing(tmp_path: Path):
    """It is asked about once per turn and changes once in a long while: the write is the exception."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    store.set_model("s1", "gpt-5-mini")
    stamp = _file(store, "s1").stat().st_mtime_ns
    before = _file(store, "s1").read_bytes()

    results = [store.set_model("s1", "gpt-5-mini") for _ in range(50)]

    assert results == [False] * 50
    assert _file(store, "s1").stat().st_mtime_ns == stamp and _file(store, "s1").read_bytes() == before


async def test_a_different_model_replaces_the_recorded_one(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    store.set_model("s1", "gpt-5-mini")

    assert store.set_model("s1", "GPT-4o") is True

    assert store.session_model("s1") == "GPT-4o"


async def test_nothing_is_written_for_a_session_with_no_conversation(tmp_path: Path):
    """There is no folder to put the file in; the first turn records it when it ends."""
    store = _store(tmp_path)

    assert store.set_model("not-started", "gpt-5-mini") is False

    assert store.session_model("not-started") is None
    assert not store.session_dir("not-started").exists()


@pytest.mark.parametrize("name", ["", "   ", "x" * 201], ids=["empty", "blank", "too-long"])
async def test_a_name_that_is_not_a_model_is_not_recorded(tmp_path: Path, name):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))

    assert store.set_model("s1", name) is False
    assert store.session_model("s1") is None


async def test_a_name_is_trimmed_before_it_is_recorded(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))

    store.set_model("s1", "  gpt-5-mini \n")

    assert store.session_model("s1") == "gpt-5-mini"


async def test_naming_a_session_keeps_its_model_and_choosing_a_model_keeps_its_name(tmp_path: Path):
    """Each write replaces the file whole, so each must carry the other's field across."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    store.set_model("s1", "gpt-5-mini")

    await store.set_title("s1", "Fix the parser")
    assert store.session_model("s1") == "gpt-5-mini" and store.session_title("s1") == "Fix the parser"

    store.set_model("s1", "GPT-4o")
    assert store.session_model("s1") == "GPT-4o" and store.session_title("s1") == "Fix the parser"


async def test_a_message_and_a_checkpoint_still_write_nothing_once_a_model_is_recorded(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    store.set_model("s1", "gpt-5-mini")
    before = _file(store, "s1").read_bytes()
    stamp = _file(store, "s1").stat().st_mtime_ns

    for index in range(100):
        await store.append("s1", f"r{index}", UserMessage(content=f"message {index}"))

    assert _file(store, "s1").read_bytes() == before and _file(store, "s1").stat().st_mtime_ns == stamp


async def test_a_file_written_before_models_were_recorded_reads_as_having_none(tmp_path: Path):
    """The field is additive: an old file simply lacks it, and the layout version is unchanged."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    record = json.loads(_file(store, "s1").read_text(encoding="utf-8"))
    record.pop("model", None)
    _file(store, "s1").write_text(json.dumps(record), encoding="utf-8")

    assert read_session_metadata(_file(store, "s1"), "s1") is not None, "still a valid v1 file"
    assert store.session_model("s1") is None
    assert store.set_model("s1", "gpt-5-mini") is True and store.session_model("s1") == "gpt-5-mini"


async def test_a_file_with_a_field_this_version_does_not_know_is_still_read(tmp_path: Path):
    """What lets a later version add to the file without making an earlier one rebuild it."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    await store.set_title("s1", "Kept")
    record = json.loads(_file(store, "s1").read_text(encoding="utf-8"))
    record["something_added_later"] = {"a": 1}
    _file(store, "s1").write_text(json.dumps(record), encoding="utf-8")

    assert store.session_title("s1") == "Kept"


async def test_a_session_from_an_older_version_has_no_model_and_can_be_given_one(tmp_path: Path):
    store = _store(tmp_path)
    await _old_session(store, "legacy", title="Old session")

    assert store.session_model("legacy") is None
    assert store.set_model("legacy", "gpt-5-mini") is True

    assert store.session_model("legacy") == "gpt-5-mini" and store.session_title("legacy") == "Old session"
    assert (store.session_dir("legacy") / "metadata.json").is_file()


async def test_a_fork_starts_on_the_model_the_session_it_came_from_was_using(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    store.set_model("s1", "GPT-4o")

    forked = store.fork("s1")

    assert store.session_model(forked) == "GPT-4o"
    assert store.session_model("s1") == "GPT-4o", "and the original is untouched"


async def test_a_fork_of_a_session_with_no_recorded_model_has_none_either(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))

    assert store.session_model(store.fork("s1")) is None


async def test_each_session_remembers_its_own_model(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("a", "req", UserMessage(content="hello"))
    await store.append("b", "req", UserMessage(content="hello"))

    store.set_model("a", "gpt-5-mini")
    store.set_model("b", "GPT-4o")

    assert (store.session_model("a"), store.session_model("b")) == ("gpt-5-mini", "GPT-4o")


async def test_recording_a_model_does_not_move_the_age_the_list_shows(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    _age(store, "s1", FUTURE)
    before = (await store.list_sessions())[0].updated_at

    store.set_model("s1", "gpt-5-mini")

    assert (await store.list_sessions())[0].updated_at == before == FUTURE


async def test_a_failed_write_while_recording_a_model_is_not_an_error(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))

    def fail(source, target):
        raise OSError("read-only")

    monkeypatch.setattr(metadata_module.os, "replace", fail)

    assert store.set_model("s1", "gpt-5-mini") is False
    assert store.session_model("s1") is None, "and nothing half-written is read back"


# -- the reasoning level a session last ran at ------------------------------------------------------


async def test_the_level_a_session_ran_at_is_recorded_and_read_back(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    assert store.session_effort("s1") is None, "nothing is recorded until a reader chooses a level"

    store.set_effort("s1", "high", default="medium")

    assert store.session_effort("s1") == "high"
    assert read_session_metadata(_file(store, "s1"), "s1").effort == "high"  # type: ignore[union-attr]


async def test_the_level_a_run_starts_at_records_nothing_and_takes_a_record_back(tmp_path: Path):
    """A session that holds no level already thinks at the default, so the file says nothing."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    store.set_effort("s1", "high", default="medium")

    store.set_effort("s1", "medium", default="medium")

    assert store.session_effort("s1") is None
    assert read_session_metadata(_file(store, "s1"), "s1").effort is None  # type: ignore[union-attr]


async def test_a_level_chosen_before_the_first_message_records_the_session(tmp_path: Path):
    """`/effort` before the first prompt is a decision about a session that does not exist yet, so it makes one."""
    store = _store(tmp_path)

    store.set_effort("s1", "high", default="medium")

    assert store.session_effort("s1") == "high"
    assert (store.session_dir("s1") / SESSION_METADATA_FILE).is_file()


async def test_a_default_level_with_no_session_to_record_writes_nothing(tmp_path: Path):
    store = _store(tmp_path)

    store.set_effort("s1", "medium", default="medium")

    assert store.session_effort("s1") is None
    assert not store.session_dir("s1").exists()


async def test_recording_a_level_leaves_the_title_and_the_model_alone(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    await store.set_title("s1", "Parser work")
    store.set_model("s1", "gpt-5-mini")

    store.set_effort("s1", "high", default="medium")

    assert (store.session_title("s1"), store.session_model("s1")) == ("Parser work", "gpt-5-mini")


async def test_a_fork_reasons_at_the_level_the_session_it_came_from_did(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    store.set_effort("s1", "high", default="medium")

    forked = store.fork("s1")

    assert store.session_effort(forked) == "high"
    assert store.session_effort("s1") == "high", "and the original is untouched"


async def test_a_fork_of_a_session_that_never_chose_has_no_level_either(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))

    assert store.session_effort(store.fork("s1")) is None


async def test_recording_a_level_does_not_move_the_age_the_list_shows(tmp_path: Path):
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))
    _age(store, "s1", FUTURE)
    before = (await store.list_sessions())[0].updated_at

    store.set_effort("s1", "high", default="medium")

    assert (await store.list_sessions())[0].updated_at == before == FUTURE


async def test_a_level_that_cannot_be_written_is_an_error_rather_than_a_silent_no(tmp_path: Path, monkeypatch):
    """A caller that reported success would be reporting a setting that is not on disk."""
    store = _store(tmp_path)
    await store.append("s1", "req", UserMessage(content="hello"))

    def fail(source, target):
        raise OSError("read-only")

    monkeypatch.setattr(metadata_module.os, "replace", fail)

    with pytest.raises(OSError):
        store.set_effort("s1", "high", default="medium")
    assert store.session_effort("s1") is None, "and nothing half-written is read back"


async def test_session_store_bind_agent_name_stamps_subagent_header(tmp_path: Path):
    """Child subagent sessions bound with `bind_agent_name` record `agent_name` in their header."""
    from types import SimpleNamespace

    from zett_agent.extensions.events import MessageAppendedEvent, MessageTiming

    class _FakeCtx:
        def __init__(self) -> None:
            self.config = SimpleNamespace(session_id="child-explore", request_id="req-1")
            self.state = SimpleNamespace(parent_session_id="parent-1", messages=[])
            self.metadata: dict[str, object] = {}
            self.tags: dict[str, object] = {}

        def replace_messages(self, *_a: object, **_kw: object) -> None:
            return None

    store = _store(tmp_path)
    store.bind_agent_name("child-explore", "explore")
    ctx = _FakeCtx()
    await store.on_state(ctx)  # type: ignore[arg-type]
    await store.on_event(
        ctx,  # type: ignore[arg-type]
        MessageAppendedEvent(
            message=UserMessage(content="find files"),
            timing=MessageTiming.instant(),
        ),
    )
    await store.on_success(ctx, AssistantMessage(content="done"))  # type: ignore[arg-type]

    stored = store.read("child-explore")
    assert stored.header is not None
    assert stored.header.parent_session_id == "parent-1"
    assert stored.header.agent_name == "explore"
    assert "child-explore" not in store._agent_names
