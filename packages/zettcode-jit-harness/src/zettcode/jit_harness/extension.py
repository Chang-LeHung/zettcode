"""The just-in-time harness, kept behind a switch the reader can flip between two requests.

The framework's :class:`~zett_agent.jit_harness.JITHarnessExtension` lets the model write small Python tools of its
own and run them. That is opt-in by nature, and it is not behind the shell's permission level by itself: the plugin
puts a child process (and, below `full`, a sandbox) between that code and this window. So it is registered always and
does nothing until switched on, which is what lets the ``/plugins`` switch take effect on the next start without rebuilding
the client.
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

from zettcode.engine.extensions.harness_switch import HarnessSwitch
from zettcode.engine.extensions.mcp_notice import HARNESS_NOTICE_EVENT_NAME, notice_payload

from .selection import ALL_SESSIONS, HarnessChoices
from .stats import Scan, UsageReport, build_report, scan_tool_calls

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zett_agent.jit_harness import JITHarness as JITToolbox
    from zett_agent.jit_harness import JITToolHost

#: The control tool this repository replaces with its own, answered from the session's stored conversation.
PROFILE_TOOL_NAME = "profile_tools"

#: The control tools the framework's harness offers. The transcript names their rows, so the names are here as well;
#: a test ties both to the framework's own list, so a rename fails instead of sending the rows back to JSON.
MANAGEMENT_TOOL_NAMES: tuple[str, ...] = ("repo_create", "repo_load", "repo_unload", PROFILE_TOOL_NAME)

__all__ = ["MANAGEMENT_TOOL_NAMES", "PROFILE_TOOL_NAME", "SwitchedHarness"]


class SwitchedHarness(JITHarnessExtension):
    """The framework's harness, inert while its switch is off.

    Every hook that changes a request first asks the switch. A hook that only releases what a request held is left
    alone, so a request that began with the harness on still lets go of it cleanly. The switch is read once per
    request, in ``on_tool``, because ``/harness`` waits for an idle shell: no request sees it change halfway.

    The repository's reusable notes are named in the guidance block: a note is only found by a model that knows it
    exists, and the catalog carries each note's name, kind, description and path — never its body, which ``repo_load``
    reads when the model asks. It is the framework's own bound (``MAX_NOTE_CATALOG_CHARS``), so a large repository
    drops whole entries rather than cutting one.
    """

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
    ) -> None:
        """Keep each session's repository under ``root``, and follow ``switch``.

        Args:
            root: Directory that holds one subdirectory per session.
            switch: Whether the harness is on for a request.
            host_factory: Where a session's repository code runs, called once per session; ``None`` keeps the
                framework's default, which imports it here. The plugin passes one that puts a child process between
                the model's code and this window, inside a sandbox unless the reader gave the model everything.
            boundary: What the host was built for — the shell level, in the plugin's words — read once per request.
                A session's host is made once, so a level that changed since it was built (``/permission full``
                while code was already running under a sandbox) would otherwise leave the old answer in force.
                When it differs, the session is forgotten, which closes its child and builds the next host for the
                level now in force.
            unbounded: Whether the level in force promises a boundary this machine does not have. The code the model
                wrote then runs with the reader's own access, which they are told once per session.
            legacy_root: The root from before the workspace level, whose session directory is moved under ``root``
                the first time that session asks for it.
            choices: The harness a session works in when it is not its own — one it borrowed, else the default every
                session shares (``/harness use``); its directory replaces this session's own until cleared.
            session_file: Where a session's stored conversation is, or ``None`` when it has none: ``profile_tools``
                reads how tools have done from it, instead of counting calls while they run.
        """
        super().__init__(root, host_factory=host_factory, enforce_ban_tools=True)
        self._root = Path(root)
        self._legacy_root = Path(legacy_root) if legacy_root is not None else None
        self._switch = switch
        self._boundary = boundary
        self._unbounded = unbounded
        #: Sessions already told that their repository code has no boundary on this machine.
        self._said_unbounded: set[str] = set()
        #: The boundary each session's host was built for, so a change of level is noticed.
        self._built: dict[str, str] = {}
        #: Sessions whose child must be closed once the request in flight lets go of them.
        self._pending: set[str] = set()
        #: Those of them waiting because their *folder* changed, not the boundary: they do not say the notice again.
        self._moved: set[str] = set()
        #: Sessions whose current request has the harness, set by ``on_tool`` and cleared when it is released.
        self._engaged: set[str] = set()
        #: The harness each session borrowed from another session, and the default every session shares, if any.
        self._choices = choices
        self._session_file = session_file
        if choices is not None:
            choices.add_listener(self._choice_changed)

    def session_directory(self, session_id: str) -> Path:
        """Return the harness directory this session works in: borrowed, else the shared default, else its own."""
        selected = self._choices.directory(session_id) if self._choices is not None else None
        return selected if selected is not None else super().session_directory(session_id)

    def _choice_changed(self, session_id: str) -> None:
        """Close the host built for the directory this session used before the choice changed.

        The default changing moves the folder of every session that has not borrowed another one: those are closed
        (the one a request still holds is left for the release path). A session that borrowed a folder is working in
        the same place as before, so its loaded repository and its notices are left alone.
        """
        if session_id == ALL_SESSIONS:
            with self._lock:
                known = list(self._sessions)
            affected = [each for each in known if self._choices is None or self._choices.target(each) is None]
        else:
            affected = [session_id]
        for each in affected:
            if not self._forget(each, keep_notice=True):
                # The command refuses while a request runs; leave the old host for the release path if one slips by.
                self._pending.add(each)
                self._moved.add(each)

    def engaged(self, context: AgentRunContext) -> bool:
        """Return whether this request was given the harness."""
        return context.session_id in self._engaged

    async def on_tool(self, context: AgentRunContext) -> None:
        """Mount the harness's tools, when it is on — in a host built for the level in force now."""
        if self._legacy_root is not None:
            from zettcode.engine.harness_paths import move_session

            move_session(self._legacy_root, self._root, context.session_id)
        if not self._switch.on:
            return
        await self._prepare_session(context.session_id)
        await self._say_unbounded(context)
        await super().on_tool(context)
        self._engaged.add(context.session_id)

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
        """Return the framework's control tools, with ``profile_tools`` reading the stored conversation.

        The framework's own counts what ran while this process was up, in memory, and is gone with it. Every finished
        call is already a line of the session's conversation file, with its time and what it handed back, so the same
        answer comes from there: for any tool, from before the last restart as well, and with nothing wrapped around a
        call to measure it. The session is found from the harness it is handed, which the framework keeps by session.
        """
        with self._lock:
            session_id = next((sid for sid, held in self._sessions.items() if held is harness), "")
        return tuple(
            self._usage_tool(harness, session_id) if each.name == PROFILE_TOOL_NAME else each
            for each in super().management_tools(harness)
        )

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
            # A long conversation is tens of megabytes: read it off the event loop.
            scan = (
                await asyncio.to_thread(scan_tool_calls, path, calls=calls)
                if path is not None
                else Scan(requested=calls)
            )
            catalog = {entry["name"]: entry for entry in harness.list_tools()}
            return build_report(scan, catalog, names, management=harness.management_names)

        return profile_tools

    async def _say_unbounded(self, context: AgentRunContext) -> None:
        """Tell the reader, once per session, that this machine cannot bound the code the model writes.

        A machine with no sandbox passes ``None`` to the host, which runs the child with the reader's own access. The
        harness says so because the model's own tools are not a shell command and none of the shell's fallbacks apply
        to them. A line of news must never be what stops a request, so a failure to publish it is dropped.
        """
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
        # Its child was started without (or with) a boundary the reader has since changed: close it, and let the next
        # request build the host the boundary asks for. A fail-open sandbox is the case that matters. The new value is
        # recorded only once the old child is really gone, so a forget that had to wait is tried again next time.
        # This path and the release path forget alike (neither keeps the notice); a change of folder is the one that
        # does, because only there the boundary is untouched.
        if self._forget(session_id):
            self._built[session_id] = now
        else:
            self._pending.add(session_id)

    def _forget(self, session_id: str, *, keep_notice: bool = False) -> bool:
        """Close a session's child now, or say that the request in flight still holds it."""
        try:
            self.forget_session(session_id)
        except KeyError:
            # The framework dropped it already (an idle session past its cap): nothing is left to close, and nothing
            # that is keyed by it is worth keeping either.
            self._drop(session_id, keep_notice=keep_notice)
            return True
        except RuntimeError:
            return False
        self._drop(session_id, keep_notice=keep_notice)
        return True

    def _drop(self, session_id: str, *, keep_notice: bool = False) -> None:
        """Forget what this window remembered about a session the framework no longer holds.

        ``keep_notice`` leaves the record that the no-sandbox notice was said: a change of folder moves what the
        session runs, not the fact that this machine cannot bound it, and saying it again is noise.
        """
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

    async def on_tool_call(self, context: AgentRunContext, call: ToolCall, call_next: ToolCallNext) -> ToolResult:
        """Run a call through the harness when it is engaged, and straight through when not."""
        if not self.engaged(context):
            return await call_next()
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
        # Detach first: the framework refuses to forget a session an active request still holds, and the release is
        # what makes it idle. Only then can the child built for the old boundary be closed.
        super()._release(context)
        if context.session_id in self._pending:
            moved = context.session_id in self._moved
            if self._forget(context.session_id, keep_notice=moved):
                self._pending.discard(context.session_id)
                self._moved.discard(context.session_id)
                if self._boundary is not None:
                    self._built[context.session_id] = self._boundary()
