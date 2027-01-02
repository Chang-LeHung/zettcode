"""Feishu / Lark WebSocket long-connection (PBBP2) + OpenAPI adapter (no public webhook required)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from ..adapter import (
    PLATFORM_FEISHU,
    ChannelAdapter,
    Delivery,
    IncomingMessage,
    MediaAttachment,
    PendingMedia,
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

DOMAIN_FEISHU = "feishu"
DOMAIN_LARK = "lark"

_DOMAIN_BASES: dict[str, str] = {
    DOMAIN_FEISHU: "https://open.feishu.cn",
    DOMAIN_LARK: "https://open.larksuite.com",
}
_ALLOWED_API_HOSTS = ("open.feishu.cn", "open.larksuite.com")
_ALLOWED_WS_HOSTS = (".feishu.cn", ".larksuite.com", ".feishu-boe.cn")
_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
_DEFAULT_PING_INTERVAL = 60.0
_MIN_PING_INTERVAL = 15.0
_MAX_PING_INTERVAL = 60.0
_DEFAULT_PONG_TIMEOUT = 15.0
_MAX_PARTIAL_FRAMES = 64
_MAX_PARTIAL_CHUNKS = 64
_PARTIAL_FRAME_TTL = 300.0
_FRAME_METHOD_CONTROL = 0
_FRAME_METHOD_DATA = 1
_TOKEN_EXPIRED_CODES = {99991661, 99991663, 99991664, 99991668}
_AT_PLACEHOLDER_RE = re.compile(r"@_user_\d+\s*")


class FeishuError(RuntimeError):
    """Raised when Feishu / Lark OpenAPI or WebSocket negotiation fails."""


@dataclass(frozen=True, slots=True)
class FeishuBotInfo:
    """Verified Feishu / Lark application identity."""

    app_id: str
    bot_open_id: str
    bot_name: str
    domain: str

    @property
    def handle(self) -> str:
        region = "Lark" if self.domain == DOMAIN_LARK else "Feishu"
        if self.bot_name:
            return f"{self.bot_name} ({region})"
        return f"{self.app_id} ({region})"


def feishu_api_base(domain: str = DOMAIN_FEISHU) -> str:
    """Return the official OpenAPI base URL for ``domain`` (``'feishu'`` or ``'lark'``)."""
    key = (domain or DOMAIN_FEISHU).strip().lower()
    if key in _DOMAIN_BASES:
        return _DOMAIN_BASES[key]
    if key in ("cn", "china", "open.feishu.cn", "https://open.feishu.cn"):
        return _DOMAIN_BASES[DOMAIN_FEISHU]
    if key in ("global", "intl", "larksuite", "open.larksuite.com", "https://open.larksuite.com"):
        return _DOMAIN_BASES[DOMAIN_LARK]
    return _DOMAIN_BASES[DOMAIN_FEISHU]


def _normalize_domain(domain: str) -> str:
    key = (domain or DOMAIN_FEISHU).strip().lower()
    if key in (DOMAIN_LARK, "global", "intl", "larksuite", "open.larksuite.com", "https://open.larksuite.com"):
        return DOMAIN_LARK
    return DOMAIN_FEISHU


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


# -- Minimal pure-Python PBBP2 Protobuf Frame codec -----------------------------------------------


@dataclass(slots=True)
class Pbbp2Frame:
    """Feishu / Lark WebSocket binary frame (``pbbp2.Frame``)."""

    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: list[tuple[str, str]] = field(default_factory=list)
    payload_encoding: str = ""
    payload_type: str = ""
    payload: bytes = b""
    log_id_new: str = ""

    def header(self, key: str, default: str = "") -> str:
        for k, v in self.headers:
            if k == key:
                return v
        return default


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def _decode_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    length = len(data)
    while pos < length:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("malformed protobuf varint")
    raise ValueError("truncated protobuf varint")


def _encode_bytes_field(field_no: int, payload: bytes) -> bytes:
    tag = (field_no << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(payload)) + payload


def _encode_varint_field(field_no: int, value: int) -> bytes:
    tag = (field_no << 3) | 0
    return _encode_varint(tag) + _encode_varint(value)


def _encode_header(key: str, value: str) -> bytes:
    buf = bytearray()
    if key:
        buf.extend(_encode_bytes_field(1, key.encode("utf-8")))
    if value:
        buf.extend(_encode_bytes_field(2, value.encode("utf-8")))
    return bytes(buf)


def _decode_header(data: bytes) -> tuple[str, str]:
    pos = 0
    length = len(data)
    key = ""
    value = ""
    while pos < length:
        tag, pos = _decode_varint(data, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 2:
            size, pos = _decode_varint(data, pos)
            if pos + size > length:
                raise ValueError("truncated protobuf header field")
            raw = data[pos : pos + size]
            pos += size
            if field_no == 1:
                key = raw.decode("utf-8", errors="replace")
            elif field_no == 2:
                value = raw.decode("utf-8", errors="replace")
        else:
            pos = _skip_unknown(data, pos, wire_type)
    return key, value


def _skip_unknown(data: bytes, pos: int, wire_type: int) -> int:
    length = len(data)
    if wire_type == 0:
        _, pos = _decode_varint(data, pos)
        return pos
    if wire_type == 1:
        if pos + 8 > length:
            raise ValueError("truncated 64-bit protobuf field")
        return pos + 8
    if wire_type == 2:
        size, pos = _decode_varint(data, pos)
        if pos + size > length:
            raise ValueError("truncated length-delimited protobuf field")
        return pos + size
    if wire_type == 5:
        if pos + 4 > length:
            raise ValueError("truncated 32-bit protobuf field")
        return pos + 4
    raise ValueError(f"unsupported protobuf wire type {wire_type}")


def encode_pbbp2_frame(frame: Pbbp2Frame) -> bytes:
    """Serialize a :class:`Pbbp2Frame` into Feishu's PBBP2 protobuf binary wire format."""
    buf = bytearray()
    # SeqID, LogID, service, method are proto2-required in Lark's schema, so always write them.
    buf.extend(_encode_varint_field(1, frame.seq_id))
    buf.extend(_encode_varint_field(2, frame.log_id))
    buf.extend(_encode_varint_field(3, frame.service))
    buf.extend(_encode_varint_field(4, frame.method))
    for key, value in frame.headers:
        buf.extend(_encode_bytes_field(5, _encode_header(key, value)))
    if frame.payload_encoding:
        buf.extend(_encode_bytes_field(6, frame.payload_encoding.encode("utf-8")))
    if frame.payload_type:
        buf.extend(_encode_bytes_field(7, frame.payload_type.encode("utf-8")))
    if frame.payload:
        buf.extend(_encode_bytes_field(8, frame.payload))
    if frame.log_id_new:
        buf.extend(_encode_bytes_field(9, frame.log_id_new.encode("utf-8")))
    return bytes(buf)


