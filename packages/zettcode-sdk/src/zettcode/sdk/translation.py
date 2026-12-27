"""Turning ``zett-agent``'s events into the SDK's.

Kept apart from :mod:`zettcode.sdk.events` on purpose: the event classes are plain dataclasses a program imports to
match on, and importing them must not load the agent. This module reads ``AgentEvent`` and the application's own
custom events, so it imports both, and is itself imported only when a run starts.

It is also what a front end that drives the agent's own event stream (the terminal does) reads them through, so that
there is one translation: :func:`translate` for the events, :class:`AgentBridge` for the answers the events wait on.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date, timedelta
from typing import TYPE_CHECKING

from zett_agent.events import AgentEvent, AgentEventType
from zett_agent.extensions.shell_approval import SHELL_APPROVAL_EVENT_NAME
from zett_agent.messages import TextContent

from zettcode.engine.dialogue.ask import question_from
from zettcode.engine.extensions.context import ContextReport as EngineContextReport
from zettcode.engine.extensions.files import MAX_TOOL_PROGRESS, TOOL_PROGRESS
from zettcode.engine.extensions.mcp_notice import notice_from, notice_level_from
from zettcode.engine.extensions.relay import MAX_ACTIVITY, SUBAGENT_ACTIVITY
from zettcode.engine.extensions.usage import USAGE_EVENT_NAME, UsageSnapshot
from zettcode.engine.server_tools import ServerToolRun, describe_output, not_reported
from zettcode.engine.storage.ledger import GlobalLedger, Ledger, SessionStats, SessionUsage, Tally, WorkspaceEntry

from .events import (
    AnyEvent,
    ApprovalRequested,
    CompactionDelta,
    CompactionFinished,
    CompactionStarted,
    Finished,
    ModelStopped,
    Notice,
    QuestionAsked,
    ReasoningDelta,
    ReasoningFinished,
    ReasoningStarted,
    ServerToolFinished,
    ServerToolStarted,
    Steered,
    SteeringFinished,
    SteeringInterrupted,
    SubagentActivity,
    TextDelta,
    ToolFinished,
    ToolProgress,
    ToolStarted,
    UsageUpdated,
    _Reply,
)
from .types import (
    Compaction,
    ContextReport,
    ContextShare,
    DayTotals,
    GlobalUsage,
    ModelCheck,
    ModelTotals,
    SessionStatsInfo,
    SessionTotals,
    Totals,
    Usage,
    WorkspaceTotals,
    WorkspaceUsage,
)

__all__ = [
    "AgentBridge",
    "Bridge",
    "checks_from",
    "context_report_from",
    "ledger_from",
    "session_usage_for",
    "stats_from",
    "translate",
    "usage_from",
]


class Bridge(ABC):
    """How an answer reaches the suspended agent; the client supplies it."""

    @abstractmethod
    def approve(self, session_id: str, call_id: str, approve: bool, remember: bool) -> None:
        """Send a shell approval decision."""

    @abstractmethod
    def answer(self, question: AskUserQuestion, text: str | None) -> None:
        """Send the answer to a question, or decline it when ``text`` is ``None``."""


class AgentBridge(Bridge):
    """Carry the program's answers to the suspended agent, through the application's own agent."""

    def __init__(self, agent: ZettCodeAgent) -> None:
        self._agent = agent

    def approve(self, session_id: str, call_id: str, approve: bool, remember: bool) -> None:
        self._agent.respond_approval(session_id, call_id, "execute" if approve else "abort", remember)

    def answer(self, question: AskUserQuestion, text: str | None) -> None:
        if text is None:
            self._agent.decline_ask(question)
        else:
            self._agent.answer_ask(question, text)


def context_report_from(report: EngineContextReport | None) -> ContextReport | None:
    """Return the SDK's copy of an engine context report, or ``None`` before a request was assembled."""
    if report is None:
        return None
    return ContextReport(
        window=report.window,
        used=report.used,
        measured_by=report.measured_by,
        shares=tuple(ContextShare(share.name, share.tokens, share.items) for share in report.shares),
        partial=report.partial,
        from_provider=report.from_provider,
    )


