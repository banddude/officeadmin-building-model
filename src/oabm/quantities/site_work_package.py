"""Unified site and underground electrical work package (Closes #230).

Combines NEC 300.5 burial sizing, shared trenches, utility separation checks,
bore/sleeve runs, excavation/spoils, bedding/backfill/compaction lifts, surface
restoration, site structures, optional EV lot finishes, and equipment hours.
Quantities and durations only — zero dollar pricing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil
from typing import Any, Sequence

from oabm.quantities.ev_lot_finishes import EvLotFinishesTakeoff, EvStallGroup, compute_ev_lot_finishes
from oabm.quantities.surface_restoration import SurfaceRestorationSummary, TrenchCrossingSegment, compute_surface_restoration

__all__ = [
    "SiteWorkRules", "SiteRunSpec", "SiteStructureSpec", "UtilitySeparationFinding",
    "TrenchDesignRow", "EquipmentDurationSummary", "SiteWorkPackage", "build_site_work_package",
]

_COVER_IN: dict[tuple[str, str], float] = {
    ("rmc", "soil"): 6.0, ("rmc", "asphalt"): 6.0, ("rmc", "concrete"): 6.0,
    ("pvc_40", "soil"): 18.0, ("pvc_40", "asphalt"): 24.0, ("pvc_40", "concrete"): 18.0,
    ("pvc_80", "soil"): 18.0, ("pvc_80", "asphalt"): 24.0, ("pvc_80", "concrete"): 18.0,
    ("direct_burial", "soil"): 24.0, ("direct_burial", "asphalt"): 24.0, ("direct_burial", "concrete"): 24.0,
    ("concrete_encased", "soil"): 18.0, ("concrete_encased", "asphalt"): 18.0, ("concrete_encased", "concrete"): 18.0,
}
_STRUCT_CY: dict[str, float] = {
    "pull_box": 0.15, "vault": 1.25, "equipment_pad": 0.85,
    "pole_base": 0.65, "bollard": 0.09, "stub_up": 0.0,
}


@dataclass(frozen=True)
class SiteWorkRules:
    bedding_depth_in: float = 6.0
    lift_thickness_in: float = 8.0
    swell_factor: float = 1.25
    min_utility_separation_in: dict[str, float] = field(
        default_factory=lambda: {"gas": 12.0, "water": 12.0, "sewer": 18.0, "telecom": 6.0}
    )
    excavator_cy_per_hr: float = 12.0
    trencher_lf_per_hr: float = 45.0
    hand_dig_cy_per_hr: float = 0.75
    compactor_lf_per_hr: float = 60.0
    concrete_saw_lf_per_hr: float = 80.0
    bore_rig_lf_per_hr: float = 25.0
    dump_truck_cy_per_load: float = 10.0
    haul_hr_per_load: float = 1.5


@dataclass(frozen=True)
class SiteRunSpec:
    run_id: str
    surface_type: str
    length_ft: float
    wiring_method: str = "pvc_40"
    conduit_count: int = 1
    conduit_trade_size_in: float = 2.0
    shared_trench_group: str | None = None
    adjacent_utilities: tuple[tuple[str, float], ...] = ()
    excavation_method: str = "machine"
    access_limited: bool = False
    use_slurry_backfill: bool = False
    compaction_testing_required: bool = False
    irrigation_zones_crossed: int = 0


@dataclass(frozen=True)
class SiteStructureSpec:
    structure_id: str
    kind: str
    quantity: int = 1
    concrete_cy_each: float | None = None


@dataclass(frozen=True)
class UtilitySeparationFinding:
    run_id: str
    utility_kind: str
    actual_in: float
    required_in: float
    compliant: bool


@dataclass(frozen=True)
class TrenchDesignRow:
    run_id: str
    surface_type: str
    length_ft: float
    method: str
    shared_trench_group: str | None
    cover_in: float
    trench_depth_in: float
    trench_width_in: float
    compaction_lifts: int
    compaction_method: str
    is_bore: bool


@dataclass(frozen=True)
class EquipmentDurationSummary:
    excavator_hr: float
    trencher_hr: float
    compactor_hr: float
    concrete_saw_hr: float
    dump_haul_hr: float
    bore_rig_hr: float
    hand_dig_crew_hr: float

    def to_dict(self) -> dict[str, float]:
        return {k: round(getattr(self, k), 2) for k in self.__dataclass_fields__}


@dataclass(frozen=True)
class SiteWorkPackage:
    trench_designs: tuple[TrenchDesignRow, ...]
    surface_restoration: SurfaceRestorationSummary
    bore_lf: float
    sleeve_count: int
    spoil_swelled_cy: float
    irrigation_repairs_ea: int
    compaction_tests_ea: int
    structure_counts: dict[str, int]
    structure_concrete_cy: float
    ev_lot_finishes: EvLotFinishesTakeoff | None
    utility_separation_findings: tuple[UtilitySeparationFinding, ...]
    equipment_durations: EquipmentDurationSummary

    @property
    def has_separation_violations(self) -> bool:
        return any(not f.compliant for f in self.utility_separation_findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trench_run_count": len(self.trench_designs),
            "bore_lf": round(self.bore_lf, 2),
            "sleeve_count": self.sleeve_count,
            "spoil_swelled_cy": round(self.spoil_swelled_cy, 3),
            "irrigation_repairs_ea": self.irrigation_repairs_ea,
            "compaction_tests_ea": self.compaction_tests_ea,
            "structure_counts": dict(sorted(self.structure_counts.items())),
            "structure_concrete_cy": round(self.structure_concrete_cy, 3),
            "surface_restoration": self.surface_restoration.to_dict(),
            "equipment_durations": self.equipment_durations.to_dict(),
            "has_separation_violations": self.has_separation_violations,
            "ev_lot_stalls": self.ev_lot_finishes.total_stalls if self.ev_lot_finishes else 0,
        }

    def to_markdown(self) -> str:
        lines = [
            "# Site & Underground Work Takeoff",
            f"- Open trench: `{self.surface_restoration.total_trench_lf:.1f} LF` | Bore: `{self.bore_lf:.1f} LF` | Sleeves: `{self.sleeve_count}`",
            f"- Sawcut: `{self.surface_restoration.total_sawcut_lf:.1f} LF` | Warning tape: `{self.surface_restoration.warning_tape_lf:.1f} LF`",
            f"- Excavation: `{self.surface_restoration.excavation_cy:.2f} CY` | Swelled spoils: `{self.spoil_swelled_cy:.2f} CY`",
            f"- Structure concrete: `{self.structure_concrete_cy:.2f} CY` | Compaction tests: `{self.compaction_tests_ea}` | Irrigation repairs: `{self.irrigation_repairs_ea}`",
        ]
        if self.has_separation_violations:
            lines.append("- **Utility separation alert**: verify clearances before digging.")
        return "\n".join(lines)


def _bucket(surface: str) -> str:
    s = surface.strip().lower()
    if s in {"soil", "dirt", "turf", "landscape"}:
        return "soil"
    if s in {"asphalt", "pavers"}:
        return "asphalt"
    if s == "concrete":
        return "concrete"
    raise ValueError(f"Unsupported surface_type: {surface!r}")


def _rest_surface(surface: str) -> str:
    s = surface.strip().lower()
    return {"soil": "dirt", "turf": "landscape"}.get(s, s)


def build_site_work_package(
    runs: Sequence[SiteRunSpec],
    *,
    structures: Sequence[SiteStructureSpec] = (),
    ev_groups: Sequence[EvStallGroup] = (),
    rules: SiteWorkRules = SiteWorkRules(),
) -> SiteWorkPackage:
    designs: list[TrenchDesignRow] = []
    segs: list[TrenchCrossingSegment] = []
    findings: list[UtilitySeparationFinding] = []
    seen_shared: set[str] = set()
    bore_lf = machine_cy = trencher_lf = hand_cy = comp_lf = 0.0
    sleeves = irr_repairs = comp_tests = 0

    for run in runs:
        if run.length_ft <= 0:
            raise ValueError(f"length_ft must be positive: {run.run_id!r}")
        cover_in = _COVER_IN.get((run.wiring_method.lower(), _bucket(run.surface_type)), 24.0)
        od_in = max(1.0, run.conduit_trade_size_in + 0.35)
        depth_in = cover_in + od_in + rules.bedding_depth_in
        width_in = max(12.0, run.conduit_count * (od_in + 2.0) + 6.0)

        for util, actual in run.adjacent_utilities:
            req = rules.min_utility_separation_in.get(util.lower(), 12.0)
            findings.append(UtilitySeparationFinding(run.run_id, util.lower(), actual, req, actual >= req))

        is_bore = run.excavation_method.lower() == "bore"
        method = "hand_dig" if (run.access_limited and not is_bore) else run.excavation_method.lower()
        if is_bore:
            bore_lf += run.length_ft
            sleeves += max(1, run.conduit_count)
            designs.append(TrenchDesignRow(run.run_id, run.surface_type.lower(), run.length_ft, "bore", run.shared_trench_group, cover_in, depth_in, width_in, 0, "none_bore", True))
            continue

        backfill_in = max(0.0, depth_in - rules.bedding_depth_in)
        lifts = 0 if run.use_slurry_backfill else max(1, ceil(backfill_in / max(1.0, rules.lift_thickness_in)))
        comp_method = "slurry_no_compaction" if run.use_slurry_backfill else ("jumping_jack" if width_in <= 18.0 else "plate_compactor")
        designs.append(TrenchDesignRow(run.run_id, run.surface_type.lower(), run.length_ft, method, run.shared_trench_group, cover_in, depth_in, width_in, lifts, comp_method, False))

        if run.shared_trench_group is not None:
            if run.shared_trench_group in seen_shared:
                continue
            seen_shared.add(run.shared_trench_group)

        irr_repairs += max(0, run.irrigation_zones_crossed)
        if run.compaction_testing_required:
            comp_tests += max(1, ceil(run.length_ft / 100.0))

        w_ft, d_ft = width_in / 12.0, depth_in / 12.0
        seg_cy = (run.length_ft * w_ft * d_ft) / 27.0
        segs.append(TrenchCrossingSegment(run.run_id, _rest_surface(run.surface_type), run.length_ft, w_ft, d_ft, rules.bedding_depth_in / 12.0, run.use_slurry_backfill))

        if method == "hand_dig":
            hand_cy += seg_cy
        elif method == "trencher":
            trencher_lf += run.length_ft
        else:
            machine_cy += seg_cy
        if not run.use_slurry_backfill:
            comp_lf += run.length_ft * max(1, lifts)

    restoration = compute_surface_restoration(segs)
    swelled_cy = restoration.spoil_hauloff_cy * rules.swell_factor

    struct_counts: dict[str, int] = {}
    struct_cy = 0.0
    for st in structures:
        k = st.kind.strip().lower()
        struct_counts[k] = struct_counts.get(k, 0) + st.quantity
        struct_cy += (st.concrete_cy_each if st.concrete_cy_each is not None else _STRUCT_CY.get(k, 0.0)) * st.quantity

    ev_takeoff = compute_ev_lot_finishes(list(ev_groups)) if ev_groups else None
    if ev_takeoff is not None:
        struct_cy += ev_takeoff.pad_concrete_cy + ev_takeoff.bollard_concrete_cy

    loads = ceil(swelled_cy / rules.dump_truck_cy_per_load) if swelled_cy > 0 else 0
    equip = EquipmentDurationSummary(
        excavator_hr=machine_cy / rules.excavator_cy_per_hr if machine_cy else 0.0,
        trencher_hr=trencher_lf / rules.trencher_lf_per_hr if trencher_lf else 0.0,
        compactor_hr=comp_lf / rules.compactor_lf_per_hr if comp_lf else 0.0,
        concrete_saw_hr=restoration.total_sawcut_lf / rules.concrete_saw_lf_per_hr if restoration.total_sawcut_lf else 0.0,
        dump_haul_hr=loads * rules.haul_hr_per_load,
        bore_rig_hr=bore_lf / rules.bore_rig_lf_per_hr if bore_lf else 0.0,
        hand_dig_crew_hr=hand_cy / rules.hand_dig_cy_per_hr if hand_cy else 0.0,
    )
    return SiteWorkPackage(
        trench_designs=tuple(designs), surface_restoration=restoration, bore_lf=bore_lf,
        sleeve_count=sleeves, spoil_swelled_cy=swelled_cy, irrigation_repairs_ea=irr_repairs,
        compaction_tests_ea=comp_tests, structure_counts=struct_counts, structure_concrete_cy=struct_cy,
        ev_lot_finishes=ev_takeoff, utility_separation_findings=tuple(findings), equipment_durations=equip,
    )
