"""Required operations and conservative defaults for every harness adapter."""

import asyncio
from pathlib import Path

import pytest

from zettcode.harness import Capabilities, Conversation, Harness, OpenOptions


def test_missing_required_operations_prevent_construction():
    class MissingOpen(Harness):
        pass

    class MissingTurn(Conversation):
        resume_handle = None

    with pytest.raises(TypeError, match="open"):
        MissingOpen()
    with pytest.raises(TypeError, match="turn"):
        MissingTurn()


def test_optional_capabilities_are_not_enabled_by_default():
    capabilities = Capabilities()
    assert not capabilities.resume and not capabilities.select_model and capabilities.interrupt_timeout is None
    assert capabilities.foreground_approval is None and not capabilities.operator_approval
    assert not capabilities.foreground_workspace_write and not capabilities.foreground_plan
    assert not capabilities.select_effort
    options = OpenOptions("session", Path("."))
    assert options.effort is None
    assert options.request_approval is None and not options.operator_approval and not options.vendor_managed_tools
    with pytest.raises(NotImplementedError):
        asyncio.run(Conversation.interrupt(object()))
