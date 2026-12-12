"""Hub's read-only native usage lookup does not open, migrate, or repair a conversation."""

from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from sdk_helpers import config_for
from zettcode.engine.storage.layout import OWNER_FILE, legacy_workspace_key, workspace_key
from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, SessionMetadata
from zettcode.engine.storage.records import STORE_FILE
from zettcode.engine.storage.store import SessionStore
from zettcode.sdk import Client
from zettcode.wire import SessionCache

SID = "0195a2be-9ea0-7001-8000-abcdef000001"
OTHER = "0195a2be-9ea0-7001-8000-abcdef000002"


def indexed(folder, sid=SID, *, stored_id=None, cache=None):
    now = datetime.now(timezone.utc)
    session = folder / sid
    session.mkdir(parents=True)
    # This is deliberately not a readable transcript, although it exists and gives a file stamp.
    conversation = session / STORE_FILE
    conversation.write_text("not a conversation header", encoding="utf-8")
    metadata = session / SESSION_METADATA_FILE
    metadata.write_text(
        SessionMetadata(
            session_id=stored_id or sid,
            created_at=now,
            updated_at=now,
            model="m",
            context_tokens=8000,
            context_window=16000,
            cache_hit_rate=0.99,
            session_cache=cache,
        ).model_dump_json(),
        encoding="utf-8",
    )
    os.utime(conversation, (10, 10))
    os.utime(metadata, (20, 20))
    return session


async def test_saved_usage_requires_exact_native_workspace_and_session_id_without_repair(tmp_path, monkeypatch):
    from zettcode.engine.storage import metadata

    config = config_for(tmp_path)
    # These two workspaces have the same readable key. Do not claim an ownerless directory or follow the other owner.
    anchor = Path(tmp_path.anchor)
    owned = anchor / "zettcode-test-a-b" / "c"
    collision = anchor / "zettcode-test-a" / "b-c"
    missing_owner = tmp_path / "no-owner"
    bad_id = tmp_path / "bad-id"
    legacy = tmp_path / "legacy"
    assert workspace_key(owned) == workspace_key(collision)
    folder = config.store / workspace_key(owned)
    cache = SessionCache(400, 800, 1, 1, True)
    indexed(folder, cache=cache)
    (folder / OWNER_FILE).write_text(str(owned), encoding="utf-8")
    indexed(config.store / workspace_key(missing_owner))
    wrong_folder = config.store / workspace_key(bad_id)
    indexed(wrong_folder, stored_id=OTHER)
    (wrong_folder / OWNER_FILE).write_text(str(bad_id), encoding="utf-8")
    legacy_folder = config.store / legacy_workspace_key(legacy)
    indexed(legacy_folder)
    targets = (
        (str(owned), SID),
        (str(collision), SID),
        (str(missing_owner), SID),
        (str(bad_id), SID),
        (str(legacy), SID),
        (str(owned), SID[:8]),
        ("relative", SID),
    )

    async with Client(config=config) as client:

        def forbidden(*args, **kwargs):
            raise AssertionError("read-only usage opened or repaired a conversation")

        monkeypatch.setattr(SessionStore, "_header", forbidden)
        monkeypatch.setattr(SessionStore, "_legacy_rows", forbidden)
        monkeypatch.setattr(metadata, "write_session_metadata", forbidden)
        real_read = metadata.read_saved_metadata
        event_loop_thread = threading.get_ident()

        def read(folder, sid):
            assert threading.get_ident() != event_loop_thread
            return real_read(folder, sid)

        monkeypatch.setattr(metadata, "read_saved_metadata", read)
        result = await client.sessions.saved_usage(targets)
        assert set(result) == {targets[0], targets[4]}
        # The file holds a cumulative tally (and a legacy last-call rate); the CTX lookup carries neither.
        assert cache is not None and not hasattr(result[targets[0]], "session_cache")
        assert not hasattr(result[targets[4]], "session_cache"), "the last-call rate is not part of this lookup"
        assert result[targets[0]].context_tokens == 8000 and not result[targets[0]].context_outdated
        os.utime(folder / SID / STORE_FILE, (30, 30))
        stale = (await client.sessions.saved_usage(targets[:1]))[targets[0]]
        assert stale.context_outdated
    assert not (config.store / workspace_key(legacy)).exists(), "the legacy directory was not migrated"
    assert not (config.store / workspace_key(missing_owner) / OWNER_FILE).exists()


async def test_metadata_only_listing_skips_missing_index_without_opening_or_repairing_history(tmp_path, monkeypatch):
    async with Client(config=config_for(tmp_path)) as client:
        store = client._agent.runtime.persistence
        legacy = store.session_dir(SID)
        legacy.mkdir(parents=True)
        (legacy / STORE_FILE).write_text("not a conversation header", encoding="utf-8")
        indexed(store.workspace_dir, OTHER)

        def forbidden(*args, **kwargs):
            raise AssertionError("read-only listing looked for legacy metadata")

        monkeypatch.setattr(store, "_header", forbidden)
        monkeypatch.setattr(store, "_legacy_rows", forbidden)
        assert [row.id for row in await client.sessions.list(repair=False)] == [OTHER]
        assert not (legacy / SESSION_METADATA_FILE).exists()
