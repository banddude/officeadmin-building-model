"""Tests ensuring pure-white CAD wipeouts / text masks never emit placed symbols."""

from __future__ import annotations

from oabm.importers.pdf_electrical import ElectricalPdfImporter
from oabm.importers.pdf_electrical.importer import (
    PdfElectricalDocument,
    PdfTextObservation,
    PdfVectorPathObservation,
    _cluster_small_vector_glyphs,
    _is_white_paint_vector,
)


def _rect_points(
    x0: float,
    y0: float,
    width: float,
    height: float,
) -> tuple[tuple[float, float], ...]:
    return (
        (x0, y0),
        (x0 + width, y0),
        (x0 + width, y0 + height),
        (x0, y0 + height),
        (x0, y0),
    )


def _rect_stroke_vectors(
    prefix: str,
    x0: float,
    y0: float,
    width: float,
    height: float,
    *,
    stroke_gray: float = 0.0,
) -> tuple[PdfVectorPathObservation, ...]:
    pts = _rect_points(x0, y0, width, height)
    return tuple(
        PdfVectorPathObservation(
            element_id=f"{prefix}:{idx}",
            page=1,
            points_pt=(pts[idx], pts[idx + 1]),
            closed=False,
            metadata={"paint_operator": "S", "stroke_gray": stroke_gray},
        )
        for idx in range(4)
    )


def test_is_white_paint_vector_distinguishes_invisible_white_from_visible_ink() -> None:
    pts = _rect_points(10.0, 10.0, 20.0, 10.0)
    white_fill = PdfVectorPathObservation(
        element_id="p1:v1",
        page=1,
        points_pt=pts,
        closed=True,
        metadata={"paint_operator": "f", "fill_gray": 1.0},
    )
    dark_fill = PdfVectorPathObservation(
        element_id="p1:v2",
        page=1,
        points_pt=pts,
        closed=True,
        metadata={"paint_operator": "f", "fill_gray": 0.0},
    )
    unknown_fill = PdfVectorPathObservation(
        element_id="p1:v3",
        page=1,
        points_pt=pts,
        closed=True,
        metadata={"paint_operator": "f"},
    )
    white_fill_and_stroke = PdfVectorPathObservation(
        element_id="p1:v4",
        page=1,
        points_pt=pts,
        closed=True,
        metadata={"paint_operator": "B", "fill_gray": 1.0, "stroke_gray": 1.0},
    )
    white_fill_dark_stroke = PdfVectorPathObservation(
        element_id="p1:v5",
        page=1,
        points_pt=pts,
        closed=True,
        metadata={"paint_operator": "B", "fill_gray": 1.0, "stroke_gray": 0.0},
    )
    white_stroke = PdfVectorPathObservation(
        element_id="p1:v6",
        page=1,
        points_pt=pts,
        closed=True,
        metadata={"paint_operator": "S", "stroke_gray": 1.0},
    )
    non_numeric_stroke = PdfVectorPathObservation(
        element_id="p1:v7",
        page=1,
        points_pt=pts,
        closed=True,
        metadata={"paint_operator": "S", "stroke_gray": "bright"},
    )

    assert _is_white_paint_vector(white_fill) is True
    assert _is_white_paint_vector(white_fill_and_stroke) is True
    assert _is_white_paint_vector(white_stroke) is True
    assert _is_white_paint_vector(dark_fill) is False
    assert _is_white_paint_vector(unknown_fill) is False
    assert _is_white_paint_vector(white_fill_dark_stroke) is False
    assert _is_white_paint_vector(non_numeric_stroke) is False


def test_cluster_small_vector_glyphs_skips_pure_white_knockouts_but_keeps_mixed_clusters() -> None:
    single_white_wipeout = PdfVectorPathObservation(
        element_id="p1:v_wipeout",
        page=1,
        points_pt=_rect_points(50.0, 50.0, 20.0, 10.0),
        closed=True,
        metadata={"paint_operator": "f", "fill_gray": 1.0},
    )
    tri_white_a = PdfVectorPathObservation(
        element_id="p1:v_tri_a",
        page=1,
        points_pt=((120.0, 50.0), (140.0, 50.0), (140.0, 60.0), (120.0, 50.0)),
        closed=True,
        metadata={"paint_operator": "f", "fill_gray": 1.0},
    )
    tri_white_b = PdfVectorPathObservation(
        element_id="p1:v_tri_b",
        page=1,
        points_pt=((120.0, 50.0), (140.0, 60.0), (120.0, 60.0), (120.0, 50.0)),
        closed=True,
        metadata={"paint_operator": "f", "fill_gray": 1.0},
    )
    dark_box = PdfVectorPathObservation(
        element_id="p1:v_dark",
        page=1,
        points_pt=_rect_points(200.0, 50.0, 20.0, 10.0),
        closed=True,
        metadata={"paint_operator": "S", "stroke_gray": 0.0},
    )
    knockout_behind_dark = PdfVectorPathObservation(
        element_id="p1:v_ko_behind",
        page=1,
        points_pt=_rect_points(200.0, 50.0, 20.0, 10.0),
        closed=True,
        metadata={"paint_operator": "f", "fill_gray": 1.0},
    )

    clusters = _cluster_small_vector_glyphs(
        (
            single_white_wipeout,
            tri_white_a,
            tri_white_b,
            dark_box,
            knockout_behind_dark,
        )
    )

    assert len(clusters) == 1
    assert set(clusters[0].source_element_ids) == {"p1:v_dark", "p1:v_ko_behind"}


