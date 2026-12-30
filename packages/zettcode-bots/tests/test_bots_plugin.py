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
    REVIEWER_ROLE,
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
    BOT_DELETE_TASK_TOOL,
    BOT_DISPATCH_TASK_TOOL,
    BOT_GET_TASK_TOOL,
    BOT_LIST_TASKS_TOOL,
    BOT_UPDATE_TASK_TOOL,
)
from zettcode.plugin_api.commands import CommandHost
from zettcode.plugin_api.right_panel import RightPanelContext
from zettcode.sdk.bot_runner import BotCoordinator, WorkerMessage, WorkerTranscript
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


class _FakeClient:
    """Minimal hosted Bot client: records the dispatch brief and reports direct delivery."""

    def __init__(self, session_id: str) -> None:
        self.session = SimpleNamespace(id=session_id)
        self.sent: list[tuple[str, str, bool, str]] = []

    async def send(
        self,
        to: str,
        text: str,
        *,
        direct: bool = False,
        mode: str = "steer",
        images: Any = (),
    ) -> Any:
        del images
        self.sent.append((to, text, direct, mode))
        return SimpleNamespace(direct=True)


def _bind_client(coordinator: BotCoordinator, bot_id: str, session_id: str) -> _FakeClient:
    client = _FakeClient(session_id)
    coordinator.bind_host(bot_client=lambda bot: client if bot.bot_id == bot_id else None)
    return client


def _make_coordinator(
    tmp_path: Path,
    *,
    clock: Callable[[], float] | None = None,
    store_root: Path | None = None,
) -> tuple[BotCoordinator, list[str]]:
    counter = 0
    stopped: list[str] = []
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
            model=kwargs.get("model"),
            effort=kwargs.get("effort"),
        )
        live_daemons[sid] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        stopped.append(sid)
        live_daemons.pop(sid, None)
        return "stopped"

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks", clock=clock),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=fake_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live_daemons.values()),
        store_root=store_root,
    )
    return coordinator, stopped


def _context(
    repo: Path,
    bot_id: str,
    *,
    open_modal: Callable[[Widget], None] | None = None,
    notify: Callable[[str], None] | None = None,
    refresh: Callable[[], None] | None = None,
    close_modal: Callable[[], None] | None = None,
    open_session: Callable[[str], bool] | None = None,
) -> RightPanelContext:
    return RightPanelContext(
        session_id=f"sess-{bot_id}",
        mode=MODE_BOT,
        bot_id=bot_id,
        workspace=repo,
        open_modal=open_modal or (lambda _w: None),
        notify=notify or (lambda _m: None),
        request_refresh=refresh or (lambda: None),
        close_modal=close_modal or (lambda: None),
        open_session=open_session,
    )


@pytest.fixture(autouse=True)
def _clean_shared_coordinator():
    reset_bot_coordinator()
    yield
    reset_bot_coordinator()


class _StubCommandHost(CommandHost):
    """Minimal :class:`CommandHost` test double implementing abstract methods with optional hook overrides."""

    def __init__(
        self,
        *,
        on_cleanup: Callable[[Callable[[], None]], None] | None = None,
        on_async_cleanup: Callable[[Callable[[], Any]], None] | None = None,
        on_sync_bots: Callable[[Any], None] | None = None,
        bot_client: Callable[[str], Any] | None = None,
    ) -> None:
        self._on_cleanup = on_cleanup
        self._on_async_cleanup = on_async_cleanup
        self._on_sync_bots = on_sync_bots
        self._bot_client = bot_client

    @property
    def client(self) -> Any:
        return SimpleNamespace(workspace=Path.cwd(), session=SimpleNamespace(id="stub", mode=MODE_GENERAL, bot_id=None))

    @property
    def commands(self) -> tuple[Any, ...]:
        return ()

    @property
    def agent(self) -> Any:
        return SimpleNamespace()

    @property
    def transcript(self) -> Any:
        return SimpleNamespace()

    def close_page(self) -> None:
        pass

    def request_layout(self) -> None:
        pass

    async def wait_for_frame(self) -> None:
        pass

    def offer(self, command: str) -> None:
        del command

    def quit(self) -> None:
        pass

    def select_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        del session_id, allow_foreground

    async def resume_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        del session_id, allow_foreground

    async def fork_session(self) -> str:
        return "fork"

    def run_operation(self, label: str, operation: Callable[[], Any]) -> None:
        del label, operation

    @property
    def draft(self) -> str:
        return ""

    def set_draft(self, text: str) -> None:
        del text

    async def rename_session(self, title: str) -> str:
        return title

    async def run_continue(self) -> None:
        pass

    async def run_side_question(self, question: str, *, draft: str | None = None) -> None:
        del question, draft

    async def prompt(self, text: str, *, shown: str | None = None, cache: str | None = None) -> bool:
        del text, shown, cache
        return False

    def change_model(self, name: Any) -> Any:
        return name

    def select_model(self, name: Any) -> None:
        del name

    def change_effort(self, name: str) -> str:
        return name

    def change_permission(self, name: str) -> str:
        return name

    def add_workbench_cleanup(self, callback: Callable[[], None]) -> None:
        if self._on_cleanup is not None:
            self._on_cleanup(callback)

    def add_workbench_async_cleanup(self, callback: Callable[[], Any]) -> None:
        if self._on_async_cleanup is not None:
            self._on_async_cleanup(callback)

    def sync_bot_entries(self, bots: Any) -> None:
        if self._on_sync_bots is not None:
            self._on_sync_bots(bots)

    def bot_session_client(self, bot_id: str) -> Any:
        if self._bot_client is not None:
            return self._bot_client(bot_id)
        return None


async def test_tui_teardown_drains_host_tasks_without_closing_shared_coordinator(tmp_path: Path, monkeypatch):
    from zettcode.bots.tui_plugin import BotsTuiPlugin

    coordinator, _stopped = _make_coordinator(tmp_path)
    plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    cleanups: list[Callable[[], None]] = []
    async_cleanups: list[Callable[[], Any]] = []

    async def reject_close() -> None:
        pytest.fail("The shell does not own the coordinator")

    monkeypatch.setattr(coordinator, "aclose", reject_close)
    host = _StubCommandHost(
        on_cleanup=cleanups.append,
        on_async_cleanup=async_cleanups.append,
    )
    plugin._attach_shell(host)
    for cleanup in cleanups:
        cleanup()
    for cleanup_async in async_cleanups:
        await asyncio.wait_for(cleanup_async(), 5)


