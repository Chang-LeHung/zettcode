"""Terminal math in inline text, display blocks, and streamed Markdown."""

import pytest

from zettcode.tui import Markdown, MarkdownView
from zettcode.tui.testing import Harness
from zettcode.tui.widgets.markdown import inline_markdown, render_markdown, stable_cut


def _lines(source: str, width: int = 80) -> list[str]:
    return [line.text for line in render_markdown(source, width)]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (r"Pythagoras: $\alpha^2 + \beta^2 = \gamma^2$.", "Pythagoras: α² + β² = γ²."),
        (r"$x_i + x_{ij+1} + x_{k+q} + \sqrt{x+1}$", "xᵢ + xᵢⱼ₊₁ + x_{k+q} + √(x+1)"),
        (r"$\frac{a+b}{c+d}$ and $\frac{a}{b+c}$", "(a+b) / (c+d) and a / (b+c)"),
        (r"$x\frac{a}{b}$ and $\frac{\frac{a}{b}}{c}$", "x(a / b) and (a / b) / c"),
        (r"$\sum _{i=1} ^n x_i \leq \infty$", "∑ᵢ₌₁ⁿ xᵢ ≤ ∞"),
        (r"Costs $5 and $10; compare $5–$10 and $2.50.", "Costs $5 and $10; compare $5–$10 and $2.50."),
        (r"Costs \$5 or \$10; math: $2^2$.", "Costs $5 or $10; math: 2²."),
        (r"Costs $5 or \$10; math: $2^2$.", "Costs $5 or $10; math: 2²."),
        (r"`$x^2$` and $x^2$", "$x^2$ and x²"),
        (r"$x \neq \$5$", "x ≠ $5"),
        (r"$\unknown{_x_}$, $\frac{a}$, and $x^2", r"$\unknown{_x_}$, $\frac{a}$, and $x^2"),
        (r"$\sqrt[3]{x}$ and $$x^2$$", r"$\sqrt[3]{x}$ and $$x^2$$"),
        (r"[$x^2$](https://x.dev/$a$?x=1&amp;y=2)", "x² <https://x.dev/$a$?x=1&y=2>"),
        (r"$" + "{" * 100 + "x" + "}" * 100 + "$", "$" + "{" * 100 + "x" + "}" * 100 + "$"),
    ],
)
def test_inline_formulas(source, expected):
    assert "".join(span.text for span in inline_markdown(source)) == expected


def test_math_is_atomic_but_inherits_enclosing_emphasis():
    spans = inline_markdown(r"**$x_i * y$** and `x_i * y`")

    assert spans[0].text == "xᵢ * y"
    assert spans[0].style.bold
    assert spans[-1].text == "x_i * y"
    assert not spans[-1].style.bold


def test_inline_math_in_a_quote_is_parsed_before_wrapping():
    lines = _lines(r"> Start $\frac{a + b}{c + d}$ end", 12)

    assert all(line.startswith("│ ") for line in lines)
    assert " ".join(line[2:] for line in lines) == "Start (a + b) / (c + d) end"


def test_quotes_with_prices_still_wrap_between_words():
    assert _lines("> the subscription costs $12 per month and every extra seat is another $4", 24) == [
        "│ the subscription costs",
        "│ $12 per month and",
        "│ every extra seat is",
        "│ another $4",
    ]


def test_wrapping_a_quote_keeps_its_first_row_indent():
    lines = _lines(">   an indented paragraph inside a quotation that must wrap", 20)

    assert lines[:2] == ["│   an indented", "│ paragraph inside a"]


def test_empty_link_destinations_are_literal():
    assert _lines("para [link]() and ![shot]()") == ["para [link]() and ![shot]()"]


def test_a_script_or_root_around_a_fraction_keeps_its_operand_grouped():
    assert _lines("$$\n" + r"\frac{x}{y}^2 + \sqrt{\frac{a}{b}}" + "\n$$") == ["(x / y)² + √(a / b)"]


def test_block_fractions_place_operators_at_the_fraction_bar():
    source = "$$\n" + r"f(x) = \frac{a + b}{c} + \frac{\alpha}{d}" + "\n$$"

    assert _lines(source) == ["       a + b   α", "f(x) = ───── + ─", "         c     d"]
    assert "f(x) = ───── + ─" in Harness(MarkdownView(source), width=24, height=4).render().text


def test_nested_fractions_align_by_terminal_column_and_fall_back_on_resize():
    document = Markdown("$$\n" + r"\frac{\frac{宽}{b}}{c + d}" + "\n$$")

    assert [line.text for line in document.lines(20)] == [" 宽", " ──", " b", "─────", "c + d"]
    narrow = document.lines(4)
    assert all(line.width <= 4 for line in narrow)
    assert "".join(line.text for line in narrow) == "(宽 / b) / (c + d)"
    assert document.lines(20)[3].text == "─────"


def test_fences_inside_each_other_are_literal():
    code = "```\n$$\n$x^2$\n$$\n```"
    math = "$$\n```\n_x_\n```\n$$"

    assert _lines(code) == ["  $$", "  $x^2$", "  $$"]
    assert _lines(math) == math.split("\n")
    assert stable_cut(code + "\n\ntail") == len(code) + 2
    assert stable_cut(math + "\n\ntail") == len(math) + 2


def test_math_source_stays_literal_until_closed_and_only_then_can_be_cached():
    prefix = "Before\n\n"
    document = Markdown(prefix)
    document.lines(80)
    stable = document.stable_line_count
    source = "$$\n" + r"\frac{a" + "\n\n" + r"+ b}{c}"
    document.append(source)
    assert [line.text for line in document.lines(80) if line.text] == ["Before", "$$", r"\frac{a", "+ b}{c}"]
    assert document.stable_line_count == stable
    assert stable_cut(prefix + source) == len(prefix)

    document.append("\n$")
    assert document.lines(80)[-1].text == "$"
    document.append("$\n\n")
    assert [line.text for line in document.lines(80) if line.text] == ["Before", "a + b", "─────", "  c"]
    assert document.stable_line_count > stable
    assert document.text == prefix + source + "\n$$\n\n"


def test_streaming_inline_math_renders_only_after_its_delimiter_arrives():
    document = Markdown(r"A $\alpha^2")
    assert document.lines(80)[0].text == r"A $\alpha^2"
    document.append("$.")
    assert document.lines(80)[0].text == "A α²."
