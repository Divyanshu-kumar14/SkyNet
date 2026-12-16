# Vendored Wayland protocol XML

These files are unmodified copies of the pinned upstream protocol definitions
used to generate SkyNet's Wayland bindings (`wayland-scanner`) and as the
authoritative wire contract. Do not derive protocols from installed C++ headers
or regenerate them from a different revision without updating this table.

## Sources

| Vendored file | Upstream repository | Pinned commit | Upstream path | SHA-256 |
|---|---|---|---|---|
| `wlr-screencopy-unstable-v1.xml` | https://gitlab.freedesktop.org/wlroots/wlr-protocols | `1106a4a1c57562ddd438c547da4c0d6dc150d624` | `unstable/wlr-screencopy-unstable-v1.xml` | `131b8f9b4aad0c8a9cf705e90d2a1511a5ca0c477637fd3400cf1cc4fa963fb8` |
| `wlr-virtual-pointer-unstable-v1.xml` | https://gitlab.freedesktop.org/wlroots/wlr-protocols | `1106a4a1c57562ddd438c547da4c0d6dc150d624` | `unstable/wlr-virtual-pointer-unstable-v1.xml` | `3ff6d540be0bc5228195bf072bde42117ea17945a5c2061add5d3cf97d6bb524` |
| `virtual-keyboard-unstable-v1.xml` | https://github.com/smithay/wayland-rs | `daec126cd569882c96e59b0579bf3bf3de9f221f` | `wayland-protocols-misc/protocols/virtual-keyboard-unstable-v1.xml` | `7ad7870003ecd592cae47dc19d277a609b7f18fd7b7be012623cf3225a7294f5` |
| `hyprland-toplevel-export-v1.xml` | https://github.com/hyprwm/hyprland-protocols | `825b71324c8b1b49ef138d2e059e60c87bbe758c` | `protocols/hyprland-toplevel-export-v1.xml` | `2b8e16da22df333494b616a2c83394dcc9aac04405da535126d68106786441ad` |
| `hyprland-global-shortcuts-v1.xml` | https://github.com/hyprwm/hyprland-protocols | `825b71324c8b1b49ef138d2e059e60c87bbe758c` | `protocols/hyprland-global-shortcuts-v1.xml` | `00a2f728602c160cdaf67a5be61d1a503fcc0d95323456dbb2a6fa83b299d915` |

`virtual-keyboard-unstable-v1.xml` is not present in `wlr-protocols` at its
pinned commit; the Rust crate `wayland-protocols-misc` (from `wayland-rs`)
ships the orphan protocol definition, so that crate's upstream is the pinned
source.

## License notices

- **wlr-protocols** (`wlr-screencopy-unstable-v1.xml`,
  `wlr-virtual-pointer-unstable-v1.xml`): each XML file embeds its MIT-style
  permission notice in its `<copyright>` block (Simon Ser, Andriy Yngvason,
  Josef Gajdusek). The upstream repository does not ship a separate LICENSE
  file; the embedded notice is the license.
- **wayland-rs** (`virtual-keyboard-unstable-v1.xml`): the XML file embeds its
  MIT-style permission notice in its `<copyright>` block (Kristian Høgsberg,
  Intel Corporation, Collabora Ltd., Purism SPC). The repository license is
  MIT; see `LICENSE-wayland-rs.txt`. The `wayland-protocols-misc` crate
  metadata also declares `MIT`.
- **hyprland-protocols** (`hyprland-toplevel-export-v1.xml`,
  `hyprland-global-shortcuts-v1.xml`): BSD-3-Clause, see
  `LICENSE-hyprland-protocols.txt`. The XML files embed the same BSD-3-Clause
  notice in their `<copyright>` blocks.

## Verification

Re-hash the vendored files before updating bindings:

```sh
sha256sum proto/xml/*.xml
```
