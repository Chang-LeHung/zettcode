"""ACP v1 protocol negotiation and 1.6.4-shaped discovery without the local agy binary."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from zettcode.harness import HarnessCommand, HarnessInputCatalog, HarnessModel, HarnessUnavailable
from zettcode.harness_agy import lifecycle
from zettcode.harness_agy.lifecycle import discover_input, discover_models

MODELS = (
    ("gemini-4-neon", "Gemini Neon"),
    ("gemini-4-carbon", "Gemini Carbon"),
    ("gemini-helium", "Gemini Helium"),
    ("gemini-4-hydrogen", "Gemini Hydrogen"),
    ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
)


def config_options(version: str = "1.6.4") -> list[dict[str, Any]]:
    assert version
    return [
        {
            "id": "model",
            "name": "Model",
            "category": "model",
            "type": "select",
            "currentValue": "gemini-4-neon",
            "options": [{"value": key, "name": label} for key, label in MODELS],
        },
        {
            "id": "thought_level",
            "name": "Thinking Level",
            "category": "thought_level",
            "type": "select",
            "currentValue": "high",
            "options": [{"value": level, "name": level.title()} for level in ("low", "medium", "high", "xhigh")],
        },
        {
            "id": "mode",
            "name": "Mode",
            "category": "mode",
            "type": "select",
            "currentValue": "default",
            "options": [{"value": mode, "name": mode.title()} for mode in ("default", "accept-edits", "auto", "plan")],
        },
    ]


def handshake(version: str = "1.6.4", protocol: int | str | bool = 1, **extra: Any) -> dict[str, Any]:
    return {
        "protocolVersion": protocol,
        "agentInfo": {"name": "Antigravity ACP Server", "version": version},
        "agentCapabilities": {
            "loadSession": True,
            "promptCapabilities": {"image": True, "audio": True, "embeddedContext": True},
            "sessionCapabilities": {"resume": {}, "close": {}, "load": {}, "list": {}},
            "mcpCapabilities": {"http": True},
            "_meta": {
                "antigravity": {
                    "tier": True,
                    "systemPrompt": {"append": True},
                    "autoReview": True,
                    "turnUsage": True,
                }
            },
        },
        "authMethods": [{"id": "oauth-personal", "name": "Continue with Google"}],
        **extra,
    }


class FakeRpc:
    def __init__(
        self,
        handler: Any,
        initialize: dict[str, Any],
        *,
        session_new: dict[str, Any] | None = None,
        commands: list[dict[str, Any]] | None = None,
    ) -> None:
        self.handler = handler
        self.initialize = initialize
        self.session_new = session_new or {}
        self.commands = commands
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.closed: list[str] = []

    async def request(self, method: str, params: dict[str, Any], *, settled: Any = None) -> dict[str, Any]:
        self.sent.append((method, params))
        if method == "initialize":
            return self.initialize
        if method == "session/new":
            if self.commands is not None:
                self.handler(
                    "session/update",
                    {
                        "sessionId": "sid-1",
                        "update": {
                            "sessionUpdate": "available_commands_update",
                            "availableCommands": self.commands,
                        },
                    },
                    None,
                )
            return {"sessionId": "sid-1", **self.session_new}
        if method == "session/close":
            self.closed.append(params["sessionId"])
            return {}
        raise AssertionError(method)


def connect_fixture(monkeypatch: pytest.MonkeyPatch, rpc: FakeRpc) -> None:
    @asynccontextmanager
    async def fake_connect(_binary: str, _workspace: Path, _env: dict[str, str], handler: Any):
        rpc.handler = handler
        yield rpc

    monkeypatch.setattr(lifecycle, "_launch", lambda: ("fake-agy", {}))
    monkeypatch.setattr(lifecycle, "connect", fake_connect)


@pytest.mark.parametrize("version", ["1.5.30", "1.6.4", "1.7.0", "2.0.0"])
async def test_discover_models_accepts_acp_v1_versions_and_returns_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    rpc = FakeRpc(None, handshake(version), session_new={"configOptions": config_options()})
    connect_fixture(monkeypatch, rpc)
    assert await discover_models(tmp_path) == tuple(HarnessModel(key, label) for key, label in MODELS)
    assert [method for method, _ in rpc.sent] == ["initialize", "session/new", "session/close"]
    assert rpc.sent[0][1]["protocolVersion"] == 1
    assert rpc.closed == ["sid-1"]


async def test_discover_models_requires_an_offered_auto_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    options = config_options()
    options[2]["options"] = [{"value": "default", "name": "Default"}]
    rpc = FakeRpc(None, handshake(), session_new={"configOptions": options})
    connect_fixture(monkeypatch, rpc)
    assert await discover_models(tmp_path) == ()
    assert rpc.closed == ["sid-1"]


@pytest.mark.parametrize(
    "initialize",
    [
        handshake("1.6.4", protocol=2),
        handshake("1.6.4", protocol="1"),
        handshake("1.6.4", protocol=True),
        {key: value for key, value in handshake().items() if key != "agentInfo"},
        {**handshake(), "agentInfo": "1.6.4"},
        {**handshake(), "agentInfo": {"name": "Antigravity ACP Server"}},
        {**handshake(), "agentInfo": {"version": ""}},
        {**handshake(), "agentInfo": {"version": "1.6.4\n"}},
        {**handshake(), "agentInfo": {"version": 1604}},
        {key: value for key, value in handshake().items() if key != "agentCapabilities"},
    ],
)
async def test_discover_models_fails_closed_on_an_unsupported_handshake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initialize: dict[str, Any]
) -> None:
    rpc = FakeRpc(None, initialize, session_new={"configOptions": config_options()})
    connect_fixture(monkeypatch, rpc)
    with pytest.raises(HarnessUnavailable) as error:
        await discover_models(tmp_path)
    assert "1.5.30" not in str(error.value)
    assert [method for method, _ in rpc.sent] == ["initialize"]
    assert rpc.closed == []


async def test_protocol_error_names_acp_v1_and_recommended_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rpc = FakeRpc(None, handshake("1.6.4", protocol=2), session_new={"configOptions": config_options()})
    connect_fixture(monkeypatch, rpc)
    with pytest.raises(HarnessUnavailable, match=r"ACP protocol v1 \(1\.6\.4\+ recommended\)"):
        await discover_models(tmp_path)


async def test_discover_input_reads_acp_v1_commands_and_closes_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = [
        {"name": "plan", "description": "Draft a plan", "input": {"hint": "<goal>"}},
        {"name": "/compact", "description": "Compact context"},
    ]
    rpc = FakeRpc(None, handshake(), commands=commands)
    connect_fixture(monkeypatch, rpc)
    catalog = await discover_input(tmp_path)
    assert catalog == HarnessInputCatalog(
        commands=(HarnessCommand("/plan", "Draft a plan", "<goal>"), HarnessCommand("/compact", "Compact context"))
    )
    assert [method for method, _ in rpc.sent] == ["initialize", "session/new", "session/close"]
    assert rpc.closed == ["sid-1"]


async def test_discover_catalog_reads_models_and_commands_in_single_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zettcode.harness import HarnessCatalog
    from zettcode.harness_agy.lifecycle import discover_catalog

    commands = [{"name": "plan", "description": "Draft a plan", "input": {"hint": "<goal>"}}]
    rpc = FakeRpc(None, handshake(), session_new={"configOptions": config_options()}, commands=commands)
    connect_fixture(monkeypatch, rpc)
    catalog = await discover_catalog(tmp_path)
    assert isinstance(catalog, HarnessCatalog)
    assert catalog.models == tuple(HarnessModel(key, label) for key, label in MODELS)
    assert catalog.input == HarnessInputCatalog(commands=(HarnessCommand("/plan", "Draft a plan", "<goal>"),))
    assert [method for method, _ in rpc.sent] == ["initialize", "session/new", "session/close"]
    assert rpc.closed == ["sid-1"]