def decode_pbbp2_frame(data: bytes) -> Pbbp2Frame:
    """Parse Feishu's PBBP2 protobuf binary frame into a :class:`Pbbp2Frame`."""
    frame = Pbbp2Frame()
    pos = 0
    length = len(data)
    while pos < length:
        tag, pos = _decode_varint(data, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _decode_varint(data, pos)
            if field_no == 1:
                frame.seq_id = val
            elif field_no == 2:
                frame.log_id = val
            elif field_no == 3:
                frame.service = val - (1 << 64) if val >= (1 << 63) else val
            elif field_no == 4:
                frame.method = val - (1 << 64) if val >= (1 << 63) else val
        elif wire_type == 2:
            size, pos = _decode_varint(data, pos)
            if pos + size > length:
                raise ValueError("truncated protobuf payload")
            raw = data[pos : pos + size]
            pos += size
            if field_no == 5:
                frame.headers.append(_decode_header(raw))
            elif field_no == 6:
                frame.payload_encoding = raw.decode("utf-8", errors="replace")
            elif field_no == 7:
                frame.payload_type = raw.decode("utf-8", errors="replace")
            elif field_no == 8:
                frame.payload = raw
            elif field_no == 9:
                frame.log_id_new = raw.decode("utf-8", errors="replace")
        else:
            pos = _skip_unknown(data, pos, wire_type)
    return frame


# -- Verification & Message Parsing ---------------------------------------------------------------


def _ws_url_allowed(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if parsed.scheme != "wss" or not host:
        return False
    return any(host == suffix[1:] or host.endswith(suffix) for suffix in _ALLOWED_WS_HOSTS)


async def verify_feishu_credentials(
    app_id: str,
    app_secret: str,
    *,
    domain: str = DOMAIN_FEISHU,
    client: Any | None = None,
    api_base: str | None = None,
) -> FeishuBotInfo:
    """Validate Feishu/Lark App ID + App Secret and verify WebSocket long-connection access."""
    aid = app_id.strip()
    secret = app_secret.strip()
    if not aid:
        raise FeishuError("App ID is empty (starts with 'cli_')")
    if not secret:
        raise FeishuError("App Secret is empty")
    import httpx

    norm_domain = _normalize_domain(domain)
    base = (api_base or feishu_api_base(norm_domain)).rstrip("/")
    owns = client is None
    http = client or make_http_client(read_timeout=15.0)
    try:
        token_resp = await http.post(
            f"{base}/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": aid, "app_secret": secret},
        )
        try:
            token_body = token_resp.json()
        except ValueError as error:
            raise FeishuError(f"Feishu auth returned non-JSON HTTP {token_resp.status_code}") from error
        if not isinstance(token_body, dict) or token_body.get("code") != 0 or not token_body.get("tenant_access_token"):
            msg = token_body.get("msg") if isinstance(token_body, dict) else f"HTTP {token_resp.status_code}"
            raise FeishuError(f"Feishu rejected App ID / App Secret: {msg}")
        tenant_token = str(token_body["tenant_access_token"])

        ws_resp = await http.post(
            f"{base}/callback/ws/endpoint",
            headers={"locale": "zh"},
            json={"AppID": aid, "AppSecret": secret},
        )
        try:
            ws_body = ws_resp.json()
        except ValueError as error:
            raise FeishuError(f"Feishu ws endpoint returned non-JSON HTTP {ws_resp.status_code}") from error
        ws_data = ws_body.get("data") if isinstance(ws_body, dict) else None
        if (
            not isinstance(ws_body, dict)
            or ws_body.get("code") != 0
            or not isinstance(ws_data, dict)
            or not ws_data.get("URL")
        ):
            msg = ws_body.get("msg") if isinstance(ws_body, dict) else f"HTTP {ws_resp.status_code}"
            raise FeishuError(
                f"Feishu WebSocket long-connection check failed ({msg}); "
                "ensure Bot capability and WebSocket long connection are enabled in the Developer Console"
            )
        if client is None and not _ws_url_allowed(str(ws_data["URL"])):
            raise FeishuError("Feishu returned a disallowed WebSocket endpoint URL")

        bot_open_id = ""
        bot_name = ""
        with contextlib.suppress(Exception):
            info_resp = await http.get(
                f"{base}/open-apis/bot/v3/info/",
                headers={"Authorization": f"Bearer {tenant_token}"},
            )
            info_body = info_resp.json()
            bot_obj = info_body.get("bot") if isinstance(info_body, dict) else None
            if isinstance(bot_obj, dict):
                bot_open_id = str(bot_obj.get("open_id") or "")
                bot_name = str(bot_obj.get("app_name") or "")

        return FeishuBotInfo(
            app_id=aid,
            bot_open_id=bot_open_id,
            bot_name=bot_name,
            domain=norm_domain,
        )
    except httpx.HTTPError as error:
        raise FeishuError(f"Could not reach Feishu API: {_redact_secret(str(error), secret)}") from error
    finally:
        if owns:
            await http.aclose()


def _extract_post_content(parsed: dict[str, Any], message_id: str) -> tuple[str, list[PendingMedia]]:
    """Extract plain text and inline image keys from a Feishu rich-text ``post`` message."""
    body = parsed
    # Feishu may wrap post content in a locale map (e.g. {"zh_cn": {"title": ..., "content": [...]}}).
    if "content" not in body:
        for val in body.values():
            if isinstance(val, dict) and "content" in val:
                body = val
                break
    lines: list[str] = []
    title = str(body.get("title") or "").strip()
    if title:
        lines.append(title)
    pending: list[PendingMedia] = []
    rows = body.get("content")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, list):
                continue
            parts: list[str] = []
            for elem in row:
                if not isinstance(elem, dict):
                    continue
                tag = str(elem.get("tag") or "")
                if tag == "text":
                    parts.append(str(elem.get("text") or ""))
                elif tag == "a":
                    parts.append(str(elem.get("text") or elem.get("href") or ""))
                elif tag == "at":
                    user_name = str(elem.get("user_name") or "")
                    if user_name:
                        parts.append(f"@{user_name}")
                elif tag == "img":
                    image_key = str(elem.get("image_key") or "").strip()
                    if image_key:
                        pending.append(
                            PendingMedia(
                                kind="image",
                                ref=f"{message_id}:{image_key}",
                                media_type="image/png",
                                filename=f"{image_key}.png",
                            )
                        )
            line = "".join(parts).strip()
            if line:
                lines.append(line)
    return "\n".join(lines), pending


