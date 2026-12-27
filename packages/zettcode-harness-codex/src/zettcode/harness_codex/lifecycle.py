"""Restricted native Codex conversations through the compatible App Server (openai-codex 0.174-0.199)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from os import environ
from os import name as os_name
from pathlib import Path
from re import compile as re_compile
from re import fullmatch
from typing import TypeVar
from unicodedata import category

from openai_codex import CodexConfig, CodexError, CodexRpcError, TransportClosedError
from openai_codex.generated.v2_all import (
    ActiveTurnNotSteerableCodexErrorInfo,
    AgentMessageThreadItem,
    CodexErrorInfo,
    CodexErrorInfoValue,
    CommandExecutionStatus,
    CommandExecutionThreadItem,
    ConfigReadResponse,
    ConfigRequirementsReadResponse,
    ContextCompactionThreadItem,
    FileChangeThreadItem,
    FunctionCallOutputResponseItem,
    FunctionCallResponseItem,
    HttpConnectionFailedCodexErrorInfo,
    InputTextFunctionCallOutputContentItem,
    ModelReroutedNotification,
    PatchApplyStatus,
    ProjectConfigLayerSource,
    RawResponseItemCompletedNotification,
    ReasoningThreadItem,
    ResponseStreamConnectionFailedCodexErrorInfo,
    ResponseStreamDisconnectedCodexErrorInfo,
    ResponseTooManyFailedAttemptsCodexErrorInfo,
    SubAgentActivityThreadItem,
    SystemConfigLayerSource,
    ThreadResumeResponse,
    ThreadStartResponse,
    ThreadTokenUsage,
    ThreadTokenUsageUpdatedNotification,
    TokenUsageBreakdown,
    TurnError,
    TurnPlanUpdatedNotification,
    TurnStartResponse,
    UserConfigLayerSource,
    WebSearchThreadItem,
    WorkspaceWriteSandboxPolicy,
)
from openai_codex.models import (
    AgentMessageDeltaNotification,
    CommandExecutionOutputDeltaNotification,
    ContextCompactedNotification,
    ErrorNotification,
    ItemCompletedNotification,
    ItemStartedNotification,
    ReasoningSummaryTextDeltaNotification,
    ReasoningTextDeltaNotification,
    UnknownNotification,
)
from openai_codex.types import JsonObject, TurnCompletedNotification, TurnStatus
from pydantic import ValidationError

from zettcode.harness import (
    AssistantText,
    Compaction,
    Conversation,
    EffortOption,
    EffortOptions,
    FailureKind,
    Harness,
    HarnessUnavailable,
    OpenOptions,
    PlanUpdate,
    Prompt,
    ReasoningPreview,
    ReasoningText,
    SubagentActivity,
    SubagentStatus,
    ToolCall,
    ToolOutcome,
    ToolProgress,
    TurnEnd,
    TurnEvent,
    TurnTelemetry,
    UsageUpdated,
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
    # runtime values separately. Include the 0.174+ legacy aliases for the disabled features.
    restricted = (*_DISABLED_FEATURES, "connectors", "collab", "codex_hooks")
    pins = required.feature_requirements if required else None
    if pins and any(key in pins and pins[key] is not False for key in restricted):
        raise HarnessUnavailable("permission", "Codex has managed feature requirements incompatible with this adapter")


def _reject_inherited_rules(response: ConfigReadResponse) -> None:
    # In 0.174+ an enabled user, system or project layer loads .rules from its config folder.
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

    # In 0.174+ this is a serialized ConfigToml map. Missing evidence is not an empty map.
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


_COMMAND_ITEM = "commandExecution"
_EXEC_COMMAND = "exec_command"
_STATUS_HEADER = r"(?:Process exited with code|Exit code:)\s*[+-]?(\d+)"
_EXEC_FAILURE_MARKERS = ("aborted by user", "command timed out after", "exec_command failed:")
_DIRECT_FAILURE = "exec_command failed:"
_OUTPUT_MARKERS = ("Output:", "Final output:")
_HEADER_PREFIXES = ("Chunk ID:", "Wall time:", "Original token count:")


def _exec_command(arguments: str) -> tuple[str, str | None] | None:
    """Return the unified exec call's command and working directory, if both can be read."""
    try:
        parsed = json.loads(arguments)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict) or not isinstance(command := parsed.get("cmd"), str):
        return None
    workdir = parsed.get("workdir")
    return command, workdir if isinstance(workdir, str) and workdir else None


