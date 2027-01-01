"""The shapes the HTTP API promises, so a client has a schema and not a guess.

These are the server's own types. The SDK's values are converted into them at the edge (see
:mod:`zettcode.server.serialize`), which keeps the wire format a decision of this package: the SDK may gain a field
without changing what a client sees, and a field is only published when it is meant.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from zettcode.session_mode import MODE_GENERAL, normalize_bot_id, normalize_session_mode

#: The shell permission levels, as the SDK names them.
PermissionName = Literal["deny", "ask", "safe", "full"]

#: What a client may send for one: ``auto``, the old name of ``full``, is still taken and answered as ``full``.
PermissionInput = Literal["deny", "ask", "safe", "full", "auto"]

#: How a run answers the shell commands the model asks to run.
ApprovalMode = Literal["deny", "auto", "commands", "ask"]

#: Whether a question the model asks waits for the client.
QuestionMode = Literal["ask", "decline"]


class ApprovalPolicy(BaseModel):
    """The rule a run answers shell approvals with.

    A run over HTTP is unattended unless the client stays in the conversation: the agent is suspended inside the shell
    tool until the request is answered. ``deny`` refuses every command (the default), ``auto`` approves every one, and
    ``commands`` approves only the commands named and refuses the rest. ``ask`` leaves each one to the client: it
    arrives in the stream as ``approval_requested`` and is answered with ``POST /runs/approvals``, or denied once
    ``answer_timeout`` runs out.

    Attributes:
        mode: Which rule applies.
        commands: The commands ``commands`` approves, such as ``"git status"``. A command matches when it is one of
            them or continues one with arguments; one holding a shell character (``;``, ``|``, ``&&``) never matches.
    """

    mode: ApprovalMode = "deny"
    commands: list[str] = Field(default_factory=list)


class RunOptions(BaseModel):
    """What every run answers with, whether it starts a prompt or continues an interrupted one.

    Attributes:
        approvals: How shell commands the model asks to run are answered.
        questions: ``ask`` sends a question the model asks down the stream and waits for
            ``POST /runs/questions`` with no deadline; ``decline`` tells the model the reader is not there.
        timeout: Seconds the whole run may take before it is stopped, or ``None`` for no deadline.
        answer_timeout: Seconds an ``ask`` approval waits for the client before the safe default is applied
            (deny), so a client that went away cannot hang a command. A question waits for its answer instead.
        keep_events: Include every event in the final result as well, as the SDK's ``keep_events`` does.
    """

    approvals: ApprovalPolicy = Field(default_factory=ApprovalPolicy)
    questions: QuestionMode = "decline"
    timeout: float | None = Field(default=None, gt=0)
    answer_timeout: float | None = Field(default=300.0, gt=0, le=3600)
    keep_events: bool = False
    session_id: str | None = None


class ImageIn(BaseModel):
    """An image sent with a prompt, base64 encoded.

    Attributes:
        data: The file's bytes, base64 encoded (no data-URL prefix).
        media_type: ``image/png``, ``image/jpeg``, ``image/gif`` or ``image/webp``.
    """

    data: str = Field(min_length=1)
    media_type: str = Field(min_length=1)


class PromptRequest(RunOptions):
    """One prompt, streamed as it runs.

    Attributes:
        text: What to ask the agent; ``@path`` references are resolved when ``mentions`` is on.
        images: Pictures for a model that takes them.
        mentions: Resolve ``@`` references in the text, as the terminal does.
        instructions: What the model reads after ``text`` and the conversation does not show — what a command's
            preset is, when the reader typed ``/code-review`` and the model reads the brief.
        cache: How the turn may use the provider's prompt cache. ``None`` is the default, which is ``"read_write"``.
    """

    text: str = Field(min_length=1)
    images: list[ImageIn] = Field(default_factory=list)
    mentions: bool = True
    instructions: str | None = None
    #: One of the three words, checked here: a typo is a 422 before a run starts, not an error frame mid-stream.
    cache: Literal["off", "read", "read_write"] | None = None


class CommandIn(BaseModel):
    """One run of a command the plugins registered for every front end.

    Attributes:
        argument: What was typed after the command's name.
        session_id: Optional target session id; defaults to the current slot.
    """

    argument: str = ""
    session_id: str | None = None


class CommandOut(BaseModel):
    """What a command answered with: words, a document, or a prompt to run next.

    Attributes:
        message: Markdown for the conversation.
        notification: A one-line remark, when the command has one.
        prompt: The text to send as ``POST /prompts`` when the command is a preset for a turn; empty otherwise.
        shown: What the conversation should show for that turn, which is the command as typed.
        markdown: A Markdown document for the client to show in a view of its own; empty when there is none.
        cache: The cache mode the preset's turn should run with; empty when the command has no preference.
    """

    message: str = ""
    notification: str = ""
    prompt: str = ""
    shown: str = ""
    markdown: str = ""
    cache: str = ""


class CommandInfoOut(BaseModel):
    """One command every front end can run, as the list names it.

    Attributes:
        name: How it is typed, with its leading slash.
        summary: One line, for a menu.
        when_busy: What a front end does while a request is in flight. The terminal's ``"prompt"`` policy
            is advertised to HTTP clients as ``"queue"``.
        subcommands: The words it takes first, for a menu that offers them.
        needs_more: The words that cannot be run alone: a menu that picks one fills it in and waits for the rest.
    """

    name: str
    summary: str
    when_busy: str = "refuse"
    subcommands: list[str] = Field(default_factory=list)
    needs_more: list[str] = Field(default_factory=list)


class CommandsOut(BaseModel):
    """The commands every front end can run, in the order the plugins registered them."""

    commands: list[CommandInfoOut] = Field(default_factory=list)


class ResumeRequest(RunOptions):
    """Continue the request that was interrupted; nothing is asked, so only the answers are named."""


class HealthOut(BaseModel):
    """What ``/health`` answers: the process is up, and what it has to work with."""

    status: Literal["ok"] = "ok"
    version: str
    workspace: str
    #: Whether a model is configured, so a prompt can run. A fresh machine is ``false`` until ``POST /models``.
    ready: bool = False
    session: str | None = None
    models: int = 0
    busy: bool


class UsageOut(BaseModel):
    """Token counts, for the session or for one run."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    seconds: float = 0.0
    requests: int = 0
    context_tokens: int = 0
    cache_reported: bool = True

    @property
    def total_tokens(self) -> int:
        """Return input plus output, as the SDK's ``Usage.total_tokens``."""
        return self.input_tokens + self.output_tokens


