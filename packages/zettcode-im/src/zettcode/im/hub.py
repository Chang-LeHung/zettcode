"""Independent multi-channel IM hub daemon decoupled from ZettCode Bot processes.

One lightweight background process maintains outbound connections for every enabled channel binding
(WeChat, Telegram, Slack, Discord) and routes authorized messages to the target Bot's live session over
``zettcode-broker``.

``ImHub`` **never** spawns a Bot or ZettCode process: when the target Bot is offline (its ZettCode process
exited or the Bot is not open), ``ImHub`` immediately answers on the IM platform explaining that the Bot is
offline and how to bring it online. Once the user starts ZettCode and opens the Bot again, its session reappears
in the broker roster and messages flow automatically without re-binding or restarting ``ImHub``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zettcode.broker.models import Incoming, Receipt, SendError, SessionInfo
from zettcode.broker.protocol import (
    IMAGE_TYPES,
    MAX_IMAGE_BYTES,
    MAX_IMAGES,
    MAX_IMAGES_BYTES,
    VIA_USER,
    ImageData,
)
from zettcode.modes import MODE_FOLLOWUP, MODE_STEER
from zettcode.sdk.bots import BotRecord, BotRegistry

from .adapter import (
    PLATFORM_DINGTALK,
    PLATFORM_DISCORD,
    PLATFORM_FEISHU,
    PLATFORM_META,
    PLATFORM_SLACK,
    PLATFORM_TELEGRAM,
    PLATFORM_WECOM,
    PLATFORM_WEIXIN,
    PLATFORMS,
    ChannelAdapter,
    IncomingMessage,
    MediaAttachment,
    split_text,
)
from .bindings import (
    POLICY_PAIRING,
    TARGET_SESSION,
    BindingRuntimeStatus,
    BindingsStore,
    ChannelBinding,
    HubStatusSnapshot,
    default_im_send_back,
    make_session_owner_id,
    resolve_send_back,
)
from .dingtalk.adapter import DingTalkAdapter
from .discord.adapter import DiscordAdapter
from .feishu.adapter import DOMAIN_FEISHU, FeishuAdapter
from .net import backoff_delay, is_transient_transport_error, network_fingerprint
from .slack.adapter import SlackAdapter
from .telegram.adapter import TelegramAdapter
from .wecom.adapter import WeComAdapter
from .weixin.adapter import WeChatAdapter, extract_wechat_token
from .worker import Worker, module_command

_PROACTIVE_PREFIX_RE = re.compile(r"^\s*\[([a-z0-9_-]+)(?::([^\[\]\r\n]+))?\]\s*(.*)$", re.DOTALL)

logger = logging.getLogger(__name__)

#: Seconds between checking ``bindings.json`` for hot-reloaded configuration changes.
SYNC_INTERVAL = 1.5
#: Seconds to wait before retrying a failed channel connect/receive loop (with jitter).
RETRY_BACKOFF = (1.0, 2.0, 5.0, 10.0, 20.0, 30.0)
#: Seconds a connection must stay up without error before its retry backoff resets to zero.
STABLE_UPTIME_SECONDS = 20.0
#: Recreate the adapter from scratch after this many consecutive failures (resetting in place before that).
RECREATE_AFTER_FAILURES = 3
#: Seconds between best-effort typing indicator pulses while a Bot turn is in flight.
TYPING_INTERVAL = 4.0
#: Default turn timeout waiting for a Bot's ``send_back`` reply over the broker.
DEFAULT_TURN_TIMEOUT = 600.0
#: Maximum seconds one long-poll ``receive`` call may hang before being recycled.
POLL_TIMEOUT = 120.0
#: Minimum seconds between repeated pairing-code replies to the same DM sender.
PAIRING_REPLY_COOLDOWN = 60.0
#: Maximum buffered inbound messages per channel before applying backpressure.
MAX_INBOUND_QUEUE = 128
#: Maximum seconds to wait when enqueuing an inbound message before shedding to protect heartbeats.
INBOUND_ENQUEUE_TIMEOUT = 2.0
#: Maximum seconds outbound replies wait for a momentarily reconnecting adapter.
SEND_WAIT_READY_TIMEOUT = 15.0
#: Retry backoff delays (seconds) between transient outbound send attempts per chunk.
SEND_RETRY_DELAYS = (0.8, 2.0)
#: Seconds to wait for the local broker to reconnect before treating a send as offline.
BROKER_RECONNECT_WAIT = 3.0
#: Wall-clock vs monotonic-clock drift threshold indicating laptop sleep/wake.
SLEEP_JUMP_SECONDS = 15.0
#: Debounce window (seconds) before reacting to a network/proxy fingerprint change.
NETWORK_DEBOUNCE_SECONDS = 2.0
#: Periodic status heartbeat interval (seconds) so ``status.json`` stays fresh while idle.
STATUS_HEARTBEAT_SECONDS = 30.0


class _ReconnectRequested(Exception):
    """Internal control-flow signal interrupting a receive/connect call for an immediate reconnect."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BotOfflineError(RuntimeError):
    """Raised when the target Bot is not currently registered and reachable on the broker."""


class HubDeliveryError(RuntimeError):
    """Raised when a live Bot could not complete or answer a delivered turn."""


@dataclass(frozen=True, slots=True)
class _Waiter:
    """In-flight IM turn waiting on a specific Bot session's ``send_back`` answer."""

    session_id: str
    future: asyncio.Future[str]
    on_choice: Callable[[str], None] | None = None


