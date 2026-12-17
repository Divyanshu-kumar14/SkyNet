# SkyNet

**A local-first, structured-first desktop agent for Arch Linux + Hyprland.**

Working name. Status: **Phase 0 prototype** — Tasks 1–6 spike code (native capture, input, click-through overlay, and global stop) is implemented and measured in the disposable nested fixture; see [IMPLEMENTATION.md](IMPLEMENTATION.md) and [spike/FINDINGS.md](spike/FINDINGS.md).

SkyNet lets you talk or type to your computer and have it operate real apps: it sees the screen, understands which window is focused, prefers structured actions (IPC, D-Bus, AT-SPI) over clicking, falls back to a real mouse/keyboard when it must, draws on screen to show you what it is doing, and asks before anything risky.

It is the Linux answer to OpenAI's Skydive — with a different bet.

## The bet

Skydive streams your whole desktop to a cloud model and clicks pixels. That is fast because it removes the screenshot round trip, but it is cloud-only, opaque, and expensive.

SkyNet bets on four things Linux does better:

1. **Structure before pixels.** `hyprctl`, D-Bus, AT-SPI and CLIs can avoid a vision round trip and perform known actions deterministically; the latency advantage must be measured.
2. **Local before cloud.** Start with one on-device VLM for grounding, OCR and planning; benchmark a separate grounder only if it improves the complete loop. The cloud is an optional escalation, not the default.
3. **Compositor context.** Window class, geometry, workspace, focus and monitor layout are known exactly — no guessing from pixels.
4. **Native Wayland execution.** Use Hyprland's virtual-pointer and virtual-keyboard protocols, capture the focused window where possible, and pass frames through sealed shared memory rather than routine PNG files. `uinput` is a compatibility fallback, not the default.

What that buys: privacy, latency on common actions, reliability, and near-zero marginal cost. What it does not buy: GPT-6-class long-horizon visual reasoning. That gap is closed by an optional cloud planner, not hidden.

## Documents

| File | What it covers |
|---|---|
| [DESIGN.md](DESIGN.md) | What we are building, the architecture, processes, IPC, action schema, coordinates, control loop, config |
| [PROBLEMS.md](PROBLEMS.md) | The hard problems on Wayland/Arch and exactly how each is handled |
| [MODEL.md](MODEL.md) | Single-model baseline, split-model alternative, VRAM budget, serving, evaluation |
| [SAFETY.md](SAFETY.md) | Threat model, policy engine, confirmations, prompt injection, privacy, kill switch |
| [ROADMAP.md](ROADMAP.md) | Phases, deliverables, exit criteria, repo layout, risks |
| [IMPLEMENTATION.md](IMPLEMENTATION.md) | Step-by-step build plan, exact files/interfaces, TDD, isolation, benchmarks and packaging |
| [EVALUATION.md](EVALUATION.md) | Metrics, 20-task suite, how we prove it is better than Skydive |
| [ADR-0001.md](ADR-0001.md) | The architecture decision record and rejected alternatives |
| [SKYDIVE-RESEARCH.md](SKYDIVE-RESEARCH.md) | Condensed research notes on Skydive, sources, and what we copy or reject |

Deeper research lives in Serena memory: `.serena/memories/skydive/*.md`.

## Target machine (verified)

- Arch Linux, **Wayland**, **Hyprland 0.57.2**
- Intel Raptor Lake iGPU + **NVIDIA RTX 3050 Laptop, 6 GB**
- PipeWire 1.6, `xdg-desktop-portal-hyprland`, `gpu-screen-recorder`, `gtk4-layer-shell`, `at-spi2-core`, `wtype`
- `grim` works, and a read-only runtime registry probe confirmed `zwlr_screencopy_manager_v1` v3, `zwlr_virtual_pointer_manager_v1` v2, `zwp_virtual_keyboard_manager_v1` v1 and `hyprland_toplevel_export_manager_v1` v2.
- `/dev/uinput` exists but is root-only; it is a fallback, not part of the native setup. `ydotool`/`dotool` are not installed.
- The Hyprland portal provides ScreenCast, Screenshot, GlobalShortcuts and InputCapture, but not RemoteDesktop/libei injection. Portal/libei is therefore a portability path, not a local input solution.

## Non-goals (v1)

- Cross-platform. Hyprland first; other compositors later.
- Fully autonomous long-running work. This is a co-pilot you watch.
- Cloud-only operation. Cloud is opt-in per session.
- Replacing your shell, editor, or automation tools. It drives them.
- Beating GPT-6.1 Terra at visual reasoning. It routes around it.

## Next step

Phase 0 spike (see [ROADMAP.md](ROADMAP.md)): prove window/monitor capture → overlay → absolute click/type → global stop and forced-kill cleanup, measured end to end, before writing the agent.
