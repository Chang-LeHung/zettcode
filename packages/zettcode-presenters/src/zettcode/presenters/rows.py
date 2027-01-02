"""The header and status rows the program ships, and the line a request ends on.

They are ordinary plugins of the terminal, offered through the ``zettcode.plugin`` entry points like any other part;
the program loads them ahead of a reader's plugins, so a plugin can replace a row by name.
"""

from __future__ import annotations

from zettcode.plugin_api import PluginContext
from zettcode.plugin_api.plugin import TuiPlugin
from zettcode.plugin_api.state import Activity, ShellContext, TurnBuilder, UiCacheKey, UiRegion, UiSide
from zettcode.presenters import labels
from zettcode.presenters.pulse import activity_glyph
from zettcode.presenters.statusline import TURN_PARTS, Row, compact_tokens, context_share, context_size, usage_parts
from zettcode.presenters.text import (
    cache_text,
    calls_text,
    elapsed_text,
    speed_text,
    tokens_text,
    tools_text,
)
from zettcode.tui import ARROW_DOWN, ARROW_UP, OPTION, STATUS

#: Last header-left row and the session state it was built from, including the
#: row class, the label builders and constants, and the home directory the path
#: and title are built with. The header is painted every frame; unchanged state
#: reuses the same Row instead of rebuilding labels and compacting the path again.
_header_left_cache: tuple[tuple[object, ...], Row] | None = None

#: Last header-right row keyed by the row class, builder, model name, effort, and no-model label it shows.
_header_right_cache: tuple[tuple[object, ...], Row] | None = None

#: Last status-left row keyed by its displayed activity/model inputs so steady frames skip rebuilding it.
_status_left_cache: tuple[tuple[object, ...], Row] | None = None

#: The status-right row and the row class, label builders, and platform modifier its shortcut text was built with.
_status_right_cache: tuple[tuple[object, ...], Row] | None = None


def _header_left_cache_key(context: ShellContext) -> tuple[object, ...]:
    """Return every displayed input of :meth:`ShellRows.render_header_left`, leaving out animation frames."""
    session = context.session
    return (
        # Compare the workspace as displayed text, not by Path equality (case-insensitive on Windows).
        str(session.workspace),
        session.name,
        session.handle,
        session.harness,
        str(labels.Path.home()),
    )


def _header_right_cache_key(context: ShellContext) -> tuple[object, ...]:
    """Return every displayed input of :meth:`ShellRows.render_header_right`, leaving out animation frames."""
    model = context.model
    return (model.name, model.effort, model.efforts)


def _status_left_cache_key(context: ShellContext) -> tuple[object, ...]:
    """Return every displayed input of :meth:`ShellRows.render_status_left` and its status-row styling."""
    activity = context.activity
    model = context.model.config
    return (
        activity.busy,
        activity_glyph(activity.frame) if activity.busy else STATUS,
        activity.note,
        activity.status,
        activity.permission,
        activity.self_compact,
        activity.usage,
        activity.external_usage,
        activity.external_mode,
        activity.external_tokens,
        activity.external_speed,
        model.context_window if model is not None else None,
    )


