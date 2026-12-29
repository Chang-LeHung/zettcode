# Adaptive Stream Pacing Design (`StreamPacer`)

## Problem

Model providers, reverse proxies, and external harnesses deliver streamed `thinking` and `answer` tokens in uneven bursts: one SSE packet may carry 1 token, while the next carries 120–400 characters buffered by a proxy or batched by a provider. Painting raw arrivals directly onto the terminal produces a jerky "stutter-then-dump" cadence where large blocks suddenly jump onto screen.

Naive fixed-speed typewriters fail in the opposite direction:
- Too slow → falls seconds behind fast models (e.g. 200+ tok/s) and delays perceived completion.
- Too fast → drains immediately on slow models (e.g. 15 tok/s) and degrades back to burst-and-pause.
- Blocking `await asyncio.sleep(...)` inside the stream reader slows down model ingestion, tool dispatch, and token-per-second metrics.

## Design Goals

1. **Zero impact on token throughput or program speed**: The producer (network/SDK event stream) never awaits or sleeps; it only performs $O(1)$ list append and returns immediately.
2. **Rate-tracking visual steadiness**: When tokens arrive fast, on-screen output moves fast; when tokens arrive slow, on-screen output moves slow; speed transitions smoothly without stutter or oscillation.
3. **Bounded visual lag**: Even under huge single-packet bursts, screen output never lags behind the model by more than $\tau_{\text{max}} = 380\text{ ms}$.
4. **Both `thinking` and `answer` channels**: Both reasoning and response streams share the same algorithm on independent channels.
5. **Strict semantic ordering & zero lost characters**: Phase transitions (`thinking` → `answer`), tool calls, compaction, turn completion, cancellation, and errors perform an immediate 0-latency barrier `flush()`.
6. **Zero idle CPU overhead**: Reuses `TerminalApp.scheduler` with a dedicated `stream_pace` animation token that is active *only* while a channel buffer is non-empty, obeying R14 (adaptive CPU budget) and R15 (skip unchanged frames).

---

## Architecture: Producer-Consumer Decoupling

```mermaid
flowchart LR
    SSE["Model / Harness Stream (SSE / ACP / SDK)"] -->|"push(channel, delta) O(1)"| Pacer["StreamPacer (thinking & answer buffers)"]
    Pacer -->|"stream_pace token active iff buffered > 0"| Sched["TerminalApp Scheduler (R14/R15)"]
    Sched -->|"RootWidget.on_tick()"| Step["pacer.step(now)"]
    Step -->|"grapheme-safe slice"| Tx["Transcript.append_thinking / append_answer (R28 O(1) tail dirty)"]
    Barrier["Barrier: complete_thinking / start_tool / end_turn"] -->|"flush() 0ms"| Tx
```

- **Ingestion (`push`)**: Runs synchronously inside `TranscriptProjector.project` for native streaming turns. Never blocks the event loop or delays `UsageUpdated`, `ToolStarted`, persistence, or `RUN_COMPLETED`.
- **Presentation (`step`)**: Driven once per scheduled frame inside `RootWidget.on_tick()`. Emits at most one coalesced slice per active channel per frame, triggering a single tail-dirty update (R28) instead of repainting for every tiny network chunk.
- **Passthrough**: Automatically disabled (direct passthrough with zero buffering) when `reduced_motion=True`, during history replay, or when `TerminalApp.presenting` is `False` (headless/batch mode).

---

## Mathematical Control Law

Each channel maintains a FIFO character buffer of length $B(t)$ (in Unicode scalar characters), an estimated upstream arrival rate $\hat{r}_{\text{in}}(t)$ (chars/s), a slew-limited display rate $r_{\text{out}}(t)$ (chars/s), and a fractional carry $c(t) \in [0, 1)$.

### 1. Windowed EWMA Arrival-Rate Estimator

Raw inter-arrival intervals between TCP packets can be sub-millisecond, causing naive $\Delta c / \Delta t$ to spike wildly. Arrivals are aggregated over a minimum sampling window $W_{\min} = 40\text{ ms}$ before updating the exponentially weighted moving average:

$$\hat{r}_{\text{in}}(t) = (1 - \alpha)\,\hat{r}_{\text{in}}(t^-) + \alpha\,\frac{\Delta c_{\text{win}}}{\Delta t_{\text{win}}}, \qquad \alpha = 0.30$$

On the very first arrival of a turn (when $\hat{r}_{\text{in}} = 0$), the estimator bootstraps to $\max(r_{\min},\, \Delta c / \tau_{\text{target}})$ so reveal starts smoothly on the next frame without waiting for a second packet.

During upstream pauses longer than $W_{\min}$, the effective arrival rate decays gently with half-life $\tau_{1/2} = 350\text{ ms}$:

$$\hat{r}_{\text{eff}}(t) = \max\!\left(r_{\min},\; \hat{r}_{\text{in}}(t) \cdot 2^{-\text{idle}(t) / \tau_{1/2}}\right)$$

### 2. Feedforward + Proportional Cushion Controller + Hard Lag Ceiling

To absorb chunk jitter while keeping visual latency imperceptible, the controller targets a dynamic buffer depth proportional to the current arrival rate:

$$B^*(t) = \hat{r}_{\text{eff}}(t) \cdot \tau_{\text{target}}, \qquad \tau_{\text{target}} = 140\text{ ms}$$

The desired display rate combines **feedforward rate tracking** ($\hat{r}_{\text{eff}}$), **proportional backlog convergence**, and a **hard lag ceiling**:

$$r_{\text{desired}}(t) = \max\!\left(r_{\min},\; \hat{r}_{\text{eff}}(t) + \frac{B(t) - B^*(t)}{\tau_{\text{catch}}},\; \frac{B(t)}{\tau_{\text{max}}}\right)$$

