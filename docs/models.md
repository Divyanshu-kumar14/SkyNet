# Local Model Supply Chain and Isolated llama.cpp Server

SkyNet is local-first and structured-first. Known actions use deterministic
adapters with no model call. Local visual proposals come from one pinned
`GUI-Owl-1.5-4B-Instruct` GGUF model served by a pinned `llama.cpp` build over a shared
runtime Unix socket. `Jedi-3B-1080p` and `Qwen3-VL-4B-Instruct` remain pinned
alternatives in the same lockfile. Nothing is downloaded on application startup and no model
code is executed from a remote repository.

## Pinned artifacts

`config/models.lock` pins the default (`gui-owl-1.5-4b-instruct`), its Q4_K_M
weights and Q8_0 projector, and the runtime. The manifest is authoritative for
artifact hashes and sizes. The default has an 8192-token context, 704-token
image cap, `-ngl 99`, 120-token output cap and the `gui-owl-1.5` prompt
convention. See [Batch 15](../results/batch15/README.md) for the measured
inference baseline.

The retained Jedi alternative has these pins:

| Field | Value |
|---|---|
| Repo | `lmstudio-community/Jedi-3B-1080p-GGUF` |
| Immutable revision | `f352f5f70feb6948a9be8830a24fa0d80912627f` |
| Weights | `Jedi-3B-1080p-Q4_K_M.gguf` |
| Weights SHA-256 | `22364c78ef8c7c943ff29cdaf43e1137c6d094a98d732cc0fb1c696237a332cc` |
| Weights size | `1929902816` bytes |
| Projector | `mmproj-model-f16.gguf` |
| Projector SHA-256 | `01484a01bca88c73a5a4244c31dcbae682dab6bd4c035422d45262874d49ae15` |
| Projector size | `1338428512` bytes |
| License | `Apache-2.0` |
| Runtime | `llama.cpp` `v1.2.0@7b923e60af99239b876f33c192b736623ab573cf` |
| Context | `8192` tokens, image tokens capped at `704` (minimum `4`) |
| GPU layers / output cap | `-ngl 99`, at most `120` output tokens |
| Prompt convention | `jedi-3b-1080p` |

The retained fallback entry `qwen3-vl-4b-instruct` pins
`Qwen/Qwen3-VL-4B-Instruct-GGUF` at
`1cd86afb9a95c410a6038ab3b40d8b578c892266` with
`Qwen3VL-4B-Instruct-Q4_K_M.gguf` (SHA-256
`66358cb18bb6b3b1b6675aa412c7a88ef01d228f481184d13668e5201c730a0a`) and
`mmproj-Qwen3VL-4B-Instruct-F16.gguf` (SHA-256
`256f3a43bd4205ffef48d6b92715e1e70b5b0e9aef06522584967513a9985331`) under
Apache-2.0 with `prompt_convention: qwen3-vl` and an image token cap of `1024`.

The lockfile loader rejects mutable refs such as `main`, short or uppercase
commit SHAs, malformed or placeholder all-zero hashes, path traversal, missing
projector names, contexts above `8192`, image token caps above `1280`, and
unknown `prompt_convention` values; `runtime_version` must be
`<version>@<40-char lowercase commit>`. Artifact verification rejects symlinked
model directories and opens each artifact with `O_NOFOLLOW`, checking regular
file status, size, and SHA-256 on the same descriptor it hashes.

`config/voice.lock` pins the optional push-to-talk ASR baseline
`Systran/faster-whisper-base.en` at revision
`3d3d5dee26484f91867d81cb899cfcf72b96be6c` under MIT for CPU int8 CTranslate2
execution. Its files and hashes are pinned in the lockfile; `scripts/fetch-voice-model`
only downloads them with an explicit `--yes`.

Desktop voice prefers the optional English Small model when installed. Fetch its
pinned artifacts with `./scripts/fetch-voice-model --model faster-whisper-small.en --yes`.

## Fetching artifacts (explicit developer action)

Inspect the pinned plan without touching the network:

```bash
./scripts/fetch-model --dry-run
./scripts/fetch-voice-model --dry-run
```

Then, only when intended, download and verify:

```bash
./scripts/fetch-model --yes
./scripts/fetch-voice-model --yes
```