def _function_output(item: FunctionCallOutputResponseItem) -> str:
    body = item.output.root
    if isinstance(body, str):
        return body
    parts: list[str] = []
    for content in body:
        if isinstance(content.root, InputTextFunctionCallOutputContentItem):
            parts.append(content.root.text)
    return "".join(parts)


def _codex_header(output: str) -> list[str] | None:
    """Return the leading Codex status header, never a line from subprocess stdout."""
    header: list[str] = []
    prefixed = False
    for line in output.splitlines():
        stripped = line.strip()
        if stripped in _OUTPUT_MARKERS:
            break
        prefix = line.startswith(_HEADER_PREFIXES)
        status = fullmatch(_STATUS_HEADER, stripped) is not None
        marker = stripped.startswith(_EXEC_FAILURE_MARKERS)
        if not (prefix or status or marker):
            break
        if not prefixed and not prefix and not stripped.startswith(_DIRECT_FAILURE):
            # Without a wrapper line, a status or marker is indistinguishable from command stdout.
            break
        header.append(line)
        prefixed = prefixed or prefix
    return header or None


def _exec_failed(output: str) -> bool:
    header = _codex_header(output)
    if header is None:
        return False
    for line in header:
        if (match := fullmatch(_STATUS_HEADER, line.strip())) is not None:
            return match.group(1).lstrip("0") != ""
    return any(line.strip().startswith(marker) for line in header for marker in _EXEC_FAILURE_MARKERS)


