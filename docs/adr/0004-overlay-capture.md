# ADR-0004: Click-Through Overlay, Separate Confirmation Surface, and Stop Socket

- **Status:** Accepted (Phase 0 / Phase 3 overlay contracts; live confirmation
  surface end-to-end test remains open)
- **Date:** Measured 2026-12-16; ADR recorded 2026-12-24 for Task 21
- **Compositor:** Hyprland 0.57.2 (`11cbc6c577b84ffb1edf4df3fc5b6128c3ae6947`)

## Context

`DESIGN.md` §6.3 and §12, `SAFETY.md` §5 and §8.4, and `IMPLEMENTATION.md`
Task 21 require annotations to be visible without ever taking clicks,
keyboard focus or approval capability. Approval must be a separate
interactive surface, and stop must be available without binding bare `Esc`
or relying on SkyNet's own synthesized input. A live GTK4 layer-shell overlay
was tested inside the disposable nested session.

## Decision

1. **Click-through annotation overlay.** `crates/overlay/src/lib.rs` defines
   `SurfaceSpec::click_through_overlay()` and `crates/overlay/src/main.rs`
   implements it with GTK4 + `gtk4-layer-shell`, initialized before
   realization:
   - `overlay` layer, namespace `skynet-overlay`, full-output anchors;
   - keyboard mode `none`, exclusive zone `0`, empty input region;
   - no interactive widgets; Cairo-rendered whitelist primitives
     `Annotation::{Point, Circle, Text, Clear}` from
     `crates/overlay/src/annotation.rs`.
2. **Separate confirmation surface.** `ConfirmationSurface` in
   `crates/overlay/src/lib.rs` is a distinct contract (namespace
   `skynet-confirmation`, `top` layer, keyboard mode `on_demand`, non-empty
   input region, interactive widgets) and is never the annotation overlay. It
   is spawned with a preconnected descriptor (`--confirm-fd`), implements a
   single-decision state machine in `crates/overlay/src/confirm.rs`, and has
   no agent-accessible pathname socket. The ordinary overlay never approves
   actions.
3. **Stop via compositor global shortcut and local stop socket.**
   `crates/skynetd/src/stop.rs` registers app ID `skynet`, shortcut ID `stop`,
   description `Stop SkyNet`, trigger `SUPER+SHIFT+SPACE` through
   `hyprland_global_shortcuts_manager_v1` and serves a local control socket
   `$XDG_RUNTIME_DIR/skynet-stop.sock` (`SKYNET_STOP_SOCKET` override).
   `crates/skynetd/src/bin/skynet-stop.rs` provides `serve`/`stop`/`status`.
   The overlay subscribes to stop events and clears annotations; if the stop
   subscription is unavailable it fails closed with `stop_unavailable` rather
   than authorizing annotations. Bare `Esc` is not bound globally.
4. **Control/stop sockets are same-UID and bounded.** The overlay and stop
   control sockets reject other-UID ownership/paths, cap control lines at
   4 KiB and subscriber output at 64 KiB, and time out incomplete control
   lines after 2 s.

## Evidence

- `docs/testing.md` ("Click-through overlay and global stop checks",
  `scripts/test-stop`, nested Hyprland 0.57.2 with fixture monitors
  `HEADLESS-1` 1920x1080@1.25 and `HEADLESS-2` 1600x900@1.25 rotated 90°):
  - overlay initialized before realization with empty input region, keyboard
    mode `none`, exclusive zone `0`; **50/50 clicks and typing**
    (`Overlay pass 123`) reached the focused underlay fixture without changing
    focus;
  - layer surfaces survived workspace switching and monitor hotplug/removal
    (2 surfaces rebuilt on the added monitor);
  - `Annotation::{Point, Circle, Text, Clear}` rendered via Cairo; invalid
    annotations were rejected; CLI stop and every global stop event cleared
    annotations;
  - `hyprland_global_shortcuts_manager_v1` registered `skynet`/`stop` and
    `hyprctl globalshortcuts` showed `skynet:stop -> Stop SkyNet`;
  - global stop **20/20** with alternating focus between fixture windows on
    separate workspaces; overlays cleared and focus was unchanged;
  - SkyNet's virtual keyboard sending `SUPER+SHIFT+SPACE` did **not** trigger
    the stop (`skynet_generated_stop_chord_rejected`);
  - interrupt-to-last-event: 7.180 ms max-length typing, 7.717 ms modifier
    hold, 7.515 ms mid-drag (internal cancellation 0.15–0.53 ms);
  - `SIGKILL` of `skynet-stop` destroyed the shortcut resource; the overlay
    cleared and rejected annotate with `stop_unavailable` while disconnected,
    then a replacement service re-registered and the overlay reconnected;
    no routine image files were created.
- `crates/overlay/tests/overlay.rs` checks the separate
  `ConfirmationSurface` contract versus the click-through overlay and
  fail-closed stop behavior in fast tests.
- `docs/security.md` §5 records that the interactive confirmation surface
  end-to-end test using the real GTK4 layer-shell binary (rather than the
  test `input_actor.py`) remains open.
- `spike/FINDINGS.md` records an earlier dirty-tree run with the same
  50/50 click-through and 20/20 global-stop results; all stop/overlay results
  are nested-fixture/independent-client-injection provenance, not
  physical-input provenance.

## Consequences

- Annotations cannot capture user input or approve actions; confirmation is a
  separate spawned surface with a daemon-owned preconnected descriptor.
- Stop is available through the compositor global shortcut and local socket;
  stop failure clears/rejects annotations rather than silently continuing.
- No bare-`Esc` global binding or universal HID/any-key observer is claimed.
- The managed-confirmation interactive UI end-to-end test remains an explicit
  open gap in `docs/security.md`, and the second-backend/helper portability
  milestone remains open in `ROADMAP.md`.
