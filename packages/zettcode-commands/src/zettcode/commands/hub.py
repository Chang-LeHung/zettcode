"""``/hub``: who is here, what the daemons are doing, and who talked to whom, on one full-screen page with five tabs.

The gateway's page shows who is here and which messages passed in a browser, and draws its own traffic picture; this
is the terminal's, and the one page that draws the recent past as boxes. What it reads is the broker's roster and
message graph through the SDK, the sessions stored for this workspace, and the daemons' records through
:mod:`zettcode.sdk.daemons`, so nothing new is listened to and nothing is stored here.

* **Graph**: the sessions of the recent past as boxes, coloured by state, and a line between two that exchanged
  messages, with the messages of that stretch beside the end it is drawn from and the whole history after them
  (:mod:`~zettcode.commands.hub_graph` says how). The stretch is the newest 64 one-to-one messages, widened by 64 at a
  time while it would name fewer sessions than the picture holds — and no further than 1024, because a hub whose
  newest thousand messages name two sessions must not be read to the start of its file on every refresh. So the
  busiest of *now* are what is drawn: a session nobody has written to for a week is not, though one working now takes a
  box ahead of the talkers, up to :data:`~zettcode.commands.hub_graph.WORKING_SEATS` of them, and the summary says how
  many of all the sessions this broker has recorded are shown. Every box has a place, so an arrow key selects the
  nearest box that way, which keeps its lines and dims the rest; ``Esc`` deselects.
* **Sessions**: the sessions that are running, as the broker's roster has them, and nothing else. Only looked at here:
  it is a daemon that can be started.
* **Daemons**: every daemon recorded on this machine, running or not, and nothing else, so the count is the
  gateway's. A daemon that was stopped, or whose machine was restarted, keeps its record and stays listed (offline)
  until it is deleted. ``s`` stops the one under the mark and keeps its record; ``Enter`` starts an offline one,
  resuming its session; ``t`` restarts it (a running one is stopped first); ``d`` deletes it with its conversation,
  after a second ``d`` on the same row, and refuses a running one. Where a record reports no CTX, the session's own
  saved metadata fills that one value in, marked ``*``: a request that is exact down to the workspace and the full
  session id, reads one small index file, and never repairs it, opens a transcript, or writes. It only fills a value
  the daemon did not report, and takes CTX as the count and window of one known model — a saved snapshot, not what
  the process is working with now. CACHE uses the separate selected-branch report or bounded transcript recovery.
* **Subdaemons**: the Daemons table and keys, limited to records whose explicit parent is the reader's session.
  Stopped subdaemons stay listed; sharing a workspace or exchanging messages does not make a daemon a subdaemon.
* **History**: the sessions of this workspace that are only stored, with no process and no daemon record. ``Enter``
  starts a daemon on one, resuming its session.

The lists are ordered by their ``LAST`` column, newest first, and the column says how long ago that was. What it
counts differs by what the row is, because that is what there is to know: a running session's newest message through
the broker, or — for a session of this workspace — its conversation changing; a daemon's own record, written when its
status changes and while it works; and a stored session's conversation. A row nothing says anything about shows a
dash and goes last, which is what a session that has only just connected is.

``/`` searches the table in front (Sessions or Daemons): what is typed after it keeps the rows whose name, title or id
contain every word of it, ignoring case. ``Enter`` stops typing and keeps the filter (``s`` and ``r`` act again),
``Esc`` clears it and only then closes the page. Each tab has its own search.

``Tab``/``Shift-Tab`` and ``Right``/``Left`` change tabs; with a Graph node selected, arrows navigate the graph.
On tables, ``Alt+Left``/``Alt+Right`` or Shift+wheel reveal more columns while keeping the name in place.
``i`` opens the marked row's full details. ``r`` reads everything again, and the top right of the
page says when the last reading was and how long it took. While open it reads live state every five seconds;
current-turn clocks advance once a second. A working row without a known start shows no invented duration.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import os
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from zettcode.commands import hub_graph
from zettcode.commands.hub_graph import Link, Node, Picture
from zettcode.daemon import HARNESS_AGY
from zettcode.plugin_api.commands import (
    PAGE_SCREEN,
    CommandContext,
    CommandHost,
    CommandResult,
    HistoryViewer,
    HistoryViewerFactory,
)
from zettcode.plugin_api.plugin import TuiPlugin
from zettcode.presenters.statusline import context_size
from zettcode.presenters.text import compact_tokens
from zettcode.sdk.harnesses import external_harness_title
from zettcode.sdk.history import HistorySource
from zettcode.sdk.saved_usage import full_session_id
from zettcode.tui import (
    SEPARATOR,
    Canvas,
    ListItem,
    ListPage,
    MouseAction,
    MouseEvent,
    PasteEvent,
    Rect,
    Screen,
    TextEvent,
    Theme,
    Widget,
    event_key,
)
from zettcode.tui.render import Span, Style, display_width, truncate, wrap_words
from zettcode.tui.widgets.chrome import (
    DetailPage,
    KeyHint,
    TabItem,
    cache_colour,
    context_colour,
    draw_key_footer,
    draw_rule,
    draw_tab_bar,
)
from zettcode.wire import HARNESS_CLAUDE_CODE, HARNESS_ZETTCODE, BranchCache, SessionCache

if TYPE_CHECKING:  # pragma: no cover - annotations only
    from zettcode.plugin_api import PluginContext
    from zettcode.sdk.history import HistoryRead
    from zettcode.sdk.types import SavedSessionUsage

    HistoryReader = Callable[[HistorySource, int | None], Awaitable[HistoryRead]]

__all__ = ["ExternalLink", "HubCommand", "HubData", "HubPage"]

#: The tabs, in navigation order, and the tabs where a row is a daemon record.
TABS = ("Graph", "Sessions", "Daemons", "Subdaemons", "History")
GRAPH, SESSIONS, DAEMONS, SUBDAEMONS, HISTORY = range(len(TABS))
CHILDREN = SUBDAEMONS
DAEMON_TABS = (DAEMONS, SUBDAEMONS)
START_TABS = (*DAEMON_TABS, HISTORY)

#: What a daemon's status says when its process is gone, or when nothing says it is running.
GONE = ("dead", "unknown")

#: The status of a row that is no daemon at all yet: a session stored in this workspace that nothing is running. It is
#: on the History tab, never the Daemons tab (a row there is a record), and ``Enter`` starts a daemon on it, resuming it.
OFFLINE = "offline"

#: What ``Enter`` can start: a daemon whose process is gone, and a stored session with no daemon.
STARTABLE = (*GONE, OFFLINE)

#: How many of the newest stored sessions are shown. The read-only listing opens only rows whose file stamps can
#: reach the page (one more is asked for, so the table can say when older sessions were left out), so the limit
#: bounds both how long the table is and how much metadata the store opens.
OFFLINE_LIMIT = 200

#: What a stored row's CACHE detail says before the History tab has asked for its selected-branch counters.
HISTORY_CACHE_PENDING = "Saved branch cache is read when the History tab opens"

#: Cap the number of additional metadata reads per refresh, even when the machine has many old daemon records.
SAVED_USAGE_LIMIT = 200

#: The smallest area the picture is drawn in: room for two rows of boxes and a number between them, and for a box and
#: its neighbour side by side. Below it the page says so rather than draw a chain of two boxes.
MIN_GRAPH_WIDTH = 40
MIN_GRAPH_HEIGHT = 10

#: The largest rectangle lines are routed in; on a bigger screen the picture is centred in it.
MAX_ROUTED_WIDTH = 180
MAX_ROUTED_HEIGHT = 50

#: Rows above the picture (blank, tabs, summary, note) and below it (legend, keys), and the page height from which
#: the legend is drawn at all.
TOP_ROWS = 4
BOTTOM_ROWS = 3
LEGEND_FROM = 9


@dataclass(frozen=True, slots=True)
class Peer:
    """One session the broker knows about."""

    handle: str
    title: str
    status: str
    workspace: str
    kind: str = "session"
    session_id: str = ""
    #: Seconds since the epoch of the newest thing known to have happened to this session — a message it sent or
    #: was sent, or its conversation changing in this workspace's store — or ``0.0`` when nothing is known. The
    #: Sessions tab is sorted by it, newest first, and shows it as an age.
    activity: float = 0.0
    work_started_at: float | None = None
    started_at: float | None = None
    harness: str = HARNESS_ZETTCODE
    model: str | None = None
    context_tokens: int | None = None
    context_window: int | None = None
    branch_cache: BranchCache | None = None
    session_cache: SessionCache | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    output_rate: float | None = None
    requests: int | None = None


@dataclass(frozen=True, slots=True)
class Daemon:
    """One daemon recorded on this machine, running or not, or a stored session no daemon has (status ``offline``).

    ``label`` is what the row is called; ``name`` and ``title`` are the two things it may be called after, kept apart
    because a search finds either. ``effort``, ``permission`` and ``system_prompt`` are what the record says the
    daemon ran at, so that starting it again does not change them: a daemon that was denied a shell is not given one
    by pressing Enter, and one started as a reviewer is not started as a builder. ``effort`` is also what the MODEL
    column writes beside the model — the level its process last reported, not a request waiting to be applied and not a
    configuration default, so a record that never reported one is shown by its model name alone. ``activity`` is when
    the daemon's record was last written, or for an ``offline`` row when its conversation last changed; the tab is
    sorted by it, newest first. ``input_tokens``, ``output_tokens``, ``output_rate`` and ``requests`` are the record's
    last reported usage. Only daemon records show them: a Sessions or History row has no such lines, while a daemon
    record that lacks a reading (an older record, or an external vendor that reports none) shows ``—`` rather than
    inventing a value.
    """

    session_id: str
    label: str
    status: str
    model: str = ""
    workspace: str = ""
    name: str = ""
    title: str = ""
    effort: str = ""
    permission: str = ""
    system_prompt: str = ""
    activity: float = 0.0
    work_started_at: float | None = None
    started_at: float | None = None
    parent_session_id: str | None = None
    harness: str = HARNESS_ZETTCODE
    context_tokens: int | None = None
    context_window: int | None = None
    branch_cache: BranchCache | None = None
    compaction_max_tokens: int | None = None
    #: A context reading from this session's saved metadata, shown only where the record reports none.
    saved_context: tuple[int, int] | None = None
    #: Where that context reading came from, or why there is none.
    context_source: str = ""
    cache_note: str = ""
    session_cache: SessionCache | None = None
    requested_model: str = ""
    requested_effort: str = ""
    requested_error: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    output_rate: float | None = None
    requests: int | None = None


class _ResumeOptions(TypedDict, total=False):
    """Optional values to pass to the SDK's daemon spawn."""

    effort: str
    name: str
    system_prompt: str
    harness: str


#: Human-readable names for external IM platforms stored under ``~/.zettcode/im/bindings.json``.
_IM_PLATFORM_TITLES: dict[str, str] = {
    "weixin": "WeChat",
    "wecom": "WeCom",
    "feishu": "Feishu",
    "dingtalk": "DingTalk",
    "telegram": "Telegram",
    "slack": "Slack",
    "discord": "Discord",
}

#: Prefix identifying a synthetic Graph node representing an external IM platform binding.
_IM_NODE_PREFIX = "im:"


@dataclass(frozen=True, slots=True)
class ExternalLink:
    """One external IM platform channel bound to a Bot or session, read from ``~/.zettcode/im``."""

    binding_id: str
    platform: str
    platform_title: str
    bot_id: str
    bot_name: str
    bot_session_id: str = ""
    target_kind: str = "bot"
    account_name: str = ""
    state: str = "offline"
    enabled: bool = True
    dm_policy: str = "pairing"
    send_back: bool = False
    allowed_count: int = 0
    last_inbound_at: float = 0.0
    error: str = ""


