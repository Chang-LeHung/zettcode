"""Present entries as styled lines, without mounting a widget per entry.

An entry is data; a *presenter* is what turns a row into lines. The built-in presenters are one per
:class:`~.entries.EntryKind` and one per tool name, held in a :class:`Presenters` chain: each presenter's
``handle`` returns itself to claim a row and passes it to the next presenter otherwise, and ``ToolPresenter`` is the
fallback for any tool no named presenter took. Adding a kind of row is three things: a member of the enum, an entry
class, and a presenter that claims it.

A presenter also says what its rows depend on (:meth:`Presenter.look`) and whether
it draws its own marker in the gutter, because both are facts about the same code
that reads the entry. The registry caches what a presenter produced on the entry,
keyed by that look, so a row that has not changed is not rendered again; the
transcript view then stacks the cached rows into one virtualized line source.
"""

from __future__ import annotations

from dataclasses import fields as dataclass_fields
from dataclasses import replace
from typing import Any, ClassVar, TypeVar

from zettcode.plugin_api.entries import (
    THINKING_LABEL,
    ChangesEntry,
    DeleteEntry,
    EditEntry,
    Entry,
    EntryKind,
    EntryStatus,
    FileChangeEntry,
    FileSummary,
    MarkdownEntry,
    MessageEntry,
    NoticeLevel,
    ReadEntry,
    RelayEntry,
    ShellEntry,
    TaskEntry,
    TextEntry,
    ThinkingEntry,
    ToolEntry,
    WaitEntry,
    WriteEntry,
)
from zettcode.plugin_api.presenters import (
    CONTENT_INDENT,
    Indented,
    LeadingGap,
    NextPresenter,
    Presenter,
    Presenters,
    ReservedRight,
    ToolDisplayMode,
    current_tool_display,
)
from zettcode.tui import (
    DONE,
    ELLIPSIS,
    EXPANDED,
    FAILED,
    HEADER,
    MARKER,
    PROMPT,
    SEPARATOR,
    SKIPPED,
    STATUS,
    LineSource,
    Span,
    Style,
    TextLine,
    Theme,
    paired_rows,
)
from zettcode.tui.render import (
    SweepSpan,
    blend,
    display_width,
    fit_image_box,
    format_image_size,
    layout_rich_lines,
    render_image_bytes,
    render_image_file,
    sweep_spans,
    truncate,
    truncate_spans,
    wrap_columns,
    wrap_words,
)
from zettcode.tui.widgets.markdown import MarkdownSource

from .pulse import ANIMATION_FPS, RUNNING_GLYPHS, WAIT_RAMP, moving, spinner_glyph, spinner_index, sweep_column
from .text import (
    COMPACTED_LABEL,
    COMPACTING_LABEL,
    LIVE_SHELL_ROWS,
    LIVE_THINKING_ROWS,
    STOP_HINT,
    THOUGHT_LABEL,
    TOOL_EXPANDED_DIFF_ROWS,
    TOOL_EXPANDED_ROWS,
    TOOL_EXPANDED_VIEWPORT,
    TOOL_PREVIEW_ROWS,
    bounded_highlighted_rows,
    bounded_rows,
    duration_text,
    elapsed_text,
    pack_segments,
    quiet_text,
    terminal_safe,
    tip_text,
)

#: Columns a tip's text is inset by: the same two the tools' results use for their hook.
TIP_INDENT = 2

#: The tool entry a tool presenter accepts.
T = TypeVar("T", bound=ToolEntry)

#: The file-changing tool entry a file-change presenter accepts.
F = TypeVar("F", bound=FileChangeEntry)

#: Palette role that paints a tool, by the action it performs. The built-in
#: palettes give every role the same violet; a theme file can separate them. A
#: tool this table has never seen falls back to the generic accent.
TOOL_ROLES = {
    "read_file": "read",
    "read": "read",
    "view_image": "image",
    "glob": "search",
    "grep": "search",
    "web_search": "web-search",
    "ask_user": "ask-user",
    "write_file": "write",
    "edit": "write",
    "replace_in_file": "write",  # what a session stored before the rename called it
    "delete_file": "delete",
    "bash": "shell",
    "todo_write": "plan",
    "read_skill": "read",
    "task": "subagent",
    "send_message": "message",
    "list_sessions": "message",
}


def _is_web_search_tool(name: str) -> bool:
    """Return whether ``name`` is a hosted web-search tool or a dated/preview variant."""
    return name == "web_search" or name.startswith("web_search_")


def tool_color(tool: str, theme: Theme) -> str:
    """Return the colour one tool paints its rows with.

    A role spelled with a hyphen (``web-search``) names the theme field it stands for (``web_search``).
    """
    role = TOOL_ROLES.get(tool, "").replace("-", "_")
    if not role and _is_web_search_tool(tool):
        role = "web_search"
    return getattr(theme.tools, role, theme.accent)


def _hook(index: int, count: int, more: bool) -> str:
    """Return the margin of one result row: a rule hung from the heading, closed by a corner on the last row.

    The rows of a result are a bracket under the heading, a vertical rule down the left and a corner where it ends, so
    a long result reads as one block and not as loose lines. A result of one row is only the corner, and when rows are
    cut off the corner moves to the line that says so.
    """
    closing = index == count - 1 and not more
    return " " * CONTENT_INDENT + ("\u2514 " if closing else "\u2502 ")


class WelcomePresenter(Presenter[TextEntry]):
    """Draw a compact welcome with a brand glyph, tagline, and short command hints."""

    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim the welcome banner, and nothing else."""
        return self if entry.kind is EntryKind.WELCOME else next(entry)

    def lines(self, entry: TextEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Align the title, tagline, and hints, wrapping prose cleanly on narrow terminals."""
        if width <= 0:
            return []
        title, *body = entry.text.split("\n")
        name, gap, version = title.partition("  ")
        quiet = Style(foreground=theme.subtle)
        muted = Style(foreground=theme.muted)
        accent = Style(foreground=theme.accent, bold=True)
        keycap = Style(foreground=theme.accent_bright, bold=True)
        heading = TextLine(
            (
                Span(f"  {HEADER} ", accent),
                Span(name, Style(foreground=theme.text, bold=True)),
                Span(gap + version, muted),
            )
        )
        lines = [heading]
        for line in body:
            if "  ·  " in line or line.startswith("/"):
                spans = [Span("    ")]
                for index, part in enumerate(line.split("  ·  ")):
                    if index:
                        spans.append(Span("  ·  ", muted))
                    if part.startswith("/"):
                        command, space, description = part.partition(" ")
                        spans.extend((Span(command, accent), Span(space + description, quiet)))
                    else:
                        head, sep, tail = part.rpartition(" ")
                        if sep and any(token in head for token in ("Ctrl", "Shift", "Alt", "Esc", "Tab", "+")):
                            spans.extend((Span(head, keycap), Span(sep + tail, quiet)))
                        else:
                            spans.append(Span(part, quiet))
                lines.append(TextLine(tuple(spans)))
            else:
                style = Style(foreground=theme.text) if line.startswith("Finish tasks") else muted
                for wrapped in self.text_lines(line, max(1, width - 4), style, words=True):
                    lines.append(TextLine((Span("    "), *wrapped.spans)))
        return list(layout_rich_lines(lines, width, wrap=False))


class NoticePresenter(Presenter[TextEntry]):
    """Draw notices aligned with the answer above them.

    A notice is a remark; one a caller marked as an error is a failure, and
    failure is what the palette's error colour is for.
    """

    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim a notice, and nothing else."""
        return self if entry.kind is EntryKind.NOTICE else next(entry)

    def lines(self, entry: TextEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Leave a blank separator and let the transcript gutter add the inset."""
        if entry.level == NoticeLevel.ERROR:
            style = Style(foreground=theme.error)
        elif entry.level == NoticeLevel.WARNING:
            # Bold + warning colour stays legible under both 16-color palettes (including Solarized Dark,
            # where ANSI 8 matches the background) and monochrome output where only text attributes survive.
            style = Style(foreground=theme.warning, bold=True)
        else:
            style = Style(foreground=theme.muted)
        return [TextLine(), *self.text_lines(entry.text, width, style, words=True)]


class AnnouncementPresenter(Presenter[TextEntry]):
    """Center an announcement — a model or effort change — between rules."""

    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim an announcement, and nothing else."""
        return self if entry.kind is EntryKind.ANNOUNCEMENT else next(entry)

    def lines(self, entry: TextEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Center the label inside the box the transcript hands this row.

        The transcript gutter already insets the row on the left and keeps the same
        two cells free on the right, so the rule simply fills the width it is given.
        """
        available = max(1, width)
        if available <= 2:
            return [TextLine(), TextLine((Span("─" * available, Style(foreground=theme.hairline)),)), TextLine()]
        heading = TextLine(
            (Span("◇ ", Style(foreground=theme.accent)), Span(entry.text, Style(foreground=theme.subtle)))
        )
        heading = heading.layout(available - 2, wrap=False)[0]
        remaining = max(0, available - heading.width - 2)
        left = remaining // 2
        right = remaining - left
        rule = Style(foreground=theme.hairline)
        line = TextLine(
            (
                Span("─" * left + " ", rule),
                *heading.spans,
                Span(" " + "─" * right, rule),
            )
        )
        return [TextLine(), line, TextLine()]


