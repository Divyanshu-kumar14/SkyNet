# SkyNet Porting Guide & Second-Compositor Status

**Milestone status: INCOMPLETE.** Only **Hyprland `0.57.2`** on Arch Linux
(`x86_64`) has a verified end-to-end capture, input, and global-stop loop. No
second compositor backend and no privileged `/dev/uinput` helper are shipped.

See [compatibility.md](compatibility.md), [ADR-0002](adr/0002-capture.md),
[ADR-0003](adr/0003-input.md), and [ADR-0004](adr/0004-overlay-capture.md)
for the measured decisions.

## 1. Required Capability Contract

`scripts/check-portability` performs a read-only registry check against
`skynet-probe` (or recorded fixtures under `tests/compatibility/` via
`--self-test`). Missing or outdated protocols fail **before any action** with
no silent fallback.

### Verified Hyprland `0.57.2` Profile

Pinned against `tests/compatibility/hyprland-0.57.2-supported.json`
(Hyprland `0.57.2`, Aquamarine `0.16.0`):

| Role | Wayland global | Minimum version | Exit code if missing/outdated |
| --- | --- | ---: | ---: |
| Focused-window capture | `hyprland_toplevel_export_manager_v1` | `2` | `4` (`missing_capture_protocols`) |
| Monitor fallback capture | `zwlr_screencopy_manager_v1` | `3` | `4` (`missing_capture_protocols`) |
| Absolute pointer input | `zwlr_virtual_pointer_manager_v1` | `2` | `3` (`missing_native_input`) |
| Keyboard input | `zwp_virtual_keyboard_manager_v1` | `1` | `3` (`missing_native_input`) |
| Global emergency stop | `hyprland_global_shortcuts_manager_v1` | `1` | `4` (`missing_overlay_stop_protocol`) |

Unsupported compositor name or unverified version exits `2`
(`unsupported_compositor` / `unsupported_compositor_version`). Probe failure
exits `5`; helper-boundary rejection exits `6`; self-test failure exits `7`.

### Running the Check

```sh
# Host-safe fixture self-test (no live compositor or input required)
./scripts/check-portability --self-test

# Live session read-only Wayland registry probe
./scripts/check-portability
```

## 2. Backend Boundaries in the Codebase

| Layer | Interface / Module | Current implementations |
| --- | --- | --- |
| Registry feature detection | `crates/skynetd/src/wayland/registry.rs`, `skynet-probe` | Read-only global/version enumeration; fails closed on absent protocols |
| Capture | `CaptureBackend` (`crates/skynetd/src/capture/mod.rs`) | `toplevel.rs` (primary), `screencopy.rs` (monitor fallback), `portal.rs` (experimental ScreenCast via `xdg-desktop-portal` + `pipewiresrc`, not selected as default) |
| Input | `InputBackend` (`crates/skynetd/src/input/mod.rs`) | `pointer.rs` (`zwlr_virtual_pointer_v1`), `keyboard.rs` (`zwp_virtual_keyboard_v1` + xkbcommon), `coordinates.rs` (revalidation before every injection) |
| Compositor context | `crates/skynetd/src/context/hyprland.rs` | `hyprctl -j` + `.socket2.sock` event stream |
| Overlay & confirmation | `crates/overlay/` | GTK4 + `gtk4-layer-shell` (empty input region for annotations; separate preconnected `--confirm-fd 3` confirmation window) |
| Global stop | `crates/skynetd/src/stop.rs` | `hyprland_global_shortcuts_manager_v1` (`skynet:stop`) + `skynet-stop` CLI socket |

## 3. Why GNOME, KDE, and Other wlroots Compositors Are Unsupported

| Target | Capture | Input | Status |
| --- | --- | --- | --- |
| **GNOME (Mutter)** | Portal ScreenCast (experimental in `portal.rs`) | No `zwlr_virtual_pointer` / `zwp_virtual_keyboard`; requires `RemoteDesktop` + `libei` backend | **Unsupported** |
| **KDE (KWin)** | Portal ScreenCast (experimental) | Requires `RemoteDesktop` + `libei` backend (not implemented) | **Unsupported** |
| **Other wlroots (Sway, River, etc.)** | `zwlr_screencopy_manager_v1` possible; no `hyprland_toplevel_export_manager_v1` | `zwlr_virtual_pointer`/`zwp_virtual_keyboard` may exist; global stop and window-context event source differ | **Unsupported / unverified** |
| **X11** | None | None | **Explicitly out of scope** (no X11 fallback) |

> Portal ScreenCast capture alone does **not** satisfy the second-compositor
> milestone. Both capture and closed-loop absolute input with coordinate
> verification must pass on the target compositor/VM.

## 4. Requirements for Adding a Second Compositor

1. Implement a `CaptureBackend` (focused window or portal ScreenCast) returning
   sealed `memfd` frames with accurate logical/pixel geometry, scale, transform,
   and freshness semantics.
2. Implement a compositor context adapter supplying window identity, focus,
   workspace, monitor layout, and invalidation events (replacing `hyprctl`/`.socket2.sock`).
3. Implement an `InputBackend` (native Wayland protocol or reviewed
   `RemoteDesktop`/`libei` backend) with:
   - Finite normalized coordinate mapping and pre-injection geometry revalidation.
   - `InputGuard` release-on-cancel/exit/error and bounded drag slices (`<= 10 ms`).
   - Verified cleanup on `SIGKILL` (compositor teardown or independent supervisor).
4. Implement an independent global-stop trigger outside SkyNet's own virtual
   keyboard path.
5. Add compatibility fixtures under `tests/compatibility/`, update
   `scripts/check-portability`, and run the closed-loop click/type/scroll and
   mixed-scale coordinate checks inside an isolated session/VM (`p95 <= 2 px`
   error, zero wrong-monitor injections).
6. Update [compatibility.md](compatibility.md) and amend `ROADMAP.md` only with
   measured evidence.

## 5. Policy on Privileged Input Helpers (`/dev/uinput`)

No `/dev/uinput` rule, `input` group membership, or helper binary is shipped.
SkyNet will **never** silently fall back to `uinput` or run `skynetd` as root.

If a future compositor lacks usable native or `libei` injection, a helper
(`crates/input-helper/`) requires a **separate ADR and threat model** before
implementation covering:

- Dedicated unprivileged identity and separate systemd unit (`PrivateDevices=no`
  + `DeviceAllow=/dev/uinput rw`).
- Authenticated IPC bound to daemon identity (cannot impersonate `skynetd` or
  bypass daemon policy/confirmation gates; cross-UID/session access denied).
- Target/geometry revalidation, rate limits, `InputGuard` release, and forced
  crash cleanup tests.

## 6. Known Hyprland Implementation Notes

- **Initial-center pointer drop:** Hyprland drops the first `motion_absolute` of
  a fresh virtual pointer when it lands on the resting cursor position
  (`(0.5, 0.5)`). `crates/skynetd/src/input/mod.rs` emits a 1-unit settle nudge
  (`prime_nudge_coord`) before the first `motion_absolute`.
- **Keyboard release on `SIGKILL`:** forced-death key release relies on
  Hyprland's `input.virtualkeyboard.release_pressed_on_close = true` plus
  supervisor verification.
- **Unicode/layout limits:** typing uses explicit xkbcommon keymaps (default
  `us`). Unsupported characters fail closed with `unsupported_character` before
  any partial input; arbitrary Unicode/IME and clipboard fallback are not
  claimed.
