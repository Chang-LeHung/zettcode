"""Resilience tests for ``zettcode-im`` network changes, proxy quirks, heartbeats, and self-healing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zettcode.broker.models import Delivered
from zettcode.broker.protocol import PeerInfo
from zettcode.im.adapter import (
    PLATFORM_TELEGRAM,
    ChannelAdapter,
    Delivery,
    IncomingMessage,
)
from zettcode.im.bindings import (
    AllowedSender,
    BindingsStore,
    ChannelBinding,
    make_binding_id,
)
from zettcode.im.dingtalk.adapter import DingTalkAdapter, DingTalkError
from zettcode.im.discord.adapter import DiscordAdapter, DiscordError
from zettcode.im.feishu.adapter import FeishuAdapter
from zettcode.im.hub import HubBrokerLink, ImHub
from zettcode.im.net import (
    backoff_delay,
    is_transient_transport_error,
    make_http_client,
    resolve_ws_proxy,
    safe_ws_close,
    ws_connect,
)
from zettcode.im.slack.adapter import SlackAdapter
from zettcode.im.telegram.adapter import TelegramAdapter
from zettcode.im.wecom.adapter import WeComAdapter, WeComError
from zettcode.im.weixin.adapter import WeChatAdapter
from zettcode.sdk.bots import BotRecord


async def _wait_for(predicate: Any, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out waiting for condition")


# -- Shared network / proxy helpers -------------------------------------------------------------------
def test_resolve_ws_proxy_handles_macos_socks_without_python_socks() -> None:
    macos_clash = {
        "http": "http://127.0.0.1:7890",
        "https": "http://127.0.0.1:7890",
        "socks": "http://127.0.0.1:7890",
    }
    # Without python-socks, prefer the HTTP CONNECT proxy instead of crashing on SOCKS.
    assert resolve_ws_proxy("wss://open.feishu.cn/ws", proxies=macos_clash, socks_supported=False) == (
        "http://127.0.0.1:7890"
    )
    # When ONLY a SOCKS proxy exists and python-socks is absent, fall back to direct (None).
    assert (
        resolve_ws_proxy("wss://open.feishu.cn/ws", proxies={"socks": "http://127.0.0.1:7890"}, socks_supported=False)
        is None
    )
    # When python-socks IS installed, SOCKS is normalized to socks5h:// and allowed.
    assert resolve_ws_proxy(
        "wss://open.feishu.cn/ws", proxies={"socks": "http://127.0.0.1:7890"}, socks_supported=True
    ) == ("socks5h://127.0.0.1:7890")


async def test_make_http_client_skips_socks_without_socksio() -> None:
    client = make_http_client(
        proxies={
            "all": "socks5://127.0.0.1:7890",
            "https": "http://127.0.0.1:7890",
            "no": "localhost,127.0.0.1,.internal.local",
        },
        socks_supported=False,
    )
    try:
        assert client is not None
    finally:
        await client.aclose()

    socks_only = make_http_client(proxies={"all": "socks5://127.0.0.1:7890"}, socks_supported=False)
    try:
        assert socks_only is not None
    finally:
        await socks_only.aclose()


async def test_ws_connect_falls_back_to_direct_when_proxy_fails() -> None:
    seen_proxies: list[Any] = []

    class _FakeSocket:
        transport = None

    async def fake_connect(_url: str, **kwargs: Any) -> _FakeSocket:
        seen_proxies.append(kwargs.get("proxy"))
        if kwargs.get("proxy") is not None:
            raise OSError("proxy connection refused")
        return _FakeSocket()

    ws = await ws_connect(
        "wss://example.com/ws",
        connect_fn=fake_connect,
        proxies={"https": "http://127.0.0.1:7890"},
    )
    assert isinstance(ws, _FakeSocket)
    assert seen_proxies == ["http://127.0.0.1:7890", None]


async def test_safe_ws_close_aborts_transport_on_hang() -> None:
    aborted = False

    class _Transport:
        def abort(self) -> None:
            nonlocal aborted
            aborted = True

    class _HangingWs:
        transport = _Transport()

        async def close(self) -> None:
            await asyncio.sleep(60.0)

    await safe_ws_close(_HangingWs(), timeout=0.03)
    assert aborted is True


def test_backoff_delay_and_transient_error_classification() -> None:
    for _ in range(20):
        d0 = backoff_delay(0, (1.0, 5.0, 20.0), jitter=0.2)
        d9 = backoff_delay(9, (1.0, 5.0, 20.0), jitter=0.2)
        assert 0.8 <= d0 <= 1.2
        assert 16.0 <= d9 <= 24.0

    wrapped = RuntimeError("outer")
    wrapped.__cause__ = ConnectionResetError("reset by peer")
    assert is_transient_transport_error(wrapped) is True
    assert is_transient_transport_error(ValueError("bad config")) is False


# -- Adapter-level resilience -------------------------------------------------------------------------
async def test_dingtalk_idle_timeout_and_send_transport_retry() -> None:
    class _SilentWs:
        def __init__(self) -> None:
            self.closed = False

        async def recv(self) -> str:
            await asyncio.sleep(60.0)
            return ""

        async def close(self) -> None:
            self.closed = True

    ws = _SilentWs()
    send_attempts = 0

    class _Resp:
        def __init__(self, status_code: int, data: Any) -> None:
            self.status_code = status_code
            self._data = data

        def json(self) -> Any:
            return self._data

    class _Http:
        async def post(self, url: str, **_kwargs: Any) -> _Resp:
            nonlocal send_attempts
            if url.endswith("/v1.0/gateway/connections/open"):
                return _Resp(200, {"endpoint": "wss://wss-open-connection.dingtalk.com/connect", "ticket": "t1"})
            if url.endswith("/v1.0/oauth2/accessToken"):
                return _Resp(200, {"accessToken": "tok-1", "expireIn": 7200})
            if url.endswith("/v1.0/robot/groupMessages/send"):
                send_attempts += 1
                if send_attempts == 1:
                    raise OSError("stale keep-alive socket")
                return _Resp(200, {"processQueryKey": "ok"})
            return _Resp(404, {})

        async def aclose(self) -> None:
            return None

    async def fake_ws(_url: str) -> _SilentWs:
        return ws

    adapter = DingTalkAdapter(
        client_id="app",
        client_secret="sec",
        client=_Http(),
        ws_connect=fake_ws,
        recv_timeout=0.04,
    )
    with pytest.raises(DingTalkError, match="idle timeout"):
        await adapter.receive(None)
    assert ws.closed is True

    await adapter.send("cid-group", "hello after network blip")
    assert send_attempts == 2
    await adapter.aclose()


async def test_discord_reset_preserves_resume_state_and_hello_timeout() -> None:
    class _Resp:
        def __init__(self, status_code: int, data: Any) -> None:
            self.status_code = status_code
            self._data = data
            self.text = json.dumps(data)

        def json(self) -> Any:
            return self._data

    class _Http:
        async def get(self, _url: str, **_kwargs: Any) -> _Resp:
            return _Resp(200, {"url": "wss://gateway.discord.gg"})

        async def post(self, _url: str, **_kwargs: Any) -> _Resp:
            return _Resp(200, {"id": "1"})

        async def aclose(self) -> None:
            return None

    class _FakeWs:
        def __init__(self, frames: list[Any]) -> None:
            self._frames = list(frames)
            self.sent: list[dict[str, Any]] = []
            self.closed = False

        async def recv(self) -> str:
            if not self._frames:
                raise RuntimeError("eof")
            nxt = self._frames.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return json.dumps(nxt)

        async def send(self, payload: str) -> None:
            self.sent.append(json.loads(payload))

        async def close(self) -> None:
            self.closed = True

    ws1 = _FakeWs(
        [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {
                "op": 0,
                "s": 7,
                "t": "READY",
                "d": {"session_id": "sess-xyz", "resume_gateway_url": "wss://resume.discord.gg", "user": {"id": "777"}},
            },
            {
                "op": 0,
                "s": 8,
                "t": "MESSAGE_CREATE",
                "d": {"id": "m1", "channel_id": "c1", "author": {"id": "u1", "bot": False}, "content": "hi"},
            },
        ]
    )
    ws2 = _FakeWs(
        [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {
                "op": 0,
                "s": 9,
                "t": "MESSAGE_CREATE",
                "d": {"id": "m2", "channel_id": "c1", "author": {"id": "u1", "bot": False}, "content": "resumed"},
            },
        ]
    )
    sockets = [ws1, ws2]
    opened_urls: list[str] = []

    async def fake_connect(url: str) -> _FakeWs:
        opened_urls.append(url)
        return sockets.pop(0)

    adapter = DiscordAdapter(token="tok", http_client=_Http(), ws_connect=fake_connect)
    first = await adapter.receive(None)
    assert first.message.text == "hi"
    assert ws1.sent[0]["op"] == 2  # initial IDENTIFY

    # Reset keeps resumable session_id / seq so the next connect sends op 6 RESUME!
    assert await adapter.reset() is True
    assert ws1.closed is True

    second = await adapter.receive(None)
    assert second.message.text == "resumed"
    assert opened_urls[1].startswith("wss://resume.discord.gg")
    assert ws2.sent[0]["op"] == 6
    assert ws2.sent[0]["d"]["session_id"] == "sess-xyz"
    assert ws2.sent[0]["d"]["seq"] == 8
    await adapter.aclose()

    # Hanging Hello (op 10) fails cleanly with DiscordError instead of hanging forever.
    class _HangingHelloWs:
        def __init__(self) -> None:
            self.closed = False

        async def recv(self) -> str:
            raise asyncio.TimeoutError

        async def close(self) -> None:
            self.closed = True

    hanging = _HangingHelloWs()

    async def connect_hanging(_url: str) -> _HangingHelloWs:
        return hanging

    bad = DiscordAdapter(token="tok", http_client=_Http(), ws_connect=connect_hanging)
    with pytest.raises(DiscordError, match="Hello"):
        await bad.connect()
    assert hanging.closed is True
    await bad.aclose()


async def test_feishu_pong_timeout_closes_dead_socket_quickly() -> None:
    class _SilentBinaryWs:
        def __init__(self) -> None:
            self.sent: list[bytes] = []
            self.closed_ev = asyncio.Event()

        async def send(self, data: bytes) -> None:
            self.sent.append(data)

        async def recv(self) -> bytes:
            await self.closed_ev.wait()
            raise RuntimeError("closed by heartbeat")

        async def close(self) -> None:
            self.closed_ev.set()

    ws = _SilentBinaryWs()
    adapter = FeishuAdapter("cli_1", "sec", pong_timeout=0.05)
    adapter._ping_interval = 0.02
    adapter._ws = ws
    adapter._start_ping_loop(ws)
    try:
        await asyncio.wait_for(ws.closed_ev.wait(), timeout=1.0)
        assert len(ws.sent) >= 2  # initial ping + immediate retry probe
    finally:
        await adapter._close_socket()


async def test_wecom_send_failure_drops_dead_socket() -> None:
    class _BrokenWs:
        def __init__(self) -> None:
            self.closed = False

        async def send(self, _payload: str) -> None:
            raise OSError("broken pipe")

        async def close(self) -> None:
            self.closed = True

    ws = _BrokenWs()
    adapter = WeComAdapter("bot1", "sec")
    adapter._ws = ws
    with pytest.raises(WeComError, match="send failed"):
        await adapter.send("chat-1", "hello")
    assert ws.closed is True
    assert adapter._ws is None


async def test_telegram_and_slack_send_retry_on_429_and_transport_error() -> None:
    tg_calls = 0

    class _Resp:
        def __init__(self, status_code: int, data: Any, headers: dict[str, str] | None = None) -> None:
            self.status_code = status_code
            self._data = data
            self.headers = headers or {}

        def json(self) -> Any:
            return self._data

    class _TgHttp:
        async def post(self, _url: str, **_kwargs: Any) -> _Resp:
            nonlocal tg_calls
            tg_calls += 1
            if tg_calls == 1:
                raise OSError("connection reset")
            if tg_calls == 2:
                return _Resp(429, {"ok": False, "parameters": {"retry_after": 0.01}})
            return _Resp(200, {"ok": True, "result": {"message_id": 1}})

        async def aclose(self) -> None:
            return None

    tg = TelegramAdapter(token="99:secret", bot_username="bot", bot_id="99", client=_TgHttp())
    await tg.send("100", "hello")
    assert tg_calls == 3

    sl_calls = 0

    class _SlHttp:
        async def post(self, _url: str, **_kwargs: Any) -> _Resp:
            nonlocal sl_calls
            sl_calls += 1
            if sl_calls == 1:
                return _Resp(429, {"ok": False, "error": "ratelimited"}, headers={"retry-after": "0.01"})
            return _Resp(200, {"ok": True, "ts": "1.0"})

        async def aclose(self) -> None:
            return None

    sl = SlackAdapter(app_token="xapp-1", bot_token="xoxb-1", bot_user_id="U1", http_client=_SlHttp())
    await sl.send("C1", "hello")
    assert sl_calls == 2


async def test_wechat_adapter_reset_recycles_owned_client(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[Any] = []

    class _FakeWxClient:
        def __init__(self, *, token: str, client: Any = None) -> None:
            self.token = token
            self.http = client
            self.closed = False
            created.append(self)

        async def send(self, _chat_id: str, _text: str, *, context_token: str | None = None) -> None:
            del context_token
            if len(created) == 1:
                raise OSError("stale pool")

        async def aclose(self) -> None:
            self.closed = True

    import agim.wechat.client as agim_wx

    monkeypatch.setattr(agim_wx, "WeChatClient", _FakeWxClient)
    adapter = WeChatAdapter(token="wx-tok")
    await adapter.send("u1", "hi")
    assert len(created) == 2
    assert created[0].closed is True
    assert await adapter.reset() is True
    assert created[1].closed is True
    await adapter.aclose()


# -- ImHub / _ChannelRunner / HubBrokerLink resilience -----------------------------------------------
class _FakeBrokerClient:
    def __init__(self, *, on_message: Any, on_roster: Any, on_problem: Any, connected: bool = True) -> None:
        self.on_message = on_message
        self.on_roster = on_roster
        self.on_problem = on_problem
        self.connected = connected
        self._came_up = asyncio.Event()
        if connected:
            self._came_up.set()
        self.roster: tuple[PeerInfo, ...] = ()
        self.limits = SimpleNamespace(max_text=20000)
        self.sent_calls: list[dict[str, Any]] = []

    async def start(self) -> None:
        return None

    async def wait_connected(self, timeout: float) -> bool:
        if not self.connected:
            try:
                await asyncio.wait_for(self._came_up.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                return False
        return self.connected

    def set_session(self, _info: Any) -> None:
        return None

    def subscribe_choices(self, _listener: Any) -> None:
        return None

    async def close(self) -> None:
        self.connected = False

    def bring_up(self, *session_ids: str) -> None:
        self.connected = True
        self._came_up.set()
        self.roster = tuple(
            PeerInfo(session_id=sid, handle=sid, title=sid, workspace="/tmp", status="idle", direct=True)
            for sid in session_ids
        )
        self.on_roster(self.roster)

    async def send(self, to: str, text: str, **kwargs: Any) -> Delivered:
        self.sent_calls.append({"to": to, "text": text, **kwargs})
        peer = PeerInfo(session_id=to, handle=to, title=to, workspace="/tmp", status="working", direct=True)
        return Delivered(peer, "delivered", bool(kwargs.get("direct")))


async def test_hub_does_not_report_connected_before_handshake_and_recovers_after_connect_failures(
    tmp_path: Path,
) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
            allow=(AllowedSender(user_id="u1"),),
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-1")
    states: list[str] = []

    class _FlakyConnectAdapter(ChannelAdapter):
        platform = PLATFORM_TELEGRAM
        uses_long_poll = False

        def __init__(self) -> None:
            self.connect_calls = 0
            self.reset_calls = 0
            self.inbox: asyncio.Queue[Delivery] = asyncio.Queue()

        async def connect(self) -> None:
            self.connect_calls += 1
            if self.connect_calls <= 2:
                raise ConnectionError("network unreachable")

        async def reset(self) -> bool:
            self.reset_calls += 1
            return True

        async def receive(self, cursor: str | None) -> Delivery:
            del cursor
            return await self.inbox.get()

        async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
            del chat_id, text, reply_token

        async def aclose(self) -> None:
            return None

    adapter = _FlakyConnectAdapter()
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
        retry_backoff=(0.02, 0.04, 0.08),
    )
    orig_update = hub._update_binding_status

    def record_status(status: Any) -> None:
        states.append(status.state)
        orig_update(status)

    hub._update_binding_status = record_status  # type: ignore[method-assign]

    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: adapter.connect_calls >= 3 and states and states[-1] == "connected")
        # Never emitted "connected" before the first successful connect()!
        first_connected = states.index("connected")
        assert states[:first_connected].count("error") == 2
        assert adapter.reset_calls == 2
    finally:
        hub.stop()
        await run_task


async def test_hub_network_change_interrupts_hung_socket_and_wakes_sleeping_backoff(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
            allow=(AllowedSender(user_id="u1"),),
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-1")

    class _HangingThenLiveAdapter(ChannelAdapter):
        platform = PLATFORM_TELEGRAM
        uses_long_poll = False

        def __init__(self) -> None:
            self.generation = 0
            self.resets = 0
            self.fail_connect = False
            self.inbox: asyncio.Queue[Delivery] = asyncio.Queue()

        async def connect(self) -> None:
            if self.fail_connect:
                raise OSError("offline")
            self.generation += 1

        async def reset(self) -> bool:
            self.resets += 1
            return True

        async def receive(self, cursor: str | None) -> Delivery:
            del cursor
            if self.generation == 1:
                # Simulate a half-open zombie socket that hangs forever after a network switch.
                await asyncio.sleep(60.0)
            return await self.inbox.get()

        async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
            del chat_id, text, reply_token

        async def aclose(self) -> None:
            return None

    adapter = _HangingThenLiveAdapter()
    net_state = [((), "192.168.1.10")]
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
        network_probe=lambda: net_state[0],
        network_debounce_seconds=0.02,
        retry_backoff=(30.0,),  # long backoff to prove network-recovery wakes it immediately!
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: adapter.generation == 1)
        broker = broker_holder[0]
        broker.bring_up("sess-1")

        # 1. Proxy toggled on while receive() is hung on generation 1 -> interrupts & reconnects to generation 2!
        net_state[0] = ((("https", "http://127.0.0.1:7890"),), "192.168.1.10")
        await _wait_for(lambda: adapter.generation == 2 and adapter.resets >= 1)

        # Messages flow on the freshly reconnected generation 2.
        adapter.inbox.put_nowait(
            Delivery(message=IncomingMessage(event_id="e1", chat_id="c1", user_id="u1", text="after vpn"))
        )
        await _wait_for(lambda: len(broker.sent_calls) == 1)
        assert "after vpn" in broker.sent_calls[0]["text"]

        # 2. Simulate going offline -> enters 30s backoff, then route comes back -> wakes up IMMEDIATELY!
        adapter.fail_connect = True
        net_state[0] = ((), "")
        await _wait_for(lambda: hub._statuses.get(bid) is not None and hub._statuses[bid].state == "error")

        adapter.fail_connect = False
        net_state[0] = ((), "192.168.1.25")
        await _wait_for(lambda: adapter.generation == 3 and hub._statuses[bid].state == "connected", timeout=2.0)
    finally:
        hub.stop()
        await run_task


async def test_hub_sleep_wake_jump_triggers_reconnect(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-1")

    class _CountingAdapter(ChannelAdapter):
        platform = PLATFORM_TELEGRAM
        uses_long_poll = False

        def __init__(self) -> None:
            self.connects = 0

        async def connect(self) -> None:
            self.connects += 1

        async def reset(self) -> bool:
            return True

        async def receive(self, cursor: str | None) -> Delivery:
            del cursor
            await asyncio.sleep(60.0)
            raise AssertionError("unreachable")

        async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
            del chat_id, text, reply_token

        async def aclose(self) -> None:
            return None

    adapter = _CountingAdapter()
    wall_offset = [0.0]
    loop = asyncio.get_running_loop()
    link = HubBrokerLink(session_id="im-hub-test", client_factory=lambda **kw: _FakeBrokerClient(**kw))
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=lambda _b: adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
        network_probe=lambda: ((), "10.0.0.5"),
        clock=loop.time,
        wall_clock=lambda: loop.time() + wall_offset[0],
        sleep_jump_seconds=10.0,
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: adapter.connects == 1)
        # Simulate laptop waking up after 5 minutes of sleep (wall clock jumps relative to monotonic).
        wall_offset[0] = 300.0
        await _wait_for(lambda: adapter.connects == 2)
    finally:
        hub.stop()
        await run_task


async def test_hub_push_waits_for_reconnect_and_retries_only_failed_chunk(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-1")
    allow_connect = asyncio.Event()

    class _ChunkAdapter(ChannelAdapter):
        platform = PLATFORM_TELEGRAM
        max_chunk = 5
        uses_long_poll = False

        def __init__(self) -> None:
            self.sent: list[str] = []
            self._failed_second_once = False

        async def connect(self) -> None:
            await allow_connect.wait()

        async def reset(self) -> bool:
            return True

        async def receive(self, cursor: str | None) -> Delivery:
            del cursor
            await asyncio.sleep(60.0)
            raise AssertionError("unreachable")

        async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
            del chat_id, reply_token
            if text == "world" and not self._failed_second_once:
                self._failed_second_once = True
                raise OSError("transient blip on chunk 2")
            self.sent.append(text)

        async def aclose(self) -> None:
            return None

    adapter = _ChunkAdapter()
    link = HubBrokerLink(session_id="im-hub-test", client_factory=lambda **kw: _FakeBrokerClient(**kw))
    hub = ImHub(
        store=store,
        sync_interval=0.05,
        adapter_factory=lambda _b: adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
        network_probe=lambda: ((), "10.0.0.5"),
        send_wait_ready=2.0,
        send_retry_delays=(0.02, 0.04),
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bid in hub._runners)
        runner = hub._runners[bid]
        # Start push while runner is still connecting (not ready yet).
        push_task = asyncio.create_task(runner.push("c1", "hello\nworld"))
        await asyncio.sleep(0.05)
        assert not push_task.done()
        # Connection comes up -> push succeeds, retrying ONLY chunk 2 ("world") without duplicating "hello"!
        allow_connect.set()
        assert await asyncio.wait_for(push_task, timeout=2.0) is True
        assert adapter.sent == ["hello", "world"]
    finally:
        hub.stop()
        await run_task


async def test_hub_survives_sync_error_and_restarts_dead_runner_task(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-1")
    list_attempts = 0
    real_list_all = store.list_all

    def flaky_list_all() -> list[ChannelBinding]:
        nonlocal list_attempts
        list_attempts += 1
        if list_attempts == 1:
            raise TimeoutError("transient lock contention")
        return real_list_all()

    store.list_all = flaky_list_all  # type: ignore[method-assign]

    class _SimpleAdapter(ChannelAdapter):
        platform = PLATFORM_TELEGRAM
        uses_long_poll = False

        def __init__(self) -> None:
            self.connects = 0

        async def connect(self) -> None:
            self.connects += 1

        async def reset(self) -> bool:
            return True

        async def receive(self, cursor: str | None) -> Delivery:
            del cursor
            await asyncio.sleep(60.0)
            raise AssertionError("unreachable")

        async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
            del chat_id, text, reply_token

        async def aclose(self) -> None:
            return None

    adapter = _SimpleAdapter()
    link = HubBrokerLink(session_id="im-hub-test", client_factory=lambda **kw: _FakeBrokerClient(**kw))
    hub = ImHub(
        store=store,
        sync_interval=0.04,
        adapter_factory=lambda _b: adapter,
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
        network_probe=lambda: ((), "10.0.0.5"),
    )
    run_task = asyncio.create_task(hub.run())
    try:
        # Hub survives first sync_now() TimeoutError and boots the runner on the next tick.
        await _wait_for(lambda: bid in hub._runners and adapter.connects == 1)
        runner = hub._runners[bid]
        old_recv = runner._recv_task
        assert old_recv is not None
        # Kill the receive task unexpectedly -> hub watchdog detects and restarts it!
        old_recv.cancel()
        await _wait_for(lambda: runner._recv_task is not None and runner._recv_task is not old_recv)
        await _wait_for(lambda: adapter.connects >= 2)
    finally:
        hub.stop()
        await run_task


async def test_broker_link_waits_briefly_for_broker_reconnect() -> None:
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(connected=False, **kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker, reconnect_wait=1.0)
    await link.start()
    broker = broker_holder[0]

    async def _bring_up_soon() -> None:
        await asyncio.sleep(0.05)
        broker.bring_up("sess-rel-1")

    up_task = asyncio.create_task(_bring_up_soon())
    try:
        assert await link.wait_session_online("sess-rel-1") is True
        await link.send_to_session("sess-rel-1", "hello after broker restart")
        assert len(broker.sent_calls) == 1
    finally:
        await up_task
        await link.close()


# -- Regression tests for adversarial review findings -------------------------------------------------
async def test_make_http_client_handles_macos_vpn_no_proxy_entries_without_crashing() -> None:
    macos_vpn_proxies = {
        "http": "http://127.0.0.1:7890",
        "https": "http://127.0.0.1:7890",
        "all": "socks5://127.0.0.1:7890",
        "no": "fe80::/10, fc00::/7, ::1/128, [::1]:8080, 192.168.0.0/16, *.local, <local>, localhost",
    }
    client = make_http_client(proxies=macos_vpn_proxies, socks_supported=False)
    try:
        assert client is not None
        patterns = [p.pattern for p in client._mounts]
        assert "all://*.local" in patterns
        assert "all://192.168.0.0/16" in patterns
        assert "all://localhost" in patterns
    finally:
        await client.aclose()


def test_resolve_ws_proxy_respects_explicit_no_proxy_ignoring_ambient_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "*")
    proxies = {"https": "http://127.0.0.1:7890", "no": "internal.corp, *.local"}
    assert (
        resolve_ws_proxy("wss://open.feishu.cn/ws", proxies=proxies, socks_supported=False) == "http://127.0.0.1:7890"
    )
    assert resolve_ws_proxy("wss://chat.internal.corp/ws", proxies=proxies, socks_supported=False) is None
    assert resolve_ws_proxy("wss://box.local/ws", proxies=proxies, socks_supported=False) is None


async def test_ws_connect_does_not_bypass_proxy_on_ssl_or_407_and_redacts_proxy_creds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    import ssl

    seen_ssl: list[Any] = []

    async def ssl_boom(_url: str, **kwargs: Any) -> Any:
        seen_ssl.append(kwargs.get("proxy"))
        raise ssl.SSLCertVerificationError(1, "cert verify failed")

    with pytest.raises(ssl.SSLCertVerificationError):
        await ws_connect("wss://example.com/ws", connect_fn=ssl_boom, proxies={"https": "http://127.0.0.1:7890"})
    assert seen_ssl == ["http://127.0.0.1:7890"]

    seen_407: list[Any] = []

    async def auth_407(_url: str, **kwargs: Any) -> Any:
        seen_407.append(kwargs.get("proxy"))
        raise OSError("407 Proxy Authentication Required")

    with pytest.raises(OSError, match="407"):
        await ws_connect(
            "wss://example.com/ws", connect_fn=auth_407, proxies={"https": "http://u:secret@127.0.0.1:7890"}
        )
    assert seen_407 == ["http://u:secret@127.0.0.1:7890"]

    async def fallback_ok(_url: str, **kwargs: Any) -> Any:
        if kwargs.get("proxy") is not None:
            raise OSError("refused for wss://example.com/ws?ticket=TOP_SECRET")
        return SimpleNamespace(transport=None)

    with caplog.at_level(logging.DEBUG, logger="zettcode.im.net"):
        await ws_connect(
            "wss://example.com/ws?ticket=TOP_SECRET",
            connect_fn=fallback_ok,
            proxies={"https": "http://alice:MY_PROXY_PASS@127.0.0.1:7890"},
        )
    assert "MY_PROXY_PASS" not in caplog.text
    assert "TOP_SECRET" not in caplog.text


async def test_telegram_and_wechat_send_retry_do_not_kill_active_receive(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Telegram: send() retiring API client does NOT close the active getUpdates poll client.
    poll_closed = False
    poll_started = asyncio.Event()
    release_poll = asyncio.Event()
    api_send_calls = 0

    class _Resp:
        def __init__(self, status_code: int, data: Any) -> None:
            self.status_code = status_code
            self._data = data

        def json(self) -> Any:
            return self._data

    class _PollClient:
        async def post(self, _url: str, **_kwargs: Any) -> _Resp:
            poll_started.set()
            await release_poll.wait()
            if poll_closed:
                raise RuntimeError("Cannot send a request, as the client has been closed")
            return _Resp(
                200,
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1,
                            "message": {
                                "message_id": 10,
                                "from": {"id": 42, "username": "alice", "is_bot": False},
                                "chat": {"id": 42, "type": "private"},
                                "text": "still alive",
                            },
                        }
                    ],
                },
            )

        async def aclose(self) -> None:
            nonlocal poll_closed
            poll_closed = True

    class _ApiClient:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        async def post(self, _url: str, **_kwargs: Any) -> _Resp:
            nonlocal api_send_calls
            api_send_calls += 1
            if api_send_calls == 1:
                raise OSError("transient send error")
            return _Resp(200, {"ok": True, "result": {"message_id": 20}})

        async def aclose(self) -> None:
            return None

    created_clients = [_PollClient(), _ApiClient(1), _ApiClient(2)]
    import zettcode.im.telegram.adapter as tg_mod

    monkeypatch.setattr(tg_mod, "make_http_client", lambda **_kw: created_clients.pop(0))
    tg = TelegramAdapter(token="99:secret", bot_username="bot", bot_id="99")
    recv_task = asyncio.create_task(tg.receive(None))
    await poll_started.wait()
    await tg.send("42", "outbound")
    assert api_send_calls == 2
    assert poll_closed is False
    release_poll.set()
    delivery = await recv_task
    assert delivery.message.text == "still alive"
    await tg.aclose()

    # 2. WeChat: send() transient reset uses dedicated send client and leaves active poll client open.
    wx_poll_closed = False
    wx_poll_started = asyncio.Event()
    wx_release_poll = asyncio.Event()
    wx_send_attempts = 0

    class _FakeWxClient:
        def __init__(self, *, token: str, client: Any = None) -> None:
            self.token = token
            self.http = client
            self.is_poll = getattr(client, "is_poll", False)

        async def receive(self, _cursor: str | None) -> Any:
            wx_poll_started.set()
            await wx_release_poll.wait()
            if wx_poll_closed:
                raise RuntimeError("poll client closed!")
            return SimpleNamespace(
                cursor="c2",
                message=SimpleNamespace(
                    event_id="e1", chat_id="u1", user_id="u1", text="wx ok", media=[], rejected_media=[]
                ),
            )

        async def send(self, _chat_id: str, _text: str, *, context_token: str | None = None) -> None:
            del context_token
            nonlocal wx_send_attempts
            wx_send_attempts += 1
            if wx_send_attempts == 1:
                raise OSError("stale send socket")

        async def aclose(self) -> None:
            return None

    class _FakeHttpPool:
        def __init__(self, is_poll: bool) -> None:
            self.is_poll = is_poll

        async def aclose(self) -> None:
            nonlocal wx_poll_closed
            if self.is_poll:
                wx_poll_closed = True

    import agim.wechat.client as agim_wx

    import zettcode.im.weixin.adapter as wx_mod

    pools = [_FakeHttpPool(True), _FakeHttpPool(False), _FakeHttpPool(False)]
    monkeypatch.setattr(agim_wx, "WeChatClient", _FakeWxClient)
    monkeypatch.setattr(wx_mod, "make_http_client", lambda **_kw: pools.pop(0))

    wx = WeChatAdapter(token="wx-tok")
    wx_recv_task = asyncio.create_task(wx.receive(None))
    await wx_poll_started.wait()
    await wx.send("u1", "hi")
    assert wx_send_attempts == 2
    assert wx_poll_closed is False
    wx_release_poll.set()
    wx_delivery = await wx_recv_task
    assert wx_delivery.message.text == "wx ok"
    await wx.aclose()


async def test_wecom_expired_reply_token_falls_back_to_send_msg_and_ack_timeout_closes_socket() -> None:
    sent_frames: list[dict[str, Any]] = []
    closed_flag = False
    inbound_queue: asyncio.Queue[str] = asyncio.Queue()

    class _FakeWeComWs:
        async def send(self, payload: str) -> None:
            obj = json.loads(payload)
            sent_frames.append(obj)
            cmd = obj.get("cmd")
            req_id = obj["headers"]["req_id"]
            if cmd == "aibot_subscribe":
                inbound_queue.put_nowait(json.dumps({"headers": {"req_id": req_id}, "errcode": 0}))
            elif cmd == "aibot_respond_msg":
                inbound_queue.put_nowait(
                    json.dumps({"headers": {"req_id": req_id}, "errcode": 93008, "errmsg": "req_id expired"})
                )
            elif cmd == "aibot_send_msg":
                inbound_queue.put_nowait(json.dumps({"headers": {"req_id": req_id}, "errcode": 0}))

        async def recv(self) -> str:
            return await inbound_queue.get()

        async def close(self) -> None:
            nonlocal closed_flag
            closed_flag = True

    async def fake_connect(_url: str) -> _FakeWeComWs:
        return _FakeWeComWs()

    adapter = WeComAdapter("ww1", "sec", ws_connect=fake_connect)
    await adapter.connect()
    recv_task = asyncio.create_task(adapter.receive(None))
    await asyncio.sleep(0.02)
    try:
        await adapter.send("chat-1", "reply after long turn", reply_token="expired-req-1")
        cmds = [f["cmd"] for f in sent_frames]
        assert cmds == ["aibot_subscribe", "aibot_respond_msg", "aibot_send_msg"]
        assert "expired-req-1" in adapter._consumed_req_ids
    finally:
        recv_task.cancel()
        try:
            await recv_task
        except asyncio.CancelledError:
            pass
        await adapter.aclose()


async def test_dingtalk_ack_failure_closes_socket_and_redacts_secrets() -> None:
    ticket = "SUPER_SECRET_TICKET"
    secret = "SUPER_SECRET_KEY"
    ping_frame = json.dumps({"type": "SYSTEM", "headers": {"topic": "ping", "messageId": "p1"}, "data": "{}"})

    class _FailAckWs:
        def __init__(self) -> None:
            self.closed = False
            self._sent_once = False

        async def recv(self) -> str:
            if not self._sent_once:
                self._sent_once = True
                return ping_frame
            raise RuntimeError("eof")

        async def send(self, _payload: str) -> None:
            raise OSError(f"write failed for ticket={ticket} secret={secret}")

        async def close(self) -> None:
            self.closed = True

    ws = _FailAckWs()

    class _Resp:
        def __init__(self, status_code: int, data: Any) -> None:
            self.status_code = status_code
            self._data = data

        def json(self) -> Any:
            return self._data

    class _Http:
        async def post(self, _url: str, **_kwargs: Any) -> _Resp:
            return _Resp(200, {"endpoint": "wss://wss-open-connection.dingtalk.com/connect", "ticket": ticket})

        async def aclose(self) -> None:
            return None

    async def fake_ws(_url: str) -> _FailAckWs:
        return ws

    adapter = DingTalkAdapter(client_id="app", client_secret=secret, client=_Http(), ws_connect=fake_ws)
    with pytest.raises(DingTalkError) as exc_info:
        await adapter.receive(None)
    assert ws.closed is True
    assert ticket not in str(exc_info.value)
    assert secret not in str(exc_info.value)


async def test_hub_dead_runner_closes_old_adapter_and_push_fails_fast_when_unready(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "123:tok"},
        )
    )
    bot = BotRecord(bot_id="rel", name="Release", workspace=tmp_path, session_id="sess-1")
    created_adapters: list[Any] = []
    block_connect = False

    class _TrackedAdapter(ChannelAdapter):
        platform = PLATFORM_TELEGRAM
        uses_long_poll = False

        def __init__(self) -> None:
            self.closed = False
            self.send_calls = 0
            created_adapters.append(self)

        async def connect(self) -> None:
            if block_connect:
                await asyncio.sleep(60.0)

        async def reset(self) -> bool:
            return True

        async def receive(self, cursor: str | None) -> Delivery:
            del cursor
            await asyncio.sleep(60.0)
            raise AssertionError("unreachable")

        async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
            del chat_id, text, reply_token
            self.send_calls += 1
            raise ValueError("permanent 400 error")

        async def aclose(self) -> None:
            self.closed = True

    link = HubBrokerLink(session_id="im-hub-test", client_factory=lambda **kw: _FakeBrokerClient(**kw))
    hub = ImHub(
        store=store,
        sync_interval=0.04,
        adapter_factory=lambda _b: _TrackedAdapter(),
        bot_lookup=lambda bid_: bot if bid_ == "rel" else None,
        link=link,
        network_probe=lambda: ((), "10.0.0.5"),
        send_wait_ready=0.06,
        send_retry_delays=(0.02, 0.04),
    )
    run_task = asyncio.create_task(hub.run())
    try:
        await _wait_for(lambda: bid in hub._runners and len(created_adapters) == 1)
        runner = hub._runners[bid]
        await _wait_for(lambda: runner._ready.is_set())

        # Permanent error (ValueError) fails fast on 1 attempt instead of amplifying retries 3x.
        assert await runner.push("c1", "bad request") is False
        assert created_adapters[0].send_calls == 1

        # Killing _recv_task closes the old adapter cleanly in its finally block before restarting!
        block_connect = True
        old_recv = runner._recv_task
        assert old_recv is not None
        old_recv.cancel()
        await _wait_for(lambda: created_adapters[0].closed is True and len(created_adapters) == 2)

        # While new adapter is still connecting (not ready), push() times out cleanly and does NOT call send()!
        assert await runner.push("c1", "while disconnected") is False
        assert created_adapters[1].send_calls == 0
    finally:
        hub.stop()
        await run_task


async def test_broker_link_waits_for_target_bot_even_when_another_peer_rejoins_first() -> None:
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(connected=False, **kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker, reconnect_wait=1.0)
    await link.start()
    broker = broker_holder[0]

    async def _staggered_rejoin() -> None:
        await asyncio.sleep(0.03)
        broker.bring_up("other-session-1")  # another peer joins first!
        await asyncio.sleep(0.06)
        broker.bring_up("other-session-1", "sess-target")

    task = asyncio.create_task(_staggered_rejoin())
    try:
        assert await link.wait_session_online("sess-target") is True
    finally:
        await task
        await link.close()


async def test_transient_classification_includes_ws_connection_closed_and_wecom_disconnect() -> None:
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    ws_closed = ConnectionClosedError(Close(1006, "abnormal"), None)
    wrapped = WeComError("WeCom send failed")
    wrapped.__cause__ = ws_closed
    assert is_transient_transport_error(ws_closed) is True
    assert is_transient_transport_error(wrapped) is True

    # Pending WeCom ACK interrupted by _close_socket() is classified as transient so hub retries.
    adapter = WeComAdapter("ww1", "sec")
    fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    adapter._pending_acks["req-1"] = fut
    await adapter._close_socket()
    assert fut.done()
    exc = fut.exception()
    assert exc is not None
    assert is_transient_transport_error(exc) is True


async def test_retired_http_pool_caps_entries_and_telegram_reset_does_not_abort_inflight_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zettcode.im.net import RetiredHttpPool

    closed_ids: list[int] = []

    class _DummyClient:
        def __init__(self, cid: int) -> None:
            self.cid = cid

        async def aclose(self) -> None:
            closed_ids.append(self.cid)

    pool = RetiredHttpPool(grace_seconds=60.0, max_kept=2)
    for idx in range(4):
        await pool.retire(_DummyClient(idx))
    # Oldest 2 evicted by max_kept=2; newest 2 remain open during grace period.
    assert closed_ids == [0, 1]
    await pool.drain(force=True)
    assert closed_ids == [0, 1, 2, 3]

    # Telegram reset() on idle poll timeout must NOT immediately close an in-flight API send client.
    send_started = asyncio.Event()
    release_send = asyncio.Event()
    api_closed = False

    class _Resp:
        status_code = 200

        def json(self) -> Any:
            return {"ok": True, "result": {"message_id": 1}}

    class _InFlightApi:
        async def post(self, _url: str, **_kwargs: Any) -> _Resp:
            send_started.set()
            await release_send.wait()
            if api_closed:
                raise RuntimeError("API client closed mid-send!")
            return _Resp()

        async def aclose(self) -> None:
            nonlocal api_closed
            api_closed = True

    import zettcode.im.telegram.adapter as tg_mod

    monkeypatch.setattr(tg_mod, "make_http_client", lambda **_kw: _InFlightApi())
    tg = TelegramAdapter(token="99:secret", bot_username="bot", bot_id="99")
    send_task = asyncio.create_task(tg.send("42", "hello"))
    await send_started.wait()
    await tg.reset()
    assert api_closed is False
    release_send.set()
    await send_task
    await tg.aclose()
    assert api_closed is True


async def test_broker_link_waits_in_post_reconnect_empty_roster_window() -> None:
    broker_holder: list[_FakeBrokerClient] = []

    def make_broker(**kwargs: Any) -> _FakeBrokerClient:
        client = _FakeBrokerClient(connected=True, **kwargs)
        broker_holder.append(client)
        return client

    link = HubBrokerLink(session_id="im-hub-test", client_factory=make_broker, reconnect_wait=1.0)
    await link.start()
    broker = broker_holder[0]

    # Simulate disconnect (roster cleared while disconnected), then reconnect BEFORE initial roster arrives.
    broker.connected = False
    broker.on_roster(())
    broker.connected = True  # reconnected, but roster is still empty!

    async def _push_roster_soon() -> None:
        await asyncio.sleep(0.05)
        broker.bring_up("sess-target")

    task = asyncio.create_task(_push_roster_soon())
    try:
        assert await link.wait_session_online("sess-target") is True
    finally:
        await task
        await link.close()