class ModelOut(BaseModel):
    """One configured model."""

    name: str
    model: str
    context_window: int
    multimodal: bool
    efforts: list[str]
    active: bool = False
    compact_percent: float = 80.0
    web_search: bool = False
    web_search_name: str | None = None
    display_model: str | None = None
    base_url: str | None = None
    api: str = "chat"
    temperature: float | None = None
    can_search: bool = True
    search_name: str = ""
    provider: str | None = None
    token_env: str | None = None


class ModelsOut(BaseModel):
    """Every configured model, and which one a run would use."""

    models: list[ModelOut]
    current: str | None = None


class SettingsOut(BaseModel):
    """The model, reasoning effort, permission and harness a run starts with."""

    model: ModelOut
    effort: str
    efforts: list[str]
    permission: PermissionName
    permissions: list[str]
    harness: bool = False
    unsaved: str | None = None


class SettingsUpdate(BaseModel):
    """A change to what a run starts with; every field left out stays as it is."""

    model: str | None = None
    effort: str | None = None
    permission: PermissionInput | None = None
    harness: bool | None = None
    compact_percent: float | None = Field(default=None, gt=0, le=100)
    session_id: str | None = None


class ModelCreate(BaseModel):
    """One model to write into the configuration file.

    The keys are the file's own, so what is added here is what ``/config add`` writes and what the terminal reads.
    A token may be left out when the environment names one (``OPENAI_API_KEY``, ``ANTHROPIC_API_KEY``).
    """

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    token: str | None = None
    display_model: str | None = None
    base_url: str | None = None
    anthropic: bool = False
    responses_api: bool = False
    chat: bool = False
    multimodal: bool = False
    temperature: float | None = Field(default=None, ge=0, le=2)
    web_search: bool = False
    web_search_name: str | None = None
    context_window: int | None = Field(default=None, ge=1)
    compact_percent: float | None = Field(default=None, gt=0, le=100)
    reasoning_efforts: list[str] = Field(default_factory=list)

    def entry(self) -> dict[str, object]:
        """Return the file keys to write, leaving out what was not given."""
        data = self.model_dump(exclude_none=True)
        for flag in ("anthropic", "responses_api", "chat", "multimodal", "web_search"):
            if not data.get(flag):
                data.pop(flag, None)
        if not data.get("reasoning_efforts"):
            data.pop("reasoning_efforts", None)
        return data


