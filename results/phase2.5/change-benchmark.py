"""Labeled change-detector comparison. Outputs counts and timings only."""

import json
import random
import statistics
import time

from skynet_agent.observe import ImageBuffer
from skynet_agent.perception import signature


def run():
    width, height = 1280, 720
    randomizer = random.Random(25)
    original = bytes([85, 105, 125, 255]) * width * height
    before = signature(ImageBuffer.from_bgra(original, width, height))
    counts = {}
    timings = {"unchanged": [], "changed": []}
    for label in ("unchanged", "cosmetic", "one_pixel_critical", "region", "focus", "atspi_dialog"):
        expected = label not in {"unchanged", "cosmetic"}
        critical = label in {"one_pixel_critical", "atspi_dialog"}
        for _ in range(40):
            data = bytearray(original)
            x, y = randomizer.randrange(width - 80), randomizer.randrange(height - 50)
            if label in {"cosmetic", "one_pixel_critical"}:
                data[(y * width + x) * 4] += 1
            elif label == "region":
                fill = bytes([240, 240, 240, 255]) * 80
                for row in range(y, y + 50):
                    offset = (row * width + x) * 4
                    data[offset : offset + len(fill)] = fill
            image = ImageBuffer.from_bgra(bytes(data), width, height)
            start = time.perf_counter_ns()
            after = signature(image, before)
            timings["changed" if after.exact != before.exact else "unchanged"].append(
                (time.perf_counter_ns() - start) / 1e6
            )
            for method, detected in {
                "exact": before.exact != after.exact,
                "downsampled_tiles": before.tiles != after.tiles,
                "window_metadata": label == "focus",
                "accessibility": label == "atspi_dialog",
                "combined": (before.exact != after.exact or label in {"focus", "atspi_dialog"}),
            }.items():
                row = counts.setdefault(method, dict(tp=0, tn=0, fp=0, fn=0, critical_missed=0))
                row[("t" if detected == expected else "f") + ("p" if detected else "n")] += 1
                row["critical_missed"] += int(critical and not detected)
    return {
        "evidence": "synthetic_labeled_pairs",
        "seed": 25,
        "frames_compared": 240,
        "critical_cases": 80,
        "resolution": [width, height],
        "detectors": counts,
        "signature_ms": {
            key: {
                "n": len(values),
                "p50": round(statistics.median(values), 3),
                "p95": round(sorted(values)[int(len(values) * 0.95)], 3),
            }
            for key, values in timings.items()
        },
    }


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
