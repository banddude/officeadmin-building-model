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


def test_multi_symbol_coded_legend_row_registers_co_symbol_variant() -> None:
    """Two coded symbol variants on one ruled legend row should both register
    without the right-hand interior code stealing the left-hand variant."""
    import math
    from oabm.importers.pdf_electrical import (
        PdfElectricalDocument,
        ElectricalPdfImporter,
        PdfTextObservation,
        PdfVectorPathObservation,
    )

    def _circle(eid: str, cx: float, cy: float, r: float = 4.5) -> PdfVectorPathObservation:
        pts = tuple(
            (cx + r * math.cos(2 * math.pi * k / 16), cy + r * math.sin(2 * math.pi * k / 16))
            for k in range(16)
        )
        return PdfVectorPathObservation(
            element_id=eid, page=1, points_pt=pts, closed=True
        )

    def _wall_jbox(prefix: str, cx: float, cy: float) -> list[PdfVectorPathObservation]:
        return [
            _circle(f"{prefix}c", cx, cy, 4.5),
            PdfVectorPathObservation(
                element_id=f"{prefix}s",
                page=1,
                points_pt=((cx - 9.0, cy), (cx - 4.5, cy)),
                closed=False,
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}w",
                page=1,
                points_pt=((cx - 9.0, cy - 4.5), (cx - 9.0, cy + 4.5)),
                closed=False,
            ),
        ]

    def _duplex(prefix: str, cx: float, cy: float) -> list[PdfVectorPathObservation]:
        return [
            _circle(f"{prefix}c", cx, cy, 4.5),
            PdfVectorPathObservation(
                element_id=f"{prefix}p1",
                page=1,
                points_pt=((cx - 7.5, cy - 1.8), (cx + 2.5, cy - 1.8)),
                closed=False,
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}p2",
                page=1,
                points_pt=((cx - 7.5, cy + 1.8), (cx + 2.5, cy + 1.8)),
                closed=False,
            ),
        ]

    # Sheet border + ruled legend frame on the left side of page 1
    sheet_border = PdfVectorPathObservation(
        element_id="p1:sheet_border",
        page=1,
        points_pt=((0.0, 0.0), (1200.0, 0.0), (1200.0, 800.0), (0.0, 800.0)),
        closed=True,
    )
    frame = PdfVectorPathObservation(
        element_id="p1:frame",
        page=1,
        points_pt=((20.0, 200.0), (360.0, 200.0), (360.0, 420.0), (20.0, 420.0)),
        closed=True,
    )
    vectors = [
        sheet_border,
        frame,
        # Row 1: two coded J variants side by side (wall-mounted left, ceiling-mounted right)
        *_wall_jbox("p1:leg_jw_", 45.0, 270.0),
        _circle("p1:leg_jc", 75.0, 270.0, 4.5),
        # Row 2: uncoded duplex receptacle
        *_duplex("p1:leg_dup_", 75.0, 240.0),
        # Row 3: coded ceiling sensor so legend has >= 3 rows
        _circle("p1:leg_os", 75.0, 215.0, 4.5),
        # Field devices on the right side of page 1
        *_wall_jbox("p1:fld_jw_", 620.0, 270.0),
        *_duplex("p1:fld_dup_", 620.0, 210.0),
    ]
    texts = [
        PdfTextObservation(element_id="p1:h1", page=1, text="ELECTRICAL SYMBOL LEGEND", x_pt=30.0, y_pt=380.0, font_size_pt=10.0),
        PdfTextObservation(element_id="p1:t_jw", page=1, text="J", x_pt=45.0, y_pt=270.0, font_size_pt=6.0),
        PdfTextObservation(element_id="p1:t_jc", page=1, text="J", x_pt=75.0, y_pt=270.0, font_size_pt=6.0),
        PdfTextObservation(element_id="p1:l_jb", page=1, text="JUNCTION BOX", x_pt=100.0, y_pt=270.0, font_size_pt=8.0),
        PdfTextObservation(element_id="p1:l_dup", page=1, text="DUPLEX RECEPTACLE", x_pt=100.0, y_pt=240.0, font_size_pt=8.0),
        PdfTextObservation(element_id="p1:t_os", page=1, text="OS", x_pt=75.0, y_pt=215.0, font_size_pt=6.0),
        PdfTextObservation(element_id="p1:l_os", page=1, text="OCCUPANCY SENSOR", x_pt=100.0, y_pt=215.0, font_size_pt=8.0),
        # Field interior code for the wall-mounted junction box
        PdfTextObservation(element_id="p1:fld_t_jw", page=1, text="J", x_pt=620.0, y_pt=270.0, font_size_pt=6.0),
    ]
    doc = PdfElectricalDocument(
        source_id="synthetic:co-symbol-legend",
        page_count=1,
        texts=tuple(texts),
        vectors=tuple(vectors),
    )
    bm = ElectricalPdfImporter().import_document(doc)
    types = sorted(d.device_type for d in bm.electrical_devices)
    expected_jb = "junction_box"
    expected_dup = "receptacle_duplex"
    assert types == sorted([expected_jb, expected_dup]), f"got {types}"


