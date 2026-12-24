"""Terminal math in inline text, display blocks, and streamed Markdown."""

import pytest

from zettcode.tui import Markdown, MarkdownView
from zettcode.tui.testing import Harness
from zettcode.tui.widgets._math import render_formula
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
        (r"$\sqrt[3]{x}$ and $$x^2$$", "∛(x) and $$x^2$$"),
        (r"**\(\mathbb{R}\)**, $\sqrt[n]{x}$ and `\(x\)`", r"ℝ, √[n](x) and \(x\)"),
        (r"\(\unknown{_x_}\) and \(x_i^2", r"\(\unknown{_x_}\) and \(x_i^2"),
        (r"$x+\text{\(y\)}$ and \(z^2\)", r"$x+\text{\(y\)}$ and z²"),
        (r"$\lim_{x\to0}\frac{\sin x}{x}=1$", "lim_{x→0}((sin x) / x)=1"),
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


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (r"$$E=mc^2,\qquad E^2=p^2c^2+m^2c^4$$", ["E=mc²,     E²=p²c²+m²c⁴"]),
        (r"$$\nabla_x\mathcal L=0,\quad \lambda_i\ge0$$", ["∇ₓL=0,   λᵢ≥0"]),
        (
            r"$$\nabla\cdot E=\frac{\rho}{\varepsilon_0},\qquad \nabla\cdot B=0$$",
            [
                "     ρ",
                "∇· E=──,     ∇· B=0",
                "     ϵ₀",
            ],
        ),
        (
            r"$$\mathrm{Attn}(Q,K,V)=\mathrm{softmax}\!\left(\frac{QK^{\mathsf T}}{\sqrt{d_k}}\right)V$$",
            [
                "                   ⎛   T ⎞",
                "                   ⎜ QK  ⎟",
                "Attn(Q,K,V)=softmax⎜─────⎟V",
                "                   ⎝√(dₖ)⎠",
            ],
        ),
        (r"$$E\bigl[(y-\hat y)^2\bigr]+\hbar+\odot$$", ["E[(y-y\u0302)²]+ℏ+⊙"]),
        (r"$$x=\$5$$", ["x=$5"]),
    ],
)
def test_compact_display_formulas(source, expected):
    assert _lines(source) == expected


def test_complex_display_scripts_align_above_and_below_the_same_column():
    assert _lines(r"$$\delta^{l+1}_q=W^{L}+e^{z_i}$$") == [" l+1  L  zᵢ", "δ   =W +e", " q"]
    assert _lines(r"$$E_{\epsilon\sim N(0,1)}[f(x)]$$") == ["E         [f(x)]", " ε∼ N(0,1)"]


def test_complex_scripts_stay_linear_inline_and_when_display_is_too_narrow():
    body = r"\delta^{l+1}_q+e^{z_i}"
    inline = "δ^{l+1}_{q}+e^{zᵢ}"
    assert _lines(f"${body}$") == [inline]
    assert "".join(_lines(f"$${body}$$", width=4)) == inline
    assert _lines(r"$$\frac{a}{b}^{T}$$") == ["       T", "(a / b)"]


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (r"\frac{a_1+\cdots+a_n}{n}\ \ge\ (a_1\cdots a_n)^{1/n}\quad\text{(AM–GM)}", "(AM–GM)"),
        (
            r"\left(\sum a_ib_i\right)^2\le\left(\sum a_i^2\right)\left(\sum b_i^2\right)"
            r"\quad\text{(Cauchy–Schwarz)}",
            "(Cauchy–Schwarz)",
        ),
        (r"\tfrac1p+\tfrac1q=1", "(1 / p)+(1 / q)=1"),
        (r"ab\le\frac{a^p}p+\frac{b^q}q\quad\text{(Young)}", "(Young)"),
        (r"f(E X)\le E[f(X)]\ \ (f\ \text{凸})\quad\text{(Jensen)}", "(f 凸)"),
        (
            r"\binom nk=\binom n{n-k},\qquad \sum_k\binom mk\binom n{r-k}=\binom{m+n}r"
            r"\quad\text{(Vandermonde)}",
            "(Vandermonde)",
        ),
        (r"C_n=\frac1{n+1}\binom{2n}n\quad\text{(Catalan)}", "(Catalan)"),
        (r"\left|\bigcup_i A_i\right|=\sum_i|A_i|-\sum_{i<j}|A_i\cap A_j|+\cdots\quad\text{(容斥)}", "(容斥)"),
        (r"a^{p-1}\equiv1\pmod p\ (p\nmid a),\qquad a^{\varphi(n)}\equiv1\pmod n\ (\gcd(a,n)=1)", "(mod n)"),
    ],
)
def test_display_renders_labeled_inequalities_and_combinatorics(body, fragment):
    rows = _lines(f"$${body}$$", width=120)
    assert any(fragment in row for row in rows)
    assert all("$$" not in row and "\\" not in row for row in rows)


