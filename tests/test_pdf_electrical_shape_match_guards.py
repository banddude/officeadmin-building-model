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
