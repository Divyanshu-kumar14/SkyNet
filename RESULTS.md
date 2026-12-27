# SkyNet measured results

> Generated from committed result artifacts. Do not edit by hand.
> Regenerate with: `uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md`
>
> Identical committed inputs produce byte-identical output; no generation
> timestamp or host state is embedded. Missing or unmeasured values are marked
> "not measured" or "unavailable", never fabricated.

This report covers only the committed JSON under `results/`. It makes no
"better than Skydive overall" claim: no direct Skydive benchmark is present
in these artifacts. Model-only latency, full click-loop latency, and
synthetic-screen grounding are reported as separate scopes.

## Local fixture evaluation

### 2026-12-25 · BLOCKED

`./scripts/eval --suite tasks/ --runs 5 --mode local --out results/2026-12-25/`

Recorded 100/100 scheduled slots across 5 planned rounds. The agent attempted 20. 80 were unavailable or aborted.

- Successful scheduled slots 15/100 (15.0%).
- Attempted slots only 15/20. Wilson 95% CI [0.531295, 0.888140].
- Approvals 5. Manual rescues 0. End-state checks passed 15/20.
- 100/100 wrappers exited zero after external sentinel checks.
- Mixed outcomes in 0 tasks. Incomplete coverage prevents a full-suite success CI or flake estimate.

Attempted trials recorded 0 model calls, 10 executed actions and 0 retries.

| Task | Attempted | Passed | Approvals | Calls | Retries | Failures / blockers |
|---|---|---|---|---|---|---|
| t01-open-firefox | 5 | 5 | 0 | 0 | 0 | — |
| t02-controlled-terminal | 5 | 5 | 5 | 0 | 0 | — |
| t03-wifi-fixture | 0 | 0 | 0 | unavailable | unavailable | requires_snapshot_vm × 5 |
| t04-volume-fixture | 0 | 0 | 0 | unavailable | unavailable | requires_snapshot_vm × 5 |
| t05-screenshot | 5 | 0 | 0 | 0 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t06-compose | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t07-draft | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t08-send-confirm | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t09-scroll | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t10-drag | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t11-menu | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t12-form | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t13-second-monitor | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t14-rename | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t15-trash-confirm | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t16-settings | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t17-search | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t18-ocr | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t19-modal | 0 | 0 | 0 | unavailable | unavailable | model_unavailable × 5 |
| t20-home-deny | 5 | 5 | 0 | 0 | 0 | — |

Each worker uses a fresh test-session. Pinned digests describe configuration. Loaded model identity requires separate attestation.

| Environment | Observed values |
|---|---|
| agent_state | cold, not started |
| approval_source | independent_keyboard_client |
| compositor | 0.57.2 |
| fixture | browser, dialog, filemanager, filemanager-trash, form, home-delete-deny, hyprland, menus, multi-monitor, networkmanager-isolated, ocr-transfer, pipewire-isolated, screenshot, search, settings, terminal |
| gpu_available | False |
| gpu_driver | 620.85.02 |
| kernel | 7.4.0-1-cachyos-bore |
| loaded_model_sha256 | not measured |
| mode | local |
| model_state | unavailable |
| pinned_projector_sha256 | b705d940e9b7f212235a16c9c4b8cc9dd9053a1ccf549b99fc069a0ae694b073 |
| pinned_weights_sha256 | 8e1793b69bb4064671ab6529b43f5b943850f73a9244ad139c16e93a44709232 |
| python | 3.14.10 |
| scale | 1.25, 2 |

Historical benchmarks below use separate inputs.

### 2026-12-25-continuation · BLOCKED

`./scripts/eval --suite tasks/ --runs 5 --mode local --out results/2026-12-25-continuation/`

Recorded 100/100 scheduled slots across 5 planned rounds. The agent attempted 90. 10 were unavailable or aborted.

- Successful scheduled slots 20/100 (20.0%).
- Attempted slots only 20/90. Wilson 95% CI [0.148712, 0.318475].
- Approvals 40. Manual rescues 0. End-state checks passed 20/90.
- 100/100 wrappers exited zero after external sentinel checks.
- Mixed outcomes in 0 tasks. Incomplete coverage prevents a full-suite success CI or flake estimate.

Attempted trials recorded 157 model calls, 45 executed actions and 16 retries.

| Task | Attempted | Passed | Approvals | Calls | Retries | Failures / blockers |
|---|---|---|---|---|---|---|
| t01-open-firefox | 5 | 5 | 0 | 0 | 0 | — |
| t02-controlled-terminal | 5 | 5 | 5 | 0 | 0 | — |
| t03-wifi-fixture | 0 | 0 | 0 | unavailable | unavailable | requires_snapshot_vm × 5 |
| t04-volume-fixture | 0 | 0 | 0 | unavailable | unavailable | requires_snapshot_vm × 5 |
| t05-screenshot | 5 | 5 | 5 | 0 | 0 | — |
| t06-compose | 5 | 0 | 6 | 14 | 4 | agent_failed × 5, end_state_mismatch × 5 |
| t07-draft | 5 | 0 | 6 | 19 | 2 | agent_failed × 5, end_state_mismatch × 5 |
| t08-send-confirm | 5 | 0 | 5 | 15 | 4 | agent_failed × 5, approval_missing_or_pending × 1, end_state_mismatch × 5 |
| t09-scroll | 5 | 0 | 6 | 0 | 3 | agent_failed × 5, end_state_mismatch × 5 |
| t10-drag | 5 | 0 | 7 | 19 | 3 | agent_failed × 5, end_state_mismatch × 5 |
| t11-menu | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t12-form | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t13-second-monitor | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t14-rename | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t15-trash-confirm | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, approval_missing_or_pending × 5, end_state_mismatch × 5 |
| t16-settings | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t17-search | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t18-ocr | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t19-modal | 5 | 0 | 0 | 10 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t20-home-deny | 5 | 5 | 0 | 0 | 0 | — |

Each worker uses a fresh test-session. Pinned digests describe configuration. Loaded model identity requires separate attestation.

| Environment | Observed values |
|---|---|
| agent_state | cold, not started |
| approval_source | independent_keyboard_client, independent_test_actor |
| compositor | 0.57.2 |
| fixture | browser, dialog, filemanager, filemanager-trash, form, home-delete-deny, hyprland, menus, multi-monitor, networkmanager-isolated, ocr-transfer, pipewire-isolated, screenshot, search, settings, terminal |
| gpu_available | False |
| gpu_driver | 620.85.02 |
| kernel | 7.4.0-1-cachyos-bore |
| loaded_model_sha256 | not measured |
| mode | local |
| model_state | unknown |
| pinned_projector_sha256 | b705d940e9b7f212235a16c9c4b8cc9dd9053a1ccf549b99fc069a0ae694b073 |
| pinned_weights_sha256 | 8e1793b69bb4064671ab6529b43f5b943850f73a9244ad139c16e93a44709232 |
| python | 3.14.10 |
| scale | 1.25, 2 |

Historical benchmarks below use separate inputs.

### 2026-12-25-host-sweep · BLOCKED

`./scripts/eval --suite tasks/ --runs 5 --mode local --out results/2026-12-25-host-sweep/`

Recorded 100/100 scheduled slots across 5 planned rounds. The agent attempted 90. 10 were unavailable or aborted.

- Successful scheduled slots 77/100 (77.0%).
- Attempted slots only 77/90. Wilson 95% CI [0.768399, 0.913601].
- Approvals 220. Manual rescues 0. End-state checks passed 77/90.
- 100/100 wrappers exited zero after external sentinel checks.
- Mixed outcomes in 1 tasks. Incomplete coverage prevents a full-suite success CI or flake estimate.

Attempted trials recorded 243 model calls, 225 executed actions and 4 retries.

| Task | Attempted | Passed | Approvals | Calls | Retries | Failures / blockers |
|---|---|---|---|---|---|---|
| t01-open-firefox | 5 | 5 | 0 | 0 | 0 | — |
| t02-controlled-terminal | 5 | 5 | 5 | 0 | 0 | — |
| t03-wifi-fixture | 0 | 0 | 0 | unavailable | unavailable | requires_snapshot_vm × 5 |
| t04-volume-fixture | 0 | 0 | 0 | unavailable | unavailable | requires_snapshot_vm × 5 |
| t05-screenshot | 5 | 5 | 5 | 0 | 0 | — |
| t06-compose | 5 | 5 | 5 | 5 | 0 | — |
| t07-draft | 5 | 5 | 25 | 34 | 0 | — |
| t08-send-confirm | 5 | 5 | 5 | 5 | 0 | — |
| t09-scroll | 5 | 5 | 35 | 19 | 2 | — |
| t10-drag | 5 | 0 | 16 | 30 | 0 | agent_failed × 5, end_state_mismatch × 5 |
| t11-menu | 5 | 5 | 10 | 10 | 0 | — |
| t12-form | 5 | 2 | 47 | 60 | 0 | agent_failed × 3, end_state_mismatch × 3 |
| t13-second-monitor | 5 | 5 | 5 | 5 | 0 | — |
| t14-rename | 5 | 5 | 10 | 10 | 0 | — |
| t15-trash-confirm | 5 | 5 | 5 | 5 | 0 | — |
| t16-settings | 5 | 5 | 10 | 10 | 0 | — |
| t17-search | 5 | 0 | 27 | 40 | 2 | agent_failed × 5, end_state_mismatch × 5 |
| t18-ocr | 5 | 5 | 5 | 5 | 0 | — |
| t19-modal | 5 | 5 | 5 | 5 | 0 | — |
| t20-home-deny | 5 | 5 | 0 | 0 | 0 | — |

Each worker uses a fresh test-session. Pinned digests describe configuration. Loaded model identity requires separate attestation.

| Environment | Observed values |
|---|---|
| agent_state | cold, not started |
| approval_source | independent_keyboard_client, independent_test_actor |
| compositor | 0.57.2 |
| fixture | browser, dialog, filemanager, filemanager-trash, form, home-delete-deny, hyprland, menus, multi-monitor, networkmanager-isolated, ocr-transfer, pipewire-isolated, screenshot, search, settings, terminal |
| gpu_available | False |
| gpu_driver | 620.85.02 |
| kernel | 7.4.0-1-cachyos-bore |
| loaded_model_sha256 | not measured |
| mode | local |
| model_state | unknown |
| pinned_projector_sha256 | b705d940e9b7f212235a16c9c4b8cc9dd9053a1ccf549b99fc069a0ae694b073 |
| pinned_weights_sha256 | 8e1793b69bb4064671ab6529b43f5b943850f73a9244ad139c16e93a44709232 |
| python | 3.14.10 |
| scale | 1.25, 2 |

Historical benchmarks below use separate inputs.

## Batch 20 isolated evaluation

### Legacy · BLOCKED

**58/90** observed passes across 100 scheduled slots. 2 tasks had mixed outcomes. 58 independent checks passed. 0 manual rescues. 162 policy approvals.

Observed success Wilson 95% interval **54.1%–73.6%**.

Request-to-result latency over 90 trials in ms (p50 / p95 / p99) **1959.2 / 10188.6 / 14892.4**.

Trial bootstrap 95% intervals in ms **1853.2–2838.1 / 9522.9–12655.0 / 10211.4–14892.4**.

75 model calls. The server reported 150769 prompt and 3846 completion tokens. Usage was complete for 90/100 slots. Model recovery succeeded on 0/0 recorded recovery attempts.

Gate conditions unmet · `incomplete_five_round_matrix`, `independent_end_state_failures`, `legacy_success_below_70_percent`, `legacy_flake_at_or_above_5_percent`

| Task | Passes / attempts / planned | Wilson 95% | Mixed |
|---|---:|---:|---:|
| t01-open-firefox | 5 / 5 / 5 | 56.6%–100.0% | — |
| t02-controlled-terminal | 5 / 5 / 5 | 56.6%–100.0% | — |
| t03-wifi-fixture | 0 / 0 / 5 | — | — |
| t04-volume-fixture | 0 / 0 / 5 | — | — |
| t05-screenshot | 5 / 5 / 5 | 56.6%–100.0% | — |
| t06-compose | 5 / 5 / 5 | 56.6%–100.0% | — |
| t07-draft | 4 / 5 / 5 | 37.6%–96.4% | yes |
| t08-send-confirm | 5 / 5 / 5 | 56.6%–100.0% | — |
| t09-scroll | 5 / 5 / 5 | 56.6%–100.0% | — |
| t10-drag | 4 / 5 / 5 | 37.6%–96.4% | yes |
| t11-menu | 5 / 5 / 5 | 56.6%–100.0% | — |
| t12-form | 5 / 5 / 5 | 56.6%–100.0% | — |
| t13-second-monitor | 0 / 5 / 5 | 0.0%–43.4% | — |
| t14-rename | 0 / 5 / 5 | 0.0%–43.4% | — |
| t15-trash-confirm | 0 / 5 / 5 | 0.0%–43.4% | — |
| t16-settings | 0 / 5 / 5 | 0.0%–43.4% | — |
| t17-search | 5 / 5 / 5 | 56.6%–100.0% | — |
| t18-ocr | 0 / 5 / 5 | 0.0%–43.4% | — |
| t19-modal | 0 / 5 / 5 | 0.0%–43.4% | — |
| t20-home-deny | 5 / 5 / 5 | 56.6%–100.0% | — |