def _append_inline_images(
    lines: list[TextLine],
    images: tuple[tuple[bytes, str], ...],
    inner_width: int,
    theme: Theme,
) -> None:
    """Append bounded inline image previews and captions without crossing ``inner_width``."""
    img_bg = theme.background or theme.surface
    img_cols, img_rows = fit_image_box(max(8, inner_width - CONTENT_INDENT * 2), expanded=False)
    img_rows = min(img_rows, 14)
    for idx, (raw_bytes, _media) in enumerate(images[:4], start=1):
        rendered = render_image_bytes(raw_bytes, max_cols=img_cols, max_rows=img_rows, background=img_bg)
        if rendered is None:
            continue
        cap = (
            f"{' ' * CONTENT_INDENT}\u250c image #{idx} "
            f"{SEPARATOR} {rendered.orig_width}\u00d7{rendered.orig_height} "
            f"{SEPARATOR} {format_image_size(rendered.byte_size)}"
        )
        lines.append(TextLine((Span(truncate(cap, inner_width), Style(foreground=theme.tools.image)),)))
        for row_idx, img_line in enumerate(rendered.lines):
            img_lead = _hook(row_idx, len(rendered.lines), False)
            meta = (
                {"image_placement": (rendered.placement, row_idx, display_width(img_lead))}
                if rendered.placement is not None
                else {}
            )
            lines.append(TextLine((Span(img_lead, Style(foreground=theme.muted)), *img_line.spans), metadata=meta))


