"""Run one turn through the vendor SDKs; the vendor still owns the conversation."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from pathlib import Path
from typing import cast

from claude_agent_sdk import (
    ClaudeAgentOptions,
    Message,
    PermissionMode,
    ProcessError,
    ResultMessage,
    SystemMessage,
    query,
)
from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox
from openai_codex.errors import JsonRpcError

from zettcode.code_agents.config import Settings

logger = logging.getLogger(__name__)

_SANDBOX = {"full": Sandbox.full_access, "workspace": Sandbox.workspace_write, "read": Sandbox.read_only}
_CLAUDE_PERMISSIONS: dict[str, PermissionMode] = {
    "full": "bypassPermissions",
    "workspace": "acceptEdits",
    "read": "plan",
}


def _binary(settings: Settings) -> str | None:
    # The SDK launches with the workspace as cwd, not the gateway's cwd.
    if settings.sdk_binary is None:
        return None
    from shutil import which

    path = which(settings.sdk_binary)
    if path is None:
        raise RuntimeError(f"'{settings.sdk_binary}' is not an executable on the gateway's PATH")
    return str(Path(path).absolute())


async def codex(settings: Settings, prompt: str, session: str, url: str, save: Callable[[str], None]) -> str:
    cwd = str(settings.cwd)
    sandbox = _SANDBOX[settings.permission]
    approval = ApprovalMode.deny_all
    config = CodexConfig(
        codex_bin=_binary(settings), cwd=cwd, config_overrides=(f"mcp_servers.zettcode.url={json.dumps(url)}",)
    )
    async with AsyncCodex(config) as client:
        if session:
            try:
                thread = await client.thread_resume(session, cwd=cwd, sandbox=sandbox, approval_mode=approval)
            except JsonRpcError as error:
                if not _missing_conversation(error.message):
                    raise
                logger.warning("code_agent.conversation_reset vendor=codex previous=%s", session)
                thread = await client.thread_start(cwd=cwd, sandbox=sandbox, approval_mode=approval)
        else:
            thread = await client.thread_start(cwd=cwd, sandbox=sandbox, approval_mode=approval)
        save(thread.id)
        result = await thread.run(prompt, cwd=cwd, sandbox=sandbox, approval_mode=approval)
        if not result.final_response:
            raise RuntimeError("Codex returned no final answer")
        return result.final_response


def _missing_conversation(message: str) -> bool:
    text = message.lower()
    return any(
        marker in text
        for marker in ("no rollout found", "thread not found", "no conversation found", "session not found")
    )


async def claude(settings: Settings, prompt: str, session: str, url: str, save: Callable[[str], None]) -> str:
    try:
        return await _claude(settings, prompt, session, url, save)
    except _MissingConversation:
        logger.warning("code_agent.conversation_reset vendor=claude previous=%s", session)
        return await _claude(settings, prompt, "", url, save)


class _MissingConversation(RuntimeError):
    """The runtime explicitly rejected a resume before opening the conversation."""


async def _claude(settings: Settings, prompt: str, session: str, url: str, save: Callable[[str], None]) -> str:
    options = ClaudeAgentOptions(
        cwd=str(settings.cwd),
        cli_path=_binary(settings),
        resume=session or None,
        permission_mode=_CLAUDE_PERMISSIONS[settings.permission],
        mcp_servers={"zettcode": {"type": "http", "url": url}},
        allowed_tools=["mcp__zettcode__list_sessions", "mcp__zettcode__list_groups", "mcp__zettcode__send_message"],
    )
    answer = ""
    started = False
    failure: RuntimeError | None = None
    try:
        # The SDK annotates query as an iterator, but implements it as an async generator.
        async with aclosing(cast(AsyncGenerator[Message, None], query(prompt=prompt, options=options))) as events:
            async for event in events:
                if isinstance(event, ResultMessage) and event.is_error:
                    # Drain the terminal frame so the SDK's nested iterator finishes its subprocess cleanup.
                    detail = event.result or event.subtype
                    failure = (
                        _MissingConversation(detail)
                        if session and not started and _missing_conversation(detail)
                        else RuntimeError(detail)
                    )
                    continue
                started = True
                if isinstance(event, SystemMessage) and event.subtype == "init":
                    session_id = event.data.get("session_id")
                    if isinstance(session_id, str) and session_id:
                        save(session_id)
                if isinstance(event, ResultMessage):
                    if event.session_id:
                        save(event.session_id)
                    answer = event.result or ""
    except ProcessError as error:
        if session and not started and _missing_conversation(str(error)):
            raise _MissingConversation(str(error)) from error
        raise
    if failure is not None:
        raise failure
    if not answer:
        raise RuntimeError("Claude Code returned no final answer")
    return answer
