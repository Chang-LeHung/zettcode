"""Restricted native Codex conversations through the pinned App Server."""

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
    ConfigReadResponse,
    ConfigRequirementsReadResponse,
    ProjectConfigLayerSource,
    SystemConfigLayerSource,
    ThreadResumeResponse,
    ThreadStartResponse,
    TurnStartResponse,
    UserConfigLayerSource,
    WorkspaceWriteSandboxPolicy,
)
from openai_codex.models import AgentMessageDeltaNotification, ErrorNotification, ItemCompletedNotification
from openai_codex.types import JsonObject, TurnCompletedNotification, TurnStatus
from pydantic import ValidationError

from zettcode.harness import (
    AssistantText,
    Conversation,
    Harness,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    TurnEnd,
    TurnEvent,
)

from ._client import DenyClient
from ._tools import TurnTools, tool_specs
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
    "features.default_mode_request_user_input=false",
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


def _reject_inherited_rules(response: ConfigReadResponse) -> None:
    # In 0.174.0 an enabled user, system or project layer loads .rules from its config folder.
    # A pre-existing allow rule can bypass on-request entirely. Never parse or edit those rules.
    if response.layers is None:
        raise HarnessUnavailable("permission", "Codex did not report the configuration layers needed to check rules")
    types: set[str] = set()
    for layer in response.layers:
        if layer.disabled_reason is not None:
            continue
        source = layer.name.root
        types.add(source.type)
        if isinstance(source, (SystemConfigLayerSource, UserConfigLayerSource)):
            path = Path(source.file.root)
            directory = path.parent
        elif isinstance(source, ProjectConfigLayerSource):
            path = directory = Path(source.dot_codex_folder.root)
        else:
            continue
        if not path.is_absolute():
            raise HarnessUnavailable("permission", "Codex did not report absolute configuration paths")
        try:
            rules = directory / "rules"
            try:
                entries = list(rules.iterdir())
            except FileNotFoundError:
                # A dangling symlink or inaccessible directory is not evidence of no rules.
                rules.lstat()
                raise HarnessUnavailable("permission", "Could not verify a Codex rules directory") from None
        except FileNotFoundError:
            continue
        except OSError as error:
            raise HarnessUnavailable("permission", "Could not verify a Codex rules directory") from error
        if any(entry.suffix == ".rules" for entry in entries):
            raise HarnessUnavailable(
                "permission", "Codex workspace-write cannot inherit execpolicy rules; use a rules-free configuration"
            )
    if not {"system", "user"} <= types:
        raise HarnessUnavailable("permission", "Codex did not confirm its system and user configuration layers")


def _read_restrictions(client: DenyClient, cwd: Path | None, *, write: bool = False) -> dict[str, tuple[bool, str]]:
    params: JsonObject = {"cwd": str(cwd)} if cwd is not None else {}
    if write:
        params["includeLayers"] = True
    result = client.request("config/read", params, response_model=ConfigReadResponse)
    if write:
        _reject_inherited_rules(result)
    config = result.config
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


