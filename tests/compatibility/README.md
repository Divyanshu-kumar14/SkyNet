# Compatibility fixtures

These files are host-safe fixtures for `scripts/check-portability --self-test`
and `scripts/check-portability --profile PATH`. They are **synthetic test
data**, not a claim that a second compositor backend, portal backend or
privileged input helper is implemented. SkyNet in this tree supports only the
native Hyprland 0.57.2 capture and input path described in `docs/porting.md`.

## Files

- `hyprland-0.57.2-supported.json`: recorded actual Hyprland 0.57.2 protocol
  versions from the pinned compositor (`hyprland_toplevel_export_manager_v1`
  v2, `zwlr_screencopy_manager_v1` v3, `zwlr_virtual_pointer_manager_v1` v2,
  `zwp_virtual_keyboard_manager_v1` v1,
  `hyprland_global_shortcuts_manager_v1` v1). This is the only supported
  profile.
- `gnome-unsupported.json`: unsupported compositor profile. It must fail with
  `unsupported_compositor` before any action, without an automatic `uinput`
  fallback.
- `hyprland-missing-keyboard.json`: Hyprland without
  `zwp_virtual_keyboard_manager_v1`. It must fail with `missing_native_input`
  before any action.
- `portal-capture-only.json`: capture protocols present but native input
  protocols absent. Portal ScreenCast capture alone does not satisfy input and
  must fail with `missing_native_input`; no `uinput` fallback is allowed.
- `helper-boundary-cases.json`: synthetic helper requests that must all be
  denied by default: native-daemon impersonation, authenticated-IPC bypass,
  cross-UID, cross-session, automatic `uinput` fallback, missing dedicated
  identity/unit/target policy, daemon UID conversion, and even compliant
  metadata because no helper is implemented.

## Commands

```bash
./scripts/check-portability --self-test
./scripts/check-portability --self-test --json
./scripts/check-portability --profile tests/compatibility/gnome-unsupported.json
./scripts/check-portability --profile tests/compatibility/hyprland-missing-keyboard.json
./scripts/check-portability
```

`--profile` fixtures are read-only evaluations; they never contact a
compositor, bind a Wayland protocol or inject input. A live check additionally
requires the pinned Hyprland session and a built `skynet-probe` binary.

## Adding a fixture

Only add a new supported profile after a measured backend implementation and
the closed-loop gate in `docs/porting.md` have passed. Record the actual
compositor version/commit and literal Wayland protocol names/versions, not a
distribution name alone. Fixture changes must not weaken the fail-before-action
or no-implicit-`uinput` assertions.
