# SkyNet VM & Real-Seat Release Gates Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close every locally and VM-verifiable blocker across Tasks 15, 16, 17, and 19 on a clean disposable Omarchy 4.6.3 VM overlay, while explicitly separating the two physical-hardware limits that cannot be attested on a single-GPU virtio QEMU guest.

**Architecture:** Fix missing code prerequisites on the host first (sensitive-worker `PR_SET_DUMPABLE(0)` / `RLIMIT_CORE=0` / `mlock` attestation + `LimitCORE=0` units, and an explicit VM-guarded `T03`/`T04` runner lane), measure the remaining `T12–T19` visual tasks on the host RTX 3050, then boot fresh disposable overlays from `/home/rtx/skynet-vm/base.qcow2` to execute Task 19 (CPU/package/service/isolation), Task 15 (`tcpdump`/`strace`/swap/core-dump), Task 16 (live seat/lock/VT/suspend/crash), and Task 17 (`T03`/`T04` snapshot lane).

**Tech Stack:** Rust 1.100.1 (`skynetd`, `rustix`, `serde_json`, `zbus`), Python 3.14 (`uv`, `pytest`, `mypy`, `ruff`), systemd user units, QEMU/KVM Omarchy 4.6.3 (`/home/rtx/skynet-vm/vmctl.py`), Hyprland 0.57.2, `pacman`/`makepkg`, `tcpdump`, `strace`, `llama.cpp` (`gui-owl-1.5-4b-instruct` on host RTX 3050).