@pytest.mark.parametrize(
    ("body", "symbol"),
    [
        (r"f(a)=\frac1{2\pi i}\oint_\gamma\frac{f(z)}{z-a}\,dz", "∮"),
        (r"\oint_\gamma f(z)\,dz=2\pi i\sum_k\mathrm{Res}_{z=z_k}f(z)", "∮"),
        (
            r"f(z)=\sum_{n=-\infty}^{\infty}c_n(z-z_0)^n,\qquad"
            r" c_n=\frac1{2\pi i}\oint\frac{f(z)}{(z-z_0)^{n+1}}dz",
            "∮",
        ),
        (r"y'+P(x)y=Q(x)\ \Longrightarrow\ y=e^{-\int P}\left(\int Qe^{\int P}dx+C\right)", "⟹"),
        (r"\frac{dy}{dx}=f(x)g(y)\ \Longrightarrow\ \int\frac{dy}{g(y)}=\int f(x)\,dx", "⟹"),
    ],
)
@pytest.mark.parametrize("width", [40, 120])
def test_complex_analysis_and_differential_equations_render(body, symbol, width):
    rows = _lines(f"$${body}$$", width=width)
    assert any(symbol in row for row in rows)
    assert all("$$" not in row and "\\" not in row for row in rows)


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (r"\frac{d}{dt}\frac{\partial L}{\partial\dot q}-\frac{\partial L}{\partial q}=0", "q\u0307"),
        (r"\dot q=\frac{\partial H}{\partial p},\qquad\dot p=-\frac{\partial H}{\partial q}", "p\u0307"),
        (r"\widehat{f*g}=\hat f\cdot\hat g,\qquad\int|f|^2dx=\int|\hat f|^2d\xi", "f*g"),
        (r"\dim\ker A+\mathrm{rank}\,A=n", "dim ker A"),
        (
            r"\bar X_n\xrightarrow{P}\mu,\qquad\frac{\bar X_n-\mu}{\sigma/\sqrt n}\xrightarrow{d}N(0,1)",
            "⟶",
        ),
        (
            r"df=\frac{\partial f}{\partial x}dx+\frac{\partial f}{\partial y}dy,"
            r"\qquad \frac{d}{dt}f(x(t))=\nabla f\cdot\dot x",
            "x\u0307",
        ),
    ],
)
def test_accents_labeled_arrows_and_linear_algebra(body, fragment):
    rows = _lines(f"$${body}$$", width=120)
    assert any(fragment in row for row in rows)
    assert all("$$" not in row and "\\" not in row for row in rows)


def test_arrow_labels_are_centered_and_inline_keeps_both_labels():
    body = r"\xrightarrow[0]{P}"
    assert _lines(f"$${body}$$") == ["P", "⟶", "0"]
    assert _lines(f"${body}$") == ["⟶_{0}^{P}"]


def test_standard_display_delimiters_and_streaming():
    assert _lines(r"\[\frac{a}{b}\]") == ["a", "─", "b"]
    source = "Before\n\n\\[\n\\frac{a}{b}\n\n"
    document = Markdown(source)
    assert stable_cut(source) == len("Before\n\n")
    assert r"\frac{a}{b}" in [line.text for line in document.lines(80)]
    document.append("\\]\n\nAfter")
    assert stable_cut(document.text) == document.text.index("After")
    assert [line.text for line in document.lines(80) if line.text] == ["Before", "a", "─", "b", "After"]
    assert _lines("```\n\\[\n\\(x\\)\n\\]\n```") == [r"  \[", r"  \(x\)", r"  \]"]


