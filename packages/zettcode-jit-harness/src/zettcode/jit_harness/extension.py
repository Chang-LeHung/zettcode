"""The just-in-time harness, kept behind a switch and workspace-scoped per-session activation.

The framework's :class:`~zett_agent.jit_harness.JITHarnessExtension` lets the model write small Python tools of its
own and run them. Each workspace can keep multiple named harnesses under ``<harness_dir>/<workspace-hash>/<name>/``,
while each session loads at most one harness at a time (either a workspace harness or a global library harness).

Multiple sessions or processes may share the same workspace harness simultaneously; mutations are gated by a
cross-process lock file under ``<workspace-root>/.locks/<name>.lock``. Only the session/process holding the lock
can modify files inside the harness directory or create repositories in it; other sessions (including inherited
subagents) load it in read-only shared mode.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from zett_agent.agent import AgentRunContext
from zett_agent.events import AgentEvent, AgentEventType
from zett_agent.extensions.base import ModelRequestNext, ToolCallNext
from zett_agent.jit_harness import BAN_TOOLS_FILE, JITHarnessExtension
from zett_agent.messages import ToolCall, ToolMessage
from zett_agent.model import ModelEvent, ModelRequest
from zett_agent.tools.base import AgentTool, ToolExecutionMode, ToolResult, tool

from zettcode.engine.dialogue.side import is_side_run
from zettcode.engine.extensions.harness_switch import HarnessSwitch
from zettcode.engine.extensions.mcp_notice import HARNESS_NOTICE_EVENT_NAME, notice_payload
from zettcode.engine.harness_workspace import inspect_lock

from .selection import ALL_SESSIONS, HarnessChoice, HarnessChoices
from .stats import Scan, UsageReport, build_report, scan_tool_calls

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zett_agent.jit_harness import JITHarness as JITToolbox
    from zett_agent.jit_harness import JITToolHost

#: The control tool this repository replaces with its own, answered from the session's stored conversation.
PROFILE_TOOL_NAME = "profile_tools"

#: The control tools the framework's harness offers. The transcript names their rows, so the names are here as well;
#: a test ties both to the framework's own list, so a rename fails instead of sending the rows back to JSON.
MANAGEMENT_TOOL_NAMES: tuple[str, ...] = ("repo_create", "repo_load", "repo_unload", PROFILE_TOOL_NAME)

#: File-mutating coding tools guarded when a session does not hold the harness write lock.
_WRITE_TOOL_NAMES = frozenset({"write_file", "edit"})

__all__ = ["MANAGEMENT_TOOL_NAMES", "PROFILE_TOOL_NAME", "SwitchedHarness"]


class SwitchedHarness(JITHarnessExtension):
    """The framework's harness, inert while its switch is off or when no harness is active for the session."""

    include_notes = True

    def __init__(
        self,
        root: str | Path,
        switch: HarnessSwitch,
        *,
        host_factory: Callable[[], JITToolHost] | None = None,
        boundary: Callable[[], str] | None = None,
        unbounded: Callable[[], bool] | None = None,
        legacy_root: str | Path | None = None,
        choices: HarnessChoices | None = None,
        session_file: Callable[[str], Path | None] | None = None,
        workspace_mode: bool = False,
        read_only: bool = False,
    ) -> None:
        """Keep JIT harnesses under ``root``, follow ``switch``, and enforce per-session activation and write locks.

        Args:
            root: Workspace harness root directory.
            switch: Global plugin switch; inert when off.
            host_factory: Subprocess host builder for running repository code.
            boundary: Sandbox boundary key; changing it restarts the child host.
            unbounded: Whether this machine has no sandbox.
            legacy_root: Pre-workspace harness root (migrated on demand when not in workspace_mode).
            choices: Session-to-harness activation manager and write-lock coordinator.
            session_file: Callback returning the stored conversation path for ``profile_tools``.
            workspace_mode: When ``True``, a session only mounts the harness when ``choices.effective(...)``
                resolves to an active harness (never creating an implicit per-session directory).
            read_only: When ``True`` (e.g. inherited by a subagent or child daemon), never acquires the write lock
                and rejects all mutations to the loaded harness.
        """
        super().__init__(root, host_factory=host_factory, enforce_ban_tools=True)
        self._root = Path(root)
        self._legacy_root = Path(legacy_root) if legacy_root is not None else None
        self._switch = switch
        self._boundary = boundary
        self._unbounded = unbounded
        self._said_unbounded: set[str] = set()
        self._built: dict[str, str] = {}
        self._pending: set[str] = set()
        self._moved: set[str] = set()
        self._engaged: set[str] = set()
        self._choices = choices
        self._session_file = session_file
        self._workspace_mode = workspace_mode
        self._read_only = read_only
        #: Resolved harness directory per session for the active/last request.
        self._session_dirs: dict[str, Path] = {}
        #: Whether each session currently holds the write lock for its active harness.
        self._writable: dict[str, bool] = {}
        if choices is not None:
            choices.add_listener(self._choice_changed)

    def _resolve_choice(self, context: AgentRunContext) -> HarnessChoice | None:
        """Resolve the active harness for ``context`` (inheriting from parent for read-only subagents)."""
        if self._choices is None:
            return None
        if self._read_only:
            parent_id = getattr(context, "parent_session_id", None) or getattr(
                getattr(context, "config", None), "parent_session_id", None
            )
            if parent_id:
                parent_choice = self._choices.effective(parent_id)
                if parent_choice is not None:
                    return parent_choice
        return self._choices.effective(context.session_id)

    def session_directory(self, session_id: str) -> Path:
        """Return the harness directory this session works in."""
        if session_id in self._session_dirs:
            return self._session_dirs[session_id]
        selected = self._choices.directory(session_id) if self._choices is not None else None
        return selected if selected is not None else super().session_directory(session_id)

    def _is_writable(self, session_id: str) -> bool:
        """Return whether ``session_id`` may modify files in its loaded harness."""
        if self._read_only:
            return False
        if not self._workspace_mode and self._choices is None:
            return True
        return self._writable.get(session_id, not self._workspace_mode)

    def _read_only_reason(self, session_id: str, directory: Path | None) -> str:
        """Explain why mutations are blocked for ``session_id``."""
        if self._read_only:
            return (
                "This session inherited the harness in read-only shared mode. "
                "You can call its tools, but you cannot modify its files."
            )
        choice = self._choices.effective(session_id) if self._choices is not None else None
        if choice is not None and choice.scope == "library":
            return (
                f"Library harness `{choice.display_name}` is read-only. "
                "Use `/harness fork` to copy it into this workspace before editing."
            )
        if directory is not None:
            owner = inspect_lock(directory, prune_stale=True)
            if owner is not None and not owner.is_owner(session_id):
                return (
                    f"Harness `{directory.name}` is write-locked by {owner.describe()}. "
                    "You can use its tools in read-only shared mode, or create a new harness with `/harness new <name>`."
                )
        return (
            "This session does not hold the write lock for the active harness. "
            "Use `/harness new <name>` to create a writable harness."
        )

    def _choice_changed(self, session_id: str) -> None:
        """Close the host built for the directory this session used before the choice changed."""
        if session_id == ALL_SESSIONS:
            with self._lock:
                known = list(self._sessions)
            affected = [each for each in known if self._choices is None or self._choices.target(each) is None]
        else:
            affected = [session_id]
        for each in affected:
            self._session_dirs.pop(each, None)
            self._writable.pop(each, None)
            if not self._forget(each, keep_notice=True):
                self._pending.add(each)
                self._moved.add(each)

    def engaged(self, context: AgentRunContext) -> bool:
        """Return whether this request was given the harness."""
        return context.session_id in self._engaged

    async def on_tool(self, context: AgentRunContext) -> None:
        """Mount the harness's tools when enabled and a harness is active for this session."""
        if is_side_run(context):
            return
        if not self._workspace_mode and self._legacy_root is not None:
            from zettcode.engine.harness_paths import move_session

            move_session(self._legacy_root, self._root, context.session_id)
        if not self._switch.on:
            return

        session_id = context.session_id
        if self._workspace_mode:
            choice = self._resolve_choice(context)
            if choice is None or not choice.directory.is_dir():
                self._session_dirs.pop(session_id, None)
                self._writable.pop(session_id, None)
                if not self._read_only and self._choices is not None:
                    self._choices.release_session_lock(session_id)
                if not self._forget(session_id, keep_notice=True):
                    self._pending.add(session_id)
                    self._moved.add(session_id)
                return
            previous_dir = self._session_dirs.get(session_id)
            if previous_dir is not None and previous_dir != choice.directory:
                if not self._forget(session_id, keep_notice=True):
                    self._pending.add(session_id)
                    self._moved.add(session_id)
            self._session_dirs[session_id] = choice.directory
            if self._read_only or choice.read_only or choice.scope != "workspace":
                self._writable[session_id] = False
            elif self._choices is not None:
                self._writable[session_id] = self._choices.ensure_lock(session_id)
            else:
                self._writable[session_id] = True
        elif self._choices is not None:
            choice = self._resolve_choice(context)
            if choice is not None:
                self._session_dirs[session_id] = choice.directory
                if self._read_only or choice.read_only or choice.scope != "workspace":
                    self._writable[session_id] = False
                else:
                    self._writable[session_id] = self._choices.ensure_lock(session_id)
            else:
                self._session_dirs.pop(session_id, None)
                self._writable[session_id] = not self._read_only

        await self._prepare_session(session_id)
        await self._say_unbounded(context)
        await super().on_tool(context)
        self._engaged.add(session_id)

    async def _prepare_session(self, session_id: str) -> None:
        """Flush a pending folder or boundary reset before mounting, waiting out any detached load."""
        for _ in range(2):
            if session_id in self._pending:
                moved = session_id in self._moved
                if self._forget(session_id, keep_notice=moved):
                    self._pending.discard(session_id)
                    self._moved.discard(session_id)
            self._follow_boundary(session_id)
            if session_id not in self._pending:
                return
            if not await self._wait_for_detached_load(session_id):
                return

    async def _wait_for_detached_load(self, session_id: str) -> bool:
        """Wait for an unfinished background repository load so a pending forget can run."""
        with self._lock:
            harness = self._sessions.get(session_id)
            if harness is None or harness.active:
                return False
            pending = harness._detached_load()
        if pending is None:
            return False
        if pending.get_loop() is not asyncio.get_running_loop():
            raise RuntimeError("This session's repository is loading in another event loop")
        try:
            await asyncio.shield(pending)
        except Exception:
            if not pending.done():
                raise
        return True

    def management_tools(self, harness: JITToolbox) -> Sequence[AgentTool]:
        """Return the framework's control tools, with ``profile_tools`` reading the stored conversation
        and ``repo_create`` guarded by the write lock."""
        with self._lock:
            session_id = next((sid for sid, held in self._sessions.items() if held is harness), "")
        writable = self._is_writable(session_id)
        directory = self._session_dirs.get(session_id)
        tools: list[AgentTool] = []
        for each in super().management_tools(harness):
            if each.name == PROFILE_TOOL_NAME:
                tools.append(self._usage_tool(harness, session_id))
            elif each.name == "repo_create" and not writable:
                tools.append(self._readonly_repo_create(session_id, directory))
            else:
                tools.append(each)
        return tuple(tools)

    def _readonly_repo_create(self, session_id: str, directory: Path | None) -> AgentTool:
        reason = self._read_only_reason(session_id, directory)

        @tool(execution_mode=ToolExecutionMode.SERIAL)
        async def repo_create(repo: str) -> str:
            """Create a repository in the active JIT harness (unavailable in read-only shared mode).

            Args:
                repo: Repository directory name.

            Snippet:
                repo_create(repo="helpers")

            Guidelines:
                - This harness is currently loaded in read-only shared mode; do not attempt to mutate it.
            """
            raise PermissionError(f"Cannot create repository `{repo}`: {reason}")

        return repo_create

    def _usage_tool(self, harness: JITToolbox, session_id: str) -> AgentTool:
        """Return ``profile_tools`` for one session: the framework's name and arguments, answered from its file."""
        session_file = self._session_file

        @tool(execution_mode=ToolExecutionMode.SERIAL)
        async def profile_tools(names: list[str] | None = None, calls: int = 0) -> UsageReport:
            """Show how tools have done in this session: calls, success rate, time, input and output size, errors.

            Read from this session's stored conversation, so it works for any tool, yours or the application's, and
            for calls made before the last restart. A tool never called shows zeros.

            Args:
                names: Up to 10 tool names to inspect, each with its recent errors. Omit it to
                    see the repository's tools and every tool called so far.
                calls: How much of the conversation to count: 0 the current context (since the last compaction), a
                    positive number that many recent tool calls, or -1 every stored call, compacted history included.

            Snippet:
                profile_tools()
                profile_tools(names=["twice"])
                profile_tools(calls=-1)

            Guidelines:
                - Read it before building or changing a tool, and when deciding what to unload or delete.
                - A low success rate or a repeated error means fix the tool; calls of 0 means it may not be needed.
                - `window` says how much of the conversation was read; `calls=-1` reads all of it, however long.
            """
            path = session_file(session_id) if session_file is not None else None
            scan = (
                await asyncio.to_thread(scan_tool_calls, path, calls=calls)
                if path is not None
                else Scan(requested=calls)
            )
            catalog = {entry["name"]: entry for entry in harness.list_tools()}
            return build_report(scan, catalog, names, management=harness.management_names)

        return profile_tools

    async def _say_unbounded(self, context: AgentRunContext) -> None:
        """Tell the reader, once per session, that this machine cannot bound the code the model writes."""
        if self._unbounded is None or not self._unbounded() or context.session_id in self._said_unbounded:
            return
        try:
            await context.emit(
                AgentEvent(
                    type=AgentEventType.CUSTOM,
                    session_id=context.session_id,
                    name=HARNESS_NOTICE_EVENT_NAME,
                    payload=notice_payload(
                        "this machine has no sandbox, so the tools the model writes run with your own access; "
                        "`/plugins` turns the harness plugin off",
                        "warn",
                    ),
                )
            )
        except Exception:  # noqa: BLE001 - news is never what stops a request
            return
        self._said_unbounded.add(context.session_id)

    def _follow_boundary(self, session_id: str) -> None:
        """Forget a session whose host was built for a boundary that is no longer in force."""
        if self._boundary is None:
            return
        now = self._boundary()
        built = self._built.get(session_id)
        if built is None:
            self._built[session_id] = now
            return
        if built == now:
            return
        if self._forget(session_id):
            self._built[session_id] = now
        else:
            self._pending.add(session_id)

    def _forget(self, session_id: str, *, keep_notice: bool = False) -> bool:
        """Close a session's child now, or say that the request in flight still holds it."""
        try:
            self.forget_session(session_id)
        except KeyError:
            self._drop(session_id, keep_notice=keep_notice)
            return True
        except RuntimeError:
            return False
        self._drop(session_id, keep_notice=keep_notice)
        return True

    def _drop(self, session_id: str, *, keep_notice: bool = False) -> None:
        """Forget what this window remembered about a session the framework no longer holds."""
        self._built.pop(session_id, None)
        self._moved.discard(session_id)
        self._pending.discard(session_id)
        if not keep_notice:
            self._said_unbounded.discard(session_id)

    async def on_ban_tools_error(self, context: AgentRunContext, error: Exception) -> None:
        """Show the framework's ban-list error in the transcript for the failed snapshot."""
        directory = self.get_harness(context.session_id).repo_path
        path = directory / BAN_TOOLS_FILE if directory is not None else BAN_TOOLS_FILE
        await context.emit(
            AgentEvent(
                type=AgentEventType.CUSTOM,
                session_id=context.session_id,
                name=HARNESS_NOTICE_EVENT_NAME,
                payload=notice_payload(f"Could not read {path}: {error}. Fix the file to update tool bans.", "warn"),
            )
        )

    async def on_state(self, context: AgentRunContext) -> None:
        """Adopt late tool registrations, for a request that has the harness."""
        if self.engaged(context):
            await super().on_state(context)

    def _targets_harness_dir(self, call: ToolCall, harness_dir: Path) -> bool:
        """Return whether a file-writing tool call targets a path inside ``harness_dir``."""
        args = call.arguments
        if not isinstance(args, dict):
            return False
        raw = args.get("path") or args.get("file_path")
        if not isinstance(raw, str) or not raw.strip():
            return False
        try:
            candidate = Path(raw).expanduser().resolve()
            root = harness_dir.resolve()
            return candidate == root or candidate.is_relative_to(root)
        except (OSError, RuntimeError, ValueError):
            return False

    async def on_tool_call(self, context: AgentRunContext, call: ToolCall, call_next: ToolCallNext) -> ToolResult:
        """Run a call through the harness when engaged, enforcing write-lock protection on harness files."""
        if not self.engaged(context):
            return await call_next()
        if call.name in _WRITE_TOOL_NAMES and not self._is_writable(context.session_id):
            directory = self._session_dirs.get(context.session_id)
            if directory is not None and self._targets_harness_dir(call, directory):
                raise PermissionError(self._read_only_reason(context.session_id, directory))
        return await super().on_tool_call(context, call, call_next)

    async def before_tool(self, context: AgentRunContext, call: ToolCall) -> None:
        """Announce a harness tool call, when engaged."""
        if self.engaged(context):
            await super().before_tool(context, call)

    async def after_tool(
        self, context: AgentRunContext, call: ToolCall, result: ToolMessage, error: Exception | None
    ) -> None:
        """Report a harness tool call's outcome, when engaged."""
        if self.engaged(context):
            await super().after_tool(context, call, result, error)

    async def on_model_request(
        self, context: AgentRunContext, request: ModelRequest, call_next: ModelRequestNext
    ) -> AsyncIterator[ModelEvent]:
        """Add the harness's guidance to the request, when engaged; leave it untouched when not."""
        if not self.engaged(context):
            async for event in call_next(request):
                yield event
            return
        async for event in super().on_model_request(context, request, call_next):
            yield event

    def _release(self, context: AgentRunContext) -> None:
        """Let go of what the request held, and forget that it had the harness."""
        self._engaged.discard(context.session_id)
        super()._release(context)
        if context.session_id in self._pending:
            moved = context.session_id in self._moved
            if self._forget(context.session_id, keep_notice=moved):
                self._pending.discard(context.session_id)
                self._moved.discard(context.session_id)
                if self._boundary is not None:
                    self._built[context.session_id] = self._boundary()
