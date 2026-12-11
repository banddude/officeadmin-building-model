"""Deterministic binary glTF 2.0 (.glb) export of the canonical model.

The output is a derived view of the canonical model, exactly like a drawing:
it never becomes a geometry source. The file imports into Blender natively via
``File > Import > glTF 2.0`` with no add-on.

Design notes:

- Only the standard library is used. The GLB container (JSON chunk + BIN
  chunk, each 4-byte aligned) and the triangle meshes are hand-written.
- Canonical coordinates are metres, right-handed, +Z up (enforced by
  ``CoordinateSystem``). glTF 2.0 is metres, right-handed, +Y up, so points
  map as ``(x, y, z) -> (x, z, -y)`` and pose rotations are conjugated into
  the glTF frame.
- Determinism: the same model always produces byte-identical output. Nodes and
  materials are emitted in sorted order, all JSON is serialized with sorted
  keys, and no timestamps or random identifiers are written.
- Provenance is visible: geometry whose provenance derivation (or scope
  status) reads ``inferred``/``proposed`` gets a semi-transparent material so
  generated geometry cannot masquerade as observed geometry. Every node also
  carries canonical identity in its name and provenance data in ``extras``,
  which Blender shows as custom properties.
- Optional display features are opt-in, labeled rendering parameters (the
  issue #88 ruling on display choices): every option is keyword-only and
  defaults off, with all options at their defaults the output is
  byte-identical, and none of them flow back into the canonical model, IFC
  or quantities.
- Display thickness follows the same ruling: a wall whose recorded
  thickness is below ``min_display_wall_thickness_m`` is *drawn* at that
  minimum so a scanned wall is visible at building scale, while the model
  keeps what it honestly knows. The drawn value is disclosed on the wall
  node's ``extras`` next to the recorded one, and it is a statement about
  the drawing, never a measurement of the building.
"""

from __future__ import annotations

from oabm.model.site import reject_site_inventory

from oabm.model import reject_physical_routes
import hashlib
import json
import math
import struct
from pathlib import Path
from typing import Any, Iterable, Mapping, NamedTuple

from oabm.model import (
    ASSEMBLY_SCHEMA_VERSIONS,
    FITTING_SCHEMA_VERSIONS,
    AssemblyComponent,
    Box3D,
    BuildingModel,
    PanelGeometry,
    Profile2D,
    ProfileExtrusion,
    ProfileOutline2D,
    WireSweep,
    validate_model,
    is_observed,
    ElectricalDevice,
    ElectricalEquipment,
    Point3,
    Pose,
    PhysicalRoute,
    Route,
    SUPPORT_SCHEMA_VERSIONS,
    PHYSICAL_SCHEMA_VERSIONS,
    RACEWAY_SCHEMA_VERSIONS,
    Slab,
    Space,
    Wall,
)
from oabm.assembly_mesh import (assembly_component_mesh as _assembly_component_mesh,
    _pose_world_point, _index_triangle_soup, _local_box_vertices)
from oabm.model.assemblies import ASSEMBLY_GEOMETRY_TOLERANCE_M
from oabm.model.entities import WALL_CONSTRUCTION_GLAZED
from oabm.geometry_primitives import (
    _PLAN_EPSILON,
    _plan_clean_ring,
    _plan_clip_ring,
    _plan_cross,
    _plan_ear_triangles,
    _plan_is_convex,
    _plan_is_ear,
    _plan_point_on_segment,
    _plan_ring_area,
    _plan_ring_triangles,
    _plan_same_point,
    _plan_seam_subrings,
    cylinder_vertices as _cylinder_vertices,
    segment_frame as _segment_frame,
)
from oabm.assembly_geometry import (
    GeometryInputError,
    extrude_simple_section_m,
    rotate_vector_xyzw,
    straight_round_wire_m,
)

_GLB_MAGIC = 0x46546C67  # "glTF"
_GLB_VERSION = 2
_CHUNK_JSON = 0x4E4F534A  # "JSON"
_CHUNK_BIN = 0x004E4942  # "BIN\0"

_COMPONENT_FLOAT = 5126
_TARGET_ARRAY_BUFFER = 34962
_TARGET_ELEMENT_ARRAY_BUFFER = 34963

#: Sides used for the cylinder tubes along routes and for round device
#: primitives. The brief allows 8-12; 10 keeps tubes readable at 3/4" conduit.
_CYLINDER_SIDES = 10

#: Thin floor plate thickness for space footprints that have no slab of their own.
_SPACE_PLATE_THICKNESS_M = 0.02
_MAX_ASSEMBLY_PREVIEW_VERTICES = 250_000
# Assembly meshes use float32 GLB positions. Fail closed rather than silently
# collapsing or materially shifting a canonical part at large world origins.
_ASSEMBLY_POSITION_ABSOLUTE_TOLERANCE_M = 1e-6
_ASSEMBLY_POSITION_RELATIVE_TOLERANCE = 1e-5

# Base colours per geometry class, as linear-ish sRGB triples in [0, 1].
_COLOURS = {
    "outlet": (0.80, 0.15, 0.15),
    "luminaire": (0.90, 0.78, 0.20),
    "switch": (0.20, 0.35, 0.85),
    "sensor": (0.20, 0.65, 0.30),
    "panel": (0.55, 0.55, 0.55),
    "other": (0.55, 0.55, 0.55),
    # Low-voltage device work (data, TV, telephone, speakers, access control)
    # reads apart from power devices at a glance. A display colour class only:
    # it changes no geometry, and a caller-dimmed device keeps the dimmed
    # style instead.
    "low_voltage": (0.10, 0.65, 0.70),
    "wall": (0.72, 0.72, 0.70),
    # Timber/steel neutral for confirmed structural members: a display
    # colour class only, like every other class here.
    "structural_member": (0.66, 0.52, 0.38),
    "slab": (0.55, 0.55, 0.55),
    "space": (0.45, 0.50, 0.55),
    "route": (0.60, 0.60, 0.62),
    "obstacle": (0.75, 0.35, 0.18),
    # Dimension-derived fitting boxes are explicitly display envelopes, not
    # native manufacturer geometry. Their alpha is always the derived style.
    "fitting_envelope": (0.25, 0.58, 0.72),
    # Assembly parts stay material-neutral until their canonical record names
    # an explicit material. A muted blue-grey is a display class only.
    "assembly_component": (0.55, 0.60, 0.66),
    # Conductor wire colours follow the common convention: phases cycle
    # black/red/blue by order within the circuit, neutral is white/grey,
    # ground is green, and an unknown role gets a neutral purple (and keeps
    # its role in extras). These are display colours, not an electrical
    # classification.
    "wire-phase-1": (0.05, 0.05, 0.05),
    "wire-phase-2": (0.80, 0.10, 0.10),
    "wire-phase-3": (0.15, 0.25, 0.85),
    "wire-neutral": (0.85, 0.85, 0.87),
    "wire-ground": (0.10, 0.65, 0.15),
    "wire-unknown": (0.50, 0.35, 0.70),
}
_TRANSLUCENT_ALPHA = 0.35

#: Light blue-grey glass for walls whose canonical ``construction`` token reads
#: ``glazed``. Display material only: the canonical token keeps travelling in
#: ``extras``, and nothing here flows back into the model (issue #163).
_GLASS_COLOUR = (0.70, 0.82, 0.88)
_GLASS_ALPHA = 0.35
_GLASS_ROUGHNESS = 0.05

#: Name of the one shared glass material every glazed wall uses, and the
#: material key the export sorts it by.
_GLAZED_MATERIAL = "wall-glazed"

#: Darker blue for the opt-in line outline of a glazed wall, so storefronts
#: and glass offices read at whole-floor zoom. Display material only, like
#: the glass itself (issue #209).
_GLAZED_OUTLINE_COLOUR = (0.15, 0.40, 0.70)

#: Name of the one shared opaque outline material every glazed-wall outline
#: uses, and the material key the export sorts it by.
_GLAZED_OUTLINE_MATERIAL = "wall-glazed-outline"

#: The ``extras["display"]`` value on a glazed wall's outline node. The
#: node's ``extras["source"]`` names the wall it traces.
_GLAZED_OUTLINE_DISPLAY = "glazed outline"

#: Light neutral grey for the opt-in reference planes. Display colour only;
#: each plane's translucency is a caller parameter (floor and ceiling alphas),
#: disclosed per plane in its ``extras``.
_REFERENCE_PLANE_COLOUR = (0.82, 0.82, 0.80)

#: The ``extras["display"]`` value on caller-dimmed entities. It states who
#: chose the dimming: the caller, never the exporter.
_DIMMED_DISPLAY = "dimmed (caller-supplied)"

#: The ``extras["display"]`` value on caller-emphasized entities. It states
#: who chose the emphasis: the caller, never the exporter. The node's
#: ``extras["derivation"]`` is untouched, so the provenance is still
#: disclosed even though the drawing reads as full colour.
_EMPHASIZED_DISPLAY = "emphasized (caller-supplied)"

#: The ``extras["display"]`` value on a caller-supplied group parent node.
#: The exporter never decides what is an alternate, a phase, or any other
#: subset; it only draws the grouping the caller names, and says so here.
_GROUP_DISPLAY = "caller-supplied group"

#: glTF extension that marks a node (and its whole subtree) initially hidden.
#: Ratified by Khronos; optional, so it is listed in ``extensionsUsed`` and
#: never in ``extensionsRequired`` — a viewer without it still loads the file
#: and just shows the group, which the ``hidden_by_default`` extra also flags.
_NODE_VISIBILITY_EXTENSION = "KHR_node_visibility"

# Device/equipment classification mirrors the canonical tokens understood by
# the IFC adapter, so both derived views agree on what a type token means.
_OUTLET_TYPES = frozenset({
    "receptacle", "outlet", "power-outlet", "power_outlet", "receptacle_duplex",
    "receptacle_quad", "combination_outlet", "special_purpose_outlet", "evse",
    "data_outlet", "catv_outlet", "tv_outlet", "telephone_outlet", "telephone",
})
_LUMINAIRE_TYPES = frozenset({"luminaire", "light", "light-fixture", "light_fixture", "exit_sign"})
# Wireless lighting-control remotes read as the switch family; vacancy and
# daylight sensors share the occupancy sensor's small ceiling cylinder.
_SWITCH_TYPES = frozenset({"switch", "disconnect", "wireless_remote"})
_SENSOR_TYPES = frozenset({
    "occupancy_sensor", "vacancy_sensor", "daylight_sensor", "smoke_alarm",
    "smoke_co_alarm", "heat_detector", "access_control_device",
})
_PANEL_TYPES = frozenset({
    "panel", "panelboard", "distribution-board", "distribution_board",
    "switchboard", "switchgear",
})
# Colour class only: these types draw teal instead of their geometry class
# colour. ``_device_class`` stays the sole shaper of geometry, and a dimmed
# device keeps the dimmed style instead of this colour.
_LOW_VOLTAGE_TYPES = frozenset({
    "data_outlet", "catv_outlet", "telephone_outlet", "junction_box_data",
    "speaker", "access_control_device",
})
# Lighting-control devices (issue #213) keep their geometry family's own
# colour: vacancy and daylight sensors draw exactly like the occupancy
# sensor, and the wireless remote draws like a switch, so none of them join
# the low-voltage teal family. A line-voltage lighting power pack has no
# closer family here — it is not an outlet, switch plate or panel — so it
# falls through to the generic small box (``other``, a neutral grey
# 0.1 x 0.1 x 0.1 m cube). In IFC it is still a proper
# IfcSwitchingDevice/CONTACTOR; only this display class is generic.

# Fallback primitive dimensions (metres) in the entity's local frame
# (width_x, depth_y, height_z), used when the entity carries no canonical size.
_DEVICE_DEFAULTS = {
    "outlet": (0.08, 0.05, 0.12),
    "luminaire": None,  # flat disc, see _device_vertices
    "switch": (0.08, 0.03, 0.12),
    "sensor": None,  # small cylinder, see _device_vertices
    "panel": (0.5, 0.15, 0.9),
    "other": (0.1, 0.1, 0.1),
}
_LUMINAIRE_RADIUS_M = 0.1
_LUMINAIRE_HEIGHT_M = 0.02
_SENSOR_RADIUS_M = 0.05
_SENSOR_HEIGHT_M = 0.04
_DEFAULT_ROUTE_DIAMETER_M = 0.021  # 3/4"

#: Every drawn wire shares one visual diameter. It is a display constant so
#: wires stay visible inside a drawn conduit; it deliberately carries no AWG
#: size table — canonical conductor ``size`` strings travel in ``extras``.
_WIRE_DIAMETER_M = 0.003
_WIRE_RADIUS_M = _WIRE_DIAMETER_M / 2.0

#: Bundle radius the wires of one route are laid out in when the route
#: carries no ``nominal_diameter_m`` to fit inside.
_WIRE_BUNDLE_RADIUS_M = 0.005

#: The ``extras["thickness_source"]`` value on a wall drawn at the caller's
#: minimum display thickness. It names the viewer option the drawn value came
#: from and states what it is not, so the drawing can never be mistaken for a
#: measurement (issue #88).
_DISPLAY_THICKNESS_SOURCE = (
    "min_display_wall_thickness_m (drawing aid, not a measurement)"
)


