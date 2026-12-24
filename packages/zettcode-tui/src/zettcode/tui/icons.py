"""Semantic icon sets for the terminal UI: Nerd Font (Codicons / Font Awesome / Octicons) and the 1-cell
Unicode fallback.

Every icon in both sets occupies exactly one terminal cell (``display_width == 1``) and avoids
Emoji_Presentation code points so terminal colour themes and column alignment stay exact.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

__all__ = [
    "ICON_SETS",
    "ICON_SET_NAMES",
    "NERD_FONT_SAFE_RANGES",
    "NERD_ICONS",
    "UNICODE_ICONS",
    "IconSet",
    "current_icons",
    "icons_named",
    "use_icons",
]


@dataclass(frozen=True, slots=True)
class IconSet:
    """Cohesive 1-cell icon vocabulary shared across sidebars, Bot panels, editors, and presenters."""

    name: str
    # Sidebar chrome & navigation
    workspaces: str
    bots: str
    bot: str
    folder: str
    folder_open: str
    root_folder: str
    root_folder_open: str
    pinned: str
    chevron_right: str
    chevron_down: str
    collapse_all: str
    expand_all: str
    edit: str
    close: str
    # Session states
    session: str
    session_active: str
    session_unread: str
    attention: str
    working: str
    # Bot roles
    bot_orchestrator: str
    bot_implementer: str
    bot_reviewer: str
    bot_debugger: str
    bot_maintainer: str
    # Bot tasks & right panel
    panel: str
    task_running: str
    task_pending: str
    task_completed: str
    task_failed: str
    task_cancelled: str
    branch: str
    hint_default: str

    def role_icon(self, role: str | None) -> str:
        """Return the icon for a Bot role slug, falling back to the default Bot icon."""
        slug = (role or "").strip().lower()
        if slug == "orchestrator":
            return self.bot_orchestrator
        if slug == "implementer":
            return self.bot_implementer
        if slug == "reviewer":
            return self.bot_reviewer
        if slug == "debugger":
            return self.bot_debugger
        if slug == "maintainer":
            return self.bot_maintainer
        return self.bot


#: Private-use code point ranges every mainstream Nerd Font build carries, kept at the conservative ceiling of
#: the releases older than 3.2.0: VS Code Codicons (``U+EA60..U+EBEB``, unchanged from v2.3.3 through v3.1.1),
#: Font Awesome 4.7 (``U+F000..U+F2E0``) and Octicons (``U+F400..U+F4A8``, the v2.3.3 block). Every private-use
#: glyph in :data:`NERD_ICONS` stays inside these ranges so the terminal never draws tofu: Nerd Fonts 3.2.0 added
#: ``nf-cod-sparkle`` (``U+EC10``), new Codicons past ``U+EBEB`` and Font Awesome glyphs through ``U+F2FF``,
#: none of which older builds carry, and ``nf-cod-sparkle`` rendered as ``[?]`` in the sidebar footer.
NERD_FONT_SAFE_RANGES: tuple[tuple[int, int], ...] = (
    (0xEA60, 0xEBEB),  # VS Code Codicons (through Nerd Fonts v3.1.1)
    (0xF000, 0xF2E0),  # Font Awesome 4.7
    (0xF400, 0xF4A8),  # Octicons (through Nerd Fonts v2.3.3)
)


#: Nerd Font icon set built from VS Code Codicons (U+EA60..U+EBEB), Font Awesome 4.7 (U+F0EB lightbulb),
#: the Octicon git-branch mark (U+F418, matching ``zettcode-git-status``), and the bold filled triangles
#: shared with :data:`UNICODE_ICONS`. Every private-use code point lies in a :data:`NERD_FONT_SAFE_RANGES`
#: block and every glyph lives in the BMP and measures 1 cell wide.
NERD_ICONS = IconSet(
    name="nerd",
    workspaces="\uebd2",  # nf-cod-layers
    bots="\ueb08",  # nf-cod-hubot
    bot="\ueb08",  # nf-cod-hubot
    folder="\uea83",  # nf-cod-folder
    folder_open="\ueaf7",  # nf-cod-folder_opened
    root_folder="\ueb46",  # nf-cod-root_folder
    root_folder_open="\ueb45",  # nf-cod-root_folder_opened
    pinned="\ueba0",  # nf-cod-pinned
    chevron_right="\u25b8",  # ▸
    chevron_down="\u25be",  # ▾
    collapse_all="\ueac5",  # nf-cod-collapse_all
    expand_all="\ueb95",  # nf-cod-expand_all
    edit="\uea73",  # nf-cod-edit
    close="\uea76",  # nf-cod-close
    session="\uea6b",  # nf-cod-comment
    session_active="\ueac7",  # nf-cod-comment_discussion
    session_unread="\u25cf",  # ●
    attention="\uea6c",  # nf-cod-warning
    working="\uea86",  # nf-cod-symbol_event
    bot_orchestrator="\ueb08",  # nf-cod-hubot
    bot_implementer="\ueac4",  # nf-cod-code
    bot_reviewer="\uea70",  # nf-cod-eye
    bot_debugger="\ueaaf",  # nf-cod-bug
    bot_maintainer="\ueb6d",  # nf-cod-tools
    panel="\ueab3",  # nf-cod-checklist
    task_running="\uea86",  # nf-cod-symbol_event
    task_pending="\ueb7c",  # nf-cod-watch
    task_completed="\ueba4",  # nf-cod-pass
    task_failed="\uea87",  # nf-cod-error
    task_cancelled="\ueabd",  # nf-cod-circle_slash
    branch="\uf418",  # nf-oct-git_branch
    hint_default="\uf0eb",  # nf-fa-lightbulb
)

#: Pure 1-cell Unicode fallback for terminals without a Nerd Font installed.
UNICODE_ICONS = IconSet(
    name="unicode",
    workspaces="\u2261",  # ≡
    bots="\u2726",  # ✦
    bot="\u2726",  # ✦
    folder="\u25ab",  # ▫
    folder_open="\u25aa",  # ▪
    root_folder="\u25ab",  # ▫
    root_folder_open="\u25aa",  # ▪
    pinned="\u2605",  # ★
    chevron_right="\u25b8",  # ▸
    chevron_down="\u25be",  # ▾
    collapse_all="\u2303",  # ⌃
    expand_all="\u2304",  # ⌄
    edit="\u270e",  # ✎
    close="\u00d7",  # ×
    session="\u25e6",  # ◦
    session_active="\u25c9",  # ◉
    session_unread="\u25cf",  # ●
    attention="!",
    working="\u2726",  # ✦
    bot_orchestrator="\u2726",  # ✦
    bot_implementer="\u25c6",  # ◆
    bot_reviewer="\u25ce",  # ◎
    bot_debugger="\u2316",  # ⌖
    bot_maintainer="\u2756",  # ❖
    panel="\u2756",  # ❖
    task_running="\u2726",  # ✦
    task_pending="\u25cc",  # ◌
    task_completed="\u2713",  # ✓
    task_failed="\u00d7",  # ×
    task_cancelled="\u2013",  # –
    branch="\u2442",  # ⑂
    hint_default="\u2726",  # ✦
)

#: Built-in icon sets indexed by config name.
ICON_SETS: dict[str, IconSet] = {
    "nerd": NERD_ICONS,
    "unicode": UNICODE_ICONS,
}

#: Canonical names accepted by ``[ui] icons``.
ICON_SET_NAMES: tuple[str, ...] = tuple(ICON_SETS)

_CURRENT_ICONS: ContextVar[IconSet] = ContextVar("zettcode_tui_icons", default=NERD_ICONS)


def icons_named(name: str | None) -> IconSet:
    """Return the built-in :class:`IconSet` for ``name`` (defaults to ``"nerd"`` when omitted).

    Raises:
        ValueError: When ``name`` is not one of :data:`ICON_SET_NAMES`.
    """
    if name is None:
        return NERD_ICONS
    key = name.strip().lower()
    if key in ICON_SETS:
        return ICON_SETS[key]
    choices = ", ".join(ICON_SET_NAMES)
    raise ValueError(f"Unknown icon set {name!r}; expected one of: {choices}")


def current_icons() -> IconSet:
    """Return the active :class:`IconSet` for the paint or presenter call in progress."""
    return _CURRENT_ICONS.get()


@contextmanager
def use_icons(icons: IconSet) -> Iterator[None]:
    """Bind ``icons`` as the active :class:`IconSet` for the duration of a render pass."""
    token = _CURRENT_ICONS.set(icons)
    try:
        yield
    finally:
        _CURRENT_ICONS.reset(token)
