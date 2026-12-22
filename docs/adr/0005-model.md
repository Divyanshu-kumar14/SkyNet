# ADR-0005: Local VLM Selection and Phase 2 Miss Record

- **Status:** Accepted (Phase 2 recorded as honest **miss**; baseline retained)
- **Date:** 2026-12-22
- **Hardware:** NVIDIA GeForce RTX 3050 6GB Laptop GPU (`6144 MiB`)

## Context

`IMPLEMENTATION.md` Phase 2 (Tasks 10–11) requires:
- One local VLM through isolated `llama-server` (`image_max_tokens: 704` pinned in `config/models.lock`).
- Aggregate grounding accuracy `>= 80%` full-screen and `>= 92%` crop-only on **100 consented personal-app screens**.
- Visual task suite T06–T10 `>= 3/5` per task without human recovery.
- Model decision `p50 < 1500 ms`.
- Complete click-loop latency `p50 < 250 ms` / `p95 < 450 ms` if achievable.
- 30-minute VRAM high-water `< 5.5 GB`.

## Measured Evidence

| Gate | Target | Measured (`jedi-3b-1080p`, cap `704`) | Outcome |
|---|---|---|---|
| Model decision latency | `p50 < 1500 ms` | `p50 = 1356.191 ms`, `p95 = 1399.882 ms`, `0/300` invalid (`results/grounding-jedi-firefox100.json`) | **Met** |
| 30-min VRAM soak | `< 5.5 GB` | High-water `4707 MiB` (`4.597 GiB`), steady `3982 MiB` (`1737` samples / `1800 s`, `results/vram-soak-30min.json`) | **Met** |
| Grounding accuracy | `>= 0.80` full, `>= 0.92` crop | `200/200` (`1.000`) full, `100/100` (`1.000`) crop on local generated Firefox kiosk pages | **Met w/ caveat** (not 100 consented personal-app screens) |
| T06–T10 suite (2026-12-22) | `>= 3/5` every task | T06 `5/5`, **T07 `0/5`**, T08 `5/5`, T09 `4/5` (`5/5` on live rerun after `963d9f9`), T10 `5/5` | **Miss** (T07 `0/5`) |
| Complete click-loop latency | `p50 < 250 ms` / `p95 < 450 ms` | `p50 = 981.765 ms`, `p95 = 1741.370 ms`, `p99 = 1869.181 ms` (`model_only p50 = 600.878 ms`, executor `p50 = 3 ms`, `results/click-loop-jedi-200.json`) | **Miss** |

### Fallback Comparison (`qwen3-vl-4b-instruct`, 2026-12-18 pre-GBNF)

Under `IMPLEMENTATION.md` / `MODEL.md` non-inferiority rules (`alternative - baseline`):
- Grounding: `149/200` (`0.745`) full-screen, `59/100` (`0.590`) crop-only, `p50 = 3349.251 ms`, `10` invalid.
- Tasks: `4/25` (`16.0%`), `-24.0 pp` success (1-sided 95% lower `-32.00 pp` vs `> -5 pp`), `+60.71%` relative p95 latency (1-sided 95% upper `+99.13%` vs `< +10%`).
- Peak VRAM: `4845 MiB`.
- Verdict: inferior on both accuracy and latency; retain `jedi-3b-1080p` baseline.

### T07 `0/5` Root-Cause Confirmation (2026-12-22 live rerun)

After confirming AT-SPI `LabelledBy` already resolves `To`, `Subject`, `Body`, and `Slider:`, adding spatial coordinates (`x`, `y`, `dx`, `dy`) to `_history_entry` in `agent/skynet_agent/loop.py`, and making `fixture-gui` visibly update its heading to `"SkyNet fixture: browser (compose open)"` on `Compose` click:
- **T09 (`t09-scroll`):** improved from `4/5` → **`5/5`** (`model_calls=1`, `executed_actions=6`, `scroll_offset=166.0`, `selected="item-7"`, `3337–4227 ms`, zero `stale_target` errors).
- **T07 (`t07-draft`):** remained **`0/5`** (`model_calls=3–5`, `executed_actions=3–6`, `3932–9153 ms`). Jedi repeatedly clicked `Compose` 3–6 times in a row despite visible state change, action coordinates in history, and labeled AT-SPI nodes.

