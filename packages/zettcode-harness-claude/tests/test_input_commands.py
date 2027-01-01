"""Tests for Claude Code slash command discovery and live init merging."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from zettcode import harness_claude
from zettcode.harness import HarnessCommand, HarnessInputCatalog
from zettcode.harness_claude import ClaudeConversation, _parse_init_commands, _parse_server_commands, discover_input
from zettcode.harness_claude_catalog import registration


def test_parse_server_commands_normalizes_and_filters_control_chars() -> None:
    info: dict[str, Any] = {
        "commands": [
            {"name": "compact", "description": "Compact conversation", "argumentHint": "[instructions]"},
            {"name": "/review", "description": "Review PR"},
            "cost",
            {"name": "bad name", "description": "spaces are invalid"},
            {"name": "ctrl", "description": "ok\x00bad"},
            {"name": "compact", "description": "duplicate ignored"},
        ]
    }
    parsed = _parse_server_commands(info)
    assert parsed == (
        HarnessCommand("/compact", "Compact conversation", "[instructions]"),
        HarnessCommand("/review", "Review PR", ""),
        HarnessCommand("/cost", "", ""),
        HarnessCommand("/ctrl", "", ""),
    )


def test_parse_server_commands_tolerates_new_fields_and_slash_commands():
    parsed = _parse_server_commands(
        {
            "commands": [
                {"name": "compact", "description": "Compact", "argumentHint": "[x]", "futureField": {"a": 1}},
            ],
            "slash_commands": [
                "/plan",
                {"name": "review", "description": "Review", "extra": True},
            ],
            "futureServerInfo": {"capabilities": ["x"]},
        }
    )
    assert parsed == (
        HarnessCommand("/compact", "Compact", "[x]"),
        HarnessCommand("/plan", "", ""),
        HarnessCommand("/review", "Review", ""),
    )


def test_parse_commands_excludes_terminal_and_ink_ui_only_commands() -> None:
    server_parsed = _parse_server_commands(
        {
            "commands": [
                {"name": "compact", "description": "Compact"},
                {"name": "login", "description": "Interactive login"},
                {"name": "model", "description": "Interactive model picker"},
                {"name": "effort", "description": "Interactive effort picker"},
                {"name": "custom-tui", "description": "Terminal bound"},
                {"name": "security-review", "description": "Audit diff"},
            ],
            "terminal_slash_commands": ["custom-tui", "/exit"],
        }
    )
    assert server_parsed == (
        HarnessCommand("/compact", "Compact", ""),
        HarnessCommand("/security-review", "Audit diff", ""),
    )
    init_parsed = _parse_init_commands(
        {
            "slash_commands": ["compact", "exit", "vim", "theme", "custom-tui", "pr-comments"],
            "terminal_slash_commands": ["custom-tui"],
            "skills": ["deploy"],
        }
    )
    assert init_parsed == (
        HarnessCommand("/compact"),
        HarnessCommand("/pr-comments"),
        HarnessCommand("/deploy"),
    )


def test_parse_init_commands_reads_slash_commands_and_skills() -> None:
    parsed = _parse_init_commands(
        {
            "slash_commands": ["compact", "/plan", "bad cmd"],
            "skills": ["my-skill", "compact"],
        }
    )
    assert parsed == (
        HarnessCommand("/compact"),
        HarnessCommand("/plan"),
        HarnessCommand("/my-skill"),
    )


def test_parse_init_commands_tolerates_new_fields_and_object_rows() -> None:
    parsed = _parse_init_commands(
        {
            "slash_commands": ["compact"],
            "skills": [{"name": "my-skill", "description": "Skill", "argumentHint": "<x>", "future": True}],
            "commands": [{"name": "/extra"}],
            "futureInitField": {"nested": [1]},
        }
    )
    assert parsed == (
        HarnessCommand("/compact"),
        HarnessCommand("/my-skill", "Skill", "<x>"),
        HarnessCommand("/extra"),
    )


def test_conversation_merges_available_commands_and_registration_exposes_discover_input() -> None:
    conv = ClaudeConversation(
        client=None,  # type: ignore[arg-type]
        session_id="sess-1",
        available_commands=(HarnessCommand("/compact", "Compact"),),
    )
    conv._merge_commands((HarnessCommand("/compact", "ignored"), HarnessCommand("/review")))
    assert conv.available_commands == (
        HarnessCommand("/compact", "Compact"),
        HarnessCommand("/review"),
    )
    assert registration.discover_input is not None


@pytest.mark.asyncio
async def test_discover_input_uses_isolated_options_and_disconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[Any] = []
    disconnected: list[bool] = []

    class _FakeClient:
        def __init__(self, *, options: Any) -> None:
            captured.append(options)

        async def connect(self) -> None:
            return None

        async def get_server_info(self) -> dict[str, Any]:
            return {"commands": [{"name": "compact", "description": "Compact context"}]}

        async def disconnect(self) -> None:
            disconnected.append(True)

    monkeypatch.setattr(harness_claude, "ClaudeSDKClient", _FakeClient)
    catalog = await discover_input(tmp_path)
    assert catalog == HarnessInputCatalog(commands=(HarnessCommand("/compact", "Compact context"),))
    assert disconnected == [True]
    opts = captured[0]
    assert opts.cwd == tmp_path
    assert opts.setting_sources == []
    assert opts.tools == []
    assert opts.allowed_tools == []
    assert opts.strict_mcp_config is True
    assert "no-session-persistence" in opts.extra_args
