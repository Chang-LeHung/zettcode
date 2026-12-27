"""WeChat channel adapter and non-blocking QR login helper over ``agim``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..adapter import PLATFORM_WEIXIN, ChannelAdapter, Delivery, IncomingMessage, MediaAttachment


@dataclass(frozen=True, slots=True)
class WeChatQrPollResult:
    """One poll outcome during an interactive WeChat QR login."""

    status: str  # "waiting" | "scanned" | "verify_required" | "connected" | "expired" | "failed"
    message: str = ""
    credentials: dict[str, Any] | None = None
    handshake: dict[str, Any] | None = None


class WeChatQrSession:
    """Interactive, non-blocking WeChat QR login session usable from both CLI and TUI."""

    def __init__(self, client: Any | None = None) -> None:
        self._client = client
        self._handshake: Any = None
        self.qr_content: str = ""
        self.qr_url: str = ""

    def _ensure_client(self) -> Any:
        if self._client is None:
            from agim.wechat.client import WeChatClient  # type: ignore[import-untyped]

            self._client = WeChatClient()
        return self._client

    async def start(self) -> tuple[str, str]:
        """Request a fresh QR handshake and return ``(qr_content, qr_url)``."""
        client = self._ensure_client()
        handshake = await client.login()
        self._handshake = handshake
        self.qr_content = str(getattr(handshake, "qr_content", "") or "")
        self.qr_url = str(getattr(handshake, "qr_url", "") or "")
        return self.qr_content, self.qr_url

    async def poll(self, *, verify_code: str | None = None) -> WeChatQrPollResult:
        """Poll the current handshake once and return its normalized state."""
        if self._handshake is None:
            return WeChatQrPollResult(status="failed", message="QR login has not started")
        from agim.models import LoginStatus  # type: ignore[import-untyped]

        client = self._ensure_client()
        state = await client.is_login(self._handshake, verify_code=verify_code)
        status = state.status
        msg = str(getattr(state, "message", "") or "")
        if status == LoginStatus.CONNECTED:
            creds = state.credentials.model_dump(mode="json") if state.credentials is not None else {}
            hs = self._handshake.model_dump(mode="json") if hasattr(self._handshake, "model_dump") else {}
            return WeChatQrPollResult(status="connected", message=msg, credentials=creds, handshake=hs)
        if status == LoginStatus.SCANNED:
            return WeChatQrPollResult(status="scanned", message=msg or "Scanned — confirm login on your phone")
        if status == LoginStatus.VERIFY_REQUIRED:
            return WeChatQrPollResult(status="verify_required", message=msg or "Verification code required")
        if status == LoginStatus.EXPIRED:
            return WeChatQrPollResult(status="expired", message=msg or "QR code expired; press r to refresh")
        if status == LoginStatus.FAILED:
            return WeChatQrPollResult(status="failed", message=msg or "WeChat login failed")
        return WeChatQrPollResult(status="waiting", message=msg or "Waiting for scan…")

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()


def extract_wechat_token(credentials: dict[str, Any]) -> str:
    """Extract the ``bot_token`` from nested or flat WeChat credentials."""
    secrets = credentials.get("secrets")
    value = secrets.get("bot_token") if isinstance(secrets, dict) else None
    if not isinstance(value, str) or not value:
        value = credentials.get("bot_token")
    return value if isinstance(value, str) else ""


def _enum_text(value: object, default: str) -> str:
    if value is None:
        return default
    raw = getattr(value, "value", value)
    text = str(raw).strip()
    return text or default


def _format_rejected(item: object) -> str:
    if isinstance(item, str):
        return item
    kind = _enum_text(getattr(item, "kind", None), "attachment")
    reason = _enum_text(getattr(item, "reason", None), "rejected").replace("_", " ")
    return f"{kind}: {reason}"


class WeChatAdapter(ChannelAdapter):
    """Channel adapter wrapping ``agim.wechat.client.WeChatClient``."""

    platform = PLATFORM_WEIXIN
    max_chunk = 3000
    uses_long_poll = True

    def __init__(self, *, token: str, client: Any | None = None) -> None:
        if not token.strip() and client is None:
            raise ValueError("WeChat bot_token is required")
        self._token = token.strip()
        self._client = client

    def _ensure_client(self) -> Any:
        if self._client is None:
            from agim.wechat.client import WeChatClient

            self._client = WeChatClient(token=self._token)
        return self._client

    async def receive(self, cursor: str | None) -> Delivery:
        client = self._ensure_client()
        result = await client.receive(cursor or None)
        raw = result.message
        media_items: list[MediaAttachment] = []
        for item in getattr(raw, "media", ()) or ():
            kind = _enum_text(getattr(item, "kind", None), "file")
            fname = str(getattr(item, "name", "") or getattr(item, "filename", "") or "")
            media_items.append(
                MediaAttachment(
                    kind=kind,
                    media_type=str(getattr(item, "media_type", "") or ""),
                    data=bytes(getattr(item, "data", b"")),
                    filename=fname,
                )
            )
        rejected = tuple(_format_rejected(x) for x in (getattr(raw, "rejected_media", ()) or ()))
        msg = IncomingMessage(
            event_id=str(getattr(raw, "event_id", "")),
            chat_id=str(getattr(raw, "chat_id", "")),
            user_id=str(getattr(raw, "user_id", "")),
            user_name=str(getattr(raw, "user_name", "") or ""),
            text=str(getattr(raw, "text", "") or ""),
            media=tuple(media_items),
            rejected_media=rejected,
            reply_token=getattr(raw, "reply_token", None),
            is_group=bool(getattr(raw, "is_group", False)),
            mentioned=bool(getattr(raw, "mentioned", False)),
        )
        return Delivery(message=msg, cursor=str(getattr(result, "cursor", "") or ""))

    async def send(self, chat_id: str, text: str, *, reply_token: str | None = None) -> None:
        client = self._ensure_client()
        await client.send(chat_id, text, context_token=reply_token)

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()


__all__ = [
    "WeChatAdapter",
    "WeChatQrPollResult",
    "WeChatQrSession",
    "extract_wechat_token",
]
