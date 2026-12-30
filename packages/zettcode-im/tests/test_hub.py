"""Tests for the decoupled multi-channel ``ImHub`` daemon, offline replies, pairing, and CLI."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zettcode.broker.models import Delivered, Incoming, Receipt
from zettcode.broker.protocol import PeerInfo
from zettcode.im.adapter import (
    PLATFORM_FEISHU,
    PLATFORM_TELEGRAM,
    PLATFORM_WEIXIN,
    ChannelAdapter,
    Delivery,
    IncomingMessage,
)
from zettcode.im.bindings import (
    POLICY_PAIRING,
    AllowedSender,
    BindingsStore,
    ChannelBinding,
    make_binding_id,
)
from zettcode.im.cli import hub_program
from zettcode.im.cli import main as im_cli_main
from zettcode.im.hub import HubBrokerLink, ImHub, parse_proactive_target, restart_hub
from zettcode.modes import MODE_FOLLOWUP, MODE_STEER
from zettcode.sdk.bots import BotRecord


class _FakeAdapter(ChannelAdapter):
    platform = PLATFORM_TELEGRAM
    max_chunk = 3800

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[Delivery] = asyncio.Queue()
        self.sent: list[tuple[str, str, str | None]] = []
        self.typing_calls: list[str] = []
        self.closed = False

    async def receive(self, cursor: str | None) -> Delivery:
        del cursor
        return await self.inbox.get()

    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        self.sent.append((chat_id, text, reply_token))

    async def send_typing(self, chat_id: str, *, reply_token: str | None = None) -> None:
        del reply_token
        self.typing_calls.append(chat_id)

    async def aclose(self) -> None:
        self.closed = True


class _FakeBrokerClient:
    def __init__(self, *, on_message: Any, on_roster: Any, on_problem: Any) -> None:
        self.on_message = on_message
        self.on_roster = on_roster
        self.on_problem = on_problem
        self.connected = True
        self.roster: tuple[PeerInfo, ...] = ()
        self.limits = SimpleNamespace(max_text=20000)
        self.choice_listener: Any = None
        self.sent_calls: list[dict[str, Any]] = []
        self.auto_reply: Any = None

    async def start(self) -> None:
        return None

    async def wait_connected(self, timeout: float) -> bool:
        del timeout
        return self.connected

    def set_session(self, info: Any) -> None:
        del info

    def subscribe_choices(self, listener: Any) -> None:
        self.choice_listener = listener

    async def close(self) -> None:
        self.connected = False

    def set_online(self, *session_ids: str) -> None:
        self.roster = tuple(
            PeerInfo(session_id=sid, handle=sid, title=sid, workspace="/tmp", status="idle", direct=True)
            for sid in session_ids
        )
        self.on_roster(self.roster)

    async def send(self, to: str, text: str, **kwargs: Any) -> Delivered:
        self.sent_calls.append({"to": to, "text": text, **kwargs})
        peer = PeerInfo(session_id=to, handle=to, title=to, workspace="/tmp", status="working", direct=True)
        if callable(self.auto_reply):
            asyncio.get_running_loop().call_soon(lambda: self._deliver_back(to, self.auto_reply(text)))
        return Delivered(peer, "delivered", True)

    def _deliver_back(self, sender_sid: str, reply_text: str) -> Receipt:
        sender = PeerInfo(session_id=sender_sid, handle=sender_sid, title=sender_sid, workspace="/tmp", status="idle")
        return self.on_message(Incoming(sender=sender, text=reply_text, hops=1, via="agent", mode=MODE_FOLLOWUP))


async def _wait_for(predicate: Any, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting for condition")


async def test_hub_returns_offline_notice_when_bot_not_online_and_routes_when_online(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            account_name="@rel_bot",
            credentials={"bot_token": "123:tok"},
            send_back=True,
            allow=(AllowedSender(user_id="u1", user_name="@alice"),),
        )
    )

    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-rel-1")
    fake_adapter = _FakeAdapter()
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(**kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker)
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=lambda _b: fake_adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bool(broker_holder) and bid in hub._runners)
        broker = broker_holder[0]

        # 1. Bot is OFFLINE (not in broker roster) -> immediate offline reply, ZERO broker sends!
        fake_adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(event_id="e1", chat_id="c1", user_id="u1", user_name="@alice", text="deploy?"),
                cursor="10",
            )
        )
        await _wait_for(lambda: len(fake_adapter.sent) == 1)
        assert "currently offline" in fake_adapter.sent[0][1]
        assert "/bot open rel" in fake_adapter.sent[0][1]
        assert broker.sent_calls == []

        # 2. User brings ZettCode & Bot ONLINE -> next message routes via broker without restarting hub!
        broker.set_online("sess-rel-1")
        broker.auto_reply = lambda text: f"Echoed: {text.splitlines()[-1]}"
        fake_adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(
                    event_id="e2", chat_id="c1", user_id="u1", user_name="@alice", text="deploy now"
                ),
                cursor="11",
            )
        )
        await _wait_for(lambda: len(fake_adapter.sent) == 2)
        assert fake_adapter.sent[1][1] == "Echoed: deploy now"
        assert len(broker.sent_calls) == 1
        assert broker.sent_calls[0]["to"] == "sess-rel-1"
        assert broker.sent_calls[0]["direct"] is True
        assert broker.sent_calls[0]["exact"] is True
        assert broker.sent_calls[0]["mode"] == MODE_FOLLOWUP
        assert fake_adapter.typing_calls == ["c1"]
    finally:
        hub.stop()
        await run_task


async def test_hub_pairing_flow_approves_without_restart(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
            dm_policy=POLICY_PAIRING,
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-rel-1")
    fake_adapter = _FakeAdapter()
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(**kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker)
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=lambda _b: fake_adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bool(broker_holder) and bid in hub._runners)
        broker = broker_holder[0]
        broker.set_online("sess-rel-1")
        broker.auto_reply = lambda _text: "Welcome!"

        # Unauthorized user receives a 6-char pairing code.
        fake_adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(event_id="e1", chat_id="c1", user_id="stranger", user_name="@bob", text="hi"),
                cursor="1",
            )
        )
        await _wait_for(lambda: len(fake_adapter.sent) == 1)
        assert "Pairing required" in fake_adapter.sent[0][1]
        binding = store.get(bid)
        assert binding is not None and len(binding.active_pending_pairs()) == 1
        code = binding.active_pending_pairs()[0].code

        # Owner approves code -> next message immediately works without restarting runner!
        assert store.approve_pairing_code(code, bot_id="rel") is not None
        fake_adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(
                    event_id="e2", chat_id="c1", user_id="stranger", user_name="@bob", text="hi again"
                ),
                cursor="2",
            )
        )
        await _wait_for(lambda: len(fake_adapter.sent) == 2)
        assert fake_adapter.sent[1][1] == "Welcome!"
        assert not fake_adapter.closed
    finally:
        hub.stop()
        await run_task


def test_im_cli_status_and_pairing_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "im"
    store = BindingsStore(root)
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(ChannelBinding(binding_id=bid, bot_id="rel", platform=PLATFORM_TELEGRAM))
    pair = store.issue_pairing_code(bid, user_id="u1", user_name="@alice", chat_id="c1")
    assert pair is not None

    assert im_cli_main(["hub", "status", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "im-hub:" in out and "rel -> Telegram" in out

    assert im_cli_main(["pair", "list", "--root", str(root)]) == 0
    assert pair.code in capsys.readouterr().out

    assert im_cli_main(["pair", "approve", pair.code, "--root", str(root)]) == 0
    assert "approved" in capsys.readouterr().out
    updated = store.get(bid)
    assert updated is not None and updated.permits("u1")


def test_zettcode_hub_cli_start_stop_restart_status_and_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import zettcode.im.cli as im_cli_mod
    import zettcode.im.hub as im_hub_mod

    root = tmp_path / "im"
    store = BindingsStore(root)
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(ChannelBinding(binding_id=bid, bot_id="rel", platform=PLATFORM_TELEGRAM))
    pair = store.issue_pairing_code(bid, user_id="u2", user_name="@bob", chat_id="c2")
    assert pair is not None

    calls: list[str] = []
    monkeypatch.setattr(im_cli_mod, "ensure_hub_running", lambda _s: calls.append("start") or 1111)
    monkeypatch.setattr(im_cli_mod, "stop_hub", lambda _s: (calls.append("stop"), "stopped the bridge (pid 1111)")[1])
    monkeypatch.setattr(im_cli_mod, "restart_hub", lambda _s: calls.append("restart") or 2222)

    assert hub_program(["start", "--root", str(root)]) == 0
    assert "pid 1111" in capsys.readouterr().out
    assert hub_program(["restart", "--root", str(root)]) == 0
    assert "restarted (pid 2222)" in capsys.readouterr().out
    assert hub_program(["stop", "--root", str(root)]) == 0
    assert "stopped" in capsys.readouterr().out
    assert hub_program(["status", "--root", str(root)]) == 0
    assert "rel -> Telegram" in capsys.readouterr().out
    assert hub_program(["pair", "list", "--root", str(root)]) == 0
    assert pair.code in capsys.readouterr().out
    assert hub_program(["pair", "approve", pair.code, "--root", str(root)]) == 0
    assert "approved" in capsys.readouterr().out
    assert calls == ["start", "restart", "stop"]

    # ``zettcode-im hub restart`` also works.
    assert im_cli_main(["hub", "restart", "--root", str(root)]) == 0
    assert "restarted (pid 2222)" in capsys.readouterr().out

    # ``restart`` and ``stop`` both return exit code 3 on failure.
    def _boom(_s: BindingsStore) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(im_cli_mod, "restart_hub", _boom)
    assert hub_program(["restart", "--root", str(root)]) == 3
    assert "could not restart im-hub: boom" in capsys.readouterr().out

    # ``restart_hub`` fails loudly if the existing worker refuses to stop.
    class _StuckWorker:
        def __init__(self, _dir: Path) -> None:
            pass

        def running(self) -> bool:
            return True

        def stop(self) -> str:
            return "could not signal"

    monkeypatch.setattr(im_hub_mod, "Worker", _StuckWorker)
    monkeypatch.setattr(im_cli_mod, "Worker", _StuckWorker)
    assert hub_program(["stop", "--root", str(root)]) == 3
    with pytest.raises(RuntimeError, match="did not stop"):
        restart_hub(store)


async def test_hub_choice_notification_group_silence_and_mid_turn_offline(tmp_path: Path) -> None:
    from zettcode.broker.choices import Choice
    from zettcode.im.adapter import PendingMedia

    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
            dm_policy=POLICY_PAIRING,
            send_back=True,
            allow=(AllowedSender(user_id="u1", user_name="@alice"),),
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-rel-1")
    fetched_refs: list[str] = []

    class _TrackingAdapter(_FakeAdapter):
        async def fetch_media(self, item: PendingMedia) -> Any:
            fetched_refs.append(item.ref)
            return None

    adapter = _TrackingAdapter()
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(**kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker)
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=lambda _b: adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bool(broker_holder) and bid in hub._runners)
        broker = broker_holder[0]
        broker.set_online("sess-rel-1")

        # 1. Unauthorized group sender: no pairing spam AND pending_media is NEVER fetched!
        adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(
                    event_id="g1",
                    chat_id="grp-1",
                    user_id="stranger",
                    text="hi",
                    is_group=True,
                    mentioned=True,
                    pending_media=(PendingMedia(kind="image", ref="untrusted-file"),),
                ),
                cursor="1",
            )
        )
        await asyncio.sleep(0.1)
        assert adapter.sent == []
        assert fetched_refs == []

        # 2. Authorized turn opens a broker Choice -> IM receives title+body notice, then Bot goes offline mid-turn!
        adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(event_id="e1", chat_id="c1", user_id="u1", text="run deploy"),
                cursor="2",
            )
        )
        await _wait_for(lambda: len(broker.sent_calls) == 1)
        assert broker.choice_listener is not None
        broker.choice_listener(
            (
                Choice(
                    session_id="sess-rel-1",
                    id="ch-1",
                    title="Run shell",
                    body="git push",
                    options=("Approve", "Deny"),
                    approval=True,
                ),
            )
        )
        await _wait_for(lambda: any("Run shell — git push" in text for _, text, _ in adapter.sent))

        # Bot disconnects before answering -> IM immediately receives offline notice.
        broker.set_online()
        await _wait_for(lambda: any("currently offline" in text for _, text, _ in adapter.sent))
    finally:
        hub.stop()
        await run_task


def test_parse_proactive_target_extracts_platform_and_chat() -> None:
    assert parse_proactive_target("[feishu:oc_123] Build passed") == ("feishu", "oc_123", "Build passed")
    assert parse_proactive_target("[wecom] Done") == ("wecom", None, "Done")
    assert parse_proactive_target("[unknown:1] text") == (None, None, "[unknown:1] text")
    assert parse_proactive_target("Plain proactive message") == (None, None, "Plain proactive message")


async def test_hub_proactive_push_routing_mid_turn_isolation_and_security(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    wx_bid = make_binding_id("rel", PLATFORM_WEIXIN)
    fs_bid = make_binding_id("rel", PLATFORM_FEISHU)
    store.upsert(
        ChannelBinding(
            binding_id=wx_bid,
            bot_id="rel",
            platform=PLATFORM_WEIXIN,
            credentials={"bot_token": "wx-tok"},
            send_back=True,
            allow=(AllowedSender(user_id="wx_u1"),),
        )
    )
    store.upsert(
        ChannelBinding(
            binding_id=fs_bid,
            bot_id="rel",
            platform=PLATFORM_FEISHU,
            credentials={"app_id": "cli_1", "app_secret": "sec"},
            send_back=True,
            allow=(AllowedSender(user_id="fs_u1"),),
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-rel-1")

    wx_adapter = _FakeAdapter()
    wx_adapter.platform = PLATFORM_WEIXIN
    fs_adapter = _FakeAdapter()
    fs_adapter.platform = PLATFORM_FEISHU

    def make_adapter(binding: ChannelBinding) -> ChannelAdapter:
        return wx_adapter if binding.platform == PLATFORM_WEIXIN else fs_adapter

    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(**kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker)
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=make_adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bool(broker_holder) and wx_bid in hub._runners and fs_bid in hub._runners)
        broker = broker_holder[0]
        broker.set_online("sess-rel-1")

        # 1. Start a WeChat turn; while it is in flight, Bot sends a mid-turn proactive update (mode=steer),
        #    and then sends the final assistant answer (send_back, mode=followup). BOTH must arrive!
        wx_adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(
                    event_id="w1", chat_id="wx-chat-1", user_id="wx_u1", text="run job", reply_token="ctx-tok-1"
                ),
                cursor="c1",
            )
        )
        await _wait_for(lambda: len(broker.sent_calls) == 1)
        assert "async notify: send_message to 'im-hub' with prefix '[weixin:wx-chat-1]'" in broker.sent_calls[0]["text"]

        sender_rel = PeerInfo(
            session_id="sess-rel-1", handle="rel", title="Release", workspace="/tmp", status="working"
        )
        mid_receipt = broker.on_message(
            Incoming(sender=sender_rel, text="Step 1 started", via="agent", hops=1, mode=MODE_STEER)
        )
        assert mid_receipt.accepted is True
        await _wait_for(lambda: any("Step 1 started" in txt for _, txt, _ in wx_adapter.sent))
        # Mid-turn push on WeChat carried saved context_token.
        assert wx_adapter.sent[-1] == ("wx-chat-1", "Step 1 started", "ctx-tok-1")

        # Final assistant message via send_back (mode=followup) starting with ``[feishu]`` MUST STILL resolve waiter!
        final_receipt = broker.on_message(
            Incoming(sender=sender_rel, text="[feishu] Job dispatched (#42)", via="agent", hops=1, mode=MODE_FOLLOWUP)
        )
        assert final_receipt.accepted is True
        await _wait_for(lambda: any("[feishu] Job dispatched (#42)" in txt for _, txt, _ in wx_adapter.sent))

        # 2. Feishu inbound becomes the newest active chat; reply arrives cleanly.
        broker.auto_reply = lambda _txt: "Feishu ack"
        fs_adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(
                    event_id="f1", chat_id="oc_feishu_9", user_id="fs_u1", text="watch build", reply_token="om_9"
                ),
            )
        )
        await _wait_for(lambda: any("Feishu ack" in txt for _, txt, _ in fs_adapter.sent))

        # 3. Post-turn proactive push WITHOUT prefix goes to the most recently active chat (Feishu, reply_token=None).
        r_default = broker.on_message(
            Incoming(sender=sender_rel, text="Async build finished!", via="agent", hops=1, mode=MODE_FOLLOWUP)
        )
        assert r_default.accepted is True
        await _wait_for(lambda: ("oc_feishu_9", "Async build finished!", None) in fs_adapter.sent)

        # 4. Explicit prefix routes back to WeChat with saved context_token.
        r_wx = broker.on_message(
            Incoming(
                sender=sender_rel, text="[weixin:wx-chat-1] Task #42 done!", via="agent", hops=1, mode=MODE_FOLLOWUP
            )
        )
        assert r_wx.accepted is True
        await _wait_for(lambda: ("wx-chat-1", "Task #42 done!", "ctx-tok-1") in wx_adapter.sent)

        # 5. Revoking a sender prevents further proactive pushes to their chat once synced.
        store.remove_allowed(fs_bid, "fs_u1")
        await hub.sync_now()
        r_revoked = broker.on_message(
            Incoming(
                sender=sender_rel, text="[feishu:oc_feishu_9] should not send", via="agent", hops=1, mode=MODE_STEER
            )
        )
        assert r_revoked.accepted is False

        # 5. Security: unknown chat_id or unrelated Bot session is refused!
        r_bad_chat = broker.on_message(
            Incoming(sender=sender_rel, text="[feishu:oc_evil] leak", via="agent", hops=1, mode=MODE_STEER)
        )
        assert r_bad_chat.accepted is False
        other_peer = PeerInfo(session_id="sess-other", handle="other", title="Other", workspace="/tmp", status="idle")
        r_other = broker.on_message(
            Incoming(sender=other_peer, text="[feishu:oc_feishu_9] hijack", via="agent", hops=1, mode=MODE_STEER)
        )
        assert r_other.accepted is False
    finally:
        hub.stop()
        await run_task


async def test_hub_defaults_to_steer_without_send_back_and_delivers_via_send_message(tmp_path: Path) -> None:
    """By default, IM messages steer immediately with send_back disabled so the Bot replies via send_message."""
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    binding = ChannelBinding(
        binding_id=bid,
        bot_id="rel",
        platform=PLATFORM_TELEGRAM,
        credentials={"bot_token": "123:tok"},
        allow=(AllowedSender(user_id="u1", user_name="@alice"),),
    )
    assert binding.send_back is None
    store.upsert(binding)

    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-rel-1")
    fake_adapter = _FakeAdapter()
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(**kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker)
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=lambda _b: fake_adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
        config_file=tmp_path / "config.toml",
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bool(broker_holder) and bid in hub._runners)
        broker = broker_holder[0]
        broker.set_online("sess-rel-1")
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
        from zettcode.im.adapter import MediaAttachment

        fake_adapter.inbox.put_nowait(
            Delivery(
                message=IncomingMessage(
                    event_id="e1",
                    chat_id="c1",
                    user_id="u1",
                    text="check status",
                    media=(MediaAttachment(kind="image", data=png, media_type="image/png"),),
                ),
                cursor="1",
            )
        )
        await _wait_for(lambda: len(broker.sent_calls) == 1)
        assert broker.sent_calls[0]["direct"] is False
        assert broker.sent_calls[0]["mode"] == MODE_STEER
        assert len(broker.sent_calls[0]["images"]) == 1
        assert broker.sent_calls[0]["images"][0].media_type == "image/png"
        assert "reply via: send_message to 'im-hub' with prefix '[telegram:c1]'" in broker.sent_calls[0]["text"]
        # No automatic send_back reply or typing loop when send_back is off.
        await asyncio.sleep(0.05)
        assert fake_adapter.sent == []
        assert fake_adapter.typing_calls == []

        # Bot replies explicitly via send_message -> delivered to the IM chat!
        sender_rel = PeerInfo(session_id="sess-rel-1", handle="rel", title="Release", workspace="/tmp", status="idle")
        receipt = broker.on_message(
            Incoming(sender=sender_rel, text="[telegram:c1] All systems green", via="agent", hops=1, mode=MODE_STEER)
        )
        assert receipt.accepted is True
        await _wait_for(lambda: ("c1", "All systems green", None) in fake_adapter.sent)
    finally:
        hub.stop()
        await run_task


async def test_hub_global_config_send_back_default_and_per_binding_override(tmp_path: Path) -> None:
    """Global ``[im] send_back = true`` applies when binding.send_back is None, and binding.send_back=False overrides it."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[im]\nsend_back = true\n", encoding="utf-8")
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
            allow=(AllowedSender(user_id="u1", user_name="@alice"),),
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-rel-1")
    fake_adapter = _FakeAdapter()
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(**kwargs)
        client.auto_reply = lambda _prompt: "auto-replied"
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker)
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=lambda _b: fake_adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
        config_file=cfg,
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bool(broker_holder) and bid in hub._runners)
        broker = broker_holder[0]
        broker.set_online("sess-rel-1")
        # 1. send_back=None inherits global [im] send_back = true -> direct=True and auto-reply sent.
        fake_adapter.inbox.put_nowait(
            Delivery(message=IncomingMessage(event_id="e1", chat_id="c1", user_id="u1", text="hi"), cursor="1")
        )
        await _wait_for(lambda: any(cid == "c1" and txt == "auto-replied" for cid, txt, _ in fake_adapter.sent))
        assert broker.sent_calls[0]["direct"] is True

        # 2. Per-binding override send_back=False disables auto-reply despite global true.
        store.update_policy(bid, send_back=False)
        fake_adapter.inbox.put_nowait(
            Delivery(message=IncomingMessage(event_id="e2", chat_id="c1", user_id="u1", text="hi2"), cursor="2")
        )
        await _wait_for(lambda: len(broker.sent_calls) == 2)
        assert broker.sent_calls[1]["direct"] is False
        assert broker.sent_calls[1]["mode"] == MODE_STEER
    finally:
        hub.stop()
        await run_task


