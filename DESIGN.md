# SkyNet — System Design

Status: design phase. Target: Arch Linux + Hyprland (Wayland), RTX 3050 6 GB.
Read with [PROBLEMS.md](PROBLEMS.md) (risk handling) and [MODEL.md](MODEL.md) (model plan).

---

## 1. What we are building

A desktop agent with four capabilities:

1. **Observe** — capture the focused window where possible, otherwise its monitor; use damage-driven frames and fresh-frame requests. Know the active window, target geometry and monitor layout; optionally read AT-SPI.
2. **Decide** — a router chooses structured call (Hyprland IPC, D-Bus, CLI, AT-SPI) → local VLM → optional cloud planner.
3. **Act** — execute through native virtual-pointer/keyboard and structured adapters; keep the execution and final policy path narrow.
4. **Explain & guard** — draw pointers/annotations on a click-through overlay, ask before consequential actions, keep an audit log, stop instantly.

The user speaks or types; the agent works while they watch and can interrupt at any time.

## 2. Goals

| Goal | Target |
|---|---|
| Time to first action | < 500 ms p50 |
| Tight click loop (complete local visual path; hypothesis) | < 250 ms p50 |
| Structured action (e.g. launch app) | < 50 ms |
| Local-only mode | zero frames leave the machine |
| Crash recovery | < 2 s, no stuck keys/buttons |
| Task suite success | ≥ 70% on 20 defined tasks (v1) |
| Idle overhead | < 5% CPU, < 10%/h battery |

## 3. Non-goals

- Multi-user, remote control, lock-screen operation.
- 30 fps video understanding. We sample frames; we are not a video model.
- Pixel-perfect reproduction of Skydive's voice naturalness.
- A general plugin marketplace in v1.

## 4. Target environment

Verified on this machine:

- Wayland session, Hyprland 0.57.2, PipeWire 1.6.
- RTX 3050 Laptop 6 GB + Intel iGPU (hybrid graphics).
- A read-only runtime probe confirmed screencopy v3, virtual-pointer v2, virtual-keyboard v1 and toplevel-export v2.
- `gtk4-layer-shell`, `at-spi2-core`, `wtype`, `wl-copy`, `hyprctl`.
- `/dev/uinput` root-only; no `ydotool`/`dotool`. Native input needs neither.
- Hyprland portal has ScreenCast/GlobalShortcuts/InputCapture but no RemoteDesktop/libei injection.

Assumption: Hyprland remains the compositor. Other wlroots compositors are a later port.

## 5. Architecture

```
┌──────────────────────────── user ────────────────────────────┐
│  hotkey / voice / typed instruction                          │
└───────────────────────────┬──────────────────────────────────┘
                            ▼
┌──────────────────── skynet-agent (Python) ───────────────────┐
│  Session state machine                                       │
│  Router: structured → local VLM → optional cloud             │
│  One-model baseline; separate grounder/planner as candidate  │
│  Proposal validation · policy context · verifier · audit log │
└───────────────┬──────────────────────────────┬───────────────┘
                │ JSONL + memfd over Unix socket│ HTTP (local model)
                ▼                              ▼
┌──────────────────── skynetd (Rust) ──────────┐   ┌─────────────────────┐
│  Capture: focused-window export or screencopy │   │ llama-server        │
│  Context: hyprctl + observation metadata      │   │ Jedi-3B-1080p default│
│  Input: virtual-pointer + virtual-keyboard    │   │ (GGUF, tool-call)   │
│  Future helper: separate uinput injector     │   └─────────────────────┘
│  Final policy gate · sealed memfd frames      │
│  Damage-driven capture · release/watchdog     │
└───────────────┬──────────────────────────────┘
                │ overlay commands
                ▼
┌──────────────── skynet-overlay (GTK4 layer-shell) ───────────┐
│  pointer ring · circles · arrows · text cards · clear        │
│  input region empty → click-through · no keyboard focus      │
└──────────────────────────────────────────────────────────────┘
```

Three processes, one socket, sealed shared-memory frames. The daemon owns the model-facing execution and final policy gate. This bounds untrusted model output; it does not defend against a compromised same-UID process using the same session's sockets or Wayland protocols.

## 6. Processes and responsibilities

