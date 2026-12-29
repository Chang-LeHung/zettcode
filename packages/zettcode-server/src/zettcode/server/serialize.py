"""The SDK's values as the HTTP API's own: one place that decides what crosses the wire.

A conversion lives here rather than in the endpoints so the format is written down once: an SDK field that is not
meant for a client is left out here, a field the API documents is produced here, and the event stream and the final
result are shaped by the same rules.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from .schemas import (
    BotOut,
    BotRoleOut,
    BotTaskCountsOut,
    BotTaskOut,
    CompactionOut,
    ContextOut,
    ContextShareOut,
    CurrentSessionOut,
    DayHourTotalsOut,
    DayTotalsOut,
    DayWorkspaceTotalsOut,
    GlobalUsageOut,
    HarnessOut,
    HarnessPreviewOut,
    HarnessRepositoryOut,
    ImageIn,
    MentionOut,
    MessageOut,
    ModelCheckOut,
    ModelOut,
    ModelTotalsOut,
    PermissionName,
    RelayOut,
    ResultOut,
    SessionOut,
    SessionStatsOut,
    SessionTotalsOut,
    ToolOut,
    TotalsOut,
    UsageOut,
    WorkspaceTotalsOut,
    WorkspaceUsageOut,
)

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.sdk.bot_tasks import BotTask
    from zettcode.sdk.bots import BotRecord
    from zettcode.sdk.events import AnyEvent
    from zettcode.sdk.session import Session
    from zettcode.sdk.types import (
        Compaction,
        ContextReport,
        DayTotals,
        GlobalUsage,
        HarnessEntry,
        HarnessPreview,
        MentionInfo,
        Message,
        ModelCheck,
        ModelInfo,
        RunResult,
        SessionInfo,
        SessionStatsInfo,
        SessionTotals,
        ToolRecord,
        Totals,
        Usage,
        WorkspaceTotals,
        WorkspaceUsage,
    )
    from zettcode.session_mode import BotRole


def bot_role_out(role: BotRole) -> BotRoleOut:
    """Return one registered Bot role template as JSON."""
    perm: PermissionName = (
        cast(PermissionName, role.default_worker_permission)
        if role.default_worker_permission in ("deny", "ask", "safe", "full")
        else "full"
    )
    return BotRoleOut(
        name=role.name,
        title=role.title,
        description=role.description,
        default_worker_permission=perm,
        default_max_concurrency=role.default_max_concurrency,
    )


def bot_task_counts_out(tasks: Sequence[BotTask]) -> BotTaskCountsOut:
    """Return a Bot's task status counts, summed from the task records the ledger holds."""
    return BotTaskCountsOut(
        running=sum(1 for task in tasks if task.status == "running"),
        completed=sum(1 for task in tasks if task.status == "completed"),
        failed=sum(1 for task in tasks if task.status == "failed"),
        cancelled=sum(1 for task in tasks if task.status == "cancelled"),
        total=len(tasks),
    )


def bot_out(bot: BotRecord, tasks: Sequence[BotTask]) -> BotOut:
    """Return one registered Bot and its task status counts as JSON."""
    perm: PermissionName = (
        cast(PermissionName, bot.worker_permission)
        if bot.worker_permission in ("deny", "ask", "safe", "full")
        else "full"
    )
    return BotOut(
        bot_id=bot.bot_id,
        name=bot.name,
        workspace=str(bot.workspace),
        role=bot.role,
        session_id=bot.session_id,
        worker_permission=perm,
        max_concurrency=bot.max_concurrency,
        model=bot.model,
        effort=bot.effort,
        custom_prompt=bot.custom_prompt,
        base_branch=bot.base_branch,
        pinned=bot.pinned,
        deleting=bot.deleting,
        created_at=bot.created_at,
        updated_at=bot.updated_at,
        counts=bot_task_counts_out(tasks),
    )


