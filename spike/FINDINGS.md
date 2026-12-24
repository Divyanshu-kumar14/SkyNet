# Phase 0 native capture, input and stop findings

## Batch 5 decision on 2026-12-25

**No-go for performance sign-off.** The strict release capture gate failed.
The 200-iteration loop and CPU gates remain **UNVERIFIED** because no
disposable graphical VM was available. Run `./scripts/bench-physical` only
inside such a VM. The targets are loop p95 <250 ms and CPU <8% of one core
while sampling at 12 fps. The JSON artifact records the blocker and preserves
the earlier nested measurements under `historical_nested_run`.

The following measurements used the isolated nested compositor from
`scripts/test-session` on the Batch 5 working tree based on `1ba72d0a`.

- Each capture target ran for 60 s at exactly 1920×1080. Window capture
  produced 719 frames at p95 20.81 ms and monitor capture produced 720 at
  p95 23.65 ms. Both exceeded the 20 ms limit. All frames were nonblank,
  with zero pacing misses or image files. Unchanged-screen requests advanced
  the sequence within 300 ms. See `docs/testing.md` for the full timing table.
- Two outputs at scale 1.25 yielded p95 error 0.600 px across 100 points,
  zero wrong-monitor events and rejection of stale input. All 50 overlay
  clicks and the typed text reached the focused fixture. An annotation
  changed only monitor pixels. A highlighted GTK menu item changed both
  exports and the fixture received the selection.
- An independent `wtype` client pressed Super+Shift+Space through the
  configured Hyprland binding. Global stop succeeded 20/20 with alternating
  focus. The SkyNet-generated chord did not trigger stop. This is
  **independent-client injection** with no physical-input provenance.
- Interrupt-to-last-event measured 7.584 ms for maximum-length typing,
  7.562 ms for modifier hold and 7.233 ms mid-drag. The 100 ms limit held
  in all three cases. Normal exit, direct SIGKILL and supervised worker
  SIGKILL each left input clean in 20/20 trials. Direct cleanup depends on
  compositor resource teardown and `release_pressed_on_close`. The independent
  supervisor releases held input on worker EOF.
- CLI stop cleared the overlay. Killing the stop service removed the
  shortcut and blocked new annotations until reconnection.

## Historical measurements from 2026-12-17

The following sections describe the earlier implementation. The dispatcher
test below bypassed chord resolution. Batch 5 replaces it with a client that
sends the configured keys. Earlier timing results apply only to their
recorded environment.

### Environment and provenance

- Host: x86_64, Intel Core i5-13450HX (16 logical CPUs), 16 GiB RAM, Intel
  UHD + NVIDIA GeForce RTX 3050 6GB Laptop GPU (`nvidia-smi` unavailable
  inside the sandbox, rc=9), kernel `7.3.9-1-cachyos-bore`.
- Compositor: pinned Hyprland 0.57.2 (`11cbc6c5`, Aquamarine 0.16.0), running
  as a nested Wayland client inside the disposable session.
- Overlay/stop suite (`scripts/test-stop`): two configured fixture monitors
  `HEADLESS-1` 1920x1080@60 @1.25 normal and `HEADLESS-2` 1600x900@60 @1.25
  rotated 90° at `-720x0`.
- Benchmark (`scripts/bench-physical`): nested output `WAYLAND-1`
  1841x1038@60, scale 2, as recorded in the raw JSON. Binaries: debug
  `skynet-capture`, `skynet-input`, `fixture-gui` (hashes in
  `results/phase0/bench-physical.json`). This is a **nested-compositor-fixture**
  loop using SkyNet's native `zwlr_virtual_pointer_v1` /
  `zwp_virtual_keyboard_v1` paths, not a physical-display or physical-input
  run.
- Global stop chord provenance: **independent-client injection** via
  `hyprctl eval 'hl.dispatch(hl.dsp.global("skynet:stop"))'` from an
  independent Hyprland client. No physical-input provenance is claimed; the
  nested fixture has no independent physical input device source outside
  SkyNet's virtual pointer/keyboard protocols.
- Activity-only observation was evaluated only in isolation through the
  compositor shortcut subscription; it is not a universal HID/key-identity
  observer, `Esc×2` is not enabled, and no any-key/any-mouse preemption is
  claimed.
- Working-tree provenance: measured on baseline `a4b4c6e` plus the uncommitted
  Task 6 working tree (`git.dirty=true` in
  `results/phase0/bench-physical.json`); re-run after committing for a
  clean-tree artifact.

### Overlay and global stop (`scripts/test-stop`)

