from __future__ import annotations

from oabm.importers.pdf_electrical import (
    PdfElectricalDocument,
    PdfTextObservation,
    PdfVectorPathObservation,
)
from oabm.importers.pdf_electrical.importer import (
    _coincident_symbol_stroke_ids,
    _is_explicit_circuit_annotation,
    _homerun_arrowhead_apex,
    _is_keynote_callout_cycle,
    _is_symmetric_isosceles_arrowhead,
    _legend_fixture_type_tag_text_ids,
    _right_title_block_x_by_page,
    _shx_letter_a_arrowhead_ids,
    _shx_text_run_arrowhead_ids,
    import_document,
)


def test_is_explicit_circuit_annotation_rejects_street_and_highway_addresses() -> None:
    recognized = {"LP", "H1", "MDP"}
    assert not _is_explicit_circuit_annotation("I-405/MAIN AVE.", recognized_panels=recognized)
    assert not _is_explicit_circuit_annotation("US-101/OAK BLVD.", recognized_panels=recognized)
    assert not _is_explicit_circuit_annotation("SR-91/PINE ST.", recognized_panels=recognized)
    assert not _is_explicit_circuit_annotation("CA-1/COAST HWY.", recognized_panels=recognized)
    assert _is_explicit_circuit_annotation("LP-1", recognized_panels=recognized)
    assert _is_explicit_circuit_annotation("H1-2,4", recognized_panels=recognized)
    assert _is_explicit_circuit_annotation("RP-3", recognized_panels=recognized)
    assert _is_explicit_circuit_annotation("I-1", recognized_panels={"I"})


def test_right_title_block_x_by_page_requires_large_sheet_cues_and_no_panel_tags() -> None:
    texts = (
        PdfTextObservation(page=1, x_pt=100.0, y_pt=100.0, text="FLOOR PLAN", element_id="p1:text:1"),
        PdfTextObservation(page=1, x_pt=2700.0, y_pt=1800.0, text="SHEET NUMBER: E101", element_id="p1:text:2"),
        PdfTextObservation(page=1, x_pt=2700.0, y_pt=1700.0, text="DRAWN BY: AB", element_id="p1:text:3"),
        PdfTextObservation(page=1, x_pt=3024.0, y_pt=2160.0, text="ISSUE DATE", element_id="p1:text:4"),
    )
    vectors = (
        PdfVectorPathObservation(
            page=1,
            points_pt=((0.0, 0.0), (3024.0, 0.0), (3024.0, 2160.0), (0.0, 2160.0)),
            closed=True,
            element_id="p1:vector:1",
        ),
    )
    doc = PdfElectricalDocument(
        source_id="synthetic-sheet",
        page_count=1,
        texts=texts,
        vectors=vectors,
    )

    cutoffs = _right_title_block_x_by_page(doc, texts, {"LP"}, (1,))
    assert 1 in cutoffs
    assert 2670.0 <= cutoffs[1] <= 2700.0

    # If a recognized panel/circuit tag sits inside the right band, do not exclude it.
    texts_with_panel = texts + (
        PdfTextObservation(page=1, x_pt=2750.0, y_pt=900.0, text="LP-1", element_id="p1:text:5"),
    )
    assert _right_title_block_x_by_page(doc, texts_with_panel, {"LP"}, (1,)) == {}

    # Small synthetic sheets (< 1000pt wide) are not excluded.
    small_doc = PdfElectricalDocument(
        source_id="synthetic-small",
        page_count=1,
        texts=(
            PdfTextObservation(page=1, x_pt=540.0, y_pt=300.0, text="SHEET NUMBER: E1", element_id="p1:text:1"),
            PdfTextObservation(page=1, x_pt=540.0, y_pt=260.0, text="DRAWN BY: AB", element_id="p1:text:2"),
        ),
        vectors=(),
    )
    assert _right_title_block_x_by_page(small_doc, small_doc.texts, {"LP"}, (1,)) == {}


