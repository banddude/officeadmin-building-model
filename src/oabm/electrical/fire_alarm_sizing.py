"""NFPA 72 fire-alarm NAC voltage-drop and standby battery sizing calculator.

Computes end-of-line DC voltage drop for 24VDC Notification Appliance Circuits
(lumped-load or distributed-load method) and calculates required secondary
battery amp-hours (Ah) for 24-hour supervisory standby plus alarm duration
and 20% NFPA 72 derating margin.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

# Copper DC resistance (ohms per 1,000 ft, NEC Ch. 9 Table 8 uncoated solid/stranded approx).
CU_OHMS_PER_KFT: dict[str, float] = {
    "18": 7.77,
    "16": 4.89,
    "14": 3.07,
    "12": 1.93,
    "10": 1.21,
}

STANDARD_BATTERY_AH: tuple[float, ...] = (4.0, 7.0, 12.0, 18.0, 26.0, 35.0, 55.0, 75.0, 100.0)


@dataclass(frozen=True)
class NacCircuitInput:
    """One 24VDC Notification Appliance Circuit."""

    circuit_id: str
    wire_awg: str
    one_way_length_ft: float
    total_alarm_amps: float
    source_voltage_v: float = 20.4  # NFPA 72 worst-case battery end voltage (85% of 24V)
    min_device_voltage_v: float = 16.0  # UL 1971 regulated 24V horn/strobe floor
    distributed_load: bool = False


@dataclass(frozen=True)
class NacVoltageDropResult:
    circuit_id: str
    wire_awg: str
    voltage_drop_v: float
    eol_voltage_v: float
    drop_pct: float
    compliant: bool
    note: str


@dataclass(frozen=True)
class BatteryCalcInput:
    """FACP secondary standby battery sizing inputs."""

    standby_amps: float
    alarm_amps: float
    standby_hours: float = 24.0
    alarm_minutes: float = 5.0  # 5 min standard, 15 min voice evac
    safety_margin_ratio: float = 0.20


@dataclass(frozen=True)
class BatteryCalcResult:
    standby_ah: float
    alarm_ah: float
    subtotal_ah: float
    required_ah_with_margin: float
    recommended_battery_ah: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "standby_ah": round(self.standby_ah, 3),
            "alarm_ah": round(self.alarm_ah, 3),
            "subtotal_ah": round(self.subtotal_ah, 3),
            "required_ah_with_margin": round(self.required_ah_with_margin, 3),
            "recommended_battery_ah": self.recommended_battery_ah,
        }


def compute_nac_voltage_drop(inp: NacCircuitInput) -> NacVoltageDropResult:
    """Calculate DC voltage drop and end-of-line voltage for one NAC."""
    awg = inp.wire_awg.strip()
    if awg not in CU_OHMS_PER_KFT:
        raise ValueError(f"unsupported fire-alarm wire AWG: {inp.wire_awg!r}")
    if inp.one_way_length_ft < 0 or inp.total_alarm_amps < 0:
        raise ValueError("length and current must be non-negative")

    r_per_ft = CU_OHMS_PER_KFT[awg] / 1000.0
    eff_len = inp.one_way_length_ft * (0.5 if inp.distributed_load else 1.0)
    # 2 conductors (out + return).
    vdrop = 2.0 * eff_len * r_per_ft * inp.total_alarm_amps
    eol_v = inp.source_voltage_v - vdrop
    drop_pct = (vdrop / inp.source_voltage_v * 100.0) if inp.source_voltage_v > 0 else 0.0
    compliant = eol_v >= inp.min_device_voltage_v
    note = (
        f"EOL {eol_v:.2f}V >= {inp.min_device_voltage_v:.1f}V minimum"
        if compliant
        else f"EOL {eol_v:.2f}V below {inp.min_device_voltage_v:.1f}V minimum — upsize wire or split NAC"
    )
    return NacVoltageDropResult(
        circuit_id=inp.circuit_id,
        wire_awg=awg,
        voltage_drop_v=round(vdrop, 3),
        eol_voltage_v=round(eol_v, 3),
        drop_pct=round(drop_pct, 2),
        compliant=compliant,
        note=note,
    )


def compute_facp_battery_sizing(inp: BatteryCalcInput) -> BatteryCalcResult:
    """Calculate required NFPA 72 secondary battery Ah with 20% derating."""
    standby_ah = inp.standby_amps * inp.standby_hours
    alarm_ah = inp.alarm_amps * (inp.alarm_minutes / 60.0)
    subtotal = standby_ah + alarm_ah
    required = subtotal * (1.0 + inp.safety_margin_ratio)
    rec = next((b for b in STANDARD_BATTERY_AH if b >= required), round(required + 5.0, 0))
    return BatteryCalcResult(
        standby_ah=standby_ah,
        alarm_ah=alarm_ah,
        subtotal_ah=subtotal,
        required_ah_with_margin=required,
        recommended_battery_ah=rec,
    )
