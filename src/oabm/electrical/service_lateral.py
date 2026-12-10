"""Service-lateral conductor, raceway, sweep, and trench handoff sizing (Part of #232).

Bridges utility service modeling (#232) into electrical conductor/raceway sizing (#228)
and site trenching (#230) using NEC Table 310.16 / 250.66 and serving-utility
underground lateral defaults (SCE, LADWP, PG&E, generic). Quantity- and spec-only:
never embeds dollar pricing or labor rates.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil

__all__ = [
    "ServiceLateralSpec",
    "ServiceLateralPlan",
    "TrenchFeedRequest",
    "plan_service_lateral",
]

_CU_SERVICE_SIZES: tuple[tuple[int, str, float], ...] = (
    (100, "3 AWG", 3.0),
    (125, "1 AWG", 3.0),
    (150, "1/0 AWG", 3.0),
    (200, "3/0 AWG", 3.0),
    (225, "4/0 AWG", 3.5),
    (250, "250 kcmil", 3.5),
    (300, "350 kcmil", 4.0),
    (400, "500 kcmil", 4.0),
)

_GEC_BY_PHASE_SIZE: dict[str, str] = {
    "3 AWG": "8 AWG",
    "1 AWG": "6 AWG",
    "1/0 AWG": "6 AWG",
    "3/0 AWG": "4 AWG",
    "4/0 AWG": "2 AWG",
    "250 kcmil": "2 AWG",
    "350 kcmil": "2 AWG",
    "500 kcmil": "1/0 AWG",
}

_UTILITY_RULES: dict[str, tuple[float, float, float, float]] = {
    "SCE": (3.0, 36.0, 36.0, 250.0),
    "LADWP": (3.0, 36.0, 36.0, 200.0),
    "PGE": (3.0, 36.0, 30.0, 250.0),
    "GENERIC": (2.5, 24.0, 24.0, 300.0),
}


@dataclass(frozen=True)
class ServiceLateralSpec:
    """Inputs for sizing an underground or overhead utility service lateral."""

    utility: str
    service_amps: int
    voltage: str
    phase_count: int
    length_ft: float
    underground: bool = True
    contractor_installs_conduit: bool = True
    utility_pulls_conductors: bool = True
    bend_count_90_deg: int = 2
    spare_conduit_count: int = 0


@dataclass(frozen=True)
class TrenchFeedRequest:
    """Handoff payload feeding site trenching quantities (#230)."""

    length_ft: float
    conduit_count: int
    conduit_trade_size_in: float
    min_cover_depth_in: float
    pull_box_count: int
    contractor_scope: bool


@dataclass(frozen=True)
class ServiceLateralPlan:
    """Complete quantity-only service lateral spec feeding #228 and #230."""

    utility: str
    service_amps: int
    voltage: str
    parallel_sets: int
    phase_conductor_size: str
    neutral_conductor_size: str
    gec_conductor_size: str
    conduit_trade_size_in: float
    conduit_count: int
    sweep_radius_in: float
    sweep_count: int
    pull_box_count: int
    total_conduit_ft: float
    contractor_conductor_ft: float
    utility_conductor_ft: float
    trench_feed: TrenchFeedRequest | None
    notes: tuple[str, ...]


def _select_single_set_conductor(amps_per_set: float) -> tuple[str, float]:
    for rating, size, min_conduit in _CU_SERVICE_SIZES:
        if amps_per_set <= rating:
            return size, min_conduit
    return "500 kcmil", 4.0


def plan_service_lateral(spec: ServiceLateralSpec) -> ServiceLateralPlan:
    """Size service conductors, raceway, sweeps, pull boxes, and trench handoff."""
    if spec.service_amps <= 0:
        raise ValueError("service_amps must be positive")
    if spec.length_ft <= 0:
        raise ValueError("length_ft must be positive")
    if spec.phase_count not in (1, 3):
        raise ValueError("phase_count must be 1 or 3")

    utility_key = spec.utility.strip().upper()
    rule = _UTILITY_RULES.get(utility_key, _UTILITY_RULES["GENERIC"])
    util_min_conduit, min_sweep_in, min_cover_in, max_pull_ft = rule

    parallel_sets = max(1, ceil(spec.service_amps / 400.0))
    amps_per_set = spec.service_amps / parallel_sets
    phase_size, nec_min_conduit = _select_single_set_conductor(amps_per_set)
    neutral_size = phase_size
    gec_size = _GEC_BY_PHASE_SIZE.get(phase_size, "1/0 AWG")

    conduit_trade_size = max(nec_min_conduit, util_min_conduit if spec.underground else 2.0)
    active_conduits = parallel_sets
    total_conduits = active_conduits + max(0, spec.spare_conduit_count)

    notes: list[str] = []
    if spec.underground:
        pull_boxes_for_length = max(0, ceil(spec.length_ft / max_pull_ft) - 1)
        pull_boxes_for_bends = max(0, (spec.bend_count_90_deg - 3) // 3) if spec.bend_count_90_deg > 3 else 0
        pull_box_count = max(pull_boxes_for_length, pull_boxes_for_bends)
        sweep_count = max(0, spec.bend_count_90_deg) * total_conduits
        if spec.bend_count_90_deg > 3:
            notes.append(
                f"Exceeds 270 deg of bends ({spec.bend_count_90_deg}x90 deg); intermediate utility pull box required."
            )
    else:
        pull_box_count = 0
        sweep_count = 0
        notes.append("Overhead service drop modeled; no underground trenching required.")

    conductors_per_set = 3 if spec.phase_count == 1 else 4
    conductor_run_ft = (spec.length_ft + 20.0) * conductors_per_set * parallel_sets
    if spec.utility_pulls_conductors:
        utility_conductor_ft = round(conductor_run_ft, 1)
        contractor_conductor_ft = 0.0
        notes.append(f"{utility_key}: serving utility furnishes and pulls service conductors.")
    else:
        utility_conductor_ft = 0.0
        contractor_conductor_ft = round(conductor_run_ft, 1)
        notes.append(f"{utility_key}: contractor furnishes and pulls service conductors.")

    total_conduit_ft = round(spec.length_ft * total_conduits, 1) if spec.contractor_installs_conduit else 0.0
    if not spec.contractor_installs_conduit:
        notes.append("Conduit installation assigned to serving utility / civil contractor.")

    trench_feed = (
        TrenchFeedRequest(
            length_ft=round(spec.length_ft, 1),
            conduit_count=total_conduits,
            conduit_trade_size_in=conduit_trade_size,
            min_cover_depth_in=min_cover_in,
            pull_box_count=pull_box_count,
            contractor_scope=spec.contractor_installs_conduit,
        )
        if spec.underground
        else None
    )

    return ServiceLateralPlan(
        utility=utility_key,
        service_amps=spec.service_amps,
        voltage=spec.voltage,
        parallel_sets=parallel_sets,
        phase_conductor_size=phase_size,
        neutral_conductor_size=neutral_size,
        gec_conductor_size=gec_size,
        conduit_trade_size_in=conduit_trade_size,
        conduit_count=total_conduits,
        sweep_radius_in=min_sweep_in if spec.underground else 0.0,
        sweep_count=sweep_count,
        pull_box_count=pull_box_count,
        total_conduit_ft=total_conduit_ft,
        contractor_conductor_ft=contractor_conductor_ft,
        utility_conductor_ft=utility_conductor_ft,
        trench_feed=trench_feed,
        notes=tuple(notes),
    )