def test_right_title_block_excludes_untagged_logo_shape_devices() -> None:
    """Shape-matched graphics inside a right-edge title block must not emit devices."""
    def _duplex_symbol(prefix: str, cx: float, cy: float) -> list[PdfVectorPathObservation]:
        r = 6.0
        pts = [
            (cx + r, cy),
            (cx, cy + r),
            (cx - r, cy),
            (cx, cy - r),
            (cx + r, cy),
        ]
        return [
            PdfVectorPathObservation(
                element_id=f"p1:vector:{prefix}_ring",
                page=1,
                points_pt=tuple(pts),
                closed=True,
            ),
            PdfVectorPathObservation(
                element_id=f"p1:vector:{prefix}_bar1",
                page=1,
                points_pt=((cx - 3.0, cy - 2.0), (cx + 3.0, cy - 2.0)),
                closed=False,
            ),
            PdfVectorPathObservation(
                element_id=f"p1:vector:{prefix}_bar2",
                page=1,
                points_pt=((cx - 3.0, cy + 2.0), (cx + 3.0, cy + 2.0)),
                closed=False,
            ),
        ]

    doc = PdfElectricalDocument(
        source_id="synthetic-title-block-logo-devices",
        page_count=1,
        texts=(
            PdfTextObservation("p1:text:0001", 1, "ELECTRICAL SYMBOL LEGEND", 150.0, 1700.0),
            PdfTextObservation("p1:text:0002", 1, "DUPLEX RECEPTACLE", 210.0, 1650.0),
            PdfTextObservation("p1:text:0003", 1, "SHEET NUMBER", 2750.0, 200.0),
            PdfTextObservation("p1:text:0004", 1, "DRAWN BY", 2750.0, 260.0),
            PdfTextObservation("p1:text:0005", 1, "NORTH", 2750.0, 500.0),
            PdfTextObservation("p1:text:0006", 1, "E1.0", 2950.0, 150.0),
        ),
        vectors=(
            *_duplex_symbol("legend", 160.0, 1650.0),
            *_duplex_symbol("plan1", 800.0, 900.0),
            *_duplex_symbol("plan2", 1100.0, 900.0),
            *_duplex_symbol("logo1", 2820.0, 620.0),
        ),
    )

    model = import_document(doc)
    positions = sorted(
        round(d.attributes["pdf_electrical"]["source_position_pt"]["x"], 1)
        for d in model.electrical_devices
    )
    assert positions == [800.0, 1100.0]
def test_coincident_symbol_stroke_ids_finds_duplicate_symbol_segments() -> None:
    sym_seg = PdfVectorPathObservation(
        page=1,
        points_pt=((100.0, 200.0), (120.0, 200.0)),
        closed=False,
        element_id="p1:vector:sym1",
    )
    dup_fwd = PdfVectorPathObservation(
        page=1,
        points_pt=((100.4, 200.2), (119.8, 200.1)),
        closed=False,
        element_id="p1:vector:dup_fwd",
    )
    dup_rev = PdfVectorPathObservation(
        page=1,
        points_pt=((120.0, 199.9), (100.1, 200.3)),
        closed=False,
        element_id="p1:vector:dup_rev",
    )
    nearby_wire = PdfVectorPathObservation(
        page=1,
        points_pt=((120.0, 200.0), (180.0, 200.0)),
        closed=False,
        element_id="p1:vector:wire",
    )
    other_page = PdfVectorPathObservation(
        page=2,
        points_pt=((100.0, 200.0), (120.0, 200.0)),
        closed=False,
        element_id="p2:vector:dup_other_page",
    )
    matched = _coincident_symbol_stroke_ids(
        (sym_seg, dup_fwd, dup_rev, nearby_wire, other_page),
        {"p1:vector:sym1"},
    )
    assert matched == {"p1:vector:dup_fwd", "p1:vector:dup_rev"}


def test_is_keynote_callout_cycle_matches_small_numbered_bubbles_only() -> None:
    # Open 4-segment diamond + leader tail enclosing keynote "4"
    diamond = (
        PdfVectorPathObservation(page=1, points_pt=((100.0, 110.0), (110.0, 120.0)), closed=False, element_id="p1:v1"),
        PdfVectorPathObservation(page=1, points_pt=((110.0, 120.0), (120.0, 110.0)), closed=False, element_id="p1:v2"),
        PdfVectorPathObservation(page=1, points_pt=((120.0, 110.0), (110.0, 100.0)), closed=False, element_id="p1:v3"),
        PdfVectorPathObservation(page=1, points_pt=((110.0, 100.0), (100.0, 110.0)), closed=False, element_id="p1:v4"),
        PdfVectorPathObservation(page=1, points_pt=((120.0, 110.0), (180.0, 110.0)), closed=False, element_id="p1:leader"),
    )
    keynote_text = (
        PdfTextObservation(page=1, x_pt=110.0, y_pt=110.0, text="4", element_id="p1:t1"),
    )
    assert _is_keynote_callout_cycle(diamond, diamond[0], keynote_text)

    # Closed hexagon bubble enclosing "12"
    closed_hex = PdfVectorPathObservation(
        page=1,
        points_pt=((200.0, 205.0), (206.0, 200.0), (214.0, 200.0), (220.0, 205.0), (214.0, 212.0), (206.0, 212.0)),
        closed=True,
        element_id="p1:hex",
    )
    hex_text = (
        PdfTextObservation(page=1, x_pt=210.0, y_pt=206.0, text="12", element_id="p1:t2"),
    )
    assert _is_keynote_callout_cycle((closed_hex,), closed_hex, hex_text)

    # Rejects non-numeric circuit tag inside bubble
    circuit_text = (
        PdfTextObservation(page=1, x_pt=110.0, y_pt=110.0, text="LP-4", element_id="p1:t3"),
    )
    assert not _is_keynote_callout_cycle(diamond, diamond[0], circuit_text)

    # Rejects large closed room/panel box even if a small number sits inside
    large_box = PdfVectorPathObservation(
        page=1,
        points_pt=((300.0, 300.0), (380.0, 300.0), (380.0, 360.0), (300.0, 360.0)),
        closed=True,
        element_id="p1:big",
    )
    room_num = (
        PdfTextObservation(page=1, x_pt=340.0, y_pt=330.0, text="4", element_id="p1:t4"),
    )
    assert not _is_keynote_callout_cycle((large_box,), large_box, room_num)


