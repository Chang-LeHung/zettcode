"""Multi-workspace, multi-session workbench state, priority sorting, and persistence."""

from __future__ import annotations

import contextlib
import json
import math
import os
import stat
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from zettcode.paths import DEFAULT_BOT_TASKS_DIR, DEFAULT_BOT_WORKTREES_DIR, DEFAULT_STORE
from zettcode.plugin_api.entries import EntryKind
from zettcode.plugin_api.state import TurnContext
from zettcode.sdk.types import Usage
from zettcode.session_mode import MODE_BOT, MODE_GENERAL
from zettcode.wording import UNTITLED_SESSION

from .conversation.transcript import Transcript

if TYPE_CHECKING:  # pragma: no cover - annotations only
    import asyncio

    from zettcode.engine.extensions.usage import UsageSnapshot
    from zettcode.engine.storage.records import MessageLine

    from .session_driver import PendingApproval, PendingQuestion, SessionDriver

SessionStatus = Literal[
    "unloaded",
    "idle",
    "starting",
    "working",
    "waiting_approval",
    "waiting_question",
    "error",
]
RuntimeKind = Literal["native", "external"]

#: Default file storing pinned/added workspaces and sidebar geometry.
DEFAULT_WORKSPACES_FILE = DEFAULT_STORE.parent / "workspaces.json"

#: Default maximum number of Tier 4 (idle / unloaded) sessions shown per workspace before folding.
TIER4_DISPLAY_CAP = 5
#: Number of additional historical sessions revealed on each "+N more" expansion click.
HISTORY_PAGE_STEP = 5

DEFAULT_SIDEBAR_WIDTH = 28
MIN_SIDEBAR_WIDTH = 18
MAX_SIDEBAR_WIDTH = 60

DEFAULT_RIGHT_PANEL_WIDTH = 34
MIN_RIGHT_PANEL_WIDTH = 22
MAX_RIGHT_PANEL_WIDTH = 64
MIN_MAIN_PANE_WIDTH = 44

#: Persisted vertical split bounds for the BOTS vs WORKSPACES accordion panes in the left sidebar.
MIN_SECTION_SPLIT_RATIO = 0.0001
MAX_SECTION_SPLIT_RATIO = 0.9999
DEFAULT_BOTS_SPLIT_RATIO = 0.35


def clamp_section_split_ratio(ratio: float) -> float:
    """Clamp the persisted horizontal split ratio between the BOTS and WORKSPACES panes."""
    return max(MIN_SECTION_SPLIT_RATIO, min(MAX_SECTION_SPLIT_RATIO, float(ratio)))


def clamp_sidebar_width(width: int, terminal_width: int = 120) -> int:
    """Clamp requested sidebar width within readable bounds (reserving 1 column for its divider)."""
    upper = max(MIN_SIDEBAR_WIDTH, min(MAX_SIDEBAR_WIDTH, terminal_width - 1 - MIN_MAIN_PANE_WIDTH))
    return max(MIN_SIDEBAR_WIDTH, min(upper, width))


def clamp_right_panel_width(width: int, terminal_width: int = 120) -> int:
    """Clamp requested right-sidebar width within readable bounds (reserving 1 column for its divider)."""
    upper = max(MIN_RIGHT_PANEL_WIDTH, min(MAX_RIGHT_PANEL_WIDTH, terminal_width - 1 - MIN_MAIN_PANE_WIDTH))
    return max(MIN_RIGHT_PANEL_WIDTH, min(upper, width))


def resolve_sidebar_widths(
    terminal_width: int,
    *,
    left_want: bool,
    left_width: int,
    right_want: bool,
    right_width: int,
    min_terminal_width: int = 96,
) -> tuple[int, int]:
    """Resolve simultaneous ``(left, right)`` sidebar widths while preserving a readable main pane.

    When both sidebars are open on a tight terminal, each shrinks proportionally toward its minimum
    so the central conversation keeps at least :data:`MIN_MAIN_PANE_WIDTH` columns. If both minimums
    still cannot fit, the right sidebar collapses gracefully first; below ``min_terminal_width`` both
    sidebars collapse to ``0``.
    """
    if terminal_width < min_terminal_width or (not left_want and not right_want):
        return 0, 0
    if left_want and not right_want:
        return clamp_sidebar_width(left_width, terminal_width), 0
    if right_want and not left_want:
        return 0, clamp_right_panel_width(right_width, terminal_width)

    avail = terminal_width - 2 - MIN_MAIN_PANE_WIDTH
    if avail < MIN_SIDEBAR_WIDTH + MIN_RIGHT_PANEL_WIDTH:
        return clamp_sidebar_width(left_width, terminal_width), 0

    left = clamp_sidebar_width(left_width, terminal_width)
    right = clamp_right_panel_width(right_width, terminal_width)
    excess = left + right - avail
    if excess > 0:
        left_slack = max(0, left - MIN_SIDEBAR_WIDTH)
        right_slack = max(0, right - MIN_RIGHT_PANEL_WIDTH)
        total_slack = left_slack + right_slack
        if total_slack > 0:
            left_trim = min(left_slack, round(excess * left_slack / total_slack))
            right_trim = min(right_slack, excess - left_trim)
            rem = excess - left_trim - right_trim
            if rem > 0 and left_slack > left_trim:
                extra = min(rem, left_slack - left_trim)
                left_trim += extra
                rem -= extra
            if rem > 0 and right_slack > right_trim:
                right_trim += min(rem, right_slack - right_trim)
            left -= left_trim
            right -= right_trim
    return left, right


#: Memoized workspace resolutions keyed by the raw path text. ``normalize_workspace`` is called
#: hundreds of times per frame (the sidebar resolves the same keys for every workspace row), and
#: ``Path.resolve`` is a realpath walk with an lstat per path component. A workspace root does not
#: move while the process runs, so the mapping is process-lifetime state; a key starting with ``~``
#: (expanduser reads ``$HOME``) or a relative path (resolve reads the current directory) is not cached.
_NORMALIZED_WORKSPACES: dict[str, Path] = {}
_NORMALIZED_WORKSPACES_LIMIT = 4096


def normalize_workspace(workspace: Path | str) -> Path:
    """Return the normalized absolute path for a workspace key.

    Resolutions are memoized by the raw path text: the filesystem is assumed not to change the
    meaning of a workspace path while the process runs (a symlinked workspace retargeted mid-run is
    not observed). Expansion of ``~`` and of a relative path are not memoized because they read the
    environment and the current directory.
    """
    key = str(workspace)
    cacheable = not key.startswith("~") and os.path.isabs(key)
    if cacheable:
        cached = _NORMALIZED_WORKSPACES.get(key)
        if cached is not None:
            return cached
    resolved = Path(workspace).expanduser().resolve()
    if cacheable:
        if len(_NORMALIZED_WORKSPACES) >= _NORMALIZED_WORKSPACES_LIMIT:
            _NORMALIZED_WORKSPACES.clear()
        _NORMALIZED_WORKSPACES[key] = resolved
    return resolved


def native_session_key(session_id: str) -> str:
    """Return the canonical workbench key for a native ZettCode session."""
    return f"native:{session_id}"


def external_session_key(harness_id: str, session_id: str) -> str:
    """Return the canonical workbench key for an external harness session."""
    return f"ext:{harness_id}:{session_id}"


#: Fields of :class:`TuiSessionState` whose write can change a sidebar row, the workspace ordering or
#: a status rollup. Writes to any other field (drafts, follow-ups, driver handles) never bump the
#: workbench revision, so typing into a draft leaves the sidebar's cached rows untouched.
_SESSION_ROW_FIELDS = frozenset(
    {
        "key",
        "workspace",
        "runtime_kind",
        "session_id",
        "harness_id",
        "mode",
        "bot_id",
        "title",
        "transcript",
        "usage",
        "status",
        "unread",
        "sticky_tier2",
        "pinned",
        "attention_since",
        "turn_started_at",
        "last_activity_at",
        "has_messages",
        "conversation_bytes",
        "external_events",
        "locked",
    }
)


def _notify_row_change(holder: object) -> None:
    """Tell the workbench a session, workspace or bot entry changed, when one is attached."""
    listener = holder.__dict__.get("_on_row_change")
    if listener is not None:
        listener()


def _notify_workspace_change(holder: object, previous: object) -> None:
    """Tell the workbench a registered session moved to another workspace, when one is attached."""
    listener = holder.__dict__.get("_on_workspace_change")
    if listener is not None:
        listener(holder, previous)
    else:
        _notify_row_change(holder)


@dataclass
class BotEntry:
    """One first-class Bot listed in the left sidebar's ``BOTS`` section."""

    bot_id: str
    name: str
    workspace: Path
    role: str = "orchestrator"
    session_key: str | None = None
    status: SessionStatus = "idle"
    running_tasks: int = 0
    pending_tasks: int = 0
    pinned: bool = False

    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)
        if not name.startswith("_"):
            _notify_row_change(self)


@dataclass
class WorkspaceEntry:
    """One project directory tracked in the workbench sidebar."""

    path: Path
    pinned: bool = False
    collapsed: bool = False
    added_at: float = 0.0
    default_harness: str | None = None
    default_model: str | None = None
    show_all_history: bool = False
    history_limit: int = TIER4_DISPLAY_CAP
    has_more_on_disk: bool = False

    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)
        if not name.startswith("_"):
            _notify_row_change(self)

    @property
    def label(self) -> str:
        return self.path.name or str(self.path)


@dataclass
class TuiSessionState:
    """Isolated runtime and presentation state for one session in the workbench."""

    key: str
    workspace: Path
    runtime_kind: RuntimeKind = "native"
    session_id: str | None = None
    harness_id: str | None = None
    model: str | None = None
    effort: str | None = None
    mode: str = MODE_GENERAL
    bot_id: str | None = None
    title: str = UNTITLED_SESSION
    transcript: Transcript = field(default_factory=Transcript)
    scroll_top: int = 0
    follow_tail: bool = True
    draft: str = ""
    draft_images: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    draft_pastes: dict[str, str] = field(default_factory=dict)
    follow_ups: list[Any] = field(default_factory=list)
    follow_up_selected: int | None = None
    follow_ups_held: bool = False
    editing_slot: int | None = None
    steering: list[str] = field(default_factory=list)
    steering_meta: list[tuple[str, Any]] = field(default_factory=list)
    steering_sent: int = 0
    tasks: tuple[tuple[str, str], ...] = ()
    usage: Usage = field(default_factory=Usage)
    status: SessionStatus = "idle"
    unread: bool = False
    sticky_tier2: bool = False
    pinned: bool = False
    attention_since: float | None = None
    turn_started_at: float | None = None
    last_activity_at: float = 0.0
    #: Whether a discovered (unloaded) session holds a conversation record on disk. A session folder with
    #: only its header line is an opened-but-untouched draft and never counts as workspace activity.
    has_messages: bool = True
    #: Size in bytes of the session's saved conversation file (``data.jsonl`` or ``events.jsonl``), or
    #: ``None`` until a best-effort stat succeeds. Only a score weight; it never gates eligibility.
    conversation_bytes: int | None = None
    #: True when ``last_activity_at`` is a startup placeholder rather than a saved or observed activity
    #: time; a discovery merge may replace it with the session's stored timestamp.
    activity_estimated: bool = False
    pending_approval: PendingApproval | None = None
    pending_question: PendingQuestion | None = None
    driver: SessionDriver | None = None
    run_task: asyncio.Task[None] | None = None
    command_task: asyncio.Task[None] | None = None
    side_task: asyncio.Task[None] | None = None
    title_task: asyncio.Task[None] | None = None
    #: Whether a secondary native session still waits for its model-generated title, and the first prompt to name it from.
    auto_title_pending: bool = False
    auto_title_question: str | None = None
    auto_title_attempts: int = 0
    queued_commands: list[tuple[Any, str, str]] = field(default_factory=list)
    permission: str | None = None
    effective_permission: str | None = None
    side_answer: Any = None
    is_primary_local: bool = False
    locked: bool = False
    outcome: str | None = None
    last_turn: TurnContext | None = None
    #: The single in-flight load of an unloaded secondary session, shared by duplicate activations.
    load_task: asyncio.Task[None] | None = None
    #: True when the most recent load failed specifically because the persisted session does not exist on disk.
    load_not_found: bool = False
    #: Older external-history cursor and loaded events for scrolling above the initial page.
    external_older: int | None = None
    external_events: tuple[Any, ...] = ()
    external_anchors: dict[Any, Any] = field(default_factory=dict)
    external_history_task: asyncio.Task[None] | None = None
    #: Cumulative usage/cache/context telemetry for secondary external harness sessions.
    external_usage: Any = None
    workspace_write: bool = False
    collaboration_mode: Literal["default", "plan"] = "default"
    #: Effective compaction share per model for this session when its worker reported one.
    compact_percents: dict[str, float] = field(default_factory=dict)
    #: Latest request sequence per model, so an older response cannot overwrite a newer threshold.
    compact_requests: dict[str, int] = field(default_factory=dict)
    compact_seq: int = 0

    def __post_init__(self) -> None:
        if getattr(self.transcript, "workspace", None) is None:
            self.transcript.workspace = self.workspace

    def __setattr__(self, name: str, value: object) -> None:
        if name == "workspace":
            previous = self.__dict__.get("workspace")
            object.__setattr__(self, name, value)
            if isinstance(value, Path) and hasattr(self, "transcript"):
                self.transcript.workspace = value
            _notify_workspace_change(self, previous)
            return
        if name == "transcript" and getattr(value, "workspace", None) is None and "workspace" in self.__dict__:
            value.workspace = self.workspace  # type: ignore[attr-defined]
        object.__setattr__(self, name, value)
        if name in _SESSION_ROW_FIELDS:
            _notify_row_change(self)

    @property
    def is_attention(self) -> bool:
        return self.status in ("waiting_approval", "waiting_question")

    @property
    def is_working(self) -> bool:
        return self.status in ("working", "starting")

    @property
    def is_live(self) -> bool:
        return self.is_attention or self.is_working or self.run_task is not None and not self.run_task.done()


