"""The plain values the SDK hands back.

Every one is a frozen dataclass owned by the SDK, not a view of an internal class, so the program does not break
when the application reorganizes its inside, and every one can be built by hand in a test. They carry no behaviour
beyond arithmetic on their own fields.
"""

from __future__ import annotations

import mimetypes
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

from zettcode.engine.inbox import WaitingLike
from zettcode.modes import MODE_STEER
from zettcode.session_mode import MODE_GENERAL
from zettcode.wire import HARNESS_ZETTCODE, BranchCache, RosterPeer, SessionCache, branch_cache_rate

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from .events import Event

#: How one request may use the provider's prompt cache. ``"read_write"`` (the default) extends the cached prefix,
#: ``"read"`` reuses a warm one without marking this request's own content for caching, and ``"off"`` sends no cache
#: directive at all. What a provider can honour is its own: one that caches automatically has no client-side write
#: control, so ``"read"`` and ``"read_write"`` are the same there and ``"off"`` only drops a routing key.
CacheMode: TypeAlias = Literal["off", "read", "read_write"]

__all__ = [
    "CacheMode",
    "DIRECT_EMPTY",
    "DIRECT_FAILED",
    "DIRECT_UNFINISHED",
    "Compaction",
    "ContextReport",
    "ContextShare",
    "DaemonInfo",
    "DayTotals",
    "Delivered",
    "HarnessEntry",
    "HarnessPreview",
    "HarnessRepository",
    "Image",
    "IncomingMessage",
    "MentionInfo",
    "Message",
    "ModelCheck",
    "ModelInfo",
    "ModelTotals",
    "Peer",
    "PluginEntry",
    "Receipt",
    "Relay",
    "ResumeInfo",
    "RunResult",
    "SendLimits",
    "SessionInfo",
    "SessionStatsInfo",
    "SessionTotals",
    "StoredSession",
    "StreamEvent",
    "TaskInfo",
    "ToolCallInfo",
    "ToolRecord",
    "Totals",
    "Usage",
    "WorkspaceUsage",
    "brief_of",
    "is_direct_notice",
]

#: Media types a model accepts as an image; anything else is rejected before it reaches the provider.
IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


@dataclass(frozen=True, slots=True)
class Usage:
    """Token counters, for one run or for a whole session.

    ``input_tokens`` already contains the cache reads and writes, and ``output_tokens`` already contains the
    reasoning, so :attr:`total_tokens` is the plain sum and nothing is counted twice.

    Attributes:
        input_tokens: Everything sent to the model.
        output_tokens: Everything the model generated.
        cache_read_tokens: Input the provider served from its cache.
        cache_write_tokens: Input written into the provider's cache.
        reasoning_tokens: The reasoning part of ``output_tokens``.
        seconds: Time from the first token of each call to that call's terminal response, summed: the window output
            was generated in, the rate's denominator.
        requests: How many model calls were made.
        context_tokens: How full the context was on the newest call; for a delta, the value after the run.
        cache_reported: Whether the counted calls reported their cache reads; False leaves the share unknown
            rather than zero. Last, so the order every positional caller was built with stays.
    """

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
        """Return input plus output."""
        return self.input_tokens + self.output_tokens

    @property
    def cache_hit_rate(self) -> float | None:
        """Return the cached share of the input, or ``None`` when it was not measured.

        ``None`` means no input yet, or a counted call that said nothing about what it read from the cache.
        A reported zero read is a measured miss, and stays ``0.0``.
        """
        return branch_cache_rate(self.cache_read_tokens, self.input_tokens, self.cache_reported)

    @property
    def output_rate(self) -> float | None:
        """Return generated tokens per second of generation time, or ``None`` when it was not measured.

        The numerator is the provider's own count and the denominator is the time from the first token to the end of
        the response. Counting the tokens that arrived with the first chunk against a window that opens at that chunk
        reads a little high, which is the trade for one number that no program-side clock can understate.
        """
        return self.output_tokens / self.seconds if self.seconds > 0 and self.output_tokens > 0 else None

    def since(self, earlier: Usage) -> Usage:
        """Return what was spent after ``earlier``: the counters subtracted, never below zero.

        ``context_tokens`` is a level, not a counter, so it is this usage's own. The subtraction is clamped because
        a session switched or replayed between the two readings can make a counter go backwards, and a negative
        spend is never a true statement.
        """
        values = {
            item.name: max(0, getattr(self, item.name) - getattr(earlier, item.name))
            for item in fields(self)
            if item.name not in ("context_tokens", "seconds", "cache_reported")
        }
        return Usage(
            **values,
            seconds=max(0.0, self.seconds - earlier.seconds),
            context_tokens=self.context_tokens,
            # A reading's flag says whether its own counted calls reported. An unreported call stays in
            # the accumulator, so a delta of two such readings inherits it; hand-built values with
            # ``earlier`` alone unreported keep this reading's answer.
            cache_reported=self.cache_reported,
        )