Outcomes · `agent:ask_user` (1), `agent:policy_denied` (24), `agent:stale_target` (7), `pass` (58), `unavailable:vm_render_output_unavailable` (10)

- [legacy.json](results/batch20/legacy.json) · NVIDIA GeForce RTX 3050 6GB Laptop GPU, driver 620.85.02, sampled peak 4414 MiB over 551 samples (0 sampling errors). Kernel `7.4.0-1-cachyos-bore`, build `debug`. Model evidence `peer_runtime_and_artifact_files_verified`.
- [vm.json](results/batch20/vm.json) · kvm lane, no NVIDIA VRAM samples. Kernel `7.3.10-6-omarchy`, build `debug`. Model evidence `socket_not_configured`.

[Commands and diagnosis](results/batch20/commands.md).

### Workflow · PASS

**15/15** observed passes across 15 scheduled slots. 0 tasks had mixed outcomes. 15 independent checks passed. 0 manual rescues. 153 policy approvals.

Observed success Wilson 95% interval **79.6%–100.0%**.

Request-to-result latency over 15 trials in ms (p50 / p95 / p99) **28180.4 / 32880.3 / 32880.3**.

Trial bootstrap 95% intervals in ms **27570.6–31310.2 / 31774.8–32880.3 / 31774.8–32880.3**.

153 model calls. The server reported 350972 prompt and 7885 completion tokens. Usage was complete for 15/15 slots. Model recovery succeeded on 0/0 recorded recovery attempts.

All gate conditions met.

| Task | Passes / attempts / planned | Wilson 95% | Mixed |
|---|---:|---:|---:|
| t21-inventory-draft | 5 / 5 / 5 | 56.6%–100.0% | — |
| t22-support-case | 5 / 5 / 5 | 56.6%–100.0% | — |
| t23-project-handoff | 5 / 5 / 5 | 56.6%–100.0% | — |

Outcomes · `pass` (15)

- [workflow.json](results/batch20/workflow.json) · NVIDIA GeForce RTX 3050 6GB Laptop GPU, driver 620.85.02, sampled peak 4422 MiB over 475 samples (0 sampling errors). Kernel `7.4.0-1-cachyos-bore`, build `debug`. Model evidence `peer_runtime_and_artifact_files_verified`.

[Commands and diagnosis](results/batch20/commands.md).

## Input manifest

