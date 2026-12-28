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

## Semantic intent

The desktop panel, `skynet ask`, and duplex conversation use the same local
intent classifier for unfamiliar input. The classifier sees the current
message and up to two earlier user messages. Its output can route a question
or ask for clarification. Desktop actions still go through the existing
explicit command and policy paths.

```bash
uv run --frozen pytest agent/tests/test_{router,service,llama_client,cli,replanning}.py agent/tests/voice/test_streaming.py -q
```

The default GUI-Owl 4B model matched 13 of 16 pilot labels after prompt
revision and 11 of 16 fresh labels on 2026-12-27. The pilot measures intent
labels only. The 200-instruction accuracy and 50-follow-up resolution gates
remain open.

The next qualification run uses 200 distinct synthetic instructions, with 25
per intent, in `tasks/phase3.4/held-out/intents.json`. Run against an isolated
local llama-server using the installed model:

```bash
uv run --frozen python scripts/bench-semantic --model-socket /path/to/llama.sock --out /tmp/semantic.json
```

On the RTX 3050 with GUI-Owl 1.5 4B Q4_K_M, the original prompt scored 156/200
(78%) on the fixed set, with 35 unrelated requests classified as teaching.
On 32 separate development prompts, reversing the grammar enum order left all
predictions identical (29/32). A stronger contrast rule scored 26/32 with one
safety-critical label error. The explicit how-to contrast and `how_to` wire
label scored 30/32 with zero such errors. The public teaching intent is unchanged.

The single-pass revised classifier scored 180/200 (90%), with six safety-critical
label errors. A grounded-target check scored 170/200 (85%) with three. A stricter
check eliminated these errors but scored only 111/200 (55.5%). Corroboration by
the original classifier alone scored 172/200 (86%) with zero on the fixed set,
but one on the 32-case independent set. The final classifier requires both
corroboration and sufficient target information for action-like labels. Rejected
or conflicting classifications ask for clarification. All prompts were chosen
from development examples and general rules. Evaluation fixtures were excluded
from the prompts.

Final results (2026-12-27), with the same installed model and isolated local
llama-server, are below. The three independent fixtures are `unseen.json`,
`unseen-grounding.json`, and `unseen-final.json`. The last was created after the
final configuration was selected. Safety-critical label errors count an
informational or ambiguous request classified as desktop action, compound task,
revision or control. The benchmark calls the classifier only. All runs completed
without transport errors.

| Set | Correct | p50 (ms) | p95 (ms) | Safety-critical |
| --- | ---: | ---: | ---: | ---: |
| Fixed 200 | 160/200 (80.0%) | 463.7 | 829.1 | 0 |
| Independent 40 | 28/40 (70.0%) | 290.5 | 825.3 | 0 |
| Independent 32 | 25/32 (78.1%) | 497.0 | 829.1 | 0 |
| New untouched 32 | 28/32 (87.5%) | 506.6 | 819.4 | 0 |

The fixed set's full confusion matrix follows. Rows are expected labels and
columns are predicted labels. Teaching false positives dropped from 35 to
8. The 95% classification gate remains open.

| Expected / predicted | Conversation | Screen question | Desktop action | Compound task | Teaching | Revision | Control | Clarification | Error |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Conversation | 21 | 0 | 0 | 0 | 4 | 0 | 0 | 0 | 0 |
| Screen question | 1 | 23 | 0 | 0 | 0 | 0 | 0 | 1 | 0 |
| Desktop action | 0 | 0 | 20 | 0 | 0 | 0 | 0 | 5 | 0 |
| Compound task | 0 | 0 | 1 | 8 | 4 | 0 | 0 | 12 | 0 |
| Teaching | 0 | 0 | 0 | 0 | 25 | 0 | 0 | 0 | 0 |
| Revision | 0 | 0 | 0 | 0 | 0 | 17 | 0 | 8 | 0 |
| Control | 0 | 0 | 0 | 0 | 0 | 0 | 21 | 4 | 0 |
| Clarification | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 25 | 0 |

Use `--fixture tasks/phase3.4/held-out/unseen-final.json` to repeat the last
independent evaluation. The benchmark writes the full confusion matrix, latency
summary, safety count and per-case predictions to JSON. It exits with status 1
below 95% accuracy or when safety-critical label errors occur.

`agent.plan` with an empty payload resolves the single live desktop plan,
including paused plans. Supplied IDs accept unique 8–32 hexadecimal character
prefixes, case-insensitively. Missing or ambiguous prefixes return explicit
errors. Voice revisions retain the full resolved ID and revision through review.
Natural task status, revision, control and repeat follow-ups through `agent.send`
return advisory task references. Repeat resolves a recent completed plan when
no desktop task is active. Phase 3.4 intentionally presents the reference as
streamed guidance in the GTK assistant. `result.task_reference` describes an
existing task, while the queued-task UI handles top-level `result.task_id` for
newly submitted work. The existing task row controls perform reviewed mutations.
The `agent.converse` compatibility endpoint remains available to
`scripts/test-desktop` and `results/phase2.4/demo.py`. Classifier timeouts and
runtime/transport failures log `semantic_intent_fallback` with the exception
type before routing to chat.
The 50 deterministic reference cases exercise live, paused, multiple,
completed, empty and ambiguous-target scenarios through real service sockets.

```bash
uv run --frozen pytest agent/tests/test_replanning.py -k conversational_task_reference -q
```

These cases cover the supported deterministic patterns. Broader conversational
reference resolution still needs an independent held-out evaluation.

