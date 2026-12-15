"""Synthetic tests for split-cell two-sided panel schedule parsing."""

from __future__ import annotations

from oabm.importers.pdf_electrical.importer import (
    PdfTextObservation,
    _panel_schedule_circuits,
)


def _txt(idx: int, text: str, x: float, y: float, *, page: int = 1) -> PdfTextObservation:
    return PdfTextObservation(
        page=page,
        text=text,
        x_pt=x,
        y_pt=y,
        element_id=f"p{page}:text:{idx:04d}",
        font_size_pt=9.0,
    )


def test_bare_panel_heading_split_two_sided_schedule_confirms_circuits() -> None:
    """A bare <N>PANEL heading above a symmetric BRKR/LOAD two-sided table confirms rows."""
    texts = [
        _txt(1, "<N>PANEL 'LP1'", 550.0, 2060.0),
        _txt(2, "DESCRIPTION DESCRIPTION", 570.0, 1990.0),
        _txt(3, "BRKR KVA LOAD KVA LOAD BRKR", 725.0, 1986.0),
        # Row 1: split odd/even cells
        _txt(4, "1", 540.0, 1952.0),
        _txt(5, "2", 1245.0, 1952.0),
        # Row 2: breaker trip glued before odd/even pair
        _txt(6, "203 4", 1060.0, 1924.0),
        # Row 3: breaker trip glued before odd, separate even
        _txt(7, "205", 1060.0, 1896.0),
        _txt(8, "6", 1245.0, 1894.0),
        # Row 4: clean odd/even pair in one cell
        _txt(9, "7 8", 540.0, 1866.0),
        # Row 5: decimal load glued before odd/even pair
        _txt(10, "0.0 0.09 10", 800.0, 1838.0),
        # Row 6: split odd/even cells
        _txt(11, "11", 540.0, 1810.0),
        _txt(12, "12", 1245.0, 1810.0),
        _txt(13, "SUBTOTAL", 670.0, 1780.0),
    ]
    schedules, consumed, confirmed = _panel_schedule_circuits(
        texts,
        [],
        recognized_panels={"LP1"},
    )
    assert confirmed == {"LP1"}
    assert schedules["LP1"] == set(range(1, 13))
    assert "p1:text:0001" in consumed
    assert "p1:text:0003" in consumed


def test_stacked_panel_wiring_schedules_with_field_label_tags() -> None:
    """Two stacked schedules with 'Panelboard | <TAG>' headers parse independently."""
    texts = [
        # Top schedule: Panel PA (circuits 1..8)
        _txt(1, "Panel Wiring Schedule (1-Phase)", 1250.0, 1520.0),
        _txt(2, "Panelboard", 1250.0, 1498.0),
        _txt(3, "PA", 1385.0, 1498.0),
        _txt(4, "Ckt.", 1254.0, 1456.0),
        _txt(5, "Brkr.", 1475.0, 1456.0),
        _txt(6, "Load Description", 1352.0, 1444.0),
        _txt(7, "Ckt.", 1915.0, 1456.0),
        _txt(8, "1", 1260.0, 1418.0),
        _txt(9, "2", 1920.0, 1418.0),
        _txt(10, "3", 1260.0, 1404.0),
        _txt(11, "4", 1920.0, 1404.0),
        _txt(12, "5", 1260.0, 1390.0),
        _txt(13, "6", 1920.0, 1390.0),
        _txt(14, "7", 1260.0, 1376.0),
        _txt(15, "8", 1920.0, 1376.0),
        _txt(16, "Connected Load:", 1530.0, 1340.0),
        # Bottom schedule: Panel PB (circuits 1..6)
        _txt(21, "Panel Wiring Schedule (1-Phase)", 1250.0, 990.0),
        _txt(22, "Panelboard", 1250.0, 968.0),
        _txt(23, "PB", 1385.0, 968.0),
        _txt(24, "Ckt.", 1254.0, 926.0),
        _txt(25, "Brkr.", 1475.0, 926.0),
        _txt(26, "Load Description", 1352.0, 914.0),
        _txt(27, "Ckt.", 1915.0, 926.0),
        _txt(28, "1", 1260.0, 888.0),
        _txt(29, "2", 1920.0, 888.0),
        _txt(30, "3", 1260.0, 874.0),
        _txt(31, "4", 1920.0, 874.0),
        _txt(32, "5", 1260.0, 860.0),
        _txt(33, "6", 1920.0, 860.0),
    ]
    schedules, _consumed, confirmed = _panel_schedule_circuits(
        texts,
        [],
        recognized_panels={"PA", "PB"},
    )
    assert confirmed == {"PA", "PB"}
    assert schedules["PA"] == set(range(1, 9))
    assert schedules["PB"] == set(range(1, 7))


def test_bare_panel_callout_without_schedule_table_does_not_register_schedule() -> None:
    """A bare panel callout with no schedule table below must not create an unconfirmed entry."""
    texts = [
        _txt(1, "<E>PANEL 'LP2'", 200.0, 800.0),
        _txt(2, "1", 200.0, 760.0),
        _txt(3, "2", 320.0, 760.0),
        _txt(4, "3", 200.0, 740.0),
        _txt(5, "4", 320.0, 740.0),
        _txt(6, "5", 200.0, 720.0),
        _txt(7, "6", 320.0, 720.0),
    ]
    schedules, _consumed, confirmed = _panel_schedule_circuits(
        texts,
        [],
        recognized_panels={"LP2"},
    )
    assert confirmed == set()
    assert "LP2" not in schedules
