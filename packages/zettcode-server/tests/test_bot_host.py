"""The server hosts the Bot conversations it holds open: dispatch client, wakeup delivery, and resume on join."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from server_fakes import WHEN, FakeClient
from zettcode.sdk.bot_runner import (
    BOT_WAKEUP_SENDER_ID,
    BotCoordinator,
    reset_default_coordinator,
    set_default_coordinator,
)
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.types import DaemonInfo, IncomingMessage, Receipt, SessionInfo
from zettcode.sdk.worktrees import WorktreeInfo, WorktreeManager
from zettcode.server.runner import Runner, Slot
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


async def test_a_wakeup_is_handed_to_the_bot_conversation_as_a_message(tmp_path: Path, monkeypatch):
    runner = _runner(tmp_path)
    slot = _slot("sess-1")
    monkeypatch.setattr(runner, "_slot_for", lambda session_id=None: slot if session_id == "sess-1" else None)
    taken: list[tuple[object, object]] = []

    def _received(target: object, message: object) -> Receipt:
        taken.append((target, message))
        return Receipt(True, disposition="queued")

    monkeypatch.setattr(runner, "_received", _received)
    await runner._deliver_bot_wakeup(SimpleNamespace(session_id="sess-1", bot_id="bot-1"), "wake")
    assert len(taken) == 1 and taken[0][0] is slot
    assert taken[0][1].text == "wake" and taken[0][1].sender_id == BOT_WAKEUP_SENDER_ID

    with pytest.raises(RuntimeError):
        await runner._deliver_bot_wakeup(SimpleNamespace(session_id="sess-2", bot_id="bot-1"), "wake")


@pytest.mark.parametrize(
    ("mode", "owner"),
    [(MODE_GENERAL, "bot-1"), (MODE_BOT, "other-bot")],
)
async def test_a_wakeup_is_refused_when_the_open_session_is_not_the_bots(
    tmp_path: Path, monkeypatch, mode: str, owner: str
):
    runner = _runner(tmp_path)
    slot = _slot("sess-1", mode=mode, bot_id=owner)
    monkeypatch.setattr(runner, "_slot_for", lambda session_id=None: slot if session_id == "sess-1" else None)
    taken: list[object] = []

    def _received(target: object, message: object) -> Receipt:
        taken.append((target, message))
        return Receipt(True, disposition="queued")

    monkeypatch.setattr(runner, "_received", _received)
    with pytest.raises(RuntimeError):
        await runner._deliver_bot_wakeup(SimpleNamespace(session_id="sess-1", bot_id="bot-1"), "wake")
    assert taken == []


async def test_a_bot_conversation_that_joins_resumes_its_bot(tmp_path: Path, monkeypatch):
    # No stand-in factory: `_join` returns before the broker when one is set, which is the behaviour under test.
    runner = Runner(Settings(workspace=tmp_path, token=None))
    resumed: list[str] = []

    async def _resume(bot_id: str) -> None:
        resumed.append(bot_id)

    monkeypatch.setattr(runner, "_resume_bot", _resume)

    async def _join_sessions(_on_message) -> bool:
        return True

    for mode, bot_id, expected in (
        (MODE_BOT, "rel", ["rel"]),
        (MODE_GENERAL, None, ["rel"]),
    ):
        session = SimpleNamespace(mode=mode, bot_id=bot_id, locked=False)
        client = SimpleNamespace(session=session, join_sessions=_join_sessions)
        await runner._join(SimpleNamespace(client=client))
        await asyncio.sleep(0)
        assert resumed == expected


async def test_opening_a_stored_bot_conversation_after_start_resumes_its_bot(tmp_path: Path, monkeypatch):
    client = FakeClient()
    client.sessions.stored.append(
        SessionInfo("bot-session", "Bot conversation", WHEN, WHEN, mode=MODE_BOT, bot_id="bot-1")
    )
    runner = Runner(Settings(workspace=tmp_path, token=None), lambda: client)
    resumed: list[str] = []

    async def _resume(bot_id: str) -> None:
        resumed.append(bot_id)

    monkeypatch.setattr(runner, "_resume_bot", _resume)
    await runner.start()
    await runner.open_session("bot-session")
    await asyncio.sleep(0)
    assert resumed == ["bot-1"]


async def test_switching_a_conversation_into_bot_mode_resumes_its_bot(tmp_path: Path, monkeypatch):
    runner = _runner(tmp_path)
    await runner.start()
    resumed: list[str] = []

    async def _resume(bot_id: str) -> None:
        resumed.append(bot_id)

    monkeypatch.setattr(runner, "_resume_bot", _resume)
    await runner.set_session_mode("session-1", MODE_BOT, bot_id="bot-1")
    await asyncio.sleep(0)
    assert resumed == ["bot-1"]

    await runner.set_session_mode("session-1", MODE_GENERAL)
    await asyncio.sleep(0)
    assert resumed == ["bot-1"]


async def test_a_worker_reply_at_join_is_consumed_after_restart(tmp_path: Path, monkeypatch):
    async def _stop(_session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        return "stopped"

    workers = [DaemonInfo(session_id="daemon-1", workspace=str(tmp_path), status="working", name="bot-restart-t1")]
    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        list_workers=lambda: list(workers),
        stop_worker=_stop,
    )
    bot = coordinator.create_bot("Restarted", tmp_path, bot_id="restart", session_id="bot-sess")
    coordinator.tasks.enqueue(bot.bot_id, "Task", "Do it", task_id="t1", bot_generation=bot.generation)
    coordinator.tasks.mark_running(
        bot.bot_id,
        "t1",
        worktree_path=tmp_path / "worktree",
        branch="bot/restart/t1",
        daemon_session_id="daemon-1",
    )
    set_default_coordinator(coordinator)
    try:
        runner = Runner(Settings(workspace=tmp_path, token=None))

        async def _no_resume(_bot_id: str) -> None:
            return None

        monkeypatch.setattr(runner, "_resume_bot", _no_resume)
        seen_at_join: list[bool] = []
        receipts: list[Receipt] = []

        async def _join_sessions(on_message) -> bool:
            seen_at_join.append(coordinator.is_known_active_worker("daemon-1"))
            receipts.append(on_message(IncomingMessage(sender_id="daemon-1", sender="worker", text="Implemented it")))
            return True

        client = SimpleNamespace(
            session=SimpleNamespace(id="bot-sess", mode=MODE_BOT, bot_id="restart", locked=False),
            join_sessions=_join_sessions,
        )
        slot = Slot(client)
        runner._slot = slot
        await runner._join(slot)

        assert seen_at_join == [True]
        assert len(receipts) == 1 and receipts[0].accepted and receipts[0].disposition == "consumed"
        for _ in range(200):
            if not runner._bot_bg_tasks:
                break
            await asyncio.sleep(0.01)
        assert not runner._bot_bg_tasks
        assert coordinator.get_task(bot.bot_id, "t1").status == "completed"
    finally:
        reset_default_coordinator()
        await coordinator.aclose()


def test_the_runner_binds_host_hooks_only_to_the_coordinator_it_creates(tmp_path: Path):
    injected = BotCoordinator(registry=BotRegistry(tmp_path / "a.json"), tasks=BotTaskStore(tmp_path / "a"))
    runner = _runner(tmp_path, bot_coordinator=injected)
    assert runner.bots is injected
    assert injected._bot_client is None and injected._custom_notify is None

    created = BotCoordinator(registry=BotRegistry(tmp_path / "b.json"), tasks=BotTaskStore(tmp_path / "b"))
    set_default_coordinator(created)
    try:
        assert _runner(tmp_path).bots is created
        assert created._bot_client is not None and created._custom_notify is not None
    finally:
        reset_default_coordinator()


async def test_a_queued_task_waits_for_the_bot_conversation_to_join(tmp_path: Path):
    launched: list[str] = []
    dispatched: list[str] = []
    joined = [False]

    async def _spawn(workspace: Path, **_kwargs: object) -> DaemonInfo:
        info = DaemonInfo(session_id="daemon-1", workspace=str(workspace), status="working")
        launched.append(info.session_id)
        return info

    async def _dispatch(daemon_session_id: str, _bot_session_id: str | None, _prompt: str) -> None:
        assert joined[0], "nothing is dispatched before the conversation has joined the broker"
        dispatched.append(daemon_session_id)

    class _Worktrees:
        async def create(self, bot_id: str, task_id: str, workspace: Path, **kwargs: object) -> WorktreeInfo:
            del kwargs
            path = tmp_path / "worktrees" / bot_id / task_id
            path.mkdir(parents=True, exist_ok=True)
            return WorktreeInfo(path=path, branch=f"bot/{bot_id}/{task_id}", base_ref="main", repo_root=workspace)

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=_Worktrees(),  # type: ignore[arg-type]
        spawn_worker=_spawn,
        list_workers=lambda: [],
        stop_worker=lambda *_a, **_k: asyncio.sleep(0),
        dispatch_prompt=_dispatch,
    )
    bot = coordinator.create_bot("Joining", tmp_path, bot_id="joining", session_id="bot-sess")
    coordinator.tasks.enqueue(bot.bot_id, "Queued", "Do it", task_id="t1", bot_generation=bot.generation)
    set_default_coordinator(coordinator)
    try:
        runner = Runner(Settings(workspace=tmp_path, token=None))

        async def _join_sessions(_on_message: object) -> bool:
            joined[0] = True
            return True

        client = SimpleNamespace(
            session=SimpleNamespace(id="bot-sess", mode=MODE_BOT, bot_id="joining", locked=False),
            join_sessions=_join_sessions,
        )
        slot = Slot(client)
        runner._slot = slot
        await runner._join(slot)
        assert launched == [] and dispatched == [], "a line that is not up yet launches nothing"
        for _ in range(200):
            if not runner._bot_bg_tasks:
                break
            await asyncio.sleep(0.01)
        assert launched == ["daemon-1"] and dispatched == ["daemon-1"], "the resume after the join starts what waited"
    finally:
        reset_default_coordinator()
        await coordinator.aclose()


async def test_a_worker_reply_right_after_opening_a_stored_bot_is_consumed(tmp_path: Path, monkeypatch):
    async def _stop(_session_id: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        return "stopped"

    workers = [DaemonInfo(session_id="daemon-1", workspace=str(tmp_path), status="working", name="bot-opened-t1")]
    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        list_workers=lambda: list(workers),
        stop_worker=_stop,
    )
    bot = coordinator.create_bot("Opened", tmp_path, bot_id="opened", session_id="bot-session")
    coordinator.tasks.enqueue(bot.bot_id, "Task", "Do it", task_id="t1", bot_generation=bot.generation)
    coordinator.tasks.mark_running(
        bot.bot_id, "t1", worktree_path=tmp_path / "worktree", branch="bot/opened/t1", daemon_session_id="daemon-1"
    )
    client = FakeClient()
    client.sessions.stored.append(
        SessionInfo("bot-session", "Bot conversation", WHEN, WHEN, mode=MODE_BOT, bot_id="opened")
    )
    set_default_coordinator(coordinator)
    try:
        runner = Runner(Settings(workspace=tmp_path, token=None), lambda: client)

        async def _no_resume(_bot_id: str) -> None:
            return None

        monkeypatch.setattr(runner, "_resume_bot", _no_resume)
        await runner.start()
        await runner.open_session("bot-session")

        # No background task has run yet: the reply is recognised from the cache primed while the Bot was opened.
        receipt = runner._received(
            runner.slot, IncomingMessage(sender_id="daemon-1", sender="worker", text="Implemented it")
        )
        assert receipt.accepted and receipt.disposition == "consumed"
        assert runner.slot.messages == []
        for _ in range(200):
            if not runner._bot_bg_tasks:
                break
            await asyncio.sleep(0.01)
        assert coordinator.get_task(bot.bot_id, "t1").status == "completed"
    finally:
        reset_default_coordinator()
        await coordinator.aclose()


async def test_switching_an_unopened_conversation_into_bot_mode_resumes_nothing(tmp_path: Path, monkeypatch):
    runner = _runner(tmp_path)
    await runner.start()
    resumed: list[str] = []

    async def _resume(bot_id: str) -> None:
        resumed.append(bot_id)

    monkeypatch.setattr(runner, "_resume_bot", _resume)
    await runner.set_session_mode("session-2", MODE_BOT, bot_id="bot-1")
    await asyncio.sleep(0)
    assert resumed == [], "an aside slot opened for this request is tidied when the request ends, so it hosts nothing"