def test_coded_field_cluster_excludes_uncoded_legend_prototypes() -> None:
    """A field cluster carrying a known legend interior code must not match an
    uncoded legend prototype of another device type, while an unknown tag not
    in the legend's coded entries still matches uncoded prototypes."""
    import math
    from oabm.importers.pdf_electrical import (
        PdfElectricalDocument,
        ElectricalPdfImporter,
        PdfTextObservation,
        PdfVectorPathObservation,
    )

    def _circle(eid: str, cx: float, cy: float, r: float = 4.5) -> PdfVectorPathObservation:
        pts = tuple(
            (cx + r * math.cos(2 * math.pi * k / 16), cy + r * math.sin(2 * math.pi * k / 16))
            for k in range(16)
        )
        return PdfVectorPathObservation(
            element_id=eid, page=1, points_pt=pts, closed=True
        )

    def _duplex(prefix: str, cx: float, cy: float) -> list[PdfVectorPathObservation]:
        return [
            _circle(f"{prefix}c", cx, cy, 4.5),
            PdfVectorPathObservation(
                element_id=f"{prefix}p1",
                page=1,
                points_pt=((cx - 7.5, cy - 1.8), (cx + 2.5, cy - 1.8)),
                closed=False,
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}p2",
                page=1,
                points_pt=((cx - 7.5, cy + 1.8), (cx + 2.5, cy + 1.8)),
                closed=False,
            ),
        ]

    sheet_border = PdfVectorPathObservation(
        element_id="p1:sheet_border",
        page=1,
        points_pt=((0.0, 0.0), (1200.0, 0.0), (1200.0, 800.0), (0.0, 800.0)),
        closed=True,
    )
    frame = PdfVectorPathObservation(
        element_id="p1:frame",
        page=1,
        points_pt=((20.0, 200.0), (360.0, 200.0), (360.0, 420.0), (20.0, 420.0)),
        closed=True,
    )
    vectors = [
        sheet_border,
        frame,
        _circle("p1:leg_jc", 75.0, 270.0, 4.5),
        *_duplex("p1:leg_dup_", 75.0, 240.0),
        _circle("p1:leg_os", 75.0, 215.0, 4.5),
        # Distorted J-coded field glyph that geometrically resembles a duplex
        *_duplex("p1:fld_j_distorted_", 620.0, 270.0),
        # Clean uncoded duplex receptacle
        *_duplex("p1:fld_dup_", 620.0, 230.0),
        # Duplex receptacle with an unknown interior tag not in legend codes
        *_duplex("p1:fld_dup_tag_", 620.0, 190.0),
    ]
    texts = [
        PdfTextObservation(element_id="p1:h1", page=1, text="ELECTRICAL SYMBOL LEGEND", x_pt=30.0, y_pt=380.0, font_size_pt=10.0),
        PdfTextObservation(element_id="p1:t_jc", page=1, text="J", x_pt=75.0, y_pt=270.0, font_size_pt=6.0),
        PdfTextObservation(element_id="p1:l_jb", page=1, text="JUNCTION BOX", x_pt=100.0, y_pt=270.0, font_size_pt=8.0),
        PdfTextObservation(element_id="p1:l_dup", page=1, text="DUPLEX RECEPTACLE", x_pt=100.0, y_pt=240.0, font_size_pt=8.0),
        PdfTextObservation(element_id="p1:t_os", page=1, text="OS", x_pt=75.0, y_pt=215.0, font_size_pt=6.0),
        PdfTextObservation(element_id="p1:l_os", page=1, text="OCCUPANCY SENSOR", x_pt=100.0, y_pt=215.0, font_size_pt=8.0),
        PdfTextObservation(element_id="p1:fld_t_j", page=1, text="J", x_pt=620.0, y_pt=270.0, font_size_pt=6.0),
        PdfTextObservation(element_id="p1:fld_t_x1", page=1, text="X1", x_pt=620.0, y_pt=190.0, font_size_pt=6.0),
    ]
    doc = PdfElectricalDocument(
        source_id="synthetic:coded-cluster-excludes-uncoded",
        page_count=1,
        texts=tuple(texts),
        vectors=tuple(vectors),
    )
    bm = ElectricalPdfImporter().import_document(doc)
    types = sorted(d.device_type for d in bm.electrical_devices)
    expected_dup = "receptacle_duplex"
    assert types == [expected_dup, expected_dup], f"got {types}"


