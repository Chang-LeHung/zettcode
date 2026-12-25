"""The adapter selected by ZettCode: the prepared Messages body, its streamed deltas, and complete tool-result batches."""

import json

import httpx
import pytest
from zett_agent.messages import AssistantMessage, ToolCall, ToolMessage, UserMessage
from zett_agent.model import CacheMode, ModelEventType, ModelRequest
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


async def test_the_messages_adapter_sends_the_prepared_body_and_reads_streamed_deltas(monkeypatch):
    """zett-agent 0.3.8 sends the prepared body through the SDK transport and reads deltas directly.

    The entry's temperature reaches the Anthropic adapter through ``extra_body`` (it has no such
    argument), which is now merged top-level into the JSON body rather than sent as the SDK's
    keyword; the stream's text and tool-call deltas cross the same path without a TypedDict
    transform, so the wire body and the events it yields are what this pins.
    """
    bodies: list[dict[str, object]] = []

    def handler(request):
        assert str(request.url) == "https://api.deepseek.com/anthropic/v1/messages"
        bodies.append(json.loads(request.content))
        events = [
            {"type": "message_start", "message": {"id": "m", "model": "deepseek-chat", "usage": {"input_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hel"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "lo"}},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "call-1", "name": "add", "input": {}},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"a": 1}'},
            },
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
        wire = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, content=wire, headers={"content-type": "text/event-stream"})

    def build(*args, **kwargs):
        return AnthropicProvider(*args, **kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr("zett_agent.providers.anthropic.AnthropicProvider", build)
    provider = _build_provider(
        ModelConfig(
            model="deepseek-chat",
            token="test-key",
            anthropic=True,
            base_url="https://api.deepseek.com/anthropic",
            temperature=0.3,
            max_tokens=321,
            context_window=100_000,
        )
    )
    try:
        streamed = [
            event
            async for event in provider.stream(ModelRequest((UserMessage(content="hi"),), cache_mode=CacheMode.OFF))
        ]
    finally:
        await provider.aclose()

    assert len(bodies) == 1
    body = bodies[0]
    assert body["temperature"] == 0.3, "the entry's temperature is a top-level body field, not the SDK keyword"
    assert "extra_body" not in body
    assert body["max_tokens"] == 321 and body["stream"] is True, "the output budget and stream flag stay top-level"

    assert [event.delta for event in streamed if event.type is ModelEventType.TEXT_DELTA] == ["Hel", "lo"]
    deltas = [event.tool_call_delta for event in streamed if event.type is ModelEventType.TOOL_CALL_DELTA]
    assert deltas[0] is not None and (deltas[0].id_delta, deltas[0].name_delta) == ("call-1", "add")
    assert deltas[-1] is not None and deltas[-1].arguments_delta == '{"a": 1}'
    final = streamed[-1]
    assert final.type is ModelEventType.RESPONSE and final.response is not None
    assert final.response.message.content == "Hello"
    assert [(call.id, call.name, dict(call.arguments)) for call in final.response.message.tool_calls] == [
        ("call-1", "add", {"a": 1})
    ]