class _Conversation(Conversation):
    def __init__(self, client: DenyClient, thread_id: str, turn_params: JsonObject) -> None:
        self._client = client
        self._thread_id = thread_id
        self._turn_params = turn_params
        self._starting: asyncio.Task[TurnStartResponse] | None = None
        self._interrupting: asyncio.Task[None] | None = None
        self._active = False
        self._finished = False
        self._closed = False

    @property
    def resume_handle(self) -> str:
        return self._thread_id

    async def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        if self._closed:
            raise HarnessUnavailable("connection", "This Codex conversation is closed")
        if self._active or (self._interrupting is not None and not self._interrupting.done()):
            raise HarnessUnavailable("connection", "The previous Codex turn is still active")
        if prompt.images:
            raise HarnessUnavailable("configuration", "This Codex adapter supports text prompts only")
        self._active = True
        self._finished = False
        self._interrupting = None
        turn_id = None
        seen_items: set[str] = set()
        visible: list[str] = []
        failed = False
        self._client.expect_turn()
        self._starting = asyncio.create_task(
            asyncio.to_thread(self._client.turn_start, self._thread_id, prompt.text, self._turn_params)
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
                if event.method == "item/agentMessage/delta":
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
                elif isinstance(payload, ItemCompletedNotification) and isinstance(
                    item := payload.item.root, AgentMessageThreadItem
                ):
                    if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                        raise HarnessUnavailable("connection", "Codex returned a completed item for another turn")
                    if item.id not in seen_items and item.text:
                        seen_items.add(item.id)
                        visible.append(item.text)
                        yield AssistantText(item.text)
                elif event.method == "error":
                    if not isinstance(payload, ErrorNotification):
                        raise HarnessUnavailable("connection", "Codex returned an invalid error event")
                    failed |= not payload.will_retry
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
                    if not interrupted and (failed or payload.turn.status == TurnStatus.failed or payload.turn.error):
                        self._closed = True
                        yield TurnEnd(
                            error="Codex reported a failed turn", error_kind="unknown", conversation_closed=True
                        )
                    else:
                        for thread_item in payload.turn.items:
                            item = thread_item.root
                            if isinstance(item, AgentMessageThreadItem) and item.id not in seen_items and item.text:
                                seen_items.add(item.id)
                                visible.append(item.text)
                                yield AssistantText(item.text)
                        if self._client.protocol_error.is_set():
                            raise HarnessUnavailable("connection", "Codex sent an unsupported or invalid message")
                        yield TurnEnd(text="".join(visible) or None, interrupted=interrupted)
                    return
        except (CodexError, OSError, ValidationError) as error:
            raise HarnessUnavailable("connection", "Codex lost its stream before completing the turn") from error
        finally:
            self._client.revoke_turn()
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
            self._interrupting = asyncio.create_task(self._interrupt(self._starting))
        await asyncio.shield(self._interrupting)

    async def _interrupt(self, starting: asyncio.Task[TurnStartResponse]) -> None:
        try:
            await asyncio.to_thread(self._client.revoke_turn, deny=True)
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
    """Open a restricted Codex conversation without handing over host permissions."""

    id = CODEX.id
    title = CODEX.title
    capabilities = CODEX.capabilities

    def _client(self, workspace: Path, mcp_override: str = "mcp_servers={}") -> DenyClient:
        overrides = (*_CONFIG, mcp_override)
        return DenyClient(CodexConfig(cwd=str(workspace), config_overrides=overrides, experimental_api=False))

    def _runtime_client(self, workspace: Path, override: str, experimental: bool, write: bool) -> DenyClient:
        client = self._client(workspace, override)
        config = client.config.config_overrides
        if write:
            config = tuple(
                setting for setting in config if not setting.startswith(("approval_policy=", "sandbox_mode="))
            ) + (
                'approval_policy="on-request"',
                'sandbox_mode="workspace-write"',
                "sandbox_workspace_write={writable_roots=[],network_access=false,exclude_tmpdir_env_var=true,exclude_slash_tmp=true}",
            )
        client.config = replace(client.config, experimental_api=experimental, config_overrides=config)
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
    async def _restricted_client(
        self, workspace: Path, *, experimental: bool, write: bool
    ) -> AsyncIterator[DenyClient]:
        # A separate threadless probe is needed because {} merges with lower layers. The runtime
        # reloads config on thread/start and thread/resume. Explicit flags prevent re-enabling known
        # servers in ordinary layers, but this is not isolation against concurrent config edits.
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(
                self._connection(self._runtime_client(workspace, "mcp_servers={}", experimental, write))
            )
            global_servers = await asyncio.to_thread(_read_restrictions, client, None, write=write)
            workspace_servers = await asyncio.to_thread(_read_restrictions, client, workspace, write=write)
            if global_servers or workspace_servers:
                override = _disabled_servers(workspace_servers, global_servers)
                await stack.aclose()
                client = await stack.enter_async_context(
                    self._connection(self._runtime_client(workspace, override, experimental, write))
                )
                names = global_servers.keys() | workspace_servers.keys()
                for cwd in (None, workspace):
                    checked = await asyncio.to_thread(_read_restrictions, client, cwd, write=write)
                    if checked.keys() - names or any(enabled for enabled, _ in checked.values()):
                        raise HarnessUnavailable("permission", "Codex did not confirm that MCP servers are disabled")
            await asyncio.to_thread(_check_managed_features, client)
            yield client

    @asynccontextmanager
    async def open(self, options: OpenOptions) -> AsyncIterator[Conversation]:
        if not options.vendor_managed_tools:
            raise HarnessUnavailable("configuration", "Codex requires opt-in to vendor-managed tools")
        if options.operator_approval or (options.request_approval is not None) != options.workspace_write:
            raise HarnessUnavailable("configuration", "Codex workspace-write requires manual once-only review")
        if options.collaboration_mode not in ("default", "plan") or (
            options.request_question is not None and options.collaboration_mode != "plan"
        ):
            raise HarnessUnavailable("configuration", "Codex native questions are supported only in Plan mode")
        if options.workspace_write and os_name != "posix":
            raise HarnessUnavailable("configuration", "Codex workspace-write requires the supported POSIX sandbox")
        specs = tool_specs(options.tools)
        if options.resuming or options.has_turns or options.resume_handle is not None:
            if not options.resume_handle or not options.resume_handle.strip():
                raise HarnessUnavailable("configuration", "No Codex resume handle; refusing to create a replacement")
            handle = options.resume_handle
        else:
            handle = None
        workspace = options.workspace.resolve()
        _require_local_executor(workspace)
        policy = "on-request" if options.workspace_write else "never"
        base: JsonObject = {"cwd": str(workspace), "approvalPolicy": policy, "approvalsReviewer": "user"}
        params: JsonObject = {**base, "sandbox": "workspace-write" if options.workspace_write else "read-only"}
        sandbox_type = "workspaceWrite" if options.workspace_write else "readOnly"
        sandbox_policy: JsonObject = {"type": sandbox_type, "networkAccess": False}
        if options.workspace_write:
            sandbox_policy.update({"writableRoots": [], "excludeTmpdirEnvVar": True, "excludeSlashTmp": True})
        turn_params: JsonObject = {**base, "sandboxPolicy": sandbox_policy}
        if options.model is not None:
            params["model"] = options.model
        if options.instructions is not None:
            params["developerInstructions"] = options.instructions
        async with AsyncExitStack() as stack:

            async def open_thread() -> tuple[DenyClient, ThreadStartResponse | ThreadResumeResponse]:
                client = await stack.enter_async_context(
                    self._restricted_client(
                        workspace,
                        experimental=bool(specs) or handle is not None or options.collaboration_mode == "plan",
                        write=options.workspace_write,
                    )
                )
                if handle is None:
                    if specs:
                        params["dynamicTools"] = specs
                    return client, await asyncio.to_thread(client.thread_start, params)
                # 0.174.0 restores dynamic definitions from the rollout; resume cannot register new ones.
                return client, await asyncio.to_thread(client.thread_resume, handle, params)

            try:
                client, opened = await asyncio.wait_for(open_thread(), CODEX.startup_timeout - 5)
            except asyncio.TimeoutError as error:
                raise HarnessUnavailable("connection", "Codex App Server did not open a thread in time") from error
            except CodexRpcError as error:
                message = (
                    "Codex could not open a thread" if handle is None else "Codex could not resume the saved thread"
                )
                raise HarnessUnavailable("configuration", message) from error
            except (CodexError, OSError, ValidationError) as error:
                raise HarnessUnavailable("connection", "Could not open the Codex App Server connection") from error
            sandbox = opened.sandbox.root
            if (
                getattr(opened.approval_policy.root, "value", None) != policy
                or opened.approvals_reviewer.value != "user"
                or sandbox.type != sandbox_type
                or getattr(sandbox, "network_access", None) is not False
                or (
                    isinstance(sandbox, WorkspaceWriteSandboxPolicy)
                    and (
                        sandbox.writable_roots != []
                        or sandbox.exclude_tmpdir_env_var is not True
                        or sandbox.exclude_slash_tmp is not True
                    )
                )
            ):
                raise HarnessUnavailable("permission", "Codex did not confirm the requested restricted sandbox policy")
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
            loop = asyncio.get_running_loop()
            if options.collaboration_mode == "plan" or handle is not None:
                # A resumed rollout may retain a mode from its previous launch. Apply the requested
                # mode even when switching back to Default; this does not enable the Default question feature.
                settings: JsonObject = {"model": opened.model}
                if opened.reasoning_effort is not None:
                    settings["reasoning_effort"] = opened.reasoning_effort.value
                turn_params["collaborationMode"] = {"mode": options.collaboration_mode, "settings": settings}
            if specs:
                client.turn_tools = TurnTools(options.tools, loop)
            if options.request_approval is not None or options.request_question is not None:
                client.interactions = (options, loop)
            client.thread_id = thread.id
            conversation = _Conversation(client, thread.id, turn_params)
            try:
                yield conversation
            finally:
                conversation._stop()
