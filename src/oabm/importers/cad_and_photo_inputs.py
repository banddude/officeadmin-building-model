"""DXF block parser, field photo loader, and multi-source model combiner."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from oabm.importers.source_merge import (
    MultiSourceMergeResult,
    SourceLayer,
    merge_source_models,
)
from oabm.model import (
    BuildingModel,
    ElectricalDevice,
    ElectricalEquipment,
    Point3,
    Pose,
    Provenance,
)

UNIT_TO_METERS: dict[str, float] = {"m": 1.0, "mm": 0.001, "ft": 0.3048, "in": 0.0254}


def import_dxf_ascii(
    dxf_text: str, *, model_id: str, source_id: str, units: str = "ft"
) -> BuildingModel:
    """Parse ASCII DXF ENTITIES (INSERT/POINT) into a provenance-tagged BuildingModel."""
    scale = UNIT_TO_METERS.get(units.lower(), 0.3048)
    lines = [ln.strip() for ln in dxf_text.splitlines()]
    devices: list[ElectricalDevice] = []
    equipment: list[ElectricalEquipment] = []
    prov = (Provenance(source_id=source_id, source_kind="dxf", derivation="observed"),)

    idx = 0
    seq = 0
    while idx < len(lines) - 1:
        code, val = lines[idx], lines[idx + 1]
        if code == "0" and val in {"INSERT", "POINT"}:
            seq += 1
            layer = "0"
            block_name = val
            x = y = z = 0.0
            idx += 2
            while idx < len(lines) - 1 and lines[idx] != "0":
                c, v = lines[idx], lines[idx + 1]
                if c == "8":
                    layer = v
                elif c == "2":
                    block_name = v
                elif c == "10":
                    x = float(v) * scale
                elif c == "20":
                    y = float(v) * scale
                elif c == "30":
                    z = float(v) * scale
                idx += 2
            tag = block_name.upper()
            pose = Pose(position=Point3(x=round(x, 4), y=round(y, 4), z=round(z, 4)))
            if "PANEL" in tag or "MDP" in tag or "SWBD" in tag or "E-POWR-PNL" in layer.upper():
                equipment.append(
                    ElectricalEquipment(
                        id=f"cad-eq-{seq}", equipment_type="panelboard", name=block_name,
                        pose=pose,
                        attributes={"cad_layer": layer, "cad_block": block_name, "source_modality": "dxf"},
                        provenance=prov,
                    )
                )
            else:
                kind = "luminaire" if ("LT" in tag or "LIGHT" in tag or "E-LITE" in layer.upper()) else "receptacle"
                devices.append(
                    ElectricalDevice(
                        id=f"cad-dev-{seq}", device_type=kind, name=block_name,
                        pose=pose,
                        attributes={"cad_layer": layer, "cad_block": block_name, "source_modality": "dxf"},
                        provenance=prov,
                    )
                )
        else:
            idx += 2

    return BuildingModel(
        model_id=model_id,
        electrical_devices=tuple(devices),
        electrical_equipment=tuple(equipment),
    )


@dataclass(frozen=True)
class SitePhotoObservation:
    observation_id: str
    entity_id: str
    entity_kind: str
    category: str
    name: str
    x_m: float
    y_m: float
    z_m: float
    photo_uri: str
    captured_at: str
    notes: str = ""
    attributes: Mapping[str, Any] = ()  # type: ignore[assignment]


def import_site_photo_observations(
    observations: Sequence[SitePhotoObservation], *, model_id: str, source_id: str
) -> BuildingModel:
    devices: list[ElectricalDevice] = []
    equipment: list[ElectricalEquipment] = []
    for obs in observations:
        prov = (Provenance(source_id=source_id, source_kind="photo", derivation="observed"),)
        attrs = dict(obs.attributes) if isinstance(obs.attributes, Mapping) else {}
        attrs.update({
            "photo_uri": obs.photo_uri, "captured_at": obs.captured_at,
            "existing_condition": True, "field_notes": obs.notes,
        })
        pose = Pose(position=Point3(x=obs.x_m, y=obs.y_m, z=obs.z_m))
        if obs.entity_kind == "equipment":
            equipment.append(
                ElectricalEquipment(
                    id=obs.entity_id, equipment_type=obs.category, name=obs.name,
                    pose=pose, attributes=attrs, provenance=prov,
                )
            )
        else:
            devices.append(
                ElectricalDevice(
                    id=obs.entity_id, device_type=obs.category, name=obs.name,
                    pose=pose, attributes=attrs, provenance=prov,
                )
            )
    return BuildingModel(
        model_id=model_id,
        electrical_devices=tuple(devices),
        electrical_equipment=tuple(equipment),
    )


def ingest_project_sources(
    *,
    model_id: str,
    layers: Sequence[SourceLayer] = (),
    dxf_sources: Mapping[str, tuple[str, str]] = (),  # type: ignore[assignment]
    photo_observations: Mapping[str, Sequence[SitePhotoObservation]] = (),  # type: ignore[assignment]
) -> MultiSourceMergeResult:
    all_layers: list[SourceLayer] = list(layers)
    if isinstance(dxf_sources, Mapping):
        for src_id, (dxf_text, units) in dxf_sources.items():
            cad_model = import_dxf_ascii(dxf_text, model_id=model_id, source_id=src_id, units=units)
            all_layers.append(SourceLayer(source_id=src_id, source_kind="dxf", model=cad_model, label=f"DXF {src_id}"))
    if isinstance(photo_observations, Mapping):
        for src_id, obs_list in photo_observations.items():
            photo_model = import_site_photo_observations(obs_list, model_id=model_id, source_id=src_id)
            all_layers.append(SourceLayer(source_id=src_id, source_kind="photo", model=photo_model, label=f"Photos {src_id}"))
    return merge_source_models(all_layers, model_id=model_id)
