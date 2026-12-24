"""End-to-end tests for ``zettcode-bots``: roles, mode-gated tools, BotTasksPanel, BotEditorPage, and /bot."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Callable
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
    BOT_REVIEW_TASK_TOOL,
)
from zettcode.plugin_api.right_panel import RightPanelContext
from zettcode.sdk.bot_runner import BotCoordinator
from zettcode.sdk.bot_tasks import BotTask, BotTaskStore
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


async def _eventually(condition: Callable[[], bool], *, timeout: float = 5.0) -> bool:
    """Wait until ``condition`` holds, so that a background task's own timing does not decide what a test asserts."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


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
            status="working",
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


async def test_tui_teardown_drains_worker_reply_without_closing_shared_coordinator(tmp_path: Path, monkeypatch):
    from zettcode.bots.tui_plugin import BotsTuiPlugin

    coordinator, _, _ = _make_coordinator(tmp_path)
    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    cleanups = []
    async_cleanups = []
    interceptors = []
    release = asyncio.Event()
    handled = asyncio.Event()

    async def finish_reply(_sender, _text):
        await release.wait()
        handled.set()

    async def reject_close():
        pytest.fail("The shell does not own the coordinator")

    def add_interceptor(intercept):
        interceptors.append(intercept)
        return lambda: interceptors.remove(intercept)

    monkeypatch.setattr(coordinator, "is_known_active_worker", lambda sender: sender == "worker")
    monkeypatch.setattr(coordinator, "handle_worker_message", finish_reply)
    monkeypatch.setattr(coordinator, "aclose", reject_close)
    host = SimpleNamespace(
        add_workbench_cleanup=cleanups.append,
        add_workbench_async_cleanup=async_cleanups.append,
        add_relay_interceptor=add_interceptor,
    )
    plugin._attach_shell(host)
    assert interceptors[0]("worker", "Done!") is True
    for cleanup in cleanups:
        cleanup()
    release.set()
    for cleanup_async in async_cleanups:
        await asyncio.wait_for(cleanup_async(), 5)
    assert handled.is_set()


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

    # Bot mode: injects role + custom_prompt + task queue snapshot and registers all 5 tools.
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
        BOT_REVIEW_TASK_TOOL,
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
    assert detail["branch"].startswith(f"bot/planner/{task_id}-")

    cancelled = json.loads(await bot_ctx.tools[BOT_CANCEL_TASK_TOOL].handler(task_id=task_id, reason="stop"))
    assert cancelled["status"] == "cancelled"
    assert len(stopped) == 1


async def test_dispatch_tool_exposes_model_and_effort_overrides(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    counter = 0
    spawn_calls: list[dict[str, Any]] = []
    live_daemons: dict[str, DaemonInfo] = {}

    async def recording_spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        nonlocal counter
        counter += 1
        sid = f"daemon-{counter}"
        spawn_calls.append({"workspace": workspace, **kwargs})
        info = DaemonInfo(
            session_id=sid,
            workspace=str(workspace),
            status="working",
            name=str(kwargs.get("name", "")),
            permission=str(kwargs.get("permission", "full")),
        )
        live_daemons[sid] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        live_daemons.pop(sid, None)
        return "stopped"

    async def fake_dispatch(_daemon_sid: str, _bot_sid: str | None, _prompt: str) -> None:
        return None

    async def fake_notify(_bot: Any, _text: str) -> None:
        return None

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=recording_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live_daemons.values()),
        dispatch_prompt=fake_dispatch,
        notify_bot=fake_notify,
    )
    bot = coordinator.create_bot(
        "Planner",
        repo,
        bot_id="planner",
        role="orchestrator",
        max_concurrency=3,
        model="Bot-Model",
        effort="medium",
    )
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch_tool = ext._dispatch_tool(bot.bot_id)
    get_tool = ext._get_tool(bot.bot_id)

    # Per-task overrides are persisted on the task, returned by the tool, and forwarded to the worker spawner.
    dispatched = json.loads(
        await dispatch_tool.handler(
            title="Search docs",
            prompt="Search the docs for the crash",
            model="DeepSeek-Flash-Search",
            effort="ultra",
        )
    )
    assert dispatched["model"] == "DeepSeek-Flash-Search"
    assert dispatched["effort"] == "ultra"
    override_task_id = dispatched["task_id"]
    override_task = coordinator.tasks.get_task(bot.bot_id, override_task_id)
    assert override_task.model == "DeepSeek-Flash-Search"
    assert override_task.effort == "ultra"
    assert len(spawn_calls) == 1
    assert spawn_calls[0]["model"] == "DeepSeek-Flash-Search"
    assert spawn_calls[0]["effort"] == "ultra"
    detail = json.loads(await get_tool.handler(task_id=override_task_id))
    assert detail["model"] == "DeepSeek-Flash-Search"
    assert detail["effort"] == "ultra"

    # Omitting the overrides (or passing blank strings) leaves them None, so the Bot's configured defaults apply.
    dispatched_default = json.loads(
        await dispatch_tool.handler(title="Default task", prompt="Use Bot defaults", model="  ", effort="")
    )
    assert dispatched_default["model"] is None
    assert dispatched_default["effort"] is None
    default_task = coordinator.tasks.get_task(bot.bot_id, dispatched_default["task_id"])
    assert default_task.model is None
    assert default_task.effort is None
    assert len(spawn_calls) == 2
    assert spawn_calls[1]["model"] == "Bot-Model"
    assert spawn_calls[1]["effort"] == "medium"

    # Omitted entirely (the common case) behaves the same way.
    dispatched_omitted = json.loads(await dispatch_tool.handler(title="Omitted task", prompt="Also use Bot defaults"))
    assert dispatched_omitted["model"] is None
    assert dispatched_omitted["effort"] is None
    assert len(spawn_calls) == 3
    assert spawn_calls[2]["model"] == "Bot-Model"
    assert spawn_calls[2]["effort"] == "medium"

    await coordinator.aclose()


