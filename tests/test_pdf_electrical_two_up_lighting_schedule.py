from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    PdfTextObservation,
    _detect_lighting_fixture_schedules,
)


def _cell(
    text: str,
    element_ids: tuple[str, ...],
    bbox: tuple[float, float, float, float],
    text_lines: tuple[str, ...] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "element_id": f"cell:{element_ids[0]}",
        "text": text,
        "source_element_ids": list(element_ids),
        "bbox_pt": list(bbox),
    }
    if text_lines is not None:
        payload["text_lines"] = list(text_lines)
    return payload


def test_two_up_ruled_lighting_schedule_with_name_symbol_and_fixture_headers() -> None:
    texts = (
        PdfTextObservation("p1:t0", 1, "LIGHTING FIXTURE SCHEDULE", 400.0, 900.0, 14.0),
        # Left header band
        PdfTextObservation("p1:h1", 1, "NAME & SYMBOL", 50.0, 860.0, 9.0),
        PdfTextObservation("p1:h2", 1, "INSTALL", 130.0, 860.0, 9.0),
        PdfTextObservation("p1:h3", 1, "FIXTURE", 220.0, 860.0, 9.0),
        PdfTextObservation("p1:h4", 1, "FIELD NOTES", 340.0, 860.0, 9.0),
        # Right header band (identical column sequence)
        PdfTextObservation("p1:h5", 1, "NAME & SYMBOL", 500.0, 860.0, 9.0),
        PdfTextObservation("p1:h6", 1, "INSTALL", 580.0, 860.0, 9.0),
        PdfTextObservation("p1:h7", 1, "FIXTURE", 670.0, 860.0, 9.0),
        PdfTextObservation("p1:h8", 1, "FIELD NOTES", 790.0, 860.0, 9.0),
        # Row 1: both left (multi-line tag + WALL subtitle) and right populated
        PdfTextObservation("p1:r1_lt1", 1, "F1", 50.0, 825.0, 9.0),
        PdfTextObservation("p1:r1_lt2", 1, "WALL", 50.0, 815.0, 8.0),
        PdfTextObservation("p1:r1_li", 1, "WALL MOUNTED", 130.0, 820.0, 9.0),
        PdfTextObservation("p1:r1_lf", 1, "LINEAR LED WALL SCONCE", 220.0, 820.0, 9.0),
        PdfTextObservation("p1:r1_ln", 1, "VERIFY MOUNTING HEIGHT", 340.0, 820.0, 9.0),
        PdfTextObservation("p1:r1_rt", 1, "X1", 500.0, 820.0, 9.0),
        PdfTextObservation("p1:r1_ri", 1, "CEILING", 580.0, 820.0, 9.0),
        PdfTextObservation("p1:r1_rf", 1, "EDGE-LIT EXIT SIGN", 670.0, 820.0, 9.0),
        PdfTextObservation("p1:r1_rn", 1, "BATTERY BACKUP", 790.0, 820.0, 9.0),
        # Row 2: left populated with parenthetical note, right half empty (None)
        PdfTextObservation("p1:r2_lt", 1, "F2-EM (IN SLOT)", 50.0, 780.0, 9.0),
        PdfTextObservation("p1:r2_li", 1, "RECESSED", 130.0, 780.0, 9.0),
        PdfTextObservation("p1:r2_lf", 1, "2X4 RECESSED TROFFER", 220.0, 780.0, 9.0),
        PdfTextObservation("p1:r2_ln", 1, "EMERGENCY CIRCUIT", 340.0, 780.0, 9.0),
    )
    table = {
        "element_id": "derived-table:synth-two-up",
        "heading_element_id": "p1:t0",
        "bbox_pt": [40.0, 760.0, 900.0, 910.0],
        "rows": [
            [
                _cell("NAME & SYMBOL", ("p1:h1",), (40.0, 850.0, 120.0, 870.0)),
                _cell("INSTALL", ("p1:h2",), (120.0, 850.0, 210.0, 870.0)),
                _cell("FIXTURE", ("p1:h3",), (210.0, 850.0, 330.0, 870.0)),
                _cell("FIELD NOTES", ("p1:h4",), (330.0, 850.0, 490.0, 870.0)),
                _cell("NAME & SYMBOL", ("p1:h5",), (490.0, 850.0, 570.0, 870.0)),
                _cell("INSTALL", ("p1:h6",), (570.0, 850.0, 660.0, 870.0)),
                _cell("FIXTURE", ("p1:h7",), (660.0, 850.0, 780.0, 870.0)),
                _cell("FIELD NOTES", ("p1:h8",), (780.0, 850.0, 900.0, 870.0)),
            ],
            [
                _cell("F1 WALL", ("p1:r1_lt1", "p1:r1_lt2"), (40.0, 805.0, 120.0, 840.0), ("F1", "WALL")),
                _cell("WALL MOUNTED", ("p1:r1_li",), (120.0, 805.0, 210.0, 840.0)),
                _cell("LINEAR LED WALL SCONCE", ("p1:r1_lf",), (210.0, 805.0, 330.0, 840.0)),
                _cell("VERIFY MOUNTING HEIGHT", ("p1:r1_ln",), (330.0, 805.0, 490.0, 840.0)),
                _cell("X1", ("p1:r1_rt",), (490.0, 805.0, 570.0, 840.0)),
                _cell("CEILING", ("p1:r1_ri",), (570.0, 805.0, 660.0, 840.0)),
                _cell("EDGE-LIT EXIT SIGN", ("p1:r1_rf",), (660.0, 805.0, 780.0, 840.0)),
                _cell("BATTERY BACKUP", ("p1:r1_rn",), (780.0, 805.0, 900.0, 840.0)),
            ],
            [
                _cell("F2-EM (IN SLOT)", ("p1:r2_lt",), (40.0, 765.0, 120.0, 800.0)),
                _cell("RECESSED", ("p1:r2_li",), (120.0, 765.0, 210.0, 800.0)),
                _cell("2X4 RECESSED TROFFER", ("p1:r2_lf",), (210.0, 765.0, 330.0, 800.0)),
                _cell("EMERGENCY CIRCUIT", ("p1:r2_ln",), (330.0, 765.0, 490.0, 800.0)),
                None,
                None,
                None,
                None,
            ],
        ],
    }

    schedules, _claimed, unresolved, metadata = _detect_lighting_fixture_schedules(
        texts,
        table_evidence=(table,),
    )
    assert unresolved == []
    assert sorted(schedules.keys()) == [(1, "F1"), (1, "F2-EM"), (1, "X1")]
    assert schedules[(1, "F1")].fields["description"] == "LINEAR LED WALL SCONCE"
    assert schedules[(1, "F1")].fields["mounting"] == "WALL MOUNTED"
    assert schedules[(1, "X1")].fields["description"] == "EDGE-LIT EXIT SIGN"
    assert schedules[(1, "F2-EM")].fields["notes"] == "EMERGENCY CIRCUIT"
    assert metadata[0]["row_count"] == 3


