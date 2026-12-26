# SkyNet v0.1 Production-Readiness Review (Batch 22B)

**Verdict: `NO-GO` — do not publish a `v0.1.0` tag or declare production readiness.**

Reviewed base: `main` at `1b4258c` (plus the Batch 22B fixes and evaluation evidence in this commit). No git tags exist.
No major architectural rewrites were performed during this stabilization batch.

## 1. Release-blocking defects and open gates

### Code / evaluation blockers

| Blocker | Evidence | Required action before tagging `v0.1.0` |
|---|---|---|
| **Legacy 20-task gate `BLOCKED`** | `results/batch22b/legacy.json` (release binaries, pinned `GUI-Owl-1.5-4B-Instruct`): `89/90` observed passes (`98.9%`, Wilson 95%: `94.0%–99.8%`) across `100` planned slots, `0` manual rescues, `207` approvals. Improved from Batch 20 (`58/90`, `2` flaky), still exits `1` (`incomplete_five_round_matrix`, `independent_end_state_failures`, `legacy_flake_at_or_above_5_percent`). | Clear `t03`/`t04` (`10` VM slots) and stabilize `t14-rename` to `< 5%` flaky across a complete 100-slot matrix. |
| **`t14-rename` flaky (`4/5`)** | `results/batch22b/legacy.json`: run 3 failed with `ask_user: repeated_no_state_change` (`3` model calls, `3` executed actions, `2` no-effect actions, `last_rename: null`), yielding `1/20 = 5.0%` flaky (gate requires `< 5%`). | Isolate and fix the non-effect action loop on run 3 and rerun the 5-round sweep. |
| **`skynetd.service` `PrivateNetwork=yes` degraded on `--user` manager** | Host `journalctl` records: `skynetd.service: PrivateNetwork=yes is configured, but the kernel does not support or we lack privileges for network namespace, proceeding without.` | Verify/document unit isolation behavior under unprivileged `systemd --user` or enforce socket/namespace isolation via a supported mechanism. |
| **Host `/usr` behind `main` & live Firefox retest pending** | Installed `/usr` package is still at `4a04166` (missing Batches 19–22B). Warm 2nd Firefox `-bin` trampoline handoff has unit coverage in `session.py` (`20` passed), not yet retested live against `/usr`. | Run `makepkg` + `sudo pacman -U` from `packaging/` and retest warm 2nd Firefox live on workspace 3. |

### Hardware / VM / external-tool gates

| Blocker | Evidence | Required action before tagging `v0.1.0` |
|---|---|---|
| **KVM VM render node blocks `t03`/`t04`** | `results/batch22b/commands.md`: throwaway overlay of `/home/rtx/skynet-vm/base.qcow2` (`restrict=on`, `-m 3072`) reproduced `DRM_IOCTL_MODE_CREATE_DUMB: Permission denied` -> `WAYLAND-1 width=0 height=0`. Host `/home/rtx/.local/bin/qemu-system-x86_64` supports only `-display none` with no `virtio-vga-gl` / virgl. Ruled out omitting `renderD128`, software Mesa/Aquamarine env overrides, `setup_monitors()`, binding `card1`, and `vkms` (`card0`). | Run `SKYNET_VM_FIXTURE_LANE=1 SKYNET_EVAL_BUILD_PROFILE=release ./scripts/eval --suite tasks --task t03-wifi-fixture --task t04-volume-fixture --runs 5` on a host with `virtio-vga-gl` / virgl or GPU passthrough. |
| **Clean-VM package install & external scanners unverified** | `scripts/test-package` checks offline `bwrap` only; `namcap`, `osv-scanner`, `cargo-audit`, `cargo-deny`, `pip-audit`, and `gitleaks` are absent on this host. | Run clean-root `pacman -U`, `systemd --user` start, namespace probes, and external scanners in a disposable Arch VM. |
| **Privacy / seat safety / hardware gates open** | See [security.md](security.md) and [threat-test-matrix.md](threat-test-matrix.md): live `logind` lock/suspend/VT, bare-metal dual-display unplug, 10-minute egress pcap + syscall frame-file audit, encrypted-swap / dumpable attestation on active swap, physical stop-key provenance, real mic/TTS/screen-reader tests, `100`-screen consented personal-app grounding, induced CUDA OOM recovery. | Execute each documented VM/hardware runbook and commit evidence. |
| **Unpatched advisories (prior scan, 2026-12-22)** | [dependency-scan.md](../results/dependency-scan.md): `pillow 13.0.0` (`GHSA-rr9w-vmjp-9cg9`, unused `ImageMath` path) + unmaintained `zbus_names`/`zvariant`/`zvariant_derive` (`RUSTSEC-2026-0370..0372`); no fixed versions listed then. Not rescanned (`osv-scanner` missing). | Install/run `osv-scanner` on both lockfiles and upgrade when upstream fixes ship (`zbus` 6 migration deferred). |