class ModelUpdate(BaseModel):
    """Changes to one configured model; a key left out stays as it is, and the token is kept.

    A key sent as ``null`` is removed from the entry, for the keys that can be left out of one (everything but the
    model id and the token): ``"temperature": null`` goes back to the provider's own, and ``"anthropic": null`` takes
    the flag out of the file instead of leaving ``anthropic = false`` in it.
    """

    model_config = ConfigDict(extra="forbid")

    model: str | None = Field(default=None, min_length=1)
    token: str | None = None
    display_model: str | None = None
    base_url: str | None = None
    anthropic: bool | None = None
    responses_api: bool | None = None
    chat: bool | None = None
    multimodal: bool | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    web_search: bool | None = None
    web_search_name: str | None = None
    context_window: int | None = Field(default=None, ge=1)
    compact_percent: float | None = Field(default=None, gt=0, le=100)
    reasoning_efforts: list[str] | None = None

    def changes(self) -> dict[str, object]:
        """Return the keys the request set, as the file writes them; ``None`` stands for "remove it"."""
        sent = self.model_dump(exclude_unset=True)
        return {key: value for key, value in sent.items() if value is not None or key not in ("model", "token")}


class SessionOut(BaseModel):
    """One stored session, as a list shows it."""

    id: str
    title: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    current: bool = False
    running: bool = False
    mode: str = MODE_GENERAL
    bot_id: str | None = None


class SessionsOut(BaseModel):
    """The stored sessions, most recently active first."""

    sessions: list[SessionOut]


class CurrentSessionOut(BaseModel):
    """The conversation the next prompt continues."""

    id: str
    title: str | None = None
    locked: bool = False
    usage: UsageOut
    mode: str = MODE_GENERAL
    bot_id: str | None = None


class SessionStateOut(BaseModel):
    """Whether a session is open in this process, and its live state when it is.

    A probe that never opens a stored conversation: when the server holds no slot for ``id``, ``open`` is false and
    only the lock state is filled in, so a front end can check the lock without reading the session's file.
    """

    id: str
    open: bool = False
    locked: bool = False
    usage: UsageOut | None = None
    mode: str | None = None
    bot_id: str | None = None


class SessionCreate(BaseModel):
    """The body of a new session: a name for it, or none until one is written."""

    title: str | None = Field(default=None, max_length=500)
    pin: bool = False
    mode: str = MODE_GENERAL
    bot_id: str | None = None

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, value: str) -> str:
        return normalize_session_mode(value)

    @field_validator("bot_id")
    @classmethod
    def _validate_bot_id(cls, value: str | None) -> str | None:
        return normalize_bot_id(value)


class SessionOpen(BaseModel):
    """The body of opening a session: whether the caller holds the opened slot open."""

    pin: bool = False


class SessionModeUpdate(BaseModel):
    """Update the operating mode and optional owning Bot identity of a session."""

    mode: str = Field(min_length=1)
    bot_id: str | None = None


class RenameRequest(BaseModel):
    """A new name for a session."""

    title: str = Field(min_length=1, max_length=500)
    session_id: str | None = None


class ToolOut(BaseModel):
    """One tool call and how it ended."""

    call_id: str
    name: str
    arguments: dict[str, object] = Field(default_factory=dict)
    output: str = ""
    ok: bool = True
    skipped: bool = False


