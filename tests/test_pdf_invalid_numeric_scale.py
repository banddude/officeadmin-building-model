"""Fail closed on malformed numeric scales and explicit NTS conflicts."""
from dataclasses import replace

import pytest

from oabm.importers.pdf_architecture import import_architectural_pdf
from oabm.importers.pdf_architecture.extract import extract_pdf
from oabm.importers.pdf_architecture.importer import (
    _find_dimension, _resolve_scale, printed_sheet_scale,
)
from oabm.importers.pdf_architecture.types import (
    PdfPageObservation, PdfTextObservation, ScaleOverride,
)
from test_pdf_importer_ti_regressions import _architecture_commands, _write_sheet


@pytest.mark.parametrize("annotation", [
    'SCALE: 1/0" = 1\'-0"',
    'SCALE: 1/8" = 1\'-1/0"',
    'SCALE: 0" = 1\'-0"',
    'SCALE: -1/8" = 1\'-0"',
    'SCALE: 1/8" = -1\'-0"',
    "SCALE: 1:0",
    "SCALE: 1:-100",
])
def test_invalid_numeric_scale_refuses_generated_floor_plan(tmp_path, annotation):
    path = tmp_path / "synthetic-invalid-scale.pdf"
    _write_sheet(path, _architecture_commands(annotation))
    page = extract_pdf(path).pages[0]
    assert printed_sheet_scale(page) is None
    diagnostics = []
    assert _resolve_scale(page, None, diagnostics) is None
    assert diagnostics[0]["code"] == "scale_invalid"
    assert diagnostics[0]["source_element_ids"]
    model = import_architectural_pdf(path, source_id="synthetic:invalid-scale")
    assert not model.walls
    assert not any(row["status"] == "resolved"
                   for row in model.attributes["pdf_architecture"]["drawing_regions"])


def _page(*values):
    return PdfPageObservation(
        page_number=1, width_pt=1000, height_pt=800,
        texts=tuple(PdfTextObservation(f"text:{i}", value, (10, 10+i*20, 200, 20+i*20))
                    for i, value in enumerate(values)),
    )


@pytest.mark.parametrize("invalid", [
    'SCALE: 1/0" = 1\'-0"',
    "SCALE: 1:" + "9" * 400,
    "SCALE: 1:0",
])
def test_valid_candidate_cannot_hide_invalid_annotation(invalid):
    page = _page("SCALE: 1:100", invalid)
    diagnostics = []
    assert printed_sheet_scale(page) is None
    assert _resolve_scale(page, None, diagnostics) is None
    assert diagnostics[0]["code"] == "scale_invalid"
    assert diagnostics[0]["source_element_ids"] == ["text:1"]
    override = ScaleOverride(1, 0.0254 * 100 / 72)
    assert _resolve_scale(page, override, []).meters_per_point == override.meters_per_point


@pytest.mark.parametrize("marker", ["NTS", "NOT TO SCALE", "SCALE: N.T.S."])
def test_local_not_to_scale_blocks_inheritance_and_conflicting_candidate(marker):
    local = _page(marker)
    inherited = _page("SCALE: 1:100")
    diagnostics = []
    assert _resolve_scale(local, None, diagnostics, sheet_texts=inherited.texts) is None
    assert diagnostics[0]["code"] == "scale_unresolved"
    combined = replace(local, texts=(*local.texts, *inherited.texts))
    diagnostics = []
    assert printed_sheet_scale(combined) is None
    assert _resolve_scale(combined, None, diagnostics) is None
    assert diagnostics[0]["code"] == "scale_conflict"


@pytest.mark.parametrize("annotation,ratio", [
    ('SCALE: 1 1/2" = 1\'-0"', 8),
    ('SCALE: 1/8" = 1\'-6"', 144),
    ('SCALE: 1/8” = 1’-0”', 96),
    ('SCALE: 1:100', 100),
])
def test_valid_scale_arithmetic_and_exact_evidence(annotation, ratio):
    page = _page(annotation)
    result = printed_sheet_scale(page)
    assert result is not None
    assert result[0] == pytest.approx(ratio * 0.0254 / 72)
    assert result[2] == "text:0"


def test_malformed_dimension_does_not_crash_or_return_infinite_length():
    assert _find_dimension('1/0"') is None
    assert _find_dimension('1\'-1/0"') is None
    assert _find_dimension('9'*400 + '"') is None
    assert _find_dimension('1\'-6"')[0] == pytest.approx(18 * 0.0254)