def usage_from(snapshot: UsageSnapshot) -> Usage:
    """Return the SDK's copy of the application's usage counters."""
    return Usage(
        input_tokens=snapshot.input_tokens,
        output_tokens=snapshot.output_tokens,
        cache_read_tokens=snapshot.cache_read_tokens,
        cache_write_tokens=snapshot.cache_write_tokens,
        cache_reported=snapshot.cache_reported,
        reasoning_tokens=snapshot.reasoning_tokens,
        seconds=snapshot.seconds,
        requests=snapshot.requests,
        context_tokens=snapshot.context_tokens,
    )


def _text_of(content: object) -> str:
    """Return the plain text of a message body, which is a string or a list of content blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "\n".join(part.text for part in content if isinstance(part, TextContent))
    return ""


def _arguments(value: object) -> dict[str, object]:
    """Return a tool call's arguments as a plain dict, whatever mapping they arrived in."""
    return dict(value) if isinstance(value, Mapping) else {}


def _payload(event: AgentEvent) -> dict[str, object]:
    """Return a custom event's payload, or an empty one when it is missing or not a mapping."""
    return dict(event.payload) if isinstance(event.payload, Mapping) else {}


def _optional_int(value: object) -> int | None:
    """Return ``value`` as an int when it is a real number, else ``None`` (a bool is not a number here)."""
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _shell_arguments(event: AgentEvent, call_id: str) -> Mapping[str, object]:
    """Read the original shell arguments: the approval extension normalizes its payload for memory lookup."""
    for call in event.tool_calls or ():
        if call.id == call_id and isinstance(call.arguments, Mapping):
            return call.arguments
    return {}


if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.doctor import Probe
    from zettcode.engine.agent import ZettCodeAgent
    from zettcode.engine.dialogue.ask import AskUserQuestion


def totals_from(tally: Tally) -> Totals:
    """Return one tally as the SDK's own counters."""
    return Totals(
        requests=tally.requests,
        input_tokens=tally.input_tokens,
        output_tokens=tally.output_tokens,
        cache_read_tokens=tally.cache_read_tokens,
        reasoning_tokens=tally.reasoning_tokens,
        cache_reported=tally.cache_reported,
        cache_write_tokens=tally.cache_write_tokens,
        duration_ns=tally.duration_ns,
        reasoning_duration_ns=tally.reasoning_duration_ns,
        timed_output_tokens=tally.timed_output_tokens,
        timed_duration_ns=tally.timed_duration_ns,
        ttft_ns_sum=tally.ttft_ns_sum,
        ttft_count=tally.ttft_count,
    )


def _day_totals_from(
    days: Mapping[date, Tally],
    day_models: Mapping[date, Mapping[str, Tally]],
    day_hours: Mapping[date, Mapping[int, int]],
    day_workspaces: Mapping[date, Mapping[str, Tally]] | None = None,
) -> tuple[DayTotals, ...]:
    out: list[DayTotals] = []
    for day, tally in sorted(days.items()):
        m_map = day_models.get(day, {})
        ordered_models = tuple(
            ModelTotals(name, totals_from(m_tally))
            for name, m_tally in sorted(m_map.items(), key=lambda pair: (-pair[1].total, pair[0]))
        )
        ws_map = day_workspaces.get(day, {}) if day_workspaces is not None else {}
        ordered_ws = tuple(
            (ws_name, totals_from(ws_tally))
            for ws_name, ws_tally in sorted(ws_map.items(), key=lambda pair: (-pair[1].total, pair[0]))
        )
        h_map = day_hours.get(day, {})
        ordered_hours = tuple(sorted(h_map.items()))
        out.append(
            DayTotals(
                day=day,
                tokens=totals_from(tally),
                models=ordered_models,
                workspaces=ordered_ws,
                hours=ordered_hours,
            )
        )
    return tuple(out)


def ledger_from(ledger: Ledger) -> WorkspaceUsage:
    """Return the workspace ledger as plain SDK values, ordered the way a page shows it."""
    sessions = sorted(ledger.sessions, key=lambda item: item.updated, reverse=True)
    models = sorted(ledger.models.items(), key=lambda pair: (-pair[1].total, pair[0]))
    return WorkspaceUsage(
        sessions=tuple(_session_totals(item) for item in sessions),
        models=tuple(ModelTotals(name, totals_from(tally)) for name, tally in models),
        days=_day_totals_from(ledger.days, ledger.day_models, ledger.day_hours),
        total=totals_from(ledger.total),
    )


