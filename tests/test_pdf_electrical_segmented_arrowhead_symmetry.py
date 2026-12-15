from oabm.importers.pdf_electrical.importer import _detect_segmented_homerun_arrowheads
from oabm.importers.pdf_electrical import PdfVectorPathObservation


def test_segmented_homerun_arrowheads_reject_right_triangles_and_accept_symmetric_isosceles():
    # Two right triangles forming a thin tessellated bar (14.6 x 2.9 pt):
    # legs differ by <2%, but the apex does not project onto the base midpoint.
    right_tri_closed = PdfVectorPathObservation(
        element_id="p1:vector:right-tri-closed",
        page=1,
        points_pt=((0.0, 0.0), (14.6, 0.0), (0.0, 2.9)),
        closed=True,
        source_kind="vector_path",
        metadata={"paint_operator": "b"},
    )
    # Segmented right triangle (3 separate 2-pt edges)
    right_tri_segs = [
        PdfVectorPathObservation(
            element_id="p1:vector:rt-s1",
            page=1,
            points_pt=((50.0, 0.0), (64.6, 0.0)),
            closed=False,
            source_kind="vector_path",
            metadata={"paint_operator": "S"},
        ),
        PdfVectorPathObservation(
            element_id="p1:vector:rt-s2",
            page=1,
            points_pt=((64.6, 0.0), (50.0, 2.9)),
            closed=False,
            source_kind="vector_path",
            metadata={"paint_operator": "S"},
        ),
        PdfVectorPathObservation(
            element_id="p1:vector:rt-s3",
            page=1,
            points_pt=((50.0, 2.9), (50.0, 0.0)),
            closed=False,
            source_kind="vector_path",
            metadata={"paint_operator": "S"},
        ),
    ]
    # Genuine symmetric acute isosceles closed arrowhead
    sym_arrow_closed = PdfVectorPathObservation(
        element_id="p1:vector:sym-closed",
        page=1,
        points_pt=((100.0, 0.0), (110.0, 1.5), (100.0, 3.0)),
        closed=True,
        source_kind="vector_path",
        metadata={"paint_operator": "b"},
    )

    synthetic, consumed = _detect_segmented_homerun_arrowheads(
        [right_tri_closed, *right_tri_segs, sym_arrow_closed],
        excluded_ids=set(),
    )
    assert [v.element_id for v in synthetic] == ["p1:vector:sym-closed"]
    assert "p1:vector:right-tri-closed" not in consumed
    assert "p1:vector:rt-s1" not in consumed
