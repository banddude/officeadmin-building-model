"""Model-derived Title 24 LPD lighting check report."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from oabm.model import BuildingModel, ElectricalDevice, Space

TITLE24_LIGHTING_VERSION = "1.0.0"

SQFT_PER_SQM = 10.763910416709722

LUMINAIRE_DEVICE_TYPES: frozenset[str] = frozenset({
    "luminaire",
    "light_fixture",
    "light",
    "lighting_fixture",
    "sconce",
    "troffer",
    "downlight",
    "exit_sign",
    "emergency_light",
    "pendant",
    "linear_light",
    "wall_pack",
    "floodlight",
    "strip_light",
    "high_bay",
})

# Default Title 24 area-category LPD caps (W/ft^2).
# Callers can override any or all categories for specific code cycles or job rules.
DEFAULT_T24_LPD_W_PER_SQFT: dict[str, float] = {
    "office": 0.65,
    "retail": 0.95,
    "corridor": 0.40,
    "restroom": 0.65,
    "storage": 0.45,
    "mechanical": 0.45,
    "electrical": 0.45,
    "lobby": 0.85,
    "conference": 0.90,
    "kitchen": 0.95,
    "dining": 0.45,
    "warehouse": 0.45,
    "parking_garage": 0.13,
    "classroom": 0.70,
    "default": 0.60,
}

_REMOVED_MARKERS = frozenset({"removed", "demo", "demolish", "demolished", "(d)"})


def _polygon_area_m2(space: Space) -> float:
    verts = space.footprint.points
    n = len(verts)
    if n < 3:
        return 0.0
    total = 0.0
    for i in range(n):
        x1, y1 = verts[i].x, verts[i].y
        x2, y2 = verts[(i + 1) % n].x, verts[(i + 1) % n].y
        total += (x1 * y2) - (x2 * y1)
    return abs(total) * 0.5


def _is_luminaire(device: ElectricalDevice) -> bool:
    if device.device_type.strip().lower() in LUMINAIRE_DEVICE_TYPES:
        return True
    if device.system and device.system.strip().lower() == "lighting":
        return True
    attrs = device.attributes or {}
    return bool(attrs.get("is_luminaire"))


def _is_removed(device: ElectricalDevice) -> bool:
    attrs = device.attributes or {}
    for key in ("scope_status", "work_status", "status", "condition"):
        val = attrs.get(key)
        if isinstance(val, str) and val.strip().lower() in _REMOVED_MARKERS:
            return True
    if device.name and "(d)" in device.name.lower():
        return True
    return False


def _extract_wattage_w(device: ElectricalDevice) -> float | None:
    attrs = device.attributes or {}
    for key in ("wattage_w", "watts", "connected_watts", "input_watts", "load_va"):
        val = attrs.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return float(val)
    return None


def _fixture_mark(device: ElectricalDevice) -> str:
    attrs = device.attributes or {}
    for key in ("fixture_type", "fixture_mark", "type_mark", "tag"):
        val = attrs.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return device.device_type


@dataclass(frozen=True)
class SpaceLightingCompliance:
    space_id: str
    space_name: str
    usage: str
    area_m2: float
    area_sqft: float
    fixture_count: int
    connected_watts: float
    allowed_lpd_w_per_sqft: float
    allowed_watts: float
    actual_lpd_w_per_sqft: float
    margin_watts: float
    status: str
    missing_wattage_device_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "space_id": self.space_id,
            "space_name": self.space_name,
            "usage": self.usage,
            "area_m2": self.area_m2,
            "area_sqft": self.area_sqft,
            "fixture_count": self.fixture_count,
            "connected_watts": self.connected_watts,
            "allowed_lpd_w_per_sqft": self.allowed_lpd_w_per_sqft,
            "allowed_watts": self.allowed_watts,
            "actual_lpd_w_per_sqft": self.actual_lpd_w_per_sqft,
            "margin_watts": self.margin_watts,
            "status": self.status,
            "missing_wattage_device_ids": list(self.missing_wattage_device_ids),
        }


@dataclass(frozen=True)
class Title24LightingReport:
    version: str
    model_id: str
    spaces: tuple[SpaceLightingCompliance, ...]
    unassigned_luminaire_ids: tuple[str, ...]
    missing_wattage_device_ids: tuple[str, ...]
    excluded_demo_luminaire_ids: tuple[str, ...]
    fixture_schedule_counts: dict[str, int]
    total_area_sqft: float
    total_connected_watts: float
    total_allowed_watts: float
    building_actual_lpd_w_per_sqft: float
    building_margin_watts: float
    overall_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "model_id": self.model_id,
            "spaces": [s.to_dict() for s in self.spaces],
            "unassigned_luminaire_ids": list(self.unassigned_luminaire_ids),
            "missing_wattage_device_ids": list(self.missing_wattage_device_ids),
            "excluded_demo_luminaire_ids": list(self.excluded_demo_luminaire_ids),
            "fixture_schedule_counts": dict(self.fixture_schedule_counts),
            "total_area_sqft": self.total_area_sqft,
            "total_connected_watts": self.total_connected_watts,
            "total_allowed_watts": self.total_allowed_watts,
            "building_actual_lpd_w_per_sqft": self.building_actual_lpd_w_per_sqft,
            "building_margin_watts": self.building_margin_watts,
            "overall_status": self.overall_status,
        }


def derive_title24_lighting_report(
    model: BuildingModel,
    *,
    lpd_allowances_w_per_sqft: Mapping[str, float] | None = None,
) -> Title24LightingReport:
    """Compute Title 24 interior LPD compliance per space and building-wide."""
    allowances = dict(DEFAULT_T24_LPD_W_PER_SQFT)
    if lpd_allowances_w_per_sqft:
        for k, v in lpd_allowances_w_per_sqft.items():
            allowances[k.strip().lower()] = float(v)

    space_ids = {s.id for s in model.spaces}
    by_space: dict[str, list[ElectricalDevice]] = {s.id: [] for s in model.spaces}
    unassigned: list[str] = []
    excluded_demo: list[str] = []
    all_missing: list[str] = []
    fixture_counts: dict[str, int] = {}

    for dev in model.electrical_devices:
        if not _is_luminaire(dev):
            continue
        if _is_removed(dev):
            excluded_demo.append(dev.id)
            continue
        mark = _fixture_mark(dev)
        fixture_counts[mark] = fixture_counts.get(mark, 0) + 1
        if dev.space_id and dev.space_id in space_ids:
            by_space[dev.space_id].append(dev)
        else:
            unassigned.append(dev.id)
            if _extract_wattage_w(dev) is None:
                all_missing.append(dev.id)

    space_rows: list[SpaceLightingCompliance] = []
    total_area_sqft = 0.0
    total_connected_w = 0.0
    total_allowed_w = 0.0

    for space in sorted(model.spaces, key=lambda s: s.id):
        area_m2 = round(_polygon_area_m2(space), 4)
        area_sqft = round(area_m2 * SQFT_PER_SQM, 2)
        usage_key = (space.usage or "default").strip().lower()
        allowed_lpd = allowances.get(usage_key, allowances["default"])
        allowed_w = round(area_sqft * allowed_lpd, 2)

        devs = by_space[space.id]
        connected_w = 0.0
        missing_ids: list[str] = []
        for dev in devs:
            w = _extract_wattage_w(dev)
            if w is None:
                missing_ids.append(dev.id)
                all_missing.append(dev.id)
            else:
                connected_w += w
        connected_w = round(connected_w, 2)
        actual_lpd = round(connected_w / area_sqft, 4) if area_sqft > 0 else 0.0
        margin_w = round(allowed_w - connected_w, 2)

        if not devs:
            status = "no_lighting"
        elif missing_ids:
            status = "incomplete"
        elif connected_w <= allowed_w:
            status = "pass"
        else:
            status = "fail"

        total_area_sqft += area_sqft
        total_connected_w += connected_w
        total_allowed_w += allowed_w

        space_rows.append(
            SpaceLightingCompliance(
                space_id=space.id,
                space_name=space.name or space.id,
                usage=usage_key,
                area_m2=area_m2,
                area_sqft=area_sqft,
                fixture_count=len(devs),
                connected_watts=connected_w,
                allowed_lpd_w_per_sqft=allowed_lpd,
                allowed_watts=allowed_w,
                actual_lpd_w_per_sqft=actual_lpd,
                margin_watts=margin_w,
                status=status,
                missing_wattage_device_ids=tuple(sorted(missing_ids)),
            )
        )

    total_area_sqft = round(total_area_sqft, 2)
    total_connected_w = round(total_connected_w, 2)
    total_allowed_w = round(total_allowed_w, 2)
    building_lpd = round(total_connected_w / total_area_sqft, 4) if total_area_sqft > 0 else 0.0
    building_margin = round(total_allowed_w - total_connected_w, 2)

    if all_missing or unassigned:
        overall = "incomplete"
    elif total_connected_w <= total_allowed_w and all(s.status != "fail" for s in space_rows):
        overall = "pass"
    else:
        overall = "fail"

    return Title24LightingReport(
        version=TITLE24_LIGHTING_VERSION,
        model_id=model.model_id,
        spaces=tuple(space_rows),
        unassigned_luminaire_ids=tuple(sorted(unassigned)),
        missing_wattage_device_ids=tuple(sorted(all_missing)),
        excluded_demo_luminaire_ids=tuple(sorted(excluded_demo)),
        fixture_schedule_counts=dict(sorted(fixture_counts.items())),
        total_area_sqft=total_area_sqft,
        total_connected_watts=total_connected_w,
        total_allowed_watts=total_allowed_w,
        building_actual_lpd_w_per_sqft=building_lpd,
        building_margin_watts=building_margin,
        overall_status=overall,
    )
