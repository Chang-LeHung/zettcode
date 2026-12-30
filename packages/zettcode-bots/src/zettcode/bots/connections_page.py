"""Interactive Bot external-IM connections panel (``/connect`` and ``/bot connect``)."""

from __future__ import annotations

import asyncio
import contextlib
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zettcode.im.adapter import (
    PLATFORM_DINGTALK,
    PLATFORM_DISCORD,
    PLATFORM_FEISHU,
    PLATFORM_META,
    PLATFORM_SLACK,
    PLATFORM_TELEGRAM,
    PLATFORM_WECOM,
    PLATFORM_WEIXIN,
    PLATFORMS,
)
from zettcode.im.bindings import (
    DM_POLICIES,
    POLICY_ALLOWLIST,
    POLICY_OPEN,
    POLICY_PAIRING,
    TARGET_BOT,
    TARGET_SESSION,
    BindingRuntimeStatus,
    BindingsStore,
    ChannelBinding,
    PendingPair,
    credential_account_key,
    make_binding_id,
)
from zettcode.im.dingtalk.adapter import verify_dingtalk_credentials
from zettcode.im.discord.adapter import discord_invite_url, verify_discord_token
from zettcode.im.feishu.adapter import DOMAIN_FEISHU, DOMAIN_LARK, verify_feishu_credentials
from zettcode.im.hub import ensure_hub_running, hub_running
from zettcode.im.slack.adapter import slack_manifest_url, verify_slack_tokens
from zettcode.im.telegram.adapter import verify_telegram_token
from zettcode.im.wecom.adapter import verify_wecom_credentials
from zettcode.im.weixin import qr as weixin_qr
from zettcode.im.weixin.adapter import WeChatQrSession
from zettcode.sdk.bots import BotRecord
from zettcode.tui import (
    ELLIPSIS,
    AnyEvent,
    Canvas,
    Constraints,
    Host,
    KeyEvent,
    MouseAction,
    MouseEvent,
    Rect,
    Size,
    Span,
    Style,
    TextArea,
    TextEvent,
    Widget,
    event_key,
)
from zettcode.tui.render import blend, display_width, truncate

from .panel import _paint_key_hints

__all__ = ["BotConnectionsPage"]

_POLICY_LABELS: dict[str, tuple[str, str]] = {
    POLICY_PAIRING: ("Pairing (recommended)", "Unknown DMs receive a 6-character code to approve here"),
    POLICY_ALLOWLIST: ("Allowlist only", "Only explicitly listed sender IDs may message this Bot"),
    POLICY_OPEN: ("Open to anyone", "Anyone who can message the bot can drive this Bot"),
}

_POLL_INTERVAL = 1.0
_QR_POLL_INTERVAL = 2.0


@dataclass(frozen=True, slots=True)
class _OverviewRow:
    kind: str  # "pair" | "platform"
    platform: str
    pair: PendingPair | None = None
    binding: ChannelBinding | None = None


def _format_age(timestamp: float) -> str:
    if timestamp <= 0:
        return ""
    elapsed = max(0, int(time.time() - timestamp))
    if elapsed < 60:
        return f"{elapsed}s ago"
    if elapsed < 3600:
        return f"{elapsed // 60}m ago"
    if elapsed < 86400:
        return f"{elapsed // 3600}h ago"
    return f"{elapsed // 86400}d ago"


def _mask_secret(secret: str) -> str:
    cleaned = secret.strip()
    if len(cleaned) <= 8:
        return "••••" if cleaned else ""
    return f"{cleaned[:4]}…{cleaned[-4:]}"