@dataclass(frozen=True, slots=True)
class Image:
    """An image to send with a prompt.

    Attributes:
        data: The encoded file, not decoded pixels.
        media_type: ``image/png``, ``image/jpeg``, ``image/gif`` or ``image/webp``.
    """

    data: bytes
    media_type: str

    def __post_init__(self) -> None:
        """Reject what no model would accept, so the error is here and not a provider's 400."""
        if not isinstance(self.data, (bytes, bytearray)) or not self.data:
            raise ValueError("An image needs its encoded bytes")
        if self.media_type not in IMAGE_TYPES:
            raise ValueError(
                f"Unsupported image type {self.media_type!r}; use one of: {', '.join(sorted(IMAGE_TYPES))}"
            )

    @classmethod
    def from_path(cls, path: str | Path) -> Image:
        """Read an image file, taking the media type from its extension.

        Raises:
            ValueError: The extension is not an image type a model takes, or the file is empty.
            OSError: The file cannot be read.
        """
        file = Path(path)
        media_type = mimetypes.guess_type(file.name)[0] or ""
        return cls(file.read_bytes(), media_type)


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """One configured model.

    Attributes:
        name: What to pass to ``use_model``: the display name when the entry has one, else the model id.
        model: The model id sent to the endpoint.
        context_window: Tokens it can carry.
        multimodal: Whether it accepts images.
        efforts: The reasoning levels it accepts, cheapest first.
        active: Whether it is the model the next run uses.
        compact_percent: Share of the window, in percent, at which a request is summarized first (80 by default).
        web_search: Whether the provider searches the web for this model.
        web_search_name: The tool type that search is sent as, when the entry names one; ``None`` takes the default
            for the API it speaks.
        display_model: The name the picker shows, when the entry has one.
        base_url: The address requests go to, or ``None`` for the API's own.
        api: The protocol the entry speaks: ``chat``, ``responses`` or ``anthropic``.
        temperature: The sampling temperature the entry sends, or ``None`` for the provider's own.
        can_search: Whether the endpoint serves hosted web search at all (DeepSeek's chat endpoint does not).
        search_name: The tool type search is sent as: the entry's own, or the default for the API it speaks.
        provider: The name of the plugin host that offered this model, or ``None`` for an entry in the configuration
            file.
        token_env: The environment variable the provider named for this model's token when it was not set, or
            ``None`` when the token is present, no host named one, or the variable was there. A model listed with
            one cannot make a request until that key is exported and the runtime is started again.
        max_tokens: Tokens one reply may spend, sent as the request's output budget; ``0`` sends none and leaves
            the endpoint's own default in force.
    """

    name: str
    model: str
    context_window: int
    multimodal: bool
    efforts: tuple[str, ...]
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
    #: Tokens one reply may spend, sent as the request's output budget; ``0`` leaves the endpoint's own default in
    #: force.
    max_tokens: int = 0

    @property
    def compaction_max_tokens(self) -> int:
        """Return the context size, in tokens, at which a request is summarized first."""
        return max(1, round(self.context_window * self.compact_percent / 100))


@dataclass(frozen=True, slots=True)
class SessionInfo:
    """One stored session, as a list shows it.

    Attributes:
        id: The session's identity; pass it to ``sessions.open``.
        title: Its name, or ``None`` until one was written.
        created_at: When its first record was written.
        updated_at: When its conversation last changed.
    """

    id: str
    title: str | None
    created_at: datetime
    updated_at: datetime
    model: str | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    cache_hit_rate: float | None = None
    session_cache: SessionCache | None = None
    mode: str = MODE_GENERAL
    bot_id: str | None = None


@dataclass(frozen=True, slots=True)
class SavedSessionUsage:
    """A context reading from an existing native session index, not a measurement of the active process.

    ``context_outdated`` means that the conversation file is newer than the recorded observation.
    For an older observation with no context revision (``context_verified=False``), only known stale snapshots
    can be ruled out. Nothing here describes the session's cache: that column belongs to the daemon's own
    cumulative tally, and the saved index is never a source for it.
    """

    model: str | None
    context_tokens: int | None
    context_window: int | None
    context_outdated: bool
    context_verified: bool = False


@dataclass(frozen=True, slots=True)
class StoredSession:
    """A conversation read from the store and not yet current: what :meth:`Sessions.read` returns.

    Attributes:
        id: The session's identity.
        title: Its name, or ``None`` until one was written.
        model: The model it last used, by the name ``models`` lists, or ``None`` when none was recorded.
        effort: The reasoning level it last ran at, or ``None`` when none was recorded; a resume puts it back in
            force, so the figure the header shows is what this conversation actually thinks at.
        usage: What it has spent in total, from the replies the file records.
        records: The parsed conversation file, for a front end that draws the conversation itself. Its type belongs to
            the engine and is not part of this API: read it with the helper of the front end that draws it, and do not
            depend on its shape.
    """

    id: str
    title: str | None
    model: str | None
    usage: Usage
    records: object = field(repr=False, compare=False)
    _engine: Any = field(default=None, repr=False, compare=False)
    effort: str | None = None
    mode: str = MODE_GENERAL
    bot_id: str | None = None


