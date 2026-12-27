"""Claude Agent SDK adapter for interactive conversations and restricted broker daemons."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any
from unicodedata import category
from uuid import UUID, uuid4

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    CLINotFoundError,
    ResultError,
    ResultMessage,
    SdkMcpTool,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    get_session_info,
    tool,
)
from claude_agent_sdk.types import PermissionResult, PermissionResultDeny, SystemPromptPreset, ToolPermissionContext

from zettcode.harness import (
    AssistantText,
    Compaction,
    Conversation,
    FailureKind,
    Harness,
    HarnessCatalog,
    HarnessCommand,
    HarnessInputCatalog,
    HarnessModel,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    ReasoningText,
    SubagentActivity,
    SubagentStatus,
    Tool,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    TurnEvent,
    TurnTelemetry,
    UsageUpdated,
    VisibleEvent,
)
from zettcode.harness_claude_catalog import CLAUDE_CODE

from ._approval import ClaudeApprovals
from ._preview import ClaudePreview
from ._questions import QUESTION_TOOL, ClaudeQuestions


async def _deny_escalation(
    _name: str, _arguments: dict[str, Any], _context: ToolPermissionContext
) -> PermissionResultDeny:
    # The SDK has no "defer to Claude" result. Vendor-approved calls do not reach this callback.
    return PermissionResultDeny(message="No ZettCode approval is available for this Claude Code tool request.")


def _sdk_tool(spec: Tool) -> SdkMcpTool[Any]:
    @tool(spec.name, spec.description, spec.schema)
    async def invoke(args: dict[str, Any]) -> dict[str, Any]:
        result = await spec.call(args)
        return {"content": [{"type": "text", "text": result.text}], "is_error": result.error}

    return invoke


def _options(
    options: OpenOptions,
    *,
    session_id: str,
    resume: bool,
    approvals: ClaudeApprovals | None = None,
    questions: ClaudeQuestions | None = None,
) -> ClaudeAgentOptions:
    system: SystemPromptPreset = {"type": "preset", "preset": "claude_code"}
    if options.instructions:
        system["append"] = options.instructions
    if options.operator_approval and not options.vendor_managed_tools:
        raise HarnessUnavailable("configuration", "Claude Auto requires vendor-managed tools")

    async def permission(name: str, arguments: dict[str, Any], context: ToolPermissionContext) -> PermissionResult:
        if name == QUESTION_TOOL:
            if questions is not None:
                return await questions.can_use_tool(name, arguments, context)
            return PermissionResultDeny(message="AskUserQuestion is not supported in this ZettCode session.")
        if approvals is not None:
            return await approvals.can_use_tool(name, arguments, context)
        return await _deny_escalation(name, arguments, context)

    mcp_servers: dict[str, Any] = (
        {"zettcode": create_sdk_mcp_server("zettcode", tools=[_sdk_tool(spec) for spec in options.tools])}
        if options.tools
        else {}
    )
    broker_tools = [f"mcp__zettcode__{spec.name}" for spec in options.tools]
    if options.vendor_managed_tools:
        return ClaudeAgentOptions(
            cwd=options.workspace,
            model=options.model,
            session_id=None if resume else session_id,
            resume=session_id if resume else None,
            permission_mode="auto" if options.operator_approval else "default",
            can_use_tool=permission,
            mcp_servers=mcp_servers,
            # Allow only the host's scoped MCP tools, without replacing the vendor tool set or its rules.
            allowed_tools=[] if options.operator_approval else broker_tools,
            include_partial_messages=options.preview_text,
            extra_args={"replay-user-messages": None},
            # The SDK emits --system-prompt= for None. The bare preset leaves the CLI prompt in place.
            system_prompt=system,
        )
    if approvals is not None:
        raise HarnessUnavailable("configuration", "Restricted Claude sessions do not support tool approvals")
    # Keep deny isolated. A permission callback is not a substitute for this tool restriction: tools
    # that Claude already allows never reach it. Only the native question/answer exchange is exposed.
    return ClaudeAgentOptions(
        cwd=options.workspace,
        model=options.model,
        session_id=None if resume else session_id,
        resume=session_id if resume else None,
        setting_sources=[],
        # dontAsk suppresses the question callback. Do not pre-allow AskUserQuestion or any other built-in.
        tools=[QUESTION_TOOL] if questions is not None else [],
        permission_mode="default" if questions is not None else "dontAsk",
        can_use_tool=questions.can_use_tool if questions is not None else None,
        strict_mcp_config=True,
        skills=[] if questions is not None else None,
        extra_args={"replay-user-messages": None},
        system_prompt=system,
        mcp_servers=mcp_servers,
        allowed_tools=broker_tools,
    )


def _catalog_text(value: object) -> str | None:
    if isinstance(value, str) and value.strip() and not any(category(char).startswith("C") for char in value):
        return value
    return None


def _parse_models(info: object) -> tuple[HarnessModel, ...]:
    rows = info.get("models") if isinstance(info, dict) else None
    if not isinstance(rows, list):
        return ()
    models: dict[str, HarnessModel] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        alias = _catalog_text(row.get("value"))
        if alias is None or ":" in alias or any(char.isspace() for char in alias) or alias in models:
            continue
        resolved = _catalog_text(row.get("resolvedModel"))
        display = _catalog_text(row.get("displayName"))
        if resolved is not None:
            effective = resolved.strip()
            label = effective if effective == alias else f"{effective} ({alias})"
        else:
            # displayName can also be a marketing name or a family; it is not an effective ID.
            label = f"{alias} (unresolved alias)"
            if display and display.strip() != alias:
                label = f"{display.strip()} ({alias}, unresolved alias)"
        models[alias] = HarnessModel(alias, label)
    return tuple(models.values())


async def _probe_server_info(workspace: Path) -> object:
    client = ClaudeSDKClient(
        options=ClaudeAgentOptions(
            cwd=workspace,
            setting_sources=[],
            tools=[],
            allowed_tools=[],
            permission_mode="dontAsk",
            strict_mcp_config=True,
            extra_args={"no-session-persistence": None},
            mcp_servers={},
        )
    )
    try:
        await client.connect()
        return await client.get_server_info()
    finally:
        await client.disconnect()


async def discover_models(workspace: Path) -> tuple[HarnessModel, ...]:
    """Read the initialization catalog; the host bounds this probe and handles fallback."""
    return _parse_models(await _probe_server_info(workspace))


def _clean_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or any(category(char).startswith("C") for char in text):
        return ""
    return text


def _command_name(value: object) -> str | None:
    text = _clean_text(value)
    if not text:
        return None
    name = text if text.startswith("/") else f"/{text}"
    if len(name) < 2 or any(char.isspace() for char in name):
        return None
    return name


def _parse_server_commands(info: object) -> tuple[HarnessCommand, ...]:
    if not isinstance(info, dict):
        return ()
    found: dict[str, HarnessCommand] = {}
    for key in ("commands", "slash_commands"):
        rows = info.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, str):
                name = _command_name(row)
                if name is not None:
                    found.setdefault(name, HarnessCommand(name))
            elif isinstance(row, dict):
                name = _command_name(row.get("name"))
                if name is None:
                    continue
                description = _clean_text(row.get("description"))
                hint = _clean_text(row.get("argumentHint"))
                found.setdefault(name, HarnessCommand(name, description, hint))
    return tuple(found.values())


def _parse_init_commands(data: Mapping[str, Any]) -> tuple[HarnessCommand, ...]:
    found: dict[str, HarnessCommand] = {}
    for key in ("slash_commands", "skills", "commands"):
        rows = data.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, str):
                name = _command_name(row)
                if name is not None:
                    found.setdefault(name, HarnessCommand(name))
            elif isinstance(row, dict):
                name = _command_name(row.get("name"))
                if name is not None:
                    found.setdefault(
                        name,
                        HarnessCommand(
                            name,
                            _clean_text(row.get("description")),
                            _clean_text(row.get("argumentHint")),
                        ),
                    )
    return tuple(found.values())


def _server_permission_mode(info: object) -> object:
    # Claude Code reports its live mode as current_permission_mode; accept the camelCase spelling
    # if a newer CLI renames it, while the canonical field always wins when present.
    if not isinstance(info, dict):
        return None
    if "current_permission_mode" in info:
        return info["current_permission_mode"]
    return info.get("currentPermissionMode")


async def discover_input(workspace: Path) -> HarnessInputCatalog:
    """Read Claude Code's built-in slash commands without loading workspace hooks or persisting a session."""
    return HarnessInputCatalog(commands=_parse_server_commands(await _probe_server_info(workspace)))