def global_ledger_from(ledger: GlobalLedger) -> GlobalUsage:
    """Return the global ledger across all workspaces as plain SDK values."""
    workspaces = sorted(ledger.workspaces, key=lambda item: (-item.tally.total, item.workspace))
    sessions = sorted(ledger.sessions, key=lambda item: (item.updated, item.started, item.session_id), reverse=True)
    models = sorted(ledger.models.items(), key=lambda pair: (-pair[1].total, pair[0]))
    return GlobalUsage(
        workspaces=tuple(_workspace_totals(item) for item in workspaces),
        sessions=tuple(_session_totals(item) for item in sessions),
        models=tuple(ModelTotals(name, totals_from(tally)) for name, tally in models),
        days=_day_totals_from(ledger.days, ledger.day_models, ledger.day_hours, ledger.day_workspaces),
        total=totals_from(ledger.total),
    )


def _workspace_totals(entry: WorkspaceEntry) -> WorkspaceTotals:
    """Return one workspace's global ledger row."""
    ordered_models = tuple(
        ModelTotals(name, totals_from(tally))
        for name, tally in sorted(entry.model_tallies.items(), key=lambda pair: (-pair[1].total, pair[0]))
    )
    return WorkspaceTotals(
        workspace=entry.workspace,
        sessions=entry.sessions,
        started=entry.started,
        updated=entry.updated,
        tokens=totals_from(entry.tally),
        models=entry.models,
        model_totals=ordered_models,
        days=_day_totals_from(entry.days, entry.day_models, entry.day_hours),
    )


#: Supported time windows for ``/usage``, in the order ``t`` cycles through them.
TIME_WINDOWS: tuple[tuple[str, str], ...] = (
    ("all", "All"),
    ("30d", "30d"),
    ("7d", "7d"),
    ("today", "Today"),
)


def window_cutoff(window: str, today: date) -> date | None:
    """Return the first local calendar day included in ``window``, or ``None`` for all time."""
    if window == "today":
        return today
    if window == "7d":
        return today - timedelta(days=6)
    if window == "30d":
        return today - timedelta(days=29)
    return None


def sum_totals(items: Iterable[Totals]) -> Totals:
    """Combine multiple :class:`Totals` values into one."""
    requests = input_tokens = output_tokens = cache_read = reasoning = 0
    cache_write = duration_ns = reasoning_dur = timed_out = timed_dur = ttft_sum = ttft_count = 0
    cache_reported = True
    for item in items:
        requests += item.requests
        input_tokens += item.input_tokens
        output_tokens += item.output_tokens
        cache_read += item.cache_read_tokens
        reasoning += item.reasoning_tokens
        cache_reported = cache_reported and item.cache_reported
        cache_write += item.cache_write_tokens
        duration_ns += item.duration_ns
        reasoning_dur += item.reasoning_duration_ns
        timed_out += item.timed_output_tokens
        timed_dur += item.timed_duration_ns
        ttft_sum += item.ttft_ns_sum
        ttft_count += item.ttft_count
    return Totals(
        requests=requests,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        reasoning_tokens=reasoning,
        cache_reported=cache_reported,
        cache_write_tokens=cache_write,
        duration_ns=duration_ns,
        reasoning_duration_ns=reasoning_dur,
        timed_output_tokens=timed_out,
        timed_duration_ns=timed_dur,
        ttft_ns_sum=ttft_sum,
        ttft_count=ttft_count,
    )


def _models_from_days(days: Sequence[DayTotals]) -> tuple[ModelTotals, ...]:
    grouped: dict[str, list[Totals]] = {}
    for entry in days:
        for model in entry.models:
            grouped.setdefault(model.model, []).append(model.tokens)
    combined = [(name, sum_totals(items)) for name, items in grouped.items()]
    combined.sort(key=lambda pair: (-pair[1].total_tokens, pair[0]))
    return tuple(ModelTotals(name, tokens) for name, tokens in combined)