#: Time window and decay constants for workspace activity scoring.
_DAY_SECONDS = 86_400.0
#: Each session's contribution halves every two days; age is clamped at zero for future timestamps.
WORKSPACE_HALF_LIFE_DAYS = 2.0
WORKSPACE_HALF_LIFE_SECONDS = WORKSPACE_HALF_LIFE_DAYS * _DAY_SECONDS
#: Scores below 1/16 of one fresh smallest session collapse to zero so cold workspaces can order
#: by last use / added_at instead of arbitrarily old history outranking a newly added empty row.
WORKSPACE_SCORE_FLOOR = 1.0 / 16.0
#: Conversation-file size thresholds in bytes (tier 0 below 64 KiB, tier 1 below 512 KiB,
#: tier 2 below 4 MiB, tier 3 at or above 4 MiB). The weight is ``1 + tier / 2``: 1, 1.5, 2, 2.5.
WORKSPACE_SIZE_TIERS = (64 * 1024, 512 * 1024, 4 * 1024 * 1024)


def _activity_now(now: float | None) -> float:
    """Return the finite moment scoring uses for ages and the recency tie-break."""
    current = time.time() if now is None else now
    if not math.isfinite(current):
        current = time.time()
    return current


def _size_tier(conversation_bytes: int | None) -> int:
    """Return the 0..3 size tier for a conversation file; unknown or unusable size is tier 0."""
    if conversation_bytes is None or conversation_bytes <= 0:
        return 0
    return sum(conversation_bytes >= threshold for threshold in WORKSPACE_SIZE_TIERS)


def _decay_factor(age: float) -> float:
    """Return ``2 ** (-age / half_life)`` with whole half-lives split off.

    Splitting whole half-lives and scaling with :func:`math.ldexp` keeps mathematically tied
    transitions (e.g. one fresh session vs four at four days old) exactly equal as the clock
    advances, instead of letting exponent rounding reorder them.
    """
    whole = math.floor(age / WORKSPACE_HALF_LIFE_SECONDS)
    if whole > 1024:
        return 0.0
    fraction = age - whole * WORKSPACE_HALF_LIFE_SECONDS
    return math.ldexp(2.0 ** (-fraction / WORKSPACE_HALF_LIFE_SECONDS), -whole)


def session_priority_tier(session: TuiSessionState) -> int:
    """Return the 0..4 status tier used to keep urgent/pinned sessions visible above history caps."""
    if session.is_attention:
        return 0
    if session.is_working:
        return 1
    if session.unread or session.sticky_tier2:
        return 2
    if session.pinned:
        return 3
    return 4


#: Rows produced by a conversation, not generic command Markdown, wait rows, or notices.
_CONVERSATION_KINDS = frozenset({EntryKind.USER, EntryKind.ANSWER, EntryKind.TOOL, EntryKind.CHANGES, EntryKind.RELAY})


def has_conversation_entries(transcript: Transcript) -> bool:
    """Return whether ``transcript`` contains evidence of a conversation.

    The verdict is remembered on the transcript against its ``version``. A score pass reads the
    conversation of every session in the workbench, and re-scanning a long conversation (or every
    welcome-banner draft) for every pass was the bulk of a sidebar frame; the version moves whenever
    anything in the list changes, so a cached answer cannot outlive the entry that decided it.
    """
    if transcript._conversation_version == transcript.version:
        return transcript._conversation_entries
    from zettcode.plugin_api.entries import ThinkingEntry
    from zettcode.presenters.text import COMPACTING_LABEL

    value = any(
        entry.kind in _CONVERSATION_KINDS or (isinstance(entry, ThinkingEntry) and entry.title != COMPACTING_LABEL)
        for entry in transcript.entries
    )
    transcript._conversation_version = transcript.version
    transcript._conversation_entries = value
    return value


def _is_scored_session(session: TuiSessionState) -> bool:
    """Return whether ``session`` represents real conversation activity for workspace scoring."""
    if not math.isfinite(session.last_activity_at) or session.last_activity_at <= 0.0:
        return False
    if (
        session.turn_started_at is not None
        or session.usage.requests > 0
        or has_conversation_entries(session.transcript)
        or (session.status == "unloaded" and session.session_id is not None and session.has_messages)
    ):
        return True
    if session.runtime_kind == "external" and session.external_events:
        from zettcode.sdk.external_history import HistoryEvent

        # A saved turn can replay as only notices (e.g. an interrupted turn or a legacy tool).
        return any(isinstance(event, HistoryEvent) and event.turn > 0 for event in session.external_events)
    return False


def _activity_score(scored: Iterable[TuiSessionState], current: float) -> float:
    """Return the decayed, size-weighted score of already-eligible sessions at ``current``."""
    contributions: list[float] = []
    for session in scored:
        age = max(0.0, current - session.last_activity_at)
        weight = 1.0 + _size_tier(session.conversation_bytes) / 2.0
        contributions.append(weight * _decay_factor(age))
    raw = math.fsum(contributions)
    return raw if raw >= WORKSPACE_SCORE_FLOOR else 0.0


def _scored_sessions(sessions: Iterable[TuiSessionState]) -> list[TuiSessionState]:
    """Return the sessions in ``sessions`` that count as real conversation activity, tested once each."""
    return [session for session in sessions if _is_scored_session(session)]


def _session_rollup(sessions: Iterable[TuiSessionState]) -> tuple[int, int, int]:
    """Return ``(attention_count, working_count, unread_count)`` for ``sessions`` in one pass."""
    attention = 0
    working = 0
    unread = 0
    for session in sessions:
        attention += int(session.is_attention)
        working += int(session.is_working)
        unread += int(session.unread)
    return attention, working, unread


def workspace_activity_score(sessions: Iterable[TuiSessionState], *, now: float | None = None) -> float:
    """Return the exponentially decayed, size-weighted activity score for a workspace's sessions.

    Every eligible session contributes ``size_weight * 2 ** (-age / half_life)``:
    - half-life: 2 days (one day retains about 71%, seven days about 8.8%);
    - size weight: 1, 1.5, 2 or 2.5 for tiers 0..3 (below 64 KiB, 512 KiB, 4 MiB, at least 4 MiB);
      an unknown or unusable size uses tier 0;
    - age is clamped at zero for future timestamps.

    Contributions from all eligible sessions are summed with no per-session cap or hard age
    cutoff. A raw total below ``WORKSPACE_SCORE_FLOOR`` collapses to zero so fully cold
    workspaces order by last use / added_at rather than arbitrarily old history.
    """
    return _activity_score(_scored_sessions(sessions), _activity_now(now))


def session_sort_key(session: TuiSessionState) -> tuple[int, float, str]:
    """Return the deterministic sort key for ``session`` inside its workspace.

    Pinned sessions stay at the top; within each group sessions are sorted strictly by
    ``last_activity_at`` descending so background status changes never reorder rows.
    """
    activity = session.last_activity_at if math.isfinite(session.last_activity_at) else 0.0
    return (0 if session.pinned else 1, -activity, session.key)


def workspace_sort_key(
    workspace: WorkspaceEntry,
    sessions: Sequence[TuiSessionState],
    *,
    now: float | None = None,
    reference: float | None = None,
    scored: Sequence[TuiSessionState] | None = None,
    score: float | None = None,
) -> tuple[int, float, float, float, str]:
    """Return the deterministic sort key for a workspace.

    Order: pinned first, then higher decayed activity score, then an ordering timestamp, then
    newer ``added_at``, then canonical path. Positive-score workspaces compare at ``reference``
    when supplied (a shared anchor frozen for the activity set, so advancing the clock cannot
    reorder mathematical ties); the actual score at ``now`` still decides whether a workspace is
    cold. A workspace with a positive score orders by its newest eligible session activity
    (clamped to ``now``). A cold workspace (score 0) orders by the newer of ``added_at`` and its
    newest eligible activity of any age, so fully cold workspaces keep last-used order while a
    newly added empty workspace still leads older cold history.

    ``scored`` may carry the already-filtered eligible sessions of a single pass, and ``score`` the
    already-computed score at ``now``, so neither the eligibility check (and any transcript read
    behind it) nor the decay sum is repeated per workspace.
    """
    current = _activity_now(now)
    eligible = _scored_sessions(sessions) if scored is None else scored
    actual_score = _activity_score(eligible, current) if score is None else score
    if actual_score <= 0:
        resolved = 0.0
    elif reference is None:
        resolved = actual_score
    else:
        resolved = _activity_score(eligible, min(_activity_now(reference), current))
    added = workspace.added_at if math.isfinite(workspace.added_at) else 0.0
    latest = max((min(session.last_activity_at, current) for session in eligible), default=0.0)
    order_at = latest if actual_score > 0 else max(added, latest)
    return (
        0 if workspace.pinned else 1,
        -resolved,
        -order_at,
        -added,
        str(workspace.path),
    )


@dataclass(frozen=True, slots=True)
class SortAnchor:
    """The sidebar row held at its place while the rows around it keep sorting live."""

    #: Workspace whose row is anchored, also when the anchored row is one of its sessions.
    workspace: Path
    #: The anchored session row, or None when the workspace header row itself is anchored.
    session_key: str | None = None
    #: Position of ``workspace`` among the ordered workspaces.
    workspace_index: int = 0
    #: Position of ``session_key`` among its workspace's visible sessions.
    session_index: int = 0


_T = TypeVar("_T")
_K = TypeVar("_K")
_V = TypeVar("_V")

_MISSING = object()


def _anchored_position(items: list[_T], matches: Callable[[_T], bool], index: int) -> list[_T]:
    """Move the item ``matches`` selects to ``index`` in ``items``; every other item keeps its relative order."""
    anchored = next((item for item in items if matches(item)), None)
    if anchored is None:
        return items
    rest = [item for item in items if not matches(item)]
    rest.insert(min(max(index, 0), len(rest)), anchored)
    return rest


def _same_session_key(session: TuiSessionState, key: str) -> bool:
    """Return whether ``session`` is the row named by ``key`` (paired with ``partial`` for anchoring)."""
    return session.key == key


class _RevisionSet:
    """A string set that bumps its workbench revision whenever its contents change."""

    def __init__(self, on_change: Callable[[], None]) -> None:
        self._items: set[str] = set()
        self._on_change = on_change

    def _bump(self) -> None:
        self._on_change()

    def __contains__(self, item: object) -> bool:
        return item in self._items

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def add(self, item: str) -> None:
        if item not in self._items:
            self._items.add(item)
            self._bump()

    def discard(self, item: str) -> None:
        if item in self._items:
            self._items.discard(item)
            self._bump()

    def update(self, items: Iterable[str]) -> None:
        before = len(self._items)
        self._items.update(items)
        if len(self._items) != before:
            self._bump()

    def clear(self) -> None:
        if self._items:
            self._items.clear()
            self._bump()

    def __or__(self, other: Iterable[str]) -> set[str]:
        return self._items | set(other)

    def __sub__(self, other: Iterable[str]) -> set[str]:
        return self._items - set(other)