class HubBrokerLink:
    """Shared broker connection owned by ``ImHub`` supporting concurrent turns across multiple Bots."""

    def __init__(
        self,
        *,
        session_id: str,
        handle: str = "im-hub",
        timeout: float = DEFAULT_TURN_TIMEOUT,
        broker_dir: Path | None = None,
        client_factory: Callable[..., Any] | None = None,
        reconnect_wait: float = BROKER_RECONNECT_WAIT,
    ) -> None:
        self.session_id = session_id
        self.handle = handle
        self.timeout = timeout
        self._broker_dir = broker_dir
        self._client_factory = client_factory
        self._reconnect_wait = max(0.0, float(reconnect_wait))
        self._client: Any = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._waiters: dict[str, _Waiter] = {}
        self._notified_choices: set[tuple[str, str]] = set()
        self._had_disconnect = False
        self._reconnected_at: float = 0.0
        self.on_status_change: Callable[[], None] | None = None
        self.on_proactive: Callable[[str, str], tuple[bool, str]] | None = None

    @property
    def broker_handle(self) -> str:
        """Return the handle other sessions use to message ``im-hub`` via ``send_message``."""
        if self._client is not None:
            session = getattr(self._client, "session", None)
            live = getattr(session, "handle", None)
            if isinstance(live, str) and live.strip():
                return live.strip()
        return self.handle

    @property
    def connected(self) -> bool:
        return bool(self._client is not None and getattr(self._client, "connected", False))

    async def start(self) -> None:
        from zettcode.broker.client import BrokerClient

        factory = self._client_factory or BrokerClient
        kwargs: dict[str, Any] = {
            "on_message": self._heard,
            "on_roster": self._roster_changed,
            "on_problem": self._problem,
        }
        if self._broker_dir is not None:
            kwargs["directory"] = self._broker_dir
        client = factory(**kwargs)
        self._client = client
        await client.start()
        client.set_session(SessionInfo(session_id=self.session_id, title=self.handle, workspace="", status="idle"))
        subscribe = getattr(client, "subscribe_choices", None)
        if callable(subscribe):
            subscribe(self._choices_changed)

    async def wait_connected(self, timeout: float = 5.0) -> bool:
        client = self._client
        if client is None:
            return False
        return bool(await client.wait_connected(timeout))

    async def close(self) -> None:
        client, self._client = self._client, None
        for waiter in list(self._waiters.values()):
            if not waiter.future.done():
                waiter.future.set_exception(HubDeliveryError("IM hub is shutting down"))
        self._waiters.clear()
        self._notified_choices.clear()
        if client is not None:
            await client.close()

    def session_online(self, session_id: str) -> bool:
        """Return whether ``session_id`` is currently present in the broker's live roster."""
        if not session_id or not self.connected or self._client is None:
            return False
        roster = getattr(self._client, "roster", ()) or ()
        return any(getattr(peer, "session_id", None) == session_id for peer in roster)

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    async def wait_session_online(self, session_id: str, timeout: float | None = None) -> bool:
        """Return whether ``session_id`` is online, waiting briefly if the broker is reconnecting or just reconnected."""
        if not session_id:
            return False
        if self.session_online(session_id):
            return True
        wait = self._reconnect_wait if timeout is None else max(0.0, float(timeout))
        if wait <= 0 or self._client is None:
            return False
        now = time.monotonic()
        if self.connected and self._had_disconnect:
            self._had_disconnect = False
            self._reconnected_at = now
        recently_reconnected = self._reconnected_at > 0 and (now - self._reconnected_at) < wait
        if self.connected and not recently_reconnected:
            return False
        deadline = now + wait
        if not self.connected:
            self._had_disconnect = True
            if not await self.wait_connected(wait):
                return False
            self._reconnected_at = time.monotonic()
        # After a reconnect, wait up to the deadline for the target Bot to reappear even if other peers join first.
        while not self.session_online(session_id):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.connected:
                break
            await asyncio.sleep(min(0.05, remaining))
        return self.session_online(session_id)

    async def _ensure_broker_connected(self) -> Any:
        client = self._client
        if client is None:
            raise BotOfflineError("session broker is not connected")
        if not self.connected and self._reconnect_wait > 0:
            await self.wait_connected(self._reconnect_wait)
        if not self.connected:
            raise BotOfflineError("session broker is not connected")
        return client

    async def send_to_session(
        self,
        session_id: str,
        text: str,
        *,
        images: Sequence[ImageData] = (),
        mode: str = MODE_STEER,
    ) -> None:
        """Deliver ``text`` (and optional ``images``) to an online Bot session without automatic ``send_back``.

        Defaults to ``mode="steer"`` so external IM messages interrupt/steer a busy Bot instead of
        waiting behind a queued followup, and leaves replying up to the Bot's ``send_message`` tool.
        """
        client = await self._ensure_broker_connected()
        if not self.session_online(session_id):
            raise BotOfflineError("bot session is not registered on the broker")
        try:
            await client.send(
                session_id,
                self._shorten(text, client),
                direct=False,
                exact=True,
                mode=mode,
                via=VIA_USER,
                images=images,
            )
        except SendError as error:
            reason = getattr(error, "reason", "") or ""
            if reason in {"unknown", "gone", "offline"}:
                raise BotOfflineError(str(error)) from error
            raise HubDeliveryError(str(error)) from error
        except Exception as error:  # noqa: BLE001
            raise HubDeliveryError(f"failed to reach bot session: {error}") from error

    async def ask_session(
        self,
        session_id: str,
        text: str,
        *,
        images: Sequence[ImageData] = (),
        mode: str = MODE_FOLLOWUP,
        on_choice: Callable[[str], None] | None = None,
    ) -> str:
        """Send ``text`` to an already-online Bot session via the broker and wait for ``send_back``."""
        client = await self._ensure_broker_connected()
        if not self.session_online(session_id):
            raise BotOfflineError("bot session is not registered on the broker")
        lock = self._lock_for(session_id)
        async with lock:
            if not self.session_online(session_id):
                raise BotOfflineError("bot session went offline before delivery")
            loop = asyncio.get_running_loop()
            future: asyncio.Future[str] = loop.create_future()
            self._waiters[session_id] = _Waiter(session_id=session_id, future=future, on_choice=on_choice)
            try:
                delivered = await client.send(
                    session_id,
                    self._shorten(text, client),
                    direct=True,
                    exact=True,
                    mode=mode,
                    via=VIA_USER,
                    images=list(images),
                )
            except SendError as error:
                self._waiters.pop(session_id, None)
                reason = getattr(error, "reason", "") or ""
                if reason in {"unknown", "gone", "offline"}:
                    raise BotOfflineError(str(error)) from error
                raise HubDeliveryError(str(error)) from error
            except Exception as error:  # noqa: BLE001
                self._waiters.pop(session_id, None)
                raise HubDeliveryError(f"failed to reach bot session: {error}") from error
            if not getattr(delivered, "direct", True):
                self._waiters.pop(session_id, None)
                raise HubDeliveryError(
                    "the Bot session accepted the message as read-only/non-direct and cannot reply automatically"
                )
            try:
                return await asyncio.wait_for(future, timeout=self.timeout)
            except asyncio.TimeoutError as error:
                raise HubDeliveryError(
                    f"the Bot took the message but did not reply within {int(self.timeout)} seconds"
                ) from error
            finally:
                self._waiters.pop(session_id, None)

    def _heard(self, message: Incoming) -> Receipt:
        if message.group:
            return Receipt(accepted=False, reason="im-hub does not accept group broadcasts")
        sender_sid = message.sender.session_id
        waiter = self._waiters.get(sender_sid)
        # While a direct turn is waiting for ``send_back`` (which always uses ``mode="followup"``),
        # only bypass the waiter for explicit mid-turn ``mode="steer"`` messages from ``send_message`` so a
        # normal final reply starting with ``[telegram]``/``[feishu]`` can never hijack or hang ``ask_session()``.
        if waiter is not None and not waiter.future.done() and message.mode != MODE_STEER:
            waiter.future.set_result(message.text)
            return Receipt(accepted=True, disposition="delivered")
        if self.on_proactive is not None:
            ok, reason = self.on_proactive(sender_sid, message.text)
            if ok:
                return Receipt(accepted=True, disposition="delivered")
            return Receipt(accepted=False, reason=reason)
        return Receipt(accepted=False, reason="im-hub is not waiting for a reply from this session")

    def _roster_changed(self, roster: tuple[Any, ...]) -> None:
        if not self.connected:
            self._had_disconnect = True
        elif self._had_disconnect:
            self._had_disconnect = False
            self._reconnected_at = time.monotonic()
        live = {getattr(peer, "session_id", "") for peer in roster}
        for sid, waiter in list(self._waiters.items()):
            if sid not in live and not waiter.future.done():
                waiter.future.set_exception(BotOfflineError("the Bot went offline while answering"))
        if self.on_status_change is not None:
            with contextlib.suppress(Exception):
                self.on_status_change()

    def _problem(self, message: str | None) -> None:
        if message is not None:
            self._had_disconnect = True
            for waiter in list(self._waiters.values()):
                if not waiter.future.done():
                    waiter.future.set_exception(HubDeliveryError(f"broker connection lost: {message}"))
        elif self._had_disconnect:
            self._had_disconnect = False
            self._reconnected_at = time.monotonic()
        if self.on_status_change is not None:
            with contextlib.suppress(Exception):
                self.on_status_change()

    def _choices_changed(self, choices: tuple[Any, ...]) -> None:
        active_keys: set[tuple[str, str]] = set()
        for choice in choices:
            sid = str(getattr(choice, "session_id", "") or "")
            cid = str(getattr(choice, "id", "") or "")
            if not sid or not cid:
                continue
            key = (sid, cid)
            active_keys.add(key)
            waiter = self._waiters.get(sid)
            if waiter is None or waiter.on_choice is None or key in self._notified_choices:
                continue
            self._notified_choices.add(key)
            title = str(getattr(choice, "title", "") or "").strip()
            body = str(getattr(choice, "body", "") or "").strip()
            prompt = " — ".join(part for part in (title, body) if part)
            with contextlib.suppress(Exception):
                waiter.on_choice(prompt)
        self._notified_choices.intersection_update(active_keys)

    @staticmethod
    def _shorten(text: str, client: Any) -> str:
        limits = getattr(client, "limits", None)
        room = int(getattr(limits, "max_text", 0) or 0)
        if room <= 0 or len(text) <= room:
            return text
        marker = f"\n[\u2026 {len(text) - room} characters truncated to fit broker limit]"
        return text[: max(0, room - len(marker))] + marker


