"""WeCom (企业微信) AI Bot WebSocket long-connection adapter (no public webhook required)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..adapter import (
    PLATFORM_WECOM,
    ChannelAdapter,
    Delivery,
    IncomingMessage,
    MediaAttachment,
    PendingMedia,
    stream_download_limited,
)
from ..net import (
    make_http_client,
    safe_ws_close,
    safe_ws_send,
)
from ..net import (
    ws_connect as open_resilient_ws,
)

WECOM_WS_URL = "wss://openws.work.weixin.qq.com"
_HEARTBEAT_INTERVAL = 30.0
_DEFAULT_PONG_TIMEOUT = 15.0
_ACK_TIMEOUT = 15.0
_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
_WECOM_MEDIA_HOSTS = (".qpic.cn", ".qq.com", ".weixin.qq.com", ".work.weixin.qq.com")
_MAX_TRACKED_REQ_IDS = 256
_LEADING_AT_RE = re.compile(r"^\s*@[^\s\u2005]+[\s\u2005]+")


class WeComError(RuntimeError):
    """Raised when WeCom AI Bot WebSocket authentication or messaging fails."""


class _WeComAckError(WeComError):
    """Server-returned non-zero ``errcode`` in response to a WebSocket command."""


@dataclass(frozen=True, slots=True)
class WeComBotInfo:
    """Verified WeCom AI Bot identity returned after ``aibot_subscribe`` succeeds."""

    bot_id: str

    @property
    def handle(self) -> str:
        return self.bot_id


def _as_dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _new_req_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{secrets.token_hex(4)}"


def _redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "<redacted>")
    return text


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


def decrypt_wecom_media(ciphertext: bytes, aeskey: str) -> bytes | None:
    """Decrypt WeCom AES-256-CBC encrypted media bytes using the message's ``aeskey``."""
    raw_key = aeskey.strip()
    if not raw_key or not ciphertext or len(ciphertext) % 16 != 0:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        return None
    try:
        padded = raw_key + "=" * (-len(raw_key) % 4)
        key = base64.b64decode(padded)
        if len(key) != 32:
            return None
        iv = key[:16]
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        plain = decryptor.update(ciphertext) + decryptor.finalize()
        if not plain:
            return None
        pad_len = plain[-1]
        if not (1 <= pad_len <= 32 and pad_len <= len(plain) and all(b == pad_len for b in plain[-pad_len:])):
            return None
        return plain[:-pad_len]
    except Exception:  # noqa: BLE001 - treat corrupted ciphertext or bad key as download failure
        return None


async def verify_wecom_credentials(
    bot_id: str,
    secret: str,
    *,
    ws_connect: Any | None = None,
    ws_url: str = WECOM_WS_URL,
) -> WeComBotInfo:
    """Validate WeCom AI Bot ``bot_id`` + ``secret`` via a short-lived ``aibot_subscribe`` handshake."""
    bid = bot_id.strip()
    sec = secret.strip()
    if not bid:
        raise WeComError("Bot ID is empty")
    if not sec:
        raise WeComError("Secret is empty")

    ws: Any = None
    try:
        if ws_connect is not None:
            ws = await ws_connect(ws_url)
        else:
            ws = await open_resilient_ws(ws_url, ping_interval=None, open_timeout=12.0, close_timeout=5.0)
        if ws is None:
            raise WeComError("Could not open WeCom WebSocket connection")
        req_id = _new_req_id("aibot_verify")
        await safe_ws_send(
            ws,
            json.dumps(
                {
                    "cmd": "aibot_subscribe",
                    "headers": {"req_id": req_id},
                    "body": {"bot_id": bid, "secret": sec},
                },
                ensure_ascii=False,
            ),
        )
        deadline = time.monotonic() + 12.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WeComError("Timed out waiting for WeCom aibot_subscribe response")
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            try:
                frame = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else None
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(frame, dict):
                continue
            headers = _as_dict(frame.get("headers"))
            if headers.get("req_id") != req_id:
                continue
            errcode = frame.get("errcode")
            if errcode == 0:
                return WeComBotInfo(bot_id=bid)
            errmsg = str(frame.get("errmsg") or f"errcode {errcode}")
            raise WeComError(f"WeCom rejected Bot ID / Secret: {errmsg}")
    except WeComError:
        raise
    except Exception as error:  # noqa: BLE001
        raise WeComError(
            f"Could not connect to WeCom long-connection gateway: {_redact_secret(str(error), sec)}"
        ) from error
    finally:
        await safe_ws_close(ws)