def bot_task_out(task: BotTask) -> BotTaskOut:
    """Return one Bot task as JSON."""
    perm: PermissionName | None = (
        cast(PermissionName, task.permission) if task.permission in ("deny", "ask", "safe", "full") else None
    )
    return BotTaskOut(
        task_id=task.task_id,
        bot_id=task.bot_id,
        title=task.title,
        prompt=task.prompt,
        status=task.status,
        note=task.note,
        branch=task.branch,
        base_ref=task.base_ref,
        worktree_path=str(task.worktree_path) if task.worktree_path is not None else None,
        daemon_session_id=task.daemon_session_id,
        permission=perm,
        model=task.model,
        effort=task.effort,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def totals_out(totals: Totals) -> TotalsOut:
    """Return a tally as the API counts it, with the totals the terminal shows worked out."""
    return TotalsOut(
        requests=totals.requests,
        input_tokens=totals.input_tokens,
        output_tokens=totals.output_tokens,
        cache_read_tokens=totals.cache_read_tokens,
        reasoning_tokens=totals.reasoning_tokens,
        total_tokens=totals.total_tokens,
        cache_share=totals.cache_share,
        cache_reported=totals.cache_reported,
        cache_write_tokens=totals.cache_write_tokens,
        duration_ns=totals.duration_ns,
        reasoning_duration_ns=totals.reasoning_duration_ns,
        timed_output_tokens=totals.timed_output_tokens,
        timed_duration_ns=totals.timed_duration_ns,
        ttft_ns_sum=totals.ttft_ns_sum,
        ttft_count=totals.ttft_count,
    )


def day_totals_out(entry: DayTotals) -> DayTotalsOut:
    """Return one day's totals with its model, workspace and hour breakdowns."""
    return DayTotalsOut(
        day=entry.day,
        tokens=totals_out(entry.tokens),
        models=[ModelTotalsOut(model=item.model, tokens=totals_out(item.tokens)) for item in entry.models],
        workspaces=[
            DayWorkspaceTotalsOut(workspace=workspace, tokens=totals_out(tokens))
            for workspace, tokens in entry.workspaces
        ],
        hours=[DayHourTotalsOut(hour=hour, tokens=tokens) for hour, tokens in entry.hours],
    )


def session_totals_out(session: SessionTotals) -> SessionTotalsOut:
    """Return one session row of the usage ledger."""
    return SessionTotalsOut(
        id=session.id,
        title=session.title,
        started=session.started,
        updated=session.updated,
        tokens=totals_out(session.tokens),
        models=list(session.models),
        entries=session.entries,
        workspace=session.workspace,
        days=[day_totals_out(day) for day in session.days],
    )


def workspace_totals_out(entry: WorkspaceTotals) -> WorkspaceTotalsOut:
    """Return one workspace row of the global usage ledger."""
    return WorkspaceTotalsOut(
        workspace=entry.workspace,
        sessions=entry.sessions,
        started=entry.started,
        updated=entry.updated,
        tokens=totals_out(entry.tokens),
        models=list(entry.models),
        model_totals=[ModelTotalsOut(model=item.model, tokens=totals_out(item.tokens)) for item in entry.model_totals],
        days=[day_totals_out(day) for day in entry.days],
    )


def ledger_out(usage: WorkspaceUsage) -> WorkspaceUsageOut:
    """Return the workspace's usage the way the ``/usage`` page lays it out."""
    return WorkspaceUsageOut(
        sessions=[session_totals_out(session) for session in usage.sessions],
        models=[ModelTotalsOut(model=item.model, tokens=totals_out(item.tokens)) for item in usage.models],
        days=[day_totals_out(item) for item in usage.days],
        total=totals_out(usage.total),
    )


def global_ledger_out(usage: GlobalUsage) -> GlobalUsageOut:
    """Return the aggregated usage across every owned workspace the way the ``/usage`` page lays it out."""
    return GlobalUsageOut(
        workspaces=[workspace_totals_out(entry) for entry in usage.workspaces],
        sessions=[session_totals_out(session) for session in usage.sessions],
        models=[ModelTotalsOut(model=item.model, tokens=totals_out(item.tokens)) for item in usage.models],
        days=[day_totals_out(item) for item in usage.days],
        total=totals_out(usage.total),
    )


def stats_out(stats: SessionStatsInfo) -> SessionStatsOut:
    """Return one session's stored totals, with the share the resume panel colours."""
    return SessionStatsOut(
        id=stats.id,
        entries=stats.entries,
        requests=stats.requests,
        input_tokens=stats.input_tokens,
        output_tokens=stats.output_tokens,
        cache_read_tokens=stats.cache_read_tokens,
        reasoning_tokens=stats.reasoning_tokens,
        total_tokens=stats.total_tokens,
        cache_share=stats.cache_share,
        timed_output_tokens=stats.timed_output_tokens,
        timed_duration_ns=stats.timed_duration_ns,
        tokens_per_second=stats.tokens_per_second,
    )


def harness_out(entry: HarnessEntry) -> HarnessOut:
    """Return one library harness with its repositories."""
    return HarnessOut(
        name=entry.name,
        origin=entry.origin,
        commit=entry.commit,
        state=entry.state,
        in_use=entry.in_use,
        repositories=[
            HarnessRepositoryOut(
                name=item.name,
                version=item.version,
                description=item.description,
                tools=list(item.tools),
                files=list(item.files),
                error=item.error,
                file_count=item.file_count,
            )
            for item in entry.repositories
        ],
    )


def preview_out(preview: HarnessPreview) -> HarnessPreviewOut:
    """Return a download that was inspected and not kept, field by field: a field added to the SDK is added here."""
    return HarnessPreviewOut(
        action=preview.action,
        name=preview.name,
        source=preview.source,
        commit=preview.commit,
        digest=preview.digest,
        version=preview.version,
        description=preview.description,
        tools=list(preview.tools),
        banned=list(preview.banned),
        files=list(preview.files),
        size=preview.size,
        changes=list(preview.changes),
        up_to_date=preview.up_to_date,
        caution=preview.caution,
        links=dict(preview.links),
    )


def mention_out(mention: MentionInfo) -> MentionOut:
    """Return one ``@`` resource as a menu row."""
    return MentionOut(token=mention.token, kind=mention.kind, name=mention.name, description=mention.description)


def check_out(check: ModelCheck) -> ModelCheckOut:
    """Return one model's doctor result."""
    return ModelCheckOut(
        model=check.model,
        model_id=check.model_id,
        ok=check.ok,
        seconds=check.seconds,
        detail=check.detail,
        input_tokens=check.input_tokens,
        output_tokens=check.output_tokens,
    )


def usage_out(usage: Usage) -> UsageOut:
    """Return the token counts of a session or a run."""
    return UsageOut(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        reasoning_tokens=usage.reasoning_tokens,
        seconds=usage.seconds,
        requests=usage.requests,
        context_tokens=usage.context_tokens,
        cache_reported=usage.cache_reported,
    )


def model_out(model: ModelInfo) -> ModelOut:
    """Return one configured model, without its token or its address."""
    return ModelOut(
        name=model.name,
        model=model.model,
        context_window=model.context_window,
        multimodal=model.multimodal,
        efforts=list(model.efforts),
        active=model.active,
        compact_percent=model.compact_percent,
        web_search=model.web_search,
        web_search_name=model.web_search_name,
        display_model=model.display_model,
        base_url=model.base_url,
        api=model.api,
        temperature=model.temperature,
        can_search=model.can_search,
        search_name=model.search_name,
        provider=model.provider,
        token_env=model.token_env,
    )


def session_out(info: SessionInfo, current: str | None = None, running: bool = False) -> SessionOut:
    """Return one stored session: when it changed, whether it is the one a prompt would continue, and whether a run
    is going in it now."""
    return SessionOut(
        id=info.id,
        title=info.title,
        created_at=info.created_at,
        updated_at=info.updated_at,
        current=info.id == current,
        running=running,
        mode=info.mode,
        bot_id=info.bot_id,
    )


def current_session_out(session: Session) -> CurrentSessionOut:
    """Return the conversation the next prompt continues."""
    return CurrentSessionOut(
        id=session.id,
        title=session.title,
        locked=session.locked,
        usage=usage_out(session.usage),
        mode=session.mode,
        bot_id=session.bot_id,
    )


def tool_out(tool: ToolRecord) -> ToolOut:
    """Return one tool call and how it ended."""
    return ToolOut(
        call_id=tool.id,
        name=tool.name,
        arguments=dict(tool.arguments),
        output=tool.output,
        ok=tool.ok,
        skipped=tool.skipped,
    )


def message_out(message: Message) -> MessageOut:
    """Return one message of a stored conversation."""
    return MessageOut(
        role=message.role,
        text=message.text,
        tool_calls=[
            ToolOut(call_id=call.id, name=call.name, arguments=dict(call.arguments), output="", ok=True)
            for call in message.tool_calls
        ],
        tool_call_id=message.tool_call_id,
        tool_name=message.tool_name,
        ok=message.ok,
        images=message.images,
        pictures=[
            ImageIn(data=base64.b64encode(picture.data).decode("ascii"), media_type=picture.media_type)
            for picture in message.pictures
        ],
        usage=None if message.usage is None else usage_out(message.usage),
        seconds=message.seconds,
        relay=(
            None
            if message.relay is None
            else RelayOut(
                sender_id=message.relay.sender_id,
                sender=message.relay.sender,
                via=message.relay.via,
                hops=message.relay.hops,
                group=message.relay.group,
            )
        ),
    )


def compaction_out(compaction: Compaction | None) -> CompactionOut:
    """Return what a compaction did, or that it applied nothing."""
    if compaction is None:
        return CompactionOut(applied=False)
    return CompactionOut(
        applied=True,
        summary=compaction.summary,
        compressed=compaction.compressed,
        kept=compaction.kept,
    )


def context_out(report: ContextReport) -> ContextOut:
    """Return how full the context window is and what is filling it."""
    return ContextOut(
        window=report.window,
        used=report.used,
        measured_by=report.measured_by,
        shares=[ContextShareOut(name=share.name, tokens=share.tokens, items=share.items) for share in report.shares],
        partial=report.partial,
        from_provider=report.from_provider,
    )


def result_out(result: RunResult) -> ResultOut:
    """Return what a run came to, with its tool calls but not its raw event log."""
    return ResultOut(
        text=result.text,
        session_id=result.session_id,
        usage=usage_out(result.usage),
        tools=[tool_out(tool) for tool in result.tools],
        stop=result.stop,
        stop_message=result.stop_message,
        questions=list(result.questions),
    )


def event_payload(event: AnyEvent) -> dict[str, Any]:
    """Return one event of a run as the JSON an SSE frame carries.

    Every payload has a ``type``; the rest of the fields depend on it, and are documented with the stream. An event
    this server does not know is sent as ``{"type": "event", "name": ...}`` rather than dropped, so a newer SDK
    cannot make a stream look as if nothing happened.
    """
    from zettcode.sdk import events

    match event:
        case events.TextDelta(text=text):
            return {"type": "text_delta", "text": text}
        case events.ReasoningDelta(text=text):
            return {"type": "reasoning_delta", "text": text}
        case events.ReasoningStarted():
            return {"type": "reasoning_started"}
        case events.ReasoningFinished():
            return {"type": "reasoning_finished"}
        case events.ToolStarted(call_id=call_id, name=name, arguments=arguments):
            return {"type": "tool_started", "call_id": call_id, "name": name, "arguments": dict(arguments)}
        case events.SubagentActivity(call_id=call_id, activity=activity):
            return {"type": "subagent_activity", "call_id": call_id, "activity": activity}
        case events.ToolProgress(call_id=call_id, output=output):
            return {"type": "tool_progress", "call_id": call_id, "output": output}
        case events.ToolFinished(call_id=call_id, name=name, output=output, ok=ok, skipped=skipped):
            return {
                "type": "tool_finished",
                "call_id": call_id,
                "name": name,
                "output": output,
                "ok": ok,
                "skipped": skipped,
            }
        case events.ServerToolStarted(call_id=call_id, name=name, arguments=arguments):
            return {
                "type": "server_tool_started",
                "call_id": call_id,
                "name": name,
                "arguments": dict(arguments),
            }
        case events.ServerToolFinished(call_id=call_id, name=name, arguments=arguments, output=output, ok=ok):
            return {
                "type": "server_tool_finished",
                "call_id": call_id,
                "name": name,
                "arguments": dict(arguments),
                "output": output,
                "ok": ok,
            }
        case events.ApprovalRequested(call_id=call_id, command=command):
            return {
                "type": "approval_requested",
                "call_id": call_id,
                "command": command,
                "work_dir": event.work_dir,
                "approved": event.approved,
                "remember_supported": event.remember_supported,
                "timeout_seconds": event.timeout_seconds,
            }
        case events.QuestionAsked(call_id=call_id, question=question, options=options, allow_multiple=allow_multiple):
            return {
                "type": "question_asked",
                "call_id": call_id,
                "question": question,
                "options": list(options),
                "allow_multiple": allow_multiple,
                "answered": event.answered,
            }
        case events.UsageUpdated(usage=usage):
            return {"type": "usage_updated", "session_id": event.session_id, "usage": usage_out(usage).model_dump()}
        case events.CompactionStarted():
            return {"type": "compaction_started"}
        case events.CompactionDelta(text=text):
            return {"type": "compaction_delta", "text": text}
        case events.CompactionFinished(applied=applied, compaction=compaction):
            return {
                "type": "compaction_finished",
                "applied": applied,
                "summary": compaction.summary if compaction is not None else "",
            }
        case events.ModelStopped(reason=reason, message=message):
            return {"type": "model_stopped", "reason": reason, "message": message}
        case events.Steered(text=text):
            return {"type": "steered", "text": text}
        case events.SteeringFinished():
            return {"type": "steering_finished"}
        case events.SteeringInterrupted(text=text):
            return {"type": "steering_interrupted", "text": text}
        case events.Notice(text=text, level=level):
            return {"type": "notice", "text": text, "level": level}
        case events.Finished(text=text):
            return {"type": "finished", "text": text}
        case events.RawEvent():
            return {"type": "raw"}
        case _:
            return {"type": "event", "name": type(event).__name__}
