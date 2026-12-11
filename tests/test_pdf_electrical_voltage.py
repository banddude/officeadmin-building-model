"""Unit tests for electrical PDF voltage notation parsing."""

from oabm.importers.pdf_electrical.importer import _extract_voltage


def test_extract_voltage_parses_wye_systems() -> None:
    assert _extract_voltage(["480Y/277V", "3PH"]) == (480.0, "480Y/277V-3ph")
    assert _extract_voltage(["208Y/120V", "3PH"]) == (208.0, "208Y/120V-3ph")
    assert _extract_voltage(["208Y / 120 V"]) == (208.0, "208Y/120V")
    assert _extract_voltage(["120/240V", "1PH"]) == (240.0, "120/240V-1ph")
