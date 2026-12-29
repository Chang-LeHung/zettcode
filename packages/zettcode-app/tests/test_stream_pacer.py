"""Tests for adaptive rate-tracking stream pacing (thinking & answer channels, R30)."""

from __future__ import annotations

from zettcode.app.agent.conversation.pacer import (
    MAX_LAG_SECONDS,
    StreamPacer,
    safe_grapheme_cut,
)
from zettcode.app.agent.conversation.projection import TranscriptProjector
from zettcode.app.agent.conversation.transcript import Transcript
from zettcode.sdk.events import ReasoningDelta, ReasoningFinished, TextDelta, ToolStarted


def test_pacer_tracks_fast_and_slow_arrival_rates_smoothly():
    """Output rate tracks fast arrival fast and slow arrival slow, adapting smoothly across transitions."""
    now = [0.0]
    emitted: list[str] = []
    pacer = StreamPacer(
        emit_thinking=lambda _s: None,
        emit_answer=emitted.append,
        enabled=True,
        clock=lambda: now[0],
    )

    # Phase 1: fast stream (240 chars/s -> 12 chars every 50 ms) for 1.5 s.
    frame_dt = 1.0 / 60.0
    next_arrival = 0.0
    pushed = 0
    for _ in range(90):  # 1.5 s at 60 FPS
        if now[0] >= next_arrival - 1e-9:
            pacer.push("answer", "a" * 12)
            pushed += 12
            next_arrival += 0.05
        pacer.step()
        now[0] += frame_dt
    fast_rate = pacer.current_rate("answer")
    assert 160.0 <= fast_rate <= 340.0, f"expected ~240 chars/s, got {fast_rate}"
    # Lag in steady state stays well below MAX_LAG_SECONDS * rate.
    assert pacer.buffered_chars("answer") <= int(240 * MAX_LAG_SECONDS) + 15

    # Phase 2: slow stream (24 chars/s -> 4 chars every 166.7 ms) for 2.0 s.
    next_arrival = now[0]
    for _ in range(120):
        if now[0] >= next_arrival - 1e-9:
            pacer.push("answer", "b" * 4)
            pushed += 4
            next_arrival += 1.0 / 6.0
        pacer.step()
        now[0] += frame_dt
    slow_rate = pacer.current_rate("answer")
    assert slow_rate < fast_rate * 0.45, f"expected slow rate << fast rate, got {slow_rate} vs {fast_rate}"
    assert 12.0 <= slow_rate <= 60.0

    pacer.flush()
    assert len("".join(emitted)) == pushed


def test_pacer_smooths_large_burst_within_max_lag():
    """A large burst packet spreads across multiple frames instead of dumping at once, yet finishes promptly."""
    now = [0.0]
    frames: list[int] = []
    pacer = StreamPacer(
        emit_thinking=lambda _s: None,
        emit_answer=lambda s: frames.append(len(s)),
        enabled=True,
        clock=lambda: now[0],
    )

    pacer.push("answer", "x" * 300)
    # Run 60 FPS ticks for 0.6s (well within bounded lag).
    for _ in range(40):
        now[0] += 1.0 / 60.0
        pacer.step()

    assert len(frames) >= 5, f"burst should spread across multiple frames, got {frames}"
    assert max(frames) < 150, f"single frame should not dump entire 300-char burst, max={max(frames)}"
    # After 0.6s the entire 300-char burst must be almost or fully drained.
    assert sum(frames) >= 270
    pacer.flush()
    assert sum(frames) == 300


