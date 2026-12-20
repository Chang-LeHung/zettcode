"""SDK tests for session operating modes, Bot IDs, and BotRole discovery."""

from __future__ import annotations

from pathlib import Path

import pytest

import zettcode.sdk as zc
from sdk_helpers import ScriptedModel, config_for, wire
from zettcode.session_mode import MODE_BOT, MODE_GENERAL


async def test_sdk_sessions_preserve_mode_and_bot_id_across_new_list_read_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire(monkeypatch, ScriptedModel("planned"))
    async with zc.Client(config=config_for(tmp_path)) as client:
        assert client.session.mode == MODE_GENERAL
        assert client.session.bot_id is None
        assert isinstance(client.bot_roles, tuple)

        bot_session = client.sessions.new(mode=MODE_BOT, bot_id="bot-architect")
        assert bot_session.mode == MODE_BOT
        assert bot_session.bot_id == "bot-architect"
        await bot_session.prompt("draft a plan")

        stored = await client.sessions.read(bot_session.id)
        assert stored.mode == MODE_BOT
        assert stored.bot_id == "bot-architect"

        listed = await client.sessions.list(limit=10)
        by_id = {item.id: item for item in listed}
        assert by_id[bot_session.id].mode == MODE_BOT
        assert by_id[bot_session.id].bot_id == "bot-architect"

        # Switching to a fresh general session resets mode; reopening restores bot mode.
        general_session = client.sessions.new()
        assert general_session.mode == MODE_GENERAL
        assert general_session.bot_id is None

        reopened = await client.sessions.open(bot_session.id)
        assert reopened.mode == MODE_BOT
        assert reopened.bot_id == "bot-architect"

        # Explicit mode mutation works and persists.
        reopened.set_mode(MODE_GENERAL)
        assert reopened.mode == MODE_GENERAL
        assert reopened.bot_id is None
        assert (await client.sessions.read(bot_session.id)).mode == MODE_GENERAL


async def test_sdk_non_current_set_mode_enforces_lock_and_open_refreshes_external_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zettcode.sdk.errors import SessionLockedError

    wire(monkeypatch, ScriptedModel("first", "second"))
    cfg = config_for(tmp_path)
    async with zc.Client(config=cfg) as client_a, zc.Client(config=cfg) as client_b:
        s1 = client_a.sessions.new()
        await s1.prompt("hello")
        # client_a switches away from s1, releasing s1's lock; client_b opens and holds s1.
        client_a.sessions.new()
        s1_in_b = await client_b.sessions.open(s1.id)
        assert not s1_in_b.locked

        # client_a must NOT overwrite s1's mode while client_b holds its lock.
        with pytest.raises(SessionLockedError):
            s1.set_mode(MODE_BOT, bot_id="bot-locked")

        # client_b mutates s1's mode and releases its lock by switching away.
        s1_in_b.set_mode(MODE_BOT, bot_id="bot-from-b")
        client_b.sessions.new()

        # Reopening s1 in client_a must pick up the fresh on-disk mode instead of stale cache.
        reopened_a = await client_a.sessions.open(s1.id)
        assert reopened_a.mode == MODE_BOT
        assert reopened_a.bot_id == "bot-from-b"

        # Once unlocked, non-current set_mode succeeds cleanly too.
        client_a.sessions.new()
        s1.set_mode(MODE_BOT, bot_id="bot-off-current")
        assert s1.bot_id == "bot-off-current"

        # A read-only locked current session reflects external set_mode writes even before retake().
        owner_a = await client_a.sessions.open(s1.id)
        assert not owner_a.locked
        reader_b = await client_b.sessions.open(s1.id)
        assert reader_b.current and reader_b.locked
        assert reader_b.bot_id == "bot-off-current"

        owner_a.set_mode(MODE_BOT, bot_id="bot-live-update")
        assert reader_b.mode == MODE_BOT
        assert reader_b.bot_id == "bot-live-update"

        # After owner_a releases the lock, retake() refreshes reader_b's adopted state too.
        client_a.sessions.new()
        assert reader_b.retake() is True
        assert not reader_b.locked
        assert reader_b.mode == MODE_BOT
        assert reader_b.bot_id == "bot-live-update"
