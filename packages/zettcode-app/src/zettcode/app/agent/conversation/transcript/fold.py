"""Opening and closing the rows that can be opened: reasoning and tool output.

This is the one thing the reader does to the transcript rather than the agent. It
changes how a row looks without changing what happened, so it only edits an entry
in place and tells the log it did.
"""

from __future__ import annotations

from typing import TypeGuard

from zettcode.plugin_api.entries import Entry, ThinkingEntry, ToolEntry

from .log import EntryLog


class FoldMixin(EntryLog):
    """Expand and collapse the reasoning and tool rows."""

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
        self._changed(entry)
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
                self._touch(index)
                changed = True
        if changed:
            self.version += 1
        return changed