def test_homerun_arrowhead_apex_rejects_collinear_folded_strokes() -> None:
    # Genuine acute V arrowhead is accepted (including light strokes on dark backgrounds)
    valid_arrow = PdfVectorPathObservation(
        page=1,
        points_pt=((108.0, 103.0), (100.0, 100.0), (108.0, 97.0)),
        closed=False,
        element_id="p1:v_valid",
        metadata={"stroke_gray": 0.0, "line_width_pt": 0.72},
    )
    assert _homerun_arrowhead_apex(valid_arrow) == (100.0, 100.0)

    white_valid_arrow = PdfVectorPathObservation(
        page=1,
        points_pt=((108.0, 103.0), (100.0, 100.0), (108.0, 97.0)),
        closed=False,
        element_id="p1:v_white_valid",
        metadata={"stroke_gray": 1.0, "line_width_pt": 1.0},
    )
    assert _homerun_arrowhead_apex(white_valid_arrow) == (100.0, 100.0)

    # Nearly-collinear folded-back stroke (< 3 deg opening angle) is rejected
    folded_line = PdfVectorPathObservation(
        page=1,
        points_pt=((128.0, 100.0), (100.0, 100.0), (127.0, 100.1)),
        closed=False,
        element_id="p1:v_flat",
        metadata={"stroke_gray": 0.0, "line_width_pt": 0.5},
    )
    assert _homerun_arrowhead_apex(folded_line) is None


def test_legend_fixture_type_tag_text_ids_excludes_legend_defined_fixture_codes_only() -> None:
    texts = (
        PdfTextObservation(page=1, x_pt=900.0, y_pt=600.0, text="FX-1", element_id="p1:leg1"),
        PdfTextObservation(page=1, x_pt=960.0, y_pt=598.0, text="NEW 2X4 LED LIGHT FIXTURE", element_id="p1:desc1"),
        PdfTextObservation(page=1, x_pt=900.0, y_pt=560.0, text="FX-2", element_id="p1:leg2"),
        PdfTextObservation(page=1, x_pt=960.0, y_pt=560.0, text="RECESSED DOWNLIGHT", element_id="p1:desc2"),
        PdfTextObservation(page=1, x_pt=250.0, y_pt=400.0, text="FX-1", element_id="p1:plan1"),
        PdfTextObservation(page=1, x_pt=350.0, y_pt=400.0, text="FX-2", element_id="p1:plan2"),
        PdfTextObservation(page=1, x_pt=450.0, y_pt=400.0, text="UP-1", element_id="p1:unknown_panel"),
    )
    excluded = _legend_fixture_type_tag_text_ids(texts, recognized_panels={"LP1"})
    assert excluded == {"p1:leg1", "p1:leg2", "p1:plan1", "p1:plan2"}
    assert "p1:unknown_panel" not in excluded

    # If a recognized panel shares the prefix, do not exclude it
    excluded_with_panel = _legend_fixture_type_tag_text_ids(texts, recognized_panels={"FX"})
    assert excluded_with_panel == set()


def test_is_keynote_callout_cycle_supports_decimal_keynotes_and_self_closing_bubbles() -> None:
    # Self-closing 16-vertex circular callout bubble (closed=False, first == last) enclosing "3.A"
    import math as _math
    ring = tuple(
        (200.0 + 10.0 * _math.cos(2.0 * _math.pi * i / 16), 200.0 + 10.0 * _math.sin(2.0 * _math.pi * i / 16))
        for i in range(16)
    )
    ring = ring + (ring[0],)
    bubble = PdfVectorPathObservation(
        page=1,
        points_pt=ring,
        closed=False,
        element_id="p1:oval_bubble",
    )
    keynote_text = (
        PdfTextObservation(page=1, x_pt=200.0, y_pt=200.0, text="3.A", element_id="p1:kn_3a"),
    )
    assert _is_keynote_callout_cycle((bubble,), bubble, keynote_text)

    # Decimal keynote "3.5" inside a 4-segment diamond
    diamond = (
        PdfVectorPathObservation(page=1, points_pt=((100.0, 110.0), (110.0, 120.0)), closed=False, element_id="p1:d1"),
        PdfVectorPathObservation(page=1, points_pt=((110.0, 120.0), (120.0, 110.0)), closed=False, element_id="p1:d2"),
        PdfVectorPathObservation(page=1, points_pt=((120.0, 110.0), (110.0, 100.0)), closed=False, element_id="p1:d3"),
        PdfVectorPathObservation(page=1, points_pt=((110.0, 100.0), (100.0, 110.0)), closed=False, element_id="p1:d4"),
    )
    decimal_text = (
        PdfTextObservation(page=1, x_pt=110.0, y_pt=110.0, text="3.5", element_id="p1:kn_35"),
    )
    assert _is_keynote_callout_cycle(diamond, diamond[0], decimal_text)


