"""Public Codex paths against a separate, stateful fake App Server (no vendor account)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from pathlib import Path

import pytest

from fake_codex_app_server import MODEL, REFUSALS, REVIEW_PROMPT, THREAD, make_bundle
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

from fake_codex_app_server import MODEL, REVIEW_COMMAND, REVIEW_PROMPT
from zettcode.app.operator_inbox import InboxStore
from zettcode.app.ui.widgets.harness_approval_page import HarnessApprovalPage
from zettcode.app.ui.widgets.live_question_page import LiveQuestionPage
from zettcode.broker.client import BrokerClient
from zettcode.broker.external import ExternalSession
from zettcode.cli import build_application, parse_args
from zettcode.tui.core import walk
from zettcode.tui.testing import Harness

async def local_interactions(app, driver, mode, session_id, submit):
    async def status(expected):
        await submit("/codex")
        actual = app.transcript.entries[-1].text
        assert actual == f"Codex: {expected}", actual

    async def pick_codex():
        await submit("/model")
        await asyncio.wait_for(app._foreground_catalog_task, 10)
        driver.press("escape")
        assert any(row.argument == f"codex:{MODEL}" for row in app._foreground_catalog), app._foreground_catalog
        await submit(f"/model codex:{MODEL}")
        assert app._foreground_choice is not None, [row.text for row in app.transcript.entries]

    async def rejected(word):
        await submit(f"/codex {word}")
        assert "fixed for this session. Use /new." in app.transcript.entries[-1].text

    def local_only():
        assert not app._choices and not InboxStore().approval_receipts()

    def check_reply(prompt, *, reviewed=False):
        events = app._foreground_session.history().events
        assert events[-1].payload["text"] == f"Fake reply: {prompt}"
        reviews = ["allow-once", "deny", "dismiss", "dismiss-burst"] if reviewed else []
        # Native command telemetry is real turn output; the review and host-tool RPCs are not tool activity.
        for kind in ("tool_call", "tool_result"):
            assert [event.payload["call_id"] for event in events if event.kind == kind] == [
                f"codex:commandExecution:{ident}" for ident in reviews
            ]
        local_only()

    async def next_page(kind, previous=None):
        async def find():
            while not app.task.done():
                for widget in walk(app.app.screens.top.widget):
                    if isinstance(widget, kind) and widget is not previous:
                        local_only()
                        return widget
                await asyncio.sleep(0.01)
            raise AssertionError([row.text for row in app.transcript.entries])

        return await asyncio.wait_for(find(), 8)

    if mode == "local-start":
        await pick_codex()
        await status("workspace-write · Default")
        await submit("/codex plan")
        await status("workspace-write · Plan")
        assert app._foreground_session is None
        await submit("/effort high")
        assert app._foreground_session is not None, [row.text for row in app.transcript.entries]
        assert app._foreground_session.saved_effort() == "high"
        await status("workspace-write · Plan")

        directory = f"Directory: {Path.cwd().resolve()}"
        app.app.resize(max(100, len(directory) + 10), 28)
        assert app.submit(REVIEW_PROMPT)
        previous = None
        for keys in (("down", "enter"), ("enter",), ("escape",), ("down", "enter", "escape")):
            previous = await next_page(HarnessApprovalPage, previous)
            text = driver.render().text
            lines = {line.strip() for line in text.splitlines()}
            assert f'"command": "{REVIEW_COMMAND}",' in text, text
            assert directory in lines, text
            assert "Approve escalation?" in text and "Deny" in text and "Allow once" in text
            assert "Full access" in text
            for key in keys:
                driver.press(key)

        await next_page(LiveQuestionPage)
        text = driver.render().text
        assert "Which approach should the plan use?" in text and "Second approach" in text, text
        driver.press("down")
        driver.press("enter")
        await asyncio.wait_for(app.task, 8)
        check_reply(REVIEW_PROMPT, reviewed=True)
        assert app.app.screens.top is app.app.screens.base
        session = app._foreground_session
        assert session.workspace_write is True and session.collaboration_mode == "plan"
        await rejected("read-only")
        await rejected("default")
        await status("workspace-write · Plan")
        print("session-id=" + session.id)
    else:
        session = app._foreground_session
        assert session.id == session_id and session.workspace_write is True and session.collaboration_mode == "plan"
        assert session.saved_effort() == "high"
        assert any(row.text == f"Fake reply: {REVIEW_PROMPT}" for row in app.transcript.entries if row.kind == "answer")
        await status("workspace-write · Plan")
        await rejected("read-only")
        await rejected("default")
        await submit("after local review resume")
        check_reply("after local review resume", reviewed=True)
        await submit("/new")
        assert app._foreground_session is None and app._foreground_choice is None
        assert not app._foreground_workspace_write and app._foreground_collaboration == "default"
        await pick_codex()
        await status("workspace-write · Default")
        await submit("/codex read-only")
        await status("read-only · Default")
        await submit("test denials")
        check_reply("test denials")
        session = app._foreground_session
        assert session.id != session_id and session.workspace_write is False and session.collaboration_mode == "default"
        assert session.saved_effort() is None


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
        if mode.startswith("local-"):
            publications = []

            async def forbid_publication(self, choice):
                publications.append(choice)
                raise AssertionError("A foreground interaction must not publish a broker choice")

            BrokerClient.request_choice = ExternalSession.request_choice = forbid_publication
            app.app.begin_painting()
            await local_interactions(app, driver, mode, session_id, submit)
            assert not publications
        elif mode in ("start", "default-write", "rules-refused"):
            await submit("/model")
            await asyncio.wait_for(app._foreground_catalog_task, 10)
            assert any(row.argument == "codex:fake-codex-model" for row in app._foreground_catalog)
            driver.press("escape")
            await submit("/model codex:fake-codex-model")
            if mode == "default-write":
                app.app.begin_painting()
                await submit("first default write turn")
                assert app._foreground_session.workspace_write
                assert app._foreground_session.collaboration_mode == "default"
                assert app._foreground_session.history().events[-1].payload["text"] == (
                    "Fake reply: first default write turn"
                )
                return
            if mode == "rules-refused":
                app.app.begin_painting()
                await submit("/effort high")
                assert app._foreground_session is None and app._harness_draft
                assert any("run /codex read-only and retry /effort" in row.text for row in app.transcript.entries)
                choice = app._foreground_choice
                app.composer.set_text("test denials")
                app.composer.submit()
                await asyncio.wait_for(app.task, 8)
                assert app._foreground_session is None and app._harness_draft
                assert app._foreground_choice is choice and app._foreground_workspace_write
                assert not app.composer.text and app._foreground_retry_text == "test denials"
                assert any("cannot inherit execpolicy rules" in row.text for row in app.transcript.entries)
                assert any("Your prompt is saved. Run /codex read-only" in row.text for row in app.transcript.entries)
                app.composer.set_text("/codex read-only")
                app.composer.submit()
                await asyncio.wait_for(app.task, 8)
                assert app.composer.text == "test denials"
                assert app._foreground_session is None and not app._foreground_workspace_write
                assert app._foreground_retry_text is None
                app.composer.submit()
                await asyncio.wait_for(app.task, 8)
                assert not app._foreground_session.workspace_write
                assert app._foreground_session.history().events[-1].payload["text"] == "Fake reply: test denials"
                return
            await submit("/codex read-only")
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
        "ZETTCODE_INBOX_DB": tmp_path / "inbox.sqlite3",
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
    support = Path(__file__).resolve().parents[3] / "support"
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(filter(None, (str(tmp_path / "bundle"), str(support), pythonpath)))
    )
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


async def test_cli_foreground_codex_first_turn_defaults_to_workspace_write(codex_environment):
    workspace, home = codex_environment
    await run_python(workspace, "-c", _FOREGROUND, "default-write", "")
    trace = wire(home)
    (opened,) = calls(trace, "thread/start")
    (turn,) = calls(trace, "turn/start")
    assert opened["params"]["sandbox"] == "workspace-write"
    assert not opened["params"].get("ephemeral") and opened["pid"] == turn["pid"]
    assert turn["params"]["sandboxPolicy"]["type"] == "workspaceWrite"
    assert turn["params"]["approvalPolicy"] == "on-request"
    assert turn["params"]["approvalsReviewer"] == "auto_review"
    assert "collaborationMode" not in turn["params"]
    assert not any("interaction" in row for row in trace)


async def test_cli_foreground_codex_default_refuses_rules_without_downgrade(codex_environment):
    workspace, home = codex_environment
    rules = home / "rules" / "default.rules"
    rules.parent.mkdir()
    rule = 'prefix_rule(pattern=["/bin/echo"], decision="allow")'
    rules.write_text(rule, encoding="utf-8")
    await run_python(workspace, "-c", _FOREGROUND, "rules-refused", "")
    trace = wire(home)
    checked_layers = [row for row in calls(trace, "config/read") if row["params"].get("includeLayers")]
    assert len(checked_layers) == 2  # one refused effort probe and one refused first open
    (opened,) = calls(trace, "thread/start")
    (turn,) = calls(trace, "turn/start")
    assert opened["params"]["sandbox"] == "read-only"
    assert turn["params"]["approvalPolicy"] == "never"
    assert turn["params"]["input"] == [{"type": "text", "text": "test denials"}]
    assert rules.read_text(encoding="utf-8") == rule


async def test_cli_foreground_codex_local_interactions_and_resume(codex_environment):
    workspace, home = codex_environment
    out = await run_python(workspace, "-c", _FOREGROUND, "local-start", "")
    session_id = next(line.removeprefix("session-id=") for line in out.splitlines() if line.startswith("session-id="))
    assert session_id != THREAD
    initial = wire(home)
    assert [(row["interaction"], row["result"]) for row in initial if "interaction" in row] == [
        ("allow-once", {"decision": "accept"}),
        ("deny", {"decision": "decline"}),
        ("dismiss", {"decision": "decline"}),
        ("dismiss-burst", {"decision": "decline"}),
        ("plan-choice", {"answers": {"approach": {"answers": ["Beta"]}}}),
        (
            "no-host-tool",
            {
                "success": False,
                "contentItems": [
                    {
                        "type": "inputText",
                        "text": "This Codex connection does not support client-side requests of this type.",
                    }
                ],
            },
        ),
    ]
    probe, first = calls(initial, "thread/start")
    assert probe["params"]["ephemeral"] is True
    assert probe["params"]["config"] == {"model_reasoning_effort": "high"}
    assert probe["params"]["sandbox"] == "workspace-write" and "dynamicTools" not in probe["params"]
    assert "ephemeral" not in first["params"]
    assert len(calls(initial, "turn/start")) == 1 and not calls(initial, "thread/resume")

    await run_python(workspace, "-c", _FOREGROUND, "local-resume", session_id)
    trace = wire(home)
    started = [row for row in calls(trace, "thread/start") if not row["params"].get("ephemeral")]
    resumed = calls(trace, "thread/resume")
    turns = calls(trace, "turn/start")
    assert len(calls(trace, "thread/start")) == 3
    assert len(started) == 2 and len(resumed) == 1 and len(turns) == 3
    assert resumed[0]["params"]["threadId"] == THREAD
    assert len({row["pid"] for row in (probe, *started, *resumed)}) == 4
    cwd = str(workspace.resolve())
    for opened, turn, prompt, write in zip(
        (started[0], resumed[0], started[1]),
        turns,
        (REVIEW_PROMPT, "after local review resume", "test denials"),
        (True, True, False),
        strict=True,
    ):
        opening, turn_params = opened["params"], turn["params"]
        assert turn["pid"] == opened["pid"]
        assert opening["model"] == MODEL and "dynamicTools" not in opening
        assert opening["sandbox"] == ("workspace-write" if write else "read-only")
        assert turn_params["threadId"] == THREAD and turn_params["input"] == [{"type": "text", "text": prompt}]
        for params in (opening, turn_params):
            assert (params["cwd"], params["approvalPolicy"], params["approvalsReviewer"]) == (
                cwd,
                "on-request" if write else "never",
                "auto_review" if write else "user",
            )
        if write:
            assert opening["config"] == {"model_reasoning_effort": "high"}
            assert turn_params["effort"] == "high"
            assert turn_params["collaborationMode"] == {
                "mode": "plan",
                "settings": {"model": MODEL, "reasoning_effort": "high"},
            }
            assert turn_params["sandboxPolicy"] == {
                "type": "workspaceWrite",
                "networkAccess": False,
                "writableRoots": [],
                "excludeTmpdirEnvVar": True,
                "excludeSlashTmp": True,
            }
        else:
            assert "config" not in opening and "effort" not in turn_params
            assert "collaborationMode" not in turn_params
            assert turn_params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
    assert {row["denied"] for row in trace[len(initial) :] if "denied" in row} == REFUSALS.keys()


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
