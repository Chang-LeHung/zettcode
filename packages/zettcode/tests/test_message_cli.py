"""CLI messaging uses the broker's existing publisher and group membership paths."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from zettcode.broker.external import ExternalPublisher, ExternalSession
from zettcode.broker.files import Note, write_note
from zettcode.broker.models import SendError
from zettcode.broker.protocol import PROTOCOL_VERSION
from zettcode.broker.server import Broker
from zettcode.message_cli import _run, message_program


def test_cli_rejects_a_forged_sender_and_requires_exactly_one_target(capsys):
    for arguments in (
        ["--to", "@peer", "--from", "codex"],
        ["--to", "@peer", "--group", "review"],
        [],
    ):
        with pytest.raises(SystemExit) as error:
            message_program(["send", *arguments, "--text", "ping"])
        assert error.value.code == 2
    assert not capsys.readouterr().out


def test_cli_reports_no_broker_as_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path / "broker"))
    assert message_program(["send", "--to", "peer", "--text", "ping"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert (data["sender"], data["via"], data["mode"], data["ok"]) == ("ZettCode CLI", "external", "followup", False)
    assert data["error"]["reason"] == "offline"
    assert not (tmp_path / "broker").exists()


def test_cli_group_rejects_an_older_broker_before_registration(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(tmp_path))
    write_note(tmp_path, Note(os.getpid(), 1, "test-only", PROTOCOL_VERSION - 1))
    assert message_program(["send", "--group", "review", "--text", "ping"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["reason"] == "protocol"
    assert not (tmp_path / "broker.lock").exists()


@pytest.fixture
async def broker(tmp_path, monkeypatch):
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 0))
        except PermissionError as error:
            pytest.skip(f"requires loopback: {error}")
    server = Broker("message-cli-test")
    directory = tmp_path / "broker"
    monkeypatch.setenv("ZETTCODE_BROKER_DIR", str(directory))
    write_note(directory, Note(os.getpid(), await server.start(), server.token, PROTOCOL_VERSION))
    try:
        yield server
    finally:
        await server.aclose()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal delivery")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
async def test_cli_signal_during_send_removes_only_the_temporary_member(broker, tmp_path, signum):
    async with ExternalSession("cli-peer", "Peer", kind="zettcode") as peer:
        await peer.manage_group("create", "review")
        entry = broker.roster.of(broker.roster.owner_of(peer.session_id))
        holder = broker.hub.sessions[entry.owner]
        seen = asyncio.Event()
        sent_from = ""
        push = holder.push

        def withhold_ack(line):
            nonlocal sent_from
            if line["op"] == "deliver":
                sent_from = line["from"]["session_id"]
                seen.set()
            else:
                push(line)

        holder.push = withhold_ack
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "zettcode",
            "message",
            "send",
            "--group",
            "review",
            "--text",
            "once",
            cwd=tmp_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(seen.wait(), 8)
            assert sent_from in broker.hub.store.group("review")["members"]
            proc.send_signal(signum)
            out, err = await asyncio.wait_for(proc.communicate(), 8)
            assert proc.returncode == 128 + signum, (out, err)
            receipt = json.loads(out)
            assert receipt["error"]["reason"] == "interrupted" and receipt["sender_session_id"] == sent_from
            assert "cleanup_warning" not in receipt
            assert broker.hub.store.group("review")["members"] == [peer.session_id]
            assert broker.roster.owner_of(sent_from) is None
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal delivery")
async def test_cli_sigint_during_cleanup_still_reports_confirmed_delivery(broker, tmp_path):
    # Hold the child inside cleanup until the test has interrupted it. Only the wait is fake;
    # registration, delivery and removal all go through the real broker.
    child = """