def test_is_symmetric_isosceles_arrowhead_rejects_right_and_sliver_triangles() -> None:
    # Symmetric acute isosceles arrowhead (base on x=0, apex at x=12, y=0)
    assert _is_symmetric_isosceles_arrowhead(((0.0, -2.0), (12.0, 0.0), (0.0, 2.0)))
    # Slightly skewed but still symmetric isosceles arrowhead (t_proj = 0.35)
    assert _is_symmetric_isosceles_arrowhead(((0.0, 0.0), (12.0, 1.4), (0.0, 4.0)))
    # Right triangle from a triangulated rectangle/wall fill (t_proj = 0.0)
    assert not _is_symmetric_isosceles_arrowhead(((0.0, 0.0), (20.0, 0.0), (0.0, 3.8)))
    # Right triangle from the opposite corner (t_proj = 1.0)
    assert not _is_symmetric_isosceles_arrowhead(((0.0, 0.0), (20.0, 3.8), (0.0, 3.8)))
    # Sliver obtuse triangle (t_proj < 0)
    assert not _is_symmetric_isosceles_arrowhead(((0.0, 0.0), (15.0, -4.0), (0.0, 1.5)))


def test_homerun_arrowhead_apex_rejects_near_right_angle_and_asymmetric_corners() -> None:
    # Symmetric acute V arrowhead (~45 deg opening angle) is accepted
    acute_v = PdfVectorPathObservation(
        page=1,
        points_pt=((92.0, 97.0), (100.0, 100.0), (92.0, 103.0)),
        closed=False,
        element_id="p1:acute_v",
    )
    assert _homerun_arrowhead_apex(acute_v) == (100.0, 100.0)

    # Near-90-degree architectural corner (86 deg opening angle, symmetric legs) is rejected
    near_right_corner = PdfVectorPathObservation(
        page=1,
        points_pt=((100.0, 140.0), (100.0, 100.0), (140.0, 102.8)),
        closed=False,
        element_id="p1:near_right_corner",
    )
    assert _homerun_arrowhead_apex(near_right_corner) is None

    # Highly asymmetric acute V (long wall segment + tiny stub) is rejected
    asymmetric_v = PdfVectorPathObservation(
        page=1,
        points_pt=((100.0, 127.0), (100.0, 100.0), (101.2, 101.0)),
        closed=False,
        element_id="p1:asymmetric_v",
    )
    assert _homerun_arrowhead_apex(asymmetric_v) is None


def test_keynote_callout_bubble_boxes_detects_four_segment_pill_and_leader() -> None:
    from oabm.importers.pdf_electrical.importer import (
        _component_touches_keynote_bubble,
        _keynote_callout_bubble_boxes_by_page,
    )
    import math as _math

    # 4-segment stadium/pill bubble (2 horizontal bars + 2 semicircular arcs) enclosing "3.1"
    top_bar = PdfVectorPathObservation(
        page=1, points_pt=((100.0, 114.0), (112.0, 114.0)), closed=False, element_id="p1:top"
    )
    bot_bar = PdfVectorPathObservation(
        page=1, points_pt=((100.0, 100.0), (112.0, 100.0)), closed=False, element_id="p1:bot"
    )
    left_arc = PdfVectorPathObservation(
        page=1,
        points_pt=tuple(
            (100.0 - 7.0 * _math.sin(_math.pi * i / 8), 100.0 + 14.0 * i / 8)
            for i in range(9)
        ),
        closed=False,
        element_id="p1:left_arc",
    )
    right_arc = PdfVectorPathObservation(
        page=1,
        points_pt=tuple(
            (112.0 + 7.0 * _math.sin(_math.pi * i / 8), 100.0 + 14.0 * i / 8)
            for i in range(9)
        ),
        closed=False,
        element_id="p1:right_arc",
    )
    leader = PdfVectorPathObservation(
        page=1, points_pt=((119.0, 107.0), (130.0, 107.0)), closed=False, element_id="p1:leader"
    )
    texts = (
        PdfTextObservation(page=1, x_pt=106.0, y_pt=107.0, text="3.1", element_id="p1:kn_31"),
    )
    boxes = _keynote_callout_bubble_boxes_by_page((top_bar, bot_bar, left_arc, right_arc, leader), texts)
    assert 1 in boxes and len(boxes[1]) == 1
    assert _component_touches_keynote_bubble((leader,), boxes[1], tolerance_pt=1.5)