def test_non_repeating_duplicate_schedule_headers_still_report_conflict() -> None:
    texts = (
        PdfTextObservation("p1:t0", 1, "LIGHTING FIXTURE SCHEDULE", 200.0, 900.0, 14.0),
        PdfTextObservation("p1:h1", 1, "TYPE", 50.0, 860.0, 9.0),
        PdfTextObservation("p1:h2", 1, "MARK", 130.0, 860.0, 9.0),
        PdfTextObservation("p1:h3", 1, "DESCRIPTION", 220.0, 860.0, 9.0),
    )
    table = {
        "element_id": "derived-table:synth-conflict",
        "heading_element_id": "p1:t0",
        "bbox_pt": [40.0, 800.0, 360.0, 910.0],
        "rows": [
            [
                _cell("TYPE", ("p1:h1",), (40.0, 850.0, 120.0, 870.0)),
                _cell("MARK", ("p1:h2",), (120.0, 850.0, 210.0, 870.0)),
                _cell("DESCRIPTION", ("p1:h3",), (210.0, 850.0, 350.0, 870.0)),
            ],
        ],
    }

    schedules, _claimed, unresolved, _metadata = _detect_lighting_fixture_schedules(
        texts,
        table_evidence=(table,),
    )
    assert schedules == {}
    assert any(item["reason_code"] == "lighting_schedule_header_conflict" for item in unresolved)