async def test_bot_tasks_panel_renders_opens_details_and_cancels(tmp_path: Path, monkeypatch):
    import threading

    ui_thread = threading.get_ident()
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, stopped, _wakeups = _make_coordinator(tmp_path)
    bot = coordinator.create_bot("Release", repo, bot_id="rel", max_concurrency=1)

    t1 = await coordinator.submit_task(bot.bot_id, "Build wheel", "Build release wheel", task_id="t1")
    t2 = await coordinator.submit_task(bot.bot_id, "Run smoke", "Verify built wheel", task_id="t2", depends_on=["t1"])
    assert t1.status == "running" and t2.status == "pending"

    list_tasks = coordinator.tasks.list_tasks

    def off_thread_list(*args, **kwargs):
        assert threading.get_ident() != ui_thread, "Task panel read the ledger on the UI thread"
        return list_tasks(*args, **kwargs)

    monkeypatch.setattr(coordinator.tasks, "list_tasks", off_thread_list)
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
    assert await _eventually(lambda: panel.title == "Release · Tasks")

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
    detail_h = Harness(modals[0], width=64, height=18)
    detail_text = detail_h.text()
    assert "Build release wheel" in detail_text
    assert "bot/rel/t1" in detail_text
    assert "1 Overview" in detail_text and "2 Log" in detail_text
    assert "Worker" not in detail_text and "3 Log" not in detail_text
    detail_h.press("escape")
    assert len(closed) == 1

    # Left collapses the selected task's section (and focuses that section header); Right expands it and enters task!
    h.press("left")
    assert "running" in widget._collapsed
    assert "Build wheel" not in h.text()
    h.press("right")
    assert "running" not in widget._collapsed
    assert "Build wheel" in h.text()
    h.press("right")
    assert widget._selected_task_id == "t1"

    # Removed Worker Messages shortcuts: 'm' and 'w' no longer open a detail modal; 'o' opens Daemon Log directly.
    h.write("m")
    h.write("w")
    assert len(modals) == 1
    h.write("o")
    assert len(modals) == 2
    assert isinstance(modals[1], BotTaskDetailWidget)
    assert modals[1].active_tab == "log"

    # BotTaskDetailWidget keeps Overview + Daemon Log only (no Worker Messages tab) while retaining transcript loading.
    from zettcode.sdk.bot_runner import WorkerMessage, WorkerTranscript

    sample_transcript = WorkerTranscript(
        daemon_session_id="daemon-1",
        daemon_status="working",
        messages=(
            WorkerMessage(role="user", text="Build release wheel"),
            WorkerMessage(role="assistant", text="Running build now.", tool_calls=("bash(command=uv build)",)),
            WorkerMessage(role="tool", tool_name="bash", text="Built zettcode-0.6.0.whl"),
        ),
        log_tail="2026-12-21 worker started\nrunning bash tool",
    )
    inspected = BotTaskDetailWidget(
        coordinator.get_task("rel", "t1"),
        on_close=lambda: closed.append(True),
        transcript_loader=lambda _t: sample_transcript,
    )
    assert inspected._load_task is None
    ins_h = Harness(inspected, width=72, height=20)
    overview_frame = ins_h.text()
    assert "1 Overview" in overview_frame and "2 Log" in overview_frame
    assert "Worker" not in overview_frame and "3 Log" not in overview_frame
    assert "Running build now." not in overview_frame
    ins_h.write("m")
    ins_h.write("w")
    assert inspected.active_tab == "overview"
    assert "Running build now." not in ins_h.text()
    ins_h.write("o")
    assert inspected.active_tab == "log"
    assert inspected._load_task is not None
    await asyncio.wait_for(inspected._load_task, 5.0)
    log_frame = ins_h.text()
    assert "worker started" in log_frame
    assert "Running build now." not in log_frame
    assert "Build release wheel" not in log_frame
    ins_h.press("1")
    assert inspected.active_tab == "overview"
    ins_h.press("2")
    assert inspected.active_tab == "log"
    ins_h.write("m")
    assert inspected.active_tab == "log"
    ins_h.write("w")
    assert inspected.active_tab == "log"

    # Pressing 'c' cancels running t1 (background task); unmounting mid-cancel must NOT abort mark_cancelled!
    h.press("c")
    panel.on_unmount(widget)
    assert await _eventually(lambda: coordinator.get_task("rel", "t1").status == "cancelled")
    assert "daemon-1" in stopped