def test_filled_tessellation_arrowhead_ids_filters_mesh_and_keeps_isolated() -> None:
    from oabm.importers.pdf_electrical.importer import _filled_tessellation_arrowhead_ids

    filled_meta = {"paint_operator": "b", "synthetic_segmented_arrowhead": True}
    mesh_candidate = PdfVectorPathObservation(
        page=1,
        points_pt=((100.0, 100.0), (101.0, 96.0), (102.0, 100.0)),
        closed=True,
        element_id="p1:mesh_0",
        metadata=filled_meta,
    )
    mesh_siblings = tuple(
        PdfVectorPathObservation(
            page=1,
            points_pt=((100.0 + 0.2 * i, 100.0), (101.0 + 0.2 * i, 96.5), (102.0 + 0.2 * i, 100.0)),
            closed=True,
            element_id=f"p1:mesh_{i + 1}",
            metadata={"paint_operator": "b"},
        )
        for i in range(8)
    )
    isolated_arrowhead = PdfVectorPathObservation(
        page=1,
        points_pt=((300.0, 300.0), (305.0, 294.0), (310.0, 300.0)),
        closed=True,
        element_id="p1:iso_arrow",
        metadata=filled_meta,
    )
    all_vectors = (mesh_candidate, *mesh_siblings, isolated_arrowhead)
    embedded = _filled_tessellation_arrowhead_ids(
        (mesh_candidate, isolated_arrowhead),
        all_vectors,
    )
    assert "p1:mesh_0" in embedded
    assert "p1:iso_arrow" not in embedded


def test_arrowhead_inside_small_closed_box_ids_filters_boxed_glyph_and_keeps_external() -> None:
    from oabm.importers.pdf_electrical.importer import _arrowhead_inside_small_closed_box_ids

    symbol_box = PdfVectorPathObservation(
        page=1,
        points_pt=(
            (100.0, 208.0),
            (114.5, 208.0),
            (114.5, 200.5),
            (100.0, 200.5),
            (100.0, 208.0),
        ),
        closed=False,
        element_id="p1:box",
    )
    boxed_v_glyph = PdfVectorPathObservation(
        page=1,
        points_pt=((109.5, 206.4), (111.8, 201.9), (114.0, 206.4)),
        closed=False,
        element_id="p1:boxed_v",
    )
    pointing_into_box = PdfVectorPathObservation(
        page=1,
        points_pt=((94.0, 202.0), (102.0, 204.0), (94.0, 206.0)),
        closed=False,
        element_id="p1:external_pointing_in",
    )
    isolated_homerun = PdfVectorPathObservation(
        page=1,
        points_pt=((300.0, 300.0), (305.0, 294.0), (310.0, 300.0)),
        closed=False,
        element_id="p1:iso_open_arrow",
    )
    enclosed = _arrowhead_inside_small_closed_box_ids(
        (boxed_v_glyph, pointing_into_box, isolated_homerun),
        (symbol_box, boxed_v_glyph, pointing_into_box, isolated_homerun),
    )
    assert "p1:boxed_v" in enclosed
    assert "p1:external_pointing_in" not in enclosed
    assert "p1:iso_open_arrow" not in enclosed


def test_direct_tag_skips_unanchored_unknown_panel_and_inline_fixture_schedule() -> None:
    from oabm.importers.pdf_electrical.importer import (
        PdfElectricalDocument,
        PdfTextObservation,
        import_document,
    )

    doc = PdfElectricalDocument(
        source_id="direct-tag-unanchored-and-inline-fixture",
        page_count=2,
        texts=(
            # Page 1: recognized panel LP and one device near unknown panel ZZ-3 + luminaire FX-9
            PdfTextObservation("p1_panel", 1, "PANEL LP", 100.0, 700.0, font_size_pt=10.0),
            PdfTextObservation("p1_dev", 1, "DUPLEX RECEPTACLE REC-1", 300.0, 500.0, font_size_pt=8.0),
            # Floating architectural finish tag far from any device, unknown panel -> skipped
            PdfTextObservation("p1_finish", 1, "PT-1", 600.0, 200.0, font_size_pt=8.0),
            # Floating recognized-panel tag far from any device -> STILL fails closed
            PdfTextObservation("p1_lp_orphan", 1, "LP-5", 650.0, 250.0, font_size_pt=8.0),
            # Unknown-panel tag right beside a recognized device -> STILL fails closed
            PdfTextObservation("p1_unknown_near_dev", 1, "ZZ-3", 310.0, 505.0, font_size_pt=8.0),
            # Fixture type tag right beside the same device, defined inline on page 2 -> skipped
            PdfTextObservation("p1_fixture_near_dev", 1, "FX-9", 295.0, 505.0, font_size_pt=8.0),
            # Page 2: single-line luminaire table entry
            PdfTextObservation(
                "p2_sched",
                2,
                "FX-9 CORRIDOR PENDANT LUMINAIRE 3500K QTY 3",
                120.0,
                600.0,
                font_size_pt=8.0,
            ),
        ),
        vectors=(),
    )
    model = import_document(doc)
    unresolved = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    by_text = {row.get("source_text"): row.get("reason_code") for row in unresolved}
    assert "PT-1" not in by_text
    assert "FX-9" not in by_text
    assert by_text.get("LP-5") == "arrow_not_associated_to_device"
    assert by_text.get("ZZ-3") == "panel_id_not_recognized"


