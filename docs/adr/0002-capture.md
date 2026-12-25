# ADR-0002: Native Capture — Focused-Window Toplevel Export with Monitor Screencopy Fallback

- **Status:** Accepted (Phase 0 measured decision; portal capture deferred)
- **Date:** Measured 2026-12-16; ADR recorded 2026-12-24 for Task 21
- **Compositor:** Hyprland 0.57.2 (`11cbc6c577b84ffb1edf4df3fc5b6128c3ae6947`, Aquamarine 0.16.0)

## Context

`DESIGN.md` §8 and `IMPLEMENTATION.md` Phase 0 / Task 21 require one native
capture path that favors the active window, falls back to the target monitor,
does not require per-frame PNG files, and fails closed when a compositor does
not advertise the required protocol. `SAFETY.md` §11 applies the same
fail-closed rule to absent protocols.

The pinned Hyprland 0.57.2 registry advertises:

| Wayland global | Version | Role |
|---|---:|---|
| `hyprland_toplevel_export_manager_v1` | 2 | focused-window capture primary |
| `zwlr_screencopy_manager_v1` | 3 | monitor capture fallback |

These values were observed by the read-only registry probe in
`crates/skynetd/src/wayland/registry.rs` (fixture
`tests/compatibility/hyprland-0.57.2-supported.json`) and are reported live by
`scripts/check-portability`.

## Decision

1. **Focused window first.** `CaptureBackend` in
   `crates/skynetd/src/capture/mod.rs` exposes the capture contract; the
   primary native implementation is in `crates/skynetd/src/capture/toplevel.rs`
   using `hyprland_toplevel_export_manager_v1` bindings generated from the
   vendored `proto/xml/hyprland-toplevel-export-v1.xml` in
   `crates/skynetd/src/wayland/protocols.rs`. Cursor compositing is disabled
   (`overlay_cursor = 0`), and fresh-frame waits use explicit
   `ignore_damage` copy retries within the bounded freshness plan
   (`MAX_FRESH_WAIT` 500 ms, `FRESH_FALLBACK_RESERVE` 60 ms).
2. **Monitor fallback.** `crates/skynetd/src/capture/screencopy.rs` uses
   `zwlr_screencopy_manager_v1` from `wayland-protocols-wlr` for full-monitor
   and transient content. No multi-monitor composite is created.
3. **Feature detection and precise failure.** `Capabilities` in
   `crates/skynetd/src/wayland/registry.rs` and the read-only
   `crates/skynetd/src/bin/skynet-probe.rs` enumerate actual globals and
   versions. Missing protocols fail explicitly
   (`CaptureError::Unsupported`: "compositor does not advertise
   hyprland_toplevel_export_manager_v1" / "…zwlr_screencopy_manager_v1")
   rather than silently substituting a different capture path.
4. **Portal ScreenCast is deferred, not selected here.** The disposable
   private D-Bus session has no portal service, and no portal capture
   benchmark exists in this tree. Portal ScreenCast remains Task 20 scope; it
   is not a fallback for failed native capture in this decision.
5. **Frames stay in memory.** Capture normalizes BGRA in the shared-memory
   mapping, honors `max_width` in memory, and publishes sealed `memfd`
   descriptors through `crates/skynetd/src/frames/`. Routine captures create no
   PNG/JPEG files; encoding is debug-only.

## Evidence

- `spike/FINDINGS.md` and `docs/testing.md` ("Performance blocker,
  2026-12-16, nested Hyprland 0.57.2"): a 60 s release capture run on the
  nested fixture captured **719 window frames and 719 monitor frames at
  ~11.98 fps**, zero errors, all nonblank:
  - window: p50 **17.28 ms**, p95 **24.57 ms**
  - monitor: p50 **18.99 ms**, p95 **19.99 ms**
  - the capture/publish path itself is ~1–2 ms; the rest is nested-compositor
    frame scheduling.
- The strict Phase 0 target `capture-to-buffer p95 < 20 ms` is **missed** for
  the window path under nested host load (24.57 ms p95). This is recorded as a
  performance blocker below the 40 ms registry portal trigger; the p95 >= 40
  ms portal trigger was not crossed and no portal benchmark was run in the
  private session without a portal service.
- `docs/testing.md` ("Physical-loop benchmark", commit `091941b`) records
  fresh-frame unchanged-screen checks 5/5 meeting the 300 ms deadline, p50
  14.17 ms / p95 15.03 ms, and 12 fps sampling over 10 s at 11.9999 fps with 0
  errors and capture p95 27.95 ms (`results/phase0/bench-physical.json`).
  `spike/FINDINGS.md` also records the earlier dirty-tree fresh-check run p50
  18.22 ms / p95 22.24 ms; neither run is claimed as a `<20 ms` p95 result.
- `docs/testing.md` ("Native capture checks") records that window export
  excludes an overlapping window's content while monitor capture sees the
  occlusion, `overlays_present` matches `hyprctl -j layers`, and `max_width`
  downscaling happens without routine image files.
- `tests/compatibility/hyprland-0.57.2-supported.json` fixes the observed
  protocol versions for host-safe portability self-tests; it is a fixture, not
  a second backend.

## Consequences

- The native path works on Hyprland 0.57.2 without `/dev/uinput` or portal
  access, and uses the focused-window export first when available.
- Monitor screencopy is required when window export is unsuitable (for example
  clipped popups or transient full-screen content); it is not optional on the
  verified profile.
- No `<20 ms` p95 capture claim may be made from these measurements. Re-measure
  on physical hardware and a portal-backed option in Task 20 before making one.
- A compositor that does not advertise the required globals must refuse
  capture before any action with a precise missing-protocol error; no silent
  `uinput`, portal, or different-compositor fallback is introduced here.
- The Phase 6 second-backend portability milestone remains incomplete; see
  `docs/porting.md` and the status note in `ROADMAP.md`.
