# Batch 17 capture and input

Baseline is `7a7bc29`. Release binaries from both revisions ran on the same machine inside disposable nested Hyprland sessions. Capture and input used the native Wayland protocols, on a fixed headless output with fixture applications. These measurements cover a live compositor with virtual input. Physical display and hardware input timing remain unmeasured.

## Pipeline audit

- Capture resolves the target through Hyprland IPC, negotiates Wayland SHM and waits for copy readiness. The compositor wait dominates full-resolution capture. Tight buffers are normalized in place and sealed directly when the compositor has released its writable mapping. Downscaling samples padded or inverted SHM directly. If the seal needs a compositor sync, the wait shares the capture deadline and the fallback publishes a separate sealed memfd.
- The capture registry, daemon registry and freshness checks share the sealed descriptor in process. SCM_RIGHTS transfers an independently owned descriptor to the client. The client reads directly into immutable bytes, closes the descriptor and releases the lease. Superseded unpublished frames and disconnected clients' leases are reclaimed. Existing seal and mapping checks stay at the registry boundary.
- The daemon retains one unpublished candidate. The input worker has one queued slot, and the execution guard checks connection liveness as well as the existing observation, focus and policy gates. The capture worker sleeps while inactive and discards in-flight completions that cross a capture generation. The pinned compositor event socket is readiness-driven, budgets each read and closes on disconnect before a retry.
- Capture updates output bindings from the Wayland registry and refreshes target geometry when compositor events invalidate an in-flight capture. It drops frames taken during geometry transitions and resamples the live target. Input rechecks target geometry and output before native injection. Existing coordinate checks govern fractional scaling and transforms. Shutdown and pause continue to cancel active actions, including release of held input.
- Model encoding remains at the HTTP boundary. The fixture loop measures capture, native injection and exact application-state verification. Model, network and AT-SPI time are outside that loop. Remaining daemon wakeups include signal, watchdog and confirmation polling.

## Live compositor capture

`scripts/test-session --timeout 240 -- ./scripts/test-capture`, 60 seconds each for 1920 × 1080 window and monitor capture, capped at 12 fps. The baseline and first Batch 17 run met the 20 ms p95 gate. They recorded zero capture errors or deadline misses and kept routine frame transport in memory.

| Metric | Window baseline | Window Batch 17 | Monitor baseline | Monitor Batch 17 |
| --- | ---: | ---: | ---: | ---: |
| Frames | 720 | 720 | 719 | 720 |
| Capture p50, ms | 17.23 | 17.28 | 17.62 | 13.57 |
| Capture p95, ms | 19.96 | 19.84 | 19.45 | 19.76 |
| Capture p99, ms | 25.38 | 22.94 | 21.88 | 22.00 |
| IPC p95, ms | 1.26 | 1.16 | 1.31 | 1.12 |
| Screencopy p95, ms | 18.08 | 18.01 | 17.63 | 18.06 |
| Copy and seal p95, ms | 1.20 | 1.18 | 1.08 | 1.18 |
| Unchanged-screen fresh capture, ms | 256.55 | 250.40 | 255.21 | 250.65 |

Normalization is timed with copy and seal in Batch 17. Stage percentiles are calculated independently.

The final 60-second-per-target rerun also produced 720 frames per target with zero capture errors or deadline misses. Its p95 missed the 20 ms gate at 20.81 ms for the window and 21.57 ms for the monitor. Screencopy p95 was 18.70 ms and 19.77 ms, respectively.

A later matched 15-second check showed window and monitor p95 of 20.58 and 23.23 ms on the baseline, then 18.52 and 18.10 ms on Batch 17. Both revisions delivered 180 frames per target without errors or deadline misses. Capture p95 varied across runs on both revisions.

## Fixture loop and idle daemon

The fixture loop used `scripts/bench-physical --in-session` after switching each disposable session to one fixed headless output. Early runs on the parent-driven output encountered geometry changes and copy timeouts. Exact coordinate verification rejected the stale observation. The fixed-output comparison controls for the changing parent geometry.

Idle daemon CPU is the change in `/proc/PID/stat` user and system ticks over 10 seconds with no bound agent. Context switches sum voluntary and involuntary switches in each daemon thread. RSS is the final `VmRSS` sample. Logind was disabled in the isolated benchmark. Active capture CPU is the harness's child rusage over its 10-second unchanged-screen sample.

| Metric | Baseline | Batch 17 |
| --- | ---: | ---: |
| Exact fixture actions | 200/200 | 200/200 |
| Loop p95, ms | 52.88 | 53.64 |
| Capture subprocess p95, ms | 35.35 | 35.72 |
| Input subprocess p95, ms | 18.11 | 18.68 |
| State verification p95, ms | 0.22 | 0.23 |
| Active capture CPU, % of one core | 2.27 | 2.95 |
| Idle daemon CPU, % of one core | 0.7 | 0.5 |
| Idle daemon thread context switches | 4,039 | 2,684 |
| Idle daemon RSS, KiB | 7,296 | 6,980 |

Both revisions passed the fixture gates. The idle daemon recorded 34% fewer context switches. The loop p95 and active capture CPU were higher in this pair of runs. The subprocess timings include startup and Wayland setup on every iteration.

## Synthetic measurements

| Operation | Baseline p50 / p95 | Batch 17 p50 / p95 |
| --- | ---: | ---: |
| Python sealed memfd read, 8.3 MB | 7.118 / 7.913 ms | 0.682 / 0.912 ms |
| Rust resize, 1920 × 1080 to 1280 × 720 | 1.323 / 1.380 ms | 0.456 / 0.655 ms |

Each measurement used 120 operations. The Python test isolated the read and conversion into immutable bytes. CPU time went from 938.5 to 88.4 ms and process peak RSS from 38,896 to 35,436 KiB. The Rust test measured optimized nearest-neighbor sampling of a preallocated input frame.

## Verification

The native suite covered hotplug with a persistent capture connection, 100 points across fractional-scale and rotated outputs, emergency stop and held-input release, and recovery after focus changes, monitor removal and client disconnect. Native stale-target coverage passed with the test surface and the GTK confirmation surface. Rust regressions passed the 100-cycle connection descriptor check and the SIGKILL frame lease reclamation check. The full native lifecycle suite stopped at its external `check-fds` step because the session harness could not read the protected daemon’s `/proc/PID/fd` on either revision.