Therefore T07 `0/5` is a real **`jedi-3b-1080p` multi-step planning/state-tracking limitation**, not a harness, AT-SPI, or missing-diff bug.

### Post-GBNF `qwen3-vl-4b-instruct` T07 Rerun (2026-12-22)

Running `qwen3-vl-4b-instruct` post-GBNF with AT-SPI on, visible `compose open`, and history coords (`scripts/test-session`, `HEADLESS-1`, `1920x1080@60` scale `1.25`):
- **T07 (`t07-draft`):** **`0/5`** (`model_calls=6`, `executed_actions=4`, `20.2–22.3 s/run`).
- Behavior was **far better than Jedi's loop** on 5/5 runs: clicked `Compose` once → clicked `Subject` → typed `"Quarterly update"` → then typed `"All systems nominal."` into the still-focused `Subject` field without clicking `Body` first, and ended on `stale_target: observation target/sequence changed before execution` (caret blink during slow ~3.5 s/call Qwen inference advances `observation_seq`).
- Conclusion: neither `jedi-3b-1080p` nor `qwen3-vl-4b-instruct` passes T07 alone at 6 GB VRAM without either a stronger/planner-tier model (e.g. a split planner + Jedi grounder) or explicit field-switch prompting/handling. Retain `jedi-3b-1080p` as the fast baseline until a stronger local/opt-in planner is benchmarked.

### E0 / E1 Live Qwen3-VL-4B T07 Results (`b72b55a`, 2026-12-22)

After moving Qwen to `[image_url, text]` + `cache_prompt: true`, adding focus-before-type rules, interpolating `max_actions`, and adding E0 stage timers + `caret_reject` logging:
- **Latency:** dropped **`20.2–22.3 s/run` → `6.38–8.53 s/run`** (`model_ms = 1558–1689 ms`, **`reval_ms = 43–83 ms`**, zero `stale_target` errors across 5/5 runs!).
- **T07 result:** still **`0/5`** (`Compose → Compose → Compose`, `model_calls=3`, `executed_actions=3`). Note: the `601 ms` Jedi click-loop baseline in `results/click-loop-jedi-200.json` was also identified as a static-image KV-cache artifact (`1360–1441 ms` on changing frames).
- **Implication:** E0 proved `reval_ms` is only `43–83 ms` of the `374 ms` non-model window (the rest is post-reval audit/confirmation spawn/polling/fsync). Fixing T07 requires **E2** (`filled: 0|1` AT-SPI state, no raw values) or **E4** (`GUI-Owl-1.5-2B/4B-Instruct`) / **E5** (subgoal planner split).

### E2 Live Qwen3-VL-4B T07 Results (`59e64dc` + confirm lock-drop revert, 2026-12-22)

Implemented sanitized AT-SPI `filled: Option<bool>` (from `org.a11y.atspi.Text.CharacterCount > 0`, never raw text, always `None` for sensitive roles and omitted from `for_cloud`/`for_audit`), persistent session/a11y D-Bus connections in `ZbusAtspiClient`, `_wait_confirmation` poll `50 ms → 5 ms`, and skipping the redundant 3rd `probe()` when `initial_context` seq matches `fresh_observation`.
- **Critical safety bug caught live (`59e64dc`):** Releasing `ServerState` mutex around `spawn_confirmation` allowed continuous background capture to advance `observation_seq` during the subprocess handshake, causing `confirmation_approved_not_executed: target_or_observation_changed` across **5/5 runs** (`model_ms=1398–2920 ms`, `latency_ms=1569–4392 ms`). Reverted `server.rs` and `confirmation.rs` lock-drop immediately; note this exposes a real production design flaw — exact `observation_seq` equality during confirmation invalidates any non-instant human confirmation while capture is active.
- **Post-revert live Qwen3-VL-4B T07×5:**
  - **`reval_ms`:** dropped `43.5–83.5 ms` → **`22.3–60.1 ms`** (~45% faster).
  - **Run latency:** `5695.0–9821.7 ms` (3-call runs: **`5695.0–6588.8 ms`**, down from `6384.6–8533.5 ms` in E1 and `20233.9–22314.3 ms` pre-E1). `model_ms = 1536.3–1590.1 ms`.
  - **T07 result:** still **`0/5`** (`click:Compose` 3–4×; `Subject=''`, `Body=''`). Zero `stale_target` and zero `target_or_observation_changed` after reverting the lock-drop.