def test_bot_task_detail_overview_shows_review_status_and_note():
    def frame(task: BotTask) -> str:
        widget = BotTaskDetailWidget(task, on_close=lambda: None)
        return Harness(widget, width=76, height=20).text()

    pending = frame(BotTask(task_id="t1", bot_id="b", title="Review me", prompt="Do the work", status="completed"))
    assert "Review: pending" in pending

    accepted = frame(
        BotTask(
            task_id="t1",
            bot_id="b",
            title="Review me",
            prompt="Do the work",
            status="completed",
            review_status="accepted",
            review_note="Diff and tests look good",
        )
    )
    assert "Review: accepted" in accepted
    assert "Review Note" in accepted
    assert "Diff and tests look good" in accepted

    needs_changes = frame(
        BotTask(
            task_id="t1",
            bot_id="b",
            title="Review me",
            prompt="Do the work",
            status="completed",
            review_status="needs_changes",
            review_note="Add a regression test\nRerun the focused suite",
        )
    )
    assert "Review: needs_changes" in needs_changes
    assert "Review Note" in needs_changes
    assert "Add a regression test" in needs_changes
    assert "Rerun the focused suite" in needs_changes

    running = frame(BotTask(task_id="t1", bot_id="b", title="Review me", prompt="Do the work", status="running"))
    assert "Review:" not in running
    assert "Review Note" not in running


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

    # Default concurrency is 5 across built-in roles.
    assert editor._concurrency.text == "5"

    # Fill name, cycle role across built-in presets to 'reviewer' (default perm 'safe', concurrency 5), and submit.
    editor._name.set_text("Audit Bot")
    editor._active_row = 2
    h.focus(editor)
    h.app.dispatch(KeyEvent(key="right"))
    assert editor._roles[editor._role_idx].name == "implementer"
    h.app.dispatch(KeyEvent(key="right"))
    assert editor._roles[editor._role_idx].name == "reviewer"
    assert editor._concurrency.text == "5"

    editor._active_row = 5
    h.focus(editor._prompt)
    h.app.dispatch(KeyEvent(key="enter"))
    assert len(submitted) == 1
    assert submitted[0].name == "Audit Bot"
    assert submitted[0].role == "reviewer"
    assert submitted[0].worker_permission == "safe"
    assert submitted[0].max_concurrency == 5
    assert submitted[0].custom_prompt == "Line 1\nLine 2"

    # Cycling to Custom enables typing any custom role slug inline.
    editor._active_row = 2
    h.focus(editor)
    for _ in range(8):
        if editor._is_custom_role:
            break
        h.app.dispatch(KeyEvent(key="right"))
    assert editor._is_custom_role
    assert "Custom" in h.text()
    h.app.dispatch(KeyEvent(key="tab"))
    assert editor._active_row == 6
    editor._custom_role.set_text("release-lead")
    assert editor.submit() is True
    assert submitted[-1].role == "release-lead"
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
    assert await _eventually(lambda: coordinator.get_task(bot.bot_id, t2.task_id).status == "completed")
    assert await _eventually(lambda: wb.bots[bot.bot_id].running_tasks == 1)

    # Renaming the Bot via /bot edit updates BotTasksPanel.title dynamically on refresh!
    assert app.submit(f'/bot edit {bot.bot_id} --name "Renamed Planner"')
    assert app.task is not None
    await asyncio.wait_for(app.task, 5)
    assert app._right_panel_provider is not None
    assert await _eventually(lambda: app._right_panel_provider.title == "Renamed Planner · Tasks")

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
    assert await _eventually(lambda: cold_app._workbench is not None and bot.bot_id in cold_app._workbench.bots)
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


