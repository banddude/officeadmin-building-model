from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    PdfVectorPathObservation,
    _cluster_match_score,
    _make_vector_cluster,
)


def _grid_cluster(
    prefix: str,
    width: float,
    height: float,
    strokes: int,
) -> object:
    vectors = []
    for idx in range(strokes):
        frac = idx / max(strokes - 1, 1)
        y = frac * height
        vectors.append(
            PdfVectorPathObservation(
                element_id=f"{prefix}:{idx}",
                page=1,
                points_pt=((0.0, y), (width, y)),
                closed=False,
                metadata={"line_width_pt": 0.5},
            )
        )
    return _make_vector_cluster(tuple(vectors))


def test_rejects_candidate_below_0_40_scale_ratio() -> None:
    prototype = _grid_cluster("proto", 9.0, 12.8, 12)
    too_small = _grid_cluster("small", 4.5, 4.5, 12)  # 4.5 / 12.8 = 0.352 < 0.40
    valid_half = _grid_cluster("half", 4.5, 6.4, 12)  # 6.4 / 12.8 = 0.50 >= 0.40

    assert _cluster_match_score(too_small, prototype) == 0.0
    assert _cluster_match_score(valid_half, prototype) > 0.5


def test_rejects_excessive_stroke_count_against_complex_prototype() -> None:
    prototype = _grid_cluster("proto", 10.0, 10.0, 12)
    dense_logo = _grid_cluster("logo", 12.0, 12.0, 80)  # 80 > 12 * 5

    assert _cluster_match_score(dense_logo, prototype) == 0.0
