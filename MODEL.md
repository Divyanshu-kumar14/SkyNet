# SkyNet — Model & Latency Plan

Target: RTX 3050 Laptop **6 GB VRAM**, Intel i5-13450HX with iGPU, 16 GB RAM, Linux/Hyprland.
Read with [DESIGN.md](DESIGN.md) and [EVALUATION.md](EVALUATION.md).

---

## 1. Benchmark one model before splitting roles

The manifest selects **one GUI-Owl-1.5-4B-Instruct** VLM for grounding, OCR and next-action planning. Jedi-3B-1080p and Qwen3-VL-4B-Instruct remain pinned alternatives. One resident model avoids duplicated visual encoding and runtime memory. Apply the Phase 2 benchmark gate to any proposed default change. See [Batch 15 inference experiments](results/batch15/README.md) for measured resource and latency trade-offs.

A separate small grounder and planner is an **alternative**, not a premise. It must fit under 5.5 GB total high-water VRAM. **Decision rule:** use at least 5 complete runs of the same task suite per candidate. Define paired differences as **alternative − baseline**. Latency non-inferiority requires the one-sided 95% upper confidence bound of the **relative p95 latency difference < +10%**; success non-inferiority requires the one-sided 95% lower confidence bound of the **success difference > −5 percentage points**. To replace the baseline, additionally require superiority on at least one axis: the upper 95% bound for relative p95 latency difference **< 0**, or the lower 95% bound for success difference **> 0**, while the other axis remains non-inferior. Otherwise retain the simpler baseline and report an inconclusive comparison. Use paired bootstrap for latency and paired-bootstrap or an appropriate paired-proportion method for success; Wilson intervals describe individual run proportions, not paired differences. Two models can duplicate visual prefill and must share KV cache, projector and CUDA memory on the same 6 GB GPU. A text-only planner could reuse the VLM's structured observations later, but is not required for the baseline.

The latency figures below are **targets, not measurements**. Match the model to the job only where the benchmark justifies it:

| Role | Job | Model class | Frequency | Target latency |
|---|---|---|---|---|
| Router | known structured actions | no model | measure coverage | 5–50 ms hypothesis |
| Local VLM | grounding, OCR and “what next?” | GUI-Owl-1.5-4B-Instruct | each visual step | benchmark, do not assume |
| Alternative grounder | “where is X?” → point/box | 2B VLM / UI grounder | most visual steps | only if benchmark wins |
| Alternative planner | “what next?” | 4B VLM or smaller text planner | on ambiguity/failure | only if benchmark wins |
| Verifier | did it work? | context diff (+ small VLM on mismatch) | every action | < 50 ms |
| Cloud planner | hard/ambiguous steps | GPT-6.1 Terra / Gemini | < 10% of steps, opt-in | 0.8–2.5 s |

The router is the most important component. Every step it handles is a step that costs no perception and no inference.

## 2. Candidate models

### Baseline and alternatives
| Model | Role | Why | Constraint |
|---|---|---|---|
| **GUI-Owl-1.5-4B-Instruct** | default baseline VLM | pinned Q4_K_M weights and Q8_0 projector, native GUI action convention | measure full task latency and memory |
| Jedi-3B-1080p | pinned alternative | GUI-specialized, Apache-2.0 GGUF/mmproj, native tool-call pixel-coordinate convention | measure full task latency and memory |
| Qwen3-VL-4B-Instruct | retained fallback baseline | official GGUF, documented llama.cpp path, Apache-2.0, GUI/OCR ability, JSON-schema convention | switch only via pinned manifest; measure against Jedi |
| UI-TARS-2B-SFT | alternative grounder | Apache-2.0, GUI action training | preserve its native prompt/coordinate convention |
| ShowUI-2B | alternative grounder | lightweight GUI action candidate | benchmark Linux desktop screens, not only web |
| Holo1.5-3B | research comparison | stronger published localization than generic VLMs | Qwen Research License; not a permissive default |
| OS-Atlas-4B | deferred comparison | GUI grounding candidate | official example uses `trust_remote_code=True`, contrary to supply-chain policy |
| Qwen3-VL-8B | quality comparison | better potential reasoning | only if the complete measured budget fits |
| Cloud `gpt-6.1-terra` | optional planner | stronger visual reasoning | explicit consent; public API image input, not Skydive streaming |

Rules:
- Pin model source, GGUF/mmproj SHA-256, prompt template and runtime version; rerun the suite on any change.
- Budget **weights + projector + KV cache + image buffers + CUDA runtime + desktop usage**, not just weight files. The historical Jedi baseline files are approximately 1.93 GB for Q4_K_M weights and 1.34 GB for the F16 projector (~3.27 GB total; Qwen fallback ~2.5 + 0.84 GB), but total runtime VRAM must be measured.
- A 2B + 4B pair is **not assumed safe** on 6 GB. Run alternatives only if the baseline misses its latency/success target. Apply the five-run, directional one-sided CI, non-inferiority and superiority rule above.
- Do not add Florence, PaddleOCR or another OCR stack preemptively. Add one only if the VLM + AT-SPI baseline fails a labelled OCR benchmark.

## 3. Serving

Inspect the command for the single baseline `llama-server`:

```bash
./scripts/start-model --print-command
```

