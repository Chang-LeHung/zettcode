"""Delivering a message into this session: the same two ways a reader's message has."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import zettcode.sdk as zc
from sdk_helpers import ScriptedModel, config_for, wire
from zettcode.sdk.errors import SessionNotFoundError


def make(tmp_path: Path) -> zc.Client:
    return zc.Client(config=config_for(tmp_path))


async def drive(run: object) -> None:
    """Await a run in the background: a ``RunStream`` is awaitable, not a coroutine ``create_task`` takes."""
    await run  # type: ignore[misc]


async def _history(client: zc.Client) -> list[str]:
    """Return what the reader would see as this session's own messages; nothing written is an empty list."""
    try:
        stored = await client.session.history()
    except SessionNotFoundError:
        return []
    return [message.text for message in stored if message.role == "user"]


async def test_a_message_delivered_while_idle_becomes_the_next_turn(tmp_path, monkeypatch):
    """Nothing is running, so the inbox starts a turn: the model reads it and the conversation keeps it."""
    model = wire(monkeypatch, ScriptedModel("done"))
    async with make(tmp_path) as client:
        assert client.deliver("the build finished") == "started"

        for _ in range(500):
            if await _history(client):
                break
            await asyncio.sleep(0.01)

        assert await _history(client) == ["the build finished"]
        assert model.requests, "the turn actually reached the model"


async def test_a_followup_delivered_while_idle_starts_a_turn_as_well(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("done"))
    async with make(tmp_path) as client:
        assert client.deliver("later", mode="followup") == "started"

        for _ in range(500):
            if await _history(client) and not client.busy:
                break
            await asyncio.sleep(0.01)

        assert await _history(client) == ["later"]
        assert not client.busy, "the turn the inbox started has ended"


async def test_a_message_with_a_picture_a_model_cannot_see_is_refused(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("done"))
    async with make(tmp_path) as client:
        with pytest.raises(zc.ConfigurationError):
            client.deliver("look", images=[zc.Image(b"\x89PNG", "image/png")])


async def test_a_mode_that_is_not_steer_or_followup_is_refused(tmp_path, monkeypatch):
    wire(monkeypatch, ScriptedModel("done"))
    async with make(tmp_path) as client:
        with pytest.raises(ValueError):
            client.deliver("hello", mode="sideways")


async def test_inbox_delivery_waits_on_idle_event_without_busy_polling(tmp_path, monkeypatch):
    """When a turn ends while the client slot is still held, the inbox wakes immediately on release without sleep polling."""
    from zettcode.engine.inbox import Waiting

    wire(monkeypatch, ScriptedModel("delivered"))
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def spy_sleep(delay: float, *args: object, **kwargs: object) -> None:
        sleeps.append(delay)
        await real_sleep(delay, *args, **kwargs)  # type: ignore[arg-type]

    async with make(tmp_path) as client:
        sentinel_stream = object()
        client._claim(sentinel_stream)  # type: ignore[arg-type]
        monkeypatch.setattr(asyncio, "sleep", spy_sleep)

        assert client._start_waiting(Waiting("wake up", None, "event", None)) is True
        # Give the drive() task a chance to park on the idle event.
        await real_sleep(0)
        await real_sleep(0)
        assert sleeps == [], "drive() must wait on the idle event instead of polling with asyncio.sleep"

        # Release the slot — drive() wakes immediately and executes the turn.
        client._release(sentinel_stream)  # type: ignore[arg-type]
        await asyncio.gather(*list(client._delivering))
        assert sleeps == [], "no sleep polling occurred while waiting for release"
        assert await _history(client) == ["wake up"]


async def test_inbox_delivery_requeues_after_timeout_and_cancels_cleanly_on_close(tmp_path, monkeypatch):
    """If the busy slot never clears within timeout, the item is requeued; closing cancels cleanly without requeue."""
    from zettcode.engine.inbox import Waiting
    from zettcode.sdk import client as client_module

    wire(monkeypatch, ScriptedModel("done"))
    monkeypatch.setattr(client_module, "_INBOX_IDLE_TIMEOUT", 0.05)

    async with make(tmp_path) as client:
        sentinel_stream = object()
        client._claim(sentinel_stream)  # type: ignore[arg-type]
        requeued: list[tuple[object, dict[str, object]]] = []

        class _FakeInbox:
            def deliver(self, message: object, **kwargs: object) -> str:
                requeued.append((message, kwargs))
                return "queued"

        monkeypatch.setattr(client, "_inbox", lambda: _FakeInbox())
        assert client._start_waiting(Waiting("stuck", "hint", "event", None)) is True
        await asyncio.gather(*list(client._delivering))
        assert len(requeued) == 1
        assert requeued[0][0] == "stuck"
        assert requeued[0][1]["mode"] == "followup"
        client._release(sentinel_stream)  # type: ignore[arg-type]

    # Closing while a delivery task is waiting cancels it cleanly without requeuing.
    monkeypatch.setattr(client_module, "_INBOX_IDLE_TIMEOUT", 5.0)
    client2 = make(tmp_path)
    sentinel2 = object()
    client2._claim(sentinel2)  # type: ignore[arg-type]
    requeued2: list[object] = []
    monkeypatch.setattr(
        client2, "_inbox", lambda: type("I", (), {"deliver": lambda self, *a, **kw: requeued2.append(a)})()
    )
    assert client2._start_waiting(Waiting("closing", None, "event", None)) is True
    await asyncio.sleep(0)
    client2._stream = None  # prevent aclose() trying to call sentinel2.aclose()
    await client2.aclose()
    assert requeued2 == []


async def test_wait_until_free_keeps_waiting_across_spurious_wakeup_and_does_not_spin_on_streamless_busy(
    tmp_path, monkeypatch
):
    """A concurrent claim right after release must not terminate `_wait_until_free` early, and streamless SessionBusyError yields cleanly."""
    from zettcode.engine.inbox import Waiting
    from zettcode.sdk import client as client_module
    from zettcode.sdk.errors import SessionBusyError

    wire(monkeypatch, ScriptedModel("ok"))
    async with make(tmp_path) as client:
        s1, s2 = object(), object()
        client._claim(s1)  # type: ignore[arg-type]

        waiter = asyncio.create_task(client._wait_until_free(1.0))
        await asyncio.sleep(0)
        # Release s1 and immediately re-claim with s2 before waiter resumes (spurious wakeup / stolen slot).
        client._release(s1)  # type: ignore[arg-type]
        client._claim(s2)  # type: ignore[arg-type]
        await asyncio.sleep(0.02)
        assert not waiter.done(), "_wait_until_free must keep waiting for remaining timeout after slot is re-claimed"

        client._release(s2)  # type: ignore[arg-type]
        assert await waiter is True

    # If prompt() raises SessionBusyError while _stream is None, drive() yields and requeues without CPU spinning.
    monkeypatch.setattr(client_module, "_INBOX_IDLE_TIMEOUT", 1.0)
    async with make(tmp_path) as client:
        calls = 0
        requeued: list[object] = []

        async def busy_prompt(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            raise SessionBusyError("busy without stream")

        monkeypatch.setattr(client, "prompt", busy_prompt)
        monkeypatch.setattr(
            client, "_inbox", lambda: type("I", (), {"deliver": lambda self, *a, **kw: requeued.append(a)})()
        )
        assert client._start_waiting(Waiting("msg", None, "event", None)) is True
        await asyncio.wait_for(asyncio.gather(*list(client._delivering)), timeout=0.5)
        assert calls == 1
        assert len(requeued) == 1
