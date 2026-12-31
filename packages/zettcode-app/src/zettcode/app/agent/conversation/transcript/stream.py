"""What the model produces as it arrives: reasoning, a compaction, an answer, tool calls.

Each of these is a row that grows while a request runs, or opens when the agent starts
something and closes when it reports back. They land above the wait row (the log's
rule), and a tool's result ends by telling the reader that work continues, which is
why this builds on :class:`~.turn.TurnMixin` rather than on the log alone.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from zettcode.plugin_api.entries import (
    EntryKind,
    EntryStatus,
    MarkdownEntry,
    ReadEntry,
    ShellEntry,
    TaskEntry,
    TextEntry,
    ThinkingEntry,
    ToolEntry,
)
from zettcode.presenters.text import COMPACTING_LABEL, limit_output

from ..external_tools import open_external_tool
from ..rendering import ANSWER, THINKING, Renderers, argument
from .turn import TurnMixin


class StreamMixin(TurnMixin):
    """Open, grow, and close the rows that carry the agent's output."""

    #: Chain that phrases tool rows and shapes streamed text; set by :class:`~.Transcript`.
    renderers: Renderers
    clock: Callable[[], float]

    # -- reasoning ------------------------------------------------------------
    def restore_thinking(self, text: str, duration_ns: int | None) -> None:
        """Append completed reasoning from one stored assistant response."""
        duration = duration_ns / 1_000_000_000 if duration_ns is not None else None
        self._add(
            ThinkingEntry(
                id=self._next_id,
                text=self.renderers.text(THINKING, text, opening=True),
                status=EntryStatus.COMPLETED,
                duration=duration,
            )
        )

    def start_thinking(self) -> ThinkingEntry:
        """Open a reasoning row, which lands above the wait row below it.

        The wait row is not turned into this one: it stays where it is, saying
        that a model call is still running, and the reasoning grows above it.
        """
        current = self._open_thinking
        if current is not None and current.running:
            return current
        return self._add(ThinkingEntry(id=self._next_id, started_at=self.clock()))

    def append_thinking(self, delta: str) -> None:
        """Append a reasoning delta to the running thinking block."""
        entry = self.start_thinking()
        entry.text += self.renderers.text(THINKING, delta, opening=not entry.text)
        self._changed(entry)

    def complete_thinking(self) -> None:
        """Close the running thinking block and stamp its elapsed time."""
        entry = self._open_thinking
        if entry is None:
            return
        self._open_thinking = None
        if not entry.running:
            return
        entry.finish(EntryStatus.COMPLETED, self.clock())
        self._changed(entry)

    def restore_compaction(self, text: str) -> ThinkingEntry:
        """Append a restored compaction boundary and its collapsible summary from stored history."""
        self._add(TextEntry(id=self._next_id, kind=EntryKind.ANNOUNCEMENT, text="Context compacted"))
        return self._add(
            ThinkingEntry(
                id=self._next_id,
                title=COMPACTING_LABEL,
                text=text,
                status=EntryStatus.COMPLETED,
            )
        )

    # -- compaction -----------------------------------------------------------
    def start_compaction(self) -> ThinkingEntry:
        """Open the row that shows the summarizer working.

        A compaction is a model call streamed back like any other, so it gets
        the same row as reasoning — marker, and timer included — under its own
        label. The two never borrow each other's row: a compaction that happens
        between reasoning spans keeps its text out of the thinking one.
        """
        current = self._open_thinking
        if current is not None and current.running and current.title == COMPACTING_LABEL:
            return current
        return self._add(
            ThinkingEntry(
                id=self._next_id,
                title=COMPACTING_LABEL,
                started_at=self.clock(),
            )
        )

    def append_compaction(self, delta: str) -> None:
        """Append one summary fragment to the running compaction row."""
        row = self.start_compaction()
        row.text += delta
        self._changed(row)

    def complete_compaction(self, text: str = "") -> None:
        """Close the running compaction row and stamp its elapsed time.

        Args:
            text: What to leave in place of the streamed summary, when the pass
                ended before writing one — a stop, for example. The row is
                expanded so the note is on its face rather than in a fold.
        """
        row = self._open_thinking
        if row is None or row.title != COMPACTING_LABEL or not row.running:
            return
        self._open_thinking = None
        if text:
            row.text = text
            row.expanded = True
        row.finish(EntryStatus.COMPLETED, self.clock())
        self._changed(row)

    # -- the answer -----------------------------------------------------------
    def append_answer(self, delta: str) -> None:
        """Stream a delta into the answer block, opening one if needed.

        The wait row stays open below it: the answer is being written, not
        finished, and the pinned row is how that still reads while it streams.
        """
        # The answer is the entry the reply is writing into: the tail, or the
        # one the pinned wait row sits under.
        index = self._add_index() - 1
        current = self.entries[index] if index >= 0 else None
        if not isinstance(current, MarkdownEntry) or current.kind is not EntryKind.ANSWER:
            current = MarkdownEntry(id=self._next_id, kind=EntryKind.ANSWER)
            self._add(current)
        delta = self.renderers.text(ANSWER, delta, opening=not current.text)
        current.markdown.append(delta)
        current.text += delta
        self._changed(current)

    def preview_answer(self, row: MarkdownEntry | None, delta: str | None) -> MarkdownEntry | None:
        """Grow a disposable answer row without modifying committed text."""
        if delta is None:
            if row is not None:
                self._remove(row)
            return None
        if row is None:
            row = self._add(MarkdownEntry(id=self._next_id, kind=EntryKind.ANSWER))
        self.heard()
        delta = self.renderers.text(ANSWER, delta, opening=not row.text)
        row.markdown.append(delta)
        row.text += delta
        self._changed(row)
        return row

    def preview_thinking(self, row: ThinkingEntry | None, delta: str | None) -> ThinkingEntry | None:
        """Grow a disposable thinking row without modifying committed reasoning."""
        if delta is None:
            if row is not None:
                self._remove(row)
            return None
        if row is None:
            # Close any still-running committed reasoning row first so _add() never steals
            # _open_thinking and leaves an earlier committed thinking row stuck running.
            if self._open_thinking is not None and self._open_thinking.running:
                self.complete_thinking()
            row = self._add(ThinkingEntry(id=self._next_id, started_at=self.clock()))
        self.heard()
        row.text += self.renderers.text(THINKING, delta, opening=not row.text)
        self._changed(row)
        return row

    # -- tools ----------------------------------------------------------------
    def start_tool(self, call_id: str, name: str, arguments: Mapping[str, object]) -> None:
        """Open a tool row, closing the reasoning span it interrupts.

        Args:
            call_id: Identifier the matching result will carry.
            name: Tool name; the renderer chain turns it into the row's words.
            arguments: Arguments the chain reads to phrase the call.
        """
        self.complete_thinking()
        # The tool's own handler decides which entry the call is, so what a row carries is its
        # tool's business and this opens every one the same way.
        entry = self.renderers.open_tool(name, arguments, id=self._next_id, call_id=call_id, started_at=self.clock())
        workspace = getattr(self, "workspace", None)
        if isinstance(entry, ReadEntry) and entry.path and workspace is not None:
            raw_path = Path(entry.path).expanduser()
            if not raw_path.is_absolute():
                entry.path = str(workspace / raw_path)
        self._add(entry)

    def update_task_activity(self, call_id: str, activity: str) -> None:
        """Update one live native task, never a settled, external, or unrelated tool row."""
        for index in range(len(self.entries) - 1, self._turn_from - 1, -1):
            entry = self.entries[index]
            if isinstance(entry, ToolEntry) and entry.call_id == call_id:
                if (
                    isinstance(entry, TaskEntry)
                    and entry.running
                    and entry.external_arguments is None
                    and entry.activity != activity
                ):
                    entry.activity = activity
                    self._changed(entry)
                break

    def update_external_task_activity(self, call_id: str, activity: str) -> None:
        """Update one live external task/subagent row without touching native task entries."""
        for index in range(len(self.entries) - 1, self._turn_from - 1, -1):
            entry = self.entries[index]
            if isinstance(entry, ToolEntry) and entry.call_id == call_id:
                if (
                    isinstance(entry, TaskEntry)
                    and entry.running
                    and entry.external_arguments is not None
                    and entry.activity != activity
                ):
                    entry.activity = activity
                    self._changed(entry)
                break

    def update_tool_progress(self, call_id: str, output: str) -> None:
        """Update one running shell tool's bounded live stdout/stderr tail in place."""
        for index in range(len(self.entries) - 1, self._turn_from - 1, -1):
            entry = self.entries[index]
            if isinstance(entry, ToolEntry) and entry.call_id == call_id:
                if isinstance(entry, ShellEntry) and entry.running and entry.live_output != output:
                    entry.live_output = output
                    self._touch(index, in_place=True)
                    self.version += 1
                break

    def append_tool_progress(self, call_id: str, chunk: str, *, max_chars: int = 8192) -> None:
        """Append an incremental live output chunk to a running shell tool's bounded tail."""
        if not chunk:
            return
        for index in range(len(self.entries) - 1, self._turn_from - 1, -1):
            entry = self.entries[index]
            if isinstance(entry, ToolEntry) and entry.call_id == call_id:
                if isinstance(entry, ShellEntry) and entry.running:
                    combined = entry.live_output + chunk
                    if len(combined) > max_chars:
                        combined = combined[-max_chars:]
                    if entry.live_output != combined:
                        entry.live_output = combined
                        self._touch(index, in_place=True)
                        self.version += 1
                break

    def find_turn_tool(self, call_id: str) -> ToolEntry | None:
        """Return a tool entry matching ``call_id`` in the active turn only, never an earlier turn."""
        for index in range(len(self.entries) - 1, self._turn_from - 1, -1):
            entry = self.entries[index]
            if isinstance(entry, ToolEntry) and entry.call_id == call_id:
                return entry
        return None

    def start_external_subagent(self, call_id: str, name: str, detail: str) -> TaskEntry:
        """Open a harness-agnostic external ``TaskEntry`` for a standalone subagent activity event."""
        from zettcode.presenters.text import terminal_safe

        from ..external_tools import _literal
        from ..rendering import DEFAULT_RENDERERS

        self.complete_thinking()
        args: dict[str, object] = {"subagent_type": name or "subagent", "description": detail or name or "subagent"}
        entry = DEFAULT_RENDERERS.open_tool("task", args, id=self._next_id, call_id=call_id, started_at=self.clock())
        assert isinstance(entry, TaskEntry)
        entry.tool = "subagent"
        entry.external_family = "task"
        entry.title = terminal_safe(entry.title).replace("\n", " ⏎ ")
        entry.external_arguments = _literal(args)
        self._add(entry)
        return entry

    def start_external_tool(self, harness: str, call_id: str, name: str, arguments: object) -> None:
        """Open a display-only row from a vendor call or its locally journaled payload."""
        self.complete_thinking()
        entry = open_external_tool(harness, name, arguments, id=self._next_id, call_id=call_id, now=self.clock())
        workspace = getattr(self, "workspace", None)
        if isinstance(entry, ReadEntry) and entry.path and workspace is not None:
            raw_path = Path(entry.path).expanduser()
            if not raw_path.is_absolute():
                entry.path = str(workspace / raw_path)
        self._external_tool_raw_args[call_id] = dict(arguments) if isinstance(arguments, Mapping) else {}
        self._external_tool_custom_titles.discard(call_id)
        self._add(entry)

    def update_external_tool(
        self,
        call_id: str,
        *,
        harness: str | None = None,
        title: str | None = None,
        arguments: Mapping[str, object] | None = None,
    ) -> None:
        """Refine a running external tool row when the vendor streams updated title or arguments.

        ``arguments`` is merged over the call's full untruncated arguments dict; when ``harness`` is supplied and
        the merged arguments classify into a richer native row subclass (e.g. generic ``ToolEntry`` -> ``ShellEntry``),
        the entry is upgraded in place while preserving its identity, expansion/scroll state, and any explicit title
        set by an earlier ``ToolUpdate``.
        """
        from zettcode.presenters.text import terminal_safe

        from ..external_tools import _literal

        entry = self._find_tool(call_id)
        if entry is None or entry.external_arguments is None:
            return
        changed = False
        custom_titles = self._external_tool_custom_titles
        has_custom_title = call_id in custom_titles
        safe_title = terminal_safe(title).replace("\n", " ⏎ ") if title else ""
        if arguments:
            args_store = self._external_tool_raw_args
            existing_args = args_store.get(call_id)
            if existing_args is None:
                existing_args = {}
            merged_args: dict[str, object] = {**existing_args, **arguments}
            args_store[call_id] = merged_args
            if harness:
                candidate = open_external_tool(
                    harness,
                    entry.tool,
                    merged_args,
                    id=entry.id,
                    call_id=entry.call_id,
                    now=entry.started_at if entry.started_at is not None else self.clock(),
                )
                if type(candidate) is not type(entry):
                    candidate.expanded = entry.expanded
                    candidate.text = entry.text
                    candidate.status = entry.status
                    candidate.duration = entry.duration
                    candidate.scroll_offset = entry.scroll_offset
                    candidate.scroll_edge = entry.scroll_edge
                    if safe_title:
                        candidate.title = safe_title
                        custom_titles.add(call_id)
                    elif has_custom_title:
                        candidate.title = entry.title
                    for index in range(len(self.entries) - 1, -1, -1):
                        if self.entries[index] is entry:
                            self.entries[index] = candidate
                            self._tools_by_call_id[call_id] = candidate
                            self._touch(index)
                            self.version += 1
                            return
                else:
                    if not safe_title and not has_custom_title and candidate.title and candidate.title != entry.title:
                        entry.title = candidate.title
                        changed = True
            formatted = _literal(merged_args)
            if formatted != entry.external_arguments:
                entry.external_arguments = formatted
                changed = True
            if isinstance(entry, ShellEntry):
                cmd = argument(merged_args, "command") or argument(merged_args, "CommandLine")
                if cmd and entry.command != cmd:
                    entry.command = cmd
                    changed = True
                desc = argument(merged_args, "description") or argument(merged_args, "toolSummary")
                if desc and entry.description != desc:
                    entry.description = desc
                    changed = True
        if safe_title:
            custom_titles.add(call_id)
            if entry.title != safe_title:
                entry.title = safe_title
                changed = True
        if changed:
            self._changed(entry)

    def restate_tool(self, call_id: str, arguments: Mapping[str, object]) -> None:
        """Phrase a row again with arguments that arrived after it opened.

        A hosted tool's input may stream in fragments after the call started, so the row opens knowing only the tool's
        name. This is where the query it really ran appears, before the row is closed.

        Args:
            call_id: Identifier the matching result will carry.
            arguments: What the call turned out to be, which the chain phrases.
        """
        entry = self._find_tool(call_id)
        if entry is None:
            return
        changed = False
        new_title = self.renderers.describe(entry.tool, arguments).title
        if entry.title != new_title:
            entry.title = new_title
            changed = True
        if isinstance(entry, ShellEntry):
            new_command = argument(arguments, "command")
            new_description = argument(arguments, "description")
            new_work_dir = argument(arguments, "work_dir")
            if (entry.command, entry.description, entry.work_dir) != (new_command, new_description, new_work_dir):
                entry.command = new_command
                entry.description = new_description
                entry.work_dir = new_work_dir
                changed = True
        if changed:
            self._changed(entry)

    def complete_tool(
        self, call_id: str, output: str, *, status: EntryStatus = EntryStatus.COMPLETED, wait: bool = True
    ) -> None:
        """Attach a tool result to its row, ignoring calls that are no longer on screen.

        Args:
            call_id: Identifier from the matching ``start_tool`` call.
            output: Raw output; bounded before it is stored.
            status: Final status, normally ``completed``, ``failed``, or
                ``skipped``.
        """
        entry = self._find_tool(call_id)
        if entry is None:
            self._external_tool_raw_args.pop(call_id, None)
            self._external_tool_custom_titles.discard(call_id)
            return
        # An unknown status is refused before the row is touched at all.
        outcome = EntryStatus(status)
        if entry.external_arguments is not None:
            # Native result handlers expect our own protocol (e.g. a read's continuation hint or line count).
            entry.text = limit_output(output)
        else:
            body = self.renderers.body(entry.tool, output)
            entry.text = limit_output(body)
            # The count is of the whole result, not the preview, and depends on whether the call worked.
            self.renderers.finished(entry, body, outcome)
        entry.finish(outcome, self.clock())
        self._external_tool_raw_args.pop(call_id, None)
        self._external_tool_custom_titles.discard(call_id)
        self._changed(entry)
        # The loop calls the model again once the batch has produced its
        # results, so the reader is told that work continues.
        if wait:
            self.wait_for_model()