- The launcher verifies the lockfile artifacts and runtime, enforces network isolation, and serves the GUI-Owl default with `-ngl 99`, `-c 8192`, `--image-max-tokens 704`, `--image-min-tokens 4` and one slot.
- OpenAI-compatible `/v1/chat/completions` over a Unix socket; image encoding at the model boundary, not as a persistent intermediate.
- Jedi uses its native `<tools>`/`<tool_call>` pixel-coordinate convention; the client smart-resizes to the 704-token budget and constrains output with compact top-level GBNF before parsing one tool call into a strict `ActionProposal` validated against the action schema. The Qwen fallback compiles the action JSON Schema into compact GBNF and validates the returned proposal; the daemon validates every proposal again.
- `--no-mmap` only if VRAM paging is a problem; otherwise mmap saves RAM.
- Health endpoint polled by `skynet doctor`.
- Start with Instruct rather than Thinking for short action outputs; compare only if task success justifies added latency.
- Serve only on the shared runtime Unix socket (or loopback for same-namespace development) and isolate the local model process from external network access. Local inference is not enough if a compromised server can exfiltrate frames.

Only if the split wins: add a second server with its own independently measured context/VRAM budget. Do not assume two fixed ports/models are a permanent API.

## 4. Prompt design

The GUI-Owl default uses the native tool-call convention with coordinates on a
fixed 1000 × 1000 grid. Its client converts the result to a normalized, strictly
validated `ActionProposal` bound to the current observation. The daemon retains
authority over execution and target freshness.

### Jedi alternative (native convention)
```
<tools>computer_use tool with action enum and resized pixel dimensions</tools>
User message: resized screenshot, then untrusted metadata/history/instruction.
Return exactly one <tool_call>{"name":"computer_use","arguments":{...}}</tool_call>.
```

The client parses the pixel coordinate using the resized dimensions and emits a strict normalized `ActionProposal` bound to the typed observation target (`effect="unknown"`, 1500 ms timeout). The Qwen fallback keeps its JSON-Schema convention compiled into compact GBNF: return one compact JSON proposal matching the schema, with normalized 0..1 coordinates for the supplied observation target. In both cases the instruction is separate from untrusted screen content and the daemon still validates the proposal and target freshness.

### Output rules
- One action per response; grounding can be a point/box only when that mode wins the benchmark.
- Include executable `expect` fields; natural-language expectations are optional context.
- `confidence` is an **uncalibrated model score**, never proof of correctness or permission to execute.
- Keep the model's native prompt/coordinate conventions when comparing UI-specialized checkpoints.
- Start with a small action-output cap (e.g. 120 tokens); no prose outside the tool call or JSON proposal.

## 5. Latency hypotheses (all require measurement)

| Stage | p50 target | Notes |
|---|---|---|
| capture frame | 8 ms | shm 1080p, damage tracking |
| preprocess (crop/downscale/encode) | 6 ms | 720–1024 px |
| visual prefill | 60–120 ms | actual resolution/token count may invalidate this |
| action decode | 40–80 ms | short structured output |
| inject + compositor | 5–16 ms | native absolute pointer |
| **click loop** | **120–250 ms** | hypothesis, including validation/policy/injection |
| planning prefill | 150–350 ms | same VLM; compare repeated visual encoding |
| planning decode | 400–1000 ms | concise next action |
| **planning step** | **0.6–1.5 s** | hypothesis, not a guaranteed split-model saving |
| structured action | 5–50 ms | `hyprctl`/D-Bus |
| cloud planner | 0.8–2.5 s | opt-in, < 10% steps |

Treat all tok/s and latency numbers as hypotheses until measured on this GPU and image resolution. Model-only latency and end-to-end click latency are separate reported metrics.

## 6. Escalation and uncertainty

```
if action is known structurally:        propose it (no model)
else:                                   local VLM proposes next action
validate:                               schema, target freshness, policy
if target/action ambiguous:             fresh crop or ask the user
if two failures in a row:               ask; optionally offer consented cloud escalation
```

Model confidence alone never chooses the execution policy. Compare candidate consistency and post-action observations during evaluation; do not present a self-reported score as calibrated. Never escalate silently. Every cloud call is logged and visible in the session UI.

## 7. Quality levers

- **Focused window/crops**: reduce unrelated pixels and preserve useful resolution; measure instead of assuming better accuracy.
- **Native grounding prompts**: retain each model's expected coordinates and prompt format.
- **Structured observations**: AT-SPI and Hyprland metadata can identify targets without another model.
- **OCR only on evidence**: add a dedicated OCR stack only if the baseline fails a labelled benchmark.
- **Verification**: prefer executable state predicates over another VLM call.

## 8. What we will not do

- Pretend a 4B model matches GPT-6.1 Terra on long-horizon tasks.
- Stream unvalidated tokens straight into the injector.
- Run a 7B VLM at 1080p on 6 GB and hope.
- Send frames to the cloud without explicit consent.

## 9. Measurement plan

Before accepting the baseline:
1. Label 100 screenshots from the user's own apps; report point-in-target accuracy separately for text, icons, menus and small desktop targets.
2. Measure the manifest default (and the pinned alternatives if needed) against the Phase 2 latency/success targets. Only if the baseline misses a target, compare UI-TARS-2B/ShowUI-2B and a split pair at identical image resolutions using the non-inferiority rule above.
3. Report TTFT, decode tok/s and **complete click-loop** p50/p95/p99 over 200 actions, including capture, policy and injection.
4. Measure baseline task success, wrong-target rate, and verification failures.
5. Measure total VRAM high-water over a 30-minute session, including projector, KV cache, image buffers and runtime.
6. Check confidence calibration empirically if confidence is shown; never use it as an authorization boundary.

Record results in `results/<date>/` (see [EVALUATION.md](EVALUATION.md)) and replace hypotheses with measured numbers.