async def test_mode_gated_extension_injects_prompt_and_tools_only_in_bot_mode(tmp_path: Path):
    coordinator, stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    bot = coordinator.create_bot(
        "Planner",
        repo,
        bot_id="planner",
        role="orchestrator",
        max_concurrency=2,
        custom_prompt="Always write unit tests.",
        session_id="sess-planner",
    )
    _bind_client(coordinator, bot.bot_id, "sess-planner")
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

    # Bot mode: injects the static role + custom_prompt + concurrency policy and registers all six tools.
    # The mutable task list is attached to the user turn instead (see test_bot_prompt_cache.py).
    bot_ctx = _FakeRunContext({SESSION_MODE_KEY: MODE_BOT, BOT_ID_KEY: bot.bot_id})
    await ext.on_state(bot_ctx)  # type: ignore[arg-type]
    await ext.on_tool(bot_ctx)  # type: ignore[arg-type]
    assert len(bot_ctx.state.messages) == 3
    injected = bot_ctx.state.messages[1].content
    assert "Planner" in injected
    assert "Always write unit tests." in injected
    assert ORCHESTRATOR_ROLE.title in injected
    assert "Keep at most 2 worker daemons running at once" in injected
    assert "advisory" in injected
    assert "user-assigned task" in injected
    assert "plain daemon" in injected
    assert "Current Worktree Tasks" not in injected
    assert "depends_on" not in injected
    assert "bot_review_task" not in injected
    assert "review gate" not in injected.lower()
    assert "Pending" not in injected
    from zettcode.bots.extension import BOT_SET_TITLE_TOOL

    assert set(bot_ctx.tools) == {
        BOT_DISPATCH_TASK_TOOL,
        BOT_LIST_TASKS_TOOL,
        BOT_GET_TASK_TOOL,
        BOT_UPDATE_TASK_TOOL,
        BOT_CANCEL_TASK_TOOL,
        BOT_DELETE_TASK_TOOL,
        BOT_SET_TITLE_TOOL,
    }
    assert "bot_review_task" not in bot_ctx.tools

    # Exercise the registered tools end-to-end.
    dispatched = json.loads(
        await bot_ctx.tools[BOT_DISPATCH_TASK_TOOL].handler(title="Fix bug", prompt="Fix the crash")
    )
    assert dispatched["status"] == "running"
    task_id = dispatched["task_id"]

    listed = json.loads(await bot_ctx.tools[BOT_LIST_TASKS_TOOL].handler())
    assert listed["tasks"][0]["task_id"] == task_id
    assert "counts" not in listed

    detail = json.loads(await bot_ctx.tools[BOT_GET_TASK_TOOL].handler(task_id=task_id))
    assert detail["prompt"] == "Fix the crash"
    assert detail["branch"].startswith(f"bot/planner/{task_id}")
    assert detail["daemon_session_id"] == "daemon-1"

    updated = json.loads(
        await bot_ctx.tools[BOT_UPDATE_TASK_TOOL].handler(task_id=task_id, status="completed", note="Verified")
    )
    assert updated["status"] == "completed" and updated["note"] == "Verified"

    cancelled = json.loads(await bot_ctx.tools[BOT_CANCEL_TASK_TOOL].handler(task_id=task_id))
    assert cancelled["status"] == "cancelled"
    assert stopped == ["daemon-1"]

    deleted = json.loads(await bot_ctx.tools[BOT_DELETE_TASK_TOOL].handler(task_id=task_id))
    assert deleted["task_id"] == task_id
    assert coordinator.list_tasks(bot.bot_id) == []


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
            model=kwargs.get("model"),
            effort=kwargs.get("effort"),
        )
        live_daemons[sid] = info
        return info

    async def fake_stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        live_daemons.pop(sid, None)
        return "stopped"

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=recording_spawn,
        stop_worker=fake_stop,
        list_workers=lambda: list(live_daemons.values()),
    )
    bot = coordinator.create_bot(
        "Planner",
        repo,
        bot_id="planner",
        role="orchestrator",
        max_concurrency=3,
        model="Bot-Model",
        effort="medium",
        session_id="sess-planner",
    )
    _bind_client(coordinator, bot.bot_id, "sess-planner")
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

    # Omitting the overrides (or passing blank strings) records and spawns the Bot's configured defaults.
    dispatched_default = json.loads(
        await dispatch_tool.handler(title="Default task", prompt="Use Bot defaults", model="  ", effort="")
    )
    assert dispatched_default["model"] == "Bot-Model"
    assert dispatched_default["effort"] == "medium"
    default_task = coordinator.tasks.get_task(bot.bot_id, dispatched_default["task_id"])
    assert default_task.model == "Bot-Model"
    assert default_task.effort == "medium"
    assert len(spawn_calls) == 2
    assert spawn_calls[1]["model"] == "Bot-Model"
    assert spawn_calls[1]["effort"] == "medium"

    # Omitted entirely (the common case) behaves the same way.
    dispatched_omitted = json.loads(await dispatch_tool.handler(title="Omitted task", prompt="Also use Bot defaults"))
    assert dispatched_omitted["model"] == "Bot-Model"
    assert dispatched_omitted["effort"] == "medium"
    assert len(spawn_calls) == 3
    assert spawn_calls[2]["model"] == "Bot-Model"
    assert spawn_calls[2]["effort"] == "medium"


async def test_bot_tasks_panel_renders_status_groups_two_line_rows_and_hides_empty_sections(tmp_path: Path):
    import threading

    ui_thread = threading.get_ident()
    now = [100.0]
    coordinator, _stopped = _make_coordinator(tmp_path, clock=lambda: now[0])
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", max_concurrency=1)
    store = coordinator.tasks

    now[0] = 110.0
    old = store.create_task(
        bot.bot_id,
        "Old task",
        "Old prompt",
        task_id="t-old",
        branch="bot/rel/old",
        model="Model-A",
        effort="low",
    )
    store.update_task(bot.bot_id, old.task_id, status="completed", note="old done")

    now[0] = 120.0
    new = store.create_task(
        bot.bot_id,
        "New task",
        "New prompt",
        task_id="t-new",
        branch="bot/rel/new",
        model="Model-A",
        effort="high",
    )
    store.update_task(bot.bot_id, new.task_id, status="completed")

    now[0] = 130.0
    running = store.create_task(
        bot.bot_id,
        "Build wheel",
        "Build release wheel",
        task_id="t-run",
        branch="bot/rel/secret-branch",
        worktree_path=tmp_path / "wt-run",
        daemon_session_id="daemon-run",
        model="Model-B",
        effort="medium",
    )
    now[0] = 140.0
    failed = store.create_task(bot.bot_id, "Broken task", "Break", task_id="t-fail", branch="bot/rel/fail")
    store.update_task(bot.bot_id, failed.task_id, status="failed", note="boom")

    list_tasks = coordinator.tasks.list_tasks

    def off_thread_list(*args: Any, **kwargs: Any) -> list[BotTask]:
        assert threading.get_ident() != ui_thread, "Task panel read the ledger on the UI thread"
        return list_tasks(*args, **kwargs)

    coordinator.tasks.list_tasks = off_thread_list  # type: ignore[method-assign]

    modals: list[Widget] = []
    notes: list[str] = []
    closed: list[bool] = []
    ctx = _context(
        repo, bot.bot_id, open_modal=modals.append, notify=notes.append, close_modal=lambda: closed.append(True)
    )
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    assert panel.matches(ctx) is True
    widget = panel.build(ctx)
    assert isinstance(widget, BotTasksWidget)
    assert await _eventually(lambda: panel.title == "Release · Tasks")

    h = Harness(widget, width=48, height=20)
    h.focus(widget)
    assert await _eventually(lambda: "RUNNING (1)" in h.text())
    frame = h.text()

    # Summary line is built from stored status counts, omitting zero categories.
    assert "1 running · 2 completed · 1 failed" in frame
    assert "cancelled" not in frame.split("\n")[0]
    # Empty CANCELLED section is hidden entirely; no empty placeholders.
    assert "CANCELLED" not in frame
    assert "No running tasks" not in frame and "No completed tasks" not in frame
    # Sections are in fixed order.
    assert frame.index("RUNNING (1)") < frame.index("COMPLETED (2)") < frame.index("FAILED (1)")
    # Two-line row: title on line 1, muted id · model · effort on line 2, never the branch.
    assert "Build wheel" in frame
    assert "t-run · Model-B · medium" in frame
    assert "secret-branch" not in frame
    # Newest first inside a status group.
    assert frame.index("t-new") < frame.index("t-old")
    # No removed meta strip / concurrency counter.
    assert "0/1" not in frame
    assert "orchestrator" not in frame and "worker_permission" not in frame

    # Selection survives a refresh and collapses/expands with the keyboard.
    widget._selected_task_id = running.task_id
    await asyncio.to_thread(lambda: None)
    widget._refresh_snapshot()
    await _eventually(lambda: widget._bot is not None and not widget._loading)
    rows, _, _ = widget._rows()
    selected = widget._selected_row(rows)
    assert selected is not None and selected.task is not None and selected.task.task_id == running.task_id

    h.press("left")
    assert "running" in widget._collapsed
    assert "Build wheel" not in h.text()
    assert "RUNNING (1)" in h.text(), "collapsed headers stay visible"
    h.press("right")
    assert "running" not in widget._collapsed
    assert "Build wheel" in h.text()
    h.press("right")
    assert widget._selected_task_id == running.task_id

    # Pressing i opens the detail modal for the selected task.
    h.press("i")
    assert len(modals) == 1
    detail = modals[0]
    assert isinstance(detail, BotTaskDetailWidget)
    assert detail.active_tab == "overview"
    if detail._load_task is not None:
        await asyncio.wait_for(detail._load_task, 5.0)
    detail_text = Harness(detail, width=64, height=20).text()
    assert "Build release wheel" in detail_text
    assert "bot/rel/secret-branch" in detail_text
    assert "1 Overview" in detail_text and "2 Log" in detail_text
    detail_h = Harness(detail, width=64, height=18)
    detail_h.press("escape")
    assert closed == [True]

    # Narrow widths render cleanly without overflowing the panel.
    narrow = Harness(widget, width=26, height=10)
    text = narrow.text()
    assert "Build" in text
    assert all(len(line) <= 26 for line in text.splitlines())
    panel.on_unmount(widget)


