"""The server's JSON events on an SSE stream."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any


def sse_frame(event: str, payload: Mapping[str, object]) -> bytes:
    """Write a named event with JSON data."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {body}\n\n".encode()


class SSEFrames:
    """Read complete events regardless of how the ASGI body was chunked."""

    def __init__(self) -> None:
        self._line = bytearray()
        self._event = b""
        self._data: list[bytes] = []

    def feed(self, chunk: bytes) -> Iterator[tuple[str, Any]]:
        lines = chunk.split(b"\n")
        for piece in lines[:-1]:
            self._line.extend(piece)
            line = bytes(self._line).removesuffix(b"\r")
            self._line.clear()
            if not line:
                event, data = self._event or b"message", self._data
                self._event, self._data = b"", []
                if data:
                    yield event.decode("utf-8"), json.loads(b"\n".join(data).decode("utf-8"))
            else:
                field, _, value = line.partition(b":")
                value = value.removeprefix(b" ")
                if field == b"event":
                    self._event = value
                elif field == b"data":
                    self._data.append(value)
        self._line.extend(lines[-1])

    def finish(self) -> None:
        """Reject a response that ended partway through a frame."""
        if self._line or self._event or self._data:
            raise ValueError("Incomplete stream event")
