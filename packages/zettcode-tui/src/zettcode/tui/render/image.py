"""Terminal image rendering via Rust ``_tui_core`` with native graphics & Chafa Unicode fallback.

Supports two complementary rendering tiers:
1. **Native pixel-perfect protocols** (Kitty Graphics Protocol on Ghostty / Kitty / WezTerm /
   Konsole / Warp; iTerm2 OSC 1337 on iTerm2 / VS Code / Tabby / Hyper / mintty) using
   Retina-scaled PNGs prepared in Rust and placed cleanly by :class:`DifferentialRenderer`.
2. **Chafa-style 4x6 (24-subpixel) Unicode Symbols** combining Unicode 13.0 2x3 Sextants
   (``U+1FB00..U+1FB3B``), Smooth Block Diagonals (``U+1FB3C..U+1FB51``), 2x2 Quadrants
   (``▘▝▀▖▌▞▛``), and Eighth-bars (``▁▃▅▇▎▊``) with perceptual variance minimization and
   Lanczos3 resampling for plain terminals, tmux, SSH, partial scroll, overlays, and tests.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from .style import Span, Style, TextLine

try:
    from . import _tui_core as _rust_core  # type: ignore[attr-defined]
except ImportError:
    _rust_core = None

#: Maximum raw image file / payload size decoded for terminal display (10 MiB).
MAX_IMAGE_BYTES = 10 * 1024 * 1024
#: Maximum number of rendered image previews kept in the bounded LRU cache.
_CACHE_LIMIT = 64


@dataclass(frozen=True, slots=True)
class ImagePlacement:
    """Native pixel payload and grid footprint attached to a rendered image block."""

    image_id: int
    cols: int
    rows: int
    png_bytes: bytes
    px_width: int = 0
    px_height: int = 0


@dataclass(frozen=True, slots=True)
class CanvasImage:
    """One native terminal image placement anchored at screen coordinates ``(x, y)``.

    When partially scrolled past the top or bottom of a viewport, ``src_row_start`` and
    ``src_row_count`` identify the visible slice out of ``total_rows`` so native protocols
    crop the image smoothly instead of flashing back to Unicode symbols.
    """

    image_id: int
    x: int
    y: int
    cols: int
    rows: int
    png_bytes: bytes
    px_width: int = 0
    px_height: int = 0
    src_row_start: int = 0
    src_row_count: int = 0
    total_rows: int = 0


@dataclass(frozen=True, slots=True)
class RenderedImage:
    """One terminal-ready image preview with its original pixel dimensions."""

    orig_width: int
    orig_height: int
    lines: tuple[TextLine, ...]
    byte_size: int = 0
    placement: ImagePlacement | None = None


_IMAGE_CACHE: OrderedDict[tuple[object, ...], RenderedImage] = OrderedDict()
_INLINE_IMAGES_ENABLED: bool = True
_PROBED_GRAPHICS_PROTOCOL: str | None = None
_PROBED_SEXTANTS: bool | None = None
_IMAGE_CAPABILITY_EPOCH: int = 0

_KITTY_TERM_PROGRAMS = frozenset({"ghostty", "wezterm", "warpterminal", "kitty", "konsole"})
_ITERM_TERM_PROGRAMS = frozenset({"iterm.app", "vscode", "tabby", "hyper", "mintty"})
# Only terminals that BOTH procedurally render Unicode 13.0 Symbols for Legacy Computing
# (U+1FB00..U+1FB67) edge-to-edge AND never distort them with contrast-ratio rewriting.
# Notably, xterm.js-based terminals (VS Code, Cursor, Tabby, Hyper) apply
# `minimumContrastRatio` (4.5 by default in VS Code) to U+1FB00..U+1FB67 while exempting
# standard Block Elements (U+2580..U+259F); Alacritty/Warp/Terminal.app rely on fonts
# that often lack or misalign U+1FB00..U+1FB67. Those stay on universal 2x2 Quadrants.
_SEXTANT_TERM_PROGRAMS = frozenset(
    {
        "ghostty",
        "iterm.app",
        "wezterm",
        "kitty",
        "konsole",
        "rio",
        "foot",
    }
)
_SEXTANT_TERM_MARKERS = ("kitty", "ghostty", "wezterm", "foot")


def inline_images_enabled() -> bool:
    """Return whether inline terminal image previews are currently enabled."""
    return _INLINE_IMAGES_ENABLED


def set_inline_images_enabled(enabled: bool) -> None:
    """Enable or disable inline terminal image previews at runtime."""
    global _INLINE_IMAGES_ENABLED, _IMAGE_CAPABILITY_EPOCH
    flag = bool(enabled)
    if flag != _INLINE_IMAGES_ENABLED:
        _INLINE_IMAGES_ENABLED = flag
        _IMAGE_CAPABILITY_EPOCH += 1


def image_capability_epoch() -> int:
    """Return a monotonic counter that bumps whenever probed image capabilities or toggle change."""
    return _IMAGE_CAPABILITY_EPOCH


def set_probed_image_capabilities(
    *,
    protocol: str | None,
    sextants: bool | None,
    output: object | None = None,
) -> bool:
    """Record image capabilities discovered via active terminal probing (e.g. ``XTVERSION``).

    Passing ``None`` clears a probed value (used on runner shutdown and between tests).
    Only bumps :func:`image_capability_epoch` and returns ``True`` when the *effective*
    graphics protocol or sextant support actually changes, so a local launch whose
    environment already identified the terminal never incurs a redundant cache wipe or repaint.
    """
    global _PROBED_GRAPHICS_PROTOCOL, _PROBED_SEXTANTS, _IMAGE_CAPABILITY_EPOCH
    normalized_protocol = protocol if protocol in ("kitty", "iterm2", "none") else None
    normalized_sextants = None if sextants is None else bool(sextants)
    before = (detect_graphics_protocol(output), supports_unicode_sextants())
    _PROBED_GRAPHICS_PROTOCOL = normalized_protocol
    _PROBED_SEXTANTS = normalized_sextants
    after = (detect_graphics_protocol(output), supports_unicode_sextants())
    if after == before:
        return False
    _IMAGE_CAPABILITY_EPOCH += 1
    return True


def detect_graphics_protocol(output: object | None = None) -> str:
    """Detect whether the active terminal supports ``"kitty"``, ``"iterm2"``, or ``"none"``.

    Honors ``ZETTCODE_IMAGE_PROTOCOL`` (``kitty``, ``iterm2``, ``unicode``/``none``, ``auto``).
    Non-TTY streams (tests, pipes, SVG renders) and multiplexers (``TMUX`` / ``STY``) default
    to ``"none"`` so escape sequences never leak into unsupported environments.
    iTerm2 uses its native ``OSC 1337`` protocol (binding images directly to grid cells with
    top-down Rust cropping, avoiding iTerm2's Kitty parser quirks such as inverted Y-crop,
    stale placement overlap, and leaked ``Gi=0;OK`` replies).
    """
    override = os.environ.get("ZETTCODE_IMAGE_PROTOCOL", "").strip().lower()
    if override in ("none", "unicode", "off", "0", "false"):
        return "none"
    if override in ("kitty", "iterm2"):
        return override

    stream = sys.stdout if output is None else output
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return "none"
    try:
        if not isatty():
            return "none"
    except OSError:
        return "none"

    # Inside tmux / GNU screen, raw graphics sequences require explicit passthrough setup.
    if os.environ.get("TMUX") or os.environ.get("STY"):
        return "none"

    # Prefer explicit TERM_PROGRAM first so a terminal launched from inside another terminal
    # (e.g. VS Code or Alacritty launched from Ghostty/Kitty) is not misidentified via inherited
    # parent environment variables like GHOSTTY_RESOURCES_DIR or KITTY_WINDOW_ID.
    term_program = os.environ.get("TERM_PROGRAM", "").strip().lower()
    if term_program:
        if term_program in _KITTY_TERM_PROGRAMS:
            return "kitty"
        if term_program in _ITERM_TERM_PROGRAMS:
            return "iterm2"
        return "none"

    # When TERM_PROGRAM is unset, check explicit TERM / terminal-family markers before inherited
    # parent variables (e.g. Alacritty, GNOME Terminal/VTE, or Windows Terminal launched from Kitty/Ghostty).
    term = os.environ.get("TERM", "").strip().lower()
    if "alacritty" in term or "foot" in term or term in ("linux", "dumb"):
        return "none"
    if "kitty" in term or "ghostty" in term:
        return "kitty"
    if os.environ.get("VTE_VERSION") or os.environ.get("WT_SESSION"):
        return "none"

    if os.environ.get("KITTY_WINDOW_ID") or os.environ.get("GHOSTTY_RESOURCES_DIR"):
        return "kitty"
    if os.environ.get("KONSOLE_VERSION"):
        return "kitty"
    if os.environ.get("LC_TERMINAL", "").strip().lower() == "iterm2":
        return "iterm2"
    if not term.startswith(("tmux", "screen")) and _PROBED_GRAPHICS_PROTOCOL in ("kitty", "iterm2"):
        return _PROBED_GRAPHICS_PROTOCOL
    return "none"


def supports_unicode_sextants() -> bool:
    """Return whether Unicode 13.0 Sextants & Smooth Diagonals should be emitted in symbol mode.

    Honors ``ZETTCODE_IMAGE_SYMBOLS`` (``sextants``/``chafa`` vs ``quadrants``/``blocks``).
    Uses a strict allowlist of modern GPU terminals that procedurally draw ``U+1FB00..U+1FB6B``
    edge-to-edge without contrast-ratio distortion. xterm.js terminals (VS Code, Cursor, Tabby,
    Hyper), Alacritty, Warp, Windows Terminal, Apple Terminal.app, tmux, and non-TTY streams
    safely use universal Block Elements (``U+2580..U+259F``), which xterm.js exempts from
    ``minimumContrastRatio`` and every monospace font supports.
    """
    override = os.environ.get("ZETTCODE_IMAGE_SYMBOLS", "").strip().lower()
    if override in ("quadrants", "blocks", "basic", "off", "0", "false"):
        return False
    if override in ("sextants", "chafa", "full", "on", "1", "true"):
        return True
    if os.environ.get("TMUX") or os.environ.get("STY"):
        return False
    # Check explicit TERM_PROGRAM first so child terminals (e.g. VS Code launched from Ghostty/Kitty)
    # do not inherit sextant eligibility from a parent terminal's env vars.
    term_program = os.environ.get("TERM_PROGRAM", "").strip().lower()
    if term_program:
        return term_program in _SEXTANT_TERM_PROGRAMS
    # When TERM_PROGRAM is unset, corroborate against explicit TERM / VTE / Windows Terminal markers
    # so terminals that don't set TERM_PROGRAM (Alacritty, GNOME Terminal, xterm, WT) aren't fooled by
    # inherited parent env vars like KITTY_WINDOW_ID or GHOSTTY_RESOURCES_DIR.
    term = os.environ.get("TERM", "").strip().lower()
    if "alacritty" in term or term in ("linux", "dumb"):
        return False
    if any(marker in term for marker in _SEXTANT_TERM_MARKERS):
        return True
    if os.environ.get("VTE_VERSION") or os.environ.get("WT_SESSION"):
        return False
    if (
        os.environ.get("KITTY_WINDOW_ID")
        or os.environ.get("GHOSTTY_RESOURCES_DIR")
        or os.environ.get("KONSOLE_VERSION")
    ):
        return True
    if os.environ.get("LC_TERMINAL", "").strip().lower() == "iterm2":
        return True
    if not term.startswith(("tmux", "screen")) and _PROBED_SEXTANTS is not None:
        return _PROBED_SEXTANTS
    return False


def image_rendering_available() -> bool:
    """Return whether the native Rust image decoder/encoder is loaded."""
    return _rust_core is not None and hasattr(_rust_core, "render_image_halfblocks")


def fit_image_box(
    available_cols: int,
    *,
    expanded: bool = False,
    terminal_height: int | None = None,
) -> tuple[int, int]:
    """Compute adaptive ``(max_cols, max_rows)`` for a terminal viewport width and height.

    Small terminals receive compact previews so prose remains readable; wider and taller
    terminals get progressively crisper previews while still capping height so huge images
    never flood the screen.
    """
    usable = max(8, available_cols)
    if terminal_height is None:
        try:
            height = shutil.get_terminal_size((120, 44)).lines if sys.stdout.isatty() else 44
        except OSError:
            height = 44
    else:
        height = terminal_height

    if usable < 44:
        max_cols = min(usable, 36 if expanded else 28)
        base_rows = 12 if expanded else 7
    elif usable < 88:
        max_cols = min(usable, 52 if expanded else 38)
        base_rows = 16 if expanded else 10
    elif usable < 130:
        max_cols = min(usable, 64 if expanded else 46)
        base_rows = 20 if expanded else 12
    else:
        max_cols = min(usable, 76 if expanded else 54)
        base_rows = 22 if expanded else 14

    # Respect terminal height too: cap at ~50% when expanded and ~30% for the default inline
    # preview so read images resize cleanly and never swallow the transcript viewport.
    height_cap = max(6, int(max(12, height) * (0.50 if expanded else 0.30)))
    max_rows = min(base_rows, height_cap)
    return max_cols, max_rows


def _to_text_lines(
    raw_rows: list[list[tuple[str, str, str | None]]],
) -> tuple[TextLine, ...]:
    lines: list[TextLine] = []
    for row in raw_rows:
        spans = tuple(Span(text, Style(foreground=fg, background=bg)) for text, fg, bg in row)
        lines.append(TextLine(spans))
    return tuple(lines)


def _stable_image_id(seed: bytes) -> int:
    """Return a positive 31-bit non-zero image id suitable for Kitty graphics protocol."""
    val = int.from_bytes(hashlib.blake2b(seed, digest_size=4).digest(), "big") & 0x7FFF_FFFF
    return val if val != 0 else 1


def _cache_get(key: tuple[object, ...]) -> RenderedImage | None:
    hit = _IMAGE_CACHE.get(key)
    if hit is not None:
        _IMAGE_CACHE.move_to_end(key)
    return hit


def _cache_put(key: tuple[object, ...], value: RenderedImage) -> None:
    _IMAGE_CACHE[key] = value
    _IMAGE_CACHE.move_to_end(key)
    while len(_IMAGE_CACHE) > _CACHE_LIMIT:
        _IMAGE_CACHE.popitem(last=False)


def render_image_bytes(
    data: bytes,
    *,
    max_cols: int,
    max_rows: int,
    background: str | None = None,
    include_native: bool | None = None,
    sextants: bool | None = None,
) -> RenderedImage | None:
    """Decode ``data`` (PNG/JPEG/GIF/WebP) in Rust and return cached preview lines (+ optional native PNG)."""
    if not _INLINE_IMAGES_ENABLED or not image_rendering_available() or not data or len(data) > MAX_IMAGE_BYTES:
        return None
    cols = max(1, int(max_cols))
    rows = max(1, int(max_rows))
    proto = detect_graphics_protocol()
    want_native = (proto != "none") if include_native is None else bool(include_native)
    prefer_jpeg = proto == "iterm2"
    use_sextants = supports_unicode_sextants() if sextants is None else bool(sextants)
    digest = hashlib.blake2b(data, digest_size=16).digest()
    key = ("bytes", digest, len(data), cols, rows, background, want_native, prefer_jpeg, use_sextants)
    if (cached := _cache_get(key)) is not None:
        return cached
    try:
        orig_w, orig_h, raw_rows = _rust_core.render_image_halfblocks(data, cols, rows, background, use_sextants)
    except BaseException as exc:  # noqa: BLE001 - guard against Rust ValueError/PanicException
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return None
    placement: ImagePlacement | None = None
    if want_native and hasattr(_rust_core, "prepare_terminal_image_png"):
        try:
            _, _, cell_cols, cell_rows, px_w, px_h, png_bytes = _rust_core.prepare_terminal_image_png(
                data, cols, rows, prefer_jpeg
            )
            placement = ImagePlacement(
                image_id=_stable_image_id(digest + f":{cell_cols}x{cell_rows}".encode()),
                cols=int(cell_cols),
                rows=int(cell_rows),
                png_bytes=bytes(png_bytes),
                px_width=int(px_w),
                px_height=int(px_h),
            )
        except BaseException as exc:  # noqa: BLE001 - keep symbol preview if native payload prep fails
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            placement = None
    result = RenderedImage(
        orig_width=int(orig_w),
        orig_height=int(orig_h),
        lines=_to_text_lines(raw_rows),
        byte_size=len(data),
        placement=placement,
    )
    _cache_put(key, result)
    return result


def render_image_file(
    path: Path | str,
    *,
    max_cols: int,
    max_rows: int,
    background: str | None = None,
    include_native: bool | None = None,
    sextants: bool | None = None,
) -> RenderedImage | None:
    """Read an image file in Rust (capped at 10 MiB) and return cached preview lines (+ optional native PNG)."""
    if not _INLINE_IMAGES_ENABLED or not image_rendering_available():
        return None
    try:
        resolved = Path(path).expanduser()
        stat = resolved.stat()
    except OSError:
        return None
    if not resolved.is_file() or stat.st_size <= 0 or stat.st_size > MAX_IMAGE_BYTES:
        return None
    cols = max(1, int(max_cols))
    rows = max(1, int(max_rows))
    proto = detect_graphics_protocol()
    want_native = (proto != "none") if include_native is None else bool(include_native)
    prefer_jpeg = proto == "iterm2"
    use_sextants = supports_unicode_sextants() if sextants is None else bool(sextants)
    key = (
        "file",
        str(resolved),
        stat.st_mtime_ns,
        stat.st_size,
        cols,
        rows,
        background,
        want_native,
        prefer_jpeg,
        use_sextants,
    )
    if (cached := _cache_get(key)) is not None:
        return cached
    try:
        orig_w, orig_h, raw_rows = _rust_core.render_image_file_halfblocks(
            str(resolved), cols, rows, background, use_sextants
        )
    except BaseException as exc:  # noqa: BLE001 - guard against Rust ValueError/PanicException
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return None
    placement: ImagePlacement | None = None
    if want_native and hasattr(_rust_core, "prepare_terminal_image_file_png"):
        try:
            _, _, cell_cols, cell_rows, px_w, px_h, png_bytes = _rust_core.prepare_terminal_image_file_png(
                str(resolved), cols, rows, prefer_jpeg
            )
            seed = f"{resolved}:{stat.st_mtime_ns}:{stat.st_size}:{cell_cols}x{cell_rows}".encode()
            placement = ImagePlacement(
                image_id=_stable_image_id(seed),
                cols=int(cell_cols),
                rows=int(cell_rows),
                png_bytes=bytes(png_bytes),
                px_width=int(px_w),
                px_height=int(px_h),
            )
        except BaseException as exc:  # noqa: BLE001 - keep symbol preview if native payload prep fails
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            placement = None
    result = RenderedImage(
        orig_width=int(orig_w),
        orig_height=int(orig_h),
        lines=_to_text_lines(raw_rows),
        byte_size=stat.st_size,
        placement=placement,
    )
    _cache_put(key, result)
    return result


def format_image_size(byte_size: int) -> str:
    """Format an image byte count compactly for captions."""
    if byte_size >= 1024 * 1024:
        return f"{byte_size / (1024 * 1024):.1f} MB"
    if byte_size >= 1024:
        return f"{byte_size / 1024:.1f} KB"
    return f"{byte_size} B"
