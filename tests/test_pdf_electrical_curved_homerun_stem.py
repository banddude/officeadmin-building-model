from __future__ import annotations

import math

from oabm.importers.pdf_electrical import (
    PdfElectricalDocument,
    PdfTextObservation,
    PdfVectorPathObservation,
    import_document,
)
from oabm.importers.pdf_electrical.importer import (
    _detect_segmented_homerun_arrowheads,
    _trace_curved_homerun_stem_ids,
)


def _segmented_arrowhead(
    prefix: str,
    page: int,
    apex_x: float,
    apex_y: float,
    dx: float = 0.0,
    dy: float = 1.0,
    length: float = 9.0,
    half_width: float = 1.8,
) -> list[PdfVectorPathObservation]:
    mag = math.hypot(dx, dy)
    ux, uy = dx / mag, dy / mag
    px, py = -uy, ux
    base_x = apex_x - ux * length
    base_y = apex_y - uy * length
    left = (base_x + px * half_width, base_y + py * half_width)
    right = (base_x - px * half_width, base_y - py * half_width)
    apex = (apex_x, apex_y)
    return [
        PdfVectorPathObservation(element_id=f"{prefix}_a1", page=page, points_pt=(apex, left), closed=False),
        PdfVectorPathObservation(element_id=f"{prefix}_a2", page=page, points_pt=(apex, right), closed=False),
        PdfVectorPathObservation(element_id=f"{prefix}_a3", page=page, points_pt=(left, right), closed=False),
    ]


def _curved_arc_segments(
    prefix: str,
    page: int,
    start_x: float,
    start_y: float,
    count: int = 12,
    seg_len: float = 1.8,
    turn_deg_per_step: float = 6.0,
    init_angle_deg: float = -90.0,
) -> tuple[list[PdfVectorPathObservation], tuple[float, float]]:
    vecs: list[PdfVectorPathObservation] = []
    cx, cy = start_x, start_y
    ang = init_angle_deg
    for i in range(count):
        rad = math.radians(ang)
        nx = cx + seg_len * math.cos(rad)
        ny = cy + seg_len * math.sin(rad)
        vecs.append(
            PdfVectorPathObservation(
                element_id=f"{prefix}_s{i}",
                page=page,
                points_pt=((cx, cy), (nx, ny)),
                closed=False,
            )
        )
        cx, cy = nx, ny
        ang += turn_deg_per_step
    return vecs, (cx, cy)


def _circle_segments(
    prefix: str,
    page: int,
    center_x: float,
    center_y: float,
    radius: float = 4.5,
    sides: int = 12,
) -> list[PdfVectorPathObservation]:
    pts = [
        (
            center_x + radius * math.cos(2.0 * math.pi * i / sides),
            center_y + radius * math.sin(2.0 * math.pi * i / sides),
        )
        for i in range(sides)
    ]
    return [
        PdfVectorPathObservation(
            element_id=f"{prefix}_c{i}",
            page=page,
            points_pt=(pts[i], pts[(i + 1) % sides]),
            closed=False,
        )
        for i in range(sides)
    ]


def test_trace_curved_homerun_stem_ids_stops_before_device_t_junction() -> None:
    arrow_vecs = _segmented_arrowhead("hr1", 1, 200.0, 200.0)
    stem_vecs, (end_x, end_y) = _curved_arc_segments("hr1", 1, 200.0, 191.0, count=10, seg_len=1.8)
    # Device circle touching the exact end of the stem via a T-junction (2 circle segments meet there)
    circle_vecs = _circle_segments("dev1", 1, end_x, end_y - 4.5, radius=4.5, sides=12)
    # Crossing conductor tick marks across middle of stem
    tick_vecs = [
        PdfVectorPathObservation(
            element_id=f"tick_{i}",
            page=1,
            points_pt=((196.0, 180.0 - i * 3.0), (206.0, 180.0 - i * 3.0)),
            closed=False,
        )
        for i in range(3)
    ]
    all_vecs = arrow_vecs + stem_vecs + circle_vecs + tick_vecs
    seg_arrows, seg_ids = _detect_segmented_homerun_arrowheads(all_vecs, excluded_ids=set())
    assert len(seg_arrows) == 1

    traced = _trace_curved_homerun_stem_ids(all_vecs, seg_arrows, excluded_ids=seg_ids)
    expected_stem_ids = {v.element_id for v in stem_vecs}
    assert traced == expected_stem_ids
    assert traced.isdisjoint({v.element_id for v in circle_vecs})
    assert traced.isdisjoint({v.element_id for v in tick_vecs})
    assert traced.isdisjoint(seg_ids)


