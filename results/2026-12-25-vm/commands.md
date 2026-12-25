# 2026-12-25 Omarchy VM

Source `69aac6c` on `main`. The guest booted from a fresh disposable
overlay using `/home/rtx/skynet-vm/vmctl.py start`. It had Omarchy 4.6.3,
kernel 7.3.10-6-omarchy, Python 3.14.10, Hyprland 0.57.2-12.1 and a virtio
render node. The base image, host Wi-Fi and host audio were left untouched.
The SSH connection used the disposable guest key, with agent forwarding and
other SSH forwardings disabled. Only tracked source was copied.

## Source baseline

```sh
git archive --format=tar -o /tmp/skynet-vm-source.tar 69aac6c
# Stream archive over SSH into ~/SkyNet using tar -xf -.
sudo pacman -S --needed --noconfirm rust
cd ~/SkyNet
uv sync --frozen
cargo build --workspace --locked
./scripts/check
```

The package manager installed Arch Rust 1.100.1. `uv sync --frozen` and
`cargo build --workspace --locked` both exited 0. Each was inadvertently
started twice. Both standalone runs exited 0 as well. `./scripts/check`
exited 2. Its lockfile, Rust formatting, build, Clippy, Rust tests, Ruff and
mypy steps completed. The final pytest command failed at collection with
`PermissionError` on `packaging/pkg` after the overlapping makepkg run
created its restricted staging tree. The full baseline was not rerun.
[Recorded output](baseline.log).

## Task 19 clean install

- `cd ~/SkyNet/packaging && makepkg --noconfirm` exited 0 and built
  both split packages. The main package installed with `pacman -U`. The
  broker was absent after core installation. Its separate package listed
  an explicit launcher and a unit template under `/usr/share/skynet/cloud`.
  After separate installation the user manager reported `not-found` for
  enablement and `inactive` for activity, both exit 4.
- `systemd-analyze --user verify` exited 0 for the three installed user
  units and the broker template. The guest seat ran Hyprland 0.57.2 on
  `seat0`, session 1, VT 1. After importing its session variables, the
  installed daemon and agent ran as PIDs 18451 and 18466. Their status
  commands returned 0, with an actionable daemon and idle agent.
  `skynet --version` reported 0.1.0.
- `skynet doctor --report` exited 0, with one warning before service
  startup and all six checks passing after startup in structured-only
  mode. `skynet doctor --services --report` exited 1 because the model
  socket was unhealthy. `skynet-setup-models --dry-run` and
  `skynet-model-check --self-test` passed. Actual model preflight exited 1
  after validating the manifest and reporting a missing model directory,
  absent NVIDIA/CUDA support, and missing llama.cpp runtime. The installed
  model unit accepted its start request, then its process exited 1 and
  entered auto-restart. The health curl exited 7. The guest had a virtio
  render node and neither `/dev/nvidia0` nor the NVIDIA kernel module.
  No pinned weights, projector or llama.cpp build were installed or
  tested. Model setup, model health and packaged visual smoke are **BLOCKED**.
- Unprivileged `pacman -Qk skynet skynet-cloud-broker` initially exited
  1 with 24 inaccessible protocol paths. The source archive was unpacked
  under umask 077 and `cp -a` preserved its restricted modes. After
  adding `chmod -R a+rX "$share/proto"` in the package function,
  `makepkg --repackage --force --noconfirm` succeeded. Reinstalling over
  the original package retained existing restricted directories, so both
  packages were removed using `pacman -R --noconfirm skynet-cloud-broker
  skynet` and installed separately again. The new install had mode 0755
  schema directories and mode 0644 action schema. Unprivileged
  `pacman -Qk` exited 0 with zero missing files in both packages.
  Isolated Python loaded installed intents, the action schema and the
  model manifest from the private runtime. Both installed services started
  again and reported active.
- `namcap` was unavailable. makepkg warned that
  `usr/share/licenses/skynet/runtime.txt` references the build source
  directory. The repackage also printed a fakeroot diagnostic and
  completed with exit 0. The clean-install GREEN gate remains open.

[Initial package and service log](package.log),
[repackage and in-place reinstall log](package-retest.log),
[uninstall and clean reinstall log](package-reinstall.log).

Tasks 16, 17 and 15 were deferred. Start a disposable overlay again and
use the [VM runbook](../../docs/security.md#disposable-vm-runbook) for
Task 16. For Task 17, `tasks/setup/runtime.py` still returns
`requires_snapshot_vm` for T03/T04. For Task 15, use the
[deployed trace procedure](../../docs/threat-test-matrix.md#ten-minute-capture-and-separate-file-audit) after
installing tcpdump and strace in the guest. A CUDA-capable guest or
dedicated disposable machine with the pinned runtime and model artifacts
is required for the unresolved GPU-dependent checks.