async def test_bot_tasks_panel_cancels_deletes_and_refreshes_without_reconcile(tmp_path: Path):
    coordinator, stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel", session_id="sess-rel")
    task = coordinator.tasks.create_task(
        bot.bot_id,
        "Build wheel",
        "Build it",
        task_id="t1",
        branch="bot/rel/t1",
        worktree_path=tmp_path / "wt1",
        daemon_session_id="daemon-1",
    )
    done = coordinator.tasks.create_task(
        bot.bot_id,
        "Finished task",
        "Already done",
        task_id="t0",
        branch="bot/rel/t0",
        daemon_session_id="daemon-done",
    )
    coordinator.tasks.update_task(bot.bot_id, done.task_id, status="completed", note="All checks pass")

    notes: list[str] = []
    modals: list[Widget] = []
    ctx = _context(repo, bot.bot_id, open_modal=modals.append, notify=notes.append)
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(ctx)
    h = Harness(widget, width=40, height=16)
    h.focus(widget)
    assert await _eventually(lambda: "Build wheel" in h.text())

    # x does nothing for a completed task: only a running task can be cancelled from the panel.
    widget._selected_task_id = done.task_id
    assert await _eventually(lambda: "Finished task" in h.text())
    h.press("x")
    assert coordinator.get_task("rel", done.task_id).status == "completed"
    assert stopped == []
    widget._selected_task_id = task.task_id
    h.text()

    # x stops the selected task's worker and marks it cancelled.
    h.press("x")
    assert await _eventually(lambda: coordinator.get_task("rel", task.task_id).status == "cancelled")
    assert stopped == ["daemon-1"]
    assert any("Cancelled task t1" in note for note in notes)

    # Delete asks once before removing the record.
    h.press("d")
    assert coordinator.registry.find(bot.bot_id) is not None
    assert task.task_id in {t.task_id for t in coordinator.list_tasks(bot.bot_id)}
    assert any("Press d again" in note for note in notes)
    h.press("d")
    assert await _eventually(lambda: [t.task_id for t in coordinator.list_tasks(bot.bot_id)] == [done.task_id])
    assert any("Deleted task t1" in note for note in notes)
    assert await _eventually(lambda: "Build wheel" not in h.text())
    # Selection falls back to the remaining task; delete it too so the quiet empty summary shows.
    assert await _eventually(lambda: "Finished task" in h.text())
    h.press("d")
    h.press("d")
    assert await _eventually(lambda: coordinator.list_tasks(bot.bot_id) == [])
    assert await _eventually(lambda: "Finished task" not in h.text())
    # No tasks left: the quiet summary says so and nothing crashes.
    assert await _eventually(lambda: "No tasks yet" in h.text())

    # Manual refresh only re-reads the snapshot; no removed reconcile APIs are involved.
    widget._refresh_snapshot()
    await _eventually(lambda: not widget._loading)
    assert "No tasks yet" in h.text()
    panel.on_unmount(widget)


async def test_bot_tasks_panel_wheel_scrolls_and_reveals_the_selected_row_before_acting(tmp_path: Path):
    coordinator, stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    bot = coordinator.create_bot("Release", repo, bot_id="rel")
    for index in range(12):
        coordinator.tasks.create_task(
            bot.bot_id,
            f"Task {index:02d}",
            "Prompt",
            task_id=f"t{index:02d}",
            daemon_session_id=f"d{index:02d}",
        )

    panel = BotTasksPanel(coordinator_provider=lambda: coordinator)
    widget = panel.build(_context(repo, bot.bot_id))
    harness = Harness(widget, width=40, height=12)
    harness.focus(widget)
    assert await _eventually(lambda: "Task 11" in harness.text())
    assert "Task 07" not in harness.text()

    # The wheel scrolls the list independently of the selected (newest) task.
    for _ in range(3):
        harness.app.dispatch(MouseEvent(x=4, y=4, action=MouseAction.SCROLL_DOWN, button=0))
        harness.app.render()
    assert widget._scroll > 0
    scrolled = harness.text()
    assert "Task 11" not in scrolled
    assert any(f"Task {index:02d}" in scrolled for index in range(0, 6))

    # The first row action after wheel scrolling reveals the still-selected task instead of acting on it blindly.
    assert widget._selected_task_id == "t11"
    harness.press("x")
    assert stopped == []
    assert coordinator.get_task("rel", "t11").status == "running"
    revealed = harness.text()
    assert "Task 11" in revealed
    assert widget._follow_selection is True

    # With the selected row visible again, x cancels it and stops its worker.
    harness.press("x")
    assert await _eventually(lambda: coordinator.get_task("rel", "t11").status == "cancelled")
    assert stopped == ["d11"]
    panel.on_unmount(widget)


def test_bot_task_detail_widget_shows_live_daemon_prompt_and_last_reply():
    task = BotTask(
        task_id="t1",
        bot_id="rel",
        title="Build wheel",
        prompt="Implement the release wheel builder and run the full test suite after building it cleanly.",
        status="completed",
        note="Diff and tests look good",
        branch="bot/rel/t1",
        worktree_path=Path("/tmp/worktrees/rel/t1"),
        daemon_session_id="daemon-9",
        model="Model-A",
        effort="high",
        permission="full",
        base_ref="main",
        created_at=1_800_000_000.0,
        updated_at=1_800_000_120.0,
    )
    daemon = DaemonInfo(
        session_id="daemon-9",
        status="idle",
        pid=4321,
        model="Model-A",
        effort="high",
        context_tokens=1200,
        context_window=200000,
        input_tokens=340,
        output_tokens=560,
        output_rate=42.5,
        requests=3,
    )
    transcript = WorkerTranscript(
        daemon_session_id="daemon-9",
        daemon_status="idle",
        messages=(
            WorkerMessage(role="user", text="Build wheel"),
            WorkerMessage(role="assistant", text="Running build now."),
            WorkerMessage(role="assistant", text="Built the wheel; all tests pass."),
        ),
        log_tail="2026-12-21 worker started\nrunning bash tool",
    )
    detail = BotTaskDetailWidget(
        task,
        on_close=lambda: None,
        transcript_loader=lambda _task: transcript,
        daemon_loader=lambda _task: daemon,
    )
    harness = Harness(detail, width=64, height=28)
    frame = harness.text()
    assert "Title: Build wheel" in frame
    assert "Status: completed" in frame
    assert "Diff and tests look good" in frame
    assert "Model: Model-A · high" in frame
    assert "Branch: bot/rel/t1" in frame
    assert f"Worktree: {task.worktree_path}" in frame
    assert "Daemon: daemon-9" in frame
    assert "Worker: idle · pid 4321 · Model-A · high" in frame
    assert "1200/200000 ctx" in frame and "340 in" in frame and "560 out" in frame
    assert "42.5 tok/s" in frame and "· 3" in frame and "calls" in frame
    assert "Created:" in frame and "Updated:" in frame
    assert "Implement the release wheel builder" in frame
    assert "Built the wheel; all tests pass." in frame
    assert "1 Overview" in frame and "2 Log" in frame

    # Log tab renders the daemon log tail and switches back cleanly.
    harness.press("2")
    assert detail.active_tab == "log"
    log_frame = harness.text()
    assert "worker started" in log_frame
    assert "running bash tool" in log_frame
    assert "Built the wheel; all tests pass." not in log_frame
    harness.press("1")
    assert detail.active_tab == "overview"

    # Long prompt/reply content scrolls instead of crashing.
    harness.press("end")
    harness.press("home")
    assert harness.text()


def test_bot_task_detail_widget_actions_confirm_delete_cancel_and_refresh():
    task = BotTask(
        task_id="t1",
        bot_id="rel",
        title="Build wheel",
        prompt="Build it",
        status="running",
        daemon_session_id="daemon-9",
        created_at=1_800_000_000.0,
        updated_at=1_800_000_010.0,
    )
    opened: list[BotTask] = []
    cancelled: list[BotTask] = []
    deleted: list[BotTask] = []
    closed: list[bool] = []
    load_calls = 0
    transcript = WorkerTranscript(daemon_session_id="daemon-9", daemon_status="working")

    def loader(item: BotTask) -> WorkerTranscript:
        nonlocal load_calls
        load_calls += 1
        return transcript

    detail = BotTaskDetailWidget(
        task,
        on_close=lambda: closed.append(True),
        on_cancel_task=cancelled.append,
        on_delete_task=deleted.append,
        on_open_worker=opened.append,
        transcript_loader=loader,
        daemon_loader=lambda _task: None,
    )
    harness = Harness(detail, width=64, height=20)
    harness.focus(detail)

    harness.press("r")
    assert load_calls == 2

    harness.press("d")
    assert deleted == [], "the first d only asks for confirmation"
    assert "confirm" in harness.text()
    harness.press("d")
    assert deleted == [task]
    assert closed == [True]

    detail2 = BotTaskDetailWidget(
        task,
        on_close=lambda: closed.append(True),
        on_cancel_task=cancelled.append,
        on_open_worker=opened.append,
        transcript_loader=loader,
        daemon_loader=lambda _task: None,
    )
    harness2 = Harness(detail2, width=64, height=20)
    harness2.focus(detail2)
    harness2.press("s")
    assert opened == [task]
    harness2.press("x")
    assert cancelled == [task]

    # A cancelled task no longer offers stop; pressing x does nothing.
    cancelled_task = BotTask(
        task_id="t2", bot_id="rel", title="Done", prompt="p", status="cancelled", daemon_session_id="d"
    )
    cancelled.clear()
    detail3 = BotTaskDetailWidget(
        cancelled_task,
        on_close=lambda: None,
        on_cancel_task=cancelled.append,
        transcript_loader=loader,
        daemon_loader=lambda _task: None,
    )
    harness3 = Harness(detail3, width=64, height=20)
    harness3.focus(detail3)
    harness3.press("x")
    assert cancelled == []

    # Completed and failed tasks are terminal too: x never rewrites their recorded outcome.
    cancelled.clear()
    for terminal_status in ("completed", "failed"):
        terminal_task = BotTask(
            task_id="t3", bot_id="rel", title="Finished", prompt="p", status=terminal_status, daemon_session_id="d"
        )
        terminal_detail = BotTaskDetailWidget(
            terminal_task,
            on_close=lambda: None,
            on_cancel_task=cancelled.append,
            transcript_loader=loader,
            daemon_loader=lambda _task: None,
        )
        terminal_harness = Harness(terminal_detail, width=64, height=20)
        terminal_harness.focus(terminal_detail)
        terminal_harness.press("x")
        assert cancelled == []
        assert "x stop" not in terminal_harness.text()