**Cleared in Batch 22B:** Python-launched GTK fixture hard-denies (`t13`–`t16`, `t18`, `t19` ported to `crates/fixture-gui`), `scripts/test-security` (`exit 0`, native `rt_window` example), `t07-draft` & `t10-drag` (`5/5` via `atspi`), `t14-rename` code path ported off Python (`0/5` -> `4/5`), `t16-settings` initial-center pointer bug (`5/5`), warm 2nd Firefox `-bin` trampoline unit fix, `annotations.rs` poison-tolerant locking, and CodeQL alert `#1` (`state: fixed` in `1b4258c`). Already satisfied on `main` (verified, untouched): `skynetd status` sets `desktop_actionable = desktop_ready && paused.is_none() && !stopped` (`crates/skynetd/src/main.rs:253-269`), and `skynetd attest-hardening` probes `SENSITIVE_MLOCK_PROBE_BYTES = 8 * 1024 * 1024` (`crates/skynetd/src/hardening.rs:16`).

## 2. Batch 22 & 22B stabilization fixes

### Batch 22B

1. **Native task fixtures (`crates/fixture-gui/src/main.rs`, `crates/fixture-gui/src/task_forms.rs`, `tasks/setup/runtime.py`):** Ported `t13-second-monitor`, `t14-rename`, `t15-trash-confirm`, `t16-settings`, `t18-ocr`, and `t19-modal` off `/usr/bin/python3` (`tasks/setup/gui.py`) onto `fixture-gui` (`settings`, `filemanager`, `filemanager-trash`, `ocr-transfer`, `multi-monitor`, and `dialog --task-state` using `ApplicationWindow` so Wayland `app_id` is `dev.skynet.fixture`). Hard-deny on `/usr/bin/python3` remains untouched.
2. **Native security-fixture sink (`crates/fixture-gui/examples/rt_window.rs`, `scripts/test-session`, `tests/security/fixtures/live_scenarios.py`):** Replaced `tests/security/fixtures/rt_window.py` with native `rt_window` (verifying UID `1001`, `SKYNET_SESSION_MARKER`, and loopback-only `/proc/net/dev`; disables `gtk_cursor_blink`; uses `PasswordEntry` for `keepassxc`). Removed `SKYNET_FIXTURE_STATE_DIR` from `skynetd`'s env in `live_scenarios.py::connected()` so production policy applies (`terminal_command_denied` on `foot`, `target_not_allowed` on `keepassxc`).
3. **Real bug fix — AT-SPI password role detection (`crates/skynetd/src/accessibility/atspi.rs`):** GTK4's `PasswordEntry` returns numeric `GetRole() == 40` (`"password text"`) while `GetRoleName()` returns generic `"text box"`. `call_role()` now prefers `GetRole` (falling back to `GetRoleName` if `GetRole` fails or returns `0`/`"unknown"`), ensuring sensitive password fields are recognized on the non-cache AT-SPI path.
4. **Real bug fix — disallowed `terminal.command` deny reason (`crates/protocol/src/policy.rs`):** When `allowed_actions` omits `"terminal.command"` and `restricted_terminal.is_none()`, `evaluate_proposal` now returns `DenyReason::TerminalCommandDenied` instead of `DenyReason::ActionNotAllowed` (without adding `"terminal.command"` to `allowed_actions`).
5. **Real bug fix — Wayland initial-center pointer drop (`crates/skynetd/src/input/mod.rs`):** Hyprland drops the first `motion_absolute` of a fresh virtual pointer if it matches the resting cursor position (monitor center `(0.5, 0.5)`), withholding `wl_pointer.enter` on newly mapped windows (`t16-settings` missed `Privacy` `4/4`). Added `pointer_primed` and `prime_nudge_coord(coord, extent)` emitting a 1-unit settle nudge before each new virtual pointer's first `motion_absolute` (`t16-settings` passed `5/5`).
6. **Warm 2nd Firefox ELF `-bin` trampoline handoff (`agent/skynet_agent/session.py`, `agent/tests/test_session.py`):** `_wrapper_owner()` now accepts `argv0.resolve(strict=True)` matching either the launcher/delegate or its strict-resolved `-bin` sibling while still asserting `(binary.st_dev, binary.st_ino) == identity`.
7. **Poison-tolerant overlay queue locking (`crates/skynetd/src/server/annotations.rs`):** Added `lock_pending()` using `.unwrap_or_else(|err| err.into_inner())` at all 3 lock sites.
8. **Release-binary evaluation evidence (`results/batch22b/{legacy.json,commands.md}`, `RESULTS.md`):** Recorded the 20-task × 5-round release-binary sweep (`89/90` observed / `100` planned) and KVM VM diagnosis; `RESULTS.md` regenerates byte-identically.

