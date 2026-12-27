# SkyNet Phase 2.7 — Hardware-aware inference and runtime optimization

## Scope and evidence

Measurements were collected on the existing 6 GiB RTX 3050, Intel Core i5-13450HX and 16 GB RAM host. The source baseline is `f9e0cc7147d115cb6c31314d4f004b766f51bff26683611c1507fc47f1dc951c`. The local model is the locked GUI-Owl-1.5-4B-Instruct Q4_K_M with the Q8_0 vision projector, llama.cpp build 13368 (`7b923e60`). All GPU treatments use the same verified weights, projector and labelled workload. The launcher and policy continue to use the locked local runtime.

Raw results are in [`results/phase2.7/`](../results/phase2.7/). The CPU request-preparation and interaction paths are controlled synthetic workloads. The GPU path uses real inference on eight labelled screenshots, two adjacent requests each. It executes no actions. Each GPU configuration is a single 16-request screening run, so p95 and p99 both select the maximum. A workflow release gate requires five attempts per task with independent state checkers and safeguards as specified in [testing.md](testing.md).

## Critical path and bottlenecks

The existing structured and accessibility routes already avoid model generation when the action and target can be resolved deterministically. The baseline verified 120 of 120 synthetic focus requests with zero model calls. The private IPC path took about 4 ms, far below the 100 ms routing hypothesis. The baseline visual inference path took 1,130 ms p50 and 2,172 ms p95. Generation alone took 1,019 ms median at 51.3 completion tokens/s. Even a warm cached prompt therefore exceeds the proposed 300–500 ms median on this workload. The cold prompt cost was 1,075 ms, with a 1,656 token/s observed prefill rate. Cached adjacent requests had approximately 22 ms prompt evaluation. The generation and cold-prefill costs dominate image preparation and routing.

The following measurements use numeric timestamps on the originating clock. Nested stages overlap, so their durations cannot be summed to obtain task wall time.

| Stage | Source and boundary |
| --- | --- |
| Input through response | Private agent IPC wall time, supervisor queue and task `interaction` span. Live evaluation measures request through response. |
| Intent and tool selection | `route`, structured or accessibility matching, model proposal and `validate`. |
| Observation | `capture`, with frame correlation on visual observations. |
| Image processing | `preprocess` for observation projection plus separately timed request build, image encoding and grammar preparation. |
| Model admission | `admission_wait_ns` from queued request to worker operation start and `admission_samples` coverage. |
| Prefill and generation | Backend timing/token fields with exact coverage. Transport includes request, admission and response read. |
| Execution | Agent `dispatch` or `structured` span plus existing native `policy`/`inject` spans. |
| Verification | `verify`, including the structured post-action checker. |
| Perception to action | Capture-start to successful daemon acknowledgement for correlated visual dispatches. Missing or failed dispatches are excluded. |
| Model invocation count | Per-task counts and coverage-gated completion request counters. |

The evaluation runner retains measured per-stage percentile summaries. Older task reports remain readable and missing admission/timing coverage is represented as unmeasured. CPU sampling reports elapsed process CPU, RSS/HWM, host available memory and swap. The GPU sampler records whole-device utilization, memory utilization, VRAM, temperature and power approximately every 200 ms. Host GPU use includes the compositor and any other workloads. Sampling can miss transient peaks.

### Deterministic interaction benchmark

Forty matched requests per path. The private service uses a fake daemon and independently verifies one structured focus action. Times are milliseconds. External application startup and real desktop input are outside this lane.

| Path | Baseline p50 / p95 / p99 | Candidate p50 / p95 / p99 |
| --- | ---: | ---: |
| Direct session | 0.939 / 1.299 / 1.617 | 1.016 / 1.415 / 1.526 |
| Supervisor | 1.545 / 1.973 / 3.009 | 1.996 / 2.704 / 3.207 |
| Private service IPC | 4.656 / 6.200 / 6.396 | 4.420 / 5.701 / 8.800 |
| Supervisor queue | 0.126 / 0.304 / 0.643 | 0.167 / 0.507 / 0.738 |