class UserPresenter(Presenter[TextEntry]):
    """Paint a full-width message surface with its arrow flush left."""

    gutter = True
    full_width = True
    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim the reader's message, and nothing else."""
        return self if entry.kind is EntryKind.USER else next(entry)

    def lines(self, entry: TextEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Wrap the message and fill each row to the edge of the surface.

        The arrow sits flush left, in the column the composer's prompt is drawn in,
        so the message the reader sent lines up under the draft they are typing —
        arrow over arrow, text over text.
        """
        style = Style(foreground=theme.text, background=theme.surface_alt)
        arrow = Style(foreground=theme.accent, background=theme.surface_alt, bold=True)
        marker = PROMPT
        if entry.side:
            # A side question is answered on screen and nowhere else: it keeps a
            # surface of its own, so the row reads as a note beside the
            # conversation rather than as one of its turns.
            style = Style(foreground=theme.subtle, background=theme.surface_side)
            arrow = style
            marker = f"btw {PROMPT}"
        # Keep the surface full-width edge-to-edge while preserving symmetric text breathing room
        # based on the actual marker prefix width (2 for ``› ``, 6 for ``btw › ``).
        prefix_width = min(display_width(marker) + 1, max(0, width - 1))
        right_inset = min(CONTENT_INDENT, max(0, width - prefix_width - 1))
        prompt = self.text_lines(entry.text, max(1, width - prefix_width - right_inset), style)
        background = TextLine((Span(" " * width, style),))
        lines = [TextLine(), background]
        pad = " " * display_width(marker)
        for index, row in enumerate(prompt):
            prefix = f"{marker} " if index == 0 else f"{pad} "
            body = truncate(f"{prefix}{row.text}", width)
            padding = " " * max(0, width - display_width(body))
            # The arrow is the one accent on the surface, so each message is found at a glance when scrolling.
            lead = display_width(marker) if index == 0 else 0
            if lead and body.startswith(marker):
                lines.append(TextLine((Span(marker, arrow), Span(body[len(marker) :] + padding, style))))
            else:
                lines.append(TextLine((Span(body + padding, style),)))
        lines.append(background)
        if entry.images:
            _append_inline_images(lines, entry.images, max(1, width - right_inset), theme)
        return lines


def relay_detail(theme: Theme) -> str:
    """Return the colour of the quiet words on a message between sessions (``delivered``, ``queued``).

    The surface is a little lighter than the reader's own, and the usual quiet text would be too close to
    it, so the words are taken halfway to the body colour: still quieter than the message, and readable.
    """
    return blend(theme.subtle, theme.text, 0.5)


class RelayPresenter(Presenter[RelayEntry]):
    """Draw a message between two sessions the way the reader's own message is drawn, on a surface of its own.

    Same arrow, same text column, same filled rows as what the reader types — it is part of the
    conversation — but on a different background, with a line above the text that says whose it is::

        ← agent of session fix-the-parser
        › The tokenizer change is merged; can you rerun the parser tests?

        → to session fix-the-parser · queued
        › yes, on it

    The header is the one place colour says who spoke: the message colour (mauve) for another session's
    *agent* (another agent, as a delegated child is), the warning yellow for another session's reader,
    and the accent for this reader's own message to it.
    """

    gutter = True
    full_width = True
    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim a message between sessions, and nothing else."""
        return self if entry.kind is EntryKind.RELAY else next(entry)

    def lines(self, entry: RelayEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Return the header and the wrapped message on the surface, every row filled to the edge."""
        if entry.outgoing:
            tone = theme.accent
        elif entry.external:
            tone = theme.tools.subagent
        elif entry.by_agent:
            tone = theme.tools.message
        else:
            tone = theme.warning
        style = Style(foreground=theme.text, background=theme.surface_peer)
        head_muted = Style(foreground=tone, background=theme.surface_peer)
        head_style = Style(foreground=tone, background=theme.surface_peer, bold=True)
        margin = min(CONTENT_INDENT, max(0, width - 1))
        right_inset = min(CONTENT_INDENT, max(0, width - margin - 1))
        pad = " " * display_width(PROMPT)
        peer = terminal_safe(entry.peer).replace("\n", " ")
        group_name = terminal_safe(entry.group) if entry.group else ""
        if entry.outgoing:
            prefix_label = f"{pad} \u2192 to session "
            detail = f" {SEPARATOR} {entry.note}" if entry.note else ""
        else:
            prefix_label = (
                f"{pad} \u2190 external source "
                if entry.external
                else f"{pad} \u2190 {'agent' if entry.by_agent else 'user'} of session "
            )
            detail = f" {SEPARATOR} to the whole group" if group_name else ""

        def row(*spans: Span) -> TextLine:
            used = sum(display_width(span.text) for span in spans)
            return TextLine((*spans, Span(" " * max(0, width - used), style)))

        head_limit = max(1, width - right_inset)
        head_parts: list[Span] = [Span(prefix_label, head_muted), Span(peer, head_style)]
        if not entry.outgoing and group_name:
            head_parts.extend((Span(" in ", head_muted), Span(f"#{group_name}", head_style)))
        if detail:
            head_parts.append(Span(detail, Style(foreground=relay_detail(theme), background=theme.surface_peer)))
        header = row(*truncate_spans(tuple(head_parts), head_limit))
        blank = row()
        lines = [TextLine(), blank, header]
        for index, text in enumerate(
            self.text_lines(terminal_safe(entry.text), max(1, width - margin - right_inset), style)
        ):
            prefix = f"{PROMPT} " if index == 0 else f"{pad} "
            body = truncate(f"{prefix}{text.text}", width)
            if index == 0 and body.startswith(PROMPT):
                lines.append(row(Span(PROMPT, head_style), Span(body[len(PROMPT) :], style)))
            else:
                lines.append(row(Span(body, style)))
        lines.append(blank)
        if entry.images:
            _append_inline_images(lines, entry.images, max(1, width - right_inset), theme)
        return lines


class WaitPresenter(Presenter[WaitEntry]):
    """Draw the pinned wait row: a sweep while it runs, a line once it has ended.

    It is the one row that animates, and it is settled rather than removed: a
    request that was stopped still says how long it ran and when it stopped.
    """

    gutter = True
    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim the wait row, and nothing else."""
        return self if entry.kind is EntryKind.WAIT else next(entry)

    def look(self, entry: WaitEntry, frame: int) -> object:
        """Add the animation step while the row runs; a settled row is a line.

        This is the one presenter that reads the frame, which is the whole of what
        makes the wait row the one row that moves: every other row's look is its
        fields, and an animation step leaves it as it was.
        """
        return (super().look(entry, frame), frame if entry.running else 0)

    def lines(self, entry: WaitEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Pulse the word below a blank separator, or show the line it settled into.

        The clock and the key that stops the request stand beside the word in
        parentheses, in the same quiet ink a notice uses, so they read as one
        aside rather than as part of the row's business — and the highlight crosses
        the word alone, never the aside. The clock counts whole seconds: tenths of
        a second are more detail than a reader waiting on a request wants.
        """
        if not entry.running:
            settled = entry.text or f"Processed for {elapsed_text(entry.duration or 0.0)}"
            ink = Style(foreground=theme.muted)
            lead_ink = Style(foreground=theme.subtle)
            sep_ink = Style(foreground=theme.hairline)
            fail_ink = Style(foreground=blend(theme.muted, theme.error, 0.75))
            sep = f" {SEPARATOR} "
            room = max(1, width - CONTENT_INDENT)
            packed = pack_segments(list(entry.parts) or settled.split(sep), room)
            settled_rows: list[TextLine] = [TextLine()]
            for row_idx, row_text in enumerate(packed):
                row_spans: list[Span] = [Span(" " * CONTENT_INDENT, ink)]
                for seg_idx, segment in enumerate(row_text.split(sep)):
                    if seg_idx:
                        row_spans.append(Span(sep, sep_ink))
                    seg_style = lead_ink if (row_idx == 0 and seg_idx == 0) else ink
                    if ", " in segment and segment.endswith(" failed"):
                        head_part, _, fail_part = segment.rpartition(", ")
                        row_spans.append(Span(head_part + ", ", seg_style))
                        row_spans.append(Span(fail_part, fail_ink))
                    else:
                        row_spans.append(Span(segment, seg_style))
                settled_rows.append(layout_rich_lines((TextLine(tuple(row_spans)),), width, wrap=False)[0])
            return settled_rows
        spans = list(_running_label(entry.title, theme, frame))
        if entry.duration is not None:
            quiet = quiet_text(entry.quiet)
            said = f"{elapsed_text(entry.duration)} {SEPARATOR} "
            if quiet is not None:
                # In the warning ink, apart from the quiet aside around it: this is the one thing in the row
                # that says something may be wrong, and a reader who has been waiting is looking for it.
                spans.append(Span(f" ({said}", Style(foreground=theme.muted)))
                spans.append(Span(quiet, Style(foreground=theme.warning)))
                spans.append(Span(f" {SEPARATOR} {STOP_HINT})", Style(foreground=theme.muted)))
            else:
                spans.append(Span(f" ({said}{STOP_HINT})", Style(foreground=theme.muted)))
        rows = [TextLine(), layout_rich_lines((TextLine(tuple(spans)),), width, wrap=False)[0]]
        tip = tip_text(entry.tips, entry.duration)
        if tip is not None:
            # Under the word, in the quiet ink and hung from it the way a tool's result is: it is not about the
            # request, so it must not read as part of it.
            gutter = Style(foreground=theme.hairline)
            tip_body = Style(foreground=theme.muted, italic=True)
            tip_label = Style(foreground=theme.subtle)
            text = self.text_lines(f"Tip: {tip}", max(1, width - TIP_INDENT * 2), tip_body, words=True)
            for index, row in enumerate(text):
                lead = f"{' ' * CONTENT_INDENT}\u2514 " if index == 0 else " " * (CONTENT_INDENT * 2)
                if index == 0 and row.spans and row.spans[0].text.startswith("Tip:"):
                    first_text = row.spans[0].text
                    rest_spans = (
                        (Span(first_text[4:], tip_body), *row.spans[1:]) if len(first_text) > 4 else row.spans[1:]
                    )
                    line = TextLine((Span(lead, gutter), Span("Tip:", tip_label), *rest_spans))
                else:
                    line = TextLine((Span(lead, gutter), *row.spans))
                rows.append(layout_rich_lines((line,), width, wrap=False)[0])
        return rows


class ThinkingPresenter(Presenter[ThinkingEntry]):
    """Draw reasoning in the "model" hue, with a live rolling stream while thinking and clean hiding in compact mode."""

    gutter = True
    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim a reasoning row, and nothing else."""
        return self if entry.kind is EntryKind.THINKING else next(entry)

    def look(self, entry: ThinkingEntry, frame: int) -> tuple[object, ...]:
        """Invalidate when display mode changes without rebuilding on animation ticks."""
        return (super().look(entry, frame), current_tool_display())

    def lines(self, entry: ThinkingEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Hide settled thinking in compact mode, stream a rolling live tail while running, or expand fully."""
        compact = current_tool_display() is ToolDisplayMode.COMPACT
        if compact and not entry.running and not entry.expanded and entry.title != COMPACTING_LABEL:
            return []
        marker = EXPANDED if entry.expanded else MARKER
        timing = "  working" if entry.running else ""
        if entry.duration is not None:
            timing = f"  {duration_text(entry.duration)}"
        title = entry.title
        if not entry.running:
            if title == THINKING_LABEL:
                title = THOUGHT_LABEL
                if entry.duration is not None:
                    timing = f" for {duration_text(entry.duration)}"
            elif title == COMPACTING_LABEL:
                title = COMPACTED_LABEL
                if entry.duration is not None:
                    timing = f" in {duration_text(entry.duration)}"
        if entry.running:
            marker_style = Style(foreground=theme.accent_bright)
            title_style = Style(foreground=theme.accent_bright, bold=True)
            timing_style = Style(foreground=theme.muted)
        else:
            marker_style = Style(foreground=theme.muted)
            title_style = Style(foreground=theme.subtle)
            timing_style = Style(foreground=theme.muted)
        heading_parts: list[Span] = [Span(f"{marker} ", marker_style), Span(title, title_style)]
        if timing:
            heading_parts.append(Span(timing, timing_style))
        if entry.running and entry.duration is not None:
            heading_parts.append(Span(f" {SEPARATOR} working", Style(foreground=theme.muted)))
        lines = [TextLine(), layout_rich_lines((TextLine(tuple(heading_parts)),), width, wrap=False)[0]]
        if entry.expanded:
            waiting = "summary" if entry.title == COMPACTING_LABEL else "reasoning"
            source = "\n".join(entry.text.splitlines()) if entry.text else f"Waiting for {waiting}{ELLIPSIS}"
            lines.extend(
                self.text_lines(source, width, Style(foreground=theme.subtle, italic=True), indent=CONTENT_INDENT)
            )
            return lines
        if entry.running and entry.text:
            inner = max(1, width - CONTENT_INDENT * 2)
            wrap_w = max(1, inner - 1)
            # Keep a bounded suffix of the newest lines so a single very long line always shows its newest tail.
            char_budget = max(256, wrap_w * LIVE_THINKING_ROWS * 4)
            tail_source = entry.text[-char_budget:] if len(entry.text) > char_budget else entry.text
            wrapped: list[str] = []
            for raw in terminal_safe(tail_source).splitlines():
                stripped = raw.rstrip()
                if stripped:
                    wrapped.extend(wrap_words(stripped, wrap_w))
            tail = wrapped[-LIVE_THINKING_ROWS:]
            total = len(tail)
            for idx, row_text in enumerate(tail):
                ratio = (idx + 1) / max(1, total)
                text_fg = (
                    blend(theme.subtle, theme.accent_bright, 0.28)
                    if idx == total - 1
                    else blend(theme.muted, theme.subtle, 0.45 + 0.55 * ratio)
                )
                indent = " " * CONTENT_INDENT
                spans: list[Span] = [
                    Span(indent),
                    Span(
                        truncate(row_text, max(1, inner - (1 if idx == total - 1 else 0))),
                        Style(foreground=text_fg, italic=True),
                    ),
                ]
                if idx == total - 1:
                    spans.append(Span("\u258d", Style(foreground=theme.accent_bright)))
                lines.append(layout_rich_lines((TextLine(tuple(spans)),), width, wrap=False)[0])
        return lines


#: Most running tool bodies kept between paints. A transcript rarely has more live
#: tool calls than this, and an unbounded cache would pin old rows and their text.
_RUNNING_BODY_CACHE_LIMIT = 128

#: Running tool bodies, keyed by everything that changes their rows except clocks.
_RUNNING_BODY_CACHE: dict[tuple[object, ...], list[TextLine]] = {}

#: Settled tool raw body lines cached across in-place viewport scrolls so wheel ticks
#: slice in O(1) without recomputing syntax highlighting or diff formatting.
_SETTLED_BODY_CACHE_LIMIT = 64
_SETTLED_BODY_CACHE: dict[tuple[object, ...], list[TextLine]] = {}

#: Entry fields that do not change a tool's raw body rows: identity, block cache slots,
#: live timing fields, and in-place scroll state (applied after raw body construction).
_BODY_KEY_EXCLUDED = frozenset({"id", "block", "block_key", "started_at", "duration", "scroll_offset", "scroll_edge"})

_BODY_KEY_FIELDS: dict[type, tuple[str, ...]] = {}


def _body_key_fields(entry_type: type) -> tuple[str, ...]:
    """Return the entry fields whose values can change a tool's body rows."""
    names = _BODY_KEY_FIELDS.get(entry_type)
    if names is None:
        names = tuple(field.name for field in dataclass_fields(entry_type) if field.name not in _BODY_KEY_EXCLUDED)
        _BODY_KEY_FIELDS[entry_type] = names
    return names


class ToolPresenter(Presenter[T]):
    """Draw a tool heading and a bounded preview of its result.

    A row is painted in the hue of the tool that ran, so a transcript reads by
    what was done: reading, searching, editing, running. Tools that do the same
    thing share a hue, and a failed row is red whatever the tool was.

    This is the row every tool has. A tool whose entry carries more has a presenter that
    extends this one in the two places a row can differ — what is written after the title
    (:meth:`after_title`) and what is written under it (:meth:`body_lines`) — and nothing
    else, so the symbol, the timer, the fold and the preview limits are the same for all of
    them and cannot drift apart.
    """

    gutter = True
    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim any tool row that no more specific presenter took first."""
        return self if entry.kind is EntryKind.TOOL else next(entry)

    def running_pulse(self, entry: T, frame: int) -> int:
        """Return the animation phase of a running tool's leading glyph, or ``0`` when static."""
        return (frame // ANIMATION_FPS) % len(RUNNING_GLYPHS) if isinstance(entry, ShellEntry) and entry.running else 0

    def running_symbol(self, entry: T, frame: int) -> str:
        """Return the leading gutter glyph shown while ``entry`` is running."""
        return RUNNING_GLYPHS[self.running_pulse(entry, frame)]

    def look(self, entry: T, frame: int) -> tuple[object, ...]:
        """Include the running marker's animation phase when this tool animates its header."""
        pulse = self.running_pulse(entry, frame) if entry.running else 0
        return (super().look(entry, frame), pulse)

    def lines(self, entry: T, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Show the call, elapsed time, and whatever body the tool's entry has."""
        running = entry.running
        symbol = (
            self.running_symbol(entry, frame)
            if running
            else {
                EntryStatus.COMPLETED: DONE,
                EntryStatus.FAILED: FAILED,
                EntryStatus.SKIPPED: SKIPPED,
            }.get(entry.status, STATUS)
        )
        hue = tool_color(entry.presentation_tool, theme)
        # A failure is the error colour, and a row that did not happen at all — a skipped tool, a cancelled
        # question — is a caution rather than a result, so it is amber and not the tool's own hue.
        colour = {
            EntryStatus.FAILED: theme.error,
            EntryStatus.SKIPPED: theme.warning,
        }.get(entry.status, hue)
        # The glyph says how it ended (a settled call is the addition green: it went well), the verb says what was
        # done in the tool's hue, and what it was done to stays in the body colour, so a transcript of forty rows
        # reads as a column of verbs rather than a wall of one colour. A row that failed or never ran is one colour.
        settled = {EntryStatus.COMPLETED: theme.addition}.get(entry.status, colour)
        marker = Style(foreground=settled)
        label = Style(foreground=colour, bold=entry.status not in (EntryStatus.FAILED, EntryStatus.SKIPPED))
        target = Style(foreground=colour if entry.status in (EntryStatus.FAILED, EntryStatus.SKIPPED) else theme.text)
        muted = Style(foreground=theme.muted)
        compact = current_tool_display() is ToolDisplayMode.COMPACT
        timing = f"  {duration_text(entry.duration)}" if entry.duration is not None else ""
        disclosure = "" if not entry.foldable else (f" {EXPANDED}" if entry.expanded else f" {MARKER}")
        room = max(1, width - display_width(f"{symbol} {timing}{disclosure}"))
        title = truncate(entry.title, room)
        # A running title is painted flat, exactly as a settled one is: the
        # waiting row owns the motion, and a row that does not move is a row an
        # animation step never has to rebuild.
        verb, space, rest = title.partition(" ")
        heading: list[Span] = [Span(f"{symbol} ", marker), Span(verb, label)]
        if rest:
            heading.append(Span(space + rest, target))
        heading.extend(self.after_title(entry, theme))
        if timing:
            heading.append(Span(timing, muted))
        if disclosure:
            heading.append(Span(disclosure, Style(foreground=theme.subtle)))
        lines = [TextLine(), layout_rich_lines((TextLine(tuple(heading)),), width, wrap=False)[0]]
        lines.extend(self._body_lines(entry, width, theme, muted, compact, running, frame))
        return lines

    @staticmethod
    def _fit_body_rows(lines: list[TextLine], width: int) -> list[TextLine]:
        """Clamp the body rows to the width they are drawn in."""
        return [layout_rich_lines((line,), width, wrap=False)[0] if line.spans else line for line in lines]

    @staticmethod
    def _viewport_window(
        body: list[TextLine],
        offset: int,
        width: int,
        theme: Theme,
        muted: Style,
        edge: str | None = None,
    ) -> list[TextLine]:
        """Slice a long expanded tool body into a scrollable in-place viewport with a mini scrollbar."""
        total = len(body)
        if total <= TOOL_EXPANDED_VIEWPORT:
            return body
        view_h = TOOL_EXPANDED_VIEWPORT
        max_scroll = total - view_h
        top = max(0, min(offset, max_scroll))
        window = body[top : top + view_h]
        active_edge = edge if (edge == "top" and top == 0) or (edge == "bottom" and top == max_scroll) else None
        thumb_h = max(1, min(view_h - 1, round(view_h * view_h / total)))
        travel = view_h - thumb_h
        thumb_y = round(travel * top / max_scroll) if travel > 0 else 0
        bar_room = max(1, width - 2)
        track = Style(foreground=theme.hairline)
        thumb = (
            Style(foreground=theme.warning, bold=True)
            if active_edge is not None
            else Style(foreground=theme.accent_bright)
        )
        edge_fill = blend(theme.page_bg, theme.warning, 0.14)
        edge_pill_bg = blend(theme.surface, theme.warning, 0.22)
        framed: list[TextLine] = []
        for idx, line in enumerate(window):
            # Drop full-row diff padding before clipping so a trailing space run never triggers an ellipsis.
            spans = line.spans
            pad_bg: str | None = None
            if spans and spans[-1].text and not spans[-1].text.strip():
                pad_bg = spans[-1].style.background
                spans = spans[:-1]
            clipped = list(truncate_spans(spans, bar_room))
            is_hit_row = (active_edge == "top" and idx == 0) or (active_edge == "bottom" and idx == len(window) - 1)
            if is_hit_row:
                clipped = [
                    Span(
                        span.text,
                        replace(
                            span.style,
                            background=(
                                blend(span.style.background, theme.warning, 0.28)
                                if span.style.background is not None
                                else edge_fill
                            ),
                        ),
                    )
                    for span in clipped
                ]
            used = sum(span.width for span in clipped)
            if used < bar_room:
                if is_hit_row:
                    pad_style = Style(
                        background=blend(pad_bg, theme.warning, 0.28) if pad_bg is not None else edge_fill
                    )
                else:
                    pad_style = Style(background=pad_bg) if pad_bg is not None else Style()
                clipped.append(Span(" " * (bar_room - used), pad_style))
            in_thumb = thumb_y <= idx < thumb_y + thumb_h
            clipped.append(Span(" "))
            if active_edge == "top" and idx == 0:
                clipped.append(Span("\u25b2", thumb))
            elif active_edge == "bottom" and idx == len(window) - 1:
                clipped.append(Span("\u25bc", thumb))
            else:
                clipped.append(Span("\u2503" if in_thumb else "\u2502", thumb if in_thumb else track))
            row_meta = line.metadata if (isinstance(line.metadata, dict) and line.width <= bar_room) else None
            framed.append(TextLine(tuple(clipped), metadata=row_meta))
        if active_edge is not None:
            badge_label = " \u25b2 At top " if active_edge == "top" else " \u25bc At bottom "
            status_spans = truncate_spans(
                (
                    Span(f"{' ' * CONTENT_INDENT}\u2514 ", Style(foreground=theme.warning, bold=True)),
                    Span(badge_label, Style(foreground=theme.warning, background=edge_pill_bg, bold=True)),
                    Span(f" rows {top + 1}\u2013{top + len(window)}", Style(foreground=theme.subtle)),
                    Span(f" / {total}  {SEPARATOR}  scroll again to continue", muted),
                ),
                max(1, width),
            )
            framed.append(layout_rich_lines((TextLine(status_spans),), width, wrap=False)[0])
        else:
            edge_note = f"  {SEPARATOR}  top" if top == 0 else (f"  {SEPARATOR}  bottom" if top == max_scroll else "")
            normal_spans = truncate_spans(
                (
                    Span(f"{' ' * CONTENT_INDENT}\u2514 ", muted),
                    Span("\u2195 ", Style(foreground=theme.accent_bright)),
                    Span(f"rows {top + 1}\u2013{top + len(window)}", Style(foreground=theme.subtle)),
                    Span(f" / {total}{edge_note}  {SEPARATOR}  scroll wheel", muted),
                ),
                max(1, width),
            )
            framed.append(layout_rich_lines((TextLine(normal_spans),), width, wrap=False)[0])
        return framed

    def _settled_raw_body_lines(
        self,
        entry: T,
        width: int,
        theme: Theme,
        muted: Style,
        compact: bool,
    ) -> list[TextLine]:
        """Return settled raw body lines, reusing cached rows while scrolling in place."""
        # Picture previews depend on terminal height and graphics protocol state (and are never
        # viewport-scrolled), so never cache them here.
        if getattr(entry, "picture", False):
            return self._compute_body_lines(entry, width, theme, muted, compact, False, 0)
        try:
            key = (
                type(self),
                type(entry),
                entry.id,
                width,
                theme,
                muted,
                compact,
                tuple(getattr(entry, name) for name in _body_key_fields(type(entry))),
            )
            cached = _SETTLED_BODY_CACHE.get(key)
        except TypeError:
            return self._compute_body_lines(entry, width, theme, muted, compact, False, 0)
        if cached is not None:
            return cached
        raw = self._compute_body_lines(entry, width, theme, muted, compact, False, 0)
        if _has_picture_preview(raw):
            return raw
        if len(_SETTLED_BODY_CACHE) >= _SETTLED_BODY_CACHE_LIMIT:
            _SETTLED_BODY_CACHE.clear()
        _SETTLED_BODY_CACHE[key] = raw
        return raw

    def expanded_body_total(self, entry: T, width: int, theme: Theme) -> int:
        """Return total expanded body rows for ``entry`` before in-place viewport slicing."""
        if not entry.expanded or entry.running:
            return 0
        muted = Style(foreground=theme.muted)
        raw = self._settled_raw_body_lines(entry, width, theme, muted, compact=False)
        if _has_picture_preview(raw):
            return 0
        return len(raw)

    def _body_lines(
        self,
        entry: T,
        width: int,
        theme: Theme,
        muted: Style,
        compact: bool,
        running: bool,
        frame: int = 0,
    ) -> list[TextLine]:
        """Return the rows under the heading, reusing a running tool's body while only its timer changes.

        A running row's look includes its duration, so the transcript asks for its
        rows again on every tick; the output and syntax highlighting under the
        heading have not changed, so they are cached by the entry state without the
        clock fields, already fitted to the width they are drawn in.
        """
        if not running:
            raw = (
                self._settled_raw_body_lines(entry, width, theme, muted, compact)
                if entry.expanded
                else self._compute_body_lines(entry, width, theme, muted, compact, running, frame)
            )
            if entry.expanded and not _has_picture_preview(raw) and len(raw) > TOOL_EXPANDED_VIEWPORT:
                return self._fit_body_rows(
                    self._viewport_window(raw, entry.scroll_offset, width, theme, muted, edge=entry.scroll_edge),
                    width,
                )
            return self._fit_body_rows(raw, width)
        try:
            key = (
                type(self),
                type(entry),
                entry.id,
                width,
                theme,
                muted,
                compact,
                tuple(getattr(entry, name) for name in _body_key_fields(type(entry))),
            )
            cached = _RUNNING_BODY_CACHE.get(key)
        except TypeError:
            # An entry a plugin defined may carry an unhashable field: draw it fresh.
            return self._fit_body_rows(
                self._compute_body_lines(entry, width, theme, muted, compact, running, frame), width
            )
        if cached is not None:
            return cached
        body = self._fit_body_rows(self._compute_body_lines(entry, width, theme, muted, compact, running, frame), width)
        if len(_RUNNING_BODY_CACHE) >= _RUNNING_BODY_CACHE_LIMIT:
            _RUNNING_BODY_CACHE.clear()
        _RUNNING_BODY_CACHE[key] = body
        return body

    def _compute_body_lines(
        self,
        entry: T,
        width: int,
        theme: Theme,
        muted: Style,
        compact: bool,
        running: bool,
        frame: int = 0,
    ) -> list[TextLine]:
        """Build the rows under the heading: live activity, compact summary, or the bounded body."""
        live = self.live_body_lines(entry, width, theme, muted, frame) if running else []
        if live:
            return live
        if compact and not entry.expanded:
            if entry.status is EntryStatus.FAILED:
                return self.error_summary_lines(entry, width, theme, muted)
            return []
        lines = list(self.body_lines(entry, width, theme, muted))
        if entry.expanded and entry.external_arguments is not None:
            # A diff replaces the ordinary result preview. Recover the recorded result before adding the input.
            if isinstance(entry, FileChangeEntry) and entry.shows_diff and entry.text:
                lines.append(TextLine((Span(f"{' ' * (CONTENT_INDENT * 2)}Result:", muted),)))
                lines.extend(self.output_lines(entry, width, theme, muted, language=None))
            arg_text = entry.external_arguments
            arg_lang = "json" if arg_text.lstrip().startswith(("{", "[")) else None
            lines.append(TextLine((Span(f"{' ' * (CONTENT_INDENT * 2)}Arguments:", muted),)))
            lines.extend(
                self.detail_lines(
                    arg_text,
                    width,
                    theme,
                    muted,
                    limit=TOOL_EXPANDED_ROWS,
                    language=arg_lang,
                )
            )
        return lines

    def live_body_lines(self, entry: T, width: int, theme: Theme, muted: Style, frame: int) -> list[TextLine]:
        """Return live streaming rows shown while running (even in compact mode); defaults to ``live_lines``."""
        del theme, frame
        return self.live_lines(entry, width, muted)

    @staticmethod
    def error_summary_lines(entry: ToolEntry, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        """Return a single-line error summary for a failed tool call in compact mode."""
        if not entry.text:
            return []
        cleaned = terminal_safe(entry.text)
        first = next((line.strip() for line in cleaned.splitlines() if line.strip()), "")
        if not first:
            return []
        tone = blend(theme.subtle, theme.error, 0.5)
        room = max(1, width - CONTENT_INDENT * 2)
        summary = truncate(first, room)
        return [TextLine((Span(f"{' ' * CONTENT_INDENT}\u2514 ", muted), Span(summary, Style(foreground=tone))))]

    def after_title(self, entry: T, theme: Theme) -> list[Span]:
        """Return what follows the title on the heading row; a plain tool has nothing to add."""
        return []

    def live_lines(self, entry: T, width: int, muted: Style) -> list[TextLine]:
        """Return activity important enough to show even in compact mode, if any."""
        return []

    def body_lines(self, entry: T, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        """Return the rows under the heading: the tool's output, bounded, or that it is running."""
        return self.output_lines(entry, width, theme, muted, language=None)

    @staticmethod
    def output_lines(
        entry: ToolEntry, width: int, theme: Theme, muted: Style, *, language: str | None
    ) -> list[TextLine]:
        """Return the bounded preview of a tool's output, highlighted as ``language`` when it has one."""
        output = f"Running{ELLIPSIS}" if entry.running else entry.text
        if not output:
            return []
        limit = TOOL_EXPANDED_ROWS if entry.expanded else TOOL_PREVIEW_ROWS
        # What a failed call printed is the reason it failed: tinted toward the error colour, still readable.
        tone = blend(theme.subtle, theme.error, 0.5) if entry.status is EntryStatus.FAILED else None
        return ToolPresenter.detail_lines(output, width, theme, muted, limit=limit, language=language, tone=tone)

    @staticmethod
    def detail_lines(
        output: str,
        width: int,
        theme: Theme,
        muted: Style,
        *,
        limit: int,
        language: str | None,
        tone: str | None = None,
    ) -> list[TextLine]:
        """Draw a bounded group of detail rows below the heading, in ``tone`` when the caller has one."""
        inner = max(1, width - CONTENT_INDENT * 2)
        gutter = Style(foreground=theme.hairline)
        lines: list[TextLine] = []
        if language is None:
            rows, omitted = bounded_rows(output, inner, limit)
            detail = Style(foreground=tone or theme.subtle)
            for index, row in enumerate(rows):
                lead = _hook(index, len(rows), bool(omitted))
                lines.append(TextLine((Span(lead, gutter), Span(row, detail))))
        else:
            styled_rows, omitted = bounded_highlighted_rows(output, inner, limit, language, theme.code)
            for index, spans in enumerate(styled_rows):
                lead = _hook(index, len(styled_rows), bool(omitted))
                lines.append(TextLine((Span(lead, gutter), *spans)))
        if omitted:
            lines.append(TextLine((Span(f"{' ' * CONTENT_INDENT}\u2514 {ELLIPSIS} {omitted} more rows", muted),)))
        return lines


class NamedToolPresenter(ToolPresenter[T]):
    """A tool presenter that claims the tools it names, and leaves every other tool to the next presenter."""

    names: ClassVar[frozenset[str]] = frozenset()
    requires: ClassVar[type[ToolEntry] | None] = None
    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim a tool row by the tool's own name; any other row goes on.

        A presenter that reads fields only its family's entry carries names that class in :attr:`requires`, so a
        plain entry for the same tool — one a handler opened without its family class — is left to the fallback
        instead of failing on a field it does not have.
        """
        if not isinstance(entry, ToolEntry) or entry.presentation_tool not in self.names:
            return next(entry)
        if self.requires is not None and not isinstance(entry, self.requires):
            return next(entry)
        return self


#: Where a successful one-to-one message is followed. Sessions lists every live broker peer; Subdaemons lists this
#: session's explicitly linked daemon records, where ``h`` opens the selected row's transcript.
MESSAGE_FOLLOW_HINT = "Follow in /hub \u2192 Sessions or Subdaemons"


class SessionMessagePresenter(NamedToolPresenter[MessageEntry]):
    """A message the agent sent to another session: what it said, then how it ended.

    Folded, the row shows the first lines of the message and the one-line outcome; expanded, every
    line of the message. The message comes first because it is the substance of the call; the outcome
    (``Delivered to work …``, or why it was not) is a line of its own underneath, in the colour of the
    result — muted when it went, the error colour when it did not. A successful one-to-one send also
    carries where to follow it, after the outcome when that row has room and on a quiet row under it
    when it does not; a send with no outcome line puts the quiet hint row after the message.
    """

    names = frozenset({"send_message"})
    requires = MessageEntry

    def body_lines(self, entry: MessageEntry, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        """Return the message, bounded as any tool output is, and the outcome under it."""
        if entry.running:
            return []
        inner = max(1, width - CONTENT_INDENT * 2)
        limit = TOOL_EXPANDED_ROWS if entry.expanded else TOOL_PREVIEW_ROWS
        detail = Style(foreground=theme.subtle)
        gutter = Style(foreground=theme.hairline)
        lines: list[TextLine] = []
        rows, omitted = bounded_rows(entry.message, inner, limit) if entry.message else ([], 0)
        for index, row in enumerate(rows):
            lead = _hook(index, len(rows), bool(omitted) or bool(entry.text))
            lines.append(TextLine((Span(lead, gutter), Span(row, detail))))
        if omitted:
            lines.append(
                TextLine(
                    (Span(f"{' ' * CONTENT_INDENT}\u2514 ", gutter), Span(f"{ELLIPSIS} {omitted} more rows", muted))
                )
            )
        if entry.text:
            ended = Style(foreground=theme.error if entry.status is EntryStatus.FAILED else theme.muted)
            # An arrow, so the answer is not read as the last line of the message above it. The outcome and the
            # hint below use the same body width as the message: the transcript already reserves the right margin.
            outcome, more = bounded_rows(entry.text, inner, 3 if entry.expanded else 1)
            for index, row in enumerate(outcome):
                lead = f"{' ' * CONTENT_INDENT}\u2192 " if index == 0 else " " * (CONTENT_INDENT * 2)
                lines.append(TextLine((Span(f"{lead}{row}", ended),)))
            if more and not entry.expanded:
                lines[-1] = TextLine((Span(f"{lines[-1].text} {ELLIPSIS}", ended),))
        if entry.group or not entry.to or entry.status is not EntryStatus.COMPLETED:
            return lines
        hint = Style(foreground=theme.muted)
        if entry.text:
            suffix = f" {SEPARATOR} {MESSAGE_FOLLOW_HINT}"
            used = max(0, display_width(lines[-1].text) - (CONTENT_INDENT + 2))
            if used + display_width(suffix) <= inner:
                lines[-1] = TextLine((*lines[-1].spans, Span(suffix, hint)))
                return lines
        lines.append(TextLine((Span(f"{' ' * (CONTENT_INDENT * 2)}{truncate(MESSAGE_FOLLOW_HINT, inner)}", hint),)))
        return lines


class ReadPresenter(NamedToolPresenter[ReadEntry]):
    """A file that was read: the body is highlighted as the language the file is in, and the row says how much."""

    names = frozenset({"read_file", "read"})
    requires = ReadEntry

    def after_title(self, entry: ReadEntry, theme: Theme) -> list[Span]:
        """Say how many lines came back, beside the title rather than inside it.

        A field of the row survives what a title does not: `restate_tool` rewrites the title from the arguments, and
        the count is drawn from the entry, the way an edit's ``+N -N`` is. A row too narrow for the title and the
        count together cuts the count, as it cuts any tail — an edit's counts go the same way.
        """
        if entry.lines is None:
            return []
        return [Span(f" \u00b7 {entry.lines} line" + ("" if entry.lines == 1 else "s"), Style(foreground=theme.subtle))]

    def body_lines(self, entry: ReadEntry, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        """Show inline terminal image preview for picture reads, or highlighted source code."""
        if entry.picture and entry.status is EntryStatus.COMPLETED and entry.path:
            inner = max(8, width - CONTENT_INDENT * 2)
            max_cols, max_rows = fit_image_box(inner, expanded=entry.expanded)
            img_bg = theme.background or theme.surface
            rendered = render_image_file(entry.path, max_cols=max_cols, max_rows=max_rows, background=img_bg)
            if rendered is not None:
                gutter = Style(foreground=theme.hairline)
                lines: list[TextLine] = []
                for idx, img_line in enumerate(rendered.lines):
                    lead = _hook(idx, len(rendered.lines), True)
                    meta: dict[str, object] = {"picture_preview": True}
                    if rendered.placement is not None:
                        meta["image_placement"] = (rendered.placement, idx, display_width(lead))
                    lines.append(TextLine((Span(lead, gutter), *img_line.spans), metadata=meta))
                hint = "click to shrink" if entry.expanded else "click to enlarge"
                caption = (
                    f"{' ' * CONTENT_INDENT}\u2514 {rendered.orig_width}\u00d7{rendered.orig_height} "
                    f"{SEPARATOR} {format_image_size(rendered.byte_size)} {SEPARATOR} {hint}"
                )
                lines.append(TextLine((Span(truncate(caption, width), Style(foreground=theme.tools.image)),)))
                return lines
        return self.output_lines(entry, width, theme, muted, language=entry.language)


def _has_picture_preview(lines: list[TextLine]) -> bool:
    """Return whether ``lines`` carry a rendered terminal picture preview (never viewport-sliced)."""
    return any(isinstance(line.metadata, dict) and bool(line.metadata.get("picture_preview")) for line in lines)


def _change_counts(added: int, removed: int, theme: Theme) -> list[Span]:
    """Return ``+N`` and ``-M`` in bold semantic ink; a zero is left out."""
    spans: list[Span] = []
    if added:
        spans.append(Span(" "))
        spans.append(Span(f"+{added}", Style(foreground=theme.addition, bold=True)))
    if removed:
        spans.append(Span(" "))
        spans.append(Span(f"-{removed}", Style(foreground=theme.deletion, bold=True)))
    return spans


#: Most paired-diff computations kept across width changes. Pairing runs token-level
#: ``SequenceMatcher`` and depends only on ``entry.diff``, never on width or theme; caching by
#: tuple identity lets a panel resize or theme switch reuse the word-level diff in O(1).
_PAIRED_DIFF_CACHE_LIMIT = 1024
_PAIRED_DIFF_CACHE: dict[int, tuple[tuple[tuple[str, str], ...], list[tuple[str, tuple[object, ...]]]]] = {}


def _paired_diff_rows(diff: tuple[tuple[str, str], ...]) -> list[tuple[str, tuple[Any, ...]]]:
    """Return cached token-paired diff rows for ``diff``, computing once per diff tuple."""
    key = id(diff)
    cached = _PAIRED_DIFF_CACHE.get(key)
    if cached is not None and cached[0] is diff:
        return cached[1]
    rows: list[tuple[str, tuple[Any, ...]]] = paired_rows([(sign, terminal_safe(text)) for sign, text in diff])
    if len(_PAIRED_DIFF_CACHE) >= _PAIRED_DIFF_CACHE_LIMIT:
        _PAIRED_DIFF_CACHE.pop(next(iter(_PAIRED_DIFF_CACHE)))
    _PAIRED_DIFF_CACHE[key] = (diff, rows)
    return rows


class FileChangePresenter(NamedToolPresenter[F]):
    """A tool that changed a file: the lines it changed beside the name, and the change under it.

    What a write and an edit share. They differ only in whether anything is taken away
    (:meth:`removed`), so the diff, the colours, the cut at the width and the preview limits are
    written once.
    """

    def removed(self, entry: F) -> int:
        """Return the lines the change removes; a change that cannot remove any says none."""
        return 0

    def after_title(self, entry: F, theme: Theme) -> list[Span]:
        """Show how many lines the change adds and removes."""
        return _change_counts(entry.added, self.removed(entry), theme)

    def body_lines(self, entry: F, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        """Show the change once the call has succeeded; before that, and if it failed, the usual body."""
        if not entry.shows_diff:
            return super().body_lines(entry, width, theme, muted)
        return self._diff_lines(entry, width, theme, muted)

    @staticmethod
    def _diff_lines(entry: FileChangeEntry, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        """Draw the change an edit made: additions and deletions in the colours the counts wear.

        A row is cut at the width rather than wrapped, so one long line cannot push the rest of
        the diff off the screen; the break between two edits is drawn quiet, and what is past the
        preview is counted the way a long output's is.

        A line that replaces another one is marked word by word: the tokens it rewrote sit on the
        deeper band (:attr:`Theme.addition_emphasis_fill`, :attr:`Theme.deletion_emphasis_fill`),
        so a one-word change says which word it is rather than one whole line against another.
        Only the band changes, the way delta and GitHub's diff view mark a word: the text keeps the
        colour its line has, and nothing is set in bold.
        """
        limit = TOOL_EXPANDED_DIFF_ROWS if entry.expanded else TOOL_PREVIEW_ROWS
        # The transcript's right margin is already reserved around this row, so the band runs the
        # whole room the row has left past its hook rather than keeping a second margin of its own.
        room = max(1, width - CONTENT_INDENT * 2)
        # A row is cleaned before it is cut into runs, not after: an escape sequence the model wrote would
        # otherwise be split across two of them, and the half without the escape would reach the canvas as
        # its own parameter bytes. Every row is paired and only then bounded, so a window that stops in the
        # middle of a block still marks the removals it shows: the change is capped at MAX_DIFF_ROWS, and
        # pairing it costs less than a frame.
        rows = _paired_diff_rows(entry.diff)
        styles = {
            "+": Style(foreground=theme.addition, background=theme.addition_fill),
            "-": Style(foreground=theme.deletion, background=theme.deletion_fill),
            " ": Style(foreground=theme.subtle),
            "@": muted,
        }
        marked = {
            "+": Style(foreground=theme.addition, background=theme.addition_emphasis_fill),
            "-": Style(foreground=theme.deletion, background=theme.deletion_emphasis_fill),
        }
        gutter = Style(foreground=theme.hairline)
        lines: list[TextLine] = []
        for index, (sign, segments) in enumerate(rows[:limit]):
            lead = _hook(index, min(len(rows), limit), len(entry.diff) > limit)
            style = styles.get(sign, styles[" "])
            emphatic = marked.get(sign, style)
            spans = [Span(f"{sign} ", style)] if sign != "@" else []
            spans += [Span(part.text, emphatic if part.emphasis else style) for part in segments]
            cut = list(truncate_spans(spans, room))
            if style.background is not None:
                # A band runs the width of the row, so a short line is as much a line as a long one.
                cut.append(Span(" " * max(0, room - sum(span.width for span in cut)), style))
            lines.append(TextLine((Span(lead, gutter), *cut)))
        omitted = len(entry.diff) - limit
        if omitted > 0:
            lines.append(
                TextLine(
                    (Span(f"{' ' * CONTENT_INDENT}\u2514 ", gutter), Span(f"{ELLIPSIS} {omitted} more rows", muted))
                )
            )
        return lines


class WritePresenter(FileChangePresenter[WriteEntry]):
    """A file that was written whole: every line of it an addition."""

    names = frozenset({"write_file"})
    requires = WriteEntry


class EditPresenter(FileChangePresenter[EditEntry]):
    """A file that was edited: the lines added and removed, and the change."""

    names = frozenset({"edit", "replace_in_file"})
    requires = EditEntry

    def removed(self, entry: EditEntry) -> int:
        """Return the lines the edits remove."""
        return entry.removed


class DeletePresenter(NamedToolPresenter[DeleteEntry]):
    """A file that was deleted: the tool row names the file, and the deletion is the result."""

    names = frozenset({"delete_file"})


class ShellPresenter(NamedToolPresenter[ToolEntry]):
    """A shell command: the description (or command) is the title, and the command + output are the body."""

    names = frozenset({"bash"})

    def live_body_lines(self, entry: ToolEntry, width: int, theme: Theme, muted: Style, frame: int) -> list[TextLine]:
        """Render a live rolling terminal stream while a bash command runs (including in compact mode)."""
        if not isinstance(entry, ShellEntry) or not entry.running:
            return []
        inner = max(1, width - CONTENT_INDENT * 2)
        compact = current_tool_display() is ToolDisplayMode.COMPACT
        if compact and not entry.live_output:
            # Stay single-line in compact mode until live stdout/stderr bytes begin streaming.
            return []
        shell_hue = tool_color("bash", theme)
        lines: list[TextLine] = []
        if entry.description and entry.command:
            cmd_limit = 1 if compact else 2
            cmd_rows, _ = bounded_highlighted_rows(entry.command, max(1, inner - 2), cmd_limit, "bash", theme.code)
            for idx, spans in enumerate(cmd_rows):
                lead = _hook(idx, len(cmd_rows), True)
                prefix = "$ " if idx == 0 else "  "
                lines.append(TextLine((Span(lead, muted), Span(prefix, muted), *spans)))
        if entry.live_output:
            cleaned = terminal_safe(entry.live_output)
            all_raw = [line for line in cleaned.splitlines() if line.strip()]
            char_budget = max(256, max(1, inner - 2) * LIVE_SHELL_ROWS * 4)
            wrapped: list[str] = []
            for raw in all_raw[-LIVE_SHELL_ROWS * 3 :]:
                snippet = raw[-char_budget:] if len(raw) > char_budget else raw
                wrapped.extend(wrap_columns(snippet, max(1, inner - 2)))
            tail = wrapped[-LIVE_SHELL_ROWS:]
            total = len(tail)
            for idx, row_text in enumerate(tail):
                ratio = (idx + 1) / max(1, total)
                text_fg = theme.text if idx == total - 1 else blend(theme.muted, theme.subtle, 0.45 + 0.55 * ratio)
                rail = f"{' ' * CONTENT_INDENT}\u2502 "
                lines.append(
                    TextLine(
                        (
                            Span(rail, Style(foreground=theme.hairline)),
                            Span(truncate(row_text, inner), Style(foreground=text_fg)),
                        )
                    )
                )
            footer = f"{' ' * CONTENT_INDENT}\u2514 live {SEPARATOR} {len(all_raw)} lines"
            lines.append(TextLine((Span(truncate(footer, width), Style(foreground=shell_hue)),)))
        elif not compact:
            lines.append(
                TextLine(
                    (
                        Span(f"{' ' * CONTENT_INDENT}\u2514 ", muted),
                        Span(f"Running{ELLIPSIS}", muted),
                    )
                )
            )
        return lines

    def body_lines(self, entry: ToolEntry, width: int, theme: Theme, muted: Style) -> list[TextLine]:
        """Show the highlighted command above its output when a description took the title slot."""
        if not isinstance(entry, ShellEntry) or not entry.description or not entry.command:
            return super().body_lines(entry, width, theme, muted)
        inner = max(1, width - CONTENT_INDENT * 2)
        cmd_limit = TOOL_EXPANDED_ROWS if entry.expanded else 2
        cmd_rows, cmd_omitted = bounded_highlighted_rows(
            entry.command, max(1, inner - 2), cmd_limit, "bash", theme.code
        )
        has_output = entry.running or bool(entry.text)
        lines: list[TextLine] = []
        for index, spans in enumerate(cmd_rows):
            lead = _hook(index, len(cmd_rows), bool(cmd_omitted) or has_output)
            prefix = "$ " if index == 0 else "  "
            lines.append(
                TextLine(
                    (
                        Span(lead, muted),
                        Span(prefix, muted),
                        *spans,
                    )
                )
            )
        if cmd_omitted:
            hook = "\u2502 " if has_output else "\u2514 "
            lines.append(TextLine((Span(f"{' ' * CONTENT_INDENT}{hook}{ELLIPSIS} {cmd_omitted} more rows", muted),)))
        lines.extend(self.output_lines(entry, width, theme, muted, language=None))
        return lines


class SearchPresenter(NamedToolPresenter[ToolEntry]):
    """A listing or a content search: the pattern and where it looked are the title."""

    names = frozenset({"glob", "grep"})


class WebSearchPresenter(NamedToolPresenter[ToolEntry]):
    """A web search: the endpoint ran it, so the query is the whole of the row's title.

    Hosted searches wait on the provider's backend with no incremental stdout stream, so a
    running row spins a braille spinner in its gutter until the search finishes.
    """

    names = frozenset({"web_search"})
    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim ``web_search`` and provider-suffixed variants (e.g. ``web_search_preview``)."""
        if isinstance(entry, ToolEntry) and _is_web_search_tool(entry.presentation_tool):
            return self
        return next(entry)

    def running_pulse(self, entry: ToolEntry, frame: int) -> int:
        """Return the braille spinner index while the hosted search is still running."""
        return spinner_index(frame) if entry.running else 0

    def running_symbol(self, entry: ToolEntry, frame: int) -> str:
        """Return the rotating braille spinner glyph while the hosted search runs."""
        return spinner_glyph(frame)


class AskUserPresenter(NamedToolPresenter[ToolEntry]):
    """A question put to the reader: the body is what they did, not the shell's payload."""

    names = frozenset({"ask_user"})


class TodoPresenter(NamedToolPresenter[ToolEntry]):
    """A plan update: the number of steps is the story."""

    names = frozenset({"todo_write"})


class SkillPresenter(NamedToolPresenter[ToolEntry]):
    """A skill whose instructions were read."""

    names = frozenset({"read_skill"})


class TaskPresenter(NamedToolPresenter[ToolEntry]):
    """Work handed to a subagent: the profile names the row, and the report is the body."""

    names = frozenset({"task"})

    def live_lines(self, entry: ToolEntry, width: int, muted: Style) -> list[TextLine]:
        if not isinstance(entry, TaskEntry):
            return []
        if entry.external_arguments is not None:
            if not entry.activity:
                return []
            shown = terminal_safe(entry.activity).replace("\n", " ")
        else:
            shown = terminal_safe(entry.activity).replace("\n", " ") if entry.activity else "Starting subagent…"
        lead = f"{' ' * CONTENT_INDENT}\u2514 "
        text = truncate(shown, max(1, width - display_width(lead)))
        return [TextLine((Span(lead, muted), Span(text, muted)))]


class HistoryPresenter(NamedToolPresenter[ToolEntry]):
    """A read of what was said before, with a session or in a group."""

    names = frozenset({"message_history"})


class GroupPresenter(NamedToolPresenter[ToolEntry]):
    """A change to a group chat: what was done, to which group, and with whom."""

    names = frozenset({"manage_group"})


#: Files listed under "Changed N files" before the rest are counted. A request that rewrote forty
#: files has a summary that is a summary, not the list of them.
MAX_CHANGED_ROWS = 8


class ChangesPresenter(Presenter[ChangesEntry]):
    """Say which files a request changed: one line for one file, a short list for several.

    ::

        Changed src/app.py +4 -1

        Changed 3 files
          src/app.py +4 -1
          src/new.py +40
          old.py deleted

    The same colours as the tool rows above it, so a count means the same thing in both places.
    """

    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim the changed-files summary, and nothing else."""
        return self if entry.kind is EntryKind.CHANGES else next(entry)

    def lines(self, entry: ChangesEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Return the summary under a blank separator, each row cut at the width."""
        muted = Style(foreground=theme.muted)
        room = max(1, width)
        files = entry.files
        if len(files) == 1:
            rows = [TextLine(), self._row("Changed ", files[0], theme, muted, room)]
        else:
            shown = files[:MAX_CHANGED_ROWS]
            rows = [TextLine(), TextLine((Span(f"Changed {len(files)} files", Style(foreground=theme.subtle)),))]
            rows.extend(self._row("  ", item, theme, muted, room) for item in shown)
            if len(files) > len(shown):
                rows.append(TextLine((Span(f"  {ELLIPSIS} and {len(files) - len(shown)} more", muted),)))
        return [layout_rich_lines((row,), room, wrap=False)[0] if row.spans else row for row in rows]

    @staticmethod
    def _row(lead: str, item: FileSummary, theme: Theme, muted: Style, room: int) -> TextLine:
        """One file: its name, then what happened to it."""
        counts = (
            [Span(" deleted", Style(foreground=theme.deletion))]
            if item.deleted
            else _change_counts(item.added, item.removed, theme)
        )
        used = display_width(lead) + sum(display_width(span.text) for span in counts)
        name = truncate(item.path, max(1, room - used))
        # The word is quiet, the file is what the line is about.
        return TextLine((Span(lead, muted), Span(name, Style(foreground=theme.text)), *counts))


class MarkdownPresenter(Presenter[MarkdownEntry]):
    """Present a Markdown row by serving its parsed document rather than rendering rows.

    The reply streams in, so rendering it again per token would make a long answer
    cost more with every word. The entry's ``Markdown`` parses incrementally and
    serves its lines on demand; this presenter wraps that once, behind the blank
    row that separates it from the row above, and afterwards only keeps the
    palette current. That is why it overrides :meth:`block` and does not use the
    look-keyed cache: the source is the cache.
    """

    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim a Markdown row that a more specific answer or message presenter did not take first."""
        return self if isinstance(entry, MarkdownEntry) else next(entry)

    def lines(self, entry: MarkdownEntry, width: int, theme: Theme, frame: int) -> list[TextLine]:
        """Return every row of the document at one width, for a caller that wants them all."""
        entry.markdown.theme = theme
        source = LeadingGap(MarkdownSource(entry.markdown))
        return [source.line(index, width) for index in range(source.count(width))]

    def block(self, entry: MarkdownEntry, width: int, theme: Theme, frame: int, owner: Presenters) -> LineSource:
        """Keep streamed Markdown virtualized instead of re-rendering it per frame.

        The document is indented past the gutter and laid out narrower by the
        transcript's right-hand breathing margin, so it wraps inside the same box
        as every other row.
        """
        entry.markdown.theme = theme
        if entry.block is None:
            entry.block = Indented(ReservedRight(LeadingGap(MarkdownSource(entry.markdown))))
        return entry.block


class AnswerPresenter(MarkdownPresenter):
    """Present the model's reply as it streams in."""

    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim the model's reply, and nothing else."""
        return self if entry.kind is EntryKind.ANSWER else next(entry)


class MessagePresenter(MarkdownPresenter):
    """Present Markdown that is not a reply, such as a command's output."""

    pure_dispatch = True

    def handle(self, entry: Entry, next: NextPresenter) -> Presenter[Any]:
        """Claim Markdown that is not a reply, and nothing else."""
        return self if entry.kind is EntryKind.MESSAGE else next(entry)


BUILTIN_PRESENTERS: tuple[Presenter[Any], ...] = (
    WelcomePresenter(),
    UserPresenter(),
    NoticePresenter(),
    AnnouncementPresenter(),
    AnswerPresenter(),
    MessagePresenter(),
    WaitPresenter(),
    ThinkingPresenter(),
    ToolPresenter(),
    ChangesPresenter(),
    RelayPresenter(),
    ReadPresenter(),
    WritePresenter(),
    EditPresenter(),
    SessionMessagePresenter(),
    DeletePresenter(),
    ShellPresenter(),
    SearchPresenter(),
    WebSearchPresenter(),
    AskUserPresenter(),
    TodoPresenter(),
    SkillPresenter(),
    TaskPresenter(),
    HistoryPresenter(),
    GroupPresenter(),
)

#: How a transcript draws entries when nothing has registered a presenter: the built-in ones, at the
#: lowest priority, which is also what the built-in plugin registers them with for a real run.
DEFAULT_PRESENTERS = Presenters(BUILTIN_PRESENTERS)


def render_entry(
    entry: Entry, width: int, theme: Theme, frame: int, *, presenters: Presenters = DEFAULT_PRESENTERS
) -> list[TextLine]:
    """Render one entry's rows now, through the presenter for its kind."""
    return presenters.lines(entry, width, theme, frame)


def block_for(
    entry: Entry, width: int, theme: Theme, frame: int, *, presenters: Presenters = DEFAULT_PRESENTERS
) -> LineSource:
    """Return an entry's rows as a line source, rendering again only when its look changed."""
    return presenters.block(entry, width, theme, frame)


def _running_label(text: str, theme: Theme, frame: int) -> tuple[Span, ...]:
    """Pulse the waiting row: one frame count drives the marker and the highlight.

    The row moves for a second — the marker lit, the highlight crossing
    the label — and then rests for a second, in which neither moves: the marker is
    the quiet ink's dot so the row keeps its shape without blinking, and the label
    is painted flat. Both halves read the same frame counter, so neither depends
    on how often the terminal repaints, and the marker is in step with the status
    bar's icon. Only the waiting row is drawn with this, which is what makes it
    the one thing that moves.
    """
    resting = Style(foreground=theme.accent_bright)
    if not moving(frame):
        return (Span(f"{RUNNING_GLYPHS[1]} ", Style(foreground=theme.muted)), Span(text, resting))
    label = SweepSpan(text, resting, peak=Style(foreground=theme.text), ramp=WAIT_RAMP)
    return (Span(f"{RUNNING_GLYPHS[0]} ", resting), *sweep_spans(label, sweep_column(frame, label.travel)))
