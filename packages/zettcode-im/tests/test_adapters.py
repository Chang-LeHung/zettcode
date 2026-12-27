"""Tests for Telegram, Slack, Discord, WeChat adapters, QR rendering, and Worker process control."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from zettcode.im.discord.adapter import (
    DiscordAdapter,
    DiscordError,
    discord_invite_url,
    verify_discord_token,
)
from zettcode.im.feishu.adapter import (
    DOMAIN_FEISHU,
    DOMAIN_LARK,
    FeishuAdapter,
    FeishuError,
    Pbbp2Frame,
    decode_pbbp2_frame,
    encode_pbbp2_frame,
    feishu_api_base,
    verify_feishu_credentials,
)
from zettcode.im.slack.adapter import (
    SlackAdapter,
    SlackError,
    slack_manifest_url,
    verify_slack_tokens,
)
from zettcode.im.telegram.adapter import (
    TelegramAdapter,
    TelegramError,
    verify_telegram_token,
)
from zettcode.im.wecom.adapter import (
    WeComAdapter,
    WeComError,
    decrypt_wecom_media,
    verify_wecom_credentials,
)
from zettcode.im.weixin import qr
from zettcode.im.weixin.adapter import WeChatAdapter, extract_wechat_token
from zettcode.im.worker import Worker


class _FakeResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None, content: bytes = b"", text: str = "") -> None:
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.text = text or (json.dumps(json_data) if json_data is not None else "")

    def json(self) -> Any:
        if self._json is None:
            raise ValueError("not json")
        return self._json


class _FakeHttp:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self._handler("GET", url, kwargs)

    async def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self._handler("POST", url, kwargs)

    async def aclose(self) -> None:
        return None


class _FakeWs:
    def __init__(self, frames: list[Any]) -> None:
        self._frames = list(frames)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def recv(self) -> str:
        if not self._frames:
            raise RuntimeError("socket closed")
        nxt = self._frames.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return json.dumps(nxt)

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))

    async def close(self) -> None:
        self.closed = True


# -- Telegram -----------------------------------------------------------------------------------------
async def test_telegram_verify_receive_photo_and_send() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nfake"

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if url.endswith("/getMe"):
            return _FakeResponse(200, {"ok": True, "result": {"id": 99, "username": "zett_bot", "first_name": "Zett"}})
        if url.endswith("/getUpdates"):
            return _FakeResponse(
                200,
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 500,
                            "message": {
                                "message_id": 77,
                                "from": {"id": 42, "username": "alice", "is_bot": False},
                                "chat": {"id": -1001, "type": "supergroup"},
                                "caption": "@zett_bot check this screenshot",
                                "photo": [
                                    {"file_id": "small", "file_size": 100},
                                    {"file_id": "large", "file_size": 500},
                                ],
                            },
                        }
                    ],
                },
            )
        if url.endswith("/getFile"):
            assert kwargs["json"]["file_id"] == "large"
            return _FakeResponse(200, {"ok": True, "result": {"file_path": "photos/pic.png"}})
        if "/file/bot" in url:
            return _FakeResponse(200, content=png_bytes)
        if url.endswith("/sendMessage") or url.endswith("/sendChatAction"):
            return _FakeResponse(200, {"ok": True, "result": {"message_id": 88}})
        raise AssertionError(f"unexpected call {method} {url}")

    http = _FakeHttp(handler)
    info = await verify_telegram_token("99:secret", client=http)
    assert info.handle == "@zett_bot"
    assert info.link == "https://t.me/zett_bot"

    adapter = TelegramAdapter(token="99:secret", client=http)
    delivery = await adapter.receive(None)
    assert delivery.cursor == "501"
    msg = delivery.message
    assert msg.is_group is True
    assert msg.mentioned is True
    assert msg.text == "check this screenshot"
    assert msg.user_name == "@alice"
    # Media is deferred until after authorization: receive() must NOT download bytes yet.
    assert msg.media == ()
    assert len(msg.pending_media) == 1
    assert not any(c[1].endswith("/getFile") for c in http.calls)

    fetched = await adapter.fetch_media(msg.pending_media[0])
    assert fetched is not None and fetched.data == png_bytes and fetched.media_type == "image/png"

    await adapter.send_typing("-1001")
    await adapter.send("-1001", "looks good", reply_token="77")
    send_calls = [c for c in http.calls if c[1].endswith("/sendMessage")]
    assert send_calls[0][2]["json"]["reply_to_message_id"] == 77


async def test_telegram_errors_redact_secret_token() -> None:
    def boom(_m: str, _u: str, _k: dict[str, Any]) -> _FakeResponse:
        raise RuntimeError("failed POST https://api.telegram.org/bot99:SUPER_SECRET/getUpdates")

    http = _FakeHttp(boom)
    adapter = TelegramAdapter(token="99:SUPER_SECRET", bot_username="zett_bot", bot_id="99", client=http)
    with pytest.raises(TelegramError) as exc_info:
        await adapter.receive(None)
    assert "SUPER_SECRET" not in str(exc_info.value)
    assert "/bot<redacted>/" in str(exc_info.value)


async def test_telegram_409_conflict_reports_clear_error() -> None:
    http = _FakeHttp(lambda m, u, k: _FakeResponse(409, {"ok": False, "description": "Conflict"}))
    adapter = TelegramAdapter(token="99:secret", bot_username="zett_bot", bot_id="99", client=http)
    with pytest.raises(TelegramError, match="409 Conflict"):
        await adapter.receive(None)


# -- Slack --------------------------------------------------------------------------------------------
async def test_slack_manifest_verify_socket_ack_and_reply() -> None:
    url = slack_manifest_url("Release Bot")
    decoded = unquote(url)
    assert "socket_mode_enabled: true" in decoded
    assert "Release Bot" in decoded

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if url.endswith("/auth.test"):
            return _FakeResponse(
                200, {"ok": True, "user_id": "U_BOT", "bot_id": "B_BOT", "team": "Acme", "user": "zett"}
            )
        if url.endswith("/apps.connections.open"):
            return _FakeResponse(200, {"ok": True, "url": "wss://slack.example/socket"})
        if url.endswith("/chat.postMessage"):
            return _FakeResponse(200, {"ok": True, "ts": "1700.2"})
        raise AssertionError(f"unexpected {method} {url}")

    http = _FakeHttp(handler)
    info = await verify_slack_tokens("xapp-1-abc", "xoxb-xyz", client=http)
    assert info.handle == "@zett (Acme)"

    ws = _FakeWs(
        [
            # Bot's own message must be ignored after ACK.
            {
                "envelope_id": "env-0",
                "type": "events_api",
                "payload": {
                    "event": {"type": "message", "bot_id": "B_BOT", "user": "U_BOT", "channel": "C1", "text": "echo"}
                },
            },
            # Real channel mention.
            {
                "envelope_id": "env-1",
                "type": "events_api",
                "payload": {
                    "event_id": "Ev1",
                    "event": {
                        "type": "app_mention",
                        "user": "U_ALICE",
                        "channel": "C1",
                        "channel_type": "channel",
                        "text": "<@U_BOT> run tests",
                        "ts": "1700.1",
                    },
                },
            },
        ]
    )

    async def fake_connect(_url: str) -> _FakeWs:
        return ws

    adapter = SlackAdapter(
        app_token="xapp-1-abc",
        bot_token="xoxb-xyz",
        bot_user_id="U_BOT",
        http_client=http,
        ws_connect=fake_connect,
    )
    delivery = await adapter.receive(None)
    assert ws.sent == [{"envelope_id": "env-0"}, {"envelope_id": "env-1"}]
    assert delivery.message.text == "run tests"
    assert delivery.message.mentioned is True
    assert delivery.message.is_group is True
    assert delivery.message.reply_token == "1700.1"

    await adapter.send("C1", "all green", reply_token="1700.1")
    post_calls = [c for c in http.calls if c[1].endswith("/chat.postMessage")]
    assert post_calls[0][2]["json"]["thread_ts"] == "1700.1"
    await adapter.aclose()


async def test_slack_verify_rejects_bad_prefixes() -> None:
    with pytest.raises(SlackError, match="xapp-"):
        await verify_slack_tokens("bad-app", "xoxb-ok")
    with pytest.raises(SlackError, match="xoxb-"):
        await verify_slack_tokens("xapp-ok", "bad-bot")


async def test_media_download_blocks_untrusted_ssrf_hosts() -> None:
    from zettcode.im.adapter import PendingMedia

    called: list[str] = []
    http = _FakeHttp(lambda _m, u, _k: (called.append(u), _FakeResponse(200, content=b"secret"))[1])
    slack = SlackAdapter(app_token="xapp-1", bot_token="xoxb-1", bot_user_id="U1", http_client=http)
    assert (
        await slack.fetch_media(PendingMedia(kind="image", ref="https://evil.example/img.png", media_type="image/png"))
        is None
    )
    assert (
        await slack.fetch_media(
            PendingMedia(kind="image", ref="http://files.slack.com/img.png", media_type="image/png")
        )
        is None
    )
    assert called == []

    dc = DiscordAdapter(token="tok", bot_user_id="1", http_client=http)
    assert (
        await dc.fetch_media(PendingMedia(kind="image", ref="https://169.254.169.254/latest", media_type="image/png"))
        is None
    )
    assert called == []


# -- Discord ------------------------------------------------------------------------------------------
async def test_discord_verify_gateway_dispatch_and_4014_error() -> None:
    def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if url.endswith("/users/@me"):
            return _FakeResponse(200, {"id": "777", "username": "zett_dc"})
        if url.endswith("/gateway/bot"):
            return _FakeResponse(200, {"url": "wss://gateway.discord.gg"})
        if url.endswith("/channels/900/messages"):
            return _FakeResponse(200, {"id": "901"})
        if url.endswith("/channels/900/typing"):
            return _FakeResponse(204, {})
        raise AssertionError(f"unexpected {method} {url}")

    http = _FakeHttp(handler)
    info = await verify_discord_token("secret-token", client=http)
    assert info.handle == "@zett_dc"
    assert "client_id=777" in info.invite_url
    assert discord_invite_url("777") == info.invite_url

    ws = _FakeWs(
        [
            {"op": 10, "d": {"heartbeat_interval": 45000}},
            {
                "op": 0,
                "s": 1,
                "t": "READY",
                "d": {"session_id": "s1", "resume_gateway_url": "wss://resume", "user": {"id": "777"}},
            },
            # Bot message ignored.
            {
                "op": 0,
                "s": 2,
                "t": "MESSAGE_CREATE",
                "d": {"id": "m0", "channel_id": "900", "author": {"id": "777", "bot": True}, "content": "hi"},
            },
            # Real DM message.
            {
                "op": 0,
                "s": 3,
                "t": "MESSAGE_CREATE",
                "d": {
                    "id": "m1",
                    "channel_id": "900",
                    "author": {"id": "555", "username": "alice", "bot": False},
                    "content": "status?",
                    "attachments": [],
                },
            },
        ]
    )

    async def fake_connect(_url: str) -> _FakeWs:
        return ws

    adapter = DiscordAdapter(token="secret-token", http_client=http, ws_connect=fake_connect)
    delivery = await adapter.receive(None)
    assert ws.sent[0]["op"] == 2
    assert delivery.message.text == "status?"
    assert delivery.message.user_name == "@alice"
    assert delivery.message.is_group is False

    await adapter.send_typing("900")
    await adapter.send("900", "online!", reply_token="m1")
    post_calls = [c for c in http.calls if c[1].endswith("/channels/900/messages")]
    assert post_calls[0][2]["json"]["message_reference"]["message_id"] == "m1"
    await adapter.aclose()

    # Code 4014 gives explicit Message Content Intent guidance.
    class _Close4014(Exception):
        code = 4014

    ws_4014 = _FakeWs([{"op": 10, "d": {"heartbeat_interval": 45000}}, _Close4014("disallowed")])

    async def fake_connect_4014(_url: str) -> _FakeWs:
        return ws_4014

    bad_adapter = DiscordAdapter(token="secret-token", http_client=http, ws_connect=fake_connect_4014)
    with pytest.raises(DiscordError, match="Message Content Intent"):
        await bad_adapter.receive(None)
    await bad_adapter.aclose()


# -- WeChat, QR & Worker ------------------------------------------------------------------------------
async def test_wechat_adapter_and_token_extraction() -> None:
    assert extract_wechat_token({"secrets": {"bot_token": "tok-1"}}) == "tok-1"
    assert extract_wechat_token({"bot_token": "tok-2"}) == "tok-2"

    sent: list[tuple[str, str, str | None]] = []

    class _FakeWx:
        async def receive(self, cursor: str | None) -> Any:
            del cursor
            from types import SimpleNamespace

            return SimpleNamespace(
                cursor="c2",
                message=SimpleNamespace(
                    event_id="e1",
                    chat_id="u1",
                    user_id="u1",
                    text="hello wx",
                    media=[],
                    rejected_media=[],
                    reply_token="rt-1",
                ),
            )

        async def send(self, chat_id: str, text: str, *, context_token: str | None = None) -> None:
            sent.append((chat_id, text, context_token))

        async def aclose(self) -> None:
            return None

    adapter = WeChatAdapter(token="tok-1", client=_FakeWx())
    delivery = await adapter.receive(None)
    assert delivery.cursor == "c2" and delivery.message.text == "hello wx"
    await adapter.send("u1", "hi", reply_token="rt-1")
    assert sent == [("u1", "hi", "rt-1")]
    await adapter.aclose()


def test_qr_render_and_worker_lifecycle(tmp_path: Path) -> None:
    drawn = qr.render("https://example.com/login?code=abc")
    lines = drawn.splitlines()
    assert len(lines) > 5
    assert {len(line) for line in lines} == {len(lines[0])}
    assert set("".join(lines)) <= set(" \u2580\u2584\u2588")
    with pytest.raises(ValueError):
        qr.render("  ")

    worker = Worker(tmp_path)
    assert not worker.running() and worker.pid() is None
    assert worker.stop() == "no bridge is running"

    import subprocess

    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import sys, time\n"
            "from pathlib import Path\n"
            "from zettcode.filelock import SingletonLock\n"
            "lock = SingletonLock(Path(sys.argv[1]))\n"
            "assert lock.acquire()\n"
            "print('held', flush=True)\n"
            "time.sleep(30)\n",
            str(worker.lock),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "held"
        worker.pid_file.write_text(str(proc.pid), encoding="utf-8")
        for _ in range(50):
            if worker.running():
                break
            time.sleep(0.02)
        assert worker.running() and worker.pid() == proc.pid
    finally:
        proc.kill()
        proc.wait()


# -- Feishu / Lark ------------------------------------------------------------------------------------
def test_feishu_pbbp2_frame_roundtrip() -> None:
    original = Pbbp2Frame(
        seq_id=42,
        log_id=987654321,
        service=33554678,
        method=1,
        headers=[("type", "event"), ("message_id", "mid-1"), ("sum", "1"), ("seq", "0")],
        payload_encoding="utf8",
        payload_type="json",
        payload=b'{"hello":"world"}',
        log_id_new="trace-abc",
    )
    encoded = encode_pbbp2_frame(original)
    decoded = decode_pbbp2_frame(encoded)
    assert decoded.seq_id == 42
    assert decoded.log_id == 987654321
    assert decoded.service == 33554678
    assert decoded.method == 1
    assert decoded.headers == original.headers
    assert decoded.payload_encoding == "utf8"
    assert decoded.payload_type == "json"
    assert decoded.payload == b'{"hello":"world"}'
    assert decoded.log_id_new == "trace-abc"
    assert feishu_api_base(DOMAIN_FEISHU) == "https://open.feishu.cn"
    assert feishu_api_base(DOMAIN_LARK) == "https://open.larksuite.com"


async def test_feishu_verify_receive_ack_media_and_send() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nfake-feishu-png"
    token_calls = 0

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        nonlocal token_calls
        if url.endswith("/open-apis/auth/v3/tenant_access_token/internal"):
            token_calls += 1
            body = kwargs["json"]
            if body["app_secret"] != "good-secret":
                return _FakeResponse(200, {"code": 10003, "msg": "invalid secret"})
            return _FakeResponse(200, {"code": 0, "tenant_access_token": f"t-{token_calls}", "expire": 7200})
        if url.endswith("/callback/ws/endpoint"):
            return _FakeResponse(
                200,
                {
                    "code": 0,
                    "data": {
                        "URL": "wss://msg-frontier.feishu.cn/ws/v2?service_id=1234",
                        "ClientConfig": {"PingInterval": 60},
                    },
                },
            )
        if url.endswith("/open-apis/bot/v3/info/"):
            return _FakeResponse(200, {"code": 0, "bot": {"open_id": "ou_bot", "app_name": "ZettFeishu"}})
        if "/resources/img_key_1?type=image" in url:
            return _FakeResponse(200, content=png_bytes)
        if url.endswith("/open-apis/im/v1/messages/om_1/reply"):
            return _FakeResponse(200, {"code": 0, "data": {"message_id": "om_reply_1"}})
        if url.endswith("/open-apis/im/v1/messages?receive_id_type=chat_id"):
            return _FakeResponse(200, {"code": 0, "data": {"message_id": "om_push_1"}})
        raise AssertionError(f"unexpected {method} {url}")

    http = _FakeHttp(handler)
    with pytest.raises(FeishuError, match="rejected"):
        await verify_feishu_credentials("cli_123", "bad-secret", client=http)

    info = await verify_feishu_credentials("cli_123", "good-secret", domain=DOMAIN_FEISHU, client=http)
    assert info.bot_open_id == "ou_bot"
    assert info.handle == "ZettFeishu (Feishu)"

    event_json = json.dumps(
        {
            "schema": "2.0",
            "header": {"event_id": "ev-1", "event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_alice"}},
                "message": {
                    "message_id": "om_1",
                    "chat_id": "oc_grp1",
                    "chat_type": "group",
                    "message_type": "post",
                    "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}}],
                    "content": json.dumps(
                        {
                            "title": "Bug",
                            "content": [
                                [{"tag": "text", "text": "@_user_1 check screenshot"}],
                                [{"tag": "img", "image_key": "img_key_1"}],
                            ],
                        }
                    ),
                },
            },
        }
    ).encode("utf-8")
    half = len(event_json) // 2

    class _BinaryWs:
        def __init__(self, frames: list[bytes]) -> None:
            self._frames = list(frames)
            self.sent: list[bytes] = []

        async def recv(self) -> bytes:
            if not self._frames:
                raise RuntimeError("closed")
            return self._frames.pop(0)

        async def send(self, data: bytes) -> None:
            self.sent.append(data)

        async def close(self) -> None:
            return None

    ws = _BinaryWs(
        [
            encode_pbbp2_frame(
                Pbbp2Frame(
                    seq_id=10,
                    log_id=1,
                    service=1234,
                    method=1,
                    headers=[("type", "event"), ("message_id", "m1"), ("sum", "2"), ("seq", "0")],
                    payload=event_json[:half],
                )
            ),
            encode_pbbp2_frame(
                Pbbp2Frame(
                    seq_id=11,
                    log_id=1,
                    service=1234,
                    method=1,
                    headers=[("type", "event"), ("message_id", "m1"), ("sum", "2"), ("seq", "1")],
                    payload=event_json[half:],
                )
            ),
        ]
    )

    async def fake_ws_connect(_url: str) -> _BinaryWs:
        return ws

    adapter = FeishuAdapter("cli_123", "good-secret", client=http, ws_connect=fake_ws_connect)
    delivery = await adapter.receive(None)
    assert delivery.message.event_id == "ev-1"
    assert delivery.message.chat_id == "oc_grp1"
    assert delivery.message.user_id == "ou_alice"
    assert delivery.message.is_group is True
    assert delivery.message.mentioned is True
    assert "check screenshot" in delivery.message.text
    assert "@_user_1" not in delivery.message.text
    assert len(delivery.message.pending_media) == 1
    assert len(ws.sent) == 2
    ack_decoded = decode_pbbp2_frame(ws.sent[-1])
    assert json.loads(ack_decoded.payload.decode("utf-8")) == {"code": 200}

    media = await adapter.fetch_media(delivery.message.pending_media[0])
    assert media is not None and media.data == png_bytes and media.media_type == "image/png"

    await adapter.send("oc_grp1", "reply body", reply_token="om_1")
    await adapter.send("oc_grp1", "proactive update", reply_token=None)
    assert any(url.endswith("/open-apis/im/v1/messages/om_1/reply") for _, url, _ in http.calls)
    assert any(url.endswith("/open-apis/im/v1/messages?receive_id_type=chat_id") for _, url, _ in http.calls)
    await adapter.aclose()


# -- WeCom (企业微信) ---------------------------------------------------------------------------------
def test_wecom_aes_media_decrypt_roundtrip() -> None:
    import base64

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    raw_key = b"0123456789abcdef0123456789abcdef"
    aeskey = base64.b64encode(raw_key).decode("ascii").rstrip("=")
    plain = b"\x89PNG\r\n\x1a\nhello-wecom-image"
    pad_len = 16 - (len(plain) % 16)
    padded = plain + bytes([pad_len] * pad_len)
    encryptor = Cipher(algorithms.AES(raw_key), modes.CBC(raw_key[:16])).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    assert decrypt_wecom_media(ciphertext, aeskey) == plain
    # Wrong key / invalid padding returns None rather than corrupt bytes.
    wrong_key = base64.b64encode(b"ffffffffffffffffffffffffffffffff").decode("ascii").rstrip("=")
    assert decrypt_wecom_media(ciphertext, wrong_key) is None


async def test_wecom_verify_receive_respond_and_proactive_send() -> None:
    import base64

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    class _WeComFakeWs:
        def __init__(self, *, reject: bool = False, extra_frames: list[dict[str, Any]] | None = None) -> None:
            self.reject = reject
            self.sent: list[dict[str, Any]] = []
            self._queue: list[dict[str, Any]] = list(extra_frames or [])

        async def send(self, payload: str) -> None:
            obj = json.loads(payload)
            self.sent.append(obj)
            if obj.get("cmd") == "aibot_subscribe":
                req_id = obj["headers"]["req_id"]
                self._queue.insert(
                    0,
                    {
                        "headers": {"req_id": req_id},
                        "errcode": 40001 if self.reject else 0,
                        "errmsg": "invalid secret" if self.reject else "ok",
                    },
                )

        async def recv(self) -> str:
            if not self._queue:
                raise RuntimeError("closed")
            return json.dumps(self._queue.pop(0))

        async def close(self) -> None:
            return None

    async def connect_reject(_url: str) -> _WeComFakeWs:
        return _WeComFakeWs(reject=True)

    with pytest.raises(WeComError, match="rejected"):
        await verify_wecom_credentials("wwbot_1", "bad-sec", ws_connect=connect_reject)

    async def connect_ok(_url: str) -> _WeComFakeWs:
        return _WeComFakeWs(reject=False)

    info = await verify_wecom_credentials("wwbot_1", "good-sec", ws_connect=connect_ok)
    assert info.handle == "wwbot_1"

    raw_key = b"fedcba9876543210fedcba9876543210"
    aeskey = base64.b64encode(raw_key).decode("ascii").rstrip("=")
    png_bytes = b"\x89PNG\r\n\x1a\nwecom-pic"
    pad = 16 - (len(png_bytes) % 16)
    enc = Cipher(algorithms.AES(raw_key), modes.CBC(raw_key[:16])).encryptor()
    cipher_png = enc.update(png_bytes + bytes([pad] * pad)) + enc.finalize()

    http = _FakeHttp(lambda _m, _u, _k: _FakeResponse(200, content=cipher_png))
    live_ws = _WeComFakeWs(
        extra_frames=[
            {
                "cmd": "aibot_msg_callback",
                "headers": {"req_id": "req-99"},
                "body": {
                    "msgid": "wm-1",
                    "chattype": "group",
                    "chatid": "wr_chat_1",
                    "from": {"userid": "ZhangSan"},
                    "msgtype": "mixed",
                    "mixed": {
                        "msg_item": [
                            {"msgtype": "text", "text": {"content": "@Bot inspect this"}},
                            {
                                "msgtype": "image",
                                "image": {"url": "https://wework.qpic.cn/pic/1", "aeskey": aeskey},
                            },
                        ]
                    },
                },
            }
        ]
    )

    async def connect_live(_url: str) -> _WeComFakeWs:
        return live_ws

    adapter = WeComAdapter("wwbot_1", "good-sec", client=http, ws_connect=connect_live)
    delivery = await adapter.receive(None)
    assert delivery.message.event_id == "wm-1"
    assert delivery.message.chat_id == "wr_chat_1"
    assert delivery.message.user_id == "ZhangSan"
    assert delivery.message.is_group is True
    assert delivery.message.mentioned is True
    assert delivery.message.text == "inspect this"
    assert delivery.message.reply_token == "req-99"
    assert len(delivery.message.pending_media) == 1

    media = await adapter.fetch_media(delivery.message.pending_media[0])
    assert media is not None and media.data == png_bytes and media.media_type == "image/png"

    await adapter.send("wr_chat_1", "first answer", reply_token="req-99")
    await adapter.send("wr_chat_1", "second chunk", reply_token="req-99")
    await adapter.send("wr_chat_1", "async task done", reply_token=None)

    cmds = [f["cmd"] for f in live_ws.sent]
    assert cmds == ["aibot_subscribe", "aibot_respond_msg", "aibot_send_msg", "aibot_send_msg"]
    assert live_ws.sent[1]["headers"]["req_id"] == "req-99"
    assert live_ws.sent[1]["body"]["stream"]["finish"] is True
    assert live_ws.sent[2]["body"]["msgtype"] == "markdown"
    assert live_ws.sent[3]["body"]["chatid"] == "wr_chat_1"
    await adapter.aclose()
