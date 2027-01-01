"""Host-neutral contract for external agent conversations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal


@dataclass(frozen=True, slots=True)
class Image:
    media_type: str
    data: str  # Base64.


@dataclass(frozen=True, slots=True)
class Prompt:
    text: str
    images: tuple[Image, ...] = ()


@dataclass(frozen=True, slots=True)
class ToolResult:
    text: str
    error: bool = False


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    schema: dict[str, object]
    call: Callable[[Mapping[str, object]], Awaitable[ToolResult]]


class ApprovalCapability(Enum):
    """Explicit adapter opt-in to structured foreground approvals."""

    ONCE = "once"
    FULL = "full"


class ApprovalDecision(Enum):
    DENY = "deny"
    ALLOW_ONCE = "allow_once"
    FULL = "full"


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """One vendor escalation, not an ordinary action allowed by the vendor sandbox.

    IDs are opaque and requests must have a unique ID within the open connection. The adapter must await the
    decision before acting and apply it only to the exact, unchanged action shown in the request. ``details``
    includes the complete material scope reported by the vendor for that action. If the vendor does not
    report relevant execution context such as ``work_dir``, identify the omission rather than infer it.
    """

    session_id: str
    request_id: str
    action: str
    details: str
    work_dir: str | None = None
    reason: str | None = None


ApprovalHandler = Callable[[ApprovalRequest], Awaitable[ApprovalDecision]]


@dataclass(frozen=True, slots=True)
class QuestionOption:
    label: str
    description: str = ""


@dataclass(frozen=True, slots=True)
class UserQuestion:
    title: str
    text: str
    options: tuple[QuestionOption, ...]
    multi_select: bool = False
    allow_text: bool = True


@dataclass(frozen=True, slots=True)
class QuestionRequest:
    """One interactive tool call, possibly containing several questions. Never an approval."""

    session_id: str
    request_id: str
    questions: tuple[UserQuestion, ...]


# One answer per question, in order. Strings are literal text; tuples are zero-based option indices.
# None declines the entire request. Adapters must discard partial, invalid or late answers.
QuestionAnswer = str | tuple[int, ...]
QuestionHandler = Callable[[QuestionRequest], Awaitable[tuple[QuestionAnswer, ...] | None]]


@dataclass(frozen=True, slots=True)
class OpenOptions:
    session_id: str
    workspace: Path
    model: str | None = None
    instructions: str | None = None
    resuming: bool = False
    resume_handle: str | None = None
    tools: tuple[Tool, ...] = ()
    # The host recorded at least one submitted turn. Do not silently replace lost vendor state.
    has_turns: bool = False
    # None means no interactive escalation; adapters must deny requests that need approval. When supplied, start
    # in the vendor's normal restricted mode: ordinary actions proceed; only escalations go through this callback
    # during turn(). Returning FULL grants Full access for this and all future actions on this connection:
    # no sandbox or further approvals. An adapter may only accept FULL when it can switch its vendor session
    # out of its restrictions for the rest of the connection. Never persist FULL in vendor resume state or
    # carry it to another connection, including one that resumes this session.
    # Cancellation, callback failure or no valid answer is a denial, never permission to retry more broadly.
    request_approval: ApprovalHandler | None = None
    # Explicit host opt-in to the adapter's vendor automatic mode with operator review of residual
    # escalations (Claude Code Auto, Codex "Approve for me", AGY Auto). Requires vendor-managed tools.
    # The host owns revocation and deadlines; Never substitute Full or another mode. Never carried on resume.
    operator_approval: bool = False
    # Approvals are routed by a background daemon through the broker rather than a local foreground panel:
    # the adapter keeps the full literal scope, a compact action label and no local decision deadline.
    hosted_approval: bool = False
    # Only offered during a turn, independently of any approval policy. Cancel on vendor withdrawal or turn end.
    request_question: QuestionHandler | None = None
    # Restricted hosts (including daemons) do not delegate built-in tool permissions to the vendor. A host
    # can opt in to the vendor's normal permission checks; this is not approval of any unresolved request.
    vendor_managed_tools: bool = False
    # An exact provider effort ID. A supporting adapter must validate it against fresh model/profile metadata
    # and confirm it before yielding the open conversation. None leaves the provider's default in charge.
    effort: str | None = None
    # Explicit vendor workspace-write sandbox with the adapter's automatic escalation reviewer where it
    # supports one; escalations that reach the host go through request_approval.
    workspace_write: bool = False
    # Independent of sandbox and review policy; do not infer it from the presence of a question handler.
    collaboration_mode: Literal["default", "plan"] = "default"
    # Optional host-side gate for adapters with at most one deferred reply. Notify the host before
    # dispatching each request, then commit or retire it before admitting another one. These hooks
    # run on transport threads; the gate serializes a synchronous nonblocking send with host revocation.
    begin_interaction: Callable[[], None] | None = None
    commit_interaction: Callable[[Callable[[], None] | None], bool] | None = None
    # Opt in to transient display/ephemeral updates (AssistantPreview, ReasoningPreview, ToolProgress,
    # UsageUpdated); never journal or relay them.
    preview_text: bool = False


@dataclass(frozen=True, slots=True)
class EffortOption:
    id: str
    description: str = ""


@dataclass(frozen=True, slots=True)
class EffortOptions:
    """Provider-ordered options for this model/profile, with an effective level if confirmed by the provider."""

    options: tuple[EffortOption, ...] = ()
    current: str | None = None


@dataclass(frozen=True, slots=True)
class AssistantText:
    text: str


@dataclass(frozen=True, slots=True)
class ReasoningText:
    """Committed model reasoning or thinking text emitted during a turn."""

    text: str


@dataclass(frozen=True, slots=True)
class PlanUpdate:
    """Current task plan as ``(status, content)`` pairs, where status is pending/in_progress/completed."""

    items: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, object]  # JSON-compatible values.


@dataclass(frozen=True, slots=True)
class ToolUpdate:
    """Incremental refinement to an active tool call (e.g. updated title, status, or arguments).

    ``arguments``, when supplied, is merged over the call's existing arguments (partial or full update).
    """

    call_id: str
    title: str | None = None
    status: str | None = None
    arguments: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    call_id: str
    text: str | None
    error: bool = False
    cancelled: bool = False


@dataclass(frozen=True, slots=True)
class Compaction:
    """Committed context-compaction boundary observed during a vendor turn."""

    text: str = "Context compacted"
    tokens_before: int | None = None
    tokens_after: int | None = None


SubagentStatus = Literal["started", "progress", "completed", "failed"]


@dataclass(frozen=True, slots=True)
class SubagentActivity:
    """Lifecycle or progress update from a vendor-managed subagent/background task."""

    agent_id: str
    name: str
    status: SubagentStatus
    detail: str = ""
    call_id: str | None = None


FailureKind = Literal[
    "unavailable", "authentication", "permission", "quota", "rate_limit", "configuration", "connection", "unknown"
]


class HarnessUnavailable(RuntimeError):
    """The adapter cannot open or safely continue this conversation."""

    def __init__(self, kind: FailureKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True, slots=True)
class QuotaWindow:
    """One rolling account quota window (such as 5-hour or weekly) reported for a logged-in vendor account.

    ``used_percent`` is normalized to ``0.0..100.0`` (percentage consumed). ``resets_at`` is the UTC Unix
    epoch timestamp in seconds when the window resets, or ``None`` when the vendor did not report one.
    """

    key: str
    label: str
    used_percent: float
    resets_at: float | None = None
    status: str | None = None

    @property
    def remaining_percent(self) -> float:
        return max(0.0, min(100.0, 100.0 - self.used_percent))


@dataclass(frozen=True, slots=True)
class QuotaGroup:
    """Paired 5-hour and weekly quota windows for a vendor plan or model bucket."""

    name: str
    five_hour: QuotaWindow | None = None
    weekly: QuotaWindow | None = None


@dataclass(frozen=True, slots=True)
class HarnessQuota:
    """Normalized account quota snapshot for an authenticated external harness."""

    harness: str
    title: str
    plan: str | None = None
    groups: tuple[QuotaGroup, ...] = ()


@dataclass(frozen=True, slots=True)
class TurnTelemetry:
    """Optional observations from this conversation's just-ended vendor turn.

    Context is the latest reported occupancy, never aggregate usage; its model window must describe the
    same observation. Input includes cache reads and writes; cached input is the read subset. Supply both
    counters for the same scope or leave cache unreported. A thread-total snapshot replaces earlier totals;
    a turn delta is counted at most once. ``None`` is unreported, unlike an explicit zero.

    ``generation_seconds`` is the measured model-generation window in seconds for this turn's output
    tokens, never wall-clock time that includes tool execution; ``generation_total_seconds`` is the
    vendor conversation's cumulative API-call time when the vendor reports a running total instead of
    one turn's window; ``requests`` is the number of model calls the vendor reported. With
    ``thread_totals=False`` the token fields describe this turn: ``generation_seconds`` pairs with this
    turn's ``output_tokens``, and ``generation_total_seconds`` is kept by the host as a baseline so
    only its positive increase since the previous total pairs with this turn's output; a turn with
    no reported total drops that baseline, so a later total is never attributed across a gap, and a
    per-turn window wins when both are supplied. With ``thread_totals=True`` the token fields are a
    thread snapshot instead: ``generation_seconds`` still measures this turn's generation, which the
    host pairs with the turn's output-token delta from consecutive snapshots, while ``requests``
    (when reported) is a thread total that replaces the previous count. A zero, negative or invalid
    window and an invalid count are ignored rather than believed.

    ``cost_usd`` follows ``thread_totals`` (per-turn USD cost when ``False``, thread-total USD cost when
    ``True``); ``cost_total_usd`` is the vendor conversation's cumulative USD cost running total when the
    vendor reports a running ledger instead of per-turn cost (like ``generation_total_seconds``, the host
    tracks the baseline and adds only increases; ``cost_usd`` wins when both are supplied).
    ``cache_creation_input_tokens`` and ``reasoning_output_tokens`` follow ``thread_totals`` (turn delta
    when ``False``, thread snapshot when ``True``).
    """

    model: str | None = None
    effort: str | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    thread_totals: bool = False
    generation_seconds: float | None = None
    requests: int | None = None
    generation_total_seconds: float | None = None
    cost_usd: float | None = None
    cache_creation_input_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    cost_total_usd: float | None = None
    quota_windows: tuple[QuotaWindow, ...] = ()


@dataclass(frozen=True, slots=True)
class TurnEnd:
    text: str | None = None
    error: str | None = None
    error_kind: FailureKind | None = None
    interrupted: bool = False
    # This result is complete, but the vendor connection cannot accept another turn.
    conversation_closed: bool = False
    telemetry: TurnTelemetry | None = None
    stop_reason: str | None = None


@dataclass(frozen=True, slots=True)
class AssistantPreview:
    """Append provisional text, or discard it with None.

    A host also discards the preview at any committed visible event or when the turn ends.
    Committed text is authoritative, not a suffix of the preview.
    """

    delta: str | None


@dataclass(frozen=True, slots=True)
class ReasoningPreview:
    """Append provisional reasoning/thinking text, or discard it with None.

    Never journaled; a host discards the preview when committed reasoning or another visible event arrives.
    """

    delta: str | None


@dataclass(frozen=True, slots=True)
class ToolProgress:
    """Transient live output chunk streamed by an active tool call (never journaled)."""

    call_id: str
    text: str
    stream: Literal["stdout", "stderr"] = "stdout"


@dataclass(frozen=True, slots=True)
class UsageUpdated:
    """Transient mid-turn context or token reading reported by the vendor (never journaled)."""

    context_tokens: int | None = None
    context_window: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None


VisibleEvent = (
    AssistantText | ReasoningText | PlanUpdate | ToolCall | ToolUpdate | ToolOutcome | Compaction | SubagentActivity
)
EphemeralEvent = ReasoningPreview | ToolProgress | UsageUpdated
TurnEvent = VisibleEvent | AssistantPreview | EphemeralEvent | TurnEnd


class Conversation(ABC):
    """One open conversation. Only one turn may run at once.

    A turn has exactly one terminal event, emitted last. An exception or missing terminal event poisons the stream.
    After requesting an interrupt, the host must wait for both its acknowledgement and the turn's terminal event
    before starting another turn. Closing a conversation never deletes its vendor state.

    Tool call IDs are unique within a turn. A ToolOutcome follows its matching ToolCall at most once.
    A call without an outcome is unconfirmed, even if the turn has a terminal event.
    """

    @property
    @abstractmethod
    def resume_handle(self) -> str | None:
        """Opaque vendor state reference, independent of the host session id."""

    @property
    def confirmed_model(self) -> str | None:
        """Vendor-reported effective model after opening, or None if unreported."""
        return None

    @property
    def confirmed_effort(self) -> str | None:
        """Exact effective effort after opening, or None if the provider did not confirm one."""
        return None

    @property
    def efforts(self) -> EffortOptions:
        """Options confirmed by this opened conversation, for adapters with bound_effort."""
        return EffortOptions()

    @property
    def available_commands(self) -> tuple[HarnessCommand, ...]:
        """Slash commands confirmed by this opened conversation, if any."""
        return ()

    @abstractmethod
    def turn(self, prompt: Prompt) -> AsyncIterator[TurnEvent]:
        """Send a prompt and read visible events until the terminal event."""

    async def interrupt(self) -> None:
        """Request interruption concurrently with the current turn, if supported."""
        raise NotImplementedError

    async def set_model(self, model: str) -> bool:
        """Switch the active model on this open conversation if supported, else return False."""
        del model
        return False

    async def set_effort(self, effort: str | None) -> bool:
        """Switch the active reasoning effort on this open conversation if supported, else return False."""
        del effort
        return False

    async def reconfigure(self, *, model: str | None, effort: str | None) -> bool:
        """Switch ``(model, effort)`` in-place on this open conversation if supported, else return False."""
        if model is not None and model != self.confirmed_model and not await self.set_model(model):
            return False
        if effort != self.confirmed_effort and not await self.set_effort(effort):
            return False
        return True


@dataclass(frozen=True, slots=True)
class Capabilities:
    """Opening a new conversation is required; these are the optional operations."""

    resume: bool = False
    select_model: bool = False  # Pass a model when opening, not switch an open conversation.
    interrupt_timeout: float | None = None  # None means interruption is not supported.
    # FULL may only be advertised if the adapter can enable full access for the current and all later actions
    # on this connection. An automatic yes while restrictions remain in place is not FULL. Never save FULL
    # in vendor resume state or carry it to another connection, including one that resumes this session.
    # FULL also includes the ONCE behavior.
    foreground_approval: ApprovalCapability | None = None
    # The adapter supports the operator_approval contract in OpenOptions (vendor automatic mode), including
    # FULL when foreground_approval is FULL, without imposing a foreground decision deadline.
    operator_approval: bool = False
    user_questions: bool = False  # Supports the independent question callback in OpenOptions.
    # A daemon may explicitly delegate vendor-managed, read-only tools without escalation.
    # Such adapters must enforce the restriction themselves; this is not the host's no-tools `deny` mode.
    daemon_read_only: bool = False
    # The adapter can bind the three broker messaging tools through its host.
    daemon_messaging: bool = False
    # Discover and confirm exact effort choices without a prompt, for the chosen model and vendor binding.
    select_effort: bool = False
    # Accept and confirm an explicit effort on open, without offering non-mutating option discovery.
    open_effort: bool = False
    # Discover effort on an actual conversation opened before its first turn, not a disposable probe.
    # The handle must be resumable before prompting, including with tools registered on resume.
    bound_effort: bool = False
    # Explicit modes; support does not widen a saved permission or change the default.
    daemon_workspace_write: bool = False
    daemon_plan: bool = False
    text_only: bool = False
    daemon_posix_only: bool = False
    # An unused vendor conversation has no resume state. Submitted turns require the saved handle.
    resume_after_first_turn: bool = False
    # Foreground host must interrupt and drain instead of only cancelling the stream.
    foreground_interrupt: bool = False
    # Foreground opt-ins, independent of daemon permissions. Workspace-write requires a live approval capability.
    foreground_workspace_write: bool = False
    foreground_plan: bool = False
    # A foreground turn can host scoped broker tools and receive ordinary relayed text.
    # This advertises support, not permission to run a broker-initiated turn.
    foreground_broker: bool = False
    # A resumed foreground conversation can register broker tools again. False keeps the first turn's tool set.
    foreground_resume_tools: bool = True
    # The adapter emits provisional AssistantPreview deltas during a foreground turn.
    foreground_preview: bool = False


HARNESS_ID_MAX = 40


@dataclass(frozen=True, slots=True)
class HarnessModel:
    """An advertised model; the ID contains no whitespace or colon."""

    id: str
    label: str
    efforts: tuple[EffortOption, ...] = ()
    default_effort: str | None = None
    supports_effort: bool | None = None


@dataclass(frozen=True, slots=True)
class HarnessCommand:
    """A slash command offered by a harness; ``name`` starts with ``/`` and has no whitespace."""

    name: str
    description: str = ""
    hint: str = ""


@dataclass(frozen=True, slots=True)
class HarnessMention:
    """An ``@`` resource offered by a harness; ``token`` starts with ``@`` and has no whitespace."""

    token: str
    description: str = ""
    kind: str = "file"


@dataclass(frozen=True, slots=True)
class HarnessInputCatalog:
    """Workspace-scoped slash commands and ``@`` resources discovered for a harness."""

    commands: tuple[HarnessCommand, ...] = ()
    mentions: tuple[HarnessMention, ...] = ()


@dataclass(frozen=True, slots=True)
class HarnessCatalog:
    """Combined workspace model and input catalog returned by a single discovery probe."""

    models: tuple[HarnessModel, ...] = ()
    input: HarnessInputCatalog = HarnessInputCatalog()


@dataclass(frozen=True, slots=True)
class HarnessDescriptor:
    """Catalog for a harness, usable without importing or constructing its adapter.

    The ID is a stable lowercase alphanumeric slug (up to ``HARNESS_ID_MAX`` characters, with hyphen or underscore separators).
    The catalog lists advertised opening models;
    the adapter may accept other model IDs through its programmatic interface.
    """

    id: str
    title: str
    capabilities: Capabilities
    models: tuple[HarnessModel, ...] = ()
    startup_timeout: float = 30.0
    commands: tuple[HarnessCommand, ...] = ()


@dataclass(frozen=True, slots=True)
class HarnessRegistration:
    """Value published under the descriptor ID in the ``zettcode.harnesses`` entry-point group.

    The entry-point module must not import the vendor runtime. The host calls the factory
    only when it needs an adapter to open a conversation. The optional discovery hooks read
    the selectable models and input catalog for a workspace without starting a conversation or
    sending a prompt. Returning empty results or failing leaves the descriptor's fallback catalog
    in place.
    """

    descriptor: HarnessDescriptor
    factory: Callable[[], Harness]
    discover_models: Callable[[Path], Awaitable[tuple[HarnessModel, ...]]] | None = None
    discover_input: Callable[[Path], Awaitable[HarnessInputCatalog]] | None = None
    discover_catalog: Callable[[Path], Awaitable[HarnessCatalog]] | None = None
    discover_quota: Callable[[Path], Awaitable[HarnessQuota | None]] | None = None


class Harness(ABC):
    id: str
    title: str
    capabilities: Capabilities

    @abstractmethod
    def open(self, options: OpenOptions) -> AbstractAsyncContextManager[Conversation]:
        """Open and close the vendor connection in the caller's task."""

    async def effort_options(self, options: OpenOptions) -> EffortOptions:
        """Discover or confirm effort without running a prompt or changing persistent vendor defaults.

        With no requested effort, report the selectable levels for the exact model/profile. With an effort,
        revalidate it and return it as ``current`` only after exact vendor acknowledgement on a connection
        the next open can reproduce. For a bound conversation this must use its exact handle, never a new one.
        For an unbound draft a probe must not create a durable conversation. Close the probe before returning;
        on error or cancellation the next open must still be able to apply the previous selection.
        """
        raise HarnessUnavailable("configuration", f"{self.title} does not support selecting reasoning effort")
