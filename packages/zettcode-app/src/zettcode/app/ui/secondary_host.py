"""Session-scoped :class:`CommandHost` adapter for secondary workbench sessions.

TUI slash commands — both built-in (``/rewind``, ``/context``, ``/resume``, ``/usage``, ``/effort``,
``/model``, ``/btw``, ``/fork``, ``/continue``, ``/title``, ``/bash``, ``/code-review``, …) and any
future third-party :class:`~zettcode.plugin_api.TuiPlugin` or plain command plugin — run in-process
in the TUI and build their own :class:`~zettcode.tui.Widget` instances directly. Widgets are never
serialized over RPC; instead, this adapter implements the public :class:`CommandHost` and SDK
``Client``/``Session`` surfaces over the workspace's :class:`StdioServerClient` JSON-RPC worker.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from zettcode.error_text import describe_error
from zettcode.plugin_api.commands import (
    Command,
    CommandAgent,
    CommandHost,
    CommandTranscript,
    CommandUi,
)
from zettcode.sdk.errors import NothingToDoError, SessionLockedError, SessionNotFoundError
from zettcode.sdk.session import NodeCursor, NodePage, TreeNode
from zettcode.sdk.types import (
    ContextReport,
    ContextShare,
    DayTotals,
    GlobalUsage,
    Message,
    ModelInfo,
    ModelTotals,
    SessionInfo,
    SessionStatsInfo,
    SessionTotals,
    ToolCallInfo,
    Totals,
    Usage,
    WorkspaceTotals,
    WorkspaceUsage,
)
from zettcode.session_mode import MODE_GENERAL
from zettcode.wording import UNTITLED_SESSION

from ..agent.worker_pool import StdioServerClient, StdioServerError

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.client import Client

    from ..agent.workbench import TuiSessionState
    from .workbench_mixin import WorkbenchMixin

logger = logging.getLogger("zettcode.terminal.secondary_host")


def _parse_datetime(raw: object) -> datetime:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _parse_optional_datetime(raw: object) -> datetime | None:
    if raw is None or raw == "":
        return None
    return _parse_datetime(raw)


def _parse_date(raw: object) -> date:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            pass
    return datetime.now(timezone.utc).date()


def _parse_totals(raw: object) -> Totals:
    if not isinstance(raw, Mapping):
        return Totals()
    return Totals(
        requests=int(raw.get("requests", 0) or 0),
        input_tokens=int(raw.get("input_tokens", 0) or 0),
        output_tokens=int(raw.get("output_tokens", 0) or 0),
        cache_read_tokens=int(raw.get("cache_read_tokens", 0) or 0),
        reasoning_tokens=int(raw.get("reasoning_tokens", 0) or 0),
        cache_reported=bool(raw.get("cache_reported", True)),
        cache_write_tokens=int(raw.get("cache_write_tokens", 0) or 0),
        duration_ns=int(raw.get("duration_ns", 0) or 0),
        reasoning_duration_ns=int(raw.get("reasoning_duration_ns", 0) or 0),
        timed_output_tokens=int(raw.get("timed_output_tokens", 0) or 0),
        timed_duration_ns=int(raw.get("timed_duration_ns", 0) or 0),
        ttft_ns_sum=int(raw.get("ttft_ns_sum", 0) or 0),
        ttft_count=int(raw.get("ttft_count", 0) or 0),
    )


def _parse_day_totals(raw: object) -> DayTotals | None:
    if not isinstance(raw, Mapping):
        return None
    day_raw = raw.get("day")
    if not isinstance(day_raw, str) or not day_raw:
        return None
    models = tuple(
        ModelTotals(model=str(item.get("model", "")), tokens=_parse_totals(item.get("tokens")))
        for item in (raw.get("models") or ())
        if isinstance(item, Mapping)
    )
    workspaces = tuple(
        (str(item.get("workspace", "")), _parse_totals(item.get("tokens")))
        for item in (raw.get("workspaces") or ())
        if isinstance(item, Mapping)
    )
    hours = tuple(
        (int(item.get("hour", 0) or 0), int(item.get("tokens", 0) or 0))
        for item in (raw.get("hours") or ())
        if isinstance(item, Mapping)
    )
    return DayTotals(
        day=_parse_date(day_raw),
        tokens=_parse_totals(raw.get("tokens")),
        models=models,
        workspaces=workspaces,
        hours=hours,
    )


def _parse_days(raw: object) -> tuple[DayTotals, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(day for item in raw if (day := _parse_day_totals(item)) is not None)


def _parse_models(raw: object) -> tuple[ModelTotals, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(
        ModelTotals(model=str(item.get("model", "")), tokens=_parse_totals(item.get("tokens")))
        for item in raw
        if isinstance(item, Mapping)
    )


def _parse_sessions(raw: object) -> tuple[SessionTotals, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    sessions: list[SessionTotals] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        workspace = item.get("workspace")
        sessions.append(
            SessionTotals(
                id=str(item.get("id", "")),
                title=str(item["title"]) if item.get("title") else None,
                started=_parse_datetime(item.get("started")),
                updated=_parse_datetime(item.get("updated")),
                tokens=_parse_totals(item.get("tokens")),
                models=tuple(str(m) for m in (item.get("models") or ())),
                entries=int(item.get("entries", 0) or 0),
                workspace=str(workspace) if workspace else None,
                days=_parse_days(item.get("days")),
            )
        )
    return tuple(sessions)


def _workspace_usage_from(body: Mapping[str, Any]) -> WorkspaceUsage:
    return WorkspaceUsage(
        sessions=_parse_sessions(body.get("sessions")),
        models=_parse_models(body.get("models")),
        days=_parse_days(body.get("days")),
        total=_parse_totals(body.get("total")),
    )


def _global_usage_from(body: Mapping[str, Any]) -> GlobalUsage:
    workspaces = tuple(
        WorkspaceTotals(
            workspace=str(item.get("workspace", "")),
            sessions=int(item.get("sessions", 0) or 0),
            started=_parse_optional_datetime(item.get("started")),
            updated=_parse_optional_datetime(item.get("updated")),
            tokens=_parse_totals(item.get("tokens")),
            models=tuple(str(m) for m in (item.get("models") or ())),
            model_totals=_parse_models(item.get("model_totals")),
            days=_parse_days(item.get("days")),
        )
        for item in (body.get("workspaces") or ())
        if isinstance(item, Mapping)
    )
    return GlobalUsage(
        workspaces=workspaces,
        sessions=_parse_sessions(body.get("sessions")),
        models=_parse_models(body.get("models")),
        days=_parse_days(body.get("days")),
        total=_parse_totals(body.get("total")),
    )


def _parse_message(raw: object) -> Message | None:
    if not isinstance(raw, Mapping):
        return None
    raw_tools = raw.get("tool_calls") or ()
    tools: list[ToolCallInfo] = []
    for item in raw_tools:
        if isinstance(item, Mapping):
            args = item.get("arguments")
            tools.append(
                ToolCallInfo(
                    id=str(item.get("call_id") or item.get("id") or ""),
                    name=str(item.get("name", "")),
                    arguments=dict(args) if isinstance(args, Mapping) else {},
                )
            )
    return Message(
        role=str(raw.get("role", "assistant")),
        text=str(raw.get("text", "")),
        tool_calls=tuple(tools),
        tool_call_id=str(raw["tool_call_id"]) if raw.get("tool_call_id") is not None else None,
        tool_name=str(raw["tool_name"]) if raw.get("tool_name") is not None else None,
        ok=bool(raw.get("ok", True)),
        images=int(raw.get("images", 0) or 0),
        seconds=float(raw.get("seconds", 0.0) or 0.0),
    )


def _parse_tree_node(raw: Mapping[str, Any]) -> TreeNode:
    return TreeNode(
        id=str(raw.get("id", "")),
        parent_id=str(raw["parent_id"]) if raw.get("parent_id") is not None else None,
        message=_parse_message(raw.get("message")),
        active=bool(raw["active"]) if raw.get("active") is not None else None,
        in_context=bool(raw.get("in_context", True)),
        created_at=_parse_optional_datetime(raw.get("created_at")),
    )


class _RemoteSession:
    """RPC-backed ``Session`` facade for a secondary native workbench session."""

    def __init__(self, shell: WorkbenchMixin, session: TuiSessionState) -> None:
        self._shell = shell
        self._session = session

    @property
    def id(self) -> str:
        return self._session.session_id or ""

    @property
    def title(self) -> str | None:
        raw = self._session.title
        if not raw or raw in ("New session", UNTITLED_SESSION):
            return None
        return raw

    @property
    def locked(self) -> bool:
        return self._session.locked

    @property
    def mode(self) -> str:
        return self._session.mode

    @property
    def bot_id(self) -> str | None:
        return self._session.bot_id

    @property
    def path(self) -> Path | None:
        sid = self._session.session_id
        if not sid:
            return None
        try:
            from zettcode.paths import DEFAULT_STORE

            from ..agent.workbench import native_session_path

            store = getattr(getattr(self._shell.agent.runtime, "config", None), "store", DEFAULT_STORE)
            return native_session_path(store, self._session.workspace, sid)
        except Exception:  # noqa: BLE001
            return None

    async def _worker(self) -> StdioServerClient:
        return await self._shell._ensure_worker_pool().acquire(self._session.workspace)

    def _sid_query(self, extra: Mapping[str, object] | None = None) -> str:
        params: dict[str, object] = {}
        if extra:
            params.update(extra)
        if self._session.session_id:
            params["session_id"] = self._session.session_id
        return f"?{urlencode(params)}" if params else ""

    async def context(self) -> ContextReport | None:
        if not self._session.session_id:
            return None
        worker = await self._worker()
        reply = await worker.request("GET", f"/sessions/current/context{self._sid_query()}")
        body = reply.body
        if not isinstance(body, Mapping):
            return None
        raw_shares = body.get("shares") or ()
        shares = tuple(
            ContextShare(
                name=str(item.get("name", "?")),
                tokens=int(item.get("tokens", 0) or 0),
                items=int(item.get("items", 0) or 0),
            )
            for item in raw_shares
            if isinstance(item, Mapping)
        )
        return ContextReport(
            window=int(body.get("window", 0) or 0),
            used=int(body.get("used", 0) or 0),
            measured_by=str(body.get("measured_by", "tokenizer")),
            shares=shares,
            partial=bool(body.get("partial", False)),
            from_provider=bool(body.get("from_provider", False)),
        )

    async def nodes_page(self, *, cursor: NodeCursor | None = None, limit: int = 50) -> NodePage:
        if not self._session.session_id:
            return NodePage(nodes=(), cursor=None)
        worker = await self._worker()
        params: dict[str, object] = {"limit": limit}
        if cursor is not None:
            params["cursor_session_id"] = cursor.session_id
            params["cursor_offset"] = cursor.offset
        reply = await worker.request("GET", f"/sessions/current/nodes{self._sid_query(params)}")
        body = reply.body if isinstance(reply.body, Mapping) else {}
        raw_nodes = body.get("nodes") or ()
        nodes = tuple(_parse_tree_node(item) for item in raw_nodes if isinstance(item, Mapping))
        raw_cursor = body.get("cursor")
        next_cursor = (
            NodeCursor(str(raw_cursor["session_id"]), int(raw_cursor["offset"]))
            if isinstance(raw_cursor, Mapping) and raw_cursor.get("session_id") is not None
            else None
        )
        return NodePage(nodes=nodes, cursor=next_cursor)

    async def node(self, message_id: str) -> TreeNode | None:
        if not self._session.session_id:
            return None
        worker = await self._worker()
        try:
            reply = await worker.request(
                "GET", f"/sessions/current/nodes/{quote(message_id, safe='')}{self._sid_query()}"
            )
        except StdioServerError as error:
            if error.status == 404:
                return None
            raise
        if not isinstance(reply.body, Mapping):
            return None
        return _parse_tree_node(reply.body)

    async def rewind(self, message_id: str | None) -> bool:
        if not self._session.session_id:
            return False
        worker = await self._worker()
        payload: dict[str, Any] = {"message_id": message_id, "session_id": self._session.session_id}
        reply = await worker.request("POST", "/sessions/current/rewind", payload)
        return bool(isinstance(reply.body, Mapping) and reply.body.get("changed"))

    async def history(self, *, full: bool = False) -> list[Message]:
        if not self._session.session_id:
            return []
        worker = await self._worker()
        extra = {"full": "true"} if full else None
        reply = await worker.request("GET", f"/sessions/current/history{self._sid_query(extra)}")
        body = reply.body if isinstance(reply.body, Mapping) else {}
        raw_messages = body.get("messages") or ()
        return [msg for item in raw_messages if (msg := _parse_message(item)) is not None]

    async def ask(
        self,
        question: str,
        *,
        timeout: float | None = None,
        cache: str | None = None,
        origin: str | None = None,
    ) -> str:
        if not self._session.session_id:
            raise NothingToDoError("Send a message first before asking a side question.")
        worker = await self._worker()
        payload: dict[str, Any] = {"question": question, "session_id": self._session.session_id}
        if timeout is not None:
            payload["timeout"] = timeout
        if cache is not None:
            payload["cache"] = cache
        if origin is not None:
            payload["origin"] = origin
        reply = await worker.request("POST", "/sessions/current/ask", payload)
        body = reply.body if isinstance(reply.body, Mapping) else {}
        return str(body.get("answer", ""))

    async def rename(self, title: str) -> str:
        if not self._session.session_id:
            self._session.title = title
            return title
        worker = await self._worker()
        reply = await worker.request(
            "POST", "/sessions/current/rename", {"title": title, "session_id": self._session.session_id}
        )
        body = reply.body if isinstance(reply.body, Mapping) else {}
        return str(body.get("title") or title)

    async def compact(self) -> Mapping[str, Any]:
        if not self._session.session_id:
            return {"applied": False}
        worker = await self._worker()
        reply = await worker.request("POST", f"/sessions/current/compact{self._sid_query()}")
        return reply.body if isinstance(reply.body, Mapping) else {"applied": False}

    async def export(self, path: Path) -> Path:
        if not self._session.session_id:
            raise NothingToDoError("Nothing to export yet — send a message first.")
        worker = await self._worker()
        reply = await worker.request("GET", f"/sessions/current/export{self._sid_query()}")
        html = reply.body if isinstance(reply.body, str) else ""
        if not html:
            raise RuntimeError("Export returned empty output.")
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_text, html, "utf-8")
        return path


class _RemoteSessions:
    """RPC-backed ``Client.sessions`` facade for a secondary session's workspace."""

    def __init__(self, shell: WorkbenchMixin, workspace: Path) -> None:
        self._shell = shell
        self._workspace = workspace

    async def list(self, *, limit: int = 20, repair: bool = True) -> list[SessionInfo]:
        del repair
        from ..agent.workbench import (
            TuiSessionState,
            discover_workspace_sessions,
            native_session_bytes,
            native_session_has_messages,
            native_session_key,
        )

        workbench = self._shell._ensure_workbench()
        store = self._shell._workbench_store()
        if self._shell._background_started or self._shell._worker_pool is not None:
            try:
                worker = await self._shell._ensure_worker_pool().acquire(self._workspace)
                reply = await worker.request("GET", f"/sessions?limit={limit}")
                raw = reply.body.get("sessions", []) if isinstance(reply.body, Mapping) else []
                results: list[SessionInfo] = []
                for item in raw:
                    if not isinstance(item, Mapping) or not item.get("id"):
                        continue
                    sid = str(item["id"])
                    updated = _parse_datetime(item.get("updated_at"))
                    created = _parse_datetime(item.get("created_at") or item.get("updated_at"))
                    title = str(item["title"]) if item.get("title") else None
                    mode = str(item["mode"]) if isinstance(item.get("mode"), str) and item["mode"] else MODE_GENERAL
                    bot_id = str(item["bot_id"]) if isinstance(item.get("bot_id"), str) and item["bot_id"] else None
                    key = native_session_key(sid)
                    if key not in workbench.sessions:
                        workbench.add_session(
                            TuiSessionState(
                                key=key,
                                workspace=self._workspace,
                                runtime_kind="native",
                                session_id=sid,
                                mode=mode,
                                bot_id=bot_id,
                                title=title or UNTITLED_SESSION,
                                status="unloaded",
                                last_activity_at=updated.timestamp(),
                                has_messages=native_session_has_messages(self._workspace, sid, store=store),
                                conversation_bytes=native_session_bytes(self._workspace, sid, store=store),
                            )
                        )
                    results.append(
                        SessionInfo(
                            id=sid,
                            title=title,
                            created_at=created,
                            updated_at=updated,
                            mode=mode,
                            bot_id=bot_id,
                        )
                    )
                return results
            except Exception:  # noqa: BLE001 - fall back to direct disk discovery
                pass

        discovered, _ = await asyncio.to_thread(discover_workspace_sessions, self._workspace, limit=limit, store=store)
        out: list[SessionInfo] = []
        for item in discovered:
            if item.runtime_kind != "native" or not item.session_id:
                continue
            if item.key not in workbench.sessions:
                workbench.add_session(
                    TuiSessionState(
                        key=item.key,
                        workspace=item.workspace,
                        runtime_kind="native",
                        session_id=item.session_id,
                        model=item.model,
                        effort=item.effort,
                        mode=item.mode,
                        bot_id=item.bot_id,
                        title=item.title,
                        status="unloaded",
                        last_activity_at=item.updated_at,
                        has_messages=item.has_messages,
                        conversation_bytes=item.conversation_bytes,
                    )
                )
            ts = datetime.fromtimestamp(item.updated_at, tz=timezone.utc)
            out.append(
                SessionInfo(
                    id=item.session_id,
                    title=None if item.title in ("New session", UNTITLED_SESSION) else item.title,
                    created_at=ts,
                    updated_at=ts,
                    model=item.model,
                    mode=item.mode,
                    bot_id=item.bot_id,
                )
            )
        return out

    async def read_history(self, source: Any, *, before: int | None = None) -> Any:
        """Read local history scoped to this workspace when ``source.workspace`` is omitted."""
        scoped = source
        if (
            getattr(source, "workspace", None) is None
            and dataclasses.is_dataclass(source)
            and not isinstance(source, type)
        ):
            scoped = dataclasses.replace(source, workspace=self._workspace)
        return await self._shell.client.sessions.read_history(scoped, before=before)

    async def saved_usage(self, targets: Any) -> Any:
        """Read saved session usage by explicit ``(workspace, session_id)`` targets."""
        return await self._shell.client.sessions.saved_usage(targets)

    async def saved_branch_cache(self, history: Any, daemons: Any) -> tuple[dict[str, Any], dict[tuple[str, str], Any]]:
        """Read selected-branch cache counters scoped to this session's workspace."""
        primary_ws = self._shell.client.workspace.expanduser().resolve()
        if self._workspace == primary_ws:
            return await self._shell.client.sessions.saved_branch_cache(history, daemons)
        history_ids = tuple(history)
        ws_str = str(self._workspace)
        combined_daemons = (*tuple(daemons), *((ws_str, sid) for sid in history_ids))
        _, saved = await self._shell.client.sessions.saved_branch_cache((), combined_daemons)
        hist_map = {sid: cache for sid in history_ids if (cache := saved.get((ws_str, sid))) is not None}
        return hist_map, saved

    def open_elsewhere(self, session_id: str, *, workspace: str | Path | None = None) -> bool:
        """Return whether another process holds the file lock for ``session_id``."""
        target = workspace or self._workspace
        try:
            return self._shell.client.sessions.open_elsewhere(session_id, workspace=target)
        except AttributeError:
            from ..agent.workbench import is_native_session_locked

            return is_native_session_locked(Path(target), session_id, store=self._shell._workbench_store())


