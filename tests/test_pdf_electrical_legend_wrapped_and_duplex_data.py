from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    DEFAULT_SYMBOL_RULES,
    PdfTextObservation,
    PdfVectorPathObservation,
    _classify_semantic_text,
    _cluster_match_score,
    _is_white_paint_vector,
    _legend_row_candidates,
    _make_vector_cluster,
)


def _rect_cluster(
    prefix: str,
    x0: float,
    y0: float,
    w: float,
    h: float,
    *,
    extra_lines: int = 2,
):
    vecs = [
        PdfVectorPathObservation(
            element_id=f"{prefix}:r",
            page=1,
            points_pt=((x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h), (x0, y0)),
            closed=True,
            metadata={"paint_operator": "S", "stroke_gray": 0.0, "line_width_pt": 0.6},
        ),
    ]
    for i in range(extra_lines):
        frac = (i + 1) / (extra_lines + 1)
        vecs.append(
            PdfVectorPathObservation(
                element_id=f"{prefix}:l{i}",
                page=1,
                points_pt=((x0, y0 + h * frac), (x0 + w, y0 + h * frac)),
                closed=False,
                metadata={"paint_operator": "S", "stroke_gray": 0.0, "line_width_pt": 0.6},
            )
        )
    return _make_vector_cluster(vecs)


def test_duplex_data_outlet_classifies_as_data_outlet_not_power_duplex() -> None:
    classification, ranked = _classify_semantic_text(
        "WALL-MOUNTED DOUBLE DUPLEX DATA OUTLET PLENUM",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert classification is not None and classification[:2] == ("device", "data_outlet")
    assert ranked[0]["canonical_type"] == "data_outlet"


def test_quad_telecom_outlet_classifies_as_data_outlet_not_power_quad() -> None:
    classification, _ranked = _classify_semantic_text(
        "FLUSH QUAD DATA OUTLET",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert classification is not None and classification[:2] == ("device", "data_outlet")


def test_wrapped_parenthetical_and_refer_to_continuations_preserve_legend_classification() -> None:
    c1 = _rect_cluster("s1", 100.0, 200.0, 18.0, 10.0)
    c2 = _rect_cluster("s2", 100.0, 150.0, 14.0, 12.0)
    texts = [
        PdfTextObservation(element_id="t1a", page=1, x_pt=130.0, y_pt=205.0, text="FLOOR MONUMENT COMBINATION OUTLET (DOUBLE DUPLEX ELECTRICAL"),
        PdfTextObservation(element_id="t1b", page=1, x_pt=130.0, y_pt=195.0, text="OUTLET AND DATA OUTLET)"),
        PdfTextObservation(element_id="t2a", page=1, x_pt=130.0, y_pt=156.0, text="WALL MOUNTED ELECTRICAL JUNCTION BOX HARDWIRED TO FIXTURE. REFER TO LIGHT"),
        PdfTextObservation(element_id="t2b", page=1, x_pt=130.0, y_pt=146.0, text="FIXTURE SCHEDULE FOR TYPE AND ELEVATION FOR HEIGHT."),
    ]
    rows = _legend_row_candidates([c1, c2], texts, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)
    by_label = {row.label.text: row.classification for row in rows}
    assert any("COMBINATION OUTLET" in k and v is not None and v[:2] == ("device", "combination_outlet") for k, v in by_label.items())
    assert any("JUNCTION BOX" in k and v is not None and v[:2] == ("device", "junction_box_power") for k, v in by_label.items())


def test_near_white_fill_wipeout_counts_as_white_paint_vector() -> None:
    wipeout = PdfVectorPathObservation(
        element_id="p1:v1",
        page=1,
        points_pt=((0.0, 0.0), (10.0, 0.0), (10.0, 6.0), (0.0, 6.0)),
        closed=True,
        metadata={"paint_operator": "f", "fill_gray": 0.9804},
    )
    visible = PdfVectorPathObservation(
        element_id="p1:v2",
        page=1,
        points_pt=((0.0, 0.0), (10.0, 0.0), (10.0, 6.0), (0.0, 6.0)),
        closed=True,
        metadata={"paint_operator": "f", "fill_gray": 0.85},
    )
    assert _is_white_paint_vector(wipeout) is True
    assert _is_white_paint_vector(visible) is False


def test_cluster_match_score_rejects_narrow_sliver_against_wide_symbol() -> None:
    proto = _rect_cluster("p", 0.0, 0.0, 14.0, 12.0, extra_lines=3)
    sliver = _rect_cluster("c", 50.0, 50.0, 2.4, 10.7, extra_lines=3)
    assert _cluster_match_score(sliver, proto) == 0.0
