"""Incremental terminal byte-stream decoder."""

from __future__ import annotations

import re

from ..core.events import MouseAction
from .events import EventType, InputEvent
from .keys import CONTROL_KEYS, KEY_SEQUENCES, csi_event, meta_csi, split_csi

# SGR mouse report: CSI < Cb ; Cx ; Cy M (press or motion) or m (release).
# Coordinates arrive 1-based, so the decoder subtracts one from each.
_MOUSE = re.compile(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])")

#: Longest-first key sequence table precomputed once so decoding never sorts per event.
_SORTED_KEY_SEQUENCES: tuple[tuple[bytes, str], ...] = tuple(
    sorted(KEY_SEQUENCES.items(), key=lambda item: len(item[0]), reverse=True)
)

#: An operating-system command, which is how a terminal answers a query.
_OSC = b"\x1b]"
#: A Kitty graphics protocol APC reply (``ESC _ G ... ESC \``).
_KITTY_APC = b"\x1b_G"
_APC_PREFIX = b"\x1b_"
#: A Device Control String introducer, used by XTVERSION replies (``ESC P > | ... ESC \``).
_DCS_PREFIX = b"\x1bP"
_DCS_VERSION = b"\x1bP>|"
#: Maximum length of a DCS XTVERSION reply before treating an unterminated sequence as malformed.
_DCS_MAX_LENGTH = 256

#: Focus reporting, asked for with DECSET 1004: ``CSI I`` means the window gained focus, ``CSI O`` that it lost it.
_FOCUS_IN = b"\x1b[I"
_FOCUS_OUT = b"\x1b[O"

#: Control characters a paste may keep: tab indents code and newline separates
#: it. Everything else — the carriage return a clipboard adds per line, a stray
#: escape, a bell — would be drawn as a broken line or walked over silently.
_PASTE_KEEP = {"\t", "\n"}


def _paste_text(payload: bytes) -> str:
    """Decode one bracketed-paste payload into text an editor can hold.

    Clipboard line endings are normalised to ``\\n`` and control characters
    other than tab and newline are dropped, so pasted code cannot depend on the
    terminal it came from.
    """
    text = payload.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    return "".join(character for character in text if character in _PASTE_KEEP or character.isprintable())


