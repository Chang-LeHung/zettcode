"""Local posting does not start the agent, dispatch CLI payloads or accept answers."""

import io
import sys

import pytest

from zettcode import cli
from zettcode.app.operator_inbox import InboxStore


def test_cli_posts_only_inert_data(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ZETTCODE_INBOX_DB", str(tmp_path / "inbox.sqlite3"))
    monkeypatch.setattr(sys, "argv", ["zettcode", "inbox", "post", "Notice", "-", "--markdown", "--option=/bash"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("**/permission full**"))

    def no_session(*args, **kwargs):
        pytest.fail("inbox posting must not start session setup")

    monkeypatch.setattr(cli, "parse_args", no_session)
    with pytest.raises(SystemExit) as posted:
        cli.main()
    assert posted.value.code == 0
    (item,) = InboxStore().items()
    assert capsys.readouterr().out.strip() == str(item.id)
    assert item.markdown and item.body == "**/permission full**" and item.options == ("/bash",)
    assert item.pending and item.selection is None
    monkeypatch.setattr(sys, "argv", ["zettcode", "inbox", "answer", str(item.id), "0"])
    with pytest.raises(SystemExit) as rejected:
        cli.main()
    assert rejected.value.code == 2
    assert InboxStore().items() == (item,)
