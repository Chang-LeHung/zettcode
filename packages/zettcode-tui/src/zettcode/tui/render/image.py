"""Terminal image rendering via the Rust ``_tui_core`` half-block encoder.

Images are decoded and downscaled in Rust under strict byte and pixel limits, sized
adaptively for the current terminal viewport, alpha-composited over the active theme
background, and returned as cached :class:`TextLine` objects using truecolor half-blocks
(``▀`` and ``█``). When the native Rust extension is absent or an image exceeds the
safety bounds, helpers return ``None`` or a clean metadata caption instead of failing.
"""

from __future__ import annotations

import hashlib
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
class RenderedImage:
    """One terminal-ready half-block image preview with its original pixel dimensions."""

    orig_width: int
    orig_height: int
    lines: tuple[TextLine, ...]
    byte_size: int = 0


_IMAGE_CACHE: OrderedDict[tuple[object, ...], RenderedImage] = OrderedDict()


def image_rendering_available() -> bool:
    """Return whether the native Rust image decoder/encoder is loaded."""
    return _rust_core is not None and hasattr(_rust_core, "render_image_halfblocks")


def fit_image_box(
    available_cols: int,
    *,
    expanded: bool = False,
    terminal_height: int = 36,
) -> tuple[int, int]:
    """Compute adaptive ``(max_cols, max_rows)`` for a terminal viewport width and height.

    Small terminals receive compact previews so prose remains readable; wider terminals
    get progressively crisper previews while still capping height so huge images never
    flood the screen.
    """
    usable = max(8, available_cols)
    if usable < 44:
        max_cols = usable
        base_rows = 12 if expanded else 7
    elif usable < 88:
        max_cols = min(usable, 64 if expanded else 48)
        base_rows = 20 if expanded else 11
    elif usable < 130:
        max_cols = min(usable, 84 if expanded else 58)
        base_rows = 26 if expanded else 13
    else:
        max_cols = min(usable, 104 if expanded else 68)
        base_rows = 30 if expanded else 15

    # Respect terminal height too: cap at ~60% when expanded and ~35% when compact preview.
    height_cap = max(6, int(max(12, terminal_height) * (0.60 if expanded else 0.35)))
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
) -> RenderedImage | None:
    """Decode ``data`` (PNG/JPEG/GIF/WebP) in Rust and return cached half-block lines, or ``None``."""
    if not image_rendering_available() or not data or len(data) > MAX_IMAGE_BYTES:
        return None
    cols = max(1, int(max_cols))
    rows = max(1, int(max_rows))
    digest = hashlib.blake2b(data, digest_size=16).digest()
    key = ("bytes", digest, len(data), cols, rows, background)
    if (cached := _cache_get(key)) is not None:
        return cached
    try:
        orig_w, orig_h, raw_rows = _rust_core.render_image_halfblocks(data, cols, rows, background)
    except (ValueError, RuntimeError):
        return None
    result = RenderedImage(
        orig_width=int(orig_w),
        orig_height=int(orig_h),
        lines=_to_text_lines(raw_rows),
        byte_size=len(data),
    )
    _cache_put(key, result)
    return result


def render_image_file(
    path: Path | str,
    *,
    max_cols: int,
    max_rows: int,
    background: str | None = None,
) -> RenderedImage | None:
    """Read an image file in Rust (capped at 10 MiB) and return cached half-block lines, or ``None``."""
    if not image_rendering_available():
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
    key = ("file", str(resolved), stat.st_mtime_ns, stat.st_size, cols, rows, background)
    if (cached := _cache_get(key)) is not None:
        return cached
    try:
        orig_w, orig_h, raw_rows = _rust_core.render_image_file_halfblocks(str(resolved), cols, rows, background)
    except (ValueError, RuntimeError, OSError):
        return None
    result = RenderedImage(
        orig_width=int(orig_w),
        orig_height=int(orig_h),
        lines=_to_text_lines(raw_rows),
        byte_size=stat.st_size,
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