def test_daylight_sensor_horn_strobe_and_wap_legend_and_code_rules() -> None:
    """Photo cells / daylight sensors, horn/strobes, and wireless access points
    classify unambiguously and match PC / HS / WAP annotation codes."""
    from oabm.importers.pdf_electrical import (
        PdfSymbolObservation,
        PdfTextObservation,
        PdfVectorPathObservation,
    )
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _LegendEntry,
        _LegendRegion,
        _annotation_code_legend_match,
        _classify_semantic_text,
        _make_vector_cluster,
    )

    expected_pc = "daylight_sensor"
    expected_hs = "horn_strobe"
    expected_wap = "wap"

    for label, expected in (
        ("CEILING PHOTO CELL", expected_pc),
        ("DAYLIGHT SENSOR", expected_pc),
        ("WALL HORN/STROBE", expected_hs),
        ("CEILING WIRELESS ACCESS POINT", expected_wap),
    ):
        cls, _ = _classify_semantic_text(label, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)
        assert cls is not None and cls[1] == expected, f"{label} -> {cls}"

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
    entries = [
        _LegendEntry("device", expected_pc, 0.95, proto, PdfTextObservation(element_id="p1:l1", page=1, text="DAYLIGHT SENSOR", x_pt=20.0, y_pt=30.0), region),
        _LegendEntry("device", expected_hs, 0.95, proto, PdfTextObservation(element_id="p1:l2", page=1, text="HORN/STROBE", x_pt=20.0, y_pt=20.0), region),
        _LegendEntry("device", expected_wap, 0.95, proto, PdfTextObservation(element_id="p1:l3", page=1, text="WIRELESS ACCESS POINT", x_pt=20.0, y_pt=10.0), region),
    ]
    for code, expected in (("PC", expected_pc), ("HS", expected_hs), ("WAP", expected_wap)):
        sym = PdfSymbolObservation(element_id=f"p1:s_{code}", page=1, name=code, x_pt=200.0, y_pt=200.0, source_kind="annotation:square", metadata={"contents": code})
        res = _annotation_code_legend_match(sym, entries)
        assert res is not None and res[0] is not None and res[0].canonical_type == expected, f"{code} -> {res}"


