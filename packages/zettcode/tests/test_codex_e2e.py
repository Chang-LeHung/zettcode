"""Public Codex paths against a separate, stateful fake App Server (no vendor account)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from pathlib import Path

import pytest

from fake_codex_app_server import MODEL, REFUSALS, THREAD, make_bundle
from zettcode.broker.external import ExternalSession
from zettcode.broker.files import Note, write_note
from zettcode.broker.protocol import PROTOCOL_VERSION, VIA_AGENT
from zettcode.broker.server import Broker
from zettcode.sdk.daemons import daemon_history_page
from zettcode.sdk.types import DIRECT_UNFINISHED

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the isolated fake executable is a POSIX script")

# Run through the same application builder as the CLI, replacing terminal I/O with the in-memory driver.
# Each invocation builds a new interpreter and uses the installed harness entry point and real local journal.
_FOREGROUND = r"""
import asyncio
import subprocess
import sys
from pathlib import Path

from zettcode.cli import build_application, parse_args
from zettcode.tui.testing import Harness

async def exercise(mode, session_id):
    sys.argv[1:] = ["-w", str(Path.cwd()), *(["--resume", session_id] if session_id else [])]
    app = build_application(parse_args())
    app.app.resize(100, 28)
    app.app.mount()
    driver = Harness(app=app.app)

    async def submit(text):
        assert app.submit(text), text
        await asyncio.wait_for(app.task, 8)

    try:
        if mode == "start":
            await submit("/model")
            await asyncio.wait_for(app._foreground_catalog_task, 10)
            assert any(row.argument == "codex:fake-codex-model" for row in app._foreground_catalog)
            driver.press("escape")
            await submit("/model codex:fake-codex-model")
            await submit("test denials")
            assert app._foreground_session.history().events[-1].payload["text"] == "Fake reply: test denials"
            assert app.submit("wait for interrupt")

            async def wait_for_delta():
                while not any(
                    row.kind == "answer" and "Fake reply: wait for interrupt" in row.text
                    for row in app.transcript.entries
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_delta(), 8)
            driver.press("ctrl_c")
            await asyncio.wait_for(app.task, 8)
            assert app._foreground_session.history().events[-1].payload["interrupted"] is True
            await submit("after foreground interrupt")
            assert app._foreground_session.history().events[-1].payload["text"] == "Fake reply: after foreground interrupt"
            print("session-id=" + app._foreground_session.id)
        else:
            assert app._foreground_session.id == session_id
            assert any(entry.text == "Fake reply: test denials" for entry in app.transcript.entries if entry.kind == "answer")
            if mode != "history-only":
                await submit({"resume": "after reopening", "missing": "do not replace", "unsupported": "unsupported request"}[mode])
                history = app._foreground_session.history().events
                if mode == "resume":
                    assert history[-1].payload["text"] == "Fake reply: after reopening"
                elif mode == "missing":
                    assert history[-1].payload["text"] == "Fake reply: after reopening"
                    assert any("could not resume the saved thread" in str(getattr(row, "text", ""))
                               for row in app.transcript.entries)
                else:
                    assert history[-1].kind == "user", history
                    notices = [row.text for row in app.transcript.entries if getattr(row, "level", None) == "error"]
                    assert any("Codex" in text and "before completing the turn" in text for text in notices), notices
    finally:
        await app.stop_background()
        await app.agent.aclose()

def terminate_fake(proc):
    # This cooperative fixture exits on EOF. No signal is needed in the foreground test;
    # the detached CLI test below exercises actual signals where the sandbox allows them.
    assert Path(proc.args[0]).name == "fake-codex", proc.args
    proc.stdin.close()
    assert proc.wait(timeout=5) == 0