class WeComAdapter(ChannelAdapter):
    """WeCom AI Bot WebSocket long-connection adapter (``wss://openws.work.weixin.qq.com``)."""

    platform = PLATFORM_WECOM
    max_chunk = 16000
    uses_long_poll = False

    def __init__(
        self,
        bot_id: str,
        secret: str,
        *,
        client: Any | None = None,
        ws_connect: Any | None = None,
        ws_url: str = WECOM_WS_URL,
        heartbeat_interval: float = _HEARTBEAT_INTERVAL,
        pong_timeout: float = _DEFAULT_PONG_TIMEOUT,
    ) -> None:
        self._bot_id = bot_id.strip()
        self._secret = secret.strip()
        self._ws_url = ws_url
        self._heartbeat_interval = max(1.0, float(heartbeat_interval))
        self._pong_timeout = max(0.05, float(pong_timeout))
        self._owns_client = client is None
        self._client = client
        self._ws_connect = ws_connect
        self._ws: Any | None = None
        self._hb_task: asyncio.Task[None] | None = None
        self._pong_event = asyncio.Event()
        self._pending_ping_id: str | None = None
        self._close_gen: int = 0
        self._queue: deque[Delivery] = deque()
        self._consumed_req_ids: deque[str] = deque(maxlen=_MAX_TRACKED_REQ_IDS)
        self._pending_acks: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._connect_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._receiving = False

    def _http(self) -> Any:
        if self._client is None:
            self._client = make_http_client(read_timeout=20.0)
            self._owns_client = True
        return self._client

    async def _reset_http(self) -> None:
        if self._owns_client and self._client is not None:
            client, self._client = self._client, None
            with contextlib.suppress(Exception):
                await client.aclose()

    async def connect(self) -> None:
        if self._ws is None:
            await self._open_socket()

    async def reset(self) -> bool:
        await self._close_socket()
        await self._reset_http()
        return True

    async def _open_socket(self) -> Any:
        async with self._connect_lock:
            if self._ws is not None:
                return self._ws
            open_gen = self._close_gen
            ws: Any = None
            try:
                if self._ws_connect is not None:
                    ws = await self._ws_connect(self._ws_url)
                else:
                    ws = await open_resilient_ws(self._ws_url, ping_interval=None, open_timeout=15.0, close_timeout=5.0)
                req_id = _new_req_id("aibot_sub")
                await safe_ws_send(
                    ws,
                    json.dumps(
                        {
                            "cmd": "aibot_subscribe",
                            "headers": {"req_id": req_id},
                            "body": {"bot_id": self._bot_id, "secret": self._secret},
                        },
                        ensure_ascii=False,
                    ),
                )
                deadline = time.monotonic() + _ACK_TIMEOUT
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise WeComError("Timed out waiting for WeCom aibot_subscribe ACK")
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    try:
                        frame = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else None
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if not isinstance(frame, dict):
                        continue
                    headers = _as_dict(frame.get("headers"))
                    if headers.get("req_id") == req_id:
                        if frame.get("errcode") != 0:
                            errmsg = str(frame.get("errmsg") or f"errcode {frame.get('errcode')}")
                            raise WeComError(f"WeCom aibot_subscribe failed: {errmsg}")
                        break
                    # Buffer any callback frame that arrived before subscribe ACK.
                    delivery = self._parse_callback(frame)
                    if delivery is not None:
                        self._queue.append(delivery)
            except WeComError:
                await safe_ws_close(ws)
                raise
            except asyncio.CancelledError:
                await safe_ws_close(ws)
                raise
            except Exception as error:  # noqa: BLE001
                await safe_ws_close(ws)
                raise WeComError(
                    f"WeCom WebSocket connect failed: {_redact_secret(str(error), self._secret)}"
                ) from error

            if self._close_gen != open_gen:
                await safe_ws_close(ws)
                raise WeComError("WeCom WebSocket was closed during handshake") from ConnectionResetError(
                    "socket closed during handshake"
                )

            self._ws = ws
            self._pending_ping_id = None
            self._pong_event.clear()
            self._start_heartbeat(ws)
            return ws

    def _start_heartbeat(self, ws: Any) -> None:
        if self._hb_task is not None and not self._hb_task.done():
            self._hb_task.cancel()

        async def _send_ping_once() -> bool:
            ping_id = _new_req_id("ping")
            self._pending_ping_id = ping_id
            self._pong_event.clear()
            async with self._send_lock:
                await safe_ws_send(ws, json.dumps({"cmd": "ping", "headers": {"req_id": ping_id}}))
            try:
                await asyncio.wait_for(self._pong_event.wait(), timeout=self._pong_timeout)
                return True
            except asyncio.TimeoutError:
                return False

        async def _beat() -> None:
            try:
                while self._ws is ws:
                    await asyncio.sleep(self._heartbeat_interval)
                    if self._ws is not ws:
                        return
                    if not await _send_ping_once() and not await _send_ping_once():
                        await safe_ws_close(ws)
                        return
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001
                await safe_ws_close(ws)

        self._hb_task = asyncio.create_task(_beat(), name="wecom-ws-heartbeat")

    async def _close_socket(self) -> None:
        self._close_gen += 1
        hb, self._hb_task = self._hb_task, None
        if hb is not None and not hb.done():
            hb.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await hb
        ws, self._ws = self._ws, None
        for fut in list(self._pending_acks.values()):
            if not fut.done():
                err = WeComError("WeCom WebSocket disconnected")
                err.__cause__ = ConnectionResetError("WeCom WebSocket disconnected")
                fut.set_exception(err)
        self._pending_acks.clear()
        await safe_ws_close(ws)

    def _parse_callback(self, frame: dict[str, Any]) -> Delivery | None:
        cmd = str(frame.get("cmd") or "")
        if cmd != "aibot_msg_callback":
            return None
        headers = _as_dict(frame.get("headers"))
        body = _as_dict(frame.get("body"))
        req_id = str(headers.get("req_id") or "").strip()
        msgid = str(body.get("msgid") or req_id).strip()
        sender = _as_dict(body.get("from"))
        user_id = str(sender.get("userid") or "").strip()
        if not msgid or not user_id:
            return None

        chattype = str(body.get("chattype") or "single").lower()
        is_group = chattype == "group"
        chat_id = str(body.get("chatid") or user_id).strip()
        msgtype = str(body.get("msgtype") or "").lower()

        text_parts: list[str] = []
        pending: list[PendingMedia] = []
        rejected: list[str] = []

        def _append_image(img_obj: object, idx: int) -> None:
            if not isinstance(img_obj, dict):
                return
            url = str(img_obj.get("url") or "").strip()
            aeskey = str(img_obj.get("aeskey") or "").strip()
            if not url:
                return
            ref = json.dumps({"url": url, "aeskey": aeskey}, separators=(",", ":"))
            pending.append(
                PendingMedia(
                    kind="image",
                    ref=ref,
                    media_type="image/png",
                    filename=f"wecom_image_{idx}.png",
                )
            )

        if msgtype == "text":
            text_obj = _as_dict(body.get("text"))
            content = str(text_obj.get("content") or "")
            if content:
                text_parts.append(content)
        elif msgtype == "image":
            _append_image(body.get("image"), 0)
        elif msgtype == "mixed":
            mixed = _as_dict(body.get("mixed"))
            items = _as_list(mixed.get("msg_item"))
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get("msgtype") or "").lower()
                if item_type == "text":
                    t_obj = _as_dict(item.get("text"))
                    content = str(t_obj.get("content") or "")
                    if content:
                        text_parts.append(content)
                elif item_type == "image":
                    _append_image(item.get("image"), idx)
                else:
                    rejected.append(f"unsupported WeCom mixed item: {item_type or 'unknown'}")
        elif msgtype == "voice":
            voice = _as_dict(body.get("voice"))
            content = str(voice.get("content") or "").strip()
            if content:
                text_parts.append(content)
            else:
                rejected.append("voice message without transcript")
        else:
            rejected.append(f"unsupported WeCom message type: {msgtype or 'unknown'}")

        text = "\n".join(part for part in text_parts if part).strip()
        if is_group and text:
            text = _LEADING_AT_RE.sub("", text, count=1).strip()
        if not text and not pending and not rejected:
            return None

        # WeCom only delivers group `aibot_msg_callback` frames when the AI Bot is @-mentioned.
        return Delivery(
            message=IncomingMessage(
                event_id=msgid,
                chat_id=chat_id,
                user_id=user_id,
                text=text,
                pending_media=tuple(pending),
                rejected_media=tuple(rejected),
                reply_token=req_id or None,
                is_group=is_group,
                mentioned=True if is_group else False,
            ),
            cursor="",
        )

    async def receive(self, cursor: str | None) -> Delivery:
        del cursor
        self._receiving = True
        try:
            while True:
                if self._queue:
                    return self._queue.popleft()
                ws = self._ws
                if ws is None:
                    ws = await self._open_socket()
                try:
                    raw = await ws.recv()
                except asyncio.CancelledError:
                    await self._close_socket()
                    raise
                except Exception as error:  # noqa: BLE001
                    await self._close_socket()
                    raise WeComError(f"WeCom WebSocket closed: {_redact_secret(str(error), self._secret)}") from error
                try:
                    frame = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else None
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(frame, dict):
                    continue

                cmd = str(frame.get("cmd") or "")
                headers = _as_dict(frame.get("headers"))
                req_id = str(headers.get("req_id") or "")

                if not cmd:
                    if req_id and req_id == self._pending_ping_id:
                        self._pending_ping_id = None
                        self._pong_event.set()
                    if req_id and req_id in self._pending_acks:
                        fut = self._pending_acks.pop(req_id)
                        if not fut.done():
                            fut.set_result(frame)
                    continue

                if cmd == "aibot_msg_callback":
                    delivery = self._parse_callback(frame)
                    if delivery is not None:
                        self._queue.append(delivery)
        finally:
            self._receiving = False

    async def _send_ws_frame(self, payload: dict[str, Any]) -> None:
        headers = _as_dict(payload.get("headers"))
        req_id = str(headers.get("req_id") or "")
        ack_future: asyncio.Future[dict[str, Any]] | None = None
        send_error: Exception | None = None
        async with self._send_lock:
            ws = self._ws
            if ws is None:
                ws = await self._open_socket()
            if self._receiving and req_id:
                ack_future = asyncio.get_running_loop().create_future()
                self._pending_acks[req_id] = ack_future
            try:
                await safe_ws_send(ws, json.dumps(payload, ensure_ascii=False))
            except asyncio.CancelledError:
                if req_id:
                    self._pending_acks.pop(req_id, None)
                raise
            except Exception as error:  # noqa: BLE001
                if req_id:
                    self._pending_acks.pop(req_id, None)
                send_error = error
        if send_error is not None:
            await self._close_socket()
            raise WeComError(
                f"WeCom {payload.get('cmd')} send failed: {_redact_secret(str(send_error), self._secret)}"
            ) from send_error
        if ack_future is not None:
            try:
                ack = await asyncio.wait_for(ack_future, timeout=_ACK_TIMEOUT)
            except asyncio.TimeoutError as error:
                await self._close_socket()
                raise WeComError(f"Timed out waiting for WeCom ACK for {payload.get('cmd')}") from error
            finally:
                if req_id:
                    self._pending_acks.pop(req_id, None)
            errcode = ack.get("errcode")
            if errcode not in (None, 0):
                errmsg = str(ack.get("errmsg") or f"errcode {errcode}")
                raise _WeComAckError(f"WeCom {payload.get('cmd')} failed: {errmsg}")

    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        if reply_token and reply_token not in self._consumed_req_ids:
            stream_id = _new_req_id("stream")
            frame = {
                "cmd": "aibot_respond_msg",
                "headers": {"req_id": reply_token},
                "body": {
                    "msgtype": "stream",
                    "stream": {
                        "id": stream_id,
                        "finish": True,
                        "content": text,
                    },
                },
            }
            try:
                await self._send_ws_frame(frame)
            except _WeComAckError:
                # Server explicitly rejected the callback req_id (e.g. expired after long turn/reconnect):
                # mark consumed and fall back to direct `aibot_send_msg` like Feishu/DingTalk.
                self._consumed_req_ids.append(reply_token)
            else:
                self._consumed_req_ids.append(reply_token)
                return

        frame = {
            "cmd": "aibot_send_msg",
            "headers": {"req_id": _new_req_id("aibot_send")},
            "body": {
                "chatid": chat_id,
                "msgtype": "markdown",
                "markdown": {"content": text},
            },
        }
        await self._send_ws_frame(frame)

    async def fetch_media(self, item: PendingMedia) -> MediaAttachment | None:
        try:
            ref = json.loads(item.ref)
        except ValueError:
            return None
        if not isinstance(ref, dict):
            return None
        url = str(ref.get("url") or "").strip()
        aeskey = str(ref.get("aeskey") or "").strip()
        if not url:
            return None
        data = await stream_download_limited(
            self._http(),
            url,
            max_bytes=_MAX_DOWNLOAD_BYTES,
            allowed_hosts=_WECOM_MEDIA_HOSTS,
            follow_redirects=False,
        )
        if data is None:
            return None
        if aeskey:
            decrypted = decrypt_wecom_media(data, aeskey)
            if decrypted is None:
                return None
            data = decrypted
        media_type = _sniff_image_media_type(data, item.media_type or "image/png")
        return MediaAttachment(kind=item.kind, media_type=media_type, data=data, filename=item.filename)

    async def aclose(self) -> None:
        await self._close_socket()
        await self._reset_http()


__all__ = [
    "WECOM_WS_URL",
    "WeComAdapter",
    "WeComBotInfo",
    "WeComError",
    "decrypt_wecom_media",
    "verify_wecom_credentials",
]