async def test_round9_detail_async_custom_store_and_error_retry(tmp_path: Path, monkeypatch):
    """Async BotTaskDetailWidget reads a custom session store off-thread and renders the worker transcript."""
    from zett_agent.messages import AssistantMessage, UserMessage

    from zettcode.bots.panel import BotTaskDetailWidget, BotTasksPanel, BotTasksWidget
    from zettcode.config import ZettCodeConfig
    from zettcode.engine.storage.store import SessionPersistenceMixin

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    custom_store = tmp_path / "custom-store"
    wt_dir = tmp_path / "wt" / "asyncbot" / "t1"
    wt_dir.mkdir(parents=True)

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
    task = tasks.create_task(
        "asyncbot",
        "Custom Store Task",
        "Inspect custom store",
        task_id="t1",
        worktree_path=wt_dir,
        branch="bot/asyncbot/t1",
        daemon_session_id="d-async-1",
    )
    coord = BotCoordinator(registry=registry, tasks=tasks, worktrees=worktrees)
    opened_modals: list[object] = []
    notices: list[str] = []
    ctx = _context(repo, bot.bot_id, open_modal=opened_modals.append, notify=notices.append)
    panel = BotTasksPanel(coordinator_provider=lambda: coord)
    widget = panel.build(ctx)
    assert isinstance(widget, BotTasksWidget)
    widget._open_details(task, initial_tab="log")
    assert len(opened_modals) == 1
    detail = opened_modals[0]
    assert isinstance(detail, BotTaskDetailWidget)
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
    # Overview shows the latest worker reply from the same transcript.
    detail_h = Harness(detail, width=80, height=20)
    detail_h.press("1")
    overview = detail_h.text()
    assert "Loaded cleanly off-thread" in overview
    assert "Last reply" in overview
    widget.on_unmount()


async def test_bot_task_detail_async_load_wakes_the_app_to_repaint():
    """A load that finishes between events must ask the frame loop for a frame, success or failure."""
    task = BotTask(task_id="t1", bot_id="rel", title="Build", prompt="p", status="running", daemon_session_id="d1")
    detail = BotTaskDetailWidget(
        task,
        on_close=lambda: None,
        transcript_loader=lambda _task: WorkerTranscript(
            daemon_session_id="d1",
            daemon_status="idle",
            messages=(WorkerMessage(role="assistant", text="Loaded off-thread"),),
        ),
        daemon_loader=lambda _task: None,
    )
    harness = Harness(detail, width=80, height=20)
    harness.app.scheduler.poll(now=harness.app.clock() + 1.0)
    assert not harness.app.scheduler.pending
    assert detail._load_task is not None
    await asyncio.wait_for(detail._load_task, 5.0)
    assert harness.app.scheduler.pending, "a transcript that arrives between events still asks for a frame"
    assert "Loaded off-thread" in harness.text()

    def failing_loader(_task: BotTask) -> WorkerTranscript:
        raise OSError("disk unreachable")

    failing = BotTaskDetailWidget(
        task,
        on_close=lambda: None,
        transcript_loader=failing_loader,
        daemon_loader=lambda _task: None,
    )
    failing_harness = Harness(failing, width=80, height=20)
    failing_harness.app.scheduler.poll(now=failing_harness.app.clock() + 1.0)
    assert not failing_harness.app.scheduler.pending
    assert failing._load_task is not None
    await asyncio.wait_for(failing._load_task, 5.0)
    assert failing_harness.app.scheduler.pending, "a failed load also wakes the frame loop to show the error"
    assert "disk unreachable" in failing_harness.text()
    detail.on_unmount()
    failing.on_unmount()


async def test_bot_task_detail_async_failing_loader_retries_only_on_r():
    task = BotTask(task_id="t1", bot_id="rel", title="Build", prompt="p", status="running", daemon_session_id="d1")
    load_calls = 0

    def failing_loader(_task: BotTask) -> WorkerTranscript:
        nonlocal load_calls
        load_calls += 1
        raise OSError("disk unreachable")

    detail = BotTaskDetailWidget(
        task,
        on_close=lambda: None,
        transcript_loader=failing_loader,
        daemon_loader=lambda _task: None,
    )
    assert detail._load_task is not None
    await asyncio.wait_for(detail._load_task, 5.0)
    assert load_calls == 1
    harness = Harness(detail, width=80, height=20)
    first_frame = harness.text()
    second_frame = harness.text()
    assert "disk unreachable" in first_frame and "disk unreachable" in second_frame
    assert load_calls == 1
    harness.write("r")
    assert detail._load_task is not None
    await asyncio.wait_for(detail._load_task, 5.0)
    assert load_calls == 2
    detail.on_unmount()
    assert detail._load_task is None


async def test_bot_task_detail_reload_failure_reports_the_error_in_both_tabs():
    task = BotTask(task_id="t1", bot_id="rel", title="Build", prompt="p", status="running", daemon_session_id="d1")
    calls = 0

    def loader(_task: BotTask) -> WorkerTranscript:
        nonlocal calls
        calls += 1
        if calls == 1:
            return WorkerTranscript(
                daemon_session_id="d1",
                daemon_status="idle",
                messages=(WorkerMessage(role="assistant", text="First reply"),),
                log_tail="first log line",
            )
        if calls == 2:
            raise OSError("disk unreachable")
        return WorkerTranscript(
            daemon_session_id="d1",
            daemon_status="idle",
            messages=(WorkerMessage(role="assistant", text="Recovered reply"),),
            log_tail="recovered log line",
        )

    detail = BotTaskDetailWidget(
        task,
        on_close=lambda: None,
        transcript_loader=loader,
        daemon_loader=lambda _task: None,
    )
    assert detail._load_task is not None
    await asyncio.wait_for(detail._load_task, 5.0)
    harness = Harness(detail, width=80, height=30)
    assert "First reply" in harness.text()

    # A failed refresh must say so instead of silently showing stale data (or a blank log tab).
    harness.press("r")
    assert detail._load_task is not None
    await asyncio.wait_for(detail._load_task, 5.0)
    failed_overview = harness.text()
    assert "disk unreachable" in failed_overview and "Press r to retry" in failed_overview
    assert "First reply" not in failed_overview
    harness.press("2")
    failed_log = harness.text()
    assert "Could not load daemon log" in failed_log and "disk unreachable" in failed_log
    assert "first log line" not in failed_log

    # Retrying after the failure clears the error and shows the fresh transcript and log.
    harness.press("r")
    assert detail._load_task is not None
    await asyncio.wait_for(detail._load_task, 5.0)
    assert "recovered log line" in harness.text()
    harness.press("1")
    assert "Recovered reply" in harness.text()
    detail.on_unmount()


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
    assert custom_saved[0].harness == "zettcode"