async def test_bot_tasks_panel_shortcuts_colors_and_sidebar_delete_edit(tmp_path: Path):
    from zettcode.app.plugins import load_terminal_plugins
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.tui import DARK

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, stopped, _wakeups = _make_coordinator(tmp_path)
    set_bot_coordinator(coordinator)
    bot = coordinator.create_bot("Builder", repo, bot_id="builder", role="orchestrator", worker_permission="safe")
    t1 = await coordinator.submit_task(bot.bot_id, "Compile", "Compile binary", task_id="t1")
    await coordinator.submit_task(bot.bot_id, "Package", "Package archive", task_id="t2", depends_on=["t1"])
    t3 = await coordinator.submit_task(bot.bot_id, "Lint", "Run linter", task_id="t3")
    await coordinator.cancel_task(bot.bot_id, t3.task_id, reason="superseded")

    # Verify BotTasksWidget renders Bot role/permission strip, distinct semantic colors, and clear shortcut footers.
    edits: list[str] = []
    ctx = RightPanelContext(
        session_id="sess-builder",
        mode=MODE_BOT,
        bot_id=bot.bot_id,
        workspace=repo,
        open_modal=lambda _w: None,
        notify=lambda _m: None,
        request_refresh=lambda: None,
        close_modal=lambda: None,
    )
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator, on_edit_bot=edits.append)
    widget = panel.build(ctx)
    assert isinstance(widget, BotTasksWidget)

    h = Harness(widget, width=36, height=18)
    h.focus(None)
    assert await _eventually(lambda: "orchestrator" in h.text())
    unfocused_frame = h.text()
    assert "orchestrator" in unfocused_frame
    assert "safe" in unfocused_frame
    assert "focus" in unfocused_frame and "hide" in unfocused_frame
    assert "view" in unfocused_frame and "cancel" in unfocused_frame
    assert "msg" not in unfocused_frame

    h.focus(widget)
    focused_frame = h.text()
    assert "↑↓ nav" in focused_frame and "Enter view" in focused_frame and "c cancel" in focused_frame
    assert "r sync" in focused_frame and "e edit" in focused_frame and "Esc back" in focused_frame
    assert "msg" not in focused_frame

    # Pressing 'e' inside the Bot Tasks panel triggers on_edit_bot.
    h.press("e")
    assert edits == [bot.bot_id]

    # Semantic color check: running glyph uses accent_bright, pending uses warning, cancelled uses muted.
    assert widget._task_glyph(coordinator.get_task(bot.bot_id, t1.task_id))[1] == DARK.accent_bright
    assert widget._task_glyph(coordinator.get_task(bot.bot_id, "t2"))[1] == DARK.warning
    assert widget._task_glyph(coordinator.get_task(bot.bot_id, t3.task_id))[1] == DARK.muted

    # End-to-end: pressing 'e' on a Bot row in the left sidebar opens BotEditorPage;
    # pressing 'd' opens Delete Bot confirmation dialog and deleting collapses the right sidebar.
    config = ZettCodeConfig(
        workspace=repo,
        models=(ModelConfig(model="gpt-5", token="test-token"),),
        plugins_dir=tmp_path / "plugins",
    )
    plugins = load_terminal_plugins(config)
    app = build_app(plugins=plugins)
    app.client.workspace = repo
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(130, 32)
    app.app.mount()
    await app.open_bot_session(bot.bot_id, workspace=repo, name=bot.name)
    assert app._right_panel_visible is True
    assert await _eventually(lambda: bot.bot_id in app._ensure_workbench().bots)

    app._toggle_sidebar()
    assert app._sidebar is not None
    app.app.focus(app._sidebar)
    app._sidebar._selected = ("bot", repo.resolve(), bot.bot_id)
    app.app.dispatch(TextEvent(text="e"))
    assert await _eventually(lambda: app.app.screens.top.name == "page")
    app.close_page()

    app.app.focus(app._sidebar)
    app._sidebar._selected = ("bot", repo.resolve(), bot.bot_id)
    app.app.dispatch(TextEvent(text="d"))
    assert await _eventually(lambda: app.app.screens.top.name == "page")
    from zettcode.tui import ConfirmDialog

    dialog = app.app.focused_widget()
    assert isinstance(dialog, ConfirmDialog)
    assert dialog.current_action is not None and dialog.current_action.label == "Cancel"
    app.app.dispatch(KeyEvent(key="enter"))
    assert app.app.screens.top.name != "page"
    assert coordinator.registry.find(bot.bot_id) is not None

    # Open Delete Bot modal again, explicitly select "Delete Bot" (index 0), and confirm.
    app.app.focus(app._sidebar)
    app._sidebar._selected = ("bot", repo.resolve(), bot.bot_id)
    app.app.dispatch(TextEvent(text="d"))
    assert await _eventually(lambda: app.app.screens.top.name == "page")
    app.app.dispatch(KeyEvent(key="right"))  # wraps from Cancel to Delete Bot (index 0)
    app.app.dispatch(KeyEvent(key="enter"))
    # The delete runs in the background: wait for the record to go and for the shell to drop the Bot with it.
    assert await _eventually(
        lambda: (
            coordinator.registry.find(bot.bot_id) is None
            and bot.bot_id not in (app._workbench.bots if app._workbench is not None else {})
            and app._right_panel_visible is False
        )
    )
    assert len(stopped) >= 1
    await app._stop_workbench()


def test_a_windows_path_in_bot_command_arguments_keeps_its_backslashes():
    from zettcode.bots.plugin import parse_bot_command_args, parse_dispatch_args

    sub, pos, opts = parse_bot_command_args(r"new Planner --workspace C:\work\repo --concurrency 2")
    assert sub == "new"
    assert pos == ["Planner"]
    assert opts == {"workspace": r"C:\work\repo", "concurrency": "2"}

    # A backslash before whitespace, a quote or another backslash still escapes it.
    sub, pos, opts = parse_bot_command_args(r"dispatch Fix\ it :: echo a\ b")
    assert sub == "dispatch" and opts == {}
    assert parse_dispatch_args(pos) == ("Fix it", "echo a b")


