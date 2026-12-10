"""Model-derived electrical single-line diagram graph and feeder summary (#233)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from oabm.model import BuildingModel, validate_model

METERS_TO_FEET = 3.280839895013123


@dataclass(frozen=True, slots=True, kw_only=True)
class SingleLineNode:
    node_id: str
    label: str
    kind: str
    voltage_v: float | None = None
    phase_count: int | None = None
    bus_amps: float | None = None
    connected_va: float = 0.0
    branch_circuit_count: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class SingleLineEdge:
    edge_id: str
    source_id: str
    target_id: str
    edge_kind: str
    ampacity_a: float | None = None
    voltage_v: float | None = None
    wire_spec: str | None = None
    conduit_spec: str | None = None
    length_ft: float | None = None
    unresolved: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class SingleLineDiagram:
    model_id: str
    nodes: tuple[SingleLineNode, ...]
    edges: tuple[SingleLineEdge, ...]
    root_node_ids: tuple[str, ...]
    orphan_equipment_ids: tuple[str, ...]

    def to_mermaid(self) -> str:
        lines = ["flowchart TD"]
        for n in self.nodes:
            safe_id = n.node_id.replace(":", "_").replace("-", "_")
            parts = [n.label]
            if n.bus_amps:
                parts.append(f"{n.bus_amps:.0f}A")
            if n.voltage_v:
                parts.append(f"{n.voltage_v:.0f}V")
            if n.connected_va > 0:
                parts.append(f"{n.connected_va:.0f}VA")
            text = " | ".join(parts)
            lines.append(f'    {safe_id}["{text}"]')
        for e in self.edges:
            s = e.source_id.replace(":", "_").replace("-", "_")
            t = e.target_id.replace(":", "_").replace("-", "_")
            lbl_parts = []
            if e.ampacity_a:
                lbl_parts.append(f"{e.ampacity_a:.0f}A")
            if e.wire_spec:
                lbl_parts.append(e.wire_spec)
            if e.length_ft:
                lbl_parts.append(f"{e.length_ft:.0f}ft")
            if e.unresolved:
                lbl_parts.append("UNRESOLVED")
            lbl = " / ".join(lbl_parts) or e.edge_kind
            lines.append(f'    {s} -->|"{lbl}"| {t}')
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "root_node_ids": list(self.root_node_ids),
            "orphan_equipment_ids": list(self.orphan_equipment_ids),
            "nodes": [
                {
                    "node_id": n.node_id,
                    "label": n.label,
                    "kind": n.kind,
                    "voltage_v": n.voltage_v,
                    "phase_count": n.phase_count,
                    "bus_amps": n.bus_amps,
                    "connected_va": round(n.connected_va, 1),
                    "branch_circuit_count": n.branch_circuit_count,
                }
                for n in self.nodes
            ],
            "edges": [
                {
                    "edge_id": e.edge_id,
                    "source_id": e.source_id,
                    "target_id": e.target_id,
                    "edge_kind": e.edge_kind,
                    "ampacity_a": e.ampacity_a,
                    "voltage_v": e.voltage_v,
                    "wire_spec": e.wire_spec,
                    "conduit_spec": e.conduit_spec,
                    "length_ft": round(e.length_ft, 1) if e.length_ft is not None else None,
                    "unresolved": e.unresolved,
                }
                for e in self.edges
            ],
        }


def _route_length_ft(routes_by_id: dict[str, Any], route_ids: tuple[str, ...]) -> float | None:
    if not route_ids:
        return None
    total_m = 0.0
    found = False
    for rid in route_ids:
        r = routes_by_id.get(rid)
        if r is None:
            continue
        pts = r.centerline.points
        for a, b in zip(pts, pts[1:]):
            dx, dy, dz = b.x - a.x, b.y - a.y, b.z - a.z
            total_m += (dx * dx + dy * dy + dz * dz) ** 0.5
        found = True
    return total_m * METERS_TO_FEET if found else None


def build_single_line_diagram(model: BuildingModel) -> SingleLineDiagram:
    """Build a single-line electrical distribution graph directly from BuildingModel."""
    validate_model(model)

    eq_ids = {eq.id for eq in model.electrical_equipment}
    port_owner = {p.id: p.owner_id for p in model.ports}
    routes_by_id = {r.id: r for r in model.routes}

    branch_va_by_source: dict[str, float] = {}
    branch_cnt_by_source: dict[str, int] = {}
    edges: list[SingleLineEdge] = []
    incoming: set[str] = set()
    outgoing: set[str] = set()

    for c in model.circuits:
        src = port_owner.get(c.source_port_id, c.source_port_id)
        load_va = float(c.load_va or 0.0)
        load_owners = [port_owner.get(pid, pid) for pid in c.load_port_ids]
        eq_targets = [oid for oid in load_owners if oid in eq_ids]
        if eq_targets:
            breaker = c.attributes.get("breaker_amps")
            for tid in eq_targets:
                edges.append(
                    SingleLineEdge(
                        edge_id=f"feeder:{c.id}:{tid}",
                        source_id=src,
                        target_id=tid,
                        edge_kind="feeder",
                        ampacity_a=float(breaker) if isinstance(breaker, (int, float)) else None,
                        voltage_v=float(c.voltage_v) if c.voltage_v is not None else None,
                        wire_spec=str(c.attributes["wire_spec"]) if c.attributes.get("wire_spec") else None,
                        conduit_spec=str(c.attributes["conduit_spec"]) if c.attributes.get("conduit_spec") else None,
                        length_ft=_route_length_ft(routes_by_id, c.route_ids),
                        unresolved=False,
                    )
                )
                outgoing.add(src)
                incoming.add(tid)
        else:
            branch_va_by_source[src] = branch_va_by_source.get(src, 0.0) + load_va
            branch_cnt_by_source[src] = branch_cnt_by_source.get(src, 0) + 1

    nodes_by_id: dict[str, SingleLineNode] = {}
    svc_to_eq: dict[str, str] = {}
    for sn in model.service_nodes:
        if sn.equipment_id and sn.equipment_id in eq_ids:
            svc_to_eq[sn.id] = sn.equipment_id
        else:
            nodes_by_id[sn.id] = SingleLineNode(
                node_id=sn.id,
                label=sn.name or sn.id,
                kind=sn.equipment_type,
                voltage_v=float(sn.attributes["voltage"]) if isinstance(sn.attributes.get("voltage"), (int, float)) else None,
                bus_amps=float(sn.attributes["bus_amps"]) if isinstance(sn.attributes.get("bus_amps"), (int, float)) else None,
            )

    for eq in model.electrical_equipment:
        nodes_by_id[eq.id] = SingleLineNode(
            node_id=eq.id,
            label=eq.name or eq.id,
            kind=eq.equipment_type,
            voltage_v=float(eq.attributes["voltage"]) if isinstance(eq.attributes.get("voltage"), (int, float)) else None,
            phase_count=int(eq.attributes["phases"]) if isinstance(eq.attributes.get("phases"), int) else None,
            bus_amps=float(eq.attributes["bus_amps"]) if isinstance(eq.attributes.get("bus_amps"), (int, float)) else None,
            connected_va=branch_va_by_source.get(eq.id, 0.0),
            branch_circuit_count=branch_cnt_by_source.get(eq.id, 0),
        )

    for sc in model.service_connections:
        s_id = svc_to_eq.get(sc.source_node_id, sc.source_node_id)
        t_id = svc_to_eq.get(sc.target_node_id, sc.target_node_id)
        edges.append(
            SingleLineEdge(
                edge_id=sc.id,
                source_id=s_id,
                target_id=t_id,
                edge_kind="service",
                unresolved=sc.specification_status == "unresolved",
            )
        )
        outgoing.add(s_id)
        incoming.add(t_id)

    roots = tuple(sorted(nid for nid in nodes_by_id if nid not in incoming and nid in outgoing))
    orphans = tuple(sorted(eq.id for eq in model.electrical_equipment if eq.id not in incoming and eq.id not in outgoing))

    return SingleLineDiagram(
        model_id=model.model_id,
        nodes=tuple(nodes_by_id[k] for k in sorted(nodes_by_id)),
        edges=tuple(edges),
        root_node_ids=roots,
        orphan_equipment_ids=orphans,
    )