- **Implication:** Prompting, KV cache, `filled=0|1`, and revalidation speedups do not fix `qwen3-vl-4b-instruct` T07 fixation. Remaining high-leverage checks: (a) test `jedi-3b-1080p` on E2 and isolate `[text, image_url]` vs `[image_url, text]` on Qwen, (b) verify live `filled` projection from GTK4 `Entry`/`TextView`, (c) run **E4** (`GUI-Owl-1.5-2B/4B-Instruct`) or **E5** (GPU grounder + CPU-only planner).

### E2 Follow-up: Jedi-3B Live, AT-SPI `filled` Proof, Qwen Order Isolation & Confirm Race Fix (2026-12-22)

1. **Live GTK4 AT-SPI `filled` verified:** On `fixture-gui --scenario browser`, `org.a11y.atspi.Text` is exposed with `role='text'`: `To` reports `CharacterCount=21` (`filled=1`), `Subject` and `Body` report `CharacterCount=0` (`filled=0`).
2. **Live E2 `jedi-3b-1080p` T07×5:** **`0/5`** (`click:Compose` 3–4×; `model_ms=649.4–681.4 ms`, `reval_ms=21.5–48.6 ms`, `latency_ms=3396.8–5613.1 ms`).
3. **Qwen3-VL-4B `[text, image_url]` vs `[image_url, text]` isolation (T07×5):** **`0/5`** (`click:Compose` ×4; `model_ms=2325.8–2791.7 ms`, `reval_ms=23.3–43.6 ms`, `latency_ms=9674.8–12380.1 ms`). Strictly slower than `[image_url, text]` (`1536–1590 ms`, `5.7–9.8 s`) with no accuracy gain; retained `[image_url, text]`.
4. **Confirmation lock-drop race fixed properly:** Re-applied the `59e64dc` lock-free `spawn_confirmation` handshake with both missing guards: `DaemonHandle::injection_suspended()` now includes `state.confirmation_starting`, and `publish_live_frame`/`publish_live_sealed_frame` reject under the lock with `CAPTURE_SUSPENDED_MSG` (ignored cleanly by `service.rs` without clearing the capture target). Covered by `confirmation_launch_suspends_live_capture_and_preserves_approval` (`confirmation`: `15 passed`).
5. **Next blocker:** E0–E2 exhaust prompting, KV cache, sanitized AT-SPI `filled`, revalidation speed, and confirm-launch locking. Both `jedi-3b-1080p` and `qwen3-vl-4b-instruct` remain **`0/5` on T07**; next step is **E4** (`GUI-Owl-1.5-2B/4B-Instruct` license + SHA-256 + paired eval) or **E5** (GPU grounder + CPU-only `Qwen3-1.7B` micro-planner).
6. **Task-mode `in_progress` history fix (2026-12-22):** Found and fixed `loop.py` emitting `"verification": "mismatch"` into model history on intermediate task steps even when pixels changed (e.g., after `click:Compose`). Live rerun still stayed **`0/5`** on both `jedi-3b-1080p` (`model_ms=651.4–681.3 ms`, `reval_ms=23.3–43.6 ms`, `click:Compose` 3–4×) and `qwen3-vl-4b-instruct` (`model_ms=1572.4–1684.8 ms`, `reval_ms=23.5–34.8 ms`, `click:Compose` 3–4×). A synthetic Compose-open diagnostic proved `qwen3-vl-4b-instruct` with the exact `VLMClient` GBNF request *does* advance to `type "Quarterly update"` on a clean drawn form, pointing to real `fixture-gui` visual ambiguity + small-model multi-step weakness rather than GBNF/KV corruption. Added `gui-owl-1.5` (`1000x1000` normalized `<tool_call>`) convention in `base.py`/`llama.py` for **E4** evaluation (`GUI-Owl-1.5-2B-Instruct`: `1.44 GiB` static `Q4_K_M` + `mmproj-Q8_0`, MIT card metadata, `43.5%` OSWorld-Verified).

