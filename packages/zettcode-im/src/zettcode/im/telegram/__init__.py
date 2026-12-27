"""Telegram Bot API long-polling adapter."""

from __future__ import annotations

from .adapter import TelegramAdapter, TelegramBotInfo, TelegramError, verify_telegram_token

__all__ = ["TelegramAdapter", "TelegramBotInfo", "TelegramError", "verify_telegram_token"]
