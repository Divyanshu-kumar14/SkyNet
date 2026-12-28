from __future__ import annotations

import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from skynet_agent.adapters import writer
from skynet_agent.adapters.writer import (
    DestinationRequired,
    SaveInDoubt,
    ScratchWriter,
    StaleRevision,
)


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    directory = tmp_path / "approved"
    directory.mkdir(mode=0o700)
    return directory


@pytest.mark.parametrize(
    "destination",
    [
        "../escape.odt",
        "/tmp/escape.odt",
        "dir/file.odt",
        "dir\\file.odt",
        ".hidden.odt",
        "file.txt",
    ],
)
def test_scratch_path_boundary(scratch: Path, destination: str) -> None:
    workflow = ScratchWriter(scratch, "A")
    with pytest.raises(ValueError, match="single .odt filename"):
        workflow.prepare_save(1, destination)
    assert not list(scratch.iterdir())


def test_scratch_root_and_destination_symlinks_rejected(scratch: Path) -> None:
    outside = scratch.parent / "outside"
    outside.mkdir(mode=0o700)
    alias = scratch.parent / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinks"):
        ScratchWriter(alias, "A")
    outside_file = outside / "notes.odt"
    outside_file.write_text("untouched")
    (scratch / "notes.odt").symlink_to(outside_file)
    workflow = ScratchWriter(scratch, "A")
    with pytest.raises(FileExistsError):
        workflow.confirm_save(workflow.prepare_save(1, "notes.odt"))
    assert outside_file.read_text() == "untouched"
    assert not workflow.context.in_doubt


def test_ambiguous_destination_requires_clarification(scratch: Path) -> None:
    workflow = ScratchWriter(scratch, "Meeting notes")
    for destination in (None, " ", ("meeting.odt", "minutes.odt")):
        with pytest.raises(DestinationRequired, match="Specify one"):
            workflow.prepare_save(1, destination)
    proposal = workflow.prepare_save(1, "meeting.odt")
    assert not list(scratch.iterdir())  # Preparing is never permission to write.
    with pytest.raises(StaleRevision):
        workflow.confirm_save(replace(proposal, filename="different.odt"))
    assert workflow.confirm_save(proposal).path == scratch / "meeting.odt"
    with pytest.raises(StaleRevision):
        workflow.confirm_save(proposal)


def test_existing_file_and_replaced_scratch_directory_are_preserved(scratch: Path) -> None:
    workflow = ScratchWriter(scratch, "A")
    existing = scratch / "notes.odt"
    existing.write_bytes(b"prior content")
    with pytest.raises(FileExistsError):
        workflow.confirm_save(workflow.prepare_save(1, "notes.odt"))
    assert existing.read_bytes() == b"prior content"
    proposal = workflow.prepare_save(1, "new.odt")
    relocated = scratch.with_name("relocated")
    scratch.rename(relocated)
    scratch.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="directory changed"):
        workflow.confirm_save(proposal)
    assert list(scratch.iterdir()) == []
    assert (relocated / "notes.odt").read_bytes() == b"prior content"


def test_stale_dispatch_and_out_of_order_correction(scratch: Path) -> None:
    workflow = ScratchWriter(scratch, "A", "First draft")
    old = workflow.prepare_save(1, "old.odt")
    corrected = workflow.revise(1, title="B")
    assert corrected.document_id == old.document.document_id
    assert corrected.revision == 2
    with pytest.raises(StaleRevision):
        workflow.revise(1, title="C")
    with pytest.raises(StaleRevision):
        workflow.confirm_save(old)
    assert not list(scratch.iterdir())
    new = workflow.prepare_save(2, "new.odt")
    assert workflow.confirm_save(new).document.title == "B"
    workflow.verify_saved(new)


def test_correction_cancels_in_flight_preparation(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = ScratchWriter(scratch, "A")
    proposal = workflow.prepare_save(1, "old.odt")
    entered, release = threading.Event(), threading.Event()
    original = writer._odt

    def blocked(document: writer.DocumentContext) -> bytes:
        entered.set()
        assert release.wait(5)
        return original(document)

    monkeypatch.setattr(writer, "_odt", blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(workflow.confirm_save, proposal)
        try:
            assert entered.wait(5)
            assert not workflow.revise(1, title="B").in_doubt
        finally:
            release.set()
        with pytest.raises(StaleRevision):
            pending.result(timeout=5)
    assert not list(scratch.iterdir())
    assert workflow.context.title == "B"


def test_correction_racing_published_effect_is_in_doubt(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = ScratchWriter(scratch, "A")
    proposal = workflow.prepare_save(1, "old.odt")
    entered, release = threading.Event(), threading.Event()
    original = workflow.verify_saved

    def blocked(pending: writer.SaveProposal) -> None:
        entered.set()
        assert release.wait(5)
        original(pending)

    monkeypatch.setattr(workflow, "verify_saved", blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(workflow.confirm_save, proposal)
        try:
            assert entered.wait(5)
            assert workflow.revise(1, title="B").in_doubt
        finally:
            release.set()
        with pytest.raises(SaveInDoubt):
            pending.result(timeout=5)
    assert workflow.context.title == "B"
    original(proposal)  # The old revision really reached disk.
    with pytest.raises(SaveInDoubt):
        workflow.prepare_save(2, "other.odt")


def test_independent_saved_file_verification(scratch: Path) -> None:
    workflow = ScratchWriter(scratch, "A & B", "  One\t<&>\n\nTwo  ")
    proposal = workflow.prepare_save(1, "notes.odt")
    saved = workflow.confirm_save(proposal)
    assert saved.path == scratch / "notes.odt"
    assert saved.path.is_file()
    with zipfile.ZipFile(saved.path) as archive:
        assert archive.infolist()[0].filename == "mimetype"
        assert archive.read("mimetype") == b"application/vnd.oasis.opendocument.text"
        assert "META-INF/manifest.xml" in archive.namelist()
    workflow.verify_saved(proposal)
    another = ScratchWriter(scratch, "Different title", "Different body")
    wrong = another.confirm_save(another.prepare_save(1, "different.odt"))
    saved.path.write_bytes(wrong.path.read_bytes())
    with pytest.raises(ValueError, match="differs"):
        workflow.verify_saved(proposal)
    saved.path.unlink()
    saved.path.symlink_to(wrong.path)
    with pytest.raises(OSError):
        workflow.verify_saved(proposal)


@pytest.mark.parametrize("error", [ValueError, KeyboardInterrupt])
def test_verification_failure_after_publish_blocks_future_effects(
    scratch: Path, monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    workflow = ScratchWriter(scratch, "A")
    proposal = workflow.prepare_save(1, "notes.odt")

    def failed(_: writer.SaveProposal) -> None:
        raise error("injected verification error")

    monkeypatch.setattr(workflow, "verify_saved", failed)
    with pytest.raises(KeyboardInterrupt if error is KeyboardInterrupt else SaveInDoubt):
        workflow.confirm_save(proposal)
    assert (scratch / "notes.odt").exists()
    assert workflow.context.in_doubt
    with pytest.raises(SaveInDoubt):
        workflow.prepare_save(1, "another.odt")
