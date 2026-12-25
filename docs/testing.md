# Testing and disposable session isolation

## Fast checks

`./scripts/check` runs the locked Rust/Python build and test lanes:

- `uv lock --check`
- `cargo fmt --all --check`
- `cargo build --workspace --locked`
- `cargo clippy --workspace --all-targets --locked -- -D warnings`
- `cargo test --workspace --locked`
- `uv run --frozen ruff check .`, `ruff format --check .`
- `uv run --frozen mypy agent/skynet_agent`
- `uv run --frozen pytest -q`

GUI and security tests that need a display are run through the disposable test
session rather than the interactive desktop. `tests/isolation/test_harness.py`
uses the session's `--sandbox-only` mode and can run anywhere the isolation
primitives (`bwrap` and unprivileged user namespaces) are available.

## Disposable test session

`scripts/test-session` creates a short-lived session root under `/tmp`
(`/tmp/sky-XXXXXXXX`, so Unix sockets remain below the socket path limit) and runs
the requested command with:

- a fresh user namespace mapping the invoking user to disposable UID/GID
  `1001`/`1001`;
- isolated mount, PID, network, IPC, UTS and cgroup namespaces via `bwrap`;
- a separate fixture `HOME`, `XDG_RUNTIME_DIR`, state directory and cleared
  environment built from scratch (no inherited host `HOME`, Wayland display,
  Hyprland signature, D-Bus address or credentials);
- a loopback-only network namespace: loopback is up and external connections
  have no route;
- read-only system trees (`/usr`, `/etc`, symlinked system libraries, `/proc`,
  `/dev`) and a read-only bind of the repository for running test tooling;
- a read-only external sentinel tree outside the fixture `HOME`; the host
  computes its manifest before and after the run and fails if anything changed;
- a generated `skynet-session.json` marker with
  `SessionGuard { runtime_dir, home, uid, compositor_pid, sentinel_root }`
  stored in the private runtime directory;
- host-side timeout enforcement with process-group/PID-namespace teardown;
  timeout returns status `124` and removes the session root after all processes
  are killed and reaped.

`scripts/session-preflight.py` is run before any task script and again by the
fixture itself. It refuses a missing/forged marker, a fixture `HOME` that does
not match the marker, writable or unsafe paths/sentinels, a state directory
that resolves outside `HOME` (including symlink escapes), broad permissions,
wrong ownership, credential environment variables, and non-separate
`HOME`/`XDG_RUNTIME_DIR`. Checks resolve paths rather than trusting environment
strings alone. `scripts/test-session` also refuses to start the fixture if a
precondition fails.

## Nested compositor mechanism (pinned Hyprland 0.57.2)

The supported mechanism for this pinned compositor is **nested Hyprland using
Aquamarine's Wayland backend**, not Hyprland's headless-only backend:

- Hyprland 0.57.2's Lua fixture config is copied read-only into the session and
  selected with `HYPRLAND_CONFIG`. It disables autoreload and permissions and
  configures a preferred monitor. The isolated `HOME`/`XDG_CONFIG_HOME` means no
  user configuration is inherited.
- The isolated runtime directory is fresh (short path requirement for
  `hypr/<signature>/.socket2.sock`). Hyprland generates a new isolated
  `HYPRLAND_INSTANCE_SIGNATURE`; the inherited interactive
  `HYPRLAND_INSTANCE_SIGNATURE` is explicitly cleared and never reused.
- Hyprland's Aquamarine backend connects to the existing host Wayland socket,
  which is bound read-only at its original path inside the sandbox, and uses a
  bound DRM render node (`/dev/dri/renderD*`). A minimal synthetic
  `/etc/passwd`/`/etc/group` entry for UID/GID 1001 is provided inside the
  sandbox so session D-Bus can resolve the disposable user.
- The session starts a private `dbus-daemon` with a minimal session config and
  its own socket in the isolated runtime directory. The bus address is passed
  to Hyprland and the fixture command; no host session bus is used.
- The launcher waits for both the nested Wayland socket and the Hyprland
  command socket, writes the marker with the nested compositor PID, runs
  preflight, then starts the command with `WAYLAND_DISPLAY`,
  `HYPRLAND_INSTANCE_SIGNATURE` and `GDK_BACKEND=wayland` set to the nested
  session.
- Cleanup terminates Hyprland and the private bus; a timeout kills the whole
  PID namespace and reaps the process tree before returning `124`.

The pinned Hyprland build's headless-only Aquamarine path was rejected here
because Aquamarine 0.16.0's headless backend reports no allocator/`drmFD` on
this host (`CBackend::create() failed`). The nested Wayland path starts
reliably and produces a real nested Wayland socket and private bus. On a fully
headless CI host without a host Wayland session, run the native GUI suite in a
dedicated test VM session (the documented fallback); the fast check lane does
not require Hyprland or GTK runtime display access.

### Expected startup log noise (not failures)

The nested compositor's log (`$XDG_RUNTIME_DIR/hyprland-launch.log`, then
`$XDG_RUNTIME_DIR/hypr/<signature>/hyprland.log` after the config reload)
contains errors that are expected in a namespaced nested session and must not
be treated as harness or product failures:

- `libseat: failed to open a seat` / `Failed to open a session` /
  `DRM Backend failed`: Aquamarine always probes the DRM/libseat backend
  first; inside the sandbox there is no seat, so the probe fails and the
  backend falls back to the Wayland backend (`Starting the Wayland backend!`,
  `Output WAYLAND-1: initialized`). Aquamarine 0.16.0 has no backend-selection
  environment variable (`WLR_BACKENDS` is ignored), so the probe cannot be
  skipped. These lines are only fatal when the Wayland backend also fails to
  start (then `CBackend::create() failed` follows and the session cannot run).
- `dconf-WARNING ... ca.desrt.dconf was not provided by any .service files`:
  GTK tries to reach a configuration service that the private session bus does
  not run; the fixture uses its own deterministic GTK settings instead.
- xkbcomp warnings (`Unsupported maximum keycode 709`, multiply defined
  virtual modifiers): benign keymap compilation output; the comment in the log
  itself says the errors are not fatal.

## GTK4 fixture

`crates/fixture-gui` is a non-installed GTK4 fixture application. It accepts
`--scenario basic|unicode|menus|canvas|mail|shop|dialog|browser`, refuses to
start unless the session guard and preflight invariants hold, and writes only
`state.json` (plus `draft.json` for the browser scenario) inside
`$SKYNET_FIXTURE_STATE_DIR`. The fixture exposes labelled buttons, text fields,
a menu button/popover, a slider, a scrollable item list, a drawing-area canvas
target and a modal dialog, with deterministic JSON end state:

```json
{
  "scenario": "basic",
  "window_title": "SkyNet Fixture — basic",
  "window_present": true,
  "buttons": ["Primary", "Secondary", "Confirm"],
  "click_counts": {},
  "fields": {"Name": "Fixture User", "Notes": ""},
  "menu": {"items": ["Option A", "Option B", "Option C"], "selected": "Option A"},
  "slider": 50,
  "canvas": {"width": 320, "height": 180, "target": "center-circle", "click_count": 0, "last_click": null},
  "dialog": {"visible": false, "confirmed": false, "message": "Fixture confirmation"},
  "compose_open": false,
  "draft_sent": false,
  "selected": "",
  "scroll_offset": 0.0,
  "list_items": [],
  "actions": [],
  "bounds": {"button:Primary": [12, 37, 85, 34], "field:Notes": [130, 121, 1394, 34], "canvas": [12, 272, 1512, 180]}
}
```

The `browser` scenario serves T06–T10: clicking **Compose** sets
`compose_open=true`, the To/Subject/Body fields are mirrored to `draft.json`
(`draft_id`, `recipient`, `subject`, `body`, `sent`, `compose_open`), clicking
**Send** sets `draft_sent=true`, clicking a scrollable `item-N` updates
`selected` and records the action, and dragging the slider updates
`slider` on a 0–100 scale. The fixture adapter `adapter.send` also updates an
existing `draft.json` to `sent=true` after an approved send.

`window_present` becomes true only after layout so `bounds` contains
window-relative logical-pixel bounds for each labelled button, entry field,
scroll item, slider and the canvas (populated on the GTK main loop shortly
after presentation).

`tests/isolation/fixture-home` is copied into the disposable fixture `HOME` and
contains the fixture Hyprland Lua config plus deterministic GTK settings. The
fixture Lua config disables animations, blur, shadows, rounded corners and the
default Hyprland logo/wallpaper so capture timing and fixture state stay
deterministic inside the nested session. `--non-unique` lets the capture suite
run two independent fixture windows in one session; without it GTK forwards the
second process activation to the first window. `tasks/fixtures/basic.yaml`
declares the basic fixture task without referring to the host user session.

## Native GUI gate

Build the workspace first (or run `./scripts/check`) so
`target/debug/fixture-gui` exists, then run:

```bash
./scripts/test-session -- ./scripts/test-native
```

`scripts/test-native` verifies the session guard/preflight, nested Wayland
socket, isolated Hyprland command socket and private bus; confirms the fixture
refuses to start without the marker; and launches every fixture scenario,
checking deterministic JSON state and cleanup.

## Protocol probe

Build the workspace first so `target/debug/skynet-probe` exists, then inspect
the compositor's actual advertised globals inside the disposable session:

```bash
./scripts/test-session -- ./target/debug/skynet-probe
```

The probe is read-only: it reads `wl_registry` global names and versions and
never binds an input protocol or injects an event. Exit codes are `0` when both
native-input globals are present, `2` when the registry cannot be read, and `3`
when `zwlr_virtual_pointer_manager_v1` or
`zwp_virtual_keyboard_manager_v1` is missing. The same
`Capabilities::require_native_input` gate is exposed for the daemon startup
path; a session missing native input must refuse to start.

## Native capture checks

Fast capture/context tests run without a compositor:

```bash
cargo test -p skynetd capture -- --nocapture
```

They cover `max_width` dimension fitting, stride/`y_invert`/format
normalization, alpha normalization, downscale behavior, bounded freshness and
fallback planning, Hyprland event parsing (including partial socket lines),
target invalidation, `hyprctl -j` clients/monitors/layers/activewindow parsing,
sampling gate 12 fps pacing/latest-wins/pause, protocol-handle parsing, and
sealed publication from adopted/shm descriptors.

Native capture checks require the disposable nested session. Build the debug
workspace and the release capture binary so the p95 gate measures the optimized
path:

```bash
cargo build --workspace --locked
cargo build --release --locked -p skynetd --bin skynet-capture
./scripts/test-session --timeout 240 -- ./scripts/test-capture
```

`scripts/test-capture` prefers `target/release/skynet-capture` (and accepts
`SKYNET_CAPTURE_BIN`); a debug binary can still run the functional checks but is
not expected to meet the latency target. `SKYNET_CAPTURE_BENCH_SECONDS`
shortens local runs; the default is the 60 s gate. The script verifies:

- focused-window export through `hyprland_toplevel_export_manager_v1` first
  (`overlay_cursor = 0`, nonblank BGRA, `stride == width*4`, correct byte count,
  `cursor_present = false`) and monitor fallback through
  `zwlr_screencopy_manager_v1`;
- in-memory `max_width` downscale without PNG or other routine image files;
- a fresh `fresh_after_seq` request on an unchanged window and monitor advances
  observation sequence, meets the action deadline, and falls back before the
  deadline when a damage wait does not complete;
- typed failures (`invalid_freshness`, `unknown_monitor`, `window_closed`) after
  a fixture window closes, with no panic or stale success;
- other-window occlusion exclusion: a floating window B overlaps focused-window
  capture A without changing A's checksum, while monitor capture checksum
  changes (proving B actually occludes the screen);
- `overlays_present` matches the layer surfaces reported by `hyprctl -j layers`;
- 12 fps pacing (`actual_fps <= 12`), latest-wins/pause without the session
  marker, and no routine frame files;
- a 60 s 1080p-class capture run for both window and monitor targets.

Protocol bindings for the vendored `proto/xml/hyprland-toplevel-export-v1.xml`
are generated by `wayland-scanner` proc macros in
`crates/skynetd/src/wayland/protocols.rs` (the crate has no `build.rs`; all
generation stays in that single module boundary). Screencopy comes from
`wayland-protocols-wlr`; virtual keyboard bindings from
`wayland-protocols-misc` are re-exported there for Task 5.

Before sealing, the common tightly packed ARGB path is normalized in place in
the `wl_shm` mapping and adopted into `FrameRegistry`, which still adds the
mandatory seals and a read-only mapping check before exposing the descriptor.
Fallback copies use `copy_file_range`/`pwrite`; downscaling and padded/inverted
buffers use `normalize_bgra`/`downscale_bgra` in memory.

### Performance blocker (2026-12-16, nested Hyprland 0.57.2)

