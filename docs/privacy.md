# SkyNet Privacy Specification

This document describes the **implemented** privacy controls, consent boundaries,
data-retention rules, and **explicitly open verification gaps** across SkyNet's
local runtime, optional voice/perception features, and optional cloud broker.
See [SAFETY.md](../SAFETY.md) for the normative threat model,
[ADR-0006](adr/0006-cloud-consent.md) for the binding consent boundary, and
[security.md](security.md) for systemd hardening and lock/crash verification.

## 1. Default Operating Mode: Local-Only

- Default privacy mode is `local`. No screenshots, audio, transcripts, AT-SPI
  trees, prompts, or task history leave the machine in `local` mode.
- There is **no silent escalation** from local inference failure, timeout, or
  low confidence to any cloud provider.
- Local inference and the local agent are designed to run without external
  routes:
  - `llama-server.service`: `PrivateNetwork=yes`, `IPAddressDeny=any`,
    `RestrictAddressFamilies=AF_UNIX` (shared `$XDG_RUNTIME_DIR/skynet/llama.sock`).
  - `skynet-agent-local.service`: `PrivateNetwork=yes`, `IPAddressDeny=any`,
    `IPAddressAllow=localhost`.
  - `skynetd.service`: requests `PrivateNetwork=yes` with `AF_UNIX`.
  - **Known gap:** on unprivileged `systemd --user` managers, host journal logs
    show `skynetd.service: PrivateNetwork=yes is configured, but the kernel does
    not support or we lack privileges for network namespace, proceeding without.`
    (see [release-v0.1.md](release-v0.1.md)). An `AF_UNIX` filter alone is not
    Internet isolation; deployed egress must be verified by packet capture.

## 2. Frame Transport and Disk Writes

- Normal screen captures are transferred as sealed, read-only `memfd`
  descriptors (`F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL`) over
  `SCM_RIGHTS`. Unpublished frames are closed on any sealing failure.
- Routine capture and continuous visual perception (`skynet perception`,
  disabled by default) **do not write routine PNG/JPEG files** to disk.
- Persistent writes under `$HOME` are restricted by `skynetd.service`
  (`ProtectHome=read-only`) to:
  - `$XDG_STATE_HOME/skynet/daemon-journal/` (`StateDirectory=skynet/daemon-journal`,
    mode `0700`) for redacted recovery journals.
  - `~/Pictures/SkyNet/` solely for explicitly user-requested screenshots.
- **Hardening caveat:** `memfd` does not prevent pages from reaching swap or
  pipe-based core handlers (`systemd-coredump`). Process-level sensitive
  hardening in `crates/skynetd/src/hardening.rs` applies `PR_SET_DUMPABLE(0)`,
  `RLIMIT_CORE=(0, 0)`, and probes an 8 MiB `mlock` buffer
  (`SENSITIVE_MLOCK_PROBE_BYTES`), returning `Ok(false)` on `ENOMEM`/`EPERM` so
  callers decline sensitive capture rather than copying frames into unlocked
  pages.

## 3. Sensitive Targets, AT-SPI, and Redaction

- **Editable text:** raw AT-SPI editable field text values are never queried or
  sent to models. Only `filled: Option<bool>` (from `CharacterCount > 0`) is
  exposed for non-sensitive text roles.
- **Password / sensitive roles:** `GetRole()` (including GTK4 `PasswordEntry`
  role `40`) strips `name` and `actions`, sets `filled = None`, and triggers
  immediate user handoff before calling a model.
- **Cloud / audit projections:** `for_cloud()` returns `[]` by default and
  omits `filled` and editable names even when opted in. `for_audit()` strips
  editable names and `filled`.
- **Secrets:** `sk-`/token prefixes, private key blocks, and home-wide deletes
  are denied unconditionally in both `crates/protocol/src/policy.rs` and
  `agent/skynet_agent/policy.py`. Audit logs are written at mode `0600` with
  redacted metadata only.

## 4. Optional Cloud Escalation (`skynet-cloud-broker`)

