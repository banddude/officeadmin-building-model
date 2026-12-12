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


def test_combined_legend_schedules_and_riser_sheet_suppresses_same_page_legend_matches() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:combined-legend-riser",
        page_count=2,
        texts=(
            # Page 1: combined legend, schedules & riser diagram sheet with wrapped title block
            PdfTextObservation("p1:t0", 1, "E-011", 820.0, 40.0, font_size_pt=40.0),
            PdfTextObservation("p1:t1", 1, "ELECTRICAL LEGEND,", 780.0, 188.0, font_size_pt=21.0),
            PdfTextObservation("p1:t2", 1, "SCHEDULES & RISER", 781.0, 165.0, font_size_pt=21.0),
            PdfTextObservation("p1:t3", 1, "DIAGRAM", 780.0, 142.0, font_size_pt=21.0),
            PdfTextObservation("p1:t4", 1, "SINGLE LINE DIAGRAM", 480.0, 560.0, font_size_pt=18.0),
            PdfTextObservation("p1:t5", 1, "POWER SYMBOLS", 100.0, 500.0, font_size_pt=12.0),
            PdfTextObservation(
                "p1:t6", 1, "DUPLEX RECEPTACLE, WALL MOUNTED", 140.0, 470.0, font_size_pt=9.0
            ),
            # Text-recognized riser equipment on page 1 should still be extracted
            PdfTextObservation("p1:t7", 1, "PANEL LP-1", 520.0, 420.0, font_size_pt=10.0),
            # Page 2: actual floor plan referencing E-011
            PdfTextObservation("p2:t0", 2, "E-110", 820.0, 40.0, font_size_pt=40.0),
            PdfTextObservation("p2:t1", 2, "POWER PLAN", 780.0, 90.0, font_size_pt=21.0),
            PdfTextObservation("p2:t2", 2, "SEE LEGEND ON SHEET E-011", 100.0, 520.0, font_size_pt=9.0),
        ),
        vectors=(
            # Legend prototype on page 1
            *_square_vectors("p1:leg", 1, 100.0, 470.0),
            # Stray title-block graphic matching prototype shape on page 1
            *_square_vectors("p1:tb", 1, 800.0, 400.0),
            # Real field device on page 2
            *_square_vectors("p2:dev", 2, 220.0, 300.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    p1_devices = [
        d
        for d in model.electrical_devices
        if (d.attributes.get("pdf_electrical") or {}).get("source_page") == 1
    ]
    p1_equip = [
        e
        for e in model.electrical_equipment
        if (e.attributes.get("pdf_electrical") or {}).get("source_page") == 1
    ]
    p2_devices = [
        d
        for d in model.electrical_devices
        if (d.attributes.get("pdf_electrical") or {}).get("source_page") == 2
    ]

    assert p1_devices == []
    assert any(e.equipment_type == "panelboard" and e.name == "LP-1" for e in p1_equip)
    assert any(d.device_type == "receptacle_duplex" for d in p2_devices)


def test_single_line_combined_legend_title_suppresses_same_page_legend_matches() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:single-line-combined-legend",
        page_count=1,
        texts=(
            PdfTextObservation(
                "p1:t0",
                1,
                "ELECTRICAL LEGEND, SCHEDULES & RISER DIAGRAM",
                780.0,
                90.0,
                font_size_pt=18.0,
            ),
            PdfTextObservation("p1:t1", 1, "POWER SYMBOLS", 100.0, 500.0),
            PdfTextObservation("p1:t2", 1, "DUPLEX RECEPTACLE, WALL MOUNTED", 140.0, 470.0),
        ),
        vectors=(
            *_square_vectors("p1:leg", 1, 100.0, 470.0),
            *_square_vectors("p1:tb", 1, 800.0, 400.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    assert model.electrical_devices == ()


def test_stacked_plan_title_with_embedded_legend_is_not_suppressed() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:stacked-plan-with-legend",
        page_count=1,
        texts=(
            PdfTextObservation("p1:t0", 1, "FIRST FLOOR", 780.0, 140.0, font_size_pt=20.0),
            PdfTextObservation("p1:t1", 1, "POWER PLAN", 780.0, 118.0, font_size_pt=20.0),
            PdfTextObservation("p1:t2", 1, "ELECTRICAL LEGEND & NOTES", 100.0, 530.0, font_size_pt=12.0),
            PdfTextObservation("p1:t3", 1, "POWER SYMBOLS", 100.0, 500.0, font_size_pt=10.0),
            PdfTextObservation("p1:t4", 1, "DUPLEX RECEPTACLE, WALL MOUNTED", 140.0, 470.0),
        ),
        vectors=(
            *_square_vectors("p1:leg", 1, 100.0, 470.0),
            *_square_vectors("p1:dev", 1, 420.0, 300.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    assert any(d.device_type == "receptacle_duplex" for d in model.electrical_devices)
