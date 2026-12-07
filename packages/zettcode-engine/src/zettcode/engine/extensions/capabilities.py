"""Keep one request's tools to what the model behind it can actually use."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import aclosing
from dataclasses import replace
from typing import cast
from weakref import WeakKeyDictionary

from zett_agent.agent import AgentRunContext
from zett_agent.extensions.base import AgentExtension, ModelRequestNext, ToolCallNext
from zett_agent.extensions.events import ExtensionEvent
from zett_agent.extensions.tool_search import TOOL_SEARCH_TOOL_NAME, ToolCatalogPlacement, ToolSearchExtension
from zett_agent.messages import AssistantMessage, SystemMessage, ToolCall, ToolMessage
from zett_agent.model import AgentModel, ModelEvent, ModelRequest, ServerToolDefinition
from zett_agent.tools.base import ToolResult

from zettcode.config import ModelConfig

from .tool_discovery import (
    SearchHistoryStorage,
    client_search_call_ids,
    discovered_names,
    search_history,
    without_unusable_search_history,
)

_MCP_TOOLS: WeakKeyDictionary[AgentRunContext, set[str]] = WeakKeyDictionary()


def record_mcp_tools(context: AgentRunContext, names: set[str]) -> None:
    """Record the tools added by MCP discovery for this run, independent of their naming scheme."""
    if names:
        _MCP_TOOLS.setdefault(context, set()).update(names)


def web_search_tool(model: ModelConfig) -> ServerToolDefinition:
    """Return the hosted search tool to declare for ``model``.

    The type is the model's own ``web_search_name`` or the default for its API. Anthropic's wire schema also
    wants the tool's ``name``, which for a search is always ``web_search`` whatever its dated type.
    """
    configuration = {"name": "web_search"} if model.anthropic else {}
    return ServerToolDefinition(model.search_name, configuration)


class ModelCapabilities(AgentExtension):
    """Register only the tools the selected model can use.

    ``read`` hands a picture to the provider as an image part, which a text-only model rejects: such a model is
    given ``read_file``, the same reader without pictures, in its place. The tool list is rebuilt for every
    request and ``on_tool`` finishes before any ``on_state``, so swapping it here also keeps prompt guidance from
    describing a tool the model does not have.

    A model configured with ``web_search`` is also given the hosted search tool of its API. It is declared, not
    emulated: the endpoint runs the search and the model answers from the results.

    The decision follows the model of the request being prepared, not the one
    selected when the runtime was built, so ``/model`` takes effect on the next
    turn without rebuilding the client.
    """

    #: After the coding bundle, which is what registers the tool being filtered.
    priority = 110

    def __init__(self, models: Mapping[ModelConfig, AgentModel]) -> None:
        """Remember the runtime's providers, keyed by the model each one serves.

        The mapping is the runtime's own and grows as models are selected, so
        this reads it rather than a copy taken at construction.
        """
        self._models = models
        self._tool_search = ToolSearchExtension(catalog=ToolCatalogPlacement.NONE, storage=SearchHistoryStorage())
        self._discovered: WeakKeyDictionary[AgentRunContext, tuple[str, ...]] = WeakKeyDictionary()

    def config_of(self, provider: AgentModel | None) -> ModelConfig | None:
        """Return the configured model a provider serves, or ``None`` for one this runtime did not build."""
        if provider is None:
            return None
        return next((entry for entry, built in self._models.items() if built is provider), None)

    async def on_tool(self, context: AgentRunContext) -> None:
        """Swap the reader for a text-only model, and declare the search of a model that has one."""
        model = self.config_of(context.model)
        if model is None:
            return
        # Imported here: the file tools pull in the schema library, which the first frame never needs.
        from zettcode.tools.files import read, read_file

        if not model.multimodal and context.tools.pop(read.name, None) is not None:
            context.register_tool(read_file)
        if model.web_search:
            context.register_server_tool(web_search_tool(model))
        if model.defer_loading and model.responses_api:
            names = _MCP_TOOLS.get(context, set()) & context.tools.keys()
            if names and TOOL_SEARCH_TOOL_NAME not in context.tools:
                await self._tool_search.on_tool(context)
                if TOOL_SEARCH_TOOL_NAME in context.tools:
                    for name in names:
                        context.tools[name] = replace(context.tools[name], deferred=True)

    async def on_event(self, context: AgentRunContext, event: ExtensionEvent) -> None:
        """Let the framework forget discovery records removed by compaction."""
        await self._tool_search.on_event(context, event)

    async def on_tool_call(self, context: AgentRunContext, call: ToolCall, call_next: ToolCallNext) -> ToolResult:
        """Make only the replayable transcript visible to the framework's search storage."""
        tool = context.tools.get(call.name)
        if tool is None or not tool.local_tool_search:
            return await call_next()
        token = search_history.set(self._discovered.get(context, ()))
        try:
            return await call_next()
        finally:
            search_history.reset(token)

    async def on_model_request(
        self, context: AgentRunContext, request: ModelRequest, call_next: ModelRequestNext
    ) -> AsyncIterator[ModelEvent]:
        """Use local search on Responses and hosted BM25 on Anthropic Messages."""
        model = self.config_of(context.model)
        local_search = bool(model and model.responses_api and any(tool.local_tool_search for tool in request.tools))
        if model is not None and model.anthropic and model.defer_loading:
            request = _anthropic_deferred_request(request, _MCP_TOOLS.get(context, set()))
        request = without_unusable_search_history(
            request,
            response_model=model.model if model is not None and local_search else None,
            response_provider=getattr(context.model, "provider_name", "openai"),
            anthropic_search=any(tool.type.startswith("tool_search_tool_") for tool in request.server_tools),
            tool_names={tool.name for tool in request.tools},
        )
        if local_search:
            call_ids = {
                call_id
                for message in request.messages
                if isinstance(message, AssistantMessage)
                for call_id in client_search_call_ids(message)
            }
            self._discovered[context] = discovered_names(
                tuple(m for m in request.messages if isinstance(m, ToolMessage) and m.tool_call_id in call_ids)
            )
            stream = self._tool_search.on_model_request(context, _with_search_hint(request), call_next)
        else:
            stream = call_next(request)
        stream = cast("AsyncGenerator[ModelEvent]", stream)
        async with aclosing(stream) as events:
            async for event in events:
                yield event