def test_ruled_frame_co_symbol_requires_shared_interior_code() -> None:
    """An uncoded legend row inside a ruled frame must not register an adjacent
    uncoded cluster to its left as a co-symbol prototype."""
    from oabm.importers.pdf_electrical import (
        ElectricalPdfImporter,
        PdfElectricalDocument,
        PdfTextObservation,
        PdfVectorPathObservation,
    )

    def _rect(eid: str, x0: float, y0: float, x1: float, y1: float) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)),
            closed=True,
        )

    def _triangle(eid: str, x0: float, y0: float, w: float, h: float) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((x0, y0), (x0 + w, y0), (x0 + w / 2.0, y0 + h), (x0, y0)),
            closed=True,
        )

    vectors = [
        # Ruled legend frame
        _rect("p1:v_frame", 10.0, 10.0, 260.0, 140.0),
        # Row 1: uncoded square prototype for RECESSED DOWNLIGHT, plus a stray uncoded triangle to its left
        _triangle("p1:v_stray", 20.0, 90.0, 10.0, 10.0),
        _rect("p1:v_lum_proto", 50.0, 90.0, 62.0, 102.0),
        # Row 2: uncoded DUPLEX RECEPTACLE prototype (diamond/circle-like 5-pt polygon)
        PdfVectorPathObservation(
            element_id="p1:v_rec_proto",
            page=1,
            points_pt=((50.0, 50.0), (62.0, 50.0), (65.0, 56.0), (56.0, 62.0), (47.0, 56.0), (50.0, 50.0)),
            closed=True,
        ),
        # Field instances: one genuine luminaire square, one triangle matching the stray cluster
        _rect("p1:v_field_lum", 400.0, 300.0, 412.0, 312.0),
        _triangle("p1:v_field_stray", 460.0, 300.0, 10.0, 10.0),
    ]
    texts = [
        PdfTextObservation(element_id="p1:t_hdr", page=1, text="ELECTRICAL LEGEND", x_pt=20.0, y_pt=126.0),
        PdfTextObservation(element_id="p1:t_r1", page=1, text="RECESSED DOWNLIGHT", x_pt=75.0, y_pt=95.0),
        PdfTextObservation(element_id="p1:t_r2", page=1, text="DUPLEX RECEPTACLE", x_pt=75.0, y_pt=55.0),
    ]
    doc = PdfElectricalDocument(
        source_id="synthetic_co_symbol_uncoded.pdf",
        page_count=1,
        texts=tuple(texts),
        vectors=tuple(vectors),
    )
    bm = ElectricalPdfImporter().import_document(doc)
    # Only the genuine luminaire square should match; the stray triangle must NOT be registered as luminaire
    types = [d.device_type for d in bm.electrical_devices]
    assert types == ["luminaire"], f"expected single luminaire, got {types}"


def test_numeric_only_annotation_code_does_not_match_legend_prose_numbers() -> None:
    """Pure numeric annotation codes (e.g. a 3-way switch subscript '3') must
    not match incidental numbers inside a legend row description."""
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
                "p1:v_num_proto",
                1,
                ((0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0), (0.0, 0.0)),
                closed=True,
            ),
        )
    )
    region = _LegendRegion(page=1, method="title-match", confidence=0.98, heading=None, rows=())
    entries = [
        _LegendEntry(
            "device",
            "luminaire",
            0.95,
            proto,
            PdfTextObservation(
                element_id="p1:l_num",
                page=1,
                text="4 FT LINEAR LED FIXTURE, 3 LAMP",
                x_pt=20.0,
                y_pt=30.0,
            ),
            region,
        ),
    ]
    for numeric_code in ("3", "4"):
        sym = PdfSymbolObservation(
            element_id=f"p1:s_{numeric_code}",
            page=1,
            name="/Square",
            x_pt=200.0,
            y_pt=200.0,
            source_kind="annotation:square",
            metadata={"contents": numeric_code},
        )
        assert _annotation_code_legend_match(sym, entries) is None

    # Alphanumeric / alphabetic codes still match verbatim
    led_sym = PdfSymbolObservation(
        element_id="p1:s_led",
        page=1,
        name="/Square",
        x_pt=200.0,
        y_pt=200.0,
        source_kind="annotation:square",
        metadata={"contents": "LED"},
    )
    matched = _annotation_code_legend_match(led_sym, entries)
    assert matched is not None and matched[0] is not None and matched[0].canonical_type == "luminaire"