def test_bot_editor_harness_selector_updates_permissions_and_preserves_uninstalled(tmp_path: Path, monkeypatch):
    from zettcode.sdk.bots import BotRecord

    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    monkeypatch.setattr(
        "zettcode.bots.editor.daemon_permissions",
        lambda h: {"codex": ("deny", "auto", "workspace-write"), "claude-code": ("deny", "auto")}.get(h, ()),
    )
    monkeypatch.setattr(
        "zettcode.bots.editor.daemon_default_permission",
        lambda h: {"codex": "workspace-write", "claude-code": "auto"}.get(h),
    )
    monkeypatch.setattr(
        "zettcode.bots.editor.external_harness_title",
        lambda h: {"codex": "Codex", "claude-code": "Claude Code"}.get(h, h),
    )

    submitted: list[BotEditorDraft] = []
    editor = BotEditorPage(
        default_workspace=repo,
        roles=BUILTIN_BOT_ROLES,
        harnesses=("zettcode", "codex", "claude-code"),
        on_submit=submitted.append,
        on_cancel=lambda: None,
    )
    h = Harness(editor, width=80, height=18)
    editor._name.set_text("Codex Builder")

    # Cycle Harness row (7) from zettcode -> codex; permission switches from 'full' to 'workspace-write'.
    editor._active_row = 7
    h.focus(editor)
    assert "ZettCode" in h.text()
    h.app.dispatch(KeyEvent(key="right"))
    assert editor._current_harness() == "codex"
    assert editor._current_permission() == "workspace-write"
    assert "Codex (codex)" in h.text()

    # Cycle Permission row (3) within codex's allowed modes.
    editor._active_row = 3
    h.app.dispatch(KeyEvent(key="right"))
    assert editor._current_permission() == "deny"
    h.app.dispatch(KeyEvent(key="right"))
    assert editor._current_permission() == "auto"

    # Switching to claude-code keeps 'auto' because it is valid for claude-code too.
    editor._active_row = 7
    h.app.dispatch(KeyEvent(key="right"))
    assert editor._current_harness() == "claude-code"
    assert editor._current_permission() == "auto"
    assert editor.submit() is True
    assert submitted[-1].harness == "claude-code"
    assert submitted[-1].worker_permission == "auto"

    # Editing a Bot whose harness is currently uninstalled preserves both harness and stored permission.
    legacy = BotRecord(
        bot_id="legacy",
        name="Legacy",
        workspace=repo,
        role="orchestrator",
        harness="custom-vendor",
        worker_permission="read-only",
    )
    saved_legacy: list[BotEditorDraft] = []
    legacy_editor = BotEditorPage(
        default_workspace=repo,
        roles=BUILTIN_BOT_ROLES,
        harnesses=("zettcode", "codex"),
        existing=legacy,
        on_submit=saved_legacy.append,
        on_cancel=lambda: None,
    )
    assert legacy_editor.submit() is True
    assert saved_legacy[0].harness == "custom-vendor"
    assert saved_legacy[0].worker_permission == "read-only"

    # Switching to a different unsupported harness never leaks the existing Bot's permission as fallback.
    leaked_editor = BotEditorPage(
        default_workspace=repo,
        roles=BUILTIN_BOT_ROLES,
        harnesses=("zettcode", "other-vendor"),
        existing=BotRecord(
            bot_id="native", name="Native", workspace=repo, role="orchestrator", worker_permission="full"
        ),
        on_submit=lambda _d: None,
        on_cancel=lambda: None,
    )
    leaked_h = Harness(leaked_editor, width=80, height=18)
    leaked_editor._active_row = 7
    leaked_h.focus(leaked_editor)
    leaked_h.app.dispatch(KeyEvent(key="right"))
    assert leaked_editor._current_harness() == "other-vendor"
    assert leaked_editor._current_permission() == "auto"


async def test_bot_editor_modal_edits_unrelated_fields_with_uninstalled_harness(tmp_path: Path):
    """Saving an unrelated field via BotsTuiPlugin modal succeeds when existing.harness is uninstalled."""
    from zettcode.bots.tui_plugin import BotsTuiPlugin
    from zettcode.sdk.bots import BotRecord

    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    coordinator, _stopped = _make_coordinator(tmp_path)
    # Persist a Bot whose harness is not installed (simulating an uninstalled plugin or unsupported platform).
    bots_file = coordinator.registry.path
    bots_file.parent.mkdir(parents=True, exist_ok=True)
    legacy = BotRecord(
        bot_id="legacy-bot",
        name="Legacy Bot",
        workspace=repo,
        role="orchestrator",
        harness="uninstalled-vendor",
        worker_permission="read-only",
    )
    bots_file.write_text(json.dumps({"version": 1, "bots": [legacy.to_dict()]}), encoding="utf-8")

    closed: list[object] = []
    fake_host = SimpleNamespace(
        client=SimpleNamespace(workspace=repo),
        bot_roles=BUILTIN_BOT_ROLES,
        session_store_root=None,
        top_modal="modal-token",
        close_modal=closed.append,
        close_page=lambda: None,
    )
    tui_plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
    page = tui_plugin._build_editor_widget(fake_host, existing=coordinator.get_bot("legacy-bot"))  # type: ignore[arg-type]
    page._name.set_text("Legacy Bot Renamed")
    assert page.submit() is True
    # Wait for the background _submit task to finish.
    bucket = tui_plugin._bucket_for(fake_host)  # type: ignore[arg-type]
    if bucket:
        await asyncio.gather(*list(bucket))

    assert page._error == ""
    assert closed == ["modal-token"]
    saved = coordinator.get_bot("legacy-bot")
    assert saved.name == "Legacy Bot Renamed"
    assert saved.harness == "uninstalled-vendor"
    assert saved.worker_permission == "read-only"
    await coordinator.aclose()


async def test_bot_commands_create_edit_list_and_dispatch_with_harness(tmp_path: Path, monkeypatch):
    from zettcode.bots.plugin import BotsAgentPlugin, render_bots_markdown
    from zettcode.bots.tui_plugin import BotsTuiPlugin
    from zettcode.engine.plugins.commands import PlainCommandContext
    from zettcode.plugin_api.commands import CommandContext

    repo = (tmp_path / "repo").resolve()
    _init_git_repo(repo)
    coordinator, _stopped = _make_coordinator(tmp_path)
    set_bot_coordinator(coordinator)
    monkeypatch.setattr("zettcode.sdk.bots.harness_ids", lambda: ("zettcode", "codex", "claude-code"))
    monkeypatch.setattr(
        "zettcode.sdk.bots.daemon_permissions",
        lambda h: {"codex": ("deny", "auto", "workspace-write"), "claude-code": ("deny", "auto")}.get(h, ()),
    )
    monkeypatch.setattr(
        "zettcode.sdk.bots.daemon_default_permission",
        lambda h: {"codex": "workspace-write", "claude-code": "auto"}.get(h),
    )

    try:
        # Headless `/bot new --harness codex` uses codex's default permission and appears in `/bot list`.
        agent_plugin = BotsAgentPlugin()
        agent_plugin._coordinator = coordinator
        created_res = await agent_plugin._plain_bot_command(
            PlainCommandContext(argument=f"new CodexBot --workspace {repo} --harness codex")
        )
        assert "harness `codex`" in (created_res.message or "")
        assert "worker permission `workspace-write`" in (created_res.message or "")
        bot = coordinator.get_bot("codexbot")
        assert bot.harness == "codex"
        assert bot.worker_permission == "workspace-write"
        listed = render_bots_markdown(coordinator)
        assert "harness `codex`" in listed

        # TUI `/bot edit <id> --harness claude-code` updates harness and auto-adjusts permission to `auto`.
        tui_plugin = BotsTuiPlugin(coordinator_provider=lambda: coordinator)
        edit_res = await tui_plugin._handle_bot_command(
            CommandContext(argument="edit codexbot --harness claude-code", ui=None, host=None)
        )
        assert "Updated Bot" in (edit_res.notification or "")
        updated = coordinator.get_bot("codexbot")
        assert updated.harness == "claude-code"
        assert updated.worker_permission == "auto"

        # `/bot dispatch --harness codex` forwards `harness` to `coordinator.dispatch_task` in Bot mode.
        seen_dispatch: list[dict[str, object]] = []

        async def _fake_dispatch(bot_id: str, title: str, prompt: str, **kwargs: object):
            seen_dispatch.append({"bot_id": bot_id, "title": title, "prompt": prompt, **kwargs})
            return SimpleNamespace(task_id="t-1", status="running", title=title)

        monkeypatch.setattr(coordinator, "dispatch_task", _fake_dispatch)
        bot_host = SimpleNamespace(
            client=SimpleNamespace(workspace=repo, session=SimpleNamespace(mode=MODE_BOT, bot_id="codexbot")),
            sync_bot_entries=lambda _entries: None,
        )
        disp_res = await tui_plugin._handle_bot_command(
            CommandContext(
                argument="dispatch --harness codex Fix CI :: run tests",
                ui=None,
                host=bot_host,  # type: ignore[arg-type]
            )
        )
        assert "Dispatched t-1" in (disp_res.notification or "")
        assert seen_dispatch and seen_dispatch[0]["harness"] == "codex"
        assert seen_dispatch[0]["bot_id"] == "codexbot"

        plain_disp = await agent_plugin._plain_bot_command(
            PlainCommandContext(
                argument="dispatch --harness claude-code Audit :: check diff",
                mode=MODE_BOT,
                bot_id="codexbot",
            )
        )
        assert "Dispatched `t-1`" in (plain_disp.message or "")
        assert seen_dispatch[-1]["harness"] == "claude-code"
    finally:
        reset_bot_coordinator()
        await coordinator.aclose()


