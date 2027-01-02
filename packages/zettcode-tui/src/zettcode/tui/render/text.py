"""Unicode-aware text measurement, wrapping, and clamping."""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import lru_cache

from wcwidth import wcwidth

from .style import DEFAULT_STYLE, Span, Style

ELLIPSIS = "…"
_WORD_SPLIT = re.compile(r" +|[^ ]+")


@lru_cache(maxsize=1 << 16)
def cell_glyph(character: str) -> tuple[str, int]:
    """Return the paintable glyph and the columns it occupies.

    Combining marks stay zero-width. Control characters cannot be painted
    safely, so they are replaced by a single-column placeholder rather than
    being allowed to reach the terminal as an escape.
    """
    if len(character) == 1 and " " <= character <= "~":
        return character, 1
    width = wcwidth(character)
    if width < 0:
        return "�", 1
    return character, width


@lru_cache(maxsize=1 << 16)
def character_width(character: str) -> int:
    """Return the columns one character occupies on screen.

    Remembered, because the same few thousand characters make up almost all of the
    text a terminal shows, and a cache hit is answered without running any Python:
    measuring a screenful of Chinese is a hundred thousand of these.
    """
    return cell_glyph(character)[1]


def display_width(text: str) -> int:
    """Return the columns a string occupies, counting wide glyphs as two."""
    if text.isascii() and text.isprintable():
        # Printable ASCII is one column a character, and it is nearly all of what a
        # terminal shows; measuring it one character at a time is the cost this skips.
        return len(text)
    return sum(map(character_width, text))


def slice_columns(text: str, start: int, end: int) -> str:
    """Return the characters overlapping the half-open column range.

    Args:
        text: Source string measured in display columns, not code points.
        start: First column to include.
        end: Column to stop before; a wide glyph is kept when it overlaps the
            range at all, so the result can be one column wider than requested.
    """
    if not text or end <= 0 or start >= end:
        return ""
    if text.isascii() and text.isprintable():
        return text[0 if start < 0 else start : end]
    output: list[str] = []
    column = 0
    for character in text:
        width = character_width(character)
        if column >= end:
            break
        if column + width > start:
            output.append(character)
        column += width
    return "".join(output)


def truncate(text: str, width: int, *, ellipsis: str = ELLIPSIS) -> str:
    """Clamp text to a column budget, reserving room for the ellipsis.

    Args:
        text: Source string.
        width: Column budget; zero or less yields an empty string.
        ellipsis: Suffix appended when text is cut; dropped when it would not
            itself fit in ``width``.
    """
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    suffix = ellipsis if display_width(ellipsis) <= width else ""
    # A wide glyph that straddles the cut is left out rather than kept whole: the budget is the budget,
    # and a result one column over it shifts every column after it on that line (which is what made a
    # truncated CJK title push a table's columns out by one).
    remaining = width - display_width(suffix)
    kept: list[str] = []
    used = 0
    for character in text:
        size = character_width(character)
        if used + size > remaining:
            break
        kept.append(character)
        used += size
    return "".join(kept) + suffix


def truncate_spans(spans: Sequence[Span], width: int) -> tuple[Span, ...]:
    """Clamp styled fragments to a column budget, marking overflow with an ellipsis.

    The styles travel with the characters they were attached to, so a clipped
    line keeps every colour it had up to the cut and the ellipsis wears the last
    surviving style.

    Args:
        spans: Fragments in paint order.
        width: Column budget; the ellipsis is carved out of it.
    """
    if width <= 0:
        return ()
    if sum(span.width for span in spans) <= width:
        return tuple(spans)
    remaining = max(0, width - 1)
    clipped: list[Span] = []
    for span in spans:
        source = span.text
        end = 0
        for index, character in enumerate(source):
            size = character_width(character)
            if size > remaining:
                break
            end = index + 1
            remaining -= size
        if end:
            clipped.append(Span(source[:end], span.style))
        if remaining == 0 or end < len(source):
            break
    style = clipped[-1].style if clipped else spans[0].style if spans else Style()
    clipped.append(Span(ELLIPSIS, style))
    return tuple(clipped)