Artifacts land in the user data directory (`~/.local/share/skynet/models/`, or
`$SKYNET_MODELS_DIR`), mode `0600`, via temporary files and atomic rename. An
existing mismatched file or symlink is refused rather than overwritten. The
lockfile must pin positive `weights_size` and `mmproj_size` values; `fetch-model
--yes` refuses to stream an unbounded download without them. The downloader uses
pinned Hugging Face revision URLs and verifies SHA-256 and size; there is no
runtime download path and no remote-code execution flag.

## Pinned llama.cpp runtime

Build/package `llama.cpp` at the pinned commit on the developer machine; do not
install a floating package:

```bash
git clone https://github.com/ggml-org/llama.cpp
cd llama.cpp
git checkout 7b923e60af99239b876f33c192b736623ab573cf
cmake -B build -DGGML_CUDA=ON -DLLAMA_BUILD_TESTS=OFF
cmake --build build --target llama-server -j
install -D -m 0755 build/bin/llama-server ~/.local/bin/llama-server
```

Install the model preflight helper used by the systemd unit as a symlink so it
resolves the repository's lockfile and Python modules (run from the SkyNet
checkout):

```bash
ln -sfn "$PWD/scripts/check-model" "$HOME/.local/bin/skynet-model-check"
```

`scripts/check-model` and `scripts/start-model` run `llama-server --version` and
require the pinned commit in its output. A local build may report a full 40-char
commit or an unambiguous prefix of at least 7 chars; mismatched or missing
commits fail. The runtime path is `~/.local/bin/llama-server` by default;
`--llama-server` overrides it.

## Serving and isolation

`config/llama-server.service` runs only the model server in its own network
namespace and verifies the supply chain before launch:

- `ExecStart=%h/.local/bin/skynet-model-check --serve` verifies manifest, artifact
  hashes/sizes, GPU visibility, and pinned runtime commit inside the same private
  network namespace before `exec`ing `llama-server`;
- `PrivateNetwork=yes`, `IPAddressDeny=any`, `RestrictAddressFamilies=AF_UNIX`;
- Unix listener `%t/skynet/llama.sock` (`$XDG_RUNTIME_DIR/skynet/llama.sock`),
  shared with the agent because network namespaces do not isolate filesystem
  sockets;
- bounded flags: `-m`, `--mmproj`, `-ngl 99`, `-c 8192`,
  `--image-max-tokens 704`, `--image-min-tokens 4`, `-np 1`, `--no-webui`,
  `--no-webui-mcp-proxy`;
- no TCP listener and no GUI daemon/agent in the incompatible model namespace.

For same-namespace development tests only, TCP `127.0.0.1:8081` is reserved and
can be requested explicitly with `scripts/start-model --dev-tcp` /
`--print-command`.

Validate artifacts, GPU availability, and runtime before launch:

```bash
./scripts/check-model --self-test
./scripts/check-model
./scripts/start-model --print-command
systemctl --user enable --now llama-server.service
```

`--print-command` verifies artifacts and runtime pinning and prints the bounded
command without probing the GPU. A direct `scripts/start-model` launch only
proceeds inside an isolated network namespace (only `lo` visible) and probes
`nvidia-smi`; outside one it fails clearly with `isolation_required`. Start the
pinned service unit for normal use, and reserve `--dev-tcp` for same-namespace
development. A missing CUDA GPU fails clearly with `gpu_unavailable`.

## Client and constrained agent service

`agent/skynet_agent/models/llama.py` provides:

```python
proposal = await VLMClient(socket_path).propose(
    observation={"image": image_buffer_or_png_bytes, "typed_target": ..., ...},
    instruction="click the filter button",
    history=[...],
    schema=action_schema,
)
```

`image` may be a raw in-memory `ImageBuffer` (BGRA/RGBA/RGB); the client
smart-resizes it in memory for Jedi and encodes once at the HTTP boundary.
Provenance-tagged prompts come from `agent/skynet_agent/models/prompts.py`.

The client defaults to `GUI-Owl-1.5-4B-Instruct` and its native `gui-owl-1.5`
prompt convention. The agent service selects the manifest entry
(`gui-owl-1.5-4b-instruct` by default, or a pinned alternative via
`SKYNET_MODEL_ID`) and passes its model,
prompt convention, and token bounds:

- creates `httpx.AsyncHTTPTransport(uds="$XDG_RUNTIME_DIR/skynet/llama.sock", trust_env=False)`
  and an `AsyncClient` with `trust_env=False` whose only origin is
  `http://localhost`;
- sends `GET /health` and `POST /v1/chat/completions` with `stream: false` and
  `max_tokens <= 120`;
- for `jedi-3b-1080p`, decodes and smart-resizes the screenshot (Pillow, factor
  `28`, minimum `3136` pixels, maximum `704 * 28 * 28` pixels, LANCZOS RGB PNG),
  sends the image first with the upstream `<tools>`/`computer_use` prompt and the
  resized pixel dimensions (`JEDI_SYSTEM_TEMPLATE` for single-step `propose`,
  `JEDI_PLAN_SYSTEM_TEMPLATE` for bounded up-to-8 step `propose_plan`, both
  with `max_tokens <= 120`), and constrains the wire response with the compact
  top-level `grammar` built by `jedi_tool_call_grammar` (whitespace-tolerant,
  `scroll` only with bounded non-zero `pixels` `1..9999`, no `tools` or
  `response_format` alongside it), then parses `<tool_call>` blocks. `propose` accepts
  one pointer call (`mouse_move`, `left_click`, `right_click`, `double_click`);
  `propose_plan` also maps `middle_click`, `type`, `key`, `scroll` (parser retains
  `vscroll`/`hscroll` aliases; negating vertical `pixels` to match Wayland
  `dy > 0 = down`), `left_click_drag`, `wait`, and trailing `terminate`.
  `VLMClient.reset_jedi_pointer()` clears remembered pointer coordinates between
  instructions/sessions.
  Pixel coordinates are divided by the resized width/height and combined with
  `observation.typed_target`; missing or invalid typed targets and undecodable
  images fail before the network call. `effect` is always synthesized as
  `"unknown"` and `timeout_ms` as `1500`; extra arguments, exceeding bounds,
  unsupported actions, and out-of-range coordinates are rejected;
- for the `qwen3-vl` fallback, sends the image as a base64 `image_url` with a
  compact top-level `grammar` compiled from the authoritative action JSON Schema
  by `compact_json_schema_grammar` (whitespace-free JSON, including schema
  string `pattern` and length constraints, within `max_tokens <= 120`; no
  `response_format` alongside it) and validates the returned JSON directly as an
  `ActionProposal`;
- enforces a deadline, cooperative cancellation via `asyncio.Event`, image,
  metadata, history, and bounded streaming reads for both proposal and health
  responses, and never streams tokens into the injector;
- rejects file paths/URLs as images and validates the model output again with
  the strict `ActionProposal` Pydantic model (`effect="unknown"` for raw actions,
  extra fields rejected, normalized coordinates enforced). The daemon also
  validates proposals in Rust.

The thin CLI talks only to the constrained agent service (`skynet serve`) over
`$XDG_RUNTIME_DIR/skynet/agent.sock`. `agent.propose` accepts an instruction, a
base64 observation, optional history/typed target, and validates the image and
canonical action schema inside the service before calling the UDS client. The
agent IPC socket uses a bounded frame limit sized for the maximum base64 image,
while daemon protocol frames remain capped at 64 KiB. It returns
`{"proposal": ..., "model": "Jedi-3B-1080p", "schema_version": 1}` (or
`Qwen3-VL-4B-Instruct` when the fallback manifest entry is selected); after
`agent.stop` it refuses new model calls with `injection_suspended` and cancels
in-flight ones, and service shutdown cancels and refuses them as well. The
service never exposes a generic model or shell proxy.

## Verification and measured status

Verified in this tree:

```bash
uv run --frozen pytest agent/tests/test_llama_client.py -q
./scripts/check-model --self-test
./scripts/test-agent-unit-network
./scripts/test-agent-unit-network --unit config/llama-server.service
./scripts/test-agent-unit-network --unit config/skynetd.service
```