def test_bot_editor_error_wakes_the_app_to_repaint(tmp_path: Path):
    """A persistence error arrives from a background submit, so the modal has to ask for a frame itself."""
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    editor = BotEditorPage(
        default_workspace=repo,
        roles=BUILTIN_BOT_ROLES,
        on_submit=lambda _draft: None,
        on_cancel=lambda: None,
    )
    harness = Harness(editor, width=70, height=16)
    harness.app.scheduler.poll(now=harness.app.clock() + 1.0)
    assert not harness.app.scheduler.pending
    editor.set_error("Bot registry lock timed out")
    assert editor._error == "Bot registry lock timed out"
    assert harness.app.scheduler.pending


async def test_tui_bot_command_and_sidebar_integration_end_to_end(tmp_path: Path, monkeypatch):
    from zettcode.app.plugins.loader import load_terminal_plugins
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.messaging.relayed import Relayed

    monkeypatch.setattr("zettcode.app.agent.workbench.discover_disk_sessions", lambda **_: [])
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, stopped = _make_coordinator(tmp_path)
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

    # Host the Bot session in this shell so dispatch sends the brief through the live Bot client.
    app._messaging_live = True
    app.messenger = SimpleNamespace(
        connected=True,
        direct=True,
        handle="sess",
        client=SimpleNamespace(session=SimpleNamespace(session_id=app.client.session.id)),
        describe=lambda *_args, **_kwargs: None,
        retire=lambda: None,
    )
    sent_prompts: list[tuple[str, str, bool]] = []

    async def fake_send(to: str, text: str, *, direct: bool = False, mode: str = "steer", images: Any = ()) -> Any:
        del mode, images
        sent_prompts.append((to, text, direct))
        return SimpleNamespace(direct=True)

    monkeypatch.setattr(app.client, "send", fake_send, raising=False)

    # Dispatch a task via `/bot dispatch` and confirm live badge updates on the left sidebar.
    assert app.submit("/bot dispatch Add feature :: Implement the new feature")
    assert app.task is not None
    await asyncio.wait_for(app.task, 5)
    tasks = coordinator.list_tasks(bot.bot_id)
    assert len(tasks) == 1 and tasks[0].status == "running"
    assert len(sent_prompts) == 1 and sent_prompts[0][2] is True
    assert "Implement the new feature" in sent_prompts[0][1]
    assert wb.bots[bot.bot_id].running_tasks == 1

    # Clicking BOTS '+' in the left sidebar opens BotEditorPage modal.
    app._toggle_sidebar()
    app.app.render()
    assert app._sidebar is not None
    bots_plus = next((y, x0) for y, (x0, _x1, sid) in app._sidebar._section_action_hitboxes.items() if sid == "bots")
    app.app.dispatch(MouseEvent(x=bots_plus[1], y=bots_plus[0], action=MouseAction.DOWN, button=0))
    assert app.app.screens.top.name == "page"
    app.close_page()

    # Dispatch a second task with --bot-id + :: (ensuring --bot-id is NOT leaked into title!), then verify helper
    # replies land as ordinary messages instead of being swallowed by a worker interceptor.
    assert app.submit(f"/bot dispatch --bot-id {bot.bot_id} Second task :: Implement second task")
    assert app.task is not None
    await asyncio.wait_for(app.task, 5)
    t2 = next(t for t in coordinator.list_tasks(bot.bot_id) if t.title == "Second task")
    assert t2.title == "Second task"
    assert t2.prompt == "Implement second task"
    assert t2.status == "running" and t2.daemon_session_id is not None

    receipt = app._relay_received(
        Relayed(sender_id=t2.daemon_session_id, sender="bot-worker", text="Finished second task; tests pass.")
    )
    assert receipt.accepted is True
    assert receipt.disposition != "consumed"
    # The reply waits/queues as a normal incoming message and the stored status stays Bot-owned (still running).
    assert coordinator.get_task(bot.bot_id, t2.task_id).status == "running"

    # The Bot records the outcome itself; the sidebar running badge follows the stored status.
    updated = await coordinator.update_task(bot.bot_id, t2.task_id, status="completed", note="Tests pass")
    assert updated.status == "completed"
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
    assert len(stopped) == 1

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
    coordinator, stopped = _make_coordinator(tmp_path)
    set_bot_coordinator(coordinator)
    bot = coordinator.create_bot("Builder", repo, bot_id="builder", role="orchestrator", worker_permission="safe")
    t1 = coordinator.tasks.create_task(
        bot.bot_id,
        "Compile",
        "Compile binary",
        task_id="t1",
        daemon_session_id="daemon-1",
        branch="bot/builder/compile",
        model="Model-A",
        effort="high",
    )
    t2 = coordinator.tasks.create_task(bot.bot_id, "Package", "Package archive", task_id="t2")
    coordinator.tasks.update_task(bot.bot_id, t2.task_id, status="completed", note="Packaged")
    t3 = coordinator.tasks.create_task(bot.bot_id, "Lint", "Run linter", task_id="t3")
    coordinator.tasks.update_task(bot.bot_id, t3.task_id, status="cancelled")

    edits: list[str] = []
    ctx = _context(repo, bot.bot_id)
    panel = BotTasksPanel(coordinator_provider=lambda: coordinator, on_edit_bot=edits.append)
    widget = panel.build(ctx)
    assert isinstance(widget, BotTasksWidget)

    h = Harness(widget, width=40, height=20)
    h.focus(None)
    assert await _eventually(lambda: "Compile" in h.text())
    unfocused_frame = h.text()
    assert "focus" in unfocused_frame and "hide" in unfocused_frame
    assert "view" in unfocused_frame and "stop" in unfocused_frame and "del" in unfocused_frame
    assert "orchestrator" not in unfocused_frame and "safe" not in unfocused_frame

    h.focus(widget)
    focused_frame = h.text()
    assert "↑↓ nav" in focused_frame and "Enter view" in focused_frame and "x stop" in focused_frame
    assert "d del" in focused_frame and "r sync" in focused_frame and "e edit" in focused_frame
    assert "Esc back" in focused_frame

    # Pressing 'e' inside the Bot Tasks panel triggers on_edit_bot.
    h.press("e")
    assert edits == [bot.bot_id]

    # Semantic color check: running glyph uses accent_bright, completed uses addition, failed uses error.
    assert widget._task_glyph(coordinator.get_task(bot.bot_id, t1.task_id))[1] == DARK.accent_bright
    assert widget._task_glyph(coordinator.get_task(bot.bot_id, t2.task_id))[1] == DARK.addition
    failed = coordinator.tasks.create_task(bot.bot_id, "Failing", "Fail", task_id="t4")
    coordinator.tasks.update_task(bot.bot_id, failed.task_id, status="failed")
    assert widget._task_glyph(coordinator.get_task(bot.bot_id, failed.task_id))[1] == DARK.error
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
    dialog = app.app.focused_widget()
    assert isinstance(dialog, ConfirmDialog)
    assert "stop 1 running task(s)" in dialog.message
    app.app.dispatch(KeyEvent(key="right"))  # wraps from Cancel to Delete Bot (index 0)
    app.app.dispatch(KeyEvent(key="enter"))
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
    coordinator, _stopped = _make_coordinator(tmp_path)
    bot = coordinator.create_bot("Compact", repo, bot_id="compact")
    coordinator.tasks.create_task(bot.bot_id, "Narrow task", "Prompt", task_id="t1", model="M", effort="low")
    widget = BotTasksPanel(coordinator_provider=lambda: coordinator).build(_context(repo, bot.bot_id))
    compact_h = Harness(widget, width=22, height=8)
    assert await _eventually(lambda: "RUNNING" in compact_h.text())
    assert "Narrow" in compact_h.text()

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


