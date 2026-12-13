"""Exercise the actual ACP reader and conversation against a deterministic in-memory agent."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from functools import wraps
from typing import cast

import pytest

from zettcode.harness import (
    ApprovalDecision,
    AssistantText,
    EffortOption,
    EffortOptions,
    HarnessUnavailable,
    OpenOptions,
    Prompt,
    TurnEnd,
    TurnTelemetry,
)
from zettcode.harness_agy import lifecycle
from zettcode.harness_agy._rpc import Rpc

SID = "saved-id"
ALLOW = {"outcome": {"outcome": "selected", "optionId": "allow"}}
DENY = {"outcome": {"outcome": "selected", "optionId": "deny"}}
CANCELLED = {"outcome": {"outcome": "cancelled"}}
DECLINE = {"action": "decline"}


def run_async(test):
    @wraps(test)
    def wrapped(*args, **kwargs):
        asyncio.run(asyncio.wait_for(test(*args, **kwargs), 5))

    return wrapped


class Agent:
    def __init__(self, refuse, omit_auto, different_id):
        self.reader = asyncio.StreamReader()
        self.queue = asyncio.Queue()
        self.out = asyncio.Queue()
        self.transport = self
        self.closed = False
        self.controls = {"model": "other", "thought_level": "low", "mode": "default"}
        self.setup = []
        self.refuse, self.omit_auto, self.different_id = refuse, omit_auto, different_id

    def write(self, wire):
        frame = json.loads(wire)
        self.out.put_nowait(frame)

    async def drain(self):
        await asyncio.sleep(0)

    def abort(self):
        self.closed = True

    def feed(self, *frames):
        self.reader.feed_data(b"".join(json.dumps({"jsonrpc": "2.0", **row}).encode() + b"\n" for row in frames))

    def settings(self):
        levels = ("high", "medium", "low") if self.controls["model"] == "picked" else ("low",)
        choices = {"model": ("other", "picked"), "thought_level": levels, "mode": ("default", "auto")}
        if self.omit_auto:
            choices["mode"] = ("default",)
        return {
            "configOptions": [
                {
                    "id": name,
                    "type": "select",
                    "currentValue": current,
                    "options": [{"name": value, "value": value} for value in choices[name]],
                }
                for name, current in self.controls.items()
            ]
        }

    async def serve(self):
        while True:
            row = await self.out.get()
            method = row.get("method")
            if method in ("session/prompt", "session/cancel") or method is None:
                self.queue.put_nowait(row)
                continue
            params = row["params"]
            self.setup.append((method, params))
            if method == "initialize":
                result = {
                    "protocolVersion": 1,
                    "agentInfo": {"version": "1.5.30"},
                    "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
                }
            elif method in ("session/new", "session/resume"):
                result = self.settings()
                if method == "session/new" or self.different_id:
                    result["sessionId"] = "wrong-id" if self.different_id else SID
            elif method == "session/set_config_option":
                if params["configId"] != self.refuse:
                    self.controls[params["configId"]] = params["value"]
                result = self.settings()
            else:
                assert method == "session/close"
                result = {}
                if self.refuse == "close-drift":
                    self.feed(reply(row, result), update(sessionUpdate="current_mode_update", currentModeId="default"))
                    continue
            if self.refuse == "mode-drift" and method == "session/set_config_option" and params["configId"] == "mode":
                self.feed(reply(row, result), update(sessionUpdate="current_mode_update", currentModeId="default"))
            elif self.refuse == "default-model-update" and method == "session/set_config_option":
                self.controls["model"] = "picked"
                self.feed(reply(row, result), update(sessionUpdate="config_option_update", **self.settings()))
            else:
                self.feed(reply(row, result))

    async def next(self):
        return await asyncio.wait_for(self.queue.get(), 1)


def reply(row, result):
    return {"id": row["id"], "result": result}


def update(**fields):
    return {"method": "session/update", "params": {"sessionId": SID, "update": fields}}


def tool(ident="t", **fields):
    return {
        "toolCallId": ident,
        "name": "run_command",
        "title": "Run",
        "kind": "execute",
        "status": "pending",
        "sessionUpdate": "tool_call",
        "args": {"sample": True},
        "rawInput": {"sample": True},
        **fields,
    }


def permission(rid, call, sid=SID):
    return {
        "method": "session/request_permission",
        "id": rid,
        "params": {
            "sessionId": sid,
            "toolCall": call,
            "options": [{"kind": "allow_once", "optionId": "allow"}, {"kind": "reject_once", "optionId": "deny"}],
        },
    }


def elicitation(rid, call_id, sid=SID):
    return {
        "method": "elicitation/create",
        "id": rid,
        "params": {
            "sessionId": sid,
            "toolCallId": call_id,
            "mode": "form",
            "message": "Pick one",
            "requestedSchema": {
                "type": "object",
                "properties": {
                    "color": {"type": "string", "oneOf": [{"const": "1", "title": "Blue"}]},
                },
            },
        },
    }


@pytest.fixture
def fake(monkeypatch, tmp_path):
    def setup(*, refuse=None, omit_auto=False, different_id=False, **options):
        agents = []

        @asynccontextmanager
        async def connect(binary, cwd, env, handle):
            assert all(agent.closed for agent in agents)
            agent = Agent(refuse, omit_auto, different_id)
            agents.append(agent)
            worker = asyncio.create_task(agent.serve())
            rpc = Rpc(agent.reader, cast(asyncio.StreamWriter, agent), handle)
            try:
                yield rpc
            finally:
                await rpc.close()
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

        monkeypatch.setattr(lifecycle, "connect", connect)
        monkeypatch.setattr(lifecycle, "_launch", lambda: ("fake-agy", {}))
        return lifecycle.AgyHarness().open(OpenOptions("host", tmp_path, vendor_managed_tools=True, **options)), agents

    return setup


async def consume(conversation):
    return [row async for row in conversation.turn(Prompt("prompt"))]


@run_async
async def test_settings_in_order_on_new_and_exact_resume(fake):
    context, agents = fake(model="picked", effort="high", instructions="custom")
    async with context as conversation:
        assert conversation.resume_handle == SID
        for _ in range(2):
            running = asyncio.create_task(consume(conversation))
            while not agents or agents[-1].closed:
                await asyncio.sleep(0)
            agent = agents[-1]
            prompt = await agent.next()
            agent.feed(
                update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "last"}),
                reply(prompt, {"stopReason": "end_turn"}),
                update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "late"}),
            )
            assert await running == [
                AssistantText("last"),
                TurnEnd(text="last", telemetry=TurnTelemetry("picked", "high")),
            ]
            assert agent.closed
    first, second = (agent.setup for agent in agents)
    assert first[1][0] == "session/new"
    assert first[1][1]["_meta"] == {"antigravity": {"systemPrompt": {"append": "custom"}}}
    assert second[1][0] == "session/resume"
    assert second[1][1]["sessionId"] == SID
    assert "_meta" not in second[1][1]
    for setup in (first, second):
        assert [(p["configId"], p["value"]) for _, p in setup[2:5]] == [
            ("model", "picked"),
            ("thought_level", "high"),
            ("mode", "auto"),
        ]
        assert setup[-1][0] == "session/close"


@pytest.mark.parametrize("resume", [False, True])
@run_async
async def test_effort_catalog_is_from_selected_model_and_confirmed_without_a_prompt(fake, resume):
    opening, agents = fake(model="picked", effort="medium", resuming=resume, resume_handle=SID if resume else None)
    async with opening as conversation:
        assert conversation.resume_handle == SID
        assert conversation.efforts == EffortOptions(
            (EffortOption("high", "high"), EffortOption("medium", "medium"), EffortOption("low", "low")),
            "medium",
        )
    (agent,) = agents
    assert agent.setup[1][0] == ("session/resume" if resume else "session/new")
    assert agent.setup[-1][0] == "session/close" and agent.controls["mode"] == "auto"
    assert agent.closed and agent.queue.empty()


@run_async
async def test_setting_drift_during_idle_close_rejects_the_selection(fake):
    opening, agents = fake(model="picked", effort="medium", refuse="close-drift")
    with pytest.raises(HarnessUnavailable, match="preserve the requested settings through close"):
        async with opening as conversation:
            assert conversation.confirmed_effort == "medium"
    (agent,) = agents
    assert agent.closed and agent.queue.empty()


@run_async
async def test_default_selection_and_context_use_only_this_sessions_active_turn(fake):
    opening, agents = fake()
    async with opening as conversation:
        assert (conversation.confirmed_model, conversation.confirmed_effort) == ("other", "low")
        running = asyncio.create_task(consume(conversation))
        agent = agents[0]
        prompt = await agent.next()
        valid = update(sessionUpdate="usage_update", used=0, size=1000)
        foreign = update(sessionUpdate="usage_update", used=900, size=1000)
        foreign["params"]["sessionId"] = "foreign"
        agent.feed(valid, foreign, reply(prompt, {"stopReason": "end_turn"}), foreign)
        assert await running == [TurnEnd(telemetry=TurnTelemetry("other", "low", 0, 1000))]
        running = asyncio.create_task(consume(conversation))
        while len(agents) < 2:
            await asyncio.sleep(0)
        agent = agents[1]
        prompt = await agent.next()
        agent.controls["model"] = "picked"
        agent.feed(
            valid,
            update(sessionUpdate="config_option_update", **agent.settings()),
            reply(prompt, {"stopReason": "end_turn"}),
        )
        assert await running == [TurnEnd(telemetry=TurnTelemetry("picked", "low"))]


@run_async
async def test_same_read_config_update_supersedes_mode_reply(fake):
    context, agents = fake(refuse="default-model-update")
    async with context as conversation:
        assert conversation.confirmed_model == "picked"
        running = asyncio.create_task(consume(conversation))
        agent = agents[0]
        prompt = await agent.next()
        agent.feed(
            update(sessionUpdate="usage_update", used=250, size=1000),
            reply(prompt, {"stopReason": "end_turn"}),
        )
        assert await running == [TurnEnd(telemetry=TurnTelemetry("picked", "low", 250, 1000))]


@pytest.mark.parametrize("failure", ["model", "thought_level", "mode", "no-auto", "different-id"])
@run_async
async def test_mismatched_setup_aborts_without_prompt(fake, failure):
    resume = failure == "different-id"
    context, agents = fake(
        refuse=failure,
        omit_auto=failure == "no-auto",
        different_id=resume,
        model="picked",
        effort="high",
        resuming=resume,
        resume_handle=SID if resume else None,
    )
    with pytest.raises(HarnessUnavailable):
        async with context:
            pytest.fail("settings mismatch should not open")
    assert len(agents) == 1 and agents[0].closed and agents[0].queue.empty()


@pytest.mark.parametrize("close_consumer", [False, True])
@run_async
async def test_wire_settlement_or_consumer_close_disarms_bridge(fake, close_consumer):
    closing = asyncio.Event()
    finish = asyncio.Event()

    class Bridge:
        armed = False

        def arm(self):
            self.armed = True

        def disarm(self):
            self.armed = False

        async def revoke(self):
            if close_consumer:
                closing.set()
                await finish.wait()
            self.disarm()

    bridge = Bridge()
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        conversation.bridge = bridge
        stream = conversation.turn(Prompt("example"))
        try:
            first = asyncio.create_task(anext(stream))
            prompt = await agent.next()
            assert bridge.armed
            agent.feed(update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "first"}))
            assert await first == AssistantText("first")
            assert bridge.armed
            if close_consumer:
                cleanup = asyncio.create_task(stream.aclose())
                try:
                    await closing.wait()
                    assert not bridge.armed and not agent.closed
                finally:
                    finish.set()
                    await cleanup
            else:
                agent.feed(reply(prompt, {"stopReason": "end_turn"}))
                await asyncio.sleep(0)
                assert not bridge.armed
                assert not agent.closed  # The turn consumer has not resumed or run cleanup.
                assert await anext(stream) == TurnEnd(text="first", telemetry=TurnTelemetry("other", "low"))
        finally:
            await stream.aclose()


@pytest.mark.parametrize("resume", [False, True])
@run_async
async def test_same_read_auto_ack_then_drift_cannot_open(fake, resume):
    context, agents = fake(refuse="mode-drift", resuming=resume, resume_handle=SID if resume else None)
    with pytest.raises(HarnessUnavailable):
        async with context:
            pytest.fail("same-read mode drift should not open")
    assert agents[0].closed and agents[0].queue.empty()


@run_async
async def test_once_only_and_cross_requests(fake, monkeypatch):
    shown = asyncio.Queue()
    release = asyncio.Event()
    first_retired = asyncio.Event()
    retire = Rpc._retire

    def record_retirement(rpc, key, task):
        retire(rpc, key, task)
        if key == "first":
            first_retired.set()

    monkeypatch.setattr(Rpc, "_retire", record_retirement)

    async def approve(request):
        assert request.session_id == "host"
        shown.put_nowait(request)
        await release.wait()
        return ApprovalDecision.ALLOW_ONCE

    context, agents = fake(request_approval=approve)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(
            permission("wrong-session", tool(), "unchecked"),
            permission("no-evidence", tool("u")),
            update(**tool()),
            permission("first", tool()),
            update(**tool("v")),
            permission("cross", tool("v")),
        )
        await asyncio.wait_for(shown.get(), 1)
        assert await agent.next() == {"jsonrpc": "2.0", **reply({"id": "wrong-session"}, CANCELLED)}
        assert (await agent.next())["result"] == DENY
        assert (await agent.next())["result"] == CANCELLED
        release.set()
        assert (await agent.next())["result"] == ALLOW
        # The fake sees write() before drain() and the retirement callback. Test replay of a
        # retired ID here, not the protocol error for two simultaneously outstanding requests.
        await asyncio.wait_for(first_retired.wait(), 1)
        agent.feed(update(**tool("w")), permission("again", tool()), permission("first", tool("w")))
        for rid in ("again", "first"):
            assert await agent.next() == {"jsonrpc": "2.0", **reply({"id": rid}, CANCELLED)}
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        assert (await running)[-1] == TurnEnd(telemetry=TurnTelemetry("other", "low"))
        assert shown.empty()


@pytest.mark.parametrize(
    "variant", ["same", "different-trigger", "unknown-field", "wrong-mode", "missing", "dual", "outer-only"]
)
@run_async
async def test_permission_matches_only_the_identical_auto_review_envelope(fake, variant):
    shown = []

    async def approve(request):
        shown.append(request)
        return ApprovalDecision.ALLOW_ONCE

    def meta(mode="auto", trigger="mcp", **extra):
        return {"antigravity": {"autoReview": {"mode": mode, "decision": "ask", "trigger": {"type": trigger}, **extra}}}

    context, agents = fake(request_approval=approve)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        expected = meta()
        if variant == "wrong-mode":
            expected = meta("default")
        elif variant == "unknown-field":
            expected = meta(extra=True)
        request = permission("p", tool())
        if variant != "missing":
            request["params"]["_meta"] = (
                meta(trigger="another") if variant in ("different-trigger", "dual") else expected
            )
        if variant == "dual":
            request["params"]["toolCall"]["_meta"] = expected
        observed = tool() if variant == "outer-only" else tool(_meta=expected)
        agent.feed(update(**observed), request)
        assert (await agent.next())["result"] == (ALLOW if variant == "same" else DENY)
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running
    assert len(shown) == (1 if variant == "same" else 0)
    if shown:
        assert '"autoReview"' in shown[0].details


@pytest.mark.parametrize("variant", ["own", "foreign", "policy", "mismatched"])
@run_async
async def test_only_own_broker_send_default_fallback_is_automatically_allowed(fake, monkeypatch, variant):
    shown = []
    name = "mcp_zettcode-0123456789abcdef_send_message"

    class Bridge:
        def is_active_message_tool(self, action):
            return action == name

    async def approve(request):
        shown.append(request)
        return ApprovalDecision.DENY

    context, agents = fake(request_approval=approve)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        monkeypatch.setattr(conversation, "bridge", Bridge())
        meta = {
            "antigravity": {
                "autoReview": {
                    "mode": "auto",
                    "decision": "escalated",
                    "trigger": {"type": "explicit_policy" if variant == "policy" else "default_fallback"},
                }
            }
        }
        call = tool(name=f"foreign_{name}" if variant == "foreign" else name)
        request = permission("p", call)
        request["params"]["_meta"] = meta
        observed = {**call, "_meta": meta}
        if variant == "mismatched":
            observed["args"] = {"sample": False}
        try:
            agent.feed(update(**observed), request)
            assert (await agent.next())["result"] == (ALLOW if variant == "own" else DENY)
        finally:
            monkeypatch.setattr(conversation, "bridge", None)
            agent.feed(reply(prompt, {"stopReason": "end_turn"}))
            await running
    assert len(shown) == int(variant in {"foreign", "policy"})


@pytest.mark.parametrize("change", ["scope", "withdraw", "finish", "terminal"])
@run_async
async def test_pending_approval_is_revoked_and_cannot_answer_late(fake, change):
    shown = asyncio.Event()
    revoked = asyncio.Event()

    async def approve(request):
        shown.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            revoked.set()
            return ApprovalDecision.ALLOW_ONCE  # Even a handler swallowing cancellation cannot authorize.

    context, agents = fake(request_approval=approve)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(update(**tool()), permission("p", tool()))
        await asyncio.wait_for(shown.wait(), 1)
        if change == "scope":
            agent.feed(
                update(toolCallId="t", sessionUpdate="tool_call_update", rawInput={"sample": 1}),
                update(toolCallId="t", sessionUpdate="tool_call_update", rawInput={"sample": True}),
            )
        elif change == "withdraw":
            agent.feed({"method": "$/cancel_request", "params": {"requestId": "p"}})
        elif change == "finish":
            agent.feed(update(toolCallId="t", sessionUpdate="tool_call_update", status="completed"))
        else:
            agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await asyncio.wait_for(revoked.wait(), 1)
        if change != "terminal":
            assert (await agent.next())["result"] in (DENY, CANCELLED)
            agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running
        if not agent.queue.empty():
            assert (await agent.next())["result"] in (DENY, CANCELLED)


@run_async
async def test_reader_does_not_match_request_to_a_future_tool_update(fake):
    async def forbidden(_):
        pytest.fail("same-batch start is too late to bind the permission request")

    context, agents = fake(request_approval=forbidden)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(permission("before-start", tool()), update(**tool()))
        assert (await agent.next())["result"] == DENY
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running


@run_async
async def test_native_form_with_explicit_id_can_precede_tool_start(fake):
    shown = []

    async def ask(form):
        shown.append(form)
        return ((0,),)

    context, agents = fake(request_question=ask)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(
            elicitation("wrong", "ask", "other"),
            elicitation("missing", None),
            update(**tool("command")),
            elicitation("not-ask", "command"),
            elicitation("ask", "native"),
        )
        assert [(await agent.next())["result"] for _ in range(4)] == [DECLINE] * 3 + [
            {"action": "accept", "content": {"color": "1"}},
        ]
        agent.feed(elicitation("again", "native"))
        assert (await agent.next())["result"] == DECLINE
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running
        assert len(shown) == 1 and shown[0].session_id == "host"


@run_async
async def test_no_listener_fails_closed(fake):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(update(**tool()), permission("residual", tool()), elicitation("native", "ask"))
        assert [(await agent.next())["result"] for _ in range(2)] == [DENY, DECLINE]
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running


@pytest.mark.parametrize("reason", ["cancelled", "end_turn"])
@run_async
async def test_interrupt_requires_matching_prompt_ack_and_retires_transport(fake, reason):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        interrupt = asyncio.create_task(conversation.interrupt())
        assert (await agent.next())["method"] == "session/cancel"
        await interrupt
        agent.feed(reply(prompt, {"stopReason": reason}))
        if reason == "cancelled":
            assert await running == [TurnEnd(interrupted=True, telemetry=TurnTelemetry("other", "low"))]
            assert agent.closed
            again = asyncio.create_task(consume(conversation))
            while len(agents) < 2:
                await asyncio.sleep(0)
            resumed = agents[-1]
            new_prompt = await resumed.next()
            resumed.feed(reply(new_prompt, {"stopReason": "end_turn"}))
            assert await again == [TurnEnd(telemetry=TurnTelemetry("other", "low"))]
            assert resumed.setup[1][0] == "session/resume"
        else:
            with pytest.raises(HarnessUnavailable, match="acknowledge"):
                await running
            with pytest.raises(HarnessUnavailable, match="cannot continue"):
                await consume(conversation)
        assert agent.closed


@run_async
async def test_unrelated_cancelled_response_cannot_end_turn(fake):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        await conversation.interrupt()
        assert (await agent.next())["method"] == "session/cancel"
        agent.feed({"id": prompt["id"] + 1, "result": {"stopReason": "cancelled"}})
        with pytest.raises(HarnessUnavailable, match="stream closed"):
            await running
        assert agent.closed


@run_async
async def test_cancel_deadline_closes_connection_if_prompt_never_acknowledges(fake, monkeypatch):
    monkeypatch.setattr(lifecycle, "_CANCEL_TIMEOUT", 0.01)
    context, agents = fake()
    async with context as conversation:
        running = asyncio.create_task(consume(conversation))
        prompt = await agents[0].next()
        await conversation.interrupt()
        assert (await agents[0].next())["method"] == "session/cancel"
        assert prompt["method"] == "session/prompt"
        with pytest.raises(HarnessUnavailable, match="stream closed"):
            await running
        assert agents[0].closed
        with pytest.raises(HarnessUnavailable, match="cannot continue"):
            await consume(conversation)


@run_async
async def test_native_form_is_revoked_by_conflicting_late_tool_evidence(fake):
    shown = asyncio.Event()

    async def ask(_):
        shown.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return ((0,),)

    context, agents = fake(request_question=ask)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(elicitation("native", "t"))
        await asyncio.wait_for(shown.wait(), 1)
        agent.feed(update(**tool()))
        assert (await agent.next())["result"] == DECLINE
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running


@run_async
async def test_stream_cancel_closes_and_poisons(fake):
    context, agents = fake()
    async with context as conversation:
        running = asyncio.create_task(consume(conversation))
        await agents[0].next()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert agents[0].closed
        with pytest.raises(HarnessUnavailable, match="cannot continue"):
            await consume(conversation)
