"""Model-derived install-height and lift/access-equipment analysis (#234).

Inspects canonical electrical devices, equipment, boxes, and routes (read-only)
to measure working heights above level elevation and group entities into
editable access-equipment tiers (for example: ground reach, ladder, scaffold,
scissor lift, or boom lift).

No labor rates, productivity multipliers, or rental prices are stored here;
those belong in OfficeAdmin. This module produces deterministic, model-bound
geometric facts and equipment-tier counts that pricing/labor engines consume.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import math
from typing import Any

from oabm.model import BuildingModel, ContractError

ELEVATION_ACCESS_VERSION = "elevation-access-v1"

DEFAULT_HEIGHT_BANDS: tuple[dict[str, Any], ...] = (
    {"band_id": "ground_reach", "max_height_m": 2.4, "equipment": "none"},
    {"band_id": "step_ladder", "max_height_m": 3.6, "equipment": "step_ladder"},
    {"band_id": "scissor_lift", "max_height_m": 8.0, "equipment": "scissor_lift"},
    {"band_id": "boom_lift", "max_height_m": None, "equipment": "boom_lift"},
)

ALLOWED_SITE_CONDITIONS = frozenset({
    "occupied_space",
    "hillside_site",
    "no_truck_access",
    "off_hours_shutdown",
    "prevailing_wage",
    "overtime_required",
})


def _model_sha256(model: BuildingModel) -> str:
    return hashlib.sha256(model.to_json(indent=None).encode("utf-8")).hexdigest()


def _validate_height_bands(
    height_bands: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    if (
        isinstance(height_bands, (str, bytes, Mapping))
        or not isinstance(height_bands, Sequence)
        or not height_bands
    ):
        raise ContractError("height_bands must be a non-empty sequence of mappings")
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    prev_max = 0.0
    for idx, raw in enumerate(height_bands):
        if not isinstance(raw, Mapping):
            raise ContractError(f"height_bands[{idx}] must be a mapping")
        band_id = raw.get("band_id")
        equipment = raw.get("equipment")
        max_h = raw.get("max_height_m")
        if not isinstance(band_id, str) or not band_id.strip():
            raise ContractError(f"height_bands[{idx}].band_id must be non-empty text")
        if not isinstance(equipment, str) or not equipment.strip():
            raise ContractError(f"height_bands[{idx}].equipment must be non-empty text")
        bid = band_id.strip()
        if bid in seen_ids:
            raise ContractError(f"duplicate height band_id {bid!r}")
        seen_ids.add(bid)
        is_last = idx == len(height_bands) - 1
        if max_h is None:
            if not is_last:
                raise ContractError("only the final height band may have max_height_m=None")
            max_val = None
        else:
            if isinstance(max_h, bool) or not isinstance(max_h, (int, float)) or not math.isfinite(max_h):
                raise ContractError(f"height_bands[{idx}].max_height_m must be a finite number or None")
            max_val = float(max_h)
            if max_val <= prev_max:
                raise ContractError("height_bands max_height_m values must be strictly increasing and positive")
            prev_max = max_val
        normalized.append({
            "band_id": bid,
            "equipment": equipment.strip(),
            "max_height_m": max_val,
        })
    if normalized[-1]["max_height_m"] is not None:
        raise ContractError("final height band must have max_height_m=None to remain exhaustive")
    return normalized


def _polyline_length(points: Sequence[Any]) -> float:
    total = 0.0
    for a, b in zip(points, points[1:]):
        total += math.dist((a.x, a.y, a.z), (b.x, b.y, b.z))
    return total


def _classify_band(height_m: float, bands: list[dict[str, Any]]) -> dict[str, Any]:
    for band in bands:
        limit = band["max_height_m"]
        if limit is None or height_m <= limit:
            return band
    return bands[-1]


def analyze_install_heights(
    model: BuildingModel,
    *,
    height_bands: Sequence[Mapping[str, Any]] = DEFAULT_HEIGHT_BANDS,
    site_conditions: Sequence[str] = (),
    mobilizations: int = 1,
) -> dict[str, Any]:
    """Derive per-entity install heights and required access-equipment tiers.

    Parameters
    ----------
    model:
        Canonical ``BuildingModel`` (read-only).
    height_bands:
        Ordered sequence of editable height-tier definitions. Each mapping has
        ``band_id``, ``equipment``, and strictly increasing ``max_height_m``
        (with ``None`` on the final catch-all tier).
    site_conditions:
        Optional sequence of site/access condition flags from
        :data:`ALLOWED_SITE_CONDITIONS`.
    mobilizations:
        Positive integer count of planned job mobilizations/phases (default 1).
    """
    if not isinstance(model, BuildingModel):
        raise ContractError("analyze_install_heights requires a BuildingModel")
    bands = _validate_height_bands(height_bands)
    if isinstance(site_conditions, (str, bytes)) or not isinstance(site_conditions, Sequence):
        raise ContractError("site_conditions must be a sequence of condition names")
    normalized_conditions: list[str] = []
    for cond in site_conditions:
        if not isinstance(cond, str) or cond not in ALLOWED_SITE_CONDITIONS:
            raise ContractError(
                f"unsupported site condition {cond!r}; expected one of {sorted(ALLOWED_SITE_CONDITIONS)}"
            )
        if cond not in normalized_conditions:
            normalized_conditions.append(cond)
    normalized_conditions.sort()

    if isinstance(mobilizations, bool) or not isinstance(mobilizations, int) or mobilizations < 1:
        raise ContractError("mobilizations must be a positive integer")

    level_elevations = {level.id: float(level.elevation_m) for level in model.levels}

    entity_rows: list[dict[str, Any]] = []
    band_buckets: dict[str, dict[str, Any]] = {
        b["band_id"]: {
            "band_id": b["band_id"],
            "equipment": b["equipment"],
            "max_height_m": b["max_height_m"],
            "entity_count": 0,
            "route_length_m": 0.0,
            "min_height_m": None,
            "max_observed_height_m": None,
            "entity_ids": [],
        }
        for b in bands
    }

    def _record(
        *,
        entity_id: str,
        entity_kind: str,
        level_id: str | None,
        min_z: float,
        max_z: float,
        route_length_m: float = 0.0,
    ) -> None:
        base_elev = level_elevations.get(level_id, 0.0) if level_id else 0.0
        min_h = max(0.0, min_z - base_elev)
        max_h = max(0.0, max_z - base_elev)
        band = _classify_band(max_h, bands)
        entity_rows.append({
            "entity_id": entity_id,
            "entity_kind": entity_kind,
            "level_id": level_id,
            "min_height_m": round(min_h, 4),
            "max_height_m": round(max_h, 4),
            "route_length_m": round(route_length_m, 4),
            "band_id": band["band_id"],
            "equipment": band["equipment"],
        })
        bucket = band_buckets[band["band_id"]]
        bucket["entity_count"] += 1
        bucket["route_length_m"] += route_length_m
        bucket["entity_ids"].append(entity_id)
        if bucket["min_height_m"] is None or min_h < bucket["min_height_m"]:
            bucket["min_height_m"] = min_h
        if bucket["max_observed_height_m"] is None or max_h > bucket["max_observed_height_m"]:
            bucket["max_observed_height_m"] = max_h

    for dev in model.electrical_devices:
        z = float(dev.pose.position.z)
        _record(
            entity_id=dev.id,
            entity_kind="electrical_device",
            level_id=getattr(dev, "level_id", None),
            min_z=z,
            max_z=z,
        )
    for eq in model.electrical_equipment:
        z = float(eq.pose.position.z)
        _record(
            entity_id=eq.id,
            entity_kind="electrical_equipment",
            level_id=getattr(eq, "level_id", None),
            min_z=z,
            max_z=z,
        )
    for box in model.electrical_boxes:
        z = float(box.pose.position.z)
        _record(
            entity_id=box.id,
            entity_kind="electrical_box",
            level_id=getattr(box, "level_id", None),
            min_z=z,
            max_z=z,
        )
    for route in model.routes:
        pts = getattr(getattr(route, "centerline", None), "points", None)
        if pts:
            zs = [float(p.z) for p in pts]
            _record(
                entity_id=route.id,
                entity_kind="route",
                level_id=getattr(route, "level_id", None),
                min_z=min(zs),
                max_z=max(zs),
                route_length_m=_polyline_length(pts),
            )

    entity_rows.sort(key=lambda r: r["entity_id"])
    summary_bands: list[dict[str, Any]] = []
    required_equipment: list[dict[str, Any]] = []
    for b in bands:
        bucket = band_buckets[b["band_id"]]
        bucket["entity_ids"].sort()
        bucket["route_length_m"] = round(bucket["route_length_m"], 4)
        if bucket["min_height_m"] is not None:
            bucket["min_height_m"] = round(bucket["min_height_m"], 4)
        if bucket["max_observed_height_m"] is not None:
            bucket["max_observed_height_m"] = round(bucket["max_observed_height_m"], 4)
        summary_bands.append(bucket)
        if bucket["entity_count"] > 0 and bucket["equipment"] != "none":
            required_equipment.append({
                "equipment": bucket["equipment"],
                "band_id": bucket["band_id"],
                "entity_count": bucket["entity_count"],
                "route_length_m": bucket["route_length_m"],
                "max_observed_height_m": bucket["max_observed_height_m"],
            })

    return {
        "version": ELEVATION_ACCESS_VERSION,
        "model_id": model.model_id,
        "model_sha256": _model_sha256(model),
        "mobilizations": mobilizations,
        "site_conditions": normalized_conditions,
        "bands": summary_bands,
        "required_equipment": required_equipment,
        "entities": entity_rows,
    }
