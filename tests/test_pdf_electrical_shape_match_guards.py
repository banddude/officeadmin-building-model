from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    _VectorCluster,
    _cluster_match_score,
    _has_closed_rectangle_outline,
)
from oabm.importers.pdf_electrical import PdfVectorPathObservation


def _make_rect_strokes(
    x0: float,
    y0: float,
    w: float,
    h: float,
    count: int,
    prefix: str,
) -> tuple[PdfVectorPathObservation, ...]:
    strokes: list[PdfVectorPathObservation] = []
    edges = [
        ((x0, y0), (x0 + w, y0)),
        ((x0 + w, y0), (x0 + w, y0 + h)),
        ((x0 + w, y0 + h), (x0, y0 + h)),
        ((x0, y0 + h), (x0, y0)),
    ]
    for i in range(count):
        if i < 4:
            pts = edges[i]
        else:
            frac = (i - 3) / max(count - 2, 1)
            xi = x0 + w * frac
            pts = ((xi, y0), (xi, y0 + h))
        strokes.append(
            PdfVectorPathObservation(
                element_id=f'{prefix}:{i}',
                page=1,
                points_pt=pts,
                closed=False,
            )
        )
    return tuple(strokes)


def _make_cluster(
    x0: float,
    y0: float,
    w: float,
    h: float,
    stroke_count: int,
    prefix: str,
    stripped_text_tags: tuple[str, ...] = (),
) -> _VectorCluster:
    vectors = _make_rect_strokes(x0, y0, w, h, stroke_count, prefix)
    return _VectorCluster(
        page=1,
        bbox_pt=(x0, y0, x0 + w, y0 + h),
        center_pt=(x0 + w / 2.0, y0 + h / 2.0),
        geometry_key=f'gk:{prefix}:{stroke_count}:{w}x{h}',
        vectors=vectors,
        shape_signature=f'sig:{prefix}:{stroke_count}:{w}x{h}',
        stripped_text_tags=stripped_text_tags,
    )


def test_complex_prototype_rejects_sparse_stroke_candidate() -> None:
    prototype = _make_cluster(0.0, 0.0, 28.0, 10.0, 40, 'proto')
    sparse = _make_cluster(100.0, 100.0, 28.0, 10.0, 6, 'sparse')
    dense = _make_cluster(200.0, 100.0, 28.0, 10.0, 32, 'dense')

    assert _cluster_match_score(sparse, prototype) == 0.0
    assert _cluster_match_score(dense, prototype) > 0.7


def test_multi_stroke_prototype_rejects_thin_minor_axis_sliver() -> None:
    prototype = _make_cluster(0.0, 0.0, 28.0, 10.0, 12, 'proto')
    sliver = _make_cluster(100.0, 100.0, 28.0, 2.0, 12, 'sliver')
    matched = _make_cluster(200.0, 100.0, 28.0, 10.0, 12, 'matched')

    assert _cluster_match_score(sliver, prototype) == 0.0
    assert _cluster_match_score(matched, prototype) > 0.7


def test_framed_numeric_tag_box_up_to_eight_strokes_rejected() -> None:
    prototype = _make_cluster(0.0, 0.0, 28.0, 10.0, 12, 'proto')
    room_box = _make_cluster(
        100.0, 100.0, 28.0, 10.0, 6, 'room', stripped_text_tags=('104',)
    )
    untagged = _make_cluster(200.0, 100.0, 28.0, 10.0, 6, 'untagged')

    assert _cluster_match_score(room_box, prototype) == 0.0
    assert _cluster_match_score(untagged, prototype) > 0.5