def _sliced_session(row: SessionTotals, cutoff: date, today: date) -> SessionTotals | None:
    """Return one session restricted to days in the window, or ``None`` when it spent nothing there."""
    if not row.days:
        # A modern session that spent nothing has no day rows either. Unlike a legacy row, whose days
        # are unknown, it must not be kept just because its file was touched inside the window.
        if row.tokens.requests == 0 and row.tokens.total_tokens == 0:
            return None
        return row if cutoff <= row.updated.astimezone().date() <= today else None
    days = tuple(entry for entry in row.days if cutoff <= entry.day <= today)
    if not days:
        return None
    tokens = sum_totals(entry.tokens for entry in days)
    if tokens.requests == 0 and tokens.total_tokens == 0:
        return None
    models = _models_from_days(days)
    return replace(
        row,
        tokens=tokens,
        models=tuple(model.model for model in models) or row.models,
        days=days,
    )


def slice_workspace_usage(usage: WorkspaceUsage, window: str, today: date) -> WorkspaceUsage:
    """Return a view of ``usage`` restricted to ``window`` (``all``/``30d``/``7d``/``today``)."""
    cutoff = window_cutoff(window, today)
    if cutoff is None:
        return usage
    days = tuple(entry for entry in usage.days if cutoff <= entry.day <= today)
    sessions = tuple(closed for row in usage.sessions if (closed := _sliced_session(row, cutoff, today)) is not None)
    if not days:
        return WorkspaceUsage(sessions=sessions, models=(), days=(), total=Totals())
    total = sum_totals(entry.tokens for entry in days)
    has_day_models = any(entry.models for entry in days)
    models = _models_from_days(days) if has_day_models else ()
    return WorkspaceUsage(sessions=sessions, models=models, days=days, total=total)


def slice_global_usage(usage: GlobalUsage, window: str, today: date) -> GlobalUsage:
    """Return a view of ``usage`` restricted to ``window`` (``all``/``30d``/``7d``/``today``)."""
    cutoff = window_cutoff(window, today)
    if cutoff is None:
        return usage
    days = tuple(entry for entry in usage.days if cutoff <= entry.day <= today)
    sessions = tuple(closed for row in usage.sessions if (closed := _sliced_session(row, cutoff, today)) is not None)
    if not days:
        return GlobalUsage(workspaces=(), sessions=sessions, models=(), days=(), total=Totals())
    sessions_by_ws: dict[str, list[SessionTotals]] = {}
    for row in sessions:
        if row.workspace is not None:
            sessions_by_ws.setdefault(row.workspace, []).append(row)
    has_any_sessions = bool(usage.sessions)
    workspaces: list[WorkspaceTotals] = []
    for entry in usage.workspaces:
        ws_days = tuple(d for d in entry.days if cutoff <= d.day <= today)
        if not ws_days:
            continue
        ws_total = sum_totals(d.tokens for d in ws_days)
        if ws_total.requests == 0:
            continue
        ws_sessions = sessions_by_ws.get(entry.workspace, [])
        ws_model_totals = _models_from_days(ws_days)
        started = min((row.started for row in ws_sessions), default=entry.started)
        updated = max((row.updated for row in ws_sessions), default=entry.updated)
        ws_session_count = len(ws_sessions) if has_any_sessions else entry.sessions
        workspaces.append(
            WorkspaceTotals(
                workspace=entry.workspace,
                sessions=ws_session_count,
                started=started,
                updated=updated,
                tokens=ws_total,
                models=tuple(m.model for m in ws_model_totals) or entry.models,
                model_totals=ws_model_totals,
                days=ws_days,
            )
        )
    workspaces.sort(key=lambda item: (-item.tokens.total_tokens, item.workspace))
    total = sum_totals(entry.tokens for entry in days)
    has_day_models = any(entry.models for entry in days)
    models = _models_from_days(days) if has_day_models else ()
    return GlobalUsage(workspaces=tuple(workspaces), sessions=sessions, models=models, days=days, total=total)


def workspace_usage_for(usage: GlobalUsage, workspace: str) -> WorkspaceUsage | None:
    """Build a single-workspace :class:`WorkspaceUsage` from ``usage`` for drill-down inspection."""
    entry = next((item for item in usage.workspaces if item.workspace == workspace), None)
    if entry is None:
        return None
    sessions = tuple(row for row in usage.sessions if row.workspace == workspace)
    return WorkspaceUsage(
        sessions=sessions,
        models=entry.model_totals,
        days=entry.days,
        total=entry.tokens,
    )