### Batch 22

1. **`crates/skynetd/src/stop.rs`:** Replaced plain `serde_json::from_str` in `read_json_line`, `read_event`, and `handle_control_line` with `skynet_protocol::wire::parse_json_bounded` (rejects duplicate JSON object keys including escaped aliases, depth overflow, and huge exponents, matching `server.rs` and `confirmation.rs`). Added `control_rejects_duplicate_command_key`.
2. **`scripts/test-agent-service`:** Passed `dir=os.environ["HOME"]` to `tempfile.mkdtemp(prefix="skynet-t9-", ...)` so `fixture-gui`'s state directory stays inside the disposable `HOME` (previously failed with `fixture state directory escapes HOME`). Verified `exit 0` after the fix.
3. **`README.md`:** Corrected process count wording, replaced stale "five-run workflow gate ... remain unmeasured" text with Batch 20 `workflow PASS (15/15)` and `legacy BLOCKED (58/90)`, added Batch 20 to `results/`, and linked this document.
4. **`docs/models.md`:** Corrected stale `ExecStartPre=%h/.local/bin/skynet-model-check` reference to `ExecStart=%h/.local/bin/skynet-model-check --serve`.

## 3. Release checklist

- [x] Version parity verified (`0.1.0` across `Cargo.toml`, `pyproject.toml`, `packaging/PKGBUILD` `pkgrel=1`, `agent/skynet_agent/__init__.py`).
- [x] Lockfiles present and verified (`Cargo.lock` 156 entries: 4 workspace + 152 external; `uv.lock` 47 entries; `uv lock --check`, `cargo --locked`, `uv --frozen`).
- [x] Fast unit/lint/type suite green (`./scripts/check`).
- [x] Model, portability, grounding, and benchmark self-tests + dry-runs green.
- [x] Package hygiene and offline `bwrap` smoke test green (`./scripts/test-package`).
- [x] `RESULTS.md` regenerates byte-identically from committed `results/`.
- [x] No credentials, private keys, model weights, or personal screenshots tracked.
- [ ] Legacy 20-task × 5-round gate (`>= 70%`, `< 5%` flake). **BLOCKED (`89/90` observed / `100` planned, `t03`/`t04` VM-blocked, `t14-rename` `4/5` flaky).**
- [x] Independent 3-workflow × 5-round gate (`15/15 PASS`, `0` flaky, `0` manual rescues; Batch 20).
- [x] `scripts/test-security` full exit `0` (`sensitive-memory`, `local-cloud`, `live-input`, `live-scenarios`, `113` pytest, all Rust suites).
- [ ] Full `scripts/test-lifecycle` (1500 s), `test-capture`, `test-input`, `test-stop`, `test-voice`, `bench-physical`. **Not rerun in Batch 22B.**
- [ ] Fresh `osv-scanner` / `namcap` / clean-VM `pacman -U` + live `systemd --user` verification. **Blocked by missing tools/VM.**
- [x] CodeQL Alert `#1` fixed (`rust/cleartext-logging` at `crates/fixture-gui/src/main.rs:1075`, closed in `1b4258c`).
- [ ] Privacy, live `logind`, `PrivateNetwork=yes` user-manager degradation, consented 100-screen grounding, and induced CUDA OOM gates. **UNVERIFIED / OPEN.**

