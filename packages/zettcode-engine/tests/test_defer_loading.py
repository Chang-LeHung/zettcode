"""Model-specific deferred tools are declared with the provider's own search protocol."""

from dataclasses import replace

import pytest
from zett_agent.agent import AgentRunConfig, AgentRunContext, AgentState
from zett_agent.messages import AssistantMessage, ToolCall, ToolMessage
from zett_agent.model import ModelRequest, ServerToolDefinition, ToolDefinition
from zett_agent.providers.anthropic_compatible import messages_server_tools, messages_tools

from zettcode._compat import tomllib
from zettcode.config import ModelConfig, model_from_entry
from zettcode.config_edit import entry_from_model, render_entry
from zettcode.engine.extensions.capabilities import ModelCapabilities, record_mcp_tools
from zettcode.tools.files import read_file


@pytest.mark.parametrize("api", ["anthropic", "responses_api"])
def test_defer_loading_round_trips_in_toml(api):
    model = model_from_entry({"model": "example", api: True, "defer_loading": True})
    (entry,) = tomllib.loads(render_entry(entry_from_model(model)))["models"]
    assert entry["defer_loading"] is True
    assert model_from_entry(entry).defer_loading is True
    assert "defer_loading" not in entry_from_model(ModelConfig("example"))


@pytest.mark.parametrize("api", [{}, {"chat": True}])
def test_chat_rejects_enabled_defer_loading(api):
    with pytest.raises(ValueError, match=r"defer_loading.*Chat Completions"):
        model_from_entry({"model": "example", "defer_loading": True, **api})
    assert not model_from_entry({"model": "example", "defer_loading": False, **api}).defer_loading


def test_defer_loading_requires_a_toml_boolean():
    with pytest.raises(ValueError, match="defer_loading"):
        model_from_entry({"model": "example", "anthropic": True, "defer_loading": "true"})


async def test_anthropic_defers_tools_on_the_wire_without_changing_the_registry():
    model = model_from_entry({"model": "example", "anthropic": True, "defer_loading": True})
    enabled, disabled = object(), object()
    capabilities = ModelCapabilities({model: enabled, replace(model, defer_loading=False): disabled})
    context = AgentRunContext(AgentRunConfig(), AgentState(), {}, model=enabled)
    context.register_tool(read_file)
    record_mcp_tools(context, {"lookup", "echo"})
    tool = ToolDefinition("lookup", "Look up a record. Preserve this guidance.", {})
    other = ToolDefinition("echo", "Echo text", {})
    local = ToolDefinition("ssh__read", "Read a remote file", {})
    web = ServerToolDefinition("web_search_20260318" if model.anthropic else "web_search")
    request = ModelRequest(messages=(), tools=(tool, other, local), server_tools=(web,), tool_choice=other.name)
    sent = []

    async def provider(outgoing):
        sent.append(outgoing)
        for event in ():
            yield event

    async for _ in capabilities.on_model_request(context, request, provider):
        pass

    (outgoing,) = sent
    wire = messages_tools(outgoing.tools, outgoing.server_tools) + messages_server_tools(outgoing.server_tools)
    assert wire[-1] == {"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"}
    (hint,) = outgoing.messages
    assert "MCP tools are loaded on demand" in hint.content and not hint.persist
    assert tool.name not in hint.content and tool.description not in hint.content
    assert wire[0]["defer_loading"] is True and wire[0]["description"] == tool.description
    assert "defer_loading" not in wire[1], "a tool explicitly forced for this request remains available"
    assert web in outgoing.server_tools and not request.tools[0].deferred
    assert "defer_loading" not in wire[2], "a namespaced non-MCP tool stays eager"
    assert context.tools[read_file.name].handler is read_file.handler and not context.tools[read_file.name].deferred

    context.model = disabled
    async for _ in capabilities.on_model_request(context, request, provider):
        pass
    assert sent[-1] is request

    context.model = enabled
    empty = replace(request, tools=())
    async for _ in capabilities.on_model_request(context, empty, provider):
        pass
    assert sent[-1] is empty, "a tool-less request must not acquire tool search"


