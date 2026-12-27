#!/usr/bin/env python3
"""Replay a small, documented speech set at real-time cadence without opening a microphone."""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import statistics
import subprocess
import time
import unicodedata
from collections import defaultdict
from pathlib import Path

from skynet_agent.voice.asr import Transcriber
from skynet_agent.voice.controller import EnergyVad
from skynet_agent.voice.streaming import (
    FRAME_BYTES,
    FRAME_MS,
    MAX_UTTERANCE_SECONDS,
    RefinedDecoder,
    Utterances,
    ZipformerDecoder,
)

ENGLISH = (
    "task status",
    "cancel task",
    "emergency stop",
    "start task open calculator",
    "start task show the project files",
    "hey skynet task status",
    "the microphone stays muted until I enable it",
    "the weather was warmer yesterday",
)
HINDI = (
    "कार्य की स्थिति बताओ",
    "चल रहा काम रद्द करो",
    "आपातकालीन रोक",
    "कैलकुलेटर खोलो",
    "परियोजना की फ़ाइलें दिखाओ",
    "मुझे बताओ अभी कौन सा काम चल रहा है",
    "जब तक मैं चालू नहीं करूँ माइक्रोफ़ोन बंद रहेगा",
    "कल मौसम ज़्यादा गर्म था",
)


class WhisperWindows:
    """Greedy CPU baseline using the same engine as push-to-talk."""

    def __init__(self, model_dir, language):
        import numpy
        from faster_whisper import WhisperModel

        self.numpy = numpy
        self.model = WhisperModel(
            str(model_dir), device="cpu", compute_type="int8", cpu_threads=2, local_files_only=True
        )
        self.language = language
        self.reset()

    def reset(self):
        self.pcm = bytearray()
        self.next_partial = 400 // FRAME_MS * FRAME_BYTES

    def accept(self, pcm):
        self.pcm.extend(pcm)
        if len(self.pcm) < self.next_partial:
            return ""
        self.next_partial = len(self.pcm) + 400 // FRAME_MS * FRAME_BYTES
        return self.finish()

    def finish(self):
        audio = self.numpy.frombuffer(self.pcm, dtype="<i2").astype("float32") / 32768
        segments, _ = self.model.transcribe(
            audio,
            language=self.language,
            beam_size=1,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()


def samples(args):
    lines = ENGLISH if args.language == "en" else HINDI
    voices = ("en-us", "en-gb") if args.language == "en" else ("hi", "hi+f3")
    for index, reference in enumerate(lines):
        for voice in voices:
            wav = subprocess.check_output(
                ["espeak-ng", "-v", voice, "-s", "160", "--stdout", reference]
            )
            yield f"espeak-{voice}-{index + 1}", reference, pcm16(["-i", "pipe:0"], wav)
    if args.human_dir:
        references = dict(
            line.split(" ", 1) for line in (args.human_dir / "trans.txt").read_text().splitlines()
        )
        for name in ("0.wav", "8k.wav"):
            yield name, references[name], pcm16(["-i", str(args.human_dir / name)])


def pcm16(args, data=None):
    return subprocess.check_output(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            *args,
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "pipe:1",
        ],
        input=data,
    )


def words(text):
    text = unicodedata.normalize("NFC", text).casefold()
    return "".join(" " if unicodedata.category(c).startswith("P") else c for c in text).split()


def errors(reference, hypothesis):
    previous = list(range(len(hypothesis) + 1))
    for i, ref in enumerate(reference, 1):
        current = [i]
        for j, hyp in enumerate(hypothesis, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j - 1] + (ref != hyp)))
        previous = current
    return previous[-1]


