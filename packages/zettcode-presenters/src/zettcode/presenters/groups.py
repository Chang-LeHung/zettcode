"""Group consecutive tool calls into compact workflow summaries for compact display mode.

Underlying transcript entries are never mutated or merged: grouping is a pure view projection
over consecutive settled tool entries of the same workflow family (explore, change, shell,
collab, or repeated calls of the same tool). Running tools, failed tools, and interactive
tools (``ask_user``, ``todo_write``) always stay ungrouped so progress and errors stay visible.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from zettcode.plugin_api.entries import (
    DeleteEntry,
    EditEntry,
    Entry,
    EntryStatus,
    FileChangeEntry,
    MessageEntry,
    ShellEntry,
    ThinkingEntry,
    ToolEntry,
    WriteEntry,
)
from zettcode.plugin_api.presenters import content_width
from zettcode.tui import DONE, MARKER, LineSource, Span, StaticLines, Style, TextLine, Theme
from zettcode.tui.render import display_width, layout_rich_lines, truncate

from .presenters import COMPACTING_LABEL, _change_counts, tool_color
from .text import duration_text, terminal_safe

#: Inline hint appended once on the trailing collapsed/running tool row when width allows.
EXPAND_HINT = "  (ctrl+o to expand)"

_EXPLORE_READS = frozenset({"read", "read_file", "view_image", "read_skill"})
_EXPLORE_SEARCHES = frozenset({"glob", "grep", "web_search"})
_EXPLORE_TOOLS = _EXPLORE_READS | _EXPLORE_SEARCHES
_CHANGE_TOOLS = frozenset({"edit", "replace_in_file", "write_file", "delete_file"})
_COLLAB_TOOLS = frozenset({"task", "send_message", "message_history", "manage_group"})
_UNGROUPED_TOOLS = frozenset({"ask_user", "todo_write"})

_GROUP_ROLE_TOOL = {
    "explore": "read_file",
    "change": "edit",
    "shell": "bash",
    "collab": "task",
}


@dataclass(frozen=True, slots=True)
class ToolGroup:
    """Two or more consecutive settled tool calls collapsed into one summary row."""

    key: str
    entries: tuple[ToolEntry, ...]

    def __post_init__(self) -> None:
        if not self.entries:
            raise ValueError("ToolGroup requires at least one entry")

    @property
    def group_id(self) -> int:
        """Stable identifier for this group, anchored on its first entry's id."""
        return self.entries[0].id

    @property
    def duration(self) -> float | None:
        """Total elapsed time across entries that recorded a duration."""
        values = [entry.duration for entry in self.entries if entry.duration is not None]
        return sum(values) if values else None

    @property
    def status(self) -> EntryStatus:
        """Group outcome: completed for settled successful tool groups."""
        return EntryStatus.COMPLETED


def _is_explore_search(tool: str) -> bool:
    """Return whether ``tool`` is a search tool (including provider-suffixed ``web_search_*`` variants)."""
    return tool in _EXPLORE_SEARCHES or tool.startswith("web_search_")


def _structural_group_key(entry: ToolEntry) -> str | None:
    """Return the workflow group key for a completed tool entry, ignoring per-entry expansion."""
    if entry.running or entry.status is not EntryStatus.COMPLETED:
        return None
    tool = entry.presentation_tool
    if tool in _UNGROUPED_TOOLS:
        return None
    if tool in _EXPLORE_READS or _is_explore_search(tool):
        return "explore"
    if tool in _CHANGE_TOOLS:
        return "change"
    if tool == "bash":
        return "shell"
    if tool in _COLLAB_TOOLS:
        return "collab"
    return f"tool:{entry.tool}"


def tool_group_key(entry: ToolEntry) -> str | None:
    """Return the collapsible workflow group key for an unexpanded completed tool entry."""
    if entry.expanded:
        return None
    return _structural_group_key(entry)


def is_hidden_in_compact(entry: Entry) -> bool:
    """Return whether ``entry`` renders zero lines in compact mode and should not break tool folding."""
    return (
        isinstance(entry, ThinkingEntry)
        and not entry.running
        and not entry.expanded
        and entry.title != COMPACTING_LABEL
    )


@dataclass(frozen=True, slots=True)
class CompactItem:
    """One projected slot in compact mode: either a standalone entry or a collapsed tool group."""

    target: Entry | ToolGroup
    in_expanded_group: bool = False
    source_start: int = 0