The tests cover immutable manifest/runtime/hash checks, missing/symlinked
projector, symlinked model directories and artifacts, unavailable GPU parsing,
oversize context, invalid structured responses, Jedi smart-resize and tool-call
parsing, typed-target/image validation before network, the schema-compiled Qwen
GBNF fallback, timeouts, cancellation races, proxy-environment bypass, UDS transport,
bounded health responses, images larger than 64 KiB through the constrained
agent service IPC socket, stop and shutdown cancellation during an in-flight
proposal, and a proposal through the real constrained `AgentService` socket
using a fake UDS llama.cpp HTTP server. Host-lane probes with `systemd-run
--user` confirm direct host TCP and proxy-environment attempts are blocked while
the shared runtime Unix socket remains reachable for all three service units;
the check also rejects units that lose their isolation declaration.

Real Jedi-3B-1080p GPU smoke was measured on 2026-12-18 through the
constrained `AgentService` with the verified local artifacts and pinned runtime:
cold client latency 2630.5 ms, warm client latency 603.6 ms, decode about
72–73 tok/s, peak sampled GPU memory 4011 MiB on the RTX 3050 6GB, with a valid
click proposal on a synthetic fixture screen (`results/model-smoke.json`).

Live pinned-server GBNF validation on 2026-12-19 passed for both conventions:
Jedi `propose`/`propose_plan` returned valid `<tool_call>` payloads within
`max_tokens <= 120`; Qwen 6/6 action prompts returned compact JSON within the 120-token cap with no structural whitespace, parsed as `ActionProposal`
with `image_max_tokens=1024`, and malformed grammar was rejected HTTP 400.

Clean live GPU image-token ablation ran on 2026-12-19 against the isolated
Jedi `llama-server` and the same 100 local generated Firefox kiosk screens
(300 calls per cap, matching `--image-max-tokens` on server and client; each
run was a clean single pass):

| Image cap | Full-screen | Crop-only | p50 ms | p95 ms | Invalid | Peak VRAM MiB |
|---:|---|---|---:|---:|---:|---:|
| 512 | 196/200 (0.980) | 85/100 (0.850) | 1152.657 | 1201.746 | 18 | 3789 |
| 640 | 190/200 (0.950) | 94/100 (0.940) | 1357.739 | 1410.864 | 16 | 3823 |
| 704 (selected) | 195/200 (0.975) | 92/100 (0.920) | 1446.045 | 1478.034 | 13 | 3837 |
| 768 | 196/200 (0.980) | 93/100 (0.930) | 1523.123 | 1556.340 | 11 | 3855 |
| 1280 | 198/200 (0.990) | 94/100 (0.940) | 2409.364 | 2489.547 | 8 | 4009 |

`config/models.lock` and `config/llama-server.service` now pin
`image_max_tokens: 704`: it is the tested cap with both generated-screen
grounding gates met (`>= 0.80` full-screen, `>= 0.92` crop-only) and
`p50 < 1500 ms`, while retaining stronger full-screen/category quality than 640
(whose icon accuracy was 64/75 = 0.853 with 16 invalid predictions). The
canonical report `results/grounding-jedi-firefox100.json` was rerun and
overwritten on 2026-12-22 after the 2026-12-21 prompt/GBNF cleanup: all 300
predictions were valid, `720p` `100/100`, `1024p` `100/100`, crop-only
`100/100`, aggregate full-screen `200/200` (`1.000`), crop-only `100/100`
(`1.000`), categories `text`/`icon`/`menu`/`small` each `75/75` (`1.000`),
`p50 = 1356.191 ms`, `p95 = 1399.882 ms`, peak sampled VRAM `3982 MiB`.
Historical 2026-12-19 ablation reports remain in
`results/grounding-jedi-firefox100-t{512,640,704,768,1280}.json` (at 704:
full-screen `195/200`, crop-only `92/100`, `13` invalid predictions, `p50 =
1446.045 ms`). All runs used `~/skynet-grounding-100`, whose screens are real
Firefox kiosk captures of locally generated pages rather than 100 consented
personal-app screens, so this caveat still applies.

Five-run T06-T10 fixture suite on 2026-12-22 at cap 704 with AT-SPI enabled
(`results/phase2-task11-runs.json`, peak sampled VRAM `4707 MiB`, fresh
isolated fixture/daemon/agent state per run; P0 settle/caret fallback, P1
compact projection, P2-B scroll fallback, P3 AT-SPI cache/cancellation; required
raw confirmations supplied by the test-only `input_actor.py` and reported
separately):