@pytest.mark.parametrize(
    ("body", "display", "inline"),
    [
        (r"\begin{bmatrix}1&20\\3&4\end{bmatrix}", ["⎡1  20⎤", "⎣3  4 ⎦"], "[1, 20; 3, 4]"),
        (r"\begin{cases}x^2&x\ge0\\-x&x<0\end{cases}", ["⎧x²  x≥0", "⎩-x  x<0"], "{x², x≥0; -x, x<0}"),
        (r"\begin{aligned}x+y&=2\\y&=1\end{aligned}", ["x+y=2", "  y=1"], "x+y =2; y =1"),
    ],
)
def test_display_environments(body, display, inline):
    assert _lines(f"$${body}$$") == display
    assert _lines(f"${body}$") == [inline]
    assert _lines(f"$${body}$$", width=2) == _lines(f"${body}$", width=2)


@pytest.mark.parametrize(
    "body",
    [r"\begin{pmatrix}a&b\\c\end{pmatrix}", r"\begin{pmatrix}a\end{matrix}", r"\begin{unknown}x\end{unknown}"],
)
def test_unsupported_environments_preserve_source(body):
    source = f"$${body}$$"
    assert _lines(source) == [source]


def test_binomial_and_operator_limits_stack_only_in_displays():
    assert _lines(r"$$\binom nk$$") == ["⎛n⎞", "⎜ ⎟", "⎝k⎠"]
    assert _lines(r"$\binom nk$") == ["(n choose k)"]
    assert _lines(r"$$\sum_{i=1}^n x_i$$") == [" n", " ∑  xᵢ", "i=1"]
    assert _lines(r"$$\prod_{p\mid n}(1-\frac1p)$$")[2] == "p∣ n   p"


def test_outer_script_sits_above_inner_script():
    assert _lines(r"$$\left(\sum|a_i|^p\right)^{1/p}$$") == ["        1/p", "⎛     p⎞", "⎝∑|aᵢ| ⎠"]


def test_review_regressions():
    assert _lines(r"$$\left[\begin{matrix}a\\b\end{matrix}\right]$$") == ["⎡a⎤", "⎣b⎦"]
    assert _lines(r"$$\lim_{x\to0}f(x)=0$$") == ["lim f(x)=0", "x→0"]
    assert _lines(r"$$\gcd(a,b) \pmod n$$") == ["gcd(a,b) (mod n)"]
    assert _lines(r"$$\hat{AB}$$") == [" ^", "AB"]
    assert _lines(r"$$\operatorname*{arg\,max}_x f(x)$$") == ["arg max  f(x)", "   x"]
    assert _lines(r"It costs $12 and \(x^2\)") == ["It costs $12 and x²"]
    assert _lines(r"$x+\text{\(y\)}+1$") == [r"$x+\text{\(y\)}+1$"]
    assert _lines(r"The ratio \(\alpha\)/2") == ["The ratio α/2"]
    assert _lines(r"$$\log\exp x$$") == ["log exp x"]
    assert _lines(r"sed 's/\(foo\)/bar/' file") == [r"sed 's/\(foo\)/bar/' file"]
    assert _lines(r"grep '\(a\|b\)' f") == [r"grep '\(a\|b\)' f"]
    assert _lines(r"sed 's/x\(y\)z/\1/' f") == [r"sed 's/x\(y\)z/\1/' f"]
    assert _lines(r"""grep "\(a-z\)" f""") == [r"""grep "\(a-z\)" f"""]
    assert _lines(r"\(x\)'s value") == ["x's value"]
    assert _lines(r"array \( index **bold** here") == [r"array \( index bold here"]
    assert _lines(r"\[x _i_") == [r"\[x _i_"]