class RelayOut(BaseModel):
    """Relay provenance for a stored message sent from another session or external source."""

    sender_id: str
    sender: str
    via: str = "agent"
    hops: int = 1
    group: str = ""


class MessageOut(BaseModel):
    """One message of a stored conversation."""

    role: str
    text: str
    tool_calls: list[ToolOut] = Field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None
    ok: bool = True
    images: int = 0
    pictures: list[ImageIn] = Field(default_factory=list)
    usage: UsageOut | None = None
    seconds: float = 0.0
    relay: RelayOut | None = None


class HistoryOut(BaseModel):
    """A stored conversation, oldest message first."""

    messages: list[MessageOut]


class NodeCursorOut(BaseModel):
    """Exclusive byte boundary for paginating stored session nodes."""

    session_id: str
    offset: int


class TreeNodeOut(BaseModel):
    """One stored conversation node, as ``/rewind`` inspects it."""

    id: str
    parent_id: str | None = None
    message: MessageOut | None = None
    active: bool | None = None
    in_context: bool = True
    created_at: datetime | None = None


class NodesPageOut(BaseModel):
    """One demand-loaded page of stored conversation nodes."""

    nodes: list[TreeNodeOut] = Field(default_factory=list)
    cursor: NodeCursorOut | None = None


class RewindRequest(BaseModel):
    """Select an earlier node as the active conversation head (``null`` for empty root)."""

    message_id: str | None = None
    session_id: str | None = None


class RewindOut(BaseModel):
    """Whether rewinding changed the active conversation head."""

    changed: bool


class CompactionOut(BaseModel):
    """A compaction: how much was folded into the summary, and how much was kept."""

    applied: bool
    summary: str = ""
    compressed: int = 0
    kept: int = 0


class ContextShareOut(BaseModel):
    """One source filling the context window."""

    name: str
    tokens: int
    items: int = 0


class ContextOut(BaseModel):
    """How full the context window is, and what is filling it."""

    window: int
    used: int
    measured_by: str
    shares: list[ContextShareOut] = Field(default_factory=list)
    partial: bool = False
    from_provider: bool = False


class ResultOut(BaseModel):
    """What a finished run came to."""

    text: str
    session_id: str
    usage: UsageOut
    tools: list[ToolOut] = Field(default_factory=list)
    stop: str | None = None
    stop_message: str | None = None
    questions: list[str] = Field(default_factory=list)


class CancelledOut(BaseModel):
    """Whether there was a run to stop."""

    cancelled: bool


class ClosedOut(BaseModel):
    """Whether a session slot was open and closed."""

    closed: bool


class DeletedOut(BaseModel):
    """Whether a stored session was deleted from disk."""

    deleted: bool


class PinnedOut(BaseModel):
    """Whether a session slot is open and pinned against idle tidying."""

    pinned: bool


class ApprovalAnswer(BaseModel):
    """The client's answer to one shell approval the run is waiting on.

    Attributes:
        call_id: The ``call_id`` of the ``approval_requested`` frame.
        approve: Run the command, or refuse it.
        remember: Let the same kind of command run unasked for the rest of the run.
    """

    call_id: str = Field(min_length=1)
    approve: bool = Field(strict=True)
    remember: bool = Field(strict=True, default=False)
    session_id: str | None = None


class QuestionAnswer(BaseModel):
    """The client's answer to one question the model asked.

    Attributes:
        call_id: The ``call_id`` of the ``question_asked`` frame.
        answer: The text to send the model; ``null`` declines the question.
    """

    call_id: str = Field(min_length=1)
    answer: str | None = None
    session_id: str | None = None


class SteerIn(BaseModel):
    """A message for the run in progress.

    Attributes:
        text: What to tell it; ``@path`` references are resolved when ``mentions`` is on.
        images: Pictures for a model that takes them.
        mentions: Resolve ``@`` references in the text, as a prompt does.
    """

    text: str = Field(min_length=1)
    images: list[ImageIn] = Field(default_factory=list)
    mentions: bool = False
    session_id: str | None = None