Candidate routing p50/p95/p99 was 0.080/0.106/0.265 ms. Structured capture, dispatch and verification p50 were 0.0030, 0.0052 and 0.0068 ms respectively. All 120 candidate requests verified with zero model calls. The additional direct-path measurement overhead was approximately 0.08 ms on the final median, and 0.15 ms in the initial comparison. The IPC p50 varied from 4.118 to 4.656 ms between the two baseline runs and from 4.134 to 4.420 ms between candidate runs. Idle CPU was 0.109% and 0.114% of one core respectively in short final samples. At the direct/supervisor boundary, process RSS high-water marks were 53.2 and 56.0 MiB. A separate traced-allocation probe recorded peak Python allocation of 177,189 and 179,772 bytes. These samples characterize instrumentation overhead with a synthetic daemon. They do not establish an idle CPU savings claim.

## Changes retained

- Structured and accessibility-first execution remain the preferred paths. Routing, action validation, policy and verification retain their deterministic predicates. Model confidence is never substituted for authorization or independent verification. Visual inference is used when structured information is insufficient.
- Optional ongoing perception now checks the shared admission gate. Pending, active, paused or uncertain model work triggers the existing pressure capture rate and defers optional description requests. Explicit visibility requests preserve the existing priority path. The single gate serializes GPU requests and gives interactive requests priority. Optional background descriptions already in flight complete under the existing bounded transport and cancellation rules.
- Task-local opt-in frame reuse uses exact immutable byte equality for raw buffers of up to 8 MiB and SHA-256 keys for larger frames. The last encoded frame remains limited to 4 MiB. The cache is cleared at task end and only compares equal bytes, dimensions, stride, format and image budget. The new raw-buffer retention ceiling is 8 MiB per opted-in client. Frame reuse remains opt-in pending a matched full workflow gate.
- Existing bounded structured histories, relevant accessibility projection, action/outcome-only history, task budgets, grammar constraints and safe output parsing remain in use. Conversation requests are already single-turn bounded requests. Additional summarization would add inference and has no demonstrated benefit here. Existing optional region descriptions and adaptive image budgets are kept subject to their existing guards. A blanket lower image budget is evaluated in the GPU screen.
- Full completion responses are drained and validated before execution. The structured budget, stop conditions and deterministic validation provide early task termination. Streaming early cancellation of an incomplete action was not promoted because it would change backend drain and action correctness semantics.

### Image preparation

Twelve samples per case, including desktop-like and textured 1920×1080 synthetic screenshots, three prompt conventions, and three cache/change patterns. The initial baseline was measured before the frame-key change and the final repeat includes every raw timing sample. All 18 logical payload digests matched in both comparisons, including exact decoded pixel content, target, prompt and grammar. Final p50 milliseconds follow.

| GUI-Owl case | Baseline | Candidate |
| --- | ---: | ---: |
| Identical desktop, reuse enabled | 7.64 | 0.39 |
| Identical texture, reuse enabled | 7.64 | 0.42 |
| Changing desktop, reuse enabled | 52.64 | 45.62 |
| Changing texture, reuse enabled | 61.33 | 54.43 |
| Changing desktop, reuse disabled | 45.48 | 45.56 |
| Changing texture, reuse disabled | 54.16 | 54.38 |

Identical-frame preparation improved by roughly 18–20× in the final screen and changing-frame overhead with reuse enabled is near the disabled path. A separate alternating PNG compression-level experiment found desktop median encoding time 33.28→31.76 ms at levels 3→1, but bytes increased from about 90 KB to 165 KB. Textured time 84.89→75.75 ms and bytes 1.16→1.44 MB. Level 3 remains the default because transport and workflow effects were not established.

## Backend screening

