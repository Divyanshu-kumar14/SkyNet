# SkyNet Phase 2.3 — Continuous Listening

## Prerequisites

The Phase 2.2 control, scheduler, model-admission, and CLI checks passed **184/184** on the baseline checkout. Phase 2.2 remains **conditional GO**. Its live Firefox overlap and simultaneous supervised inference cancellation with a Rust task fence were unverified, and the 60-minute soak did not establish long-run RSS stability. Phase 2.3 uses the existing submit and control IPC paths. [Phase 2.2 report](phase-2.2-report.md)

## Operation and authority

```sh
uv sync --frozen --extra listen
./scripts/fetch-voice-model --model streaming-zipformer-en-2023-06-26 --yes
./scripts/fetch-voice-model --yes
uv run --frozen --extra listen skynet listen
```

- Running `skynet listen` in an interactive terminal explicitly enables capture. The terminal shows the microphone state. Type `mute` and press Enter to release the device, `unmute` to resume, or Ctrl+C to close the listener. EOF, `quit`, and SIGTERM also close capture. `skynet voice` is the push-to-talk fallback.
- Use `wpctl status --name` to find a PipeWire input node. Prefer a stable node name with `--device` for reconnecting the same device. An explicit target uses PipeWire's no-fallback and no-reconnect properties. The listener retries that target after EOF or a two-second read stall. [WirePlumber linking policy](https://pipewire.pages.freedesktop.org/wireplumber/policies/linking.html)
- Audio stays local. The capture process produces 16 kHz mono PCM in 20 ms frames. The application queue holds at most 75 frames (1.5 seconds, or 25 frames in `--stream-only` mode). VAD pre-roll holds six frames (120 ms). A decoder stream and its in-memory Whisper refinement window last at most 15 seconds. On an overrun or an utterance that reaches the limit, the decoder discards the interrupted utterance and waits for silence. The default energy threshold is 350 RMS and the default endpoint is 400 ms of trailing silence. Both are configurable. The listener writes no audio files. Text can remain in terminal scrollback.
- The listener runs as a separate process with capture and recognition on separate threads. A read-only task lookup and a confirmed action each have a bounded IPC slot. Recognition uses pinned local weights. Zipformer generates live partials with two CPU threads. Faster Whisper refines each endpoint once using its existing four-thread CPU int8 configuration. `--stream-only` uses Zipformer for finals as well.
- Partials are display-only. Finalized “task status” and “list tasks” use read-only IPC. “Start task …”, “cancel task”, “cancel running task”, and “emergency stop” require the terminal's numbered confirmation. A cancellation review displays and binds the exact task ID. If the target is ambiguous, the operator selects it with `skynet cancel`. Other command-like phrases prompt clarification. Ordinary conversation stays in the local transcript.
- A review expires after 15 seconds and is cleared by muting, disconnects, or audio overruns. An optional `--wake-phrase` gates command routing after local recognition. A wake phrase gives no speaker authentication. Terminal review and the existing SkyNet action policy apply to recognized speech from any source, including media playback.

## Evaluation method

The English benchmark replays eight phrases in two eSpeak NG voices plus two published human LibriSpeech examples distributed with the Zipformer model. The synthetic set includes command vocabulary and conversational speech. The two human excerpts are a small sample from the model publisher's example set. The benchmark keeps audio in memory and feeds frames at 20 ms intervals. The same VAD and endpoint configuration applies to all three runs. The host was an Intel Core i5-13450HX with 16 logical CPUs.

WER is corpus-level word edit distance divided by reference words after Unicode, punctuation, and case normalization. The latency clock starts at the first frame crossing the RMS threshold. A useful partial begins with the first normalized reference word. This is a proxy for a useful transcript. The end-of-speech estimate is the last voiced frame. Endpoint completion is measured after the configured trailing silence. RSS is the peak ASR process RSS. CPU is process CPU seconds per second of audio, expressed as logical cores. [Benchmark script and corpus](../results/phase2.3/benchmark.py) · [Public model examples and references](https://huggingface.co/csukuangfj/sherpa-onnx-streaming-zipformer-en-2023-06-26/tree/672fbf1b30579d6585301139bb363f42a0ad4a24/test_wavs)

## English recognition results

Latency cells show medians. The useful-partial column includes the number of synthetic cases with a useful partial out of 16. The JSON files include per-utterance results and maxima.

| CPU backend | Synthetic WER | Human WER (n=2) | Synthetic first partial | Synthetic first useful partial | Synthetic end of speech to final | Synthetic endpoint to final | CPU core-seconds per audio second | Peak RSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Zipformer](../results/phase2.3/zipformer-en.json) | 81.8% | 10.3% | 719 ms | 879 ms (4/16) | 439 ms | 39 ms | 2.17 | 184 MiB |
| [Whisper repeated-window baseline](../results/phase2.3/whisper-en.json) | 16.7% | 0.0% | 1,883 ms | 2,332 ms (14/16) | 3,973 ms | 3,573 ms | 5.14 | 554 MiB |
| [Zipformer plus Whisper final](../results/phase2.3/hybrid-en.json) | 16.7% | 0.0% | 720 ms | 879 ms (4/16) | 1,043 ms | 643 ms | 3.05 | 528 MiB |

