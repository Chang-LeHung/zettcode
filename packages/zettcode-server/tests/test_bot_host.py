"""The server hosts the Bot conversations it holds open: the dispatch client, and ordinary incoming replies."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from server_fakes import FakeClient
from zettcode.sdk.bot_runner import BotCoordinator, reset_default_coordinator, set_default_coordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.types import IncomingMessage
from zettcode.sdk.worktrees import WorktreeManager
from zettcode.server.runner import Runner
from zettcode.server.settings import Settings
from zettcode.session_mode import MODE_BOT, MODE_GENERAL


def _runner(tmp_path: Path, **kwargs) -> Runner:
    return Runner(Settings(workspace=tmp_path, token=None), lambda: FakeClient(), **kwargs)


def _slot(
    session_id: str,
    *,
    locked: bool = False,
    mode: str = MODE_BOT,
    bot_id: str | None = "bot-1",
) -> SimpleNamespace:
    return SimpleNamespace(
        client=SimpleNamespace(session=SimpleNamespace(id=session_id, locked=locked, mode=mode, bot_id=bot_id))
    )


def test_the_bot_slot_is_the_open_conversation_and_nothing_else(tmp_path: Path, monkeypatch):
    runner = _runner(tmp_path)
    monkeypatch.setattr(
        runner, "_slot_for", lambda session_id=None: _slot("sess-1") if session_id == "sess-1" else None
    )

    assert runner._bot_session_client("sess-1", "bot-1") is not None
    assert runner._bot_session_client(None, "bot-1") is None
    assert runner._bot_session_client("sess-2", "bot-1") is None


def test_the_bot_slot_rejects_a_session_owned_by_another_bot(tmp_path: Path, monkeypatch):
    runner = _runner(tmp_path)
    slot = _slot("sess-1", bot_id="other-bot")
    monkeypatch.setattr(runner, "_slot_for", lambda session_id=None: slot if session_id == "sess-1" else None)

    assert runner._bot_session_client("sess-1", "bot-1") is None


def test_the_bot_slot_rejects_a_general_mode_session(tmp_path: Path, monkeypatch):
    runner = _runner(tmp_path)
    slot = _slot("sess-1", mode=MODE_GENERAL, bot_id="bot-1")
    monkeypatch.setattr(runner, "_slot_for", lambda session_id=None: slot if session_id == "sess-1" else None)

    assert runner._bot_session_client("sess-1", "bot-1") is None


def test_the_bot_slot_rejects_a_locked_session(tmp_path: Path, monkeypatch):
    runner = _runner(tmp_path)
    slot = _slot("sess-1", locked=True)
    monkeypatch.setattr(runner, "_slot_for", lambda session_id=None: slot if session_id == "sess-1" else None)

    assert runner._bot_session_client("sess-1", "bot-1") is None


async def test_a_bot_conversation_joins_the_broker_without_reconciling(tmp_path: Path):
    runner = Runner(Settings(workspace=tmp_path, token=None))
    joined: list[object] = []

    async def _join_sessions(on_message) -> bool:
        joined.append(on_message)
        return True

    session = SimpleNamespace(mode=MODE_BOT, bot_id="rel", locked=False)
    client = SimpleNamespace(session=session, join_sessions=_join_sessions)
    await runner._join(SimpleNamespace(client=client))
    assert len(joined) == 1
    assert not hasattr(runner, "_prime_workers")
    assert not hasattr(runner, "_resume_bot")
    assert not hasattr(runner, "_bot_bg_tasks")


async def test_a_worker_reply_arrives_at_the_bot_session_as_an_ordinary_message(tmp_path: Path):
    client = FakeClient()
    runner = Runner(Settings(workspace=tmp_path, token=None), lambda: client)
    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
    )
    bot = coordinator.create_bot("WorkerHost", tmp_path, bot_id="hosted", session_id="session-1")
    task = coordinator.tasks.create_task(bot.bot_id, "Task", "Do it", task_id="t1", daemon_session_id="daemon-1")
    set_default_coordinator(coordinator)
    try:
        await runner.start()
        client.session.set_mode(MODE_BOT, bot_id="hosted")
        receipt = runner.received(IncomingMessage(sender_id="daemon-1", sender="worker", text="Implemented it"))
        assert receipt.accepted and receipt.disposition == "queued"
        assert [(item.message.sender_id, item.message.text) for _sid, item in runner.waiting_entries()] == [
            ("daemon-1", "Implemented it")
        ]
        # The program no longer consumes the reply as a worker result: the record is exactly as the Bot left it.
        assert coordinator.get_task(bot.bot_id, task.task_id) == task
        await runner.close()
    finally:
        reset_default_coordinator()
        await coordinator.aclose()


def test_the_runner_binds_only_the_bot_client_hook_to_the_coordinator_it_creates(tmp_path: Path):
    injected = BotCoordinator(registry=BotRegistry(tmp_path / "a.json"), tasks=BotTaskStore(tmp_path / "a"))
    runner = _runner(tmp_path, bot_coordinator=injected)
    assert runner.bots is injected
    assert injected._bot_client is None

    created = BotCoordinator(registry=BotRegistry(tmp_path / "b.json"), tasks=BotTaskStore(tmp_path / "b"))
    set_default_coordinator(created)
    try:
        assert _runner(tmp_path).bots is created
        assert created._bot_client is not None
        # There is no wakeup notifier: a worker replies with an ordinary message to the Bot session.
        assert not hasattr(created, "_custom_notify")
        assert not hasattr(Runner, "_deliver_bot_wakeup")
    finally:
        reset_default_coordinator()


async def test_the_bound_host_dispatches_through_the_open_bot_conversation(tmp_path: Path):
    client = FakeClient()
    runner = Runner(Settings(workspace=tmp_path, token=None), lambda: client)
    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
    )
    set_default_coordinator(coordinator)
    try:
        await runner.start()
        client.session.set_mode(MODE_BOT, bot_id="rel")
        bot = coordinator.create_bot("Release", tmp_path, bot_id="rel", session_id="session-1")
        assert runner.bots is coordinator
        assert coordinator.hosted(bot) is True
        assert coordinator._hosting_client(bot) is client
        await runner.close()
    finally:
        reset_default_coordinator()
        await coordinator.aclose()
