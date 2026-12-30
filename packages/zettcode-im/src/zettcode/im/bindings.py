"""Durable store for Bot-to-IM channel bindings, pairing codes, runtime status, and per-binding logs."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import stat
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from zettcode._compat import tomllib
from zettcode.filelock import SingletonLock
from zettcode.paths import check_config_path

from .adapter import PLATFORMS

DEFAULT_IM_DIR = Path.home() / ".zettcode" / "im"
_UNSET: Any = object()


def default_im_send_back(config_file: Path | None = None) -> bool:
    """Read the global ``[im] send_back`` default from ``config.toml`` (defaults to ``False``)."""
    try:
        source = check_config_path(config_file)
    except ValueError:
        return False
    if not source.is_file():
        return False
    try:
        data = tomllib.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    table = data.get("im")
    if isinstance(table, dict) and isinstance(table.get("send_back"), bool):
        return bool(table["send_back"])
    return False


def resolve_send_back(binding: ChannelBinding, *, default: bool = False) -> bool:
    """Return the effective ``send_back`` setting for ``binding`` (per-binding override or global default)."""
    return default if binding.send_back is None else binding.send_back


POLICY_PAIRING = "pairing"
POLICY_ALLOWLIST = "allowlist"
POLICY_OPEN = "open"
DM_POLICIES: tuple[str, ...] = (POLICY_PAIRING, POLICY_ALLOWLIST, POLICY_OPEN)

TARGET_BOT = "bot"
TARGET_SESSION = "session"
TARGET_KINDS: tuple[str, ...] = (TARGET_BOT, TARGET_SESSION)

PAIRING_TTL_SECONDS = 600.0
PAIRING_CODE_LENGTH = 6
_PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_MAX_PENDING_PAIRS = 20
_SEEN_LIMIT = 200
_CHATS_LIMIT = 100
_MAX_LOG_BYTES = 256 * 1024
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_SCHEMA_VERSION = 1


def make_session_owner_id(session_id: str) -> str:
    """Return the canonical binding owner id for an ordinary (non-Bot) session.

    Uses a ``:`` separator which ``normalize_bot_id`` rejects, so a general-session owner id
    can never collide with any valid Bot identifier.
    """
    return f"session:{session_id.strip().lower()}"


def make_binding_id(bot_id: str, platform: str) -> str:
    """Return the canonical binding id for ``(bot_id, platform)``."""
    return f"{bot_id.strip().lower()}:{platform.strip().lower()}"


def _safe_filename(binding_id: str) -> str:
    return _SAFE_ID_RE.sub("_", binding_id).strip("_") or "binding"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _backup_corrupt_file(path: Path) -> None:
    """Preserve an unreadable or malformed JSON file beside itself before overwriting it."""
    if not path.exists():
        return
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            return
    except (OSError, ValueError):
        pass
    stamp = int(time.time())
    backup = path.with_name(f"{path.name}.corrupt.{stamp}")
    if not backup.exists():
        with contextlib.suppress(OSError):
            os.replace(path, backup)


def _text(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _number(value: object, default: float = 0.0) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


@dataclass(frozen=True, slots=True)
class AllowedSender:
    """One authorized external sender for a channel binding."""

    user_id: str
    user_name: str = ""
    added_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"user_id": self.user_id, "user_name": self.user_name, "added_at": self.added_at}

    @classmethod
    def from_dict(cls, raw: object) -> AllowedSender | None:
        if isinstance(raw, str) and raw.strip():
            return cls(user_id=raw.strip())
        if not isinstance(raw, dict):
            return None
        uid = _text(raw.get("user_id")).strip()
        if not uid:
            return None
        return cls(user_id=uid, user_name=_text(raw.get("user_name")).strip(), added_at=_number(raw.get("added_at")))


@dataclass(frozen=True, slots=True)
class PendingPair:
    """One pending 6-character pairing request waiting for owner approval."""

    code: str
    user_id: str
    user_name: str
    chat_id: str
    created_at: float
    expires_at: float

    def is_expired(self, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        return current >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "chat_id": self.chat_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, raw: object) -> PendingPair | None:
        if not isinstance(raw, dict):
            return None
        code = _text(raw.get("code")).strip().upper()
        user_id = _text(raw.get("user_id")).strip()
        chat_id = _text(raw.get("chat_id")).strip()
        if not code or not user_id:
            return None
        return cls(
            code=code,
            user_id=user_id,
            user_name=_text(raw.get("user_name")).strip(),
            chat_id=chat_id,
            created_at=_number(raw.get("created_at")),
            expires_at=_number(raw.get("expires_at")),
        )


@dataclass(frozen=True, slots=True)
class ChannelBinding:
    """One durable link between an external IM platform bot and a ZettCode Bot."""

    binding_id: str
    bot_id: str
    platform: str
    target_kind: str = TARGET_BOT
    session_id: str = ""
    target_name: str = ""
    enabled: bool = True
    account_name: str = ""
    credentials: dict[str, Any] = field(default_factory=dict)
    dm_policy: str = POLICY_PAIRING
    group_mention_only: bool = True
    reply_in_thread: bool = True
    send_back: bool | None = None
    allow: tuple[AllowedSender, ...] = ()
    pending_pairs: tuple[PendingPair, ...] = ()
    cursor: str = ""
    chats: dict[str, str] = field(default_factory=dict)
    chat_senders: dict[str, str] = field(default_factory=dict)
    chat_kinds: dict[str, bool] = field(default_factory=dict)
    last_chat_id: str = ""
    last_inbound_at: float = 0.0
    seen: tuple[str, ...] = ()
    created_at: float = 0.0
    updated_at: float = 0.0

    def permits(self, user_id: str) -> bool:
        if self.dm_policy == POLICY_OPEN:
            return True
        return any(entry.user_id == user_id for entry in self.allow)

    def active_pending_pairs(self, now: float | None = None) -> tuple[PendingPair, ...]:
        current = time.time() if now is None else now
        return tuple(pair for pair in self.pending_pairs if not pair.is_expired(current))

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding_id": self.binding_id,
            "bot_id": self.bot_id,
            "platform": self.platform,
            "target_kind": self.target_kind,
            "session_id": self.session_id,
            "target_name": self.target_name,
            "enabled": self.enabled,
            "account_name": self.account_name,
            "credentials": dict(self.credentials),
            "dm_policy": self.dm_policy,
            "group_mention_only": self.group_mention_only,
            "reply_in_thread": self.reply_in_thread,
            "send_back": self.send_back,
            "allow": [item.to_dict() for item in self.allow],
            "pending_pairs": [item.to_dict() for item in self.pending_pairs],
            "cursor": self.cursor,
            "chats": dict(self.chats),
            "chat_senders": dict(self.chat_senders),
            "chat_kinds": dict(self.chat_kinds),
            "last_chat_id": self.last_chat_id,
            "last_inbound_at": self.last_inbound_at,
            "seen": list(self.seen[-_SEEN_LIMIT:]),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: object) -> ChannelBinding | None:
        if not isinstance(raw, dict):
            return None
        bot_id = _text(raw.get("bot_id")).strip().lower()
        platform = _text(raw.get("platform")).strip().lower()
        target_kind = _text(raw.get("target_kind"), TARGET_BOT).strip().lower()
        if target_kind not in TARGET_KINDS:
            target_kind = TARGET_BOT
        session_id = _text(raw.get("session_id")).strip()
        target_name = _text(raw.get("target_name")).strip()
        if target_kind == TARGET_SESSION and session_id and not bot_id:
            bot_id = make_session_owner_id(session_id)
        if not bot_id or platform not in PLATFORMS:
            return None
        if target_kind == TARGET_SESSION and not session_id:
            return None
        binding_id = _text(raw.get("binding_id")).strip() or make_binding_id(bot_id, platform)
        dm_policy = _text(raw.get("dm_policy"), POLICY_PAIRING).strip().lower()
        if dm_policy not in DM_POLICIES:
            dm_policy = POLICY_PAIRING
        creds_raw = raw.get("credentials")
        credentials = dict(creds_raw) if isinstance(creds_raw, dict) else {}
        allow_items: list[AllowedSender] = []
        raw_allow = raw.get("allow")
        if isinstance(raw_allow, list):
            for entry in raw_allow:
                parsed = AllowedSender.from_dict(entry)
                if parsed is not None:
                    allow_items.append(parsed)
        pending_items: list[PendingPair] = []
        raw_pending = raw.get("pending_pairs")
        if isinstance(raw_pending, list):
            for entry in raw_pending:
                parsed_pair = PendingPair.from_dict(entry)
                if parsed_pair is not None:
                    pending_items.append(parsed_pair)
        chats_raw = raw.get("chats")
        chats = {str(k): v for k, v in chats_raw.items() if isinstance(v, str)} if isinstance(chats_raw, dict) else {}
        senders_raw = raw.get("chat_senders")
        chat_senders = (
            {str(k): v for k, v in senders_raw.items() if isinstance(v, str)} if isinstance(senders_raw, dict) else {}
        )
        kinds_raw = raw.get("chat_kinds")
        chat_kinds = (
            {str(k): v for k, v in kinds_raw.items() if isinstance(v, bool)} if isinstance(kinds_raw, dict) else {}
        )
        seen_raw = raw.get("seen")
        seen = (
            tuple(item for item in seen_raw if isinstance(item, str))[-_SEEN_LIMIT:]
            if isinstance(seen_raw, list)
            else ()
        )
        return cls(
            binding_id=binding_id,
            bot_id=bot_id,
            platform=platform,
            target_kind=target_kind,
            session_id=session_id,
            target_name=target_name,
            enabled=raw.get("enabled") is not False,
            account_name=_text(raw.get("account_name")).strip(),
            credentials=credentials,
            dm_policy=dm_policy,
            group_mention_only=raw.get("group_mention_only") is not False,
            reply_in_thread=raw.get("reply_in_thread") is not False,
            send_back=raw.get("send_back") if isinstance(raw.get("send_back"), bool) else None,
            allow=tuple(allow_items),
            pending_pairs=tuple(pending_items),
            cursor=_text(raw.get("cursor")),
            chats=chats,
            chat_senders=chat_senders,
            chat_kinds=chat_kinds,
            last_chat_id=_text(raw.get("last_chat_id")).strip(),
            last_inbound_at=_number(raw.get("last_inbound_at")),
            seen=seen,
            created_at=_number(raw.get("created_at")),
            updated_at=_number(raw.get("updated_at")),
        )


@dataclass(frozen=True, slots=True)
class BindingRuntimeStatus:
    """Live runtime status written by ``im-hub`` for one channel binding."""

    binding_id: str
    state: str  # "connected" | "connecting" | "stopped" | "error"
    error: str = ""
    account_name: str = ""
    updated_at: float = 0.0
    last_message_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding_id": self.binding_id,
            "state": self.state,
            "error": self.error,
            "account_name": self.account_name,
            "updated_at": self.updated_at,
            "last_message_at": self.last_message_at,
        }

    @classmethod
    def from_dict(cls, binding_id: str, raw: object) -> BindingRuntimeStatus | None:
        if not isinstance(raw, dict):
            return None
        state = _text(raw.get("state"), "stopped")
        if state not in ("connected", "connecting", "stopped", "error"):
            state = "stopped"
        return cls(
            binding_id=binding_id,
            state=state,
            error=_text(raw.get("error")),
            account_name=_text(raw.get("account_name")),
            updated_at=_number(raw.get("updated_at")),
            last_message_at=_number(raw.get("last_message_at")),
        )


@dataclass(frozen=True, slots=True)
class HubStatusSnapshot:
    """Point-in-time health snapshot of the independent ``im-hub`` daemon."""

    pid: int | None = None
    broker_connected: bool = False
    updated_at: float = 0.0
    bindings: dict[str, BindingRuntimeStatus] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "broker_connected": self.broker_connected,
            "updated_at": self.updated_at,
            "bindings": {bid: status.to_dict() for bid, status in self.bindings.items()},
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> HubStatusSnapshot:
        if not isinstance(raw, dict):
            return cls()
        pid_raw = raw.get("pid")
        pid = pid_raw if isinstance(pid_raw, int) and not isinstance(pid_raw, bool) else None
        bindings: dict[str, BindingRuntimeStatus] = {}
        raw_bindings = raw.get("bindings")
        if isinstance(raw_bindings, dict):
            for bid, entry in raw_bindings.items():
                if isinstance(bid, str):
                    parsed = BindingRuntimeStatus.from_dict(bid, entry)
                    if parsed is not None:
                        bindings[bid] = parsed
        return cls(
            pid=pid,
            broker_connected=raw.get("broker_connected") is True,
            updated_at=_number(raw.get("updated_at")),
            bindings=bindings,
        )


class BindingsStore:
    """Process-safe store for channel bindings, pairing requests, status snapshots, and logs."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or DEFAULT_IM_DIR).expanduser()

    @property
    def bindings_path(self) -> Path:
        return self.root / "bindings.json"

    @property
    def status_path(self) -> Path:
        return self.root / "status.json"

    @property
    def hub_dir(self) -> Path:
        return self.root / "hub"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def _lock_path(self) -> Path:
        return self.root / ".bindings.lock"

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = SingletonLock(self._lock_path)
        if not lock.acquire(wait=5.0):
            raise TimeoutError(f"timed out waiting for lock on {self.bindings_path}")
        try:
            yield
        finally:
            lock.release()

    def _load_unlocked(self) -> list[ChannelBinding]:
        raw = _read_json(self.bindings_path)
        if raw is None:
            return []
        entries = raw.get("bindings")
        if not isinstance(entries, list):
            return []
        result: list[ChannelBinding] = []
        for entry in entries:
            parsed = ChannelBinding.from_dict(entry)
            if parsed is not None:
                result.append(parsed)
        return result

    def _save_unlocked(self, items: list[ChannelBinding]) -> None:
        _backup_corrupt_file(self.bindings_path)
        payload = {
            "schema_version": _SCHEMA_VERSION,
            "bindings": [item.to_dict() for item in items],
        }
        _atomic_write_json(self.bindings_path, payload)

    def mtime_ns(self) -> int:
        """Return the bindings file's mtime in nanoseconds (0 when missing)."""
        try:
            return self.bindings_path.stat().st_mtime_ns
        except OSError:
            return 0

    def fingerprint(self) -> tuple[int, int, int]:
        """Return ``(mtime_ns, ino, size)`` so same-tick atomic replacements are never missed."""
        try:
            st = self.bindings_path.stat()
            return (st.st_mtime_ns, st.st_ino, st.st_size)
        except OSError:
            return (0, 0, 0)

    def status_mtime_ns(self) -> int:
        try:
            return self.status_path.stat().st_mtime_ns
        except OSError:
            return 0

    def status_fingerprint(self) -> tuple[int, int, int]:
        try:
            st = self.status_path.stat()
            return (st.st_mtime_ns, st.st_ino, st.st_size)
        except OSError:
            return (0, 0, 0)

    # -- queries --------------------------------------------------------------------------------------
    def list_all(self) -> list[ChannelBinding]:
        return self._load_unlocked()

    def list_for_bot(self, bot_id: str) -> list[ChannelBinding]:
        target = bot_id.strip().lower()
        return [item for item in self._load_unlocked() if item.bot_id == target]

    def get(self, binding_id: str) -> ChannelBinding | None:
        for item in self._load_unlocked():
            if item.binding_id == binding_id:
                return item
        return None

    def get_for_bot(self, bot_id: str, platform: str) -> ChannelBinding | None:
        return self.get(make_binding_id(bot_id, platform))

    def list_for_session(self, session_id: str) -> list[ChannelBinding]:
        sid = session_id.strip()
        owner_id = make_session_owner_id(sid)
        return [
            item
            for item in self._load_unlocked()
            if item.target_kind == TARGET_SESSION and (item.session_id == sid or item.bot_id == owner_id)
        ]

    def get_for_session(self, session_id: str, platform: str) -> ChannelBinding | None:
        item = self.get(make_binding_id(make_session_owner_id(session_id), platform))
        if item is not None and item.target_kind == TARGET_SESSION:
            return item
        return None

    # -- mutations ------------------------------------------------------------------------------------
    def upsert(
        self,
        binding: ChannelBinding,
        *,
        reset_runtime: bool = False,
        preserve_auth: bool = False,
    ) -> ChannelBinding:
        """Create or update a binding while preserving runtime state (and optionally auth rules) on concurrent edits."""
        now = time.time()
        with self._locked():
            items = self._load_unlocked()
            existing = next((item for item in items if item.binding_id == binding.binding_id), None)
            if existing is not None:
                is_session = (
                    binding.target_kind == TARGET_SESSION
                    or bool(binding.session_id)
                    or existing.target_kind == TARGET_SESSION
                )
                resolved_kind = TARGET_SESSION if is_session else TARGET_BOT
                if resolved_kind == TARGET_SESSION:
                    resolved_session_id = binding.session_id or existing.session_id
                    resolved_target_name = binding.target_name or existing.target_name
                else:
                    resolved_session_id = ""
                    resolved_target_name = ""
                updated = replace(
                    binding,
                    target_kind=resolved_kind,
                    session_id=resolved_session_id,
                    target_name=resolved_target_name,
                    dm_policy=existing.dm_policy if preserve_auth else binding.dm_policy,
                    send_back=existing.send_back if preserve_auth else binding.send_back,
                    allow=existing.allow if preserve_auth else binding.allow,
                    cursor="" if reset_runtime else (binding.cursor or existing.cursor),
                    chats={} if reset_runtime else (binding.chats or existing.chats),
                    chat_senders={} if reset_runtime else (binding.chat_senders or existing.chat_senders),
                    chat_kinds={} if reset_runtime else (binding.chat_kinds or existing.chat_kinds),
                    last_chat_id="" if reset_runtime else (binding.last_chat_id or existing.last_chat_id),
                    last_inbound_at=0.0 if reset_runtime else (binding.last_inbound_at or existing.last_inbound_at),
                    seen=() if reset_runtime else (binding.seen or existing.seen),
                    pending_pairs=(
                        ()
                        if reset_runtime
                        else (
                            existing.pending_pairs
                            if preserve_auth
                            else (binding.pending_pairs or existing.pending_pairs)
                        )
                    ),
                    created_at=existing.created_at or now,
                    updated_at=now,
                )
                items = [updated if item.binding_id == binding.binding_id else item for item in items]
            else:
                updated = replace(binding, created_at=binding.created_at or now, updated_at=now)
                items.append(updated)
            self._save_unlocked(items)
            return updated

    def update_runtime(
        self,
        binding_id: str,
        *,
        cursor: str | None = None,
        event_id: str | None = None,
        chat_id: str | None = None,
        sender_id: str | None = None,
        is_group: bool | None = None,
        reply_token: str | None = None,
        record_chat: bool = False,
        inbound_at: float | None = None,
        account_name: str | None = None,
    ) -> ChannelBinding | None:
        """Persist runtime delivery state without overwriting concurrent user settings."""
        with self._locked():
            items = self._load_unlocked()
            for idx, item in enumerate(items):
                if item.binding_id != binding_id:
                    continue
                seen = list(item.seen)
                if event_id and event_id not in seen:
                    seen.append(event_id)
                    del seen[:-_SEEN_LIMIT]
                chats = dict(item.chats)
                chat_senders = dict(item.chat_senders)
                chat_kinds = dict(item.chat_kinds)
                next_last_chat = item.last_chat_id
                next_last_inbound = item.last_inbound_at
                if chat_id and (record_chat or reply_token):
                    prior_token = chats.pop(chat_id, "")
                    chats[chat_id] = reply_token if reply_token else prior_token
                    if sender_id:
                        chat_senders.pop(chat_id, None)
                        chat_senders[chat_id] = sender_id
                    if is_group is not None:
                        chat_kinds.pop(chat_id, None)
                        chat_kinds[chat_id] = is_group
                    while len(chats) > _CHATS_LIMIT:
                        evicted = next(iter(chats))
                        chats.pop(evicted, None)
                        chat_senders.pop(evicted, None)
                        chat_kinds.pop(evicted, None)
                if chat_id and record_chat:
                    next_last_chat = chat_id
                    next_last_inbound = time.time() if inbound_at is None else inbound_at
                updated = replace(
                    item,
                    cursor=item.cursor if cursor is None else cursor,
                    seen=tuple(seen),
                    chats=chats,
                    chat_senders=chat_senders,
                    chat_kinds=chat_kinds,
                    last_chat_id=next_last_chat,
                    last_inbound_at=next_last_inbound,
                    account_name=item.account_name if not account_name else account_name,
                )
                items[idx] = updated
                self._save_unlocked(items)
                return updated
            return None

    def find_conflicting_account(
        self,
        platform: str,
        account_key: str,
        *,
        exclude_bot_id: str = "",
    ) -> ChannelBinding | None:
        """Return another Bot's binding on ``platform`` sharing the same account fingerprint, if any."""
        target_platform = platform.strip().lower()
        target_key = account_key.strip()
        skip_bot = exclude_bot_id.strip().lower()
        if not target_key:
            return None
        for item in self._load_unlocked():
            if item.platform != target_platform or item.bot_id == skip_bot:
                continue
            if _binding_account_key(item) == target_key:
                return item
        return None

    def set_enabled(self, binding_id: str, enabled: bool) -> ChannelBinding | None:
        now = time.time()
        with self._locked():
            items = self._load_unlocked()
            for idx, item in enumerate(items):
                if item.binding_id != binding_id:
                    continue
                updated = replace(item, enabled=enabled, updated_at=now)
                items[idx] = updated
                self._save_unlocked(items)
                return updated
            return None

    def update_policy(
        self,
        binding_id: str,
        *,
        dm_policy: str | None = None,
        group_mention_only: bool | None = None,
        reply_in_thread: bool | None = None,
        send_back: bool | None = _UNSET,
    ) -> ChannelBinding | None:
        now = time.time()
        with self._locked():
            items = self._load_unlocked()
            for idx, item in enumerate(items):
                if item.binding_id != binding_id:
                    continue
                next_policy = item.dm_policy if dm_policy is None else dm_policy
                if next_policy not in DM_POLICIES:
                    raise ValueError(f"invalid dm_policy {next_policy!r}")
                updated = replace(
                    item,
                    dm_policy=next_policy,
                    group_mention_only=(item.group_mention_only if group_mention_only is None else group_mention_only),
                    reply_in_thread=item.reply_in_thread if reply_in_thread is None else reply_in_thread,
                    send_back=item.send_back if send_back is _UNSET else send_back,
                    updated_at=now,
                )
                items[idx] = updated
                self._save_unlocked(items)
                return updated
            return None

    def delete(self, binding_id: str) -> bool:
        with self._locked():
            items = self._load_unlocked()
            kept = [item for item in items if item.binding_id != binding_id]
            if len(kept) == len(items):
                return False
            self._save_unlocked(kept)
            return True

    def delete_for_bot(self, bot_id: str) -> int:
        target = bot_id.strip().lower()
        with self._locked():
            items = self._load_unlocked()
            kept = [item for item in items if item.bot_id != target]
            removed = len(items) - len(kept)
            if removed:
                self._save_unlocked(kept)
            return removed

    def delete_for_session(self, session_id: str) -> int:
        """Delete every general-session IM binding targeting ``session_id``."""
        sid = session_id.strip()
        if not sid:
            return 0
        owner_id = make_session_owner_id(sid)
        with self._locked():
            items = self._load_unlocked()
            kept = [
                item
                for item in items
                if not (item.target_kind == TARGET_SESSION and (item.session_id == sid or item.bot_id == owner_id))
            ]
            removed = len(items) - len(kept)
            if removed:
                self._save_unlocked(kept)
            return removed

    # -- allowlist & pairing --------------------------------------------------------------------------
    def add_allowed(self, binding_id: str, user_id: str, user_name: str = "") -> ChannelBinding | None:
        uid = user_id.strip()
        if not uid:
            raise ValueError("user_id cannot be empty")
        now = time.time()
        with self._locked():
            items = self._load_unlocked()
            for idx, item in enumerate(items):
                if item.binding_id != binding_id:
                    continue
                existing = [entry for entry in item.allow if entry.user_id != uid]
                existing.append(AllowedSender(user_id=uid, user_name=user_name.strip(), added_at=now))
                remaining_pairs = tuple(p for p in item.pending_pairs if p.user_id != uid and not p.is_expired(now))
                updated = replace(item, allow=tuple(existing), pending_pairs=remaining_pairs, updated_at=now)
                items[idx] = updated
                self._save_unlocked(items)
                return updated
            return None

    def remove_allowed(self, binding_id: str, user_id: str) -> ChannelBinding | None:
        uid = user_id.strip()
        now = time.time()
        with self._locked():
            items = self._load_unlocked()
            for idx, item in enumerate(items):
                if item.binding_id != binding_id:
                    continue
                kept = tuple(entry for entry in item.allow if entry.user_id != uid)
                chats = dict(item.chats)
                chat_senders = dict(item.chat_senders)
                chat_kinds = dict(item.chat_kinds)
                removed_chats = {cid for cid, sid in chat_senders.items() if sid == uid}
                if uid in chats:
                    removed_chats.add(uid)
                for cid in removed_chats:
                    chats.pop(cid, None)
                    chat_senders.pop(cid, None)
                    chat_kinds.pop(cid, None)
                next_last_chat = item.last_chat_id
                if next_last_chat in removed_chats:
                    next_last_chat = next(reversed(chats)) if chats else ""
                updated = replace(
                    item,
                    allow=kept,
                    chats=chats,
                    chat_senders=chat_senders,
                    chat_kinds=chat_kinds,
                    last_chat_id=next_last_chat,
                    updated_at=now,
                )
                items[idx] = updated
                self._save_unlocked(items)
                return updated
            return None

    def issue_pairing_code(
        self,
        binding_id: str,
        *,
        user_id: str,
        user_name: str = "",
        chat_id: str = "",
        ttl: float = PAIRING_TTL_SECONDS,
    ) -> PendingPair | None:
        """Issue or reuse an active 6-character pairing code for ``user_id``."""
        now = time.time()
        with self._locked():
            items = self._load_unlocked()
            used_codes = {pair.code for item in items for pair in item.pending_pairs if not pair.is_expired(now)}
            for idx, item in enumerate(items):
                if item.binding_id != binding_id:
                    continue
                active = [pair for pair in item.pending_pairs if not pair.is_expired(now)]
                for existing in active:
                    if existing.user_id == user_id:
                        return existing
                code = _generate_code(used_codes)
                pair = PendingPair(
                    code=code,
                    user_id=user_id,
                    user_name=user_name.strip(),
                    chat_id=chat_id,
                    created_at=now,
                    expires_at=now + max(30.0, ttl),
                )
                active.append(pair)
                if len(active) > _MAX_PENDING_PAIRS:
                    active = active[-_MAX_PENDING_PAIRS:]
                items[idx] = replace(item, pending_pairs=tuple(active), updated_at=now)
                self._save_unlocked(items)
                return pair
            return None

    def approve_pairing_code(
        self, code: str, *, bot_id: str | None = None
    ) -> tuple[ChannelBinding, AllowedSender] | None:
        """Approve a pending pairing code, promoting its sender to the binding's allowlist."""
        wanted = code.strip().upper()
        if not wanted:
            return None
        target_bot = bot_id.strip().lower() if bot_id else None
        now = time.time()
        with self._locked():
            items = self._load_unlocked()
            for idx, item in enumerate(items):
                if target_bot is not None and item.bot_id != target_bot:
                    continue
                active = [pair for pair in item.pending_pairs if not pair.is_expired(now)]
                matched = next((pair for pair in active if pair.code == wanted), None)
                if matched is None:
                    continue
                sender = AllowedSender(user_id=matched.user_id, user_name=matched.user_name, added_at=now)
                allow = [entry for entry in item.allow if entry.user_id != sender.user_id]
                allow.append(sender)
                remaining = tuple(pair for pair in active if pair.user_id != matched.user_id)
                updated = replace(item, allow=tuple(allow), pending_pairs=remaining, updated_at=now)
                items[idx] = updated
                self._save_unlocked(items)
                return updated, sender
            return None

    def reject_pairing_code(self, code: str, *, bot_id: str | None = None) -> bool:
        """Dismiss a pending pairing code without granting access."""
        wanted = code.strip().upper()
        if not wanted:
            return False
        target_bot = bot_id.strip().lower() if bot_id else None
        now = time.time()
        with self._locked():
            items = self._load_unlocked()
            for idx, item in enumerate(items):
                if target_bot is not None and item.bot_id != target_bot:
                    continue
                active = [pair for pair in item.pending_pairs if not pair.is_expired(now)]
                kept = tuple(pair for pair in active if pair.code != wanted)
                if len(kept) == len(active):
                    continue
                items[idx] = replace(item, pending_pairs=kept, updated_at=now)
                self._save_unlocked(items)
                return True
            return False

    # -- live status & logs ---------------------------------------------------------------------------
    def read_status(self) -> HubStatusSnapshot:
        return HubStatusSnapshot.from_dict(_read_json(self.status_path))

    def write_status(self, snapshot: HubStatusSnapshot) -> None:
        _atomic_write_json(self.status_path, snapshot.to_dict())

    def log_path(self, binding_id: str) -> Path:
        return self.logs_dir / f"{_safe_filename(binding_id)}.log"

    def append_log(self, binding_id: str, line: str) -> None:
        path = self.log_path(binding_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = f"{stamp} {line.rstrip()}\n"
        try:
            if path.exists() and path.stat().st_size > _MAX_LOG_BYTES:
                tail = path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
                path.write_text("\n".join(tail) + "\n", encoding="utf-8")
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(entry)
            with contextlib.suppress(OSError):
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    def tail_log(self, binding_id: str, lines: int = 80) -> list[str]:
        path = self.log_path(binding_id)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        return text.splitlines()[-max(1, lines) :]


def credential_account_key(platform: str, credentials: dict[str, Any]) -> str:
    """Return a stable non-secret account identifier for detecting cross-Bot duplicate bindings."""
    plat = platform.strip().lower()
    if plat == "weixin":
        for container in (credentials, credentials.get("handshake"), credentials.get("secrets")):
            if not isinstance(container, dict):
                continue
            for key in ("ilink_bot_id", "ilink_user_id", "account_id", "user_id", "bot_id"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return ""
    if plat == "wecom":
        return _text(credentials.get("bot_id")).strip()
    if plat == "feishu":
        return _text(credentials.get("app_id")).strip()
    if plat == "dingtalk":
        return _text(credentials.get("client_id")).strip()
    if plat == "telegram":
        return _text(credentials.get("bot_id")).strip() or _text(credentials.get("bot_username")).strip().lower()
    if plat == "slack":
        return _text(credentials.get("bot_user_id")).strip() or _text(credentials.get("bot_id")).strip()
    if plat == "discord":
        return _text(credentials.get("bot_user_id")).strip()
    return ""


def _binding_account_key(binding: ChannelBinding) -> str:
    return credential_account_key(binding.platform, binding.credentials)


def _generate_code(existing: set[str]) -> str:
    for _ in range(100):
        candidate = "".join(secrets.choice(_PAIRING_ALPHABET) for _ in range(PAIRING_CODE_LENGTH))
        if candidate not in existing:
            return candidate
    return secrets.token_hex(3).upper()


__all__ = [
    "AllowedSender",
    "BindingRuntimeStatus",
    "BindingsStore",
    "ChannelBinding",
    "DEFAULT_IM_DIR",
    "DM_POLICIES",
    "HubStatusSnapshot",
    "PAIRING_CODE_LENGTH",
    "PAIRING_TTL_SECONDS",
    "POLICY_ALLOWLIST",
    "POLICY_OPEN",
    "POLICY_PAIRING",
    "PendingPair",
    "TARGET_BOT",
    "TARGET_KINDS",
    "TARGET_SESSION",
    "credential_account_key",
    "make_binding_id",
    "make_session_owner_id",
]
