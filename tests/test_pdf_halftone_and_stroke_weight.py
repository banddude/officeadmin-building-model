from __future__ import annotations

from oabm.importers.pdf_electrical import importer as pdf_electrical_importer
from oabm.importers.pdf_electrical.importer import (
    PdfElectricalDocument,
    PdfVectorPathObservation,
    _glyph_clusters,
    _screened_background_vector_ids,
)


def _seg(
    element_id: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    page: int = 1,
    stroke_gray: float | None = 0.0,
    line_width_pt: float | None = 0.24,
    paint_operator: str = "S",
) -> PdfVectorPathObservation:
    metadata: dict[str, object] = {"paint_operator": paint_operator}
    if stroke_gray is not None:
        metadata["stroke_gray"] = stroke_gray
    if line_width_pt is not None:
        metadata["line_width_pt"] = line_width_pt
    return PdfVectorPathObservation(
        element_id=element_id,
        page=page,
        points_pt=((x0, y0), (x1, y1)),
        closed=False,
        metadata=metadata,
    )


def _doc(vectors: tuple[PdfVectorPathObservation, ...]) -> PdfElectricalDocument:
    return PdfElectricalDocument(
        source_id="synthetic.pdf",
        page_count=1,
        texts=(),
        vectors=vectors,
        symbols=(),
    )


def test_halftone_gray_strokes_are_screened_on_dark_foreground_page() -> None:
    fg = _seg("v_fg", 10.0, 10.0, 20.0, 10.0, stroke_gray=0.0)
    bg = _seg("v_bg", 10.0, 10.0, 40.0, 10.0, stroke_gray=0.80)
    fill_only = _seg(
        "v_fill", 50.0, 50.0, 60.0, 60.0, stroke_gray=0.85, paint_operator="f"
    )
    screened = _screened_background_vector_ids((fg, bg, fill_only))
    assert screened == {"v_bg"}


def test_all_gray_page_keeps_all_strokes_unscreened() -> None:
    g1 = _seg("v_g1", 10.0, 10.0, 20.0, 10.0, stroke_gray=0.80)
    g2 = _seg("v_g2", 20.0, 10.0, 20.0, 20.0, stroke_gray=0.85)
    assert _screened_background_vector_ids((g1, g2)) == set()


def test_thick_wiring_chain_does_not_swallow_thin_device_symbol() -> None:
    # Compact 10x10 thin device symbol at (100, 100)
    symbol = (
        _seg("sym_1", 100.0, 100.0, 110.0, 100.0, line_width_pt=0.24),
        _seg("sym_2", 110.0, 100.0, 110.0, 110.0, line_width_pt=0.24),
        _seg("sym_3", 110.0, 110.0, 100.0, 110.0, line_width_pt=0.24),
        _seg("sym_4", 100.0, 110.0, 100.0, 100.0, line_width_pt=0.24),
    )
    # Thick circuit homerun arc chain (> 54pt) touching the symbol at (110, 105)
    wiring = tuple(
        _seg(
            f"wire_{i}",
            110.0 + i * 10.0,
            105.0 + (i % 2) * 2.0,
            120.0 + i * 10.0,
            105.0 + ((i + 1) % 2) * 2.0,
            line_width_pt=1.08,
        )
        for i in range(6)
    )
    vectors = symbol + wiring
    clusters = _glyph_clusters(_doc(vectors), vectors)
    sym_clusters = [
        c for c in clusters if set(c.source_element_ids) == {"sym_1", "sym_2", "sym_3", "sym_4"}
    ]
    assert len(sym_clusters) == 1


def test_compact_multi_weight_legend_symbol_stays_intact() -> None:
    # A compact 12x10 symbol combining thin 0.24pt outline and thick 1.68pt accent bar
    # with no oversized thick wiring chains on the page must remain a single cluster.
    vectors = (
        _seg("leg_1", 20.0, 20.0, 32.0, 20.0, line_width_pt=0.24),
        _seg("leg_2", 32.0, 20.0, 32.0, 30.0, line_width_pt=0.24),
        _seg("leg_3", 32.0, 30.0, 20.0, 30.0, line_width_pt=0.24),
        _seg("leg_4", 20.0, 30.0, 20.0, 20.0, line_width_pt=0.24),
        _seg("leg_bar", 22.0, 25.0, 30.0, 25.0, line_width_pt=1.68),
    )
    clusters = _glyph_clusters(_doc(vectors), vectors)
    assert len(clusters) == 1
    assert set(clusters[0].source_element_ids) == {
        "leg_1",
        "leg_2",
        "leg_3",
        "leg_4",
        "leg_bar",
    }
