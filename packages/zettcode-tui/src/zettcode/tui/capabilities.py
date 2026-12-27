"""Terminal capability detection used to pick conservative rendering options."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass

from .render.color import ColorDepth

#: What the modifier that sends ``alt``-prefixed keys is called on this machine: the Option key on a Mac, Alt
#: elsewhere. The same physical key sends the same bytes; only its name differs, and a hint that says "alt" to
#: someone looking at a key marked "option" is a hint they have to translate.
OPTION = "option" if sys.platform == "darwin" else "alt"

_TRUECOLOR_COLORTERM = {"truecolor", "24bit"}
_TRUECOLOR_TERM_PROGRAMS = frozenset(
    {
        "alacritty",
        "blackbox",
        "contour",
        "ghostty",
        "hyper",
        "iterm.app",
        "kitty",
        "konsole",
        "mintty",
        "rio",
        "tabby",
        "vscode",
        "warpterminal",
        "wezterm",
        "zed",
    }
)
_ANSI256_TERM_PROGRAMS = frozenset({"apple_terminal"})
_ANSI256_TERMS = frozenset({"xterm", "putty", "rxvt-unicode"})
_TRUECOLOR_TERM_MARKERS = ("kitty", "ghostty", "alacritty", "wezterm", "foot", "contour")
_BASIC_TERMS = frozenset({"ansi", "cons25", "linux", "vt52", "vt100", "vt220"})
_TRUECOLOR_ENV_FLAGS = (
    "WT_SESSION",
    "KITTY_WINDOW_ID",
    "GHOSTTY_RESOURCES_DIR",
    "WEZTERM_EXECUTABLE",
    "WEZTERM_PANE",
    "KONSOLE_VERSION",
    "ALACRITTY_SOCKET",
    "ALACRITTY_WINDOW_ID",
    "ITERM_SESSION_ID",
    "DOMTERM",
)
_VTE_TRUECOLOR_MIN = 3600
_VERSION_TOKEN_SPLIT = re.compile(r"[\s(/]")
_VTE_VERSION_REPLY = re.compile(r"^vte\s*\(\s*(\d+)\s*\)")
_MOTION_VARIABLES = ("ZETTCODE_REDUCED_MOTION", "NO_MOTION", "REDUCED_MOTION")


@dataclass(frozen=True, slots=True)
class TerminalIdentity:
    """Capabilities inferred from an active XTVERSION terminal reply.

    Attributes:
        color_depth: Colour depth the identified terminal supports, or ``None`` when suppressed.
        graphics_protocol: Native inline image protocol (``"kitty"``, ``"iterm2"``, or ``"none"``).
        sextants: Whether the terminal renders Unicode 13.0 sextants cleanly without contrast distortion.
    """

    color_depth: ColorDepth | None = None
    graphics_protocol: str = "none"
    sextants: bool = False


@dataclass(frozen=True, slots=True)
class TerminalCapabilities:
    """What the attached terminal can be trusted to render.

    Attributes:
        color_depth: Safest depth the environment advertises.
        unicode: The locale looks like it can encode UTF-8. Advisory for now: no
            widget switches to an ASCII glyph set when it is False.
        mouse: The terminal accepts mouse reporting. Advisory, like ``unicode``.
        bracketed_paste: The terminal wraps pastes in ``ESC[200~`` guards.
            Advisory as well; the decoder accepts them either way.
        width: Initial width guess in cells, replaced on the first resize.
        height: Initial height guess in cells.
    """

    color_depth: ColorDepth = ColorDepth.ANSI16
    unicode: bool = True
    mouse: bool = True
    bracketed_paste: bool = True
    width: int = 80
    height: int = 24

    @property
    def truecolor(self) -> bool:
        """Return whether the terminal can be trusted with 24-bit colour."""
        return self.color_depth is ColorDepth.TRUECOLOR


def detect_capabilities(environ: Mapping[str, str] | None = None) -> TerminalCapabilities:
    """Derive capabilities from environment variables.

    Everything here is a heuristic, so each default errs toward the option that
    still looks correct on a weaker terminal.

    Args:
        environ: Environment to read; defaults to ``os.environ`` and is
            injectable so tests can describe a terminal without owning one.
    """
    env = os.environ if environ is None else environ
    return TerminalCapabilities(
        color_depth=detect_color_depth(env),
        unicode=detect_unicode(env),
    )


def _in_tmux(env: Mapping[str, str], term_lower: str) -> bool:
    """Return whether the session runs inside tmux."""
    return bool(env.get("TMUX")) or term_lower.startswith("tmux")


def _in_screen(env: Mapping[str, str], term_lower: str) -> bool:
    """Return whether the session runs inside GNU screen (and not tmux)."""
    return not _in_tmux(env, term_lower) and (bool(env.get("STY")) or term_lower.startswith("screen"))


def _in_multiplexer(env: Mapping[str, str], term_lower: str) -> bool:
    """Return whether the session runs inside tmux or GNU screen."""
    return _in_tmux(env, term_lower) or _in_screen(env, term_lower)


def _vte_supports_truecolor(env: Mapping[str, str]) -> bool:
    """Return whether ``VTE_VERSION`` advertises a VTE release with 24-bit colour (>= 0.36)."""
    raw = env.get("VTE_VERSION", "").strip()
    if not raw:
        return False
    try:
        return int(raw) >= _VTE_TRUECOLOR_MIN
    except ValueError:
        return False


def detect_color_depth(environ: Mapping[str, str] | None = None) -> ColorDepth:
    """Return the safest color depth the environment advertises.

    Args:
        environ: Environment to read; defaults to ``os.environ``.
    """
    env = os.environ if environ is None else environ
    term_lower = env.get("TERM", "").strip().lower()
    if env.get("NO_COLOR") or term_lower == "dumb":
        return ColorDepth.MONO
    colorterm = env.get("COLORTERM", "").strip().lower()
    if colorterm in _TRUECOLOR_COLORTERM or "truecolor" in term_lower or "direct" in term_lower:
        return ColorDepth.TRUECOLOR
    if not _in_multiplexer(env, term_lower) and term_lower not in _BASIC_TERMS:
        if any(marker in term_lower for marker in _TRUECOLOR_TERM_MARKERS):
            return ColorDepth.TRUECOLOR
        term_program = env.get("TERM_PROGRAM", "").strip().lower()
        if term_program:
            if term_program in _TRUECOLOR_TERM_PROGRAMS:
                return ColorDepth.TRUECOLOR
            if term_program in _ANSI256_TERM_PROGRAMS:
                return ColorDepth.ANSI256
        else:
            if env.get("LC_TERMINAL", "").strip().lower() == "iterm2":
                return ColorDepth.TRUECOLOR
            if env.get("TERMINAL_EMULATOR", "").strip().lower().startswith("jetbrains"):
                return ColorDepth.TRUECOLOR
            if any(env.get(name) for name in _TRUECOLOR_ENV_FLAGS) or _vte_supports_truecolor(env):
                return ColorDepth.TRUECOLOR
        if term_lower in _ANSI256_TERMS:
            return ColorDepth.ANSI256
    if "256" in term_lower or colorterm:
        return ColorDepth.ANSI256
    return ColorDepth.ANSI16


def identify_terminal_version(
    version: str,
    environ: Mapping[str, str] | None = None,
) -> TerminalIdentity | None:
    """Derive terminal capabilities from an ``XTVERSION`` reply string, or ``None`` if unrecognized/unsafe.

    Honours explicit opt-outs (``NO_COLOR``, ``TERM=dumb``) and refuses to upgrade capabilities
    inside ``tmux`` / GNU ``screen`` multiplexers (whose own ``XTVERSION`` replies start with
    ``tmux`` or ``screen``, or whose environment indicates a multiplexer sits between ZettCode
    and the outer terminal).
    """
    env = os.environ if environ is None else environ
    term_lower = env.get("TERM", "").strip().lower()
    cleaned = version.strip().lower()
    if not cleaned:
        return None
    token = _VERSION_TOKEN_SPLIT.split(cleaned, maxsplit=1)[0]
    if _in_multiplexer(env, term_lower) or token in ("tmux", "screen"):
        return None
    if term_lower == "dumb":
        return None

    depth: ColorDepth | None = None if env.get("NO_COLOR") else ColorDepth.TRUECOLOR

    if token == "iterm2":
        return TerminalIdentity(color_depth=depth, graphics_protocol="iterm2", sextants=True)
    if token in ("kitty", "ghostty", "wezterm", "konsole"):
        return TerminalIdentity(color_depth=depth, graphics_protocol="kitty", sextants=True)
    if token in ("warpterminal", "warp"):
        return TerminalIdentity(color_depth=depth, graphics_protocol="kitty", sextants=False)
    if token in ("mintty", "tabby", "hyper"):
        return TerminalIdentity(color_depth=depth, graphics_protocol="iterm2", sextants=False)
    if token in ("foot", "rio"):
        return TerminalIdentity(color_depth=depth, graphics_protocol="none", sextants=True)
    if token in ("alacritty", "contour", "xterm.js"):
        return TerminalIdentity(color_depth=depth, graphics_protocol="none", sextants=False)
    if cleaned.startswith("windows terminal"):
        return TerminalIdentity(color_depth=depth, graphics_protocol="none", sextants=False)
    vte_match = _VTE_VERSION_REPLY.match(cleaned)
    if vte_match is not None and int(vte_match.group(1)) >= _VTE_TRUECOLOR_MIN:
        return TerminalIdentity(color_depth=depth, graphics_protocol="none", sextants=False)
    return None


def degraded_color_notice(
    color_depth: ColorDepth,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return a startup notice when colour output degraded below 256 colours, or ``None``.

    ``TRUECOLOR`` and ``ANSI256`` render the full palette with distinct surfaces and accents;
    ``ANSI16`` collapses dark surfaces to black and subtle accents to grey, and ``MONO``
    strips colour altogether.
    """
    if color_depth >= ColorDepth.ANSI256:
        return None
    env = os.environ if environ is None else environ
    term_lower = env.get("TERM", "").strip().lower()
    if color_depth is ColorDepth.MONO:
        no_color = bool(env.get("NO_COLOR"))
        dumb = term_lower == "dumb"
        if no_color and dumb:
            return (
                "color degraded to monochrome (NO_COLOR is set and TERM=dumb) \u2014 "
                "unset NO_COLOR and set TERM=xterm-256color for full color"
            )
        if no_color:
            return "color degraded to monochrome (NO_COLOR is set) \u2014 unset NO_COLOR for full color"
        if dumb:
            return (
                "color degraded to monochrome (TERM=dumb) \u2014 "
                "set TERM=xterm-256color (and optionally COLORTERM=truecolor) for full color"
            )
        return "color degraded to monochrome \u2014 set TERM=xterm-256color or COLORTERM=truecolor for full color"
    if _in_tmux(env, term_lower):
        return (
            "color degraded to 16 colors inside tmux \u2014 "
            "set TERM=tmux-256color (and COLORTERM=truecolor if tmux RGB is enabled) for full color"
        )
    if _in_screen(env, term_lower):
        return "color degraded to 16 colors inside screen \u2014 set TERM=screen-256color for full color"
    return "color degraded to 16 colors \u2014 set COLORTERM=truecolor or TERM=xterm-256color for full color"


def detect_unicode(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether the environment looks like it can encode UTF-8.

    Args:
        environ: Environment to read; defaults to ``os.environ``. An unset
            locale is treated as UTF-8 capable, because that is the common case
            on modern systems.
    """
    env = os.environ if environ is None else environ
    locale = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG", "")
    if locale:
        return "utf" in locale.lower()
    return True


def detect_reduced_motion(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether decorative animation should be suppressed.

    Args:
        environ: Environment to read; defaults to ``os.environ``. Any of
            ``_MOTION_VARIABLES`` being set to a non-empty value wins.
    """
    env = os.environ if environ is None else environ
    return any(env.get(name) for name in _MOTION_VARIABLES)