async def test_dispatch_flags_after_separator_narrow_panel_and_cross_workspace_driver_mode(tmp_path: Path):
    from zettcode.app.agent.session_driver import NativeServerDriver
    from zettcode.bots.plugin import parse_bot_command_args, parse_dispatch_args

    # Flags after `::` in `/bot dispatch` MUST remain verbatim inside the prompt (not parsed as options!).
    sub, pos, opts = parse_bot_command_args("dispatch --bot-id b1 Run tests :: pytest --cov --maxfail=1")
    assert sub == "dispatch"
    assert opts == {"bot_id": "b1"}
    title, prompt = parse_dispatch_args(pos)
    assert title == "Run tests"
    assert prompt == "pytest --cov --maxfail=1"

    sub2, pos2, opts2 = parse_bot_command_args("dispatch Fix :: git diff --stat")
    assert sub2 == "dispatch" and opts2 == {}
    assert parse_dispatch_args(pos2) == ("Fix", "git diff --stat")

    # Narrow/compact BotTasksWidget renders cleanly without crashing.
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, _stopped, _wakeups = _make_coordinator(tmp_path)
    bot = coordinator.create_bot("Compact", repo, bot_id="compact")
    ctx = RightPanelContext(
        session_id="s1",
        mode=MODE_BOT,
        bot_id=bot.bot_id,
        workspace=repo,
        open_modal=lambda _w: None,
        notify=lambda _m: None,
        request_refresh=lambda: None,
        close_modal=lambda: None,
    )
    widget = BotTasksPanel(coordinator_provider=lambda: coordinator).build(ctx)
    compact_h = Harness(widget, width=22, height=8)
    assert await _eventually(lambda: "RUNNING" in compact_h.text())

    # NativeServerDriver forwards mode="bot" and bot_id when creating a remote cross-workspace session.
    recorded_new: list[dict[str, Any]] = []

    class _FakeWorker:
        async def new_session(self, **kwargs: Any) -> str:
            recorded_new.append(kwargs)
            return "remote-bot-sid-1"

        async def get_settings(self, **_kwargs: Any) -> dict[str, Any]:
            return {"permission": "full"}

    class _FakePool:
        async def acquire(self, _ws: Path) -> _FakeWorker:
            return _FakeWorker()

    bound_events: list[tuple[str, str]] = []

    class _FakeSink:
        def on_session_bound(self, key: str, sid: str) -> None:
            bound_events.append((key, sid))

        def on_permission(self, _key: str, _perm: str) -> None:
            pass

    driver = NativeServerDriver(
        "draft:bot:compact:1",
        repo,
        SimpleNamespace(),  # type: ignore[arg-type]
        _FakePool(),  # type: ignore[arg-type]
        _FakeSink(),  # type: ignore[arg-type]
        mode=MODE_BOT,
        bot_id=bot.bot_id,
    )
    _worker, created_sid = await driver._ensure_worker_and_session()
    assert created_sid == "remote-bot-sid-1"
    assert recorded_new == [{"pin": True, "mode": MODE_BOT, "bot_id": bot.bot_id}]
    assert bound_events == [("draft:bot:compact:1", "remote-bot-sid-1")]
    await coordinator.aclose()


def test_bot_tools_presenter_renders_table_and_cards_and_registers_via_plugin():
    from zettcode.bots import BotToolsPresenter
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.tui import DARK

    presenter = BotToolsPresenter()

    list_payload = json.dumps(
        {
            "bot_id": "planner",
            "counts": {"running": 1, "pending": 1, "completed": 1, "failed": 0, "cancelled": 0, "total": 3},
            "tasks": [
                {
                    "task_id": "t-001",
                    "title": "Add pagination",
                    "status": "running",
                    "branch": "bot/planner/page",
                    "depends_on": [],
                },
                {
                    "task_id": "t-002",
                    "title": "Update docs",
                    "status": "pending",
                    "branch": None,
                    "depends_on": ["t-001"],
                },
                {
                    "task_id": "t-000",
                    "title": "Audit indexes",
                    "status": "completed",
                    "branch": "bot/planner/idx",
                    "depends_on": [],
                },
            ],
        }
    )
    list_entry = ToolEntry(
        id=1,
        call_id="c1",
        tool=BOT_LIST_TASKS_TOOL,
        title="bot_list_tasks",
        text=list_payload,
        status=EntryStatus.COMPLETED,
        duration=0.12,
    )
    assert presenter.handle(list_entry, lambda _e: None) is presenter  # type: ignore[arg-type,return-value]
    from zettcode.tui import NERD_ICONS, UNICODE_ICONS, use_icons

    rendered_list = "\n".join(line.text for line in presenter.lines(list_entry, 88, DARK, 0))
    assert "Bot Tasks planner" in rendered_list
    assert (
        "ID" in rendered_list and "STATUS" in rendered_list and "TITLE" in rendered_list and "BRANCH" in rendered_list
    )
    assert (
        "t-001" in rendered_list
        and f"{NERD_ICONS.task_running} running" in rendered_list
        and "Add pagination" in rendered_list
    )
    assert (
        "t-002" in rendered_list and f"{NERD_ICONS.task_pending} pending" in rendered_list and "t-001" in rendered_list
    )
    assert "t-000" in rendered_list and f"{NERD_ICONS.task_completed} done" in rendered_list

    with use_icons(UNICODE_ICONS):
        uni_list = "\n".join(line.text for line in presenter.lines(list_entry, 88, DARK, 0))
    assert f"{UNICODE_ICONS.task_running} running" in uni_list
    assert f"{UNICODE_ICONS.task_pending} pending" in uni_list
    assert f"{UNICODE_ICONS.task_completed} done" in uni_list

    dispatch_entry = ToolEntry(
        id=2,
        call_id="c2",
        tool=BOT_DISPATCH_TASK_TOOL,
        title="bot_dispatch_task",
        text=json.dumps(
            {
                "task_id": "t-001",
                "title": "Add pagination",
                "status": "running",
                "branch": "bot/planner/page",
                "daemon_session_id": "daemon-9",
                "worktree_path": "/tmp/wt/t-001",
                "depends_on": [],
            }
        ),
        status=EntryStatus.COMPLETED,
        duration=0.4,
    )
    rendered_dispatch = "\n".join(line.text for line in presenter.lines(dispatch_entry, 88, DARK, 0))
    assert "Dispatch Task Add pagination" in rendered_dispatch
    assert "id: t-001" in rendered_dispatch and "worker: daemon-9" in rendered_dispatch

    cancel_entry = ToolEntry(
        id=3,
        call_id="c3",
        tool=BOT_CANCEL_TASK_TOOL,
        title="bot_cancel_task",
        text=json.dumps({"task_id": "t-001", "title": "Add pagination", "status": "cancelled", "error": "superseded"}),
        status=EntryStatus.COMPLETED,
    )
    rendered_cancel = "\n".join(line.text for line in presenter.lines(cancel_entry, 88, DARK, 0))
    assert "Cancel Task t-001 · Add pagination" in rendered_cancel
    assert "Reason: superseded" in rendered_cancel