class _RevisionDict(dict[_K, _V]):
    """A dict that bumps its workbench revision on every in-place change (insert, delete, clear, update)."""

    def __init__(self, on_change: Callable[[], None], bind: Callable[[_V], None] | None = None) -> None:
        super().__init__()
        self._on_change = on_change
        self._bind = bind

    def _bump(self) -> None:
        self._on_change()

    def _notify(self, value: _V) -> None:
        if self._bind is not None:
            self._bind(value)

    def __setitem__(self, key: _K, value: _V) -> None:
        super().__setitem__(key, value)
        self._notify(value)
        self._bump()

    def __delitem__(self, key: _K) -> None:
        super().__delitem__(key)
        self._bump()

    def pop(self, key: _K, default: Any = _MISSING) -> Any:
        if key in self:
            value = super().pop(key)
            self._bump()
            return value
        if default is _MISSING:
            raise KeyError(key)
        return default

    def popitem(self) -> Any:
        item = super().popitem()
        self._bump()
        return item

    def clear(self) -> None:
        if self:
            super().clear()
            self._bump()

    def update(self, *args: Any, **kwargs: Any) -> None:
        if args or kwargs:
            for key, value in dict(*args, **kwargs).items():
                self[key] = value

    def setdefault(self, key: _K, default: Any = None) -> Any:
        if key in self:
            return self[key]
        self[key] = default
        return default

    def __ior__(self, other: Any) -> _RevisionDict[_K, _V]:  # type: ignore[override, misc]
        self.update(other)
        return self


class _SessionMap(dict[str, TuiSessionState]):
    """The workbench's ``sessions`` mapping, keeping the workspace index and revision in step.

    Every write through this mapping re-files the session under its normalized workspace, so
    :meth:`WorkbenchState.sessions_in` never scans every session and a replacement session written
    directly (the primary-state rebuild) cannot leave the index pointing at the old object.
    """

    def __init__(self, workbench: WorkbenchState) -> None:
        super().__init__()
        self._workbench = workbench

    def __setitem__(self, key: str, session: TuiSessionState) -> None:
        old = self.get(key)
        if old is not None:
            self._workbench._unfile_session(old)
        object.__setattr__(session, "workspace", normalize_workspace(session.workspace))
        super().__setitem__(key, session)
        self._workbench._file_session(session)
        self._workbench._remember_session_order(key)
        self._workbench._bump()

    def __delitem__(self, key: str) -> None:
        session = self[key]
        super().__delitem__(key)
        self._workbench._unfile_session(session)
        self._workbench._forget_session_order(key)
        self._workbench._bump()

    def pop(self, key: str, default: Any = _MISSING) -> Any:
        if key in self:
            session = self[key]
            super().__delitem__(key)
            self._workbench._unfile_session(session)
            self._workbench._forget_session_order(key)
            self._workbench._bump()
            return session
        if default is _MISSING:
            raise KeyError(key)
        return default

    def popitem(self) -> tuple[str, TuiSessionState]:
        key, session = super().popitem()
        self._workbench._unfile_session(session)
        self._workbench._forget_session_order(key)
        self._workbench._bump()
        return key, session

    def setdefault(self, key: str, default: Any = None) -> Any:
        if key in self:
            return self[key]
        self[key] = default
        return default

    def clear(self) -> None:
        if self:
            for session in self.values():
                self._workbench._unfile_session(session)
            super().clear()
            self._workbench._forget_all_session_order()
            self._workbench._bump()

    def update(self, *args: Any, **kwargs: Any) -> None:
        for key, session in dict(*args, **kwargs).items():
            self[key] = session

    def __ior__(self, other: Any) -> _SessionMap:  # type: ignore[override, misc]
        self.update(other)
        return self


@dataclass(frozen=True, slots=True)
class WorkspaceRows:
    """One workspace's rows and live rollups for a single sidebar pass."""

    path: Path
    entry: WorkspaceEntry
    sessions: tuple[TuiSessionState, ...]
    visible: tuple[TuiSessionState, ...]
    hidden: int
    can_collapse: bool
    score: float
    summary: tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class WorkbenchRows:
    """Everything one sidebar render pass reads, computed in a single pass over the workbench.

    ``WorkspaceSidebar`` caches this keyed on :attr:`WorkbenchState.revision`: a frame that only
    scrolls, hovers or moves the selection reuses it, while any mutation of a session, workspace,
    bot or the sort anchor bumps the revision and rebuilds it on the next render.
    """

    revision: int
    #: Clock moment the time-decayed scores and ordering were computed at.
    computed_at: float
    workspaces: tuple[WorkspaceRows, ...]
    labels: dict[Path, str]
    scores: dict[Path, float]
    summaries: dict[Path, tuple[int, int, int]]
    counts: dict[Path, int]
    bots: tuple[BotEntry, ...]
    bot_sessions: dict[str, TuiSessionState]
    bots_summary: tuple[int, int, int]
    workspaces_summary: tuple[int, int, int]
    global_summary: tuple[int, int, int]
    #: Whether any painted row shows a working spinner (a bot row or a visible session row).
    spinning: bool


