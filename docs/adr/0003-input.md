# ADR-0003: Native Input — Virtual Pointer and Virtual Keyboard Without uinput Fallback

- **Status:** Accepted (Phase 0 measured decision; no `uinput` fallback shipped)
- **Date:** Measured 2026-12-16; ADR recorded 2026-12-24 for Task 21
- **Compositor:** Hyprland 0.57.2 (`11cbc6c577b84ffb1edf4df3fc5b6128c3ae6947`, Aquamarine 0.16.0)

## Context

`DESIGN.md` §10–§11, `SAFETY.md` §8.1 and `IMPLEMENTATION.md` Phase 0 require
absolute pointer movement, clicks, drags, scrolling and keyboard input through
the compositor's native Wayland protocols, with coordinate validation and
release-on-failure behavior. The target session has `/dev/uinput` root-only and
no `ydotool`/`dotool`; Hyprland's portal lacks a RemoteDesktop/libei injection
path.

The pinned compositor advertises:

| Wayland global | Version | Role |
|---|---:|---|
| `zwlr_virtual_pointer_manager_v1` | 2 | absolute pointer motion, buttons, axis |
| `zwp_virtual_keyboard_manager_v1` | 1 | xkbcommon keymap, keys and modifiers |

## Decision

1. **Native input only.** `InputBackend` in `crates/skynetd/src/input/mod.rs`
   is implemented by the existing native backend:
   - `crates/skynetd/src/input/pointer.rs` uses
     `zwlr_virtual_pointer_v1.motion_absolute` plus button/axis requests.
     Where virtual-pointer v2 is available, the backend prefers
     `create_virtual_pointer_with_output` for the target monitor; the global
     fallback maps against the layout bounding box including negative origins
     and gaps.
   - `crates/skynetd/src/input/keyboard.rs` creates an explicit xkbcommon
     keymap (default `us`, optional named layout such as `ru`) and sends
     evdev keycodes and modifier updates through
     `zwp_virtual_keyboard_v1`.
   - `crates/skynetd/src/coordinates.rs` validates finite normalized
     coordinates and revalidates target/observation geometry immediately
     before injection; failures return typed `stale_target`/coordinate errors
     and no event is sent.
2. **No `uinput` fallback.** No udev rule, input-group membership, helper or
   `/dev/uinput` requirement is shipped. If a future compositor lacks native
   injection, the portability gate fails closed; it does not silently switch
   to `uinput`.
3. **Unicode/layout caveats are explicit.** Typing supports the configured
   xkbcommon layouts/evdev keycodes; unsupported characters fail with
   `unsupported_character` before any partial input (for example `Café` under
   `us`). Arbitrary Unicode/IME and clipboard fallback are not claimed.
4. **Owned input is released.** `InputGuard` tracks pressed keys/buttons and
   releases them on completion, cancellation, error or normal exit. Forced
   death cleanup relies on Hyprland's
   `input.virtualkeyboard.release_pressed_on_close = true` for virtual-keyboard
   keys and compositor resource destruction for pointer buttons; an
   independent supervisor is tested as a second layer.

## Evidence

- `docs/testing.md` ("Native input checks", `scripts/test-input`): across two
  fixture monitors at scale 1.25 and 90° rotation on `HEADLESS-2`, 100 seeded
  random normalized points measured **p95 error 0.5999 px**, **max error
  1.4615 px**, **max corner error 0 px**, zero wrong-monitor points (target
  p95 ≤ 2 px).
- 50 fixture canvas clicks reached the focused underlay fixture with center
  error 0 px; normal drag, scroll and post-drag click passed; mid-drag
  cancellation returned in **0.560 ms** with button release verified by a
  subsequent click.
- ASCII typing, `CTRL,A` chord selection, explicit `ru` layout typing
  (`Привет`), `unsupported_character` rejection for `Café` under `us` with no
  partial input, and cancellation during maximum-length Shift-held typing
  (**0.134 ms** after cancel, no modifier left held) passed.
- `spike/FINDINGS.md` / `docs/testing.md` ("Click-through overlay and global
  stop checks"): normal exit with held input 20/20 clean; direct `SIGKILL` of
  `skynet-input` 20/20 clean with `release_pressed_on_close = true`;
  `SIGKILL` of the worker behind an independent supervisor 20/20 clean.
  Interrupt-to-last-event was 7.180 ms (maximum typing), 7.717 ms (modifier
  hold) and 7.515 ms (mid-drag), below the `<100 ms` gate.
- Global stop was 20/20 with alternating fixture focus using
  independent-client injection (`hyprctl eval 'hl.dispatch(hl.dsp.global("skynet:stop"))'`);
  this is not physical-input provenance, and SkyNet's own virtual keyboard
  could not trigger the skip/stop chord.
- `tests/compatibility/hyprland-0.57.2-supported.json` pins the observed
  protocol versions; `tests/compatibility/hyprland-missing-keyboard.json`
  verifies a missing input protocol fails before action.

## Consequences

- Native input works on the pinned Hyprland without elevated device access;
  the daemon stays in the user session and does not need a different UID.
- Coordinates are mapped from normalized target coordinates through logical
  layout geometry and protocol extents; cropped image pixels and compositor
  coordinates are never conflated.
- Unicode/IME coverage is limited to explicit xkbcommon layouts; unsupported
  characters fail before injection rather than partially typing.
- Cleanup after `SIGKILL` depends on compositor teardown settings; deployments
  without equivalent teardown need the independent supervisor and must test
  it.
- Any future `uinput`/RemoteDesktop helper requires a separate ADR and threat
  model: dedicated identity, own systemd unit, authenticated IPC, target
  policy and tests; the user-session daemon must not be converted to another
  UID. See `docs/porting.md`.