## 4. Changelog summary (through Batch 22)

- **Phase 0–1 (`dfa814d`..`a2a6a73`):** Protocol schema + cross-language validation, sealed `memfd` frame transport, `hyprland_toplevel_export_manager_v1` / `zwlr_screencopy_manager_v1` capture, native virtual pointer/keyboard, click-through GTK4 overlay, global stop socket, daemon-authoritative policy, structured router/adapters, recovery journal, `skynet-agent-local.service` egress isolation.
- **Phase 2–4 (`9aaa956`..`caa747d`):** Pinned VLM supply chain (`llama.cpp` `v1.2.0@7b923e60af99239b876f33c192b736623ab573cf`, default `GUI-Owl-1.5-4B-Instruct`, alternatives `Jedi-3B-1080p` and `Qwen3-VL-4B-Instruct`), compact GBNF grammar, AT-SPI provider/sanitizer, `SessionGuard`, secret redaction, `RT-01..RT-17` matrix, confirmation overlay, explicit session/audit recovery.
- **Batches 15–18 (`1363156`..`601199d`, live fixes `897d561`..`4a04166`):** Inference profiling (`baseline` retained), grounded GUI execution fixes (`T09`/`T10`/`T12`/`T17` `20/20` AT-SPI, `T21`–`T23` `3/3`), native capture/input lifecycle optimization, IPC/fault-recovery hardening (duplicate-key JSON rejection, lease binding, replay bounds, stop-loss pause), `overflowuid` handling for system `.desktop` entries, deferred launch allowlist, window-class alias corroboration.
- **Batch 19 (`0668f93`):** Push-to-talk voice UX, confirmation clarity, idle-loop cleanup, doctor/CLI failure messaging.
- **Batch 20 (`601432e`):** Evaluation infrastructure, confidence intervals, failure classifications, committed `results/batch20/` evidence (`legacy BLOCKED`, `workflow PASS`).
- **Batch 21 (`fc0d0eb`, `f3d89df`):** Reproducible Arch `PKGBUILD`, `THIRD-PARTY-NOTICES.md` (incl. `av.libs/` codec disclosure), `post_upgrade`/`post_remove` hooks, `setup-models` preflight without legacy drop-in, Hyprland/GPU/runtime-dependency doctor checks, `test-package` hygiene assertions.
- **Batch 22 (`5b349b3`, `1b4258c`):** `stop.rs` bounded JSON parsing + duplicate-key test, `test-agent-service` `HOME`-scoped temp dir fix, stale `README.md`/`docs/models.md` corrections, initial `NO-GO` readiness review, and CodeQL alert `#1` fix.
- **Batch 22B (this commit):** Native GTK fixture ports (`t13`–`t16`, `t18`, `t19`), native `rt_window` security sink, P0 fixes in `atspi.rs`/`policy.rs`/`input/mod.rs`, warm 2nd Firefox `-bin` trampoline handling, `annotations.rs` poison-tolerant locking, release-binary legacy sweep (`89/90` observed / `100` planned), and KVM virgl diagnosis.

## 5. Compatibility matrix

Full details live in [compatibility.md](compatibility.md).

