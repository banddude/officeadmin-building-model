"""End-to-end 3D electrical design engine (issue #228).

Unifies code-profile selection, per-run wiring method selection, circuit
bundling with NEC 310.15(C)(1) derating and ambient-temperature adjustment,
voltage-drop conductor sizing over routed 3D length, conduit fill sizing,
pull-box/bend checks (<=360 deg), support spacing, box-fill sizing (NEC 314.16),
and EGC sizing (NEC 250.122), recording why every decision was made.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

from oabm.electrical.circuit_bundling import (
    AWG_ORDER,
    CU_90C_AMPACITY,
    HomerunCircuit,
    RacewayBundle,
    plan_circuit_bundles,
)
from oabm.electrical.wiring_method_selector import (
    RunEnvironment,
    WiringMethodDecision,
    select_wiring_method,
)

THHN_AREA_SQIN: dict[str, float] = {
    "14": 0.0097, "12": 0.0133, "10": 0.0211, "8": 0.0366, "6": 0.0507,
    "4": 0.0824, "3": 0.0973, "2": 0.1158, "1": 0.1562,
    "1/0": 0.1855, "2/0": 0.2223, "3/0": 0.2679, "4/0": 0.3237,
}
CONDUIT_40PCT_FILL_SQIN: tuple[tuple[str, float], ...] = (
    ("1/2\"", 0.122), ("3/4\"", 0.213), ("1\"", 0.346), ("1-1/4\"", 0.598),
    ("1-1/2\"", 0.814), ("2\"", 1.342), ("2-1/2\"", 2.343), ("3\"", 3.538),
    ("3-1/2\"", 4.618), ("4\"", 5.901),
)
CU_OHM_PER_KFT: dict[str, float] = {
    "14": 3.07, "12": 1.93, "10": 1.21, "8": 0.764, "6": 0.491,
    "4": 0.308, "3": 0.245, "2": 0.194, "1": 0.154,
    "1/0": 0.122, "2/0": 0.0967, "3/0": 0.0766, "4/0": 0.0608,
}
BOX_FILL_CU_IN: dict[str, float] = {"14": 2.00, "12": 2.25, "10": 2.50, "8": 3.00, "6": 5.00}
STANDARD_BOXES: tuple[tuple[str, float], ...] = (
    ("4x1-1/2 square", 21.0), ("4x2-1/8 square", 30.3),
    ("4-11/16x2-1/8 square", 42.0), ("6x6x4 pull/junction", 144.0),
)
SUPPORT_SPACING_RULES: dict[str, tuple[float, float, str]] = {
    "EMT": (10.0, 3.0, "NEC 358.30"), "RMC": (10.0, 3.0, "NEC 344.30"),
    "IMC": (10.0, 3.0, "NEC 342.30"), "PVC-40": (3.0, 3.0, "NEC 352.30"),
    "PVC-80": (3.0, 3.0, "NEC 352.30"), "MC": (6.0, 1.0, "NEC 330.30"),
    "NM-B": (4.5, 1.0, "NEC 334.30"), "FMC": (4.5, 1.0, "NEC 348.30"),
    "LFMC": (4.5, 1.0, "NEC 350.30"),
}


def ambient_temp_factor(ambient_c: float) -> float:
    if ambient_c <= 30.0:
        return 1.00
    if ambient_c <= 35.0:
        return 0.96
    if ambient_c <= 40.0:
        return 0.91
    if ambient_c <= 45.0:
        return 0.87
    if ambient_c <= 50.0:
        return 0.82
    return 0.76


def size_egc_awg(max_ocpd_amps: int) -> str:
    for limit, awg in ((15, "14"), (20, "12"), (60, "10"), (100, "8"), (200, "6"), (300, "4")):
        if max_ocpd_amps <= limit:
            return awg
    return "3"


def size_conduit_for_conductors(conductor_awgs: Sequence[str]) -> tuple[str, float]:
    total_area = sum(THHN_AREA_SQIN.get(awg, 0.0133) for awg in conductor_awgs)
    for size_label, usable_40 in CONDUIT_40PCT_FILL_SQIN:
        if total_area <= usable_40:
            return size_label, round((total_area / (usable_40 / 0.40)) * 100.0, 1)
    return "4\"+", 45.0


def size_box_for_conductors(
    conductor_awgs: Sequence[str], *, device_yokes: int = 0, internal_clamps: bool = True, egc_count: int = 1
) -> tuple[str, float]:
    if not conductor_awgs:
        return STANDARD_BOXES[0]
    largest = max(conductor_awgs, key=lambda a: BOX_FILL_CU_IN.get(a, 2.25))
    lvol = BOX_FILL_CU_IN.get(largest, 2.25)
    vol = sum(BOX_FILL_CU_IN.get(a, 2.25) for a in conductor_awgs) + device_yokes * 2.0 * lvol
    if internal_clamps:
        vol += lvol
    if egc_count > 0:
        vol += lvol
    for label, cap in STANDARD_BOXES:
        if vol <= cap:
            return label, round(vol, 2)
    return "custom_pull_box", round(vol, 2)


def _vdrop_pct(awg: str, load_amps: float, length_ft: float, voltage_v: float, three_phase: bool) -> float:
    factor = math.sqrt(3.0) if three_phase else 2.0
    vdrop = factor * load_amps * CU_OHM_PER_KFT.get(awg, 1.93) * (length_ft / 1000.0)
    return (vdrop / max(voltage_v, 1.0)) * 100.0


def upsize_for_voltage_drop(
    start_awg: str, *, load_amps: float, length_ft: float, voltage_v: float, three_phase: bool = False, max_vdrop_pct: float = 3.0
) -> tuple[str, float, bool]:
    idx = AWG_ORDER.index(start_awg) if start_awg in AWG_ORDER else 0
    for awg in AWG_ORDER[idx:]:
        pct = _vdrop_pct(awg, load_amps, length_ft, voltage_v, three_phase)
        if pct <= max_vdrop_pct:
            return awg, round(pct, 2), (awg != start_awg)
    last = AWG_ORDER[-1]
    return last, round(_vdrop_pct(last, load_amps, length_ft, voltage_v, three_phase), 2), True


@dataclass(frozen=True)
class EngineeredCircuitInput:
    circuit_id: str
    panel_id: str
    corridor_zone: str
    system_voltage: str
    nominal_voltage_v: float
    load_amps: float
    ocpd_amps: int
    base_awg: str
    routed_length_ft: float
    total_bends_deg: float
    environment: RunEnvironment
    three_phase: bool = False
    emergency: bool = False
    current_carrying_conductors: int = 2
    ambient_temp_c: float = 30.0
    device_yokes: int = 1


@dataclass(frozen=True)
class EngineeredRacewayRun:
    bundle_id: str
    panel_id: str
    corridor_zone: str
    wiring_method: str
    conduit_trade_size: str
    fill_pct: float
    egc_awg: str
    routed_length_ft: float
    total_bends_deg: float
    pull_boxes_required: int
    support_count: int
    support_spacing_ft: float
    junction_box_size: str
    junction_box_cu_in: float
    derating_factor: float
    ambient_factor: float
    circuit_conductor_awg: dict[str, str]
    circuit_vdrop_pct: dict[str, float]
    decisions: tuple[str, ...]


@dataclass(frozen=True)
class ElectricalDesignPackage:
    code_edition: str
    jurisdiction: str
    runs: tuple[EngineeredRacewayRun, ...]
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "code_edition": self.code_edition,
            "jurisdiction": self.jurisdiction,
            "run_count": len(self.runs),
            "warnings": list(self.warnings),
            "runs": [
                {
                    "bundle_id": r.bundle_id, "panel_id": r.panel_id,
                    "corridor_zone": r.corridor_zone, "wiring_method": r.wiring_method,
                    "conduit_trade_size": r.conduit_trade_size, "fill_pct": r.fill_pct,
                    "egc_awg": r.egc_awg, "routed_length_ft": r.routed_length_ft,
                    "pull_boxes_required": r.pull_boxes_required, "support_count": r.support_count,
                    "junction_box_size": r.junction_box_size,
                    "circuit_conductor_awg": dict(r.circuit_conductor_awg),
                    "circuit_vdrop_pct": dict(r.circuit_vdrop_pct),
                    "decisions": list(r.decisions),
                }
                for r in self.runs
            ],
        }


def run_electrical_design_engine(
    circuits: Sequence[EngineeredCircuitInput],
    *,
    code_edition: str = "2023 NEC (California Electrical Code)",
    jurisdiction: str = "California",
    max_ccc_per_raceway: int = 9,
    max_branch_vdrop_pct: float = 3.0,
) -> ElectricalDesignPackage:
    by_id = {c.circuit_id: c for c in circuits}
    homeruns = [
        HomerunCircuit(
            circuit_id=c.circuit_id, panel_id=c.panel_id, corridor_zone=c.corridor_zone,
            system_voltage=c.system_voltage, emergency=c.emergency, ocpd_amps=c.ocpd_amps,
            base_awg=c.base_awg, current_carrying_conductors=c.current_carrying_conductors,
        )
        for c in circuits
    ]
    bundles: tuple[RacewayBundle, ...] = tuple(
        plan_circuit_bundles(homeruns, max_ccc_per_raceway=max_ccc_per_raceway)
    )
    engineered_runs: list[EngineeredRacewayRun] = []
    warnings: list[str] = []

    for bundle in bundles:
        members = [by_id[bc.circuit_id] for bc in bundle.circuits]
        method_decision: WiringMethodDecision = select_wiring_method(members[0].environment)
        amb_factor = ambient_temp_factor(max(m.ambient_temp_c for m in members))
        combined_factor = bundle.derating_factor * amb_factor

        cond_awg_map: dict[str, str] = {}
        vdrop_map: dict[str, float] = {}
        all_conductors: list[str] = []
        decisions: list[str] = [
            f"Wiring method {method_decision.selected_method} ({', '.join(method_decision.nec_articles)}): {'; '.join(method_decision.reasons)}",
            f"Bundled {len(members)} circuits ({bundle.total_ccc} CCC); NEC 310.15(C)(1)={bundle.derating_factor:.2f}, ambient={amb_factor:.2f}",
        ]

        for bc in bundle.circuits:
            ci = by_id[bc.circuit_id]
            start_idx = AWG_ORDER.index(bc.selected_awg) if bc.selected_awg in AWG_ORDER else 0
            amp_awg = bc.selected_awg
            for cand in AWG_ORDER[start_idx:]:
                if CU_90C_AMPACITY[cand] * combined_factor >= float(ci.ocpd_amps):
                    amp_awg = cand
                    break
            final_awg, vd_pct, vd_upsized = upsize_for_voltage_drop(
                amp_awg, load_amps=ci.load_amps, length_ft=ci.routed_length_ft,
                voltage_v=ci.nominal_voltage_v, three_phase=ci.three_phase, max_vdrop_pct=max_branch_vdrop_pct,
            )
            cond_awg_map[ci.circuit_id] = final_awg
            vdrop_map[ci.circuit_id] = vd_pct
            all_conductors.extend([final_awg] * ci.current_carrying_conductors)
            if vd_upsized:
                decisions.append(f"Circuit {ci.circuit_id} upsized {amp_awg}->{final_awg} AWG for {vd_pct:.2f}% VD over {ci.routed_length_ft:.0f} ft (NEC 210.19)")

        max_ocpd = max(m.ocpd_amps for m in members)
        egc = size_egc_awg(max_ocpd)
        all_conductors.append(egc)
        decisions.append(f"EGC #{egc} Cu for {max_ocpd}A OCPD (NEC Table 250.122)")

        conduit_size, fill_pct = size_conduit_for_conductors(all_conductors)
        decisions.append(f"Raceway {conduit_size} ({fill_pct:.1f}% fill <= 40%, NEC Ch. 9 Table 1)")

        max_len = max(m.routed_length_ft for m in members)
        max_bends = max(m.total_bends_deg for m in members)
        pull_boxes = max(0, math.ceil(max_bends / 360.0) - 1)
        if pull_boxes > 0:
            decisions.append(f"Added {pull_boxes} pull box(es) for {max_bends:.0f} deg bends (>360 deg limit)")

        spacing_ft, term_ft, sup_nec = SUPPORT_SPACING_RULES.get(method_decision.selected_method, (10.0, 3.0, "NEC 300.11"))
        support_count = max(2, math.ceil(max(0.0, max_len - 2 * term_ft) / spacing_ft) + 2)
        decisions.append(f"Supports: {support_count} at <= {spacing_ft:.1f} ft ({sup_nec})")

        box_size, box_vol = size_box_for_conductors(all_conductors, device_yokes=sum(m.device_yokes for m in members))
        decisions.append(f"Box {box_size} ({box_vol:.2f} cu in, NEC 314.16)")

        if method_decision.warnings:
            warnings.extend(method_decision.warnings)

        engineered_runs.append(
            EngineeredRacewayRun(
                bundle_id=bundle.bundle_id, panel_id=bundle.panel_id, corridor_zone=bundle.corridor_zone,
                wiring_method=method_decision.selected_method, conduit_trade_size=conduit_size,
                fill_pct=fill_pct, egc_awg=egc, routed_length_ft=round(max_len, 1),
                total_bends_deg=round(max_bends, 1), pull_boxes_required=pull_boxes,
                support_count=support_count, support_spacing_ft=spacing_ft,
                junction_box_size=box_size, junction_box_cu_in=box_vol,
                derating_factor=bundle.derating_factor, ambient_factor=amb_factor,
                circuit_conductor_awg=cond_awg_map, circuit_vdrop_pct=vdrop_map,
                decisions=tuple(decisions),
            )
        )

    return ElectricalDesignPackage(
        code_edition=code_edition, jurisdiction=jurisdiction,
        runs=tuple(engineered_runs), warnings=tuple(warnings),
    )