async def test_hub_routes_general_session_im_binding_without_bot_record(tmp_path: Path) -> None:
    """An ordinary (non-Bot) session binding runs in ImHub, routes inbound steer messages, and accepts proactive replies."""
    from zettcode.im.bindings import TARGET_SESSION, make_session_owner_id

    store = BindingsStore(tmp_path / "im")
    owner_id = make_session_owner_id("gen-sess-99")
    bid = make_binding_id(owner_id, PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id=owner_id,
            platform=PLATFORM_TELEGRAM,
            target_kind=TARGET_SESSION,
            session_id="gen-sess-99",
            target_name="Main Session",
            credentials={"bot_token": "123:tok"},
            allow=(AllowedSender(user_id="u1", user_name="@alice"),),
        )
    )
    fake_adapter = _FakeAdapter()
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(**kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker)
    # bot_lookup always returns None — proves no BotRecord is required for TARGET_SESSION bindings!
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=lambda _b: fake_adapter,
        bot_lookup=lambda _bid: None,
        link=link,
        config_file=tmp_path / "config.toml",
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bool(broker_holder) and bid in hub._runners)
        broker = broker_holder[0]

        # When the general session is offline, ImHub sends a session-specific offline notice.
        fake_adapter.inbox.put_nowait(
            Delivery(message=IncomingMessage(event_id="e0", chat_id="c1", user_id="u1", text="ping"), cursor="0")
        )
        await _wait_for(lambda: any("zettcode --resume gen-sess-99" in txt for _, txt, _ in fake_adapter.sent))

        # Bring the general session online: inbound message steers into gen-sess-99.
        broker.set_online("gen-sess-99")
        fake_adapter.inbox.put_nowait(
            Delivery(message=IncomingMessage(event_id="e1", chat_id="c1", user_id="u1", text="run tests"), cursor="1")
        )
        await _wait_for(lambda: len(broker.sent_calls) == 1)
        assert broker.sent_calls[0]["to"] == "gen-sess-99"
        assert broker.sent_calls[0]["mode"] == MODE_STEER

        # Bound general session can reply proactively via send_message; unrelated session is refused.
        sender_gen = PeerInfo(session_id="gen-sess-99", handle="main", title="Main", workspace="/tmp", status="idle")
        ok_receipt = broker.on_message(
            Incoming(sender=sender_gen, text="[telegram:c1] Starting tests now", via="agent", hops=1, mode=MODE_STEER)
        )
        assert ok_receipt.accepted is True
        await _wait_for(lambda: ("c1", "Starting tests now", None) in fake_adapter.sent)

        sender_other = PeerInfo(session_id="other-sess", handle="other", title="Other", workspace="/tmp", status="idle")
        bad_receipt = broker.on_message(
            Incoming(sender=sender_other, text="[telegram:c1] hijack", via="agent", hops=1, mode=MODE_STEER)
        )
        assert bad_receipt.accepted is False
    finally:
        hub.stop()
        await run_task
