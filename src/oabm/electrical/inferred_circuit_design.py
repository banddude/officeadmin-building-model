"""Deterministic inferred panel proposal and branch-circuit grouping engine.

Supports architectural-only plan sets where devices are observed without
source-observed panels or circuits: proposes a scored panel location and
groups devices into lighting and power branch circuits, tagging every
generated panel, port, and circuit with `derivation="inferred"`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

from oabm.model import (
    BuildingModel,
    Circuit,
    ElectricalDevice,
    ElectricalEquipment,
    Point3,
    Port,
    Pose,
    Provenance,
    Vector3,
)

DEFAULT_DEVICE_VA: dict[str, float] = {
    "receptacle": 180.0,
    "gfci_receptacle": 180.0,
    "luminaire": 60.0,
    "light_fixture": 60.0,
    "switch": 0.0,
    "appliance": 1200.0,
}


@dataclass(frozen=True)
class CandidatePanelZone:
    zone_id: str
    label: str
    level_id: str
    position: Point3
    has_working_clearance: bool = True
    is_utility_or_electrical_room: bool = False
    is_corridor_or_storage: bool = False


@dataclass(frozen=True)
class PanelProposalCandidate:
    zone_id: str
    label: str
    score: float
    avg_device_distance_m: float
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class InferredCircuitDesignResult:
    has_observed_panel: bool
    proposed_panel_id: str | None
    panel_candidates: tuple[PanelProposalCandidate, ...]
    proposed_circuit_ids: tuple[str, ...]
    augmented_model: BuildingModel

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_observed_panel": self.has_observed_panel,
            "proposed_panel_id": self.proposed_panel_id,
            "proposed_circuit_count": len(self.proposed_circuit_ids),
            "proposed_circuit_ids": list(self.proposed_circuit_ids),
            "panel_candidates": [
                {
                    "zone_id": c.zone_id,
                    "label": c.label,
                    "score": round(c.score, 2),
                    "avg_device_distance_m": round(c.avg_device_distance_m, 2),
                    "reasons": list(c.reasons),
                }
                for c in self.panel_candidates
            ],
        }


def _dist3(a: Point3, b: Point3) -> float:
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)


def _device_va(dev: ElectricalDevice) -> float:
    raw = dev.attributes.get("load_va")
    if isinstance(raw, (int, float)) and raw >= 0:
        return float(raw)
    return DEFAULT_DEVICE_VA.get(dev.device_type.lower(), 180.0)


def _emit_circuit(
    *,
    ckt_num: int,
    group_name: str,
    members: list[ElectricalDevice],
    total_va: float,
    panel_obj: ElectricalEquipment,
    circuit_voltage_v: int,
    breaker_amps: int,
    inferred_prov: tuple[Provenance, ...],
    new_ports: list[Port],
    existing_port_ids: set[str],
    new_circuits: list[Circuit],
) -> str:
    src_port_id = f"port:inferred-src-{ckt_num}"
    if src_port_id not in existing_port_ids:
        new_ports.append(
            Port(
                id=src_port_id,
                owner_id=panel_obj.id,
                domain="electrical",
                role="source",
                direction=Vector3(x=0.0, y=0.0, z=1.0),
                pose=panel_obj.pose,
                provenance=inferred_prov,
            )
        )
        existing_port_ids.add(src_port_id)
    load_pids: list[str] = []
    for member in members:
        lp_id = f"port:inferred-load-{member.id}"
        if lp_id not in existing_port_ids:
            new_ports.append(
                Port(
                    id=lp_id,
                    owner_id=member.id,
                    domain="electrical",
                    role="load",
                    direction=Vector3(x=0.0, y=0.0, z=1.0),
                    pose=member.pose,
                    provenance=inferred_prov,
                )
            )
            existing_port_ids.add(lp_id)
        load_pids.append(lp_id)
    cid = f"ckt:inferred-{ckt_num}"
    new_circuits.append(
        Circuit(
            id=cid,
            source_port_id=src_port_id,
            load_port_ids=tuple(load_pids),
            circuit_number=str(ckt_num),
            voltage_v=circuit_voltage_v,
            poles=1,
            phase="A",
            load_va=total_va,
            provenance=inferred_prov,
            attributes={
                "design_status": "inferred",
                "circuit_group": group_name,
                "breaker_amps": breaker_amps,
            },
        )
    )
    return cid


def design_inferred_panel_and_circuits(
    model: BuildingModel,
    *,
    candidate_zones: Sequence[CandidatePanelZone] = (),
    max_va_per_circuit: float = 1440.0,
    circuit_voltage_v: int = 120,
    breaker_amps: int = 20,
) -> InferredCircuitDesignResult:
    observed_panels = [
        eq for eq in model.electrical_equipment if eq.equipment_type in {"panelboard", "switchboard"}
    ]
    has_observed = len(observed_panels) > 0
    devices = list(model.electrical_devices)
    inferred_prov = (
        Provenance(
            source_id="design:inferred-circuit-engine",
            source_kind="design_rule",
            derivation="inferred",
            confidence=0.65,
        ),
    )

    new_equipment = list(model.electrical_equipment)
    scored_candidates: list[PanelProposalCandidate] = []
    panel_id: str | None = observed_panels[0].id if has_observed else None

    if not has_observed:
        zones = list(candidate_zones)
        if not zones:
            lvl_id = model.levels[0].id if model.levels else "L1"
            cx = sum(d.pose.position.x for d in devices) / len(devices) if devices else 0.0
            cy = sum(d.pose.position.y for d in devices) / len(devices) if devices else 0.0
            zones = [
                CandidatePanelZone(
                    zone_id="zone:centroid-fallback",
                    label="Device Centroid Fallback",
                    level_id=lvl_id,
                    position=Point3(x=round(cx, 3), y=round(cy, 3), z=1.5),
                )
            ]
        for z in zones:
            avg_d = (
                sum(_dist3(z.position, d.pose.position) for d in devices) / len(devices)
                if devices
                else 0.0
            )
            score = 50.0 + (20.0 if z.has_working_clearance else -40.0)
            reasons = [
                "working clearance OK" if z.has_working_clearance else "clearance deficit",
                f"mean homerun {avg_d:.2f}m",
            ]
            if z.is_utility_or_electrical_room:
                score += 25.0
                reasons.append("dedicated utility/electrical space")
            elif z.is_corridor_or_storage:
                score += 10.0
                reasons.append("accessible corridor/storage wall")
            score -= min(25.0, avg_d * 1.5)
            scored_candidates.append(PanelProposalCandidate(z.zone_id, z.label, score, avg_d, tuple(reasons)))

        scored_candidates.sort(key=lambda c: (-c.score, c.zone_id))
        best_zone = next(z for z in zones if z.zone_id == scored_candidates[0].zone_id)
        panel_id = "eq:proposed-panel-1"
        new_equipment.append(
            ElectricalEquipment(
                id=panel_id,
                name=f"Proposed Panel 1 ({best_zone.label})",
                equipment_type="panelboard",
                level_id=best_zone.level_id,
                pose=Pose(position=best_zone.position),
                provenance=inferred_prov,
                attributes={"design_status": "inferred", "proposed_zone_id": best_zone.zone_id},
            )
        )

    new_ports = list(model.ports)
    existing_port_ids = {p.id for p in new_ports}
    new_circuits = list(model.circuits)
    proposed_circuit_ids: list[str] = []
    panel_obj = next(eq for eq in new_equipment if eq.id == panel_id)

    buckets: dict[str, list[ElectricalDevice]] = {"lighting": [], "power": []}
    for d in sorted(devices, key=lambda x: (x.level_id, x.pose.position.x, x.pose.position.y, x.id)):
        key = "lighting" if d.device_type.lower() in {"luminaire", "light_fixture", "switch"} else "power"
        buckets[key].append(d)

    ckt_num = len(new_circuits) + 1
    for group_name in ("lighting", "power"):
        current: list[ElectricalDevice] = []
        current_va = 0.0
        for dev in buckets[group_name]:
            dva = _device_va(dev)
            if current and current_va + dva > max_va_per_circuit:
                proposed_circuit_ids.append(
                    _emit_circuit(
                        ckt_num=ckt_num,
                        group_name=group_name,
                        members=current,
                        total_va=current_va,
                        panel_obj=panel_obj,
                        circuit_voltage_v=circuit_voltage_v,
                        breaker_amps=breaker_amps,
                        inferred_prov=inferred_prov,
                        new_ports=new_ports,
                        existing_port_ids=existing_port_ids,
                        new_circuits=new_circuits,
                    )
                )
                ckt_num += 1
                current = [dev]
                current_va = dva
            else:
                current.append(dev)
                current_va += dva
        if current:
            proposed_circuit_ids.append(
                _emit_circuit(
                    ckt_num=ckt_num,
                    group_name=group_name,
                    members=current,
                    total_va=current_va,
                    panel_obj=panel_obj,
                    circuit_voltage_v=circuit_voltage_v,
                    breaker_amps=breaker_amps,
                    inferred_prov=inferred_prov,
                    new_ports=new_ports,
                    existing_port_ids=existing_port_ids,
                    new_circuits=new_circuits,
                )
            )
            ckt_num += 1

    augmented = BuildingModel(
        model_id=model.model_id,
        schema_version=model.schema_version,
        levels=model.levels,
        electrical_equipment=tuple(new_equipment),
        electrical_devices=model.electrical_devices,
        ports=tuple(new_ports),
        circuits=tuple(new_circuits),
        provenance=model.provenance,
    )
    return InferredCircuitDesignResult(
        has_observed_panel=has_observed,
        proposed_panel_id=panel_id,
        panel_candidates=tuple(scored_candidates),
        proposed_circuit_ids=tuple(proposed_circuit_ids),
        augmented_model=augmented,
    )
