"""End-to-end tests for ``zettcode-bots``: roles, mode-gated tools, BotTasksPanel, BotEditorPage, and /bot."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_zettcode_app import build_app
from zett_agent.messages import SystemMessage, UserMessage

from zettcode.bots import (
    BUILTIN_BOT_ROLES,
    ORCHESTRATOR_ROLE,
    BotOrchestratorExtension,
    BotTaskDetailWidget,
    BotTasksPanel,
    BotTasksWidget,
    reset_bot_coordinator,
    set_bot_coordinator,
)
from zettcode.bots.editor import BotEditorDraft, BotEditorPage
from zettcode.bots.extension import (
    BOT_CANCEL_TASK_TOOL,
    BOT_DISPATCH_TASK_TOOL,
    BOT_GET_TASK_TOOL,
    BOT_LIST_TASKS_TOOL,
)
from zettcode.plugin_api.right_panel import RightPanelContext
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.types import DaemonInfo
from zettcode.sdk.worktrees import WorktreeManager
from zettcode.session_mode import BOT_ID_KEY, MODE_BOT, MODE_GENERAL, SESSION_MODE_KEY
from zettcode.tui import KeyEvent, MouseAction, MouseEvent, TextEvent, Widget
from zettcode.tui.testing import Harness


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


def _make_coordinator(tmp_path: Path) -> tuple[BotCoordinator, list[str], list[str]]:
    counter = 0
    stopped: list[str] = []
    wakeups: list[str] = []
    live_daemons: dict[str, DaemonInfo] = {}

    async def fake_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        nonlocal counter
        counter += 1
        sid = f"daemon-{counter}"
        info = DaemonInfo(
            session_id=sid,
            workspace=str(workspace),
            status="idle",
            name=str(kwargs.get("name", "")),
            permission=str(kwargs.get("permission", "full")),
        )
        live_daemons[sid] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        live_daemons.pop(sid, None)
        return "stopped"

    async def fake_dispatch(_daemon_sid: str, _bot_sid: str | None, _prompt: str) -> None:
        return None

    async def fake_notify(_bot: Any, text: str) -> None:
        wakeups.append(text)

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live_daemons.values()),
        dispatch_prompt=fake_dispatch,
        notify_bot=fake_notify,
    )
    return coordinator, stopped, wakeups


@pytest.fixture(autouse=True)
def _clean_shared_coordinator():
    reset_bot_coordinator()
    yield
    reset_bot_coordinator()


async def test_mode_gated_extension_injects_prompt_and_tools_only_in_bot_mode(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, stopped, _wakeups = _make_coordinator(tmp_path)
    bot = coordinator.create_bot(
        "Planner",
        repo,
        bot_id="planner",
        role="orchestrator",
        max_concurrency=2,
        custom_prompt="Always write unit tests.",
    )
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)

    class _FakeRunContext:
        def __init__(self, metadata: dict[str, Any], *, parent_session_id: str | None = None) -> None:
            self.metadata = metadata
            self.config = SimpleNamespace(parent_session_id=parent_session_id)
            self.state = SimpleNamespace(messages=[SystemMessage(content="Base system"), UserMessage(content="Hi")])
            self.tools: dict[str, Any] = {}

        def add_message(self, message: Any, *, index: int | None = None) -> None:
            if index is None:
                self.state.messages.append(message)
            else:
                self.state.messages.insert(index, message)

        def register_tool(self, tool_obj: Any) -> None:
            self.tools[tool_obj.name] = tool_obj

    # General mode: no prompt injected, no tools registered.
    general_ctx = _FakeRunContext({SESSION_MODE_KEY: MODE_GENERAL})
    await ext.on_state(general_ctx)  # type: ignore[arg-type]
    await ext.on_tool(general_ctx)  # type: ignore[arg-type]
    assert len(general_ctx.state.messages) == 2
    assert general_ctx.tools == {}

    # Subagent in bot mode: skipped so child workers don't recursively orchestrate.
    sub_ctx = _FakeRunContext({SESSION_MODE_KEY: MODE_BOT, BOT_ID_KEY: bot.bot_id}, parent_session_id="parent-1")
    await ext.on_state(sub_ctx)  # type: ignore[arg-type]
    await ext.on_tool(sub_ctx)  # type: ignore[arg-type]
    assert len(sub_ctx.state.messages) == 2
    assert sub_ctx.tools == {}

    # Bot mode: injects role + custom_prompt + task queue snapshot and registers all 4 tools.
    bot_ctx = _FakeRunContext({SESSION_MODE_KEY: MODE_BOT, BOT_ID_KEY: bot.bot_id})
    await ext.on_state(bot_ctx)  # type: ignore[arg-type]
    await ext.on_tool(bot_ctx)  # type: ignore[arg-type]
    assert len(bot_ctx.state.messages) == 3
    injected = bot_ctx.state.messages[1].content
    assert "Planner" in injected
    assert "Always write unit tests." in injected
    assert ORCHESTRATOR_ROLE.title in injected
    assert set(bot_ctx.tools) == {
        BOT_DISPATCH_TASK_TOOL,
        BOT_LIST_TASKS_TOOL,
        BOT_GET_TASK_TOOL,
        BOT_CANCEL_TASK_TOOL,
    }

    # Exercise the registered tools end-to-end.
    dispatched = json.loads(
        await bot_ctx.tools[BOT_DISPATCH_TASK_TOOL].handler(title="Fix bug", prompt="Fix the crash")
    )
    assert dispatched["status"] == "running"
    task_id = dispatched["task_id"]

    listed = json.loads(await bot_ctx.tools[BOT_LIST_TASKS_TOOL].handler())
    assert listed["counts"]["running"] == 1
    assert listed["tasks"][0]["task_id"] == task_id

    detail = json.loads(await bot_ctx.tools[BOT_GET_TASK_TOOL].handler(task_id=task_id))
    assert detail["prompt"] == "Fix the crash"
    assert detail["branch"] == f"bot/planner/{task_id}"

    cancelled = json.loads(await bot_ctx.tools[BOT_CANCEL_TASK_TOOL].handler(task_id=task_id, reason="stop"))
    assert cancelled["status"] == "cancelled"
    assert len(stopped) == 1


async def test_bot_tasks_panel_renders_opens_details_and_cancels(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, stopped, _wakeups = _make_coordinator(tmp_path)
    bot = coordinator.create_bot("Release", repo, bot_id="rel", max_concurrency=1)

    t1 = await coordinator.submit_task(bot.bot_id, "Build wheel", "Build release wheel", task_id="t1")
    t2 = await coordinator.submit_task(bot.bot_id, "Run smoke", "Verify built wheel", task_id="t2", depends_on=["t1"])
    assert t1.status == "running" and t2.status == "pending"

    modals: list[Widget] = []
    notes: list[str] = []
    refreshes: list[bool] = []
    closed: list[bool] = []
    ctx = RightPanelContext(
        session_id="sess-1",
        mode=MODE_BOT,
        bot_id=bot.bot_id,
        workspace=repo,
        open_modal=modals.append,
        notify=notes.append,
        request_refresh=lambda: refreshes.append(True),
        close_modal=lambda: closed.append(True),
    )

    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    assert panel.matches(ctx) is True
    widget = panel.build(ctx)
    assert isinstance(widget, BotTasksWidget)
    assert panel.title == "Release · Tasks"

    h = Harness(widget, width=36, height=16)
    h.focus(widget)
    frame = h.text()
    assert "RUNNING (1/1)" in frame
    assert "PENDING (1)" in frame
    assert "Build wheel" in frame
    assert "Run smoke" in frame

    # Pressing Enter opens BotTaskDetailWidget modal for the selected running task.
    h.press("enter")
    assert len(modals) == 1
    assert isinstance(modals[0], BotTaskDetailWidget)
    detail_h = Harness(modals[0], width=60, height=16)
    detail_text = detail_h.text()
    assert "Build release wheel" in detail_text
    assert "bot/rel/t1" in detail_text
    detail_h.press("escape")
    assert len(closed) == 1

    # Pressing 'c' cancels running t1 (background task); unmounting mid-cancel must NOT abort mark_cancelled!
    h.press("c")
    panel.on_unmount(widget)
    await asyncio.sleep(0.05)
    assert coordinator.get_task("rel", "t1").status == "cancelled"
    assert "daemon-1" in stopped


def test_bot_editor_page_validation_cycling_and_submit(tmp_path: Path):
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    submitted: list[BotEditorDraft] = []
    cancelled: list[bool] = []

    editor = BotEditorPage(
        default_workspace=repo,
        roles=BUILTIN_BOT_ROLES,
        on_submit=submitted.append,
        on_cancel=lambda: cancelled.append(True),
    )
    h = Harness(editor, width=70, height=16)
    h.focus(editor._name)

    # Empty name fails validation cleanly, and pressing Enter inside Prompt never clears the Prompt text.
    editor._active_row = 5
    h.focus(editor._prompt)
    editor._prompt.set_text("Line 1")
    editor._prompt.position = len(editor._prompt.text)
    h.app.dispatch(KeyEvent(key="shift_enter"))
    h.app.dispatch(TextEvent(text="Line 2"))
    assert editor._prompt.text == "Line 1\nLine 2"
    h.app.dispatch(KeyEvent(key="enter"))
    assert "required" in editor._error.lower()
    assert editor._prompt.text == "Line 1\nLine 2"
    assert submitted == []

    # Fill name, cycle role to 'reviewer' (default perm 'safe', concurrency 2), and submit via Enter in Prompt.
    editor._name.set_text("Audit Bot")
    editor._active_row = 2
    h.focus(editor)
    h.app.dispatch(KeyEvent(key="right"))
    assert editor._roles[editor._role_idx].name == "reviewer"
    assert editor._concurrency.text == "2"

    editor._active_row = 5
    h.focus(editor._prompt)
    h.app.dispatch(KeyEvent(key="enter"))
    assert len(submitted) == 1
    assert submitted[0].name == "Audit Bot"
    assert submitted[0].role == "reviewer"
    assert submitted[0].worker_permission == "safe"
    assert submitted[0].max_concurrency == 2
    assert submitted[0].custom_prompt == "Line 1\nLine 2"
    # Small 12-row layout keeps Prompt inside rect.bottom without overflowing footer.
    small_h = Harness(editor, width=50, height=12)
    assert editor._prompt.rect.bottom <= editor.rect.bottom - 1
    assert small_h.text()

    # Clicking inside a TextArea updates _active_row via capture_event.
    editor._active_row = 0
    h.focus(editor._name)
    px = editor._prompt.rect.x + 1
    py = editor._prompt.rect.y
    h.app.dispatch(MouseEvent(x=px, y=py, action=MouseAction.DOWN, button=0))
    assert editor._active_row == 5

    # Editing an existing Bot with an unknown/unloaded custom role preserves that role on save.
    from zettcode.sdk.bots import BotRecord

    custom_bot = BotRecord(bot_id="custom", name="Custom", workspace=repo, role="my_plugin_role")
    custom_saved: list[BotEditorDraft] = []
    custom_editor = BotEditorPage(
        default_workspace=repo,
        roles=BUILTIN_BOT_ROLES,
        existing=custom_bot,
        on_submit=custom_saved.append,
        on_cancel=lambda: None,
    )
    assert custom_editor.submit() is True
    assert custom_saved[0].role == "my_plugin_role"


async def test_tui_bot_command_and_sidebar_integration_end_to_end(tmp_path: Path, monkeypatch):
    from zettcode.app.plugins.loader import load_terminal_plugins
    from zettcode.config import ModelConfig, ZettCodeConfig

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, stopped, _wakeups = _make_coordinator(tmp_path)
    set_bot_coordinator(coordinator)

    config = ZettCodeConfig(
        workspace=repo,
        models=(ModelConfig(model="gpt-5", token="test-token"),),
        plugins_dir=tmp_path / "plugins",
    )
    loaded_plugins = load_terminal_plugins(config)
    app = build_app(plugins=loaded_plugins)
    app.client.workspace = repo
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(130, 30)
    app.app.mount()

    # Built-in roles and right panel are registered automatically by zettcode-bots.
    assert any(role.name == "orchestrator" for role in loaded_plugins.bot_roles)
    assert any(panel.name == "bot-tasks" for panel in app.agent.plugin_right_panels)
    assert app._on_new_bot_callback is not None

    # Create and open a Bot via `/bot new`.
    assert app.submit(f"/bot new Planner --workspace {repo} --concurrency 2")
    assert app.task is not None
    await asyncio.wait_for(app.task, 5)

    bots = coordinator.list_bots()
    assert len(bots) == 1
    bot = bots[0]
    assert bot.name == "Planner"
    assert bot.session_id == app.client.session.id
    assert app.client.session.mode == MODE_BOT
    assert app.client.session.bot_id == bot.bot_id

    # Right sidebar BotTasksPanel auto-opened, and left sidebar BOTS section contains Planner.
    assert app._right_panel_visible is True
    assert app._right_panel_provider is not None and app._right_panel_provider.name == "bot-tasks"
    wb = app._ensure_workbench()
    assert bot.bot_id in wb.bots

    # Dispatch a task via `/bot dispatch` and confirm live badge updates on left sidebar.
    assert app.submit("/bot dispatch Add feature :: Implement the new feature")
    assert app.task is not None
    await asyncio.wait_for(app.task, 5)
    tasks = coordinator.list_tasks(bot.bot_id)
    assert len(tasks) == 1 and tasks[0].status == "running"
    assert wb.bots[bot.bot_id].running_tasks == 1

    # Clicking BOTS '+' in the left sidebar opens BotEditorPage modal.
    app._toggle_sidebar()
    app.app.render()
    assert app._sidebar is not None
    bots_plus = next((y, x0) for y, (x0, _x1, sid) in app._sidebar._section_action_hitboxes.items() if sid == "bots")
    app.app.dispatch(MouseEvent(x=bots_plus[1], y=bots_plus[0], action=MouseAction.DOWN, button=0))
    assert app.app.screens.top.name == "page"
    app.close_page()

    # Dispatch a second task with --bot-id + :: (ensuring --bot-id is NOT leaked into title!)
    # and verify _relay_received consumes raw worker reply without starting a duplicate raw turn.
    from zettcode.messaging.relayed import Relayed

    assert app.submit(f"/bot dispatch --bot-id {bot.bot_id} Second task :: Implement second task")
    assert app.task is not None
    await asyncio.wait_for(app.task, 5)
    t2 = next(t for t in coordinator.list_tasks(bot.bot_id) if t.title == "Second task")
    assert t2.title == "Second task"
    assert t2.prompt == "Implement second task"
    assert t2.status == "running" and t2.daemon_session_id is not None

    app._messaging_live = True
    receipt = app._relay_received(
        Relayed(sender_id=t2.daemon_session_id, sender="bot-worker", text="Finished second task; tests pass.")
    )
    assert receipt.accepted is True and receipt.disposition == "consumed"
    assert list(app._relay.waiting) == []
    await asyncio.sleep(0.1)
    assert coordinator.get_task(bot.bot_id, t2.task_id).status == "completed"
    assert wb.bots[bot.bot_id].running_tasks == 1

    # Renaming the Bot via /bot edit updates BotTasksPanel.title dynamically on refresh!
    assert app.submit(f'/bot edit {bot.bot_id} --name "Renamed Planner"')
    assert app.task is not None
    await asyncio.wait_for(app.task, 5)
    assert app._right_panel_provider is not None
    assert app._right_panel_provider.title == "Renamed Planner · Tasks"

    # Cross-workspace Bot opens in its own secondary workspace instead of overwriting primary workspace.
    other_repo = tmp_path / "other_repo"
    _init_git_repo(other_repo)
    assert app.submit(f"/bot new OtherBot --workspace {other_repo}")
    assert app.task is not None
    await asyncio.wait_for(app.task, 5)
    other_bot = next(b for b in coordinator.list_bots() if b.name == "OtherBot")
    active_sess = wb.active_session()
    assert active_sess is not None and active_sess.workspace == other_repo.resolve()
    assert active_sess.mode == MODE_BOT and active_sess.bot_id == other_bot.bot_id

    # Cold boot with pre-existing Bots in registry MUST NOT crash ZettCodeApp.__init__!
    cold_plugins = load_terminal_plugins(config)
    cold_app = build_app(plugins=cold_plugins)
    cold_app._workspaces_file = tmp_path / "cold_workspaces.json"
    assert cold_app._workbench is not None
    assert bot.bot_id in cold_app._workbench.bots
    await cold_app._stop_workbench()

    # Cancel remaining running task and delete via `/bot cancel` and `/bot delete` while secondary Bot session is active!
    assert app.submit(f"/bot cancel {bot.bot_id} {tasks[0].task_id}")
    assert active_sess.command_task is not None
    await asyncio.wait_for(active_sess.command_task, 5)
    assert coordinator.get_task(bot.bot_id, tasks[0].task_id).status == "cancelled"
    assert len(stopped) == 2

    assert app.submit(f"/bot delete {bot.bot_id}")
    assert active_sess.command_task is not None
    await asyncio.wait_for(active_sess.command_task, 5)
    assert app.submit(f"/bot delete {other_bot.bot_id}")
    assert active_sess.command_task is not None
    await asyncio.wait_for(active_sess.command_task, 5)
    assert coordinator.list_bots() == []
    assert bot.bot_id not in wb.bots

    await app._stop_workbench()