class SteeredOut(BaseModel):
    """Whether a running request took the message, and the text the run reports it by.

    ``text`` is what the ``steered`` event that follows carries, so a client that shows the message as waiting can
    match it; it is null when nothing took the message.
    """

    steered: bool
    text: str | None = None


class PendingOut(BaseModel):
    """The approval or question a run is waiting on, so a reconnecting client can answer it."""

    kind: Literal["approval", "question"]
    call_id: str
    command: str | None = None
    work_dir: str | None = None
    timeout_seconds: int | None = None
    remember_supported: bool = False
    question: str | None = None
    options: list[str] = Field(default_factory=list)
    allow_multiple: bool = False


class RunStateOut(BaseModel):
    """Whether a run is going, and what it waits on if it is."""

    running: bool
    pending: PendingOut | None = None


class ResolvedOut(BaseModel):
    """Whether an answer reached the request it named."""

    resolved: bool


class ResumableOut(BaseModel):
    """Where the conversation was interrupted, and what continuing would do."""

    resumable: bool
    kind: str | None = None
    description: str | None = None


class SideQuestionRequest(BaseModel):
    """A question answered on the side: it never joins the conversation.

    Attributes:
        question: What to ask.
        timeout: Seconds to wait for the answer, or ``None`` for no deadline.
        cache: Optional prompt-cache mode (defaults to ``"read"`` on the SDK).
        origin: Optional caller tag (e.g. ``"recap"`` so resumed transcripts skip it).
    """

    question: str = Field(min_length=1)
    timeout: float | None = Field(default=None, gt=0)
    cache: Literal["off", "read", "read_write"] | None = None
    origin: str | None = None
    session_id: str | None = None
    ephemeral: bool = False


class AnswerOut(BaseModel):
    """The answer to a side question."""

    answer: str


class PluginOut(BaseModel):
    """One plugin as a list of them shows it.

    Attributes:
        name: What the plugin calls itself.
        origin: The entry-point name it is published under, and the name a switch is written with.
        required: The program cannot run without it, so there is no switch.
        enabled: Whether the next start does its work. A switch is a promise about that start, not this process.
        failure: Why it could not load in this process, or empty when it did.
        setting: The configuration key that decides the plugin (``"skills.enabled"``), or empty for one that
            `[plugins] disable` holds.
        switchable: Whether there is a switch to draw; a panel shows the rest without one and says ``why``.
        why: Why it cannot be switched, when it cannot; empty otherwise.
        note: What else a panel should say — a plugin that lost its name to one loaded before it has no switch and is
            not a failure, and this says why.
        description: What the plugin adds, in one line. Derived, not stored: its own once the plugin has loaded, the
            summary its distribution declares otherwise (a sentence about the distribution the row names). Empty when
            neither says anything.
    """

    name: str
    origin: str
    required: bool = False
    enabled: bool = True
    failure: str = ""
    setting: str = ""
    switchable: bool = True
    why: str = ""
    note: str = ""
    description: str = ""


class TriggerOut(BaseModel):
    """Where one trigger a plugin registered is.

    Attributes:
        name: The trigger's name.
        scope: ``"process"`` (one per process) or ``"machine"`` (one on the whole machine).
        state: ``pending``, ``standby`` (another process holds the machine's lock), ``running``, ``skipped``
            (another runtime in this process runs it), ``finished``, ``failed`` or ``stopped``.
        detail: Why, for ``standby``, ``skipped`` and ``failed``; empty otherwise.
    """

    name: str
    scope: str
    state: str
    detail: str = ""


class PluginsOut(BaseModel):
    """The plugins this server loaded, what refused to load, every one a switch can reach, and its triggers."""

    loaded: list[str]
    failures: list[str]
    entries: list[PluginOut] = Field(default_factory=list)
    triggers: list[TriggerOut] = Field(default_factory=list)


class PluginSwitchIn(BaseModel):
    """Turn one plugin on or off for the next start.

    Attributes:
        enabled: True to load it next time, False to leave it out.
    """

    enabled: bool


class MentionOut(BaseModel):
    """One ``@`` resource a prompt can carry, as a completion menu lists it."""

    token: str
    kind: str
    name: str
    description: str


