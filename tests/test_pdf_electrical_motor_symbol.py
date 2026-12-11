"""Tests for standalone motor symbol classification in electrical legends."""

from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    DEFAULT_SYMBOL_RULES,
    PdfSymbolObservation,
    _classify_symbol,
)


def _sym(label: str) -> PdfSymbolObservation:
    return PdfSymbolObservation(
        element_id="s1",
        page=1,
        name=label,
        source_kind="legend",
        x_pt=10.0,
        y_pt=10.0,
    )


def test_standalone_motor_label_classifies_as_motor_equipment() -> None:
    match, candidates = _classify_symbol(
        _sym("MOTOR, CONNECT AS REQUIRED, HP INDICATED"),
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert match is not None
    assert match[0] == "equipment"
    assert match[1] == "motor"
    assert len(candidates) == 1


def test_motor_starter_and_motor_disconnect_do_not_collide_with_motor() -> None:
    starter, starter_candidates = _classify_symbol(
        _sym("MOTOR STARTER"),
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert starter is not None
    assert starter[1] == "motor_starter"
    assert len(starter_candidates) == 1

    disconnect, _ = _classify_symbol(
        _sym("MOTOR DISCONNECT SWITCH"),
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert disconnect is not None
    assert disconnect[1] != "motor"