class _RemoteClient:
    """RPC-backed ``Client`` facade scoped to a secondary session and its workspace."""

    def __init__(self, shell: WorkbenchMixin, session: TuiSessionState) -> None:
        self._shell = shell
        self._session_state = session
        self.workspace = session.workspace
        self.session = _RemoteSession(shell, session)
        self.sessions = _RemoteSessions(shell, session.workspace)

    @property
    def models(self) -> tuple[ModelInfo, ...]:
        selected = self._session_state.model
        base = self._shell.client.models
        percents = self._session_state.compact_percents
        if not selected:
            active = self._shell.client.active_model
            compact = percents.get(active.name) if active is not None else None
            if compact is None:
                return base
            return tuple(dataclasses.replace(item, compact_percent=compact) if item.active else item for item in base)
        compact = percents.get(selected)
        return tuple(
            dataclasses.replace(
                item,
                active=(item.name == selected),
                compact_percent=compact if compact is not None and item.name == selected else item.compact_percent,
            )
            for item in base
        )

    @property
    def active_model(self) -> ModelInfo | None:
        if self._session_state.runtime_kind == "external":
            return None
        selected = self._session_state.model
        if selected:
            for item in self.models:
                if item.name == selected:
                    return item
        fallback = self._shell.client.active_model
        if fallback is not None:
            compact = self._session_state.compact_percents.get(fallback.name)
            if compact is not None:
                return dataclasses.replace(fallback, compact_percent=compact)
        return fallback

    @property
    def model(self) -> ModelInfo:
        found = self.active_model
        if found is not None:
            return found
        return self._shell.client.model

    @property
    def effort(self) -> str:
        if self._session_state.runtime_kind == "external":
            return ""
        return self._session_state.effort or self._shell.client.effort

    @property
    def efforts(self) -> tuple[str, ...]:
        if self._session_state.runtime_kind == "external":
            return ()
        active = self.active_model
        if active is not None:
            return active.efforts
        return self._shell.client.efforts

    @property
    def permission(self) -> str:
        return (
            self._session_state.permission or self._session_state.effective_permission or self._shell.client.permission
        )

    @property
    def permissions(self) -> tuple[str, ...]:
        return self._shell.client.permissions

    @property
    def config(self) -> Any:
        return _config_for_workspace(self._shell.client.config, self.workspace)

    @property
    def config_file(self) -> Path | None:
        return self._shell.client.config_file

    @property
    def harness(self) -> bool:
        return self._shell.client.harness

    @property
    def plugins(self) -> Any:
        return self._shell.client.plugins

    @property
    def self_compaction(self) -> bool:
        return self._shell.client.self_compaction

    @property
    def self_compaction_choice(self) -> bool | None:
        return self._shell.client.self_compaction_choice

    @property
    def usage(self) -> Usage:
        return self._session_state.usage

    @property
    def handle(self) -> str:
        """Return this secondary session's broker handle if registered, else an empty string."""
        sid = self._session_state.session_id
        if sid:
            for peer in self.peers():
                if getattr(peer, "session_id", "") == sid:
                    return str(getattr(peer, "handle", "") or "")
        return ""

    def peers(self) -> tuple[Any, ...]:
        """Return the read-only broker roster snapshot."""
        return self._shell.client.peers()

    async def traffic_graph(self, window: int = 0, *, brief: bool = False) -> dict[str, Any]:
        """Return the read-only broker traffic graph."""
        return await self._shell.client.traffic_graph(window=window, brief=brief)

    async def session_stats(self, ids: list[str] | tuple[str, ...] | None = None) -> list[SessionStatsInfo]:
        if not (self._shell._background_started or self._shell._worker_pool is not None):
            return []
        worker = await self._shell._ensure_worker_pool().acquire(self.workspace)
        query = f"?ids={','.join(ids)}" if ids else ""
        reply = await worker.request("GET", f"/sessions/stats{query}")
        raw_list = reply.body.get("stats", []) if isinstance(reply.body, Mapping) else []
        out: list[SessionStatsInfo] = []
        for entry in raw_list:
            if not isinstance(entry, Mapping) or not entry.get("id"):
                continue
            out.append(
                SessionStatsInfo(
                    id=str(entry["id"]),
                    entries=int(entry.get("entries", 0) or 0),
                    requests=int(entry.get("requests") or entry.get("replies") or 0),
                    input_tokens=int(entry.get("input_tokens", 0) or 0),
                    output_tokens=int(entry.get("output_tokens", 0) or 0),
                    cache_read_tokens=int(entry.get("cache_read_tokens", 0) or 0),
                    reasoning_tokens=int(entry.get("reasoning_tokens", 0) or 0),
                    cache_reported=bool(entry.get("cache_reported", True)),
                    timed_output_tokens=int(entry.get("timed_output_tokens", 0) or 0),
                    timed_duration_ns=int(entry.get("timed_duration_ns", 0) or 0),
                )
            )
        return out

    async def usage_ledger(self) -> WorkspaceUsage:
        worker = await self._shell._ensure_worker_pool().acquire(self.workspace)
        reply = await worker.request("GET", "/usage/ledger")
        return _workspace_usage_from(reply.body if isinstance(reply.body, Mapping) else {})

    async def global_usage(self) -> GlobalUsage:
        worker = await self._shell._ensure_worker_pool().acquire(self.workspace)
        reply = await worker.request("GET", "/usage/global")
        return _global_usage_from(reply.body if isinstance(reply.body, Mapping) else {})

    def use_compact_percent(self, percent: float) -> tuple[ModelInfo, str | None]:
        """Update compaction threshold on the secondary workspace worker."""
        model = self.model
        model_key = self._session_state.model or model.name
        previous = self._session_state.compact_percents.get(model_key)
        self._session_state.compact_seq += 1
        seq = self._session_state.compact_seq
        self._session_state.compact_percents[model_key] = percent
        self._session_state.compact_requests[model_key] = seq
        updated = dataclasses.replace(model, compact_percent=percent)
        if self._session_state.session_id and (self._shell._background_started or self._shell._worker_pool is not None):
            asyncio.ensure_future(
                self._shell._workbench_apply_compact_percent(
                    self._session_state,
                    percent,
                    model_key=model_key,
                    model_id=model.model,
                    seq=seq,
                    previous=previous,
                )
            )
        return updated, None

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(
            f"{type(self).__name__!r} does not expose {name!r} for secondary sessions; "
            "use explicit session/workspace RPC methods instead of mutating the primary client"
        )