class MentionsOut(BaseModel):
    """The ``@`` resources matching what was typed."""

    mentions: list[MentionOut]


class InboxMessageOut(BaseModel):
    """A message another session sent, waiting for this chat to answer it."""

    id: str
    sender_id: str
    sender: str
    text: str
    via: str
    hops: int
    session_id: str | None = None
    group: str | None = None
    images: list[ImageIn] | None = None


class InboxOut(BaseModel):
    """The messages waiting to be answered, oldest first."""

    messages: list[InboxMessageOut]


class TotalsOut(BaseModel):
    """Token counters added up over some replies, as the usage ledger records them."""

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    cache_share: float | None = None
    cache_reported: bool = True
    cache_write_tokens: int = 0
    duration_ns: int = 0
    reasoning_duration_ns: int = 0
    timed_output_tokens: int = 0
    timed_duration_ns: int = 0
    ttft_ns_sum: int = 0
    ttft_count: int = 0


class ModelTotalsOut(BaseModel):
    """What one model was charged across the workspace."""

    model: str
    tokens: TotalsOut


class DayWorkspaceTotalsOut(BaseModel):
    """What one workspace spent on one day."""

    workspace: str
    tokens: TotalsOut


class DayHourTotalsOut(BaseModel):
    """Tokens spent in one local hour of a day."""

    hour: int
    tokens: int


class DayTotalsOut(BaseModel):
    """What one day spent across the workspace, with optional per-model, workspace and hour breakdowns."""

    day: date
    tokens: TotalsOut
    models: list[ModelTotalsOut] = Field(default_factory=list)
    workspaces: list[DayWorkspaceTotalsOut] = Field(default_factory=list)
    hours: list[DayHourTotalsOut] = Field(default_factory=list)


class SessionTotalsOut(BaseModel):
    """One session in the workspace's usage."""

    id: str
    title: str | None = None
    started: datetime
    updated: datetime
    tokens: TotalsOut
    models: list[str] = Field(default_factory=list)
    entries: int = 0
    workspace: str | None = None
    days: list[DayTotalsOut] = Field(default_factory=list)


class WorkspaceUsageOut(BaseModel):
    """What the workspace's stored sessions have spent, as the terminal's ``/usage`` page shows it."""

    sessions: list[SessionTotalsOut]
    models: list[ModelTotalsOut]
    days: list[DayTotalsOut]
    total: TotalsOut


class WorkspaceTotalsOut(BaseModel):
    """What one workspace spent across its sessions, in the global usage view."""

    workspace: str
    sessions: int
    started: datetime | None = None
    updated: datetime | None = None
    tokens: TotalsOut
    models: list[str] = Field(default_factory=list)
    model_totals: list[ModelTotalsOut] = Field(default_factory=list)
    days: list[DayTotalsOut] = Field(default_factory=list)


class GlobalUsageOut(BaseModel):
    """What every owned workspace under the store root has spent, as the terminal's ``/usage`` page shows it."""

    workspaces: list[WorkspaceTotalsOut]
    sessions: list[SessionTotalsOut]
    models: list[ModelTotalsOut]
    days: list[DayTotalsOut]
    total: TotalsOut


class SessionStatsOut(BaseModel):
    """The totals one row of the terminal's ``/resume`` panel shows."""

    id: str
    entries: int = 0
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    cache_share: float | None = None
    timed_output_tokens: int = 0
    timed_duration_ns: int = 0
    tokens_per_second: float | None = None


class SessionStatsListOut(BaseModel):
    """The stored totals of the sessions asked for."""

    stats: list[SessionStatsOut]


class SelfCompactionOut(BaseModel):
    """Whether the model may compact this session itself, and the session's own choice."""

    choice: bool | None = None
    effective: bool


class SelfCompactionUpdate(BaseModel):
    """A choice about self-compaction: ``true``, ``false``, or ``null`` to follow the configuration."""

    choice: bool | None = Field(default=None, strict=True)


class ModelCheckOut(BaseModel):
    """One model asked one short question by ``/doctor``."""

    model: str
    model_id: str
    ok: bool
    seconds: float
    detail: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None