def test_bot_tools_presenter_renders_table_and_cards_and_registers_via_plugin():
    from zettcode.bots import BotToolsPresenter
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.tui import DARK, NERD_ICONS, UNICODE_ICONS, use_icons

    presenter = BotToolsPresenter()

    list_payload = json.dumps(
        {
            "bot_id": "planner",
            "tasks": [
                {
                    "task_id": "t-001",
                    "title": "Add pagination",
                    "status": "running",
                    "branch": "bot/planner/page",
                    "model": "Model-A",
                    "effort": "high",
                },
                {
                    "task_id": "t-002",
                    "title": "Update docs",
                    "status": "failed",
                    "branch": None,
                },
                {
                    "task_id": "t-000",
                    "title": "Audit indexes",
                    "status": "completed",
                    "branch": "bot/planner/idx",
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

    rendered_list = "\n".join(line.text for line in presenter.lines(list_entry, 88, DARK, 0))
    assert "Bot Tasks planner" in rendered_list
    assert "ID" in rendered_list and "STATUS" in rendered_list and "TITLE" in rendered_list
    assert "BRANCH" in rendered_list and "DEPS" not in rendered_list
    assert "t-001" in rendered_list and f"{NERD_ICONS.task_running} running" in rendered_list
    assert "Add pagination" in rendered_list
    assert "t-002" in rendered_list and f"{NERD_ICONS.task_failed} failed" in rendered_list
    assert "t-000" in rendered_list and f"{NERD_ICONS.task_completed} done" in rendered_list

    with use_icons(UNICODE_ICONS):
        uni_list = "\n".join(line.text for line in presenter.lines(list_entry, 88, DARK, 0))
    assert f"{UNICODE_ICONS.task_running} running" in uni_list
    assert f"{UNICODE_ICONS.task_failed} failed" in uni_list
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
                "model": "Model-A",
                "effort": "high",
            }
        ),
        status=EntryStatus.COMPLETED,
        duration=0.4,
    )
    rendered_dispatch = "\n".join(line.text for line in presenter.lines(dispatch_entry, 88, DARK, 0))
    assert "Dispatch Task Add pagination" in rendered_dispatch
    assert "id: t-001" in rendered_dispatch and "worker: daemon-9" in rendered_dispatch
    assert "Model: Model-A · high" in rendered_dispatch
    assert "Depends" not in rendered_dispatch

    detail_entry = ToolEntry(
        id=3,
        call_id="c3",
        tool=BOT_GET_TASK_TOOL,
        title="bot_get_task",
        text=json.dumps(
            {
                "task_id": "t-001",
                "title": "Add pagination",
                "status": "completed",
                "note": "Tests pass",
                "branch": "bot/planner/page",
                "daemon_session_id": "daemon-9",
                "daemon_status": "idle",
                "context_tokens": 1200,
                "context_window": 200000,
                "model": "Model-A",
                "effort": "high",
                "prompt": "Implement pagination.",
                "last_reply": "Pagination implemented; tests pass.",
            }
        ),
        status=EntryStatus.COMPLETED,
    )
    rendered_detail = "\n".join(line.text for line in presenter.lines(detail_entry, 88, DARK, 0))
    assert "Task Detail t-001 · Add pagination" in rendered_detail
    assert "Daemon: idle" in rendered_detail and "1200/200000 ctx" in rendered_detail
    assert "Note: Tests pass" in rendered_detail
    assert "Reply: Pagination implemented; tests pass." in rendered_detail

    # A partial live daemon renders a missing counter as "?", and wrapped card lines align under their label.
    partial_entry = ToolEntry(
        id=31,
        call_id="c31",
        tool=BOT_GET_TASK_TOOL,
        title="bot_get_task",
        text=json.dumps(
            {
                "task_id": "t-002",
                "title": "Partial",
                "status": "running",
                "daemon_session_id": "daemon-2",
                "daemon_status": "working",
                "context_tokens": None,
                "context_window": 200000,
                "note": "x" * 70 + " SECOND",
            }
        ),
        status=EntryStatus.COMPLETED,
    )
    rendered_partial = [line.text for line in presenter.lines(partial_entry, 88, DARK, 0)]
    partial_text = "\n".join(rendered_partial)
    assert "?/200000 ctx" in partial_text
    assert "None/" not in partial_text
    note_line = next(line for line in rendered_partial if "Note: " in line)
    continuation = rendered_partial[rendered_partial.index(note_line) + 1]
    assert continuation.endswith("      SECOND")
    assert continuation.index("SECOND") == note_line.index("Note: ") + len("Note: ")

    update_entry = ToolEntry(
        id=4,
        call_id="c4",
        tool=BOT_UPDATE_TASK_TOOL,
        title="bot_update_task",
        text=json.dumps(
            {"task_id": "t-001", "title": "Add pagination", "status": "completed", "note": "All checks pass"}
        ),
        status=EntryStatus.COMPLETED,
    )
    rendered_update = "\n".join(line.text for line in presenter.lines(update_entry, 88, DARK, 0))
    assert "Update Task t-001 · Add pagination" in rendered_update
    assert "done" in rendered_update
    assert "Note: All checks pass" in rendered_update

    cancel_entry = ToolEntry(
        id=5,
        call_id="c5",
        tool=BOT_CANCEL_TASK_TOOL,
        title="bot_cancel_task",
        text=json.dumps({"task_id": "t-001", "title": "Add pagination", "status": "cancelled"}),
        status=EntryStatus.COMPLETED,
    )
    rendered_cancel = "\n".join(line.text for line in presenter.lines(cancel_entry, 88, DARK, 0))
    assert "Cancel Task t-001 · Add pagination" in rendered_cancel
    assert "Status: cancelled" in rendered_cancel

    delete_entry = ToolEntry(
        id=6,
        call_id="c6",
        tool=BOT_DELETE_TASK_TOOL,
        title="bot_delete_task",
        text=json.dumps({"task_id": "t-001", "title": "Add pagination", "status": "cancelled"}),
        status=EntryStatus.COMPLETED,
    )
    rendered_delete = "\n".join(line.text for line in presenter.lines(delete_entry, 88, DARK, 0))
    assert "Delete Task t-001 · Add pagination" in rendered_delete
    assert "Deleted: t-001 · Add pagination" in rendered_delete


@pytest.mark.parametrize(
    ("tool", "text"),
    [
        (
            BOT_LIST_TASKS_TOOL,
            json.dumps(
                {
                    "bot_id": "planner",
                    "tasks": [
                        {
                            "task_id": "t-001",
                            "title": "Add pagination",
                            "status": "running",
                            "branch": "bot/planner/page",
                        },
                        {"task_id": "t-002", "title": "Update docs", "status": "failed", "branch": "x/y"},
                    ],
                }
            ),
        ),
        (BOT_LIST_TASKS_TOOL, json.dumps({"error": "x" * 200})),
        (
            BOT_DISPATCH_TASK_TOOL,
            json.dumps(
                {
                    "task_id": "t-001",
                    "title": "Add pagination",
                    "status": "running",
                    "branch": "bot/planner/" + "b" * 90,
                    "daemon_session_id": "daemon-9",
                    "worktree_path": "/tmp/wt/t-001",
                    "model": "Model-A",
                    "effort": "high",
                }
            ),
        ),
        (
            BOT_GET_TASK_TOOL,
            json.dumps(
                {
                    "task_id": "t-001",
                    "title": "Add pagination",
                    "status": "completed",
                    "worktree_path": "/tmp/" + "w" * 120,
                }
            ),
        ),
        (
            BOT_UPDATE_TASK_TOOL,
            json.dumps(
                {
                    "task_id": "t-001",
                    "title": "Add pagination",
                    "status": "completed",
                    "worktree_path": "/tmp/" + "w" * 120,
                    "note": "All checks pass",
                }
            ),
        ),
        (
            BOT_CANCEL_TASK_TOOL,
            json.dumps({"task_id": "t-001", "title": "Add pagination", "status": "cancelled", "note": "n" * 120}),
        ),
        (
            BOT_DELETE_TASK_TOOL,
            json.dumps({"task_id": "t-001", "title": "Add pagination", "status": "cancelled", "branch": "b" * 120}),
        ),
        (BOT_LIST_TASKS_TOOL, "plain output " * 20),
    ],
    ids=["table", "error", "dispatch", "detail", "update", "cancel", "delete", "fallback"],
)
def test_bot_tool_rows_fill_the_transcript_inner_width_without_a_second_margin(tool: str, text: str):
    """The transcript hands a presenter its inner width; bot tables and cards must not reserve the margin again."""
    from zettcode.bots import BotToolsPresenter
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.plugin_api.presenters import CONTENT_RIGHT_MARGIN, Presenters
    from zettcode.tui import DARK

    width = 80
    entry = ToolEntry(
        id=1,
        call_id="c1",
        tool=tool,
        title="bot_tool",
        text=text,
        status=EntryStatus.COMPLETED,
        duration=1.0,
    )
    block = Presenters([BotToolsPresenter()]).block(entry, width, DARK, 0)
    rows = [block.line(index, width) for index in range(block.count(width))]
    limit = width - CONTENT_RIGHT_MARGIN

    assert all(row.width <= limit for row in rows), [row.text for row in rows]
    assert max(row.width for row in rows) == limit, [row.text for row in rows]


async def test_round7_bot_command_extension_point_and_separate_status_sections(tmp_path: Path):
    """Verify mode-scoped Bot command extension point, stored-status sections, and accurate cancel reporting."""
    from zettcode.app.plugins import load_terminal_plugins
    from zettcode.app.ui.input_surface import BlockedCommandRoute, HostCommandRoute
    from zettcode.bots import BotToolsPresenter
    from zettcode.bots.plugin import render_tasks_markdown
    from zettcode.config import ModelConfig, ZettCodeConfig
    from zettcode.plugin_api import EntryStatus, ToolEntry
    from zettcode.tui import DARK

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, _stopped = _make_coordinator(tmp_path)
    set_bot_coordinator(coordinator)
    bot = coordinator.create_bot("Release Bot", repo, bot_id="relbot", max_concurrency=3)
    store = coordinator.tasks
    t_done = store.create_task(bot.bot_id, "Done job", "Do it", task_id="t1", branch="bot/relbot/t1", model="M")
    store.update_task(bot.bot_id, t_done.task_id, status="completed", note="All green")
    t_fail = store.create_task(bot.bot_id, "Broken job", "Break", task_id="t2", effort="high")
    store.update_task(bot.bot_id, t_fail.task_id, status="failed", note="The turn failed: boom")
    t_canc = store.create_task(bot.bot_id, "Stopped job", "Stop", task_id="t3")
    store.update_task(bot.bot_id, t_canc.task_id, status="cancelled")

    # 1. BotTasksWidget and render_tasks_markdown group by stored status and skip empty sections.
    widget = BotTasksPanel(coordinator_provider=lambda: coordinator).build(_context(repo, bot.bot_id))
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=42, height=24)
    assert await _eventually(lambda: "COMPLETED (1)" in harness.text())
    frame = harness.text()
    assert "COMPLETED (1)" in frame
    assert "FAILED (1)" in frame
    assert "CANCELLED (1)" in frame
    assert "RUNNING" not in frame

    md = render_tasks_markdown(coordinator, bot.bot_id)
    assert "**Completed**" in md and "**Failed**" in md and "**Cancelled**" in md
    assert "**Running**" not in md
    assert "All green" in md and "The turn failed: boom" in md
    assert "branch `bot/relbot/t1`" in md
    assert "M" in md and "high" in md

    # 2. BotToolsPresenter reports the stored status on cancel rather than hardcoding cancelled.
    presenter = BotToolsPresenter()
    already_done_entry = ToolEntry(
        id=9,
        call_id="c9",
        tool=BOT_CANCEL_TASK_TOOL,
        title="bot_cancel_task",
        text=json.dumps({"task_id": "t1", "title": "Done job", "status": "completed", "note": "All green"}),
        status=EntryStatus.COMPLETED,
    )
    rendered_cancel = "\n".join(line.text for line in presenter.lines(already_done_entry, 80, DARK, 0))
    assert "Status: completed" in rendered_cancel
    assert "cancelled" not in rendered_cancel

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