def _config_for_workspace(base: Any, workspace: Path) -> Any:
    """Return a real dataclass copy of ``base`` with ``workspace`` overridden, when possible."""
    if dataclasses.is_dataclass(base) and not isinstance(base, type):
        return dataclasses.replace(base, workspace=workspace)
    return _WorkspaceConfigProxy(base, workspace)


class _WorkspaceConfigProxy:
    """Fallback proxy over non-dataclass config fakes overriding ``workspace``."""

    def __init__(self, base: Any, workspace: Path) -> None:
        self._base = base
        self.workspace = workspace

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


class _WorkspaceRuntimeProxy:
    """Proxy over ``ZettCodeEngine`` exposing the secondary session's workspace as a real config dataclass."""

    def __init__(self, base: Any, workspace: Path) -> None:
        self._base = base
        self._workspace = workspace

    @property
    def config(self) -> Any:
        return _config_for_workspace(self._base.config, self._workspace)

    @config.setter
    def config(self, updated: Any) -> None:
        base_cfg = getattr(self._base, "config", None)
        if (
            dataclasses.is_dataclass(updated)
            and not isinstance(updated, type)
            and dataclasses.is_dataclass(base_cfg)
            and not isinstance(base_cfg, type)
        ):
            self._base.config = dataclasses.replace(updated, workspace=getattr(base_cfg, "workspace", self._workspace))
        else:
            self._base.config = updated

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


