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


def test_stacked_equipment_rating_lines_handle_bus_shx_phase_aic_nema_and_stepdown() -> None:
    doc = _doc(
        PdfTextObservation(element_id="t1", page=1, text="DISTRIBUTION BOARD 'DB1'", x_pt=100.0, y_pt=300.0),
        PdfTextObservation(element_id="t2", page=1, text="600A BUS, 480/277V, 30, 4W", x_pt=100.0, y_pt=287.0),
        PdfTextObservation(element_id="t3", page=1, text="42,000 AIC, NEMA 3R", x_pt=100.0, y_pt=275.0),
        PdfTextObservation(element_id="t4", page=1, text="XFMR 'T1'", x_pt=280.0, y_pt=300.0),
        PdfTextObservation(element_id="t5", page=1, text="300KVA", x_pt=280.0, y_pt=288.0),
        PdfTextObservation(element_id="t6", page=1, text="4160, 30, 3W", x_pt=280.0, y_pt=276.0),
        PdfTextObservation(element_id="t7", page=1, text="480/277V, 30, 4W", x_pt=280.0, y_pt=263.0),
        PdfTextObservation(element_id="t8", page=1, text="NEMA 3R", x_pt=280.0, y_pt=251.0),
        PdfTextObservation(element_id="t9", page=1, text="XFMR 'T2'", x_pt=440.0, y_pt=300.0),
        PdfTextObservation(element_id="t10", page=1, text="750VA", x_pt=440.0, y_pt=288.0),
        PdfTextObservation(element_id="t11", page=1, text="277-120V", x_pt=440.0, y_pt=276.0),
        PdfTextObservation(element_id="t12", page=1, text="NEMA 3R", x_pt=440.0, y_pt=264.0),
        PdfTextObservation(element_id="t13", page=1, text="PANEL 'P2'", x_pt=600.0, y_pt=300.0),
        PdfTextObservation(element_id="t14", page=1, text="100A MCB, 208/120V, 3P, 4W", x_pt=600.0, y_pt=288.0),
    )
    model = import_document(doc)
    by_name = {eq.name: eq for eq in model.electrical_equipment}

    assert set(by_name) == {"DB1", "T1", "T2", "P2"}
    assert by_name["DB1"].rated_voltage_v == 480.0
    assert by_name["DB1"].system == "480/277V-3ph"
    assert "t3" in by_name["DB1"].attributes["pdf_electrical"]["source_element_ids"]

    assert by_name["T1"].rated_voltage_v == 480.0
    assert by_name["T1"].system == "480/277V-3ph"
    assert "t8" in by_name["T1"].attributes["pdf_electrical"]["source_element_ids"]

    assert by_name["T2"].rated_voltage_v == 120.0
    assert by_name["T2"].system == "120V"
    assert "t12" in by_name["T2"].attributes["pdf_electrical"]["source_element_ids"]

    assert by_name["P2"].rated_voltage_v == 208.0
    assert by_name["P2"].system == "208/120V-3ph"


def test_kilovolt_and_fault_current_paired_shx_phase_ratings():
    from oabm.importers.pdf_electrical.importer import (
        _extract_voltage,
        _is_pure_equipment_rating_line,
    )

    assert _is_pure_equipment_rating_line("5KV")
    assert _is_pure_equipment_rating_line("13.8KV")
    assert _is_pure_equipment_rating_line("4.16/2.4KV")
    assert _is_pure_equipment_rating_line("30, 14KA")
    assert not _is_pure_equipment_rating_line("30, SEE NOTE 1")

    assert _extract_voltage(["HIGH VOLTAGE SWITCH 'SW-1'", "5KV"]) == (5000.0, "5KV")
    assert _extract_voltage(["4.16/2.4KV", "3PH, 4W"]) == (4160.0, "4.16/2.4KV-3ph")
    assert _extract_voltage(["100A", "480/277V,", "30, 14KA", "NEMA 3R"]) == (
        480.0,
        "480/277V-3ph",
    )
    assert _extract_voltage(["100KVA"]) == (None, None)


def test_tabular_phase_wire_and_panel_schedule_header_voltage_inheritance():
    from oabm.importers.pdf_electrical.importer import _extract_voltage

    assert _extract_voltage(["VOLTAGE 120/ 208 V", "PHASE WIRE 3 4"]) == (
        208.0,
        "120/208V-3ph",
    )
    assert _extract_voltage(["480/277V", "PHASE: 3"]) == (
        480.0,
        "480/277V-3ph",
    )
    assert _extract_voltage(["208/120V", "PHASE 2 OF PROJECT"]) == (
        208.0,
        "208/120V",
    )

    # Synthetic panelboard with no rating adjacent to its tag inherits voltage/system
    # from its confirmed panel schedule header without bleeding from an adjacent schedule.
    doc = _doc(
        PdfTextObservation(element_id="h1", page=1, text="PANEL 'LP1'", x_pt=100.0, y_pt=500.0),
        PdfTextObservation(element_id="v1", page=1, text="VOLTAGE 120/ 208 V", x_pt=420.0, y_pt=500.0),
        PdfTextObservation(element_id="p1", page=1, text="PHASE WIRE 3 4", x_pt=420.0, y_pt=460.0),
        PdfTextObservation(element_id="hdr1", page=1, text="CKT DESCRIPTION TRIP POLES CKT", x_pt=100.0, y_pt=420.0),
        PdfTextObservation(element_id="r1", page=1, text="1 LIGHTING 20 1 2", x_pt=100.0, y_pt=400.0),
        PdfTextObservation(element_id="r2", page=1, text="3 RECEPTACLES 20 1 4", x_pt=100.0, y_pt=385.0),
        PdfTextObservation(element_id="r3", page=1, text="5 SPARE 20 1 6", x_pt=100.0, y_pt=370.0),
        # Second adjacent panel schedule to the right with a different voltage
        PdfTextObservation(element_id="h2", page=1, text="PANEL 'HP1'", x_pt=600.0, y_pt=500.0),
        PdfTextObservation(element_id="v2", page=1, text="VOLTAGE 480/277 V", x_pt=900.0, y_pt=500.0),
        PdfTextObservation(element_id="p2", page=1, text="PHASE WIRE 3 4", x_pt=900.0, y_pt=460.0),
        PdfTextObservation(element_id="hdr2", page=1, text="CKT DESCRIPTION TRIP POLES CKT", x_pt=600.0, y_pt=420.0),
        PdfTextObservation(element_id="r4", page=1, text="1 MOTOR 30 3 2", x_pt=600.0, y_pt=400.0),
        PdfTextObservation(element_id="r5", page=1, text="3 HVAC 40 3 4", x_pt=600.0, y_pt=385.0),
        PdfTextObservation(element_id="r6", page=1, text="5 SPARE 20 1 6", x_pt=600.0, y_pt=370.0),
    )
    model = import_document(doc)
    by_name = {eq.name: eq for eq in model.electrical_equipment}
    assert by_name["LP1"].rated_voltage_v == 208.0
    assert by_name["LP1"].system == "120/208V-3ph"
    assert by_name["HP1"].rated_voltage_v == 480.0
    assert by_name["HP1"].system == "480/277V-3ph"