def test_direct_circuit_tag_resolves_clear_proximity_dominant_device() -> None:
    """A direct circuit tag sitting immediately beside one powered device resolves
    when the next-nearest powered device is at least 2x and 18 pt farther away,
    while genuinely close pairs still fail closed as ambiguous."""
    from oabm.importers.pdf_electrical import (
        ElectricalPdfImporter,
        PdfElectricalDocument,
        PdfTextObservation,
        PdfVectorPathObservation,
    )

    def _rect(eid: str, x0: float, y0: float, x1: float, y1: float) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)),
            closed=True,
        )

    def _tri(eid: str, x0: float, y0: float) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((x0, y0), (x0 + 10.0, y0), (x0 + 5.0, y0 + 10.0), (x0, y0)),
            closed=True,
        )

    vectors = [
        # Legend frame with 2 rows (DUPLEX RECEPTACLE + DATA OUTLET)
        _rect("p1:v_frame", 10.0, 10.0, 240.0, 130.0),
        _rect("p1:v_rec_proto", 30.0, 80.0, 42.0, 92.0),
        _tri("p1:v_data_proto", 30.0, 40.0),
        # Pair 1: dominant proximity (15 pt vs 52 pt from tag LP-1 at (321, 306))
        _rect("p1:v_dev1", 300.0, 300.0, 312.0, 312.0),
        _rect("p1:v_dev2", 367.0, 300.0, 379.0, 312.0),
        # Pair 2: genuinely ambiguous (18 pt vs 28 pt from tag LP-3 at (524, 306))
        _rect("p1:v_dev3", 500.0, 300.0, 512.0, 312.0),
        _rect("p1:v_dev4", 546.0, 300.0, 558.0, 312.0),
    ]
    texts = [
        PdfTextObservation(element_id="p1:t_hdr", page=1, text="ELECTRICAL LEGEND", x_pt=20.0, y_pt=114.0),
        PdfTextObservation(element_id="p1:t_rec", page=1, text="DUPLEX RECEPTACLE", x_pt=60.0, y_pt=86.0),
        PdfTextObservation(element_id="p1:t_data", page=1, text="DATA OUTLET", x_pt=60.0, y_pt=45.0),
        PdfTextObservation(element_id="p1:t_panel", page=1, text="PANEL LP", x_pt=650.0, y_pt=600.0),
        PdfTextObservation(element_id="p1:t_tag1", page=1, text="LP-1", x_pt=321.0, y_pt=306.0),
        PdfTextObservation(element_id="p1:t_tag3", page=1, text="LP-3", x_pt=524.0, y_pt=306.0),
    ]
    doc = PdfElectricalDocument(
        source_id="synthetic:direct-tag-proximity-dominance",
        page_count=1,
        texts=tuple(texts),
        vectors=tuple(vectors),
    )
    bm = ElectricalPdfImporter().import_document(doc)
    assert [c.circuit_number for c in bm.circuits] == ["1"], (
        f"devs={len(bm.electrical_devices)}, eq={len(bm.electrical_equipment)}, "
        f"ckts={bm.circuits}, unres={bm.attributes['pdf_electrical']['unresolved_circuits']}"
    )
    unresolved = bm.attributes["pdf_electrical"]["unresolved_circuits"]
    assert any(
        row.get("source_text") == "LP-3"
        and row.get("reason_code") == "ambiguous_device_association"
        for row in unresolved
    )
