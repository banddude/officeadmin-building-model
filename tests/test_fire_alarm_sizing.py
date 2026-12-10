from __future__ import annotations

import math

from oabm.electrical.fire_alarm_sizing import (
    BatteryCalcInput,
    NacCircuitInput,
    compute_facp_battery_sizing,
    compute_nac_voltage_drop,
)


def test_nac_voltage_drop_pass_and_fail():
    ok = compute_nac_voltage_drop(
        NacCircuitInput(circuit_id="NAC-1", wire_awg="14", one_way_length_ft=250.0, total_alarm_amps=1.5)
    )
    assert ok.compliant is True
    assert ok.eol_voltage_v >= 16.0

    bad = compute_nac_voltage_drop(
        NacCircuitInput(circuit_id="NAC-2", wire_awg="18", one_way_length_ft=300.0, total_alarm_amps=1.5)
    )
    assert bad.compliant is False
    assert bad.eol_voltage_v < 16.0


def test_facp_battery_standby_calculation():
    res = compute_facp_battery_sizing(
        BatteryCalcInput(standby_amps=0.35, alarm_amps=3.6, standby_hours=24.0, alarm_minutes=5.0)
    )
    # 0.35*24 = 8.4 Ah + 3.6*(5/60)=0.3 Ah -> 8.7 * 1.2 = 10.44 Ah -> 12.0 Ah standard battery.
    assert math.isclose(res.required_ah_with_margin, 10.44, rel_tol=1e-4)
    assert res.recommended_battery_ah == 12.0
    assert res.to_dict()["recommended_battery_ah"] == 12.0
