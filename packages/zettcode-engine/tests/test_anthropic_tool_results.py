"""The adapter selected by ZettCode sends complete tool-result batches to strict Messages endpoints."""

import json

import httpx
import pytest
from zett_agent.messages import AssistantMessage, ToolCall, ToolMessage, UserMessage
from zett_agent.model import CacheMode, ModelRequest
from zett_agent.providers.anthropic import AnthropicProvider

from zettcode.config import ModelConfig
from zettcode.engine.core import _build_provider


@pytest.mark.parametrize("reverse", [False, True])
async def test_anthropic_parallel_results_share_the_message_after_the_calls(monkeypatch, reverse):
    bodies = []
    built = []

    def handler(request):
        assert str(request.url) == "https://api.deepseek.com/anthropic/v1/messages"
        bodies.append(json.loads(request.content))
        events = [
            {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 1}}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 0}},
            {"type": "message_stop"},
        ]
        wire = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, content=wire, headers={"content-type": "text/event-stream"})

    def build(*args, **kwargs):
        provider = AnthropicProvider(*args, **kwargs, transport=httpx.MockTransport(handler))
        built.append(provider)
        return provider

    monkeypatch.setattr("zett_agent.providers.anthropic.AnthropicProvider", build)
    provider = _build_provider(
        ModelConfig(
            model="deepseek-chat", token="test-key", anthropic=True, base_url="https://api.deepseek.com/anthropic"
        )
    )
    results = [
        ToolMessage(tool_call_id="a", name="add", content="1"),
        ToolMessage(tool_call_id="b", name="add", content="2"),
    ]
    if reverse:
        results.reverse()
    history = (
        UserMessage(content="Add twice"),
        AssistantMessage(tool_calls=(ToolCall("a", "add"), ToolCall("b", "add"))),
        *results,
    )
    try:
        assert built == [provider], "core no longer imports AnthropicProvider at call time; refusing a live request"
        async for _ in provider.stream(ModelRequest(history, cache_mode=CacheMode.OFF)):
            pass
    finally:
        await provider.aclose()

    assert len(bodies) == 1
    messages = bodies[0]["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user"]
    assert messages[2]["content"] == [
        {"type": "tool_result", "tool_use_id": result.tool_call_id, "content": result.content, "is_error": False}
        for result in results
    ]