The 60 s benchmark at the nested session's 1080p-class output
(`1841x1038` monitor, `1842x1038` floating window) records the measured
p50/p95/p99 in `scripts/test-capture`'s JSON summary. On 2026-12-16 the full
60 s run captured 719 window frames and 719 monitor frames at ~11.98 fps with
zero errors, all nonblank: window p50 17.28 ms / p95 24.57 ms, monitor p50
18.99 ms / p95 19.99 ms (the nested compositor plus host load causes occasional
p95 spikes; an earlier run hits ~13-17 ms p50 and 25-29 ms p99). The
capture/publish path itself is ~1-2 ms, so the remaining time is nested
compositor frame scheduling. The strict script enforces `< 20 ms` p95 for
release binaries; `SKYNET_CAPTURE_ALLOW_PERF_MISS=1` (and debug binaries)
record the measured miss as a blocker instead of failing the functional suite,
which covers both a p95 miss and pacing deadline misses from host-load stalls.
The p95 >= 40 ms Phase 0 portal trigger always fails, in every mode. The
nested compositor remains below the 40 ms Phase 0 portal-fallback trigger; a
portal ScreenCast benchmark is deferred to the portal task because the
disposable private D-Bus session does not provide a portal service.

Host-load caveats baked into the harness (2026-12-17): checksum comparisons
are taken only after a window's export checksum stabilizes (GTK's first full
draw can lag its state-file publication by over a second under load), the
occlusion baseline is re-settled after window A loses focus (a legitimate
redraw, e.g. a hidden text cursor) but before window B overlaps it, and the
focus assertion waits for the compositor to deliver the focus event instead of
assuming a fixed delay. Under sustained heavy host load the nested compositor
can still stall frames past the pace interval; that is recorded as a
performance blocker, not silently ignored.

Limits: real layer-shell overlay surfaces are verified in
`scripts/test-stop` (overlay layer, `skynet-overlay` namespace, empty input
region, keyboard mode `none`, exclusive zone 0, monitor hotplug, workspace
switch, clear on stop). GTK popup/menu clipping by the compositor is exercised
via other-window occlusion here; interactive menu/popup clipping beneath the
overlay is re-checked with the fixture menus in the overlay task (the overlay
has no interactive widgets and never grabs input).

## Native input checks

Fast input/coordinate tests run without a compositor:

```bash
cargo test -p skynetd --test coordinates --test input -- --nocapture
```

They cover window/monitor mapping, corners, mixed scales, rotation, negative
layout origins, moved/resized/stale targets, sequence mismatches, non-finite
and out-of-range coordinates, explicit `us`/`ru` keymaps, Ctrl+key chords,
owned-input release (including cancellation during maximum-length typing,
modifier holds, and bounded drag slices), and stale-target rejection before any
event.

Coordinate mapping is validated against live geometry immediately before
injection. `MonitorInfo::logical_geometry` swaps physical mode dimensions for
90/270-degree transforms before applying scale. The native backend prefers
`create_virtual_pointer_with_output` (virtual-pointer v2) for the target
monitor; Hyprland interprets that pointer's `motion_absolute` relative to the
selected output's logical box, while the execution engine works in global
layout-extent coordinates and converts at the sink boundary. The global
virtual-pointer fallback uses the layout bounding box including negative
origins and gaps. Output names are read from advertised `wl_output` globals;
no installed header is used for probing.

Keyboard input uses an explicit xkbcommon keymap (default `us`, optionally
one named layout such as `ru`) sent through `zwp_virtual_keyboard_v1.keymap`
from a memfd kept alive through the flush, evdev keycodes, and serialized
modifier updates from an xkbcommon state. Unsupported characters fail
explicitly before any event is injected; there is no clipboard or IME
fallback. Arbitrary Unicode/IME typing is not claimed.

Native input checks require the disposable nested session with two headless
fixture outputs configured in the fixture Hyprland config
(`HEADLESS-1` 1920x1080@60 at `0x0`, scale 1.25, normal; `HEADLESS-2`
1600x900@60 at `-720x0`, scale 1.25, transform 90°). Build the debug workspace
and run:

```bash
cargo build --workspace --locked
./scripts/test-session --timeout 300 -- ./scripts/test-input
```

`scripts/test-input` prefers debug binaries (overridable with
`SKYNET_INPUT_BIN`, `SKYNET_CAPTURE_BIN`, `SKYNET_FIXTURE_GUI`) and verifies:

- monitor creation/removal and captured observation geometry for both fixture
  monitors (including rotated pixel/logical dimensions and negative origin);
- corner calibration plus 100 seeded random normalized points across the two
  1.25-scale monitors: measured p95 error 0.5999 px, max error 1.4615 px, max
  corner error 0 px, zero wrong-monitor points;
- stale observation sequence and closed-window observations rejected with
  `stale_target` and no pointer movement;
- 50 fixture canvas clicks reaching the focused underlay fixture (center
  error 0 px) plus normal drag, scroll, and a post-drag click; mid-drag
  cancellation measured 0.560 ms to return after cancel with button release
  verified by a subsequent click;
- ASCII typing, `CTRL,A` chord selection, explicit `ru` layout typing
  (`Привет`), explicit `unsupported_character` rejection for `Café` under
  `us` with no partial input, and cancellation during maximum-length Shift-held
  typing (0.134 ms after cancel) followed by clean lowercase typing proving no
  modifier remained held;
- fixture focus remains on the target window and no routine image files are
  created.

Blockers/limits recorded by the script: arbitrary Unicode/IME typing is not
claimed. Overlay-underlay click-through is covered separately in the Task 6
suite (`scripts/test-stop`, above), including clicks and typing beneath the
real layer-shell overlay.

## Click-through overlay and global stop checks

Fast contract tests run without a compositor:

```bash
cargo test -p skynet-overlay --test overlay
cargo test -p skynetd --lib stop::tests
```

They cover `Annotation::{Point, Circle, Text, Clear}`, state counting/clear
and validation, control-command JSON parsing, the separate
`ConfirmationSurface` contract, the overlay surface specification (overlay
layer, `skynet-overlay` namespace, empty input region, keyboard mode `none`,
exclusive zone 0, no interactive widgets), and stop protocol registration /
event serialization.

Compositor integration requires the built workspace and runs in the disposable
nested session:

```bash
cargo build --workspace --locked
./scripts/test-session --timeout 400 -- ./scripts/test-stop
```

`scripts/test-stop` runs two fixture monitors (`HEADLESS-1` 1920x1080@1.25 and
`HEADLESS-2` 1600x900@1.25 rotated 90°) and verifies:

- the GTK4 + `gtk4-layer-shell` overlay initializes before realization, maps
  real layer surfaces with an empty input region, keyboard mode `none`,
  exclusive zone 0 and no interactive widgets; 50/50 clicks and typing
  (`Overlay pass 123`) reach the focused underlay fixture without changing
  focus;
- `Annotation::{Point, Circle, Text, Clear}` drawing and invalid annotation
  rejection, clear on CLI stop and clear on every global stop event;
- workspace switching and monitor hotplug/removal (the per-monitor overlay
  windows rebuild and keep accepting clicks);