class _SecondaryCommandAgent(CommandAgent):
    """``CommandAgent`` implementation bound to a secondary workbench session."""

    def __init__(self, shell: WorkbenchMixin, session: TuiSessionState) -> None:
        self._shell = shell
        self._session = session
        self.runtime = _WorkspaceRuntimeProxy(  # type: ignore[assignment]
            shell.agent.runtime, session.workspace
        )

    @property
    def session_id(self) -> str:
        return self._session.session_id or ""

    @property
    def workspace(self) -> Path:
        return self._session.workspace

    def require_session(self) -> None:
        if self._session.locked:
            raise SessionLockedError(
                f"Session {self._session.session_id or self._session.key} is open in another process"
            )


class SecondaryCommandHost(CommandHost, CommandUi):
    """Full :class:`CommandHost` + :class:`CommandUi` implementation for a secondary workbench session.

    Any built-in or third-party TUI plugin command invoked while a secondary session is active receives
    this host, runs its own Python logic in the TUI process, fetches/mutates session state over the
    workspace's stdio JSON-RPC worker, and returns any :class:`~zettcode.tui.Widget` it wants.
    """

    def __init__(self, shell: WorkbenchMixin, session: TuiSessionState) -> None:
        self._shell = shell
        self._session = session
        self._remote_client = _RemoteClient(shell, session)
        self._remote_agent = _SecondaryCommandAgent(shell, session)

    @property
    def is_remote(self) -> bool:
        return True

    @property
    def native_session_visible(self) -> bool:
        return self._session.runtime_kind == "native"

    @property
    def client(self) -> Client:
        return self._remote_client  # type: ignore[return-value]

    @property
    def commands(self) -> tuple[Command, ...]:
        return self._shell.commands

    @property
    def agent(self) -> CommandAgent:
        return self._remote_agent

    @property
    def transcript(self) -> CommandTranscript:
        return self._session.transcript

    # -- CommandUi --------------------------------------------------------------------------------
    def markdown(self, text: str) -> None:
        self._session.transcript.markdown(text)
        self._shell.app.invalidate()

    def notice(self, text: str) -> None:
        self._session.transcript.notice(text)
        self._shell.app.invalidate()

    def error(self, text: str) -> None:
        self._session.transcript.error(text)
        self._shell.app.invalidate()

    def notify(self, text: str, *, level: str = "info") -> None:
        self._shell.notify(text, level=level)

    def _is_active(self) -> bool:
        workbench = self._shell._workbench
        return workbench is not None and workbench.active_session_key == self._session.key

    # -- Shell UI delegation ----------------------------------------------------------------------
    @property
    def app(self) -> Any:
        return self._shell.app

    @property
    def messenger(self) -> Any:
        return self._shell.messenger

    def ensure_bot_hosted(self, bot_id: str) -> None:
        self._shell.ensure_bot_hosted(bot_id)

    def is_bot_session_online(self, bot_id: str, session_id: str | None = None) -> bool:
        return self._shell.is_bot_session_online(bot_id, session_id)

    def flash(self, message: str, *, level: str = "info") -> None:
        self._shell.flash(message, level=level)

    def sync_bot_entries(self, bots: Sequence[tuple[str, str, Path, str, str | None, int, int, bool]]) -> None:
        self._shell.sync_bot_entries(bots)

    def set_on_edit_bot(self, callback: Callable[[str], None] | None) -> None:
        self._shell.set_on_edit_bot(callback)

    def set_on_delete_bot(self, callback: Callable[[str], None] | None) -> None:
        self._shell.set_on_delete_bot(callback)

    def set_on_bot_session_bound(self, callback: Callable[[str, str], None] | None) -> None:
        self._shell.set_on_bot_session_bound(callback)

    def set_on_session_deleted(self, callback: Callable[[str, Path], None] | None) -> None:
        self._shell.set_on_session_deleted(callback)

    def is_bot_session_busy(self, bot_id: str) -> bool:
        return self._shell.is_bot_session_busy(bot_id)

    async def leave_deleted_bot_session(
        self,
        bot_id: str,
        *,
        session_id: str | None = None,
        workspace: Path | None = None,
    ) -> str | None:
        return await self._shell.leave_deleted_bot_session(bot_id, session_id=session_id, workspace=workspace)

    async def open_bot_session(
        self,
        bot_id: str,
        *,
        workspace: Path | None = None,
        name: str | None = None,
        session_id: str | None = None,
    ) -> str:
        return await self._shell.open_bot_session(bot_id, workspace=workspace, name=name, session_id=session_id)

    def close_page(self) -> None:
        self._shell.close_page()

    def push_modal(self, widget: Any) -> None:
        self._shell.push_modal(widget)

    def create_history_viewer(
        self,
        harness: str,
        label: str,
        repaint: Callable[[], None],
        read_history: Callable[[int | None], Awaitable[Any]],
    ) -> Any:
        return self._shell.create_history_viewer(harness, label, repaint, read_history)

    def request_layout(self) -> None:
        self._shell.app.request_layout()

    async def wait_for_frame(self) -> None:
        await self._shell.wait_for_frame()

    def offer(self, command: str) -> None:
        if self._is_active():
            self._shell.offer(command)

    def quit(self) -> None:
        self._shell.quit()

    @property
    def draft(self) -> str:
        return self._shell.composer.text if self._is_active() else self._session.draft

    def set_draft(self, text: str) -> None:
        if self._is_active():
            self._shell.composer.set_text(text)
            self._shell.app.request_layout()
        else:
            self._session.draft = text

    # -- Session operations routed to the secondary session ---------------------------------------
    def select_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        del allow_foreground
        self.close_page()

        async def _select() -> None:
            try:
                await self.resume_session(session_id, allow_foreground=True)
            except Exception as error:  # noqa: BLE001 - surface selection failures cleanly
                self._shell.flash(f"Could not open session: {describe_error(error)}", level="error")

        asyncio.ensure_future(_select())

    async def resume_session(self, session_id: str, *, allow_foreground: bool = False) -> None:
        del allow_foreground
        from ..agent.workbench import (
            TuiSessionState,
            external_session_key,
            native_session_has_messages,
            native_session_key,
        )

        workbench = self._shell._ensure_workbench()
        store = self._shell._workbench_store()
        # Reload the currently active secondary session in place (e.g. right after /rewind).
        if self._session.session_id == session_id:
            if self._session.runtime_kind == "external":
                await self._shell._load_unloaded_session(self._session)
            else:
                await self._shell._reload_secondary_native_session(self._session)
            return

        # Match existing workbench entry by exact id, prefix, or title within this workspace.
        needle = session_id.strip().casefold()
        target_key: str | None = None
        for key, item in workbench.sessions.items():
            if item.session_id == session_id:
                target_key = key
                break
        if target_key is None:
            for key, item in workbench.sessions.items():
                if (
                    item.workspace == self._session.workspace
                    and item.session_id
                    and (item.session_id.casefold().startswith(needle) or needle in item.title.casefold())
                ):
                    target_key = key
                    break
        if target_key is None:
            # Check disk discovery for this workspace so `/resume <id>` always finds stored sessions.
            from zettcode.sdk.external_session import list_foreground_sessions

            from ..agent.workbench import (
                discover_workspace_sessions,
                external_session_bytes,
                external_session_has_messages,
                native_session_bytes,
            )

            discovered, _ = await asyncio.to_thread(
                discover_workspace_sessions, self._session.workspace, limit=50, store=store
            )
            for disc in discovered:
                if disc.session_id and (
                    disc.session_id == session_id
                    or disc.session_id.casefold().startswith(needle)
                    or needle in disc.title.casefold()
                ):
                    target_key = disc.key
                    if target_key not in workbench.sessions:
                        workbench.add_session(
                            TuiSessionState(
                                key=disc.key,
                                workspace=disc.workspace,
                                runtime_kind=disc.runtime_kind,
                                session_id=disc.session_id,
                                harness_id=disc.harness_id,
                                model=disc.model,
                                effort=disc.effort,
                                mode=disc.mode,
                                bot_id=disc.bot_id,
                                title=disc.title,
                                status="unloaded",
                                last_activity_at=disc.updated_at,
                                has_messages=disc.has_messages,
                                conversation_bytes=disc.conversation_bytes,
                            )
                        )
                    break
            if target_key is None:
                externals = await asyncio.to_thread(list_foreground_sessions, self._session.workspace, limit=30)
                for ext in externals:
                    if ext.id == session_id or ext.id.casefold().startswith(needle):
                        target_key = external_session_key(ext.harness, ext.id)
                        if target_key not in workbench.sessions:
                            workbench.add_session(
                                TuiSessionState(
                                    key=target_key,
                                    workspace=self._session.workspace,
                                    runtime_kind="external",
                                    session_id=ext.id,
                                    harness_id=ext.harness,
                                    model=ext.model,
                                    title=ext.title or UNTITLED_SESSION,
                                    status="unloaded",
                                    last_activity_at=ext.updated_at.timestamp(),
                                    has_messages=external_session_has_messages(self._session.workspace, ext.id),
                                    conversation_bytes=external_session_bytes(self._session.workspace, ext.id),
                                )
                            )
                        break
            if target_key is None:
                from zettcode.sdk.external_session import ForegroundSession

                try:
                    adopted = await asyncio.to_thread(
                        ForegroundSession.adopt_daemon, self._session.workspace, session_id
                    )
                except SessionNotFoundError:
                    adopted = None
                if adopted is not None:
                    target_key = external_session_key(adopted.harness, adopted.id)
                    if target_key not in workbench.sessions:
                        workbench.add_session(
                            TuiSessionState(
                                key=target_key,
                                workspace=self._session.workspace,
                                runtime_kind="external",
                                session_id=adopted.id,
                                harness_id=adopted.harness,
                                model=adopted.model,
                                workspace_write=adopted.workspace_write,
                                collaboration_mode=adopted.collaboration_mode,
                                title=adopted.saved_title() or UNTITLED_SESSION,
                                status="unloaded",
                                has_messages=external_session_has_messages(self._session.workspace, adopted.id),
                                conversation_bytes=external_session_bytes(self._session.workspace, adopted.id),
                            )
                        )
        if target_key is None:
            if len(session_id) >= 8:
                target_key = native_session_key(session_id)
                workbench.add_session(
                    TuiSessionState(
                        key=target_key,
                        workspace=self._session.workspace,
                        runtime_kind="native",
                        session_id=session_id,
                        status="unloaded",
                        has_messages=native_session_has_messages(self._session.workspace, session_id, store=store),
                        conversation_bytes=native_session_bytes(self._session.workspace, session_id, store=store),
                    )
                )
            else:
                raise SessionNotFoundError(f"No session matching {session_id!r} in {self._session.workspace.name}")
        self._shell._request_activate(target_key)

    async def fork_session(self) -> str:
        if not self._session.session_id:
            raise NothingToDoError("Nothing to fork yet — send a message first.")
        new_id = await self._shell._workbench_fork_remote(self._session)
        if not new_id:
            raise RuntimeError("Fork failed: server did not return a session id.")
        return new_id

    def run_operation(self, label: str, operation: Callable[[], Awaitable[None] | None]) -> None:
        if self._session.is_working or self._session.is_attention:
            self._shell.flash(f"Stop or finish the current turn before {label}.", level="error")
            return
        if self._session.command_task is not None and not self._session.command_task.done():
            self._shell.flash(f"Wait for the running command to finish before {label}.", level="info")
            return
        self.close_page()

        async def _run() -> None:
            try:
                outcome = operation()
                if outcome is not None:
                    await outcome
            except asyncio.CancelledError:
                self._session.transcript.notice("stopped")
                raise
            except Exception as error:  # noqa: BLE001 - report operation errors into the session transcript
                logger.warning("secondary.operation_failed", extra={"label": label, "reason": str(error)})
                self._session.transcript.error(f"{label}: {describe_error(error)}")
            finally:
                if self._session.command_task is asyncio.current_task():
                    self._session.command_task = None
                self._shell.app.request_layout()
                self._shell._invalidate_workbench()

        self._session.command_task = asyncio.ensure_future(_run())

    @property
    def session_title(self) -> str | None:
        if self._session.runtime_kind == "external":
            cleaned = (self._session.title or "").strip()
            return cleaned if cleaned and cleaned not in ("New session", UNTITLED_SESSION) else None
        return self._remote_client.session.title

    def session_usage_snapshot(self) -> tuple[str | None, str, str, Usage | None]:
        if self._session.runtime_kind == "external":
            ext = self._session.external_usage
            live_usage = (
                Usage(
                    input_tokens=getattr(ext, "sent", None) or 0,
                    output_tokens=getattr(ext, "made", None) or 0,
                    cache_read_tokens=(getattr(getattr(ext, "cache", None), "read_tokens", 0) or 0),
                    seconds=getattr(ext, "seconds", None) or 0.0,
                    requests=getattr(ext, "requests", None) or 0,
                    cache_reported=getattr(ext, "cache", None) is not None,
                )
                if ext is not None
                else None
            )
            return (
                self._session.session_id,
                self.session_title or self._session.harness_id or "",
                self._session.model or "",
                live_usage,
            )
        active_model = self._remote_client.model
        return (
            self._session.session_id,
            self._remote_client.session.title or "",
            active_model.name if active_model is not None else "",
            self._session.usage,
        )

    def external_context_snapshot(self) -> tuple[str, str, Path, Path | None, Any] | None:
        """Return ``(harness_title, model_label, workspace, journal_path, usage)`` for a secondary external session."""
        if self._session.runtime_kind != "external":
            return None
        from zettcode.daemon.external_usage import ExternalUsage
        from zettcode.sdk.external_session import ForegroundSession
        from zettcode.sdk.harnesses import external_backends

        harness_id = self._session.harness_id or "external"
        backend = external_backends().get(harness_id)
        harness_title = backend.title if backend is not None else harness_id
        model_label = self._session.model or ""
        journal_path: Path | None = None
        if self._session.session_id:
            try:
                candidate = ForegroundSession(
                    self._session.workspace, self._session.session_id, harness_id, model_label or "default"
                ).journal_path
                if candidate.is_file():
                    journal_path = candidate
            except Exception:  # noqa: BLE001 - path display is optional
                journal_path = None
        usage = (
            self._session.external_usage if isinstance(self._session.external_usage, ExternalUsage) else ExternalUsage()
        )
        return (harness_title, model_label, self._session.workspace, journal_path, usage)

    async def rename_session(self, title: str) -> str:
        if self._session.runtime_kind == "external":
            from zettcode.presenters.text import terminal_safe
            from zettcode.sdk.external_session import rename_foreground_session

            cleaned = terminal_safe(title.strip())[:64]
            if not cleaned:
                raise ValueError("Session title must not be empty")
            if self._session.title_task is not None and not self._session.title_task.done():
                self._session.title_task.cancel()
            self._session.title_task = None
            self._session.auto_title_pending = False
            self._session.auto_title_question = None
            self._session.auto_title_attempts = 0
            sid = self._session.session_id
            if sid:
                if self._session.is_working or self._session.is_attention:
                    self._shell._pending_external_renames[sid] = (
                        self._session.workspace,
                        self._session.key,
                        cleaned,
                    )
                else:
                    await asyncio.to_thread(rename_foreground_session, self._session.workspace, sid, cleaned)
            self._session.title = cleaned
            if self._session.driver is not None and hasattr(self._session.driver, "title"):
                self._session.driver.title = cleaned
            if self._shell._workbench is not None and self._shell._workbench.active_session_key == self._session.key:
                self._shell._session_title = cleaned
            self._shell._invalidate_workbench()
            return cleaned
        self._shell._workbench_rename_session(self._session.key, title)
        return self._session.title

    async def run_continue(self) -> None:
        if self._session.runtime_kind != "native":
            raise ValueError("/continue is only supported for native ZettCode sessions.")
        if self._session.is_working or self._session.is_attention:
            raise RuntimeError("This session is already running.")
        if not self._session.session_id:
            raise NothingToDoError("Nothing to continue — send a prompt first.")
        self._shell._workbench_continue_remote(self._session)

    async def run_side_question(self, question: str, *, draft: str | None = None) -> None:
        del draft
        if self._session.runtime_kind == "external":
            if self._shell.model is None:
                raise ValueError("Configure a native ZettCode model first to use /btw on external sessions.")
            await self._shell._workbench_external_side_question(self._session, question)
            return
        if self._session.runtime_kind != "native":
            raise ValueError("/btw is only supported for native ZettCode sessions.")
        if not self._session.session_id:
            raise NothingToDoError("Send a message first, then /btw can inspect the conversation.")
        if self._session.is_working or self._session.is_attention:
            raise RuntimeError("A run is already in progress; ask again when it ends.")
        await self._shell._workbench_side_question(self._session, question)

    async def ask_external_ephemeral(self, prompt: str, *, timeout: float | None = None) -> str:
        sec_ws = self._session.workspace.expanduser().resolve()
        pri_ws = self._shell.client.workspace.expanduser().resolve()
        if sec_ws != pri_ws:
            worker = await self._shell._ensure_worker_pool().acquire(sec_ws)
            return await worker.ask_ephemeral_side(prompt, timeout=timeout)
        from zettcode.sdk.external_title import ask_external_side

        return await ask_external_side(self._shell.client, prompt, timeout=timeout)

    async def prompt(
        self,
        text: str,
        *,
        shown: str | None = None,
        cache: str | None = None,
        instructions: str | None = None,
    ) -> bool:
        if not text.strip() or self._session.locked or self._session.is_working or self._session.is_attention:
            return False
        return bool(
            self._shell._workbench_submit_secondary_prompt(
                self._session, text, shown=shown, instructions=instructions, cache=cache
            )
        )

    def change_model(self, name: ModelInfo | str) -> ModelInfo:
        model_name = name.name if isinstance(name, ModelInfo) else name
        if not self._shell._workbench_set_model(self._session, model_name):
            raise ValueError(f"Could not switch model to {model_name!r}")
        return self._remote_client.model

    def select_model(self, name: ModelInfo) -> None:
        self.close_page()
        self._shell._workbench_set_model(self._session, name.name)

    def change_effort(self, name: str) -> str:
        if self._session.runtime_kind == "external":
            raise ValueError("Reasoning effort is managed by the external harness for this session.")
        if self._session.locked:
            raise ValueError("Session is open in another ZettCode process (read-only)")
        if not self._shell._workbench_set_effort(self._session, name):
            raise ValueError(f"Unknown effort {name!r}")
        return name

    def change_permission(self, name: str) -> str:
        from zettcode.modes import approval_mode_for_permission

        if self._session.locked:
            raise ValueError("Session is open in another ZettCode process (read-only)")
        raw = name.strip().lower()
        chosen = "full" if raw == "auto" else raw
        valid = self._shell.client.permissions
        if valid and chosen not in valid:
            raise ValueError(f"Unknown permission {name!r}; choose from {', '.join(valid)}")
        self._session.permission = chosen
        if self._session.driver is not None:
            if hasattr(self._session.driver, "permission"):
                self._session.driver.permission = chosen
            if hasattr(self._session.driver, "approvals_mode"):
                self._session.driver.approvals_mode = approval_mode_for_permission(chosen)
            if hasattr(self._session.driver, "_synced_settings"):
                self._session.driver._synced_settings = None
        if (
            self._session.runtime_kind == "native"
            and self._session.session_id
            and (self._shell._background_started or self._shell._worker_pool is not None)
        ):
            asyncio.ensure_future(self._shell._workbench_patch_worker_settings(self._session, permission=chosen))
        self._shell.app.request_layout()
        self._shell._invalidate_workbench()
        return chosen