def build_adapter(binding: ChannelBinding) -> ChannelAdapter:
    """Instantiate the concrete :class:`ChannelAdapter` for ``binding``."""
    creds = binding.credentials
    if binding.platform == PLATFORM_WEIXIN:
        token = extract_wechat_token(creds)
        if not token:
            raise ValueError("WeChat binding has no bot_token; scan QR code again")
        return WeChatAdapter(token=token)
    if binding.platform == PLATFORM_WECOM:
        return WeComAdapter(
            bot_id=str(creds.get("bot_id", "") or ""),
            secret=str(creds.get("secret", "") or ""),
        )
    if binding.platform == PLATFORM_FEISHU:
        return FeishuAdapter(
            app_id=str(creds.get("app_id", "") or ""),
            app_secret=str(creds.get("app_secret", "") or ""),
            domain=str(creds.get("domain", DOMAIN_FEISHU) or DOMAIN_FEISHU),
            bot_open_id=str(creds.get("bot_open_id", "") or ""),
        )
    if binding.platform == PLATFORM_DINGTALK:
        return DingTalkAdapter(
            client_id=str(creds.get("client_id", "") or ""),
            client_secret=str(creds.get("client_secret", "") or ""),
            chat_senders=dict(binding.chat_senders),
            chat_kinds=dict(binding.chat_kinds),
        )
    if binding.platform == PLATFORM_TELEGRAM:
        token = str(creds.get("bot_token", "") or "")
        return TelegramAdapter(
            token=token,
            bot_username=str(creds.get("bot_username", "") or ""),
            bot_id=str(creds.get("bot_id", "") or ""),
        )
    if binding.platform == PLATFORM_SLACK:
        return SlackAdapter(
            app_token=str(creds.get("app_token", "") or ""),
            bot_token=str(creds.get("bot_token", "") or ""),
            bot_user_id=str(creds.get("bot_user_id", "") or ""),
            reply_in_thread=binding.reply_in_thread,
        )
    if binding.platform == PLATFORM_DISCORD:
        return DiscordAdapter(
            token=str(creds.get("bot_token", "") or ""),
            bot_user_id=str(creds.get("bot_user_id", "") or ""),
        )
    raise ValueError(f"Unsupported platform: {binding.platform!r}")


