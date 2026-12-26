"""ANSI differential renderer that writes only changed cell ranges."""

from __future__ import annotations

from base64 import b64encode
from collections import OrderedDict
from io import StringIO
from typing import TextIO

from .canvas import Canvas, _rust_core
from .color import ColorDepth, encode_style
from .image import CanvasImage, detect_graphics_protocol
from .style import Cell, Style

#: Synchronized output (DEC private mode 2026). A terminal that knows it holds back the screen from the first byte
#: after ``BEGIN_SYNC`` to the ``END_SYNC``, then shows the whole frame at once; one that does not know it ignores
#: the mode, as any terminal ignores a private mode it has no name for. Without it, a terminal may refresh while a
#: frame is half parsed, and a quick drag shows what the frame was in the middle of: the old place erased and the
#: new one not yet painted.
BEGIN_SYNC = "\x1b[?2026h"
END_SYNC = "\x1b[?2026l"
#: DECTCEM hide and show, the pair this renderer moves the cursor with.
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"

#: Stands for "no frame has been written yet", which no cursor position equals.
_UNKNOWN = object()

_SGR_CACHE: dict[tuple[Style, ColorDepth], str] = {}
_SGR_CACHE_LIMIT = 16384
#: Maximum Kitty uploaded image IDs kept in terminal GPU memory before evicting oldest.
_KITTY_UPLOAD_LIMIT = 32
#: Base64 payload chunk size for Kitty Graphics Protocol transfers.
_KITTY_CHUNK_SIZE = 4096


def _encode_kitty_upload(image_id: int, png_bytes: bytes) -> str:
    """Encode a Kitty Graphics Protocol chunked PNG upload (transmit-only, quiet mode)."""
    encoded = b64encode(png_bytes).decode("ascii")
    if len(encoded) <= _KITTY_CHUNK_SIZE:
        return f"\x1b_Ga=t,f=100,i={image_id},q=2;{encoded}\x1b\\"
    parts: list[str] = []
    for offset in range(0, len(encoded), _KITTY_CHUNK_SIZE):
        chunk = encoded[offset : offset + _KITTY_CHUNK_SIZE]
        more = 1 if offset + _KITTY_CHUNK_SIZE < len(encoded) else 0
        if offset == 0:
            parts.append(f"\x1b_Ga=t,f=100,i={image_id},q=2,m={more};{chunk}\x1b\\")
        else:
            parts.append(f"\x1b_Gm={more};{chunk}\x1b\\")
    return "".join(parts)


def _cached_encode_style(style: Style, depth: ColorDepth) -> str:
    """Return the cached SGR sequence for ``(style, depth)``."""
    key = (style, depth)
    sgr = _SGR_CACHE.get(key)
    if sgr is not None:
        return sgr
    if len(_SGR_CACHE) >= _SGR_CACHE_LIMIT:
        _SGR_CACHE.clear()
    sgr = encode_style(style, depth)
    _SGR_CACHE[key] = sgr
    return sgr


