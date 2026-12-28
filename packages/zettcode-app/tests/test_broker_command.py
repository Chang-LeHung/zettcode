"""Tests for /broker slash command and broker disconnect recovery hint."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from zettcode.app.agent.agent import TerminalAgent
from zettcode.app.ui import ZettCodeApp
from zettcode.config import ModelConfig, ZettCodeConfig
from zettcode.plugin_api.commands import CommandContext


def _make_app(tmp_path: Path) -> ZettCodeApp:
    cfg = ZettCodeConfig(
        workspace=tmp_path,
        store=tmp_path / "sessions",
        models=(ModelConfig(model="test-model", token="test-token"),),
        plugins_enabled=False,
        skills_enabled=False,
        mcp_enabled=False,
    )
    app = ZettCodeApp(TerminalAgent.preview(cfg))
    app.app.resize(100, 30)
    app.app.mount()
    return app


def test_messaging_problem_suggests_broker_restart(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    app._messaging_problem("no session broker answered")
    notices = [getattr(entry, "text", "") for entry in app.transcript.entries]
    assert any("/broker restart" in text and "zettcode broker restart" in text for text in notices)


@pytest.mark.asyncio
async def test_broker_command_status_and_restart(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    from zettcode.broker import cli as broker_cli
    from zettcode.broker import files as broker_files

    cmd = next(c for c in app.commands if c.name == "/broker")
    assert cmd.handler is not None
    ui = SimpleNamespace(notice=lambda _m: None, notify=lambda _m: None)
    ctx_status = CommandContext(argument="status", ui=ui, host=app)  # type: ignore[arg-type]
    with (
        patch.object(broker_files, "broker_dir", return_value=tmp_path),
        patch.object(broker_cli, "running", return_value=False),
        patch.object(broker_files, "read_note", return_value=None),
    ):
        result = await cmd.handler(ctx_status)
    assert result.message is not None and "/broker restart" in result.message

    called: list[str] = []

    def fake_restart(_d: Path, companions: object = None, *, assume_yes: bool = False, out=None, err=None) -> int:
        called.append(f"restart:{assume_yes}:{companions is not None}")
        print("broker 123 listening on port 4567", file=out)
        return broker_cli.EXIT_OK

    ctx_restart = CommandContext(argument="restart", ui=ui, host=app)  # type: ignore[arg-type]
    with (
        patch.object(broker_files, "broker_dir", return_value=tmp_path),
        patch.object(broker_cli, "restart", side_effect=fake_restart),
    ):
        res = await cmd.handler(ctx_restart)
    assert called == ["restart:True:True"]
    assert res.message is not None and "broker 123 listening" in res.message