@pytest.mark.parametrize(
    ("body", "labels"),
    [
        (
            r"L=-\frac{1}{G}\sum_{i=1}^{G}A_i\underbrace{\sum_t \log \pi_\theta(y_{i,t}\mid x,y_{i,<t})}"
            r"_{\text{这条回答的序列对数概率}}",
            ("这条回答的序列对数概率",),
        ),
        (
            r"L_{\text{PPO}}=\underbrace{-\min(\rho A,\ \mathrm{clip}(\rho)A)}_{\text{策略}}\;+\;"
            r"c_1\underbrace{\big(V_\phi(s)-\hat R\big)^2}_{\text{评论家}}\;-\;"
            r"c_2\underbrace{H(\pi)}_{\text{熵}}",
            ("策略", "评论家", "熵"),
        ),
    ],
)
def test_annotated_losses_render_at_wide_and_narrow_widths(body, labels):
    source = f"$${body}$$"
    wide = _lines(source, width=120)
    assert sum(row.count("┬") for row in wide) == len(labels)
    assert all(any(label in row for row in wide) for label in labels)

    inline = "".join(span.text for span in inline_markdown(f"${body}$"))
    assert "\\" not in inline
    assert all(f"[{label}]" in inline for label in labels)
    assert render_formula(body, width=16) == (inline,)
    assert all(line.width <= 16 for line in render_markdown(source, 16))


def test_underbrace_stays_below_a_fraction_and_centers_a_wide_label():
    assert _lines(r"$$\underbrace{\frac{a}{b}}_{\text{宽注}}+c$$") == [" a", " ─  +c", " b", "╰┬╯", "宽注"]
    assert _lines(r"$$\underbrace{x}$$") == [" x", "╰┬╯"]
    assert _lines(r"$$\underbrace{x}_{\text{未关闭}$$") == [r"$$\underbrace{x}_{\text{未关闭}$$"]


@pytest.mark.parametrize("marker", ["^", "_"])
def test_overbrace_keeps_its_label_above_the_body(marker):
    body = rf"\overbrace{{a+b}} {marker}{{\text{{和}}}}-c"
    assert _lines(f"$${body}$$") == ["和", "╭┴╮", "a+b-c"]
    assert _lines(f"${body}$") == ["(a+b) [和]-c"]
    assert _lines(f"$${body.replace('overbrace', 'underbrace')}$$") == ["a+b-c", "╰┬╯", "和"]


@pytest.mark.parametrize("body", [r"\underbrace{x}_a _b", r"\overbrace{x}^a_b"])
def test_multiple_brace_labels_preserve_source(body):
    source = f"$${body}$$"
    assert _lines(source) == [source]


def test_unsupported_text_command_keeps_the_formula_literal():
    source = r"$$a\le b\quad\text{\unknown{note}}$$"
    assert _lines(source) == [source]


def test_compact_and_fenced_displays_use_the_same_width_fallback():
    body = r"\frac{abcd}{efgh}"
    for width in (3, 20):
        assert _lines(f"$${body}$$", width) == _lines(f"$$\n{body}\n$$", width)


@pytest.mark.parametrize("source", [r"$$\unknown{_x_}$$", r"$$\left(x_i$$", r"$$x * _y_", r"$$x_i\$$"])
def test_unsupported_or_unfinished_compact_displays_stay_literal(source):
    assert _lines(source) == [source]


def test_compact_display_does_not_open_a_streaming_fence():
    document = Markdown("Before\n\n$$x_i^2$")
    assert [line.text for line in document.lines(80) if line.text] == ["Before", "$$x_i^2$"]
    assert stable_cut(document.text) == len("Before\n\n")

    document.append("$\n$$y^3$$\n\nAfter $z^4$")
    assert stable_cut(document.text) == document.text.index("After")
    assert [line.text for line in document.lines(80) if line.text] == ["Before", "xᵢ²", "y³", "After z⁴"]


def test_compact_display_inside_code_stays_literal():
    assert _lines("```\n$$x^2$$\n```") == ["  $$x^2$$"]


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


_DISPLAY_FORMULAS_WITH_DOTS_AND_TOP = [
    (
        r"t \in \mathbb R \longleftarrow [\sin(1000t\cdot f_1),\dots,\sin(1000t\cdot f_{32}),"
        r" \cos(1000t\cdot f_1),\dots,\cos(1000t\cdot f_{32})]",
        "t ∈ ℝ ⟵",
        "…",
    ),
    (
        r"\text{freq}_i = \exp\left(-\ln(10000)\cdot \frac{i}{31}\right),\quad i=0,\dots,31",
        "freqᵢ = exp",
        "…",
    ),
    (r"1,\ 0.74,\ 0.55,\ \dots,\ 0.0001", "1, 0.74, 0.55, …, 0.0001", "…"),
    (
        r"\text{Attention}(Q,K,V) = \text{softmax}\left(\frac{QK^\top}{\sqrt{d_k}}\right)V",
        "Attention(Q,K,V) = softmax",
        "⊤",
    ),
]