class DifferentialRenderer:
    """Write only changed cell ranges since the previous frame.

    The vocabulary is deliberately small: Erase in Display (``ED``), Cursor
    Position (``CUP``), Select Graphic Rendition (``SGR``), the cursor
    show/hide pair, and the begin/end of a synchronized update. Anything else
    would change a mode this renderer has no way to restore.

    A frame that paints something is one synchronized update, drawn with the
    cursor hidden and shown again where a widget wants it at the end, so a
    terminal that cannot hold the update back still does not show the cursor
    running across the cells as they are written.
    """

    def __init__(
        self,
        output: TextIO,
        *,
        color_depth: ColorDepth = ColorDepth.TRUECOLOR,
        image_protocol: str | None = None,
    ) -> None:
        """Write frames to ``output`` at the given colour depth.

        Args:
            output: Text stream to write ANSI to; a real terminal or a StringIO
                in tests.
            color_depth: How precisely colours may be encoded.
            image_protocol: Native graphics protocol override (``"kitty"``, ``"iterm2"``,
                ``"none"``), or ``None`` to auto-detect on real TTY streams.
        """
        self.output = output
        self.color_depth = color_depth
        self.previous: Canvas | None = None
        #: Where the cursor was left by the last frame (``None`` is hidden), or ``_UNKNOWN`` before any frame: a
        #: frame that changes no cell and wants the cursor where it already is has nothing to say.
        self._cursor: tuple[int, int] | None | object = _UNKNOWN
        self._image_protocol: str = detect_graphics_protocol(output) if image_protocol is None else image_protocol
        self._kitty_uploaded: OrderedDict[int, int] = OrderedDict()
        self._kitty_placed: dict[tuple[int, int, int, int, int], int] = {}
        self._kitty_next_pid: int = 1
        self._iterm_placed: tuple[tuple[int, int, int, int, int], ...] = ()
        self._iterm_osc_cache: OrderedDict[tuple[int, int, int], str] = OrderedDict()

    def reset(self) -> None:
        """Forget the previous frame so the next render repaints everything."""
        if self._image_protocol == "kitty" and (self._kitty_placed or self._kitty_uploaded):
            try:
                self.output.write("\x1b_Ga=d,d=a,q=2;\x1b\\")
                self.output.flush()
            except OSError:
                pass
        self._kitty_uploaded.clear()
        self._kitty_placed.clear()
        self._iterm_placed = ()
        self._iterm_osc_cache.clear()
        self.previous = None
        self._cursor = _UNKNOWN

    def render(self, canvas: Canvas, *, cursor: tuple[int, int] | None = None) -> None:
        """Emit only the cells that differ from the previous frame.

        Args:
            canvas: The frame to display.
            cursor: Cell to place the terminal cursor on, or ``None`` to hide it.
                A size change on canvas forces a full repaint regardless.
        """
        full = self.previous is None or (self.previous.width, self.previous.height) != (canvas.width, canvas.height)
        if canvas._rust is not None and (self.previous is None or self.previous._rust is not None):
            prev_rust = None if self.previous is None else self.previous._rust
            body, painted = _rust_core.render_diff(canvas._rust, prev_rust, int(self.color_depth))
            self._finish_frame(body, painted, canvas, cursor, full=full)
            return

        stream = StringIO()
        painted = False
        if full:
            # ED 2 erases the whole display. A resize renumbers every cell, so
            # diffing against the old frame would leave stale glyphs behind.
            stream.write("\x1b[2J")
            painted = True
        depth = self.color_depth
        for y, row in enumerate(canvas.cells):
            previous_row = None if full or self.previous is None else self.previous.cells[y]
            if previous_row is not None and previous_row == row:
                continue  # An untouched row costs no bytes at all.
            painted = True
            start, end = _changed_bounds(row, previous_row)
            # CUP carries a 1-based row and column; the canvas is 0-based.
            stream.write(f"\x1b[{y + 1};{start + 1}H")
            active_style: Style | None = None
            for cell in row[start : end + 1]:
                if cell.continuation:
                    continue  # The wide glyph's leading cell painted this column.
                cell_style = cell.style
                if cell_style is not active_style and cell_style != active_style:
                    # SGR is stateful, so it is emitted only where a run's style
                    # actually changes rather than once per cell.
                    stream.write(_cached_encode_style(cell_style, depth))
                    active_style = cell_style
                stream.write(cell.character or " ")
            # SGR 0 resets colour and attributes before the next CUP, so a run
            # cannot bleed past the row it belongs to.
            stream.write("\x1b[0m")
        self._finish_frame(stream.getvalue(), painted, canvas, cursor, full=full)

    def _rect_repainted(self, canvas: Canvas, img: CanvasImage, *, full: bool) -> bool:
        """Return whether the current frame's text diff wrote across ``img``'s rectangle."""
        if full or self.previous is None:
            return True
        if canvas._rust is not None and self.previous._rust is not None and hasattr(_rust_core, "rect_overlaps_diff"):
            return bool(
                _rust_core.rect_overlaps_diff(canvas._rust, self.previous._rust, img.x, img.y, img.cols, img.rows)
            )
        x_end = min(canvas.width, img.x + img.cols)
        y_end = min(canvas.height, img.y + img.rows)
        for y in range(max(0, img.y), y_end):
            row = canvas.cells[y]
            prev_row = self.previous.cells[y]
            if row == prev_row:
                continue
            start, end = _changed_bounds(row, prev_row)
            if start < x_end and end >= img.x:
                return True
        return False

    def _repaint_rect(self, canvas: Canvas, x: int, y: int, cols: int, rows: int) -> str:
        """Emit the cells of ``canvas`` inside ``[x, x+cols) x [y, y+rows)`` to clear a removed inline image."""
        x0 = max(0, x)
        x1 = min(canvas.width, x + cols)
        y0 = max(0, y)
        y1 = min(canvas.height, y + rows)
        if x0 >= x1 or y0 >= y1:
            return ""
        depth = self.color_depth
        out = StringIO()
        cells = canvas.cells
        for ry in range(y0, y1):
            row = cells[ry]
            start = x0
            while start > 0 and row[start].continuation:
                start -= 1
            end = x1 - 1
            while end + 1 < canvas.width and row[end + 1].continuation:
                end += 1
            out.write(f"\x1b[{ry + 1};{start + 1}H")
            active_style: Style | None = None
            for cell in row[start : end + 1]:
                if cell.continuation:
                    continue
                if cell.style is not active_style and cell.style != active_style:
                    out.write(_cached_encode_style(cell.style, depth))
                    active_style = cell.style
                out.write(cell.character or " ")
            out.write("\x1b[0m")
        return out.getvalue()

    def _emit_images(self, canvas: Canvas, *, painted: bool, full: bool) -> str:
        """Return native terminal graphics escape sequences for ``canvas.images``."""
        proto = self._image_protocol
        if proto not in ("kitty", "iterm2"):
            return ""
        images = canvas.images
        if proto == "kitty":
            desired: dict[tuple[int, int, int, int, int], CanvasImage] = {
                (img.image_id, img.x, img.y, img.cols, img.rows): img for img in images
            }
            in_use_ids = {k[0] for k in desired}
            out: list[str] = []
            # Remove only placements that scrolled, moved, or disappeared (d=p preserves uploaded image data).
            for key in list(self._kitty_placed):
                if key not in desired:
                    pid = self._kitty_placed.pop(key)
                    out.append(f"\x1b_Ga=d,d=p,i={key[0]},p={pid},q=2;\x1b\\")
            # Upload new image payloads and create any new placements (or restore after full ED2 screen clear).
            for key, img in desired.items():
                if key in self._kitty_placed and not full:
                    continue
                if img.image_id not in self._kitty_uploaded:
                    out.append(_encode_kitty_upload(img.image_id, img.png_bytes))
                    self._kitty_uploaded[img.image_id] = len(img.png_bytes)
                    self._kitty_uploaded.move_to_end(img.image_id)
                    if len(self._kitty_uploaded) > _KITTY_UPLOAD_LIMIT:
                        # Only evict uploaded image IDs that are NOT currently displayed on screen.
                        for candidate_id in list(self._kitty_uploaded):
                            if len(self._kitty_uploaded) <= _KITTY_UPLOAD_LIMIT:
                                break
                            if candidate_id not in in_use_ids:
                                self._kitty_uploaded.pop(candidate_id, None)
                                out.append(f"\x1b_Ga=d,d=I,i={candidate_id},q=2;\x1b\\")
                else:
                    self._kitty_uploaded.move_to_end(img.image_id)
                existing_pid = self._kitty_placed.get(key)
                if existing_pid is None:
                    pid = self._kitty_next_pid
                    self._kitty_next_pid = (self._kitty_next_pid % 0x7FFF_FFFF) + 1
                    self._kitty_placed[key] = pid
                else:
                    pid = existing_pid
                out.append(
                    f"\x1b[{img.y + 1};{img.x + 1}H"
                    f"\x1b_Ga=p,i={img.image_id},p={pid},c={img.cols},r={img.rows},C=1,q=2;\x1b\\"
                )
            return "".join(out)

        # iTerm2 / VS Code OSC 1337: emit only images that are new/moved OR whose cell rect was repainted in `body`.
        prev_keys = self._iterm_placed
        prev_set = set(prev_keys)
        desired_keys = tuple((img.image_id, img.x, img.y, img.cols, img.rows) for img in images)
        desired_set = set(desired_keys)
        self._iterm_placed = desired_keys
        chunks: list[str] = []
        cleared_rects: list[tuple[int, int, int, int]] = []
        if not full:
            # Repaint the cell rect of every removed/moved inline image before placing new ones so iTerm2 never
            # leaves behind stale or half-erased inline bitmap slices when underlying cells didn't all change.
            for old_key in prev_keys:
                if old_key not in desired_set:
                    _, ox, oy, ocols, orows = old_key
                    cleared_rects.append((ox, oy, ox + ocols, oy + orows))
                    chunks.append(self._repaint_rect(canvas, ox, oy, ocols, orows))
        for key, img in zip(desired_keys, images, strict=True):
            ix1, iy1 = img.x + img.cols, img.y + img.rows
            overlapped_clear = any(
                img.x < rx1 and ix1 > rx0 and img.y < ry1 and iy1 > ry0 for rx0, ry0, rx1, ry1 in cleared_rects
            )
            if (
                key in prev_set
                and not overlapped_clear
                and not (painted and self._rect_repainted(canvas, img, full=full))
            ):
                continue
            payload_key = (img.image_id, img.cols, img.rows)
            osc_body = self._iterm_osc_cache.get(payload_key)
            if osc_body is None:
                encoded = b64encode(img.png_bytes).decode("ascii")
                osc_body = (
                    f"\x1b]1337;File=inline=1;width={img.cols};height={img.rows};"
                    f"preserveAspectRatio=1;doNotMoveCursor=1;size={len(img.png_bytes)}:{encoded}\x07"
                )
                self._iterm_osc_cache[payload_key] = osc_body
                if len(self._iterm_osc_cache) > _KITTY_UPLOAD_LIMIT:
                    self._iterm_osc_cache.popitem(last=False)
            else:
                self._iterm_osc_cache.move_to_end(payload_key)
            chunks.append(f"\x1b[{img.y + 1};{img.x + 1}H{osc_body}")
        return "".join(chunks)

    def _finish_frame(
        self,
        body: str,
        painted: bool,
        canvas: Canvas,
        cursor: tuple[int, int] | None,
        *,
        full: bool = False,
    ) -> None:
        """Append native image overlays, cursor positioning, wrap in synchronized output, and flush."""
        image_ops = self._emit_images(canvas, painted=painted, full=full)
        if image_ops:
            body = f"{body}{image_ops}"
            painted = True
        tail = ""
        if cursor is None:
            # DECTCEM hide: no widget asked for the cursor this frame. A frame that painted hid it before the first
            # cell, so only a frame that painted nothing has to say so.
            if not painted:
                tail = HIDE_CURSOR
        else:
            x, y = cursor
            # Move first, then show: CUP on its own leaves the cursor hidden.
            tail = f"\x1b[{y + 1};{x + 1}H{SHOW_CURSOR}"
        if painted:
            # The cursor goes first, so a terminal that ignores the update still never shows it mid-frame; the
            # tail puts it back where a widget wants it.
            frame = f"{BEGIN_SYNC}{HIDE_CURSOR}{body}{tail}{END_SYNC}"
        elif cursor == self._cursor:
            # Nothing changed on the screen or at the cursor: there is nothing to send.
            self.previous = canvas
            return
        else:
            frame = f"{body}{tail}"
        self._cursor = cursor
        self.output.write(frame)
        self.output.flush()
        self.previous = canvas