- **Overlay click-through:** GTK4 + `gtk4-layer-shell` windows are initialized
  before realization, use the `overlay` layer, namespace `skynet-overlay`,
  keyboard mode `none`, exclusive zone 0, and an empty input region. 50/50
  clicks and typing (`Overlay pass 123`) reached the focused underlay fixture;
  focus did not change. Layer windows survived workspace switching and
  monitor hotplug/removal (2 surfaces on `HEADLESS-1`/`HEADLESS-2`, rebuilt on
  added monitor). `Annotation::{Point, Circle, Text, Clear}` rendered via
  Cairo; invalid annotations were rejected; CLI stop and every global stop
  event cleared annotations (`stop_clear_count` incremented each time).
- **Global shortcut registration:** `hyprland_global_shortcuts_manager_v1`
  registered app ID `skynet`, ID `stop`, description `Stop SkyNet`, trigger
  `SUPER+SHIFT+SPACE`; `hyprctl globalshortcuts` shows
  `skynet:stop -> Stop SkyNet`. Bare `Esc` is never bound globally in the
  fixture config.
- **SkyNet-generated chord rejection:** sending `SUPER+SHIFT+SPACE` through
  SkyNet's virtual keyboard did not increment the stop count
  (`skynet_generated_stop_chord_rejected: true`). The fixture config disables
  keybind dispatch for `hl-virtual-keyboard`; the stop chord cannot be
  authorized by SkyNet's own synthesized input.
- **Global stop with arbitrary fixture focus:** 20/20 trials with alternating
  focus between two fixture windows on separate workspaces. Each trial focused
  the target, added an overlay annotation, triggered the shortcut, and
  required stop count `+1` from source `global_shortcut`, overlay clear count
  `+1`, and unchanged fixture focus.
- **Interrupt-to-last-event latency (<100 ms gate):**

  | Action in flight | Trigger start -> input last-event | Internal cancellation |
  |---|---|---|
  | Maximum-length typing (4000 chars) | 7.180 ms | 0.148 ms |
  | Modifier hold (`SHIFT`, 5000 ms) | 7.717 ms | 0.527 ms |
  | Mid-drag (5000 ms) | 7.515 ms | 0.364 ms |

  Clean lowercase typing after each stop proved no modifier remained held; a
  follow-up click after the mid-drag stop proved the pointer button was
  released.
- **Cleanup after exit / crash:**
  - Normal exit with held input: 20/20 clean (no stuck click, no held
    modifier).
  - Direct `SIGKILL` of `skynet-input`: 20/20 clean. Mechanism:
    `InputGuard` releases on normal/error paths; on `SIGKILL`, compositor
    resource destruction releases the pointer's held button and the virtual
    keyboard's pressed keys only with Hyprland
    `input.virtualkeyboard.release_pressed_on_close = true` (enabled in the
    fixture config); in-process cleanup alone is insufficient.
  - `SIGKILL` of the worker behind an independent input supervisor: 20/20
    clean. The supervisor owns the virtual devices, detects worker EOF
    (`SIGKILL`), cancels the active action, and releases held input. The
    supervisor itself is also subject to compositor resource-destruction
    cleanup when killed.
  - `SIGKILL` of `skynet-stop`: compositor shortcut resource is destroyed
    (`hyprctl globalshortcuts` no longer lists `skynet:stop`); the overlay
    clears annotations and rejects annotate while the stop subscription is
    disconnected (fail closed); a replacement service re-registers on the
    control socket and the overlay's stop subscription reconnects and clears
    annotations again.
- **No routine image files:** none were created by the suite.

### Physical-loop benchmark (`scripts/bench-physical`)
> **Update 2026-12-17:** the numbers below come from the dirty Task 6 tree.
> They were re-measured on commit `091941b` (loop p95 56.14 ms, CPU 4.03%,
> 12 fps sampling with 0 errors, all gates pass). That run replaced
> `results/phase0/bench-physical.json`; see `docs/testing.md`. The go/no-go
> decision does not change.

The preserved raw samples belong to the later `091941b` run.

| Metric | p50 | p95 | p99 | n |
|---|---|---|---|---|
| Complete loop (capture -> move/click or type -> verify) | 43.12 ms | 52.85 ms | 54.84 ms | 200 |
| Canvas click loop | 47.59 ms | 52.80 ms | 53.61 ms | 100 |
| Type loop (`a..z` single chars into Notes) | 41.03 ms | 52.86 ms | 55.57 ms | 100 |
| Capture subprocess step (wall, incl. spawn + inspect) | 23.11 ms | 30.67 ms | 33.35 ms | 200 |
| Input subprocess step (wall, incl. spawn + action) | 19.59 ms | 23.14 ms | 25.36 ms | 200 |
| Fixture state verification poll | 0.15 ms | 0.21 ms | 1.33 ms | 200 |