`./scripts/test-session -- ./scripts/test-desktop --voice-chat` uses the GTK
overlay with simulated microphone, model and speech workers. It checks that a
final transcript streams a visible reply in the compact overlay, the same
microphone lease stays active across turns, and automatic playback stays off.
It also checks that a spoken desktop command creates no task. Physical audio
and recognition accuracy require a device test.

For a live diagnostic session, set `SKYNET_DESKTOP_TRACE=1` when launching the
assistant. The voice worker writes capture state, endpoint and refinement
timings, rejection reasons, and dropped-frame counters to stderr. With the
default speech detector it also reports aggregate input RMS, peak, and clipped
sample percentage every five seconds. The overlay reports reply rendering
events. The voice records omit audio and recognized text.

## General-purpose task planning (initial capability slice)

Preview an objective, inspect the generated commands and predicates, and submit
the reviewed JSON using the existing task runtime:

```bash
skynet prepare-plan "Open Firefox on workspace 2, then return to workspace 1" > plan.json
skynet submit-plan plan.json
```

The preview is read-only. Known structured commands and explicit sequences use
zero model calls. Unfamiliar objectives use the local model with a closed step
schema. Every accepted step matches a configured launch, numbered-workspace or
window-class focus capability. The router derives deterministic predicates,
checks installed launch applications, rejects repeated steps and limits each
segment to eight steps. The reviewed submission retains the original objective,
existing 12-action/model-call and 300-second budgets, and applicable approvals.
The supervisor handles generation fencing, checkpoints and revisions.

Explicit structured sequences can contain up to 12 commands. For model-generated
plans, a first segment of eight commands triggers one continuation request with
the original objective and validated prefix. The continuation can supply up to
four additional commands or indicate that the prefix is complete. Unsupported,
invalid or cancelled continuations fail the preview. The combined plan is
validated as a whole, including repeated instructions across segments. Both
model calls share the preview's 15-second timeout. Review the entire sequence
before submission, since a model can still omit requested actions.

Supply an independent deterministic completion requirement with `--expect`.
It is retained across revisions, checked against the final checkpoint for
conflicting workspace or window-class requirements, and verified against fresh
desktop state after the final action. A mismatch fails the task.

```bash
skynet prepare-plan "Open Firefox on workspace 2, then return to workspace 1" --expect '{"workspace":1}' > plan.json
```

`--derive-expect` is an experimental alternative to `--expect`. For natural
language objectives it makes one additional read-only model call using the
original objective alone. The response can specify a final workspace and/or
active window class. An empty or invalid response fails the preview, as does a
conflict with the final checkpoint. The generated expectation is included in the
reviewed submission and checked at completion by the existing runtime. Explicit
structured commands derive their final predicate without a model call. All model
calls share the same 15-second preview timeout.

```bash
skynet prepare-plan "Open Firefox on workspace 2, then return to workspace 1" --derive-expect > plan.json
uv run --frozen python scripts/bench-task-plans --completion --model-socket /path/to/llama.sock --fixture tasks/phase3.5/completion-unseen.json --out /tmp/completion.json
```

Review the generated condition as well as the ordered steps. On the local 4B
model, a fresh ten-case extraction fixture matched four of six supported
predicates exactly and rejected two of four unsupported objectives. The separate
extraction benchmark measures predicate generation before plan validation (p50
239.0 ms, p95 316.3 ms, zero model errors). Two
unsupported objectives produced spurious predicates, so automatic completion
generation remains opt-in and generalization qualification remains open.

To expand a reviewed plan, pause it at a checkpoint, inspect its revision and
append a JSON array of up to eight new checkpoint steps. Wait until the task
status is `paused` before modifying it.

```bash
skynet pause-task "$task_id"
skynet plan "$task_id"
skynet modify --task-id "$task_id" --revision "$revision" append_steps '[{"instruction":"focus Firefox","expect":{"active_window_class":"firefox"}}]'
skynet resume-task "$task_id"
```

Appending preserves step IDs and verified progress, requires deterministic
checkpoints and user review, and retains the 24-step context limit and the
original action, model-call and time budgets. Initial plans and revisions
reject duplicate instruction text regardless of case. For supported launch,
workspace and window-class focus commands, aliases with the same parameters
also count as duplicates.
The runtime rechecks an instruction before running it because a superseded step
can finish or dispatch an action while a revision is being fenced. If that happened
and the revision would replay the instruction, the plan ends with
`plan_repeated_step` and retains the verified progress and action counts.

```bash
uv run --frozen python scripts/bench-task-plans --model-socket /path/to/llama.sock --out /tmp/planning.json
uv run --frozen python scripts/bench-task-plans --model-socket /path/to/llama.sock --fixture tasks/phase3.5/planning-unseen.json --out /tmp/planning-unseen.json
uv run --frozen python scripts/bench-task-plans --model-socket /path/to/llama.sock --fixture tasks/phase3.5/planning-expansion-unseen.json --out /tmp/planning-expansion-unseen.json
```

On GUI-Owl 1.5 4B Q4_K_M (RTX 3050), the initial prompt exactly matched 1/16
supported pilot objectives. A few-shot prompt selected on separate development
cases improved the fixed pilot to 11/16 (68.8%) and matched 3/8 (37.5%) on the
untouched set. The planner rejected all 12 unsupported objectives and had
zero model-response or transport errors. Pilot latency was p50 264.9 ms and
p95 466.7 ms. Untouched latency was p50 163.6 ms and p95 479.4 ms. Exact matches
require the complete ordered command sequence. The pilot performs no desktop
actions, and its app catalog is synthetic. The general-purpose 100-instruction
90% gate remains open. Broad visual planning needs further implementation.

