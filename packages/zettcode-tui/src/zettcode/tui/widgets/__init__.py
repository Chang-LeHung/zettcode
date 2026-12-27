"""Reusable widgets built on the core runtime and the layout containers."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

#: Where each public name lives; read by :func:`__getattr__` on first use.
_EXPORTS = {
    "Collapsible": ".collapsible",
    "Column": ".table",
    "Completer": ".completion",
    "CompletionItem": ".completion",
    "CompletionPopup": ".completion",
    "ConfirmAction": ".dialog",
    "ConfirmDialog": ".dialog",
    "ConsolePanel": ".console",
    "DetailPage": ".document_page",
    "DetailSection": ".chrome",
    "Dialog": ".dialog",
    "DialogAction": ".dialog",
    "DiffLine": ".diff",
    "DiffSegment": ".diff",
    "DiffView": ".diff",
    "DocumentPage": ".document_page",
    "EMPTY_VALUE": ".chrome",
    "KeyHint": ".chrome",
    "LineArea": ".line_area",
    "ListItem": ".list",
    "ListPage": ".list_page",
    "ListView": ".list",
    "Markdown": ".markdown",
    "MarkdownSource": ".markdown",
    "MarkdownView": ".markdown",
    "ProgressBar": ".progress",
    "RULE_GLYPH": ".chrome",
    "RichText": ".rich_text",
    "Rule": ".text",
    "SecretLine": ".line_area",
    "Spinner": ".progress",
    "StatusBar": ".status",
    "TabHitbox": ".chrome",
    "TabItem": ".chrome",
    "Table": ".table",
    "TaskPanel": ".tasks",
    "Text": ".text",
    "TextArea": ".textarea",
    "Toast": ".toast",
    "VRule": ".text",
    "accent_ink": ".chrome",
    "bloom_background": ".chrome",
    "build_unified": ".diff",
    "cache_colour": ".chrome",
    "compact": ".chrome",
    "context_colour": ".chrome",
    "draw_key_footer": ".chrome",
    "draw_rule": ".chrome",
    "draw_search": ".search_field",
    "draw_tab_bar": ".chrome",
    "format_ago": ".chrome",
    "heat_colour": ".chrome",
    "layout_input": ".textarea",
    "next_word": ".textarea",
    "overdrive_colour": ".chrome",
    "paired_rows": ".diff",
    "parse_unified": ".diff",
    "plasma_colour": ".chrome",
    "previous_word": ".textarea",
    "render_markdown": ".markdown",
    "state_colour": ".chrome",
    "state_glyph": ".chrome",
    "tail_text": ".chrome",
    "whole_if_whole": ".chrome",
    "word_diff": ".diff",
}


if TYPE_CHECKING:  # pragma: no cover - for type checkers, not the runtime
    from .chrome import (
        EMPTY_VALUE,
        RULE_GLYPH,
        DetailSection,
        KeyHint,
        TabHitbox,
        TabItem,
        accent_ink,
        bloom_background,
        cache_colour,
        compact,
        context_colour,
        draw_key_footer,
        draw_rule,
        draw_tab_bar,
        format_ago,
        heat_colour,
        overdrive_colour,
        plasma_colour,
        state_colour,
        state_glyph,
        tail_text,
        whole_if_whole,
    )
    from .collapsible import Collapsible
    from .completion import Completer, CompletionItem, CompletionPopup
    from .console import ConsolePanel
    from .dialog import ConfirmAction, ConfirmDialog, Dialog, DialogAction
    from .diff import DiffLine, DiffSegment, DiffView, build_unified, paired_rows, parse_unified, word_diff
    from .document_page import DetailPage, DocumentPage
    from .line_area import LineArea, SecretLine
    from .list import ListItem, ListView
    from .list_page import ListPage
    from .markdown import Markdown, MarkdownSource, MarkdownView, render_markdown
    from .progress import ProgressBar, Spinner
    from .rich_text import RichText
    from .search_field import draw_search
    from .status import StatusBar
    from .table import Column, Table
    from .tasks import TaskPanel
    from .text import Rule, Text, VRule
    from .textarea import TextArea, layout_input, next_word, previous_word
    from .toast import Toast


def __getattr__(name: str) -> object:
    """Import the module a public name lives in, the first time it is asked for.

    This package is a facade over several subpackages, and a caller that wants
    one name should not pay for the rest of them — the TUI alone holds the
    widget library, the Markdown parser, the diff viewer, and the syntax
    scanners. ``__all__`` is still the public surface.
    """
    try:
        module = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    return getattr(importlib.import_module(module, __name__), name)


def __dir__() -> list[str]:
    """Return the names this package publishes."""
    return sorted(__all__)


__all__ = [
    "Collapsible",
    "Column",
    "Completer",
    "CompletionItem",
    "CompletionPopup",
    "ConfirmAction",
    "ConfirmDialog",
    "ConsolePanel",
    "DetailPage",
    "DetailSection",
    "Dialog",
    "DialogAction",
    "DiffLine",
    "DiffSegment",
    "DiffView",
    "DocumentPage",
    "EMPTY_VALUE",
    "KeyHint",
    "LineArea",
    "ListItem",
    "ListView",
    "ListPage",
    "Markdown",
    "MarkdownSource",
    "MarkdownView",
    "ProgressBar",
    "RULE_GLYPH",
    "RichText",
    "Rule",
    "SecretLine",
    "Spinner",
    "StatusBar",
    "TabHitbox",
    "TabItem",
    "Table",
    "TaskPanel",
    "Text",
    "TextArea",
    "Toast",
    "VRule",
    "accent_ink",
    "bloom_background",
    "build_unified",
    "cache_colour",
    "compact",
    "context_colour",
    "draw_key_footer",
    "draw_rule",
    "draw_search",
    "draw_tab_bar",
    "format_ago",
    "heat_colour",
    "layout_input",
    "next_word",
    "overdrive_colour",
    "paired_rows",
    "parse_unified",
    "plasma_colour",
    "previous_word",
    "render_markdown",
    "state_colour",
    "state_glyph",
    "tail_text",
    "whole_if_whole",
    "word_diff",
]
