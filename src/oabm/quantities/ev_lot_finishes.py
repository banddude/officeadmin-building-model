"""EV parking-lot finishes and concrete-pad takeoff quantities (Part of #230).

Computes quantity-only site finishes for EV charging stalls: concrete equipment
pads, protective pipe bollards, wheel stops, stall striping footage, ADA/EV
signage, and underground stub-up elbows. Never embeds dollar pricing or rates.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil

__all__ = [
    "EvStallGroup",
    "EvLotFinishesTakeoff",
    "compute_ev_lot_finishes",
]


@dataclass(frozen=True)
class EvStallGroup:
    """Group of EV charging stalls sharing mounting style and charger count."""

    group_id: str
    stall_count: int
    pedestal_count: int
    ada_stall_count: int = 0
    wall_mounted: bool = False
    bollards_per_pedestal: int = 2
    wheel_stop_per_stall: bool = True
    conduits_per_pedestal: int = 2
    conduit_trade_size_in: float = 1.0


@dataclass(frozen=True)
class EvLotFinishesTakeoff:
    """Aggregated quantity-only takeoff for EV lot civil and striping finishes."""

    total_stalls: int
    ada_stalls: int
    pedestal_pads_ea: int
    pad_concrete_cy: float
    bollards_ea: int
    bollard_concrete_cy: float
    wheel_stops_ea: int
    ev_signs_ea: int
    ada_signs_ea: int
    striping_lf: float
    stencil_markings_ea: int
    stub_up_elbows_ea: int
    stub_up_conduit_lf: float
    notes: tuple[str, ...]


# Standard pedestal concrete pad: 24" x 24" x 24" deep -> 8 cu ft = 0.296 cy
_PAD_CY_EACH = 8.0 / 27.0
# Standard 6" steel bollard footing: 12" dia x 36" deep -> ~2.356 cu ft = 0.0873 cy
_BOLLARD_CY_EACH = 2.356 / 27.0
# Standard stall stripe length (two 18-ft sides + 9-ft end = 45 lf; shared lines ~ 27 lf/stall,
# ADA access aisle adds ~36 lf of diagonal hatching)
_STRIPE_LF_PER_STANDARD_STALL = 27.0
_STRIPE_LF_PER_ADA_STALL = 63.0


def compute_ev_lot_finishes(groups: tuple[EvStallGroup, ...] | list[EvStallGroup]) -> EvLotFinishesTakeoff:
    """Compute quantity-only civil, concrete, bollard, and striping takeoff for EV stalls."""
    total_stalls = 0
    ada_stalls = 0
    pedestal_pads = 0
    bollards = 0
    wheel_stops = 0
    ev_signs = 0
    ada_signs = 0
    striping_lf = 0.0
    stencils = 0
    stub_elbows = 0
    stub_conduit_lf = 0.0
    notes: list[str] = []

    for g in groups:
        if g.stall_count <= 0:
            raise ValueError(f"Group {g.group_id!r} stall_count must be positive")
        if g.ada_stall_count < 0 or g.ada_stall_count > g.stall_count:
            raise ValueError(f"Group {g.group_id!r} ada_stall_count out of range")
        if g.pedestal_count < 0:
            raise ValueError(f"Group {g.group_id!r} pedestal_count cannot be negative")

        total_stalls += g.stall_count
        ada_stalls += g.ada_stall_count
        std_stalls = g.stall_count - g.ada_stall_count

        if not g.wall_mounted:
            pedestal_pads += g.pedestal_count
            bollards += g.pedestal_count * max(0, g.bollards_per_pedestal)
        else:
            notes.append(f"{g.group_id}: wall-mounted chargers; concrete pedestal pads omitted.")

        if g.wheel_stop_per_stall:
            wheel_stops += g.stall_count

        ev_signs += g.stall_count
        ada_signs += g.ada_stall_count
        stencils += g.stall_count + g.ada_stall_count
        striping_lf += std_stalls * _STRIPE_LF_PER_STANDARD_STALL + g.ada_stall_count * _STRIPE_LF_PER_ADA_STALL

        stub_elbows += g.pedestal_count * max(0, g.conduits_per_pedestal)
        # Assume 5 lf vertical riser/sweep per stub-up conduit
        stub_conduit_lf += g.pedestal_count * max(0, g.conduits_per_pedestal) * 5.0

    pad_cy = round(pedestal_pads * _PAD_CY_EACH, 2)
    bollard_cy = round(bollards * _BOLLARD_CY_EACH, 2)

    if total_stalls >= 4 and ada_stalls == 0:
        notes.append(
            f"Check accessibility compliance: {total_stalls} EV stalls configured with 0 ADA EV stalls "
            f"(typical minimum is {max(1, ceil(total_stalls / 25))} accessible stall)."
        )

    return EvLotFinishesTakeoff(
        total_stalls=total_stalls,
        ada_stalls=ada_stalls,
        pedestal_pads_ea=pedestal_pads,
        pad_concrete_cy=pad_cy,
        bollards_ea=bollards,
        bollard_concrete_cy=bollard_cy,
        wheel_stops_ea=wheel_stops,
        ev_signs_ea=ev_signs,
        ada_signs_ea=ada_signs,
        striping_lf=round(striping_lf, 1),
        stencil_markings_ea=stencils,
        stub_up_elbows_ea=stub_elbows,
        stub_up_conduit_lf=round(stub_conduit_lf, 1),
        notes=tuple(notes),
    )
