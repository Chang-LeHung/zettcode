"""Read the installed Codex runtime's model catalog without opening a thread."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING
from unicodedata import category

from zettcode.harness import HarnessCatalog, HarnessCommand, HarnessInputCatalog, HarnessMention, HarnessModel

if TYPE_CHECKING:
    from openai_codex.client import CodexClient
    from openai_codex.generated.v2_all import Model


async def _model_pages(client: CodexClient, provider: str | None = None) -> tuple[Model, ...]:
    from openai_codex import CodexError
    from openai_codex.types import JsonObject, ModelListResponse

    models: list[Model] = []
    cursors: set[str] = set()
    params: JsonObject = {"includeHidden": False}
    if provider is not None:
        params["modelProvider"] = provider
    while True:
        page = await asyncio.to_thread(client.request, "model/list", params, response_model=ModelListResponse)
        models.extend(page.data)
        cursor = page.next_cursor
        if cursor is None:
            return tuple(models)
        if cursor in cursors:
            raise CodexError("Codex model discovery repeated a pagination cursor")
        cursors.add(cursor)
        params = {**params, "cursor": cursor}


_CODEX_COMMANDS: tuple[HarnessCommand, ...] = (HarnessCommand("/compact", "compact the Codex thread context"),)


def _clean_text(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or any(category(char).startswith("C") for char in text):
        return ""
    return text


def _filter_models(raw_models: tuple[Model, ...]) -> tuple[HarnessModel, ...]:
    models: dict[str, HarnessModel] = {}
    for model in raw_models:
        if (
            model.hidden
            or not model.id
            or ":" in model.id
            or any(char.isspace() or category(char).startswith("C") for char in model.id)
        ):
            continue
        label = model.display_name.strip()
        if not label or any(category(char).startswith("C") for char in model.display_name):
            label = model.id
        models.setdefault(model.id, HarnessModel(model.id, label))
    return tuple(models.values())


def _parse_skills(response: object) -> tuple[HarnessMention, ...]:
    mentions: dict[str, HarnessMention] = {}
    for entry in getattr(response, "data", ()):
        for skill in getattr(entry, "skills", ()):
            if not skill.enabled:
                continue
            name = _clean_text(skill.name)
            if not name or any(char.isspace() for char in name):
                continue
            description = _clean_text(skill.short_description) or _clean_text(skill.description)
            token = f"@{name}"
            mentions.setdefault(token, HarnessMention(token, description, kind="skill"))
    return tuple(mentions.values())


async def _probe_codex(
    workspace: Path,
    *,
    read_models: bool,
    read_skills: bool,
    error_context: str,
) -> HarnessCatalog:
    from openai_codex import CodexConfig, CodexError
    from openai_codex.client import CodexClient
    from openai_codex.generated.v2_all import SkillsListResponse
    from openai_codex.types import JsonObject

    def refuse_request(_method: str, _params: JsonObject | None) -> JsonObject:
        # No server-initiated interaction is expected during catalog discovery.
        # Raising aborts the SDK's reader and unblocks the outstanding request.
        raise CodexError(f"Unexpected server request during {error_context}")

    client = CodexClient(
        CodexConfig(
            cwd=str(workspace),
            config_overrides=(
                'approval_policy="never"',
                'sandbox_mode="read-only"',
                "features.hooks=false",
                "features.plugins=false",
                "mcp_servers={}",
            ),
        ),
        approval_handler=refuse_request,
    )
    start = asyncio.create_task(asyncio.to_thread(client.start))
    try:
        # Closing before the launch worker finishes can miss the process it spawns.
        await asyncio.shield(start)
        await asyncio.to_thread(client.initialize)
        models = _filter_models(await _model_pages(client)) if read_models else ()
        mentions: tuple[HarnessMention, ...] = ()
        if read_skills:
            params: JsonObject = {"cwds": [str(workspace)]}
            if read_models:
                try:
                    response = await asyncio.to_thread(
                        client.request, "skills/list", params, response_model=SkillsListResponse
                    )
                    mentions = _parse_skills(response)
                except Exception:  # noqa: BLE001 - optional skills probe must not discard discovered models
                    pass
            else:
                response = await asyncio.to_thread(
                    client.request, "skills/list", params, response_model=SkillsListResponse
                )
                mentions = _parse_skills(response)
        return HarnessCatalog(
            models=models,
            input=HarnessInputCatalog(commands=_CODEX_COMMANDS, mentions=mentions),
        )
    finally:
        # If cancelled during startup, reap the launched runtime rather than racing start().
        try:
            await start
        finally:
            await asyncio.to_thread(client.close)


async def discover_models(workspace: Path) -> tuple[HarnessModel, ...]:
    """Query Codex's model/list using its normal provider configuration and credentials."""
    return (
        await _probe_codex(workspace, read_models=True, read_skills=False, error_context="Codex model discovery")
    ).models


async def discover_input(workspace: Path) -> HarnessInputCatalog:
    """Query Codex's workspace skills via ``skills/list`` in read-only mode."""
    return (
        await _probe_codex(workspace, read_models=False, read_skills=True, error_context="Codex input discovery")
    ).input


async def discover_catalog(workspace: Path) -> HarnessCatalog:
    """Query Codex's models and workspace skills in a single read-only probe."""
    return await _probe_codex(workspace, read_models=True, read_skills=True, error_context="Codex catalog discovery")