### 6.1 `skynetd` (Rust)
- Owns the Wayland connection for capture and native virtual input.
- Serves context and sealed-`memfd` frames over `$XDG_RUNTIME_DIR/skynet/daemon.sock`; image bytes are never inline JSON.
- **Authoritatively validates and policy-checks every action immediately before execution**, including target/session freshness, confirmation capability and rate limits.
- Handles global-stop events. Physical-input activity requires a separately tested compositor integration or narrowly permissioned metadata observer; ordinary Wayland does not expose other clients' HID input.
- Releases owned keys/buttons on normal exit, panic and disconnect. Resource-destruction and supervisor behavior under `SIGKILL` must be tested, not assumed.
- Runs as the user. Native virtual input needs no `/dev/uinput` access. A future `uinput` fallback is a separate privileged helper with its own IPC and unit; it cannot silently become part of this user-session daemon.

### 6.2 `skynet-agent` (Python)
- Runs under `skynet-agent-local.service` with no external network route; the thin `skynet` CLI forwards requests to it and never opens a separate model/frame loop.
- Session state machine, router and model proposal loop.
- Validates proposals and supplies policy context; the daemon makes the final execution decision.
- Model clients use `$XDG_RUNTIME_DIR/skynet/llama.sock`; optional cloud calls go through a separate opt-in broker, not this local-only agent.
- Post-action verification and retry.
- Writes the audit log without secrets; raw frames remain in memory unless explicit debug recording is enabled.

### 6.3 `skynet-overlay` (GTK4 + layer-shell)
- Subscribes to overlay commands from the daemon (or agent via daemon).
- Renders vector primitives on the `overlay` layer.
- Fully click-through; no keyboard interactivity.
- Clears on the global stop chord, stop command, or session end. Bare `Esc`×2 is conditional on a tested non-invasive key observer and is not the baseline.

## 7. IPC

- Transport: Unix domain socket, newline-delimited JSON (`JSONL`) for control; `SCM_RIGHTS` for sealed `memfd` frame descriptors.
- Path: `$XDG_RUNTIME_DIR/skynet/daemon.sock`; directory `0700`, socket `0600`, same-UID peer check. Same-UID is process separation, not protection from a compromised process running as the user.
- Frame metadata describes the observation target, geometry, scale, transform, timestamp and sequence. Never inline base64 or write routine PNG files.
- Frames use `memfd_create` directly; no new dependency is needed. **Before sending any descriptor**, the daemon stops writing, applies `F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL`, and establishes a read-only mapping. Sealing is mandatory, not optional. On any failure, close the unpublished frame and fail capture; never publish a potentially mutable descriptor.
- Each published slot has a reader lease. `frame.release {seq, lease}` acknowledges completion. A slot is replaced only after its lease is released; otherwise allocate a new sealed frame, never overwrite a reader's bytes. Disconnect drops all leases owned by that connection and closes its descriptors; daemon cleanup releases unused slots. A delayed reader may retain its sealed old frame while newer frames use other slots. Test delayed readers, reconnects, mutation attempts, sender crash and descriptor leaks.
- PNG/JPEG encoding and persistent recording are explicit debug operations with a visible indicator.

Request/response:

```json
{"id":"r17","op":"context.get"}
{"id":"r17","ok":true,"result":{"active":{...},"monitors":[...]}}
```

```json
{"id":"r18","op":"frame.get","fresh_after_seq":8122,"max_width":1280}
{"id":"r18","ok":true,"result":{"fd_index":0,"lease":"lease-8123","seq":8123,"target":{"kind":"window","address":"0xabc"},"width":1600,"height":1000,"format":"BGRA","stride":6400,"ts":1766000000.123}}
```

Events (server push):

```json
{"event":"user.activity","kind":"pointer","ts":...,"source":"compositor-or-observer"}
{"event":"action.done","id":"a42","ok":true,"ms":7}
{"event":"frame.ready","target":{"kind":"window","address":"0xabc"},"seq":8124}
{"event":"error","code":"capture_lost","msg":"..."}
```

## 8. Observation and frame path

1. **Focused window first.** Use `hyprland_toplevel_export_manager_v1` for the active window where possible. Its protocol can omit the cursor and avoids unrelated monitor content. Layer-shell overlay exclusion is **not assumed**: Phase 0 must detect it and fall back to monitor capture when required popups are clipped.
2. **Monitor fallback.** Use `zwlr_screencopy_manager_v1` per monitor for full-screen/transient content or when window export is unsuitable. No giant multi-monitor composite.
3. **Damage-driven observations.** Notify on actual changes, cap routine sampling at 12 fps when needed, and let the agent request a fresh frame with `fresh_after_seq`. Do not wait indefinitely for new damage after an action; poll/fallback when the screen is unchanged. No 30 fps requirement.
4. **Preprocess in memory.** Downscale/crop in the daemon, pass BGRA (or RGB conversion if required) through sealed `memfd`. Encode only at the model client boundary if its HTTP API requires it; never make a persistent PNG the normal intermediate.
5. **Latest-wins, at most one pending frame.** Reject stale observations and frames whose target identity changed. Pause capture when no session is active.

