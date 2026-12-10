"""Multi-source model ingestion merge and provenance precedence engine.

Implements deterministic, field-level reconciliation across heterogeneous
building inputs (Revit/BIM, IFC, CAD/DWG, LiDAR/RoomPlan, PDF plans, and
field photos/notes) while preserving every source's provenance record and
emitting an explicit conflict-resolution audit log.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Sequence

from oabm.model import (
    BuildingModel,
    ElectricalDevice,
    ElectricalEquipment,
    Provenance,
)

# Higher number = higher authority when two sources disagree on the same field.
# Reflects geometric/engineering fidelity: native BIM/CAD > measured LiDAR >
# PDF vector/plan drawings > field photos/notes > inferred defaults.
DEFAULT_SOURCE_PRECEDENCE: dict[str, int] = {
    "revit": 100,
    "ifc": 95,
    "cad": 90,
    "dwg": 90,
    "dxf": 88,
    "lidar": 80,
    "roomplan": 78,
    "survey": 85,
    "pdf": 60,
    "photo": 45,
    "field_note": 40,
    "manual": 70,
    "unknown": 10,
}

# Explicit field-level overrides: e.g., field-observed LiDAR/survey wins over
# design-stage PDF for as-built pose, while Revit/IFC electrical specs win over
# LiDAR (which cannot see panel ratings).
FIELD_PRECEDENCE_OVERRIDES: dict[str, dict[str, int]] = {
    "pose": {
        "survey": 105,
        "lidar": 98,
        "roomplan": 92,
        "revit": 90,
        "ifc": 88,
        "cad": 85,
        "pdf": 60,
        "photo": 50,
    },
    "attributes": {
        "revit": 100,
        "ifc": 95,
        "cad": 90,
        "pdf": 75,
        "field_note": 70,
        "photo": 65,
        "lidar": 30,
    },
}


@dataclass(frozen=True)
class SourceLayer:
    """One ingested source model tagged with its modality and optional weight."""

    source_id: str
    source_kind: str
    model: BuildingModel
    priority_override: int | None = None
    label: str = ""


@dataclass(frozen=True)
class MergeConflict:
    """Audit record describing how a field-level disagreement was resolved."""

    entity_kind: str
    entity_id: str
    field_name: str
    winning_source_id: str
    winning_source_kind: str
    losing_source_id: str
    losing_source_kind: str
    winning_value: str
    losing_value: str
    reason: str


@dataclass(frozen=True)
class MultiSourceMergeResult:
    """Merged canonical BuildingModel plus complete conflict audit trail."""

    merged_model: BuildingModel
    conflicts: tuple[MergeConflict, ...] = ()
    source_order: tuple[str, ...] = ()
    entity_sources: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.merged_model.model_id,
            "source_order": list(self.source_order),
            "conflict_count": len(self.conflicts),
            "conflicts": [
                {
                    "entity_kind": c.entity_kind,
                    "entity_id": c.entity_id,
                    "field_name": c.field_name,
                    "winning_source_id": c.winning_source_id,
                    "winning_source_kind": c.winning_source_kind,
                    "losing_source_id": c.losing_source_id,
                    "losing_source_kind": c.losing_source_kind,
                    "winning_value": c.winning_value,
                    "losing_value": c.losing_value,
                    "reason": c.reason,
                }
                for c in self.conflicts
            ],
            "entity_sources": {k: list(v) for k, v in sorted(self.entity_sources.items())},
        }


def source_rank(
    source_kind: str,
    *,
    field_name: str | None = None,
    priority_override: int | None = None,
    precedence_table: Mapping[str, int] | None = None,
) -> int:
    """Return numeric precedence rank for a source kind (and optional field)."""
    if priority_override is not None:
        return int(priority_override)
    kind = source_kind.strip().lower()
    if field_name and field_name in FIELD_PRECEDENCE_OVERRIDES:
        override_map = FIELD_PRECEDENCE_OVERRIDES[field_name]
        if kind in override_map:
            return override_map[kind]
    table = precedence_table if precedence_table is not None else DEFAULT_SOURCE_PRECEDENCE
    return table.get(kind, DEFAULT_SOURCE_PRECEDENCE.get(kind, DEFAULT_SOURCE_PRECEDENCE["unknown"]))


def _dedupe_provenance(records: Sequence[Provenance]) -> tuple[Provenance, ...]:
    seen: set[tuple[Any, ...]] = set()
    out: list[Provenance] = []
    for rec in records:
        key = (rec.source_id, rec.derivation, rec.note, rec.fields)
        if key not in seen:
            seen.add(key)
            out.append(rec)
    return tuple(out)


def _merge_attributes(
    *,
    entity_kind: str,
    entity_id: str,
    candidates: list[tuple[SourceLayer, Mapping[str, Any]]],
    conflicts: list[MergeConflict],
    precedence_table: Mapping[str, int] | None,
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    all_keys: list[str] = sorted({k for _, attrs in candidates for k in attrs.keys()})
    for key in all_keys:
        present = [(layer, attrs[key]) for layer, attrs in candidates if key in attrs]
        present.sort(
            key=lambda item: (
                -source_rank(
                    item[0].source_kind,
                    field_name="attributes",
                    priority_override=item[0].priority_override,
                    precedence_table=precedence_table,
                ),
                item[0].source_id,
            )
        )
        winner_layer, winner_val = present[0]
        merged[key] = winner_val
        for loser_layer, loser_val in present[1:]:
            if loser_val != winner_val:
                conflicts.append(
                    MergeConflict(
                        entity_kind=entity_kind,
                        entity_id=entity_id,
                        field_name=f"attributes.{key}",
                        winning_source_id=winner_layer.source_id,
                        winning_source_kind=winner_layer.source_kind,
                        losing_source_id=loser_layer.source_id,
                        losing_source_kind=loser_layer.source_kind,
                        winning_value=repr(winner_val),
                        losing_value=repr(loser_val),
                        reason=(
                            f"{winner_layer.source_kind} outranks {loser_layer.source_kind} "
                            "for electrical/attribute metadata"
                        ),
                    )
                )
    return merged


def _merge_entity_group(
    *,
    entity_kind: str,
    entity_id: str,
    entries: list[tuple[SourceLayer, Any]],
    conflicts: list[MergeConflict],
    precedence_table: Mapping[str, int] | None,
) -> Any:
    """Merge multiple versions of the same entity (equipment or device)."""
    entries_by_default = sorted(
        entries,
        key=lambda item: (
            -source_rank(
                item[0].source_kind,
                priority_override=item[0].priority_override,
                precedence_table=precedence_table,
            ),
            item[0].source_id,
        ),
    )
    base_layer, base_entity = entries_by_default[0]

    # Resolve pose using field-specific precedence (LiDAR/survey > PDF).
    entries_by_pose = sorted(
        entries,
        key=lambda item: (
            -source_rank(
                item[0].source_kind,
                field_name="pose",
                priority_override=item[0].priority_override,
                precedence_table=precedence_table,
            ),
            item[0].source_id,
        ),
    )
    pose_winner_layer, pose_winner_entity = entries_by_pose[0]
    for loser_layer, loser_entity in entries_by_pose[1:]:
        if loser_entity.pose != pose_winner_entity.pose:
            conflicts.append(
                MergeConflict(
                    entity_kind=entity_kind,
                    entity_id=entity_id,
                    field_name="pose",
                    winning_source_id=pose_winner_layer.source_id,
                    winning_source_kind=pose_winner_layer.source_kind,
                    losing_source_id=loser_layer.source_id,
                    losing_source_kind=loser_layer.source_kind,
                    winning_value=repr(pose_winner_entity.pose.position),
                    losing_value=repr(loser_entity.pose.position),
                    reason=(
                        f"{pose_winner_layer.source_kind} outranks {loser_layer.source_kind} "
                        "for spatial pose"
                    ),
                )
            )

    # Resolve name using default precedence.
    winner_name = base_entity.name
    for loser_layer, loser_entity in entries_by_default[1:]:
        if loser_entity.name and loser_entity.name != winner_name:
            if not winner_name:
                winner_name = loser_entity.name
            else:
                conflicts.append(
                    MergeConflict(
                        entity_kind=entity_kind,
                        entity_id=entity_id,
                        field_name="name",
                        winning_source_id=base_layer.source_id,
                        winning_source_kind=base_layer.source_kind,
                        losing_source_id=loser_layer.source_id,
                        losing_source_kind=loser_layer.source_kind,
                        winning_value=repr(winner_name),
                        losing_value=repr(loser_entity.name),
                        reason=(
                            f"{base_layer.source_kind} outranks {loser_layer.source_kind} "
                            "for entity naming"
                        ),
                    )
                )

    merged_attrs = _merge_attributes(
        entity_kind=entity_kind,
        entity_id=entity_id,
        candidates=[(layer, entity.attributes) for layer, entity in entries],
        conflicts=conflicts,
        precedence_table=precedence_table,
    )

    # Union all provenance records and append layer provenance tags.
    all_prov: list[Provenance] = []
    for layer, entity in entries:
        all_prov.extend(entity.provenance)
        all_prov.append(
            Provenance(
                source_id=layer.source_id,
                derivation="observed",
                note=f"merged from {layer.source_kind}",
            )
        )

    return replace(
        base_entity,
        name=winner_name,
        pose=pose_winner_entity.pose,
        attributes=merged_attrs,
        provenance=_dedupe_provenance(all_prov),
    )


def merge_source_models(
    layers: Sequence[SourceLayer],
    *,
    model_id: str = "merged-model",
    precedence_table: Mapping[str, int] | None = None,
) -> MultiSourceMergeResult:
    """Merge multiple BuildingModel layers into one reconciled model."""
    if not layers:
        raise ValueError("at least one SourceLayer is required")

    ordered_layers = sorted(
        layers,
        key=lambda l: (
            -source_rank(
                l.source_kind,
                priority_override=l.priority_override,
                precedence_table=precedence_table,
            ),
            l.source_id,
        ),
    )
    primary = ordered_layers[0].model
    conflicts: list[MergeConflict] = []
    entity_sources: dict[str, tuple[str, ...]] = {}

    # Union levels by ID (highest-precedence layer wins on duplicate level ID).
    levels_by_id = {}
    for layer in ordered_layers:
        for lvl in layer.model.levels:
            if lvl.id not in levels_by_id:
                levels_by_id[lvl.id] = lvl

    # Group electrical equipment by ID.
    eq_groups: dict[str, list[tuple[SourceLayer, ElectricalEquipment]]] = {}
    for layer in ordered_layers:
        for eq in layer.model.electrical_equipment:
            eq_groups.setdefault(eq.id, []).append((layer, eq))

    merged_equipment: list[ElectricalEquipment] = []
    for eq_id in sorted(eq_groups.keys()):
        entries = eq_groups[eq_id]
        entity_sources[eq_id] = tuple(l.source_id for l, _ in entries)
        merged_equipment.append(
            _merge_entity_group(
                entity_kind="electrical_equipment",
                entity_id=eq_id,
                entries=entries,
                conflicts=conflicts,
                precedence_table=precedence_table,
            )
        )

    # Group electrical devices by ID.
    dev_groups: dict[str, list[tuple[SourceLayer, ElectricalDevice]]] = {}
    for layer in ordered_layers:
        for dev in layer.model.electrical_devices:
            dev_groups.setdefault(dev.id, []).append((layer, dev))

    merged_devices: list[ElectricalDevice] = []
    for dev_id in sorted(dev_groups.keys()):
        entries = dev_groups[dev_id]
        entity_sources[dev_id] = tuple(l.source_id for l, _ in entries)
        merged_devices.append(
            _merge_entity_group(
                entity_kind="electrical_device",
                entity_id=dev_id,
                entries=entries,
                conflicts=conflicts,
                precedence_table=precedence_table,
            )
        )

    model_prov: list[Provenance] = []
    for layer in ordered_layers:
        model_prov.extend(layer.model.provenance)
        model_prov.append(
            Provenance(
                source_id=layer.source_id,
                derivation="observed",
                note=f"source layer ({layer.source_kind})",
            )
        )

    merged = BuildingModel(
        model_id=model_id,
        schema_version=primary.schema_version,
        levels=tuple(levels_by_id.values()),
        electrical_equipment=tuple(merged_equipment),
        electrical_devices=tuple(merged_devices),
        provenance=_dedupe_provenance(model_prov),
    )
    return MultiSourceMergeResult(
        merged_model=merged,
        conflicts=tuple(conflicts),
        source_order=tuple(l.source_id for l in ordered_layers),
        entity_sources=entity_sources,
    )