async def discover_catalog(workspace: Path) -> HarnessCatalog:
    """Read Claude Code's models and slash commands in a single tool-free probe."""
    info = await _probe_server_info(workspace)
    return HarnessCatalog(
        models=_parse_models(info),
        input=HarnessInputCatalog(commands=_parse_server_commands(info)),
    )


async def _prompt_message(prompt: Prompt, prompt_id: str) -> AsyncIterator[dict[str, Any]]:
    blocks: list[dict[str, object]] = [
        {"type": "image", "source": {"type": "base64", "media_type": image.media_type, "data": image.data}}
        for image in prompt.images
    ]
    if blocks:
        if prompt.text:
            blocks.append({"type": "text", "text": prompt.text})
        body: str | list[dict[str, object]] = blocks
    else:
        body = prompt.text
    yield {
        "type": "user",
        "uuid": prompt_id,
        "message": {
            "role": "user",
            "content": body,
        },
        "parent_tool_use_id": None,
    }


def _failure_kind(code: str | None, status: int | None) -> FailureKind:
    if code == "authentication_failed" or status == 401:
        return "authentication"
    if status == 403:
        return "permission"
    if code == "billing_error" or status == 402:
        return "quota"
    if code == "rate_limit" or status == 429:
        return "rate_limit"
    if code == "invalid_request" or status in (400, 404):
        return "configuration"
    if code == "server_error" or (status is not None and status >= 500):
        return "connection"
    return "unknown"


