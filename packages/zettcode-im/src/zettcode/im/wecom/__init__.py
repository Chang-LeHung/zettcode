"""WeCom (企业微信) AI Bot WebSocket long-connection adapter."""

from .adapter import (
    WECOM_WS_URL,
    WeComAdapter,
    WeComBotInfo,
    WeComError,
    decrypt_wecom_media,
    verify_wecom_credentials,
)

__all__ = [
    "WECOM_WS_URL",
    "WeComAdapter",
    "WeComBotInfo",
    "WeComError",
    "decrypt_wecom_media",
    "verify_wecom_credentials",
]
