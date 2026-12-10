"""Tests for voltage drop and available fault current summary report (#233)."""

from oabm.reports.voltage_drop_fault_current import (
    ConductorRunSpec,
    FaultCurrentNode,
    TransformerSpec,
    build_voltage_drop_fault_summary,
)


def test_voltage_drop_and_fault_current_summary_flags_violations():
    runs = [
        ConductorRunSpec(
            run_id="F-MDP-LP1",
            kind="feeder",
            voltage_v=208.0,
            phase_count=3,
            load_amps=160.0,
            length_ft=80.0,
            conductor_size="3/0 AWG",
        ),
        ConductorRunSpec(
            run_id="LP1-14",
            kind="branch",
            voltage_v=120.0,
            phase_count=1,
            load_amps=16.0,
            length_ft=150.0,
            conductor_size="12 AWG",
            upstream_vd_pct=1.0,
        ),
    ]
    tx = TransformerSpec(kva=300.0, secondary_voltage_v=208.0, phase_count=3, impedance_pct=2.5)
    nodes = [
        FaultCurrentNode(
            node_id="MDP",
            parent_id=None,
            conductor_size="500 kcmil",
            length_ft=40.0,
            parallel_sets=2,
            equipment_aic_rating_amps=22000.0,
        ),
        FaultCurrentNode(
            node_id="LP1",
            parent_id="MDP",
            conductor_size="3/0 AWG",
            length_ft=80.0,
            parallel_sets=1,
            equipment_aic_rating_amps=22000.0,
        ),
    ]

    summary = build_voltage_drop_fault_summary(runs, tx, nodes)
    assert summary.voltage_drop_results[0].exceeds_run_limit is False
    # 150 ft of 12 AWG at 16A on 120V is ~7.9% VD -> flagged
    assert summary.voltage_drop_results[1].exceeds_run_limit is True
    assert summary.voltage_drop_results[1].exceeds_combined_limit is True
    assert summary.vd_violation_count == 1

    # 300 kVA 208V 3ph @ 2.5%Z -> ~33.3 kA at transformer; 40 ft parallel 500 kcmil stays >22 kA -> flagged
    mdp_fc = summary.fault_current_results[0]
    lp1_fc = summary.fault_current_results[1]
    assert mdp_fc.available_fault_amps > lp1_fc.available_fault_amps > 0
    assert mdp_fc.aic_adequate is False
    assert lp1_fc.aic_adequate is True
    assert summary.aic_violation_count == 1
    assert "EXCEEDS AIC" in summary.markdown
    assert "LP1-14" in summary.markdown
