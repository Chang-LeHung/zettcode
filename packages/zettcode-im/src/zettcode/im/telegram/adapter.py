"""Telegram Bot API long-polling adapter (no public IP or webhook required)."""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
import re
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from ..adapter import (
    PLATFORM_TELEGRAM,
    ChannelAdapter,
    Delivery,
    IncomingMessage,
    MediaAttachment,
    PendingMedia,
    stream_download_limited,
)
from ..net import RetiredHttpPool, is_transient_transport_error, make_http_client

_API_ORIGIN = "https://api.telegram.org"
_POLL_TIMEOUT = 30
_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
_BOT_TOKEN_PATH_RE = re.compile(r"/bot[^/\s]+/")


def _redact_token(text: str) -> str:
    return _BOT_TOKEN_PATH_RE.sub("/bot<redacted>/", text)


class TelegramError(RuntimeError):
    """Raised when the Telegram Bot API rejects a request."""


@dataclass(frozen=True, slots=True)
class TelegramBotInfo:
    """Verified Telegram bot identity returned by ``getMe``."""

    bot_id: str
    username: str
    first_name: str

    @property
    def handle(self) -> str:
        return f"@{self.username}" if self.username else self.first_name or self.bot_id

    @property
    def link(self) -> str:
        return f"https://t.me/{self.username}" if self.username else ""


async def verify_telegram_token(
    token: str, *, client: Any | None = None, api_origin: str = _API_ORIGIN
) -> TelegramBotInfo:
    """Verify a BotFather token by calling ``getMe`` and return the bot's identity."""
    cleaned = token.strip()
    if not cleaned or ":" not in cleaned:
        raise TelegramError("Invalid Telegram bot token format (expected '<id>:<secret>' from @BotFather)")

    owns = client is None
    http = client or make_http_client(read_timeout=15.0)
    try:
        response = await http.get(f"{api_origin.rstrip('/')}/bot{cleaned}/getMe")
        try:
            body = response.json()
        except ValueError as error:
            raise TelegramError(f"Telegram returned non-JSON HTTP {response.status_code}") from error
        if not isinstance(body, dict) or not body.get("ok"):
            desc = body.get("description") if isinstance(body, dict) else f"HTTP {response.status_code}"
            raise TelegramError(f"Telegram authentication failed: {_redact_token(str(desc))}")
        result = body.get("result")
        if not isinstance(result, dict):
            raise TelegramError("Telegram getMe returned no bot profile")
        return TelegramBotInfo(
            bot_id=str(result.get("id", "")),
            username=str(result.get("username", "") or ""),
            first_name=str(result.get("first_name", "") or ""),
        )
    except TelegramError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001
        raise TelegramError(f"Could not reach Telegram API: {_redact_token(str(error))}") from error
    finally:
        if owns:
            await http.aclose()


