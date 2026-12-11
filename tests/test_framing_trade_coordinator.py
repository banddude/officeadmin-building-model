"""Tests for structural framing & drawn-only trade coordination (#240)."""
from oabm.model import BuildingModel, ElectricalEquipment, Point3, Polyline3D, Port, Pose, Route, Vector3
from oabm.routing.framing_trade_coordinator import coordinate_framing_and_drawn_trades
from oabm.routing.trade_clash import Aabb3, TradeObstacle


def test_framing_and_drawn_only_trade_coordination():
    p1 = Port(id="p-1", owner_id="pnl-1", domain="electrical", role="source", direction=Vector3(x=1.0, y=0.0, z=0.0), pose=Pose(position=Point3(x=0.0, y=0.0, z=2.5)))
    p2 = Port(id="p-2", owner_id="pnl-1", domain="electrical", role="load", direction=Vector3(x=-1.0, y=0.0, z=0.0), pose=Pose(position=Point3(x=3.0, y=0.0, z=2.5)))
    model = BuildingModel(
        model_id="frame-demo",
        electrical_equipment=(
            ElectricalEquipment(
                id="pnl-1",
                name="Panel 1",
                equipment_type="panelboard",
                pose=Pose(position=Point3(x=1.0, y=0.0, z=1.5)),
            ),
        ),
        ports=(p1, p2),
        routes=(
            Route(
                id="rt-1",
                route_type="emt",
                start_port_id="p-1",
                end_port_id="p-2",
                centerline=Polyline3D(points=(Point3(x=0.0, y=0.0, z=2.5), Point3(x=3.0, y=0.0, z=2.5))),
            ),
        ),
    )
    clean = coordinate_framing_and_drawn_trades(model)
    assert clean.drawn_obstacle_count == 0
    assert clean.trade_clashes == ()
    assert clean.to_dict()["invented_other_trades"] is False

    pipe = TradeObstacle(
        obstacle_id="plumb-1",
        trade="plumbing",
        label="2in CW Main",
        bbox=Aabb3(0.8, -0.05, 2.2, 1.2, 0.05, 2.3),
    )
    checked = coordinate_framing_and_drawn_trades(model, drawn_obstacles=[pipe])
    assert checked.drawn_obstacle_count == 1
    assert len(checked.trade_clashes) >= 1
    assert "# Structural Framing & Drawn-Trade Coordination" in checked.to_markdown()
