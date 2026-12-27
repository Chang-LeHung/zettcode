"""The ordered list of entries, and the bookkeeping every verb on it shares.

Whatever the transcript does to the conversation comes down to four things: put an
entry in, change one, drop the old ones, and tell the view what moved. This is the
part that is the same for all of them, and nothing here knows what a tool call or an
answer is — the verbs that do are the mixins in this package, each of which inherits
:class:`EntryLog` to be type-checked against the surface it shares with the rest.

It holds exactly one rule about order, because the list cannot be kept without it:
while a request runs, its wait row is the last entry, and everything new lands above.
"""

from __future__ import annotations

from typing import TypeVar
from weakref import WeakKeyDictionary

from zettcode.plugin_api.entries import Entry, ThinkingEntry, ToolEntry, WaitEntry

#: The entry subtype an add/look-up call works with, pinned by the caller.
E = TypeVar("E", bound=Entry)

#: Smallest batch a trim drops, so the list shift and the view rebuild that
#: follow a trim are paid once per several appends instead of per append. The
#: real batch is a share of the cap, so a large cap trims off more at a time.
MIN_TRIM_SLACK = 8

#: Share of the cap the list may grow past before a trim: 1/32 of it. Small caps
#: keep a proportionally small overrun, large caps trim fewer times.
TRIM_SLACK_SHARE = 32


