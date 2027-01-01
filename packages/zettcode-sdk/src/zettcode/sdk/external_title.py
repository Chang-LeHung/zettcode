"""Background LLM title summarization for external harness sessions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from zett_agent.agent import AgentRunConfig
from zett_agent.model import CacheMode, ReasoningEffort

from zettcode.engine.dialogue.side import ephemeral_session_id, question
from zettcode.engine.dialogue.title import INSTRUCTIONS, clean_title, excerpt
from zettcode.session_mode import MODE_GENERAL, SESSION_MODE_KEY

from .errors import ConfigurationError
from .events import (
    AnyEvent,
    Finished,
    ModelStopped,
    ReasoningFinished,
    ReasoningStarted,
    ServerToolFinished,
    ServerToolStarted,
    TextDelta,
    ToolFinished,
    ToolStarted,
)
from .external_session import _journal, rename_foreground_session
from .harnesses import external_backends
from .translation import translate

if TYPE_CHECKING:
    from .client import Client

_MISSING = object()


def _runtime_has_native_model(runtime: object) -> bool:
    if runtime is None:
        return False
    active = getattr(runtime, "active_model", _MISSING)
    if active is not _MISSING:
        return active is not None
    config = getattr(runtime, "config", None)
    if config is not None and not getattr(config, "models", True):
        return False
    return True


async def stream_external_side(
    client: Client,
    prompt_text: str,
    *,
    timeout: float | None = None,
) -> AsyncGenerator[AnyEvent, None]:
    """Stream an isolated ephemeral side question on the host's native model provider.

    Stages an empty history snapshot under a dedicated ephemeral ``side_id`` on ``runtime.sides``
    and marks the request ``ephemeral=True`` (never toggling global ``runtime.sides.begin()``/``end()``,
    never claiming ``client._stream``, never touching ``SessionStore``, and never stripping tools
    from concurrent primary native turns).
    """
    agent = getattr(client, "_agent", None)
    runtime = getattr(agent, "runtime", None)
    bridge = getattr(client, "_bridge", None)
    if runtime is None or bridge is None or not hasattr(runtime, "sides"):
        ask_kwargs: dict[str, Any] = {"cache": "off", "origin": "btw"}
        if timeout is not None:
            ask_kwargs["timeout"] = timeout
        reply = await client.session.ask(prompt_text, **ask_kwargs)
        if reply:
            yield TextDelta(session_id="ephemeral", text=reply)
        yield Finished(session_id="ephemeral", text=reply)
        return
    if not _runtime_has_native_model(runtime):
        raise ConfigurationError("No native ZettCode model is configured.")
    await runtime.start()
    inner_agent = getattr(getattr(runtime, "started", None), "agent", None)
    if inner_agent is None or not callable(getattr(inner_agent, "stream", None)):
        ask_kwargs = {"cache": "off", "origin": "btw"}
        if timeout is not None:
            ask_kwargs["timeout"] = timeout
        reply = await client.session.ask(prompt_text, **ask_kwargs)
        if reply:
            yield TextDelta(session_id="ephemeral", text=reply)
        yield Finished(session_id="ephemeral", text=reply)
        return
    provider = getattr(runtime, "provider", None)
    if provider is None:
        raise ConfigurationError("No native ZettCode model provider is available.")
    effort = getattr(runtime, "effort", None)
    side_id = ephemeral_session_id(f"ext-{uuid4().hex}")
    stream_kwargs: dict[str, Any] = {
        "config": AgentRunConfig(session_id=side_id, cache_mode=CacheMode.OFF),
        "model": provider,
        "reasoning_effort": effort,
        "metadata": {SESSION_MODE_KEY: MODE_GENERAL},
    }
    runtime.sides.stage(side_id, [])
    hosted: dict[str, str] = {}
    loop = asyncio.get_running_loop()
    deadline = (loop.time() + timeout) if timeout is not None else None
    try:
        raw_stream = cast(
            "AsyncGenerator[Any, None]",
            inner_agent.stream(question(prompt_text, watched=False, ephemeral=True), **stream_kwargs),
        )
        async with aclosing(raw_stream) as events:
            while True:
                try:
                    if deadline is not None:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            raise asyncio.TimeoutError
                        raw = await asyncio.wait_for(events.__anext__(), timeout=remaining)
                    else:
                        raw = await events.__anext__()
                except StopAsyncIteration:
                    break
                for event in translate(raw, bridge, hosted):
                    yield event
    finally:
        runtime.sides.discard(side_id)


async def ask_external_side(
    client: Client,
    prompt_text: str,
    *,
    timeout: float | None = None,
    on_delta: Callable[[str], None] | None = None,
    on_activity: Callable[[str], None] | None = None,
    on_tool_start: Callable[[str, str], None] | None = None,
    on_tool_end: Callable[[str], None] | None = None,
) -> str:
    """Run an isolated ephemeral side question and return its combined text reply."""
    chunks: list[str] = []
    finished_text: str | None = None
    async with aclosing(stream_external_side(client, prompt_text, timeout=timeout)) as stream:
        async for event in stream:
            if isinstance(event, TextDelta):
                chunks.append(event.text)
                if on_delta is not None:
                    on_delta(event.text)
                if on_activity is not None:
                    on_activity("Writing answer")
            elif isinstance(event, (ToolStarted, ServerToolStarted)):
                if on_tool_start is not None:
                    on_tool_start(event.call_id, event.name)
                if on_activity is not None:
                    on_activity(f"Running {event.name}")
            elif isinstance(event, (ToolFinished, ServerToolFinished)):
                if on_tool_end is not None:
                    on_tool_end(event.call_id)
                if on_activity is not None:
                    on_activity("Waiting for model")
            elif isinstance(event, ReasoningStarted):
                if on_activity is not None:
                    on_activity("Thinking")
            elif isinstance(event, ReasoningFinished):
                if on_activity is not None:
                    on_activity("Waiting for model")
            elif isinstance(event, ModelStopped):
                reason = event.message or event.reason.replace("_", " ")
                raise RuntimeError(reason or "Model stopped")
            elif isinstance(event, Finished) and event.text:
                finished_text = event.text
    combined = "".join(chunks)
    if finished_text and not combined:
        if on_delta is not None:
            on_delta(finished_text)
        return finished_text
    return finished_text or combined


async def _summarize_via_native_provider(client: Client, *, question: str, answer: str) -> str | None:
    """Use ZettCode's active native model provider when one is configured."""
    from zettcode.engine.dialogue.title import summarize_title

    runtime = getattr(getattr(client, "_agent", None), "runtime", None)
    if runtime is None:
        return None
    if getattr(runtime, "model", None) is None:
        if not _runtime_has_native_model(runtime):
            return None
        await runtime.start()
    required_model = getattr(runtime, "required_model", None)
    provider = getattr(runtime, "provider", None)
    if provider is None:
        return None
    accepted = getattr(required_model, "accepted_effort", None)
    effort = accepted(ReasoningEffort.LOW) if callable(accepted) else ReasoningEffort.LOW
    return await summarize_title(provider, question=question, answer=answer, effort=effort)