class DoctorOut(BaseModel):
    """Every configured model, and whether it answers."""

    checks: list[ModelCheckOut]


class DoctorRequest(BaseModel):
    """How long each model may take to answer."""

    timeout: float = Field(default=30.0, gt=0, le=300)


class SendIn(BaseModel):
    """A message to another ZettCode session."""

    to: str = Field(min_length=1, description="The session's handle, or its id")
    text: str = Field(min_length=1, description="What to say")
    mode: Literal["steer", "followup"] = Field(
        default="steer",
        description="What a busy recipient does with it: steer its running request (the default), or wait until it ends",
    )


class SentOut(BaseModel):
    """Who took the message, and what will become of it."""

    to: str
    disposition: str


class ErrorOut(BaseModel):
    """A failure, in a shape a client can branch on.

    Attributes:
        error: A stable code: ``not_found``, ``busy``, ``locked``, ``invalid``, ``timeout``, ``run``, ``internal``.
        message: The sentence the SDK gave, which is the one the terminal would show.
    """

    error: str
    message: str


class HarnessRepositoryOut(BaseModel):
    """One repository of a library harness: what its manifest says and the files in it."""

    name: str
    version: str = ""
    description: str = ""
    tools: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    error: str = ""
    file_count: int = 0


class HarnessOut(BaseModel):
    """One harness of the user-level library.

    Attributes:
        name: The library name.
        origin: Where it came from (``owner/repo@ref``, ``fork of x``, ``local``).
        commit: The commit it was installed at, or empty.
        state: ``ok``, ``changed``, ``missing`` or ``damaged`` (``UPDATE_STATES`` in the engine, pinned by a test), or
            empty in the list of all harnesses, where reading it would take every byte of every one.
        in_use: Whether ``[harness] use`` names it.
        repositories: What is in it.
    """

    name: str
    origin: str
    commit: str = ""
    state: Literal["", "ok", "changed", "missing", "damaged"] = ""
    in_use: bool = False
    repositories: list[HarnessRepositoryOut] = Field(default_factory=list)


class HarnessesOut(BaseModel):
    """The harnesses of the library, by name."""

    harnesses: list[HarnessOut]


class HarnessAddPreviewIn(BaseModel):
    """Ask what installing a GitHub repository would bring, without keeping anything.

    Attributes:
        source: ``owner/repo``, ``owner/repo@ref`` or a GitHub URL.
        name: The name to keep it under; empty for the repository's own.
    """

    model_config = ConfigDict(extra="forbid")

    source: str
    name: str = ""


class HarnessUpdatePreviewIn(BaseModel):
    """Ask what updating a harness would change, without keeping anything.

    Attributes:
        force: Preview an update the library would refuse (changed files, a missing repository, a damaged record).
    """

    model_config = ConfigDict(extra="forbid")

    force: bool = False


class HarnessPreviewOut(BaseModel):
    """A download inspected and not yet kept; the call that keeps it sends ``commit`` and ``digest`` back."""

    action: Literal["add", "update"]
    name: str
    source: str
    commit: str
    digest: str
    version: str = ""
    description: str = ""
    tools: list[str] = Field(default_factory=list)
    banned: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    size: int = 0
    changes: list[str] = Field(default_factory=list)
    up_to_date: bool = False
    caution: str = ""
    links: dict[str, str] = Field(default_factory=dict)


class HarnessAddIn(BaseModel):
    """Keep what an install preview showed: the ``commit`` and ``digest`` it reported, and what it was asked about.

    ``source`` and ``name`` are not part of what was inspected: the download is made again from ``source`` at
    ``commit`` and kept under ``name`` only when its digest is the one that was shown.
    """

    model_config = ConfigDict(extra="forbid")

    source: str
    name: str = ""
    commit: str
    digest: str


class HarnessUpdateIn(BaseModel):
    """Keep what an update preview showed: the ``commit`` and ``digest`` it reported, and whether it was forced."""

    model_config = ConfigDict(extra="forbid")

    commit: str
    digest: str
    force: bool = False