class EntryLog:
    """An ordered list of entries that knows what changed in it since it was last read.

    Attributes:
        entries: The conversation, oldest first.
        version: Moves whenever anything in the list changed, which is what a view
            compares to know it has to look again.
        max_entries: How many entries are kept for display.
    """

    def __init__(self, *, max_entries: int) -> None:
        """Start an empty list that keeps at most ``max_entries`` entries on display.

        Args:
            max_entries: Conversation entries kept for display; older ones are
                dropped, while the session file keeps the whole tree. Must be
                positive.
        """
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.entries: list[Entry] = []
        self.expanded_groups: set[int] = set()
        self.max_entries = max_entries
        self._trim_threshold = max_entries + max(MIN_TRIM_SLACK, max_entries // TRIM_SLACK_SHARE)
        self.version = 0
        #: Ids of the tool rows that have a body to fold; kept in step with add, change, remove and trim so the
        #: status line can ask in O(1) whether Ctrl+O has anything to fold without walking the transcript.
        self._foldable_ids: set[int] = set()
        #: Currently open reasoning/compaction row so ``complete_thinking()`` is O(1) on every text delta.
        self._open_thinking: ThinkingEntry | None = None
        #: Latest tool entry per ``call_id`` so ``complete_tool`` and ``restate_tool``
        #: resolve in O(1) instead of reverse-scanning the whole log.
        self._tools_by_call_id: dict[str, ToolEntry] = {}
        #: Full untruncated external tool arguments keyed by ``call_id`` while running.
        self._external_tool_raw_args: dict[str, dict[str, object]] = {}
        #: ``call_id``s whose external tool title was explicitly set by a ``ToolUpdate``.
        self._external_tool_custom_titles: set[str] = set()
        self._next_id = 1
        # A resumed external session can explicitly load more of its saved prefix.
        self._history_entries = 0
        # Where the current request's own rows begin: the wait row is opened
        # against the content already there, and everything above it until the
        # next request is this request's work. The animation walks this range
        # and no further, so a step's cost follows the request, not the session.
        self._turn_from = 0
        # Earliest entry touched since the view last took the mark, so it can
        # re-measure only the changed suffix instead of the whole transcript.
        self._dirty_from: int | None = None
        # Exact entry indices modified in place when no structural list mutation
        # (insert, remove, trim, replace, clear) occurred since the last sync.
        self._dirty_exact: set[int] = set()
        self._dirty_structural = False
        # Per-view TranscriptSource cache owned by this transcript and keyed weakly by view
        # so dropping either the transcript or the view releases the cached source cleanly.
        self._view_sources: WeakKeyDictionary[object, object] = WeakKeyDictionary()

    # -- telling the view what moved ------------------------------------------
    def take_dirty(self) -> int | None:
        """Return the earliest changed entry index and reset the mark.

        A view calls this once per version and rebuilds its line boundaries
        from that index on; everything before it is unchanged and can be kept.
        The mark is consumed rather than merely read so a later append starts
        from the new tail instead of the oldest edit ever made. ``None`` means
        no precise mark is available and the caller should rebuild in full.
        """
        return self.take_dirty_changes()[0]

    def take_dirty_changes(self) -> tuple[int | None, set[int] | None]:
        """Return ``(earliest_index, exact_in_place_indices)`` and reset dirty tracking.

        When every change since the last call edited existing entries in place without
        inserting, removing, or trimming, ``exact_in_place_indices`` holds those exact
        indices so the view can re-measure only them and shift prefix offsets in O(N)
        integer additions instead of calling presenters for the entire suffix.
        """
        dirty = self._dirty_from
        exact = set(self._dirty_exact) if not self._dirty_structural and self._dirty_exact else None
        self._dirty_from = None
        self._dirty_exact.clear()
        self._dirty_structural = False
        return dirty, exact

    def _touch(self, index: int, *, in_place: bool = False) -> None:
        """Record that the entry at ``index`` changed, keeping the earliest one."""
        self._dirty_from = index if self._dirty_from is None else min(self._dirty_from, index)
        if in_place:
            if not self._dirty_structural:
                self._dirty_exact.add(index)
        else:
            self._dirty_structural = True
            self._dirty_exact.clear()

    def _touch_entry(self, entry: Entry) -> None:
        """Mark one entry changed in place, checking the tail before searching the list.

        A request pins its wait row at the bottom, so while an answer or reasoning row streams it
        sits one entry above the tail. The tail-first walk finds it in a constant number of reads
        instead of scanning the whole transcript on every delta.
        """
        last = len(self.entries) - 1
        if last >= 0 and self.entries[last] is entry:
            self._touch(last, in_place=True)
            return
        for index in range(last - 1, -1, -1):
            if self.entries[index] is entry:
                self._touch(index, in_place=True)
                return

    def _changed(self, entry: Entry) -> None:
        """Say that an entry was edited in place: mark it, and move the version.

        Every verb that changes a row ends here, so the mark and the version cannot
        be updated one without the other.
        """
        self._touch_entry(entry)
        self._note_foldable(entry)
        self.version += 1

    def _note_foldable(self, entry: Entry) -> None:
        """Keep the set of foldable tool rows in step with one entry that was added or changed."""
        if not isinstance(entry, ToolEntry):
            return
        if entry.foldable:
            self._foldable_ids.add(entry.id)
        else:
            self._foldable_ids.discard(entry.id)

    # -- where an entry goes --------------------------------------------------
    def _open_wait(self) -> WaitEntry | None:
        """Return the wait row while it is open, which is what keeps it pinned.

        The row is the last entry for as long as the request runs, so "open"
        and "at the tail" are the same thing: anything that lands below it would
        be something the reader is still waiting for.
        """
        last = self.entries[-1] if self.entries else None
        if isinstance(last, WaitEntry) and last.running:
            return last
        return None

    def _add_index(self) -> int:
        """Return where a new entry belongs: above the pinned wait row, or at the end.

        The one place the pin is written down as an index, so the add path and
        the answer path cannot disagree about where the row sits.
        """
        return len(self.entries) - 1 if self._open_wait() is not None else len(self.entries)

    def _add(self, entry: E) -> E:
        """Add a typed entry above the wait row, or append it when none is open.

        The wait row is pinned to the bottom of the transcript while the request
        runs: reasoning, tool calls, and the answer all land above it, so the one
        line that says work is going on stays where the reader is already
        looking instead of scrolling off with the reply that replaced it.
        """
        self._next_id += 1
        index = self._add_index()
        self._touch(index)
        self.entries.insert(index, entry)
        self._note_foldable(entry)
        if isinstance(entry, ThinkingEntry) and entry.running:
            self._open_thinking = entry
        if isinstance(entry, ToolEntry) and entry.call_id:
            self._tools_by_call_id[entry.call_id] = entry
        self._trim()
        self.version += 1
        return entry

    def _remove(self, entry: Entry) -> None:
        for index, item in enumerate(self.entries):
            if item is entry:
                self.entries.pop(index)
                self._foldable_ids.discard(entry.id)
                if entry is self._open_thinking:
                    self._open_thinking = None
                if (
                    isinstance(entry, ToolEntry)
                    and entry.call_id
                    and self._tools_by_call_id.get(entry.call_id) is entry
                ):
                    del self._tools_by_call_id[entry.call_id]
                    self._external_tool_raw_args.pop(entry.call_id, None)
                    self._external_tool_custom_titles.discard(entry.call_id)
                if index < self._turn_from:
                    self._turn_from -= 1
                self._touch(index)
                self.version += 1
                return

    def _trim(self) -> None:
        """Drop the oldest entries once the display cap is well past.

        Trimming from the front shifts every remaining index, so the render
        view is told to rebuild its boundaries from zero. That rebuild is cheap
        at an unchanged width — cached blocks only re-key — and it happens once
        per trim batch, so the amortized cost per new entry stays flat. The
        store keeps the full conversation; this bounds what is shown.
        """
        start = self._history_entries
        if len(self.entries) - start <= self._trim_threshold:
            return
        dropped = len(self.entries) - start - self.max_entries
        dropped_entries = self.entries[start : start + dropped]
        del self.entries[start : start + dropped]
        alive = {item.id for item in self.entries}
        if self._foldable_ids:
            self._foldable_ids.intersection_update(alive)
        if self._open_thinking is not None and self._open_thinking.id not in alive:
            self._open_thinking = None
        if self._tools_by_call_id:
            for item in dropped_entries:
                if isinstance(item, ToolEntry) and item.call_id and self._tools_by_call_id.get(item.call_id) is item:
                    del self._tools_by_call_id[item.call_id]
                    self._external_tool_raw_args.pop(item.call_id, None)
                    self._external_tool_custom_titles.discard(item.call_id)
        if self.expanded_groups:
            self.expanded_groups.intersection_update(alive)
        self._turn_from = max(start, self._turn_from - dropped)
        self._touch(start)

    def set_max_entries(self, max_entries: int) -> None:
        """Update the display entry limit at runtime and trim immediately if over the new cap."""
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.max_entries = max_entries
        self._trim_threshold = max_entries + max(MIN_TRIM_SLACK, max_entries // TRIM_SLACK_SHARE)
        start = self._history_entries
        if len(self.entries) - start > self.max_entries:
            dropped = len(self.entries) - start - self.max_entries
            dropped_entries = self.entries[start : start + dropped]
            del self.entries[start : start + dropped]
            alive = {item.id for item in self.entries}
            if self._foldable_ids:
                self._foldable_ids.intersection_update(alive)
            if self._open_thinking is not None and self._open_thinking.id not in alive:
                self._open_thinking = None
            if self._tools_by_call_id:
                for item in dropped_entries:
                    if (
                        isinstance(item, ToolEntry)
                        and item.call_id
                        and self._tools_by_call_id.get(item.call_id) is item
                    ):
                        del self._tools_by_call_id[item.call_id]
                        self._external_tool_raw_args.pop(item.call_id, None)
                        self._external_tool_custom_titles.discard(item.call_id)
            if self.expanded_groups:
                self.expanded_groups.intersection_update(alive)
            self._turn_from = max(start, self._turn_from - dropped)
            self._touch(start)
            self.version += 1

    def invalidate_all(self) -> None:
        """Force every cached transcript row to re-present on the next render pass."""
        self._touch(0)
        self.version += 1

    # -- finding and replacing ------------------------------------------------
    def _last(self, entry_type: type[E]) -> E | None:
        """Return the newest entry of one type, or None when there is none."""
        return next((entry for entry in reversed(self.entries) if isinstance(entry, entry_type)), None)

    def entry(self, entry_id: int) -> Entry | None:
        """Return the entry with this id, or None when it has been cleared."""
        return next((item for item in self.entries if item.id == entry_id), None)

    def _find_tool(self, call_id: str) -> ToolEntry | None:
        """Return the newest tool entry matching ``call_id`` in O(1), with a safe fallback."""
        if not call_id:
            return None
        cached = self._tools_by_call_id.get(call_id)
        if cached is not None:
            return cached
        found = next(
            (item for item in reversed(self.entries) if isinstance(item, ToolEntry) and item.call_id == call_id),
            None,
        )
        if found is not None:
            self._tools_by_call_id[call_id] = found
        return found

    def _clear_external_tool_state(self) -> None:
        """Drop all cached external-tool raw arguments and custom-title markers."""
        self._external_tool_raw_args.clear()
        self._external_tool_custom_titles.clear()

    def _prune_external_tool_state(self) -> None:
        """Retain external-tool caches only for call IDs with a currently running tool row."""
        if not self._external_tool_raw_args and not self._external_tool_custom_titles:
            return
        active = {
            item.call_id for item in self.entries if isinstance(item, ToolEntry) and item.call_id and item.running
        }
        for call_id in list(self._external_tool_raw_args):
            if call_id not in active:
                del self._external_tool_raw_args[call_id]
        self._external_tool_custom_titles.intersection_update(active)

    def _rebuild_tool_index(self) -> None:
        """Rebuild the ``call_id`` -> latest ``ToolEntry`` index after a bulk replacement."""
        self._tools_by_call_id = {
            item.call_id: item for item in self.entries if isinstance(item, ToolEntry) and item.call_id
        }

    def clear(self) -> None:
        """Drop every entry, for instance when starting a new session."""
        self.entries.clear()
        self.expanded_groups.clear()
        self._foldable_ids.clear()
        self._open_thinking = None
        self._tools_by_call_id.clear()
        self._clear_external_tool_state()
        self._history_entries = 0
        self._turn_from = 0
        self._dirty_from = 0
        self._dirty_structural = True
        self._dirty_exact.clear()
        self.version += 1

    def replace_history(self, entries: list[Entry]) -> None:
        """Replace the saved prefix, preserving live entries, IDs and the current turn."""
        previous = self._history_entries
        for entry in entries:
            entry.id = self._next_id
            self._next_id += 1
        self.entries[:previous] = entries
        self._foldable_ids = {item.id for item in self.entries if isinstance(item, ToolEntry) and item.foldable}
        self._open_thinking = next(
            (item for item in reversed(self.entries) if isinstance(item, ThinkingEntry) and item.running),
            None,
        )
        self._rebuild_tool_index()
        self._prune_external_tool_state()
        if self.expanded_groups:
            alive = {item.id for item in self.entries}
            self.expanded_groups.intersection_update(alive)
        self._history_entries = len(entries)
        self._turn_from = self._history_entries + max(0, self._turn_from - previous)
        self._dirty_from = 0
        self._dirty_structural = True
        self._dirty_exact.clear()
        self.version += 1

    def replace(self, entries: list[Entry]) -> None:
        """Replace visible entries with the chosen session's rebuilt history."""
        self.entries[:] = entries
        self.expanded_groups.clear()
        self._foldable_ids = {item.id for item in self.entries if isinstance(item, ToolEntry) and item.foldable}
        self._open_thinking = next(
            (item for item in reversed(self.entries) if isinstance(item, ThinkingEntry) and item.running),
            None,
        )
        self._rebuild_tool_index()
        self._clear_external_tool_state()
        self._history_entries = 0
        self._next_id = max((entry.id for entry in entries), default=0) + 1
        # A rebuilt history is all in the past: no request is open in it, so the
        # animation has no range of its own to walk.
        self._turn_from = len(self.entries)
        self._trim()
        self._dirty_from = 0
        self._dirty_structural = True
        self._dirty_exact.clear()
        self.version += 1
