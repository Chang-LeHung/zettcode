"""Slack Socket Mode WebSocket + Web API adapter (no public webhook required)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from ..adapter import (
    PLATFORM_SLACK,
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

_API_BASE = "https://slack.com/api"
_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
_SLACK_FILE_HOSTS = (".slack.com",)


class SlackError(RuntimeError):
    """Raised when Slack Web API or Socket Mode fails."""


@dataclass(frozen=True, slots=True)
class SlackBotInfo:
    """Verified Slack bot identity returned by ``auth.test`` + ``apps.connections.open``."""

    bot_user_id: str
    bot_id: str
    team: str
    user: str

    @property
    def handle(self) -> str:
        if self.user and self.team:
            return f"@{self.user} ({self.team})"
        return f"@{self.user}" if self.user else self.bot_user_id


def slack_manifest_yaml(app_name: str = "ZettCode Bot") -> str:
    """Return a ready-to-import Slack App Manifest enabling Socket Mode and required scopes."""
    safe_name = re.sub(r"[\r\n\"]+", " ", app_name).strip()[:35] or "ZettCode Bot"
    return (
        "display_information:\n"
        f'  name: "{safe_name}"\n'
        '  description: "Connect Slack to a local ZettCode Bot via Socket Mode"\n'
        "features:\n"
        "  bot_user:\n"
        f'    display_name: "{safe_name}"\n'
        "    always_online: true\n"
        "oauth_config:\n"
        "  scopes:\n"
        "    bot:\n"
        "      - app_mentions:read\n"
        "      - chat:write\n"
        "      - im:history\n"
        "      - im:read\n"
        "      - im:write\n"
        "      - channels:history\n"
        "      - groups:history\n"
        "      - files:read\n"
        "settings:\n"
        "  event_subscriptions:\n"
        "    bot_events:\n"
        "      - app_mention\n"
        "      - message.im\n"
        "      - message.channels\n"
        "      - message.groups\n"
        "  interactivity:\n"
        "    is_enabled: false\n"
        "  org_deploy_enabled: false\n"
        "  socket_mode_enabled: true\n"
        "  token_rotation_enabled: false\n"
    )


def slack_manifest_url(app_name: str = "ZettCode Bot") -> str:
    """Return a one-click Slack URL that pre-populates the Socket Mode app manifest."""
    return f"https://api.slack.com/apps?new_app=1&manifest_yaml={quote(slack_manifest_yaml(app_name))}"


async def verify_slack_tokens(
    app_token: str,
    bot_token: str,
    *,
    client: Any | None = None,
    api_base: str = _API_BASE,
) -> SlackBotInfo:
    """Validate both ``xapp-`` (Socket Mode) and ``xoxb-`` (Bot OAuth) tokens."""
    app_tok = app_token.strip()
    bot_tok = bot_token.strip()
    if not app_tok.startswith("xapp-"):
        raise SlackError("App-Level Token must start with 'xapp-' (with connections:write scope)")
    if not bot_tok.startswith("xoxb-"):
        raise SlackError("Bot User OAuth Token must start with 'xoxb-'")
    import httpx

    owns = client is None
    http = client or make_http_client(read_timeout=15.0)
    base = api_base.rstrip("/")
    try:
        auth_resp = await http.post(f"{base}/auth.test", headers={"Authorization": f"Bearer {bot_tok}"})
        try:
            auth_body = auth_resp.json()
        except ValueError as error:
            raise SlackError(f"Slack auth.test returned non-JSON HTTP {auth_resp.status_code}") from error
        if not isinstance(auth_body, dict) or not auth_body.get("ok"):
            err = auth_body.get("error") if isinstance(auth_body, dict) else f"HTTP {auth_resp.status_code}"
            raise SlackError(f"Bot token (xoxb-) rejected: {err}")

        open_resp = await http.post(f"{base}/apps.connections.open", headers={"Authorization": f"Bearer {app_tok}"})
        try:
            open_body = open_resp.json()
        except ValueError as error:
            raise SlackError(f"Slack apps.connections.open returned non-JSON HTTP {open_resp.status_code}") from error
        if not isinstance(open_body, dict) or not open_body.get("ok") or not open_body.get("url"):
            err = open_body.get("error") if isinstance(open_body, dict) else f"HTTP {open_resp.status_code}"
            raise SlackError(
                f"App token (xapp-) Socket Mode check failed ({err}); ensure Socket Mode & connections:write are enabled"
            )

        return SlackBotInfo(
            bot_user_id=str(auth_body.get("user_id", "")),
            bot_id=str(auth_body.get("bot_id", "") or ""),
            team=str(auth_body.get("team", "") or ""),
            user=str(auth_body.get("user", "") or ""),
        )
    except httpx.HTTPError as error:
        raise SlackError(f"Could not reach Slack API: {error}") from error
    finally:
        if owns:
            await http.aclose()


class SlackAdapter(ChannelAdapter):
    """Outbound Slack Socket Mode WebSocket + Web API adapter."""

    platform = PLATFORM_SLACK
    max_chunk = 3800
    uses_long_poll = False

    def __init__(
        self,
        *,
        app_token: str,
        bot_token: str,
        bot_user_id: str = "",
        reply_in_thread: bool = True,
        api_base: str = _API_BASE,
        http_client: Any | None = None,
        ws_connect: Any | None = None,
    ) -> None:
        if not app_token.strip() or not bot_token.strip():
            raise ValueError("Slack app_token (xapp-) and bot_token (xoxb-) are required")
        self._app_token = app_token.strip()
        self._bot_token = bot_token.strip()
        self._bot_user_id = bot_user_id.strip()
        self._reply_in_thread = reply_in_thread
        self._api_base = api_base.rstrip("/")
        self._http_client = http_client
        self._owns_http = http_client is None
        self._retired = RetiredHttpPool()
        self._ws_connect = ws_connect
        self._ws: Any = None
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
        await self._ensure_socket()

    async def reset(self) -> bool:
        await self._drop_socket()
        await self._reset_http()
        return True

    async def _open_socket(self) -> Any:
        if not self._bot_user_id:
            auth_resp: Any = None
            for attempt in range(2):
                try:
                    auth_resp = await self._http().post(
                        f"{self._api_base}/auth.test", headers={"Authorization": f"Bearer {self._bot_token}"}
                    )
                    break
                except Exception as error:  # noqa: BLE001
                    if attempt == 0 and is_transient_transport_error(error):
                        await self._retire_http()
                        continue
                    raise SlackError(f"Slack auth.test request failed: {error}") from error
            try:
                auth = auth_resp.json()
            except ValueError as error:
                raise SlackError(f"Slack auth.test returned non-JSON HTTP {auth_resp.status_code}") from error
            if not isinstance(auth, dict) or not auth.get("ok") or not auth.get("user_id"):
                err = auth.get("error") if isinstance(auth, dict) else f"HTTP {auth_resp.status_code}"
                raise SlackError(f"Slack auth.test failed: {err}")
            self._bot_user_id = str(auth["user_id"])
        resp: Any = None
        for attempt in range(2):
            try:
                resp = await self._http().post(
                    f"{self._api_base}/apps.connections.open", headers={"Authorization": f"Bearer {self._app_token}"}
                )
                break
            except Exception as error:  # noqa: BLE001
                if attempt == 0 and is_transient_transport_error(error):
                    await self._retire_http()
                    continue
                raise SlackError(f"Slack apps.connections.open request failed: {error}") from error
        try:
            body = resp.json()
        except ValueError as error:
            raise SlackError(f"Slack apps.connections.open returned non-JSON HTTP {resp.status_code}") from error
        if not isinstance(body, dict) or not body.get("ok") or not isinstance(body.get("url"), str):
            err = body.get("error") if isinstance(body, dict) else f"HTTP {resp.status_code}"
            raise SlackError(f"Slack apps.connections.open failed: {err}")
        url = body["url"]
        if self._ws_connect is not None:
            return await self._ws_connect(url)
        return await open_resilient_ws(url, ping_interval=20.0, ping_timeout=20.0, open_timeout=15.0)

    async def _ensure_socket(self) -> Any:
        if self._ws is None:
            self._ws = await self._open_socket()
        return self._ws

    async def _drop_socket(self) -> None:
        ws, self._ws = self._ws, None
        await safe_ws_close(ws)

    async def receive(self, cursor: str | None) -> Delivery:
        del cursor
        if self._pending:
            return self._pending.popleft()
        while not self._closed:
            ws = await self._ensure_socket()
            try:
                raw = await ws.recv()
            except asyncio.CancelledError:
                await self._drop_socket()
                raise
            except Exception as error:
                await self._drop_socket()
                raise SlackError(f"Slack Socket Mode disconnected: {error}") from error
            try:
                frame = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            frame_type = frame.get("type")
            delivery: Delivery | None = None
            if frame_type == "events_api":
                payload = frame.get("payload")
                if isinstance(payload, dict):
                    event = payload.get("event")
                    if isinstance(event, dict):
                        delivery = self._parse_event(event, event_id=str(payload.get("event_id", "")))
            if delivery is not None:
                # Queue BEFORE sending ACK so a reconnect cancellation right after ACK never loses it.
                self._pending.append(delivery)
            envelope_id = frame.get("envelope_id")
            if isinstance(envelope_id, str) and envelope_id:
                try:
                    await safe_ws_send(ws, json.dumps({"envelope_id": envelope_id}))
                except asyncio.CancelledError:
                    await self._drop_socket()
                    raise
                except Exception as error:
                    await self._drop_socket()
                    raise SlackError(f"Slack Socket Mode ACK failed: {error}") from error
            if frame_type == "disconnect":
                await self._drop_socket()
                continue
            if self._pending:
                return self._pending.popleft()
        raise SlackError("Slack adapter closed")

    def _parse_event(self, event: dict[str, Any], *, event_id: str) -> Delivery | None:
        ev_type = str(event.get("type", ""))
        if ev_type not in ("message", "app_mention"):
            return None
        subtype = str(event.get("subtype", "") or "")
        if subtype and subtype != "file_share":
            return None
        if event.get("bot_id"):
            return None
        user_id = str(event.get("user", "") or "")
        channel = str(event.get("channel", "") or "")
        if not user_id or not channel or (self._bot_user_id and user_id == self._bot_user_id):
            return None

        channel_type = str(event.get("channel_type", "") or "")
        is_group = channel_type != "im" and not channel.startswith("D")
        raw_text = str(event.get("text", "") or "")
        mentioned = not is_group or ev_type == "app_mention"
        if self._bot_user_id and f"<@{self._bot_user_id}>" in raw_text:
            mentioned = True
            raw_text = raw_text.replace(f"<@{self._bot_user_id}>", "").strip()

        ts = str(event.get("ts", "") or "")
        dedup_id = ts or event_id
        reply_token: str | None = None
        if self._reply_in_thread:
            reply_token = str(event.get("thread_ts") or ts or "") or None

        media, pending_media, rejected = self._extract_file_refs(event)
        if not raw_text.strip() and not media and not pending_media and not rejected:
            return None
        return Delivery(
            message=IncomingMessage(
                event_id=dedup_id,
                chat_id=channel,
                user_id=user_id,
                text=raw_text.strip(),
                media=tuple(media),
                pending_media=tuple(pending_media),
                rejected_media=tuple(rejected),
                reply_token=reply_token,
                is_group=is_group,
                mentioned=mentioned,
            ),
            cursor=ts,
        )

    @staticmethod
    def _extract_file_refs(
        event: dict[str, Any],
    ) -> tuple[list[MediaAttachment], list[PendingMedia], list[str]]:
        media: list[MediaAttachment] = []
        pending: list[PendingMedia] = []
        rejected: list[str] = []
        files = event.get("files")
        if not isinstance(files, list):
            return media, pending, rejected
        for item in files:
            if not isinstance(item, dict):
                continue
            mime = str(item.get("mimetype", "") or "")
            name = str(item.get("name", "") or "")
            size = item.get("size")
            if not mime.startswith("image/"):
                media.append(
                    MediaAttachment(kind="file", media_type=mime or "application/octet-stream", data=b"", filename=name)
                )
                continue
            if isinstance(size, int) and size > _MAX_DOWNLOAD_BYTES:
                rejected.append(f"{name or 'image'} exceeds 4 MiB")
                continue
            url = str(item.get("url_private_download") or item.get("url_private") or "")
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
        data = await stream_download_limited(
            self._http(),
            item.ref,
            max_bytes=_MAX_DOWNLOAD_BYTES,
            allowed_hosts=_SLACK_FILE_HOSTS,
            headers={"Authorization": f"Bearer {self._bot_token}"},
            follow_redirects=True,
        )
        if data is None:
            return None
        return MediaAttachment(
            kind="image", media_type=item.media_type or "image/png", data=data, filename=item.filename
        )

    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        body: dict[str, Any] = {"channel": chat_id, "text": text}
        if self._reply_in_thread and reply_token:
            body["thread_ts"] = reply_token
        for attempt in range(3):
            try:
                resp = await self._http().post(
                    f"{self._api_base}/chat.postMessage",
                    headers={"Authorization": f"Bearer {self._bot_token}"},
                    json=body,
                )
            except Exception as error:  # noqa: BLE001
                if attempt < 2 and is_transient_transport_error(error):
                    await self._retire_http()
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise SlackError(f"Slack chat.postMessage request failed: {error}") from error
            if resp.status_code == 429 and attempt < 2:
                retry_hdr = getattr(resp, "headers", {}).get("retry-after") if hasattr(resp, "headers") else None
                delay = 1.0
                if isinstance(retry_hdr, str):
                    with contextlib.suppress(ValueError):
                        delay = max(0.2, min(10.0, float(retry_hdr)))
                await asyncio.sleep(delay)
                continue
            if resp.status_code >= 500 and attempt < 2:
                await asyncio.sleep(0.8 * (attempt + 1))
                continue
            try:
                data = resp.json()
            except ValueError as error:
                raise SlackError(f"Slack chat.postMessage returned non-JSON HTTP {resp.status_code}") from error
            if not isinstance(data, dict) or not data.get("ok"):
                err = data.get("error") if isinstance(data, dict) else f"HTTP {resp.status_code}"
                raise SlackError(f"Slack chat.postMessage failed: {err}")
            return

    async def aclose(self) -> None:
        self._closed = True
        await self._drop_socket()
        await self._reset_http(force=True)


__all__ = [
    "SlackAdapter",
    "SlackBotInfo",
    "SlackError",
    "slack_manifest_url",
    "slack_manifest_yaml",
    "verify_slack_tokens",
]
