"""Demo, relocation, and tie-in scope report derived from BuildingModel."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from oabm.model import BuildingModel, Entity, Polyline3D
from oabm.qa.takeoff_comparison import SCOPE_STATUSES

DEMO_TIEIN_VERSION = "1.0.0"
_EXISTING = SCOPE_STATUSES[2]

_STATUS_ALIASES: dict[str, str] = {
    "new": "new",
    "(n)": "new",
    "n": "new",
    "existing": _EXISTING,
    _EXISTING: _EXISTING,
    "remain": _EXISTING,
    "e": _EXISTING,
    "(e)": _EXISTING,
    "removed": "removed",
    "remove": "removed",
    "demo": "removed",
    "demolish": "removed",
    "demolished": "removed",
    "d": "removed",
    "(d)": "removed",
    "relocated": "relocated",
    "relocate": "relocated",
    "r": "relocated",
    "(r)": "relocated",
    "unresolved": "unresolved",
}


def _polyline_length_m(line: Polyline3D) -> float:
    pts = line.points
    total = 0.0
    for a, b in zip(pts, pts[1:]):
        total += math.dist((a.x, a.y, a.z), (b.x, b.y, b.z))
    return round(total, 4)


def normalize_scope_status(entity: Entity, *, default_when_silent: str = "new") -> str:
    """Classify an entity's (E)/(N)/(D)/(R) scope status; default silent items to new."""
    if default_when_silent not in SCOPE_STATUSES:
        raise ValueError(f"Unsupported default scope status: {default_when_silent!r}")
    attrs = entity.attributes or {}
    for key in ("scope_status", "work_status", "condition", "plan_tag", "status"):
        val = attrs.get(key)
        if isinstance(val, str):
            mapped = _STATUS_ALIASES.get(val.strip().lower())
            if mapped:
                return mapped
    name = (entity.name or "").strip().lower()
    for marker, mapped in (
        ("(d)", "removed"),
        ("(e)", _EXISTING),
        ("(r)", "relocated"),
        ("(n)", "new"),
    ):
        if marker in name:
            return mapped
    return default_when_silent


@dataclass(frozen=True)
class DemoScopeItem:
    entity_kind: str
    entity_id: str
    name: str
    scope_status: str
    level_id: str | None
    space_id: str | None
    requires_safe_off: bool
    disposal_required: bool
    length_m: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_kind": self.entity_kind,
            "entity_id": self.entity_id,
            "name": self.name,
            "scope_status": self.scope_status,
            "level_id": self.level_id,
            "space_id": self.space_id,
            "requires_safe_off": self.requires_safe_off,
            "disposal_required": self.disposal_required,
            "length_m": self.length_m,
        }


@dataclass(frozen=True)
class TieInItem:
    tie_in_kind: str
    new_entity_id: str
    new_entity_name: str
    new_scope_status: str
    existing_entity_id: str
    existing_entity_name: str
    port_id: str
    voltage_v: float | None
    constraints: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tie_in_kind": self.tie_in_kind,
            "new_entity_id": self.new_entity_id,
            "new_entity_name": self.new_entity_name,
            "new_scope_status": self.new_scope_status,
            "existing_entity_id": self.existing_entity_id,
            "existing_entity_name": self.existing_entity_name,
            "port_id": self.port_id,
            "voltage_v": self.voltage_v,
            "constraints": list(self.constraints),
        }


@dataclass(frozen=True)
class DemoTieInSummary:
    version: str
    model_id: str
    default_when_silent: str
    status_counts: dict[str, int]
    demo_items: tuple[DemoScopeItem, ...]
    tie_ins: tuple[TieInItem, ...]
    demo_raceway_length_m: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "model_id": self.model_id,
            "default_when_silent": self.default_when_silent,
            "status_counts": dict(self.status_counts),
            "demo_items": [item.to_dict() for item in self.demo_items],
            "tie_ins": [item.to_dict() for item in self.tie_ins],
            "demo_raceway_length_m": self.demo_raceway_length_m,
        }