def test_trace_curved_homerun_stem_ids_ignores_short_and_sharp_chains() -> None:
    arrow_vecs = _segmented_arrowhead("hr2", 1, 100.0, 100.0)
    # Only 2 segments before a 90-degree corner -> must not be excluded (< min_chain_segments)
    short_stem = [
        PdfVectorPathObservation(element_id="s0", page=1, points_pt=((100.0, 91.0), (100.0, 89.0)), closed=False),
        PdfVectorPathObservation(element_id="s1", page=1, points_pt=((100.0, 89.0), (100.0, 87.0)), closed=False),
        PdfVectorPathObservation(element_id="corner", page=1, points_pt=((100.0, 87.0), (104.0, 87.0)), closed=False),
        PdfVectorPathObservation(element_id="after1", page=1, points_pt=((104.0, 87.0), (108.0, 87.0)), closed=False),
        PdfVectorPathObservation(element_id="after2", page=1, points_pt=((108.0, 87.0), (112.0, 87.0)), closed=False),
    ]
    all_vecs = arrow_vecs + short_stem
    seg_arrows, seg_ids = _detect_segmented_homerun_arrowheads(all_vecs, excluded_ids=set())
    assert len(seg_arrows) == 1
    traced = _trace_curved_homerun_stem_ids(all_vecs, seg_arrows, excluded_ids=seg_ids)
    assert traced == set()


def _square_receptacle(prefix: str, page: int, cx: float, cy: float, half: float = 4.0) -> list[PdfVectorPathObservation]:
    pts = (
        (cx - half, cy - half),
        (cx + half, cy - half),
        (cx + half, cy + half),
        (cx - half, cy + half),
        (cx - half, cy - half),
    )
    return [
        PdfVectorPathObservation(
            element_id=f"{prefix}_box",
            page=page,
            points_pt=pts,
            closed=True,
        ),
        PdfVectorPathObservation(
            element_id=f"{prefix}_pin1",
            page=page,
            points_pt=((cx - 1.5, cy - half - 2.0), (cx - 1.5, cy + half + 2.0)),
            closed=False,
        ),
        PdfVectorPathObservation(
            element_id=f"{prefix}_pin2",
            page=page,
            points_pt=((cx + 1.5, cy - half - 2.0), (cx + 1.5, cy + half + 2.0)),
            closed=False,
        ),
    ]