async def test_round7_bot_command_extension_point_and_separate_status_sections(tmp_path: Path):
    """Verify mode-scoped Bot command extension point, separated status sections, and accurate cancel reporting."""
    from zettcode.app.plugins import load_terminal_plugins
    from zettcode.app.ui.input_surface import BlockedCommandRoute, HostCommandRoute
    from zettcode.bots.extension import BOT_CANCEL_TASK_TOOL
    from zettcode.bots.plugin import render_tasks_markdown
    from zettcode.bots.presenters import BotToolsPresenter
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.plugin_api import EntryStatus, ToolEntry
    from zettcode.tui import DARK

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, _stopped, _wakeups = _make_coordinator(tmp_path)
    set_bot_coordinator(coordinator)
    bot = coordinator.create_bot("Release Bot", repo, bot_id="relbot", max_concurrency=3)
    t_done = await coordinator.submit_task(bot.bot_id, "Done job", "Do it", task_id="t1")
    await coordinator.handle_worker_message(t_done.daemon_session_id or "", "All green")
    t_fail = await coordinator.submit_task(bot.bot_id, "Broken job", "Break", task_id="t2")
    await coordinator.handle_worker_message(t_fail.daemon_session_id or "", "The turn failed: boom")
    t_canc = await coordinator.submit_task(bot.bot_id, "Stopped job", "Stop", task_id="t3")
    await coordinator.cancel_task(bot.bot_id, t_canc.task_id, reason="no longer needed")

    # 1. BotTasksWidget and render_tasks_markdown separate COMPLETED, FAILED, and CANCELLED sections.
    ctx = RightPanelContext(
        session_id="sess-rel",
        mode=MODE_BOT,
        bot_id=bot.bot_id,
        workspace=repo,
        open_modal=lambda _w: None,
        notify=lambda _m: None,
        request_refresh=lambda: None,
        close_modal=lambda: None,
    )
    widget = BotTasksPanel(coordinator_provider=lambda: coordinator).build(ctx)
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=38, height=24)
    assert await _eventually(lambda: "COMPLETED (1)" in harness.text())
    frame = harness.text()
    assert "COMPLETED (1)" in frame
    assert "FAILED (1)" in frame
    assert "CANCELLED (1)" in frame

    md = render_tasks_markdown(coordinator, bot.bot_id)
    assert "**Completed**" in md and "**Failed**" in md and "**Cancelled**" in md

    # 2. BotToolsPresenter reports actual status on cancel (not hardcoded cancelled).
    presenter = BotToolsPresenter()
    already_done_entry = ToolEntry(
        id=9,
        call_id="c9",
        tool=BOT_CANCEL_TASK_TOOL,
        title="bot_cancel_task",
        text=json.dumps({"task_id": "t1", "title": "Done job", "status": "completed", "summary": "All green"}),
        status=EntryStatus.COMPLETED,
    )
    from zettcode.tui import NERD_ICONS

    rendered_cancel = "\n".join(line.text for line in presenter.lines(already_done_entry, 80, DARK, 0))
    assert "completed" in rendered_cancel
    assert f"{NERD_ICONS.task_cancelled} cancel" not in rendered_cancel

    # 3. Mode-scoped Bot command plugin extension point (`register_bot_command` + `Subcommand.modes`).
    config = ZettCodeConfig(
        workspace=repo,
        models=(ModelConfig(model="gpt-5", token="test-token"),),
        plugins_dir=tmp_path / "plugins",
    )
    plugins = load_terminal_plugins(config)
    app = build_app(plugins=plugins)
    app.client.workspace = repo
    app._workspaces_file = tmp_path / "workspaces.json"
    app.app.resize(130, 32)
    app.app.mount()

    # In general mode: Bot-only commands (/tasks, /dispatch, /cancel) are hidden from completion & blocked on submit,
    # and /bot subcommands hide tasks/dispatch/cancel.
    gen_surface = app._input_surface()
    gen_slashes = {item.value for item in gen_surface.slash_items("/")}
    assert "/bot" in gen_slashes
    assert "/tasks" not in gen_slashes
    assert "/dispatch" not in gen_slashes
    assert "/cancel" not in gen_slashes
    gen_bot_subs = {item.value for item in gen_surface.subcommand_items("/bot", "")}
    assert {"list", "new", "edit", "open", "delete"} <= gen_bot_subs
    assert not ({"tasks", "dispatch", "cancel"} & gen_bot_subs)
    assert isinstance(gen_surface.route_submit("/dispatch Foo :: Bar"), BlockedCommandRoute)

    from zettcode.bots.tui_plugin import BotsTuiPlugin
    from zettcode.plugin_api.commands import CommandContext

    handler = BotsTuiPlugin(coordinator_provider=lambda: coordinator)._handle_bot_command
    for arg in (f"tasks {bot.bot_id}", f"cancel {bot.bot_id} t3", f"dispatch --bot-id {bot.bot_id} Try :: Run"):
        result = await handler(CommandContext(argument=arg, ui=app, host=app))
        assert result.notification.endswith("is only available in bot sessions.")
    assert len(coordinator.list_tasks(bot.bot_id)) == 3

    # Side effects that hit a contended ledger/registry lock are reported, not raised out of the TUI.
    def contended(*args, **kwargs):
        raise OSError("Bot registry lock timed out")

    from unittest.mock import patch

    with patch.object(coordinator, "create_bot", contended):
        result = await handler(CommandContext(argument="new Waiting", ui=app, host=app))
    assert result.notification == "Bot registry lock timed out"

    # In Bot mode: /tasks, /dispatch, /cancel appear in completion & route cleanly, and /bot shows all subcommands!
    await app.open_bot_session(bot.bot_id, workspace=repo, name=bot.name)
    bot_surface = app._input_surface()
    bot_slashes = {item.value for item in bot_surface.slash_items("/")}
    assert {"/bot", "/tasks", "/dispatch", "/cancel"} <= bot_slashes
    bot_subs = {item.value for item in bot_surface.subcommand_items("/bot", "")}
    assert {"list", "new", "edit", "open", "delete", "tasks", "dispatch", "cancel"} <= bot_subs
    assert isinstance(bot_surface.route_submit("/tasks"), HostCommandRoute)
    await app._stop_workbench()