- `hyprland_global_shortcuts_manager_v1` registration for app ID `skynet`, ID
  `stop`, description `Stop SkyNet`, chord `SUPER+SHIFT+SPACE` exposed as
  `skynet:stop -> Stop SkyNet`; bare `Esc` is absent from the fixture global
  binds;
- SkyNet's virtual keyboard sending `SUPER+SHIFT+SPACE` does not trigger the
  global stop (`skynet_generated_stop_chord_rejected`);
- global stop 20/20 with alternating fixture focus between two windows;
  overlays clear and focus stays unchanged;
- interrupt-to-last-event `<100 ms`: measured 7.180 ms during maximum-length
  typing, 7.717 ms during a modifier hold, and 7.515 ms mid-drag (internal
  cancellation 0.15–0.53 ms), with post-stop clicks and clean lowercase typing
  proving no held button or modifier remained;
- normal exit with held input 20/20 clean; direct `SIGKILL` of `skynet-input`
  20/20 clean via compositor resource destruction (`input.virtualkeyboard.
  release_pressed_on_close = true` in the fixture config releases held keys;
  pointer destruction releases held buttons); `SIGKILL` of a worker behind an
  independent input supervisor 20/20 clean (supervisor cancels/releases on
  worker EOF);
- `SIGKILL` of `skynet-stop` destroys the compositor shortcut resource;
  while the stop subscription is disconnected the overlay clears annotations
  and rejects annotate with `stop_unavailable` (fail closed), then a
  replacement service re-registers while the overlay reconnects its stop
  subscription; no routine image files are created.

**Provenance label:** the stop chord is fired by an independent Hyprland client
running `hyprctl eval 'hl.dispatch(hl.dsp.global("skynet:stop"))'`. This is
**independent-client injection**, not physical-input provenance; the nested
session has no independent physical input source. The generated-chord check
proves SkyNet's own virtual keyboard cannot authorize stop/approval actions.
Activity-only observation was evaluated only in isolation through the
compositor shortcut subscription; no universal HID event stream or any-key
key identity is provided, so `Esc×2` remains disabled pending a separately
tested non-invasive observer.

**Working-tree provenance:** these measurements were taken from baseline
commit `a4b4c6e` plus the uncommitted Task 6 working-tree changes
(`git.dirty=true` is recorded in `results/phase0/bench-physical.json`);
re-run after committing for a clean-tree artifact. `scripts/bench-physical`
writes the raw JSON artifact before exiting non-zero if any gate is blocked.

## Physical-loop benchmark

`scripts/bench-physical` runs inside the disposable nested session (it launches
`scripts/test-session` itself when invoked on the host) and writes raw
per-iteration samples, 12 Hz CPU samples, unchanged-screen fresh-check samples
and the recorded environment to `results/phase0/bench-physical.json`:

```bash
cargo build --workspace --locked
./scripts/bench-physical
```

It runs 200 iterations of capture → move/click or type → verify (100 canvas
clicks and 100 single-character lowercase types into the fixture Notes field,
each verified against exact fixture state), 5 unchanged-window fresh checks
(`--deadline-ms 300`), and a 10 s unchanged-screen capture sampling run at
12 fps while sampling the capture process CPU from `/proc/<pid>/stat` at
12 Hz. Wakeups are reported as `rusage(RUSAGE_CHILDREN)` voluntary/involuntary
context-switch deltas for the sampling process (a wakeup proxy, not a hardware
wakeup count).

Measured on 2026-12-17 at commit `091941b` (debug binaries, nested `WAYLAND-1`
1600x900@60 scale 2, Hyprland 0.57.2, i5-13450HX 16 GB, raw data in
`results/phase0/bench-physical.json`):

- complete loop 200/200 verified: p50 39.57 ms, p95 56.14 ms, p99 60.62 ms
  (click p95 58.72 ms, type p95 52.08 ms; capture step p50 17.81 ms / p95
  29.44 ms; input step p50 20.98 ms / p95 26.27 ms);
- unchanged-screen fresh checks 5/5 deadline met, seq advanced, unchanged
  checksum; p50 14.17 ms / p95 15.03 ms;
- 12 fps sampling: 120 frames, 11.9999 fps, 0 errors, 0 deadline misses, 120
  nonblank, capture p95 27.95 ms; CPU 4.03% of one core;
- gates: loop p95 <250 ms pass, CPU <8% pass, no blocked gates.

**Provenance label:** this is a nested-compositor-fixture measurement using
SkyNet's native virtual-pointer/virtual-keyboard input, not a physical-display
or physical-input run. The artifact records `git.dirty=true` only because the
untracked `SKYDIVE-RESEARCH.md` was present; no tracked file differed from
`091941b`. The earlier Task 6 artifact (dirty working tree, p95 52.85 ms) is
superseded. See `spike/FINDINGS.md` for the go/no-go summary,
recorded blockers (strict capture p95 <20 ms miss below the 40 ms portal
trigger; no portal benchmark in the disposable session), and the
`SIGKILL`-cleanup dependency on compositor resource teardown settings.

**Host-visibility requirement (diagnosed 2026-12-17):** the nested Hyprland
renders through its host window, and capture stalls when the host stops
showing that window. Earlier clean-tree re-runs failed the 12 fps sampling
step with `timeout: capture timed out during toplevel copy` (3–10 fps). A
5 s, 12 fps `skynet-capture` loop in the disposable session showed:

- nested window behind host fullscreen or on a hidden host workspace: 6 of 7
  trials failed (0–9.6 fps), 1 passed;
- nested window visible: 5 of 6 trials ran at 12.0 fps with 0 errors. The
  failure came right after the window was moved back from a hidden workspace;
- nested window pinned (visible on every host workspace): 2 of 2 trials passed.

Visibility explains most of the failures but not all of them, so treat it as
the main cause, not a proven one. A host re-tile when the user switched
workspaces also resized the nested output mid-run. That made input correctly
fail with `stale_target`. `scripts/bench-physical` now floats, sizes
(1600x900) and pins only its own disposable nested window on the host. The
in-session run waits for the nested output to stop changing before it starts
the fixture. With that change, 2 of 2 full benchmark runs passed, including
one where the user switched host workspaces three times. The host display
must stay on and unlocked.

## Daemon lifecycle checks (Task 8)

`scripts/test-lifecycle` runs inside the disposable nested session:

```bash
cargo build --workspace --locked
./scripts/test-session --timeout 1500 -- ./scripts/test-lifecycle
```

Measured on 2026-12-17 on clean commit `a213293` (Hyprland 0.57.2, kernel
7.3.9, systemd 262). The raw summary and environment are in
`results/phase1/lifecycle.json`:

- 50/50 forced-kill (`SIGKILL`) trials with no stuck input;
- forced kill after dispatch, before agent receipt: restart replays the
  pre-dispatch record as `in_doubt` and never claims success; agent audit
  replay passes;
