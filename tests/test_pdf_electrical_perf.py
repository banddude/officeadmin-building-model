from __future__ import annotations

import time

from oabm.importers.pdf_electrical.importer import (
    _cluster_small_vector_glyphs,
    _point_path_distance_pt,
    _point_within_component_distance_pt,
    _point_within_path_distance_pt,
)
from oabm.importers.pdf_electrical.importer import PdfVectorPathObservation


def test_cluster_small_vector_glyphs_dense_cell_stays_fast() -> None:
    # Simulate a dense hatch cell with 600 overlapping short strokes plus an
    # isolated small 2-stroke glyph elsewhere on the page.
    vectors: list[PdfVectorPathObservation] = []
    for index in range(600):
        offset = (index % 20) * 0.1
        vectors.append(
            PdfVectorPathObservation(
                element_id=f"p1:vec:hatch:{index}",
                page=1,
                points_pt=((100.0 + offset, 100.0), (103.0 + offset, 103.0)),
            )
        )
    vectors.append(
        PdfVectorPathObservation(
            element_id="p1:vec:glyph:0",
            page=1,
            points_pt=((300.0, 300.0), (306.0, 300.0)),
        )
    )
    vectors.append(
        PdfVectorPathObservation(
            element_id="p1:vec:glyph:1",
            page=1,
            points_pt=((303.0, 297.0), (303.0, 303.0)),
        )
    )

    started = time.monotonic()
    clusters = _cluster_small_vector_glyphs(vectors)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert len(clusters) == 2
    sizes = sorted(len(cluster.vectors) for cluster in clusters)
    assert sizes == [2, 600]


def test_point_within_component_distance_matches_exact_distance() -> None:
    open_seg = PdfVectorPathObservation(
        element_id="p1:vec:0",
        page=1,
        points_pt=((10.0, 10.0), (20.0, 10.0)),
    )
    closed_box = PdfVectorPathObservation(
        element_id="p1:vec:1",
        page=1,
        points_pt=((50.0, 50.0), (60.0, 50.0), (60.0, 60.0), (50.0, 60.0)),
        closed=True,
    )
    component = (open_seg, closed_box)
    for point in ((15.0, 11.5), (15.0, 13.0), (55.0, 59.0), (100.0, 100.0)):
        for tol in (0.5, 1.5, 2.5):
            expected_seg = _point_path_distance_pt(point, open_seg) <= tol
            assert _point_within_path_distance_pt(point, open_seg, tol) is expected_seg
            expected_box = _point_path_distance_pt(point, closed_box) <= tol
            assert _point_within_path_distance_pt(point, closed_box, tol) is expected_box
            expected_comp = (
                min(_point_path_distance_pt(point, v) for v in component) <= tol
            )
            assert (
                _point_within_component_distance_pt(point, component, tol)
                is expected_comp
            )