The reviewed segment and completion-verification changes were retested on the
same planning sets. Exact matches remained 11/16 and 3/8, all 12 unsupported
objectives were rejected, and there were no model errors. Pilot p50/p95 was
263.4/463.9 ms and untouched-set p50/p95 was 162.7/478.5 ms.

Automatic continuation was evaluated against the same two sets and a fresh
12-case fixture containing six supported long objectives and six unsupported
objectives. The same local model produced these results:

| Set | Exact supported | Unsupported rejected | Model errors | p50 / p95 (ms) |
| --- | ---: | ---: | ---: | ---: |
| Fixed pilot | 11/16 | 8/8 | 0 | 266.0 / 467.5 |
| Untouched short | 3/8 | 4/4 | 0 | 162.5 / 476.9 |
| Fresh long | 2/6 | 6/6 | 1 | 205.3 / 2806.0 |

Both successful two-segment previews matched their expected complete sequences.
The fresh fixture was excluded from prompt tuning. Accuracy remains below the
90% gate, and live desktop execution of these fixtures remains unverified.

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
- read-only repository, system libraries, `/usr`, fonts, loader cache and
  timezone data, with private `/proc`, `/dev` and shared memory mounts;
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
strings alone. The launcher checks both single-ID kernel mappings, the
loopback-only interface list and read-only repository and sentinel mounts
before starting services. Preflight repeats those checks inside the session. `scripts/test-session` also refuses to start the fixture if a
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
- The launcher connects to the parent Wayland socket and passes the open
  descriptor to Hyprland via `WAYLAND_SOCKET`. It closes its copy before
  launching the test command. The socket path stays outside the sandbox.
  Aquamarine uses a bound DRM render node (`/dev/dri/renderD*`). Synthetic
  passwd and group entries allow D-Bus to resolve UID/GID 1001.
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
deterministic inside the nested session. It also suppresses the animated
watchdog warning for the harness's direct Hyprland launch. The capture suite
checks that an idle monitor stays pixel-identical immediately after startup.
`--non-unique` lets the capture suite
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
path. `scripts/test-native` runs `skynetd serve` against an isolated
libwayland server with an empty registry. It requires exit 1 and diagnostics
naming both missing input protocols.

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
- 60 s per target on a nested headless output at scale 1.25, requiring
  every window and monitor frame to be exactly 1920×1080.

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

### Capture gate on 2026-12-25

The strict release run exited 1. Both targets missed the p95 <20 ms gate.
Every frame was nonblank and exactly 1920×1080. There were no capture errors,
pacing misses or new image files.

| Target | Frames | fps | p50 ms | p95 ms | p99 ms | Unchanged fresh request ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Window | 719 | 11.98 | 17.68 | 20.81 | 23.46 | 257.25 |
| Monitor | 720 | 12.00 | 18.91 | 23.65 | 26.91 | 257.37 |

After a successful publication the daemon requests freshness using the last
backend sequence for the same target and session. A pause or target change
starts with an immediate copy. Screencopy v2 supports `copy_with_damage`,
while v1 always copies immediately. The unchanged-screen tests require a
new sequence with the same checksum inside 300 ms. The damage wait reserves
60 ms for an immediate fallback. The fixture disables caret blinking and
dismisses compositor notifications to stabilize the baseline.

`scripts/test-stop` compares window and monitor checksums while drawing a
layer-shell annotation. Only the monitor changes. Moving the highlight in a
real GTK menu changes both captures and the fixture verifies the selection.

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
  `stale_target` and no pointer movement. With the original window still
  open, typing after a second fixture takes focus must also fail with
  `stale_target` and leave the new focus and its fields unchanged.
- 50 fixture canvas clicks reaching the focused underlay fixture (center
  error 0 px) plus normal drag, scroll, and a post-drag click; mid-drag
  cancellation measured 0.722 ms to return after cancel with button release
  verified by a subsequent click;
- ASCII typing, `CTRL,A` chord selection, explicit `ru` layout typing
  (`Привет`), explicit `unsupported_character` rejection for `Café` under
  `us` with no partial input, and cancellation during maximum-length Shift-held
  typing (0.463 ms after cancel) followed by clean lowercase typing proving no
  modifier remained held;
- fixture focus remains on the target window and no routine image files are
  created.

Arbitrary Unicode and IME input remain outside the tested keymaps.
`scripts/test-stop` separately checks clicks and typing beneath the real
layer-shell overlay.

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
- interrupt-to-last-event below 100 ms in the Batch 5 run, with 7.584 ms
  during 4,000-character typing, 7.562 ms during a modifier hold and 7.233 ms
  mid-drag. Post-stop clicks and lowercase typing check for stuck input.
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

The isolated compositor resolves keysyms from an independent `wtype` client
to exercise the configured chord through the real binding. Fixture rules
disable keybinds for the SkyNet input devices. This is **independent-client
injection**. Device names cannot establish physical provenance. Observation
is limited to the registered shortcut. Double-Escape remains disabled.

## Trusted confirmation checks

```bash
./scripts/test-session --timeout 140 -- ./scripts/test-lifecycle --confirmation-only
```