The pinned runtime's own `--help` was checked for each experimental flag. The production command is full GPU offload (`-ngl 99`), context 8,192, one slot, image budget 704, minimum 4 and output budget 120. The pinned defaults are batch 2,048, microbatch 512 and automatic flash attention. The benchmark starts one private server at a time inside a loopback-only network namespace. The isolated experiment temporarily stopped the idle dedicated SkyNet model unit. It sampled VRAM and terminated its own server if total sampled allocation exceeded 5.5 billion bytes (approximately 5,245 MiB). No unrelated process was terminated. Each profile compared one changed setting against baseline; adjacent identical requests expose actual cache reuse. The combined KV profile already present in the benchmark was excluded from this one-variable screen. Quantization alternatives use key or value cache types while holding pinned model weights and projector constant. Alternative weight quantizations or projectors would require verified matching artifacts and a separate quality gate.

The runs used a cooling target of 46 °C with a bounded wait between profiles. Temperature, utilization, CPU and power samples are retained with each raw JSON. Baseline-repeat is an additional check on run-order drift. The server logs retain reported prompt and decode throughput, model startup and cache information. Production proposals are non-streaming, so first delivered token timing requires a separate streaming diagnostic with the same proposal builder and parser. It is excluded from the production comparison.

### Grounding, latency and VRAM

All latencies are milliseconds. Peak VRAM is sampled device-wide MiB. Decode tokens/s is the median observed completion-token throughput. Incomplete profiles remain visible.

| Treatment | Status | Grounding hits | Wall p50 / p95 / p99 | Prompt / generation p50 | Decode tok/s | Startup ms | Peak VRAM MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline | measured | 16/16 | 1130 / 2172 / 2172 | 22 / 1019 | 51.3 | 1931 | 4414 |
| cache-512 | measured | 16/16 | 1131 / 2167 / 2167 | 22 / 1013 | 51.3 | 1459 | 4414 |
| ubatch-256 | measured | 16/16 | 1131 / 2176 / 2176 | 22 / 1029 | 51.3 | 1433 | 4316 |
| batch-1024 | measured | 16/16 | 1130 / 2171 / 2171 | 22 / 1017 | 51.4 | 1454 | 4414 |
| context-4096 | measured | 16/16 | 1129 / 2169 / 2169 | 22 / 1015 | 51.3 | 1443 | 3838 |
| threads-4 | measured | 16/16 | 1134 / 2169 / 2169 | 22 / 1013 | 51.3 | 1459 | 4414 |
| threads-batch-4 | measured | 16/16 | 1130 / 2175 / 2175 | 22 / 1018 | 51.3 | 1436 | 4414 |
| flash-on | measured | 16/16 | 1133 / 2174 / 2174 | 22 / 1017 | 51.2 | 1448 | 4414 |
| flash-off | incomplete | 0 attempted | — / — / — | — / — | — | — | 5340 |
| kv-k-q8 | measured | 16/16 | 1235 / 2305 / 2305 | 24 / 1133 | 46.7 | 1446 | 4148 |
| kv-v-q8 | measured | 16/16 | 1236 / 2299 / 2299 | 24 / 1115 | 46.7 | 1449 | 4144 |
| offload-24 | measured | 16/16 | 2856 / 4618 / 4618 | 68 / 2582 | 20.1 | 1688 | 3210 |
| image-512 | measured | 14/16 | 1077 / 1982 / 1982 | 20 / 982 | 51.9 | 1444 | 4336 |
| projector-cpu | measured | 16/16 | 1135 / 9351 / 9351 | 22 / 1031 | 51.3 | 1548 | 3838 |
| no-warmup | measured | 16/16 | 1134 / 2177 / 2177 | 22 / 1015 | 51.2 | 1440 | 4384 |
| no-prompt-cache | measured | 16/16 | 1132 / 2175 / 2175 | 22 / 1017 | 51.3 | 1439 | 4414 |
| baseline-repeat | measured | 16/16 | 1131 / 2170 / 2170 | 22 / 1013 | 51.3 | 1437 | 4414 |

### Resource samples

RSS and available memory are MiB, CPU is average server utilization as a percentage of one logical CPU, GPU and memory utilization are sampled medians, and temperatures are degrees Celsius. Energy is a trapezoid integral of adjacent valid whole-device power samples over the sampled server lifetime, including load and idle gaps. It excludes unsampled intervals and cannot be attributed exclusively to SkyNet.