def _with_search_hint(request: ModelRequest) -> ModelRequest:
    """Tell the model how to discover tools without putting their catalog back in context."""
    hint = SystemMessage(
        content=(
            "MCP tools are loaded on demand. If you need an MCP capability that is not available yet, "
            "use tool search with short keywords describing what you need."
        ),
        persist=False,
    )
    index = next(
        (i for i, message in enumerate(request.messages) if not isinstance(message, SystemMessage)),
        len(request.messages),
    )
    return replace(request, messages=(*request.messages[:index], hint, *request.messages[index:]))


def _anthropic_deferred_request(request: ModelRequest, names: set[str]) -> ModelRequest:
    """Declare deferred MCP schemas alongside Anthropic's hosted BM25 search."""
    deferred = {
        tool.name
        for tool in request.tools
        if tool.name in names and not tool.local_tool_search and tool.name != request.tool_choice
    }
    if not deferred:
        return request
    server_tools = request.server_tools
    if not any(tool.local_tool_search for tool in request.tools) and not any(
        tool.type.startswith("tool_search_tool_") for tool in server_tools
    ):
        server_tools = (
            *server_tools,
            ServerToolDefinition("tool_search_tool_bm25_20251119", {"name": "tool_search_tool_bm25"}),
        )
    tools = tuple(replace(tool, deferred=True) if tool.name in deferred else tool for tool in request.tools)
    return _with_search_hint(replace(request, tools=tools, server_tools=server_tools))
