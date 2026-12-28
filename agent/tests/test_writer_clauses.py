from pathlib import Path

import pytest

from skynet_agent.adapters.writer import DestinationRequired, ScratchWriter
from skynet_agent.adapters.writer_clauses import WriterClauses, split_writer_clauses


def test_independently_finalized_launch_can_precede_document_intent() -> None:
    text = "Open Writer and create a document titled A"
    assert split_writer_clauses(text) == WriterClauses(None, text, None)
    assert split_writer_clauses(text, finalized_clause="Open Writer") == WriterClauses(
        "open Writer", "create a document titled A", None
    )
    assert split_writer_clauses(
        text, finalized_clause="Open Writer", turn_final=True
    ) == WriterClauses("open Writer", "create a document titled A", "create a document titled A")


@pytest.mark.parametrize(
    "text,clause",
    [
        ("Open Writer or Calc", "Open Writer"),
        ("Open Writer and Calc", "Open Writer"),
        ("Open Writer settings and save", "Open Writer"),
        ("Don't open Writer and write a document", "Open Writer"),
        ("Open Writer and create a document", "Open"),
        ("Open Writer and save notes.odt", "Open Writer and save notes.odt"),
        ("Open Calc and save notes.odt", "Open Writer"),
        ("Save notes.odt", None),
    ],
)
def test_unconfirmed_or_ambiguous_launch_keeps_full_intent(text: str, clause: str | None) -> None:
    assert split_writer_clauses(text, finalized_clause=clause) == WriterClauses(None, text, None)
    assert split_writer_clauses(text, finalized_clause=clause, turn_final=True) == WriterClauses(
        None, text, text
    )


def test_standalone_launch_needs_finality() -> None:
    assert split_writer_clauses("open Writer").launch_request is None
    assert split_writer_clauses("open Writer", turn_final=True) == WriterClauses(
        "open Writer", "", None
    )


def test_final_save_still_requires_destination_and_confirmation(tmp_path: Path) -> None:
    workflow = ScratchWriter(tmp_path, "Notes")
    text = "open Writer and save notes.odt or minutes.odt"
    partial = split_writer_clauses(text, finalized_clause="open Writer")
    assert partial.final_intent_for_confirmation is None
    final = split_writer_clauses(text, finalized_clause="open Writer", turn_final=True)
    assert final.final_intent_for_confirmation == "save notes.odt or minutes.odt"
    with pytest.raises(DestinationRequired):
        workflow.prepare_save(1, ("notes.odt", "minutes.odt"))
    proposal = workflow.prepare_save(1, "notes.odt")
    assert not list(tmp_path.iterdir())
    assert workflow.confirm_save(proposal).path == tmp_path / "notes.odt"