| Treatment | Peak server RSS | Min host available RAM | Server CPU % | GPU / memory util % | Initial / peak temp | Median W | Sampled J | Samples |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline | 2851 | 8362 | 94.3 | 96 / 100 | 41.8 / 65.3 | 85.5 | 1672 | 93 |
| cache-512 | 2851 | 8322 | 95.2 | 97 / 100 | 45.8 / 69.0 | 86.8 | 1662 | 90 |
| ubatch-256 | 2851 | 8385 | 95.1 | 97 / 100 | 46.3 / 70.0 | 87.2 | 1695 | 91 |
| batch-1024 | 2851 | 8451 | 95.2 | 97 / 100 | 47.3 / 70.9 | 87.2 | 1670 | 90 |
| context-4096 | 2851 | 8550 | 95.1 | 97 / 100 | 48.0 / 71.5 | 87.2 | 1694 | 91 |
| threads-4 | 2851 | 8512 | 95.0 | 96 / 100 | 48.4 / 72.2 | 87.8 | 1701 | 91 |
| threads-batch-4 | 2851 | 8524 | 95.1 | 97 / 100 | 48.8 / 72.6 | 87.6 | 1702 | 91 |
| flash-on | 2851 | 8457 | 95.1 | 96 / 100 | 49.2 / 73.0 | 87.8 | 1701 | 91 |
| flash-off | 2851 | 8940 | 94.2 | 0 / 0 | 49.7 / 55.9 | 17.1 | 22 | 7 |
| kv-k-q8 | 2851 | 8508 | 95.4 | 97 / 100 | 47.3 / 72.1 | 89.0 | 1878 | 98 |
| kv-v-q8 | 2851 | 8378 | 95.4 | 97 / 100 | 49.0 / 73.6 | 89.4 | 1885 | 98 |
| offload-24 | 2850 | 8258 | 347.5 | 27 / 29 | 49.8 / 64.6 | 29.5 | 1559 | 215 |
| image-512 | 2851 | 8637 | 95.1 | 97 / 100 | 49.8 / 73.4 | 89.0 | 1642 | 87 |
| projector-cpu | 2854 | 8284 | 279.8 | 61 / 50 | 50.0 / 74.4 | 57.4 | 1962 | 153 |
| no-warmup | 2851 | 8634 | 95.0 | 96 / 100 | 50.7 / 74.5 | 88.4 | 1712 | 91 |
| no-prompt-cache | 2851 | 8467 | 95.2 | 97 / 100 | 50.6 / 74.6 | 88.0 | 1711 | 91 |
| baseline-repeat | 2851 | 8427 | 95.0 | 97 / 100 | 50.8 / 74.6 | 88.1 | 1711 | 91 |

The repeated baseline differed by 0.4 ms in p50 and −1.9 ms in p95. Its initial temperature was 50.8 °C versus 41.8 °C, and temperature peaked at 74.6 °C versus 65.3 °C. There was no material baseline latency drift at these sampled temperatures. CPU offload increased median latency by roughly 2.5×. Moving the projector to CPU made the cold request exceed 9 seconds. Both individual Q8 KV cache treatments lowered VRAM and reduced decode throughput to 46.7 tokens/s. The 512-token image treatment missed two labels and is rejected on correctness. Flash-attention-off crossed the VRAM guard at 5,340 MiB and was terminated before requests were attempted.

The 4,096-token context saved 576 MiB (13%) at matched grounding accuracy and essentially identical latency. The maximum reported short-request token count was 1,839, so this screen cannot establish the capacity or quality of that context for longer tasks. Microbatch 256 saved 98 MiB with no material latency change. Batch size, thread allocation, explicit flash attention and cache RAM changes were within the screening variation. Startup timing is sensitive to weight file residency and the repeated baseline started in 1,437 ms. Disabling warm-up started in 1,440 ms and had a slightly larger first-request latency, so startup changes are not justified.