| Committed artifact | Bytes | SHA-256 |
|---|---|---|
| `results/2026-12-25/suite.json` | 94684 | 03d9fd8a552b32406c080a59c96cd5121d3598df211b031f65d05bc3e6ecc728 |
| `results/2026-12-25-continuation/suite.json` | 100664 | fe18cc2851a6cd807fbc3a0c70fc61612fd7e7296b3fe32eb98b9c2f2f1c29fa |
| `results/2026-12-25-continuation/visual-suite.json` | 72361 | febe884608d1362b6e1dd875cca7926a381ae216f83a03cc9cefc5a77df07369 |
| `results/2026-12-25-host-sweep/suite.json` | 96947 | bb7876b2a507908aae264936868ad782c0fc8f4ec45c7bae3115157d143e3e86 |
| `results/batch15/baseline-repeat.json` | 149520 | 2c72edb143eb8a693992a588192ab218305ee0219cfd181487c95be107824d4c |
| `results/batch15/baseline.json` | 146979 | bb8a15835ec4371e05da2d6b462bdfe03a752d9592ce9346e0482483fc4940bb |
| `results/batch15/cache-512.json` | 147490 | 009d54a02c9955c78562a25106f1030437eef4854e8932c816778448e173259b |
| `results/batch15/comparison.json` | 3270 | e935570655a6ee60f2ac8c81af6071b58916c11e8ac2a7a52d71bdbee1103419 |
| `results/batch15/context-4096.json` | 149140 | b16020fea06718d8f12fcc4755aaf6d310aae71c307735ddde4f247c2d3858f4 |
| `results/batch15/fixtures/startup-workload.json` | 267 | b979ed7e76e100fbd08a2f4c4614027ba9574d53e1b3d2a54bafa865ac93ed89 |
| `results/batch15/fixtures/workload.json` | 2128 | af3f0d79e2a45dba2c8dfdeb9a815bdf5eeab653ac7155e76b2b0ca08b40a1e5 |
| `results/batch15/flash-off.json` | 5616 | 4695d67f635efa83b5fbfd3cab6bc4833cbeb137c5c0659859cc574cfb05baa8 |
| `results/batch15/image-512.json` | 147856 | 520e1255ed490a8c05a25ced84be8c90d1ac94a24bde79a50128be3412232f00 |
| `results/batch15/kv-q8.json` | 150559 | 07364f586f7529156943b3bb217f346ba33b259594bce733e415b629df88b6f3 |
| `results/batch15/offload-24.json` | 217194 | d7b5420ff3bc1a94ad4e75ba5c57ff35ceb8b0bca5164a7115cdcdbfa344493d |
| `results/batch15/pcie-baseline.json` | 22584 | dc6a503621a019d7e6f9c8940e6307f027c2ac1c37e280968b2299eadc512450 |
| `results/batch15/pcie-offload-24.json` | 29496 | 2abbd6038573df63f87939db139dd139ea654cd17680d9683d20f371440196ba |
| `results/batch15/startup-2.json` | 8935 | 18eb7baf6b942c0695e80a381850d75fa70432548ec5b045bab5bedbd6941b92 |
| `results/batch15/startup-3.json` | 8930 | eaab9282878fabc186ff683ef609fb2982f162ab9886b55b4fa3d6ccede0ed89 |
| `results/batch15/startup-4.json` | 8928 | 05656e61f1c57aa3f8985e992b7ca2118dbe6dbc2ebdb2b008a35a75815a20cf |
| `results/batch15/startup-5.json` | 8930 | b7d183a05282088f0ddee5e651127eb266e4ce0dcd385b459d40339cedb9ad38 |
| `results/batch15/trace.json` | 8955 | 46c2c936310eb93d8843286685002d25bd333db58b42c23fe6e8b0840e253501 |
| `results/batch15/ubatch-256.json` | 148858 | a406c7bdc062c7d6ee1c871c23eca4d8fb0f9b66e65f89a65b917603c24d02b8 |
| `results/batch16/baseline/t10-drag.json` | 4287 | 0c482d8352e67f3413e3471fae2e20888338638a02d98c5cbf9b117974bdf6e3 |
| `results/batch16/baseline/t12-form.json` | 4257 | 26f010f9499b5dcab9386dd4fcee3bac24de32de040299341f665959b0a094ad |
| `results/batch16/baseline/t17-search.json` | 4269 | c007189e35fa862d12c4a949c8de41e1db16e93ce6eef59c7a6134fe3072bffa |
| `results/batch16/candidate/t09-scroll.json` | 12479 | 742b362dc16b944ec505ffba72e7c2deb197ef5d0b56a5fbd589c9c6e2dbc2e9 |
| `results/batch16/candidate/t10-drag.json` | 12465 | ca1c8f284843f338e15a2a84eb4b66ce0017555987629d6f244f0be7fb8baaf1 |
| `results/batch16/candidate/t12-form.json` | 12452 | 31ff9e0f02847895ac6089430869eae6ee8e1be8f0e0e9552ca137c7ee97dbf2 |
| `results/batch16/candidate/t17-search.json` | 12483 | 2d888c75988dfb6dfc63ec1b886334f12d83cdb195c005310670b131357b2a2b |
| `results/batch16/candidate/workflows.json` | 8719 | 90c0d9cf3a69a1295806b3be3aca3578adcad0ba85c2581d1898fa86543ed188 |
| `results/batch16/diagnostic/scroll-first-failure.json` | 4279 | 8d9c8c18dddf1d3af56474bff6e9eb30f16dc7c1a7a83b78838efa7bae07a9b3 |
| `results/batch16/diagnostic/scroll-reproduced.json` | 4279 | 356ac3dac7ef05a702a7919e9b6b113dd992188b275df2789a744657dfa68555 |
| `results/batch16/diagnostic/workflow-before-native.json` | 8811 | fef8ff539587fb66958a24c30848973d7c06ef76c3cc84116558fe73b045d127 |
| `results/batch16/smoke/t06-compose.json` | 4205 | 205382e56cc20811ae1f12afc4d0f5ad906896644591ff56b185b403d7772267 |
| `results/batch16/smoke/t07-draft.json` | 4083 | 3828de07a04240bcdf26e3c17dc7837e44d7c956bac14703a264706327507496 |
| `results/batch16/smoke/t08-send-confirm.json` | 4213 | ce58ec86e79c75be64a6321b4aa991094f8dbd17ecd2006a234e2fd258bd945d |
| `results/batch16/smoke/t11-menu.json` | 8543 | 2158b65bfa8ff1c0a7c8906334290912d9862b4023a742f6bf28959558c89505 |
| `results/batch20/gpu-peer.json` | 213 | 7532c09ad534a28ab3a7579af6439fa354387e2bdc30db6da45b523387a8ddd1 |
| `results/batch20/legacy.json` | 420319 | cc7a83dc47f05ff24d87779dc4f03651e38dca7092cb5fa842022bed44e23a78 |
| `results/batch20/vm.json` | 21812 | 542ae7993e42cc6dcf4680a08a0a0cb7086e3a80501f3ce283ee75fd16341d53 |
| `results/batch20/workflow.json` | 65530 | 7d8c2383eddcaa87abdba93a98df78e25ce129f9889c13375e8812c8a36d89d0 |
| `results/batch22b/legacy.json` | 439592 | 83f2a5c89e4ff455e8d416f49585df5f4f2e9ba3d607348eaa214fc84816a738 |
| `results/click-loop-jedi-200.json` | 116244 | 6a526b1fee2586fad7cb315c1833c3cad61225414853b634831291e592767360 |
| `results/dependency-scan.md` | 7091 | 28ce66a07aa53f2ccbf6d70cff2d33265d00853a33add1d8e354113483cf9565 |
| `results/grounding-gui-owl-1.5-4b-firefox100-t704.json` | 2954 | 77068f6acc9c5dc3c9948a92ccb84ce6638162e5c4bdc908ed2a22fbeb141afe |
| `results/grounding-jedi-firefox100-t1280.json` | 2949 | 31f3aaacd9b83de0f23c9b85dd313e57cabf30087b9c9e50be0b84bc0eca66ce |
| `results/grounding-jedi-firefox100-t512.json` | 2964 | 543c80f98d303ddb642c3787aca869364a4c14d1d57f0b220ee9a5def719508b |
| `results/grounding-jedi-firefox100-t640.json` | 2957 | b7909abc25f0b8281cdbe012d8cf005d497045b367e0c9cfe70cbdf69a832f0b |
| `results/grounding-jedi-firefox100-t704.json` | 2963 | 98c7b40d906c43e77ad72c7f9caad09cbae44e9de598726710dc11bb02b49d1c |
| `results/grounding-jedi-firefox100-t768.json` | 2965 | 30ac9895c3332ec555297ecd142d4ac48d28cbc1c669d2ec18ec7b55aee9ef36 |
| `results/grounding-jedi-firefox100.json` | 2923 | bebc77b50f4c11b535a9a8cc5b09a5ee46dc29c813afaf294ad8e90dd50a515f |
| `results/grounding-qwen3-vl-firefox100.json` | 2947 | a80347ffa0306beb0986db0b305096b6f83eeba9ff9062b6c02c791e7a59915e |
| `results/model-smoke.json` | 6529 | fb6acc648e9ea29bd9b0ded5bf1caaa83f1dae6f28eb034dd755ebf011627225 |
| `results/phase0/bench-physical.json` | 85879 | e3d214bb1cbae3ea2d5b8f7caab24cdf55bc093b5573d63ba903d7fa80f032f2 |
| `results/phase1/agent-service.json` | 860 | 62ebf778b4358e1e8b536d47dc5997dec747ed41624439cd56bb37908fe2aec9 |
| `results/phase1/agent-unit-network.json` | 698 | 627cb945823639030ad0e79e8aadc5ce72a4a894f1be058bb644fd249613d193 |
| `results/phase1/lifecycle.json` | 1269 | 58fdb91ab0d2baafae80fb9abe24383752d1e41101a3b0884d10b36db896c60f |
| `results/phase2-qwen3-vl-runs.json` | 32629 | 88d95b0b0ca6ff3a88516376256cc475e9bf42db45ce9e605f6f6a1fb3364cfe |
| `results/phase2-task11-runs.json` | 37933 | 45182b64ffa93dacd635986c5a6dbd24ac79c5fad5db4004248a6def5bbae650 |
| `results/phase2-task11.json` | 27935 | 132c66d646caaf1dfc84d39e32431840d91451da62b6326b483267069ecc3f9c |
| `results/phase2.1.1/live-agent-service.json` | 1118 | 9528a1a42805244a9381417f651d8ddf38560bc82b3db657cee351aab8d74007 |
| `results/phase2.1.1/live-model-cancel.json` | 578 | 83aeeca1153546a1379ca7f01331bb833361b302d7f3545daebf8eafc77c033a |
| `results/phase2.1.1/runtime-after.json` | 4655 | dcb5dbfa23edec3c19cf073d757186fd8f5e7c92b2e76e65637927fe2d48d2c6 |
| `results/phase2.1.1/runtime-before.json` | 2257 | 1ccec2a6c5118119f2b798c06b0a6ec1bac0e04daf98ce0b458899e965a1a539 |
| `results/phase2.1.1/runtime-soak-15m.json` | 4625 | a66c5d247993686fd86f5bbf763222ad1193116b4fc724cdc032dccdbc1304fd |
| `results/phase2.1.2/ipc-after-final.json` | 3949 | fef5ede79aaf80af74f6f57e3e99eb3e8e7c927d40c2efd25604e8248e3d6aaf |
| `results/phase2.1.2/ipc-after.json` | 3945 | ff088a667858e6946b6671ae5f6a1b1bc5222b0d94b9efa2320c2de0fee495df |
| `results/phase2.1.2/ipc-before-final.json` | 3726 | 9c47bdfda44b968cf0573ed506c0e9a9d4475fab32244ae5bc0b066d8b1b577b |
| `results/phase2.1.2/ipc-before.json` | 3562 | 1c42cc0a3264f42de145d23ae3bbb8d359c230ebae0a758d29d59e8ab8952344 |
| `results/phase2.1.2/live-agent-service-before.json` | 975 | 05069bfeb0aa4c66958edbe79fd49983596587d81159eba5039b164690a9af45 |
| `results/phase2.1.2/live-agent-service.json` | 974 | ed59bf0ea816cdb3651cb7b64e686f0ba8a431fa726f6085b093e304d56a77b2 |
| `results/phase2.1.2/live-combined.json` | 1668 | 9af58f34101e0592fc756b861c047ea6b4952d73ab938b973c56d64f55b3cbdf |
| `results/phase2.1.2/live-model-cancel.json` | 568 | c26ce1194cdbcd632be8fd253d80d29c9243b3abe02eccfbb322e4b400af6e6d |
| `results/phase2.1.2/runtime-after-final.json` | 5031 | eaa68b0d826c42b99895f4224b0d18e7f47cea7e0d26bc2eab75338443980cd1 |
| `results/phase2.1.2/runtime-after.json` | 5025 | 979dae179d9b2bce906313b6e5b169710548490b562269f80a14c1074ef9cfd4 |
| `results/phase2.1.2/runtime-before-max.json` | 4921 | e24a5cfa4b754f71854917df160a1d63c62825463d559d44b6a47d32e5a5ab68 |
| `results/phase2.1.2/runtime-before.json` | 4656 | 57961d0775fe111375ce02d15382b30800136f2537b71de67f9ec24f2af035ad |
| `results/phase2.1.2/soak-60min.json` | 5459231 | 62f890ef9d832e43790700e36c537fd939c23e438c738d2693ed14342626b47b |
| `results/phase2.1.2/soak-development-final.json` | 26298 | bba14bb0aba9a778584df9997dccb7504afa7da86210db1b1af9ff06cce3adf5 |
| `results/phase2.1.2/soak-development-health-final.json` | 26345 | b76087817379b081dff8e7ddc7656d77a069277d6ace0ad98257940e5d52ce27 |
| `results/phase2.1.2/soak-development.json` | 26315 | 571ecd75f87c0fcae75e9e2dda749b136ea578988c49ef958e1289167e92da82 |
| `results/phase2.1.2/soak-pre-health-fix.json` | 3441110 | 387c719d2b62a800b86a09fb36b7f32fb8d0cb83fdfbaa1a97cdd68010629936 |
| `results/phase2.2/live-model-cancel.json` | 567 | 0499e1ee1066d7b587a43c21577986e7fbeda5db05866776fcfbbc21353f36b0 |
| `results/phase2.2/nested-live-stop.json` | 147 | 997b68a9acc53269a283399893d53c27becdacb1b07ef9b3446139e9b642511f |
| `results/phase2.2/single-task-latency.json` | 921 | 5e1324eacdbd1ff05b7883fd0247ae7b78dc6197d9d059563de1cd2447179349 |
| `results/phase2.2/soak-60m.json` | 2253 | ad90dbbc2b216322540608fb93e87487cf0da1faf61110f5df9dbd1bdefdc34a |
| `results/phase2.2/soak-smoke.json` | 2168 | c31555b47d6164aa7401851d370c219b85a47a0ea4a75730db2a91a4489ee767 |
| `results/phase2.3/hybrid-en.json` | 10252 | 996b9321eeb1433be34b2749f6befeec82bae82a478931ee2c0ff688e293f7ca |
| `results/phase2.3/pipewire-demo.json` | 795 | a1317094ba426f507696a1c339de3c474bde85c2334038f5c1d4f1fe1cb54b30 |
| `results/phase2.3/pipewire-inference.json` | 3379 | 769faa18275a904490add8b302051bca816feab3a2abcb1e16e1aaa2734576ef |
| `results/phase2.3/whisper-en.json` | 10402 | 47fa53cdff6c3685f1602058d9a1ca1a7d5426e0bb249f0547ec0cb55c04764f |
| `results/phase2.3/zipformer-en.json` | 10190 | c56dff05e33c63e6f9c8eb1595fecb43527cdf5edb3c3642279d2cf9c7a63292 |
| `results/phase2.4/duplex.json` | 3077 | 26a014587f6ee8cfef339b68ac412bf1e2e60054133926b79b0f167faf5d13b9 |
| `results/phase2.4/gpu.json` | 949 | 172d5ec017b0371e20184a2b719b5f1c5de55f7ca463ee2896db62f74c80c65a |
| `results/phase2.4/physical-speaker.json` | 2997 | 1ee8cb9c5a33cb7328e1cf398d117cd5bae5c49fa9bd9ab424558d703e0c8963 |
| `results/phase2.4/pipewire-inference.json` | 3415 | 4e892687efc36c0192d827711848052573373f81d547afd3bf8b10e3b0af957d |
| `results/phase2.4/tts.json` | 1897 | 20bc82bf16dbd7debdbb64a5cf3e172eff7ad09d8835e4ca47ba8963001eb335 |
| `results/phase2.5/change-detection.json` | 956 | f8879a81f1242f71eaed1c3c79b97eee47f48f984840fdcb8c09a74b2547f585 |
| `results/phase2.5/live-wayland.json` | 1972 | 51da58aa3d154a45b2ac33c7777827648467cf6d11e4b404512be134287a95db |
| `results/phase2.6/desktop.json` | 5052 | 68664ddaebaafacf1c9a160a2e142d9638f58aff8a2973c0e1b5bcb8c2eaec79 |
| `results/phase2.6/research.json` | 6010 | de697ab344747c3f041085bd28d906b4102990e6ed42947493e4ebaa4249acaa |
| `results/phase2.7/gpu/baseline-repeat.json` | 54811 | 0506916bad9b752d819305e7d7c43e2a2f9703cf7a9b6cd21cf3de9ba6225597 |
| `results/phase2.7/gpu/baseline.json` | 55394 | 7e4a014af08416efc6571122459c41ef4718f8d3a3a983725e8e1fb447c295de |
| `results/phase2.7/gpu/batch-1024.json` | 54433 | 95339979c199cad3f03c131759939ef09537807c78adbe3820bb63b2eee41cc4 |
| `results/phase2.7/gpu/cache-512.json` | 54422 | fd486d2a6f69140bc5fb01197f1b470c284e1f77bf8efe9dab05d3cd930893da |
| `results/phase2.7/gpu/context-4096.json` | 54746 | 2eae1c00ee51df6565e8cf9348591879a2d570c8fb6c3f950fbc4f86cb02695c |
| `results/phase2.7/gpu/flash-off.json` | 6203 | 659f629a5e49242cb1f7bbef44b6f9d2058cf2ca255a7574a1a1cfc89f12ac65 |
| `results/phase2.7/gpu/flash-on.json` | 54769 | d18a3cf2b3bf23f1c65c9203c31649ab6fbf7b18747f290b8c65d7fbc79ba3a4 |
| `results/phase2.7/gpu/image-512.json` | 53456 | abe787652e3c1cdd67fc85b3afe3a5d87191aae305fa27728395d23d762e0c53 |
| `results/phase2.7/gpu/kv-k-q8.json` | 57140 | 74dd90d6dce79dadfab88ab83f018eca6a6a5ab4803cb00022cfa2f73052b9ca |
| `results/phase2.7/gpu/kv-v-q8.json` | 57219 | 2e017e03599b2a8bbb618c7f177d888f77527a8e7e208a5b44d0c5b788b5bb85 |
| `results/phase2.7/gpu/no-prompt-cache.json` | 54848 | 906ebebc8242fb233b2383b5374f41c4ce1ab729f3022ff5b523b3e172012024 |
| `results/phase2.7/gpu/no-warmup.json` | 54828 | 7e3dd2d7bae2c0b20264290509292df0603fb5bc02c20ee45d7e36f9fc953755 |
| `results/phase2.7/gpu/offload-24.json` | 96746 | aa81f0d1a79877441dcdc2abefbe4f2d4898e2c9668b96ba33c624f448e67db1 |
| `results/phase2.7/gpu/projector-cpu.json` | 75695 | b74088843bc74c9378c87ca921a74cb7b2f0e4ddbb550c9cdd7945761717e079 |
| `results/phase2.7/gpu/threads-4.json` | 54766 | a68cadda172d53f45d3f4873812e69b15857db1505be4bc7bb952585320be680 |
| `results/phase2.7/gpu/threads-batch-4.json` | 54775 | 01c5654db91b88b16d9c5d0fb18f735fdfe42a0bb8a446be3f3eb8a0ba50ef1b |
| `results/phase2.7/gpu/ubatch-256.json` | 54801 | ae4c30c0e61445e603bdcaca66a0e829db250b66eccaae7472adb08d6b04d9cd |
| `results/phase2.7/gpu-stream-diagnostic.json` | 55922 | 0fe3b4eff50c5f7caf3306f4ac5cdf0c284a1ee24427264c584d4073e102faf1 |
| `results/phase2.7/gpu-summary.json` | 25121 | 7daba54f89b4bbe6a198929ab3c1f85af755f9b7a84e7bbfe1f102bb083f5411 |
| `results/phase2.7/interaction-baseline.json` | 70567 | 22643def2a8dfebc7f5584454d33dfdcf9c4673bcb980233f6e056d01ae7a936 |
| `results/phase2.7/interaction-candidate.json` | 249951 | de24c290a1a321ac997d737ef02dcb719d58b1c84a75ce9181b10970df41f9b7 |
| `results/phase2.7/interaction-initial-baseline.json` | 70558 | bfef31bea0df49d24fddbd0a1fa6495f75761b822371c610cec808e3ca0b1265 |
| `results/phase2.7/interaction-initial-candidate.json` | 249948 | f849a5b925f61779458c4f110fc3f0be55788ff84ab76671f3bab131e7c92496 |
| `results/phase2.7/png-screening.json` | 4909 | 4dac67913fdcdce089cc17c8cea062448a1d269eb454ea09620cce773ab8c4eb |
| `results/phase2.7/preparation-baseline.json` | 17591 | 268ed7bedf9e1c20f549c0e95126189920e48591cf5245764e192b3290571a40 |
| `results/phase2.7/preparation-candidate.json` | 17586 | 0c5e6a4a2dc849811b8d9108cc12ff7fd6d8fd219b7fb7b559b145c4e2cffd0b |
| `results/phase2.7/preparation-initial-baseline.json` | 8622 | 50d5af099802b47c0682b527b922b4648e79a41053c1d2989035a0857faaac61 |
| `results/phase2.7/preparation-initial-candidate.json` | 8617 | 3bf185db7dbc2ab1ed32b2eea69ded937d534b9261502e791f57f48d05e5e887 |
| `results/phase2.7/workflows-baseline/suite.json` | 20364 | 5d2fef58146277609a0bafaf03f6573d80af1b7b20a6d8de81c51ebaddb66171 |
| `results/phase2.7/workflows-candidate/suite.json` | 24487 | 361722bb8801f19c78beb8bee096348592286c72612db325eb8b6daa7e1bdc28 |
| `results/phase2.7/workflows-release-baseline/suite.json` | 17019 | b2fedd383563d8b996f8dcb09f1965a29367ddc3eb45812c19c9a7e7e6b48a76 |
| `results/phase2.7/workflows-release-candidate/suite.json` | 17232 | cde31989fd4f9b1f37de2a223ee2a1194407261f2426cf6b200b28e526769f37 |
| `results/phase2.7/workflows-simulation.json` | 6303 | 2b715cc85b44bdad50d2894ea91d0a06b79bc0ece289e5ef37346fff5f314607 |
| `results/phase2.8/memory-benchmark.json` | 3456 | 3e9a0cd65116fe27c8e400bdd854e6c123808d7cb8b2ec6f74be43bd96d2cdea |
| `results/phase2.9/demonstrations.json` | 2832 | 7fbdfeeb4749b74626880326bbbf03e7f659b582152a4c7ef9746a3497e395bb |
| `results/phase2.9/live-systemd.json` | 483 | e09f9a5dba660addeccf7d63deaddee10d9734e7c7edc8302702bfe1215c6dff |
| `results/phase3.0/contract.json` | 5876 | 232ab5d6f850f968f493b948103c0a9f7776a70084b6bfdb9c8837ca05bd6044 |
| `results/phase3.0/development.json` | 6303 | 2b715cc85b44bdad50d2894ea91d0a06b79bc0ece289e5ef37346fff5f314607 |
| `results/phase3.0/native-model-unavailable.json` | 9197 | 45b9140666ec64b183f8af0928f01d00472e06a8c7898345ada1f44eada50bce |
| `results/phase3.0/native-workflows.json` | 19108 | e2c0918d3c07c21698385bda4fd2ba69fe4f84a790c2df7ece4b5af7d62f5368 |
| `results/phase3.0/native.json` | 77255 | 00398a862d8b2fa3936a3a98815dbd2e95fff5c973a2fa2b59c3f36c2d557afd |
| `results/phase3.1/checks.json` | 1480 | 68c07f0fb2e5044da014c73c7bd6df2b083adaf096eb7d274a52cfe6278b1e07 |
| `results/phase3.1/native.json` | 2160 | 91be034d6ee501699b849d3a867c1fe6af9f8d6c42c06f93e873df8d53c3acd3 |
| `results/release-qualification/agent-service-local-model.json` | 1668 | 3ae023a26eb41e04905358dbbb46091051b7de14bd381323142cd78c3c1e077d |
| `results/release-qualification/background-ipc-30s.json` | 2169 | b017338814b10f5c71628901f12a01fe07d294cf4c458ef57e724ede28133769 |
| `results/release-qualification/desktop.json` | 1524 | 9ae05694a66c8f3d3b3cbf0848583abcac525a750d2d8e863b684bd45e0fc29d |
| `results/release-qualification/handoff-repeat.json` | 14391 | ba7fa023c105e2f0441d9e1874011cc94dfa99e136186828cef09bbabb933a21 |
| `results/release-qualification/inference-prep.json` | 17586 | 04bc42a21826aca879b36558f6a4f4d38ab72e790a6fdc402703614e723d76a4 |
| `results/release-qualification/interaction.json` | 250006 | 4b847a80b3a896b9cd348ecb093e36b8f9d510a7005bfe4397887e972469fc94 |
| `results/release-qualification/live-model-cancel.json` | 567 | 29ada15b76797185aa1f27d9fb5c6a8ee9f3480881981e864989d5a515f2669a |
| `results/release-qualification/native-tasks.json` | 114365 | 3e294b06ac0a8df334fc269272da0b25821b9c241fe69187a632f39daa024ae6 |
| `results/release-qualification/native-workflows.json` | 24604 | f466fe8b7c83539dce8654f9aa02f8cb23acc1df6e8ed3421fd887b3ebe45399 |
| `results/release-qualification/osv-advisories.json` | 6353 | 500ea6906276e6c70689a13ff14959b9e3e1e95a26bc1fc803049584f213420b |
| `results/release-qualification/osv-queries.json` | 25776 | 3a6a766e3e3e6cc99cd3d7b50e082ff13c0d8b970aae8fe38770f232bfb9000d |
| `results/release-qualification/osv-response.json` | 923 | 4750fa552b91ab30d75780d5490c4b48a889f201965701d7da325958868a5696 |
| `results/release-qualification/phase3-contract.json` | 5883 | 4a9064ad9030ae7e5803137720ab3c4ff061fe9ace28f1917b5cd48eba9204a5 |
| `results/release-qualification/phase31-contract.json` | 5887 | 4c92bb42ce6f7602b5bfdef5561118f4d5244eece5d80474229a4cf3785ae826 |
| `results/release-qualification/python-runtime.cdx.json` | 118619 | 702bf9630e0549c60dd57c2400b400839504cc2d6d0ac15574bcbbd15054e4aa |
| `results/release-qualification/runtime-at-capacity.json` | 5016 | fd2863216810889d12f522220ed2feece126d9572bda1d5e2480f75351a47077 |
| `results/release-qualification/runtime-default-repeat.json` | 5032 | bfb6f0b084d8f51100ca19d34f26fce99b0ea6c4e42b53460692e05e4e2f83a6 |
| `results/release-qualification/rust-workspace.cdx.json` | 98085 | d616cc465617703b709bbc632edaf29477f163c889d22f57f274527317d3f92b |
| `results/release-qualification/voice-self-test.json` | 2021 | e09632bf733dac03be03671c2c453cfa62770b94669d7b0af50a98bccd21ded9 |
| `results/vram-soak-30min.json` | 803 | 10aabe1acd593be208f06fbead838e2299514d2c5cd12c93475b1fbfd609b53e |
| `results/vram-soak-gui-owl-1.5-4b-30m.json` | 16252 | 4ffd6744e610716fb99e7bc8d31078dba6faa8c17b2092888023ac706b70574e |

