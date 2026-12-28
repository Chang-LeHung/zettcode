"""Benchmark slash commands, full-screen overlays, inline tool scrolling, and rewind jitter.

This probe measures the user-facing hot paths that command opens and modal
interactions hit on a real session:

* ``context_measure``: ``ContextExtension`` token counting (cold + warm cache) on
  a multi-hundred-message conversation with tool schemas.
* ``context_scroll``: scrolling ``ContextPage`` mounted over a 200-turn transcript.
* ``context_slide``: 60 frames of compaction-knob animation on ``ContextPage``.
* ``hub_tick``: 1-second refresh ticks on ``HubPage`` (Daemons tab, 60 rows)
  mounted over a 200-turn transcript.
* ``hub_scroll``: cursor movement across rows in ``HubPage``.
* ``rewind_step``: stepping through mixed short/long prompts in ``RewindPage``
  plus counting how often ``list.rect.height`` jumps (visual jitter).
* ``inline_wheel``: a 20-tick mouse-wheel burst inside an expanded 200-line tool
  row, reporting frame time and maximum single-frame scroll jump.
* ``plugins_catalog``: building the ``/plugins`` catalog.

Run with ``cd packages/zettcode && uv run --no-sync python -m perf.commands``.
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from typing import Any

from zett_agent.messages import AssistantMessage, SystemMessage, ToolCall, ToolMessage, UserMessage

from zettcode.commands.context_page import ContextPage
from zettcode.commands.hub import DAEMONS, Daemon, HubData, HubPage, Peer
from zettcode.commands.rewind import RewindPage
from zettcode.engine.extensions.context import Tokenizer, measure
from zettcode.engine.plugins.switches import catalog as plugins_catalog
from zettcode.plugin_api.panels import bottom_panel
from zettcode.sdk.session import Message, TreeNode
from zettcode.sdk.types import ContextReport, ContextShare
from zettcode.tui import KeyEvent, MouseAction, MouseEvent, Screen

from .harness import DEFAULT_HEIGHT, DEFAULT_WIDTH, build, table


def _fake_tool(index: int) -> SimpleNamespace:
    return SimpleNamespace(
        name=f"tool_{index}",
        description=f"Run structured operation {index} against the active workspace repository.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to inspect."},
                "limit": {"type": "integer", "default": 100},
                "flags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["path"],
        },
    )


def _sample_messages(turns: int) -> tuple[list[Any], list[Any]]:
    messages: list[Any] = []
    for index in range(turns):
        messages.append(UserMessage(content=f"Turn {index}: inspect packages/zettcode-app/src/zettcode/app/ui/app.py"))
        messages.append(
            AssistantMessage(
                content=f"Inspecting file for turn {index}.",
                tool_calls=(
                    ToolCall(
                        id=f"call-{index}",
                        name="read_file",
                        arguments={
                            "path": f"packages/zettcode-app/src/zettcode/app/ui/file_{index % 10}.py",
                            "offset": index * 10,
                            "limit": 80,
                        },
                    ),
                ),
            )
        )
        messages.append(
            ToolMessage(
                tool_call_id=f"call-{index}",
                name="read_file",
                content="\n".join(f"line {line}: def fn_{line}(x: int) -> int: return x + 1" for line in range(12)),
            )
        )
    tools: list[Any] = [_fake_tool(index) for index in range(25)]
    return messages, tools


def bench_context_measure(turns: int) -> tuple[float, float]:
    """Return (cold_ms, warm_ms) for ``measure()`` over ``turns`` turns."""
    messages, tools = _sample_messages(turns)
    all_messages = [SystemMessage(content="You are ZettCode, a coding agent.\n" * 40), *messages]
    tokenizer = Tokenizer()
    counts: dict[int, object] = {}

    start = perf_counter()
    measure(all_messages, tools, window=200_000, tokenizer=tokenizer, counts=counts)  # type: ignore[arg-type]
    cold_ms = (perf_counter() - start) * 1000.0

    # Warm cache: measure 10 times and average.
    repeats = 10
    start = perf_counter()
    for _ in range(repeats):
        measure(all_messages, tools, window=200_000, tokenizer=tokenizer, counts=counts)  # type: ignore[arg-type]
    warm_ms = (perf_counter() - start) * 1000.0 / repeats
    return cold_ms, warm_ms


def _sample_context_report() -> ContextReport:
    return ContextReport(
        window=200_000,
        used=64_200,
        measured_by="cl100k_base",
        shares=(
            ContextShare("System prompt", 4_200, 1),
            ContextShare("Tool schemas", 8_100, 25),
            ContextShare("User messages", 9_400, 32),
            ContextShare("Assistant messages", 18_500, 64),
            ContextShare("Tool output", 24_000, 48),
        ),
        from_provider=True,
    )


def bench_context_page(turns: int, frames: int) -> tuple[float, float]:
    """Return (scroll_us_per_frame, slide_us_per_frame) for ``ContextPage``."""
    perf = build(turns, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT)
    try:
        page = ContextPage(
            _sample_context_report(),
            path=Path("/tmp/sessions/01a145fa/data.jsonl"),
            workspace=perf.workspace,
            model="perf-model",
            trigger=160_000,
            compact_percent=80.0,
            cache_hit_rate=0.92,
            cache_read_tokens=58_000,
            on_cancel=lambda: None,
        )
        screen = Screen(page, name="context")
        perf.app.app.push_screen(screen)
        perf.frame()

        # Scroll benchmark (short terminal so ContextPage scrolls).
        perf.app.app.resize(DEFAULT_WIDTH, 22)
        perf.frame()
        scroll_total = 0.0
        for index in range(frames):
            action = MouseAction.SCROLL_DOWN if (index // 8) % 2 == 0 else MouseAction.SCROLL_UP
            start = perf_counter()
            perf.app.app.dispatch(MouseEvent(action=action, x=20, y=10))
            perf.frame()
            scroll_total += perf_counter() - start
        scroll_us = scroll_total / frames * 1_000_000.0

        # Knob slide animation benchmark.
        perf.app.app.resize(DEFAULT_WIDTH, DEFAULT_HEIGHT)
        perf.frame()
        perf.app.app.dispatch(KeyEvent(key="left"))
        slide_total = 0.0
        for _ in range(frames):
            perf.advance(0.016)
            start = perf_counter()
            perf.frame()
            slide_total += perf_counter() - start
        slide_us = slide_total / frames * 1_000_000.0
        return scroll_us, slide_us
    finally:
        perf.close()


def _sample_hub_data(rows: int) -> HubData:
    now = time.time()
    peers = tuple(
        Peer(
            handle=f"peer-{i}",
            title=f"Worker session {i} handling module refactor",
            status="working" if i % 4 == 0 else "idle",
            workspace=f"/workspace/proj-{i % 5}",
            session_id=f"sess-{i:04d}-abcdef",
            activity=now - i * 15.0,
            work_started_at=now - (i + 1) * 3.0 if i % 4 == 0 else None,
            started_at=now - (i + 10) * 60.0,
            model="claude-sonnet-4-6",
            context_tokens=15_000 + i * 1_000,
            context_window=200_000,
            input_tokens=40_000 + i * 500,
            output_tokens=6_000 + i * 100,
            output_rate=95.5,
            requests=12 + i,
        )
        for i in range(rows)
    )
    daemons = tuple(
        Daemon(
            session_id=f"daemon-{i:04d}-123456",
            label=f"bot-worker-{i}",
            status="working" if i % 3 == 0 else "idle",
            model="claude-sonnet-4-6",
            workspace=f"/workspace/proj-{i % 5}",
            name=f"worker-{i}",
            title=f"Refactor subsystem {i} and run full verification suite",
            effort="high",
            permission="full",
            activity=now - i * 12.0,
            work_started_at=now - (i + 1) * 4.0 if i % 3 == 0 else None,
            started_at=now - (i + 5) * 120.0,
            context_tokens=20_000 + i * 1_500,
            context_window=200_000,
            input_tokens=50_000 + i * 600,
            output_tokens=8_000 + i * 120,
            output_rate=110.2,
            requests=18 + i,
        )
        for i in range(rows)
    )
    return HubData(
        peers=peers,
        daemons=daemons,
        stored=daemons[:20],
        me_name="main",
        me_title="Main session",
        me_id="me-0001",
        now=now,
        read_at=time.monotonic(),
    )


def bench_hub_page(turns: int, frames: int, rows: int = 60) -> tuple[float, float]:
    """Return (tick_us_per_frame, scroll_us_per_frame) for ``HubPage``."""
    perf = build(turns, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT)
    try:
        data = _sample_hub_data(rows)
        page = HubPage(data, on_close=lambda: None)
        page.tab = DAEMONS
        screen = Screen(page, name="hub")
        perf.app.app.push_screen(screen)
        page._show(DAEMONS)
        perf.frame()

        # 1-second ticks (each advances clock by 1.0s so working timers tick).
        tick_frames = max(20, frames // 2)
        tick_total = 0.0
        for _ in range(tick_frames):
            perf.advance(1.0)
            start = perf_counter()
            perf.frame()
            tick_total += perf_counter() - start
        tick_us = tick_total / tick_frames * 1_000_000.0

        # Cursor movement down/up across rows.
        scroll_total = 0.0
        for index in range(frames):
            key = "down" if (index // 20) % 2 == 0 else "up"
            start = perf_counter()
            perf.app.app.dispatch(KeyEvent(key=key))
            perf.frame()
            scroll_total += perf_counter() - start
        scroll_us = scroll_total / frames * 1_000_000.0
        return tick_us, scroll_us
    finally:
        perf.close()


def bench_rewind_page(turns: int) -> tuple[float, int]:
    """Return (step_us_per_frame, height_jumps) for ``RewindPage``."""
    perf = build(turns, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT)
    try:
        now = datetime.now(timezone.utc)
        nodes: list[TreeNode] = []
        for i in range(24):
            # Alternate short single-line prompts and long wrapping prompts.
            text = (
                f"Short prompt {i}"
                if i % 2 == 0
                else (
                    f"Long multi-clause prompt {i}: inspect the rendering pipeline, "
                    "profile every slash command overlay, fix inline scroll wheel jumps, "
                    "and ensure millisecond exit latency across all workspace workers."
                )
            )
            nodes.append(
                TreeNode(
                    id=f"msg-{i:03d}",
                    parent_id=f"msg-{i - 1:03d}" if i else None,
                    active=True,
                    in_context=True,
                    created_at=now - timedelta(minutes=(24 - i) * 3),
                    message=Message(role="user", text=text),
                )
            )
        page = RewindPage(nodes, on_select=lambda _id: None, on_cancel=lambda: None, now=now)
        panel = bottom_panel(page, rows=14)
        screen = Screen(panel, name="rewind")
        perf.app.app.push_screen(screen)
        perf.frame()

        prev_height = page.list.rect.height
        jumps = 0
        steps = 40
        total = 0.0
        for index in range(steps):
            key = "up" if index < steps // 2 else "down"
            start = perf_counter()
            perf.app.app.dispatch(KeyEvent(key=key))
            perf.frame()
            total += perf_counter() - start
            cur_height = page.list.rect.height
            if cur_height != prev_height:
                jumps += 1
                prev_height = cur_height
        return total / steps * 1_000_000.0, jumps
    finally:
        perf.close()


def bench_inline_wheel() -> tuple[float, int]:
    """Return (burst_ms, max_single_frame_jump) for a 20-tick wheel burst inside an expanded tool."""
    perf = build(5, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT, seed_transcript=False)
    try:
        body = "\n".join(f"{i:4d}  def handler_{i}(value: int) -> int: return value * 2" for i in range(1, 220))
        perf.transcript.begin_turn("Show a large file")
        perf.transcript.start_tool("big-read", "read_file", {"path": "src/big.py"})
        perf.transcript.complete_tool("big-read", body)
        entry = next(e for e in perf.transcript.entries if getattr(e, "call_id", "") == "big-read")
        perf.transcript.toggle(entry.id)
        perf.frame()

        # Find coordinates inside the tool body inside TranscriptView.
        tv = perf.app.view
        tx = tv.rect.x + 6
        ty = tv.rect.y + min(8, max(2, tv.rect.height - 2))

        before_offset = getattr(entry, "scroll_offset", 0)
        start = perf_counter()
        # Simulate a single-frame burst of 20 trackpad wheel-down events before paint.
        for _ in range(20):
            perf.app.app.dispatch(MouseEvent(action=MouseAction.SCROLL_DOWN, x=tx, y=ty))
        perf.frame()
        burst_ms = (perf_counter() - start) * 1000.0
        after_offset = getattr(entry, "scroll_offset", 0)
        return burst_ms, abs(after_offset - before_offset)
    finally:
        perf.close()


def bench_plugins_catalog() -> tuple[float, float]:
    """Return (cold_ms, warm_ms) for ``plugins_catalog``."""
    perf = build(1, seed_transcript=False)
    try:
        cfg = perf.app.agent.runtime.config
        bundle = perf.app.agent.runtime.plugins
        start = perf_counter()
        plugins_catalog(cfg, bundle)
        cold_ms = (perf_counter() - start) * 1000.0

        repeats = 5
        start = perf_counter()
        for _ in range(repeats):
            plugins_catalog(cfg, bundle)
        warm_ms = (perf_counter() - start) * 1000.0 / repeats
        return cold_ms, warm_ms
    finally:
        perf.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--turns", type=int, default=200, help="background transcript turns (default 200)")
    parser.add_argument("--frames", type=int, default=60, help="frames per overlay benchmark (default 60)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    ctx_cold, ctx_warm = bench_context_measure(args.turns)
    ctx_scroll, ctx_slide = bench_context_page(args.turns, args.frames)
    hub_tick, hub_scroll = bench_hub_page(args.turns, args.frames)
    rewind_us, rewind_jumps = bench_rewind_page(args.turns)
    wheel_ms, wheel_jump = bench_inline_wheel()
    plug_cold, plug_warm = bench_plugins_catalog()

    rows = [
        ["context measure (cold)", f"{ctx_cold:8.2f} ms", f"{args.turns} turns + 25 tools"],
        ["context measure (warm)", f"{ctx_warm:8.2f} ms", "cached counts"],
        ["context scroll", f"{ctx_scroll:8.1f} us/f", f"over {args.turns}-turn transcript"],
        ["context knob slide", f"{ctx_slide:8.1f} us/f", "60 FPS animation"],
        ["hub 1s tick (60 rows)", f"{hub_tick:8.1f} us/f", f"over {args.turns}-turn transcript"],
        ["hub cursor scroll", f"{hub_scroll:8.1f} us/f", "60 daemon rows"],
        ["rewind step", f"{rewind_us:8.1f} us/f", f"height jumps: {rewind_jumps} / 40 steps"],
        ["inline wheel (20 ticks)", f"{wheel_ms:8.2f} ms", f"single-frame jump: {wheel_jump} rows"],
        ["plugins catalog (cold)", f"{plug_cold:8.2f} ms", "entry_points + disk"],
        ["plugins catalog (warm)", f"{plug_warm:8.2f} ms", "repeat open"],
    ]
    print(f"turns={args.turns}  frames={args.frames}  size={DEFAULT_WIDTH}x{DEFAULT_HEIGHT}\n")
    print(table(["benchmark", "metric", "notes"], rows))


if __name__ == "__main__":
    main()
