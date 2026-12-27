"""Unit tests for the pure-stdlib wire and message-mode leaves."""

from __future__ import annotations

import base64
from dataclasses import dataclass

import pytest

from zettcode.modes import MODE_FOLLOWUP, MODE_STEER, MODES, approval_mode_for_permission
from zettcode.wire import (
    HARNESS_CLAUDE_CODE,
    HARNESS_ZETTCODE,
    VIA_AGENT,
    VIA_EXTERNAL,
    VIA_USER,
    BranchCache,
    ImageData,
    RosterPeer,
    SessionCache,
    branch_cache_rate,
    cache_hit_fraction,
)


def test_modes_constants_and_permission_mapping():
    assert MODES == (MODE_STEER, MODE_FOLLOWUP)
    assert approval_mode_for_permission("full") == "auto"
    assert approval_mode_for_permission("AUTO") == "auto"
    assert approval_mode_for_permission("deny") == "deny"
    assert approval_mode_for_permission("commands") == "commands"
    assert approval_mode_for_permission("safe") == "ask"
    assert approval_mode_for_permission("ask") == "ask"
    assert approval_mode_for_permission("unknown") == "ask"


def test_wire_constants_and_cache_hit_fraction():
    assert (VIA_USER, VIA_AGENT, VIA_EXTERNAL) == ("user", "agent", "external")
    assert (HARNESS_ZETTCODE, HARNESS_CLAUDE_CODE) == ("zettcode", "claude-code")
    assert cache_hit_fraction(0) == 0.0
    assert cache_hit_fraction(1) == 1.0
    assert cache_hit_fraction(0.25) == 0.25
    assert cache_hit_fraction(True) is None
    assert cache_hit_fraction(-0.1) is None
    assert cache_hit_fraction(1.1) is None
    assert cache_hit_fraction("0.5") is None


def test_session_cache_roundtrip_and_validation():
    cache = SessionCache(read_tokens=40, input_tokens=100, measured_calls=2, observed_calls=3, from_start=True)
    assert cache.rate == pytest.approx(0.4)
    wire = cache.to_wire()
    assert "scope" not in wire
    assert SessionCache.from_wire(wire) == cache

    turn_cache = SessionCache(
        read_tokens=10, input_tokens=20, measured_calls=1, observed_calls=1, from_start=False, scope="turn"
    )
    assert turn_cache.to_wire()["scope"] == "turn"
    assert SessionCache.from_wire(turn_cache.to_wire()) == turn_cache

    thread_cache = SessionCache(
        read_tokens=10, input_tokens=20, measured_calls=0, observed_calls=0, from_start=True, scope="thread"
    )
    assert SessionCache.from_wire(thread_cache.to_wire()) == thread_cache

    assert SessionCache.from_wire("invalid") is None
    assert (
        SessionCache.from_wire(
            {"read_tokens": 50, "input_tokens": 10, "measured_calls": 1, "observed_calls": 1, "from_start": True}
        )
        is None
    )
    assert SessionCache().rate is None


def test_branch_cache_roundtrip_and_rate():
    cache = BranchCache(cache_read_tokens=30, input_tokens=60, requests=2, cache_reported=True)
    assert cache.rate == pytest.approx(0.5)
    assert BranchCache.from_wire(cache.to_wire()) == cache
    assert branch_cache_rate(30, 60, False) is None
    assert branch_cache_rate(0, 0, True) is None
    assert (
        BranchCache.from_wire({"cache_read_tokens": 10, "input_tokens": 5, "requests": 1, "cache_reported": True})
        is None
    )


def test_image_data_and_roster_peer_defaults():
    image = ImageData(media_type="image/png", data=b"\x89PNG")
    assert image.to_wire() == {
        "media_type": "image/png",
        "data": base64.b64encode(b"\x89PNG").decode("ascii"),
    }

    @dataclass(frozen=True, slots=True)
    class Peer(RosterPeer):
        session_id: str
        handle: str
        workspace: str
        title: str
        status: str

    peer = Peer(session_id="s1", handle="alpha", workspace="/tmp", title="Work", status="idle")
    assert peer.harness == HARNESS_ZETTCODE
    assert peer.work_started_at is None
    assert peer.started_at is None
    assert peer.model is None
    assert peer.context_tokens is None
    assert peer.context_window is None
