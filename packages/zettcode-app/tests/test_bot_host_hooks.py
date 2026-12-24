"""The shell hosts a Bot conversation only as its primary session: the dispatch client and wakeup delivery."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from test_zettcode_app import build_app

from zettcode.app.ui.foreground import ForegroundChoice
from zettcode.session_mode import MODE_BOT, MODE_GENERAL


def _hosted(app) -> None:
    """Give the shell a live line to the broker, registered for its own session."""
    app._messaging_live = True
    app.messenger = SimpleNamespace(
        connected=True,
        direct=True,
        client=SimpleNamespace(session=SimpleNamespace(session_id=app.client.session.id)),
        describe=lambda *_args, **_kwargs: None,
        retire=lambda: None,
    )


def test_bot_session_client_is_the_primary_client_only_for_its_own_bot():
    app = build_app([])
    _hosted(app)
    assert app.bot_session_client("bot-1") is None
    app.client.session.set_mode(MODE_BOT, bot_id="bot-1", remember=False)
    assert app.bot_session_client("bot-1") is app.client
    assert app.bot_session_client("bot-2") is None


def test_a_shell_without_a_line_to_the_broker_hosts_nothing():
    app = build_app([])
    app.client.session.set_mode(MODE_BOT, bot_id="bot-1", remember=False)
    assert app.bot_session_client("bot-1") is None
    # A flag that says messaging is live is not a line: without a messenger there is nothing to dispatch through.
    app._messaging_live = True
    assert app.bot_session_client("bot-1") is None


def test_a_general_mode_session_with_a_stale_bot_id_is_not_the_host():
    app = build_app([])
    _hosted(app)
    app.client.session.set_mode(MODE_GENERAL, bot_id="bot-1", remember=False)  # a link cleared without its id
    assert app.bot_session_client("bot-1") is None
    assert app.deliver_bot_wakeup("bot-1", "wake") is False


def test_a_hosted_bot_also_needs_the_messenger_registered_for_its_session():
    app = build_app([])
    _hosted(app)
    app.client.session.set_mode(MODE_BOT, bot_id="bot-1", remember=False)
    session_id = app.client.session.id
    app.messenger.client.session = SimpleNamespace(session_id="another-session")
    assert app.bot_session_client("bot-1") is None
    app.messenger.client.session = SimpleNamespace(session_id=session_id)
    assert app.bot_session_client("bot-1") is app.client
    app.messenger.connected = False
    assert app.bot_session_client("bot-1") is None


def test_a_foreground_external_session_does_not_host_the_native_bot():
    app = build_app([])
    _hosted(app)
    app._start_inbox()
    app.client.session.set_mode(MODE_BOT, bot_id="bot-1", remember=False)
    assert app.bot_session_client("bot-1") is app.client

    app._foreground_choice = ForegroundChoice("agy", "Antigravity", "test", "Test")
    assert app.bot_session_client("bot-1") is None
    assert app.deliver_bot_wakeup("bot-1", "wake") is False


async def test_deliver_bot_wakeup_is_taken_only_by_the_bot_conversation():
    app = build_app([])
    _hosted(app)
    app._start_inbox()  # the runtime's inbox starts its turn through this shell, as in a running shell
    assert app.deliver_bot_wakeup("bot-1", "wake") is False
    app.client.session.set_mode(MODE_BOT, bot_id="bot-1", remember=False)
    assert app.deliver_bot_wakeup("bot-1", "[Bot Task COMPLETED] t1") is True
    await asyncio.sleep(0)
