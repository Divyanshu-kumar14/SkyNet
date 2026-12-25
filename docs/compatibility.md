# Compatibility

| Environment | Capture | Input and stop | Status |
|---|---|---|---|
| Hyprland 0.57.2 on Arch | Toplevel export and screencopy | Virtual pointer, virtual keyboard and global shortcuts | Nested fixture tested |
| Hyprland missing virtual keyboard or pointer | Probe only | Disabled | Unsupported |
| Portal ScreenCast | Consent and stream tests | Requires independent native support | Experimental |
| GNOME, KDE and other compositors | Unverified | Unverified | Unsupported |

Use `skynet doctor --report` to collect redacted diagnostics. From a checkout, `scripts/check-portability --self-test` exercises the recorded profiles. Run `scripts/check-portability` in a live session for a read-only registry check. The second-compositor milestone requires a verified capture and input loop. No privileged input helper is installed.
