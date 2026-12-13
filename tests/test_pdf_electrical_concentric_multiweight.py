from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    DEFAULT_SYMBOL_RULES,
    PdfVectorPathObservation,
    _classify_semantic_text,
    _cluster_opaque_vectors_with_wiring_separation,
)


def _line(
    element_id: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    line_width_pt: float,
    page: int = 1,
) -> PdfVectorPathObservation:
    return PdfVectorPathObservation(
        element_id=element_id,
        page=page,
        points_pt=((x0, y0), (x1, y1)),
        closed=False,
        metadata={"line_width_pt": line_width_pt},
    )


def _square(
    element_id: str,
    cx: float,
    cy: float,
    half: float,
    *,
    line_width_pt: float,
    page: int = 1,
) -> PdfVectorPathObservation:
    return PdfVectorPathObservation(
        element_id=element_id,
        page=page,
        points_pt=(
            (cx - half, cy - half),
            (cx + half, cy - half),
            (cx + half, cy + half),
            (cx - half, cy + half),
        ),
        closed=True,
        metadata={"line_width_pt": line_width_pt},
    )


def test_recombine_concentric_crosshair_and_inner_core_keeps_wiring_excluded() -> None:
    vectors = [
        # Oversized heavy wiring chain triggers wiring separation for lw=0.72.
        _line("w_long", 200.0, 200.0, 320.0, 200.0, line_width_pt=0.72),
        # Multi-weight fixture: 2-stroke thin crosshair (18x18) + concentric heavy core (6x6).
        _line("s_h", 41.0, 50.0, 59.0, 50.0, line_width_pt=0.24),
        _line("s_v", 50.0, 41.0, 50.0, 59.0, line_width_pt=0.24),
        _square("w_core", 50.0, 50.0, 3.0, line_width_pt=0.72),
        _line("w_core_d1", 48.0, 48.0, 52.0, 52.0, line_width_pt=0.72),
    ]

    clusters = _cluster_opaque_vectors_with_wiring_separation(vectors)

    assert len(clusters) == 1
    ids = {v.element_id for v in clusters[0].vectors}
    assert ids == {"s_h", "s_v", "w_core", "w_core_d1"}


def test_does_not_mutate_multi_stroke_symbol_with_full_width_heavy_hatch() -> None:
    vectors = [
        # Oversized heavy wiring line triggers wiring separation for lw=1.32.
        _line("w_long", 300.0, 300.0, 420.0, 300.0, line_width_pt=1.32),
        # 4-stroke thin fixture box (36x18) with same-width heavy diagonal hatch.
        _line("b1", 10.0, 10.0, 46.0, 10.0, line_width_pt=0.24),
        _line("b2", 46.0, 10.0, 46.0, 28.0, line_width_pt=0.24),
        _line("b3", 46.0, 28.0, 10.0, 28.0, line_width_pt=0.24),
        _line("b4", 10.0, 28.0, 10.0, 10.0, line_width_pt=0.24),
        _line("h1", 10.0, 10.0, 46.0, 28.0, line_width_pt=1.32),
        _line("h2", 10.0, 28.0, 46.0, 10.0, line_width_pt=1.32),
    ]

    clusters = _cluster_opaque_vectors_with_wiring_separation(vectors)

    cluster_id_sets = [{v.element_id for v in c.vectors} for c in clusters]
    assert {"b1", "b2", "b3", "b4"} in cluster_id_sets
    assert {"h1", "h2"} in cluster_id_sets


def test_hyphenated_catalog_sw_segment_does_not_trigger_switch_rule() -> None:
    catalog_match, catalog_ambiguous = _classify_semantic_text(
        "SERIES 4 INCH - MODEL-RO-SW-1500L-35K",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert catalog_match is None
    assert not catalog_ambiguous

    bare_sw, bare_ambiguous = _classify_semantic_text(
        "SW",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert bare_sw is None
    assert len(bare_ambiguous) >= 2
