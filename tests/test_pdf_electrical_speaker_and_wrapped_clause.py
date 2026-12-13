from __future__ import annotations

import pytest

from oabm.importers.pdf_electrical.importer import (
    DEFAULT_SYMBOL_RULES,
    PdfTextObservation,
    PdfVectorPathObservation,
    _classify_semantic_text,
    _legend_row_candidates,
    _make_vector_cluster,
)


def _sample_box(prefix: str, x0: float, y0: float):
    vecs = [
        PdfVectorPathObservation(
            element_id=f"{prefix}:r",
            page=1,
            points_pt=((x0, y0), (x0 + 14.0, y0), (x0 + 14.0, y0 + 10.0), (x0, y0 + 10.0), (x0, y0)),
            closed=True,
            metadata={"paint_operator": "S", "stroke_gray": 0.0, "line_width_pt": 0.6},
        ),
        PdfVectorPathObservation(
            element_id=f"{prefix}:l",
            page=1,
            points_pt=((x0, y0 + 5.0), (x0 + 14.0, y0 + 5.0)),
            closed=False,
            metadata={"paint_operator": "S", "stroke_gray": 0.0, "line_width_pt": 0.6},
        ),
    ]
    return _make_vector_cluster(vecs)


@pytest.mark.parametrize(
    ("label", "expected_type"),
    [
        ('SURFACE WALL MOUNTED SPEAKER, "V" INDICATES VOLUME CONTROL.', "speaker"),
        ('CEILING FLUSH MOUNTED SPEAKER, "V" DENOTES VOLUME CONTROL.', "speaker"),
        ("SPEAKER LEVEL CONTROL", None),
        ("SPEAKER VOLUME CONTROL", None),
        ("VOLUME CONTROL, WALL MOUNTED", None),
        ("FIRE ALARM HORN/SPEAKER", None),
        ("DUPLEX RECEPTACLES WITH TWO USB CHARGING PORTS", "receptacle_duplex"),
        ("QUAD RECEPTACLES WITH TWO USB CHARGING PORTS", "receptacle_quad"),
    ],
)
def test_speaker_modifier_and_plural_receptacle_rules(
    label: str,
    expected_type: str | None,
) -> None:
    classification, _ranked = _classify_semantic_text(
        label,
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.08,
    )
    if expected_type is None:
        assert classification is None
    else:
        assert classification is not None
        assert classification[:2] == ("device", expected_type)


def test_wrapped_clause_continuation_preserves_quad_classification() -> None:
    c1 = _sample_box("s1", 100.0, 200.0)
    texts = [
        PdfTextObservation(
            element_id="t1a",
            page=1,
            x_pt=130.0,
            y_pt=205.0,
            text="QUAD RECEPTACLE, WALL MOUNTED, WITH (1) GFCI AND (1)",
        ),
        PdfTextObservation(
            element_id="t1b",
            page=1,
            x_pt=130.0,
            y_pt=195.0,
            text="DUPLEX RECEPTACLE CONNECTED ON LOAD SIDE OF GFCI.",
        ),
    ]
    rows = _legend_row_candidates([c1], texts, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.08)
    assert len(rows) == 1
    assert rows[0].classification is not None
    assert rows[0].classification[:2] == ("device", "receptacle_quad")