def test_pacer_preserves_grapheme_clusters_and_exact_fidelity():
    """Slicing never splits ZWJ emoji, combining accents, CJK, or regional-indicator flags."""
    sample = "Hi 👨‍👩‍👧‍👦 y\u0302 中文 🇨🇳!"
    # Cutting inside any cluster keeps the cluster intact.
    assert safe_grapheme_cut("y\u0302z", 1) == 2
    assert safe_grapheme_cut("👨‍👩‍👧‍👦x", 1) == len("👨‍👩‍👧‍👦")
    assert safe_grapheme_cut("🇨🇳x", 1) == 2

    now = [0.0]
    out_answer: list[str] = []
    out_thinking: list[str] = []
    pacer = StreamPacer(
        emit_thinking=out_thinking.append,
        emit_answer=out_answer.append,
        enabled=True,
        clock=lambda: now[0],
    )
    pacer.push("thinking", sample)
    pacer.push("answer", sample)  # pushing answer flushes thinking first
    assert "".join(out_thinking) == sample
    while pacer.has_pending:
        now[0] += 0.02
        pacer.step()
    assert "".join(out_answer) == sample
    # No emitted piece may start with a combining mark or ZWJ.
    for piece in out_answer:
        assert not piece.startswith(("\u0302", "\u200d", "\ufe0f"))


def test_pacer_barrier_flushes_and_releases_animation_token_when_idle():
    """The animation token activates on push, deactivates when drained or flushed, and bypasses when disabled."""
    now = [0.0]
    token_states: list[bool] = []
    emitted_t: list[str] = []
    emitted_a: list[str] = []
    enabled = [True]
    pacer = StreamPacer(
        emit_thinking=emitted_t.append,
        emit_answer=emitted_a.append,
        enabled=lambda: enabled[0],
        clock=lambda: now[0],
        on_active_changed=token_states.append,
    )

    pacer.push("thinking", "reason step")
    assert token_states == [True]
    assert pacer.has_pending

    # Disabling (e.g., reduced_motion=True) + step immediately flushes and releases token.
    enabled[0] = False
    assert pacer.step() is True
    assert "".join(emitted_t) == "reason step"
    assert not pacer.has_pending
    assert token_states == [True, False]

    # When disabled, push passes straight through without activating the token.
    pacer.push("answer", "instant")
    assert "".join(emitted_a) == "instant"
    assert token_states == [True, False]


def test_projector_with_pacer_flushes_thinking_before_answer_and_tools():
    """Projector paces both thinking and answer deltas and flushes cleanly at every semantic barrier."""
    now = [0.0]
    transcript = Transcript()
    pacer = StreamPacer(
        emit_thinking=transcript.append_thinking,
        emit_answer=transcript.append_answer,
        enabled=True,
        clock=lambda: now[0],
    )
    projector = TranscriptProjector(transcript, pacer=pacer)
    projector.begin_turn("explain")

    # Push thinking delta: buffered until step or barrier.
    projector.project(ReasoningDelta(session_id="s1", text="thinking deeply..."))
    assert pacer.buffered_chars("thinking") == len("thinking deeply...")

    # Advance one frame: partial reveal appears in transcript.
    now[0] += 0.05
    assert pacer.step() is True
    assert pacer.buffered_chars("thinking") < len("thinking deeply...")

    # ReasoningFinished flushes remaining thinking immediately.
    projector.project(ReasoningFinished(session_id="s1"))
    assert pacer.buffered_chars("thinking") == 0
    assert any("thinking deeply..." in getattr(e, "text", "") for e in transcript.entries)

    # Answer delta paces, then ToolStarted barrier flushes answer before opening tool row.
    projector.project(TextDelta(session_id="s1", text="Checking files now."))
    assert pacer.buffered_chars("answer") == len("Checking files now.")
    projector.project(ToolStarted(session_id="s1", call_id="c1", name="read", arguments={"path": "a.py"}))
    assert pacer.buffered_chars("answer") == 0
    assert any("Checking files now." in getattr(e, "text", "") for e in transcript.entries)

    projector.project(TextDelta(session_id="s1", text=" All done."))
    projector.end_turn()
    assert not pacer.has_pending
    assert any("All done." in getattr(e, "text", "") for e in transcript.entries)