- **Supported (nested fixture tested):** Arch Linux `x86_64`, Hyprland `0.57.2`, Python `>=3.14, <3.15`, Rust `1.100.1`, RTX 3050 6 GB / NVIDIA driver `620.85.02` (optional local VLM; structured tasks require no GPU), `llama.cpp` `v1.2.0@7b923e60af99239b876f33c192b736623ab573cf`.
- **Experimental / unverified:** Portal ScreenCast capture (`crates/skynetd/src/capture/portal.rs`, no RemoteDesktop injection), other Hyprland versions, `skynet-cloud-broker` (packaged inactive, opt-in only).
- **Unsupported:** GNOME, KDE, non-Hyprland compositors, Hyprland without virtual pointer/keyboard protocols. No X11 or privileged `/dev/uinput` fallback is shipped.

## 6. Architecture, code health, and security audit

- **Rust/Python boundary:** Clean separation — `skynetd` owns Wayland capture/input, sealed `memfd` transport, policy enforcement, and confirmation capabilities; `skynet-agent` owns session state, structured routing, AT-SPI planning, VLM client, verification, and audit logging. No top-level Python module under `agent/skynet_agent/` is unreferenced (`>= 2` hits each). Only `crates/skynetd/src/wayland/protocols.rs` carries `allow(dead_code)`. Zero bare `except:` clauses in `agent/skynet_agent/` and `tasks/`.
- **Maintainability debt (deferred, no rewrite in Batch 22):**
  - Oversized modules (> 1,400 lines): `crates/skynetd/src/server.rs` (`4,872` L), `agent/skynet_agent/loop.py` (`2,880` L), `agent/skynet_agent/eval/report.py` (`2,309` L), `crates/skynetd/src/accessibility/atspi.rs` (`1,745` L), `crates/skynetd/src/capture/mod.rs` (`1,622` L), `crates/skynetd/src/service.rs` (`1,558` L), `crates/protocol/src/policy.rs` (`1,546` L), `crates/skynetd/src/capture/portal.rs` (`1,496` L), `agent/skynet_agent/models/llama.py` (`1,477` L), `agent/skynet_agent/session.py` (`1,472` L).
  - `crates/skynetd/src/service.rs:1288-1310`: `stop_subscription_loop` retries silently every `200 ms` on startup if `skynet-stop.sock` does not exist yet (only pauses after an *established* subscription drops).
  - `crates/skynetd/src/server/annotations.rs`: poison-tolerant locking fixed in Batch 22B (`lock_pending`).
  - `agent/skynet_agent/eval/runner.py:308-325`: `suite_fingerprint()` omits `tasks/setup/runtime.py`; intentionally left unchanged here so committed `results/batch20/*.json` fingerprints remain verifiable. Restore on the next fingerprint bump.
  - `agent/skynet_agent/cli.py:93`: intentionally passes `"wait_for_confirmation": False` (pinned by `agent/tests/test_cli.py:71`); chaining `skynet do "take a screenshot" && skynet stop` cancels the pending overlay immediately.
  - Packaging footprint: mandatory `faster-whisper` dependency pulls `ctranslate2`, `onnxruntime`, `numpy`, `tokenizers`, and `av 19.1.0` (`av.libs/` bundling FFmpeg `--enable-version3` `LGPL-3.0`, `libx264`, and `libx265` with GPL notices) into the `~393 MiB` base package; disclosed in [packaging/THIRD-PARTY-NOTICES.md](../packaging/THIRD-PARTY-NOTICES.md), not yet split into optional extras.
  - Pre-existing optional code (`portal.rs`, `cloud_broker.py`) remains on disk for future Batches 23/25 rather than being deleted or rebuilt.
  - CI efficiency: `.github/workflows/fast.yml` installs Rust toolchain, GTK4, and builds `gtk4-layer-shell` from source inside both the `Rust` and `Python` jobs.
  - Older spec docs (`PROBLEMS.md`, `DESIGN.md`, `ROADMAP.md`, `IMPLEMENTATION.md`) retain historical `SPIKE` labels, `Jedi-3B-1080p` default mentions, and `SKYDIVE-RESEARCH.md` references (the file itself remains in-repo).