def _adapter_fingerprint(binding: ChannelBinding) -> str:
    """Return a stable hash of fields that require recreating the platform transport."""
    payload = {
        "platform": binding.platform,
        "credentials": binding.credentials,
        "reply_in_thread": binding.reply_in_thread,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _message_identity(message: IncomingMessage) -> str:
    digest = hashlib.sha1(message.text.encode("utf-8")).hexdigest()[:10]
    return f"{message.chat_id}|{message.event_id}|{digest}"


def parse_proactive_target(text: str) -> tuple[str | None, str | None, str]:
    """Parse an optional leading ``[platform]`` or ``[platform:chat_id]`` route prefix."""
    match = _PROACTIVE_PREFIX_RE.match(text)
    if match is None:
        return None, None, text.strip()
    plat = match.group(1).strip().lower()
    if plat not in PLATFORMS:
        return None, None, text.strip()
    chat_id = match.group(2).strip() if match.group(2) else None
    body = match.group(3).strip()
    return plat, chat_id, body


def _offline_reply(bot: BotRecord | None, bot_id: str) -> str:
    if bot is None:
        return f"Bot '{bot_id}' is not registered in ZettCode anymore."
    return (
        f"Bot '{bot.name}' is currently offline.\n"
        f"Start ZettCode and open this Bot (`/bot open {bot.bot_id}`), then send your message again."
    )


def _offline_reply_for_binding(binding: ChannelBinding, bot: BotRecord | None) -> str:
    if binding.target_kind == TARGET_SESSION:
        label = binding.target_name or binding.session_id[:8] or binding.bot_id
        return (
            f"Session '{label}' is currently offline.\n"
            f"Open or resume this session in ZettCode (`zettcode --resume {binding.session_id}`), "
            "then send your message again."
        )
    return _offline_reply(bot, binding.bot_id)


async def _collect_images(
    message: IncomingMessage, adapter: ChannelAdapter | None
) -> tuple[list[ImageData], list[str]]:
    """Collect already-loaded images and fetch deferred media *after* authorization."""
    pictures: list[ImageData] = []
    notes: list[str] = []
    total = 0

    def _add_attachment(item: MediaAttachment) -> None:
        nonlocal total
        if item.kind != "image":
            notes.append(f"1 {item.kind} not forwarded: only pictures and text reach the Bot")
            return
        if item.media_type not in IMAGE_TYPES:
            notes.append(f"1 picture not forwarded: {item.media_type or 'unknown type'} is unsupported")
            return
        if len(item.data) > MAX_IMAGE_BYTES:
            notes.append(f"1 picture not forwarded: over the {MAX_IMAGE_BYTES // (1 << 20)} MiB limit")
            return
        if len(pictures) >= MAX_IMAGES:
            notes.append(f"1 picture not forwarded: at most {MAX_IMAGES} images per message")
            return
        if total + len(item.data) > MAX_IMAGES_BYTES:
            notes.append("1 picture not forwarded: images together exceed 8 MiB")
            return
        pictures.append(ImageData(item.media_type, item.data))
        total += len(item.data)

    for item in message.media:
        _add_attachment(item)

    for ref in message.pending_media:
        if ref.kind != "image":
            notes.append(f"1 {ref.kind} not forwarded: only pictures and text reach the Bot")
            continue
        if len(pictures) >= MAX_IMAGES:
            notes.append(f"1 picture not forwarded: at most {MAX_IMAGES} images per message")
            continue
        if adapter is None:
            notes.append(f"{ref.filename or 'image'} skipped: adapter disconnected")
            continue
        try:
            fetched = await adapter.fetch_media(ref)
        except Exception as error:  # noqa: BLE001 - isolate media CDN errors from the receive socket
            notes.append(f"{ref.filename or 'image'} download failed ({type(error).__name__})")
            continue
        if fetched is None:
            notes.append(f"{ref.filename or 'image'} skipped: download failed or exceeded limit")
            continue
        _add_attachment(fetched)

    for reason in message.rejected_media:
        notes.append(f"attachment skipped: {reason}")
    return pictures, notes


class _ChannelRunner:
    """Supervises one enabled ``ChannelBinding`` inside ``ImHub``."""

    def __init__(
        self,
        *,
        binding: ChannelBinding,
        store: BindingsStore,
        link: HubBrokerLink,
        bot_lookup: Callable[[str], BotRecord | None],
        adapter_factory: Callable[[ChannelBinding], ChannelAdapter],
        on_status: Callable[[BindingRuntimeStatus], None],
        default_send_back: Callable[[], bool] | None = None,
        retry_backoff: Sequence[float] = RETRY_BACKOFF,
        stable_uptime: float = STABLE_UPTIME_SECONDS,
        poll_timeout: float = POLL_TIMEOUT,
        send_wait_ready: float = SEND_WAIT_READY_TIMEOUT,
        send_retry_delays: Sequence[float] = SEND_RETRY_DELAYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.binding_id = binding.binding_id
        self.fingerprint = _adapter_fingerprint(binding)
        self._binding = binding
        self._store = store
        self._link = link
        self._bot_lookup = bot_lookup
        self._adapter_factory = adapter_factory
        self._on_status = on_status
        self._default_send_back = default_send_back or (lambda: False)
        self._retry_backoff = tuple(retry_backoff) or RETRY_BACKOFF
        self._stable_uptime = max(0.0, float(stable_uptime))
        self._poll_timeout = max(0.05, float(poll_timeout))
        self._send_wait_ready = max(0.0, float(send_wait_ready))
        self._send_retry_delays = tuple(send_retry_delays)
        self._clock = clock
        self._adapter: ChannelAdapter | None = None
        self._queue: asyncio.Queue[tuple[IncomingMessage, str]] = asyncio.Queue(maxsize=MAX_INBOUND_QUEUE)
        self._stopped = asyncio.Event()
        self._ready = asyncio.Event()
        self._reconnect_now = asyncio.Event()
        self._reconnect_reason: str = ""
        self._recv_task: asyncio.Task[None] | None = None
        self._ans_task: asyncio.Task[None] | None = None
        self._notify_tasks: set[asyncio.Task[object]] = set()
        self._last_message_at: float = 0.0
        self._pair_notified_at: dict[str, float] = {}

    def start(self) -> None:
        self._recv_task = asyncio.create_task(self._receive_loop(), name=f"im-recv-{self.binding_id}")
        self._ans_task = asyncio.create_task(self._answer_loop(), name=f"im-ans-{self.binding_id}")

    def ensure_healthy(self) -> None:
        """Restart the receive or answer loop if either died unexpectedly while the runner is active."""
        if self._stopped.is_set():
            return
        if self._recv_task is None or self._recv_task.done():
            if self._recv_task is not None and not self._recv_task.cancelled():
                exc = self._recv_task.exception()
                self._log(f"receive loop exited unexpectedly ({exc!r}); restarting")
            self._recv_task = asyncio.create_task(self._receive_loop(), name=f"im-recv-{self.binding_id}")
        if self._ans_task is None or self._ans_task.done():
            if self._ans_task is not None and not self._ans_task.cancelled():
                exc = self._ans_task.exception()
                self._log(f"answer loop exited unexpectedly ({exc!r}); restarting")
            self._ans_task = asyncio.create_task(self._answer_loop(), name=f"im-ans-{self.binding_id}")

    def request_reconnect(self, reason: str) -> None:
        """Interrupt any sleeping backoff or potentially stale socket and reconnect cleanly."""
        if self._stopped.is_set():
            return
        self._reconnect_reason = reason
        self._reconnect_now.set()

    async def stop(self) -> None:
        self._stopped.set()
        self._ready.clear()
        self._reconnect_now.set()
        core = [t for t in (self._recv_task, self._ans_task) if t is not None]
        self._recv_task = None
        self._ans_task = None
        tasks = (*core, *list(self._notify_tasks))
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._notify_tasks.clear()
        adapter, self._adapter = self._adapter, None
        if adapter is not None:
            with contextlib.suppress(Exception):
                await adapter.aclose()
        self._emit_status("stopped")

    def _emit_status(self, state: str, error: str = "") -> None:
        self._on_status(
            BindingRuntimeStatus(
                binding_id=self.binding_id,
                state=state,
                error=error,
                account_name=self._binding.account_name,
                updated_at=time.time(),
                last_message_at=self._last_message_at,
            )
        )

    def _log(self, line: str) -> None:
        self._store.append_log(self.binding_id, line)
        logger.info("[%s] %s", self.binding_id, line)

    async def _await_interruptible(self, awaitable: Any, *, timeout: float | None = None) -> Any:
        """Run ``awaitable`` while waking immediately on stop or an explicit reconnect request."""
        op_task: asyncio.Task[Any] = asyncio.create_task(awaitable)
        stop_task = asyncio.create_task(self._stopped.wait())
        wake_task = asyncio.create_task(self._reconnect_now.wait())
        try:
            done, pending = await asyncio.wait(
                {op_task, stop_task, wake_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            if stop_task in done or self._stopped.is_set():
                if op_task in done and not op_task.cancelled():
                    with contextlib.suppress(Exception):
                        op_task.exception()
                raise asyncio.CancelledError
            if op_task in done:
                return op_task.result()
            if wake_task in done:
                reason = self._reconnect_reason or "reconnect requested"
                self._reconnect_now.clear()
                self._reconnect_reason = ""
                raise _ReconnectRequested(reason)
            raise asyncio.TimeoutError
        except asyncio.CancelledError:
            for task in (op_task, stop_task, wake_task):
                if not task.done():
                    task.cancel()
            for task in (op_task, stop_task, wake_task):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            raise

    async def _wait_retry(self, seconds: float) -> bool:
        """Sleep up to ``seconds`` between reconnect attempts; returns ``True`` if woken early for reconnect."""
        if seconds <= 0 or self._stopped.is_set():
            return False
        stop_task = asyncio.create_task(self._stopped.wait())
        wake_task = asyncio.create_task(self._reconnect_now.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_task, wake_task},
                timeout=seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            if wake_task in done and not self._stopped.is_set():
                self._reconnect_now.clear()
                self._reconnect_reason = ""
                return True
            return False
        except asyncio.CancelledError:
            for task in (stop_task, wake_task):
                if not task.done():
                    task.cancel()
            for task in (stop_task, wake_task):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            raise

    async def _recycle_adapter(
        self, adapter: ChannelAdapter | None, *, force_recreate: bool = False
    ) -> ChannelAdapter | None:
        """Reset or discard ``adapter``; returns the adapter if reusable, else ``None``."""
        if adapter is None:
            self._adapter = None
            return None
        if force_recreate:
            self._adapter = None
            with contextlib.suppress(Exception):
                await adapter.aclose()
            return None
        reusable = False
        with contextlib.suppress(Exception):
            reusable = bool(await adapter.reset())
        if reusable:
            return adapter
        self._adapter = None
        return None

    async def _receive_loop(self) -> None:
        failures = 0
        # Advance an in-memory cursor inside the receive loop so cursor-driven long polls (WeChat) never
        # spin on the same message while a Bot turn is in flight; disk persistence still happens in `_done()`.
        poll_cursor = self._binding.cursor
        adapter: ChannelAdapter | None = None
        try:
            while not self._stopped.is_set():
                self._reconnect_now.clear()
                self._reconnect_reason = ""
                self._ready.clear()
                self._emit_status("connecting")
                if adapter is None:
                    try:
                        adapter = self._adapter_factory(self._binding)
                        self._adapter = adapter
                    except Exception as error:  # noqa: BLE001
                        msg = str(error) or type(error).__name__
                        self._log(f"setup error: {msg}")
                        self._emit_status("error", msg)
                        wait = backoff_delay(failures, self._retry_backoff)
                        failures += 1
                        if await self._wait_retry(wait):
                            failures = 0
                        continue
                try:
                    await self._await_interruptible(adapter.connect())
                except _ReconnectRequested as req:
                    self._log(f"reconnecting ({req.reason})")
                    adapter = await self._recycle_adapter(adapter)
                    failures = 0
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001
                    msg = str(error) or type(error).__name__
                    self._log(f"connect error: {msg}")
                    self._emit_status("error", msg)
                    failures += 1
                    adapter = await self._recycle_adapter(adapter, force_recreate=failures >= RECREATE_AFTER_FAILURES)
                    wait = backoff_delay(failures - 1, self._retry_backoff)
                    if await self._wait_retry(wait):
                        failures = 0
                    continue

                connected_at = self._clock()
                received_any = False
                self._log(f"connected ({self._binding.platform})")
                self._emit_status("connected")
                self._ready.set()
                try:
                    while not self._stopped.is_set():
                        timeout = self._poll_timeout if adapter.uses_long_poll else None
                        try:
                            delivery = await self._await_interruptible(
                                adapter.receive(poll_cursor or None),
                                timeout=timeout,
                            )
                        except asyncio.TimeoutError:
                            logger.debug(
                                "[%s] long-poll cycle reached %.1fs; recycling transport",
                                self.binding_id,
                                self._poll_timeout,
                            )
                            next_adapter = await self._recycle_adapter(adapter)
                            if next_adapter is None:
                                adapter = None
                                break
                            adapter = next_adapter
                            continue
                        received_any = True
                        failures = 0
                        if delivery.cursor:
                            poll_cursor = delivery.cursor
                        self._emit_status("connected")
                        try:
                            await asyncio.wait_for(
                                self._queue.put((delivery.message, delivery.cursor)),
                                timeout=INBOUND_ENQUEUE_TIMEOUT,
                            )
                        except asyncio.TimeoutError:
                            self._log(
                                f"inbound queue full; dropped {delivery.message.event_id} to protect channel heartbeat"
                            )
                except _ReconnectRequested as req:
                    self._ready.clear()
                    self._log(f"reconnecting ({req.reason})")
                    adapter = await self._recycle_adapter(adapter)
                    failures = 0
                    continue
                except asyncio.CancelledError:
                    self._ready.clear()
                    raise
                except Exception as error:  # noqa: BLE001
                    self._ready.clear()
                    uptime = self._clock() - connected_at
                    if received_any or uptime >= self._stable_uptime:
                        failures = 0
                    msg = str(error) or type(error).__name__
                    self._log(f"receive error: {msg}")
                    self._emit_status("error", msg)
                    failures += 1
                    adapter = await self._recycle_adapter(adapter, force_recreate=failures >= RECREATE_AFTER_FAILURES)
                    wait = backoff_delay(failures - 1, self._retry_backoff)
                    if await self._wait_retry(wait):
                        failures = 0
        finally:
            self._ready.clear()
            if adapter is not None:
                if self._adapter is adapter:
                    self._adapter = None
                with contextlib.suppress(Exception):
                    await adapter.aclose()

    async def _answer_loop(self) -> None:
        while not self._stopped.is_set():
            message, cursor = await self._queue.get()
            try:
                await self._handle_message(message, cursor)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self._log(f"error handling {message.event_id}: {error}")

    async def _handle_message(self, message: IncomingMessage, cursor: str) -> None:
        binding = self._store.get(self.binding_id)
        if binding is None or not binding.enabled:
            return
        self._binding = binding
        identity = _message_identity(message)
        if identity in binding.seen:
            if cursor:
                self._store.update_runtime(self.binding_id, cursor=cursor)
            return
        if message.is_group and binding.group_mention_only and not message.mentioned:
            self._done(identity, cursor, message, authorized=False)
            return

        self._last_message_at = time.time()
        self._emit_status("connected")
        sender_label = f"{message.user_name} ({message.user_id})" if message.user_name else message.user_id
        media_count = len(message.media) + len(message.pending_media)
        self._log(
            f"inbound {message.event_id} from {sender_label} in {message.chat_id}: "
            f"{len(message.text)} chars, {media_count} media"
        )

        # Authorization check BEFORE fetching any media bytes.
        if not binding.permits(message.user_id):
            if message.is_group:
                # Never spam pairing codes into public group channels.
                self._log(f"ignored unauthorized group sender {sender_label} in {message.chat_id}")
                self._done(identity, cursor, message, authorized=False)
                return
            if binding.dm_policy == POLICY_PAIRING:
                now = time.monotonic()
                pair = self._store.issue_pairing_code(
                    self.binding_id,
                    user_id=message.user_id,
                    user_name=message.user_name,
                    chat_id=message.chat_id,
                )
                last_sent = self._pair_notified_at.get(message.user_id)
                if last_sent is None or now - last_sent >= PAIRING_REPLY_COOLDOWN:
                    self._pair_notified_at[message.user_id] = now
                    code_text = pair.code if pair is not None else "------"
                    self._log(f"issued pairing code {code_text} for {sender_label}")
                    target_noun = "this session" if binding.target_kind == TARGET_SESSION else "this Bot"
                    await self._say(
                        message,
                        (
                            f"Pairing required before messaging {target_noun}.\n"
                            f"Code: {code_text}\n"
                            f"Approve in ZettCode with `/connect` (or `/connect pair {code_text}`).\n"
                            f"Sender ID: {message.user_id}"
                        ),
                    )
            else:
                target_noun = "this session" if binding.target_kind == TARGET_SESSION else "this Bot"
                self._log(f"refused {sender_label}: not in allowlist")
                await self._say(
                    message,
                    f"This sender is not allowed to message {target_noun}. Sender ID: {message.user_id}",
                )
            self._done(identity, cursor, message, authorized=False)
            return

        # Record the authorized chat immediately so even mid-turn proactive pushes can target it.
        updated = self._store.update_runtime(
            self.binding_id,
            chat_id=message.chat_id,
            sender_id=message.user_id,
            is_group=message.is_group,
            reply_token=message.reply_token,
            record_chat=True,
            inbound_at=self._last_message_at,
        )
        if updated is not None:
            self._binding = updated

        pictures, notes = await _collect_images(message, self._adapter)
        send_back = resolve_send_back(binding, default=self._default_send_back())
        meta = PLATFORM_META.get(binding.platform)
        platform_label = meta.title if meta is not None else binding.platform
        hub_handle = self._link.broker_handle
        if send_back:
            header = (
                f"[{platform_label} from {sender_label} | route={binding.platform}:{message.chat_id} | "
                f"async notify: send_message to '{hub_handle}' with prefix '[{binding.platform}:{message.chat_id}]']"
            )
        else:
            header = (
                f"[{platform_label} from {sender_label} | route={binding.platform}:{message.chat_id} | "
                f"reply via: send_message to '{hub_handle}' with prefix '[{binding.platform}:{message.chat_id}]']"
            )
        parts = [header]
        if message.text.strip():
            parts.append(message.text.strip())
        if notes:
            parts.extend(f"({note})" for note in notes)
        if not message.text.strip() and not pictures and not notes:
            await self._say(message, "Only text and image messages are supported right now.")
            self._done(identity, cursor, message)
            return
        prompt = "\n".join(parts)

        is_session_binding = binding.target_kind == TARGET_SESSION
        bot: BotRecord | None = None
        if is_session_binding:
            target_session_id = binding.session_id
            target_label = binding.target_name or binding.session_id[:8] or binding.bot_id
            target_desc = f"Session '{target_label}'"
        else:
            bot = self._bot_lookup(binding.bot_id)
            target_session_id = (bot.session_id or "") if bot is not None else ""
            target_label = bot.name if bot is not None else binding.bot_id
            target_desc = f"Bot '{target_label}'"

        if not target_session_id or not await self._link.wait_session_online(target_session_id):
            self._log(f"{binding.bot_id} is offline; replied with offline notice")
            await self._say(message, _offline_reply_for_binding(binding, bot))
            self._done(identity, cursor, message)
            return

        if not send_back:
            try:
                await self._link.send_to_session(target_session_id, prompt, images=pictures, mode=MODE_STEER)
            except BotOfflineError:
                self._log(f"{binding.bot_id} went offline during delivery")
                await self._say(message, _offline_reply_for_binding(binding, bot))
            except HubDeliveryError as error:
                self._log(f"delivery failed for {message.event_id}: {error}")
                await self._say(message, f"Could not deliver message to {target_desc}: {error}")
            else:
                self._log(f"delivered {message.event_id} to {binding.bot_id} (steer, send_back=off)")
            self._done(identity, cursor, message)
            return

        loop = asyncio.get_running_loop()
        typing_task = asyncio.create_task(self._pulse_typing(message))

        def _notify_choice(choice_prompt: str) -> None:
            detail = f": {choice_prompt}" if choice_prompt else ""
            notice = f"{target_desc} is waiting for your confirmation in ZettCode{detail}"
            task = loop.create_task(self._say(message, notice))
            self._notify_tasks.add(task)
            task.add_done_callback(self._notify_tasks.discard)

        try:
            answer = await self._link.ask_session(
                target_session_id,
                prompt,
                images=pictures,
                mode=MODE_FOLLOWUP,
                on_choice=_notify_choice,
            )
        except BotOfflineError:
            self._log(f"{binding.bot_id} went offline during delivery")
            await self._say(message, _offline_reply_for_binding(binding, bot))
            self._done(identity, cursor, message)
            return
        except HubDeliveryError as error:
            self._log(f"delivery failed for {message.event_id}: {error}")
            await self._say(message, f"Could not get a reply from {target_desc}: {error}")
            self._done(identity, cursor, message)
            return
        finally:
            typing_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await typing_task

        reply_text = answer.strip() or "The Bot finished without sending a text reply."
        delivered = await self._say(message, reply_text)
        if delivered:
            self._log(f"replied to {message.event_id} ({len(reply_text)} chars)")
        else:
            self._log(f"could not deliver reply to {message.event_id} after retries")
        # Always advance cursor/seen after the Bot has executed the turn so we never re-run side effects.
        self._done(identity, cursor, message)

    async def _pulse_typing(self, message: IncomingMessage) -> None:
        while not self._stopped.is_set():
            adapter = self._adapter if self._ready.is_set() else None
            if adapter is not None:
                with contextlib.suppress(Exception):
                    await adapter.send_typing(message.chat_id, reply_token=message.reply_token)
            await asyncio.sleep(TYPING_INTERVAL)

    async def _wait_for_adapter(self, timeout: float) -> ChannelAdapter | None:
        if self._stopped.is_set():
            return None
        if self._ready.is_set() and self._adapter is not None:
            return self._adapter
        if timeout <= 0:
            return None
        ready_task = asyncio.create_task(self._ready.wait())
        stop_task = asyncio.create_task(self._stopped.wait())
        try:
            done, pending = await asyncio.wait(
                {ready_task, stop_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            if stop_task in done or self._stopped.is_set():
                return None
            if ready_task in done and self._ready.is_set() and self._adapter is not None:
                return self._adapter
            return None
        except asyncio.CancelledError:
            for task in (ready_task, stop_task):
                if not task.done():
                    task.cancel()
            for task in (ready_task, stop_task):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            raise

    async def _sleep_stoppable(self, seconds: float) -> bool:
        """Sleep ``seconds`` unless stopped; returns ``False`` if stopped."""
        if seconds <= 0:
            return not self._stopped.is_set()
        try:
            await asyncio.wait_for(self._stopped.wait(), timeout=seconds)
            return False
        except asyncio.TimeoutError:
            return not self._stopped.is_set()

    async def _send_text(
        self,
        chat_id: str,
        text: str,
        *,
        reply_token: str | None,
        label: str,
    ) -> bool:
        adapter = await self._wait_for_adapter(self._send_wait_ready)
        if adapter is None:
            self._log(f"{label} dropped for {chat_id}: channel adapter is not connected")
            return False
        chunk_limit = getattr(adapter, "max_chunk", 3000)
        max_attempts = 1 + len(self._send_retry_delays)
        for chunk_idx, piece in enumerate(split_text(text, chunk_limit)):
            sent = False
            for attempt in range(max_attempts):
                if chunk_idx == 0 and attempt == 0 and self._ready.is_set() and self._adapter is adapter:
                    current: ChannelAdapter | None = adapter
                else:
                    current = await self._wait_for_adapter(self._send_wait_ready)
                if current is None:
                    self._log(f"{label} failed to {chat_id}: channel adapter disconnected")
                    return False
                try:
                    await current.send(chat_id, piece, reply_token=reply_token)
                    sent = True
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001
                    self._log(f"{label} failed to {chat_id} (attempt {attempt + 1}/{max_attempts}): {error}")
                    retryable = is_transient_transport_error(error) or not self._ready.is_set()
                    if not retryable or attempt >= len(self._send_retry_delays):
                        return False
                    if not await self._sleep_stoppable(self._send_retry_delays[attempt]):
                        return False
            if not sent:
                return False
        return True

    async def _say(self, message: IncomingMessage, text: str) -> bool:
        context = message.reply_token or self._binding.chats.get(message.chat_id)
        return await self._send_text(message.chat_id, text, reply_token=context, label="send")

    def _done(self, identity: str, cursor: str, message: IncomingMessage, *, authorized: bool = True) -> None:
        updated = self._store.update_runtime(
            self.binding_id,
            cursor=cursor or self._binding.cursor,
            event_id=identity,
            chat_id=message.chat_id if authorized else None,
            sender_id=message.user_id if authorized else None,
            is_group=message.is_group if authorized else None,
            reply_token=message.reply_token if authorized else None,
            record_chat=authorized,
            inbound_at=self._last_message_at if authorized else None,
        )
        if updated is not None:
            self._binding = updated

    def enqueue_proactive(self, chat_id: str, text: str) -> None:
        """Schedule an unsolicited outbound push to ``chat_id`` on the running loop."""
        loop = asyncio.get_running_loop()
        task = loop.create_task(self.push(chat_id, text), name=f"im-push-{self.binding_id}")
        self._notify_tasks.add(task)
        task.add_done_callback(self._notify_tasks.discard)

    async def push(self, chat_id: str, text: str) -> bool:
        """Send an unsolicited proactive Bot message to ``chat_id``."""
        fresh = self._store.get(self.binding_id) or self._binding
        # Personal WeChat needs its saved context_token; DingTalk can reuse a fresh sessionWebhook
        # (and automatically falls back to OpenAPI if expired). Other platforms push without reply_token.
        reply_token = fresh.chats.get(chat_id) if fresh.platform in (PLATFORM_WEIXIN, PLATFORM_DINGTALK) else None
        delivered = await self._send_text(chat_id, text, reply_token=reply_token or None, label="proactive send")
        if delivered:
            self._log(f"proactive push delivered to {chat_id} ({len(text)} chars)")
        return delivered


class ImHub:
    """Single background daemon running all enabled Bot IM bindings."""

    def __init__(
        self,
        *,
        store: BindingsStore | None = None,
        bots_path: Path | None = None,
        broker_dir: Path | None = None,
        turn_timeout: float = DEFAULT_TURN_TIMEOUT,
        sync_interval: float = SYNC_INTERVAL,
        adapter_factory: Callable[[ChannelBinding], ChannelAdapter] = build_adapter,
        bot_lookup: Callable[[str], BotRecord | None] | None = None,
        link: HubBrokerLink | None = None,
        config_file: Path | None = None,
        network_probe: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep_jump_seconds: float = SLEEP_JUMP_SECONDS,
        network_debounce_seconds: float = NETWORK_DEBOUNCE_SECONDS,
        retry_backoff: Sequence[float] = RETRY_BACKOFF,
        stable_uptime: float = STABLE_UPTIME_SECONDS,
        poll_timeout: float = POLL_TIMEOUT,
        send_wait_ready: float = SEND_WAIT_READY_TIMEOUT,
        send_retry_delays: Sequence[float] = SEND_RETRY_DELAYS,
    ) -> None:
        self.store = store or BindingsStore()
        self._bots_path = bots_path
        self._config_file = config_file
        self._adapter_factory = adapter_factory
        self._sync_interval = max(0.05, sync_interval)
        self._bot_lookup = bot_lookup or self._default_bot_lookup
        self._network_probe = network_probe or network_fingerprint
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep_jump_seconds = max(1.0, float(sleep_jump_seconds))
        self._network_debounce_seconds = max(0.0, float(network_debounce_seconds))
        self._retry_backoff = tuple(retry_backoff) or RETRY_BACKOFF
        self._stable_uptime = max(0.0, float(stable_uptime))
        self._poll_timeout = max(0.05, float(poll_timeout))
        self._send_wait_ready = max(0.0, float(send_wait_ready))
        self._send_retry_delays = tuple(send_retry_delays)
        self.link = link or HubBrokerLink(
            session_id=_hub_broker_id(self.store.root),
            handle="im-hub",
            timeout=turn_timeout,
            broker_dir=broker_dir,
        )
        self.link.on_status_change = self._flush_status
        self.link.on_proactive = self._handle_proactive
        self._runners: dict[str, _ChannelRunner] = {}
        self._statuses: dict[str, BindingRuntimeStatus] = {}
        self._session_bots: dict[str, BotRecord] = {}
        self._stopped = asyncio.Event()
        self._last_fp: tuple[tuple[int, int, int], tuple[int, int, int]] = ((-1, -1, -1), (-1, -1, -1))
        self._last_mono: float = self._clock()
        self._last_wall: float = self._wall_clock()
        self._last_net_fp: Any = None
        self._pending_net_fp: Any = None
        self._pending_net_since: float = 0.0
        self._last_broker_connected: bool | None = None
        self._last_status_flush: float = 0.0

    def _bots_fingerprint(self) -> tuple[int, int, int]:
        from zettcode.paths import DEFAULT_BOTS_FILE

        target = self._bots_path if self._bots_path is not None else DEFAULT_BOTS_FILE
        try:
            st = target.stat()
            return (st.st_mtime_ns, st.st_ino, st.st_size)
        except OSError:
            return (0, 0, 0)

    def _default_bot_lookup(self, bot_id: str) -> BotRecord | None:
        registry = BotRegistry(self._bots_path) if self._bots_path is not None else BotRegistry()
        try:
            return registry.get(bot_id)
        except Exception:  # noqa: BLE001
            return None

    def _target_for_session_id(self, session_id: str) -> tuple[str, list[tuple[ChannelBinding, _ChannelRunner]]] | None:
        if not session_id:
            return None
        bot = self._session_bots.get(session_id)
        bot_active: list[tuple[ChannelBinding, _ChannelRunner]] = []
        if bot is not None:
            for runner in self._runners.values():
                binding = runner._binding
                if binding.enabled and binding.target_kind != TARGET_SESSION and binding.bot_id == bot.bot_id:
                    bot_active.append((binding, runner))
            if bot_active:
                return f"Bot '{bot.bot_id}'", bot_active
        owner_id = make_session_owner_id(session_id)
        session_active: list[tuple[ChannelBinding, _ChannelRunner]] = []
        for runner in self._runners.values():
            binding = runner._binding
            if (
                binding.enabled
                and binding.target_kind == TARGET_SESSION
                and (binding.session_id == session_id or binding.bot_id == owner_id)
            ):
                session_active.append((binding, runner))
        if session_active:
            label = session_active[0][0].target_name or session_id[:8]
            return f"Session '{label}'", session_active
        if bot is not None:
            return f"Bot '{bot.bot_id}'", []
        return None

    @staticmethod
    def _chat_is_authorized(binding: ChannelBinding, chat_id: str) -> bool:
        if not chat_id or (chat_id != binding.last_chat_id and chat_id not in binding.chats):
            return False
        sender_uid = binding.chat_senders.get(chat_id)
        if sender_uid and not binding.permits(sender_uid):
            return False
        return True

    @classmethod
    def _latest_authorized_chat(cls, binding: ChannelBinding) -> str:
        if binding.last_chat_id and cls._chat_is_authorized(binding, binding.last_chat_id):
            return binding.last_chat_id
        for cid in reversed(binding.chats):
            if cls._chat_is_authorized(binding, cid):
                return cid
        return ""

    def _handle_proactive(self, sender_session_id: str, text: str) -> tuple[bool, str]:
        req_platform, req_chat_id, body = parse_proactive_target(text)
        if not body:
            return False, "proactive IM message text cannot be empty"
        match = self._target_for_session_id(sender_session_id)
        if match is None:
            return False, "sender session has no enabled IM bindings"
        owner_desc, active_pairs = match
        if not active_pairs:
            return False, f"{owner_desc} has no active IM connections right now"

        chosen_binding: ChannelBinding | None = None
        chosen_runner: _ChannelRunner | None = None
        target_chat = ""

        if req_platform is not None:
            for binding, runner in active_pairs:
                if binding.platform == req_platform:
                    chosen_binding, chosen_runner = binding, runner
                    break
            if chosen_binding is None or chosen_runner is None:
                return False, f"{owner_desc} is not connected to {req_platform}"
            if req_chat_id is not None:
                if not self._chat_is_authorized(chosen_binding, req_chat_id):
                    return False, f"unknown or unauthorized {req_platform} chat '{req_chat_id}'"
                target_chat = req_chat_id
            else:
                target_chat = self._latest_authorized_chat(chosen_binding)
        else:
            candidates = [
                (binding, runner, cid)
                for binding, runner in active_pairs
                if (cid := self._latest_authorized_chat(binding))
            ]
            if candidates:
                candidates.sort(key=lambda item: (item[0].last_inbound_at, item[0].updated_at), reverse=True)
                chosen_binding, chosen_runner, target_chat = candidates[0]

        if chosen_binding is None or chosen_runner is None or not target_chat:
            return False, f"no recent authorized IM chat recorded for {owner_desc}; have a user message it first"

        try:
            chosen_runner.enqueue_proactive(target_chat, body)
        except RuntimeError:
            return False, "im-hub event loop is not running"
        return True, f"queued proactive message to {chosen_binding.platform}:{target_chat}"

    def _probe_network(self) -> Any:
        try:
            return self._network_probe()
        except Exception:  # noqa: BLE001
            return None

    def _check_environment(self, *, wait_overshoot: float = 0.0) -> str | None:
        """Detect system sleep/wake jumps or network/proxy configuration changes."""
        mono_now = self._clock()
        wall_now = self._wall_clock()
        mono_delta = mono_now - self._last_mono
        wall_delta = wall_now - self._last_wall
        self._last_mono = mono_now
        self._last_wall = wall_now

        current_fp = self._probe_network()
        if abs(wall_delta - mono_delta) >= self._sleep_jump_seconds or wait_overshoot >= self._sleep_jump_seconds:
            self._last_net_fp = current_fp
            self._pending_net_fp = None
            return "system sleep/wake detected"

        if current_fp is None:
            return None
        if self._last_net_fp is None:
            self._last_net_fp = current_fp
            return None
        if current_fp == self._last_net_fp:
            self._pending_net_fp = None
            return None
        if current_fp != self._pending_net_fp:
            self._pending_net_fp = current_fp
            self._pending_net_since = mono_now
        if mono_now - self._pending_net_since < self._network_debounce_seconds:
            return None

        prev_fp = self._last_net_fp
        self._last_net_fp = current_fp
        self._pending_net_fp = None
        if isinstance(prev_fp, tuple) and isinstance(current_fp, tuple) and len(prev_fp) == 2 and len(current_fp) == 2:
            prev_proxies, prev_ip = prev_fp
            cur_proxies, cur_ip = current_fp
            if prev_proxies != cur_proxies and prev_ip != cur_ip:
                return "network route and proxy changed"
            if prev_proxies != cur_proxies:
                return "network proxy changed"
            if not prev_ip and cur_ip:
                return "network connectivity restored"
            if prev_ip and not cur_ip:
                return "network connectivity lost"
            return "network route changed"
        return "network configuration changed"

    async def run(self) -> None:
        await self.link.start()
        await self.link.wait_connected(timeout=3.0)
        self._last_mono = self._clock()
        self._last_wall = self._wall_clock()
        self._last_net_fp = self._probe_network()
        self._last_broker_connected = self.link.connected
        self._flush_status()
        wait_overshoot = 0.0
        try:
            while not self._stopped.is_set():
                try:
                    await self.sync_now()
                except Exception as error:  # noqa: BLE001 - transient store/IO error must not kill hub daemon
                    logger.exception("im-hub sync_now failed: %s", error)
                reason = self._check_environment(wait_overshoot=wait_overshoot)
                if reason is not None:
                    logger.info("im-hub environment change: %s", reason)
                    for runner in list(self._runners.values()):
                        runner.request_reconnect(reason)
                for runner in list(self._runners.values()):
                    runner.ensure_healthy()
                broker_up = self.link.connected
                now_mono = self._clock()
                if (
                    broker_up != self._last_broker_connected
                    or now_mono - self._last_status_flush >= STATUS_HEARTBEAT_SECONDS
                ):
                    self._last_broker_connected = broker_up
                    self._flush_status()
                wait_started = self._clock()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stopped.wait(), timeout=self._sync_interval)
                wait_overshoot = max(0.0, (self._clock() - wait_started) - self._sync_interval)
        finally:
            await self._stop_all()

    def stop(self) -> None:
        self._stopped.set()

    async def sync_now(self) -> None:
        """Hot-reconcile running channel adapters with ``bindings.json`` and ``bots.json``."""
        fp = (self.store.fingerprint(), self._bots_fingerprint())
        if fp == self._last_fp:
            return
        bindings = self.store.list_all()
        self._last_fp = fp
        desired: dict[str, ChannelBinding] = {}
        session_bots: dict[str, BotRecord] = {}
        for binding in bindings:
            if not binding.enabled:
                continue
            if binding.target_kind == TARGET_SESSION:
                if not binding.session_id:
                    continue
                desired[binding.binding_id] = binding
                continue
            bot = self._bot_lookup(binding.bot_id)
            if bot is None:
                continue
            desired[binding.binding_id] = binding
            if bot.session_id:
                session_bots[bot.session_id] = bot
        self._session_bots = session_bots
        # Stop removed, disabled, or credential-changed bindings.
        for bid in list(self._runners):
            runner = self._runners[bid]
            target = desired.get(bid)
            if target is None or _adapter_fingerprint(target) != runner.fingerprint:
                self._runners.pop(bid)
                await runner.stop()
                if target is None:
                    self._statuses.pop(bid, None)
            else:
                # Keep the runner's in-memory binding in sync with allowlist/policy/removal edits on disk.
                runner._binding = target
        # Start newly enabled bindings.
        for bid, binding in desired.items():
            if bid not in self._runners:
                runner = _ChannelRunner(
                    binding=binding,
                    store=self.store,
                    link=self.link,
                    bot_lookup=self._bot_lookup,
                    adapter_factory=self._adapter_factory,
                    on_status=self._update_binding_status,
                    default_send_back=lambda: default_im_send_back(self._config_file),
                    retry_backoff=self._retry_backoff,
                    stable_uptime=self._stable_uptime,
                    poll_timeout=self._poll_timeout,
                    send_wait_ready=self._send_wait_ready,
                    send_retry_delays=self._send_retry_delays,
                    clock=self._clock,
                )
                self._runners[bid] = runner
                runner.start()
        self._flush_status()

    async def _stop_all(self) -> None:
        for bid in list(self._runners):
            runner = self._runners.pop(bid)
            await runner.stop()
        self._statuses.clear()
        await self.link.close()
        self._flush_status(alive=False)

    def _update_binding_status(self, status: BindingRuntimeStatus) -> None:
        self._statuses[status.binding_id] = status
        self._flush_status()

    def _flush_status(self, *, alive: bool = True) -> None:
        self._last_status_flush = self._clock()
        snapshot = HubStatusSnapshot(
            pid=os.getpid() if alive else None,
            broker_connected=self.link.connected if alive else False,
            updated_at=time.time(),
            bindings=dict(self._statuses),
        )
        with contextlib.suppress(OSError):
            self.store.write_status(snapshot)


def _hub_broker_id(root: Path) -> str:
    return "im-hub-" + hashlib.sha1(str(root.resolve()).encode("utf-8")).hexdigest()[:8]


def hub_command(*, root: Path | None = None, turn_timeout: float | None = None) -> list[str]:
    """Return the argv that runs ``im-hub`` in the background."""
    args = ["hub", "run"]
    if root is not None:
        args.extend(["--root", str(root)])
    if turn_timeout is not None:
        args.extend(["--turn-timeout", str(turn_timeout)])
    return module_command("zettcode.im.cli", *args)


def ensure_hub_running(store: BindingsStore | None = None, *, timeout: float = 20.0) -> int:
    """Start the independent ``im-hub`` daemon if not already running and return its PID."""
    target = store or BindingsStore()
    worker = Worker(target.hub_dir)
    if worker.running():
        pid = worker.pid()
        if pid is not None:
            return pid
    return worker.start(hub_command(root=target.root), timeout=timeout)


def stop_hub(store: BindingsStore | None = None) -> str:
    """Stop the independent ``im-hub`` daemon."""
    target = store or BindingsStore()
    return Worker(target.hub_dir).stop()


def restart_hub(store: BindingsStore | None = None, *, timeout: float = 20.0) -> int:
    """Stop any running ``im-hub`` daemon, start a fresh one, and return its PID."""
    target = store or BindingsStore()
    worker = Worker(target.hub_dir)
    if worker.running():
        outcome = worker.stop()
        if worker.running():
            raise RuntimeError(f"existing im-hub did not stop: {outcome}")
    return ensure_hub_running(target, timeout=timeout)


def hub_running(store: BindingsStore | None = None) -> bool:
    """Return whether the independent ``im-hub`` daemon is currently alive."""
    target = store or BindingsStore()
    return Worker(target.hub_dir).running()


__all__ = [
    "BotOfflineError",
    "DEFAULT_TURN_TIMEOUT",
    "HubBrokerLink",
    "HubDeliveryError",
    "ImHub",
    "build_adapter",
    "ensure_hub_running",
    "hub_command",
    "hub_running",
    "parse_proactive_target",
    "restart_hub",
    "stop_hub",
]
