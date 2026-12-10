"""Automated per-run wiring-method selection and NEC justification engine.

Selects an NEC-compliant wiring method (NM-B, MC, EMT, IMC, RMC, PVC-40,
PVC-80, LFMC, LFNC) for each electrical run based on occupancy, construction
type, environment (dry/damp/wet/plenum/corrosive), routing elevation
(above/below ground), and mechanical impact exposure, recording the explicit
NEC code basis and rejected alternatives.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class RunEnvironment:
    """Physical and code-classification context for one electrical run."""

    run_id: str
    occupancy: str = "commercial"  # residential_1_2_family | multifamily | commercial | industrial | assembly | healthcare
    construction_type: str = "type_iii"  # type_i | type_ii | type_iii | type_iv | type_v
    moisture: str = "dry"  # dry | damp | wet
    location: str = "interior_concealed"  # interior_concealed | interior_exposed | exterior | underground | plenum | concrete_encased
    impact_risk: bool = False
    heavy_impact_risk: bool = False
    corrosive: bool = False
    flexible_connection: bool = False
    max_stories: int = 1
    preferred_methods: tuple[str, ...] = ()


@dataclass(frozen=True)
class WiringMethodDecision:
    """Selected wiring method for a run with explicit NEC rule basis."""

    run_id: str
    selected_method: str
    nec_articles: tuple[str, ...]
    reasons: tuple[str, ...]
    rejected: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "selected_method": self.selected_method,
            "nec_articles": list(self.nec_articles),
            "reasons": list(self.reasons),
            "rejected": [{"method": m, "reason": r} for m, r in self.rejected],
            "warnings": list(self.warnings),
        }


def _nm_b_permitted(env: RunEnvironment) -> tuple[bool, str]:
    occ = env.occupancy.lower()
    if occ not in {"residential_1_2_family", "multifamily"}:
        return False, "NEC 334.10/334.12 restricts NM-B in non-residential occupancies"
    if env.construction_type.lower() in {"type_i", "type_ii"}:
        return False, "NEC 334.10(3) prohibits NM-B in Type I and Type II noncombustible Type I/II construction"
    if env.moisture != "dry":
        return False, "NEC 334.12(B)(4) prohibits NM-B where moisture is damp/wet"
    if env.location in {"exterior", "underground", "plenum", "concrete_encased"}:
        return False, f"NEC 334.12 prohibits NM-B in {env.location} locations"
    if env.impact_risk or env.heavy_impact_risk:
        return False, "NEC 334.15(B) prohibits unprotected NM-B where exposed to mechanical impact"
    return True, "NEC 334.10 permits NM-B in dry concealed Type III/IV/V residential construction"


def select_wiring_method(env: RunEnvironment) -> WiringMethodDecision:
    """Deterministically choose an NEC-compliant wiring method and explain why."""
    reasons: list[str] = []
    articles: list[str] = []
    rejected: list[tuple[str, str]] = []
    warnings: list[str] = []

    loc = env.location.lower()
    moisture = env.moisture.lower()
    occ = env.occupancy.lower()

    # 1. Flexible equipment/vibration whip.
    if env.flexible_connection:
        if moisture in {"damp", "wet"} or loc == "exterior" or env.corrosive:
            method = "LFNC" if env.corrosive else "LFMC"
            art = "NEC 356" if method == "LFNC" else "NEC 350"
            reasons.append(f"Flexible connection in {moisture}/{loc} environment requires liquidtight flex raceway")
            if env.corrosive:
                reasons.append("Corrosive atmosphere favors nonmetallic LFNC over metallic LFMC")
            articles.append(art)
            return WiringMethodDecision(env.run_id, method, tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))
        reasons.append("Dry interior flexible connection permitted with FMC/MC whip")
        articles.append("NEC 348")
        return WiringMethodDecision(env.run_id, "FMC", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 2. Underground or concrete-encased runs.
    if loc in {"underground", "concrete_encased"}:
        rejected.append(("NM-B", "Prohibited underground/in concrete per NEC 334.12(B)"))
        rejected.append(("EMT", "Corrosive soil/direct burial risk; PVC or protected RMC required per NEC 358.12"))
        if env.heavy_impact_risk or env.impact_risk:
            method = "PVC-80" if env.corrosive else "RMC"
            art = "NEC 352.10(F)" if method == "PVC-80" else "NEC 344.10"
            reasons.append(f"{loc} run with mechanical impact exposure requires heavy-wall raceway ({method})")
            articles.extend([art, "NEC 300.5"])
            return WiringMethodDecision(env.run_id, method, tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))
        reasons.append(f"{loc} run uses PVC-40 raceway with wet-rated conductors")
        articles.extend(["NEC 352.10", "NEC 300.5"])
        return WiringMethodDecision(env.run_id, "PVC-40", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 3. Environmental air-handling plenum.
    if loc == "plenum":
        rejected.append(("NM-B", "Prohibited inside air-handling plenums per NEC 300.22(C)"))
        rejected.append(("PVC-40", "Nonmetallic raceways prohibited in plenums per NEC 300.22(C)(1)"))
        reasons.append("Air-handling plenum space requires metallic raceway (EMT) per NEC 300.22(C)(1)")
        articles.extend(["NEC 300.22(C)", "NEC 358.10"])
        return WiringMethodDecision(env.run_id, "EMT", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 4. Corrosive environments (car wash, chemical, coastal salt spray).
    if env.corrosive:
        rejected.append(("EMT", "NEC 358.10(C) restricts untreated EMT in severe corrosive influences"))
        rejected.append(("MC", "Bare metal MC armor degrades in corrosive zones"))
        method = "PVC-80" if (env.impact_risk or env.heavy_impact_risk) else "PVC-40"
        reasons.append(f"Corrosive zone requires nonmetallic PVC raceway ({method})")
        articles.append("NEC 352.10")
        return WiringMethodDecision(env.run_id, method, tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 5. Heavy mechanical impact (loading docks, exposed industrial columns).
    if env.heavy_impact_risk:
        rejected.append(("EMT", "NEC 358.12(1) prohibits EMT where subject to heavy mechanical impact"))
        rejected.append(("MC", "NEC 330.12(1) prohibits MC where exposed to mechanical impact"))
        rejected.append(("PVC-40", "NEC 352.12(C) prohibits PVC-40 where exposed to mechanical impact"))
        reasons.append("Heavy mechanical impact exposure requires RMC steel conduit")
        articles.append("NEC 344.10")
        return WiringMethodDecision(env.run_id, "RMC", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 6. Moderate physical damage (exposed garage/warehouse walls < 8 ft).
    if env.impact_risk:
        rejected.append(("NM-B", "NEC 334.15(B) requires mechanical protection"))
        rejected.append(("MC", "NEC 330.12(1) prohibits MC where exposed to mechanical impact"))
        method = "IMC" if (moisture == "wet" or loc == "exterior") else "EMT"
        art = "NEC 342.10" if method == "IMC" else "NEC 358.10"
        reasons.append(f"Mechanical impact exposure in {moisture}/{loc} space selects {method}")
        articles.append(art)
        return WiringMethodDecision(env.run_id, method, tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 7. Exterior or wet/damp above-ground runs.
    if loc == "exterior" or moisture in {"wet", "damp"}:
        rejected.append(("NM-B", "NEC 334.12(B)(4) prohibits NM-B where moisture is damp/wet"))
        reasons.append(f"{loc}/{moisture} location requires raintight EMT using rain-rated fittings and wet-rated wire")
        articles.extend(["NEC 358.10(C)", "NEC 358.42"])
        return WiringMethodDecision(env.run_id, "EMT", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 8. Healthcare patient-care spaces require redundant metallic grounding path.
    if occ == "healthcare":
        rejected.append(("NM-B", "NEC 517.13 requires metallic raceway/cable qualified as EGC in patient care spaces"))
        reasons.append("Healthcare occupancy requires EMT (or HCF-MC) with redundant metallic grounding path per NEC 517.13")
        articles.extend(["NEC 517.13", "NEC 358.10"])
        return WiringMethodDecision(env.run_id, "EMT", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 9. Places of assembly (>=100 persons) require fire-rated metallic raceway/MC.
    if occ == "assembly":
        rejected.append(("NM-B", "NEC 518.4 limits NM cable in assembly spaces"))
        method = "EMT" if loc == "interior_exposed" else "MC"
        art = "NEC 358.10" if method == "EMT" else "NEC 330.10"
        reasons.append(f"Assembly occupancy ({loc}) selects {method} per NEC 518.4")
        articles.extend(["NEC 518.4", art])
        return WiringMethodDecision(env.run_id, method, tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    # 10. Dry interior residential vs commercial.
    nm_ok, nm_reason = _nm_b_permitted(env)
    if nm_ok:
        if "MC" in env.preferred_methods:
            reasons.append("MC selected per project preference (NM-B also permitted)")
            articles.append("NEC 330.10")
            return WiringMethodDecision(env.run_id, "MC", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))
        reasons.append(nm_reason)
        articles.append("NEC 334.10")
        return WiringMethodDecision(env.run_id, "NM-B", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    rejected.append(("NM-B", nm_reason))
    if loc == "interior_exposed":
        reasons.append("Dry commercial/industrial exposed interior run selects EMT for neatness and protection")
        articles.append("NEC 358.10")
        return WiringMethodDecision(env.run_id, "EMT", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))

    reasons.append("Dry concealed commercial/Type I-II interior run selects MC cable")
    articles.append("NEC 330.10")
    return WiringMethodDecision(env.run_id, "MC", tuple(articles), tuple(reasons), tuple(rejected), tuple(warnings))


def select_wiring_methods_batch(runs: Sequence[RunEnvironment]) -> list[WiringMethodDecision]:
    """Evaluate a batch of run environments in order."""
    return [select_wiring_method(run) for run in runs]