### E4 Live `GUI-Owl-1.5-2B-Instruct` Results & Harness Root Causes (2026-12-22)

1. **Two real harness bugs found via wire-proxy trace (`proxy_dbg.log`):**
   - **History coordinate mismatch:** AT-SPI hints and `<tool_call>` outputs use `1000x1000` (or resized pixel) coordinates, while `model_history` echoed normalized `0..1` (`[0.036, 0.066]`) plus 37-char UUID noise. Fixed `_compact_history_for_model` in `llama.py` to drop `id`/`target_seq` and emit `"coordinate": [px_x, px_y]` in the model's own grid.
   - **Missing status labels in AT-SPI hints:** `is_bounds_role` in `atspi.rs` omitted `"label"`/`"heading"`, so `project_atspi_for_model` dropped `"SkyNet fixture: browser (compose open)"`. Added `"label"`/`"heading"` bounds.
2. **Native `Action:` line unlocked multi-step `t07-draft` (`0/5` → `4/5`!):**
   - Without its native `Action:` line, `GUI-Owl-1.5-2B-Instruct` clicked `Compose` ×3 (`0/5`, `459–490 ms/call`).
   - Adding bounded GBNF `Action: [^\r\n]{1,120}\n` + per-target `Action:` history (`allow_action_line=True` for `gui-owl-1.5` only) jumped `t07-draft` to **`4/5` PASS** (`7.0–7.8 s/run`, `model_ms=709–984 ms`, **`2692 MiB / 6144 MiB` VRAM — `3.1 GiB` free**). Run 2 clicked `Send` (auto-approved by test actor).
3. **Full live regression suite (`Q4_K_M` + `mmproj-Q8_0`, `image_max_tokens=704`):**
   - **`t06-compose`:** **`5/5`** (`959–1502 ms`, `1` call)
   - **`t07-draft`:** **`4/5`** (`7002–7849 ms` passing runs, `6` calls) — **major breakthrough vs `0/5` on Jedi-3B and Qwen3-VL-4B**
   - **`t08-send-confirm`:** **`5/5` state** (`sent=true`, `actions=["click:Send"]`, `978–2102 ms`; checker script invocation passed `--journal-dir` instead of `--audit`, so rerun checker flag cleanly before promoting)
   - **`t09-scroll`:** **`0/5`** (`step budget exhausted`, `calls=4–5`, `exec=9–10`, `6.4–8.4 s`) — *regression vs Jedi-3B `5/5`* (though a single trace run passed `scroll -2` → `click item-7`, `selected=item-7`).
   - **`t10-drag`:** **`0/5`** (`slider=50`; trace showed `mouse_move [516, 478]` → `left_click_drag [516, 478]`, 0-px drag onto AT-SPI slider center).