import asyncio
import sys
from zettcode.broker.external import ExternalPublisher
from zettcode.message_cli import message_program
remove = ExternalPublisher.remove_group_member
async def delayed(publisher, group, member):
    print('removing', file=sys.stderr, flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    await remove(publisher, group, member)
ExternalPublisher.remove_group_member = delayed
raise SystemExit(message_program(['send', '--group', 'review', '--text', 'once']))
"""
    async with ExternalSession("cli-peer", "Peer", kind="zettcode") as peer:
        await peer.manage_group("create", "review")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            child,
            cwd=tmp_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            assert await asyncio.wait_for(proc.stderr.readline(), 8) == b"removing\n"
            delivered = await asyncio.wait_for(peer.receive(), 3)
            proc.send_signal(signal.SIGINT)
            out, err = await asyncio.wait_for(proc.communicate(b"continue\n"), 8)
            assert proc.returncode == 0, (out, err)
            receipt = json.loads(out)
            assert receipt["ok"] and "cleanup_warning" not in receipt
            assert receipt["sender_session_id"] == delivered.sender.session_id
            assert broker.hub.store.group("review")["members"] == [peer.session_id]
            assert peer.inbox.empty()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


async def test_cli_sends_private_and_group_as_external_and_removes_membership(broker, tmp_path):
    async def command(*args):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "zettcode",
            "message",
            "send",
            *args,
            cwd=tmp_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
        assert proc.returncode == 0, (stdout, stderr)
        return json.loads(stdout)

    async with (
        ExternalSession("cli-peer-one", "One", kind="zettcode") as first,
        ExternalSession("cli-peer-two", "Two", kind="zettcode") as second,
        ExternalSession("cli-outsider", "Outsider") as outsider,
    ):
        dm = await command("--to", first.session_id, "--text", "private nonce")
        assert dm["to"]["session_id"] == first.session_id
        message = await asyncio.wait_for(first.receive(), 3)
        assert (message.sender.session_id, message.text, message.via, message.mode, message.hops) == (
            "external:zettcode-cli",
            "private nonce",
            "external",
            "followup",
            1,
        )
        await first.manage_group("create", "review", [second.session_id])
        sent = await command("--group", "#Review", "--text", "group nonce", "--mode", "steer")
        assert sent["group"] == "review" and not sent["failed"] and "cleanup_warning" not in sent
        assert {entry["to"]["session_id"] for entry in sent["delivered"]} == {first.session_id, second.session_id}
        sender = sent["sender_session_id"]
        assert sender.startswith("zettcode-cli-") and broker.roster.owner_of(sender) is None
        assert set(broker.hub.store.group("review")["members"]) == {first.session_id, second.session_id}
        for peer in (first, second):
            incoming = await asyncio.wait_for(peer.receive(), 3)
            assert (incoming.sender.session_id, incoming.sender.kind, incoming.group, incoming.text) == (
                sender,
                "external",
                "review",
                "group nonce",
            )
            assert peer.inbox.empty()
            messages, _ = await peer.history(group="review")
            assert [row["text"] for row in messages] == ["group nonce"]
        assert outsider.inbox.empty()


@pytest.mark.parametrize("failure", ["cancelled", "disconnected", "cleanup-failed"])
async def test_cli_cleans_group_on_cancellation_and_disconnect_and_preserves_success(broker, monkeypatch, failure):
    async with ExternalSession("cli-peer", "Peer", kind="zettcode") as peer:
        await peer.manage_group("create", "review")
        seen = asyncio.Event()
        send = ExternalSession.send_group
        attempted = []

        async def intercept(session, *args, **kwargs):
            attempted.append(session.session_id)
            assert session._dispatch(SimpleNamespace()).accepted is False  # publisher cannot run incoming work
            seen.set()
            if failure == "cancelled":
                await asyncio.Future()
            if failure == "disconnected":
                await session.close()
            return await send(session, *args, **kwargs)

        monkeypatch.setattr(ExternalSession, "send_group", intercept)
        if failure == "cleanup-failed":
            monkeypatch.setattr(
                ExternalPublisher, "remove_group_member", AsyncMock(side_effect=SendError("lost", "test"))
            )
        args = SimpleNamespace(to=None, group="review", text="once", mode="followup")
        task = asyncio.create_task(_run(args))
        await asyncio.wait_for(seen.wait(), 5)
        if failure == "cancelled":
            task.cancel()
            code, result = await asyncio.wait_for(task, 10)
            assert code == 130 and result["error"]["reason"] == "interrupted"
        else:
            code, result = await asyncio.wait_for(task, 10)
            if failure == "disconnected":
                assert code == 1 and result["error"]["reason"] == "offline"
            else:
                assert code == 0 and result["cleanup_warning"]["reason"] == "lost"
                assert (await asyncio.wait_for(peer.receive(), 3)).text == "once"
        assert len(attempted) == 1
        sender = attempted[0]
        assert broker.roster.owner_of(sender) is None
        if failure != "cleanup-failed":
            assert broker.hub.store.group("review")["members"] == [peer.session_id]
        assert peer.inbox.empty()