Backend cache reuse is directly evidenced by `cache_n` and the server's prompt evaluation logs. Adjacent repeats reused a median 1,778 reported tokens and evaluated approximately one new token per repeated request. The no-prompt-cache server flag still showed 1,778 cached tokens on repeats because the application explicitly requests `cache_prompt: true`. This treatment did not produce an effective uncached comparison. The baseline report records preparation median near 46 ms and about 52–53 generated tokens per request. Warm repeat median latency was 1,112 ms. Vision encoding and CPU–GPU transfer costs are unmeasured separately. The isolated benchmark measures admission without an application queue, so model admission evidence comes from the concurrent admission regression and interaction supervisor measurements.

### Time to first delivered content

The separate [`gpu-stream-diagnostic.json`](../results/phase2.7/gpu-stream-diagnostic.json) run requested SSE on the same labelled inputs with the production request builder and proposal parser. First nonempty delivered content had p50/p95/p99 of 53.5/1,115.4/1,115.4 ms over 16 measured responses. The first cold response accounted for the tail and warm repeat median was 53.4 ms. Completed proposals took 1,134.8/2,180.1/2,180.1 ms, with 16/16 grounding hits and 16/16 server timing coverage. SSE chunks may contain multiple tokens, and timing starts immediately before the HTTP request. This is a first-content proxy for TTFT without image preparation. Production non-streaming TTFT remains unavailable. The streaming diagnostic drains the complete response and records actual SSE bytes separately from the reconstructed response envelope.

## Verification and decision

### Matched real GUI workflow smoke test

The initial release-binary attempts both failed before inference with `daemon_unavailable`. A separate isolated diagnostic identified the stale native daemon's rejection of the `capture_on_demand` protocol field. Both debug and release binaries were rebuilt from current source. The paired rerun used the same rebuilt release binaries, pinned model and explicit frame reuse on both Python revisions. Each workflow ran inside a disposable session with an independent checker. The dedicated model service was restarted between revisions and returned healthy afterward. Raw failed attempts and the diagnostic are retained under `workflows-release-*` and `workflow-release-diagnostic.txt`.

| Workflow | Baseline latency | Candidate latency | Baseline / candidate model calls and actions | Independent checker |
| --- | ---: | ---: | ---: | --- |
| Inventory draft | 28.710 s | 28.340 s | 10 / 10 | Both passed |
| Support case | 30.211 s | 24.830 s | 11 / 9 | Both passed |
| Project handoff | 31.309 s | 30.772 s | 11 / 11 | Both passed |

All six attempts passed without rescue, and both reports verify the pinned model peer and artifact files. Whole-device peak VRAM was 4,414 MiB in both revisions. Total model calls and executed actions fell from 32 to 30, prompt tokens from 73,667 to 68,736, and completion tokens from 1,650 to 1,546. Median task latency fell from 30.21 to 28.34 seconds. Total request preparation time fell from 961 to 830 ms. None of these tasks had a frame-cache hit. The support-case action-count difference could reflect normal inference variation and cannot be causally attributed to the frame-key optimization or scheduling change. A single run per task is below the repository's five-run workflow gate and both reports record that gate as false.

Candidate per-task stage p50 measurements are in milliseconds.

| Stage | Inventory | Support | Handoff |
| --- | ---: | ---: | ---: |
| Route | 0.103 | 0.110 | 0.102 |
| Capture | 17.255 | 16.924 | 17.251 |
| Observation preprocessing | 0.074 | 0.075 | 0.073 |
| Model including preparation/admission | 1,835.340 | 1,817.567 | 1,836.886 |
| Validate | 0.032 | 0.039 | 0.036 |
| Dispatch | 61.299 | 65.369 | 63.736 |
| Verify | 0.061 | 0.066 | 0.064 |
| Perception to action | 2,094.687 | 2,016.348 | 2,161.911 |

All 30 candidate requests reported admission coverage, with total admission wait of 25.3 ms including worker scheduling. The mean is approximately 0.84 ms per covered request in this uncontended workload. The baseline lacked admission-stage coverage. Capture includes post-action recaptures and polls, so the very short verification span measures checker evaluation after the fresh observation is available.

