"""Tests for utility service lateral sizing and trench handoff (#232)."""

import pytest

from oabm.electrical.service_lateral import ServiceLateralSpec, plan_service_lateral


def test_sce_800a_underground_parallel_lateral():
    plan = plan_service_lateral(
        ServiceLateralSpec(
            utility="SCE",
            service_amps=800,
            voltage="120/208V",
            phase_count=3,
            length_ft=320.0,
            underground=True,
            contractor_installs_conduit=True,
            utility_pulls_conductors=True,
            bend_count_90_deg=2,
            spare_conduit_count=1,
        )
    )
    assert plan.parallel_sets == 2
    assert plan.phase_conductor_size == "500 kcmil"
    assert plan.gec_conductor_size == "1/0 AWG"
    assert plan.conduit_trade_size_in == 4.0
    assert plan.conduit_count == 3
    assert plan.sweep_radius_in == 36.0
    assert plan.sweep_count == 6
    assert plan.pull_box_count == 1
    assert plan.total_conduit_ft == 960.0
    assert plan.contractor_conductor_ft == 0.0
    assert plan.utility_conductor_ft == pytest.approx((320.0 + 20.0) * 4 * 2)
    assert plan.trench_feed is not None
    assert plan.trench_feed.min_cover_depth_in == 36.0
    assert plan.trench_feed.conduit_count == 3


def test_ladwp_200a_overhead_contractor_conductors():
    plan = plan_service_lateral(
        ServiceLateralSpec(
            utility="LADWP",
            service_amps=200,
            voltage="120/240V",
            phase_count=1,
            length_ft=60.0,
            underground=False,
            contractor_installs_conduit=True,
            utility_pulls_conductors=False,
        )
    )
    assert plan.parallel_sets == 1
    assert plan.phase_conductor_size == "3/0 AWG"
    assert plan.gec_conductor_size == "4 AWG"
    assert plan.trench_feed is None
    assert plan.pull_box_count == 0
    assert plan.contractor_conductor_ft == pytest.approx((60.0 + 20.0) * 3)
    assert plan.utility_conductor_ft == 0.0