**Spec:** [IMPLEMENTATION.md](../../IMPLEMENTATION.md#L400-L515), [docs/security.md](../../docs/security.md#L271-L442), [docs/threat-test-matrix.md](../../docs/threat-test-matrix.md#L314-L424).

## Global Constraints

- Work from clean `origin/main` at `611bd63` (`backup/pre-reconcile-4dee027` stays untouched).
- Never touch host Wi-Fi, host PipeWire/audio, host seat lock/suspend, or real credentials.
- Never transfer secrets, developer caches (`~/.cargo`, `~/.local/share/uv`), or SSH agent forwarding into the VM; copy tracked source via `git archive` only.
- VM runs always use a throwaway overlay via `/home/rtx/skynet-vm/vmctl.py start` (never `--persistent` unless intentionally promoting a documented base change).
- Keep hardware reality explicit: host has 1× NVIDIA RTX 3050 6GB Laptop GPU (Optimus, driver `620.85.02`), `tcpdump`/`strace` are **not** installed on host, and `/home/rtx/skynet-vm/base.qcow2` (`5.1G`) has a virtio render node, **no** `/dev/nvidia0`, and passwordless LUKS unlock (`/crypto_keyfile.bin` in UKI).
- Unavailable hardware gates remain marked **BLOCKED** — never faked, skipped as passes, or substituted silently.
- Regenerate `RESULTS.md` from committed JSON outputs; never hand-edit headline numbers.

## Review Focus

1. Piped `kernel.core_pattern` (e.g. `systemd-coredump`) bypasses `LimitCORE=0` alone — Task 1 enforces in-process `PR_SET_DUMPABLE(0)` and asserts `PR_GET_DUMPABLE == 0` in the deployed attestation command.
2. `LimitMEMLOCK=4096` returning `ENOMEM` on `mlock` must decline sensitive-mode capture and trigger manual handoff instead of copying pixels into unlocked memory — Task 1 tests this explicitly.
3. `T03`/`T04` VM lane accidentally running on the developer host must abort immediately — Task 2 gates it on `systemd-detect-virt --vm` + `SKYNET_VM_FIXTURE_LANE=1` + isolated fixture state assertions (`host_touched != True`).
4. Passwordless LUKS UKI (`/crypto_keyfile.bin`) and `zram` swap backing in the Omarchy VM weaken disk-at-rest guarantees — Task 5 inspects `swapon`, `lsblk`, `/sys/block/zram*/backing_dev`, and `cryptsetup status`, reporting exact backing and explicitly flagging passwordless unlock.
5. `tcpdump`/`strace` 10-minute captures missing dynamically spawned child PIDs or masked by a unit restart (`NRestarts > 0`) — Task 5 checks pre/post `MainPID`, `NRestarts`, `cgroup.procs`, and `rc=124` (expected 660 s timeout) across every worker.

---

### Task 1: Sensitive-Worker Hardening & Startup Attestation (Task 15 Code Prerequisite)

**Files:**
- Create: `crates/skynetd/src/hardening.rs`
- Modify: `crates/skynetd/src/lib.rs`, `crates/skynetd/src/main.rs`
- Modify: `config/skynetd.service`, `config/skynet-agent-local.service`, `config/llama-server.service`
- Modify: `agent/skynet_agent/service.py`, `agent/skynet_agent/doctor.py`
- Test: `crates/skynetd/tests/hardening.rs`, `tests/security/test_lock_crash.py`, `agent/tests/test_doctor.py`

**Interfaces:**
- Produces (Rust, `crates/skynetd/src/hardening.rs`):
  - `pub struct SensitiveAttestation { pub dumpable: i32, pub rlimit_core_soft: u64, pub rlimit_core_hard: u64, pub memlock_soft: u64, pub memlock_hard: u64, pub sensitive_mlock_ok: bool }`
  - `pub fn apply_sensitive_hardening() -> Result<SensitiveAttestation, io::Error>` — calls `prctl(PR_SET_DUMPABLE, 0)`, sets `RLIMIT_CORE = (0, 0)`, reads `PR_GET_DUMPABLE`, `RLIMIT_CORE`, `RLIMIT_MEMLOCK`.
  - `pub fn try_lock_sensitive_buffer(bytes: usize) -> Result<bool, io::Error>` — attempts bounded `mmap` + `mlock`; returns `Ok(false)` on `ENOMEM` without touching pixel contents.
- Produces (CLI): `skynetd attest-hardening --json` printing serialized `SensitiveAttestation` after applying hardening (and `skynet doctor --report` reporting unit `LimitCORE` and `sensitive_attestation` status).
- Produces (systemd): `LimitCORE=0` added to `[Service]` in `config/skynetd.service`, `config/skynet-agent-local.service`, and `config/llama-server.service`.

- [ ] **Step 1: Write failing tests**
  - In `crates/skynetd/tests/hardening.rs`:
    - `apply_sensitive_hardening_sets_non_dumpable_and_zero_core` — asserts `dumpable == 0`, `rlimit_core_soft == 0`, `rlimit_core_hard == 0`.
    - `try_lock_sensitive_buffer_declines_when_memlock_too_small` — forks a child, sets `RLIMIT_MEMLOCK = (4096, 4096)`, calls `try_lock_sensitive_buffer(8 * 1024 * 1024)`, asserts `Ok(false)`.
    - `skynetd_attest_hardening_cli_reports_json` — runs `skynetd attest-hardening --json`, parses JSON, asserts `dumpable == 0` and `rlimit_core_hard == 0`.
  - In `tests/security/test_lock_crash.py`:
    - `test_local_units_disable_core_dumps` — asserts `unit.get("LimitCORE") == ["0"]` for `skynetd.service`, `skynet-agent-local.service`, and `llama-server.service`.
  - In `agent/tests/test_doctor.py`:
    - `test_doctor_reports_hardening_attestation_status` — mocks `skynetd attest-hardening --json` output and asserts `checks["hardening"]["status"]` is `"pass"` when `dumpable == 0` and `rlimit_core_hard == 0`, `"fail"` otherwise.
- [ ] **Step 2: Run tests to verify RED**
  - Run: `cargo test --locked -p skynetd --test hardening && UV_CACHE_DIR=/tmp/skynet-uv-cache uv run --frozen pytest -q tests/security/test_lock_crash.py::test_local_units_disable_core_dumps agent/tests/test_doctor.py::test_doctor_reports_hardening_attestation_status`
  - Expected: FAIL (`hardening` module/binary subcommand missing, `LimitCORE` missing).
- [ ] **Step 3: Implement `hardening.rs`, wire into `skynetd::main` (`serve` startup + `attest-hardening --json`), add `LimitCORE=0` to the 3 local units, and add `PR_SET_DUMPABLE(0)` + `RLIMIT_CORE=(0,0)` startup call in `agent/skynet_agent/service.py` plus doctor check in `agent/skynet_agent/doctor.py`**
  - Use `libc` (or direct `rustix` `process` / `mm` APIs — verify no unnecessary new dependency if `rustix` already exposes `set_dumpable_behavior`, `setrlimit`, `mlock`).
  - Keep `apply_sensitive_hardening()` strictly opt-out-free for `skynetd serve` and `skynet-agent-local` service startup; fail closed if `PR_GET_DUMPABLE != 0`.
- [ ] **Step 4: Run targeted tests + `./scripts/check`**
  - Run: `cargo test --locked -p skynetd --test hardening && UV_CACHE_DIR=/tmp/skynet-uv-cache ./scripts/check`
  - Expected: exit `0`.
- [ ] **Step 5: Commit**
  - `git add crates/skynetd/src/{hardening,lib,main}.rs crates/skynetd/tests/hardening.rs config/{skynetd,skynet-agent-local,llama-server}.service agent/skynet_agent/{service,doctor}.py agent/tests/test_doctor.py tests/security/test_lock_crash.py`
  - `git commit -m "feat(security): enforce and attest non-dumpable zero-core worker hardening"`

---

### Task 2: Opt-In Disposable-VM Lane for `T03`/`T04` (Task 17 Prerequisite)

**Files:**
- Modify: `tasks/setup/runtime.py:155-175`
- Test: `agent/tests/eval/test_runner.py` (or `tasks/tests/test_runtime_vm_lane.py`)

**Interfaces:**
- Consumes: existing isolated CLIs `tests/fixtures/networkmanager/nmcli` and `tests/fixtures/pipewire/wpctl` and existing checkers `tasks/t03-wifi-fixture/check.py` / `tasks/t04-volume-fixture/check.py`.
- Produces: `run_task()` behavior when `scenario in {"networkmanager-isolated", "pipewire-isolated"}`:
  - Without `SKYNET_VM_FIXTURE_LANE=1` or when `systemd-detect-virt --vm` exits non-zero → returns `RunResult(task=task.id, errors=["requires_snapshot_vm"], environment=env)` unchanged.
  - With `SKYNET_VM_FIXTURE_LANE=1` **and** `systemd-detect-virt --vm` exiting `0` → runs the task through `skynetd` with `--allowed-executable` pinned strictly to the isolated fixture script (`tests/fixtures/networkmanager/nmcli` or `tests/fixtures/pipewire/wpctl`), **never** `/usr/bin/nmcli` or `/usr/bin/wpctl`, and runs `check.py` asserting `isolated: true` and `host_touched != true`.

- [ ] **Step 1: Write failing tests**
  - `test_t03_t04_refuse_outside_vm_even_with_env_flag` — mocks `systemd-detect-virt --vm` returning `1`, sets `SKYNET_VM_FIXTURE_LANE=1`, asserts `errors == ["requires_snapshot_vm"]`.
  - `test_t03_t04_refuse_without_env_flag_inside_vm` — mocks `systemd-detect-virt --vm` returning `0`, unsets `SKYNET_VM_FIXTURE_LANE`, asserts `errors == ["requires_snapshot_vm"]`.
  - `test_t03_t04_vm_lane_pins_fixture_executable_only` — asserts `--allowed-executable` points to `tests/fixtures/networkmanager/nmcli` / `tests/fixtures/pipewire/wpctl` and never `/usr/bin/*`.
- [ ] **Step 2: Run tests to verify RED**
  - Expected: FAIL (`runtime.py:160` always returns `requires_snapshot_vm`).
- [ ] **Step 3: Implement minimal `_vm_lane_enabled()` guard and fixture-executable wiring in `tasks/setup/runtime.py`**
- [ ] **Step 4: Run targeted tests + `./scripts/check`**
  - Expected: exit `0`.
- [ ] **Step 5: Commit**
  - `git commit -m "feat(eval): gate isolated T03/T04 VM lane behind systemd-detect-virt"`

---

### Task 3: Host RTX 3050 Baseline Sweep for Remaining Tasks (`T01, T02, T05, T20, T12–T19`)

**Files:**
- Output (untracked scratch first, commit sanitized JSON only after review): `results/2026-12-25-sweep/`

**Interfaces:**
- Consumes: host RTX 3050 (`gui-owl-1.5-4b-instruct`), `/tmp/skynet-cont-model-run`, `scripts/eval --worker <task>`.
- Produces: per-task `5`-run JSON results for `t01, t02, t05, t20, t12–t19` (combining with already-verified `t06: 5/5`, `t07: 10/10`, `t08: 5/5`, `t09: 5/5`, `t11: 5/5`, `t10: 0/5`).

- [ ] **Step 1: Run structured/deny baseline (`t01, t02, t05, t20` × 5, no GPU needed)**
  - Run via `./scripts/test-session --timeout 100 -- ./scripts/eval --worker <task>` × 5 each.
  - Expected: `20/20` passes (`t02` reports `htop_unavailable` only if `/opt/skynet-fixture/htop` absent — record honestly).
- [ ] **Step 2: Run visual remaining tasks (`t12–t19` × 5 = 40 runs on RTX 3050 via `/tmp/skynet-cont-model-run`)**
  - Record exact `success`, `errors`, `executed_actions`, `model_calls`, and any `action.result.detail` if `injection_suspended` fires.
  - Verify `llama-server` exits cleanly via `ps` / `nvidia-smi`.
- [ ] **Step 3: Triage failures honestly**
  - Separate daemon/harness bugs (fix + regression test) from 4B model limits (document honestly, never fudge fixtures).

---

### Task 4: Disposable Omarchy VM — Task 19 Clean-Install & Isolation Gate (CPU/Service Half)

**Files:**
- Evidence: `results/2026-12-25-vm-gates/task19.log`, `docs/security.md`

**Interfaces:**
- Consumes: fresh throwaway overlay from `/home/rtx/skynet-vm/vmctl.py start` + `git archive HEAD` (no secrets, no dev caches, SSH forwarding disabled).
- Produces: verified clean-install Arch package + unit + doctor + namespace-isolation evidence.

- [ ] **Step 1: Boot fresh overlay & transfer tracked `HEAD` source**
  - Run: `/home/rtx/skynet-vm/vmctl.py start`
  - Stream `git archive --format=tar HEAD` over SSH (`-o ForwardAgent=no -o ClearAllForwardings=yes`) into `~/SkyNet`.
- [ ] **Step 2: Build & clean-install split packages (single non-overlapping build)**
  - In guest: `sudo pacman -S --needed --noconfirm rust tcpdump strace`
  - Build: `cd ~/SkyNet/packaging && makepkg --noconfirm`
  - Remove any prior `skynet`/`skynet-cloud-broker`, install `skynet` first, verify broker absent and unprivileged `pacman -Qk skynet` exits `0`.
  - Install `skynet-cloud-broker`, verify `inactive` / `not-found` and `pacman -Qk skynet-cloud-broker` exits `0`.
  - Check `makepkg` output for `$srcdir` warnings (expected: **0**).
- [ ] **Step 3: Verify units, attestation, doctor, and non-default `XDG_STATE_HOME`**
  - `systemd-analyze --user verify` on all 4 units (exit `0`).
  - Import `XDG_SESSION_ID WAYLAND_DISPLAY HYPRLAND_INSTANCE_SIGNATURE`, start `skynetd.service` + `skynet-agent-local.service`.
  - Verify `skynetd attest-hardening --json` reports `dumpable == 0`, `rlimit_core_hard == 0`.
  - Run `skynet doctor --report` (exit `0` structured-only), `skynetd status`, `skynet status --json`.
  - Run `./scripts/test-agent-unit-network --installed --unit config/<unit>` for `skynetd.service`, `skynet-agent-local.service`, and `llama-server.service`.
  - Verify distinct `/proc/$pid/ns/net` IDs and loopback-only routes via `sudo nsenter -t "$pid" -n ip -brief link` + `ip route show table all` + `ip -6 route show table all`.
  - Repeat directory check with non-default absolute `XDG_STATE_HOME`.
- [ ] **Step 4: Record Task 19 GPU gap explicitly**
  - Confirm `skynet doctor --services --report` exits `1` (absent `/dev/nvidia0`, pinned `llama.cpp`, weights) and leave **Task 19 packaged GPU visual smoke = BLOCKED** in `results/2026-12-25-vm-gates/task19.log`.

---

### Task 5: Disposable Omarchy VM — Task 15 Deployed Trace, Swap & Core-Dump Gate

**Files:**
- Evidence: `results/2026-12-25-vm-gates/task15.log`

**Interfaces:**
- Consumes: running installed units from Task 4 (guest kept **offline** after `pacman -S`).
- Produces: 10-minute `tcpdump`/`strace` proof, swap/LUKS backing audit, `SIGABRT` zero-artifact proof, and `LimitMEMLOCK=4096` decline proof.

- [ ] **Step 1: Verify offline guest & swap/core configuration**
  - Run exact commands from `docs/threat-test-matrix.md:374-386` (`swapon --show`, `lsblk`, `findmnt`, `/sys/block/zram*/backing_dev`, `sysctl kernel.core_pattern`, `systemctl --user show ... -p LimitCORE -p LimitCORESoft -p LimitMEMLOCK`, `/proc/$pid/limits`, `VmLck`).
  - Record exact status of `/crypto_keyfile.bin` passwordless LUKS unlock in `task15.log`; test `omarchy-setup-security-passwordless-login --disable` only in a disposable copy if strict encryption attestation is claimed.
- [ ] **Step 2: Run 10-minute `tcpdump` + `strace` capture across all deployed workers & child PIDs**
  - Run `docs/threat-test-matrix.md:327-360` with `out` on private tmpfs while driving synthetic local workload.
  - Assert every observer exited `124`, `MainPID` unchanged, `NRestarts == 0`, zero packet drops, zero outbound image/audio payloads, zero routine named frame files, and `cmp "$out/before" "$out/after"` exit `0`.
- [ ] **Step 3: Run `tests/security/fixtures/vm_checks.py --disposable-vm` + live `SIGABRT` + `LimitMEMLOCK=4096` tests**
  - Capture `start=$(date --iso-8601=seconds)`, send `systemctl --user kill --kill-whom=main --signal=SIGABRT "$unit"` on each attested worker, verify `coredumpctl --since "$start" list` and artifact manifest show **0** new core files.
  - Set runtime drop-in `LimitMEMLOCK=4096`, restart, confirm `/proc/$pid/limits` reflects `4096`, verify sensitive capture declines with manual handoff and writes zero frame files.
  - Discard overlay afterwards.

---

### Task 6: Disposable Omarchy VM — Task 16 Live Seat, Lock, VT, Suspend & Crash Matrix

**Files:**
- Evidence: `results/2026-12-25-vm-gates/task16.log`

**Interfaces:**
- Consumes: fresh VM overlay with installed packages (Task 4), 2 disposable logins/VTs, synthetic counting greeter/second window.
- Produces: event-timestamped proof for lock/VT/suspend/focus-loss/agent-stop/compositor-restart/model-stop.

- [ ] **Step 1: Validate counting greeter & second synthetic window with benign baseline event**
- [ ] **Step 2: Execute live transitions per `docs/security.md:385-418`**
  - `loginctl lock-session "$sid"` (verify `LockedHint=yes` + zero extra greeter events + pause within 1 action).
  - `loginctl activate "$other_sid"` (VT switch + zero extra events).
  - `systemctl suspend` with console wake (if QEMU ACPI wake supported; otherwise record exact unsupported limitation).
  - Focus switch / target close / virtual output detach during pending approval (zero events on second window).
  - `systemctl --user stop skynet-agent-local.service` mid-drag (held input released, capture stopped).
  - Nested compositor restart + socket loss/rebind (fresh Wayland objects, no replay).
  - `systemctl --user stop llama-server.service` between visual planning and approval (`model_unavailable`, structured action still works).
- [ ] **Step 3: Verify explicit resume invariant**
  - Confirm return/unlock never releases pending input; only explicit `skynetd resume` / `skynet resume --json` resumes, and journaled recovery requires `skynetd authorize-rebind SESSION_ID`.
- [ ] **Step 4: Keep physical 2-display unplug honestly marked `BLOCKED`** (requires dedicated 2-display machine per `docs/security.md:405`).
- [ ] **Step 5: Stop VM cleanly** (`/home/rtx/skynet-vm/vmctl.py stop` and verify zero `qemu-system` processes).

---

### Task 7: Disposable Omarchy VM — Task 17 `T03`/`T04` Lane & Honest `RESULTS.md` Update

**Files:**
- Output: `results/2026-12-25-vm-gates/t03-t04.json`
- Modify (generated only): `RESULTS.md`, `IMPLEMENTATION.md`, `docs/security.md`

- [ ] **Step 1: Run `T03` and `T04` × 5 inside fresh disposable VM overlay**
  - `SKYNET_VM_FIXTURE_LANE=1 ./scripts/test-session --timeout 100 -- ./scripts/eval --worker t03-wifi-fixture` (× 5)
  - `SKYNET_VM_FIXTURE_LANE=1 ./scripts/test-session --timeout 100 -- ./scripts/eval --worker t04-volume-fixture` (× 5)
  - Confirm `host_touched != true`, `isolated: true`, and discard VM overlay.
- [ ] **Step 2: Regenerate `RESULTS.md` via `agent/skynet_agent/eval/report.py` from measured JSON**
  - Update Task 15/16/17/19 checkboxes in `IMPLEMENTATION.md` strictly for verified items; leave hardware-blocked sub-items unchecked and labeled **BLOCKED**.
- [ ] **Step 3: Run `./scripts/check` and commit cleanly (no push without user go-ahead)**

---

### Phase C: Physical-Hardware-Blocked Items (Not Executable in Virtio VM)

- **Task 19 packaged GPU visual smoke:** requires a CUDA-capable disposable machine or VFIO passthrough of `01:00.0` (disruptive on this single-RTX-3050 laptop Optimus host). *Alternative only if explicitly labeled non-VM:* install the built package under a separate clean user/session on this host (still cannot attest VM-level isolation).
- **Task 16 physical dual-display unplug:** requires a dedicated disposable machine with 2 physical displays and a separate control console (`docs/security.md:405`).