def trial(pipeline, reference, pcm):
    silence = bytes(FRAME_BYTES)
    padded = silence * 8 + pcm
    padded += bytes(-len(padded) % FRAME_BYTES) + silence * 40
    onset = first_partial = useful_partial = first_vad = None
    finals = []
    final_after_speech = []
    final_after_endpoint = []
    began = time.monotonic()
    pipeline.reset()
    for index in range(0, len(padded), FRAME_BYTES):
        frame = padded[index : index + FRAME_BYTES]
        scheduled = began + (index // FRAME_BYTES + 1) * FRAME_MS / 1000
        remaining = scheduled - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        if onset is None and pipeline.vad.is_speech(frame):
            onset = scheduled
        event = pipeline.feed(frame, scheduled)
        now = time.monotonic()
        if event is None or onset is None:
            continue
        if event.kind == "started" and first_vad is None:
            first_vad = (now - onset) * 1000
        if event.kind == "partial":
            if first_partial is None:
                first_partial = (now - onset) * 1000
            if useful_partial is None and words(event.text)[:1] == words(reference)[:1]:
                useful_partial = (now - onset) * 1000
        if event.kind == "final":
            finals.append(event.text)
            final_after_speech.append((now - event.speech_end_at) * 1000)
            final_after_endpoint.append((now - event.endpoint_at) * 1000)
    hypothesis = " ".join(finals)
    return {
        "reference": reference,
        "hypothesis": hypothesis,
        "audio_s": len(padded) / 32000,
        "reference_words": len(words(reference)),
        "word_errors": errors(words(reference), words(hypothesis)),
        "vad_ms": first_vad,
        "first_partial_ms": first_partial,
        "first_useful_partial_ms": useful_partial,
        "speech_end_to_final_ms": final_after_speech,
        "endpoint_to_final_ms": final_after_endpoint,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("zipformer", "whisper", "hybrid"), required=True)
    parser.add_argument("--language", choices=("en", "hi"), default="en")
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--whisper-model-dir", type=Path)
    parser.add_argument("--human-dir", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.language == "hi" and (args.backend != "whisper" or args.human_dir):
        parser.error("Hindi playback requires multilingual Whisper and Hindi references")
    cases = list(samples(args))
    started = time.monotonic()
    if args.backend in {"hybrid", "zipformer"}:
        decoder = ZipformerDecoder(args.model_dir)
        if args.backend == "hybrid":
            final = Transcriber(
                models_dir=args.whisper_model_dir,
                max_audio_seconds=MAX_UTTERANCE_SECONDS,
                single_pass=True,
            )
            final.prepare()
            decoder = RefinedDecoder(decoder, final)
    else:
        decoder = WhisperWindows(args.model_dir, args.language)
    model_load_ms = (time.monotonic() - started) * 1000
    pipeline = Utterances(decoder, EnergyVad(rms_threshold=350), 400)
    initial_cpu = time.process_time()
    rows = {name: trial(pipeline, reference, pcm) for name, reference, pcm in cases}

    def summary(rows):
        latency = defaultdict(list)
        for row in rows:
            for key, value in row.items():
                if key.endswith("_ms") and value is not None:
                    latency[key].extend(value if isinstance(value, list) else [value])
        return {
            "wer": sum(row["word_errors"] for row in rows)
            / sum(row["reference_words"] for row in rows),
            "cases": len(rows),
            "latencies": {
                k: {"n": len(v), "median": statistics.median(v), "max": max(v)}
                for k, v in latency.items()
                if v
            },
        }

    cpu = time.process_time() - initial_cpu
    output = {
        "backend": args.backend,
        "language": args.language,
        "host": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "inference_threads": {"stream": 2, "final": 4} if args.backend == "hybrid" else 2,
        "model_load_ms": model_load_ms,
        "process_cpu_s": cpu,
        "cores_per_audio_second": cpu / sum(row["audio_s"] for row in rows.values()),
        "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "synthetic": summary([r for k, r in rows.items() if k.startswith("espeak")]),
        "human": summary([r for k, r in rows.items() if k.endswith(".wav")])
        if args.human_dir
        else None,
        "trials": rows,
    }
    args.out.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