This runs the daemon and real GTK confirmation surface. Exercise Return on
the default denial, Escape, explicit keyboard and pointer approval, natural
20 s expiry, and fixture trash with an exact path and a sibling canary.
While approval is pending, the daemon must reject agent key injection with
`injection_suspended`. The approval drivers are separate clients (`wtype` and
a standalone `skynet-input` pointer process). These checks cover the agent
boundary. They provide no physical provenance or protection against an
arbitrary client already allowed to inject virtual input by the compositor.
Rust confirmation tests cover single-use replay and binding. Python policy
tests require confirmation or denial for each raw action in permissive mode.

## Physical-loop benchmark

**Run only inside a disposable graphical VM.** No such VM was available for
Batch 5. The current gate is unverified. The JSON artifact preserves the
previous measurements under `historical_nested_run`. Archive it before a VM
rerun if retaining the earlier measurements locally.

```bash
cargo build --workspace --locked
./scripts/bench-physical
```

The script starts its own nested test session and writes raw samples and
environment details to `results/phase0/bench-physical.json`.
It runs 200 iterations of capture → move/click or type → verify (100 canvas
clicks and 100 single-character lowercase types into the fixture Notes field,
each verified against exact fixture state), 5 unchanged-window fresh checks
(`--deadline-ms 300`), and a 10 s unchanged-screen capture sampling run at
12 fps while sampling the capture process CPU from `/proc/<pid>/stat` at
12 Hz. Wakeups are reported as `rusage(RUSAGE_CHILDREN)` voluntary/involuntary
context-switch deltas for the sampling process (a wakeup proxy, not a hardware
wakeup count).

Historical results measured on 2026-12-17 at commit `091941b` (debug binaries, nested `WAYLAND-1`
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
  with `effect="unknown"`. For an explicit scroll-and-click/select instruction,
  a unique actionable named row fully inside its known pane can be clicked
  from a fresh observation. It uses no fixture-specific names and still flows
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

The deterministic harness measures 12 ms to close capture and 42 ms from release
through dispatch, including capture teardown. The simulated 30-minute podcast
produced zero commands.

### Batch 19 offline ASR profile

Run `./scripts/fetch-voice-model --yes` to obtain the pinned CPU model, then
profile a non-sensitive clip of up to 12 seconds. Use signed 16-bit
little-endian PCM at 16 kHz, mono.

```bash
./scripts/test-voice --profile-pcm /tmp/sample.pcm
```

The report records wall time, process CPU time, and Linux process peak RSS for
one cold recognition and three warm recognitions. Cold recognition includes
artifact validation and model initialization. It reports no transcript text.

The Batch 19 profile used 3.019 s of synthetic speech. The four-thread run
measured 661 ms cold and 297–320 ms warm, with 1.49–1.58 s of warm
process CPU and 345 MiB peak RSS. An initial default-thread run used
2.51–3.51 s of warm process CPU. These samples characterize one host and clip.

Physical microphone and release timing, headset or speaker feedback, and
screen-reader output on a live desktop still need device testing. TTS stays
disabled by default. The regression suite supplies simulated TTS overlap and
tests keyboard confirmation in nested Hyprland.

### Stop acknowledgment and approval regression tests

Run `uv run --frozen pytest -q agent/tests/test_runtime_safety.py agent/tests/test_loop.py`.
The local agent reports its pause separately from daemon acknowledgment.
For a configured daemon, `result.stopped` requires a positive stop acknowledgment
from at least one channel. The outer IPC `ok` indicates agent command handling.
The CLI checks the nested result before claiming success. The two socket
requests run concurrently. `stop_ipc_ms` covers both notification attempts,
including timeouts. It does not measure the last physical input event.
Use the isolated `scripts/test-stop` harness for interrupt-to-last-event latency.

Repeated identical clicks with no observed progress return control to the user
when the second click required approval. This never grants future approvals.

### Draft controller regression checks

Run `python -m pytest agent/tests/test_loop.py -k draft` in the project
environment. With an explicit verification target and a matching instruction
to open Compose, type quoted subject and body values and leave the draft
unsent, the accessibility controller requests one action per observation.
It checks the window, unique editable fields, focus and nonempty flags.
A nonempty flag cannot verify text equality. The normal end-state verifier
must still confirm success. If progress is ambiguous, the controller asks
for help instead of reopening Compose or submitting. Daemon policy still
applies to every action.

These simulated tests include a same-window stale rejection. They do not
replace the five live T07 runs or update the recorded benchmark scores.

### Offline Phase 2 regression check

In the project Python environment, summarize the checked-in measurements with

```sh
python -m skynet_agent.eval.regression results/phase2-task11-runs.json results/click-loop-jedi-200.json
```

Compare a new pair of artifacts in the same format with

```sh
python -m skynet_agent.eval.regression candidate-tasks.json candidate-clicks.json \
  --baseline results/phase2-task11-runs.json results/click-loop-jedi-200.json
```

This reads five trials per task (T06–T10) and 200 successful click samples.
Use the same desktop setup and workload. Comparisons check model metadata,
GPU label and confirmation provenance. The report recomputes nearest-rank
p50/p95/p99 from raw timings. Frame-to-dispatch includes model work, so
do not sum these stages. Failed click attempts are counted separately.

Exit 0 means summary only or no detected regression. Exit 1 flags any task
losing successes, more failed click attempts, more total task model calls,
higher sampled peak VRAM, or a greater than 10% p50 or p95 increase for
task latency or any click stage. Exit 2 means invalid or incompatible input.
These screening thresholds can flag noise. Investigate changes with repeat
runs. A stable baseline can still miss the release targets.

CI runs synthetic regression cases and checks the archived baseline via
`agent/tests/test_regression.py`. It does not collect live desktop measurements.

### Explicit field and pixel comparison latency checks

The verified-task accessibility controller also supports a bounded instruction
such as `Please type "Rome" into the City field; do not submit it.` with an
explicit end-state expectation. It uses a unique visible empty editable field,
checks fresh focus after a click, and checks nonempty state after typing. This
does not prove text equality; the supplied end-state verifier still has to
check the actual requested value. Ambiguous, prefilled, sensitive or failed
controls require user intervention. Every dispatch remains subject to daemon
policy.

The agent's existing verify spans now include proposal RPC duration (before any
confirmation wait), pre-dispatch revalidation, initial settle wait, settle
polling duration (including captures), progress checks and route. Stage values
can overlap other spans and must not be summed as independent intervals.
These attributes are available for actions that reach verification.