class _DisplayOptions(NamedTuple):
    """Labeled rendering parameters for the optional display-only features.

    Every field is a viewer concern disclosed by an explicit keyword-only
    ``to_glb`` option, never a silent constant (the issue #88 ruling on
    display choices). None of them flow back into the canonical model, IFC or
    quantities, and with every option at its default the exported bytes are
    unchanged.
    """

    reference_planes: bool = False
    reference_floor_alpha: float = 0.25
    reference_ceiling_alpha: float = 0.08
    reference_margin_m: float = 0.5
    dimmed_ids: frozenset[str] = frozenset()
    dimmed_alpha: float = 0.3
    dimmed_color: tuple[float, float, float] = (0.62, 0.62, 0.62)
    emphasized_ids: frozenset[str] = frozenset()
    # (name, member ids) pairs sorted by name; empty means no grouping.
    groups: tuple[tuple[str, frozenset[str]], ...] = ()
    hidden_groups: frozenset[str] = frozenset()
    glazed_outline: bool = False
    # Walls thinner than this draw at this thickness; None draws canonically.
    min_display_wall_thickness_m: float | None = None
    route_bend_radii_m: tuple[tuple[str, float], ...] = ()
    physical_routes: bool = False
    include_obstacles: bool = False


def to_glb(
    model: BuildingModel,
    path: str | Path,
    *,
    reference_planes: bool = False,
    reference_floor_alpha: float = 0.25,
    reference_ceiling_alpha: float = 0.08,
    reference_margin_m: float = 0.5,
    dimmed_ids: Iterable[str] = (),
    dimmed_alpha: float = 0.3,
    dimmed_color: tuple[float, float, float] = (0.62, 0.62, 0.62),
    emphasized_ids: Iterable[str] = (),
    groups: Mapping[str, Iterable[str]] | None = None,
    hidden_groups: Iterable[str] = (),
    glazed_outline: bool = False,
    min_display_wall_thickness_m: float | None = None,
    route_bend_radii_m: Mapping[str, float] | None = None,
    physical_routes: bool = False,
    include_obstacles: bool = False,
    _return_payload: bool = False,
) -> dict[str, Any] | bytes:
    """Write ``model`` as a binary glTF 2.0 file and return a summary dict.

    The export is a deterministic derived view: walls, slabs, space floor
    plates, devices, electrical equipment and conduit routes become meshes.
    In schema 1.6, each physical assembly component gets one indexed mesh and
    one node named by its canonical component ID; an ``aggregate_host`` wall
    keeps its identity in the model but its duplicate shell is suppressed.
    Component role, owner, part key, geometry/material basis, and provenance
    travel in node ``extras``.
    A wall's canonical ``construction`` token also travels as
    ``extras["construction"]`` on its node and mesh; a ``glazed`` wall draws
    with the one shared translucent ``wall-glazed`` glass material, and a
    glazed wall the caller dims takes the dimmed alpha only when it is lower
    than the glass alpha.

    The keyword-only options are display-only rendering parameters, each
    defaulting off:

    - ``physical_routes`` enables actual canonical line/quarter-arc tube meshes
      with supplied outside diameter, analytic normals and flat terminal caps.
      It does not assert live clearance. Display tessellation and float32 errors
      are disclosed. Reference planes, caller bend-radius overrides and wires
      attached to physical routes remain unsupported.
    - ``include_obstacles`` emits supported canonical identity-pose Box3D
      obstacles with selectable canonical IDs. Other constraint volumes remain
      metadata; this option is not a complete occupied-building assertion.
    - ``route_bend_radii_m`` maps selected route IDs to explicitly supplied
      centerline bend radii in metres. Selected routes must pass the existing
      bend preflight and have a known diameter smaller than twice the radius.
      Their tube and conductor previews follow sampled tangent circular arcs.
      The original sharp centerlines, route IDs, fittings and quantity lengths
      remain unchanged. Node extras disclose this display derivation and that
      swept clearance and manufacturer fitting geometry remain unverified.
      Omitted or empty mapping preserves the original export bytes.
    - ``reference_planes`` adds a translucent floor plane per level that has
      no canonical slab, and — where the level height is known — a fainter
      ceiling plane per level that has no canonical ceiling, so heights have
      something to be read against in the viewer. The planes span the level's
      plan bounding box plus ``reference_margin_m``; the two alphas set their
      translucency. Levels with no drawn content get no plane.
    - ``dimmed_ids`` lists canonical wall, slab, space, device, equipment,
      route, or (in 1.6) assembly-component ids the caller wants drawn in a
      grey translucent style shaped by
      ``dimmed_color`` and ``dimmed_alpha``. A dimmed route dims its drawn
      conductor wires with it, so a ghosted conduit never hides fully
      opaque conductors inside itself; the summary reports how many wires
      were dimmed as ``dimmed_conductor_wires`` while any are. Glazed walls
      retain the glass colour and take only the caller's alpha when lower
      than the glass alpha. Physical boxes and support records have no ghost
      style today. Assembly components use the same caller-supplied dimming.
      Which ids to dim, and why, is the caller's decision; ids
      that match nothing are ignored.
    - ``emphasized_ids`` lists canonical device, equipment or route ids the
      caller wants drawn opaque in their normal class colour, whatever their
      provenance, so new work reads in full colour while ``dimmed_ids`` ids
      stay faded. Which ids to emphasize, and why, is again the caller's
      decision; an id in both sets is dimmed. The node still discloses its
      provenance: ``extras["derivation"]`` is unchanged and the emphasis
      itself travels in ``extras["display"]``.
    - ``groups`` maps a caller-chosen group name (for example
      ``"ALTERNATES"``) to canonical ids that belong to it. Each
      group becomes one parent node ``group:<name>`` at the scene root —
      after every other root node, groups sorted by name — and the members'
      nodes are reparented under it, including a route's drawn wire nodes, so
      hiding the one group node hides the whole alternate scope in Blender.
      The exporter never decides what belongs together: it only draws the
      grouping the caller names. In schema 1.6, grouping an assembly or
      aggregate host reparents its physical component nodes, including
      opening inserts tied to the parent wall; no duplicate wrapper geometry
      is added. A canonical id may belong to at most one
      group (``ValueError`` otherwise); ids that match nothing are ignored
      and counted in the report. The group node discloses itself in
      ``extras``: the group name, ``display`` = "caller-supplied group", and
      the member count.
    - ``hidden_groups`` names the groups that start hidden: the group node
      gets ``extras["hidden_by_default"] = true`` and the ratified
      ``KHR_node_visibility`` extension with ``"visible": false``, which
      hides the node and its whole subtree in supporting viewers. The
      extension is listed in ``extensionsUsed`` and never in
      ``extensionsRequired``, so viewers without it still load the file.
    - ``glazed_outline`` draws one extra line-mode node per glazed wall —
      named ``outline:<wall id>``, a line list (primitive ``mode: 1``)
      tracing the wall prism's 12 edges with the one shared opaque
      ``wall-glazed-outline`` material, a darker blue than the glass, so
      storefronts and glass offices read at whole-floor zoom. The line
      vertices are the same prism corners the wall mesh builds; the wall
      mesh itself is unchanged. The outline node discloses itself in
      ``extras`` (``display`` = "glazed outline", ``source`` = the wall id)
      and follows its wall when a caller group reparents it. The summary
      reports the outline count as ``glazed_outlines`` while the option is
      on; with the option off the export is byte-identical.
    - ``min_display_wall_thickness_m`` draws every wall whose recorded
      ``thickness_m`` is below it at that minimum thickness instead, so a
      scanned wall (recorded honestly as 0.001 m per issue #75) is visible
      at building scale instead of reading as a stray line. This is the
      issue #88 ruling: display thickness is a rendering choice, not a
      model claim. The drawn value exists only in the exported vertices;
      the canonical wall keeps its recorded thickness, and the wall's node
      ``extras`` disclose both values side by side —
      ``canonical_thickness_m`` and ``drawn_thickness_m`` — plus
      ``thickness_source``, which names the option and states that it is a
      drawing aid, not a measurement. A wall at or above the minimum draws
      exactly as before and gains nothing. A glazed-wall outline drawn by
      ``glazed_outline`` follows its wall's drawn corners, so the outline
      never detaches from the mesh it traces. The summary reports the
      count of drawn-thickened walls as ``thickened_walls`` while the
      option is on. The drawn value never flows back into the canonical
      model, IFC or quantities. With the option ``None`` (the default) the
      export is byte-identical. The value must be a positive finite number
      of metres or ``None``; bools and non-numeric values are rejected, so
      ``True`` can never masquerade as a 1 metre wall.
    """
    reject_site_inventory(model, "to_glb")

    if type(physical_routes) is not bool or type(include_obstacles) is not bool:
        raise ValueError("physical_routes and include_obstacles must be booleans")
    physical = tuple(route for route in model.routes if isinstance(route, PhysicalRoute))
    if not physical_routes:
        reject_physical_routes(model, "to_glb")
    elif physical:
        validate_model(model)
        if reference_planes or route_bend_radii_m is not None:
            raise ValueError("physical route preview does not support reference planes or caller bend-radius overrides")
        physical_ids = {route.id for route in physical}
        if any(physical_ids.intersection(conductor.route_ids) for conductor in model.conductors):
            raise ValueError("physical route conductor preview is unsupported; no synthetic wire geometry")
    if include_obstacles:
        if len(model.obstacles) > 4096:
            raise ValueError("obstacle preview supports at most 4096 supplied boxes")
        from oabm.model import physical_box_bounds
        validate_model(model)
        for obstacle in model.obstacles:
            physical_box_bounds(obstacle.geometry)

    if model.schema_version in ASSEMBLY_SCHEMA_VERSIONS:
        # 1.6 digests bind generated children to their exact source hosts.
        # Revalidate at this handoff so a stale source cannot leak into a
        # derived preview even if model construction happened earlier.
        validate_model(model)

    owner_of: dict[str, str] = {}
    normalized_groups: list[tuple[str, frozenset[str]]] = []
    for option_name, option_value in (
        ("reference_floor_alpha", reference_floor_alpha),
        ("reference_ceiling_alpha", reference_ceiling_alpha),
        ("dimmed_alpha", dimmed_alpha),
    ):
        if (
            isinstance(option_value, bool)
            or not isinstance(option_value, (int, float))
            or not math.isfinite(option_value)
            or not 0.0 <= option_value <= 1.0
        ):
            raise ValueError(f"{option_name} must be a finite normalized value in [0, 1]")
    if (
        not isinstance(dimmed_color, (tuple, list))
        or len(dimmed_color) != 3
        or any(
            isinstance(channel, bool)
            or not isinstance(channel, (int, float))
            or not math.isfinite(channel)
            or not 0.0 <= channel <= 1.0
            for channel in dimmed_color
        )
    ):
        raise ValueError("dimmed_color must contain three finite normalized channels in [0, 1]")
    if min_display_wall_thickness_m is not None and (
        isinstance(min_display_wall_thickness_m, bool)
        or not isinstance(min_display_wall_thickness_m, (int, float))
        or not math.isfinite(min_display_wall_thickness_m)
        or min_display_wall_thickness_m <= 0.0
    ):
        raise ValueError(
            "min_display_wall_thickness_m must be a positive finite number "
            "of metres (not bool, not str) or None, got "
            f"{min_display_wall_thickness_m!r}"
        )
    if groups:
        for name in groups:
            if not isinstance(name, str) or not name:
                raise ValueError("group names must be non-empty strings")
            normalized_groups.append((name, frozenset(groups[name])))
        normalized_groups.sort(key=lambda item: item[0])
        for name, ids in normalized_groups:
            for member_id in sorted(ids):
                previous = owner_of.get(member_id)
                if previous is not None:
                    raise ValueError(
                        f"canonical id {member_id!r} belongs to both group "
                        f"{previous!r} and group {name!r}; an id may belong to "
                        "at most one group"
                    )
                owner_of[member_id] = name

    normalized_radii = {}
    if route_bend_radii_m is not None:
        from oabm.qa.route_bends import check_route_bends
        report = check_route_bends(model, radii_m=route_bend_radii_m)
        normalized_radii = dict(route_bend_radii_m)
        failures = [d for d in report.diagnostics if d.route_id in normalized_radii]
        if failures:
            raise ValueError('curved preview requires passing bend preflight: '+', '.join(d.code for d in failures))
        selected_fittings = {f.id for f in model.route_fittings if f.route_id in normalized_radii}
        if any(s.fitting_id in selected_fittings and s.geometry_basis == 'dimension_derived_envelope'
               for s in model.fitting_selections):
            raise ValueError('curved preview cannot relocate or reconcile selected fitting envelopes; retain the canonical preview')
        for route in model.routes:
            if route.id in normalized_radii and (route.nominal_diameter_m is None or normalized_radii[route.id] <= route.nominal_diameter_m/2):
                raise ValueError('curved preview requires a known route diameter smaller than twice its centerline bend radius')

    group_names = {name for name, _ in normalized_groups}
    options = _DisplayOptions(
        reference_planes=reference_planes,
        reference_floor_alpha=reference_floor_alpha,
        reference_ceiling_alpha=reference_ceiling_alpha,
        reference_margin_m=reference_margin_m,
        dimmed_ids=frozenset(dimmed_ids),
        dimmed_alpha=dimmed_alpha,
        dimmed_color=dimmed_color,
        emphasized_ids=frozenset(emphasized_ids),
        groups=tuple(normalized_groups),
        hidden_groups=frozenset(
            name for name in hidden_groups if name in group_names
        ),
        glazed_outline=glazed_outline,
        min_display_wall_thickness_m=min_display_wall_thickness_m,
        route_bend_radii_m=tuple(sorted(normalized_radii.items())),
        physical_routes=physical_routes,
        include_obstacles=include_obstacles,
    )
    document, binary, summary_counts = _build_document(model, options)
    json_bytes = json.dumps(
        document, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    json_bytes += b" " * (-len(json_bytes) % 4)
    binary += b"\x00" * (-len(binary) % 4)

    chunks = [struct.pack("<III", _GLB_MAGIC, _GLB_VERSION, 0)]
    chunk_bytes = 0
    chunks.append(struct.pack("<II", len(json_bytes), _CHUNK_JSON))
    chunks.append(json_bytes)
    chunk_bytes += 8 + len(json_bytes)
    if binary:
        chunks.append(struct.pack("<II", len(binary), _CHUNK_BIN))
        chunks.append(binary)
        chunk_bytes += 8 + len(binary)
    total = 12 + chunk_bytes
    chunks[0] = struct.pack("<III", _GLB_MAGIC, _GLB_VERSION, total)

    payload = b"".join(chunks)
    if _return_payload:
        return payload
    target = Path(path)
    target.write_bytes(payload)
    return {
        "path": str(target),
        "bytes": len(payload),
        "nodes": len(document.get("nodes", ())),
        "meshes": len(document.get("meshes", ())),
        "materials": len(document.get("materials", ())),
        "buffer_bytes": len(binary),
        **summary_counts,
    }


def build_glb_bytes(model: BuildingModel, **options: Any) -> bytes:
    """Return the exact deterministic GLB payload without writing a file.

    This uses the same option validation, geometry builder, and encoder as
    to_glb. It is intended for consumers that must verify an artifact against
    the canonical model and explicit display options.
    """
    if not options.get("physical_routes", False):
        reject_physical_routes(model, "build_glb_bytes")
    if "_return_payload" in options:
        raise TypeError("_return_payload is reserved for the exporter")
    payload = to_glb(model, Path(), _return_payload=True, **options)
    if not isinstance(payload, bytes):
        raise RuntimeError("internal GLB payload build did not return bytes")
    return payload


def _build_document(
    model: BuildingModel,
    options: _DisplayOptions,
) -> tuple[dict[str, Any], bytes, dict[str, Any]]:
    """Return (glTF JSON dict, BIN chunk bytes, per-kind summary counts)."""

    include_canonical_node_ids = model.schema_version in SUPPORT_SCHEMA_VERSIONS
    level_ids = {level.id for level in model.levels}
    level_heights: dict[str, float | None] = {
        level.id: level.height_m for level in model.levels
    }
    assemblies_by_id = ({assembly.id: assembly for assembly in model.building_assemblies}
                        if model.schema_version in ASSEMBLY_SCHEMA_VERSIONS else {})
    slab_ids = {slab.id for slab in model.slabs}
    # A selected existing Slab is already the physical deck for a populated
    # 1.6 suspended-ceiling assembly. Keep its canonical top-face convention
    # here without changing the historical upward slab preview for legacy or
    # empty-upgrade models.
    selected_ceiling_deck_slab_ids = {
        assembly.deck_id
        for assembly in assemblies_by_id.values()
        if assembly.assembly_kind == "suspended_ceiling"
        and assembly.component_ids
        and assembly.deck_id in slab_ids
    }
    # Space floor plates sit on the level's highest slab top so they never
    # z-fight inside a floor slab; a selected suspended-ceiling deck is
    # overhead, not floor support, so it does not participate in this lookup.
    slab_top: dict[str, float] = {}
    for slab in model.slabs:
        if slab.id in selected_ceiling_deck_slab_ids:
            continue
        top = max(point.z for point in slab.footprint.points) + slab.thickness_m
        slab_top[slab.level_id] = max(slab_top.get(slab.level_id, 0.0), top)

    # First pass: plain Python geometry records, no glTF indices yet.
    entries: list[dict[str, Any]] = []

    def add(entry: dict[str, Any]) -> None:
        nonlocal dimmed_count
        if entry["name"] in options.dimmed_ids and not entry.get("meshless"):
            key = entry["material_key"]
            if key[0] != "dimmed":
                dimmed_count += 1
                entry["material_key"] = ("dimmed", key[0])
                entry["extras"]["display"] = _DIMMED_DISPLAY
        entries.append(entry)

    dimmed_count = 0
    emphasized_count = 0
    glazed_outline_count = 0
    thickened_wall_count = 0
    if assemblies_by_id:
        _preflight_assembly_preview_vertices(model.assembly_components)
    aggregate_wall_ids = {
        assembly.host_id for assembly in assemblies_by_id.values()
        if assembly.assembly_kind == "wall" and assembly.host_representation == "aggregate_host"
    }
    opening_by_id = {opening.id: opening for opening in model.openings}
    if assemblies_by_id:
        unsupported_inserts = sorted(
            assembly.host_id for assembly in assemblies_by_id.values()
            if assembly.assembly_kind == "opening_insert"
            and opening_by_id[assembly.host_id].host_id not in aggregate_wall_ids
        )
        if unsupported_inserts:
            raise ValueError(
                "GLB opening inserts require their wall host to be an aggregate component assembly; "
                "the legacy host mesh has no supported source-opening void cut for "
                f"{unsupported_inserts!r}"
            )
    for entity in model.walls:
        # An aggregate host is still addressable canonical boundary evidence,
        # but its physical shell is the owned component set, not a second body.
        if entity.id in aggregate_wall_ids:
            continue
        height_m, height_source = _wall_height(entity, level_heights)
        extras = _extras(entity, "wall", entity.level_id, include_canonical_id=include_canonical_node_ids)
        extras["height_source"] = height_source
        _add_name(extras, entity)
        # The canonical wall token rides in extras on node and mesh; a
        # tokenless wall gains nothing at all, so its bytes stay main's.
        wall_token = entity.construction
        if wall_token is not None:
            extras["construction"] = wall_token
        # Issue #88: a wall recorded thinner than the caller's minimum is
        # *drawn* at that minimum. The model keeps what it honestly knows;
        # the disclosure travels beside it so the drawing never reads as a
        # measurement. A wall at or above the minimum is untouched.
        drawn_thickness_m = entity.thickness_m
        if (
            options.min_display_wall_thickness_m is not None
            and entity.thickness_m < options.min_display_wall_thickness_m
        ):
            drawn_thickness_m = options.min_display_wall_thickness_m
            thickened_wall_count += 1
            # The actual values, unrounded: a sub-micrometre recorded
            # thickness rounded for display could read as 0 or as equal to
            # the drawn one while the GLB geometry differs.
            extras["canonical_thickness_m"] = entity.thickness_m
            extras["drawn_thickness_m"] = drawn_thickness_m
            extras["thickness_source"] = _DISPLAY_THICKNESS_SOURCE
        if wall_token == WALL_CONSTRUCTION_GLAZED:
            if entity.id in options.dimmed_ids:
                # The one wall kind the caller's dimming reaches, and the only
                # thing it changes is the alpha, and only when lower — glass
                # is never dimmed into grey or into something more opaque
                # than plain glass (issue #163).
                dimmed_count += 1
                extras["display"] = _DIMMED_DISPLAY
                material_key: tuple[Any, ...] = ("dimmed", _GLAZED_MATERIAL)
            else:
                material_key = (_GLAZED_MATERIAL,)
        elif entity.id in options.dimmed_ids:
            dimmed_count += 1
            extras["display"] = _DIMMED_DISPLAY
            material_key = ("dimmed", "wall")
        else:
            material_key = ("wall", _is_derived(entity.provenance, entity.attributes))
        add({
            "name": entity.id,
            "vertices": _wall_vertices(entity, height_m, drawn_thickness_m),
            "material_key": material_key,
            "extras": extras,
            "construction": wall_token,
        })
        if options.glazed_outline and wall_token == WALL_CONSTRUCTION_GLAZED:
            # One line-mode outline per glazed wall, tracing the same prism
            # the wall mesh builds, so the glazing reads at whole-floor zoom
            # (issue #209). The wall mesh itself is untouched; the outline
            # follows the wall's *drawn* thickness so the line never
            # detaches from a mesh the display thickness has thickened.
            glazed_outline_count += 1
            add({
                "name": f"outline:{entity.id}",
                "vertices": _wall_outline_vertices(entity, height_m, drawn_thickness_m),
                "material_key": (_GLAZED_OUTLINE_MATERIAL,),
                "extras": {
                    "display": _GLAZED_OUTLINE_DISPLAY,
                    "source": entity.id,
                },
                "mode": 1,
            })
    for entity in model.slabs:
        extras = _extras(entity, "slab", entity.level_id, include_canonical_id=include_canonical_node_ids)
        footprint_z = tuple(point.z for point in entity.footprint.points)
        if entity.id in selected_ceiling_deck_slab_ids:
            if max(footprint_z) - min(footprint_z) > ASSEMBLY_GEOMETRY_TOLERANCE_M:
                raise ValueError(
                    f"GLB cannot render nonhorizontal Slab {entity.id!r} as a selected "
                    "suspended-ceiling deck"
                )
            # Match point_on_slab_surface's canonical plane elevation; the
            # assembly validator has already required the whole face to be
            # horizontal within this same tolerance.
            deck_top = footprint_z[0]
            deck_bottom = deck_top - entity.thickness_m
        else:
            # Preserve the historical upward slab mesh for all earlier
            # schemas and for explicit empty 1.6 upgrades.
            deck_bottom = min(footprint_z)
            deck_top = deck_bottom + entity.thickness_m
        vertices, triangulation = _prism_vertices(
            entity.footprint.points,
            deck_bottom,
            deck_top,
        )
        if triangulation == "fan-fallback":
            extras["triangulation"] = triangulation
        if entity.id in options.dimmed_ids:
            dimmed_count += 1
            extras["display"] = _DIMMED_DISPLAY
            material_key: tuple[Any, ...] = ("dimmed", "slab")
        else:
            material_key = ("slab", _is_derived(entity.provenance, entity.attributes))
        add({
            "name": entity.id,
            "vertices": vertices,
            "material_key": material_key,
            "extras": extras,
        })
    for entity in model.spaces:
        base = max(
            (point.z for point in entity.footprint.points),
            default=0.0,
        )
        base = max(base, slab_top.get(entity.level_id, base))
        extras = _extras(entity, "space", entity.level_id, include_canonical_id=include_canonical_node_ids)
        vertices, triangulation = _prism_vertices(
            entity.footprint.points,
            base,
            base + _SPACE_PLATE_THICKNESS_M,
        )
        if triangulation == "fan-fallback":
            extras["triangulation"] = triangulation
        if entity.id in options.dimmed_ids:
            dimmed_count += 1
            extras["display"] = _DIMMED_DISPLAY
            material_key: tuple[Any, ...] = ("dimmed", "space")
        else:
            material_key = ("space", _is_derived(entity.provenance, entity.attributes))
        add({
            "name": entity.id,
            "vertices": vertices,
            "material_key": material_key,
            "extras": extras,
        })
    for entity in (*model.electrical_devices, *model.electrical_equipment):
        device_type = getattr(entity, "device_type", None) or getattr(
            entity, "equipment_type", ""
        )
        extras = _extras(
            entity,
            device_type,
            entity.level_id if entity.level_id in level_ids else None,
            include_canonical_id=include_canonical_node_ids,
        )
        _add_name(extras, entity)
        if entity.id in options.dimmed_ids:
            dimmed_count += 1
            extras["display"] = _DIMMED_DISPLAY
            material_key: tuple[Any, ...] = ("dimmed", _device_colour_class(device_type))
        elif entity.id in options.emphasized_ids:
            # Emphasis never wins over the dimmed style (checked above), and
            # it discloses itself in ``display`` while ``derivation`` — set
            # by ``_extras`` — stays exactly as the provenance holds it.
            emphasized_count += 1
            extras["display"] = _EMPHASIZED_DISPLAY
            material_key = ("emphasized", _device_colour_class(device_type))
        else:
            material_key = (
                _device_colour_class(device_type),
                _is_derived(entity.provenance, entity.attributes),
            )
        add({
            "name": entity.id,
            "vertices": _device_vertices(entity, device_type),
            "material_key": material_key,
            "extras": extras,
            "pose": entity.pose,
        })
    # Independent box extents never use a device display fallback.
    for box in model.electrical_boxes:
        extras = _extras(box, "electrical_box", box.level_id, include_canonical_id=include_canonical_node_ids)
        extras.update(occupant_ids=list(box.occupant_ids), host_id=box.host_id,
                      mounting=box.mounting, product={"catalog_id": box.product.catalog_id,
                      "catalog_revision": box.product.catalog_revision, "product_id": box.product.product_id},
                      listed_volume_m3=box.listed_volume_m3)
        add({"name": box.id, "vertices": _local_box_vertices(box.size.x, box.size.y, box.size.z),
             "material_key": ("other", not is_observed(box.provenance)),
             "extras": extras, "pose": box.pose})
    for component in model.support_components:
        extras = _extras(component, "support_component", component.level_id, include_canonical_id=include_canonical_node_ids)
        extras.update(assembly_id=component.assembly_id, category=component.category,
            component_type=component.component_type, geometry_basis=component.geometry_basis,
            product={"catalog_id": component.product.catalog_id, "catalog_revision": component.product.catalog_revision,
                     "product_id": component.product.product_id}, exact_profile_or_material_volume_verified=False)
        _add_name(extras, component)
        add({"name": component.id, "vertices": _local_box_vertices(component.size.x, component.size.y, component.size.z),
             "material_key": ("other", not is_observed(component.provenance)), "extras": extras, "pose": component.pose})
    for entity in model.structural_members:
        # One node per confirmed member, drawn once from its canonical pose
        # and size; the canonical id stays the node name and the kind and
        # material travel in extras, so no second structural object exists.
        extras = _extras(entity, "structural_member", entity.level_id, include_canonical_id=include_canonical_node_ids)
        _add_name(extras, entity)
        extras["kind"] = entity.kind
        if entity.material is not None:
            extras["material"] = entity.material
        add({
            "name": entity.id,
            "vertices": _local_box_vertices(entity.size.x, entity.size.y, entity.size.z),
            "material_key": (
                "structural_member", _is_derived(entity.provenance, entity.attributes),
            ),
            "extras": extras,
            "pose": entity.pose,
        })
    if model.schema_version in ASSEMBLY_SCHEMA_VERSIONS:
        for component in sorted(model.assembly_components, key=lambda item: item.id):
            owner = assemblies_by_id.get(component.assembly_id)
            if owner is None:
                raise ValueError(f"{component.id} refers to a missing canonical building assembly")
            vertices, indices = _assembly_component_mesh(component)
            _require_assembly_float32_precision(component.id, vertices)
            extras = _extras(
                component, "building_assembly_component", component.level_id,
                include_canonical_id=True,
            )
            _add_name(extras, component)
            extras.update(
                owner_id=owner.id,
                assembly_id=owner.id,
                assembly_kind=owner.assembly_kind,
                host_id=owner.host_id,
                role=component.component_kind,
                component_kind=component.component_kind,
                part_key=component.part_key,
                geometry_basis=component.geometry_basis,
                material_basis=component.material_basis,
                material_id=component.material_id,
                geometry_type=_assembly_geometry_type(component.geometry),
                engineering_fire_listing_approval="not evaluated",
            )
            if component.opening_id is not None:
                extras["opening_id"] = component.opening_id
            if owner.assembly_kind == "opening_insert":
                extras["parent_host_id"] = opening_by_id[owner.host_id].host_id
            if isinstance(component.geometry, WireSweep) and len(component.geometry.centerline.points) > 2:
                extras["mesh_disclosure"] = (
                    "rendered as separate straight-segment cylinders; bend joins may overlap; "
                    "no miter or boolean union is asserted"
                )
            if component.geometry_basis == "caller_selected_envelope":
                extras["geometry_disclosure"] = (
                    "caller-selected envelope; physical material geometry and volume are unknown"
                )
            elif component.geometry_basis == "specified_parameterized_geometry":
                extras["geometry_disclosure"] = (
                    "specified parameterized geometry; not a manufacturer measurement or approval"
                )
            else:
                extras["geometry_disclosure"] = "manufacturer-actual geometry as source-bound"
            if (isinstance(component.geometry, ProfileExtrusion) and
                    isinstance(component.geometry.profile, ProfileOutline2D)):
                extras["profile_source_id"] = component.geometry.profile.source_id
            if component.geometry_basis == "caller_selected_envelope" or component.id in options.dimmed_ids:
                dimmed_count += int(component.id in options.dimmed_ids)
                if component.id in options.dimmed_ids:
                    extras["display"] = _DIMMED_DISPLAY
                material_key = (
                    "dimmed", "assembly_component"
                ) if component.id in options.dimmed_ids else (
                    "assembly_component", True
                )
            else:
                material_key = (
                    "assembly_component",
                    _is_derived(component.provenance, component.attributes),
                )
                if component.id in options.dimmed_ids:
                    extras["display"] = _DIMMED_DISPLAY
            add({
                "name": component.id,
                "vertices": vertices,
                "indices": indices,
                "material_key": material_key,
                "extras": extras,
            })
    if model.schema_version in FITTING_SCHEMA_VERSIONS:
        selection_by_fitting = {row.fitting_id: row for row in model.fitting_selections}
        outcome_by_fitting = {row.fitting_id: row for row in model.fitting_selection_outcomes}
        interface_by_selection: dict[str, list[Any]] = {}
        for row in model.fitting_interfaces:
            interface_by_selection.setdefault(row.selection_id, []).append(row)
        for fitting in model.route_fittings:
            selection = selection_by_fitting.get(fitting.id)
            outcome = outcome_by_fitting.get(fitting.id)
            related_interfaces = (() if selection is None else tuple(sorted(
                interface_by_selection.get(selection.id, ()), key=lambda row: (row.interface_key, row.id)
            )))
            extras = _extras(fitting, "route_fitting", None,
                             include_canonical_id=include_canonical_node_ids)
            extras.update(route_id=fitting.route_id, fitting_type=fitting.fitting_type,
                          model_object=True, selection_status=(outcome.status if outcome else "unselected"),
                          native_cad_geometry=False)
            if selection is not None:
                extras.update(
                    selection_id=selection.id,
                    product={"catalog_id": selection.product.catalog_id,
                             "catalog_revision": selection.product.catalog_revision,
                             "product_id": selection.product.product_id},
                    geometry_basis=selection.geometry_basis,
                    rule={"authority": selection.basis.authority,
                          "revision": selection.basis.revision,
                          "rule_id": selection.basis.rule_id},
                    interface_ids=[row.id for row in related_interfaces],
                    interfaces=[row.to_dict() if hasattr(row, "to_dict") else {
                        "id": row.id, "interface_key": row.interface_key,
                        "role": row.role, "port_id": row.port_id,
                        "mating_port_id": row.mating_port_id,
                        "mating_product": {"catalog_id": row.mating_product.catalog_id,
                                           "catalog_revision": row.mating_product.catalog_revision,
                                           "product_id": row.mating_product.product_id},
                        "mating_interface_key": row.mating_interface_key,
                        "mating_pair_id": row.mating_pair_id,
                    } for row in related_interfaces],
                )
                if selection.geometry_basis == "dimension_derived_envelope":
                    assert selection.size is not None
                    extras["geometry_disclosure"] = "dimension-derived envelope only; not native CAD or manufacturer geometry"
                    add({"name": fitting.id,
                         "vertices": _local_box_vertices(selection.size.x, selection.size.y, selection.size.z),
                         "material_key": ("fitting_envelope", True),
                         "extras": extras, "pose": fitting.pose})
                    continue
            if outcome is not None:
                extras.update(outcome_id=outcome.id, reason_codes=list(outcome.reason_codes),
                              requested_product=(None if outcome.requested_product is None else {
                                  "catalog_id": outcome.requested_product.catalog_id,
                                  "catalog_revision": outcome.requested_product.catalog_revision,
                                  "product_id": outcome.requested_product.product_id}),
                              requested_basis=(None if outcome.requested_basis is None else {
                                  "authority": outcome.requested_basis.authority,
                                  "revision": outcome.requested_basis.revision,
                                  "rule_id": outcome.requested_basis.rule_id}))
            # Metadata-only and unresolved records remain visible without a
            # mesh, fabricated dimensions, or a synthetic interface port.
            extras["geometry_disclosure"] = (
                "metadata only; no geometry emitted" if selection is not None
                else "no selected geometry; existing fitting metadata only"
            )
            add({"name": fitting.id, "meshless": True, "extras": extras,
                 "pose": fitting.pose})
    from .curved_routes import fillet_points, sweep_vertices
    bend_radii = dict(options.route_bend_radii_m)
    curved_points = {route.id: fillet_points(route.centerline.points, bend_radii[route.id])
                     for route in model.routes if route.id in bend_radii}
    from .physical_routes import physical_route_mesh, MAX_VERTICES
    physical_vertices = 0
    model_dict: dict[str, Any] | None = None
    if model.schema_version in (
        PHYSICAL_SCHEMA_VERSIONS | RACEWAY_SCHEMA_VERSIONS | SUPPORT_SCHEMA_VERSIONS | FITTING_SCHEMA_VERSIONS
    ):
        model_dict = model.to_dict()
    conductors_by_route: dict[str, list[dict[str, Any]]] = {}
    for conductor in sorted(model.conductors, key=lambda item: item.id):
        entry = {
            "id": conductor.id,
            "role": conductor.role,
            **({"size": conductor.size} if conductor.size else {}),
            "count": conductor.count,
        }
        for rid in conductor.route_ids:
            conductors_by_route.setdefault(rid, []).append(entry)
    raceway_selections_by_route: dict[str, list[dict[str, Any]]] = {}
    raceway_outcomes_by_route: dict[str, list[dict[str, Any]]] = {}
    if model_dict is not None and model.schema_version in RACEWAY_SCHEMA_VERSIONS:
        for s in model_dict["raceway_selections"]:
            raceway_selections_by_route.setdefault(s["route_id"], []).append(s)
        for o in model_dict["raceway_selection_outcomes"]:
            raceway_outcomes_by_route.setdefault(o["route_id"], []).append(o)
    ports_by_id = {port.id: port for port in model.ports}
    route_owner_levels = {
        item.id: getattr(item, "level_id", None)
        for item in (*model.electrical_equipment, *model.electrical_devices, *model.electrical_boxes)
    }
    for entity in model.routes:
        physical_mesh = None
        if isinstance(entity, PhysicalRoute):
            physical_mesh = physical_route_mesh(entity, vertex_budget=MAX_VERTICES-physical_vertices)
            physical_vertices += len(physical_mesh["vertices"])
            extras = _extras(entity, entity.route_type, _route_level_id(model, entity, ports_by_id=ports_by_id, owner_levels=route_owner_levels), include_canonical_id=True)
            extras.update(physical_mesh["extras"])
            extras["raceway"] = entity.route_type
        else:
            extras = _route_extras(
                model, entity,
                conductors_by_route=conductors_by_route,
                raceway_selections_by_route=raceway_selections_by_route,
                raceway_outcomes_by_route=raceway_outcomes_by_route,
                ports_by_id=ports_by_id,
                owner_levels=route_owner_levels,
            )
        if entity.id in curved_points:
            extras['curved_preview'] = {
                'centerline_radius_m': bend_radii[entity.id],
                'sampled_centerline_length_m': _polyline_length(curved_points[entity.id]),
                'maximum_arc_step_degrees': 5,
                'basis': 'caller radius; canonical sharp polyline and quantities unchanged',
                'clearance_verified': False,
                'manufacturer_fitting_geometry': False,
            }
        _add_name(extras, entity)
        if entity.id in options.dimmed_ids:
            dimmed_count += 1
            extras["display"] = _DIMMED_DISPLAY
            material_key = ("dimmed", "route")
        elif entity.id in options.emphasized_ids:
            emphasized_count += 1
            extras["display"] = _EMPHASIZED_DISPLAY
            material_key = ("emphasized", "route")
        else:
            material_key = ("route", _is_derived(entity.provenance, entity.attributes))
        if physical_mesh is not None:
            add({"name": entity.id, "vertices": physical_mesh["vertices"],
                 "normals": physical_mesh["normals"], "indices": physical_mesh["indices"],
                 "pose": Pose(position=physical_mesh["origin"]),
                 "material_key": material_key, "extras": extras})
        else:
            add({
                "name": entity.id,
                "vertices": (sweep_vertices(curved_points[entity.id], entity.nominal_diameter_m/2, _CYLINDER_SIDES)
                             if entity.id in curved_points else _route_vertices(entity)),
                "material_key": material_key,
                "extras": extras,
            })
    if options.include_obstacles:
        for obstacle in model.obstacles:
            extras = _extras(obstacle, "obstacle", None, include_canonical_id=True)
            _add_name(extras, obstacle)
            extras.update(geometry_disclosure="Supplied canonical box obstacle; display does not certify route clearance.",
                          clearance_m=obstacle.clearance_m)
            key = ("obstacle", _is_derived(obstacle.provenance, obstacle.attributes))
            if obstacle.id in options.dimmed_ids:
                key=("dimmed","obstacle");extras["display"]=_DIMMED_DISPLAY;dimmed_count+=1
            elif obstacle.id in options.emphasized_ids:
                key=("emphasized","obstacle");extras["display"]=_EMPHASIZED_DISPLAY;emphasized_count+=1
            size=obstacle.geometry.size
            add({"name":obstacle.id,"vertices":_local_box_vertices(size.x,size.y,size.z),
                 "pose":obstacle.geometry.pose,"material_key":key,"extras":extras})
    wire_entries = _wire_entries(model, options.dimmed_ids, curved_points=curved_points)
    dimmed_wire_count = sum(
        1 for entry in wire_entries if entry["material_key"][0] == "dimmed"
    )
    for entry in wire_entries:
        add(entry)
    reference_entries: list[dict[str, Any]] = []
    if options.reference_planes:
        reference_entries = _reference_plane_entries(model, options)
        for entry in reference_entries:
            add(entry)

    # Second pass: assemble glTF structures deterministically.
    entries.sort(key=lambda entry: entry["name"])
    material_keys = sorted({entry["material_key"] for entry in entries if not entry.get("meshless")})
    material_index = {key: index for index, key in enumerate(material_keys)}

    nodes: list[dict[str, Any]] = []
    meshes: list[dict[str, Any]] = []
    accessors: list[dict[str, Any]] = []
    buffer_views: list[dict[str, Any]] = []
    buffer = bytearray()

    for entry in entries:
        if entry.get("meshless"):
            node = {"name": entry["name"], "extras": entry["extras"]}
            pose = entry.get("pose")
            if pose is not None:
                node["translation"] = _yup_point(pose.position)
                rotation = _gltf_rotation(pose.rotation)
                if rotation is not None:
                    node["rotation"] = rotation
            nodes.append(node)
            continue
        byte_offset = len(buffer)
        packed, minimum, maximum = _pack_positions(entry["vertices"])
        buffer += packed
        buffer_views.append({
            "buffer": 0,
            "byteOffset": byte_offset,
            "byteLength": len(packed),
            "target": _TARGET_ARRAY_BUFFER,
        })
        accessors.append({
            "bufferView": len(buffer_views) - 1,
            "componentType": _COMPONENT_FLOAT,
            "count": len(entry["vertices"]),
            "type": "VEC3",
            "min": minimum,
            "max": maximum,
        })
        mesh_index = len(meshes)
        primitive: dict[str, Any] = {
            "attributes": {"POSITION": len(accessors) - 1},
            "material": material_index[entry["material_key"]],
            "mode": entry.get("mode", 4),
        }
        normals = entry.get("normals")
        if normals is not None:
            if len(normals) != len(entry["vertices"]) or any(
                len(n) != 3 or not all(math.isfinite(v) for v in n)
                or abs(math.sqrt(sum(v*v for v in n))-1) > 1e-6 for n in normals
            ):
                raise ValueError(f"{entry['name']} has invalid analytic normals")
            byte_offset=len(buffer)
            packed_normals=struct.pack(f"<{len(normals)*3}f", *(v for n in normals for v in _yup_vertex(n)))
            buffer += packed_normals
            buffer_views.append({"buffer":0,"byteOffset":byte_offset,"byteLength":len(packed_normals),"target":_TARGET_ARRAY_BUFFER})
            accessors.append({"bufferView":len(buffer_views)-1,"componentType":_COMPONENT_FLOAT,"count":len(normals),"type":"VEC3"})
            primitive["attributes"]["NORMAL"]=len(accessors)-1
        # New assembly meshes use the indexed output of the shared geometry
        # kernel. Older meshes remain their historical triangle soup, keeping
        # all 1.0–1.5 GLB bytes unchanged.
        indices = entry.get("indices")
        if indices is not None:
            if (not indices or len(indices) % 3 or
                    any(isinstance(index, bool) or not isinstance(index, int) or
                        index < 0 or index >= len(entry["vertices"]) for index in indices)):
                raise ValueError(f"{entry['name']} has an invalid indexed triangle mesh")
            byte_offset = len(buffer)
            packed_indices = struct.pack(f"<{len(indices)}I", *indices)
            buffer += packed_indices
            buffer_views.append({
                "buffer": 0,
                "byteOffset": byte_offset,
                "byteLength": len(packed_indices),
                "target": _TARGET_ELEMENT_ARRAY_BUFFER,
            })
            accessors.append({
                "bufferView": len(buffer_views) - 1,
                "componentType": 5125,
                "count": len(indices),
                "type": "SCALAR",
                "min": [min(indices)],
                "max": [max(indices)],
            })
            primitive["indices"] = len(accessors) - 1
        mesh: dict[str, Any] = {"primitives": [primitive]}
        if entry.get("construction") is not None:
            # A tokened wall's mesh carries the token too, so both the object
            # and its data disclose it among Blender's custom properties.
            mesh["extras"] = {"construction": entry["construction"]}
        meshes.append(mesh)
        node: dict[str, Any] = {
            "name": entry["name"],
            "mesh": mesh_index,
            "extras": entry["extras"],
        }
        pose = entry.get("pose")
        if pose is not None:
            node["translation"] = _yup_point(pose.position)
            rotation = _gltf_rotation(pose.rotation)
            if rotation is not None:
                node["rotation"] = rotation
        nodes.append(node)

    # Caller-supplied groups: reparent member nodes under one group:<name>
    # parent per group, placed at the scene root after every other root node,
    # sorted by group name. Purely a scene-graph change — member nodes keep
    # their order, geometry, materials and extras.
    scene_root: list[int] = list(range(len(nodes)))
    for interface in model.support_interfaces:
        extras=_extras(interface,"support_interface",interface.level_id,include_canonical_id=include_canonical_node_ids)
        extras.update(assembly_id=interface.assembly_id,host_id=interface.host_id,
                      actual_substrate=interface.substrate,component_ids=list(interface.component_ids))
        node={"name":interface.id,"translation":_yup_point(interface.pose.position),"extras":extras}
        rotation=_gltf_rotation(interface.pose.rotation)
        if rotation is not None: node["rotation"]=rotation
        scene_root.append(len(nodes));nodes.append(node)
    for assembly in model.support_assemblies:
        members=set((*assembly.component_ids,*assembly.interface_ids))
        children=[i for i,node in enumerate(nodes) if node.get("name") in members]
        extras=_extras(assembly,"support_assembly",assembly.level_id,include_canonical_id=include_canonical_node_ids)
        extras.update(supported_object_ids=list(assembly.supported_object_ids),component_ids=list(assembly.component_ids),
                      interface_ids=list(assembly.interface_ids),basis={"authority":assembly.basis.authority,
                      "revision":assembly.basis.revision,"rule_id":assembly.basis.rule_id},code_verification_performed=False)
        scene_root=[i for i in scene_root if i not in children]
        scene_root.append(len(nodes));nodes.append({"name":assembly.id,"children":children,"extras":extras})
    if options.groups:
        # Semantic parents remain selectable without duplicating their owned solids.
        from oabm.model.layers import _universe
        present = {node["name"] for node in nodes}
        semantic = {entity.id: (entity, kind) for kind, entities in (
            ("wall", model.walls), ("ceiling", model.ceilings),
            ("opening", model.openings), ("building_assembly", model.building_assemblies),
        ) for entity in entities}
        for entity_id, level_id in _universe(model).items():
            if entity_id not in present:
                entity, kind = semantic[entity_id]
                extras = _extras(entity, kind, level_id, include_canonical_id=True)
                _add_name(extras, entity)
                extras["geometry_disclosure"] = "semantic record; no added geometry"
                if hasattr(entity, "component_ids"):
                    extras.update(component_ids=list(entity.component_ids), host_id=entity.host_id,
                                  assembly_kind=entity.assembly_kind,
                                  host_representation=entity.host_representation)
                if hasattr(entity, "host_id"):
                    extras["host_id"] = entity.host_id
                nodes.append({"name": entity_id, "extras": extras})
                scene_root.append(len(nodes)-1)
    explicit_members = {member for _, members in options.groups for member in members}
    group_nodes: list[dict[str, Any]] = []
    group_counts: dict[str, int] = {}
    unmatched_group_ids = 0
    if options.groups:
        wire_memberships = frozenset((conductor.id, route_id)
            for conductor in model.conductors for route_id in conductor.route_ids)
        use_fast_index = _group_member_indices is _DEFAULT_GROUP_MEMBER_INDICES
        nodes_by_name: dict[str, list[int]] = {}
        components_by_owner: dict[str, list[int]] = {}
        wire_nodes_by_route: dict[str, list[int]] = {}
        nodes_with_children: list[dict[str, Any]] = []
        for idx, node in enumerate(nodes):
            if "children" in node:
                nodes_with_children.append(node)
            if not use_fast_index:
                continue
            name = node["name"]
            nodes_by_name.setdefault(name, []).append(idx)
            extras = node.get("extras")
            if extras:
                if (
                    name not in explicit_members
                    and extras.get("canonical_type") == "building_assembly_component"
                ):
                    for owner_key in ("owner_id", "host_id", "parent_host_id"):
                        owner_val = extras.get(owner_key)
                        if owner_val is not None:
                            components_by_owner.setdefault(owner_val, []).append(idx)
                route_id = extras.get("route_id")
                if route_id is not None and (extras.get("canonical_id"), route_id) in wire_memberships:
                    wire_nodes_by_route.setdefault(route_id, []).append(idx)
        moved: set[int] = set()
        for group_name, member_ids in options.groups:
            indices: list[int] = []
            if use_fast_index:
                for member_id in sorted(member_ids):
                    matched = False
                    direct = nodes_by_name.get(member_id)
                    if direct:
                        indices.extend(direct)
                        matched = True
                    outline = nodes_by_name.get(f"outline:{member_id}")
                    if outline:
                        indices.extend(outline)
                        matched = True
                    comp = components_by_owner.get(member_id)
                    if comp:
                        indices.extend(comp)
                        matched = True
                    wires = wire_nodes_by_route.get(member_id)
                    if wires:
                        indices.extend(wires)
                        matched = True
                    if not matched:
                        unmatched_group_ids += 1
            else:
                for member_id in sorted(member_ids):
                    found = _group_member_indices(
                        member_id, nodes,
                        wire_memberships=wire_memberships, explicit_members=explicit_members,
                    )
                    if found:
                        indices.extend(found)
                    else:
                        unmatched_group_ids += 1
            children = [index for index in sorted(set(indices)) if index not in moved]
            # Moving a member under a caller group must keep the scene a tree.
            # Logical assembly membership remains explicit in canonical extras.
            if children and model.schema_version in SUPPORT_SCHEMA_VERSIONS:
                children_set = set(children)
                for existing in nodes_with_children:
                    existing["children"] = [i for i in existing["children"] if i not in children_set]
            moved.update(children)
            group_extras: dict[str, Any] = {
                "group": group_name,
                "display": _GROUP_DISPLAY,
                "members": len(children),
            }
            group_node: dict[str, Any] = {
                "name": f"group:{group_name}",
                "extras": group_extras,
            }
            if children:
                group_node["children"] = children
            if group_name in options.hidden_groups:
                group_extras["hidden_by_default"] = True
                group_node["extensions"] = {
                    _NODE_VISIBILITY_EXTENSION: {"visible": False},
                }
            group_nodes.append(group_node)
            group_counts[group_name] = len(children)
        scene_root = [
            index for index in scene_root if index not in moved
        ] + list(range(len(nodes), len(nodes) + len(group_nodes)))
        nodes.extend(group_nodes)

    materials = [_material_for_key(key, options) for key in material_keys]
    outline_key = (_GLAZED_OUTLINE_MATERIAL,)
    if outline_key in material_index and any(
        "KHR_materials_unlit" in material.get("extensions", {})
        for index, material in enumerate(materials)
        if index != material_index[outline_key]
    ):
        # The file already draws unlit elsewhere, so the outline drops its
        # lighting response too (issue #209); nothing emits that extension
        # today, so in practice the outline stays plain PBR.
        materials[material_index[outline_key]] = _glazed_outline_material(unlit=True)

    document: dict[str, Any] = {
        "asset": {
            "version": "2.0",
            "generator": "oabm exports.gltf",
            "extras": {
                "canonical_model_id": model.model_id,
                "canonical_up_axis": model.coordinate_system.up_axis,
                "glTF_up_axis": "+Y",
            },
        },
        "scene": 0,
        "scenes": [{"nodes": scene_root}],
        "nodes": nodes,
        "meshes": meshes,
        "materials": materials,
    }
    if model.schema_version in SUPPORT_SCHEMA_VERSIONS:
        document["asset"]["extras"]["canonical_model_sha256"] = hashlib.sha256(
            model.to_json(indent=None).encode("utf-8")
        ).hexdigest()
    if any("extensions" in node for node in group_nodes):
        # Optional extension: never in extensionsRequired, so a viewer
        # without it still loads the file and simply shows the group.
        document["extensionsUsed"] = [_NODE_VISIBILITY_EXTENSION]
    if model_dict is not None:
        if model.schema_version in PHYSICAL_SCHEMA_VERSIONS:
            document["asset"]["extras"].update(
                canonical_schema_version=model.schema_version,
                box_selection_outcomes=model_dict["box_selection_outcomes"],
            )
        if model.schema_version in RACEWAY_SCHEMA_VERSIONS:
            document["asset"]["extras"]["raceway_selection_outcomes"] = model_dict["raceway_selection_outcomes"]
        if model.schema_version in SUPPORT_SCHEMA_VERSIONS:
            document["asset"]["extras"].update({name: model_dict[name] for name in
                ("support_assemblies", "support_interfaces", "support_selection_outcomes")})
        if model.schema_version in FITTING_SCHEMA_VERSIONS:
            document["asset"]["extras"].update({name: model_dict[name] for name in
                ("fitting_selections", "fitting_interfaces", "fitting_selection_outcomes")})
    if buffer:
        document["bufferViews"] = buffer_views
        document["accessors"] = accessors
        document["buffers"] = [{"byteLength": len(buffer)}]

    counts = {
        "walls": len(model.walls),
        "slabs": len(model.slabs),
        "spaces": len(model.spaces),
        "devices": len(model.electrical_devices),
        "equipment": len(model.electrical_equipment),
        "routes": len(model.routes),
        "conductor_wires": len(wire_entries),
        "reference_planes": len(reference_entries),
        "dimmed": dimmed_count,
        "emphasized": emphasized_count,
    }
    if options.include_obstacles:
        counts["obstacles"] = len(model.obstacles)
    if options.physical_routes:
        counts["physical_routes"] = sum(isinstance(route, PhysicalRoute) for route in model.routes)
    if options.groups:
        counts["groups"] = group_counts
        counts["unmatched_group_ids"] = unmatched_group_ids
    if model.schema_version in PHYSICAL_SCHEMA_VERSIONS:
        counts["electrical_boxes"] = len(model.electrical_boxes)
        counts["unresolved_box_selections"] = sum(o.status == "unresolved" for o in model.box_selection_outcomes)
    if model.schema_version in SUPPORT_SCHEMA_VERSIONS:
        counts["support_components"] = len(model.support_components)
        counts["support_assemblies"] = len(model.support_assemblies)
        counts["unresolved_support_selections"] = sum(o.status == "unresolved" for o in model.support_selection_outcomes)
    if model.schema_version in FITTING_SCHEMA_VERSIONS:
        counts["route_fittings"] = len(model.route_fittings)
        counts["fitting_envelopes"] = sum(row.geometry_basis == "dimension_derived_envelope"
                                           for row in model.fitting_selections)
        counts["unresolved_fitting_selections"] = sum(
            row.status == "unresolved" for row in model.fitting_selection_outcomes
        )
    if options.glazed_outline:
        counts["glazed_outlines"] = glazed_outline_count
    if options.min_display_wall_thickness_m is not None:
        counts["thickened_walls"] = thickened_wall_count
    if dimmed_wire_count:
        counts["dimmed_conductor_wires"] = dimmed_wire_count
    if model.structural_members:
        counts["structural_members"] = len(model.structural_members)
    if model.schema_version in ASSEMBLY_SCHEMA_VERSIONS:
        counts["assembly_components"] = len(model.assembly_components)
        counts["aggregate_hosts_suppressed"] = len(aggregate_wall_ids)
    return document, bytes(buffer), counts


def _group_member_indices(
    member_id: str, nodes: list[dict[str, Any]], *,
    wire_memberships: frozenset[tuple[str, str]] | None = None,
    explicit_members: set[str] | None = None,
) -> list[int]:
    """The node indices one group member id claims.

    A canonical id names its own node; a route id additionally claims the
    route's drawn wire nodes (``conductor:<id>#route:<route id>#<n>``), so
    hiding the group hides the alternate devices *and their conduit with the
    wires inside it*. A glazed-wall id likewise claims the wall's line-mode
    outline node (``outline:<wall id>``), so the outline follows its wall.
    """

    indices: list[int] = []
    route_key = member_id.removeprefix("route:") if member_id.startswith("route:") else None
    outline_name = f"outline:{member_id}"
    for index, node in enumerate(nodes):
        extras = node.get("extras", {})
        component_of_member = (
            node["name"] not in (explicit_members or set())
            and extras.get("canonical_type") == "building_assembly_component"
            and member_id in {
                extras.get("owner_id"), extras.get("host_id"), extras.get("parent_host_id")
            }
        )
        if node["name"] == member_id or node["name"] == outline_name or component_of_member:
            indices.append(index)
        elif wire_memberships is not None:
            # Opt-in physical display uses retained canonical ownership, never
            # an assumed route ID prefix or a derived wire-name convention.
            if (extras.get("canonical_id"), member_id) in wire_memberships and extras.get("route_id") == member_id:
                indices.append(index)
        elif route_key is not None and _wire_route_segment(node["name"]) == route_key:
            indices.append(index)
    return indices


_DEFAULT_GROUP_MEMBER_INDICES = _group_member_indices


def _wire_route_segment(node_name: str) -> str | None:
    """The route id inside a wire node name, or None for any other node."""

    head, separator, rest = node_name.partition("#route:")
    if not separator or not head.startswith("conductor:"):
        return None
    route_id, second, index = rest.partition("#")
    if not second or not index.isdigit():
        return None
    return route_id


def _assembly_geometry_type(geometry: Any) -> str:
    if isinstance(geometry, Box3D):
        return "box3d"
    if isinstance(geometry, ProfileExtrusion):
        return "profile_extrusion"
    if isinstance(geometry, PanelGeometry):
        return "panel"
    if isinstance(geometry, WireSweep):
        return "wire_sweep"
    raise ValueError(f"unsupported assembly component geometry: {type(geometry).__name__}")


def _preflight_assembly_preview_vertices(components: tuple[AssemblyComponent, ...]) -> None:
    """Bound total assembly mesh allocations before creating any component mesh."""

    predicted = 0
    for component in components:
        geometry = component.geometry
        if isinstance(geometry, Box3D):
            count = 8
        elif isinstance(geometry, ProfileExtrusion):
            if isinstance(geometry.profile, Profile2D):
                profile_count = len(geometry.profile.outline_xy_m())
            elif isinstance(geometry.profile, ProfileOutline2D):
                profile_count = len(geometry.profile.points_m)
            else:
                raise ValueError(f"{component.id} has an unsupported profile section")
            count = profile_count * 2
        elif isinstance(geometry, PanelGeometry):
            count = len(geometry.boundary.points) * 2
        elif isinstance(geometry, WireSweep):
            count = (len(geometry.centerline.points) - 1) * 2 * _CYLINDER_SIDES
        else:
            raise ValueError(f"{component.id} has unsupported assembly geometry")
        predicted += count
        if predicted > _MAX_ASSEMBLY_PREVIEW_VERTICES:
            raise ValueError(
                "canonical building assemblies exceed the bounded GLB component-mesh "
                f"model-wide vertex budget of {_MAX_ASSEMBLY_PREVIEW_VERTICES}"
            )


def _require_assembly_float32_precision(
    component_id: str,
    vertices: list[tuple[float, float, float]],
) -> None:
    """Decline assembly meshes whose world-space float32 positions lose detail."""

    if not vertices:
        raise ValueError(f"{component_id} has no vertices for GLB float32 precision check")
    try:
        quantized = tuple(
            struct.unpack("<f", struct.pack("<f", value))[0]
            for vertex in vertices for value in vertex
        )
    except (OverflowError, struct.error) as error:
        raise ValueError(
            f"{component_id} cannot be represented in GLB float32 positions; "
            "rebase the model or use a local-coordinate representation"
        ) from error
    if not all(math.isfinite(value) for value in quantized):
        raise ValueError(
            f"{component_id} cannot be represented in finite GLB float32 positions; "
            "rebase the model or use a local-coordinate representation"
        )

    coordinates = tuple(value for vertex in vertices for value in vertex)
    axis_values = tuple(tuple(coordinates[index * 3 + axis] for index in range(len(vertices)))
                        for axis in range(3))
    axis_quantized = tuple(tuple(quantized[index * 3 + axis] for index in range(len(vertices)))
                           for axis in range(3))
    extents = tuple(max(values) - min(values) for values in axis_values)
    quantized_extents = tuple(max(values) - min(values) for values in axis_quantized)
    scale = max(extents)
    allowed_error = max(
        _ASSEMBLY_POSITION_ABSOLUTE_TOLERANCE_M,
        scale * _ASSEMBLY_POSITION_RELATIVE_TOLERANCE,
    )
    max_error = max(
        abs(value - packed) for value, packed in zip(coordinates, quantized)
    )
    collapsed_axis = any(
        extent > 0.0 and packed_extent == 0.0
        for extent, packed_extent in zip(extents, quantized_extents)
    )
    if collapsed_axis or max_error > allowed_error:
        raise ValueError(
            f"{component_id} exceeds GLB float32 positional precision "
            f"(maximum coordinate error {max_error:.9g} m; allowed {allowed_error:.9g} m); "
            "rebase the model or use a local-coordinate representation"
        )








def _material(material_class: str, derived: bool) -> dict[str, Any]:
    red, green, blue = _COLOURS[material_class]
    alpha = _TRANSLUCENT_ALPHA if derived else 1.0
    material: dict[str, Any] = {
        "name": f"{material_class}{'-inferred' if derived else ''}",
        "pbrMetallicRoughness": {
            "baseColorFactor": [red, green, blue, alpha],
            "metallicFactor": 0.6 if material_class == "route" else 0.0,
            "roughnessFactor": 0.4 if material_class == "route" else 0.9,
        },
        "doubleSided": True,
    }
    if derived:
        material["alphaMode"] = "BLEND"
    return material


def _glass_material(alpha: float, name: str = _GLAZED_MATERIAL) -> dict[str, Any]:
    """The shared translucent glass material for glazed walls.

    One deterministic material for every glazed wall, whatever its provenance:
    a light blue-grey base colour, alpha 0.35 with ``alphaMode: "BLEND"`` so
    the wall reads as glass, ``doubleSided`` so it reads from both sides, and
    a non-metallic near-mirror finish (roughness 0.05).
    """

    return {
        "name": name,
        "pbrMetallicRoughness": {
            "baseColorFactor": [*_GLASS_COLOUR, alpha],
            "metallicFactor": 0.0,
            "roughnessFactor": _GLASS_ROUGHNESS,
        },
        "alphaMode": "BLEND",
        "doubleSided": True,
    }


def _glazed_outline_material(unlit: bool = False) -> dict[str, Any]:
    """The one shared opaque outline material for glazed walls.

    A darker blue than the glass so the glazing reads at whole-floor zoom:
    alpha 1 with ``alphaMode: "OPAQUE"``, unlit only when the file already
    carries ``KHR_materials_unlit``, otherwise plain PBR (issue #209).
    """

    red, green, blue = _GLAZED_OUTLINE_COLOUR
    material: dict[str, Any] = {
        "name": _GLAZED_OUTLINE_MATERIAL,
        "pbrMetallicRoughness": {
            "baseColorFactor": [red, green, blue, 1.0],
            "metallicFactor": 0.0,
            "roughnessFactor": 0.9,
        },
        "alphaMode": "OPAQUE",
        "doubleSided": True,
    }
    if unlit:
        material["extensions"] = {"KHR_materials_unlit": {}}
    return material


def _material_for_key(key: tuple[Any, ...], options: _DisplayOptions) -> dict[str, Any]:
    """Material for a sorted material key: plain, glazed, dimmed, emphasized or reference."""

    if key[0] == "dimmed":
        if key[1] == _GLAZED_MATERIAL:
            # A dimmed glazed wall stays glass: the caller's dimmed alpha
            # applies only when it is lower than the glass alpha, so dimming
            # can never present glazing more opaque than plain glass.
            return _glass_material(
                min(_GLASS_ALPHA, options.dimmed_alpha), f"{_GLAZED_MATERIAL}-dimmed"
            )
        return _dimmed_material(key[1], options)
    if key[0] == "emphasized":
        return _emphasized_material(key[1])
    if key[0] == "reference":
        return _reference_material(key[1], options)
    if key[0] == _GLAZED_MATERIAL:
        return _glass_material(_GLASS_ALPHA)
    if key[0] == _GLAZED_OUTLINE_MATERIAL:
        return _glazed_outline_material()
    return _material(key[0], key[1])


def _emphasized_material(material_class: str) -> dict[str, Any]:
    """Caller-supplied emphasis: the normal class colour, opaque, no BLEND.

    The caller decides which ids to emphasize; the exporter only refuses to
    fade them, so a plan-derived device whose mounting height is a rule still
    reads as new work in full colour. The material keeps the plain opaque
    style's colours and route finish and is named ``<class>-emphasized`` so
    the choice is visible in the viewer.
    """

    red, green, blue = _COLOURS[material_class]
    return {
        "name": f"{material_class}-emphasized",
        "pbrMetallicRoughness": {
            "baseColorFactor": [red, green, blue, 1.0],
            "metallicFactor": 0.6 if material_class == "route" else 0.0,
            "roughnessFactor": 0.4 if material_class == "route" else 0.9,
        },
        "doubleSided": True,
    }


def _dimmed_material(material_class: str, options: _DisplayOptions) -> dict[str, Any]:
    """Caller-supplied dimmed style: grey, translucent (BLEND), per class.

    The colour and alpha are the caller's ``dimmed_color``/``dimmed_alpha``
    parameters, so both the choice of what to dim and its look stay outside
    the exporter.
    """

    red, green, blue = options.dimmed_color
    return {
        "name": f"{material_class}-dimmed",
        "pbrMetallicRoughness": {
            "baseColorFactor": [red, green, blue, options.dimmed_alpha],
            "metallicFactor": 0.6 if material_class == "route" else 0.0,
            "roughnessFactor": 0.4 if material_class == "route" else 0.9,
        },
        "alphaMode": "BLEND",
        "doubleSided": True,
    }


def _reference_material(kind: str, options: _DisplayOptions) -> dict[str, Any]:
    """Translucent BLEND material for a labeled reference plane."""

    alpha = (
        options.reference_floor_alpha if kind == "floor"
        else options.reference_ceiling_alpha
    )
    return {
        "name": f"reference-{kind}",
        "pbrMetallicRoughness": {
            "baseColorFactor": [*_REFERENCE_PLANE_COLOUR, alpha],
            "metallicFactor": 0.0,
            "roughnessFactor": 0.9,
        },
        "alphaMode": "BLEND",
        "doubleSided": True,
    }


def _is_derived(provenance: tuple, attributes: dict[str, Any]) -> bool:
    """True when the geometry must not present itself as observed.

    An explicit ``inferred`` provenance derivation, or a ``proposed`` scope
    status, marks generated geometry. Absent values read as observed, matching
    the contract's rule that an unset derivation states nothing.
    """

    if any(record.derivation == "inferred" for record in provenance):
        return True
    return str(attributes.get("scope_status", "")) == "proposed"


def _derivation(provenance: tuple) -> str | list[str] | None:
    values = sorted({record.derivation for record in provenance if record.derivation})
    if not values:
        return None
    return values[0] if len(values) == 1 else values


def _extras(
    entity: Any, canonical_type: str, level_id: str | None, *,
    include_canonical_id: bool = True,
) -> dict[str, Any]:
    extras: dict[str, Any] = {"canonical_type": canonical_type}
    if include_canonical_id:
        extras["canonical_id"] = entity.id
    if level_id is not None:
        extras["level"] = level_id
    derivation = _derivation(entity.provenance)
    if derivation is not None:
        extras["derivation"] = derivation
    scope_status = entity.attributes.get("scope_status")
    if scope_status is not None:
        extras["scope_status"] = scope_status
    return extras


def _add_name(extras: dict[str, Any], entity: Any) -> None:
    """Carry a canonical entity's non-empty ``name`` into ``extras``.

    The name stays exactly as the model holds it — for walls, devices,
    equipment and routes — so a labeled route such as a low-voltage stub-up
    shows its label among Blender's custom properties.
    """

    if entity.name:
        extras["name"] = entity.name


def _route_extras(
    model: BuildingModel,
    route: Route,
    *,
    conductors_by_route: Mapping[str, list[dict[str, Any]]] | None = None,
    raceway_selections_by_route: Mapping[str, list[dict[str, Any]]] | None = None,
    raceway_outcomes_by_route: Mapping[str, list[dict[str, Any]]] | None = None,
    ports_by_id: Mapping[str, Any] | None = None,
    owner_levels: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    extras = _extras(
        route, route.route_type,
        _route_level_id(model, route, ports_by_id=ports_by_id, owner_levels=owner_levels),
        include_canonical_id=model.schema_version in SUPPORT_SCHEMA_VERSIONS,
    )
    extras["raceway"] = route.route_type
    extras["length_m"] = round(_polyline_length(route.centerline.points), 6)
    if route.nominal_diameter_m is not None:
        extras["nominal_diameter_m"] = route.nominal_diameter_m
    if conductors_by_route is not None:
        conductors = [dict(row) for row in conductors_by_route.get(route.id, ())]
    else:
        conductors = [
            {
                "id": conductor.id,
                "role": conductor.role,
                **({"size": conductor.size} if conductor.size else {}),
                "count": conductor.count,
            }
            for conductor in sorted(model.conductors, key=lambda item: item.id)
            if route.id in conductor.route_ids
        ]
    if conductors:
        extras["conductors"] = conductors
    if model.schema_version in RACEWAY_SCHEMA_VERSIONS:
        if raceway_selections_by_route is not None and raceway_outcomes_by_route is not None:
            extras["raceway_selections"] = list(raceway_selections_by_route.get(route.id, ()))
            extras["raceway_selection_outcomes"] = list(raceway_outcomes_by_route.get(route.id, ()))
        else:
            model_dict = model.to_dict()
            extras["raceway_selections"] = [s for s in model_dict["raceway_selections"] if s["route_id"] == route.id]
            extras["raceway_selection_outcomes"] = [o for o in model_dict["raceway_selection_outcomes"] if o["route_id"] == route.id]
    return extras


def _route_level_id(
    model: BuildingModel,
    route: Route,
    *,
    ports_by_id: Mapping[str, Any] | None = None,
    owner_levels: Mapping[str, str | None] | None = None,
) -> str | None:
    port = ports_by_id.get(route.start_port_id) if ports_by_id is not None else next((p for p in model.ports if p.id == route.start_port_id), None)
    if port is None:
        return None
    if owner_levels is not None:
        return owner_levels.get(port.owner_id)
    owner = next(
        (
            item
            for item in (*model.electrical_equipment, *model.electrical_devices, *model.electrical_boxes)
            if item.id == port.owner_id
        ),
        None,
    )
    return getattr(owner, "level_id", None)


def _horizontal_quad(
    min_x: float, min_y: float, max_x: float, max_y: float, z: float,
) -> list[tuple[float, float, float]]:
    """A horizontal rectangle at height ``z`` as two triangles (+Z up)."""

    corners = [
        (min_x, min_y, z),
        (max_x, min_y, z),
        (max_x, max_y, z),
        (min_x, max_y, z),
    ]
    return [corners[0], corners[1], corners[2], corners[0], corners[2], corners[3]]


def _level_plan_bbox(
    model: BuildingModel, level_id: str
) -> tuple[float, float, float, float] | None:
    """Plan bounding box ``(min_x, min_y, max_x, max_y)`` of a level's contents.

    Covers everything the export draws on the level: wall centerlines, slab
    and space footprints, device and equipment positions, and the centerline
    points of routes assigned to the level by the existing route-level helper.
    ``None`` when nothing is drawn on the level.
    """

    xs: list[float] = []
    ys: list[float] = []

    def take(x: float, y: float) -> None:
        xs.append(x)
        ys.append(y)

    for wall in model.walls:
        if wall.level_id == level_id:
            for point in wall.centerline.points:
                take(point.x, point.y)
    for slab in model.slabs:
        if slab.level_id == level_id:
            for point in slab.footprint.points:
                take(point.x, point.y)
    for space in model.spaces:
        if space.level_id == level_id:
            for point in space.footprint.points:
                take(point.x, point.y)
    for entity in (*model.electrical_devices, *model.electrical_equipment):
        if entity.level_id == level_id:
            take(entity.pose.position.x, entity.pose.position.y)
    for box in (*model.electrical_boxes, *model.support_components):
        if box.level_id != level_id:
            continue
        q = box.pose.rotation
        for vx, vy, vz in _local_box_vertices(box.size.x, box.size.y, box.size.z):
            # Rotate all envelope corners in canonical space before framing.
            tx = 2 * (q.y * vz - q.z * vy)
            ty = 2 * (q.z * vx - q.x * vz)
            tz = 2 * (q.x * vy - q.y * vx)
            take(box.pose.position.x + vx + q.w * tx + q.y * tz - q.z * ty,
                 box.pose.position.y + vy + q.w * ty + q.z * tx - q.x * tz)
    for route in model.routes:
        if _route_level_id(model, route) == level_id:
            for point in route.centerline.points:
                take(point.x, point.y)
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def _reference_plane_entries(
    model: BuildingModel, options: _DisplayOptions
) -> list[dict[str, Any]]:
    """Labeled floor and ceiling reference planes per level, never canonical.

    A level with no canonical slab gets a floor plane at its elevation; one
    with no canonical ceiling and a known height gets a ceiling plane at
    elevation + height — never a hard-coded height. Both span the level's
    plan bounding box plus the caller's margin, both carry their parameters
    in ``extras`` with ``canonical: false``, and nothing here flows back into
    the canonical model.
    """

    slab_levels = {slab.level_id for slab in model.slabs}
    ceiling_levels = {ceiling.level_id for ceiling in model.ceilings}
    entries: list[dict[str, Any]] = []
    for level in model.levels:
        bbox = _level_plan_bbox(model, level.id)
        if bbox is None:
            # Nothing is drawn on the level, so there is no extent to anchor
            # a plane to and no heights to read against it.
            continue
        min_x, min_y, max_x, max_y = bbox
        min_x -= options.reference_margin_m
        min_y -= options.reference_margin_m
        max_x += options.reference_margin_m
        max_y += options.reference_margin_m
        wants_floor = level.id not in slab_levels
        wants_ceiling = level.id not in ceiling_levels and level.height_m is not None
        if wants_floor:
            extras: dict[str, Any] = {
                "reference_plane": "floor",
                "canonical": False,
                "source": "level elevation_m",
                "extent": "plan bbox of the level's contents + margin",
                "margin_m": options.reference_margin_m,
                "alpha": options.reference_floor_alpha,
                "level_id": level.id,
                "level_confidence": level.confidence,
            }
            if not wants_ceiling and level.height_m is None:
                # The level height is unknown, so no ceiling plane can be
                # placed; the floor plane records why instead of inventing one.
                extras["ceiling"] = "no level height"
            entries.append({
                "name": f"reference:floor#{level.id}",
                "vertices": _horizontal_quad(
                    min_x, min_y, max_x, max_y, level.elevation_m
                ),
                "material_key": ("reference", "floor"),
                "extras": extras,
            })
        if wants_ceiling:
            entries.append({
                "name": f"reference:ceiling#{level.id}",
                "vertices": _horizontal_quad(
                    min_x, min_y, max_x, max_y,
                    level.elevation_m + level.height_m,
                ),
                "material_key": ("reference", "ceiling"),
                "extras": {
                    "reference_plane": "ceiling",
                    "canonical": False,
                    "source": "level elevation_m + height_m",
                    "extent": "plan bbox of the level's contents + margin",
                    "margin_m": options.reference_margin_m,
                    "alpha": options.reference_ceiling_alpha,
                    "level_id": level.id,
                    "level_confidence": level.confidence,
                },
            })
    return entries


_WIRE_GROUND_ROLES = frozenset({
    "ground", "equipment-ground", "equipment_ground", "grounding", "earth", "egc",
})
_WIRE_NEUTRAL_ROLES = frozenset({"neutral", "grounded", "grounded-conductor", "grounded_conductor"})
_WIRE_PHASE_ROLES = frozenset({"phase", "line", "hot", "ungrounded", "live"})


def _is_phase_role(token: str) -> bool:
    return token in _WIRE_PHASE_ROLES or (token.startswith("l") and token[1:].isdigit())


def _wire_material_class(role: str, phase_index: int | None) -> str:
    """Visual material class for a conductor role.

    A phase conductor cycles black/red/blue by its order among the phase
    conductors of its circuit; neutral, ground and everything else map to
    their convention colours. Role classification stays a display concern:
    the canonical role string travels unchanged in ``extras``.
    """

    token = role.strip().lower()
    if token in _WIRE_GROUND_ROLES:
        return "wire-ground"
    if token in _WIRE_NEUTRAL_ROLES:
        return "wire-neutral"
    if _is_phase_role(token) and phase_index is not None:
        return f"wire-phase-{phase_index % 3 + 1}"
    return "wire-unknown"


def _wire_node_name(conductor_id: str, route_id: str, index: int) -> str:
    """``conductor:<id>#route:<route_id>#<n>`` with scheme prefixes never doubled."""

    prefix = "" if conductor_id.startswith("conductor:") else "conductor:"
    return f"{prefix}{conductor_id}#route:{route_id.removeprefix('route:')}#{index}"


def _wire_entries(
    model: BuildingModel,
    dimmed_route_ids: frozenset[str] = frozenset(),
    *, curved_points=None,
) -> list[dict[str, Any]]:
    """One wire mesh per conductor per route it rides, bundled in the conduit.

    Layout is deterministic: the wires of one route are ordered by conductor
    id, then by the index within ``count``, and sit on a ring at half the
    remaining radius, perpendicular to each segment, so the bundle fits the
    conduit bore and no two wires land on the same spot. A route without a
    ``nominal_diameter_m`` still carries its wires, laid out in a fixed 5 mm
    bundle.

    A route the caller dims dims its wires with it: a ghosted conduit whose
    conductors stayed fully opaque would disclose one state while drawing
    another. With no dimmed ids every wire keeps its plain material, so the
    default export stays byte-identical.
    """

    curved_points = curved_points or {}
    from .curved_routes import sweep_vertices
    route_by_id = {route.id: route for route in model.routes}
    phase_seen: dict[str, int] = {}
    material_by_conductor: dict[str, str] = {}
    bundle: dict[str, list[tuple[str, int, Any]]] = {}
    for conductor in sorted(model.conductors, key=lambda item: item.id):
        token = conductor.role.strip().lower()
        phase_index = None
        if _is_phase_role(token):
            phase_index = phase_seen.get(conductor.circuit_id, 0)
            phase_seen[conductor.circuit_id] = phase_index + 1
        material_by_conductor[conductor.id] = _wire_material_class(conductor.role, phase_index)
        for route_id in dict.fromkeys(conductor.route_ids):
            route = route_by_id.get(route_id)
            if route is None:
                continue
            for index in range(conductor.count):
                bundle.setdefault(route_id, []).append((conductor.id, index, conductor))

    entries: list[dict[str, Any]] = []
    for route_id in sorted(bundle):
        wires = bundle[route_id]
        route = route_by_id[route_id]
        conduit_radius = (
            route.nominal_diameter_m / 2.0 if route.nominal_diameter_m is not None else None
        )
        max_offset = (
            conduit_radius - _WIRE_RADIUS_M if conduit_radius is not None
            else _WIRE_BUNDLE_RADIUS_M
        )
        max_offset = max(max_offset, 0.0)
        total = len(wires)
        for position, (conductor_id, index, conductor) in enumerate(wires):
            # One wire sits on the axis; several share a ring at half the
            # remaining radius, so every vertex stays inside the conduit.
            offset = 0.0 if total == 1 else max_offset / 2.0
            derivation = _derivation(conductor.provenance)
            extras: dict[str, Any] = {
                "circuit_id": conductor.circuit_id,
                "role": conductor.role,
                "route_id": route_id,
                "canonical_id": conductor.id,
            }
            if route_id in curved_points:
                extras["curved_preview"] = "follows caller-radius preview; not manufacturer or swept-clearance approval"
            if conductor.size:
                extras["size"] = conductor.size
            if derivation is not None:
                extras["derivation"] = derivation
            material_class = material_by_conductor[conductor.id]
            if route_id in dimmed_route_ids:
                material_key: tuple[Any, ...] = ("dimmed", material_class)
            else:
                material_key = (
                    material_class,
                    _is_derived(conductor.provenance, conductor.attributes),
                )
            entries.append({
                "name": _wire_node_name(conductor.id, route_id, index),
                "vertices": (sweep_vertices(curved_points[route_id], _WIRE_RADIUS_M, _CYLINDER_SIDES,
                            offset_m=offset, offset_angle=2.0*math.pi*position/total)
                             if route_id in curved_points else _wire_vertices(route, offset, 2.0 * math.pi * position / total)),
                "material_key": material_key,
                "extras": extras,
            })
    return entries


def _wire_vertices(
    route: Route, offset_radius: float, angle: float
) -> list[tuple[float, float, float]]:
    """Wire tube vertices following a route's centerline at a fixed offset."""

    cos_angle, sin_angle = math.cos(angle), math.sin(angle)
    vertices: list[tuple[float, float, float]] = []
    for start, end in zip(route.centerline.points, route.centerline.points[1:]):
        frame = _segment_frame(start, end)
        if frame is None:
            continue
        _dx, _dy, _dz, ux, uy, uz, vx, vy, vz = frame
        offset = (
            offset_radius * (cos_angle * ux + sin_angle * vx),
            offset_radius * (cos_angle * uy + sin_angle * vy),
            offset_radius * (cos_angle * uz + sin_angle * vz),
        )
        center_a = Point3(x=start.x + offset[0], y=start.y + offset[1], z=start.z + offset[2])
        center_b = Point3(x=end.x + offset[0], y=end.y + offset[1], z=end.z + offset[2])
        vertices.extend(_cylinder_vertices(center_a, center_b, _WIRE_RADIUS_M, _CYLINDER_SIDES))
    return vertices


def _device_class(device_type: str) -> str:
    token = device_type.lower()
    if token in _OUTLET_TYPES:
        return "outlet"
    if token in _LUMINAIRE_TYPES:
        return "luminaire"
    if token in _SWITCH_TYPES:
        return "switch"
    if token in _SENSOR_TYPES:
        return "sensor"
    if token in _PANEL_TYPES:
        return "panel"
    return "other"


def _device_colour_class(device_type: str) -> str:
    """Display material class of a device: geometry class, low-voltage teal.

    A colour choice only: geometry keeps coming from ``_device_class``, so a
    low-voltage device draws exactly the primitive it always drew, and the
    dimmed style (applied by the caller) wins over this colour.
    """

    token = device_type.lower()
    if token in _LOW_VOLTAGE_TYPES:
        return "low_voltage"
    return _device_class(token)


def _device_vertices(entity: Any, device_type: str) -> list[tuple[float, float, float]]:
    device_class = _device_class(device_type)
    size = getattr(entity, "size", None)
    if size is not None:
        # Canonical size wins over the class default, as an axis-aligned box
        # in the entity's local frame.
        return _local_box_vertices(size.x, size.y, size.z)
    if device_class == "luminaire":
        return _local_cylinder_vertices(
            _LUMINAIRE_RADIUS_M, _LUMINAIRE_HEIGHT_M, _CYLINDER_SIDES
        )
    if device_class == "sensor":
        return _local_cylinder_vertices(
            _SENSOR_RADIUS_M, _SENSOR_HEIGHT_M, _CYLINDER_SIDES
        )
    width, depth, height = _DEVICE_DEFAULTS[device_class]
    return _local_box_vertices(width, depth, height)


def _wall_height(
    wall: Wall, level_heights: dict[str, float | None]
) -> tuple[float | None, str]:
    """Canonical wall height in metres, plus where it came from.

    The wall's own ``height_m`` wins (source ``"wall"``). Without one, the
    wall's canonical ``Level`` height applies (source ``"level"``). With
    neither, the export keeps the historical flat strip (source ``"none"``)
    rather than inventing a default height.
    """

    if wall.height_m is not None:
        return wall.height_m, "wall"
    if level_heights.get(wall.level_id) is not None:
        return level_heights[wall.level_id], "level"
    return None, "none"


def _wall_vertices(
    wall: Wall,
    height_m: float | None,
    thickness_m: float | None = None,
) -> list[tuple[float, float, float]]:
    """Vertical prisms, one per centerline segment, of the canonical height.

    Each segment extrudes up from its own base — the lower of the segment's
    two endpoint heights — by the wall's canonical height (its own, else its
    level's). ``height_m`` of ``None`` keeps the historical flat strip.
    ``thickness_m`` overrides the drawn thickness for the issue #88 display
    option; ``None`` draws the wall's canonical ``thickness_m``.
    """

    vertices: list[tuple[float, float, float]] = []
    half = (wall.thickness_m if thickness_m is None else thickness_m) / 2.0
    for start, end in zip(wall.centerline.points, wall.centerline.points[1:]):
        dx, dy = end.x - start.x, end.y - start.y
        length = math.hypot(dx, dy)
        if length <= 1e-12:
            continue
        nx, ny = -dy / length * half, dx / length * half
        z_bottom = min(start.z, end.z)
        z_top = (z_bottom + height_m) if height_m is not None else z_bottom
        vertices.extend(
            _oriented_box_vertices(
                (start.x, start.y),
                (end.x, end.y),
                (nx, ny),
                z_bottom,
                z_top,
            )
        )
    return vertices


def _wall_outline_vertices(
    wall: Wall,
    height_m: float | None,
    thickness_m: float | None = None,
) -> list[tuple[float, float, float]]:
    """The wall prism's 12 edges as a line list: 24 vertices, 2 per edge.

    The same per-segment prism ``_wall_vertices`` builds — shared
    ``_prism_corners``, same base and height resolution — reduced to its
    bottom ring, top ring and verticals, so the outline always sits exactly
    on the wall mesh it makes readable (issue #209). Wall geometry itself is
    untouched. ``thickness_m`` overrides the drawn thickness for the issue
    #88 display option, so the outline follows a thickened wall's drawn
    corners; ``None`` draws the wall's canonical ``thickness_m``.
    """

    lines: list[tuple[float, float, float]] = []
    half = (wall.thickness_m if thickness_m is None else thickness_m) / 2.0
    for start, end in zip(wall.centerline.points, wall.centerline.points[1:]):
        dx, dy = end.x - start.x, end.y - start.y
        length = math.hypot(dx, dy)
        if length <= 1e-12:
            continue
        nx, ny = -dy / length * half, dx / length * half
        z_bottom = min(start.z, end.z)
        z_top = (z_bottom + height_m) if height_m is not None else z_bottom
        corners, top = _prism_corners(
            (start.x, start.y),
            (end.x, end.y),
            (nx, ny),
            z_bottom,
            z_top,
        )
        for index in range(4):
            nxt = (index + 1) % 4
            lines += [corners[index], corners[nxt]]  # bottom ring
            lines += [top[index], top[nxt]]  # top ring
            lines += [corners[index], top[index]]  # verticals
    return lines


def _prism_corners(
    a: tuple[float, float],
    b: tuple[float, float],
    normal: tuple[float, float],
    z_bottom: float,
    z_top: float,
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """Bottom and top corner rings of the box swept along plan segment ``a``-``b``.

    Shared by the wall triangle mesh and its opt-in line outline, so both are
    built from the literal same prism vertices.
    """

    ax, ay = a
    bx, by = b
    nx, ny = normal
    corners = [
        (ax + nx, ay + ny, z_bottom),
        (bx + nx, by + ny, z_bottom),
        (bx - nx, by - ny, z_bottom),
        (ax - nx, ay - ny, z_bottom),
    ]
    top = [(x, y, z_top) for x, y, _ in corners]
    return corners, top


def _oriented_box_vertices(
    a: tuple[float, float],
    b: tuple[float, float],
    normal: tuple[float, float],
    z_bottom: float,
    z_top: float,
) -> list[tuple[float, float, float]]:
    """Vertices of the box swept along plan segment ``a``-``b``."""

    corners, top = _prism_corners(a, b, normal, z_bottom, z_top)
    return [
        # bottom (facing down) and top (facing up)
        corners[0], corners[2], corners[1],
        corners[0], corners[3], corners[2],
        top[0], top[1], top[2],
        top[0], top[2], top[3],
        # sides
        corners[0], corners[1], top[1],
        corners[0], top[1], top[0],
        corners[1], corners[2], top[2],
        corners[1], top[2], top[1],
        corners[2], corners[3], top[3],
        corners[2], top[3], top[2],
        corners[3], corners[0], top[0],
        corners[3], top[0], top[3],
    ]


def _prism_vertices(
    points: tuple[Point3, ...],
    z_bottom: float,
    z_top: float,
) -> tuple[list[tuple[float, float, float]], str]:
    """Prism over a plan footprint; returns ``(vertices, triangulation)``.

    Convex footprints keep the vertex-0 fan exactly, so existing exports stay
    byte-identical. Non-convex footprints get deterministic ear clipping with
    the fan's cap winding (bottom faces down, top faces up); a keyhole ring
    that touches itself at a seam is split into simple sub-rings first and
    each floor-wound sub-ring is ear-clipped, while a split that isolates a
    hole behind a bridge seam is never filled. Degenerate or
    still-unclippable footprints fall back to the fan and report
    ``"fan-fallback"`` so the node can disclose it in ``extras``.
    """

    plan = [(point.x, point.y) for point in points]
    bottom = [(x, y, z_bottom) for x, y in plan]
    top = [(x, y, z_top) for x, y in plan]
    triangles: list[tuple[int, int, int]]
    if _plan_is_convex(plan):
        triangulation = "fan"
        triangles = [(0, index, index + 1) for index in range(1, len(plan) - 1)]
    else:
        ears = _plan_ear_triangles(plan)
        if ears is None:
            triangulation = "fan-fallback"
            triangles = [(0, index, index + 1) for index in range(1, len(plan) - 1)]
        else:
            triangulation = "ear-clip"
            triangles = ears
    vertices: list[tuple[float, float, float]] = []
    for first, second, third in triangles:
        # Same convention as ever: bottom faces down, top faces up.
        vertices += [bottom[first], bottom[third], bottom[second]]
        vertices += [top[first], top[second], top[third]]
    for index in range(len(plan)):
        nxt = (index + 1) % len(plan)
        vertices += [bottom[index], bottom[nxt], top[nxt]]
        vertices += [bottom[index], top[nxt], top[index]]
    return vertices, triangulation




def _local_cylinder_vertices(
    radius: float, height: float, sides: int
) -> list[tuple[float, float, float]]:
    """Z-axis cylinder centred on the local origin."""

    ring = [
        (radius * math.cos(2.0 * math.pi * i / sides),
         radius * math.sin(2.0 * math.pi * i / sides))
        for i in range(sides)
    ]
    bottom = [(x, y, -height / 2.0) for x, y in ring]
    top = [(x, y, height / 2.0) for x, y in ring]
    vertices: list[tuple[float, float, float]] = []
    for index in range(sides):
        nxt = (index + 1) % sides
        vertices += [
            bottom[index], bottom[nxt], top[nxt],
            bottom[index], top[nxt], top[index],
        ]
        # Cap fans from the first rim vertex keep every vertex on the rim,
        # so tube tests can measure axis distance exactly.
        vertices += [bottom[index], bottom[nxt], bottom[0]]
        vertices += [top[index], top[0], top[nxt]]
    return vertices


def _route_vertices(route: Route) -> list[tuple[float, float, float]]:
    radius = (
        route.nominal_diameter_m / 2.0
        if route.nominal_diameter_m is not None
        else _DEFAULT_ROUTE_DIAMETER_M / 2.0
    )
    vertices: list[tuple[float, float, float]] = []
    for start, end in zip(route.centerline.points, route.centerline.points[1:]):
        vertices.extend(_cylinder_vertices(start, end, radius, _CYLINDER_SIDES))
    return vertices


def _polyline_length(points: tuple[Point3, ...]) -> float:
    return math.fsum(
        math.dist((a.x, a.y, a.z), (b.x, b.y, b.z))
        for a, b in zip(points, points[1:])
    )


def _yup_point(point: Point3) -> list[float]:
    """Canonical +Z-up point to glTF +Y-up coordinates."""

    return [point.x, point.z, -point.y]


def _yup_vertex(
    vertex: tuple[float, float, float]
) -> tuple[float, float, float]:
    """Canonical +Z-up vertex to glTF +Y-up coordinates."""

    return (vertex[0], vertex[2], -vertex[1])


def _gltf_rotation(quaternion: Any) -> list[float] | None:
    """Canonical +Z-up rotation quaternion to glTF frame, or None if identity.

    The rotation matrix is conjugated into the glTF frame with the axis map
    ``(x, y, z) -> (x, z, -y)`` and converted back to a sign-canonicalized
    quaternion, following the same convention as the IFC adapter.
    """

    x, y, z, w = (float(quaternion.x), float(quaternion.y),
                  float(quaternion.z), float(quaternion.w))
    matrix = [
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ]
    # (x, y, z) -> (x, z, -y) conjugation: rows (r0, r2, -r1), then columns
    # in the same pattern.
    gltf = [
        [matrix[0][0], matrix[0][2], -matrix[0][1]],
        [matrix[2][0], matrix[2][2], -matrix[2][1]],
        [-matrix[1][0], -matrix[1][2], matrix[1][1]],
    ]
    trace = gltf[0][0] + gltf[1][1] + gltf[2][2]
    if trace > 0.0:
        s = math.sqrt(trace + 1.0) * 2.0
        qw = 0.25 * s
        qx = (gltf[2][1] - gltf[1][2]) / s
        qy = (gltf[0][2] - gltf[2][0]) / s
        qz = (gltf[1][0] - gltf[0][1]) / s
    elif gltf[0][0] > gltf[1][1] and gltf[0][0] > gltf[2][2]:
        s = math.sqrt(1.0 + gltf[0][0] - gltf[1][1] - gltf[2][2]) * 2.0
        qw = (gltf[2][1] - gltf[1][2]) / s
        qx = 0.25 * s
        qy = (gltf[0][1] + gltf[1][0]) / s
        qz = (gltf[0][2] + gltf[2][0]) / s
    elif gltf[1][1] > gltf[2][2]:
        s = math.sqrt(1.0 + gltf[1][1] - gltf[0][0] - gltf[2][2]) * 2.0
        qw = (gltf[0][2] - gltf[2][0]) / s
        qx = (gltf[0][1] + gltf[1][0]) / s
        qy = 0.25 * s
        qz = (gltf[1][2] + gltf[2][1]) / s
    else:
        s = math.sqrt(1.0 + gltf[2][2] - gltf[0][0] - gltf[1][1]) * 2.0
        qw = (gltf[1][0] - gltf[0][1]) / s
        qx = (gltf[0][2] + gltf[2][0]) / s
        qy = (gltf[1][2] + gltf[2][1]) / s
        qz = 0.25 * s
    values = [qx, qy, qz, qw]
    norm = math.sqrt(sum(value * value for value in values))
    if norm <= 1e-12:
        return None
    values = [value / norm for value in values]
    if values[3] < 0.0:
        values = [-value for value in values]
    if all(abs(value) <= 1e-12 for value in values[:3]) and abs(values[3] - 1.0) <= 1e-9:
        return None
    return values


def _pack_positions(
    vertices: list[tuple[float, float, float]],
) -> tuple[bytes, list[float], list[float]]:
    """Pack triangle-soup vertices as float32 VEC3 data with min/max.

    Vertices arrive in canonical +Z-up coordinates and are converted to the
    glTF +Y-up frame here, so every geometry builder can stay canonical.
    """

    packed = struct.pack(f"<{len(vertices) * 3}f", *(
        component for vertex in vertices for component in _yup_vertex(vertex)
    ))
    quantized = [
        struct.unpack("<f", struct.pack("<f", component))[0]
        for vertex in vertices
        for component in _yup_vertex(vertex)
    ]
    minimum = [
        min(quantized[index::3]) for index in range(3)
    ]
    maximum = [
        max(quantized[index::3]) for index in range(3)
    ]
    return packed, minimum, maximum
