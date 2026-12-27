"""Translate the raw Claude stream without turning provisional text into history."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from zettcode.harness import AssistantPreview, ReasoningPreview

PreviewUpdate = AssistantPreview | ReasoningPreview


class ClaudePreview:
    def __init__(self) -> None:
        self._message: str | None = None
        self._index: int | None = None
        self._block_kind: Literal["text", "thinking"] | None = None
        self._shown_kind: Literal["text", "thinking"] | None = None

    def committed(self) -> None:
        # The typed block can precede its raw block_stop. Do not reopen it on a late delta.
        self._index = None
        self._block_kind = None
        self._shown_kind = None

    def reset(self) -> PreviewUpdate | None:
        self._message = self._index = self._block_kind = None
        return self.clear()

    def clear(self) -> PreviewUpdate | None:
        kind = self._shown_kind
        if kind is None:
            return None
        self._shown_kind = None
        return AssistantPreview(None) if kind == "text" else ReasoningPreview(None)

    def see(self, event: Mapping[str, object], *, bound: bool) -> PreviewUpdate | None:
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
            self._message = self._index = self._block_kind = None
            return None
        index = event.get("index")
        if type(index) is not int or index < 0:
            return None
        if kind == "content_block_start":
            block = event.get("content_block")
            block_type = block.get("type") if isinstance(block, dict) else None
            if block_type in ("text", "thinking"):
                self._index = index
                self._block_kind = "text" if block_type == "text" else "thinking"
            else:
                self._index = None
                self._block_kind = None
            # A start snapshot is not a delta; the typed block will carry it.
            return self.clear()
        if index != self._index:
            return None
        if kind == "content_block_stop":
            self._index = None
            self._block_kind = None
        elif kind == "content_block_delta" and bound:
            delta = event.get("delta")
            if isinstance(delta, dict):
                if self._block_kind == "text" and delta.get("type") == "text_delta":
                    if isinstance(text := delta.get("text"), str) and text:
                        self._shown_kind = "text"
                        return AssistantPreview(text)
                elif self._block_kind == "thinking" and delta.get("type") == "thinking_delta":
                    if isinstance(thinking := delta.get("thinking"), str) and thinking:
                        self._shown_kind = "thinking"
                        return ReasoningPreview(thinking)
        return None