4. **Status:** Do **not** swap `default_model` in `config/models.lock` yet (`t09`/`t10` regressed to `0/5`, and raw `LICENSE` 404 on `mPLUG/GUI-Owl-1.5-2B-Instruct` needs verification). Next candidate: test **E4b `GUI-Owl-1.5-4B-Instruct`** (`2.75 GiB` static, `48.2%` OSWorld-Verified) or check `slider` bounds projection + `t09` scroll batching.
5. **Follow-up checks (2026-12-22):**
   - **`jedi-3b-1080p` + `39cb150` fixes on `t07-draft`×5:** Stopped looping `Compose` (clicked `Compose` once on 5/5 runs, `calls=4–12`, `exec=2–10`) but still scored **`0/5`** (`stale_target` on 3/5, `Subject=''`).
   - **Added generic slider track span `x=x1-x2` in `context.py`/`prompts.py`** (`sld|Slider:|516|478|x=40-992`) and fixed `t08` checker `--audit` flag.
   - **`GUI-Owl-1.5-2B-Instruct` rerun:** **`t08-send-confirm` = `5/5` PASS** (`984–1732 ms`, `1` call, journal verified!); **`t09-scroll` = `0/5`** (trace showed `item-7` visible at `[500, 164]` while the 2B model verbatim echoed its previous `Action: Scroll down...` line 4×); **`t10-drag` = `0/5`** (`slider=50`; trace showed 2B echoed `Action: Move the mouse to the slider track area...` and dragged `516 → 516` even with `x=40-992`).
   - **Confirmed `GUI-Owl-1.5-2B-Instruct` verified total: `14/25`** (`t06: 5/5`, `t07: 4/5`, `t08: 5/5`, `t09: 0/5`, `t10: 0/5`). Downloading **`GUI-Owl-1.5-4B-Instruct`** (`2.75 GiB` static `Q4_K_M` + `mmproj-Q8_0`, `48.2%` OSWorld-Verified) for **E4b**.

### E4b Live `GUI-Owl-1.5-4B-Instruct` Results & `drag-prefix` GBNF Bug (2026-12-22)

1. **Runtime & VRAM:** `GUI-Owl-1.5-4B-Instruct` (`Q4_K_M` + `mmproj-Q8_0`, `ctx=8192`, `image_max_tokens=704`) loaded in **`4326 MiB / 6144 MiB`** (`1500 MiB` free), SHA-256 verified against `mradermacher/GUI-Owl-1.5-4B-Instruct-GGUF@f77e8a457158e773d9f3135ff0cac5811878d3b7`.
2. **Real GBNF bug found & fixed (`gbnf.py`, `llama.py`):**
   - `drag-prefix` in `jedi_tool_call_grammar` was missing the `,` separator before `"coordinate"`, causing any `left_click_drag` with `start_coordinate` to emit invalid JSON (`Expecting ',' delimiter: char 98`).
   - Also added `require_drag_start=True` when no prior pointer exists in `plan_mode`, fixing `4/5` `t10-drag` failures (`left_click_drag requires start_coordinate or prior pointer position`).
3. **Full 25-run live suite (`e4b_gui_owl_4b_suite.log` + `e4b_t10_drag_fix3.log`):**
   - **`t06-compose`:** **`5/5`** (`1580–2715 ms`, `1` call, `model_ms=1151–2310 ms`)
   - **`t07-draft`:** **`4/5`** (`8545–9842 ms`, `5` calls, `model_ms=1363–1773 ms`; run 3 typed `Subject='Quarterly update'` then hit `stale_target`)
   - **`t08-send-confirm`:** **`5/5`** (`1450–2123 ms`, `1` call, `--audit journal.jsonl` verified)
   - **`t09-scroll`:** **`5/5`** (`4862–8335 ms`, `2–3` calls, `selected='item-7'`)
   - **`t10-drag`:** **`0/5`** (after GBNF fix, all 5/5 runs dragged smoothly to `slider=62` on step 1 then drifted `62 → 61 → 60 → 59 → 58`; trace showed `[500, 478] → [625, 478]`, missing `70 ± 3` by `~8%`)
   - **Verified total: `19/25` (`76%`, and `19/20 = 95%` on `t06–t09`).**