No capture loop blocks on the model. In local mode the frame pipeline stays in memory; the model server is a separately sandboxed local process with no Internet access, subject to the swap/core-dump caveats in [SAFETY.md](SAFETY.md).

## 9. Context

Daemon polls/derives on demand:

```json
{
  "active": {"class":"firefox","title":"...","workspace":2,"rect":[0,0,1920,1080],"floating":false},
  "monitors": [
    {"name":"eDP-1","x":0,"y":0,"w":1920,"h":1080,"scale":1.25,"transform":0,"focused":true}
  ],
  "clients": [{"class":"Alacritty","title":"~","workspace":1,"rect":[...]}]
}
```

- Source: `hyprctl -j monitors`, `-j clients`, `-j activewindow`.
- Optional: AT-SPI node for the focused window (async, timeout 150 ms, never blocking).

## 10. Observation, target and coordinate model

Every observation and coordinate action carries a typed target. Never infer the target from an unlabelled `x,y`:

- `window`: Hyprland window address, capture dimensions, current logical rectangle, transform and containing monitor.
- `monitor`: connector name, logical origin/size, scale and transform.

Model coordinates are normalized **0..1 within that exact observation target**, top-left of its captured content. The daemon validates target identity and freshness, then maps window-local coordinates through its current logical rectangle or monitor-local coordinates through its output mapping. Reject a stale address rather than retargeting a newly focused window.

Virtual-pointer `motion_absolute` takes `(x, y, x_extent, y_extent)`. Use output-specific virtual pointers where available, and test mixed scale/rotation because protocol coordinate extents are not equivalent to cropped image dimensions. Window export ignores compositor-set geometry and can clip popups; use the actual capture metadata, not assumptions about decorations. Physical pixels, logical compositor coordinates and normalized model coordinates remain distinct throughout the schema.

## 11. Action proposal and schema

Every proposal has a schema version, ID, target, observation sequence, normalized coordinates where relevant, and machine-checkable expectations. A model confidence is an uncalibrated score and cannot authorize execution.

**Trusted operation context.** For consequential operations, a daemon-trusted structured adapter supplies an `effect` such as `send`, `delete`, `purchase`, `upload` or `share`, with canonical parameters it can verify (recipient, fixture object ID, amount, path). Model-supplied labels, confidence or screenshots are not proof. An AT-SPI state/action assertion is used only after validating the target application's identity and control role/state.

Raw clicks/keys/drags have `effect:"unknown"` by default. **In every app and every policy mode, unknown raw input is confirm-or-deny**, never an automatic `allow`. A per-action confirmation may show only the facts actually known: coordinates, target app and observation; it must not invent a semantic effect or recipient. An explicit user-delegated, bounded app/task scope may authorize reviewed routine sequences through a daemon-owned capability, but does not turn unknown effects into trusted ones. The daemon never claims to recognize send/delete/purchase from coordinates alone. Only a constrained fixture or reviewed adapter can produce a verifiable `effect:"navigate"`; a model cannot self-declare it. Permissive mode relaxes only adapter-verified routine operations.

```json
{"v":1,"id":"a42","action":"click","target":{"kind":"window","address":"0xabc","observation_seq":8123},
 "x":0.42,"y":0.71,"button":"left","count":1,"effect":"unknown",
 "expect":{"active_window_class":"firefox","title_contains":"Filters"},
 "confidence":0.82,"timeout_ms":1500}
```

```json
{"v":1,"id":"a43","action":"adapter.send","target":{"app":"fixture-mail","window":"0xdef"},
 "effect":"send","parameters":{"draft_id":"fixture-17","recipient":"test@example.invalid"},
 "expect":{"fixture_state":"sent"}}
```

The second example is valid only through the daemon's fixture-mail adapter; it is not a generic browser-send API.

Supported ops:

