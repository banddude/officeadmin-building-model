"""NEC Article 220 feeder and service demand load calculation report.

Computes general lighting, receptacle, fixed appliance, HVAC/heating
(non-coincident per NEC 220.60), continuous-load (125%), and largest-motor
(25% per NEC 220.50) demand loads, returning total demand VA, calculated
service amps, and next standard OCPD rating per NEC 240.6(A).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

# NEC Table 220.12 general lighting unit loads (VA per sq ft).
NEC_UNIT_LIGHTING_VA_PER_SQFT: dict[str, float] = {
    "dwelling": 3.0,
    "office": 1.3,
    "retail": 1.9,
    "restaurant": 1.5,
    "warehouse": 0.25,
    "school": 3.0,
    "hospital": 1.6,
    "hotel": 1.7,
    "garage": 0.3,
}

STANDARD_OCPD_AMPS: tuple[int, ...] = (
    15, 20, 25, 30, 35, 40, 45, 50, 60, 70, 80, 90, 100, 110, 125, 150, 175,
    200, 225, 250, 300, 350, 400, 450, 500, 600, 700, 800, 1000, 1200, 1600,
    2000, 2500, 3000, 4000,
)


@dataclass(frozen=True)
class LoadCalcInput:
    """Inputs for an NEC Article 220 service or feeder load calculation."""

    project_label: str
    occupancy: str  # key in NEC_UNIT_LIGHTING_VA_PER_SQFT
    area_sqft: float
    voltage_v: int = 208  # 240 (1-phase) | 208 (3-phase) | 480 (3-phase)
    phases: int = 3  # 1 or 3
    receptacle_count: int = 0
    continuous_lighting: bool = True
    cooling_va: float = 0.0
    heating_va: float = 0.0
    fixed_equipment_va: float = 0.0
    motor_loads_va: tuple[float, ...] = ()
    kitchen_equipment_va: float = 0.0
    ev_charger_va: float = 0.0


@dataclass(frozen=True)
class LoadLineItem:
    """One line in the Article 220 demand breakdown."""

    category: str
    nec_reference: str
    connected_va: float
    demand_factor: float
    demand_va: float


@dataclass(frozen=True)
class NecLoadCalcReport:
    """Complete NEC Article 220 demand calculation output."""

    project_label: str
    occupancy: str
    voltage_v: int
    phases: int
    lines: tuple[LoadLineItem, ...]
    total_connected_va: float
    total_demand_va: float
    calculated_amps: float
    recommended_service_amps: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_label": self.project_label,
            "occupancy": self.occupancy,
            "voltage_v": self.voltage_v,
            "phases": self.phases,
            "total_connected_va": round(self.total_connected_va, 1),
            "total_demand_va": round(self.total_demand_va, 1),
            "calculated_amps": round(self.calculated_amps, 2),
            "recommended_service_amps": self.recommended_service_amps,
            "lines": [
                {
                    "category": ln.category,
                    "nec_reference": ln.nec_reference,
                    "connected_va": round(ln.connected_va, 1),
                    "demand_factor": round(ln.demand_factor, 4),
                    "demand_va": round(ln.demand_va, 1),
                }
                for ln in self.lines
            ],
        }

    def to_markdown(self) -> str:
        rows = [
            f"# NEC Article 220 Load Calculation — {self.project_label}",
            f"Occupancy: `{self.occupancy}` | System: {self.voltage_v}V {self.phases}-phase",
            "",
            "| Category | NEC Ref | Connected VA | Factor | Demand VA |",
            "|---|---|---:|---:|---:|",
        ]
        for ln in self.lines:
            rows.append(
                f"| {ln.category} | {ln.nec_reference} | {ln.connected_va:,.0f} | "
                f"{ln.demand_factor:.2f} | {ln.demand_va:,.0f} |"
            )
        rows.append(
            f"| **Total** | — | **{self.total_connected_va:,.0f}** | — | **{self.total_demand_va:,.0f}** |"
        )
        rows.append("")
        rows.append(
            f"Calculated load: **{self.calculated_amps:.1f} A** -> "
            f"Minimum standard service/OCPD: **{self.recommended_service_amps} A** (NEC 240.6(A))."
        )
        return "\n".join(rows)


def _dwelling_lighting_demand(va: float) -> float:
    """NEC Table 220.42 dwelling lighting demand: first 3000 @ 100%, 3001-120000 @ 35%, >120000 @ 25%."""
    if va <= 3000.0:
        return va
    if va <= 120000.0:
        return 3000.0 + (va - 3000.0) * 0.35
    return 3000.0 + 117000.0 * 0.35 + (va - 120000.0) * 0.25


def _commercial_receptacle_demand(va: float) -> float:
    """NEC Table 220.44: first 10 kVA @ 100%, remainder @ 50%."""
    if va <= 10000.0:
        return va
    return 10000.0 + (va - 10000.0) * 0.50


def _next_standard_ocpd(amps: float) -> int:
    for rating in STANDARD_OCPD_AMPS:
        if rating >= amps:
            return rating
    return int(math.ceil(amps / 500.0) * 500)


def compute_nec_load_calc(inp: LoadCalcInput) -> NecLoadCalcReport:
    """Execute NEC Article 220 demand calculation and return structured report."""
    occ = inp.occupancy.strip().lower()
    if occ not in NEC_UNIT_LIGHTING_VA_PER_SQFT:
        raise ValueError(f"unsupported occupancy: {inp.occupancy!r}")
    if inp.area_sqft <= 0:
        raise ValueError("area_sqft must be positive")
    if inp.phases not in (1, 3):
        raise ValueError("phases must be 1 or 3")

    lines: list[LoadLineItem] = []

    # 1. General lighting.
    unit_va = NEC_UNIT_LIGHTING_VA_PER_SQFT[occ]
    raw_lighting = inp.area_sqft * unit_va
    if occ == "dwelling":
        lighting_demand = _dwelling_lighting_demand(raw_lighting)
        ltg_ref = "NEC 220.12 / Table 220.42"
    else:
        factor = 1.25 if inp.continuous_lighting else 1.0
        lighting_demand = raw_lighting * factor
        ltg_ref = "NEC 220.12 / 215.2 (125% continuous)" if inp.continuous_lighting else "NEC 220.12"
    lines.append(
        LoadLineItem(
            category="General Lighting",
            nec_reference=ltg_ref,
            connected_va=raw_lighting,
            demand_factor=(lighting_demand / raw_lighting) if raw_lighting else 1.0,
            demand_va=lighting_demand,
        )
    )

    # 2. Receptacles (non-dwelling 180 VA per yoke per NEC 220.14(I), Table 220.44).
    if inp.receptacle_count > 0 and occ != "dwelling":
        rec_conn = inp.receptacle_count * 180.0
        rec_dem = _commercial_receptacle_demand(rec_conn)
        lines.append(
            LoadLineItem(
                category=f"Receptacles ({inp.receptacle_count} @ 180 VA)",
                nec_reference="NEC 220.14(I) / Table 220.44",
                connected_va=rec_conn,
                demand_factor=rec_dem / rec_conn,
                demand_va=rec_dem,
            )
        )

    # 3. Non-coincident HVAC vs Heating (NEC 220.60).
    if inp.cooling_va > 0 or inp.heating_va > 0:
        hvac_va = max(inp.cooling_va, inp.heating_va)
        hvac_label = "HVAC Cooling (larger of heat/cool)" if inp.cooling_va >= inp.heating_va else "Space Heating (larger of heat/cool)"
        lines.append(
            LoadLineItem(
                category=hvac_label,
                nec_reference="NEC 220.60",
                connected_va=inp.cooling_va + inp.heating_va,
                demand_factor=hvac_va / (inp.cooling_va + inp.heating_va),
                demand_va=hvac_va,
            )
        )

    # 4. Fixed equipment & kitchen & EV.
    if inp.fixed_equipment_va > 0:
        lines.append(
            LoadLineItem("Fixed Equipment", "NEC 220.14(A)", inp.fixed_equipment_va, 1.0, inp.fixed_equipment_va)
        )
    if inp.kitchen_equipment_va > 0:
        lines.append(
            LoadLineItem("Commercial Kitchen", "NEC 220.56", inp.kitchen_equipment_va, 1.0, inp.kitchen_equipment_va)
        )
    if inp.ev_charger_va > 0:
        ev_dem = inp.ev_charger_va * 1.25
        lines.append(
            LoadLineItem("EV Supply Equipment (125%)", "NEC 625.41", inp.ev_charger_va, 1.25, ev_dem)
        )

    # 5. Motors + 25% of largest motor (NEC 220.50 / 430.24).
    if inp.motor_loads_va:
        motors_sum = sum(inp.motor_loads_va)
        largest = max(inp.motor_loads_va)
        motors_dem = motors_sum + 0.25 * largest
        lines.append(
            LoadLineItem(
                category="Motors + 25% Largest Motor",
                nec_reference="NEC 220.50 / 430.24",
                connected_va=motors_sum,
                demand_factor=motors_dem / motors_sum if motors_sum else 1.0,
                demand_va=motors_dem,
            )
        )

    total_conn = sum(ln.connected_va for ln in lines)
    total_dem = sum(ln.demand_va for ln in lines)
    denom = float(inp.voltage_v) * (math.sqrt(3.0) if inp.phases == 3 else 1.0)
    amps = total_dem / denom
    rec_amps = _next_standard_ocpd(amps)

    return NecLoadCalcReport(
        project_label=inp.project_label,
        occupancy=occ,
        voltage_v=inp.voltage_v,
        phases=inp.phases,
        lines=tuple(lines),
        total_connected_va=total_conn,
        total_demand_va=total_dem,
        calculated_amps=amps,
        recommended_service_amps=rec_amps,
    )
