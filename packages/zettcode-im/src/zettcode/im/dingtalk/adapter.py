"""DingTalk (钉钉) Stream Mode WebSocket + OpenAPI adapter (no public webhook required)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

from ..adapter import (
    PLATFORM_DINGTALK,
    ChannelAdapter,
    Delivery,
    IncomingMessage,
    MediaAttachment,
    PendingMedia,
    _host_allowed,
    stream_download_limited,
)
from ..net import (
    RetiredHttpPool,
    is_transient_transport_error,
    make_http_client,
    safe_ws_close,
    safe_ws_send,
)
from ..net import (
    ws_connect as open_resilient_ws,
)

DINGTALK_API_BASE = "https://api.dingtalk.com"
_BOT_CALLBACK_TOPIC = "/v1.0/im/bot/messages/get"
_ALLOWED_WS_HOSTS = (".dingtalk.com", ".alicdn.com")
_ALLOWED_WEBHOOK_HOSTS = ("oapi.dingtalk.com", "api.dingtalk.com", ".dingtalk.com")
_ALLOWED_MEDIA_HOSTS = (".dingtalk.com", ".alicdn.com", ".aliyuncs.com")
_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
_TOKEN_SAFETY_MARGIN = 60.0
_WEBHOOK_SAFETY_MARGIN = 5.0
_MAX_CACHED_CHATS = 256
_DEFAULT_RECV_TIMEOUT = 180.0
_LEADING_AT_RE = re.compile(r"^\s*@[^\s\u2005]+[\s\u2005]+")


class DingTalkError(RuntimeError):
    """Raised when DingTalk Stream Mode or OpenAPI authentication/messaging fails."""


@dataclass(frozen=True, slots=True)
class DingTalkBotInfo:
    """Verified DingTalk enterprise internal bot identity."""

    client_id: str

    @property
    def handle(self) -> str:
        return self.client_id


def _as_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


_TICKET_QUERY_RE = re.compile(r"([?&]ticket=)[^&\s\"']+")


def _redact_secret(text: str, secret: str, ticket: str = "") -> str:
    redacted = text
    if secret and secret in redacted:
        redacted = redacted.replace(secret, "<redacted>")
    if ticket and ticket in redacted:
        redacted = redacted.replace(ticket, "<redacted>")
    return _TICKET_QUERY_RE.sub(r"\1<redacted>", redacted)


def _sniff_image_media_type(data: bytes, default: str = "image/png") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return default


def _is_allowed_webhook(url: str) -> bool:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return parsed.scheme == "https" and bool(host) and _host_allowed(host, _ALLOWED_WEBHOOK_HOSTS)


def _is_allowed_ws_endpoint(url: str) -> bool:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return parsed.scheme == "wss" and bool(host) and _host_allowed(host, _ALLOWED_WS_HOSTS)


def _markdown_title(text: str) -> str:
    for line in text.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:40]
    return "ZettCode"


def _normalize_expiry(raw: object) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        val = float(raw)
        return val / 1000.0 if val > 1e11 else val
    return 0.0


async def _fetch_access_token(
    http: Any,
    client_id: str,
    client_secret: str,
    *,
    api_base: str = DINGTALK_API_BASE,
) -> tuple[str, float]:
    url = f"{api_base.rstrip('/')}/v1.0/oauth2/accessToken"
    try:
        resp = await http.post(url, json={"appKey": client_id, "appSecret": client_secret})
    except Exception as error:  # noqa: BLE001
        raise DingTalkError(f"DingTalk token request failed: {_redact_secret(str(error), client_secret)}") from error
    try:
        data = resp.json()
    except ValueError as error:
        raise DingTalkError(f"DingTalk token endpoint returned invalid JSON (HTTP {resp.status_code})") from error
    if not isinstance(data, dict):
        raise DingTalkError(f"DingTalk token endpoint returned unexpected payload (HTTP {resp.status_code})")
    if resp.status_code >= 400:
        msg = str(data.get("message") or data.get("code") or f"HTTP {resp.status_code}")
        raise DingTalkError(f"DingTalk authentication failed: {_redact_secret(msg, client_secret)}")
    token = str(data.get("accessToken") or "").strip()
    if not token:
        msg = str(data.get("message") or data.get("code") or "missing accessToken")
        raise DingTalkError(f"DingTalk authentication failed: {_redact_secret(msg, client_secret)}")
    expire_in = data.get("expireIn")
    ttl = float(expire_in) if isinstance(expire_in, (int, float)) and not isinstance(expire_in, bool) else 7200.0
    expires_at = time.monotonic() + max(60.0, ttl - _TOKEN_SAFETY_MARGIN)
    return token, expires_at


async def verify_dingtalk_credentials(
    client_id: str,
    client_secret: str,
    *,
    client: Any | None = None,
    api_base: str = DINGTALK_API_BASE,
) -> DingTalkBotInfo:
    """Validate DingTalk ``client_id`` (AppKey) + ``client_secret`` (AppSecret) via OAuth2."""
    cid = client_id.strip()
    csec = client_secret.strip()
    if not cid:
        raise DingTalkError("Client ID (AppKey) is empty")
    if not csec:
        raise DingTalkError("Client Secret (AppSecret) is empty")

    owns_client = client is None
    http: Any = make_http_client(read_timeout=15.0) if client is None else client
    try:
        await _fetch_access_token(http, cid, csec, api_base=api_base)
        return DingTalkBotInfo(client_id=cid)
    finally:
        if owns_client:
            with contextlib.suppress(Exception):
                await http.aclose()


class DingTalkAdapter(ChannelAdapter):
    """DingTalk Stream Mode WebSocket long-connection adapter with OpenAPI fallback."""

    platform = PLATFORM_DINGTALK
    max_chunk = 3800
    uses_long_poll = False

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        client: Any | None = None,
        ws_connect: Any | None = None,
        api_base: str = DINGTALK_API_BASE,
        chat_senders: dict[str, str] | None = None,
        chat_kinds: dict[str, bool] | None = None,
        recv_timeout: float = _DEFAULT_RECV_TIMEOUT,
    ) -> None:
        cid = client_id.strip()
        csec = client_secret.strip()
        if not cid or not csec:
            raise DingTalkError("DingTalk requires both client_id (AppKey) and client_secret (AppSecret)")
        self._client_id = cid
        self._client_secret = csec
        self._api_base = api_base.rstrip("/")
        self._client = client
        self._owns_client = client is None
        self._retired = RetiredHttpPool()
        self._ws_connect = ws_connect
        self._recv_timeout = float(recv_timeout)
        self._ws: Any = None
        self._active_ticket: str = ""
        self._send_lock = asyncio.Lock()
        self._token_lock = asyncio.Lock()
        self._access_token_value: str = ""
        self._access_token_expires_at: float = 0.0
        self._queue: deque[Delivery] = deque()
        # chat_id -> (sessionWebhook, expires_at_unix_seconds)
        self._webhooks: dict[str, tuple[str, float]] = {}
        # chat_id -> (is_group, sender_staff_id)
        self._chat_meta: dict[str, tuple[bool, str]] = {}
        known_senders = chat_senders or {}
        known_kinds = chat_kinds or {}
        all_chat_ids = list(dict.fromkeys([*known_senders.keys(), *known_kinds.keys()]))[-_MAX_CACHED_CHATS:]
        for raw_cid in all_chat_ids:
            if not isinstance(raw_cid, str) or not raw_cid.strip():
                continue
            chat_key = raw_cid.strip()
            sender = known_senders.get(raw_cid, "")
            sender_str = sender.strip() if isinstance(sender, str) else ""
            is_group = bool(known_kinds[raw_cid]) if raw_cid in known_kinds else False
            self._chat_meta[chat_key] = (is_group, sender_str)

    def _http(self) -> Any:
        if self._client is None:
            self._client = make_http_client(read_timeout=20.0)
            self._owns_client = True
        return self._client

    async def _retire_http(self) -> None:
        """Swap out the current HTTP client without aborting concurrent in-flight requests."""
        if self._owns_client and self._client is not None:
            client, self._client = self._client, None
            await self._retired.retire(client)
        else:
            await self._retired.drain(force=False)

    async def _reset_http(self, *, force: bool = False) -> None:
        if force:
            if self._owns_client and self._client is not None:
                client, self._client = self._client, None
                with contextlib.suppress(Exception):
                    await client.aclose()
            await self._retired.drain(force=True)
        else:
            await self._retire_http()

    async def connect(self) -> None:
        if self._ws is None:
            await self._open_socket()

    async def reset(self) -> bool:
        await self._close_socket()
        await self._reset_http()
        return True

    async def _access_token(self, *, force_refresh: bool = False) -> str:
        async with self._token_lock:
            now = time.monotonic()
            if not force_refresh and self._access_token_value and now < self._access_token_expires_at:
                return self._access_token_value
            for attempt in range(2):
                try:
                    token, expires_at = await _fetch_access_token(
                        self._http(),
                        self._client_id,
                        self._client_secret,
                        api_base=self._api_base,
                    )
                    self._access_token_value = token
                    self._access_token_expires_at = expires_at
                    return token
                except DingTalkError as error:
                    if attempt == 0 and is_transient_transport_error(error):
                        await self._retire_http()
                        continue
                    raise
            raise DingTalkError("DingTalk token request failed")

    def _remember_chat(
        self,
        chat_id: str,
        *,
        is_group: bool,
        sender_id: str,
        webhook: str | None = None,
        webhook_expires_at: float = 0.0,
    ) -> None:
        if len(self._chat_meta) >= _MAX_CACHED_CHATS and chat_id not in self._chat_meta:
            oldest = next(iter(self._chat_meta))
            self._chat_meta.pop(oldest, None)
        self._chat_meta[chat_id] = (is_group, sender_id)
        if webhook and _is_allowed_webhook(webhook):
            if len(self._webhooks) >= _MAX_CACHED_CHATS and chat_id not in self._webhooks:
                oldest = next(iter(self._webhooks))
                self._webhooks.pop(oldest, None)
            self._webhooks[chat_id] = (webhook, webhook_expires_at)

    async def _open_socket(self) -> Any:
        await self._close_socket()
        open_url = f"{self._api_base}/v1.0/gateway/connections/open"
        payload = {
            "clientId": self._client_id,
            "clientSecret": self._client_secret,
            "subscriptions": [{"type": "CALLBACK", "topic": _BOT_CALLBACK_TOPIC}],
            "ua": "zettcode-im/1.0",
        }
        resp: Any = None
        for attempt in range(2):
            try:
                resp = await self._http().post(open_url, json=payload)
                break
            except Exception as error:  # noqa: BLE001
                if attempt == 0 and is_transient_transport_error(error):
                    await self._retire_http()
                    continue
                raise DingTalkError(
                    f"DingTalk gateway handshake failed: {_redact_secret(str(error), self._client_secret)}"
                ) from error
        try:
            data = resp.json()
        except ValueError as error:
            raise DingTalkError(f"DingTalk gateway returned invalid JSON (HTTP {resp.status_code})") from error
        if not isinstance(data, dict) or resp.status_code >= 400:
            msg = str(data.get("message") if isinstance(data, dict) else f"HTTP {resp.status_code}")
            raise DingTalkError(f"DingTalk gateway open failed: {_redact_secret(msg, self._client_secret)}")
        endpoint = str(data.get("endpoint") or "").strip()
        ticket = str(data.get("ticket") or "").strip()
        if not endpoint or not ticket:
            raise DingTalkError("DingTalk gateway response missing endpoint or ticket")
        if not _is_allowed_ws_endpoint(endpoint):
            raise DingTalkError(f"Refusing untrusted DingTalk WebSocket endpoint: {endpoint!r}")
        sep = "&" if "?" in endpoint else "?"
        ws_url = f"{endpoint}{sep}ticket={quote(ticket, safe='')}"
        self._active_ticket = ticket

        try:
            if self._ws_connect is not None:
                ws = await self._ws_connect(ws_url)
            else:
                ws = await open_resilient_ws(ws_url, ping_interval=20.0, ping_timeout=20.0, open_timeout=15.0)
        except Exception as error:  # noqa: BLE001
            raise DingTalkError(
                f"DingTalk Stream WebSocket connect failed: {_redact_secret(str(error), self._client_secret, ticket)}"
            ) from error
        if ws is None:
            raise DingTalkError("Could not open DingTalk Stream WebSocket")
        self._ws = ws
        return ws

    async def _close_socket(self) -> None:
        self._active_ticket = ""
        ws, self._ws = self._ws, None
        await safe_ws_close(ws)

    async def _send_ack(self, ws: Any, message_id: str, data_field: str) -> None:
        if not message_id:
            return
        ack = {
            "code": 200,
            "headers": {
                "contentType": "application/json",
                "messageId": message_id,
            },
            "message": "OK",
            "data": data_field,
        }
        async with self._send_lock:
            await safe_ws_send(ws, json.dumps(ack, ensure_ascii=False))

    def _parse_callback(self, payload: dict[str, Any]) -> Delivery | None:
        event_id = str(payload.get("msgId") or "").strip()
        chat_id = str(payload.get("conversationId") or "").strip()
        user_id = str(payload.get("senderStaffId") or payload.get("senderId") or "").strip()
        user_name = str(payload.get("senderNick") or "").strip()
        if not event_id or not chat_id or not user_id:
            return None

        conv_type = str(payload.get("conversationType") or "1").strip()
        is_group = conv_type == "2"
        msgtype = str(payload.get("msgtype") or "").strip().lower()

        text_parts: list[str] = []
        pending: list[PendingMedia] = []
        rejected: list[str] = []

        def _append_picture(download_code: str, idx: int) -> None:
            code = download_code.strip()
            if not code:
                return
            pending.append(
                PendingMedia(
                    kind="image",
                    ref=code,
                    media_type="image/png",
                    filename=f"dingtalk_image_{idx}.png",
                )
            )

        if msgtype == "text":
            text_obj = _as_dict(payload.get("text"))
            content = str(text_obj.get("content") or "")
            if content:
                text_parts.append(content)
        elif msgtype == "picture":
            content_obj = _as_dict(payload.get("content"))
            _append_picture(str(content_obj.get("downloadCode") or ""), 0)
        elif msgtype == "richtext":
            content_obj = _as_dict(payload.get("content"))
            for idx, item in enumerate(_as_list(content_obj.get("richText"))):
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("text"), str) and item["text"]:
                    text_parts.append(item["text"])
                elif item.get("downloadCode"):
                    _append_picture(str(item.get("downloadCode") or ""), idx)
        elif msgtype == "audio":
            content_obj = _as_dict(payload.get("content"))
            transcript = str(content_obj.get("recognition") or "").strip()
            if transcript:
                text_parts.append(transcript)
            else:
                rejected.append("audio message without transcript")
        else:
            rejected.append(f"unsupported DingTalk message type: {msgtype or 'unknown'}")

        text = "\n".join(part for part in text_parts if part).strip()
        if is_group and text:
            text = _LEADING_AT_RE.sub("", text, count=1).strip()
        if not text and not pending and not rejected:
            return None

        raw_webhook = str(payload.get("sessionWebhook") or "").strip()
        webhook = raw_webhook if raw_webhook and _is_allowed_webhook(raw_webhook) else None
        expires_at = _normalize_expiry(payload.get("sessionWebhookExpiredTime"))
        self._remember_chat(
            chat_id,
            is_group=is_group,
            sender_id=user_id,
            webhook=webhook,
            webhook_expires_at=expires_at,
        )

        # DingTalk only pushes group bot callbacks when the bot is @-mentioned.
        return Delivery(
            message=IncomingMessage(
                event_id=event_id,
                chat_id=chat_id,
                user_id=user_id,
                user_name=user_name,
                text=text,
                pending_media=tuple(pending),
                rejected_media=tuple(rejected),
                reply_token=webhook,
                is_group=is_group,
                mentioned=True if is_group else False,
            ),
            cursor="",
        )

    async def receive(self, cursor: str | None) -> Delivery:
        del cursor
        while True:
            if self._queue:
                return self._queue.popleft()
            ws = self._ws
            if ws is None:
                ws = await self._open_socket()
            try:
                if self._recv_timeout > 0:
                    raw = await asyncio.wait_for(ws.recv(), timeout=self._recv_timeout)
                else:
                    raw = await ws.recv()
            except asyncio.CancelledError:
                await self._close_socket()
                raise
            except asyncio.TimeoutError as error:
                await self._close_socket()
                raise DingTalkError(
                    f"DingTalk WebSocket idle timeout after {int(self._recv_timeout)}s; reconnecting"
                ) from error
            except Exception as error:  # noqa: BLE001
                ticket = self._active_ticket
                await self._close_socket()
                raise DingTalkError(
                    f"DingTalk WebSocket closed: {_redact_secret(str(error), self._client_secret, ticket)}"
                ) from error
            try:
                frame = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else None
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(frame, dict):
                continue

            frame_type = str(frame.get("type") or "").strip().upper()
            headers = _as_dict(frame.get("headers"))
            topic = str(headers.get("topic") or "").strip()
            message_id = str(headers.get("messageId") or "").strip()

            if frame_type == "SYSTEM":
                if topic == "ping":
                    raw_data = frame.get("data")
                    data_str = raw_data if isinstance(raw_data, str) else json.dumps(raw_data or {})
                    try:
                        await self._send_ack(ws, message_id, data_str)
                    except asyncio.CancelledError:
                        await self._close_socket()
                        raise
                    except Exception as error:  # noqa: BLE001
                        ticket = self._active_ticket
                        await self._close_socket()
                        raise DingTalkError(
                            f"DingTalk ping ACK failed: {_redact_secret(str(error), self._client_secret, ticket)}"
                        ) from error
                    continue
                if topic == "disconnect":
                    await self._close_socket()
                    raise DingTalkError("DingTalk gateway requested disconnect")
                continue

            if frame_type == "CALLBACK" and topic == _BOT_CALLBACK_TOPIC:
                raw_payload = frame.get("data")
                payload: object = raw_payload
                if isinstance(raw_payload, str):
                    try:
                        payload = json.loads(raw_payload)
                    except ValueError:
                        payload = None
                if isinstance(payload, dict):
                    delivery = self._parse_callback(payload)
                    if delivery is not None:
                        # Queue BEFORE sending ACK so a reconnect cancellation right after ACK never loses it.
                        self._queue.append(delivery)
                try:
                    await self._send_ack(ws, message_id, json.dumps({"response": None}))
                except asyncio.CancelledError:
                    await self._close_socket()
                    raise
                except Exception as error:  # noqa: BLE001
                    ticket = self._active_ticket
                    await self._close_socket()
                    raise DingTalkError(
                        f"DingTalk callback ACK failed: {_redact_secret(str(error), self._client_secret, ticket)}"
                    ) from error

    def _active_webhook(self, chat_id: str, reply_token: str | None) -> str | None:
        now = time.time()
        cached = self._webhooks.get(chat_id)
        if reply_token and _is_allowed_webhook(reply_token):
            if (
                cached is not None
                and cached[0] == reply_token
                and cached[1] > 0
                and now >= cached[1] - _WEBHOOK_SAFETY_MARGIN
            ):
                return None
            return reply_token
        if cached is not None:
            url, expires_at = cached
            if expires_at <= 0 or now < expires_at - _WEBHOOK_SAFETY_MARGIN:
                return url
        return None

    async def _send_via_webhook(self, webhook: str, text: str) -> bool:
        body = {
            "msgtype": "markdown",
            "markdown": {
                "title": _markdown_title(text),
                "text": text,
            },
        }
        try:
            resp = await self._http().post(webhook, json=body)
        except Exception as error:  # noqa: BLE001
            if is_transient_transport_error(error):
                await self._retire_http()
            return False
        if resp.status_code != 200:
            return False
        try:
            data = resp.json()
        except ValueError:
            return True
        if isinstance(data, dict):
            errcode = data.get("errcode")
            if errcode not in (None, 0):
                return False
        return True

    async def _send_via_openapi(self, chat_id: str, text: str) -> None:
        is_group = True
        sender_id = ""
        if chat_id in self._chat_meta:
            is_group, sender_id = self._chat_meta[chat_id]

        msg_param = json.dumps({"title": _markdown_title(text), "text": text}, ensure_ascii=False)
        if not is_group and sender_id:
            url = f"{self._api_base}/v1.0/robot/oToMessages/batchSend"
            payload: dict[str, Any] = {
                "robotCode": self._client_id,
                "userIds": [sender_id],
                "msgKey": "sampleMarkdown",
                "msgParam": msg_param,
            }
        else:
            url = f"{self._api_base}/v1.0/robot/groupMessages/send"
            payload = {
                "robotCode": self._client_id,
                "openConversationId": chat_id,
                "msgKey": "sampleMarkdown",
                "msgParam": msg_param,
            }

        force_refresh = False
        refreshed = False
        for attempt in range(3):
            token = await self._access_token(force_refresh=force_refresh)
            force_refresh = False
            headers = {"x-acs-dingtalk-access-token": token}
            try:
                resp = await self._http().post(url, headers=headers, json=payload)
            except Exception as error:  # noqa: BLE001
                if attempt < 2 and is_transient_transport_error(error):
                    await self._retire_http()
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise DingTalkError(
                    f"DingTalk send failed: {_redact_secret(str(error), self._client_secret)}"
                ) from error
            if resp.status_code == 401 and not refreshed and attempt < 2:
                refreshed = True
                force_refresh = True
                continue
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 2:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                try:
                    err_data = resp.json()
                except ValueError:
                    err_data = {}
                code = str(err_data.get("code") or "") if isinstance(err_data, dict) else ""
                if not refreshed and attempt < 2 and "InvalidAuthentication" in code:
                    refreshed = True
                    force_refresh = True
                    continue
                msg = (
                    str(err_data.get("message") or code or f"HTTP {resp.status_code}")
                    if isinstance(err_data, dict)
                    else f"HTTP {resp.status_code}"
                )
                raise DingTalkError(f"DingTalk OpenAPI send failed: {_redact_secret(msg, self._client_secret)}")
            return

    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        webhook = self._active_webhook(chat_id, reply_token)
        if webhook is not None:
            ok = await self._send_via_webhook(webhook, text)
            if ok:
                return
            # Webhook may have expired or been invalidated; evict cached webhook and fall back to OpenAPI.
            cached = self._webhooks.get(chat_id)
            if cached is not None and cached[0] == webhook:
                self._webhooks.pop(chat_id, None)
        await self._send_via_openapi(chat_id, text)

    async def fetch_media(self, item: PendingMedia) -> MediaAttachment | None:
        download_code = item.ref.strip()
        if not download_code:
            return None
        url = f"{self._api_base}/v1.0/robot/messageFiles/download"
        download_url = ""
        for attempt in range(2):
            token = await self._access_token(force_refresh=attempt > 0)
            headers = {"x-acs-dingtalk-access-token": token}
            try:
                resp = await self._http().post(
                    url,
                    headers=headers,
                    json={"downloadCode": download_code, "robotCode": self._client_id},
                )
            except Exception:  # noqa: BLE001
                return None
            if resp.status_code == 401 and attempt == 0:
                continue
            if resp.status_code != 200:
                return None
            try:
                data = resp.json()
            except ValueError:
                return None
            if isinstance(data, dict):
                download_url = str(data.get("downloadUrl") or "").strip()
            break
        if not download_url:
            return None
        raw_bytes = await stream_download_limited(
            self._http(),
            download_url,
            max_bytes=_MAX_DOWNLOAD_BYTES,
            allowed_hosts=_ALLOWED_MEDIA_HOSTS,
            follow_redirects=False,
        )
        if raw_bytes is None:
            return None
        media_type = _sniff_image_media_type(raw_bytes, item.media_type or "image/png")
        return MediaAttachment(kind=item.kind, media_type=media_type, data=raw_bytes, filename=item.filename)

    async def aclose(self) -> None:
        await self._close_socket()
        await self._reset_http(force=True)


__all__ = [
    "DINGTALK_API_BASE",
    "DingTalkAdapter",
    "DingTalkBotInfo",
    "DingTalkError",
    "verify_dingtalk_credentials",
]