def project_compact_entries(entries: Sequence[Entry], *, expanded_groups: Iterable[int] = ()) -> list[CompactItem]:
    """Project transcript entries into compact slots, marking entries from user-expanded groups.

    Settled unexpanded reasoning rows are hidden in compact mode and skipped here so they never
    break consecutive tool runs or insert phantom gaps between adjacent tools.
    """
    expanded = set(expanded_groups)
    projected: list[CompactItem] = []
    index = 0
    total = len(entries)
    while index < total:
        current = entries[index]
        if is_hidden_in_compact(current):
            index += 1
            continue
        if not isinstance(current, ToolEntry):
            projected.append(CompactItem(current, source_start=index))
            index += 1
            continue
        key = _structural_group_key(current)
        if key is None:
            projected.append(CompactItem(current, source_start=index))
            index += 1
            continue
        run: list[tuple[int, ToolEntry]] = [(index, current)]
        cursor = index + 1
        while cursor < total:
            candidate = entries[cursor]
            if is_hidden_in_compact(candidate):
                cursor += 1
                continue
            if isinstance(candidate, ToolEntry) and _structural_group_key(candidate) == key:
                run.append((cursor, candidate))
                cursor += 1
            else:
                break
        pos = 0
        while pos < len(run):
            if len(run) - pos >= 2 and run[pos][1].id in expanded:
                # Keep every member in detailed mode even if one child inside the group is toggled.
                projected.extend(
                    CompactItem(member, in_expanded_group=True, source_start=src_idx) for src_idx, member in run[pos:]
                )
                break
            if run[pos][1].expanded:
                projected.append(CompactItem(run[pos][1], source_start=run[pos][0]))
                pos += 1
                continue
            sub_end = pos + 1
            while sub_end < len(run) and not run[sub_end][1].expanded and run[sub_end][1].id not in expanded:
                sub_end += 1
            sub = run[pos:sub_end]
            if len(sub) >= 2:
                projected.append(
                    CompactItem(
                        ToolGroup(key=key, entries=tuple(member for _, member in sub)),
                        source_start=sub[0][0],
                    )
                )
            else:
                projected.append(CompactItem(sub[0][1], source_start=sub[0][0]))
            pos = sub_end
        index = cursor
    return projected


def group_entries(entries: Sequence[Entry], *, expanded_groups: Iterable[int] = ()) -> list[Entry | ToolGroup]:
    """Project transcript entries into standalone entries and grouped tool runs.

    Only runs of two or more consecutive entries with the same :func:`tool_group_key` are
    collapsed into a :class:`ToolGroup`. A group whose ``group_id`` is in ``expanded_groups``
    is left expanded as its original entries.
    """
    return [slot.target for slot in project_compact_entries(entries, expanded_groups=expanded_groups)]


def _basename(path: str) -> str:
    cleaned = terminal_safe(path).strip()
    if not cleaned:
        return ""
    name = PurePosixPath(cleaned.replace("\\", "/")).name
    return name or cleaned


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _preview_list(items: Sequence[str], *, limit: int = 2) -> str:
    if not items:
        return ""
    shown = list(items[:limit])
    extra = len(items) - len(shown)
    if extra > 0:
        shown.append(f"+{extra}")
    return ", ".join(shown)


def _entry_subject(entry: ToolEntry) -> str:
    """Extract a short, readable label for one tool entry to show inside a group's preview."""
    if isinstance(entry, ShellEntry):
        return terminal_safe(entry.description or entry.command).replace("\n", " ").strip()
    if isinstance(entry, (FileChangeEntry, DeleteEntry)) and entry.path:
        return _basename(entry.path)
    if isinstance(entry, MessageEntry):
        if entry.group:
            return f"#{entry.group}"
        if entry.to:
            return f"@{entry.to}"
    title = terminal_safe(entry.title).replace("\n", " ").strip()
    verb, _, rest = title.partition(" ")
    if not rest:
        return verb
    # For Read / Search / Skill rows, shorten a leading path to its basename when it looks like one.
    tool = entry.presentation_tool
    if tool in _EXPLORE_READS:
        head = rest.split(" ", 1)[0]
        return _basename(head)
    if _is_explore_search(tool):
        for prefix in ("the web for ",):
            if rest.startswith(prefix):
                rest = rest[len(prefix) :]
        return rest.split(" in ", 1)[0].strip('"')
    return rest


def _group_parts(group: ToolGroup, theme: Theme) -> tuple[str, str, str, list[Span]]:
    """Return ``(verb, count_text, detail_text, extra_spans)`` for a collapsed tool group."""
    entries = group.entries
    count = len(entries)

    if group.key == "explore":
        reads = sum(1 for e in entries if e.presentation_tool in _EXPLORE_READS)
        searches = count - reads
        labels = _dedupe(_entry_subject(e) for e in entries)
        detail = _preview_list(labels)
        if searches == 0:
            return "Read", f"{reads} files", detail, []
        if reads == 0:
            return "Searched", f"{searches} times", detail, []
        r_word = "file" if reads == 1 else "files"
        s_word = "search" if searches == 1 else "searches"
        return "Explored", f"{reads} {r_word}, {searches} {s_word}", detail, []

    if group.key == "change":
        files = _dedupe(_entry_subject(e) for e in entries)
        added = sum(e.added for e in entries if isinstance(e, FileChangeEntry) and e.status is EntryStatus.COMPLETED)
        removed = sum(e.removed for e in entries if isinstance(e, EditEntry) and e.status is EntryStatus.COMPLETED)
        counts = _change_counts(added, removed, theme)
        if all(isinstance(e, WriteEntry) for e in entries):
            verb = "Wrote"
        elif all(isinstance(e, DeleteEntry) for e in entries):
            verb = "Deleted"
        else:
            verb = "Edited"
        if len(files) == 1:
            summary = f"1 file ({count} changes)" if count > 1 else "1 file"
        elif files:
            summary = f"{len(files)} files"
        else:
            summary = f"{count} changes"
        return verb, summary, _preview_list(files), counts

    if group.key == "shell":
        latest = _entry_subject(entries[-1])
        if latest:
            detail = f"{truncate(latest, 48)} \u00b7 +{count - 1}"
        else:
            detail = f"+{count - 1}"
        return "Ran", f"{count} commands", detail, []

    if group.key == "collab":
        targets = _dedupe(_entry_subject(e) for e in entries)
        return "Collaborated", f"{count} calls", _preview_list(targets), []

    tool_name = entries[0].tool or "tool"
    return "Ran", f"{count} {tool_name} calls", "", []