def session_usage_for(
    usage: WorkspaceUsage,
    session_id: str | None,
    *,
    fallback_usage: Usage | None = None,
    model_name: str = "",
    title: str = "",
    today: date | None = None,
) -> WorkspaceUsage:
    """Build a single-session :class:`WorkspaceUsage` for ``session_id`` from a workspace ledger.

    When the active session has not persisted any replies yet but ``fallback_usage`` carries live
    in-memory counters, synthesizes a single-session view so ``/usage session`` stays responsive.
    """
    if session_id:
        row = next((item for item in usage.sessions if item.id == session_id), None)
        if row is not None:
            models = _models_from_days(row.days)
            if not models and row.models:
                models = (ModelTotals(row.models[0], row.tokens),)
            return WorkspaceUsage(
                sessions=(row,),
                models=models,
                days=row.days,
                total=row.tokens,
            )
    if fallback_usage is not None and (
        fallback_usage.requests > 0
        or fallback_usage.input_tokens > 0
        or fallback_usage.output_tokens > 0
        or fallback_usage.cache_read_tokens > 0
    ):
        from datetime import datetime, timezone

        now_dt = datetime.now(timezone.utc)
        day = today or date.today()
        duration_ns = round(max(0.0, fallback_usage.seconds) * 1_000_000_000)
        totals = Totals(
            input_tokens=fallback_usage.input_tokens,
            output_tokens=fallback_usage.output_tokens,
            cache_read_tokens=fallback_usage.cache_read_tokens,
            cache_write_tokens=fallback_usage.cache_write_tokens,
            reasoning_tokens=fallback_usage.reasoning_tokens,
            requests=fallback_usage.requests,
            duration_ns=duration_ns,
            timed_output_tokens=fallback_usage.output_tokens if duration_ns > 0 else 0,
            timed_duration_ns=duration_ns,
        )
        name = model_name or "current"
        model_totals = (ModelTotals(name, totals),)
        day_totals = (DayTotals(day=day, tokens=totals, models=model_totals),)
        session_row = SessionTotals(
            id=session_id or "current",
            title=title or None,
            started=now_dt,
            updated=now_dt,
            tokens=totals,
            models=(name,),
            entries=fallback_usage.requests,
            days=day_totals,
        )
        return WorkspaceUsage(sessions=(session_row,), models=model_totals, days=day_totals, total=totals)
    return WorkspaceUsage(sessions=(), models=(), days=(), total=Totals())


def _session_day_totals(usage: SessionUsage) -> tuple[DayTotals, ...]:
    """Return one session's per-day spend, with its per-day model breakdown when known."""
    return tuple(
        DayTotals(
            day=day,
            tokens=totals_from(tally),
            models=tuple(
                ModelTotals(name, totals_from(model_tally))
                for name, model_tally in sorted(
                    usage.day_models.get(day, {}).items(), key=lambda pair: (-pair[1].total, pair[0])
                )
            ),
        )
        for day, tally in sorted(usage.days.items())
    )


def _session_totals(usage: SessionUsage) -> SessionTotals:
    """Return one session's ledger row."""
    return SessionTotals(
        id=usage.session_id,
        title=usage.title,
        started=usage.started,
        updated=usage.updated,
        tokens=totals_from(usage.tally),
        models=usage.models,
        entries=usage.entries,
        workspace=usage.workspace,
        days=_session_day_totals(usage),
    )


def stats_from(stats: SessionStats) -> SessionStatsInfo:
    """Return one session's stored totals."""
    return SessionStatsInfo(
        id=stats.session_id,
        entries=stats.entries,
        requests=stats.requests,
        input_tokens=stats.input_tokens,
        output_tokens=stats.output_tokens,
        cache_read_tokens=stats.cache_read_tokens,
        reasoning_tokens=stats.reasoning_tokens,
        cache_reported=stats.cache_reported,
        timed_output_tokens=stats.timed_output_tokens,
        timed_duration_ns=stats.timed_duration_ns,
    )


