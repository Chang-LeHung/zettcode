"""The text of the built-in header and status rows.

One implementation, two callers: the plugin that draws those rows for the
running shell, and the frame the command line paints before the application
exists. Sharing the text is what lets the boot frame put the same characters on
screen, so the swap fills rows in instead of rewriting them.

Nothing heavy may be imported here — the boot frame's whole purpose is to draw
before the application's imports happen.
"""

from __future__ import annotations

from pathlib import Path, PurePath

from zettcode.tui import ARROW_DOWN, ARROW_UP, ELLIPSIS, HEADER, OPTION, SEPARATOR, STATUS
from zettcode.tui.render import display_width

from .statusline import TURN_PARTS, Row, StatusRow


def shortcut_choices(
    *,
    jump: bool = True,
    exit_available: bool = True,
    exit_key: str = "Ctrl+D",
    interrupt: str = "",
    tools_compact: bool = False,
    tools: bool = False,
) -> tuple[str, ...]:
    """The ordered status shortcuts, with the context-sensitive keys supplied by the shell.

    In detailed display, when the conversation holds foldable tool rows (``tools``), Ctrl+O leads: it is the key
    this view answers to, and the other keys still rotate through the slot behind it. In compact display
    (``tools_compact``) the expand hint leads either way, because the compact display is already in force before
    any tool row arrives.
    """
    hints = ["PgUp/PgDn scroll", "Shift+Tab sidebar", "Ctrl+\\ toggle", "Ctrl+O fold tools", "Ctrl+L redraw"]
    if jump:
        hints.insert(0, f"{OPTION.capitalize()}+↑/↓ jump to message")
    if tools_compact:
        hints = [
            "Ctrl+O expand tools",
            *(hint for hint in hints if hint not in ("Ctrl+O fold tools", "Ctrl+O expand tools")),
        ]
    elif tools:
        hints = ["Ctrl+O fold tools", *(hint for hint in hints if hint != "Ctrl+O fold tools")]
    if exit_available:
        hints.append(f"{exit_key} exit")
    if interrupt:
        hints.insert(0, interrupt)
    return tuple(hints)


def shortcut_slot(hints: tuple[str, ...], width: int, index: int = 0) -> str:
    """Right-align one fitting shortcut in a slot whose width stays constant as it rotates."""
    fitting = [(hint, size) for hint in hints if (size := display_width(hint)) + 4 <= width]
    if not fitting:
        return ""
    hint, size = fitting[index % len(fitting)]
    return " " * (max(cells for _, cells in fitting) - size) + hint


#: The reasoning effort a fresh launch shows until ``/effort`` changes it: the
#: shell's own default, spelled the way the header spells it. The test that
#: compares the two frames cell by cell fails if the two ever drift apart.
DEFAULT_EFFORT = "medium"


def compact_path(path: PurePath, *, limit: int | None = 38) -> str:
    """Shorten a workspace path for the header.

    Args:
        path: Absolute path to display.
        limit: Most columns to keep; the home directory collapses to ``~``, and
            anything longer keeps a leading ellipsis plus its tail. ``None``
            keeps the whole path and collapses only the home directory, for a
            line that has the room to show it.
    """
    value = str(path)
    home = str(Path.home())
    if value == home or value.startswith(home + "/"):
        value = "~" + value[len(home) :]
    if limit is None:
        return value
    width = display_width(value)
    if width <= limit:
        return value
    # Count the tail from the end so a wide glyph is dropped whole rather than
    # overhanging the budget, which the ellipsis also has to fit inside.
    budget = limit - 1
    tail_chars: list[str] = []
    for character in reversed(value):
        char_width = display_width(character)
        if char_width > budget:
            break
        tail_chars.append(character)
        budget -= char_width
    tail_chars.reverse()
    return f"{ELLIPSIS}{''.join(tail_chars)}"