class _CommandEvents:
    """Project native command items and raw model-facing exec calls for one turn without acting on them."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace
        self._calls: set[str] = set()  # canonical call IDs whose ToolCall was emitted
        self._outcomes: set[str] = set()  # canonical call IDs whose ToolOutcome was emitted
        self._pending_outputs: dict[str, tuple[str, bool]] = {}  # exact call ID -> (text, error)

    @staticmethod
    def _canonical(ident: str) -> str:
        return NATIVE_CALL_PREFIX + ident

    def _call(self, canonical: str, command: str, cwd: str) -> tuple[ToolCall | ToolOutcome, ...]:
        if canonical in self._calls:
            return ()
        self._calls.add(canonical)
        events: list[ToolCall | ToolOutcome] = [ToolCall(canonical, _COMMAND_ITEM, {"command": command, "cwd": cwd})]
        if (pending := self._pending_outputs.pop(canonical, None)) is not None:
            events.extend(self._outcome(canonical, *pending))
        return tuple(events)

    def _outcome(self, canonical: str, output: str | None, error: bool) -> tuple[ToolOutcome, ...]:
        if canonical not in self._calls or canonical in self._outcomes:
            return ()
        self._outcomes.add(canonical)
        return (ToolOutcome(canonical, output, error),)

    def observe(self, item: CommandExecutionThreadItem, *, started: bool = False) -> tuple[ToolCall | ToolOutcome, ...]:
        canonical = self._canonical(item.id)
        events: list[ToolCall | ToolOutcome] = list(self._call(canonical, item.command, item.cwd.root))
        if not started and item.status is not CommandExecutionStatus.in_progress:
            error = item.status is not CommandExecutionStatus.completed or item.exit_code not in (None, 0)
            output = item.aggregated_output
            if output is None and error:
                status = f"Codex command {item.status.value}"
                exit_status = f" (exit code {item.exit_code})" if item.exit_code is not None else ""
                output = f"{status}{exit_status}."
            events.extend(self._outcome(canonical, output, error))
        return tuple(events)

    def observe_file_change(
        self, item: FileChangeThreadItem, *, started: bool = False
    ) -> tuple[ToolCall | ToolOutcome, ...]:
        canonical = self._canonical(f"fileChange:{item.id}")
        events: list[ToolCall | ToolOutcome] = []
        if canonical not in self._calls:
            self._calls.add(canonical)
            changes: list[dict[str, object]] = []
            for change in item.changes:
                kind = change.kind.root
                entry: dict[str, object] = {"path": change.path, "kind": kind.type, "diff": change.diff}
                move_path = getattr(kind, "move_path", None)
                if isinstance(move_path, str) and move_path:
                    entry["move_path"] = move_path
                changes.append(entry)
            events.append(ToolCall(canonical, "fileChange", {"changes": changes}))
        if not started and item.status is not PatchApplyStatus.in_progress and canonical not in self._outcomes:
            self._outcomes.add(canonical)
            cancelled = item.status is PatchApplyStatus.declined
            error = item.status is PatchApplyStatus.failed
            if error:
                text: str | None = "Codex file change failed."
            elif cancelled:
                text = "Codex file change declined."
            else:
                text = f"Updated {len(item.changes)} file" + ("" if len(item.changes) == 1 else "s")
            events.append(ToolOutcome(canonical, text, error=error, cancelled=cancelled))
        return tuple(events)

    def observe_web_search(
        self, item: WebSearchThreadItem, *, started: bool = False
    ) -> tuple[ToolCall | ToolOutcome, ...]:
        canonical = self._canonical(f"webSearch:{item.id}")
        events: list[ToolCall | ToolOutcome] = []
        if canonical not in self._calls:
            self._calls.add(canonical)
            events.append(ToolCall(canonical, "webSearch", {"query": item.query}))
        if not started and canonical not in self._outcomes:
            self._outcomes.add(canonical)
            events.append(ToolOutcome(canonical, None, error=False))
        return tuple(events)

    def observe_raw(
        self, item: FunctionCallResponseItem | FunctionCallOutputResponseItem
    ) -> tuple[ToolCall | ToolOutcome, ...]:
        # The App Server records a unified exec call in the raw Responses stream and may not also
        # convert it to a commandExecution item. Exact call IDs are the only pairing authority.
        if isinstance(item, FunctionCallResponseItem):
            if item.name != _EXEC_COMMAND:
                return ()
            if (parsed := _exec_command(item.arguments)) is None:
                return ()
            command, workdir = parsed
            canonical = self._canonical(item.call_id)
            cwd = str(self._workspace) if workdir is None else str(self._workspace / workdir)
            return self._call(canonical, command, cwd)
        call_id = item.call_id
        if call_id is None:
            return ()
        canonical = self._canonical(call_id)
        output = _function_output(item)
        error = _exec_failed(output)
        if canonical not in self._calls:
            self._pending_outputs.setdefault(canonical, (output, error))
            return ()
        return self._outcome(canonical, output, error)


_ANSI_ESCAPE = re_compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_MAX_ERROR_LENGTH = 2048
_DEFAULT_TURN_ERROR = "Codex reported a failed turn"


def _sanitize_error_message(error: TurnError | None) -> str | None:
    if error is None or not isinstance(error.message, str):
        return None
    text = _ANSI_ESCAPE.sub("", error.message).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(char for char in text if char in ("\n", "\t") or not category(char).startswith("C")).strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_ERROR_LENGTH:
        return cleaned[: _MAX_ERROR_LENGTH - 3].rstrip() + "..."
    return cleaned


def _classify_http_status(status: int | None) -> tuple[FailureKind, bool]:
    if status == 401:
        return "authentication", True
    if status == 402:
        return "quota", False
    if status == 403:
        return "permission", False
    if status == 429:
        return "rate_limit", False
    if status in (400, 404):
        return "configuration", False
    return "connection", True


def _classify_turn_error(info: CodexErrorInfo | None) -> tuple[FailureKind, bool]:
    """Map CodexErrorInfo to ``(error_kind, conversation_closed)``.

    Only connection/transport, authentication, fatal, or unclassified failures close the live
    Codex connection; turn-scoped errors (rate limits, quota/context limits, bad requests,
    policy/sandbox refusals) leave the subprocess reusable.
    """
    if info is None:
        return "unknown", True
    root = info.root
    if isinstance(root, CodexErrorInfoValue):
        if root is CodexErrorInfoValue.unauthorized:
            return "authentication", True
        if root in (
            CodexErrorInfoValue.rate_limit_exceeded,
            CodexErrorInfoValue.server_overloaded,
            CodexErrorInfoValue.flex_unavailable,
            CodexErrorInfoValue.policy_capacity_unavailable,
        ):
            return "rate_limit", False
        if root in (
            CodexErrorInfoValue.context_window_exceeded,
            CodexErrorInfoValue.usage_limit_exceeded,
            CodexErrorInfoValue.session_budget_exceeded,
            CodexErrorInfoValue.api_key_spend_limit_exceeded,
            CodexErrorInfoValue.project_spend_limit_exceeded,
            CodexErrorInfoValue.organization_spend_limit_exceeded,
        ):
            return "quota", False
        if root in (CodexErrorInfoValue.model_not_found, CodexErrorInfoValue.bad_request):
            return "configuration", False
        if root in (
            CodexErrorInfoValue.sandbox_error,
            CodexErrorInfoValue.too_many_denials,
            CodexErrorInfoValue.cyber_policy,
            CodexErrorInfoValue.bio_policy,
            CodexErrorInfoValue.misalignment_policy_violation,
        ):
            return "permission", False
        if root is CodexErrorInfoValue.thread_rollback_failed:
            return "configuration", True
        if root is CodexErrorInfoValue.internal_server_error:
            return "connection", True
        return "unknown", True
    if root == "inferenceHookDenied":
        return "permission", False
    if isinstance(root, ActiveTurnNotSteerableCodexErrorInfo):
        return "configuration", False
    if isinstance(root, HttpConnectionFailedCodexErrorInfo):
        return _classify_http_status(root.http_connection_failed.http_status_code)
    if isinstance(root, ResponseStreamConnectionFailedCodexErrorInfo):
        return _classify_http_status(root.response_stream_connection_failed.http_status_code)
    if isinstance(root, ResponseStreamDisconnectedCodexErrorInfo):
        return _classify_http_status(root.response_stream_disconnected.http_status_code)
    if isinstance(root, ResponseTooManyFailedAttemptsCodexErrorInfo):
        return _classify_http_status(root.response_too_many_failed_attempts.http_status_code)
    if isinstance(root, dict):
        for key in (
            "httpConnectionFailed",
            "responseStreamConnectionFailed",
            "responseStreamDisconnected",
            "responseTooManyFailedAttempts",
        ):
            detail = root.get(key)
            if isinstance(detail, dict):
                status = detail.get("httpStatusCode")
                return _classify_http_status(status if type(status) is int else None)
        return "unknown", True
    return "unknown", True


def _accounted(usage: ThreadTokenUsage) -> bool:
    return usage.total.total_tokens == usage.total.input_tokens + usage.total.output_tokens


class _GenerationWindow:
    """Active model-generation time measured from Codex's streamed output deltas.

    Codex reports a turn's wall time (``turn.durationMs``), which includes tool execution, and thread token
    totals, but no per-call generation timer. Each streamed output delta is timestamped where the transport
    reads it, and every streaming item contributes from its first delta to its last; overlapping item spans
    count once. That excludes time-to-first-token, gaps between items and tool execution between model
    responses, so it is only paired with this turn's output-token delta and never with the whole turn's wall
    time. A turn whose output came in one delta has no measurable span and reports no generation time.
    Vendor-counted output that was never streamed as deltas has no span either, so the rate can read high
    when such output exists.
    """

    def __init__(self) -> None:
        self._first: dict[tuple[object, ...], float] = {}
        self._last: dict[tuple[object, ...], float] = {}

    def delta(self, key: tuple[object, ...], at: float) -> None:
        self._first.setdefault(key, at)
        self._last[key] = max(self._last.get(key, at), at)

    def seconds(self) -> float | None:
        spans = sorted((start, self._last[key]) for key, start in self._first.items())
        total = 0.0
        start: float | None = None
        end = 0.0
        for span_start, span_end in spans:
            if start is None:
                start, end = span_start, span_end
            elif span_start <= end:
                end = max(end, span_end)
            else:
                total += end - start
                start, end = span_start, span_end
        if start is not None:
            total += end - start
        return total if total > 0 else None


def _received_at(notification: object) -> float:
    at = getattr(notification, "received_at", None)
    return at if type(at) is float else time.monotonic()


def _turn_telemetry(
    usage: ThreadTokenUsage | None,
    model: str,
    effort: str | None,
    *,
    fresh: bool,
    generation_seconds: float | None = None,
) -> TurnTelemetry:
    if usage is None:
        return TurnTelemetry(model=model, effort=effort)
    last, total = usage.last, usage.total
    # Codex uses last.totalTokens for context, including when the server recomputes
    # occupancy after compaction. Totals are a separate snapshot, not turn increments.
    # On overflow Codex can replace both totals with synthetic markers. The last
    # total is then a difference from prior thread spend, not context occupancy.
    has_totals = _accounted(usage)
    # The vendor reports no model-call count, and turn.durationMs includes tool execution, so neither
    # requests nor a wall-clock rate is invented here. generation_seconds is only paired by the host with
    # the phase's output-token delta from consecutive thread-total snapshots.
    return TurnTelemetry(
        model=model,
        effort=effort,
        context_tokens=last.total_tokens if has_totals and fresh else None,
        context_window=usage.model_context_window if has_totals and fresh else None,
        input_tokens=total.input_tokens if has_totals else None,
        cached_input_tokens=total.cached_input_tokens if has_totals else None,
        output_tokens=total.output_tokens if has_totals else None,
        thread_totals=True,
        generation_seconds=generation_seconds,
        reasoning_output_tokens=total.reasoning_output_tokens if has_totals else None,
    )


class _Conversation(Conversation):
    def __init__(
        self,
        client: DenyClient,
        thread_id: str,
        turn_params: JsonObject,
        model: str,
        effort: str | None,
        *,
        resumed: bool,
        preview_text: bool = False,
    ) -> None:
        self._client = client
        self._preview_text = preview_text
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
        self._turn_params = turn_params
        self._workspace = Path(str(turn_params["cwd"]))
        self._model = model
        self._effort = effort
        self._starting: asyncio.Task[TurnStartResponse] | None = None
        self._interrupting: asyncio.Task[None] | None = None
        self._active = False
        self._finished = False
        self._closed = False
        self._full_access = False

    def enable_full_access(self) -> None:
        """Widen this connection and every later turn to Full access after the host confirmed it."""
        if self._full_access:
            return
        self._full_access = True
        self._client.full_access = True
        self._turn_params["approvalPolicy"] = "never"
        self._turn_params["approvalsReviewer"] = "user"
        self._turn_params["sandboxPolicy"] = {"type": "dangerFullAccess"}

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
        if prompt.text.strip() == "/compact":
            self._active = True
            self._finished = False
            self._interrupting = None
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(self._client.thread_compact, self._thread_id),
                    CODEX.startup_timeout,
                )
            except (TimeoutError, asyncio.TimeoutError):
                self._closed = True
                yield TurnEnd(error="Codex compaction timed out", error_kind="connection", conversation_closed=True)
                return
            except (TransportClosedError, OSError, ValidationError) as exc:
                self._closed = True
                yield TurnEnd(
                    error=f"Codex compaction failed: {exc}",
                    error_kind="connection",
                    conversation_closed=True,
                )
                return
            except CodexError as exc:
                self._finished = True
                yield TurnEnd(error=f"Codex compaction failed: {exc}", error_kind="connection")
                return
            else:
                self._finished = True
                self._usage_baseline = None
            finally:
                self._active = False
                if not self._finished:
                    self._closed = True
            message = "Compacted Codex thread context."
            yield Compaction(message)
            yield TurnEnd(text=None, stop_reason="completed")
            return
        self._active = True
        self._finished = False
        self._interrupting = None
        turn_id = None
        seen_items: set[str] = set()
        seen_subagent_events: set[tuple[str, str]] = set()
        commands = _CommandEvents(self._workspace)
        visible: list[str] = []
        failed = False
        overflow = False
        turn_error: TurnError | None = None
        baseline = self._usage_baseline
        model, effort = self._model, self._effort
        usage = None
        compaction_notified = 0
        compaction_items = 0
        compacted = False
        usage_after_compaction = False
        window = _GenerationWindow()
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
                if isinstance(payload, ThreadTokenUsageUpdatedNotification):
                    if (payload.thread_id, payload.turn_id) == (self._thread_id, turn_id):
                        usage = payload.token_usage
                        if compacted:
                            usage_after_compaction = True
                        if baseline is None and _accounted(usage):
                            baseline = (usage.total.total_tokens, usage.last)
                        if self._preview_text and _accounted(usage):
                            yield UsageUpdated(
                                context_tokens=usage.last.total_tokens,
                                context_window=usage.model_context_window,
                                input_tokens=usage.total.input_tokens,
                                output_tokens=usage.total.output_tokens,
                                cached_input_tokens=usage.total.cached_input_tokens,
                            )
                elif isinstance(payload, ContextCompactedNotification):
                    if (payload.thread_id, payload.turn_id) == (self._thread_id, turn_id):
                        if compaction_items > 0:
                            compaction_items -= 1
                        else:
                            compaction_notified += 1
                            compacted = True
                            usage_after_compaction = False
                            self._usage_baseline = None
                            baseline = None
                            yield Compaction("Context compacted")
                elif isinstance(payload, CommandExecutionOutputDeltaNotification):
                    if (payload.thread_id, payload.turn_id) != (self._thread_id, turn_id):
                        raise HarnessUnavailable("connection", "Codex returned command output for another turn")
                    if self._preview_text and payload.delta:
                        yield ToolProgress(commands._canonical(payload.item_id), payload.delta)
                elif isinstance(payload, ModelReroutedNotification):
                    if (payload.thread_id, payload.turn_id) == (self._thread_id, turn_id):
                        model, effort = payload.to_model, None
                        usage = None  # The previous context belonged to the previous model.
                        # The token totals are still the thread's, so the streamed generation spans keep
                        # measuring this turn: the output-token delta covers both models' streamed output.
                elif event.method == "item/agentMessage/delta":
                    if (
                        not isinstance(payload, AgentMessageDeltaNotification)
                        or payload.thread_id != self._thread_id
                        or payload.turn_id != turn_id
                    ):
                        raise HarnessUnavailable("connection", "Codex returned text for another turn")
                    if payload.delta:
                        window.delta(("agent", payload.item_id), _received_at(event))
                        seen_items.add(payload.item_id)
                        visible.append(payload.delta)
                        yield AssistantText(payload.delta)
                elif event.method in ("item/reasoning/textDelta", "item/reasoning/summaryTextDelta"):
                    if isinstance(payload, ReasoningTextDeltaNotification):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned reasoning for another turn")
                        if payload.delta:
                            window.delta(
                                ("reasoning", payload.item_id, "text", payload.content_index), _received_at(event)
                            )
                            if self._preview_text:
                                yield ReasoningPreview(payload.delta)
                    elif isinstance(payload, ReasoningSummaryTextDeltaNotification):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned reasoning for another turn")
                        if payload.delta:
                            window.delta(
                                ("reasoning", payload.item_id, "summary", payload.summary_index), _received_at(event)
                            )
                            if self._preview_text:
                                yield ReasoningPreview(payload.delta)
                elif isinstance(payload, TurnPlanUpdatedNotification):
                    if (payload.thread_id, payload.turn_id) == (self._thread_id, turn_id):
                        items = tuple(
                            (
                                "in_progress" if step.status.value == "inProgress" else step.status.value,
                                step.step,
                            )
                            for step in payload.plan
                            if step.step.strip()
                        )
                        yield PlanUpdate(items)
                elif isinstance(payload, (ItemStartedNotification, ItemCompletedNotification)):
                    item = payload.item.root
                    if isinstance(item, CommandExecutionThreadItem):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a command item for another turn")
                        for command_event in commands.observe(
                            item, started=isinstance(payload, ItemStartedNotification)
                        ):
                            yield command_event
                    elif isinstance(item, FileChangeThreadItem):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a file change item for another turn")
                        for change_event in commands.observe_file_change(
                            item, started=isinstance(payload, ItemStartedNotification)
                        ):
                            yield change_event
                    elif isinstance(item, WebSearchThreadItem):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a web search item for another turn")
                        for search_event in commands.observe_web_search(
                            item, started=isinstance(payload, ItemStartedNotification)
                        ):
                            yield search_event
                    elif isinstance(payload, ItemCompletedNotification) and isinstance(
                        item, ContextCompactionThreadItem
                    ):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a compaction item for another turn")
                        if item.id not in seen_items:
                            seen_items.add(item.id)
                            if compaction_notified > 0:
                                compaction_notified -= 1
                            else:
                                compaction_items += 1
                                compacted = True
                                usage_after_compaction = False
                                self._usage_baseline = None
                                baseline = None
                                yield Compaction("Context compacted")
                    elif isinstance(item, SubAgentActivityThreadItem):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a subagent item for another turn")
                        kind_val = item.kind.value if hasattr(item.kind, "value") else str(item.kind)
                        event_key = (item.id, kind_val)
                        if event_key in seen_subagent_events:
                            continue
                        seen_subagent_events.add(event_key)
                        sub_status: SubagentStatus
                        if kind_val == "interrupted":
                            sub_status = "failed"
                        elif kind_val == "completed":
                            sub_status = "completed"
                        elif kind_val == "started":
                            sub_status = "started"
                        else:
                            sub_status = "progress"
                        yield SubagentActivity(
                            agent_id=item.agent_thread_id or item.id,
                            name=item.agent_path or "subagent",
                            status=sub_status,
                            detail=kind_val,
                        )
                    elif isinstance(payload, ItemCompletedNotification) and isinstance(item, ReasoningThreadItem):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a reasoning item for another turn")
                        if item.id not in seen_items:
                            seen_items.add(item.id)
                            parts = [p for p in (*(item.summary or ()), *(item.content or ())) if p.strip()]
                            if parts:
                                yield ReasoningText("\n".join(parts))
                    elif isinstance(payload, ItemCompletedNotification) and isinstance(item, AgentMessageThreadItem):
                        if payload.thread_id != self._thread_id or payload.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a completed item for another turn")
                        if item.id not in seen_items and item.text:
                            seen_items.add(item.id)
                            visible.append(item.text)
                            yield AssistantText(item.text)
                elif event.method == "rawResponseItem/completed":
                    raw = None
                    if isinstance(payload, RawResponseItemCompletedNotification):
                        raw = payload
                    elif isinstance(payload, UnknownNotification):
                        # Ignore reasoning and message replicas without paying for the full union.
                        candidate = payload.params.get("item")
                        if isinstance(candidate, dict) and candidate.get("type") in (
                            "function_call",
                            "function_call_output",
                        ):
                            try:
                                raw = RawResponseItemCompletedNotification.model_validate(payload.params)
                            except ValidationError:
                                raw = None  # Supplemental display data; a malformed raw item cannot fail the turn.
                    if raw is not None:
                        if raw.thread_id != self._thread_id or raw.turn_id != turn_id:
                            raise HarnessUnavailable("connection", "Codex returned a raw item for another turn")
                        raw_entry = raw.item.root
                        if isinstance(raw_entry, (FunctionCallResponseItem, FunctionCallOutputResponseItem)):
                            for command_event in commands.observe_raw(raw_entry):
                                yield command_event
                elif event.method == "error":
                    if not isinstance(payload, ErrorNotification) or (payload.thread_id, payload.turn_id) != (
                        self._thread_id,
                        turn_id,
                    ):
                        raise HarnessUnavailable("connection", "Codex returned an invalid error event")
                    if not payload.will_retry:
                        failed = True
                        turn_error = payload.error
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
                    if invalidated or (compacted and not usage_after_compaction):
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
                        elif isinstance(item, FileChangeThreadItem):
                            for change_event in commands.observe_file_change(item):
                                yield change_event
                        elif isinstance(item, WebSearchThreadItem):
                            for search_event in commands.observe_web_search(item):
                                yield search_event
                        elif isinstance(item, ReasoningThreadItem) and item.id not in seen_items:
                            seen_items.add(item.id)
                            parts = [p for p in (*(item.summary or ()), *(item.content or ())) if p.strip()]
                            if parts:
                                yield ReasoningText("\n".join(parts))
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
                        effective_info = (
                            error.codex_error_info
                            if error is not None and error.codex_error_info is not None
                            else (turn_error.codex_error_info if turn_error is not None else None)
                        )
                        error_kind, close_conversation = _classify_turn_error(effective_info)
                        if self._client.protocol_error.is_set():
                            error_kind = "connection"
                            close_conversation = True
                        if close_conversation:
                            self._closed = True
                        error_message = (
                            _sanitize_error_message(error) or _sanitize_error_message(turn_error) or _DEFAULT_TURN_ERROR
                        )
                        yield TurnEnd(
                            error=error_message,
                            error_kind=error_kind,
                            conversation_closed=close_conversation,
                            telemetry=invalidation,
                            stop_reason=payload.turn.status.value,
                        )
                    else:
                        if self._client.protocol_error.is_set():
                            raise HarnessUnavailable("connection", "Codex sent an unsupported or invalid message")
                        telemetry = invalidation
                        if telemetry is None and not interrupted:
                            # The usage message names no model, and the window can come from turn-start settings.
                            # Codex reports no model-call count, and the generation window is the streamed-output
                            # span measured above, never the turn's wall time (which includes tool execution).
                            telemetry = _turn_telemetry(
                                usage,
                                model,
                                effort,
                                fresh=fresh and model == self._model,
                                generation_seconds=window.seconds() if usage is not None else None,
                            )
                        yield TurnEnd(
                            text="".join(visible) or None,
                            interrupted=interrupted,
                            telemetry=telemetry,
                            stop_reason=payload.turn.status.value,
                        )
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
        self._client.full_access = False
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

    def _runtime_client(self, workspace: Path, override: str, *, write: bool, auto_review: bool) -> DenyClient:
        client = self._client(workspace, override)
        config = tuple(
            setting
            for setting in client.config.config_overrides
            if not setting.startswith(("approval_policy=", "approvals_reviewer=", "sandbox_mode="))
        )
        if write or auto_review:
            settings: tuple[str, ...] = ('approval_policy="on-request"', 'approvals_reviewer="auto_review"')
        else:
            settings = ('approval_policy="never"', 'approvals_reviewer="user"')
        if write:
            settings += (
                'sandbox_mode="workspace-write"',
                "sandbox_workspace_write={writable_roots=[],network_access=false,exclude_tmpdir_env_var=true,exclude_slash_tmp=true}",
            )
        else:
            settings += ('sandbox_mode="read-only"',)
        # Raw Responses items are an experimental field, so the capability must be declared for the
        # thread/start opt-in to be accepted. This only widens the event stream we already read.
        client.config = replace(client.config, experimental_api=True, config_overrides=(*config, *settings))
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
    async def _restricted_client(self, workspace: Path, *, write: bool, auto_review: bool) -> AsyncIterator[DenyClient]:
        # A separate threadless probe is needed because {} merges with lower layers. The runtime
        # reloads config on thread/start and thread/resume. Explicit flags prevent re-enabling known
        # servers in ordinary layers, but this is not isolation against concurrent config edits.
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(
                self._connection(
                    self._runtime_client(workspace, "mcp_servers={}", write=write, auto_review=auto_review)
                )
            )
            global_servers = await asyncio.to_thread(_read_restrictions, client, None, write=write)
            workspace_servers = await asyncio.to_thread(_read_restrictions, client, workspace, write=write)
            if global_servers or workspace_servers:
                override = _disabled_servers(workspace_servers, global_servers)
                await stack.aclose()
                client = await stack.enter_async_context(
                    self._connection(self._runtime_client(workspace, override, write=write, auto_review=auto_review))
                )
                names = global_servers.keys() | workspace_servers.keys()
                for cwd in (None, workspace):
                    checked = await asyncio.to_thread(_read_restrictions, client, cwd, write=write)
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
            raise HarnessUnavailable("configuration", "Codex requires opt-in to vendor-managed tools")
        review = options.workspace_write or options.operator_approval
        if options.request_approval is not None and not review:
            raise HarnessUnavailable("configuration", "Codex read-only mode cannot present interactive escalations")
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
        policy = "on-request" if review else "never"
        reviewer = "auto_review" if review else "user"
        base: JsonObject = {"cwd": str(workspace), "approvalPolicy": policy, "approvalsReviewer": reviewer}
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
        if options.effort is not None and options.model is None:
            raise HarnessUnavailable("configuration", "Choose an explicit Codex model to set reasoning effort")
        if probe and handle is None:
            params["ephemeral"] = True
        if handle is None:
            # The unified exec tool is recorded as raw Responses items; without the opt-in the App
            # Server sends no item/function_call pair for it and the transcript has no tool row.
            params["experimentalRawEvents"] = True
        async with AsyncExitStack() as stack:

            async def open_thread() -> tuple[
                DenyClient, ThreadStartResponse | ThreadResumeResponse | None, EffortOptions
            ]:
                client = await stack.enter_async_context(
                    self._restricted_client(workspace, write=options.workspace_write, auto_review=review)
                )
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
                    # 0.174+ restores dynamic definitions from the rollout; resume cannot register new ones.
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
                getattr(opened.approval_policy.root, "value", None) != policy
                or opened.approvals_reviewer.value != reviewer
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
            loop = asyncio.get_running_loop()
            if options.effort is not None:
                turn_params["effort"] = options.effort
            if options.collaboration_mode == "plan" or handle is not None:
                # A resumed rollout may retain a mode from its previous launch. Reset it explicitly,
                # without enabling the Default question feature or overriding the confirmed effort.
                settings: JsonObject = {"model": opened.model}
                if effective is not None:
                    settings["reasoning_effort"] = effective
                turn_params["collaborationMode"] = {"mode": options.collaboration_mode, "settings": settings}
            if specs:
                client.turn_tools = TurnTools(options.tools, loop)
            if options.request_approval is not None or options.request_question is not None:
                client.interactions = (options, loop)
            client.thread_id = thread.id
            conversation = _Conversation(
                client,
                thread.id,
                turn_params,
                opened.model,
                effective,
                resumed=handle is not None,
                preview_text=options.preview_text,
            )
            client.on_full_access = conversation.enable_full_access
            try:
                yield conversation, levels
            finally:
                client.on_full_access = None
                client.full_access = False
                conversation._stop()