- T06 `5/5`, T08 `5/5`, T09 `4/5`, and T10 `5/5` passed; T07 `0/5` (Jedi
  repeatedly clicked `Compose` twice instead of typing `Subject="Quarterly
  update"`, matching the prior baseline limitation).
- T09 run 2 executed 2 scroll-fallback actions (`approvals=2`,
  `executed_actions=2`, `scroll_offset=55.91`, `model_calls=0`) before hitting
  `stale_target: stale_target` on step 3 (`selected=""`, expected `item-7`);
  the other four runs passed with the settle/scroll fallback.
- Overall `19/25`, 25-run `p50 = 2850.359 ms`, `p95 = 5903.435 ms`
  (T06 `1113–1328 ms`, T07 `2804–2926 ms`, T08 `1089–1993 ms`, T09
  `885–5903 ms`, T10 `5378–9138 ms`).
- Complete 200-action click loop (observed frame timestamp -> injected click,
  `results/click-loop-jedi-200.json`, `200` injected clicks across `201`
  attempts with one non-dispatching `stale_target` failure): `p50 = 981.765 ms`,
  `p95 = 1741.370 ms`, `p99 = 1869.181 ms`; model-only `p50 = 600.878 ms`,
  `p95 = 1360.161 ms`; dispatch-to-result `p50 = 3 ms`, `p95 = 17 ms`. Misses
  the `p50 < 250 ms` / `p95 < 450 ms` complete-loop target.
- 30-minute VRAM soak (2026-12-22, 1 Hz): high-water `4707 MiB` (`4.597 GiB`),
  below the `5.5 GB` target (steady `3982 MiB` after the initial peak).
- `results/phase2-task11.json` remains `status: "miss"` because the per-task
  `>= 3/5` gate fails on T07, the click-loop latency target is missed, and the
  personal-app grounding dataset remains unverified.
- Historical visual-only batch (2026-12-19, cap 704, peak `3849 MiB`): T06
  `5/5`, T08 `5/5`, T07 `0/5`, T09 `0/5`, T10 `1/5` (`11/25`); superseded by
  the 2026-12-22 AT-SPI-on run above.

Historical fallback comparison (`qwen3-vl-4b-instruct`, measured 2026-12-18
before the compact GBNF rework): after `./scripts/fetch-model --model
qwen3-vl-4b-instruct --models-dir ~/skynet-vlm-bench/models --yes` downloaded
pinned `mmproj-Qwen3VL-4B-Instruct-F16.gguf` (`836180256` bytes) and
`./scripts/check-model` passed `4/4` on commit `5b3f583`:
- 300-call grounding run on the same 100 Firefox kiosk screens
  (`results/grounding-qwen3-vl-firefox100.json`, exit `1`, loaded/peak VRAM
  `4725` / `4839 MiB`): `149/200` (`0.745 < 0.80`) full-screen (`720p`
  `66/100`, `1024p` `83/100`), `59/100` (`0.590 < 0.92`) crop-only,
  `icon=55/75` (`0.733`), `menu=48/75` (`0.640`), `small=48/75` (`0.640`),
  `text=57/75` (`0.760`), `10` invalid predictions, `p50 = 3349.251 ms`,
  `p95 = 3616.507 ms`;
- 5-run T06-T10 batch (`results/phase2-qwen3-vl-runs.json`, peak VRAM `4845 MiB`):
  T06 `4/5`, T07 `0/5`, T08 `0/5`, T09 `0/5`, T10 `0/5` (`4/25 = 16.0%`,
  overall `p50 = 5766.119 ms`, `p95 = 7384.902 ms` vs Jedi `10/25 = 40.0%`,
  `p50 = 2988.135 ms`, `p95 = 4595.085 ms`);
- historical paired comparison (`alternative - baseline`, 10,000-sample paired
  bootstrap): `-24.0 pp` success difference (1-sided 95% lower bound `-32.00 pp`
  over 5 complete suite runs / `-40.00 pp` over 25 task runs, failing `> -5 pp`)
  and `+60.71%` relative p95 latency difference (1-sided 95% upper bound
  `+99.13%` over 5 suite runs / `+103.66%` over 25 task runs, failing `< +10%`).
  These Qwen grounding/task benchmarks were not rerun after the compact GBNF
  rework (which now passed live 6-prompt validation); retain the
  `jedi-3b-1080p` baseline pending a fresh paired run.