async def test_round9_detail_async_custom_store_and_cancel_worktree_warning(tmp_path: Path, monkeypatch):
    """Round 9 regression: async BotTaskDetailWidget uses custom store_root and cancel reports worktree warning."""
    from zett_agent.messages import AssistantMessage, UserMessage

    from zettcode.bots.panel import BotTaskDetailWidget, BotTasksPanel, BotTasksWidget
    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.plugin_api.right_panel import RightPanelContext
    from zettcode.sdk.bot_runner import BotCoordinator, TaskCancelWorktreeError
    from zettcode.sdk.bot_tasks import BotTaskStore
    from zettcode.sdk.bots import BotRegistry
    from zettcode.sdk.worktrees import WorktreeManager

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    custom_store = tmp_path / "custom-store"
    wt_dir = tmp_path / "wt" / "asyncbot" / "t1"
    wt_dir.mkdir(parents=True)

    from zettcode.config import ZettCodeConfig

    monkeypatch.setattr(
        "zettcode.config.load_config",
        lambda workspace, **kwargs: ZettCodeConfig(workspace=workspace, models=(), store=custom_store),
    )
    wt_store = SessionPersistenceMixin(workspace=wt_dir, root=custom_store)
    await wt_store.append("d-async-1", "r1", UserMessage(content="Inspect custom store"))
    await wt_store.append("d-async-1", "r1", AssistantMessage(content="Loaded cleanly off-thread"))

    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "wt")
    bot = registry.create("AsyncBot", repo, bot_id="asyncbot")
    tasks.enqueue("asyncbot", "Custom Store Task", "Inspect custom store", task_id="t1", bot_generation=bot.generation)
    task = tasks.mark_running(
        "asyncbot", "t1", worktree_path=wt_dir, branch="bot/asyncbot/t1", daemon_session_id="d-async-1"
    )

    coord = BotCoordinator(registry=registry, tasks=tasks, worktrees=worktrees)
    opened_modals: list[object] = []
    notices: list[str] = []
    ctx = RightPanelContext(
        session_id="s-async",
        mode=MODE_BOT,
        bot_id=bot.bot_id,
        workspace=repo,
        open_modal=opened_modals.append,
        notify=notices.append,
        request_refresh=lambda: None,
        close_modal=lambda: None,
    )
    panel = BotTasksPanel(coordinator_provider=lambda: coord)
    widget = panel.build(ctx)
    assert isinstance(widget, BotTasksWidget)
    widget._open_details(task, initial_tab="log")
    assert len(opened_modals) == 1
    detail = opened_modals[0]
    assert isinstance(detail, BotTaskDetailWidget)
    # Async load completes in background thread and reads the custom store transcript/log.
    assert detail._load_task is not None
    await asyncio.wait_for(detail._load_task, 5.0)
    loaded_transcript = detail._transcript
    assert loaded_transcript is not None
    assert [message.text for message in loaded_transcript.messages] == [
        "Inspect custom store",
        "Loaded cleanly off-thread",
    ]
    rendered = Harness(detail, width=80, height=20).text()
    assert "2 Log" in rendered
    assert "Inspect custom store" not in rendered
    assert "Loaded cleanly off-thread" not in rendered

    # `_schedule_cancel` catching `TaskCancelWorktreeError` notifies cancellation succeeded with a worktree warning.
    async def raise_wt_warn(*_a: object, **_kw: object) -> object:
        raise TaskCancelWorktreeError(
            tasks.mark_cancelled("asyncbot", "t1", reason="panel") or task,
            OSError("busy worktree"),
        )

    coord.cancel_task = raise_wt_warn  # type: ignore[method-assign]
    widget._schedule_cancel(task)
    assert widget._background_tasks
    await asyncio.gather(*list(widget._background_tasks))
    assert any("Cancelled task t1" in msg and "worktree cleanup failed" in msg for msg in notices)
    widget.on_unmount()

    # Round 10 #5: Failing transcript loader fails once (no infinite per-frame retry) and retries only on `r`.
    load_calls = 0

    def failing_loader(_t: object) -> object:
        nonlocal load_calls
        load_calls += 1
        raise OSError("disk unreachable")

    err_detail = BotTaskDetailWidget(
        task,
        on_close=lambda: None,
        initial_tab="log",
        transcript_loader=failing_loader,  # type: ignore[arg-type]
    )
    assert err_detail._load_task is not None
    await asyncio.wait_for(err_detail._load_task, 5.0)
    assert load_calls == 1
    err_h = Harness(err_detail, width=80, height=16)
    first_frame = err_h.text()
    second_frame = err_h.text()
    assert "disk unreachable" in first_frame and "Press r to retry" in second_frame
    assert load_calls == 1
    # Pressing `r` manually triggers one explicit retry.
    err_h.write("r")
    assert err_detail._load_task is not None
    await asyncio.wait_for(err_detail._load_task, 5.0)
    assert load_calls == 2
    err_detail.on_unmount()
    assert err_detail._load_task is None

    # Round 10 #4: `bot_cancel_task` LLM tool returns `status: "cancelled"` + `warning` on `TaskCancelWorktreeError`.
    from zettcode.bots.extension import BotOrchestratorExtension

    ext = BotOrchestratorExtension(coordinator_provider=lambda: coord)
    cancel_tool = ext._cancel_tool(bot.bot_id)
    tool_raw = await cancel_tool.handler(task_id="t1", cleanup_worktree=True)
    tool_payload = json.loads(tool_raw)
    assert tool_payload["task_id"] == "t1"
    assert tool_payload["status"] == "cancelled"
    assert "busy worktree" in tool_payload["worktree_error"]
    assert "worktree" in tool_payload["warning"]

    # Round 11 #5: BotToolsPresenter renders `Warning:` on cancel card when worktree cleanup warned.
    from zettcode.bots.presenters import BotToolsPresenter
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.tui import DARK

    presenter = BotToolsPresenter()
    warn_entry = ToolEntry(
        id=10,
        call_id="c10",
        tool=cancel_tool.name,
        title=cancel_tool.name,
        text=tool_raw,
        status=EntryStatus.COMPLETED,
    )
    rendered_warn = "\n".join(line.text for line in presenter.lines(warn_entry, 80, DARK, 0))
    assert "Warning:" in rendered_warn and "worktree" in rendered_warn

    await coord.aclose()


