"""Focused responsive layout tests for Markdown tables and fenced code blocks."""

from __future__ import annotations

import pytest

from zettcode.tui import DARK, Canvas, Markdown
from zettcode.tui.render import display_width
from zettcode.tui.widgets.markdown import render_markdown, render_table

TWO_COL_LONG = """| Setting | Description |
| --- | --- |
| `max_output_tokens` | Maximum number of output tokens allowed per model turn before truncation kicks in automatically during long streaming sessions |
| `sandbox_policy` | Controls whether shell commands execute inside the workspace sandbox or prompt the operator before touching external resources |"""

FIVE_COL_MIXED = """| ID | Module | Status | Latency | Description |
| --- | --- | :---: | ---: | --- |
| 01 | `zettcode-tui` | done | 12.4ms | Differential cell renderer with wide CJK glyph tracking 中文对齐测试 |
| 02 | `zettcode-app` | active | 142.8ms | Virtualized transcript view with resize coalescing and markdown tables |
| 03 | `zettcode-broker` | pending | 3.1ms | Loopback Starlette WebSocket session broker for cross-session messaging |"""

EIGHT_COL = """| Col1 | Col2 | Col3 | Col4 | Col5 | Col6 | Col7 | Col8 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| alpha | beta | gamma | delta | epsilon | zeta | eta | theta |
| 100 | 200 | 300 | 400 | 500 | 600 | 700 | 800 |"""


def test_wide_markdown_tables_expand_beyond_sixty_columns():
    lines = render_markdown(TWO_COL_LONG, 160, DARK)
    texts = [line.text for line in lines]

    assert any(
        "Maximum number of output tokens allowed per model turn before truncation kicks in automatically during long streaming sessions"
        in text
        for text in texts
    )
    assert len(lines) == 6
    assert max(display_width(text) for text in texts) == 146

    five_col = render_markdown(FIVE_COL_MIXED, 140, DARK)
    assert len(five_col) == 8
    assert any("中文对齐测试" in line.text and "Differential cell renderer" in line.text for line in five_col)


def test_wrapped_table_cells_break_between_words_and_use_full_width():
    for width in (120, 100, 80, 60):
        lines = render_markdown(TWO_COL_LONG, width, DARK)
        rules = [line for line in lines if set(line.text.strip()) <= {"\u2500", " "} and line.text.strip()]
        assert rules and all(display_width(rule.text) == width for rule in rules)
        assert all(display_width(line.text) <= width for line in lines)
        joined = "\n".join(line.text for line in lines)
        assert "befor\n" not in joined
        assert "truncation" in joined and "automatically" in joined


def test_multi_column_tables_compact_gaps_and_keep_all_columns_at_narrow_widths():
    for width in (80, 60, 40):
        lines = render_markdown(EIGHT_COL, width, DARK)
        text = "\n".join(line.text for line in lines)
        assert all(display_width(line.text) <= width for line in lines)
        assert "\u2026" not in text
        for header in ("Col1", "Col2", "Col3", "Col4", "Col5", "Col6", "Col7", "Col8"):
            assert header in text
        for number in ("100", "200", "300", "400", "500", "600", "700", "800"):
            assert number in text


def test_five_column_cjk_table_preserves_short_columns_and_single_line_headers_at_40():
    lines = render_markdown(FIVE_COL_MIXED, 40, DARK)
    assert all(display_width(line.text) <= 40 for line in lines)
    assert lines[0].text.strip() == "ID Module  Status  Latency Description"
    text = "\n".join(line.text for line in lines)
    for token in ("01", "02", "03", "done", "active", "pending", "12.4ms", "142.8ms", "3.1ms", "中文"):
        assert token in text


def test_compact_gfm_single_and_double_dash_separators_parse_as_tables():
    source = "| # | Key | Value |\n| - | -- | -: |\n| 1 | foo | 100 |\n| 2 | bar | 2000 |"
    lines = render_markdown(source, 40, DARK)
    text = "\n".join(line.text for line in lines)

    assert "| - |" not in text
    assert "\u2500" in text
    assert "foo" in text and "2000" in text