- **Security, secrets, and artifact audit (`480` tracked files):**
  - High-confidence secret regex scan outside test/fixture paths: `0` leaks (only matches are detector pattern `crates/skynetd/src/policy/secrets.rs:135` and synthetic test string `crates/skynetd/tests/lifecycle.rs:1678`).
  - No model weights (`.gguf`, `.onnx`, `.safetensors`, `.pt`, `.pth`, `.bin`), private keys, `.env`, or package archives are tracked.
  - Two tracked PNGs exist: `results/batch15/fixtures/browser.png` (`1600×1000`) and `results/batch15/fixtures/settings.png` (`1440×900`) — synthetic grounding fixtures committed in Batch 15, not user desktop screenshots.
  - **Path-metadata hygiene finding:** `/home/rtx` appears in historical logs/JSONs/docs (`results/batch15/*.json`, `16` distinct `results/batch15/*.server.log` files totaling ~1.38 MB, `results/dependency-scan.md`, `results/model-smoke.json`, `results/phase0/bench-physical.json`, `results/phase2-task11.json`, `results/2026-12-25*/`, `docs/superpowers/plans/2026-12-25-vm-release-gates.md`). Left intact because `RESULTS.md` hashes committed `results/` files; scrub only on a future artifact schema bump.
  - **CI & CodeQL (base `1b4258c`):** CodeQL alert `#1` (`rust/cleartext-logging` at `crates/fixture-gui/src/main.rs:1075`) is `state: fixed`. Pre-Batch-22B `fast` / `CodeQL` runs on `f3d89df` succeeded (`51993435379`, `51993434827`); Batch 22B CI status is checked after push.

## 7. `README.md` claim audit

| Claim | Source artifact | Status |
|---|---|---|
| Synthetic grounding (`GUI-Owl-1.5-4B-Instruct`, `704` cap): `200/200` full, `98/100` crop, `0` invalid, `p50` `1,575 ms` / `p95` `1,841 ms` (`n=300`) | `results/grounding-gui-owl-1.5-4b-firefox100-t704.json` | Verified (`1574.937` / `1840.876 ms`) |
| 30-min VRAM soak: `60` inferences, `0` errors, peak `4,420 MiB` (`+84 MiB` drift), `p50` `950.3 ms` / max `1,023.2 ms` | `results/vram-soak-gui-owl-1.5-4b-30m.json` | Verified |
| Batch 15 profile: `80/80` hits, `0` failures, startup `1,209 ms`, `p50/p95/p99` `1,086/1,528/2,081 ms`, peak `4,414 MiB`, `+9.5%` repeat drift | `results/batch15/README.md` | Verified |
| Batch 16 targeted (`T09`, `T10`, `T12`, `T17`): `20/20`, `0` model requests (`atspi`) | `results/batch16/README.md` | Verified |
| Batch 16 workflows (`T21`–`T23`): `3/3`, `32` requests, `26.5–30.4 s` | `results/batch16/README.md` | Verified |
| Synthetic coordinate projection: `9,000` placements, `7,355` inside, `1,645` abstained | `results/batch16/projection.txt` | Verified |
| Batch 20 workflow gate & legacy status | `results/batch20/{legacy,vm,workflow}.json` | Updated in Batch 22 (was stale) |
| Process count & `results/` layout row | `README.md` | Updated in Batch 22 (was stale) |

## 8. Fresh verification matrix (Batch 22B)

Note: `test-native`, `test-confirmation`, `test-package`, and `test-security` passed before the final non-semantic `cargo fmt --all` and 2 Ruff cleanups (`tasks/setup/runtime.py` line wrap, unused `import sys` in `tests/security/fixtures/live_scenarios.py`). Release binaries in `results/batch22b/commands.md` were also built before those formatting-only edits. `./scripts/check` and `test-agent-service` ran after them.

