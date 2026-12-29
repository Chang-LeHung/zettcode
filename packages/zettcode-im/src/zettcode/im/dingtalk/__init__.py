"""DingTalk (钉钉) Stream Mode WebSocket long-connection adapter."""

from __future__ import annotations

from .adapter import (
    DINGTALK_API_BASE,
    DingTalkAdapter,
    DingTalkBotInfo,
    DingTalkError,
    verify_dingtalk_credentials,
)

__all__ = [
    "DINGTALK_API_BASE",
    "DingTalkAdapter",
    "DingTalkBotInfo",
    "DingTalkError",
    "verify_dingtalk_credentials",
]