def test_is_explicit_circuit_annotation_rejects_sheet_refs_and_prose_for_recognized_panels() -> None:
    recognized = {"A", "E", "M", "LP1"}
    for non_circuit in (
        "SHEET A-101",
        "REFER TO SHEETS A-102 & E-201",
        "COORDINATE WITH ARCHITECT (SHEET A-101, A-102, A-201).",
        "SEE DETAIL 2/A-105 FOR MOUNTING HEIGHT.",
        "SHEET E-011",
        "A-040",
        "M-1 - INDUSTRIAL ZONE",
        "VERIFY EXISTING LOAD FOR UNIT A-1 BEFORE RECONNECTING",
    ):
        assert not _is_explicit_circuit_annotation(
            non_circuit, recognized_panels=recognized
        ), non_circuit
    for valid in (
        "A-1",
        "A-10, 12, 14",
        "LP1-1, 3, 5, 7, 9",
        "LP1-2 (GFI)",
        "M-3",
    ):
        assert _is_explicit_circuit_annotation(
            valid, recognized_panels=recognized
        ), valid


def test_legacy_circuit_text_link_skips_excluded_pages_and_legend_text() -> None:
    """Legacy `CIRCUIT #N` pass must respect circuit_excluded_pages and circuit_excluded_text_ids."""
    doc = PdfElectricalDocument(
        source_id="legacy-circuit-text-excluded-page",
        page_count=2,
        texts=(
            # Page 1: non-plan single-line diagram + legend explaining homerun circuit conventions
            PdfTextObservation("p1_title", 1, "SINGLE LINE DIAGRAM", 80.0, 760.0, font_size_pt=14.0),
            PdfTextObservation("p1_legend", 1, "ELECTRICAL LEGEND", 80.0, 650.0, font_size_pt=11.0),
            PdfTextObservation(
                "p1_note1",
                1,
                "PANEL A, CIRCUIT #1 WITH (1) HOT, (1) NEUTRAL, AND (1) GROUND",
                100.0,
                610.0,
                font_size_pt=8.0,
            ),
            PdfTextObservation(
                "p1_note2",
                1,
                "CIRCUIT #3/5 WITH (2) CONDUCTORS AND (1) EQUIPMENT GROUND",
                100.0,
                590.0,
                font_size_pt=8.0,
            ),
            # Page 2: actual power plan with a panel, a device, and a real circuit text link
            PdfTextObservation("p2_title", 2, "POWER PLAN", 80.0, 760.0, font_size_pt=14.0),
            PdfTextObservation("p2_panel", 2, "PANEL LP", 120.0, 620.0, font_size_pt=10.0),
            PdfTextObservation("p2_dev", 2, "DUPLEX RECEPTACLE REC-1", 300.0, 500.0, font_size_pt=8.0),
            PdfTextObservation("p2_link", 2, "PANEL LP CIRCUIT 1 REC-1", 310.0, 485.0, font_size_pt=8.0),
        ),
        vectors=(),
    )
    model = import_document(doc)
    unresolved = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    assert not any(row.get("page") == 1 for row in unresolved), unresolved
    assert any(
        circuit.circuit_number == "1"
        and any(prov.method == "pdf-circuit-text-link" for prov in circuit.provenance)
        for circuit in model.circuits
    )


def test_is_explicit_circuit_annotation_rejects_discipline_sheets_details_and_catalog_models() -> None:
    recognized = {"A", "B", "E", "L", "M", "LP1"}
    for non_circuit in (
        "E-510",
        "E-511",
        "E-121.",
        "E-120-A",
        "E-120-B",
        "E-122",
        "E-204 SEE GENERAL NOTES.",
        "3/A-521",
        "2/E-501",
        "1/A-10",
        "CAT9-208-44K-7120-B-XYZ-(STD)-",
    ):
        assert not _is_explicit_circuit_annotation(
            non_circuit, recognized_panels=recognized
        ), non_circuit
    for valid in (
        "E-1",
        "E-42",
        "E-84",
        "A-5",
        "B-15, 17, 19",
        "LP1-1-3",
        "LP1-1-3-5",
    ):
        assert _is_explicit_circuit_annotation(
            valid, recognized_panels=recognized
        ), valid


