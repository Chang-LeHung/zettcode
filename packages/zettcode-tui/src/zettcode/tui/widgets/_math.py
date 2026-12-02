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
    "partial": "∂",
    "nabla": "∇",
    "in": "∈",
    "notin": "∉",
    "subseteq": "⊆",
    "cup": "∪",
    "cap": "∩",
    "to": "→",
    "rightarrow": "→",
    "leftarrow": "←",
    "Rightarrow": "⇒",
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
_SCRIPTS = {
    "^": str.maketrans("0123456789+-=()in", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁱⁿ"),
    "_": str.maketrans("0123456789+-=()aehijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ"),
}
_TOKEN = re.compile(r"\\(?:[a-zA-Z]+|[^\s])|\s+|.")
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

    def expression(self, depth: int) -> _Part:
        parts: list[_Part] = []
        while (token := self.peek()) and token != "}":
            if token.isspace():
                self.take()
                parts.append(_literal(" "))
                continue
            part = self.atom(depth)
            scripts: set[str] = set()
            while True:
                end = self.index
                self.skip_space()
                if self.peek() not in ("^", "_"):
                    self.index = end
                    break
                marker = self.take()
                if marker in scripts:
                    raise ValueError("duplicate math script")
                scripts.add(marker)
                argument = self.argument(depth)
                table = _SCRIPTS[marker]
                suffix = (
                    argument.inline.translate(table)
                    if all(ord(char) in table for char in argument.inline)
                    else f"{marker}{{{argument.inline}}}"
                )
                inline = f"({part.inline})" if part.fraction else part.inline
                # A script on a fraction belongs to the whole quotient, not its bar.
                part = _literal(inline + suffix)
            parts.append(part)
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

    def atom(self, depth: int) -> _Part:
        if depth > _MAX_DEPTH:
            raise ValueError("math nested too deeply")
        token = self.peek()
        if token == "{":
            return _parenthesize(self.argument(depth))
        self.take()
        if token == r"\frac":
            top, bottom = self.argument(depth), self.argument(depth)
            return _Part(f"{_operand(top)} / {_operand(bottom)}", _fraction(top.box, bottom.box), fraction=True)
        if token == r"\sqrt":
            self.skip_space()
            if self.peek() == "[":
                raise ValueError("indexed roots are not supported")
            return _parenthesize(self.argument(depth), "√")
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