def checks_from(probes: Sequence[Probe]) -> tuple[ModelCheck, ...]:
    """Return the doctor probes as SDK values."""
    checks: list[ModelCheck] = []
    for probe in probes:
        tokens = probe.tokens
        checks.append(
            ModelCheck(
                model=probe.model.shown_name,
                model_id=probe.model.model,
                ok=probe.ok,
                seconds=probe.seconds,
                detail=probe.detail,
                input_tokens=tokens[0] if tokens else None,
                output_tokens=tokens[1] if tokens else None,
            )
        )
    return tuple(checks)


def translate(event: AgentEvent, bridge: Bridge, hosted: dict[str, str] | None = None) -> list[AnyEvent]:
    """Return the SDK events one ``zett-agent`` event stands for; usually one, sometimes none or several.

    Anything malformed is dropped rather than raised: this runs inside the stream of a live request, and a
    partly-formed custom event from an extension must not be able to fail it.

    Args:
        event: The event to translate.
        bridge: How an answer reaches the suspended agent.
        hosted: What a hosted tool's input has streamed so far, by call, for the caller that keeps it across the run.
            It is how a search that sends its query in fragments still shows the query; without it the start's own
            input is all there is.
    """
    session = event.session_id or ""
    kind = event.type
    if kind is AgentEventType.TEXT_DELTA:
        return [TextDelta(session, event.delta)] if event.delta else []
    if kind is AgentEventType.REASONING_DELTA:
        return [ReasoningDelta(session, event.delta)] if event.delta else []
    if kind is AgentEventType.REASONING_STARTED:
        return [ReasoningStarted(session)]
    if kind is AgentEventType.REASONING_COMPLETED:
        return [ReasoningFinished(session)]
    if kind is AgentEventType.TOOL_STARTED:
        return [ToolStarted(session, call.id, call.name, _arguments(call.arguments)) for call in event.tool_calls]
    if kind in (AgentEventType.TOOL_COMPLETED, AgentEventType.TOOL_FAILED, AgentEventType.TOOL_SKIPPED):
        return _tool_finished(event, session)
    if kind is AgentEventType.SERVER_TOOL_STARTED:
        return _server_tool_started(event, session, hosted)
    if kind is AgentEventType.SERVER_TOOL_INPUT_DELTA:
        delta = event.server_tool_input_delta
        if delta is not None and hosted is not None:
            hosted[delta.call_id] = hosted.get(delta.call_id, "") + delta.delta
        return []
    if kind in (AgentEventType.SERVER_TOOL_COMPLETED, AgentEventType.SERVER_TOOL_FAILED):
        return _server_tool_finished(event, session, hosted)
    if kind is AgentEventType.COMPACTION_STARTED:
        return [CompactionStarted(session)]
    if kind is AgentEventType.COMPACTION_TEXT_DELTA:
        return [CompactionDelta(session, event.delta)] if event.delta else []
    if kind is AgentEventType.COMPACTION_COMPLETED:
        return [_compaction_finished(event, session)]
    if kind is AgentEventType.MODEL_STOPPED:
        stop = event.stop
        reason = str(stop.reason.value) if stop is not None else "other"
        return [ModelStopped(session, reason, (stop.message or None) if stop is not None else None)]
    if kind is AgentEventType.STEERING_STARTED:
        text = _text_of(event.steering_message.content) if event.steering_message is not None else ""
        return [Steered(session, text)]
    if kind is AgentEventType.STEERING_COMPLETED:
        return [SteeringFinished(session)]
    if kind is AgentEventType.STEERING_INTERRUPTED:
        text = _text_of(event.steering_message.content) if event.steering_message is not None else ""
        return [SteeringInterrupted(session, text)]
    if kind is AgentEventType.RUN_COMPLETED:
        return [Finished(session, _text_of(getattr(event.message, "content", "")))]
    if kind is AgentEventType.CUSTOM:
        return _custom(event, session, bridge)
    return []


def _server_tool_started(event: AgentEvent, session: str, hosted: dict[str, str] | None) -> list[AnyEvent]:
    """Return the start of a hosted call: its name and whatever input the provider gave up front."""
    call = event.server_tool_call
    if call is None:
        return []
    if hosted is not None:
        hosted.setdefault(call.id, "")
    return [ServerToolStarted(session, call.id, call.name, dict(call.input or {}))]