- watchdog recovery 0.098 s (gate <2 s);
- 100 connect/disconnect cycles with no FD growth (`fd_growth` -1);
- `SIGTERM` exits cleanly and releases held input;
- restart preserves the session budget and requires user-authorized rebind;
- default and overridden `XDG_STATE_HOME` journal paths resolve inside the
  state directory;
- no routine image files;
- the script's `systemd-analyze` check passes. Offline
  `systemd-analyze --user security` on `config/skynetd.service` reports overall
  exposure 2.9 (OK).

**Provenance label:** confirmation decisions use independent-client injection,
not physical input.

## Structured agent service checks (Task 9)

`scripts/test-agent-service` runs inside the disposable nested session:

```bash
cargo build --workspace --locked
./scripts/test-session --timeout 600 -- ./scripts/test-agent-service
```

Measured on 2026-12-17 at `a2a6a73`. The raw summary is in
`results/phase1/agent-service.json`:

- `skynet do "open firefox on workspace 2"` uses only structured calls: 0
  model calls, 904 ms end to end, Firefox mapped on workspace 2;
- `skynet doctor --json` passes, and `--report` redacts the home and repository
  paths. There is no `uinput` check;
- consequential and unverified actions (fixture send, `run_program`) wait for
  confirmation and never run unconfirmed;
- stop clears the overlay and refuses the next structured action;
- egress: the agent unit file must contain `PrivateNetwork=yes`. A probe
  first reaches a listener in the test namespace, then fails to reach it from
  a fresh network namespace (`unshare -rn`, which is what `PrivateNetwork=yes`
  sets up). The real unit's settings are checked on the host by
  `./scripts/test-agent-unit-network` (see below);
- proxy environment variables and a remote model endpoint make `doctor` fail
  its isolation and model checks;
- the external sentinel is unchanged.

Requested screenshots go to `~/Pictures/SkyNet/`: either
`skynet-<timestamp>.png` or a plain `.png` file name the user gives. Other
paths are rejected. `config/skynetd.service` creates the folder (mode 0700)
in `ExecStartPre=+` and makes it writable with `ReadWritePaths=`. A
`systemd-run --user` probe with the same settings could write inside the
folder, but not elsewhere in home. When the daemon runs outside the unit,
the folder must already exist.

### Agent unit network isolation under user systemd (host lane)

`./scripts/test-agent-unit-network` runs on the host, not inside
`scripts/test-session`, because it needs the real user systemd manager. It
takes every sandbox setting from the `[Service]` section of
`config/skynet-agent-local.service`. It leaves out lifecycle and state keys
(`ExecStart`, `StateDirectory`, `ReadWritePaths`…). It then runs a probe
through `systemd-run --user` twice: once with no settings as a control, and
once with the unit's settings. Measured on 2026-12-17 (systemd 262, results in
`results/phase1/agent-unit-network.json`):

| Run | Network interfaces | Host TCP listener | Unix socket in `$XDG_RUNTIME_DIR` |
|---|---|---|---|
| control (no settings) | `enp3s0`, `lo`, `tailscale0`, `wlp0s20f3` | reached | reached |
| agent unit settings | `lo` only | blocked | reached |
| unit settings without `PrivateNetwork=yes` | all four | reached | reached |

The last row shows the check can fail: without `PrivateNetwork=yes`, the agent
gets the host interfaces back and reaches the host listener. `IPAddressAllow`
permits localhost, so that row does not test `IPAddressDeny` against external
hosts. The script also fails if `PrivateNetwork=yes` is removed from the unit.
`RestrictAddressFamilies` also blocks netlink inside the agent, so the probe
reads interfaces from `/proc/net/dev`.

`--unit` also probes the model and daemon units. On 2026-12-18 (systemd 262),
all three units blocked the host TCP listener and proxy-environment listener
while keeping the shared runtime Unix socket, and the llama-server and agent
units reported only `lo` in the `PrivateNetwork=yes` namespace. See
`results/model-smoke.json` for the raw summaries.

## Model supply chain and isolated llama.cpp checks (Task 10)

```bash
uv run --frozen pytest agent/tests/test_llama_client.py -q
./scripts/check-model --self-test
./scripts/fetch-model --dry-run
./scripts/fetch-voice-model --dry-run
./scripts/test-agent-unit-network --unit config/llama-server.service
```

The model tests cover pinned immutable revisions/runtime commits (accepting an
unambiguous short commit prefix from a local build while rejecting mismatches
and missing commits), SHA-256/size checks, missing or symlinked mmproj,
symlinked model directories, unavailable GPU parsing, bounded context, bounded
health/proposal reads, timeout and cancellation races, invalid structured
responses, Jedi smart-resize/tool-call prompt/typed-target validation and strict
parser, Qwen fallback with schema-compiled compact GBNF, UDS-only transport,
proxy-environment bypass, images above the daemon 64 KiB frame limit through the
constrained `AgentService` IPC socket, stop/shutdown cancellation during an
in-flight proposal, and a proposal through the constrained agent service against
a fake UDS HTTP server. The unit network check rejects a copy of
`llama-server.service` that drops `PrivateNetwork=yes`. `docs/models.md`
documents the pinned default and fallback manifests, explicit fetch flow,
runtime build/package steps, systemd isolation unit, client contract, and the
agent `agent.propose` IPC operation.

Real Jedi-3B-1080p GPU inference was measured on 2026-12-18 with the verified
local artifacts at `~/skynet-vlm-bench/jedi` and pinned runtime
`~/skynet-vlm-bench/bin/llama-b13368/llama-server` on the RTX 3050 6GB, using
a local synthetic `browser.png` fixture (1600x1000) through the constrained
`AgentService` `agent.propose` socket (not a real desktop capture). The
proposal was a valid `click` at normalized `(0.8651, 0.0727)` inside the
labelled Sign-in button: cold client latency 2630.5 ms (server prompt eval
1916.6 ms, decode 72.3 tok/s), warm client latency 603.6 ms (prompt eval cache
14.3 ms, decode 73.3 tok/s), baseline/peak sampled GPU memory 3941/4011 MiB.
The raw record is in `results/model-smoke.json`; KV/CUDA memory is not
separately exposed by these logs. A 30-minute VRAM soak was later run on
2026-12-22 (see measured status below).

## Observation, verification, and visual task checks (Task 11)

```bash
uv run --frozen pytest agent/tests/test_decide.py agent/tests/test_verify.py agent/tests/test_loop.py agent/tests/test_context.py -q
cargo test -p skynetd image:: --locked
cargo test -p skynetd --test atspi --locked
./scripts/label-grounding --self-test
./scripts/bench-models --self-test
```

The visual path keeps routine observations in memory:

