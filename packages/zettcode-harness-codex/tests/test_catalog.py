from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest
from openai_codex import CodexError
from openai_codex.types import ModelListResponse

from zettcode.harness import EffortOption, HarnessModel
from zettcode.harness_codex import discover_models


def page(*rows, cursor=None):
    return ModelListResponse.model_validate(
        {
            "nextCursor": cursor,
            "data": [
                {
                    "id": identifier,
                    "model": identifier,
                    "displayName": label,
                    "description": "",
                    "defaultReasoningEffort": "medium",
                    "supportedReasoningEfforts": [],
                    "isDefault": False,
                    "hidden": hidden,
                }
                for identifier, label, hidden in rows
            ],
        }
    )


@pytest.fixture
def client(monkeypatch):
    constructor = Mock()
    monkeypatch.setattr("openai_codex.client.CodexClient", constructor)
    return constructor, constructor.return_value


def test_codex_registration_loads_the_lazy_catalog_without_loading_the_vendor_sdk():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from importlib.metadata import distribution
from zettcode.harness_codex import discover_models
points = [point for point in distribution('zettcode-harness-codex').entry_points if point.group == 'zettcode.harnesses']
assert [point.name for point in points] == ['codex']
registered = points[0].load()
assert registered.discover_models is discover_models
assert registered.descriptor.id == 'codex'
assert registered.descriptor.capabilities.daemon_read_only
assert registered.descriptor.capabilities.foreground_broker
assert 'openai_codex' not in sys.modules
assert 'zettcode.harness_codex.lifecycle' not in sys.modules
""",
        ],
        check=True,
    )


async def test_discovery_pages_and_filters_catalog_without_opening_a_thread(client, tmp_path):
    constructor, instance = client
    instance.request.side_effect = [
        page(("alpha", "Alpha", False), ("hidden", "Hidden", True), ("invalid:id", "Invalid", False), cursor="next"),
        page(("alpha", "Duplicate", False), ("beta", "Bad\x1bLabel", False), ("white space", "Invalid", False)),
    ]
    assert await discover_models(tmp_path) == (HarnessModel("alpha", "Alpha"), HarnessModel("beta", "beta"))
    config = constructor.call_args.args[0]
    assert config.cwd == str(tmp_path)
    assert config.codex_bin is None  # Use the SDK's pinned bundled runtime, not PATH.
    with pytest.raises(CodexError, match="Unexpected server request"):
        constructor.call_args.kwargs["approval_handler"]("item/commandExecution/requestApproval", None)
    assert [call.args for call in instance.request.call_args_list] == [
        ("model/list", {"includeHidden": False}),
        ("model/list", {"includeHidden": False, "cursor": "next"}),
    ]
    assert [call[0] for call in instance.method_calls] == ["start", "initialize", "request", "request", "close"]


@pytest.mark.parametrize("failure", ["start", "initialize", "request"])
async def test_discovery_closes_after_sdk_failure(client, tmp_path, failure):
    _, instance = client
    getattr(instance, failure).side_effect = CodexError("failed")
    with pytest.raises(CodexError, match="failed"):
        await discover_models(tmp_path)
    instance.close.assert_called_once_with()


async def test_discovery_closes_after_repeated_pagination_cursor(client, tmp_path):
    _, instance = client
    instance.request.return_value = page(cursor="same")
    with pytest.raises(CodexError, match="repeated a pagination cursor"):
        await discover_models(tmp_path)
    assert instance.request.call_count == 2
    instance.close.assert_called_once_with()


async def test_discovery_cancellation_waits_for_launch_then_closes(client, tmp_path):
    _, instance = client
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def start():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)

    instance.start.side_effect = start
    task = asyncio.create_task(discover_models(tmp_path))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        instance.close.assert_not_called()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    instance.close.assert_called_once_with()
    instance.initialize.assert_not_called()


async def test_discovery_closes_on_cancel_during_model_list(client, tmp_path):
    _, instance = client
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def request(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)
        return page()

    instance.request.side_effect = request
    instance.close.side_effect = release.set
    task = asyncio.create_task(discover_models(tmp_path))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
    finally:
        release.set()
    instance.close.assert_called_once_with()


async def test_discovery_captures_supported_reasoning_efforts_on_models(client, tmp_path):
    _, instance = client
    instance.request.return_value = ModelListResponse.model_validate(
        {
            "nextCursor": None,
            "data": [
                {
                    "id": "gpt-5.4",
                    "model": "gpt-5.4",
                    "displayName": "GPT-5.4",
                    "description": "",
                    "defaultReasoningEffort": "medium",
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "none", "description": "No  reasoning"},
                        {"reasoningEffort": "low", "description": "Fast"},
                        {"reasoningEffort": "medium", "description": "Balanced"},
                        {"reasoningEffort": "high", "description": "Deep"},
                    ],
                    "isDefault": True,
                    "hidden": False,
                }
            ],
        }
    )
    assert await discover_models(tmp_path) == (
        HarnessModel(
            "gpt-5.4",
            "GPT-5.4",
            efforts=(
                EffortOption("none", "No reasoning"),
                EffortOption("low", "Fast"),
                EffortOption("medium", "Balanced"),
                EffortOption("high", "Deep"),
            ),
            default_effort="medium",
            supports_effort=True,
        ),
    )