class WorkbenchState:
    """In-memory multi-workspace, multi-session state with anti-jitter ordering."""

    def __init__(
        self,
        primary_workspace: Path,
        *,
        now: float = 0.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._clock: Callable[[], float] = time.time if clock is None else clock
        #: Monotone counter bumped by every mutation that can change rows, ordering, scores or rollups.
        self._revision = 0
        self._cache_revision = -1
        self._sessions_by_workspace: dict[Path, dict[str, TuiSessionState]] = {}
        #: Workspace each indexed session key was filed under; unfiling reads this instead of the live attribute.
        self._filed_workspace: dict[str, Path] = {}
        #: Insertion order of the ``sessions`` mapping, so a bucket can be returned in registration order.
        self._session_order: dict[str, int] = {}
        self._next_session_order = 0
        self._sessions_in_cache: dict[Path, tuple[TuiSessionState, ...]] = {}
        self._bot_sessions_cache: dict[str, TuiSessionState] | None = None
        self._owned_bot_keys_cache: set[str] | None = None
        self._workspace_summary_cache: dict[Path, tuple[int, int, int]] = {}
        self._workspaces_summary_cache: tuple[int, int, int] | None = None
        self._bots_summary_cache: tuple[int, int, int] | None = None
        self._global_summary_cache: tuple[int, int, int] | None = None
        self._workspaces: _RevisionDict[Path, WorkspaceEntry] = _RevisionDict(self._bump, self._bind_entry)
        self._bots: _RevisionDict[str, BotEntry] = _RevisionDict(self._bump, self._bind_entry)
        self._sessions: _SessionMap = _SessionMap(self)
        self._hidden_keys: _RevisionSet = _RevisionSet(self._bump)
        self._pinned_session_keys: _RevisionSet = _RevisionSet(self._bump)
        self._pinned_bot_ids: _RevisionSet = _RevisionSet(self._bump)
        self._active_session_key: str | None = None
        self._bots_section_collapsed = False
        self._workspaces_section_collapsed = False
        self._bots_section_ratio: float | None = None
        #: True while the background disk scan is in flight; an anchor requested then is not applied to the
        #: empty pre-scan scores — ``finish_discovery`` re-anchors the held row once the real scores are in.
        self._discovery_pending = False
        self.sidebar_visible: bool = False
        self.sidebar_width: int = DEFAULT_SIDEBAR_WIDTH
        self.right_panel_width: int = DEFAULT_RIGHT_PANEL_WIDTH
        #: True once the one-shot startup disk scan has settled — merged or failed; a settled scan is not retried.
        self.discovered: bool = False
        self._sort_anchor: SortAnchor | None = None
        self.ensure_workspace(primary_workspace, added_at=now)

    # -- mutation tracking ---------------------------------------------------
    @property
    def revision(self) -> int:
        """A counter bumped by every mutation that can change the sidebar's rows, order, scores or rollups."""
        return self._revision

    def _bump(self) -> None:
        """Record a row-relevant mutation; the next sidebar pass rebuilds its cached row model."""
        self._revision += 1

    def touch(self) -> None:
        """Mark cached sidebar rows stale after a change the state's own hooks cannot observe."""
        self._bump()

    def _bind_entry(self, entry: object) -> None:
        """Attach the row-change hook to a workspace or bot entry inserted into the state."""
        if entry is None:
            return
        object.__setattr__(entry, "_on_row_change", self._bump)

    def _remember_session_order(self, key: str) -> None:
        """Record ``key``'s place in the ``sessions`` mapping when it is inserted for the first time."""
        if key not in self._session_order:
            self._next_session_order += 1
            self._session_order[key] = self._next_session_order

    def _forget_session_order(self, key: str) -> None:
        """Drop ``key``'s recorded place when it leaves the ``sessions`` mapping."""
        self._session_order.pop(key, None)

    def _forget_all_session_order(self) -> None:
        """Drop every recorded place when the ``sessions`` mapping is cleared."""
        self._session_order.clear()

    def _session_workspace_changed(self, session: TuiSessionState, previous: object) -> None:
        """Re-file a registered session whose ``workspace`` attribute was reassigned.

        The attribute is normalized like ``add_session`` does, so the index bucket and the stored path
        always agree. A session no longer in ``sessions`` keeps its old place untouched.
        """
        if self._sessions.get(session.key) is not session:
            self._bump()
            return
        normalized = normalize_workspace(session.workspace)
        if session.workspace != normalized:
            object.__setattr__(session, "workspace", normalized)
        old_path = self._filed_workspace.get(session.key)
        if old_path is None and isinstance(previous, (Path, str)):
            old_path = normalize_workspace(previous)
        if old_path != normalized:
            self._unfile_session(session)
            self._file_session(session)
        self._bump()

    def _file_session(self, session: TuiSessionState) -> None:
        """Put ``session`` in the workspace index under its normalized workspace and attach its hooks."""
        path = normalize_workspace(session.workspace)
        bucket = self._sessions_by_workspace.get(path)
        if bucket is None:
            bucket = self._sessions_by_workspace[path] = {}
        bucket[session.key] = session
        self._filed_workspace[session.key] = path
        self._remember_session_order(session.key)
        object.__setattr__(session, "_on_row_change", self._bump)
        object.__setattr__(session, "_on_workspace_change", self._session_workspace_changed)

    def _unfile_session(self, session: TuiSessionState) -> None:
        """Take ``session`` out of the workspace index and detach its hooks."""
        path = self._filed_workspace.pop(session.key, None)
        if path is not None:
            bucket = self._sessions_by_workspace.get(path)
            if bucket is not None and bucket.get(session.key) is session:
                del bucket[session.key]
                if not bucket:
                    del self._sessions_by_workspace[path]
        for hook in ("_on_row_change", "_on_workspace_change"):
            listener = session.__dict__.get(hook)
            if listener is not None and getattr(listener, "__self__", None) is self:
                object.__setattr__(session, hook, None)

    def _start_pass(self) -> None:
        """Drop the per-revision lazy caches when the workbench changed since they were filled."""
        if self._cache_revision == self._revision:
            return
        self._cache_revision = self._revision
        self._sessions_in_cache.clear()
        self._bot_sessions_cache = None
        self._owned_bot_keys_cache = None
        self._workspace_summary_cache.clear()
        self._workspaces_summary_cache = None
        self._bots_summary_cache = None
        self._global_summary_cache = None

    @property
    def workspaces(self) -> dict[Path, WorkspaceEntry]:
        return self._workspaces

    @property
    def bots(self) -> dict[str, BotEntry]:
        return self._bots

    @property
    def sessions(self) -> dict[str, TuiSessionState]:
        return self._sessions

    @property
    def hidden_keys(self) -> _RevisionSet:
        return self._hidden_keys

    @property
    def pinned_session_keys(self) -> _RevisionSet:
        return self._pinned_session_keys

    @property
    def pinned_bot_ids(self) -> _RevisionSet:
        return self._pinned_bot_ids

    @property
    def active_session_key(self) -> str | None:
        return self._active_session_key

    @active_session_key.setter
    def active_session_key(self, value: str | None) -> None:
        if value != self._active_session_key:
            self._active_session_key = value
            self._bump()

    @property
    def bots_section_collapsed(self) -> bool:
        return self._bots_section_collapsed

    @bots_section_collapsed.setter
    def bots_section_collapsed(self, value: bool) -> None:
        value = bool(value)
        if value != self._bots_section_collapsed:
            self._bots_section_collapsed = value
            self._bump()

    @property
    def workspaces_section_collapsed(self) -> bool:
        return self._workspaces_section_collapsed

    @workspaces_section_collapsed.setter
    def workspaces_section_collapsed(self, value: bool) -> None:
        value = bool(value)
        if value != self._workspaces_section_collapsed:
            self._workspaces_section_collapsed = value
            self._bump()

    @property
    def bots_section_ratio(self) -> float | None:
        """Persisted vertical share (0..1) of the left sidebar body allocated to BOTS, or None for auto-fit."""
        return self._bots_section_ratio

    @bots_section_ratio.setter
    def bots_section_ratio(self, value: float | None) -> None:
        clamped = None if value is None else round(clamp_section_split_ratio(value), 6)
        if clamped != self._bots_section_ratio:
            self._bots_section_ratio = clamped

    @property
    def discovery_pending(self) -> bool:
        return self._discovery_pending

    @discovery_pending.setter
    def discovery_pending(self, value: bool) -> None:
        value = bool(value)
        if value != self._discovery_pending:
            self._discovery_pending = value
            self._bump()

    def upsert_bot(self, entry: BotEntry) -> BotEntry:
        """Register or update a first-class Bot entry shown under the ``BOTS`` section."""
        entry.workspace = normalize_workspace(entry.workspace)
        object.__setattr__(entry, "_on_row_change", self._bump)
        if entry.bot_id in self.pinned_bot_ids:
            entry.pinned = True
        elif entry.pinned:
            self.pinned_bot_ids.add(entry.bot_id)
        self.bots[entry.bot_id] = entry
        return entry

    def remove_bot(self, bot_id: str) -> BotEntry | None:
        """Remove a Bot entry from the ``BOTS`` section and clear its pin record if registered."""
        self.pinned_bot_ids.discard(bot_id)
        return self.bots.pop(bot_id, None)

    def ordered_bots(self) -> list[BotEntry]:
        """Return registered Bots sorted pinned-first, then case-insensitively by name."""
        return sorted(
            self.bots.values(),
            key=lambda item: (0 if item.pinned else 1, item.name.casefold(), item.bot_id),
        )

    @staticmethod
    def _is_owned_by_bot(session: TuiSessionState, bot_id: str, workspace: Path | None = None) -> bool:
        if session.runtime_kind != "native" or session.mode != MODE_BOT or session.bot_id != bot_id:
            return False
        if workspace is not None and normalize_workspace(session.workspace) != normalize_workspace(workspace):
            return False
        return True

    def bot_sessions(self) -> dict[str, TuiSessionState]:
        """Map each registered ``bot_id`` to its single owned visible session in O(B + S), cached per revision."""
        if not self.bots:
            return {}
        self._start_pass()
        if self._bot_sessions_cache is None:
            self._bot_sessions_cache = self._compute_bot_sessions()
        return self._bot_sessions_cache

    def _compute_bot_sessions(self) -> dict[str, TuiSessionState]:
        resolved: dict[str, TuiSessionState] = {}
        unresolved: set[str] = set()
        for bot_id, entry in self.bots.items():
            if entry.session_key is not None:
                linked = self.sessions.get(entry.session_key)
                if (
                    linked is not None
                    and linked.key not in self.hidden_keys
                    and self._is_owned_by_bot(linked, bot_id, entry.workspace)
                ):
                    resolved[bot_id] = linked
                    continue
            unresolved.add(bot_id)
        if unresolved:
            for session in self.sessions.values():
                if (
                    session.key not in self.hidden_keys
                    and session.bot_id in unresolved
                    and self._is_owned_by_bot(session, session.bot_id, self.bots[session.bot_id].workspace)
                ):
                    resolved[session.bot_id] = session
                    unresolved.discard(session.bot_id)
                    if not unresolved:
                        break
        return resolved

    def session_for_bot(self, bot_id: str) -> TuiSessionState | None:
        """Return the single primary conversation owned by ``bot_id``, if present in the workbench."""
        entry = self.bots.get(bot_id)
        expected_ws = entry.workspace if entry is not None else None
        if entry is not None and entry.session_key is not None:
            linked = self.sessions.get(entry.session_key)
            if (
                linked is not None
                and linked.key not in self.hidden_keys
                and self._is_owned_by_bot(linked, bot_id, expected_ws)
            ):
                return linked
        for session in self.sessions.values():
            if session.key not in self.hidden_keys and self._is_owned_by_bot(session, bot_id, expected_ws):
                return session
        return None

    @staticmethod
    def _bot_entry_live_flags(entry: BotEntry, linked: TuiSessionState | None) -> tuple[bool, bool, bool]:
        attention = (linked is not None and linked.is_attention) or entry.status in (
            "waiting_approval",
            "waiting_question",
        )
        working = (
            (linked is not None and linked.is_working)
            or entry.status in ("working", "starting")
            or entry.running_tasks > 0
        )
        unread = linked is not None and linked.unread
        return attention, working, unread

    def bot_live_flags(
        self,
        bot_id: str,
        *,
        bot_sessions: Mapping[str, TuiSessionState] | None = None,
    ) -> tuple[bool, bool, bool]:
        """Return ``(attention, working, unread)`` for one registered Bot, combining entry and linked session."""
        entry = self.bots.get(bot_id)
        if entry is None:
            return False, False, False
        linked = bot_sessions.get(bot_id) if bot_sessions is not None else self.session_for_bot(bot_id)
        return self._bot_entry_live_flags(entry, linked)

    def bots_summary(
        self,
        *,
        bot_sessions: Mapping[str, TuiSessionState] | None = None,
    ) -> tuple[int, int, int]:
        """Return ``(attention_count, working_count, unread_count)`` across registered Bots, cached per revision."""
        if not self.bots:
            return 0, 0, 0
        if bot_sessions is None:
            self._start_pass()
            if self._bots_summary_cache is None:
                self._bots_summary_cache = self._bots_summary(self.bot_sessions())
            return self._bots_summary_cache
        return self._bots_summary(bot_sessions)

    def _bots_summary(self, bot_sessions: Mapping[str, TuiSessionState]) -> tuple[int, int, int]:
        attention = 0
        working = 0
        unread = 0
        for bot_id, entry in self.bots.items():
            bot_attn, bot_work, bot_unread = self._bot_entry_live_flags(entry, bot_sessions.get(bot_id))
            attention += int(bot_attn)
            working += int(bot_work)
            unread += int(bot_unread)
        return attention, working, unread

    def ensure_workspace(
        self,
        workspace: Path | str,
        *,
        pinned: bool = False,
        collapsed: bool = False,
        added_at: float = 0.0,
        default_harness: str | None = None,
        default_model: str | None = None,
        show_all_history: bool = False,
    ) -> WorkspaceEntry:
        norm = normalize_workspace(workspace)
        existing = self.workspaces.get(norm)
        if existing is not None:
            if pinned:
                existing.pinned = True
            if collapsed:
                existing.collapsed = True
            if default_harness is not None:
                existing.default_harness = default_harness
            if default_model is not None:
                existing.default_model = default_model
            if show_all_history:
                existing.show_all_history = True
            return existing
        entry = WorkspaceEntry(
            path=norm,
            pinned=pinned,
            collapsed=collapsed,
            added_at=added_at,
            default_harness=default_harness,
            default_model=default_model,
            show_all_history=show_all_history,
        )
        object.__setattr__(entry, "_on_row_change", self._bump)
        self.workspaces[norm] = entry
        return entry

    def add_session(self, session: TuiSessionState) -> TuiSessionState:
        """Register or update ``session`` and ensure its workspace exists."""
        norm = normalize_workspace(session.workspace)
        session.workspace = norm
        if session.key in self.pinned_session_keys:
            session.pinned = True
        elif session.pinned:
            self.pinned_session_keys.add(session.key)
        self.ensure_workspace(norm, added_at=session.last_activity_at)
        self.hidden_keys.discard(session.key)
        self.sessions[session.key] = session
        return session

    def remove_session(self, session_key: str, *, hide_only: bool = True) -> TuiSessionState | None:
        """Close/hide ``session_key`` from the active list without deleting disk history."""
        removed = self.sessions.pop(session_key, None)
        if hide_only:
            self.hidden_keys.add(session_key)
        if self.active_session_key == session_key:
            self.active_session_key = None
        return removed

    def rebind_session_id(self, session_key: str, session_id: str) -> None:
        """Record the concrete backend id for an unstarted draft."""
        if (session := self.sessions.get(session_key)) is not None:
            session.session_id = session_id

    def rekey_session(self, old_key: str, new_key: str, *, session_id: str | None = None) -> TuiSessionState | None:
        """Move ``old_key`` to ``new_key`` in-place when a draft binds to a concrete session id."""
        session = self.sessions.get(old_key)
        if session is None:
            return None
        if session_id is not None:
            session.session_id = session_id
        if old_key != new_key and new_key not in self.sessions:
            del self.sessions[old_key]
            session.key = new_key
            if old_key in self.pinned_session_keys:
                self.pinned_session_keys.discard(old_key)
                self.pinned_session_keys.add(new_key)
            if new_key in self.pinned_session_keys:
                session.pinned = True
            if session.driver is not None and hasattr(session.driver, "session_key"):
                session.driver.session_key = new_key
            self.sessions[new_key] = session
            if self.active_session_key == old_key:
                self.active_session_key = new_key
            for bot in self.bots.values():
                if bot.session_key == old_key:
                    bot.session_key = new_key
        return session

    def active_session(self) -> TuiSessionState | None:
        if self.active_session_key is None:
            return None
        return self.sessions.get(self.active_session_key)

    def activate_session(self, session_key: str) -> TuiSessionState | None:
        """Switch ``active_session_key`` to ``session_key``, applying sticky-reading rules."""
        target = self.sessions.get(session_key)
        if target is None:
            return None
        previous = self.active_session()
        if previous is not None and previous.key != session_key:
            previous.sticky_tier2 = False
        self.active_session_key = session_key
        if target.unread:
            target.unread = False
            target.sticky_tier2 = True
        return target

    @property
    def sort_frozen(self) -> bool:
        """Whether an anchored row is in force; false while startup discovery still decides the scores."""
        return self._active_anchor() is not None

    def set_sort_anchor(self, workspace: Path | str, session_key: str | None = None) -> None:
        """Hold one sidebar row at its place while the rest of the sidebar keeps sorting live around it.

        ``workspace`` names the anchored row's workspace; ``session_key`` names the row itself when it is a
        session row, or is ``None`` for the workspace header row. Only those two row kinds anchor: a ``more``
        or ``less`` row maps to its workspace header, and the add row has no anchor of its own. The place is
        read from the order the sidebar shows now — with any previous anchor still in force — so moving the
        highlight keeps the newly selected row exactly where the reader moved it to. A ``session_key`` that is
        not currently visible anchors the workspace header row instead.
        """
        try:
            norm = normalize_workspace(workspace)
        except OSError:
            self.clear_sort_anchor()
            return
        if norm not in self.workspaces:
            self.clear_sort_anchor()
            return
        session_index = 0
        if session_key is not None:
            visible, _ = self.visible_sessions(norm)
            keys = [s.key for s in visible]
            if session_key in keys:
                session_index = keys.index(session_key)
            else:
                session_key = None
        order = self.ordered_workspaces()
        anchor = SortAnchor(
            workspace=norm,
            session_key=session_key,
            workspace_index=order.index(norm),
            session_index=session_index,
        )
        if anchor != self._sort_anchor:
            self._sort_anchor = anchor
            self._bump()

    def clear_sort_anchor(self) -> None:
        """Release the held row so the whole sidebar sorts live again."""
        if self._sort_anchor is not None:
            self._sort_anchor = None
            self._bump()

    def _active_anchor(self) -> SortAnchor | None:
        """Return the anchor in force; none while startup discovery still decides the scores."""
        anchor = self._sort_anchor
        if anchor is None or self.discovery_pending:
            return None
        if anchor.workspace not in self.workspaces:
            # The anchored workspace was dropped; do not let the stale anchor revive if it is added back.
            self._sort_anchor = None
            self._bump()
            return None
        return anchor

    def finish_discovery(self) -> None:
        """Mark startup discovery settled — merged or failed — and put a held row where the order places it."""
        anchor = self._sort_anchor
        self.discovery_pending = False
        self.discovered = True
        if self._sort_anchor is not None:
            self._sort_anchor = None
            self._bump()
        if anchor is not None:
            self.set_sort_anchor(anchor.workspace, anchor.session_key)

    def _owned_bot_session_keys(self) -> set[str]:
        """Return the session keys currently shown as primary rows inside the ``BOTS`` section, cached per revision."""
        self._start_pass()
        if self._owned_bot_keys_cache is None:
            self._owned_bot_keys_cache = {session.key for session in self.bot_sessions().values()}
        return self._owned_bot_keys_cache

    def _workspace_sessions(self, norm: Path) -> tuple[TuiSessionState, ...]:
        """Return the visible sessions filed under normalized ``norm``, cached per revision."""
        self._start_pass()
        cached = self._sessions_in_cache.get(norm)
        if cached is None:
            bucket = self._sessions_by_workspace.get(norm)
            if not bucket:
                cached = ()
            else:
                owned_bot_keys = self._owned_bot_session_keys()
                hidden = self.hidden_keys
                ordered = sorted(bucket.items(), key=lambda item: self._session_order.get(item[0], 0))
                cached = tuple(session for key, session in ordered if key not in hidden and key not in owned_bot_keys)
            self._sessions_in_cache[norm] = cached
        return cached

    def sessions_in(self, workspace: Path) -> list[TuiSessionState]:
        """Return the visible sessions of ``workspace`` in registration order, from the workspace index."""
        return list(self._workspace_sessions(normalize_workspace(workspace)))

    def workspace_score(self, workspace: Path, *, now: float | None = None) -> float:
        """Return the current decayed, size-weighted activity score for ``workspace``."""
        norm = normalize_workspace(workspace)
        moment = self._clock() if now is None else now
        return _activity_score(_scored_sessions(self._workspace_sessions(norm)), _activity_now(moment))

    def _prepared_workspaces(
        self,
        current: float,
    ) -> tuple[
        list[Path],
        dict[Path, tuple[TuiSessionState, ...]],
        dict[Path, list[TuiSessionState]],
        float,
    ]:
        """Collect every workspace's session list, eligible subset and the shared ordering reference once.

        The eligible (scored) subset is computed one session at a time here, so neither the sort key
        nor the per-workspace score repeats the eligibility check (or the transcript read behind
        it) for every workspace in a nested loop.
        """
        paths = list(self.workspaces.keys())
        sessions_by_workspace: dict[Path, tuple[TuiSessionState, ...]] = {}
        scored_by_workspace: dict[Path, list[TuiSessionState]] = {}
        reference: float | None = None
        for path in paths:
            sessions = self._workspace_sessions(path)
            scored = _scored_sessions(sessions)
            sessions_by_workspace[path] = sessions
            scored_by_workspace[path] = scored
            for session in scored:
                activity = min(session.last_activity_at, current)
                if reference is None or activity > reference:
                    reference = activity
        return paths, sessions_by_workspace, scored_by_workspace, current if reference is None else reference

    def ordered_workspaces(self, *, now: float | None = None) -> list[Path]:
        """Return workspaces sorted by pinned + activity score + recency, holding an anchored row in place."""
        moment = self._clock() if now is None else now
        current = _activity_now(moment)
        self._start_pass()
        paths, sessions_by_workspace, scored_by_workspace, reference = self._prepared_workspaces(current)
        live = sorted(
            paths,
            key=lambda path: workspace_sort_key(
                self.workspaces[path],
                sessions_by_workspace[path],
                now=current,
                reference=reference,
                scored=scored_by_workspace[path],
            ),
        )
        anchor = self._active_anchor()
        if anchor is None:
            return live
        return _anchored_position(live, lambda path: path == anchor.workspace, anchor.workspace_index)

    def ordered_sessions(
        self,
        workspace: Path,
        *,
        sessions: Sequence[TuiSessionState] | None = None,
    ) -> list[TuiSessionState]:
        """Return sessions in ``workspace`` sorted pinned-first then by ``last_activity_at`` descending."""
        items = self._workspace_sessions(normalize_workspace(workspace)) if sessions is None else sessions
        return sorted(items, key=session_sort_key)

    def _visible_slice(
        self,
        ordered: Sequence[TuiSessionState],
        entry: WorkspaceEntry | None,
        *,
        cap: int,
        session_anchor: str | None,
    ) -> tuple[list[TuiSessionState], int]:
        """Enforce the paginated Tier 4 display limit on already-ordered sessions.

        Activating, focusing, or hovering a Tier 4 session never increases the visible count past
        ``limit``. If the active or anchored Tier 4 session would otherwise fall past ``limit``
        (for example when opened from search or displaced by newer sessions), it replaces the
        oldest visible non-active Tier 4 row so switching workspaces never collapses or expands
        either workspace's visible session count.
        """
        if entry is not None and entry.show_all_history:
            return list(ordered), 0
        limit = max(cap, entry.history_limit) if entry is not None else cap
        active_key = self.active_session_key
        visible: list[TuiSessionState] = []
        tier4_seen = 0
        hidden = 0
        active_outside: TuiSessionState | None = None
        anchored_outside: TuiSessionState | None = None
        for session in ordered:
            if session_priority_tier(session) < 4:
                visible.append(session)
            elif tier4_seen < limit:
                visible.append(session)
                tier4_seen += 1
            else:
                if session.key == active_key:
                    active_outside = session
                elif session.key == session_anchor:
                    anchored_outside = session
                hidden += 1
        if active_outside is not None:
            if limit > 0:
                replaced = False
                for idx in range(len(visible) - 1, -1, -1):
                    candidate = visible[idx]
                    if (
                        session_priority_tier(candidate) >= 4
                        and candidate.key != active_key
                        and candidate.key != session_anchor
                        and not candidate.pinned
                    ):
                        visible[idx] = active_outside
                        replaced = True
                        break
                if not replaced:
                    for idx in range(len(visible) - 1, -1, -1):
                        candidate = visible[idx]
                        if (
                            session_priority_tier(candidate) >= 4
                            and candidate.key != active_key
                            and not candidate.pinned
                        ):
                            visible[idx] = active_outside
                            break
            else:
                visible.append(active_outside)
                hidden = max(0, hidden - 1)
        if anchored_outside is not None and limit > 0:
            for idx in range(len(visible) - 1, -1, -1):
                candidate = visible[idx]
                if session_priority_tier(candidate) >= 4 and candidate.key != active_key and not candidate.pinned:
                    visible[idx] = anchored_outside
                    break
        return visible, hidden

    def visible_sessions(
        self,
        workspace: Path,
        *,
        cap: int = TIER4_DISPLAY_CAP,
        ordered: Sequence[TuiSessionState] | None = None,
    ) -> tuple[list[TuiSessionState], int]:
        """Return ``(visible, hidden_tier4_count)`` enforcing the paginated Tier 4 display limit.

        A session row anchored in this workspace is held at its visible position while the other sessions
        keep sorting live around it. ``ordered`` may carry the already-sorted sessions of one pass.
        """
        norm = normalize_workspace(workspace)
        entry = self.workspaces.get(norm)
        session_list = self.ordered_sessions(norm) if ordered is None else ordered
        anchor = self._active_anchor()
        session_anchor = anchor.session_key if anchor is not None and anchor.workspace == norm else None
        visible, hidden = self._visible_slice(session_list, entry, cap=cap, session_anchor=session_anchor)
        if anchor is not None and session_anchor is not None:
            visible = _anchored_position(visible, lambda session: session.key == session_anchor, anchor.session_index)
        return visible, hidden

    def _can_collapse(self, sessions: Iterable[TuiSessionState], *, cap: int) -> bool:
        """Return whether the sessions of an already-resolved workspace have more Tier 4 rows than ``cap``."""
        tier4_total = sum(1 for s in sessions if session_priority_tier(s) >= 4)
        return tier4_total > cap

    def can_collapse_history(
        self,
        workspace: Path,
        *,
        cap: int = TIER4_DISPLAY_CAP,
        sessions: Sequence[TuiSessionState] | None = None,
    ) -> bool:
        """Return whether ``workspace`` has expanded beyond its initial history page."""
        norm = normalize_workspace(workspace)
        entry = self.workspaces.get(norm)
        if entry is None:
            return False
        if not entry.show_all_history and entry.history_limit <= cap:
            return False
        items = self._workspace_sessions(norm) if sessions is None else sessions
        return self._can_collapse(items, cap=cap)

    def expand_workspace_history(self, workspace: Path, *, step: int = HISTORY_PAGE_STEP) -> int:
        """Reveal up to ``step`` more Tier 4 sessions for ``workspace`` and return the new limit."""
        entry = self.ensure_workspace(workspace)
        entry.history_limit = max(TIER4_DISPLAY_CAP, entry.history_limit) + max(1, step)
        return entry.history_limit

    def collapse_workspace_history(self, workspace: Path, *, cap: int = TIER4_DISPLAY_CAP) -> None:
        """Reset ``workspace`` back to the compact initial Tier 4 history page."""
        entry = self.ensure_workspace(workspace)
        entry.show_all_history = False
        entry.history_limit = cap

    def workspace_summary(
        self,
        workspace: Path,
        *,
        sessions: Sequence[TuiSessionState] | None = None,
    ) -> tuple[int, int, int]:
        """Return ``(attention_count, working_count, unread_count)`` for ``workspace``, cached per revision."""
        norm = normalize_workspace(workspace)
        if sessions is not None:
            return _session_rollup(sessions)
        self._start_pass()
        cached = self._workspace_summary_cache.get(norm)
        if cached is None:
            cached = _session_rollup(self._workspace_sessions(norm))
            self._workspace_summary_cache[norm] = cached
        return cached

    def _workspaces_rollup(self, excluded: set[str]) -> tuple[int, int, int]:
        hidden = self.hidden_keys
        attention = 0
        working = 0
        unread = 0
        for session in self.sessions.values():
            if session.key in hidden or session.key in excluded:
                continue
            attention += int(session.is_attention)
            working += int(session.is_working)
            unread += int(session.unread)
        return attention, working, unread

    def workspaces_summary(
        self,
        *,
        owned_bot_keys: set[str] | None = None,
    ) -> tuple[int, int, int]:
        """Return ``(attention_count, working_count, unread_count)`` across workspace sessions, cached per revision."""
        if owned_bot_keys is None:
            self._start_pass()
            if self._workspaces_summary_cache is None:
                self._workspaces_summary_cache = self._workspaces_rollup(self._owned_bot_session_keys())
            return self._workspaces_summary_cache
        return self._workspaces_rollup(owned_bot_keys)

    def global_summary(self) -> tuple[int, int, int]:
        """Return ``(attention_count, working_count, unread_count)`` across all workspaces and Bots, cached per revision."""
        self._start_pass()
        if self._global_summary_cache is None:
            bot_sessions = self.bot_sessions()
            owned_bot_keys = {session.key for session in bot_sessions.values()}
            ws_attn, ws_work, ws_unread = self._workspaces_rollup(owned_bot_keys)
            bot_attn, bot_work, bot_unread = self._bots_summary(bot_sessions)
            self._global_summary_cache = ws_attn + bot_attn, ws_work + bot_work, ws_unread + bot_unread
        return self._global_summary_cache

    def sidebar_rows(self, *, now: float | None = None, cap: int = TIER4_DISPLAY_CAP) -> WorkbenchRows:
        """Compute every sidebar row input and live rollup in one pass over the workbench.

        Each workspace's session list, eligible scoring subset, sort key, visible slice, score and
        rollup is computed once here instead of per nested call. ``WorkspaceSidebar`` caches the
        result against :attr:`revision`, so a frame that only scrolls, hovers or moves the
        selection pays nothing beyond the cache check.
        """
        current = _activity_now(self._clock() if now is None else now)
        self._start_pass()
        paths, sessions_by_workspace, scored_by_workspace, reference = self._prepared_workspaces(current)
        scores: dict[Path, float] = {path: _activity_score(scored_by_workspace[path], current) for path in paths}
        keys = {
            path: workspace_sort_key(
                self.workspaces[path],
                sessions_by_workspace[path],
                now=current,
                reference=reference,
                scored=scored_by_workspace[path],
                score=scores[path],
            )
            for path in paths
        }
        ordered_paths = sorted(paths, key=lambda path: keys[path])
        anchor = self._active_anchor()
        if anchor is not None:
            ordered_paths = _anchored_position(
                ordered_paths, lambda path: path == anchor.workspace, anchor.workspace_index
            )
        revision = self._revision
        rows: list[WorkspaceRows] = []
        summaries: dict[Path, tuple[int, int, int]] = {}
        counts: dict[Path, int] = {}
        for path in ordered_paths:
            entry = self.workspaces[path]
            sessions = sessions_by_workspace[path]
            ordered = sorted(sessions, key=session_sort_key)
            session_anchor = anchor.session_key if anchor is not None and anchor.workspace == path else None
            visible, hidden = self._visible_slice(ordered, entry, cap=cap, session_anchor=session_anchor)
            if anchor is not None and session_anchor is not None:
                visible = _anchored_position(
                    visible, partial(_same_session_key, key=session_anchor), anchor.session_index
                )
            can_collapse = (
                False
                if not entry.show_all_history and entry.history_limit <= cap
                else self._can_collapse(sessions, cap=cap)
            )
            summary = _session_rollup(sessions)
            rows.append(
                WorkspaceRows(
                    path=path,
                    entry=entry,
                    sessions=sessions,
                    visible=tuple(visible),
                    hidden=hidden,
                    can_collapse=can_collapse,
                    score=scores[path],
                    summary=summary,
                )
            )
            summaries[path] = summary
            counts[path] = len(sessions)
        bots = tuple(self.ordered_bots())
        bot_sessions = dict(self.bot_sessions())
        spinning = False
        if not self.workspaces_section_collapsed:
            for row in rows:
                if not row.entry.collapsed and any(session.is_working for session in row.visible):
                    spinning = True
                    break
        if not spinning and not self.bots_section_collapsed:
            for bot in bots:
                if self._bot_entry_live_flags(bot, bot_sessions.get(bot.bot_id))[1]:
                    spinning = True
                    break
        owned_bot_keys = {session.key for session in bot_sessions.values()}
        workspaces_summary = self._workspaces_rollup(owned_bot_keys)
        bots_summary = self._bots_summary(bot_sessions)
        global_summary = (
            workspaces_summary[0] + bots_summary[0],
            workspaces_summary[1] + bots_summary[1],
            workspaces_summary[2] + bots_summary[2],
        )
        # Keep the per-revision caches filled from the same pass so a rollup read from the header or a
        # status widget agrees with this model without recomputing it.
        self._workspaces_summary_cache = workspaces_summary
        self._bots_summary_cache = bots_summary
        self._global_summary_cache = global_summary
        self._workspace_summary_cache.update(summaries)
        return WorkbenchRows(
            revision=revision,
            computed_at=current,
            workspaces=tuple(rows),
            labels=self.workspace_labels(),
            scores=scores,
            summaries=summaries,
            counts=counts,
            bots=bots,
            bot_sessions=bot_sessions,
            bots_summary=bots_summary,
            workspaces_summary=workspaces_summary,
            global_summary=global_summary,
            spinning=spinning,
        )

    def next_attention_or_unread(self) -> TuiSessionState | None:
        """Return the highest-priority session waiting on user action (FIFO), or newest unread."""
        candidates = [
            s
            for s in self.sessions.values()
            if s.key not in self.hidden_keys and s.key != self.active_session_key and (s.is_attention or s.unread)
        ]
        if not candidates:
            return None

        def _order(s: TuiSessionState) -> tuple[int, float, str]:
            activity = s.last_activity_at if math.isfinite(s.last_activity_at) else 0.0
            if s.is_attention:
                since = (
                    s.attention_since
                    if s.attention_since is not None and math.isfinite(s.attention_since)
                    else activity
                )
                return (0, since, s.key)
            return (1, -activity, s.key)

        return min(candidates, key=_order)

    def workspace_labels(self) -> dict[Path, str]:
        """Compute disambiguated display labels when multiple workspaces share a basename."""
        paths = list(self.workspaces.keys())
        counts: dict[str, int] = {}
        for path in paths:
            base = path.name or str(path)
            counts[base] = counts.get(base, 0) + 1
        labels: dict[Path, str] = {}
        for path in paths:
            base = path.name or str(path)
            if counts[base] <= 1:
                labels[path] = base
            else:
                parent = path.parent.name
                labels[path] = f"{parent}/{base}" if parent else str(path)
        return labels


def load_right_panel_width(path: Path = DEFAULT_WORKSPACES_FILE) -> int | None:
    """Read only ``right_panel_width`` from ``workspaces.json`` when present and valid."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    right_width = raw.get("right_panel_width")
    if (
        isinstance(right_width, int)
        and not isinstance(right_width, bool)
        and MIN_RIGHT_PANEL_WIDTH <= right_width <= MAX_RIGHT_PANEL_WIDTH
    ):
        return right_width
    return None


def load_workbench_prefs(workbench: WorkbenchState, path: Path = DEFAULT_WORKSPACES_FILE) -> None:
    """Populate saved workspaces and sidebar width from ``workspaces.json`` if present."""
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return
    width = raw.get("sidebar_width")
    if isinstance(width, int) and not isinstance(width, bool) and MIN_SIDEBAR_WIDTH <= width <= MAX_SIDEBAR_WIDTH:
        workbench.sidebar_width = width
    right_width = raw.get("right_panel_width")
    if (
        isinstance(right_width, int)
        and not isinstance(right_width, bool)
        and MIN_RIGHT_PANEL_WIDTH <= right_width <= MAX_RIGHT_PANEL_WIDTH
    ):
        workbench.right_panel_width = right_width
    if isinstance(raw.get("bots_section_collapsed"), bool):
        workbench.bots_section_collapsed = raw["bots_section_collapsed"]
    if isinstance(raw.get("workspaces_section_collapsed"), bool):
        workbench.workspaces_section_collapsed = raw["workspaces_section_collapsed"]
    raw_split = raw.get("bots_section_ratio")
    if isinstance(raw_split, (int, float)) and not isinstance(raw_split, bool) and math.isfinite(raw_split):
        workbench.bots_section_ratio = float(raw_split)
    hidden = raw.get("hidden_keys")
    if isinstance(hidden, list):
        workbench.hidden_keys.update(item for item in hidden if isinstance(item, str))
    pinned_sessions = raw.get("pinned_sessions")
    if isinstance(pinned_sessions, list):
        for key in pinned_sessions:
            if isinstance(key, str):
                workbench.pinned_session_keys.add(key)
                if key in workbench.sessions:
                    workbench.sessions[key].pinned = True
    pinned_bots = raw.get("pinned_bots")
    if isinstance(pinned_bots, list):
        for bot_id in pinned_bots:
            if isinstance(bot_id, str):
                workbench.pinned_bot_ids.add(bot_id)
                if bot_id in workbench.bots:
                    workbench.bots[bot_id].pinned = True
    entries = raw.get("workspaces")
    if not isinstance(entries, list):
        return
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        ws_path = item["path"].strip()
        if not ws_path:
            continue
        try:
            norm = normalize_workspace(ws_path)
        except OSError:
            continue
        if norm not in workbench.workspaces and (not norm.is_dir() or _is_managed_bot_worktree(norm)):
            continue
        raw_added = item.get("added_at")
        saved_added = (
            float(raw_added) if isinstance(raw_added, (int, float)) and not isinstance(raw_added, bool) else None
        )
        entry = workbench.ensure_workspace(
            norm,
            pinned=bool(item.get("pinned", False)),
            collapsed=bool(item.get("collapsed", False)),
            added_at=saved_added if saved_added is not None else 0.0,
            default_harness=item.get("default_harness") if isinstance(item.get("default_harness"), str) else None,
            default_model=item.get("default_model") if isinstance(item.get("default_model"), str) else None,
            show_all_history=bool(item.get("show_all_history", False)),
        )
        if saved_added is not None:
            entry.added_at = saved_added
        entry.collapsed = bool(item.get("collapsed", False))
        entry.pinned = bool(item.get("pinned", False))


def save_workbench_prefs(workbench: WorkbenchState, path: Path = DEFAULT_WORKSPACES_FILE) -> None:
    """Atomically write workspace preferences to ``path``."""
    pinned = (workbench.pinned_session_keys | {k for k, item in workbench.sessions.items() if item.pinned}) - {
        k for k, item in workbench.sessions.items() if not item.pinned
    }
    pinned_bots = (workbench.pinned_bot_ids | {bid for bid, item in workbench.bots.items() if item.pinned}) - {
        bid for bid, item in workbench.bots.items() if not item.pinned
    }
    payload: dict[str, Any] = {
        "version": 1,
        "sidebar_width": workbench.sidebar_width,
        "right_panel_width": workbench.right_panel_width,
        "bots_section_collapsed": workbench.bots_section_collapsed,
        "workspaces_section_collapsed": workbench.workspaces_section_collapsed,
        "bots_section_ratio": workbench.bots_section_ratio,
        "hidden_keys": sorted(workbench.hidden_keys)[-500:],
        "pinned_sessions": sorted(pinned)[-200:],
        "pinned_bots": sorted(pinned_bots)[-200:],
        "workspaces": [
            {
                "path": str(entry.path),
                "pinned": entry.pinned,
                "collapsed": entry.collapsed,
                "added_at": entry.added_at,
                "default_harness": entry.default_harness,
                "default_model": entry.default_model,
                "show_all_history": entry.show_all_history,
            }
            for entry in sorted(workbench.workspaces.values(), key=lambda item: str(item.path))
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".workspaces-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


@dataclass(frozen=True, slots=True)
class DiscoveredSession:
    """Lightweight disk summary of a historical native or external session."""

    key: str
    session_id: str
    workspace: Path
    runtime_kind: RuntimeKind
    title: str
    harness_id: str | None
    model: str | None
    effort: str | None
    updated_at: float
    #: Whether the saved history holds a conversation record; an opened-but-untouched draft does not.
    has_messages: bool = True
    has_more_on_disk: bool = False
    #: Size in bytes of the saved conversation file, or ``None`` when the best-effort stat failed.
    conversation_bytes: int | None = None
    mode: str = MODE_GENERAL
    bot_id: str | None = None


MAX_DISCOVERED_WORKSPACES = 25
MAX_DISCOVERED_SESSIONS_PER_WORKSPACE = 12


def _folder_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _file_size(path: Path) -> int | None:
    """Return a file's size in bytes, or None when a best-effort stat cannot read it."""
    try:
        return path.stat().st_size
    except OSError:
        return None


def _inspect_native_session_file(data_path: Path) -> tuple[bool, bool, bool, bool]:
    """Return ``(is_subagent, has_parent, is_fork, has_messages)`` from one native ``data.jsonl`` in a single pass.

    Subagent sessions (e.g. ``explore``, ``coding``, ``reasoning`` spawned by the ``task`` tool) carry a non-null
    ``agent_name`` on their header line; explicit user forks carry ``is_fork: true``; older subagent files written
    before ``agent_name`` was stamped carry a non-null ``parent_session_id`` with bare metadata.
    """
    has_parent = False
    is_fork = False
    try:
        with data_path.open("rb") as handle:
            first_line = handle.readline(65_536)
            if not first_line:
                return False, False, False, False
            if first_line.endswith(b"\n"):
                with contextlib.suppress(ValueError, UnicodeDecodeError):
                    header = json.loads(first_line)
                    if isinstance(header, dict):
                        if header.get("agent_name") is not None:
                            return True, True, False, False
                        parent_val = header.get("parent_session_id")
                        has_parent = isinstance(parent_val, str) and bool(parent_val.strip())
                        is_fork = header.get("is_fork") is True
            else:
                while chunk := handle.read(8192):
                    newline = chunk.find(b"\n")
                    if newline >= 0:
                        if chunk[newline + 1 :].strip():
                            return False, False, False, True
                        break
                else:
                    return False, False, False, False
            while chunk := handle.read(8192):
                if chunk.strip():
                    return False, has_parent, is_fork, True
            return False, has_parent, is_fork, False
    except OSError:
        return False, False, False, False


def _is_legacy_subagent_metadata(metadata: Any) -> bool:
    """Return whether a parent-linked session's metadata matches a legacy subagent (no interactive fields).

    Explicit user forks (``is_fork=True``) and sessions without a metadata file are never hidden by this
    heuristic; only persisted metadata written by pre-``agent_name`` subagents (which always wrote a
    bare metadata file carrying ``parent_session_id`` and no interactive fields) match.
    """
    if metadata is None or getattr(metadata, "is_fork", False):
        return False
    return (
        metadata.title is None
        and metadata.model is None
        and metadata.effort is None
        and metadata.permission is None
        and metadata.self_compact is None
        and metadata.mode == MODE_GENERAL
        and metadata.bot_id is None
    )


def _session_has_messages(data_path: Path) -> bool:
    """Return whether a session's conversation file holds a record beyond its header line.

    A session folder is created with the header line alone and only gets a second line once a message is
    appended, so a file that ends after the header is a draft nobody ever sent. The file is streamed in chunks:
    the first newline ends the header line (however long it is) and the bytes after it are scanned for a
    non-whitespace record, so neither a long header nor a missing newline allocates the whole file.
    """
    try:
        with data_path.open("rb") as handle:
            header_done = False
            while chunk := handle.read(8192):
                if not header_done:
                    newline = chunk.find(b"\n")
                    if newline < 0:
                        continue
                    header_done = True
                    chunk = chunk[newline + 1 :]
                if chunk.strip():
                    return True
    except OSError:
        return False
    return False


def native_session_has_messages(workspace: Path | str, session_id: str, *, store: Path = DEFAULT_STORE) -> bool:
    """Return whether one stored native session holds a message beyond its header line.

    Uses the layout's read-only lookup, so listing a session never creates or renames a workspace folder.
    """
    from zettcode.engine.storage.layout import find_workspace
    from zettcode.engine.storage.records import SAFE_SESSION_ID, STORE_FILE

    if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
        return False
    try:
        folder = find_workspace(store, workspace)
    except OSError:
        return False
    return _session_has_messages(folder / session_id / STORE_FILE)


def native_session_bytes(workspace: Path | str, session_id: str, *, store: Path = DEFAULT_STORE) -> int | None:
    """Return the stored native conversation file's size in bytes, or None when it cannot be read.

    Uses the same read-only layout lookup and session-id validation as :func:`native_session_has_messages`,
    so a size probe cannot create or migrate a workspace folder.
    """
    from zettcode.engine.storage.layout import find_workspace
    from zettcode.engine.storage.records import SAFE_SESSION_ID, STORE_FILE

    if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
        return None
    try:
        folder = find_workspace(store, workspace)
    except OSError:
        return None
    return _file_size(folder / session_id / STORE_FILE)


def native_session_disk_state(
    workspace: Path | str,
    session_id: str,
    *,
    store: Path = DEFAULT_STORE,
) -> tuple[int, float] | None:
    """Return best-effort ``(conversation_bytes, updated_at)`` for a native session, or None when unreadable.

    One stat reads both size and file mtime, metadata comes from the bounded indexed reader, and a
    missing, oversized or unusable saved timestamp falls back to the file mtime rather than failing
    the caller.
    """
    from zettcode.engine.storage.layout import find_workspace
    from zettcode.engine.storage.metadata import read_indexed_metadata
    from zettcode.engine.storage.records import SAFE_SESSION_ID, STORE_FILE

    if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
        return None
    try:
        folder = find_workspace(store, workspace)
        data_stat = (folder / session_id / STORE_FILE).stat()
    except OSError:
        return None
    if not stat.S_ISREG(data_stat.st_mode):
        return None
    updated_at = data_stat.st_mtime
    indexed = read_indexed_metadata(folder / session_id, session_id)
    if indexed is not None:
        saved = indexed[0].updated_at
        try:
            usable = saved.utcoffset() is not None
            if usable:
                updated_at = max(saved.timestamp(), data_stat.st_mtime)
        except (TypeError, ValueError, OSError, OverflowError):
            updated_at = data_stat.st_mtime
    return data_stat.st_size, updated_at


def external_session_has_messages(workspace: Path | str, session_id: str, *, registry_root: Path | None = None) -> bool:
    """Return whether one interactive external journal holds a turn beyond its opening record."""
    from zettcode.engine.storage.layout import find_workspace
    from zettcode.engine.storage.records import SAFE_SESSION_ID
    from zettcode.sdk.external_history import ExternalHistory

    if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
        return False
    try:
        if registry_root is None:
            from zettcode.daemon.state import Registry

            registry_root = Registry().root
        folder = find_workspace(registry_root / "external-history", workspace)
    except OSError:
        return False
    events_path = folder / session_id / "events.jsonl"
    if not events_path.is_file():
        return False
    try:
        return ExternalHistory(events_path).has_turns()
    except (OSError, ValueError, TypeError, RecursionError):
        # The journal exists but could not be read; only an affirmatively empty journal is an untouched draft,
        # so a damaged one keeps counting as conversation history.
        return True


def external_session_bytes(
    workspace: Path | str,
    session_id: str,
    *,
    registry_root: Path | None = None,
) -> int | None:
    """Return an interactive external session's journal size in bytes, or None when it cannot be read."""
    from zettcode.engine.storage.layout import find_workspace
    from zettcode.engine.storage.records import SAFE_SESSION_ID

    if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
        return None
    try:
        if registry_root is None:
            from zettcode.daemon.state import Registry

            registry_root = Registry().root
        folder = find_workspace(registry_root / "external-history", workspace)
    except OSError:
        return None
    return _file_size(folder / session_id / "events.jsonl")


def external_session_disk_state(
    workspace: Path | str,
    session_id: str,
    *,
    registry_root: Path | None = None,
) -> tuple[int, float] | None:
    """Return ``(journal_bytes, updated_at)`` for an interactive external session, or None when unreadable."""
    from zettcode.engine.storage.layout import find_workspace
    from zettcode.engine.storage.records import SAFE_SESSION_ID

    if not SAFE_SESSION_ID.match(session_id) or ".." in session_id:
        return None
    try:
        if registry_root is None:
            from zettcode.daemon.state import Registry

            registry_root = Registry().root
        folder = find_workspace(registry_root / "external-history", workspace)
        events_stat = (folder / session_id / "events.jsonl").stat()
    except OSError:
        return None
    if not stat.S_ISREG(events_stat.st_mode):
        return None
    return events_stat.st_size, events_stat.st_mtime


def _is_managed_bot_worktree(ws_path: Path, *, worktrees_root: Path | None = None) -> bool:
    """Return whether ``ws_path`` sits inside a managed Bot worktrees root (never an interactive workspace)."""
    roots = [DEFAULT_BOT_WORKTREES_DIR]
    if worktrees_root is not None and worktrees_root not in roots:
        roots.append(worktrees_root)
    try:
        resolved = ws_path.expanduser().resolve()
    except OSError:
        return False
    for root in roots:
        try:
            root_resolved = root.expanduser().resolve()
            if resolved != root_resolved and resolved.is_relative_to(root_resolved):
                return True
        except OSError:
            continue
    return False


def _bot_task_daemon_ids(tasks_dir: Path) -> set[str]:
    """Collect persisted Bot worker ``daemon_session_id`` values from task ledgers (best-effort read-only)."""
    ids: set[str] = set()
    if not tasks_dir.is_dir():
        return ids
    with contextlib.suppress(OSError):
        for ledger in tasks_dir.glob("*.json"):
            if not ledger.is_file():
                continue
            with contextlib.suppress(OSError, ValueError):
                raw = json.loads(ledger.read_text(encoding="utf-8"))
                tasks = raw.get("tasks") if isinstance(raw, dict) else None
                items = tasks.values() if isinstance(tasks, dict) else tasks if isinstance(tasks, list) else ()
                for item in items:
                    if isinstance(item, dict):
                        sid = item.get("daemon_session_id")
                        if isinstance(sid, str) and sid.strip():
                            ids.add(sid.strip())
    return ids


def _daemon_session_ids(registry_root: Path | None, bot_tasks_dir: Path | None) -> tuple[Any, set[str]]:
    from zettcode.daemon.state import Registry

    registry = Registry() if registry_root is None else Registry(registry_root)
    daemon_ids: set[str] = set()
    for record in registry.all():
        daemon_ids.add(record.session_id)
        daemon_ids.add(record.folder.name)
        if record.state is not None:
            daemon_ids.add(record.state.session_id)
    daemon_ids.update(_bot_task_daemon_ids(bot_tasks_dir if bot_tasks_dir is not None else DEFAULT_BOT_TASKS_DIR))
    return registry, daemon_ids


def _scan_session_entries(folder: Path, data_name: str) -> list[tuple[float, float, int | None, Path]]:
    """Collect ``(sort_mtime, file_mtime, data_size, session_dir)`` for each non-hidden child directory in one pass."""
    entries: list[tuple[float, float, int | None, Path]] = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                    dir_mtime = entry.stat().st_mtime
                except OSError:
                    continue
                s_dir = Path(entry.path)
                data_path = s_dir / data_name
                try:
                    d_stat = data_path.stat()
                    if stat.S_ISREG(d_stat.st_mode):
                        sort_mtime = max(dir_mtime, d_stat.st_mtime)
                        entries.append((sort_mtime, d_stat.st_mtime, d_stat.st_size, s_dir))
                    else:
                        entries.append((dir_mtime, dir_mtime, None, s_dir))
                except OSError:
                    entries.append((dir_mtime, dir_mtime, None, s_dir))
    except OSError:
        return []
    # Match the prior stable sort over alphabetically ordered workspace_folders().
    entries.sort(key=lambda item: (-item[0], item[3].name))
    return entries


def _scan_native_folder(
    folder: Path,
    ws_path: Path,
    daemon_ids: set[str],
    *,
    limit: int | None,
    prescanned: list[tuple[float, float, int | None, Path]] | None = None,
) -> tuple[list[DiscoveredSession], bool]:
    from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, effective_updated_at, read_session_metadata
    from zettcode.engine.storage.records import STORE_FILE

    items: list[DiscoveredSession] = []
    more = False
    scanned = prescanned if prescanned is not None else _scan_session_entries(folder, STORE_FILE)
    for idx, (_sort_mtime, file_mtime, data_size, s_dir) in enumerate(scanned):
        sid = s_dir.name
        if sid in daemon_ids or data_size is None:
            continue
        data_path = s_dir / STORE_FILE
        meta_path = s_dir / SESSION_METADATA_FILE
        metadata = read_session_metadata(meta_path, sid) if meta_path.is_file() else None
        if metadata is not None and (metadata.is_daemon or metadata.daemon_parent_session_id is not None):
            continue
        is_subagent, has_parent, header_is_fork, has_messages = _inspect_native_session_file(data_path)
        if is_subagent:
            continue
        has_parent_link = has_parent or (metadata is not None and metadata.parent_session_id is not None)
        if has_parent_link and not header_is_fork and _is_legacy_subagent_metadata(metadata):
            continue
        if limit is not None and len(items) >= limit:
            more = idx < len(scanned)
            break
        updated_at = effective_updated_at(metadata, data_path).timestamp() if metadata is not None else file_mtime
        items.append(
            DiscoveredSession(
                key=native_session_key(sid),
                session_id=sid,
                workspace=ws_path,
                runtime_kind="native",
                title=(metadata.title if metadata is not None else None) or UNTITLED_SESSION,
                harness_id=None,
                model=metadata.model if metadata is not None else None,
                effort=metadata.effort if metadata is not None else None,
                updated_at=updated_at,
                has_messages=has_messages,
                conversation_bytes=data_size,
                mode=metadata.mode if metadata is not None else MODE_GENERAL,
                bot_id=metadata.bot_id if metadata is not None else None,
            )
        )
    return items, more


def _scan_external_folder(
    folder: Path,
    ws_path: Path,
    daemon_ids: set[str],
    *,
    limit: int | None,
    prescanned: list[tuple[float, float, int | None, Path]] | None = None,
) -> tuple[list[DiscoveredSession], bool]:
    from zettcode.sdk.external_history import ExternalHistory

    items: list[DiscoveredSession] = []
    more = False
    scanned = prescanned if prescanned is not None else _scan_session_entries(folder, "events.jsonl")
    for _sort_mtime, file_mtime, data_size, directory in scanned:
        sid = directory.name
        if sid in daemon_ids or data_size is None:
            continue
        events_path = directory / "events.jsonl"
        history = ExternalHistory(events_path)
        summary = history.summary(sid)
        if summary is None or not summary.foreground:
            continue
        if limit is not None and len(items) >= limit:
            more = True
            break
        try:
            has_messages = history.has_turns()
        except (OSError, ValueError, TypeError, RecursionError):
            # The journal's metadata was valid, so only an affirmatively turn-less journal is an untouched
            # draft; a damaged or unreadable one keeps counting as conversation history.
            has_messages = True
        from zettcode.sdk.external_effort import canonical_effort_name

        items.append(
            DiscoveredSession(
                key=external_session_key(summary.harness, sid),
                session_id=sid,
                workspace=ws_path,
                runtime_kind="external",
                title=summary.title or f"{summary.harness} {sid[:8]}",
                harness_id=summary.harness,
                model=summary.model if isinstance(summary.model, str) else None,
                effort=canonical_effort_name(summary.effort)
                if isinstance(summary.effort, str) and summary.effort
                else None,
                updated_at=file_mtime,
                has_messages=has_messages,
                conversation_bytes=data_size,
            )
        )
    return items, more


def discover_disk_sessions(
    *,
    store: Path = DEFAULT_STORE,
    registry_root: Path | None = None,
    bot_tasks_dir: Path | None = None,
    worktrees_root: Path | None = None,
    max_workspaces: int = MAX_DISCOVERED_WORKSPACES,
    max_per_workspace: int = MAX_DISCOVERED_SESSIONS_PER_WORKSPACE,
) -> list[DiscoveredSession]:
    """Scan interactive native and external sessions. The daemon and Bot data roots are independent."""
    from dataclasses import replace

    from zettcode.engine.storage.layout import read_workspace_owner, workspace_folders
    from zettcode.engine.storage.records import STORE_FILE

    registry, daemon_ids = _daemon_session_ids(registry_root, bot_tasks_dir)
    seen_workspaces: dict[Path, list[DiscoveredSession]] = {}
    has_more_map: dict[Path, bool] = {}

    if store.is_dir():
        native_candidates: list[tuple[float, Path, Path, list[tuple[float, float, int | None, Path]]]] = []
        for folder in workspace_folders(store):
            raw_ws = read_workspace_owner(folder)
            if not raw_ws:
                continue
            try:
                ws_path = normalize_workspace(raw_ws)
            except OSError:
                continue
            if not ws_path.is_dir() or _is_managed_bot_worktree(ws_path, worktrees_root=worktrees_root):
                continue
            scanned = _scan_session_entries(folder, STORE_FILE)
            latest = scanned[0][0] if scanned else _folder_mtime(folder)
            native_candidates.append((latest, folder, ws_path, scanned))

        native_candidates.sort(key=lambda item: item[0], reverse=True)
        for _latest, folder, ws_path, scanned in native_candidates[:max_workspaces]:
            items, more = _scan_native_folder(folder, ws_path, daemon_ids, limit=max_per_workspace, prescanned=scanned)
            seen_workspaces.setdefault(ws_path, []).extend(items)
            if more:
                has_more_map[ws_path] = True

    ext_root = registry.root / "external-history"
    if ext_root.is_dir():
        ext_candidates: list[tuple[float, Path, Path, list[tuple[float, float, int | None, Path]]]] = []
        for folder in workspace_folders(ext_root):
            raw_ws = read_workspace_owner(folder)
            if not raw_ws:
                continue
            try:
                ws_path = normalize_workspace(raw_ws)
            except OSError:
                continue
            if not ws_path.is_dir() or _is_managed_bot_worktree(ws_path, worktrees_root=worktrees_root):
                continue
            scanned = _scan_session_entries(folder, "events.jsonl")
            latest = scanned[0][0] if scanned else _folder_mtime(folder)
            ext_candidates.append((latest, folder, ws_path, scanned))

        ext_candidates.sort(key=lambda item: item[0], reverse=True)
        for _latest, folder, ws_path, scanned in ext_candidates:
            if ws_path not in seen_workspaces and len(seen_workspaces) >= max_workspaces:
                continue
            items, more = _scan_external_folder(
                folder, ws_path, daemon_ids, limit=max_per_workspace, prescanned=scanned
            )
            seen_workspaces.setdefault(ws_path, []).extend(items)
            if more:
                has_more_map[ws_path] = True

    found: list[DiscoveredSession] = []
    for ws_path, items in seen_workspaces.items():
        if has_more_map.get(ws_path) and items:
            items[-1] = replace(items[-1], has_more_on_disk=True)
        found.extend(items)
    return found


def _matching_workspace_folders(root: Path, norm_ws: Path) -> list[Path]:
    """Locate workspace storage folder(s) for ``norm_ws``, preferring O(1) key lookup before scanning."""
    from zettcode.engine.storage.layout import (
        legacy_workspace_key,
        read_workspace_owner,
        workspace_folders,
        workspace_key,
    )

    if not root.is_dir():
        return []
    direct: list[Path] = []
    for key in dict.fromkeys((workspace_key(norm_ws), legacy_workspace_key(norm_ws))):
        candidate = root / key
        if not candidate.is_dir():
            continue
        raw_ws = read_workspace_owner(candidate)
        if not raw_ws:
            continue
        try:
            if normalize_workspace(raw_ws) == norm_ws:
                direct.append(candidate)
        except OSError:
            continue
    if direct:
        return direct
    matched: list[Path] = []
    for folder in workspace_folders(root):
        raw_ws = read_workspace_owner(folder)
        if not raw_ws:
            continue
        try:
            if normalize_workspace(raw_ws) == norm_ws:
                matched.append(folder)
        except OSError:
            continue
    return matched


def discover_workspace_sessions(
    workspace: Path,
    *,
    limit: int | None = None,
    store: Path = DEFAULT_STORE,
    registry_root: Path | None = None,
    bot_tasks_dir: Path | None = None,
    worktrees_root: Path | None = None,
) -> tuple[list[DiscoveredSession], bool]:
    """Load additional native + external interactive sessions for one workspace."""
    norm_ws = normalize_workspace(workspace)
    if not norm_ws.is_dir() or _is_managed_bot_worktree(norm_ws, worktrees_root=worktrees_root):
        return [], False
    registry, daemon_ids = _daemon_session_ids(registry_root, bot_tasks_dir)
    collected: list[DiscoveredSession] = []
    more = False

    for folder in _matching_workspace_folders(store, norm_ws):
        items, native_more = _scan_native_folder(folder, norm_ws, daemon_ids, limit=limit)
        collected.extend(items)
        more = more or native_more

    ext_root = registry.root / "external-history"
    for folder in _matching_workspace_folders(ext_root, norm_ws):
        items, ext_more = _scan_external_folder(folder, norm_ws, daemon_ids, limit=limit)
        collected.extend(items)
        more = more or ext_more

    collected.sort(key=lambda item: (-item.updated_at, item.key))
    if limit is not None and len(collected) > limit:
        return collected[:limit], True
    return collected, more


def is_native_session_locked(workspace: Path, session_id: str, *, store: Path = DEFAULT_STORE) -> bool:
    """Return whether another ZettCode process holds the OS session lock for ``session_id``.

    An id the store refuses names no session that could hold a lock, and a session with no folder has no lock file
    yet; either answer is ``False`` without creating anything in the store.
    """
    from zettcode.engine.storage import LOCK_FILE, SessionStore
    from zettcode.filelock import is_held

    try:
        session_dir = SessionStore(store, normalize_workspace(workspace)).session_dir(session_id)
    except (OSError, ValueError):
        return False
    lock_path = session_dir / LOCK_FILE
    return lock_path.exists() and is_held(lock_path)


@dataclass(frozen=True, slots=True)
class NativeSessionSnapshot:
    """Replayed transcript, branch usage (including cache hit counters), and saved metadata."""

    transcript: Transcript
    usage: Usage
    title: str | None = None
    model: str | None = None
    effort: str | None = None
    updated_at: float = 0.0
    #: Size in bytes of the saved conversation file, or None when the best-effort stat failed.
    conversation_bytes: int | None = None
    mode: str = MODE_GENERAL
    bot_id: str | None = None


#: The integer counters the native window's usage dictionary carries, all non-negative.
_NATIVE_USAGE_COUNTS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "requests",
    "context_tokens",
)


