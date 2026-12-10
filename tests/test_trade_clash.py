from __future__ import annotations

from oabm.routing.trade_clash import (
    Aabb3,
    ElectricalBoxElement,
    TradeObstacle,
    check_other_trade_clashes,
)


def test_detects_route_duct_clash_and_panel_dedicated_space_violation():
    elements = [
        ElectricalBoxElement("eq:p1", "panelboard", "Panel LP1", Aabb3(0.0, 0.0, 1.0, 0.6, 0.25, 2.0)),
        ElectricalBoxElement("rt:1", "route_segment", "Feeder Run 1", Aabb3(2.0, 0.0, 2.5, 4.0, 0.1, 2.6)),
    ]
    obstacles = [
        # Plumbing pipe 0.5m directly above Panel LP1 footprint -> NEC 110.26(E) violation.
        TradeObstacle("plm:1", "plumbing", "2in Domestic Cold Water", Aabb3(0.1, 0.05, 2.5, 0.5, 0.15, 2.6)),
        # HVAC duct intersecting Feeder Run 1 -> hard clash.
        TradeObstacle("hvac:1", "hvac", "24x12 Supply Duct", Aabb3(2.8, -0.2, 2.4, 3.4, 0.4, 2.7)),
        # Distant sprinkler pipe -> no clash.
        TradeObstacle("fp:1", "sprinkler", "Sprinkler Branch", Aabb3(10.0, 10.0, 3.0, 11.0, 10.1, 3.1)),
    ]
    findings = check_other_trade_clashes(elements, obstacles)
    kinds = {(f.element_id, f.obstacle_id, f.clash_kind) for f in findings}
    assert ("eq:p1", "plm:1", "nec_110_26_e_dedicated_space") in kinds
    assert ("rt:1", "hvac:1", "hard_clash") in kinds
    assert len(findings) == 2
    assert findings[0].to_dict()["severity"] == "error"
