from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    _VectorCluster,
    _cluster_match_score,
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