def _native_usage(raw: object) -> UsageSnapshot | None:
    """Return the native window's nine usage fields as an engine ``UsageSnapshot``, or None when malformed.

    The extension wrapper already validates that shape; checking it again here keeps the snapshot's
    contract honest even if a caller replaces the fast path, so a half-shaped answer falls back to
    the Python reader instead of becoming a snapshot with missing or mistyped counters.
    """
    from zettcode.engine.extensions.usage import UsageSnapshot

    if not isinstance(raw, Mapping):
        return None
    values: dict[str, int] = {}
    for name in _NATIVE_USAGE_COUNTS:
        value = raw.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        values[name] = value
    cache_reported = raw.get("cache_reported")
    seconds = raw.get("seconds")
    if not isinstance(cache_reported, bool) or isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    if seconds < 0:
        return None
    return UsageSnapshot(
        input_tokens=values["input_tokens"],
        output_tokens=values["output_tokens"],
        cache_read_tokens=values["cache_read_tokens"],
        cache_write_tokens=values["cache_write_tokens"],
        cache_reported=cache_reported,
        reasoning_tokens=values["reasoning_tokens"],
        seconds=float(seconds),
        requests=values["requests"],
        context_tokens=values["context_tokens"],
    )


def _native_window_lines(window: bytes) -> list[MessageLine] | None:
    """Validate the raw lines a native window carries as stored messages, or None when any is not one.

    The lines are the active branch's window, oldest first, so each one continues the one before it.
    A line that does not validate, a record that is not a message, or a broken chain means the native
    view is not one the Python reader would have produced, and the whole read falls back to Python.
    """
    from pydantic import ValidationError

    from zettcode.engine.storage.records import LINES, MessageLine

    lines: list[MessageLine] = []
    for raw in window.split(b"\n"):
        if not raw.strip():
            continue
        try:
            record = LINES.validate_json(raw)
        except ValidationError:
            return None
        if not isinstance(record, MessageLine):
            return None
        if lines and record.parent != lines[-1].id:
            return None
        lines.append(record)
    return lines


