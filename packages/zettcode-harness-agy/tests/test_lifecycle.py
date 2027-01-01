"""Exercise the actual ACP reader and conversation against a deterministic in-memory agent."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from functools import wraps
from pathlib import Path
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
    def __init__(self, refuse, omit_auto, different_id, *, version="1.5.30", protocol=1, initialize=None):
        self.reader = asyncio.StreamReader()
        self.queue = asyncio.Queue()
        self.out = asyncio.Queue()
        self.transport = self
        self.closed = False
        self.controls = {"model": "other", "thought_level": "low", "mode": "default"}
        self.setup = []
        self.refuse, self.omit_auto, self.different_id = refuse, omit_auto, different_id
        self.version, self.protocol, self.initialize = version, protocol, initialize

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
                result = (
                    self.initialize
                    if self.initialize is not None
                    else {
                        "protocolVersion": self.protocol,
                        "agentInfo": {"name": "Antigravity ACP Server", "version": self.version},
                        "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
                    }
                )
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
    def setup(
        *,
        refuse=None,
        omit_auto=False,
        different_id=False,
        version="1.5.30",
        protocol=1,
        initialize=None,
        **options,
    ):
        agents = []

        @asynccontextmanager
        async def connect(binary, cwd, env, handle):
            assert all(agent.closed for agent in agents)
            agent = Agent(
                refuse,
                omit_auto,
                different_id,
                version=version,
                protocol=protocol,
                initialize=initialize,
            )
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


def test_launch_disables_agy_auto_update_and_drops_parent_secrets(monkeypatch):
    monkeypatch.setattr(lifecycle.shutil, "which", lambda _name: "/opt/agy")
    monkeypatch.setenv("AGY_CLI_DISABLE_AUTO_UPDATE", "false")
    monkeypatch.setenv("SECRET_PARENT_TOKEN", "must-not-leak")
    binary, env = lifecycle._launch()
    assert binary == str(Path("/opt/agy").absolute())
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert env["HOME"] and "PATH" in env
    assert "SECRET_PARENT_TOKEN" not in env


@pytest.mark.parametrize("version", ["1.5.30", "1.6.4", "1.7.0", "1.99.0", "2.0.0"])
@run_async
async def test_any_acp_v1_vendor_version_opens_and_turns(fake, version):
    context, agents = fake(version=version)
    async with context as conversation:
        assert conversation.resume_handle == SID
        running = asyncio.create_task(consume(conversation))
        while not agents or agents[-1].closed:
            await asyncio.sleep(0)
        agent = agents[-1]
        prompt = await agent.next()
        agent.feed(
            update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "ok"}),
            reply(prompt, {"stopReason": "end_turn"}),
        )
        assert await running == [
            AssistantText("ok"),
            TurnEnd(text="ok", telemetry=TurnTelemetry("other", "low"), stop_reason="end_turn"),
        ]
        assert not agent.closed
    assert agent.closed


@pytest.mark.parametrize(
    ("case", "kind"),
    [
        ("protocol-2", "unavailable"),
        ("protocol-0", "unavailable"),
        ("protocol-string", "unavailable"),
        ("protocol-bool", "unavailable"),
        ("agent-missing", "unavailable"),
        ("agent-string", "unavailable"),
        ("version-missing", "unavailable"),
        ("version-empty", "unavailable"),
        ("version-blank", "unavailable"),
        ("version-control", "unavailable"),
        ("version-number", "unavailable"),
        ("caps-missing", "configuration"),
        ("caps-null", "configuration"),
        ("caps-list", "configuration"),
    ],
)
@run_async
async def test_initialize_rejects_unsupported_protocol_or_malformed_handshake(fake, case, kind):
    initialize = {
        "protocolVersion": 1,
        "agentInfo": {"name": "Antigravity ACP Server", "version": "1.6.4"},
        "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
    }
    if case == "protocol-2":
        initialize["protocolVersion"] = 2
    elif case == "protocol-0":
        initialize["protocolVersion"] = 0
    elif case == "protocol-string":
        initialize["protocolVersion"] = "1"
    elif case == "protocol-bool":
        initialize["protocolVersion"] = True
    elif case == "agent-missing":
        del initialize["agentInfo"]
    elif case == "agent-string":
        initialize["agentInfo"] = "1.6.4"
    elif case == "version-missing":
        initialize["agentInfo"] = {"name": "Antigravity ACP Server"}
    elif case == "version-empty":
        initialize["agentInfo"] = {"version": ""}
    elif case == "version-blank":
        initialize["agentInfo"] = {"version": "  \t"}
    elif case == "version-control":
        initialize["agentInfo"] = {"version": "1.6.4\n"}
    elif case == "version-number":
        initialize["agentInfo"] = {"version": 1604}
    elif case == "caps-missing":
        del initialize["agentCapabilities"]
    elif case == "caps-null":
        initialize["agentCapabilities"] = None
    elif case == "caps-list":
        initialize["agentCapabilities"] = []
    context, agents = fake(initialize=initialize)
    with pytest.raises(HarnessUnavailable) as error:
        async with context:
            pytest.fail("an unsupported handshake must not open")
    assert error.value.kind == kind
    assert "1.5.30" not in str(error.value)
    assert len(agents) == 1 and agents[0].closed and agents[0].queue.empty()


@run_async
async def test_protocol_error_names_acp_v1_and_recommended_version(fake):
    context, _agents = fake(protocol=2, version="1.6.4")
    with pytest.raises(HarnessUnavailable, match=r"ACP protocol v1 \(1\.6\.4\+ recommended\)"):
        async with context:
            pytest.fail("protocol v2 is not ACP v1")


@run_async
async def test_settings_in_order_on_new_and_exact_resume(fake):
    first_ctx, first_agents = fake(model="picked", effort="high", instructions="custom")
    async with first_ctx as conversation:
        assert conversation.resume_handle == SID
        agent = first_agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(
            update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "last"}),
            reply(prompt, {"stopReason": "end_turn"}),
            update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "late"}),
        )
        assert await running == [
            AssistantText("last"),
            TurnEnd(text="last", telemetry=TurnTelemetry("picked", "high"), stop_reason="end_turn"),
        ]
        assert not agent.closed
    assert first_agents[0].closed

    second_ctx, second_agents = fake(
        model="picked", effort="high", instructions="custom", resuming=True, resume_handle=SID
    )
    async with second_ctx as conversation:
        assert conversation.resume_handle == SID
        agent = second_agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(
            update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "last"}),
            reply(prompt, {"stopReason": "end_turn"}),
            update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "late"}),
        )
        assert await running == [
            AssistantText("last"),
            TurnEnd(text="last", telemetry=TurnTelemetry("picked", "high"), stop_reason="end_turn"),
        ]
        assert not agent.closed
    assert second_agents[0].closed

    first, second = first_agents[0].setup, second_agents[0].setup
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
        assert await running == [TurnEnd(telemetry=TurnTelemetry("other", "low", 0, 1000), stop_reason="end_turn")]
        # Turn 2 reuses the same live connection without respawning.
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        assert len(agents) == 1
        agent.controls["model"] = "picked"
        agent.feed(
            valid,
            update(sessionUpdate="config_option_update", **agent.settings()),
            reply(prompt, {"stopReason": "end_turn"}),
        )
        assert await running == [TurnEnd(telemetry=TurnTelemetry("picked", "low"), stop_reason="end_turn")]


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
        assert await running == [TurnEnd(telemetry=TurnTelemetry("picked", "low", 250, 1000), stop_reason="end_turn")]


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
                assert await anext(stream) == TurnEnd(
                    text="first", telemetry=TurnTelemetry("other", "low"), stop_reason="end_turn"
                )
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
        assert (await running)[-1] == TurnEnd(telemetry=TurnTelemetry("other", "low"), stop_reason="end_turn")
        assert shown.empty()


@run_async
async def test_full_access_allows_following_requests_on_the_connection_and_resets_on_resume(fake):
    shown = []
    decisions = iter((ApprovalDecision.FULL, ApprovalDecision.ALLOW_ONCE))

    async def approve(request):
        shown.append(request)
        return next(decisions, ApprovalDecision.DENY)

    context, agents = fake(request_approval=approve)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(update(**tool("a")), permission("first", tool("a")))
        assert (await agent.next())["result"] == ALLOW
        agent.feed(update(**tool("b")), permission("second", tool("b")))
        assert (await agent.next())["result"] == ALLOW
        # Full access never skips the scope checks: a mismatched request still fails closed.
        agent.feed(
            update(**tool("c")),
            permission("bad", tool("c", args={"sample": False}, rawInput={"sample": False})),
        )
        assert (await agent.next())["result"] == DENY
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        assert (await running)[-1] == TurnEnd(telemetry=TurnTelemetry("other", "low"), stop_reason="end_turn")
        assert len(shown) == 1
        assert not agent.closed

        # Turn 2 on the same live connection reuses the process and preserves Full access.
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        assert len(agents) == 1
        agent.feed(update(**tool("d")), permission("third", tool("d")))
        assert (await agent.next())["result"] == ALLOW
        # Scope mismatch still fails closed on turn 2 even with Full access preserved.
        agent.feed(
            update(**tool("e")),
            permission("bad-2", tool("e", args={"sample": False}, rawInput={"sample": False})),
        )
        assert (await agent.next())["result"] == DENY
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        assert (await running)[-1] == TurnEnd(telemetry=TurnTelemetry("other", "low"), stop_reason="end_turn")
        assert len(shown) == 1
    assert agents[0].closed

    # Resuming opens a fresh ACP connection at vendor Auto; host-side Full is never carried over.
    resumed_ctx, resumed_agents = fake(request_approval=approve, resuming=True, resume_handle=SID)
    async with resumed_ctx as conversation:
        agent = resumed_agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(update(**tool("f")), permission("fourth", tool("f")))
        assert (await agent.next())["result"] == ALLOW
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        assert (await running)[-1] == TurnEnd(telemetry=TurnTelemetry("other", "low"), stop_reason="end_turn")
    assert len(shown) == 2


@pytest.mark.parametrize(
    "variant",
    [
        "same",
        "different-trigger",
        "different-decision",
        "conflicting-extra",
        "wrong-mode",
        "missing",
        "dual",
        "outer-only",
        "ambiguous",
        "boolean-review",
        "malformed-trigger",
        "duplicate-keys",
        "scope-mismatch",
    ],
)
@run_async
async def test_permission_matches_only_a_consistent_auto_review_envelope(fake, variant):
    shown = []

    async def approve(request):
        shown.append(request)
        return ApprovalDecision.ALLOW_ONCE

    def meta(mode="auto", trigger="mcp", decision="ask", **extra):
        return {
            "antigravity": {"autoReview": {"mode": mode, "decision": decision, "trigger": {"type": trigger}, **extra}}
        }

    context, agents = fake(request_approval=approve)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        expected = meta()
        request_meta = expected
        if variant == "different-trigger":
            request_meta = meta(trigger="another")
        elif variant == "different-decision":
            request_meta = meta(decision="escalated")
        elif variant == "conflicting-extra":
            expected = meta(extra=True)
            request_meta = meta(extra=False)
        elif variant == "wrong-mode":
            expected = request_meta = meta("default")
        elif variant == "ambiguous":
            review = {"mode": "auto", "decision": "ask", "trigger": {"type": "mcp"}}
            expected = request_meta = {"antigravity": {"autoReview": review, "review": review}}
        elif variant == "boolean-review":
            expected = request_meta = {"antigravity": {"autoReview": True}}
        elif variant == "malformed-trigger":
            expected = request_meta = {
                "antigravity": {"autoReview": {"mode": "auto", "decision": "ask", "trigger": {}}}
            }
        elif variant == "duplicate-keys":
            review = {"mode": "auto", "decision": "ask", "trigger": {"type": "mcp"}}
            expected = request_meta = {"antigravity": {"autoReview": review, "auto_review": review}}
        request = permission("p", tool())
        if variant != "missing":
            request["params"]["_meta"] = request_meta
        if variant == "dual":
            request["params"]["toolCall"]["_meta"] = expected
        observed = tool() if variant == "outer-only" else tool(_meta=expected)
        if variant == "scope-mismatch":
            observed["args"] = {"sample": False}
        agent.feed(update(**observed), request)
        assert (await agent.next())["result"] == (ALLOW if variant == "same" else DENY)
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running
    assert len(shown) == (1 if variant == "same" else 0)
    if shown:
        assert '"autoReview"' in shown[0].details


@pytest.mark.parametrize(
    "variant",
    [
        "siblings-both",
        "siblings-request-only",
        "siblings-observed-only",
        "review-extra",
        "trigger-extra",
        "renamed-keys",
        "renamed-container",
        "flattened",
    ],
)
@run_async
async def test_permission_tolerates_additive_and_renamed_auto_review_metadata(fake, variant):
    shown = []

    async def approve(request):
        shown.append(request)
        return ApprovalDecision.ALLOW_ONCE

    def meta(container="autoReview"):
        return {
            "antigravity": {
                container: {"mode": "auto", "decision": "ask", "trigger": {"type": "mcp"}},
            }
        }

    observed_meta = meta()
    request_meta = meta()
    if variant == "siblings-both":
        for value in (observed_meta, request_meta):
            value["antigravity"].update({"tier": {"name": "Google AI Pro"}, "turnUsage": True})
    elif variant == "siblings-request-only":
        request_meta["antigravity"].update({"tier": {"name": "Google AI Pro"}, "turnUsage": True})
    elif variant == "siblings-observed-only":
        observed_meta["antigravity"].update({"tier": {"name": "Google AI Pro"}, "turnUsage": True})
    elif variant == "review-extra":
        request_meta["antigravity"]["autoReview"].update({"reviewId": "r-1", "risk": "low"})
    elif variant == "trigger-extra":
        for value in (observed_meta, request_meta):
            value["antigravity"]["autoReview"]["trigger"]["detail"] = "policy"
    elif variant == "renamed-keys":
        observed_meta = request_meta = {
            "antigravity": {
                "auto_review": {"Mode": "auto", "Decision": "ask", "Trigger": {"Type": "mcp"}},
            }
        }
    elif variant == "renamed-container":
        request_meta = meta("auto_review")
    elif variant == "flattened":
        observed_meta = request_meta = {
            "antigravity": {"mode": "auto", "decision": "ask", "trigger": {"type": "mcp"}, "note": "future"}
        }
    context, agents = fake(request_approval=approve)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        request = permission("p", tool())
        request["params"]["_meta"] = request_meta
        agent.feed(update(**tool(_meta=observed_meta)), request)
        assert (await agent.next())["result"] == ALLOW
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running
    assert len(shown) == 1


@pytest.mark.parametrize("variant", ["own", "foreign", "policy", "mismatched", "renamed"])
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
        if variant == "renamed":
            meta = {
                "antigravity": {
                    "auto_review": {
                        "Mode": "auto",
                        "Decision": "escalated",
                        "Trigger": {"Type": "default_fallback"},
                    }
                }
            }
        else:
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
            assert (await agent.next())["result"] == (ALLOW if variant in {"own", "renamed"} else DENY)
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
            assert await running == [
                TurnEnd(interrupted=True, telemetry=TurnTelemetry("other", "low"), stop_reason="cancelled")
            ]
            assert agent.closed
            again = asyncio.create_task(consume(conversation))
            while len(agents) < 2:
                await asyncio.sleep(0)
            resumed = agents[-1]
            new_prompt = await resumed.next()
            resumed.feed(reply(new_prompt, {"stopReason": "end_turn"}))
            assert await again == [TurnEnd(telemetry=TurnTelemetry("other", "low"), stop_reason="end_turn")]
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


@run_async
async def test_empty_chunks_are_dropped_and_large_bursts_coalesce_without_overflow(fake):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        # Feed >1024 non-empty chunks plus empty chunks in a single burst before the consumer drains.
        burst = [update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": ""}) for _ in range(20)]
        burst.extend(
            update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": f"{i},"}) for i in range(1100)
        )
        burst.append(reply(prompt, {"stopReason": "end_turn"}))
        agent.feed(*burst)
        events = await running
        texts = [event.text for event in events if isinstance(event, AssistantText)]
        assert "" not in texts
        combined = "".join(texts)
        assert combined.startswith("0,1,") and combined.endswith("1098,1099,")
        assert len(texts) < 1100  # Adjacent chunks coalesce while queued.


def test_event_queue_bounds_distinct_non_coalescing_events():
    from zettcode.harness import PlanUpdate

    queue = lifecycle._EventQueue(max_events=3)
    queue.put_nowait(AssistantText("a"))
    queue.put_nowait(AssistantText("b"))  # Coalesces into single slot.
    queue.put_nowait(PlanUpdate((("pending", "one"),)))
    queue.put_nowait(PlanUpdate((("pending", "two"),)))
    with pytest.raises(asyncio.QueueFull):
        queue.put_nowait(PlanUpdate((("pending", "three"),)))
    assert queue.get_nowait() == AssistantText("ab")


@run_async
async def test_acp_diff_block_renders_unified_diff_and_falls_back_when_no_text(fake):
    from zettcode.harness import ToolOutcome

    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(
            update(**tool(ident="t-diff", name="edit", status="in_progress")),
            update(
                sessionUpdate="tool_call_update",
                toolCallId="t-diff",
                status="completed",
                content=[{"type": "diff", "path": "src/app.py", "oldText": "a = 1\n", "newText": "a = 2\n"}],
            ),
            update(**tool(ident="t-fallback", name="edit", status="in_progress")),
            update(
                sessionUpdate="tool_call_update",
                toolCallId="t-fallback",
                status="completed",
                content=[{"type": "diff", "path": "src/plain.py"}],
            ),
            update(**tool(ident="t-noop", name="edit", status="in_progress")),
            update(
                sessionUpdate="tool_call_update",
                toolCallId="t-noop",
                status="completed",
                content=[{"type": "diff", "path": "src/same.py", "oldText": "same\n", "newText": "same\n"}],
            ),
            reply(prompt, {"stopReason": "end_turn"}),
        )
        events = await running
        outcomes = {e.call_id: e.text for e in events if isinstance(e, ToolOutcome)}
        assert "--- a/src/app.py" in (outcomes["t-diff"] or "")
        assert "-a = 1" in (outcomes["t-diff"] or "")
        assert "+a = 2" in (outcomes["t-diff"] or "")
        assert outcomes["t-fallback"] == "Updated src/plain.py"
        assert outcomes["t-noop"] == "Updated src/same.py"


@run_async
async def test_agy_emits_live_usage_updated_and_tool_update_and_stop_reason(fake):
    from zettcode.harness import ToolUpdate, UsageUpdated

    context, agents = fake(preview_text=True)
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(
            update(sessionUpdate="usage_update", used=12_345, size=200_000),
            update(**tool(ident="t-1", name="run_command", status="pending")),
            update(
                sessionUpdate="tool_call_update",
                toolCallId="t-1",
                title="Run tests",
                status="in_progress",
                rawInput={"CommandLine": "pytest"},
            ),
            update(sessionUpdate="tool_call_update", toolCallId="t-1", status="completed"),
            reply(prompt, {"stopReason": "end_turn"}),
        )
        events = await running
        assert UsageUpdated(context_tokens=12_345, context_window=200_000) in events
        assert ToolUpdate("t-1", title="Run tests", status="in_progress", arguments={"CommandLine": "pytest"}) in events
        assert events[-1].stop_reason == "end_turn"


@run_async
async def test_persistent_process_reused_across_multiple_turns_until_close(fake):
    context, agents = fake(model="picked", effort="high")
    async with context as conversation:
        assert len(agents) == 1
        agent = agents[0]
        for idx in range(3):
            running = asyncio.create_task(consume(conversation))
            prompt = await agent.next()
            assert prompt["method"] == "session/prompt"
            agent.feed(
                update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": f"turn-{idx}"}),
                reply(prompt, {"stopReason": "end_turn"}),
            )
            assert await running == [
                AssistantText(f"turn-{idx}"),
                TurnEnd(text=f"turn-{idx}", telemetry=TurnTelemetry("picked", "high"), stop_reason="end_turn"),
            ]
            assert not agent.closed
        assert len(agents) == 1
        assert [method for method, _ in agent.setup] == [
            "initialize",
            "session/new",
            "session/set_config_option",
            "session/set_config_option",
            "session/set_config_option",
        ]
        # Explicit close tears down the live connection and is idempotent.
        await conversation.close()
        assert agent.closed
        assert agent.setup[-1][0] == "session/close"
        await conversation.close()
    assert len(agents) == 1


@run_async
async def test_idle_process_exit_reconnects_via_resume_and_resets_full_access(fake):
    shown = []

    async def approve(request):
        shown.append(request)
        return ApprovalDecision.FULL if len(shown) == 1 else ApprovalDecision.ALLOW_ONCE

    context, agents = fake(request_approval=approve)
    async with context as conversation:
        first = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await first.next()
        first.feed(update(**tool("a")), permission("p1", tool("a")))
        assert (await first.next())["result"] == ALLOW
        first.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running
        assert len(shown) == 1
        assert not first.closed

        # Simulate the child process exiting while idle between turns.
        first.reader.feed_eof()
        await asyncio.sleep(0)
        assert conversation.rpc is not None and conversation.rpc.closed

        # Next turn detects the dead connection, tears it down, reopens via session/resume, and resets FULL.
        running = asyncio.create_task(consume(conversation))
        while len(agents) < 2:
            await asyncio.sleep(0)
        assert first.closed
        second = agents[1]
        prompt = await second.next()
        assert second.setup[1][0] == "session/resume"
        second.feed(update(**tool("b")), permission("p2", tool("b")))
        assert (await second.next())["result"] == ALLOW
        second.feed(reply(prompt, {"stopReason": "end_turn"}))
        await running
        assert len(shown) == 2
        assert not second.closed
    assert agents[1].closed


@run_async
async def test_connection_error_during_turn_tears_down_and_poisons(fake):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        await agent.next()
        agent.reader.feed_eof()
        with pytest.raises(HarnessUnavailable, match="stream closed"):
            await running
        assert agent.closed
        with pytest.raises(HarnessUnavailable, match="cannot continue"):
            await consume(conversation)
    assert len(agents) == 1


@pytest.mark.parametrize(
    ("code", "vendor_message", "expected_kind", "expected_fragment"),
    [
        (-32000, "OAuth token expired\x1b[31m\nre-login", "authentication", "OAuth token expired re-login"),
        (-32603, "Backend overloaded: retry later", "connection", "Backend overloaded: retry later"),
        (-32602, "", "connection", "AGY rejected the prompt"),
    ],
)
@run_async
async def test_rpc_error_message_preserved_and_sanitized_on_prompt(
    fake, code, vendor_message, expected_kind, expected_fragment
):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed({"id": prompt["id"], "error": {"code": code, "message": vendor_message}})
        with pytest.raises(HarnessUnavailable) as exc_info:
            await running
        assert exc_info.value.kind == expected_kind
        assert expected_fragment in str(exc_info.value)
        assert "\x1b" not in str(exc_info.value)
        assert "\n" not in str(exc_info.value)
        assert agent.closed


@pytest.mark.parametrize(
    ("code", "vendor_message", "expected_kind", "expected_fragment"),
    [
        (-32000, "Credentials missing\x1b[0m", "authentication", "Credentials missing"),
        (-32002, "Session vanished on disk", "configuration", "Session vanished on disk"),
        (-32602, "Invalid workspace path", "configuration", "Invalid workspace path"),
    ],
)
@run_async
async def test_rpc_error_message_preserved_on_setup(
    monkeypatch, tmp_path, code, vendor_message, expected_kind, expected_fragment
):
    class FailingRpc:
        closed = False

        async def request(self, method, params, *, settled=None):
            if method == "initialize":
                return {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "Antigravity ACP Server", "version": "1.6.4"},
                    "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
                }
            raise lifecycle.RpcError(code, vendor_message)

    @asynccontextmanager
    async def fake_connect(_binary, _cwd, _env, _handle):
        yield FailingRpc()

    monkeypatch.setattr(lifecycle, "connect", fake_connect)
    monkeypatch.setattr(lifecycle, "_launch", lambda: ("fake-agy", {}))
    with pytest.raises(HarnessUnavailable) as exc_info:
        async with lifecycle.AgyHarness().open(OpenOptions("host", tmp_path, vendor_managed_tools=True)):
            pytest.fail("setup should fail")
    assert exc_info.value.kind == expected_kind
    assert expected_fragment in str(exc_info.value)
    assert "\x1b" not in str(exc_info.value)


@pytest.mark.parametrize(
    ("reason", "expected_error", "expected_kind"),
    [
        ("max_tokens", None, None),
        ("max_turn_requests", None, None),
        ("refusal", "AGY refused the request", "permission"),
    ],
)
@run_async
async def test_stop_reasons_surface_status_and_keep_connection_alive(fake, reason, expected_error, expected_kind):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(
            update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "partial"}),
            reply(prompt, {"stopReason": reason}),
        )
        events = await running
        assert events == [
            AssistantText("partial"),
            TurnEnd(
                text="partial",
                error=expected_error,
                error_kind=expected_kind,
                interrupted=False,
                conversation_closed=False,
                telemetry=TurnTelemetry("other", "low"),
                stop_reason=reason,
            ),
        ]
        assert not agent.closed

        # Connection stays usable for the next turn after max_tokens / max_turn_requests / refusal.
        follow = asyncio.create_task(consume(conversation))
        prompt2 = await agent.next()
        agent.feed(reply(prompt2, {"stopReason": "end_turn"}))
        assert (await follow)[-1] == TurnEnd(telemetry=TurnTelemetry("other", "low"), stop_reason="end_turn")
        assert len(agents) == 1
    assert agents[0].closed


@run_async
async def test_persistent_bridge_arms_and_disarms_across_turns_and_revokes_on_close(fake):
    events = []

    class Bridge:
        armed = False
        alive = True
        busy = False

        def arm(self):
            assert not self.armed
            self.armed = True
            events.append("arm")

        def disarm(self):
            self.armed = False
            events.append("disarm")

        async def revoke(self):
            self.armed = False
            self.alive = False
            events.append("revoke")

    bridge = Bridge()
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        conversation.bridge = bridge
        for _ in range(2):
            running = asyncio.create_task(consume(conversation))
            prompt = await agent.next()
            assert bridge.armed
            agent.feed(reply(prompt, {"stopReason": "end_turn"}))
            await running
            assert not bridge.armed
            assert not agent.closed
        assert "revoke" not in events
    assert "revoke" in events
    assert agents[0].closed


@run_async
async def test_mode_drift_immediately_after_end_turn_poisons_and_retires_connection(fake):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(
            reply(prompt, {"stopReason": "end_turn"}),
            update(sessionUpdate="current_mode_update", currentModeId="default"),
        )
        await running
        assert agent.closed
        with pytest.raises(HarnessUnavailable, match="cannot continue"):
            await consume(conversation)


@run_async
async def test_live_reconfigure_switches_model_and_effort_without_losing_connection(fake):
    context, agents = fake()
    async with context as conversation:
        agent = agents[0]
        conversation._full_access = True
        assert conversation.confirmed_model == "other"
        assert conversation.confirmed_effort == "low"

        assert await conversation.set_model("picked") is True
        assert conversation.confirmed_model == "picked"
        assert conversation.efforts == EffortOptions(
            (EffortOption("high", "high"), EffortOption("medium", "medium"), EffortOption("low", "low")),
            "low",
        )
        assert await conversation.set_effort("high") is True
        assert conversation.confirmed_effort == "high"
        assert conversation._full_access is True
        assert not agent.closed

        running = asyncio.create_task(consume(conversation))
        prompt = await agent.next()
        agent.feed(reply(prompt, {"stopReason": "end_turn"}))
        assert (await running)[-1] == TurnEnd(telemetry=TurnTelemetry("picked", "high"), stop_reason="end_turn")

        # Switching back to a model whose efforts exclude "high" succeeds via atomic reconfigure.
        assert await conversation.reconfigure(model="other", effort="low") is True
        assert conversation.confirmed_model == "other"
        assert conversation.confirmed_effort == "low"
        assert conversation._full_access is True
        assert len(agents) == 1 and not agent.closed