def _read_external_links(
    *,
    im_root: Path | None = None,
    bots_path: Path | None = None,
) -> tuple[ExternalLink, ...]:
    """Read configured Bot IM channel links and their live runtime states without importing ``zettcode-im``."""
    root = (im_root or (Path.home() / ".zettcode" / "im")).expanduser()
    bindings_file = root / "bindings.json"
    if not bindings_file.is_file():
        return ()
    try:
        raw_bindings = json.loads(bindings_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    entries = raw_bindings.get("bindings") if isinstance(raw_bindings, dict) else None
    if not isinstance(entries, list) or not entries:
        return ()

    status_map: dict[str, dict[str, Any]] = {}
    hub_alive = False
    status_file = root / "status.json"
    if status_file.is_file():
        try:
            raw_status = json.loads(status_file.read_text(encoding="utf-8"))
            if isinstance(raw_status, dict):
                pid = raw_status.get("pid")
                if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                    from zettcode.processes import still_there

                    hub_alive = still_there(pid)
                raw_map = raw_status.get("bindings")
                if isinstance(raw_map, dict):
                    status_map = {str(k): v for k, v in raw_map.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass

    bot_names: dict[str, tuple[str, str]] = {}
    try:
        from zettcode.sdk.bots import BotRegistry

        registry = BotRegistry(bots_path) if bots_path is not None else BotRegistry()
        for bot in registry.list():
            bot_names[bot.bot_id] = (bot.name, bot.session_id or "")
    except Exception:  # noqa: BLE001 - tolerate missing/unreadable bots.json
        pass

    global_send_back = False
    try:
        from zettcode._compat import tomllib
        from zettcode.paths import check_config_path

        cfg_path = check_config_path(None)
        if cfg_path.is_file():
            cfg_data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            im_table = cfg_data.get("im") if isinstance(cfg_data, dict) else None
            if isinstance(im_table, dict) and isinstance(im_table.get("send_back"), bool):
                global_send_back = bool(im_table["send_back"])
    except (OSError, ValueError):
        pass

    links: list[ExternalLink] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        platform = str(entry.get("platform") or "").strip().lower()
        bot_id = str(entry.get("bot_id") or "").strip().lower()
        target_kind = str(entry.get("target_kind") or "bot").strip().lower()
        raw_session_id = str(entry.get("session_id") or "").strip()
        if not platform or (not bot_id and not raw_session_id):
            continue
        if not bot_id and raw_session_id:
            bot_id = f"session-{raw_session_id.lower()}"
        binding_id = str(entry.get("binding_id") or f"{bot_id}:{platform}").strip()
        enabled = entry.get("enabled") is not False
        account = str(entry.get("account_name") or "").strip()
        dm_policy = str(entry.get("dm_policy") or "pairing").strip().lower()
        raw_sb = entry.get("send_back")
        send_back = raw_sb if isinstance(raw_sb, bool) else global_send_back
        raw_allow = entry.get("allow")
        allowed_count = len(raw_allow) if isinstance(raw_allow, list) else 0
        raw_last = entry.get("last_inbound_at")
        last_inbound = float(raw_last) if isinstance(raw_last, (int, float)) and not isinstance(raw_last, bool) else 0.0
        if target_kind == "session" and raw_session_id:
            bot_name = str(entry.get("target_name") or "").strip() or f"Session {raw_session_id[:8]}"
            bot_session_id = raw_session_id
        else:
            target_kind = "bot"
            bot_name, bot_session_id = bot_names.get(bot_id, (bot_id, ""))
        runtime = status_map.get(binding_id, {})
        error = str(runtime.get("error") or "").strip()
        if not enabled:
            state = "disabled"
        elif hub_alive and isinstance(runtime.get("state"), str) and runtime["state"]:
            state = str(runtime["state"])
        else:
            state = "offline"
        links.append(
            ExternalLink(
                binding_id=binding_id,
                platform=platform,
                platform_title=_IM_PLATFORM_TITLES.get(platform, platform.title()),
                bot_id=bot_id,
                bot_name=bot_name,
                bot_session_id=bot_session_id,
                target_kind=target_kind,
                account_name=account or str(runtime.get("account_name") or "").strip(),
                state=state,
                enabled=enabled,
                dm_policy=dm_policy,
                send_back=send_back,
                allowed_count=allowed_count,
                last_inbound_at=last_inbound,
                error=error,
            )
        )
    return tuple(links)


def _node_meta_for(peer: Peer | None, daemon: Daemon | None, now: float) -> tuple[str, str]:
    """Build a concise ``(meta, kind)`` pair for a Graph node box and summary."""
    if peer is not None:
        kind = _peer_type(peer)
        ctx = context_size(peer.context_tokens, peer.context_window)
        if ctx:
            return ctx.split(" ", 1)[0], kind
        if peer.status == "working" and peer.work_started_at is not None and now > 0:
            return _duration(peer.work_started_at, now), kind
        if peer.model:
            return peer.model, kind
        return "", kind
    if daemon is not None:
        kind = (
            "ZettCode"
            if daemon.harness == HARNESS_ZETTCODE
            else external_harness_title(daemon.harness) or daemon.harness
        )
        ctx = context_size(*(daemon.saved_context or (daemon.context_tokens, daemon.context_window)))
        if ctx:
            return ctx.split(" ", 1)[0], kind
        if daemon.model:
            return daemon.model, kind
        return "", kind
    return "", ""


def _enrich_graph(
    nodes: tuple[Node, ...],
    links: tuple[Link, ...],
    *,
    peers: Sequence[Peer],
    daemons: Sequence[Daemon],
    external_links: Sequence[ExternalLink],
    now: float,
) -> tuple[tuple[Node, ...], tuple[Link, ...]]:
    """Attach concise telemetry metadata to graph nodes and project connected external IM platforms into the graph."""
    peer_by_id = {p.session_id: p for p in peers if p.session_id}
    daemon_by_id = {d.session_id: d for d in daemons if d.session_id}
    enriched_nodes: dict[str, Node] = {}
    for node in nodes:
        if node.meta or node.kind:
            enriched_nodes[node.key] = node
            continue
        meta, kind = _node_meta_for(peer_by_id.get(node.key), daemon_by_id.get(node.key), now)
        enriched_nodes[node.key] = dataclasses.replace(node, meta=meta, kind=kind)

    enriched_links = list(links)
    existing_pairs = {frozenset((link.a, link.b)) for link in enriched_links}
    for ext in external_links:
        if not ext.enabled:
            continue
        ext_key = f"{_IM_NODE_PREFIX}{ext.binding_id}"
        ext_label = f"{ext.platform_title} ({ext.account_name})" if ext.account_name else ext.platform_title
        ext_state: hub_graph.State = "external" if ext.state == "connected" else "offline"
        enriched_nodes[ext_key] = Node(
            key=ext_key,
            label=ext_label,
            state=ext_state,
            meta=ext.state,
            kind="IM Platform",
        )
        target_key = ext.bot_session_id or f"bot:{ext.bot_id}"
        if target_key not in enriched_nodes:
            peer = peer_by_id.get(target_key)
            daemon = daemon_by_id.get(target_key)
            bot_state: hub_graph.State = (
                hub_graph.state_of(peer.status, peer.kind)
                if peer is not None
                else (
                    hub_graph.state_of(daemon.status, "")
                    if daemon is not None and daemon.status not in STARTABLE
                    else "offline"
                )
            )
            meta, kind = _node_meta_for(peer, daemon, now)
            fallback_kind = "Session" if ext.target_kind == "session" else "Bot"
            enriched_nodes[target_key] = Node(
                key=target_key,
                label=ext.bot_name,
                state=bot_state,
                meta=meta or fallback_kind,
                kind=kind or fallback_kind,
            )
        pair = frozenset((ext_key, target_key))
        if pair not in existing_pairs:
            enriched_links.append(Link(ext_key, target_key, 0, label=ext.platform))
            existing_pairs.add(pair)
    return tuple(enriched_nodes.values()), tuple(enriched_links)


@dataclass(frozen=True, slots=True)
class HubData:
    """Everything the tabs show, read once per refresh."""

    peers: tuple[Peer, ...] = ()
    daemons: tuple[Daemon, ...] = ()
    #: The stored sessions of this workspace that nothing runs and no daemon record has (status ``offline``): the
    #: History tab, kept apart so that the Daemons tab counts daemons and nothing else.
    stored: tuple[Daemon, ...] = ()
    note: str = ""
    nodes: tuple[Node, ...] = ()
    links: tuple[Link, ...] = ()
    #: External IM platform bindings configured for Bots (WeChat, WeCom, Feishu, DingTalk, Telegram, Slack, Discord).
    external_links: tuple[ExternalLink, ...] = ()
    #: How many sessions this broker has recorded, when the picture is a slice of the recent past rather than all of
    #: them: the summary says ``9 of 208 nodes`` so the reader knows a week of quiet sessions is not drawn. ``None``
    #: when the picture is the whole graph.
    total_nodes: int | None = None
    #: Whether the message graph could be read; an empty picture says which of the two it is.
    graph_ok: bool = True
    #: The reader's own session: the name the other sessions call it by and its title, either of which may be empty.
    #: The page writes them at the top left, cut to :data:`ME_NAME_WIDTH` and :data:`ME_TITLE_WIDTH` columns.
    me_name: str = ""
    me_title: str = ""
    me_id: str = ""
    #: Whether stored sessions older than the :data:`OFFLINE_LIMIT` newest were left out, which the table says.
    offline_cut: bool = False
    #: Whether the read-only discovery budget skipped any unindexed transcripts.
    offline_legacy_limited: bool = False
    #: Whether ``stored`` rows carry the selected-branch counters read for this reading. History asks for them when
    #: its tab is first shown; a later refresh while another tab is in front keeps what was read.
    history_cached: bool = False
    #: The reading's own clock, in seconds since the epoch: every LAST cell is an age counted from it, so the ages
    #: are those of the moment the page was read and not of the moment a row happened to be drawn.
    now: float = 0.0
    #: Monotonic reading order, independent of wall-clock corrections; zero for static sample data.
    read_at: float = 0.0
    #: When the reading began (``12:34:56``), how long it took in milliseconds, and each step's share of that: elapsed
    #: time on the event loop, so a step is also slow when the loop was busy with something else meanwhile. The page
    #: composes the fullest line of it that fits (:meth:`HubPage._stamp`): the steps need about 85 columns, by their
    #: initials, and about 110 by name, so a narrow window shows only the total and widening it shows where it went.
    began: str = ""
    took: int = 0
    steps: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class Table:
    """What a list tab shows: its rows, the title of each column, and how wide each column after the name is.

    ``finds`` is what each row can be found by, in the order of the rows, lower-cased. A row without one,
    like the line that says older sessions were left out, is not a match for any search.
    """

    items: list[ListItem]
    titles: tuple[str, ...] = ()
    widths: tuple[int, ...] = ()
    finds: tuple[str, ...] = ()
    cells: tuple[tuple[str, ...], ...] = ()
    states: tuple[str, ...] = ()
    fallback_ids: tuple[str, ...] = ()
    name_width: int = 4
    #: Minimum CTX width without the optional compaction hint; zero for tables without a hint.
    ctx_usage_width: int = 0
    #: Daemon or History rows, kept in display order even when two workspaces use the same UUID.
    daemon_rows: tuple[Daemon | None, ...] = ()
    #: Untruncated natural display width of each column after NAME (used when expanding into spare room).
    full_widths: tuple[int, ...] = ()
    #: Untruncated display width of the widest NAME cell (used to detect truncation).
    full_name_width: int = 4

    @property
    def minimum_widths(self) -> tuple[int, ...]:
        """The widths the columns need without the optional CTX hint; MODEL keeps any reported level in its width."""
        widths = list(self.widths)
        if self.ctx_usage_width:
            widths[self.titles.index("CTX") - 1] = self.ctx_usage_width
        return tuple(widths)

    def fits(self, room: int, *, hints: bool) -> bool:
        """Return whether every column fits at its width with the optional CTX hint, or at its minimum without it."""
        widths = self.widths if hints else self.minimum_widths
        gaps = COLUMN_GAP * max(0, len(widths) - 1)
        return self.name_width + COLUMN_GAP + sum(widths) + gaps <= room

    def name_layout(self, room: int) -> tuple[int, bool]:
        """Keep the full table's NAME width even when a filter hides its widest row."""
        fits = self.fits(room, hints=False)
        if fits:
            return self.name_width, True
        name = min(self.name_width, max(4, room // 3))
        widths = self.minimum_widths
        if widths and name > max(12, room // 4):
            detail = max(0, room - name - COLUMN_GAP)
            used = widths[0]
            last = 1
            while last < len(widths) and used + COLUMN_GAP + widths[last] <= detail:
                used += COLUMN_GAP + widths[last]
                last += 1
            if last < len(widths):
                deficit = used + COLUMN_GAP + widths[last] - detail
                floor = max(12, room // 4)
                if 0 < deficit <= min(4, name - floor):
                    name -= deficit
        return name, False

    def filtered(self, query: str, *, name_width: int | None = None) -> Table:
        """Return the rows that contain every word of ``query``, ignoring case; the columns keep their widths.

        A blank query is every row. The widths stay those of the whole table, so the columns do not move as the
        reader types. A row with no ``find`` (the line that says older sessions were left out) matches no word, so
        a search leaves it out, deliberately: it describes the whole table and not the rows that are left.
        """
        words = query.lower().split()
        if not words:
            return self
        short = _short_ids(self.fallback_ids, self.name_width if name_width is None else name_width)
        kept = [
            i
            for i, find in enumerate(self.finds)
            if all(w in f"{find} {short.get(str(self.items[i].value), '').lower()}" for w in words)
        ]
        return dataclasses.replace(
            self,
            items=[self.items[i] for i in kept],
            finds=tuple(self.finds[i] for i in kept),
            cells=tuple(self.cells[i] for i in kept),
            states=tuple(self.states[i] for i in kept),
            daemon_rows=tuple(self.daemon_rows[i] for i in kept) if self.daemon_rows else (),
        )


@dataclass(frozen=True, slots=True)
class _TableView:
    table: Table
    width: int
    offset: int
    first: int
    last: int
    name: int
    room: int
    widths: tuple[int, ...]
    items: Sequence[ListItem]
    has_overflow: bool = False


#: The nodes, links and routed size a laid-out picture belongs to.
_PictureKey = tuple[tuple[Node, ...], tuple[Link, ...], int, int]


#: The space between two columns of a table.
COLUMN_GAP = 2

#: The most cells reserved for NAME, even when all columns fit.
TABLE_NAME_WIDTH = 20

#: The most columns a table's TITLE cell takes as baseline width; expands further when spare room exists.
TABLE_TITLE_WIDTH = 32

#: The most columns a table's WORKSPACE cell takes as baseline width; expands further when spare room exists.
TABLE_WORKSPACE_WIDTH = 28

#: Minimum readable widths when flexing a trailing TITLE or WORKSPACE column into unused right-hand room.
_MIN_FLEX_TITLE = 12
_MIN_FLEX_WORKSPACE = 12

#: Empty-state messages shown on table tabs when there are no rows and no active search filter.
_EMPTY_TAB_MESSAGES = {
    SESSIONS: "no running sessions",
    DAEMONS: "no daemon records",
    SUBDAEMONS: "no subdaemons linked to this session",
    HISTORY: "no stored sessions",
}

#: The most columns the reader's own name and title take at the top left, so a long title never crowds the page.
ME_NAME_WIDTH = 20
ME_TITLE_WIDTH = 40

#: What the LAST cell says about a row nothing is known about: it is there, so the column never moves, and it is not
#: "just now", which would claim the row was touched a moment ago.
NEVER = "\u2014"

#: What the row details say about a native daemon whose record predates the reported compaction threshold. It is not
#: :data:`NEVER`, which says a harness has no such policy to report, and it is not a guess at a threshold.
NOT_REPORTED = "Not reported"


def _ago(when: float, now: float) -> str:
    """Return how long ago ``when`` was, in the coarsest unit that fits, or :data:`NEVER` when nothing says.

    The words are the session list's own — ``just now``, ``5m ago``, ``2h ago``, ``3d ago`` — and the copy is on
    purpose: that formatter takes a datetime and lives in the app, which this distribution may not import. Keep the
    two in step by hand, or move one formatter down to a package both can see. The age is counted from the reading's
    own clock, so every row of a reading is aged by the same moment.
    """
    if when <= 0 or now <= 0:
        return NEVER
    seconds = max(0, int(now - when))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86_400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86_400}d ago"


#: The steps of a reading, in the order :meth:`HubCommand._read` takes them. A new step is added here, which is a
#: decision to make where it can be seen: ``lap`` refuses a name that is not in it, and the letters below go with it.
#: ``build`` is the picture's title dictionary only; routing the lines needs the page's size, so it runs in the first
#: frame drawn after a reading (``_picture_for``) and is not a step of the reading.
STEPS = ("peers", "daemons", "sessions", "graph", "build")

#: The letters a narrow page writes the steps of a reading with:
#: ``p0 d3 s1 g19 b0``: every figure is milliseconds, peers 0, daemons 3, sessions 1, graph 19 and the build 0.
STEP_LETTERS = dict(zip(STEPS, ("p", "d", "s", "g", "b"), strict=True))


def _short_ids(ids: tuple[str, ...], width: int) -> dict[str, str]:
    """Use the shortest distinguishing prefix of at least eight cells, or distinguish by the tail."""
    if not ids or width < 1:
        return {}
    result: dict[str, str] = {}
    start = min(width, 8)
    for size in range(start, width + 1):
        prefixes = Counter(session_id[:size].rstrip("-").lower() for session_id in ids)
        for session_id in ids:
            prefix = session_id[:size].rstrip("-")
            if prefix and prefixes[prefix.lower()] == 1:
                result.setdefault(session_id, prefix)
    remaining = [session_id for session_id in sorted(ids) if session_id not in result]
    tails = Counter(session_id[-(width - 1) :].lower() for session_id in remaining) if width > 1 else Counter()
    used = {label.lower() for label in result.values()}
    for session_id in remaining:
        tail = session_id[-(width - 1) :] if width > 1 else ""
        if tail and tails[tail.lower()] == 1:
            label = f"…{tail}"
            result[session_id] = label
            used.add(label.lower())
    number = 0
    for session_id in remaining:
        if session_id not in result:
            while True:
                number += 1
                label = f"…{number:x}" if width > 1 else f"{number:x}"
                if label.lower() not in used:
                    result[session_id] = label
                    used.add(label.lower())
                    break
    return result


def _duration(started: float | None, now: float) -> str:
    """Format a known elapsed clock in days, hours, minutes and seconds, without inferring it from activity."""
    if not isinstance(started, (int, float)) or isinstance(started, bool) or started <= 0:
        return NEVER
    try:
        clock = float(started)
    except OverflowError:
        return NEVER
    if not math.isfinite(clock) or not math.isfinite(now) or now < clock:
        return NEVER
    minutes, seconds = divmod(int(now - clock), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [f"{value}{unit}" for value, unit in ((days, "d"), (hours, "h"), (minutes, "m"), (seconds, "s")) if value]
    return " ".join(parts) or "0s"


def _working(state: str, started: float | None, now: float, *, working: bool | None = None) -> str:
    """Put the current turn's elapsed clock inside its label, including external working sessions."""
    elapsed = _duration(started, now) if (state == "working" if working is None else working) else NEVER
    return state if elapsed == NEVER else f"{state}({elapsed})"


def _clock_width(clock: str) -> int:
    """Reserve by the largest unit shown, rather than making every short clock as wide as a days-long one."""
    largest = clock.split(" ", 1)[0]
    if largest.endswith("d"):
        return max(2, len(largest) - 1) + len("d 23h 59m 59s")
    if largest.endswith("h"):
        return len("23h 59m 59s")
    return len("59m 59s")


def _cell_width(title: str, cell: str) -> int:
    """Size live columns for their formats, not just the current number of digits."""
    width = display_width(cell)
    if title == "STATE":
        # A duration follows working/external immediately; a daemon's status note has a space before its parens.
        state, sep, clock = cell.partition("(")
        if sep and state.endswith((" working", " external")):
            return max(width, display_width(state) + _clock_width(clock[:-1]) + len("()"))
    if title == "UPTIME" and cell != NEVER:
        return max(width, _clock_width(cell))
    if title == "LAST" and cell != NEVER:
        return max(width, len("9999d ago"))
    if title == "CACHE":
        # Keep the following columns fixed even when every row has an unknown reading.
        return len("100.00%")
    if title == "CTX" and cell != NEVER:
        # Rounding can show 100.0%; the compact count keeps one decimal and a suffix. Either mark — the arrow with
        # a measurement, the hint without one — reserves the whole measured slot, so the columns do not move when
        # the first measurement arrives.
        limit_width = _CTX_LIMIT_WIDTH if _COMPACTION_MARK in cell or _COMPACTION_HINT in cell else 0
        return max(width, _CTX_USAGE_WIDTH + limit_width)
    return width


#: Numeric/age columns that right-align both header and cell values for crisp vertical scanning.
#: CTX self-aligns its percentage, token count, and optional compaction arrow internally.
_RIGHT_COLUMNS = frozenset({"CACHE", "UPTIME", "LAST"})


def _align(title: str, text: str, width: int) -> str:
    """Pad ``text`` to ``width`` cells using the column's alignment (right for figures/ages, left for text)."""
    text = truncate(text, width)
    pad = " " * max(0, width - display_width(text))
    return pad + text if title in _RIGHT_COLUMNS else text + pad


def _parse_percent(cell: str) -> float | None:
    """Extract the leading fill percentage from a CTX cell, e.g. ``'49.0% (98.0k)' -> 49.0``."""
    head = cell.strip().split(" ", 1)[0].rstrip("*")
    if not head.endswith("%"):
        return None
    try:
        return float(head[:-1])
    except ValueError:
        return None


def _parse_rate(cell: str) -> float | None:
    """Extract a 0..1 ratio from a CACHE cell, e.g. ``'85.00%' -> 0.85``."""
    pct = _parse_percent(cell)
    return None if pct is None else pct / 100.0


def _grown_into_spare(
    widths: tuple[int, ...], table: Table, title: str, first: int, last: int, detail: int
) -> tuple[int, ...]:
    """Widen one column's optional hint into the window's spare room, never past its full width.

    The CTX compaction threshold is an optional hint: it can use the spare space of a window, but does not decide
    which columns fit, and is written only where a cell has room for it. MODEL's reported level is part of the
    column's required width instead, so it is never grown into spare room.
    """
    index = table.titles.index(title) - 1
    if not first <= index < last or widths[index] >= table.widths[index]:
        return widths
    spare = detail - sum(widths[first:last]) - COLUMN_GAP * (last - first - 1)
    if spare <= 0:
        return widths
    return (*widths[:index], min(table.widths[index], widths[index] + spare), *widths[index + 1 :])


def _fitted_workspace(path: str, budget: int) -> str:
    """Shorten a workspace path to ``budget`` columns, preserving the distinguishing tail."""
    if budget <= 0:
        return ""
    if display_width(path) <= budget:
        return path
    short = path
    try:
        home = str(Path.home())
    except (OSError, RuntimeError):
        home = ""
    if home:
        is_windows = (
            (os.name == "nt" and not home.startswith("/")) or "\\" in home or (len(home) >= 2 and home[1] == ":")
        )
        if is_windows:
            norm_home = home.rstrip("/\\")
            if norm_home and len(short) >= len(norm_home):
                at_boundary = len(short) == len(norm_home) or short[len(norm_home)] in ("/", "\\")
                if (
                    at_boundary
                    and short[: len(norm_home)].replace("\\", "/").casefold() == norm_home.replace("\\", "/").casefold()
                ):
                    short = "~" + short[len(norm_home) :]
        else:
            norm_home = home.rstrip("/")
            if norm_home and (short == norm_home or short.startswith(norm_home + "/")):
                short = "~" + short[len(norm_home) :]
        if display_width(short) <= budget:
            return short
    separator = "/" if "/" in short else "\\" if "\\" in short else ""
    if separator and budget >= 4:
        segments = [seg for seg in short.split(separator) if seg]
        kept: list[str] = []
        used = 2  # leading "…/" or "…\\"
        for seg in reversed(segments):
            add = display_width(seg) + (1 if kept else 0)
            if used + add > budget:
                break
            kept.append(seg)
            used += add
        if kept:
            return "\u2026" + separator + separator.join(reversed(kept))
    return _tail(short, budget)


def _expand_widths(
    widths: tuple[int, ...],
    table: Table,
    first: int,
    last: int,
    detail: int,
    *,
    fill_remaining: bool,
    reserve_right: int = 0,
) -> tuple[int, ...]:
    """Expand visible flexible columns into spare room: eliminate truncation first, then balance excess width."""
    if first >= last:
        return widths
    budget = max(0, detail - reserve_right)
    used = sum(widths[first:last]) + COLUMN_GAP * (last - first - 1)
    spare = budget - used
    if spare <= 0:
        return widths
    full_widths = table.full_widths or table.widths
    updated = list(widths)

    # Pass 1: grow truncated text columns (TITLE, WORKSPACE, MODEL) fairly up to their full natural width.
    flex_order = ("TITLE", "WORKSPACE", "MODEL")
    deficits: list[tuple[int, int]] = []
    for index in range(first, last):
        title = table.titles[index + 1]
        if title in flex_order and index < len(full_widths):
            need = full_widths[index] - updated[index]
            if need > 0:
                deficits.append((index, need))
    while spare > 0 and deficits:
        share = max(1, spare // len(deficits))
        next_deficits: list[tuple[int, int]] = []
        for index, need in deficits:
            if spare <= 0:
                break
            give = min(need, share, spare)
            updated[index] += give
            spare -= give
            if need - give > 0:
                next_deficits.append((index, need - give))
        deficits = next_deficits

    # Pass 2: when all columns fit and every cell already shows whole, gently use leftover right-hand space.
    if fill_remaining and spare > 0:
        visible_titles = {table.titles[index + 1]: index for index in range(first, last)}
        if "TITLE" in visible_titles and spare > 0:
            give = min(16, spare // 3)
            if give > 0:
                updated[visible_titles["TITLE"]] += give
                spare -= give
        if "MODEL" in visible_titles and spare > 0:
            give = min(8, spare // 5)
            if give > 0:
                updated[visible_titles["MODEL"]] += give
                spare -= give
        if "WORKSPACE" in visible_titles and spare > 0:
            updated[visible_titles["WORKSPACE"]] += spare
            spare = 0

    return tuple(updated)


def _table(
    titles: tuple[str, ...],
    rows: Sequence[tuple[str, str, str, tuple[str, ...], str]],
    *,
    fallback_ids: tuple[str, ...] = (),
) -> Table:
    """Build a table whose first column is each row's name and whose second is its state.

    Args:
        titles: The title of every column, the name's first.
        rows: ``(value, name, state, cells, find)`` for each row: the cells are the columns after the state, and the
            state column is written as the state's dot and word, in the state's colour; ``find`` is what the row can be
            searched by, and is kept lower-cased.
        fallback_ids: Rows with no name that show an abbreviated ID instead.
    """
    cells = [(f"{hub_graph.glyph(state)} {text}", *rest) for _, _, state, (text, *rest), _ in rows]
    full_widths = tuple(
        max(display_width(title), max((_cell_width(title, row[index]) for row in cells), default=0))
        for index, title in enumerate(titles[1:])
    )
    caps = {"TITLE": TABLE_TITLE_WIDTH, "WORKSPACE": TABLE_WORKSPACE_WIDTH}
    widths = tuple(
        max(display_width(title), min(full_w, caps[title]) if title in caps else full_w)
        for title, full_w in zip(titles[1:], full_widths, strict=True)
    )
    items = []
    for (value, name, state, _, _), row in zip(rows, cells, strict=True):
        shown_cells = [
            _fitted_workspace(cell, width)
            if title == "WORKSPACE" and display_width(cell) > width
            else truncate(cell, width)
            if display_width(cell) > width
            else cell
            for title, cell, width in zip(titles[1:], row, widths, strict=True)
        ]
        padded = [
            cell + " " * (width - display_width(cell) + COLUMN_GAP)
            for cell, width in zip(shown_cells, widths, strict=True)
        ]
        padded[-1] = shown_cells[-1]

        def parts(theme: Theme, state: str = state, padded: list[str] = padded) -> list[tuple[str, str | None]]:
            return [(padded[0], hub_graph.colours(theme)[state]), *((text, theme.muted) for text in padded[1:])]

        items.append(ListItem(value, name, "".join(padded), parts=parts))
    short = _short_ids(fallback_ids, TABLE_NAME_WIDTH)
    raw_name_width = max((4, *(display_width(short.get(value, name)) for value, name, *_ in rows)))
    name_width = min(TABLE_NAME_WIDTH, raw_name_width)
    return Table(
        items,
        titles,
        widths,
        tuple(find.lower() for *_, find in rows),
        tuple(cells),
        tuple(r[2] for r in rows),
        fallback_ids,
        name_width,
        full_widths=full_widths,
        full_name_width=raw_name_width,
    )


def _cache_cell(cache: BranchCache | SessionCache | None) -> str:
    rate = cache.rate if cache is not None else None
    return NEVER if rate is None else f"{rate:.2%}"


def _cache_coverage(cache: BranchCache | None, note: str) -> str:
    if cache is None:
        return note or "No status-line cache counters reported"
    scope = note or "Selected conversation branch"
    calls = f"{cache.requests:,} recorded model calls"
    if not cache.cache_reported:
        return f"Cache reporting missing for one or more calls\n{calls}\n{scope}"
    tokens = (
        f"{cache.cache_read_tokens:,} of {cache.input_tokens:,} input tokens read from cache"
        if cache.input_tokens
        else "No measured input"
    )
    return f"{tokens}\n{calls}\n{scope}"


def _row_cache(row: Peer | Daemon | None) -> BranchCache | SessionCache | None:
    """Route each harness to its own counters, never treating a native lifetime tally as branch coverage."""
    if row is None:
        return None
    if row.harness == HARNESS_ZETTCODE:
        return row.branch_cache
    scope = {"codex": "thread", HARNESS_CLAUDE_CODE: "turn"}.get(row.harness)
    cache = row.session_cache
    return cache if cache is not None and cache.scope == scope else None


def _row_cache_coverage(row: Peer | Daemon | None) -> str:
    cache = _row_cache(row)
    if isinstance(cache, SessionCache):
        tokens = (
            f"{cache.read_tokens:,} of {cache.input_tokens:,} input tokens read from cache"
            if cache.input_tokens
            else "No measured input"
        )
        if cache.scope == "thread":
            return f"{tokens}\nVendor thread totals (call coverage not reported)"
        coverage = f"{cache.measured_calls:,} of {cache.observed_calls:,} tracked turns measured"
        scope = "" if cache.from_start else "\nIncomplete history (older or unrecorded turns)"
        return f"{tokens}\n{coverage}{scope}"
    if row is not None and row.harness != HARNESS_ZETTCODE:
        return "No vendor cache measurement reported"
    return _cache_coverage(cache, row.cache_note if isinstance(row, Daemon) else "")


def _session_table(data: HubData) -> Table:
    """Return the Sessions tab: the running sessions, the one that did something most recently first.

    A row carries the session's id, not the handle it is called by: the handle is the slug of the title, which a
    retitled session changes, and the mark follows the value (see :meth:`HubPage._place_of`). A peer the broker has
    not given an id yet falls back to the handle, which is all there is to know it by.
    """
    rows = [
        (
            peer.session_id or peer.handle,
            peer.handle,
            hub_graph.state_of(peer.status, peer.kind),
            (
                _working(
                    hub_graph.state_of(peer.status, peer.kind),
                    peer.work_started_at,
                    data.now,
                    working=peer.status == "working",
                ),
                context or NEVER,
                cache,
                _duration(peer.started_at, data.now),
                _ago(peer.activity, data.now),
                peer.model or NEVER,
                peer.title or "untitled",
                runtime,
                peer.workspace,
            ),
            f"{peer.handle} {peer.title} {peer.session_id} {runtime} {peer.model or NEVER} {context or NEVER} {cache}",
        )
        for peer in sorted(data.peers, key=lambda peer: peer.activity, reverse=True)
        for runtime, context, cache in [
            (_peer_type(peer), context_size(peer.context_tokens, peer.context_window), _cache_cell(_row_cache(peer)))
        ]
    ]
    return _table(("NAME", "STATE", "CTX", "CACHE", "UPTIME", "LAST", "MODEL", "TITLE", "HARNESS", "WORKSPACE"), rows)


def _peer_type(peer: Peer) -> str:
    if peer.harness != HARNESS_ZETTCODE:
        return external_harness_title(peer.harness) or peer.harness
    return "External" if peer.kind == "external" else "ZettCode"


def _daemon_table(data: HubData) -> Table:
    """Return the Daemons tab: every daemon record, running or not, most recently touched first."""
    return _daemon_rows(data, data.daemons, notice=False)


def _children_table(data: HubData) -> Table:
    """Return only the current session's explicitly linked daemon records."""
    children = [daemon for daemon in data.daemons if data.me_id and daemon.parent_session_id == data.me_id]
    return _daemon_rows(data, children, notice=False)


def _history_table(data: HubData) -> Table:
    """Return the History tab: the stored sessions of this workspace no daemon has, newest conversation first."""
    return _daemon_rows(data, data.stored, notice=True)


_COMPACTION_MARK = " → "
#: What separates a threshold from nothing measured yet: an arrow out of ``—`` would read as a conversion.
_COMPACTION_HINT = " · compact at "
#: What says a CTX value came from saved session metadata rather than from the daemon's own record. CACHE has no such
#: mark: that column is the daemon's own tally or nothing, and the saved index never fills it.
SAVED_MARK = "*"
#: What joins a daemon's model to the reasoning level its record reports, in the MODEL cell and what it is found by.
#: The joined cell is the MODEL column's required width: an on-screen MODEL keeps it whole, and a window too narrow
#: for every column scrolls columns instead of clipping the level.
_EFFORT_MARK = " · "
# Reserve all three numeric slots when a threshold is present, even before the first measured request.
_CTX_USAGE_WIDTH = len("100.0% (999.9k)")
_CTX_LIMIT_WIDTH = len(" → 100.0%")


def _context_parts(cell: str) -> tuple[str, str, str]:
    """Split a CTX cell into its usage, the mark that joins the threshold, and the threshold itself.

    A cell with no threshold comes back whole with two empty strings, whatever its padding.
    """
    usage, mark, share = cell.partition(_COMPACTION_MARK)
    if mark:
        return usage, mark, share
    return cell.partition(_COMPACTION_HINT)


def _unpad_context(text: str) -> str:
    """Return a CTX cell without its alignment padding, with the threshold it carries and its mark."""
    usage, mark, share = _context_parts(text)
    head, sep, count = usage.strip().partition("(")
    return f"{head}{sep}{count.lstrip()}{mark}{share}"


def _unmarked(cell: str) -> str:
    """Return a value cell without its padding and the star that says it came from saved metadata."""
    text = cell.rstrip()
    return text[:-1] if text.endswith(SAVED_MARK) else text


def _fitted_context(cell: str, budget: int) -> str:
    """Fit a CTX cell into ``budget`` columns, keeping the threshold whole or leaving it out.

    A threshold is never shortened, because a cut ``45.5%`` would read as a different number. The unspaced arrow
    (``27.1% (270.9k)→80%``) is the compact form, and only a measured usage may take it: from ``—`` it would read as
    a conversion.
    """
    aligned_usage, mark, limit = _context_parts(cell)
    usage = _unpad_context(aligned_usage)
    full = usage + mark + limit
    if display_width(full) <= budget:
        return full
    if mark == _COMPACTION_MARK and display_width(f"{usage}→{limit}") <= budget:
        return f"{usage}→{limit}"
    trimmed = aligned_usage.rstrip()
    return trimmed if display_width(trimmed) <= budget else usage


def _model_parts(cell: str) -> tuple[str, str, str]:
    """Split a MODEL cell into its model, the mark that joins the reasoning level, and the level itself.

    A cell with no level comes back whole, with two empty strings. The level is part of the column's required width;
    :func:`_fitted_model` drops it only when a clipped budget cannot hold the whole cell.
    """
    model, mark, effort = cell.partition(_EFFORT_MARK)
    return (model, mark, effort) if mark else (cell, "", "")


def _fitted_model(cell: str, budget: int) -> str:
    """Fit a MODEL cell into ``budget`` columns, dropping the level whole only when the whole cell cannot fit.

    The level is part of the MODEL column's required width, so a MODEL column on screen has room for the whole cell
    and keeps it beside the model name; a window too narrow for every column scrolls columns, possibly MODEL itself,
    rather than clipping the level. A level is never shortened, because a cut ``hig`` would read as another level;
    only a clipped budget too narrow for the model and level together leaves the name, which the caller cuts if even
    that does not fit.
    """
    model, mark, _ = _model_parts(cell)
    return model if mark and display_width(cell) > budget else cell


def _auto_compact(daemon: Daemon) -> tuple[str, str]:
    """Return the short share and the full threshold, based on the native policy's actual token limit.

    The first is what the table's CTX hint shows and the second is what the row details say. An external harness
    keeps its own compaction policy, so neither is filled and the details show :data:`NEVER`. A native record that
    predates the threshold says :data:`NOT_REPORTED`: the table shows no hint, and no value is guessed.
    """
    if daemon.harness != HARNESS_ZETTCODE:
        return "", NEVER
    tokens, window = daemon.compaction_max_tokens, daemon.context_window
    if tokens is None or tokens <= 0:
        return "", NOT_REPORTED
    count = f"{tokens:,} tokens"
    if window is None or window <= 0:
        return "", count
    percent, tenth = divmod((1000 * tokens + window // 2) // window, 10)
    share = f"{percent}.{tenth}%" if tenth else f"{percent}%" if percent else "<0.1%"
    return share, f"{share} ({count})"


def _daemon_rows(data: HubData, items: Sequence[Daemon], *, notice: bool) -> Table:
    rows = []
    shares = ["" if notice or daemon.saved_context else _auto_compact(daemon)[0] for daemon in items]
    has_thresholds = any(shares)
    # Align numeric subfields across the whole table, even while a search hides some rows.
    contexts = [
        context_size(*(daemon.saved_context or (daemon.context_tokens, daemon.context_window))).partition(" (")
        for daemon in items
    ]
    share_width = max([len("100.0%") if has_thresholds else 0, *(len(head) for head, sep, _ in contexts if sep)])
    count_width = max(
        [len("999.9k") if has_thresholds else 0, *(len(tail) - 1 if sep else len(head) for head, sep, tail in contexts)]
    )
    usage_width = share_width + count_width + 3

    def context_cell(index: int) -> str:
        head, sep, tail = contexts[index]
        if sep:
            usage = f"{head:>{share_width}} ({tail[:-1]:>{count_width}})"
        elif head:
            usage = " " * (share_width + 2 if share_width else 0) + head.rjust(count_width)
        else:
            usage = NEVER
        if items[index].saved_context:
            return f"{usage}{SAVED_MARK}"
        share = shares[index]
        if not share:
            return usage
        if not head:
            # A threshold with nothing measured yet: a hint, because `— → 40%` reads as a conversion.
            return f"{NEVER}{_COMPACTION_HINT}{share}"
        return f"{usage:<{usage_width}}{_COMPACTION_MARK}{share}"

    ordered = sorted(enumerate(items), key=lambda row: row[1].activity, reverse=True)
    for index, daemon in ordered:
        # No process is one word, whether it was a daemon that was stopped or a session that was only stored: the
        # reader sees the same thing and `Enter` does the same thing, which is what STARTABLE says.
        state = OFFLINE if daemon.status in STARTABLE else hub_graph.state_of(daemon.status, "")
        # The state word already says working or idle or offline; the daemon's own word follows only when it says more.
        said = state if daemon.status in (state, "dead") else f"{state} ({daemon.status})"
        runtime = (
            "ZettCode"
            if daemon.harness == HARNESS_ZETTCODE
            else external_harness_title(daemon.harness) or daemon.harness
        )
        model = daemon.model or (NEVER if notice else "no model")
        # The reasoning level the record reports, beside the model it belongs to: a stored session has no record and
        # so no level, and no model at all leaves the hint off rather than writing a level next to "no model". The
        # joined cell is the MODEL column's required width, so a visible column keeps it whole.
        effort = "" if notice or not daemon.model else daemon.effort
        context = context_cell(index)
        cache = _cache_cell(_row_cache(daemon))
        rows.append(
            (
                daemon.session_id,
                daemon.label or daemon.session_id,
                state,
                (
                    _working(said, daemon.work_started_at, data.now),
                    context,
                    cache,
                    *((_duration(daemon.started_at, data.now) if state != OFFLINE else NEVER,) if not notice else ()),
                    _ago(daemon.activity, data.now),
                    f"{model}{_EFFORT_MARK}{effort}" if effort else model,
                    daemon.title or "untitled",
                    runtime,
                    daemon.workspace,
                ),
                f"{daemon.label} {daemon.name} {daemon.title} {daemon.session_id} {runtime} {model} {effort} "
                f"{_unpad_context(context)} {cache}",
            )
        )
    titles = (
        "NAME",
        "STATE",
        "CTX",
        "CACHE",
        *(("UPTIME",) if not notice else ()),
        "LAST",
        "MODEL",
        "TITLE",
        "HARNESS",
        "WORKSPACE",
    )
    table = _table(
        titles,
        rows,
        fallback_ids=tuple(daemon.session_id for daemon in items if not daemon.label),
    )
    table = dataclasses.replace(table, daemon_rows=tuple(daemon for _, daemon in ordered))
    if has_thresholds:
        # The full width reserves room for a future reading, but an all-unknown usage column can fit as just CTX/—.
        marked_width = usage_width + int(any(daemon.saved_context for daemon in items))
        minimum = marked_width if any(head for head, _, _ in contexts) else len("CTX")
        table = dataclasses.replace(table, ctx_usage_width=minimum)
    if notice and data.offline_cut and not data.offline_legacy_limited:
        # A row of words, not a session: it cannot be marked or acted on, and no search keeps it.
        cut = ListItem(None, "\u2026", f"only the newest {OFFLINE_LIMIT} stored sessions were looked at", disabled=True)
        table = dataclasses.replace(
            table,
            items=[*table.items, cut],
            finds=(*table.finds, ""),
            cells=(*table.cells, ()),
            states=(*table.states, ""),
            daemon_rows=(*table.daemon_rows, None),
        )
    return table


def _no_table(data: HubData) -> Table:
    """The picture has no rows: it is drawn by the page."""
    return Table([])


#: What each tab lists, in the order :data:`TABS` names them.
_TABLES: tuple[Callable[[HubData], Table], ...] = (
    _no_table,
    _session_table,
    _daemon_table,
    _children_table,
    _history_table,
)


def _tokens_text(sent: int | None, made: int | None) -> str:
    """Say the tokens a daemon sent and generated, showing only the side the record knows."""
    parts = []
    if sent is not None:
        parts.append(f"{compact_tokens(sent)} in")
    if made is not None:
        parts.append(f"{compact_tokens(made)} out")
    return " \u00b7 ".join(parts) if parts else NEVER


def _speed_text(rate: float | None) -> str:
    """Say the daemon's output rate the way the turn-stats row does; below one token a second it says nothing."""
    if rate is None or rate < 1:
        return NEVER
    return f"{rate:.1f} tok/s" if rate < 10 else f"{rate:.0f} tok/s"


def _requests_text(requests: int | None) -> str:
    """Say how many model calls the daemon has made, a reported zero included, or the missing-value mark."""
    return f"{requests:,}" if requests is not None else NEVER


_DETAIL_GROUPS = (
    (
        "Identity",
        (
            ("NAME", "Name"),
            ("TITLE", "Title"),
            ("WORKSPACE", "Workspace"),
            ("ID", "Session ID"),
            # Only a daemon record reports the permission it was started at; a session and a stored conversation have
            # no such line, because neither the broker nor the stored history says one.
            ("PERMISSION", "Permission"),
            ("ROLE", "Role"),
            ("EXTERNAL_LINKS", "External IM"),
        ),
    ),
    ("Activity", (("STATE", "State"), ("UPTIME", "Uptime"), ("LAST", "Last active"))),
    (
        "Model & usage",
        (
            ("MODEL", "Model"),
            ("EFFORT", "Effort"),
            ("PENDING", "Pending change"),
            ("HARNESS", "Harness"),
            ("CTX", "Context"),
            ("CTX_SOURCE", "Context source"),
            ("AUTO_COMPACT", "Auto-compact at"),
            ("CACHE", "Cache"),
            ("CACHE_COVERAGE", "Cache coverage"),
            # Only a daemon record carries token totals, speed and call count; a session and a stored conversation
            # have no such line, and a record written before these fields were kept shows the missing-value mark.
            ("TOKENS", "Tokens"),
            ("SPEED", "Speed"),
            ("REQUESTS", "Model calls"),
        ),
    ),
)


_CACHE_DEFINITION = (
    "Cache-read tokens \u00f7 total input tokens. Native rows use the status line's selected branch; "
    "external rows use vendor measurements only. \u2014 means the ratio is unavailable."
)


def _pending_change(daemon: Daemon) -> str:
    """Return a short summary of any queued model/effort request or request failure on ``daemon``."""
    parts: list[str] = []
    if daemon.requested_model and daemon.requested_model != daemon.model:
        parts.append(f"model \u2192 {daemon.requested_model}")
    if daemon.requested_effort and daemon.requested_effort != daemon.effort:
        parts.append(f"effort \u2192 {daemon.requested_effort}")
    if daemon.requested_error:
        parts.append(f"error: {daemon.requested_error}")
    return " \u00b7 ".join(parts)


def _row_details_page(tab: str, fields: Mapping[str, str]) -> DetailPage:
    """Build the grouped key-value detail page for one Hub row or graph node."""
    sections = [
        (title, [(label, fields[key]) for key, label in group if key in fields]) for title, group in _DETAIL_GROUPS
    ]
    return DetailPage(sections, title=f"{tab} \u00b7 Row details", note=_CACHE_DEFINITION)


class HubPage(ListPage):
    """Keep the mark and action keys for each tab."""

    opaque = True

    def __init__(
        self,
        data: HubData,
        *,
        on_close: Callable[[], None],
        on_stop: Callable[[str], None] | None = None,
        on_start: Callable[[str], None] | None = None,
        on_restart: Callable[[str], None] | None = None,
        on_delete: Callable[[str], None] | None = None,
        on_edit: Callable[[Daemon], None] | None = None,
        on_refresh: Callable[[], None] | None = None,
        on_history: Callable[[], None] | None = None,
        history_workspace: str = "",
        read_history: HistoryReader | None = None,
        create_history_viewer: HistoryViewerFactory | None = None,
    ) -> None:
        """Start on the graph, with the first row of each list marked and no node selected."""
        self.data = data
        self.tab = GRAPH
        #: Where the mark was on each tab, by place: what a tab is put back where it was with when the row it was on
        #: is gone (see :attr:`marked`, which is tried first).
        self.marks = [0] * len(TABS)
        #: Exact source under the mark: workspace, harness and session ID for stored rows; the roster key otherwise.
        self.marked: list[str | tuple[str, str, str] | None] = [None] * len(TABS)
        #: What was typed after ``/`` on each tab, and whether the reader is still typing it (on the tab in front).
        self.queries = [""] * len(TABS)
        self._columns = [0] * len(TABS)
        self.searching = False
        #: The node whose lines are kept bright, by key; ``None`` shows every line as it is.
        self.selected: str | None = None
        #: Set when the page is closed: a task that finishes after that writes on a page nobody sees, and wakes nothing.
        self.closed = False
        self.on_stop = on_stop
        self.on_start = on_start
        self.on_restart = on_restart
        self.on_delete = on_delete
        self.on_edit = on_edit
        #: The daemon row a first ``d`` asked about — its workspace and session ID, because two workspaces may use the
        #: same ID: deleting takes its conversation too, so a second ``d`` on the same row, with no other key between,
        #: is what deletes. Any other key forgets it.
        self._delete_asked: tuple[str, str] | None = None
        self.on_refresh = on_refresh
        #: Called once, when the History tab is first shown, to read the stored rows' branch counters after the first
        #: paint instead of holding the Graph tab's opening on them.
        self.on_history = on_history
        #: Whether the History tab has been shown and asked for its rows' branch counters.
        self.history_requested = False
        self._history_workspace = history_workspace
        self._read_history = read_history
        self._create_history_viewer = create_history_viewer
        self._external_history: HistoryViewer | None = None
        self._picture = Picture()
        self._picture_key: _PictureKey | None = None
        #: A layout running on a worker thread for the graph tab, with the key it was started for.
        self._layout_task: asyncio.Task[Picture] | None = None
        self._layout_task_key: _PictureKey | None = None
        #: The graph key the last draw asked for, so a worker that finishes for an old size or graph is dropped.
        self._picture_wanted: _PictureKey | None = None
        #: How many accepted readings the page has taken, so a late History read does not overwrite a newer one.
        self._reading_version = 0
        #: The table of the tab in front: its titles are drawn over the list, its widths line them up with the cells.
        self.table = _TABLES[GRAPH](data)
        self._table_view: _TableView | None = None
        self._selected_overflow_cache: tuple[_TableView, int, list[tuple[str, str]]] | None = None
        self._tab_items_cache: tuple[HubData, tuple[TabItem, ...]] | None = None
        self._prebuilt_tick: tuple[HubData, int, Table, Table] | None = None
        self._reading_at = (bool(data.read_at), data.read_at or data.now)
        #: How many rows the tab in front has before a search keeps some of them, for "3 of 59".
        self.total = 0
        super().__init__(
            self.table.items,
            title="Hub",
            subtitle=data.note or None,
            footer=self._footer(),
            on_cancel=on_close,
            visible_rows=None,
        )

    def on_mount(self) -> None:
        """Advance turn clocks once a second without rereading the broker or spending animation frames."""
        self._timer: asyncio.TimerHandle | None = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # synchronous rendering harnesses have no event loop

        def tick() -> None:
            if self.closed:
                return
            fresh = dataclasses.replace(self.data, now=time.time())
            self._hold_mark()
            rebuilt = self._tick_table(fresh)
            self.data = fresh
            if rebuilt is not None:
                whole, table = rebuilt
                self._prebuilt_tick = (fresh, self.tab, whole, table)
                self._show(self.tab)
            self._timer = loop.call_later(1, tick)

        self._timer = loop.call_later(1, tick)

    def _tick_table(self, fresh: HubData) -> tuple[Table, Table] | None:
        """Build the refreshed table once for a 1s clock tick; return ``None`` if nothing visible changed."""
        if self.tab == GRAPH:
            return None
        whole = _TABLES[self.tab](fresh)
        room = max(0, self.list.rect.width - self.list.MARKER_WIDTH)
        table = whole.filtered(self.queries[self.tab], name_width=whole.name_layout(room)[0] if room else None)
        if table.cells != self.table.cells or table.widths != self.table.widths or table.states != self.table.states:
            return whole, table
        return None

    def _tick_changed(self, fresh: HubData) -> bool:
        """Return whether moving the clock to ``fresh.now`` would change what the tab in front shows."""
        return self._tick_table(fresh) is not None

    def on_unmount(self) -> None:
        """Stop the page's clock when it leaves the screen."""
        timer = getattr(self, "_timer", None)
        if timer is not None:
            timer.cancel()
        layout = getattr(self, "_layout_task", None)
        if layout is not None and not layout.done():
            layout.cancel()
        self.closed = True
        if self._external_history is not None:
            self._external_history.close()

    # -- what the reader sees ---------------------------------------------------------------------------
    def _footer(self) -> str:
        """Return the keys this tab takes: for the graph, the arrows; for a table, what it does now (typing a search,
        a filter held, or neither)."""
        if self.tab == GRAPH:
            leave = "esc deselect" if self.selected is not None else "esc close"
            return (
                f"{'arrows move between nodes' if self.selected is not None else 'up/down select a node'} {SEPARATOR} "
                f"{'tab/shift-tab' if self.selected is not None else 'tab/shift-tab or ←/→'} switch tabs {SEPARATOR} "
                f"r refresh {SEPARATOR} {leave}"
            )
        if self.searching:
            return f"type to search {SEPARATOR} enter keep the filter {SEPARATOR} esc clear it"
        filtered = bool(self.queries[self.tab])
        common = (
            f"tab/shift-tab or ←/→ switch tabs {SEPARATOR} / search {SEPARATOR} r refresh {SEPARATOR} "
            f"{'esc clear the filter' if filtered else 'esc close'}"
        )
        history = f"h history {SEPARATOR} " if self._read_history is not None else ""
        edit = f"e edit {SEPARATOR} " if self.on_edit is not None else ""
        if self.tab in DAEMON_TABS:
            return f"{history}{edit}enter start {SEPARATOR} t restart {SEPARATOR} s stop {SEPARATOR} d delete {SEPARATOR} {common}"
        if self.tab == HISTORY:
            return f"{history}enter resume it in a daemon {SEPARATOR} {common}"
        return common

    def layout(self, rect: Rect) -> None:
        """Lay the list under the column titles and their subtle rule."""
        super().layout(rect)
        self.list.layout(Rect(rect.x + 2, rect.y + 5, max(0, rect.width - 4), max(0, rect.height - 6)))
        if self._external_history is not None:
            self._external_history.layout(rect)

    @property
    def children(self) -> tuple[Widget, ...]:
        if self._external_history is not None:
            return (self._external_history,)
        return (self.list,)

    def _tab_items(self) -> tuple[TabItem, ...]:
        cached = self._tab_items_cache
        if cached is not None and cached[0] is self.data:
            return cached[1]
        children = sum(1 for d in self.data.daemons if self.data.me_id and d.parent_session_id == self.data.me_id)
        items = (
            TabItem("Graph"),
            TabItem("Sessions", len(self.data.peers)),
            TabItem("Daemons", len(self.data.daemons)),
            TabItem("Subdaemons", children),
            TabItem("History", len(self.data.stored)),
        )
        self._tab_items_cache = (self.data, items)
        return items

    def _working_badge(self, theme: Theme) -> tuple[Span, ...]:
        working = sum(1 for peer in self.data.peers if peer.status == "working")
        if not working:
            working = sum(1 for daemon in self.data.daemons if daemon.status == "working")
        if not working:
            return ()
        fill = theme.surface_alt
        return (
            Span(f"{hub_graph.glyph('working')} ", Style(foreground=theme.accent_bright, background=fill, bold=True)),
            Span(f"{working} working", Style(foreground=theme.text, background=fill, bold=True)),
        )

    def _footer_candidates(self, *, compact_tabs: bool, view: _TableView | None) -> list[list[KeyHint]]:
        if self.tab == GRAPH:
            if self.selected is not None:
                found = self._find_graph_target(self.selected)
                edit_hint: list[KeyHint] = (
                    [("e", "edit")]
                    if self.on_edit is not None
                    and found is not None
                    and found[0] != HISTORY
                    and isinstance(found[1], Daemon)
                    else []
                )
                return [
                    [
                        ("i", "details"),
                        *edit_hint,
                        ("Enter", "open"),
                        ("\u2190\u2191\u2193\u2192", "move"),
                        ("Tab", "tabs"),
                        ("r", "refresh"),
                        ("Esc", "deselect"),
                    ],
                    [("i", "details"), *edit_hint, ("Enter", "open"), ("Tab", "tabs"), ("Esc", "deselect")],
                    [("i", ""), ("Enter", ""), ("Tab", ""), ("Esc", "")],
                ]
            return [
                [
                    ("\u2191\u2193", "select node"),
                    ("Tab/\u2190\u2192", "tabs"),
                    ("r", "refresh"),
                    ("Esc", "close"),
                ],
                [("\u2191\u2193", "select"), ("Tab", "tabs"), ("r", "refresh"), ("Esc", "close")],
                [("Tab", "tabs"), ("Esc", "close")],
            ]
        if self.searching:
            return [
                [("type", "filter"), ("Enter", "keep"), ("Esc", "clear")],
                [("Enter", "keep"), ("Esc", "clear")],
            ]
        has_row = self.list.current is not None and not self.list.current.disabled
        filtered = bool(self.queries[self.tab])
        esc = ("Esc", "clear" if filtered else "close")
        cols: list[KeyHint] = []
        if view is not None:
            total = len(self.table.widths)
            if view.first or view.last < total:
                cols = [("[/]", f"cols {view.first + 1}\u2013{view.last}/{total}")]
        details: list[KeyHint] = [("i", "details")] if has_row else []
        history: list[KeyHint] = [("h", "history")] if self._read_history is not None and has_row else []
        tabs_hint: KeyHint = ("Tab", "tabs") if compact_tabs else ("Tab/\u2190\u2192", "tabs")
        if self.tab in DAEMON_TABS:
            edit_hint_tab: list[KeyHint] = [("e", "edit")] if self.on_edit is not None and has_row else []
            actions: list[KeyHint] = [
                *edit_hint_tab,
                ("Enter", "start"),
                ("t", "restart"),
                ("s", "stop"),
                ("d", "delete"),
            ]
            return [
                [*details, *history, *actions, *cols, ("/", "search"), ("r", "refresh"), tabs_hint, esc],
                [*details, *actions, *cols, ("/", "search"), ("Tab", "tabs"), esc],
                [
                    *details,
                    *edit_hint_tab,
                    ("Enter", "start"),
                    ("s", "stop"),
                    ("d", "del"),
                    *cols,
                    ("Tab", "tabs"),
                    esc,
                ],
                [*details, *cols, ("Tab", "tabs"), esc],
                [*details, *cols, ("Tab", ""), ("Esc", "")],
                [*details, *cols, ("Esc", "")],
                [*details, ("Tab", "tabs"), esc],
            ]
        if self.tab == HISTORY:
            return [
                [*details, *history, ("Enter", "resume"), *cols, ("/", "search"), ("r", "refresh"), tabs_hint, esc],
                [*details, ("Enter", "resume"), *cols, ("/", "search"), ("Tab", "tabs"), esc],
                [*details, ("Enter", "resume"), *cols, ("Tab", "tabs"), esc],
                [*details, *cols, ("Tab", ""), ("Esc", "")],
                [*details, ("Tab", "tabs"), esc],
            ]
        return [
            [*details, *cols, ("/", "search"), ("r", "refresh"), tabs_hint, esc],
            [*details, *cols, ("/", "search"), ("Tab", "tabs"), esc],
            [*details, *cols, ("Tab", ""), ("Esc", "")],
            [*details, ("Tab", "tabs"), esc],
        ]

    def render(self, canvas: Canvas) -> None:
        """Fill the page, then draw the header, tabs, body, and responsive key footer."""
        if self.rect.empty:
            return
        theme = self.theme
        if self._external_history is not None:
            self._external_history.render(canvas)
            return
        canvas.fill(self.rect.x, self.rect.y, self.rect.width, self.rect.height, Style(background=theme.surface_alt))
        hint = Style(foreground=theme.muted, background=theme.surface_alt)
        x, y = self.rect.x + 2, self.rect.y + 1
        room = max(0, self.rect.width - 4)
        who = self._who(room)
        who_width = 0
        if who and self.rect.height > 1:
            who_width = canvas.draw_text(x, self.rect.y, who, hint, max_width=room)
        if self.rect.height > 1:
            stamp = self._stamp(max(0, room - who_width))
            if stamp:
                canvas.draw_text(self.rect.right - 2 - display_width(stamp), self.rect.y, stamp, hint)
        full_tabs = False
        if self.rect.height > 2:
            full_tabs = draw_tab_bar(
                canvas,
                theme,
                x,
                y,
                room,
                title="Hub",
                tabs=self._tab_items(),
                active=self.tab,
                right_spans=self._working_badge(theme),
            )
        view: _TableView | None = None
        if self.tab == GRAPH:
            if self.rect.height > 3:
                self._draw_graph(canvas, hint, room)
        else:
            view = self._column_view()
            inspector_h = self._sync_list_height(view)
            if self.rect.height > 3:
                self._draw_search_and_note(canvas, theme, room)
            if self.list.rect.height > 0:
                if view.items and self.table.titles:
                    overflow_on_rule = self._draw_titles(canvas, theme, view)
                    self._draw_header_rule(canvas, theme, x, self.rect.y + 4, room, overflow_on_rule)
                    self.list.render_rows(canvas, view.items, column=view.name)
                    if inspector_h > 0:
                        self._render_inspector(
                            canvas, theme, view, x, self.rect.bottom - 1 - inspector_h, room, inspector_h
                        )
                elif self.queries[self.tab] and not self.list.items:
                    draw_rule(canvas, theme, x, self.rect.y + 4, room)
                    canvas.draw_text(
                        self.rect.x + 4,
                        self.list.rect.y,
                        truncate(f"nothing matches \u201c{self.queries[self.tab]}\u201d", max(0, room - 2)),
                        hint,
                    )
                elif not view.items and self.tab in _EMPTY_TAB_MESSAGES:
                    draw_rule(canvas, theme, x, self.rect.y + 4, room)
                    canvas.draw_text(
                        self.rect.x + 4,
                        self.list.rect.y,
                        truncate(_EMPTY_TAB_MESSAGES[self.tab], max(0, room - 2)),
                        hint,
                    )
        draw_key_footer(
            canvas,
            theme,
            x,
            self.rect.bottom - 1,
            room,
            self._footer_candidates(compact_tabs=not full_tabs, view=view),
        )

    def _draw_search_and_note(self, canvas: Canvas, theme: Theme, room: int) -> None:
        """Draw the one row under the tabs of a table: the search (what is typed, and how many rows it keeps) and the
        note of the last action after it, or the note alone when there is no search.

        The row has to hold what the reader is typing, so that comes first and is never what gets cut: a query too
        long for the row loses its head and keeps its tail and the cursor, then the count is kept, and the note gets
        what is left, with an ellipsis where it is cut.
        """
        query, x, y = self.queries[self.tab], self.rect.x + 2, self.rect.y + 2
        notice = Style(foreground=theme.accent_bright, background=theme.surface_alt, bold=True)
        quiet = Style(foreground=theme.muted, background=theme.surface_alt)
        used = 0
        if self.searching or query:
            kept = sum(1 for item in self.list.items if not item.disabled)
            count = f"  {kept} of {self.total}"
            keep_count = room - display_width(count) >= 8  # a row too narrow for both gives the query all of it
            typed = _tail(
                query + ("\u258f" if self.searching else ""), room - 2 - (display_width(count) if keep_count else 0)
            )
            prompt = f"/ {typed}"
            canvas.draw_text(x, y, prompt, notice, max_width=room)
            used = display_width(prompt)
            if keep_count:
                canvas.draw_text(x + used, y, count, quiet, max_width=room - used)
                used += display_width(count)
            used += 3  # air between the search and the note
        left = room - used
        note = self.subtitle
        if not note and self.tab == HISTORY and self.data.offline_legacy_limited:
            note = "legacy history lookup limit reached; some sessions were not checked"
        if note and left >= 6:
            canvas.draw_text(x + used, y, truncate(note, left), notice, max_width=left)

    def _column_view(self) -> _TableView:
        """Reuse the geometry and paint-only rows until the table, width, or offset changes."""
        table, width, offset = self.table, self.list.rect.width, self._columns[self.tab]
        view = self._table_view
        if view is not None and view.table is table and view.width == width and view.offset == offset:
            return view
        widths = table.minimum_widths
        room = max(0, width - self.list.MARKER_WIDTH)
        name, fits = table.name_layout(room)
        if fits and table.fits(room, hints=True):
            widths = table.widths  # every column and every hint has room
        first, last = 0, len(widths)
        detail = max(0, room - name - self.list.COLUMN_GAP)
        items = table.items
        if widths and not fits:
            first = min(offset, len(widths) - 1)
            last = first + 1
            used = widths[first]
            while last < len(widths) and used + COLUMN_GAP + widths[last] <= detail:
                used += COLUMN_GAP + widths[last]
                last += 1
            # When widened after scrolling right, pull earlier columns back into view rather than leaving blank void.
            if first > 0 and last == len(widths):
                while first > 0 and used + COLUMN_GAP + widths[first - 1] <= detail:
                    first -= 1
                    used += COLUMN_GAP + widths[first]
            # Fill trailing blank room when the next column is flexible prose/path (TITLE or WORKSPACE).
            if last < len(widths):
                next_title = table.titles[last + 1]
                if next_title in ("TITLE", "WORKSPACE"):
                    hidden_after = len(widths) - (last + 1)
                    overflow_w = display_width(f" \u25b8 +{hidden_after}") if hidden_after > 0 else 0
                    avail = detail - used - COLUMN_GAP
                    min_flex = max(
                        _MIN_FLEX_TITLE if next_title == "TITLE" else _MIN_FLEX_WORKSPACE,
                        display_width(next_title) + overflow_w,
                    )
                    if avail >= min_flex:
                        full_widths = table.full_widths or table.widths
                        # Share excess trailing flex room above a comfortable floor with CTX's optional compaction hint.
                        flex_budget = avail
                        if table.ctx_usage_width:
                            ctx_idx = table.titles.index("CTX") - 1
                            floor = 20 if next_title == "TITLE" else 18
                            if first <= ctx_idx < last:
                                ctx_need = max(0, table.widths[ctx_idx] - widths[ctx_idx])
                                if ctx_need > 0 and avail > floor:
                                    flex_budget = max(floor, avail - ctx_need)
                        flex_w = min(full_widths[last], flex_budget)
                        widths = (*widths[:last], flex_w, *widths[last + 1 :])
                        last += 1
        if table.ctx_usage_width:
            widths = _grown_into_spare(widths, table, "CTX", first, last, detail)
        if widths:
            hidden_right = len(widths) - last
            overflow_w = display_width(f" \u25b8 +{hidden_right}") if hidden_right > 0 else 0
            # Left-aligned TITLE (header width 5) leaves room for ▸ +N on the header row without reserving trailing cells.
            last_title = table.titles[last] if last > first else ""
            reserve_right = (
                0
                if hidden_right > 0
                and last_title == "TITLE"
                and widths[last - 1] >= display_width(last_title) + overflow_w
                else overflow_w
            )
            all_visible = first == 0 and last == len(widths)
            widths = _expand_widths(
                widths,
                table,
                first,
                last,
                detail,
                fill_remaining=all_visible and fits,
                reserve_right=reserve_right,
            )
            items = self._project_rows(first, last, name, detail, _short_ids(table.fallback_ids, name), widths)
        view = _TableView(table, width, offset, first, last, name, detail, widths, items)
        view = dataclasses.replace(view, has_overflow=self._compute_view_has_overflow(view))
        self._table_view = view
        self._selected_overflow_cache = None
        return view

    def _move_columns(self, direction: int) -> None:
        view = self._column_view()
        if view.room <= 3:
            return
        if direction < 0 and view.first:
            self._columns[self.tab] = view.first - 1
        elif direction > 0 and view.last < len(self.table.widths):
            self._columns[self.tab] = view.first + 1
        self._repaint()

    def _project_rows(
        self, first: int, last: int, name: int, room: int, short: dict[str, str], widths: tuple[int, ...]
    ) -> list[ListItem]:
        projected = []
        visible_titles = tuple(self.table.titles[index + 1] for index in range(first, last))
        for item, cells, state in zip(self.table.items, self.table.cells, self.table.states, strict=True):
            label = truncate(short.get(str(item.value), item.label), name)
            if item.disabled:
                projected.append(dataclasses.replace(item, label=label))
                continue
            pieces = self._column_pieces(cells, first, last, room, widths) if room > 3 else ()

            cached_theme: list[Theme | None] = [None]
            cached_painted: list[tuple[tuple[str, str | None], ...]] = [()]

            def parts(
                theme: Theme,
                pieces: tuple[str, ...] = pieces,
                state: str = state,
                titles: tuple[str, ...] = visible_titles,
                _ct: list[Theme | None] = cached_theme,
                _cp: list[tuple[tuple[str, str | None], ...]] = cached_painted,
            ) -> tuple[tuple[str, str | None], ...]:
                if _ct[0] is theme:
                    return _cp[0]
                painted: list[tuple[str, str | None]] = []
                state_colours = hub_graph.colours(theme)
                for piece, col_title in zip(pieces, titles, strict=True):
                    if col_title == "STATE":
                        painted.append((piece, state_colours[state]))
                    elif col_title == "CTX":
                        if "\u2192" in piece or _COMPACTION_HINT in piece:
                            usage, mark, limit = _context_parts(piece)
                            painted.extend(
                                (
                                    (usage, context_colour(theme, _parse_percent(usage))),
                                    (mark + limit, theme.accent_bright),
                                )
                            )
                        else:
                            painted.append((piece, context_colour(theme, _parse_percent(piece))))
                    elif col_title == "CACHE":
                        painted.append((piece, cache_colour(theme, _parse_rate(piece))))
                    elif col_title == "MODEL":
                        model, mark, effort = _model_parts(piece)
                        if mark:
                            painted.extend(((model, theme.text), (mark + effort, theme.subtle)))
                        else:
                            painted.append((piece, theme.muted if piece.strip() == NEVER else theme.text))
                    elif col_title == "TITLE":
                        painted.append((piece, theme.text))
                    else:
                        painted.append((piece, theme.subtle if piece.strip() != NEVER else theme.muted))
                frozen = tuple(painted)
                _ct[0] = theme
                _cp[0] = frozen
                return frozen

            projected.append(dataclasses.replace(item, label=label, description="".join(pieces), parts=parts))
        return projected

    def _column_pieces(
        self, cells: tuple[str, ...], first: int, last: int, room: int, widths: tuple[int, ...]
    ) -> tuple[str, ...]:
        pieces = []
        for index in range(first, last):
            cell = cells[index]
            budget = min(widths[index], room) if first == last - 1 else widths[index]
            title = self.table.titles[index + 1]
            if title == "CTX" and display_width(cell) > budget:
                cell = _fitted_context(cell, budget)
            elif title == "MODEL" and display_width(cell) > budget:
                cell = _fitted_model(cell, budget)
            elif title == "WORKSPACE" and display_width(cell) > budget:
                cell = _fitted_workspace(cell, budget)
            aligned = _align(title, cell, budget)
            if index == last - 1:
                pieces.append(aligned)
            else:
                pieces.append(aligned + " " * COLUMN_GAP)
        return tuple(pieces)

    def _title_pieces(self, view: _TableView) -> tuple[str, ...]:
        """Align each visible column title to match its cells (right for numbers/ages, left for text)."""
        titles = view.table.titles
        pieces = []
        for index in range(view.first, view.last):
            title = titles[index + 1]
            budget = min(view.widths[index], view.room) if view.first == view.last - 1 else view.widths[index]
            piece = _align(title, title, budget)
            pieces.append(piece if index == view.last - 1 else piece + " " * COLUMN_GAP)
        return tuple(pieces)

    def _draw_titles(self, canvas: Canvas, theme: Theme, view: _TableView) -> str:
        """Draw aligned column titles and horizontal overflow indicators.

        Returns any right-side overflow badge that did not fit on the header row so the rule row can host it.
        """
        style = Style(foreground=theme.subtle, background=theme.surface_alt, bold=True)
        accent = Style(foreground=theme.accent, background=theme.surface_alt, bold=True)
        x, y = self.list.rect.x + self.list.MARKER_WIDTH, self.rect.y + 3
        name_room = max(0, min(view.name, self.list.rect.right - x))
        titles = view.table.titles
        canvas.draw_text(x, y, _align(titles[0], titles[0], view.name), style, max_width=name_room)
        overflow_fallback = ""
        if view.room > 3:
            detail_x = x + view.name + self.list.COLUMN_GAP
            pieces = self._title_pieces(view)
            rendered = "".join(pieces)
            total_cols = len(view.table.widths)
            hidden_right = total_cols - view.last
            overflow_right = f" \u25b8 +{hidden_right}" if hidden_right > 0 else ""
            right_w = display_width(overflow_right)
            left_mark = "\u25c2 " if view.first > 0 else ""
            if left_mark and detail_x >= 2:
                canvas.draw_text(detail_x - 2, y, left_mark, accent, max_width=2)
            canvas.draw_text(detail_x, y, rendered, style, max_width=view.room)
            if overflow_right:
                if display_width(rendered.rstrip()) + right_w <= view.room:
                    canvas.draw_text(detail_x + view.room - right_w, y, overflow_right, accent, max_width=right_w)
                else:
                    overflow_fallback = overflow_right
        return overflow_fallback

    def _draw_header_rule(self, canvas: Canvas, theme: Theme, x: int, y: int, room: int, overflow_badge: str) -> None:
        """Draw the subtle header rule, hosting any overflow badge that could not fit on the title row."""
        if overflow_badge:
            badge_w = display_width(overflow_badge)
            if badge_w + 4 <= room:
                draw_rule(canvas, theme, x, y, room - badge_w)
                accent = Style(foreground=theme.accent, background=theme.surface_alt, bold=True)
                canvas.draw_text(x + room - badge_w, y, overflow_badge, accent, max_width=badge_w)
                return
        draw_rule(canvas, theme, x, y, room)

    @staticmethod
    def _column_budget(view: _TableView, index: int) -> int:
        """Return the visible width a column gets, with the last one clipped to the remaining detail room."""
        return min(view.widths[index], view.room) if view.first == view.last - 1 else view.widths[index]

    @staticmethod
    def _cell_truncated(title: str, raw: str, budget: int) -> bool:
        """Return whether drawing ``raw`` in a column of ``budget`` cells would drop information."""
        if title == "CTX":
            clean_ctx = _unpad_context(raw)
            if display_width(clean_ctx) <= budget:
                return False
            fitted = _fitted_context(raw, budget)
            _, mark, limit = _context_parts(raw)
            return bool(mark and limit not in fitted) or display_width(fitted) > budget
        return display_width(raw) > budget

    def _compute_view_has_overflow(self, view: _TableView) -> bool:
        """Compute once per table/width whether any column is scrolled off-screen or any cell overflows."""
        table = view.table
        if not table.widths or not view.items:
            return False
        if view.first > 0 or view.last < len(table.widths):
            return True
        full_widths = table.full_widths or table.widths
        if view.name >= table.full_name_width and all(
            full_widths[index] <= self._column_budget(view, index) for index in range(view.first, view.last)
        ):
            return False
        short = _short_ids(table.fallback_ids, view.name)
        titles = table.titles
        for item, cells in zip(table.items, table.cells, strict=True):
            if item.disabled or not cells:
                continue
            if display_width(short.get(str(item.value), item.label)) > view.name:
                return True
            for index in range(view.first, view.last):
                if index >= len(cells):
                    continue
                if self._cell_truncated(titles[index + 1], cells[index], self._column_budget(view, index)):
                    return True
        return False

    def _view_has_overflow(self, view: _TableView) -> bool:
        """Return cached overflow state for ``view`` (computed once per layout change)."""
        return view.has_overflow

    _MIN_INSPECTOR_WIDTH = 8

    def _sync_list_height(self, view: _TableView) -> int:
        """Reserve a steady bottom inspector strip when columns are hidden or truncated and height permits."""
        body_h = max(0, self.rect.height - 6)
        room = max(0, self.rect.width - 4)
        inspector_h = 0
        if (
            self.rect.height >= 14
            and room >= self._MIN_INSPECTOR_WIDTH
            and self._view_has_overflow(view)
            and self._selected_overflow_fields(view)
        ):
            desired = 5 if self.rect.height >= 34 else (4 if self.rect.height >= 22 else 3)
            inspector_h = min(desired, max(0, body_h - 5))
        target_list_h = max(0, body_h - inspector_h)
        if self.list.rect.height != target_list_h:
            self.list.layout(Rect(self.list.rect.x, self.list.rect.y, self.list.rect.width, target_list_h))
        return inspector_h

    def _selected_overflow_fields(self, view: _TableView) -> list[tuple[str, str]]:
        """Return ``(label, full_value)`` pairs for hidden or truncated fields of the currently marked row."""
        idx = self.list.selected
        cached = self._selected_overflow_cache
        if cached is not None and cached[0] is view and cached[1] == idx:
            return cached[2]
        if not (0 <= idx < len(self.table.items)) or self.table.items[idx].disabled:
            return []
        if idx >= len(self.table.cells) or not self.table.cells[idx]:
            return []
        item = self.table.items[idx]
        row_cells = self.table.cells[idx]
        visible = set(range(view.first, view.last))

        def _is_truncated(col_idx: int, title: str, raw: str) -> bool:
            if col_idx not in visible:
                return False
            return self._cell_truncated(title, raw, self._column_budget(view, col_idx))

        labels = {
            "STATE": "State",
            "CTX": "Ctx",
            "CACHE": "Cache",
            "UPTIME": "Uptime",
            "LAST": "Last",
            "MODEL": "Model",
            "TITLE": "Title",
            "HARNESS": "Harness",
            "WORKSPACE": "Path",
        }
        priority: list[tuple[str, str]] = []
        secondary: list[tuple[str, str]] = []
        if display_width(item.label) > view.name:
            priority.append(("Name", item.label))
        for col_idx, title in enumerate(self.table.titles[1:]):
            raw = row_cells[col_idx]
            clean = _unpad_context(raw) if title == "CTX" else raw
            hidden = col_idx not in visible
            clipped = _is_truncated(col_idx, title, raw)
            if not hidden and not clipped:
                continue
            label = labels.get(title, title.title())
            if title in ("TITLE", "WORKSPACE", "MODEL"):
                if clean and clean != NEVER:
                    priority.append((label, clean))
            elif clean and clean != NEVER:
                secondary.append((label, clean))
            else:
                secondary.append((label, clean or NEVER))
        result = priority + secondary
        if not result:
            # Selected row has short fields even though another row overflowed: show full identity cleanly.
            by_title = dict(zip(self.table.titles[1:], row_cells, strict=True))
            result.append(("Name", item.label))
            if title_val := by_title.get("TITLE"):
                result.append(("Title", title_val))
            if ws_val := by_title.get("WORKSPACE"):
                result.append(("Path", ws_val))
        self._selected_overflow_cache = (view, idx, result)
        return result

    def _render_inspector(
        self,
        canvas: Canvas,
        theme: Theme,
        view: _TableView,
        x: int,
        top: int,
        room: int,
        height: int,
    ) -> None:
        """Render the bottom selected-row inspector showing hidden/truncated fields wrapped across full width."""
        if height < 2 or room < self._MIN_INSPECTOR_WIDTH:
            return
        bg = theme.surface_alt
        muted = Style(foreground=theme.muted, background=bg)
        label_style = Style(foreground=theme.subtle, background=bg, bold=True)
        value_style = Style(foreground=theme.text, background=bg)
        fields = self._selected_overflow_fields(view)
        if not fields:
            return
        header = " Selected "
        header_w = display_width(header)
        draw_rule(canvas, theme, x, top, room)
        if header_w + 4 <= room:
            canvas.draw_text(x + 1, top, header, muted, max_width=header_w)
        hint_badge = " i details "
        hint_w = display_width(hint_badge)
        if header_w + hint_w + 8 <= room:
            canvas.draw_text(x + room - hint_w - 1, top, hint_badge, muted, max_width=hint_w)

        max_rows = height - 1
        # Pack short scalar fields onto shared lines, and wrap long prose/path fields cleanly across rows.
        lines: list[list[tuple[str, Style]]] = []
        packed: list[tuple[str, str]] = []

        def flush_packed() -> None:
            if not packed:
                return
            row_spans: list[tuple[str, Style]] = []
            used = 0
            sep = "  \u00b7  "
            sep_w = display_width(sep)
            for lbl, val in packed:
                chunk_w = display_width(lbl) + 1 + display_width(val)
                if row_spans and used + sep_w + chunk_w > room:
                    lines.append(row_spans)
                    row_spans = []
                    used = 0
                if row_spans:
                    row_spans.append((sep, muted))
                    used += sep_w
                row_spans.append((f"{lbl} ", label_style))
                row_spans.append((val, value_style))
                # A value wider than the row is cut by the row renderer, which drops its own ellipsis on a clipped
                # tail so the single tail marker beneath stays the only one.
                used = used + chunk_w if chunk_w <= room else room
            if row_spans:
                lines.append(row_spans)
            packed.clear()

        for lbl, val in fields:
            prefix = f"{lbl} "
            prefix_w = display_width(prefix)
            long_field = lbl in ("Title", "Path", "Name") and prefix_w + display_width(val) > max(24, room // 2)
            if not long_field:
                packed.append((lbl, val))
                continue
            flush_packed()
            first_avail = max(1, room - prefix_w)
            cont_indent = " " * min(prefix_w, max(2, room // 4))
            cont_avail = max(1, room - display_width(cont_indent))
            clean_val = val.strip()
            chunks = wrap_words(clean_val, first_avail)
            if not chunks:
                continue
            lines.append([(prefix, label_style), (chunks[0], value_style)])
            if len(chunks) > 1:
                if cont_avail == first_avail:
                    extra_chunks = chunks[1:]
                else:
                    rest_text = clean_val[len(chunks[0]) :].lstrip() if clean_val.startswith(chunks[0]) else ""
                    extra_chunks = wrap_words(rest_text, cont_avail) if rest_text else chunks[1:]
                for extra in extra_chunks:
                    lines.append([(cont_indent, muted), (extra, value_style)])
        flush_packed()

        clipped_tail = len(lines) > max_rows
        for row_idx, spans in enumerate(lines[:max_rows]):
            ry = top + 1 + row_idx
            cx = x
            cut_row = clipped_tail and row_idx == max_rows - 1
            row_limit = room - 1 if cut_row and room > 2 else room
            for text, st in spans:
                avail = x + row_limit - cx
                if avail <= 0:
                    break
                if display_width(text) <= avail:
                    shown = text
                else:
                    # The tail is marked by the single ellipsis drawn below, so cut without a second one here.
                    shown = truncate(text, avail, ellipsis="") if cut_row else truncate(text, avail)
                cx += canvas.draw_text(cx, ry, shown, st, max_width=avail)
            if cut_row and room > 2:
                canvas.draw_text(min(cx, x + room - 1), ry, "\u2026", muted, max_width=1)

    def _stamp(self, room: int) -> str:
        """Return the fullest account of the last reading that fits in ``room`` columns, or nothing.

        The page is the only side that knows the room, so the data carries the parts and the page picks, longest
        first: the clock, the total and each step by name; without the clock; with the steps shortened to the
        letters of :data:`STEP_LETTERS` (``p0 d3 s1 g19 b0``); the same without the clock; the clock and the total;
        the total alone. The steps are the point of it, so they come before the clock in the narrower forms. Two
        columns are kept clear of the last tab. At 80 columns there is room for only the total.
        """
        data = self.data
        if not data.took and not data.began:
            return ""
        total = f"read {data.took} ms"
        # A reading with no clock has no form that names one.
        clock = f"read {data.began} \u00b7 {data.took} ms" if data.began else total
        forms = [clock, total]
        if data.steps:
            # Every step carries its unit: a bare "daemons 40" reads as a count of daemons, and these are times.
            named = ", ".join(f"{name} {ms} ms" for name, ms in data.steps)
            short = " ".join(f"{STEP_LETTERS.get(name, name[:3])}{ms}" for name, ms in data.steps)
            forms[:0] = [f"{clock} ({named})", f"{total} ({named})", f"{clock} ({short})", f"{total} ({short})"]
        for text in forms:
            if display_width(text) + 2 <= room:
                return text
        return ""

    def _picture_for(self, width: int, height: int) -> Picture | None:
        """Return the laid-out graph for this size, or ``None`` while it is being laid out off the UI loop.

        A picture already laid out for the same nodes, links and size is reused, so opening the page again or a
        refresh that changes nothing routes nothing. A new picture is laid out on a worker thread when the page is
        mounted on a running loop, so the first frame is drawn as a placeholder instead of waiting for the routing;
        without a running loop (the screenshot renderer, a synchronous test) it is laid out on the spot.
        """
        key = (self.data.nodes, self.data.links, width, height)
        self._picture_wanted = key
        if key == self._picture_key:
            return self._picture
        cached = hub_graph.cached_layout(self.data.nodes, self.data.links, width, height)
        if cached is not None:
            self._adopt_picture(key, cached)
            return self._picture
        if self._defer_layout():
            self._start_layout(key, width, height)
            return None
        picture = hub_graph.layout(self.data.nodes, self.data.links, width, height)
        self._adopt_picture(key, picture)
        return self._picture

    def _adopt_picture(self, key: _PictureKey, picture: Picture) -> None:
        """Make ``picture`` the one drawn for ``key``, keeping the selection only while its node is still there."""
        self._picture = picture
        self._picture_key = key
        if self.selected is not None and all(node.key != self.selected for node in picture.nodes):
            self.selected = None
            self.footer = self._footer()  # it says "esc deselect" only while something is selected

    def _defer_layout(self) -> bool:
        """Return whether a new picture can be laid out off the loop the page is drawn on."""
        if self.closed or self.app is None:
            return False
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def _start_layout(self, key: _PictureKey, width: int, height: int) -> None:
        """Lay out ``width`` by ``height`` on a worker thread, once per pending key."""
        if self._layout_task is not None and not self._layout_task.done() and self._layout_task_key == key:
            return
        if self._layout_task is not None and not self._layout_task.done():
            self._layout_task.cancel()
        loop = asyncio.get_running_loop()
        nodes, links = self.data.nodes, self.data.links
        self._layout_task_key = key
        task = loop.create_task(asyncio.to_thread(hub_graph.layout, nodes, links, width, height))
        self._layout_task = task
        task.add_done_callback(partial(self._layout_done, key))

    def _layout_done(self, key: _PictureKey, task: asyncio.Task[Picture]) -> None:
        """Take the picture a worker thread laid out, or drop it when the page or its graph has moved on."""
        current = self._layout_task is task
        if current:
            self._layout_task = None
            self._layout_task_key = None
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logging.getLogger("zettcode.terminal").warning("hub graph layout failed", exc_info=error)
            return
        if self.closed or not current:
            return  # the page is gone, or a newer layout superseded this one and cached its own result
        picture = task.result()
        if key != self._picture_wanted:
            return
        if (self.data.nodes, self.data.links) != (key[0], key[1]):
            self._repaint()
            return
        self._adopt_picture(key, picture)
        self._repaint()

    def _forget_picture(self) -> None:
        """Drop the picture and the selection when nothing is drawn, so no key moves a node that is not there.

        The footer is made again with them: it says ``esc deselect`` only while something is selected, and Escape
        closes the page when nothing is.
        """
        self._picture, self._picture_key, self.selected = Picture(), None, None
        self.footer = self._footer()

    def _who(self, room: int) -> str:
        """Return the reader's own name and title for the top left: ``name \u00b7 title``, each cut to its own width
        (the name 20 columns, the title 40) with an ellipsis, and the whole to the room there is. Whichever is empty
        is left out, and an empty string means there is nothing to say."""
        parts = [
            truncate(text, width)
            for text, width in ((self.data.me_name, ME_NAME_WIDTH), (self.data.me_title, ME_TITLE_WIDTH))
            if text
        ]
        return truncate(" \u00b7 ".join(parts), room) if parts else ""

    def _external_links_for_session(self, session_id: str) -> tuple[ExternalLink, ...]:
        if not session_id:
            return ()
        return tuple(link for link in self.data.external_links if link.bot_session_id == session_id)

    @staticmethod
    def _format_external_links(links: Sequence[ExternalLink]) -> str:
        parts: list[str] = []
        for link in links:
            acct = f" {link.account_name}" if link.account_name else ""
            reply_mode = "send-back" if link.send_back else "send_message"
            parts.append(f"{link.platform_title}{acct} ({link.state}, {reply_mode})")
        return " \u00b7 ".join(parts)

    def _graph_detail_lines(self, room: int) -> tuple[tuple[Span, ...], tuple[Span, ...]]:
        """Build up to two rich detail rows shown beneath the Graph picture."""
        theme = self.theme
        bg = theme.surface_alt
        muted = Style(foreground=theme.muted, background=bg)
        subtle = Style(foreground=theme.subtle, background=bg)
        accent = Style(foreground=theme.accent, background=bg, bold=True)
        warn = Style(foreground=theme.warning, background=bg, bold=True)
        err = Style(foreground=theme.error, background=bg, bold=True)
        text_st = Style(foreground=theme.text, background=bg)

        data = self.data
        selected = self.selected
        if selected is not None:
            if selected.startswith(_IM_NODE_PREFIX):
                binding_id = selected[len(_IM_NODE_PREFIX) :]
                ext = next((item for item in data.external_links if item.binding_id == binding_id), None)
                if ext is not None:
                    state_style = accent if ext.state == "connected" else (err if ext.state == "error" else warn)
                    acct = f" ({ext.account_name})" if ext.account_name else ""
                    reply_mode = "send_back=on" if ext.send_back else "send_message"
                    target_noun = "Session" if ext.target_kind == "session" else "Bot"
                    row1: tuple[Span, ...] = (
                        Span(f"{hub_graph.glyph('external')} {ext.platform_title}{acct}", warn),
                        Span(f" \u2192 {target_noun} {ext.bot_name} {SEPARATOR} ", text_st),
                        Span(ext.state, state_style),
                        Span(
                            f" {SEPARATOR} {ext.dm_policy} {SEPARATOR} {reply_mode} {SEPARATOR} "
                            f"{ext.allowed_count} allowed",
                            subtle,
                        ),
                    )
                    last_txt = _ago(ext.last_inbound_at, data.now) if ext.last_inbound_at > 0 else NEVER
                    detail2 = f"Error: {ext.error}" if ext.error else f"Last inbound: {last_txt} {SEPARATOR} i details"
                    row2: tuple[Span, ...] = (Span(truncate(detail2, room), err if ext.error else muted),)
                    return row1, row2
            found = self._find_graph_target(selected)
            info_parts: list[str] = []
            bound_ext: tuple[ExternalLink, ...] = ()
            if found is not None:
                _, record, _ = found
                if isinstance(record, Daemon):
                    runtime = (
                        "ZettCode"
                        if record.harness == HARNESS_ZETTCODE
                        else external_harness_title(record.harness) or record.harness
                    )
                    info_parts.append(runtime)
                    if record.model:
                        info_parts.append(
                            f"{record.model} {SEPARATOR} {record.effort}" if record.effort else record.model
                        )
                    ctx = context_size(*(record.saved_context or (record.context_tokens, record.context_window)))
                    if ctx:
                        info_parts.append(f"ctx {ctx}")
                    if record.workspace:
                        info_parts.append(record.workspace)
                    bound_ext = self._external_links_for_session(record.session_id)
                else:
                    info_parts.append(_peer_type(record))
                    if record.model:
                        info_parts.append(record.model)
                    ctx = context_size(record.context_tokens, record.context_window)
                    if ctx:
                        info_parts.append(f"ctx {ctx}")
                    if record.title:
                        info_parts.append(record.title)
                    bound_ext = self._external_links_for_session(record.session_id)
            else:
                bound_ext = self._external_links_for_session(selected)
            by_key = {n.key: n.label for n in data.nodes}
            peer_bits: list[str] = []
            for link in sorted(
                (lk for lk in data.links if selected in (lk.a, lk.b)),
                key=lambda lk: lk.count,
                reverse=True,
            )[:4]:
                other = link.b if link.a == selected else link.a
                other_name = by_key.get(other, other[:8])
                if link.label and link.count == 0:
                    peer_bits.append(f"{other_name} ({link.label})")
                else:
                    peer_bits.append(f"{other_name} ({link.count})")
            line1_text = f" {SEPARATOR} ".join(info_parts) if info_parts else "Selected node · press i for full details"
            row1 = (Span(truncate(line1_text, room), subtle),)
            row2_parts: list[str] = []
            if peer_bits:
                row2_parts.append("Peers: " + ", ".join(peer_bits))
            if bound_ext:
                row2_parts.append("External: " + self._format_external_links(bound_ext))
            line2_text = f"  {SEPARATOR}  ".join(row2_parts) if row2_parts else "Enter open · i details · Esc deselect"
            row2 = (Span(truncate(line2_text, room), muted),)
            return row1, row2

        # Overview mode (no node selected): highlight external IM platform links and busiest routes.
        ext_spans: list[Span] = []
        if data.external_links:
            ext_spans.append(Span(f"External ({len(data.external_links)}): ", accent))
            for idx, ext in enumerate(data.external_links):
                if idx:
                    ext_spans.append(Span(f"  {SEPARATOR}  ", muted))
                st = accent if ext.state == "connected" else (err if ext.state == "error" else warn)
                acct = f" {ext.account_name}" if ext.account_name else ""
                ext_spans.append(Span(f"{hub_graph.glyph('external')} {ext.platform_title}{acct}", st))
                ext_spans.append(Span(f" \u2192 {ext.bot_name} ({ext.state})", subtle))
        by_key = {n.key: n.label for n in data.nodes}
        busiest = sorted((lk for lk in data.links if lk.count > 0), key=lambda lk: lk.count, reverse=True)[:3]
        route_bits = [
            f"{by_key.get(lk.a, lk.a[:8])} \u2194 {by_key.get(lk.b, lk.b[:8])} ({lk.count})" for lk in busiest
        ]
        if route_bits:
            row2_text = (
                f"Top traffic: {' · '.join(route_bits)}  {SEPARATOR}  \u2191\u2193\u2190\u2192 select node for details"
            )
            route_spans: tuple[Span, ...] = (Span(truncate(row2_text, room), muted),)
        elif data.nodes:
            route_spans = (
                Span(truncate("\u2191\u2193\u2190\u2192 select a node · i details · Enter open", room), muted),
            )
        else:
            route_spans = ()
        return tuple(ext_spans), route_spans

    def _draw_graph(self, canvas: Canvas, hint: Style, room: int) -> None:
        """Draw the summary, the note, the picture, the detail/external-links strip, and the legend."""
        theme = self.theme
        left = self.rect.x + 2
        top = self.rect.y + TOP_ROWS
        data = self.data
        detail_line1, detail_line2 = self._graph_detail_lines(room)
        # Keep routed canvas height strictly independent of ``self.selected`` so arrow-key selection never
        # changes ``_picture_key`` or triggers a relayout, and never overlay the routed graph area. Reserve
        # a dedicated 2-row detail band below the graph whenever configured external links are present or
        # the pane has enough vertical room (>= 26 rows) without squeezing compact 24-row graph layouts.
        available = self.rect.bottom - BOTTOM_ROWS - top
        want_detail = bool(data.external_links) or self.rect.height >= 26
        reserved_rows = 2 if (want_detail and self.rect.height >= 14 and available - 2 >= MIN_GRAPH_HEIGHT) else 0
        height = available - reserved_rows
        if data.note and self.rect.height > 4:
            notice = Style(foreground=theme.accent_bright, background=theme.surface_alt, bold=True)
            canvas.draw_text(left, self.rect.y + 3, data.note, notice, max_width=room)
        picture = Picture()
        offset = (0, 0)
        pending = False
        if not data.nodes:
            said = "no session has talked to another yet" if data.graph_ok else "the message graph cannot be read"
        elif height < MIN_GRAPH_HEIGHT or room < MIN_GRAPH_WIDTH:
            said = "too small for the graph"
        else:
            said = ""
        if data.nodes and not said:
            # Routing costs more the bigger the area and stops improving past a point, so a big screen is routed in
            # a bounded rectangle and that is drawn in the middle of it.
            wide, high = min(room, MAX_ROUTED_WIDTH), min(height, MAX_ROUTED_HEIGHT)
            laid = self._picture_for(wide, high)
            if laid is None:
                pending = True
            else:
                picture = laid
            offset = ((room - wide) // 2, (height - high) // 2)
        if not pending and not picture.nodes:
            self._forget_picture()
        if data.nodes:
            line = hub_graph.summary(
                data.nodes, data.links, picture, None if pending else self.selected, total=data.total_nodes
            )
            canvas.draw_text(left, self.rect.y + 2, truncate(line, room), hint, max_width=room)
        if pending:
            if height > 0:
                laid_out = "laying out the graph\u2026"
                column = self.rect.x + max(2, (self.rect.width - display_width(laid_out)) // 2)
                canvas.draw_text(column, top + height // 2, laid_out, hint, max_width=room)
        elif said:
            if height > 0:
                column = self.rect.x + max(2, (self.rect.width - display_width(said)) // 2)
                canvas.draw_text(column, top + height // 2, said, hint, max_width=room)
        else:
            hub_graph.paint(canvas, theme, left + offset[0], top + offset[1], picture, self.selected)
        if reserved_rows > 0:
            dy = self.rect.bottom - BOTTOM_ROWS - reserved_rows
            if detail_line1:
                canvas.draw_spans(left, dy, detail_line1, max_width=room)
                dy += 1
            if detail_line2:
                canvas.draw_spans(left, dy, detail_line2, max_width=room)
        if not pending and self.rect.height >= LEGEND_FROM and picture.nodes:
            x = left
            for group in hub_graph.legend(theme):
                wide = sum(display_width(text) for text, _ in group)
                if x + wide > left + room:
                    break
                for text, style in group:
                    canvas.draw_text(x, self.rect.bottom - 2, text, style)
                    x += display_width(text)

    def set_data(self, data: HubData) -> bool:
        """Take a fresh reading, and keep the mark on the row it was on, by its id, on the tab in front.

        A reading is sorted by when each row last changed, so the row under the mark can be somewhere else in the new
        table — the row a stop or a start just touched is the likeliest to jump. Where it went is found by the id it
        carries, and only when that row is gone does the place stand in.

        Return whether the reading was accepted: an older reading is dropped. Real readings use monotonic order
        and supersede static samples, whose epoch clocks are never compared with the monotonic time base.
        It is called from a task, not from an input event, so it asks for a frame itself (:meth:`_repaint`).
        """
        if (bool(data.read_at), data.read_at or data.now) < self._reading_at:
            return False
        if not data.history_cached and self.data.history_cached:
            data = dataclasses.replace(
                data,
                stored=_kept_history_cache(data.stored, self.data.stored),
                history_cached=True,
            )
        self._reading_at = (bool(data.read_at), data.read_at or data.now)
        self._reading_version += 1
        self._hold_mark()
        self.data = dataclasses.replace(data, now=max(data.now, self.data.now))
        self.subtitle = self.data.note or None
        self._show(self.tab)
        self._repaint()
        return True

    def apply_history_cache(
        self, history: Mapping[str, BranchCache], *, stats: Mapping[str, Any] | None = None
    ) -> None:
        """Put the selected-branch counters and ledger stats read for the History tab on its rows."""
        if self.closed:
            return
        updated_rows = _history_cache_rows(self.data.stored, history)
        if stats:
            updated_rows = _history_stats_rows(updated_rows, stats)
        self.data = dataclasses.replace(
            self.data,
            stored=updated_rows,
            history_cached=True,
        )
        if self.tab == HISTORY:
            self._hold_mark()
            self._show(HISTORY)
        else:
            self._repaint()

    def _hold_mark(self) -> None:
        """Remember what the mark on the tab in front is on: the row's id, and its place as the fallback."""
        self.marks[self.tab] = max(0, self.list.selected)
        chosen = self.list.selected
        self.marked[self.tab] = self._mark_at(chosen) if 0 <= chosen < len(self.table.items) else None

    def _mark_at(self, index: int) -> str | tuple[str, str, str] | None:
        if self.table.daemon_rows:
            row = self.table.daemon_rows[index]
            return (row.workspace, row.harness, row.session_id) if row is not None else None
        value = self.table.items[index].value
        return str(value) if value else None

    def note(self, text: str) -> None:
        """Say one line under the tabs — what a key just did, or why it could not.

        A task writes notes too (``started …``, an error), so it asks for a frame itself (:meth:`_repaint`).
        """
        self.data = dataclasses.replace(self.data, note=text)
        self.subtitle = text
        self._repaint()

    def _repaint(self) -> None:
        """Wake the loop for a frame: a change made by a task is not an input event, and without this the old screen
        stays until the next key (``refreshing…`` stayed up for as long as the reader did not press anything).

        Only the app's own calls are heard: a widget's ``invalidate`` and ``request_layout`` set flags nothing in the
        framework reads. ``invalidate`` is enough here because the page's geometry is constants; a note that took a
        row of its own would need ``self.app.request_layout()``. A page that was never mounted has no app to ask, and
        a closed one has nothing on screen to bring up to date.
        """
        if self.app is not None and not self.closed:
            self.app.invalidate()

    def _apply_table(self, tab: int, whole: Table, table: Table) -> None:
        """Install a prebuilt ``(whole, filtered)`` table for ``tab`` without rebuilding it."""
        self.total = sum(1 for item in whole.items if not item.disabled)
        self.table = table
        rows = self.table.items
        self.list.set_items(rows)
        wanted = self._place_of(self.marked[tab], rows) if rows else -1
        while wanted > 0 and rows[wanted].disabled:
            wanted -= 1
        self.list.selected = wanted if rows and 0 <= wanted < len(rows) and not rows[wanted].disabled else -1
        self.footer = self._footer()
        self._repaint()

    def _show(self, tab: int) -> None:
        """Put one tab in front, with the mark it had and the search it holds.

        Leaving a tab ends the typing of its search; the filter itself is kept for when the reader comes back.
        """
        if tab != self.tab:
            self.searching = False
        self.tab = tab
        if tab == HISTORY and not self.history_requested:
            self.history_requested = True
            if self.on_history is not None:
                self.on_history()
        prebuilt, self._prebuilt_tick = self._prebuilt_tick, None
        if prebuilt is not None and prebuilt[0] is self.data and prebuilt[1] == tab:
            whole, table = prebuilt[2], prebuilt[3]
        else:
            whole = _TABLES[tab](self.data)
            room = max(0, self.list.rect.width - self.list.MARKER_WIDTH)
            table = whole.filtered(self.queries[tab], name_width=whole.name_layout(room)[0] if room else None)
        self._apply_table(tab, whole, table)

    def _place_of(self, mark: str | tuple[str, str, str] | None, rows: Sequence[ListItem]) -> int:
        """Return the exact marked source's index, or the remembered place if it has gone."""
        if mark is not None:
            for index, row in enumerate(rows):
                if not row.disabled and self._mark_at(index) == mark:
                    return index
        return min(self.marks[self.tab], len(rows) - 1)

    # -- the keys ---------------------------------------------------------------------------------------
    def capture_event(self, event, host) -> bool:
        """Route Hub keys; Left/Right switch tabs unless a Graph node is selected."""
        key = event_key(event)
        if (history := self._external_history) is not None:
            if key == "escape":
                history.close()
                history.unmount()
                self._external_history = None
                if host is not None:
                    host.focus(self.list)
                return True
            if key == "r" and history.error:
                history.load()
                return True
            # Handle older-page loading and transcript navigation/copy before Hub table keys.
            if history.handle_history_event(event, key, host):
                return True
            # Let the real transcript receive navigation and pointer events, not the Hub table.
            return key in ("enter", "tab", "backtab", "d", "e", "s", "t", "h")
        if key != "d":
            # A question about a delete is answered by the next key being the same `d` on the same row, and by nothing
            # else. Every way to somewhere a `d` is not a delete (`/` for a search, Tab for another page) is another key,
            # so it is cleared before the `d` that follows.
            self._delete_asked = None
        if self.searching and self.tab != GRAPH and key not in ("tab", "backtab"):
            # What is typed is the query, whatever it spells: `s` and `r` are letters here, not stop and refresh.
            return self._type(event, key) or super().capture_event(event, host)
        if (
            self.tab != GRAPH
            and isinstance(event, MouseEvent)
            and event.action in (MouseAction.SCROLL_UP, MouseAction.SCROLL_DOWN)
            and self.list.rect.contains(event.x, event.y)
        ):
            step = -1 if event.action is MouseAction.SCROLL_UP else 1
            if event.shift:
                self._move_columns(step)
                return True
            rows = self.list.items
            index = self.list.selected + step
            while 0 <= index < len(rows) and rows[index].disabled:
                index += step
            if 0 <= index < len(rows):
                self.list.select(index)
            return True
        if self.tab != GRAPH and key in ("[", "]", "alt_left", "alt_right", "alt_b", "alt_f"):
            # macOS terminals may send ESC b/f for Option+arrow rather than a modified arrow.
            self._move_columns(-1 if key in ("[", "alt_left", "alt_b") else 1)
            return True
        tab_arrows = self.tab != GRAPH or self.selected is None
        if key in ("tab", "backtab") or (tab_arrows and key in ("left", "right")):
            step = 1 if key in ("tab", "right") else -1
            self._hold_mark()
            self._show((self.tab + step) % len(TABS))
            return True
        if key == "/" and self.tab != GRAPH:
            self.searching = True
            self._show(self.tab)
            return True
        if key == "escape" and self.tab != GRAPH and self.queries[self.tab]:
            self._set_query("")  # a filter is cleared before the page is closed
            return True
        if key == "i":
            if self.tab == GRAPH:
                if self.selected is not None:
                    self._show_graph_node_details(self.selected)
                    return True
            else:
                self._show_details()
                return True
        if self.tab == GRAPH and key == "enter" and self.selected is not None:
            self._open_graph_node(self.selected)
            return True
        if self.tab == GRAPH and key == "e" and self.selected is not None and self.on_edit is not None:
            found = self._find_graph_target(self.selected)
            if found is not None and found[0] != HISTORY and isinstance(found[1], Daemon):
                if not self._shared(found[1], "edited"):
                    self.on_edit(found[1])
                return True
            self.note("only a daemon can be edited here")
            return True
        if key == "r" and self.on_refresh is not None:
            self.note("refreshing\u2026")
            self.on_refresh()
            return True
        if self.tab == GRAPH and key in ("up", "down", "left", "right"):
            self._move(key)
            return True
        if self.tab == GRAPH and key == "escape" and self.selected is not None:
            self.selected = None
            self.footer = self._footer()
            self._repaint()
            return True
        if self.tab in START_TABS and key == "enter":
            self._chosen()
            return True
        if self.tab == HISTORY and key == "s" and self.on_stop is not None:
            # A stored session has no process: there is nothing to stop, and the SDK's sentence about a daemon that
            # does not exist is not one for this page.
            self.note("no daemon to stop on a stored session; enter starts one")
            return True
        if self.tab == HISTORY and key in ("t", "d"):
            # A stored session has no daemon record: there is nothing to restart or delete here, and enter starts one.
            self.note("a stored session has no daemon to restart or delete; enter starts one")
            return True
        if self.tab == HISTORY and key == "e" and self.on_edit is not None:
            self.note("a stored session has no daemon to edit; enter starts one")
            return True
        if self.tab in START_TABS and key == "h" and self._read_history is not None:
            self._show_history()
            if (history := self._external_history) is not None:
                history.parent = self
                history.app = self.app
                history.mount()
                history.layout(self.rect)
                if host is not None:
                    host.focus(history.focus_target)
            return True
        if self.tab in DAEMON_TABS and key == "e" and self.on_edit is not None:
            chosen = self._daemon()
            if chosen is None:
                self.note("no daemon under the mark")
            elif self._shared(chosen, "edited"):
                pass
            else:
                self.on_edit(chosen)
            return True
        if self.tab in DAEMON_TABS and key == "t" and self.on_restart is not None:
            chosen = self._daemon()
            if chosen is None:
                self.note("no daemon under the mark")
            elif self._shared(chosen, "restarted"):
                pass
            else:
                self.note("restarting\u2026")
                self.on_restart(chosen.session_id)
            return True
        if self.tab in DAEMON_TABS and key == "d" and self.on_delete is not None:
            self._ask_to_delete()
            return True
        if self.tab in DAEMON_TABS and key == "s" and self.on_stop is not None:
            chosen = self._daemon()
            if chosen is None:
                self.note("no daemon under the mark")
            elif self._shared(chosen, "stopped"):
                pass
            else:
                self.note("stopping\u2026")
                self.on_stop(chosen.session_id)
            return True
        return super().capture_event(event, host)

    def _show_details(self) -> None:
        item = self.list.current
        if self.app is None or item is None or item.disabled:
            return
        daemon = None
        if self.tab == SESSIONS:
            peer = next((peer for peer in self.data.peers if (peer.session_id or peer.handle) == item.value), None)
            title = peer.title if peer is not None else ""
            session_id = peer.session_id if peer is not None else ""
            row: Peer | Daemon | None = peer
        else:
            daemon = self._daemon()
            title = daemon.title if daemon is not None else ""
            session_id = daemon.session_id if daemon is not None else ""
            row = daemon
        cells = (item.label, *self.table.cells[self.list.selected])
        fields = dict(zip(self.table.titles, cells, strict=True))
        fields.update(
            TITLE=title or "untitled",
            ID=session_id,
            CTX=_unpad_context(_context_parts(_unmarked(fields["CTX"]))[0]),
            CACHE_COVERAGE=_row_cache_coverage(row),
        )
        if self.tab == SESSIONS and isinstance(row, Peer):
            fields["TOKENS"] = _tokens_text(row.input_tokens, row.output_tokens)
            fields["SPEED"] = _speed_text(row.output_rate)
            fields["REQUESTS"] = _requests_text(row.requests)
        elif self.tab == HISTORY and daemon is not None:
            fields["TOKENS"] = _tokens_text(daemon.input_tokens, daemon.output_tokens)
            fields["SPEED"] = _speed_text(daemon.output_rate)
            fields["REQUESTS"] = _requests_text(daemon.requests)
        elif self.tab in DAEMON_TABS and daemon is not None:
            fields["CTX_SOURCE"] = daemon.context_source or (
                "Daemon report" if daemon.context_tokens is not None else "Not reported by the daemon"
            )
            fields["AUTO_COMPACT"] = _auto_compact(daemon)[1]
            # The table packs the level beside the model to save a column; the details give each its own line, and
            # MODEL keeps the name the table shows (or its "no model") without one.
            fields["MODEL"] = daemon.model or "no model"
            fields["EFFORT"] = daemon.effort or ""
            # AGY has a fixed vendor mode, not a selectable daemon permission level. Leave that row out.
            if daemon.harness != HARNESS_AGY:
                fields["PERMISSION"] = daemon.permission or NOT_REPORTED
            if daemon.system_prompt:
                fields["ROLE"] = daemon.system_prompt
            pending = _pending_change(daemon)
            if pending:
                fields["PENDING"] = pending
            # Only a daemon record carries usage: a stored conversation has no report to show, and the details
            # leave these lines out rather than guessing numbers for it.
            fields["TOKENS"] = _tokens_text(daemon.input_tokens, daemon.output_tokens)
            fields["SPEED"] = _speed_text(daemon.output_rate)
            fields["REQUESTS"] = _requests_text(daemon.requests)
        if session_id and (bound_ext := self._external_links_for_session(session_id)):
            fields["EXTERNAL_LINKS"] = self._format_external_links(bound_ext)
        self.app.push_screen(Screen(_row_details_page(TABS[self.tab], fields), name=PAGE_SCREEN, modal=True))

    def _find_graph_target(self, key: str) -> tuple[int, Daemon | Peer, str | tuple[str, str, str]] | None:
        """Resolve a Graph node key, matching exact session IDs before labels/handles (Daemons -> Sessions -> History)."""
        for exact in (True, False):
            for daemon in self.data.daemons:
                if daemon.session_id == key if exact else (daemon.label == key or daemon.name == key):
                    return DAEMONS, daemon, (daemon.workspace, daemon.harness, daemon.session_id)
            for peer in self.data.peers:
                if peer.session_id == key if exact else peer.handle == key:
                    return SESSIONS, peer, peer.session_id or peer.handle
            for stored in self.data.stored:
                if stored.session_id == key if exact else (stored.label == key or stored.name == key):
                    return HISTORY, stored, (stored.workspace, stored.harness, stored.session_id)
        return None

    def _open_graph_node(self, key: str) -> None:
        """Jump from a selected Graph node to its matching row in Daemons, Sessions, or History."""
        found = self._find_graph_target(key)
        if found is None:
            self._show_graph_node_details(key)
            return
        target_tab, _, match = found
        self.marked[target_tab] = match
        self._show(target_tab)
        if self.queries[target_tab] and (self.list.selected < 0 or self._mark_at(self.list.selected) != match):
            self.queries[target_tab] = ""
            self.marked[target_tab] = match
            self._show(target_tab)

    def _show_graph_node_details(self, key: str) -> None:
        """Open structured details for a selected Graph node."""
        if self.app is None:
            return
        if key.startswith(_IM_NODE_PREFIX):
            binding_id = key[len(_IM_NODE_PREFIX) :]
            ext = next((item for item in self.data.external_links if item.binding_id == binding_id), None)
            if ext is not None:
                sections = [
                    (
                        "External platform",
                        [
                            ("Platform", ext.platform_title),
                            ("Account", ext.account_name or NEVER),
                            ("Bound Bot", f"{ext.bot_name} ({ext.bot_id})"),
                            ("Bot Session", ext.bot_session_id or NEVER),
                            ("Binding ID", ext.binding_id),
                        ],
                    ),
                    (
                        "Connection & policy",
                        [
                            ("State", f"{hub_graph.glyph('external')} {ext.state}"),
                            ("DM policy", ext.dm_policy),
                            ("Auto-reply (send_back)", "ON" if ext.send_back else "OFF (use send_message)"),
                            ("Allowed senders", str(ext.allowed_count)),
                            (
                                "Last inbound",
                                _ago(ext.last_inbound_at, self.data.now) if ext.last_inbound_at else NEVER,
                            ),
                            *(("Last error", ext.error) for _ in (0,) if ext.error),
                        ],
                    ),
                ]
                self.app.push_screen(
                    Screen(
                        DetailPage(sections, title=f"Graph \u00b7 {ext.platform_title} link"),
                        name=PAGE_SCREEN,
                        modal=True,
                    )
                )
                return
        found = self._find_graph_target(key)
        if found is not None:
            target_tab, record, _ = found
            if isinstance(record, Daemon):
                state = OFFLINE if record.status in STARTABLE else hub_graph.state_of(record.status, "")
                said = state if record.status in (state, "dead") else f"{state} ({record.status})"
                fields: dict[str, str] = {
                    "NAME": record.label or record.session_id,
                    "TITLE": record.title or "untitled",
                    "WORKSPACE": record.workspace or NEVER,
                    "ID": record.session_id,
                    "STATE": f"{hub_graph.glyph(state)} {_working(said, record.work_started_at, self.data.now)}",
                    "LAST": _ago(record.activity, self.data.now),
                    "MODEL": record.model or (NEVER if target_tab == HISTORY else "no model"),
                    "HARNESS": (
                        "ZettCode"
                        if record.harness == HARNESS_ZETTCODE
                        else external_harness_title(record.harness) or record.harness
                    ),
                    "CTX": context_size(*(record.saved_context or (record.context_tokens, record.context_window)))
                    or NEVER,
                    "CACHE": _cache_cell(_row_cache(record)),
                    "CACHE_COVERAGE": _row_cache_coverage(record),
                }
                if target_tab != HISTORY:
                    fields["UPTIME"] = _duration(record.started_at, self.data.now) if state != OFFLINE else NEVER
                    fields["EFFORT"] = record.effort or ""
                    fields["CTX_SOURCE"] = record.context_source or (
                        "Daemon report" if record.context_tokens is not None else "Not reported by the daemon"
                    )
                    fields["AUTO_COMPACT"] = _auto_compact(record)[1]
                    if record.harness != HARNESS_AGY:
                        fields["PERMISSION"] = record.permission or NOT_REPORTED
                    if record.system_prompt:
                        fields["ROLE"] = record.system_prompt
                    pending = _pending_change(record)
                    if pending:
                        fields["PENDING"] = pending
                fields["TOKENS"] = _tokens_text(record.input_tokens, record.output_tokens)
                fields["SPEED"] = _speed_text(record.output_rate)
                fields["REQUESTS"] = _requests_text(record.requests)
            else:
                state = hub_graph.state_of(record.status, record.kind)
                fields = {
                    "NAME": record.handle,
                    "TITLE": record.title or "untitled",
                    "WORKSPACE": record.workspace or NEVER,
                    "ID": record.session_id or NEVER,
                    "STATE": (
                        f"{hub_graph.glyph(state)} "
                        f"{_working(state, record.work_started_at, self.data.now, working=record.status == 'working')}"
                    ),
                    "UPTIME": _duration(record.started_at, self.data.now),
                    "LAST": _ago(record.activity, self.data.now),
                    "MODEL": record.model or NEVER,
                    "HARNESS": _peer_type(record),
                    "CTX": context_size(record.context_tokens, record.context_window) or NEVER,
                    "CACHE": _cache_cell(_row_cache(record)),
                    "CACHE_COVERAGE": _row_cache_coverage(record),
                    "TOKENS": _tokens_text(record.input_tokens, record.output_tokens),
                    "SPEED": _speed_text(record.output_rate),
                    "REQUESTS": _requests_text(record.requests),
                }
            if (sid := fields.get("ID", "")) and sid != NEVER and (bound_ext := self._external_links_for_session(sid)):
                fields["EXTERNAL_LINKS"] = self._format_external_links(bound_ext)
            self.app.push_screen(Screen(_row_details_page("Graph", fields), name=PAGE_SCREEN, modal=True))
            return
        node = next((n for n in self.data.nodes if n.key == key), None)
        if node is None:
            return
        sections = [
            (
                "Identity",
                [
                    ("Name", node.label),
                    ("Session ID", node.key),
                    ("State", f"{hub_graph.glyph(node.state)} {node.state}"),
                ],
            )
        ]
        self.app.push_screen(
            Screen(DetailPage(sections, title="Graph \u00b7 Row details"), name=PAGE_SCREEN, modal=True)
        )

    def _show_history(self) -> None:
        chosen = self._daemon()
        if chosen is None:
            self.note("no session under the mark")
            return
        read_history = self._read_history
        create_viewer = self._create_history_viewer
        if read_history is None or create_viewer is None:
            return
        source = HistorySource(chosen.session_id, chosen.workspace or self._history_workspace or None, chosen.harness)
        label = chosen.label or chosen.session_id[:8]

        async def read(before: int | None) -> HistoryRead:
            return await read_history(source, before)

        self._external_history = create_viewer(source.harness, label, self._repaint, read)

    def _ask_to_delete(self) -> None:
        """``d`` on Daemons or Subdaemons: ask, and delete on the second press of the same row.

        Deleting removes the record and the conversation, which cannot be brought back, so one key press only asks. A
        daemon whose process is running is not asked about: it is stopped first. The confirmation is kept by the row,
        not by its session ID: two workspaces may hold the same ID, and a second ``d`` must mean the same record.
        """
        chosen = self._daemon()
        if chosen is None or self.on_delete is None:
            self.note("no daemon under the mark")
            return
        if self._shared(chosen, "deleted"):
            return
        label = chosen.label or chosen.session_id[:8]
        row = (chosen.workspace, chosen.session_id)
        if chosen.status == "stopping":
            self.note(f"{label} is stopping; delete it once it has")
        elif chosen.status not in STARTABLE:
            self.note(f"{label} is running; stop it with s before deleting it")
        elif self._delete_asked == row:
            self._delete_asked = None
            self.note("deleting\u2026")
            self.on_delete(chosen.session_id)
        else:
            self._delete_asked = row
            if chosen.harness == HARNESS_ZETTCODE:
                self.note(f"delete {label} and its conversation for good? press d again")
            else:
                self.note(f"delete the daemon record for {label}? history stays; press d again")

    def _type(self, event: object, key: str | None) -> bool:
        """Take one key while the search is being typed; return whether it was taken (``False`` leaves it to the list,
        which still moves the mark with the arrow keys and pages).
        """
        query = self.queries[self.tab]
        if key == "escape":
            self.searching = False
            self._set_query("")
            return True
        if key == "enter":
            self.searching = False
            self._show(self.tab)
            return True
        if key == "backspace":
            self._set_query(query[:-1])
            return True
        if isinstance(event, PasteEvent):
            # A pasted id is the likeliest thing to type here. A paste carries newlines and a text event does not, and
            # the search splits on any whitespace anyway, so the query takes the paste as one line of words.
            self._set_query(query + " ".join(event.text.split()))
            return True
        if isinstance(event, TextEvent):
            self._set_query(query + event.text)
            return True
        if key == "space":
            self._set_query(query + " ")
            return True
        if key is not None and len(key) == 1:  # a printable key that arrived as a key and not as text
            self._set_query(query + key)
            return True
        return False

    def _set_query(self, text: str) -> None:
        """Make ``text`` this tab's search, and show the rows that match it from the first."""
        self.queries[self.tab] = text
        self.marks[self.tab] = 0
        self.marked[self.tab] = None
        self._show(self.tab)

    def _move(self, key: str) -> None:
        """Select the node nearest in the direction of an arrow key; the first arrow selects the reader's own."""
        target = hub_graph.nearest(self._picture, self.selected, key)
        if target is not None:
            self.selected = target
            self.footer = self._footer()
            self._repaint()

    def _daemon(self) -> Daemon | None:
        """Return the daemon in the selected table row, after sorting and filtering."""
        rows = self.table.daemon_rows
        return rows[self.list.selected] if 0 <= self.list.selected < len(rows) else None

    def _shared(self, chosen: Daemon, action: str) -> bool:
        """Say, and refuse, when another record on this machine carries the same session ID.

        The row is exact, but every action below is keyed by the session ID alone, and the daemons' registry finds
        the first record with that ID whichever workspace it belongs to. Acting on that guess could stop, restart,
        or delete another project's conversation, so the page says so instead. Reading (`h`, `i`) uses the row's own
        workspace and is not affected.
        """
        owners = [daemon for daemon in self.data.daemons if daemon.session_id == chosen.session_id]
        if len(owners) < (1 if self.tab == HISTORY else 2):
            return False
        self.note(
            f"another daemon record uses this session ID, so nothing was {action}; "
            "the daemons registry would not know which one is meant"
        )
        return True

    def _chosen(self) -> None:
        """Enter on Daemons, Subdaemons or History starts what is under the mark when nothing is running it: a daemon
        whose process is gone, or a stored session.

        It says so on the page either way: that it is starting, or why nothing was started.
        """
        if self.on_start is None or self.tab not in START_TABS:
            return None
        chosen = self._daemon()
        if chosen is None:
            self.note("no daemon under the mark")
        elif self._shared(chosen, "started"):
            pass
        elif chosen.status in STARTABLE:
            self.note("starting\u2026")
            self.on_start(chosen.session_id)
        else:
            self.note(f"{chosen.label or chosen.session_id[:8]} is running; enter starts an offline one")
        return None


class HubCommand(TuiPlugin):
    """``/hub``: the graph, the sessions and the daemons, and the two actions a daemon row takes: stop and start."""

    name = "hub-command"
    description = "who is here, the daemons, and who talked to whom"
    tips = ("/hub shows the session graph, the running sessions, and every daemon on this machine.",)

    #: The page in front, so a failed action can say so on it; ``None`` when no page is open.
    _page: HubPage | None = None
    #: The actions started from the page, kept so their failures are read rather than logged at the interpreter.
    _actions: set[asyncio.Future[None]]
    #: Session ids a daemon is being started for, so a second Enter does not start a second one.
    _starting: set[str]
    #: Daemons that were working when ``s`` was pressed and have been told so: the next ``s`` stops them anyway.
    _forced: set[str]

    def __init__(self) -> None:
        """Start with no page and no action running."""
        self._page = None
        self._actions = set()
        self._starting = set()
        self._forced = set()
        self._opening_edit = False
        self._last_data: HubData | None = None

    def _initial_data(self, client: object) -> HubData:
        """Build an instant (<1 ms) initial snapshot from memory or the last reading."""
        try:
            me = str(client.session.id)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            me = ""
        cached = self._last_data
        if cached is not None and me and cached.me_id == me:
            return dataclasses.replace(cached, note="Refreshing\u2026")
        try:
            handle = str(client.handle)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            handle = ""
        try:
            raw_peers = client.peers()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            raw_peers = ()
        peers = tuple(
            Peer(
                handle=peer.handle,
                title=peer.title,
                status=peer.status,
                workspace=peer.workspace,
                kind=peer.kind,
                session_id=peer.session_id,
                work_started_at=getattr(peer, "work_started_at", None),
                started_at=getattr(peer, "started_at", None),
                harness=getattr(peer, "harness", HARNESS_ZETTCODE),
                model=getattr(peer, "model", None),
                context_tokens=getattr(peer, "context_tokens", None),
                context_window=getattr(peer, "context_window", None),
                branch_cache=getattr(peer, "branch_cache", None),
                session_cache=getattr(peer, "session_cache", None),
                input_tokens=getattr(peer, "input_tokens", None),
                output_tokens=getattr(peer, "output_tokens", None),
                output_rate=getattr(peer, "output_rate", None),
                requests=getattr(peer, "requests", None),
            )
            for peer in raw_peers
        )
        return HubData(
            peers=peers,
            me_name=handle,
            me_id=me,
            note="Loading\u2026",
            now=time.time(),
            read_at=0.0,
        )

    def activate(self, ctx: PluginContext) -> None:
        """Register ``/hub``; it only reads, so it opens over a running request rather than turning the reader away."""
        if ctx.tui is None:
            return
        ctx.tui.register_command(
            "hub",
            "sessions, daemons and message graph: /hub opens a panel",
            self.hub,
            when_busy="now",
        )

    async def hub(self, context: CommandContext) -> CommandResult:
        """Open the page immediately (<15 ms), streaming live data in if the reading is still in flight."""
        host = context.require_host()
        client = host.client

        def _consume_exception(task: asyncio.Task[object]) -> None:
            if not task.cancelled():
                task.exception()

        read_task: asyncio.Task[HubData] = asyncio.create_task(self._read(client))
        read_task.add_done_callback(_consume_exception)
        pending_read: asyncio.Task[HubData] | None = None
        done, _ = await asyncio.wait({read_task}, timeout=0.06)
        if read_task in done:
            data = read_task.result()
            self._last_data = data
        else:
            data = self._initial_data(client)
            pending_read = read_task

        async def read_history(source: HistorySource, before: int | None) -> HistoryRead:
            return await client.sessions.read_history(source, before=before)

        page = HubPage(
            data,
            on_close=self._closer(host),
            on_refresh=lambda: self._start(self._refresh(page, client), page),
            on_stop=lambda session_id: self._start(self._stop(page, client, session_id), page),
            on_start=lambda session_id: self._start(
                self._resume(page, client, session_id, from_history=page.tab == HISTORY), page
            ),
            on_restart=lambda session_id: self._start(self._restart(page, client, session_id), page),
            on_delete=lambda session_id: self._start(self._delete(page, client, session_id), page),
            on_edit=lambda daemon: self._start(self._edit(page, client, daemon), page),
            on_history=lambda: self._start(self._history(page, client), page),
            history_workspace=str(client.workspace) if getattr(client, "workspace", None) else "",
            read_history=read_history,
            create_history_viewer=host.create_history_viewer,
        )
        self._page = page
        if pending_read is not None:
            self._start(self._apply_initial_read(pending_read, page, client), page)
        self._start(self._follow(page, client), page)
        return CommandResult(widget=page)

    async def _apply_initial_read(self, read_task: asyncio.Task[HubData], page: HubPage, client: object) -> None:
        """Swap the first live reading into an already-open HubPage once ready."""
        try:
            fresh = await read_task
        except asyncio.CancelledError:
            read_task.cancel()
            raise
        except Exception as error:  # noqa: BLE001
            if not page.closed:
                page.note(f"refresh failed: {error}")
            return
        if self._last_data is None or fresh.read_at >= self._last_data.read_at:
            self._last_data = fresh
        if not page.closed:
            applied = page.set_data(fresh)
            if applied and page.tab == HISTORY and page.history_requested and not fresh.history_cached:
                self._start(self._history(page, client), page)

    async def _reading(self, page: HubPage, client: object) -> HubData:
        """Read the page again; History's branch counters and ledger stats are read while its tab is in front."""
        data = await self._read(client)
        if page.tab == HISTORY and page.history_requested:
            # Read branch caches before ledger stats sequentially: `_history_stats` may write
            # `sessions.json` inside the workspace store folder, which changes `folder.lstat()`
            # mtime and would invalidate a concurrent `BranchCacheReader` folder-stamp check.
            history = await _history_caches(client, data.stored)
            stats = await _history_stats(client, data.stored)
            stored = data.stored
            if history is not None:
                stored = _history_cache_rows(stored, history)
            if stats:
                stored = _history_stats_rows(stored, stats)
            if history is not None or stats:
                data = dataclasses.replace(
                    data,
                    stored=stored,
                    history_cached=bool(history is not None or data.history_cached),
                )
        self._last_data = data
        return data

    async def _history(self, page: HubPage, client: object) -> None:
        """Read the History tab's selected-branch counters and ledger stats the first time its tab is shown."""
        if page.closed:
            return
        version = page._reading_version
        ids = {row.session_id for row in page.data.stored}
        # Sequential order avoids racing `sessions.json` writes in `_history_stats` against
        # `BranchCacheReader`'s workspace folder mtime verification in `_history_caches`.
        history = await _history_caches(client, page.data.stored)
        stats = await _history_stats(client, page.data.stored)
        if page.closed:
            return
        if page._reading_version == version or (
            not page.data.history_cached and {row.session_id for row in page.data.stored} == ids
        ):
            page.apply_history_cache(history or {}, stats=stats)

    async def _follow(self, page: HubPage, client: object) -> None:
        """Refresh live state while open; do not clear a pending forced-stop warning."""
        failure_note = ""
        while not page.closed:
            await asyncio.sleep(5)
            if page.closed:
                return
            try:
                data = await self._reading(page, client)
            except Exception as error:  # noqa: BLE001 - a temporary read failure must not stop following
                if not page.closed and (not page.data.note or page.data.note == failure_note):
                    failure_note = f"refresh failed: {error}"
                    page.note(failure_note)
                continue
            if not page.closed:
                # Automatic reads must not erase an action's confirmation or progress note.
                note = "" if page.data.note == failure_note else page.data.note
                if page.set_data(dataclasses.replace(data, note=note or data.note)):
                    failure_note = ""

    def _closer(self, host: CommandHost) -> Callable[[], None]:
        """Return what closing the page runs: mark it closed, forget it here, then let the shell close it.

        A late failure then has nothing to write on, and a task that finishes after the page was closed neither wakes
        the app nor lands on the page that was opened in its place.
        """

        def close() -> None:
            if self._page is not None:
                self._page.closed = True
            self._page = None
            host.close_page()

        return close

    def _start(self, task: Awaitable[None], page: HubPage) -> None:
        """Run one action on the loop the page was opened on, and keep it so a failure is not lost.

        The action belongs to ``page``: a failure is written there, and only while it is the page in front.
        """
        running = asyncio.ensure_future(task)
        self._actions.add(running)
        running.add_done_callback(lambda finished: self._done(finished, page))

    def _done(self, finished: asyncio.Future[None], page: HubPage) -> None:
        """Forget an action, and say what it failed with, on the page it was started from."""
        self._actions.discard(finished)
        if finished.cancelled():
            return
        error = finished.exception()
        if error is not None and page is self._page:
            page.note(str(error))

    async def _refresh(self, page: HubPage, client: object) -> None:
        """Read everything again, and show it.

        ``r`` runs this too: the page said "refreshing" when the key was pressed, and the new reading's own time and
        duration, at the top right, say it is done (and differ from the last one's if it was pressed twice). It also
        forgets which working daemons were warned, so a second ``s`` that is meant to force a stop follows the first.
        """
        self._forced.clear()
        page.set_data(await self._reading(page, client))

    async def _stop(self, page: HubPage, client: object, session_id: str) -> None:
        """Stop one daemon, keeping its record, then show what that changed.

        A daemon in the middle of a turn is not stopped by the first ``s``: stopping it throws that turn away. The page
        says so and remembers it; the next ``s`` on it stops it anyway. (The SDK asks for ``force`` in a flag the page
        cannot pass, and its sentence names that flag, so the page words it itself.)
        """
        from zettcode.sdk.daemons import stop_daemon
        from zettcode.sdk.errors import ConfigurationError

        page.note("stopping\u2026")
        try:
            said = await stop_daemon(session_id, keep=True, force=session_id in self._forced)
        except ConfigurationError:
            self._forced.add(session_id)
            chosen = next((daemon for daemon in page.data.daemons if daemon.session_id == session_id), None)
            label = (chosen.label if chosen is not None else "") or session_id[:8]
            page.note(f"{label} is working on a turn: press s or t again to stop it anyway and throw that turn away")
            return
        self._forced.discard(session_id)
        await self._refresh(page, client)
        page.note(said)

    async def _restart(self, page: HubPage, client: object, session_id: str) -> None:
        """Start a daemon again: one that is stopped is started, and one that is running is stopped first, then started.

        It starts as the record says (see :meth:`_resume`), on the same conversation. A daemon in the middle of a turn
        is not stopped by the first ``t``: that throws the turn away, so the page says so and the next ``t`` on it
        goes ahead (the same rule as ``s``).
        """
        from zettcode.sdk.daemons import stop_daemon
        from zettcode.sdk.errors import ConfigurationError

        chosen = next((daemon for daemon in page.data.daemons if daemon.session_id == session_id), None)
        if chosen is None:
            page.note("no daemon under the mark")
            return
        if session_id in self._starting:
            page.note("already restarting that one")  # a second press must not stop what the first one just started
            return
        # Whatever the reading says: it can be minutes old, and a daemon started from a terminal since would be told
        # it is "open in another process". Stopping one that is already gone only says so.
        self._starting.add(session_id)
        try:
            try:
                await stop_daemon(session_id, keep=True, force=session_id in self._forced)
            except ConfigurationError:
                self._forced.add(session_id)
                page.note(
                    f"{chosen.label or session_id[:8]} is working on a turn: "
                    "press s or t again to stop it anyway and throw that turn away"
                )
                return
            self._forced.discard(session_id)
            await self._refresh(page, client)
        finally:
            self._starting.discard(session_id)
        await self._resume(page, client, session_id)

    async def _delete(self, page: HubPage, client: object, session_id: str) -> None:
        """Delete one stopped daemon for good, its record and its conversation, then show what that changed.

        The page asked twice before it got here. A daemon that is running is refused by the SDK in its own words
        (stop it first), and a session another process has open is not deleted; both come back as the page's note.
        """
        from zettcode.sdk.daemons import delete_daemon
        from zettcode.sdk.errors import ConfigurationError, SessionNotFoundError

        try:
            said = await delete_daemon(session_id)
        except (ConfigurationError, SessionNotFoundError) as error:
            await self._refresh(page, client)
            page.note(f"not deleted: {error}")
            return
        await self._refresh(page, client)
        page.note(f"deleted: {said}")

    async def _edit(self, page: HubPage, client: object, chosen: Daemon) -> None:
        """Open the interactive modal editor for one daemon record and apply any saved changes."""
        from zettcode.sdk.daemons import update_daemon
        from zettcode.sdk.models import available_models

        from .hub_edit import DaemonEditPage, DaemonEditTarget, DaemonPatch, ModelChoice

        if page.app is None or page.closed or self._opening_edit:
            return
        if page.app.screens.top.widget is not page:
            return
        self._opening_edit = True
        try:
            # Read the latest copy of this daemon row if a background refresh updated it.
            fresh = next(
                (
                    row
                    for row in page.data.daemons
                    if row.session_id == chosen.session_id and row.workspace == chosen.workspace
                ),
                chosen,
            )
            try:
                workspace = Path(fresh.workspace).expanduser() if fresh.workspace else Path.cwd()
                configured = await asyncio.to_thread(available_models, workspace)
            except Exception:  # noqa: BLE001 - model list failure must not prevent editing name/title/permission/role
                configured = ()
            choices = tuple(
                ModelChoice(
                    name=entry.name,
                    model_id=entry.model,
                    efforts=tuple(entry.efforts),
                    default_effort=(
                        "medium" if "medium" in entry.efforts else (entry.efforts[0] if entry.efforts else None)
                    ),
                    context_window=entry.context_window,
                )
                for entry in configured
            )
            harness_title = (
                "ZettCode"
                if fresh.harness == HARNESS_ZETTCODE
                else external_harness_title(fresh.harness) or fresh.harness
            )
            target = DaemonEditTarget(
                session_id=fresh.session_id,
                label=fresh.label,
                status=fresh.status,
                harness=fresh.harness,
                harness_title=harness_title,
                workspace=fresh.workspace,
                name=fresh.name,
                title=fresh.title,
                model=fresh.model,
                effort=fresh.effort,
                permission=fresh.permission,
                system_prompt=fresh.system_prompt,
                requested_model=fresh.requested_model,
                requested_effort=fresh.requested_effort,
                requested_error=fresh.requested_error,
            )

            editor_ref: list[DaemonEditPage] = []

            async def save(patch: DaemonPatch) -> str | None:
                try:
                    updated = await update_daemon(
                        fresh.session_id,
                        title=patch.title,
                        name=patch.name,
                        model=patch.model,
                        effort=patch.effort,
                        permission=patch.permission,
                        system_prompt=patch.system_prompt,
                    )
                except Exception as error:
                    if editor_ref and editor_ref[0]._closed and not page.closed:
                        page.note(f"update failed: {error}")
                        await self._refresh(page, client)
                    raise
                if not page.closed:
                    await self._refresh(page, client)
                who = updated.name or updated.title or fresh.label or fresh.session_id[:8]
                changed = ", ".join(patch.changed_fields())
                suffix = " (restarted)" if patch.restarts_when_live and target.is_live else ""
                summary = f"updated {who}: {changed}{suffix}"
                if not page.closed:
                    page.note(summary)
                return summary

            def close() -> None:
                if page.app is not None and editor_ref and page.app.screens.top.widget is editor_ref[0]:
                    page.app.pop_screen()

            editor = DaemonEditPage(target, models=choices, on_save=save, on_close=close)
            editor_ref.append(editor)
            if not page.closed and page.app is not None and page.app.screens.top.widget is page:
                page.app.push_screen(Screen(editor, name=PAGE_SCREEN, modal=True))
        finally:
            self._opening_edit = False

    async def _resume(self, page: HubPage, client: object, session_id: str, *, from_history: bool = False) -> None:
        """Start a daemon on an offline session, resuming it: one whose daemon was stopped, or one that is only stored.

        A daemon that was stopped starts on the workspace, model, reasoning level, shell level and role its record
        names, and under the label it had: pressing Enter must not give a shell to a daemon that was denied one, take
        it from one that had it, or turn a reviewer into a plain agent. A stored session has no record, so it starts
        in the reader's own workspace (the store is read for that workspace) on the first configured model, with the
        SDK's defaults. A record with no workspace falls back to the reader's own, and one with no model to the first
        configured. A session another process has open is said so before anything is started: a daemon cannot write to
        it, and would only say so from its log after a start.
        One start per row at a time, until the page shows it running: a second ``Enter`` while the first is starting
        or the page is being read again is told so, since two processes would share one record and one session lock.
        A running daemon is not started again.
        """
        from zettcode.sdk.daemons import spawn_daemon

        rows = page.data.stored if from_history else page.data.daemons
        chosen = next((row for row in rows if row.session_id == session_id), None)
        if chosen is None:
            return
        if chosen.status not in STARTABLE:
            page.note(f"{chosen.label or session_id[:8]} is running")
            return
        if session_id in self._starting:
            page.note("already starting that one")
            return
        self._starting.add(session_id)
        page.note("starting\u2026")
        try:
            try:
                workspace = chosen.workspace or str(client.workspace)  # type: ignore[attr-defined]
                if await _open_elsewhere(client, session_id, workspace):
                    raise RuntimeError(
                        "that session is open in another ZettCode process, so a daemon cannot write to it"
                    )
                # The process reads the current shell level from the record, not this potentially stale row.
                kept: _ResumeOptions = {}
                if chosen.harness == HARNESS_ZETTCODE and chosen.effort:
                    kept["effort"] = chosen.effort
                if chosen.name:
                    kept["name"] = chosen.name
                if chosen.system_prompt:
                    kept["system_prompt"] = chosen.system_prompt
                if from_history:
                    kept["harness"] = HARNESS_ZETTCODE  # The registry may have changed since this row was read.
                # External records name the effective model, not a new model request. The journal owns reopening.
                model = (chosen.model or None) if not from_history and chosen.harness == HARNESS_ZETTCODE else None
                started = await spawn_daemon(workspace, model=model, resume=session_id, **kept)
            except Exception as error:  # noqa: BLE001 - the page says what happened, whatever it was
                text = str(error)
                # The store has no such session: a daemon that never held a conversation leaves none (an empty one is
                # removed when it closes), and a record whose workspace no longer holds it reads the same. The words
                # are the engine's, reached through the daemon's log, so this is a match on a message, not a type.
                note = (
                    "nothing to resume: its session is not stored in that workspace"
                    if "Unknown session" in text
                    else text
                )
            else:
                note = f"started {started.session_id[:8]}"
                if from_history:
                    note += "; it is on the Daemons tab now"  # the row leaves this tab: the spawn wrote a record
            await self._refresh(page, client)
        finally:
            self._starting.discard(session_id)
        page.note(note)

    async def _read(self, client: object, *, history: bool = False) -> HubData:
        """Read the broker's roster and graph, the daemon records, running or not, and the stored
        sessions of this workspace that nothing accounts for (the History tab).

        The stored sessions also name a session the graph has a line to that is no longer in the roster; the Sessions
        tab lists what is running and nothing else, and the Daemons tab records and nothing else. A reading for the
        Graph tab does not read the stored conversations' branch counters: ``history=True`` asks for those, which the
        page does when its History tab is first shown, so opening the page does not parse the store's conversations.
        """
        from zettcode.sdk.daemons import list_daemons

        clock = time.strftime("%H:%M:%S")
        now = time.time()
        began = last = time.perf_counter()
        read_at = time.monotonic()
        steps: list[tuple[str, int]] = []

        def lap(name: str) -> None:
            nonlocal last
            if name not in STEPS:
                raise ValueError(f"{name!r} is not a step of a reading: add it to STEPS, with its letter")
            now = time.perf_counter()
            steps.append((name, round((now - last) * 1000)))
            last = now

        peers = tuple(
            Peer(
                handle=peer.handle,
                title=peer.title,
                status=peer.status,
                workspace=peer.workspace,
                kind=peer.kind,
                session_id=peer.session_id,
                work_started_at=getattr(peer, "work_started_at", None),
                started_at=getattr(peer, "started_at", None),
                harness=getattr(peer, "harness", HARNESS_ZETTCODE),
                model=getattr(peer, "model", None),
                context_tokens=getattr(peer, "context_tokens", None),
                context_window=getattr(peer, "context_window", None),
                branch_cache=getattr(peer, "branch_cache", None),
                session_cache=getattr(peer, "session_cache", None),
                input_tokens=getattr(peer, "input_tokens", None),
                output_tokens=getattr(peer, "output_tokens", None),
                output_rate=getattr(peer, "output_rate", None),
                requests=getattr(peer, "requests", None),
            )
            for peer in client.peers()  # type: ignore[attr-defined]
        )
        lap("peers")
        note = ""
        try:
            me = client.session.id  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - a client with no session still has a roster to show
            me = ""

        # Run independent I/O stages (daemon scan, stored session listing, and broker graph) concurrently.
        async def _load_daemons() -> tuple[tuple[Any, ...], int]:
            t0 = time.perf_counter()
            infos = tuple(await asyncio.to_thread(list_daemons))
            return infos, round((time.perf_counter() - t0) * 1000)

        async def _load_sessions() -> tuple[Sequence[Any], int]:
            t0 = time.perf_counter()
            try:
                rows: Sequence[Any] = await client.sessions.list(limit=OFFLINE_LIMIT + 1, repair=False)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 - a store that cannot be read costs only the names of sessions that are gone
                rows = ()
            return rows, round((time.perf_counter() - t0) * 1000)

        async def _load_graph() -> tuple[dict[str, Any], set[str] | None, int | None, bool, str, int]:
            t0 = time.perf_counter()
            try:
                g, o, s = await _recent_graph(client, me)
                return g, o, s, True, "", round((time.perf_counter() - t0) * 1000)
            except Exception as error:  # noqa: BLE001 - without a broker the picture is empty, the lists still work
                return (
                    {},
                    None,
                    None,
                    False,
                    f"the message graph cannot be read: {error}",
                    round((time.perf_counter() - t0) * 1000),
                )

        (
            (daemon_infos, daemons_ms),
            (listed, sessions_ms),
            (graph, only, seen, graph_ok, graph_note, graph_ms),
        ) = await asyncio.gather(_load_daemons(), _load_sessions(), _load_graph())
        if graph_note:
            note = note or graph_note
        daemons = tuple(
            Daemon(
                session_id=info.session_id,
                label=info.name or info.title or "",
                status=info.status,
                model=info.model or "",
                workspace=str(info.workspace or ""),
                name=info.name or "",
                title=info.title or "",
                effort=info.effort or "",
                permission=info.permission or "",
                system_prompt=info.system_prompt or "",
                # The record's own last write; a record that never wrote one has nothing, and `started_at` is the
                # record's birth, not a change to it.
                activity=info.updated_at,
                work_started_at=getattr(info, "work_started_at", None),
                started_at=info.started_at,
                parent_session_id=info.parent_session_id,
                harness=getattr(info, "harness", HARNESS_ZETTCODE),
                context_tokens=getattr(info, "context_tokens", None),
                context_window=getattr(info, "context_window", None),
                input_tokens=getattr(info, "input_tokens", None),
                output_tokens=getattr(info, "output_tokens", None),
                output_rate=getattr(info, "output_rate", None),
                requests=getattr(info, "requests", None),
                # Keep the daemon's own snapshot even if its session is later reopened elsewhere.
                branch_cache=getattr(info, "branch_cache", None),
                session_cache=getattr(info, "session_cache", None),
                compaction_max_tokens=getattr(info, "compaction_max_tokens", None),
                requested_model=getattr(info, "requested_model", None) or "",
                requested_effort=getattr(info, "requested_effort", None) or "",
                requested_error=getattr(info, "requested_error", None) or "",
            )
            for info in daemon_infos
        )
        steps.append(("daemons", daemons_ms))
        cut = len(listed) > OFFLINE_LIMIT
        legacy_limited = getattr(listed, "legacy_limited", False)
        moments = {info.id: info.updated_at.timestamp() for info in listed}
        listed = listed[:OFFLINE_LIMIT]
        t_usage = time.perf_counter()
        daemons = await _with_saved_usage(client, daemons)
        steps.append(("sessions", sessions_ms + round((time.perf_counter() - t_usage) * 1000)))
        steps.append(("graph", graph_ms))
        last = time.perf_counter()
        # The reader's own name and title, for the top left: the roster knows both once the session is registered; the
        # client's handle and the stored title stand in before that.
        mine: dict[str, Any] = (
            next((e for e in graph.get("sessions", ()) if str(e.get("session_id", "")) == me), {}) if me else {}
        )
        try:
            handle = str(client.handle)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - a client with no handle still has a page to show
            handle = ""
        me_name = str(mine.get("handle", "")) or handle
        me_title = str(mine.get("title", "")) or next(
            (info.title or "" for info in listed if info.id == me), ""
        )  # The picture is of this workspace: another project's dead daemons are on the Daemons tab, not in it, and a
        # session's own title wins over its daemon's name.
        try:
            here = Path(client.workspace).resolve()  # type: ignore[attr-defined]
        except (AttributeError, OSError, RuntimeError):  # a client with no workspace still has a roster to show
            here = Path.cwd()
        ours = [daemon for daemon in daemons if _is_in(daemon.workspace, here)]
        titles = {info.id: info.title or info.id[:8] for info in listed}
        for daemon in ours:
            titles.setdefault(daemon.session_id, daemon.label or daemon.session_id[:8])
        nodes, links = hub_graph.build(
            graph,
            me=me,
            titles=titles,
            offline=[daemon.session_id for daemon in ours if daemon.status in GONE],
            only=only,
        )
        if not graph_ok:
            # Nothing to say about who talks to whom, so the picture is empty and says why, not a lone stopped box.
            nodes, links = (), ()
        legacy = [row for row in daemons if row.harness == HARNESS_ZETTCODE and row.branch_cache is None]
        daemon_targets = tuple(
            (row.workspace, row.session_id)
            for row in sorted(legacy, key=lambda item: item.activity, reverse=True)[:OFFLINE_LIMIT]
        )
        # When each daemon's row last changed: the record's newest write, or its session's conversation when that is
        # newer (a turn writes the state at its start and end, and the conversation keeps changing in between).
        daemons = tuple(
            dataclasses.replace(daemon, activity=max(daemon.activity, moments.get(daemon.session_id, 0.0)))
            if daemon.harness == HARNESS_ZETTCODE and _is_in(daemon.workspace, here)
            else daemon
            for daemon in daemons
        )
        # Offline: the stored sessions of this workspace that nothing accounts for — not the reader's own, not in the
        # roster, and not the session of any daemon record (which has its row already, running or stopped). They are
        # the History tab's, kept out of `daemons`, and sorted there by when their conversation last changed.
        # Who is in the roster is the live graph's word, and the Sessions tab, the picture and the offline rows all take
        # it from there: a peer that has just disconnected lingers in the client's cache, and one tab would call a
        # session idle while another called it offline. The cached peers stand in only when the graph could not be read.
        if graph_ok:
            peers = tuple(
                Peer(
                    handle=str(entry.get("handle", "")),
                    title=str(entry.get("title", "")),
                    status=str(entry.get("status", "")),
                    workspace=str(entry.get("workspace", "")),
                    kind=str(entry.get("kind", "")),
                    session_id=str(entry.get("session_id", "")),
                    work_started_at=entry.get("work_started_at"),
                    started_at=entry.get("started_at"),
                    harness=str(entry.get("harness") or HARNESS_ZETTCODE),
                    model=entry.get("model"),
                    context_tokens=entry.get("context_tokens"),
                    context_window=entry.get("context_window"),
                    branch_cache=BranchCache.from_wire(entry.get("branch_cache")),
                    session_cache=SessionCache.from_wire(entry.get("session_cache")),
                    input_tokens=entry.get("input_tokens"),
                    output_tokens=entry.get("output_tokens"),
                    output_rate=entry.get("output_rate"),
                    requests=entry.get("requests"),
                )
                for entry in graph.get("sessions", ())
                if str(entry.get("session_id", "")) != me
            )
        # What a running session last did, by id: a message it sent or was sent through the broker, or its
        # conversation changing in this workspace's store. A session of another workspace has only the broker's word,
        # and one that has done neither is left without a time, which the table shows as such.
        traffic = _traffic(graph)
        peers = tuple(
            dataclasses.replace(
                peer,
                activity=max(
                    moments.get(peer.session_id, 0.0)
                    if peer.harness == HARNESS_ZETTCODE and (not peer.workspace or _is_in(peer.workspace, here))
                    else 0.0,
                    traffic.get(peer.session_id, 0.0),
                ),
            )
            for peer in peers
        )
        roster = {
            peer.session_id
            for peer in peers
            if peer.harness == HARNESS_ZETTCODE and (not peer.workspace or _is_in(peer.workspace, here))
        }
        accounted = {me, *roster, *(row.session_id for row in ours if row.harness == HARNESS_ZETTCODE)}
        offline_ids = [info.id for info in listed if info.id not in accounted]
        offline_stats: dict[str, Any] = {}
        if offline_ids:
            if history:
                offline_stats = await _fetch_session_stats(client, offline_ids)
            else:
                graph_ids = {node.key for node in nodes}
                graph_offline_ids = [sid for sid in offline_ids if sid in graph_ids]
                if graph_offline_ids:
                    offline_stats = await _fetch_session_stats(client, graph_offline_ids)
        offline = tuple(
            Daemon(
                session_id=info.id,
                label=info.title or "",
                status=OFFLINE,
                model=getattr(info, "model", None) or "",
                context_tokens=getattr(info, "context_tokens", None),
                context_window=getattr(info, "context_window", None),
                workspace=str(here),
                title=info.title or "",
                activity=moments.get(info.id, 0.0),
                input_tokens=stat.input_tokens if (stat := offline_stats.get(info.id)) is not None else None,
                output_tokens=stat.output_tokens if stat is not None else None,
                output_rate=getattr(stat, "tokens_per_second", None) if stat is not None else None,
                requests=stat.requests if stat is not None else None,
            )
            for info in listed
            if info.id not in accounted
        )
        offline, daemons = await _with_branch_cache(client, offline, daemons, daemon_targets, history=history)
        external_links = await asyncio.to_thread(_read_external_links)
        if graph_ok or external_links:
            nodes, links = _enrich_graph(
                nodes,
                links,
                peers=peers,
                daemons=daemons,
                external_links=external_links,
                now=now,
            )
        lap("build")
        return HubData(
            peers=peers,
            daemons=daemons,
            stored=offline,
            note=note,
            nodes=nodes,
            links=links,
            external_links=external_links,
            graph_ok=graph_ok,
            total_nodes=seen,
            me_name=me_name,
            me_title=me_title,
            me_id=me,
            offline_cut=cut,
            offline_legacy_limited=legacy_limited,
            history_cached=history,
            now=now,
            read_at=read_at,
            began=clock,
            took=round((time.perf_counter() - began) * 1000),
            steps=tuple(steps),
        )


def _usage_target(daemon: Daemon) -> tuple[str, str] | None:
    """Return the saved index to look a daemon's context up in, when the record reports no context at all."""
    if daemon.harness != HARNESS_ZETTCODE or (daemon.context_tokens or 0) > 0:
        return None
    if not Path(daemon.workspace).is_absolute() or not full_session_id(daemon.session_id):
        return None
    return daemon.workspace, daemon.session_id


def _saved_context(daemon: Daemon, saved: SavedSessionUsage) -> tuple[tuple[int, int] | None, str]:
    count, window = saved.context_tokens, saved.context_window
    if count is None or window is None:
        return None, "No complete context reading in saved session metadata"
    if not daemon.model or not saved.model:
        return None, "Cannot match saved context: model not known"
    if daemon.model != saved.model or ((daemon.context_window or 0) > 0 and daemon.context_window != window):
        return None, "Saved context was for a different model or context window"
    if saved.context_outdated:
        return None, "Conversation changed after the saved context snapshot"
    source = "Last saved context snapshot (not a live reading)"
    if not saved.context_verified:
        source += "\nFreshness cannot be verified for this older snapshot"
    return (count, window), source


async def _with_saved_usage(client: object, daemons: tuple[Daemon, ...]) -> tuple[Daemon, ...]:
    """Project a saved context reading onto rows whose record reports none, and nothing else.

    CACHE has its own branch report and transcript recovery. Never substitute the lifetime tally from metadata.
    """
    keys = tuple(_usage_target(daemon) for daemon in daemons)
    # Most recently active rows first, so the cap keeps what the reader is looking at. The SDK lists newest records
    # first only by start time, and the rows the page shows are ordered by activity.
    by_activity = sorted(zip(daemons, keys, strict=True), key=lambda pair: pair[0].activity, reverse=True)
    distinct = dict.fromkeys(key for _, key in by_activity if key is not None)
    # One direct probe per distinct target, never a workspace scan.
    targets = tuple(distinct)[:SAVED_USAGE_LIMIT]
    attempted = set(targets)
    saved: dict[tuple[str, str], SavedSessionUsage] = {}
    read_failed = False
    if targets:
        try:
            saved = await client.sessions.saved_usage(targets)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - keep the daemon records when the optional index cannot be read
            read_failed = True
    rows = []
    for daemon, key in zip(daemons, keys, strict=True):
        if daemon.context_tokens is not None and (daemon.harness != HARNESS_ZETTCODE or daemon.context_tokens > 0):
            rows.append(daemon)
            continue
        if daemon.harness != HARNESS_ZETTCODE:
            reason = "Not reported by this external harness"
        elif key is None:
            reason = "No absolute workspace or full session ID in the daemon record"
        elif key not in attempted:
            reason = "Saved usage lookup limit reached on this refresh"
        elif read_failed:
            reason = "Could not read saved session usage"
        else:
            reason = "No trusted saved session metadata for this workspace and session ID"
        context, context_source = None, reason
        if key is not None and (snapshot := saved.get(key)) is not None:
            context, context_source = _saved_context(daemon, snapshot)
        rows.append(dataclasses.replace(daemon, saved_context=context, context_source=context_source))
    return tuple(rows)


async def _fetch_session_stats(client: object, session_ids: Sequence[str]) -> dict[str, Any]:
    """Fetch capped ledger stats keyed by session id, tolerating absent or failing clients."""
    stats_fn = getattr(client, "session_stats", None)
    if not session_ids or not callable(stats_fn):
        return {}
    try:
        fetched = await stats_fn(list(session_ids)[:SAVED_USAGE_LIMIT])
    except Exception:  # noqa: BLE001 - optional ledger stats must not block Hub loading
        return {}
    return {row.id: row for row in fetched if getattr(row, "id", None)}


async def _history_stats(client: object, rows: Sequence[Daemon]) -> dict[str, Any]:
    """Read capped ledger stats for offline History rows."""
    return await _fetch_session_stats(client, [row.session_id for row in rows])


def _history_stats_rows(rows: tuple[Daemon, ...], stats: Mapping[str, Any]) -> tuple[Daemon, ...]:
    """Attach ledger totals and decode speed onto offline History rows."""
    if not stats:
        return rows
    return tuple(
        dataclasses.replace(
            row,
            input_tokens=stat.input_tokens,
            output_tokens=stat.output_tokens,
            output_rate=getattr(stat, "tokens_per_second", None),
            requests=stat.requests,
        )
        if (stat := stats.get(row.session_id)) is not None
        else row
        for row in rows
    )


async def _history_caches(client: object, rows: Sequence[Daemon]) -> dict[str, BranchCache] | None:
    """Return the stored rows' selected-branch counters, or ``None`` when the optional reading fails."""
    ids = tuple(row.session_id for row in rows)
    if not ids:
        return {}
    try:
        history, _ = await client.sessions.saved_branch_cache(ids, ())  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - an optional local reading must not blank the Hub
        return None
    return history


def _history_cache_rows(rows: tuple[Daemon, ...], history: Mapping[str, BranchCache]) -> tuple[Daemon, ...]:
    """Put selected-branch counters read for the History tab on the stored rows they belong to."""
    return tuple(
        dataclasses.replace(
            row,
            branch_cache=history.get(row.session_id),
            cache_note=(
                "Saved selected conversation branch"
                if row.session_id in history
                else "No recoverable selected-branch cache counters in this refresh"
            ),
        )
        for row in rows
    )


def _kept_history_cache(rows: tuple[Daemon, ...], previous: tuple[Daemon, ...]) -> tuple[Daemon, ...]:
    """Keep the stored rows' branch counters and ledger stats when a reading did not ask History for them again."""
    cached = {row.session_id: row for row in previous}
    return tuple(
        dataclasses.replace(
            row,
            branch_cache=old.branch_cache,
            cache_note=old.cache_note,
            input_tokens=row.input_tokens if row.input_tokens is not None else old.input_tokens,
            output_tokens=row.output_tokens if row.output_tokens is not None else old.output_tokens,
            output_rate=row.output_rate if row.output_rate is not None else old.output_rate,
            requests=row.requests if row.requests is not None else old.requests,
        )
        if (old := cached.get(row.session_id)) is not None
        else row
        for row in rows
    )


async def _with_branch_cache(
    client: object,
    offline: tuple[Daemon, ...],
    daemons: tuple[Daemon, ...],
    targets: Sequence[tuple[str, str]],
    *,
    history: bool = True,
) -> tuple[tuple[Daemon, ...], tuple[Daemon, ...]]:
    stored: dict[str, BranchCache] = {}
    saved: dict[tuple[str, str], BranchCache] = {}
    history_ids = tuple(row.session_id for row in offline) if history else ()
    if history_ids or targets:
        try:
            stored, saved = await client.sessions.saved_branch_cache(  # type: ignore[attr-defined]
                history_ids, targets
            )
        except Exception:  # noqa: BLE001 - an optional local reading must not blank the Hub
            pass
    if history:
        offline = _history_cache_rows(offline, stored)
    else:
        offline = tuple(
            dataclasses.replace(row, branch_cache=None, cache_note=HISTORY_CACHE_PENDING) for row in offline
        )
    daemons = tuple(
        dataclasses.replace(row, cache_note="Daemon's last reported branch snapshot")
        if row.branch_cache is not None
        else dataclasses.replace(row, branch_cache=cache, cache_note="Saved conversation branch (not a daemon report)")
        if (cache := saved.get((row.workspace, row.session_id))) is not None and row.harness == HARNESS_ZETTCODE
        else row
        for row in daemons
    )
    return offline, daemons


async def _recent_graph(client: object, me: str) -> tuple[dict[str, Any], set[str] | None, int | None]:
    """Return the broker's graph over the recent past, the sessions to draw, and how many it has recorded.

    The picture is of what is happening now: the newest :data:`~zettcode.commands.hub_graph.WINDOW_STEP` one-to-one
    messages, and one more step while that stretch would name fewer sessions than
    :data:`~zettcode.commands.hub_graph.MAX_NODES`. Three things end the widening: enough sessions to fill the
    picture, the beginning of the stored messages, and :data:`~zettcode.commands.hub_graph.MAX_STRETCH` — the last one
    because a hub where the newest thousand messages still name two sessions must not be read to the start of its
    file, one step at a time, on every refresh.

    It also ends as soon as the stretch names every session the broker has recorded: no wider stretch can add one, so
    a hub of two talkers costs one reading instead of thousands.

    The reader's own session counts towards "enough" although it is added whether the stretch touched it or not: the
    picture has a seat for it in the middle, and a stretch that fills the ring around it is a full picture.

    The sessions to draw are the ends of those lines, the reader's own — drawn whether or not it has said anything
    lately — and every session working now, which is the one kind of news a stretch of old messages cannot carry. Those
    are ranked next after the reader's own, so a full picture gives up its quietest talker rather than the session its
    reader is watching — but only for :data:`~zettcode.commands.hub_graph.WORKING_SEATS` of them: past that a working
    session is one more candidate for the seats the traffic is already filling. A broker too old to know ``window``
    answers without it, and all three come back empty: what it sends is the whole history, and the picture is the one
    that page drew before.

    Raises:
        Whatever the client raises when the broker cannot be read, which the reading counts as an empty picture.
    """
    size = hub_graph.WINDOW_STEP
    while True:
        graph: dict[str, Any] = await client.traffic_graph(window=size, brief=True)  # type: ignore[attr-defined]
        report = graph.get("window")
        if not isinstance(report, Mapping):
            # No word on the stretch: a broker too old to know it sent the whole history, and the picture is every
            # session it names, as it always was.
            return graph, None, None
        touched = {
            str(end) for edge in graph.get("edges", ()) for end in (edge.get("a"), edge.get("b")) if end is not None
        }
        if me:
            touched.add(me)
        seen = report.get("sessions")
        seen = seen if isinstance(seen, int) and not isinstance(seen, bool) else 0
        enough = len(touched) >= (min(hub_graph.MAX_NODES, seen) if seen else hub_graph.MAX_NODES)
        if enough or not report.get("more") or size >= hub_graph.MAX_STRETCH:
            working = {
                str(entry.get("session_id"))
                for entry in graph.get("sessions", ())
                if isinstance(entry, Mapping) and entry.get("status") == "working" and entry.get("session_id")
            }
            return graph, touched | working, seen or None
        size += hub_graph.WINDOW_STEP


async def _open_elsewhere(client: object, session_id: str, workspace: str) -> bool:
    """Return whether another process has the session open, asked of the SDK on a thread (it takes a file lock for an
    instant to find out). A client that cannot be asked is not a reason to refuse a start: a daemon that cannot write
    to its session refuses by itself, and says why."""
    try:
        return bool(
            await asyncio.to_thread(client.sessions.open_elsewhere, session_id, workspace=workspace)  # type: ignore[attr-defined]
        )
    except Exception:  # noqa: BLE001 - see above
        return False


def _tail(text: str, width: int) -> str:
    """Return the last ``width`` columns of ``text``, with an ellipsis in front where the head was cut.

    Columns, not characters: a wide glyph is two. What is typed ends at the cursor, so the end is what has to stay.
    """
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    kept: list[str] = []
    used = 1  # the ellipsis
    for character in reversed(text):
        step = display_width(character)
        if used + step > width:
            break
        kept.append(character)
        used += step
    return "\u2026" + "".join(reversed(kept))


@lru_cache(maxsize=1024)
def _is_in_at(workspace: str, here: Path, cwd: str) -> bool:
    """Return whether a daemon's workspace is the reader's, for one working directory."""
    try:
        return bool(workspace) and Path(workspace).expanduser().resolve() == here
    except (OSError, RuntimeError):
        return False


def _is_in(workspace: str, here: Path) -> bool:
    """Return whether a daemon's workspace is the reader's, remembered by its expanded path (and cwd when relative).

    A ``~`` path is keyed by what it expanded to, since that expansion reads ``HOME``; a relative path is keyed
    with the working directory it resolves against.
    """
    if not workspace:
        return False
    try:
        expanded = Path(workspace).expanduser()
    except (OSError, RuntimeError):
        return False
    cwd = ""
    if not expanded.is_absolute():
        try:
            cwd = os.getcwd()
        except OSError:
            cwd = ""
    return _is_in_at(str(expanded), here, cwd)


_is_in.cache_clear = _is_in_at.cache_clear  # type: ignore[attr-defined]
_is_in.cache_info = _is_in_at.cache_info  # type: ignore[attr-defined]


def _traffic(graph: Mapping[str, Any]) -> dict[str, float]:
    """Return, by session id, the newest moment each session took part in a message the broker remembers.

    Three places say it and all are used: ``recent``, the newest messages of any kind; ``last``, when each session last
    took part in a one-to-one message over the whole history, which is what the broker sends when the picture is a
    slice of the recent past; and ``edges``, whose ``last`` is the newest message of each pair, which is all an older
    broker sends. A group's message names the group in ``to`` and no session, so the sessions that took it are read
    from ``recipients``; without that, every member of a busy group would look quieter than it is. Anything that is not
    the shape the broker's protocol describes is skipped rather than believed: this reads a page, and a page is not a
    reason to fail one.
    """
    newest: dict[str, float] = {}

    def note(session_id: object, when: object) -> None:
        if not isinstance(session_id, str) or not session_id:
            return
        if not isinstance(when, (int, float)) or isinstance(when, bool):
            return
        newest[session_id] = max(newest.get(session_id, 0.0), float(when))

    messages = graph.get("recent", ())
    for message in messages if isinstance(messages, (list, tuple)) else ():
        if not isinstance(message, Mapping):
            continue
        when = message.get("ts")
        sender = message.get("from")
        note(sender.get("session_id") if isinstance(sender, Mapping) else None, when)
        recipient = message.get("to")
        note(recipient.get("session_id") if isinstance(recipient, Mapping) else None, when)
        # A group's message names the group rather than a session in `to`; the sessions that took it are here.
        takers = message.get("recipients")
        for taker in takers if isinstance(takers, (list, tuple)) else ():
            note(taker, when)
    last = graph.get("last")
    for session_id, when in last.items() if isinstance(last, Mapping) else ():
        note(session_id, when)
    edges = graph.get("edges", ())
    for edge in edges if isinstance(edges, (list, tuple)) else ():
        if not isinstance(edge, Mapping):
            continue
        note(edge.get("a"), edge.get("last"))
        note(edge.get("b"), edge.get("last"))
    return newest