Cloud capability is packaged separately as `skynet-cloud-broker` with an
**inactive** unit template at
`/usr/share/skynet/cloud/skynet-cloud-broker.service`. It is never enabled
automatically.

Implementation: `agent/skynet_agent/consent.py` and
`agent/skynet_agent/cloud_broker.py` (socket
`$XDG_RUNTIME_DIR/skynet-cloud/cloud-broker.sock`, same-UID `SO_PEERCRED`,
max `4` concurrent connections).

| Control | Enforced value / behavior |
| --- | --- |
| Activation | `SKYNET_NETWORK_POLICY` must explicitly match `hybrid`/`cloud` (`_consented`). Process policy can restrict opt-in, never enable it. |
| Consent object | `CloudConsent` bound to `session`, `provider`, `model`, `scope`, SHA-256 digests of reviewed crop frames, user-reviewed ROI, and expiry time. |
| Denied targets | Fails closed for `password_manager` (KeePassXC, 1Password, Bitwarden, etc.), `credential` (SSH/GPG/OTP/login), `banking` (bank, payment, wallet, Stripe, etc.), `secure` (lock screen, greeter, polkit, sudo, system settings), and uncertain targets. |
| Payload limits | Max `2 MiB` crop (`MAX_CROP_BYTES`), max `100,000` px edge / `64 MP` ROI, max `10` calls/session (`MAX_CLOUD_CALLS`), max `1,024` output tokens, default `20 s` provider timeout (cap `120 s`). |
| Credentials | Referenced only via `api_key_env` (uppercase env var name); URLs containing embedded username/password are rejected; provider config must be a regular non-symlink file. |
| Audit | Written to `$XDG_STATE_HOME/skynet/cloud-audit.jsonl` (mode `0600`) with metadata only (provider, model, byte size, purpose) — never raw frames, text, or credentials. |
| Revocation | Immediate; blocks all subsequent broker requests. |

> **Pixel redaction limit:** Text redaction does **not** sanitize secrets
> rendered as pixels inside an approved ROI. Users must visually review the
> exact crop before granting consent.

## 5. Optional Voice and Continuous Perception

- **Microphone / voice (`skynet listen`, `skynet listen --duplex`):** off by
  default; requires explicit invocation. No raw audio is persisted by default,
  no GPU VRAM is allocated (CPU `int8` models in `~/.local/share/skynet/models/voice/`),
  and partial transcripts never independently authorize desktop mutations.
- **Continuous perception (`skynet perception`):** starts disabled on service
  start and requires explicit `enable`, with `pause` and `disable` controls.
  Raw screenshots are not retained by default.
- **Portal ScreenCast (`crates/skynetd/src/capture/portal.rs`):** optional and
  fail-closed (`ConsentRequired`, `WrongScope`, `SensitiveContent`,
  `RevokedToken`, `StreamDisconnected`). Uses bounded in-memory buffers (cap
  `16 MiB`, `<= 12 fps`, never base64 control messages). Restore tokens are
  stored at mode `0600` (max `256` bytes).
- **Redacted diagnostics:** `skynet doctor --report` strips paths/content and
  never includes frames, credentials, or environment dumps.

## 6. Unverified Privacy Gates (Open)

The following gates remain **open / `BLOCKED`** (see
[threat-test-matrix.md](threat-test-matrix.md) and
[release-v0.1.md](release-v0.1.md)):

1. Independent **10-minute outbound packet capture** on deployed user units
   confirming zero egress in `local` mode (including child processes).
2. Independent **syscall / file-write trace** (`strace`) across deployed
   workers confirming no routine frame files outside approved paths.
3. **Encrypted-swap / active-swap attestation** and crash-artifact check on
   deployed workers (active swap classification is currently unverified).
4. Packaged `skynet-cloud-broker` unit isolation check and deployed
   `PrivateNetwork=yes` enforcement on unprivileged `systemd --user`.
5. `100` consented personal-app grounding screens (current committed 100-screen
   grounding set uses synthetic Firefox pages).
