from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    PdfElectricalDocument,
    PdfTextObservation,
    PdfVectorPathObservation,
    _is_explicit_circuit_annotation,
    import_document,
)


def _triangle_arrow(element_id: str, page: int, x: float, y: float) -> PdfVectorPathObservation:
    return PdfVectorPathObservation(
        element_id=element_id,
        page=page,
        points_pt=((x - 6.0, y - 2.5), (x, y), (x - 6.0, y + 2.5)),
        closed=False,
    )


def _stem(element_id: str, page: int, x0: float, y0: float, x1: float, y1: float) -> PdfVectorPathObservation:
    return PdfVectorPathObservation(
        element_id=element_id,
        page=page,
        points_pt=((x0, y0), (x1, y1)),
        closed=False,
    )


def test_electrical_rating_strings_are_not_explicit_circuit_annotations() -> None:
    assert not _is_explicit_circuit_annotation("480V-120/208V", recognized_panels=set())
    assert not _is_explicit_circuit_annotation("240V-120V", recognized_panels=set())
    assert not _is_explicit_circuit_annotation("100A-3", recognized_panels=set())
    assert not _is_explicit_circuit_annotation("75KVA-1", recognized_panels=set())
    assert _is_explicit_circuit_annotation("LP-1,3", recognized_panels={"LP"})
    assert _is_explicit_circuit_annotation("UP-1", recognized_panels=set())


def test_legend_only_sheet_skips_sample_homeruns_and_circuit_tags() -> None:
    doc = PdfElectricalDocument(
        source_id="legend-only-circuit-skip",
        page_count=1,
        texts=(
            PdfTextObservation(
                element_id="t_title",
                page=1,
                text="ELECTRICAL SYMBOLS & ABBREVIATIONS",
                x_pt=400.0,
                y_pt=760.0,
                font_size_pt=14.0,
            ),
            PdfTextObservation(
                element_id="t_hdr",
                page=1,
                text="SYMBOL LEGEND",
                x_pt=100.0,
                y_pt=680.0,
                font_size_pt=10.0,
            ),
            PdfTextObservation(
                element_id="t_sample_tag",
                page=1,
                text="P-1,3,5",
                x_pt=120.0,
                y_pt=640.0,
                font_size_pt=8.0,
            ),
            PdfTextObservation(
                element_id="t_sample_desc",
                page=1,
                text="HOMERUN TO PANELBOARD",
                x_pt=160.0,
                y_pt=640.0,
                font_size_pt=8.0,
            ),
            PdfTextObservation(
                element_id="t_sheet_ref",
                page=1,
                text="ED-1",
                x_pt=120.0,
                y_pt=580.0,
                font_size_pt=8.0,
            ),
        ),
        vectors=(
            _triangle_arrow("v_arr", 1, 108.0, 640.0),
            _stem("v_stem", 1, 108.0, 640.0, 80.0, 640.0),
        ),
    )
    model = import_document(doc)
    unresolved_circuits = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    assert unresolved_circuits == []


def test_transformer_voltage_rating_on_diagram_does_not_emit_unresolved_circuit() -> None:
    doc = PdfElectricalDocument(
        source_id="diagram-voltage-rating",
        page_count=1,
        texts=(
            PdfTextObservation(
                element_id="t_title",
                page=1,
                text="ELECTRICAL SINGLE LINE DIAGRAM",
                x_pt=400.0,
                y_pt=760.0,
                font_size_pt=14.0,
            ),
            PdfTextObservation(
                element_id="t_volt",
                page=1,
                text="480V-120/208V",
                x_pt=200.0,
                y_pt=500.0,
                font_size_pt=8.0,
            ),
        ),
    )
    model = import_document(doc)
    unresolved_circuits = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    assert unresolved_circuits == []