def wrap_words(text: str, width: int) -> list[str]:
    """Wrap one logical line of prose at a column budget, breaking between words where it can.

    A word that fits a row is never split: it moves to the next row whole, and the space it was set
    off by is dropped at the break rather than starting a row with a gap. A word wider than a row of
    its own — a long path, an address, text with no spaces at all — is broken at the budget, never
    mid-character, because there is nowhere kinder to break it. Leading space is kept on the first row,
    and a run of spaces inside a line that has to wrap becomes one.

    This is for sentences; code and command output keep :func:`wrap_columns`, where a column is a
    column and a space is a character to preserve.

    Args:
        text: Source line; embedded newlines are not treated specially.
        width: Column budget per row, floored at 1.
    """
    width = max(1, width)
    if display_width(text) <= width:
        return [text]
    indent = text[: len(text) - len(text.lstrip(" "))]
    rows: list[str] = []
    current = indent if display_width(indent) < width else ""
    used = display_width(current)
    for word in text.lstrip(" ").split(" "):
        if not word:
            continue
        size = display_width(word)
        gap = 1 if current.strip() else 0
        if used + gap + size <= width:
            current += (" " if gap else "") + word
            used += gap + size
            continue
        if current.strip():
            rows.append(current)
            current, used = "", 0
        pieces = wrap_columns(word, width)  # a word that fits a row comes back whole, so only a longer one is cut
        rows.extend(pieces[:-1])
        current = pieces[-1]
        used = display_width(current)
    rows.append(current)
    return rows or [""]


def wrap_columns(text: str, width: int) -> list[str]:
    """Hard-wrap one logical line at a column budget, never mid-character.

    Args:
        text: Source line; embedded newlines are not treated specially.
        width: Column budget per row, floored at 1.
    """
    width = max(1, width)
    if text.isascii() and text.isprintable():
        # One column a character, so a row is exactly ``width`` characters and the
        # last is whatever is left. An empty line is still one (empty) row.
        return [text[start : start + width] for start in range(0, len(text), width)] or [""]
    lines: list[str] = []
    start = 0
    used = 0
    for index, character in enumerate(text):
        char_width = character_width(character)
        if index > start and used + char_width > width:
            lines.append(text[start:index])
            start = index
            used = 0
        used += char_width
    lines.append(text[start:])
    return lines