#: The most columns of a session's title the header keeps. A title can be a hundred and twenty characters, and the
#: header is cut from its right end when the row is full: unbounded, a long title would push the session's name
#: and the workspace off the screen.
TITLE_COLUMNS = 36


def header_left(workspace: PurePath, name: str = "", handle: str = "", harness: str = "") -> Row:
    """Label the app, the session, and the workspace it runs in.

    The session comes before the workspace because a row that is too narrow loses its right end first, and which
    session this is matters more than a directory that does not change while it is open.

    Args:
        workspace: Directory the session runs in.
        name: The session's title, or its placeholder before it has one. Left out, the row names no session, which
            is how a frame drawn before there is one looks.
        handle: The name other sessions address this one by (without the ``@``); empty when messaging is off or the
            session is not registered yet.
        harness: Active external harness slug (e.g. ``"claude-code"``), or ``""`` for native ZettCode.
    """
    row = Row(lead="  ")
    brand = f"{HEADER} zettcode {SEPARATOR} {harness}" if harness else f"{HEADER} zettcode"
    row.add("app", "The mark and name of the program at the start of the header", brand).gap()
    row.add("session", "The session's title; New session until it has one", _fit(name, TITLE_COLUMNS) if name else "")
    row.add(
        "handle", "The @name other sessions reach this one by, when messaging is on", f"@{handle}" if handle else ""
    )
    row.add("workspace", "The directory the session works in", compact_path(workspace))
    return row


def _fit(text: str, columns: int) -> str:
    """Return ``text`` cut to ``columns`` with an ellipsis when it is longer; a wide glyph is dropped whole."""
    if display_width(text) <= columns:
        return text
    kept = ""
    for character in text:
        if display_width(kept) + display_width(character) > columns - 1:
            break
        kept += character
    return kept.rstrip() + ELLIPSIS


#: What the header's model segment says before any model is configured. The row is where a reader looks to see
#: what will answer them, and an empty segment reads as a rendering accident rather than as a machine to set up.
NO_MODEL = "no model"


def header_right(model: str, effort: str) -> Row:
    """Show the model and the reasoning effort the next request will use.

    An empty ``model`` — a machine with no ``[[models]]`` entry yet — is named rather than left blank, and the
    effort goes with it: a level applies to a model, and ``no model · medium`` would name one this machine does
    not have. ``/config`` is what fills the row in.
    """
    row = Row(trail="  ")
    row.add("model", "The model the next request goes to; no model configured yet", model or NO_MODEL)
    row.add("effort", "How much the model reasons on the next request", effort if model else "")
    return row


def read_boot_settings(config_file: Path) -> dict[str, object] | None:
    """Read and parse ``config_file`` once for pre-first-frame boot hints.

    Returns ``None`` when the file is absent, not a regular file, or unreadable,
    avoiding multiple redundant TOML parses before the first frame paints.
    """
    from zettcode._compat import tomllib

    if not config_file.is_file():
        return None
    try:
        parsed = tomllib.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def model_name_from(settings: dict[str, object] | None) -> str | None:
    """Return the configured first model display name from already-parsed TOML settings."""
    if not settings:
        return None
    models = settings.get("models")
    if not isinstance(models, list) or not models or not isinstance(models[0], dict):
        return None
    for key in ("display_model", "model"):
        value = models[0].get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def model_name(config_file: Path) -> str | None:
    """Return the model the header will name, read from the config file alone.

    The frame the command line paints is drawn before the settings module is
    imported, and the name it will show is in that file: reading the one value
    costs a file read, where importing the settings to ask for it costs their
    whole import graph. The rule is the settings' own — the first ``[[models]]``
    entry's ``display_model``, falling back to its id — but only that rule, so
    anything unreadable answers ``None`` and leaves the header's right side for
    the shell to fill in when it arrives.

    Args:
        config_file: The file the settings will be read from, which is
            ``$ZETTCODE_CONFIG`` or the conventional path.
    """
    return model_name_from(read_boot_settings(config_file))


