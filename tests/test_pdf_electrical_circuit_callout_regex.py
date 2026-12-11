"""Synthetic unit tests for explicit circuit callout regex matching (issue #72)."""

import pytest

from oabm.importers.pdf_electrical import (
    ElectricalPdfImporter,
    PdfElectricalDocument,
    PdfTextObservation,
)
from oabm.importers.pdf_electrical.importer import _CIRCUIT_RE


@pytest.mark.parametrize(
    ("text", "expected_number"),
    [
        ("CKT 12", "12"),
        ("CIRCUIT #4A", "4A"),
        ("CKT #1-3", "1-3"),
        ("PANEL LP CKT 12 -> EVSE-1", "12"),
        ("CIRCUIT 2.1", "2.1"),
        ("ckt 7", "7"),
        ("CIRCUIT#14", "14"),
    ],
)
def test_circuit_re_matches_real_circuit_callouts(text: str, expected_number: str) -> None:
    match = _CIRCUIT_RE.search(text)
    assert match is not None
    assert match.group("number") == expected_number


@pytest.mark.parametrize(
    "text",
    [
        "CIRCUIT BREAKER",
        "SHORT-CIRCUIT AMPERAGE",
        "ALL CIRCUITS COPPER",
        "RECIRCUIT PANEL FEED",
        "FAULT CIRCUIT DETECTOR",
        "CLOSED CIRCUIT CAMERA",
        "CKT LABEL NOTES",
        "BRANCH CIRCUIT PATH",
        "CIRCUIT SWITCH",
        "CIRCUIT AND FEEDER",
    ],
)
def test_circuit_re_ignores_prose_and_table_headers(text: str) -> None:
    assert _CIRCUIT_RE.search(text) is None


def test_import_document_skips_circuit_prose_but_resolves_explicit_callout() -> None:
    document = PdfElectricalDocument(
        source_id="synthetic-notes-and-plan.pdf",
        page_count=1,
        texts=(
            PdfTextObservation("t1", 1, "E101 ELECTRICAL PLAN", 40.0, 760.0, 14.0),
            PdfTextObservation("t2", 1, "SHORT-CIRCUIT AMPERAGE", 40.0, 700.0, 10.0),
            PdfTextObservation("t3", 1, "CIRCUIT BREAKER LOCKS ON ALL CIRCUITS", 40.0, 680.0, 10.0),
            PdfTextObservation("t4", 1, "FAULT CIRCUIT DETECTOR", 40.0, 660.0, 10.0),
            PdfTextObservation("t5", 1, "RECIRCUIT BRANCH CIRCUIT PATH", 40.0, 640.0, 10.0),
            PdfTextObservation("t6", 1, "CKT LABEL NOTES", 40.0, 620.0, 10.0),
            PdfTextObservation("t7", 1, "PANEL LP", 100.0, 400.0, 12.0),
            PdfTextObservation("t8", 1, "EVSE-1", 300.0, 400.0, 12.0),
            PdfTextObservation("t9", 1, "PANEL LP CKT 12 -> EVSE-1", 180.0, 380.0, 10.0),
        ),
        symbols=(),
        vectors=(),
    )

    model = ElectricalPdfImporter().import_document(document)
    unresolved = model.attributes["pdf_electrical"]["unresolved_circuits"]
    bogus_text_links = [
        row for row in unresolved if row.get("method") == "pdf-circuit-text-link"
    ]
    assert bogus_text_links == []
    assert any(
        circuit.circuit_number == "12"
        for circuit in model.circuits
    )