class BotConnectionsPage(Widget):
    """Multi-view bottom panel for binding a ZettCode Bot to WeChat, WeCom, Feishu, DingTalk, Telegram, Slack, and Discord."""

    def __init__(
        self,
        *,
        bot: BotRecord,
        store: BindingsStore,
        on_close: Callable[[], None],
        on_changed: Callable[[], None] | None = None,
        bot_online_checker: Callable[[], bool] | None = None,
        ensure_hub: Callable[[BindingsStore], int] = ensure_hub_running,
        hub_is_running: Callable[[BindingsStore], bool] = hub_running,
        open_url: Callable[[str], bool] = webbrowser.open,
        qr_session_factory: Callable[[], WeChatQrSession] = WeChatQrSession,
        verify_wecom: Callable[..., Any] = verify_wecom_credentials,
        verify_feishu: Callable[..., Any] = verify_feishu_credentials,
        verify_dingtalk: Callable[..., Any] = verify_dingtalk_credentials,
        verify_telegram: Callable[..., Any] = verify_telegram_token,
        verify_slack: Callable[..., Any] = verify_slack_tokens,
        verify_discord: Callable[..., Any] = verify_discord_token,
        config_file: Path | None = None,
        target_kind: str = TARGET_BOT,
        session_id: str = "",
    ) -> None:
        super().__init__()
        self._bot = bot
        self._store = store
        self._config_file = config_file
        self._target_kind = target_kind
        self._session_id = session_id or (bot.session_id or "")
        self._global_send_back = False
        self._on_close = on_close
        self._on_changed = on_changed
        self._bot_online_checker = bot_online_checker
        self._ensure_hub = ensure_hub
        self._hub_is_running = hub_is_running
        self._open_url = open_url
        self._qr_session_factory = qr_session_factory
        self._verify_wecom = verify_wecom
        self._verify_feishu = verify_feishu
        self._verify_dingtalk = verify_dingtalk
        self._verify_telegram = verify_telegram
        self._verify_slack = verify_slack
        self._verify_discord = verify_discord

        # Views: "overview" | "setup_weixin" | "setup_wecom" | "setup_feishu" | "setup_dingtalk"
        #      | "setup_telegram" | "setup_slack" | "setup_discord" | "policy" | "logs"
        self._view = "overview"
        self._selected_idx = 0
        self._overview_scroll = 0
        self._overview_follow_selection = True
        self._row_hitboxes: dict[int, int] = {}
        self._confirm_unbind_platform: str | None = None

        self._notice: str = ""
        self._notice_tone: str = "info"  # "info" | "ok" | "error"
        self._busy = False
        self._unmounted = False

        # Snapshot data refreshed from store.
        self._bindings_by_platform: dict[str, ChannelBinding] = {}
        self._runtime_by_id: dict[str, BindingRuntimeStatus] = {}
        self._hub_alive = False
        self._watch_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[object]] = set()
        self._last_stamps: tuple[tuple[int, int, int], tuple[int, int, int]] = ((-1, -1, -1), (-1, -1, -1))

        # Form inputs for platform setup & policy (never pre-populated with raw stored secrets).
        self._wecom_bot_id = TextArea(
            prompt="", placeholder="Bot ID from WeCom AI Bot (Long Connection)", max_height=1, on_submit=lambda _: False
        )
        self._wecom_secret = TextArea(
            prompt="", placeholder="Secret from WeCom AI Bot", max_height=1, on_submit=lambda _: False
        )
        self._feishu_app_id = TextArea(
            prompt="", placeholder="cli_… (App ID from Feishu / Lark Console)", max_height=1, on_submit=lambda _: False
        )
        self._feishu_app_secret = TextArea(
            prompt="", placeholder="App Secret from Feishu / Lark Console", max_height=1, on_submit=lambda _: False
        )
        self._dingtalk_client_id = TextArea(
            prompt="",
            placeholder="Client ID (AppKey) from DingTalk Open Platform",
            max_height=1,
            on_submit=lambda _: False,
        )
        self._dingtalk_client_secret = TextArea(
            prompt="",
            placeholder="Client Secret (AppSecret) from DingTalk Open Platform",
            max_height=1,
            on_submit=lambda _: False,
        )
        self._tg_token = TextArea(
            prompt="", placeholder="123456:ABC-DEF… from @BotFather", max_height=1, on_submit=lambda _: False
        )
        self._slack_app_token = TextArea(
            prompt="", placeholder="xapp-1-… (App-Level Token)", max_height=1, on_submit=lambda _: False
        )
        self._slack_bot_token = TextArea(
            prompt="", placeholder="xoxb-… (Bot User OAuth Token)", max_height=1, on_submit=lambda _: False
        )
        self._discord_token = TextArea(
            prompt="", placeholder="Bot Token from Discord Developer Portal", max_height=1, on_submit=lambda _: False
        )
        self._wx_verify = TextArea(
            prompt="", placeholder="Enter WeChat verification code", max_height=1, on_submit=lambda _: False
        )
        self._add_sender = TextArea(
            prompt="", placeholder="Sender user_id (Enter to add)", max_height=1, on_submit=lambda _: False
        )

        self._form_row = 0
        self._existing_creds: dict[str, Any] = {}
        self._group_mention_only = True
        self._reply_in_thread = True
        self._feishu_domain: str = DOMAIN_FEISHU
        self._discord_invite_url: str = ""

        # WeChat QR live state.
        self._qr_session: WeChatQrSession | None = None
        self._qr_task: asyncio.Task[None] | None = None
        self._qr_lines: tuple[str, ...] = ()
        self._qr_url: str = ""
        self._qr_status: str = "Requesting QR code…"
        self._qr_need_verify = False
        self._qr_verify_code: str | None = None

        # Policy & logs state.
        self._active_platform: str = PLATFORM_WEIXIN
        self._policy_row = 0
        self._policy_scroll = 0
        self._policy_follow_selection = True
        self._policy_adding_sender = False
        self._log_lines: list[str] = []
        self._log_scroll = 0

        self._fields: tuple[TextArea, ...] = (
            self._wecom_bot_id,
            self._wecom_secret,
            self._feishu_app_id,
            self._feishu_app_secret,
            self._dingtalk_client_id,
            self._dingtalk_client_secret,
            self._tg_token,
            self._slack_app_token,
            self._slack_bot_token,
            self._discord_token,
            self._wx_verify,
            self._add_sender,
        )
        self._hydrated = False
        self._reload_snapshot(force=True)
        self._hydrated = True

    # -- lifecycle ------------------------------------------------------------------------------------
    @property
    def focusable(self) -> bool:
        return self._active_editor() is None

    @property
    def children(self) -> tuple[Widget, ...]:
        return self._fields

    def _active_editor(self) -> TextArea | None:
        if self._view == "setup_wecom":
            if self._form_row == 0:
                return self._wecom_bot_id
            if self._form_row == 1:
                return self._wecom_secret
        if self._view == "setup_feishu":
            if self._form_row == 0:
                return self._feishu_app_id
            if self._form_row == 1:
                return self._feishu_app_secret
        if self._view == "setup_dingtalk":
            if self._form_row == 0:
                return self._dingtalk_client_id
            if self._form_row == 1:
                return self._dingtalk_client_secret
        if self._view == "setup_telegram" and self._form_row == 0:
            return self._tg_token
        if self._view == "setup_slack":
            if self._form_row == 0:
                return self._slack_app_token
            if self._form_row == 1:
                return self._slack_bot_token
        if self._view == "setup_discord" and self._form_row == 0:
            return self._discord_token
        if self._view == "setup_weixin" and self._qr_need_verify:
            return self._wx_verify
        if self._view == "policy" and self._policy_adding_sender:
            return self._add_sender
        return None

    def _sync_focus(self, host: Host | None = None) -> None:
        target = host if host is not None else self.app
        if target is None:
            return
        editor = self._active_editor()
        target.focus(editor if editor is not None else self)
        target.invalidate()

    def on_mount(self) -> None:
        if not self._hydrated:
            self._reload_snapshot(force=True)
            self._hydrated = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._watch_task = loop.create_task(self._watch_store())

    def on_unmount(self) -> None:
        self._unmounted = True
        self._hydrated = False
        if self._watch_task is not None:
            self._watch_task.cancel()
            self._watch_task = None
        self._stop_qr_session()
        for task in list(self._bg_tasks):
            task.cancel()
        self._bg_tasks.clear()

    def _spawn(self, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _watch_store(self) -> None:
        while not self._unmounted:
            await asyncio.sleep(_POLL_INTERVAL)
            if self._unmounted:
                return
            loaded = await asyncio.to_thread(self._fetch_snapshot, self._last_stamps, self._hub_alive, False)
            if loaded is not None and not self._unmounted:
                self._apply_snapshot(*loaded)
                if self._view == "logs":
                    self._reload_logs()
                self._repaint()

    def _fetch_snapshot(
        self,
        prev_stamps: tuple[tuple[int, int, int], tuple[int, int, int]],
        prev_alive: bool,
        force: bool,
    ) -> (
        tuple[
            tuple[tuple[int, int, int], tuple[int, int, int]],
            bool,
            dict[str, ChannelBinding],
            dict[str, BindingRuntimeStatus],
        ]
        | None
    ):
        stamps = (self._store.fingerprint(), self._store.status_fingerprint())
        alive = self._hub_is_running(self._store)
        if not force and stamps == prev_stamps and alive == prev_alive:
            return None
        items = self._store.list_for_bot(self._bot.bot_id)
        bindings = {item.platform: item for item in items}
        snap = self._store.read_status() if alive else None
        runtime = dict(snap.bindings) if snap is not None else {}
        return stamps, alive, bindings, runtime

    def _apply_snapshot(
        self,
        stamps: tuple[tuple[int, int, int], tuple[int, int, int]],
        alive: bool,
        bindings: dict[str, ChannelBinding],
        runtime: dict[str, BindingRuntimeStatus],
    ) -> None:
        self._last_stamps = stamps
        self._hub_alive = alive
        self._bindings_by_platform = bindings
        self._runtime_by_id = runtime

    def _reload_snapshot(self, *, force: bool) -> bool:
        from zettcode.im.bindings import default_im_send_back

        loaded = self._fetch_snapshot(self._last_stamps, self._hub_alive, force)
        if loaded is None:
            return False
        self._global_send_back = default_im_send_back(self._config_file)
        self._apply_snapshot(*loaded)
        return True

    def _repaint(self) -> None:
        self.invalidate()
        if self.app is not None:
            self.app.invalidate()

    def _set_notice(self, message: str, *, tone: str = "info") -> None:
        self._notice = message
        self._notice_tone = tone
        self._repaint()

    def _notify_changed(self) -> None:
        self._reload_snapshot(force=True)
        if self._on_changed is not None:
            with contextlib.suppress(Exception):
                self._on_changed()
        self._repaint()

    # -- overview rows --------------------------------------------------------------------------------
    def _overview_rows(self) -> list[_OverviewRow]:
        rows: list[_OverviewRow] = []
        now = time.time()
        for platform in PLATFORMS:
            binding = self._bindings_by_platform.get(platform)
            if binding is None:
                continue
            for pair in binding.active_pending_pairs(now):
                rows.append(_OverviewRow(kind="pair", platform=platform, pair=pair, binding=binding))
        for platform in PLATFORMS:
            rows.append(
                _OverviewRow(kind="platform", platform=platform, binding=self._bindings_by_platform.get(platform))
            )
        return rows

    def _selected_overview_row(self) -> _OverviewRow | None:
        rows = self._overview_rows()
        if not rows:
            return None
        self._selected_idx = max(0, min(self._selected_idx, len(rows) - 1))
        return rows[self._selected_idx]

    def _binding_state(self, binding: ChannelBinding | None) -> tuple[str, str]:
        """Return ``(state, error)`` for display."""
        if binding is None:
            return "unconfigured", ""
        if not binding.enabled:
            return "disabled", ""
        if not self._hub_alive:
            return "stopped", ""
        live = self._runtime_by_id.get(binding.binding_id)
        if live is None:
            return "connecting", ""
        return live.state, live.error

    # -- layout & measure -----------------------------------------------------------------------------
    def measure(self, constraints: Constraints) -> Size:
        w = constraints.max_width if constraints.max_width is not None else 92
        h = constraints.max_height if constraints.max_height is not None else 18
        return constraints.constrain(Size(max(44, w), max(12, h)))

    def _form_row_y(self, base_y: int, h: int) -> dict[str, int]:
        """Compute compact or spacious row y-coordinates so short panels never collide with the footer."""
        compact = h <= 14
        step = 1 if compact else 2
        first = base_y + (3 if compact else 4)
        return {
            "guide": base_y + 2,
            "r0": first,
            "r1": first + step,
            "r2": first + step * 2,
            "r3": first + step * 3,
            "extra": first + step * 2,
        }

    def layout(self, rect: Rect) -> None:
        super().layout(rect)
        for editor in self._fields:
            editor.layout(Rect(rect.x, rect.y, 0, 0))
        if rect.empty:
            return
        pad_x = 1 if rect.width < 56 else 2
        inner_x = rect.x + pad_x
        inner_w = max(12, rect.width - pad_x * 2)
        label_w = 18 if rect.width >= 64 else 14
        field_x = inner_x + label_w
        field_w = max(10, inner_w - label_w)
        bottom_limit = rect.y + rect.height - 2
        ys = self._form_row_y(rect.y, rect.height)

        if self._view == "setup_wecom":
            if ys["r0"] < bottom_limit:
                self._wecom_bot_id.layout(Rect(field_x, ys["r0"], field_w, 1))
            if ys["r1"] < bottom_limit:
                self._wecom_secret.layout(Rect(field_x, ys["r1"], field_w, 1))
        elif self._view == "setup_feishu":
            if ys["r0"] < bottom_limit:
                self._feishu_app_id.layout(Rect(field_x, ys["r0"], field_w, 1))
            if ys["r1"] < bottom_limit:
                self._feishu_app_secret.layout(Rect(field_x, ys["r1"], field_w, 1))
        elif self._view == "setup_dingtalk":
            if ys["r0"] < bottom_limit:
                self._dingtalk_client_id.layout(Rect(field_x, ys["r0"], field_w, 1))
            if ys["r1"] < bottom_limit:
                self._dingtalk_client_secret.layout(Rect(field_x, ys["r1"], field_w, 1))
        elif self._view == "setup_telegram" and ys["r0"] < bottom_limit:
            self._tg_token.layout(Rect(field_x, ys["r0"], field_w, 1))
        elif self._view == "setup_slack":
            if ys["r0"] < bottom_limit:
                self._slack_app_token.layout(Rect(field_x, ys["r0"], field_w, 1))
            if ys["r1"] < bottom_limit:
                self._slack_bot_token.layout(Rect(field_x, ys["r1"], field_w, 1))
        elif self._view == "setup_discord" and ys["r0"] < bottom_limit:
            self._discord_token.layout(Rect(field_x, ys["r0"], field_w, 1))
        elif self._view == "setup_weixin" and self._qr_need_verify and rect.height >= 6:
            self._wx_verify.layout(Rect(inner_x, max(rect.y + 3, rect.bottom - 3), inner_w, 1))
        elif self._view == "policy" and self._policy_adding_sender and rect.height >= 6:
            add_y = max(rect.y + 5, rect.bottom - 3)
            if add_y < rect.bottom - 1:
                self._add_sender.layout(Rect(inner_x + 2, add_y, max(10, inner_w - 4), 1))

    # -- view transitions -----------------------------------------------------------------------------
    def _enter_overview(self, host: Host | None = None) -> None:
        self._stop_qr_session()
        self._view = "overview"
        self._confirm_unbind_platform = None
        self._policy_adding_sender = False
        self._reload_snapshot(force=True)
        self.layout(self.rect)
        self._sync_focus(host)

    def _enter_setup(self, platform: str, host: Host) -> None:
        self._confirm_unbind_platform = None
        self._active_platform = platform
        self._notice = ""
        existing = self._bindings_by_platform.get(platform)
        self._existing_creds = dict(existing.credentials) if existing is not None else {}
        self._group_mention_only = existing.group_mention_only if existing is not None else True
        self._reply_in_thread = existing.reply_in_thread if existing is not None else True
        self._form_row = 0

        if platform == PLATFORM_WEIXIN:
            self._view = "setup_weixin"
            self._qr_need_verify = False
            self._qr_verify_code = None
            self._wx_verify.set_text("")
            self._start_qr_session()
        elif platform == PLATFORM_WECOM:
            self._view = "setup_wecom"
            self._wecom_bot_id.set_text("")
            self._wecom_secret.set_text("")
            old_bid = str(self._existing_creds.get("bot_id", "") or "")
            old_sec = str(self._existing_creds.get("secret", "") or "")
            self._wecom_bot_id.placeholder = (
                f"Saved ({old_bid}) — leave blank to keep" if old_bid else "Bot ID from WeCom AI Bot (Long Connection)"
            )
            self._wecom_secret.placeholder = (
                f"Saved ({_mask_secret(old_sec)}) — leave blank to keep" if old_sec else "Secret from WeCom AI Bot"
            )
        elif platform == PLATFORM_FEISHU:
            self._view = "setup_feishu"
            self._feishu_app_id.set_text("")
            self._feishu_app_secret.set_text("")
            old_aid = str(self._existing_creds.get("app_id", "") or "")
            old_sec = str(self._existing_creds.get("app_secret", "") or "")
            self._feishu_domain = str(self._existing_creds.get("domain", DOMAIN_FEISHU) or DOMAIN_FEISHU)
            if self._feishu_domain not in (DOMAIN_FEISHU, DOMAIN_LARK):
                self._feishu_domain = DOMAIN_FEISHU
            self._feishu_app_id.placeholder = (
                f"Saved ({old_aid}) — leave blank to keep" if old_aid else "cli_… (App ID from Feishu / Lark Console)"
            )
            self._feishu_app_secret.placeholder = (
                f"Saved ({_mask_secret(old_sec)}) — leave blank to keep"
                if old_sec
                else "App Secret from Feishu / Lark Console"
            )
        elif platform == PLATFORM_DINGTALK:
            self._view = "setup_dingtalk"
            self._dingtalk_client_id.set_text("")
            self._dingtalk_client_secret.set_text("")
            old_cid = str(self._existing_creds.get("client_id", "") or "")
            old_sec = str(self._existing_creds.get("client_secret", "") or "")
            self._dingtalk_client_id.placeholder = (
                f"Saved ({old_cid}) — leave blank to keep"
                if old_cid
                else "Client ID (AppKey) from DingTalk Open Platform"
            )
            self._dingtalk_client_secret.placeholder = (
                f"Saved ({_mask_secret(old_sec)}) — leave blank to keep"
                if old_sec
                else "Client Secret (AppSecret) from DingTalk Open Platform"
            )
        elif platform == PLATFORM_TELEGRAM:
            self._view = "setup_telegram"
            self._tg_token.set_text("")
            old_tok = str(self._existing_creds.get("bot_token", "") or "")
            self._tg_token.placeholder = (
                f"Saved ({_mask_secret(old_tok)}) — leave blank to keep"
                if old_tok
                else "123456:ABC-DEF… from @BotFather"
            )
        elif platform == PLATFORM_SLACK:
            self._view = "setup_slack"
            self._slack_app_token.set_text("")
            self._slack_bot_token.set_text("")
            old_app = str(self._existing_creds.get("app_token", "") or "")
            old_bot = str(self._existing_creds.get("bot_token", "") or "")
            self._slack_app_token.placeholder = (
                f"Saved ({_mask_secret(old_app)}) — leave blank to keep" if old_app else "xapp-1-… (App-Level Token)"
            )
            self._slack_bot_token.placeholder = (
                f"Saved ({_mask_secret(old_bot)}) — leave blank to keep" if old_bot else "xoxb-… (Bot User OAuth Token)"
            )
        elif platform == PLATFORM_DISCORD:
            self._view = "setup_discord"
            self._discord_token.set_text("")
            old_tok = str(self._existing_creds.get("bot_token", "") or "")
            bot_uid = str(self._existing_creds.get("bot_user_id", "") or "")
            self._discord_token.placeholder = (
                f"Saved ({_mask_secret(old_tok)}) — leave blank to keep"
                if old_tok
                else "Bot Token from Discord Developer Portal"
            )
            self._discord_invite_url = discord_invite_url(bot_uid) if bot_uid else ""
        self.layout(self.rect)
        self._sync_focus(host)

    def _enter_policy(self, platform: str, host: Host) -> None:
        if platform not in self._bindings_by_platform:
            self._set_notice("Configure this platform first before editing policy", tone="info")
            return
        self._active_platform = platform
        self._view = "policy"
        self._policy_row = 0
        self._policy_scroll = 0
        self._policy_adding_sender = False
        self._add_sender.set_text("")
        self._notice = ""
        self.layout(self.rect)
        self._sync_focus(host)

    def _enter_logs(self, platform: str, host: Host) -> None:
        if platform not in self._bindings_by_platform:
            self._set_notice("No logs yet: configure this platform first", tone="info")
            return
        self._active_platform = platform
        self._view = "logs"
        self._notice = ""
        self._reload_logs()
        self._log_scroll = max(0, len(self._log_lines) - 10)
        self.layout(self.rect)
        self._sync_focus(host)

    def _reload_logs(self) -> None:
        binding_id = make_binding_id(self._bot.bot_id, self._active_platform)
        self._log_lines = self._store.tail_log(binding_id, lines=200)

    # -- WeChat QR async session ----------------------------------------------------------------------
    def _stop_qr_session(self) -> None:
        task, self._qr_task = self._qr_task, None
        if task is not None:
            task.cancel()
        session, self._qr_session = self._qr_session, None
        if session is not None:
            self._spawn(session.aclose())
        self._qr_lines = ()
        self._qr_url = ""
        self._qr_need_verify = False
        self._qr_verify_code = None

    def _start_qr_session(self) -> None:
        self._stop_qr_session()
        self._qr_status = "Requesting WeChat QR code…"
        self._repaint()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._qr_task = loop.create_task(self._run_qr_flow())

    async def _run_qr_flow(self) -> None:
        session = self._qr_session_factory()
        self._qr_session = session
        try:
            content, url = await session.start()
            if self._unmounted or self._view != "setup_weixin":
                return
            self._qr_url = url
            try:
                self._qr_lines = tuple(weixin_qr.render(content).splitlines())
            except ValueError:
                self._qr_lines = ()
            self._qr_status = "Waiting for scan with WeChat…"
            self._repaint()
            deadline = time.monotonic() + 300.0
            while not self._unmounted and self._view == "setup_weixin" and time.monotonic() < deadline:
                # Consume any submitted verification code once so a wrong code is never resent on every poll.
                verify_now, self._qr_verify_code = self._qr_verify_code, None
                poll = await session.poll(verify_code=verify_now)
                if self._unmounted or self._view != "setup_weixin":
                    return
                if poll.status == "connected":
                    creds = dict(poll.credentials or {})
                    if poll.handshake:
                        creds["handshake"] = poll.handshake
                    acct_key = credential_account_key(PLATFORM_WEIXIN, creds)
                    conflict = (
                        await asyncio.to_thread(
                            self._store.find_conflicting_account,
                            PLATFORM_WEIXIN,
                            acct_key,
                            exclude_bot_id=self._bot.bot_id,
                        )
                        if acct_key
                        else None
                    )
                    _, hub_err = await self._save_binding_and_start(
                        PLATFORM_WEIXIN,
                        account_name="WeChat",
                        credentials=creds,
                        group_mention_only=True,
                        reply_in_thread=True,
                        reset_runtime=True,
                    )
                    if hub_err:
                        self._set_notice(f"WeChat saved, but im-hub failed to start: {hub_err}", tone="error")
                    elif conflict is not None:
                        self._set_notice(
                            f"WeChat connected (warning: same account is also bound to Bot '{conflict.bot_id}')",
                            tone="error",
                        )
                    else:
                        self._set_notice("WeChat connected and linked to this Bot", tone="ok")
                    if self._view == "setup_weixin":
                        self._enter_overview()
                    return
                if poll.status == "scanned":
                    self._qr_status = poll.message or "Scanned — confirm on your phone"
                    self._repaint()
                elif poll.status == "verify_required":
                    self._qr_need_verify = True
                    self._qr_status = poll.message or "Enter verification code below"
                    self.layout(self.rect)
                    self._sync_focus()
                elif poll.status in ("expired", "failed"):
                    self._qr_status = poll.message or f"Login {poll.status}; press r to refresh"
                    self._repaint()
                    return
                await asyncio.sleep(_QR_POLL_INTERVAL)
            if not self._unmounted and self._view == "setup_weixin":
                self._qr_status = "QR code timed out; press r to refresh"
                self._repaint()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            if not self._unmounted and self._view == "setup_weixin":
                self._qr_status = f"Could not start WeChat QR login: {error}"
                self._repaint()
        finally:
            if self._qr_session is session:
                self._qr_session = None
            with contextlib.suppress(Exception):
                await session.aclose()

    # -- persistence & hub control --------------------------------------------------------------------
    async def _save_binding_and_start(
        self,
        platform: str,
        *,
        account_name: str,
        credentials: dict[str, Any],
        group_mention_only: bool,
        reply_in_thread: bool,
        reset_runtime: bool = False,
    ) -> tuple[ChannelBinding, str | None]:
        binding = ChannelBinding(
            binding_id=make_binding_id(self._bot.bot_id, platform),
            bot_id=self._bot.bot_id,
            platform=platform,
            target_kind=self._target_kind,
            session_id=self._session_id if self._target_kind == TARGET_SESSION else "",
            target_name=self._bot.name if self._target_kind == TARGET_SESSION else "",
            enabled=True,
            account_name=account_name,
            credentials=credentials,
            dm_policy=POLICY_PAIRING,
            group_mention_only=group_mention_only,
            reply_in_thread=reply_in_thread,
        )
        # Preserve concurrent allowlist / dm_policy / pending_pairs updates made on disk while verifying.
        saved = await asyncio.to_thread(self._store.upsert, binding, reset_runtime=reset_runtime, preserve_auth=True)
        hub_error: str | None = None
        try:
            await asyncio.to_thread(self._ensure_hub, self._store)
        except Exception as error:  # noqa: BLE001
            hub_error = str(error) or type(error).__name__
        self._notify_changed()
        return saved, hub_error

    def _submit_setup(self, host: Host) -> None:
        if self._busy:
            self._set_notice("Verification still in progress…", tone="info")
            return
        group_mention = self._group_mention_only
        reply_thread = self._reply_in_thread
        feishu_domain = self._feishu_domain
        if self._view == "setup_wecom":
            bot_id = self._wecom_bot_id.text.strip() or str(self._existing_creds.get("bot_id", "") or "")
            secret = self._wecom_secret.text.strip() or str(self._existing_creds.get("secret", "") or "")
            if not bot_id or not secret:
                self._set_notice("Both Bot ID and Secret from WeCom AI Bot are required", tone="error")
                return
            old_bid = str(self._existing_creds.get("bot_id", "") or "")
            self._busy = True
            self._set_notice("Verifying WeCom long-connection credentials…", tone="info")
            self._spawn(
                self._verify_and_save_wecom(bot_id, secret, host, group_mention=group_mention, old_bot_id=old_bid)
            )
        elif self._view == "setup_feishu":
            app_id = self._feishu_app_id.text.strip() or str(self._existing_creds.get("app_id", "") or "")
            app_secret = self._feishu_app_secret.text.strip() or str(self._existing_creds.get("app_secret", "") or "")
            if not app_id or not app_secret:
                self._set_notice("Both App ID (cli_...) and App Secret are required", tone="error")
                return
            old_aid = str(self._existing_creds.get("app_id", "") or "")
            self._busy = True
            self._set_notice("Verifying Feishu / Lark WebSocket credentials…", tone="info")
            self._spawn(
                self._verify_and_save_feishu(
                    app_id,
                    app_secret,
                    host,
                    domain=feishu_domain,
                    group_mention=group_mention,
                    old_app_id=old_aid,
                )
            )
        elif self._view == "setup_dingtalk":
            client_id = self._dingtalk_client_id.text.strip() or str(self._existing_creds.get("client_id", "") or "")
            client_secret = self._dingtalk_client_secret.text.strip() or str(
                self._existing_creds.get("client_secret", "") or ""
            )
            if not client_id or not client_secret:
                self._set_notice("Both Client ID (AppKey) and Client Secret (AppSecret) are required", tone="error")
                return
            old_cid = str(self._existing_creds.get("client_id", "") or "")
            self._busy = True
            self._set_notice("Verifying DingTalk Stream Mode credentials…", tone="info")
            self._spawn(
                self._verify_and_save_dingtalk(
                    client_id,
                    client_secret,
                    host,
                    group_mention=group_mention,
                    old_client_id=old_cid,
                )
            )
        elif self._view == "setup_telegram":
            token = self._tg_token.text.strip() or str(self._existing_creds.get("bot_token", "") or "")
            if not token:
                self._set_notice("Paste your Telegram Bot Token from @BotFather", tone="error")
                return
            old_bot_id = str(self._existing_creds.get("bot_id", "") or "")
            self._busy = True
            self._set_notice("Verifying Telegram bot token…", tone="info")
            self._spawn(self._verify_and_save_telegram(token, host, group_mention=group_mention, old_bot_id=old_bot_id))
        elif self._view == "setup_slack":
            app_tok = self._slack_app_token.text.strip() or str(self._existing_creds.get("app_token", "") or "")
            bot_tok = self._slack_bot_token.text.strip() or str(self._existing_creds.get("bot_token", "") or "")
            if not app_tok or not bot_tok:
                self._set_notice("Both App Token (xapp-...) and Bot Token (xoxb-...) are required", tone="error")
                return
            old_uid = str(self._existing_creds.get("bot_user_id", "") or "")
            self._busy = True
            self._set_notice("Verifying Slack Socket Mode tokens…", tone="info")
            self._spawn(
                self._verify_and_save_slack(
                    app_tok,
                    bot_tok,
                    host,
                    group_mention=group_mention,
                    reply_thread=reply_thread,
                    old_bot_uid=old_uid,
                )
            )
        elif self._view == "setup_discord":
            token = self._discord_token.text.strip() or str(self._existing_creds.get("bot_token", "") or "")
            if not token:
                self._set_notice("Paste your Discord Bot Token", tone="error")
                return
            old_uid = str(self._existing_creds.get("bot_user_id", "") or "")
            self._busy = True
            self._set_notice("Verifying Discord Bot Token…", tone="info")
            self._spawn(self._verify_and_save_discord(token, host, group_mention=group_mention, old_bot_uid=old_uid))

    async def _verify_and_save_wecom(
        self,
        bot_id: str,
        secret: str,
        host: Host,
        *,
        group_mention: bool = True,
        old_bot_id: str = "",
    ) -> None:
        try:
            info = await self._verify_wecom(bot_id, secret)
            if self._unmounted:
                return
            switched_bot = bool(old_bot_id and info.bot_id and old_bot_id != info.bot_id)
            _, hub_err = await self._save_binding_and_start(
                PLATFORM_WECOM,
                account_name=info.handle,
                credentials={"bot_id": info.bot_id, "secret": secret},
                group_mention_only=group_mention,
                reply_in_thread=True,
                reset_runtime=switched_bot,
            )
            if hub_err:
                self._set_notice(f"WeCom saved ({info.handle}), but im-hub failed: {hub_err}", tone="error")
            else:
                self._set_notice(f"WeCom AI Bot connected: {info.handle}", tone="ok")
            if self._view == "setup_wecom":
                self._enter_overview(host)
        except Exception as error:  # noqa: BLE001
            if not self._unmounted:
                self._set_notice(str(error), tone="error")
        finally:
            self._busy = False
            self._repaint()

    async def _verify_and_save_feishu(
        self,
        app_id: str,
        app_secret: str,
        host: Host,
        *,
        domain: str = DOMAIN_FEISHU,
        group_mention: bool = True,
        old_app_id: str = "",
    ) -> None:
        try:
            info = await self._verify_feishu(app_id, app_secret, domain=domain)
            if self._unmounted:
                return
            switched_app = bool(old_app_id and info.app_id and old_app_id != info.app_id)
            _, hub_err = await self._save_binding_and_start(
                PLATFORM_FEISHU,
                account_name=info.handle,
                credentials={
                    "app_id": info.app_id,
                    "app_secret": app_secret,
                    "domain": info.domain,
                    "bot_open_id": info.bot_open_id,
                    "bot_name": info.bot_name,
                },
                group_mention_only=group_mention,
                reply_in_thread=True,
                reset_runtime=switched_app,
            )
            if hub_err:
                self._set_notice(f"Feishu saved ({info.handle}), but im-hub failed: {hub_err}", tone="error")
            else:
                self._set_notice(f"Feishu / Lark connected: {info.handle}", tone="ok")
            if self._view == "setup_feishu":
                self._enter_overview(host)
        except Exception as error:  # noqa: BLE001
            if not self._unmounted:
                self._set_notice(str(error), tone="error")
        finally:
            self._busy = False
            self._repaint()

    async def _verify_and_save_dingtalk(
        self,
        client_id: str,
        client_secret: str,
        host: Host,
        *,
        group_mention: bool = True,
        old_client_id: str = "",
    ) -> None:
        try:
            info = await self._verify_dingtalk(client_id, client_secret)
            if self._unmounted:
                return
            switched_app = bool(old_client_id and info.client_id and old_client_id != info.client_id)
            _, hub_err = await self._save_binding_and_start(
                PLATFORM_DINGTALK,
                account_name=info.handle,
                credentials={"client_id": info.client_id, "client_secret": client_secret},
                group_mention_only=group_mention,
                reply_in_thread=True,
                reset_runtime=switched_app,
            )
            if hub_err:
                self._set_notice(f"DingTalk saved ({info.handle}), but im-hub failed: {hub_err}", tone="error")
            else:
                self._set_notice(f"DingTalk Bot connected: {info.handle}", tone="ok")
            if self._view == "setup_dingtalk":
                self._enter_overview(host)
        except Exception as error:  # noqa: BLE001
            if not self._unmounted:
                self._set_notice(str(error), tone="error")
        finally:
            self._busy = False
            self._repaint()

    async def _verify_and_save_telegram(
        self,
        token: str,
        host: Host,
        *,
        group_mention: bool = True,
        old_bot_id: str = "",
    ) -> None:
        try:
            info = await self._verify_telegram(token)
            if self._unmounted:
                return
            switched_bot = bool(old_bot_id and info.bot_id and old_bot_id != info.bot_id)
            _, hub_err = await self._save_binding_and_start(
                PLATFORM_TELEGRAM,
                account_name=info.handle,
                credentials={"bot_token": token, "bot_id": info.bot_id, "bot_username": info.username},
                group_mention_only=group_mention,
                reply_in_thread=True,
                reset_runtime=switched_bot,
            )
            if hub_err:
                self._set_notice(f"Telegram saved ({info.handle}), but im-hub failed: {hub_err}", tone="error")
            else:
                link_hint = f" ({info.link})" if info.link else ""
                self._set_notice(f"Telegram connected: {info.handle}{link_hint}", tone="ok")
            if self._view == "setup_telegram":
                self._enter_overview(host)
        except Exception as error:  # noqa: BLE001
            if not self._unmounted:
                self._set_notice(str(error), tone="error")
        finally:
            self._busy = False
            self._repaint()

    async def _verify_and_save_slack(
        self,
        app_tok: str,
        bot_tok: str,
        host: Host,
        *,
        group_mention: bool = True,
        reply_thread: bool = True,
        old_bot_uid: str = "",
    ) -> None:
        try:
            info = await self._verify_slack(app_tok, bot_tok)
            if self._unmounted:
                return
            switched_bot = bool(old_bot_uid and info.bot_user_id and old_bot_uid != info.bot_user_id)
            _, hub_err = await self._save_binding_and_start(
                PLATFORM_SLACK,
                account_name=info.handle,
                credentials={
                    "app_token": app_tok,
                    "bot_token": bot_tok,
                    "bot_user_id": info.bot_user_id,
                    "bot_id": info.bot_id,
                    "team": info.team,
                },
                group_mention_only=group_mention,
                reply_in_thread=reply_thread,
                reset_runtime=switched_bot,
            )
            if hub_err:
                self._set_notice(f"Slack saved ({info.handle}), but im-hub failed: {hub_err}", tone="error")
            else:
                self._set_notice(f"Slack Socket Mode connected: {info.handle}", tone="ok")
            if self._view == "setup_slack":
                self._enter_overview(host)
        except Exception as error:  # noqa: BLE001
            if not self._unmounted:
                self._set_notice(str(error), tone="error")
        finally:
            self._busy = False
            self._repaint()

    async def _verify_and_save_discord(
        self,
        token: str,
        host: Host,
        *,
        group_mention: bool = True,
        old_bot_uid: str = "",
    ) -> None:
        try:
            info = await self._verify_discord(token)
            if self._unmounted:
                return
            self._discord_invite_url = info.invite_url
            switched_bot = bool(old_bot_uid and info.bot_id and old_bot_uid != info.bot_id)
            _, hub_err = await self._save_binding_and_start(
                PLATFORM_DISCORD,
                account_name=info.handle,
                credentials={"bot_token": token, "bot_user_id": info.bot_id, "username": info.username},
                group_mention_only=group_mention,
                reply_in_thread=True,
                reset_runtime=switched_bot,
            )
            if hub_err:
                self._set_notice(f"Discord saved ({info.handle}), but im-hub failed: {hub_err}", tone="error")
            else:
                self._set_notice(
                    f"Discord connected: {info.handle} (open Invite URL if not in your server yet)", tone="ok"
                )
            if self._view == "setup_discord":
                self._enter_overview(host)
        except Exception as error:  # noqa: BLE001
            if not self._unmounted:
                self._set_notice(str(error), tone="error")
        finally:
            self._busy = False
            self._repaint()

    async def _toggle_binding_enabled(self, binding_id: str, platform: str, next_enabled: bool) -> None:
        try:
            await asyncio.to_thread(self._store.set_enabled, binding_id, next_enabled)
            hub_err: str | None = None
            if next_enabled:
                try:
                    await asyncio.to_thread(self._ensure_hub, self._store)
                except Exception as error:  # noqa: BLE001
                    hub_err = str(error) or type(error).__name__
            if self._unmounted:
                return
            label = PLATFORM_META[platform].title
            if hub_err:
                self._set_notice(f"{label} enabled, but im-hub failed to start: {hub_err}", tone="error")
            else:
                self._set_notice(f"{label} {'started' if next_enabled else 'paused'}", tone="ok")
            self._notify_changed()
        except Exception as error:  # noqa: BLE001
            if not self._unmounted:
                self._set_notice(str(error), tone="error")

    async def _restart_hub_bg(self) -> None:
        try:
            pid = await asyncio.to_thread(self._ensure_hub, self._store)
            if not self._unmounted:
                self._set_notice(f"IM Hub is running (pid {pid})", tone="ok")
                self._notify_changed()
        except Exception as error:  # noqa: BLE001
            if not self._unmounted:
                self._set_notice(f"Could not start IM Hub: {error}", tone="error")

    # -- event handling -------------------------------------------------------------------------------
    def capture_event(self, event: AnyEvent, host: Host) -> bool:
        """Intercept modal navigation & submit keys even while a child ``TextArea`` holds focus."""
        if isinstance(event, MouseEvent) and event.action == MouseAction.DOWN and event.button == 0:
            self._sync_form_row_from_mouse(event)
            return False
        if not isinstance(event, (KeyEvent, TextEvent)):
            return False
        key = event_key(event)
        if self._view == "setup_weixin" and self._qr_need_verify:
            if key in ("escape", "enter"):
                return self._handle_weixin_key(key, event, host)
            return False
        if self._view in (
            "setup_wecom",
            "setup_feishu",
            "setup_dingtalk",
            "setup_telegram",
            "setup_slack",
            "setup_discord",
        ):
            if key in ("escape", "tab", "backtab", "up", "down", "enter", "ctrl_s", "ctrl_o"):
                return self._handle_form_key(key, event, host)
            return False
        if self._view == "policy" and self._policy_adding_sender:
            if key in ("escape", "enter"):
                return self._handle_policy_key(key, event, host)
            return False
        return False

    def _sync_form_row_from_mouse(self, event: MouseEvent) -> None:
        if self._view == "setup_wecom":
            if not self._wecom_bot_id.rect.empty and self._wecom_bot_id.rect.contains(event.x, event.y):
                self._form_row = 0
            elif not self._wecom_secret.rect.empty and self._wecom_secret.rect.contains(event.x, event.y):
                self._form_row = 1
        elif self._view == "setup_feishu":
            if not self._feishu_app_id.rect.empty and self._feishu_app_id.rect.contains(event.x, event.y):
                self._form_row = 0
            elif not self._feishu_app_secret.rect.empty and self._feishu_app_secret.rect.contains(event.x, event.y):
                self._form_row = 1
        elif self._view == "setup_dingtalk":
            if not self._dingtalk_client_id.rect.empty and self._dingtalk_client_id.rect.contains(event.x, event.y):
                self._form_row = 0
            elif not self._dingtalk_client_secret.rect.empty and self._dingtalk_client_secret.rect.contains(
                event.x, event.y
            ):
                self._form_row = 1
        elif self._view == "setup_slack":
            if not self._slack_app_token.rect.empty and self._slack_app_token.rect.contains(event.x, event.y):
                self._form_row = 0
            elif not self._slack_bot_token.rect.empty and self._slack_bot_token.rect.contains(event.x, event.y):
                self._form_row = 1
        elif self._view == "setup_telegram":
            if not self._tg_token.rect.empty and self._tg_token.rect.contains(event.x, event.y):
                self._form_row = 0
        elif self._view == "setup_discord":
            if not self._discord_token.rect.empty and self._discord_token.rect.contains(event.x, event.y):
                self._form_row = 0

    def handle(self, event: AnyEvent, host: Host) -> bool:
        if isinstance(event, MouseEvent):
            return self._handle_mouse(event, host)
        if not isinstance(event, (KeyEvent, TextEvent)):
            return False
        key = event_key(event)
        if self._view == "overview":
            return self._handle_overview_key(key, host)
        if self._view == "setup_weixin":
            return self._handle_weixin_key(key, event, host)
        if self._view in (
            "setup_wecom",
            "setup_feishu",
            "setup_dingtalk",
            "setup_telegram",
            "setup_slack",
            "setup_discord",
        ):
            return self._handle_form_key(key, event, host)
        if self._view == "policy":
            return self._handle_policy_key(key, event, host)
        if self._view == "logs":
            return self._handle_logs_key(key, host)
        return False

    def _handle_mouse(self, event: MouseEvent, host: Host) -> bool:
        if not self.rect.contains(event.x, event.y):
            return False
        if self._view == "logs":
            if event.action == MouseAction.SCROLL_UP:
                self._log_scroll = max(0, self._log_scroll - 3)
                host.invalidate()
                return True
            if event.action == MouseAction.SCROLL_DOWN:
                self._log_scroll = min(max(0, len(self._log_lines) - 1), self._log_scroll + 3)
                host.invalidate()
                return True
            return False
        if self._view == "overview":
            if event.action == MouseAction.SCROLL_UP:
                self._overview_follow_selection = False
                self._overview_scroll = max(0, self._overview_scroll - 2)
                host.invalidate()
                return True
            if event.action == MouseAction.SCROLL_DOWN:
                self._overview_follow_selection = False
                self._overview_scroll += 2
                host.invalidate()
                return True
            if event.action == MouseAction.DOWN and event.button == 0:
                hit = self._row_hitboxes.get(event.y)
                if hit is not None:
                    if hit == self._selected_idx:
                        return self._activate_overview_selection(host)
                    self._selected_idx = hit
                    self._overview_follow_selection = True
                    self._confirm_unbind_platform = None
                    host.invalidate()
                    return True
            return False
        if self._view == "policy":
            if event.action == MouseAction.SCROLL_UP:
                self._policy_follow_selection = False
                self._policy_scroll = max(0, self._policy_scroll - 2)
                host.invalidate()
                return True
            if event.action == MouseAction.SCROLL_DOWN:
                self._policy_follow_selection = False
                self._policy_scroll += 2
                host.invalidate()
                return True
            return False
        if (
            self._view
            in ("setup_wecom", "setup_feishu", "setup_dingtalk", "setup_telegram", "setup_slack", "setup_discord")
            and event.action == MouseAction.DOWN
        ):
            self._sync_form_row_from_mouse(event)
            self._sync_focus(host)
            return True
        return False

    def _handle_overview_key(self, key: str | None, host: Host) -> bool:
        rows = self._overview_rows()
        if key == "escape":
            if self._confirm_unbind_platform is not None:
                self._confirm_unbind_platform = None
                self._notice = ""
                host.invalidate()
                return True
            self._on_close()
            return True
        if key in ("up", "k") and rows:
            self._selected_idx = (self._selected_idx - 1) % len(rows)
            self._overview_follow_selection = True
            self._confirm_unbind_platform = None
            host.invalidate()
            return True
        if key in ("down", "j") and rows:
            self._selected_idx = (self._selected_idx + 1) % len(rows)
            self._overview_follow_selection = True
            self._confirm_unbind_platform = None
            host.invalidate()
            return True
        if key in ("enter", "space"):
            return self._activate_overview_selection(host)
        if key == "h":
            self._set_notice("Starting IM Hub…", tone="info")
            self._spawn(self._restart_hub_bg())
            return True

        sel = self._selected_overview_row()
        if sel is None:
            return False

        if sel.kind == "pair" and sel.pair is not None:
            if key in ("x", "d", "delete"):
                self._store.reject_pairing_code(sel.pair.code, bot_id=self._bot.bot_id)
                self._set_notice(f"Rejected pairing request {sel.pair.code}", tone="info")
                self._notify_changed()
                return True
            return False

        # Platform row actions.
        if key == "s" and sel.binding is not None:
            next_enabled = not sel.binding.enabled
            self._spawn(self._toggle_binding_enabled(sel.binding.binding_id, sel.platform, next_enabled))
            return True
        if key == "p" and sel.binding is not None:
            self._enter_policy(sel.platform, host)
            return True
        if key == "l" and sel.binding is not None:
            self._enter_logs(sel.platform, host)
            return True
        if key == "u" and sel.binding is not None:
            if self._confirm_unbind_platform == sel.platform:
                self._store.delete(sel.binding.binding_id)
                self._confirm_unbind_platform = None
                self._set_notice(f"Unbound {PLATFORM_META[sel.platform].title} from {self._bot.name}", tone="info")
                self._notify_changed()
            else:
                self._confirm_unbind_platform = sel.platform
                self._set_notice(
                    f"Press u again to unbind {PLATFORM_META[sel.platform].title} (Esc to cancel)",
                    tone="error",
                )
            return True
        if key == "r":
            self._reload_snapshot(force=True)
            host.invalidate()
            return True
        return False

    def _activate_overview_selection(self, host: Host) -> bool:
        sel = self._selected_overview_row()
        if sel is None:
            return False
        if sel.kind == "pair" and sel.pair is not None:
            approved = self._store.approve_pairing_code(sel.pair.code, bot_id=self._bot.bot_id)
            if approved is not None:
                _, sender = approved
                who = f"{sender.user_name} ({sender.user_id})" if sender.user_name else sender.user_id
                self._set_notice(f"Approved {who} on {PLATFORM_META[sel.platform].title}", tone="ok")
                self._notify_changed()
            return True
        self._enter_setup(sel.platform, host)
        return True

    def _handle_weixin_key(self, key: str | None, event: AnyEvent, host: Host) -> bool:
        if key == "escape":
            self._enter_overview(host)
            return True
        if self._qr_need_verify:
            if key == "enter":
                code = self._wx_verify.text.strip()
                if code:
                    self._qr_verify_code = code
                    self._qr_need_verify = False
                    self._wx_verify.set_text("")
                    self._qr_status = "Submitting verification code…"
                    self.layout(self.rect)
                    self._sync_focus(host)
                return True
            if self._wx_verify.handle(event, host):
                return True
        if key == "r":
            self._start_qr_session()
            return True
        return False

    def _handle_form_key(self, key: str | None, event: AnyEvent, host: Host) -> bool:
        if key == "escape":
            self._enter_overview(host)
            return True
        if key == "ctrl_s":
            self._submit_setup(host)
            return True

        if self._view in ("setup_slack", "setup_feishu"):
            max_row = 3
        elif self._view in ("setup_wecom", "setup_dingtalk"):
            max_row = 2
        else:
            max_row = 1
        editor = self._active_editor()

        if key == "tab":
            self._form_row = (self._form_row + 1) % (max_row + 1)
            self._sync_focus(host)
            return True
        if key == "backtab":
            self._form_row = (self._form_row - 1) % (max_row + 1)
            self._sync_focus(host)
            return True
        if key == "down":
            self._form_row = min(max_row, self._form_row + 1)
            self._sync_focus(host)
            return True
        if key == "up":
            self._form_row = max(0, self._form_row - 1)
            self._sync_focus(host)
            return True
        if key == "enter":
            self._submit_setup(host)
            return True
        if editor is None:
            if key == "o" and self._view == "setup_slack":
                url = slack_manifest_url(f"ZettCode {self._bot.name}")
                opened = False
                with contextlib.suppress(Exception):
                    opened = bool(self._open_url(url))
                self._set_notice(
                    "Opened Slack App Manifest URL in your browser" if opened else f"Open in browser: {url[:64]}…",
                    tone="ok" if opened else "info",
                )
                return True
            if key == "o" and self._view == "setup_discord" and self._discord_invite_url:
                with contextlib.suppress(Exception):
                    self._open_url(self._discord_invite_url)
                self._set_notice("Opened Discord Bot Invite URL in your browser", tone="ok")
                return True
            if key in ("left", "right", "space"):
                if self._view == "setup_slack" and self._form_row == 2:
                    self._reply_in_thread = not self._reply_in_thread
                elif self._view == "setup_feishu" and self._form_row == 2:
                    self._feishu_domain = DOMAIN_LARK if self._feishu_domain == DOMAIN_FEISHU else DOMAIN_FEISHU
                else:
                    self._group_mention_only = not self._group_mention_only
                host.invalidate()
                return True
            return False

        if key == "ctrl_o" and self._view == "setup_slack":
            url = slack_manifest_url(f"ZettCode {self._bot.name}")
            with contextlib.suppress(Exception):
                self._open_url(url)
            self._set_notice("Opened Slack App Manifest URL in your browser", tone="ok")
            return True
        if key == "ctrl_o" and self._view == "setup_discord" and self._discord_invite_url:
            with contextlib.suppress(Exception):
                self._open_url(self._discord_invite_url)
            self._set_notice("Opened Discord Bot Invite URL in your browser", tone="ok")
            return True

        return editor.handle(event, host)

    def _handle_policy_key(self, key: str | None, event: AnyEvent, host: Host) -> bool:
        binding = self._bindings_by_platform.get(self._active_platform)
        if binding is None:
            self._enter_overview(host)
            return True
        if self._policy_adding_sender:
            if key == "escape":
                self._policy_adding_sender = False
                self._add_sender.set_text("")
                self.layout(self.rect)
                self._sync_focus(host)
                return True
            if key == "enter":
                uid = self._add_sender.text.strip()
                if uid:
                    self._store.add_allowed(binding.binding_id, uid)
                    self._set_notice(f"Added sender {uid}", tone="ok")
                    self._notify_changed()
                self._policy_adding_sender = False
                self._add_sender.set_text("")
                self.layout(self.rect)
                self._sync_focus(host)
                return True
            return self._add_sender.handle(event, host)

        if key == "escape":
            self._enter_overview(host)
            return True
        total_rows = 3 + len(binding.allow)
        if key in ("up", "k"):
            self._policy_row = (self._policy_row - 1) % max(1, total_rows)
            self._policy_follow_selection = True
            host.invalidate()
            return True
        if key in ("down", "j"):
            self._policy_row = (self._policy_row + 1) % max(1, total_rows)
            self._policy_follow_selection = True
            host.invalidate()
            return True
        if key == "a":
            self._policy_adding_sender = True
            self._add_sender.set_text("")
            self.layout(self.rect)
            self._sync_focus(host)
            return True
        if self._policy_row == 0 and key in ("left", "right", "space", "enter"):
            idx = DM_POLICIES.index(binding.dm_policy)
            step = -1 if key == "left" else 1
            next_policy = DM_POLICIES[(idx + step) % len(DM_POLICIES)]
            self._store.update_policy(binding.binding_id, dm_policy=next_policy)
            self._notify_changed()
            return True
        if self._policy_row == 1 and key in ("left", "right", "space", "enter"):
            self._store.update_policy(binding.binding_id, group_mention_only=not binding.group_mention_only)
            self._notify_changed()
            return True
        if self._policy_row == 2 and key in ("left", "right", "space", "enter"):
            choices: tuple[bool | None, ...] = (None, True, False)
            cur_idx = choices.index(binding.send_back) if binding.send_back in choices else 0
            step = -1 if key == "left" else 1
            self._store.update_policy(binding.binding_id, send_back=choices[(cur_idx + step) % len(choices)])
            self._notify_changed()
            return True
        if self._policy_row >= 3 and key in ("d", "delete", "backspace"):
            sender_idx = self._policy_row - 3
            if 0 <= sender_idx < len(binding.allow):
                removed = binding.allow[sender_idx]
                self._store.remove_allowed(binding.binding_id, removed.user_id)
                self._policy_row = max(0, min(self._policy_row, 2 + max(0, len(binding.allow) - 1)))
                self._set_notice(f"Removed sender {removed.user_id}", tone="info")
                self._notify_changed()
                return True
        return False

    def _handle_logs_key(self, key: str | None, host: Host) -> bool:
        if key == "escape":
            self._enter_overview(host)
            return True
        if key in ("up", "k"):
            self._log_scroll = max(0, self._log_scroll - 1)
            host.invalidate()
            return True
        if key in ("down", "j"):
            self._log_scroll = min(max(0, len(self._log_lines) - 1), self._log_scroll + 1)
            host.invalidate()
            return True
        if key == "r":
            self._reload_logs()
            host.invalidate()
            return True
        return False

    # -- rendering ------------------------------------------------------------------------------------
    def render(self, canvas: Canvas) -> None:
        if self.rect.empty:
            return
        theme = self.theme
        x, y, w, h = self.rect.x, self.rect.y, self.rect.width, self.rect.height
        canvas.fill(x, y, w, h, Style(background=theme.surface))

        if self._view == "overview":
            self._render_overview(canvas, x, y, w, h)
        elif self._view == "setup_weixin":
            self._render_weixin_setup(canvas, x, y, w, h)
        elif self._view in (
            "setup_wecom",
            "setup_feishu",
            "setup_dingtalk",
            "setup_telegram",
            "setup_slack",
            "setup_discord",
        ):
            self._render_form_setup(canvas, x, y, w, h)
        elif self._view == "policy":
            self._render_policy(canvas, x, y, w, h)
        elif self._view == "logs":
            self._render_logs(canvas, x, y, w, h)

    def _paint_header(self, canvas: Canvas, x: int, y: int, w: int, title: str, right: tuple[Span, ...] = ()) -> None:
        theme = self.theme
        hdr_bg = blend(theme.surface, theme.surface_alt, 0.5)
        canvas.fill(x, y, w, 1, Style(background=hdr_bg))
        right_w = sum(display_width(s.text) for s in right)
        left_budget = max(1, w - right_w - 3)
        canvas.draw_text(
            x + 1,
            y,
            truncate(title, left_budget, ellipsis=ELLIPSIS),
            Style(foreground=theme.accent_bright, background=hdr_bg, bold=True),
            max_width=left_budget,
        )
        if right and w >= right_w + 4:
            canvas.draw_spans(x + w - right_w - 1, y, right, max_width=right_w)

    def _paint_notice(self, canvas: Canvas, x: int, y: int, w: int) -> None:
        if not self._notice:
            return
        theme = self.theme
        fg = (
            theme.error
            if self._notice_tone == "error"
            else (theme.addition if self._notice_tone == "ok" else theme.accent_bright)
        )
        canvas.draw_text(
            x + 2,
            y,
            truncate(self._notice, max(1, w - 4), ellipsis=ELLIPSIS),
            Style(foreground=fg, background=theme.surface, bold=self._notice_tone == "error"),
            max_width=max(1, w - 4),
        )

    def _render_overview(self, canvas: Canvas, x: int, y: int, w: int, h: int) -> None:
        self._row_hitboxes.clear()
        theme = self.theme
        bg = theme.surface
        hdr_bg = blend(theme.surface, theme.surface_alt, 0.5)

        bot_online = bool(self._bot_online_checker()) if self._bot_online_checker is not None else True
        noun = "Session" if self._target_kind == TARGET_SESSION else "Bot"
        right_spans = (
            Span(
                "● " if bot_online else "○ ",
                Style(foreground=theme.addition if bot_online else theme.muted, background=hdr_bg),
            ),
            Span(
                f"{noun} online" if bot_online else f"{noun} offline", Style(foreground=theme.subtle, background=hdr_bg)
            ),
            Span(" · ", Style(foreground=theme.muted, background=hdr_bg)),
            Span(
                "● " if self._hub_alive else "○ ",
                Style(foreground=theme.addition if self._hub_alive else theme.muted, background=hdr_bg),
            ),
            Span("Hub running" if self._hub_alive else "Hub idle", Style(foreground=theme.subtle, background=hdr_bg)),
        )
        self._paint_header(canvas, x, y, w, f"⇄ Connections · {self._bot.name}", right=right_spans)

        rows = self._overview_rows()
        self._selected_idx = max(0, min(self._selected_idx, max(0, len(rows) - 1)))
        sel = rows[self._selected_idx] if rows else None

        # Flatten visual display lines (section headers + selectable items) so scrolling works cleanly.
        visual: list[tuple[str, int | None, _OverviewRow | None]] = []
        has_pairs = any(r.kind == "pair" for r in rows)
        seen_pair = False
        seen_plat = False
        selected_visual_idx = 0
        for idx, row in enumerate(rows):
            if row.kind == "pair" and not seen_pair:
                seen_pair = True
                visual.append(("header_pair", None, None))
            elif row.kind == "platform" and not seen_plat:
                if has_pairs:
                    visual.append(("spacer", None, None))
                seen_plat = True
                visual.append(("header_plat", None, None))
            if idx == self._selected_idx:
                selected_visual_idx = len(visual)
            visual.append(("row", idx, row))

        pad_x = 1 if w < 56 else 2
        inner_w = max(12, w - pad_x * 2)
        list_top = y + 2
        bottom_limit = y + h - (2 if self._notice else 1)
        avail_h = max(1, bottom_limit - list_top)

        if self._overview_follow_selection:
            if selected_visual_idx < self._overview_scroll:
                self._overview_scroll = max(0, selected_visual_idx - 1)
            elif selected_visual_idx >= self._overview_scroll + avail_h:
                self._overview_scroll = selected_visual_idx - avail_h + 1
        max_scroll = max(0, len(visual) - avail_h)
        self._overview_scroll = max(0, min(self._overview_scroll, max_scroll))

        cy = list_top
        for kind, v_idx, v_row in visual[self._overview_scroll : self._overview_scroll + avail_h]:
            if cy >= bottom_limit:
                break
            if kind == "spacer":
                cy += 1
                continue
            if kind == "header_pair":
                canvas.draw_text(
                    x + pad_x,
                    cy,
                    "PENDING PAIRING (Enter approve · x reject)",
                    Style(foreground=theme.warning, background=bg, bold=True),
                    max_width=inner_w,
                )
                cy += 1
                continue
            if kind == "header_plat":
                canvas.draw_text(
                    x + pad_x,
                    cy,
                    "EXTERNAL PLATFORMS (independent of Bot process)",
                    Style(foreground=theme.muted, background=bg, bold=True),
                    max_width=inner_w,
                )
                cy += 1
                continue
            if v_idx is None or v_row is None:
                continue

            selected = v_idx == self._selected_idx
            row_bg = blend(bg, theme.accent, 0.18) if selected else bg
            canvas.fill(x + pad_x, cy, inner_w, 1, Style(background=row_bg))
            self._row_hitboxes[cy] = v_idx

            marker = "▸ " if selected else "  "
            if v_row.kind == "pair" and v_row.pair is not None:
                meta = PLATFORM_META[v_row.platform]
                who = f"{v_row.pair.user_name} ({v_row.pair.user_id})" if v_row.pair.user_name else v_row.pair.user_id
                age = _format_age(v_row.pair.created_at)
                detail = f" {meta.title} · {who}" + (f" · {age}" if age else "")
                canvas.draw_spans(
                    x + pad_x,
                    cy,
                    (
                        Span(marker, Style(foreground=theme.accent_bright, background=row_bg, bold=selected)),
                        Span(f"[{v_row.pair.code}]", Style(foreground=theme.warning, background=row_bg, bold=True)),
                        Span(
                            truncate(detail, max(1, inner_w - 12), ellipsis=ELLIPSIS),
                            Style(foreground=theme.text, background=row_bg),
                        ),
                    ),
                    max_width=inner_w,
                )
            else:
                meta = PLATFORM_META[v_row.platform]
                state, err = self._binding_state(v_row.binding)
                dot, dot_fg, badge = self._state_badge(state, v_row.binding)
                name_col = f"{meta.title:<14}"
                if v_row.binding is None:
                    detail = meta.summary
                    detail_fg = theme.muted
                elif err:
                    detail = f"Error: {err}"
                    detail_fg = theme.error
                else:
                    acct = v_row.binding.account_name or "Configured"
                    pending_n = len(v_row.binding.active_pending_pairs())
                    extra = f" · {pending_n} pending" if pending_n else ""
                    detail = f"{acct} · {v_row.binding.dm_policy} · {len(v_row.binding.allow)} allowed{extra}"
                    detail_fg = theme.text if selected else theme.subtle
                badge_w = display_width(badge) + 1
                detail_budget = max(4, inner_w - 19 - badge_w)
                canvas.draw_spans(
                    x + pad_x,
                    cy,
                    (
                        Span(marker, Style(foreground=theme.accent_bright, background=row_bg, bold=selected)),
                        Span(f"{dot} ", Style(foreground=dot_fg, background=row_bg, bold=True)),
                        Span(name_col, Style(foreground=theme.text, background=row_bg, bold=selected)),
                        Span(
                            truncate(detail, detail_budget, ellipsis=ELLIPSIS),
                            Style(foreground=detail_fg, background=row_bg),
                        ),
                    ),
                    max_width=max(1, inner_w - badge_w),
                )
                if inner_w >= badge_w + 18:
                    canvas.draw_text(
                        x + pad_x + inner_w - display_width(badge),
                        cy,
                        badge,
                        Style(foreground=dot_fg, background=row_bg, bold=selected),
                        max_width=display_width(badge),
                    )
            cy += 1

        if self._notice and h >= 4:
            self._paint_notice(canvas, x, y + h - 2, w)

        hints: tuple[tuple[str, str, str | None], ...]
        if sel is not None and sel.kind == "pair":
            hints = (
                ("↑↓", "nav", None),
                ("Enter", "approve", "accent"),
                ("x", "reject", "error"),
                ("Esc", "close", None),
            )
        elif sel is not None and sel.binding is not None:
            hints = (
                ("↑↓", "nav", None),
                ("Enter", "edit", "accent"),
                ("s", "pause" if sel.binding.enabled else "start", None),
                ("p", "policy", None),
                ("l", "logs", None),
                ("u", "unbind", "error"),
                *((("h", "start hub", "accent"),) if not self._hub_alive else ()),
                ("Esc", "close", None),
            )
        else:
            hints = (
                ("↑↓", "nav", None),
                ("Enter", "setup", "accent"),
                *((("h", "start hub", "accent"),) if not self._hub_alive else ()),
                ("Esc", "close", None),
            )
        _paint_key_hints(
            canvas, x, y + h - 1, w, theme, hints, background=theme.surface_alt, focused=True, preserve_last=True
        )

    def _state_badge(self, state: str, binding: ChannelBinding | None) -> tuple[str, str, str]:
        theme = self.theme
        if state == "connected":
            return "●", theme.addition, "[Running]"
        if state == "connecting":
            return "◐", theme.warning, "[Connecting]"
        if state == "error":
            return "✕", theme.error, "[Error]"
        if state == "disabled":
            return "○", theme.muted, "[Paused]"
        if state == "stopped":
            return "○", theme.warning, "[Hub stopped]"
        return "○", theme.muted, "[Setup ›]" if binding is None else "[Stopped]"

    def _render_weixin_setup(self, canvas: Canvas, x: int, y: int, w: int, h: int) -> None:
        theme = self.theme
        bg = theme.surface
        self._paint_header(canvas, x, y, w, f"← WeChat · {self._bot.name}")
        pad_x = 2
        inner_w = max(12, w - pad_x * 2)
        body_y = y + 2
        body_h = max(1, h - (5 if self._qr_need_verify else 4))

        qr_lines = self._qr_lines
        qr_w = display_width(qr_lines[0]) if qr_lines else 0
        fits_qr = bool(qr_lines) and len(qr_lines) <= body_h and qr_w + 2 <= inner_w

        if fits_qr:
            qr_style = Style(foreground=theme.text, background=bg)
            for idx, line in enumerate(qr_lines):
                canvas.draw_text(x + pad_x, body_y + idx, line, qr_style, max_width=qr_w)
            info_x = x + pad_x + qr_w + 3
            info_w = max(0, (x + w - pad_x) - info_x)
            if info_w >= 18:
                steps = (
                    ("1. Open WeChat on your phone", theme.text),
                    ("2. Scan the QR code", theme.text),
                    ("3. Confirm login on phone", theme.text),
                    ("", theme.muted),
                    (self._qr_status, theme.accent_bright),
                )
                for idx, (text, fg) in enumerate(steps):
                    if idx >= body_h:
                        break
                    canvas.draw_text(
                        info_x,
                        body_y + idx,
                        truncate(text, info_w, ellipsis=ELLIPSIS),
                        Style(foreground=fg, background=bg),
                        max_width=info_w,
                    )
        else:
            canvas.draw_text(
                x + pad_x,
                body_y,
                truncate(self._qr_status, inner_w, ellipsis=ELLIPSIS),
                Style(foreground=theme.accent_bright, background=bg, bold=True),
                max_width=inner_w,
            )
            if self._qr_url and body_h >= 3:
                canvas.draw_text(
                    x + pad_x,
                    body_y + 2,
                    truncate(f"Open QR URL: {self._qr_url}", inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.text, background=bg),
                    max_width=inner_w,
                )
                if body_h >= 4:
                    canvas.draw_text(
                        x + pad_x,
                        body_y + 3,
                        truncate(
                            "Terminal too compact for inline QR; enlarge window or open URL.",
                            inner_w,
                            ellipsis=ELLIPSIS,
                        ),
                        Style(foreground=theme.muted, background=bg),
                        max_width=inner_w,
                    )

        if self._qr_need_verify and not self._wx_verify.rect.empty:
            self._wx_verify.render(canvas)

        if self._notice and h >= 4:
            self._paint_notice(canvas, x, y + h - 2, w)
        hints = (("r", "refresh QR", "accent"), ("Esc", "back", None))
        _paint_key_hints(
            canvas, x, y + h - 1, w, theme, hints, background=theme.surface_alt, focused=True, preserve_last=True
        )

    def _render_form_setup(self, canvas: Canvas, x: int, y: int, w: int, h: int) -> None:
        theme = self.theme
        bg = theme.surface
        meta = PLATFORM_META[self._active_platform]
        self._paint_header(canvas, x, y, w, f"← {meta.title} Setup · {self._bot.name}")

        pad_x = 1 if w < 56 else 2
        inner_x = x + pad_x
        inner_w = max(12, w - pad_x * 2)
        label_w = 18 if w >= 64 else 14
        field_x = inner_x + label_w
        field_w = max(10, inner_w - label_w)
        bottom_limit = y + h - 2
        ys = self._form_row_y(y, h)

        hints: tuple[tuple[str, str, str | None], ...]
        if self._view == "setup_wecom":
            guide = "WeCom Worktable -> AI Bot -> Create (API mode) -> Long Connection -> paste Bot ID & Secret"
            if ys["guide"] < bottom_limit:
                canvas.draw_text(
                    inner_x,
                    ys["guide"],
                    truncate(guide, inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=bg),
                    max_width=inner_w,
                )
            if ys["r0"] < bottom_limit:
                self._paint_field_label(canvas, inner_x, ys["r0"], label_w, "Bot ID", active=self._form_row == 0)
                self._wecom_bot_id.render(canvas)
            if ys["r1"] < bottom_limit:
                self._paint_field_label(canvas, inner_x, ys["r1"], label_w, "Secret", active=self._form_row == 1)
                self._wecom_secret.render(canvas)
            if ys["r2"] < bottom_limit:
                self._paint_toggle_row(
                    canvas,
                    inner_x,
                    ys["r2"],
                    label_w,
                    field_x,
                    field_w,
                    "Group chats",
                    "Require @mention" if self._group_mention_only else "Respond to all",
                    active=self._form_row == 2,
                )
            hints = (("Tab", "next", None), ("Enter", "verify & save", "accent"), ("Esc", "back", None))
        elif self._view == "setup_dingtalk":
            guide = "DingTalk Open Platform -> App -> Bot -> Stream Mode -> paste Client ID (AppKey) & Client Secret"
            if ys["guide"] < bottom_limit:
                canvas.draw_text(
                    inner_x,
                    ys["guide"],
                    truncate(guide, inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=bg),
                    max_width=inner_w,
                )
            if ys["r0"] < bottom_limit:
                self._paint_field_label(canvas, inner_x, ys["r0"], label_w, "Client ID", active=self._form_row == 0)
                self._dingtalk_client_id.render(canvas)
            if ys["r1"] < bottom_limit:
                self._paint_field_label(canvas, inner_x, ys["r1"], label_w, "Client Secret", active=self._form_row == 1)
                self._dingtalk_client_secret.render(canvas)
            if ys["r2"] < bottom_limit:
                self._paint_toggle_row(
                    canvas,
                    inner_x,
                    ys["r2"],
                    label_w,
                    field_x,
                    field_w,
                    "Group chats",
                    "Require @mention" if self._group_mention_only else "Respond to all",
                    active=self._form_row == 2,
                )
            hints = (("Tab", "next", None), ("Enter", "verify & save", "accent"), ("Esc", "back", None))
        elif self._view == "setup_feishu":
            guide = "Feishu/Lark Console -> Enable Bot + WebSocket Long Connection + im.message.receive_v1"
            if ys["guide"] < bottom_limit:
                canvas.draw_text(
                    inner_x,
                    ys["guide"],
                    truncate(guide, inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=bg),
                    max_width=inner_w,
                )
            if ys["r0"] < bottom_limit:
                self._paint_field_label(canvas, inner_x, ys["r0"], label_w, "App ID (cli_)", active=self._form_row == 0)
                self._feishu_app_id.render(canvas)
            if ys["r1"] < bottom_limit:
                self._paint_field_label(canvas, inner_x, ys["r1"], label_w, "App Secret", active=self._form_row == 1)
                self._feishu_app_secret.render(canvas)
            if ys["r2"] < bottom_limit:
                region_label = (
                    "Feishu China (open.feishu.cn)"
                    if self._feishu_domain == DOMAIN_FEISHU
                    else "Lark Global (open.larksuite.com)"
                )
                self._paint_toggle_row(
                    canvas,
                    inner_x,
                    ys["r2"],
                    label_w,
                    field_x,
                    field_w,
                    "Region",
                    region_label,
                    active=self._form_row == 2,
                )
            if ys["r3"] < bottom_limit:
                self._paint_toggle_row(
                    canvas,
                    inner_x,
                    ys["r3"],
                    label_w,
                    field_x,
                    field_w,
                    "Group chats",
                    "Require @mention" if self._group_mention_only else "Respond to all",
                    active=self._form_row == 3,
                )
            hints = (("Tab", "next", None), ("Enter", "verify & save", "accent"), ("Esc", "back", None))
        elif self._view == "setup_telegram":
            guide = "1. Open @BotFather in Telegram -> /newbot   2. Paste the Bot Token below"
            if ys["guide"] < bottom_limit:
                canvas.draw_text(
                    inner_x,
                    ys["guide"],
                    truncate(guide, inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=bg),
                    max_width=inner_w,
                )
            if ys["r0"] < bottom_limit:
                self._paint_field_label(canvas, inner_x, ys["r0"], label_w, "Bot Token", active=self._form_row == 0)
                self._tg_token.render(canvas)
            if ys["r1"] < bottom_limit:
                self._paint_toggle_row(
                    canvas,
                    inner_x,
                    ys["r1"],
                    label_w,
                    field_x,
                    field_w,
                    "Group chats",
                    "Require @mention" if self._group_mention_only else "Respond to all",
                    active=self._form_row == 1,
                )
            hints = (("Tab", "next", None), ("Enter", "verify & save", "accent"), ("Esc", "back", None))
        elif self._view == "setup_slack":
            guide = "Ctrl+O opens one-click Slack App Manifest URL, then paste xapp- & xoxb-"
            if ys["guide"] < bottom_limit:
                canvas.draw_text(
                    inner_x,
                    ys["guide"],
                    truncate(guide, inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.subtle, background=bg),
                    max_width=inner_w,
                )
            if ys["r0"] < bottom_limit:
                self._paint_field_label(
                    canvas, inner_x, ys["r0"], label_w, "App Token (xapp)", active=self._form_row == 0
                )
                self._slack_app_token.render(canvas)
            if ys["r1"] < bottom_limit:
                self._paint_field_label(
                    canvas, inner_x, ys["r1"], label_w, "Bot Token (xoxb)", active=self._form_row == 1
                )
                self._slack_bot_token.render(canvas)
            if ys["r2"] < bottom_limit:
                self._paint_toggle_row(
                    canvas,
                    inner_x,
                    ys["r2"],
                    label_w,
                    field_x,
                    field_w,
                    "Reply in thread",
                    "ON (recommended)" if self._reply_in_thread else "OFF",
                    active=self._form_row == 2,
                )
            if ys["r3"] < bottom_limit:
                self._paint_toggle_row(
                    canvas,
                    inner_x,
                    ys["r3"],
                    label_w,
                    field_x,
                    field_w,
                    "Channels",
                    "Require @mention" if self._group_mention_only else "Respond to all",
                    active=self._form_row == 3,
                )
            hints = (
                ("Ctrl+O", "manifest URL", "accent"),
                ("Tab", "next", None),
                ("Enter", "verify & save", "accent"),
                ("Esc", "back", None),
            )
        else:
            guide = "Enable 'Message Content Intent' in Discord Developer Portal -> Bot, then paste token"
            if ys["guide"] < bottom_limit:
                canvas.draw_text(
                    inner_x,
                    ys["guide"],
                    truncate(guide, inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.warning, background=bg),
                    max_width=inner_w,
                )
            if ys["r0"] < bottom_limit:
                self._paint_field_label(canvas, inner_x, ys["r0"], label_w, "Bot Token", active=self._form_row == 0)
                self._discord_token.render(canvas)
            if ys["r1"] < bottom_limit:
                self._paint_toggle_row(
                    canvas,
                    inner_x,
                    ys["r1"],
                    label_w,
                    field_x,
                    field_w,
                    "Guild channels",
                    "Require @mention" if self._group_mention_only else "Respond to all",
                    active=self._form_row == 1,
                )
            if self._discord_invite_url and ys["extra"] < bottom_limit:
                canvas.draw_text(
                    inner_x,
                    ys["extra"],
                    truncate(f"Invite URL (Ctrl+O): {self._discord_invite_url}", inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=theme.accent_bright, background=bg),
                    max_width=inner_w,
                )
            hints = (
                *((("Ctrl+O", "invite URL", "accent"),) if self._discord_invite_url else ()),
                ("Tab", "next", None),
                ("Enter", "verify & save", "accent"),
                ("Esc", "back", None),
            )

        if self._notice and h >= 4:
            self._paint_notice(canvas, x, y + h - 2, w)
        _paint_key_hints(
            canvas, x, y + h - 1, w, theme, hints, background=theme.surface_alt, focused=True, preserve_last=True
        )

    def _paint_field_label(self, canvas: Canvas, x: int, y: int, width: int, label: str, *, active: bool) -> None:
        theme = self.theme
        fg = theme.accent_bright if active else theme.subtle
        marker = "▸ " if active else "  "
        canvas.draw_text(
            x,
            y,
            truncate(f"{marker}{label}", width - 1, ellipsis=ELLIPSIS),
            Style(foreground=fg, background=theme.surface, bold=active),
            max_width=width - 1,
        )

    def _paint_toggle_row(
        self,
        canvas: Canvas,
        x: int,
        y: int,
        label_w: int,
        field_x: int,
        field_w: int,
        label: str,
        value: str,
        *,
        active: bool,
    ) -> None:
        theme = self.theme
        self._paint_field_label(canvas, x, y, label_w, label, active=active)
        pill = f"‹ {value} ›"
        canvas.draw_text(
            field_x,
            y,
            truncate(pill, field_w, ellipsis=ELLIPSIS),
            Style(foreground=theme.accent_bright if active else theme.text, background=theme.surface, bold=active),
            max_width=field_w,
        )

    def _render_policy(self, canvas: Canvas, x: int, y: int, w: int, h: int) -> None:
        theme = self.theme
        bg = theme.surface
        binding = self._bindings_by_platform.get(self._active_platform)
        meta = PLATFORM_META[self._active_platform]
        self._paint_header(canvas, x, y, w, f"← {meta.title} Policy & Senders · {self._bot.name}")
        if binding is None:
            return
        pad_x = 1 if w < 56 else 2
        inner_x = x + pad_x
        inner_w = max(12, w - pad_x * 2)
        label_w = 18 if w >= 64 else 14
        field_x = inner_x + label_w
        field_w = max(10, inner_w - label_w)
        limit_y = y + h - (4 if self._policy_adding_sender else (2 if self._notice else 1))

        row_dm = y + 2
        row_grp = y + (3 if h <= 13 else 4)
        row_sb = y + (4 if h <= 13 else 5)
        row_hdr = y + (6 if h <= 13 else 7)
        senders_y = row_hdr + 1

        pol_title, pol_desc = _POLICY_LABELS[binding.dm_policy]
        pol_fg = (
            theme.error
            if binding.dm_policy == POLICY_OPEN
            else (theme.accent_bright if self._policy_row == 0 else theme.text)
        )
        if row_dm < limit_y:
            self._paint_field_label(canvas, inner_x, row_dm, label_w, "DM Policy", active=self._policy_row == 0)
            canvas.draw_text(
                field_x,
                row_dm,
                truncate(f"‹ {pol_title} ›  {pol_desc}", field_w, ellipsis=ELLIPSIS),
                Style(foreground=pol_fg, background=bg, bold=self._policy_row == 0),
                max_width=field_w,
            )
        if row_grp < limit_y:
            self._paint_toggle_row(
                canvas,
                inner_x,
                row_grp,
                label_w,
                field_x,
                field_w,
                "Group chats",
                "Require @mention" if binding.group_mention_only else "Respond to all",
                active=self._policy_row == 1,
            )
        if row_sb < limit_y:
            if binding.send_back is None:
                sb_label = f"Default ({'ON' if self._global_send_back else 'OFF'} via /config)"
            elif binding.send_back:
                sb_label = "ON (override: send back turn end)"
            else:
                sb_label = "OFF (override: use send_message)"
            self._paint_toggle_row(
                canvas,
                inner_x,
                row_sb,
                label_w,
                field_x,
                field_w,
                "Auto-reply",
                sb_label,
                active=self._policy_row == 2,
            )
        if row_hdr < limit_y:
            canvas.draw_text(
                inner_x,
                row_hdr,
                f"ALLOWED SENDERS ({len(binding.allow)})",
                Style(foreground=theme.muted, background=bg, bold=True),
                max_width=inner_w,
            )

        avail_senders = max(0, limit_y - senders_y)
        if avail_senders > 0:
            if not binding.allow:
                canvas.draw_text(
                    inner_x + 2,
                    senders_y,
                    truncate(
                        "No approved senders yet. Press a to add an ID, or send a DM for a pairing code.",
                        max(1, inner_w - 2),
                        ellipsis=ELLIPSIS,
                    ),
                    Style(foreground=theme.muted, background=bg),
                    max_width=max(1, inner_w - 2),
                )
            else:
                if self._policy_follow_selection and self._policy_row >= 3:
                    sel_s = self._policy_row - 3
                    if sel_s < self._policy_scroll:
                        self._policy_scroll = sel_s
                    elif sel_s >= self._policy_scroll + avail_senders:
                        self._policy_scroll = sel_s - avail_senders + 1
                max_sc = max(0, len(binding.allow) - avail_senders)
                self._policy_scroll = max(0, min(self._policy_scroll, max_sc))
                visible = binding.allow[self._policy_scroll : self._policy_scroll + avail_senders]
                for offset, sender in enumerate(visible):
                    real_idx = self._policy_scroll + offset
                    cy = senders_y + offset
                    selected = self._policy_row == real_idx + 3
                    row_bg = blend(bg, theme.accent, 0.18) if selected else bg
                    canvas.fill(inner_x, cy, inner_w, 1, Style(background=row_bg))
                    who = f"{sender.user_name} ({sender.user_id})" if sender.user_name else sender.user_id
                    canvas.draw_text(
                        inner_x,
                        cy,
                        truncate(f"{'▸ ' if selected else '  '}{who}", inner_w, ellipsis=ELLIPSIS),
                        Style(foreground=theme.text, background=row_bg, bold=selected),
                        max_width=inner_w,
                    )

        if self._policy_adding_sender and not self._add_sender.rect.empty:
            self._add_sender.render(canvas)
        if self._notice and h >= 4:
            self._paint_notice(canvas, x, y + h - 2, w)
        hints = (
            (
                ("Enter", "add", "accent"),
                ("Esc", "cancel", None),
            )
            if self._policy_adding_sender
            else (
                ("↑↓", "nav", None),
                ("←→", "change", "accent"),
                ("a", "add id", None),
                ("d", "remove", "error"),
                ("Esc", "back", None),
            )
        )
        _paint_key_hints(
            canvas, x, y + h - 1, w, theme, hints, background=theme.surface_alt, focused=True, preserve_last=True
        )

    def _render_logs(self, canvas: Canvas, x: int, y: int, w: int, h: int) -> None:
        theme = self.theme
        bg = theme.surface
        meta = PLATFORM_META[self._active_platform]
        self._paint_header(canvas, x, y, w, f"← {meta.title} Logs · {self._bot.name}")
        body_y = y + 2
        body_h = max(1, h - 3)
        pad_x = 2
        inner_w = max(12, w - pad_x * 2)
        if not self._log_lines:
            canvas.draw_text(
                x + pad_x,
                body_y,
                "No log entries yet.",
                Style(foreground=theme.muted, background=bg),
                max_width=inner_w,
            )
        else:
            max_scroll = max(0, len(self._log_lines) - body_h)
            self._log_scroll = max(0, min(self._log_scroll, max_scroll))
            visible = self._log_lines[self._log_scroll : self._log_scroll + body_h]
            for idx, line in enumerate(visible):
                fg = theme.error if ("error" in line.lower() or "failed" in line.lower()) else theme.subtle
                canvas.draw_text(
                    x + pad_x,
                    body_y + idx,
                    truncate(line, inner_w, ellipsis=ELLIPSIS),
                    Style(foreground=fg, background=bg),
                    max_width=inner_w,
                )
        hints = (("↑↓", "scroll", None), ("r", "refresh", None), ("Esc", "back", None))
        _paint_key_hints(
            canvas, x, y + h - 1, w, theme, hints, background=theme.surface_alt, focused=True, preserve_last=True
        )