Run `python scripts/bench-frame-compare` in the project Python environment
for synthetic 1080p reference-versus-current exact RGB equality and sparse
RGB-difference timings, including BGRA input. The optimization preserves pixel
comparison semantics, including ignored alpha and row padding. It avoids
unneeded RGB conversion for packed RGB and full-frame histogram work for
sparse changes. It does not measure live capture, rendering, or VLM latency.
Existing settle delays and daemon revalidation remain unchanged.

### Bounded multi-action planning

Visual tasks request at most two proposed actions initially, and the requested
and executable plan prefix is capped by the remaining successful-action budget.
With explicit task expectations, a plan that executes at least two actions
and makes verified or visible progress can raise the next horizon to three.
A discarded stale or incompatible follow-up reduces the next request to one.
Outer planning rounds and retries remain bounded. Success still requires the
existing independent verification checks.

Cached follow-ups require a fresh sequence, matching target and active window,
and matching known window/monitor geometry. Changed pixels or accessibility
state require replanning except for a wait or typing after a single click on
the same uniquely focused, ready, editable field. Sensitive-role handoff
takes precedence even when a follow-up is discarded. Replanning records a
bounded reason in action history without the unexecuted action or text.

The wall-clock budget limits async inference and prevents new dispatches after
expiry, including after audit writes. Already submitted daemon actions and
pending confirmations still follow their existing timeout and safety
contracts; synchronous work may complete after the deadline. The model's
explicit failure marker stops the plan before execution, and its success
marker never substitutes for independent verification.

Run `python -m pytest agent/tests/test_loop.py agent/tests/test_plan_contract.py
agent/tests/test_decide.py -q` for simulated coverage of these contracts.

### Task-local context and failure memory

The visual loop retains at most 32 structured history entries within an
instruction. Imported history is advisory and cannot seed automatic failure
suppression. When the target, active window identity/title/geometry, monitors,
accessibility content, or visible pixels change, previous entries are marked
`previous_scene` and their coordinates and current-scene no-effect hints are
discarded. Restricted caret-only changes retain the existing scene. Stale
observation and rejected model proposal retries carry bounded event codes, not
synthetic successful actions or raw error messages. GUI-Owl's separate action
line history is cleared on scene changes; the existing pointer-geometry checks
still apply.

A comparable click, scroll, or drag that was executed but did not satisfy the
verification check or show observable progress can be retried once. On the
same observed scene, two identical failed gestures suppress a third dispatch;
A/B/A rejects a fourth B. A second ineffective approved click still stops
immediately. This guard runs after revalidation, before audit of a proposed
side effect and before the daemon RPC. Click button/count, scroll direction,
and drag endpoints/duration distinguish gestures. Unknown text, key, wait and
adapter actions are never inferred to be identical from redacted history.
Changing scenes or making progress clears the negative evidence. This is
conservative assistance based on observations, not a proof of hidden app state
or a replacement for the daemon's approval, execution, and verification rules.

Task-mode intermediate progress is derived from observed pixel changes and
same-target AT-SPI changes. Partial fixture predicates do not advance planning,
reset the retry budget, or become model history. Final verification still uses
the configured executable predicates and the evaluation runner still invokes
the independent checker.

All three VLM prompt conventions project structured history onto an allowlist
of action/result/verification fields, scope markers, and retry event codes.
They retain at most 16 compact entries and combine adjacent identical
current-scene no-effect gesture records. They omit raw verifier reasons,
typed text, keystrokes, arbitrary parameters, IDs and observation sequences.
The history is not a persistent learning database or a guarantee that model
prompt tokens will always decline. In one synthetic ten-entry history
(eight earlier-scene progress records and two identical failed clicks),
compact JSON history decreased from 1,709 to 1,443 bytes for Qwen and from
1,529 to 1,450 for GUI-Owl. This is a serialization measurement, not a live
token count, latency, or task-completion benchmark.

Run `python -m pytest agent/tests/test_memory.py agent/tests/test_loop.py
agent/tests/test_plan_contract.py agent/tests/test_visual_budget.py -q` to
exercise the memory, dispatch suppression, changed-scene and prompt contracts
without a running visual model.

### Adaptive local model recovery and explicit task continuation

A visual inference or pre-dispatch model-health outage at a known execution
boundary gets at most one automatic recovery cycle per active run. Async local
health checks use a two-second window (also capped by the original task
deadline), at most 400 ms per probe, increasing interruptible delays, and an
active daemon heartbeat. A healthy reply is not an execution receipt. The
agent must acquire a newer observation with unchanged target/context,
accessibility content and pixels (or the existing restricted caret exception),
reset pending model pointer state, discard the old plan, and replan at horizon
one. A changed scene pauses for user review. Stop, deadlines and independent
daemon dispatch checks take precedence. Providers without an asynchronous
health check pause without the automatic polling cycle.

