"""Apply field as-built deltas back into a BuildingModel with provenance and changelog."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Sequence

from oabm.model import (
    BuildingModel,
    Point3,
    Polyline3D,
    Pose,
    Provenance,
)

ASBUILT_DELTAS_VERSION = "1.0.0"

ALLOWED_DELTA_KINDS: frozenset[str] = frozenset({
    "move_device",
    "move_equipment",
    "reroute",
    "change_route_type",
    "update_attribute",
})


@dataclass(frozen=True)
class FieldDelta:
    delta_id: str
    kind: str
    target_id: str
    source_ref: str
    note: str = ""
    new_position: Point3 | None = None
    new_centerline: Polyline3D | None = None
    new_route_type: str | None = None
    attribute_key: str | None = None
    attribute_value: Any = None
    evidence_kind: str = "field_note"

    def __post_init__(self) -> None:
        if self.kind not in ALLOWED_DELTA_KINDS:
            raise ValueError(f"Unsupported field delta kind: {self.kind!r}")


@dataclass(frozen=True)
class AppliedDeltaRecord:
    delta_id: str
    kind: str
    target_id: str
    source_ref: str
    summary: str
    before: Any
    after: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "delta_id": self.delta_id,
            "kind": self.kind,
            "target_id": self.target_id,
            "source_ref": self.source_ref,
            "summary": self.summary,
            "before": self.before,
            "after": self.after,
        }


@dataclass(frozen=True)
class AsBuiltApplyResult:
    version: str
    base_model_id: str
    asbuilt_model: BuildingModel
    applied: tuple[AppliedDeltaRecord, ...]
    unmatched_delta_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "base_model_id": self.base_model_id,
            "asbuilt_model_id": self.asbuilt_model.model_id,
            "applied": [r.to_dict() for r in self.applied],
            "unmatched_delta_ids": list(self.unmatched_delta_ids),
        }


def _pt_dict(p: Point3) -> dict[str, float]:
    return {"x": p.x, "y": p.y, "z": p.z}


def _make_prov(delta: FieldDelta) -> Provenance:
    return Provenance(
        source_kind="manual",
        source_id=delta.source_ref,
        source_element_id=delta.delta_id,
        method=f"asbuilt:{delta.evidence_kind}",
        derivation="observed",
    )


def apply_asbuilt_deltas(
    model: BuildingModel,
    deltas: Sequence[FieldDelta],
    *,
    asbuilt_model_id: str | None = None,
) -> AsBuiltApplyResult:
    """Return a new validated BuildingModel with field deltas applied and logged."""
    devices = list(model.electrical_devices)
    equipment = list(model.electrical_equipment)
    routes = list(model.routes)
    ports = list(model.ports)

    dev_idx = {d.id: i for i, d in enumerate(devices)}
    eq_idx = {e.id: i for i, e in enumerate(equipment)}
    rt_idx = {r.id: i for i, r in enumerate(routes)}
    ports_by_id = {p.id: i for i, p in enumerate(ports)}

    applied: list[AppliedDeltaRecord] = []
    unmatched: list[str] = []

    for delta in deltas:
        prov = _make_prov(delta)
        if delta.kind == "move_device" and delta.target_id in dev_idx:
            if delta.new_position is None:
                raise ValueError(f"{delta.delta_id}: move_device requires new_position")
            i = dev_idx[delta.target_id]
            old = devices[i]
            new_pose = replace(old.pose, position=delta.new_position)
            devices[i] = replace(old, pose=new_pose, provenance=(*old.provenance, prov))
            # Keep any owned ports aligned if they sat at the old device position
            for pi, port in enumerate(ports):
                if port.owner_id == old.id and port.pose.position == old.pose.position:
                    ports[pi] = replace(port, pose=replace(port.pose, position=delta.new_position))
            applied.append(
                AppliedDeltaRecord(
                    delta_id=delta.delta_id,
                    kind=delta.kind,
                    target_id=delta.target_id,
                    source_ref=delta.source_ref,
                    summary=f"Moved device {old.id}",
                    before=_pt_dict(old.pose.position),
                    after=_pt_dict(delta.new_position),
                )
            )
        elif delta.kind == "move_equipment" and delta.target_id in eq_idx:
            if delta.new_position is None:
                raise ValueError(f"{delta.delta_id}: move_equipment requires new_position")
            i = eq_idx[delta.target_id]
            old = equipment[i]
            new_pose = replace(old.pose, position=delta.new_position)
            equipment[i] = replace(old, pose=new_pose, provenance=(*old.provenance, prov))
            for pi, port in enumerate(ports):
                if port.owner_id == old.id and port.pose.position == old.pose.position:
                    ports[pi] = replace(port, pose=replace(port.pose, position=delta.new_position))
            applied.append(
                AppliedDeltaRecord(
                    delta_id=delta.delta_id,
                    kind=delta.kind,
                    target_id=delta.target_id,
                    source_ref=delta.source_ref,
                    summary=f"Moved equipment {old.id}",
                    before=_pt_dict(old.pose.position),
                    after=_pt_dict(delta.new_position),
                )
            )
        elif delta.kind == "reroute" and delta.target_id in rt_idx:
            if delta.new_centerline is None:
                raise ValueError(f"{delta.delta_id}: reroute requires new_centerline")
            i = rt_idx[delta.target_id]
            old = routes[i]
            routes[i] = replace(old, centerline=delta.new_centerline, provenance=(*old.provenance, prov))
            applied.append(
                AppliedDeltaRecord(
                    delta_id=delta.delta_id,
                    kind=delta.kind,
                    target_id=delta.target_id,
                    source_ref=delta.source_ref,
                    summary=f"Rerouted {old.id}",
                    before=[_pt_dict(p) for p in old.centerline.points],
                    after=[_pt_dict(p) for p in delta.new_centerline.points],
                )
            )
        elif delta.kind == "change_route_type" and delta.target_id in rt_idx:
            if not delta.new_route_type:
                raise ValueError(f"{delta.delta_id}: change_route_type requires new_route_type")
            i = rt_idx[delta.target_id]
            old = routes[i]
            routes[i] = replace(old, route_type=delta.new_route_type, provenance=(*old.provenance, prov))
            applied.append(
                AppliedDeltaRecord(
                    delta_id=delta.delta_id,
                    kind=delta.kind,
                    target_id=delta.target_id,
                    source_ref=delta.source_ref,
                    summary=f"Changed route {old.id} type from {old.route_type} to {delta.new_route_type}",
                    before=old.route_type,
                    after=delta.new_route_type,
                )
            )
        elif delta.kind == "update_attribute":
            if not delta.attribute_key:
                raise ValueError(f"{delta.delta_id}: update_attribute requires attribute_key")
            found = False
            for coll, idx_map in ((devices, dev_idx), (equipment, eq_idx), (routes, rt_idx)):
                if delta.target_id in idx_map:
                    i = idx_map[delta.target_id]
                    old = coll[i]
                    new_attrs = dict(old.attributes or {})
                    before_val = new_attrs.get(delta.attribute_key)
                    new_attrs[delta.attribute_key] = delta.attribute_value
                    coll[i] = replace(old, attributes=new_attrs, provenance=(*old.provenance, prov))
                    applied.append(
                        AppliedDeltaRecord(
                            delta_id=delta.delta_id,
                            kind=delta.kind,
                            target_id=delta.target_id,
                            source_ref=delta.source_ref,
                            summary=f"Updated {delta.attribute_key} on {old.id}",
                            before=before_val,
                            after=delta.attribute_value,
                        )
                    )
                    found = True
                    break
            if not found:
                unmatched.append(delta.delta_id)
        else:
            unmatched.append(delta.delta_id)

    # Ensure ports_by_id referenced cleanly (suppresses unused lint)
    _ = ports_by_id
    updated = replace(
        model,
        model_id=asbuilt_model_id or f"{model.model_id}-asbuilt",
        electrical_devices=tuple(devices),
        electrical_equipment=tuple(equipment),
        routes=tuple(routes),
        ports=tuple(ports),
    )
    return AsBuiltApplyResult(
        version=ASBUILT_DELTAS_VERSION,
        base_model_id=model.model_id,
        asbuilt_model=updated,
        applied=tuple(applied),
        unmatched_delta_ids=tuple(unmatched),
    )
