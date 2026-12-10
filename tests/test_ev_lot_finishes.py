"""Tests for EV parking-lot finishes and concrete pad takeoff (#230)."""

import pytest

from oabm.quantities.ev_lot_finishes import EvStallGroup, compute_ev_lot_finishes


def test_pedestal_and_wall_mounted_ev_lot_takeoff():
    takeoff = compute_ev_lot_finishes(
        [
            EvStallGroup(
                group_id="lot-north",
                stall_count=6,
                pedestal_count=3,
                ada_stall_count=1,
                wall_mounted=False,
                bollards_per_pedestal=2,
            ),
            EvStallGroup(
                group_id="garage-wall",
                stall_count=2,
                pedestal_count=2,
                ada_stall_count=0,
                wall_mounted=True,
                wheel_stop_per_stall=False,
            ),
        ]
    )
    assert takeoff.total_stalls == 8
    assert takeoff.ada_stalls == 1
    assert takeoff.pedestal_pads_ea == 3
    assert takeoff.bollards_ea == 6
    assert takeoff.wheel_stops_ea == 6
    assert takeoff.ev_signs_ea == 8
    assert takeoff.ada_signs_ea == 1
    assert takeoff.stencil_markings_ea == 9
    assert takeoff.stub_up_elbows_ea == 10
    assert takeoff.stub_up_conduit_lf == pytest.approx(50.0)
    assert takeoff.pad_concrete_cy > 0
    assert takeoff.bollard_concrete_cy > 0


def test_flags_missing_ada_stall_when_four_or_more_stalls():
    takeoff = compute_ev_lot_finishes(
        [EvStallGroup(group_id="lot-west", stall_count=4, pedestal_count=2, ada_stall_count=0)]
    )
    assert any("ADA" in note for note in takeoff.notes)