| Op | Fields | Notes |
|---|---|---|
| `move` | `x,y` | absolute, no click |
| `click` | `x,y,button,count` | count 1 or 2 |
| `scroll` | `x,y,dx,dy` | dx/dy in notches |
| `type` | `text` | UTF-8; no secrets; terminal policy applies |
| `key` | `keys[]` | e.g. `["CTRL","S"]` |
| `drag` | `from,to,duration_ms` | always releases the button |
| `wait` | `ms` | max 5000 |
| `focus_window` | `class` or `address` | via `hyprctl dispatch focuswindow` |
| `launch` | `command` | allowlisted binaries only |
| `terminal.command` | `utf8_command_with_enter` | daemon-owned restricted session/fixture only; exact confirmed action |
| `run_program` | `executable`,`argv[]`,`shell:false` | allowlisted fixed argv, no shell parsing |
| `adapter.*` | adapter-specific `effect`,`parameters` | trusted adapter verifies operation and target |
| `overlay.point` | `x,y,label` | draw a pointer ring |
| `overlay.circle` | `bbox,label` | draw a circle/box |
| `overlay.text` | `text,anchor` | on-screen card |
| `overlay.clear` | — | remove all marks |
| `stop` | — | abort session |

Validation rules:
- Finite coordinates outside 0..1 are rejected, not silently clamped. Non-finite values are invalid JSON.
- Target address/name, observation sequence and geometry must still match immediately before execution.
- Text length cap (e.g. 4000 chars), measured and injected with an explicit Unicode/IME policy; never assume synthetic keys cover every Unicode character.
- Key names from a fixed allowlist; modifier state normalized.
- `launch` only from `config.policy.allowed_commands` with fixed argv templates; `run_program` uses an allowlisted executable and explicit fixed argv array with `shell:false`, never a model-generated shell.
- Every action gets an ID and a timeout.
- The daemon repeats schema, policy, session and confirmation checks before injection.
- **MVP:** no autonomous typing/commands in arbitrary real terminals. Window metadata and screenshots cannot prove a clean shell prompt, existing line content or execution state. `terminal.command` is allowed only inside a daemon-owned restricted session or controlled fixture whose canonical prompt state and process lifecycle are directly observable. It contains exact UTF-8 command bytes plus Enter, bound to that session, prompt generation and approval; reject CR/LF/NUL, nonempty prompt input and focus/session changes. Quoting/substitutions are still command execution and receive the same explicit approval, not a shell-safety guarantee. For real commands, use `run_program` with an allowlisted executable, fixed argv array, `shell:false`, controlled environment and no shell parsing.
- `expect` supports executable predicates (`active_window_class`, `title_contains`, `workspace`, fixture state), not only natural-language descriptions.

## 12. Control loop

```
observe   → fresh frame + typed target + context (+ AT-SPI if cheap)
route     → can this step be done structurally?  ── yes → propose structured action
                                                 └ no  → local VLM proposes next action
validate  → schema + target identity + coordinates + observation freshness
policy    → agent supplies context; daemon authoritatively allow / confirm / deny
execute   → daemon rechecks target/session/confirmation, then injects
verify    → machine-checkable state predicate; screenshot/context diff as fallback
retry     → max 2, then ask the user or stop
```

State machine:

```
idle → listening → observing → acting → verifying
         │            │           │
         └────────────┴───────────┴→ paused ──→ stopped
```

- `paused`: a trusted global-stop event, observed physical activity where supported, or "stop".
- `stopped`: terminal until a new session starts.
- Any error transitions to `paused` with a user-visible reason.
- A global compositor shortcut is the baseline reliable stop mechanism. Do not claim any-key/any-mouse preemption until its observer has passed the Phase 0 test.

## 13. Model strategy (summary)

- **Router** (no model): intent + app context + known commands. Coverage is measured, not assumed.
- **Baseline VLM** (Jedi-3B-1080p; Qwen3-VL-4B-Instruct fallback): grounding, OCR and next action in one server. Benchmark its full latency before splitting.
- **Alternative** (2B grounder + planner): adopt only if end-to-end accuracy/latency improves and the complete VRAM budget fits.
- **Verifier** (no model by default): executable state predicates + optional screenshot diff. Model only on mismatch.

Details and candidates: [MODEL.md](MODEL.md).

## 14. Voice (phase 3)

- Default: push-to-talk (`whisper.cpp` or `faster-whisper`), no always-on mic.
- Optional: VAD + wake phrase; barge-in while the agent is acting.
- TTS: Piper (local) by default; cloud optional.
- Echo control: mute uplink while TTS plays; AEC if always-on.

## 15. Safety (summary)