def append_expand_hint(line: TextLine, width: int, theme: Theme) -> TextLine:
    """Append ``(ctrl+o to expand)`` to a single-line tool heading when room remains."""
    if not line.spans:
        return line
    used = sum(display_width(span.text) for span in line.spans)
    if width - used < display_width(EXPAND_HINT):
        return line
    return TextLine((*line.spans, Span(EXPAND_HINT, Style(foreground=theme.muted))))


def render_tool_group(
    group: ToolGroup,
    width: int,
    theme: Theme,
    *,
    leading_gap: bool = True,
    show_hint: bool = False,
) -> list[TextLine]:
    """Render a collapsed :class:`ToolGroup` as a single styled summary line."""
    role_tool = _GROUP_ROLE_TOOL.get(group.key, group.entries[0].presentation_tool)
    hue = tool_color(role_tool, theme)
    symbol = DONE
    marker = Style(foreground=theme.addition)
    label = Style(foreground=hue, bold=True)
    target = Style(foreground=theme.text)
    subtle = Style(foreground=theme.subtle)
    muted = Style(foreground=theme.muted)

    verb, summary, detail, extra = _group_parts(group, theme)
    timing = f"  {duration_text(group.duration)}" if group.duration is not None else ""
    disclosure = f" {MARKER}"

    fixed_tail = sum(display_width(span.text) for span in extra) + display_width(f"{timing}{disclosure}")
    lead_width = display_width(f"{symbol} {verb} {summary}")
    heading: list[Span] = [Span(f"{symbol} ", marker), Span(verb, label)]
    if summary:
        room_for_summary = max(1, width - display_width(f"{symbol} {verb} ") - fixed_tail)
        heading.append(Span(" " + truncate(summary, room_for_summary), target))
    if detail:
        room_for_detail = width - lead_width - fixed_tail - 3  # space + parens
        hint_width = display_width(EXPAND_HINT) if show_hint else 0
        if hint_width and room_for_detail - hint_width >= 12:
            room_for_detail -= hint_width
        if room_for_detail >= 6:
            heading.append(Span(f" ({truncate(detail, room_for_detail)})", subtle))
    heading.extend(extra)
    if timing:
        heading.append(Span(timing, muted))
    heading.append(Span(disclosure, muted))

    row = layout_rich_lines((TextLine(tuple(heading)),), width, wrap=False)[0]
    if show_hint:
        row = append_expand_hint(row, width, theme)
    return [TextLine(), row] if leading_gap else [row]


class StripLeadingBlank(LineSource):
    """Wrap a line source, hiding a single leading blank line for tightly stacked tool rows."""

    def __init__(self, source: LineSource) -> None:
        self.source = source

    def _skip(self, width: int) -> int:
        return 1 if self.source.count(width) > 1 and not self.source.line(0, width).spans else 0

    def count(self, width: int) -> int:
        return max(0, self.source.count(width) - self._skip(width))

    def line(self, index: int, width: int) -> TextLine:
        return self.source.line(index + self._skip(width), width)


class WithTrailingHint(LineSource):
    """Append the ``(ctrl+o to expand)`` hint onto the heading line of a single-tool block."""

    def __init__(self, source: LineSource, theme: Theme) -> None:
        self.source = source
        self.theme = theme

    def count(self, width: int) -> int:
        return self.source.count(width)

    def line(self, index: int, width: int) -> TextLine:
        row = self.source.line(index, width)
        heading_index = 1 if self.source.count(width) > 1 and not self.source.line(0, width).spans else 0
        if index == heading_index:
            # The tool row was laid out inside the transcript's right margin; the
            # hint may only use the room that margin leaves, never the margin itself.
            return append_expand_hint(row, content_width(width), self.theme)
        return row


def tool_group_block(
    group: ToolGroup,
    width: int,
    theme: Theme,
    *,
    leading_gap: bool = True,
    show_hint: bool = False,
) -> LineSource:
    """Build a :class:`LineSource` for one collapsed tool group inside the transcript's right margin."""
    inner = content_width(width)
    return StaticLines(render_tool_group(group, inner, theme, leading_gap=leading_gap, show_hint=show_hint))
