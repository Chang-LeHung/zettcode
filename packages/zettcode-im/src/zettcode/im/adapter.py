"""Abstract channel contract and safe media helpers shared by every IM platform adapter."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse

PLATFORM_WEIXIN = "weixin"
PLATFORM_WECOM = "wecom"
PLATFORM_FEISHU = "feishu"
PLATFORM_DINGTALK = "dingtalk"
PLATFORM_TELEGRAM = "telegram"
PLATFORM_SLACK = "slack"
PLATFORM_DISCORD = "discord"

PLATFORMS: tuple[str, ...] = (
    PLATFORM_WEIXIN,
    PLATFORM_WECOM,
    PLATFORM_FEISHU,
    PLATFORM_DINGTALK,
    PLATFORM_TELEGRAM,
    PLATFORM_SLACK,
    PLATFORM_DISCORD,
)


@dataclass(frozen=True, slots=True)
class PlatformMeta:
    """Display and protocol metadata for one supported IM platform."""

    id: str
    title: str
    short_label: str
    max_chunk: int
    summary: str


PLATFORM_META: dict[str, PlatformMeta] = {
    PLATFORM_WEIXIN: PlatformMeta(
        id=PLATFORM_WEIXIN,
        title="WeChat",
        short_label="WX",
        max_chunk=3000,
        summary="Scan QR code with personal WeChat (iLink)",
    ),
    PLATFORM_WECOM: PlatformMeta(
        id=PLATFORM_WECOM,
        title="WeCom",
        short_label="WC",
        max_chunk=16000,
        summary="WeCom AI Bot WebSocket long connection (Bot ID & Secret)",
    ),
    PLATFORM_FEISHU: PlatformMeta(
        id=PLATFORM_FEISHU,
        title="Feishu / Lark",
        short_label="FS",
        max_chunk=3500,
        summary="Feishu / Lark WebSocket long connection (App ID & Secret)",
    ),
    PLATFORM_DINGTALK: PlatformMeta(
        id=PLATFORM_DINGTALK,
        title="DingTalk",
        short_label="DT",
        max_chunk=3800,
        summary="DingTalk Stream Mode WebSocket long connection (Client ID & Secret)",
    ),
    PLATFORM_TELEGRAM: PlatformMeta(
        id=PLATFORM_TELEGRAM,
        title="Telegram",
        short_label="TG",
        max_chunk=3800,
        summary="BotFather token via long polling (no public URL)",
    ),
    PLATFORM_SLACK: PlatformMeta(
        id=PLATFORM_SLACK,
        title="Slack",
        short_label="Slack",
        max_chunk=3800,
        summary="Socket Mode WebSocket (xapp- & xoxb- tokens)",
    ),
    PLATFORM_DISCORD: PlatformMeta(
        id=PLATFORM_DISCORD,
        title="Discord",
        short_label="Discord",
        max_chunk=1900,
        summary="Gateway v10 WebSocket (Bot token + Message Content Intent)",
    ),
}


@dataclass(frozen=True, slots=True)
class MediaAttachment:
    """One inbound attachment normalized across IM platforms."""

    kind: str
    media_type: str
    data: bytes
    filename: str = ""


@dataclass(frozen=True, slots=True)
class PendingMedia:
    """Deferred inbound media reference fetched only after sender authorization."""

    kind: str
    ref: str
    media_type: str = ""
    filename: str = ""
    size_hint: int | None = None


@dataclass(frozen=True, slots=True)
class IncomingMessage:
    """One normalized inbound chat message handed to the hub."""

    event_id: str
    chat_id: str
    user_id: str
    text: str
    user_name: str = ""
    media: tuple[MediaAttachment, ...] = ()
    pending_media: tuple[PendingMedia, ...] = ()
    rejected_media: tuple[str, ...] = ()
    reply_token: str | None = None
    is_group: bool = False
    mentioned: bool = False


@dataclass(frozen=True, slots=True)
class Delivery:
    """One received message together with the cursor to persist once answered."""

    message: IncomingMessage
    cursor: str = ""


class ChannelAdapter(ABC):
    """Outbound-only transport adapter for one external IM platform."""

    platform: str
    max_chunk: int = 3000
    #: ``True`` for long-polling adapters (WeChat, Telegram) that should recycle a hung poll after ``POLL_TIMEOUT``;
    #: ``False`` for persistent WebSocket adapters (Slack, Discord) that manage their own heartbeats.
    uses_long_poll: bool = True

    async def connect(self) -> None:
        """Establish and authenticate the underlying transport before marking the binding connected.

        Default implementation is a no-op for adapters that connect lazily inside :meth:`receive`.
        """
        return None

    async def reset(self) -> bool:
        """Tear down dead sockets and owned HTTP pools so the next attempt reconnects cleanly.

        Returns ``True`` if this adapter instance can be reused on the next :meth:`connect` /
        :meth:`receive` cycle (e.g. preserving Discord resume state or cached chat metadata), or
        ``False`` if the caller should discard this instance and build a fresh one.
        """
        await self.aclose()
        return False

    @abstractmethod
    async def receive(self, cursor: str | None) -> Delivery:
        """Wait for and return the next normalized inbound message."""

    @abstractmethod
    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        """Deliver one text piece back to ``chat_id``."""

    async def fetch_media(self, item: PendingMedia) -> MediaAttachment | None:
        """Download one deferred media attachment after sender authorization."""
        del item
        return None

    async def send_typing(self, chat_id: str, *, reply_token: str | None = None) -> None:
        """Send a lightweight typing/working indicator when supported by the platform."""
        del chat_id, reply_token

    @abstractmethod
    async def aclose(self) -> None:
        """Release HTTP/WebSocket resources cleanly."""


def _host_allowed(hostname: str, allowed_hosts: Iterable[str]) -> bool:
    host = hostname.strip().lower().rstrip(".")
    for pattern in allowed_hosts:
        rule = pattern.strip().lower().rstrip(".")
        if not rule:
            continue
        if rule.startswith("."):
            if host == rule[1:] or host.endswith(rule):
                return True
        elif host == rule:
            return True
    return False


async def stream_download_limited(
    http: Any,
    url: str,
    *,
    max_bytes: int,
    allowed_hosts: Iterable[str],
    headers: dict[str, str] | None = None,
    follow_redirects: bool = False,
    max_redirects: int = 3,
) -> bytes | None:
    """Download ``url`` over HTTPS from ``allowed_hosts`` with a strict streaming byte cap.

    Prevents SSRF (by validating scheme and host on every hop), prevents leaking auth headers across untrusted
    redirects, and avoids OOM by aborting the stream as soon as ``max_bytes`` is exceeded.
    """
    allowed = tuple(allowed_hosts)
    current_url = url
    initial_host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    for _ in range(max_redirects + 1):
        parsed = urlparse(current_url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if parsed.scheme != "https" or not host or not _host_allowed(host, allowed):
            return None
        req_headers = dict(headers) if headers else {}
        if host != initial_host:
            req_headers = {k: v for k, v in req_headers.items() if k.lower() != "authorization"}
        stream_fn = getattr(http, "stream", None)
        if callable(stream_fn):
            try:
                cm = stream_fn("GET", current_url, headers=req_headers, follow_redirects=False)
            except TypeError:
                cm = stream_fn("GET", current_url, headers=req_headers)
            async with cm as resp:
                if follow_redirects and resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location", "") if hasattr(resp, "headers") else ""
                    if not location:
                        return None
                    current_url = urljoin(current_url, location)
                    continue
                if resp.status_code != 200:
                    return None
                content_len = resp.headers.get("content-length") if hasattr(resp, "headers") else None
                if isinstance(content_len, str) and content_len.isdigit() and int(content_len) > max_bytes:
                    return None
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return None
                return bytes(buf)
        # Fallback for lightweight test fake clients that expose `.get()` only.
        resp = await http.get(current_url, headers=req_headers)
        if resp.status_code != 200:
            return None
        data = bytes(resp.content)
        if len(data) > max_bytes:
            return None
        return data
    return None


def split_text(text: str, limit: int) -> list[str]:
    """Split ``text`` into pieces of at most ``limit`` characters, preferring line breaks."""
    if limit <= 0:
        return [text]
    pieces: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit + 1)
        if cut <= 0:
            cut = limit
        pieces.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    pieces.append(rest)
    return [piece for piece in pieces if piece]


__all__ = [
    "ChannelAdapter",
    "Delivery",
    "IncomingMessage",
    "MediaAttachment",
    "PLATFORMS",
    "PLATFORM_DINGTALK",
    "PLATFORM_DISCORD",
    "PLATFORM_FEISHU",
    "PLATFORM_META",
    "PLATFORM_SLACK",
    "PLATFORM_TELEGRAM",
    "PLATFORM_WECOM",
    "PLATFORM_WEIXIN",
    "PendingMedia",
    "PlatformMeta",
    "split_text",
    "stream_download_limited",
]