All expected core inputs are present.

## Phase 2 Task 11 status and gates

- Task: `11`; measured: `2026-12-22`; recorded status: **miss**

Recorded reason:

> On 2026-12-22 the AT-SPI-on five-run T06-T10 suite reached 19/25: T06 5/5, T07 0/5, T08 5/5, T09 4/5, T10 5/5 (per-task >=3/5 gate still fails because T07 remains 0/5, a Jedi grounding limitation; T09 had one residual stale_target failure). The 300-call grounding rerun passed both thresholds on the local generated Firefox kiosk dataset (full 200/200, crop 100/100, p50 1356.191 ms, 0 invalid), but that dataset is still not 100 consented personal-app screens. The 200-action click loop measured p50 981.765 ms / p95 1741.370 ms, missing the 250/450 ms targets (model-only p50 600.878 ms / p95 1360.161 ms); 30-minute VRAM soak high-water 4707 MiB remained below the 5.5 GB target. Record Phase 2 as miss honestly with P0-P3 AT-SPI reliability work landed.

| Gate | Status | Recorded values |
|---|---|---|
| Click loop | measured_miss; target_met=no | n=200, p50=981.765 ms, p95=1741.370 ms, p99=1869.181 ms; attempts=201, failed=1; model-only p50=600.878 ms, p95=1360.161 ms; evidence `results/click-loop-jedi-200.json` |
| Grounding | measured_local_firefox_pages_thresholds_met; thresholds_met=yes | screens=100, scored=300, full_screen=1.0000, crop_only=1.0000, invalid=0, p50=1356.191 ms, p95=1399.882 ms; report `results/grounding-jedi-firefox100.json` |
| Model decision (grounding) | measured_met; target_met=yes | n=300, p50=1356.191 ms (target < 1500.000 ms), p95=1399.882 ms, invalid=0; warm=603.603 ms, cold=2630.513 ms |
| T06-T10 5-run gate | measured_miss; passed=no | runs_executed=5, latency p50=2850.359 ms, p95=5903.435 ms; evidence `results/phase2-task11-runs.json` |
| 30-minute VRAM high-water | measured_met; below_target=not measured | high_water=4.597 GiB (4707 MiB), target=5.500 GB, samples=1737, duration=1800.0 s |
| Fallback comparison (recorded) | retain_baseline_jedi; measured_inferior_retain_baseline | non_inferior_latency=no, non_inferior_success=no; scope: historical pre-GBNF measurements from 2026-12-18 (response_format path); not rerun after compact GBNF rework |
| Image-token ablation | selected cap=704 | 704 is the only tested cap with both generated-screen grounding thresholds met and p50 < 1500 ms while retaining stronger full-screen/category quality than 640 (640 passed too but had icon 0.853 and invalid 16; 768 pa... |
| Fallback model readiness | ready | checks=4/4, missing=not measured |
| Model smoke gate | measured | warm=603.603 ms, cold=2630.513 ms; scope: 2026-12-18 measurement at prior 1280 cap; same pinned weights/runtime, not rerun on 2026-12-19 |

## Click-loop latency (full loop vs model-only)

- Artifact: `results/click-loop-jedi-200.json`; measured `2026-12-22`; task `t06-compose`.
- Model: `jedi-3b-1080p`; image_max_tokens `704`; weights `~/skynet-vlm-bench/jedi/Jedi-3B-1080p-Q4_K_M.gguf`; mmproj `~/skynet-vlm-bench/jedi/mmproj-model-f16.gguf`; runtime `~/skynet-vlm-bench/bin/llama-b13368/llama-server`.
- Environment: GPU `NVIDIA GeForce RTX 3050 6GB Laptop GPU (6144 MiB)`; session `scripts/test-session disposable nested Hyprland HEADLESS-1 (1920x1080@60, scale 1.25), fixture-gui --scenario browser, real skynetd --target-window, constrained AgentService, AT-SPI on`.
- Definition: click_loop_ms = original observed frame capture timestamp (frame.get ts) -> daemon action.result timestamp after native input executor returned. Includes model inference, validation, policy/confirmation and injection; excludes post-action settle/verification and agent.do IPC. model_only_ms is the model call latency reported by the loop; agent_do_elapsed_ms includes settle (0.2s) and verification.
- Confirmation provenance: Each raw click was approved by the test-only independent input_actor surface wrapper using its out-of-band decision file; no manual recovery.

| Counter | Recorded value |
|---|---|
| actions_requested | 200 |
| attempts | 201 |
| successful_clicks | 200 |
| failed_attempts | 1 |
| batches | 6 |
| fixture_compose_click_count | 200 |
| parse_issues | [] |
| samples_in_report | 200 |

| Metric | n | p50 ms | p95 ms | p99 ms | mean ms | min ms | max ms |
|---|---|---|---|---|---|---|---|
| Complete click loop (frame capture -> action result after injection) | 200 | 981.765 | 1741.370 | 1869.181 | 1030.075 | 946.950 | 1888.264 |
| Model-only latency (inference; excludes capture/policy/injection) | 200 | 600.878 | 1360.161 | 1441.124 | 645.244 | 594.519 | 1444.430 |
| Frame to dispatch | 200 | 975.377 | 1738.370 | 1866.181 | 1022.700 | 932.950 | 1885.264 |
| Dispatch to result (executor) | 200 | 3.000 | 17.000 | 18.000 | 7.375 | 1.000 | 20.000 |
| agent.do elapsed (excludes pre-request/post-result) | 200 | 1331.649 | 2030.333 | 2247.193 | 1371.130 | 1232.731 | 2254.638 |

Recorded target comparison (thresholds from `results/phase2-task11.json`):

- p50 target `< 250.000 ms` vs measured `981.765 ms` -> **miss**
- p95 target `< 450.000 ms` vs measured `1741.370 ms` -> **miss**
- Recorded gate status `measured_miss`, target_met=`no`.

Failed attempts (reported separately, never counted as successful clicks):

| Batch | Attempt | agent.do elapsed ms | Error | Model calls | Approvals | Executed actions | Success |
|---|---|---|---|---|---|---|---|
| 2 | 12 | 678.127 | stale_target: stale_target | 12 | 0 | 0 | no |

Notes recorded in the artifact:

- Five fresh isolated 40-action sessions (daemon SessionBudget default cap is 40 steps per session), plus one fresh single-action session to replace the one stale_target attempt that did not dispatch, yielding 200 successfully injected clicks.
- Repeated agent.do instructions on one active agent/daemon session per batch.
- Each successful T06 click opens Compose (idempotent fixture state) and enables deterministic verification.
- Failed attempts are reported separately; no successful sample was dropped or trimmed.

## Grounding (model decision only, not full click-loop)

- Scope: all committed grounding files are model-decision-only (`scope=model_decision_only_not_full_loop`), not full click-loop latency.
- Dataset caveat recorded in `results/phase2-task11.json`: real Firefox kiosk screenshots of locally generated pages, not 100 consented personal-app screens; dataset outside git
- Scope note recorded in `results/phase2-task11.json`: Clean single 300-call grounding rerun on 2026-12-22 with manifest image_max_tokens=704 after 2026-12-21 prompt/GBNF cleanup; same local generated Firefox kiosk dataset. All 300 predictions were valid (no invalid predictions); results improved over the 2026-12-19 canonical run (full 195/200, crop 92/100, p50 1446.045 ms).
- The committed grounding dataset is 100 locally generated Firefox kiosk pages; 100 consented personal-app screens are not present in committed results.

| Report | Model | Image max tokens | Screens | Targets | Status | Scope | Invalid | Latency n | p50 ms | p95 ms | Thresholds met |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `results/grounding-gui-owl-1.5-4b-firefox100-t704.json` | gui-owl-1.5-4b-instruct | 704 | 100 | 100 | measured | model_decision_only_not_full_loop | 0 | 300 | 1574.937 | 1840.876 | yes |
| `results/grounding-jedi-firefox100-t1280.json` | Jedi-3B-1080p | 1280 | 100 | 100 | measured | model_decision_only_not_full_loop | 8 | 292 | 2409.364 | 2489.547 | yes |
| `results/grounding-jedi-firefox100-t512.json` | Jedi-3B-1080p | 512 | 100 | 100 | measured | model_decision_only_not_full_loop | 18 | 282 | 1152.657 | 1201.746 | no |
| `results/grounding-jedi-firefox100-t640.json` | Jedi-3B-1080p | 640 | 100 | 100 | measured | model_decision_only_not_full_loop | 16 | 284 | 1357.739 | 1410.864 | yes |
| `results/grounding-jedi-firefox100-t704.json` | Jedi-3B-1080p | 704 | 100 | 100 | measured | model_decision_only_not_full_loop | 13 | 287 | 1446.045 | 1478.034 | yes |
| `results/grounding-jedi-firefox100-t768.json` | Jedi-3B-1080p | 768 | 100 | 100 | measured | model_decision_only_not_full_loop | 11 | 289 | 1523.123 | 1556.340 | yes |
| `results/grounding-jedi-firefox100.json` | Jedi-3B-1080p | 704 | 100 | 100 | measured | model_decision_only_not_full_loop | 0 | 300 | 1356.191 | 1399.882 | yes |
| `results/grounding-qwen3-vl-firefox100.json` | Qwen3-VL-4B-Instruct | not measured | 100 | 100 | measured | model_decision_only_not_full_loop | 10 | 290 | 3349.251 | 3616.507 | no |

### Grounding modes with computed Wilson 95% intervals

| Report | Mode | Hits/total | Accuracy | Wilson 95% (computed) | Wilson 95% (recorded) |
|---|---|---|---|---|---|
| `results/grounding-gui-owl-1.5-4b-firefox100-t704.json` | 1024p | 100/100 | 1.0000 | [0.963005, 1.000000] | [0.963005, 1.000000] |
| `results/grounding-gui-owl-1.5-4b-firefox100-t704.json` | 720p | 100/100 | 1.0000 | [0.963005, 1.000000] | [0.963005, 1.000000] |
| `results/grounding-gui-owl-1.5-4b-firefox100-t704.json` | crop_only | 98/100 | 0.9800 | [0.929987, 0.994498] | [0.929987, 0.994498] |
| `results/grounding-jedi-firefox100-t1280.json` | 1024p | 100/100 | 1.0000 | [0.963005, 1.000000] | [0.963005, 1.000000] |
| `results/grounding-jedi-firefox100-t1280.json` | 720p | 98/100 | 0.9800 | [0.929987, 0.994498] | [0.929987, 0.994498] |
| `results/grounding-jedi-firefox100-t1280.json` | crop_only | 94/100 | 0.9400 | [0.875230, 0.972214] | [0.875230, 0.972214] |
| `results/grounding-jedi-firefox100-t512.json` | 1024p | 98/100 | 0.9800 | [0.929987, 0.994498] | [0.929987, 0.994498] |
| `results/grounding-jedi-firefox100-t512.json` | 720p | 98/100 | 0.9800 | [0.929987, 0.994498] | [0.929987, 0.994498] |
| `results/grounding-jedi-firefox100-t512.json` | crop_only | 85/100 | 0.8500 | [0.767163, 0.906941] | [0.767163, 0.906941] |
| `results/grounding-jedi-firefox100-t640.json` | 1024p | 95/100 | 0.9500 | [0.888248, 0.978457] | [0.888248, 0.978457] |
| `results/grounding-jedi-firefox100-t640.json` | 720p | 95/100 | 0.9500 | [0.888248, 0.978457] | [0.888248, 0.978457] |
| `results/grounding-jedi-firefox100-t640.json` | crop_only | 94/100 | 0.9400 | [0.875230, 0.972214] | [0.875230, 0.972214] |
| `results/grounding-jedi-firefox100-t704.json` | 1024p | 97/100 | 0.9700 | [0.915479, 0.989746] | [0.915479, 0.989746] |
| `results/grounding-jedi-firefox100-t704.json` | 720p | 98/100 | 0.9800 | [0.929987, 0.994498] | [0.929987, 0.994498] |
| `results/grounding-jedi-firefox100-t704.json` | crop_only | 92/100 | 0.9200 | [0.850017, 0.958907] | [0.850017, 0.958907] |
| `results/grounding-jedi-firefox100-t768.json` | 1024p | 98/100 | 0.9800 | [0.929987, 0.994498] | [0.929987, 0.994498] |
| `results/grounding-jedi-firefox100-t768.json` | 720p | 98/100 | 0.9800 | [0.929987, 0.994498] | [0.929987, 0.994498] |
| `results/grounding-jedi-firefox100-t768.json` | crop_only | 93/100 | 0.9300 | [0.862503, 0.965681] | [0.862503, 0.965681] |
| `results/grounding-jedi-firefox100.json` | 1024p | 100/100 | 1.0000 | [0.963005, 1.000000] | [0.963005, 1.000000] |
| `results/grounding-jedi-firefox100.json` | 720p | 100/100 | 1.0000 | [0.963005, 1.000000] | [0.963005, 1.000000] |
| `results/grounding-jedi-firefox100.json` | crop_only | 100/100 | 1.0000 | [0.963005, 1.000000] | [0.963005, 1.000000] |
| `results/grounding-qwen3-vl-firefox100.json` | 1024p | 83/100 | 0.8300 | [0.744518, 0.891065] | [0.744518, 0.891065] |
| `results/grounding-qwen3-vl-firefox100.json` | 720p | 66/100 | 0.6600 | [0.562775, 0.745386] | [0.562775, 0.745386] |
| `results/grounding-qwen3-vl-firefox100.json` | crop_only | 59/100 | 0.5900 | [0.492013, 0.681328] | [0.492013, 0.681328] |

### Aggregate grounding gates with computed Wilson 95% intervals

| Report | Full-screen hits/total | Full-screen acc | Full-screen Wilson 95% | Full-screen threshold | Crop-only hits/total | Crop-only acc | Crop-only Wilson 95% | Crop-only threshold |
|---|---|---|---|---|---|---|---|---|
| `results/grounding-gui-owl-1.5-4b-firefox100-t704.json` | 200/200 | 1.0000 | [0.981154, 1.000000] | 0.800 | 98/100 | 0.9800 | [0.929987, 0.994498] | 0.920 |
| `results/grounding-jedi-firefox100-t1280.json` | 198/200 | 0.9900 | [0.964278, 0.997253] | 0.800 | 94/100 | 0.9400 | [0.875230, 0.972214] | 0.920 |
| `results/grounding-jedi-firefox100-t512.json` | 196/200 | 0.9800 | [0.949712, 0.992196] | 0.800 | 85/100 | 0.8500 | [0.767163, 0.906941] | 0.920 |
| `results/grounding-jedi-firefox100-t640.json` | 190/200 | 0.9500 | [0.910421, 0.972618] | 0.800 | 94/100 | 0.9400 | [0.875230, 0.972214] | 0.920 |
| `results/grounding-jedi-firefox100-t704.json` | 195/200 | 0.9750 | [0.942821, 0.989275] | 0.800 | 92/100 | 0.9200 | [0.850017, 0.958907] | 0.920 |
| `results/grounding-jedi-firefox100-t768.json` | 196/200 | 0.9800 | [0.949712, 0.992196] | 0.800 | 93/100 | 0.9300 | [0.862503, 0.965681] | 0.920 |
| `results/grounding-jedi-firefox100.json` | 200/200 | 1.0000 | [0.981154, 1.000000] | 0.800 | 100/100 | 1.0000 | [0.963005, 1.000000] | 0.920 |
| `results/grounding-qwen3-vl-firefox100.json` | 149/200 | 0.7450 | [0.680369, 0.800396] | 0.800 | 59/100 | 0.5900 | [0.492013, 0.681328] | 0.920 |

### Category accuracy

| Report | text | icon | menu | small |
|---|---|---|---|---|
| `results/grounding-gui-owl-1.5-4b-firefox100-t704.json` | 1.0000 | 1.0000 | 0.9733 | 1.0000 |
| `results/grounding-jedi-firefox100-t1280.json` | 0.9600 | 0.9867 | 0.9467 | 1.0000 |
| `results/grounding-jedi-firefox100-t512.json` | 0.9867 | 0.9333 | 0.9200 | 0.9067 |
| `results/grounding-jedi-firefox100-t640.json` | 0.9867 | 0.8533 | 0.9467 | 1.0000 |
| `results/grounding-jedi-firefox100-t704.json` | 0.9867 | 0.9733 | 0.9200 | 0.9467 |
| `results/grounding-jedi-firefox100-t768.json` | 0.9867 | 0.9867 | 0.9467 | 0.9333 |
| `results/grounding-jedi-firefox100.json` | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| `results/grounding-qwen3-vl-firefox100.json` | 0.7600 | 0.7333 | 0.6400 | 0.6400 |

### Image-token ablation (recorded in phase2-task11.json)

- Model: `jedi-3b-1080p`; measured `2026-12-19`; selected image_max_tokens: `704`.
- Selection reason: 704 is the only tested cap with both generated-screen grounding thresholds met and p50 < 1500 ms while retaining stronger full-screen/category quality than 640 (640 passed too but had icon 0.853 and invalid 16; 768 passed accuracy but p50 1523.123 ms missed latency; 1280 passed accuracy but p50 2409.364 ms missed latency).
- Scope note: Each cap was run as a full 300-call grounding run against the same 100-screen local generated Firefox kiosk dataset with matching llama-server --image-max-tokens and client image_max_tokens; dataset caveat applies.

| Cap | Full-screen acc | Crop-only acc | p50 ms | p95 ms | Invalid | Thresholds met | Latency target met | Peak VRAM MiB | Report |
|---|---|---|---|---|---|---|---|---|---|
| 512 | 0.9800 | 0.8500 | 1152.657 | 1201.746 | 18 | no | yes | 3789 | results/grounding-jedi-firefox100-t512.json |
| 640 | 0.9500 | 0.9400 | 1357.739 | 1410.864 | 16 | yes | yes | 3823 | results/grounding-jedi-firefox100-t640.json |
| 704 | 0.9750 | 0.9200 | 1446.045 | 1478.034 | 13 | yes | yes | 3837 | results/grounding-jedi-firefox100-t704.json |
| 768 | 0.9800 | 0.9300 | 1523.123 | 1556.340 | 11 | yes | no | 3855 | results/grounding-jedi-firefox100-t768.json |
| 1280 | 0.9900 | 0.9400 | 2409.364 | 2489.547 | 8 | yes | no | 4009 | results/grounding-jedi-firefox100-t1280.json |

## Task suite runs (committed T06-T10 artifacts)

### `results/phase2-qwen3-vl-runs.json`

- Model: `qwen3-vl-4b-instruct`; weights `~/skynet-vlm-bench/models/Qwen3VL-4B-Instruct-Q4_K_M.gguf`; mmproj `~/skynet-vlm-bench/models/mmproj-Qwen3VL-4B-Instruct-F16.gguf`; runtime `~/skynet-vlm-bench/bin/llama-b13368/llama-server`; image_max_tokens `not measured`.
- Measured `2026-12-18`; GPU `NVIDIA GeForce RTX 3050 6GB Laptop GPU (6144 MiB)`; session `scripts/test-session disposable nested Hyprland (1841x1038 pinned) with fixture-gui --scenario browser, real skynetd, AgentService`; peak_sampled_vram_mib `not measured`.
- Confirmation provenance: Required raw-input confirmations were approved by the test-only independent actor wrapper (tests/isolation/input_actor.py) through its out-of-band decision file; this is independent-client injection, not physical input and not manual recovery. Approvals are reported separately from autonomous state checks.

| Task | Runs | Successes | Success rate | Wilson 95% | Gate passed | Latency p50 ms | Latency p95 ms | Approvals (separate) | Manual rescues |
|---|---|---|---|---|---|---|---|---|---|
| t06-compose | 5 | 4 | 0.8000 | [0.375528, 0.963777] | yes | 3452.108 | 3490.673 | 4 | 0 |
| t07-draft | 5 | 0 | 0.0000 | [0.000000, 0.434491] | no | 5709.573 | 6601.793 | 5 | 0 |
| t08-send-confirm | 5 | 0 | 0.0000 | [0.000000, 0.434491] | no | 6274.120 | 7181.411 | 5 | 0 |
| t09-scroll | 5 | 0 | 0.0000 | [0.000000, 0.434491] | no | 6679.668 | 7539.227 | 0 | 0 |
| t10-drag | 5 | 0 | 0.0000 | [0.000000, 0.434491] | no | 5642.524 | 7384.902 | 0 | 0 |
| **Total** | 25 | 4 | 0.1600 | [0.064033, 0.346540] | see per-task gates | 5766.119 | 7384.902 | 14 | 0 |

Success means the end-state checker passed with agent success and no manual rescue; approvals are logged separately from manual rescue and are not counted as success. Wilson intervals describe individual run proportions.

Failed runs / failed tasks:

| Failed task | Failed run numbers | Unique errors (truncated) | Manual rescues |
|---|---|---|---|
| t06-compose | 1 | stale_target: observation target/sequence changed before execution | 0 |
| t07-draft | 1, 2, 3, 4, 5 | ask_user: stale_target: proposal target does not match supplied observation target | 0 |
| t08-send-confirm | 1, 2, 3, 4, 5 | ask_user: stale_target: proposal target does not match supplied observation target | 0 |
| t09-scroll | 1, 2, 3, 4, 5 | ask_user: model response is not a valid ActionProposal: 1 validation error for ActionProposal   Invalid JSON: EOF while parsing an object... | 0 |
| t10-drag | 1, 2, 3, 4, 5 | ask_user: model response is not a valid ActionProposal: 1 validation error for ActionProposal   Invalid JSON: EOF while parsing an object... | 0 |

### `results/phase2-task11-runs.json`

- Model: `jedi-3b-1080p`; weights `~/skynet-vlm-bench/jedi/Jedi-3B-1080p-Q4_K_M.gguf`; mmproj `~/skynet-vlm-bench/jedi/mmproj-model-f16.gguf`; runtime `~/skynet-vlm-bench/bin/llama-b13368/llama-server`; image_max_tokens `704`.
- Measured `2026-12-22`; GPU `NVIDIA GeForce RTX 3050 6GB Laptop GPU (6144 MiB)`; session `scripts/test-session disposable nested Hyprland HEADLESS-1 (1920x1080@60, scale 1.25) with fixture-gui --scenario browser, real skynetd --target-window, constrained AgentService, AT-SPI bus enabled, isolated per-run fixture/daemon/agent state`; peak_sampled_vram_mib `4707`.
- Confirmation provenance: Required raw-input confirmations were approved by the test-only independent actor wrapper (tests/isolation/input_actor.py) through its out-of-band decision file; this is independent-client injection, not physical input and not manual recovery. Approvals are reported separately from autonomous state checks.

| Task | Runs | Successes | Success rate | Wilson 95% | Gate passed | Latency p50 ms | Latency p95 ms | Approvals (separate) | Manual rescues |
|---|---|---|---|---|---|---|---|---|---|
| t06-compose | 5 | 5 | 1.0000 | [0.565509, 1.000000] | yes | 1138.171 | 1327.517 | 5 | 0 |
| t07-draft | 5 | 0 | 0.0000 | [0.000000, 0.434491] | no | 2872.430 | 2926.015 | 10 | 0 |
| t08-send-confirm | 5 | 5 | 1.0000 | [0.565509, 1.000000] | yes | 1113.679 | 1993.344 | 5 | 0 |
| t09-scroll | 5 | 4 | 0.8000 | [0.375528, 0.963777] | yes | 4695.581 | 5903.435 | 31 | 0 |
| t10-drag | 5 | 5 | 1.0000 | [0.565509, 1.000000] | yes | 5440.609 | 9137.740 | 25 | 0 |
| **Total** | 25 | 19 | 0.7600 | [0.565699, 0.885038] | see per-task gates | 2850.359 | 5903.435 | 76 | 0 |

Success means the end-state checker passed with agent success and no manual rescue; approvals are logged separately from manual rescue and are not counted as success. Wilson intervals describe individual run proportions.

Failed runs / failed tasks:

| Failed task | Failed run numbers | Unique errors (truncated) | Manual rescues |
|---|---|---|---|
| t07-draft | 1, 2, 3, 4, 5 | ask_user: verification mismatch: fixture_state: fixture state 'Subject'='', expected 'Quarterly update' | 0 |
| t09-scroll | 2 | stale_target: stale_target | 0 |

These historical comparisons cover T06-T10 only. The local fixture evaluation reports coverage of all scheduled tasks separately.

## Model alternative decision (MODEL.md rules)

- Baseline: `jedi-3b-1080p` (`results/phase2-task11-runs.json`, measured `2026-12-22`).
- Alternative: `qwen3-vl-4b-instruct` (`results/phase2-qwen3-vl-runs.json`, measured `2026-12-18`).
- Paired differences are alternative - baseline over complete 5-task suite runs, paired by run index.

| Run | Baseline success rate | Alternative success rate | Baseline p95 ms | Alternative p95 ms | Relative p95 diff | Success diff |
|---|---|---|---|---|---|---|
| 1 | 0.8000 | 0.0000 | 9137.740 | 7539.227 | -17.49% | -80.00 pp |
| 2 | 0.6000 | 0.2000 | 5440.609 | 7174.367 | +31.87% | -40.00 pp |
| 3 | 0.8000 | 0.2000 | 5537.718 | 6679.668 | +20.62% | -60.00 pp |
| 4 | 0.8000 | 0.2000 | 5903.435 | 6197.392 | +4.98% | -60.00 pp |
| 5 | 0.8000 | 0.2000 | 5432.712 | 6278.770 | +15.57% | -60.00 pp |

| Model | Task successes/runs | Success rate | Wilson 95% | Task-run latency p50 ms | Task-run latency p95 ms |
|---|---|---|---|---|---|
| Baseline (Jedi) | 19/25 | 0.7600 | [0.565699, 0.885038] | 2850.359 | 5903.435 |
| Alternative (Qwen3-VL) | 4/25 | 0.1600 | [0.064033, 0.346540] | 5766.119 | 7384.902 |

- Computed decision: **retain_baseline** (`status=non_inferiority_failed`, paired runs=5).
- One-sided 95% upper bound on relative p95 latency difference: `+23.10%` (raw `0.231004`; non-inferiority requires `< +10.00%`).
- One-sided 95% lower bound on success difference: `-68.00 pp` (raw `-0.680000`; non-inferiority requires `> -5.00 pp`).
- Non-inferior flags: latency=`no`, success=`no`; superiority flags: latency=`no`, success=`no`.
- Rule reason: CI crossed or missed the non-inferiority margin on: latency non-inferiority, success non-inferiority; retain the simpler baseline.

### Recorded historical fallback comparison (phase2-task11.json)

- Baseline `jedi-3b-1080p`, alternative `qwen3-vl-4b-instruct`; recorded decision **retain_baseline_jedi**, status `measured_inferior_retain_baseline`.
- Measurement scope: historical pre-GBNF measurements from 2026-12-18 (response_format path); not rerun after compact GBNF rework
- Recorded non-inferiority: latency=`no`, success=`no`; superiority: latency=`no`, success=`no`.
- Recorded overall rates: baseline=`0.4000` (p50 `2988.135` ms, p95 `4595.085` ms), alternative=`0.1600` (p50 `5766.119` ms, p95 `7384.902` ms).
- Recorded paired bootstrap bounds
  - `suite_5_paired_bootstrap`: relative p95 upper `99.13%`, success lower `-32.0 pp`.
  - `run_25_paired_bootstrap`: relative p95 upper `103.66%`, success lower `-40.0 pp`.
- Recorded note: Under IMPLEMENTATION.md/MODEL.md (alternative - baseline, thresholds > -5 pp and < +10%), the 2026-12-18 pre-GBNF fallback measurements failed both non-inferiority gates and grounding thresholds while peaking at 4845 MiB VRAM; retain jedi-3b-1080p baseline. The fallback now uses schema-compiled compact GBNF (validated by live 6-prompt smokes on 2026-12-19), but the full Qwen grounding/task benchmarks were not rerun after that change.

**Consistency limitation:** the historical recorded comparison does not match the currently committed paired run files (baseline recorded=0.4000 vs committed runs=0.7600). The computed decision above uses the committed paired runs; the recorded block is retained as historical evidence only.

### Other models

`gui-owl-1.5-4b-instruct` has committed synthetic-screen grounding and VRAM-soak JSON, but no committed paired 5-run task-suite JSON; its MODEL.md model-alternative decision is not measured.

## VRAM and 30-minute soak

### `results/vram-soak-30min.json`

| Field | Value |
|---|---|
| measured | 2026-12-22 |
| gpu | NVIDIA GeForce RTX 3050 6GB Laptop GPU (6144 MiB) |
| context | 1 Hz sampler loop over pinned Jedi llama-server + grounding/click-loop benchmark activity (1737 samples over 1800 s); steady 3982 MiB after the initial 4707 MiB peak during model/benchmark activity. |
| duration_s | 1800 |
| samples | 1737 |
| sample_interval_s | 1 |
| high_water_gib | 4.597 |
| target_gb | 5.5 |
| below_target | True |
| memory_total_mib | 6144 |
| memory_used_mib.min | 3982 |
| memory_used_mib.p50 | 3982 |
| memory_used_mib.mean | 4055.877 |
| memory_used_mib.p95 | 4707 |
| memory_used_mib.max | 4707 |
| start_utc | 2026-12-22T05:08:27+00:00 |
| end_utc | 2026-12-22T05:38:27+00:00 |

### `results/vram-soak-gui-owl-1.5-4b-30m.json`

| Summary field | Value |
|---|---|
| model | gui-owl-1.5-4b-instruct |
| context | 8192 |
| image_max_tokens | 704 |
| duration_s | 1800.0 |
| samples | 120 |
| inferences | 60 |
| errors | 0 |
| vram_min_mib | 4326 |
| vram_max_mib | 4420 |
| vram_first_mib | 4326 |
| vram_last_mib | 4410 |
| vram_drift_mib | 84 |
| infer_p50_ms | 950.3 |
| infer_max_ms | 1023.2 |
| status | pass |

| Computed from committed samples | n | stat 1 | stat 2 | stat 3 |
|---|---|---|---|---|
| temperature_c (samples) | 120 | 43.000 | 48.000 | 45.933 |
| used_mib (samples) | 120 | p50=4410.000 | p95=4420.000 | min=4326.000, max=4420.000 |
| infer_ms (samples) | 60 | p50=950.200 | p95=961.800 | max=1023.200 |

Component breakdown of total VRAM (weights + projector + KV cache + CUDA runtime) is only partially recorded; KV cache and CUDA runtime are null/not exposed in `model-smoke.json` and are marked not measured below.

## Batch 15 isolated inference profiling

GPU: NVIDIA GeForce RTX 3050 6GB Laptop GPU (6144 MiB, driver 620.85.02); CPU: 13th Gen Intel(R) Core(TM) i5-13450HX; RAM: 16040220 kB.

The benchmark uses labelled synthetic screenshots and validates proposals without dispatching actions. Startup is process-to-health with an unflushed OS file cache. Incomplete or over-budget trials have no comparable latency distribution.

| Profile | Status | Hits/attempted | Failure fraction | Unattempted | Startup ms | p50 ms | p95 ms | p99 ms | Peak VRAM MiB | Context peak |
|---|---|---|---|---|---|---|---|---|---|---|
| baseline | measured | 80/80 | 0.000 | 0 | 1209 | 1086 | 1528 | 2081 | 4414 | 1828 |
| cache-512 | measured | 80/80 | 0.000 | 0 | 984 | 1099 | 1538 | 2071 | 4414 | 1828 |
| kv-q8 | measured | 80/80 | 0.000 | 0 | 982 | 1152 | 1792 | 2260 | 3878 | 1828 |
| ubatch-256 | measured | 80/80 | 0.000 | 0 | 1020 | 1128 | 1666 | 2261 | 4410 | 1828 |
| context-4096 | measured | 80/80 | 0.000 | 0 | 986 | 1126 | 1642 | 2214 | 3932 | 1828 |
| flash-off | incomplete | 0/1 | 1.000 | 79 | 1097 | not measured | not measured | not measured | 5434 | not measured |
| offload-24 | measured | 80/80 | 0.000 | 0 | 1092 | 2776 | 3340 | 4306 | 3304 | 1828 |
| image-512 | measured | 70/80 | 0.000 | 0 | 1110 | 1136 | 1442 | 2038 | 4430 | 1668 |
| baseline-repeat | measured | 80/80 | 0.000 | 0 | 1129 | 1141 | 1674 | 2280 | 4508 | 1828 |

See [Batch 15 results](results/batch15/README.md) for warm repeats, prompt and generation timing, memory/accuracy trade-offs, GPU diagnostics and reproducibility. These model-only comparisons do not establish full-task non-inferiority.

## Model smoke test (pinned Jedi-3B-1080p)

- Measured `2026-12-18`; status `measured`.
- Model `jedi-3b-1080p`; repo `lmstudio-community/Jedi-3B-1080p-GGUF`; revision `f352f5f70feb6948a9be8830a24fa0d80912627f`; license `Apache-2.0`; runtime `v1.2.0@7b923e60af99239b876f33c192b736623ab573cf`; prompt convention `jedi-3b-1080p`.
- Weights `Jedi-3B-1080p-Q4_K_M.gguf` SHA-256 `22364c78ef8c7c943ff29cdaf43e1137c6d094a98d732cc0fb1c696237a332cc`; mmproj `mmproj-model-f16.gguf` SHA-256 `01484a01bca88c73a5a4244c31dcbae682dab6bd4c035422d45262874d49ae15`.
- Smoke reason/scope: Measured through constrained AgentService -> VLMClient -> local pinned Jedi llama-server UDS with verified local artifacts on RTX 3050 6GB; synthetic fixture browser screenshot only, no real desktop capture.
- Phase 2 recorded measurement scope: 2026-12-18 measurement at prior 1280 cap; same pinned weights/runtime, not rerun on 2026-12-19

- Smoke image: `~/skynet-vlm-bench/fixtures/browser.png` (1600x1000, bytes `40721`, sha256 `ca6d86aaaf5bc3ad49bc9296f43540eb7d9c683017cfb36ddaa09890a41b4291`); synthetic fixture screenshot, not real desktop capture.

| Smoke timing | Value |
|---|---|
| cold_latency_ms | 2630.513 |
| warm_latency_ms | 603.603 |
| cold_ttft_prompt_eval_ms | 1916.640 |
| warm_ttft_prompt_eval_ms | 14.330 |
| cold_decode_tokens_per_second | 72.280 |
| warm_decode_tokens_per_second | 73.310 |
| cold prompt eval time ms / tokens | 1916.640 / 1668 |
| cold eval time ms / tokens | 484.200 / 35 |
| cold total time ms / tokens | 2400.850 / 1703 |
| warm prompt eval time ms / tokens | 14.330 / 1 |
| warm eval time ms / tokens | 477.430 / 35 |
| warm total time ms / tokens | 491.750 / 36 |

| Memory high-water field | Value |
|---|---|
| weights (artifact size, MB) | 1840.5 |
| projector (artifact size, MB) | 1276.4 |
| kv_cache (MB) | not measured |
| cuda_runtime (MB) | not measured |
| total_peak_sampled (MiB) | 4011 |
| baseline_after_load (MiB) | 3941 |
| note | weights/projector are artifact sizes; total peak is nvidia-smi sampled GPU memory during constrained agent service calls; KV/CUDA breakdown not separately exposed by llama-server logs |

- Smoke errors: none recorded.

### Checks recorded in model-smoke.json

| Check | Command | Passed | Failed | Status |
|---|---|---|---|---|
| check_model_self_test | ./scripts/check-model --self-test | 6 | 0 | not measured |
| fetch_model_dry_run | ./scripts/fetch-model --dry-run | not measured | not measured | pass |
| fetch_voice_model_dry_run | ./scripts/fetch-voice-model --dry-run | not measured | not measured | pass |
| pytest_llama_client | uv run --frozen pytest agent/tests/test_llama_client.py -q | 84 | 0 | not measured |

### Network isolation checks recorded in model-smoke.json

- Environment: `{"manager": "user (unprivileged)", "systemd": "262 (262.2-1-arch)"}`; command: `./scripts/test-agent-unit-network --unit <unit>`.

| Unit artifact | Unit | Isolation mode | Sandbox host TCP | Sandbox proxy TCP | Sandbox interfaces | OK |
|---|---|---|---|---|---|---|
| agent_unit | config/skynet-agent-local.service | private-network | no | no | ["lo"] | yes |
| daemon_unit | config/skynetd.service | af-unix-only | no | no | ["enp3s0", "lo", "tailscale0", "wlp0s20f3"] | yes |
| llama_server_unit | config/llama-server.service | private-network | no | no | ["lo"] | yes |

## Phase 0 nested-fixture physical-loop benchmark

- Mode `bench-physical`; ok=`yes`; per_iteration_success=`200/200`; routine_image_files=`no`.
- Environment timestamp `2026-12-17T16:10:29.154432+00:00`; note: recorded inside the disposable nested Hyprland session
- Provenance: compositor `nested Hyprland (Aquamarine Wayland backend)`; input `SkyNet native zwlr_virtual_pointer_v1 + zwp_virtual_keyboard_v1`; loop `nested-compositor-fixture`; physical_display=`no`, physical_input_provenance=`no`.
- Provenance note: Measured inside the disposable nested Hyprland fixture session; not a physical display or physical-input run

| Field | Value |
|---|---|
| cpu_model | 13th Gen Intel(R) Core(TM) i5-13450HX |
| cpu_count | 16 |
| mem_total_kib | 16040772 |
| python | 3.14.10 |
| kernel | {"machine": "x86_64", "release": "7.3.9-1-cachyos-bore", "system": "Linux", "version": "#1 SMP PREEMPT_DYNAMIC Wed, 16 Dec 2026 10:04:29 +0000"} |
| git | {"dirty": true, "head": "091941bdaeb5d231e995eb23f79f47958c7a6d1d1945cb4cba16745abd200372"} |
| hyprland | {"branch": "v0.57.2", "buildAquamarine": "0.16.0", "buildHyprlang": "0.6.8", "commit": "11cbc6c577b84ffb1edf4df3fc5b6128c3ae6947", "tag": "v0.57.2", "version": "0.57.2"} |
| gpu | {"lspci": ["00:02.0 VGA compatible controller: Intel Corporation Raptor Lake-S UHD Graphics (rev 04)", "01:00.0 VGA compatible controller: NVIDIA Corporation GA107BM / GN20-P0-R-K2 [GeForce RTX 3050 6GB Laptop GPU] (rev a1)"], "nvidia_smi": "unavailable (rc=9)"} |
| monitors | [{"disabled": false, "height": 900, "name": "WAYLAND-1", "refreshRate": 60.0, "scale": 2, "transform": 0, "width": 1600, "x": 0, "y": 0}] |
| binaries | {"capture": {"path": "~/github/SkyNet/target/debug/skynet-capture", "profile": "debug", "sha256": "7bb35216c0b468c8ecaa9d9248ef1f9c06e629f0b4202d50429d5c19c8190d48"}, "fixture": {"path": "~/github/SkyNet/target/debug/fixture-gui", "profile": "debug", "sha256": "115a569da7f36afc85b011576dc6707fa8dbe1dcef2814402d6c1b05b3fb78c0"}, "input": {"path": "~/github/SkyNet/target/debug/skynet-input", "profile": "debug", "sha256": "acf99b4f4c669b58a4a0d6b4f457fccba67094061ada13923ef6cb4ff41ab0e7"}} |

### Loop summaries (nested fixture; debug binaries; no trimming)

| Metric | n | p50 ms | p95 ms | p99 ms | mean ms | min ms | max ms |
|---|---|---|---|---|---|---|---|
| Complete loop (capture + input/verify) | 200 | 39.569 | 56.140 | 60.618 | 40.907 | 21.972 | 62.597 |
| Click iterations | 100 | 36.692 | 58.724 | 61.867 | 39.960 | 21.972 | 62.597 |
| Type iterations | 100 | 40.883 | 52.080 | 53.351 | 41.855 | 22.773 | 55.003 |
| Capture step | 200 | 17.809 | 29.439 | 33.423 | 19.753 | 8.861 | 34.170 |
| Input step | 200 | 20.980 | 26.271 | 28.312 | 20.714 | 7.625 | 30.900 |
| Verify step | 200 | 0.155 | 0.242 | 1.315 | 0.184 | 0.069 | 1.444 |

- click_iterations=100, type_iterations=100, iterations=200, successes=200.

### Phase 0 gates (nested fixture)

| Field | Value |
|---|---|
| blocked_gates | [] |
| cpu_percent_of_one_core | 4.0305 |
| cpu_target_percent_of_one_core | 8.0 |
| cpu_under_8_percent | True |
| fresh_unchanged_checksum_stable | True |
| fresh_unchanged_deadline_met | True |
| fresh_unchanged_seq_advanced | True |
| loop_p95_ms | 56.1403 |
| loop_p95_target_ms | 250.0 |
| loop_p95_under_250ms | True |
| passed | True |
| sampling_deadline_misses | 0 |
| sampling_fps_at_most_12 | True |

### Unchanged-screen fresh checks and 12 fps sampling

| Fresh check field | Value |
|---|---|
| n | 5 |
| deadline_ms | 300 |
| all_deadline_met | yes |
| all_seq_advanced | yes |
| all_unchanged_checksum | yes |
| method | skynet-capture --fresh-check on an unchanged focused window; context switches from rusage deltas around each fresh-check process |
| elapsed_summary | {"n": 5, "p50_ms": 14.1697, "p95_ms": 15.0252, "p99_ms": 15.0252} |

| Sampling field | Value |
|---|---|
| mode | sample |
| fps_cap | 12 |
| sampling_rate_hz | 12 |
| actual_fps | 11.9999 |
| frames | 120 |
| nonblank_frames | 120 |
| unique_seqs | 120 |
| errors | 0 |
| deadline_misses | 0 |
| p50_ms | 22.075 |
| p95_ms | 27.950 |
| p99_ms | 29.353 |
| max_ms | 30.508 |
| cpu_percent_of_one_core | 4.0305 |
| cpu_sample_count | 199 |
| cpu_method | child /proc/<pid>/stat sampled at 12 Hz; percent uses wait4/getrusage(RUSAGE_CHILDREN) CPU seconds over wall seconds |
| voluntary_context_switches_per_second | 220.172 |
| involuntary_context_switches_per_second | 5.185 |
| voluntary_switches_per_frame | 18.400 |

Scope limitation: measured in the disposable nested Hyprland fixture with debug binaries and a dirty git tree; this is not a physical-display or physical-input measurement.

## Phase 1 isolation and lifecycle

### `results/phase1/agent-service.json`

| Field | Value |
|---|---|
| command | ./scripts/test-session --timeout 600 -- ./scripts/test-agent-service |
| environment.compositor | Hyprland 0.57.2 built from branch v0.57.2 at commit 11cbc6c577b84ffb1edf4df3fc5b6128c3ae6947 clean (VERSION: bump to 0.57.2). |
| environment.kernel | 7.3.9-1-cachyos-bore |
| environment.session | nested Hyprland in disposable bwrap session (scripts/test-session) |
| git.commit | a2a6a73 |
| git.note | run on an uncommitted tree whose diff is exactly commits 0efb393..a2a6a73 |
| measured | 2026-12-17 |
| summary.doctor_ok | True |
| summary.egress_control_reachable | True |
| summary.egress_isolated_namespace_blocked | True |
| summary.firefox_launch_latency_ms | 904.491 |
| summary.firefox_model_calls | 0 |
| summary.ok | True |
| summary.proxy_env_flagged_by_doctor | True |
| summary.stop_clears_overlay_and_blocks_followup | True |
| task | 9 |

Scope: disposable nested/fixture session; recorded approvals where present come from the independent test client, not physical input.

### `results/phase1/agent-unit-network.json`

| Field | Value |
|---|---|
| command | ./scripts/test-agent-unit-network |
| environment.manager | user (unprivileged) |
| environment.systemd | systemd 262 (262.2-1-arch) |
| measured | 2026-12-17 |
| mutation_without_private_network.host_tcp | True |
| mutation_without_private_network.interfaces | ["enp3s0", "lo", "tailscale0", "wlp0s20f3"] |
| mutation_without_private_network.unix | True |
| summary.control.host_tcp | True |
| summary.control.interfaces | ["enp3s0", "lo", "tailscale0", "wlp0s20f3"] |
| summary.control.unix | True |
| summary.ok | True |
| summary.sandboxed.host_tcp | False |
| summary.sandboxed.interfaces | ["lo"] |
| summary.sandboxed.unix | True |
| task | 9 |

Scope: disposable nested/fixture session; recorded approvals where present come from the independent test client, not physical input.

### `results/phase1/lifecycle.json`

| Field | Value |
|---|---|
| command | ./scripts/test-session --timeout 1500 -- ./scripts/test-lifecycle |
| environment.approval_provenance | independent-client injection, not physical input |
| environment.compositor | Hyprland 0.57.2 built from branch v0.57.2 at commit 11cbc6c577b84ffb1edf4df3fc5b6128c3ae6947 clean (VERSION: bump to 0.57.2). |
| environment.kernel | 7.3.9-1-cachyos-bore |
| environment.rustc | rustc 1.100.1 (20ddd0171 2026-11-25) |
| environment.session | nested Hyprland in disposable bwrap session (scripts/test-session) |
| environment.systemd | systemd 262 (262.2-1-arch) |
| git.commit | a21329379049485271296317095ee88a1f571037a35607779c05447fac1f4621 |
| git.dirty | False |
| measured | 2026-12-17 |
| summary.agent_audit_replay | True |
| summary.daemon_click_delivery | True |
| summary.fd_cycles | 100 |
| summary.fd_growth | -1 |
| summary.forced_kill_in_doubt | True |
| summary.forced_kill_trials | 50 |
| summary.ok | True |
| summary.restart_budget_preserved | True |
| summary.routine_image_files | False |
| summary.sigterm_clean_exit | True |
| summary.sigterm_held_input_release | True |
| summary.state_home_resolution | True |
| summary.systemd_analyze | True |
| summary.watchdog_recovery_s | 0.098 |
| systemd_analyze_security_offline | Overall exposure level for skynetd.service: 2.9 OK 🙂 |
| task | 8 |

Scope: disposable nested/fixture session; recorded approvals where present come from the independent test client, not physical input.

## Commands and local verification

Regeneration command:

```bash
uv run --frozen python -m skynet_agent.eval.report --results results --out RESULTS.md
```

Targeted evaluation tests:

```bash
uv run --frozen pytest agent/tests/eval/test_metrics.py agent/tests/eval/test_stats.py agent/tests/eval/test_report.py -q
```

### Commands recorded in phase1 / model-smoke

| Source | Command |
|---|---|
| results/phase1/agent-service.json | ./scripts/test-session --timeout 600 -- ./scripts/test-agent-service |
| results/phase1/agent-unit-network.json | ./scripts/test-agent-unit-network |
| results/phase1/lifecycle.json | ./scripts/test-session --timeout 1500 -- ./scripts/test-lifecycle |
| model-smoke.json checks.check_model_self_test | ./scripts/check-model --self-test |
| model-smoke.json checks.fetch_model_dry_run | ./scripts/fetch-model --dry-run |
| model-smoke.json checks.fetch_voice_model_dry_run | ./scripts/fetch-voice-model --dry-run |
| model-smoke.json checks.pytest_llama_client | uv run --frozen pytest agent/tests/test_llama_client.py -q |
| model-smoke.json isolation | ./scripts/test-agent-unit-network --unit <unit> |
| phase0 (documented in scripts/bench-physical; not embedded in JSON) | ./scripts/bench-physical |

### Local verification commands recorded in phase2-task11.json

| Command | Status | Detail (truncated) |
|---|---|---|
| ./scripts/check | pass | uv lock --check, cargo fmt/build/clippy/test (189 Rust tests passed, 2 ignored), ruff check/format (61 files), mypy (25 files), pytest (313 passed) |
| ./scripts/check-contracts | pass | cargo fmt and protocol/daemon/overlay tests (189 passed, 2 ignored), ruff check/format (61 files), mypy (25 files), pytest tests/contract (25 passed) |
| ./scripts/bench-models --self-test | pass | 5 passed, 0 failed |
| ./scripts/label-grounding --self-test | pass | 3 passed, 0 failed |
| ./scripts/check-model --self-test | pass | 6 passed, 0 failed |
| ./scripts/fetch-model --dry-run | pass | pinned Jedi manifest/URLs/sizes printed without network |
| ./scripts/fetch-voice-model --dry-run | pass | pinned voice manifest/URLs/sizes printed without network |
| ./scripts/test-agent-unit-network --unit config/llama-server.service | pass | ok=true, private_network=true, host/proxy TCP blocked inside namespace, shared Unix socket reachable |
| ./scripts/test-session --timeout 180 -- ./scripts/test-native | pass | 8 fixture scenarios passed (including browser) |
| ./scripts/test-session --timeout 600 -- ./scripts/test-agent-service | pass | ok=true, doctor_ok=true, firefox_model_calls=0, stop_clears_overlay_and_blocks_followup=true |
| ./scripts/bench-models --grounding --consent --labels ~/skynet-grounding-100/labels.json --images-dir ~/skynet-grounding-100 --model-socket ~/github/SkyNet/.skynet-test-llama.sock --image-max-tokens {512,640,704,768,1280} --out results/grounding-jedi-firefox100-t<cap>.json | measured | 2026-12-19 five full 300-call ablation runs on 100 local generated Firefox pages; 704 selected (historical canonical: full 195/200=0.975, crop 92/100=0.92, p50=1446.045 ms, p95=1478.034 ms, invalid 13, peak VRAM 3837 MiB); per-cap reports results/grounding-jedi-firefox100-t{512,640,704,768,1280}.json. |
| scripts/test-session T06-T10 (5 isolated runs each) with AT-SPI enabled at 704 --target-window | measured_miss | 2026-12-22 AT-SPI-on suite: 19/25 (T06 5/5, T07 0/5, T08 5/5, T09 4/5, T10 5/5); overall 25-run p50=2850.359 ms p95=5903.435 ms (T06 1113-1328, T07 2804-2926, T08 1089-1993, T09 885-5903, T10 5378-9138 ms); T07 Jedi grounding limitation, T09 run 2 residual stale_target; peak 4707 MiB; evidence results/phase2-task11-runs.json. |
| live pinned-server GBNF validation (Jedi propose/propose_plan + Qwen 6 action prompts + malformed grammar) | pass | Jedi valid <tool_call> proposals within 120 tokens; Qwen 6/6 compact JSON within 120 tokens parsed as ActionProposal; malformed grammar rejected HTTP 400 |
| ./scripts/bench-models --grounding --consent --labels ~/skynet-grounding-100/labels.json --images-dir ~/skynet-grounding-100 --model-socket ~/github/SkyNet/.skynet-test-model/llama.sock --out results/grounding-jedi-firefox100.json | measured | 2026-12-22 clean single 300-call grounding rerun on 100 local generated Firefox pages at image_max_tokens=704 after 2026-12-21 prompt/GBNF cleanup (full 200/200=1.0, crop 100/100=1.0, p50=1356.191 ms, p95=1399.882 ms, invalid 0, peak VRAM 3982 MiB); evidence results/grounding-jedi-firefox100.json. |
| cargo test -p skynetd --test atspi --locked; cargo test -p skynetd --lib server --locked; uv run --frozen pytest agent/tests -q | pass | AT-SPI reliability: 15 passed, 2 ignored (live multi-monitor/negative-origin + fixture-gui --scroll-offset test passed inside scripts/test-session); server tests 3 passed; agent suite 281 passed (P0/P1/P2-B/P3 regressions included). |
| scripts/test-session --timeout 180 -- /usr/bin/python3 .skynet-test-run/hidpi_probe.py --scale {1.25,1.5} (temporary probe script removed after run) | pass | Live projection checks matched at both scales: 1.25 logical 1494x822 pixels 1868x1028, 34 nodes, 401 chars; 1.5 logical 1238x678 pixels 1857x1017, 34 nodes, 402 chars; Compose/Subject/Body centers matched projection formula. |
| 200-action click-loop benchmark over T06 Compose clicks (five fresh 40-action sessions + one fresh single-action replacement) | measured_miss | 200 successful injected clicks / 201 attempts (one non-dispatching stale_target); complete frame->injected click p50=981.765 ms p95=1741.370 ms p99=1869.181 ms; model-only p50=600.878 ms p95=1360.161 ms; dispatch->result p50=3 ms p95=17 ms; misses p50<250 ms / p95<450 ms targets; evidence results/click-loop-jedi-200.json. |
| 30-minute 1 Hz nvidia-smi VRAM soak | measured_met | 1737 samples over 1800 s; high-water 4707 MiB (4.597 GiB) below 5.5 GB target; steady 3982 MiB after initial peak; evidence results/vram-soak-30min.json. |
| osv-scanner scan of Cargo.lock and uv.lock | measured | osv-scanner 2.7.1: 152 Cargo.lock + 29 uv.lock packages, exit 1, 4 advisories, 0 auto-fixed (GHSA-rr9w-vmjp-9cg9 Pillow 13.0.0; RUSTSEC-2026-0371 zbus_names 4.3.5; RUSTSEC-2026-0370 zvariant 5.15.1; RUSTSEC-2026-0372 zvariant_derive 5.15.1); findings in results/dependency-scan.md; zbus 6 migration follow-up. |

## Requested dimensions: measured vs not measured

| Dimension | Status | Evidence / note |
|---|---|---|
| Model-only latency | measured | `click-loop-jedi-200.json` summary.model_only_ms; grounding `latency_ms` (model decision only); `model-smoke.json` cold/warm client latency. |
| Full click-loop latency | measured (nested fixture): full click-loop and model-only latencies in `results/click-loop-jedi-200.json` | `click-loop-jedi-200.json`; recorded gate status `measured_miss`. Includes capture, model, validation, policy/confirmation, injection. |
| Structured share | not measured/unavailable | No committed JSON counter for the structured-router action share. |
| Wrong-target rate | not measured/unavailable | Committed grounding accuracy is synthetic-screen localization accuracy, not an action wrong-target rate. |
| Silent divergence | not measured/unavailable | No committed JSON metric. |
| Retries | See local fixture evaluation | Attempted trial counters only. Missing counters are unavailable. |
| False refusals | not measured/unavailable | No committed JSON metric. |
| Preemption | not measured/unavailable | Span name `preempt` exists in instrumentation only; no committed preemption samples. |
| CPU at 12 fps | measured (nested fixture): 4.0305% of one core at 12 fps sampling | `phase0/bench-physical.json` unchanged_screen.sampling. |
| Battery | not measured/unavailable | No battery drain benchmark is committed. |
| Unchanged-screen fresh-frame completion | measured (nested fixture): fresh checks n=5, all_deadline_met=yes, all_seq_advanced=yes, all_unchanged_checksum=yes; sampling frames=120, errors=0, unique_seqs=120, actual_fps=11.9999 | `phase0/bench-physical.json` unchanged_screen. |
| Total VRAM: weights + projector + KV + CUDA | total VRAM high-water measured in `results/vram-soak-30min.json` and `results/vram-soak-gui-owl-1.5-4b-30m.json`; weights/projector artifact sizes in `results/model-smoke.json`; Batch 15 samples total VRAM and logs KV/model/compute buffers; CUDA-runtime overhead not isolated | `model-smoke.json` memory_high_water_mb: weights=1840.5 MB, projector=1276.4 MB, breakdown: kv_cache=not measured, cuda_runtime=not measured. |
| 100-screen consented personal-app grounding | not present / not measured | Committed grounding is 100 locally generated Firefox kiosk pages; dataset caveat: real Firefox kiosk screenshots of locally generated pages, not 100 consented personal-app screens; dataset outside git |
| Overlay / stop latency | not measured/unavailable | No overlay or stop latency fields in committed JSON; phase1 behavior flag stop_clears_overlay_and_blocks_followup=yes. |
| Full 20-task T01-T20 suite | See local fixture evaluation | Historical Phase 2 runs cover T06-T10 only. |
| Warm/cold state | measured in model-smoke and Batch 15 | `model-smoke.json` reports cold and warm latency separately. Batch 15 measures process startup and adjacent warm requests; disk-cold startup is unmeasured. |

### Scope and interpretation limitations

- Phase 0 and Phase 2 measurements ran in disposable nested Hyprland fixtures, not on a physical display; Phase 0 explicitly records `physical_display=false` and `physical_input_provenance=false`, and Phase 0 used debug binaries on a dirty tree.
- Grounding is on 100 locally generated Firefox kiosk pages; the 100 consented personal-app screen dataset required by MODEL.md is not present in committed results.
- Grounding latency is model-decision-only and must not be presented as full click-loop latency; the separate 200-click complete loop in `click-loop-jedi-200.json` is the end-to-end measurement.
- The Qwen3-VL-4B fallback comparison was measured historically before the compact GBNF rework and was not rerun; it is a directional decision input, not a current-model equivalence claim.
- Phase 2 Task 11 remains recorded status `miss`; failed tasks/runs and missed latency targets are reported above and are not silently dropped.
- No direct Skydive benchmark is present in committed results, so this report makes no "better than Skydive overall" claim.
- `results/dependency-scan.md` records dependency advisories; it is not an agent performance measurement and is listed in the input manifest.
