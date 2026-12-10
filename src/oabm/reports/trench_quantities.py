"""Model-derived underground trench, excavation, backfill, and restoration quantities (#230).

Computes deterministic trench excavation, sand/gravel bedding, backfill, spoils,
warning tape, saw-cutting, and surface-restoration quantities directly from
canonical ``BuildingModel`` route centerlines and caller-supplied trench specs
(width, depth, bedding depth, surface type, dig method, and optional shared
trench grouping).

Fail-closed rules:
- Never mutates the canonical model or invents burial depths.
- Shared trench groups are counted once for excavation/backfill/restoration
  using the group's governing length and envelope so multiple runs in a shared
  trench are never double-excavated.
- No prices or labor rates are stored in this public repo.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import math
from typing import Any

from oabm.model import BuildingModel, ContractError

TRENCH_QUANTITIES_VERSION = "trench-quantities-v1"

ALLOWED_SURFACE_TYPES = frozenset({
    "soil",
    "asphalt",
    "concrete",
    "pavers",
    "landscape",
    "turf",
})
HARDSCAPE_SURFACES = frozenset({"asphalt", "concrete", "pavers"})
ALLOWED_DIG_METHODS = frozenset({"machine", "hand"})
_ALLOWED_SPEC_KEYS = frozenset({
    "route_id",
    "width_m",
    "depth_m",
    "bedding_depth_m",
    "surface_type",
    "dig_method",
    "swell_factor",
    "shared_trench_id",
})


def _model_sha256(model: BuildingModel) -> str:
    return hashlib.sha256(model.to_json(indent=None).encode("utf-8")).hexdigest()


def _positive_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ContractError(f"{label} must be a finite positive number")
    return float(value)


def _nonnegative_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ContractError(f"{label} must be a finite nonnegative number")
    return float(value)


def _horizontal_length_m(points: Sequence[Any]) -> float:
    total = 0.0
    for a, b in zip(points, points[1:]):
        total += math.hypot(float(b.x) - float(a.x), float(b.y) - float(a.y))
    return total


def derive_trench_quantities(
    model: BuildingModel,
    *,
    trench_specs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute excavation, bedding, backfill, spoils, and restoration quantities.

    Parameters
    ----------
    model:
        Canonical ``BuildingModel`` (read-only).
    trench_specs:
        Non-empty sequence of per-route trench specification mappings with
        required ``route_id``, ``width_m``, ``depth_m``, ``surface_type`` and
        optional ``bedding_depth_m`` (default ``0.15``), ``dig_method``
        (default ``"machine"``), ``swell_factor`` (default ``1.2``), and
        ``shared_trench_id`` (optional string grouping multiple routes into one
        shared trench).
    """
    if not isinstance(model, BuildingModel):
        raise ContractError("derive_trench_quantities requires a BuildingModel")
    if (
        isinstance(trench_specs, (str, bytes, Mapping))
        or not isinstance(trench_specs, Sequence)
        or not trench_specs
    ):
        raise ContractError("trench_specs must be a non-empty sequence of mappings")

    routes_by_id = {route.id: route for route in model.routes}
    seen_routes: set[str] = set()
    parsed: list[dict[str, Any]] = []

    for idx, raw in enumerate(trench_specs):
        if not isinstance(raw, Mapping):
            raise ContractError(f"trench_specs[{idx}] must be a mapping")
        extra = set(raw) - _ALLOWED_SPEC_KEYS
        if extra:
            raise ContractError(f"unsupported keys in trench_specs[{idx}]: {sorted(extra)}")
        route_id = raw.get("route_id")
        if not isinstance(route_id, str) or not route_id.strip():
            raise ContractError(f"trench_specs[{idx}].route_id must be non-empty text")
        rid = route_id.strip()
        if rid in seen_routes:
            raise ContractError(f"duplicate trench spec for route {rid!r}")
        if rid not in routes_by_id:
            raise ContractError(f"trench spec references unknown route {rid!r}")
        seen_routes.add(rid)

        width_m = _positive_number(raw.get("width_m"), f"trench_specs[{idx}].width_m")
        depth_m = _positive_number(raw.get("depth_m"), f"trench_specs[{idx}].depth_m")
        bedding_m = _nonnegative_number(
            raw.get("bedding_depth_m", 0.15),
            f"trench_specs[{idx}].bedding_depth_m",
        )
        if bedding_m > depth_m:
            raise ContractError(f"trench_specs[{idx}].bedding_depth_m cannot exceed depth_m")
        surface = raw.get("surface_type")
        if not isinstance(surface, str) or surface not in ALLOWED_SURFACE_TYPES:
            raise ContractError(
                f"trench_specs[{idx}].surface_type must be one of {sorted(ALLOWED_SURFACE_TYPES)}"
            )
        dig_method = raw.get("dig_method", "machine")
        if not isinstance(dig_method, str) or dig_method not in ALLOWED_DIG_METHODS:
            raise ContractError(
                f"trench_specs[{idx}].dig_method must be one of {sorted(ALLOWED_DIG_METHODS)}"
            )
        swell = _positive_number(raw.get("swell_factor", 1.2), f"trench_specs[{idx}].swell_factor")
        if swell < 1.0:
            raise ContractError(f"trench_specs[{idx}].swell_factor must be >= 1.0")
        shared_id = raw.get("shared_trench_id")
        if shared_id is not None:
            if not isinstance(shared_id, str) or not shared_id.strip():
                raise ContractError(f"trench_specs[{idx}].shared_trench_id must be non-empty text or null")
            shared_id = shared_id.strip()

        pts = getattr(getattr(routes_by_id[rid], "centerline", None), "points", None)
        if not pts or len(pts) < 2:
            raise ContractError(f"route {rid!r} has no valid centerline points for trench calculation")
        horiz_len = _horizontal_length_m(pts)
        if horiz_len <= 0.0:
            raise ContractError(f"route {rid!r} has zero horizontal trench length")

        parsed.append({
            "route_id": rid,
            "shared_trench_id": shared_id,
            "length_m": horiz_len,
            "width_m": width_m,
            "depth_m": depth_m,
            "bedding_depth_m": bedding_m,
            "surface_type": surface,
            "dig_method": dig_method,
            "swell_factor": swell,
        })

    # Group by shared_trench_id (or standalone per route)
    groups: dict[str, list[dict[str, Any]]] = {}
    for entry in parsed:
        trench_key = (
            f"shared:{entry['shared_trench_id']}"
            if entry["shared_trench_id"] is not None
            else f"route:{entry['route_id']}"
        )
        groups.setdefault(trench_key, []).append(entry)

    trenches: list[dict[str, Any]] = []
    restoration_by_surface: dict[str, float] = {}
    total_length = 0.0
    total_cut_m3 = 0.0
    total_bedding_m3 = 0.0
    total_backfill_m3 = 0.0
    total_spoils_m3 = 0.0
    total_saw_cut_m = 0.0
    total_warning_tape_m = 0.0

    for trench_key in sorted(groups):
        members = sorted(groups[trench_key], key=lambda e: e["route_id"])
        surface_set = {m["surface_type"] for m in members}
        dig_set = {m["dig_method"] for m in members}
        if len(surface_set) > 1:
            raise ContractError(
                f"shared trench {trench_key!r} has conflicting surface_type values: {sorted(surface_set)}"
            )
        if len(dig_set) > 1:
            raise ContractError(
                f"shared trench {trench_key!r} has conflicting dig_method values: {sorted(dig_set)}"
            )
        length_m = max(m["length_m"] for m in members)
        width_m = max(m["width_m"] for m in members)
        depth_m = max(m["depth_m"] for m in members)
        bedding_m = max(m["bedding_depth_m"] for m in members)
        swell = max(m["swell_factor"] for m in members)
        surface = next(iter(surface_set))
        dig_method = next(iter(dig_set))

        cut_m3 = length_m * width_m * depth_m
        bedding_m3 = length_m * width_m * bedding_m
        backfill_m3 = max(0.0, cut_m3 - bedding_m3)
        spoils_m3 = cut_m3 * swell
        restoration_m2 = length_m * width_m
        saw_cut_m = 2.0 * length_m if surface in HARDSCAPE_SURFACES else 0.0
        warning_tape_m = length_m

        total_length += length_m
        total_cut_m3 += cut_m3
        total_bedding_m3 += bedding_m3
        total_backfill_m3 += backfill_m3
        total_spoils_m3 += spoils_m3
        total_saw_cut_m += saw_cut_m
        total_warning_tape_m += warning_tape_m
        restoration_by_surface[surface] = restoration_by_surface.get(surface, 0.0) + restoration_m2

        trenches.append({
            "trench_id": trench_key,
            "route_ids": [m["route_id"] for m in members],
            "shared": len(members) > 1,
            "surface_type": surface,
            "dig_method": dig_method,
            "length_m": round(length_m, 4),
            "width_m": round(width_m, 4),
            "depth_m": round(depth_m, 4),
            "bedding_depth_m": round(bedding_m, 4),
            "cut_volume_m3": round(cut_m3, 4),
            "bedding_volume_m3": round(bedding_m3, 4),
            "backfill_volume_m3": round(backfill_m3, 4),
            "spoils_volume_m3": round(spoils_m3, 4),
            "saw_cut_length_m": round(saw_cut_m, 4),
            "warning_tape_length_m": round(warning_tape_m, 4),
            "restoration_area_m2": round(restoration_m2, 4),
        })

    return {
        "version": TRENCH_QUANTITIES_VERSION,
        "model_id": model.model_id,
        "model_sha256": _model_sha256(model),
        "trenches": trenches,
        "totals": {
            "trench_count": len(trenches),
            "trench_length_m": round(total_length, 4),
            "cut_volume_m3": round(total_cut_m3, 4),
            "bedding_volume_m3": round(total_bedding_m3, 4),
            "backfill_volume_m3": round(total_backfill_m3, 4),
            "spoils_volume_m3": round(total_spoils_m3, 4),
            "saw_cut_length_m": round(total_saw_cut_m, 4),
            "warning_tape_length_m": round(total_warning_tape_m, 4),
            "restoration_area_m2_by_surface": {
                k: round(v, 4) for k, v in sorted(restoration_by_surface.items())
            },
        },
    }