4. **Honest next decision:** `GUI-Owl-1.5-4B-Instruct` dominates `jedi-3b-1080p` (`0/5` on `t07`), `qwen3-vl-4b-instruct` (`0/5` on `t07`), and `GUI-Owl-1.5-2B-Instruct` (`14/25`, `0/5` on `t09`). Before swapping `default_model` in `config/models.lock`: (a) verify raw `LICENSE` file text (HF API reports `mit`, raw `LICENSE` returned 404 on 2B repo), (b) run `t10-drag` comparison + grounding 100-screenshot check (confirm `mmproj-Q8_0` doesn't regress grounding below `0.80/0.92`), and (c) run 30-min VRAM soak at `4326 MiB`.

### E4b License & 100-Screenshot Grounding Verification (`results/grounding-gui-owl-1.5-4b-firefox100-t704.json`, 2026-12-22)

1. **License verified:** `mPLUG/GUI-Owl-1.5-4B-Instruct` HF metadata lists `license: mit` (`tags: ['license:mit']`); official upstream repo `X-PLUG/MobileAgent` (`raw/main/LICENSE`) is **MIT License (`Copyright (c) 2022 mPLUG`)** (Qwen3-VL base is Apache-2.0). Raw `LICENSE` path inside the HF model repo itself returned 404.
2. **Grounding benchmark (`~/skynet-grounding-100`, `image_max_tokens=704`, `mmproj-Q8_0`):**
   - **Full screen (200):** **`200/200` (`100.0%`, `720p`: `100/100`, `1024p`: `100/100`)** vs Jedi-3B `195/200` (`97.5%`).
   - **Crop only (100):** **`98/100` (`98.0%`, threshold `>= 0.92`)** vs Jedi-3B `92/100` (`92.0%`).
   - **Categories:** `icon` `75/75` (`100%`), `small` `75/75` (`100%`), `text` `75/75` (`100%`), `menu` `73/75` (`97.3%`).
   - **Invalid predictions:** **`0/300` (`0.0%`)** vs Jedi-3B `13/300` (`4.3%`).
   - **Latency:** `p50=1574.937 ms`, `p95=1840.876 ms` (`+129 ms` p50 vs Jedi-3B `1446.045 ms` / `1478.034 ms`).
3. **Readiness status:** `GUI-Owl-1.5-4B-Instruct` clears license, VRAM (`4326–4420 MiB / 6144 MiB`, `1406–1500 MiB` free), grounding (`298/300`, `0` invalid), `t06–t09` (`19/20`, `t07: 4/5` vs Jedi `0/5`), and **30-min VRAM soak (`results/vram-soak-gui-owl-1.5-4b-30m.json`: `PASS`, `120` samples / `60` inferences over `1800.0 s`, `0` errors, `4326 → 4410 MiB`, `43–48°C`, `infer_p50=950.3 ms`, `infer_max=1023.2 ms`)**. **Pinned into `config/models.lock` as an opt-in entry while keeping `default_model: jedi-3b-1080p`** pending: (a) explicit `t10-drag` decision (`slider=62` vs `70 ± 3`), and (b) 100 consented personal-app screenshots (current grounding dataset is synthetic Firefox pages).

## Decision

1. **Promote `gui-owl-1.5-4b-instruct` (`Q4_K_M` + `mmproj-Q8_0`, `image_max_tokens: 704`)** as the default local VLM in `config/models.lock` and `config/llama-server.service` (retaining `jedi-3b-1080p` and `qwen3-vl-4b-instruct` as pinned entries). Basis: MIT license (`X-PLUG/MobileAgent LICENSE`), `298/300` grounding (`0` invalid vs Jedi `13`), `19/20` on `t06–t09` (`t07: 4/5` vs Jedi `0/5`), and passing 30-min VRAM soak (`4326 → 4410 MiB`, `0` errors). Known remaining gap: `t10-drag` (`slider=62` vs `70 ± 3`).
2. **Keep `results/phase2-task11.json` as `status: "miss"`** — do not relax thresholds, fake T07 with fixture hacks, or count synthetic Firefox pages as consented personal-app screens.
3. **Accept physically measured latency limits for this hardware tier:** a 3B Q4_K_M VLM averaging `600.878 ms` model-only inference on an RTX 3050 6GB cannot satisfy a `< 250 ms` complete click-loop target; fast actions must rely on structured routing (zero model calls) or a future smaller/faster model or dual-tier planner/grounder.
4. **Future exit criteria to move Phase 2 from `miss` to `pass`:**
   - Either test a post-GBNF alternative / planner+grounder split that clears T07 `>= 3/5` without regressing T06/T08/T09/T10, and
   - Score 100 consented personal-app screenshots, and
   - Re-evaluate whether the `< 250/450 ms` target applies strictly to structured/physical loops vs VLM-in-the-loop actions.
