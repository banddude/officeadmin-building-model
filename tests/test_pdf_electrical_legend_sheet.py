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


def test_dedicated_symbols_list_sheet_suppresses_same_page_entities_but_serves_plan_page() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:dedicated-symbols-list",
        page_count=2,
        texts=(
            # Page 1: dedicated SYMBOLS LIST cover sheet
            PdfTextObservation("p1:t0", 1, "E-0.1", 820.0, 40.0),
            PdfTextObservation("p1:t1", 1, "SYMBOLS LIST", 780.0, 90.0),
            PdfTextObservation("p1:t2", 1, "POWER SYMBOLS", 100.0, 500.0),
            PdfTextObservation("p1:t3", 1, "DUPLEX RECEPTACLE, WALL MOUNTED", 140.0, 470.0),
            PdfTextObservation("p1:t4", 1, "MS", 100.0, 430.0),
            PdfTextObservation("p1:t5", 1, "MASTER SWITCH, WALL MOUNTED", 140.0, 430.0),
            # Stray text token outside legend region on the symbols sheet (e.g. title block / notes)
            PdfTextObservation("p1:t6", 1, "MS", 650.0, 320.0),
            # Page 2: actual floor plan referencing E-0.1
            PdfTextObservation("p2:t0", 2, "E-2.0", 820.0, 40.0),
            PdfTextObservation("p2:t1", 2, "POWER PLAN", 780.0, 90.0),
            PdfTextObservation("p2:t2", 2, "SEE SYMBOLS ON SHEET E-0.1", 100.0, 520.0),
            PdfTextObservation("p2:t3", 2, "MS", 300.0, 300.0),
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
    assert p1_equip == []
    assert any(d.device_type == "receptacle_duplex" for d in p2_devices)
    assert any(d.device_type == "switch" for d in p2_devices)


def test_plan_sheet_with_embedded_legend_still_extracts_same_page_devices() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:plan-with-embedded-legend",
        page_count=1,
        texts=(
            PdfTextObservation("p1:t0", 1, "POWER PLAN", 780.0, 90.0),
            PdfTextObservation("p1:t1", 1, "SYMBOLS LIST", 780.0, 120.0),
            PdfTextObservation("p1:t1b", 1, "POWER SYMBOLS", 100.0, 500.0),
            PdfTextObservation("p1:t2", 1, "DUPLEX RECEPTACLE, WALL MOUNTED", 140.0, 470.0),
        ),
        vectors=(
            *_square_vectors("p1:leg", 1, 100.0, 470.0),
            *_square_vectors("p1:dev", 1, 420.0, 300.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    assert any(d.device_type == "receptacle_duplex" for d in model.electrical_devices)