def _changed_bounds(row: list[Cell], previous: list[Cell] | None) -> tuple[int, int]:
    """Return an inclusive column range that safely repaints every changed cell.

    Args:
        row: The row being painted.
        previous: The same row one frame earlier, or ``None`` when the frame is
            painted from scratch, in which case the whole row counts as changed.

    Returns:
        ``(start, end)``, both inclusive. The range is widened outward to whole
        glyphs, so it may cover cells that did not change; ``end < start`` means
        the rows are identical and nothing has to be painted.
    """
    length = len(row)
    if previous is None:
        return 0, length - 1

    start = 0
    while start < length and (row[start] is previous[start] or row[start] == previous[start]):
        start += 1
    if start == length:
        # An empty range keeps this a total function: a caller that forgot to
        # skip an identical row gets "nothing to paint" instead of an IndexError.
        return 0, -1
    end = length - 1
    while end > start and (row[end] is previous[end] or row[end] == previous[end]):
        end -= 1

    # A wide glyph occupies a leading cell plus one or more continuation cells.
    # Include its leader so replacing either half never leaves a stale terminal glyph.
    while start > 0 and (row[start].continuation or previous[start].continuation):
        start -= 1
    while end + 1 < length and (row[end + 1].continuation or previous[end + 1].continuation):
        end += 1
    return start, end