def _make_parallel_tick_cluster(
    x0: float,
    y0: float,
    length: float,
    spacing: float,
    count: int,
    prefix: str,
) -> _VectorCluster:
    vectors = tuple(
        PdfVectorPathObservation(
            element_id=f'{prefix}:{idx}',
            page=1,
            points_pt=((x0 + idx * spacing, y0), (x0 + idx * spacing + 2.0, y0 + length)),
            closed=False,
        )
        for idx in range(count)
    )
    xs = [pt[0] for vec in vectors for pt in vec.points_pt]
    ys = [pt[1] for vec in vectors for pt in vec.points_pt]
    return _VectorCluster(
        page=1,
        bbox_pt=(min(xs), min(ys), max(xs), max(ys)),
        center_pt=((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0),
        geometry_key=f'gk:{prefix}:{count}',
        vectors=vectors,
        shape_signature=f'sig:{prefix}:{count}',
    )


def test_disconnected_parallel_open_segments_rejected_against_closed_box() -> None:
    rect_prototype = _make_cluster(0.0, 0.0, 22.0, 7.0, 4, 'box')
    ticks = _make_parallel_tick_cluster(100.0, 100.0, 9.0, 2.5, 3, 'ticks')
    matching_ticks = _make_parallel_tick_cluster(200.0, 100.0, 9.0, 2.5, 3, 'ticks2')

    assert _cluster_match_score(ticks, rect_prototype) == 0.0
    assert _cluster_match_score(rect_prototype, ticks) == 0.0
    assert _cluster_match_score(ticks, matching_ticks) > 0.8


def test_simple_closed_rectangle_rejects_open_scurve_glyph() -> None:
    rect_prototype = _make_cluster(0.0, 0.0, 22.0, 7.0, 4, 'rect')
    stem = PdfVectorPathObservation(
        element_id='scurve:stem',
        page=1,
        points_pt=((100.0, 102.0), (109.0, 102.0)),
        closed=False,
    )
    arc_pts = [
        (100.5, 103.2), (100.3, 102.0), (101.0, 100.8), (102.5, 100.5),
        (104.0, 101.2), (104.5, 102.0), (105.5, 103.2), (107.0, 103.5),
        (108.5, 102.8), (108.8, 101.6), (108.0, 100.5),
    ]
    curve_vecs = [
        PdfVectorPathObservation(
            element_id=f'scurve:{i}',
            page=1,
            points_pt=(arc_pts[i], arc_pts[i + 1]),
            closed=False,
        )
        for i in range(len(arc_pts) - 1)
    ]
    all_vecs = (stem, *curve_vecs)
    xs = [pt[0] for vec in all_vecs for pt in vec.points_pt]
    ys = [pt[1] for vec in all_vecs for pt in vec.points_pt]
    open_glyph = _VectorCluster(
        page=1,
        bbox_pt=(min(xs), min(ys), max(xs), max(ys)),
        center_pt=((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0),
        geometry_key='gk:scurve',
        vectors=all_vecs,
        shape_signature='sig:scurve',
    )
    closed_box_candidate = _make_cluster(200.0, 100.0, 20.0, 6.5, 4, 'cand_box')

    assert _cluster_match_score(open_glyph, rect_prototype) == 0.0
    assert _cluster_match_score(closed_box_candidate, rect_prototype) > 0.8


def test_hatched_closed_rectangle_rejects_high_segment_text_cluster() -> None:
    """A hatched closed-rectangle prototype must not match dense stroked-text clusters."""
    outer = PdfVectorPathObservation(
        element_id='hrect:outer',
        page=1,
        points_pt=((0.0, 0.0), (24.0, 0.0), (24.0, 8.0), (0.0, 8.0)),
        closed=True,
    )
    hatches = tuple(
        PdfVectorPathObservation(
            element_id=f'hrect:h{i}',
            page=1,
            points_pt=((3.0 + i * 3.0, 0.0), (6.0 + i * 3.0, 8.0)),
            closed=False,
        )
        for i in range(6)
    )
    proto = _VectorCluster(
        page=1,
        bbox_pt=(0.0, 0.0, 24.0, 8.0),
        center_pt=(12.0, 4.0),
        geometry_key='gk:hatched_proto',
        vectors=(outer, *hatches),
        shape_signature='sig:hatched_proto',
    )
    assert _has_closed_rectangle_outline(proto) is True

    # Similar hatched rectangle candidate still matches strongly.
    cand_outer = PdfVectorPathObservation(
        element_id='hcand:outer',
        page=1,
        points_pt=((100.0, 50.0), (124.0, 50.0), (124.0, 58.0), (100.0, 58.0)),
        closed=True,
    )
    cand_hatches = tuple(
        PdfVectorPathObservation(
            element_id=f'hcand:h{i}',
            page=1,
            points_pt=((103.0 + i * 3.0, 50.0), (106.0 + i * 3.0, 58.0)),
            closed=False,
        )
        for i in range(6)
    )
    matching_cand = _VectorCluster(
        page=1,
        bbox_pt=(100.0, 50.0, 124.0, 58.0),
        center_pt=(112.0, 54.0),
        geometry_key='gk:hatched_cand',
        vectors=(cand_outer, *cand_hatches),
        shape_signature='sig:hatched_cand',
    )
    assert _cluster_match_score(matching_cand, proto) > 0.8

    # Dense curved multi-stroke text-like cluster inside the same bounding box is rejected.
    text_vecs = tuple(
        PdfVectorPathObservation(
            element_id=f'txt:g{g}',
            page=1,
            points_pt=tuple(
                (200.0 + g * 4.0 + 1.5 * (k % 2), 50.0 + k * 0.5)
                for k in range(12)
            ),
            closed=False,
        )
        for g in range(6)
    )
    xs = [pt[0] for vec in text_vecs for pt in vec.points_pt]
    ys = [pt[1] for vec in text_vecs for pt in vec.points_pt]
    dense_text_cluster = _VectorCluster(
        page=1,
        bbox_pt=(min(xs), min(ys), max(xs), max(ys)),
        center_pt=((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0),
        geometry_key='gk:dense_text',
        vectors=text_vecs,
        shape_signature='sig:dense_text',
    )
    assert _cluster_match_score(dense_text_cluster, proto) == 0.0


def test_stroke_only_hatched_rectangle_rejects_solid_filled_triangles() -> None:
    """A stroke-only hatched rectangle prototype must not match solid-filled triangle bars."""
    outer = PdfVectorPathObservation(
        element_id='srect:outer',
        page=1,
        points_pt=((0.0, 0.0), (24.0, 0.0), (24.0, 8.0), (0.0, 8.0)),
        closed=True,
        metadata={'paint_operator': 'S'},
    )
    hatches = tuple(
        PdfVectorPathObservation(
            element_id=f'srect:h{i}',
            page=1,
            points_pt=((3.0 + i * 3.0, 0.0), (6.0 + i * 3.0, 8.0)),
            closed=False,
            metadata={'paint_operator': 'S'},
        )
        for i in range(6)
    )
    proto = _VectorCluster(
        page=1,
        bbox_pt=(0.0, 0.0, 24.0, 8.0),
        center_pt=(12.0, 4.0),
        geometry_key='gk:stroke_hatched_proto',
        vectors=(outer, *hatches),
        shape_signature='sig:stroke_hatched_proto',
    )

    tri_a = PdfVectorPathObservation(
        element_id='solid:t0',
        page=1,
        points_pt=((100.0, 50.0), (124.0, 50.0), (124.0, 58.0)),
        closed=True,
        metadata={'paint_operator': 'B'},
    )
    tri_b = PdfVectorPathObservation(
        element_id='solid:t1',
        page=1,
        points_pt=((100.0, 50.0), (124.0, 58.0), (100.0, 58.0)),
        closed=True,
        metadata={'paint_operator': 'B'},
    )
    solid_bar = _VectorCluster(
        page=1,
        bbox_pt=(100.0, 50.0, 124.0, 58.0),
        center_pt=(112.0, 54.0),
        geometry_key='gk:solid_bar',
        vectors=(tri_a, tri_b),
        shape_signature='sig:solid_bar',
    )
    assert _cluster_match_score(solid_bar, proto) == 0.0


def test_hatched_closed_rectangle_rejects_open_loop_cluster() -> None:
    """A hatched closed-rectangle prototype must not match an open-loop line cluster."""
    outer = PdfVectorPathObservation(
        element_id='hloop:outer',
        page=1,
        points_pt=((0.0, 0.0), (24.0, 0.0), (24.0, 8.0), (0.0, 8.0)),
        closed=True,
        metadata={'paint_operator': 'S'},
    )
    hatches = tuple(
        PdfVectorPathObservation(
            element_id=f'hloop:h{i}',
            page=1,
            points_pt=((4.0 + i * 4.0, 0.0), (6.0 + i * 4.0, 8.0)),
            closed=False,
            metadata={'paint_operator': 'S'},
        )
        for i in range(4)
    )
    proto = _VectorCluster(
        page=1,
        bbox_pt=(0.0, 0.0, 24.0, 8.0),
        center_pt=(12.0, 4.0),
        geometry_key='gk:hatched_loop_proto',
        vectors=(outer, *hatches),
        shape_signature='sig:hatched_loop_proto',
    )

    open_a = PdfVectorPathObservation(
        element_id='open:a',
        page=1,
        points_pt=((100.0, 50.0), (124.0, 50.0)),
        closed=False,
        metadata={'paint_operator': 'S'},
    )
    open_b = PdfVectorPathObservation(
        element_id='open:b',
        page=1,
        points_pt=((124.0, 50.0), (124.0, 58.0)),
        closed=False,
        metadata={'paint_operator': 'S'},
    )
    open_cluster = _VectorCluster(
        page=1,
        bbox_pt=(100.0, 50.0, 124.0, 58.0),
        center_pt=(112.0, 54.0),
        geometry_key='gk:open_cluster',
        vectors=(open_a, open_b),
        shape_signature='sig:open_cluster',
    )
    assert _cluster_match_score(open_cluster, proto) == 0.0


def test_wall_mounted_closed_rectangle_rejects_open_loop_cluster() -> None:
    """A closed-rectangle prototype with attached wall-line segments must reject open-loop clusters."""
    rect = PdfVectorPathObservation(
        element_id='wrect:body',
        page=1,
        points_pt=((6.0, 0.0), (28.0, 0.0), (28.0, 7.0), (6.0, 7.0)),
        closed=True,
        metadata={'paint_operator': 'S'},
    )
    wall_top = PdfVectorPathObservation(
        element_id='wrect:wall',
        page=1,
        points_pt=((0.0, 13.0), (35.0, 13.0)),
        closed=False,
        metadata={'paint_operator': 'S'},
    )
    proto = _VectorCluster(
        page=1,
        bbox_pt=(0.0, 0.0, 35.0, 13.0),
        center_pt=(17.5, 6.5),
        geometry_key='gk:wall_rect_proto',
        vectors=(rect, wall_top),
        shape_signature='sig:wall_rect_proto',
    )

    open_arc = PdfVectorPathObservation(
        element_id='open:arc',
        page=1,
        points_pt=((50.0, 50.0), (68.0, 62.0), (85.0, 50.0)),
        closed=False,
        metadata={'paint_operator': 'S'},
    )
    open_cluster = _VectorCluster(
        page=1,
        bbox_pt=(50.0, 50.0, 85.0, 62.0),
        center_pt=(67.5, 56.0),
        geometry_key='gk:open_arc_cluster',
        vectors=(open_arc,),
        shape_signature='sig:open_arc_cluster',
    )
    assert _cluster_match_score(open_cluster, proto) == 0.0


def test_mid_stroke_prototype_rejects_excessive_cluster_stroke_count() -> None:
    """A 7-to-9-stroke prototype must not match a cluster with >5x as many strokes."""
    proto_vecs = tuple(
        PdfVectorPathObservation(
            element_id=f'midp:v{i}',
            page=1,
            points_pt=((float(i), 0.0), (float(i), 10.0)),
            closed=False,
            metadata={'paint_operator': 'S'},
        )
        for i in range(8)
    )
    proto = _VectorCluster(
        page=1,
        bbox_pt=(0.0, 0.0, 8.0, 10.0),
        center_pt=(4.0, 5.0),
        geometry_key='gk:mid_stroke_proto',
        vectors=proto_vecs,
        shape_signature='sig:mid_stroke_proto',
    )
    dense_vecs = tuple(
        PdfVectorPathObservation(
            element_id=f'densec:v{i}',
            page=1,
            points_pt=((100.0 + (i % 8), 50.0), (100.0 + (i % 8), 60.0)),
            closed=False,
            metadata={'paint_operator': 'S'},
        )
        for i in range(45)
    )
    dense_cluster = _VectorCluster(
        page=1,
        bbox_pt=(100.0, 50.0, 108.0, 60.0),
        center_pt=(104.0, 55.0),
        geometry_key='gk:dense_cluster_45',
        vectors=dense_vecs,
        shape_signature='sig:dense_cluster_45',
    )
    assert _cluster_match_score(dense_cluster, proto) == 0.0


def test_low_vector_prototype_rejects_oversized_minor_axis_cluster() -> None:
    """A 1-to-2-vector 2D prototype must not match a cluster >2.35x wider on its minor axis."""
    proto = _VectorCluster(
        page=1,
        bbox_pt=(0.0, 0.0, 18.0, 8.0),
        center_pt=(9.0, 4.0),
        geometry_key='gk:low_vec_proto',
        vectors=(
            PdfVectorPathObservation(
                element_id='lvp:v0',
                page=1,
                points_pt=((0.0, 0.0), (14.0, 0.0), (14.0, 8.0), (0.0, 8.0), (0.0, 0.0)),
                closed=False,
                metadata={'paint_operator': 'S'},
            ),
            PdfVectorPathObservation(
                element_id='lvp:v1',
                page=1,
                points_pt=((14.0, 4.0), (18.0, 4.0)),
                closed=False,
                metadata={'paint_operator': 'S'},
            ),
        ),
        shape_signature='sig:low_vec_proto',
    )
    oversized = _VectorCluster(
        page=1,
        bbox_pt=(100.0, 100.0, 136.0, 120.0),
        center_pt=(118.0, 110.0),
        geometry_key='gk:oversized_minor_cluster',
        vectors=(
            PdfVectorPathObservation(
                element_id='omc:v0',
                page=1,
                points_pt=((100.0, 100.0), (128.0, 100.0), (128.0, 120.0), (100.0, 120.0), (100.0, 100.0)),
                closed=False,
                metadata={'paint_operator': 'S'},
            ),
            PdfVectorPathObservation(
                element_id='omc:v1',
                page=1,
                points_pt=((128.0, 110.0), (136.0, 110.0)),
                closed=False,
                metadata={'paint_operator': 'S'},
            ),
        ),
        shape_signature='sig:oversized_minor_cluster',
    )
    assert _cluster_match_score(oversized, proto) == 0.0


def test_four_segment_stroke_rectangle_prototype_rejects_solid_filled_cluster() -> None:
    """A stroke-only 4-segment square-with-X prototype must not match solid-filled quads."""
    proto = _VectorCluster(
        page=1,
        bbox_pt=(0.0, 0.0, 10.0, 10.0),
        center_pt=(5.0, 5.0),
        geometry_key='gk:four_seg_rect_proto',
        vectors=(
            PdfVectorPathObservation(element_id='fsr:l', page=1, points_pt=((0.0, 0.0), (0.0, 10.0)), closed=False, metadata={'paint_operator': 'S'}),
            PdfVectorPathObservation(element_id='fsr:r', page=1, points_pt=((10.0, 0.0), (10.0, 10.0)), closed=False, metadata={'paint_operator': 'S'}),
            PdfVectorPathObservation(element_id='fsr:b', page=1, points_pt=((0.0, 0.0), (10.0, 0.0)), closed=False, metadata={'paint_operator': 'S'}),
            PdfVectorPathObservation(element_id='fsr:t', page=1, points_pt=((0.0, 10.0), (10.0, 10.0)), closed=False, metadata={'paint_operator': 'S'}),
            PdfVectorPathObservation(element_id='fsr:d1', page=1, points_pt=((0.0, 0.0), (10.0, 10.0)), closed=False, metadata={'paint_operator': 'S'}),
            PdfVectorPathObservation(element_id='fsr:d2', page=1, points_pt=((0.0, 10.0), (10.0, 0.0)), closed=False, metadata={'paint_operator': 'S'}),
        ),
        shape_signature='sig:four_seg_rect_proto',
    )
    filled_cluster = _VectorCluster(
        page=1,
        bbox_pt=(100.0, 100.0, 110.0, 110.0),
        center_pt=(105.0, 105.0),
        geometry_key='gk:solid_filled_quads_cluster',
        vectors=tuple(
            PdfVectorPathObservation(
                element_id=f'sfq:v{i}',
                page=1,
                points_pt=((100.0 + i, 100.0), (102.0 + i, 100.0), (102.0 + i, 110.0), (100.0 + i, 110.0)),
                closed=True,
                metadata={'paint_operator': 'f'},
            )
            for i in range(6)
        ),
        shape_signature='sig:solid_filled_quads_cluster',
    )
    assert _cluster_match_score(filled_cluster, proto) == 0.0


def test_prose_note_callout_leader_detected_and_explicit_circuit_preserved() -> None:
    """A 3-point bent leader with a horizontal shelf beside prose text is a note callout unless labeled with a circuit."""
    from oabm.importers.pdf_electrical.importer import (
        PdfTextObservation,
        _is_prose_note_callout_leader,
    )

    leader = PdfVectorPathObservation(
        element_id='p1:vector:callout1',
        page=1,
        points_pt=((100.0, 100.0), (115.0, 120.0), (145.0, 120.0)),
        closed=False,
        metadata={'paint_operator': 'S'},
    )
    prose_note = PdfTextObservation(
        element_id='p1:text:note1',
        page=1,
        text='(N) RECESSED OUTLET',
        x_pt=152.0,
        y_pt=120.0,
    )
    assert _is_prose_note_callout_leader((leader,), (prose_note,)) is True

    circuit_tag = PdfTextObservation(
        element_id='p1:text:ckt1',
        page=1,
        text='LP1-3',
        x_pt=120.0,
        y_pt=125.0,
    )
    assert (
        _is_prose_note_callout_leader(
            (leader,),
            (prose_note, circuit_tag),
            recognized_panels=('LP1',),
        )
        is False
    )


def test_cross_kind_equipment_tie_breaker_fails_closed_below_strong_score() -> None:
    from oabm.importers.pdf_electrical import PdfTextObservation
    from oabm.importers.pdf_electrical.importer import (
        _LegendEntry,
        _LegendRegion,
        _match_cluster_to_legend_entries,
    )

    region = _LegendRegion(
        page=1,
        method='title-match',
        rows=(),
        heading=None,
        confidence=0.95,
    )
    # Equipment prototype: 24x8 rectangle with 4 strokes
    equip_proto = _make_cluster(0.0, 0.0, 24.0, 8.0, 4, 'proto_panel')
    # Device prototype: 18x10 rectangle with 12 strokes
    dev_proto = _make_cluster(0.0, 40.0, 18.0, 10.0, 12, 'proto_dev')
    equip_entry = _LegendEntry(
        entity_kind='equipment',
        canonical_type='panelboard',
        confidence=0.95,
        prototype=equip_proto,
        label=PdfTextObservation(
            element_id='p1:text:eq', page=1, text='PANELBOARD', x_pt=40.0, y_pt=4.0
        ),
        region=region,
    )
    dev_entry = _LegendEntry(
        entity_kind='device',
        canonical_type='receptacle',
        confidence=0.95,
        prototype=dev_proto,
        label=PdfTextObservation(
            element_id='p1:text:dv', page=1, text='RECEPTACLE', x_pt=40.0, y_pt=44.0
        ),
        region=region,
    )

    # Ambiguous field cluster: 16x10 rectangle with 7 strokes -> near-tied between
    # equipment (4 strokes, delta 3) and device (12 strokes, delta 5) with score < 0.75.
    # Stroke-count tie-breaker must fail closed instead of emitting a phantom panelboard.
    field_cluster = _make_cluster(200.0, 200.0, 16.0, 10.0, 7, 'field_ambig')
    matched, diag = _match_cluster_to_legend_entries(
        field_cluster,
        (equip_entry, dev_entry),
    )
    assert matched is None
    assert diag.get('tie_breaker') is None
    assert diag.get('reason') == 'tie within margin'

    # A true panelboard match (identical geometry, score >= 0.75) still matches cleanly.
    exact_panel = _make_cluster(300.0, 200.0, 24.0, 8.0, 4, 'field_panel')
    matched_exact, _ = _match_cluster_to_legend_entries(
        exact_panel,
        (equip_entry, dev_entry),
    )
    assert matched_exact is not None
    assert matched_exact.entity_kind == 'equipment'
    assert matched_exact.canonical_type == 'panelboard'


def test_classify_semantic_text_skips_legend_intro_headings() -> None:
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _classify_semantic_text,
    )

    for heading in (
        'RECEPTACLE DESIGNATIONS AS FOLLOWS:',
        'CEILING MOUNTED RECEPTACLE FINISHES:',
        'LIGHTING FIXTURE ABBREVIATIONS:',
        'SWITCH DESIGNATIONS:',
    ):
        cls, ranked = _classify_semantic_text(
            heading,
            DEFAULT_SYMBOL_RULES,
            ambiguity_margin=0.05,
        )
        assert cls is None, f'heading {heading!r} should not classify as a device'
        assert ranked == []

    # Real legend device labels still classify normally.
    cls_real, _ = _classify_semantic_text(
        'DUPLEX RECEPTACLE - 20A 120V',
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert cls_real is not None
    assert cls_real[:2] == ('device', 'receptacle_duplex')
