"""Circuit homerun bundling and NEC 310.15(C)(1) conductor derating planner.

Groups compatible branch circuits sharing a corridor/homerun into common
raceways while enforcing NEC 310.15(C)(1) current-carrying conductor (CCC)
adjustment factors, voltage/system segregation (e.g. 120/208V vs 277/480V,
emergency vs normal), and configurable maximum CCC caps per conduit.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

# NEC Table 310.15(C)(1) adjustment factors by total current-carrying conductors.
def nec_ccc_derating_factor(ccc_count: int) -> float:
    """Return NEC Table 310.15(C)(1) ampacity adjustment factor."""
    if ccc_count <= 3:
        return 1.00
    if ccc_count <= 6:
        return 0.80
    if ccc_count <= 9:
        return 0.70
    if ccc_count <= 20:
        return 0.50
    if ccc_count <= 30:
        return 0.45
    if ccc_count <= 40:
        return 0.40
    return 0.35


# Copper THHN 90C column ampacities used as derating starting point (NEC 310.16).
CU_90C_AMPACITY: dict[str, float] = {
    "14": 25.0,
    "12": 30.0,
    "10": 40.0,
    "8": 55.0,
    "6": 75.0,
    "4": 95.0,
    "3": 115.0,
    "2": 130.0,
    "1": 145.0,
    "1/0": 170.0,
    "2/0": 195.0,
    "3/0": 225.0,
    "4/0": 260.0,
}

AWG_ORDER: tuple[str, ...] = ("14", "12", "10", "8", "6", "4", "3", "2", "1", "1/0", "2/0", "3/0", "4/0")


@dataclass(frozen=True)
class HomerunCircuit:
    """One circuit candidate for shared-raceway bundling."""

    circuit_id: str
    panel_id: str
    corridor_zone: str
    system_voltage: str  # e.g. "120/208V" or "277/480V"
    emergency: bool
    ocpd_amps: int
    base_awg: str
    current_carrying_conductors: int = 2  # 2 for 1-pole, 3 for 3-phase MWBC


@dataclass(frozen=True)
class BundledCircuitSizing:
    """Resulting conductor sizing for one circuit inside a shared raceway."""

    circuit_id: str
    ocpd_amps: int
    base_awg: str
    selected_awg: str
    upsized: bool
    derated_ampacity_a: float


@dataclass(frozen=True)
class RacewayBundle:
    """A planned shared raceway carrying one or more compatible circuits."""

    bundle_id: str
    panel_id: str
    corridor_zone: str
    system_voltage: str
    emergency: bool
    total_ccc: int
    derating_factor: float
    circuits: tuple[BundledCircuitSizing, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "panel_id": self.panel_id,
            "corridor_zone": self.corridor_zone,
            "system_voltage": self.system_voltage,
            "emergency": self.emergency,
            "total_ccc": self.total_ccc,
            "derating_factor": self.derating_factor,
            "circuits": [
                {
                    "circuit_id": c.circuit_id,
                    "ocpd_amps": c.ocpd_amps,
                    "base_awg": c.base_awg,
                    "selected_awg": c.selected_awg,
                    "upsized": c.upsized,
                    "derated_ampacity_a": round(c.derated_ampacity_a, 2),
                }
                for c in self.circuits
            ],
        }


def _select_awg_for_derating(base_awg: str, ocpd_amps: int, factor: float) -> tuple[str, float]:
    """Return smallest AWG >= base_awg whose derated 90C ampacity meets ocpd_amps."""
    start_idx = AWG_ORDER.index(base_awg) if base_awg in AWG_ORDER else 0
    for awg in AWG_ORDER[start_idx:]:
        derated = CU_90C_AMPACITY[awg] * factor
        if derated >= float(ocpd_amps):
            return awg, derated
    last = AWG_ORDER[-1]
    return last, CU_90C_AMPACITY[last] * factor


def plan_circuit_bundles(
    circuits: Sequence[HomerunCircuit],
    *,
    max_ccc_per_raceway: int = 9,
) -> list[RacewayBundle]:
    """Bundle compatible circuits into raceways and compute NEC derating/upsizing.

    Segregates by (panel_id, corridor_zone, system_voltage, emergency) per
    NEC 700.10(B) (emergency wiring kept independent) and practical voltage
    segregation, packing each bin up to ``max_ccc_per_raceway`` (default 9 CCC,
    i.e. 70% derating threshold where #12 THHN stays >= 21A for 20A circuits).
    """
    if max_ccc_per_raceway < 2:
        raise ValueError("max_ccc_per_raceway must be >= 2")

    groups: dict[tuple[str, str, str, bool], list[HomerunCircuit]] = {}
    for c in circuits:
        key = (c.panel_id, c.corridor_zone, c.system_voltage, c.emergency)
        groups.setdefault(key, []).append(c)

    bundles: list[RacewayBundle] = []
    bundle_idx = 0

    for key in sorted(groups.keys()):
        panel_id, zone, voltage, emerg = key
        items = sorted(groups[key], key=lambda x: x.circuit_id)
        bins: list[list[HomerunCircuit]] = []
        current_bin: list[HomerunCircuit] = []
        current_ccc = 0

        for item in items:
            if current_bin and current_ccc + item.current_carrying_conductors > max_ccc_per_raceway:
                bins.append(current_bin)
                current_bin = [item]
                current_ccc = item.current_carrying_conductors
            else:
                current_bin.append(item)
                current_ccc += item.current_carrying_conductors
        if current_bin:
            bins.append(current_bin)

        for b in bins:
            bundle_idx += 1
            total_ccc = sum(x.current_carrying_conductors for x in b)
            factor = nec_ccc_derating_factor(total_ccc)
            sized: list[BundledCircuitSizing] = []
            for x in b:
                sel_awg, derated_a = _select_awg_for_derating(x.base_awg, x.ocpd_amps, factor)
                sized.append(
                    BundledCircuitSizing(
                        circuit_id=x.circuit_id,
                        ocpd_amps=x.ocpd_amps,
                        base_awg=x.base_awg,
                        selected_awg=sel_awg,
                        upsized=(sel_awg != x.base_awg),
                        derated_ampacity_a=derated_a,
                    )
                )
            bundles.append(
                RacewayBundle(
                    bundle_id=f"bundle-{bundle_idx:03d}",
                    panel_id=panel_id,
                    corridor_zone=zone,
                    system_voltage=voltage,
                    emergency=emerg,
                    total_ccc=total_ccc,
                    derating_factor=factor,
                    circuits=tuple(sized),
                )
            )
    return bundles
