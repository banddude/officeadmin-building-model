"""Tests for stacked equipment rating lines and inline (E)/(N)/(R) status prefixes."""

from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    PdfElectricalDocument,
    PdfTextObservation,
    import_document,
)


def _doc(*texts: PdfTextObservation) -> PdfElectricalDocument:
    return PdfElectricalDocument(
        source_id="sha256:synthetic-equipment-ratings",
        page_count=1,
        texts=texts,
        symbols=(),
        vectors=(),
    )


def test_stacked_equipment_rating_lines_populate_voltage_and_system() -> None:
    doc = _doc(
        PdfTextObservation(element_id="t1", page=1, text="(E)PNL P1", x_pt=100.0, y_pt=300.0),
        PdfTextObservation(element_id="t2", page=1, text="225AMP", x_pt=104.0, y_pt=289.0),
        PdfTextObservation(element_id="t3", page=1, text="480Y/277V", x_pt=101.0, y_pt=278.0),
        PdfTextObservation(element_id="t4", page=1, text='XFMR "X1"', x_pt=240.0, y_pt=300.0),
        PdfTextObservation(element_id="t5", page=1, text="75KVA", x_pt=240.0, y_pt=289.0),
        PdfTextObservation(element_id="t6", page=1, text="480:208Y/120V,", x_pt=240.0, y_pt=278.0),
        PdfTextObservation(element_id="t7", page=1, text="3PH, 4W,", x_pt=240.0, y_pt=267.0),
    )
    model = import_document(doc)
    by_name = {eq.name: eq for eq in model.electrical_equipment}

    assert set(by_name) == {"P1", "X1"}
    assert by_name["P1"].rated_voltage_v == 480.0
    assert by_name["P1"].system == "480Y/277V"
    assert by_name["X1"].rated_voltage_v == 208.0
    assert by_name["X1"].system == "208Y/120V-3ph"


def test_inline_status_prefix_resolves_against_sheet_legend_and_fails_closed_without_legend() -> None:
    doc_with_legend = _doc(
        PdfTextObservation(element_id="l1", page=1, text="(E) - EXISTING TO REMAIN", x_pt=40.0, y_pt=500.0),
        PdfTextObservation(element_id="l2", page=1, text="(N) - NEW", x_pt=40.0, y_pt=485.0),
        PdfTextObservation(element_id="t1", page=1, text="(E)PNL P1", x_pt=120.0, y_pt=300.0),
        PdfTextObservation(element_id="t2", page=1, text="(N)PNL P2", x_pt=260.0, y_pt=300.0),
    )
    model_with_legend = import_document(doc_with_legend)
    by_name = {eq.name: eq.attributes["pdf_electrical"] for eq in model_with_legend.electrical_equipment}
    assert by_name["P1"]["scope_status"] == "existing_to_remain"
    assert by_name["P1"]["scope_marker"] == "E"
    assert by_name["P2"]["scope_status"] == "new"
    assert by_name["P2"]["scope_marker"] == "N"

    doc_without_legend = _doc(
        PdfTextObservation(element_id="t1", page=1, text="(E)PNL P1", x_pt=120.0, y_pt=300.0),
    )
    model_without_legend = import_document(doc_without_legend)
    attrs = model_without_legend.electrical_equipment[0].attributes["pdf_electrical"]
    assert attrs["scope_status"] == "unresolved"
    assert attrs["scope_reason"] == "scope_marker_undefined"
    assert attrs["scope_marker"] == "E"


def test_distant_or_prose_lines_are_not_attached_as_equipment_ratings() -> None:
    doc = _doc(
        PdfTextObservation(element_id="t1", page=1, text="PANEL P1", x_pt=100.0, y_pt=300.0),
        PdfTextObservation(element_id="t2", page=1, text="SEE NOTE 480V REQUIREMENT", x_pt=100.0, y_pt=289.0),
        PdfTextObservation(element_id="t3", page=1, text="208Y/120V", x_pt=100.0, y_pt=200.0),
    )
    model = import_document(doc)
    assert len(model.electrical_equipment) == 1
    assert model.electrical_equipment[0].rated_voltage_v is None
