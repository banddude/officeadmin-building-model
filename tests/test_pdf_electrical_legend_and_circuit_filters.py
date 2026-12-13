from __future__ import annotations

import pytest

from oabm.importers.pdf_electrical.importer import (
    DEFAULT_SYMBOL_RULES,
    _classify_semantic_text,
    _is_explicit_circuit_annotation,
)


@pytest.mark.parametrize(
    ("label", "expected_type"),
    [
        ("WALL MOUNTED CABLE T.V. OUTLET", "catv_outlet"),
        ("TV OUTLET, WALL MOUNTED", "catv_outlet"),
        ("T.V. OUTLET FLUSH CEILING MOUNTED", "catv_outlet"),
        ("DOUBLE DUPLEX RECEPTACLE, WALL MOUNTED", "receptacle_quad"),
        ("DOUBLE DUPLEX, WALL MOUNTED, WITH (1) GFCI RECEPTACLE AND (1) DUPLEX RECEPTACLE", "receptacle_quad"),
        ("COMBINATION DOUBLE DUPLEX: TWO ISOLATED GROUND RECEPTACLES, WALL MOUNTED", "combination_outlet"),
        ("COMBINATION TELEPHONE AND DATA OUTLET, WALL MOUNTED", "combination_outlet"),
        ("COMBINATION POWER AND TV OUTLET", "combination_outlet"),
        ("WALL-MOUNTED DOUBLE DUPLEX DATA OUTLET PLENUM", "data_outlet"),
        ("CCTV OUTLET", None),
    ],
)
def test_legend_outlet_and_receptacle_rule_variants(
    label: str,
    expected_type: str | None,
) -> None:
    classification, ranked = _classify_semantic_text(
        label,
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    if expected_type is None:
        assert classification is None
    else:
        assert classification is not None
        assert classification[:2] == ("device", expected_type)
        if expected_type == "combination_outlet" and "TELEPHONE" in label:
            assert len(ranked) == 1


def test_contractor_license_and_trailing_comma_model_numbers_are_not_circuit_tags() -> None:
    panels = {"C", "LP"}
    assert not _is_explicit_circuit_annotation("C-10 #987654", recognized_panels=panels)
    assert not _is_explicit_circuit_annotation("LIC. C-10 #1234567", recognized_panels=panels)
    assert not _is_explicit_circuit_annotation("MDL-40,", recognized_panels=panels)
    assert not _is_explicit_circuit_annotation("EQ-100,", recognized_panels=panels)
    # Recognized panels still surface malformed trailing commas for fail-closed handling.
    assert _is_explicit_circuit_annotation("LP-1,", recognized_panels=panels)
    assert _is_explicit_circuit_annotation("C-10", recognized_panels=panels)
