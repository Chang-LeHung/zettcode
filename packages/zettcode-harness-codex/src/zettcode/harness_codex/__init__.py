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


async def discover_models(workspace: Path) -> tuple[HarnessModel, ...]:
    """Query Codex's model/list using its normal provider configuration and credentials."""
    # Importing this package does not load the vendor SDK. The async wrapper
    # cannot override the SDK's default handler, which accepts shell/file approvals.
    from openai_codex import CodexConfig, CodexError
    from openai_codex.client import CodexClient
    from openai_codex.types import JsonObject

    def refuse_request(_method: str, _params: JsonObject | None) -> JsonObject:
        # No server-initiated interaction is expected during catalog discovery.
        # Raising aborts the SDK's reader and unblocks the outstanding request.
        raise CodexError("Unexpected server request during Codex model discovery")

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
        models: dict[str, HarnessModel] = {}
        for model in await _model_pages(client):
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
    finally:
        # If cancelled during startup, reap the launched runtime rather than racing start().
        try:
            await start
        finally:
            await asyncio.to_thread(client.close)


def _clean_text(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or any(category(char).startswith("C") for char in text):
        return ""
    return text


async def discover_input(workspace: Path) -> HarnessInputCatalog:
    """Query Codex's workspace skills via ``skills/list`` in read-only mode."""
    from openai_codex import CodexConfig, CodexError
    from openai_codex.client import CodexClient
    from openai_codex.generated.v2_all import SkillsListResponse
    from openai_codex.types import JsonObject

    def refuse_request(_method: str, _params: JsonObject | None) -> JsonObject:
        raise CodexError("Unexpected server request during Codex input discovery")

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
        await asyncio.shield(start)
        await asyncio.to_thread(client.initialize)
        params: JsonObject = {"cwds": [str(workspace)]}
        response = await asyncio.to_thread(
            client.request,
            "skills/list",
            params,
            response_model=SkillsListResponse,
        )
        mentions: dict[str, HarnessMention] = {}
        for entry in response.data:
            for skill in entry.skills:
                if not skill.enabled:
                    continue
                name = _clean_text(skill.name)
                if not name or any(char.isspace() for char in name):
                    continue
                description = _clean_text(skill.short_description) or _clean_text(skill.description)
                token = f"@{name}"
                mentions.setdefault(token, HarnessMention(token, description, kind="skill"))
        return HarnessInputCatalog(
            commands=(HarnessCommand("/compact", "compact the Codex thread context"),),
            mentions=tuple(mentions.values()),
        )
    finally:
        try:
            await start
        finally:
            await asyncio.to_thread(client.close)


async def discover_catalog(workspace: Path) -> HarnessCatalog:
    """Query Codex's models and workspace skills in a single read-only probe."""
    from openai_codex import CodexConfig, CodexError
    from openai_codex.client import CodexClient
    from openai_codex.generated.v2_all import SkillsListResponse
    from openai_codex.types import JsonObject

    def refuse_request(_method: str, _params: JsonObject | None) -> JsonObject:
        raise CodexError("Unexpected server request during Codex catalog discovery")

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
        await asyncio.shield(start)
        await asyncio.to_thread(client.initialize)
        models: dict[str, HarnessModel] = {}
        for model in await _model_pages(client):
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
        mentions: dict[str, HarnessMention] = {}
        try:
            params: JsonObject = {"cwds": [str(workspace)]}
            response = await asyncio.to_thread(
                client.request,
                "skills/list",
                params,
                response_model=SkillsListResponse,
            )
            for entry in response.data:
                for skill in entry.skills:
                    if not skill.enabled:
                        continue
                    name = _clean_text(skill.name)
                    if not name or any(char.isspace() for char in name):
                        continue
                    description = _clean_text(skill.short_description) or _clean_text(skill.description)
                    token = f"@{name}"
                    mentions.setdefault(token, HarnessMention(token, description, kind="skill"))
        except Exception:  # noqa: BLE001 - optional skills probe must not discard discovered models
            pass
        return HarnessCatalog(
            models=tuple(models.values()),
            input=HarnessInputCatalog(
                commands=(HarnessCommand("/compact", "compact the Codex thread context"),),
                mentions=tuple(mentions.values()),
            ),
        )
    finally:
        try:
            await start
        finally:
            await asyncio.to_thread(client.close)
