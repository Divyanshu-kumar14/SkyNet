# SkyNet Release Checklist & Maintenance Procedure

This document defines the standing release process, verification gates,
dependency/model update procedure, and tag policy for SkyNet. For the latest
dated readiness verdict (`v0.1.0`: **`NO-GO`**), see
[release-v0.1.md](release-v0.1.md).

## 1. Release Policy

- **Do not publish a release tag** (e.g., `v0.1.0`) while any mandatory gate
  below is `FAIL`, `BLOCKED`, or `UNVERIFIED`.
- **No silent waivers:** unavailable hardware, VMs, or scanners must be recorded
  explicitly as `BLOCKED`/`NOT MEASURED`, never converted into skips or passes.
- **No synthetic substitutions:** unit tests or mocks cannot replace GPU runs,
  real daemon tests, clean-VM installs, or live seat/security checks.
- **Evidence integrity:** `RESULTS.md` must be generated from committed JSON
  under `results/`, never hand-edited.

## 2. Version Parity & Artifacts

Keep the version identical across:

- `Cargo.toml`
- `pyproject.toml`
- `agent/skynet_agent/__init__.py`
- `packaging/PKGBUILD` (`pkgver` / `pkgrel`)

Never commit or package: credentials, `.env`, private keys, model weights
(`.gguf`, `.onnx`, `.safetensors`, `.pt`, `.bin`), personal desktop captures,
`.venv/`, `__pycache__/`, or build archives (`*.pkg.tar.zst`).

## 3. Pre-Release Gate Checklist

### Code, Supply Chain, and Packaging

- [ ] `./scripts/check` exits `0` (lock check, `rustfmt`, `cargo build --workspace --locked`, `clippy -D warnings`, Rust tests, Ruff lint/format, `mypy`, pytest).
- [ ] `./scripts/check-contracts` and `./scripts/check-portability --self-test` exit `0`.
- [ ] `./scripts/check-model --self-test` and `./scripts/fetch-model --dry-run` / `./scripts/fetch-voice-model --dry-run` exit `0`.
- [ ] `./scripts/test-package` exits `0` (clean `makepkg` + offline `bwrap` smoke).
- [ ] External scanners run against committed `Cargo.lock` and `uv.lock` (`osv-scanner`, `namcap`, and `gitleaks` / `cargo-audit` / `pip-audit` where installed) with advisories triaged.
- [ ] Clean-root Arch VM `pacman -U`, `systemctl --user start`, `skynet doctor --services --report`, and packaged visual smoke test pass.
- [ ] `packaging/THIRD-PARTY-NOTICES.md` matches shipped dependencies (including PyAV `av.libs/` codec notices and optional voice model licenses).
- [ ] `RESULTS.md` regenerates byte-identically:
      `uv run --frozen --no-sync python -m skynet_agent.eval.report --results results --out RESULTS.md`.
- [ ] CI (`fast` and `CodeQL`) is green on the release commit; zero open High/Critical security alerts.

### Security, Privacy, and Isolation

- [ ] `./scripts/test-security` exits `0` (`sensitive-memory`, `local-cloud`, `live-input`, `live-scenarios`, pytest, Rust security tests).
- [ ] `./scripts/test-session -- ./scripts/test-native` and `./scripts/test-session -- ./scripts/test-agent-service` exit `0`.
- [ ] Live `logind` lock/suspend/VT switch, bare-metal dual-display unplug, and `skynetd.service` `PrivateNetwork=yes` enforcement verified on target systemd version.
- [ ] 10-minute outbound packet capture + syscall file-write trace (`strace`) confirm zero egress and zero routine frame files in `local` mode.
- [ ] Active-swap encryption and `PR_SET_DUMPABLE(0)` / `RLIMIT_CORE=(0,0)` / 8 MiB `mlock` attestation verified on deployed workers.
- [ ] `skynet-cloud-broker` remains packaged separately and disabled by default.

### Evaluation and Performance

- [ ] Legacy 20-task × 5-round sweep (`results/<release>/legacy.json`) clears `>= 70%` pass, `< 5%` flaky, `0` manual rescues across all `100` planned slots (including `t03`/`t04` on a KVM/hardware VM lane with `virtio-vga-gl` or GPU passthrough).
- [ ] Workflow 3-task × 5-round sweep passes with `0` manual rescues.
- [ ] `100` consented personal-app grounding screens benchmarked (separate from synthetic Firefox pages).
- [ ] Induced CUDA OOM recovery and 30-min VRAM soak verified on target GPU (currently RTX 3050 6 GB).
- [ ] Every performance and reliability claim in `README.md` maps 1:1 to a committed artifact in `results/`.

## 4. Dependency, Protocol, and Model Update Procedure

### Rust & Python dependencies

1. Update intentionally using `cargo update -p <crate>` or `uv lock --upgrade-package <pkg>` — never ad-hoc `pip install`.
2. Re-run `osv-scanner` (and review unmaintained/advisory output manually; do not auto-ignore).
3. Update `packaging/THIRD-PARTY-NOTICES.md` if licenses or bundled native libraries change.
4. Run `./scripts/check` and `./scripts/test-package`.

### Vendored Wayland / Hyprland protocol XML

1. Replace the XML in `proto/xml/` with the exact pinned upstream file; record source URL, commit, license, and SHA-256 in `proto/xml/README.md`.
2. Re-run `./scripts/check`, `./scripts/check-portability --self-test`, and `./scripts/test-session -- ./scripts/test-native`.

### Local VLM / Voice models and `llama.cpp`

1. Pin immutable repo, revision, exact filename, SHA-256, runtime commit, and license in `config/models.lock` or `config/voice.lock`.
2. Never add unpinned runtime downloads or `trust_remote_code`.
3. Re-run `./scripts/check-model --self-test` and, when changing the default VLM or runtime parameters, run a 5-round paired evaluation comparing against the baseline (non-inferiority/superiority rules in [MODEL.md](../MODEL.md)).
4. Update [models.md](models.md) and [compatibility.md](compatibility.md).

## 5. Arch Package Build, Upgrade, and Rollback

See [install.md](install.md) for full details. Summary:

```sh
# Build release package
cd packaging && makepkg -f --noconfirm

# Install / upgrade (interactive sudo)
sudo pacman -U ./skynet-<ver>-<rel>-x86_64.pkg.tar.zst
systemctl --user daemon-reload
systemctl --user restart skynetd.service skynet-agent-local.service
systemctl --user try-restart llama-server.service
until curl -fsS --unix-socket "$XDG_RUNTIME_DIR/skynet/llama.sock" http://localhost/health | grep -q '"ok"'; do sleep 1; done
skynet doctor --services
```

To roll back: reinstall the previous package from `/var/cache/pacman/pkg/`,
run `systemctl --user daemon-reload`, and restart `skynetd.service` and
`skynet-agent-local.service`. User data in `~/.local/share/skynet`,
`~/.local/state/skynet`, `~/.config/skynet`, and `~/Pictures/SkyNet` is
preserved on upgrade and removal.

## 6. Redacted Diagnostic Report & Issue Triage

Collect redacted diagnostics without screenshots, credentials, or environment
dumps:

```sh
skynet doctor --services --report
skynet status --json
```

For in-doubt session recovery after daemon death or audit gaps, see
[release-v0.1.md](release-v0.1.md#9-known-limitations-and-recovery) and
[troubleshooting.md](troubleshooting.md).