def derive_demo_tiein_summary(
    model: BuildingModel,
    *,
    default_when_silent: str = "new",
) -> DemoTieInSummary:
    """Build existing/new/demo/relocated scope counts, demo list, and tie-in list."""
    counts: dict[str, int] = {status: 0 for status in SCOPE_STATUSES}
    entity_status: dict[str, str] = {}
    entity_name: dict[str, str] = {}
    demo_items: list[DemoScopeItem] = []
    demo_raceway_m = 0.0

    for eq in model.electrical_equipment:
        st = normalize_scope_status(eq, default_when_silent=default_when_silent)
        counts[st] += 1
        entity_status[eq.id] = st
        entity_name[eq.id] = eq.name or eq.id
        if st in ("removed", "relocated"):
            demo_items.append(
                DemoScopeItem(
                    entity_kind="electrical_equipment",
                    entity_id=eq.id,
                    name=eq.name or eq.id,
                    scope_status=st,
                    level_id=eq.level_id,
                    space_id=eq.space_id,
                    requires_safe_off=True,
                    disposal_required=(st == "removed"),
                )
            )

    for dev in model.electrical_devices:
        st = normalize_scope_status(dev, default_when_silent=default_when_silent)
        counts[st] += 1
        entity_status[dev.id] = st
        entity_name[dev.id] = dev.name or dev.id
        if st in ("removed", "relocated"):
            demo_items.append(
                DemoScopeItem(
                    entity_kind="electrical_device",
                    entity_id=dev.id,
                    name=dev.name or dev.id,
                    scope_status=st,
                    level_id=dev.level_id,
                    space_id=dev.space_id,
                    requires_safe_off=True,
                    disposal_required=(st == "removed"),
                )
            )

    for route in model.routes:
        st = normalize_scope_status(route, default_when_silent=default_when_silent)
        counts[st] += 1
        entity_status[route.id] = st
        entity_name[route.id] = route.name or route.id
        if st in ("removed", "relocated"):
            length_m = _polyline_length_m(route.centerline)
            demo_raceway_m += length_m
            demo_items.append(
                DemoScopeItem(
                    entity_kind="route",
                    entity_id=route.id,
                    name=route.name or route.id,
                    scope_status=st,
                    level_id=None,
                    space_id=None,
                    requires_safe_off=True,
                    disposal_required=(st == "removed"),
                    length_m=length_m,
                )
            )

    for circuit in model.circuits:
        st = normalize_scope_status(circuit, default_when_silent=default_when_silent)
        counts[st] += 1
        entity_status[circuit.id] = st
        entity_name[circuit.id] = circuit.name or circuit.id

    ports_by_id = {p.id: p for p in model.ports}
    tie_ins: list[TieInItem] = []

    def _constraints_for(owner_id: str, attrs: dict[str, Any] | None) -> tuple[str, ...]:
        notes: list[str] = ["verify_existing_capacity_and_shutdown_window"]
        if attrs:
            raw = attrs.get("tie_in_constraints")
            if isinstance(raw, (list, tuple)):
                notes.extend(str(x) for x in raw if x)
            elif isinstance(raw, str) and raw.strip():
                notes.append(raw.strip())
        return tuple(notes)

    for circuit in model.circuits:
        c_status = entity_status[circuit.id]
        if c_status not in ("new", "relocated"):
            continue
        for pid in (circuit.source_port_id, *circuit.load_port_ids):
            port = ports_by_id.get(pid)
            if port and entity_status.get(port.owner_id) == _EXISTING:
                tie_ins.append(
                    TieInItem(
                        tie_in_kind="circuit_to_existing",
                        new_entity_id=circuit.id,
                        new_entity_name=circuit.name or circuit.id,
                        new_scope_status=c_status,
                        existing_entity_id=port.owner_id,
                        existing_entity_name=entity_name.get(port.owner_id, port.owner_id),
                        port_id=pid,
                        voltage_v=circuit.voltage_v,
                        constraints=_constraints_for(port.owner_id, circuit.attributes),
                    )
                )

    for route in model.routes:
        r_status = entity_status[route.id]
        if r_status not in ("new", "relocated"):
            continue
        for pid in (route.start_port_id, route.end_port_id):
            port = ports_by_id.get(pid)
            if port and entity_status.get(port.owner_id) == _EXISTING:
                tie_ins.append(
                    TieInItem(
                        tie_in_kind="route_to_existing",
                        new_entity_id=route.id,
                        new_entity_name=route.name or route.id,
                        new_scope_status=r_status,
                        existing_entity_id=port.owner_id,
                        existing_entity_name=entity_name.get(port.owner_id, port.owner_id),
                        port_id=pid,
                        voltage_v=None,
                        constraints=_constraints_for(port.owner_id, route.attributes),
                    )
                )

    return DemoTieInSummary(
        version=DEMO_TIEIN_VERSION,
        model_id=model.model_id,
        default_when_silent=default_when_silent,
        status_counts=counts,
        demo_items=tuple(demo_items),
        tie_ins=tuple(tie_ins),
        demo_raceway_length_m=round(demo_raceway_m, 4),
    )