def _file_has_compaction(data_path: Path) -> bool:
    """Return whether a native JSONL conversation file contains any compaction checkpoint line."""
    try:
        with data_path.open("rb") as handle:
            overlap = b""
            while chunk := handle.read(65536):
                buf = overlap + chunk
                if b'"kind":"compaction"' in buf or b'"kind": "compaction"' in buf:
                    return True
                overlap = buf[-32:]
    except OSError:
        return True
    return False


def _fast_native_session_snapshot(
    session_core: Any,
    data_path: Path,
    meta_path: Path,
    session_id: str,
    max_entries: int,
    presenters: Any,
    workspace: Path | None = None,
) -> NativeSessionSnapshot | None:
    """Build one native session snapshot from the Rust window, or return None for the Python reader.

    The extension returns only the active branch's window lines and the usage of the whole branch;
    Python validates those lines, replays them through the same :func:`replay_window` the full path
    uses, and reads the same metadata. Every failure — the extension absent, the file below the size
    threshold or changing while read, a compaction checkpoint that needs full Python replay, a window
    line or usage block with an unexpected shape, or anything raised while building the rows — returns
    None, so :func:`load_native_session_snapshot` runs its Python path and keeps its exact behavior
    and errors.
    """
    from zettcode.engine.storage.metadata import effective_updated_at, read_session_metadata
    from zettcode.sdk.translation import usage_from

    from .conversation.replay import WINDOW_SLACK, replay_window

    try:
        if _file_has_compaction(data_path):
            return None
        found = session_core.load_session_window(data_path, max_entries=max_entries, window_slack=WINDOW_SLACK)
        if not isinstance(found, tuple) or len(found) != 2:
            return None
        raw_window, raw_usage = found
        if not isinstance(raw_window, (bytes, bytearray)):
            return None
        window = _native_window_lines(bytes(raw_window))
        usage = _native_usage(raw_usage)
        if window is None or usage is None:
            return None
        kwargs: dict[str, Any] = {"workspace": workspace}
        if presenters is not None:
            kwargs["presenters"] = presenters
        transcript = replay_window(window, max_entries=max_entries, **kwargs)
        metadata = read_session_metadata(meta_path, session_id) if meta_path.is_file() else None
        updated_at = effective_updated_at(metadata, data_path).timestamp() if metadata else _folder_mtime(data_path)
        return NativeSessionSnapshot(
            transcript=transcript,
            usage=usage_from(usage),
            title=metadata.title if metadata is not None else None,
            model=metadata.model if metadata is not None else None,
            effort=metadata.effort if metadata is not None else None,
            updated_at=updated_at,
            conversation_bytes=_file_size(data_path),
            mode=metadata.mode if metadata is not None else MODE_GENERAL,
            bot_id=metadata.bot_id if metadata is not None else None,
        )
    except Exception:
        return None