class ShellRows(TuiPlugin):
    """The header and status rows a reader expects out of the box."""

    name = "shell"
    tips = (
        "Type while it works: your message can steer this request, or wait and follow it.",
        "Press Shift-Enter (or Alt-Enter) to add a line to your message instead of sending it.",
        "Ctrl-R searches what you have sent before; Up recalls the last message.",
        "Ctrl-V attaches an image from the clipboard, for a model that takes images.",
        "Ctrl-O folds and expands tool call output across the conversation.",
        "Page Up scrolls the conversation, and Esc jumps back to the newest line.",
        f"{OPTION.capitalize()}-\u2191/\u2193 (or Ctrl-\u2191/\u2193) jumps between messages you sent and"
        " ones another session or external sender sent you.",
        "Drag in the conversation to copy text. Hold Shift or Alt to use your terminal's own selection.",
        "/statusline chooses what the header and the status line show, and turns the pet on.",
        "zettcode resume <id> opens a stored session; zettcode update installs the newest release.",
        "zettcode doctor checks every configured model from a shell, with no session started.",
        "zettcode gateway opens a web page for this machine's sessions and daemons.",
        "These tips can be turned off: tips = false under [transcript] in the configuration.",
    )

    def slot_cache_key(self, region: UiRegion, side: UiSide) -> UiCacheKey | None:
        """Declare the cache inputs for the built-in header slots unless a subclass overrode them."""
        if region == "header" and side == "left" and type(self).render_header_left is ShellRows.render_header_left:
            return _header_left_cache_key
        if region == "header" and side == "right" and type(self).render_header_right is ShellRows.render_header_right:
            return _header_right_cache_key
        return None

    def render_header_left(self, context: ShellContext) -> Row:
        """Label the app, the session (its title and the name others reach it by), and the workspace."""
        global _header_left_cache
        session = context.session
        key = (
            str(session.workspace),
            session.name,
            session.handle,
            session.harness,
            labels.Row,
            labels.header_left,
            labels.compact_path,
            labels._fit,
            labels.display_width,
            labels.HEADER,
            labels.SEPARATOR,
            labels.TITLE_COLUMNS,
            labels.ELLIPSIS,
            str(labels.Path.home()),
        )
        cached = _header_left_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        row = labels.header_left(
            session.workspace,
            session.name,
            session.handle,
            harness=session.harness,
        )
        _header_left_cache = (key, row)
        return row

    def render_header_right(self, context: ShellContext) -> Row:
        """Show the model and the reasoning effort the next request will use."""
        global _header_right_cache
        model = context.model
        key = (labels.Row, labels.header_right, model.name, model.effort, labels.NO_MODEL)
        cached = _header_right_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        row = labels.header_right(model.name, model.effort)
        _header_right_cache = (key, row)
        return row

    def render_status_left(self, context: ShellContext) -> Row:
        """Show the activity glyph, status word, mode, and token use; the session is in the header."""
        global _status_left_cache
        key = (
            _status_left_cache_key(context),
            labels.Row,
            labels.StatusRow,
            labels.status_left,
            usage_parts,
            context_share,
            context_size,
            compact_tokens,
            activity_glyph,
            STATUS,
            ARROW_UP,
            ARROW_DOWN,
        )
        cached = _status_left_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        activity = context.activity
        icon = activity_glyph(activity.frame) if activity.busy else STATUS
        label = activity.note or ("" if activity.status == Activity.RUNNING else activity.status)
        if activity.external_usage is not None:
            tokens, window, rate = activity.external_usage
            size = context_size(tokens, window)
            token_parts = ""
            if activity.external_tokens is not None:
                sent, made = activity.external_tokens
                pieces = [
                    *(f"{ARROW_UP}{compact_tokens(sent)}" for _ in (0,) if sent is not None),
                    *(f"{ARROW_DOWN}{compact_tokens(made)}" for _ in (0,) if made is not None),
                ]
                token_parts = " ".join(pieces)
            speed = activity.external_speed
            speed_part = "" if speed is None else (f"{speed:.0f} tok/s" if speed >= 10 else f"{speed:.1f} tok/s")
            row = labels.status_left(
                label,
                icon=icon,
                permission=activity.external_mode or "ask",
                tokens=token_parts,
                cache="" if rate is None else f"{rate:.1%} cached",
                speed=speed_part,
                ctx=f"ctx {size}" if size else "",
            )
            _status_left_cache = (key, row)
            return row
        counters = usage_parts(activity.usage)
        model = context.model.config
        row = labels.status_left(
            label,
            icon=icon,
            permission=activity.permission,
            self_compact=activity.self_compact,
            # With no model configured there is no window to measure the context against, and the row leaves the
            # share out rather than dividing by one it does not have.
            ctx=context_share(activity.usage, model.context_window) if model is not None else "",
            **counters,
        )
        _status_left_cache = (key, row)
        return row

    def render_status_right(self, context: ShellContext) -> Row:
        """Provide the keys slot and its initial shortcut."""
        global _status_right_cache
        key = (labels.Row, labels.status_right, labels.shortcut_choices, labels.OPTION)
        cached = _status_right_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        row = labels.status_right()
        _status_right_cache = (key, row)
        return row


class TurnLine(TuiPlugin):
    """The items of the line a request ends on: how long it took, when, and what it spent.

    Each is a segment of its own, so a plugin can add one beside them or replace one by name, and each is a switch
    in ``/statusline``. Written as an ordinary plugin, like the header and status rows above.
    """

    name = "turn-line"

    def activate(self, ctx: PluginContext) -> None:
        """Register the items in the order they stand."""
        if ctx.tui is None:
            raise RuntimeError("turn-line is a terminal part and needs a screen")
        sentences = dict(TURN_PARTS)
        builders: dict[str, TurnBuilder] = {
            "turn-time": lambda turn: f"{turn.label} for {elapsed_text(turn.seconds)}",
            "turn-clock": lambda turn: turn.clock,
            "turn-tokens": lambda turn: tokens_text(turn.usage),
            "turn-cache": lambda turn: cache_text(turn.usage),
            "turn-calls": lambda turn: calls_text(turn.usage),
            "turn-speed": lambda turn: speed_text(turn.usage),
            "turn-tools": lambda turn: tools_text(turn.tools, turn.failed_tools),
        }
        for name, builder in builders.items():
            ctx.tui.register_turn_segment(name, sentences[name], builder)