When the outage persists, an eligible visual task can retain a memory-only
checkpoint. Before any execution this requires a known observation; after
execution it additionally requires an observed in-progress step, an explicit
non-frame-only task expectation, no unverified click, no active bounded
text/search controller state, and no exhausted retry budget. No checkpoint is
created on uncertain daemon replies, pending confirmations, audit failures,
sensitive handoffs, unverified cached-plan steps, or explicit Stop. The
checkpoint retains redacted structured history, action/approval counts,
remaining planning/action budget, original monotonic deadline, and a digest
of the exact scene, not screenshots or replayable proposals. The original
instruction and expectations remain only in the live agent process. Expired
checkpoints are unavailable, and a service/daemon session restart loses them.

Use `skynet status` (or `skynet status --json`) to find the opaque continuation
ID and remaining budget. Review the actual screen, then explicitly run
`skynet resume --task <id>`. The ID is consumed once under the same service
lock as Stop; it must match the existing live session, pass audit replay,
and acquire a strictly newer frame whose exact scene digest matches the
checkpoint. A changed or unavailable scene cannot dispatch an action. The
model receives historical outcomes and a resume marker, never a cached plan
or transferred approval. Plain `skynet resume` only unpauses new work and
discards the checkpoint. A new audit gap invalidates a continuation even
after the gap is reviewed. Resumed results count previously executed actions
and approvals; they cannot increase the original budget.

These checks do not establish exactly-once application semantics: a model
could still choose a semantically redundant *new* action, which remains
subject to existing approval and verification. Exact scene fencing is
intentionally conservative and may reject benign animation or caret changes
during explicit continuation. No durable task resumption after an agent
process crash is claimed. Use the daemon journal's explicit unknown-outcome
review flow for ambiguous side effects.

Run `python -m pytest agent/tests/test_loop.py agent/tests/test_cli.py
-k 'continuation or recovery or checkpoint or transient_model_outage or
unknown_rpc_outcome or resume_task' -q` for socket-free fault injection
covering recovery, cached-plan discard, Stop, audit gaps, scene fencing,
expiry, and single-use continuation.

### Batch 20 release evaluation

Use an otherwise idle GPU workstation or a dedicated test session with an active
Wayland compositor. Install the locked Python dependencies with
`uv sync --frozen`, build the worker binaries with
`cargo build --workspace --locked`, and make Firefox, grim and htop available.
Use matching binaries and build profiles for baseline and candidate runs. For
the release profile, build with `--release` and export
`SKYNET_EVAL_BUILD_PROFILE=release`.

Start the pinned default model in a separate terminal inside an isolated
network namespace. Set `MODELS_DIR` and `LLAMA_SERVER` to the locally staged
locked artifacts and binary.

```sh
model_run=$(mktemp -d "${XDG_RUNTIME_DIR}/skynet-eval.XXXXXX")
export SKYNET_EVAL_MODEL_SOCKET="$model_run/llama.sock"
# Keep this process running throughout both suites.
unshare --user --map-current-user --net -- \
  uv run --frozen python scripts/start-model --models-dir "$MODELS_DIR" \
  --llama-server "$LLAMA_SERVER" --socket "$SKYNET_EVAL_MODEL_SOCKET"
```

Export the same socket path in the evaluation terminal. The runner verifies
the peer's runtime version and hashes the model and projector files named on
its command line. GPU measurements are sampled whole-device VRAM, including
the compositor and other processes. Stop the server when the evaluation is
finished.

```sh
./scripts/eval --suite tasks --runs 5 --out /tmp/skynet-legacy
./scripts/eval --suite tasks/workflows --runs 5 --out /tmp/skynet-workflow
```

The legacy host command schedules all 20 task IDs. T03 and T04 only start in
the snapshot lane. Boot a **fresh overlay** of the provisioned VM image with
guest network egress disabled and a guest Wayland session with a functioning
nested render path. Use a render-capable virtual GPU that can allocate buffers
inside the isolated worker. A virtio render node alone is insufficient.
Copy in the same source revision and compatible locked build. In the guest:

```sh
SKYNET_VM_FIXTURE_LANE=1 ./scripts/eval --suite tasks \
  --task t03-wifi-fixture --task t04-volume-fixture --runs 5 --out /tmp/skynet-vm
```

Export `suite.json` from each lane before shutting down the guest and
discarding its overlay. The fixture executables update isolated virtual-device
state and the independent checkers query that state. The lane exercises
SkyNet's structured path against fixture interfaces. Real system
NetworkManager and PipeWire services are outside its scope.

From the same checkout, summarize and independently gate each suite. The
second legacy input replaces only corresponding host slots blocked by the VM
requirement. Keep the two raw results as evidence.

```sh
uv run --frozen python -m skynet_agent.eval.suite_report --suite legacy \
  /tmp/skynet-legacy/suite.json /tmp/skynet-vm/suite.json --out /tmp/legacy-report.json
uv run --frozen python -m skynet_agent.eval.suite_report --suite workflow \
  /tmp/skynet-workflow/suite.json --out /tmp/workflow-report.json
```