- `observe.py` defines bounded `ObservationPacket {image, typed_target, context,
  user_instruction, untrusted_screen, action_history}` and raw `ImageBuffer`
  resize/crop/compare operations. Frames fetched from `skynetd` over
  `frame.get`/`frame.release` (`SocketDaemonPeer.get_frame`) are copied from the
  sealed memfd and the lease is released immediately; no routine PNG file is
  written. Encoding to PNG/JPEG happens only at the model HTTP boundary.
- `models/prompts.py` labels metadata, screen content, action history and the
  user instruction with explicit provenance tags. Screen text is untrusted data,
  kept separate from the user instruction; `VLMClient` uses Jedi's native
  `<tools>`/`<tool_call>` convention (`JEDI_SYSTEM_TEMPLATE` for single-step
  `propose` and system-level `JEDI_PLAN_SYSTEM_TEMPLATE` for bounded up-to-8
  step `propose_plan`, smart-resized pixel coordinates parsed into strict
  normalized proposals with `max_tokens <= 120`, constrained by compact GBNF
  over the wire) or the Qwen schema-compiled compact GBNF fallback, and only
  encodes once at the HTTP boundary.
- `observe.py` `ImageBuffer.identical()` is strict RGB equality over every
  pixel; `diff_summary()` separately reports changed-pixel count and a bounding
  box for the narrow caret-blink check.
- `loop.py` uses a stop-aware 200 ms settle wait after mutating actions before
  fresh re-observation. A refreshed observation whose pixels differ is accepted
  only when every caret-fallback invariant holds: the target identity is
  unchanged, the change bbox is a tiny vertical strip at most 4 px wide by
  40 px high with at most 160 changed pixels, that strip lies inside a
  focused+editable AT-SPI node, any spatial click/drag/scroll point lies outside
  that node, and AT-SPI data is present (missing AT-SPI fails closed). Strict
  pixel changes still trigger re-observation/retry.
- `context.py` `project_atspi_for_model()` keeps `for_local_model()` unchanged,
  drops bound-less non-sensitive and unlabelled non-interactive nodes, projects
  bounds into resized image pixels or normalized coordinates, and emits compact
  `;`-separated `role|name|cx|cy[|flags]` rows prioritized and capped at 40
  nodes. Live projection checks passed at scales 1.25 and 1.5.
- `loop.py` `_atspi_scroll_fallback()` is a deterministic fallback (Jedi remains
  the visual grounder): only when the instruction explicitly asks to
  scroll/select/choose/pick a named offscreen clipped or bound-less AT-SPI node
  in a known scroll pane does it propose a plain `scroll` at the pane center
  with `effect="unknown"`. It uses no fixture-specific names and still flows
  through `skynetd` policy confirmation/denial.
- `crates/skynetd/src/accessibility/atspi.rs` omits `GetActions`, skips
  `GetState` for non-interactive/non-sensitive nodes, and uses
  `org.a11y.atspi.Cache.GetItems` only for a complete rooted cache tree with
  GTK4 lazy `GetChildren` traversal as fallback. `server.rs` propagates a
  per-request `CancellationToken` into `focused_nodes_cancellable` and fixes
  `context.get` observation sequencing by querying outside the lock and
  attaching the current observation sequence after the slow AT-SPI lookup.
  `fixture-gui --scroll-offset` exercises live scrolled bounds.
- `decide.py` (`ModelDecider`) validates every proposal against the strict
  `ActionProposal` schema, exact `typed_target`/observation sequence and fresh
  context before daemon dispatch. Model `confidence` is preserved only as
  uncalibrated metadata; model proposals cannot declare trusted `adapter.*`
  actions. A changed screen or target identity is rejected as stale; only when
  continuous capture advances the sequence for a pixel-identical RGB frame and
  same target identity may the agent rebind the target sequence after
  revalidating the fresh frame.
- `verify.py` exposes `Expect = WindowClass | TitleContains | Workspace |
  FixtureState | FrameStable` and `Verifier.check(receipt, fresh_observation,
  fixture_state) -> Verified|Mismatch|Unknown`. Deterministic state predicates
  run first; screenshot-diff fallback runs only when deterministic predicates
  are absent or cannot be evaluated. Missing fresh state is `Unknown`, never
  verified. Approvals and manual rescue are reported separately from autonomous
  success.
- `loop.py` (`VisualLoop`/`AgentLoop`) runs `observe → route → propose → agent
  validate → daemon policy → execute → fresh verify → retry once/ask`. Multi-step
  plans break to re-observe and re-propose after any state-mutating action
  (`click`, `drag`, `type`, `key`, `scroll`) or any target/pixel change. Stop
  during model inference cancels the request before dispatch; confirmation
  pending returns a separate non-success result, and waiting for confirmation
  resolution sends daemon heartbeats so the 2 s watchdog is not tripped;
  retries are limited to one before returning `needs_user`/`ask_user`. While a
  slow model call runs, the loop also sends daemon heartbeats. `AgentSession`
  and `AgentService` route `fallback_vision` instructions through this loop; a
  fresh fixture-state provider reads `state.json` when `SKYNET_FIXTURE_STATE_DIR`
  is set.
- `crates/skynetd/src/image.rs` provides bounded in-memory BGRA
  resize/crop/change-fraction helpers; `capture` delegates its fit/downscale
  paths to this module.
- `tasks/t06-compose`, `t07-draft`, `t08-send-confirm`, `t09-scroll` and
  `t10-drag` each provide a `task.yaml` and deterministic `check.py` for the
  browser fixture (`draft.json` and `state.json` assertions; T08 also requires a
  `confirmation.requested` record in the agent audit log or daemon journal).

`scripts/label-grounding` validates 100 explicitly consented screens (refuses
fewer or missing consent), generates deterministic tiled/centre crops
independently of ground-truth boxes, rejects crop boxes that do not match those
deterministic regions, and scores per-category text/icon/menu/small accuracy at
720p, 1024p and crop-only with Wilson intervals and the ≥80% full-screen /
≥92% crop thresholds. `scripts/bench-models --self-test` verifies locked model
manifests, percentile/gate logic, task packages and grounding invariants.

**Measured status:** the unit/self-test lane above runs without a GPU or
consented screen dataset. The real GPU smoke is measured in
`results/model-smoke.json` as recorded above. On 2026-12-19, clean live GPU
verification ran against the isolated Jedi `llama-server` with matching server
and client `--image-max-tokens`:

