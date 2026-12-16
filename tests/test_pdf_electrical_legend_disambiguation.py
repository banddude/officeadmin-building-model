from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    DEFAULT_SYMBOL_RULES,
    _classify_semantic_text,
)


def test_leading_sentence_precedence_resolves_trailing_install_notes() -> None:
    label = (
        'TELEVISION OUTLET AT WALL. '
        'INSTALL RECESSED RECEPTACLE AND J-BOX WITH CONDUIT ABOVE GRID.'
    )
    classification, _ranked = _classify_semantic_text(
        label,
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.08,
    )
    assert classification == ('device', 'catv_outlet', 1.0)


def test_power_infeed_junction_box_classifies_as_junction_box_power() -> None:
    label = (
        'CEILING POWER IN-FEED J-BOX FOR MODULAR DESKS. '
        'CONFIRM CIRCUIT QUANTITY PRIOR TO ROUGH-IN.'
    )
    classification, _ranked = _classify_semantic_text(
        label,
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.08,
    )
    assert classification == ('device', 'junction_box_power', 1.0)


def test_floor_mounted_data_and_duplex_box_classifies_as_combination_outlet() -> None:
    label = (
        'RECESSED FLOOR BOX WITH TELE/DATA JACK '
        'AND CONTROLLED DUPLEX OUTLET ASSEMBLY.'
    )
    classification, _ranked = _classify_semantic_text(
        label,
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.08,
    )
    assert classification == ('device', 'combination_outlet', 1.0)


def test_commercial_legend_symbol_rules_classify_unambiguous_labels() -> None:
    cases = [
        ("COMBINATION MOTOR STARTER/DISCONNECT SWITCH, 3P", ("equipment", "motor_starter", 0.98)),
        ("MULTI-OUTLET ASSEMBLY, 20A", ("device", "receptacle", 0.95)),
        ("SURFACE PLUGMOLD STRIP", ("device", "receptacle", 0.95)),
        ("EMERGENCY POWER OFF STATION", ("device", "disconnect", 0.96)),
        ("EPO PUSHBUTTON", ("device", "disconnect", 0.96)),
        ("LOCKABLE TERMINAL CABINET", ("device", "junction_box", 0.92)),
        ("SECURITY ALARM MOTION SENSOR", ("device", "access_control_device", 0.96)),
        ("SECURITY ALARM DOOR CONTACT", ("device", "access_control_device", 0.96)),
        ("SECURITY ALARM PANIC BUTTON", ("device", "access_control_device", 0.96)),
        ("SECURITY ALARM KEYPAD", ("device", "access_control_device", 0.96)),
        ("SECURITY ALARM GLASS BREAK SENSOR", ("device", "access_control_device", 0.96)),
        ("WALL MICROPHONE OUTLET", ("device", "special_purpose_outlet", 0.95)),
    ]
    for label, expected in cases:
        classification, _ranked = _classify_semantic_text(
            label,
            DEFAULT_SYMBOL_RULES,
            ambiguity_margin=0.08,
        )
        assert classification == expected, f"{label!r} -> {classification!r}"


def test_commercial_legend_symbol_rules_preserve_higher_priority_guards() -> None:
    for label, expected_type in [
        ("TERMINAL CABINET PANELBOARD", "panelboard"),
        ("EPO PANELBOARD", "panelboard"),
        ("COMBINATION MICROPHONE OUTLET", "combination_outlet"),
    ]:
        classification, _ranked = _classify_semantic_text(
            label,
            DEFAULT_SYMBOL_RULES,
            ambiguity_margin=0.08,
        )
        assert classification is not None
        assert classification[1] == expected_type, f"{label!r} -> {classification!r}"