def test_single_line_and_panel_schedule_pages_skip_homerun_extraction() -> None:
    doc = PdfElectricalDocument(
        source_id="non-plan-circuit-skip",
        page_count=2,
        texts=(
            PdfTextObservation(
                element_id="p1_title_a",
                page=1,
                text="ELECTRICAL SINGLE",
                x_pt=400.0,
                y_pt=760.0,
                font_size_pt=14.0,
            ),
            PdfTextObservation(
                element_id="p1_title_b",
                page=1,
                text="LINE DIAGRAM",
                x_pt=404.0,
                y_pt=744.0,
                font_size_pt=14.0,
            ),
            PdfTextObservation(
                element_id="p1_tag",
                page=1,
                text="F-1",
                x_pt=120.0,
                y_pt=640.0,
                font_size_pt=8.0,
            ),
            PdfTextObservation(
                element_id="p2_title",
                page=2,
                text="PANEL SCHEDULES",
                x_pt=400.0,
                y_pt=760.0,
                font_size_pt=14.0,
            ),
        ),
        vectors=(
            _triangle_arrow("p1_arr", 1, 108.0, 640.0),
            _stem("p1_stem", 1, 108.0, 640.0, 80.0, 640.0),
            _triangle_arrow("p2_arr", 2, 108.0, 640.0),
            _stem("p2_stem", 2, 108.0, 640.0, 80.0, 640.0),
        ),
    )
    model = import_document(doc)
    unresolved_circuits = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    assert unresolved_circuits == []


def test_combined_power_plan_and_reference_single_line_keeps_homerun_extraction() -> None:
    doc = PdfElectricalDocument(
        source_id="combined-plan-and-reference-single-line",
        page_count=1,
        texts=(
            PdfTextObservation(
                element_id="t_plan",
                page=1,
                text="ELECTRICAL POWER PLAN",
                x_pt=400.0,
                y_pt=760.0,
                font_size_pt=14.0,
            ),
            PdfTextObservation(
                element_id="t_ref",
                page=1,
                text="SINGLE LINE DIAGRAM (REFERENCE)",
                x_pt=100.0,
                y_pt=700.0,
                font_size_pt=10.0,
            ),
        ),
        vectors=(
            _triangle_arrow("p1_arr", 1, 108.0, 640.0),
            _stem("p1_stem", 1, 108.0, 640.0, 80.0, 640.0),
        ),
    )
    model = import_document(doc)
    unresolved_circuits = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    assert len(unresolved_circuits) == 1


def test_single_line_diagram_with_incidental_device_still_skips_homerun_extraction() -> None:
    doc = PdfElectricalDocument(
        source_id="single-line-incidental-device",
        page_count=1,
        texts=(
            PdfTextObservation(
                element_id="p1_title_a",
                page=1,
                text="ELECTRICAL SINGLE LINE",
                x_pt=400.0,
                y_pt=760.0,
                font_size_pt=14.0,
            ),
            PdfTextObservation(
                element_id="p1_title_b",
                page=1,
                text="DIAGRAM - DEMO",
                x_pt=400.0,
                y_pt=740.0,
                font_size_pt=14.0,
            ),
            PdfTextObservation(
                element_id="p1_dev",
                page=1,
                text="DUPLEX RECEPTACLE",
                x_pt=200.0,
                y_pt=500.0,
                font_size_pt=8.0,
            ),
            PdfTextObservation(
                element_id="p1_tag",
                page=1,
                text="ELP-6",
                x_pt=120.0,
                y_pt=640.0,
                font_size_pt=8.0,
            ),
        ),
        vectors=(
            _triangle_arrow("p1_arr", 1, 108.0, 640.0),
            _stem("p1_stem", 1, 108.0, 640.0, 80.0, 640.0),
        ),
    )
    model = import_document(doc)
    from oabm.importers.pdf_electrical.importer import _non_plan_circuit_excluded_pages
    assert _non_plan_circuit_excluded_pages(doc.texts, {1}, device_pages={1}) == {1}
    unresolved_circuits = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    assert unresolved_circuits == []
