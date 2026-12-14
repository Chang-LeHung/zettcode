"""Tests for AGY ACP ``available_commands_update`` parsing, handling, and discovery."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from zettcode.harness import HarnessCommand, HarnessInputCatalog, OpenOptions
from zettcode.harness_agy import lifecycle
from zettcode.harness_agy.catalog import registration
from zettcode.harness_agy.lifecycle import AgyConversation, _parse_acp_commands, discover_input


def test_parse_acp_commands_reads_name_description_and_hint() -> None:
    parsed = _parse_acp_commands(
        [
            {"name": "plan", "description": "Draft a plan", "input": {"hint": "<goal>"}},
            {"name": "/compact", "description": "Compact context"},
            {"name": "bad cmd", "description": "invalid"},
            {"name": "plan", "description": "duplicate"},
        ]
    )
    assert parsed == (
        HarnessCommand("/plan", "Draft a plan", "<goal>"),
        HarnessCommand("/compact", "Compact context", ""),
    )


def test_agy_conversation_updates_available_commands_from_acp_notification(tmp_path: Path) -> None:
    conv = AgyConversation(OpenOptions("s1", tmp_path), "agy", {})
    conv.vendor_id = "vendor-1"
    conv._handle(
        "session/update",
        {
            "sessionId": "vendor-1",
            "update": {
                "sessionUpdate": "available_commands_update",
                "availableCommands": [
                    {"name": "grill-me", "description": "Interview on plan", "input": {"hint": "topic"}}
                ],
            },
        },
        None,
    )
    assert conv.available_commands == (HarnessCommand("/grill-me", "Interview on plan", "topic"),)
    assert registration.discover_input is not None


@pytest.mark.asyncio
async def test_agy_discover_input_collects_commands_and_closes_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[str] = []

    class _FakeRpc:
        def __init__(self, handler: Any) -> None:
            self._handler = handler

        async def request(self, method: str, params: dict[str, Any], *, settled: Any = None) -> dict[str, Any]:
            if method == "session/new":
                self._handler(
                    "session/update",
                    {
                        "sessionId": "other-session",
                        "update": {
                            "sessionUpdate": "available_commands_update",
                            "availableCommands": [{"name": "foreign", "description": "Must be ignored"}],
                        },
                    },
                    None,
                )
                self._handler(
                    "session/update",
                    {
                        "sessionId": "sid-1",
                        "update": {
                            "sessionUpdate": "available_commands_update",
                            "availableCommands": [{"name": "plan", "description": "Plan work"}],
                        },
                    },
                    None,
                )
                return {"sessionId": "sid-1"}
            if method == "session/close":
                closed.append(params["sessionId"])
                return {}
            return {}

    @asynccontextmanager
    async def _fake_connect(_binary: str, _workspace: Path, _env: dict[str, str], handler: Any):
        yield _FakeRpc(handler)

    async def _fake_init(_rpc: Any, *, questions: bool) -> dict[str, Any]:
        assert questions is False
        return {}

    monkeypatch.setattr(lifecycle, "_launch", lambda: ("agy", {}))
    monkeypatch.setattr(lifecycle, "connect", _fake_connect)
    monkeypatch.setattr(lifecycle, "_initialize", _fake_init)

    catalog = await discover_input(tmp_path)
    assert catalog == HarnessInputCatalog(commands=(HarnessCommand("/plan", "Plan work"),))
    assert closed == ["sid-1"]