def test_safe_grapheme_cut_never_splits_zwj_flags_or_combining_for_any_budget():
    """Exhaustively check every cut budget on ZWJ family emoji, flags, combining marks, and VS16."""
    from zettcode.app.agent.conversation.pacer import safe_grapheme_cut

    samples = [
        "👨‍👩‍👧‍👦x",
        "🇨🇳🇺🇸ok",
        "e\u0301❤️a",
        "👩🏽‍💻test",
    ]
    for sample in samples:
        for budget in range(1, len(sample)):
            cut = safe_grapheme_cut(sample, budget)
            left, right = sample[:cut], sample[cut:]
            assert left and not left.endswith("\u200d"), f"left ended with ZWJ for {sample!r} @ {budget}"
            if right:
                assert right[0] not in ("\u200d", "\ufe0e", "\ufe0f", "\u0301"), (
                    f"right started with extender for {sample!r} @ {budget}"
                )
                # Ensure flag regional indicators are never split unevenly.
                ri_left = sum(1 for ch in left if 0x1F1E6 <= ord(ch) <= 0x1F1FF)
                assert ri_left % 2 == 0, f"flag pair split for {sample!r} @ {budget}"


def test_post_flush_idle_gap_decays_rate_and_throttled_frames_honor_max_lag():
    """After flush + idle pause, fast->slow transitions pace smoothly; wide frame dt honors MAX_LAG_SECONDS."""
    now = [0.0]
    emitted: list[str] = []
    pacer = StreamPacer(
        emit_thinking=lambda _s: None,
        emit_answer=emitted.append,
        enabled=True,
        clock=lambda: now[0],
    )
    # Warm up at fast 240 cps, then flush (simulating a tool barrier).
    for _ in range(15):
        now[0] += 0.05
        pacer.push("answer", "A" * 12)
        pacer.step()
    assert pacer.current_rate("answer") > 120.0
    pacer.flush()

    # 5 seconds idle, then slow 4-char chunk arrives: rate must have decayed cleanly, not dump instantly.
    now[0] += 5.0
    pacer.push("answer", "slow")
    assert pacer.current_rate("answer") <= 30.0
    emitted.clear()
    now[0] += 0.016
    pacer.step()
    assert len("".join(emitted)) < 4

    # Under throttled frame spacing (real_dt = 0.25s > MAX_STEP_DT_SECONDS), lag stays bounded by MAX_LAG_SECONDS.
    pacer.flush()
    pacer.reset()
    emitted.clear()
    pacer.push("answer", "X" * 200)
    now[0] += 0.25
    pacer.step()
    assert len("".join(emitted)) >= int(200 * (0.25 / 0.38))


def test_steering_interrupted_and_finished_flush_before_notice_and_complete_thinking():
    """Buffered thinking/answer text is flushed strictly before SteeringInterrupted / Finished notices."""
    from zettcode.sdk.events import Finished, SteeringInterrupted

    transcript = Transcript()
    pacer = StreamPacer(
        emit_thinking=transcript.append_thinking,
        emit_answer=transcript.append_answer,
        enabled=True,
        clock=lambda: 0.0,
    )
    projector = TranscriptProjector(transcript, pacer=pacer)
    projector.begin_turn("q")
    projector.project(ReasoningDelta(session_id="s1", text="buffered thought"))
    projector.project(TextDelta(session_id="s1", text="buffered answer"))
    projector.project(SteeringInterrupted(session_id="s1", text="new prompt"))
    assert not pacer.has_pending
    texts = [getattr(e, "text", "") for e in transcript.entries]
    ans_idx = next(i for i, t in enumerate(texts) if "buffered answer" in t)
    notice_idx = next(i for i, t in enumerate(texts) if "steering superseded" in t)
    assert ans_idx < notice_idx

    projector.project(ReasoningDelta(session_id="s1", text="final thought"))
    projector.project(Finished(session_id="s1", text=""))
    assert not pacer.has_pending
    assert any("final thought" in getattr(e, "text", "") for e in transcript.entries)