@pytest.mark.parametrize(("body", "fragment", "glyph"), _DISPLAY_FORMULAS_WITH_DOTS_AND_TOP)
def test_display_formulas_with_dots_and_transpose_render_rows(body, fragment, glyph):
    rows = render_formula(body, width=120)

    assert rows is not None
    rendered = "".join(rows)
    assert fragment in rendered
    assert glyph in rendered
    assert all("\\" not in row for row in rows)


@pytest.mark.parametrize(("body", "fragment", "glyph"), _DISPLAY_FORMULAS_WITH_DOTS_AND_TOP)
def test_fenced_display_formulas_do_not_emit_delimiters_or_raw_latex(body, fragment, glyph):
    rows = _lines(f"$$\n{body}\n$$")

    rendered = "".join(rows)
    assert fragment in rendered
    assert glyph in rendered
    assert all("$$" not in row for row in rows)
    assert all("\\" not in row for row in rows)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (r"a\bmod n", "a mod n"),
        (r"a \bmod n", "a mod n"),
        (r"(a)\bmod n", "(a) mod n"),
        (r"a\bmod n \pmod p", "a mod n (mod p)"),
    ],
)
def test_bmod_renders_as_a_spaced_binary_operator(body, expected):
    assert _lines(f"$${body}$$") == [expected]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (r"\left\vert x \right\vert", "|x|"),
        (r"\left\Vert x \right\Vert", "‖x‖"),
        (r"\bigl\vert x \bigr\vert", "| x |"),
        (r"\bigl\Vert x \bigr\Vert", "‖ x ‖"),
    ],
)
def test_vert_and_vert_double_delimiters_render(body, expected):
    rows = _lines(f"$${body}$$")

    assert rows == [expected]
    assert all("\\" not in row for row in rows)


def test_compact_and_inline_math_render_dots_and_transpose():
    assert _lines(r"$$a,\dots,z$$") == ["a,…,z"]
    assert _lines(r"$a,\dots,z$") == ["a,…,z"]
    assert _lines(r"$$QK^\top$$") == ["  ⊤", "QK"]
    assert _lines(r"$QK^\top$") == ["QK^{⊤}"]
    assert _lines(r"$$QK^\top$$", width=2) == _lines(r"$QK^\top$", width=2)


@pytest.mark.parametrize(
    ("command", "symbol"),
    [
        (r"\dots", "…"),
        (r"\dotsb", "⋯"),
        (r"\dotsc", "…"),
        (r"\dotsm", "⋯"),
        (r"\dotso", "…"),
        (r"\top", "⊤"),
        (r"\bot", "⊥"),
        (r"\circ", "∘"),
        (r"\star", "⋆"),
        (r"\ast", "∗"),
        (r"\dagger", "†"),
        (r"\ddagger", "‡"),
        (r"\wedge", "∧"),
        (r"\vee", "∨"),
        (r"\land", "∧"),
        (r"\lor", "∨"),
        (r"\neg", "¬"),
        (r"\lnot", "¬"),
        (r"\setminus", "∖"),
        (r"\triangle", "△"),
        (r"\vert", "|"),
        (r"\Vert", "‖"),
        (r"\bmod", "mod"),
        (r"\therefore", "∴"),
        (r"\because", "∵"),
        (r"\leftrightarrow", "↔"),
        (r"\gets", "←"),
        (r"\langle", "⟨"),
        (r"\rangle", "⟩"),
        (r"\lfloor", "⌊"),
        (r"\rfloor", "⌋"),
        (r"\lceil", "⌈"),
        (r"\rceil", "⌉"),
        (r"\cong", "≅"),
        (r"\gg", "≫"),
        (r"\ll", "≪"),
    ],
)
def test_standard_symbol_commands_are_supported(command, symbol):
    assert _lines(f"$$a {command} b$$", width=120) == [f"a {symbol} b"]