def _result_text(block: ToolResultBlock) -> str | None:
    # Keep only visible text, not vendor metadata or opaque content blocks.
    if not isinstance(block.content, list):
        return block.content
    texts = [item["text"] for item in block.content if item.get("type") == "text" and isinstance(item.get("text"), str)]
    return "\n".join(texts) if texts else None


def _tokens(usage: Mapping[str, Any] | None, key: str) -> int | None:
    value = usage.get(key) if isinstance(usage, Mapping) else None
    return value if type(value) is int and 0 <= value < 2**53 else None


def _positive_int(value: object) -> int | None:
    """Accept a positive SDK-reported count or millisecond clock, never zero or a bogus value."""
    return value if type(value) is int and 0 < value < 2**53 else None


def _cost_usd(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        amount = float(value)
        if math.isfinite(amount) and 0.0 <= amount < 1e9:
            return amount
    return None


def _subagent_status(raw: object) -> SubagentStatus:
    if raw == "failed" or raw == "stopped":
        return "failed"
    return "completed"


def _input(usage: dict[str, Any] | None) -> tuple[int | None, int | None]:
    # Anthropic's input_tokens excludes both cache reads and writes.
    fresh = _tokens(usage, "input_tokens")
    read = _tokens(usage, "cache_read_input_tokens")
    written = _tokens(usage, "cache_creation_input_tokens")
    if fresh is None or read is None or written is None:
        return None, None
    return fresh + read + written, read


class ClaudeConversation(Conversation):
    def __init__(
        self,
        client: ClaudeSDKClient,
        session_id: str,
        approvals: ClaudeApprovals | None = None,
        questions: ClaudeQuestions | None = None,
        *,
        preview_text: bool = False,
        available_commands: tuple[HarnessCommand, ...] = (),
    ) -> None:
        self.client = client
        self._preview_text = preview_text
        self._resume_handle = session_id
        self._approvals = approvals
        self._questions = questions
        self._available_commands = available_commands

    def _end_questions(self) -> None:
        if self._questions is not None:
            self._questions.end_turn()

    @property
    def resume_handle(self) -> str:
        return self._resume_handle

    @property
    def available_commands(self) -> tuple[HarnessCommand, ...]:
        return self._available_commands

    def _merge_commands(self, extra: tuple[HarnessCommand, ...]) -> None:
        if not extra:
            return
        merged = {command.name: command for command in self._available_commands}
        for command in extra:
            merged.setdefault(command.name, command)
        self._available_commands = tuple(merged.values())

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        code = None
        prompt_id = str(uuid4())
        model: str | None = None
        context: int | None = None
        bound = False
        unrelated = False
        # The first attributed frame may be raw or typed. Raw provenance gates only the preview;
        # it must not change the typed stream's history or telemetry decisions.
        preview_bound = False
        calls: set[str] = set()
        pending: set[str] = set()
        tasks: set[str] = set()
        pending_tasks: dict[str, list[SubagentActivity]] = {}
        pending_compactions: list[Compaction] = []
        if self._approvals is not None:
            self._approvals.turn = object()
        if self._questions is not None:
            self._questions.turn = object()
        preview = ClaudePreview() if self._preview_text else None
        try:
            await self.client.query(_prompt_message(prompt, prompt_id))
            async for event in self.client.receive_messages():
                if isinstance(event, StreamEvent):
                    if (
                        preview is None
                        or event.session_id != self._resume_handle
                        or event.parent_tool_use_id is not None
                    ):
                        continue
                    if event.user_message_uuid or event.user_message_uuids:
                        preview_bound = event.user_message_uuid == prompt_id or prompt_id in (
                            event.user_message_uuids or ()
                        )
                    update = preview.see(event.event, bound=preview_bound)
                    # Preserve the raw block framing even when attribution changes mid-block.
                    if not preview_bound and update is None:
                        update = preview.clear()
                    if update is not None:
                        yield update
                elif isinstance(event, (TaskStartedMessage, TaskProgressMessage, TaskNotificationMessage)):
                    if event.session_id != self._resume_handle:
                        continue
                    if isinstance(event, TaskStartedMessage):
                        activity = SubagentActivity(
                            agent_id=event.task_id,
                            name=_clean_text(event.task_type) or "subagent",
                            status="started",
                            detail=_clean_text(event.description),
                            call_id=event.tool_use_id,
                        )
                    elif isinstance(event, TaskProgressMessage):
                        parts = [p for p in (_clean_text(event.last_tool_name), _clean_text(event.description)) if p]
                        activity = SubagentActivity(
                            agent_id=event.task_id,
                            name="subagent",
                            status="progress",
                            detail=": ".join(parts),
                            call_id=event.tool_use_id,
                        )
                    else:
                        activity = SubagentActivity(
                            agent_id=event.task_id,
                            name="subagent",
                            status=_subagent_status(event.status),
                            detail=_clean_text(event.summary),
                            call_id=event.tool_use_id,
                        )
                    if event.tool_use_id is not None:
                        if event.tool_use_id in calls:
                            tasks.add(event.task_id)
                            yield activity
                        elif not unrelated and (event.tool_use_id in pending_tasks or len(pending_tasks) < 64):
                            # Buffer until the matching ToolUseBlock arrives in this turn's AssistantMessage;
                            # foreign tool_use_ids never enter `calls` and are discarded at turn end.
                            pending_tasks.setdefault(event.tool_use_id, []).append(activity)
                    elif isinstance(event, TaskStartedMessage):
                        if bound and not unrelated:
                            tasks.add(event.task_id)
                            yield activity
                    elif event.task_id in tasks:
                        yield activity
                elif isinstance(event, SystemMessage) and event.subtype == "init":
                    if event.data.get("session_id") == self._resume_handle:
                        if model is None:
                            model = _catalog_text(event.data.get("model"))
                        self._merge_commands(_parse_init_commands(event.data))
                elif isinstance(event, SystemMessage) and event.subtype == "compact_boundary":
                    if event.data.get("session_id") == self._resume_handle and not unrelated:
                        meta = event.data.get("compact_metadata")
                        before = _tokens(meta, "pre_tokens") if isinstance(meta, Mapping) else None
                        after = _tokens(meta, "post_tokens") if isinstance(meta, Mapping) else None
                        compaction = Compaction("Context compacted", tokens_before=before, tokens_after=after)
                        if bound:
                            yield compaction
                        else:
                            pending_compactions.append(compaction)
                elif isinstance(event, (AssistantMessage, UserMessage)):
                    assistant = isinstance(event, AssistantMessage)
                    if isinstance(event, AssistantMessage):
                        if event.session_id not in (None, self._resume_handle):
                            continue
                        if event.parent_tool_use_id is None and (event.user_message_uuid or event.user_message_uuids):
                            bound = event.user_message_uuid == prompt_id or prompt_id in (
                                event.user_message_uuids or ()
                            )
                            unrelated = not bound
                            preview_bound = bound
                            if not preview_bound and preview is not None and (update := preview.clear()) is not None:
                                yield update
                        if unrelated:
                            pending_compactions.clear()
                            pending_tasks.clear()
                            continue
                        if bound and pending_compactions:
                            for compaction in pending_compactions:
                                yield compaction
                            pending_compactions.clear()
                        code = event.error or code
                        if (
                            bound
                            and event.session_id == self._resume_handle
                            and event.parent_tool_use_id is None
                            and event.error is None
                            and event.message_id
                        ):
                            model = _catalog_text(event.model)
                            context = _input(event.usage)[0]
                            if self._preview_text and context is not None:
                                yield UsageUpdated(context_tokens=context)
                    if isinstance(event.content, str):
                        continue
                    for block in event.content:
                        visible: VisibleEvent
                        if assistant and isinstance(block, TextBlock):
                            visible = AssistantText(block.text)
                        elif assistant and isinstance(block, ThinkingBlock) and block.thinking.strip():
                            visible = ReasoningText(block.thinking)
                        elif assistant and isinstance(block, ToolUseBlock) and block.id not in calls:
                            calls.add(block.id)
                            pending.add(block.id)
                            visible = ToolCall(block.id, block.name.removeprefix("mcp__zettcode__"), block.input)
                        elif isinstance(block, ToolResultBlock) and block.tool_use_id in pending:
                            pending.remove(block.tool_use_id)
                            visible = ToolOutcome(block.tool_use_id, _result_text(block), bool(block.is_error))
                        else:
                            continue
                        if preview is not None:
                            preview.committed()
                        yield visible
                        if isinstance(visible, ToolCall):
                            for buffered in pending_tasks.pop(visible.call_id, ()):
                                tasks.add(buffered.agent_id)
                                yield buffered
                elif isinstance(event, ResultMessage):
                    if event.session_id != self._resume_handle:
                        raise HarnessUnavailable("connection", "Claude Code returned another conversation's result")
                    if preview is not None and (update := preview.reset()) is not None:
                        yield update
                    prompt_ids = set(event.user_message_uuids or ())
                    if event.user_message_uuid is not None:
                        prompt_ids.add(event.user_message_uuid)
                    matches = prompt_id in prompt_ids
                    injected = bool(event.origin and event.origin.get("kind") != "human")
                    if not matches and (prompt_ids or injected):
                        bound = unrelated = preview_bound = False
                        pending_compactions.clear()
                        pending_tasks.clear()
                        continue
                    for compaction in pending_compactions:
                        yield compaction
                    pending_compactions.clear()
                    self._end_questions()
                    if self._approvals is not None:
                        self._approvals.end_turn()
                    interrupted = event.terminal_reason in ("aborted_streaming", "aborted_tools")
                    if event.is_error and not interrupted:
                        fallback = (
                            f"Claude Code API error (HTTP {event.api_error_status})"
                            if event.api_error_status is not None
                            else "Claude Code reported an error"
                        )
                        detail = (
                            event.result
                            or "; ".join(event.errors or ())
                            or code
                            or (event.subtype if event.subtype != "success" else fallback)
                        )
                        kind = _failure_kind(code, event.api_error_status)
                        # An error result does not prove the CLI exited. A refused tool or permission
                        # stays turn-scoped; only an API or transport failure makes the connection unsafe
                        # to reuse. The next query re-raises a dead CLI's stream error as a connection loss.
                        yield TurnEnd(
                            error=detail,
                            error_kind=kind,
                            conversation_closed=event.api_error_status is not None or kind == "connection",
                            stop_reason=_catalog_text(event.stop_reason) or _catalog_text(event.terminal_reason),
                        )
                    else:
                        telemetry = None
                        if not interrupted and matches:
                            # Result usage covers the whole vendor turn, including work before an injected turn
                            # absorbed our prompt or work for another merged prompt.
                            usage = event.usage if not injected and prompt_ids == {prompt_id} else None
                            sent, read = _input(usage)
                            # model_usage carries cross-turn spend, possibly including subagents. Only use
                            # its window for the exact model of this turn's last bound assistant reading.
                            usage_by_model = event.model_usage or {}
                            row = usage_by_model.get(model) if model is not None else None
                            # duration_api_ms is the CLI's cost ledger: API-call time accumulated across the whole
                            # vendor conversation (including retries and subagent requests), restored when a session
                            # resumes, so it is a running total and never this turn's window. The host pairs only its
                            # positive increase over the persisted baseline with this turn's output. duration_ms is
                            # the turn's wall clock, which includes tool execution and is never used here. num_turns
                            # counts this turn's main-loop model round-trips; both describe only the exact turn usage
                            # block above: a merged or injected result also covers other prompts' calls and time.
                            api_ms = _positive_int(event.duration_api_ms)
                            turn_calls = _positive_int(event.num_turns) if usage is not None else None
                            cache_created = _tokens(usage, "cache_creation_input_tokens")
                            # total_cost_usd is the CLI's running session cost ledger (like duration_api_ms),
                            # not a per-turn delta; report it in cost_total_usd so ExternalUsage tracks deltas.
                            cost_total = _cost_usd(event.total_cost_usd)
                            telemetry = TurnTelemetry(
                                model=model,
                                context_tokens=context,
                                context_window=_tokens(row, "contextWindow") if context is not None else None,
                                input_tokens=sent,
                                cached_input_tokens=read,
                                output_tokens=_tokens(usage, "output_tokens"),
                                requests=turn_calls,
                                generation_total_seconds=api_ms / 1000 if api_ms is not None else None,
                                cache_creation_input_tokens=cache_created,
                                cost_total_usd=cost_total,
                            )
                        stop_reason = _catalog_text(event.stop_reason) or _catalog_text(event.terminal_reason)
                        yield TurnEnd(
                            event.result,
                            interrupted=interrupted,
                            telemetry=telemetry,
                            stop_reason=stop_reason,
                        )
                    return
        except ClaudeSDKError as error:
            raise HarnessUnavailable(
                "connection", "Claude Code lost its connection before completing the turn"
            ) from error
        finally:
            self._end_questions()
            if self._approvals is not None:
                self._approvals.end_turn()
        raise HarnessUnavailable("connection", "Claude Code closed its stream without a result")

    async def interrupt(self) -> None:
        # An interrupt racing a pending review must not send a stale allow to Claude.
        if self._approvals is not None:
            self._approvals.end_turn()
        self._end_questions()
        await self.client.interrupt()


class ClaudeHarness(Harness):
    id = CLAUDE_CODE.id
    title = CLAUDE_CODE.title
    capabilities = CLAUDE_CODE.capabilities

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        if options.effort is not None:
            raise HarnessUnavailable(
                "configuration", "Claude Code cannot confirm effort without changing model context"
            )
        # Pre-adapter daemon records used the host UUID on the Claude side, too. Claude also does not
        # create a transcript for a daemon that was opened and stopped without sending a prompt.
        session_id = options.resume_handle if options.resume_handle is not None else options.session_id
        if str(UUID(session_id)) != session_id:
            raise ValueError("Claude Code resume needs the daemon's exact UUID")
        resume = options.resuming and get_session_info(session_id, directory=str(options.workspace)) is not None
        if options.resuming and options.has_turns and not resume:
            raise RuntimeError("Claude Code's transcript is missing; the ZettCode copy of the history is intact")
        approvals = (
            ClaudeApprovals(
                options.session_id,
                options.workspace,
                options.request_approval,
                operator=options.hosted_approval,
                auto=options.operator_approval,
            )
            if options.request_approval is not None
            else None
        )
        questions = (
            ClaudeQuestions(options.session_id, options.request_question)
            if options.request_question is not None
            else None
        )
        # Keep connect and disconnect in the caller's task, including failed startup.
        async with AsyncExitStack() as stack:
            try:
                client = ClaudeSDKClient(
                    options=_options(
                        options, session_id=session_id, resume=resume, approvals=approvals, questions=questions
                    )
                )
                stack.push_async_callback(client.disconnect)
                if approvals is not None:
                    stack.callback(approvals.end_turn)
                if questions is not None:
                    stack.callback(questions.end_turn)
                await asyncio.wait_for(client.connect(), CLAUDE_CODE.startup_timeout)
                info: object = None
                if options.operator_approval:
                    info = await asyncio.wait_for(client.get_server_info(), CLAUDE_CODE.startup_timeout)
                    if _server_permission_mode(info) != "auto":
                        raise HarnessUnavailable(
                            "configuration",
                            "Claude Code did not confirm Auto mode; use --permission deny or check Claude Code's Auto availability",
                        )
                elif options.vendor_managed_tools:
                    get_info = getattr(client, "get_server_info", None)
                    if callable(get_info):
                        info = await asyncio.wait_for(get_info(), CLAUDE_CODE.startup_timeout)
                available_commands = _parse_server_commands(info) if options.vendor_managed_tools else ()
            except asyncio.TimeoutError as error:
                raise HarnessUnavailable("connection", "Timed out starting Claude Code") from error
            except (CLINotFoundError, FileNotFoundError) as error:
                raise HarnessUnavailable(
                    "unavailable", "Claude Code executable not found; reinstall the adapter or install Claude Code"
                ) from error
            except PermissionError as error:
                raise HarnessUnavailable("permission", "Permission denied starting Claude Code") from error
            except ResultError as error:
                raise HarnessUnavailable(
                    _failure_kind(None, error.api_error_status), f"Could not start Claude Code: {error}"
                ) from error
            except (ClaudeSDKError, OSError) as error:
                raise HarnessUnavailable("connection", f"Could not start Claude Code: {error}") from error
            yield ClaudeConversation(
                client,
                session_id,
                approvals,
                questions,
                preview_text=options.preview_text,
                available_commands=available_commands,
            )