@pytest.mark.parametrize("width", [200, 160, 140, 120, 100, 80, 60, 40, 24, 12, 6, 4, 2, 1])
def test_markdown_tables_never_overflow_any_width_including_cjk(width: int):
    source = "| 字段名 | 状态 | 说明 |\n| --- | :---: | --- |\n| 中文键 | 成功 | 这是一段包含中文宽字符与 English words 的表格单元格 |"
    lines = render_markdown(source, width, DARK)
    assert lines
    assert all(display_width(line.text) <= width for line in lines)


def test_table_overflow_ellipsis_column_stays_compact_and_respects_fixed_columns():
    lines = render_table(
        ["Primary", "Secondary", "Tertiary", "Quaternary"],
        ["left", "left", "left", "left"],
        [["alpha value", "beta value", "gamma value", "delta value"]],
        18,
        DARK,
        fixed=[10, None, None, None],
    )
    assert all(display_width(line.text) <= 18 for line in lines)
    assert "\u2026" in lines[0].text
    assert "Primary" in lines[0].text


def test_fenced_code_expands_tabs_and_keeps_hanging_indent_when_wrapping():
    source = "```python\ndef demo():\n\tpayload = 'x' * 60\n```"
    lines = render_markdown(source, 24, DARK)

    assert all("\t" not in line.text for line in lines)
    assert all(display_width(line.text) <= 24 for line in lines)
    # Every code line (including wrapped continuations) keeps its 2-cell hanging indent without a side bar.
    assert all(line.text.startswith("  ") for line in lines if line.text)
    canvas = Canvas(24, len(lines))
    for y, line in enumerate(lines):
        canvas.draw_spans(0, y, line.spans, max_width=24)
    rendered = "\n".join("".join(cell.character for cell in row) for row in canvas.cells)
    assert "\ufffd" not in rendered


def test_streamed_markdown_table_caches_closed_block_and_rewraps_cleanly():
    doc = Markdown(TWO_COL_LONG + "\n\n")
    wide = doc.lines(160)
    narrow = doc.lines(60)

    assert doc.stable_line_count == len(narrow)
    assert len(narrow) > len(wide)
    assert all(display_width(line.text) <= 160 for line in wide)
    assert all(display_width(line.text) <= 60 for line in narrow)


def test_atx_headings_levels_four_to_six_render_bold_and_wrap_between_words():
    lines = render_markdown("#### Section with multiple words\n\n##### Deep\n\n###### Deepest", 20, DARK)
    nonempty = [line for line in lines if line.text]

    assert all("#" not in line.text for line in nonempty)
    assert all(span.style.bold for line in nonempty for span in line.spans)
    assert [line.text for line in nonempty] == ["Section with", "multiple words", "Deep", "Deepest"]


def test_list_items_wrap_between_words_and_keep_hanging_indent():
    bullet = "- a long list item describing a complex optimization across multiple words"
    lines = render_markdown(bullet, 32, DARK)
    texts = [line.text for line in lines]

    assert texts == [
        "  \u00b7 a long list item describing",
        "    a complex optimization",
        "    across multiple words",
    ]
    assert all(display_width(text) <= 32 for text in texts)


def test_wrapped_table_continuation_rows_omit_trailing_empty_gap_spaces():
    lines = render_markdown(
        "| Endpoint | Method | Status | Latency | Payload | Region | Retries | Owner |\n"
        "| --- | :---: | :---: | ---: | ---: | --- | ---: | --- |\n"
        "| `/api/v1/sessions` | POST | 201 | 14.2ms | 4.8KB | us-east | 0 | platform |",
        40,
        DARK,
    )
    continuation = next(line.text for line in lines if line.text.startswith("sessions"))
    assert continuation == "sessions"
