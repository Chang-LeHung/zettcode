"""Unit tests for the DingTalk (钉钉) Stream Mode WebSocket + OpenAPI adapter."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from zettcode.im.adapter import PLATFORM_DINGTALK, PLATFORMS, PendingMedia
from zettcode.im.bindings import ChannelBinding, credential_account_key
from zettcode.im.dingtalk.adapter import (
    DingTalkAdapter,
    DingTalkError,
    verify_dingtalk_credentials,
)
from zettcode.im.hub import build_adapter, parse_proactive_target


class _FakeResp:
    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.content = content
        self.headers = headers or {}

    def json(self) -> Any:
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


class _FakeHttp:
    def __init__(
        self,
        post_handler: Any = None,
        get_handler: Any = None,
    ) -> None:
        self.posts: list[tuple[str, dict[str, str], Any]] = []
        self.gets: list[tuple[str, dict[str, str]]] = []
        self._post_handler = post_handler
        self._get_handler = get_handler
        self.closed = False

    async def post(self, url: str, *, headers: dict[str, str] | None = None, json: Any = None) -> _FakeResp:
        hdrs = dict(headers or {})
        self.posts.append((url, hdrs, json))
        if self._post_handler is not None:
            return await self._post_handler(url, hdrs, json)
        return _FakeResp(200, {"errcode": 0})

    async def get(self, url: str, *, headers: dict[str, str] | None = None) -> _FakeResp:
        hdrs = dict(headers or {})
        self.gets.append((url, hdrs))
        if self._get_handler is not None:
            return await self._get_handler(url, hdrs)
        return _FakeResp(404)

    async def aclose(self) -> None:
        self.closed = True


class _FakeWs:
    def __init__(self, frames: list[str]) -> None:
        self._frames = list(frames)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def recv(self) -> str:
        if not self._frames:
            raise RuntimeError("socket EOF")
        return self._frames.pop(0)

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self.closed = True


async def test_verify_dingtalk_credentials_validates_and_redacts_secret() -> None:
    with pytest.raises(DingTalkError, match="Client ID"):
        await verify_dingtalk_credentials("", "sec")
    with pytest.raises(DingTalkError, match="Client Secret"):
        await verify_dingtalk_credentials("ding_key", "")

    async def fail_post(_url: str, _hdrs: dict[str, str], _body: Any) -> _FakeResp:
        return _FakeResp(400, {"code": "InvalidAppSecret", "message": "bad secret super-secret-val"})

    with pytest.raises(DingTalkError) as exc_info:
        await verify_dingtalk_credentials("ding_key", "super-secret-val", client=_FakeHttp(fail_post))
    assert "super-secret-val" not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)

    async def ok_post(url: str, _hdrs: dict[str, str], body: Any) -> _FakeResp:
        assert url.endswith("/v1.0/oauth2/accessToken")
        assert body == {"appKey": "ding_key", "appSecret": "good-sec"}
        return _FakeResp(200, {"accessToken": "tok-1", "expireIn": 7200})

    info = await verify_dingtalk_credentials("ding_key", "good-sec", client=_FakeHttp(ok_post))
    assert info.client_id == "ding_key"
    assert info.handle == "ding_key"


async def test_dingtalk_stream_receive_ping_callback_richtext_and_disconnect() -> None:
    webhook_url = "https://oapi.dingtalk.com/robot/sendBySession?session=abc123"
    future_ms = int((time.time() + 600) * 1000)

    ping_frame = json.dumps(
        {
            "type": "SYSTEM",
            "headers": {"topic": "ping", "messageId": "sys-ping-1"},
            "data": '{"opaque":"hb-42"}',
        }
    )
    dm_text_frame = json.dumps(
        {
            "type": "CALLBACK",
            "headers": {"topic": "/v1.0/im/bot/messages/get", "messageId": "cb-1"},
            "data": json.dumps(
                {
                    "msgId": "msg-dm-1",
                    "conversationId": "cid-dm-1",
                    "conversationType": "1",
                    "senderStaffId": "staff-alice",
                    "senderNick": "Alice",
                    "msgtype": "text",
                    "text": {"content": "hello bot"},
                    "sessionWebhook": webhook_url,
                    "sessionWebhookExpiredTime": future_ms,
                }
            ),
        }
    )
    group_rich_frame = json.dumps(
        {
            "type": "CALLBACK",
            "headers": {"topic": "/v1.0/im/bot/messages/get", "messageId": "cb-2"},
            "data": json.dumps(
                {
                    "msgId": "msg-grp-2",
                    "conversationId": "cid-grp-9",
                    "conversationType": "2",
                    "senderStaffId": "staff-bob",
                    "senderNick": "Bob",
                    "msgtype": "richText",
                    "content": {
                        "richText": [
                            {"text": "@ZettBot check this screenshot"},
                            {"downloadCode": "dl-pic-1", "type": "picture"},
                        ]
                    },
                    "sessionWebhook": webhook_url,
                    "sessionWebhookExpiredTime": future_ms,
                }
            ),
        }
    )
    disconnect_frame = json.dumps(
        {
            "type": "SYSTEM",
            "headers": {"topic": "disconnect", "messageId": "sys-dc-1"},
            "data": "{}",
        }
    )

    ws = _FakeWs([ping_frame, dm_text_frame, group_rich_frame, disconnect_frame])
    opened_urls: list[str] = []

    async def ws_connect(url: str) -> _FakeWs:
        opened_urls.append(url)
        return ws

    async def post_handler(url: str, _hdrs: dict[str, str], body: Any) -> _FakeResp:
        if url.endswith("/v1.0/gateway/connections/open"):
            assert body["clientId"] == "ding_app"
            assert body["subscriptions"] == [{"type": "CALLBACK", "topic": "/v1.0/im/bot/messages/get"}]
            return _FakeResp(
                200,
                {"endpoint": "wss://wss-open-connection.dingtalk.com/connect", "ticket": "tk-99"},
            )
        return _FakeResp(200, {"errcode": 0})

    http = _FakeHttp(post_handler)
    adapter = DingTalkAdapter(
        client_id="ding_app",
        client_secret="ding_sec",
        client=http,
        ws_connect=ws_connect,
    )

    first = await adapter.receive(None)
    assert opened_urls == ["wss://wss-open-connection.dingtalk.com/connect?ticket=tk-99"]
    assert first.message.event_id == "msg-dm-1"
    assert first.message.chat_id == "cid-dm-1"
    assert first.message.user_id == "staff-alice"
    assert first.message.user_name == "Alice"
    assert first.message.text == "hello bot"
    assert first.message.is_group is False
    assert first.message.reply_token == webhook_url

    # Ping was echoed back with opaque payload and callback was ACKed.
    assert ws.sent[0]["headers"]["messageId"] == "sys-ping-1"
    assert ws.sent[0]["data"] == '{"opaque":"hb-42"}'
    assert ws.sent[1]["headers"]["messageId"] == "cb-1"
    assert ws.sent[1]["code"] == 200

    second = await adapter.receive(None)
    assert second.message.is_group is True
    assert second.message.mentioned is True
    assert second.message.text == "check this screenshot"
    assert len(second.message.pending_media) == 1
    assert second.message.pending_media[0].ref == "dl-pic-1"

    # Disconnect frame closes the socket and raises so hub reconnects.
    with pytest.raises(DingTalkError, match="disconnect"):
        await adapter.receive(None)
    assert ws.closed is True
    await adapter.aclose()


async def test_dingtalk_rejects_untrusted_ws_endpoint() -> None:
    async def bad_open(_url: str, _hdrs: dict[str, str], _body: Any) -> _FakeResp:
        return _FakeResp(200, {"endpoint": "wss://evil.example.com/connect", "ticket": "tk"})

    adapter = DingTalkAdapter(client_id="ding_app", client_secret="ding_sec", client=_FakeHttp(bad_open))
    with pytest.raises(DingTalkError, match="untrusted"):
        await adapter.receive(None)


async def test_dingtalk_send_webhook_then_openapi_fallback_and_media_download() -> None:
    webhook_url = "https://oapi.dingtalk.com/robot/sendBySession?session=live"
    token_calls = 0
    webhook_should_fail = False
    png_bytes = b"\x89PNG\r\n\x1a\ndingtalk-img"

    async def post_handler(url: str, hdrs: dict[str, str], body: Any) -> _FakeResp:
        nonlocal token_calls
        if url == webhook_url:
            if webhook_should_fail:
                return _FakeResp(200, {"errcode": 310000, "errmsg": "session expired"})
            assert body["msgtype"] == "markdown"
            return _FakeResp(200, {"errcode": 0})
        if url.endswith("/v1.0/oauth2/accessToken"):
            token_calls += 1
            return _FakeResp(200, {"accessToken": f"tok-{token_calls}", "expireIn": 7200})
        if url.endswith("/v1.0/robot/oToMessages/batchSend"):
            # Force a 401 on the first token to verify automatic refresh retry.
            if hdrs.get("x-acs-dingtalk-access-token") == "tok-1":
                return _FakeResp(401, {"code": "InvalidAuthentication", "message": "expired"})
            assert body["userIds"] == ["staff-alice"]
            assert body["robotCode"] == "ding_app"
            return _FakeResp(200, {"processQueryKey": "pqk-1"})
        if url.endswith("/v1.0/robot/groupMessages/send"):
            assert body["openConversationId"] == "cid-grp-9"
            return _FakeResp(200, {"processQueryKey": "pqk-2"})
        if url.endswith("/v1.0/robot/messageFiles/download"):
            if body["downloadCode"] == "evil-ssrf":
                return _FakeResp(200, {"downloadUrl": "https://evil.example.com/p.png"})
            return _FakeResp(200, {"downloadUrl": "https://static.dingtalk.com/media/pic.png"})
        return _FakeResp(404)

    async def get_handler(url: str, _hdrs: dict[str, str]) -> _FakeResp:
        if url == "https://static.dingtalk.com/media/pic.png":
            return _FakeResp(200, content=png_bytes)
        return _FakeResp(404)

    http = _FakeHttp(post_handler, get_handler)
    adapter = DingTalkAdapter(
        client_id="ding_app",
        client_secret="ding_sec",
        client=http,
        chat_senders={"cid-dm-1": "staff-alice"},
    )

    # 1. Fast path via sessionWebhook.
    await adapter.send("cid-dm-1", "# Report\nAll checks passed", reply_token=webhook_url)
    assert http.posts[-1][0] == webhook_url
    assert http.posts[-1][2]["markdown"]["title"] == "Report"

    # 2. Expired webhook falls back to OpenAPI DM send with automatic 401 token refresh.
    webhook_should_fail = True
    await adapter.send("cid-dm-1", "Follow-up message", reply_token=webhook_url)
    assert any(u.endswith("/v1.0/robot/oToMessages/batchSend") for u, _, _ in http.posts)
    assert token_calls == 2

    # 3. Unknown group conversationId sends via OpenAPI groupMessages/send.
    await adapter.send("cid-grp-9", "Group broadcast")
    assert http.posts[-1][0].endswith("/v1.0/robot/groupMessages/send")

    # 4. Media download fetches signed URL and validates host.
    att = await adapter.fetch_media(PendingMedia(kind="image", ref="dl-ok", filename="a.png"))
    assert att is not None
    assert att.media_type == "image/png"
    assert att.data == png_bytes

    blocked = await adapter.fetch_media(PendingMedia(kind="image", ref="evil-ssrf", filename="bad.png"))
    assert blocked is None


def test_dingtalk_registration_build_adapter_and_proactive_target() -> None:
    assert PLATFORM_DINGTALK in PLATFORMS
    assert parse_proactive_target("[dingtalk] Done") == ("dingtalk", None, "Done")
    assert parse_proactive_target("[dingtalk:cid-1] Hello") == ("dingtalk", "cid-1", "Hello")
    assert credential_account_key(PLATFORM_DINGTALK, {"client_id": "ding_key_1", "client_secret": "s"}) == "ding_key_1"

    binding = ChannelBinding(
        binding_id="ops:dingtalk",
        bot_id="ops",
        platform=PLATFORM_DINGTALK,
        credentials={"client_id": "ding_key_1", "client_secret": "ding_sec_1"},
        chat_senders={"cid-1": "staff-1"},
        chat_kinds={"cid-1": False},
    )
    adapter = build_adapter(binding)
    assert isinstance(adapter, DingTalkAdapter)


async def test_dingtalk_group_and_dm_routing_survives_reconnect_and_ticket_is_redacted(tmp_path) -> None:
    from zettcode.im.bindings import BindingsStore

    store = BindingsStore(tmp_path / "im")
    store.upsert(
        ChannelBinding(
            binding_id="ops:dingtalk",
            bot_id="ops",
            platform=PLATFORM_DINGTALK,
            credentials={"client_id": "ding_app", "client_secret": "ding_sec"},
        )
    )
    store.update_runtime(
        "ops:dingtalk",
        chat_id="cid-grp-42",
        sender_id="staff-bob",
        is_group=True,
        record_chat=True,
    )
    store.update_runtime(
        "ops:dingtalk",
        chat_id="cid-dm-7",
        sender_id="staff-alice",
        is_group=False,
        record_chat=True,
    )
    reloaded = store.get("ops:dingtalk")
    assert reloaded is not None
    assert reloaded.chat_kinds == {"cid-grp-42": True, "cid-dm-7": False}

    # Saving edited credentials with preserve_auth=True, reset_runtime=False must preserve chat_kinds.
    store.upsert(
        ChannelBinding(
            binding_id="ops:dingtalk",
            bot_id="ops",
            platform=PLATFORM_DINGTALK,
            credentials={"client_id": "ding_app", "client_secret": "ding_sec_rotated"},
        ),
        preserve_auth=True,
        reset_runtime=False,
    )
    reloaded = store.get("ops:dingtalk")
    assert reloaded is not None
    assert reloaded.chat_kinds == {"cid-grp-42": True, "cid-dm-7": False}

    # Removing an allowed sender also removes their chat_kinds entry without affecting other chats.
    store.add_allowed("ops:dingtalk", "staff-alice", "Alice")
    store.remove_allowed("ops:dingtalk", "staff-alice")
    after_remove = store.get("ops:dingtalk")
    assert after_remove is not None
    assert after_remove.chat_kinds == {"cid-grp-42": True}
    # Restore DM chat for the OpenAPI fallback routing assertions below.
    store.update_runtime("ops:dingtalk", chat_id="cid-dm-7", sender_id="staff-alice", is_group=False, record_chat=True)
    reloaded = store.get("ops:dingtalk")
    assert reloaded is not None

    # Recreate adapter from persisted binding (simulating hub restart / Stream Mode reconnect)
    # and verify OpenAPI fallback routes group chats to groupMessages/send, NOT private DMs.
    async def post_handler(url: str, _hdrs: dict[str, str], body: Any) -> _FakeResp:
        if url.endswith("/v1.0/oauth2/accessToken"):
            return _FakeResp(200, {"accessToken": "tok-1", "expireIn": 7200})
        if url.endswith("/v1.0/gateway/connections/open"):
            return _FakeResp(
                200,
                {"endpoint": "wss://wss-open-connection.dingtalk.com/connect", "ticket": "secret-ticket-99"},
            )
        return _FakeResp(200, {"processQueryKey": "ok"})

    http = _FakeHttp(post_handler)
    adapter = DingTalkAdapter(
        client_id="ding_app",
        client_secret="ding_sec",
        client=http,
        chat_senders=dict(reloaded.chat_senders),
        chat_kinds=dict(reloaded.chat_kinds),
    )
    await adapter.send("cid-grp-42", "Group reply after restart")
    assert http.posts[-1][0].endswith("/v1.0/robot/groupMessages/send")
    assert http.posts[-1][2]["openConversationId"] == "cid-grp-42"

    await adapter.send("cid-dm-7", "DM reply after restart")
    assert http.posts[-1][0].endswith("/v1.0/robot/oToMessages/batchSend")
    assert http.posts[-1][2]["userIds"] == ["staff-alice"]

    # WebSocket connect failure must redact the Stream ticket.
    async def failing_ws_connect(url: str) -> Any:
        raise RuntimeError(f"handshake failed for {url}")

    adapter_fail = DingTalkAdapter(
        client_id="ding_app",
        client_secret="ding_sec",
        client=http,
        ws_connect=failing_ws_connect,
    )
    with pytest.raises(DingTalkError) as exc_info:
        await adapter_fail.receive(None)
    assert "secret-ticket-99" not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)
