"""Bot task tools: dispatch, list, inspect, update, cancel, and delete against the task record ledger."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_bots_plugin import _bind_client, _init_git_repo, _make_coordinator
from zett_agent.messages import AssistantMessage, UserMessage

from zettcode.bots.extension import (
    BOT_CANCEL_TASK_TOOL,
    BOT_DELETE_TASK_TOOL,
    BOT_DISPATCH_TASK_TOOL,
    BOT_GET_TASK_TOOL,
    BOT_LIST_TASKS_TOOL,
    BOT_UPDATE_TASK_TOOL,
    BotOrchestratorExtension,
)
from zettcode.bots.task_info import LAST_REPLY_LIMIT, latest_assistant_reply
from zettcode.sdk.bot_runner import BotCoordinator, WorkerMessage, WorkerTranscript
from zettcode.sdk.bot_tasks import BotTaskStore
from zettcode.sdk.bots import BotRegistry
from zettcode.sdk.errors import ConfigurationError
from zettcode.sdk.types import DaemonInfo
from zettcode.sdk.worktrees import WorktreeManager


@pytest.fixture(autouse=True)
def _clean_shared_coordinator():
    from zettcode.bots import reset_bot_coordinator

    reset_bot_coordinator()
    yield
    reset_bot_coordinator()


def _bot_with_client(tmp_path: Path) -> tuple[BotCoordinator, Any, list[str]]:
    coordinator, stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator.create_bot("Planner", repo, bot_id="planner", session_id="sess-planner", max_concurrency=2)
    client = _bind_client(coordinator, "planner", "sess-planner")
    return coordinator, client, stopped


async def test_dispatch_tool_creates_record_worktree_daemon_and_brief(tmp_path: Path):
    coordinator, client, _stopped = _bot_with_client(tmp_path)
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch = ext._dispatch_tool("planner")

    payload = json.loads(await dispatch.handler(title="Fix bug", prompt="Fix the crash"))
    assert payload["status"] == "running"
    assert payload["title"] == "Fix bug"
    assert payload["branch"].startswith("bot/planner/t-")
    assert payload["worktree_path"]
    assert payload["daemon_session_id"] == "daemon-1"
    assert payload["note"] == ""
    assert "depends_on" not in payload
    assert "review_status" not in payload
    assert "summary" not in payload
    # The dispatch brief went through the hosting Bot session as a direct prompt.
    assert len(client.sent) == 1
    assert client.sent[0][0] == "daemon-1"
    assert client.sent[0][2] is True
    assert "Fix the crash" in client.sent[0][1]
    assert "daemon-2" not in json.dumps(payload)


async def test_list_tool_returns_store_order_and_filters_by_stored_status(tmp_path: Path):
    coordinator, _client, _stopped = _bot_with_client(tmp_path)
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch = ext._dispatch_tool("planner")
    list_tool = ext._list_tool("planner")
    update_tool = ext._update_tool("planner")

    first = json.loads(await dispatch.handler(title="First", prompt="One"))
    second = json.loads(await dispatch.handler(title="Second", prompt="Two"))
    await update_tool.handler(task_id=second["task_id"], status="completed", note="verified")

    listed = json.loads(await list_tool.handler())
    assert listed["bot_id"] == "planner"
    assert [task["task_id"] for task in listed["tasks"]] == [first["task_id"], second["task_id"]]
    assert "counts" not in listed
    assert "depends_on" not in listed["tasks"][0]

    completed = json.loads(await list_tool.handler(status="completed"))
    assert [task["task_id"] for task in completed["tasks"]] == [second["task_id"]]

    invalid = json.loads(await list_tool.handler(status="pending"))
    assert "Invalid status" in invalid["error"]


async def test_update_tool_validates_and_records_status_and_note(tmp_path: Path):
    coordinator, _client, stopped = _bot_with_client(tmp_path)
    changes: list[str] = []
    coordinator.subscribe(changes.append)
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch = ext._dispatch_tool("planner")
    update_tool = ext._update_tool("planner")

    task = json.loads(await dispatch.handler(title="Build", prompt="Build it"))
    task_id = task["task_id"]
    changes.clear()

    neither = json.loads(await update_tool.handler(task_id=task_id))
    assert "at least one of status or note" in neither["error"]

    invalid = json.loads(await update_tool.handler(task_id=task_id, status="pending"))
    assert "Invalid task status" in invalid["error"]

    updated = json.loads(await update_tool.handler(task_id=task_id, status="completed", note="Tests pass"))
    assert updated["status"] == "completed"
    assert updated["note"] == "Tests pass"
    assert updated["prompt"] == "Build it"
    assert coordinator.get_task("planner", task_id).status == "completed"
    assert changes == ["planner"]

    note_only = json.loads(await update_tool.handler(task_id=task_id, note="Double checked"))
    assert note_only["status"] == "completed"
    assert note_only["note"] == "Double checked"

    cleared = json.loads(await update_tool.handler(task_id=task_id, note=""))
    assert cleared["note"] == ""
    assert cleared["status"] == "completed"

    missing = json.loads(await update_tool.handler(task_id="t-missing", status="completed"))
    assert "Unknown task" in missing["error"]
    assert stopped == [], "updating status and note must not stop or touch the worker daemon"

    with pytest.raises(ConfigurationError, match="Invalid task status"):
        BotTaskStore(tmp_path / "tasks").update_task("planner", task_id, status="pending")


async def test_get_tool_reports_live_daemon_state_and_bounded_last_reply(tmp_path: Path, monkeypatch):
    store_root = tmp_path / "store"
    live: dict[str, DaemonInfo] = {}
    counter = 0
    monkeypatch.setattr("zettcode.sdk.daemons.list_daemons", lambda: list(live.values()))

    async def spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        nonlocal counter
        counter += 1
        sid = f"daemon-{counter}"
        info = DaemonInfo(
            session_id=sid,
            workspace=str(workspace),
            status="idle",
            pid=4321,
            model=str(kwargs.get("model") or "Worker-Model"),
            effort=str(kwargs.get("effort") or "high"),
            permission=str(kwargs.get("permission", "full")),
            context_tokens=1200,
            context_window=200000,
            input_tokens=340,
            output_tokens=560,
            output_rate=42.5,
            requests=3,
        )
        live[sid] = info
        return info

    async def stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        live.pop(sid, None)
        return "stopped"

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=spawn,
        stop_worker=stop,
        list_workers=lambda: list(live.values()),
        store_root=store_root,
    )
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator.create_bot("Planner", repo, bot_id="planner", session_id="sess-planner")
    _bind_client(coordinator, "planner", "sess-planner")
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch = ext._dispatch_tool("planner")
    get_tool = ext._get_tool("planner")

    task = json.loads(await dispatch.handler(title="Build", prompt="Build it", model="Worker-Model", effort="high"))
    task_id = task["task_id"]
    record = coordinator.get_task("planner", task_id)
    assert record.worktree_path is not None and record.daemon_session_id is not None

    from zettcode.engine.storage.store import SessionPersistenceMixin

    persistence = SessionPersistenceMixin(workspace=record.worktree_path, root=store_root, move=False)
    await persistence.append(record.daemon_session_id, "r1", UserMessage(content="Build it"))
    await persistence.append(record.daemon_session_id, "r1", AssistantMessage(content="First reply"))
    await persistence.append(record.daemon_session_id, "r1", AssistantMessage(content="Final reply with findings"))

    detail = json.loads(await get_tool.handler(task_id=task_id))
    assert detail["task_id"] == task_id
    assert detail["prompt"] == "Build it"
    assert detail["status"] == "running"
    assert detail["daemon_session_id"] == record.daemon_session_id
    assert detail["daemon_status"] == "idle"
    assert detail["daemon_model"] == "Worker-Model"
    assert detail["daemon_effort"] == "high"
    assert detail["daemon_pid"] == 4321
    assert detail["context_tokens"] == 1200
    assert detail["context_window"] == 200000
    assert detail["input_tokens"] == 340
    assert detail["output_tokens"] == 560
    assert detail["output_rate"] == 42.5
    assert detail["requests"] == 3
    assert detail["last_reply"] == "Final reply with findings"
    assert detail["created_at"] > 0 and detail["updated_at"] >= detail["created_at"]

    # Without a live daemon record, the live fields are null rather than missing.
    live.clear()
    offline = json.loads(await get_tool.handler(task_id=task_id))
    assert offline["daemon_status"] is None
    assert offline["context_tokens"] is None
    assert offline["requests"] is None
    # The transcript still supplies the worker's reply even when the daemon record is gone.
    assert offline["last_reply"] == "Final reply with findings"

    # An unreadable daemon registry degrades to null live fields instead of failing inspection.
    def broken_list_daemons() -> list[DaemonInfo]:
        raise RuntimeError("daemon registry unreadable")

    monkeypatch.setattr("zettcode.sdk.daemons.list_daemons", broken_list_daemons)
    unreadable = json.loads(await get_tool.handler(task_id=task_id))
    assert unreadable["daemon_status"] is None
    assert unreadable["daemon_pid"] is None
    assert unreadable["last_reply"] == "Final reply with findings"


async def test_get_tool_reads_the_configured_store_when_the_coordinator_has_no_store_root(tmp_path: Path, monkeypatch):
    custom_store = tmp_path / "custom-store"
    monkeypatch.setattr(
        "zettcode.config.load_config",
        lambda workspace, **kwargs: SimpleNamespace(store=custom_store),
    )
    live: dict[str, DaemonInfo] = {}

    async def spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        sid = f"daemon-{len(live) + 1}"
        info = DaemonInfo(session_id=sid, workspace=str(workspace), status="idle", permission="full")
        live[sid] = info
        return info

    async def stop(sid: str, *, force: bool = True, keep: bool = False) -> str:
        del force, keep
        live.pop(sid, None)
        return "stopped"

    coordinator = BotCoordinator(
        registry=BotRegistry(tmp_path / "bots.json"),
        tasks=BotTaskStore(tmp_path / "tasks"),
        worktrees=WorktreeManager(tmp_path / "worktrees"),
        spawn_worker=spawn,
        stop_worker=stop,
        list_workers=lambda: list(live.values()),
    )
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator.create_bot("Planner", repo, bot_id="planner", session_id="sess-planner")
    _bind_client(coordinator, "planner", "sess-planner")
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)

    task = json.loads(await ext._dispatch_tool("planner").handler(title="Build", prompt="Build it"))
    record = coordinator.get_task("planner", task["task_id"])
    assert record.worktree_path is not None and record.daemon_session_id is not None

    from zett_agent.messages import AssistantMessage

    from zettcode.engine.storage.store import SessionPersistenceMixin

    persistence = SessionPersistenceMixin(workspace=record.worktree_path, root=custom_store, move=False)
    await persistence.append(record.daemon_session_id, "r1", AssistantMessage(content="Reply from custom store"))

    detail = json.loads(await ext._get_tool("planner").handler(task_id=task["task_id"]))
    assert detail["last_reply"] == "Reply from custom store"


def test_latest_assistant_reply_skips_empty_messages_and_is_bounded():
    transcript = WorkerTranscript(
        daemon_session_id="d1",
        messages=(
            WorkerMessage(role="assistant", text="old"),
            WorkerMessage(role="user", text="not a reply"),
            WorkerMessage(role="assistant", text="   "),
            WorkerMessage(role="assistant", text="  newest  "),
        ),
    )
    assert latest_assistant_reply(transcript) == "newest"
    assert latest_assistant_reply(None) is None
    huge = WorkerTranscript(daemon_session_id="d1", messages=(WorkerMessage(role="assistant", text="x" * 9000),))
    bounded = latest_assistant_reply(huge)
    assert bounded is not None
    assert len(bounded) == LAST_REPLY_LIMIT
    assert bounded.endswith("…")


async def test_cancel_and_delete_tools_stop_workers_and_clean_records(tmp_path: Path):
    coordinator, _client, stopped = _bot_with_client(tmp_path)
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch = ext._dispatch_tool("planner")
    cancel_tool = ext._cancel_tool("planner")
    delete_tool = ext._delete_tool("planner")
    get_tool = ext._get_tool("planner")
    assert cancel_tool.name == BOT_CANCEL_TASK_TOOL
    assert delete_tool.name == BOT_DELETE_TASK_TOOL

    first = json.loads(await dispatch.handler(title="Cancel me", prompt="Do it"))
    second = json.loads(await dispatch.handler(title="Delete me", prompt="Do it"))

    cancelled = json.loads(await cancel_tool.handler(task_id=first["task_id"]))
    assert cancelled["status"] == "cancelled"
    assert stopped == ["daemon-1"]
    assert coordinator.get_task("planner", first["task_id"]).status == "cancelled"
    # No `reason` argument is needed; the optional note stays Bot-owned.
    assert cancelled["note"] == ""

    deleted = json.loads(await delete_tool.handler(task_id=second["task_id"], remove_worktree=True))
    assert deleted["task_id"] == second["task_id"]
    assert "daemon-2" in stopped
    assert coordinator.tasks.list_tasks("planner")[0].task_id == first["task_id"]
    missing = json.loads(await get_tool.handler(task_id=second["task_id"]))
    assert "Unknown task" in missing["error"]

    missing_cancel = json.loads(await cancel_tool.handler(task_id="nope"))
    assert "Unknown task" in missing_cancel["error"]
    missing_delete = json.loads(await delete_tool.handler(task_id="nope"))
    assert "Unknown task" in missing_delete["error"]

    # A tool constructed without a bot id reports the missing link rather than raising.
    no_bot = ext._dispatch_tool(None)
    error = json.loads(await no_bot.handler(title="T", prompt="P"))
    assert "without an associated bot_id" in error["error"]


async def test_dispatch_is_refused_when_the_bot_session_is_not_hosted(tmp_path: Path):
    coordinator, stopped = _make_coordinator(tmp_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    coordinator.create_bot("Planner", repo, bot_id="planner", session_id="sess-planner")
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch = ext._dispatch_tool("planner")

    error = json.loads(await dispatch.handler(title="Build", prompt="Build it"))
    assert "offline" in error["error"] or "not open" in error["error"]
    assert stopped == []
    assert coordinator.list_tasks("planner") == []


def test_tool_constants_cover_the_full_task_lifecycle_without_review():
    assert {
        BOT_DISPATCH_TASK_TOOL,
        BOT_LIST_TASKS_TOOL,
        BOT_GET_TASK_TOOL,
        BOT_UPDATE_TASK_TOOL,
        BOT_CANCEL_TASK_TOOL,
        BOT_DELETE_TASK_TOOL,
    } == {
        "bot_dispatch_task",
        "bot_list_tasks",
        "bot_get_task",
        "bot_update_task",
        "bot_cancel_task",
        "bot_delete_task",
    }


def test_dispatch_guidelines_record_user_assigned_tasks_only_and_use_plain_daemons_for_review():
    ext = BotOrchestratorExtension()
    dispatch = ext._dispatch_tool("planner")
    assert dispatch.name == BOT_DISPATCH_TASK_TOOL
    guidelines = "\n".join(dispatch.guidelines)
    assert "user-assigned task" in guidelines
    assert "Bot task ledger" in guidelines and "Bot Tasks panel" in guidelines
    assert "not user tasks" in guidelines
    assert "do not call this tool" in guidelines and "do not create a task record" in guidelines
    assert "plain daemon" in guidelines
    assert "daemon spawn" in guidelines and "--parent-session-id self" in guidelines
    assert "send_message" in guidelines and "/code-review" in guidelines
    assert "handle any fixes within the recorded task" in guidelines
    for banned in ("bot_review_task", "depends_on", "needs_changes", "review gate"):
        assert banned not in guidelines.lower()
    assert "wakeup" not in guidelines.lower()

    # The ledger tools describe their records as user-assigned tasks too.
    list_guidelines = "\n".join(ext._list_tool("planner").guidelines)
    get_guidelines = "\n".join(ext._get_tool("planner").guidelines)
    assert "user-assigned task records" in list_guidelines
    assert "user-assigned task's" in get_guidelines


async def test_dispatch_tool_supports_external_harness_override(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    registry = BotRegistry(tmp_path / "bots.json")
    tasks = BotTaskStore(tmp_path / "tasks")
    worktrees = WorktreeManager(tmp_path / "worktrees")
    seen: list[dict[str, Any]] = []

    async def spawn(workspace: Path, **kwargs: Any) -> DaemonInfo:
        seen.append(kwargs)
        return DaemonInfo(
            session_id="daemon-ext-1",
            status="idle",
            workspace=str(workspace),
            harness=str(kwargs.get("harness", "zettcode")),
        )

    coordinator = BotCoordinator(registry=registry, tasks=tasks, worktrees=worktrees, spawn_worker=spawn)
    coordinator.create_bot("Planner", repo, bot_id="planner", session_id="sess-planner")
    _bind_client(coordinator, "planner", "sess-planner")
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch = ext._dispatch_tool("planner")

    payload = json.loads(await dispatch.handler(title="Claude work", prompt="Run audit", harness="claude-code"))
    assert payload["harness"] == "claude-code"
    assert payload["permission"] == "auto"
    assert seen and seen[0]["harness"] == "claude-code"


async def test_bot_set_title_tool_registration_gating_schema_and_guidelines():
    from types import SimpleNamespace

    from zettcode.bots.extension import BOT_SET_TITLE_TOOL
    from zettcode.bots.roles import BUILTIN_BOT_ROLES

    ext = BotOrchestratorExtension()

    def _ctx(*, mode: str, bot_id: str | None, session_id: str = "sess-1", parent_session_id: str | None = None):
        registered: list[Any] = []
        ctx = SimpleNamespace(
            metadata={"mode": mode, **({"bot_id": bot_id} if bot_id else {})},
            config=SimpleNamespace(session_id=session_id, parent_session_id=parent_session_id),
            session_id=session_id,
            register_tool=registered.append,
        )
        return ctx, registered

    # 1. Ordinary general session: no bot_set_title tool registered.
    general_ctx, general_tools = _ctx(mode="general", bot_id=None)
    await ext.on_tool(general_ctx)  # type: ignore[arg-type]
    assert general_tools == []

    # 2. Subagent inside bot mode: no bot_set_title tool registered.
    sub_ctx, sub_tools = _ctx(mode="bot", bot_id="planner", parent_session_id="parent-1")
    await ext.on_tool(sub_ctx)  # type: ignore[arg-type]
    assert sub_tools == []

    # 3. Primary bot session: bot_set_title registered alongside task tools, taking only `title`.
    bot_ctx, bot_tools = _ctx(mode="bot", bot_id="planner")
    await ext.on_tool(bot_ctx)  # type: ignore[arg-type]
    by_name = {t.name: t for t in bot_tools}
    assert BOT_SET_TITLE_TOOL in by_name
    set_title = by_name[BOT_SET_TITLE_TOOL]
    props = set_title.parameters.get("properties", {}) if isinstance(set_title.parameters, dict) else {}
    assert set(props) == {"title"}, f"bot_set_title must only accept title, not arbitrary session_id: {props}"
    guidelines = "\n".join(set_title.guidelines)
    assert "conversation title" in guidelines.lower()
    assert "worktree task titles" in guidelines.lower()
    assert "automatic background title" in guidelines.lower()

    # Built-in role prompts teach the conversation-title vs task-title distinction.
    for role in BUILTIN_BOT_ROLES:
        assert "bot_set_title" in role.system_prompt


async def test_bot_set_title_persists_validates_scopes_and_blocks_auto_title_overwrite(tmp_path: Path):
    from zettcode.bots.extension import BOT_SET_TITLE_TOOL
    from zettcode.bots.presenters import BotToolsPresenter
    from zettcode.engine.storage import MAX_TITLE
    from zettcode.engine.storage.store import SessionPersistenceMixin
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.sdk.errors import SessionLockedError
    from zettcode.session_mode import MODE_BOT
    from zettcode.tui import DARK

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store_root = tmp_path / "store"
    persistence = SessionPersistenceMixin(workspace=repo, root=store_root, move=False)
    sid = "sess-planner-title"
    persistence.set_mode(sid, MODE_BOT, bot_id="planner")

    title_events: list[tuple[str, str, str]] = []
    coordinator, _stopped = _make_coordinator(tmp_path)
    coordinator.create_bot("Planner", repo, bot_id="planner", session_id=sid)
    unsub = coordinator.subscribe_title(lambda b, s, t: title_events.append((b, s, t)))

    class _HostedSession:
        def __init__(self, session_id: str, bot_id: str) -> None:
            self.id = session_id
            self.mode = MODE_BOT
            self.bot_id = bot_id
            self.fail_locked = False

        @property
        def title(self) -> str | None:
            return persistence.session_title(self.id)

        async def rename(self, new_title: str) -> str:
            if self.fail_locked:
                raise SessionLockedError("session is locked by another process")
            await persistence.set_title(self.id, new_title)
            return new_title.strip()

    hosted_session = _HostedSession(sid, "planner")
    coordinator.bind_host(
        bot_client=lambda bot: SimpleNamespace(session=hosted_session) if bot.bot_id == "planner" else None
    )

    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator, session_store=persistence)
    tool_obj = ext._set_title_tool("planner", sid)

    # 1. Success: trims & collapses embedded line breaks, persists to metadata.json, emits title event.
    first = json.loads(await tool_obj.handler(title="  Payment retry\ninvestigation  "))
    assert first == {
        "bot_id": "planner",
        "session_id": sid,
        "previous_title": None,
        "title": "Payment retry investigation",
    }
    assert persistence.session_title(sid) == "Payment retry investigation"
    assert title_events == [("planner", sid, "Payment retry investigation")]

    # 2. Manual-title precedence: persistence already has a title, so automatic title_session is a no-op.
    assert persistence.session_title(sid) is not None

    # 3. Overwrite returns previous_title and updates persisted title cleanly without touching task records.
    second = json.loads(await tool_obj.handler(title="Retry backoff follow-up"))
    assert second["previous_title"] == "Payment retry investigation"
    assert second["title"] == "Retry backoff follow-up"
    assert persistence.session_title(sid) == "Retry backoff follow-up"
    assert coordinator.list_tasks("planner") == []

    # 4. Validation & ANSI/control sanitization leave persisted metadata intact on bad inputs.
    for bad in ("", "   \n\t  ", "\x1b[31m\x00\x07", "x" * (MAX_TITLE + 1)):
        err = json.loads(await tool_obj.handler(title=bad))
        assert "between 1 and" in err["error"]
    assert persistence.session_title(sid) == "Retry backoff follow-up"

    sanitized = json.loads(await tool_obj.handler(title="\x1b[31mRetry\x1b[0m\tbackoff\x07 follow-up"))
    assert sanitized["title"] == "Retry backoff follow-up"
    assert persistence.session_title(sid) == "Retry backoff follow-up"

    # 5. Missing bot_id, wrong session_id (cannot rename another session), and locked store fail cleanly.
    no_bot_err = json.loads(await ext._set_title_tool(None, sid).handler(title="Valid"))
    assert "without an associated bot_id" in no_bot_err["error"]

    wrong_sid_err = json.loads(await ext._set_title_tool("planner", "other-session").handler(title="Valid"))
    assert "only owns session" in wrong_sid_err["error"]

    hosted_session.fail_locked = True
    locked_err = json.loads(await tool_obj.handler(title="Should fail"))
    assert "locked" in locked_err["error"]
    assert persistence.session_title(sid) == "Retry backoff follow-up"
    hosted_session.fail_locked = False

    # 6. Fallback store path enforces bot mode/ownership and single-writer locking.
    from zettcode.engine.storage.locks import LOCK_FILE
    from zettcode.filelock import SingletonLock

    coordinator.bind_host()
    # Held lock by another writer must refuse without corrupting metadata.json.
    foreign_lock = SingletonLock(persistence.session_dir(sid) / LOCK_FILE)
    assert foreign_lock.acquire()
    try:
        lock_err = json.loads(await tool_obj.handler(title="Should refuse while locked"))
        assert "another process" in lock_err["error"]
        assert persistence.session_title(sid) == "Retry backoff follow-up"
    finally:
        foreign_lock.release()

    fallback_res = json.loads(await tool_obj.handler(title="Daemon-hosted Bot title"))
    assert fallback_res["title"] == "Daemon-hosted Bot title"
    assert fallback_res["previous_title"] == "Retry backoff follow-up"
    assert persistence.session_title(sid) == "Daemon-hosted Bot title"

    # A detached/general session (mode="general", bot_id=None) must be refused on the fallback path.
    persistence.set_mode(sid, "general", bot_id=None)
    detached_err = json.loads(await tool_obj.handler(title="Should refuse detached"))
    assert "not in bot mode" in detached_err["error"]
    assert persistence.session_title(sid) == "Daemon-hosted Bot title"
    persistence.set_mode(sid, MODE_BOT, bot_id="planner")

    # Offline without fallback store refuses cleanly.
    ext_no_store = BotOrchestratorExtension(coordinator_provider=lambda: coordinator, session_store=None)
    offline_err = json.loads(await ext_no_store._set_title_tool("planner", sid).handler(title="Offline"))
    assert "not hosted" in offline_err["error"]
    assert persistence.session_title(sid) == "Daemon-hosted Bot title"

    # 7. Presenter renders bot_set_title cleanly.
    presenter = BotToolsPresenter()
    entry = ToolEntry(
        id="e1",
        call_id="c1",
        tool=BOT_SET_TITLE_TOOL,
        title="bot_set_title",
        text=json.dumps(second),
        status=EntryStatus.COMPLETED,
    )
    rendered = "\n".join("".join(span.text for span in line.spans) for line in presenter.lines(entry, 80, DARK, 0))
    assert "Set Title" in rendered
    assert "Retry backoff follow-up" in rendered
    assert "Payment retry investigation" in rendered

    unsub()


async def test_dispatch_tool_recovers_from_transient_unknown_session_and_rolls_back_when_unreachable(tmp_path: Path):
    """``bot_dispatch_task`` succeeds across a transient registration race and rolls back cleanly if never reachable."""
    from zettcode.sdk.errors import SendError

    coordinator, client, stopped = _bot_with_client(tmp_path)
    coordinator._dispatch_send_timeout = 0.25
    coordinator._dispatch_retry_delays = (0.01, 0.01, 0.01)
    ext = BotOrchestratorExtension(coordinator_provider=lambda: coordinator)
    dispatch = ext._dispatch_tool("planner")

    # 1. Transient "no active session is called '<uuid>'" on attempt 1 succeeds on attempt 2.
    calls = 0
    orig_send = client.send

    async def flaky_send(to: str, text: str, *, direct: bool = False, mode: str = "steer", images: Any = ()) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SendError("unknown", f"no active session is called '{to}'")
        return await orig_send(to, text, direct=direct, mode=mode, images=images)

    client.send = flaky_send
    ok_payload = json.loads(await dispatch.handler(title="Transient race", prompt="Recover cleanly"))
    assert "error" not in ok_payload
    assert ok_payload["status"] == "running"
    assert calls == 2

    # 2. Persistent "no active session is called '<uuid>'" returns a clear JSON error and leaves no orphan record.
    async def always_unknown(to: str, text: str, *, direct: bool = False, mode: str = "steer", images: Any = ()) -> Any:
        del text, direct, mode, images
        raise SendError("unknown", f"no active session is called '{to}'")

    client.send = always_unknown
    err_payload = json.loads(await dispatch.handler(title="Never registered", prompt="Should fail cleanly"))
    assert "no active session is called" in err_payload["error"]
    assert len(coordinator.list_tasks("planner")) == 1
    assert "daemon-2" in stopped


def test_bot_tools_presenter_renders_multiline_fields_without_embedded_newlines():
    """Multi-line note, last_reply, prompt, and error render all lines with zero ``\\n`` or ``\\r`` inside spans."""
    from zettcode.bots import BotToolsPresenter
    from zettcode.plugin_api.entries import EntryStatus, ToolEntry
    from zettcode.tui import DARK

    presenter = BotToolsPresenter()

    # 1. Detail card (`bot_get_task`) with multiline note, last_reply, prompt, and error.
    detail_entry = ToolEntry(
        id="e-detail",
        call_id="c-detail",
        tool=BOT_GET_TASK_TOOL,
        title="bot_get_task",
        status=EntryStatus.COMPLETED,
        expanded=True,
        text=json.dumps(
            {
                "task_id": "t-multi",
                "title": "Title line1\nTitle line2",
                "status": "failed",
                "note": "Note alpha\nNote beta\r\nNote gamma",
                "last_reply": "Reply one\n\nReply two\rReply three",
                "prompt": "Prompt first\nPrompt second",
                "error": "Error top\nError bottom",
            }
        ),
    )
    detail_lines = presenter.lines(detail_entry, 100, DARK, 0)
    for line in detail_lines:
        for span in line.spans:
            assert "\n" not in span.text and "\r" not in span.text
    detail_text = "\n".join("".join(s.text for s in line.spans) for line in detail_lines)
    for expected in (
        "Note alpha",
        "Note beta",
        "Note gamma",
        "Reply one",
        "Reply two",
        "Reply three",
        "Prompt first",
        "Prompt second",
        "Error top",
        "Error bottom",
    ):
        assert expected in detail_text

    # 2. Dispatch card (`_card_rows`) with multiline error.
    dispatch_entry = ToolEntry(
        id="e-disp",
        call_id="c-disp",
        tool=BOT_DISPATCH_TASK_TOOL,
        title="bot_dispatch_task",
        status=EntryStatus.FAILED,
        text=json.dumps(
            {
                "task_id": "t-disp",
                "title": "Dispatch\nTitle",
                "status": "failed",
                "error": "Dispatch err 1\nDispatch err 2",
            }
        ),
    )
    dispatch_lines = presenter.lines(dispatch_entry, 100, DARK, 0)
    for line in dispatch_lines:
        for span in line.spans:
            assert "\n" not in span.text and "\r" not in span.text
    dispatch_text = "\n".join("".join(s.text for s in line.spans) for line in dispatch_lines)
    assert "Dispatch err 1" in dispatch_text
    assert "Dispatch err 2" in dispatch_text

    # 3. Tool-level error (`_error_rows`) with multiline error string.
    err_entry = ToolEntry(
        id="e-err",
        call_id="c-err",
        tool=BOT_GET_TASK_TOOL,
        title="bot_get_task",
        status=EntryStatus.FAILED,
        text=json.dumps({"error": "Tool fail line A\r\nTool fail line B"}),
    )
    err_lines = presenter.lines(err_entry, 100, DARK, 0)
    for line in err_lines:
        for span in line.spans:
            assert "\n" not in span.text and "\r" not in span.text
    err_text = "\n".join("".join(s.text for s in line.spans) for line in err_lines)
    assert "Tool fail line A" in err_text
    assert "Tool fail line B" in err_text