def test_text_coded_legend_glyphs_disambiguate_identical_circles() -> None:
    import math
    from oabm.importers.pdf_electrical import (
        ElectricalPdfImporter,
        PdfElectricalDocument,
        PdfTextObservation,
        PdfVectorPathObservation,
    )

    def circle_points(
        cx: float, cy: float, r: float = 5.0, n: int = 16
    ) -> tuple[tuple[float, float], ...]:
        pts = [
            (
                round(cx + r * math.cos(2 * math.pi * i / n), 2),
                round(cy + r * math.sin(2 * math.pi * i / n), 2),
            )
            for i in range(n)
        ]
        pts.append(pts[0])
        return tuple(pts)

    texts = (
        # Page 1: dedicated symbols list with two identical circles distinguished by interior codes
        PdfTextObservation("p1:t0", 1, "E-0.1", 820.0, 40.0),
        PdfTextObservation("p1:t1", 1, "SYMBOLS LIST", 780.0, 90.0),
        PdfTextObservation("p1:t2", 1, "POWER SYMBOLS", 100.0, 500.0),
        PdfTextObservation("p1:t3", 1, "J", 98.5, 468.5),
        PdfTextObservation("p1:t4", 1, "WALL/CEILING MOUNTED JUNCTION BOX", 140.0, 470.0),
        PdfTextObservation("p1:t5", 1, "OS", 96.5, 438.5),
        PdfTextObservation("p1:t6", 1, "CEILING MOUNTED OCCUPANCY SENSOR", 140.0, 440.0),
        # Page 2: plan sheet referencing E-0.1 with one isolated 'J', one wire-touched 'OS', and one bare circle
        PdfTextObservation("p2:t0", 2, "E-2.0", 820.0, 40.0),
        PdfTextObservation("p2:t1", 2, "POWER PLAN", 780.0, 90.0),
        PdfTextObservation("p2:t2", 2, "SEE SYMBOLS ON SHEET E-0.1", 100.0, 520.0),
        PdfTextObservation("p2:t3", 2, "J", 218.5, 318.5),
        PdfTextObservation("p2:t4", 2, "OS", 316.5, 318.5),
    )
    vectors = (
        # Legend prototypes (identical 10x10 circles)
        PdfVectorPathObservation("p1:v1", 1, circle_points(100.0, 470.0), closed=True),
        PdfVectorPathObservation("p1:v2", 1, circle_points(100.0, 440.0), closed=True),
        # Field instances on page 2
        PdfVectorPathObservation("p2:v1", 2, circle_points(220.0, 320.0), closed=True),
        PdfVectorPathObservation("p2:v2", 2, circle_points(320.0, 320.0), closed=False),
        # Long branch wire touching the 'OS' circle so normal glyph clustering drops it
        PdfVectorPathObservation("p2:v3", 2, ((325.0, 320.0), (460.0, 320.0)), closed=False),
        # Bare circle without interior code (must stay unresolved)
        PdfVectorPathObservation("p2:v4", 2, circle_points(220.0, 220.0), closed=True),
    )
    doc = PdfElectricalDocument(
        source_id="fixture:text-coded-legend-circles",
        page_count=2,
        texts=texts,
        vectors=vectors,
    )
    model = ElectricalPdfImporter().import_document(doc)
    device_types = sorted(device.device_type for device in model.electrical_devices)
    assert device_types == ["junction_box", "occupancy_sensor"], device_types
    unresolved_legend = [
        obs
        for obs in model.attributes["pdf_electrical"]["unresolved_observations"]
        if obs.get("kind") == "legend_glyph"
    ]
    assert unresolved_legend == []


def test_annotation_code_matches_generic_junction_box_and_sensor_legend_rows() -> None:
    from oabm.importers.pdf_electrical import (
        PdfSymbolObservation,
        PdfTextObservation,
        PdfVectorPathObservation,
    )
    from oabm.importers.pdf_electrical.importer import (
        _LegendEntry,
        _LegendRegion,
        _annotation_code_legend_match,
        _make_vector_cluster,
    )

    proto = _make_vector_cluster(
        (
            PdfVectorPathObservation(
                "p1:v1",
                1,
                ((0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0), (0.0, 0.0)),
                closed=True,
            ),
        )
    )
    region = _LegendRegion(page=1, method="title-match", confidence=0.98, heading=None, rows=())
    jb_entry = _LegendEntry(
        entity_kind="device",
        canonical_type="junction_box",
        confidence=0.95,
        prototype=proto,
        label=PdfTextObservation("p1:t1", 1, "WALL/CEILING MOUNTED JUNCTION BOX", 100.0, 100.0),
        region=region,
    )
    os_entry = _LegendEntry(
        entity_kind="device",
        canonical_type="occupancy_sensor",
        confidence=0.95,
        prototype=proto,
        label=PdfTextObservation("p1:t2", 1, "CEILING MOUNTED OCCUPANCY SENSOR", 100.0, 80.0),
        region=region,
    )
    entries = (jb_entry, os_entry)

    for code, expected in (("J", "junction_box"), ("JB", "junction_box"), ("OS", "occupancy_sensor"), ("VS", "occupancy_sensor"), ("VC", "occupancy_sensor")):
        sym = PdfSymbolObservation(
            element_id=f"p2:ann:{code}",
            page=2,
            name=code,
            x_pt=200.0,
            y_pt=200.0,
            source_kind="annotation:square",
            metadata={"contents": code},
        )
        matched = _annotation_code_legend_match(sym, entries)
        assert matched is not None
        entry, _diag = matched
        assert entry is not None and entry.canonical_type == expected


def test_ceiling_fan_and_smoke_detector_symbol_rules() -> None:
    """Verify fan and room smoke rules do not collide with duct rules."""
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _classify_semantic_text,
    )

    def _check(label: str, want: str) -> list[dict[str, object]]:
        res, ranked = _classify_semantic_text(
            label,
            DEFAULT_SYMBOL_RULES,
            ambiguity_margin=0.08,
        )
        assert res is not None and (res[0], res[1]) == ("device", want)
        return ranked

    expected_fan = "ceiling_fan"
    expected_smoke = "smoke_detector"
    expected_duct = "duct_smoke_detector"
    _check("CEILING FAN", expected_fan)
    _check("PADDLE FAN", expected_fan)
    _check("SMOKE DETECTOR", expected_smoke)
    duct_ranked = _check("DUCT SMOKE DETECTOR", expected_duct)
    assert "smoke_detector" not in {row["canonical_type"] for row in duct_ranked}