class HarnessForkIn(BaseModel):
    """Copy a harness under a new name."""

    model_config = ConfigDict(extra="forbid")

    name: str


class BotRoleOut(BaseModel):
    """One registered Bot role template available for creating Bots."""

    name: str
    title: str
    description: str
    default_worker_permission: PermissionName = "full"
    default_max_concurrency: int = 5


class BotRolesOut(BaseModel):
    """All Bot role templates contributed by installed plugins."""

    roles: list[BotRoleOut] = Field(default_factory=list)


class BotTaskCountsOut(BaseModel):
    """Task status counts for one Bot."""

    running: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0
    total: int = 0


class BotOut(BaseModel):
    """One registered first-class Bot and its live task counts."""

    bot_id: str
    name: str
    workspace: str
    role: str = "orchestrator"
    session_id: str | None = None
    worker_permission: PermissionName = "full"
    max_concurrency: int = 5
    model: str | None = None
    effort: str | None = None
    custom_prompt: str = ""
    base_branch: str | None = None
    pinned: bool = False
    deleting: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0
    counts: BotTaskCountsOut = Field(default_factory=BotTaskCountsOut)


class BotsOut(BaseModel):
    """All registered Bots."""

    bots: list[BotOut] = Field(default_factory=list)


class BotCreate(BaseModel):
    """Create a registered Bot."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    workspace: str | None = None
    bot_id: str | None = None
    role: str = "orchestrator"
    session_id: str | None = None
    worker_permission: PermissionInput = "full"
    max_concurrency: int = Field(default=5, ge=1, le=32)
    model: str | None = None
    effort: str | None = None
    custom_prompt: str = ""
    base_branch: str | None = None
    pinned: bool = False

    @field_validator("bot_id", mode="before")
    @classmethod
    def _validate_bot_id(cls, value: str | None) -> str | None:
        return normalize_bot_id(value)


class BotUpdate(BaseModel):
    """Update fields on an existing Bot."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    workspace: str | None = None
    role: str | None = None
    session_id: str | None = None
    worker_permission: PermissionInput | None = None
    max_concurrency: int | None = Field(default=None, ge=1, le=32)
    model: str | None = None
    effort: str | None = None
    custom_prompt: str | None = None
    base_branch: str | None = None
    pinned: bool | None = None

    @field_validator(
        "name",
        "workspace",
        "role",
        "worker_permission",
        "max_concurrency",
        "custom_prompt",
        "pinned",
        mode="before",
    )
    @classmethod
    def _reject_explicit_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("Field cannot be null")
        return value


BotTaskStatusName = Literal["running", "completed", "failed", "cancelled"]


class BotTaskOut(BaseModel):
    """One worktree-dispatched task tracked in a Bot's ledger."""

    task_id: str
    bot_id: str
    title: str
    prompt: str
    status: BotTaskStatusName = "running"
    note: str = ""
    branch: str = ""
    base_ref: str | None = None
    worktree_path: str | None = None
    daemon_session_id: str | None = None
    permission: PermissionName | None = None
    model: str | None = None
    effort: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0


class BotTasksOut(BaseModel):
    """All (or filtered) tasks for one Bot alongside status counts."""

    bot_id: str
    counts: BotTaskCountsOut
    tasks: list[BotTaskOut] = Field(default_factory=list)


class BotTaskCreate(BaseModel):
    """Dispatch a new worktree task for a Bot."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    branch: str | None = None
    base_ref: str | None = None
    permission: PermissionInput | None = None
    model: str | None = None
    effort: str | None = None


class BotTaskUpdate(BaseModel):
    """Update the Bot-managed status and/or note of one task."""

    model_config = ConfigDict(extra="forbid")

    status: BotTaskStatusName | None = None
    note: str | None = None

    @field_validator("status", "note", mode="before")
    @classmethod
    def _reject_explicit_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("Field cannot be null")
        return value


class BotTaskCancelIn(BaseModel):
    """Optional worktree cleanup flag when cancelling a task."""

    model_config = ConfigDict(extra="forbid")

    cleanup_worktree: bool = False
