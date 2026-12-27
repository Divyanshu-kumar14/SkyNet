# Phase 2.5 — Continuous visual perception

SkyNet can sample the desktop locally while the agent is idle, answer a read-only visibility question, and then execute a normal desktop task with its existing grounding checks. Observation starts disabled on each service start.

## Controls

Run these commands against the authorized local agent. For voice, ask **“What is currently visible?”** with the configured wake phrase when required.

```sh
skynet perception enable --idle-fps 1 --active-fps 6
skynet perception visible
skynet perception status
skynet perception pause
skynet perception resume
skynet perception disable
```

`enable` sets the rates and privacy options for this service instance. `resume` restores the paused settings, including exclusions. `--exclude 'private*'` matches application class, window title, or compositor address case-insensitively. With exclusions configured, continuous observation accepts only explicitly scoped window frames. An overlapping excluded window cannot be reliably masked in a monitor capture. An excluded or nonfocused window frame is refused before the agent reads pixel bytes.

`--pressure-fps` caps sampling under CPU load, `--load-per-cpu` sets the load threshold, and `--model-interval-s` spaces automatic model requests. The daemon defaults to a 12 FPS ceiling. The user’s capture configuration can set `capture.max_fps` up to 30, subject to the backend, compositor, resolution, accessibility latency, and resource pressure.

## Pipeline and freshness

- The managed daemon provides one latest sealed memfd. An idle heartbeat renews the watchdog without requesting capture. A continuous reader requests one sample at a time. Foreground context and frame reads keep a short capture lease so task verification can continue across model calls. The Wayland backends can wait for damage during foreground capture and fall back to an immediate sample at their deadline. Idle observation uses timed samples to detect metadata and accessibility changes that need no compositor damage.
- The frame response provides native capture generation, focus identity, capture duration, and age since publication. The agent uses its monotonic clock and request timing to conservatively estimate publication time. It detects exact differences in the delivered pixels and uses a downsampled 8×8 tile grid to locate significant changes. A tile match never suppresses an exact change. Focus changes and pixel changes prioritize inspection of the focused AT-SPI tree, with periodic inspection on static screens.
- The world state keeps one observation, up to 32 visible element labels, eight dialogs, 12 recent change summaries, and the active task ID. Accessibility data is scoped to the focused window. Accessible password and sensitive nodes suppress visual inference. On sparse accessibility data the agent can describe a small changed region of a pinned window, a reduced-resolution window, or the authorized monitor. A monitor visibility question can request a monitor-wide description. The model uses the existing local admission controller, with background priority for automatic requests.
- Each model description carries its source sequence. A completion applies only to the same authorized scene and cannot update focus, elements, or other authoritative fields. An unchanged scene can reuse an earlier description. A visibility answer requires a sample captured after the question. Grounded actions use foreground observations and the daemon’s target and focus checks. The continuous reader cannot register a frame as presented for action grounding.
- Pause and disable clear the agent’s view and cancel pending visual inference. Lock, stop, and secure capture restrictions remain enforced in the daemon. Screenshot bytes are transient in sealed descriptors and the current in-memory sample or inference request. Managed idle capture leases are released after a short grace period. The agent does not save screenshots or send them to an external endpoint. Screen labels and visual descriptions are untrusted output.

## Matched Wayland benchmark

A nested Hyprland session opened basic, dialog, and menu GTK fixtures. Each path answered three visibility questions per window and switched to a named workspace after a focus change. The baseline used the existing screenshot observer and sent each query to the resident local VLM. Continuous mode used the same VLM, one idle sample per second, and a 30 FPS ceiling. The harness injected a finalized ASR transcript to verify the voice intent and used the local agent socket for the benchmark requests. [Live measurements](../results/phase2.5/live-wayland.json)

| Measurement | Screenshot per query | Continuous |
| --- | ---: | ---: |
| VLM requests across nine visibility queries | 9 | 4 |
| Nonempty descriptions | 9/9 | 9/9 |
| Correct workspace actions | 3/3 | 3/3 |
| Visibility query latency, p50 / max | 1,719 / 2,351 ms | 173 / 2,600 ms |
| Last visibility query plus action, p50 | 1,814 ms | 171 ms |
| Action latency after changing focus, p50 | 86 ms | 104 ms |
| Idle CPU, percentage of one core | 4.50% | 5.25% |
| Active CPU, percentage of one core | 14.36% | 44.66% |

Continuous mode reduced VLM requests by **55.6%** and matched the requested focus on all nine queries. It surfaced the dialog on all three dialog queries. The answered observation was 17.61 ms old at the median and 315.95 ms at the maximum. Native capture duration was 32.52 ms at the median and 472.04 ms at the maximum. The continuous frame request including wait and transfer took 50.44 ms at the median. The baseline screenshot observer took 5.58 ms at the median to acquire its frame, including reads of already published frames. Agent pixel processing and world-state construction took 3.42 ms at the median, separate from capture and AT-SPI IPC. Three sampling attempts were rejected during the run. The VLM recorded zero failed or discarded descriptions.

The focus-churn probe published 16.7 observations per second at a configured 30 FPS ceiling. Idle published 1.0 observation per second. High-rate sampling during focus churn cost about 45% of a single core in this fixture, supporting the lower default active rate of 6 FPS. CPU totals cover the daemon, agent, and benchmark client. Both runs shared the existing local model on an RTX 3050. Across 40 host GPU samples, aggregate usage ranged from 4,412 to 4,420 MiB with a median of 4,412 MiB.

Reproduce with the local llama socket available:

```sh
SKYNET_EVAL_MODEL_SOCKET="$XDG_RUNTIME_DIR/skynet/llama.sock" \
  ./scripts/test-session --timeout 220 -- ./scripts/test-agent-service --phase25-demo
```

## Change detection and action safety

The labeled benchmark compares 240 frame pairs at 1280×720. The combined detector identified all 160 labeled changes, including 40 one-pixel events and 40 accessibility-only critical events. It also flagged 40 of 80 labeled negatives, all cosmetic edits. The downsampled tile grid alone missed every one-pixel event in this set. The artificial labels illustrate aliasing and the exact-change tradeoff. A downscaled capture can lose details before the exact comparison. A transient can begin and end between samples. [Change measurements](../results/phase2.5/change-detection.json)

The isolated native stale-target check exercised focus change, window close, monitor removal, and agent disconnect during approval. All four scenarios prevented stale clicks from dispatching. The test uses disposable GTK windows and a nested compositor. [Stale-target results](../results/phase2.5/stale-target.txt)

The live workload measures workspace targeting, focus identity, and recognition of one fixture dialog. Pointer safety is covered by the separate stale-target check. Physical microphone input, general-purpose visual grounding accuracy, and detection error rates on natural desktop workloads remain unmeasured.