def hidden_parts_from(settings: dict[str, object] | None) -> tuple[str, ...]:
    """Return disabled header/statusline part names from already-parsed TOML settings."""
    from .statusline import NAMES

    if not settings:
        return ()
    table = settings.get("statusline")
    if not isinstance(table, dict):
        return ()
    return tuple(name for name in NAMES if table.get(name) is False)


def hidden_parts(config_file: Path) -> tuple[str, ...]:
    """Return the header and status-line parts the config file switches off, read from the file alone.

    Like :func:`model_name` this is for the frame drawn before the settings are imported, so it reads the one
    table and trusts nothing: anything unreadable, a name that is no part, or a value that is not ``false``
    answers "nothing hidden" for that entry, and the application reports the mistake when it arrives.
    """
    return hidden_parts_from(read_boot_settings(config_file))


def tools_compact_from(settings: dict[str, object] | None) -> bool:
    """Return whether compact tool mode is configured from already-parsed TOML settings."""
    if not settings:
        return False
    table = settings.get("transcript")
    return isinstance(table, dict) and table.get("tool_display") == "compact"


def tools_compact(config_file: Path) -> bool:
    """Return whether ``[transcript] tool_display = "compact"`` is set, read from the file alone."""
    return tools_compact_from(read_boot_settings(config_file))


def status_left(
    label: str,
    *,
    icon: str = STATUS,
    permission: str = "ask",
    self_compact: bool = False,
    tokens: str = "",
    cache: str = "",
    speed: str = "",
    ctx: str = "",
) -> Row:
    """Show what is happening, the mode it runs in, and what the session has cost so far.

    The session is named in the header. Before the first reply the counters are empty and take no room.

    Args:
        label: The status word, or the one-off note that stands in for it.
        icon: The activity glyph; the still dot unless a request is running.
        permission: The shell permission; ``ask`` is the default and is not shown.
        self_compact: Whether the model may compact its own context in this session.
        tokens: Tokens sent and received, as the figures read.
        cache: The cache share, as it reads.
        speed: The generation speed, as it reads.
        ctx: How full the context window is, as it reads.
    """
    row = StatusRow(lead="  ")
    state_text = f"{icon} {label}" if label else icon
    row.add("state", "The activity icon and what is happening: ready, thinking, a tool running", state_text)
    row.add(
        "mode",
        "How much of the shell may run unasked; shown unless it is ask",
        "" if permission == "ask" else permission,
    )
    row.add(
        "self-compact",
        "Marks a session where the model may compact its own context",
        "self-compact" if self_compact else "",
    )
    row.gap()
    row.add("tokens", "Tokens sent and received in this session", tokens)
    row.add("cache", "The share of input the provider served from its cache", cache)
    row.add("speed", "How fast the model generates, in tokens per second", speed)
    row.add("ctx", "How much of the model's context window the last request filled", ctx)
    return row


def turn_line() -> Row:
    """Show the line a request ends on as the panel previews it: the program's own items on a plausible request."""
    samples = {
        "turn-time": "Processed for 12s",
        "turn-clock": "22:53",
        "turn-tokens": f"{ARROW_UP}12.3k {ARROW_DOWN}1.2k",
        "turn-cache": "87.0% cached",
        "turn-calls": "3 model calls",
        "turn-speed": "62 tok/s",
        "turn-tools": "5 tool calls, 1 failed",
    }
    row = Row(lead="  ")
    for name, summary in TURN_PARTS:
        row.add(name, summary, samples[name])
    return row


def status_right(width: int | None = None, *, exit_available: bool = True, tools_compact: bool = False) -> Row:
    """Build the initial shortcut slot, optionally fitted to the boot frame."""
    hints = shortcut_choices(exit_available=exit_available, tools_compact=tools_compact)
    row = Row(lead="  ", trail="  ")
    row.add("keys", "Rotating keyboard shortcuts", hints[0] if width is None else shortcut_slot(hints, width))
    return row
