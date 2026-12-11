"""Tests for schedule_reviews matching colon-style Revit/MEP panel schedule headings."""

from __future__ import annotations

from oabm.importers.pdf_electrical.importer import _match_panel_schedule_heading


def test_match_panel_schedule_heading_supports_standard_and_colon_styles() -> None:
    m1 = _match_panel_schedule_heading("PANEL LP-1 SCHEDULE")
    assert m1 is not None and m1.group("panel") == "LP-1"

    m2 = _match_panel_schedule_heading("Branch Panel: 1H1")
    assert m2 is not None and m2.group("panel") == "1H1"

    m3 = _match_panel_schedule_heading("Distribution Panel: MDP-1")
    assert m3 is not None and m3.group("panel") == "MDP-1"

    assert _match_panel_schedule_heading("See panel: LP-1 for additional details") is None
