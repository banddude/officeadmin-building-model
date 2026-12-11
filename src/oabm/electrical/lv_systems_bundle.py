"""Unified low-voltage, security, and fire-alarm takeoff and NFPA 72 bundle (Closes #236).

Combines model-derived low-voltage device/head-end scoping, cable jacket &
plenum/riser selection, pathway hardware quantities (J-hooks, cable tray,
sleeves, conduit stub-ups), firestopping counts, dedicated head-end power
circuits, and NFPA 72 NAC voltage-drop & FACP standby battery calculations.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Any, Sequence

from oabm.electrical.fire_alarm_sizing import (
    BatteryCalcInput,
    BatteryCalcResult,
    NacCircuitInput,
    NacVoltageDropResult,
    compute_facp_battery_sizing,
    compute_nac_voltage_drop,
)
from oabm.electrical.low_voltage import LowVoltagePlan, derive_low_voltage_plan
from oabm.model import BuildingModel

__all__ = [
    "LvPathwayTakeoff",
    "LvSystemsBundle",
    "build_lv_systems_bundle",
]


@dataclass(frozen=True)
class LvPathwayTakeoff:
    """Quantity-only material takeoff for LV/security/fire-alarm pathways and cabling."""

    j_hook_count: int
    cable_tray_lf: float
    conduit_stub_count: int
    conduit_stub_lf: float
    sleeve_count: int
    firestop_kit_count: int
    dedicated_power_circuits: int
    cable_lf_by_type: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "j_hook_count": self.j_hook_count,
            "cable_tray_lf": round(self.cable_tray_lf, 2),
            "conduit_stub_count": self.conduit_stub_count,
            "conduit_stub_lf": round(self.conduit_stub_lf, 2),
            "sleeve_count": self.sleeve_count,
            "firestop_kit_count": self.firestop_kit_count,
            "dedicated_power_circuits": self.dedicated_power_circuits,
            "cable_lf_by_type": {k: round(v, 2) for k, v in sorted(self.cable_lf_by_type.items())},
        }


@dataclass(frozen=True)
class LvSystemsBundle:
    """Complete low-voltage, security, and fire-alarm plan, takeoff, and NFPA 72 calcs."""

    model_id: str
    plan: LowVoltagePlan
    pathway_takeoff: LvPathwayTakeoff
    nac_results: tuple[NacVoltageDropResult, ...]
    battery_result: BatteryCalcResult | None

    @property
    def all_nac_compliant(self) -> bool:
        return all(r.compliant for r in self.nac_results)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "counts_by_domain": dict(self.plan.counts_by_domain),
            "head_end_count": len(self.plan.head_ends),
            "pathway_takeoff": self.pathway_takeoff.to_dict(),
            "all_nac_compliant": self.all_nac_compliant,
            "battery_sizing": self.battery_result.to_dict() if self.battery_result else None,
        }

    def to_markdown(self) -> str:
        lines = [
            f"# Low-Voltage, Security & Fire Alarm Summary ({self.model_id})",
            f"- Devices by domain: `{dict(sorted(self.plan.counts_by_domain.items()))}`",
            f"- Head-end equipment: `{len(self.plan.head_ends)}` | Dedicated 20A circuits: `{self.pathway_takeoff.dedicated_power_circuits}`",
            f"- Stub-ups: `{self.pathway_takeoff.conduit_stub_count}` (`{self.pathway_takeoff.conduit_stub_lf:.0f} LF`) | J-hooks: `{self.pathway_takeoff.j_hook_count}` | Firestop kits: `{self.pathway_takeoff.firestop_kit_count}`",
        ]
        if self.battery_result is not None:
            lines.append(
                f"- NFPA 72 FACP battery: required `{self.battery_result.required_ah_with_margin:.2f} Ah`, recommended `{self.battery_result.recommended_battery_ah:.0f} Ah`"
            )
        return "\n".join(lines)


def build_lv_systems_bundle(
    model: BuildingModel,
    *,
    cabling_in_scope_domains: frozenset[str] = frozenset({"fire_alarm"}),
    avg_run_length_ft: float = 75.0,
    stub_height_ft: float = 10.0,
    j_hook_spacing_ft: float = 5.0,
    cable_tray_lf: float = 0.0,
    nac_circuits: Sequence[NacCircuitInput] = (),
    battery_input: BatteryCalcInput | None = None,
) -> LvSystemsBundle:
    """Build a complete LV/security/fire-alarm scope, pathway takeoff, and NFPA 72 bundle."""
    plan = derive_low_voltage_plan(model, cabling_in_scope_domains=cabling_in_scope_domains)

    stub_count = 0
    sleeve_count = 0
    cable_lf: dict[str, float] = {}
    j_hook_lf = 0.0

    for item in plan.devices:
        if item.scope_mode == "stub_up_only":
            stub_count += 1
        else:
            if item.cable_type:
                cable_lf[item.cable_type] = cable_lf.get(item.cable_type, 0.0) + avg_run_length_ft
            if "j_hook" in item.pathway.lower() or "free_air" in item.pathway.lower():
                j_hook_lf += avg_run_length_ft
            if "stub" in item.pathway.lower():
                stub_count += 1
        if item.firestop_required:
            sleeve_count += 1

    j_hooks = ceil(j_hook_lf / max(1.0, j_hook_spacing_ft)) if j_hook_lf > 0 else 0
    dedicated_power = sum(1 for h in plan.head_ends if h.dedicated_power_required)

    takeoff = LvPathwayTakeoff(
        j_hook_count=j_hooks,
        cable_tray_lf=cable_tray_lf,
        conduit_stub_count=stub_count,
        conduit_stub_lf=stub_count * stub_height_ft,
        sleeve_count=sleeve_count,
        firestop_kit_count=plan.firestop_penetration_count,
        dedicated_power_circuits=dedicated_power,
        cable_lf_by_type=cable_lf,
    )

    nac_results = tuple(compute_nac_voltage_drop(c) for c in nac_circuits)
    battery_res = compute_facp_battery_sizing(battery_input) if battery_input is not None else None

    return LvSystemsBundle(
        model_id=model.model_id,
        plan=plan,
        pathway_takeoff=takeoff,
        nac_results=nac_results,
        battery_result=battery_res,
    )