def test_model_switch_drops_the_client_search_pair_but_keeps_other_tool_history():
    from zettcode.engine.extensions.tool_discovery import without_unusable_search_history

    regular = ToolCall("read", "read_file", {})
    assistant = AssistantMessage(
        provider="openai",
        model="old",
        replay_blocks=({"type": "tool_search_call", "execution": "client", "call_id": "search"},),
        tool_calls=(ToolCall("search", "tool_search", {}), regular),
    )
    searched = ToolMessage(tool_call_id="search", name="tool_search", content="[]")
    result = ToolMessage(tool_call_id="read", name="read_file", content="file contents")
    request = ModelRequest(messages=(assistant, searched, result))
    same = without_unusable_search_history(request, response_model="old", anthropic_search=False, tool_names=set())
    assert same is request
    switched = without_unusable_search_history(request, response_model="new", anthropic_search=False, tool_names=set())
    assert switched.messages == (replace(assistant, replay_blocks=(), tool_calls=(regular,)), result)
    assert request.messages == (assistant, searched, result)


@pytest.mark.parametrize("search, names", [(False, {"lookup"}), (True, set())])
def test_anthropic_drops_search_replay_when_a_side_request_or_failed_server_cannot_expose_it(search, names):
    from zettcode.engine.extensions.tool_discovery import without_unusable_search_history

    assistant = AssistantMessage(
        provider="anthropic",
        model="example",
        content="Looking it up.",
        replay_blocks=(
            {"type": "server_tool_use", "id": "s", "name": "tool_search_tool_bm25"},
            {
                "type": "tool_search_tool_result",
                "tool_use_id": "s",
                "content": {"type": "tool_search_tool_search_result", "tool_references": [{"tool_name": "lookup"}]},
            },
        ),
    )
    request = ModelRequest(messages=(assistant,))
    outgoing = without_unusable_search_history(request, response_model=None, anthropic_search=search, tool_names=names)
    assert outgoing.messages == (replace(assistant, replay_blocks=()),)
    assert request.messages == (assistant,) and assistant.replay_blocks


@pytest.mark.parametrize("success, content", [(False, "The tool was cancelled."), (True, "{bad"), (True, "[{}]")])
def test_failed_responses_search_is_not_replayed(success, content):
    from zett_agent.providers.responses import responses_input

    from zettcode.engine.extensions.tool_discovery import without_unusable_search_history

    assistant = AssistantMessage(
        content="Searching.",
        provider="openai",
        model="example",
        replay_blocks=({"type": "tool_search_call", "execution": "client", "call_id": "s"},),
        tool_calls=(ToolCall("s", "tool_search", {}),),
    )
    result = ToolMessage(tool_call_id="s", name="tool_search", content=content, success=success)
    request = ModelRequest(messages=(assistant, result))
    outgoing = without_unusable_search_history(request, response_model="example")
    assert responses_input(outgoing.messages, provider="openai", model="example", local_search_tool="tool_search") == [
        {"role": "assistant", "content": "Searching."}
    ]
    assert request.messages == (assistant, result)


async def test_compaction_uses_portable_history_without_anthropic_search_references():
    from zett_agent.model import ModelEvent, ModelResponse, ReasoningEffort
    from zett_agent.providers.anthropic_compatible import to_content_blocks

    from zettcode.engine.extensions.compaction import OnDemandCompaction

    assistant = AssistantMessage(
        content="I found the record.",
        provider="anthropic",
        model="example",
        replay_blocks=({"type": "tool_search_tool_result", "tool_use_id": "s", "content": {}},),
    )

    class Model:
        async def stream(self, request):
            assert not request.tools and not request.server_tools
            assert to_content_blocks(request.messages[1], provider="anthropic", model="example") == [
                {"type": "text", "text": "I found the record."}
            ]
            yield ModelEvent.completed(ModelResponse(AssistantMessage(content="Found the record.")))

    context = AgentRunContext(AgentRunConfig(session_id="test"), AgentState(), {})
    checkpoint = await OnDemandCompaction(None)._summarize_checkpoint(
        context, (assistant,), model=Model(), reasoning_effort=ReasoningEffort.OFF
    )
    assert checkpoint.content.endswith("Found the record.") and assistant.replay_blocks
