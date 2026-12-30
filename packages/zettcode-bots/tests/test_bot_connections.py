"""Tests for Bot-only ``/connect`` command, ``BotConnectionsPage`` UI, and Bot panel external channels display."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from zettcode.bots.connections_page import BotConnectionsPage
from zettcode.bots.panel import BotTasksWidget
from zettcode.bots.tui_plugin import BotsTuiPlugin
from zettcode.im.adapter import PLATFORM_SLACK, PLATFORM_TELEGRAM, PLATFORMS
from zettcode.im.bindings import (
    POLICY_ALLOWLIST,
    BindingRuntimeStatus,
    BindingsStore,
    ChannelBinding,
    HubStatusSnapshot,
    make_binding_id,
)
from zettcode.im.telegram.adapter import TelegramBotInfo
from zettcode.plugin_api import require_tui
from zettcode.plugin_api.commands import CommandContext
from zettcode.plugin_api.right_panel import RightPanelContext
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRecord, BotRegistry
from zettcode.sdk.worktrees import WorktreeManager
from zettcode.session_mode import MODE_BOT, MODE_GENERAL
from zettcode.tui import Canvas, KeyEvent, MouseAction, MouseEvent, Rect, TextEvent


class _FakeHost:
    def __init__(self) -> None:
        self.focused: object | None = None
        self.invalidated = 0
        self.pointer: str | None = None

    def focus(self, widget: object) -> None:
        self.focused = widget

    def invalidate(self) -> None:
        self.invalidated += 1

    def set_pointer_shape(self, shape: str | None) -> None:
        self.pointer = shape


def _render_lines(widget: Any, width: int, height: int) -> list[str]:
    canvas = Canvas(width, height)
    rect = Rect(0, 0, width, height)
    widget.layout(rect)
    widget.render(canvas)
    return ["".join(cell.character for cell in row) for row in canvas.cells]


def _coordinator(tmp_path: Path) -> BotCoordinator:
    return BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
    )


async def test_connect_command_opens_connections_page_for_general_and_bot_sessions(tmp_path: Path) -> None:
    from zettcode.im.bindings import TARGET_SESSION

    coordinator = _coordinator(tmp_path)
    ws = tmp_path / "repo"
    ws.mkdir()
    bot = coordinator.create_bot("Release", ws, bot_id="rel", session_id="sess-1")
    store = BindingsStore(tmp_path / "im")

    from zettcode.app.plugins.loader import terminal_context
    from zettcode.config import ZettCodeConfig

    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator, bindings_store_provider=lambda: store)
    ctx = terminal_context(ZettCodeConfig(models=(), workspace=ws), name="bots-ui")
    plugin.activate(ctx)
    registered_cmds = {cmd.name: cmd for cmd in require_tui(ctx).registered_commands}
    assert "/connect" in registered_cmds
    assert registered_cmds["/connect"].modes == ()

    # General session can open /connect and bind IM channels to its own session_id.
    general_host = SimpleNamespace(
        client=SimpleNamespace(
            workspace=ws,
            session=SimpleNamespace(id="gen-sess-1234", title="Refactor PR", mode=MODE_GENERAL, bot_id=None),
        ),
        screen_height=30,
        ensure_bot_hosted=lambda _bid: None,
        is_bot_session_online=lambda _bid, _sid=None: False,
        close_page=lambda: None,
    )
    opened_gen = await plugin._handle_bot_connect_shortcut(CommandContext(argument="", ui=None, host=general_host))
    assert opened_gen.widget is not None
    gen_lines = _render_lines(opened_gen.widget, 96, 18)
    assert any("Session online" in line for line in gen_lines)

    # Also test saving a general-session binding persists target_kind=session + session_id.
    gen_page = BotConnectionsPage(
        bot=BotRecord(bot_id="session:gen-sess-1234", name="Refactor PR", workspace=ws, session_id="gen-sess-1234"),
        store=store,
        on_close=lambda: None,
        ensure_hub=lambda _s: 1234,
        hub_is_running=lambda _s: True,
        target_kind=TARGET_SESSION,
        session_id="gen-sess-1234",
    )
    saved_gen, _ = await gen_page._save_binding_and_start(
        PLATFORM_TELEGRAM,
        account_name="@gen_bot",
        credentials={"bot_token": "123:gen"},
        group_mention_only=True,
        reply_in_thread=True,
    )
    assert saved_gen.target_kind == TARGET_SESSION
    assert saved_gen.session_id == "gen-sess-1234"
    assert store.list_for_session("gen-sess-1234")[0].binding_id == saved_gen.binding_id

    # Upserting without repeating target_kind preserves existing session binding metadata.
    from zettcode.im.bindings import ChannelBinding

    refreshed = store.upsert(
        ChannelBinding(
            binding_id=saved_gen.binding_id,
            bot_id=saved_gen.bot_id,
            platform=saved_gen.platform,
            account_name="@gen_bot_v2",
            credentials={"bot_token": "123:gen"},
        ),
        preserve_auth=True,
    )
    assert refreshed.target_kind == TARGET_SESSION
    assert refreshed.session_id == "gen-sess-1234"
    assert refreshed.target_name == "Refactor PR"

    assert store.delete_for_session("gen-sess-1234") == 1
    assert store.list_for_session("gen-sess-1234") == []

    # Bot session opens interactive BotConnectionsPage bottom panel.
    bot_host = SimpleNamespace(
        client=SimpleNamespace(workspace=ws, session=SimpleNamespace(mode=MODE_BOT, bot_id=bot.bot_id)),
        screen_height=30,
        ensure_bot_hosted=lambda _bid: None,
        is_bot_session_online=lambda _bid, _sid=None: True,
        close_page=lambda: None,
    )
    opened = await plugin._handle_bot_command(CommandContext(argument="connect", ui=None, host=bot_host))
    assert opened.widget is not None


async def test_connections_page_setup_pairing_policy_and_unbind(tmp_path: Path) -> None:
    coordinator = _coordinator(tmp_path)
    ws = tmp_path / "repo"
    ws.mkdir()
    bot = coordinator.create_bot("Release", ws, bot_id="rel", session_id="sess-1")
    store = BindingsStore(tmp_path / "im")
    hub_starts: list[BindingsStore] = []
    changed_count = 0

    async def fake_verify_tg(token: str) -> TelegramBotInfo:
        assert token == "123:secret"
        return TelegramBotInfo(bot_id="123", username="rel_tg_bot", first_name="Rel")

    def on_changed() -> None:
        nonlocal changed_count
        changed_count += 1

    page = BotConnectionsPage(
        bot=bot,
        store=store,
        on_close=lambda: None,
        on_changed=on_changed,
        bot_online_checker=lambda: True,
        ensure_hub=lambda s: (hub_starts.append(s), 4242)[1],
        hub_is_running=lambda _s: bool(hub_starts),
        verify_telegram=fake_verify_tg,
    )
    host = _FakeHost()

    # Overview shows all 6 platforms and Bot online badge.
    lines = "\n".join(_render_lines(page, 96, 20))
    assert "Connections · Release" in lines
    assert "Bot online" in lines
    for name in ("WeChat", "WeCom", "Feishu / Lark", "Telegram", "Slack", "Discord"):
        assert name in lines

    # Select Telegram and open setup wizard.
    tg_idx = PLATFORMS.index(PLATFORM_TELEGRAM)
    for _ in range(tg_idx):
        page.handle(KeyEvent(key="down"), host)
    page.handle(KeyEvent(key="enter"), host)
    assert page._view == "setup_telegram"

    page._tg_token.set_text("123:secret")
    await page._verify_and_save_telegram("123:secret", host)
    assert page._view == "overview"
    assert len(hub_starts) == 1
    assert changed_count >= 1
    saved = store.get_for_bot("rel", PLATFORM_TELEGRAM)
    assert saved is not None and saved.account_name == "@rel_tg_bot"

    # Issue a pairing request -> appears in Pending Pairing at top -> Enter approves it!
    pair = store.issue_pairing_code(saved.binding_id, user_id="u99", user_name="@alice", chat_id="c99")
    assert pair is not None
    page._reload_snapshot(force=True)
    page._selected_idx = 0
    lines_with_pair = "\n".join(_render_lines(page, 96, 20))
    assert "PENDING PAIRING" in lines_with_pair
    assert pair.code in lines_with_pair

    page.handle(KeyEvent(key="enter"), host)
    approved_binding = store.get(saved.binding_id)
    assert approved_binding is not None and approved_binding.permits("u99")

    # Open policy view on Telegram and switch DM policy to allowlist.
    page._selected_idx = tg_idx
    page.handle(KeyEvent(key="p"), host)
    assert page._view == "policy"
    page.handle(KeyEvent(key="right"), host)
    pol_binding = store.get(saved.binding_id)
    assert pol_binding is not None and pol_binding.dm_policy == POLICY_ALLOWLIST
    page.handle(KeyEvent(key="escape"), host)
    assert page._view == "overview"

    # Double-u unbinds safely, and Esc cancels first u and clears notice.
    page._selected_idx = tg_idx
    page.handle(TextEvent(text="u"), host)
    assert store.get(saved.binding_id) is not None
    assert "Press u again" in page._notice
    page.handle(KeyEvent(key="escape"), host)
    assert page._confirm_unbind_platform is None and page._notice == ""

    page.handle(TextEvent(text="u"), host)
    page.handle(TextEvent(text="u"), host)
    assert store.get(saved.binding_id) is None


async def test_connections_page_masks_secrets_handles_backtab_short_terminal_and_hub_error(tmp_path: Path) -> None:
    coordinator = _coordinator(tmp_path)
    ws = tmp_path / "repo"
    ws.mkdir()
    bot = coordinator.create_bot("Release", ws, bot_id="rel", session_id="sess-1")
    store = BindingsStore(tmp_path / "im")
    store.upsert(
        ChannelBinding(
            binding_id=make_binding_id("rel", PLATFORM_TELEGRAM),
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            account_name="@rel_old",
            credentials={"bot_token": "123:SUPER_SECRET_TOKEN", "bot_id": "123"},
        )
    )

    def broken_hub(_s: BindingsStore) -> int:
        raise RuntimeError("hub binary missing")

    async def fake_verify_tg(token: str) -> TelegramBotInfo:
        return TelegramBotInfo(bot_id="123", username="rel_old", first_name="Rel")

    page = BotConnectionsPage(
        bot=bot,
        store=store,
        on_close=lambda: None,
        ensure_hub=broken_hub,
        hub_is_running=lambda _s: False,
        verify_telegram=fake_verify_tg,
    )
    host = _FakeHost()
    page._selected_idx = PLATFORMS.index(PLATFORM_TELEGRAM)
    page.handle(KeyEvent(key="enter"), host)
    assert page._view == "setup_telegram"
    # Raw secret must NEVER be pre-populated into the visible TextArea.
    assert page._tg_token.text == ""
    assert "SUPER_SECRET_TOKEN" not in page._tg_token.placeholder

    # Short terminal (48x12) renders cleanly without colliding footer/header.
    short_lines = _render_lines(page, 48, 12)
    assert "Telegram Setup" in short_lines[0]
    assert "Esc" in short_lines[-1]

    # backtab moves backwards cleanly.
    page.capture_event(KeyEvent(key="tab"), host)
    assert page._form_row == 1
    page.capture_event(KeyEvent(key="backtab"), host)
    assert page._form_row == 0

    # Hub start failure is surfaced as an error notice (not overwritten by green ok).
    await page._verify_and_save_telegram("123:SUPER_SECRET_TOKEN", host)
    assert page._notice_tone == "error"
    assert "hub binary missing" in page._notice


def test_bot_tasks_widget_displays_linked_external_channels_and_opens_connect(tmp_path: Path) -> None:
    coordinator = _coordinator(tmp_path)
    ws = tmp_path / "repo"
    ws.mkdir()
    coordinator.create_bot("Release", ws, bot_id="rel", session_id="sess-1")
    store = BindingsStore(tmp_path / "im")
    tg_id = make_binding_id("rel", PLATFORM_TELEGRAM)
    sl_id = make_binding_id("rel", PLATFORM_SLACK)
    store.upsert(ChannelBinding(binding_id=tg_id, bot_id="rel", platform=PLATFORM_TELEGRAM, account_name="@rel_tg"))
    store.upsert(ChannelBinding(binding_id=sl_id, bot_id="rel", platform=PLATFORM_SLACK, enabled=False))
    store.issue_pairing_code(tg_id, user_id="u1", user_name="@alice", chat_id="c1")
    store.write_status(
        HubStatusSnapshot(
            pid=123,
            broker_connected=True,
            bindings={tg_id: BindingRuntimeStatus(tg_id, "connected", account_name="@rel_tg")},
        )
    )

    connect_opened: list[str] = []
    ctx = RightPanelContext(
        session_id="sess-1",
        mode=MODE_BOT,
        bot_id="rel",
        workspace=ws,
        open_modal=lambda _w: None,
        notify=lambda _m: None,
        request_refresh=lambda: None,
    )
    widget = BotTasksWidget(
        ctx,
        coordinator=coordinator,
        on_connect_bot=connect_opened.append,
        bindings_store=store,
        hub_is_running=lambda _s: True,
    )
    lines = _render_lines(widget, 48, 16)
    channel_row = lines[1]
    assert "⇄" in channel_row
    assert "Telegram" in channel_row
    assert "Slack" in channel_row
    assert "1 pair" in channel_row

    # Clicking the channels strip opens /connect for this Bot.
    host = _FakeHost()
    assert widget.handle(MouseEvent(action=MouseAction.DOWN, x=4, y=1, button=0), host) is True
    assert connect_opened == ["rel"]

    # Pressing 'b' also opens /connect.
    assert widget.handle(TextEvent(text="b"), host) is True
    assert connect_opened == ["rel", "rel"]


async def test_connections_page_wecom_and_feishu_setup_wizards(tmp_path: Path) -> None:
    from zettcode.im.adapter import PLATFORM_DINGTALK, PLATFORM_FEISHU, PLATFORM_WECOM
    from zettcode.im.dingtalk.adapter import DingTalkBotInfo
    from zettcode.im.feishu.adapter import DOMAIN_LARK, FeishuBotInfo
    from zettcode.im.wecom.adapter import WeComBotInfo

    store = BindingsStore(tmp_path / "im")
    bot = BotRecord(bot_id="ops", name="OpsBot", workspace=tmp_path, session_id="sess-ops")
    host = _FakeHost()
    hub_started: list[int] = []

    async def fake_verify_wecom(bot_id: str, secret: str) -> WeComBotInfo:
        assert bot_id == "wwbot_ops" and secret == "wecom-secret"
        return WeComBotInfo(bot_id=bot_id)

    async def fake_verify_feishu(app_id: str, app_secret: str, *, domain: str = "feishu") -> FeishuBotInfo:
        assert app_id == "cli_ops" and app_secret == "fs-secret" and domain == DOMAIN_LARK
        return FeishuBotInfo(app_id=app_id, bot_open_id="ou_ops", bot_name="OpsFeishu", domain=domain)

    async def fake_verify_dingtalk(client_id: str, client_secret: str) -> DingTalkBotInfo:
        assert client_id == "ding_ops" and client_secret == "dt-secret"
        return DingTalkBotInfo(client_id=client_id)

    page = BotConnectionsPage(
        bot=bot,
        store=store,
        on_close=lambda: None,
        ensure_hub=lambda _s: hub_started.append(1) or 4242,
        hub_is_running=lambda _s: bool(hub_started),
        verify_wecom=fake_verify_wecom,
        verify_feishu=fake_verify_feishu,
        verify_dingtalk=fake_verify_dingtalk,
    )
    page.mount()
    page.layout(Rect(0, 0, 96, 20))

    # 1. WeCom setup wizard: enter setup, fill Bot ID & Secret, submit.
    page._enter_setup(PLATFORM_WECOM, host)
    assert page._view == "setup_wecom"
    lines = _render_lines(page, 96, 20)
    assert any("WeCom Setup" in line for line in lines)
    page._wecom_bot_id.set_text("wwbot_ops")
    page._wecom_secret.set_text("wecom-secret")
    assert page.capture_event(KeyEvent(key="enter"), host) is True
    assert page._bg_tasks
    await asyncio.gather(*list(page._bg_tasks))
    wc_saved = store.get_for_bot("ops", PLATFORM_WECOM)
    assert wc_saved is not None
    assert wc_saved.credentials["bot_id"] == "wwbot_ops"
    assert wc_saved.credentials["secret"] == "wecom-secret"
    assert page._view == "overview"

    # Re-opening WeCom masks the stored secret instead of pre-filling raw secret.
    page._enter_setup(PLATFORM_WECOM, host)
    assert page._wecom_secret.text == ""
    assert "wecom-secret" not in page._wecom_secret.placeholder

    # 2. Feishu / Lark setup wizard: toggle region to Lark Global, verify & save.
    page._enter_setup(PLATFORM_FEISHU, host)
    assert page._view == "setup_feishu"
    page._feishu_app_id.set_text("cli_ops")
    page._feishu_app_secret.set_text("fs-secret")
    # Move to Region toggle (row 2) and flip from Feishu China -> Lark Global.
    page._form_row = 2
    assert page.handle(KeyEvent(key="right"), host) is True
    assert page._feishu_domain == DOMAIN_LARK
    lines_fs = _render_lines(page, 96, 20)
    assert any("Lark Global" in line for line in lines_fs)
    assert page.capture_event(KeyEvent(key="enter"), host) is True
    assert page._bg_tasks
    await asyncio.gather(*list(page._bg_tasks))
    fs_saved = store.get_for_bot("ops", PLATFORM_FEISHU)
    assert fs_saved is not None
    assert fs_saved.credentials["app_id"] == "cli_ops"
    assert fs_saved.credentials["domain"] == DOMAIN_LARK
    assert fs_saved.credentials["bot_open_id"] == "ou_ops"
    assert page._view == "overview"

    # 3. DingTalk setup wizard: fill Client ID & Client Secret, verify & save, check masking on reopen.
    page._enter_setup(PLATFORM_DINGTALK, host)
    assert page._view == "setup_dingtalk"
    lines_dt = _render_lines(page, 96, 20)
    assert any("DingTalk Setup" in line for line in lines_dt)
    page._dingtalk_client_id.set_text("ding_ops")
    page._dingtalk_client_secret.set_text("dt-secret")
    assert page.capture_event(KeyEvent(key="enter"), host) is True
    assert page._bg_tasks
    await asyncio.gather(*list(page._bg_tasks))
    dt_saved = store.get_for_bot("ops", PLATFORM_DINGTALK)
    assert dt_saved is not None
    assert dt_saved.credentials["client_id"] == "ding_ops"
    assert dt_saved.credentials["client_secret"] == "dt-secret"
    assert page._view == "overview"

    page._enter_setup(PLATFORM_DINGTALK, host)
    assert page._dingtalk_client_secret.text == ""
    assert "dt-secret" not in page._dingtalk_client_secret.placeholder
    page.unmount()
