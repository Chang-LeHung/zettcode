"""Required operations and conservative defaults for every harness adapter."""

import asyncio

import pytest

from zettcode.harness import Capabilities, Conversation, Harness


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
    with pytest.raises(NotImplementedError):
        asyncio.run(Conversation.interrupt(object()))