### Verification performed

- `./scripts/check` passed after regenerating the required `RESULTS.md` artifact manifest. This includes the locked workspace build, Rust format/Clippy/tests, Python lint/format, mypy and **929 passing Python tests**.
- `cargo build --workspace --release --locked` completed successfully. `./scripts/test-session -- ./scripts/test-native` exited zero and passed eight fixture scenarios, including fail-closed refusal without native input protocols.
- The scripted workflow simulation passed all five contract cases, including outage recovery and repeated ineffective-action suppression. Its evidence is explicitly synthetic.
- The preparation repeat matched all 18 logical request digests and retained all 12 measurements per case. Both synthetic interaction runs verified 120/120 actions with zero model calls.
- The matched workflow comparator exited 2 with `at least five attempts per workflow required`, as expected for the one-run smoke matrix. Production model settings and the opt-in status of experimental image/frame treatments therefore remain unchanged.
- The admission wait and telemetry regression tests, model-busy optional perception regression, exact-frame cache tests, stage correlation tests and streaming diagnostic test all passed in the full suite.

### Configuration decision and target assessment

Retain the existing production manifest and backend command. The evidence supports 4,096 context and microbatch 256 as memory-saving candidates for a subsequent full capacity and workflow qualification; all measured successful alternatives with materially lower memory or image budgets either increase latency, lose grounding accuracy, or lack long-task qualification. Production sampled peak VRAM remains below 5 GiB in the labelled inference screen and matched GUI smoke. The default model-only latency hypotheses of 300–500 ms p50 and 800 ms p95 remain unmet, with generation the dominant measured cost.

The deterministic routing hypothesis is met in controlled agent and IPC measurements, and the candidate routing stage in live workflows was 0.10–0.11 ms p50. Exact frame reuse delivers the measured preparation savings for repeated observations, while the scheduling change removes optional background inference contention when interactive work is pending. The paired single-run workflow evidence shows fewer calls and identical successful final states. Sustained model-call reduction, weight quantization alternatives, live adaptive resolution/ROI accuracy, full-suite task success and production thermal policy thresholds remain unqualified. The measured thermal range and memory headroom do not justify introducing an arbitrary production cutoff. The existing serialized admission and bounded pressure policy contain concurrent work, and the benchmark's sampled VRAM guard contains experimental allocation failures.

## Reproduction

Run the synthetic lanes with the locked Python environment. Set `PYTHONPATH` to the baseline `agent` source for a matched baseline invocation and to the candidate `agent` source for the candidate. The interaction benchmark uses private sockets in a temporary directory.

```sh
uv run --frozen python scripts/bench-inference-prep --samples 12 --out /tmp/preparation.json
uv run --frozen python scripts/bench-interaction --samples 40 --revision candidate --out /tmp/interaction.json
uv run --frozen python -m skynet_agent.eval.workflow_sim --out /tmp/workflows-sim.json
```

On an idle, provisioned GPU host use one owned isolated server per treatment and verify the pinned artifacts. The measurement path checks the loopback-only namespace and samples device-wide VRAM. Cool the device between profiles and repeat the baseline at the end.

```sh
unshare -rn .venv/bin/python -m skynet_agent.eval.inference \
  --models-dir "$HOME/.local/share/skynet/models" \
  --llama-server "$HOME/.local/bin/llama-server" \
  --workload results/batch15/fixtures/workload.json \
  --runs 1 --profile baseline --out /tmp/baseline.json
```

Use the treatment names in the table for the remaining runs (`baseline` again for baseline-repeat). Add `--stream-diagnostic` in a separate run to measure first delivered content. Use `python -m skynet_agent.eval.inference_comparison` for matched non-streaming profiles. For full workflow qualification follow the five-run gate in [testing.md](testing.md#long-horizon-workflow-evaluation), using the same pinned native binaries and explicit `--reuse-frame` in both runs when measuring the cache implementation. The raw results capture model pins, workload hashes, configuration and measurement coverage.

