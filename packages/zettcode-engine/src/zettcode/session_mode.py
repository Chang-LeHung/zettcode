"""Session operating modes and Bot role templates.

A leaf module with standard-library imports only, so the engine, plugin API, SDK, server, terminal and plugins can
name session modes and inspect ``AgentRunContext.metadata`` without pulling in the runtime or the UI.

Every session runs in a named ``mode`` — ``"general"`` by default, or ``"bot"`` for a Bot session — carried in
``AgentRunContext.metadata["mode"]`` on every turn and persisted on :class:`~zettcode.engine.storage.metadata.SessionMetadata`.
Plugins inspect :func:`session_mode` inside ``on_tool`` and ``on_state`` to dynamically add mode-specific tools and
role instructions while keeping normal coding tools intact.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: The default operating mode of every regular coding session.
MODE_GENERAL = "general"

#: The operating mode of a Bot orchestrator session.
MODE_BOT = "bot"

#: Keys written into ``AgentRunContext.metadata`` on every agent request.
SESSION_MODE_KEY = "mode"
BOT_ID_KEY = "bot_id"
BOT_ROLE_KEY = "bot_role"

_MODE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_ROLE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_BOT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VALID_WORKER_PERMISSIONS = frozenset({"deny", "ask", "safe", "full"})

__all__ = [
    "BOT_ID_KEY",
    "BOT_ROLE_KEY",
    "BotRole",
    "MODE_BOT",
    "MODE_GENERAL",
    "SESSION_MODE_KEY",
    "is_bot_mode",
    "normalize_bot_id",
    "normalize_session_mode",
    "session_bot_id",
    "session_bot_role",
    "session_mode",
]


def normalize_session_mode(value: str | None) -> str:
    """Validate and normalize a session mode name, defaulting ``None`` or blank to ``"general"``.

    Raises:
        ValueError: When ``value`` is not a valid lowercase mode identifier.
    """
    if value is None:
        return MODE_GENERAL
    if not isinstance(value, str):
        raise ValueError(f"Session mode must be a string, not {type(value).__name__}")
    cleaned = value.strip().lower()
    if not cleaned:
        return MODE_GENERAL
    if not _MODE_PATTERN.fullmatch(cleaned):
        raise ValueError(
            f"Invalid session mode {value!r}: expected lowercase letters, digits, '-' or '_' starting with a letter"
        )
    return cleaned


def normalize_bot_id(value: str | None) -> str | None:
    """Validate and normalize an optional Bot identifier, returning ``None`` when absent or blank.

    Raises:
        ValueError: When ``value`` is non-empty and contains invalid characters.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Bot ID must be a string, not {type(value).__name__}")
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _BOT_ID_PATTERN.fullmatch(cleaned):
        raise ValueError(f"Invalid bot id {value!r}: expected 1-128 characters of letters, digits, '.', '-' or '_'")
    return cleaned


def _metadata_of(context: Any) -> Mapping[str, Any] | None:
    """Extract the metadata mapping from an ``AgentRunContext`` or a plain mapping."""
    if isinstance(context, Mapping):
        return context
    meta = getattr(context, "metadata", None)
    return meta if isinstance(meta, Mapping) else None


def session_mode(context: Any) -> str:
    """Return the active session mode from ``AgentRunContext.metadata``, defaulting to ``"general"``."""
    meta = _metadata_of(context)
    if meta is None:
        return MODE_GENERAL
    raw = meta.get(SESSION_MODE_KEY)
    if not isinstance(raw, str):
        return MODE_GENERAL
    cleaned = raw.strip().lower()
    if not cleaned or not _MODE_PATTERN.fullmatch(cleaned):
        return MODE_GENERAL
    return cleaned


def session_bot_id(context: Any) -> str | None:
    """Return the Bot ID from ``AgentRunContext.metadata``, or ``None`` when unset."""
    meta = _metadata_of(context)
    if meta is None:
        return None
    raw = meta.get(BOT_ID_KEY)
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned if cleaned and _BOT_ID_PATTERN.fullmatch(cleaned) else None


def session_bot_role(context: Any) -> str | None:
    """Return the Bot role name from ``AgentRunContext.metadata``, or ``None`` when unset."""
    meta = _metadata_of(context)
    if meta is None:
        return None
    raw = meta.get(BOT_ROLE_KEY)
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    return cleaned if cleaned and _ROLE_NAME_PATTERN.fullmatch(cleaned) else None


def is_bot_mode(context: Any) -> bool:
    """Return whether ``context`` is running in ``"bot"`` mode."""
    return session_mode(context) == MODE_BOT


@dataclass(frozen=True, slots=True)
class BotRole:
    """A reusable Bot role template contributed by a plugin or built-in preset.

    Attributes:
        name: Unique lowercase slug (e.g. ``"orchestrator"``, ``"reviewer"``).
        title: Human-readable display title.
        description: One-line summary shown in Bot creation and management UIs.
        system_prompt: Role instructions injected when a Bot using this role runs.
        default_worker_permission: Default shell permission level for worktree daemons (``"full"`` by default).
        default_max_concurrency: Default maximum concurrent running worktree tasks for a Bot using this role.
    """

    name: str
    title: str
    description: str
    system_prompt: str
    default_worker_permission: str = "full"
    default_max_concurrency: int = 3

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _ROLE_NAME_PATTERN.fullmatch(self.name):
            raise ValueError(
                f"Invalid BotRole name {self.name!r}: expected lowercase letters, digits, '-' or '_' starting with a letter"
            )
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("BotRole.title must be a non-empty string")
        if not isinstance(self.description, str):
            raise ValueError("BotRole.description must be a string")
        if not isinstance(self.system_prompt, str):
            raise ValueError("BotRole.system_prompt must be a string")
        if (
            not isinstance(self.default_worker_permission, str)
            or self.default_worker_permission not in _VALID_WORKER_PERMISSIONS
        ):
            raise ValueError(
                f"BotRole.default_worker_permission must be one of {sorted(_VALID_WORKER_PERMISSIONS)}, "
                f"got {self.default_worker_permission!r}"
            )
        if (
            isinstance(self.default_max_concurrency, bool)
            or not isinstance(self.default_max_concurrency, int)
            or self.default_max_concurrency < 1
        ):
            raise ValueError("BotRole.default_max_concurrency must be a positive integer")
