"""Model choices and transcript projection for foreground harness turns."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from os import name as os_name
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.sdk.harnesses import ExternalBackend, external_backends

if TYPE_CHECKING:
    from collections.abc import Callable

    from zettcode.harness import VisibleEvent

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


def codex_workspace_write_supported() -> bool:
    """Share the platform gate for the draft default and the explicit switch."""
    return os_name == "posix"


def _foreground_backends() -> tuple[ExternalBackend, ...]:
    return tuple(
        backend
        for backend in external_backends().values()
        if backend.descriptor.capabilities.resume and backend.descriptor.capabilities.select_model
    )


def foreground_choices() -> tuple[ForegroundChoice, ...]:
    """Read only the static catalogs, without starting vendor discovery."""
    return tuple(
        ForegroundChoice(backend.descriptor.id, backend.title, model.id, model.label)
        for backend in _foreground_backends()
        for model in backend.descriptor.models
    )


async def discover_foreground_choices(workspace: Path) -> tuple[tuple[ForegroundChoice, ...], bool]:
    """Read the catalogs and report whether any optional probe fell back."""
    backends = _foreground_backends()
    catalogs = await asyncio.gather(*(backend.discover_models(workspace) for backend in backends))
    choices = tuple(
        ForegroundChoice(backend.descriptor.id, backend.title, model.id, model.label)
        for backend, (catalog, _) in zip(backends, catalogs, strict=True)
        for model in catalog
    )
    return choices, any(fallback for _, fallback in catalogs)


def saved_choice(harness: str, model: str) -> ForegroundChoice:
    """Display a saved binding even when its catalog or model is gone."""
    backend = external_backends().get(harness)
    if backend is None:
        return ForegroundChoice(harness, harness, model, model)
    label = (
        model
        if backend.model_discovery is not None  # A fallback label is not a claim about a saved binding.
        else next((item.label for item in backend.descriptor.models if item.id == model), model)
    )
    return ForegroundChoice(harness, backend.title, model, label)


def draw_event(
    transcript: Transcript,
    event: VisibleEvent,
    *,
    harness: str,
    on_plan: Callable[[tuple[tuple[str, str], ...]], None] | None = None,
) -> None:
    """Draw visible harness events without projecting them as native provider events."""
    from zettcode.harness import AssistantText, PlanUpdate, ReasoningText, ToolCall
    from zettcode.plugin_api.entries import EntryStatus

    from ..agent.conversation.external_tools import extract_external_plan

    transcript.heard()
    if isinstance(event, AssistantText):
        transcript.complete_thinking()
        transcript.append_answer(event.text)
    elif isinstance(event, ReasoningText):
        transcript.append_thinking(event.text)
    elif isinstance(event, PlanUpdate):
        if on_plan is not None:
            on_plan(event.items)
    elif isinstance(event, ToolCall):
        transcript.complete_thinking()
        transcript.start_external_tool(harness, event.call_id, event.name, event.arguments)
        if on_plan is not None and (plan := extract_external_plan(harness, event.name, event.arguments)) is not None:
            on_plan(plan)
    else:
        status = (
            EntryStatus.FAILED if event.error else EntryStatus.SKIPPED if event.cancelled else EntryStatus.COMPLETED
        )
        transcript.complete_tool(event.call_id, event.text or "", status=status, wait=False)