@dataclass(frozen=True, slots=True)
class TaskInfo:
    """One step of the plan the model keeps for a session.

    Attributes:
        status: ``pending``, ``in_progress`` or ``completed``.
        content: What the step says.
    """

    status: str
    content: str


@dataclass(frozen=True, slots=True)
class ToolCallInfo:
    """A tool call the model made.

    Attributes:
        id: Identity that ties the call to its result.
        name: The tool.
        arguments: What it was called with.
    """

    id: str
    name: str
    arguments: dict[str, object]


@dataclass(frozen=True, slots=True)
class ToolRecord:
    """A tool call and how it ended, as :class:`RunResult` lists them.

    Attributes:
        id: Identity of the call.
        name: The tool.
        arguments: What it was called with.
        output: What it returned, or the failure text.
        ok: Whether it ran to success; a skipped call is not.
        skipped: Whether it never ran because steering took over.
    """

    id: str
    name: str
    arguments: dict[str, object]
    output: str
    ok: bool
    skipped: bool = False


@dataclass(frozen=True, slots=True)
class Message:
    """One message of a stored conversation.

    Attributes:
        role: ``user``, ``assistant`` or ``tool``; ``summary`` for the text a compaction left in place of the
            older messages, which nobody typed.
        text: What was said. For a user message it is what the person typed, not the instructions an ``@``
            reference added behind it.
        tool_calls: For an assistant message, the tools it asked for.
        tool_call_id: For a tool message, the call it answers.
        tool_name: For a tool message, the tool.
        ok: For a tool message, whether the call succeeded.
        images: How many images the message carries.
        pictures: For a user message, the images themselves, so a client that reopens the session can show them
            again. A tool message's images are counted but not returned.
        usage: For an assistant message, what its model call spent, when the store recorded it.
        seconds: How long the message took to produce: the model call for an assistant message, the run for a tool
            message, and nothing for a user message.
        relay: For a user message that another session sent, who sent it; ``None`` for what the reader typed.
    """

    role: str
    text: str
    tool_calls: tuple[ToolCallInfo, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None
    ok: bool = True
    images: int = 0
    usage: Usage | None = None
    seconds: float = 0.0
    pictures: tuple[Image, ...] = ()
    relay: Relay | None = None


@dataclass(frozen=True, slots=True)
class Relay:
    """Who sent a message that came from another session, as the conversation stored it.

    Attributes:
        sender_id: The sending session's id; the stable way to tell senders apart, because a handle can change.
        sender: The sender's handle when it sent the message.
        via: ``"user"`` when its reader typed it, ``"agent"`` when its agent sent it, ``"external"`` when the sender
            was a program that is not a ZettCode session.
        hops: How many sessions the message had passed through.
        group: The group chat the message was written in (without ``#``), or ``""`` for a one-to-one message.
    """

    sender_id: str
    sender: str
    via: str = "agent"
    hops: int = 1
    group: str = ""


@dataclass(frozen=True, slots=True)
class Peer(RosterPeer):
    """Another session that is registered with the broker right now.

    Attributes:
        session_id: The session's id; what a message is addressed to.
        handle: The word that follows an ``@`` to address it.
        title: What the session is about, or an empty string before it has a name.
        workspace: The directory it works in.
        status: ``"idle"`` or ``"working"``.
        kind: ``"zettcode"`` for a session, ``"external"`` for a program that stands in for one.
        direct: Whether it runs a message sent with ``direct=True`` as its reader's own prompt.
        work_started_at: Epoch seconds when the current turn began, or ``None`` when idle or unknown.
        started_at: Epoch seconds when the reporting client was built, or ``None`` for legacy peers.
        harness: The program running the session, independently of its broker permissions.
    """

    session_id: str
    handle: str
    title: str = ""
    workspace: str = ""
    status: str = "idle"
    kind: str = "zettcode"
    direct: bool = False
    work_started_at: float | None = None
    started_at: float | None = None
    harness: str = HARNESS_ZETTCODE
    model: str | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    cache_hit_rate: float | None = None
    session_cache: SessionCache | None = None
    branch_cache: BranchCache | None = None


#: What a session sends back for a turn that did not end in an answer, so the sender is not left waiting.
#: They are shared by the sessions that send them and the gateway that shows them as notes rather than as replies.
DIRECT_FAILED = "The turn failed: "
DIRECT_UNFINISHED = "(the turn did not finish)"
DIRECT_EMPTY = "(the turn ended without a written answer)"


def is_direct_notice(text: str) -> bool:
    """Return whether a message is one of the lines a session sends when a turn ended without an answer."""
    return text.startswith(DIRECT_FAILED) or text in (DIRECT_UNFINISHED, DIRECT_EMPTY)


#: The arguments that say what a tool call is about, in the order they are looked for.
BRIEF_KEYS = ("command", "path", "file_path", "pattern", "query", "url", "to", "name", "description")


def brief_of(arguments: Mapping[str, object]) -> str:
    """Return one line saying what a tool call was about: its command, path, pattern or the like."""
    for key in BRIEF_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            line = " ".join(value.split())
            return line if len(line) <= 120 else line[:117] + "..."
    return ""


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """One thing a watched session's running turn said, as it happened.

    Attributes:
        session_id: The session whose turn it is.
        kind: ``"begin"`` (a turn started), ``"text"`` (more of the answer), ``"thinking"`` (the model is reasoning),
            ``"tool"`` (a tool started), ``"tool_end"`` (it ended), ``"end"`` (the turn ended; what it produced is in
            the stored conversation).
        text: For ``"text"``, the new piece of the answer.
        call_id: For ``"tool"`` and ``"tool_end"``, which call.
        name: For ``"tool"``, the tool.
        brief: For ``"tool"``, one line saying what it was called on.
        ok: For ``"tool_end"``, whether it succeeded.
    """

    session_id: str
    kind: str
    text: str = ""
    call_id: str = ""
    name: str = ""
    brief: str = ""
    ok: bool | None = None

    @classmethod
    def from_wire(cls, session_id: str, wire: Mapping[str, Any]) -> StreamEvent | None:
        """Return the event a stream line of the broker says, or ``None`` for a line that names no kind.

        The wire says ``t`` for the kind and ``id`` for the call. This is the one place that is read, so a client of the
        broker (the SDK, the web gateway) cannot drift from it: they once did, and nothing streamed.
        """
        kind = wire.get("t")
        if not isinstance(kind, str):
            return None
        text, call_id, name, brief, ok = (wire.get(key) for key in ("text", "id", "name", "brief", "ok"))
        return cls(
            session_id,
            kind,
            text if isinstance(text, str) else "",
            call_id if isinstance(call_id, str) else "",
            name if isinstance(name, str) else "",
            brief if isinstance(brief, str) else "",
            ok if isinstance(ok, bool) else None,
        )


@dataclass(frozen=True, slots=True)
class SendLimits:
    """What the broker accepts from a sender, so a front end can refuse before it sends.

    Attributes:
        max_text: The longest message, in characters.
        rate_limit: Messages one sender may send in ``rate_window`` seconds.
        rate_window: The length of that window, in seconds.
        max_hops: How many sessions a chain of agent messages may pass through.
        max_images: How many pictures one message may carry.
        max_image_bytes: The largest one picture, in bytes of the encoded file.
        max_images_bytes: The most the pictures of one message may weigh together.
    """

    max_text: int = 32_000
    rate_limit: int = 20
    rate_window: float = 60.0
    max_hops: int = 12
    max_images: int = 4
    max_image_bytes: int = 4 << 20
    max_images_bytes: int = 8 << 20


@dataclass(frozen=True, slots=True)
class DaemonInfo:
    """One background agent, as ``daemon list`` shows it.

    Attributes:
        session_id: The session it runs, which is also the id other sessions message it by.
        workspace: The directory it works in, or an empty string when it never recorded one.
        status: ``starting``, ``idle``, ``working``, ``stopping``, ``dead`` (its process is gone) or ``unknown``.
        name: The label its starter gave it, saying what it is for.
        title: The session's own name, once the model has written one.
        model: The model it runs on.
        effort: The reasoning level it runs at, or ``None`` for the model's own.
        permission: Native shell level (``deny``, ``ask``, ``safe``, or ``full``), Claude Code mode
            (``auto`` or ``deny``), or Codex mode (``read-only`` or ``workspace-write``).
        collaboration_mode: The daemon's collaboration mode, independent of its permission.
        system_prompt: The role it was started with, added to the system prompt of every request, or ``None`` when it
            was given none.
        pid: Its process id, or ``0`` when it never recorded one.
        started_at: Seconds since the epoch when it started, or ``0.0``.
        work_started_at: Epoch seconds when the current turn began, or ``None`` when not working or unknown.
        updated_at: Seconds since the epoch when its record was last written — a status as a turn began or ended, a
            label a reader set, the counters while it works — or ``0.0`` when it never was.
        input_tokens: Everything its session has sent to the model, or ``None`` when it has recorded none.
        output_tokens: Everything the model has generated for it, or ``None``.
        context_tokens: How full its context was on the newest call, or ``None``.
        context_window: The window of the model it runs on, or ``None``.
        output_rate: Generated tokens per second of generation time at its newest report, or ``None`` when unmeasured.
        requests: How many model calls its session has made, or ``None`` when it has recorded none.
        requested_model: A model a reader asked for, not yet in force, or ``None``.
        requested_effort: A reasoning level a reader asked for, not yet in force, or ``None``.
        requested_error: Why the last requested model or level could not be put in force, or ``None``.
        broker: Whether the session broker was reachable at the last check, or ``None`` before one.
        parent_session_id: The broker session this daemon was explicitly attached to, or ``None``.
        harness: The harness that owns the conversation, or ``None`` for an unreadable record.
    """

    session_id: str
    workspace: str = ""
    status: str = "unknown"
    name: str | None = None
    title: str | None = None
    model: str | None = None
    effort: str | None = None
    permission: str | None = None
    system_prompt: str | None = None
    pid: int = 0
    started_at: float = 0.0
    updated_at: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    requested_model: str | None = None
    requested_effort: str | None = None
    requested_error: str | None = None
    broker: bool | None = None
    work_started_at: float | None = None
    parent_session_id: str | None = None
    harness: str | None = None
    cache_hit_rate: float | None = None
    #: Native daemon's last reported automatic compaction threshold, in tokens, or ``None`` when unreported.
    compaction_max_tokens: int | None = None
    session_cache: SessionCache | None = None
    branch_cache: BranchCache | None = None
    collaboration_mode: Literal["default", "plan"] = "default"
    output_rate: float | None = None
    requests: int | None = None


@dataclass(frozen=True, slots=True)
class MentionInfo:
    """One ``@`` resource a prompt can reference, as the completion menu lists it.

    Attributes:
        token: The text as typed, ``@name``.
        kind: What owns it: ``"file"``, ``"skill"``, or the name a plugin gives its own kind.
        name: The resource without the ``@``; a file's path is relative to the workspace.
        description: One line for a menu.
    """

    token: str
    kind: str
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class PluginEntry:
    """One plugin as a list of them shows it, and as a switch is written for it.

    Attributes:
        name: What the plugin calls itself.
        origin: The entry-point name it is published under, which is the name a switch is written with.
        required: Whether the program cannot run without it, so there is no switch for it.
        enabled: Whether the next start does its work. A switch is a promise about that start, not about this process.
        failure: Why it could not load here, or ``""`` when it did.
        setting: The configuration key that decides the plugin (``"skills.enabled"``), or ``""`` for one that
            `[plugins] disable` holds.
        switchable: Whether there is a switch to draw here; a list shows the rest without one and says ``why``.
        why: Why it cannot be switched, when it cannot; ``""`` otherwise.
        note: What else a list should say — a plugin that lost its name to one loaded before it has no switch and is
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


@dataclass(frozen=True, slots=True)
class IncomingMessage(WaitingLike):
    """A message another ZettCode session sent, as the broker delivered it.

    Attributes:
        sender_id: The sending session's id; the stable way to answer it, because a handle can change.
        sender: The sender's handle when it sent the message.
        text: What it said.
        via: ``"user"`` when its reader typed it, ``"agent"`` when its agent sent it, ``"external"`` when the
            sender is a program that is not a ZettCode session.
        hops: How many sessions the message has passed through; an agent's answer carries it on, which ends two
            agents that keep answering each other.
        direct: ``True`` when the sender is a person's one-to-one chat: run ``text`` with :meth:`Session.prompt`, as
            the session's own reader's words, and give the final answer back with :meth:`Client.send_back`.
        mode: ``"steer"`` (the default) asks this session to hand the message to the request that is running, and
            ``"followup"`` asks it to wait until that request ends. An idle session starts a turn either way. A
            front end that cannot steer a running request — a polled inbox — holds it as a follow-up and answers
            ``queued``.
        images: The pictures carried on a ``direct`` message or a reader-originated (``via="user"``) message to a
            session that accepts direct prompts.
        batch: When several messages that waited were merged into this one (see :meth:`merged`), the messages
            themselves, oldest first. ``text`` is then their words in order, for a log or a title; the model is given
            each under its own line saying who sent it.
    """

    sender_id: str
    sender: str
    text: str
    via: str = "agent"
    hops: int = 1
    direct: bool = False
    mode: str = MODE_STEER
    group: str = ""
    images: tuple[Image, ...] = ()
    batch: tuple[IncomingMessage, ...] = ()

    @classmethod
    def merged(cls, items: Sequence[IncomingMessage]) -> IncomingMessage:
        """Return one message that stands for ``items``, oldest first, to be run as a single turn.

        A chat window's message (``direct``) is answered by the turn it starts, so it is never merged: pass it alone.
        One message is returned as it is.
        """
        if len(items) == 1:
            return items[0]
        senders = list(dict.fromkeys(item.sender for item in items))
        return cls(
            sender_id=items[0].sender_id,
            sender=", ".join(senders),
            text="\n\n".join(f"{item.sender}: {item.text}" for item in items),
            via="agent" if any(item.via != "user" for item in items) else "user",
            hops=max(item.hops for item in items),
            images=tuple(picture for item in items for picture in item.images),
            batch=tuple(items),
        )


@dataclass(frozen=True, slots=True)
class Receipt:
    """What a program says about a message another session sent it: the answer to the sender.

    Attributes:
        accepted: Whether it took the message. A refusal carries its reason to the sender.
        reason: Why not, in words the sender's model can act on.
        disposition: What will happen to it: ``"started"`` (a turn began), ``"steered"`` (the request that was
            running took it into account), ``"queued"`` (it waits for the current request to end), or
            ``"delivered"`` (a chat window kept it without starting a turn).
        busy: With ``accepted`` false: the inbox is full right now, which will pass. The broker keeps such a message
            and offers it again when there is room, instead of telling the sender it was refused.
    """

    accepted: bool
    reason: str = ""
    disposition: str = ""
    busy: bool = False


@dataclass(frozen=True, slots=True)
class Delivered:
    """The answer to a send: who took the message, and what they will do with it.

    Attributes:
        to: The handle of the session that took it.
        disposition: ``"started"`` (a turn began there) or ``"queued"`` (it waits for the request running there).
        direct: Whether the broker handed it over as the session's own prompt (see ``Client.send``'s ``direct``).
    """

    to: str
    disposition: str
    direct: bool = False


@dataclass(frozen=True, slots=True)
class ContextShare:
    """One source's share of the context.

    Attributes:
        name: The source, such as ``Tool output``.
        tokens: Tokens it contributes.
        items: Messages, tools or summaries counted into ``tokens``.
    """

    name: str
    tokens: int
    items: int = 0


@dataclass(frozen=True, slots=True)
class ContextReport:
    """What the next request would carry, and how full the context is.

    Attributes:
        window: Tokens the model can carry.
        used: Tokens the request carries: the provider's own count when it gave one, else the tokenizer's.
        measured_by: The counter behind ``shares``.
        shares: One entry per non-empty source.
        partial: Whether a part of the request could not be measured yet, so ``used`` reads low.
        from_provider: Whether ``used`` is the provider's count.
    """

    window: int
    used: int
    measured_by: str
    shares: tuple[ContextShare, ...] = ()
    partial: bool = False
    from_provider: bool = False

    @property
    def free(self) -> int:
        """Return the tokens left, never negative."""
        return max(0, self.window - self.used)

    @property
    def fraction(self) -> float:
        """Return how full the context is, from 0 up to 1 (more only if the count exceeds the window)."""
        return self.used / self.window if self.window > 0 else 0.0

    @property
    def measured(self) -> int:
        """Return the tokens the tokenizer counted, which ``shares`` add up to (``used`` may be the provider's own)."""
        return sum(share.tokens for share in self.shares)

    @property
    def estimated(self) -> bool:
        """Return whether ``shares`` are a characters-per-token estimate and not a tokenizer's count."""
        return "chars/token" in self.measured_by

    def percent(self, tokens: int) -> float:
        """Return ``tokens`` as a share of the window, in percent: how full the model's window is."""
        return tokens / self.window * 100 if self.window else 0.0

    def share(self, tokens: int) -> float:
        """Return ``tokens`` as a share of what the tokenizer counted, in percent: where the context goes.

        It divides by :attr:`measured` and never by a provider's total for the same request, which would leave the
        rows short of a hundred.
        """
        return tokens / self.measured * 100 if self.measured else 0.0


@dataclass(frozen=True, slots=True)
class Compaction:
    """A conversation summarized to make room.

    Attributes:
        summary: The text that now stands in for the older messages.
        compressed: How many messages were folded into it.
        kept: How many were kept as they were.
    """

    summary: str
    compressed: int
    kept: int


@dataclass(frozen=True, slots=True)
class ResumeInfo:
    """Where an interrupted request stopped and what continuing would do.

    Attributes:
        kind: How it was interrupted.
        description: One sentence for a person.
    """

    kind: str
    description: str


@dataclass(frozen=True, slots=True)
class RunResult:
    """What a finished run came to.

    Attributes:
        text: The model's final answer.
        session_id: The session the run belongs to.
        usage: What the run spent, not the session's total.
        tools: Every tool call the run made, in order, with how each ended.
        stop: ``None`` when the model finished normally, else why it stopped (``refusal``, ``max_output``, ...).
        stop_message: The provider's sentence about a stop, when it gave one.
        questions: The questions the model asked, in order.
        events: Every event of the run, when it was asked to keep them.
    """

    text: str
    session_id: str
    usage: Usage = field(default_factory=Usage)
    tools: tuple[ToolRecord, ...] = ()
    stop: str | None = None
    stop_message: str | None = None
    questions: tuple[str, ...] = ()
    events: tuple[Event, ...] = ()

    @property
    def ok(self) -> bool:
        """Return whether the model finished on its own: no refusal, cut-off or interruption."""
        return self.stop is None

    @property
    def failed_tools(self) -> tuple[ToolRecord, ...]:
        """Return the tool calls that did not succeed."""
        return tuple(tool for tool in self.tools if not tool.ok)


@dataclass(frozen=True, slots=True)
class Totals:
    """Token counters added up over some replies: what the usage ledger reports.

    A tally is read back from the stored conversations, so it has no wall-clock seconds and no context size — those
    belong to a call, not to a record. :attr:`Usage` is what one session or run spent now.

    Attributes:
        requests: Model replies counted.
        input_tokens: Everything sent, cache reads included.
        output_tokens: Everything generated, reasoning included.
        cache_read_tokens: The part of the input the provider served from its cache.
        reasoning_tokens: The reasoning part of the output.
        cache_reported: Whether every counted reply reported its cache reads.
    """

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0
    cache_reported: bool = True
    cache_write_tokens: int = 0
    duration_ns: int = 0
    reasoning_duration_ns: int = 0
    timed_output_tokens: int = 0
    timed_duration_ns: int = 0
    ttft_ns_sum: int = 0
    ttft_count: int = 0

    @property
    def total_tokens(self) -> int:
        """Return everything sent plus everything generated."""
        return self.input_tokens + self.output_tokens

    @property
    def cache_share(self) -> float | None:
        """Return the share of the input the provider served from its cache, or ``None`` when it was not measured."""
        if not self.cache_reported or not self.input_tokens:
            return None
        return self.cache_read_tokens / self.input_tokens

    @property
    def cache_write_share(self) -> float | None:
        """Return the share of the input written into the provider's cache, or ``None`` when not measured."""
        if not self.cache_reported or not self.input_tokens:
            return None
        return self.cache_write_tokens / self.input_tokens

    @property
    def uncached_input_tokens(self) -> int:
        """Return input tokens that were neither read from nor written to prompt cache."""
        return max(0, self.input_tokens - self.cache_read_tokens - self.cache_write_tokens)

    @property
    def avg_ttft_s(self) -> float | None:
        """Return mean time-to-first-token in seconds across replies that reported it."""
        if not self.ttft_count:
            return None
        return (self.ttft_ns_sum / self.ttft_count) / 1_000_000_000

    @property
    def tokens_per_second(self) -> float | None:
        """Return output decode speed in tokens/sec across timed replies."""
        if self.timed_duration_ns <= 0 or self.timed_output_tokens <= 0:
            return None
        return self.timed_output_tokens / (self.timed_duration_ns / 1_000_000_000)

    @property
    def duration_s(self) -> float:
        """Return cumulative model duration in seconds."""
        return self.duration_ns / 1_000_000_000

    @property
    def reasoning_duration_s(self) -> float:
        """Return cumulative reasoning duration in seconds."""
        return self.reasoning_duration_ns / 1_000_000_000


@dataclass(frozen=True, slots=True)
class SessionTotals:
    """One session in the workspace's ledger: what it spent, and how long it is.

    Attributes:
        id: The session's identity.
        title: Its name, or ``None`` until one was written.
        started: When its first record was written.
        updated: When its conversation last changed.
        tokens: What it spent.
        models: The models it was charged under, in the order they were used.
        entries: Message records the conversation file holds.
    """

    id: str
    title: str | None
    started: datetime
    updated: datetime
    tokens: Totals
    models: tuple[str, ...]
    entries: int = 0
    workspace: str | None = None
    #: What this session spent on each local day, used to rebuild it inside a time window.
    days: tuple[DayTotals, ...] = ()


@dataclass(frozen=True, slots=True)
class ModelTotals:
    """What one model was charged across the workspace."""

    model: str
    tokens: Totals


@dataclass(frozen=True, slots=True)
class DayTotals:
    """What one day spent across the workspace (or globally), with optional per-model/workspace/hour breakdowns."""

    day: date
    tokens: Totals
    models: tuple[ModelTotals, ...] = ()
    workspaces: tuple[tuple[str, Totals], ...] = ()
    hours: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class WorkspaceUsage:
    """What a workspace's stored sessions have spent, as the ``/usage`` page shows it.

    Attributes:
        sessions: One entry per session, most recently active first.
        models: One entry per model, busiest first.
        days: One entry per day that spent anything, oldest first.
        total: Everything together.
    """

    sessions: tuple[SessionTotals, ...]
    models: tuple[ModelTotals, ...]
    days: tuple[DayTotals, ...]
    total: Totals


@dataclass(frozen=True, slots=True)
class WorkspaceTotals:
    """What one workspace spent across its sessions, in the global usage view."""

    workspace: str
    sessions: int
    started: datetime | None
    updated: datetime | None
    tokens: Totals
    models: tuple[str, ...]
    model_totals: tuple[ModelTotals, ...] = ()
    days: tuple[DayTotals, ...] = ()


@dataclass(frozen=True, slots=True)
class GlobalUsage:
    """What every owned workspace in the store has spent, as the ``/usage`` page shows it.

    Attributes:
        workspaces: One entry per active workspace, busiest first.
        sessions: Sessions from active workspaces, most recently active first.
        models: One entry per model across all workspaces, busiest first.
        days: One entry per day that spent anything across all workspaces, oldest first.
        total: Everything combined.
    """

    workspaces: tuple[WorkspaceTotals, ...]
    sessions: tuple[SessionTotals, ...]
    models: tuple[ModelTotals, ...]
    days: tuple[DayTotals, ...]
    total: Totals


@dataclass(frozen=True, slots=True)
class SessionStatsInfo:
    """The totals one row of the ``/resume`` panel shows, read from the store.

    Attributes:
        id: The session.
        entries: Message records its conversation holds.
        requests: Model replies it was charged for; a fork is not charged for the replies it copied.
        input_tokens: Everything sent, cache reads included.
        output_tokens: Everything generated, reasoning included.
        cache_read_tokens: The part of the input the provider served from its cache.
        reasoning_tokens: The reasoning part of the output.
        cache_reported: Whether every counted reply reported its cache reads.
    """

    id: str
    entries: int = 0
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0
    cache_reported: bool = True
    timed_output_tokens: int = 0
    timed_duration_ns: int = 0

    @property
    def total_tokens(self) -> int:
        """Return everything sent plus everything generated."""
        return self.input_tokens + self.output_tokens

    @property
    def cache_share(self) -> float | None:
        """Return the cached share of the input, or ``None`` when it was not measured."""
        if not self.cache_reported or not self.input_tokens:
            return None
        return self.cache_read_tokens / self.input_tokens

    @property
    def tokens_per_second(self) -> float | None:
        """Return decode output throughput in tokens/sec across timed replies."""
        if self.timed_duration_ns <= 0 or self.timed_output_tokens <= 0:
            return None
        return self.timed_output_tokens / (self.timed_duration_ns / 1_000_000_000)


@dataclass(frozen=True, slots=True)
class ModelCheck:
    """One configured model, asked one short question by :meth:`~zettcode.sdk.Client.check_models`.

    Attributes:
        model: The name the configuration shows it by.
        model_id: The id sent to the endpoint.
        ok: Whether it answered.
        seconds: How long the answer, or the failure, took.
        detail: The reply when it answered; the provider's reason when it did not.
        input_tokens: What the answer cost, when the provider said.
        output_tokens: What it generated, when the provider said.
    """

    model: str
    model_id: str
    ok: bool
    seconds: float
    detail: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class HarnessRepository:
    """One repository of a library harness: what its manifest says and the files in it.

    Attributes:
        name: The folder, which is also the name its manifest gives it.
        version: The manifest's version, or ``""`` when the manifest could not be read.
        description: The manifest's description.
        tools: The tools it declares.
        files: Every file in it, by relative path; a link is listed, never followed. Empty in the list of all
            harnesses (``entries()``), which carries only ``file_count``; ``entry(name)`` has the names.
        error: Why the manifest could not be read, or ``""``.
        file_count: How many files there are, whether or not ``files`` is filled.
    """

    name: str
    version: str
    description: str
    tools: tuple[str, ...]
    files: tuple[str, ...]
    error: str = ""
    file_count: int = 0


@dataclass(frozen=True, slots=True)
class HarnessEntry:
    """One harness in the user-level library, as a panel shows it.

    Attributes:
        name: The library name.
        origin: Where it came from, in a phrase (``owner/repo@ref``, ``fork of x``, ``local``).
        commit: The commit it was installed at, or ``""`` for one that has none.
        state: ``ok``, ``changed`` (edited since it was installed), ``missing`` (its repository is gone) or
            ``damaged`` (its record lost what an update needs).
        in_use: Whether ``[harness] use`` names it.
        repositories: What is in it.
    """

    name: str
    origin: str
    commit: str
    state: str
    in_use: bool
    repositories: tuple[HarnessRepository, ...]


@dataclass(frozen=True, slots=True)
class HarnessPreview:
    """A download inspected and not yet kept: what the reader must see before saying yes.

    Nothing in it was imported. ``commit`` and ``digest`` are what was shown; the call that keeps it passes them back,
    and a download that no longer matches is refused rather than kept.

    Attributes:
        action: ``add`` or ``update``.
        name: The name it would be kept under.
        source: The source as the reader typed it.
        commit: The commit that was inspected.
        digest: A digest of every file inspected.
        version: The manifest's version.
        description: The manifest's description.
        tools: The tools it declares.
        banned: The tools its ban list names.
        files: Every file it would add, by relative path.
        size: Their size in bytes.
        changes: For an update, what would change, one line each; empty for an add.
        up_to_date: For an update, whether it is already at ``commit``.
        caution: The sentence to show beside it: its code runs on this machine.
        links: Each symbolic link in ``files`` and where it points. A link is how code can reach a file outside the
            harness, so a front end shows these beside the file list.
    """

    action: str
    name: str
    source: str
    commit: str
    digest: str
    version: str
    description: str
    tools: tuple[str, ...]
    banned: tuple[str, ...]
    files: tuple[str, ...]
    size: int
    changes: tuple[str, ...]
    up_to_date: bool
    caution: str
    links: dict[str, str] = field(default_factory=dict)
