from __future__ import annotations

from oabm.importers.pdf_electrical import (
    PdfElectricalDocument,
    PdfTextObservation,
    PdfVectorPathObservation,
)
from oabm.importers.pdf_electrical.importer import (
    _is_explicit_circuit_annotation,
    _right_title_block_x_by_page,
)


def test_is_explicit_circuit_annotation_rejects_street_and_highway_addresses() -> None:
    recognized = {"LP", "H1", "MDP"}
    assert not _is_explicit_circuit_annotation("I-405/MAIN AVE.", recognized_panels=recognized)
    assert not _is_explicit_circuit_annotation("US-101/OAK BLVD.", recognized_panels=recognized)
    assert not _is_explicit_circuit_annotation("SR-91/PINE ST.", recognized_panels=recognized)
    assert not _is_explicit_circuit_annotation("CA-1/COAST HWY.", recognized_panels=recognized)
    assert _is_explicit_circuit_annotation("LP-1", recognized_panels=recognized)
    assert _is_explicit_circuit_annotation("H1-2,4", recognized_panels=recognized)
    assert _is_explicit_circuit_annotation("RP-3", recognized_panels=recognized)
    assert _is_explicit_circuit_annotation("I-1", recognized_panels={"I"})


def test_right_title_block_x_by_page_requires_large_sheet_cues_and_no_panel_tags() -> None:
    texts = (
        PdfTextObservation(page=1, x_pt=100.0, y_pt=100.0, text="FLOOR PLAN", element_id="p1:text:1"),
        PdfTextObservation(page=1, x_pt=2700.0, y_pt=1800.0, text="SHEET NUMBER: E101", element_id="p1:text:2"),
        PdfTextObservation(page=1, x_pt=2700.0, y_pt=1700.0, text="DRAWN BY: AB", element_id="p1:text:3"),
        PdfTextObservation(page=1, x_pt=3024.0, y_pt=2160.0, text="ISSUE DATE", element_id="p1:text:4"),
    )
    vectors = (
        PdfVectorPathObservation(
            page=1,
            points_pt=((0.0, 0.0), (3024.0, 0.0), (3024.0, 2160.0), (0.0, 2160.0)),
            closed=True,
            element_id="p1:vector:1",
        ),
    )
    doc = PdfElectricalDocument(
        source_id="synthetic-sheet",
        page_count=1,
        texts=texts,
        vectors=vectors,
    )

    cutoffs = _right_title_block_x_by_page(doc, texts, {"LP"}, (1,))
    assert 1 in cutoffs
    assert 2670.0 <= cutoffs[1] <= 2700.0

    # If a recognized panel/circuit tag sits inside the right band, do not exclude it.
    texts_with_panel = texts + (
        PdfTextObservation(page=1, x_pt=2750.0, y_pt=900.0, text="LP-1", element_id="p1:text:5"),
    )
    assert _right_title_block_x_by_page(doc, texts_with_panel, {"LP"}, (1,)) == {}

    # Small synthetic sheets (< 1000pt wide) are not excluded.
    small_doc = PdfElectricalDocument(
        source_id="synthetic-small",
        page_count=1,
        texts=(
            PdfTextObservation(page=1, x_pt=540.0, y_pt=300.0, text="SHEET NUMBER: E1", element_id="p1:text:1"),
            PdfTextObservation(page=1, x_pt=540.0, y_pt=260.0, text="DRAWN BY: AB", element_id="p1:text:2"),
        ),
        vectors=(),
    )
    assert _right_title_block_x_by_page(small_doc, small_doc.texts, {"LP"}, (1,)) == {}
