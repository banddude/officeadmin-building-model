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


def test_commercial_legend_symbol_rules_classify_unambiguous_labels() -> None:
    cases = [
        ("COMBINATION MOTOR STARTER/DISCONNECT SWITCH, 3P", ("equipment", "motor_starter", 0.98)),
        ("MULTI-OUTLET ASSEMBLY, 20A", ("device", "receptacle", 0.95)),
        ("SURFACE PLUGMOLD STRIP", ("device", "receptacle", 0.95)),
        ("EMERGENCY POWER OFF STATION", ("device", "disconnect", 0.96)),
        ("EPO PUSHBUTTON", ("device", "disconnect", 0.96)),
        ("LOCKABLE TERMINAL CABINET", ("device", "junction_box", 0.92)),
        ("SECURITY ALARM MOTION SENSOR", ("device", "access_control_device", 0.96)),
        ("SECURITY ALARM DOOR CONTACT", ("device", "access_control_device", 0.96)),
        ("SECURITY ALARM PANIC BUTTON", ("device", "access_control_device", 0.96)),
        ("SECURITY ALARM KEYPAD", ("device", "access_control_device", 0.96)),
        ("SECURITY ALARM GLASS BREAK SENSOR", ("device", "access_control_device", 0.96)),
        ("WALL MICROPHONE OUTLET", ("device", "special_purpose_outlet", 0.95)),
    ]
    for label, expected in cases:
        classification, _ranked = _classify_semantic_text(
            label,
            DEFAULT_SYMBOL_RULES,
            ambiguity_margin=0.08,
        )
        assert classification == expected, f"{label!r} -> {classification!r}"


def test_commercial_legend_symbol_rules_preserve_higher_priority_guards() -> None:
    for label, expected_type in [
        ("TERMINAL CABINET PANELBOARD", "panelboard"),
        ("EPO PANELBOARD", "panelboard"),
        ("COMBINATION MICROPHONE OUTLET", "combination_outlet"),
    ]:
        classification, _ranked = _classify_semantic_text(
            label,
            DEFAULT_SYMBOL_RULES,
            ambiguity_margin=0.08,
        )
        assert classification is not None
        assert classification[1] == expected_type, f"{label!r} -> {classification!r}"
