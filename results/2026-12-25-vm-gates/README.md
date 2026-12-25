# 2026-12-25 VM & Host Release-Gate Verification

Source `b61a5b1` on `main` (includes sensitive-worker hardening `1353789` and VM-gated `T03`/`T04` lane `b61a5b1`). Guest ran a fresh throwaway Omarchy 4.6.3 overlay (`kernel 7.3.10-6-omarchy`, `Hyprland 0.57.2`, virtio render node, no `/dev/nvidia0`).

## Verified PASS

- **Task 19 (CPU / package / service / isolation)** — [task19-build.log](task19-build.log), [task19.log](task19.log)
  - Split packages built cleanly (`skynet` 112M, `skynet-cloud-broker` 11K) with **0 `$srcdir` warnings**.
  - Unprivileged `pacman -Qk`: `skynet` `3021/3021` files (broker absent on core install); `skynet-cloud-broker` `7/7` files (`not-found` / `inactive`).
  - `systemd-analyze --user verify` exited `0` for all 4 units.
  - Live `skynetd.service` (PID `11145`) and `skynet-agent-local.service` (PID `11159`) started cleanly in **distinct loopback-only `PrivateNetwork=yes` namespaces** (`net:[4026532327]`, `net:[4026532564]`, zero non-local routes).
  - Live `LimitCORE=0` / `Max core file size: 0 / 0`, `skynetd attest-hardening --json` reported `dumpable=0, rlimit_core=0/0`, `NoNewPrivs=1`, `Seccomp=2`, `CapEff=0`, `/proc/$pid/{environ,mem}` owned by `root:root`.
  - Non-default `XDG_STATE_HOME=/tmp/skynet-alt-state`: `ok: true`, `hardening: pass`.
- **Task 15 (deployed probes)** — [task15.log](task15.log)
  - `60 s` `tcpdump` + `strace` probe (all 4 observers exited `124`): `0` restarts, `0` drops, `0` outbound packets, `0` image-suffix opens in strace. *(60 s status-workload probe only — NOT the full 660 s visual+audio capture.)*
  - Live `SIGABRT` on both running services: `0` coredump files (`coredumpctl list`: `No coredumps found`) despite piped `kernel.core_pattern = |/usr/lib/systemd/systemd-coredump ...`.
  - Live `LimitMEMLOCK=4096` drop-in applied and verified in `/proc/$pid/limits`.
  - Swap: `/dev/zram0` (`5.8G`, `backing_dev: none`).
- **Task 16 (live seat subset)** — [task16.log](task16.log)
  - Real `loginctl lock-session 1` paused `skynetd` immediately (`"paused":"lock"`, `"healthy":false`).
  - Real `loginctl unlock-session 1` did **not** auto-resume.
  - Explicit `skynetd resume` recovered cleanly (`"paused":null`, `"healthy":true`).
  - Stopping `skynet-agent-local.service` kept `skynetd` alive and healthy (`active_connections: 0`).
- **Task 17 (`T03`/`T04` gate)** — [task17-vm-lane.log](task17-vm-lane.log)
  - Inside KVM guest with `SKYNET_VM_FIXTURE_LANE=1`, `_vm_lane_enabled()` returned `True` and pinned isolated fixture scripts only (never `/usr/bin/nmcli` or `/usr/bin/wpctl`).

## Failures & Open Blockers (Unvarnished)

1. **Host Task 17 baseline regressions discovered (`be6b8a8` merge):**
   - `t01-open-firefox`: `0/5` — `adapter.launch` cancelled after `active_workspace=3` with `focus_check:stale_target`.
   - `t02-controlled-terminal`: `0/5` — `policy_denied: executable_not_allowlisted` (`program_argv` check rejects non-empty argv when only bare `--allowed-executable` is passed).
   - `t05-screenshot`: `0/5` — `policy.decision: deny, stale_target` (`checked_focus` requires `active_window` even for `/usr/bin/grim`).
   - `t12, t15, t16, t17, t19`: `0/25` — `policy_denied: target_not_allowed` (`tasks/setup/runtime.py` does not register `dev.skynet.fixture` for `tasks.setup.gui`).
   - `t13, t14, t18`: `0/15` — `stale_target`.
   - *(Previously verified green: `t20: 5/5`, `t06: 5/5`, `t07: 10/10`, `t08: 5/5`, `t09: 5/5`, `t11: 5/5`; `t10: 0/5`.)*
2. **Hard physical-hardware blockers:**
   - **Task 19 packaged GPU visual smoke:** **BLOCKED** — virtio guest lacks `/dev/nvidia0`, pinned `llama.cpp`, and model weights.
   - **Task 16 physical dual-display unplug:** **BLOCKED** — requires a dedicated machine with 2 physical displays.
3. **Remaining Task 15 / 16 / 17 sub-items:**
   - Full `660 s` `tcpdump`+`strace` capture under active visual + audio workload (not just `60 s` status workload).
   - Omarchy base image has `/crypto_keyfile.bin` (passwordless LUKS unlock weakens disk-at-rest).
   - `skynetd attest-hardening` probes only 1 page (`4096 B`), so `ulimit -l 4` still returned `sensitive_mlock_ok: true` (should probe frame-sized buffer, e.g. `8 MiB`).
   - `skynet doctor` reports `skynet-cloud-broker.service` missing/sandbox warnings on a clean core install where the optional broker is intentionally inactive.
   - `uv-build` version warning during `makepkg` (`uv-build>=0.12.17,<0.13.0` vs guest `uv 0.13.12`).
   - `skynetd status` kept `desktop_actionable: true` while `paused: "lock"` (`healthy: false`).
   - `agent/skynet_agent/router.py` has no route for `T03`/`T04` fixture instructions yet.
   - Task 16 `systemctl suspend` wake, 2-VT `loginctl activate`, and mid-drag `skynet-agent-local` stop were not yet exercised live in this pass.