- The **daemon** enforces policy in front of every injection; deny list, confirmation capabilities, allowlist.
- Confirmation pauses for send/delete/purchase/share/permission changes.
- Screen content is untrusted input; never treated as instructions.
- No shell execution by the model; `launch`/`run_program` are allowlisted with fixed argv. No autonomous typing/commands in arbitrary terminals; controlled sessions only.
- Reliable global stop through compositor/global-shortcut integration; resource cleanup under normal exit and `SIGKILL` is measured separately.
- Audit log is local JSONL; frames are memory-only unless debug recording is explicitly enabled.

Details: [SAFETY.md](SAFETY.md).

## 16. Privacy modes

| Mode | Frames leave machine | Model | Use |
|---|---|---|---|
| `local` (default) | never | one local VLM; optional split only after benchmark | sensitive work |
| `hybrid` | only on escalation, downscaled, opt-in per session | local + cloud planner | hard tasks |
| `cloud` | per request | cloud planner | best quality, explicit consent |

The normal frame path is memory-only in every mode. Explicit debug recording is visible, opt-in and excluded from local-mode tests. Cloud providers have their own retention policy; local memory-only transport does not imply cloud non-retention.

## 17. Configuration

`~/.config/skynet/config.yaml`:

```yaml
capture:
  target: focused-window  # focused-window | focused-monitor
  max_fps: 12             # cap, not a requirement to produce unchanged frames
  max_width: 1280
  transport: memfd
  pause_when_idle: true

input:
  backend: native         # native = virtual-pointer + virtual-keyboard; uinput = fallback
  animate_pointer: false  # direct absolute motion by default
  pointer_speed: 1400     # optional animation only
  terminal_mode: disabled # disabled | daemon_owned_session_only
  restore_focus: true

model:
  local:    {provider: llama.cpp, socket: "${XDG_RUNTIME_DIR}/skynet/llama.sock", model: "Jedi-3B-1080p"}
  cloud:    {enabled: false, model: "gpt-6.1-terra", confirm_per_session: true}

policy:
  mode: balanced          # strict | balanced | permissive
  confirm: [send, delete, purchase, share, permissions, unknown_raw_input]
  deny:    [sudo, mkfs, dd, "rm -rf", keychain, diskutil]
  max_steps: 40
  max_seconds: 300
  allowed_commands: [firefox, alacritty, code, nautilus, mpv, gimp]

privacy:
  mode: local             # local | hybrid | cloud
  retain_frames: false
  audit_log: true

ui:
  hotkey: "SUPER+SHIFT+SPACE"
  language: en
```

## 18. Proposed repo layout

```
SkyNet/
├── README.md
├── DESIGN.md
├── PROBLEMS.md
├── MODEL.md
├── SAFETY.md
├── ROADMAP.md
├── EVALUATION.md
├── ADR-0001.md
├── SKYDIVE-RESEARCH.md
├── daemon/            # Rust: skynetd, capture, input, proto
├── agent/             # Python: loop, router, policy, clients
├── overlay/           # GTK4 layer-shell overlay
├── config/            # example config, native-only systemd unit
├── tasks/             # eval task definitions + fixtures
└── scripts/           # setup, model download, benchmarks
```

## 19. Failure and recovery

- Normal daemon/agent exit → release owned inputs, clear overlay and destroy frame descriptors.
- `SIGKILL` → no in-process cleanup can run. Test virtual-input resource destruction and an independent supervisor; do not claim watchdog coverage of that process's own forced death.
- Capture lost (monitor unplugged, window closed, compositor reload) → pause; reject actions against stale targets; re-acquire on resume.
- Model server down → router continues with already validated structured actions; otherwise pause with a clear error.
- Stuck modifier/drag → release guard plus independently supervised cleanup, measured under normal exit and forced kill.

## 20. Open questions and next measurements

1. Do virtual-pointer absolute coordinates and output mapping remain exact across mixed scale, rotation and negative monitor origins?
2. Can virtual-keyboard injection type the required Unicode/IME cases without layout-specific remapping problems?
3. Does toplevel export exclude the overlay and capture menus/popups adequately for the task suite?
4. Can damage-driven capture plus explicit fresh-frame requests avoid both stale frames and unchanged-screen stalls?
5. What reliable mechanism observes physical activity without capturing sensitive input content?
6. How reliable is AT-SPI on the user's actual apps (Firefox, Electron, GTK4)?
7. Is one Jedi-3B-1080p (or pinned Qwen3-VL-4B fallback) faster and more accurate overall than a split grounder/planner at the chosen resolution?
8. What is total VRAM, including weights, projector, KV cache and CUDA runtime, under the real workload?
