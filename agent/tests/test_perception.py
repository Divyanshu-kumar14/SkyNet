import asyncio
import threading
import time
from queue import Empty, SimpleQueue

from skynet_agent.observe import ImageBuffer
from skynet_agent.perception import Perception, Settings, prepare_pixels, region_for, signature


def frame(seq, *, title="Editor", kind="monitor", fill=0):
    return {
        "seq": seq,
        "capture": {
            "generation": 1,
            "age_ms": 1.0,
            "capture_ms": 5.0,
            "active_window": {"address": "0x1", "class": "fixture", "title": title},
        },
        "target": {"kind": kind, "address": "0x1"},
        "width": 64,
        "height": 64,
        "stride": 256,
        "image": bytes((fill, 0, 0, 255)) * 4096,
    }


def wait(check):
    deadline = time.monotonic() + 3
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_tiny_changes_are_detected_even_when_the_priority_grid_aliases():
    before = bytearray(frame(1)["image"])
    after = bytearray(before)
    after[4] = 1
    image = ImageBuffer.from_bgra(bytes(after), 64, 64)
    first = signature(ImageBuffer.from_bgra(bytes(before), 64, 64))
    second = signature(image, first)
    assert first.exact != second.exact
    assert first.tiles == second.tiles
    assert region_for(image, ()) is None
    assert region_for(image, (0,)) == (0, 0, 16, 16)


def test_late_description_cannot_replace_newer_focus_or_survive_pause():
    arrived = threading.Event()
    release = threading.Event()
    inputs = SimpleQueue()

    class Model:
        async def describe_screen(self, image, *, region, cancel):
            arrived.set()
            while not (release.is_set() or cancel.is_set()):
                await asyncio.sleep(0.005)
            return "Old screen"

    def capture(seq, accept, previous):
        try:
            value = inputs.get_nowait()
        except Empty:
            return None
        assert accept(value)
        return value, None, time.monotonic(), 1.0, prepare_pixels(value, previous)

    world = Perception(capture, lambda foreground: Model())
    try:
        inputs.put(frame(1))
        world.control("enabled", Settings(active_fps=30, model_interval_s=60))
        assert arrived.wait(3)
        inputs.put(frame(2, title="Approval dialog"))
        wait(lambda: world.snapshot().get("seq") == 2)
        release.set()
        wait(lambda: world.snapshot()["counts"]["model_discarded"] == 1)
        view = world.snapshot()
        assert view["focused_window"]["title"] == "Approval dialog"
        assert "untrusted_visual_description" not in view
        world.suspend()
        assert not world.snapshot()["fresh"]
        assert world.resume()
    finally:
        release.set()
        world.close()


def test_optional_descriptions_wait_for_model_capacity(monkeypatch):
    monkeypatch.setattr("skynet_agent.perception.os.getloadavg", lambda: (0.0, 0.0, 0.0))
    busy = threading.Event()
    busy.set()
    inputs = SimpleQueue()
    arrived = threading.Event()

    class Model:
        async def describe_screen(self, image, *, region, cancel):
            arrived.set()
            return "Visible screen"

    def capture(seq, accept, previous):
        try:
            value = inputs.get_nowait()
        except Empty:
            return None
        assert accept(value)
        return value, None, time.monotonic(), 1.0, prepare_pixels(value, previous)

    world = Perception(capture, lambda foreground: Model(), model_busy=busy.is_set)
    try:
        inputs.put(frame(1))
        world.control("enabled", Settings(active_fps=30, pressure_fps=30))
        wait(lambda: world.snapshot().get("seq") == 1)
        assert world.snapshot()["counts"]["model_requests"] == 0
        busy.clear()
        inputs.put(frame(2, fill=1))
        assert arrived.wait(3)
        assert world.snapshot()["counts"]["model_requests"] == 1
    finally:
        world.close()


def test_exclusions_block_monitor_and_matched_window_before_pixel_read():
    world = Perception(lambda *args: None, lambda foreground: None)
    try:
        world.suspend()
        assert not world.resume()
        world.control("enabled", Settings(exclusions=("private*",)))
        epoch = world._epoch
        assert not world._accept(epoch, frame(1))
        assert not world._accept(epoch, frame(2, title="Private account", kind="window"))
        assert world._accept(epoch, frame(3, kind="window"))
        world.suspend()
        assert not world._accept(epoch, frame(3, kind="window"))
    finally:
        world.close()


def test_accessibility_only_dialog_and_sensitive_changes_in_foreground():
    world = Perception(lambda *args: None, lambda foreground: None)
    try:
        world.control("enabled")
        first = frame(1, kind="window")
        context = {"active": first["capture"]["active_window"], "atspi": {"nodes": []}}
        world.ingest_foreground(first, context, time.monotonic())
        context["atspi"]["nodes"] = [
            {"role": "dialog", "name": "Confirm account change"},
            {"role": "password text", "name": "private password"},
        ]
        world.ingest_foreground(frame(2, kind="window"), context, time.monotonic() + 0.002)
        view = world.snapshot()
        assert view["sensitive"]
        assert view["untrusted_dialogs"][0][1] == "Confirm account change"
        assert "private password" not in str(view)
        assert view["recent_changes"][-1]["dialogs"]
        assert not view["recent_changes"][-1]["pixels"]
        assert view["counts"]["model_requests"] == 0
    finally:
        world.close()
