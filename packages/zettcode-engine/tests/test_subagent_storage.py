"""Subagent profile bindings only live as long as the child can use them."""

import pytest
from zett_agent.agent import AgentRunConfig, AgentRunContext, AgentState

from sdk_helpers import ScriptedModel
from zettcode.engine.extensions.capabilities import ModelCapabilities
from zettcode.engine.extensions.relay import RelayingAgent
from zettcode.engine.extensions.subagents import build_subagents, subagent_extension
from zettcode.engine.storage import SessionStore


async def test_failed_child_creation_forgets_its_agent_name(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "store", tmp_path / "workspace")
    model = ScriptedModel()
    capabilities = ModelCapabilities({})
    definition, *_ = build_subagents(model=model, persistence=store, capabilities=capabilities)
    extension = subagent_extension(model=model, persistence=store, capabilities=capabilities)
    parent = AgentRunContext(AgentRunConfig(session_id="parent"), AgentState(), {}, model=model)

    async def fail_create(_model, *, config, **_kwargs):
        assert config.session_id == "child"
        assert store._agent_names["child"] == definition.name
        raise RuntimeError("child creation failed")

    monkeypatch.setattr(RelayingAgent, "create", fail_create)
    with pytest.raises(RuntimeError, match="child creation failed"):
        await extension._create_child(definition, "child", parent)

    assert "child" not in store._agent_names
