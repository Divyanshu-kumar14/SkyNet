# Compatibility

| Environment | Capture | Input and stop | Status |
|---|---|---|---|
| Hyprland 0.57.2 on Arch | Toplevel export and screencopy | Virtual pointer, virtual keyboard and global shortcuts | Nested fixture tested |
| Hyprland other versions | Protocol-checked | Protocol-checked | Unverified |
| Hyprland missing virtual keyboard or pointer | Probe only | Disabled | Unsupported |
| Portal ScreenCast | Consent and stream tests | Requires independent native support | Experimental |
| GNOME, KDE and other compositors | Unverified | Unverified | Unsupported |

## Tested runtime baseline

| Component | Baseline | Notes |
|---|---|---|
| Python | `>=3.14, <3.15` | Private locked runtime in `/usr/lib/skynet/agent/` |
| GPU (optional VLM) | RTX 3050 6GB, NVIDIA driver `620.85.02` | `>= 5120 MiB` VRAM recommended for default 4B VLM; structured tasks need no GPU |
| Local VLM runtime | `llama.cpp` `v1.2.0@7b923e60af99239b876f33c192b736623ab573cf` | User-built separately; exact commit verified before launch |
| Bundled third-party notices | `/usr/share/licenses/skynet/THIRD-PARTY-NOTICES.md` | Includes PyAV `av.libs/` codec disclosure (`LGPL-3.0` FFmpeg, `x264`, `x265`) |

Use `skynet doctor --report` to collect redacted diagnostics. From a checkout, `scripts/check-portability --self-test` exercises the recorded profiles. Run `scripts/check-portability` in a live session for a read-only registry check. The second-compositor milestone requires a verified capture and input loop. No privileged input helper is installed.