def test_white_text_mask_wipeouts_never_match_legend_prototypes() -> None:
    """Opaque white text-background masks must not become false equipment/devices."""
    vectors: list[PdfVectorPathObservation] = [
        # Legend row 1 prototype: 16x11 rectangle (4 dark strokes) -> TRANSFORMER
        *_rect_stroke_vectors("p1:leg_xform", 100.0, 600.0, 16.0, 11.0),
        # Legend row 2 prototype: 28x11 rectangle + diagonal (5 dark strokes) -> LED LIGHT FIXTURE
        *_rect_stroke_vectors("p1:leg_lum", 100.0, 560.0, 28.0, 11.0),
        PdfVectorPathObservation(
            element_id="p1:leg_lum:diag",
            page=1,
            points_pt=((100.0, 560.0), (128.0, 571.0)),
            closed=False,
            metadata={"paint_operator": "S", "stroke_gray": 0.0},
        ),
        # Field wipeout 1: pure white fill rectangle identical in size to transformer prototype
        PdfVectorPathObservation(
            element_id="p1:wipeout_1",
            page=1,
            points_pt=_rect_points(420.0, 320.0, 16.0, 11.0),
            closed=True,
            metadata={"paint_operator": "f", "fill_gray": 1.0},
        ),
        # Field wipeout 2: pure white fill rectangle matching luminaire aspect
        PdfVectorPathObservation(
            element_id="p1:wipeout_2",
            page=1,
            points_pt=_rect_points(520.0, 320.0, 28.0, 11.0),
            closed=True,
            metadata={"paint_operator": "f", "fill_gray": 1.0},
        ),
        # Field wipeout 3: pure white fill-stroke rectangle
        PdfVectorPathObservation(
            element_id="p1:wipeout_3",
            page=1,
            points_pt=_rect_points(620.0, 320.0, 16.0, 11.0),
            closed=True,
            metadata={"paint_operator": "B", "fill_gray": 1.0, "stroke_gray": 1.0},
        ),
        # Real placed transformer in the field: dark strokes matching prototype
        *_rect_stroke_vectors("p1:real_xform", 420.0, 180.0, 16.0, 11.0),
    ]
    texts: tuple[PdfTextObservation, ...] = (
        PdfTextObservation(
            element_id="p1:t_hdr",
            page=1,
            text="ELECTRICAL LEGEND:",
            x_pt=140.0,
            y_pt=640.0,
        ),
        PdfTextObservation(
            element_id="p1:t_xform",
            page=1,
            text="TRANSFORMER, MOUNTING AS NOTED",
            x_pt=140.0,
            y_pt=605.0,
        ),
        PdfTextObservation(
            element_id="p1:t_lum",
            page=1,
            text="LED LIGHT FIXTURE",
            x_pt=140.0,
            y_pt=565.0,
        ),
    )
    doc = PdfElectricalDocument(
        source_id="synthetic-white-wipeout-test",
        page_count=1,
        texts=texts,
        vectors=tuple(vectors),
    )

    model = ElectricalPdfImporter().import_document(doc)

    assert len(model.electrical_equipment) == 1
    assert model.electrical_equipment[0].equipment_type == "transformer"
    assert len(model.electrical_devices) == 0
    pe = model.attributes["pdf_electrical"]
    unresolved_ids = {
        eid
        for item in pe.get("unresolved_observations", ())
        for eid in item.get("source_element_ids", ())
    }
    assert "p1:wipeout_1" not in unresolved_ids
    assert "p1:wipeout_2" not in unresolved_ids
    assert "p1:wipeout_3" not in unresolved_ids