async def test_bot_tasks_panel_and_editor_respect_nerd_and_unicode_icon_sets(tmp_path: Path):
    """BotTasksWidget and BotEditorPage paint role-specific Nerd icons and switch cleanly to Unicode fallback."""
    from zettcode.bots.editor import BotEditorPage
    from zettcode.tui import NERD_ICONS, UNICODE_ICONS

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, _stopped, _wakeups = _make_coordinator(tmp_path)
    bot = coordinator.create_bot("Audit Bot", repo, bot_id="audit", role="reviewer", max_concurrency=4)
    await coordinator.submit_task(bot.bot_id, "Audit auth", "Check auth", task_id="t1", branch="bot/audit/auth")

    ctx = RightPanelContext(
        session_id="sess-audit",
        mode=MODE_BOT,
        bot_id=bot.bot_id,
        workspace=repo,
        open_modal=lambda _w: None,
        notify=lambda _m: None,
        request_refresh=lambda: None,
        close_modal=lambda: None,
    )
    widget = BotTasksPanel(coordinator_provider=lambda: coordinator).build(ctx)
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=38, height=18)
    assert await _eventually(lambda: "Audit auth" in harness.text())

    nerd_frame = harness.text()
    assert f"{NERD_ICONS.task_running} 1/4" in nerd_frame
    assert f"{NERD_ICONS.bot_reviewer} reviewer" in nerd_frame
    assert f"{NERD_ICONS.folder} repo" in nerd_frame
    assert f"{NERD_ICONS.branch} auth" in nerd_frame
    assert f"{NERD_ICONS.chevron_down} RUNNING (1/4)" in nerd_frame

    harness.app.icons = UNICODE_ICONS
    uni_frame = harness.text()
    assert f"{UNICODE_ICONS.task_running} 1/4" in uni_frame
    assert f"{UNICODE_ICONS.bot_reviewer} reviewer" in uni_frame
    assert f"{UNICODE_ICONS.folder} repo" in uni_frame
    assert f"{UNICODE_ICONS.branch} auth" in uni_frame
    assert f"{UNICODE_ICONS.chevron_down} RUNNING (1/4)" in uni_frame

    editor = BotEditorPage(default_workspace=repo, existing=bot, on_submit=lambda _d: None, on_cancel=lambda: None)
    ed_harness = Harness(editor, width=72, height=16)
    ed_nerd = ed_harness.text()
    assert f"{NERD_ICONS.bot} Edit Bot: Audit Bot" in ed_nerd
    assert f"{NERD_ICONS.bot_reviewer} Code Reviewer (reviewer)" in ed_nerd

    ed_harness.app.icons = UNICODE_ICONS
    ed_uni = ed_harness.text()
    assert f"{UNICODE_ICONS.bot} Edit Bot: Audit Bot" in ed_uni
    assert f"{UNICODE_ICONS.bot_reviewer} Code Reviewer (reviewer)" in ed_uni

    await coordinator.aclose()