async def _summarize_via_claude_ephemeral(
    workspace: Path, model: str | None, *, question: str, answer: str
) -> str | None:
    """Fallback ephemeral tool-free title request when no native provider is configured."""
    backend = external_backends().get("claude-code")
    if backend is None:
        return None
    try:
        from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, ResultMessage, TextBlock
    except ImportError:
        return None

    body = f"{INSTRUCTIONS}\n\nUser: {excerpt(question)}"
    if answer.strip():
        body += f"\n\nAssistant: {excerpt(answer)}"

    sdk_client = ClaudeSDKClient(
        options=ClaudeAgentOptions(
            cwd=workspace,
            model=model,
            effort="low" if not (model and "haiku" in model.lower()) else None,
            setting_sources=[],
            tools=[],
            allowed_tools=[],
            permission_mode="dontAsk",
            strict_mcp_config=True,
            max_turns=1,
            extra_args={"no-session-persistence": None},
            mcp_servers={},
        )
    )
    chunks: list[str] = []
    try:
        await asyncio.wait_for(sdk_client.connect(body), timeout=15.0)
        async for message in sdk_client.receive_response():
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text:
                        chunks.append(block.text)
            elif isinstance(message, ResultMessage) and not chunks and message.result:
                chunks.append(message.result)
    except Exception:  # noqa: BLE001 - title summarization is best-effort
        return None
    finally:
        try:
            await sdk_client.disconnect()
        except Exception:  # noqa: BLE001
            pass
    return clean_title("".join(chunks))


async def summarize_external_session_title(
    client: Client,
    *,
    workspace: Path,
    session_id: str,
    harness_id: str,
    model: str | None,
    question: str,
    answer: str = "",
) -> str | None:
    """Summarize the first exchange of an external foreground session and persist it if still auto-titled.

    Never overwrites a title explicitly assigned by the user via ``/title`` or sidebar rename.
    """
    cleaned_question = question.strip()
    if not cleaned_question:
        return None
    ws_resolved = workspace.expanduser().resolve()
    try:
        journal = _journal(ws_resolved, session_id)
        if not journal.path.is_file() or not journal.has_turns():
            return None
        if journal.title() is not None and not journal.is_title_auto():
            return None
    except Exception:  # noqa: BLE001
        return None

    title: str | None = None
    try:
        title = await _summarize_via_native_provider(client, question=cleaned_question, answer=answer)
    except Exception:  # noqa: BLE001
        title = None

    if title is None and harness_id == "claude-code":
        runtime = getattr(getattr(client, "_agent", None), "runtime", None)
        if not _runtime_has_native_model(runtime):
            title = await _summarize_via_claude_ephemeral(ws_resolved, model, question=cleaned_question, answer=answer)

    if not title:
        return None

    try:
        updated = await asyncio.to_thread(
            rename_foreground_session,
            ws_resolved,
            session_id,
            title,
            auto=False,
            only_if_auto=True,
        )
    except Exception:  # noqa: BLE001
        return None
    return title if updated else None