async def test_bot_tasks_panel_and_editor_respect_nerd_and_unicode_icon_sets(tmp_path: Path):
    """BotTasksWidget paints status icons and switches cleanly to Unicode fallback."""
    from zettcode.bots.editor import BotEditorPage
    from zettcode.tui import NERD_ICONS, UNICODE_ICONS

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator, _stopped = _make_coordinator(tmp_path)
    bot = coordinator.create_bot("Audit Bot", repo, bot_id="audit", role="reviewer", max_concurrency=4)
    coordinator.tasks.create_task(
        bot.bot_id,
        "Audit auth",
        "Check auth",
        task_id="t1",
        branch="bot/audit/auth",
        model="Model-A",
        effort="high",
        daemon_session_id="daemon-1",
    )

    widget = BotTasksPanel(coordinator_provider=lambda: coordinator).build(_context(repo, bot.bot_id))
    assert isinstance(widget, BotTasksWidget)
    harness = Harness(widget, width=38, height=18)
    assert await _eventually(lambda: "Audit auth" in harness.text())

    nerd_frame = harness.text()
    assert f"{NERD_ICONS.task_running}" in nerd_frame
    assert f"{NERD_ICONS.chevron_down} RUNNING (1)" in nerd_frame
    assert "t1 · Model-A · high" in nerd_frame
    assert "branch" not in nerd_frame.lower()

    harness.app.icons = UNICODE_ICONS
    uni_frame = harness.text()
    assert f"{UNICODE_ICONS.task_running}" in uni_frame
    assert f"{UNICODE_ICONS.chevron_down} RUNNING (1)" in uni_frame
    assert "t1 · Model-A · high" in uni_frame

    editor = BotEditorPage(default_workspace=repo, existing=bot, on_submit=lambda _d: None, on_cancel=lambda: None)
    ed_harness = Harness(editor, width=72, height=16)
    ed_nerd = ed_harness.text()
    assert f"{NERD_ICONS.bot} Edit Bot: Audit Bot" in ed_nerd
    assert f"{NERD_ICONS.bot_reviewer} Code Reviewer (reviewer)" in ed_nerd

    ed_harness.app.icons = UNICODE_ICONS
    ed_uni = ed_harness.text()
    assert f"{UNICODE_ICONS.bot} Edit Bot: Audit Bot" in ed_uni
    assert f"{UNICODE_ICONS.bot_reviewer} Code Reviewer (reviewer)" in ed_uni


def test_role_prompts_teach_task_lifecycle_without_review_depends_on_or_wakeups():
    assert "bot_update_task" in ORCHESTRATOR_ROLE.system_prompt
    assert "bot_cancel_task" in ORCHESTRATOR_ROLE.system_prompt
    assert "bot_delete_task" in ORCHESTRATOR_ROLE.system_prompt
    assert "send_message" in ORCHESTRATOR_ROLE.system_prompt
    assert "max_concurrency" in ORCHESTRATOR_ROLE.system_prompt and "advisory" in ORCHESTRATOR_ROLE.system_prompt
    assert "bot_review_task" not in ORCHESTRATOR_ROLE.system_prompt
    assert "needs_changes" not in ORCHESTRATOR_ROLE.system_prompt
    assert "depends_on" not in ORCHESTRATOR_ROLE.system_prompt
    assert "wakeup" not in ORCHESTRATOR_ROLE.system_prompt.lower()
    assert "review gate" not in ORCHESTRATOR_ROLE.system_prompt.lower()
    for role in BUILTIN_BOT_ROLES:
        prompt = role.system_prompt
        assert "bot_dispatch_task" in prompt, role.name
        assert "bot_review_task" not in prompt, role.name
        assert "depends_on" not in prompt, role.name
        assert "needs_changes" not in prompt, role.name
        assert "wakeup" not in prompt.lower(), role.name
        assert "review gate" not in prompt.lower(), role.name
        # Task records are for user-assigned deliverables only; internal quality steps use plain daemons.
        assert "user-assigned task" in prompt, role.name
        assert "Bot task ledger" in prompt and "Bot Tasks panel" in prompt, role.name
        assert "one task per deliverable or workstream" in prompt, role.name
        assert "not user tasks" in prompt, role.name
        assert "do not create a task record" in prompt, role.name
        assert "plain daemon" in prompt, role.name
        assert "daemon spawn" in prompt and "--workspace <worktree> --parent-session-id self" in prompt, role.name
        assert "send_message" in prompt and "/code-review" in prompt, role.name
        assert "read-only" in prompt and "recorded task" in prompt, role.name
        assert "acknowledge" in prompt.lower() and "interim progress" in prompt.lower(), role.name
        assert "im-hub" in prompt, role.name
    # The reviewer keeps its user-assigned review deliverables recorded, but its own follow-up rounds are plain daemons.
    assert "review deliverable" in REVIEWER_ROLE.system_prompt
    assert "plain daemons, not new task records" in REVIEWER_ROLE.system_prompt


def test_bot_editor_preserves_full_permission_for_external_harnesses(tmp_path: Path):
    """Editing an external-harness Bot configured with unified 'full' permission never silently downgrades it."""
    from zettcode.sdk.bots import BotRecord

    for harness in ("claude-code", "codex", "agy"):
        existing = BotRecord(
            bot_id=f"bot-{harness}",
            name="Keep Full",
            workspace=tmp_path,
            harness=harness,
            worker_permission="full",
        )
        submitted: list[BotEditorDraft] = []
        editor = BotEditorPage(
            default_workspace=tmp_path,
            existing=existing,
            on_submit=submitted.append,
            on_cancel=lambda: None,
        )
        assert editor._current_permission() == "full"
        editor._name.set_text("Renamed Bot")
        assert editor.submit() is True
        assert len(submitted) == 1
        assert submitted[0].name == "Renamed Bot"
        assert submitted[0].worker_permission == "full"