class TelegramAdapter(ChannelAdapter):
    """Outbound HTTP long-polling adapter for Telegram bots."""

    platform = PLATFORM_TELEGRAM
    max_chunk = 3800
    uses_long_poll = True

    def __init__(
        self,
        *,
        token: str,
        bot_username: str = "",
        bot_id: str = "",
        api_origin: str = _API_ORIGIN,
        poll_timeout: int = _POLL_TIMEOUT,
        client: Any | None = None,
    ) -> None:
        if not token.strip():
            raise ValueError("Telegram bot token is required")
        self._token = token.strip()
        self._bot_username = bot_username.lstrip("@").strip()
        self._bot_id = bot_id.strip()
        self._api_origin = api_origin.rstrip("/")
        self._api_host = urlparse(self._api_origin).hostname or "api.telegram.org"
        self._poll_timeout = max(1, int(poll_timeout))
        self._client = client
        self._owns_client = client is None
        # Separate outbound API client from the long-poll client so send() retries never close getUpdates.
        self._api_client: Any | None = None
        self._retired = RetiredHttpPool()
        self._offset: int | None = None
        self._pending: deque[Delivery] = deque()

    def _poll_http(self) -> Any:
        if self._client is None:
            self._client = make_http_client(read_timeout=float(self._poll_timeout) + 15.0, connect_timeout=10.0)
            self._owns_client = True
        return self._client

    def _api_http(self) -> Any:
        if not self._owns_client:
            return self._poll_http()
        if self._api_client is None:
            self._api_client = make_http_client(read_timeout=20.0, connect_timeout=10.0)
        return self._api_client

    async def _retire_api_http(self) -> None:
        if self._owns_client and self._api_client is not None:
            client, self._api_client = self._api_client, None
            await self._retired.retire(client)
        else:
            await self._retired.drain(force=False)

    async def _reset_poll_http(self) -> None:
        if self._owns_client and self._client is not None:
            client, self._client = self._client, None
            with contextlib.suppress(Exception):
                await client.aclose()

    async def _reset_all_http(self) -> None:
        await self._reset_poll_http()
        if self._owns_client and self._api_client is not None:
            client, self._api_client = self._api_client, None
            with contextlib.suppress(Exception):
                await client.aclose()
        await self._retired.drain(force=True)

    async def connect(self) -> None:
        info = await verify_telegram_token(self._token, client=self._api_http(), api_origin=self._api_origin)
        self._bot_id = info.bot_id
        self._bot_username = info.username

    async def reset(self) -> bool:
        await self._reset_poll_http()
        # Retire the API client gracefully (never aborting an in-flight send/fetch_media on idle poll recycle).
        await self._retire_api_http()
        return True

    def _url(self, method: str) -> str:
        return f"{self._api_origin}/bot{self._token}/{method}"

    async def _ensure_identity(self) -> None:
        if self._bot_username and self._bot_id:
            return
        info = await verify_telegram_token(self._token, client=self._api_http(), api_origin=self._api_origin)
        self._bot_id = info.bot_id
        self._bot_username = info.username

    async def receive(self, cursor: str | None) -> Delivery:
        if self._pending:
            return self._pending.popleft()
        if self._offset is None and cursor and cursor.isdigit():
            self._offset = int(cursor)
        await self._ensure_identity()
        while True:
            payload: dict[str, Any] = {
                "timeout": self._poll_timeout,
                "allowed_updates": ["message"],
            }
            if self._offset is not None:
                payload["offset"] = self._offset
            try:
                response = await self._poll_http().post(self._url("getUpdates"), json=payload)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                raise TelegramError(f"Telegram getUpdates transport error: {_redact_token(str(error))}") from error
            if response.status_code == 409:
                raise TelegramError("Another Telegram poller is already using this bot token (HTTP 409 Conflict)")
            try:
                body = response.json()
            except ValueError as error:
                raise TelegramError(f"Telegram getUpdates returned non-JSON HTTP {response.status_code}") from error
            if not isinstance(body, dict) or not body.get("ok"):
                desc = body.get("description") if isinstance(body, dict) else f"HTTP {response.status_code}"
                raise TelegramError(f"Telegram getUpdates failed: {_redact_token(str(desc))}")
            updates = body.get("result")
            if not isinstance(updates, list) or not updates:
                continue
            for update in updates:
                if not isinstance(update, dict):
                    continue
                update_id = update.get("update_id")
                next_offset = (update_id + 1) if isinstance(update_id, int) else self._offset
                delivery = self._parse_update(update, str(next_offset) if next_offset is not None else "")
                if isinstance(update_id, int):
                    self._offset = update_id + 1
                if delivery is not None:
                    self._pending.append(delivery)
            if self._pending:
                return self._pending.popleft()

    def _parse_update(self, update: dict[str, Any], next_cursor: str) -> Delivery | None:
        msg = update.get("message")
        if not isinstance(msg, dict):
            return None
        sender = msg.get("from")
        if not isinstance(sender, dict) or sender.get("is_bot") is True:
            return None
        chat = msg.get("chat")
        if not isinstance(chat, dict):
            return None
        chat_id = str(chat.get("id", ""))
        user_id = str(sender.get("id", ""))
        if not chat_id or not user_id:
            return None
        username = str(sender.get("username", "") or "")
        first_name = str(sender.get("first_name", "") or "")
        last_name = str(sender.get("last_name", "") or "")
        full_name = " ".join(part for part in (first_name, last_name) if part).strip()
        user_name = f"@{username}" if username else full_name

        chat_type = str(chat.get("type", "private"))
        is_group = chat_type in ("group", "supergroup")
        raw_text = str(msg.get("text") or msg.get("caption") or "")
        mentioned = False
        if not is_group:
            mentioned = True
        else:
            if self._bot_username and re.search(rf"@{re.escape(self._bot_username)}\b", raw_text, re.IGNORECASE):
                mentioned = True
                raw_text = re.sub(rf"@{re.escape(self._bot_username)}\b", "", raw_text, flags=re.IGNORECASE).strip()
            reply_from = (msg.get("reply_to_message") or {}).get("from")
            if isinstance(reply_from, dict) and self._bot_id and str(reply_from.get("id", "")) == self._bot_id:
                mentioned = True

        media, pending_media, rejected = self._extract_media_refs(msg)
        if not raw_text.strip() and not media and not pending_media and not rejected:
            return None
        message_id = str(msg.get("message_id", update.get("update_id", "")))
        return Delivery(
            message=IncomingMessage(
                event_id=str(update.get("update_id", message_id)),
                chat_id=chat_id,
                user_id=user_id,
                user_name=user_name,
                text=raw_text.strip(),
                media=tuple(media),
                pending_media=tuple(pending_media),
                rejected_media=tuple(rejected),
                reply_token=message_id or None,
                is_group=is_group,
                mentioned=mentioned,
            ),
            cursor=next_cursor,
        )

    @staticmethod
    def _extract_media_refs(
        msg: dict[str, Any],
    ) -> tuple[list[MediaAttachment], list[PendingMedia], list[str]]:
        media: list[MediaAttachment] = []
        pending: list[PendingMedia] = []
        rejected: list[str] = []
        photos = msg.get("photo")
        if isinstance(photos, list) and photos:
            sized = [p for p in photos if isinstance(p, dict) and isinstance(p.get("file_id"), str)]
            chosen = None
            for candidate in reversed(sized):
                fsize = candidate.get("file_size")
                if not isinstance(fsize, int) or fsize <= _MAX_DOWNLOAD_BYTES:
                    chosen = candidate
                    break
            if chosen is None and sized:
                rejected.append("photo exceeds 4 MiB")
            elif chosen is not None:
                fsize = chosen.get("file_size")
                pending.append(
                    PendingMedia(
                        kind="image",
                        ref=str(chosen["file_id"]),
                        media_type="image/jpeg",
                        size_hint=fsize if isinstance(fsize, int) else None,
                    )
                )
        doc = msg.get("document")
        if isinstance(doc, dict) and isinstance(doc.get("file_id"), str):
            mime = str(doc.get("mime_type", "") or "")
            fname = str(doc.get("file_name", "") or "")
            fsize = doc.get("file_size")
            if mime.startswith("image/"):
                if isinstance(fsize, int) and fsize > _MAX_DOWNLOAD_BYTES:
                    rejected.append("image attachment exceeds 4 MiB")
                else:
                    pending.append(
                        PendingMedia(
                            kind="image",
                            ref=str(doc["file_id"]),
                            media_type=mime,
                            filename=fname,
                            size_hint=fsize if isinstance(fsize, int) else None,
                        )
                    )
            else:
                media.append(
                    MediaAttachment(
                        kind="file",
                        media_type=mime or "application/octet-stream",
                        data=b"",
                        filename=fname,
                    )
                )
        return media, pending, rejected

    async def fetch_media(self, item: PendingMedia) -> MediaAttachment | None:
        http = self._api_http()
        try:
            meta_resp = await http.post(self._url("getFile"), json={"file_id": item.ref})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never leak bot token in media download error
            return None
        try:
            meta = meta_resp.json()
        except ValueError:
            return None
        if not isinstance(meta, dict) or not meta.get("ok"):
            return None
        raw_path = str((meta.get("result") or {}).get("file_path", "") or "").lstrip("/")
        if not raw_path or ".." in raw_path.split("/"):
            return None
        file_url = f"{self._api_origin}/file/bot{self._token}/{raw_path}"
        data = await stream_download_limited(
            http,
            file_url,
            max_bytes=_MAX_DOWNLOAD_BYTES,
            allowed_hosts=(self._api_host,),
        )
        if data is None:
            return None
        guessed = mimetypes.guess_type(item.filename or raw_path)[0]
        media_type = guessed if (guessed and guessed.startswith("image/")) else (item.media_type or "image/jpeg")
        return MediaAttachment(kind="image", media_type=media_type, data=data, filename=item.filename or raw_path)

    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        body: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_token and reply_token.isdigit():
            body["reply_to_message_id"] = int(reply_token)
            body["allow_sending_without_reply"] = True
        for attempt in range(3):
            try:
                response = await self._api_http().post(self._url("sendMessage"), json=body)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if attempt < 2 and is_transient_transport_error(error):
                    await self._retire_api_http()
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise TelegramError(f"Telegram sendMessage transport error: {_redact_token(str(error))}") from error
            if response.status_code >= 500 and attempt < 2:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            try:
                data = response.json()
            except ValueError as error:
                raise TelegramError(f"Telegram sendMessage returned non-JSON HTTP {response.status_code}") from error
            if response.status_code == 429 and attempt < 2:
                params = data.get("parameters") if isinstance(data, dict) else None
                retry_after = params.get("retry_after") if isinstance(params, dict) else None
                delay = max(0.2, min(10.0, float(retry_after))) if isinstance(retry_after, (int, float)) else 1.0
                await asyncio.sleep(delay)
                continue
            if not isinstance(data, dict) or not data.get("ok"):
                desc = data.get("description") if isinstance(data, dict) else f"HTTP {response.status_code}"
                raise TelegramError(f"Telegram sendMessage failed: {_redact_token(str(desc))}")
            return

    async def send_typing(self, chat_id: str, *, reply_token: str | None = None) -> None:
        del reply_token
        try:
            await self._api_http().post(self._url("sendChatAction"), json={"chat_id": chat_id, "action": "typing"})
        except Exception:  # noqa: BLE001 - typing indicator is best-effort
            pass

    async def aclose(self) -> None:
        await self._reset_all_http()


__all__ = ["TelegramAdapter", "TelegramBotInfo", "TelegramError", "verify_telegram_token"]