def test_shx_letter_a_arrowhead_ids_rejects_vector_a_glyphs_but_keeps_real_arrowheads() -> None:
    # Upright SHX capital 'A': chevron + horizontal crossbar strictly between the legs
    shx_a = PdfVectorPathObservation(
        element_id="p1:shx_a",
        page=1,
        points_pt=((100.0, 200.0), (105.0, 214.0), (110.0, 200.0)),
        closed=False,
    )
    shx_a_bar = PdfVectorPathObservation(
        element_id="p1:shx_a_bar",
        page=1,
        points_pt=((101.8, 205.0), (108.2, 205.0)),
        closed=False,
    )
    # Rotated 90-degree SHX capital 'A'
    shx_a_rot = PdfVectorPathObservation(
        element_id="p1:shx_a_rot",
        page=1,
        points_pt=((300.0, 400.0), (314.0, 405.0), (300.0, 410.0)),
        closed=False,
    )
    shx_a_rot_bar = PdfVectorPathObservation(
        element_id="p1:shx_a_rot_bar",
        page=1,
        points_pt=((305.0, 401.8), (305.0, 408.2)),
        closed=False,
    )
    # Genuine open-V homerun arrowhead with a stem touching its apex (must NOT be rejected)
    real_arrow = PdfVectorPathObservation(
        element_id="p1:real_arrow",
        page=1,
        points_pt=((500.0, 200.0), (506.0, 212.0), (512.0, 200.0)),
        closed=False,
    )
    real_stem = PdfVectorPathObservation(
        element_id="p1:real_stem",
        page=1,
        points_pt=((506.0, 212.0), (506.0, 160.0)),
        closed=False,
    )
    vectors = (shx_a, shx_a_bar, shx_a_rot, shx_a_rot_bar, real_arrow, real_stem)
    rejected = _shx_letter_a_arrowhead_ids((shx_a, shx_a_rot, real_arrow), vectors)
    assert rejected == {"p1:shx_a", "p1:shx_a_rot"}


def test_shx_text_run_arrowhead_ids_rejects_vector_v_in_text_runs_but_keeps_wired_arrows() -> None:
    # Horizontal SHX text run containing a 3-point 'V' flanked by two character-height glyphs
    shx_v = PdfVectorPathObservation(
        element_id="p1:shx_v",
        page=1,
        points_pt=((100.0, 207.0), (102.5, 200.0), (105.0, 207.0)),
        closed=False,
    )
    left_glyph = PdfVectorPathObservation(
        element_id="p1:left_glyph",
        page=1,
        points_pt=((92.0, 200.0), (92.0, 207.0), (96.0, 207.0)),
        closed=False,
    )
    right_glyph = PdfVectorPathObservation(
        element_id="p1:right_glyph",
        page=1,
        points_pt=((107.0, 200.0), (107.0, 207.0)),
        closed=False,
    )
    # Rotated 90-degree vertical SHX text run containing a 'V' flanked vertically by glyphs
    rot_v = PdfVectorPathObservation(
        element_id="p1:rot_v",
        page=1,
        points_pt=((307.0, 400.0), (300.0, 402.5), (307.0, 405.0)),
        closed=False,
    )
    rot_below = PdfVectorPathObservation(
        element_id="p1:rot_below",
        page=1,
        points_pt=((300.0, 392.0), (307.0, 392.0), (307.0, 396.0)),
        closed=False,
    )
    rot_above = PdfVectorPathObservation(
        element_id="p1:rot_above",
        page=1,
        points_pt=((300.0, 407.0), (307.0, 407.0)),
        closed=False,
    )
    # Real open-V homerun arrowhead next to glyphs, but with a branch wire stem attached to its apex
    wired_arrow = PdfVectorPathObservation(
        element_id="p1:wired_arrow",
        page=1,
        points_pt=((500.0, 207.0), (502.5, 200.0), (505.0, 207.0)),
        closed=False,
    )
    wired_stem = PdfVectorPathObservation(
        element_id="p1:wired_stem",
        page=1,
        points_pt=((502.5, 200.0), (502.5, 140.0)),
        closed=False,
    )
    wired_left = PdfVectorPathObservation(
        element_id="p1:wired_left",
        page=1,
        points_pt=((492.0, 200.0), (492.0, 207.0)),
        closed=False,
    )
    wired_right = PdfVectorPathObservation(
        element_id="p1:wired_right",
        page=1,
        points_pt=((508.0, 200.0), (508.0, 207.0)),
        closed=False,
    )
    vectors = (
        shx_v,
        left_glyph,
        right_glyph,
        rot_v,
        rot_below,
        rot_above,
        wired_arrow,
        wired_stem,
        wired_left,
        wired_right,
    )
    rejected = _shx_text_run_arrowhead_ids((shx_v, rot_v, wired_arrow), vectors)
    assert rejected == {"p1:shx_v", "p1:rot_v"}