class FeishuAdapter(ChannelAdapter):
    """Feishu / Lark WebSocket long-connection adapter using PBBP2 framing."""

    platform = PLATFORM_FEISHU
    max_chunk = 3500
    uses_long_poll = False

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        domain: str = DOMAIN_FEISHU,
        bot_open_id: str = "",
        client: Any | None = None,
        ws_connect: Any | None = None,
        api_base: str | None = None,
        pong_timeout: float = _DEFAULT_PONG_TIMEOUT,
    ) -> None:
        self._app_id = app_id.strip()
        self._app_secret = app_secret.strip()
        self._domain = _normalize_domain(domain)
        self._bot_open_id = bot_open_id.strip()
        self._api_base = (api_base or feishu_api_base(self._domain)).rstrip("/")
        self._allowed_api_hosts = self._compute_allowed_api_hosts()
        self._owns_client = client is None
        self._client = client
        self._retired = RetiredHttpPool()
        self._ws_connect = ws_connect
        self._ws: Any | None = None
        self._ping_task: asyncio.Task[None] | None = None
        self._ping_interval: float = _DEFAULT_PING_INTERVAL
        self._pong_timeout: float = max(0.05, float(pong_timeout))
        self._pong_event = asyncio.Event()
        self._service_id: int = 0
        self._queue: deque[Delivery] = deque()
        self._partials: dict[str, tuple[float, int, dict[int, bytes]]] = {}
        self._tenant_token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()

    def _compute_allowed_api_hosts(self) -> tuple[str, ...]:
        host = (urlparse(self._api_base).hostname or "").strip().lower().rstrip(".")
        if host and host not in _ALLOWED_API_HOSTS:
            return (*_ALLOWED_API_HOSTS, host)
        return _ALLOWED_API_HOSTS

    def _http(self) -> Any:
        if self._client is None:
            self._client = make_http_client(read_timeout=20.0)
            self._owns_client = True
        return self._client

    async def _retire_http(self) -> None:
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

    async def _get_tenant_token(self, *, force_refresh: bool = False) -> str:
        async with self._token_lock:
            now = time.monotonic()
            if not force_refresh and self._tenant_token and now < self._token_expires_at:
                return self._tenant_token
            resp: Any = None
            for attempt in range(2):
                try:
                    resp = await self._http().post(
                        f"{self._api_base}/open-apis/auth/v3/tenant_access_token/internal",
                        json={"app_id": self._app_id, "app_secret": self._app_secret},
                    )
                    break
                except Exception as error:  # noqa: BLE001
                    if attempt == 0 and is_transient_transport_error(error):
                        await self._retire_http()
                        continue
                    raise FeishuError(
                        f"Feishu auth request failed: {_redact_secret(str(error), self._app_secret)}"
                    ) from error
            try:
                body = resp.json()
            except ValueError as error:
                raise FeishuError(f"Feishu auth returned non-JSON HTTP {resp.status_code}") from error
            if not isinstance(body, dict) or body.get("code") != 0 or not body.get("tenant_access_token"):
                msg = body.get("msg") if isinstance(body, dict) else f"HTTP {resp.status_code}"
                raise FeishuError(f"Feishu tenant_access_token failed: {msg}")
            token = str(body["tenant_access_token"])
            expire = float(body.get("expire") or 7200)
            self._tenant_token = token
            self._token_expires_at = now + max(60.0, expire - 120.0)
            return token

    async def _ensure_bot_open_id(self) -> None:
        if self._bot_open_id:
            return
        with contextlib.suppress(Exception):
            token = await self._get_tenant_token()
            resp = await self._http().get(
                f"{self._api_base}/open-apis/bot/v3/info/",
                headers={"Authorization": f"Bearer {token}"},
            )
            body = resp.json()
            bot_obj = body.get("bot") if isinstance(body, dict) else None
            if isinstance(bot_obj, dict) and bot_obj.get("open_id"):
                self._bot_open_id = str(bot_obj["open_id"])

    async def _open_socket(self) -> Any:
        await self._ensure_bot_open_id()
        resp: Any = None
        for attempt in range(2):
            try:
                resp = await self._http().post(
                    f"{self._api_base}/callback/ws/endpoint",
                    headers={"locale": "zh"},
                    json={"AppID": self._app_id, "AppSecret": self._app_secret},
                )
                break
            except Exception as error:  # noqa: BLE001
                if attempt == 0 and is_transient_transport_error(error):
                    await self._retire_http()
                    continue
                raise FeishuError(
                    f"Feishu ws/endpoint request failed: {_redact_secret(str(error), self._app_secret)}"
                ) from error
        try:
            body = resp.json()
        except ValueError as error:
            raise FeishuError(f"Feishu ws/endpoint returned non-JSON HTTP {resp.status_code}") from error
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(body, dict) or body.get("code") != 0 or not isinstance(data, dict) or not data.get("URL"):
            msg = body.get("msg") if isinstance(body, dict) else f"HTTP {resp.status_code}"
            raise FeishuError(f"Feishu ws/endpoint failed: {msg}")
        url = str(data["URL"])
        if self._ws_connect is None and not _ws_url_allowed(url):
            raise FeishuError("Feishu returned a disallowed WebSocket endpoint URL")
        client_cfg = data.get("ClientConfig")
        if isinstance(client_cfg, dict) and isinstance(client_cfg.get("PingInterval"), (int, float)):
            interval = float(client_cfg["PingInterval"])
            self._ping_interval = min(_MAX_PING_INTERVAL, max(_MIN_PING_INTERVAL, interval))
        parsed_qs = parse_qs(urlparse(url).query)
        raw_sid = (parsed_qs.get("service_id") or ["0"])[0]
        self._service_id = int(raw_sid) if raw_sid.lstrip("-").isdigit() else 0

        if self._ws_connect is not None:
            ws = await self._ws_connect(url)
        else:
            ws = await open_resilient_ws(url, ping_interval=20.0, ping_timeout=20.0, open_timeout=15.0)
        self._ws = ws
        self._pong_event.clear()
        self._start_ping_loop(ws)
        return ws

    def _start_ping_loop(self, ws: Any) -> None:
        if self._ping_task is not None and not self._ping_task.done():
            self._ping_task.cancel()

        async def _send_ping_once() -> bool:
            self._pong_event.clear()
            ping_frame = Pbbp2Frame(
                seq_id=0,
                log_id=0,
                service=self._service_id,
                method=_FRAME_METHOD_CONTROL,
                headers=[("type", "ping")],
            )
            async with self._send_lock:
                await safe_ws_send(ws, encode_pbbp2_frame(ping_frame))
            try:
                await asyncio.wait_for(self._pong_event.wait(), timeout=self._pong_timeout)
                return True
            except asyncio.TimeoutError:
                return False

        async def _ping() -> None:
            try:
                while self._ws is ws:
                    await asyncio.sleep(self._ping_interval)
                    if self._ws is not ws:
                        return
                    if not await _send_ping_once() and not await _send_ping_once():
                        await safe_ws_close(ws)
                        return
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001 - receive loop observes close and reconnects
                await safe_ws_close(ws)

        self._ping_task = asyncio.create_task(_ping(), name="feishu-ws-ping")

    async def _close_socket(self) -> None:
        ping_task, self._ping_task = self._ping_task, None
        if ping_task is not None and not ping_task.done():
            ping_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ping_task
        ws, self._ws = self._ws, None
        self._partials.clear()
        await safe_ws_close(ws)

    def _reassemble_payload(self, frame: Pbbp2Frame) -> bytes | None:
        raw_sum = frame.header("sum", "1")
        raw_seq = frame.header("seq", "0")
        total = int(raw_sum) if raw_sum.isdigit() else 1
        seq = int(raw_seq) if raw_seq.isdigit() else 0
        if total <= 1:
            return frame.payload
        if total > _MAX_PARTIAL_CHUNKS or not (0 <= seq < total):
            return None
        msg_id = frame.header("message_id") or str(frame.seq_id)
        now = time.monotonic()
        # Prune stale partial assemblies.
        for key in [k for k, (ts, _, _) in self._partials.items() if now - ts > _PARTIAL_FRAME_TTL]:
            self._partials.pop(key, None)
        if msg_id not in self._partials and len(self._partials) >= _MAX_PARTIAL_FRAMES:
            oldest = min(self._partials.items(), key=lambda pair: pair[1][0])[0]
            self._partials.pop(oldest, None)
        entry = self._partials.get(msg_id)
        if entry is None:
            chunks: dict[int, bytes] = {}
            self._partials[msg_id] = (now, total, chunks)
        else:
            _, _, chunks = entry
        chunks[seq] = frame.payload
        if len(chunks) < total:
            return None
        self._partials.pop(msg_id, None)
        return b"".join(chunks.get(i, b"") for i in range(total))

    def _parse_event(self, payload: bytes) -> Delivery | None:
        try:
            body = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        header = body.get("header")
        event = body.get("event")
        if not isinstance(header, dict) or not isinstance(event, dict):
            return None
        if header.get("event_type") != "im.message.receive_v1":
            return None
        sender = event.get("sender")
        message = event.get("message")
        if not isinstance(sender, dict) or not isinstance(message, dict):
            return None
        if str(sender.get("sender_type") or "").lower() == "app":
            return None
        raw_sender_id = sender.get("sender_id")
        sender_id_obj: dict[str, Any] = raw_sender_id if isinstance(raw_sender_id, dict) else {}
        user_id = str(
            sender_id_obj.get("open_id") or sender_id_obj.get("user_id") or sender_id_obj.get("union_id") or ""
        ).strip()
        if not user_id or (self._bot_open_id and user_id == self._bot_open_id):
            return None

        message_id = str(message.get("message_id") or "").strip()
        chat_id = str(message.get("chat_id") or "").strip()
        if not message_id or not chat_id:
            return None
        chat_type = str(message.get("chat_type") or "p2p").lower()
        is_group = chat_type != "p2p"

        raw_mentions = message.get("mentions")
        mentions: list[Any] = raw_mentions if isinstance(raw_mentions, list) else []
        mentioned = False
        mention_keys: list[str] = []
        for item in mentions:
            if not isinstance(item, dict):
                continue
            raw_mid = item.get("id")
            mid: dict[str, Any] = raw_mid if isinstance(raw_mid, dict) else {}
            m_open_id = str(mid.get("open_id") or "").strip()
            m_key = str(item.get("key") or "").strip()
            if self._bot_open_id and m_open_id == self._bot_open_id:
                mentioned = True
                if m_key:
                    mention_keys.append(m_key)

        msg_type = str(message.get("message_type") or "").lower()
        raw_content = str(message.get("content") or "")
        text = ""
        pending: list[PendingMedia] = []
        rejected: list[str] = []
        try:
            parsed_content = json.loads(raw_content) if raw_content else {}
        except ValueError:
            parsed_content = {}
        if not isinstance(parsed_content, dict):
            parsed_content = {}

        if msg_type == "text":
            text = str(parsed_content.get("text") or "")
        elif msg_type == "image":
            image_key = str(parsed_content.get("image_key") or "").strip()
            if image_key:
                pending.append(
                    PendingMedia(
                        kind="image",
                        ref=f"{message_id}:{image_key}",
                        media_type="image/png",
                        filename=f"{image_key}.png",
                    )
                )
        elif msg_type == "post":
            text, pending = _extract_post_content(parsed_content, message_id)
        else:
            rejected.append(f"unsupported Feishu message type: {msg_type or 'unknown'}")

        for key in mention_keys:
            text = text.replace(key, " ")
        if is_group and mentioned:
            text = _AT_PLACEHOLDER_RE.sub("", text)
        text = text.strip()
        if not text and not pending and not rejected:
            return None

        event_id = str(header.get("event_id") or message_id)
        return Delivery(
            message=IncomingMessage(
                event_id=event_id,
                chat_id=chat_id,
                user_id=user_id,
                text=text,
                pending_media=tuple(pending),
                rejected_media=tuple(rejected),
                reply_token=message_id,
                is_group=is_group,
                mentioned=mentioned,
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
                raw = await ws.recv()
            except asyncio.CancelledError:
                await self._close_socket()
                raise
            except Exception as error:  # noqa: BLE001
                await self._close_socket()
                raise FeishuError(f"Feishu WebSocket closed: {error}") from error
            if not isinstance(raw, (bytes, bytearray)):
                continue
            try:
                frame = decode_pbbp2_frame(bytes(raw))
            except ValueError:
                continue

            if frame.method == _FRAME_METHOD_CONTROL:
                if frame.header("type") == "pong":
                    self._pong_event.set()
                    if frame.payload:
                        with contextlib.suppress(ValueError, UnicodeDecodeError):
                            cfg = json.loads(frame.payload.decode("utf-8"))
                            if isinstance(cfg, dict) and isinstance(cfg.get("PingInterval"), (int, float)):
                                self._ping_interval = min(
                                    _MAX_PING_INTERVAL, max(_MIN_PING_INTERVAL, float(cfg["PingInterval"]))
                                )
                continue

            if frame.method != _FRAME_METHOD_DATA:
                continue

            started = time.monotonic()
            assembled = self._reassemble_payload(frame)
            delivery: Delivery | None = None
            if assembled is not None and frame.header("type") == "event":
                delivery = self._parse_event(assembled)
            if delivery is not None:
                # Queue BEFORE sending ACK so a reconnect cancellation right after ACK never loses it.
                self._queue.append(delivery)

            # Always ACK within the 3-second budget so Feishu never redelivers the event.
            elapsed_ms = str(int((time.monotonic() - started) * 1000))
            ack_frame = Pbbp2Frame(
                seq_id=frame.seq_id,
                log_id=frame.log_id,
                service=frame.service,
                method=frame.method,
                headers=[*frame.headers, ("biz_rt", elapsed_ms)],
                payload_encoding=frame.payload_encoding,
                payload_type=frame.payload_type,
                payload=b'{"code":200}',
                log_id_new=frame.log_id_new,
            )
            try:
                async with self._send_lock:
                    await safe_ws_send(ws, encode_pbbp2_frame(ack_frame))
            except asyncio.CancelledError:
                await self._close_socket()
                raise
            except Exception as error:  # noqa: BLE001
                await self._close_socket()
                raise FeishuError(f"Feishu WebSocket ACK failed: {error}") from error

    async def _post_api(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        force_refresh = False
        refreshed = False
        for attempt in range(3):
            token = await self._get_tenant_token(force_refresh=force_refresh)
            force_refresh = False
            try:
                resp = await self._http().post(
                    f"{self._api_base}{path}",
                    headers={"Authorization": f"Bearer {token}"},
                    json=payload,
                )
            except Exception as error:  # noqa: BLE001
                if attempt < 2 and is_transient_transport_error(error):
                    await self._retire_http()
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise FeishuError(
                    f"Feishu {path} request failed: {_redact_secret(str(error), self._app_secret)}"
                ) from error
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 2:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            try:
                body = resp.json()
            except ValueError as error:
                raise FeishuError(f"Feishu {path} returned non-JSON HTTP {resp.status_code}") from error
            if isinstance(body, dict) and body.get("code") in _TOKEN_EXPIRED_CODES and not refreshed and attempt < 2:
                refreshed = True
                force_refresh = True
                continue
            if not isinstance(body, dict):
                raise FeishuError(f"Feishu {path} returned unexpected response")
            return body
        raise FeishuError(f"Feishu {path} authentication failed")

    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        content = json.dumps({"text": text}, ensure_ascii=False)
        if reply_token:
            safe_id = quote(reply_token, safe="")
            body = await self._post_api(
                f"/open-apis/im/v1/messages/{safe_id}/reply",
                {"msg_type": "text", "content": content},
            )
            if body.get("code") == 0:
                return
            # Fall back to direct chat message if the original message was deleted/withdrawn.
        body = await self._post_api(
            "/open-apis/im/v1/messages?receive_id_type=chat_id",
            {"receive_id": chat_id, "msg_type": "text", "content": content},
        )
        if body.get("code") != 0:
            raise FeishuError(f"Feishu send message failed: {body.get('msg') or body.get('code')}")

    async def fetch_media(self, item: PendingMedia) -> MediaAttachment | None:
        if ":" not in item.ref:
            return None
        message_id, file_key = item.ref.split(":", 1)
        if not message_id or not file_key or "/" in message_id or "/" in file_key or ".." in item.ref:
            return None
        url = (
            f"{self._api_base}/open-apis/im/v1/messages/{quote(message_id, safe='')}"
            f"/resources/{quote(file_key, safe='')}?type=image"
        )
        data: bytes | None = None
        for attempt in range(2):
            token = await self._get_tenant_token(force_refresh=(attempt == 1))
            data = await stream_download_limited(
                self._http(),
                url,
                max_bytes=_MAX_DOWNLOAD_BYTES,
                allowed_hosts=self._allowed_api_hosts,
                headers={"Authorization": f"Bearer {token}"},
                follow_redirects=False,
            )
            if data is not None:
                break
        if data is None:
            return None
        media_type = _sniff_image_media_type(data, item.media_type or "image/png")
        return MediaAttachment(kind=item.kind, media_type=media_type, data=data, filename=item.filename)

    async def aclose(self) -> None:
        await self._close_socket()
        await self._reset_http(force=True)


__all__ = [
    "DOMAIN_FEISHU",
    "DOMAIN_LARK",
    "FeishuAdapter",
    "FeishuBotInfo",
    "FeishuError",
    "Pbbp2Frame",
    "decode_pbbp2_frame",
    "encode_pbbp2_frame",
    "feishu_api_base",
    "verify_feishu_credentials",
]