| Command | Exit | Observed result |
|---|---:|---|
| `./scripts/check` | `0` | `uv lock --check`, `rustfmt`, `cargo build --workspace --locked`, `clippy -D warnings`, Rust `340` unique passed (`342` executions) / `0` failed / `3` ignored, `ruff` + `182` files formatted, `mypy` `50` files clean, `831` pytest passed (`81.54s`). |
| `./scripts/test-package` | `0` | Clean `makepkg` in temp dir + offline `bwrap` smoke tests passed (`namcap` unavailable; harmless `libfakeroot` warning). |
| `./scripts/test-session --timeout 180 -- ./scripts/test-native` | `0` | `8` fixture scenarios passed; daemon refused missing native input protocols. |
| `./scripts/test-session --timeout 140 -- ./scripts/test-lifecycle --confirmation-only` | `0` | GTK4 confirmation deny/approve/exact-trash/timeout (`19.136s`) and `SIGTERM` clean exit passed. |
| `./scripts/test-session --timeout 180 -- ./scripts/test-agent-service` | `0` | Rerun after 1 transient `stale_target: observation changed before dispatch` on `send fixture draft` right after focusing Firefox (`task-3387`); rerun exited `0` (`firefox_launch_latency_ms: 1667.939`, `firefox_model_calls: 0`, egress/proxy/stop checks `true`). |
| `./scripts/test-security` | `0` | `sensitive-memory`, `local-cloud`, `live-input`, `live-scenarios` (native `rt_window` + production policy), `113` pytest, and all Rust suites passed (`4`, `29`, `41`, `12`, `7` passed; `1+1` re-invoked). |
| `suite_report --suite legacy` (`results/batch22b/legacy.json`) | `1` | `BLOCKED`: `89/90` observed (`98.9%`) / `100` planned, `1` flaky (`t14-rename` `4/5`), `t03`/`t04` VM-blocked (`10/10`), `0` manual rescues, `207` approvals, `77` model calls, peak VRAM `4,422 MiB`. |
| `skynet_agent.eval.report` vs committed `RESULTS.md` | `0` | Byte-identical. |

Carried from Batch 22 (not rerun in Batch 22B): `check-model --self-test` (`7/7`), `check-portability --self-test` (`4` profiles, `10/10`), `fetch-model`/`fetch-voice-model --dry-run`, `label-grounding`/`bench-models --self-test`, `suite_report --suite workflow` (`results/batch20/workflow.json`: `15/15 PASS`), `test-session-reconnect`, `test-session-stale-target` (`default`, `--disconnect`, `--gtk`).

**Not run in Batch 22B:** full `./scripts/test-lifecycle` (1500 s), `./scripts/test-capture`, `./scripts/test-input`, `./scripts/test-stop`, `./scripts/test-voice`, `./scripts/bench-physical`, live `/usr` warm 2nd Firefox retest (host still at `4a04166`), clean-root VM `pacman -U` + `systemd --user` start, VM `t03`/`t04` (host QEMU lacks `virtio-vga-gl`), and external scanners (`osv-scanner`, `namcap`, `cargo-audit`, `cargo-deny`, `pip-audit`, `gitleaks`).

## 9. Known limitations and recovery

- **Known limitations:** Hyprland `0.57.2` only; local VLM accuracy trails frontier cloud models on unseen visual UIs; arbitrary real-terminal typing is hard-denied; `skynet-cloud-broker` is inactive by default; same-UID compromised processes sit outside the daemon's model-output boundary; `RESULTS.md` historical sections still describe `jedi-3b-1080p` Phase 2 comparisons alongside newer `GUI-Owl-1.5-4B-Instruct` Batch 15/16/20 evidence.
- **Emergency stop:** `Super+Shift+Space`, `skynet stop`, or `skynet-stop stop`. Never auto-resumes after lock, suspend, VT change, disconnect, or daemon crash.
- **In-doubt session recovery:** inspect `skynet status` and `skynetd status`, review the audit journal, run `skynet resolve-in-doubt --note "<reviewed reason>"`, then explicitly run `skynetd resume` / `skynet resume` (or `skynet resume --task <id>` for eligible model-outage continuations).
- **Package rollback / removal:** see [install.md](install.md#rollback-and-uninstall) and [troubleshooting.md](troubleshooting.md) (`sudo pacman -U /var/cache/pacman/pkg/skynet-<prev>-x86_64.pkg.tar.zst`, `systemctl --user daemon-reload`, restart `skynetd.service` and `skynet-agent-local.service`). User data in `~/.local/share/skynet`, `~/.local/state/skynet`, `~/.config/skynet`, and `~/Pictures/SkyNet` is preserved.
