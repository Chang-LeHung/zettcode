"""Run cooperative app-server fakes without sending OS signals from the test runner."""

import subprocess
from pathlib import Path

import pytest

_FAKE_SERVER = str(Path(__file__).with_name("_fake_codex_server.py"))


@pytest.fixture
def reap_fake_server_on_eof(monkeypatch):
    # Only these fake servers are named by the sentinel source argument; real process teardown is untouched.
    def terminate(proc):
        assert tuple(proc.args[1:3]) in {("-u", "-c"), ("-u", _FAKE_SERVER)}
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0

    monkeypatch.setattr(subprocess.Popen, "terminate", terminate)
