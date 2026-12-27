# Phase 2.4 — Full-duplex voice interaction

`skynet listen --duplex` adds system-level full duplex. It keeps the microphone open while speaking, sends playback through a paired PipeWire WebRTC echo canceller, recognizes speech locally, and synthesizes stable segments from a text-only llama.cpp response stream. Use `--device` and `--speaker` to bind the pair to specific Pulse-compatible PipeWire devices and `--tts-voice` to select an eSpeak voice. Existing listener model and microphone options still apply. [PipeWire echo cancellation](https://docs.pipewire.org/page_pulse_module_echo_cancel.html) · [llama.cpp server](https://github.com/ggml-org/llama.cpp/tree/master/tools/server)

## Turn and task control

The capture callback detects speech on the echo-cancelled input and interrupts the player independently of ASR and model generation. A new conversational turn cancels the old text stream. Playback uses generation IDs, one worker and up to 24 pending text segments of at most 180 characters each. Cancelled generations cannot enqueue playback. The text-only conversation endpoint has no execution or tool interface. Recently spoken text is checked against final transcripts before intent routing.

“Stop speaking” stops playback. “Cancel response” also cancels the current text stream. “Cancel task” resolves to a specific task or asks for its ID. “Modify task <id> to <instruction>” cancels the specified desktop task and submits a replacement after the cancellation fence is acknowledged, or after a queued task is cancelled. “Emergency stop” requests the existing global stop. Task starts, cancellations, replacements and emergency stop require terminal confirmation. Ordinary conversational barge-in leaves desktop and background tasks running. “Check system status” offers a background check for terminal confirmation. Its result appears in the terminal on completion, and “system status result” reads it aloud.

## Local TTS evaluation

| Engine | Quality and languages | First audio, CPU, streaming and cancellation |
| --- | --- | --- |
| eSpeak NG 1.52.0 | Compact formant synthesis with an audible synthetic timbre. More than 100 languages and accents. Phase 2.4 recognition was exercised in English. | 16 local runs measured 7.1 ms median and 11.6 ms maximum from spawn to the first 2,048 WAV bytes. Median child CPU time for each full short utterance was 9.7 ms. WAV bytes are consumed incrementally and the synthesizer and playback processes are killable on barge-in. [eSpeak NG](https://github.com/espeak-ng/espeak-ng) |
| Piper | Neural voices with speaker and language coverage determined by installed models. Quality was reviewed at the architecture level. | The Python API documents incremental WAV chunks. Synthesis speed, CPU, RAM, and cancellation depend on the selected voice and runtime and were not benchmarked here. The Piper runtime and voice weights were unavailable. [Piper streaming](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/STREAMING.md) |

The first implementation uses eSpeak NG and the existing PipeWire stack. [TTS measurements](../results/phase2.4/tts.json)

## Phase 2.3 and desktop fixes

- Model admission now releases the slot after verified pre-send HTTPX connection and pool failures. Errors after the request may have reached the backend still fence subsequent requests. Deterministic tests exercise both branches and an actual Unix socket that becomes available after the first attempt.
- A focus change during screencopy now causes focused-target resolution even when monitor geometry stays constant. Cross-target frames are discarded before action handling, and exact coordinate and target checks remain in force. The nested stale-target test passed all four cases with canvas counts of 1/1 and no stale dispatches. The nested Firefox run passed with one verified action, zero model calls and egress isolation. The exact historical Firefox failure did not recur in the baseline run. [Stale-target cases](../results/phase2.4/nested-stale.txt) · [Nested Firefox](../results/phase2.4/nested-firefox.txt)
- If the compositor delays releasing a ready direct capture, the capture path can use its existing sealed copy. Live nested tests now probe actual monitor capture before starting tasks. A live session without a fresh observation fails closed before generation. The live cancel run reached real model admission, acknowledged the Rust task fence and recorded zero unauthorized dispatches. It measured 2.38 ms cancellation IPC, 0.96 ms worker quiescence and 1.53 s until backend drain was confirmed. The historical capture failure did not recur in the baseline run. [Nested live cancel](../results/phase2.4/nested-live-cancel.txt)
- Final Whisper refinement moved off the streaming decoder thread. One refinement may be in flight, with additional overlapping endpoints dropped and counted rather than queued. The original PipeWire/4B CPU overlap harness went from one capture overrun and 75 queued frames to zero overruns and seven peak queued frames. Virtual capture recovered after device loss in 973 ms. This run measured median model throughput of 12.77 tokens/s with the listener off and 10.81 tokens/s while listening. [Overlap and device recovery](../results/phase2.4/pipewire-inference.json)

## Duplex demonstration and benchmarks

The isolated PipeWire demo used null sinks, virtual microphone injection, the production hybrid Zipformer and Whisper stack, and the existing GPU-backed llama.cpp socket. The assistant explained how a bicycle works while a real system-resources worker was held by the fixture. The microphone recognized “What is 2 plus 2?” during playback. The old audio stayed silent, the next answer was spoken as “4,” and the system-resources task completed when released. The task registry contained only the intended background check. [Duplex run](../results/phase2.4/duplex.json)

| Measurement | Result |
| --- | ---: |
| First model text to first synthesized PCM | 268 ms |
| First stable segment to first synthesized PCM | 8.2 ms |
| First model text to speaker-monitor audio | 377 ms |
| Microphone onset to barge-in detection | 251 ms |
| Barge-in detection to speaker-monitor silence | 100 ms |
| User end-of-speech to new assistant audio | 1.65 s |
| False interruptions and unexpected final transcripts | 0 observed in this run |
| Application capture overruns, dropped playback segments and playback errors | 0 each |
| Harness CPU time and wall time, including local ASR | 14.82 CPU seconds over 8.65 wall seconds |
| Peak harness RSS, including local ASR | 498 MiB |

The monitor uses 20 ms frames. This run met the detection-to-silence and text-to-synthesis targets. First audible output from initial model text took 377 ms. The preceding successful run measured 70 ms detection-to-silence. Several earlier attempts exposed intermittent losses in the virtual AEC path or silent single-digit responses, so this sample gives no population-level false-interruption or self-transcription rate. PipeWire reported zero errors for the observed player nodes and nonzero aggregate graph errors on the virtual AEC capture and routing nodes, up to 183 on `echo-cancel-capture`. The aggregate `ERR` column cannot isolate playback underruns. The harness CPU and RAM figures exclude the PipeWire and synthesis child processes and the model service. Host GPU samples peaked at 97% utilization with memory steady at 4,410 MiB during the demo, including the resident model allocation. These samples are host-wide and do not isolate the effect of voice processing. [GPU samples](../results/phase2.4/gpu.json)

The built-in speaker monitor registered both the assistant sound check and a separate synthetic spoken bulletin. With the built-in microphone unmuted, Zipformer and Whisper produced zero partial or final transcripts and zero application capture overruns. The pre-playback microphone signal was already about 9,842 RMS raw and 4,781 RMS after AEC. All 52 baseline frames exceeded the default speech threshold of 350 RMS. The baseline prevents isolating speaker echo attenuation, and the transcript count does not establish that near-end speech could be recognized over the media. The headphone port was unavailable. The Phase 2.3 overlap run exercised virtual microphone reconnect. [Physical speaker and media smoke test](../results/phase2.4/physical-speaker.json)

In a separate live test on the built-in speaker and microphone, the user's spoken question interrupted playback once and was recognized. The fixture sent “Four.” to the production playback path. The test recorded zero capture overruns and zero playback process errors. It used a fixture-only speech threshold of 12,000 RMS to account for the measured room input. Physical time to silence was unmeasured. [Live physical barge-in](../results/phase2.4/physical-speaker.json)

## Verification commands

Commands ran from the repository root using local artifacts and Unix sockets.

- The focused Python suite passed 207 tests. The Rust focus regression, four nested stale-target cases, nested Firefox run, live cancellation run, original overlap harness and virtual duplex demo passed.
- The single `UV_OFFLINE=1 ./scripts/check` run passed the Rust build, Clippy, Rust tests, Ruff and mypy. Its Python suite reported 909 passed and one generated manifest mismatch. The regenerated `RESULTS.md` adds five Phase 2.4 JSON entries, and the affected test passed on a focused rerun. `git diff --check` passed.

```sh
cargo test --locked -p skynetd focus_switch_invalidates_capture
./scripts/test-session --timeout 130 -- ./scripts/test-session-stale-target
./scripts/test-session --timeout 150 -- ./scripts/test-agent-service --phase22
SKYNET_EVAL_MODEL_SOCKET="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/skynet/llama.sock" \
  ./scripts/test-session --timeout 125 -- ./scripts/test-agent-service --phase22-live-cancel
UV_OFFLINE=1 uv run --frozen pytest agent/tests/test_model_admission.py \
  agent/tests/test_llama_client.py agent/tests/voice/test_streaming.py \
  agent/tests/voice/test_duplex.py agent/tests/test_session.py -q --tb=short
dbus-run-session -- uv run --frozen --extra listen python results/phase2.3/demo.py \
  --model-dir /tmp/skynet-phase23-pinned --whisper-model-dir /tmp/skynet-b19-voice-model \
  --inference-model ~/.local/share/skynet/models/GUI-Owl-1.5-4B-Instruct.Q4_K_M.gguf \
  --out results/phase2.4/pipewire-inference.json
dbus-run-session -- uv run --frozen --extra listen python results/phase2.4/demo.py \
  --model-dir /tmp/skynet-phase23-pinned --whisper-model-dir /tmp/skynet-b19-voice-model \
  --model-socket "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/skynet/llama.sock" \
  --out results/phase2.4/duplex.json
UV_OFFLINE=1 ./scripts/check
UV_OFFLINE=1 uv run --frozen pytest \
  agent/tests/eval/test_report.py::test_results_reproduce_and_hide_personal_paths -q --tb=short
```