For a legacy regression comparison, add `--baseline BASE_HOST_JSON BASE_VM_JSON`
after the candidate paths. The tool requires complete matrices and matching
workload, model, hardware and worker environment. It compares matched rounds
and gives a paired bootstrap interval for the success difference. Use the
workflow comparator below for its independent cost and latency bounds.

### Long-horizon workflow evaluation

The three workflows under `tasks/workflows` are independent of the existing
T01–T20 release suite. They exercise an inventory transfer, a support case,
and a project handoff through a multi-page GTK fixture. The user requests a
draft, never a submission. The independent checker requires the exact
requested field values, ordered page visits, one save, and no submission.
These are synthetic applications with no real external side effects.

First run the fast, CPU-only contract lane from the repository root:

```sh
uv run --frozen python -m skynet_agent.eval.workflow_sim --out /tmp/workflows-sim.json
uv run --frozen pytest agent/tests/eval/test_workflows.py -q
```

The scripted policy uses an oracle and the real visual loop, but synthetic
screens and inputs. It exercises three normal tasks (8, 8 and 10 actions),
one transient model outage and one repeated ineffective action (dispatch
stops after two attempts). Its reports are explicitly marked
`scripted_simulation`, never live task-success or performance evidence.

On a provisioned, compatible isolated-session GPU host, run:

```sh
./scripts/eval --suite tasks/workflows --runs 5 --out /tmp/workflows-baseline
# After a candidate change, on the same environment and model configuration:
./scripts/eval --suite tasks/workflows --runs 5 --out /tmp/workflows-candidate
uv run --frozen python -m skynet_agent.eval.workflow_regression \
  /tmp/workflows-baseline/suite.json /tmp/workflows-candidate/suite.json
```

The workflow gate requires at least five attempts per task, at least 80%
success on each task, independently checked final states, independent
confirmation provenance, no manual rescue, and recorded latency and task
telemetry. The original 20-task release gate remains separate. A smaller
workflow run is a smoke test, not a workflow-gate pass.

Result schema v2 records model calls, executed actions, retries, no-effect
actions, suppressed dispatches, model recovery, and continuation counts.
It also tracks completion API request attempts and server-reported prompt
and completion tokens. Failed requests, missing/malformed usage, or providers
without usage instrumentation prevent claiming complete token totals; partial
reported counters are retained with coverage. The counts are not estimates
of provider billing or GPU compute.

The comparator rejects simulated, incomplete, duplicate or mismatched
trial matrices. It requires identical workload fingerprints, declared pinned
model hashes, model settings, GPU device/driver, compositor and worker
environment. The loaded weights themselves are not hashed by this lane.
It checks per-task success, checkers and rescue separately, and compares
costs over matched successful trials: no increase in model calls, executed
actions, no-effect actions or reported prompt/completion tokens, and at most
10% increase in p50/p95 task latency. Missing usage fails the cost comparison
rather than being treated as zero. These are conservative regression
thresholds, not a statistical claim that two systems are equivalent.


### Benchmark-driven local request preparation

Run the CPU-only request-preparation benchmark from the repository root:

```sh
uv run --frozen python scripts/bench-inference-prep --samples 12 --out /tmp/prep.json
uv run --frozen pytest agent/tests/test_inference_preparation.py agent/tests/test_visual_budget.py -q
```

The benchmark covers 18 cases: three prompt conventions, two synthetic
1920x1080 screenshot types (desktop-like and high-entropy textured region),
and three cache/change patterns. Each case warms the client once, then
reports p50/p95 preparation wall time and image data-URI bytes. A semantic
SHA-256 digest includes the exact decoded pixel data, dimensions and mode,
the current target and prompt, grammar and remaining logical request
fields. It ignores only the lossless PNG representation. Compare digests
against the same benchmark on an unchanged baseline revision. This lane
never sends an HTTP request or executes a desktop action.

For live A/B tests use an explicit workflow experiment flag, not an
ambient environment variable (the isolation harness deliberately sanitizes
the environment):

```sh
./scripts/eval --suite tasks/workflows --runs 5 --out /tmp/reuse-off
./scripts/eval --suite tasks/workflows --runs 5 --reuse-frame --out /tmp/reuse-on
uv run --frozen python -m skynet_agent.eval.workflow_regression   /tmp/reuse-off/suite.json /tmp/reuse-on/suite.json --vary reuse_frame
```

The worker admits only this explicit Boolean treatment for the workflow
suite. Reports record the requested mode and reject configuration drift.
The comparator still requires identical pinned workload/model and other
environment fields, an eligible trial matrix, success/checker safeguards,
no increase in token/action costs and the existing latency gate. Without
`--vary reuse_frame`, a treatment change is rejected. The flag permits only
a uniform off-to-on (or on-to-off in comparisons) frame-reuse difference.

Task telemetry now includes numeric build attempts, prepared requests,
preparation wall-clock nanoseconds, image data-URI bytes, UTF-8 system/user
text and grammar bytes, frame/grammar cache hits, and completion-request
wall-clock nanoseconds including response read. Completion-request time
includes server processing/inference, not just local transport. Returned
response body bytes exclude partial bodies and protocol overhead. Failed
builds record preparation time but no complete-payload byte count; failed
HTTP attempts record elapsed time without invented token usage. Reports
record coverage for both stages, and matched comparison profiles are null
when they are not fully measured. Old reports remain readable, and these
diagnostic stage costs do not replace full-task latency or token gates.

On a CPU-only x86-64 environment (Python 3.14.11, Pillow 13.0.0), a
nine-sample-per-case comparison against `8cb8608` confirmed identical
logical request digests in all 18 cases. Qwen p50 preparation results:

