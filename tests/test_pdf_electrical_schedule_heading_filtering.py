"""Tests for filtering non-heading schedule references and title-block titles."""

from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    PdfTextObservation,
    _detect_lighting_fixture_schedules,
    _lighting_heading_kind,
)


def test_inline_cross_sheet_schedule_note_is_not_heading() -> None:
    note = PdfTextObservation(
        element_id="p1:text:note1",
        page=1,
        text="LIGHTING FIXTURE SCHEDULE ON SHEET E-401 FOR ADDITIONAL",
        x_pt=400.0,
        y_pt=260.0,
        font_size_pt=9.0,
    )
    assert _lighting_heading_kind(note) is None


def test_wrapped_reference_and_title_block_do_not_emit_false_schedule_diagnostics() -> None:
    texts = (
        # Wrapped cross-sheet reference note on page 1
        PdfTextObservation(
            element_id="p1:text:ref1",
            page=1,
            text="SEE SHEET E-401 FOR LIGHTING",
            x_pt=900.0,
            y_pt=320.0,
            font_size_pt=16.0,
        ),
        PdfTextObservation(
            element_id="p1:text:ref2",
            page=1,
            text="FIXTURE SCHEDULE",
            x_pt=900.0,
            y_pt=300.0,
            font_size_pt=16.0,
        ),
        # Multi-line keynote ending in SEE right above a schedule-like line
        PdfTextObservation(
            element_id="p1:text:kn1",
            page=1,
            text="APPROXIMATE COUNTS: SEE",
            x_pt=300.0,
            y_pt=240.0,
            font_size_pt=9.0,
        ),
        PdfTextObservation(
            element_id="p1:text:kn2",
            page=1,
            text="LIGHTING FIXTURE SCHEDULE",
            x_pt=300.0,
            y_pt=228.0,
            font_size_pt=9.0,
        ),
        # Title block on page 2
        PdfTextObservation(
            element_id="p2:text:tb1",
            page=2,
            text="DRAWN BY:",
            x_pt=2100.0,
            y_pt=220.0,
            font_size_pt=10.0,
        ),
        PdfTextObservation(
            element_id="p2:text:tb2",
            page=2,
            text="ELECTRICAL LIGHTING",
            x_pt=2100.0,
            y_pt=180.0,
            font_size_pt=18.0,
        ),
        PdfTextObservation(
            element_id="p2:text:tb3",
            page=2,
            text="FIXTURE SCHEDULE",
            x_pt=2100.0,
            y_pt=160.0,
            font_size_pt=18.0,
        ),
        PdfTextObservation(
            element_id="p2:text:tb4",
            page=2,
            text="DRAWING NUMBER",
            x_pt=2140.0,
            y_pt=100.0,
            font_size_pt=10.0,
        ),
        # Real lighting fixture schedule on page 2
        PdfTextObservation(
            element_id="p2:text:h0",
            page=2,
            text="LIGHTING FIXTURE SCHEDULE",
            x_pt=120.0,
            y_pt=1400.0,
            font_size_pt=18.0,
        ),
        PdfTextObservation(
            element_id="p2:text:c1",
            page=2,
            text="TYPE",
            x_pt=120.0,
            y_pt=1360.0,
            font_size_pt=10.0,
        ),
        PdfTextObservation(
            element_id="p2:text:c2",
            page=2,
            text="DESCRIPTION",
            x_pt=240.0,
            y_pt=1360.0,
            font_size_pt=10.0,
        ),
        PdfTextObservation(
            element_id="p2:text:r1c1",
            page=2,
            text="F1",
            x_pt=120.0,
            y_pt=1330.0,
            font_size_pt=10.0,
        ),
        PdfTextObservation(
            element_id="p2:text:r1c2",
            page=2,
            text="2X4 RECESSED LED TROFFER",
            x_pt=240.0,
            y_pt=1330.0,
            font_size_pt=10.0,
        ),
    )

    rows, _claimed, problems, metadata = _detect_lighting_fixture_schedules(texts)
    assert (2, "F1") in rows
    assert len(metadata) == 1
    assert not any(
        item.get("reason_code") == "lighting_schedule_header_not_confirmed"
        for item in problems
    )


def test_wrapped_prose_note_mentioning_fixture_schedule_is_not_heading() -> None:
    wrapped_paren = PdfTextObservation(
        element_id="p1:text:prose1",
        page=1,
        text="LIGHTING FIXTURE SCHEDULE). A SUFFIX CODE BESIDE ANY TAG DENOTES DIMMING CONTROL (SEE GENERAL",
        x_pt=200.0,
        y_pt=500.0,
        font_size_pt=8.0,
    )
    assert _lighting_heading_kind(wrapped_paren) is None

    multi_sentence = PdfTextObservation(
        element_id="p1:text:prose2",
        page=1,
        text="CHECK LUMINAIRE SCHEDULE. FIELD CREW MUST CONFIRM TRIM STYLE",
        x_pt=200.0,
        y_pt=480.0,
        font_size_pt=8.0,
    )
    assert _lighting_heading_kind(multi_sentence) is None

    numbered_heading = PdfTextObservation(
        element_id="p1:text:hdr1",
        page=1,
        text="1) LIGHTING FIXTURE SCHEDULE",
        x_pt=200.0,
        y_pt=460.0,
        font_size_pt=12.0,
    )
    assert _lighting_heading_kind(numbered_heading) == "fixture_schedule"