- **Success:** 200/200 iterations verified exact expected state (canvas
  click count increment or Notes append). Minimum 27.64 ms, maximum 59.80 ms;
  no outliers trimmed (nearest-rank percentiles).
- **Unchanged-screen fresh-frame checks:** 5/5 met the 300 ms deadline, all
  advanced `seq`, all had an unchanged checksum. Elapsed p50 18.22 ms,
  p95 22.24 ms. Voluntary context switches were 26–30 per fresh-check process
  (10 involuntary total across the five trials).
- **Unchanged-screen wakeups (12 fps sampling for 10.0 s):** 120 frames,
  actual 11.9999 fps, 0 errors, 120 nonblank frames, 0 deadline misses.
  One capture process made **2173 voluntary** and **11 involuntary** context
  switches (216.61 voluntary/s, 1.10 involuntary/s, 18.11 voluntary
  switches/frame). This is a `rusage(RUSAGE_CHILDREN)` context-switch wakeup
  proxy, not a hardware wakeup count.
- **CPU while sampling at 12 fps:** **3.92% of one core** (0.393 s CPU over
  10.032 s wall: 0.159 s user + 0.234 s system), sampled from
  `/proc/<pid>/stat` at 12 Hz (199 samples). The 10 s sampling run's capture
  latency was p50 23.23 ms / p95 27.61 ms / p99 29.27 ms with the debug
  binary.
- **Gate status:** loop p95 52.85 ms < 250 ms **pass**; CPU 3.92% < 8%
  **pass**; unchanged-screen fresh checks and ≤12 fps cap **pass**. No gates
  blocked.

### Failures and recorded blockers

1. **No physical-input or physical-display provenance.** The nested Hyprland
   fixture supplies output through the host Wayland socket and input through
   SkyNet's own virtual-pointer/virtual-keyboard or independent compositor
   client injection. The benchmark and stop suite are labelled accordingly;
   a physical-hardware run is still required before quoting a claim about
   physical input or physical display latency.
2. **Strict capture <20 ms target is missed under nested host load.** The
   recorded 60 s release capture run in `docs/testing.md` (Task 5) measured
   window p50 17.28 ms / p95 24.57 ms and monitor p50 18.99 ms / p95 19.99 ms
   at ~11.98 fps (719 window and 719 monitor frames, all nonblank). The strict `<20 ms` window
   p95 check therefore recorded a performance blocker. The 40 ms Phase 0
   portal trigger was not crossed, so the portal ScreenCast/PipeWire fallback
   was not triggered; it also cannot run in the disposable private D-Bus
   session (no portal service) and is deferred to the portal task. The debug
   benchmark's 12 fps sampling p95 (27.61 ms) is not directly comparable and
   does not change the loop/CPU gate result.
3. **`SIGKILL` cleanup depends on compositor resource teardown settings.**
   Hyprland 0.57.2 only emits key releases when a virtual keyboard resource is
   destroyed if `input.virtualkeyboard.release_pressed_on_close` is enabled
   (set in the fixture config); pointer destruction releases held buttons.
   Deployments on compositors without equivalent cleanup need the independent
   supervisor to survive the worker and to release input itself; even the
   supervisor remains subject to compositor resource teardown if killed.
4. **Deferred Phase 1 gates.** Full socket-FD lifecycle, delayed-reader leases,
   and full watchdog reconnect are Phase 1 gates, not claimed by this spike.
   The stop service here is a minimal local control socket with SIGKILL
   resource-destruction and replacement/reconnect coverage.

### Original go/no-go (superseded)

**GO for Phase 1.** Native absolute input works on the pinned compositor:
overlay click-through 50/50 and global stop 20/20, interrupt-to-last-event
7.2–7.7 ms (<100 ms), normal-exit and `SIGKILL` cleanup 20/20 each with an
independent supervisor, and the measured complete loop p95 is 52.85 ms
(<250 ms) with 3.92% CPU (<8% of one core) while sampling at 12 fps.

Carried-forward conditions (not Phase 0 stop triggers): strict capture p95
`<20 ms` remains a recorded performance blocker below the 40 ms portal trigger;
re-measure on physical hardware and with a portal-backed option in the portal
task before making a `<20 ms` capture claim. Coordinate accuracy on two 1.25x
monitors from Task 5 remains p95 0.5999 px / max 1.4615 px (threshold ≤2 px).
All overlay/stop/benchmark results above are nested-fixture / independent-client
injection evidence, not physical-input provenance.
