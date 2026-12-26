"""Streaming-safe Markdown rendering.

Completed blocks are parsed once and cached; only the still-open trailing block
is re-parsed as text streams in. That keeps a long streamed answer linear in
the number of blocks instead of re-parsing the whole document every frame.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import replace
from functools import lru_cache

from zettcode.tui import ELLIPSIS, RULE, SEPARATOR

from ..core.theme import DARK, Theme
from ..layout.scroll import LineSource, ScrollView
from ..render import Canvas, Span, Style, TextLine, highlight, layout_rich_lines, truncate_spans
from ..render.text import display_width, expand_tabs, wrap_styled_words
from ._math import render_formula

FENCE = "```"
_MATH_FENCE = "$$"
# A compact display occupies a whole line. A partial closing delimiter (or
# escape) is kept literal while streaming; only a bare $$ opens a fence.
_COMPACT_MATH = re.compile(r"\$\$(?!\$)((?:[^$\\]|\\.)*)(\$\$?|\\)?")
TABLE_GAP = 3
TABLE_MIN_COLUMN = 4
TABLE_MAX_COLUMN = 60
#: Columns a list item is inset by, relative to the prose above it, so a list
#: reads as content under its heading instead of another paragraph.
LIST_INDENT = 2
_DISPLAY_FENCES = {"$$": "$$", r"\[": r"\]"}
_BRACKET_DISPLAY = re.compile(r"\\\[((?:[^\\]|\\[^\]])*)(\\\]|\\)?")
_BLOCK_BOUNDARY = re.compile(r"^[^\S\n]*(?P<fence>```|(?:\$\$|\\[\[\]])[^\S\n]*(?=\n|$))|(?<=\n)[ \t]*\n", re.MULTILINE)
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
_CODE_OR_TARGET = re.compile(rf"{_CODE.pattern}|(?<=\]\()[^)]+(?=\))")
_ATOMIC_MARK = re.compile(r"\x00atom([0-9]+)\x00")
# Stop at another opener instead of rescanning the whole tail for every unmatched pair.
_INLINE_MATH = re.compile(r"(?<!\\)\\\((?P<body>(?:[^\\\x00\n]|\\[^()\x00\n])*)\\\)|(?<!\\)\\+\$+|\$+")
_MATH_SIGNAL = re.compile(r"\\[A-Za-z]|(?<!\\)[^\\\w\s.*?()\[\]|]|[^\x00-\x7f]")
_INLINE_QUOTES = re.compile(r"(?<![\w\\])'(?:[^'\n])*'|(?<!\\)\"(?:[^\"\\\n]|\\.)*\"")
_DOLLAR_CLOSE = re.compile(r"(?<![\s$\\])\$(?![\d$])")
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


def stable_cut(text: str) -> int:
    """Return how much of the tail is closed and safe to cache.

    A blank line ends a block unless it sits inside a code or math fence.
    A fence inside the other kind is literal. Only complete blank lines count,
    so appending the rest of a streamed line cannot invalidate the cut.
    """
    cut = 0
    opened = None
    for match in _BLOCK_BOUNDARY.finditer(text):
        fence = match.group("fence")
        if fence is not None:
            kind = fence.strip()
            if opened is None:
                opened = FENCE if kind == FENCE else _DISPLAY_FENCES.get(kind)
            elif opened == kind:
                opened = None
        elif opened is None:
            cut = match.end()
    return cut


def render_markdown(text: str, width: int, theme: Theme = DARK) -> list[TextLine]:
    """Render Markdown source into wrapped, styled lines."""
    if not text:
        return []
    width = max(1, width)
    source = text.split("\n")
    logical: list[TextLine] = []
    index = 0
    in_code = False
    language = ""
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
            logical.append(TextLine(tuple(code_spans(line, language, theme)), metadata=2))
            index += 1
            continue
        compact = _COMPACT_MATH.fullmatch(stripped) if stripped.startswith(_MATH_FENCE) else None
        bracket = _BRACKET_DISPLAY.fullmatch(stripped) if stripped.startswith(r"\[") else None
        closer = _DISPLAY_FENCES.get(stripped)
        if closer is not None or compact is not None or bracket is not None:
            if closer is not None:
                end = index + 1
                while end < len(source) and source[end].strip() != closer:
                    end += 1
                formula = render_formula("\n".join(source[index + 1 : end]), width) if end < len(source) else None
                stop = min(end + 1, len(source))
            else:
                payload = None
                if bracket and bracket[2] == r"\]":
                    payload = bracket[1]
                elif compact and compact[2] == _MATH_FENCE:
                    payload = compact[1]
                formula = render_formula(payload, width) if payload is not None else None
                stop = index + 1
            style = Style(foreground=theme.text)
            logical.extend(TextLine((Span(row, style),)) for row in (formula or source[index:stop]))
            index = stop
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
                logical.extend(render_table(header, alignments, rows, width, theme))
                index = cursor
                continue
        if _RULE.match(line):
            logical.append(TextLine(rule_spans(width, theme)))
            index += 1
            continue
        quote = _QUOTE.match(line)
        if quote:
            # A quote wraps by word and keeps its bar on every row: the bar is part of the margin, not of the prose,
            # so a wrapped answer stays inside the quotation instead of losing it after the first line.
            logical.extend(quote_lines(quote.group(1), width, theme))
            index += 1
            continue
        heading = _HEADING.match(line)
        if heading:
            base = Style(foreground=theme.text, bold=True)
            spans = inline_markdown(heading.group(2), base=base, theme=theme)
            logical.extend(TextLine(row) for row in wrap_styled_words(spans, width))
            index += 1
            continue
        bullet = _BULLET.match(line)
        if bullet:
            logical.extend(list_lines(f"{bullet.group(1)}{SEPARATOR} ", bullet.group(2), width, theme))
            index += 1
            continue
        ordered = _ORDERED.match(line)
        if ordered:
            logical.extend(list_lines(f"{ordered.group(1)}{ordered.group(2)}. ", ordered.group(3), width, theme))
            index += 1
            continue
        rendered = markdown_line(line, theme=theme)
        if rendered is not None:
            logical.append(rendered)
        index += 1
    return list(layout_rich_lines(logical, width))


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
        # Every level keeps the body colour: a dimmed heading read as washed-out
        # text in the answer, and the blank line around it already separates it.
        return TextLine(
            tuple(inline_markdown(heading.group(2), base=Style(foreground=theme.text, bold=True), theme=theme))
        )

    bullet = _BULLET.match(line)
    if bullet:
        return list_item(f"{bullet.group(1)}{SEPARATOR} ", bullet.group(2), theme=theme)

    ordered = _ORDERED.match(line)
    if ordered:
        return list_item(f"{ordered.group(1)}{ordered.group(2)}. ", ordered.group(3), theme=theme)

    return TextLine(tuple(inline_markdown(line, theme=theme)))


def quote_lines(body: str, width: int, theme: Theme) -> list[TextLine]:
    """Return one quote line as rows that keep their bar, wrapped between words."""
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
    spans = (Span(prefix, Style(foreground=theme.text)), *inline_markdown(body, theme=theme))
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
    prefix_style = Style(foreground=theme.text)
    return [
        TextLine((Span(prefix if row_index == 0 else indent, prefix_style), *row)) for row_index, row in enumerate(rows)
    ]


def _mask_math(value: str, atoms: list[tuple[str, Style | None]]) -> str:
    """Hide inline formulas from the emphasis rules, even on fallback."""
    pieces: list[str] = []
    cursor = 0
    opening = None
    dollar_closers = iter(_DOLLAR_CLOSE.finditer(value))
    dollar_close = None
    quotes = iter(_INLINE_QUOTES.finditer(value))
    quote = next(quotes, None) if r"\(" in value else None
    for match in _INLINE_MATH.finditer(value):
        start, end = match.span()
        token = match.group()
        if match["body"] is not None:
            # A parenthesized pair inside dollar math belongs to the outer
            # formula. Do not rewrite it if that formula falls back to source.
            if opening is not None:
                while dollar_close is None or dollar_close.start() < end:
                    dollar_close = next(dollar_closers, None)
                    if dollar_close is None:
                        break
                if dollar_close is not None and value.find("\x00", opening, dollar_close.start()) == -1:
                    continue
            # Quoted shell patterns can contain BRE groups anywhere in the argument.
            while quote is not None and quote.end() <= start:
                quote = next(quotes, None)
            if quote is not None and quote.start() < start and end < quote.end():
                continue
            body = match["body"]
            touches_shell = value[start - 1 : start] == "/" or value[end : end + 1] in ("/", "\\")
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
        if end - start - escapes != 1:
            opening = None
            continue
        start += escapes
        before = value[start - 1 : start]
        after = value[end : end + 1]
        # A closer needs a non-space on the left and cannot prefix another price.
        if opening is not None and not before.isspace() and not after.isdecimal():
            source = value[opening + 1 : start]
            if "\x00" not in source:
                formula = render_formula(source)
                pieces.extend((value[cursor:opening], _hold(atoms, formula[0] if formula else value[opening:end])))
                cursor = end
                opening = None
                continue
        opening = start if after and not after.isspace() else None
    pieces.append(value[cursor:])
    return _ESCAPED_DOLLAR.sub(lambda match: "\\" * (len(match[1]) // 2) + "$", "".join(pieces))


def _hold(atoms: list[tuple[str, Style | None]], text: str, style: Style | None = None) -> str:
    atoms.append((text, style))
    return f"\x00atom{len(atoms) - 1}\x00"


def inline_markdown(value: str, *, base: Style | None = None, theme: Theme = DARK) -> list[Span]:
    """Render inline emphasis, code, links and single-dollar formulas."""
    base_style = base if base is not None else Style(foreground=theme.text)
    atoms: list[tuple[str, Style | None]] = []

    def hide(match: re.Match[str]) -> str:
        content = match.group(2)
        if content is None:
            return _hold(atoms, decode_entities(match.group()))
        # CommonMark strips one space on each side unless the span is all spaces.
        if content.startswith(" ") and content.endswith(" ") and content.strip():
            content = content[1:-1]
        return _hold(atoms, content, Style(foreground=theme.code.inline))

    # Literal NULs are never placeholder syntax, including entity-encoded NULs.
    masked = _CODE_OR_TARGET.sub(hide, value.replace("\x00", _REPLACEMENT))
    if "$" in masked or r"\(" in masked:
        masked = _mask_math(masked, atoms)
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
            fragments.extend(_inline_fragments(label, Style(foreground=theme.accent_bright), theme, atoms))
            style = Style(foreground=theme.muted)
            marker = _ATOMIC_MARK.fullmatch(target)
            if marker is None:
                fragments.append(Span(f" <{target}>", style))
            else:
                address, _ = atoms[int(marker.group(1))]
                fragments.append(Span(_hold(atoms, f" <{address}>"), style))
        else:
            fragments.extend(_inline_fragments(token[1:-1], replace(base, italic=True), theme, atoms))
        position = match.end()
    if position < len(value):
        fragments.append(Span(value[position:], base))
    return fragments


def split_table_row(value: str) -> list[str] | None:
    """Split table cells while preserving escaped and inline-code pipes."""
    stripped = value.strip()
    if "|" not in stripped:
        return None
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]

    cells: list[str] = []
    current: list[str] = []
    escaped = False
    in_code = False
    for character in stripped:
        if escaped:
            current.append(character if character in ("|", "\\") else f"\\{character}")
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == "`":
            in_code = not in_code
            current.append(character)
        elif character == "|" and not in_code:
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(character)
    if escaped:
        current.append("\\")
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


def _table_layout(
    header: list[str],
    alignments: list[str],
    rows: list[list[str]],
    width: int,
    fixed: list[int | None] | None,
) -> tuple[list[str], list[str], list[list[str]], list[int], int]:
    """Compute column slice, widths, and inter-column gap for ``width`` cells."""
    width = max(1, width)
    columns = len(header)
    pinned = list((fixed or [])[:columns]) + [None] * max(0, columns - len(fixed or []))
    natural = _natural_table_widths(header, rows)
    desired = [
        max(TABLE_MIN_COLUMN, pin) if pin is not None else max(TABLE_MIN_COLUMN, nat)
        for nat, pin in zip(natural, pinned, strict=True)
    ]

    # Generous path: every column fits at its full uncapped natural width with standard spacing.
    if columns == 1 or sum(desired) + TABLE_GAP * (columns - 1) <= width:
        gap = TABLE_GAP if columns > 1 else 0
        if columns == 1 and desired[0] > width:
            return header, alignments, rows, [width], gap
        return header, alignments, rows, desired, gap

    # Tight path: compact gaps and reclaim wasted padding on tiny columns before dropping any column.
    floors_4 = _column_floors(natural, pinned, base_min=TABLE_MIN_COLUMN)
    floors_3 = _column_floors(natural, pinned, base_min=3)
    tight_targets = [
        max(TABLE_MIN_COLUMN, pin) if pin is not None else max(floor, nat)
        for nat, pin, floor in zip(natural, pinned, floors_4, strict=True)
    ]

    if sum(tight_targets) + 2 * (columns - 1) <= width:
        return header, alignments, rows, tight_targets, 2

    if sum(floors_4) + 2 * (columns - 1) <= width and (width - 2 * (columns - 1)) >= columns * 8:
        gap = 2
        floors = floors_4
        targets = tight_targets
        locked = [pin is not None for pin in pinned]
        budget = max(1, width - gap * (columns - 1))
        widths = _distribute_column_widths(targets, floors, budget, locked=locked)
        return header, alignments, rows, widths, gap

    header_widths = [display_width(plain_inline(cell)) for cell in header]
    compact_headers = all(hw <= TABLE_MIN_COLUMN for hw in header_widths)

    if sum(floors_4) + (columns - 1) <= width and (width - (columns - 1) >= columns * 5 or compact_headers):
        gap = 1
        floors = floors_4
        targets = tight_targets
        locked = [pin is not None for pin in pinned]
        budget = max(1, width - gap * (columns - 1))
        widths = _distribute_column_widths(targets, floors, budget, locked=locked)
        return header, alignments, rows, widths, gap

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
        return header, alignments, rows, widths, gap

    # Even with gap=1 not all columns fit readably: keep as many real columns as fit plus a 1-cell ellipsis column.
    gap = 1
    keep = columns - 1
    while keep > 1 and (sum(floors_4[:keep]) + 1 + keep > width or width - 1 - keep < keep * 6):
        keep -= 1
    if keep == 1 and floors_4[0] + 2 > width:
        keep = 0
    if keep == 0:
        return header[:1], alignments[:1], [row[:1] for row in rows], [width], 0

    kept_header = [*header[:keep], ELLIPSIS]
    kept_alignments = [*alignments[:keep], "left"]
    kept_rows = [[*row[:keep], ELLIPSIS] for row in rows]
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
    return kept_header, kept_alignments, kept_rows, widths, gap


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
    header, alignments, rows, widths, gap = _table_layout(header, alignments, rows, width, fixed)
    columns = len(header)

    lines = table_row(
        [wrap_styled_words(inline_markdown(cell, theme=theme), widths[index]) for index, cell in enumerate(header)],
        widths,
        alignments,
        theme,
        header=True,
        gap=gap,
    )
    lines.append(table_rule(widths, theme, gap=gap))
    for row in rows:
        cells = [wrap_styled_words(inline_markdown(row[index], theme=theme), widths[index]) for index in range(columns)]
        lines.extend(table_row(cells, widths, alignments, theme, gap=gap))
        lines.append(table_rule(widths, theme, gap=gap))
    return lines


def table_rule(widths: Sequence[int], theme: Theme, *, gap: int = TABLE_GAP) -> TextLine:
    """Return the line under a table's header or one of its rows.

    A table rule is structure, not a page divider: it is drawn per column, one
    segment per column width, and one step brighter than the thematic break that
    only separates sections. Every row is closed by one, so wrapped cells never
    look like they belong to the row above.
    """
    segments = (" " * gap).join(RULE * width for width in widths)
    return TextLine((Span(segments, Style(foreground=theme.subtle)),))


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
    """Incrementally parsed Markdown with per-width line caching."""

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
        self._stable: list[TextLine] = []
        self._tail: list[TextLine] = []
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
        self._stable = []
        self._tail = []
        self._tail_key = None
        self.append(text)

    def append(self, delta: str) -> None:
        """Append streamed text, invalidating only the still-open tail."""
        if not delta:
            return
        self._text += delta
        self._tail_key = None

    def lines(self, width: int) -> list[TextLine]:
        """Return every rendered line for ``width``."""
        self._sync(max(1, width))
        return [*self._stable, *self._tail]

    def line_count(self, width: int) -> int:
        """Return how many lines the document occupies at ``width``."""
        self._sync(max(1, width))
        return len(self._stable) + len(self._tail)

    def line_at(self, index: int, width: int) -> TextLine:
        """Return one line, reading from the stable blocks or from the open tail."""
        self._sync(max(1, width))
        if 0 <= index < len(self._stable):
            return self._stable[index]
        return self._tail[index - len(self._stable)]

    @property
    def stable_line_count(self) -> int:
        """Return how many lines are already closed and safely cached."""
        return len(self._stable)

    def _sync(self, width: int) -> None:
        """Re-render only what changed since the last call at this width and theme.

        The palette is part of the cache key: switching themes keeps the same
        text and width, so a cache that ignored it would keep painting the old
        colours until the document changed.
        """
        if width != self._width or self.theme != self._theme:
            self._width = width
            self._theme = self.theme
            self._stable = []
            self._stable_source = 0
            self._tail_key = None
        key = (len(self._text), self._stable_source, self._width, self.theme)
        if key == self._tail_key:
            return
        tail = self._text[self._stable_source :]
        cut = stable_cut(tail)
        if cut > 0:
            self._stable.extend(render_markdown(tail[:cut], self._width, self.theme))
            self._stable_source += cut
        self._tail = render_markdown(tail[cut:], self._width, self.theme)
        self._tail_key = (len(self._text), self._stable_source, self._width, self.theme)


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
        super().__init__(self.markdown_source, follow_tail=follow_tail, focusable=focusable, selectable=True)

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
