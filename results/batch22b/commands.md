# Batch 22B evaluation evidence

The release-binary legacy host sweep ran on 2026-12-27 local time from `main`
(`1b4258c` plus the Batch 22B uncommitted working tree changes). All host worker
binaries were built with `cargo build --release --locked -p skynetd -p skynet-overlay -p fixture-gui`.

| Release Binary | SHA-256 |
|---|---|
| `skynetd` | `b9205addfd355f6589e5bcaac77b52d5da46dc7a8c155c39afa1cca1558af3e7` |
| `skynet-overlay` | `0dbab9e6085ef14d59e1719d9c75117413eda13be2a100e2c8e7765c874e8463` |
| `fixture-gui` | `ceb670db331ae9ee5e5f151e0ebb1675658f4b0f7539b6a352f4f16a1007dc3b` |
| `skynet-capture` | `3fefe98c4b5fa3311d6bfbef86a32741041e824ef8381deb002881893ac082ac` |
| `skynet-input` | `a30a197fedb6d0e21edd723232da7938a0284d9bb2e5cc8ae319d26447c6176e` |
| `skynet-probe` | `69e581e4f5705d714c83c3c6806a01c2484d8db40684d49467638a5c9b0e2faf` |
| `skynet-stop` | `f28cc1d3b4052d7a175a61177496119e9a79086f778e2f34952628ef2e103901` |

## Host sweep

Host: RTX 3050 6GB Laptop GPU, NVIDIA driver `620.85.02`, kernel
`7.4.0-1-cachyos-bore`, Hyprland `0.57.2`, Python `3.14.10`, pinned
`GUI-Owl-1.5-4B-Instruct` (`llama.cpp` `v1.2.0@7b923e60af99239b876f33c192b736623ab573cf`,
`--image-max-tokens 704 -c 8192 -ngl 99 -np 1`, peer runtime and artifact
SHA-256s verified: weights `8e1793b6...`, projector `b705d940...`). Starting GPU
temperature: `51.00 C`; end sample: `50.97 C`; post-sweep idle: `49.38 C`.

```sh
cargo build --release --locked -p skynetd -p skynet-overlay -p fixture-gui
export SKYNET_EVAL_BUILD_PROFILE=release
export SKYNET_EVAL_MODEL_SOCKET="/run/user/$(id -u)/skynet/llama.sock"
./scripts/eval --suite tasks --runs 5 --out /tmp/skynet-b22b-legacy
uv run --frozen python -m skynet_agent.eval.suite_report --suite legacy \
  results/batch22b/legacy.json --out /tmp/b22b-legacy-report.json
uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md
```

[Legacy raw result](legacy.json) records `89/90` observed passes across `100`
planned slots (`10` reserved VM slots reported `unavailable:requires_snapshot_vm`),
`0` manual rescues, `207` independent policy approvals, `212` executed actions,
`77` model calls (`155,619` prompt / `3,910` completion tokens, `77/77` reported),
and whole-device VRAM peak `4,422 MiB` over `627` 1-second samples (`0` errors).
Latency (`n=90`): `p50 2,492.051 ms` (95% bootstrap `2,400.816–2,556.329`),
`p95 9,756.806 ms` (`7,649.953–10,184.495`), `p99 10,326.121 ms`
(`9,886.714–10,326.121`).

Per-task breakdown:

- `5/5`: `t01`, `t02`, `t05`, `t06`, `t07` (`atspi`), `t08`, `t09` (`atspi`),
  `t10` (`atspi`), `t11`, `t12` (`atspi`), `t13`, `t15`, `t16`, `t17` (`atspi`),
  `t18`, `t19`, `t20` (`rejected`).
- `4/5` (flaky): `t14-rename` — run 3 failed with `ask_user: repeated_no_state_change`
  (`3` model calls, `3` executed actions, `2` no-effect actions, `last_rename: null`).
- `0/5` (VM lane required): `t03-wifi-fixture`, `t04-volume-fixture`.

`suite_report --suite legacy` exited `1` (`status: "BLOCKED"`) with reasons:
`incomplete_five_round_matrix`, `independent_end_state_failures`, and
`legacy_flake_at_or_above_5_percent` (`1/20 = 5.0%`, gate requires `< 5%`).

## Disposable KVM VM lane diagnosis (`t03-wifi-fixture`, `t04-volume-fixture`)

A fresh throwaway overlay of `/home/rtx/skynet-vm/base.qcow2` (Omarchy 4.6.3,
kernel `7.3.10-6-omarchy`, Hyprland `0.57.2`, QEMU `restrict=on` zero guest
network egress, `-m 3072`) reproduced the exact Batch 20 failure:

- Host `/home/rtx/.local/bin/qemu-system-x86_64` supports only `-display none`
  and does not include `virtio-vga-gl` / virgl.
- Inside the guest, `virtio_gpu` `renderD128` (`crw-rw-rw-`) rejects
  `DRM_IOCTL_MODE_CREATE_DUMB` with `Permission denied`, causing Aquamarine to
  log `GBM: Failed to allocate a GBM buffer: bo null` and expose `WAYLAND-1`
  with `width=0, height=0`.
- Tested inside the throwaway overlay and ruled out:
  - removing `/dev/dri/renderD128` (`CBackend::create() failed!`, exit `-6`),
  - `LIBGL_ALWAYS_SOFTWARE=1`, `GALLIUM_DRIVER=llvmpipe`, `MESA_LOADER_DRIVER_OVERRIDE=kms_swrast`,
    `AQ_NO_ATOMIC=1`, `AQ_NO_MODIFIERS=1`, and calling `setup_monitors()` (`HEADLESS-1` also `width=0`),
  - binding `card1` alongside `renderD128` (top-level guest Hyprland holds DRM master),
  - loading `vkms` (`card0`) and testing `AQ_DRM_DEVICES=/dev/dri/card0` (exit `-6`)
    and `AQ_DRM_DEVICES=/dev/dri/card0:/dev/dri/renderD128` (`width=0, height=0`).

The VM was shut down cleanly and the throwaway overlay removed. On a VM host
with `virtio-vga-gl` / virgl or GPU passthrough:

```sh
SKYNET_VM_FIXTURE_LANE=1 SKYNET_EVAL_BUILD_PROFILE=release ./scripts/eval \
  --suite tasks --task t03-wifi-fixture --task t04-volume-fixture --runs 5 \
  --out /tmp/skynet-b22b-vm
```