def count_wrapped_rows(text: str, width: int) -> int:
    """Return how many rows :func:`wrap_columns` would make of one line, without making them.

    A caller that only needs to say how many rows lie beyond the ones it shows — a
    tool result's "… 40 more rows" — should not build every one of them to count.

    Args:
        text: Source line; embedded newlines are not treated specially.
        width: Column budget per row, floored at 1.
    """
    width = max(1, width)
    if text.isascii() and text.isprintable():
        return max(1, -(-len(text) // width))
    # Count the rows ``wrap_columns`` would build without building them. ``has_chars``
    # distinguishes a row holding only zero-width combining marks from an empty one,
    # which is exactly what ``current`` truthiness does in the wrapping loop.
    rows = 1
    used = 0
    has_chars = False
    measure = character_width
    for character in text:
        char_width = measure(character)
        if has_chars and used + char_width > width:
            rows += 1
            used = 0
            has_chars = False
        used += char_width
        has_chars = True
    return rows


def expand_tabs(text: str, *, tab_size: int = 4, start_column: int = 0) -> str:
    """Replace tabs with spaces aligned to fixed tab stops.

    Args:
        text: Source string.
        tab_size: Cells between tab stops.
        start_column: Column the text begins at, so tab stops continue from the
            caller's indentation rather than restarting at zero.
    """
    if "\t" not in text:
        return text
    expanded: list[str] = []
    column = start_column
    for character in text:
        if character != "\t":
            expanded.append(character)
            column += character_width(character)
            continue
        spaces = tab_size - (column % tab_size)
        expanded.append(" " * spaces)
        column += spaces
    return "".join(expanded)


def expand_span_tabs(spans: Sequence[Span], *, tab_size: int = 4, start_column: int = 0) -> tuple[Span, ...]:
    """Expand tabs across span boundaries while preserving their styles.

    Args:
        spans: Fragments that may contain tabs.
        tab_size: Cells between tab stops.
        start_column: Column the first span begins at.
    """
    if not any("\t" in span.text for span in spans):
        return spans if isinstance(spans, tuple) else tuple(spans)
    expanded: list[Span] = []
    column = start_column
    for span in spans:
        if "\t" not in span.text:
            expanded.append(span)
            column += span.width
            continue
        parts: list[str] = []
        for character in span.text:
            if character == "\t":
                spaces = tab_size - (column % tab_size)
                parts.append(" " * spaces)
                column += spaces
            else:
                parts.append(character)
                column += character_width(character)
        if parts:
            expanded.append(Span("".join(parts), span.style))
    return tuple(expanded)


def wrap_spans(spans: Sequence[Span], width: int) -> list[tuple[Span, ...]]:
    """Hard-wrap styled runs at a column budget, never mid-character.

    Args:
        spans: Styled fragments forming one logical line.
        width: Column budget per row, floored at 1.

    Returns:
        One span tuple per row; a fragment split across rows keeps its style.
    """
    width = max(1, width)
    rows: list[tuple[Span, ...]] = []
    row: list[Span] = []
    chunk_parts: list[str] = []
    chunk_style: Style = DEFAULT_STYLE
    used = 0
    for span in spans:
        text = span.text
        if not text:
            continue
        style = span.style
        span_width = span.width
        if used + span_width <= width:
            # The whole fragment fits on this row, so no character of it can wrap:
            # it joins the run in progress when the style is the same and starts a
            # new one when it is not, exactly as placing it character by character
            # would, without visiting each character to say so.
            if chunk_parts and chunk_style is not style and chunk_style != style:
                row.append(Span("".join(chunk_parts), chunk_style))
                chunk_parts.clear()
            chunk_style = style
            chunk_parts.append(text)
            used += span_width
            continue
        if text.isascii() and text.isprintable():
            # Printable ASCII is one column per character, so slice whole rows at C speed.
            pos = 0
            length = len(text)
            if chunk_parts and chunk_style is not style and chunk_style != style:
                row.append(Span("".join(chunk_parts), chunk_style))
                chunk_parts.clear()
            chunk_style = style
            while pos < length:
                rem = width - used
                if rem <= 0:
                    if chunk_parts:
                        row.append(Span("".join(chunk_parts), chunk_style))
                        chunk_parts.clear()
                    rows.append(tuple(row))
                    row = []
                    used = 0
                    rem = width
                take = min(rem, length - pos)
                piece = text[pos : pos + take]
                pos += take
                used += take
                if pos < length:
                    if chunk_parts:
                        chunk_parts.append(piece)
                        row.append(Span("".join(chunk_parts), chunk_style))
                        chunk_parts.clear()
                    else:
                        row.append(Span(piece, style))
                    rows.append(tuple(row))
                    row = []
                    used = 0
                else:
                    chunk_parts.append(piece)
            continue
        if chunk_parts and chunk_style is not style and chunk_style != style:
            row.append(Span("".join(chunk_parts), chunk_style))
            chunk_parts.clear()
        chunk_style = style
        seg_start = 0
        measure = character_width
        for index, character in enumerate(text):
            char_width = measure(character)
            if used and used + char_width > width:
                if index > seg_start:
                    chunk_parts.append(text[seg_start:index])
                if chunk_parts:
                    row.append(Span("".join(chunk_parts), chunk_style))
                    chunk_parts.clear()
                rows.append(tuple(row))
                row = []
                used = 0
                seg_start = index
            used += char_width
        if seg_start < len(text):
            chunk_parts.append(text[seg_start:])
    if chunk_parts:
        row.append(Span("".join(chunk_parts), chunk_style))
    rows.append(tuple(row))
    return rows


def wrap_styled_words(
    spans: Sequence[Span],
    width: int,
    *,
    continuation_width: int | None = None,
) -> list[tuple[Span, ...]]:
    """Wrap styled text between words, keeping each fragment's style.

    When wrapping is needed, keep the first row's indent if it fits with its
    first word. Collapse interior spaces to one and drop spaces at row breaks.
    Only words wider than a row are hard-wrapped.

    Args:
        spans: Styled fragments forming one logical line.
        width: Column budget for the first row, floored at 1.
        continuation_width: Column budget for rows after the first, floored at
            1; defaults to ``width``. A hanging indent gives the continuation
            rows the narrower budget left after the indent.
    """
    width = max(1, width)
    continuation = width if continuation_width is None else max(1, continuation_width)
    if sum(span.width for span in spans) <= width:
        return [tuple(spans)]
    rows: list[tuple[Span, ...]] = []
    row: list[Span] = []
    word: list[Span] = []
    indent: list[Span] = []
    gap: Span | None = None
    used = 0

    def flush_word() -> None:
        nonlocal row, used
        if not word:
            return
        size = sum(span.width for span in word)
        if indent:
            leading = sum(span.width for span in indent)
            if leading + size <= width:
                row.extend(indent)
                used = leading
            indent.clear()
        budget = width if not rows else continuation
        if row and used + (1 if gap else 0) + size > budget:
            rows.append(tuple(row))
            row, used = [], 0
            budget = continuation
        if size > budget:
            pieces = wrap_spans(word, budget)
            if continuation != budget and len(pieces) > 1:
                # An overlong word starting on the first row: its first piece
                # claims that row, and the rest wraps against the continuation
                # budget rather than holding a first-row width on later rows.
                rows.append(pieces[0])
                rest = tuple(span for piece in pieces[1:] for span in piece)
                pieces = wrap_spans(rest, continuation)
            rows.extend(pieces[:-1])
            row = list(pieces[-1])
            used = sum(span.width for span in row)
        else:
            if row and gap:
                row.append(gap)
                used += 1
            row.extend(word)
            used += size
        word.clear()

    for span in spans:
        for part in _WORD_SPLIT.findall(span.text):
            if part.startswith(" "):
                if not (rows or row or word):
                    indent.append(Span(part, span.style))
                else:
                    flush_word()
                    gap = Span(" ", span.style)
            else:
                word.append(Span(part, span.style))
    flush_word()
    rows.append(tuple(row))
    return rows
