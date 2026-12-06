"""Run one turn through the vendor SDKs; the vendor still owns the conversation."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import TypedDict, cast

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    Message,
    PermissionMode,
    ResultMessage,
    query,
)
from claude_agent_sdk.types import SystemPromptPreset
from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox
from openai_codex.types import TurnStatus

from zettcode.code_agents.config import Settings
from zettcode.code_agents.messaging import Endpoint

_CODEX_MCP_TOKEN_ENV = "ZETTCODE_CODE_AGENTS_MCP_TOKEN"
_MESSAGING_TOOLS = ("list_sessions", "list_groups", "send_message")

_SANDBOX = {"full": Sandbox.full_access, "workspace": Sandbox.workspace_write, "read": Sandbox.read_only}
_CLAUDE_PERMISSIONS: dict[str, PermissionMode] = {
    "full": "bypassPermissions",
    "workspace": "acceptEdits",
    "read": "plan",
}


@dataclass(frozen=True, slots=True)
class Overrides:
    """Bot-local vendor settings; None leaves that option to the SDK."""

    model: str | None = None
    system_prompt: str | None = None

    def __post_init__(self) -> None:
        for key, value in (("model", self.model), ("system_prompt", self.system_prompt)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{key} must be a non-empty string or None")


NO_OVERRIDES = Overrides()


class LocalRuntimeError(RuntimeError):
    """A vendor runtime failure that does not indicate a missing conversation."""


def _binary(settings: Settings) -> str | None:
    # The SDK launches with the workspace as cwd, not the gateway's cwd.
    if settings.sdk_binary is None:
        return None
    path = which(settings.sdk_binary)
    if path is None:
        raise LocalRuntimeError(f"'{settings.sdk_binary}' is not an executable on the gateway's PATH")
    return str(Path(path).absolute())


class _CodexModel(TypedDict, total=False):
    model: str


class _CodexThread(_CodexModel, total=False):
    developer_instructions: str


async def codex_models(settings: Settings) -> list[tuple[str, str]]:
    config = CodexConfig(codex_bin=_binary(settings), cwd=str(settings.cwd))
    # AsyncCodex exposes app-server's model/list as models() in the pinned SDK.
    client = AsyncCodex(config)
    try:
        result = await client.models()
    finally:
        # Close even if discovery is cancelled during the lazy initialization.
        await client.close()
    return [(model.id, model.display_name) for model in result.data]


async def claude_models(settings: Settings) -> list[tuple[str, str]]:
    options = ClaudeAgentOptions(
        cwd=str(settings.cwd),
        cli_path=_binary(settings),
        setting_sources=["user"],
        tools=[],
        strict_mcp_config=True,
        extra_args={"no-session-persistence": None},
    )
    client = ClaudeSDKClient(options=options)
    try:
        await client.connect()
        info = await client.get_server_info()
    finally:
        await client.disconnect()
    models = []
    for model in (info or {}).get("models", []):
        if not isinstance(model, dict):
            continue
        alias, name = model.get("value"), model.get("displayName")
        if isinstance(alias, str) and alias and alias != "default" and isinstance(name, str) and name:
            models.append((alias, name))
    return models


async def codex(
    settings: Settings,
    prompt: str,
    session: str,
    endpoint: Endpoint,
    *,
    overrides: Overrides = NO_OVERRIDES,
) -> tuple[str, str]:
    cwd = str(settings.cwd)
    sandbox = _SANDBOX[settings.permission]
    approval = ApprovalMode.deny_all
    config = CodexConfig(
        codex_bin=_binary(settings),
        cwd=cwd,
        config_overrides=(
            f"mcp_servers.zettcode.url={json.dumps(endpoint.url)}",
            f"mcp_servers.zettcode.bearer_token_env_var={json.dumps(_CODEX_MCP_TOKEN_ENV)}",
            # Approve only our broker-scoped tools, not shell commands or other MCP servers.
            *(f'mcp_servers.zettcode.tools.{tool}.approval_mode="approve"' for tool in _MESSAGING_TOOLS),
        ),
        # CodexConfig.env overlays (rather than replaces) the inherited environment.
        env={_CODEX_MCP_TOKEN_ENV: endpoint.token},
    )
    thread_options: _CodexThread = {}
    turn_options: _CodexModel = {}
    if overrides.model is not None:
        thread_options["model"] = turn_options["model"] = overrides.model
    if overrides.system_prompt is not None:
        # Add role instructions without replacing the vendor's base instructions.
        thread_options["developer_instructions"] = overrides.system_prompt
    async with AsyncExitStack() as stack:
        try:
            client = await stack.enter_async_context(AsyncCodex(config))
        except asyncio.TimeoutError:
            raise
        except Exception as error:
            # No thread has been requested yet, so initialization cannot tell us it is missing.
            raise LocalRuntimeError(str(error)) from error
        if session:
            thread = await client.thread_resume(
                session, cwd=cwd, sandbox=sandbox, approval_mode=approval, **thread_options
            )
        else:
            thread = await client.thread_start(cwd=cwd, sandbox=sandbox, approval_mode=approval, **thread_options)
        result = await thread.run(prompt, cwd=cwd, sandbox=sandbox, approval_mode=approval, **turn_options)
        if result.status != TurnStatus.completed:
            detail = result.error.message if result.error else ""
            raise RuntimeError(detail or f"Codex turn ended with status {result.status.value}")
        if not result.final_response:
            raise RuntimeError("Codex returned no final answer")
        return result.final_response, thread.id


async def claude(
    settings: Settings,
    prompt: str,
    session: str,
    endpoint: Endpoint,
    *,
    overrides: Overrides = NO_OVERRIDES,
) -> tuple[str, str]:
    cli_path = _binary(settings)
    system_prompt: SystemPromptPreset = {"type": "preset", "preset": "claude_code"}
    if overrides.system_prompt is not None:
        system_prompt["append"] = overrides.system_prompt
    # Passing an MCP dict would put the headers in argv. Pass only the path of an owner-only temporary file.
    with TemporaryDirectory(prefix="zettcode-mcp-") as directory:
        path = Path(directory) / "mcp.json"
        config = {
            "mcpServers": {
                "zettcode": {"type": "http", "url": endpoint.url, "headers": {"Authorization": endpoint.authorization}}
            }
        }
        with open(path, "x", encoding="utf-8", opener=_private_file) as file:  # noqa: PTH123 - set mode at creation
            json.dump(config, file)
        options = ClaudeAgentOptions(
            cwd=str(settings.cwd),
            cli_path=cli_path,
            resume=session or None,
            permission_mode=_CLAUDE_PERMISSIONS[settings.permission],
            model=overrides.model,
            # Load the gateway user's defaults, not settings/hooks from the selected workspace.
            setting_sources=["user"],
            system_prompt=system_prompt,
            mcp_servers=str(path),
            allowed_tools=["mcp__zettcode__list_sessions", "mcp__zettcode__list_groups", "mcp__zettcode__send_message"],
        )
        try:
            return await _claude_result(prompt, options)
        except CLIConnectionError as error:
            raise LocalRuntimeError(str(error)) from error


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


async def _claude_result(prompt: str, options: ClaudeAgentOptions) -> tuple[str, str]:
    result: ResultMessage | None = None
    # The SDK annotates this as AsyncIterator, but query is an async generator.
    stream = cast(AsyncGenerator[Message, None], query(prompt=prompt, options=options))
    async with aclosing(stream) as events:
        async for event in events:
            if isinstance(event, ResultMessage):
                if event.is_error:
                    raise RuntimeError(event.result or event.subtype)
                result = event
    if result is None or not result.result:
        raise RuntimeError("Claude Code returned no final answer")
    return result.result, result.session_id
