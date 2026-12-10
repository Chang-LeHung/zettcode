"""Model choices and transcript projection for foreground harness turns."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from zettcode.sdk.harnesses import external_backends

if TYPE_CHECKING:
    from zettcode.harness import AssistantText, ToolCall, ToolOutcome

    from ..agent.conversation.transcript import Transcript


@dataclass(frozen=True, slots=True)
class ForegroundChoice:
    """A vendor alias, not a configured provider or a native ``ModelInfo``."""

    harness: str
    title: str
    model: str
    label: str

    @property
    def argument(self) -> str:
        """Distinguish this choice from a native model with the same bare name."""
        return f"{self.harness}:{self.model}"


def foreground_choices() -> tuple[ForegroundChoice, ...]:
    """Offer catalog models for adapters that can reopen a fixed-model conversation."""
    return tuple(
        ForegroundChoice(descriptor.id, descriptor.title, model.id, model.label)
        for descriptor in (backend.descriptor for backend in external_backends().values())
        if descriptor.capabilities.resume and descriptor.capabilities.select_model
        for model in descriptor.models
    )


def saved_choice(harness: str, model: str) -> ForegroundChoice:
    """Display a saved binding even when its catalog or model is gone."""
    backend = external_backends().get(harness)
    if backend is None:
        return ForegroundChoice(harness, harness, model, model)
    label = next((item.label for item in backend.descriptor.models if item.id == model), model)
    return ForegroundChoice(harness, backend.title, model, label)


def draw_event(transcript: Transcript, event: AssistantText | ToolCall | ToolOutcome) -> None:
    """Draw visible harness events without projecting them as native provider events."""
    from zettcode.harness import AssistantText, ToolCall
    from zettcode.plugin_api.entries import EntryStatus

    transcript.heard()
    if isinstance(event, AssistantText):
        transcript.append_answer(event.text)
    elif isinstance(event, ToolCall):
        transcript.start_tool(event.call_id, event.name, event.arguments)
    else:
        status = EntryStatus.FAILED if event.error else EntryStatus.COMPLETED
        transcript.complete_tool(event.call_id, event.text or "", status=status, wait=False)
