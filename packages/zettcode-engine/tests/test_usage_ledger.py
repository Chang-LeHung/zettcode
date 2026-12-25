"""What a workspace has spent, read back from the conversations the store wrote."""

from __future__ import annotations

import base64
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from zett_agent.messages import AssistantMessage, UserMessage
from zett_agent.model import ModelUsage

from zettcode.engine.storage import SessionStore, find_workspace
from zettcode.engine.storage.layout import MAX_KEY_CHARS
from zettcode.engine.storage.ledger import (
    GLOBAL_INDEX_FILE,
    GLOBAL_INDEX_VERSION,
    INDEX_VERSION,
    UNKNOWN_MODEL,
    GlobalLedgerReader,
    LedgerReader,
    Tally,
    parse_time,
)

WORK = "work"


def spent(
    input_tokens: int, output_tokens: int, cache: int = 0, reasoning: int = 0, *, reported: bool = True
) -> ModelUsage:
    return ModelUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache,
        cache_write_tokens=0,
        reasoning_tokens=reasoning,
        cache_reported=reported,
    )


async def answer(store: SessionStore, session: str, request: str, model: str, usage: ModelUsage, **options) -> str:
    """Append one question and the reply to it, as a turn does."""
    await store.append(session, request, UserMessage(content="question"), **options)
    return await store.append(session, request, AssistantMessage(content="answer", model=model), usage=usage, **options)


def reader(tmp_path: Path) -> LedgerReader:
    return LedgerReader(tmp_path, tmp_path / WORK)


def test_a_workspace_that_never_had_a_session_has_an_empty_ledger_and_nothing_is_created(tmp_path: Path):
    ledger = reader(tmp_path).read()

    assert ledger.empty
    assert ledger.sessions == [] and ledger.models == {} and ledger.days == {}
    assert list(tmp_path.iterdir()) == [], "looking must not make the folder"


async def test_tokens_add_up_by_model_by_session_and_by_day(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "big", spent(1000, 100, cache=600, reasoning=40))
    await answer(store, "a", "r2", "small", spent(300, 30))
    await answer(store, "b", "r3", "big", spent(500, 50, cache=100))

    ledger = reader(tmp_path).read()

    assert ledger.total == Tally(
        requests=3, input_tokens=1800, output_tokens=180, cache_read_tokens=700, reasoning_tokens=40
    )
    assert ledger.models["big"] == Tally(
        requests=2, input_tokens=1500, output_tokens=150, cache_read_tokens=700, reasoning_tokens=40
    )
    assert ledger.models["small"].total == 330
    assert {row.session_id: row.tally.total for row in ledger.sessions} == {"a": 1430, "b": 550}
    (today,) = ledger.days
    assert today == datetime.now().astimezone().date()
    assert ledger.days[today].total == ledger.total.total, "the three ways of adding up agree"
    assert ledger.total.cache_share == 700 / 1800


async def test_a_reply_that_names_no_model_is_filed_as_unknown(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "", spent(10, 1))

    assert list(reader(tmp_path).read().models) == [UNKNOWN_MODEL]


async def test_a_fork_is_charged_only_for_what_it_spent_after_the_fork(tmp_path: Path):
    """``/fork`` copies the replies with their usage; adding both would charge the same answer twice."""
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(1000, 100))
    await answer(store, "a", "r2", "m", spent(2000, 200))
    forked = store.fork("a")
    await answer(store, forked, "r3", "m", spent(50, 5))

    ledger = reader(tmp_path).read()
    by_session = {row.session_id: row.tally.total for row in ledger.sessions}

    assert by_session == {"a": 3300, forked: 55}
    assert ledger.total.total == 3355
    assert ledger.total.requests == 3
    assert ledger.models["m"].total == 3355