## Experimental adaptive image budget

The local agent keeps the manifest image cap by default. To experiment with
GUI-Owl or Jedi, run `systemctl --user edit skynet-agent-local.service`
and add this drop-in, then restart the service when no task is active:

```ini
[Service]
Environment=SKYNET_ADAPTIVE_IMAGE_TOKENS=1
```

Only the first visual request with empty history qualifies. Simple vertical
scrolls (e.g. "Scroll down") use at most 384 image tokens and explicitly
named button clicks (e.g. 'Click the "Sign in" button') use at most 512.
These are preprocessing budgets, not measured model token counts.
The manifest cap still applies. Further requests in the same instruction
use that cap, including retries. This does not add automatic retries.
Structured routes and the Qwen fallback are unchanged.

Compare task success and end-to-end time on the same screens before keeping
this setting. Small targets may become harder to identify. To disable,
remove just the environment line from the drop-in and restart the agent.

### Verify a running local model

Run `skynet doctor --verify-model --report` from the user session. The optional
`model_identity` check requires a private same-user socket, a readable Linux
peer command line, and the standard SkyNet launcher arguments. It checks the
selected manifest's weights and projector paths, hashes both files on disk,
then compares the socket peer PID and arguments again. This can take time on
large model files. A missing or inaccessible peer fails this check.

This verifies launch arguments and current files only. It cannot prove the
contents of GPU memory or protect against a compromised account. Run
`skynet doctor --services` separately for service readiness and isolation.

## Optional local frame reuse

Set `Environment=SKYNET_REUSE_FRAME=1` in the same service drop-in to
reuse the most recent encoded raw frame on GUI-Owl, Jedi **or Qwen**. This
retains up to 4 MiB of base64 screenshot data in client memory until
replacement, pointer reset, task exit (including failures), or client
disposal. It remains off by default. Matching requires identical raw bytes
(SHA-256), dimensions, stride, format and image-budget/encoding mode.
Prompts, decisions and targets are never cached. Hashing adds work on
changing desktops, and already-encoded Qwen inputs are passed through
without this cache.

Qwen raw-frame preparation uses lossless PNG compression level 3 instead
of level 6; resolution, mode (including alpha) and decoded pixels are
unchanged. Lower compression trades larger local HTTP payloads for less CPU.
Qwen also keeps one exact, validated, order-preserving schema/grammar pair
(up to 128 KiB combined) until task exit. Non-JSON Python objects bypass
the grammar cache so they cannot alias a valid schema.

Run `python scripts/bench-frame-reuse` for the existing resized-image
microbenchmark, or `python scripts/bench-inference-prep --samples 12` for
three conventions, two synthetic screenshot types, and unchanged/changing
frames. These measure CPU-side request preparation only, not GPU inference,
transport, real desktop capture or token consumption.

## Window-local grounding checks

Local AT-SPI projection retains useful labels, but only emits coordinates for
showing, visible bounds that intersect an unambiguous window and contain a
representable interior grid point. Fully clipped, hidden, and too-small rows
use question marks. Named visible controls are prioritized before the normal
projection cap, with the selected rows kept in document order. Partially
clipped sliders do not expose a full-track span. Ordered-result hints require
all matching controls to have valid visible bounds. Window-local hints are
omitted for monitor-target model requests.

Jedi/GUI-Owl implicit pointer state is invalidated if the target, active window
geometry, monitor geometry or raw frame dimensions change, or if a successful
non-model spatial action moves the pointer. A nonspatial commit with an explicit
executed target never records an unexecuted later action's pointer. Daemon
geometry checks and policy remain authoritative.

Run `python scripts/bench-grounding-projection` in the project environment to
compare the old clipped-and-rounded geometry projection with the current
strict interior projection over 9000 deterministic synthetic controls and
three grids at three logical resolutions. It counts invalid coordinate hints
and abstentions separately. This is a geometry regression check, not a
measurement of model-generated action accuracy.
