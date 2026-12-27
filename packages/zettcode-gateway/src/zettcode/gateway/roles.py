"""Gateway-owned private chats, independent of the daemon registry and legacy agent roster.

Native roles — including external-harness daemons running through ``zettcode-harness`` and ``zettcode.sdk.daemons`` —
remain plain session IDs; their daemon records own their settings. External roles (:class:`ExternalRole`) belong to
gateway-owned in-process vendor bots (:class:`~.agents.BotProvider`, such as ``zettcode-code-agents``'s text-only
Gemini provider) that run over ``ExternalSession`` without a local daemon, so they carry their own launch spec and
:data:`VENDOR_PERMISSIONS`. An unreadable or invalid registry grants no private-chat ownership.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast, get_args

from .agents import BOT_ID, BotSpec
from .jsonfile import write_json

ROLE_FILE = "roles.json"
Provider = Literal["codex", "claude", "gemini"]
PROVIDERS = get_args(Provider)

#: Permission modes accepted by gateway-owned vendor bots (distinct from native daemon shell levels and
#: ``zettcode-harness`` adapter daemon permissions).
VENDOR_PERMISSIONS: tuple[str, ...] = ("read", "workspace", "full")

#: Vendor bot providers that are text-only and operate without local workspace access.
TEXT_ONLY_PROVIDERS: frozenset[str] = frozenset({"gemini"})


def provider_uses_workspace(provider: str) -> bool:
    """Return whether a gateway-owned vendor bot provider operates on a local workspace directory."""
    return provider not in TEXT_ONLY_PROVIDERS


def default_vendor_permission(provider: str) -> str:
    """Return the default vendor permission level for a gateway-owned vendor bot provider."""
    return "workspace" if provider_uses_workspace(provider) else "read"


@dataclass(frozen=True, slots=True)
class ExternalRole:
    session_id: str
    provider: Provider
    name: str
    spec: BotSpec
    running: bool = False

    @classmethod
    def from_record(cls, record: object) -> ExternalRole:
        if not isinstance(record, dict):
            raise ValueError("expected an external bot record")
        session_id, provider, name = (record.get(key) for key in ("id", "provider", "name"))
        workspace, permission = (record.get(key) for key in ("workspace", "permission"))
        model, prompt = record.get("model"), record.get("system_prompt")
        running = record.get("running", False)
        if (
            not isinstance(running, bool)
            or not isinstance(session_id, str)
            or not BOT_ID.fullmatch(session_id)
            or provider not in PROVIDERS
            or not isinstance(name, str)
            or not name.strip()
            or "\x00" in name
            or not isinstance(workspace, str)
            or "\x00" in workspace
            or not Path(workspace).is_absolute()
            or permission not in VENDOR_PERMISSIONS
            or any(text is not None and (not isinstance(text, str) or not text.strip()) for text in (model, prompt))
        ):
            raise ValueError("invalid external bot record")
        return cls(
            session_id, cast(Provider, provider), name, BotSpec(Path(workspace), permission, model, prompt), running
        )

    def to_record(self) -> dict[str, str | bool | None]:
        return {
            "id": self.session_id,
            "provider": self.provider,
            "name": self.name,
            "workspace": str(self.spec.workspace),
            "permission": self.spec.permission,
            "model": self.spec.model,
            "system_prompt": self.spec.system_prompt,
            "running": self.running,
        }


class Roles:
    """Remember ownership independently of whether a daemon is running.

    One gateway process owns the directory. These synchronous updates run on its event loop and do not interleave.
    Stop the gateway before editing the registry: changes made under a running gateway are not merged or overwritten.
    The disk check detects prior edits; it is not a cross-process lock.
    """

    def __init__(self, directory: Path) -> None:
        self._path = directory / ROLE_FILE
        self._saved: bytes | None = None
        self._readable = True
        self._entries: dict[str, ExternalRole | None] = {}
        try:
            self._saved = self._read()
            data = json.loads(self._saved) if self._saved and self._saved.strip() else []
            if not isinstance(data, list):
                raise ValueError("expected a list of roles")
            for item in data:
                role = None if isinstance(item, str) else ExternalRole.from_record(item)
                session_id = item if role is None else role.session_id
                if not session_id or session_id in self._entries:
                    raise ValueError("empty or duplicate role ID")
                self._entries[session_id] = role
        except (OSError, ValueError):
            self._entries.clear()
            self._readable = False

    def _read(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None

    def check_writable(self) -> None:
        """Reject known-invalid or changed state; writing can still fail or race with an edit."""
        if not self._readable:
            raise OSError(f"{ROLE_FILE} was unreadable or invalid when the gateway started")
        try:
            current = self._read()
        except OSError as error:
            # Only derive the reason from errno; raw exception text can include a host path.
            reason = f": {os.strerror(error.errno)}" if error.errno is not None else ""
            raise OSError(f"{ROLE_FILE} could not be read{reason}") from error
        if current != self._saved:
            raise OSError(f"{ROLE_FILE} changed while the gateway was running")

    def _write(self, entries: dict[str, ExternalRole | None]) -> None:
        self.check_writable()
        ordered = [role.to_record() if role else session_id for session_id, role in sorted(entries.items())]
        write_json(self._path, ordered, private=True)
        self._saved = json.dumps(ordered).encode()

    def __contains__(self, session_id: object) -> bool:
        return isinstance(session_id, str) and session_id in self._entries

    def is_native(self, session_id: str) -> bool:
        return session_id in self._entries and self._entries[session_id] is None

    def external(self, session_id: str) -> ExternalRole | None:
        return self._entries.get(session_id)

    def external_roles(self) -> tuple[ExternalRole, ...]:
        return tuple(role for _, role in sorted(self._entries.items()) if role is not None)

    def add(self, session_id: str) -> None:
        self._add(session_id, None)

    def add_external(self, role: ExternalRole) -> None:
        """Persist a spec before starting its runtime.

        Raises ValueError for an invalid record, or OSError for a duplicate or failed write.
        Neither failure installs the spec in memory.
        """
        role = ExternalRole.from_record(role.to_record())
        self._add(role.session_id, role)

    def _add(self, session_id: str, role: ExternalRole | None) -> None:
        if not session_id or session_id in self._entries:
            raise OSError("bot ID is empty or already registered")
        entries = self._entries | {session_id: role}
        self._write(entries)
        self._entries = entries

    def discard(self, session_id: str) -> None:
        if self.external(session_id) is not None:
            raise OSError("external bots must be removed with remove_external")
        # A deleted native bot stops being a private role immediately, even if persistence fails.
        self._entries.pop(session_id, None)
        self._write(self._entries)

    def set_external_running(self, session_id: str, running: bool) -> ExternalRole:
        """Commit the desired state before exposing it to the next gateway run."""
        role = self.external(session_id)
        if role is None:
            raise OSError("no such external bot")
        if role.running == running:
            return role
        updated = replace(role, running=running)
        entries = self._entries | {role.session_id: updated}
        self._write(entries)
        self._entries = entries
        return updated

    def remove_external(self, session_id: str) -> None:
        """Durably remove a spec before teardown so a failed write cannot silently undo deletion on restart."""
        if self.external(session_id) is None:
            raise ValueError("no such external bot")
        entries = dict(self._entries)
        del entries[session_id]
        self._write(entries)
        self._entries = entries
