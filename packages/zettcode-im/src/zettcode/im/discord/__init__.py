"""Discord Gateway v10 WebSocket adapter."""

from __future__ import annotations

from .adapter import (
    DISCORD_INTENTS,
    DiscordAdapter,
    DiscordBotInfo,
    DiscordError,
    discord_invite_url,
    verify_discord_token,
)

__all__ = [
    "DISCORD_INTENTS",
    "DiscordAdapter",
    "DiscordBotInfo",
    "DiscordError",
    "discord_invite_url",
    "verify_discord_token",
]