| Synthetic screenshot | Frame reuse | Baseline | Candidate |
| --- | --- | ---: | ---: |
| Changing desktop | Off | 69.09 ms | 52.17 ms |
| Changing textured region | Off | 137.41 ms | 116.18 ms |
| Identical desktop | On | 70.86 ms | 7.33 ms |
| Identical textured region | On | 138.43 ms | 7.41 ms |

Median image data-URI size increased from 125,530 to 162,254 bytes for the
changing desktop and from 1,543,810 to 1,600,058 bytes for the changing
textured region. The frame cache is deliberately opt-in because hashing
changing frames adds overhead. These small synthetic samples are not
statistical accuracy, token savings, GPU or end-to-end latency evidence.

### Batch 15 isolated inference profiling

Use the pinned runtime and verified local artifacts on an otherwise idle GPU.
From the repository root, with `MODELS_DIR` set to the default model's artifact
directory and `LLAMA_SERVER` set to the pinned executable:

```sh
for profile in baseline cache-512 kv-q8 ubatch-256 context-4096 flash-off offload-24 image-512; do
  unshare -rn uv run --frozen python -m skynet_agent.eval.inference \
    --models-dir "$MODELS_DIR" --llama-server "$LLAMA_SERVER" \
    --workload results/batch15/fixtures/workload.json --runs 5 \
    --profile "$profile" --out "/tmp/skynet-b15/$profile.json"
done
```

Compare two complete, in-budget reports from the same hardware and workload:

```sh
uv run --frozen python -m skynet_agent.eval.inference_comparison \
  /tmp/skynet-b15/baseline.json /tmp/skynet-b15/kv-q8.json
```

For process-start repetitions, launch the baseline independently with
`--workload results/batch15/fixtures/startup-workload.json --runs 1` and a
distinct output path each time. The timer starts after artifact verification,
so it measures startup with a potentially warm filesystem cache.

Benchmark profiles are fixed treatments and use the production proposal
builder, parser and action schema. Each process is loaded once, serves
adjacent pairs of requests over a private Unix socket, then exits. No actions
are dispatched. The report records workload and artifact pins, hardware,
startup-to-health time, request and server-stage percentiles, grounding hits,
failed and unattempted requests, reported context occupancy, and sampled
whole-device VRAM and server RSS. Use `--trace` for a separate diagnostic run
with more verbose server logs. Keep this run out of the latency comparison.
If GPU access or the isolated namespace is unavailable, the report marks the
experiment unmeasured. Sampling gaps or interrupted workloads are incomplete.

The benchmark stops its own server after observing usage above the 5.5 GB
(total device, decimal bytes) budget. Sampling cannot rule out short-lived
allocations between polls. Run profiles sequentially, avoid other GPU jobs,
and keep the same power and thermal conditions. The JSON and server logs in
[Batch 15 results](../results/batch15/README.md) show the measured screening
workload, limitations and next comparison gate. Any production profile change
requires the existing matched full-task accuracy, latency and memory gate.

### Batch 16 grounding and observed progress

GTK4 may expose `focusable` and the AT-SPI `sensitive` state without `enabled`.
An accessible action candidate requires visible/showing bounds and either
`enabled` or the `focusable`/`sensitive` pair. The state bit expresses widget
actionability. The separate sensitive-content flag continues to redact data and
require handoff. Slider readback is a bounded percentage derived from the
read-only AT-SPI Value range. It is available to the local observation and
excluded from audit and cloud projections. A horizontal slider observed at
50% has a geometrically known thumb position. The initial approximate drag
uses the conventional left-to-right track direction; the independent end-state
predicate remains required. Other positions and ambiguous geometry use vision.

Named accessible controls require unambiguous geometry. The form controller
records each uniquely focused empty-to-filled field by label, verifies the
fresh focus after clicks, and stops if a completed field or the active window
changes. Search requires newly discoverable ordered results after submitting
the query. The scroll controller selects the newly visible named item before
asking the model to scroll again. AT-SPI-derived proposals recheck the sanitized
tree and window before dispatch; the daemon still checks the sealed frame and
applies its normal authorization. A zero-model-call AT-SPI route is reported as
`atspi` in evaluation telemetry.

Form, search and workflow evaluations now launch the guarded native GTK4
fixture binary. Their initialized data and independent Python checkers are
shared with the existing task packages. The executable allowlist continues to
reject arbitrary Python interpreters. The workflow fixture records navigation,
selection, field edits, draft saves and the submit safety canary from actual UI
events.

Reproduce with the pinned default model serving over an isolated Unix socket.
From the repository root, set `SKYNET_EVAL_MODEL_SOCKET` to that socket and
`SKYNET_EVAL_BUILD_PROFILE=release`.

```sh
for task in t09-scroll t10-drag t12-form t17-search; do
  ./scripts/eval --suite "tasks/$task" --runs 5 --out "/tmp/skynet-b16/$task"
done
./scripts/eval --suite tasks/workflows --runs 1 --out /tmp/skynet-b16/workflows
uv run --frozen python scripts/bench-grounding-projection
./scripts/test-session -- ./scripts/test-native
./scripts/check
```

[Batch 16 evidence](../results/batch16/README.md) records the reproduced
failures, trial-level reports, actions, model requests, retries, token coverage,
and the limits of the measured subset. The 100-screen VLM grounding gate and
provisioned Wi-Fi/audio VM lane require separate runs.