class InputDecoder:
    """Decode fragmented UTF-8, keyboard, paste, and SGR mouse input."""

    def __init__(self) -> None:
        """Start with an empty buffer."""
        self.buffer = bytearray()
        #: Whether a valid UTF-8 lead byte was already given one extra timeout for its continuation.
        self._deferred_lead = False

    def feed(self, data: bytes) -> list[InputEvent]:
        """Decode everything buffered, holding back a sequence that is still incomplete.

        Args:
            data: One raw read from the terminal; it may split a key sequence or
                a UTF-8 character anywhere, so the leftover stays in ``buffer``
                until the next call or ``flush_escape``.
        """
        if data:
            self._deferred_lead = False
        self.buffer.extend(data)
        events: list[InputEvent] = []
        buf = bytes(self.buffer)
        total = len(buf)
        offset = 0
        while offset < total:
            event, consumed, incomplete = self._next(buf, offset)
            if incomplete:
                break
            if consumed == 0:
                consumed = 1
            offset += consumed
            if event is not None:
                events.append(event)
        if offset:
            del self.buffer[:offset]
        return events

    def flush_escape(self) -> InputEvent | None:
        """Resolve a pending escape once the terminal's sequence timeout lapsed.

        One event at a time: a buffer holding several escapes gives one now, and the caller
        asks again until nothing is left.
        """
        if not self.buffer:
            return None
        data = bytes(self.buffer)
        if data[0] != 0x1B:
            # Some terminals (iTerm2's "Option key acts as Meta") send Alt by setting the
            # high bit of the byte instead of prefixing ESC: 0xDB is Option+[, 0xAC is
            # Option+,. A single such byte left on timeout is that Meta form, except when
            # it could be the lead byte of a multi-byte UTF-8 character still arriving: a
            # permuted / split UTF-8 stream must not turn into a synthetic Alt event. Leave
            # such a lead byte for one more timeout so a continuation can merge with it, and
            # only then fall back to Meta.
            if len(data) == 1:
                if _could_complete_utf8(data) and not self._deferred_lead:
                    self._deferred_lead = True
                    return None
                self._deferred_lead = False
                meta_key = _meta_ascii(data[0])
                self.buffer.clear()
                return InputEvent(EventType.KEY, key=meta_key, alt=True) if meta_key is not None else None
            if _could_complete_utf8(data):
                return None
            self._deferred_lead = False
            self.buffer.clear()
            return None
        if data.startswith(b"\x1b\x1b"):
            # Escape pressed more than once: the first is reported and the rest stays, so
            # each press is its own event. The caller asks again while anything is left.
            del self.buffer[:1]
            return InputEvent(EventType.KEY, key="escape")
        self.buffer.clear()
        # A reply cut off mid-sequence is a terminal that stopped talking, not the Escape
        # key followed by Alt-]: dropping it is the only reading that cannot type the
        # answer into the reader's draft. A bare ESC ] with no body at all is the one
        # exception — that is how a terminal without the kitty protocol spells Alt-].
        if data.startswith(_OSC):
            if data == _OSC:
                return InputEvent(EventType.KEY, key="]", alt=True)
            return None
        # An incomplete Kitty graphics APC reply dropped on timeout so it never types into a draft;
        # a bare ESC _ is Alt-_ as sent by terminals without the kitty keyboard protocol.
        if data.startswith(_KITTY_APC):
            return None
        if data == _APC_PREFIX:
            return InputEvent(EventType.KEY, key="_", alt=True)
        # An incomplete XTVERSION DCS reply dropped on timeout so it never types into a draft;
        # a bare ESC P is Alt+Shift+P as sent by terminals without the kitty keyboard protocol.
        if data.startswith(_DCS_VERSION):
            return None
        if data == _DCS_PREFIX:
            return InputEvent(EventType.KEY, key="P", alt=True)
        # "ESC <printable>" is how a terminal spells Alt-<key>; anything else
        # left over is the Escape key on its own.
        if len(data) >= 2 and 0x20 <= data[1] < 0x7F:
            return InputEvent(EventType.KEY, key="space" if data[1] == 0x20 else chr(data[1]), alt=True)
        return InputEvent(EventType.KEY, key="escape")

    def _next(self, buf: bytes | None = None, offset: int = 0) -> tuple[InputEvent | None, int, bool]:
        """Decode one event at ``offset``, reporting bytes consumed and whether more are needed."""
        if buf is None:
            buf = bytes(self.buffer)
            offset = 0
        # Fast path for SGR mouse bursts: match directly at ``offset`` without slicing ``buf``.
        if buf[offset] == 0x1B:
            mouse = _MOUSE.match(buf, offset)
            if mouse is not None:
                code = int(mouse.group(1))
                x = int(mouse.group(2))
                y = int(mouse.group(3))
                suffix = mouse.group(4)
                action = _mouse_action(code, suffix)
                return (
                    InputEvent(
                        EventType.MOUSE,
                        x=max(0, x - 1),
                        y=max(0, y - 1),
                        button=code & 3,  # low two bits: which button
                        action=action,
                        shift=bool(code & 4),  # bit 2
                        alt=bool(code & 8),  # bit 3, reported as "meta" by some terminals
                        control=bool(code & 16),  # bit 4
                    ),
                    mouse.end() - offset,
                    False,
                )
        data = buf if offset == 0 else buf[offset:]
        # Bracketed paste: 200~ opens the payload, 201~ closes it. Until the
        # closing guard arrives the payload is held back, so a paste containing
        # newlines or escape bytes is delivered whole rather than replayed.
        if data.startswith(b"\x1b[200~"):
            end = data.find(b"\x1b[201~", 6)
            if end < 0:
                return None, 0, True
            return (
                InputEvent(EventType.PASTE, text=_paste_text(data[6:end])),
                end + 6,
                False,
            )

        # Operating-system reply: ``ESC ]`` body, ended by BEL or by ST (ESC \).
        # The body belongs to whoever asked the question — it is stripped of its
        # framing and delivered as a REPLY, never decoded as keystrokes.
        if data.startswith(_OSC):
            bell = data.find(b"\x07", 2)
            terminator = data.find(b"\x1b\\", 2)
            if bell < 0 and terminator < 0:
                return None, 0, True
            if 0 <= bell and (terminator < 0 or bell < terminator):
                end, length = bell, 1
            else:
                end, length = terminator, 2
            return InputEvent(EventType.REPLY, text=data[2:end].decode("utf-8", "replace")), end + length, False

        # Kitty graphics protocol APC reply (``ESC _ G ... ESC \``): swallow completely so
        # acknowledgments like ``Gi=0;OK`` never leak into the draft, while preserving ``Alt+_``
        # (``ESC _`` followed by any byte other than ``G``) and subsequent keystrokes.
        if data.startswith(_APC_PREFIX):
            if len(data) == 2:
                return None, 0, True
            if data.startswith(_KITTY_APC):
                terminator = data.find(b"\x1b\\", 3)
                if terminator < 0:
                    return None, 0, True
                return None, terminator + 2, False
            return InputEvent(EventType.KEY, key="_", alt=True), 2, False

        # Device Control String XTVERSION reply (``ESC P > | ... ESC \``): deliver its body
        # (starting with ``>|``) as a REPLY, while preserving ``Alt+P`` (``ESC P`` followed by
        # any non-XTVERSION bytes) and subsequent keystrokes.
        if data.startswith(_DCS_PREFIX):
            if len(data) == 2:
                return None, 0, True
            if data[2] != ord(">"):
                return InputEvent(EventType.KEY, key="P", alt=True), 2, False
            if len(data) == 3:
                return None, 0, True
            if data[3] != ord("|"):
                return InputEvent(EventType.KEY, key="P", alt=True), 2, False
            terminator = data.find(b"\x1b\\", 4)
            if terminator >= 0:
                return (
                    InputEvent(EventType.REPLY, text=data[2:terminator].decode("utf-8", "replace")),
                    terminator + 2,
                    False,
                )
            # Guard against a broken/unterminated DCS swallowing subsequent keystrokes:
            # abort on any unexpected control byte (except a lone trailing ESC waiting for '\')
            # or once the body exceeds ``_DCS_MAX_LENGTH``.
            for index in range(4, len(data)):
                byte = data[index]
                if byte == 0x1B:
                    if index == len(data) - 1:
                        return None, 0, True
                    return None, index, False
                if byte < 0x20:
                    return None, index, False
            if len(data) > _DCS_MAX_LENGTH:
                return None, len(data), False
            return None, 0, True

        # Focus reporting arrives as bare ``CSI I`` / ``CSI O``, which the general control-sequence table has no name
        # for; read before it, so the window losing focus is an event and not silence.
        if data.startswith(_FOCUS_IN):
            return InputEvent(EventType.FOCUS, focused=True), len(_FOCUS_IN), False
        if data.startswith(_FOCUS_OUT):
            return InputEvent(EventType.FOCUS, focused=False), len(_FOCUS_OUT), False

        for sequence, key in _SORTED_KEY_SEQUENCES:
            if data.startswith(sequence):
                return InputEvent(EventType.KEY, key=key), len(sequence), False
            if sequence.startswith(data):
                return None, 0, True

        # Two escapes may be Alt on a cursor key, which is spelled with a second ESC in front,
        # so wait for the byte that says. Reading the first as Escape straight away would make
        # the result depend on where the stream happened to be cut — and Escape stops a request.
        if data == b"\x1b\x1b":
            return None, 0, True

        # Alt on a cursor key, before the general case below, which would read it as Escape
        # followed by the bare key.
        meta = meta_csi(data)
        if meta is not None:
            named, length = meta
            if named is None:
                return None, 0, True
            return InputEvent(EventType.KEY, key=named), length, False

        # The modified encoding: the key a terminal can only report after being asked,
        # like Shift-Enter, and the keys whose names the fixed table does not spell.
        # A complete sequence this program has no name for is consumed rather than
        # typed into the draft one byte at a time.
        csi = split_csi(data)
        if csi is not None:
            parameters, final, consumed = csi
            named, text = csi_event(parameters, final)
            if text is not None:
                return InputEvent(EventType.TEXT, text=text), consumed, False
            return (InputEvent(EventType.KEY, key=named) if named is not None else None), consumed, False

        first = data[0]
        if first in CONTROL_KEYS:
            return InputEvent(EventType.KEY, key=CONTROL_KEYS[first]), 1, False
        if first == 0x1B:
            if len(data) == 1:
                return None, 0, True
            if data[1] in (0x0A, 0x0D):
                return InputEvent(EventType.KEY, key="alt_enter"), 2, False
            if data[1] in (0x08, 0x7F):
                return InputEvent(EventType.KEY, key="alt_backspace"), 2, False
            if data[1] in CONTROL_KEYS and data[1] != 0x03:
                # Exempt 0x03 (Ctrl+C) so a rapid Esc + Ctrl+C abort sequence stays two cancel keys.
                ctrl_name = CONTROL_KEYS[data[1]]
                combined = f"ctrl_alt_{ctrl_name[5:]}" if ctrl_name.startswith("ctrl_") else f"alt_{ctrl_name}"
                return InputEvent(EventType.KEY, key=combined), 2, False
            if data[1] in (ord("["), ord("O")):
                # ``ESC [`` and ``ESC O`` may still grow into a control sequence
                # the tables do not list, so wait for the timeout rather than
                # guessing that the user pressed Alt with a bracket.
                return None, 0, True
            if 0x20 <= data[1] < 0x7F:
                return InputEvent(EventType.KEY, key="space" if data[1] == 0x20 else chr(data[1]), alt=True), 2, False
            return InputEvent(EventType.KEY, key="escape"), 1, False
        if first < 0x20:
            return None, 1, False

        length = _utf8_length(first)
        if len(data) < length:
            if any((byte & 0xC0) != 0x80 for byte in data[1:]):
                meta_key = _meta_ascii(first)
                if meta_key is not None:
                    return InputEvent(EventType.KEY, key=meta_key, alt=True), 1, False
            return None, 0, True
        try:
            text = data[:length].decode("utf-8")
        except UnicodeDecodeError:
            # iTerm2's "Option key acts as Meta" sets the high bit of an ASCII byte
            # instead of prefixing ESC: 0xAC is Option+, and 0xDB is Option+[. Such
            # a byte is not valid UTF-8, so read the printable ASCII it masks.
            meta_key = _meta_ascii(first)
            if meta_key is not None:
                return InputEvent(EventType.KEY, key=meta_key, alt=True), 1, False
            text = "�"
            length = 1
        return InputEvent(EventType.TEXT, text=text), length, False


