"""Translate the raw Claude stream without turning provisional text into history."""

from collections.abc import Mapping

from zettcode.harness import AssistantPreview


class ClaudePreview:
    def __init__(self) -> None:
        self._message: str | None = None
        self._index: int | None = None
        self._shown = False

    def committed(self) -> None:
        # The typed block can precede its raw block_stop. Do not reopen it on a late delta.
        self._index = None
        self._shown = False

    def reset(self) -> AssistantPreview | None:
        self._message = self._index = None
        return self.clear()

    def clear(self) -> AssistantPreview | None:
        if not self._shown:
            return None
        self._shown = False
        return AssistantPreview(None)

    def see(self, event: Mapping[str, object], *, bound: bool) -> AssistantPreview | None:
        kind = event.get("type")
        if kind == "message_start":
            clear = self.reset()
            message = event.get("message")
            if isinstance(message, dict) and isinstance(ident := message.get("id"), str) and ident:
                self._message = ident
            return clear
        if self._message is None or event.get("message_id", self._message) != self._message:
            return None
        if kind == "message_stop":
            # The authoritative typed block may follow. Leave the preview in place for it.
            self._message = self._index = None
            return None
        index = event.get("index")
        if type(index) is not int or index < 0:
            return None
        if kind == "content_block_start":
            block = event.get("content_block")
            self._index = index if isinstance(block, dict) and block.get("type") == "text" else None
            # A start snapshot is not a delta; the typed block will carry it.
            return self.clear()
        if index != self._index:
            return None
        if kind == "content_block_stop":
            self._index = None
        elif kind == "content_block_delta" and bound:
            delta = event.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                if isinstance(text := delta.get("text"), str) and text:
                    self._shown = True
                    return AssistantPreview(text)
        return None
