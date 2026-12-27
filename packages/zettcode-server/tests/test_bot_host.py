"""The server hosts the Bot conversations it holds open: the dispatch client, and ordinary incoming replies."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from test_bots_api import _init_git_repo

from server_fakes import FakeClient
from zettcode.sdk.bot_runner import (
    BotCoordinator,
    get_default_coordinator,
    reset_default_coordinator,
    set_default_coordinator,
)
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.types import DaemonInfo, IncomingMessage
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
    joined: list[tuple[object, bool]] = []

    async def _join_sessions(on_message, *, direct: bool = False) -> bool:
        joined.append((on_message, direct))
        return True

    session = SimpleNamespace(mode=MODE_BOT, bot_id="rel", locked=False)
    client = SimpleNamespace(session=session, join_sessions=_join_sessions)
    await runner._join(SimpleNamespace(client=client))
    assert len(joined) == 1
    assert joined[0][1] is True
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
        # ``runner.bots`` was never read: raising the client bound the coordinator's host hook itself.
        assert coordinator.hosted(bot) is True
        assert coordinator._hosting_client(bot) is client
        assert runner.bots is coordinator
        await runner.close()
    finally:
        reset_default_coordinator()
        await coordinator.aclose()


async def test_start_binds_the_process_coordinator_without_reading_the_bots_property(tmp_path: Path):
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
        # The Bot orchestrator extension resolves the process-shared coordinator while the client is built; the
        # runner must have bound it before any request reaches ``/bots`` or reads ``runner.bots``.
        assert coordinator._bot_client is not None
        client.session.set_mode(MODE_BOT, bot_id="rel")
        bot = coordinator.create_bot("Release", tmp_path, bot_id="rel", session_id=client.session.id)
        assert coordinator.hosted(bot) is True
        assert coordinator._hosting_client(bot) is client
        await runner.close()
    finally:
        reset_default_coordinator()
        await coordinator.aclose()


async def test_dispatch_through_the_host_bound_at_start_reaches_the_bot_session_client(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    client = FakeClient()
    spawned: list[str] = []

    async def fake_spawn(workspace: Path, **kwargs) -> DaemonInfo:
        spawned.append(str(workspace))
        return DaemonInfo(
            session_id="daemon-1",
            workspace=str(workspace),
            status="working",
            name=str(kwargs.get("name", "")),
            permission=str(kwargs.get("permission", "full")),
        )

    async def fake_stop(session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del session_id, force, keep
        return "stopped"

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: [],
    )
    runner = Runner(Settings(workspace=repo, token=None), lambda: client)
    set_default_coordinator(coordinator)
    try:
        await runner.start()
        client.session.set_mode(MODE_BOT, bot_id="rel")
        bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id=client.session.id)
        # A server-hosted Bot session dispatches through the client this server opened, without any /bots request.
        task = await coordinator.dispatch_task(bot.bot_id, "Build", "Build it")
        assert task.daemon_session_id == "daemon-1"
        assert spawned == [str(task.worktree_path)]
        assert len(client.sent) == 1
        assert client.sent[0][0] == "daemon-1"
        assert client.sent_direct == [True]
        await runner.close()
    finally:
        reset_default_coordinator()
        await coordinator.aclose()


async def test_the_built_client_sees_the_injected_coordinator_not_the_process_default(tmp_path: Path):
    injected = BotCoordinator(
        registry=BotRegistry(tmp_path / "injected-bots.json"), tasks=BotTaskStore(tmp_path / "injected")
    )
    process_default = BotCoordinator(
        registry=BotRegistry(tmp_path / "default-bots.json"), tasks=BotTaskStore(tmp_path / "default")
    )
    client = FakeClient()
    seen: list[BotCoordinator] = []

    def factory() -> FakeClient:
        # What a Bot plugin extension does while the client activates: resolve the process coordinator.
        seen.append(get_default_coordinator())
        return client

    runner = Runner(Settings(workspace=tmp_path, token=None), factory, bot_coordinator=injected)
    set_default_coordinator(process_default)
    try:
        await runner.start()
        assert seen == [injected], "the client is built under the runner's coordinator override"
        # An injected coordinator keeps its own host hooks; the process default is not bound by this runner.
        assert injected._bot_client is None
        assert process_default._bot_client is None
        assert runner.bots is injected
        await runner.close()
    finally:
        reset_default_coordinator()
        await injected.aclose()
        await process_default.aclose()


async def test_start_creates_and_binds_the_process_coordinator_when_none_exists(tmp_path: Path):
    reset_default_coordinator()
    runner = Runner(Settings(workspace=tmp_path, token=None), lambda: FakeClient())
    try:
        await runner.start()
        coordinator = get_default_coordinator()
        assert runner.bots is coordinator
        assert coordinator._bot_client is not None
        await runner.close()
    finally:
        reset_default_coordinator()


async def test_direct_broker_message_on_hosted_bot_slot_runs_prompt_and_sends_back(tmp_path: Path):
    import asyncio

    import pytest

    from zettcode.sdk.types import DIRECT_FAILED, Image, IncomingMessage

    client = FakeClient()
    client.session.set_mode(MODE_BOT, bot_id="rel")
    sent_back: list[tuple[IncomingMessage, str]] = []
    prompt_calls: list[tuple[str, tuple[Image, ...]]] = []
    orig_prompt = client.prompt

    def _recording_prompt(text: str, *, images=(), **kwargs):
        prompt_calls.append((text, tuple(images)))
        return orig_prompt(text, images=images, **kwargs)

    async def _send_back(message: IncomingMessage, text: str) -> None:
        sent_back.append((message, text))

    client.prompt = _recording_prompt  # type: ignore[method-assign]
    client.send_back = _send_back  # type: ignore[attr-defined]
    runner = Runner(Settings(workspace=tmp_path, token=None), lambda: client)
    try:
        await runner.start()
        incoming = IncomingMessage(
            sender_id="im-hub-1",
            sender="im-hub",
            text="[Telegram from @alice]\nping",
            via="user",
            direct=True,
            images=(Image(data=b"\x89PNG", media_type="image/png"),),
        )
        # Without an active inbox subscriber (no ZettCode host listening), direct messages are refused.
        refused_no_host = runner.received(incoming)
        assert refused_no_host.accepted is False
        assert "no active ZettCode host" in refused_no_host.reason

        # With an active inbox subscriber, the Bot slot accepts and answers via send_back.
        runner._inbox_subscribers.add(asyncio.Queue())
        receipt = runner.received(incoming)
        assert receipt.accepted is True
        waiting = runner.waiting_entries(all_slots=True)
        assert len(waiting) == 1
        msg_id = waiting[0][1].id
        frames = [frame async for frame in runner.stream_message(msg_id)]
        assert any(name == "result" for name, _ in frames)
        assert len(prompt_calls) == 1
        assert prompt_calls[0][0] == "[Telegram from @alice]\nping"
        assert len(prompt_calls[0][1]) == 1 and prompt_calls[0][1][0].data == b"\x89PNG"
        assert len(sent_back) == 1 and sent_back[0][0] == incoming

        # Image-only direct message (empty text) also works cleanly without ValidationError.
        img_only = IncomingMessage(
            sender_id="im-hub-1",
            sender="im-hub",
            text="",
            via="user",
            direct=True,
            images=(Image(data=b"\x89PNG", media_type="image/png"),),
        )
        assert runner.received(img_only).accepted is True
        img_msg_id = runner.waiting_entries(all_slots=True)[0][1].id
        img_frames = [frame async for frame in runner.stream_message(img_msg_id)]
        assert any(name == "result" for name, _ in img_frames)
        assert len(sent_back) == 2 and sent_back[1][0] == img_only

        # Failure during prompt reports DIRECT_FAILED via send_back instead of generic unfinished.
        def _boom(text: str, *, images=(), **kwargs):
            del text, images, kwargs
            raise RuntimeError("model does not take images")

        client.prompt = _boom  # type: ignore[method-assign]
        receipt2 = runner.received(incoming)
        assert receipt2.accepted is True
        msg_id2 = runner.waiting_entries(all_slots=True)[0][1].id
        with pytest.raises(RuntimeError, match="model does not take images"):
            _ = [frame async for frame in runner.stream_message(msg_id2)]
        assert len(sent_back) == 3
        assert sent_back[2][1].startswith(DIRECT_FAILED)
        assert "model does not take images" in sent_back[2][1]

        # Non-Bot general session refuses direct messages even with a subscriber attached.
        client.session.set_mode("general", bot_id=None)
        refused_general = runner.received(incoming)
        assert refused_general.accepted is False
        assert "only accepted by Bot sessions" in refused_general.reason
    finally:
        await runner.close()


async def test_server_hosted_bot_session_renames_its_persisted_title_through_coordinator(tmp_path: Path):
    """A server-hosted Bot session persists its own conversation title via BotCoordinator.set_bot_session_title."""
    from zettcode.config import ModelConfig
    from zettcode.sdk.client import Client

    repo = tmp_path / "repo"
    repo.mkdir()
    store_root = tmp_path / "store"
    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
    )

    def make_client() -> Client:
        return Client(
            workspace=repo,
            models=(ModelConfig(model="m", token="t"),),
            store=store_root,
            plugins_file=tmp_path / "plugins.json",
            plugins_dir=tmp_path / "plugins",
            harness_dir=tmp_path / "harness",
            update_file=tmp_path / "update.json",
            themes_dir=tmp_path / "themes",
            sessions_enabled=False,
            update_enabled=False,
        )

    runner = Runner(Settings(workspace=repo, token=None), make_client)
    set_default_coordinator(coordinator)
    try:
        await runner.start()
        slot = runner._slot_for(None)
        assert slot is not None
        sid = slot.client.session.id
        slot.client._agent.runtime.use_mode(MODE_BOT, bot_id="rel")
        bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id=sid)

        prev, stored = await coordinator.set_bot_session_title(
            bot.bot_id,
            "Release v0.7.1 checklist",
            expected_session_id=sid,
        )
        assert prev is None
        assert stored == "Release v0.7.1 checklist"
        assert slot.client.session.title == "Release v0.7.1 checklist"
        # Authoritative persisted session list reflects the new title immediately without manual refresh.
        listed = await slot.client.sessions.list()
        by_id = {item.id: item for item in listed}
        assert by_id[sid].title == "Release v0.7.1 checklist"
        await runner.close()
    finally:
        reset_default_coordinator()
        await coordinator.aclose()