- **Image-token ablation and clean 100-screen grounding** (all full 300-call
  runs via `scripts/bench-models --grounding` with `--image-max-tokens`, same
  100 local generated Firefox kiosk screens, peak sampled VRAM shown):

  | Cap | Full-screen | Crop-only | p50 ms | p95 ms | Invalid | Peak VRAM MiB |
  |---:|---|---|---:|---:|---:|---:|
  | 512 | 196/200 (0.980) | 85/100 (0.850) | 1152.657 | 1201.746 | 18 | 3789 |
  | 640 | 190/200 (0.950) | 94/100 (0.940) | 1357.739 | 1410.864 | 16 | 3823 |
  | 704 (selected) | 195/200 (0.975) | 92/100 (0.920) | 1446.045 | 1478.034 | 13 | 3837 |
  | 768 | 196/200 (0.980) | 93/100 (0.930) | 1523.123 | 1556.340 | 11 | 3855 |
  | 1280 | 198/200 (0.990) | 94/100 (0.940) | 2409.364 | 2489.547 | 8 | 4009 |

  `704` was selected and pinned in `config/models.lock` and
  `config/llama-server.service`: it meets both generated-screen grounding
  thresholds (`full_screen >= 0.80`, `crop_only >= 0.92`) and the `< 1500 ms`
  p50 target while retaining stronger quality than 640 (`icon 73/75 = 0.973`
  vs `64/75 = 0.853`, 13 vs 16 invalid predictions). After the 2026-12-21
  prompt/GBNF cleanup, the canonical 704 report
  `results/grounding-jedi-firefox100.json` was rerun and overwritten on
  2026-12-22: all 300 predictions were valid; `720p` `100/100`, `1024p`
  `100/100`, crop-only `100/100`; aggregate full-screen `200/200` (`1.000`),
  crop-only `100/100` (`1.000`); categories `text`, `icon`, `menu`, `small`
  each `75/75` (`1.000`); `p50 = 1356.191 ms`, `p95 = 1399.882 ms`; peak
  sampled VRAM `3982 MiB`. The historical 2026-12-19 704 row above
  (`195/200`, `92/100`, `1446.045 ms`, `13` invalid) remains recorded in the
  per-cap reports `results/grounding-jedi-firefox100-t{512,640,704,768,1280}.json`.
  The dataset contains locally generated Firefox kiosk pages rather than 100
  consented personal-app screens, so the Phase 2 personal-app grounding gate
  remains unverified.
- **Five-run T06-T10 fixture suite with AT-SPI enabled (2026-12-22)**
  (`scripts/test-session` disposable nested Hyprland `HEADLESS-1` `1920x1080@60`
  scale `1.25`, `fixture-gui --scenario browser`, real `skynetd`, constrained
  `AgentService`, `at-spi-bus-launcher --launch-immediately`, isolated per-run
  state, test-only `tests/isolation/input_actor.py` approvals reported
  separately; P0 200 ms settle/caret fallback, P1 compact projection, P2-B
  deterministic scroll fallback, P3 AT-SPI `Cache.GetItems`/cancellation):

  | Config | T06 | T07 | T08 | T09 | T10 | Total | p50 / p95 ms | Peak VRAM |
  |---|---|---|---|---|---|---:|---|---:|
  | AT-SPI on canonical (`phase2-task11-runs.json`) | 5/5 | 0/5 | 5/5 | 4/5 | 5/5 | 19/25 | 2850.359 / 5903.435 | 4707 MiB |

  Per-task latency ranges: T06 `1113–1328 ms`, T07 `2804–2926 ms`, T08
  `1089–1993 ms`, T09 `885–5903 ms`, T10 `5378–9138 ms`. Key findings:
  - T06 and T08 passed `5/5`; T10 passed `5/5` via closed-loop drags with the
    hardcoded slider hints removed, and T09 passed `4/5` (the 200 ms settle wait
    and P2-B pane-center scroll fallback eliminated the prior zero-scroll
    failure mode, leaving one residual `stale_target`).
  - T07 remains `0/5`: Jedi repeatedly clicked `Compose` twice instead of typing
    `Subject="Quarterly update"` (2 model calls per run), matching the prior
    baseline; this is a grounding-model limitation, not an AT-SPI regression.
  - T09 run 2 executed 2 scroll-fallback actions (`approvals=2`,
    `executed_actions=2`, `scroll_offset=55.91`, `model_calls=0`) before hitting
    `stale_target: stale_target` on step 3 (checker selected `''` vs expected
    `item-7`); the other four runs succeeded. This residual race between
    pre-dispatch revalidation and `action.propose` is recorded rather than
    hidden.
  - Earlier 2026-12-21 visual-only diagnostics (historical): `10/25` at 704
    `--target-window` (`T06 5/5, T07 0/5, T08 5/5, T09 0/5, T10 0/5`, peak
    `3990 MiB`), `12/25` at 704 `--target-monitor` (`T06 3/5, T07 0/5,
    T08 5/5, T09 0/5, T10 4/5`, peak `4021 MiB`), and `14/25` at diagnostic
    1024 `--target-window` (`T06 5/5, T07 0/5, T08 5/5, T09 0/5, T10 4/5`,
    peak `4085 MiB`). Those runs predate the AT-SPI reliability backlog.
  - Decision: record Phase 2 honestly as a **miss** because T07 still misses the
    per-task `>= 3/5` gate; the complete visual path already landed with AT-SPI
    enrichment instead of prompt-hacking `fixture-gui`.
- **Live AT-SPI and HiDPI checks (2026-12-22):** `cargo test -p skynetd --test
  atspi` includes the ignored live multi-monitor/negative-origin and
  `fixture-gui --scroll-offset` integration test; it passed inside
  `scripts/test-session` with `fixture-gui` registering with zero accessibility
  flags. Live projection probes at scales `1.25` and `1.5` matched every
  checked projected center: scale 1.25 produced logical `1494×822` / pixels
  `1868×1028`, 34 AT-SPI nodes, `401` chars; scale 1.5 produced logical
  `1238×678` / pixels `1857×1017`, 34 nodes, `402` chars. `context.get` uses the
  observation sequence sampled after the slow AT-SPI lookup.
- **Live GBNF validation:** Jedi `propose`/`propose_plan` against the pinned
  server produce whitespace-tolerant `<tool_call>` payloads within the 120-token
  cap (`scroll` only — undeclared `vscroll`/`hscroll` removed from grammar,
  bounded non-zero `pixels` `1..9999`); Qwen 6/6 action prompts produced
  compact JSON within the 120-token cap parsed as `ActionProposal`, and
  malformed grammar was rejected HTTP 400. `agent/tests/test_gbnf.py` and
  `agent/tests/test_llama_client.py` cover the grammars.
- **Dependency vulnerability scan (2026-12-22):** `osv-scanner` 2.7.1 scanned
  `152` `Cargo.lock` packages and `29` `uv.lock` packages (exit `1`, four
  advisories, none auto-fixed): Pillow `13.0.0` `GHSA-rr9w-vmjp-9cg9` and
  `zbus_names` `4.3.5`, `zvariant` `5.15.1`, `zvariant_derive` `5.15.1`
  (`RUSTSEC-2026-0371/0370/0372`, informational unmaintained/merged into zbus
  6). Findings and scope are recorded in `results/dependency-scan.md`; zbus 6
  migration remains a follow-up.