def _server_tool_finished(event: AgentEvent, session: str, hosted: dict[str, str] | None) -> list[AnyEvent]:
    """Return the end of a hosted call: its query, gathered from the fragments, and a readable result."""
    import json

    result = event.server_tool_result
    if result is None:
        return []
    arguments: dict[str, object] = {}
    if hosted is not None:
        fragments = hosted.pop(result.call_id, "")
        if fragments:
            try:
                parsed = json.loads(fragments)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                arguments.update(parsed)
    # A call closed with the adapter's "no result" marker did not succeed: it ended, and nothing about what it
    # returned was reported, so the row must not be drawn as a completed one.
    ok = event.type is AgentEventType.SERVER_TOOL_COMPLETED and not not_reported(result.output)
    run = ServerToolRun(result.call_id, result.name, arguments, output=result.output, error=result.error_code)
    return [ServerToolFinished(session, result.call_id, result.name, arguments, describe_output(run), ok)]


def _tool_finished(event: AgentEvent, session: str) -> list[AnyEvent]:
    """Return the finished events of a tool event: one per call, with the message's text or the error's."""
    skipped = event.type is AgentEventType.TOOL_SKIPPED
    ok = event.type is AgentEventType.TOOL_COMPLETED
    message = event.message
    output = _text_of(getattr(message, "content", ""))
    if not output and event.error is not None:
        output = str(event.error)
    if ok and message is not None and getattr(message, "success", True) is False:
        ok = False
    return [ToolFinished(session, call.id, call.name, output, ok, skipped) for call in event.tool_calls]


def _compaction_finished(event: AgentEvent, session: str) -> CompactionFinished:
    """Return the compaction's end, carrying what it did when it replaced the context."""
    detail = event.compaction
    applied = bool(event.applied)
    if not applied or detail is None:
        return CompactionFinished(session, applied=applied)
    compressed = max(0, detail.compressed_to - detail.compressed_from + 1)
    kept = max(0, detail.kept_to - detail.kept_from + 1)
    return CompactionFinished(session, True, Compaction(detail.summary, compressed, kept))


def _custom(event: AgentEvent, session: str, bridge: Bridge) -> list[AnyEvent]:
    """Return the events an extension's custom event stands for."""
    name = event.name
    if name == SUBAGENT_ACTIVITY:
        payload = _payload(event)
        call_id, activity = payload.get("call_id"), payload.get("activity")
        if isinstance(call_id, str) and call_id and isinstance(activity, str) and 0 < len(activity) <= MAX_ACTIVITY:
            if activity.isprintable():
                return [SubagentActivity(session, call_id, activity)]
        return []
    if name == TOOL_PROGRESS:
        payload = _payload(event)
        call_id, output = payload.get("call_id"), payload.get("output")
        if isinstance(call_id, str) and call_id and isinstance(output, str) and 0 < len(output) <= MAX_TOOL_PROGRESS:
            return [ToolProgress(session, call_id, output)]
        return []
    if name == SHELL_APPROVAL_EVENT_NAME:
        payload = _payload(event)
        call_id = payload.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            return []
        owner = str(payload.get("session_id") or session)
        arguments = _shell_arguments(event, call_id)
        # Do not fall back to display text when the original call explicitly supplied an invalid command.
        command = arguments.get("command", payload.get("command"))
        work_dir = arguments.get("work_dir")
        reply = _Reply(lambda outcome: bridge.approve(owner, call_id, outcome[0] == "execute", outcome[1]))  # type: ignore[index]
        return [
            ApprovalRequested(
                owner,
                call_id,
                command if isinstance(command, str) else "",
                _optional_int(payload.get("timeout_seconds")),
                payload.get("remember_supported") is True,
                reply,
                work_dir=work_dir if isinstance(work_dir, str) else None,
            )
        ]
    if name == USAGE_EVENT_NAME:
        return [UsageUpdated(session, usage_from(UsageSnapshot.from_payload(_payload(event))))]
    question = question_from(event)
    if question is not None:

        def send(outcome: object) -> None:
            text = outcome[1]  # type: ignore[index]
            bridge.answer(question, text)

        return [
            QuestionAsked(
                question.session_id or session,
                question.call_id,
                question.question,
                question.options,
                question.allow_multiple,
                _Reply(send),
            )
        ]
    line = notice_from(event)
    return [Notice(session, line, notice_level_from(event))] if line is not None else []
