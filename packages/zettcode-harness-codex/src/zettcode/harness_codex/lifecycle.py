"""Codex lifecycle adapter for explicit read-only, deny-escalation use."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from os import environ
from os import name as os_name
from pathlib import Path
from re import fullmatch
from typing import TypeVar

from openai_codex import CodexConfig, CodexError, CodexRpcError
from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    CodexErrorInfoValue,
    CommandExecutionStatus,
    CommandExecutionThreadItem,
    ConfigReadResponse,
    ConfigRequirementsReadResponse,
    ModelReroutedNotification,
    ThreadResumeResponse,
    ThreadStartResponse,
    ThreadTokenUsage,
    ThreadTokenUsageUpdatedNotification,
    TokenUsageBreakdown,
    TurnStartResponse,
)
from openai_codex.models import (
    AgentMessageDeltaNotification,
    ErrorNotification,
    ItemCompletedNotification,
    ItemStartedNotification,
)
from openai_codex.types import JsonObject, TurnCompletedNotification, TurnStatus
from pydantic import ValidationError

from zettcode.harness import (
    AssistantText,
    Conversation,
    EffortOption,
    EffortOptions,
    Harness,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    ToolCall,
    ToolOutcome,
    TurnEnd,
    TurnEvent,
    TurnTelemetry,
)

from . import _model_pages
from ._client import DenyClient
from ._tools import NATIVE_CALL_PREFIX, TurnTools, tool_specs
from .catalog import CODEX

# Ordinary sandboxed shell/read tools are still available. These settings suppress other integrations;
# they do not make the vendor process a tool-free or workspace-confined runtime.
_CONFIG = (
    'approval_policy="never"',
    'approvals_reviewer="user"',
    'sandbox_mode="read-only"',
    'web_search="disabled"',
    "features.hooks=false",
    "features.plugins=false",
    "features.apps=false",
    "features.browser_use=false",
    "features.computer_use=false",
    "features.multi_agent=false",
    "features.multi_agent_v2=false",
    "features.remote_plugin=false",
    "features.skill_mcp_dependency_install=false",
    "features.agent_message_board_mcp=false",
    "orchestrator.mcp.enabled=false",
)
_DISABLED_FEATURES = tuple(
    setting.split(".", 1)[1].split("=", 1)[0] for setting in _CONFIG if setting.startswith("features.")
)
_EXECUTOR_OVERRIDES = (
    "CODEX_EXEC_SERVER_URL",
    "CODEX_EXEC_SERVER_URLS",
    "CODEX_EXEC_SERVER_NOISE_REGISTRY_URL",
    "CODEX_EXEC_SERVER_NOISE_ENVIRONMENT_ID",
    "CODEX_EXEC_SERVER_NOISE_AUTH_TOKEN",
)
_T = TypeVar("_T")


def _require_local_executor(workspace: Path) -> None:
    # Executor-local MCP discovery is not covered by config/read. Use only Codex's built-in
    # local executor, not one configured separately through the environment registry.
    codex_home = environ.get("CODEX_HOME")
    if codex_home and codex_home.startswith("~"):
        raise HarnessUnavailable("configuration", "Use an expanded path for CODEX_HOME with this Codex adapter")
    if not codex_home and os_name == "posix" and "HOME" in environ and not Path(environ["HOME"]).is_absolute():
        raise HarnessUnavailable("configuration", "Set an absolute HOME or explicit CODEX_HOME for this adapter")
    try:
        # Rust's env::var ignores non-UTF-8 CODEX_HOME, unlike Python's surrogate-escaped environment.
        if codex_home:
            codex_home.encode("utf-8")
        home = workspace / codex_home if codex_home else Path.home() / ".codex"
        (home / "environments.toml").lstat()
    except FileNotFoundError:
        if not any(key in environ for key in _EXECUTOR_OVERRIDES):
            return
    except (OSError, RuntimeError, UnicodeError) as error:
        raise HarnessUnavailable("configuration", "Could not verify the Codex local executor") from error
    raise HarnessUnavailable("configuration", "This Codex adapter requires the built-in local executor")


def _check_managed_features(client: DenyClient) -> None:
    response = client.request("configRequirements/read", None, response_model=ConfigRequirementsReadResponse)
    if "requirements" not in response.model_fields_set:
        raise HarnessUnavailable("permission", "Codex did not report its managed requirements")
    required = response.requirements
    # Most feature values returned by config/read are raw config; managed policy can pin their
    # runtime values separately. Include the 0.174.0 legacy aliases for the disabled features.
    restricted = (*_DISABLED_FEATURES, "connectors", "collab", "codex_hooks")
    pins = required.feature_requirements if required else None
    if pins and any(key in pins and pins[key] is not False for key in restricted):
        raise HarnessUnavailable("permission", "Codex has managed feature requirements incompatible with this adapter")


def _read_restrictions(client: DenyClient, cwd: Path | None) -> dict[str, tuple[bool, str]]:
    config = client.request(
        "config/read", {"cwd": str(cwd)} if cwd is not None else {}, response_model=ConfigReadResponse
    ).config
    extra = config.model_extra or {}
    features = extra.get("features")
    orchestrator = extra.get("orchestrator")
    mcp = orchestrator.get("mcp") if isinstance(orchestrator, dict) else None
    if (
        getattr(config.web_search, "value", None) != "disabled"
        or not isinstance(features, dict)
        or any(features.get(feature) is not False for feature in _DISABLED_FEATURES)
        or not isinstance(mcp, dict)
        or mcp.get("enabled") is not False
    ):
        raise HarnessUnavailable("permission", "Codex did not confirm the required integration restrictions")

    # In 0.174.0 this is a serialized ConfigToml map. Missing evidence is not an empty map.
    servers = extra.get("mcp_servers")
    if not isinstance(servers, dict):
        raise HarnessUnavailable("permission", "Codex did not report its MCP server configuration")
    output: dict[str, tuple[bool, str]] = {}
    for name, entry in servers.items():
        if (
            not isinstance(name, str)
            or fullmatch(r"[A-Za-z0-9_:@/.-]+", name) is None
            or not isinstance(entry, dict)
            or type(entry.get("enabled")) is not bool
            or ("command" in entry) == ("url" in entry)
        ):
            raise HarnessUnavailable("permission", "Codex reported an unsupported MCP server configuration")
        output[name] = (entry["enabled"], "command" if "command" in entry else "url")
    return output


def _disabled_servers(workspace: dict[str, tuple[bool, str]], global_: dict[str, tuple[bool, str]]) -> str:
    # Use quoted TOML keys, not Codex's dotted CLI key syntax, so names with dots stay literal.
    # Project-only entries need a transport placeholder for the App Server's initial, projectless
    # config load. Keep its transport kind so the same override can merge with the project layer.
    entries = []
    for name, (_, transport) in sorted((global_ | workspace).items()):
        placeholder = ""
        if name not in global_:
            placeholder = ',command=""' if transport == "command" else ',url="http://127.0.0.1:1"'
        entries.append(f'"{name}"={{enabled=false{placeholder}}}')
    return "mcp_servers={" + ",".join(entries) + "}"


async def _finish(task: asyncio.Task[_T]) -> _T:
    # A second cancellation must not leave the worker starting or closing a child in the background.
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break  # Retrieve the worker's result after giving caller cancellation priority.
    if cancelled:
        if not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    return task.result()


class _CommandEvents:
    """Project native command items for one turn without acting on the command."""

    def __init__(self) -> None:
        self._seen: dict[str, bool] = {}  # item ID -> outcome already emitted

    def observe(self, item: CommandExecutionThreadItem, *, started: bool = False) -> tuple[ToolCall | ToolOutcome, ...]:
        events: list[ToolCall | ToolOutcome] = []
        call_id = NATIVE_CALL_PREFIX + item.id
        if item.id not in self._seen:
            self._seen[item.id] = False
            events.append(ToolCall(call_id, item.type, {"command": item.command, "cwd": item.cwd.root}))
        if not started and not self._seen[item.id] and item.status is not CommandExecutionStatus.in_progress:
            self._seen[item.id] = True
            error = item.status is not CommandExecutionStatus.completed or item.exit_code not in (None, 0)
            output = item.aggregated_output
            if output is None and error:
                status = f"Codex command {item.status.value}"
                exit_status = f" (exit code {item.exit_code})" if item.exit_code is not None else ""
                output = f"{status}{exit_status}."
            events.append(ToolOutcome(call_id, output, error))
        return tuple(events)


def _accounted(usage: ThreadTokenUsage) -> bool:
    return usage.total.total_tokens == usage.total.input_tokens + usage.total.output_tokens


def _turn_telemetry(usage: ThreadTokenUsage | None, model: str, effort: str | None, *, fresh: bool) -> TurnTelemetry:
    if usage is None:
        return TurnTelemetry(model=model, effort=effort)
    last, total = usage.last, usage.total
    # Codex uses last.totalTokens for context, including when the server recomputes
    # occupancy after compaction. Totals are a separate snapshot, not turn increments.
    # On overflow Codex can replace both totals with synthetic markers. The last
    # total is then a difference from prior thread spend, not context occupancy.
    has_totals = _accounted(usage)
    return TurnTelemetry(
        model=model,
        effort=effort,
        context_tokens=last.total_tokens if has_totals and fresh else None,
        context_window=usage.model_context_window if has_totals and fresh else None,
        input_tokens=total.input_tokens if has_totals else None,
        cached_input_tokens=total.cached_input_tokens if has_totals else None,
        output_tokens=total.output_tokens if has_totals else None,
        thread_totals=True,
    )


class _Conversation(Conversation):
    def __init__(
        self,
        client: DenyClient,
        thread_id: str,
        workspace: Path,
        model: str,
        effort: str | None,
        *,
        requested_effort: str | None,
        resumed: bool,
    ) -> None:
        self._client = client
        # A fresh thread has no spend. On resume, the first notification may replay older occupancy
        # under the current turn ID; use it as a baseline, not proof of a fresh model response.
        self._usage_baseline: tuple[int, TokenUsageBreakdown] | None = (
            None
            if resumed
            else (
                0,
                TokenUsageBreakdown(
                    input_tokens=0, cached_input_tokens=0, output_tokens=0, reasoning_output_tokens=0, total_tokens=0
                ),
            )
        )
        self._thread_id = thread_id
        self._workspace = workspace
        self._model = model
        self._effort = effort
        self._requested_effort = requested_effort
        self._starting: asyncio.Task[TurnStartResponse] | None = None
        self._interrupting: asyncio.Task[None] | None = None
        self._active = False
        self._finished = False
        self._closed = False

    @property
    def resume_handle(self) -> str:
        return self._thread_id

    @property
    def confirmed_model(self) -> str:
        return self._model

    @property
    def confirmed_effort(self) -> str | None:
        return self._effort

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        if self._closed:
            raise HarnessUnavailable("connection", "This Codex conversation is closed")
        if self._active or (self._interrupting is not None and not self._interrupting.done()):
            raise HarnessUnavailable("connection", "The previous Codex turn is still active")
        if prompt.images:
            raise HarnessUnavailable("configuration", "This Codex adapter supports text prompts only")
        params: JsonObject = {
            "cwd": str(self._workspace),
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
        }
        if self._requested_effort is not None:
            params["effort"] = self._requested_effort
        self._active = True
        self._finished = False
        self._interrupting = None
        turn_id = None
        seen_items: set[str] = set()
        commands = _CommandEvents()
        visible: list[str] = []
        failed = False
        overflow = False
        baseline = self._usage_baseline
        model, effort = self._model, self._effort
        usage = None
        self._client.expect_turn()
        self._starting = asyncio.create_task(
            asyncio.to_thread(self._client.turn_start, self._thread_id, prompt.text, params)
        )
        try:
            started = await asyncio.wait_for(asyncio.shield(self._starting), CODEX.startup_timeout)
            turn_id = started.turn.id
            self._client.confirm_turn(turn_id)
            while True:
                event = await asyncio.to_thread(self._client.next_turn_notification, turn_id)
                if self._client.protocol_error.is_set():
                    raise HarnessUnavailable("connection", "Codex sent an unsupported or invalid message")
                for tool_event in self._client.tool_events():
                    yield tool_event
                payload = event.payload
                if isinstance(payload, ThreadTokenUsageUpdatedNotification):
                    if (payload.thread_id, payload.turn_id) == (self._thread_id, turn_id):
                        usage = payload.token_usage
                        if baseline is None and _accounted(usage):
                            baseline = (usage.total.total_tokens, usage.last)
                elif isinstance(payload, ModelReroutedNotification):
                    if (payload.thread_id, payload.turn_id) == (self._thread_id, turn_id):
                        model, effort = payload.to_model, None
                        usage = None  # The previous window and context belonged to the previous model.
                elif event.method == "item/agentMessage/delta":
                    if (
                        not isinstance(payload, AgentMessageDeltaNotification)
                        or payload.thread_id != self._thread_id
                        or payload.turn_id != turn_id
                    ):
                        raise HarnessUnavailable("connection", "Codex returned text for another turn")
                    if payload.delta:
                        seen_items.add(payload.item_id)
                        visible.append(payload.delta)
                        yield AssistantText(payload.delta)
                elif isinstance(payload, (ItemStartedNotification, ItemCompletedNotification)):
                    item = payload.item.root
                    if isinstance(item, CommandExecutionThreadItem):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a command item for another turn")
                        for command_event in commands.observe(
                            item, started=isinstance(payload, ItemStartedNotification)
                        ):
                            yield command_event
                    elif isinstance(payload, ItemCompletedNotification) and isinstance(item, AgentMessageThreadItem):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a completed item for another turn")
                        if item.id not in seen_items and item.text:
                            seen_items.add(item.id)
                            visible.append(item.text)
                            yield AssistantText(item.text)
                elif event.method == "error":
                    if not isinstance(payload, ErrorNotification) or (payload.thread_id, payload.turn_id) != (
                        self._thread_id,
                        turn_id,
                    ):
                        raise HarnessUnavailable("connection", "Codex returned an invalid error event")
                    failed |= not payload.will_retry
                    info = payload.error.codex_error_info
                    overflow |= info is not None and info.root == CodexErrorInfoValue.context_window_exceeded
                elif event.method == "turn/completed":
                    if (
                        not isinstance(payload, TurnCompletedNotification)
                        or payload.thread_id != self._thread_id
                        or payload.turn.id != turn_id
                        or payload.turn.status not in (TurnStatus.completed, TurnStatus.interrupted, TurnStatus.failed)
                    ):
                        raise HarnessUnavailable("connection", "Codex returned an invalid terminal event")
                    self._finished = True
                    interrupted = payload.turn.status == TurnStatus.interrupted
                    error = payload.turn.error
                    info = error.codex_error_info if error is not None else None
                    overflow |= info is not None and info.root == CodexErrorInfoValue.context_window_exceeded
                    invalidated = overflow or (usage is not None and not _accounted(usage))
                    fresh = False
                    if invalidated:
                        self._usage_baseline = None
                    elif usage is not None:
                        # Failed resamples can advance spending while preserving the previous occupancy.
                        total = usage.total.total_tokens
                        fresh = baseline is not None and total > baseline[0] and usage.last != baseline[1]
                        self._usage_baseline = (total, usage.last)
                    invalidation = TurnTelemetry(thread_totals=True) if invalidated else None
                    failed = not interrupted and (
                        failed or payload.turn.status == TurnStatus.failed or error is not None
                    )
                    for thread_item in payload.turn.items:
                        item = thread_item.root
                        if isinstance(item, CommandExecutionThreadItem):
                            for command_event in commands.observe(item):
                                yield command_event
                        elif (
                            not failed
                            and isinstance(item, AgentMessageThreadItem)
                            and item.id not in seen_items
                            and item.text
                        ):
                            seen_items.add(item.id)
                            visible.append(item.text)
                            yield AssistantText(item.text)
                    if failed:
                        self._closed = True
                        yield TurnEnd(
                            error="Codex reported a failed turn",
                            error_kind="unknown",
                            conversation_closed=True,
                            telemetry=invalidation,
                        )
                    else:
                        if self._client.protocol_error.is_set():
                            raise HarnessUnavailable("connection", "Codex sent an unsupported or invalid message")
                        telemetry = invalidation
                        if telemetry is None and not interrupted:
                            # The usage message names no model, and the window can come from turn-start settings.
                            telemetry = _turn_telemetry(usage, model, effort, fresh=fresh and model == self._model)
                        yield TurnEnd(text="".join(visible) or None, interrupted=interrupted, telemetry=telemetry)
                    return
        except (CodexError, OSError, ValidationError) as error:
            raise HarnessUnavailable("connection", "Codex lost its stream before completing the turn") from error
        finally:
            self._client.revoke_tools()
            self._active = False
            if not self._finished:
                self._closed = True
            if turn_id is not None:
                self._client.unregister_turn_notifications(turn_id)
            # A cancelled caller waiting for turn/start leaves the worker to finish when open() closes.
            if self._finished:
                self._starting = None

    async def interrupt(self) -> None:
        if self._finished or self._closed or self._starting is None:
            return
        if self._interrupting is None:
            self._client.revoke_tools()
            self._interrupting = asyncio.create_task(self._interrupt(self._starting))
        await asyncio.shield(self._interrupting)

    async def _interrupt(self, starting: asyncio.Task[TurnStartResponse]) -> None:
        try:
            turn_id = (await asyncio.shield(starting)).turn.id
            if not self._finished and not self._closed:
                await asyncio.to_thread(self._client.turn_interrupt, self._thread_id, turn_id)
        except (CodexError, OSError, ValidationError) as error:
            self._closed = True
            raise HarnessUnavailable("connection", "Codex did not acknowledge the interrupt") from error

    def _stop(self) -> None:
        self._closed = True
        for task in (self._starting, self._interrupting):
            if task is not None:
                task.add_done_callback(_retrieve_exception)


def _retrieve_exception(task: asyncio.Future[_T]) -> None:
    if not task.cancelled():
        task.exception()


class CodexHarness(Harness):
    """Open a Codex conversation with vendor-managed read-only tools and no escalation."""

    id = CODEX.id
    title = CODEX.title
    capabilities = CODEX.capabilities

    def _client(self, workspace: Path, mcp_override: str = "mcp_servers={}") -> DenyClient:
        overrides = (*_CONFIG, mcp_override)
        return DenyClient(CodexConfig(cwd=str(workspace), config_overrides=overrides, experimental_api=False))

    def _runtime_client(self, workspace: Path, override: str, messaging: bool) -> DenyClient:
        client = self._client(workspace, override)
        if messaging:
            client.config = replace(client.config, experimental_api=True)
        return client

    @asynccontextmanager
    async def _connection(self, client: DenyClient) -> AsyncIterator[DenyClient]:
        starting = asyncio.create_task(asyncio.to_thread(client.start))
        closing: asyncio.Task[None] | None = None
        loop = asyncio.get_running_loop()

        async def close() -> None:
            if not starting.done():
                try:
                    await asyncio.shield(starting)
                except Exception:
                    pass  # A failed start can still have launched the subprocess.
            await asyncio.to_thread(client.close)

        def begin_close() -> asyncio.Task[None]:
            nonlocal closing
            if closing is None:
                closing = asyncio.create_task(close())
            return closing

        def on_protocol_error() -> None:
            loop.call_soon_threadsafe(begin_close)

        client.on_protocol_error = on_protocol_error
        try:
            await _finish(starting)
            await asyncio.to_thread(client.initialize)
            yield client
        finally:
            await _finish(begin_close())
            client.on_protocol_error = None

    @asynccontextmanager
    async def _restricted_client(self, workspace: Path, *, messaging: bool = False) -> AsyncIterator[DenyClient]:
        # A separate threadless probe is needed because {} merges with lower layers. The runtime
        # reloads config on thread/start and thread/resume. Explicit flags prevent re-enabling known
        # servers in ordinary layers, but this is not isolation against concurrent config edits.
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(
                self._connection(self._runtime_client(workspace, "mcp_servers={}", messaging))
            )
            global_servers = await asyncio.to_thread(_read_restrictions, client, None)
            workspace_servers = await asyncio.to_thread(_read_restrictions, client, workspace)
            if global_servers or workspace_servers:
                override = _disabled_servers(workspace_servers, global_servers)
                await stack.aclose()
                client = await stack.enter_async_context(
                    self._connection(self._runtime_client(workspace, override, messaging))
                )
                names = global_servers.keys() | workspace_servers.keys()
                for cwd in (None, workspace):
                    checked = await asyncio.to_thread(_read_restrictions, client, cwd)
                    if checked.keys() - names or any(enabled for enabled, _ in checked.values()):
                        raise HarnessUnavailable("permission", "Codex did not confirm that MCP servers are disabled")
            await asyncio.to_thread(_check_managed_features, client)
            yield client

    @staticmethod
    async def _efforts(client: DenyClient, model: str, provider: str | None) -> EffortOptions:
        rows = [row for row in await _model_pages(client, provider) if not row.hidden and row.id == model]
        if len(rows) != 1 or rows[0].model != model:
            return EffortOptions()
        return EffortOptions(
            tuple(
                EffortOption(level.reasoning_effort.value, " ".join(level.description.split()))
                for level in rows[0].supported_reasoning_efforts
            )
        )

    @staticmethod
    def _require_effort(options: OpenOptions, levels: EffortOptions) -> None:
        if options.effort is not None and all(option.id != options.effort for option in levels.options):
            raise HarnessUnavailable(
                "configuration", f"Codex does not offer reasoning effort {options.effort!r} for {options.model}"
            )

    async def effort_options(self, options: OpenOptions) -> EffortOptions:
        if options.model is None:
            raise HarnessUnavailable("configuration", "Choose an explicit Codex model to set reasoning effort")
        # With a handle, use an exact fresh-process thread/resume. Without one, use an ephemeral
        # thread for acknowledgement, never a durable throwaway thread or a synthetic prompt.
        async with self._open(options, probe=True) as (_, levels):
            return levels

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        async with self._open(options, probe=False) as (conversation, _):
            assert conversation is not None
            yield conversation

    @asynccontextmanager
    async def _open(
        self, options: OpenOptions, *, probe: bool
    ) -> AsyncIterator[tuple[_Conversation | None, EffortOptions]]:
        if not options.vendor_managed_tools:
            raise HarnessUnavailable("configuration", "Codex read-only still requires opt-in to vendor-managed tools")
        if options.request_approval is not None or options.operator_approval or options.request_question is not None:
            raise HarnessUnavailable("configuration", "This Codex adapter does not support interactive host requests")
        specs = tool_specs(options.tools)
        if options.resuming or options.has_turns or options.resume_handle is not None:
            if not options.resume_handle or not options.resume_handle.strip():
                raise HarnessUnavailable("configuration", "No Codex resume handle; refusing to create a replacement")
            handle = options.resume_handle
        else:
            handle = None
        workspace = options.workspace.resolve()
        _require_local_executor(workspace)
        params: JsonObject = {
            "cwd": str(workspace),
            "approvalPolicy": "never",
            "approvalsReviewer": "user",
            "sandbox": "read-only",
        }
        if options.model is not None:
            params["model"] = options.model
        if options.instructions is not None:
            params["developerInstructions"] = options.instructions
        if options.effort is not None and options.model is None:
            raise HarnessUnavailable("configuration", "Choose an explicit Codex model to set reasoning effort")
        if probe and handle is None:
            params["ephemeral"] = True
        async with AsyncExitStack() as stack:

            async def open_thread() -> tuple[
                DenyClient, ThreadStartResponse | ThreadResumeResponse | None, EffortOptions
            ]:
                client = await stack.enter_async_context(self._restricted_client(workspace, messaging=bool(specs)))
                levels = EffortOptions()
                if options.model is not None and handle is None and (probe or options.effort is not None):
                    config_params: JsonObject = {"cwd": str(workspace)}
                    config = await asyncio.to_thread(
                        client.request, "config/read", config_params, response_model=ConfigReadResponse
                    )
                    levels = await self._efforts(client, options.model, config.config.model_provider)
                    self._require_effort(options, levels)
                if probe and handle is None and options.effort is None:
                    return client, None, levels
                if options.effort is not None:
                    params["config"] = {"model_reasoning_effort": options.effort}
                opened: ThreadStartResponse | ThreadResumeResponse
                if handle is None:
                    if specs:
                        params["dynamicTools"] = specs
                    opened = await asyncio.to_thread(client.thread_start, params)
                else:
                    # 0.174.0 restores dynamic definitions from the rollout; resume cannot register new ones.
                    opened = await asyncio.to_thread(client.thread_resume, handle, params)
                if options.model is not None and (probe or options.effort is not None):
                    if not opened.model_provider or opened.thread.model_provider != opened.model_provider:
                        raise HarnessUnavailable("configuration", "Codex did not confirm the selected model provider")
                    levels = await self._efforts(client, options.model, opened.model_provider)
                    self._require_effort(options, levels)
                return client, opened, levels

            try:
                client, opened, levels = await asyncio.wait_for(open_thread(), CODEX.startup_timeout - 5)
            except asyncio.TimeoutError as error:
                raise HarnessUnavailable("connection", "Codex App Server did not open a thread in time") from error
            except CodexRpcError as error:
                message = (
                    "Codex could not open a thread" if handle is None else "Codex could not resume the saved thread"
                )
                raise HarnessUnavailable("configuration", message) from error
            except (CodexError, OSError, ValidationError) as error:
                raise HarnessUnavailable("connection", "Could not open the Codex App Server connection") from error
            if opened is None:
                yield None, levels
                return
            sandbox = opened.sandbox.root
            if (
                getattr(opened.approval_policy.root, "value", None) != "never"
                or opened.approvals_reviewer.value != "user"
                or sandbox.type != "readOnly"
                or sandbox.network_access is not False
            ):
                raise HarnessUnavailable("permission", "Codex did not confirm read-only, deny-escalation policy")
            thread = opened.thread
            if (
                not thread.id
                or (handle is not None and thread.id != handle)
                or Path(opened.cwd.root).resolve() != workspace
                or Path(thread.cwd.root).resolve() != workspace
                or thread.status.root.type != "idle"
            ):
                raise HarnessUnavailable("connection", "Codex did not return the expected idle thread and workspace")
            if client.protocol_error.is_set():
                raise HarnessUnavailable("connection", "Codex sent an unsupported or invalid message")
            if probe and handle is None and thread.ephemeral is not True:
                raise HarnessUnavailable("connection", "Codex did not confirm that the effort probe was ephemeral")
            if (probe or options.effort is not None) and opened.model != options.model:
                raise HarnessUnavailable("configuration", "Codex did not confirm the selected model")
            effective = opened.reasoning_effort.value if opened.reasoning_effort is not None else None
            if options.effort is not None and effective != options.effort:
                raise HarnessUnavailable("configuration", f"Codex did not confirm reasoning effort {options.effort!r}")
            if probe:
                current = effective if any(option.id == effective for option in levels.options) else None
                yield None, EffortOptions(levels.options, current)
                return
            client.thread_id = thread.id
            if specs:
                client.turn_tools = TurnTools(options.tools, asyncio.get_running_loop())
            conversation = _Conversation(
                client,
                thread.id,
                workspace,
                opened.model,
                effective,
                requested_effort=options.effort,
                resumed=handle is not None,
            )
            try:
                yield conversation, levels
            finally:
                conversation._stop()