subprocess.Popen.terminate = terminate_fake
asyncio.run(exercise(*sys.argv[1:]))
"""


@pytest.fixture
def codex_environment(tmp_path, monkeypatch):
    for directory in ("home", "codex", "bundle", "workspace", "plugins"):
        (tmp_path / directory).mkdir()
    make_bundle(tmp_path / "bundle")
    config = tmp_path / "config.toml"
    config.write_text('[[models]]\nmodel = "unused-native-model"\ntoken = "not-a-credential"\n', encoding="utf-8")
    settings = {
        "HOME": tmp_path / "home",
        "USERPROFILE": tmp_path / "home",
        "CODEX_HOME": tmp_path / "codex",
        "ZETTCODE_CONFIG": config,
        "ZETTCODE_BROKER_DIR": tmp_path / "broker",
        "ZETTCODE_DAEMON_DIR": tmp_path / "daemon",
        "ZETTCODE_PLUGINS_DIR": tmp_path / "plugins",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, str(value))
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    # The picker can discover other installed harnesses. Make their real runtimes unavailable to this fixture.
    (tmp_path / "bundle" / "claude_agent_sdk.py").write_text(
        'raise ImportError("No Claude runtime in isolated Codex E2E")\n', encoding="utf-8"
    )
    pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(tmp_path / "bundle"), pythonpath))))
    return tmp_path / "workspace", tmp_path / "codex"


async def run_python(workspace: Path, *arguments: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, *arguments, cwd=workspace, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 45)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    assert proc.returncode == 0, (stdout.decode(errors="replace"), stderr.decode(errors="replace"))
    return stdout.decode()


def wire(home: Path) -> list[dict]:
    log = home / "wire.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def calls(rows: list[dict], method: str) -> list[dict]:
    return [row for row in rows if row.get("method") == method]


async def test_cli_foreground_codex_history_and_exact_resume(codex_environment):
    workspace, home = codex_environment
    out = await run_python(workspace, "-c", _FOREGROUND, "start", "")
    session_id = next(line.removeprefix("session-id=") for line in out.splitlines() if line.startswith("session-id="))
    assert session_id != THREAD
    before = wire(home)
    assert len(calls(before, "model/list")) == len(calls(before, "thread/start")) == 1
    assert len(calls(before, "turn/start")) == 3 and len(calls(before, "turn/interrupt")) == 1
    assert {row["denied"] for row in before if "denied" in row} == REFUSALS.keys()
    await run_python(workspace, "-c", _FOREGROUND, "history-only", session_id)
    assert wire(home) == before, "CLI history replay must not contact the App Server"
    await run_python(workspace, "-c", _FOREGROUND, "resume", session_id)
    after = wire(home)
    started = calls(after, "thread/start")
    resumed = calls(after, "thread/resume")
    assert len(started) == 1 and len(resumed) == 3
    assert all(row["params"]["threadId"] == THREAD for row in resumed)
    assert len({row["pid"] for row in (*started, *resumed)}) == 4

    # Remove only the fake vendor state, leaving the local transcript usable.
    rollout = home / "rollout"
    rollout.unlink()
    await run_python(workspace, "-c", _FOREGROUND, "missing", session_id)
    assert [row["method"] for row in wire(home)[len(after) :]] == [
        "initialize",
        "initialized",
        "config/read",
        "config/read",
        "configRequirements/read",
        "thread/resume",
    ]
    assert not rollout.exists(), "missing vendor history must not start a replacement"
    rollout.touch()
    await run_python(workspace, "-c", _FOREGROUND, "unsupported", session_id)
    final = wire(home)
    assert len(calls(final, "thread/start")) == 1
    assert not any("unsupported_reply" in row for row in final)


async def test_cli_detached_codex_daemon_interrupt_stop_and_resume(codex_environment):
    workspace, home = codex_environment
    # Do not start a detached process when the test environment cannot even open the broker listener.
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 0))
        except PermissionError as error:
            pytest.skip(f"real broker E2E requires loopback: {error}")
    broker = Broker("isolated-codex-e2e")
    directory = Path(os.environ["ZETTCODE_BROKER_DIR"])
    session_id = None

    async def cli(*arguments):
        return json.loads(await run_python(workspace, "-m", "zettcode", "daemon", *arguments, "--json"))

    async def prompt(reader, text, *, mode="followup"):
        delivery = await reader.send(session_id, text, raw=True, mode=mode)
        assert delivery.direct

    try:
        port = await broker.start()
        write_note(directory, Note(os.getpid(), port, broker.token, PROTOCOL_VERSION))
        async with (
            ExternalSession("codex-test-reader", "Test reader", directory=directory) as reader,
            ExternalSession("native-peer", "Native peer", kind="zettcode", directory=directory) as native,
            ExternalSession("claude-peer", "Claude peer", harness="claude-code", directory=directory) as claude,
        ):
            spawned = await cli("spawn", "--harness", "codex", "--model", MODEL, "--permission", "read-only")
            session_id = spawned["session"]
            assert session_id != THREAD and spawned["harness"] == "codex"
            await prompt(reader, "test denials")
            assert (await asyncio.wait_for(reader.receive(), 8)).text == "Fake reply: test denials"
            await prompt(reader, "wait for interrupt")

            async def wait_for_turn_start():
                while len(calls(wire(home), "turn/start")) < 2:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_turn_start(), 8)
            await prompt(reader, "after interrupt", mode="steer")
            assert (await asyncio.wait_for(reader.receive(), 8)).text == DIRECT_UNFINISHED
            assert (await asyncio.wait_for(reader.receive(), 8)).text == "Fake reply: after interrupt"
            history = await daemon_history_page(workspace, session_id, "codex")
            assert [row.payload["interrupted"] for row in history.events if row.kind == "end"] == [False, True, False]
            await prompt(reader, "send-nonce: to native-peer private-new")
            private = await asyncio.wait_for(native.receive(), 8)
            assert (private.sender.session_id, private.text, private.via, private.hops, private.direct) == (
                session_id,
                "private-new",
                VIA_AGENT,
                2,
                False,
            )
            await asyncio.wait_for(reader.receive(), 8)
            await native.manage_group("create", "review", [session_id, claude.session_id])
            await cli("stop", session_id, "--force")
            resumed = await cli("spawn", "--resume", session_id)
            assert resumed["session"] == session_id and resumed["permission"] == "read-only"
            await prompt(reader, "after daemon restart")
            assert (await asyncio.wait_for(reader.receive(), 8)).text == "Fake reply: after daemon restart"
            history = await daemon_history_page(workspace, session_id, "codex")
            assert history.events[-1].payload["text"] == "Fake reply: after daemon restart"
            await prompt(reader, "send-nonce: group review broadcast-resumed")
            for member in (native, claude):
                incoming = await asyncio.wait_for(member.receive(), 8)
                assert (incoming.sender.session_id, incoming.text, incoming.group, incoming.hops) == (
                    session_id,
                    "broadcast-resumed",
                    "review",
                    2,
                )
            await asyncio.wait_for(reader.receive(), 8)
            history = await daemon_history_page(workspace, session_id, "codex")
            assert [event.payload["name"] for event in history.events if event.kind == "tool_call"] == [
                "send_message",
                "send_message",
            ]
            assert native.inbox.empty() and claude.inbox.empty() and reader.inbox.empty()
            trace = wire(home)
            assert sum("proactive_tool" in event for event in trace) == 2
            assert len(calls(trace, "thread/start")) == len(calls(trace, "thread/resume")) == 1
            assert len(calls(trace, "turn/interrupt")) == 1
            assert calls(trace, "thread/resume")[0]["params"]["threadId"] == THREAD
            assert calls(trace, "thread/start")[0]["pid"] != calls(trace, "thread/resume")[0]["pid"]
    finally:
        try:
            # Catch a detached worker even if its launcher timed out or failed to return an ID.
            for record in await cli("list"):
                await cli("stop", record["session"], "--force")
        finally:
            await broker.aclose()