def load_native_session_snapshot(
    workspace: Path,
    session_id: str,
    *,
    store: Path = DEFAULT_STORE,
    presenters: Any = None,
    max_entries: int | None = None,
) -> NativeSessionSnapshot:
    """Read and replay one persisted native session together with its branch usage and metadata."""
    from zettcode.config import DEFAULT_TRANSCRIPT_MAX_ENTRIES
    from zettcode.engine.storage.metadata import SESSION_METADATA_FILE, effective_updated_at, read_session_metadata
    from zettcode.engine.storage.store import SessionStore
    from zettcode.sdk.translation import usage_from

    from .conversation.replay import replay

    norm_ws = normalize_workspace(workspace)
    session_store = SessionStore(store, norm_ws)
    data_path = session_store.session_path(session_id)
    meta_path = session_store.session_dir(session_id) / SESSION_METADATA_FILE
    effective_entries = DEFAULT_TRANSCRIPT_MAX_ENTRIES if max_entries is None else max_entries
    if type(effective_entries) is int and effective_entries >= 1:
        from zettcode.engine.storage import session_core

        fast = _fast_native_session_snapshot(
            session_core, data_path, meta_path, session_id, effective_entries, presenters, workspace=norm_ws
        )
        if fast is not None:
            return fast
    stored = session_store.read(session_id)
    kwargs: dict[str, Any] = {"workspace": norm_ws}
    if presenters is not None:
        kwargs["presenters"] = presenters
    if max_entries is not None:
        kwargs["max_entries"] = max_entries
    replayed = replay(stored, **kwargs)
    metadata = read_session_metadata(meta_path, session_id) if meta_path.is_file() else None
    updated_at = effective_updated_at(metadata, data_path).timestamp() if metadata else _folder_mtime(data_path)
    return NativeSessionSnapshot(
        transcript=replayed.transcript,
        usage=usage_from(replayed.usage),
        title=metadata.title if metadata is not None else None,
        model=metadata.model if metadata is not None else None,
        effort=metadata.effort if metadata is not None else None,
        updated_at=updated_at,
        conversation_bytes=_file_size(data_path),
        mode=metadata.mode if metadata is not None else MODE_GENERAL,
        bot_id=metadata.bot_id if metadata is not None else None,
    )


def load_native_session_transcript(
    workspace: Path,
    session_id: str,
    *,
    store: Path = DEFAULT_STORE,
    presenters: Any = None,
    max_entries: int | None = None,
) -> Transcript:
    """Read and replay one persisted native session into a fresh ``Transcript``."""
    return load_native_session_snapshot(
        workspace,
        session_id,
        store=store,
        presenters=presenters,
        max_entries=max_entries,
    ).transcript


def native_session_path(store: Path, workspace: Path, session_id: str) -> Path:
    """Return the persisted JSONL conversation path for one native session."""
    from zettcode.engine.storage.store import SessionStore

    return SessionStore(store, normalize_workspace(workspace)).session_dir(session_id) / "data.jsonl"
