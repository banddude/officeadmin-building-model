from oabm.importers.pdf_electrical import (
    ElectricalPdfImporter,
    PdfElectricalDocument,
    PdfTextObservation,
    PdfVectorPathObservation,
)


def _square_vectors(
    prefix: str,
    page: int,
    cx: float,
    cy: float,
    half: float = 6.0,
) -> tuple[PdfVectorPathObservation, ...]:
    pts = (
        (cx - half, cy - half),
        (cx + half, cy - half),
        (cx + half, cy + half),
        (cx - half, cy + half),
        (cx - half, cy - half),
    )
    return (
        PdfVectorPathObservation(
            element_id=f"{prefix}:box",
            page=page,
            points_pt=pts,
            closed=True,
        ),
        PdfVectorPathObservation(
            element_id=f"{prefix}:bar1",
            page=page,
            points_pt=((cx - half * 0.5, cy - half), (cx - half * 0.5, cy + half)),
            closed=False,
        ),
        PdfVectorPathObservation(
            element_id=f"{prefix}:bar2",
            page=page,
            points_pt=((cx + half * 0.5, cy - half), (cx + half * 0.5, cy + half)),
            closed=False,
        ),
    )


def test_plan_sheet_with_note_mentioning_riser_diagram_still_inherits_plan_legend() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:plan-note-mentioning-riser",
        page_count=2,
        texts=(
            # Page 1: legend sheet E-011 with power symbols
            PdfTextObservation("p1:t0", 1, "E-011", 820.0, 40.0),
            PdfTextObservation("p1:t1", 1, "SYMBOLS LIST", 780.0, 90.0),
            PdfTextObservation("p1:t2", 1, "POWER SYMBOLS", 100.0, 500.0),
            PdfTextObservation("p1:t3", 1, "DUPLEX RECEPTACLE, WALL MOUNTED", 140.0, 470.0),
            # Page 2: power plan with a general note referencing the power riser diagram on E-011
            PdfTextObservation("p2:t0", 2, "E-110", 820.0, 40.0),
            PdfTextObservation("p2:t1", 2, "POWER PLAN", 780.0, 90.0),
            PdfTextObservation(
                "p2:t2",
                2,
                "FOR SERVICE EQUIPMENT, SEE POWER RISER DIAGRAM ON SHEET E-011",
                100.0,
                520.0,
            ),
        ),
        vectors=(
            *_square_vectors("p1:leg", 1, 100.0, 470.0),
            *_square_vectors("p2:dev", 2, 260.0, 320.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    p2_devices = [
        d
        for d in model.electrical_devices
        if (d.attributes.get("pdf_electrical") or {}).get("source_page") == 2
    ]
    assert any(d.device_type == "receptacle_duplex" for d in p2_devices)


def test_true_single_line_diagram_sheet_does_not_match_plan_only_legend_entries() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:true-single-line-sheet",
        page_count=2,
        texts=(
            # Page 1: legend sheet E-011 with power symbols only (no single-line symbol section)
            PdfTextObservation("p1:t0", 1, "E-011", 820.0, 40.0),
            PdfTextObservation("p1:t1", 1, "SYMBOLS LIST", 780.0, 90.0),
            PdfTextObservation("p1:t2", 1, "POWER SYMBOLS", 100.0, 500.0),
            PdfTextObservation("p1:t3", 1, "DUPLEX RECEPTACLE, WALL MOUNTED", 140.0, 470.0),
            # Page 2: actual single-line diagram sheet referencing E-011
            PdfTextObservation("p2:t0", 2, "E-401", 820.0, 40.0),
            PdfTextObservation("p2:t1", 2, "SINGLE LINE DIAGRAM", 780.0, 90.0),
            PdfTextObservation("p2:t2", 2, "SEE SYMBOLS ON SHEET E-011", 100.0, 520.0),
        ),
        vectors=(
            *_square_vectors("p1:leg", 1, 100.0, 470.0),
            *_square_vectors("p2:sym", 2, 260.0, 320.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    p2_devices = [
        d
        for d in model.electrical_devices
        if (d.attributes.get("pdf_electrical") or {}).get("source_page") == 2
    ]
    assert p2_devices == []