- **Steady state ($B \approx B^*$)**: The proportional term vanishes and $r_{\text{desired}} \approx \hat{r}_{\text{eff}}$ — output automatically matches the model's true speed whether the stream runs at 15 chars/s or 800 chars/s.
- **Burst arrival ($B \gg B^*$)**: The proportional term smoothly accelerates drain, and $B / \tau_{\text{max}}$ guarantees lag never exceeds $\tau_{\text{max}} = 380\text{ ms}$.
- **Upstream slowdown ($B < B^*$)**: The proportional term becomes negative (floored at $r_{\min} = 12\text{ chars/s}$), gently tapering output speed instead of abruptly emptying the buffer and freezing.

### 3. Slew-Rate Limiter & Fractional Carry

To prevent jarring frame-to-frame speed jumps when arrival rate shifts, $r_{\text{out}}$ tracks $r_{\text{desired}}$ under multiplicative acceleration/deceleration limits per second:

$$r_{\text{out}}(t) = \max\!\left(\text{clamp}\!\left(r_{\text{desired}},\; r_{\text{out}}(t^-)\,/\,D^{\Delta t},\; r_{\text{out}}(t^-)\cdot A^{\Delta t}\right),\; \frac{B(t)}{\tau_{\text{max}}},\; r_{\min}\right)$$

where $A = 5.0\,\text{s}^{-1}$, $D = 6.0\,\text{s}^{-1}$, and $\Delta t = \min(\Delta t_{\text{real}}, 100\text{ ms})$. When a channel drains naturally or after a barrier `flush()` and then stays idle before the next arrival, both $\hat{r}_{\text{in}}$ and $r_{\text{out}}$ decay across the elapsed idle gap so a fast-to-slow transition converges immediately instead of remaining pinned at the prior burst rate.

The per-frame character budget enforces the hard lag ceiling against real elapsed frame spacing $\Delta t_{\text{real}}$ (so even if CPU-budget throttling widens frame intervals past $100\text{ ms}$, wall-clock lag still stays bounded by $\tau_{\text{max}}$) and uses fractional accumulation:

$$b(t) = \max\!\left(r_{\text{out}}(t)\,\Delta t,\; B(t)\,\min\!\left(1,\frac{\Delta t_{\text{real}}}{\tau_{\text{max}}}\right)\right) + c(t^-), \qquad k = \lfloor b(t) \rfloor, \qquad c(t) = b(t) - k$$

so even a slow 12 chars/s stream at 60 FPS ($0.2$ chars/frame) emits 1 character cleanly every 5 frames without underflowing to zero.

---

## Parameters Summary

| Parameter | Value | Purpose |
| --- | --- | --- |
| `TARGET_CUSHION_SECONDS` ($\tau_{\text{target}}$) | `0.14 s` | Absorbs chunk jitter (~8 frames at 60 FPS) with negligible perceived delay |
| `CATCHUP_HORIZON_SECONDS` ($\tau_{\text{catch}}$) | `0.20 s` | Time constant for proportional convergence to $B^*$ |
| `MAX_LAG_SECONDS` ($\tau_{\text{max}}$) | `0.38 s` | Hard cap on visual lag during large proxy bursts |
| `RATE_EWMA_ALPHA` ($\alpha$) | `0.30` | Balances responsiveness to speed changes against burst noise |
| `SAMPLE_WINDOW_MIN_SECONDS` ($W_{\min}$) | `0.04 s` | Coalesces sub-40 ms packet bursts before sampling rate |
| `IDLE_DECAY_HALFLIFE_SECONDS` ($\tau_{1/2}$) | `0.35 s` | Smoothly lowers target rate when upstream pauses |
| `MIN_RATE_CPS` ($r_{\min}$) | `12.0 chars/s` | Prevents tiny final tails from crawling |
| `MAX_ACCEL_PER_SECOND` / `MAX_DECEL_PER_SECOND` | `5.0` / `6.0` | Smooth multiplicative slew limits on speed changes |
| `MAX_STEP_DT_SECONDS` | `0.10 s` | Prevents huge single-frame jumps after scheduler hiccups |

---

## Grapheme Safety & Barrier Flushes

- **Grapheme-safe cuts (`safe_grapheme_cut`)**: Slices never detach combining marks (`Mn`/`Mc`/`Me`), variation selectors (`U+FE0E`/`U+FE0F`), Fitzpatrick skin-tone modifiers, ZWJ-linked emoji sequences, or split regional-indicator flag pairs.
- **Barrier flushes (`flush`)**: Executed synchronously (0 ms) before:
  1. Switching from `thinking` to `answer` (`TextDelta` flushes `thinking` first).
  2. `ReasoningFinished` / `complete_thinking()`.
  3. `ToolStarted`, `ServerToolStarted`, `CompactionStarted`, `ModelStopped`, `Steered`, `SteeringFinished`, `SteeringInterrupted`, `Finished`.
  4. Turn end, `/continue` end, cancellation, or error (`flush_pacer()` before `_settle_wait()` / terminal notices, and `end_turn()`).
  5. Toggling `reduced_motion=True` or disabling pacing.

## Verification

Pinned by invariant **R30** in `docs/internal/invariants.md` and `packages/zettcode-app/tests/test_stream_pacer.py`:
- Rate tracking across slow (20 chars/s), fast (240 chars/s), and mid-stream speed transitions.
- Burst smoothing without exceeding `MAX_LAG_SECONDS`.
- Exact character fidelity across `thinking` + `answer` barrier flushes.
- Grapheme cluster preservation (ZWJ emoji, combining accents, CJK, flag pairs).
- Animation token lifecycle (`stream_pace` released when idle) and `reduced_motion` passthrough.
