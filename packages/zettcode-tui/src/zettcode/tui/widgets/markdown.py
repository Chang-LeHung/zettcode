"""Streaming-safe Markdown rendering.

Completed blocks are parsed once and cached; only the still-open trailing block
is re-parsed as text streams in. That keeps a long streamed answer linear in
the number of blocks instead of re-parsing the whole document every frame.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import TypeAlias

from zettcode.tui import ELLIPSIS, RULE, SEPARATOR

from ..core.theme import DARK, Theme
from ..layout.scroll import LineSource, ScrollView
from ..render import Canvas, Span, Style, TextLine, highlight, layout_rich_lines, truncate_spans
from ..render.text import display_width, expand_tabs, wrap_styled_words
from ._math import render_formula

FENCE = "```"
_MATH_FENCE = "$$"
# A compact display occupies a whole line (with optional trailing sentence punctuation).
# A partial closing delimiter (or escape) is kept literal while streaming.
_TRAILING_MATH_PUNCT = r"([.,;:!?。，；：！？]?)"
_COMPACT_MATH = re.compile(rf"\$\$(?!\$)((?:[^$\\]|\\.)*)(\$\$?|\\)?{_TRAILING_MATH_PUNCT}")
TABLE_GAP = 3
TABLE_MIN_COLUMN = 4
TABLE_MAX_COLUMN = 60
#: Columns a list item is inset by, relative to the prose above it, so a list
#: reads as content under its heading instead of another paragraph.
LIST_INDENT = 2
_DISPLAY_FENCES = {"$$": "$$", r"\[": r"\]"}
_BRACKET_DISPLAY = re.compile(rf"\\\[((?:[^\\]|\\[^\]])*)(\\\]|\\)?{_TRAILING_MATH_PUNCT}")
_SHELL_CMD_BEFORE_QUOTE = re.compile(r"\b(?:sed|grep|egrep|fgrep|awk|gawk|perl|find|expr)\s+(?:-\S+\s+)*$")
_BRE_SIGNAL = re.compile(r"(?:^s/|\\\||\\[1-9])")
# Underscore emphasis needs a word boundary on both sides, as CommonMark does:
# otherwise ``replace_in_file`` would lose the underscores that spell it.
# A code span is opened by a run of backticks and closed by the same run, so
# ````` `a`-`b` ````` can hold backticks of its own; the run must not touch a
# longer run on either side, which is what the lookarounds check.
_CODE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
#: Inline markup other than code; code spans are matched first and hidden from
#: this pattern, so ``**a `b` c**`` keeps its code span instead of letting the
#: emphasis delimiters swallow the backticks.
_INLINE = re.compile(
    r"(~~.+?~~|\*\*.+?\*\*|__.+?__|\[[^]]+\]\([^)]+\)|(?<!\*)\*[^*]+\*(?!\*)|(?<![\w_])_[^_\n]+_(?![\w_]))"
)
# Code, link destinations and math are atomic while Markdown emphasis is matched.
_LINK_TARGET = re.compile(r"(?<=\]\()[^)]+(?=\))")
_ATOMIC_MARK = re.compile(r"\x00atom([0-9]+)\x00")
# Stop at another opener instead of rescanning the whole tail for every unmatched pair.
_INLINE_MATH = re.compile(
    r"(?<!\\)\\\((?P<body>(?:[^\\\x00\n]|\\[^()\x00\n])*)\\\)"
    r"|(?<!\\)\$\$(?!\$)(?P<display>(?:[^$\\\x00\n]|\\[^\x00\n])+)\$\$(?!\$)"
    r"|(?<!\\)\\+\$+|\$+"
)
_MATH_SIGNAL = re.compile(r"\\[A-Za-z]|(?<!\\)[^\\\w\s.*?()\[\]|]|[^\x00-\x7f]")
_INLINE_QUOTES = re.compile(r"(?<![\w\\])'(?:[^'\n])*'|(?<!\\)\"(?:[^\"\\\n]|\\.)*\"")
_DOLLAR_CLOSE = re.compile(r"(?<![\s$\\])\$(?![A-Za-z0-9$])")
_ESCAPED_DOLLAR = re.compile(r"(?<!\\)(\\+)\$")
_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_BULLET = re.compile(r"^(\s*)[-+*]\s+(.+)$")
_ORDERED = re.compile(r"^(\s*)(\d{1,3})[.)]\s+(.+)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_RULE = re.compile(r"^\s{0,3}(?:-{3,}|\*{3,}|_{3,})\s*$")
# An HTML entity or numeric character reference, in the forms CommonMark
# recognises: a name from the HTML5 list, or a decimal or hexadecimal code
# point, and always a semicolon. ``&amp`` is the four characters that spell it.
_ENTITY = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[a-zA-Z][a-zA-Z0-9]{1,31});")
#: The highest code point Unicode assigns; a reference above it names nothing.
_MAX_CODE_POINT = 0x10FFFF
#: What a reference to no character becomes: U+FFFD, the same glyph the canvas
#: uses for a control character it will not paint.
_REPLACEMENT = "\ufffd"
# Adjacent circled digits can overprint in terminal fonts: these code points
# have ambiguous East Asian width. Give runs an ASCII spelling before layout.
_CIRCLED_NUMBERS = re.compile(r"[\u2460-\u2473\u24ea]{2,}")
_CIRCLED_FALLBACK = {0x24EA: "(0)", **{0x2460 + n - 1: f"({n})" for n in range(1, 21)}}


def _prose(text: str) -> str:
    return _CIRCLED_NUMBERS.sub(lambda match: match[0].translate(_CIRCLED_FALLBACK), decode_entities(text))


@lru_cache(maxsize=1)
def entity_table() -> dict[str, str]:
    """Return the HTML5 named entities, keyed without their semicolon.

    The table ships with the interpreter, so it is the same list the Markdown
    specification's reference implementation reads; only the named forms are
    kept here, which are the ones a reference has to end with ``;``. It is
    built on the first render that meets an ``&``, so a document without one
    never pays for it.
    """
    from html.entities import html5

    return {name[:-1]: value for name, value in html5.items() if name.endswith(";")}


def decode_entities(text: str) -> str:
    """Return text with its entity and numeric character references decoded.

    A model writes ``&nbsp;`` for a character it must not lose — the indent in
    front of a heading, or an angle bracket it is writing *about* — and the six
    characters that spell the escape are not what it meant. Only the forms
    CommonMark recognises are decoded: a missing semicolon or an unknown name is
    left exactly as written, and a code point that is not a character becomes
    U+FFFD. A control character spelled this way is decoded too, and stopped
    where every other control character is, at the canvas.

    Args:
        text: One run of unmarked Markdown text; code spans and fenced code
            never reach this function, because their escapes are literal.
    """
    if "&" not in text:
        return text

    def replace_reference(match: re.Match[str]) -> str:
        token = match.group(0)
        if not token.startswith("&#"):
            return entity_table().get(token[1:-1], token)
        digits = token[2:-1]
        code = int(digits[1:], 16) if digits[:1] in ("x", "X") else int(digits)
        if code == 0 or code > _MAX_CODE_POINT or 0xD800 <= code <= 0xDFFF:
            return _REPLACEMENT
        return chr(code)

    return _ENTITY.sub(replace_reference, text)


def _strip_closing_math(line: str, closer: str) -> tuple[str, str] | None:
    """If ``line`` ends with an unescaped math ``closer`` (plus optional punctuation), return ``(before, suffix)``."""
    trimmed = line.rstrip()
    if not trimmed:
        return None
    suffix = ""
    if trimmed[-1] in ".,;:!?。，；：！？":
        suffix = trimmed[-1]
        trimmed = trimmed[:-1].rstrip()
    if not trimmed.endswith(closer):
        return None
    prefix = trimmed[: -len(closer)]
    if closer == _MATH_FENCE:
        if prefix.endswith("$"):
            return None
        backslashes = len(prefix) - len(prefix.rstrip("\\"))
        if backslashes % 2:
            return None
    else:
        backslashes = len(prefix) - len(prefix.rstrip("\\"))
        if backslashes % 2:
            return None
    return prefix, suffix


def _has_unescaped_closer(text: str, closer: str) -> bool:
    """Return whether ``text`` contains an unescaped ``closer`` (``$$`` or ``\\]``)."""
    idx = 0
    clen = len(closer)
    limit = len(text) - clen
    while idx <= limit:
        found = text.find(closer, idx)
        if found == -1:
            return False
        prefix = text[:found]
        backslashes = len(prefix) - len(prefix.rstrip("\\"))
        if backslashes % 2 == 0:
            return True
        idx = found + 1
    return False


def _compact_display_match(stripped: str) -> tuple[str | None, str, str] | None:
    """Match a single-line ``$$...$$`` or ``\\[...\\]`` display block.

    Returns ``(payload_or_none, opener, suffix)`` if ``stripped`` starts with ``$$`` (not ``$$$``)
    or ``\\[`` and forms a single-line display (closed or partial streaming), or ``None`` otherwise.
    """
    if stripped.startswith(_MATH_FENCE) and not stripped.startswith("$$$"):
        match = _COMPACT_MATH.fullmatch(stripped)
        if match is not None:
            payload = match[1] if match[2] == _MATH_FENCE else None
            return payload, _MATH_FENCE, match[3] if payload is not None else ""
        if _has_unescaped_closer(stripped[2:], _MATH_FENCE):
            return None
        return None, _MATH_FENCE, ""
    if stripped.startswith(r"\["):
        match = _BRACKET_DISPLAY.fullmatch(stripped)
        if match is not None:
            payload = match[1] if match[2] == r"\]" else None
            return payload, r"\[", match[3] if payload is not None else ""
        if _has_unescaped_closer(stripped[2:], r"\]"):
            return None
        return None, r"\[", ""
    return None


def stable_cut(text: str) -> int:
    """Return how much of the tail is closed and safe to cache.

    A blank line ends a block unless it sits inside a code or math fence.
    A fence inside the other kind is literal. Only complete blank lines count,
    so appending the rest of a streamed line cannot invalidate the cut.
    """
    cut = 0
    opened: str | None = None
    pos = 0
    length = len(text)
    while pos < length:
        nl = text.find("\n", pos)
        has_nl = nl != -1
        end = nl + 1 if has_nl else length
        raw_line = text[pos : nl if has_nl else length]
        stripped = raw_line.strip()
        if opened == FENCE:
            if stripped.startswith(FENCE):
                opened = None
        elif opened in ("$$", r"\]"):
            if _strip_closing_math(raw_line, opened) is not None:
                opened = None
        else:
            if stripped.startswith(FENCE):
                opened = FENCE
            elif stripped in _DISPLAY_FENCES:
                opened = _DISPLAY_FENCES[stripped]
            elif has_nl and (compact := _compact_display_match(stripped)) is not None and compact[0] is None:
                # Non-bare opener with a newline after it opens a multi-line math fence.
                opened = _DISPLAY_FENCES[compact[1]]
            elif not stripped and has_nl and pos > 0:
                cut = end
        pos = end
    return cut


@dataclass(frozen=True, slots=True)
class _RuleBlock:
    """Horizontal rule parsed independently of terminal width."""


@dataclass(frozen=True, slots=True)
class _QuoteBlock:
    """Blockquote line whose inline spans are parsed once and rewrapped on width change."""

    spans: tuple[Span, ...]


@dataclass(frozen=True, slots=True)
class _MathBlock:
    """Display formula whose source is kept so narrow/wide widths can re-render its layout."""

    payload: str | None
    fallback: tuple[str, ...]
    suffix: str = ""


@dataclass(frozen=True, slots=True)
class _HeadingBlock:
    """ATX heading whose inline spans are parsed once and rewrapped on width change."""

    spans: tuple[Span, ...]


@dataclass(frozen=True, slots=True)
class _ListBlock:
    """List item whose marker and body spans are parsed once and rewrapped on width change."""

    prefix: str
    prefix_width: int
    spans: tuple[Span, ...]


@dataclass(frozen=True, slots=True)
class _TableBlock:
    """Parsed GFM table whose cells and column metrics are computed once per theme."""

    alignments: tuple[str, ...]
    header_spans: tuple[tuple[Span, ...], ...]
    row_spans: tuple[tuple[tuple[Span, ...], ...], ...]
    natural_widths: tuple[int, ...]
    header_widths: tuple[int, ...]


_ParsedBlock: TypeAlias = TextLine | _RuleBlock | _QuoteBlock | _HeadingBlock | _ListBlock | _MathBlock | _TableBlock


def _parse_table_block(
    header: list[str],
    alignments: list[str],
    rows: list[list[str]],
    theme: Theme,
) -> _TableBlock:
    """Parse every table cell once and measure each column's uncapped natural width."""
    header_spans = tuple(tuple(inline_markdown(cell, theme=theme)) for cell in header)
    row_spans = tuple(tuple(tuple(inline_markdown(cell, theme=theme)) for cell in row) for row in rows)
    header_widths = tuple(display_width("".join(span.text for span in cell)) for cell in header_spans)
    natural_widths: list[int] = []
    for index, header_width in enumerate(header_widths):
        natural = max(
            (
                header_width,
                *(display_width("".join(span.text for span in row[index])) for row in row_spans if index < len(row)),
            ),
        )
        natural_widths.append(natural)
    return _TableBlock(
        alignments=tuple(alignments),
        header_spans=header_spans,
        row_spans=row_spans,
        natural_widths=tuple(natural_widths),
        header_widths=header_widths,
    )


def _layout_table_block(
    block: _TableBlock,
    width: int,
    theme: Theme,
    *,
    fixed: list[int | None] | None = None,
) -> list[TextLine]:
    """Lay out a pre-parsed table block into wrapped rows for ``width``."""
    keep, with_ellipsis, alignments, widths, gap = _table_layout_widths(
        block.natural_widths, block.header_widths, block.alignments, width, fixed
    )
    ellipsis_spans = (Span(ELLIPSIS, Style(foreground=theme.text)),)
    header_cells = [*block.header_spans[:keep], ellipsis_spans] if with_ellipsis else list(block.header_spans[:keep])
    body_rows = (
        [[*row[:keep], ellipsis_spans] for row in block.row_spans]
        if with_ellipsis
        else [list(row[:keep]) for row in block.row_spans]
    )
    columns = len(header_cells)
    lines = table_row(
        [wrap_styled_words(header_cells[index], widths[index]) for index in range(columns)],
        widths,
        alignments,
        theme,
        header=True,
        gap=gap,
    )
    lines.append(table_rule(widths, theme, gap=gap, header=True))
    for row in body_rows:
        cells = [wrap_styled_words(row[index], widths[index]) for index in range(columns)]
        lines.extend(table_row(cells, widths, alignments, theme, gap=gap))
        lines.append(table_rule(widths, theme, gap=gap))
    return lines


def _parse_markdown_blocks_with_state(text: str, theme: Theme) -> tuple[list[_ParsedBlock], str | None]:
    """Parse Markdown into width-independent blocks and report any trailing open code-fence language."""
    if not text:
        return [], None
    source = text.split("\n")
    blocks: list[_ParsedBlock] = []
    index = 0
    in_code = False
    language = ""
    quote_base = Style(foreground=theme.subtle)
    while index < len(source):
        line = source[index]
        stripped = line.strip()
        if stripped.startswith(FENCE):
            if in_code:
                in_code = False
                language = ""
            else:
                in_code = True
                # The fence label picks the scanner; it is not part of the code
                # and is never drawn, so a block starts straight at its text.
                language = stripped[3:].strip()
            index += 1
            continue
        if in_code:
            blocks.append(TextLine(tuple(code_spans(line, language, theme)), metadata=2))
            index += 1
            continue
        display_match = _compact_display_match(stripped)
        if display_match is not None:
            compact_payload, opener, suffix = display_match
            closer = _DISPLAY_FENCES[opener]
            if compact_payload is not None:
                blocks.append(_MathBlock(payload=compact_payload, fallback=(source[index],), suffix=suffix))
                index += 1
                continue
            # Bare opener or multi-line opener (with lines following it) scans to the closing fence.
            # A non-bare unclosed line at the very end stays single-line while streaming (R24).
            if stripped == opener or index + 1 < len(source):
                end = index + 1
                closing: tuple[str, str] | None = None
                while end < len(source):
                    closing = _strip_closing_math(source[end], closer)
                    if closing is not None:
                        break
                    end += 1
                if closing is not None:
                    first_piece = stripped[len(opener) :].strip()
                    last_piece, close_suffix = closing
                    last_piece = last_piece.strip()
                    parts_ml: list[str] = []
                    if first_piece:
                        parts_ml.append(first_piece)
                    parts_ml.extend(source[index + 1 : end])
                    if last_piece:
                        parts_ml.append(last_piece)
                    payload: str | None = "\n".join(parts_ml)
                    stop = end + 1
                    blocks.append(_MathBlock(payload=payload, fallback=tuple(source[index:stop]), suffix=close_suffix))
                else:
                    stop = len(source)
                    blocks.append(_MathBlock(payload=None, fallback=tuple(source[index:stop])))
                index = stop
                continue
            blocks.append(_MathBlock(payload=None, fallback=(source[index],)))
            index += 1
            continue
        if index + 1 < len(source):
            header = split_table_row(line)
            alignments = table_alignments(source[index + 1])
            if header is not None and alignments is not None and len(header) == len(alignments):
                rows: list[list[str]] = []
                cursor = index + 2
                while cursor < len(source):
                    row = split_table_row(source[cursor])
                    if row is None:
                        break
                    rows.append((row + [""] * len(header))[: len(header)])
                    cursor += 1
                blocks.append(_parse_table_block(header, alignments, rows, theme))
                index = cursor
                continue
        if _RULE.match(line):
            blocks.append(_RuleBlock())
            index += 1
            continue
        quote = _QUOTE.match(line)
        if quote:
            qbody = quote.group(1)
            qmath = _compact_display_match(qbody.strip())
            if qmath is not None and qmath[0] is not None and (rendered_q := render_formula(qmath[0])) is not None:
                blocks.append(_QuoteBlock((Span(rendered_q[0] + qmath[2], quote_base),)))
            else:
                blocks.append(_QuoteBlock(tuple(inline_markdown(qbody, base=quote_base, theme=theme))))
            index += 1
            continue
        heading = _HEADING.match(line)
        if heading:
            level = len(heading.group(1))
            fg = theme.text if level == 1 else theme.accent_bright if level == 2 else theme.subtle
            base = Style(foreground=fg, bold=True)
            blocks.append(_HeadingBlock(tuple(inline_markdown(heading.group(2), base=base, theme=theme))))
            index += 1
            continue
        bullet = _BULLET.match(line)
        if bullet:
            prefix = " " * LIST_INDENT + f"{bullet.group(1)}{SEPARATOR} "
            bbody = bullet.group(2)
            bmath = _compact_display_match(bbody.strip())
            if bmath is not None and bmath[0] is not None and (rendered_b := render_formula(bmath[0])) is not None:
                bspans: tuple[Span, ...] = (Span(rendered_b[0] + bmath[2], Style(foreground=theme.text)),)
            else:
                bspans = tuple(inline_markdown(bbody, theme=theme))
            blocks.append(_ListBlock(prefix=prefix, prefix_width=display_width(prefix), spans=bspans))
            index += 1
            continue
        ordered = _ORDERED.match(line)
        if ordered:
            prefix = " " * LIST_INDENT + f"{ordered.group(1)}{ordered.group(2)}. "
            obody = ordered.group(3)
            omath = _compact_display_match(obody.strip())
            if omath is not None and omath[0] is not None and (rendered_o := render_formula(omath[0])) is not None:
                ospans: tuple[Span, ...] = (Span(rendered_o[0] + omath[2], Style(foreground=theme.text)),)
            else:
                ospans = tuple(inline_markdown(obody, theme=theme))
            blocks.append(_ListBlock(prefix=prefix, prefix_width=display_width(prefix), spans=ospans))
            index += 1
            continue
        rendered = markdown_line(line, theme=theme)
        if rendered is not None:
            blocks.append(rendered)
        index += 1
    return blocks, (language if in_code else None)


def _parse_markdown_blocks(text: str, theme: Theme) -> list[_ParsedBlock]:
    """Parse Markdown into width-independent blocks so a resize only rewraps them."""
    return _parse_markdown_blocks_with_state(text, theme)[0]


def _layout_markdown_blocks(blocks: Sequence[_ParsedBlock], width: int, theme: Theme) -> list[TextLine]:
    """Wrap pre-parsed Markdown blocks to ``width`` without re-parsing inline syntax or code."""
    if not blocks:
        return []
    width = max(1, width)
    logical: list[TextLine] = []
    bar = Span("\u2502 ", Style(foreground=theme.accent))
    math_style = Style(foreground=theme.text)
    prefix_style = Style(foreground=theme.text)
    quote_room = max(1, width - 2)
    for block in blocks:
        if isinstance(block, TextLine):
            logical.append(block)
        elif isinstance(block, _RuleBlock):
            logical.append(TextLine(rule_spans(width, theme)))
        elif isinstance(block, _QuoteBlock):
            logical.extend(TextLine((bar, *row)) for row in wrap_styled_words(block.spans, quote_room))
        elif isinstance(block, _HeadingBlock):
            logical.extend(TextLine(row) for row in wrap_styled_words(block.spans, width))
        elif isinstance(block, _ListBlock):
            marker_style = (
                Style(foreground=theme.accent)
                if block.prefix.rstrip().endswith(SEPARATOR)
                else Style(foreground=theme.subtle)
            )
            if width <= block.prefix_width:
                logical.append(TextLine((Span(block.prefix, marker_style), *block.spans), metadata=block.prefix_width))
            else:
                indent = " " * block.prefix_width
                room = max(1, width - block.prefix_width)
                rows = wrap_styled_words(block.spans, room)
                logical.extend(
                    TextLine(
                        (
                            Span(
                                block.prefix if row_index == 0 else indent,
                                marker_style if row_index == 0 else prefix_style,
                            ),
                            *row,
                        )
                    )
                    for row_index, row in enumerate(rows)
                )
        elif isinstance(block, _MathBlock):
            formula = render_formula(block.payload, width) if block.payload is not None else None
            if formula is not None and block.suffix:
                formula = (*formula[:-1], formula[-1] + block.suffix)
            logical.extend(TextLine((Span(row, math_style),)) for row in (formula or block.fallback))
        else:
            logical.extend(_layout_table_block(block, width, theme))
    return list(layout_rich_lines(logical, width))


def render_markdown(text: str, width: int, theme: Theme = DARK) -> list[TextLine]:
    """Render Markdown source into wrapped, styled lines."""
    if not text:
        return []
    return _layout_markdown_blocks(_parse_markdown_blocks(text, theme), max(1, width), theme)


def code_spans(line: str, language: str, theme: Theme) -> list[Span]:
    """Highlight one line of a fenced code block, with no background fill."""
    indent = Span("  ", Style(foreground=theme.code.text))
    return [indent, *highlight(expand_tabs(line, tab_size=4), language, theme.code)]


def rule_spans(width: int, theme: Theme) -> tuple[Span, ...]:
    """Return one horizontal rule across ``width`` cells.

    A rule is decoration, but it has to stay readable: ``muted`` draws it clearly
    while still holding it below the body text, which is what a rule is for.
    """
    return (Span(RULE * max(1, width), Style(foreground=theme.muted)),)


def markdown_line(line: str, *, theme: Theme) -> TextLine | None:
    """Render one non-code logical line.

    The returned line's metadata carries the indent its wrapped rows should
    keep, which is how a list item stays aligned under its own text.
    """
    heading = _HEADING.match(line)
    if heading:
        level = len(heading.group(1))
        fg = theme.text if level == 1 else theme.accent_bright if level == 2 else theme.subtle
        return TextLine(tuple(inline_markdown(heading.group(2), base=Style(foreground=fg, bold=True), theme=theme)))

    bullet = _BULLET.match(line)
    if bullet:
        return list_item(f"{bullet.group(1)}{SEPARATOR} ", bullet.group(2), theme=theme)

    ordered = _ORDERED.match(line)
    if ordered:
        return list_item(f"{ordered.group(1)}{ordered.group(2)}. ", ordered.group(3), theme=theme)

    return TextLine(tuple(inline_markdown(line, theme=theme)))


def quote_lines(body: str, width: int, theme: Theme) -> list[TextLine]:
    """Return one quote line as rows that keep their accent bar, wrapped between words."""
    room = max(1, width - 2)
    bar = Span("\u2502 ", Style(foreground=theme.accent))
    base = Style(foreground=theme.subtle)
    spans = inline_markdown(body, base=base, theme=theme)
    return [TextLine((bar, *row)) for row in wrap_styled_words(spans, room)]


def list_item(marker: str, body: str, *, theme: Theme) -> TextLine:
    """Return one list item, inset under the prose and wrapping under its text.

    Args:
        marker: The item's own marker, already carrying any source indent.
        body: Item text, rendered with the inline rules.
        theme: Palette used for the marker and the body.
    """
    prefix = " " * LIST_INDENT + marker
    marker_style = (
        Style(foreground=theme.accent) if marker.rstrip().endswith(SEPARATOR) else Style(foreground=theme.subtle)
    )
    spans = (Span(prefix, marker_style), *inline_markdown(body, theme=theme))
    return TextLine(spans, metadata=display_width(prefix))


def list_lines(marker: str, body: str, width: int, theme: Theme) -> list[TextLine]:
    """Return one list item wrapped between words while keeping its hanging indent."""
    prefix = " " * LIST_INDENT + marker
    prefix_width = display_width(prefix)
    if width <= prefix_width:
        return [list_item(marker, body, theme=theme)]
    indent = " " * prefix_width
    room = max(1, width - prefix_width)
    rows = wrap_styled_words(inline_markdown(body, theme=theme), room)
    marker_style = (
        Style(foreground=theme.accent) if marker.rstrip().endswith(SEPARATOR) else Style(foreground=theme.subtle)
    )
    indent_style = Style(foreground=theme.text)
    return [
        TextLine((Span(prefix if row_index == 0 else indent, marker_style if row_index == 0 else indent_style), *row))
        for row_index, row in enumerate(rows)
    ]


def _has_unescaped_dollar(value: str, start: int, end: int) -> bool:
    """Return whether ``value[start:end]`` contains an unescaped ``$``."""
    idx = value.find("$", start, end)
    while idx != -1:
        backslashes = 0
        pos = idx - 1
        while pos >= start and value[pos] == "\\":
            backslashes += 1
            pos -= 1
        if backslashes % 2 == 0:
            return True
        idx = value.find("$", idx + 1, end)
    return False


def _is_shell_quoted_bre(value: str, quote_start: int, quote_end: int, body: str) -> bool:
    """Return whether a quoted ``\\(...\\)`` looks like a shell/BRE regex rather than quoted math."""
    quoted_inner = value[quote_start + 1 : quote_end - 1]
    if _BRE_SIGNAL.search(quoted_inner):
        return True
    if _SHELL_CMD_BEFORE_QUOTE.search(value[:quote_start]):
        return True
    return not _MATH_SIGNAL.search(body)


def _mask_math(value: str, atoms: list[tuple[str, Style | None]]) -> str:
    """Hide inline formulas (and link targets outside math) from emphasis rules, even on fallback."""
    # Precompute link targets; a target is only applied when outside an active math span.
    link_targets = list(_LINK_TARGET.finditer(value))
    link_idx = 0
    pieces: list[str] = []
    cursor = 0
    opening: int | None = None
    dollar_closers = iter(_DOLLAR_CLOSE.finditer(value))
    dollar_close = None
    quotes = iter(_INLINE_QUOTES.finditer(value))
    quote = next(quotes, None) if r"\(" in value else None

    def flush_link_targets_before(limit: int) -> None:
        nonlocal cursor, link_idx
        while link_idx < len(link_targets) and link_targets[link_idx].start() <= limit:
            lt = link_targets[link_idx]
            link_idx += 1
            if lt.start() < cursor:
                continue
            pieces.extend((value[cursor : lt.start()], _hold(atoms, decode_entities(lt.group()))))
            cursor = lt.end()

    for match in _INLINE_MATH.finditer(value):
        start, end = match.span()
        if start < cursor:
            continue
        if opening is None:
            flush_link_targets_before(start)
            if start < cursor:
                continue
        token = match.group()
        if match["display"] is not None:
            # Inline $$...$$ stays literal (not converted to inline math), but is masked atomically
            # so emphasis delimiters like * and _ inside it are never eaten.
            if opening is None:
                pieces.extend((value[cursor:start], _hold(atoms, token)))
                cursor = end
            continue
        if match["body"] is not None:
            # A parenthesized pair inside dollar math belongs to the outer formula only when
            # the matching closing $ does not belong to a later $ opener on the same line.
            if opening is not None:
                while dollar_close is None or dollar_close.start() < end:
                    dollar_close = next(dollar_closers, None)
                    if dollar_close is None:
                        break
                if (
                    dollar_close is not None
                    and value.find("\x00", opening, dollar_close.start()) == -1
                    and not _has_unescaped_dollar(value, end, dollar_close.start())
                ):
                    continue
                # Not enclosed by opening (e.g. a prior currency like `$10`); flush link targets before \(.
                opening = None
                flush_link_targets_before(start)
                if start < cursor:
                    continue
            # Quoted shell patterns can contain BRE groups anywhere in the argument.
            while quote is not None and quote.end() <= start:
                quote = next(quotes, None)
            if quote is not None and quote.start() < start and end < quote.end():
                if _is_shell_quoted_bre(value, quote.start(), quote.end(), match["body"]):
                    continue
            body = match["body"]
            prev_ch = value[start - 1 : start]
            next_ch = value[end : end + 1]
            is_sed_prefix = prev_ch == "/" and value[max(0, start - 3) : start - 1] != r"\)"
            is_backref_after = next_ch == "\\" or (
                next_ch == "/" and len(value) > end + 2 and value[end + 1] == "\\" and value[end + 2].isdigit()
            )
            touches_shell = is_sed_prefix or is_backref_after
            if touches_shell and not _MATH_SIGNAL.search(body):
                continue
            formula = render_formula(body)
            pieces.extend((value[cursor:start], _hold(atoms, formula[0] if formula else token)))
            cursor = end
            opening = None
            continue
        escapes = len(token) - len(token.lstrip("\\"))
        if escapes % 2:
            continue
        run_len = end - start - escapes
        if run_len != 1:
            # Handle adjacent `$a$$b$`: if a single-dollar formula is open and `$$` closes it,
            # close the first formula on the first `$` and treat the second `$` as a new opener.
            if run_len == 2 and opening is not None:
                first_pos = start + escapes
                before = value[first_pos - 1 : first_pos]
                if not before.isspace():
                    source = value[opening + 1 : first_pos]
                    if "\x00" not in source:
                        formula = render_formula(source)
                        pieces.extend(
                            (
                                value[cursor:opening],
                                _hold(atoms, formula[0] if formula else value[opening : first_pos + 1]),
                            )
                        )
                        cursor = first_pos + 1
                        after_second = value[end : end + 1]
                        opening = first_pos + 1 if after_second and not after_second.isspace() else None
                        continue
            opening = None
            continue
        start += escapes
        before = value[start - 1 : start]
        after = value[end : end + 1]
        # A closer needs a non-space on the left and cannot precede an ASCII letter/digit
        # (so prices like `$5 ($x^2$)` and shell vars like `$HOME/$USER` never mis-pair).
        if opening is not None and not before.isspace() and not (after.isascii() and after.isalnum()):
            source = value[opening + 1 : start]
            if "\x00" not in source:
                formula = render_formula(source)
                pieces.extend((value[cursor:opening], _hold(atoms, formula[0] if formula else value[opening:end])))
                cursor = end
                opening = None
                continue
        if after and not after.isspace():
            if opening is not None:
                # Abandoning an unclosed `$` (like `$5` before `$x^2$`): flush any link targets up to here.
                flush_link_targets_before(start)
                if start < cursor:
                    opening = None
                    continue
            opening = start
        else:
            opening = None
    flush_link_targets_before(len(value))
    pieces.append(value[cursor:])
    return _ESCAPED_DOLLAR.sub(lambda match: "\\" * (len(match[1]) // 2) + "$", "".join(pieces))


def _hold(atoms: list[tuple[str, Style | None]], text: str, style: Style | None = None) -> str:
    atoms.append((text, style))
    return f"\x00atom{len(atoms) - 1}\x00"


def inline_markdown(value: str, *, base: Style | None = None, theme: Theme = DARK) -> list[Span]:
    """Render inline emphasis, code, links and single-dollar formulas."""
    base_style = base if base is not None else Style(foreground=theme.text)
    atoms: list[tuple[str, Style | None]] = []

    def hide_code(match: re.Match[str]) -> str:
        content = match.group(2)
        # CommonMark strips one space on each side unless the span is all spaces.
        if content.startswith(" ") and content.endswith(" ") and content.strip():
            content = content[1:-1]
        return _hold(atoms, content, Style(foreground=theme.code.inline))

    # Literal NULs are never placeholder syntax, including entity-encoded NULs.
    masked = _CODE.sub(hide_code, value.replace("\x00", _REPLACEMENT))
    if "$" in masked or r"\(" in masked:
        masked = _mask_math(masked, atoms)
    elif "](" in masked:
        masked = _LINK_TARGET.sub(lambda match: _hold(atoms, decode_entities(match.group())), masked)
    fragments = _inline_fragments(masked, base_style, theme, atoms)
    revealed: list[Span] = []
    for fragment in fragments:
        cursor = 0
        for match in _ATOMIC_MARK.finditer(fragment.text):
            if match.start() > cursor:
                revealed.append(Span(_prose(fragment.text[cursor : match.start()]), fragment.style))
            text, style = atoms[int(match.group(1))]
            revealed.append(Span(text, style if style is not None else fragment.style))
            cursor = match.end()
        if cursor < len(fragment.text):
            revealed.append(Span(_prose(fragment.text[cursor:]), fragment.style))
    return revealed


def _inline_fragments(value: str, base: Style, theme: Theme, atoms: list[tuple[str, Style | None]]) -> list[Span]:
    """Apply emphasis and link styles without entering the atomic placeholders."""
    fragments: list[Span] = []
    position = 0
    for match in _INLINE.finditer(value):
        if match.start() > position:
            fragments.append(Span(value[position : match.start()], base))
        token = match.group(0)
        if token.startswith("~~"):
            fragments.extend(_inline_fragments(token[2:-2], replace(base, strike=True), theme, atoms))
        elif token.startswith(("**", "__")):
            fragments.extend(_inline_fragments(token[2:-2], replace(base, bold=True), theme, atoms))
        elif token.startswith("["):
            label, _, target = token[1:-1].partition("](")
            marker = _ATOMIC_MARK.fullmatch(target)
            if marker is None:
                link_url = target.strip()
                link_style = Style(foreground=theme.accent_bright, underline=True, link=link_url or None)
                fragments.extend(_inline_fragments(label, link_style, theme, atoms))
                fragments.append(Span(f" <{target}>", Style(foreground=theme.muted)))
            else:
                address, _ = atoms[int(marker.group(1))]
                link_url = address.strip()
                link_style = Style(foreground=theme.accent_bright, underline=True, link=link_url or None)
                fragments.extend(_inline_fragments(label, link_style, theme, atoms))
                fragments.append(Span(_hold(atoms, f" <{address}>"), Style(foreground=theme.muted)))
        else:
            fragments.extend(_inline_fragments(token[1:-1], replace(base, italic=True), theme, atoms))
        position = match.end()
    if position < len(value):
        fragments.append(Span(value[position:], base))
    return fragments


def _find_inline_math_end(text: str, start: int) -> int | None:
    """Return the exclusive end index of an inline ``$...$`` or ``\\(...\\)`` starting at ``start``."""
    length = len(text)
    if text.startswith(r"\(", start):
        i = start + 2
        while i < length:
            if text[i] == "\\":
                if i + 1 < length and text[i + 1] == ")":
                    return i + 2
                i += 2
                continue
            i += 1
        return None
    if text[start] == "$":
        if start + 1 < length and text[start + 1] == "$":
            if start + 2 < length and text[start + 2] == "$":
                return None
            i = start + 2
            while i < length - 1:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == "$" and text[i + 1] == "$":
                    return i + 2
                i += 1
            return None
        if start + 1 >= length or text[start + 1].isspace():
            return None
        i = start + 1
        while i < length:
            ch = text[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "$":
                before = text[i - 1]
                after = text[i + 1] if i + 1 < length else ""
                if not before.isspace() and not (after.isascii() and after.isalnum()) and after != "$":
                    return i + 1
                # An unescaped `$` followed by ASCII alnum is a new opener (e.g. `$5 | $10`), not our closer.
                return None
            i += 1
    return None


def split_table_row(value: str) -> list[str] | None:
    """Split table cells while preserving escaped, inline-code, and inline-math pipes."""
    stripped = value.strip()
    if "|" not in stripped:
        return None
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]

    cells: list[str] = []
    current: list[str] = []
    in_code = False
    index = 0
    length = len(stripped)
    while index < length:
        character = stripped[index]
        if not in_code and (character == "$" or stripped.startswith(r"\(", index)):
            math_end = _find_inline_math_end(stripped, index)
            if math_end is not None:
                current.append(stripped[index:math_end])
                index = math_end
                continue
        if character == "\\":
            if index + 1 < length:
                nxt = stripped[index + 1]
                current.append(nxt if nxt in ("|", "\\") else f"\\{nxt}")
                index += 2
            else:
                current.append("\\")
                index += 1
            continue
        if character == "`":
            in_code = not in_code
            current.append(character)
        elif character == "|" and not in_code:
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(character)
        index += 1
    cells.append("".join(current).strip())
    return cells if len(cells) >= 2 else None


def table_alignments(value: str) -> list[str] | None:
    """Return the alignment of every column, or None when this is not a rule."""
    cells = split_table_row(value)
    if cells is None:
        return None
    alignments: list[str] = []
    for cell in cells:
        marker = cell.replace(" ", "")
        if re.fullmatch(r":-+:", marker):
            alignments.append("center")
        elif re.fullmatch(r"-+:", marker):
            alignments.append("right")
        elif re.fullmatch(r":?-+", marker):
            alignments.append("left")
        else:
            return None
    return alignments


def _natural_table_widths(header: list[str], rows: list[list[str]]) -> list[int]:
    """Return each column's uncapped visible width across header and body cells."""
    widths: list[int] = []
    for index, cell in enumerate(header):
        values = [cell, *(row[index] for row in rows if index < len(row))]
        widths.append(max(display_width(plain_inline(value)) for value in values))
    return widths


def _column_floors(natural: Sequence[int], fixed: Sequence[int | None], *, base_min: int) -> list[int]:
    """Return the minimum width each column should hold before wrapping becomes unreadable."""
    floors: list[int] = []
    for width, pinned in zip(natural, fixed, strict=True):
        if pinned is not None:
            floors.append(max(1, min(base_min, pinned)))
        elif width <= 0:
            floors.append(1)
        else:
            floors.append(min(base_min, width))
    return floors


def _distribute_column_widths(
    targets: Sequence[int],
    floors: Sequence[int],
    budget: int,
    *,
    locked: Sequence[bool],
) -> list[int]:
    """Allocate ``budget`` cells across columns, protecting short columns and scaling wide ones smoothly."""
    count = len(targets)
    if count == 0:
        return []
    if sum(targets) <= budget:
        return list(targets)

    widths = [0] * count
    is_locked = list(locked)
    remaining = budget
    for index in range(count):
        if is_locked[index]:
            widths[index] = targets[index]
            remaining -= widths[index]

    # If locked columns leave less than the unlocked floors, release fixed locks so everything can shrink fairly.
    unlocked_floor = sum(floors[i] for i in range(count) if not is_locked[i])
    if remaining < unlocked_floor:
        is_locked = [False] * count
        widths = [0] * count
        remaining = budget

    # Water-fill: columns whose full natural width already fits inside the current fair share stay single-line.
    while True:
        unlocked = [i for i in range(count) if not is_locked[i]]
        if not unlocked:
            return widths
        share = remaining / len(unlocked)
        newly_locked = [i for i in unlocked if targets[i] <= share]
        if not newly_locked:
            break
        for i in newly_locked:
            widths[i] = targets[i]
            is_locked[i] = True
            remaining -= targets[i]

    unlocked = [i for i in range(count) if not is_locked[i]]
    if not unlocked:
        return widths

    # Assign floors to the remaining wide columns, or shrink uniformly if even floors exceed remaining budget.
    floor_sum = sum(floors[i] for i in unlocked)
    if remaining <= floor_sum:
        base = max(1, remaining // len(unlocked))
        extra = max(0, remaining - base * len(unlocked))
        for i in unlocked:
            widths[i] = min(remaining, base)
        # Distribute any leftover cells to the columns with the largest demand.
        for i in sorted(unlocked, key=lambda idx: targets[idx], reverse=True):
            if extra <= 0:
                break
            widths[i] += 1
            extra -= 1
        # Clamp total strictly to budget on ultra-narrow viewports (e.g. width < columns).
        while sum(widths) > budget:
            largest = max(range(count), key=widths.__getitem__)
            if widths[largest] <= 1:
                break
            widths[largest] -= 1
        return widths

    for i in unlocked:
        widths[i] = floors[i]
    surplus = remaining - floor_sum

    # Share remaining surplus proportionally to sqrt(excess demand) so wide prose columns get more room
    # without crushing medium columns, minimizing wrapped row height across the table.
    while surplus > 0:
        hungry = [i for i in unlocked if widths[i] < targets[i]]
        if not hungry:
            break
        weights = [math.sqrt(targets[i] - widths[i]) for i in hungry]
        total_weight = sum(weights)
        if total_weight <= 0:
            break
        raw = [surplus * weight / total_weight for weight in weights]
        added = 0
        remainders: list[tuple[float, int]] = []
        for idx, amount in zip(hungry, raw, strict=True):
            whole = min(targets[idx] - widths[idx], int(amount))
            widths[idx] += whole
            added += whole
            if widths[idx] < targets[idx]:
                remainders.append((amount - int(amount), idx))
        surplus -= added
        if surplus <= 0:
            break
        if remainders:
            remainders.sort(key=lambda pair: (pair[0], targets[pair[1]] - widths[pair[1]]), reverse=True)
            progressed = False
            for _, idx in remainders:
                if surplus <= 0:
                    break
                if widths[idx] < targets[idx]:
                    widths[idx] += 1
                    surplus -= 1
                    progressed = True
            if not progressed:
                break
        else:
            break

    return widths


def _table_layout_widths(
    natural: Sequence[int],
    header_widths: Sequence[int],
    alignments: Sequence[str],
    width: int,
    fixed: list[int | None] | None,
) -> tuple[int, bool, list[str], list[int], int]:
    """Compute kept column count, ellipsis flag, alignments, widths, and gap for ``width`` cells."""
    width = max(1, width)
    columns = len(natural)
    pinned = list((fixed or [])[:columns]) + [None] * max(0, columns - len(fixed or []))
    desired = [
        max(TABLE_MIN_COLUMN, pin) if pin is not None else max(TABLE_MIN_COLUMN, nat)
        for nat, pin in zip(natural, pinned, strict=True)
    ]

    # Generous path: every column fits at its full uncapped natural width with standard spacing.
    if columns == 1 or sum(desired) + TABLE_GAP * (columns - 1) <= width:
        gap = TABLE_GAP if columns > 1 else 0
        if columns == 1 and desired[0] > width:
            return columns, False, list(alignments), [width], gap
        return columns, False, list(alignments), desired, gap

    # Tight path: compact gaps and reclaim wasted padding on tiny columns before dropping any column.
    floors_4 = _column_floors(natural, pinned, base_min=TABLE_MIN_COLUMN)
    floors_3 = _column_floors(natural, pinned, base_min=3)
    tight_targets = [
        max(TABLE_MIN_COLUMN, pin) if pin is not None else max(floor, nat)
        for nat, pin, floor in zip(natural, pinned, floors_4, strict=True)
    ]

    if sum(tight_targets) + 2 * (columns - 1) <= width:
        return columns, False, list(alignments), tight_targets, 2

    if sum(floors_4) + 2 * (columns - 1) <= width and (width - 2 * (columns - 1)) >= columns * 8:
        gap = 2
        floors = floors_4
        targets = tight_targets
        locked = [pin is not None for pin in pinned]
        budget = max(1, width - gap * (columns - 1))
        widths = _distribute_column_widths(targets, floors, budget, locked=locked)
        return columns, False, list(alignments), widths, gap

    compact_headers = all(hw <= TABLE_MIN_COLUMN for hw in header_widths)

    if sum(floors_4) + (columns - 1) <= width and (width - (columns - 1) >= columns * 5 or compact_headers):
        gap = 1
        floors = floors_4
        targets = tight_targets
        locked = [pin is not None for pin in pinned]
        budget = max(1, width - gap * (columns - 1))
        widths = _distribute_column_widths(targets, floors, budget, locked=locked)
        return columns, False, list(alignments), widths, gap

    if compact_headers and sum(floors_3) + (columns - 1) <= width:
        gap = 1
        floors = floors_3
        targets = [
            max(TABLE_MIN_COLUMN, pin) if pin is not None else max(floor, nat)
            for nat, pin, floor in zip(natural, pinned, floors_3, strict=True)
        ]
        locked = [pin is not None for pin in pinned]
        budget = max(1, width - gap * (columns - 1))
        widths = _distribute_column_widths(targets, floors, budget, locked=locked)
        return columns, False, list(alignments), widths, gap

    # Even with gap=1 not all columns fit readably: keep as many real columns as fit plus a 1-cell ellipsis column.
    gap = 1
    keep = columns - 1
    while keep > 1 and (sum(floors_4[:keep]) + 1 + keep > width or width - 1 - keep < keep * 6):
        keep -= 1
    if keep == 1 and floors_4[0] + 2 > width:
        keep = 0
    if keep == 0:
        return 1, False, list(alignments[:1]), [width], 0

    kept_alignments = [*alignments[:keep], "left"]
    kept_floors = [*floors_4[:keep], 1]
    kept_targets = [
        *(
            max(TABLE_MIN_COLUMN, pin) if pin is not None else max(floor, nat)
            for nat, pin, floor in zip(natural[:keep], pinned[:keep], floors_4[:keep], strict=True)
        ),
        1,
    ]
    kept_locked = [*(pin is not None for pin in pinned[:keep]), True]
    budget = max(1, width - gap * keep)
    widths = _distribute_column_widths(kept_targets, kept_floors, budget, locked=kept_locked)
    return keep, True, kept_alignments, widths, gap


def render_table(
    header: list[str],
    alignments: list[str],
    rows: list[list[str]],
    width: int,
    theme: Theme,
    *,
    fixed: list[int | None] | None = None,
) -> list[TextLine]:
    """Render a borderless GFM table, wrapping cells rather than cutting them.

    Args:
        header: Header cells, one per column.
        alignments: One ``"left"``, ``"center"``, or ``"right"`` per column.
        rows: Body cells; short rows are padded and long ones truncated.
        width: Total width the table may occupy, in cells.
        theme: Palette used for the cells and the rule.
        fixed: Per-column pinned widths; ``None`` leaves a column at its natural
            width. Columns are compacted and wrapped before any are dropped.
    """
    return _layout_table_block(_parse_table_block(header, alignments, rows, theme), width, theme, fixed=fixed)


def table_rule(widths: Sequence[int], theme: Theme, *, gap: int = TABLE_GAP, header: bool = False) -> TextLine:
    """Return the line under a table's header or one of its rows.

    The header rule uses ``muted`` to anchor column titles, while inter-row body
    dividers step down to ``hairline`` so multi-row tables stay calm and legible.
    """
    segments = (" " * gap).join(RULE * width for width in widths)
    colour = theme.muted if header else theme.hairline
    return TextLine((Span(segments, Style(foreground=colour)),))


def table_widths(header: list[str], rows: list[list[str]]) -> list[int]:
    """Return a natural width per column, floored at ``TABLE_MIN_COLUMN``."""
    return [max(TABLE_MIN_COLUMN, natural) for natural in _natural_table_widths(header, rows)]


def table_row(
    cells: list[list[tuple[Span, ...]]],
    widths: list[int],
    alignments: list[str],
    theme: Theme,
    *,
    header: bool = False,
    gap: int = TABLE_GAP,
) -> list[TextLine]:
    """Lay wrapped cells into one or more lines, padding each column to its width.

    Args:
        cells: Already-wrapped spans per column.
        widths: Target width per column, in cells.
        alignments: One alignment name per column.
        theme: Palette used for the padding spans.
        header: Draw the row bold.
        gap: Columns kept empty between adjacent columns.
    """
    base = Style(foreground=theme.text, bold=header)
    height = max((len(cell) for cell in cells), default=1)
    lines: list[TextLine] = []
    for index in range(height):
        last_nonempty = -1
        for column in range(len(widths) - 1, -1, -1):
            if index < len(cells[column]) and any(span.text for span in cells[column][index]):
                last_nonempty = column
                break
        spans: list[Span] = []
        for column, width in enumerate(widths):
            if last_nonempty >= 0 and column > last_nonempty:
                break
            if column:
                spans.append(Span(" " * gap, base))
            part = cells[column][index] if index < len(cells[column]) else ()
            used = sum(display_width(span.text) for span in part)
            if used > width:
                part = truncate_spans(part, width)
                used = sum(display_width(span.text) for span in part)
            remaining = max(0, width - used)
            alignment = alignments[column]
            left = remaining if alignment == "right" else remaining // 2 if alignment == "center" else 0
            right = remaining - left
            if left:
                spans.append(Span(" " * left, base))
            spans.extend(part)
            if right and column < last_nonempty:
                spans.append(Span(" " * right, base))
        lines.append(TextLine(tuple(spans)))
    return lines


def plain_inline(value: str) -> str:
    """Return the visible text of one inline fragment, with no styling."""
    return "".join(span.text for span in inline_markdown(value))


class Markdown:
    """Incrementally parsed Markdown with separate parse and per-width layout caches."""

    def __init__(self, text: str = "", *, theme: Theme = DARK) -> None:
        """Start from empty caches, optionally parsing ``text`` up front.

        Args:
            text: Initial document; it is appended as if streamed in, so the
                trailing block stays re-parseable.
            theme: Palette used when rendering; the owner refreshes this before
                painting if the theme can change.
        """
        self.theme = theme
        self._text = ""
        self._stable_source = 0
        self._parsed_stable: list[_ParsedBlock] = []
        self._parsed_tail: list[_ParsedBlock] = []
        self._parse_key: tuple[int, int, Theme] | None = None
        # Incremental cache for an unclosed fenced code block inside the trailing tail:
        # (stable_source, language, consumed_chars_in_tail, parsed_prefix_blocks)
        self._open_fence: tuple[int, str, int, list[_ParsedBlock]] | None = None
        # Cached wrapped lines for the prefix of ``_open_fence`` at ``(width, theme)``:
        # (wrapped_block_count, wrapped_lines)
        self._wrapped_fence: tuple[int, list[TextLine]] | None = None
        self._fence_suffix_block: _ParsedBlock | None = None
        self._wrapped_stable = 0
        self._stable_has_boundary = False
        self._stable: list[TextLine] = []
        self._tail: list[TextLine] = []
        self._tail_prefix: list[TextLine] = []
        self._width = 0
        self._theme = theme
        self._tail_key: tuple[int, int, int, Theme] | None = None
        if text:
            self.append(text)

    @property
    def text(self) -> str:
        """Return the full source appended so far."""
        return self._text

    def set_text(self, text: str) -> None:
        """Replace the document and drop every cached block."""
        self._text = ""
        self._stable_source = 0
        self._parsed_stable = []
        self._parsed_tail = []
        self._parse_key = None
        self._open_fence = None
        self._wrapped_fence = None
        self._fence_suffix_block = None
        self._wrapped_stable = 0
        self._stable_has_boundary = False
        self._stable = []
        self._tail = []
        self._tail_prefix = []
        self._tail_key = None
        self.append(text)

    def append(self, delta: str) -> None:
        """Append streamed text, invalidating only the still-open tail."""
        if not delta:
            return
        self._text += delta
        self._parse_key = None
        self._tail_key = None

    def lines(self, width: int) -> list[TextLine]:
        """Return every rendered line for ``width``."""
        self._sync(max(1, width))
        if self._tail_prefix:
            return [*self._stable, *self._tail_prefix, *self._tail]
        return [*self._stable, *self._tail]

    def line_count(self, width: int) -> int:
        """Return how many lines the document occupies at ``width``."""
        self._sync(max(1, width))
        return len(self._stable) + len(self._tail_prefix) + len(self._tail)

    def line_at(self, index: int, width: int) -> TextLine:
        """Return one line, reading from the stable blocks or from the open tail."""
        self._sync(max(1, width))
        stable_len = len(self._stable)
        if 0 <= index < stable_len:
            return self._stable[index]
        tail_idx = index - stable_len
        prefix_len = len(self._tail_prefix)
        if 0 <= tail_idx < prefix_len:
            return self._tail_prefix[tail_idx]
        return self._tail[tail_idx - prefix_len]

    @property
    def stable_line_count(self) -> int:
        """Return how many lines are already closed and safely cached."""
        return len(self._stable)

    def _sync(self, width: int) -> None:
        """Re-render only what changed since the last call at this width and theme.

        Parsing (inline emphasis, code highlighting, table cell parsing) depends on the
        source text and theme, never on width, so a width change only rewraps the cached
        parsed blocks instead of re-parsing the entire document.
        """
        tail_key = self._tail_key
        if (
            tail_key is not None
            and width == self._width
            and self.theme is self._theme
            and len(self._text) == tail_key[0]
            and self._stable_source == tail_key[1]
        ):
            return
        if self.theme != self._theme:
            self._theme = self.theme
            self._stable_source = 0
            self._parsed_stable = []
            self._parsed_tail = []
            self._parse_key = None
            self._open_fence = None
            self._wrapped_fence = None
            self._fence_suffix_block = None
            self._wrapped_stable = 0
            self._stable_has_boundary = False
            self._stable = []
            self._tail = []
            self._tail_prefix = []
            self._tail_key = None
        if width != self._width:
            self._width = width
            self._wrapped_fence = None
            self._wrapped_stable = 0
            self._stable_has_boundary = False
            self._stable = []
            self._tail = []
            self._tail_prefix = []
            self._tail_key = None
        key = (len(self._text), self._stable_source, self._width, self.theme)
        if key == self._tail_key:
            return
        parse_key = (len(self._text), self._stable_source, self.theme)
        if parse_key != self._parse_key:
            tail = self._text[self._stable_source :]
            fence = self._open_fence
            # When streaming inside an already-open code fence and the newly appended slice
            # contains no closing fence delimiter, ``stable_cut`` is guaranteed to be 0:
            # skip rescanning the entire accumulated code block from ``_stable_source``.
            if (
                fence is not None
                and fence[0] == self._stable_source
                and len(tail) >= fence[2]
                and FENCE not in tail[fence[2] :]
            ):
                cut = 0
            elif self._stable_source > 0 and tail:
                # A previous cut always ends on a newline outside any fence, so leading
                # blank or whitespace-only lines in ``tail`` still close a block.
                cut = max(0, stable_cut("\n" + tail) - 1)
            else:
                cut = stable_cut(tail)
            if cut > 0:
                # ``stable_cut`` ends immediately after the closing blank line's ``\n``.
                # Strip that single trailing delimiter before parsing so successive cuts
                # never accumulate extra phantom blank lines; a single boundary line is
                # kept at the end of ``_stable`` to match a fresh parse of ``text[:cut]``.
                closed = tail[:cut]
                closed_body = closed[:-1] if closed.endswith("\n") else closed
                if closed_body:
                    self._parsed_stable.extend(_parse_markdown_blocks(closed_body, self.theme))
                elif closed:
                    self._parsed_stable.append(TextLine())
                self._stable_source += cut
                self._open_fence = None
                self._wrapped_fence = None
                self._fence_suffix_block = None
            tail_rem = tail[cut:]
            self._sync_tail_blocks(tail_rem)
            self._parse_key = (len(self._text), self._stable_source, self.theme)
        if self._wrapped_stable < len(self._parsed_stable):
            if self._stable_has_boundary:
                self._stable.pop()
                self._stable_has_boundary = False
            self._stable.extend(
                _layout_markdown_blocks(self._parsed_stable[self._wrapped_stable :], self._width, self.theme)
            )
            self._wrapped_stable = len(self._parsed_stable)
        if self._stable_source > 0 and not self._stable_has_boundary:
            self._stable.append(TextLine())
            self._stable_has_boundary = True
        if self._open_fence is not None:
            prefix_blocks = self._open_fence[3]
            prefix_len = len(prefix_blocks)
            if self._wrapped_fence is None:
                wrapped_prefix = _layout_markdown_blocks(prefix_blocks, self._width, self.theme)
                self._wrapped_fence = (prefix_len, wrapped_prefix)
            else:
                wrapped_count, wrapped_prefix = self._wrapped_fence
                if wrapped_count < prefix_len:
                    wrapped_prefix.extend(
                        _layout_markdown_blocks(prefix_blocks[wrapped_count:prefix_len], self._width, self.theme)
                    )
                    self._wrapped_fence = (prefix_len, wrapped_prefix)
            self._tail_prefix = wrapped_prefix
            suffix_block = self._fence_suffix_block
            self._tail = (
                _layout_markdown_blocks([suffix_block], self._width, self.theme) if suffix_block is not None else []
            )
        else:
            self._tail_prefix = []
            self._tail = _layout_markdown_blocks(self._parsed_tail, self._width, self.theme)
        self._tail_key = (len(self._text), self._stable_source, self._width, self.theme)

    def _sync_tail_blocks(self, tail_rem: str) -> None:
        """Parse ``tail_rem``, incrementally extending an open fenced code block in O(1) per line."""
        fence = self._open_fence
        if fence is not None and fence[0] == self._stable_source and len(tail_rem) >= fence[2]:
            _, language, consumed, prefix_blocks = fence
            added = tail_rem[consumed:]
            last_nl = added.rfind("\n")
            if last_nl >= 0:
                completed = added[:last_nl].split("\n")
                if any(line.strip().startswith(FENCE) for line in completed):
                    self._open_fence = None
                    self._wrapped_fence = None
                    self._fence_suffix_block = None
                else:
                    for code_line in completed:
                        prefix_blocks.append(TextLine(tuple(code_spans(code_line, language, self.theme)), metadata=2))
                    consumed += last_nl + 1
                    self._open_fence = (self._stable_source, language, consumed, prefix_blocks)
                    last_line = added[last_nl + 1 :]
                    self._fence_suffix_block = (
                        None
                        if last_line.strip().startswith(FENCE)
                        else TextLine(tuple(code_spans(last_line, language, self.theme)), metadata=2)
                    )
                    return
            else:
                self._fence_suffix_block = (
                    None
                    if added.strip().startswith(FENCE)
                    else TextLine(tuple(code_spans(added, language, self.theme)), metadata=2)
                )
                return

        self._open_fence = None
        self._wrapped_fence = None
        self._fence_suffix_block = None
        blocks, open_lang = _parse_markdown_blocks_with_state(tail_rem, self.theme)
        self._parsed_tail = blocks
        last_nl = tail_rem.rfind("\n")
        if open_lang is not None and last_nl >= 0:
            last_line = tail_rem[last_nl + 1 :]
            # Only cache when the opening fence line itself is already terminated by '\n';
            # otherwise subsequent characters could still extend the language tag.
            if not last_line.strip().startswith(FENCE) and blocks:
                self._open_fence = (self._stable_source, open_lang, last_nl + 1, blocks[:-1])
                self._fence_suffix_block = blocks[-1]


class MarkdownSource(LineSource):
    """LineSource adapter so Markdown composes with ScrollView."""

    def __init__(self, markdown: Markdown) -> None:
        """Wrap one Markdown document."""
        self.markdown = markdown

    def count(self, width: int) -> int:
        """Return the document's line count at this width."""
        return self.markdown.line_count(width)

    def line(self, index: int, width: int) -> TextLine:
        """Return one rendered line of the document."""
        return self.markdown.line_at(index, width)


class MarkdownView(ScrollView):
    """A scrollable Markdown document that follows the tail while streaming.

    Shape::

        Heading                            <- bold, dimmed by level
        prose with bold, code, and links   <- inline styles
        . bullet                           <- bullet prefix
        | quote                            <- accent bar
          python                           <- fence label, muted
          def add(a, b):                   <- highlighted code

    Parsing is incremental: closed blocks are parsed once and cached, and only
    the still-open tail is re-parsed as text streams in, so a long answer stays
    linear in the number of blocks rather than the number of frames.
    """

    def __init__(self, text: str = "", *, follow_tail: bool = True, focusable: bool = False) -> None:
        """Scroll a document that follows the tail while text streams in.

        Args:
            text: Initial document.
            follow_tail: Keep the newest line visible until the reader scrolls up.
            focusable: Allow Tab traversal to land on the view so its keys work.
        """
        self.markdown = Markdown(text)
        self.markdown_source = MarkdownSource(self.markdown)
        super().__init__(
            self.markdown_source,
            follow_tail=follow_tail,
            focusable=focusable,
            selectable=True,
            cache_rows=True,
        )

    def set_text(self, text: str) -> None:
        """Replace the document and repaint."""
        self.markdown.set_text(text)
        self.invalidate()

    def append(self, delta: str) -> None:
        """Append streamed text and repaint."""
        self.markdown.append(delta)
        self.invalidate()

    def render(self, canvas: Canvas) -> None:
        """Adopt the active theme before painting the document."""
        self.markdown.theme = self.theme
        super().render(canvas)