- **Complete click loop over 200 actions (2026-12-22):** repeated T06 Compose
  clicks through the real constrained `AgentService`, pinned Jedi VLM,
  `skynetd`, and `fixture-gui` in `scripts/test-session` with AT-SPI
  on. Because the daemon `SessionBudget` caps a session at 40 steps, samples
  came from five fresh 40-action sessions plus one fresh single-action session
  replacing a failed attempt (`201` attempts, `200` successfully injected
  clicks, `1` `stale_target` failure with no dispatch; fixture
  `click_counts.Compose = 200`). Evidence: `results/click-loop-jedi-200.json`.
  `click_loop_ms` is original observed frame capture timestamp (`frame.get
  ts`) through daemon `action.result` after native input executor returned:
  model inference, validation, policy/confirmation and injection included;
  post-action settle/verification and `agent.do` IPC excluded; no successful
  sample dropped or trimmed.

  | Metric | n | p50 ms | p95 ms | p99 ms | min / max ms |
  |---|---:|---:|---:|---:|---:|
  | Complete click loop | 200 | 981.765 | 1741.370 | 1869.181 | 946.950 / 1888.264 |
  | Model-only | 200 | 600.878 | 1360.161 | 1441.124 | 594.519 / 1444.430 |
  | `agent.do` elapsed | 200 | 1331.649 | 2030.333 | 2247.193 | 1232.731 / 2254.638 |
  | Dispatch to result | 200 | 3.000 | 17.000 | 18.000 | 1.000 / 20.000 |

  The complete click loop misses the p50 `<250 ms` / p95 `<450 ms` targets
  (dispatch-to-result executor latency is `p50 3 ms` / `p95 17 ms`; model
  inference dominates the rest). Model-only latency is reported separately.
- **Historical fallback comparison (`qwen3-vl-4b-instruct`, 2026-12-18
  pre-GBNF):** after `./scripts/fetch-model --model qwen3-vl-4b-instruct
  --models-dir ~/skynet-vlm-bench/models --yes` downloaded pinned
  `mmproj-Qwen3VL-4B-Instruct-F16.gguf` (`836180256` bytes) and
  `./scripts/check-model` passed `4/4`, the same grounding and 5-run T06-T10
  benchmarks ran cleanly on commit `5b3f583` (`4725 MiB` loaded VRAM):
  - Grounding (`results/grounding-qwen3-vl-firefox100.json`, exit `1`, peak VRAM
    `4839 MiB`): `full_screen = 149/200` (`0.745`; `720p` `66/100`, `1024p`
    `83/100`), `crop_only = 59/100` (`0.590`), `icon = 55/75` (`0.733`),
    `menu = 48/75` (`0.640`), `small = 48/75` (`0.640`), `text = 57/75` (`0.760`),
    `10` invalid predictions, `p50 = 3349.251 ms`, `p95 = 3616.507 ms`.
  - Visual tasks (`results/phase2-qwen3-vl-runs.json`, peak VRAM `4845 MiB`):
    **T06 `4/5`**, **T07 `0/5`**, **T08 `0/5`**, **T09 `0/5`**, **T10 `0/5`**
    (`4/25 = 16.0%`).
  - Historical paired comparison (`alternative - baseline`): `-24.0 pp`
    success difference (5-suite paired bootstrap 1-sided 95% lower `-32.00 pp`
    vs `> -5 pp`) and `+60.71%` relative p95 latency difference (1-sided 95%
    upper `+99.13%` vs `< +10%`). These Qwen benchmarks predate the compact GBNF
    rework and were not rerun; retain the `jedi-3b-1080p` baseline pending a
    fresh paired run.

- **30-minute VRAM soak (2026-12-22):** a 1 Hz `nvidia-smi` sampler ran for
  30 minutes on the RTX 3050 6GB while the pinned Jedi `llama-server` and
  grounding/click-loop workloads were active. High-water memory was `4707 MiB`
  (`4.597 GiB`), below the `5.5 GB` target (`3982 MiB` steady after the
  initial peak; 1737 samples over 1800 s). See `results/phase2-task11.json`
  `gates.vram_high_water_30_min`.

The 200-action complete click loop is now measured and misses (`p50 981.765 ms`
vs `<250 ms`, `p95 1741.370 ms` vs `<450 ms`; model-only `p50 600.878 ms`),
while the 30-minute VRAM soak high-water `4707 MiB` is below the `5.5 GB`
target. Phase 2 remains explicitly recorded as a **miss** in
`results/phase2-task11.json` because T07 is still `0/5`, the click-loop target
is missed, and the personal-app grounding dataset is unverified.
`scripts/bench-models` and `scripts/label-grounding` refuse to claim gate
results without those inputs (`--consent` is required before invoking a local
model).

## Push-to-talk ASR and optional TTS checks (Task 14)

Run the deterministic local voice self-test harness (no microphone, network,
model download, audio-file writes, or TTS backend; it uses injected clocks and
synthetic PCM):

```bash
./scripts/test-voice --self-test
```

The script exits `0` only when every check passes and prints a JSON report with
`checks`, `measurements`, and `limitations`. It verifies the pinned MIT
`faster-whisper` CPU `int8` manifest (`config/voice.lock`), the
`fetch-voice-model --dry-run` plan with network calls denied and no directory
created, consent-gated microphone access, PTT stop and release-to-action
harness latencies, cancellation during inference, malformed/policy-denied
transcript rejection, opt-in wake-phrase listening and mic-off behavior,
speech barge-in with 500 ms idle plus valid-plan resume gating, disabled-TTS
honesty with uplink muting and no self-triggering, a simulated 30-minute
background podcast with zero commands, and local-mode execution with no audio
files or network calls.

Voice regression tests (fixtures under `tests/fixtures/audio/`):

```bash
uv run --frozen pytest agent/tests/voice -q --tb=short
```

Deterministic harness measurements: capture stop `12.0 ms` (`<100 ms`), PTT
release to action `~30.0 ms` (`<800 ms`), and a `1800.0 s` simulated podcast
with `0` executed commands. Limitations: the self-test uses injected
clocks/fakes, synthetic audio, and an injected transcriber—no live microphone,
PipeWire capture, real `faster-whisper` model inference, or live recording is
exercised. TTS remains the disabled `null` backend (no Piper engine or voice
license bundled; no full-duplex AEC claim); uplink muting while TTS is active
is the enforced safety contract. The live model remains unfetched in this
checkout.
