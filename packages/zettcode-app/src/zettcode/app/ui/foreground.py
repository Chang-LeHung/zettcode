"""Model choices and transcript projection for foreground harness turns."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from os import name as os_name
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.plugin_api.model_page import ForegroundChoice
from zettcode.sdk.harness_cache import read_cached_models
from zettcode.sdk.harnesses import ExternalBackend, external_backends, external_model_display

if TYPE_CHECKING:  # pragma: no cover - keep session_driver lazy at startup
    from zettcode.harness import HarnessInputCatalog, VisibleEvent

    from ..agent.conversation.transcript import Transcript


def draw_event(
    transcript: Transcript,
    event: VisibleEvent,
    *,
    harness: str,
    on_plan: Callable[[tuple[tuple[str, str], ...]], None] | None = None,
) -> None:
    """Lazily delegate foreground event projection without importing ``session_driver`` at startup."""
    from ..agent.session_driver import draw_external_event

    draw_external_event(transcript, event, harness=harness, on_plan=on_plan)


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
    """Read cached or static catalogs synchronously, without starting vendor discovery."""
    choices: list[ForegroundChoice] = []
    for backend in _foreground_backends():
        models = read_cached_models(backend.descriptor.id) or backend.descriptor.models
        for model in models:
            choices.append(ForegroundChoice(backend.descriptor.id, backend.title, model.id, model.label))
    return tuple(choices)


async def discover_foreground_choices(workspace: Path) -> tuple[tuple[ForegroundChoice, ...], bool]:
    """Read the catalogs and report whether any optional probe fell back."""
    choices, fallback, _ = await discover_foreground_catalogs(workspace)
    return choices, fallback


async def discover_foreground_catalogs(
    workspace: Path,
) -> tuple[tuple[ForegroundChoice, ...], bool, dict[str, HarnessInputCatalog]]:
    """Read models and optional input catalogs in one probe per harness when supported."""
    backends = _foreground_backends()

    async def probe(backend: ExternalBackend) -> tuple[tuple[ForegroundChoice, ...], bool, HarnessInputCatalog | None]:
        if backend.catalog_discovery is not None:
            models, fallback, input_catalog = await backend.discover_catalog(workspace)
            choices = tuple(
                ForegroundChoice(backend.descriptor.id, backend.title, model.id, model.label) for model in models
            )
            return choices, fallback, input_catalog
        models, fallback = await backend.discover_models(workspace)
        choices = tuple(
            ForegroundChoice(backend.descriptor.id, backend.title, model.id, model.label) for model in models
        )
        return choices, fallback, None

    results = await asyncio.gather(*(probe(backend) for backend in backends))
    all_choices = tuple(choice for choices, _, _ in results for choice in choices)
    any_fallback = any(fallback for _, fallback, _ in results)
    inputs: dict[str, HarnessInputCatalog] = {}
    for backend, (_, _, input_catalog) in zip(backends, results, strict=True):
        if input_catalog is not None and (input_catalog.commands or input_catalog.mentions):
            inputs[backend.descriptor.id] = input_catalog
    return all_choices, any_fallback, inputs


def saved_choice(harness: str, model: str) -> ForegroundChoice:
    """Display a saved binding even when its catalog or model is gone."""
    title, label = external_model_display(harness, model)
    return ForegroundChoice(harness, title, model, label)