def test_failed_homerun_consumes_adjacent_circuit_annotation() -> None:
    """A homerun that fails closed consumes its adjacent circuit tag.

    Without consuming the tag on early fail-closed exits, the downstream
    ``device_circuit_tag`` pass either double-counts the same circuit as a
    second unresolved record or silently rescues a rejected homerun when a
    device happens to lie within annotation radius of the tag.
    """
    doc = PdfElectricalDocument(
        source_id="failed-homerun-consume-test",
        page_count=1,
        texts=(
            PdfTextObservation("p1_panel", 1, "PANEL LP", 80.0, 720.0, font_size_pt=10.0),
            # Unassociated homerun arrow + leader with adjacent tag LP-5
            PdfTextObservation("p1_hr_tag_1", 1, "LP-5", 212.0, 505.0, font_size_pt=8.0),
            # Branch-run-not-isolated homerun arrow + loop near a device with adjacent tag LP-7
            PdfTextObservation("p1_dev_near_loop", 1, "DUPLEX RECEPTACLE REC-1", 400.0, 500.0, font_size_pt=8.0),
            PdfTextObservation("p1_hr_tag_2", 1, "LP-7", 412.0, 508.0, font_size_pt=8.0),
            # Independent direct device tag far away should still resolve
            PdfTextObservation("p1_dev_direct", 1, "DUPLEX RECEPTACLE REC-2", 620.0, 300.0, font_size_pt=8.0),
            PdfTextObservation("p1_direct_tag", 1, "LP-9", 628.0, 306.0, font_size_pt=8.0),
        ),
        vectors=(
            # Homerun 1: filled arrowhead + short leader far from any device
            PdfVectorPathObservation(
                element_id="p1_hr1_arrow",
                page=1,
                points_pt=((200.0, 500.0), (208.0, 502.0), (208.0, 498.0), (200.0, 500.0)),
                closed=True,
                metadata={"paint_operator": "f"},
            ),
            PdfVectorPathObservation(
                element_id="p1_hr1_wire",
                page=1,
                points_pt=((208.0, 500.0), (235.0, 500.0)),
                closed=False,
            ),
            # Homerun 2: filled arrowhead + wire touching an unclaimed closed box near REC-1
            PdfVectorPathObservation(
                element_id="p1_hr2_arrow",
                page=1,
                points_pt=((420.0, 500.0), (428.0, 502.0), (428.0, 498.0), (420.0, 500.0)),
                closed=True,
                metadata={"paint_operator": "f"},
            ),
            PdfVectorPathObservation(
                element_id="p1_hr2_wire",
                page=1,
                points_pt=((400.0, 500.0), (420.0, 500.0)),
                closed=False,
            ),
            PdfVectorPathObservation(
                element_id="p1_hr2_box",
                page=1,
                points_pt=((400.0, 500.0), (400.0, 540.0), (440.0, 540.0), (440.0, 500.0), (400.0, 500.0)),
                closed=True,
            ),
        ),
    )
    model = import_document(doc)
    unresolved = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    # Neither LP-5 nor LP-7 should leak into device_circuit_tag
    direct_unresolved = [row for row in unresolved if row.get("kind") == "device_circuit_tag"]
    assert direct_unresolved == []
    # LP-7 must NOT be rescued into a resolved circuit
    resolved_ckts = {c.circuit_number for c in model.circuits}
    assert "7" not in resolved_ckts
    # Independent direct tag LP-9 MUST still resolve
    assert "9" in resolved_ckts
    # Both failed homeruns remain recorded once as unresolved homeruns
    homerun_reasons = {
        row.get("reason_code")
        for row in unresolved
        if row.get("kind") == "homerun"
    }
    assert "arrow_not_associated_to_device" in homerun_reasons
    assert "branch_run_not_isolated" in homerun_reasons


def test_self_closed_stroked_arrowhead_outline_does_not_seed_false_homerun() -> None:
    """Stroked self-closed 4-point arrowhead outlines (closed=False, pts[0]==pts[-1]) must not form circuit vectors."""
    doc = PdfElectricalDocument(
        source_id="synthetic-self-closed-arrowhead-outline",
        page_count=1,
        texts=(
            PdfTextObservation("p1:t_title", 1, "POWER PLAN", 40.0, 760.0),
            PdfTextObservation("p1:t_panel", 1, "PANEL LP", 80.0, 680.0),
            PdfTextObservation("p1:t_rec", 1, "REC-1", 260.0, 500.0),
            PdfTextObservation("p1:t_tag", 1, "LP-3", 280.0, 500.0),
        ),
        vectors=(
            # Filled arrowhead triangle
            PdfVectorPathObservation(
                element_id="p1:v_fill_arrow",
                page=1,
                points_pt=((288.0, 500.0), (296.0, 502.5), (296.0, 497.5)),
                closed=True,
                metadata={"paint_operator": "f", "fill_gray": 0.0},
            ),
            # Coincident stroked outline drawn without PDF closepath (closed=False, pts[0] == pts[-1])
            PdfVectorPathObservation(
                element_id="p1:v_stroke_arrow",
                page=1,
                points_pt=((288.0, 500.0), (296.0, 502.5), (296.0, 497.5), (288.0, 500.0)),
                closed=False,
                metadata={"paint_operator": "S", "stroke_gray": 0.0, "line_width_pt": 1.2},
            ),
        ),
    )
    model = import_document(doc)
    unresolved = model.attributes.get("pdf_electrical", {}).get("unresolved_circuits", [])
    assert unresolved == [], unresolved
    assert {c.circuit_number for c in model.circuits} == {"3"}
