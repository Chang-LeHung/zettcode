"""A bounded LaTeX subset for terminal Markdown, not a TeX interpreter."""

from __future__ import annotations

import re
from dataclasses import dataclass

from zettcode.tui import RULE

from ..render.text import display_width

_GREEK_NAMES = (
    "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon "
    "phi chi psi omega varepsilon vartheta varphi varrho varsigma Gamma Delta Theta Lambda Xi Pi Sigma Phi Psi Omega"
)
_FUNCTIONS = frozenset(
    "sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh log ln exp gcd "
    "min max det lim sup inf dim ker hom arg deg".split()
)
_SYMBOLS = {
    **dict(zip(_GREEK_NAMES.split(), "αβγδεζηθικλμνξοπρστυφχψωϵϑϕϱςΓΔΘΛΞΠΣΦΨΩ", strict=True)),
    "times": "×",
    "cdot": "·",
    "div": "÷",
    "pm": "±",
    "mp": "∓",
    "le": "≤",
    "leq": "≤",
    "ge": "≥",
    "geq": "≥",
    "ne": "≠",
    "neq": "≠",
    "approx": "≈",
    "equiv": "≡",
    "propto": "∝",
    "infty": "∞",
    "sum": "∑",
    "prod": "∏",
    "int": "∫",
    "iint": "∬",
    "iiint": "∭",
    "oint": "∮",
    "oiint": "∯",
    "oiiint": "∰",
    "partial": "∂",
    "nabla": "∇",
    "hbar": "ℏ",
    "odot": "⊙",
    "sim": "∼",
    "cong": "≅",
    **{name: name for name in _FUNCTIONS},
    "mapsto": "↦",
    "implies": "⟹",
    "iff": "⟺",
    "parallel": "∥",
    "perp": "⊥",
    "bot": "⊥",
    "top": "⊤",
    "circ": "∘",
    "star": "⋆",
    "ast": "∗",
    "dagger": "†",
    "ddagger": "‡",
    "wedge": "∧",
    "vee": "∨",
    "land": "∧",
    "lor": "∨",
    "neg": "¬",
    "lnot": "¬",
    "setminus": "∖",
    "triangle": "△",
    "therefore": "∴",
    "because": "∵",
    "gg": "≫",
    "ll": "≪",
    "subset": "⊂",
    "supset": "⊃",
    "supseteq": "⊇",
    "angle": "∠",
    "emptyset": "∅",
    "varnothing": "∅",
    "ell": "ℓ",
    "Re": "ℜ",
    "Im": "ℑ",
    "otimes": "⊗",
    "oplus": "⊕",
    "bullet": "•",
    "vdots": "⋮",
    "ddots": "⋱",
    "dots": "…",
    "dotsb": "⋯",
    "dotsc": "…",
    "dotsm": "⋯",
    "dotso": "…",
    "vert": "|",
    "Vert": "‖",
    "langle": "⟨",
    "rangle": "⟩",
    "lfloor": "⌊",
    "rfloor": "⌋",
    "lceil": "⌈",
    "rceil": "⌉",
    "lvert": "|",
    "rvert": "|",
    "lVert": "‖",
    "rVert": "‖",
    "|": "‖",
    ":": " ",
    "bigcup": "⋃",
    "bigcap": "⋂",
    "nmid": "∤",
    " ": " ",
    "in": "∈",
    "notin": "∉",
    "subseteq": "⊆",
    "cup": "∪",
    "cap": "∩",
    "to": "→",
    "gets": "←",
    "rightarrow": "→",
    "leftarrow": "←",
    "leftrightarrow": "↔",
    "Rightarrow": "⇒",
    "Leftarrow": "⇐",
    "Leftrightarrow": "⇔",
    "longrightarrow": "⟶",
    "longleftarrow": "⟵",
    "longleftrightarrow": "⟷",
    "Longrightarrow": "⟹",
    "Longleftarrow": "⟸",
    "Longleftrightarrow": "⟺",
    "forall": "∀",
    "exists": "∃",
    "mid": "∣",
    "ldots": "…",
    "cdots": "⋯",
    ",": " ",
    ";": " ",
    "quad": "  ",
    "qquad": "    ",
    "!": "",
    "%": "%",
    "{": "{",
    "}": "}",
    "_": "_",
    "$": "$",
    "&": "&",
}
_FONT_COMMANDS = {r"\mathcal", r"\mathrm", r"\mathsf", r"\mathbf", r"\mathit", r"\mathfrak", r"\boldsymbol"}
_BLACKBOARD = str.maketrans("CNHPQRZ", "ℂℕℍℙℚℝℤ")
_ENVIRONMENTS = {
    "matrix": ("", ""),
    "pmatrix": ("(", ")"),
    "bmatrix": ("[", "]"),
    "Bmatrix": ("{", "}"),
    "vmatrix": ("|", "|"),
    "Vmatrix": ("‖", "‖"),
    "cases": ("{", ""),
    "aligned": ("", ""),
}
_TALL_DELIMITERS = {
    "(": "⎛⎜⎝",
    ")": "⎞⎟⎠",
    "[": "⎡⎢⎣",
    "]": "⎤⎥⎦",
    "{": "⎧⎪⎩",
    "}": "⎫⎪⎭",
}
_SIZED_DELIMITERS = {r"\big", r"\bigl", r"\bigr", r"\Big", r"\Bigl", r"\Bigr"}
_DELIMITERS = {
    **{char: char for char in "()[]|/"},
    r"\{": "{",
    r"\}": "}",
    r"\langle": "⟨",
    r"\rangle": "⟩",
    r"\lfloor": "⌊",
    r"\rfloor": "⌋",
    r"\lceil": "⌈",
    r"\rceil": "⌉",
    r"\vert": "|",
    r"\Vert": "‖",
    r"\lvert": "|",
    r"\rvert": "|",
    r"\lVert": "‖",
    r"\rVert": "‖",
    r"\|": "‖",
}
_ACCENTS = {
    r"\hat": "\u0302",
    r"\bar": "\u0304",
    r"\tilde": "\u0303",
    r"\dot": "\u0307",
    r"\ddot": "\u0308",
    r"\vec": "\u20d7",
}
_WIDE_ACCENTS = {r"\widehat": "^", r"\widetilde": "~", r"\overline": RULE}
_ACCENT_MARKS = dict(zip(_ACCENTS, ("^", RULE, "~", "·", "¨", "→"), strict=True))
_LABELED_ARROWS = {r"\xrightarrow": "⟶", r"\xleftarrow": "⟵"}
_SCRIPTS = {
    "^": str.maketrans("0123456789+-=()in", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁱⁿ"),
    "_": str.maketrans("0123456789+-=()aehijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ"),
}
_TOKEN = re.compile(r"\\(?:[a-zA-Z]+|[ ]|[^\s])|\s+|.")
_LIMIT_OPERATORS = {r"\sum", r"\prod", r"\bigcup", r"\bigcap", r"\lim", r"\min", r"\max", r"\sup", r"\inf"}
_SIMPLE = re.compile(r"[^\W\d_]|[0-9]+(?:\.[0-9]+)?")
_MAX_SOURCE = 2048
_MAX_DEPTH = 24


@dataclass(frozen=True)
class _Box:
    """Rows relative to a baseline, measured in terminal cells."""

    rows: tuple[str, ...]
    baseline: int = 0

    @property
    def width(self) -> int:
        return max(map(display_width, self.rows))


def _join(boxes: list[_Box]) -> _Box:
    above = max(box.baseline for box in boxes)
    below = max(len(box.rows) - box.baseline - 1 for box in boxes)
    widths = [box.width for box in boxes]
    rows: list[str] = []
    for offset in range(-above, below + 1):
        parts: list[str] = []
        for box, width in zip(boxes, widths, strict=True):
            index = offset + box.baseline
            row = box.rows[index] if 0 <= index < len(box.rows) else ""
            parts.append(row + " " * (width - display_width(row)))
        rows.append("".join(parts))
    return _Box(tuple(rows), above)


def _delimiter_box(glyph: str, height: int, baseline: int) -> _Box:
    tall = _TALL_DELIMITERS.get(glyph)
    if height > 1 and tall:
        return _Box((tall[0], *(tall[1],) * (height - 2), tall[2]), baseline)
    if glyph in ("|", "‖"):
        return _Box((glyph,) * height, baseline)
    return _Box((glyph,))


def _fraction(top: _Box, bottom: _Box) -> _Box:
    width = max(top.width, bottom.width)

    def centered(box: _Box) -> tuple[str, ...]:
        margin = (width - box.width) // 2
        return tuple(" " * margin + row for row in box.rows)

    return _Box((*centered(top), RULE * width, *centered(bottom)), len(top.rows))


@dataclass(frozen=True)
class _Part:
    inline: str
    box: _Box
    fraction: bool = False


def _literal(text: str) -> _Part:
    return _Part(text, _Box((text,)))


def _parenthesize(part: _Part, prefix: str = "") -> _Part:
    # A single row of delimiters cannot enclose a stack on neighboring rows.
    return _literal(f"{prefix}({part.inline})")


def _operand(part: _Part) -> str:
    return part.inline if _SIMPLE.fullmatch(part.inline) else f"({part.inline})"


def _center(row: str, width: int) -> str:
    return " " * ((width - display_width(row)) // 2) + row


def _brace(part: _Part, label: str | None, *, above: bool) -> _Part:
    # The brace spans the expression, not its label. A wide label reserves
    # columns in the enclosing box so it cannot collide with the next term.
    span = max(3, part.box.width)
    left, point, right = "╭┴╮" if above else "╰┬╯"
    tip = (span - 1) // 2
    mark = left + RULE * (tip - 1) + point + RULE * (span - tip - 2) + right
    width = max(span, display_width(label or ""))
    body = tuple(" " * ((width - part.box.width) // 2) + row for row in part.box.rows)
    annotation = (_center(label, width),) if label is not None else ()
    brace = _center(mark, width)
    if above:
        box = _Box((*annotation, brace, *body), part.box.baseline + 1 + len(annotation))
    else:
        box = _Box((*body, brace, *annotation), part.box.baseline)
    inline = f"({part.inline})" + (f" [{label}]" if label is not None else "")
    return _Part(inline, box)


def _attach_scripts(part: _Part, scripts: dict[str, str], *, limits: bool = False) -> _Part:
    if not scripts:
        return part
    base = f"({part.inline})" if part.fraction else part.inline
    inline = base
    needs_rows = False
    for marker, text in scripts.items():
        table = _SCRIPTS[marker]
        if all(ord(char) in table for char in text):
            inline += text.translate(table)
        else:
            inline += f"{marker}{{{text}}}"
            needs_rows = True
    above, below = scripts.get("^"), scripts.get("_")
    top = (above,) if above is not None else ()
    bottom = (below,) if below is not None else ()
    if limits:
        rows = (*top, base, *bottom)
        width = max(map(display_width, rows))
        centered = [_center(row, width) for row in rows]
        row = centered[len(top)]
        spacer = " " if display_width(row) == width else ""
        centered[len(top)] += spacer
        return _Part(inline, _Box(tuple(centered), len(top)))
    if not needs_rows and (part.fraction or len(part.box.rows) == 1):
        return _literal(inline)

    # Keep a scripted fraction linear so the script belongs to the entire
    # quotient. Script arguments themselves are also linear, even in a display.
    base_box = _Box((base,)) if part.fraction else part.box
    # Put an outer script beyond the rows of its base so nested exponents
    # don't appear at the same height as their enclosing exponent.
    padding = ("",) * len(base_box.rows)
    script_box = _Box((*top, *padding, *bottom), len(top) + base_box.baseline)
    return _Part(inline, _join([base_box, script_box]))


class _Parser:
    def __init__(self, source: str) -> None:
        self.tokens = _TOKEN.findall(source.strip())
        self.index = 0

    def peek(self) -> str:
        return self.tokens[self.index] if self.index < len(self.tokens) else ""

    def take(self) -> str:
        token = self.peek()
        if not token:
            raise ValueError("expected a math token")
        self.index += 1
        return token

    def skip_space(self) -> None:
        if self.peek().isspace():
            self.take()

    def expression(self, depth: int, *, stops: tuple[str, ...] = ("}",)) -> _Part:
        parts: list[_Part] = []
        while (token := self.peek()) and token not in stops:
            if token.isspace():
                self.take()
                parts.append(_literal(" "))
                continue
            if token in (r"\pmod", r"\bmod") and parts and parts[-1].inline == " ":
                parts.pop()
            if token.startswith("\\") and token[1:] in _FUNCTIONS and parts and parts[-1].inline in _FUNCTIONS:
                parts.append(_literal(" "))
            limits = token in _LIMIT_OPERATORS or (
                token == r"\operatorname" and self.tokens[self.index + 1 : self.index + 2] == ["*"]
            )
            part = self.atom(depth)
            scripts: dict[str, str] = {}
            while True:
                end = self.index
                self.skip_space()
                if self.peek() not in ("^", "_"):
                    self.index = end
                    break
                marker = self.take()
                if marker in scripts:
                    raise ValueError("duplicate math script")
                scripts[marker] = self.argument(depth).inline
            parts.append(_attach_scripts(part, scripts, limits=limits))
        while parts and parts[-1].inline == " ":
            parts.pop()
        if not any(part.inline.strip() for part in parts):
            raise ValueError("empty math expression")
        if len(parts) == 1:
            return parts[0]
        inline = "".join(f"({part.inline})" if part.fraction else part.inline for part in parts)
        return _Part(inline, _join([part.box for part in parts]))

    def argument(self, depth: int) -> _Part:
        self.skip_space()
        if self.peek() != "{":
            return self.atom(depth + 1)
        self.take()
        self.skip_space()
        part = self.expression(depth + 1)
        if self.take() != "}":
            raise ValueError("unclosed math group")
        return part

    def text(self) -> str:
        self.skip_space()
        if self.take() != "{":
            raise ValueError("expected a text group")
        words: list[str] = []
        while (token := self.take()) != "}":
            if token in (r"\,", r"\;", r"\:", r"\!"):
                words.append(_SYMBOLS[token[1:]])
            elif token in (r"\{", r"\}", r"\%", r"\$", r"\_", r"\&", "\\ "):
                words.append(token[1:])
            elif token.isspace():
                words.append(" ")
            elif token in "{$%&#" or token.startswith("\\") or not token.isprintable():
                raise ValueError("unsupported math text")
            else:
                words.append(token)
        return "".join(words)

    def delimiter(self, *, invisible: bool = False) -> str:
        self.skip_space()
        token = self.take()
        if invisible and token == ".":
            return ""
        if token not in _DELIMITERS:
            raise ValueError("unsupported math delimiter")
        return _DELIMITERS[token]

    def environment(self, depth: int) -> _Part:
        name = self.text()
        if name not in _ENVIRONMENTS:
            raise ValueError("unsupported math environment")
        rows: list[list[_Part]] = [[]]
        while True:
            self.skip_space()
            next_token = self.peek()
            if next_token in ("&", r"\\", r"\end"):
                if next_token == r"\end" and not rows[-1] and len(rows) > 1:
                    rows.pop()
                else:
                    rows[-1].append(_literal(""))
            else:
                rows[-1].append(self.expression(depth + 1, stops=("&", r"\\", r"\end")))
            separator = self.take()
            if separator == r"\end":
                if self.text() != name:
                    raise ValueError("mismatched math environment")
                break
            if separator == r"\\":
                rows.append([])
        columns = max(map(len, rows))
        if name != "aligned" and any(len(row) != columns for row in rows):
            raise ValueError("ragged math environment")
        widths = [max(row[i].box.width for row in rows if i < len(row)) for i in range(columns)]
        rendered: list[str] = []
        for row in rows:
            boxes: list[_Box] = []
            for i, cell in enumerate(row):
                align_right = name == "aligned" and i % 2 == 0
                padded = tuple(
                    " " * (widths[i] - display_width(line)) + line
                    if align_right
                    else line + " " * (widths[i] - display_width(line))
                    for line in cell.box.rows
                )
                if i and not (name == "aligned" and i % 2 == 1):
                    boxes.append(_Box(("  ",)))
                boxes.append(_Box(padded, cell.box.baseline))
            rendered.extend(_join(boxes).rows)
        left, right = _ENVIRONMENTS[name]
        if name == "aligned":
            inline = "; ".join(" ".join(cell.inline for cell in row) for row in rows)
        else:
            inline = (left or "[") + "; ".join(", ".join(cell.inline for cell in row) for row in rows) + (right or "]")
            if name == "cases":
                inline = inline[:-1] + "}"
        height = len(rendered)
        baseline = height // 2
        box = _Box(tuple(rendered), baseline)
        return _Part(
            inline, _join([_delimiter_box(left, height, baseline), box, _delimiter_box(right, height, baseline)])
        )

    def atom(self, depth: int) -> _Part:
        if depth > _MAX_DEPTH:
            raise ValueError("math nested too deeply")
        token = self.peek()
        if token == "{":
            return _parenthesize(self.argument(depth))
        self.take()
        if token in (r"\frac", r"\dfrac", r"\tfrac"):
            top, bottom = self.argument(depth), self.argument(depth)
            inline = f"{_operand(top)} / {_operand(bottom)}"
            if token == r"\tfrac":
                return _Part(inline, _Box((f"({inline})",)), fraction=True)
            return _Part(inline, _fraction(top.box, bottom.box), fraction=True)
        if token == r"\binom":
            top, bottom = self.argument(depth), self.argument(depth)
            width = max(top.box.width, bottom.box.width)
            baseline = len(top.box.rows)
            rows = tuple(_center(row, width) for row in (*top.box.rows, "", *bottom.box.rows))
            left_box = _Box(("⎛", *("⎜",) * (len(rows) - 2), "⎝"), baseline)
            right_box = _Box(("⎞", *("⎟",) * (len(rows) - 2), "⎠"), baseline)
            return _Part(f"({top.inline} choose {bottom.inline})", _join([left_box, _Box(rows, baseline), right_box]))
        if token == r"\pmod":
            return _literal(f" (mod {self.argument(depth).inline})")
        if token == r"\bmod":
            self.skip_space()
            return _literal(" mod ")
        if token == r"\text":
            return _literal(self.text())
        if token == r"\begin":
            return self.environment(depth)
        if token == r"\mathbb":
            return _literal(self.argument(depth).inline.translate(_BLACKBOARD))
        if token == r"\operatorname":
            if self.peek() == "*":
                self.take()
            return _literal(self.text())
        if token == r"\sqrt":
            self.skip_space()
            prefix = "√"
            if self.peek() == "[":
                self.take()
                index = self.expression(depth + 1, stops=("]",)).inline
                if self.take() != "]":
                    raise ValueError("unclosed root index")
                prefix = {"2": "√", "3": "∛", "4": "∜"}.get(index, f"√[{index}]")
            return _parenthesize(self.argument(depth), prefix)
        if token in _FONT_COMMANDS:
            return self.argument(depth)
        if token in (r"\underbrace", r"\overbrace"):
            part = self.argument(depth)
            over = token == r"\overbrace"
            after_body = self.index
            self.skip_space()
            if self.peek() not in ("^", "_"):
                self.index = after_body
                return _brace(part, None, above=over)
            self.take()
            label = self.argument(depth).inline
            after_label = self.index
            self.skip_space()
            if self.peek() in ("^", "_"):
                raise ValueError("multiple math brace labels")
            self.index = after_label
            return _brace(part, label, above=over)
        if token in _LABELED_ARROWS:
            self.skip_space()
            below = None
            if self.peek() == "[":
                self.take()
                below = self.expression(depth + 1, stops=("]",)).inline
                if self.take() != "]":
                    raise ValueError("unclosed arrow label")
            above = self.argument(depth).inline
            arrow = _LABELED_ARROWS[token]
            rows = (above, arrow, below) if below is not None else (above, arrow)
            width = max(map(display_width, rows))
            inline = f"{arrow}_{{{below}}}^{{{above}}}" if below is not None else f"{arrow}^{{{above}}}"
            return _Part(inline, _Box(tuple(_center(row, width) for row in rows), 1))
        if token in _WIDE_ACCENTS or token in _ACCENTS:
            argument = self.argument(depth)
            body = argument.inline
            if token in _ACCENTS and len(body) == 1 and body.isalnum() and display_width(body) == 1:
                return _literal(body + _ACCENTS[token])
            accent = _WIDE_ACCENTS.get(token) or _ACCENT_MARKS[token]
            width = argument.box.width
            mark = RULE * width if accent == RULE else " " * (width // 2) + accent
            return _Part(f"{token[1:]}({body})", _Box((mark, *argument.box.rows), argument.box.baseline + 1))
        if token in _SIZED_DELIMITERS:
            return _literal(self.delimiter())
        if token == r"\left":
            left = self.delimiter(invisible=True)
            self.skip_space()
            body_part = self.expression(depth + 1, stops=(r"\right",))
            if self.take() != r"\right":
                raise ValueError("unclosed math delimiter")
            right = self.delimiter(invisible=True)
            box = body_part.box
            return _Part(
                left + body_part.inline + right,
                _join(
                    [
                        _delimiter_box(left, len(box.rows), box.baseline),
                        box,
                        _delimiter_box(right, len(box.rows), box.baseline),
                    ]
                ),
            )
        if token.startswith("\\"):
            if token[1:] not in _SYMBOLS:
                raise ValueError("unsupported math command")
            return _literal(_SYMBOLS[token[1:]])
        if token in "}^_$%&#~`" or token.isspace() or not token.isprintable():
            raise ValueError("unsupported math token")
        return _literal(token)


def render_formula(source: str, width: int = 0) -> tuple[str, ...] | None:
    """Return one inline row or a block that fits, or None for unsupported input."""
    if len(source) > _MAX_SOURCE:
        return None
    parser = _Parser(source)
    try:
        part = parser.expression(0)
    except ValueError:
        return None
    if parser.peek():
        return None
    if width and part.box.width <= width:
        return tuple(row.rstrip() for row in part.box.rows)
    return (part.inline,)
