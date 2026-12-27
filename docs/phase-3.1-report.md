# SkyNet Phase 3.1 desktop experience

## Interaction

**SkyNet Assistant** opens a compact native GTK4 panel on the focused Wayland output. It uses the system theme and text labels for runtime states. Hyprland users can opt in to **Super+Alt+A** (chosen to avoid Omarchy's `Super+Space` menu). **Enter** asks the local model and streams the reply. **Run task** releases keyboard focus and hands the request to the desktop runtime. Pending confirmations stay in the existing daemon-authorized GTK dialog. The panel releases exclusive keyboard input when that dialog is pending. **Escape** closes the panel.

**Start microphone** enables continuous local transcription while the panel is open. The partial transcript and final text are shown separately from the prompt. **Use transcript** copies the final text into the prompt for review. Muting, closing the panel, losing the agent connection, or stopping the session ends capture. To switch PipeWire inputs, mute the microphone, change the input in Settings, and start it again. **Read aloud** uses optional local speech synthesis.

The dashboard shows active tasks and the eight most recent finished tasks. It shows background progress through the runtime’s queue and execution phases. A cancellation request stays in progress until execution acknowledges it. If a desktop action fence remains unconfirmed, the dashboard continues to show the cancellation as unresolved. Runtime and model availability, queue limits, failures, and emergency-stop status are visible in the panel. The emergency-stop button uses the reserved runtime control path and can fall back to the separate stop broadcaster. Super+Shift+Space uses the compositor’s independent global shortcut when configured.

## Settings

- Continuous listening and background screen observation each require an explicit action. A task you start may still inspect its target window through the existing daemon controls.
- The queue limit applies to waiting background tasks. It is saved across agent restarts. The runtime retains control of concurrent execution limits.
- Contextual memory and retention use the existing local memory store. Proactive assistance and desktop notifications use the configured proactive profile and its existing authorization scope.
- The model setting accepts a model ID from `config/models.lock` and persists the selection. Start the matching local model server separately.
- The panel reports local operation. The optional cloud broker requires session-scoped authorization for reviewed data. Cloud operation from this panel is unavailable.

## Runtime integration

The agent permits two desktop watch connections. Each connection sends a full snapshot on connect, coalesces task and system changes, and reconciles against a periodic snapshot even when event delivery drops. Connection generations permit revision numbers to restart after reconnect. The GTK client discards stale snapshots and task revisions, retaining one pending snapshot and one bounded response buffer. Workers handle IPC and audio so those operations do not block GTK’s main thread.

## Validation

Run the native checks in a disposable nested Hyprland session from the checkout. The optional model socket points to an already running local model. The default idle sample lasts two minutes.

```sh
cargo build --workspace --locked
SKYNET_EVAL_MODEL_SOCKET="$XDG_RUNTIME_DIR/skynet/llama.sock" \
  ./scripts/test-session --timeout 230 -- ./scripts/test-desktop
./scripts/check
```

The nested session used Hyprland 0.57.2 and GTK 4.24.2 with a debug build and test-generated keyboard input. Both outputs passed placement checks at 100% and 125% scaling. Fullscreen activation, keyboard dismissal, streamed text, daemon and agent restarts, and delivery of the independent emergency-stop shortcut passed. A second session without a model socket verified the model-unavailable status. [Native evidence](../results/phase3.1/native.json)

| Measurement | Observed result |
| --- | --- |
| Launch to first observed GTK frame callback | 326.83 ms |
| Streaming update to GTK frame callback | 10.16 ms median and 10.48 ms maximum across 13 callbacks |
| Panel idle CPU over 120 seconds | 0.30% of one logical core |
| Panel resident memory over 120 seconds | 149.43 MiB at the start and 149.89 MiB at the end |
| Local inference with panel visible | 59.37 ms median, three requests |
| Local inference with panel closed | 60.93 ms median, three requests |

GTK callback timing measures UI scheduling. Resident memory includes shared mappings. The inference comparison uses interleaved short requests to an already running local model, with three samples per condition. The sample is too small to establish a performance difference.

The repository check passed with 944 Python tests and 346 Rust tests. Three Rust tests were ignored. Coverage includes target-specific microphone capture, input disconnect and recovery, permission denial, and task cancellation fencing. [Repository check results](../results/phase3.1/checks.json)

Physical microphone hotplug, audible speech playback, and screen-reader behavior still need testing on a desktop session. The package staging test passed. A fresh package install was outside this run.