async def test_a_subagents_session_is_not_counted(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    await answer(store, "sub", "r2", "m", spent(9000, 900), parent_session_id="a", agent_name="coding")

    ledger = reader(tmp_path).read()

    assert [row.session_id for row in ledger.sessions] == ["a"]
    assert ledger.total.total == 110


async def test_sessions_are_listed_newest_first_with_their_title(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(1, 1))
    await answer(store, "b", "r2", "m", spent(1, 1))
    await store.set_title("a", "First thing")

    rows = reader(tmp_path).read().sessions

    assert [row.session_id for row in rows] == ["b", "a"]
    assert [row.title for row in rows] == [None, "First thing"]
    assert rows[0].models == ("m",)


async def test_a_second_read_only_reads_the_files_that_changed(tmp_path: Path, monkeypatch):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    await answer(store, "b", "r2", "m", spent(200, 20))
    ledgers = reader(tmp_path)
    ledgers.read()

    opened: list[str] = []
    real = Path.open

    def watching(self, *args, **kwargs):
        if self.name == "data.jsonl":
            opened.append(self.parent.name)
        return real(self, *args, **kwargs)

    await answer(store, "b", "r3", "m", spent(1, 1))
    monkeypatch.setattr(Path, "open", watching)
    ledger = ledgers.read()

    assert opened == ["b"], "only the session that changed is read again"
    assert ledger.total.total == 110 + 220 + 2


async def test_a_deleted_session_leaves_the_ledger(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    await answer(store, "b", "r2", "m", spent(200, 20))
    ledgers = reader(tmp_path)
    assert ledgers.read().total.total == 330

    (store.session_path("b")).unlink()

    assert ledgers.read().total.total == 110


async def test_a_later_read_folds_only_the_replies_appended_since_the_last_one(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    ledgers = reader(tmp_path)
    first = ledgers.read()
    assert first.total.total == 110

    charged: list[str] = []
    real = module._charge

    def counting(state, row, fold):
        charged.append(row[0])
        real(state, row, fold)

    monkeypatch.setattr(module, "_charge", counting)
    assert ledgers.read().total.total == 110
    assert charged == [], "nothing changed, so nothing is folded again"

    await answer(store, "a", "r2", "m", spent(200, 20))
    second = ledgers.read()
    assert charged == ["r2"], "only the reply appended since the last fold is charged"
    assert second.total.total == 330
    assert first.total.total == 110, "a ledger already handed out is not changed by a later read"

    await answer(store, "b", "r3", "m", spent(7, 3))
    assert ledgers.read().total.total == 340
    assert charged == ["r2", "r3"], "a new session is folded without folding the old ones again"


async def test_a_title_added_after_the_fold_is_picked_up_without_folding_replies_again(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    ledgers = reader(tmp_path)
    assert ledgers.read().sessions[0].title is None

    charged: list[str] = []
    real = module._charge

    def counting(state, row, fold):
        charged.append(row[0])
        real(state, row, fold)

    monkeypatch.setattr(module, "_charge", counting)
    await store.set_title("a", "First thing")

    assert ledgers.read().sessions[0].title == "First thing"
    assert charged == []


async def test_a_reply_added_to_an_earlier_session_takes_it_from_the_later_one(tmp_path: Path):
    """Appending a copy of a later session's reply to an earlier session moves the charge back to the earlier one."""
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    await answer(store, "b", "r2", "m", spent(200, 20))
    ledgers = reader(tmp_path)
    assert {row.session_id: row.tally.requests for row in ledgers.read().sessions} == {"a": 1, "b": 1}
    copied = next(
        line for line in store.session_path("b").read_text(encoding="utf-8").splitlines() if '"usage": {' in line
    )
    with store.session_path("a").open("a", encoding="utf-8") as handle:
        handle.write(copied + "\n")

    ledger = ledgers.read()

    by_session = {row.session_id: row.tally.requests for row in ledger.sessions}
    assert by_session == {"a": 2, "b": 0}, "the earliest session that holds a reply keeps it"
    assert ledger.total.requests == 2 and ledger.total.total == 330


async def test_mutating_a_returned_ledger_does_not_change_a_later_read(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    ledgers = reader(tmp_path)
    first = ledgers.read()
    first.total.requests = 999
    first.models.clear()
    first.sessions[0].tally.input_tokens = 0
    first.sessions[0].days.clear()
    first.sessions.clear()

    second = ledgers.read()

    assert second.total.requests == 1 and second.total.input_tokens == 100
    assert set(second.models) == {"m"}
    assert [row.session_id for row in second.sessions] == ["a"]
    assert second.sessions[0].tally.input_tokens == 100
    assert second.sessions[0].days


async def test_a_fork_after_a_warm_read_is_charged_once_and_survives_deleting_the_origin(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(1000, 100))
    await answer(store, "a", "r2", "m", spent(2000, 200))
    ledgers = reader(tmp_path)
    assert ledgers.read().total.total == 3300

    forked = store.fork("a")
    await answer(store, forked, "r3", "m", spent(50, 5))
    ledger = ledgers.read()
    assert {row.session_id: row.tally.total for row in ledger.sessions} == {"a": 3300, forked: 55}
    assert ledger.total.total == 3355

    store.session_path("a").unlink()
    after = ledgers.read()
    assert {row.session_id: row.tally.total for row in after.sessions} == {forked: 3355}
    assert after.total.requests == 3 and after.total.total == 3355


async def test_damaged_lines_and_bad_counters_are_skipped_not_fatal(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    path = store.session_path("a")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            '{"kind": "message", "usage": {"input_tokens": "lots", "output_tokens": -5}, "created_at": "nope"}\n'
        )
        handle.write('{"kind": "message", "usage": {"input_tokens": 7\n')  # torn
        handle.write('not json at all, but it mentions "usage": {\n')

    assert reader(tmp_path).read().total.total == 110


def test_stored_times_are_read_with_or_without_the_zone_suffix():
    assert parse_time("2026-10-16T01:39:14.637213Z") == parse_time("2026-10-16T01:39:14.637213+00:00")
    assert parse_time("2026-10-16T01:39:14").tzinfo is not None
    assert parse_time("yesterday") is None and parse_time(None) is None


# -- the index kept on disk ---------------------------------------------------
INDEX = "usage.json"


def index_of(tmp_path: Path) -> Path:
    return reader(tmp_path).index_path


def index_json(sessions: str) -> str:
    """A stored index of the current version, holding whatever ``sessions`` says."""
    return f'{{"version": {INDEX_VERSION}, "sessions": {sessions}}}'


def counting_scans(monkeypatch) -> list[int]:
    """Record how many lines each parse of a conversation looked at."""
    from zettcode.engine.storage import ledger as module

    looked: list[int] = []
    real = module._row_of

    def counting(line):
        looked.append(len(line))
        return real(line)

    monkeypatch.setattr(module, "_row_of", counting)
    return looked


async def two_sessions(tmp_path: Path) -> SessionStore:
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10, cache=40))
    await answer(store, "b", "r2", "n", spent(200, 20))
    return store


async def test_the_index_is_written_beside_the_sessions_and_gives_the_same_answer(tmp_path: Path):
    await two_sessions(tmp_path)

    with_index = reader(tmp_path).read()
    without = LedgerReader(tmp_path, tmp_path / WORK, index=False).read()

    assert index_of(tmp_path).parent == SessionStore(tmp_path, tmp_path / WORK).workspace_dir
    assert index_of(tmp_path).is_file()
    assert with_index.total == without.total and with_index.models == without.models and with_index.days == without.days
    assert [row.tally for row in with_index.sessions] == [row.tally for row in without.sessions]
    assert not any(index_of(tmp_path).parent.glob("*.tmp")), "no temporary file is left behind"


async def test_the_index_keeps_replies_in_one_cache_file_per_session(tmp_path: Path):
    await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.read()

    metadata = json.loads(index_of(tmp_path).read_text(encoding="utf-8"))
    assert metadata["version"] == INDEX_VERSION
    assert set(metadata["sessions"]) == {"a", "b"}
    assert all("rows" not in item for item in metadata["sessions"].values())
    assert sorted(path.name for path in ledgers.rows_dir.glob("*.json")) == ["a.json", "b.json"]
    assert not any(ledgers.rows_dir.glob("*.tmp"))


async def test_only_the_changed_sessions_cache_file_is_rewritten(tmp_path: Path):
    store = await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.read()
    a_cache = ledgers.rows_dir / "a.json"
    b_cache = ledgers.rows_dir / "b.json"
    a_before = a_cache.read_bytes()
    a_stamp = a_cache.stat().st_mtime_ns

    await answer(store, "b", "r3", "n", spent(7, 3))
    ledgers.read()

    assert a_cache.read_bytes() == a_before and a_cache.stat().st_mtime_ns == a_stamp
    b_rows = json.loads(b_cache.read_text(encoding="utf-8"))["rows"]
    assert any(row[0] == "r3" for row in b_rows)
    metadata = json.loads(index_of(tmp_path).read_text(encoding="utf-8"))
    assert metadata["sessions"]["a"]["replies"] == 1 and metadata["sessions"]["b"]["replies"] == 2


@pytest.mark.parametrize("damage", ["count", "version", "session", "offset", "row", "flag"])
async def test_a_damaged_session_cache_file_is_ignored_and_rewritten(tmp_path: Path, monkeypatch, damage: str):
    await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    expected = ledgers.read().total
    cache = ledgers.rows_dir / "a.json"
    other = ledgers.rows_dir / "b.json"
    other_before = other.read_bytes()
    data = json.loads(cache.read_text(encoding="utf-8"))
    if damage == "count":
        data["rows"] = data["rows"][:-1]
    elif damage == "version":
        data["version"] = 99
    elif damage == "session":
        data["session"] = "b"
    elif damage == "offset":
        data["offset"] += 1
    elif damage == "row":
        data["rows"][0] = data["rows"][0][:-1]
    else:
        data["rows"][0][8] = 1
    cache.write_text(json.dumps(data), encoding="utf-8")
    opened: list[str] = []
    real = Path.open

    def watching(self, *args, **kwargs):
        if self.name == "data.jsonl":
            opened.append(self.parent.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watching)
    fresh = reader(tmp_path).read()

    assert fresh.total == expected
    assert opened == ["a"], "only the conversation whose cache was dropped is read again"
    assert other.read_bytes() == other_before
    assert reader(tmp_path).read().total == expected


async def test_a_dropped_entry_for_a_gone_conversation_is_removed_from_the_index(tmp_path: Path):
    store = await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.read()
    (ledgers.rows_dir / "b.json").unlink()
    store.session_path("b").unlink()

    fresh = reader(tmp_path)
    assert fresh.read().total.total == 110

    metadata = json.loads(index_of(tmp_path).read_text(encoding="utf-8"))
    assert list(metadata["sessions"]) == ["a"]
    assert not (fresh.rows_dir / "b.json").exists()


async def test_a_malformed_legacy_entry_is_dropped_and_only_that_conversation_is_read(tmp_path: Path, monkeypatch):
    import shutil

    await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    expected = ledgers.read().total
    metadata = json.loads(index_of(tmp_path).read_text(encoding="utf-8"))
    for session_id, item in metadata["sessions"].items():
        item.pop("replies", None)
        item["rows"] = json.loads((ledgers.rows_dir / f"{session_id}.json").read_text(encoding="utf-8"))["rows"]
    metadata["sessions"]["a"]["rows"][0] = metadata["sessions"]["a"]["rows"][0][:-1]
    index_of(tmp_path).write_text(json.dumps({"version": 4, "sessions": metadata["sessions"]}), encoding="utf-8")
    shutil.rmtree(ledgers.rows_dir)
    opened: list[str] = []
    real = Path.open

    def watching(self, *args, **kwargs):
        if self.name == "data.jsonl":
            opened.append(self.parent.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watching)

    fresh = reader(tmp_path).read()

    assert fresh.total == expected and opened == ["a"]
    assert json.loads(index_of(tmp_path).read_text(encoding="utf-8"))["version"] == INDEX_VERSION


async def test_an_old_single_file_index_is_read_without_reading_conversations_and_migrates(tmp_path: Path, monkeypatch):
    import shutil

    store = await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    expected = ledgers.read().total
    metadata = json.loads(index_of(tmp_path).read_text(encoding="utf-8"))
    for session_id, item in metadata["sessions"].items():
        item.pop("replies", None)
        item["rows"] = json.loads((ledgers.rows_dir / f"{session_id}.json").read_text(encoding="utf-8"))["rows"]
    legacy = {"version": 4, "sessions": metadata["sessions"]}
    index_of(tmp_path).write_text(json.dumps(legacy), encoding="utf-8")
    shutil.rmtree(ledgers.rows_dir)
    opened: list[str] = []
    real = Path.open

    def watching(self, *args, **kwargs):
        if self.name == "data.jsonl":
            opened.append(self.parent.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watching)
    fresh = reader(tmp_path)
    assert fresh.read().total == expected
    assert opened == [], "a legacy index still avoids reopening conversations"
    assert not fresh.rows_dir.exists(), "simply reading a legacy index changes nothing on disk"

    await answer(store, "b", "r3", "n", spent(7, 3))
    opened.clear()
    assert fresh.read().total.total == expected.total + 10
    assert opened == ["b"], "the one grown conversation is read"
    assert json.loads(index_of(tmp_path).read_text(encoding="utf-8"))["version"] == INDEX_VERSION
    assert sorted(path.name for path in fresh.rows_dir.glob("*.json")) == ["a.json", "b.json"]
    opened.clear()
    assert reader(tmp_path).read().total.total == expected.total + 10
    assert opened == [], "the migrated split index is read without opening conversations"


async def test_a_new_process_uses_the_fold_cache_without_opening_session_cache_files(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    await two_sessions(tmp_path)
    first = reader(tmp_path).read()
    assert reader(tmp_path).fold_path.is_file()
    loaded: list[str] = []
    real = module.LedgerReader._load_rows

    def watching_load(self, session_id, offset, replies):
        loaded.append(session_id)
        return real(self, session_id, offset, replies)

    monkeypatch.setattr(module.LedgerReader, "_load_rows", watching_load)
    second = reader(tmp_path).read()

    assert loaded == [], "the fold cache answers without opening any session cache file"
    assert second.total == first.total and second.models == first.models


async def test_a_fresh_process_folds_only_the_grown_sessions_new_replies(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    store = await two_sessions(tmp_path)
    first = reader(tmp_path).read()
    a_cache = reader(tmp_path).rows_dir / "a.json"
    a_before = a_cache.read_bytes()
    a_stamp = a_cache.stat().st_mtime_ns
    loaded: list[str] = []
    charged: list[str] = []
    real_load = module.LedgerReader._load_rows
    real_charge = module._charge

    def watching_load(self, session_id, offset, replies):
        loaded.append(session_id)
        return real_load(self, session_id, offset, replies)

    def watching_charge(state, row, fold):
        charged.append(row[0])
        real_charge(state, row, fold)

    monkeypatch.setattr(module.LedgerReader, "_load_rows", watching_load)
    monkeypatch.setattr(module, "_charge", watching_charge)
    await answer(store, "b", "r3", "n", spent(7, 3))
    second = reader(tmp_path).read()

    assert loaded == ["b"], "only the changed session's cache file is opened"
    assert charged == ["r3"], "only the appended reply is folded again"
    assert second.total.total == first.total.total + 10
    assert a_cache.read_bytes() == a_before and a_cache.stat().st_mtime_ns == a_stamp
    loaded.clear()
    charged.clear()
    third = reader(tmp_path).read()
    assert loaded == [] and charged == [] and third.total == second.total


@pytest.mark.parametrize(
    "damage",
    [
        "json",
        "version",
        "offset",
        "sidecar",
        "tz",
        "title",
        "session_field",
        "hash_count",
        "hashes",
        "order",
        "meta",
        "no_sessions",
        "no_sidecars",
        "session_type",
        "models",
    ],
)
async def test_a_damaged_fold_cache_is_ignored_and_rewritten(tmp_path: Path, monkeypatch, damage: str):
    from zettcode.engine.storage import ledger as module

    store = await two_sessions(tmp_path)
    await store.set_title("a", "My Title")
    first = reader(tmp_path).read()
    fold = reader(tmp_path).fold_path
    data = json.loads(fold.read_text(encoding="utf-8"))
    if damage == "json":
        fold.write_text("{not json", encoding="utf-8")
    else:
        if damage == "version":
            data["version"] = 99
        elif damage == "offset":
            data["sessions"]["a"]["offset"] += 1
        elif damage == "sidecar":
            data["sidecars"]["a"][0] += 1
        elif damage == "tz":
            data["tz"] = "wrong"
        elif damage == "title":
            del data["sessions"]["a"]["title"]
        elif damage == "session_field":
            data["sessions"]["a"]["entries"] = "many"
        elif damage == "hash_count":
            data["hash_count"] += 1
        elif damage == "hashes":
            data["hashes"] = "not-base64!"
        elif damage == "order":
            data["order"] = list(reversed(data["order"]))
        elif damage == "meta":
            data["meta"]["a"] = ["bad"]
        elif damage == "no_sessions":
            del data["sessions"]
        elif damage == "no_sidecars":
            del data["sidecars"]
        elif damage == "session_type":
            data["sessions"]["a"] = []
        else:
            data["sessions"]["a"]["model_tallies"] = {}
        fold.write_text(json.dumps(data), encoding="utf-8")
    folded: list[str] = []
    real_fold = module._fold_all

    def watching_fold(found, tz):
        folded.append("fold_all")
        return real_fold(found, tz)

    monkeypatch.setattr(module, "_fold_all", watching_fold)
    second = reader(tmp_path).read()

    assert second.total == first.total
    assert {row.session_id: row.title for row in second.sessions} == {
        row.session_id: row.title for row in first.sessions
    }
    assert folded == ["fold_all"], "a damaged fold cache falls back to folding every session"
    loaded: list[str] = []
    real_load = module.LedgerReader._load_rows

    def watching_load(self, session_id, offset, replies):
        loaded.append(session_id)
        return real_load(self, session_id, offset, replies)

    monkeypatch.setattr(module.LedgerReader, "_load_rows", watching_load)
    folded.clear()
    third = reader(tmp_path).read()
    assert third.total == first.total
    assert {row.session_id: row.title for row in third.sessions} == {
        row.session_id: row.title for row in first.sessions
    }
    assert folded == [] and loaded == [], "the rewritten fold cache is used by the next process"


async def test_a_fresh_process_falls_back_from_the_fold_cache_on_a_truncated_session(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    await answer(store, "a", "r2", "m", spent(200, 20))
    reader(tmp_path).read()
    path = store.session_path("a")
    lines = path.read_text(encoding="utf-8").splitlines()
    first_reply = next(number for number, line in enumerate(lines) if '"usage": {' in line)
    path.write_text("\n".join(lines[: first_reply + 1]) + "\n", encoding="utf-8")
    folded: list[str] = []
    real_fold = module._fold_all

    def watching_fold(found, tz):
        folded.append("fold_all")
        return real_fold(found, tz)

    monkeypatch.setattr(module, "_fold_all", watching_fold)
    ledgers = reader(tmp_path)
    second = ledgers.read()

    assert second.total.total == 110 and folded == ["fold_all"]
    assert ledgers.fold_path.is_file()
    loaded: list[str] = []
    real_load = module.LedgerReader._load_rows

    def watching_load(self, session_id, offset, replies):
        loaded.append(session_id)
        return real_load(self, session_id, offset, replies)

    monkeypatch.setattr(module.LedgerReader, "_load_rows", watching_load)
    folded.clear()
    assert reader(tmp_path).read().total.total == 110
    assert folded == [] and loaded == []


async def test_a_failed_fold_cache_write_is_retried_on_the_next_read(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.rows_dir.mkdir()
    ledgers.fold_path.mkdir()  # a directory where the fold cache would go

    assert ledgers.read().total.total == 330
    assert ledgers.fold_path.is_dir()
    assert not any(ledgers.rows_dir.glob("*.tmp"))

    ledgers.fold_path.rmdir()
    assert ledgers.read().total.total == 330
    assert ledgers.fold_path.is_file()
    loaded: list[str] = []
    real_load = module.LedgerReader._load_rows

    def watching_load(self, session_id, offset, replies):
        loaded.append(session_id)
        return real_load(self, session_id, offset, replies)

    monkeypatch.setattr(module.LedgerReader, "_load_rows", watching_load)
    assert reader(tmp_path).read().total.total == 330
    assert loaded == []


async def test_a_fresh_process_adds_a_new_session_from_the_fold_cache(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    store = await two_sessions(tmp_path)
    first = reader(tmp_path).read()
    charged: list[str] = []
    real_charge = module._charge

    def watching_charge(state, row, fold):
        charged.append(row[0])
        real_charge(state, row, fold)

    monkeypatch.setattr(module, "_charge", watching_charge)
    await answer(store, "c", "r3", "m", spent(5, 5))
    second = reader(tmp_path).read()

    assert charged == ["r3"], "only the new session's replies are folded"
    assert second.total.total == first.total.total + 10
    assert {row.session_id for row in second.sessions} == {"a", "b", "c"}
    charged.clear()
    assert reader(tmp_path).read().total == second.total
    assert charged == []


async def test_a_fresh_process_folds_a_fork_whole_and_counts_it_once(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(1000, 100))
    await answer(store, "a", "r2", "m", spent(2000, 200))
    expected = reader(tmp_path).read()

    forked = store.fork("a")
    await answer(store, forked, "r3", "m", spent(50, 5))
    folded: list[str] = []
    real_fold = module._fold_all

    def watching_fold(found, tz):
        folded.append("fold_all")
        return real_fold(found, tz)

    monkeypatch.setattr(module, "_fold_all", watching_fold)
    ledger = reader(tmp_path).read()

    assert folded == ["fold_all"], "a copied reply can change who owns it, so a fork folds every session"
    assert {row.session_id: row.tally.total for row in ledger.sessions} == {"a": 3300, forked: 55}
    assert ledger.total.total == expected.total.total + 55
    folded.clear()
    assert reader(tmp_path).read().total == ledger.total
    assert folded == []


async def test_a_title_change_on_a_fresh_process_is_saved_into_the_fold_cache(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    store = await two_sessions(tmp_path)
    reader(tmp_path).read()
    loaded: list[str] = []
    real_load = module.LedgerReader._load_rows

    def watching_load(self, session_id, offset, replies):
        loaded.append(session_id)
        return real_load(self, session_id, offset, replies)

    monkeypatch.setattr(module.LedgerReader, "_load_rows", watching_load)
    await store.set_title("a", "First thing")
    second = reader(tmp_path).read()

    assert {row.session_id: row.title for row in second.sessions} == {"a": "First thing", "b": None}
    assert loaded == []
    loaded.clear()
    third = reader(tmp_path).read()
    assert {row.session_id: row.title for row in third.sessions} == {"a": "First thing", "b": None}
    assert loaded == []


async def test_an_index_that_is_off_writes_nothing(tmp_path: Path):
    await two_sessions(tmp_path)
    ledgers = LedgerReader(tmp_path, tmp_path / WORK, index=False)

    ledgers.read()

    assert not index_of(tmp_path).exists()
    assert not ledgers.rows_dir.exists()


async def test_a_new_process_reads_no_conversation_when_none_has_changed(tmp_path: Path, monkeypatch):
    await two_sessions(tmp_path)
    first = reader(tmp_path).read()
    opened: list[str] = []
    real = Path.open

    def watching(self, *args, **kwargs):
        if self.name == "data.jsonl":
            opened.append(self.parent.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watching)
    second = reader(tmp_path).read()  # a fresh reader: what a program that has just started has

    assert opened == []
    assert second.total == first.total and second.models == first.models


async def test_a_conversation_that_grew_is_read_from_where_it_stopped(tmp_path: Path, monkeypatch):
    store = await two_sessions(tmp_path)
    reader(tmp_path).read()
    await answer(store, "b", "r3", "n", spent(7, 3))  # one question and one reply: two new lines
    looked = counting_scans(monkeypatch)

    ledger = reader(tmp_path).read()

    assert len(looked) == 2, "only the two lines written since, not the whole conversation"
    assert ledger.total.total == 110 + 220 + 10
    assert {row.session_id: row.tally.requests for row in ledger.sessions} == {"a": 1, "b": 2}


async def test_a_line_still_being_written_is_left_until_it_has_its_newline(tmp_path: Path):
    store = await two_sessions(tmp_path)
    path = store.session_path("a")
    complete = [line for line in path.read_text(encoding="utf-8").splitlines() if '"usage": {' in line][-1]
    reader(tmp_path).read()
    ledgers = reader(tmp_path)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(complete.replace('"r1"', '"r9"'))  # no newline yet
    assert ledgers.read().total.requests == 2

    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n")

    assert ledgers.read().total.requests == 3
    assert reader(tmp_path).read().total.requests == 3


async def test_a_file_replaced_under_the_same_name_is_read_afresh(tmp_path: Path):
    store = await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.read()
    other = SessionStore(tmp_path, tmp_path / "elsewhere")
    await answer(other, "x", "q1", "other", spent(5000, 500))
    await answer(other, "x", "q2", "other", spent(5000, 500))
    replacement = other.session_path("x").read_bytes()
    store.session_path("a").write_bytes(replacement)

    ledger = ledgers.read()

    assert {row.session_id: row.tally.total for row in ledger.sessions} == {"a": 11000, "b": 220}
    assert set(ledger.models) == {"other", "n"}


async def test_an_edit_in_the_part_already_read_is_noticed(tmp_path: Path):
    store = await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.read()
    path = store.session_path("a")
    text = path.read_text(encoding="utf-8")
    # The edit sits in the last bytes read, which the index fingerprints, and the file is no longer.
    path.write_text(text.replace('"input_tokens": 100', '"input_tokens": 999') + "\n", encoding="utf-8")

    assert ledgers.read().models["m"].input_tokens == 999


async def test_a_truncated_conversation_on_a_kept_reader_is_folded_afresh(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    await answer(store, "a", "r2", "m", spent(200, 20))
    ledgers = reader(tmp_path)
    assert ledgers.read().total.total == 330
    path = store.session_path("a")
    lines = path.read_text(encoding="utf-8").splitlines()
    first_reply = next(number for number, line in enumerate(lines) if '"usage": {' in line)
    path.write_text("\n".join(lines[: first_reply + 1]) + "\n", encoding="utf-8")

    ledger = ledgers.read()

    assert ledger.total.total == 110
    assert ledger.sessions[0].tally.requests == 1


@pytest.mark.parametrize(
    "damage",
    [
        "not json",
        "[]",
        '{"version": 99, "sessions": {}}',
        index_json("[]"),
        index_json('{"a": {"size": "big"}}'),
        index_json(
            '{"a": {"size": 1, "mtime_ns": 1, "offset": 1, "head": 1, "tail": 1, "started": null, '
            '"counted": true, "rows": [["r", "t", 1, "m", 1, 1, 1]]}}'
        ),
        index_json(
            '{"a": {"size": true, "mtime_ns": 1, "offset": 1, "head": 1, "tail": 1, "started": null, '
            '"counted": true, "rows": []}}'
        ),
        # Nine fields, but the cache flag is a number rather than a boolean.
        index_json(
            '{"a": {"size": 1, "mtime_ns": 1, "offset": 1, "head": 1, "tail": 1, "started": null, '
            '"counted": true, "rows": [["r", "t", 1, "m", 1, 1, 1, 1, 1]]}}'
        ),
    ],
)
async def test_an_index_that_cannot_be_trusted_is_ignored_and_rewritten(tmp_path: Path, damage: str):
    await two_sessions(tmp_path)
    expected = LedgerReader(tmp_path, tmp_path / WORK, index=False).read().total
    index_of(tmp_path).write_text(damage, encoding="utf-8")

    assert reader(tmp_path).read().total == expected
    assert reader(tmp_path).read().total == expected, "and the one it wrote in its place is good"


async def test_a_store_whose_index_cannot_be_written_still_answers(tmp_path: Path):
    await two_sessions(tmp_path)
    index_of(tmp_path).mkdir()  # a directory where the file would go: reading and replacing both fail

    ledger = reader(tmp_path).read()

    assert ledger.total.total == 330
    assert not any(index_of(tmp_path).parent.glob("*.tmp"))


async def test_nothing_is_rewritten_when_nothing_changed(tmp_path: Path):
    await two_sessions(tmp_path)
    first = reader(tmp_path)
    first.read()
    stamp = index_of(tmp_path).stat().st_mtime_ns
    fold_stamp = first.fold_path.stat().st_mtime_ns

    reader(tmp_path).read()
    ledgers = reader(tmp_path)
    ledgers.read()
    ledgers.read()

    assert index_of(tmp_path).stat().st_mtime_ns == stamp
    assert first.fold_path.stat().st_mtime_ns == fold_stamp


async def test_a_deleted_session_leaves_the_index_too(tmp_path: Path):
    store = await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.read()
    store.session_path("b").unlink()

    ledgers.read()

    assert list(json.loads(index_of(tmp_path).read_text(encoding="utf-8"))["sessions"]) == ["a"]
    assert not (ledgers.rows_dir / "b.json").exists()
    assert (ledgers.rows_dir / "a.json").is_file()


async def test_deleting_the_only_session_removes_its_cache_file_and_index_entry(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    ledgers = reader(tmp_path)
    ledgers.read()
    store.session_path("a").unlink()

    ledger = ledgers.read()

    assert ledger.empty
    assert json.loads(index_of(tmp_path).read_text(encoding="utf-8"))["sessions"] == {}
    assert not (ledgers.rows_dir / "a.json").exists()
    assert not ledgers.fold_path.exists()
    assert not ledgers.rows_dir.exists()


async def test_deleting_the_only_session_does_not_recreate_an_empty_fold_cache(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    ledgers = reader(tmp_path)
    ledgers.read()
    (ledgers.rows_dir / "stray.tmp").write_text("left behind", encoding="utf-8")
    store.session_path("a").unlink()

    assert ledgers.read().empty

    assert not (ledgers.rows_dir / "a.json").exists()
    assert not ledgers.fold_path.exists()
    assert reader(tmp_path).read().empty
    assert not ledgers.fold_path.exists()


async def test_a_deleted_sessions_cache_left_after_the_index_is_deleted_is_swept_on_rebuild(tmp_path: Path):
    store = await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.read()
    index_of(tmp_path).unlink()
    store.session_path("b").unlink()

    fresh = reader(tmp_path)

    assert fresh.read().total.total == 110
    assert (fresh.rows_dir / "a.json").is_file()
    assert not (fresh.rows_dir / "b.json").exists()


async def test_a_missing_index_with_a_leftover_cache_and_no_conversations_is_swept(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    ledgers = reader(tmp_path)
    ledgers.read()
    index_of(tmp_path).unlink()
    store.session_path("a").unlink()

    fresh = reader(tmp_path)
    assert fresh.read().empty

    assert not (fresh.rows_dir / "a.json").exists()
    assert not fresh.rows_dir.exists()
    assert json.loads(index_of(tmp_path).read_text(encoding="utf-8")) == {"version": INDEX_VERSION, "sessions": {}}


@pytest.mark.parametrize(
    "damage",
    [
        "{not json",
        "[]",
        '{"version": 99, "sessions": {}}',
        index_json("[]"),
    ],
)
async def test_a_damaged_index_with_no_conversations_is_rewritten_and_its_cache_swept(tmp_path: Path, damage: str):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    ledgers = reader(tmp_path)
    ledgers.read()
    index_of(tmp_path).write_text(damage, encoding="utf-8")
    store.session_path("a").unlink()

    fresh = reader(tmp_path)
    assert fresh.read().empty

    assert not (fresh.rows_dir / "a.json").exists()
    assert not fresh.rows_dir.exists()
    assert json.loads(index_of(tmp_path).read_text(encoding="utf-8")) == {"version": INDEX_VERSION, "sessions": {}}


async def test_a_cache_file_that_could_not_be_removed_is_removed_on_a_later_save(tmp_path: Path, monkeypatch):
    store = await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.read()
    store.session_path("b").unlink()
    real_unlink = Path.unlink
    failed = False

    def flaky(self, *args, **kwargs):
        nonlocal failed
        if self.name == "b.json" and not failed:
            failed = True
            raise OSError("busy")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky)
    assert ledgers.read().total.total == 110
    assert (ledgers.rows_dir / "b.json").exists()

    await answer(store, "a", "r3", "m", spent(1, 1))
    assert ledgers.read().total.total == 112
    assert not (ledgers.rows_dir / "b.json").exists()


async def test_a_session_that_becomes_a_subagent_leaves_no_cache_file_and_writes_zero_replies(tmp_path: Path):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    ledgers = reader(tmp_path)
    ledgers.read()
    path = store.session_path("a")
    lines = path.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    header["agent_name"] = "coding"
    lines[0] = json.dumps(header)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ledger = ledgers.read()

    assert ledger.empty
    assert json.loads(index_of(tmp_path).read_text(encoding="utf-8"))["sessions"]["a"]["replies"] == 0
    assert not (ledgers.rows_dir / "a.json").exists()
    assert reader(tmp_path).read().empty


async def test_a_failed_index_write_is_retried_on_the_next_read(tmp_path: Path):
    await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    index_of(tmp_path).mkdir()  # the index path is blocked, so the sidecars are written but the index is not

    assert ledgers.read().total.total == 330
    assert not any(index_of(tmp_path).parent.glob("*.tmp"))

    index_of(tmp_path).rmdir()
    assert ledgers.read().total.total == 330
    assert json.loads(index_of(tmp_path).read_text(encoding="utf-8"))["version"] == INDEX_VERSION


async def test_a_session_cache_that_cannot_be_written_still_answers_and_is_retried(tmp_path: Path):
    await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    ledgers.rows_dir.mkdir()
    blocker = ledgers.rows_dir / "a.json"
    blocker.mkdir()

    assert ledgers.read().total.total == 330
    assert not index_of(tmp_path).exists(), "the index is not written while a cache file it names is missing"
    assert not any(ledgers.rows_dir.glob("*.tmp"))

    blocker.rmdir()
    assert ledgers.read().total.total == 330
    assert json.loads(index_of(tmp_path).read_text(encoding="utf-8"))["sessions"].keys() == {"a", "b"}
    assert (ledgers.rows_dir / "a.json").is_file()


async def test_a_subagents_conversation_is_never_read_again_as_it_grows(tmp_path: Path, monkeypatch):
    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    await answer(store, "sub", "r2", "m", spent(9000, 900), parent_session_id="a", agent_name="coding")
    reader(tmp_path).read()
    await answer(store, "sub", "r3", "m", spent(9000, 900), parent_session_id="a", agent_name="coding")
    looked = counting_scans(monkeypatch)

    ledger = reader(tmp_path).read()

    assert looked == [] and ledger.total.total == 110


@pytest.mark.skipif(sys.platform == "win32", reason="the time zone is set through the C library's tzset")
async def test_the_index_keeps_the_moment_so_a_new_time_zone_moves_the_day(tmp_path: Path, monkeypatch):
    import time

    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "a", "r1", "m", spent(100, 10))
    path = store.session_path("a")
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines):
        if '"usage": {' in line:
            record = json.loads(line)
            record["created_at"] = "2026-10-15T23:30:00.000000Z"
            lines[number] = json.dumps(record)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ledgers = reader(tmp_path)

    def day_in(zone: str):
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        return next(iter(ledgers.read().days))

    try:
        assert str(day_in("UTC")) == "2026-10-15"
        assert str(day_in("Asia/Tokyo")) == "2026-10-16", "09:00 the next morning in Tokyo, from the same index"
        assert str(day_in("America/Los_Angeles")) == "2026-10-15"
    finally:
        monkeypatch.undo()
        time.tzset()


async def test_sessions_are_ordered_by_when_they_last_changed_not_when_they_began(tmp_path: Path):
    """The list answers "what was I working on", so the last write decides the order."""
    import os
    import time

    store = SessionStore(tmp_path, tmp_path / WORK)
    await answer(store, "started-first", "r1", "m", spent(10, 1))
    await answer(store, "started-last", "r2", "m", spent(20, 2))
    now = time.time()
    for path in tmp_path.rglob("data.jsonl"):
        # The session that began first was touched last, and the other way round.
        touched = now - (0 if path.parent.name == "started-first" else 3600)
        os.utime(path, (touched, touched))

    ledger = reader(tmp_path).read()

    assert [row.session_id for row in ledger.sessions] == ["started-first", "started-last"]
    assert ledger.sessions[0].started < ledger.sessions[1].started, "the order is not the start order"


async def test_an_edit_is_noticed_in_a_record_whose_excerpts_are_long(tmp_path: Path):
    """The tail has to cover a whole record: two clipped excerpts in a reuse-per-character script push the counters far
    from the end of the line, and an edit there is still an edit to what was already read."""
    store = SessionStore(tmp_path, tmp_path / WORK)
    usage = ModelUsage(
        input_tokens=100,
        output_tokens=10,
        cache_read_tokens=40,
        ttft_any_ns=1_000_000_000,
        first_chunk="\u6bcf" * 200,
        first_content_chunk="\u5b57" * 200,
    )
    await answer(store, "a", "r1", "m", usage)
    ledgers = reader(tmp_path)
    first = ledgers.read()
    assert first.models["m"].cache_read_tokens == 40

    path = store.session_path("a")
    text = path.read_text(encoding="utf-8")
    assert '"cache_read_tokens": 40' in text
    path.write_text(text.replace('"cache_read_tokens": 40', '"cache_read_tokens": 77'), encoding="utf-8")

    assert ledgers.read().models["m"].cache_read_tokens == 77


# -- global ledger across workspaces -----------------------------------------
def test_global_ledger_on_missing_store_is_empty_and_creates_nothing(tmp_path: Path):
    root = tmp_path / "sessions"
    ledger = GlobalLedgerReader(root).read()

    assert ledger.empty
    assert ledger.workspaces == [] and ledger.sessions == [] and ledger.models == {} and ledger.days == {}
    assert not root.exists(), "reading global usage must not create the store root"


async def test_global_ledger_aggregates_owned_workspaces_ranks_them_and_filters_empty_and_unowned(tmp_path: Path):
    root = tmp_path / "sessions"
    ws_big = tmp_path / "proj-big"
    ws_small = tmp_path / "proj-small"
    ws_empty = tmp_path / "proj-empty"
    for path in (ws_big, ws_small, ws_empty):
        path.mkdir()

    store_big = SessionStore(root, ws_big)
    store_small = SessionStore(root, ws_small)
    store_empty = SessionStore(root, ws_empty)

    await answer(store_big, "s1", "r1", "claude", spent(2000, 200, cache=1000))
    await answer(store_big, "s2", "r2", "gpt", spent(500, 50))
    await answer(store_small, "s3", "r3", "claude", spent(400, 40, cache=200))
    # Empty workspace: only a user message, zero model replies.
    await store_empty.append("s4", "r4", UserMessage(content="hello"))

    # Legacy folder with no workspace.txt must be ignored.
    legacy_folder = root / "legacy-without-owner"
    legacy_session = legacy_folder / "old"
    legacy_session.mkdir(parents=True)
    (legacy_session / "data.jsonl").write_text(
        json.dumps({"kind": "header", "created_at": "2026-10-01T00:00:00Z"})
        + "\n"
        + json.dumps(
            {
                "kind": "message",
                "request_id": "r-old",
                "created_at": "2026-10-01T00:01:00Z",
                "message": [{"data": {"model": "legacy-model"}}],
                "usage": {"input_tokens": 99_999, "output_tokens": 999},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ledger = GlobalLedgerReader(root).read()

    assert [entry.workspace for entry in ledger.workspaces] == [str(ws_big.resolve()), str(ws_small.resolve())]
    assert ledger.workspaces[0].tally.total == 2750
    assert ledger.workspaces[0].sessions == 2
    assert ledger.workspaces[1].tally.total == 440
    assert ledger.workspaces[1].sessions == 1
    assert ledger.total == Tally(requests=3, input_tokens=2900, output_tokens=290, cache_read_tokens=1200)
    assert set(ledger.models) == {"claude", "gpt"}
    assert ledger.models["claude"].input_tokens == 2400
    assert len(ledger.sessions) == 3
    assert {row.workspace for row in ledger.sessions} == {str(ws_big.resolve()), str(ws_small.resolve())}
    assert (root / GLOBAL_INDEX_FILE).is_file()


async def test_global_ledger_counts_a_workspace_stored_under_its_base64_key_after_a_name_collision(tmp_path: Path):
    """The later of two paths that read the same key lives under its base64 name with no note; its usage counts."""
    root = tmp_path / "sessions"
    first = tmp_path / "a-b" / "c"
    second = tmp_path / "a" / "b-c"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    if len(base64.urlsafe_b64encode(str(second.resolve()).encode()).rstrip(b"=")) > MAX_KEY_CHARS:
        pytest.skip("the base64 key of a path this long is hashed, so the folder name cannot name its owner")

    store_first = SessionStore(root, first)
    await answer(store_first, "s1", "r1", "m", spent(1000, 100))
    store_second = SessionStore(root, second)
    await answer(store_second, "s2", "r2", "m", spent(500, 50))

    owned = {entry.workspace: entry.tally.total for entry in GlobalLedgerReader(root).read().workspaces}

    assert owned == {str(first.resolve()): 1100, str(second.resolve()): 550}


async def test_global_ledger_index_reuses_unchanged_workspaces_and_refreshes_only_changed_ones(
    tmp_path: Path, monkeypatch
):
    root = tmp_path / "sessions"
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    store_a = SessionStore(root, ws_a)
    store_b = SessionStore(root, ws_b)
    await answer(store_a, "s1", "r1", "m", spent(1000, 100))
    await answer(store_b, "s2", "r2", "m", spent(500, 50))

    first = GlobalLedgerReader(root).read()
    assert first.total.total == 1650

    # A brand new reader loads global_usage.json and must not call LedgerReader.read at all when nothing changed.
    reads: list[Path] = []
    original_read = LedgerReader.read

    def spy_read(self: LedgerReader):
        reads.append(self.directory)
        return original_read(self)

    monkeypatch.setattr(LedgerReader, "read", spy_read)

    fresh_reader = GlobalLedgerReader(root)
    second = fresh_reader.read()
    assert second.total.total == 1650
    assert reads == [], "unchanged workspaces must hit global_usage.json without opening workspace ledgers"

    # Mutate only ws_b: only ws_b should be re-read.
    await answer(store_b, "s2", "r3", "m", spent(200, 20))
    third = fresh_reader.read()
    assert third.total.total == 1870
    assert reads == [find_workspace(root, ws_b)]


async def test_the_workspace_and_global_ledger_share_the_workspace_reader(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    root = tmp_path / "sessions"
    ws = tmp_path / "proj"
    ws.mkdir()
    store = SessionStore(root, ws)
    await answer(store, "s1", "r1", "m", spent(100, 10))
    await answer(store, "s2", "r2", "m", spent(200, 20))
    assert (await store.ledger()).total.total == 330

    charged: list[str] = []
    real = module._charge

    def counting(state, row, fold):
        charged.append(row[0])
        real(state, row, fold)

    monkeypatch.setattr(module, "_charge", counting)
    assert (await store.global_ledger()).total.total == 330
    assert charged == [], "the global ledger reuses the workspace reader instead of folding the workspace again"


async def test_session_stats_created_after_global_ledger_shares_the_workspace_reader(tmp_path: Path, monkeypatch):
    from zettcode.engine.storage import ledger as module

    root = tmp_path / "sessions"
    ws = tmp_path / "proj"
    ws.mkdir()
    store = SessionStore(root, ws)
    await answer(store, "s1", "r1", "m", spent(100, 10))
    await answer(store, "s2", "r2", "m", spent(200, 20))
    assert (await store.global_ledger()).total.total == 330
    assert await store.session_stats(["s1"])

    charged: list[str] = []
    real = module._charge

    def counting(state, row, fold):
        charged.append(row[0])
        real(state, row, fold)

    monkeypatch.setattr(module, "_charge", counting)
    await answer(store, "s1", "r3", "m", spent(1, 1))
    assert (await store.ledger()).total.total == 332
    assert charged == ["r3"]
    charged.clear()
    assert (await store.global_ledger()).total.total == 332
    assert charged == [], "the global ledger shares the reader session_stats made"


async def test_sharing_a_reader_from_another_store_root_is_ignored(tmp_path: Path):
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    ws = tmp_path / "proj"
    ws.mkdir()
    await answer(SessionStore(root_a, ws), "s1", "r1", "m", spent(100, 10))
    await answer(SessionStore(root_b, ws), "s2", "r2", "m", spent(900, 90))
    reader_a = LedgerReader(root_a, ws)
    reader_b = LedgerReader(root_b, ws)
    assert reader_a.directory.name == reader_b.directory.name

    global_reader = GlobalLedgerReader(root_a)
    global_reader.share(reader_b)

    assert global_reader.read().total.total == 110


async def test_stats_holds_the_reader_lock_while_it_reads_and_writes_the_summary(tmp_path: Path, monkeypatch):
    await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    seen: list[tuple[str, bool]] = []
    real_read = ledgers._read
    real_save = ledgers._save_summary

    def checked_read():
        seen.append(("read", ledgers._locked.locked()))
        return real_read()

    def checked_save(fresh):
        seen.append(("summary", ledgers._locked.locked()))
        real_save(fresh)

    monkeypatch.setattr(ledgers, "_read", checked_read)
    monkeypatch.setattr(ledgers, "_save_summary", checked_save)
    ledgers.stats(["a", "b"])

    assert seen == [("read", True), ("summary", True)]


async def test_global_ledger_notices_a_title_change_when_only_the_metadata_size_differs(tmp_path: Path):
    import os

    from zettcode.engine.storage.metadata import SESSION_METADATA_FILE

    root = tmp_path / "sessions"
    ws = tmp_path / "ws"
    ws.mkdir()
    store = SessionStore(root, ws)
    await answer(store, "s1", "r1", "m", spent(100, 10))
    await store.set_title("s1", "A")
    assert GlobalLedgerReader(root).read().sessions[0].title == "A"

    meta = store.session_path("s1").parent / SESSION_METADATA_FILE
    before = meta.stat()
    await store.set_title("s1", "A much longer title")
    os.utime(meta, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert meta.stat().st_size != before.st_size

    assert GlobalLedgerReader(root).read().sessions[0].title == "A much longer title"


async def test_global_ledger_ignores_damaged_index_and_rebuilds(tmp_path: Path):
    root = tmp_path / "sessions"
    ws = tmp_path / "ws"
    ws.mkdir()
    store = SessionStore(root, ws)
    await answer(store, "s1", "r1", "m", spent(300, 30))

    (root / GLOBAL_INDEX_FILE).write_text("{not valid json", encoding="utf-8")

    ledger = GlobalLedgerReader(root).read()
    assert ledger.total.total == 330
    rebuilt = json.loads((root / GLOBAL_INDEX_FILE).read_text(encoding="utf-8"))
    assert rebuilt["version"] == GLOBAL_INDEX_VERSION and len(rebuilt["workspaces"]) == 1


@pytest.mark.parametrize("target", ["index", "rows", "fold", "summary", "global"])
async def test_deeply_nested_damaged_caches_are_ignored(tmp_path: Path, target: str):
    """A cache file nested past JSON's recursion limit is damaged and rebuilt, not a failed read."""
    deep = "[" * 200_000 + "1" + "]" * 200_000
    if target == "global":
        root = tmp_path / "sessions"
        ws = tmp_path / "ws"
        ws.mkdir()
        store = SessionStore(root, ws)
        await answer(store, "s1", "r1", "m", spent(300, 30))
        (root / GLOBAL_INDEX_FILE).write_text(deep, encoding="utf-8")
        ledger = GlobalLedgerReader(root).read()
        assert ledger.total.total == 330
        rebuilt = json.loads((root / GLOBAL_INDEX_FILE).read_text(encoding="utf-8"))
        assert rebuilt["version"] == GLOBAL_INDEX_VERSION and len(rebuilt["workspaces"]) == 1
        return

    await two_sessions(tmp_path)
    ledgers = reader(tmp_path)
    expected = ledgers.read().total
    if target == "index":
        ledgers.index_path.write_text(deep, encoding="utf-8")
        assert reader(tmp_path).read().total == expected
        assert json.loads(ledgers.index_path.read_text(encoding="utf-8"))["version"] == INDEX_VERSION
    elif target == "rows":
        ledgers.fold_path.unlink()  # force the per-session reply cache to be read
        (ledgers.rows_dir / "a.json").write_text(deep, encoding="utf-8")
        assert reader(tmp_path).read().total == expected
    elif target == "fold":
        ledgers.fold_path.write_text(deep, encoding="utf-8")
        assert reader(tmp_path).read().total == expected
    else:
        expected_stats = ledgers.stats(["a"])
        ledgers.summary_path.write_text(deep, encoding="utf-8")
        assert reader(tmp_path).stats(["a"]) == expected_stats


async def test_global_ledger_drops_deleted_workspace_from_results_and_index(tmp_path: Path):
    import shutil

    root = tmp_path / "sessions"
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    store_a = SessionStore(root, ws_a)
    store_b = SessionStore(root, ws_b)
    await answer(store_a, "s1", "r1", "m", spent(1000, 100))
    await answer(store_b, "s2", "r2", "m", spent(500, 50))

    global_reader = GlobalLedgerReader(root)
    assert len(global_reader.read().workspaces) == 2

    shutil.rmtree(find_workspace(root, ws_b))
    after = global_reader.read()
    assert [entry.workspace for entry in after.workspaces] == [str(ws_a.resolve())]
    assert after.total.total == 1100


async def test_global_ledger_concurrent_reads_are_thread_safe(tmp_path: Path):
    import asyncio

    root = tmp_path / "sessions"
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    await answer(SessionStore(root, ws_a), "s1", "r1", "m", spent(1000, 100))
    await answer(SessionStore(root, ws_b), "s2", "r2", "m", spent(500, 50))

    global_reader = GlobalLedgerReader(root)
    results = await asyncio.gather(*(asyncio.to_thread(global_reader.read) for _ in range(8)))
    assert all(result.total.total == 1650 for result in results)
    assert all(len(result.workspaces) == 2 for result in results)


async def test_ledger_and_global_index_track_cache_write_timing_ttft_day_models_and_hours(tmp_path: Path):
    from datetime import timezone

    from zett_agent.extensions.events import MessageTiming

    root = tmp_path / "sessions"
    ws = tmp_path / "proj"
    ws.mkdir()
    store = SessionStore(root, ws)
    usage = ModelUsage(
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=600,
        cache_write_tokens=150,
        reasoning_tokens=50,
        ttft_any_ns=500_000_000,  # 0.5s TTFT
    )
    t0 = datetime(2026, 10, 16, 12, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 10, 16, 12, 0, 2, 500_000, tzinfo=timezone.utc)
    r1 = datetime(2026, 10, 16, 12, 0, 0, 800_000, tzinfo=timezone.utc)
    timing = MessageTiming(
        started_at=t0,
        completed_at=t1,
        duration_ns=2_500_000_000,  # 2.5s total -> 2.0s decode -> 100 tok/s
        reasoning_started_at=t0,
        reasoning_completed_at=r1,
        reasoning_duration_ns=800_000_000,
    )
    await store.append("s1", "r1", UserMessage(content="q"))
    await store.append("s1", "r1", AssistantMessage(content="a", model="claude"), timing=timing, usage=usage)

    ledger = LedgerReader(root, ws).read()
    assert ledger.total.cache_write_tokens == 150
    assert ledger.total.duration_ns == 2_500_000_000
    assert ledger.total.reasoning_duration_ns == 800_000_000
    assert ledger.total.avg_ttft_s == pytest.approx(0.5)
    assert ledger.total.tokens_per_second == pytest.approx(100.0)
    assert len(ledger.day_models) == 1
    assert len(ledger.day_hours) == 1
    (only_day,) = ledger.days
    assert ledger.day_models[only_day]["claude"].total == 1200
    assert sum(ledger.day_hours[only_day].values()) == 1200
    (only_session,) = ledger.sessions
    assert only_session.days[only_day].total == 1200
    assert only_session.day_models[only_day]["claude"].total == 1200

    # Round-trip through global_usage.json in a brand-new GlobalLedgerReader.
    first = GlobalLedgerReader(root).read()
    second = GlobalLedgerReader(root).read()
    for g in (first, second):
        assert g.total.cache_write_tokens == 150
        assert g.total.avg_ttft_s == pytest.approx(0.5)
        assert g.total.tokens_per_second == pytest.approx(100.0)
        assert g.day_models[only_day]["claude"].total == 1200
        assert g.day_workspaces[only_day][str(ws.resolve())].total == 1200
        assert sum(g.day_hours[only_day].values()) == 1200
        assert g.workspaces[0].days[only_day].total == 1200
        assert g.workspaces[0].model_tallies["claude"].total == 1200
        assert g.sessions[0].days[only_day].total == 1200
        assert g.sessions[0].day_models[only_day]["claude"].total == 1200


async def test_mutating_a_returned_global_ledger_does_not_change_the_cache(tmp_path: Path):
    root = tmp_path / "sessions"
    ws = tmp_path / "ws"
    ws.mkdir()
    store = SessionStore(root, ws)
    await answer(store, "s1", "r1", "m", spent(100, 10))
    reader = GlobalLedgerReader(root)
    first = reader.read()
    first.total.requests = 999
    first.models.clear()
    first.sessions[0].tally.input_tokens = 0
    first.sessions[0].days.clear()
    first.sessions[0].day_models.clear()
    first.workspaces[0].model_tallies.clear()

    second = reader.read()

    assert second.total.requests == 1 and second.total.input_tokens == 100
    assert set(second.models) == {"m"}
    assert second.sessions[0].tally.input_tokens == 100
    assert second.sessions[0].days
    assert second.sessions[0].day_models
    assert "m" in second.workspaces[0].model_tallies
