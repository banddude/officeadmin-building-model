"""Unified model-derived permit paperwork packet (NEC load calc, panel schedules, single-line, VD/fault, Title 24)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from oabm.model import BuildingModel
from oabm.reports.nec_load_calc import LoadCalcInput, NecLoadCalcReport, compute_nec_load_calc
from oabm.reports.panel_schedules import PanelScheduleReport, generate_panel_schedule_report
from oabm.reports.single_line import SingleLineDiagram, build_single_line_diagram
from oabm.reports.title24_lighting import Title24LightingReport, derive_title24_lighting_report
from oabm.reports.voltage_drop_fault_current import (
    ConductorRunSpec,
    FaultCurrentNode,
    TransformerSpec,
    VoltageDropFaultSummary,
    build_voltage_drop_fault_summary,
)

SQM_TO_SQFT = 10.763910416709722
M_TO_FT = 3.280839895013123


@dataclass(frozen=True)
class PermitPacket:
    """Complete permit paperwork bundle derived directly from a canonical BuildingModel."""

    model_id: str
    occupancy: str
    load_calc: NecLoadCalcReport
    panel_schedules: PanelScheduleReport
    single_line: SingleLineDiagram
    voltage_drop_fault: VoltageDropFaultSummary
    title24_lighting: Title24LightingReport | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "occupancy": self.occupancy,
            "load_calc": self.load_calc.to_dict(),
            "panel_schedules": self.panel_schedules.to_dict(),
            "single_line": self.single_line.to_dict(),
            "voltage_drop_fault": {
                "vd_violation_count": self.voltage_drop_fault.vd_violation_count,
                "aic_violation_count": self.voltage_drop_fault.aic_violation_count,
                "run_count": len(self.voltage_drop_fault.voltage_drop_results),
                "node_count": len(self.voltage_drop_fault.fault_current_results),
            },
            "title24_lighting": (
                self.title24_lighting.to_dict() if self.title24_lighting is not None else None
            ),
        }

    def to_markdown(self) -> str:
        sections: list[str] = [
            f"# Permit Paperwork Packet — {self.model_id}",
            "",
            f"- Occupancy: `{self.occupancy}`",
            f"- Panels modeled: `{len(self.panel_schedules.panels)}`",
            f"- Single-line nodes / edges: `{len(self.single_line.nodes)}` / `{len(self.single_line.edges)}`",
            f"- Service demand: `{self.load_calc.total_demand_va:.0f} VA` ({self.load_calc.calculated_amps:.1f} A, recommended service {self.load_calc.recommended_service_amps} A)",
            f"- Voltage-drop runs checked: `{len(self.voltage_drop_fault.voltage_drop_results)}` (violations: {self.voltage_drop_fault.vd_violation_count})",
            f"- Fault-current nodes checked: `{len(self.voltage_drop_fault.fault_current_results)}` (AIC violations: {self.voltage_drop_fault.aic_violation_count})",
            f"- Title 24 lighting included: `{'yes' if self.title24_lighting is not None else 'no'}`",
            "",
            "## 1. NEC Load Calculation",
            self.load_calc.to_markdown(),
            "",
            "## 2. Panel Schedules",
            f"Modeled panels: {len(self.panel_schedules.panels)}; unassigned circuits: {len(self.panel_schedules.unassigned_circuits)}.",
            "",
            "## 3. Single-Line / Riser Diagram",
            "```mermaid",
            self.single_line.to_mermaid(),
            "```",
            "",
            "## 4. Voltage Drop & Available Fault Current",
            self.voltage_drop_fault.markdown,
        ]
        if self.title24_lighting is not None:
            t24 = self.title24_lighting
            sections.extend([
                "",
                "## 5. Title 24 Lighting Summary",
                f"- Overall status: `{t24.overall_status}`",
                f"- Total area: `{t24.total_area_sqft:.1f} sq ft`",
                f"- Connected / allowed watts: `{t24.total_connected_watts:.1f} W` / `{t24.total_allowed_watts:.1f} W`",
                f"- Actual LPD: `{t24.building_actual_lpd_w_per_sqft:.3f} W/sq ft`",
            ])
        return "\n".join(sections)


def _derive_floor_area_sqft(model: BuildingModel) -> float:
    total_m2 = 0.0
    for space in model.spaces:
        pts = space.footprint.points
        if len(pts) >= 3:
            area = 0.0
            for i in range(len(pts)):
                p1 = pts[i]
                p2 = pts[(i + 1) % len(pts)]
                area += p1.x * p2.y - p2.x * p1.y
            total_m2 += abs(area) * 0.5
    return max(round(total_m2 * SQM_TO_SQFT, 2), 100.0)



def _normalize_conductor_size(raw: str) -> str:
    s = str(raw).strip().lstrip("#")
    if "AWG" in s or "kcmil" in s:
        return s
    if s in {"250", "350", "500"}:
        return f"{s} kcmil"
    return f"{s} AWG"


def _derive_conductor_runs(model: BuildingModel) -> list[ConductorRunSpec]:
    routes_by_id = {r.id: r for r in model.routes}
    runs: list[ConductorRunSpec] = []
    for circuit in model.circuits:
        length_ft = 0.0
        for rid in getattr(circuit, "route_ids", ()):
            route = routes_by_id.get(rid)
            if route is None:
                continue
            pts = route.centerline.points
            for i in range(len(pts) - 1):
                dx = pts[i + 1].x - pts[i].x
                dy = pts[i + 1].y - pts[i].y
                dz = pts[i + 1].z - pts[i].z
                length_ft += ((dx * dx + dy * dy + dz * dz) ** 0.5) * M_TO_FT
        if length_ft <= 0.0:
            length_ft = 50.0
        voltage = int(getattr(circuit, "voltage_v", None) or 120)
        poles = int(getattr(circuit, "poles", None) or 1)
        phases = 3 if poles >= 3 else 1
        load_va = float(getattr(circuit, "load_va", None) or 0.0)
        breaker = int(getattr(circuit, "breaker_amps", None) or 20)
        load_amps = (
            load_va / (voltage * (1.7320508 if phases == 3 else 1.0))
            if load_va > 0
            else breaker * 0.8
        )
        wire_size = "12" if breaker <= 20 else ("10" if breaker <= 30 else "6")
        runs.append(
            ConductorRunSpec(
                run_id=circuit.id,
                kind="feeder" if breaker >= 60 else "branch",
                voltage_v=voltage,
                phase_count=phases,
                load_amps=round(load_amps, 2),
                length_ft=round(length_ft, 2),
                conductor_size=_normalize_conductor_size(wire_size),
                material="Cu",
            )
        )
    return runs


def generate_permit_packet(
    model: BuildingModel,
    *,
    occupancy: str = "office",
    service_voltage_v: int = 208,
    service_phases: int = 3,
    include_title24: bool | None = None,
    transformer: TransformerSpec | None = None,
    fault_nodes: tuple[FaultCurrentNode, ...] | list[FaultCurrentNode] | None = None,
) -> PermitPacket:
    """Build all model-derived permit documents in one deterministic pass."""
    area_sqft = _derive_floor_area_sqft(model)
    receptacle_count = sum(
        1 for d in model.electrical_devices if "receptacle" in (d.device_type or "").lower()
    )
    load_calc = compute_nec_load_calc(
        LoadCalcInput(
            project_label=model.model_id,
            occupancy=occupancy,
            area_sqft=area_sqft,
            voltage_v=service_voltage_v,
            phases=service_phases,
            receptacle_count=receptacle_count,
        )
    )
    panel_schedules = generate_panel_schedule_report(model)
    single_line = build_single_line_diagram(model)
    runs = _derive_conductor_runs(model)
    xfmr = transformer or TransformerSpec(
        kva=75.0,
        secondary_voltage_v=service_voltage_v,
        phase_count=service_phases,
        impedance_pct=2.0,
    )
    if fault_nodes is not None:
        nodes = list(fault_nodes)
    else:
        nodes = [
            FaultCurrentNode(
                node_id=eq.id,
                parent_id=None,
                conductor_size="3/0 AWG",
                length_ft=40.0,
                parallel_sets=1,
                equipment_aic_rating_amps=22000.0,
                material="Cu",
            )
            for eq in model.electrical_equipment
        ]
    vd_fault = build_voltage_drop_fault_summary(runs=runs, transformer=xfmr, nodes=nodes)

    has_lighting = any(
        any(k in (d.device_type or "").lower() for k in ("light", "luminaire", "fixture", "sconce", "troffer"))
        for d in model.electrical_devices
    )
    want_t24 = has_lighting if include_title24 is None else include_title24
    title24 = derive_title24_lighting_report(model) if want_t24 else None

    return PermitPacket(
        model_id=model.model_id,
        occupancy=occupancy,
        load_calc=load_calc,
        panel_schedules=panel_schedules,
        single_line=single_line,
        voltage_drop_fault=vd_fault,
        title24_lighting=title24,
    )