def test_curved_homerun_stems_resolve_parallel_circuits_without_false_devices() -> None:
    # Two parallel curved homeruns (P1-1 and P1-3) feeding two duplex receptacles
    # on a synthetic power plan with an embedded legend and panel P1.
    vectors: list[PdfVectorPathObservation] = [
        *_square_receptacle("leg_rec", 1, 100.0, 470.0),
    ]
    texts: list[PdfTextObservation] = [
        PdfTextObservation(element_id="t_title", page=1, text="POWER PLAN", x_pt=780.0, y_pt=90.0, font_size_pt=14.0),
        PdfTextObservation(element_id="t_leg_hdr", page=1, text="SYMBOLS LIST", x_pt=780.0, y_pt=120.0, font_size_pt=10.0),
        PdfTextObservation(element_id="t_leg_sec", page=1, text="POWER SYMBOLS", x_pt=100.0, y_pt=500.0, font_size_pt=9.0),
        PdfTextObservation(element_id="t_leg_rec", page=1, text="DUPLEX RECEPTACLE, WALL MOUNTED", x_pt=140.0, y_pt=470.0, font_size_pt=8.0),
        PdfTextObservation(element_id="t_panel", page=1, text="PANEL P1", x_pt=80.0, y_pt=300.0, font_size_pt=10.0),
    ]

    for idx, (ax, ay, ckt_label) in enumerate(((320.0, 260.0, "P1-1"), (360.0, 260.0, "P1-3"))):
        vectors.extend(_segmented_arrowhead(f"hr{idx}", 1, ax, ay))
        stem, (ex, ey) = _curved_arc_segments(f"hr{idx}", 1, ax, ay - 9.0, count=14, seg_len=1.8, turn_deg_per_step=4.0)
        vectors.extend(stem)
        # Crossing conductor tick marks
        for ti in range(3):
            ty = ay - 16.0 - ti * 3.0
            vectors.append(
                PdfVectorPathObservation(
                    element_id=f"hr{idx}_tick_{ti}",
                    page=1,
                    points_pt=((ax - 4.0, ty), (ax + 5.0, ty)),
                    closed=False,
                )
            )
        texts.append(
            PdfTextObservation(
                element_id=f"t_ckt_{idx}",
                page=1,
                text=ckt_label,
                x_pt=ax,
                y_pt=ay + 8.0,
                font_size_pt=8.0,
            )
        )
        # Place the recognized duplex receptacle symbol at the end of the curved stem
        vectors.extend(_square_receptacle(f"dev{idx}", 1, ex, ey - 4.0))

    doc = PdfElectricalDocument(
        source_id="synthetic_curved_homerun_stems.pdf",
        page_count=1,
        texts=tuple(texts),
        vectors=tuple(vectors),
    )
    model = import_document(doc)
    unresolved = model.attributes["pdf_electrical"].get("unresolved_circuits", [])
    assert len(model.electrical_devices) == 2
    assert len(model.circuits) == 2
    assert unresolved == []
    assert sorted(c.name for c in model.circuits) == ["P1 1", "P1 3"]


def test_trace_curved_homerun_stem_ids_traces_single_multipoint_curved_polyline() -> None:
    arrow_vecs = _segmented_arrowhead("hr_mp", 1, 200.0, 200.0)
    # Single open 11-vertex smooth curved polyline touching the arrowhead base
    arc_pts: list[tuple[float, float]] = [(200.0, 191.0)]
    cx, cy = 200.0, 191.0
    angle = -math.pi / 2.0
    for _ in range(10):
        angle += math.radians(5.0)
        cx += 2.0 * math.cos(angle)
        cy += 2.0 * math.sin(angle)
        arc_pts.append((cx, cy))
    multipoint_stem = PdfVectorPathObservation(
        element_id="hr_mp_stem",
        page=1,
        points_pt=tuple(arc_pts),
        closed=False,
    )
    # Closed polygon touching arrowhead -> must not be excluded
    closed_poly = PdfVectorPathObservation(
        element_id="closed_poly",
        page=1,
        points_pt=(
            (200.0, 191.0),
            (204.0, 185.0),
            (210.0, 180.0),
            (216.0, 178.0),
            (210.0, 188.0),
            (200.0, 191.0),
        ),
        closed=True,
    )
    # Sharp 90-degree polyline touching arrowhead -> must not be excluded
    sharp_poly = PdfVectorPathObservation(
        element_id="sharp_poly",
        page=1,
        points_pt=(
            (200.0, 191.0),
            (200.0, 185.0),
            (200.0, 179.0),
            (212.0, 179.0),
            (218.0, 179.0),
        ),
        closed=False,
    )
    # Smooth curved polyline far from any arrowhead -> must not be excluded
    distant_stem = PdfVectorPathObservation(
        element_id="distant_stem",
        page=1,
        points_pt=tuple((px + 120.0, py) for px, py in arc_pts),
        closed=False,
    )
    all_vecs = arrow_vecs + [multipoint_stem, closed_poly, sharp_poly, distant_stem]
    seg_arrows, seg_ids = _detect_segmented_homerun_arrowheads(all_vecs, excluded_ids=set())
    assert len(seg_arrows) == 1

    traced = _trace_curved_homerun_stem_ids(all_vecs, seg_arrows, excluded_ids=seg_ids)
    assert traced == {"hr_mp_stem"}
