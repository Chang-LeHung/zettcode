"""Model choices and transcript projection for foreground harness turns."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from os import name as os_name
from pathlib import Path
from typing import TYPE_CHECKING

from zettcode.harness import HarnessInputCatalog
from zettcode.plugin_api.model_page import ForegroundChoice
from zettcode.sdk.harness_cache import read_cached_catalog, read_cached_models
from zettcode.sdk.harnesses import ExternalBackend, external_backends, external_model_display

if TYPE_CHECKING:  # pragma: no cover - keep session_driver lazy at startup
    from zettcode.harness import VisibleEvent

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


def foreground_choices(workspace: Path | None = None) -> tuple[ForegroundChoice, ...]:
    """Read instant model choices from the SWR disk/memory cache or static descriptors without spawning processes."""
    choices: list[ForegroundChoice] = []
    for backend in _foreground_backends():
        models = backend.descriptor.models
        if backend.model_discovery is not None or backend.catalog_discovery is not None:
            cached_models = read_cached_models(backend.descriptor.id)
            if cached_models:
                models = cached_models
            else:
                cached_cat, _ = read_cached_catalog(backend.descriptor.id, workspace)
                if cached_cat is not None and cached_cat.models:
                    models = cached_cat.models
        for model in models:
            choices.append(ForegroundChoice(backend.descriptor.id, backend.title, model.id, model.label))
    return tuple(choices)


def cached_foreground_inputs(workspace: Path | None = None) -> tuple[dict[str, HarnessInputCatalog], bool]:
    """Return cached ``HarnessInputCatalog`` per harness and whether every dynamic harness cache is fresh."""
    inputs: dict[str, HarnessInputCatalog] = {}
    all_fresh = True
    has_dynamic = False
    for backend in _foreground_backends():
        if backend.model_discovery is None and backend.catalog_discovery is None:
            continue
        has_dynamic = True
        cached, fresh = read_cached_catalog(backend.descriptor.id, workspace)
        if not fresh:
            all_fresh = False
        if cached is not None and (cached.input.commands or cached.input.mentions):
            inputs[backend.descriptor.id] = cached.input
    return inputs, (all_fresh if has_dynamic else True)


async def _probe_one_backend(
    backend: ExternalBackend, workspace: Path
) -> tuple[str, tuple[ForegroundChoice, ...], bool, HarnessInputCatalog | None]:
    if backend.catalog_discovery is not None:
        models, fallback, input_catalog = await backend.discover_catalog(workspace)
        choices = tuple(
            ForegroundChoice(backend.descriptor.id, backend.title, model.id, model.label) for model in models
        )
        return backend.descriptor.id, choices, fallback, input_catalog
    models, fallback = await backend.discover_models(workspace)
    choices = tuple(ForegroundChoice(backend.descriptor.id, backend.title, model.id, model.label) for model in models)
    return backend.descriptor.id, choices, fallback, None


async def iter_discovered_foreground_catalogs(
    workspace: Path,
) -> AsyncIterator[tuple[str, tuple[ForegroundChoice, ...], bool, HarnessInputCatalog | None]]:
    """Yield each harness's discovered catalog as soon as its probe settles so fast harnesses never wait on slow ones."""
    backends = _foreground_backends()
    if not backends:
        return
    tasks = [asyncio.create_task(_probe_one_backend(backend, workspace)) for backend in backends]
    try:
        for finished in asyncio.as_completed(tasks):
            yield await finished
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def discover_foreground_choices(workspace: Path) -> tuple[tuple[ForegroundChoice, ...], bool]:
    """Read the catalogs and report whether any optional probe fell back."""
    choices, fallback, _ = await discover_foreground_catalogs(workspace)
    return choices, fallback


async def discover_foreground_catalogs(
    workspace: Path,
) -> tuple[tuple[ForegroundChoice, ...], bool, dict[str, HarnessInputCatalog]]:
    """Read models and optional input catalogs in one probe per harness when supported."""
    backends = _foreground_backends()
    results = await asyncio.gather(*(_probe_one_backend(backend, workspace) for backend in backends))
    all_choices = tuple(choice for _, choices, _, _ in results for choice in choices)
    any_fallback = any(fallback for _, _, fallback, _ in results)
    inputs: dict[str, HarnessInputCatalog] = {}
    for harness_id, _, _, input_catalog in results:
        if input_catalog is not None and (input_catalog.commands or input_catalog.mentions):
            inputs[harness_id] = input_catalog
    return all_choices, any_fallback, inputs


def saved_choice(harness: str, model: str) -> ForegroundChoice:
    """Display a saved binding even when its catalog or model is gone."""
    title, label = external_model_display(harness, model)
    return ForegroundChoice(harness, title, model, label)
