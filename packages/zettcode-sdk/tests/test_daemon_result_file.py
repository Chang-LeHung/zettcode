"""The optional execution-result file a daemon writes when a direct turn ends."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from zettcode.daemon import run as run_module
from zettcode.daemon.run import Daemon, Options, write_execution_result
from zettcode.sdk.errors import RunError
from zettcode.sdk.types import DIRECT_EMPTY, DIRECT_FAILED, IncomingMessage


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A workspace, a daemon folder and a broker folder of this test's own."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = tmp_path / "config.toml"
    config.write_text('[[models]]\nmodel = "fake"\ntoken = "t"\n', encoding="utf-8")
    monkeypatch.setenv("ZETTCODE_CONFIG", str(config))
    monkeypatch.setenv("ZETTCODE_DAEMON_DIR", str(tmp_path / "daemon"))
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    return workspace


def _temp_files(folder: Path) -> list[str]:
    if not folder.exists():
        return []
    return sorted(item.name for item in folder.iterdir() if item.name.endswith(".tmp"))


class _Run:
    """One scripted prompt or relay: an exception raises on entry, a string is the final answer."""

    def __init__(self, outcome: BaseException | str | None) -> None:
        self.outcome = outcome
        self.result = SimpleNamespace(text=outcome) if isinstance(outcome, str) else None

    async def __aenter__(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _Session:
    id = "01a1"
    title = None

    def __init__(self, outcomes: list[BaseException | str | None]) -> None:
        self.outcomes = list(outcomes)

    def _next(self) -> _Run:
        return _Run(self.outcomes.pop(0) if self.outcomes else None)

    async def resumable(self):
        return None

    def prompt(self, text, images=(), *, on_approval=None, relay=None):
        return self._next()

    def relay(self, message, *, on_approval=None):
        return self._next()


class _Client:
    """A client whose ``send_back`` snapshots the result file at the moment the sender is told."""

    def __init__(self, outcomes: list[BaseException | str | None], result: Path) -> None:
        self.session = _Session(outcomes)
        self.model = SimpleNamespace(name="fake", context_window=200_000)
        self.effort = "low"
        self.result = result
        self.seen: list[tuple[str, dict[str, object] | None]] = []

    def _export_daemon_state(self) -> dict[str, object]:
        return {}

    def _snapshot(self) -> dict[str, object] | None:
        if not self.result.exists():
            return None
        return json.loads(self.result.read_text(encoding="utf-8"))

    async def send_back(self, incoming, text: str):
        self.seen.append((text, self._snapshot()))
        return True


def test_write_execution_result_writes_the_json_content_and_creates_parents(tmp_path):
    path = tmp_path / "nested" / "deeper" / "result.json"

    assert write_execution_result(path, status="completed", text="done", daemon_session_id="01abc") is True

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "completed"
    assert data["text"] == "done"
    assert data["daemon_session_id"] == "01abc"
    assert data["sender_id"] is None
    assert isinstance(data["finished_at"], float)
    assert set(data) == {"status", "text", "daemon_session_id", "sender_id", "finished_at"}
    assert [item.name for item in path.parent.iterdir()] == ["result.json"]


def test_write_execution_result_never_overwrites_an_existing_file(tmp_path):
    path = tmp_path / "result.json"
    assert write_execution_result(path, status="completed", text="first", daemon_session_id="01abc") is True
    before = path.read_bytes()

    assert write_execution_result(path, status="failed", text="second", daemon_session_id="01abc") is False

    assert path.read_bytes() == before
    assert [item.name for item in tmp_path.iterdir()] == ["result.json"]


def test_write_execution_result_swallows_an_os_error_without_leaving_temp_files(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    assert (
        write_execution_result(blocker / "result.json", status="completed", text="done", daemon_session_id="01abc")
        is False
    )

    assert [item.name for item in tmp_path.iterdir()] == ["blocker"]


def test_write_execution_result_cleans_up_its_temp_file_when_the_link_fails(tmp_path, monkeypatch):
    def broken_link(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(run_module.os, "link", broken_link)
    path = tmp_path / "result.json"

    assert write_execution_result(path, status="completed", text="done", daemon_session_id="01abc") is False

    assert not path.exists()
    assert _temp_files(tmp_path) == []
    assert list(tmp_path.iterdir()) == []


async def test_a_direct_success_writes_the_result_before_telling_the_sender(home, tmp_path):
    result = tmp_path / "nested" / "result.json"
    client = _Client(["final answer"], result)
    daemon = Daemon(client, Options(workspace=home, token="t", result_file=str(result), parent_session_id="web"))

    await daemon._turn(IncomingMessage("web", "web-gateway", "run it", via="user", direct=True))

    assert client.seen and client.seen[0][0] == "final answer"
    during = client.seen[0][1]
    assert during is not None, "the result file must exist before the sender is told"
    assert during["status"] == "completed"
    assert during["text"] == "final answer"
    assert during["daemon_session_id"] == "01a1"
    assert isinstance(during["finished_at"], float)
    assert json.loads(result.read_text(encoding="utf-8")) == during
    assert _temp_files(result.parent) == []


async def test_a_direct_success_with_a_blank_answer_records_the_empty_message(home, tmp_path):
    result = tmp_path / "result.json"
    client = _Client(["   "], result)
    daemon = Daemon(client, Options(workspace=home, token="t", result_file=str(result), parent_session_id="web"))

    await daemon._turn(IncomingMessage("web", "web-gateway", "run it", via="user", direct=True))

    assert client.seen and client.seen[0][0] == DIRECT_EMPTY
    assert client.seen[0][1] is not None
    assert client.seen[0][1]["status"] == "completed"
    assert client.seen[0][1]["text"] == DIRECT_EMPTY


async def test_a_direct_failure_writes_the_result_before_telling_the_sender(home, tmp_path):
    result = tmp_path / "result.json"
    client = _Client([RunError("bad key")], result)
    daemon = Daemon(client, Options(workspace=home, token="t", result_file=str(result), parent_session_id="web"))

    await daemon._turn(IncomingMessage("web", "web-gateway", "run it", via="user", direct=True))

    sent, during = client.seen[0]
    assert during is not None, "the result file must exist before the sender is told"
    assert during["status"] == "failed"
    assert during["text"] == f"{DIRECT_FAILED}bad key"
    assert sent == during["text"]
    assert json.loads(result.read_text(encoding="utf-8")) == during


async def test_a_relayed_turn_never_writes_a_result_file(home, tmp_path):
    result = tmp_path / "result.json"
    client = _Client(["relayed"], result)
    daemon = Daemon(client, Options(workspace=home, token="t", result_file=str(result)))

    await daemon._turn(IncomingMessage("peer", "peer", "from a colleague"))

    assert client.seen == []
    assert not result.exists()


async def test_the_result_file_is_written_once_per_launch(home, tmp_path):
    result = tmp_path / "result.json"
    client = _Client(["first answer", "second answer"], result)
    daemon = Daemon(client, Options(workspace=home, token="t", result_file=str(result), parent_session_id="web"))

    direct = IncomingMessage("web", "web-gateway", "run it", via="user", direct=True)
    await daemon._turn(direct)
    await daemon._turn(direct)

    assert json.loads(result.read_text(encoding="utf-8"))["text"] == "first answer"
    assert [snapshot["text"] for _, snapshot in client.seen if snapshot is not None] == [
        "first answer",
        "first answer",
    ]


def test_the_command_passes_the_result_file(home):
    from zettcode.daemon.process import Daemons

    argv = Daemons()._command(Options(workspace=home, token="t", result_file="/tmp/result.json"))

    index = argv.index("--result-file")
    assert argv[index + 1] == "/tmp/result.json"


async def test_a_direct_turn_from_another_session_is_not_recorded_as_the_task_result(home, tmp_path):
    result = tmp_path / "result.json"
    client = _Client(["someone else's answer", "the bot's answer"], result)
    daemon = Daemon(
        client,
        Options(workspace=home, token="t", result_file=str(result), parent_session_id="bot-sess"),
    )

    await daemon._turn(IncomingMessage("peer", "peer", "run it", via="user", direct=True))
    assert client.seen and client.seen[0][1] is None, "another session's turn is not this task's outcome"

    await daemon._turn(IncomingMessage("bot-sess", "bot", "run the task", via="user", direct=True))
    assert json.loads(result.read_text(encoding="utf-8"))["text"] == "the bot's answer"


async def test_a_worker_without_a_parent_session_records_no_result(home, tmp_path):
    result = tmp_path / "result.json"
    client = _Client(["final answer"], result)
    daemon = Daemon(client, Options(workspace=home, token="t", result_file=str(result)))

    await daemon._turn(IncomingMessage("web", "web-gateway", "run it", via="user", direct=True))

    assert client.seen and client.seen[0][1] is None
    assert not result.exists()
