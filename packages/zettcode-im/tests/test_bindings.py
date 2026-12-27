"""Tests for durable Bot-to-IM bindings, pairing codes, runtime status snapshots, and logs."""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path

from zettcode.im.adapter import PLATFORM_DISCORD, PLATFORM_SLACK, PLATFORM_TELEGRAM, PLATFORM_WEIXIN, split_text
from zettcode.im.bindings import (
    POLICY_ALLOWLIST,
    POLICY_OPEN,
    POLICY_PAIRING,
    BindingRuntimeStatus,
    BindingsStore,
    ChannelBinding,
    HubStatusSnapshot,
    credential_account_key,
    make_binding_id,
)


def test_bindings_store_crud_permissions_and_runtime_isolation(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    binding = ChannelBinding(
        binding_id=make_binding_id("rel", PLATFORM_TELEGRAM),
        bot_id="rel",
        platform=PLATFORM_TELEGRAM,
        account_name="@rel_bot",
        credentials={"bot_token": "123:secret"},
    )
    saved = store.upsert(binding)
    assert saved.binding_id == "rel:telegram"
    assert store.bindings_path.exists()
    if os.name == "posix":
        mode = stat.S_IMODE(store.bindings_path.stat().st_mode)
        assert mode == 0o600

    # Runtime updates persist cursor/seen/chats without clobbering concurrent user settings.
    store.update_runtime(saved.binding_id, cursor="42", event_id="ev-1", chat_id="c-1", reply_token="m-1")
    store.add_allowed(saved.binding_id, "u-1", "Alice")
    store.update_policy(saved.binding_id, dm_policy=POLICY_ALLOWLIST, group_mention_only=False)

    # Another runtime write preserves the newly added allow entry and policy.
    after = store.update_runtime(saved.binding_id, cursor="43", event_id="ev-2", chat_id="c-1", reply_token="m-2")
    assert after is not None
    assert after.cursor == "43"
    assert after.seen == ("ev-1", "ev-2")
    assert after.chats["c-1"] == "m-2"
    assert after.dm_policy == POLICY_ALLOWLIST
    assert after.group_mention_only is False
    assert after.permits("u-1")
    assert not after.permits("stranger")

    # Upserting updated credentials preserves runtime state unless reset_runtime=True.
    updated = store.upsert(
        ChannelBinding(
            binding_id=saved.binding_id,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            account_name="@rel_bot_v2",
            credentials={"bot_token": "123:new"},
            allow=after.allow,
        )
    )
    assert updated.cursor == "43"
    assert updated.account_name == "@rel_bot_v2"

    reset = store.upsert(updated, reset_runtime=True)
    assert reset.cursor == ""
    assert reset.seen == ()
    assert reset.chats == {}


def test_pairing_lifecycle_reuse_approve_reject_and_expiry(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    bid = make_binding_id("ops", PLATFORM_SLACK)
    store.upsert(ChannelBinding(binding_id=bid, bot_id="ops", platform=PLATFORM_SLACK, dm_policy=POLICY_PAIRING))

    first = store.issue_pairing_code(bid, user_id="U1", user_name="@alice", chat_id="D1")
    assert first is not None and len(first.code) == 6
    # Issuing again for the same user reuses the unexpired code.
    again = store.issue_pairing_code(bid, user_id="U1", user_name="@alice", chat_id="D1")
    assert again is not None and again.code == first.code

    second = store.issue_pairing_code(bid, user_id="U2", user_name="@bob", chat_id="D2")
    assert second is not None and second.code != first.code

    approved = store.approve_pairing_code(first.code.lower(), bot_id="ops")
    assert approved is not None
    binding, sender = approved
    assert sender.user_id == "U1" and sender.user_name == "@alice"
    assert binding.permits("U1")
    assert not binding.permits("U2")
    assert len(binding.active_pending_pairs()) == 1

    assert store.reject_pairing_code(second.code, bot_id="ops") is True
    assert store.reject_pairing_code(second.code, bot_id="ops") is False
    reloaded = store.get(bid)
    assert reloaded is not None and reloaded.active_pending_pairs() == ()

    # Expired code cannot be approved.
    expired = store.issue_pairing_code(bid, user_id="U3", user_name="@eve", chat_id="D3", ttl=30.0)
    assert expired is not None
    assert not expired.is_expired(time.time())
    assert expired.is_expired(time.time() + 100.0)


def test_delete_for_bot_open_policy_status_and_logs(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    for plat in (PLATFORM_WEIXIN, PLATFORM_DISCORD):
        store.upsert(
            ChannelBinding(
                binding_id=make_binding_id("dev", plat),
                bot_id="dev",
                platform=plat,
                dm_policy=POLICY_OPEN if plat == PLATFORM_DISCORD else POLICY_PAIRING,
            )
        )
    store.upsert(
        ChannelBinding(
            binding_id=make_binding_id("other", PLATFORM_TELEGRAM), bot_id="other", platform=PLATFORM_TELEGRAM
        )
    )

    dc = store.get_for_bot("dev", PLATFORM_DISCORD)
    assert dc is not None and dc.permits("anyone")

    snap = HubStatusSnapshot(
        pid=999,
        broker_connected=True,
        updated_at=time.time(),
        bindings={"dev:discord": BindingRuntimeStatus("dev:discord", "connected", account_name="@devbot")},
    )
    store.write_status(snap)
    loaded_snap = store.read_status()
    assert loaded_snap.pid == 999
    assert loaded_snap.broker_connected is True
    assert loaded_snap.bindings["dev:discord"].state == "connected"

    store.append_log("dev:discord", "connected")
    store.append_log("dev:discord", "answered msg-1")
    lines = store.tail_log("dev:discord", lines=10)
    assert len(lines) == 2 and "answered msg-1" in lines[-1]

    assert store.delete_for_bot("dev") == 2
    assert store.list_for_bot("dev") == []
    assert len(store.list_for_bot("other")) == 1


def test_split_text_respects_newlines_and_limits() -> None:
    assert split_text("hello", 10) == ["hello"]
    assert split_text("line1\nline2\nline3", 11) == ["line1\nline2", "line3"]
    assert split_text("abcdefghij", 4) == ["abcd", "efgh", "ij"]


def test_corrupt_bindings_file_is_backed_up_and_preserve_auth_keeps_allowlist(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    store.bindings_path.parent.mkdir(parents=True, exist_ok=True)
    store.bindings_path.write_text("{corrupt json", encoding="utf-8")

    # Unreadable file yields empty list without crashing.
    assert store.list_all() == []

    # Saving backs up the corrupt file before writing the fresh state.
    bid = make_binding_id("rel", PLATFORM_TELEGRAM)
    store.upsert(
        ChannelBinding(binding_id=bid, bot_id="rel", platform=PLATFORM_TELEGRAM, credentials={"bot_token": "a"})
    )
    backups = list(store.root.glob("bindings.json.corrupt.*"))
    assert len(backups) == 1

    # preserve_auth=True preserves concurrent allowlist and dm_policy updates.
    store.add_allowed(bid, "u1", "@alice")
    store.update_policy(bid, dm_policy=POLICY_ALLOWLIST)
    rotated = store.upsert(
        ChannelBinding(
            binding_id=bid,
            bot_id="rel",
            platform=PLATFORM_TELEGRAM,
            credentials={"bot_token": "b"},
            dm_policy=POLICY_PAIRING,
        ),
        reset_runtime=True,
        preserve_auth=True,
    )
    assert rotated.credentials["bot_token"] == "b"
    assert rotated.dm_policy == POLICY_ALLOWLIST
    assert rotated.permits("u1")


def test_runtime_last_chat_and_duplicate_account_detection(tmp_path: Path) -> None:
    store = BindingsStore(tmp_path / "im")
    b1 = make_binding_id("alpha", PLATFORM_WEIXIN)
    b2 = make_binding_id("beta", PLATFORM_WEIXIN)
    store.upsert(
        ChannelBinding(
            binding_id=b1,
            bot_id="alpha",
            platform=PLATFORM_WEIXIN,
            credentials={"secrets": {"bot_token": "t1"}, "handshake": {"ilink_bot_id": "wx-acct-42"}},
        )
    )
    assert credential_account_key(PLATFORM_WEIXIN, {"handshake": {"ilink_bot_id": "wx-acct-42"}}) == "wx-acct-42"
    conflict = store.find_conflicting_account(PLATFORM_WEIXIN, "wx-acct-42", exclude_bot_id="beta")
    assert conflict is not None and conflict.bot_id == "alpha"
    assert store.find_conflicting_account(PLATFORM_WEIXIN, "wx-acct-42", exclude_bot_id="alpha") is None

    # Unauthorized event does not overwrite last_chat_id; authorized event records chat + reply_token.
    store.update_runtime(b1, event_id="unauth-1", chat_id="evil-chat", record_chat=False)
    after_unauth = store.get(b1)
    assert after_unauth is not None and after_unauth.last_chat_id == "" and "evil-chat" not in after_unauth.chats

    store.update_runtime(b1, event_id="auth-1", chat_id="real-chat", reply_token="ctx-1", record_chat=True)
    after_auth = store.get(b1)
    assert after_auth is not None
    assert after_auth.last_chat_id == "real-chat"
    assert after_auth.chats["real-chat"] == "ctx-1"
    assert after_auth.last_inbound_at > 0
    assert b2 != b1