The hybrid is the default because it preserved Whisper's final accuracy on this set, recognized both commands in the practical demo, and returned finals sooner than the repeated-window baseline. The 500 ms useful-partial target remains unmet. The hybrid's median passed the 800 ms target after endpoint detection on both subsets (643 ms synthetic, 679 ms human). The slowest synthetic final took 1,062 ms after endpoint detection. The median from the last voiced frame was 1,043 ms synthetic and 1,079 ms human, including the 400 ms silence threshold. Hybrid VAD onset latency was 21 ms median for synthetic speech and 191 ms for the two human samples. These samples are too small to qualify real-world recognition accuracy.

Both deployed weights are English-only. Hindi has no Phase 2.3 qualification. Both ASR engines explicitly use CPU execution and allocate no GPU model.

## Practical demonstration

The demo replayed synthetic speech through a virtual input in a private PipeWire graph. The actual SkyNet listener, terminal, UNIX socket, agent service, and task scheduler ran with a controlled desktop task runner. The first task stayed in `running` during the second instruction. The partial and the unconfirmed final submitted zero tasks. Confirming `start task open calculator` queued the second task. The listener then recognized `cancel running task`, showed the first task's exact ID, and cancelled it after terminal confirmation. The second task completed.

| PipeWire measurement | Result |
| --- | ---: |
| Capture startup to first full frame | 651 ms |
| Player spawn to voiced frame, including 200 ms of leading silence | 384 ms |
| Device removal through relink and resumed capture | 958 ms |
| Mute command to capture node release | 69 ms |
| Final transcripts from playback while muted | 0 |
| Active capture released on SIGTERM | Yes |
| Audio queue overruns | 0 |
| Peak queued audio | 54 of 75 frames |

The first two measurements cover a virtual graph and include process startup. Physical microphone testing, room noise, and hardware unplug behavior remain unverified. [Practical demo](../results/phase2.3/demo.py) · [Measured results](../results/phase2.3/pipewire-demo.json)

## Impact on local inference

The private PipeWire harness ran an existing GUI-Owl 4B Q4_K_M model through a warm, four-thread CPU `llama-server`. Three muted trials and three listening trials each generated 64 tokens while the same synthetic speech played. Median generation throughput was 7.71 tokens/s muted and 7.66 tokens/s listening (−0.75%). Median request wall time was 8.81 s muted and 8.50 s listening. Individual wall times varied from 5.50 to 20.78 s, leaving the inference impact inconclusive. The run that included concurrent inference recorded one overrun at the 75-frame queue limit. The listener discards the affected utterance on overrun. [Inference runs](../results/phase2.3/pipewire-inference.json)

## Reproduction

The recognition benchmark needs `espeak-ng` and `ffmpeg`. Set `ZIPFORMER_DIR` and `WHISPER_DIR` to the pinned model directories. Set `ENGLISH_EXAMPLES` to a directory containing the upstream `0.wav`, `8k.wav`, and `trans.txt` files. Omit `--human-dir` to run the synthetic corpus alone. The demo also needs `dbus-run-session`, PipeWire, WirePlumber, and `pactl`.

```sh
uv run --frozen --extra listen python results/phase2.3/benchmark.py \
  --backend hybrid --model-dir "$ZIPFORMER_DIR" --whisper-model-dir "$WHISPER_DIR" \
  --human-dir "$ENGLISH_EXAMPLES" --out /tmp/skynet-hybrid-en.json

dbus-run-session -- uv run --frozen --extra listen python results/phase2.3/demo.py \
  --model-dir "$ZIPFORMER_DIR" --whisper-model-dir "$WHISPER_DIR" \
  --out /tmp/skynet-pipewire-demo.json
```

Pass `--backend zipformer` or `--backend whisper` to benchmark either model alone. Use the corresponding model path with `--model-dir`. Pass `--inference-model` with a local GUI-Owl GGUF to benchmark concurrent CPU inference. This optional test also needs `llama-server` with UNIX socket support and `curl`.

The repository check passed 905 Python tests and 344 Rust tests, plus linting and type checks. [Verification commands and outcomes](../results/phase2.3/verification.txt)
