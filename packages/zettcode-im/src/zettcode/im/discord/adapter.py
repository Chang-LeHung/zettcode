"""Discord Gateway v10 WebSocket + REST adapter (no public webhook required)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..adapter import (
    PLATFORM_DISCORD,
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

_API_BASE = "https://discord.com/api/v10"
# GUILDS (1<<0) | GUILD_MESSAGES (1<<9) | DIRECT_MESSAGES (1<<12) | MESSAGE_CONTENT (1<<15)
DISCORD_INTENTS = (1 << 0) | (1 << 9) | (1 << 12) | (1 << 15)
# ViewChannel (1024) | SendMessages (2048) | ReadMessageHistory (65536) | SendMessagesInThreads (274877906944)
_INVITE_PERMISSIONS = 1024 | 2048 | 65536 | 274877906944
_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
_DISCORD_CDN_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")
_NON_RESUMABLE_CLOSE_CODES = frozenset({4004, 4007, 4009, 4010, 4011, 4012, 4013, 4014})


class DiscordError(RuntimeError):
    """Raised when Discord REST API or Gateway v10 fails."""


@dataclass(frozen=True, slots=True)
class DiscordBotInfo:
    """Verified Discord bot identity returned by ``GET /users/@me``."""

    bot_id: str
    username: str
    global_name: str = ""

    @property
    def handle(self) -> str:
        return f"@{self.username}" if self.username else self.bot_id

    @property
    def invite_url(self) -> str:
        return discord_invite_url(self.bot_id)


def discord_invite_url(application_id: str) -> str:
    """Return an OAuth2 invite URL with minimal permissions for a Discord bot."""
    app_id = application_id.strip()
    if not app_id:
        return ""
    return f"https://discord.com/oauth2/authorize?client_id={app_id}&scope=bot&permissions={_INVITE_PERMISSIONS}"


async def verify_discord_token(token: str, *, client: Any | None = None, api_base: str = _API_BASE) -> DiscordBotInfo:
    """Verify a Discord Bot Token via ``GET /users/@me``."""
    cleaned = token.strip()
    if cleaned.lower().startswith("bot "):
        cleaned = cleaned[4:].strip()
    if not cleaned:
        raise DiscordError("Discord Bot Token is required")
    import httpx

    owns = client is None
    http = client or make_http_client(read_timeout=15.0)
    try:
        resp = await http.get(
            f"{api_base.rstrip('/')}/users/@me",
            headers={"Authorization": f"Bot {cleaned}"},
        )
        if resp.status_code == 401:
            raise DiscordError("Discord rejected the Bot Token (401 Unauthorized)")
        if resp.status_code != 200:
            raise DiscordError(f"Discord verification failed (HTTP {resp.status_code})")
        try:
            body = resp.json()
        except ValueError as error:
            raise DiscordError(f"Discord /users/@me returned non-JSON HTTP {resp.status_code}") from error
        if not isinstance(body, dict) or not body.get("id"):
            raise DiscordError("Discord /users/@me returned an invalid profile")
        return DiscordBotInfo(
            bot_id=str(body["id"]),
            username=str(body.get("username", "") or ""),
            global_name=str(body.get("global_name", "") or ""),
        )
    except httpx.HTTPError as error:
        raise DiscordError(f"Could not reach Discord API: {error}") from error
    finally:
        if owns:
            await http.aclose()


class DiscordAdapter(ChannelAdapter):
    """Outbound Discord Gateway v10 WebSocket + REST adapter."""

    platform = PLATFORM_DISCORD
    max_chunk = 1900
    uses_long_poll = False

    def __init__(
        self,
        *,
        token: str,
        bot_user_id: str = "",
        api_base: str = _API_BASE,
        http_client: Any | None = None,
        ws_connect: Any | None = None,
    ) -> None:
        cleaned = token.strip()
        if cleaned.lower().startswith("bot "):
            cleaned = cleaned[4:].strip()
        if not cleaned:
            raise ValueError("Discord Bot Token is required")
        self._token = cleaned
        self._bot_user_id = bot_user_id.strip()
        self._api_base = api_base.rstrip("/")
        self._http_client = http_client
        self._owns_http = http_client is None
        self._retired = RetiredHttpPool()
        self._ws_connect = ws_connect
        self._ws: Any = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._heartbeat_acked = True
        self._seq: int | None = None
        self._session_id: str = ""
        self._resume_url: str = ""
        self._pending: deque[Delivery] = deque()
        self._closed = False

    def _http(self) -> Any:
        if self._http_client is None:
            self._http_client = make_http_client(read_timeout=20.0)
            self._owns_http = True
        return self._http_client

    async def _retire_http(self) -> None:
        if self._owns_http and self._http_client is not None:
            client, self._http_client = self._http_client, None
            await self._retired.retire(client)
        else:
            await self._retired.drain(force=False)

    async def _reset_http(self, *, force: bool = False) -> None:
        if force:
            if self._owns_http and self._http_client is not None:
                client, self._http_client = self._http_client, None
                with contextlib.suppress(Exception):
                    await client.aclose()
            await self._retired.drain(force=True)
        else:
            await self._retire_http()

    async def connect(self) -> None:
        self._closed = False
        if self._ws is None:
            await self._connect()

    async def reset(self) -> bool:
        # Preserve resumable session_id / resume_url / seq across transient network drops while
        # recycling the socket and HTTP connection pool.
        await self._drop_socket(clear_session=False)
        await self._reset_http()
        return True

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bot {self._token}"}

    async def _gateway_url(self) -> tuple[str, bool]:
        if self._resume_url:
            base = self._resume_url.rstrip("/")
            return f"{base}/?v=10&encoding=json", True
        resp: Any = None
        for attempt in range(2):
            try:
                resp = await self._http().get(f"{self._api_base}/gateway/bot", headers=self._headers())
                break
            except Exception as error:  # noqa: BLE001
                if attempt == 0 and is_transient_transport_error(error):
                    await self._retire_http()
                    continue
                raise DiscordError(f"Discord /gateway/bot request failed: {error}") from error
        if resp.status_code == 401:
            raise DiscordError("Discord rejected the Bot Token (401 Unauthorized)")
        if resp.status_code != 200:
            raise DiscordError(f"Discord /gateway/bot failed (HTTP {resp.status_code})")
        try:
            body = resp.json()
        except ValueError as error:
            raise DiscordError(f"Discord /gateway/bot returned non-JSON HTTP {resp.status_code}") from error
        url = str(body.get("url", "") or "").rstrip("/") if isinstance(body, dict) else ""
        if not url:
            raise DiscordError("Discord /gateway/bot returned no gateway URL")
        return f"{url}/?v=10&encoding=json", False

    async def _connect(self) -> Any:
        url, used_resume = await self._gateway_url()
        try:
            if self._ws_connect is not None:
                ws = await self._ws_connect(url)
            else:
                ws = await open_resilient_ws(url, ping_interval=20.0, ping_timeout=20.0, open_timeout=15.0)
        except BaseException:
            if used_resume:
                self._session_id = ""
                self._resume_url = ""
                self._seq = None
            raise
        self._ws = ws
        self._heartbeat_acked = True
        try:
            try:
                hello_raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            except asyncio.TimeoutError as error:
                raise DiscordError("Timed out waiting for Discord Gateway Hello (op 10)") from error
            hello = json.loads(hello_raw)
            if not isinstance(hello, dict) or hello.get("op") != 10:
                raise DiscordError("Discord Gateway did not greet with Hello (op 10)")
            interval_ms = int((hello.get("d") or {}).get("heartbeat_interval", 41250))
            self._start_heartbeat(ws, max(1.0, interval_ms / 1000.0))
            if self._session_id and self._seq is not None:
                await safe_ws_send(
                    ws,
                    json.dumps(
                        {
                            "op": 6,
                            "d": {"token": self._token, "session_id": self._session_id, "seq": self._seq},
                        }
                    ),
                )
            else:
                await safe_ws_send(
                    ws,
                    json.dumps(
                        {
                            "op": 2,
                            "d": {
                                "token": self._token,
                                "intents": DISCORD_INTENTS,
                                "properties": {"os": "linux", "browser": "zettcode", "device": "zettcode"},
                            },
                        }
                    ),
                )
        except BaseException:
            await self._drop_socket(clear_session=used_resume)
            raise
        return ws

    def _start_heartbeat(self, ws: Any, interval: float) -> None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()

        async def _beat() -> None:
            while not self._closed and self._ws is ws:
                await asyncio.sleep(interval)
                if self._closed or self._ws is not ws:
                    return
                if not self._heartbeat_acked:
                    # Zombie half-open socket: force close so `receive()` reconnects cleanly.
                    await safe_ws_close(ws)
                    return
                self._heartbeat_acked = False
                try:
                    await safe_ws_send(ws, json.dumps({"op": 1, "d": self._seq}))
                except Exception:  # noqa: BLE001
                    await safe_ws_close(ws)
                    return

        self._heartbeat_task = asyncio.create_task(_beat())

    async def _drop_socket(self, *, clear_session: bool = False) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._heartbeat_task
            self._heartbeat_task = None
        ws, self._ws = self._ws, None
        await safe_ws_close(ws)
        if clear_session:
            self._session_id = ""
            self._resume_url = ""
            self._seq = None

    async def receive(self, cursor: str | None) -> Delivery:
        del cursor
        if self._pending:
            return self._pending.popleft()
        while not self._closed:
            ws = self._ws or await self._connect()
            try:
                raw = await ws.recv()
            except asyncio.CancelledError:
                await self._drop_socket(clear_session=False)
                raise
            except Exception as error:
                close_code = getattr(error, "code", None)
                if close_code == 4014:
                    await self._drop_socket(clear_session=True)
                    raise DiscordError(
                        "Discord closed the gateway (4014 Disallowed Intents): enable Message Content Intent in "
                        "the Discord Developer Portal -> Bot settings"
                    ) from error
                if close_code == 4004:
                    await self._drop_socket(clear_session=True)
                    raise DiscordError("Discord authentication failed (4004): invalid Bot Token") from error
                await self._drop_socket(clear_session=close_code in _NON_RESUMABLE_CLOSE_CODES)
                raise DiscordError(f"Discord Gateway disconnected: {error}") from error
            try:
                frame = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            seq = frame.get("s")
            if isinstance(seq, int):
                self._seq = seq
            op = frame.get("op")
            if op == 11:
                self._heartbeat_acked = True
                continue
            if op == 1:
                try:
                    await safe_ws_send(ws, json.dumps({"op": 1, "d": self._seq}))
                except asyncio.CancelledError:
                    await self._drop_socket(clear_session=False)
                    raise
                except Exception as error:
                    await self._drop_socket(clear_session=False)
                    raise DiscordError(f"Discord heartbeat send failed: {error}") from error
                continue
            if op == 7:
                await self._drop_socket(clear_session=False)
                continue
            if op == 9:
                resumable = frame.get("d") is True
                await self._drop_socket(clear_session=not resumable)
                await asyncio.sleep(1.5)
                continue
            if op != 0:
                continue
            event_name = frame.get("t")
            data = frame.get("d")
            if not isinstance(data, dict):
                continue
            if event_name == "READY":
                self._session_id = str(data.get("session_id", "") or "")
                self._resume_url = str(data.get("resume_gateway_url", "") or "")
                user = data.get("user")
                if isinstance(user, dict) and user.get("id"):
                    self._bot_user_id = str(user["id"])
                continue
            if event_name == "MESSAGE_CREATE":
                delivery = self._parse_message(data)
                if delivery is not None:
                    return delivery
        raise DiscordError("Discord adapter closed")

    def _parse_message(self, data: dict[str, Any]) -> Delivery | None:
        author = data.get("author")
        if not isinstance(author, dict) or author.get("bot") is True:
            return None
        user_id = str(author.get("id", "") or "")
        channel_id = str(data.get("channel_id", "") or "")
        msg_id = str(data.get("id", "") or "")
        if not user_id or not channel_id or (self._bot_user_id and user_id == self._bot_user_id):
            return None

        username = str(author.get("username", "") or "")
        global_name = str(author.get("global_name", "") or "")
        user_name = f"@{username}" if username else global_name

        is_group = bool(data.get("guild_id"))
        raw_text = str(data.get("content", "") or "")
        mentioned = not is_group
        if is_group and self._bot_user_id:
            mentions = data.get("mentions")
            if isinstance(mentions, list) and any(
                isinstance(m, dict) and str(m.get("id", "")) == self._bot_user_id for m in mentions
            ):
                mentioned = True
            pattern = rf"<@!?{re.escape(self._bot_user_id)}>"
            if re.search(pattern, raw_text):
                mentioned = True
                raw_text = re.sub(pattern, "", raw_text).strip()

        media, pending_media, rejected = self._extract_attachment_refs(data)
        if not raw_text.strip() and not media and not pending_media and not rejected:
            return None
        return Delivery(
            message=IncomingMessage(
                event_id=msg_id,
                chat_id=channel_id,
                user_id=user_id,
                user_name=user_name,
                text=raw_text.strip(),
                media=tuple(media),
                pending_media=tuple(pending_media),
                rejected_media=tuple(rejected),
                reply_token=msg_id or None,
                is_group=is_group,
                mentioned=mentioned,
            ),
            cursor=msg_id,
        )

    @staticmethod
    def _extract_attachment_refs(
        data: dict[str, Any],
    ) -> tuple[list[MediaAttachment], list[PendingMedia], list[str]]:
        media: list[MediaAttachment] = []
        pending: list[PendingMedia] = []
        rejected: list[str] = []
        attachments = data.get("attachments")
        if not isinstance(attachments, list):
            return media, pending, rejected
        for item in attachments:
            if not isinstance(item, dict):
                continue
            mime = str(item.get("content_type", "") or "").split(";")[0].strip()
            name = str(item.get("filename", "") or "")
            size = item.get("size")
            if not mime.startswith("image/"):
                media.append(
                    MediaAttachment(kind="file", media_type=mime or "application/octet-stream", data=b"", filename=name)
                )
                continue
            if isinstance(size, int) and size > _MAX_DOWNLOAD_BYTES:
                rejected.append(f"{name or 'image'} exceeds 4 MiB")
                continue
            url = str(item.get("url", "") or "")
            if url:
                pending.append(
                    PendingMedia(
                        kind="image",
                        ref=url,
                        media_type=mime,
                        filename=name,
                        size_hint=size if isinstance(size, int) else None,
                    )
                )
        return media, pending, rejected

    async def fetch_media(self, item: PendingMedia) -> MediaAttachment | None:
        raw = await stream_download_limited(
            self._http(),
            item.ref,
            max_bytes=_MAX_DOWNLOAD_BYTES,
            allowed_hosts=_DISCORD_CDN_HOSTS,
        )
        if raw is None:
            return None
        return MediaAttachment(
            kind="image", media_type=item.media_type or "image/png", data=raw, filename=item.filename
        )

    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        body: dict[str, Any] = {"content": text}
        if reply_token:
            body["message_reference"] = {"message_id": reply_token, "fail_if_not_exists": False}
        url = f"{self._api_base}/channels/{chat_id}/messages"
        for attempt in range(3):
            try:
                resp = await self._http().post(url, headers=self._headers(), json=body)
            except Exception as error:  # noqa: BLE001
                if attempt < 2 and is_transient_transport_error(error):
                    await self._retire_http()
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise DiscordError(f"Discord send message request failed: {error}") from error
            if resp.status_code in (200, 201):
                return
            if resp.status_code == 429 and attempt < 2:
                delay = 1.0
                with contextlib.suppress(ValueError, TypeError):
                    payload = resp.json()
                    if isinstance(payload, dict) and isinstance(payload.get("retry_after"), (int, float)):
                        delay = max(0.2, min(10.0, float(payload["retry_after"])))
                await asyncio.sleep(delay)
                continue
            if resp.status_code >= 500 and attempt < 2:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            raise DiscordError(f"Discord send message failed (HTTP {resp.status_code}): {resp.text[:200]}")

    async def send_typing(self, chat_id: str, *, reply_token: str | None = None) -> None:
        del reply_token
        try:
            await self._http().post(f"{self._api_base}/channels/{chat_id}/typing", headers=self._headers())
        except Exception:  # noqa: BLE001 - typing indicator is best-effort
            pass

    async def aclose(self) -> None:
        self._closed = True
        await self._drop_socket(clear_session=False)
        await self._reset_http(force=True)


__all__ = [
    "DISCORD_INTENTS",
    "DiscordAdapter",
    "DiscordBotInfo",
    "DiscordError",
    "discord_invite_url",
    "verify_discord_token",
]
