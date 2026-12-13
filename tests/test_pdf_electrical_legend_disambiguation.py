from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    DEFAULT_SYMBOL_RULES,
    _classify_semantic_text,
)


def test_leading_sentence_precedence_resolves_trailing_install_notes() -> None:
    label = (
        'TELEVISION OUTLET AT WALL. '
        'INSTALL RECESSED RECEPTACLE AND J-BOX WITH CONDUIT ABOVE GRID.'
    )
    classification, _ranked = _classify_semantic_text(
        label,
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.08,
    )
    assert classification == ('device', 'catv_outlet', 1.0)


def test_power_infeed_junction_box_classifies_as_junction_box_power() -> None:
    label = (
        'CEILING POWER IN-FEED J-BOX FOR MODULAR DESKS. '
        'CONFIRM CIRCUIT QUANTITY PRIOR TO ROUGH-IN.'
    )
    classification, _ranked = _classify_semantic_text(
        label,
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.08,
    )
    assert classification == ('device', 'junction_box_power', 1.0)


def test_floor_mounted_data_and_duplex_box_classifies_as_combination_outlet() -> None:
    label = (
        'RECESSED FLOOR BOX WITH TELE/DATA JACK '
        'AND CONTROLLED DUPLEX OUTLET ASSEMBLY.'
    )
    classification, _ranked = _classify_semantic_text(
        label,
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.08,
    )
    assert classification == ('device', 'combination_outlet', 1.0)
