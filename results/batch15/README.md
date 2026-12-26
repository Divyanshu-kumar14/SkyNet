# Batch 15 — inference profiling on RTX 3050

Measured 2026-12-26 on the target laptop, using the existing GUI-Owl-1.5-4B-Instruct default. The benchmark ran on the Batch 15 working tree based on `6ca892d`; final stage summaries are derived from the recorded per-request and resource samples. This is a model-only screening experiment. The production launcher, manifest, decoding settings, grounding parser and daemon authorization are unchanged. No experimental profile is promoted.

## Reproduce

See [testing instructions](../../docs/testing.md#batch-15-isolated-inference-profiling). The pinned runtime is llama.cpp `v1.2.0@7b923e60af99239b876f33c192b736623ab573cf` (build 13368, GNU 13.3.0). The lockfile pins Q4_K_M weights (2,497,282,208 bytes) and the Q8_0 multimodal projector (453,974,336 bytes). Both are SHA-256 verified before each server launch. See the [server documentation at that commit](https://github.com/ggml-org/llama.cpp/blob/7b923e60af99239b876f33c192b736623ab573cf/tools/server/README.md) for the supported arguments and timing response.

- GPU: NVIDIA GeForce RTX 3050 6GB Laptop GPU, 6,144 MiB, driver 620.85.02.
- CPU: Intel Core i5-13450HX. RAM: 16,040,220 KiB available to the kernel (16 GB class), swap configured. Kernel: `7.4.0-1-cachyos-bore`, Python 3.14.7.
- Workload: eight labelled clicks across two synthetic screenshots (1440 × 900 settings and 1600 × 1000 browser) from the local grounding benchmark fixture set. See [labels](fixtures/workload.json) and the included images. Workload SHA-256: `40ccab3c9dc2c95b5a0f1942d10e8098df07b5c30c342ba78ed41ed974904cbd`. No user desktop captures are used. Five passes with two adjacent identical requests per case produce 80 planned requests per profile. The client uses the actual production prompt, image resizing, grammar and strict proposal validation. The benchmark uses a 60-second request timeout for slower experimental profiles. Coordinates must fall inside the labelled target to count as a hit.
- Baseline: context 8,192, `-ngl 99`, one slot, image cap 704 (minimum 4), output cap 120, prompt cache enabled on requests. The runtime's documented defaults include automatic flash attention, f16 KV types, batch 2,048, microbatch 512 and an 8,192 MiB host prompt-cache limit. Experiments vary one bounded treatment (Q8 KV also explicitly enables its required flash attention).
- Each treatment starts one resident child server in a private network namespace and uses a private Unix socket. Whole-device VRAM includes desktop usage, sampled with `nvidia-smi` every 200 ms plus query time. The budget is 5,500,000,000 bytes (about 5,245 MiB). On an observed breach the benchmark terminates its owned process. The sampler cannot guarantee detection of brief allocation peaks. Server VmHWM is sampled from `/proc`, and includes file-backed pages.
- Order: baseline, cache-512, kv-q8, ubatch-256 (reporting failure, retried later), context-4096, flash-off, offload-24, image-512, ubatch-256 retry, baseline repeat, short startup trials, trace. Separate PCIe diagnostic windows follow the matched matrix. Initial device temperatures and idle VRAM differ across runs. The matrix is sequential and descriptive, without randomized order or confidence intervals. It cannot establish latency superiority or full-task accuracy non-inferiority. The runner filters ambient llama.cpp and proxy variables. No CUDA visibility, GGML or OMP overrides were present on this host.

## Hypotheses

| Treatment | Hypothesis and risk |
| --- | --- |
| `cache-512` | Limit the host prompt cache to 512 MiB. Potentially lower RAM during long sessions, with possible eviction or cache misses. |
| `kv-q8` | Use Q8_0 keys/values and enable flash attention to reduce GPU KV memory. Quantization can affect output and decode throughput. |
| `ubatch-256` | Reduce physical microbatch to 256 while retaining logical batch 2,048. Potentially lower compute scratch usage at the cost of extra launches. |
| `context-4096` | Lower the allocated context to 4,096 tokens. Less KV allocation, but less capacity for long tasks. |
| `flash-off` | Test the cost of explicitly disabling flash attention. Potentially higher scratch usage. |
| `offload-24` | Leave some layers on CPU. Potentially lower VRAM, with increased host compute and transfers. |
| `image-512` | Reduce image cap on both server and client to 512. Potentially lower prefill cost, with risk to small-target grounding. |

## Measurements

All latencies below are milliseconds, with nearest-rank percentiles including any failed attempts on complete profiles. Exact values, per-request telemetry and resource samples are in each JSON file. The aborted flash-off profile has no comparable latency distribution.

| Profile | Hits / attempted | Failed / unattempted | Startup | First request | Request p50 | p95 | p99 | Warm repeat p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [baseline](baseline.json) | 80/80 | 0/0 | 1,209 | 2,081 | 1,086 | 1,528 | 2,081 | 1,239 |
| [cache-512](cache-512.json) | 80/80 | 0/0 | 984 | 2,071 | 1,099 | 1,538 | 2,071 | 1,248 |
| [kv-q8](kv-q8.json) | 80/80 | 0/0 | 982 | 2,260 | 1,152 | 1,792 | 2,260 | 1,313 |
| [ubatch-256](ubatch-256.json) | 80/80 | 0/0 | 1,020 | 2,261 | 1,128 | 1,666 | 2,261 | 1,247 |
| [context-4096](context-4096.json) | 80/80 | 0/0 | 986 | 2,214 | 1,126 | 1,642 | 2,214 | 1,288 |
| [flash-off](flash-off.json) | 0/1 | 1/79 | 1,097 | 56 (failed) | — | — | — | — |
| [offload-24](offload-24.json) | 80/80 | 0/0 | 1,092 | 4,306 | 2,776 | 3,340 | 4,306 | 2,970 |
| [image-512](image-512.json) | 70/80 | 0/0 | 1,110 | 2,038 | 1,136 | 1,442 | 2,038 | 1,322 |
| [baseline-repeat](baseline-repeat.json) | 80/80 | 0/0 | 1,129 | 2,280 | 1,141 | 1,674 | 2,280 | 1,299 |

| Profile | Prompt p95 (ms) | Generation p95 (ms) | Decode p50 (tok/s) | Reported context peak / cap | VRAM initial / peak / after (MiB) | Server RSS HWM (MiB) | GPU initial temp (°C) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline | 508 | 1,182 | 51.9 | 1,828 / 8,192 | 10 / 4,414 / 10 | 2,850 | 39.09 |
| cache-512 | 522 | 1,190 | 51.3 | 1,828 / 8,192 | 10 / 4,414 / 10 | 2,851 | 56.50 |
| kv-q8 | 576 | 1,249 | 48.8 | 1,828 / 8,192 | 10 / 3,878 / 10 | 2,851 | 75.66 |
| ubatch-256 | 596 | 1,182 | 49.9 | 1,828 / 8,192 | 104 / 4,410 / 104 | 2,851 | 79.56 |
| context-4096 | 577 | 1,220 | 50.2 | 1,828 / 4,096 | 104 / 3,932 / 104 | 2,851 | 79.94 |
| flash-off | — | — | — | — | 104 / 5,434 / 104 | 2,851 | 81.53 |
| offload-24 | 952 | 2,879 | 21.2 | 1,828 / 8,192 | 104 / 3,304 / 104 | 2,850 | 83.06 |
| image-512 | 400 | 1,262 | 50.6 | 1,668 / 8,192 | 104 / 4,430 / 104 | 2,851 | 79.62 |
| baseline-repeat | 600 | 1,232 | 49.7 | 1,828 / 8,192 | 104 / 4,508 / 104 | 2,851 | 83.12 |

All complete profiles had zero validation or transport failures and complete server timing coverage (80/80). Grounding misses count separately. See [matched comparisons](comparison.json) for paired differences, lost grounding hits and initial VRAM differences. The comparator rejects the incomplete over-budget flash-off report.

Six independent process starts under the baseline settings (including the repeat and four two-request trials using the identical first target) gave startup-to-health samples 1,209, 1,129, 1,024, 1,132, 1,108, 1,024 ms. Startup p50/p95/p99 were 1,108/1,209/1,209 ms. First-request p50/p95/p99 were 2,257/2,282/2,282 ms. With six samples, tail percentiles select the maximum. Artifact hashing precedes the timer and may populate the OS file cache, so true disk-cold startup is unmeasured.

## Interpretation

The server starts once per treatment and serves all requests through that same process. Repeated frames are already eligible for prompt-cache reuse. From the first baseline, the initial request used zero cached tokens and spent 1,055 ms in reported prompt processing. Across nine subsequent transitions to a different image, median prompt processing was 507 ms (median 1,166 cached tokens); on 40 identical adjacent requests it was 21 ms (median 1,767 cached tokens); on 30 same-image changed prompts it was 24 ms (median 1,754 cached tokens). The client still builds and sends the image for each request. The reported prompt phase mixes text/visual processing and cache effects. A cache hit alone cannot establish the amount of avoided visual encoding or host-to-device traffic.

The initial baseline reports a median 26.2 ms of request preparation, 988 ms of server generation, and 15.1 ms of transport time beyond the two reported server phases. Its median completion rate is 51.9 tokens/s. This bounds the scale of the observed client-side overhead, which includes much more than just opening the Unix socket. There is no measured justification here for pooling the HTTP client or changing lossless frame preparation. Median image data URI size is 81,544 bytes per request. These are application-level bytes, not PCIe write volume.

- **Host prompt cache (512 MiB):** 80/80 hits, unchanged sampled VRAM and approximately unchanged server RSS peak. Request p95 was 0.6% higher than baseline. A short repeated-image workload does not test eviction pressure or establish a long-session host-memory saving.
- **Q8 KV:** 80/80 hits, 536 MiB less sampled VRAM, 17.2% higher request p95. Candidate for a memory-focused follow-up if that trade-off is acceptable. Quantized-cache accuracy outside these eight labels is unmeasured.
- **256 microbatch:** 80/80 hits, total sampled VRAM within 4 MiB of the initial baseline (98 MiB less peak minus initial device usage), and 9.0% higher p95. The runtime reported a smaller CUDA compute buffer but more graph reallocations. This is insufficient evidence for a default change.
- **4,096 context:** 80/80 hits, 482 MiB less total sampled VRAM (576 MiB less peak minus initial usage), 7.4% higher p95. The baseline's maximum reported context occupancy was 1,828 tokens (22.3% of 8,192). Reducing the allocation risks truncation on longer histories and plans.
- **24 GPU layers:** 80/80 hits, 1,110 MiB less total sampled VRAM, p95 118.5% higher. Median decode speed fell to 21.2 tokens/s. The run logs show graph reallocations with partial offload. Transfer attribution requires a CUDA profiler and was not measured here.
- **Flash attention off:** observed 5,434 MiB, above the budget. The guard terminated the server after one attempted request failed, and 79 were unattempted. The runtime also warned it could not fit parameters with the explicit GPU layer count. Reject this treatment at the current context/offload settings. Its error latency is excluded from successful-profile comparisons.
- **512 image tokens:** request p95 was 5.6% lower and reported prompt p95 fell from 508 to 400 ms, but grounding fell to 70/80 (87.5%). All ten losses were the browser URL-bar target. Reject this profile. The runtime warns about a 1,024-token minimum for Qwen-VL grounding, and any change to the existing 704-token cap needs representative accuracy measurements.

The closing baseline repeat had 80/80 hits and p95 1,674 ms, 9.5% above the initial 1,528 ms. Its sampled peak was 4,508 MiB, exactly 94 MiB above the initial baseline, while background GPU usage also rose by 94 MiB. Starting GPU temperature rose from 39.09°C to 83.12°C. This drift limits any latency ranking, especially for the context and microbatch profiles, and motivates counterbalanced comparisons before promotion.

The initial baseline server reported one model load and zero graph reallocations across 80 requests. The 256 microbatch reported 440 same-size graph reallocations across 80 requests, and partial offload reported 1,800. The baseline shutdown log reported actual CUDA compute-buffer size 190.65 MiB versus expected 136.02 MiB, and the smaller microbatch reported 95.27 MiB versus 68.01 MiB. These counters and allocation mismatches identify paths for further profiling. They cannot establish that the device buffers or graph rebuilds are redundant. No repeated model initialization inside the resident request loop was observed.

The separate [trace](trace.server.log) confirms 37/37 layers offloaded, f16 KV (1,152 MiB for 8,192 cells), 2,375.91 MiB CUDA model buffer, 304.28 MiB CPU-mapped model buffer, 0.58 MiB pinned-host output buffer, 58.02 MiB pinned-host compute buffer, and 111.10 MiB CUDA vision compute buffer. Flash attention was enabled during warmup under the default auto setting. The runtime selected six generation and batch threads out of 16 logical CPUs. It estimated the projector's worst-case memory at 552.62 MiB. These allocation/log measurements describe the diagnostic process; the whole-device sampler remains the budget measurement.

For the first trace request, the server logged multimodal encoding at 1.601923 s and image-batch decoding at 1.942571 s, a 340.648 ms elapsed interval between log events. It then reported 290 ms decoding a batch of 522 image tokens into the model context. Total prompt time was 1,160.52 ms. The adjacent repeat reported 21.48 ms prompt processing with no new image encode event. These trace events give a breakdown of visual prefill on one screenshot, but the encode-to-decode interval also includes surrounding work and verbose logging. Isolated vision-kernel latency and per-copy PCIe bytes remain unmeasured.

Separate PCIe diagnostic runs used `nvidia-smi dmon -s t -d 1 -o DT`, started two seconds before launching the benchmark and stopped two seconds after it exited. Both used five repetitions of the one-target workload (10/10 hits each). Device-wide throughput samples, including launch and idle periods, were:

| Diagnostic | Samples | PCIe RX median / max (MB/s) | PCIe TX median / max (MB/s) |
| --- | ---: | ---: | ---: |
| [Baseline](pcie-baseline.dmon.txt) | 19 | 29 / 39 | 43 / 57 |
| [24 layers](pcie-offload-24.dmon.txt) | 31 | 9 / 5,386 | 12 / 1,060 |

The partial-offload window contained two large transfer samples around initial model loading/first prefill. The baseline window did not capture comparable bursts. One-second device-level counters may miss short transfers and include desktop traffic. These data cannot establish per-request byte volume or redundant copies, or causally explain the offload slowdown. Nsight Systems was unavailable on this host. The raw timestamped samples and launch windows are included for inspection. A CUDA API/kernel trace would be needed to attribute transfer costs to individual operations.

## Limitations and next gate

The full Hyprland task suite and 30-minute soak are separate gates. The existing default's earlier [30-minute soak](../vram-soak-gui-owl-1.5-4b-30m.json) reported 60 inferences, zero errors and 4,420 MiB peak. The short screening workload does not exercise long context, planner/recovery trajectories, input dispatch or simultaneous desktop workloads. Five passes over eight labels are correlated observations, not 80 independent desktop cases. Reported context tokens and maximum allocation are different measurements.

Server timing telemetry is optional and coverage is explicit. It is collected before proposal validation, including for invalid proposals if the server supplied timings. Legacy reports remain readable. The workflow comparison treats these stage costs as diagnostic fields and keeps existing success, action, token and latency gates.

A real CUDA OOM was not induced. The sampled budget guard was exercised on the flash-off run, existing unavailable-model recovery tests cover fresh observations and no replay, and the production model service uses `Restart=on-failure` with `RestartSec=2`. Actual allocator failure, VRAM fragmentation under sustained desktop pressure, idle eviction, PCIe byte counts, and disk-cold initialization remain unmeasured. Production defaults require the matched full-task gate in [MODEL.md](../../MODEL.md), a representative grounding set including small targets, and a fresh 30-minute memory soak before any candidate is accepted.