def _meta_ascii(byte: int) -> str | None:
    """Return the printable ASCII key a high-bit Meta byte encodes, if any."""
    if not 0x80 <= byte <= 0xFF:
        return None
    masked = byte & 0x7F
    if masked == 0x20:
        return "space"
    return chr(masked) if 0x20 < masked < 0x7F else None


def _could_complete_utf8(data: bytes) -> bool:
    """Whether ``data`` is a prefix of a valid multi-byte UTF-8 character."""
    first = data[0]
    length = _utf8_length(first)
    if length == 1 or first < 0xC2 or first > 0xF4:
        return False
    return all((byte & 0xC0) == 0x80 for byte in data[1:length])


def _utf8_length(first: int) -> int:
    """Return the byte length of a UTF-8 sequence from its lead byte."""
    if first < 0x80:
        return 1
    if first & 0xE0 == 0xC0:
        return 2
    if first & 0xF0 == 0xE0:
        return 3
    if first & 0xF8 == 0xF0:
        return 4
    return 1


def _mouse_action(code: int, suffix: bytes) -> MouseAction:
    """Map an SGR mouse code and its suffix onto one action."""
    if code & 64:  # bit 6: wheel; bit 0 then picks up versus down
        return MouseAction.SCROLL_DOWN if code & 1 else MouseAction.SCROLL_UP
    if code & 32:  # bit 5: motion with a button held
        return MouseAction.MOVE
    return MouseAction.UP if suffix == b"m" else MouseAction.DOWN  # M presses, m releases
