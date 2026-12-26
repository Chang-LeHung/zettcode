"""Opening and closing the rows that can be opened: reasoning and tool output.

This is the one thing the reader does to the transcript rather than the agent. It
changes how a row looks without changing what happened, so it only edits an entry
in place and tells the log it did.
"""

from __future__ import annotations

from typing import Literal, TypeGuard

from zettcode.plugin_api.entries import Entry, ThinkingEntry, ToolEntry
from zettcode.plugin_api.presenters import Presenters, ToolDisplayMode

from .log import EntryLog


class FoldMixin(EntryLog):
    """Expand and collapse the reasoning and tool rows."""

    presenters: Presenters
    expanded_groups: set[int]

    @staticmethod
    def can_toggle(entry: Entry | None) -> TypeGuard[ThinkingEntry | ToolEntry]:
        """Return whether the entry supports expansion and collapse."""
        return isinstance(entry, ThinkingEntry) or (isinstance(entry, ToolEntry) and entry.foldable)

    def toggle(self, entry_id: int) -> bool:
        """Expand or collapse one collapsible entry and report whether it changed.

        Args:
            entry_id: Id from the click or key that triggered the toggle; a
                running tool row, or one with no body, refuses to expand.
        """
        entry = self.entry(entry_id)
        if not self.can_toggle(entry):
            return False
        entry.expanded = not entry.expanded
        if isinstance(entry, ToolEntry) and not entry.expanded:
            entry.scroll_offset = 0
            entry.scroll_edge = None
        self._changed(entry)
        return True

    def scroll_tool(
        self,
        entry_id: int,
        offset: int,
        *,
        edge: Literal["top", "bottom"] | None = None,
    ) -> bool:
        """Scroll an expanded tool block's in-place viewport to ``offset`` and update edge highlight."""
        entry = self.entry(entry_id)
        if not isinstance(entry, ToolEntry) or not entry.expanded or entry.running:
            return False
        clamped = max(0, offset)
        if clamped == entry.scroll_offset and edge == entry.scroll_edge:
            return False
        entry.scroll_offset = clamped
        entry.scroll_edge = edge
        for index, candidate in enumerate(self.entries):
            if candidate.id == entry_id:
                self._touch(index, in_place=True)
                break
        self.version += 1
        return True

    def set_tool_scroll_edge(self, entry_id: int, edge: Literal["top", "bottom"] | None) -> bool:
        """Set or clear the boundary highlight on a scrollable expanded tool entry."""
        entry = self.entry(entry_id)
        if not isinstance(entry, ToolEntry):
            return False
        if edge is not None and (not entry.expanded or entry.running):
            return False
        if entry.scroll_edge == edge:
            return False
        entry.scroll_edge = edge
        for index, candidate in enumerate(self.entries):
            if candidate.id == entry_id:
                self._touch(index, in_place=True)
                break
        self.version += 1
        return True

    def toggle_latest_thinking(self) -> bool:
        """Expand or collapse the newest thinking block."""
        entry = self._last(ThinkingEntry)
        if entry is None:
            return False
        entry.expanded = not entry.expanded
        self._changed(entry)
        return True

    def collapse_thinking_except(self, entry_id: int | None) -> bool:
        """Collapse every expanded thinking block except the one to keep open.

        Args:
            entry_id: Block to leave expanded, or ``None`` to collapse them all.
        """
        changed = False
        for index, entry in enumerate(self.entries):
            if isinstance(entry, ThinkingEntry) and entry.expanded and entry.id != entry_id:
                entry.expanded = False
                self._touch(index, in_place=True)
                changed = True
        if changed:
            self.version += 1
        return changed

    def expand_group(self, group_id: int) -> bool:
        """Expand one collapsed tool group in compact mode so its entries appear individually."""
        if self.presenters.tool_display is not ToolDisplayMode.COMPACT:
            return False
        if group_id in self.expanded_groups:
            return False
        self.expanded_groups.add(group_id)
        index = next((idx for idx, entry in enumerate(self.entries) if entry.id == group_id), 0)
        self._touch(index)
        self.version += 1
        return True

    def set_tool_display(self, mode: ToolDisplayMode) -> bool:
        """Switch the transcript's tool display mode and report whether it changed."""
        if self.presenters.tool_display is mode:
            return False
        self.presenters = self.presenters.with_tool_display(mode)
        self.expanded_groups.clear()
        if mode is ToolDisplayMode.COMPACT:
            for entry in self.entries:
                if isinstance(entry, ToolEntry) and entry.expanded:
                    entry.expanded = False
                    entry.scroll_offset = 0
                    entry.scroll_edge = None
        self.version += 1
        return True

    def toggle_tool_display(self) -> ToolDisplayMode:
        """Toggle between compact single-line tool rows and detailed preview rows."""
        next_mode = (
            ToolDisplayMode.DETAILED
            if self.presenters.tool_display is ToolDisplayMode.COMPACT
            else ToolDisplayMode.COMPACT
        )
        self.set_tool_display(next_mode)
        return next_mode
