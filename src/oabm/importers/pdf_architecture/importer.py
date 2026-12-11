"""Deterministic architectural-PDF to canonical-model importer.

The importer is deliberately conservative.  It promotes source observations only
when scale, registration, semantic identity, and the contract-required 3D values
can be supported.  Unresolved facts are retained as explicit diagnostics in the
canonical model's source-specific attributes rather than guessed.
"""

from __future__ import annotations

import bisect
import math
import re

_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_CONSTRUCTION_PLANS_RE = re.compile(r"\bCONSTRUCTION\s+PLANS?\b")
_CONSTRUCTION_OR_PRICING_PLANS_RE = re.compile(r"\b(?:CONSTRUCTION|PRICING)\s+PLANS?\b")
_ARCH_SHEET_INLINE_RE = re.compile(r"\bA[-.]?\d")
_ARCH_SHEET_LEADING_RE = re.compile(r"(?:^|\s)A[-.]?\d")
_SHEET_CODE_FULL_RE = re.compile(r"[A-Z]{1,3}[-.]?\d+(?:[.-]\d+)*")
_PP_SHEET_CODE_RE = re.compile(r"PP[-.]?\d+(?:[.-]\d+)*")
_TITLE_REFERENCE_RE = re.compile(r"\b(?:SEE|REFER|REFERENCE|REFERENCES)\b")
_ELECTRICAL_PLAN_TITLE_RE = re.compile(r"\b(?:ELECTRICAL|POWER|LIGHTING)\b.*\bPLANS?\b")
_FLOOR_PLAN_TITLE_RE = re.compile(r"\bFLOOR\s+PLANS?\b")
_FRAMING_GRADING_PLAN_RE = re.compile(r"\b(?:FRAMING|GRADING|DRAINAGE)\s+PLANS?\b")
_COVER_OR_NOTES_TITLE_RE = re.compile(
    r"(?:COVER(?: SHEET| PAGE)?|(?:DRAWING|SHEET) INDEX|INDEX(?: SHEET)?|"
    r"(?:(?:GENERAL|STRUCTURAL|ELECTRICAL|ARCHITECTURAL) )?NOTES?|"
    r"WALL PARTITION TYPES(?: EXTERIOR)?(?: INTERIOR)?)"
)
_OTHER_ARCH_TITLE_RE = re.compile(r"\b(?:DETAILS?|MILLWORK|ELEVATIONS?|SECTIONS?|SCHEDULES?)\b")
_DRAWING_TITLE_LABEL_RE = re.compile(r"(?:DRAWING TITLE|SHEET TITLE|SHEET NAME)\s*:?")
_SHEET_NO_LABEL_RE = re.compile(r"(?:SHEET NO|SHEET NUMBER)\s*:?")
_NTS_WORD_RE = re.compile(r"\bNTS\b")
_NUMERIC_MM_LABEL_RE = re.compile(r"[+-]?\d{4,5}(?:\.\d+)?(?:\s*MM)?", re.IGNORECASE)
_ARC_EXCLUSION_TEXT_RE = re.compile(
    r"\b(?:LEGEND|WALL TYPES?|SYMBOLS?|RADIUS|DIAMETER)\b", re.IGNORECASE
)
_RADIUS_OR_DIAMETER_RE = re.compile(r"\b(?:RADIUS|DIAMETER)\b", re.IGNORECASE)
_DOOR_OR_WINDOW_PREFIX_RE = re.compile(r"^(DOOR|WINDOW)\b(.*)$", re.IGNORECASE)
_DIM_X_SEP_RE = re.compile(r"\s+[X×]\s+", re.IGNORECASE)

from dataclasses import dataclass, field, replace
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterable

from oabm.model import (
    DERIVATION_INFERRED,
    DERIVATION_OBSERVED,
    DERIVATION_USER,
    BuildingModel,
    Ceiling,
    CoordinateSystem,
    Level,
    Opening,
    Point3,
    Polygon3D,
    Polyline3D,
    Pose,
    Provenance,
    Quaternion,
    Size3,
    Slab,
    Space,
    Wall,
    stable_id,
)

from .fill_paint import wall_fill_paint, wall_geometry_page
from .adjacent_grids import adjacent_grid_proposal
from .curved_walls import arc_pairs
from .section_datums import section_floor_datums
from .drawing_regions import (
    DrawingRegionSplit,
    RegionEvidence,
    SourceDrawingRegion,
    signatures_repeat,
    split_drawing_regions,
)
from .extract import (
    _is_wall_pattern_layer,
    _is_wall_source_layer,
    _rect_edge_segments,
    _wall_layer_rects,
    extract_pdf,
)
from .layered_rooms import (
    LayeredRoomRegion,
    LayeredRoomSeed,
    find_layered_room_regions,
    has_multiple_wall_regions,
)
from .types import (
    ImportOptions,
    LevelOverride,
    PdfDocumentObservation,
    PdfLineObservation,
    PdfPageObservation,
    PdfRectObservation,
    PdfTextObservation,
    RegistrationHint,
    ScaleOverride,
)
from .wall_registration import (
    DEFAULT_WALL_MATCH_OPTIONS,
    MatchSegment,
    WallMatch,
    composed_frame,
    placements_agree,
    register_walls,
    segments_from_evidence,
)

_INCH_M = 0.0254
_PT_PER_INCH = 72.0
_VECTOR_AXIS_TOLERANCE_PT = 0.05
_DEFAULT_GEOMETRIC_WALL_HEIGHT_M = 2.7432
_WALL_ID_ROUND_DIGITS = 4
_SHEET_GEOMETRY_REGISTRATION_CONFIDENCE = 0.40
_STRONG_TITLE_BLOCK_RE = re.compile(
    r"^(?:SHEET|DRAWING|PROJECT|TITLE|DATE|DRAWN(?:\s+BY)?|CHECKED(?:\s+BY)?|REVISION|REV|ISSUE)\b",
    re.IGNORECASE,
)
_EXPLICIT_ROOM_LABEL_RE = re.compile(
    r"^(?:ROOM|SPACE)\s*[:#-]?\s*(.+)$",
    re.IGNORECASE,
)
_KEYNOTE_RE = re.compile(
    r"^(?:KEY\s*NOTES?|KEYNOTES?|GENERAL\s+NOTES?|NOTES?)\b",
    re.IGNORECASE,
)
_TITLE_BLOCK_PATTERNS = (
    re.compile(
        r"\b(?:FLOOR|DIMENSION|PARTITION|FINISH|DEMOLITION|"
        r"REFLECTED\s+CEILING|LIFE\s+SAFETY|ENLARGED|KEY|SITE|ROOF|CODE)\s+PLAN\b",
        re.IGNORECASE,
    ),
    re.compile(r"^SCALE\b", re.IGNORECASE),
    re.compile(r"^(?:LEVEL|ELEVATION)\s*:", re.IGNORECASE),
    re.compile(
        r"^(?:SHEET|DRAWING|PROJECT|TITLE|DATE|DRAWN(?:\s+BY)?|"
        r"CHECKED(?:\s+BY)?|REVISIONS?|REV|ISSUE|AUTHOR|AS\s+INDICATED|"
        r"DRAFT\s*:?|CONSTRUCTION\s+DOC(?:S|UMENTS)?|PERMIT\s+SET|"
        r"(?:NOT\s+)?FOR\s+(?:PERMIT|CONST(?:RUCTION)?))\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}\b"),
    re.compile(
        r"\b(?:CONFIDENTIAL|INTELLECTUAL\s+PROP(?:ERTY)?|COPYRIGHT|REPRODUCTION)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:DESCRIPTION|NORTH|(?:TRUE|PLAN)\s+NORTH|PLAN|ARCHITECTURE|V\.?\s*I\.?\s*F\.?)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:NEW|EXISTING|DEMO(?:LITION)?)\s+WALLS?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:LLC|LLP|PLLC|INC|CORP)\.?$",
        re.IGNORECASE,
    ),
)
_ROOM_NUMBER_RE = re.compile(
    r"^(?:\d+[A-Z]?|[A-Z]{1,4}[-.]?\d+[A-Z0-9.-]*)$",
    re.IGNORECASE,
)
_LEADER_TAG_RE = re.compile(
    r"^(?:\d{1,4}[A-Z]?|[A-Z]{1,4}[-.]?\d{0,4})$",
    re.IGNORECASE,
)
# Sheet identifiers such as C4.7 or E5.2: optional discipline letter(s), then a
# dotted numeric subset. Room numbers ("214", "A102") carry no such dot.
_SHEET_NUMBER_RE = re.compile(r"^(?:[A-Z]{1,2}[-.]?)?\d+\.\d+(?:[A-Z])?$", re.IGNORECASE)
# Printed scale ratios ("1:100", "1/100") and inch-equals scale strings.
_SCALE_STRING_RE = re.compile(r"^(?:\d+\s*[:/]\s*\d+|\d+(?:/\d+)?\"?\s*=\s*\S+)$")
# Numbered general-note entries: "1." or "2)" followed by sentence text.
_NOTE_NUMBER_PREFIX_RE = re.compile(r"^\d{1,2}[.)]\s+\S")
# Two-digit bare numbers are kept only to pair with a nearby room name; alone
# they are keynote or detail digits, not rooms.
_SHORT_BARE_NUMBER_RE = re.compile(r"^\d{2}$")
_ROOM_NOTE_MAX_WORDS = 6
_ROOM_LABEL_AMBIGUITY_MARGIN = 0.06


@dataclass(frozen=True, slots=True)
class SheetClassification:
    kind: str
    confidence: float
    architectural_score: int
    electrical_score: int


@dataclass(frozen=True, slots=True)
class _Scale:
    meters_per_point: float
    confidence: float
    method: str
    source_text: str | None
    source_element_id: str | None = None


@dataclass(frozen=True, slots=True)
class _Transform2D:
    meters_per_point: float
    rotation_radians: float
    tx_m: float
    ty_m: float
    method: str
    confidence: float

    def apply(self, point_pt: tuple[float, float]) -> tuple[float, float]:
        x = point_pt[0] * self.meters_per_point
        y = point_pt[1] * self.meters_per_point
        c = math.cos(self.rotation_radians)
        s = math.sin(self.rotation_radians)
        return (c * x - s * y + self.tx_m, s * x + c * y + self.ty_m)


@dataclass(frozen=True, slots=True)
class _Measurement:
    value_m: float
    confidence: float
    priority: int
    method: str
    page_number: int
    source_text: str | None = None
    source_element_id: str | None = None
    # True when the value is the importer's assumed default rather than
    # something printed on the sheet. It rides on the measurement so the flag
    # survives whole-measurement reconciliation (a winning evidence value
    # clears it, a default that wins keeps it) and so every entity that
    # inherits the height can restate it as scoped inferred provenance.
    assumed_default: bool = False
    source_evidence: tuple[tuple[int, str, str], ...] = ()
    # Caller-selected fallback is still an assumption, not a printed height.
    caller_default: bool = False
    user_height_override: bool = False


@dataclass(frozen=True, slots=True)
class _LevelInfo:
    anchor: str
    name: str
    elevation: _Measurement
    height: _Measurement | None

    @property
    def elevation_m(self) -> float:
        return self.elevation.value_m

    @property
    def height_m(self) -> float | None:
        return self.height.value_m if self.height is not None else None

    @property
    def elevation_confidence(self) -> float:
        return self.elevation.confidence

    @property
    def height_confidence(self) -> float | None:
        return self.height.confidence if self.height is not None else None


@dataclass(frozen=True, slots=True)
class _RoomLabel:
    observation: PdfTextObservation
    name: str
    anchor: str
    usage: str | None
    confidence: float
    source_observations: tuple[PdfTextObservation, ...] = ()
    room_number_pattern: bool = False
    # Short bare numbers stay eligible only to pair with a nearby room name;
    # they are dropped before they can stand alone as a room.
    pairing_only: bool = False
    selection_provenance: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class _ShellBoundary:
    bbox_pt: tuple[float, float, float, float]
    source_element_ids: tuple[str, ...]
    source_kind: str

    @property
    def element_id(self) -> str:
        return "+".join(self.source_element_ids)

    @property
    def width_pt(self) -> float:
        return self.bbox_pt[2] - self.bbox_pt[0]

    @property
    def height_pt(self) -> float:
        return self.bbox_pt[3] - self.bbox_pt[1]


@dataclass(frozen=True, slots=True)
class _Shell:
    outer: _ShellBoundary
    inner: _ShellBoundary
    room: _RoomLabel
    thickness_x_m: float
    thickness_y_m: float
    geometry_confidence: float = 1.0
    recognition_method: str = "paired_vector_rectangles"


@dataclass(frozen=True, slots=True)
class _WallContext:
    wall: Wall
    page_number: int
    room_anchor: str | None
    source_side: str | None


@dataclass(frozen=True, slots=True)
class _WallFaceRun:
    start_pt: tuple[float, float]
    end_pt: tuple[float, float]
    source_element_ids: tuple[str, ...]
    primitive_families: tuple[str, ...]
    dashed: bool
    filled: bool


@dataclass(frozen=True, slots=True)
class _WallFacePair:
    start_pt: tuple[float, float]
    end_pt: tuple[float, float]
    thickness_m: float
    source_element_ids: tuple[str, ...]
    primitive_families: tuple[str, ...]
    dashed: bool
    junction_supported: bool
    geometry_anchor: str
    body_junction_supported: bool = False


@dataclass(frozen=True, slots=True)
class _PocheStripLeg:
    """One rectangular leg split from filled wall-poché strip polygons."""

    start_pt: tuple[float, float]
    end_pt: tuple[float, float]
    thickness_m: float
    length_m: float
    element_ids: tuple[str, ...]
    source_layers: tuple[str, ...]
    dashed: bool
    polygon_leg_count: int
    triangle_count: int = 0
    orthogonal_fit_error_pt: float = 0.0


@dataclass(frozen=True, slots=True)
class _PocheTrianglePiece:
    """One poché fill rebuilt from a connected set of triangles.

    Triangles are unioned through identical shared edges, so pieces that
    only touch at a point or at a T-vertex stay separate.  ``outline_keys``
    are the edges exactly one of the piece's triangles uses; ``interior_keys``
    (shared diagonals and seams) are used by two.
    """

    edge_keys: tuple[tuple[tuple[float, float], tuple[float, float]], ...]
    outline_keys: tuple[tuple[tuple[float, float], tuple[float, float]], ...]
    interior_keys: tuple[tuple[tuple[float, float], tuple[float, float]], ...]
    triangle_count: int


@dataclass(frozen=True, slots=True)
class _PochePieceStats:
    """Page-level counts for triangulated poché reconstruction."""

    triangle_count: int = 0
    piece_count: int = 0
    piece_accepted_count: int = 0
    piece_not_simple_count: int = 0
    junction_fill_count: int = 0


@dataclass(frozen=True, slots=True)
class _PocheEdgeRun:
    """One straight run of poché polygon boundary, canonicalized."""

    start_pt: tuple[float, float]
    end_pt: tuple[float, float]
    element_ids: tuple[str, ...]


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def _anchor(value: str) -> str:
    token = _SLUG_NON_ALNUM_RE.sub("-", value.lower()).strip("-")
    return token or "unnamed"


_SHEET_ANCHOR_RE = re.compile(r"\b([A-Z]{1,3}\d+(?:[.-]\d+)*)\b", re.IGNORECASE)
_SHEET_ANCHOR_HYPHEN_RE = re.compile(r"\b([A-Z]{1,3}-\d+(?:[.-]\d+)*(?:\s+[A-Z])?)\b", re.IGNORECASE)


def _sheet_anchor(page: PdfPageObservation) -> str | None:
    """Return a stable sheet identifier when one is explicitly printed."""

    pattern = _SHEET_ANCHOR_RE
    for observation in page.texts:
        match = pattern.search(_clean_text(observation.text))
        if match:
            return _anchor(match.group(1))
    # Some title blocks print the discipline and number with a hyphen
    # (A-110). Keep the legacy match above first so established IDs do not
    # change on sheets that already supplied an anchor.
    hyphenated = _SHEET_ANCHOR_HYPHEN_RE
    for observation in page.texts:
        match = hyphenated.search(_clean_text(observation.text))
        if match:
            return _anchor(match.group(1))
    return None


def _number(value: str) -> float:
    value = _clean_text(value)
    if " " in value and "/" in value:
        whole, fraction = value.split(" ", 1)
        return float(whole) + _number(fraction)
    if "/" in value:
        numerator, denominator = value.split("/", 1)
        return float(numerator) / float(denominator)
    return float(value)


_NUM = r"(?:\d+(?:\.\d+)?|\d+\s+\d+/\d+|\d+/\d+)"
_DIM_RE = re.compile(
    rf"(?:(?P<feet>{_NUM})\s*['′]\s*(?:-\s*(?P<inches>{_NUM})\s*[\"″])?|(?P<only_inches>{_NUM})\s*[\"″])",
    re.IGNORECASE,
)


def _find_dimension(text: str) -> tuple[float, tuple[int, int]] | None:
    match = _DIM_RE.search(text)
    if not match:
        return None
    try:
        feet = _number(match.group("feet")) if match.group("feet") else 0.0
        inches = _number(match.group("inches")) if match.group("inches") else 0.0
        if match.group("only_inches"):
            inches = _number(match.group("only_inches"))
        metres = (feet * 12.0 + inches) * _INCH_M
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    if not math.isfinite(metres):
        return None
    return metres, match.span()


# Plan drawings that are not floor plans. Their titles alone never make a sheet
# a floor plan: a site or roof plan carries no building level, and taking one
# as the first plan page would give it the project datum and XY origin.
_NON_FLOOR_PLAN_TITLE_RE = re.compile(r"\b(?:SITE|PLOT|VICINITY|ROOF)\s+PLANS?\b")


def _construction_title_and_sheet_mark(page: PdfPageObservation) -> bool:
    titles = any(
        _CONSTRUCTION_PLANS_RE.search(_clean_text(item.text).upper())
        and item.center_pt[1] <= 0.25 * page.height_pt
        for item in page.texts
    )
    sheet_mark = any(
        _ARCH_SHEET_INLINE_RE.search(_clean_text(item.text).upper())
        and item.center_pt[0] >= 0.75 * page.width_pt
        and item.center_pt[1] <= 0.25 * page.height_pt
        for item in page.texts
    )
    if titles and sheet_mark:
        return True
    # A combined pricing sheet can carry electrical legends alongside its
    # architectural construction drawing. Require its explicit title-block
    # role and construction legend; a pricing note on an E sheet is not enough.
    title_block_marks = {
        _clean_text(item.text).upper() for item in page.texts
        if _SHEET_CODE_FULL_RE.fullmatch(_clean_text(item.text).upper())
        and item.center_pt[0] >= 0.75 * page.width_pt
        and item.center_pt[1] <= 0.25 * page.height_pt
    }
    return (
        _explicit_drawing_title(page) == "PRICING PLAN"
        and any(_clean_text(item.text).upper() == "CONSTRUCTION LEGEND"
                for item in page.texts)
        and len(title_block_marks) == 1
        and any(_PP_SHEET_CODE_RE.fullmatch(mark) for mark in title_block_marks)
    )


def _explicit_drawing_role(title: str | None) -> str | None:
    """Interpret the drawing's own title, never a cross-reference in its notes."""
    if title is None:
        return None
    title = title.replace("_", " ")
    if _TITLE_REFERENCE_RE.search(title):
        return None
    if _ELECTRICAL_PLAN_TITLE_RE.search(title):
        return "electrical"
    # A named floor-plan component can share a sheet with a separate roof,
    # site or detail drawing. Keep those sheets for region-level handling.
    # FLOOR FRAMING PLAN does not contain an independent FLOOR PLAN component.
    if _FLOOR_PLAN_TITLE_RE.search(title):
        return "architectural_plan"
    if (_NON_FLOOR_PLAN_TITLE_RE.search(title)
            or _FRAMING_GRADING_PLAN_RE.search(title)
            or _COVER_OR_NOTES_TITLE_RE.fullmatch(title)):
        return "other"
    if _OTHER_ARCH_TITLE_RE.search(title):
        return "other"
    if _FLOOR_TITLE_RE.fullmatch(title):
        return "architectural_plan"
    return None


def classify_page(page: PdfPageObservation) -> SheetClassification:
    drawing_title = _explicit_drawing_title(page)
    drawing_role = _explicit_drawing_role(drawing_title)
    if drawing_role == "other":
        return SheetClassification("other", 0.95, 0, 0)
    text = "\n".join(item.text.upper() for item in page.texts)
    architectural_score = 0
    electrical_score = 0
    for phrase, weight in (
        ("FLOOR PLAN", 5),
        ("ARCHITECTURAL", 4),
        ("REFLECTED CEILING", 2),
        ("ROOM", 1),
        ("LEVEL", 1),
    ):
        if phrase in text:
            architectural_score += weight
    if _ARCH_SHEET_LEADING_RE.search(text):
        architectural_score += 2
    for phrase, weight in (
        ("ELECTRICAL", 6),
        ("POWER PLAN", 5),
        ("LIGHTING PLAN", 5),
        ("PANEL SCHEDULE", 5),
        ("ONE-LINE", 4),
        ("SINGLE LINE", 4),
    ):
        if phrase in text:
            electrical_score += weight

    if drawing_role is not None:
        return SheetClassification(drawing_role, 0.95, architectural_score, electrical_score)

    # A-series construction plans often carry an electrical coordination note
    # or a power-plan reference in their legend. Treat the drawing title and
    # substantial plan vectors as evidence of the sheet's own discipline;
    # incidental note text must not turn its wall geometry into an E sheet.
    if _construction_title_and_sheet_mark(page):
        substantial = [
            line for line in page.lines
            if math.dist(line.start_pt, line.end_pt) >= 0.02 * min(page.width_pt, page.height_pt)
            and max(line.start_pt[0], line.end_pt[0]) < 0.90 * page.width_pt
            and max(line.start_pt[1], line.end_pt[1]) < 0.90 * page.height_pt
        ]
        if len(substantial) >= 8:
            xs = [point[0] for line in substantial for point in (line.start_pt, line.end_pt)]
            ys = [point[1] for line in substantial for point in (line.start_pt, line.end_pt)]
            if max(xs) - min(xs) >= 0.15 * page.width_pt and max(ys) - min(ys) >= 0.15 * page.height_pt:
                return SheetClassification("architectural_plan", 0.85, architectural_score, electrical_score)

    if electrical_score >= 5 and electrical_score > architectural_score:
        confidence = min(1.0, 0.65 + 0.04 * (electrical_score - architectural_score))
        return SheetClassification("electrical", confidence, architectural_score, electrical_score)
    if architectural_score >= 5:
        confidence = min(1.0, 0.7 + 0.03 * architectural_score)
        return SheetClassification("architectural_plan", confidence, architectural_score, electrical_score)
    if "PLAN" in _NON_FLOOR_PLAN_TITLE_RE.sub(" ", text) and architectural_score > electrical_score:
        return SheetClassification("architectural_plan", 0.6, architectural_score, electrical_score)
    return SheetClassification("other", 0.5, architectural_score, electrical_score)


def _explicit_drawing_title(
    page: PdfPageObservation, *, evidence: dict[str, object] | None = None,
) -> str | None:
    """Read a ruled title-block drawing title when the source provides one."""

    markers = [
        item for item in page.texts
        if _DRAWING_TITLE_LABEL_RE.fullmatch(_clean_text(item.text).upper())
        and item.center_pt[0] >= 0.70 * page.width_pt
        and item.center_pt[1] <= 0.30 * page.height_pt
    ]
    if not markers:
        return _unlabeled_ruled_drawing_title(page, evidence=evidence)
    if len(markers) != 1:
        return None
    marker = markers[0]
    local_left = max(0.70 * page.width_pt, marker.bbox_pt[0] - 2 * (marker.font_size_pt or 0))
    sheet_markers = [
        item for item in page.texts
        if _SHEET_NO_LABEL_RE.fullmatch(_clean_text(item.text).upper())
        and item.center_pt[0] >= local_left
        and item.center_pt[1] < marker.center_pt[1]
    ]
    lower_y = max(
        (item.center_pt[1] for item in sheet_markers),
        default=marker.center_pt[1] - 90.0,
    )
    title_lines = [
        item for item in page.texts
        if item.element_id != marker.element_id
        and item.center_pt[0] >= local_left
        and lower_y < item.center_pt[1] < marker.center_pt[1]
    ]
    if not title_lines:
        return None
    # The title compartment can also contain small-print disclaimers. Those
    # words describe use of the sheet, not its drawing role. Retain the largest
    # observed type only when the font evidence clearly separates two sizes;
    # absent font evidence keeps the legacy conservative combined text.
    sizes = [item.font_size_pt for item in title_lines if item.font_size_pt is not None]
    if len(sizes) == len(title_lines) and max(sizes) >= 1.5 * min(sizes):
        title_lines = [item for item in title_lines
                       if item.font_size_pt >= 0.9 * max(sizes)]
    if evidence is not None:
        evidence.update({
            "method": "labeled_title_compartment",
            "title_label_source_element_id": marker.element_id,
            "sheet_label_source_element_ids": sorted(item.element_id for item in sheet_markers),
            "source_element_ids": sorted(item.element_id for item in title_lines),
            "source_texts": [item.text for item in title_lines],
        })
    return " ".join(
        _clean_text(item.text).upper()
        for item in sorted(title_lines, key=lambda value: (-value.center_pt[1], value.center_pt[0]))
    )


def _unlabeled_ruled_drawing_title(
    page: PdfPageObservation, *, evidence: dict[str, object] | None = None,
) -> str | None:
    """Read an unlabeled title only in a ruled compartment above a sheet mark.

    Sheet identity anchors the compartment; its prefix never supplies a role.
    Require one large printed mark, a local spanning rule, and known title
    fonts. Missing/competing anchors leave the title unresolved.
    """
    marks = [item for item in page.texts
             if _SHEET_CODE_FULL_RE.fullmatch(_clean_text(item.text).upper())
             and item.center_pt[0] >= .85 * page.width_pt
             and item.center_pt[1] <= .15 * page.height_pt
             and item.font_size_pt is not None]
    if len(marks) != 1:
        return None
    mark = marks[0]
    rules = [line for line in page.lines
             if abs(line.start_pt[1] - line.end_pt[1]) <= _VECTOR_AXIS_TOLERANCE_PT
             and min(line.start_pt[0], line.end_pt[0]) >= .70 * page.width_pt
             and min(line.start_pt[0], line.end_pt[0]) <= mark.center_pt[0]
             <= max(line.start_pt[0], line.end_pt[0])
             and abs(line.end_pt[0] - line.start_pt[0]) >= .04 * page.width_pt
             and mark.bbox_pt[3] < line.start_pt[1]
             <= mark.center_pt[1] + .15 * page.height_pt]
    if not rules:
        return None
    # The first rule can be the *bottom* of a title cell, leaving an empty
    # gap above the sheet number. Inspect bounded adjacent cells; competing
    # occupied cells remain unresolved instead of selecting by sheet prefix.
    rule_levels = sorted({line.start_pt[1] for line in rules})
    cells = []
    bottom = mark.bbox_pt[3]
    for top in rule_levels:
        top_rules = [line for line in rules if abs(line.start_pt[1] - top) <= _VECTOR_AXIS_TOLERANCE_PT]
        left = min(min(line.start_pt[0], line.end_pt[0]) for line in top_rules)
        right = max(max(line.start_pt[0], line.end_pt[0]) for line in top_rules)
        cell_lines = [item for item in page.texts if item.element_id != mark.element_id
                      and left <= item.center_pt[0] <= right
                      and bottom < item.center_pt[1] < top]
        if cell_lines:
            cells.append((cell_lines, top_rules))
        bottom = top
    if len(cells) != 1:
        return None
    lines, rules = cells[0]
    if not lines or any(item.font_size_pt is None for item in lines):
        return None
    largest = max(item.font_size_pt for item in lines)
    if mark.font_size_pt < 1.5 * largest:
        return None
    if largest >= 1.5 * min(item.font_size_pt for item in lines):
        lines = [item for item in lines if item.font_size_pt >= .9 * largest]
    lines.sort(key=lambda item: (-item.center_pt[1], item.center_pt[0]))
    if evidence is not None:
        evidence.update({
            "method": "ruled_title_compartment_above_sheet_mark",
            "sheet_mark_source_element_id": mark.element_id,
            "rule_source_element_ids": sorted(line.element_id for line in rules),
            "source_element_ids": sorted(item.element_id for item in lines),
            "source_texts": [item.text for item in lines],
        })
    return " ".join(_clean_text(item.text).upper() for item in lines)


_SCALE_NUMBER = r"[+-]?(?:\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)"
_IMPERIAL_SCALE = re.compile(
    rf"(?<![\w./+\-])(?:SCALE\s*[:=]?\s*)?(?P<paper>{_SCALE_NUMBER})\s*[\"″”]\s*=\s*"
    rf"(?P<feet>{_SCALE_NUMBER})\s*['′’]\s*(?:-\s*(?P<inches>{_SCALE_NUMBER})\s*[\"″”])?",
    re.IGNORECASE,
)
_METRIC_SCALE = re.compile(
    r"\bSCALE\s*[:=]?\s*1\s*:\s*(?P<ratio>[+-]?\d+(?:\.\d+)?)\b(?![./])",
    re.IGNORECASE,
)
_EXPLICIT_NOT_TO_SCALE = re.compile(
    r"^\s*(?:SCALE\s*[:=]?\s*)?(?:NOT\s+TO\s+SCALE|N\.?\s*T\.?\s*S\.?)\s*$",
    re.IGNORECASE,
)


def _scale_scan(
    page: PdfPageObservation,
) -> tuple[list[tuple[float, str, str]], list[tuple[str, str]]]:
    """Retain valid candidates and invalid matched annotations separately.

    Invalid arithmetic is evidence of unresolved scale, not permission to
    fall back to another annotation in the same drawing.
    """
    result: list[tuple[float, str, str]] = []
    invalid: list[tuple[str, str]] = []
    for item in page.texts:
        text = _clean_text(item.text)
        for match in _IMPERIAL_SCALE.finditer(text):
            try:
                paper = _number(match.group("paper"))
                feet = _number(match.group("feet"))
                inches = _number(match.group("inches")) if match.group("inches") else 0.0
                if not all(math.isfinite(value) for value in (paper, feet, inches)):
                    raise ValueError("non-finite scale")
                if paper <= 0 or feet < 0 or inches < 0:
                    raise ValueError("non-positive or negative scale")
                value = ((feet * 12.0 + inches) / paper) * _INCH_M / _PT_PER_INCH
                if not math.isfinite(value) or value <= 0:
                    raise ValueError("invalid metres per point")
            except (ValueError, ZeroDivisionError, OverflowError):
                invalid.append((match.group(0), item.element_id))
                continue
            result.append((value, match.group(0), item.element_id))
        for match in _METRIC_SCALE.finditer(text):
            try:
                value = float(match.group("ratio")) * _INCH_M / _PT_PER_INCH
                if not math.isfinite(value) or value <= 0:
                    raise ValueError("invalid metres per point")
            except (ValueError, OverflowError):
                invalid.append((match.group(0), item.element_id))
                continue
            result.append((value, match.group(0), item.element_id))
    return result, invalid


def _scale_candidates(page: PdfPageObservation) -> list[tuple[float, str, str]]:
    """Valid printed scales used only as candidates for drawing detection."""
    return _scale_scan(page)[0]


def _explicit_not_to_scale(page: PdfPageObservation) -> bool:
    return any(_EXPLICIT_NOT_TO_SCALE.fullmatch(_clean_text(item.text)) for item in page.texts)


def _resolve_scale(
    page: PdfPageObservation,
    override: ScaleOverride | None,
    ambiguities: list[dict[str, object]],
    *,
    sheet_texts: tuple[PdfTextObservation, ...] = (),
) -> _Scale | None:
    """Resolve one drawing's scale.

    ``sheet_texts`` are sheet-level annotations that belong to no single drawing
    region. They are consulted only when the drawing carries no scale of its
    own, and the inheritance is recorded in the scale method.
    """

    if override:
        return _Scale(override.meters_per_point, override.confidence, override.note, None)

    candidates, invalid = _scale_scan(page)
    not_to_scale = _explicit_not_to_scale(page)
    inherited = False
    if not candidates and not invalid and not not_to_scale and sheet_texts:
        inherited_page = replace(page, texts=sheet_texts)
        candidates, invalid = _scale_scan(inherited_page)
        not_to_scale = _explicit_not_to_scale(inherited_page)
        inherited = bool(candidates)
    if invalid:
        ambiguities.append({
            "page": page.page_number,
            "code": "scale_invalid",
            "detail": "invalid numeric scale annotation; supply ScaleOverride",
            "source_text": [text for text, _ in invalid],
            "source_element_ids": [identity for _, identity in invalid],
        })
        return None
    if not_to_scale and candidates:
        ambiguities.append({
            "page": page.page_number,
            "code": "scale_conflict",
            "detail": "explicit not-to-scale marker conflicts with printed scale; supply ScaleOverride",
            "source_text": [item[1] for item in candidates],
        })
        return None
    if not candidates:
        nts = not_to_scale or any("NOT TO SCALE" in item.text.upper() or _NTS_WORD_RE.search(item.text.upper()) for item in page.texts)
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "scale_unresolved",
                "detail": "sheet is marked not-to-scale" if nts else "no supported scale annotation found",
            }
        )
        return None

    first = candidates[0][0]
    conflicting = [item for item in candidates[1:] if abs(item[0] - first) / first > 1e-6]
    if conflicting:
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "scale_conflict",
                "detail": "multiple distinct scale annotations were found; supply ScaleOverride",
                "source_text": [item[1] for item in candidates],
            }
        )
        return None
    if inherited:
        return _Scale(
            first,
            0.9,
            "sheet-level printed scale annotation inherited by drawing region",
            candidates[0][1],
            candidates[0][2],
        )
    return _Scale(first, 0.98, "parsed printed scale annotation", candidates[0][1], candidates[0][2])


def _registration_from_hint(hint: RegistrationHint) -> _Transform2D:
    sax = hint.source_b_pt[0] - hint.source_a_pt[0]
    say = hint.source_b_pt[1] - hint.source_a_pt[1]
    max_ = hint.model_b_m[0] - hint.model_a_m[0]
    may = hint.model_b_m[1] - hint.model_a_m[1]
    source_distance = math.hypot(sax, say)
    model_distance = math.hypot(max_, may)
    meters_per_point = model_distance / source_distance
    rotation = math.atan2(may, max_) - math.atan2(say, sax)
    c = math.cos(rotation)
    s = math.sin(rotation)
    ax = hint.source_a_pt[0] * meters_per_point
    ay = hint.source_a_pt[1] * meters_per_point
    rotated_ax = c * ax - s * ay
    rotated_ay = s * ax + c * ay
    return _Transform2D(
        meters_per_point=meters_per_point,
        rotation_radians=rotation,
        tx_m=hint.model_a_m[0] - rotated_ax,
        ty_m=hint.model_a_m[1] - rotated_ay,
        method=hint.note,
        confidence=hint.confidence,
    )


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _sheet_frame_title_block_strips(
    page: PdfPageObservation,
    frame_boxes: Sequence[tuple[float, float, float, float]],
    strong_centers: Sequence[tuple[float, float]],
) -> list[tuple[float, float, float, float]]:
    """Detect T-junction title-block strips partitioned off a sheet frame.

    CAD sheets commonly draw the title block by dropping a full-height vertical
    divider (or full-width horizontal divider) onto the sheet border without
    splitting the border segments at the T-junctions. Those strips never form
    closed 4-segment loops, so `_ordinary_vector_rect_loops` misses them and
    double-line title-block borders leak into paired-face wall evidence.
    """

    if len(strong_centers) < 2 or not frame_boxes:
        return []
    strips: list[tuple[float, float, float, float]] = []
    for fx0, fy0, fx1, fy1 in frame_boxes:
        frame_w = fx1 - fx0
        frame_h = fy1 - fy0
        if frame_w <= 24.0 or frame_h <= 24.0:
            continue
        right_xs: list[float] = []
        left_xs: list[float] = []
        bottom_ys: list[float] = []
        top_ys: list[float] = []
        for line in page.lines:
            ax, ay = line.start_pt
            bx, by = line.end_pt
            if abs(ax - bx) <= 1.0:
                lo_y, hi_y = (ay, by) if ay <= by else (by, ay)
                if (
                    hi_y - lo_y >= 0.75 * frame_h
                    and lo_y >= fy0 - 2.0
                    and hi_y <= fy1 + 2.0
                ):
                    x = 0.5 * (ax + bx)
                    if fx0 + 0.70 * frame_w <= x <= fx1 - 12.0:
                        right_xs.append(x)
                    elif fx0 + 12.0 <= x <= fx0 + 0.30 * frame_w:
                        left_xs.append(x)
            elif abs(ay - by) <= 1.0:
                lo_x, hi_x = (ax, bx) if ax <= bx else (bx, ax)
                if (
                    hi_x - lo_x >= 0.75 * frame_w
                    and lo_x >= fx0 - 2.0
                    and hi_x <= fx1 + 2.0
                ):
                    y = 0.5 * (ay + by)
                    if fy0 + 12.0 <= y <= fy0 + 0.30 * frame_h:
                        bottom_ys.append(y)
                    elif fy0 + 0.70 * frame_h <= y <= fy1 - 12.0:
                        top_ys.append(y)

        # Pick the tightest divider that encloses >=2 strong markers, then
        # widen across any companion double-line border within 2% of frame span.
        double_tol_x = 0.02 * frame_w
        double_tol_y = 0.02 * frame_h
        if right_xs:
            valid = [
                x for x in right_xs
                if sum(_inside((x, fy0, fx1, fy1), c) for c in strong_centers) >= 2
            ]
            if valid:
                inner = max(valid)
                outer = min((x for x in right_xs if inner - x <= double_tol_x), default=inner)
                strips.append((outer, fy0, fx1, fy1))
        if left_xs:
            valid = [
                x for x in left_xs
                if sum(_inside((fx0, fy0, x, fy1), c) for c in strong_centers) >= 2
            ]
            if valid:
                inner = min(valid)
                outer = max((x for x in left_xs if x - inner <= double_tol_x), default=inner)
                strips.append((fx0, fy0, outer, fy1))
        if bottom_ys:
            valid = [
                y for y in bottom_ys
                if sum(_inside((fx0, fy0, fx1, y), c) for c in strong_centers) >= 2
            ]
            if valid:
                inner = min(valid)
                outer = max((y for y in bottom_ys if y - inner <= double_tol_y), default=inner)
                strips.append((fx0, fy0, fx1, outer))
        if top_ys:
            valid = [
                y for y in top_ys
                if sum(_inside((fx0, y, fx1, fy1), c) for c in strong_centers) >= 2
            ]
            if valid:
                inner = max(valid)
                outer = min((y for y in top_ys if inner - y <= double_tol_y), default=inner)
                strips.append((fx0, outer, fx1, fy1))
    return [bbox for bbox in strips if not _is_sheet_frame_enclosure(page, bbox)]


def _title_block_exclusion(
    page: PdfPageObservation,
) -> tuple[tuple[tuple[float, float, float, float], ...], set[str]]:
    strong_centers = [
        item.center_pt
        for item in page.texts
        if _STRONG_TITLE_BLOCK_RE.search(_clean_text(item.text))
    ]
    if not strong_centers:
        return (), set()

    all_boxes = [
        item.bbox_pt for item in _ordinary_vector_rect_loops(page)
    ] + [item.bbox_pt for item in page.rects]
    # A sheet frame enclosing title markers is never the title block itself,
    # including on ordinary FLOOR PLAN sheets without a construction title.
    frame_boxes = [
        bbox for bbox in all_boxes
        if _is_sheet_frame_enclosure(page, bbox)
    ]
    candidate_boxes = [
        bbox for bbox in all_boxes
        if not _is_sheet_frame_enclosure(page, bbox)
    ]
    multi_label_boxes = [
        bbox
        for bbox in candidate_boxes
        if sum(_inside(bbox, center) for center in strong_centers) >= 2
    ]
    exclusion_boxes: list[tuple[float, float, float, float]] = []
    if multi_label_boxes:
        exclusion_boxes.append(
            min(multi_label_boxes, key=lambda bbox: (_bbox_area(bbox), bbox))
        )
    else:
        for center in strong_centers:
            containing = [bbox for bbox in candidate_boxes if _inside(bbox, center)]
            if containing:
                exclusion_boxes.append(
                    min(containing, key=lambda bbox: (_bbox_area(bbox), bbox))
                )
    if frame_boxes:
        strip_boxes = _sheet_frame_title_block_strips(page, frame_boxes, strong_centers)
        if strip_boxes:
            exclusion_boxes.append(
                min(strip_boxes, key=lambda bbox: (_bbox_area(bbox), bbox))
            )

    deduped = sorted(set(exclusion_boxes))
    unique_boxes = tuple(
        box
        for box in deduped
        if not any(
            other != box
            and other[0] <= box[0] + 1.0
            and other[1] <= box[1] + 1.0
            and other[2] >= box[2] - 1.0
            and other[3] >= box[3] - 1.0
            for other in deduped
        )
    )
    excluded_ids = {
        line.element_id
        for line in page.lines
        if any(
            _inside(bbox, line.start_pt) and _inside(bbox, line.end_pt)
            for bbox in unique_boxes
        )
    }
    return unique_boxes, excluded_ids


def _sheet_geometry_registration(
    page: PdfPageObservation,
    scale: _Scale,
    options: ImportOptions,
) -> tuple[_Transform2D, dict[str, object]] | None:
    if not page.lines:
        return None

    title_block_boxes, excluded_ids = _title_block_exclusion(page)
    provisional = _Transform2D(
        meters_per_point=scale.meters_per_point,
        rotation_radians=0.0,
        tx_m=0.0,
        ty_m=0.0,
        method="scale-only provisional geometry frame",
        confidence=_SHEET_GEOMETRY_REGISTRATION_CONFIDENCE,
    )
    pairs = _geometric_wall_face_pairs(
        page,
        provisional,
        options,
        excluded_element_ids=excluded_ids,
    )
    loops = _wall_pair_closed_loops(pairs, provisional, options)

    anchor_basis = "drawing_extents"
    if loops:
        _, polygon, _ = max(
            loops,
            key=lambda item: (
                _polygon_area(item[1]),
                tuple(round(value, 9) for point in item[1] for value in point),
            ),
        )
        xs = [point[0] / scale.meters_per_point for point in polygon]
        ys = [point[1] / scale.meters_per_point for point in polygon]
        source_bbox = (min(xs), min(ys), max(xs), max(ys))
        anchor_basis = "largest_closed_wall_loop_bbox"
    else:
        usable = [line for line in page.lines if line.element_id not in excluded_ids]
        if not usable:
            return None
        xs = [value for line in usable for value in (line.start_pt[0], line.end_pt[0])]
        ys = [value for line in usable for value in (line.start_pt[1], line.end_pt[1])]
        source_bbox = (min(xs), min(ys), max(xs), max(ys))

    x0, y0, _, _ = source_bbox
    method = f"sheet geometry {anchor_basis} lower-left registration fallback"
    confidence = min(scale.confidence, _SHEET_GEOMETRY_REGISTRATION_CONFIDENCE)
    transform = _Transform2D(
        meters_per_point=scale.meters_per_point,
        rotation_radians=0.0,
        tx_m=-x0 * scale.meters_per_point,
        ty_m=-y0 * scale.meters_per_point,
        method=method,
        confidence=confidence,
    )
    metadata: dict[str, object] = {
        "method": method,
        "confidence": confidence,
        "anchor_basis": anchor_basis,
        "source_bbox_pt": list(source_bbox),
        "source_anchor_pt": [x0, y0],
        "title_block_excluded": bool(title_block_boxes),
        "title_block_exclusion_boxes_pt": [list(bbox) for bbox in title_block_boxes],
    }
    return transform, metadata


_INTER_SHEET_REGISTRATION_METHOD = "inter-sheet registration by shared wall vectors"
_INTER_SHEET_REGISTRATION_METHOD_CONFIDENCE = 0.85

_SourceDrawings = tuple[
    tuple[tuple[float, float, float, float], tuple[MatchSegment, ...]], ...
]


@dataclass(frozen=True, slots=True)
class _SharedFrameTarget:
    """One already-resolved same-level region a later sheet may register to."""

    region_id: str
    page_number: int
    page: PdfPageObservation
    bbox_pt: tuple[float, float, float, float]
    meters_per_point: float
    rotation_radians: float
    translation_m: tuple[float, float]
    confidence: float
    frame_basis: str


class _SharedWallEvidence:
    """Wall evidence for inter-sheet registration, computed once per region and mode.

    Evidence is read with the #104 accessors so both registration consumers see
    the same segments: a source sheet's drawings from ``sheet_wall_evidence``
    and a target region's walls inside its extents from ``region_wall_evidence``.
    """

    def __init__(self, options: ImportOptions) -> None:
        self.options = options
        self._targets: dict[tuple[str, bool], tuple[str, tuple[MatchSegment, ...]]] = {}

    def source(
        self,
        page: PdfPageObservation,
        meters_per_point: float,
        use_layers: bool,
    ) -> tuple[str, _SourceDrawings]:
        view = sheet_wall_evidence(
            page,
            meters_per_point=meters_per_point,
            options=self.options,
            use_wall_layers=use_layers,
        )
        return view.evidence_kind, tuple(
            (bbox, segments_from_evidence(items)) for bbox, items in view.drawings
        )

    def target(self, target: _SharedFrameTarget, use_layers: bool) -> tuple[str, tuple[MatchSegment, ...]]:
        key = (target.region_id, use_layers)
        if key not in self._targets:
            kind, evidence = region_wall_evidence(
                target.page,
                target.bbox_pt,
                target.meters_per_point,
                options=self.options,
                use_wall_layers=use_layers,
            )
            self._targets[key] = (kind, segments_from_evidence(evidence))
        return self._targets[key]


def _register_region_by_shared_walls(
    page: PdfPageObservation,
    scale: _Scale,
    targets: tuple[_SharedFrameTarget, ...],
    evidence: _SharedWallEvidence,
) -> tuple[tuple[_Transform2D, dict[str, object]] | None, dict[str, object]]:
    """Register a sheet or region to already-resolved same-level regions by shared walls.

    Uses the #104 wall matcher (candidate-translation voting, endpoint
    verification, competing-translation uniqueness, and the mirrored/rotated
    orientation guard) under the same default thresholds, at the ratio of the
    two printed scales and no rotation. Wall evidence is compared like with
    like: wall-layer segments on both sheets when both have them, otherwise
    paired wall faces on both. Several targets may accept the sheet, but only
    when they place it identically in the canonical frame; otherwise the result
    is ``competing_targets`` and nothing is chosen.

    Returns the accepted transform and its registration record, or ``None``,
    plus the attempt record with one candidate per target. On ``None`` the
    caller keeps its previous behavior unchanged.
    """

    options = DEFAULT_WALL_MATCH_OPTIONS
    sources: dict[bool, tuple[str, _SourceDrawings]] = {}

    def source(use_layers: bool) -> tuple[str, _SourceDrawings]:
        if use_layers not in sources:
            sources[use_layers] = evidence.source(page, scale.meters_per_point, use_layers)
        return sources[use_layers]

    candidates: list[dict[str, Any]] = []
    for target in targets:
        ratio = scale.meters_per_point / target.meters_per_point
        reasons: tuple[str, ...] = ("missing_wall_evidence",)
        chosen: tuple[
            str, tuple[float, float, float, float], tuple[MatchSegment, ...], tuple[MatchSegment, ...]
        ] | None = None
        for use_layers in (True, False):
            source_kind, drawings = source(use_layers)
            target_kind, target_segments = evidence.target(target, use_layers)
            if source_kind != target_kind or not drawings or not target_segments:
                continue
            if len(drawings) > 1:
                # Several separate drawings in this sheet's evidence: one frame
                # cannot place them all, and none is picked by position.
                reasons = ("multiple_drawing_regions_on_page",)
                break
            chosen = (source_kind, drawings[0][0], drawings[0][1], target_segments)
            break
        candidate: dict[str, Any] = {
            "target_region_id": target.region_id,
            "target_page": target.page_number,
            "target_frame_basis": target.frame_basis,
            "scale_ratio": ratio,
            "accepted": False,
            "reason_codes": list(reasons),
            "wall_evidence_kind": None,
            "source_wall_segment_count": 0,
            "target_wall_segment_count": 0,
            "wall_inlier_count": 0,
            "wall_coverage": 0.0,
            "wall_residual_rms_m": None,
            "wall_inlier_span_m": None,
            "competing_translation_pt": None,
            "competing_inlier_count": 0,
            "orientation_alternative": None,
        }
        candidates.append(candidate)
        if chosen is None:
            continue
        kind, source_bbox, source_segments, target_segments = chosen
        compared = register_walls(
            source_segments,
            target_segments,
            scale=ratio,
            target_meters_per_point=target.meters_per_point,
            options=options,
        )
        match = compared.match
        candidate.update(
            {
                "accepted": compared.accepted,
                "reason_codes": list(compared.reason_codes),
                "wall_evidence_kind": kind,
                "source_wall_segment_count": len(source_segments),
                "target_wall_segment_count": len(target_segments),
                "orientation_alternative": compared.orientation_alternative,
            }
        )
        if match is not None:
            candidate.update(
                {
                    "wall_inlier_count": len(match.inliers),
                    "wall_coverage": round(match.coverage, 6),
                    "wall_residual_rms_m": (
                        round(match.residual_rms_pt * target.meters_per_point, 9)
                        if math.isfinite(match.residual_rms_pt) else None
                    ),
                    "wall_inlier_span_m": [
                        round(value * target.meters_per_point, 6) for value in match.span_pt
                    ],
                }
            )
        if compared.runner_up is not None:
            candidate["competing_translation_pt"] = [
                round(value, 6) for value in compared.runner_up.translation_pt
            ]
            candidate["competing_inlier_count"] = len(compared.runner_up.inliers)
        if compared.accepted:
            assert match is not None
            candidate["_match"] = match
            candidate["_target"] = target
            candidate["_source_bbox"] = source_bbox
            candidate["_placement"] = composed_frame(
                target.meters_per_point,
                target.rotation_radians,
                target.translation_m,
                ratio,
                match.translation_pt,
            )

    def public(item: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in item.items() if not key.startswith("_")}

    def rank(item: dict[str, Any]) -> tuple[int, str]:
        return (-int(item["wall_inlier_count"]), str(item["target_region_id"]))

    attempt: dict[str, object] = {
        "method": _INTER_SHEET_REGISTRATION_METHOD,
        "status": "refused",
        "reason_codes": [],
        "candidates": [
            public(item) for item in sorted(candidates, key=lambda item: str(item["target_region_id"]))
        ],
    }
    accepted = sorted((item for item in candidates if item["accepted"]), key=rank)
    if not accepted:
        best = sorted(candidates, key=rank)[0]
        attempt["reason_codes"] = sorted(set(best["reason_codes"]))
        return None, attempt

    chosen_item = accepted[0]
    chosen_target: _SharedFrameTarget = chosen_item["_target"]
    agreeing: list[str] = []
    disagreeing: list[str] = []
    for item in accepted:
        same_place = placements_agree(
            item["_placement"],
            chosen_item["_placement"],
            chosen_item["_source_bbox"],
            options.tolerance_m,
        )
        (agreeing if same_place else disagreeing).append(str(item["target_region_id"]))
    if disagreeing:
        # Same-level regions that place this sheet differently do not establish
        # one frame. The choice is never made by page order or confidence.
        attempt["reason_codes"] = ["competing_targets"]
        attempt["competing_region_ids"] = sorted(agreeing + disagreeing)
        return None, attempt

    match: WallMatch = chosen_item["_match"]
    confidence = round(min(chosen_target.confidence, _INTER_SHEET_REGISTRATION_METHOD_CONFIDENCE), 6)
    registration: dict[str, object] = {
        "method": _INTER_SHEET_REGISTRATION_METHOD,
        "derivation": DERIVATION_INFERRED,
        "target_region_id": chosen_target.region_id,
        "target_page": chosen_target.page_number,
        "target_frame_basis": chosen_target.frame_basis,
        "agreeing_region_ids": sorted(agreeing),
        "evidence_kind": chosen_item["wall_evidence_kind"],
        "scale_ratio": chosen_item["scale_ratio"],
        "rotation_degrees": 0,
        "translation_pt": [round(value, 9) for value in match.translation_pt],
        "wall_inlier_count": chosen_item["wall_inlier_count"],
        "wall_coverage": chosen_item["wall_coverage"],
        "wall_residual_rms_m": chosen_item["wall_residual_rms_m"],
        "wall_inlier_span_m": chosen_item["wall_inlier_span_m"],
        "matched_evidence_sample": [list(pair) for pair in match.inliers[:20]],
        "tolerance_m": options.tolerance_m,
        "confidence": confidence,
    }
    attempt["status"] = "registered"
    mpp, rotation, tx_m, ty_m = chosen_item["_placement"]
    transform = _Transform2D(
        meters_per_point=mpp,
        rotation_radians=rotation,
        tx_m=tx_m,
        ty_m=ty_m,
        method=_INTER_SHEET_REGISTRATION_METHOD,
        confidence=confidence,
    )
    return (transform, registration), attempt


def _resolve_transform(
    page: PdfPageObservation,
    scale: _Scale | None,
    options: ImportOptions,
    *,
    hint: RegistrationHint | None,
    allow_page_local_origin: bool,
    allow_sheet_geometry_fallback: bool = True,
    ambiguities: list[dict[str, object]],
    shared_wall_registration: Callable[
        [_Scale], tuple[_Transform2D, dict[str, object]] | None
    ] | None = None,
) -> tuple[
    _Transform2D | None,
    _Scale | None,
    dict[str, object] | None,
    dict[str, object] | None,
]:
    """Resolve one region's sheet-to-canonical transform.

    Returns ``(transform, scale, sheet_geometry_fallback, inter_sheet_registration)``;
    at most one of the last two is non-None. ``shared_wall_registration`` is
    tried after an explicit hint and the project origin and before the
    sheet-geometry fallback; when it returns ``None`` the previous behavior
    applies unchanged.
    """

    if hint:
        transform = _registration_from_hint(hint)
        if scale is not None:
            relative_error = abs(transform.meters_per_point - scale.meters_per_point) / scale.meters_per_point
            if relative_error > options.scale_registration_tolerance:
                ambiguities.append(
                    {
                        "page": page.page_number,
                        "code": "scale_registration_conflict",
                        "detail": "two-point registration scale disagrees with the printed/overridden scale",
                        "printed_meters_per_point": scale.meters_per_point,
                        "registered_meters_per_point": transform.meters_per_point,
                    }
                )
                return None, scale, None, None
        else:
            scale = _Scale(
                transform.meters_per_point,
                hint.confidence,
                "scale resolved by two-point registration",
                None,
            )
        return transform, scale, None, None

    if scale is None:
        return None, None, None, None
    if allow_page_local_origin:
        return (
            _Transform2D(
                meters_per_point=scale.meters_per_point,
                rotation_radians=0.0,
                tx_m=0.0,
                ty_m=0.0,
                method="first plan page defines project-local XY origin",
                confidence=1.0,
            ),
            scale,
            None,
            None,
        )

    if shared_wall_registration is not None:
        registered = shared_wall_registration(scale)
        if registered is not None:
            transform, registration = registered
            return transform, scale, None, registration

    if allow_sheet_geometry_fallback:
        fallback = _sheet_geometry_registration(page, scale, options)
        if fallback is not None:
            transform, metadata = fallback
            return transform, scale, metadata, None
        detail = (
            "additional architectural plan page requires RegistrationHint before "
            "geometry can share the canonical frame"
        )
    else:
        detail = (
            "drawing region shares its sheet with other drawings; its own frame needs a "
            "region-scoped RegistrationHint and is not taken from the sheet or page origin"
        )

    ambiguities.append(
        {
            "page": page.page_number,
            "code": "registration_unresolved",
            "detail": detail,
        }
    )
    return None, scale, None, None


_EXPLICIT_LEVEL_RE = re.compile(
    r"^LEVEL\s*[:#-]\s*([A-Z0-9][A-Z0-9 ._-]{0,30})$",
    re.IGNORECASE,
)
_BARE_LEVEL_RE = re.compile(
    r"^LEVEL\s+((?:GROUND|BASEMENT|\d{1,2}(?:ST|ND|RD|TH)?)(?:\s+FLOOR)?)"
    r"(?:\s+(?:[A-Z/&.]+\s+){0,3}PLAN)?$",
    re.IGNORECASE,
)
# A floor designation counts only as a drawing/level title, never inside a note:
# "SECOND FLOOR", "SECOND FLOOR PLAN", "EXISTING SECOND FLOOR POWER PLAN" or a
# plan title with a short qualifier such as "SECOND FLOOR PLAN - UNIT A",
# ": AREA A" or "(NORTH)". A qualifier needs the word PLAN before it, so
# note-shaped strings such as "THIRD FLOOR, TYP." are not level names, nor
# are "SEE SECOND FLOOR FRAMING FOR BLOCKING" or
# "SECOND FLOOR PLAN - SEE SHEET A5 FOR DETAILS".
_TITLE_QUALIFIER_WORDS = r"[A-Z0-9#.&/'-]{1,12}(?:\s+[A-Z0-9#.&/'-]{1,12}){0,2}"
_FLOOR_TITLE_RE = re.compile(
    r"^(?:(?:EXISTING|PROPOSED|NEW|DEMOLITION|DEMO|PARTIAL|OVERALL|ENLARGED|\(E\)|\(N\))\s+)*"
    r"(GROUND|FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|LOWER|MAIN|UPPER|BASEMENT|\d{1,2}(?:ST|ND|RD|TH))"
    r"\s+FLOOR(?:\s*[-:]?\s*(?:[A-Z/&.]+\s+){0,4}PLAN"
    rf"(?:\s*[-\u2013\u2014:,]\s*{_TITLE_QUALIFIER_WORDS}|\s*\(\s*{_TITLE_QUALIFIER_WORDS}\s*\))?)?$",
    re.IGNORECASE,
)
_CONSTRUCTION_LEVEL_TITLE_RE = re.compile(
    r"^CONSTRUCTION\s+PLAN\s*[-:\u2013\u2014]\s*"
    r"(?:\([A-Z]\)\s*)?"
    r"(GROUND|FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|LOWER|MAIN|UPPER|BASEMENT|"
    r"\d{1,2}(?:ST|ND|RD|TH))\s+FLOOR\b|"
    r"^CONSTRUCTION\s+PLAN\s*[-:\u2013\u2014]\s*(?:\([A-Z]\)\s*)?"
    r"(MEZZANINE)\b",
    re.IGNORECASE,
)


_LEGEND_PLACEHOLDER_RE = re.compile(r"[+\s/-]*X[X.\s]*")
_LEGEND_ELEV_DESC_RE = re.compile(r"(?:FINISH(?:ED)? FLOOR(?: ELEV(?:ATION)?\.?)?|ELEV(?:ATION)?\.)")
_ELEV_PREFIX_RE = re.compile(r"\bEL\.?\s*[:=]")
_ELEV_METRIC_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*M\b")
_ELEV_NEG_RE = re.compile(r"(?:ELEVATION|\bEL\.?)\s*[:=]?\s*-")
_CLG_HT_RE = re.compile(r"\bCLG(?:\.|\s)\s*(?:HT|HEIGHT)?\b")


def _legend_level_example(page: PdfPageObservation, candidate: PdfTextObservation) -> bool:
    """Recognize a labeled placeholder elevation-tag example, not an actual level.

    All three local source signals are required: a legend/tag heading above,
    a horizontally aligned X-placeholder elevation above the level text, and
    a finish-floor/elevation description beside the sample. A heading alone,
    a real numeric elevation, or an unrelated placeholder cannot hide a level.
    Distances scale with the source text height, not sheet dimensions.
    """

    x0, y0, x1, y1 = candidate.bbox_pt
    height = y1 - y0
    if height <= 0:
        return False
    cx, cy = candidate.center_pt
    heading = placeholder = description = False
    for item in page.texts:
        if item.element_id == candidate.element_id:
            continue
        text = _clean_text(item.text).upper()
        ix, iy = item.center_pt
        if text in {"LEGEND", "SYMBOLS", "TAGS", "SYMBOL LEGEND"}:
            heading |= 0 < iy - cy <= 24 * height and abs(ix - cx) <= 24 * height
        if _LEGEND_PLACEHOLDER_RE.fullmatch(text):
            placeholder |= (0 < iy - cy <= 3 * height
                            and min(x1, item.bbox_pt[2]) > max(x0, item.bbox_pt[0]))
        if _LEGEND_ELEV_DESC_RE.fullmatch(text):
            description |= (0 <= item.bbox_pt[0] - x1 <= 12 * height
                            and abs(iy - cy) <= 3 * height)
    return heading and placeholder and description


def _level_name_candidates(
    page: PdfPageObservation,
) -> tuple[tuple[str, PdfTextObservation], ...]:
    """Every explicit level name on the drawing, with its source text."""

    result: list[tuple[str, PdfTextObservation]] = []
    for item in page.texts:
        text = _clean_text(item.text)
        match = _EXPLICIT_LEVEL_RE.fullmatch(text) or _BARE_LEVEL_RE.fullmatch(text)
        if match:
            if _legend_level_example(page, item):
                continue
            candidate = _clean_text(match.group(1))
            if candidate.upper() != "PLAN":
                result.append((candidate.title() if candidate.isupper() else candidate, item))
            continue
        match = _FLOOR_TITLE_RE.fullmatch(text)
        if match:
            designation = match.group(1)
            designation = designation.capitalize() if designation.isalpha() else designation.lower()
            result.append((f"{designation} Floor", item))
            continue
        if item.center_pt[1] <= 0.25 * page.height_pt and len(text) <= 80:
            match = _CONSTRUCTION_LEVEL_TITLE_RE.search(text)
            if match:
                designation = match.group(1) or match.group(2)
                name = (f"{designation.capitalize()} Floor" if match.group(1)
                        else "Mezzanine")
                result.append((name, item))
    # Coalesce only an exact ordinal/word pair actually present on this drawing.
    # A previously resolved single-label drawing keeps its name and canonical ID.
    # Level 2, Ground/Main and different floor numbers remain distinct evidence.
    names = {name.casefold(): name for name, _ in result}
    aliases = {
        f"{ordinal} floor": names[f"{word} floor"]
        for ordinal, word in (
            ("1st", "first"), ("2nd", "second"), ("3rd", "third"),
            ("4th", "fourth"), ("5th", "fifth"), ("6th", "sixth"),
        )
        if f"{word} floor" in names
    }
    return tuple((aliases.get(name.casefold(), name), item) for name, item in result)


def _elevation_from_text(page: PdfPageObservation) -> tuple[float, PdfTextObservation] | None:
    for item in page.texts:
        text = _clean_text(item.text)
        upper = text.upper()
        if not ("ELEVATION" in upper or _ELEV_PREFIX_RE.search(upper)):
            continue
        metric = _ELEV_METRIC_RE.search(upper)
        if metric:
            return (float(metric.group(1)), item)
        dim = _find_dimension(text)
        if dim:
            sign = -1.0 if _ELEV_NEG_RE.search(upper) else 1.0
            return (sign * dim[0], item)
    return None


def _ceiling_height_notes(page: PdfPageObservation) -> tuple[tuple[PdfTextObservation, float], ...]:
    result: list[tuple[PdfTextObservation, float]] = []
    for item in page.texts:
        upper = item.text.upper()
        if "CEILING HEIGHT" in upper or _CLG_HT_RE.search(upper):
            dim = _find_dimension(item.text)
            if dim and dim[0] > 0:
                result.append((item, dim[0]))
    return tuple(result)


def _is_explicit_global_ceiling_height(text: str) -> bool:
    upper = _clean_text(text).upper()
    return any(
        token in upper
        for token in (
            "LEVEL CEILING HEIGHT",
            "FLOOR CEILING HEIGHT",
            "TYPICAL CEILING HEIGHT",
            "TYPICAL CLG",
            "TYP. CLG",
            "TYP CLG",
        )
    )


def _room_scope_boxes(
    page: PdfPageObservation,
    rooms: tuple[_RoomLabel, ...],
) -> dict[str, tuple[float, float, float, float]]:
    boxes: dict[str, tuple[float, float, float, float]] = {}
    for room in rooms:
        if sum(item.anchor == room.anchor for item in rooms) != 1:
            continue
        containing = [rect for rect in page.rects if _inside(rect.bbox_pt, room.observation.center_pt)]
        if not containing:
            continue
        chosen = min(
            containing,
            key=lambda rect: (
                rect.width_pt * rect.height_pt,
                rect.element_id,
            ),
        )
        boxes[room.anchor] = chosen.bbox_pt
    return boxes


def _ceiling_height_scopes(
    page: PdfPageObservation,
) -> tuple[tuple[PdfTextObservation, float, str, str | None], ...]:
    notes = _ceiling_height_notes(page)
    if not notes:
        return ()
    if all(_is_explicit_global_ceiling_height(observation.text) for observation, _ in notes):
        return tuple((observation, height_m, "global", None) for observation, height_m in notes)
    rooms = _room_labels(page)
    boxes = _room_scope_boxes(page, rooms)
    result: list[tuple[PdfTextObservation, float, str, str | None]] = []
    for observation, height_m in notes:
        upper = _clean_text(observation.text).upper()
        if _is_explicit_global_ceiling_height(observation.text):
            result.append((observation, height_m, "global", None))
            continue

        named = [room.anchor for room in rooms if room.name.upper() in upper]
        if len(named) == 1:
            result.append((observation, height_m, "room", named[0]))
            continue
        if len(named) > 1:
            result.append((observation, height_m, "unresolved", None))
            continue

        contained = [
            anchor
            for anchor, bbox in boxes.items()
            if _inside(bbox, observation.center_pt)
        ]
        if len(contained) == 1:
            result.append((observation, height_m, "room", contained[0]))
        elif len(contained) > 1:
            result.append((observation, height_m, "unresolved", None))
        elif len(rooms) == 1 and rooms[0].anchor in boxes:
            # With exactly one resolved room, an otherwise-unqualified height
            # note can be scoped to that room. It is never promoted to Level.
            result.append((observation, height_m, "room", rooms[0].anchor))
        else:
            result.append((observation, height_m, "unresolved", None))
    return tuple(result)


def _global_ceiling_height_from_text(
    page: PdfPageObservation,
    ambiguities: list[dict[str, object]],
) -> tuple[_Measurement | None, bool]:
    candidates = [
        (observation, height_m)
        for observation, height_m, scope, _ in _ceiling_height_scopes(page)
        if scope == "global"
    ]
    if not candidates:
        return None, False

    first_value = candidates[0][1]
    if any(
        not math.isclose(height_m, first_value, rel_tol=1e-9, abs_tol=1e-6)
        for _, height_m in candidates[1:]
    ):
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "level_height_conflict",
                "detail": (
                    "multiple distinct page/level ceiling-height annotations were found; "
                    "supply LevelOverride to select the intended level height"
                ),
                "source_text": [observation.text for observation, _ in candidates],
            }
        )
        return None, True

    observation, height_m = candidates[0]
    return (
        _Measurement(
            value_m=height_m,
            confidence=0.9,
            priority=2,
            method="height parsed from explicit ceiling-height annotation",
            page_number=page.page_number,
            source_text=observation.text,
            source_element_id=observation.element_id,
        ),
        False,
    )


def _room_ceiling_height_evidence(
    page: PdfPageObservation,
    shells: tuple[_Shell, ...],
    ambiguities: list[dict[str, object]],
) -> tuple[dict[str, _Measurement], set[str]]:
    shell_anchors = {shell.room.anchor for shell in shells}
    candidates: dict[str, list[tuple[PdfTextObservation, float]]] = {}
    for observation, height_m, scope, room_anchor in _ceiling_height_scopes(page):
        if scope == "unresolved":
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "ceiling_height_scope_unresolved",
                    "detail": (
                        f"ceiling-height annotation {observation.text!r} could not be scoped "
                        "to one room or to the level"
                    ),
                    "source_element_id": observation.element_id,
                }
            )
            continue
        if scope != "room" or room_anchor not in shell_anchors:
            continue
        candidates.setdefault(room_anchor, []).append((observation, height_m))

    result: dict[str, _Measurement] = {}
    blocked: set[str] = set()
    for anchor in sorted(candidates):
        items = candidates[anchor]
        first_value = items[0][1]
        if any(
            not math.isclose(height_m, first_value, rel_tol=1e-9, abs_tol=1e-6)
            for _, height_m in items[1:]
        ):
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "room_ceiling_height_conflict",
                    "detail": (
                        f"room {anchor!r} has multiple distinct ceiling-height annotations; "
                        "room height and 3D wall/ceiling geometry were left unresolved"
                    ),
                    "source_text": [observation.text for observation, _ in items],
                }
            )
            blocked.add(anchor)
            continue
        observation, height_m = items[0]
        result[anchor] = _Measurement(
            value_m=height_m,
            confidence=0.9,
            priority=2,
            method="height parsed from room-scoped ceiling-height annotation",
            page_number=page.page_number,
            source_text=observation.text,
            source_element_id=observation.element_id,
        )
    return result, blocked


def _slab_thickness_from_text(page: PdfPageObservation) -> tuple[float, str] | None:
    for item in page.texts:
        upper = item.text.upper()
        if "SLAB" in upper and ("FLOOR" in upper or "THICK" in upper):
            dim = _find_dimension(item.text)
            if dim and dim[0] > 0:
                return (dim[0], item.text)
    return None


def _reconcile_measurement(
    existing: _Measurement,
    candidate: _Measurement,
    *,
    anchor: str,
    field: str,
    ambiguities: list[dict[str, object]],
) -> tuple[_Measurement, bool]:
    if math.isclose(existing.value_m, candidate.value_m, rel_tol=1e-9, abs_tol=1e-6):
        return (candidate if candidate.priority > existing.priority else existing), False

    if candidate.priority > existing.priority:
        ambiguities.append(
            {
                "page": candidate.page_number,
                "code": f"level_{field}_reconciled",
                "detail": (
                    f"level {anchor!r} {field} was replaced by higher-priority evidence"
                ),
                "previous_value_m": existing.value_m,
                "previous_page": existing.page_number,
                "selected_value_m": candidate.value_m,
                "selected_page": candidate.page_number,
            }
        )
        return candidate, False

    if candidate.priority < existing.priority:
        ambiguities.append(
            {
                "page": candidate.page_number,
                "code": f"level_{field}_conflict",
                "detail": (
                    f"level {anchor!r} has conflicting lower-priority {field} evidence; "
                    "the existing higher-priority value was retained"
                ),
                "selected_value_m": existing.value_m,
                "selected_page": existing.page_number,
                "conflicting_value_m": candidate.value_m,
                "conflicting_page": candidate.page_number,
                "resolution": "kept higher-priority evidence",
                "selected_source_text": existing.source_text,
                "selected_source_element_id": existing.source_element_id,
                "conflicting_source_text": candidate.source_text,
                "conflicting_source_element_id": candidate.source_element_id,
            }
        )
        return existing, False

    ambiguities.append(
        {
            "page": candidate.page_number,
            "code": f"level_{field}_conflict",
            "detail": (
                f"level {anchor!r} has conflicting equally authoritative {field} evidence; "
                "supply LevelOverride to resolve it"
            ),
            "existing_value_m": existing.value_m,
            "existing_page": existing.page_number,
            "existing_source_text": existing.source_text,
            "existing_source_element_id": existing.source_element_id,
            "conflicting_value_m": candidate.value_m,
            "conflicting_page": candidate.page_number,
            "conflicting_source_text": candidate.source_text,
            "conflicting_source_element_id": candidate.source_element_id,
            "resolution": "current page skipped until explicitly resolved",
        }
    )
    return replace(
        existing,
        confidence=min(existing.confidence, candidate.confidence, 0.5),
    ), True


def _level_name_evidence(
    page: PdfPageObservation,
    override: LevelOverride | None,
) -> tuple[str | None, tuple[PdfTextObservation, ...], tuple[str, ...]]:
    """Return (selected name, supporting texts, distinct parsed names).

    An explicit override name wins. Otherwise the drawing must carry exactly
    one distinct level name; several distinct names leave the name unselected.
    """

    candidates = _level_name_candidates(page)
    distinct = tuple(sorted({_anchor(name): name for name, _ in candidates}.values()))
    if override and override.name:
        return override.name, (), distinct
    if len(distinct) != 1:
        return None, (), distinct
    return distinct[0], tuple(item for _, item in candidates), distinct


_UNLABELED_LEVEL_NAME = "Unlabeled Level"


def _elevation_anchor(anchor: str, info: _LevelInfo) -> bool:
    """Whether a known level fixes the elevation other levels are stated against."""

    return anchor != _anchor(_UNLABELED_LEVEL_NAME) or info.elevation.priority > 1


def _section_level_elevations(
    pages: tuple[PdfPageObservation, ...],
    ambiguities: list[dict[str, object]],
) -> tuple[dict[str, _Measurement], dict[str, str]]:
    evidence: dict[str, _Measurement] = {}
    conflicts: set[str] = set()
    missing_reference: dict[str, str] = {}
    for page in sorted(pages, key=lambda item: item.page_number):
        datums, refused = section_floor_datums(page, _find_dimension)
        ambiguities.extend(refused)
        for item in refused:
            missing_reference.setdefault(
                _anchor(str(item["level_name"])), str(item["code"])
            )
        for datum in datums:
            anchor = _anchor(datum.level_name)
            candidate = _Measurement(
                datum.elevation_m,
                datum.confidence,
                2,
                "printed named section floor elevation with aligned finished-floor zero datum",
                datum.page_number,
                datum.dimension.text,
                datum.dimension.element_id,
                source_evidence=tuple(
                    (datum.page_number, item.element_id, item.text)
                    for item in datum.sources
                ),
            )
            existing = evidence.get(anchor)
            if existing is not None:
                if not math.isclose(
                    existing.value_m, candidate.value_m, rel_tol=1e-9, abs_tol=1e-6
                ):
                    conflicts.add(anchor)
                    ambiguities.append(
                        {
                            "page": page.page_number,
                            "code": "section_level_elevation_conflict",
                            "level_anchor": anchor,
                            "values_m": sorted((existing.value_m, candidate.value_m)),
                            "source_element_ids": sorted(
                                {
                                    row[1]
                                    for row in existing.source_evidence
                                    + candidate.source_evidence
                                }
                            ),
                        }
                    )
                    continue
                candidate = replace(
                    existing,
                    confidence=min(existing.confidence, candidate.confidence),
                    source_evidence=tuple(
                        sorted(
                            set(existing.source_evidence + candidate.source_evidence)
                        )
                    ),
                )
            evidence[anchor] = candidate
    blocked = {
        key: missing_reference[key]
        for key in missing_reference.keys() - evidence.keys()
    }
    blocked.update({key: "section_level_elevation_conflict" for key in conflicts})
    return {
        key: value for key, value in evidence.items() if key not in conflicts
    }, blocked


def _resolve_level(
    page: PdfPageObservation,
    options: ImportOptions,
    known_levels: dict[str, _LevelInfo],
    ambiguities: list[dict[str, object]],
    *,
    override: LevelOverride | None,
    require_drawing_level_name: bool = False,
    section_elevations: dict[str, _Measurement] | None = None,
    section_blocked: dict[str, str] | None = None,
) -> _LevelInfo | None:
    parsed_name, _, distinct_names = _level_name_evidence(page, override)
    if parsed_name is None and len(distinct_names) > 1:
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "level_ambiguous",
                "detail": (
                    "the drawing names more than one level; supply a LevelOverride "
                    "with a name to select one"
                ),
                "level_names": list(distinct_names),
                "source_element_ids": sorted(
                    item.element_id for _, item in _level_name_candidates(page)
                ),
            }
        )
        return None
    if parsed_name is None and require_drawing_level_name:
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "level_unresolved",
                "detail": (
                    "this drawing shares its sheet with other drawings and carries no "
                    "level name of its own; sheet-level text is not assigned to one "
                    "drawing, so supply a region-scoped LevelOverride"
                ),
            }
        )
        return None
    name = parsed_name or _UNLABELED_LEVEL_NAME
    anchor = _anchor(name)
    existing = known_levels.get(anchor)

    global_height, global_height_conflict = _global_ceiling_height_from_text(page, ambiguities)
    if global_height_conflict:
        return None

    parsed_elevation = _elevation_from_text(page)
    section_elevation = (section_elevations or {}).get(anchor)
    section_refusal = (section_blocked or {}).get(anchor)
    if (
        not override
        and section_refusal
        and (parsed_elevation is None or section_refusal == "section_level_elevation_conflict")
    ):
        ambiguities.append({
            "page": page.page_number,
            "code": "level_elevation_unresolved",
            "level_anchor": anchor,
            "detail": "section floor datum is conflicting or has no unambiguous zero reference",
        })
        return None
    elevation_candidate: _Measurement | None = None
    if override:
        elevation_candidate = _Measurement(
            value_m=override.elevation_m,
            confidence=override.confidence,
            priority=3,
            method=override.note,
            page_number=page.page_number,
        )
    elif parsed_elevation:
        elevation_candidate = _Measurement(
            value_m=parsed_elevation[0],
            confidence=0.95,
            priority=2,
            method="parsed explicit level elevation",
            page_number=page.page_number,
            source_text=parsed_elevation[1].text,
            source_element_id=parsed_elevation[1].element_id,
        )
    elif section_elevation is not None:
        elevation_candidate = section_elevation
    elif existing is None:
        # The unlabeled placeholder only ever sits at the assumed local datum.
        # It is not an elevation a named level can be stated against, so the
        # first named level also takes the local datum while every known level
        # is that assumed placeholder.
        if not any(
            _elevation_anchor(known_anchor, info)
            for known_anchor, info in known_levels.items()
        ):
            elevation_candidate = _Measurement(
                value_m=0.0,
                confidence=0.55,
                priority=1,
                method="sole/first plan level assigned project-local elevation datum 0 m",
                page_number=page.page_number,
            )
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "level_elevation_local_datum",
                    "detail": "no elevation annotation found; this first level defines local Z=0",
                    "level_anchor": anchor,
                }
            )
        else:
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "level_elevation_unresolved",
                    "detail": f"level {name!r} has no elevation relative to existing levels; supply LevelOverride",
                }
            )
            return None

    if section_elevation is not None and parsed_elevation and not override:
        assert elevation_candidate is not None
        elevation_candidate, blocked = _reconcile_measurement(
            elevation_candidate,
            section_elevation,
            anchor=anchor,
            field="elevation",
            ambiguities=ambiguities,
        )
        if blocked:
            return None
        elevation_candidate = replace(
            elevation_candidate,
            source_evidence=tuple(sorted(set(
                elevation_candidate.source_evidence + section_elevation.source_evidence
            ))),
        )

    height_candidate: _Measurement | None = None
    if override and override.height_m is not None:
        height_candidate = _Measurement(
            value_m=override.height_m,
            confidence=override.confidence,
            priority=3,
            method=override.note,
            page_number=page.page_number,
            user_height_override=True,
        )
    elif global_height is not None:
        height_candidate = global_height
    elif options.default_wall_height_m is not None and (existing is None or existing.height is None):
        height_candidate = _Measurement(
            value_m=options.default_wall_height_m,
            confidence=options.assumed_value_confidence,
            priority=1,
            method="height supplied explicitly by ImportOptions.default_wall_height_m",
            page_number=page.page_number,
            assumed_default=True,
            caller_default=True,
        )
    elif page.lines and (existing is None or existing.height is None):
        height_candidate = _Measurement(
            value_m=_DEFAULT_GEOMETRIC_WALL_HEIGHT_M,
            confidence=options.assumed_value_confidence,
            priority=1,
            method=(
                "low-confidence default height used only to materialize geometrically "
                "paired PDF wall faces when no explicit level/ceiling height is available"
            ),
            page_number=page.page_number,
            assumed_default=True,
        )
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "level_height_default_assumed",
                "detail": (
                    "no explicit level/ceiling height was found on a vector-geometry page; "
                    "a low-confidence 9 ft default was retained so eligible geometric wall "
                    "pairs can materialize without implying measured height"
                ),
                "level_anchor": anchor,
                "assumed_value_m": _DEFAULT_GEOMETRIC_WALL_HEIGHT_M,
                "confidence": options.assumed_value_confidence,
            }
        )

    if existing is None:
        assert elevation_candidate is not None
        return _LevelInfo(
            anchor=anchor,
            name=name,
            elevation=elevation_candidate,
            height=height_candidate,
        )

    elevation = existing.elevation
    if elevation_candidate is not None:
        elevation, blocked = _reconcile_measurement(
            elevation,
            elevation_candidate,
            anchor=anchor,
            field="elevation",
            ambiguities=ambiguities,
        )
        if blocked:
            known_levels[anchor] = replace(existing, elevation=elevation)
            return None

    height = existing.height
    if height_candidate is not None:
        if height is None:
            height = height_candidate
        else:
            height, blocked = _reconcile_measurement(
                height,
                height_candidate,
                anchor=anchor,
                field="height",
                ambiguities=ambiguities,
            )
            if blocked:
                known_levels[anchor] = replace(existing, elevation=elevation, height=height)
                return None

    resolved_name = name if override and override.name else existing.name
    return _LevelInfo(
        anchor=anchor,
        name=resolved_name,
        elevation=elevation,
        height=height,
    )


def _collapse_faux_bold_text(text: str) -> str:
    """Collapse double-struck CAD faux-bold tokens (e.g. 'DDaattee' -> 'Date')."""
    tokens = text.split()
    if not tokens:
        return text
    collapsed: list[str] = []
    changed = False
    for token in tokens:
        if (
            len(token) >= 4
            and len(token) % 2 == 0
            and all(token[i] == token[i + 1] for i in range(0, len(token), 2))
        ):
            collapsed.append(token[::2])
            changed = True
        else:
            collapsed.append(token)
    return " ".join(collapsed) if changed else text


def _is_title_block_string(text: str) -> bool:
    if any(pattern.search(text) for pattern in _TITLE_BLOCK_PATTERNS):
        return True
    collapsed = _collapse_faux_bold_text(text)
    if collapsed != text:
        return any(pattern.search(collapsed) for pattern in _TITLE_BLOCK_PATTERNS)
    return False


def _observation_font_size(observation: PdfTextObservation) -> float:
    if observation.font_size_pt is not None:
        return observation.font_size_pt
    return max(0.1, observation.bbox_pt[3] - observation.bbox_pt[1])


def _page_median_font_size(page: PdfPageObservation) -> float:
    values = [
        _observation_font_size(observation)
        for observation in page.texts
        if _clean_text(observation.text)
    ]
    return float(median(values)) if values else 1.0


def _room_label_sources(room: _RoomLabel) -> tuple[PdfTextObservation, ...]:
    return room.source_observations or (room.observation,)


def _room_label_center_pt(room: _RoomLabel) -> tuple[float, float]:
    observations = _room_label_sources(room)
    return (
        sum(item.center_pt[0] for item in observations) / len(observations),
        sum(item.center_pt[1] for item in observations) / len(observations),
    )


def _room_label_font_size(room: _RoomLabel) -> float:
    return max(_observation_font_size(item) for item in _room_label_sources(room))


def _point_near_bbox(
    point: tuple[float, float],
    bbox: tuple[float, float, float, float],
    tolerance: float,
) -> bool:
    return (
        bbox[0] - tolerance <= point[0] <= bbox[2] + tolerance
        and bbox[1] - tolerance <= point[1] <= bbox[3] + tolerance
    )


def _room_id_annotation_line(line: PdfLineObservation) -> bool:
    return any(
        token.upper().lstrip("_") == "A-ANNO-RM-IDEN"
        for layer in line.source_layers
        for token in layer.split("|")
    )


_ROOM_ID_LEADER_JOIN_TOLERANCE_PT = 0.5
_ROOM_ID_ARROWHEAD_MIN_FORWARD_COS = 0.5
_ROOM_ID_ARROWHEAD_MAX_LEG_LENGTH_RATIO = 2.0
_ROOM_ID_ARROWHEAD_MAX_ALIGNMENT_DELTA = 0.5


def _line_contact_points(
    first: PdfLineObservation,
    second: PdfLineObservation,
    tolerance: float,
) -> tuple[tuple[float, float], ...]:
    """Return source-coordinate contact points for two touching line strokes."""
    exact_contacts: list[tuple[float, float]] = []
    for point, start, end in (
        (first.start_pt, second.start_pt, second.end_pt),
        (first.end_pt, second.start_pt, second.end_pt),
        (second.start_pt, first.start_pt, first.end_pt),
        (second.end_pt, first.start_pt, first.end_pt),
    ):
        distance, raw_t = _source_point_to_segment_distance(point, start, end)
        if distance <= 1e-6 and 0.0 <= raw_t <= 1.0:
            t = max(0.0, min(1.0, raw_t))
            contact = (start[0] + t * (end[0] - start[0]), start[1] + t * (end[1] - start[1]))
            if not any(math.dist(contact, previous) <= 1e-6 for previous in exact_contacts):
                exact_contacts.append(contact)

    # Interior crossings have no endpoint on the other segment; use their
    # exact intersection, without turning a near-parallel stroke into a span
    # of false contact points.
    a, b = first.start_pt, first.end_pt
    c, d = second.start_pt, second.end_pt
    rx, ry = b[0] - a[0], b[1] - a[1]
    sx, sy = d[0] - c[0], d[1] - c[1]
    denominator = rx * sy - ry * sx
    if abs(denominator) > 1e-12:
        qx, qy = c[0] - a[0], c[1] - a[1]
        t = (qx * sy - qy * sx) / denominator
        u = (qx * ry - qy * rx) / denominator
        if 0.0 <= t <= 1.0 and 0.0 <= u <= 1.0:
            contact = (a[0] + t * rx, a[1] + t * ry)
            if not any(math.dist(contact, previous) <= 1e-6 for previous in exact_contacts):
                exact_contacts.append(contact)
    if exact_contacts:
        return tuple(exact_contacts)

    approximate: list[tuple[float, tuple[float, float]]] = []
    for point, start, end in (
        (first.start_pt, second.start_pt, second.end_pt),
        (first.end_pt, second.start_pt, second.end_pt),
        (second.start_pt, first.start_pt, first.end_pt),
        (second.end_pt, first.start_pt, first.end_pt),
    ):
        distance, raw_t = _source_point_to_segment_distance(point, start, end)
        if distance <= tolerance and -1e-9 <= raw_t <= 1.0 + 1e-9:
            t = max(0.0, min(1.0, raw_t))
            contact = (start[0] + t * (end[0] - start[0]), start[1] + t * (end[1] - start[1]))
            approximate.append((distance, contact))
    if not approximate:
        return ()
    minimum = min(distance for distance, _ in approximate)
    contacts: list[tuple[float, float]] = []
    for distance, contact in approximate:
        if distance <= minimum + 1e-6 and not any(
            math.dist(contact, previous) <= tolerance for previous in contacts
        ):
            contacts.append(contact)
    return tuple(contacts)


def _point_in_source_polygon(
    point: tuple[float, float],
    polygon: tuple[tuple[float, float], ...],
    tolerance: float,
) -> bool:
    inside = False
    x, y = point
    for start, end in zip(polygon, (*polygon[1:], polygon[0])):
        distance, raw_t = _source_point_to_segment_distance(point, start, end)
        if distance <= tolerance and 0.0 <= raw_t <= 1.0:
            return True
        if (start[1] > y) != (end[1] > y):
            crossing_x = start[0] + (y - start[1]) * (end[0] - start[0]) / (end[1] - start[1])
            if x < crossing_x:
                inside = not inside
    return inside


def _simple_source_polygon(polygon: tuple[tuple[float, float], ...]) -> bool:
    count = len(polygon)
    if count < 3:
        return False
    for first in range(count):
        a, b = polygon[first], polygon[(first + 1) % count]
        for second in range(first + 1, count):
            if second in (first, (first + 1) % count) or first == (second + 1) % count:
                continue
            c, d = polygon[second], polygon[(second + 1) % count]
            if _segments_intersect_pt(a, b, c, d):
                return False
    return True


def _closed_room_tip_marker(
    lines: tuple[PdfLineObservation, ...],
    room_end: tuple[float, float],
    text_height: float,
) -> tuple[tuple[tuple[float, float], ...], frozenset[str], tuple[float, float]] | None:
    """Find one source-closed marker contour in an otherwise compact tip glyph.

    A closed contour is required: a bounded cluster or a compact branch by
    itself is not a room-tip marker. This allows source glyphs with interior
    spokes while rejecting off-contour strokes and competing endpoints.
    """
    lines = tuple(
        replace(
            line,
            start_pt=min(line.start_pt, line.end_pt),
            end_pt=max(line.start_pt, line.end_pt),
        )
        for line in sorted(
            lines,
            key=lambda item: (
                item.element_id,
                min(item.start_pt, item.end_pt),
                max(item.start_pt, item.end_pt),
            ),
        )
    )
    if len(lines) < 3 or len(lines) > 256:
        return None
    endpoints = tuple(point for line in lines for point in (line.start_pt, line.end_pt))
    if len(endpoints) > 512:
        return None

    parents = list(range(len(endpoints)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(first: int, second: int) -> None:
        first_root, second_root = find(first), find(second)
        if first_root != second_root:
            parents[second_root] = first_root

    for first, point in enumerate(endpoints):
        for second in range(first + 1, len(endpoints)):
            if math.dist(point, endpoints[second]) <= _ROOM_ID_LEADER_JOIN_TOLERANCE_PT:
                union(first, second)

    roots = sorted({find(index) for index in range(len(endpoints))})
    root_to_node = {root: index for index, root in enumerate(roots)}
    node_members = {
        root: [endpoints[index] for index in range(len(endpoints)) if find(index) == root]
        for root in roots
    }
    nodes = tuple(
        (
            sum(point[0] for point in node_members[root]) / len(node_members[root]),
            sum(point[1] for point in node_members[root]) / len(node_members[root]),
        )
        for root in roots
    )
    edge_nodes: list[tuple[int, int]] = []
    adjacency: list[set[int]] = [set() for _ in roots]
    for index in range(len(lines)):
        first = root_to_node[find(2 * index)]
        second = root_to_node[find(2 * index + 1)]
        if first == second:
            return None
        edge_nodes.append((first, second))
        adjacency[first].add(second)
        adjacency[second].add(first)

    cycles: dict[tuple[int, ...], tuple[float, tuple[tuple[float, float], ...]]] = {}
    search_steps = 0
    search_exhausted = False

    def polygon_area(polygon: tuple[tuple[float, float], ...]) -> float:
        return abs(sum(
            polygon[index][0] * polygon[(index + 1) % len(polygon)][1]
            - polygon[(index + 1) % len(polygon)][0] * polygon[index][1]
            for index in range(len(polygon))
        ) / 2.0)

    def visit(current: int, path: tuple[int, ...], start: int) -> None:
        nonlocal search_steps, search_exhausted
        search_steps += 1
        if search_steps > 20_000:
            search_exhausted = True
            return
        for neighbor in sorted(adjacency[current]):
            if neighbor == start and len(path) >= 3:
                reverse = (start, *reversed(path[1:]))
                key = min(path, reverse)
                if key in cycles:
                    continue
                polygon = tuple(nodes[index] for index in path)
                area = polygon_area(polygon)
                if area > 0.0 and _simple_source_polygon(polygon):
                    cycles[key] = (area, polygon)
            elif neighbor > start and neighbor not in path and len(path) < 64:
                visit(neighbor, (*path, neighbor), start)
                if search_exhausted:
                    return

    for start in range(len(adjacency)):
        visit(start, (start,), start)
        if search_exhausted:
            return None
    candidates = sorted(
        cycles.items(),
        key=lambda item: (-item[1][0], -len(item[1][1]), item[0]),
    )
    if not candidates:
        return None
    best_key, (best_area, polygon) = candidates[0]
    minimum_area = max(1.0, 0.1 * text_height**2)
    if best_area < minimum_area:
        return None
    if len(candidates) > 1 and best_area - candidates[1][1][0] < 0.1:
        return None
    if not all(
        math.dist(point, room_end) <= max(12.0, 1.25 * text_height)
        for point in polygon
    ):
        return None

    edge_to_lines: dict[frozenset[int], list[int]] = {}
    for index, (first, second) in enumerate(edge_nodes):
        edge_to_lines.setdefault(frozenset((first, second)), []).append(index)
    cycle_line_indexes = set()
    for first, second in zip(best_key, (*best_key[1:], best_key[0])):
        indexes = edge_to_lines.get(frozenset((first, second)), ())
        if not indexes:
            return None
        cycle_line_indexes.add(min(indexes))

    # Residual strokes may be source-observed fill spokes or one short
    # connector, but they must not encode a second closed endpoint marker.
    residual_parents = list(range(len(nodes)))

    def residual_find(index: int) -> int:
        while residual_parents[index] != index:
            residual_parents[index] = residual_parents[residual_parents[index]]
            index = residual_parents[index]
        return index

    for index, (first, second) in enumerate(edge_nodes):
        if index in cycle_line_indexes:
            continue
        first_root, second_root = residual_find(first), residual_find(second)
        if first_root == second_root:
            return None
        residual_parents[second_root] = first_root

    signed_area_twice = sum(
        polygon[index][0] * polygon[(index + 1) % len(polygon)][1]
        - polygon[(index + 1) % len(polygon)][0] * polygon[index][1]
        for index in range(len(polygon))
    )
    if abs(signed_area_twice) <= 1e-12:
        return None
    centroid = (
        sum(
            (polygon[index][0] + polygon[(index + 1) % len(polygon)][0])
            * (
                polygon[index][0] * polygon[(index + 1) % len(polygon)][1]
                - polygon[(index + 1) % len(polygon)][0] * polygon[index][1]
            )
            for index in range(len(polygon))
        ) / (3.0 * signed_area_twice),
        sum(
            (polygon[index][1] + polygon[(index + 1) % len(polygon)][1])
            * (
                polygon[index][0] * polygon[(index + 1) % len(polygon)][1]
                - polygon[(index + 1) % len(polygon)][0] * polygon[index][1]
            )
            for index in range(len(polygon))
        ) / (3.0 * signed_area_twice),
    )
    if not _point_in_source_polygon(centroid, polygon, _ROOM_ID_LEADER_JOIN_TOLERANCE_PT):
        return None

    for index, line in enumerate(lines):
        if index in cycle_line_indexes:
            continue
        if math.dist(line.start_pt, line.end_pt) > max(4.0, 0.5 * text_height):
            return None
        if not (
            _point_in_source_polygon(line.start_pt, polygon, _ROOM_ID_LEADER_JOIN_TOLERANCE_PT)
            and _point_in_source_polygon(line.end_pt, polygon, _ROOM_ID_LEADER_JOIN_TOLERANCE_PT)
        ):
            return None
    return polygon, frozenset(lines[index].element_id for index in cycle_line_indexes), centroid


def _room_id_leader_component(
    page: PdfPageObservation,
    stem: PdfLineObservation,
    room_end: tuple[float, float],
    text_height: float,
) -> tuple[bool, tuple[str, ...], tuple[float, float] | None]:
    """Validate one same-layer leader component and return its target point.

    Permitted extras are either one unadorned stem, a two-sided short
    arrowhead at its room-side endpoint, or one source-closed compact marker
    contour with a unique stem contact. Any branch, crossing, competing
    marker, or off-contour continuation makes the tag-to-room relation
    ambiguous. The sub-point join tolerance is for vector-coordinate
    roundoff only; it is not a spatial-search radius.
    """
    lines = tuple(line for line in page.lines if _room_id_annotation_line(line))
    try:
        stem_index = lines.index(stem)
    except ValueError:
        return False, (stem.element_id,), None

    connected = {stem_index}
    pending = [stem_index]
    while pending:
        index = pending.pop()
        current = lines[index]
        for other_index, other in enumerate(lines):
            if other_index in connected:
                continue
            if _segment_to_segment_distance_pt(
                current.start_pt, current.end_pt, other.start_pt, other.end_pt,
            ) <= _ROOM_ID_LEADER_JOIN_TOLERANCE_PT:
                connected.add(other_index)
                pending.append(other_index)

    component = tuple(sorted(
        (lines[index] for index in connected),
        key=lambda line: (line.element_id, min(line.start_pt, line.end_pt), max(line.start_pt, line.end_pt)),
    ))
    extras = tuple(line for line in component if line.element_id != stem.element_id)
    if not extras:
        return True, tuple(sorted(line.element_id for line in component)), room_end
    arrowhead_limit = max(4.0, 1.5 * text_height)
    arrowheads = tuple(
        line for line in extras
        if math.dist(line.start_pt, line.end_pt) <= arrowhead_limit
        and min(
            math.dist(line.start_pt, room_end),
            math.dist(line.end_pt, room_end),
        ) <= _ROOM_ID_LEADER_JOIN_TOLERANCE_PT
    )
    if len(extras) == 2 and len(arrowheads) == len(extras):
        tag_end = (
            stem.start_pt if math.dist(stem.start_pt, room_end) > _ROOM_ID_LEADER_JOIN_TOLERANCE_PT
            else stem.end_pt
        )
        stem_vector = (tag_end[0] - room_end[0], tag_end[1] - room_end[1])
        tips = [
            line.end_pt if math.dist(line.start_pt, room_end) <= _ROOM_ID_LEADER_JOIN_TOLERANCE_PT
            else line.start_pt
            for line in arrowheads
        ]
        sides = [
            stem_vector[0] * (point[1] - room_end[1])
            - stem_vector[1] * (point[0] - room_end[0])
            for point in tips
        ]
        tip_vectors = [
            (point[0] - room_end[0], point[1] - room_end[1])
            for point in tips
        ]
        stem_length = math.hypot(*stem_vector)
        tip_lengths = [math.hypot(*vector) for vector in tip_vectors]
        forward_alignments = [
            stem_vector[0] * (point[0] - room_end[0])
            + stem_vector[1] * (point[1] - room_end[1])
            for point in tips
        ]
        normalized_alignments = [
            projection / (stem_length * tip_length)
            for projection, tip_length in zip(forward_alignments, tip_lengths)
            if stem_length > 0.0 and tip_length > 0.0
        ]
        leg_length_ratio = min(tip_lengths) / max(tip_lengths) if max(tip_lengths) > 0.0 else 0.0
        # A coherent source arrowhead has one leg on each side of the shaft;
        # each tip advances at least half its leg length toward the tag
        # (within 60 degrees), the legs stay within 2:1 length, and their
        # normalized forward alignments differ by no more than 0.5.
        if (
            sides[0] * sides[1] < 0
            and len(normalized_alignments) == 2
            and min(normalized_alignments) >= _ROOM_ID_ARROWHEAD_MIN_FORWARD_COS
            and leg_length_ratio >= 1.0 / _ROOM_ID_ARROWHEAD_MAX_LEG_LENGTH_RATIO
            and max(normalized_alignments) - min(normalized_alignments)
            <= _ROOM_ID_ARROWHEAD_MAX_ALIGNMENT_DELTA
        ):
            return True, tuple(sorted(line.element_id for line in component)), room_end

    touching_lines = tuple(
        line for line in extras
        if _segment_to_segment_distance_pt(
            stem.start_pt, stem.end_pt, line.start_pt, line.end_pt,
        ) <= _ROOM_ID_LEADER_JOIN_TOLERANCE_PT
    )
    exact_touching = tuple(
        (line, _line_contact_points(stem, line, 1e-6))
        for line in touching_lines
        if _line_contact_points(stem, line, 1e-6)
    )
    if exact_touching:
        direct_contacts = tuple(line for line, _ in exact_touching)
        contact_points = tuple(point for _, points in exact_touching for point in points)
    else:
        direct_contacts = touching_lines
        contact_points = tuple(
            point
            for line in direct_contacts
            for point in _line_contact_points(stem, line, _ROOM_ID_LEADER_JOIN_TOLERANCE_PT)
        )
    unique_contact_points: list[tuple[float, float]] = []
    for point in contact_points:
        if not any(math.dist(point, existing) <= _ROOM_ID_LEADER_JOIN_TOLERANCE_PT for existing in unique_contact_points):
            unique_contact_points.append(point)
    if (
        not direct_contacts
        or not unique_contact_points
        or any(math.dist(point, room_end) > _ROOM_ID_LEADER_JOIN_TOLERANCE_PT for point in unique_contact_points)
    ):
        return False, tuple(sorted(line.element_id for line in component)), None

    marker_candidates = []
    full_marker = _closed_room_tip_marker(extras, room_end, text_height)
    if full_marker is not None:
        marker_candidates.append(full_marker)
    else:
        # Some source glyphs have one short connector from the leader endpoint
        # to the closed contour. Try excluding one direct-contact stroke only;
        # every other non-contour stroke must remain contained inside it.
        for excluded in direct_contacts:
            candidate_lines = tuple(
                line for line in extras if line.element_id != excluded.element_id
            )
            candidate = _closed_room_tip_marker(candidate_lines, room_end, text_height)
            if candidate is not None:
                marker_candidates.append(candidate)
    unique_markers = {
        (
            tuple((round(x, 4), round(y, 4)) for x, y in polygon),
            contour_ids,
        ): (polygon, contour_ids, centroid)
        for polygon, contour_ids, centroid in marker_candidates
    }
    if len(unique_markers) != 1:
        return False, tuple(sorted(line.element_id for line in component)), None
    polygon, contour_ids, centroid = next(iter(unique_markers.values()))

    connectors = []
    direct_contact_ids = {line.element_id for line in direct_contacts}
    for line in extras:
        if line.element_id in contour_ids:
            continue
        line_length = math.dist(line.start_pt, line.end_pt)
        if line_length > max(4.0, 0.5 * text_height):
            return False, tuple(sorted(line.element_id for line in component)), None
        inside = (
            _point_in_source_polygon(line.start_pt, polygon, _ROOM_ID_LEADER_JOIN_TOLERANCE_PT)
            and _point_in_source_polygon(line.end_pt, polygon, _ROOM_ID_LEADER_JOIN_TOLERANCE_PT)
        )
        if inside:
            continue  # source-observed interior fill/spoke within the glyph
        if line.element_id not in direct_contact_ids:
            return False, tuple(sorted(line.element_id for line in component)), None
        if min(math.dist(line.start_pt, room_end), math.dist(line.end_pt, room_end)) > _ROOM_ID_LEADER_JOIN_TOLERANCE_PT:
            return False, tuple(sorted(line.element_id for line in component)), None
        if not any(
            _segment_to_segment_distance_pt(
                line.start_pt, line.end_pt, start, end,
            ) <= _ROOM_ID_LEADER_JOIN_TOLERANCE_PT
            for start, end in zip(polygon, (*polygon[1:], polygon[0]))
        ):
            return False, tuple(sorted(line.element_id for line in component)), None
        connectors.append(line)
    if len(connectors) > 1:
        return False, tuple(sorted(line.element_id for line in component)), None
    return True, tuple(sorted(line.element_id for line in component)), centroid


def _distance_to_text_bbox(
    point: tuple[float, float],
    bbox: tuple[float, float, float, float],
) -> float:
    x, y = point
    x0, y0, x1, y1 = bbox
    dx = max(x0 - x, 0.0, x - x1)
    dy = max(y0 - y, 0.0, y - y1)
    return math.hypot(dx, dy)


def _room_id_leader_attachment(
    line: PdfLineObservation,
    bbox: tuple[float, float, float, float],
    text_height: float,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Return (tag-side endpoint, room-side endpoint) for a room-ID leader.

    The line must be on the explicit room-identifier layer, axis aligned, long
    enough to leave the text group, and terminate next to exactly one side of
    the text box. This is a source-geometry relation, not nearest-room logic.
    """
    if not _room_id_annotation_line(line):
        return None
    start, end = line.start_pt, line.end_pt
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    tolerance = max(2.0, 1.25 * text_height)
    if length < max(12.0, 1.5 * text_height):
        return None
    if min(abs(dx), abs(dy)) > max(0.5, length * 0.05):
        return None

    x0, y0, x1, y1 = bbox
    attachments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for tag_end, room_end in ((start, end), (end, start)):
        if _distance_to_text_bbox(tag_end, bbox) > tolerance:
            continue
        other_distance = _distance_to_text_bbox(room_end, bbox)
        if other_distance < max(12.0, 2.0 * text_height):
            continue
        horizontal = abs(dx) >= abs(dy)
        if horizontal:
            aligned = y0 - tolerance <= tag_end[1] <= y1 + tolerance
            outside = tag_end[0] < x0 or tag_end[0] > x1
        else:
            aligned = x0 - tolerance <= tag_end[0] <= x1 + tolerance
            outside = tag_end[1] < y0 or tag_end[1] > y1
        if aligned and outside:
            attachments.append((tag_end, room_end))
    return attachments[0] if len(attachments) == 1 else None


def _has_unique_room_id_leader_near_text(
    page: PdfPageObservation,
    observation: PdfTextObservation,
) -> bool:
    text_height = max(1.0, observation.bbox_pt[3] - observation.bbox_pt[1])
    matches = [
        line for line in page.lines
        if _room_id_leader_attachment(line, observation.bbox_pt, text_height) is not None
    ]
    return len(matches) == 1


def _room_id_leader_for_tag(
    page: PdfPageObservation,
    room: _RoomLabel,
) -> tuple[tuple[float, float] | None, tuple[str, ...]] | None:
    """Return a source-validated leader target or explicit ambiguity."""
    sources = _room_label_sources(room)
    if len(sources) < 2 or not room.room_number_pattern:
        return None
    x0 = min(item.bbox_pt[0] for item in sources)
    y0 = min(item.bbox_pt[1] for item in sources)
    x1 = max(item.bbox_pt[2] for item in sources)
    y1 = max(item.bbox_pt[3] for item in sources)
    text_height = max(_observation_font_size(item) for item in sources)
    matches = [
        (line, attachment)
        for line in page.lines
        if (attachment := _room_id_leader_attachment(
            line, (x0, y0, x1, y1), text_height,
        )) is not None
    ]
    if len(matches) > 1:
        source_ids: set[str] = set()
        for line, (_, room_end) in matches:
            _, component_ids, _ = _room_id_leader_component(
                page, line, room_end, text_height,
            )
            source_ids.update(component_ids)
        return None, tuple(sorted(source_ids))
    if not matches:
        return None
    line, (_, room_end) = matches[0]
    valid_component, component_ids, target_point = _room_id_leader_component(
        page, line, room_end, text_height,
    )
    if not valid_component:
        return None, component_ids
    return target_point or room_end, component_ids


def _is_leader_tag(page: PdfPageObservation, observation: PdfTextObservation) -> bool:
    text = _clean_text(observation.text)
    if not _LEADER_TAG_RE.fullmatch(text):
        return False
    text_height = max(1.0, observation.bbox_pt[3] - observation.bbox_pt[1])
    tolerance = max(1.5, text_height * 0.35)
    for line in page.lines:
        near_start = _point_near_bbox(line.start_pt, observation.bbox_pt, tolerance)
        near_end = _point_near_bbox(line.end_pt, observation.bbox_pt, tolerance)
        if near_start == near_end:
            continue
        if math.dist(line.start_pt, line.end_pt) < text_height * 1.5:
            continue
        return True
    return False


def _room_label_rejection_reason(name: str) -> str | None:
    """Return why a cleaned text is not plausible as a room label, else None.

    These are lexical exclusions only. Position still establishes room-label
    semantics through the enclosure scoping, so arbitrary project-specific
    labels stay eligible.
    """
    if _is_dimension_pattern_text(name):
        return "dimension_string"
    if _KEYNOTE_RE.match(name):
        return "keynote_string"
    if _is_title_block_string(name):
        return "title_block_string"
    if _SHEET_NUMBER_RE.fullmatch(name):
        return "sheet_number"
    if _SCALE_STRING_RE.fullmatch(name):
        return "scale_string"
    if _NOTE_NUMBER_PREFIX_RE.match(name):
        return "note_number_prefix"
    if name.endswith(".") or len(name.split()) > _ROOM_NOTE_MAX_WORDS:
        return "sentence_note"
    if len(name) == 1:
        return "single_character"
    if not any(ch.isalpha() for ch in name) and not _ROOM_NUMBER_RE.fullmatch(name):
        return "dimension_string"
    return None


def _room_label_candidate_with_reason(
    page: PdfPageObservation,
    observation: PdfTextObservation,
) -> tuple[_RoomLabel | None, str | None]:
    """Return the label candidate for one text, or why there is none."""
    text = _clean_text(observation.text)
    if not text:
        return None, None

    # CAD blocks can retain microscopic attribute strings in their PDF text
    # layer. Their presence inside a closed outline is not a readable room
    # designation. This uses observed paper-space size only, never a lexical
    # allowlist; unknown font evidence retains the existing behavior.
    if observation.font_size_pt is not None and observation.font_size_pt < 0.1:
        return None, "non_display_text"

    explicit = _EXPLICIT_ROOM_LABEL_RE.match(text)
    name = _clean_text(explicit.group(1)) if explicit else text
    if not name:
        return None, None

    reason = _room_label_rejection_reason(name)
    if reason is not None:
        return None, reason
    room_number_pattern = bool(_ROOM_NUMBER_RE.fullmatch(name))
    leader_number = (
        room_number_pattern
        and _has_unique_room_id_leader_near_text(page, observation)
    )
    if _is_leader_tag(page, observation) and not leader_number:
        return None, "leader_tag"

    return (
        _RoomLabel(
            observation=observation,
            name=name,
            anchor=_anchor(name),
            usage=None,
            confidence=0.98 if explicit else 0.88,
            source_observations=(observation,),
            room_number_pattern=room_number_pattern,
            pairing_only=(
                bool(_SHORT_BARE_NUMBER_RE.fullmatch(name)) or leader_number
            ),
        ),
        None,
    )


def _room_label_candidate(
    page: PdfPageObservation,
    observation: PdfTextObservation,
) -> _RoomLabel | None:
    return _room_label_candidate_with_reason(page, observation)[0]


def _pair_adjacent_room_number_and_name(
    page: PdfPageObservation,
    labels: tuple[_RoomLabel, ...],
) -> tuple[_RoomLabel, ...]:
    if len(labels) < 2:
        return labels

    page_median = _page_median_font_size(page)
    used_ids: set[str] = set()
    combined: list[_RoomLabel] = []
    ordered_numbers = sorted(
        (label for label in labels if label.room_number_pattern),
        key=lambda item: (item.observation.element_id, item.anchor),
    )
    for number in ordered_numbers:
        number_obs = number.observation
        number_size = _room_label_font_size(number)
        candidates: list[tuple[float, float, str, _RoomLabel]] = []
        for name in labels:
            if name is number or name.room_number_pattern:
                continue
            if name.observation.element_id in used_ids:
                continue
            name_obs = name.observation
            name_size = _room_label_font_size(name)
            vertical_gap = abs(name_obs.center_pt[1] - number_obs.center_pt[1])
            if vertical_gap <= max(1.0, 0.35 * max(name_size, number_size)):
                continue
            if vertical_gap > max(18.0, 2.4 * page_median):
                continue
            horizontal_gap = abs(name_obs.center_pt[0] - number_obs.center_pt[0])
            half_span = max(
                name_obs.bbox_pt[2] - name_obs.bbox_pt[0],
                number_obs.bbox_pt[2] - number_obs.bbox_pt[0],
                12.0,
            ) / 2.0
            if horizontal_gap > half_span + page_median:
                continue
            if name_size < page_median * 0.70:
                continue
            candidates.append(
                (vertical_gap, horizontal_gap, name_obs.element_id, name)
            )
        if not candidates:
            continue
        _, _, _, name = min(candidates)
        observations = tuple(
            sorted(
                (name.observation, number.observation),
                key=lambda item: (-item.center_pt[1], item.element_id),
            )
        )
        display_parts = []
        for item in observations:
            candidate = _clean_text(item.text)
            explicit = _EXPLICIT_ROOM_LABEL_RE.match(candidate)
            if explicit:
                candidate = _clean_text(explicit.group(1))
            display_parts.append(candidate)
        combined.append(
            _RoomLabel(
                observation=number.observation,
                name=" ".join(display_parts),
                anchor=number.anchor,
                usage=None,
                confidence=min(0.94, max(number.confidence, name.confidence) + 0.04),
                source_observations=observations,
                room_number_pattern=True,
            )
        )
        used_ids.update(
            (number.observation.element_id, name.observation.element_id)
        )

    result = [
        label
        for label in labels
        if label.observation.element_id not in used_ids and not label.pairing_only
    ]
    result.extend(combined)
    return tuple(
        sorted(
            result,
            key=lambda item: (
                item.anchor,
                tuple(obs.element_id for obs in _room_label_sources(item)),
            ),
        )
    )


def _pair_adjacent_room_number_and_name_unambiguous(
    page: PdfPageObservation,
    labels: tuple[_RoomLabel, ...],
) -> tuple[tuple[_RoomLabel, ...], tuple[tuple[str, ...], ...]]:
    """Pair only unique adjacent tag rows before layered identity deduplication.

    The legacy label selector keeps its ranking behavior. The layered-region
    path uses this stricter variant so duplicate room names are separated by
    their paired source numbers, while a row with multiple plausible names or
    numbers remains explicit ambiguity rather than an arbitrary pairing.
    """
    if len(labels) < 2:
        return labels, ()

    page_median = _page_median_font_size(page)
    ordered_numbers = sorted(
        (label for label in labels if label.room_number_pattern),
        key=lambda item: (item.observation.element_id, item.anchor),
    )
    names = tuple(label for label in labels if not label.room_number_pattern)
    candidates_by_number: dict[str, tuple[_RoomLabel, ...]] = {}
    name_claims: dict[str, int] = {}
    for number in ordered_numbers:
        number_obs = number.observation
        number_size = _room_label_font_size(number)
        candidates: list[_RoomLabel] = []
        for name in names:
            name_obs = name.observation
            name_size = _room_label_font_size(name)
            vertical_gap = abs(name_obs.center_pt[1] - number_obs.center_pt[1])
            if vertical_gap <= max(1.0, 0.35 * max(name_size, number_size)):
                continue
            if vertical_gap > max(18.0, 2.4 * page_median):
                continue
            horizontal_gap = abs(name_obs.center_pt[0] - number_obs.center_pt[0])
            half_span = max(
                name_obs.bbox_pt[2] - name_obs.bbox_pt[0],
                number_obs.bbox_pt[2] - number_obs.bbox_pt[0],
                12.0,
            ) / 2.0
            if horizontal_gap > half_span + page_median:
                continue
            if name_size < page_median * 0.70:
                continue
            candidates.append(name)
        ordered = tuple(sorted(
            candidates,
            key=lambda item: (
                abs(item.observation.center_pt[1] - number_obs.center_pt[1]),
                abs(item.observation.center_pt[0] - number_obs.center_pt[0]),
                item.observation.element_id,
            ),
        ))
        candidates_by_number[number.observation.element_id] = ordered
        for name in ordered:
            name_claims[name.observation.element_id] = (
                name_claims.get(name.observation.element_id, 0) + 1
            )

    combined: list[_RoomLabel] = []
    used_ids: set[str] = set()
    ambiguous: list[tuple[str, ...]] = []
    for number in ordered_numbers:
        candidates = candidates_by_number[number.observation.element_id]
        if not candidates:
            continue
        if len(candidates) != 1:
            ambiguous.append(tuple(sorted((
                number.observation.element_id,
                *(item.observation.element_id for item in candidates),
            ))))
            continue
        name = candidates[0]
        if name_claims.get(name.observation.element_id) != 1:
            competing = [
                other.observation.element_id
                for other in ordered_numbers
                if name in candidates_by_number[other.observation.element_id]
            ]
            ambiguous.append(tuple(sorted((
                name.observation.element_id,
                *(item for item in competing),
                number.observation.element_id,
            ))))
            continue
        if number.observation.element_id in used_ids or name.observation.element_id in used_ids:
            continue
        paired = _pair_adjacent_room_number_and_name(page, (number, name))
        if len(paired) != 1 or len(_room_label_sources(paired[0])) != 2:
            continue
        combined.append(paired[0])
        used_ids.update((number.observation.element_id, name.observation.element_id))

    result = [
        label for label in labels
        if label.observation.element_id not in used_ids and not label.pairing_only
    ]
    result.extend(combined)
    return (
        tuple(sorted(
            result,
            key=lambda item: (
                item.anchor,
                tuple(obs.element_id for obs in _room_label_sources(item)),
            ),
        )),
        tuple(sorted(set(ambiguous))),
    )


def _drop_unpairable_short_numbers(
    page: PdfPageObservation,
    labels: tuple[_RoomLabel, ...],
) -> tuple[_RoomLabel, ...]:
    """Drop short bare numbers that no plausible name label could absorb.

    A short bare number only matters as a pairing partner for an adjacent
    room name. When no name label sits within the same proximity bounds the
    enclosure-scoped pairing uses, the number could never pair, so keeping it
    would turn a stray keynote or detail digit into a room. Number patterns
    beyond the short form ("214", "A102") keep the existing number-only room
    behaviour. The authoritative pairing stays enclosure-scoped in
    ``_pair_adjacent_room_number_and_name``; this is an eligibility prefilter.
    """
    if not any(label.pairing_only for label in labels):
        return labels
    names = [label for label in labels if not label.room_number_pattern]
    if not names:
        return tuple(label for label in labels if not label.pairing_only)
    page_median = _page_median_font_size(page)
    kept: list[_RoomLabel] = []
    for label in labels:
        if not label.pairing_only:
            kept.append(label)
            continue
        number_size = _room_label_font_size(label)
        number_obs = label.observation
        for name in names:
            name_obs = name.observation
            name_size = _room_label_font_size(name)
            vertical_gap = abs(name_obs.center_pt[1] - number_obs.center_pt[1])
            if vertical_gap <= max(1.0, 0.35 * max(name_size, number_size)):
                continue
            if vertical_gap > max(18.0, 2.4 * page_median):
                continue
            horizontal_gap = abs(name_obs.center_pt[0] - number_obs.center_pt[0])
            half_span = max(
                name_obs.bbox_pt[2] - name_obs.bbox_pt[0],
                number_obs.bbox_pt[2] - number_obs.bbox_pt[0],
                12.0,
            ) / 2.0
            if horizontal_gap > half_span + page_median:
                continue
            if name_size < page_median * 0.70:
                continue
            kept.append(label)
            break
    return tuple(kept)


def _room_labels(page: PdfPageObservation) -> tuple[_RoomLabel, ...]:
    return _drop_unpairable_short_numbers(
        page,
        tuple(
            sorted(
                (
                    label
                    for observation in page.texts
                    if (label := _room_label_candidate(page, observation)) is not None
                ),
                key=lambda item: (item.anchor, item.observation.element_id),
            )
        ),
    )


def _room_labels_with_rejections(
    page: PdfPageObservation,
) -> tuple[tuple[_RoomLabel, ...], dict[str, int]]:
    """Room labels plus deterministic counts of rejected candidate texts.

    Counts cover the lexical exclusions, leader tags, and the short bare
    numbers dropped for having no name label they could pair with.
    """
    counts: dict[str, int] = {}
    labels: list[_RoomLabel] = []
    for observation in page.texts:
        label, reason = _room_label_candidate_with_reason(page, observation)
        if label is not None:
            labels.append(label)
        if reason is not None:
            counts[reason] = counts.get(reason, 0) + 1
    ordered = tuple(
        sorted(
            labels,
            key=lambda item: (item.anchor, item.observation.element_id),
        )
    )
    kept = _drop_unpairable_short_numbers(page, ordered)
    dropped_short = len(ordered) - len(kept)
    if dropped_short:
        counts["bare_number"] = counts.get("bare_number", 0) + dropped_short
    return kept, {key: counts[key] for key in sorted(counts)}


def _record_room_label_rejections(
    page: PdfPageObservation,
    ambiguities: list[dict[str, object]],
) -> tuple[_RoomLabel, ...]:
    """Record one per-page summary of unused room-label candidates.

    The record replaces per-text room noise with a single deterministic
    counter entry; it never blocks geometry.
    """
    rooms, counts = _room_labels_with_rejections(page)
    if counts:
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "room_label_candidates_rejected",
                "detail": (
                    "text that is not plausible as a room label was recorded, "
                    "not used as one"
                ),
                "rejected_counts": counts,
            }
        )
    return rooms


def _polygon_center_and_radius(
    polygon: tuple[tuple[float, float], ...],
) -> tuple[tuple[float, float], float]:
    center = (
        sum(point[0] for point in polygon) / len(polygon),
        sum(point[1] for point in polygon) / len(polygon),
    )
    radius = max(math.dist(center, point) for point in polygon)
    return center, max(radius, 1e-9)


def _label_candidate_summary(
    room: _RoomLabel,
    ranking: dict[str, object],
) -> dict[str, object]:
    return {
        "text": room.name,
        "source_text_elements": [
            item.element_id for item in _room_label_sources(room)
        ],
        "score": ranking["score"],
        "centrality": ranking["centrality"],
        "font_size_pt": ranking["font_size_pt"],
        "font_size_ratio": ranking["font_size_ratio"],
        "room_number_pattern": room.room_number_pattern,
    }


def _select_room_label(
    page: PdfPageObservation,
    rooms: Iterable[_RoomLabel],
    polygon: tuple[tuple[float, float], ...],
    ambiguities: list[dict[str, object]],
    *,
    transform: _Transform2D | None = None,
    enclosure_attributes: dict[str, object] | None = None,
) -> _RoomLabel | None:
    candidates = _pair_adjacent_room_number_and_name(page, tuple(rooms))
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    center, radius = _polygon_center_and_radius(polygon)
    page_median = _page_median_font_size(page)
    ranked: list[tuple[_RoomLabel, dict[str, object]]] = []
    for room in candidates:
        point = _room_label_center_pt(room)
        if transform is not None:
            point = transform.apply(point)
        centrality = max(0.0, 1.0 - math.dist(point, center) / radius)
        font_size = _room_label_font_size(room)
        font_ratio = font_size / page_median if page_median > 0 else 1.0
        font_score = min(1.0, max(0.0, font_ratio / 1.5))
        score = (
            0.60 * centrality
            + 0.25 * font_score
            + 0.15 * (1.0 if room.room_number_pattern else 0.0)
        )
        ranked.append(
            (
                room,
                {
                    "score": round(score, 6),
                    "centrality": round(centrality, 6),
                    "font_size_pt": round(font_size, 6),
                    "page_median_font_size_pt": round(page_median, 6),
                    "font_size_ratio": round(font_ratio, 6),
                },
            )
        )

    ranked.sort(
        key=lambda item: (
            -float(item[1]["score"]),
            -float(item[1]["centrality"]),
            -float(item[1]["font_size_ratio"]),
            -int(item[0].room_number_pattern),
            item[0].anchor,
            tuple(obs.element_id for obs in _room_label_sources(item[0])),
        )
    )
    winner, winner_ranking = ranked[0]
    runner_ups = [
        _label_candidate_summary(room, ranking)
        for room, ranking in ranked[1:]
    ]
    selection_provenance: dict[str, object] = {
        "selection_method": "enclosure_room_label_ranking",
        "score": winner_ranking["score"],
        "centrality": winner_ranking["centrality"],
        "font_size_pt": winner_ranking["font_size_pt"],
        "page_median_font_size_pt": winner_ranking["page_median_font_size_pt"],
        "font_size_ratio": winner_ranking["font_size_ratio"],
        "room_number_pattern": winner.room_number_pattern,
        "source_text_elements": [
            item.element_id for item in _room_label_sources(winner)
        ],
        "runner_ups": runner_ups,
    }
    selected_confidence = winner.confidence
    if ranked[1][1]["score"] is not None:
        margin = float(winner_ranking["score"]) - float(ranked[1][1]["score"])
        if margin <= _ROOM_LABEL_AMBIGUITY_MARGIN + 1e-12:
            selected_confidence = min(selected_confidence, 0.65)
            ambiguity = {
                "page": page.page_number,
                "code": "multiple_room_labels_in_enclosure",
                "detail": (
                    "top two room-label candidates are within the ranking margin; "
                    "the deterministic top candidate was retained with reduced confidence"
                ),
                "ranking_margin": round(margin, 6),
                "ambiguity_margin": _ROOM_LABEL_AMBIGUITY_MARGIN,
                "selected": _label_candidate_summary(winner, winner_ranking),
                "runner_up": _label_candidate_summary(*ranked[1]),
            }
            if enclosure_attributes:
                ambiguity.update(enclosure_attributes)
            ambiguities.append(ambiguity)

    return replace(
        winner,
        confidence=selected_confidence,
        selection_provenance=selection_provenance,
    )

def _inside(bbox: tuple[float, float, float, float], point: tuple[float, float]) -> bool:
    return bbox[0] <= point[0] <= bbox[2] and bbox[1] <= point[1] <= bbox[3]


def _is_sheet_frame_enclosure(
    page: PdfPageObservation,
    bbox: tuple[float, float, float, float],
) -> bool:
    """Reject an almost page-sized ruled frame as a room or wall enclosure.

    The source plan may fill a large drawing field, so require both near-page
    coverage and proximity to all four media edges. Ordinary room enclosures
    need not be rectangular, but the current rectangle recognizers do.
    """

    x0, y0, x1, y1 = bbox
    width = page.width_pt
    height = page.height_pt
    return (
        (x1 - x0) >= 0.75 * width
        and (y1 - y0) >= 0.85 * height
        and x0 <= 0.10 * width
        and y0 <= 0.10 * height
        and x1 >= 0.85 * width
        and y1 >= 0.90 * height
    )


def _bbox_inside_any_box(
    bbox: tuple[float, float, float, float],
    containers: tuple[tuple[float, float, float, float], ...],
    tolerance_pt: float = 2.0,
) -> bool:
    x0, y0, x1, y1 = bbox
    return any(
        x0 >= cx0 - tolerance_pt
        and y0 >= cy0 - tolerance_pt
        and x1 <= cx1 + tolerance_pt
        and y1 <= cy1 + tolerance_pt
        for cx0, cy0, cx1, cy1 in containers
    )


def _shell_candidates(
    page: PdfPageObservation,
    scale: _Scale,
    rooms: tuple[_RoomLabel, ...],
    options: ImportOptions,
    ambiguities: list[dict[str, object]],
    *,
    excluded_boxes: tuple[tuple[float, float, float, float], ...] = (),
) -> tuple[_Shell, ...]:
    candidates: list[tuple[float, float, PdfRectObservation, PdfRectObservation]] = []
    rejected_frames = 0
    for outer in page.rects:
        if _is_sheet_frame_enclosure(page, outer.bbox_pt):
            rejected_frames += 1
            continue
        if excluded_boxes and _bbox_inside_any_box(outer.bbox_pt, excluded_boxes):
            continue
        for inner in page.rects:
            if outer is inner:
                continue
            ox0, oy0, ox1, oy1 = outer.bbox_pt
            ix0, iy0, ix1, iy1 = inner.bbox_pt
            if not (ox0 < ix0 < ix1 < ox1 and oy0 < iy0 < iy1 < oy1):
                continue
            tx_left = (ix0 - ox0) * scale.meters_per_point
            tx_right = (ox1 - ix1) * scale.meters_per_point
            ty_bottom = (iy0 - oy0) * scale.meters_per_point
            ty_top = (oy1 - iy1) * scale.meters_per_point
            thickness_x = (tx_left + tx_right) / 2.0
            thickness_y = (ty_bottom + ty_top) / 2.0
            if not (options.min_wall_thickness_m <= thickness_x <= options.max_wall_thickness_m):
                continue
            if not (options.min_wall_thickness_m <= thickness_y <= options.max_wall_thickness_m):
                continue
            if abs(tx_left - tx_right) > max(0.03, thickness_x * 0.35):
                continue
            if abs(ty_bottom - ty_top) > max(0.03, thickness_y * 0.35):
                continue
            if inner.width_pt * scale.meters_per_point < options.min_space_span_m:
                continue
            if inner.height_pt * scale.meters_per_point < options.min_space_span_m:
                continue
            area_m2 = inner.width_pt * inner.height_pt * scale.meters_per_point**2
            asymmetry = abs(thickness_x - thickness_y)
            candidates.append((area_m2, asymmetry, outer, inner))
    if rejected_frames:
        ambiguities.append({
            "page": page.page_number,
            "code": "sheet_frame_enclosure_rejected",
            "detail": "near-page ruled frame is not building geometry",
            "rejected_rectangle_count": rejected_frames,
        })

    rooms_by_pair: dict[
        tuple[str, str],
        tuple[PdfRectObservation, PdfRectObservation, list[_RoomLabel]],
    ] = {}
    for room in sorted(rooms, key=lambda item: (item.anchor, item.observation.element_id)):
        containing = [
            item
            for item in candidates
            if _inside(item[3].bbox_pt, _room_label_center_pt(room))
        ]
        if not containing:
            continue
        _, _, outer, inner = min(
            containing,
            key=lambda item: (
                item[0],
                item[1],
                item[2].element_id,
                item[3].element_id,
            ),
        )
        pair = (outer.element_id, inner.element_id)
        if pair not in rooms_by_pair:
            rooms_by_pair[pair] = (outer, inner, [])
        rooms_by_pair[pair][2].append(room)

    selected: list[_Shell] = []
    for pair in sorted(rooms_by_pair):
        outer, inner, contained_rooms = rooms_by_pair[pair]
        ix0, iy0, ix1, iy1 = inner.bbox_pt
        polygon = ((ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1))
        room = _select_room_label(
            page,
            contained_rooms,
            polygon,
            ambiguities,
            enclosure_attributes={"source_rectangles": list(pair)},
        )
        if room is None:
            continue
        ox0, oy0, ox1, oy1 = outer.bbox_pt
        selected.append(
            _Shell(
                outer=_ShellBoundary(
                    bbox_pt=outer.bbox_pt,
                    source_element_ids=(outer.element_id,),
                    source_kind="rect",
                ),
                inner=_ShellBoundary(
                    bbox_pt=inner.bbox_pt,
                    source_element_ids=(inner.element_id,),
                    source_kind="rect",
                ),
                room=room,
                thickness_x_m=((ix0 - ox0) + (ox1 - ix1)) * scale.meters_per_point / 2.0,
                thickness_y_m=((iy0 - oy0) + (oy1 - iy1)) * scale.meters_per_point / 2.0,
            )
        )

    duplicate_selected_anchors = {
        shell.room.anchor
        for shell in selected
        if sum(item.room.anchor == shell.room.anchor for item in selected) > 1
    }
    for anchor in sorted(duplicate_selected_anchors):
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "duplicate_room_label",
                "detail": (
                    f"selected room label {anchor!r} is not unique on the level; "
                    "those enclosures are not promoted"
                ),
            }
        )
    if duplicate_selected_anchors:
        selected = [
            shell for shell in selected if shell.room.anchor not in duplicate_selected_anchors
        ]

    if candidates and not selected and not rooms:
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "unlabeled_enclosure",
                "detail": "wall-like nested rectangles were found but no stable room/space label anchors their identity",
            }
        )
    return tuple(selected)

def _axis_bucket(value: float) -> int:
    return int(round(value / _VECTOR_AXIS_TOLERANCE_PT))


def _ordinary_vector_rect_loops(page: PdfPageObservation) -> tuple[_ShellBoundary, ...]:
    """Resolve exact closed rectangular loops from ordinary untagged line primitives.

    This intentionally recognizes only one conservative vector family. Lines must
    be axis-aligned within a tight PDF-point tolerance and four distinct source
    elements must close the same rectangle. Tagged/native lines stay owned by the
    existing native-MCID wall path.
    """

    horizontal: dict[tuple[int, int], list[tuple[float, float, float, PdfLineObservation]]] = {}
    vertical: dict[tuple[int, int, int], list[tuple[float, float, float, PdfLineObservation]]] = {}

    for line in page.lines:
        if line.native_id:
            continue
        ax, ay = line.start_pt
        bx, by = line.end_pt
        dx = bx - ax
        dy = by - ay
        if abs(dy) <= _VECTOR_AXIS_TOLERANCE_PT and abs(dx) > _VECTOR_AXIS_TOLERANCE_PT:
            x0, x1 = sorted((ax, bx))
            y = (ay + by) / 2.0
            horizontal.setdefault((_axis_bucket(x0), _axis_bucket(x1)), []).append((x0, x1, y, line))
        elif abs(dx) <= _VECTOR_AXIS_TOLERANCE_PT and abs(dy) > _VECTOR_AXIS_TOLERANCE_PT:
            y0, y1 = sorted((ay, by))
            x = (ax + bx) / 2.0
            vertical.setdefault(
                (_axis_bucket(x), _axis_bucket(y0), _axis_bucket(y1)),
                [],
            ).append((x, y0, y1, line))

    by_bbox: dict[
        tuple[int, int, int, int],
        dict[tuple[str, ...], tuple[float, float, float, float]],
    ] = {}
    for _, horizontals in sorted(horizontal.items()):
        ordered = sorted(horizontals, key=lambda item: (item[2], item[3].element_id))
        for index, lower in enumerate(ordered):
            for upper in ordered[index + 1 :]:
                if upper[2] - lower[2] <= _VECTOR_AXIS_TOLERANCE_PT:
                    continue
                x0 = (lower[0] + upper[0]) / 2.0
                x1 = (lower[1] + upper[1]) / 2.0
                y0 = lower[2]
                y1 = upper[2]
                left = vertical.get(
                    (_axis_bucket(x0), _axis_bucket(y0), _axis_bucket(y1)),
                    [],
                )
                right = vertical.get(
                    (_axis_bucket(x1), _axis_bucket(y0), _axis_bucket(y1)),
                    [],
                )
                for left_item in left:
                    for right_item in right:
                        if left_item[3].element_id == right_item[3].element_id:
                            continue
                        if not (
                            abs(left_item[0] - x0) <= _VECTOR_AXIS_TOLERANCE_PT
                            and abs(right_item[0] - x1) <= _VECTOR_AXIS_TOLERANCE_PT
                            and abs(left_item[1] - y0) <= _VECTOR_AXIS_TOLERANCE_PT
                            and abs(left_item[2] - y1) <= _VECTOR_AXIS_TOLERANCE_PT
                            and abs(right_item[1] - y0) <= _VECTOR_AXIS_TOLERANCE_PT
                            and abs(right_item[2] - y1) <= _VECTOR_AXIS_TOLERANCE_PT
                        ):
                            continue
                        bbox = (
                            (lower[0] + upper[0] + 2.0 * left_item[0]) / 4.0,
                            (2.0 * lower[2] + left_item[1] + right_item[1]) / 4.0,
                            (lower[1] + upper[1] + 2.0 * right_item[0]) / 4.0,
                            (2.0 * upper[2] + left_item[2] + right_item[2]) / 4.0,
                        )
                        ids = tuple(
                            sorted(
                                {
                                    lower[3].element_id,
                                    upper[3].element_id,
                                    left_item[3].element_id,
                                    right_item[3].element_id,
                                }
                            )
                        )
                        if len(ids) != 4:
                            continue
                        key = tuple(_axis_bucket(value) for value in bbox)
                        by_bbox.setdefault(key, {})[ids] = bbox

    result: list[_ShellBoundary] = []
    for key in sorted(by_bbox):
        source_sets = by_bbox[key]
        # Multiple distinct four-line proofs for the same loop are not selected
        # by ordering. Leave that boundary unsupported instead.
        if len(source_sets) != 1:
            continue
        ids, bbox = next(iter(source_sets.items()))
        if bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
            continue
        result.append(
            _ShellBoundary(
                bbox_pt=bbox,
                source_element_ids=ids,
                source_kind="ordinary_vector_line_loop",
            )
        )
    return tuple(result)


def _ordinary_vector_shell_candidates(
    page: PdfPageObservation,
    scale: _Scale,
    rooms: tuple[_RoomLabel, ...],
    options: ImportOptions,
    ambiguities: list[dict[str, object]],
    *,
    excluded_room_anchors: set[str],
    excluded_boxes: tuple[tuple[float, float, float, float], ...] = (),
) -> tuple[_Shell, ...]:
    raw_loops = _ordinary_vector_rect_loops(page)
    loops = tuple(
        loop for loop in raw_loops
        if not _is_sheet_frame_enclosure(page, loop.bbox_pt)
        and not (excluded_boxes and _bbox_inside_any_box(loop.bbox_pt, excluded_boxes))
    )
    if len(loops) != len(raw_loops):
        ambiguities.append({
            "page": page.page_number,
            "code": "sheet_frame_enclosure_rejected",
            "detail": "near-page ruled frame is not building geometry",
            "rejected_loop_count": len(raw_loops) - len(loops),
        })
    candidates: list[tuple[float, float, _ShellBoundary, _ShellBoundary]] = []
    for outer in loops:
        for inner in loops:
            if outer is inner:
                continue
            ox0, oy0, ox1, oy1 = outer.bbox_pt
            ix0, iy0, ix1, iy1 = inner.bbox_pt
            if not (ox0 < ix0 < ix1 < ox1 and oy0 < iy0 < iy1 < oy1):
                continue
            tx_left = (ix0 - ox0) * scale.meters_per_point
            tx_right = (ox1 - ix1) * scale.meters_per_point
            ty_bottom = (iy0 - oy0) * scale.meters_per_point
            ty_top = (oy1 - iy1) * scale.meters_per_point
            thickness_x = (tx_left + tx_right) / 2.0
            thickness_y = (ty_bottom + ty_top) / 2.0
            if not (options.min_wall_thickness_m <= thickness_x <= options.max_wall_thickness_m):
                continue
            if not (options.min_wall_thickness_m <= thickness_y <= options.max_wall_thickness_m):
                continue
            if abs(tx_left - tx_right) > max(0.03, thickness_x * 0.35):
                continue
            if abs(ty_bottom - ty_top) > max(0.03, thickness_y * 0.35):
                continue
            if inner.width_pt * scale.meters_per_point < options.min_space_span_m:
                continue
            if inner.height_pt * scale.meters_per_point < options.min_space_span_m:
                continue
            area_m2 = inner.width_pt * inner.height_pt * scale.meters_per_point**2
            asymmetry = abs(thickness_x - thickness_y)
            candidates.append((area_m2, asymmetry, outer, inner))

    assignments: dict[
        tuple[str, str],
        tuple[_ShellBoundary, _ShellBoundary, float, str, list[_RoomLabel]],
    ] = {}

    for room in sorted(rooms, key=lambda item: (item.anchor, item.observation.element_id)):
        if room.anchor in excluded_room_anchors:
            continue
        room_center = _room_label_center_pt(room)
        containing = [
            item
            for item in candidates
            if _inside(item[3].bbox_pt, room_center)
        ]
        if containing:
            containing.sort(
                key=lambda item: (
                    item[0],
                    item[1],
                    item[2].element_id,
                    item[3].element_id,
                )
            )
            if len(containing) != 1:
                ambiguities.append(
                    {
                        "page": page.page_number,
                        "code": "ordinary_vector_enclosure_ambiguous",
                        "detail": (
                            f"room {room.anchor!r} is contained by multiple supported ordinary "
                            "vector wall enclosures; none was selected by extraction order"
                        ),
                        "room_anchor": room.anchor,
                        "source_boundaries": [
                            {
                                "outer": list(item[2].source_element_ids),
                                "inner": list(item[3].source_element_ids),
                            }
                            for item in containing
                        ],
                    }
                )
                continue
            _, _, outer, inner = containing[0]
            pair = (outer.element_id, inner.element_id)
            if pair not in assignments:
                assignments[pair] = (
                    outer,
                    inner,
                    0.86,
                    "ordinary_vector_line_loops",
                    [],
                )
            assignments[pair][4].append(room)
            continue

        single_loops = [
            loop
            for loop in loops
            if _inside(loop.bbox_pt, room_center)
            and loop.width_pt * scale.meters_per_point >= options.min_space_span_m
            and loop.height_pt * scale.meters_per_point >= options.min_space_span_m
        ]
        if len(single_loops) == 1:
            boundary = single_loops[0]
            bx0, by0, bx1, by1 = boundary.bbox_pt
            boundary_width = bx1 - bx0
            boundary_height = by1 - by0
            min_offset_pt = options.min_wall_thickness_m / scale.meters_per_point
            max_offset_pt = options.max_wall_thickness_m / scale.meters_per_point
            partial_sides: set[str] = set()
            for line in page.lines:
                if line.native_id:
                    continue
                ax, ay = line.start_pt
                bx, by = line.end_pt
                dx = bx - ax
                dy = by - ay
                if (
                    abs(dy) <= _VECTOR_AXIS_TOLERANCE_PT
                    and abs(dx) >= boundary_width * 0.7
                ):
                    x0, x1 = sorted((ax, bx))
                    y = (ay + by) / 2.0
                    if (
                        x0 >= bx0 - _VECTOR_AXIS_TOLERANCE_PT
                        and x1 <= bx1 + _VECTOR_AXIS_TOLERANCE_PT
                    ):
                        if min_offset_pt <= y - by0 <= max_offset_pt:
                            partial_sides.add("south")
                        if min_offset_pt <= by1 - y <= max_offset_pt:
                            partial_sides.add("north")
                elif (
                    abs(dx) <= _VECTOR_AXIS_TOLERANCE_PT
                    and abs(dy) >= boundary_height * 0.7
                ):
                    y0, y1 = sorted((ay, by))
                    x = (ax + bx) / 2.0
                    if (
                        y0 >= by0 - _VECTOR_AXIS_TOLERANCE_PT
                        and y1 <= by1 + _VECTOR_AXIS_TOLERANCE_PT
                    ):
                        if min_offset_pt <= x - bx0 <= max_offset_pt:
                            partial_sides.add("west")
                        if min_offset_pt <= bx1 - x <= max_offset_pt:
                            partial_sides.add("east")
            if not partial_sides:
                pair = (boundary.element_id, boundary.element_id)
                if pair not in assignments:
                    assignments[pair] = (
                        boundary,
                        boundary,
                        0.68,
                        "ordinary_vector_single_loop_space",
                        [],
                    )
                assignments[pair][4].append(room)
                continue
            single_loops = []

        if single_loops or any(_inside(loop.bbox_pt, room_center) for loop in loops):
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "ordinary_vector_enclosure_unresolved",
                    "detail": (
                        f"ordinary vector boundaries surround room {room.anchor!r} "
                        "but do not prove one unique supported room enclosure"
                    ),
                    "room_anchor": room.anchor,
                }
            )

    selected: list[_Shell] = []
    for pair in sorted(assignments):
        outer, inner, geometry_confidence, recognition_method, contained_rooms = assignments[pair]
        ix0, iy0, ix1, iy1 = inner.bbox_pt
        polygon = ((ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1))
        enclosure_attributes: dict[str, object]
        if outer is inner:
            enclosure_attributes = {
                "source_boundaries": {"boundary": list(inner.source_element_ids)}
            }
        else:
            enclosure_attributes = {
                "source_boundaries": {
                    "outer": list(outer.source_element_ids),
                    "inner": list(inner.source_element_ids),
                }
            }
        room = _select_room_label(
            page,
            contained_rooms,
            polygon,
            ambiguities,
            enclosure_attributes=enclosure_attributes,
        )
        if room is None:
            continue
        if recognition_method == "ordinary_vector_single_loop_space":
            thickness_x_m = 0.0
            thickness_y_m = 0.0
        else:
            ox0, oy0, ox1, oy1 = outer.bbox_pt
            thickness_x_m = ((ix0 - ox0) + (ox1 - ix1)) * scale.meters_per_point / 2.0
            thickness_y_m = ((iy0 - oy0) + (oy1 - iy1)) * scale.meters_per_point / 2.0
        selected.append(
            _Shell(
                outer=outer,
                inner=inner,
                room=room,
                thickness_x_m=thickness_x_m,
                thickness_y_m=thickness_y_m,
                geometry_confidence=geometry_confidence,
                recognition_method=recognition_method,
            )
        )

    duplicate_selected_anchors = {
        shell.room.anchor
        for shell in selected
        if sum(item.room.anchor == shell.room.anchor for item in selected) > 1
    }
    for anchor in sorted(duplicate_selected_anchors):
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "duplicate_room_label",
                "detail": (
                    f"selected room label {anchor!r} is not unique on the level; "
                    "those enclosures are not promoted"
                ),
            }
        )
    if duplicate_selected_anchors:
        selected = [
            shell for shell in selected if shell.room.anchor not in duplicate_selected_anchors
        ]

    if candidates and not rooms:
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "unlabeled_enclosure",
                "detail": (
                    "paired closed ordinary vector wall loops were found but no stable "
                    "room/space label anchors their identity"
                ),
            }
        )
    return tuple(selected)


def _provenance(
    source_id: str,
    page_number: int,
    *,
    method: str,
    confidence: float,
    source_element_id: str | None = None,
    attributes: dict[str, object] | None = None,
) -> tuple[Provenance, ...]:
    return (
        Provenance(
            source_kind="architectural_pdf",
            derivation=DERIVATION_OBSERVED,
            source_id=source_id,
            source_element_id=source_element_id,
            page=page_number,
            method=method,
            confidence=confidence,
            attributes=attributes or {},
        ),
    )


def _polygon_from_bbox(
    bbox: tuple[float, float, float, float],
    transform: _Transform2D,
    z: float,
) -> Polygon3D:
    x0, y0, x1, y1 = bbox
    points = []
    for source in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        x, y = transform.apply(source)
        points.append(Point3(x=x, y=y, z=z))
    return Polygon3D(points=tuple(points))


def _point3(source: tuple[float, float], transform: _Transform2D, z: float) -> Point3:
    x, y = transform.apply(source)
    return Point3(x=x, y=y, z=z)


def _layered_region_space(
    region: LayeredRoomRegion,
    room: _RoomLabel,
    page: PdfPageObservation,
    transform: _Transform2D,
    scale: _Scale,
    level: Level,
    level_info: _LevelInfo,
    source_id: str,
) -> Space:
    confidence = min(room.confidence, scale.confidence, transform.confidence, 0.64)
    identity = f"{source_id}|level:{level_info.anchor}|room:{room.anchor}"
    room_label_source_ids = sorted({
        item.element_id for item in _room_label_sources(room)
    })
    source_evidence = {
        "source_wall_elements": list(region.source_wall_ids),
        "source_opening_elements": list(region.source_opening_ids),
        "opening_closure_count": region.closure_count,
        "raster_resolution_pt": 1.0,
        "height_status": "unresolved",
        "wall_thickness_status": "unresolved",
    }
    if len(room_label_source_ids) > 1:
        source_evidence["source_room_label_elements"] = room_label_source_ids
    if region.source_glazing_ids:
        source_evidence["source_glazing_elements"] = list(region.source_glazing_ids)
    if region.source_mullion_ids:
        source_evidence["source_mullion_elements"] = list(region.source_mullion_ids)
    if region.source_leader_ids:
        source_evidence["source_room_id_leader_elements"] = list(region.source_leader_ids)
    if region.source_glazing_ids or region.source_mullion_ids or region.source_leader_ids:
        source_evidence["spatial_interpretation"] = "inferred_from_observed_vectors"
    space_attributes = {
        "identity_anchor": room.anchor,
        "recognition": "layered_wall_opening_region",
        "geometry_derivation": "inferred_from_observed_vectors",
        "label_source_element_id": room.observation.element_id,
    }
    if len(room_label_source_ids) > 1:
        space_attributes["label_source_element_ids"] = room_label_source_ids
    return Space(
        id=stable_id("space", identity),
        name=room.name,
        level_id=level.id,
        footprint=Polygon3D(points=tuple(
            _point3(point, transform, level.elevation_m) for point in region.polygon_pt
        )),
        height_m=None,
        usage=room.usage,
        confidence=confidence,
        provenance=(
            Provenance(
                source_kind="architectural_pdf",
                derivation=DERIVATION_INFERRED,
                source_id=source_id,
                source_element_id=room.observation.element_id,
                page=page.page_number,
                method=(
                    "room interior bounded by observed wall and facade vectors with "
                    "source-supported opening closures"
                    if region.source_glazing_ids or region.source_mullion_ids
                    else "room interior bounded by visible CAD walls and supported opening closures"
                ),
                confidence=confidence,
                attributes=source_evidence,
            ),
            _provenance(
                source_id,
                page.page_number,
                method=(
                    "room name and number linked by an explicit room-ID leader to a "
                    "bounded source-vector region"
                    if region.source_leader_ids
                    else "room label observed inside closed CAD wall region"
                ),
                confidence=room.confidence,
                source_element_id=room.observation.element_id,
            )[0],
        ),
        attributes={"pdf_architecture": space_attributes},
    )


def _shell_entities(
    shell: _Shell,
    page: PdfPageObservation,
    transform: _Transform2D,
    scale: _Scale,
    level: Level,
    level_info: _LevelInfo,
    room_height: _Measurement | None,
    room_height_blocked: bool,
    source_id: str,
    slab_thickness: tuple[float, str] | None,
    ambiguities: list[dict[str, object]],
) -> tuple[Space, tuple[_WallContext, ...], Slab | None, Ceiling | None]:
    room = shell.room
    identity = f"{source_id}|level:{level_info.anchor}|room:{room.anchor}"
    base_confidence = min(
        room.confidence,
        scale.confidence,
        transform.confidence,
        shell.geometry_confidence,
    )
    footprint = _polygon_from_bbox(shell.inner.bbox_pt, transform, level.elevation_m)
    level_height = level_info.height
    is_single_loop_space = shell.recognition_method == "ordinary_vector_single_loop_space"
    if is_single_loop_space:
        selected_height = None
        selected_scope = None
    elif room_height_blocked:
        selected_height = (
            level_height
            if level_height is not None and level_height.priority >= 3
            else None
        )
        selected_scope = "level" if selected_height is not None else None
    elif (
        room_height is not None
        and (level_height is None or room_height.priority >= level_height.priority)
    ):
        selected_height = room_height
        selected_scope = "room"
    else:
        selected_height = level_height
        selected_scope = "level" if selected_height is not None else None

    resolved_height_m = selected_height.value_m if selected_height is not None else None
    height_confidence = selected_height.confidence if selected_height is not None else 0.0
    height_provenance: tuple[Provenance, ...] = ()
    # Scoped inferred/user height records travel only to owners that canonically have
    # a height_m field (the space and its walls). A ceiling has none -- its
    # assumed condition is the footprint placement, which has no canonical
    # height path to scope to -- so it keeps its existing records.
    qualified_height_provenance: tuple[Provenance, ...] = ()
    if selected_height is not None:
        height_provenance = _provenance(
            source_id,
            selected_height.page_number,
            method=selected_height.method,
            confidence=selected_height.confidence,
            source_element_id=selected_height.source_element_id,
            attributes={
                "field": "height_m",
                "scope": selected_scope,
                "source_text": selected_height.source_text,
            },
        )
        if selected_height.assumed_default:
            qualified_height_provenance = (
                _assumed_level_height_provenance(source_id, selected_height),
            )
        elif selected_height.user_height_override:
            qualified_height_provenance = (
                _user_level_height_provenance(source_id, selected_height),
            )
    space_confidence = (
        min(base_confidence, height_confidence)
        if resolved_height_m is not None
        else base_confidence
    )

    if shell.recognition_method == "ordinary_vector_line_loops":
        space_method = "room label contained by paired closed ordinary vector wall-face loops"
        space_source_attributes: dict[str, object] = {
            "outer_boundary_elements": list(shell.outer.source_element_ids),
            "inner_boundary_elements": list(shell.inner.source_element_ids),
        }
        space_attributes = {
            "pdf_architecture": {
                "identity_anchor": room.anchor,
                "recognition": shell.recognition_method,
            }
        }
    elif shell.recognition_method == "ordinary_vector_single_loop_space":
        space_method = "room label contained by one unique closed ordinary vector boundary"
        space_source_attributes = {
            "boundary_elements": list(shell.inner.source_element_ids),
        }
        space_attributes = {
            "pdf_architecture": {
                "identity_anchor": room.anchor,
                "recognition": shell.recognition_method,
            }
        }
    else:
        space_method = "room label contained by a paired wall rectangle enclosure"
        space_source_attributes = {
            "outer_rect": shell.outer.element_id,
            "inner_rect": shell.inner.element_id,
        }
        space_attributes = {"pdf_architecture": {"identity_anchor": room.anchor}}

    space_attributes["pdf_architecture"].update(
        {
            "label_confidence": room.confidence,
            "label_method": "text_inside_closed_wall_loop",
            "label_source_element_id": room.observation.element_id,
        }
    )
    if len(_room_label_sources(room)) > 1:
        source_text_elements = [
            item.element_id for item in _room_label_sources(room)
        ]
        space_attributes["pdf_architecture"]["label_source_element_ids"] = (
            source_text_elements
        )
        space_source_attributes["source_text_elements"] = source_text_elements
        space_source_attributes["source_text"] = room.name
    if room.selection_provenance is not None:
        space_source_attributes["label_selection"] = room.selection_provenance

    space = Space(
        id=stable_id("space", identity),
        name=room.name,
        level_id=level.id,
        footprint=footprint,
        height_m=resolved_height_m,
        usage=room.usage,
        confidence=space_confidence,
        provenance=(
            _provenance(
                source_id,
                page.page_number,
                method=space_method,
                confidence=base_confidence,
                source_element_id=room.observation.element_id,
                attributes=space_source_attributes,
            )
            + height_provenance
            + qualified_height_provenance
        ),
        attributes=space_attributes,
    )

    if is_single_loop_space:
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "wall_thickness_unresolved",
                "detail": (
                    f"room {room.name!r} has one supported closed boundary but no paired "
                    "wall-face evidence; the 2D space was promoted without inventing walls"
                ),
            }
        )
        return space, (), None, None

    walls: list[_WallContext] = []
    if resolved_height_m is None:
        ambiguities.append(
            {
                "page": page.page_number,
                "code": "wall_height_unresolved",
                "detail": (
                    f"room {room.name!r} has wall geometry but no supported room/level "
                    "wall or ceiling height; walls were not promoted"
                ),
            }
        )
    else:
        ox0, oy0, ox1, oy1 = shell.outer.bbox_pt
        ix0, iy0, ix1, iy1 = shell.inner.bbox_pt
        left = (ox0 + ix0) / 2.0
        right = (ox1 + ix1) / 2.0
        bottom = (oy0 + iy0) / 2.0
        top = (oy1 + iy1) / 2.0
        sides = (
            ("south", (left, bottom), (right, bottom), shell.thickness_y_m),
            ("east", (right, bottom), (right, top), shell.thickness_x_m),
            ("north", (right, top), (left, top), shell.thickness_y_m),
            ("west", (left, top), (left, bottom), shell.thickness_x_m),
        )
        wall_confidence = min(base_confidence, 0.95, height_confidence)
        for side, start, end, thickness in sides:
            wall_id = stable_id("wall", f"{identity}|boundary:{side}")
            wall_method = (
                "wall centerline inferred midway between paired closed ordinary vector "
                "wall-face loops; height from level/ceiling evidence"
                if shell.recognition_method == "ordinary_vector_line_loops"
                else "wall centerline inferred midway between paired vector boundaries; height from level/ceiling evidence"
            )
            wall_attributes: dict[str, object] = {
                "room_anchor": room.anchor,
                "source_side": side,
            }
            if shell.recognition_method == "ordinary_vector_line_loops":
                wall_attributes["recognition"] = shell.recognition_method
            wall = Wall(
                id=wall_id,
                level_id=level.id,
                centerline=Polyline3D(
                    points=(
                        _point3(start, transform, level.elevation_m),
                        _point3(end, transform, level.elevation_m),
                    )
                ),
                thickness_m=thickness,
                height_m=resolved_height_m,
                confidence=wall_confidence,
                provenance=(
                    _provenance(
                        source_id,
                        page.page_number,
                        method=wall_method,
                        confidence=wall_confidence,
                        source_element_id=f"{shell.outer.element_id}+{shell.inner.element_id}:{side}",
                        attributes={"room_anchor": room.anchor, "source_side": side},
                    )
                    + height_provenance
                    + qualified_height_provenance
                ),
                attributes={"pdf_architecture": wall_attributes},
            )
            walls.append(_WallContext(wall, page.page_number, room.anchor, side))

    slab: Slab | None = None
    if slab_thickness:
        slab_confidence = min(base_confidence, 0.75)
        slab = Slab(
            id=stable_id("slab", f"{identity}|floor"),
            level_id=level.id,
            footprint=_polygon_from_bbox(shell.outer.bbox_pt, transform, level.elevation_m),
            thickness_m=slab_thickness[0],
            confidence=slab_confidence,
            provenance=_provenance(
                source_id,
                page.page_number,
                method="explicit floor slab thickness applied to labelled room wall enclosure footprint",
                confidence=slab_confidence,
                source_element_id=room.observation.element_id,
                attributes={"source_text": slab_thickness[1]},
            ),
        )

    ceiling: Ceiling | None = None
    if resolved_height_m is not None:
        ceiling_confidence = min(base_confidence, height_confidence, 0.85)
        ceiling = Ceiling(
            id=stable_id("ceiling", f"{identity}|ceiling"),
            level_id=level.id,
            footprint=_polygon_from_bbox(
                shell.inner.bbox_pt,
                transform,
                level.elevation_m + resolved_height_m,
            ),
            thickness_m=None,
            confidence=ceiling_confidence,
            provenance=(
                _provenance(
                    source_id,
                    page.page_number,
                    method="ceiling surface inferred at explicit/overridden room height over labelled room footprint",
                    confidence=ceiling_confidence,
                    source_element_id=room.observation.element_id,
                )
                + height_provenance
            ),
        )
    return space, tuple(walls), slab, ceiling


def _canonical_segment(
    start: tuple[float, float],
    end: tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float]]:
    return (start, end) if start <= end else (end, start)


def _rounded_wall_anchor(
    start: tuple[float, float],
    end: tuple[float, float],
    transform: _Transform2D,
) -> str:
    first, second = _canonical_segment(transform.apply(start), transform.apply(end))
    digits = _WALL_ID_ROUND_DIGITS
    return (
        f"{round(first[0], digits):.{digits}f},{round(first[1], digits):.{digits}f}|"
        f"{round(second[0], digits):.{digits}f},{round(second[1], digits):.{digits}f}"
    )


def _line_record(
    line: PdfLineObservation | _WallFaceRun,
) -> tuple[float, float, float, float, float]:
    start, end = _canonical_segment(line.start_pt, line.end_pt)
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    length = math.hypot(dx, dy)
    ux, uy = dx / length, dy / length
    nx, ny = -uy, ux
    p0 = start[0] * ux + start[1] * uy
    p1 = end[0] * ux + end[1] * uy
    normal = ((start[0] + end[0]) / 2.0) * nx + ((start[1] + end[1]) / 2.0) * ny
    return ux, uy, p0, p1, normal


def _gap_histogram(gaps_m: list[float]) -> list[dict[str, object]]:
    edges = (
        0.0,
        2.0 * _INCH_M,
        4.0 * _INCH_M,
        8.0 * _INCH_M,
        12.0 * _INCH_M,
        18.0 * _INCH_M,
        24.0 * _INCH_M,
    )
    result: list[dict[str, object]] = []
    for lower, upper in zip(edges, edges[1:]):
        result.append(
            {
                "min_m": round(lower, 6),
                "max_m": round(upper, 6),
                "count": sum(1 for value in gaps_m if lower <= value < upper),
            }
        )
    result.append(
        {
            "min_m": round(edges[-1], 6),
            "max_m": None,
            "count": sum(1 for value in gaps_m if value >= edges[-1]),
        }
    )
    return result


def _source_point_to_segment_distance(
    point: tuple[float, float],
    start: tuple[float, float],
    end: tuple[float, float],
) -> tuple[float, float]:
    vx = end[0] - start[0]
    vy = end[1] - start[1]
    length_sq = vx * vx + vy * vy
    if length_sq <= 1e-12:
        return (math.inf, 0.0)
    raw_t = (
        (point[0] - start[0]) * vx + (point[1] - start[1]) * vy
    ) / length_sq
    t = max(0.0, min(1.0, raw_t))
    nearest = (start[0] + t * vx, start[1] + t * vy)
    return (math.dist(point, nearest), raw_t)


def _segments_intersect_pt(
    first_start: tuple[float, float],
    first_end: tuple[float, float],
    second_start: tuple[float, float],
    second_end: tuple[float, float],
) -> bool:
    def direction(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    first_start_dir = direction(second_start, second_end, first_start)
    first_end_dir = direction(second_start, second_end, first_end)
    second_start_dir = direction(first_start, first_end, second_start)
    second_end_dir = direction(first_start, first_end, second_end)
    if (
        (first_start_dir > 0 > first_end_dir or first_start_dir < 0 < first_end_dir)
        and (second_start_dir > 0 > second_end_dir or second_start_dir < 0 < second_end_dir)
    ):
        return True
    for point, a, b in (
        (first_start, second_start, second_end),
        (first_end, second_start, second_end),
        (second_start, first_start, first_end),
        (second_end, first_start, first_end),
    ):
        if (
            direction(a, b, point) == 0.0
            and min(a[0], b[0]) <= point[0] <= max(a[0], b[0])
            and min(a[1], b[1]) <= point[1] <= max(a[1], b[1])
        ):
            return True
    return False


def _segment_to_segment_distance_pt(
    first_start: tuple[float, float],
    first_end: tuple[float, float],
    second_start: tuple[float, float],
    second_end: tuple[float, float],
) -> float:
    if _segments_intersect_pt(first_start, first_end, second_start, second_end):
        return 0.0
    return min(
        _source_point_to_segment_distance(first_start, second_start, second_end)[0],
        _source_point_to_segment_distance(first_end, second_start, second_end)[0],
        _source_point_to_segment_distance(second_start, first_start, first_end)[0],
        _source_point_to_segment_distance(second_end, first_start, first_end)[0],
    )


def _is_dimension_pattern_text(text: str) -> bool:
    cleaned = _clean_text(text)
    if _find_dimension(cleaned) is not None:
        return True
    return bool(
_NUMERIC_MM_LABEL_RE.fullmatch(cleaned)
    )


def _dimension_marker_evidence_ids(
    lines: list[PdfLineObservation],
    transform: _Transform2D,
) -> tuple[set[str], int]:
    """Return (dimension-evidence ids, corner-exempt candidate count).

    The count is the number of (line endpoint, marker candidate) pairs that
    were skipped by the L-joint exemption below. It is deterministic for a
    given line set.
    """
    if not lines:
        return set(), 0

    endpoint_tolerance_pt = (3.0 * _INCH_M) / transform.meters_per_point
    # A wall corner or a jamb return puts the short perpendicular wall line's
    # OWN endpoint on the face endpoint (an L joint). A real dimension marker
    # never ends there: a tick is centred on the line end, an extension line
    # overshoots it, and arrow strokes are covered by the mirrored-V exception
    # below. Candidates this close to the line end are exempt.
    corner_tolerance_pt = (1.0 * _INCH_M) / transform.meters_per_point
    marker_max_length_m = 36.0 * _INCH_M
    marker_max_length_pt = marker_max_length_m / transform.meters_per_point
    cell_size = max(marker_max_length_pt, 1.0)
    marker_cells: dict[tuple[int, int], set[int]] = {}
    # The same marker is visited from many nearby endpoints/cells. Its
    # direction is invariant; compute it once rather than per candidate pair.
    line_records = [_line_record(line) for line in lines]
    lengths_m = [
        math.dist(line.start_pt, line.end_pt) * transform.meters_per_point
        for line in lines
    ]
    for index, line in enumerate(lines):
        if lengths_m[index] > marker_max_length_m:
            continue
        x0 = min(line.start_pt[0], line.end_pt[0]) - endpoint_tolerance_pt
        x1 = max(line.start_pt[0], line.end_pt[0]) + endpoint_tolerance_pt
        y0 = min(line.start_pt[1], line.end_pt[1]) - endpoint_tolerance_pt
        y1 = max(line.start_pt[1], line.end_pt[1]) + endpoint_tolerance_pt
        for cell_x in range(math.floor(x0 / cell_size), math.floor(x1 / cell_size) + 1):
            for cell_y in range(math.floor(y0 / cell_size), math.floor(y1 / cell_size) + 1):
                marker_cells.setdefault((cell_x, cell_y), set()).add(index)

    result: set[str] = set()
    minimum_cross = math.sin(math.radians(20.0))
    # Arrowhead strokes leave the tip at 20-60 degrees off the dimension line
    # and are the one L-shaped case that still counts as a marker (below).
    arrow_max_cross = math.sin(math.radians(60.0))
    corner_exempt_count = 0
    for index, line in enumerate(lines):
        line_length_m = lengths_m[index]
        max_marker_m = min(marker_max_length_m, line_length_m * 0.45)
        if max_marker_m < 2.0 * _INCH_M:
            continue
        ux, uy, _, _, _ = line_records[index]
        matched_marker_ids: set[str] = set()
        endpoint_hits = 0
        for endpoint in (line.start_pt, line.end_pt):
            cell_x = math.floor(endpoint[0] / cell_size)
            cell_y = math.floor(endpoint[1] / cell_size)
            candidates: dict[int, float] = {}
            nearby_indexes = {
                other_index
                for nearby_x in range(cell_x - 1, cell_x + 2)
                for nearby_y in range(cell_y - 1, cell_y + 2)
                for other_index in marker_cells.get((nearby_x, nearby_y), ())
            }
            for other_index in sorted(nearby_indexes):
                if other_index == index or lengths_m[other_index] > max_marker_m:
                    continue
                other = lines[other_index]
                oux, ouy, _, _, _ = line_records[other_index]
                angle_cross = abs(ux * ouy - uy * oux)
                if angle_cross < minimum_cross:
                    continue
                distance, _ = _source_point_to_segment_distance(
                    endpoint,
                    other.start_pt,
                    other.end_pt,
                )
                if distance <= endpoint_tolerance_pt:
                    candidates[other_index] = angle_cross
            # Split the candidates into plain hits and L-joint exemptions.
            # An exempt candidate only stays a hit when it is one stroke of a
            # mirrored V (an arrowhead): both strokes meet the line at the
            # tip, at an acute 20-60 degree angle, on opposite sides.
            corner_exempt: set[int] = set()
            arrow_sides: dict[int, int] = {}
            for other_index, angle_cross in candidates.items():
                other = lines[other_index]
                start_dist = math.dist(endpoint, other.start_pt)
                end_dist = math.dist(endpoint, other.end_pt)
                if min(start_dist, end_dist) > corner_tolerance_pt:
                    continue
                corner_exempt.add(other_index)
                if angle_cross > arrow_max_cross:
                    continue
                far = other.start_pt if start_dist > end_dist else other.end_pt
                side_cross = ux * (far[1] - endpoint[1]) - uy * (far[0] - endpoint[0])
                arrow_sides[other_index] = 1 if side_cross >= 0 else -1
            hit = False
            for other_index in candidates:
                if other_index in corner_exempt:
                    mirrored = other_index in arrow_sides and any(
                        mirror_index != other_index
                        and arrow_sides[mirror_index] != arrow_sides[other_index]
                        for mirror_index in arrow_sides
                    )
                    if not mirrored:
                        # Wall corner or jamb return: not a dimension marker.
                        corner_exempt_count += 1
                        continue
                hit = True
                matched_marker_ids.add(lines[other_index].element_id)
            if hit:
                endpoint_hits += 1
        if endpoint_hits == 2:
            result.add(line.element_id)
            result.update(matched_marker_ids)
    return result, corner_exempt_count


def _dimension_evidence_ids(
    page: PdfPageObservation,
    lines: list[PdfLineObservation],
    transform: _Transform2D,
) -> tuple[set[str], int]:
    result, corner_exempt_count = _dimension_marker_evidence_ids(lines, transform)
    dimension_texts = [
        observation
        for observation in page.texts
        if _is_dimension_pattern_text(observation.text)
    ]
    if not dimension_texts:
        return result, corner_exempt_count

    perpendicular_tolerance_pt = (12.0 * _INCH_M) / transform.meters_per_point
    along_margin_pt = (6.0 * _INCH_M) / transform.meters_per_point
    for line in lines:
        line_length_pt = math.dist(line.start_pt, line.end_pt)
        along_margin_fraction = along_margin_pt / max(line_length_pt, 1e-9)
        for observation in dimension_texts:
            distance, raw_t = _source_point_to_segment_distance(
                observation.center_pt,
                line.start_pt,
                line.end_pt,
            )
            if (
                distance <= perpendicular_tolerance_pt
                and -along_margin_fraction <= raw_t <= 1.0 + along_margin_fraction
            ):
                result.add(line.element_id)
                break
    return result, corner_exempt_count


def _hatch_evidence_ids(
    page: PdfPageObservation,
    lines: list[PdfLineObservation],
    transform: _Transform2D,
    *, long_family_only: bool = False,
) -> set[str]:
    if not lines:
        return set()

    max_hatch_length_m = 72.0 * _INCH_M
    min_hatch_length_m = 1.0 * _INCH_M
    max_hatch_length_pt = max_hatch_length_m / transform.meters_per_point
    min_pitch_pt = (0.5 * _INCH_M) / transform.meters_per_point
    max_pitch_pt = (18.0 * _INCH_M) / transform.meters_per_point
    candidates = [
        (index, line)
        for index, line in enumerate(lines)
        if (max_hatch_length_m if long_family_only else min_hatch_length_m)
        <= math.dist(line.start_pt, line.end_pt) * transform.meters_per_point
        <= (2 * math.hypot(page.width_pt, page.height_pt) * transform.meters_per_point
            if long_family_only else max_hatch_length_m)
    ]
    # A fill-only short edge may be hatch/annotation material. A separately
    # observed stroke remains vector evidence even when a coincident filled
    # path exists; repeated-hatch and filled-region checks below still apply.
    result = set() if long_family_only else {
        line.element_id for _, line in candidates
        if line.filled and line.stroke_present is not True
    }

    page_area = max(page.width_pt * page.height_pt, 1.0)
    filled_rects = [
        rect
        for rect in page.rects
        if rect.filled
        and (rect.width_pt * rect.height_pt) <= page_area * 0.35
    ]
    for _, line in (() if long_family_only else candidates):
        midpoint = (
            (line.start_pt[0] + line.end_pt[0]) / 2.0,
            (line.start_pt[1] + line.end_pt[1]) / 2.0,
        )
        for rect in filled_rects:
            if all(
                _inside(rect.bbox_pt, point)
                for point in (line.start_pt, midpoint, line.end_pt)
            ):
                result.add(line.element_id)
                break

    if len(candidates) < 5:
        return result

    angle_tolerance = math.radians(2.0)
    orientation_bucket_count = max(1, int(round(math.pi / angle_tolerance)))
    tangent_bin_size = max(max_hatch_length_pt, 1.0)
    groups: dict[
        tuple[int, int],
        list[tuple[float, float, float, int]],
    ] = {}
    for index, line in candidates:
        start, end = _canonical_segment(line.start_pt, line.end_pt)
        dx = end[0] - start[0]
        dy = end[1] - start[1]
        theta = math.atan2(dy, dx) % math.pi
        base_bucket = int(round(theta / angle_tolerance)) % orientation_bucket_count
        for orientation_bucket in {
            (base_bucket - 1) % orientation_bucket_count,
            base_bucket,
            (base_bucket + 1) % orientation_bucket_count,
        }:
            reference_angle = orientation_bucket * angle_tolerance
            tx, ty = math.cos(reference_angle), math.sin(reference_angle)
            nx, ny = -ty, tx
            tangent_values = sorted(
                (
                    start[0] * tx + start[1] * ty,
                    end[0] * tx + end[1] * ty,
                )
            )
            normal_value = (
                ((start[0] + end[0]) / 2.0) * nx
                + ((start[1] + end[1]) / 2.0) * ny
            )
            first_bin = math.floor(tangent_values[0] / tangent_bin_size)
            last_bin = math.floor(tangent_values[1] / tangent_bin_size)
            for tangent_bin in range(first_bin, last_bin + 1):
                groups.setdefault(
                    (orientation_bucket, tangent_bin),
                    [],
                ).append(
                    (
                        normal_value,
                        tangent_values[0],
                        tangent_values[1],
                        index,
                    )
                )

    for values in groups.values():
        unique_values = {
            item[3]: item
            for item in values
        }
        ordered = sorted(unique_values.values(), key=lambda item: (item[0], item[3]))
        if len(ordered) < 5:
            continue
        for start_index in range(len(ordered) - 4):
            window = ordered[start_index : start_index + 5]
            normals = [item[0] for item in window]
            gaps = [
                second - first
                for first, second in zip(normals, normals[1:])
            ]
            if any(gap <= 0 for gap in gaps):
                continue
            pitch = float(median(gaps))
            if not (min_pitch_pt <= pitch <= max_pitch_pt):
                continue
            if any(abs(gap - pitch) > pitch * (0.10 if long_family_only else 0.25) for gap in gaps):
                continue
            common_overlap = min(item[2] for item in window) - max(
                item[1] for item in window
            )
            shortest_span = min(item[2] - item[1] for item in window)
            if common_overlap < shortest_span * 0.5:
                continue
            result.update(lines[item[3]].element_id for item in window)
    return result


_HATCH_FAMILY_ANGLE_TOLERANCE = math.radians(1.0)
_HATCH_FAMILY_PITCH_TOLERANCE = 0.10
_HATCH_FAMILY_OVERLAP_RATIO = 0.5


def _hatch_family_members(
    runs: list[_WallFaceRun],
    records: list[tuple[float, float, float, float, float]],
) -> set[int]:
    """Detect parallel constant-pitch run families (hatch/poché fields).

    A family is three or more runs within about one degree of one direction,
    stacked at a roughly constant perpendicular pitch (within about 10
    percent) whose extents lie side by side covering one area.  Such lines
    tile a surface; two neighbouring hatch lines only imitate the two faces
    of a wall.  Returns the member run indexes; the family stays in the
    candidate pool so equal-pitch groups that are genuinely ambiguous wall
    evidence still fail closed, and every pairing is resolved before
    membership is consulted.
    """
    members: set[int] = set()
    if len(runs) < 3:
        return members
    bucket_count = int(round(math.pi / _HATCH_FAMILY_ANGLE_TOLERANCE))
    buckets: dict[int, set[int]] = {}
    for index, (ux, uy, _, _, _) in enumerate(records):
        theta = math.atan2(uy, ux) % math.pi
        base = int(round(theta / _HATCH_FAMILY_ANGLE_TOLERANCE)) % bucket_count
        for bucket in {
            (base - 1) % bucket_count,
            base,
            (base + 1) % bucket_count,
        }:
            buckets.setdefault(bucket, set()).add(index)
    for bucket in sorted(buckets):
        reference_angle = bucket * _HATCH_FAMILY_ANGLE_TOLERANCE
        tx, ty = math.cos(reference_angle), math.sin(reference_angle)
        nx, ny = -ty, tx
        entries = []
        for index in sorted(buckets[bucket]):
            start, end = _canonical_segment(runs[index].start_pt, runs[index].end_pt)
            tangent = sorted(
                (start[0] * tx + start[1] * ty, end[0] * tx + end[1] * ty)
            )
            offset = (
                ((start[0] + end[0]) / 2.0) * nx + ((start[1] + end[1]) / 2.0) * ny
            )
            entries.append((offset, tangent[0], tangent[1], index))
        ordered = sorted(entries)
        for first, second, third in zip(ordered, ordered[1:], ordered[2:]):
            first_start, first_end = _canonical_segment(
                runs[first[3]].start_pt, runs[first[3]].end_pt
            )
            dx = first_end[0] - first_start[0]
            dy = first_end[1] - first_start[1]
            length = math.hypot(dx, dy)
            if length <= 1e-9:
                continue
            ux, uy = dx / length, dy / length
            # Perpendicular spacing is measured exactly from the first line of
            # the window.  Reusing the bucket reference for offsets would tilt
            # long projections by sin(1 degree) and merge separate assemblies
            # into one phantom family.
            distances = []
            for entry in (second, third):
                start, _ = _canonical_segment(
                    runs[entry[3]].start_pt, runs[entry[3]].end_pt
                )
                distances.append(
                    abs(
                        (start[0] - first_start[0]) * uy
                        - (start[1] - first_start[1]) * ux
                    )
                )
            first_gap = distances[0]
            second_gap = distances[1] - distances[0]
            if first_gap <= 1e-6 or second_gap <= 1e-6:
                continue
            pitch = (first_gap + second_gap) / 2.0
            if (
                abs(first_gap - second_gap)
                > pitch * _HATCH_FAMILY_PITCH_TOLERANCE
            ):
                continue
            first_overlap = min(first[2], second[2]) - max(first[1], second[1])
            second_overlap = min(second[2], third[2]) - max(second[1], third[1])
            if first_overlap < _HATCH_FAMILY_OVERLAP_RATIO * min(
                first[2] - first[1], second[2] - second[1]
            ):
                continue
            if second_overlap < _HATCH_FAMILY_OVERLAP_RATIO * min(
                second[2] - second[1], third[2] - third[1]
            ):
                continue
            for entry in (first, second, third):
                members.add(entry[3])
    return members


def _wall_pair_junction_kind(
    start_pt: tuple[float, float],
    end_pt: tuple[float, float],
    first_index: int,
    second_index: int,
    runs: list[_WallFaceRun],
    records: list[tuple[float, float, float, float, float]],
    junction_cells: dict[tuple[int, int], set[int]],
    junction_tolerance_pt: float,
) -> str | None:
    dx = end_pt[0] - start_pt[0]
    dy = end_pt[1] - start_pt[1]
    length = math.hypot(dx, dy)
    if length <= 1e-12:
        return None
    ux, uy = dx / length, dy / length
    minimum_cross = math.sin(math.radians(15.0))
    cell_size = max(junction_tolerance_pt, 1.0)
    body_junction = False
    for endpoint in (start_pt, end_pt):
        cell_x = math.floor(endpoint[0] / cell_size)
        cell_y = math.floor(endpoint[1] / cell_size)
        # One cell for junction tolerance plus one for run-sampling distance.
        for nearby_x in range(cell_x - 2, cell_x + 3):
            for nearby_y in range(cell_y - 2, cell_y + 3):
                for run_index in junction_cells.get(
                    (nearby_x, nearby_y),
                    (),
                ):
                    if run_index in {first_index, second_index}:
                        continue
                    oux, ouy, _, _, _ = records[run_index]
                    if abs(ux * ouy - uy * oux) < minimum_cross:
                        continue
                    # A partition can terminate midway along a crossing wall
                    # face (a T junction), rather than at that face's endpoint.
                    run = runs[run_index]
                    if any(math.dist(endpoint, point) <= junction_tolerance_pt
                           for point in (run.start_pt, run.end_pt)):
                        return "endpoint"
                    ax, ay = run.start_pt
                    bx, by = run.end_pt
                    fraction = max(0.0, min(1.0, (
                        (endpoint[0] - ax) * (bx - ax)
                        + (endpoint[1] - ay) * (by - ay)
                    ) / ((bx - ax) ** 2 + (by - ay) ** 2)))
                    nearest = (ax + fraction * (bx - ax), ay + fraction * (by - ay))
                    if math.dist(endpoint, nearest) <= junction_tolerance_pt:
                        body_junction = True
    return "wall_body" if body_junction else None


def _collinear_wall_face_runs(
    page: PdfPageObservation,
    transform: _Transform2D,
    *,
    excluded_element_ids: set[str],
    diagnostics: dict[str, object],
) -> tuple[_WallFaceRun, ...]:
    by_geometry: dict[tuple[float, float, float, float], list[PdfLineObservation]] = {}
    input_lines = [
        line
        for line in page.lines
        if line.element_id not in excluded_element_ids
    ]
    dimension_evidence_ids, corner_exempt_count = _dimension_evidence_ids(
        page,
        input_lines,
        transform,
    )
    hatch_evidence_ids = _hatch_evidence_ids(
        page,
        [line for line in input_lines if line.element_id not in dimension_evidence_ids],
        transform,
    )
    eligible = [
        line
        for line in input_lines
        if line.element_id not in dimension_evidence_ids
        and line.element_id not in hatch_evidence_ids
    ]
    for line in eligible:
        start, end = _canonical_segment(line.start_pt, line.end_pt)
        key = (
            round(start[0], 6),
            round(start[1], 6),
            round(end[0], 6),
            round(end[1], 6),
        )
        by_geometry.setdefault(key, []).append(line)

    duplicate_geometry = {
        key for key, values in by_geometry.items() if len(values) != 1
    }
    lines = [
        values[0]
        for key, values in sorted(by_geometry.items())
        if key not in duplicate_geometry
    ]

    family_counts: dict[str, int] = {}
    for line in input_lines:
        family_counts[line.primitive_family] = family_counts.get(line.primitive_family, 0) + 1

    diagnostics.update(
        {
            "input_segment_count": len(input_lines),
            "wall_evidence_segment_count": len(eligible),
            "primitive_family_counts": dict(sorted(family_counts.items())),
            "dashed_input_segment_count": sum(1 for line in input_lines if line.dashed),
            "filled_input_segment_count": sum(1 for line in input_lines if line.filled),
            "dimension_evidence_rejected_count": len(dimension_evidence_ids),
            "dimension_marker_corner_exempt_count": corner_exempt_count,
            "hatch_evidence_rejected_count": len(hatch_evidence_ids),
            "duplicate_geometry_segment_count": sum(
                len(by_geometry[key]) for key in duplicate_geometry
            ),
            "style_or_layer_gate_applied": False,
            "style_or_layer_rejected_count": 0,
        }
    )
    if not lines:
        diagnostics.update(
            {
                "unique_segment_count": 0,
                "joined_run_count": 0,
                "collinear_join_component_count": 0,
            }
        )
        return ()

    angle_tolerance = math.radians(2.0)
    max_cross = math.sin(angle_tolerance)
    join_gap_pt = (6.0 * _INCH_M) / transform.meters_per_point
    collinear_offset_pt = (0.25 * _INCH_M) / transform.meters_per_point
    orientation_bucket_count = max(1, int(round(math.pi / angle_tolerance)))
    tangent_bin_size = max(join_gap_pt * 4.0, 32.0)
    normal_bin_size = max(collinear_offset_pt * 2.0, 1.0)
    records = [_line_record(line) for line in lines]

    candidate_cells: dict[tuple[int, int, int], set[int]] = {}
    for line_index, line in enumerate(lines):
        start, end = _canonical_segment(line.start_pt, line.end_pt)
        ux, uy, _, _, _ = records[line_index]
        theta = math.atan2(uy, ux) % math.pi
        base_bucket = int(round(theta / angle_tolerance)) % orientation_bucket_count
        for orientation_bucket in {
            (base_bucket - 1) % orientation_bucket_count,
            base_bucket,
            (base_bucket + 1) % orientation_bucket_count,
        }:
            reference_angle = orientation_bucket * angle_tolerance
            tx, ty = math.cos(reference_angle), math.sin(reference_angle)
            nx, ny = -ty, tx
            tangent_values = sorted(
                (
                    start[0] * tx + start[1] * ty,
                    end[0] * tx + end[1] * ty,
                )
            )
            normal_value = (
                ((start[0] + end[0]) / 2.0) * nx
                + ((start[1] + end[1]) / 2.0) * ny
            )
            tangent_start = math.floor(
                (tangent_values[0] - join_gap_pt) / tangent_bin_size
            )
            tangent_end = math.floor(
                (tangent_values[1] + join_gap_pt) / tangent_bin_size
            )
            normal_start = math.floor(
                (normal_value - collinear_offset_pt) / normal_bin_size
            )
            normal_end = math.floor(
                (normal_value + collinear_offset_pt) / normal_bin_size
            )
            for normal_bucket in range(normal_start, normal_end + 1):
                for tangent_bucket in range(tangent_start, tangent_end + 1):
                    candidate_cells.setdefault(
                        (orientation_bucket, normal_bucket, tangent_bucket),
                        set(),
                    ).add(line_index)

    candidate_pairs: set[tuple[int, int]] = set()
    for cell_lines in candidate_cells.values():
        ordered = sorted(cell_lines)
        for position, first_index in enumerate(ordered):
            for second_index in ordered[position + 1 :]:
                candidate_pairs.add((first_index, second_index))

    parents = list(range(len(lines)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(first: int, second: int) -> None:
        first_root = find(first)
        second_root = find(second)
        if first_root == second_root:
            return
        if first_root < second_root:
            parents[second_root] = first_root
        else:
            parents[first_root] = second_root

    for first_index, second_index in sorted(candidate_pairs):
        ux, uy, a0, a1, first_normal = records[first_index]
        sux, suy, _, _, _ = records[second_index]
        if abs(ux * suy - uy * sux) > max_cross:
            continue
        nx, ny = -uy, ux
        second = lines[second_index]
        b_values = sorted(
            (
                second.start_pt[0] * ux + second.start_pt[1] * uy,
                second.end_pt[0] * ux + second.end_pt[1] * uy,
            )
        )
        second_normal = (
            ((second.start_pt[0] + second.end_pt[0]) / 2.0) * nx
            + ((second.start_pt[1] + second.end_pt[1]) / 2.0) * ny
        )
        if abs(second_normal - first_normal) > collinear_offset_pt:
            continue
        if b_values[0] > a1:
            gap_pt = b_values[0] - a1
        elif a0 > b_values[1]:
            gap_pt = a0 - b_values[1]
        else:
            gap_pt = 0.0
        if gap_pt <= join_gap_pt:
            union(first_index, second_index)

    components: dict[int, list[int]] = {}
    for index in range(len(lines)):
        components.setdefault(find(index), []).append(index)

    runs: list[_WallFaceRun] = []
    joined_components = 0
    for members in components.values():
        ordered_members = sorted(members)
        if len(ordered_members) > 1:
            joined_components += 1
        reference_index = max(
            ordered_members,
            key=lambda index: (
                math.dist(lines[index].start_pt, lines[index].end_pt),
                -index,
            ),
        )
        ux, uy, _, _, _ = records[reference_index]
        nx, ny = -uy, ux
        tangent_values: list[float] = []
        normal_values: list[float] = []
        source_ids: set[str] = set()
        primitive_families: set[str] = set()
        dashed = False
        filled = False
        for index in ordered_members:
            line = lines[index]
            source_ids.add(line.element_id)
            primitive_families.add(line.primitive_family)
            dashed = dashed or line.dashed
            filled = filled or line.filled
            for point in (line.start_pt, line.end_pt):
                tangent_values.append(point[0] * ux + point[1] * uy)
                normal_values.append(point[0] * nx + point[1] * ny)
        mean_normal = sum(normal_values) / len(normal_values)
        tangent_start = min(tangent_values)
        tangent_end = max(tangent_values)
        start_pt = (
            tangent_start * ux + mean_normal * nx,
            tangent_start * uy + mean_normal * ny,
        )
        end_pt = (
            tangent_end * ux + mean_normal * nx,
            tangent_end * uy + mean_normal * ny,
        )
        start_pt, end_pt = _canonical_segment(start_pt, end_pt)
        runs.append(
            _WallFaceRun(
                start_pt=start_pt,
                end_pt=end_pt,
                source_element_ids=tuple(sorted(source_ids)),
                primitive_families=tuple(sorted(primitive_families)),
                dashed=dashed,
                filled=filled,
            )
        )

    diagnostics.update(
        {
            "unique_segment_count": len(lines),
            "joined_run_count": len(runs),
            "collinear_join_component_count": joined_components,
            "collinear_join_gap_m": round(6.0 * _INCH_M, 6),
            "collinear_offset_tolerance_m": round(0.25 * _INCH_M, 6),
        }
    )
    return tuple(
        sorted(
            runs,
            key=lambda run: (
                _canonical_segment(run.start_pt, run.end_pt),
                run.source_element_ids,
            ),
        )
    )


def _geometric_wall_face_pairs(
    page: PdfPageObservation,
    transform: _Transform2D,
    options: ImportOptions,
    *,
    excluded_element_ids: set[str] | None = None,
    diagnostics: dict[str, object] | None = None,
) -> tuple[_WallFacePair, ...]:
    """Pair wall faces from joined CAD runs, independent of PDF-native IDs."""

    page = wall_geometry_page(page, expand_native_fills=_construction_title_and_sheet_mark(page))

    diagnostics = diagnostics if diagnostics is not None else {}
    excluded_element_ids = excluded_element_ids or set()
    runs = _collinear_wall_face_runs(
        page,
        transform,
        excluded_element_ids=excluded_element_ids,
        diagnostics=diagnostics,
    )
    minimum_overlap_m = min(options.min_space_span_m * 0.5, 12.0 * _INCH_M)
    minimum_overlap_pt = minimum_overlap_m / transform.meters_per_point
    eligible_runs = [
        run
        for run in runs
        if math.dist(run.start_pt, run.end_pt) >= minimum_overlap_pt
    ]
    minimum_overlap_ratio = 0.25
    diagnostics["minimum_pair_overlap_m"] = round(minimum_overlap_m, 6)
    diagnostics["minimum_overlap_ratio"] = minimum_overlap_ratio
    diagnostics["minimum_length_rejected_count"] = len(runs) - len(eligible_runs)
    diagnostics["wall_gap_range_m"] = [
        round(options.min_wall_thickness_m, 6),
        round(options.max_wall_thickness_m, 6),
    ]
    if not eligible_runs:
        diagnostics.update(
            {
                "candidate_pair_count": 0,
                "parallel_gap_histogram_m": _gap_histogram([]),
                "accepted_pair_count": 0,
                "hatch_family_line_count": 0,
                "hatch_family_excluded_line_count": 0,
                "rejected": {
                    "parallel": 0,
                    "overlap_ratio": 0,
                    "gap_range": 0,
                    "ambiguous_or_non_mutual": 0,
                },
            }
        )
        return ()

    records = [_line_record(run) for run in eligible_runs]
    hatch_family_members = _hatch_family_members(eligible_runs, records)
    # Preserve original long-field repetition before dimension filtering can
    # remove its neighbors. These are membership flags, not early exclusions:
    # a face with a real non-hatch partner must remain eligible for that wall.
    long_hatch_ids = _hatch_evidence_ids(
        page, [line for line in page.lines if line.element_id not in excluded_element_ids],
        transform, long_family_only=True,
    )
    hatch_family_members.update(
        index for index,run in enumerate(eligible_runs)
        if run.source_element_ids and all(key in long_hatch_ids for key in run.source_element_ids)
    )
    diagnostics["hatch_family_line_count"] = len(hatch_family_members)
    angle_tolerance = math.radians(2.0)
    orientation_bucket_count = max(1, int(round(math.pi / angle_tolerance)))
    diagnostic_max_offset_m = max(options.max_wall_thickness_m, 24.0 * _INCH_M)
    diagnostic_max_offset_pt = diagnostic_max_offset_m / transform.meters_per_point
    normal_bin_size = max(diagnostic_max_offset_pt, 1.0)
    tangent_bin_size = max(minimum_overlap_pt, diagnostic_max_offset_pt * 2.0, 16.0)
    candidate_cells: dict[tuple[int, int, int], set[int]] = {}
    for run_index, run in enumerate(eligible_runs):
        start, end = _canonical_segment(run.start_pt, run.end_pt)
        ux, uy, _, _, _ = records[run_index]
        theta = math.atan2(uy, ux) % math.pi
        base_bucket = int(round(theta / angle_tolerance)) % orientation_bucket_count
        for orientation_bucket in {
            (base_bucket - 1) % orientation_bucket_count,
            base_bucket,
            (base_bucket + 1) % orientation_bucket_count,
        }:
            reference_angle = orientation_bucket * angle_tolerance
            tx, ty = math.cos(reference_angle), math.sin(reference_angle)
            nx, ny = -ty, tx
            tangent_values = sorted(
                (
                    start[0] * tx + start[1] * ty,
                    end[0] * tx + end[1] * ty,
                )
            )
            normal_values = sorted(
                (
                    start[0] * nx + start[1] * ny,
                    end[0] * nx + end[1] * ny,
                )
            )
            tangent_start = math.floor(tangent_values[0] / tangent_bin_size)
            tangent_end = math.floor(tangent_values[1] / tangent_bin_size)
            normal_start = math.floor(
                (normal_values[0] - diagnostic_max_offset_pt) / normal_bin_size
            )
            normal_end = math.floor(
                (normal_values[1] + diagnostic_max_offset_pt) / normal_bin_size
            )
            for normal_bucket in range(normal_start, normal_end + 1):
                for tangent_bucket in range(tangent_start, tangent_end + 1):
                    candidate_cells.setdefault(
                        (orientation_bucket, normal_bucket, tangent_bucket),
                        set(),
                    ).add(run_index)

    candidate_pairs: set[tuple[int, int]] = set()
    for cell_runs in candidate_cells.values():
        ordered = sorted(cell_runs)
        for position, first_index in enumerate(ordered):
            for second_index in ordered[position + 1 :]:
                candidate_pairs.add((first_index, second_index))

    candidates: list[
        tuple[
            int,
            int,
            float,
            float,
            tuple[float, float],
            tuple[float, float],
            tuple[float, float],
        ]
    ] = []
    rejected_parallel = 0
    rejected_overlap = 0
    rejected_gap = 0
    gap_samples_m: list[float] = []
    max_cross = math.sin(angle_tolerance)
    for first_index, second_index in sorted(candidate_pairs):
        ux, uy, a0, a1, first_normal = records[first_index]
        sux, suy, _, _, _ = records[second_index]
        if abs(ux * suy - uy * sux) > max_cross:
            rejected_parallel += 1
            continue
        nx, ny = -uy, ux
        second = eligible_runs[second_index]
        cx, cy = second.start_pt
        ex, ey = second.end_pt
        b0, b1 = sorted((cx * ux + cy * uy, ex * ux + ey * uy))
        overlap0 = max(a0, b0)
        overlap1 = min(a1, b1)
        overlap_pt = overlap1 - overlap0
        overlap_m = overlap_pt * transform.meters_per_point
        shorter_span_pt = min(a1 - a0, b1 - b0)
        overlap_ratio = max(0.0, overlap_pt) / shorter_span_pt
        if (
            overlap_m < minimum_overlap_m
            or overlap_ratio < minimum_overlap_ratio
        ):
            rejected_overlap += 1
            continue
        second_normal = ((cx + ex) / 2.0) * nx + ((cy + ey) / 2.0) * ny
        offset_m = abs(second_normal - first_normal) * transform.meters_per_point
        gap_samples_m.append(offset_m)
        gap_tolerance_m = 1e-9
        if (
            offset_m < options.min_wall_thickness_m - gap_tolerance_m
            or offset_m > options.max_wall_thickness_m + gap_tolerance_m
        ):
            rejected_gap += 1
            continue
        mean_normal = (first_normal + second_normal) / 2.0
        start_source = (
            overlap0 * ux + mean_normal * nx,
            overlap0 * uy + mean_normal * ny,
        )
        end_source = (
            overlap1 * ux + mean_normal * nx,
            overlap1 * uy + mean_normal * ny,
        )
        score = (
            -round(overlap_m, 6),
            round(offset_m, 6),
        )
        candidates.append(
            (
                first_index,
                second_index,
                overlap_m,
                offset_m,
                start_source,
                end_source,
                score,
            )
        )

    by_run: dict[int, list[int]] = {}
    for candidate_index, candidate in enumerate(candidates):
        by_run.setdefault(candidate[0], []).append(candidate_index)
        by_run.setdefault(candidate[1], []).append(candidate_index)

    unique_best: dict[int, int] = {}
    ambiguous_best_run_count = 0
    ambiguous_run_segments: list[
        tuple[tuple[float, float], tuple[float, float]]
    ] = []
    for run_index, indexes in by_run.items():
        ordered = sorted(indexes, key=lambda index: candidates[index][6])
        if len(ordered) > 1 and candidates[ordered[0]][6] == candidates[ordered[1]][6]:
            ambiguous_best_run_count += 1
            run = eligible_runs[run_index]
            ambiguous_run_segments.append((run.start_pt, run.end_pt))
            continue
        unique_best[run_index] = ordered[0]

    junction_tolerance_pt = (12.0 * _INCH_M) / transform.meters_per_point
    junction_cell_size = max(junction_tolerance_pt, 1.0)
    junction_cells: dict[tuple[int, int], set[int]] = {}
    for run_index, run in enumerate(eligible_runs):
        # Index the whole run, with samples at most one cell apart. Querying
        # nearby cells covers the tolerance without an all-runs scan.
        steps = max(1, math.ceil(
            math.dist(run.start_pt, run.end_pt) / junction_cell_size,
        ))
        for step in range(steps + 1):
            point = tuple(
                a + (b - a) * step / steps
                for a, b in zip(run.start_pt, run.end_pt)
            )
            junction_cells.setdefault(
                (
                    math.floor(point[0] / junction_cell_size),
                    math.floor(point[1] / junction_cell_size),
                ),
                set(),
            ).add(run_index)

    accepted: list[_WallFacePair] = []
    seen_anchors: set[str] = set()
    accepted_candidate_indexes: set[int] = set()
    hatch_family_rejected_pair_count = 0
    for candidate_index, candidate in enumerate(candidates):
        first_index, second_index, _, thickness_m, start_source, end_source, _ = candidate
        if unique_best.get(first_index) != candidate_index:
            continue
        if unique_best.get(second_index) != candidate_index:
            continue
        if (
            first_index in hatch_family_members
            and second_index in hatch_family_members
        ):
            # Both faces belong to one hatch/poché family: neighbouring hatch
            # lines imitate a wall pair, but a real wall face of such a field
            # keeps its outside partner because that pairing is still mutual
            # and is not dropped here.
            hatch_family_rejected_pair_count += 1
            continue
        geometry_anchor = _rounded_wall_anchor(start_source, end_source, transform)
        if geometry_anchor in seen_anchors:
            continue
        seen_anchors.add(geometry_anchor)
        accepted_candidate_indexes.add(candidate_index)
        first = eligible_runs[first_index]
        second = eligible_runs[second_index]
        junction_kind = _wall_pair_junction_kind(
            start_source, end_source, first_index, second_index,
            eligible_runs, records, junction_cells, junction_tolerance_pt,
        )
        accepted.append(
            _WallFacePair(
                start_pt=start_source,
                end_pt=end_source,
                thickness_m=thickness_m,
                source_element_ids=tuple(
                    sorted(set(first.source_element_ids) | set(second.source_element_ids))
                ),
                primitive_families=tuple(
                    sorted(set(first.primitive_families) | set(second.primitive_families))
                ),
                dashed=first.dashed or second.dashed,
                junction_supported=junction_kind == "endpoint",
                body_junction_supported=junction_kind == "wall_body",
                geometry_anchor=geometry_anchor,
            )
        )

    hatch_used_run_indexes: set[int] = set()
    for candidate_index in accepted_candidate_indexes:
        candidate = candidates[candidate_index]
        hatch_used_run_indexes.add(candidate[0])
        hatch_used_run_indexes.add(candidate[1])
    diagnostics.update(
        {
            "candidate_pair_count": len(candidate_pairs),
            "parallel_gap_histogram_m": _gap_histogram(gap_samples_m),
            "accepted_pair_count": len(accepted),
            # Hatch-family lines that ended up on the wall-less side of the
            # pairing: they are the hatch lines the field contributed to no
            # accepted wall pair.
            "hatch_family_excluded_line_count": len(
                hatch_family_members - hatch_used_run_indexes
            ),
            "accepted_pair_junction_supported_count": sum(
                1 for pair in accepted if pair.junction_supported
            ),
            "ambiguous_best_run_count": ambiguous_best_run_count,
            "hatch_family_excluded_pair_count": hatch_family_rejected_pair_count,
            # Internal only: source-point geometry of each tied run, consumed
            # by the local partial-wall ambiguity gate in
            # _geometric_wall_loop_entities and popped before diagnostics
            # reach the serialized model metadata.
            "_ambiguous_run_segments": ambiguous_run_segments,
            "rejected": {
                "parallel": rejected_parallel,
                "overlap_ratio": rejected_overlap,
                "gap_range": rejected_gap,
                "ambiguous_or_non_mutual": len(candidates) - len(accepted_candidate_indexes),
            },
        }
    )
    return tuple(sorted(accepted, key=lambda item: item.geometry_anchor))


def _polygon_area(points: tuple[tuple[float, float], ...]) -> float:
    return abs(
        sum(
            first[0] * second[1] - second[0] * first[1]
            for first, second in zip(points, (*points[1:], points[0]), strict=True)
        )
    ) / 2.0


def _segments_cross(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
    d: tuple[float, float],
) -> bool:
    def orientation(
        first: tuple[float, float],
        second: tuple[float, float],
        third: tuple[float, float],
    ) -> float:
        return (
            (second[0] - first[0]) * (third[1] - first[1])
            - (second[1] - first[1]) * (third[0] - first[0])
        )

    o1 = orientation(a, b, c)
    o2 = orientation(a, b, d)
    o3 = orientation(c, d, a)
    o4 = orientation(c, d, b)
    tolerance = 1e-9
    return (
        ((o1 > tolerance and o2 < -tolerance) or (o1 < -tolerance and o2 > tolerance))
        and ((o3 > tolerance and o4 < -tolerance) or (o3 < -tolerance and o4 > tolerance))
    )


def _simple_closed_polygon(points: tuple[tuple[float, float], ...]) -> bool:
    if len(points) < 3 or _polygon_area(points) <= 1e-6:
        return False
    edge_count = len(points)
    for first_index in range(edge_count):
        a = points[first_index]
        b = points[(first_index + 1) % edge_count]
        for second_index in range(first_index + 1, edge_count):
            if second_index in {
                first_index,
                (first_index + 1) % edge_count,
                (first_index - 1) % edge_count,
            }:
                continue
            if first_index == 0 and second_index == edge_count - 1:
                continue
            c = points[second_index]
            d = points[(second_index + 1) % edge_count]
            if _segments_cross(a, b, c, d):
                return False
    return True


def _wall_pair_closed_loops(
    pairs: tuple[_WallFacePair, ...],
    transform: _Transform2D,
    options: ImportOptions,
) -> tuple[
    tuple[
        tuple[int, ...],
        tuple[tuple[float, float], ...],
        dict[tuple[int, int], tuple[float, float]],
    ],
    ...,
]:
    if not pairs:
        return ()

    endpoints: dict[tuple[int, int], tuple[float, float]] = {}
    directions: dict[int, tuple[float, float]] = {}
    for index, pair in enumerate(pairs):
        first = transform.apply(pair.start_pt)
        second = transform.apply(pair.end_pt)
        endpoints[(index, 0)] = first
        endpoints[(index, 1)] = second
        dx = second[0] - first[0]
        dy = second[1] - first[1]
        length = math.hypot(dx, dy)
        directions[index] = (dx / length, dy / length)

    possible: dict[tuple[int, int], list[tuple[int, int]]] = {}
    endpoint_keys = sorted(endpoints)
    for endpoint_key in endpoint_keys:
        wall_index, _ = endpoint_key
        point = endpoints[endpoint_key]
        matches: list[tuple[int, int]] = []
        for other_key in endpoint_keys:
            other_wall, _ = other_key
            if other_wall == wall_index:
                continue
            other = endpoints[other_key]
            join_tolerance = (
                max(pairs[wall_index].thickness_m, pairs[other_wall].thickness_m) * 1.1
                + 1e-6
            )
            if math.hypot(point[0] - other[0], point[1] - other[1]) > join_tolerance:
                continue
            first_direction = directions[wall_index]
            second_direction = directions[other_wall]
            if abs(
                first_direction[0] * second_direction[1]
                - first_direction[1] * second_direction[0]
            ) < math.sin(math.radians(15.0)):
                continue
            matches.append(other_key)
        possible[endpoint_key] = sorted(matches)

    matched: dict[tuple[int, int], tuple[int, int]] = {}
    for endpoint_key, matches in possible.items():
        if len(matches) != 1:
            continue
        other_key = matches[0]
        if possible.get(other_key) == [endpoint_key]:
            matched[endpoint_key] = other_key

    complete = {
        index
        for index in range(len(pairs))
        if (index, 0) in matched and (index, 1) in matched
    }
    adjacency: dict[int, set[int]] = {index: set() for index in complete}
    for index in sorted(complete):
        for endpoint in (0, 1):
            other_wall = matched[(index, endpoint)][0]
            if other_wall in complete:
                adjacency[index].add(other_wall)

    loops: list[
        tuple[
            tuple[int, ...],
            tuple[tuple[float, float], ...],
            dict[tuple[int, int], tuple[float, float]],
        ]
    ] = []
    unseen = set(complete)
    while unseen:
        seed = min(unseen, key=lambda index: pairs[index].geometry_anchor)
        stack = [seed]
        component: set[int] = set()
        while stack:
            current = stack.pop()
            if current in component:
                continue
            component.add(current)
            stack.extend(adjacency[current] - component)
        unseen -= component
        if len(component) < 3 or any(len(adjacency[index]) != 2 for index in component):
            continue

        endpoint_vertices: dict[tuple[int, int], tuple[float, float]] = {}
        vertex_adjacency: dict[tuple[float, float], set[tuple[float, float]]] = {}
        for index in component:
            for endpoint in (0, 1):
                key = (index, endpoint)
                other_key = matched[key]
                if other_key[0] not in component:
                    break
                point = endpoints[key]
                other = endpoints[other_key]
                vertex = (
                    round((point[0] + other[0]) / 2.0, 9),
                    round((point[1] + other[1]) / 2.0, 9),
                )
                endpoint_vertices[key] = vertex
            else:
                first_vertex = endpoint_vertices[(index, 0)]
                second_vertex = endpoint_vertices[(index, 1)]
                if first_vertex == second_vertex:
                    break
                vertex_adjacency.setdefault(first_vertex, set()).add(second_vertex)
                vertex_adjacency.setdefault(second_vertex, set()).add(first_vertex)
                continue
            vertex_adjacency = {}
            break
        if not vertex_adjacency or any(len(neighbors) != 2 for neighbors in vertex_adjacency.values()):
            continue

        start_vertex = min(vertex_adjacency)
        first_neighbor = min(vertex_adjacency[start_vertex])
        ordered_vertices = [start_vertex]
        previous = start_vertex
        current = first_neighbor
        while current != start_vertex and len(ordered_vertices) <= len(vertex_adjacency):
            ordered_vertices.append(current)
            neighbors = sorted(vertex_adjacency[current])
            next_vertex = neighbors[0] if neighbors[0] != previous else neighbors[1]
            previous, current = current, next_vertex
        if current != start_vertex or len(ordered_vertices) != len(vertex_adjacency):
            continue
        polygon = tuple(ordered_vertices)
        if not _simple_closed_polygon(polygon):
            continue
        xs = [point[0] for point in polygon]
        ys = [point[1] for point in polygon]
        if (
            max(xs) - min(xs) < options.min_space_span_m
            or max(ys) - min(ys) < options.min_space_span_m
        ):
            continue
        loops.append(
            (
                tuple(sorted(component, key=lambda index: pairs[index].geometry_anchor)),
                polygon,
                endpoint_vertices,
            )
        )

    return tuple(
        sorted(
            loops,
            key=lambda item: tuple(pairs[index].geometry_anchor for index in item[0]),
        )
    )


def _point_in_polygon(
    point: tuple[float, float],
    polygon: tuple[tuple[float, float], ...],
) -> bool:
    if len(polygon) < 3:
        return False

    x, y = point
    inside = False
    for first, second in zip(polygon, (*polygon[1:], polygon[0]), strict=True):
        x1, y1 = first
        x2, y2 = second

        dx = x2 - x1
        dy = y2 - y1
        cross = (x - x1) * dy - (y - y1) * dx
        if abs(cross) <= 1e-9:
            dot = (x - x1) * dx + (y - y1) * dy
            length_sq = dx * dx + dy * dy
            if -1e-9 <= dot <= length_sq + 1e-9:
                return True

        if (y1 > y) == (y2 > y):
            continue
        intersection_x = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
        if intersection_x >= x:
            inside = not inside
    return inside


_POCHE_VERTEX_TOLERANCE_PT = 1e-6
_POCHE_RECTILINEAR_TOLERANCE_RAD = math.radians(2.0)
_POCHE_COLLINEAR_COS = math.cos(_POCHE_RECTILINEAR_TOLERANCE_RAD)
_POCHE_MIN_ELONGATION_RATIO = 3.0
_POCHE_MIN_LEG_LENGTH_M = 0.2


def _wall_geometry_key(
    first_xy: tuple[float, float],
    second_xy: tuple[float, float],
    thickness_m: float,
) -> tuple[object, ...]:
    """Canonical place of a wall: rounded centerline endpoints plus thickness."""

    return (
        tuple(
            sorted(
                (
                    (round(first_xy[0], 6), round(first_xy[1], 6)),
                    (round(second_xy[0], 6), round(second_xy[1], 6)),
                )
            )
        ),
        round(thickness_m, 6),
    )


def _merge_touching_poche_runs(
    runs: list[_PocheEdgeRun],
) -> list[_PocheEdgeRun]:
    """Join collinear poché boundary runs that meet at a shared vertex.

    A long wall is often filled as several strip polygons end to end; the
    neighbouring rectangles then share their boundary edge and its endpoints.
    Merging the collinear boundary runs first turns such a component back
    into one simple closed polygon, the same join the face pipeline applies
    to collinear CAD segments.
    """

    runs = list(runs)
    while True:
        incident: dict[tuple[float, float], list[int]] = {}
        for index, run in enumerate(runs):
            for point in (run.start_pt, run.end_pt):
                incident.setdefault(
                    (round(point[0], 6), round(point[1], 6)), []
                ).append(index)
        merge = None
        for vertex in sorted(incident):
            members = sorted(incident[vertex])
            for position, first_index in enumerate(members):
                first = runs[first_index]
                first_unit = _poche_unit_from(vertex, _poche_run_far_end(first, vertex))
                if first_unit is None:
                    continue
                for second_index in members[position + 1 :]:
                    second = runs[second_index]
                    second_unit = _poche_unit_from(
                        vertex, _poche_run_far_end(second, vertex)
                    )
                    if second_unit is None:
                        continue
                    if first_unit[0] * second_unit[0] + first_unit[1] * second_unit[
                        1
                    ] > -_POCHE_COLLINEAR_COS:
                        continue
                    merge = (first_index, second_index)
                    break
                if merge is not None:
                    break
            if merge is not None:
                break
        if merge is None:
            return runs
        first, second = runs[merge[0]], runs[merge[1]]
        first_far = _poche_run_far_end(first, vertex)
        second_far = _poche_run_far_end(second, vertex)
        start, end = _canonical_segment(first_far, second_far)
        runs[merge[0]] = _PocheEdgeRun(
            start_pt=start,
            end_pt=end,
            element_ids=tuple(sorted(set(first.element_ids) | set(second.element_ids))),
        )
        runs = [
            run
            for index, run in enumerate(runs)
            if index != merge[1] and run is not None
        ]


def _poche_run_far_end(
    run: _PocheEdgeRun, vertex: tuple[float, float]
) -> tuple[float, float]:
    """The endpoint of ``run`` away from its (rounded) ``vertex`` endpoint."""

    start_key = (round(run.start_pt[0], 6), round(run.start_pt[1], 6))
    return run.end_pt if start_key == vertex else run.start_pt


def _poche_unit_from(
    vertex: tuple[float, float], point: tuple[float, float]
) -> tuple[float, float] | None:
    dx = point[0] - vertex[0]
    dy = point[1] - vertex[1]
    length = math.hypot(dx, dy)
    if length <= 1e-12:
        return None
    return (dx / length, dy / length)


def _join_collinear_poche_legs(
    legs: tuple[_PocheStripLeg, ...],
    transform: _Transform2D,
) -> tuple[_PocheStripLeg, ...]:
    """Join collinear strip-leg walls that touch or nearly touch end to end.

    Partitions filled as several collinear strips in a row are one wall; the
    join tolerance is the same six-inch gap the face pipeline uses to join
    collinear CAD segments, and legs combine only on one line with one
    thickness.  Strips separated by a real opening stay separate walls.
    """

    join_gap_pt = (6.0 * _INCH_M) / transform.meters_per_point
    collinear_offset_pt = (0.25 * _INCH_M) / transform.meters_per_point
    joined: list[_PocheStripLeg] = []
    for leg in sorted(legs, key=lambda item: (item.start_pt, item.end_pt)):
        first, second = _canonical_segment(leg.start_pt, leg.end_pt)
        dx = second[0] - first[0]
        dy = second[1] - first[1]
        length = math.hypot(dx, dy)
        if length <= 1e-12:
            joined.append(leg)
            continue
        ux, uy = dx / length, dy / length
        merge_index = None
        merge = None
        for index, other in enumerate(joined):
            other_first, other_second = _canonical_segment(
                other.start_pt, other.end_pt
            )
            other_dx = other_second[0] - other_first[0]
            other_dy = other_second[1] - other_first[1]
            other_length = math.hypot(other_dx, other_dy)
            if other_length <= 1e-12:
                continue
            oux, ouy = other_dx / other_length, other_dy / other_length
            if abs(ux * oux + uy * ouy) < _POCHE_COLLINEAR_COS:
                continue
            if abs(other.thickness_m - leg.thickness_m) > 1e-6:
                continue
            offset_x = other_first[0] - first[0]
            offset_y = other_first[1] - first[1]
            if abs(offset_x * uy - offset_y * ux) > collinear_offset_pt:
                continue
            other_start_t = offset_x * ux + offset_y * uy
            other_end_t = (
                (other_second[0] - first[0]) * ux
                + (other_second[1] - first[1]) * uy
            )
            other_low, other_high = sorted((other_start_t, other_end_t))
            # Separation between the spans along the line, either order.
            gap = max(other_low - length, -other_high)
            if gap > join_gap_pt:
                continue
            merge_index = index
            merge = (other_low, other_high, other)
            break
        if merge_index is None:
            joined.append(leg)
            continue
        other_low, other_high, other = merge
        start_t = min(0.0, other_low)
        end_t = max(length, other_high)
        merged_start = (first[0] + start_t * ux, first[1] + start_t * uy)
        merged_end = (first[0] + end_t * ux, first[1] + end_t * uy)
        joined[merge_index] = _PocheStripLeg(
            start_pt=merged_start,
            end_pt=merged_end,
            thickness_m=leg.thickness_m,
            length_m=(end_t - start_t) * transform.meters_per_point,
            element_ids=tuple(
                sorted(set(leg.element_ids) | set(other.element_ids))
            ),
            source_layers=tuple(
                sorted(set(leg.source_layers) | set(other.source_layers))
            ),
            dashed=leg.dashed or other.dashed,
            polygon_leg_count=(
                leg.polygon_leg_count + other.polygon_leg_count
            ),
            triangle_count=leg.triangle_count + other.triangle_count,
            orthogonal_fit_error_pt=max(leg.orthogonal_fit_error_pt, other.orthogonal_fit_error_pt),
        )
    return tuple(joined)


def _poche_edge_key(
    start: tuple[float, float],
    end: tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """One canonical segment key, endpoints rounded like a vertex key."""

    first, second = sorted(
        (
            (round(start[0], 6), round(start[1], 6)),
            (round(end[0], 6), round(end[1], 6)),
        )
    )
    return (first, second)


def _triangulated_poche_pieces(
    lines: tuple[PdfLineObservation, ...],
    *, require_known_paint: bool = False,
) -> tuple[
    list[_PocheTrianglePiece],
    dict[
        tuple[tuple[float, float], tuple[float, float]],
        tuple[PdfLineObservation, ...],
    ],
]:
    """Group wall-pattern triangles into poché fill pieces.

    A triangle is three of the passed wall-layer segments that close a
    3-cycle on shared endpoints with non-zero area.  Every edge must carry a
    wall-pattern layer and at least one edge must be a filled polyline or
    rect edge: the extractor merges a triangle edge that coincides exactly
    with an unfilled line on another layer, so not every edge of a drawn
    triangle still arrives filled.  Triangles sharing an identical edge
    union into one piece; pieces that touch only at a point, or whose
    corner is a T-vertex on another triangle's edge, stay separate.
    """

    pattern_lines = sorted(
        (
            line
            for line in lines
            if any(_is_wall_pattern_layer(layer) for layer in line.source_layers)
            and wall_fill_paint(line.fill_grays, require_known=require_known_paint)
        ),
        key=lambda item: item.element_id,
    )
    observations_by_key: dict[
        tuple[tuple[float, float], tuple[float, float]],
        list[PdfLineObservation],
    ] = {}
    for line in pattern_lines:
        observations_by_key.setdefault(
            _poche_edge_key(line.start_pt, line.end_pt), []
        ).append(line)
    if len(observations_by_key) < 3:
        return [], {}

    edges_at_vertex: dict[
        tuple[float, float],
        list[tuple[tuple[float, float], tuple[float, float]]],
    ] = {}
    for key in observations_by_key:
        edges_at_vertex.setdefault(key[0], []).append(key)
        edges_at_vertex.setdefault(key[1], []).append(key)

    triangle_edges: dict[
        tuple[tuple[float, float], ...],
        tuple[tuple[tuple[float, float], tuple[float, float]], ...],
    ] = {}
    for vertex in sorted(edges_at_vertex):
        incident = sorted(edges_at_vertex[vertex])
        for first_position, first in enumerate(incident):
            first_far = first[1] if first[0] == vertex else first[0]
            for second in incident[first_position + 1 :]:
                second_far = second[1] if second[0] == vertex else second[0]
                if first_far == second_far:
                    continue
                closing = _poche_edge_key(first_far, second_far)
                if closing not in observations_by_key:
                    continue
                corners = tuple(sorted((vertex, first_far, second_far)))
                triangle_edges.setdefault(corners, (first, closing, second))
    if not triangle_edges:
        return [], {}

    valid_triangles: list[
        tuple[tuple[float, float], tuple[float, float], ...]
    ] = []
    for corners, keys in sorted(triangle_edges.items()):
        (ax, ay), (bx, by), (cx, cy) = corners
        if abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) <= 1e-9:
            # Collinear corners enclose no area and are no triangle fill.
            continue
        if not any(
            observation.filled
            and observation.primitive_family in {"polyline", "rect"}
            for key in keys
            for observation in observations_by_key[key]
        ):
            continue
        valid_triangles.append(keys)

    key_owners: dict[
        tuple[tuple[float, float], tuple[float, float]],
        list[int],
    ] = {}
    for index, keys in enumerate(valid_triangles):
        for key in keys:
            key_owners.setdefault(key, []).append(index)

    parent = list(range(len(valid_triangles)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first: int, second: int) -> None:
        first_root, second_root = find(first), find(second)
        if first_root != second_root:
            parent[max(first_root, second_root)] = min(first_root, second_root)

    for owners in key_owners.values():
        for other in owners[1:]:
            union(owners[0], other)

    groups: dict[int, list[int]] = {}
    for index in range(len(valid_triangles)):
        groups.setdefault(find(index), []).append(index)

    pieces: list[_PocheTrianglePiece] = []
    for root in sorted(groups):
        members = sorted(groups[root])
        use_counts: dict[
            tuple[tuple[float, float], tuple[float, float]],
            int,
        ] = {}
        for index in members:
            for key in valid_triangles[index]:
                use_counts[key] = use_counts.get(key, 0) + 1
        pieces.append(
            _PocheTrianglePiece(
                edge_keys=tuple(sorted(use_counts)),
                outline_keys=tuple(
                    key
                    for key, count in sorted(use_counts.items())
                    if count == 1
                ),
                interior_keys=tuple(
                    key
                    for key, count in sorted(use_counts.items())
                    if count > 1
                ),
                triangle_count=len(members),
            )
        )
    frozen_observations = {
        key: tuple(observations)
        for key, observations in observations_by_key.items()
    }
    return pieces, frozen_observations


def _outline_edges_cross(
    first: tuple[tuple[float, float], tuple[float, float]],
    second: tuple[tuple[float, float], tuple[float, float]],
) -> bool:
    """True when two outline edges cross or overlap collinearly.

    Edges that only share an endpoint, or continue collinearly from it, are
    ordinary loop neighbours.  An interior crossing, an edge ending in the
    interior of the other, and a positive-length collinear overlap all make
    the outline not one simple loop.
    """

    (ax, ay), (bx, by) = first
    (cx, cy), (dx, dy) = second
    r_x, r_y = bx - ax, by - ay
    s_x, s_y = dx - cx, dy - cy
    first_length = math.hypot(r_x, r_y)
    second_length = math.hypot(s_x, s_y)
    if first_length <= 1e-12 or second_length <= 1e-12:
        return False
    denominator = r_x * s_y - r_y * s_x
    parallel_limit = math.sin(_POCHE_RECTILINEAR_TOLERANCE_RAD)
    if abs(denominator) <= parallel_limit * first_length * second_length:
        # Near-parallel: only a collinear overlap of positive length fails,
        # and only where the edges really lie on one line.
        offset = abs((cx - ax) * r_y - (cy - ay) * r_x) / first_length
        if offset > 1e-3:
            return False
        first_span = ((cx - ax) * r_x + (cy - ay) * r_y) / (first_length**2)
        second_span = ((dx - ax) * r_x + (dy - ay) * r_y) / (first_length**2)
        low, high = sorted((first_span, second_span))
        return min(1.0, high) - max(0.0, low) > 1e-9
    t = ((cx - ax) * s_y - (cy - ay) * s_x) / denominator
    u = ((cx - ax) * r_y - (cy - ay) * r_x) / denominator
    if 1e-9 < t < 1.0 - 1e-9 and 1e-9 < u < 1.0 - 1e-9:
        return True
    interior_first = 1e-9 < t < 1.0 - 1e-9 and (
        abs(u) <= 1e-9 or abs(u - 1.0) <= 1e-9
    )
    interior_second = 1e-9 < u < 1.0 - 1e-9 and (
        abs(t) <= 1e-9 or abs(t - 1.0) <= 1e-9
    )
    return interior_first or interior_second


def _outline_is_one_simple_loop(
    outline_keys: tuple[tuple[tuple[float, float], tuple[float, float]], ...],
) -> bool:
    """Decide whether a piece's outline edges form exactly one simple loop.

    One simple closed loop: every vertex meets exactly two outline edges,
    the edges walk one connected cycle, and no two edges cross or overlap
    collinearly.  A ring of poché around a room walks two cycles here and
    fails, and overlapping or crossing fills fail on the geometric checks.
    """

    if len(outline_keys) < 3:
        return False
    incident: dict[tuple[float, float], list[int]] = {}
    for index, key in enumerate(outline_keys):
        for vertex in key:
            incident.setdefault(vertex, []).append(index)
    if len(incident) != len(outline_keys):
        return False
    if any(len(members) != 2 for members in incident.values()):
        return False
    start = min(incident)
    walked_edges = 0
    current = start
    previous_edge = -1
    while True:
        step = next(
            (index for index in incident[current] if index != previous_edge),
            None,
        )
        if step is None:
            return False
        walked_edges += 1
        key = outline_keys[step]
        next_vertex = key[1] if key[0] == current else key[0]
        if next_vertex == start:
            break
        current = next_vertex
        previous_edge = step
    if walked_edges != len(outline_keys):
        return False
    for first in range(len(outline_keys)):
        for second in range(first + 1, len(outline_keys)):
            if _outline_edges_cross(outline_keys[first], outline_keys[second]):
                return False
    return True


def _orthogonal_poche_frame(
    frame: list[tuple[float, float]],
    meters_per_point: float,
) -> tuple[list[tuple[float, float]], float] | None:
    """Fit only tiny coordinate noise, bounded in paper and physical units.

    Axis constraints come from adjacent edges, never global coordinate
    clustering, which could erase a narrow notch or join separate boundaries.
    """
    count = len(frame)
    edges = [
        (frame[(i + 1) % count][0] - p[0], frame[(i + 1) % count][1] - p[1])
        for i, p in enumerate(frame)
    ]
    if all(min(abs(dx), abs(dy)) <= _POCHE_VERTEX_TOLERANCE_PT for dx, dy in edges):
        outline = tuple((frame[i], frame[(i + 1) % count]) for i in range(count))
        if not _outline_is_one_simple_loop(outline):
            return None
        return frame, 0.0
    parents = [list(range(count)), list(range(count))]

    def find(axis: int, i: int) -> int:
        while parents[axis][i] != i:
            parents[axis][i] = parents[axis][parents[axis][i]]
            i = parents[axis][i]
        return i

    for i, (dx, dy) in enumerate(edges):
        length = math.hypot(dx, dy)
        if length <= _POCHE_VERTEX_TOLERANCE_PT:
            return None
        if min(abs(dx), abs(dy)) > math.sin(_POCHE_RECTILINEAR_TOLERANCE_RAD) * length:
            return None
        # Vertical edges constrain x, horizontal edges constrain y.
        axis = 0 if abs(dx) < abs(dy) else 1
        a, b = find(axis, i), find(axis, (i + 1) % count)
        parents[axis][max(a, b)] = min(a, b)
    fitted = [list(p) for p in frame]
    for axis in (0, 1):
        groups: dict[int, list[int]] = {}
        for i in range(count):
            groups.setdefault(find(axis, i), []).append(i)
        for members in groups.values():
            coordinate = math.fsum(frame[i][axis] for i in members) / len(members)
            for i in members:
                fitted[i][axis] = coordinate
    result = [(p[0], p[1]) for p in fitted]
    error = max(math.dist(a, b) for a, b in zip(frame, result))
    if error > min(0.1, 0.001 / meters_per_point):
        return None
    outline = tuple((result[i], result[(i + 1) % count]) for i in range(count))
    if any(math.dist(a, b) <= _POCHE_VERTEX_TOLERANCE_PT for a, b in outline):
        return None
    if not _outline_is_one_simple_loop(outline):
        return None
    return result, error


def _poche_strip_loop_legs(
    runs: list[_PocheEdgeRun],
    member_ids: tuple[str, ...],
    candidates: tuple[PdfLineObservation, ...],
    transform: _Transform2D,
    options: ImportOptions,
    page_number: int,
    rejections: list[dict[str, object]],
    *,
    triangle_count: int = 0,
) -> tuple[list[_PocheStripLeg], int]:
    """Gate one candidate poché loop and split it into rectangular legs.

    ``runs`` are the collinear-merged boundary runs of one closed candidate,
    ``member_ids`` every element id the loop owns (a triangulated piece also
    owns its interior diagonals and seams), and ``candidates`` the source
    observations those ids name.  The ring walk, rectilinear check, band
    split, and elongation and thickness gates are the shared strip gates.
    A loop that yields no leg records an ambiguity code, except a corner or
    junction fill whose every span stays within the wall-thickness ceiling:
    it only marks a wall junction and is counted, not recorded, so a
    triangulated sheet does not emit one record per corner square.  Returns
    the accepted legs and the junction-fill count.
    """

    member_set = set(member_ids)
    member_layers = tuple(
        sorted(
            {
                layer
                for line in candidates
                if line.element_id in member_set
                for layer in line.source_layers
            }
        )
    )
    member_dashed = any(
        line.dashed for line in candidates if line.element_id in member_set
    )

    def vertex_key(point: tuple[float, float]) -> tuple[float, float]:
        return (round(point[0], 6), round(point[1], 6))

    vertex_runs: dict[tuple[float, float], list[int]] = {}
    for index, run in enumerate(runs):
        for point in (run.start_pt, run.end_pt):
            vertex_runs.setdefault(vertex_key(point), []).append(index)
    if len(vertex_runs) != len(runs) or any(
        len(indexes) != 2 for indexes in vertex_runs.values()
    ):
        # Not one simple closed loop (open chain, crossing strips, or a
        # shared vertex); the generic face pairing keeps this evidence.
        return [], 0

    # Walk the cycle to order the polygon vertices.
    ring: list[tuple[float, float]] = [min(vertex_runs)]
    previous_run = -1
    while True:
        step = next(
            (
                index
                for index in vertex_runs[ring[-1]]
                if index != previous_run
            ),
            None,
        )
        if step is None:
            break
        run = runs[step]
        next_key = vertex_key(
            run.end_pt
            if vertex_key(run.start_pt) == ring[-1]
            else run.start_pt
        )
        if next_key == ring[0]:
            break
        ring.append(next_key)
        previous_run = step
    if len(ring) != len(runs):
        return [], 0

    # The strip frame rests on the loop's longest edge.
    corner_count = len(ring)
    longest = max(
        range(corner_count),
        key=lambda index: math.dist(
            ring[index], ring[(index + 1) % corner_count]
        ),
    )
    dx = ring[(longest + 1) % corner_count][0] - ring[longest][0]
    dy = ring[(longest + 1) % corner_count][1] - ring[longest][1]
    edge_length = math.hypot(dx, dy)
    if edge_length <= _POCHE_VERTEX_TOLERANCE_PT:
        return [], 0
    ux, uy = dx / edge_length, dy / edge_length
    nx, ny = -uy, ux
    sin_tolerance = math.sin(_POCHE_RECTILINEAR_TOLERANCE_RAD)
    rectilinear = True
    for index in range(corner_count):
        span_x = ring[(index + 1) % corner_count][0] - ring[index][0]
        span_y = ring[(index + 1) % corner_count][1] - ring[index][1]
        along = span_x * ux + span_y * uy
        across = span_x * nx + span_y * ny
        angular_limit = sin_tolerance * math.hypot(span_x, span_y)
        if abs(along) > angular_limit and abs(across) > angular_limit:
            rectilinear = False
            break
    if not rectilinear:
        rejections.append(
            {
                "page": page_number,
                "code": "poche_polygon_not_rectilinear",
                "detail": (
                    "a filled closed polygon on a wall layer is not a "
                    "rectilinear strip; it stays unresolved wall evidence"
                ),
                "polygon_edge_count": corner_count,
            }
        )
        return [], 0

    frame = [
        (point[0] * ux + point[1] * uy, point[0] * nx + point[1] * ny) for point in ring
    ]
    fitted = _orthogonal_poche_frame(frame, transform.meters_per_point)
    if fitted is None:
        rejections.append(
            {
                "page": page_number,
                "code": "poche_orthogonal_fit_unresolved",
                "detail": "filled polygon cannot be orthogonally fitted within both 0.1 source point and 1 mm while preserving topology",
            }
        )
        return [], 0
    frame, orthogonal_fit_error_pt = fitted
    if orthogonal_fit_error_pt:
        # Earlier collinear merging must not hide a larger source-boundary
        # deviation when a previously unresolved strip is newly fitted.
        boundary_ids = {element_id for run in runs for element_id in run.element_ids}
        fitted_edges = tuple(zip(frame, (*frame[1:], frame[0])))
        for line in candidates:
            if line.element_id not in boundary_ids:
                continue
            for x, y in (line.start_pt, line.end_pt):
                point = (x * ux + y * uy, x * nx + y * ny)
                distances = []
                for a, b in fitted_edges:
                    dx, dy = b[0] - a[0], b[1] - a[1]
                    fraction = max(
                        0.0,
                        min(
                            1.0,
                            ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy)
                            / (dx * dx + dy * dy),
                        ),
                    )
                    distances.append(
                        math.dist(point, (a[0] + fraction * dx, a[1] + fraction * dy))
                    )
                orthogonal_fit_error_pt = max(orthogonal_fit_error_pt, min(distances))
        if orthogonal_fit_error_pt > min(0.1, 0.001 / transform.meters_per_point):
            rejections.append(
                {
                    "page": page_number,
                    "code": "poche_orthogonal_fit_unresolved",
                    "detail": "original source boundary exceeds the bounded orthogonal fit tolerance",
                }
            )
            return [], 0
    levels = sorted({round(point[1], 6) for point in frame})
    verticals = []
    for index in range(corner_count):
        first, second = frame[index], frame[(index + 1) % corner_count]
        if abs(first[0] - second[0]) <= _POCHE_VERTEX_TOLERANCE_PT:
            verticals.append(
                (first[0], min(first[1], second[1]), max(first[1], second[1]))
            )
    band_legs: list[list[float]] = []
    open_legs: dict[tuple[float, float], list[float]] = {}
    for y_low, y_high in zip(levels, levels[1:]):
        if y_high - y_low <= _POCHE_VERTEX_TOLERANCE_PT:
            continue
        crossings = sorted(
            x
            for x, low, high in verticals
            if low <= y_low + _POCHE_VERTEX_TOLERANCE_PT
            and high >= y_high - _POCHE_VERTEX_TOLERANCE_PT
        )
        band_keys: set[tuple[float, float]] = set()
        for position in range(0, len(crossings) - 1, 2):
            x_a, x_b = crossings[position], crossings[position + 1]
            if x_b - x_a <= _POCHE_VERTEX_TOLERANCE_PT:
                continue
            key = (round(x_a, 6), round(x_b, 6))
            band_keys.add(key)
            existing = open_legs.pop(key, None)
            if existing is not None and (
                abs(existing[3] - y_low) <= _POCHE_VERTEX_TOLERANCE_PT
            ):
                existing[3] = y_high
                open_legs[key] = existing
            else:
                if existing is not None:
                    band_legs.append(existing)
                open_legs[key] = [x_a, x_b, y_low, y_high]
        for key in [key for key in open_legs if key not in band_keys]:
            band_legs.append(open_legs.pop(key))
    band_legs.extend(open_legs.values())

    polygon_legs: list[_PocheStripLeg] = []
    saw_not_elongated = False
    saw_out_of_range = False
    measured_legs: list[list[float]] = []
    meters_per_point = transform.meters_per_point
    for x_a, x_b, y_low, y_high in sorted(band_legs):
        span_x = x_b - x_a
        span_y = y_high - y_low
        thickness_m = min(span_x, span_y) * meters_per_point
        length_m = max(span_x, span_y) * meters_per_point
        elongated = (
            length_m >= _POCHE_MIN_LEG_LENGTH_M
            and length_m >= _POCHE_MIN_ELONGATION_RATIO * thickness_m
        )
        in_range = (
            options.min_wall_thickness_m - 1e-9
            <= thickness_m
            <= options.max_wall_thickness_m + 1e-9
        )
        measured_legs.append([round(thickness_m, 6), round(length_m, 6)])
        if not elongated:
            saw_not_elongated = True
        if not in_range:
            saw_out_of_range = True
        if not (elongated and in_range):
            continue
        if span_x >= span_y:
            first_frame = (x_a, (y_low + y_high) / 2.0)
            second_frame = (x_b, (y_low + y_high) / 2.0)
        else:
            first_frame = ((x_a + x_b) / 2.0, y_low)
            second_frame = ((x_a + x_b) / 2.0, y_high)
        polygon_legs.append(
            _PocheStripLeg(
                start_pt=(
                    first_frame[0] * ux + first_frame[1] * nx,
                    first_frame[0] * uy + first_frame[1] * ny,
                ),
                end_pt=(
                    second_frame[0] * ux + second_frame[1] * nx,
                    second_frame[0] * uy + second_frame[1] * ny,
                ),
                thickness_m=thickness_m,
                length_m=length_m,
                element_ids=member_ids,
                source_layers=member_layers,
                dashed=member_dashed,
                polygon_leg_count=0,
                triangle_count=triangle_count,
                orthogonal_fit_error_pt=orthogonal_fit_error_pt,
            )
        )
    if not polygon_legs:
        thickness_ceiling = options.max_wall_thickness_m + 1e-9
        if measured_legs and all(
            span[0] <= thickness_ceiling and span[1] <= thickness_ceiling
            for span in measured_legs
        ):
            # A corner or junction fill: both spans of every leg stay inside
            # the wall-thickness ceiling, so the fill only marks a wall
            # junction and is counted in the diagnostics, not recorded.
            return [], 1
        if not measured_legs:
            code = "poche_strip_sweep_unresolved"
            detail = "filled polygon produced no closed orthogonal strip bands; it is not a proven junction fill"
        elif saw_not_elongated:
            code = "poche_strip_not_elongated"
            detail = (
                "a filled closed polygon on a wall layer has no elongated "
                "strip leg; it is not wall evidence"
            )
        else:
            code = "poche_strip_thickness_out_of_range"
            detail = (
                "a filled closed strip polygon on a wall layer has a "
                "width outside the wall-thickness range; it is not wall "
                "evidence"
            )
        rejections.append(
            {
                "page": page_number,
                "code": code,
                "detail": detail,
                "leg_thickness_and_length_m": sorted(measured_legs),
            }
        )
        return [], 0
    return (
        [replace(leg, polygon_leg_count=len(polygon_legs)) for leg in polygon_legs],
        0,
    )


def _poche_strip_polygons(
    lines: tuple[PdfLineObservation, ...],
    transform: _Transform2D,
    options: ImportOptions,
    page_number: int,
    *,
    require_known_paint: bool = False,
) -> tuple[
    tuple[_PocheStripLeg, ...],
    list[dict[str, object]],
    frozenset[str],
    _PochePieceStats,
]:
    """Assemble filled poché into wall strips and wall legs.

    Poché often arrives triangulated: a strip is filled as separate filled
    triangles, and the extractor merges identical segments, so a shared
    diagonal or seam arrives once and no closed polygon is left for the
    loop walk.  Wall-pattern triangles are therefore rebuilt into pieces
    first, and each piece is processed on its own.  A piece whose outline
    is one simple closed loop runs the shared strip gates — the collinear
    merge, the ring walk, the rectilinear check, the band split, and the
    elongation and thickness gates — and an accepted piece is consumed
    whole, outline and interior, so no part of it re-enters the face
    pairing.  A piece whose outline is not one simple loop (a hole such as
    a ring of poché around a room, or fills that overlap or cross) records
    ``poche_polygon_not_simple`` and only its interior edges are consumed:
    its outline edges stay wall evidence for the face pairing, and a
    triangulation diagonal must never become a wall face.  Pieces that fail
    the gates keep the existing codes, with corner and junction fills only
    counted.  Filled edges that belong to no triangle keep the original
    closed-polygon path, and legs of all pieces join collinearly as before.

    Everything else fails closed with a code instead of guessing: not
    rectilinear (a symbol), no elongated leg (a column, a solid), or a leg
    width outside the wall-thickness range.  Returns accepted legs, the
    ambiguity records, every consumed strip's element ids, and the piece
    counts, so the face pairing cannot see consumed poché again as half of
    a phantom pair.
    """
    legs: list[_PocheStripLeg] = []
    rejections: list[dict[str, object]] = []
    consumed: set[str] = set()
    junction_fill_count = 0

    pieces, piece_observations = _triangulated_poche_pieces(
        lines, require_known_paint=require_known_paint
    )
    piece_edge_ids: set[str] = set()
    for piece in pieces:
        for key in piece.edge_keys:
            piece_edge_ids.update(
                observation.element_id
                for observation in piece_observations.get(key, ())
            )
    piece_stats = _PochePieceStats(
        triangle_count=sum(piece.triangle_count for piece in pieces),
        piece_count=len(pieces),
    )

    for piece in sorted(pieces, key=lambda item: item.edge_keys):
        if not _outline_is_one_simple_loop(piece.outline_keys):
            piece_stats = replace(
                piece_stats,
                piece_not_simple_count=piece_stats.piece_not_simple_count + 1,
            )
            rejections.append(
                {
                    "page": page_number,
                    "code": "poche_polygon_not_simple",
                    "detail": (
                        "a triangulated poché piece's outline is not one "
                        "simple closed loop (a hole, or overlapping or "
                        "crossing fills); only its interior edges stay "
                        "consumed and its outline stays wall evidence"
                    ),
                    "poche_triangle_count": piece.triangle_count,
                }
            )
            for key in piece.interior_keys:
                consumed.update(
                    observation.element_id
                    for observation in piece_observations.get(key, ())
                )
            continue
        runs = _merge_touching_poche_runs(
            [
                _PocheEdgeRun(
                    start_pt=key[0],
                    end_pt=key[1],
                    element_ids=(piece_observations[key][0].element_id,),
                )
                for key in piece.outline_keys
            ]
        )
        piece_observations_by_id = {
            observation.element_id: observation
            for key in piece.edge_keys
            for observation in piece_observations.get(key, ())
        }
        member_ids = tuple(sorted(piece_observations_by_id))
        piece_legs, fills = _poche_strip_loop_legs(
            runs,
            member_ids,
            tuple(piece_observations_by_id.values()),
            transform,
            options,
            page_number,
            rejections,
            triangle_count=piece.triangle_count,
        )
        junction_fill_count += fills
        if piece_legs:
            piece_stats = replace(
                piece_stats,
                piece_accepted_count=piece_stats.piece_accepted_count + 1,
            )
            legs.extend(piece_legs)
            consumed.update(member_ids)

    def vertex_key(point: tuple[float, float]) -> tuple[float, float]:
        return (round(point[0], 6), round(point[1], 6))

    remaining = tuple(
        line for line in lines if line.element_id not in piece_edge_ids
    )
    candidates = [
        line
        for line in remaining
        if line.filled and line.primitive_family in {"polyline", "rect"}
        and wall_fill_paint(line.fill_grays, require_known=require_known_paint)
    ]
    if candidates:
        runs = [
            _PocheEdgeRun(
                start_pt=first,
                end_pt=second,
                element_ids=(line.element_id,),
            )
            for line in candidates
            for first, second in (_canonical_segment(line.start_pt, line.end_pt),)
        ]
        runs = _merge_touching_poche_runs(runs)

        endpoint_runs: dict[tuple[float, float], list[int]] = {}
        for index, run in enumerate(runs):
            for point in (run.start_pt, run.end_pt):
                endpoint_runs.setdefault(vertex_key(point), []).append(index)

        parent = list(range(len(runs)))

        def find(index: int) -> int:
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        def union(first: int, second: int) -> None:
            first_root, second_root = find(first), find(second)
            if first_root != second_root:
                parent[max(first_root, second_root)] = min(first_root, second_root)

        for members in endpoint_runs.values():
            for other in members[1:]:
                union(members[0], other)

        components: dict[int, list[int]] = {}
        for index in range(len(runs)):
            components.setdefault(find(index), []).append(index)

        for root in sorted(components):
            members = sorted(components[root])
            if len(members) < 3:
                continue
            member_ids = tuple(
                sorted(
                    {
                        element_id
                        for index in members
                        for element_id in runs[index].element_ids
                    }
                )
            )
            component_legs, fills = _poche_strip_loop_legs(
                [runs[index] for index in members],
                member_ids,
                candidates,
                transform,
                options,
                page_number,
                rejections,
            )
            junction_fill_count += fills
            if component_legs:
                legs.extend(component_legs)
                consumed.update(member_ids)
    piece_stats = replace(
        piece_stats, junction_fill_count=junction_fill_count
    )

    joined = list(_join_collinear_poche_legs(tuple(legs), transform))
    joined.sort(key=lambda leg: (leg.start_pt, leg.end_pt))
    return tuple(joined), rejections, frozenset(consumed), piece_stats


def _pair_ends_on_poche_leg(
    pair: _WallFacePair,
    legs: tuple[_PocheStripLeg, ...],
    transform: _Transform2D,
) -> bool:
    """Decide whether a partial pair ends on an accepted poché leg.

    One of the pair's endpoints must lie within the twelve-inch junction
    tolerance of the leg's rectangle (the centerline, ± half the thickness,
    over its length) while the leg crosses the pair at fifteen degrees or
    more, the same crossing an endpoint junction of drawn wall faces needs.
    """

    if not legs:
        return False
    dx = pair.end_pt[0] - pair.start_pt[0]
    dy = pair.end_pt[1] - pair.start_pt[1]
    length = math.hypot(dx, dy)
    if length <= 1e-12:
        return False
    vx, vy = dx / length, dy / length
    minimum_cross = math.sin(math.radians(15.0))
    junction_tolerance_pt = (12.0 * _INCH_M) / transform.meters_per_point
    for endpoint in (pair.start_pt, pair.end_pt):
        for leg in legs:
            leg_dx = leg.end_pt[0] - leg.start_pt[0]
            leg_dy = leg.end_pt[1] - leg.start_pt[1]
            leg_length_sq = leg_dx * leg_dx + leg_dy * leg_dy
            if leg_length_sq <= 1e-12:
                continue
            if abs(vx * leg_dy - vy * leg_dx) < minimum_cross:
                continue
            t = (
                (endpoint[0] - leg.start_pt[0]) * leg_dx
                + (endpoint[1] - leg.start_pt[1]) * leg_dy
            ) / leg_length_sq
            t = max(0.0, min(1.0, t))
            qx = leg.start_pt[0] + t * leg_dx
            qy = leg.start_pt[1] + t * leg_dy
            distance = (
                math.hypot(endpoint[0] - qx, endpoint[1] - qy)
                - leg.thickness_m / (2.0 * transform.meters_per_point)
            )
            if max(0.0, distance) <= junction_tolerance_pt:
                return True
    return False


def _curved_wall_pairs(page, meters_per_point, options):
    boxes, _ = _title_block_exclusion(page)
    boxes = list(boxes)
    for text in page.texts:
        if _ARC_EXCLUSION_TEXT_RE.search(text.text):
            containing = [
                rect.bbox_pt
                for rect in page.rects
                if _inside(rect.bbox_pt, text.center_pt)
            ]
            if containing:
                boxes.append(min(containing, key=_bbox_area))
            elif _RADIUS_OR_DIAMETER_RE.search(text.text):
                x, y = text.center_pt
                boxes.append((x - 144, y - 144, x + 144, y + 144))
    return arc_pairs(page, meters_per_point, options, boxes)


def _curved_wall_entities(
    page, transform, level, level_info, source_id, options, ambiguities
):
    if not page.curves or level.height_m is None or level_info.height is None:
        return (), set()
    anchor = _sheet_anchor(page)
    if anchor is None:
        return (), set()
    pairs, rejections = _curved_wall_pairs(page, transform.meters_per_point, options)
    ambiguities.extend(rejections)
    walls = []
    consumed = set()
    for pair in pairs:
        coordinates = tuple(transform.apply(point) for point in pair.points_pt)
        coordinates = min(coordinates, tuple(reversed(coordinates)))
        geometry = "|".join(f"{x:.4f},{y:.4f}" for x, y in coordinates)
        sources = sorted({curve.element_id for curve in pair.boundaries})
        confidence = min(
            transform.confidence,
            level_info.height_confidence or options.assumed_value_confidence,
            0.65,
        )
        attributes = {
            "recognition": "concentric_curved_wall_faces",
            "source_boundaries": sources,
            "max_chord_error_pt": 0.1,
            "source_chord_error_pt": max(c.max_chord_error_pt for c in pair.boundaries),
            "circle_fit_radial_range_pt": 0.1,
            "closed_enclosure_proven": False,
        }
        wall = Wall(
            id=stable_id(
                "wall",
                f"{source_id}|sheet:{anchor}|level:{level_info.anchor}|curved-wall:{geometry}",
            ),
            level_id=level.id,
            centerline=Polyline3D(
                points=tuple(
                    Point3(x=x, y=y, z=level.elevation_m) for x, y in coordinates
                )
            ),
            thickness_m=pair.thickness_m,
            height_m=level.height_m,
            confidence=confidence,
            provenance=(
                _provenance(
                    source_id,
                    page.page_number,
                    method="centerline inferred from unique scale-backed concentric cubic boundaries",
                    confidence=confidence,
                    source_element_id="+".join(sources),
                    attributes=attributes,
                )
                + _level_measurement_provenance(
                    source_id, level_info.height, field="height_m"
                )
            ),
            attributes={"pdf_architecture": attributes},
        )
        walls.append(_WallContext(wall, page.page_number, None, None))
        for line in page.lines:
            if line.primitive_family in {"curve", "polyline"} and any(
                all(
                    math.dist(p, q) < 0.001
                    for p, q in zip(sorted((line.start_pt, line.end_pt)), sorted(chord))
                )
                for curve in pair.boundaries
                for chord in curve.chord_endpoints
            ):
                consumed.add(line.element_id)
    return tuple(walls), consumed


def _geometric_wall_loop_entities(
    page: PdfPageObservation,
    transform: _Transform2D,
    level: Level,
    level_info: _LevelInfo,
    source_id: str,
    options: ImportOptions,
    rooms: tuple[_RoomLabel, ...],
    ambiguities: list[dict[str, object]],
    *,
    excluded_element_ids: set[str] | None = None,
    allow_partial_faces: bool = True,
    allow_bounded_unlayered_poche: bool = False,
    sheet_anchor: str | None = None,
    curved_contexts: tuple[_WallContext, ...] = (),
    existing_wall_contexts: tuple[_WallContext, ...] = (),
    existing_spaces: tuple[Space, ...] = (),
) -> tuple[
    tuple[_WallContext, ...],
    tuple[Space, ...],
    dict[str, object],
]:
    if level.height_m is None or level_info.height is None:
        return (), (), {}
    sheet_anchor = sheet_anchor or _sheet_anchor(page)
    if sheet_anchor is None:
        return (), (), {}

    diagnostics: dict[str, object] = {}
    # Rectangles on an accepted wall layer are wall evidence too (a wall drawn
    # as one thin rectangle): their outline segments pair like drawn lines.
    # Sheet-frame rectangles stay out; they locate the media, not a building.
    rect_wall_segments = _rect_edge_segments(
        (
            rect
            for rect in _wall_layer_rects(page)
            if not _is_sheet_frame_enclosure(page, rect.bbox_pt)
        ),
        page.page_number,
    )
    explicit_wall_lines = (
        *(
            line
            for line in page.lines
            if any(_is_wall_source_layer(layer) for layer in line.source_layers)
        ),
        *rect_wall_segments,
    )
    if page.hidden_wall_source_present and len(explicit_wall_lines) < 4:
        diagnostics.update({
            "wall_source_layer_filter": "hidden_wall_layer_unresolved",
            "explicit_wall_source_segment_count": len(explicit_wall_lines),
            "closed_loop_pair_count": 0,
            "partial_pair_count": 0,
        })
        ambiguities.append({
            "page": page.page_number,
            "code": "hidden_wall_layer_unresolved",
            "detail": "hidden wall-layer geometry was excluded; visible wall evidence is insufficient",
        })
        return (), (), diagnostics
    # A recovered, authoritatively bounded construction plan can have no CAD
    # wall layers. Use the same known-paint strip proof that established its
    # registration evidence, rather than sending its material boundaries back
    # through the proximity-only dimension-line rejection. This does not exempt
    # ordinary strokes from dimension checks or admit sheet-wide legend fills.
    poche_source_lines = explicit_wall_lines
    if allow_bounded_unlayered_poche:
        explicit_ids = {line.element_id for line in explicit_wall_lines}
        poche_source_lines = (*explicit_wall_lines, *(
            line for line in (*page.lines, *rect_wall_segments)
            if line.element_id not in explicit_ids
            and line.element_id not in (excluded_element_ids or set())
            and not _is_sheet_border_segment(page, line.start_pt, line.end_pt)
            and wall_fill_paint(line.fill_grays, require_known=True)
        ))
    (
        poche_legs,
        poche_rejections,
        poche_strip_edge_ids,
        poche_piece_stats,
    ) = _poche_strip_polygons(
        poche_source_lines,
        transform,
        options,
        page.page_number,
    )
    ambiguities.extend(poche_rejections)
    if poche_strip_edge_ids:
        # A strip consumed as wall poché must not re-enter the face pairing:
        # its rectangular legs, not a partial overlap of its faces, become
        # the walls.
        explicit_wall_lines = tuple(
            line
            for line in explicit_wall_lines
            if line.element_id not in poche_strip_edge_ids
        )
        stripped_page = replace(
            page,
            lines=tuple(
                line
                for line in page.lines
                if line.element_id not in poche_strip_edge_ids
            ),
        )
    else:
        stripped_page = page
    pair_page = (
        replace(stripped_page, lines=explicit_wall_lines)
        if len(explicit_wall_lines) >= 4
        else stripped_page
    )
    pairs = _geometric_wall_face_pairs(
        pair_page,
        transform,
        options,
        excluded_element_ids=excluded_element_ids,
        diagnostics=diagnostics,
    )
    if pair_page is not stripped_page and not pairs and not page.hidden_wall_source_present:
        diagnostics = {}
        pair_page = stripped_page
        pairs = _geometric_wall_face_pairs(
            stripped_page,
            transform,
            options,
            excluded_element_ids=excluded_element_ids,
            diagnostics=diagnostics,
        )
    diagnostics["wall_source_layer_filter"] = (
        "explicit_wall_layers" if pair_page is not stripped_page else "all_source_vectors"
    )
    diagnostics["explicit_wall_source_segment_count"] = len(explicit_wall_lines)
    ambiguous_run_segments: tuple[
        tuple[tuple[float, float], tuple[float, float]], ...
    ] = diagnostics.pop("_ambiguous_run_segments", ()) or ()
    if not pairs:
        # Pair-based walls are absent, but accepted poché strips below can
        # still materialize walls, so the pass continues.
        diagnostics["closed_loop_pair_count"] = 0
        diagnostics["partial_pair_count"] = 0

    raw_loops = _wall_pair_closed_loops(pairs, transform, options)
    rejected_frame_pairs: set[int] = set()
    loops = []
    for loop_indexes, polygon, endpoint_vertices in raw_loops:
        source_points = [
            point
            for index in loop_indexes
            for point in (pairs[index].start_pt, pairs[index].end_pt)
        ]
        source_bbox = (
            min(point[0] for point in source_points),
            min(point[1] for point in source_points),
            max(point[0] for point in source_points),
            max(point[1] for point in source_points),
        )
        if _is_sheet_frame_enclosure(page, source_bbox):
            rejected_frame_pairs.update(loop_indexes)
        else:
            loops.append((loop_indexes, polygon, endpoint_vertices))
    if rejected_frame_pairs:
        ambiguities.append({
            "page": page.page_number,
            "code": "sheet_frame_enclosure_rejected",
            "detail": "near-page paired wall-face frame is not building geometry",
            "rejected_wall_pair_count": len(rejected_frame_pairs),
        })
    loop_endpoint_vertices: dict[
        int,
        tuple[tuple[float, float], tuple[float, float]],
    ] = {}
    loop_pair_indexes: set[int] = set()
    for loop_indexes, _, endpoint_vertices in loops:
        for index in loop_indexes:
            loop_pair_indexes.add(index)
            loop_endpoint_vertices[index] = (
                endpoint_vertices[(index, 0)],
                endpoint_vertices[(index, 1)],
            )

    diagnostics["closed_loop_pair_count"] = len(loop_pair_indexes)
    partial_pair_indexes = {
        index for index in range(len(pairs))
        if index not in loop_pair_indexes and index not in rejected_frame_pairs
    }
    partial_min_length_m = 24.0 * _INCH_M
    short_partial_pair_indexes = {
        index
        for index in partial_pair_indexes
        if math.dist(pairs[index].start_pt, pairs[index].end_pt)
        * transform.meters_per_point
        < partial_min_length_m
    }
    # Line-drawn partitions often end on a poché wall: once the strips are
    # consumed as walls, their edges no longer give those partitions an
    # endpoint junction.  A partial pair still counts as junction supported
    # when one of its endpoints lies within the junction tolerance of an
    # accepted poché leg's rectangle while the leg crosses the pair like a
    # wall would.
    poche_junction_pair_indexes = {
        index
        for index in sorted(partial_pair_indexes)
        if not pairs[index].junction_supported
        and _pair_ends_on_poche_leg(pairs[index], poche_legs, transform)
    }
    curve_junction_pair_indexes = {
        index for index in partial_pair_indexes
        if any(
            abs(pairs[index].thickness_m - context.wall.thickness_m) <= .01
            and any(math.dist(transform.apply(point), (end.x,end.y)) <= .01
                    for point in (pairs[index].start_pt,pairs[index].end_pt)
                    for end in (context.wall.centerline.points[0],context.wall.centerline.points[-1]))
            for context in curved_contexts
        )
    }
    # Shell recognition consumes its wall-face strokes before this pass. A
    # door-gapped partition still has a supported T junction on those already
    # materialized walls; consuming their strokes must not erase that proof.
    interior_polygons = [polygon for _, polygon, _ in loops] + [
        tuple((point.x, point.y) for point in space.footprint.points)
        for space in existing_spaces
    ]

    def is_interior_pair(pair: _WallFacePair) -> bool:
        a, b = transform.apply(pair.start_pt), transform.apply(pair.end_pt)
        midpoint = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        return any(
            all(_point_in_polygon(point, polygon) for point in (a, midpoint, b))
            for polygon in interior_polygons
        )

    body_junction_pair_indexes = {
        index for index in partial_pair_indexes
        if pairs[index].body_junction_supported and is_interior_pair(pairs[index])
    }

    def ends_on_existing_wall(pair: _WallFacePair) -> bool:
        if not is_interior_pair(pair):
            return False
        a, b = transform.apply(pair.start_pt), transform.apply(pair.end_pt)
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        for context in existing_wall_contexts:
            points = context.wall.centerline.points
            for start, end in zip(points, points[1:]):
                wx, wy = end.x - start.x, end.y - start.y
                wall_length = math.hypot(wx, wy)
                if (
                    wall_length <= 1e-12
                    or abs(dx * wy - dy * wx)
                    < length * wall_length * math.sin(math.radians(15))
                ):
                    continue
                for x, y in (a, b):
                    t = max(0.0, min(1.0, (
                        (x - start.x) * wx + (y - start.y) * wy
                    ) / wall_length ** 2))
                    if (
                        math.hypot(x - start.x - t * wx, y - start.y - t * wy)
                        <= 12 * _INCH_M + context.wall.thickness_m / 2
                    ):
                        return True
        return False

    existing_junction_pair_indexes = {
        index for index in partial_pair_indexes
        if ends_on_existing_wall(pairs[index])
    }
    no_junction_partial_pair_indexes = {
        index
        for index in partial_pair_indexes
        if index not in short_partial_pair_indexes
        and not pairs[index].junction_supported
        and index not in poche_junction_pair_indexes
        and index not in curve_junction_pair_indexes
        and index not in existing_junction_pair_indexes
        and index not in body_junction_pair_indexes
    }
    evidence_supported_partial_pair_indexes = (
        partial_pair_indexes
        - short_partial_pair_indexes
        - no_junction_partial_pair_indexes
    )
    # A tie on one face run only hides the wall evidence it could plausibly
    # belong to: partial pairs near that ambiguous run stay suppressed, while
    # unaffected partial walls elsewhere on the drawing are still promoted.
    ambiguity_radius_pt = max(
        options.max_wall_thickness_m, 12.0 * _INCH_M
    ) / transform.meters_per_point

    def _near_ambiguous_run(index: int) -> bool:
        pair = pairs[index]
        return any(
            _segment_to_segment_distance_pt(
                pair.start_pt, pair.end_pt, run_start, run_end
            )
            <= ambiguity_radius_pt
            for run_start, run_end in ambiguous_run_segments
        )

    ambiguity_near_partial_pair_indexes = {
        index
        for index in evidence_supported_partial_pair_indexes
        if _near_ambiguous_run(index)
    }
    allow_partial_pairs = allow_partial_faces
    promoted_partial_pair_indexes = (
        evidence_supported_partial_pair_indexes - ambiguity_near_partial_pair_indexes
        if allow_partial_pairs
        else set()
    )
    diagnostics["partial_wall_min_length_m"] = round(partial_min_length_m, 6)
    diagnostics["partial_candidate_pair_count"] = len(partial_pair_indexes)
    diagnostics["partial_short_rejected_count"] = len(short_partial_pair_indexes)
    diagnostics["partial_no_junction_rejected_count"] = len(
        no_junction_partial_pair_indexes
    )
    diagnostics["partial_ambiguity_suppressed_count"] = len(
        ambiguity_near_partial_pair_indexes
    )
    diagnostics["partial_pair_count"] = len(promoted_partial_pair_indexes)
    diagnostics["suppressed_partial_pair_count"] = (
        len(partial_pair_indexes) - len(promoted_partial_pair_indexes)
    )

    contexts_by_anchor: dict[str, _WallContext] = {}
    spaces: list[Space] = []
    height_confidence = level_info.height_confidence or options.assumed_value_confidence
    source_layers_by_element = {
        line.element_id: line.source_layers for line in pair_page.lines
    }

    for index, pair in enumerate(pairs):
        if (
            index not in loop_pair_indexes
            and index not in promoted_partial_pair_indexes
        ):
            continue
        wall_identity = (
            f"{source_id}|sheet:{sheet_anchor}|level:{level_info.anchor}|"
            f"wall-geometry:{pair.geometry_anchor}"
        )
        wall_id = stable_id("wall", wall_identity)
        source_layer_names = sorted({
            layer
            for element_id in pair.source_element_ids
            for layer in source_layers_by_element.get(element_id, ())
        })
        if index in loop_endpoint_vertices:
            first_xy, second_xy = loop_endpoint_vertices[index]
            wall_confidence = min(transform.confidence, height_confidence, 0.78)
            recognition = "geometric_parallel_wall_faces"
            method = (
                "wall centerline inferred from a unique geometric pairing of "
                "parallel PDF wall faces after joining collinear source segments; "
                "the pair participates in an unambiguous closed loop"
            )
        else:
            first_xy = transform.apply(pair.start_pt)
            second_xy = transform.apply(pair.end_pt)
            wall_confidence = min(transform.confidence, height_confidence, 0.42)
            recognition = "geometric_parallel_wall_face_partial"
            method = (
                "partial wall centerline inferred from a unique geometric pairing "
                "of parallel PDF wall faces after joining collinear source segments; "
                "no closed enclosure was proven"
            )
        pair_junction_supported = (
            pair.junction_supported or index in poche_junction_pair_indexes
            or index in curve_junction_pair_indexes
            or index in existing_junction_pair_indexes
            or index in body_junction_pair_indexes
        )
        junction_source_attributes = (
            {"junction_source": "poche_leg"}
            if index in poche_junction_pair_indexes
            else {"junction_source": "curved_wall"} if index in curve_junction_pair_indexes
            else {"junction_source": "materialized_wall"} if index in existing_junction_pair_indexes
            else {"junction_source": "interior_wall_face"} if index in body_junction_pair_indexes
            else {}
        )

        wall = Wall(
            id=wall_id,
            level_id=level.id,
            centerline=Polyline3D(
                points=(
                    Point3(x=first_xy[0], y=first_xy[1], z=level.elevation_m),
                    Point3(x=second_xy[0], y=second_xy[1], z=level.elevation_m),
                )
            ),
            thickness_m=pair.thickness_m,
            height_m=level.height_m,
            confidence=wall_confidence,
            provenance=(
                _provenance(
                    source_id,
                    page.page_number,
                    method=method,
                    confidence=wall_confidence,
                    source_element_id="+".join(pair.source_element_ids),
                    attributes={
                        **{
                            "source_boundaries": list(pair.source_element_ids),
                            "geometry_anchor": pair.geometry_anchor,
                            "primitive_families": list(pair.primitive_families),
                            "dashed_source": pair.dashed,
                            "junction_supported": pair_junction_supported,
                            "closed_loop": index in loop_pair_indexes,
                            "source_layers": source_layer_names,
                        },
                        **junction_source_attributes,
                    },
                )
                + _level_measurement_provenance(
                    source_id,
                    level_info.height,
                    field="height_m",
                )
            ),
            attributes={
                "pdf_architecture": {
                    **{
                        "recognition": recognition,
                        "geometry_anchor": pair.geometry_anchor,
                        "source_boundaries": list(pair.source_element_ids),
                        "primitive_families": list(pair.primitive_families),
                        "dashed_source": pair.dashed,
                        "junction_supported": pair_junction_supported,
                        "closed_loop": index in loop_pair_indexes,
                        "source_layers": source_layer_names,
                    },
                    **junction_source_attributes,
                }
            },
        )
        contexts_by_anchor[pair.geometry_anchor] = _WallContext(
            wall,
            page.page_number,
            None,
            None,
        )

    # Walls drawn as filled poché strips: each accepted strip's rectangular
    # legs become walls.  A leg whose canonical place already holds an emitted
    # wall is the same wall drawn both ways and is not emitted again.
    poche_wall_count = 0
    emitted_geometry_keys = {
        _wall_geometry_key(
            (context.wall.centerline.points[0].x, context.wall.centerline.points[0].y),
            (context.wall.centerline.points[-1].x, context.wall.centerline.points[-1].y),
            context.wall.thickness_m,
        )
        for context in contexts_by_anchor.values()
    }
    for leg in poche_legs:
        geometry_anchor = _rounded_wall_anchor(
            leg.start_pt, leg.end_pt, transform
        )
        first_xy = transform.apply(leg.start_pt)
        second_xy = transform.apply(leg.end_pt)
        geometry_key = _wall_geometry_key(
            first_xy, second_xy, leg.thickness_m
        )
        if (
            geometry_anchor in contexts_by_anchor
            or geometry_key in emitted_geometry_keys
        ):
            continue
        emitted_geometry_keys.add(geometry_key)
        wall_identity = (
            f"{source_id}|sheet:{sheet_anchor}|level:{level_info.anchor}|"
            f"wall-geometry:{geometry_anchor}"
        )
        wall_id = stable_id("wall", wall_identity)
        wall_confidence = min(transform.confidence, height_confidence, 0.78)
        if leg.triangle_count > 0:
            leg_method = (
                "wall centerline from a filled poché strip's parallel faces; "
                "the strip was rebuilt from a triangulated fill and split "
                "into rectangular legs at its corners"
            )
        else:
            leg_method = (
                "wall centerline from a filled poché strip's parallel "
                "faces; the closed strip polygon was split into "
                "rectangular legs at its corners"
            )
        fit_attributes = (
            {
                "orthogonal_fit_max_error_pt": leg.orthogonal_fit_error_pt,
                "orthogonal_fit_max_error_m": leg.orthogonal_fit_error_pt
                * transform.meters_per_point,
            }
            if leg.orthogonal_fit_error_pt
            else {}
        )
        fit_provenance = (
            (
                Provenance(
                    source_kind="architectural_pdf",
                    source_id=source_id,
                    source_element_id="+".join(leg.element_ids),
                    page=page.page_number,
                    method="bounded orthogonal fit of source wall-strip coordinates",
                    confidence=wall_confidence,
                    derivation=DERIVATION_INFERRED,
                    scope_paths=("centerline", "thickness_m"),
                    attributes=fit_attributes,
                ),
            )
            if fit_attributes
            else ()
        )
        wall = Wall(
            id=wall_id,
            level_id=level.id,
            centerline=Polyline3D(
                points=(
                    Point3(x=first_xy[0], y=first_xy[1], z=level.elevation_m),
                    Point3(x=second_xy[0], y=second_xy[1], z=level.elevation_m),
                )
            ),
            thickness_m=leg.thickness_m,
            height_m=level.height_m,
            confidence=wall_confidence,
            provenance=(
                _provenance(
                    source_id,
                    page.page_number,
                    method=leg_method,
                    confidence=wall_confidence,
                    source_element_id="+".join(leg.element_ids),
                    attributes={
                        "source_boundaries": list(leg.element_ids),
                        "geometry_anchor": geometry_anchor,
                        "primitive_families": ["polyline"],
                        "dashed_source": leg.dashed,
                        "junction_supported": leg.polygon_leg_count > 1,
                        "closed_loop": False,
                        "source_layers": list(leg.source_layers),
                        "poche_leg_count": leg.polygon_leg_count,
                        "poche_leg_length_m": round(leg.length_m, 6),
                        "poche_triangle_count": leg.triangle_count,
                        **fit_attributes,
                    },
                )
                + fit_provenance
                + _level_measurement_provenance(
                    source_id,
                    level_info.height,
                    field="height_m",
                )
            ),
            attributes={
                "pdf_architecture": {
                    "recognition": "poche_strip_wall_faces",
                    "geometry_anchor": geometry_anchor,
                    "source_boundaries": list(leg.element_ids),
                    "primitive_families": ["polyline"],
                    "dashed_source": leg.dashed,
                    "junction_supported": leg.polygon_leg_count > 1,
                    "closed_loop": False,
                    "source_layers": list(leg.source_layers),
                    "poche_leg_count": leg.polygon_leg_count,
                    "poche_leg_length_m": round(leg.length_m, 6),
                    "poche_triangle_count": leg.triangle_count,
                    **fit_attributes,
                }
            },
        )
        contexts_by_anchor[geometry_anchor] = _WallContext(
            wall,
            page.page_number,
            None,
            None,
        )
        poche_wall_count += 1
    diagnostics["poche_strip_leg_count"] = len(poche_legs)
    diagnostics["poche_strip_wall_count"] = poche_wall_count
    diagnostics["poche_strip_rejected_count"] = len(poche_rejections)
    diagnostics["poche_triangle_count"] = poche_piece_stats.triangle_count
    diagnostics["poche_piece_count"] = poche_piece_stats.piece_count
    diagnostics["poche_piece_accepted_count"] = (
        poche_piece_stats.piece_accepted_count
    )
    diagnostics["poche_piece_not_simple_count"] = (
        poche_piece_stats.piece_not_simple_count
    )
    diagnostics["poche_junction_fill_count"] = (
        poche_piece_stats.junction_fill_count
    )

    for loop_indexes, polygon_xy, _ in loops:
        wall_ids: list[str] = []
        source_ids: set[str] = set()
        loop_wall_anchors = tuple(pairs[index].geometry_anchor for index in loop_indexes)
        loop_identity = (
            f"{source_id}|sheet:{sheet_anchor}|level:{level_info.anchor}|"
            f"wall-loop:{';'.join(loop_wall_anchors)}"
        )
        for index in loop_indexes:
            pair = pairs[index]
            wall_ids.append(contexts_by_anchor[pair.geometry_anchor].wall.id)
            source_ids.update(pair.source_element_ids)

        contained_rooms = sorted(
            (
                room
                for room in rooms
                if _point_in_polygon(
                    transform.apply(_room_label_center_pt(room)),
                    polygon_xy,
                )
            ),
            key=lambda room: (room.observation.element_id, room.anchor),
        )
        room = _select_room_label(
            page,
            contained_rooms,
            polygon_xy,
            ambiguities,
            transform=transform,
            enclosure_attributes={
                "wall_geometry_anchors": list(loop_wall_anchors),
            },
        )

        space_confidence = min(
            transform.confidence,
            height_confidence,
            min(
                contexts_by_anchor[anchor].wall.confidence
                for anchor in loop_wall_anchors
            ),
            room.confidence if room is not None else 1.0,
            0.72,
        )
        space_provenance = _provenance(
            source_id,
            page.page_number,
            method=(
                "space footprint joined from one unambiguous closed loop of "
                "geometrically paired wall centerlines"
            ),
            confidence=space_confidence,
            source_element_id="+".join(sorted(source_ids)),
            attributes={
                "wall_ids": sorted(wall_ids),
                "wall_geometry_anchors": list(loop_wall_anchors),
            },
        )
        space_attributes: dict[str, object] = {
            "recognition": "geometric_parallel_wall_closed_loop",
            "sheet_anchor": sheet_anchor,
            "wall_ids": sorted(wall_ids),
        }
        if room is not None:
            label_provenance_attributes: dict[str, object] = {
                "label_anchor": room.anchor,
                "source_text": room.name,
            }
            if len(_room_label_sources(room)) > 1:
                label_provenance_attributes["source_text_elements"] = [
                    item.element_id for item in _room_label_sources(room)
                ]
            if room.selection_provenance is not None:
                label_provenance_attributes["label_selection"] = room.selection_provenance
            space_provenance += _provenance(
                source_id,
                page.page_number,
                method="room label assigned by text position inside closed wall loop",
                confidence=room.confidence,
                source_element_id=room.observation.element_id,
                attributes=label_provenance_attributes,
            )
            space_attributes.update(
                {
                    "label_anchor": room.anchor,
                    "label_confidence": room.confidence,
                    "label_method": "text_inside_closed_wall_loop",
                    "label_source_element_id": room.observation.element_id,
                }
            )
            if len(_room_label_sources(room)) > 1:
                space_attributes["label_source_element_ids"] = [
                    item.element_id for item in _room_label_sources(room)
                ]

        spaces.append(
            Space(
                id=stable_id("space", loop_identity),
                name=room.name if room is not None else None,
                level_id=level.id,
                footprint=Polygon3D(
                    points=tuple(
                        Point3(x=x, y=y, z=level.elevation_m)
                        for x, y in polygon_xy
                    )
                ),
                height_m=level.height_m,
                usage=room.usage if room is not None else None,
                confidence=space_confidence,
                provenance=(
                    space_provenance
                    + _level_measurement_provenance(
                        source_id,
                        level_info.height,
                        field="height_m",
                    )
                ),
                attributes={"pdf_architecture": space_attributes},
            )
        )

    return (
        tuple(
            sorted(
                contexts_by_anchor.values(),
                key=lambda context: context.wall.id,
            )
        ),
        tuple(sorted(spaces, key=lambda space: space.id)),
        diagnostics,
    )


def _distance_to_segment(
    point: tuple[float, float],
    start: Point3,
    end: Point3,
) -> tuple[float, tuple[float, float], float]:
    vx = end.x - start.x
    vy = end.y - start.y
    length_sq = vx * vx + vy * vy
    if length_sq <= 1e-12:
        return (math.inf, (start.x, start.y), 0.0)
    t = ((point[0] - start.x) * vx + (point[1] - start.y) * vy) / length_sq
    t = max(0.0, min(1.0, t))
    qx = start.x + t * vx
    qy = start.y + t * vy
    return (math.hypot(point[0] - qx, point[1] - qy), (qx, qy), t)


def _opening_annotations(page: PdfPageObservation) -> list[tuple[PdfTextObservation, str, str | None, float, float, float | None]]:
    result = []
    for observation in page.texts:
        text = _clean_text(observation.text)
        match = _DOOR_OR_WINDOW_PREFIX_RE.match(text)
        if not match:
            continue
        kind = match.group(1).lower()
        rest = match.group(2).strip(" :-")
        separator = _DIM_X_SEP_RE.search(rest)
        if not separator:
            continue
        left = rest[: separator.start()].strip()
        right = rest[separator.end() :].strip()
        width_match = _find_dimension(left)
        height_match = _find_dimension(right)
        if not width_match or not height_match or width_match[0] <= 0 or height_match[0] <= 0:
            continue
        mark = left[: width_match[1][0]].strip(" :-") or None
        sill_m: float | None = None
        if kind == "window":
            after_height = right[height_match[1][1] :]
            sill_index = after_height.upper().find("SILL")
            if sill_index >= 0:
                sill = _find_dimension(after_height[sill_index + 4 :])
                if sill:
                    sill_m = sill[0]
        result.append((observation, kind, mark, width_match[0], height_match[0], sill_m))
    return result


def _make_openings(
    page: PdfPageObservation,
    transform: _Transform2D,
    level: Level,
    wall_contexts: tuple[_WallContext, ...],
    source_id: str,
    options: ImportOptions,
    ambiguities: list[dict[str, object]],
    used_identity: set[str],
) -> tuple[Opening, ...]:
    result: list[Opening] = []
    for observation, kind, mark, width_m, height_m, sill_m in _opening_annotations(page):
        if kind == "window" and sill_m is None:
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "window_vertical_position_unresolved",
                    "detail": f"window annotation {observation.text!r} has no supported sill height; opening was not promoted",
                }
            )
            continue
        source_center = transform.apply(observation.center_pt)
        nearest: tuple[float, tuple[float, float], _WallContext] | None = None
        for context in wall_contexts:
            points = context.wall.centerline.points
            distance, projection, _ = min(
                (_distance_to_segment(source_center, a, b) for a,b in zip(points,points[1:])),
                key=lambda item: item[0],
            )
            candidate = (distance, projection, context)
            if nearest is None or (candidate[0], context.wall.id) < (nearest[0], nearest[2].wall.id):
                nearest = candidate
        if nearest is None or nearest[0] > options.max_opening_host_distance_m:
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "opening_host_unresolved",
                    "detail": f"opening annotation {observation.text!r} could not be associated with a wall",
                }
            )
            continue
        _, projection, context = nearest
        wall = context.wall
        if len(wall.centerline.points) > 2:
            ambiguities.append({
                "page": page.page_number,
                "code": "curved_wall_opening_host_unresolved",
                "detail": "a curved host needs supported opening orientation and extent; no chord-based opening was invented",
                "source_element_ids": [observation.element_id],
            })
            continue
        wall_start, wall_end = wall.centerline.points[0], wall.centerline.points[-1]
        wall_length = math.hypot(wall_end.x - wall_start.x, wall_end.y - wall_start.y)
        if width_m > wall_length + 1e-6:
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "opening_larger_than_host",
                    "detail": f"opening annotation {observation.text!r} is wider than its resolved host wall",
                }
            )
            continue

        if mark:
            identity_anchor = f"mark:{_anchor(mark)}"
        elif context.room_anchor and context.source_side:
            identity_anchor = f"room:{context.room_anchor}|side:{context.source_side}|kind:{kind}"
        else:
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "opening_identity_unresolved",
                    "detail": f"unmarked opening annotation {observation.text!r} lacks a stable semantic host anchor",
                }
            )
            continue
        identity = f"{source_id}|level:{level.id}|opening:{kind}|{identity_anchor}"
        if identity in used_identity:
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "opening_identity_collision",
                    "detail": f"more than one opening resolves to stable anchor {identity_anchor!r}; add unique opening marks",
                }
            )
            continue
        used_identity.add(identity)

        theta = math.atan2(wall_end.y - wall_start.y, wall_end.x - wall_start.x)
        rotation = Quaternion(z=math.sin(theta / 2.0), w=math.cos(theta / 2.0))
        bottom_m = 0.0 if kind == "door" else float(sill_m)
        confidence = min(wall.confidence, 0.9 if mark else 0.78)
        result.append(
            Opening(
                id=stable_id("opening", identity),
                name=mark or kind.title(),
                host_id=wall.id,
                opening_type=kind,
                pose=Pose(
                    position=Point3(
                        x=projection[0],
                        y=projection[1],
                        z=level.elevation_m + bottom_m + height_m / 2.0,
                    ),
                    rotation=rotation,
                ),
                size=Size3(x=width_m, y=wall.thickness_m, z=height_m),
                confidence=confidence,
                provenance=_provenance(
                    source_id,
                    page.page_number,
                    method="opening dimensions parsed from annotation and projected to nearest resolved wall",
                    confidence=confidence,
                    source_element_id=observation.element_id,
                    attributes={"source_text": observation.text},
                ),
                attributes={"pdf_architecture": {"mark": mark, "host_distance_m": nearest[0]}},
            )
        )
    return tuple(result)


_REGION_SEPARATION_M = 3.0
_REGION_MIN_SPAN_M = 4.0
_REGION_MIN_WALL_LENGTH_M = 12.0
_REGION_MIN_WALL_LAYER_SEGMENTS = 8
_REGION_MIN_WALL_FACE_SEGMENTS = 3


@dataclass(slots=True)
class _DrawingRegionState:
    """One separately drawn plan on a sheet and what has been resolved for it."""

    region_id: str
    page_number: int
    index: int
    scope: str
    page: PdfPageObservation
    bbox_pt: tuple[float, float, float, float] | None
    scope_bbox_pt: tuple[float, float, float, float] | None
    evidence_kind: str
    evidence_count: int
    signature: frozenset[tuple[int, int, int, int]] = frozenset()
    sheet_texts: tuple[PdfTextObservation, ...] = ()
    reason_codes: set[str] = field(default_factory=set)
    repeated_with: set[str] = field(default_factory=set)
    scale_hint: ScaleOverride | None = None
    level_hint: LevelOverride | None = None
    registration_hint: RegistrationHint | None = None
    level_anchor: str | None = None
    level_name_source_ids: tuple[str, ...] = ()
    scale: _Scale | None = None
    transform: _Transform2D | None = None
    frame_basis: str | None = None
    frame_roots: frozenset[str] | None = None
    frame_registration: dict[str, object] | None = None
    frame_registration_attempt: dict[str, object] | None = None
    adjacent_grid_registration_attempt: dict[str, object] | None = None
    status: str = "unresolved"
    entity_counts: dict[str, int] = field(default_factory=dict)
    repeated_wall_count: int = 0


@dataclass(slots=True)
class _SheetRegions:
    multiple: bool
    regions: list[_DrawingRegionState]
    detection: dict[str, object]


def _region_detection_scale(page: PdfPageObservation, options: ImportOptions) -> float | None:
    """Sheet scale used only to size region separation and wall-thickness gates."""

    overrides = [
        item for item in options.scale_overrides
        if item.page_number == page.page_number and item.region_point_pt is None
    ]
    if len(overrides) == 1:
        return overrides[0].meters_per_point
    values = [value for value, _, _ in _scale_candidates(page)]
    if values and all(abs(value - values[0]) / values[0] <= 1e-6 for value in values):
        return values[0]
    return None


def _is_sheet_border_segment(
    page: PdfPageObservation,
    start: tuple[float, float],
    end: tuple[float, float],
) -> bool:
    """A long segment running along a media edge is sheet framing, not a building."""

    (ax, ay), (bx, by) = start, end
    if abs(ay - by) <= 1.0 and abs(ax - bx) >= 0.5 * page.width_pt:
        y = (ay + by) / 2.0
        return y <= 0.10 * page.height_pt or y >= 0.90 * page.height_pt
    if abs(ax - bx) <= 1.0 and abs(ay - by) >= 0.5 * page.height_pt:
        x = (ax + bx) / 2.0
        return x <= 0.10 * page.width_pt or x >= 0.90 * page.width_pt
    return False


def _nested_rect_wall_evidence(
    page: PdfPageObservation,
    meters_per_point: float,
    options: ImportOptions,
    excluded_boxes: Sequence[tuple[float, float, float, float]] = (),
) -> list[RegionEvidence]:
    """Outer edges of rectangle pairs whose four insets are wall-thickness gaps."""

    minimum = options.min_wall_thickness_m / meters_per_point - 1e-9
    maximum = options.max_wall_thickness_m / meters_per_point + 1e-9
    title_centers = tuple(
        text.center_pt for text in page.texts
        if _STRONG_TITLE_BLOCK_RE.search(_clean_text(text.text))
    )
    rects = sorted(
        (rect for rect in page.rects
         if not _is_sheet_frame_enclosure(page, rect.bbox_pt)
         and not any(_inside(rect.bbox_pt, center) for center in title_centers)
         and not any(
             _inside(box, (rect.bbox_pt[0], rect.bbox_pt[1]))
             and _inside(box, (rect.bbox_pt[2], rect.bbox_pt[3]))
             for box in excluded_boxes
         )),
        key=lambda rect: (rect.bbox_pt, rect.element_id),
    )
    starts = [rect.bbox_pt[0] for rect in rects]
    result: list[RegionEvidence] = []
    for outer in rects:
        x0, y0, x1, y1 = outer.bbox_pt
        low = bisect.bisect_left(starts, x0 + minimum)
        high = bisect.bisect_right(starts, x0 + maximum)
        for inner in rects[low:high]:
            ix0, iy0, ix1, iy1 = inner.bbox_pt
            insets = (ix0 - x0, iy0 - y0, x1 - ix1, y1 - iy1)
            if not all(minimum <= inset <= maximum for inset in insets):
                continue
            ids = tuple(sorted((outer.element_id, inner.element_id)))
            corners = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
            result.extend(
                RegionEvidence(corners[index], corners[(index + 1) % 4], ids)
                for index in range(4)
            )
    return result


#: A printed wall-layer stroke shorter than about a quarter inch of paper is a
#: dimension or extension tick at every plan scale; no wall face that could
#: locate a drawing region is drawn that small.
_TICK_STROKE_FLOOR_PT = 18.0


def _wall_layer_linework_without_annotations(
    lines: Iterable[PdfLineObservation],
) -> list[PdfLineObservation]:
    """Unfilled wall-layer strokes that may locate a drawing on a construction sheet.

    Dimension ticks never reach a quarter inch of paper, and a wall-pattern
    stroke belonging to a parallel constant-pitch family tiles a surface
    instead of facing a wall (the same doctrine as the recognition path's
    hatch families). Neither may count toward the wall-layer evidence mode,
    or annotation strokes on a wall-pattern layer can outnumber the sheet's
    real linework, flip the evidence mode, and evict its filled-wall strips.
    """

    kept = [
        line for line in lines
        if math.dist(line.start_pt, line.end_pt) >= _TICK_STROKE_FLOOR_PT
    ]
    pattern = [
        line for line in kept
        if any(_is_wall_pattern_layer(layer) for layer in line.source_layers)
    ]
    if len(pattern) >= 3:
        runs = [
            _WallFaceRun(
                line.start_pt,
                line.end_pt,
                (line.element_id,),
                (line.primitive_family,),
                line.dashed,
                line.filled,
            )
            for line in pattern
        ]
        member_ids = {
            runs[index].source_element_ids[0]
            for index in _hatch_family_members(runs, [_line_record(run) for run in runs])
        }
        if member_ids:
            kept = [line for line in kept if line.element_id not in member_ids]
    return kept


def _drawing_region_evidence(
    page: PdfPageObservation,
    meters_per_point: float | None,
    options: ImportOptions,
    excluded_line_ids: set[str],
    *,
    use_wall_layers: bool = True,
    excluded_boxes: Sequence[tuple[float, float, float, float]] = (),
) -> tuple[str, tuple[RegionEvidence, ...]]:
    """Wall evidence that says where building drawings sit on a sheet."""

    recovered_construction = _construction_title_and_sheet_mark(page)
    # Wall-layer rectangles count as wall evidence here too, for the same
    # reason as the wall-loop path; sheet frames are not a drawing location.
    wall_rect_segments = _rect_edge_segments(
        (
            rect
            for rect in _wall_layer_rects(page)
            if (not rect.filled or not recovered_construction)
            and not _is_sheet_frame_enclosure(page, rect.bbox_pt)
        ),
        page.page_number,
    )
    wall_layer_lines = (
        line for line in page.lines
        if any(_is_wall_source_layer(layer) for layer in line.source_layers)
        and (not line.filled or not recovered_construction)
        and line.element_id not in excluded_line_ids
        and not _is_sheet_border_segment(page, line.start_pt, line.end_pt)
    )
    if recovered_construction:
        # A construction sheet's real wall evidence is its validated filled
        # poché or paired faces; unfilled annotation strokes on wall layers
        # must not outnumber that linework and claim the layer mode. Rectangle
        # outlines are the same strokes to a reader, so they ride the same
        # rule; a room-sized wall rectangle keeps its long edges.
        wall_layer_lines = _wall_layer_linework_without_annotations(wall_layer_lines)
        wall_rect_segments = _wall_layer_linework_without_annotations(wall_rect_segments)
    wall_lines = (*wall_layer_lines, *wall_rect_segments)
    if use_wall_layers and len(wall_lines) >= _REGION_MIN_WALL_LAYER_SEGMENTS:
        return "visible_wall_layer", tuple(
            RegionEvidence(line.start_pt, line.end_pt, (line.element_id,))
            for line in wall_lines
        )
    if meters_per_point is None:
        return "unavailable_without_sheet_scale", ()
    evidence = _nested_rect_wall_evidence(page, meters_per_point, options, excluded_boxes=excluded_boxes)
    if page.lines:
        provisional = _Transform2D(
            meters_per_point=meters_per_point,
            rotation_radians=0.0,
            tx_m=0.0,
            ty_m=0.0,
            method="scale-only drawing-region detection",
            confidence=1.0,
        )
        pairs = _geometric_wall_face_pairs(
            page,
            provisional,
            options,
            excluded_element_ids=set(excluded_line_ids),
        )
        # Chords of drawn circles (grid bubbles, keynote tags) can pair up like
        # wall faces; a pair built only from curve segments does not locate a wall.
        evidence.extend(
            RegionEvidence(pair.start_pt, pair.end_pt, pair.source_element_ids)
            for pair in pairs
            if not _is_sheet_border_segment(page, pair.start_pt, pair.end_pt)
            and set(pair.primitive_families) != {"curve"}
        )
    # The canonical wall recognizer already validates filled poché strips by
    # shape, scale-derived thickness, elongation, and simple-polygon gates.
    # Reuse accepted centerlines as drawing-region and registration evidence.
    # Face pairing also emits centerlines, so suppress duplicates where both
    # recognizers found the same strip. Raw filled edges, hatch fields, and symbols are
    # never promoted merely because they sit on a wall-pattern layer.
    # Preserve the existing evidence path where it already spans a drawing.
    # Filled recognition is needed when ordinary face pairing only finds a
    # small incidental patch, as on flattened construction sheets.
    if evidence:
        span_x = max(item.bbox_pt[2] for item in evidence) - min(item.bbox_pt[0] for item in evidence)
        span_y = max(item.bbox_pt[3] for item in evidence) - min(item.bbox_pt[1] for item in evidence)
    else:
        span_x = span_y = 0.0
    sparse = (len(evidence) < _REGION_MIN_WALL_LAYER_SEGMENTS
              or span_x < 0.15 * page.width_pt
              or span_y < 0.15 * page.height_pt)
    if sparse and any(line.filled for line in page.lines):
        provisional = _Transform2D(
            meters_per_point=meters_per_point, rotation_radians=0.0,
            tx_m=0.0, ty_m=0.0, method="scale-only filled-wall evidence",
            confidence=1.0,
        )
        eligible = tuple(
            line for line in page.lines if line.element_id not in excluded_line_ids
            and not _is_sheet_border_segment(page, line.start_pt, line.end_pt)
        )
        legs, _, _, _ = _poche_strip_polygons(
            eligible, provisional, options, page.page_number,
            require_known_paint=True,
        )
        def segment_key(item: RegionEvidence) -> tuple[tuple[float, float], tuple[float, float]]:
            return tuple(sorted((tuple(round(v, 4) for v in item.start_pt),
                                 tuple(round(v, 4) for v in item.end_pt))))

        known = {segment_key(item) for item in evidence}
        for leg in legs:
            item = RegionEvidence(leg.start_pt, leg.end_pt, leg.element_ids)
            key = segment_key(item)
            if key not in known:
                evidence.append(item)
                known.add(key)
    curved_pairs, _ = _curved_wall_pairs(page, meters_per_point, options)
    for pair in curved_pairs:
        sources = tuple(sorted(curve.element_id for curve in pair.boundaries))
        evidence.extend(RegionEvidence(a,b,sources) for a,b in zip(pair.points_pt,pair.points_pt[1:]))
    return "paired_wall_faces", tuple(evidence)


def _assign_region_hints(
    page_number: int,
    regions: list[_DrawingRegionState],
    hints: Iterable[ScaleOverride | LevelOverride | RegistrationHint],
    *,
    kind: str,
    code_prefix: str,
    page_scope_applies_to_every_region: bool,
    ambiguities: list[dict[str, object]],
) -> dict[int, ScaleOverride | LevelOverride | RegistrationHint]:
    """Attach explicit caller hints to drawing regions, never by guessing.

    On a single-drawing sheet every hint for the page targets that drawing. On a
    multi-drawing sheet a hint selects its drawing with ``region_point_pt``; a
    page-scoped scale override applies to every drawing, while a page-scoped
    level or registration hint cannot say which drawing it means and is not used.
    """

    page_hints = [item for item in hints if item.page_number == page_number]
    if len(regions) == 1 and (
        regions[0].scope == "sheet"
        or all(hint.region_point_pt is None for hint in page_hints)
    ):
        if len(page_hints) > 1:
            raise ValueError(f"multiple {kind}s supplied for page {page_number}")
        return {regions[0].index: page_hints[0]} if page_hints else {}

    page_scoped = [item for item in page_hints if item.region_point_pt is None]
    if len(page_scoped) > 1:
        raise ValueError(f"multiple {kind}s supplied for page {page_number}")
    result: dict[int, ScaleOverride | LevelOverride | RegistrationHint] = {}
    for hint in page_hints:
        if hint.region_point_pt is None:
            continue
        containing = [
            region for region in regions
            if region.scope_bbox_pt is not None and _inside(region.scope_bbox_pt, hint.region_point_pt)
        ]
        if len(containing) != 1:
            ambiguities.append(
                {
                    "page": page_number,
                    "code": f"{code_prefix}_region_unresolved",
                    "detail": (
                        f"{kind} region_point_pt lies inside {len(containing)} drawing "
                        "regions; it was not applied"
                    ),
                    "region_point_pt": list(hint.region_point_pt),
                }
            )
            continue
        index = containing[0].index
        if index in result:
            raise ValueError(
                f"multiple {kind}s supplied for page {page_number} drawing region {index}"
            )
        result[index] = hint
    if page_scoped:
        if page_scope_applies_to_every_region:
            for region in regions:
                result.setdefault(region.index, page_scoped[0])
        else:
            ambiguities.append(
                {
                    "page": page_number,
                    "code": f"{code_prefix}_region_unresolved",
                    "detail": (
                        f"page-scoped {kind} on a sheet with {len(regions)} drawing regions "
                        "does not say which drawing it describes; set region_point_pt"
                    ),
                }
            )
    return result


def _split_sheet(
    page: PdfPageObservation,
    meters_per_point: float | None,
    options: ImportOptions,
    *,
    use_wall_layers: bool = True,
) -> tuple[str, tuple[RegionEvidence, ...], DrawingRegionSplit, float]:
    """Wall evidence and its split into separately drawn plans for one sheet."""

    title_boxes, title_line_ids = _title_block_exclusion(page)
    evidence_kind, evidence = _drawing_region_evidence(
        page, meters_per_point, options, title_line_ids,
        use_wall_layers=use_wall_layers, excluded_boxes=title_boxes,
    )
    if meters_per_point is not None:
        separation_pt = max(72.0, _REGION_SEPARATION_M / meters_per_point)
        margin_pt = min(separation_pt / 3.0, max(36.0, 1.5 / meters_per_point))
        min_span_pt = _REGION_MIN_SPAN_M / meters_per_point
        min_length_pt = _REGION_MIN_WALL_LENGTH_M / meters_per_point
    else:
        separation_pt, margin_pt, min_span_pt, min_length_pt = 144.0, 36.0, 144.0, 432.0
    split = split_drawing_regions(
        page,
        evidence,
        gap_pt=separation_pt,
        margin_pt=margin_pt,
        text_margin_pt=max(separation_pt, 144.0),
        min_span_pt=min_span_pt,
        min_total_length_pt=min_length_pt,
        min_evidence_count=(
            _REGION_MIN_WALL_LAYER_SEGMENTS
            if evidence_kind == "visible_wall_layer"
            else _REGION_MIN_WALL_FACE_SEGMENTS
        ),
        scope_single_region=_construction_title_and_sheet_mark(page),
        excluded_text_ids=frozenset(
            text.element_id for text in page.texts
            if any(_inside(box, text.center_pt) for box in title_boxes)
        ),
    )
    # Construction sheets can carry wall-like details above the floor plan.
    # A drawing title directly below a region identifies the plan area without
    # promoting those disconnected details as additional unnamed floors.
    if split.regions:
        titles = [
            item for item in page.texts
            if _CONSTRUCTION_OR_PRICING_PLANS_RE.search(_clean_text(item.text).upper())
            and item.center_pt[1] <= 0.25 * page.height_pt
        ]
        titled_regions = []
        for region in split.regions:
            associated = [
                item for item in titles
                if region.bbox_pt[0] - 0.05 * page.width_pt <= item.center_pt[0] <= region.bbox_pt[2] + 0.05 * page.width_pt
                and 0 <= region.bbox_pt[1] - item.center_pt[1] <= 0.5 * (region.bbox_pt[3] - region.bbox_pt[1])
            ]
            if associated:
                scoped_texts = {
                    item.element_id: item for item in (*region.page.texts, *associated)
                }
                titled_regions.append(replace(
                    region,
                    page=replace(region.page, texts=tuple(
                        scoped_texts[key] for key in sorted(scoped_texts)
                    )),
                ))
        if titled_regions:
            split = replace(
                split, regions=tuple(titled_regions),
                qualifying_cluster_count=len(titled_regions),
            )
    return evidence_kind, evidence, split, separation_pt


def _printed_detection_scales(page: PdfPageObservation) -> list[float]:
    """Distinct printed sheet scales in first-appearance order."""

    result: list[float] = []
    for value, _, _ in _scale_candidates(page):
        if not any(abs(value - existing) / existing <= 1e-6 for existing in result):
            result.append(value)
    return result


def _split_sheet_at_detection_scale(
    page: PdfPageObservation,
    options: ImportOptions,
    *,
    meters_per_point: float | None = None,
    use_wall_layers: bool = True,
) -> tuple[str, tuple[RegionEvidence, ...], DrawingRegionSplit, float, float | None]:
    """Split a sheet, choosing a detection scale when printed scales disagree.

    Region detection only sizes the separation and wall-thickness gates; every
    drawing region rebinds its own printed scale afterwards. A sheet whose
    regions print different scales has no single unambiguous scale, so each
    distinct printed scale is tried as the detection scale and the attempt that
    reveals the most separately drawn plans wins, preferring the attempt whose
    regions' own scale texts agree with the detection scale used, then the
    earliest printed scale. One unambiguous scale, an explicit detection scale,
    and the no-scale fallback all keep the previous behavior unchanged.
    """

    detection = (
        meters_per_point
        if meters_per_point is not None
        else _region_detection_scale(page, options)
    )
    if detection is not None:
        evidence_kind, evidence, split, separation_pt = _split_sheet(
            page, detection, options, use_wall_layers=use_wall_layers,
        )
        return evidence_kind, evidence, split, separation_pt, detection

    best: tuple[tuple[int, int], tuple[str, tuple[RegionEvidence, ...], DrawingRegionSplit, float], float] | None = None
    for candidate in _printed_detection_scales(page):
        attempt = _split_sheet(page, candidate, options, use_wall_layers=use_wall_layers)
        if not attempt[2].regions:
            continue
        consistent = sum(
            1
            for region in attempt[2].regions
            if any(
                abs(value - candidate) / candidate <= 1e-6
                for value, _, _ in _scale_candidates(region.page)
            )
        )
        key = (len(attempt[2].regions), consistent)
        if best is None or key > best[0]:
            best = (key, attempt, candidate)
    if best is not None:
        evidence_kind, evidence, split, separation_pt = best[1]
        return evidence_kind, evidence, split, separation_pt, best[2]
    evidence_kind, evidence, split, separation_pt = _split_sheet(
        page, None, options, use_wall_layers=use_wall_layers,
    )
    return evidence_kind, evidence, split, separation_pt, None


@dataclass(frozen=True, slots=True)
class SheetWallEvidence:
    """Read-only wall evidence of one sheet, grouped by separately drawn plan.

    Registration consumers (#104) match electrical sheets against this source
    evidence. Coordinates are displayed sheet points, bottom-left origin.
    """

    page_number: int
    meters_per_point: float | None
    evidence_kind: str
    drawings: tuple[tuple[tuple[float, float, float, float], tuple[RegionEvidence, ...]], ...]
    # Parallel to ``drawings``: the extents each drawing owns on the sheet
    # (its wall extents plus the #103 annotation margin on a split sheet), and
    # the level names printed with it (text uniquely nearest to it on a split
    # sheet, the whole sheet's otherwise).
    drawing_scopes: tuple[tuple[float, float, float, float], ...] = ()
    drawing_level_names: tuple[tuple[str, ...], ...] = ()


def drawing_level_names(page: PdfPageObservation) -> tuple[str, ...]:
    """Distinct level names printed as level or drawing-title text on a sheet."""

    return tuple(sorted({_anchor(name): name for name, _ in _level_name_candidates(page)}.values()))


def printed_sheet_scale(page: PdfPageObservation) -> tuple[float, str, str] | None:
    """The sheet's printed scale as (metres per point, text, element id), if unambiguous."""

    candidates, invalid = _scale_scan(page)
    if invalid or not candidates or _explicit_not_to_scale(page):
        return None
    first = candidates[0][0]
    if any(abs(value - first) / first > 1e-6 for value, _, _ in candidates[1:]):
        return None
    return candidates[0]


def sheet_wall_evidence(
    page: PdfPageObservation,
    *,
    meters_per_point: float | None = None,
    options: ImportOptions | None = None,
    use_wall_layers: bool = True,
) -> SheetWallEvidence:
    """Group a sheet's wall evidence by drawing, using the #103 region rules.

    ``use_wall_layers=False`` ignores CAD layer names and uses paired wall faces,
    so a layered sheet can be compared with a flattened one on equal terms.
    """

    page = wall_geometry_page(page, expand_native_fills=_construction_title_and_sheet_mark(page))

    options = options or ImportOptions()
    evidence_kind, evidence, split, _, meters_per_point = _split_sheet_at_detection_scale(
        page,
        options,
        meters_per_point=meters_per_point,
        use_wall_layers=use_wall_layers,
    )
    drawings: tuple[tuple[tuple[float, float, float, float], tuple[RegionEvidence, ...]], ...]
    if split.regions:
        drawings = tuple((region.bbox_pt, region.evidence) for region in split.regions)
        return SheetWallEvidence(
            page_number=page.page_number,
            meters_per_point=meters_per_point,
            evidence_kind=evidence_kind,
            drawings=drawings,
            drawing_scopes=tuple(region.scope_bbox_pt for region in split.regions),
            drawing_level_names=tuple(drawing_level_names(region.page) for region in split.regions),
        )
    if split.single_region_bbox_pt is not None:
        drawings = ((split.single_region_bbox_pt, split.single_region_evidence),)
    elif evidence:
        drawings = ((
            (
                min(item.bbox_pt[0] for item in evidence),
                min(item.bbox_pt[1] for item in evidence),
                max(item.bbox_pt[2] for item in evidence),
                max(item.bbox_pt[3] for item in evidence),
            ),
            evidence,
        ),)
    else:
        drawings = ()
    return SheetWallEvidence(
        page_number=page.page_number,
        meters_per_point=meters_per_point,
        evidence_kind=evidence_kind,
        drawings=drawings,
        drawing_scopes=tuple(bbox for bbox, _ in drawings),
        drawing_level_names=tuple(drawing_level_names(page) for _ in drawings),
    )


def region_wall_evidence(
    page: PdfPageObservation,
    bbox_pt: tuple[float, float, float, float],
    meters_per_point: float,
    *,
    options: ImportOptions | None = None,
    use_wall_layers: bool = True,
) -> tuple[str, tuple[RegionEvidence, ...]]:
    """Wall evidence lying inside one resolved drawing region's source extents."""

    page = wall_geometry_page(page, expand_native_fills=_construction_title_and_sheet_mark(page))

    options = options or ImportOptions()
    title_boxes, title_line_ids = _title_block_exclusion(page)
    kind, evidence = _drawing_region_evidence(
        page, meters_per_point, options, title_line_ids,
        use_wall_layers=use_wall_layers, excluded_boxes=title_boxes,
    )
    x0, y0, x1, y1 = bbox_pt[0] - 1.0, bbox_pt[1] - 1.0, bbox_pt[2] + 1.0, bbox_pt[3] + 1.0
    return kind, tuple(
        item for item in evidence
        if all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in (item.start_pt, item.end_pt))
    )


def _sheet_drawing_regions(
    source_id: str,
    page: PdfPageObservation,
    options: ImportOptions,
    ambiguities: list[dict[str, object]],
) -> _SheetRegions:
    """Find the separately drawn plans on one architectural sheet."""

    evidence_kind, evidence, split, separation_pt, meters_per_point = (
        _split_sheet_at_detection_scale(page, options)
    )
    detection: dict[str, object] = {
        "evidence_kind": evidence_kind,
        "evidence_segment_count": len(evidence),
        "evidence_cluster_count": split.cluster_count,
        "drawing_cluster_count": split.qualifying_cluster_count,
        "separation_pt": round(separation_pt, 6),
        "detection_meters_per_point": meters_per_point,
    }

    if not split.regions:
        regions = [
            _DrawingRegionState(
                region_id=stable_id("drawing-region", f"{source_id}|page:{page.page_number}|sheet"),
                page_number=page.page_number,
                index=1,
                scope="sheet",
                page=page,
                bbox_pt=split.single_region_bbox_pt,
                scope_bbox_pt=None,
                evidence_kind=evidence_kind,
                evidence_count=len(evidence),
            )
        ]
    else:
        regions = [
            _DrawingRegionState(
                region_id=stable_id(
                    "drawing-region",
                    f"{source_id}|page:{page.page_number}|bbox:"
                    + ",".join(f"{value:.0f}" for value in item.bbox_pt),
                ),
                page_number=page.page_number,
                index=item.index,
                scope="region",
                page=item.page,
                bbox_pt=item.bbox_pt,
                scope_bbox_pt=item.scope_bbox_pt,
                evidence_kind=evidence_kind,
                evidence_count=item.evidence_count,
                signature=item.signature,
                sheet_texts=split.sheet_texts,
            )
            for item in split.regions
        ]
        if split.overlapping:
            for region in regions:
                region.reason_codes.add("drawing_regions_overlap")
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "drawing_regions_overlap",
                    "detail": (
                        "separated wall drawings have overlapping extents, so source "
                        "annotations cannot be scoped to one drawing"
                    ),
                    "drawing_region_ids": [region.region_id for region in regions],
                }
            )
        for position, first in enumerate(regions):
            for second in regions[position + 1:]:
                if signatures_repeat(first.signature, second.signature):
                    first.repeated_with.add(second.region_id)
                    second.repeated_with.add(first.region_id)

    for hints, kind, prefix, applies, attribute in (
        (options.scale_overrides, "scale override", "scale_override", True, "scale_hint"),
        (options.level_overrides, "level override", "level_override", False, "level_hint"),
        (options.registrations, "registration hint", "registration_hint", False, "registration_hint"),
    ):
        assigned = _assign_region_hints(
            page.page_number,
            regions,
            hints,
            kind=kind,
            code_prefix=prefix,
            page_scope_applies_to_every_region=applies,
            ambiguities=ambiguities,
        )
        for region in regions:
            setattr(region, attribute, assigned.get(region.index))
    return _SheetRegions(multiple=len(split.regions) > 1, regions=regions, detection=detection)


def _reason_codes_since(
    ambiguities: list[dict[str, object]],
    start: int,
) -> set[str]:
    return {str(item["code"]) for item in ambiguities[start:] if "code" in item}


def _tag_region_ambiguities(
    ambiguities: list[dict[str, object]],
    start: int,
    region: _DrawingRegionState,
) -> None:
    if region.scope == "region":
        for item in ambiguities[start:]:
            item.setdefault("drawing_region_id", region.region_id)


def _block_regions_sharing_a_level(
    sheet: _SheetRegions,
    ambiguities: list[dict[str, object]],
) -> None:
    """Two drawings on one sheet may not be promoted onto the same level."""

    if not sheet.multiple:
        return
    by_anchor: dict[str, list[_DrawingRegionState]] = {}
    for region in sheet.regions:
        if region.reason_codes:
            continue
        name, _, _ = _level_name_evidence(region.page, region.level_hint)
        if name is not None:
            by_anchor.setdefault(_anchor(name), []).append(region)
    for anchor, members in sorted(by_anchor.items()):
        if len(members) < 2:
            continue
        for region in members:
            region.reason_codes.add("drawing_regions_share_level")
            if region.repeated_with:
                region.reason_codes.add("drawing_region_geometry_repeated")
            ambiguities.append(
                {
                    "page": region.page_number,
                    "code": "drawing_regions_share_level",
                    "detail": (
                        f"drawing region {region.index} names level {anchor!r}, as does "
                        "another drawing on the same sheet; neither is promoted into a "
                        "shared level and frame"
                    ),
                    "drawing_region_id": region.region_id,
                    "level_anchor": anchor,
                    "competing_region_ids": sorted(
                        other.region_id for other in members if other is not region
                    ),
                    "repeated_geometry_region_ids": sorted(region.repeated_with),
                }
            )


def _region_record(
    region: _DrawingRegionState,
    *,
    frame_id: str,
    levels_by_anchor: dict[str, Level],
    level_info_by_anchor: dict[str, _LevelInfo],
) -> dict[str, object]:
    level_record: dict[str, object] | None = None
    level_confidence: float | None = None
    if region.level_anchor is not None and region.level_anchor in levels_by_anchor:
        level = levels_by_anchor[region.level_anchor]
        info = level_info_by_anchor[region.level_anchor]
        level_confidence = level.confidence
        level_record = {
            "level_id": level.id,
            "name": level.name,
            "elevation_m": level.elevation_m,
            "elevation_method": info.elevation.method,
            "elevation_source_element_id": info.elevation.source_element_id,
            "name_source_element_ids": list(region.level_name_source_ids),
            "name_method": (
                region.level_hint.note
                if region.level_hint is not None and region.level_hint.name
                else "parsed drawing level name" if region.level_name_source_ids
                else "no level name printed; unlabeled level"
            ),
            "confidence": level.confidence,
        }
    scale_record: dict[str, object] | None = None
    if region.scale is not None:
        scale_record = {
            "meters_per_point": region.scale.meters_per_point,
            "method": region.scale.method,
            "source_text": region.scale.source_text,
            "source_element_id": region.scale.source_element_id,
            "confidence": region.scale.confidence,
        }
    frame_record: dict[str, object] | None = None
    if region.status == "resolved" and region.transform is not None:
        frame_record = {
            "frame_id": frame_id,
            "basis": region.frame_basis,
            "evidence_roots": (
                sorted(region.frame_roots) if region.frame_roots is not None else None
            ),
            "method": region.transform.method,
            "confidence": region.transform.confidence,
            "meters_per_point": region.transform.meters_per_point,
            "rotation_radians": region.transform.rotation_radians,
            "translation_m": [region.transform.tx_m, region.transform.ty_m],
        }
        if region.frame_registration is not None:
            frame_record["registered_to_region"] = dict(region.frame_registration)
    confidences = [
        value for value in (
            level_confidence,
            region.scale.confidence if region.scale else None,
            region.transform.confidence if frame_record else None,
        )
        if value is not None
    ]
    record: dict[str, object] = {
        "region_id": region.region_id,
        "page": region.page_number,
        "index": region.index,
        "scope": region.scope,
        "source_bbox_pt": list(region.bbox_pt) if region.bbox_pt is not None else None,
        "evidence": {
            "kind": region.evidence_kind,
            "segment_count": region.evidence_count,
        },
        "status": region.status,
        "reason_codes": sorted(region.reason_codes),
        "level": level_record,
        "scale": scale_record,
        "frame": frame_record,
        "confidence": min(confidences) if region.status == "resolved" and confidences else None,
        "entity_counts": dict(sorted(region.entity_counts.items())),
        "repeated_geometry_region_ids": sorted(region.repeated_with),
    }
    if region.repeated_wall_count:
        record["repeated_wall_count"] = region.repeated_wall_count
    if region.frame_registration_attempt is not None:
        record["shared_wall_registration"] = dict(region.frame_registration_attempt)
    if region.adjacent_grid_registration_attempt is not None:
        record["adjacent_grid_registration"] = dict(region.adjacent_grid_registration_attempt)
    return record


def _assumed_level_height_provenance(
    source_id: str,
    measurement: _Measurement,
) -> Provenance:
    """Record that one entity's height is the importer's assumed level default.

    A plan that prints no level or ceiling height still yields walls: the
    importer assigns a low-confidence default so geometrically paired wall
    faces can materialize. That value is not sheet evidence, and the unscoped
    ``observed`` record these entities already carry says nothing about it, so
    this second record states the assumption where the contract says it
    belongs -- in ``derivation``, scoped to the single claim it covers. A
    consumer deriving a wall face area from the drawn centerline and drawn
    thickness is entitled to call that observed; one that extends the wall
    through this height is not. Mirrors the RoomPlan importer's
    ``_assumed_dimension_provenance``.
    """

    return Provenance(
        source_kind="architectural_pdf",
        derivation=DERIVATION_INFERRED,
        source_id=source_id,
        page=measurement.page_number,
        method=(
            "assumed default level height: caller supplied ImportOptions.default_wall_height_m; "
            "this fallback is not a height observed on the plan"
            if measurement.caller_default else
            "assumed default level height: no level or ceiling height was "
            "printed on the plan; the importer's low-confidence default was "
            "assigned so wall geometry could materialize"
        ),
        confidence=measurement.confidence,
        scope_paths=("height_m",),
        attributes={
            "assumed_value_m": measurement.value_m,
            "field": "height_m",
        },
    )


def _user_level_height_provenance(source_id: str, measurement: _Measurement) -> Provenance:
    """An explicit height override is caller evidence, never a sheet measurement."""
    return Provenance(
        source_kind="user_override",
        derivation=DERIVATION_USER,
        source_id=source_id,
        page=measurement.page_number,
        method=measurement.method,
        confidence=measurement.confidence,
        scope_paths=("height_m",),
        attributes={"supplied_value_m": measurement.value_m, "field": "height_m"},
    )


def _level_measurement_provenance(
    source_id: str,
    measurement: _Measurement,
    *,
    field: str,
) -> tuple[Provenance, ...]:
    attributes: dict[str, object] = {"field": field}
    if measurement.source_text is not None:
        attributes["source_text"] = measurement.source_text
    if field == "height_m":
        attributes["scope"] = "level"
    records = _provenance(
        source_id,
        measurement.page_number,
        method=measurement.method,
        confidence=measurement.confidence,
        source_element_id=measurement.source_element_id,
        attributes=attributes,
    )
    if measurement.source_evidence:
        records = tuple(replace(record, scope_paths=(field,)) for record in records)
        for page, element_id, text in measurement.source_evidence:
            if (
                page == measurement.page_number
                and element_id == measurement.source_element_id
            ):
                continue
            records += tuple(
                replace(record, scope_paths=(field,))
                for record in _provenance(
                    source_id,
                    page,
                    method="component of bounded section floor datum evidence",
                    confidence=measurement.confidence,
                    source_element_id=element_id,
                    attributes={"field": field, "source_text": text},
                )
            )
    if field == "height_m" and measurement.assumed_default:
        records += (_assumed_level_height_provenance(source_id, measurement),)
    elif field == "height_m" and measurement.user_height_override:
        records += (_user_level_height_provenance(source_id, measurement),)
    return records


# A wall drawn again by another drawing region is the same wall when its
# centerline lies on an already-materialized wall of the same level: both
# endpoints correspond within the wall matcher's endpoint tolerance across the
# wall, and within the wall's thickness along it (a closed-loop wall ends at
# the loop vertex, a partial one at its faces' ends). Two real walls cannot
# overlap like that; a wall that only resembles an emitted one (another level,
# a parallel wall beside it, a longer or shifted collinear run) is distinct.
_REPEATED_WALL_TOLERANCE_M = DEFAULT_WALL_MATCH_OPTIONS.tolerance_m

# Geometry may be shared between two drawing regions only when their frames
# rest on the same evidence. The project origin and an explicit two-point
# registration establish the project frame; a region registered to targets
# rests on those targets' roots; a sheet_geometry_fallback frame rests on
# nothing but its own sheet, because the fallback places every sheet's largest
# wall loop at the same canonical spot, so two fallback regions coincide there
# by construction and their frames never share evidence.
_FRAME_ROOT_PROJECT = "project"


def _frame_roots(
    basis: str | None,
    region_id: str,
    target_roots: Iterable[frozenset[str]],
) -> frozenset[str]:
    """Evidence identities behind a region's frame, for repeat gating.

    A region registered to several agreeing targets rests on all of their
    roots; when none of the targets carries a root the region can claim only
    itself. Every other basis either claims the project frame or, for the
    sheet-geometry fallback, only the region itself.
    """

    if basis in ("project_origin", "explicit_registration"):
        return frozenset((_FRAME_ROOT_PROJECT,))
    if basis == "registered_to_region":
        roots: frozenset[str] = frozenset()
        for item in target_roots:
            roots |= item
        if roots:
            return roots
    return frozenset((f"region:{region_id}",))


def _frames_share_evidence(first: frozenset[str], second: frozenset[str]) -> bool:
    """Whether two frames rest on common evidence, so their geometry may merge.

    The single gate for every cross-region merge (repeated walls and repeated
    wall-loop footprints). Without it, no two regions share evidence and the
    importer behaves as it did before shared-wall registration existed.
    """

    return bool(first & second)


def _wall_repeats(
    candidate: Wall,
    emitted: Wall,
    tolerance_m: float,
    along_limit_m: float,
) -> float | None:
    """Largest endpoint gap when ``candidate`` repeats ``emitted``, else ``None``."""

    if candidate.level_id != emitted.level_id:
        return None
    if len(candidate.centerline.points) > 2 or len(emitted.centerline.points) > 2:
        a, b = candidate.centerline.points, emitted.centerline.points
        if len(a) != len(b):
            return None
        gap = min(max(math.dist((p.x,p.y,p.z),(q.x,q.y,q.z)) for p,q in zip(a,order))
                  for order in (b,tuple(reversed(b))))
        return gap if gap <= tolerance_m else None
    a0, a1 = emitted.centerline.points[0], emitted.centerline.points[-1]
    b0, b1 = candidate.centerline.points[0], candidate.centerline.points[-1]
    length = math.hypot(a1.x - a0.x, a1.y - a0.y)
    if length <= 1e-9:
        return None
    ux, uy = (a1.x - a0.x) / length, (a1.y - a0.y) / length
    along_tolerance = min(
        max(tolerance_m, emitted.thickness_m, candidate.thickness_m), along_limit_m,
    )
    best: float | None = None
    for first, second in ((b0, b1), (b1, b0)):
        worst = 0.0
        for a, b in ((a0, first), (a1, second)):
            dx, dy = b.x - a.x, b.y - a.y
            across = abs(dx * uy - dy * ux)
            along = abs(dx * ux + dy * uy)
            if across > tolerance_m or along > along_tolerance:
                break
            worst = max(worst, math.hypot(dx, dy))
        else:
            if best is None or worst < best:
                best = worst
    return best


def _footprints_coincide(first: Space, second: Space, tolerance_m: float) -> bool:
    """Whether two footprints have the same vertices within ``tolerance_m``."""

    a = first.footprint.points
    b = second.footprint.points
    if len(a) != len(b):
        return False
    # Vertices within the tolerance imply bounding boxes within it on every side.
    if any(
        abs(value(point.x for point in a) - value(point.x for point in b)) > tolerance_m
        or abs(value(point.y for point in a) - value(point.y for point in b)) > tolerance_m
        for value in (min, max)
    ):
        return False

    def covered(points: tuple[Point3, ...], others: tuple[Point3, ...]) -> bool:
        return all(
            any(math.hypot(p.x - q.x, p.y - q.y) <= tolerance_m for q in others)
            for p in points
        )

    return covered(a, b) and covered(b, a)


def _remap_space_wall_ids(space: Space, wall_id_map: dict[str, str]) -> Space:
    """Point a space's recorded wall ids at the walls actually emitted."""

    lane = space.attributes.get("pdf_architecture")
    if not wall_id_map or not isinstance(lane, dict) or "wall_ids" not in lane:
        return space
    wall_ids = sorted({wall_id_map.get(item, item) for item in lane["wall_ids"]})
    if wall_ids == lane["wall_ids"]:
        return space
    provenance = tuple(
        replace(item, attributes={**item.attributes, "wall_ids": wall_ids})
        if "wall_ids" in item.attributes else item
        for item in space.provenance
    )
    return replace(
        space,
        provenance=provenance,
        attributes={**space.attributes, "pdf_architecture": {**lane, "wall_ids": wall_ids}},
    )


class _MaterializedWalls:
    """Every wall emitted so far, with the drawing region that emitted it.

    Indexed by level and centerline midpoint so a later region's wall can be
    recognized as a repeat of an existing canonical wall in constant time.
    """

    def __init__(self, tolerance_m: float, max_wall_thickness_m: float) -> None:
        self.tolerance_m = tolerance_m
        self.along_limit_m = max(tolerance_m, max_wall_thickness_m)
        # Corresponding endpoints of a repeat differ by at most the along and
        # across bounds, so repeat midpoints lie within one cell of each other.
        self.cell_m = self.along_limit_m + tolerance_m
        self.contexts: list[_WallContext] = []
        self.region_ids: list[str] = []
        self.region_roots: list[frozenset[str]] = []
        self._cells: dict[tuple[str, int, int], list[int]] = {}

    def _cell(self, wall: Wall) -> tuple[str, int, int]:
        start, end = wall.centerline.points[0], wall.centerline.points[-1]
        return (
            wall.level_id,
            math.floor((start.x + end.x) / 2.0 / self.cell_m),
            math.floor((start.y + end.y) / 2.0 / self.cell_m),
        )

    def repeat_of(
        self, wall: Wall, region_id: str, frame_roots: frozenset[str],
    ) -> int | None:
        """Index of the emitted wall of another region that ``wall`` repeats.

        Only walls whose region's frame rests on shared evidence are
        considered; geometry that merely landed on the same canonical spot
        from unrelated frames stays distinct.
        """

        level_id, cx, cy = self._cell(wall)
        best: tuple[float, str, int] | None = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for index in self._cells.get((level_id, cx + dx, cy + dy), ()):
                    if self.region_ids[index] == region_id:
                        continue
                    if not _frames_share_evidence(self.region_roots[index], frame_roots):
                        continue
                    other = self.contexts[index].wall
                    gap = _wall_repeats(wall, other, self.tolerance_m, self.along_limit_m)
                    if gap is None:
                        continue
                    candidate = (gap, other.id, index)
                    if best is None or candidate < best:
                        best = candidate
        return None if best is None else best[2]

    def add(
        self, context: _WallContext, region_id: str, frame_roots: frozenset[str],
    ) -> None:
        index = len(self.contexts)
        self.contexts.append(context)
        self.region_ids.append(region_id)
        self.region_roots.append(frame_roots)
        self._cells.setdefault(self._cell(context.wall), []).append(index)

    def record_repeat(self, index: int, repeat: Wall, region_id: str) -> _WallContext:
        """Add the repeating region's observation to the kept wall's provenance.

        The kept wall keeps its identity, geometry, and confidence; only the
        repeat's own geometric observation (its first provenance entry) is
        appended, tagged with both drawing regions. Measurement provenance
        (height evidence) is the same level/room evidence and is not repeated.
        """

        kept = self.contexts[index]
        added = tuple(
            replace(
                item,
                attributes={
                    **item.attributes,
                    "drawing_region_id": region_id,
                    "repeats_drawing_region_id": self.region_ids[index],
                },
            )
            for item in repeat.provenance[:1]
            if item not in kept.wall.provenance
        )
        if added:
            kept = replace(kept, wall=replace(kept.wall, provenance=kept.wall.provenance + added))
            self.contexts[index] = kept
        return kept


def _level_entity(source_id: str, info: _LevelInfo) -> Level:
    confidence = min(
        info.elevation_confidence,
        info.height_confidence if info.height_confidence is not None else 1.0,
    )
    provenance = _level_measurement_provenance(
        source_id,
        info.elevation,
        field="elevation_m",
    )
    if info.height is not None:
        provenance += _level_measurement_provenance(
            source_id,
            info.height,
            field="height_m",
        )

    return Level(
        id=stable_id("level", f"{source_id}|level:{info.anchor}"),
        name=info.name,
        elevation_m=info.elevation_m,
        height_m=info.height_m,
        confidence=confidence,
        provenance=provenance,
        attributes={"pdf_architecture": {"identity_anchor": info.anchor}},
    )


def import_observations(
    document: PdfDocumentObservation,
    *,
    options: ImportOptions | None = None,
) -> BuildingModel:
    """Convert extracted PDF observations into the canonical v1 model."""

    options = options or ImportOptions()
    ambiguities: list[dict[str, object]] = []
    page_metadata: list[dict[str, object]] = []
    level_info_by_anchor: dict[str, _LevelInfo] = {}
    ordered_pages = tuple(
        wall_geometry_page(page, expand_native_fills=_construction_title_and_sheet_mark(page))
        for page in sorted(document.pages, key=lambda item: item.page_number)
    )
    pages_by_number = {page.page_number: page for page in ordered_pages}
    classifications = {page.page_number: classify_page(page) for page in ordered_pages}
    section_elevations, section_blocked = _section_level_elevations(
        ordered_pages, ambiguities
    )

    # Split every architectural sheet into its separately drawn plans first.
    # A sheet with one drawing stays whole and keeps page-level behavior.
    sheets: dict[int, _SheetRegions] = {}
    for page in ordered_pages:
        if classifications[page.page_number].kind != "architectural_plan":
            continue
        sheets[page.page_number] = _sheet_drawing_regions(
            document.source_id, page, options, ambiguities,
        )

    # Resolve all level evidence before materializing geometry. This lets later
    # explicit/override evidence correctly upgrade an earlier local datum or
    # assumed height without leaving already-emitted geometry at stale Z/height.
    for page in ordered_pages:
        sheet = sheets.get(page.page_number)
        if sheet is None:
            continue
        _block_regions_sharing_a_level(sheet, ambiguities)
        for region in sheet.regions:
            if region.reason_codes:
                continue
            start = len(ambiguities)
            level_info = _resolve_level(
                region.page,
                options,
                level_info_by_anchor,
                ambiguities,
                override=region.level_hint,
                require_drawing_level_name=sheet.multiple,
                section_elevations=section_elevations,
                section_blocked=section_blocked,
            )
            _tag_region_ambiguities(ambiguities, start, region)
            if level_info is None:
                region.reason_codes |= _reason_codes_since(ambiguities, start) or {"level_unresolved"}
                continue
            level_info_by_anchor[level_info.anchor] = level_info
            region.level_anchor = level_info.anchor
            _, name_sources, _ = _level_name_evidence(region.page, region.level_hint)
            region.level_name_source_ids = tuple(sorted(item.element_id for item in name_sources))

    levels_by_anchor = {
        anchor: _level_entity(document.source_id, info)
        for anchor, info in level_info_by_anchor.items()
    }

    spaces: list[Space] = []
    slabs: list[Slab] = []
    ceilings: list[Ceiling] = []
    openings: list[Opening] = []
    used_space_ids: set[str] = set()
    used_opening_identity: set[str] = set()
    # The region that emitted each space and its frame roots, so a geometric
    # space is only matched within tolerance to an earlier space of another
    # region whose frame shares evidence with its own.
    space_origins: dict[str, tuple[str, frozenset[str]]] = {}
    # The region that emitted each wall id and its frame roots, so a wall of a
    # second, unrelated frame that derives a taken stable id can be
    # disambiguated by drawing region instead of emitted twice under one id.
    wall_identity_origins: dict[str, tuple[str, frozenset[str]]] = {}
    # Every materialized wall and the region that emitted it, so a wall drawn
    # again by another region of the same level is materialized once.
    materialized_walls = _MaterializedWalls(
        _REPEATED_WALL_TOLERANCE_M, options.max_wall_thickness_m,
    )
    base_geometry_region: str | None = None
    resolved_regions: list[_DrawingRegionState] = []
    registration_provenance: list[Provenance] = []

    shared_wall_evidence = _SharedWallEvidence(options)

    def shared_wall_registration(
        region: _DrawingRegionState,
    ) -> Callable[[_Scale], tuple[_Transform2D, dict[str, object]] | None] | None:
        """Registration against already-resolved regions of the region's own level.

        Returns ``None`` when no such region exists, so nothing is attempted.
        The attempt record is kept on the region for its drawing-region record.
        """

        targets = tuple(
            _SharedFrameTarget(
                region_id=other.region_id,
                page_number=other.page_number,
                page=other.page,
                bbox_pt=(
                    other.bbox_pt
                    if other.bbox_pt is not None
                    else (0.0, 0.0, other.page.width_pt, other.page.height_pt)
                ),
                meters_per_point=other.transform.meters_per_point,
                rotation_radians=other.transform.rotation_radians,
                translation_m=(other.transform.tx_m, other.transform.ty_m),
                confidence=other.transform.confidence,
                frame_basis=str(other.frame_basis),
            )
            for other in resolved_regions
            if other is not region
            and other.level_anchor == region.level_anchor
            and other.transform is not None
        )
        if not targets:
            return None

        def attempt(scale: _Scale) -> tuple[_Transform2D, dict[str, object]] | None:
            registered, record = _register_region_by_shared_walls(
                region.page, scale, targets, shared_wall_evidence,
            )
            region.frame_registration_attempt = record
            original = pages_by_number[region.page_number]
            if (region.scope != "region" or region.bbox_pt is None
                    or region.level_anchor in (None, _anchor(_UNLABELED_LEVEL_NAME))
                    or not _construction_title_and_sheet_mark(original)):
                return registered
            proposed = []
            for other in resolved_regions:
                if (other is region or other.level_anchor != region.level_anchor
                        or other.scope != "region" or other.bbox_pt is None or other.transform is None):
                    continue
                target_page = pages_by_number[other.page_number]
                if not _construction_title_and_sheet_mark(target_page):
                    continue
                proposal = adjacent_grid_proposal(
                    original, region.bbox_pt, scale.meters_per_point, region.level_anchor,
                    target_page, other.bbox_pt, other.transform.meters_per_point, other.level_anchor,
                )
                if not proposal["applicable"]:
                    continue
                row = {**proposal, "target_region_id": other.region_id, "target_page": other.page_number}
                if proposal["accepted"]:
                    row["_target"] = other
                    row["_placement"] = composed_frame(
                        other.transform.meters_per_point, other.transform.rotation_radians,
                        (other.transform.tx_m, other.transform.ty_m),
                        proposal["scale_ratio"], tuple(proposal["translation_pt"]),
                    )
                proposed.append(row)
            if not proposed:
                return registered
            adjacent_attempt = {
                "method": "reciprocal_continuation_grid_axes", "status": "refused",
                "reason_codes": sorted({code for item in proposed for code in item["reason_codes"]}),
                "candidates": [{key: value for key, value in item.items() if not key.startswith("_")}
                               for item in sorted(proposed, key=lambda item: item["target_region_id"])],
            }
            region.adjacent_grid_registration_attempt = adjacent_attempt
            accepted = sorted((item for item in proposed if item["accepted"]),
                              key=lambda item: (-len(item["shared_axes"]), item["target_region_id"]))
            if not accepted:
                return registered
            chosen = accepted[0]
            conflicts = [item for item in accepted if not placements_agree(
                item["_placement"], chosen["_placement"], region.bbox_pt,
                DEFAULT_WALL_MATCH_OPTIONS.tolerance_m,
            )]
            if registered is not None:
                wall_transform = registered[0]
                wall_placement = (wall_transform.meters_per_point, wall_transform.rotation_radians,
                                  wall_transform.tx_m, wall_transform.ty_m)
                if not placements_agree(wall_placement, chosen["_placement"], region.bbox_pt,
                                        DEFAULT_WALL_MATCH_OPTIONS.tolerance_m):
                    conflicts.append(chosen)
            if conflicts:
                region.reason_codes.add("registration_methods_disagree")
                adjacent_attempt["reason_codes"] = ["registration_methods_disagree"]
                ambiguities.append({"page": region.page_number, "code": "registration_methods_disagree",
                                    "detail": "supported registration methods or adjacency targets disagree; no shared frame was chosen",
                                    "drawing_region_id": region.region_id})
                return None
            if registered is not None:
                adjacent_attempt.update(status="confirms_shared_walls", reason_codes=[])
                return registered
            # This is an additional proof for adjacent pieces that do not
            # overlap. It never overrides strong wall orientation/scale or
            # competing-placement refusals.
            if set(record.get("reason_codes", ())) - {
                "missing_wall_evidence", "insufficient_matched_evidence", "evidence_clustered",
            }:
                adjacent_attempt["reason_codes"] = ["shared_wall_registration_conflict"]
                return None
            target = chosen["_target"]
            confidence = min(.8, scale.confidence, target.transform.confidence)
            mpp, rotation, tx, ty = chosen["_placement"]
            method = "reciprocal continuation and orthogonal source grid axes"
            registration = {key: value for key, value in chosen.items() if not key.startswith("_")}
            registration.update(method=method, derivation=DERIVATION_INFERRED, confidence=confidence,
                                target_frame_basis=target.frame_basis,
                                agreeing_region_ids=sorted(item["target_region_id"] for item in accepted),
                                evidence_kind="adjacent_grid_axes", rotation_degrees=0)
            adjacent_attempt.update(status="registered", reason_codes=[])
            return (_Transform2D(mpp, rotation, tx, ty, method, confidence), registration)

        return attempt

    def import_region(
        page: PdfPageObservation,
        sheet: _SheetRegions,
        region: _DrawingRegionState,
        record: dict[str, object],
    ) -> None:
        """Materialize one drawing region into the shared canonical lists."""

        nonlocal base_geometry_region
        region_page = region.page
        if region.level_anchor is None:
            record["status"] = "skipped_unresolved_level"
            return
        level_info = level_info_by_anchor[region.level_anchor]
        level = levels_by_anchor[region.level_anchor]

        start = len(ambiguities)
        scale = _resolve_scale(
            region_page,
            region.scale_hint,
            ambiguities,
            sheet_texts=region.sheet_texts,
        )
        transform, scale, registration_fallback, inter_sheet_registration = _resolve_transform(
            region_page,
            scale,
            options,
            hint=region.registration_hint,
            allow_page_local_origin=base_geometry_region is None,
            allow_sheet_geometry_fallback=not sheet.multiple,
            ambiguities=ambiguities,
            shared_wall_registration=(
                shared_wall_registration(region) if region.registration_hint is None else None
            ),
        )
        region.scale = scale
        if "registration_methods_disagree" in region.reason_codes:
            transform = None  # An unrelated local fallback cannot resolve this contradiction.
        if transform is None or scale is None:
            _tag_region_ambiguities(ambiguities, start, region)
            region.reason_codes |= _reason_codes_since(ambiguities, start) or {"registration_unresolved"}
            record["status"] = "skipped_unresolved_scale_or_registration"
            return
        region.transform = transform
        region.frame_registration = None
        region.frame_basis = (
            "registered_to_region" if inter_sheet_registration is not None
            else "explicit_registration" if region.registration_hint is not None
            else "sheet_geometry_fallback" if registration_fallback is not None
            else "project_origin"
        )
        target_roots: list[frozenset[str]] = []
        if inter_sheet_registration is not None:
            roots_by_id = {
                other.region_id: other.frame_roots
                for other in resolved_regions
                if other.frame_roots is not None
            }
            target_roots = [
                roots_by_id[item]
                for item in (
                    inter_sheet_registration["target_region_id"],
                    *inter_sheet_registration["agreeing_region_ids"],
                )
                if item in roots_by_id
            ]
        region.frame_roots = _frame_roots(region.frame_basis, region.region_id, target_roots)
        record.update(
            {
                "scale_meters_per_point": scale.meters_per_point,
                "scale_method": scale.method,
                "scale_source_text": scale.source_text,
                "registration_method": transform.method,
                "registration_rotation_radians": transform.rotation_radians,
                "registration_translation_m": [transform.tx_m, transform.ty_m],
                "level": level.name,
            }
        )
        if registration_fallback is not None:
            record["registration_confidence"] = transform.confidence
            record["registration_provenance"] = registration_fallback
            registration_provenance.append(
                Provenance(
                    source_kind="architectural_pdf",
                    derivation=DERIVATION_OBSERVED,
                    source_id=document.source_id,
                    page=page.page_number,
                    method=transform.method,
                    confidence=transform.confidence,
                    attributes=registration_fallback,
                )
            )
        if inter_sheet_registration is not None:
            region.frame_registration = inter_sheet_registration
            record["registration_confidence"] = transform.confidence
            record["registration_provenance"] = inter_sheet_registration
            registration_provenance.append(
                Provenance(
                    source_kind="architectural_pdf",
                    derivation=DERIVATION_INFERRED,
                    source_id=document.source_id,
                    page=page.page_number,
                    method=transform.method,
                    confidence=transform.confidence,
                    attributes=inter_sheet_registration,
                )
            )

        counts_before = (len(spaces), len(slabs), len(ceilings))
        strong_tb_centers = [
            item.center_pt
            for item in region_page.texts
            if _STRONG_TITLE_BLOCK_RE.search(_clean_text(item.text))
        ]
        raw_tb_boxes, _ = _title_block_exclusion(region_page)
        title_block_boxes = tuple(
            tb
            for tb in raw_tb_boxes
            if sum(_inside(tb, center) for center in strong_tb_centers) >= 2
        )
        rooms = _record_room_label_rejections(region_page, ambiguities)
        if title_block_boxes:
            rooms = tuple(
                room
                for room in rooms
                if not any(_inside(tb, _room_label_center_pt(room)) for tb in title_block_boxes)
            )
        rectangle_shells = _shell_candidates(
            region_page,
            scale,
            rooms,
            options,
            ambiguities,
            excluded_boxes=title_block_boxes,
        )
        ordinary_vector_shells = _ordinary_vector_shell_candidates(
            region_page,
            scale,
            rooms,
            options,
            ambiguities,
            excluded_room_anchors={shell.room.anchor for shell in rectangle_shells},
            excluded_boxes=title_block_boxes,
        )
        shells = (*rectangle_shells, *ordinary_vector_shells)
        room_heights, blocked_room_heights = _room_ceiling_height_evidence(
            region_page, shells, ambiguities,
        )
        slab_thickness = _slab_thickness_from_text(region_page)
        page_walls: list[_WallContext] = []
        space_identity_collisions: list[str] = []
        collision_holder_region_ids: set[str] = set()
        for shell in shells:
            prospective_space_id = stable_id(
                "space",
                f"{document.source_id}|level:{level_info.anchor}|room:{shell.room.anchor}",
            )
            taken_space_origin = space_origins.get(prospective_space_id)
            shell_identity_collision: tuple[str, str] | None = None
            if taken_space_origin is not None and not _frames_share_evidence(
                taken_space_origin[1], region.frame_roots,
            ):
                # A second, unrelated frame derives a space id another region
                # already emitted: the frames are unrelated guesses, so neither
                # merges nor drops. This room keeps its own observation under a
                # drawing-region-derived id.
                shell_identity_collision = (prospective_space_id, taken_space_origin[0])
            elif prospective_space_id in used_space_ids:
                ambiguities.append(
                    {
                        "page": page.page_number,
                        "code": "duplicate_room_identity_across_pages",
                        "detail": (
                            f"room {shell.room.name!r} repeats a canonical level/room identity; "
                            "later geometry was not substituted automatically"
                        ),
                    }
                )
                continue
            space, shell_walls, slab, ceiling = _shell_entities(
                shell,
                region_page,
                transform,
                scale,
                level,
                level_info,
                room_heights.get(shell.room.anchor),
                shell.room.anchor in blocked_room_heights,
                document.source_id,
                slab_thickness,
                ambiguities,
            )
            if shell_identity_collision is not None:
                taken_id, holder_region_id = shell_identity_collision
                region_suffix = f"|drawing-region:{region.region_id}"
                space = replace(space, id=stable_id("space", f"{taken_id}{region_suffix}"))
                if slab is not None:
                    slab = replace(slab, id=stable_id("slab", f"{taken_id}|floor{region_suffix}"))
                if ceiling is not None:
                    ceiling = replace(
                        ceiling, id=stable_id("ceiling", f"{taken_id}|ceiling{region_suffix}"),
                    )
                space_identity_collisions.append(space.id)
                collision_holder_region_ids.add(holder_region_id)
            # A named room this region's frame put on the footprint of a room
            # another evidence-linked region already emitted under another
            # name: both are kept, and the unreconciled names are recorded.
            renamed = sorted(
                other.id
                for other in spaces
                if other.level_id == level.id
                and other.name != space.name
                and space_origins[other.id][0] != region.region_id
                and _frames_share_evidence(space_origins[other.id][1], region.frame_roots)
                and _footprints_coincide(space, other, _REPEATED_WALL_TOLERANCE_M)
            )
            if renamed:
                ambiguities.append(
                    {
                        "page": page.page_number,
                        "code": "repeated_space_name_conflict",
                        "detail": (
                            f"room {shell.room.name!r} lies on the footprint of a room an "
                            "evidence-linked drawing region already emitted under another "
                            "name; both spaces were kept and the names were not reconciled"
                        ),
                        "space_ids": [*renamed, space.id],
                    }
                )
            spaces.append(space)
            space_origins[space.id] = (region.region_id, region.frame_roots)
            used_space_ids.add(space.id)
            page_walls.extend(shell_walls)
            if slab:
                slabs.append(slab)
            if ceiling:
                ceilings.append(ceiling)

        layered_room_count = 0
        if not region_page.hidden_wall_source_present:
            if has_multiple_wall_regions(region_page, scale.meters_per_point):
                ambiguities.append({
                    "page": page.page_number,
                    "code": "multiple_layered_drawing_regions_unresolved",
                    "detail": (
                        "multiple separated wall drawings share this sheet; "
                        "their distinct level and registration frames are not yet established"
                    ),
                })
            paired_rooms, ambiguous_pairs = _pair_adjacent_room_number_and_name_unambiguous(
                region_page, rooms,
            )
            for source_text_ids in ambiguous_pairs:
                ambiguities.append({
                    "page": page.page_number,
                    "code": "room_tag_pair_ambiguous",
                    "detail": (
                        "room-name and room-number text did not form one unique adjacent "
                        "tag pair; no layered room identity was inferred"
                    ),
                    "source_text_elements": list(source_text_ids),
                    "drawing_region_id": region.region_id,
                })
            unique_rooms = tuple(
                room for room in paired_rooms
                if sum(other.anchor == room.anchor for other in paired_rooms) == 1
                and stable_id(
                    "space",
                    f"{document.source_id}|level:{level_info.anchor}|room:{room.anchor}",
                ) not in used_space_ids
            )
            room_seeds: list[LayeredRoomSeed] = []
            for room in unique_rooms:
                leader = _room_id_leader_for_tag(region_page, room)
                if leader is not None and leader[0] is None:
                    ambiguities.append({
                        "page": page.page_number,
                        "code": "room_id_leader_ambiguous",
                        "detail": (
                            "a room-ID leader did not form one unbranched source-connected "
                            "component with only short endpoint arrowhead marks; no "
                            "tag-to-region link was inferred"
                        ),
                        "room_anchor": room.anchor,
                        "source_text_elements": [
                            item.element_id for item in _room_label_sources(room)
                        ],
                        "source_room_id_leader_elements": list(leader[1]),
                        "drawing_region_id": region.region_id,
                    })
                    continue
                if leader is None:
                    room_seeds.append(LayeredRoomSeed(
                        anchor=room.anchor,
                        point_pt=_room_label_center_pt(room),
                    ))
                else:
                    room_seeds.append(LayeredRoomSeed(
                        anchor=room.anchor,
                        point_pt=leader[0],
                        source_leader_ids=leader[1],
                    ))
            regions = find_layered_room_regions(
                region_page,
                scale.meters_per_point,
                tuple(room_seeds),
            )
            rooms_by_anchor = {room.anchor: room for room in unique_rooms}
            found_anchors = {layered_region.anchor for layered_region in regions}
            for room_seed in room_seeds:
                if room_seed.source_leader_ids and room_seed.anchor not in found_anchors:
                    ambiguities.append({
                        "page": page.page_number,
                        "code": "room_id_leader_unresolved",
                        "detail": (
                            "the explicit room-ID leader endpoint did not resolve to one "
                            "bounded, uniquely seeded wall/facade component"
                        ),
                        "room_anchor": room_seed.anchor,
                        "source_room_id_leader_elements": list(room_seed.source_leader_ids),
                        "drawing_region_id": region.region_id,
                    })
            for layered_region in regions:
                room = rooms_by_anchor[layered_region.anchor]
                space = _layered_region_space(
                    layered_region, room, region_page, transform, scale, level, level_info,
                    document.source_id,
                )
                if space.id in used_space_ids:
                    continue
                spaces.append(space)
                space_origins[space.id] = (region.region_id, region.frame_roots)
                used_space_ids.add(space.id)
                layered_room_count += 1
                layered_diagnostic: dict[str, object] = {
                    "page": page.page_number,
                    "code": "layered_room_3d_extent_unresolved",
                    "detail": (
                        f"room {room.anchor!r} has an inferred 2D interior from visible "
                        "wall and opening vectors; wall thickness and height remain unresolved"
                    ),
                    "room_anchor": room.anchor,
                }
                if (
                    layered_region.source_glazing_ids
                    or layered_region.source_mullion_ids
                    or layered_region.source_leader_ids
                ):
                    layered_diagnostic.update({
                        "drawing_region_id": region.region_id,
                        "spatial_interpretation": "inferred_from_observed_vectors",
                        "source_wall_elements": list(layered_region.source_wall_ids),
                        "source_opening_elements": list(layered_region.source_opening_ids),
                        "source_glazing_elements": list(layered_region.source_glazing_ids),
                        "source_mullion_elements": list(layered_region.source_mullion_ids),
                        "source_room_id_leader_elements": list(layered_region.source_leader_ids),
                    })
                ambiguities.append(layered_diagnostic)

        consumed_vector_line_ids = {
            source_element_id
            for shell in shells
            for boundary in (shell.outer, shell.inner)
            if boundary.source_kind == "ordinary_vector_line_loop"
            for source_element_id in boundary.source_element_ids
        }
        curved_walls, consumed_curve_ids = _curved_wall_entities(
            region_page, transform, level, level_info, document.source_id, options, ambiguities,
        )
        consumed_vector_line_ids |= consumed_curve_ids
        page_walls.extend(curved_walls)
        blocking_enclosure_codes = {
            "duplicate_room_label",
            "ordinary_vector_enclosure_ambiguous",
        }
        region_has_blocking_enclosure_ambiguity = any(
            item.get("code") in blocking_enclosure_codes
            for item in ambiguities[start:]
        )
        legacy_single_loop_partial_guard = (
            len(_ordinary_vector_rect_loops(region_page)) == 1
            and any(
                item.get("code") == "ordinary_vector_enclosure_unresolved"
                for item in ambiguities[start:]
            )
        )
        if region_has_blocking_enclosure_ambiguity:
            geometric_line_walls, geometric_spaces, geometric_diagnostics = (), (), {}
        else:
            (
                geometric_line_walls,
                geometric_spaces,
                geometric_diagnostics,
            ) = _geometric_wall_loop_entities(
                region_page,
                transform,
                level,
                level_info,
                document.source_id,
                options,
                rooms,
                ambiguities,
                excluded_element_ids=consumed_vector_line_ids,
                allow_partial_faces=not legacy_single_loop_partial_guard,
                allow_bounded_unlayered_poche=(
                    region.scope == "region" and region.scope_bbox_pt is not None
                    and _construction_title_and_sheet_mark(page)
                ),
                sheet_anchor=_sheet_anchor(page),
                curved_contexts=curved_walls,
                existing_wall_contexts=tuple(page_walls),
                existing_spaces=tuple(spaces[counts_before[0]:]),
            )
            resolved_geometric_label_anchors = {
                space.attributes["pdf_architecture"].get("label_anchor")
                for space in geometric_spaces
                if space.attributes["pdf_architecture"].get("label_anchor")
            }
            if resolved_geometric_label_anchors:
                ambiguities[start:] = [
                    item
                    for item in ambiguities[start:]
                    if not (
                        item.get("code") == "ordinary_vector_enclosure_unresolved"
                        and item.get("room_anchor") in resolved_geometric_label_anchors
                    )
                ]

        def wall_geometry_key(context: _WallContext) -> tuple[object, ...]:
            points = context.wall.centerline.points
            if len(points) > 2:
                return ("curve", tuple((round(p.x,4),round(p.y,4)) for p in points),
                        round(context.wall.thickness_m,4))
            return _wall_geometry_key(
                (points[0].x, points[0].y),
                (points[-1].x, points[-1].y),
                context.wall.thickness_m,
            )

        # Wall ids a space of this region may name that resolve to another
        # emitted wall: a geometric wall already emitted by a room shell of
        # this region, or a wall repeating an earlier region's wall.
        wall_id_map: dict[str, str] = {}
        existing_wall_geometry = {
            wall_geometry_key(context): context.wall.id for context in page_walls
        }
        for context in geometric_line_walls:
            geometry_key = wall_geometry_key(context)
            if geometry_key in existing_wall_geometry:
                wall_id_map[context.wall.id] = existing_wall_geometry[geometry_key]
                continue
            page_walls.append(context)
            existing_wall_geometry[geometry_key] = context.wall.id

        # A wall another region of this level already materialized at the same
        # canonical place is that wall when the two regions' frames rest on the
        # same evidence: it is not emitted again, keeps the earlier identity,
        # and gains this region's observation as provenance. Walls that only
        # resemble an emitted wall (another level, another place, a partial
        # overlap, an unrelated fallback frame) are distinct and emitted.
        fresh_walls: list[_WallContext] = []
        host_walls: dict[str, _WallContext] = {}
        repeated_sources: set[str] = set()
        repeated_wall_ids: list[str] = []
        dimension_conflicts: list[str] = []
        wall_identity_collisions: list[str] = []
        for context in page_walls:
            repeat_index = materialized_walls.repeat_of(
                context.wall, region.region_id, region.frame_roots,
            )
            if repeat_index is not None:
                kept = materialized_walls.record_repeat(
                    repeat_index, context.wall, region.region_id,
                )
                repeated_sources.add(materialized_walls.region_ids[repeat_index])
                repeated_wall_ids.append(kept.wall.id)
                wall_id_map[context.wall.id] = kept.wall.id
                host_walls[kept.wall.id] = kept
                if (
                    abs(kept.wall.thickness_m - context.wall.thickness_m) > _REPEATED_WALL_TOLERANCE_M
                    or abs(kept.wall.height_m - context.wall.height_m) > _REPEATED_WALL_TOLERANCE_M
                ):
                    dimension_conflicts.append(kept.wall.id)
                continue
            taken_wall_origin = wall_identity_origins.get(context.wall.id)
            if taken_wall_origin is not None and not _frames_share_evidence(
                taken_wall_origin[1], region.frame_roots,
            ):
                # A second, unrelated frame derives the stable id of a wall
                # another region already emitted (two fallback sheets printing
                # the same sheet number land their geometry on one canonical
                # spot). The frames are unrelated guesses: neither merge nor
                # drop, and the id cannot be emitted twice. The wall keeps its
                # own observation under an id extended by this region's stable
                # id, so the set of ids does not depend on the sheets' order.
                disambiguated = stable_id(
                    "wall", f"{context.wall.id}|drawing-region:{region.region_id}",
                )
                wall_id_map[context.wall.id] = disambiguated
                wall_identity_collisions.append(disambiguated)
                collision_holder_region_ids.add(taken_wall_origin[0])
                context = replace(context, wall=replace(context.wall, id=disambiguated))
            wall_identity_origins[context.wall.id] = (region.region_id, region.frame_roots)
            materialized_walls.add(context, region.region_id, region.frame_roots)
            fresh_walls.append(context)
            host_walls[context.wall.id] = context
        page_walls = fresh_walls
        region.repeated_wall_count = len(repeated_wall_ids)
        if repeated_sources:
            region.repeated_with.update(repeated_sources)
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "duplicate_wall_identity_across_pages",
                    "detail": (
                        f"{len(repeated_wall_ids)} wall(s) repeat walls already emitted "
                        "at the same canonical place on this level by earlier drawing "
                        "regions; they were not emitted again and the earlier walls "
                        "record this region's observation"
                    ),
                    "source_region_ids": sorted(repeated_sources),
                    "wall_ids": sorted(set(repeated_wall_ids)),
                }
            )
        if dimension_conflicts:
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "repeated_wall_dimension_conflict",
                    "detail": (
                        f"{len(dimension_conflicts)} repeated wall(s) disagree with the "
                        "emitted wall's thickness or height by more than "
                        f"{_REPEATED_WALL_TOLERANCE_M} m; the earlier wall was kept "
                        "unchanged"
                    ),
                    "source_region_ids": sorted(repeated_sources),
                    "wall_ids": sorted(set(dimension_conflicts)),
                }
            )

        # A geometric wall-loop space whose footprint equals a space already on
        # this level is not emitted again: the exact rule this importer always
        # applied, kept unchanged. A later region's loop that its frame put on
        # an earlier region's footprint within the wall tolerance is a repeat
        # too, but only when the two frames share evidence; a loop that merely
        # lands near another from an unrelated frame stays distinct.
        def footprint_key(space: Space) -> tuple[tuple[float, float], ...]:
            return tuple(
                sorted((round(point.x, 6), round(point.y, 6)) for point in space.footprint.points)
            )

        level_spaces = [space for space in spaces if space.level_id == level.id]
        existing_space_footprints = {footprint_key(space) for space in level_spaces}
        for geometric_space in geometric_spaces:
            key = footprint_key(geometric_space)
            if key in existing_space_footprints:
                continue
            if any(
                space_origins[other.id][0] != region.region_id
                and _frames_share_evidence(space_origins[other.id][1], region.frame_roots)
                and _footprints_coincide(geometric_space, other, _REPEATED_WALL_TOLERANCE_M)
                for other in level_spaces
            ):
                continue
            taken_space_origin = space_origins.get(geometric_space.id)
            if taken_space_origin is not None and not _frames_share_evidence(
                taken_space_origin[1], region.frame_roots,
            ):
                # Same rule as the walls above: an unrelated frame that derives
                # a taken loop-space id keeps its observation under an id
                # extended by this region's stable id.
                disambiguated = stable_id(
                    "space", f"{geometric_space.id}|drawing-region:{region.region_id}",
                )
                space_identity_collisions.append(disambiguated)
                collision_holder_region_ids.add(taken_space_origin[0])
                geometric_space = replace(geometric_space, id=disambiguated)
            geometric_space = _remap_space_wall_ids(geometric_space, wall_id_map)
            spaces.append(geometric_space)
            space_origins[geometric_space.id] = (region.region_id, region.frame_roots)
            level_spaces.append(geometric_space)
            existing_space_footprints.add(key)
            used_space_ids.add(geometric_space.id)

        if wall_identity_collisions or space_identity_collisions:
            collision_record: dict[str, object] = {
                "page": page.page_number,
                "code": "wall_identity_collision_disambiguated",
                "detail": (
                    f"{len(wall_identity_collisions)} wall(s) and "
                    f"{len(space_identity_collisions)} space(s) of an unrelated "
                    "fallback frame derived the stable id of entities another "
                    "drawing region already emitted; the frames share no "
                    "evidence, so nothing was merged and the second frame kept "
                    "its own observation under drawing-region-derived ids"
                ),
                "source_region_ids": sorted(
                    collision_holder_region_ids | {region.region_id}
                ),
            }
            if wall_identity_collisions:
                collision_record["wall_ids"] = sorted(wall_identity_collisions)
            if space_identity_collisions:
                collision_record["space_ids"] = sorted(space_identity_collisions)
            ambiguities.append(collision_record)

        page_openings = _make_openings(
            region_page,
            transform,
            level,
            tuple(host_walls[wall_id] for wall_id in sorted(host_walls)),
            document.source_id,
            options,
            ambiguities,
            used_opening_identity,
        )
        openings.extend(page_openings)
        region_room_count = len(spaces) - counts_before[0]
        region_slab_count = len(slabs) - counts_before[1]
        region_ceiling_count = len(ceilings) - counts_before[2]
        region.entity_counts = {
            "spaces": region_room_count,
            "walls": len(page_walls),
            "slabs": region_slab_count,
            "ceilings": region_ceiling_count,
            "openings": len(page_openings),
        }
        if sum(region.entity_counts.values()) or region.repeated_wall_count:
            # A region whose every wall repeats an earlier region is resolved
            # too: its frame placed its walls exactly on already-emitted walls,
            # which now record its observation.
            record["status"] = "geometry_imported"
            region.status = "resolved"
            resolved_regions.append(region)
            if base_geometry_region is None:
                base_geometry_region = region.region_id
        else:
            record["status"] = "no_supported_geometry_recognized"
            region.status = "no_supported_geometry"
            region.reason_codes.add("architectural_geometry_unrecognized")
            ambiguities.append(
                {
                    "page": page.page_number,
                    "code": "architectural_geometry_unrecognized",
                    "detail": (
                        "architectural plan resolved level, scale, and registration but "
                        "produced no supported canonical spatial geometry; the page did "
                        "not establish the shared geometry frame"
                    ),
                }
            )
        _tag_region_ambiguities(ambiguities, start, region)
        record["resolved_room_count"] = region_room_count
        record["resolved_wall_count"] = len(page_walls)
        if ordinary_vector_shells:
            record["ordinary_vector_enclosure_count"] = len(ordinary_vector_shells)
        if layered_room_count:
            record["layered_wall_room_count"] = layered_room_count
        if geometric_spaces:
            record["geometric_wall_loop_count"] = len(geometric_spaces)
        if geometric_diagnostics:
            record["geometric_wall_pair_diagnostics"] = geometric_diagnostics
            record["geometric_partial_wall_count"] = int(
                geometric_diagnostics.get("partial_pair_count", 0)
            )

    # A construction sheet recovered from incidental electrical-note scoring
    # establishes the project frame before an earlier key or egress sheet can
    # claim it. All other imports retain their established page order.
    geometry_pages = tuple(sorted(
        ordered_pages,
        key=lambda item: (
            0 if classifications[item.page_number].kind == "architectural_plan"
            and classifications[item.page_number].electrical_score
            > classifications[item.page_number].architectural_score else 1,
            item.page_number,
        ),
    ))
    for page in geometry_pages:
        classification = classifications[page.page_number]
        page_record: dict[str, object] = {
            "page": page.page_number,
            "classification": classification.kind,
            "classification_confidence": classification.confidence,
            "architectural_score": classification.architectural_score,
            "electrical_score": classification.electrical_score,
        }
        title_evidence: dict[str, object] = {}
        explicit_title = _explicit_drawing_title(page, evidence=title_evidence)
        if explicit_title is not None:
            page_record["explicit_drawing_title"] = explicit_title
            page_record["drawing_role_evidence"] = title_evidence
            if _explicit_drawing_role(explicit_title) == "other":
                page_record["floor_plan_exclusion_reason"] = "explicit_non_floor_drawing_title"
        excluded_level_examples = [
            {
                "source_element_id": item.element_id,
                "source_text": item.text,
                "source_bbox_pt": list(item.bbox_pt),
                "reason_code": "labeled_placeholder_elevation_tag_in_legend",
            }
            for item in page.texts
            if (_EXPLICIT_LEVEL_RE.fullmatch(_clean_text(item.text))
                or _BARE_LEVEL_RE.fullmatch(_clean_text(item.text)))
            and _legend_level_example(page, item)
        ]
        if excluded_level_examples:
            page_record["excluded_level_examples"] = excluded_level_examples
        sheet = sheets.get(page.page_number)
        if sheet is None:
            page_record["status"] = "ignored_non_architectural_plan"
            page_metadata.append(page_record)
            continue

        page_record["drawing_region_ids"] = [region.region_id for region in sheet.regions]
        page_record["drawing_region_detection"] = sheet.detection
        if not sheet.multiple:
            import_region(page, sheet, sheet.regions[0], page_record)
        else:
            region_statuses: list[str] = []
            for region in sheet.regions:
                if region.reason_codes:
                    region_statuses.append("skipped_unresolved_drawing_region")
                    continue
                region_record: dict[str, object] = {}
                import_region(page, sheet, region, region_record)
                region_statuses.append(str(region_record["status"]))
            page_record["status"] = (
                "geometry_imported" if "geometry_imported" in region_statuses
                else "no_supported_geometry_recognized"
                if "no_supported_geometry_recognized" in region_statuses
                else "skipped_unresolved_drawing_regions"
            )
            page_record["resolved_room_count"] = sum(
                region.entity_counts.get("spaces", 0) for region in sheet.regions
            )
            page_record["resolved_wall_count"] = sum(
                region.entity_counts.get("walls", 0) for region in sheet.regions
            )
        if sheet.multiple or page_record["status"] in {
            "geometry_imported",
            "no_supported_geometry_recognized",
        }:
            page_record["stable_native_line_count"] = sum(1 for item in page.lines if item.native_id)
            page_record["untagged_vector_line_count"] = sum(1 for item in page.lines if not item.native_id)
        page_metadata.append(page_record)

    page_metadata.sort(key=lambda item: int(item["page"]))

    drawing_regions = [
        _region_record(
            region,
            frame_id=CoordinateSystem().frame_id,
            levels_by_anchor=levels_by_anchor,
            level_info_by_anchor=level_info_by_anchor,
        )
        for page_number in sorted(sheets)
        for region in sheets[page_number].regions
    ]
    walls = [context.wall for context in materialized_walls.contexts]
    entity_confidences = [
        *(item.confidence for item in levels_by_anchor.values()),
        *(item.confidence for item in spaces),
        *(item.confidence for item in walls),
        *(item.confidence for item in slabs),
        *(item.confidence for item in ceilings),
        *(item.confidence for item in openings),
    ]
    model_confidence = min(entity_confidences) if entity_confidences else 0.5
    model_provenance = (
        Provenance(
            source_kind="architectural_pdf",
            derivation=DERIVATION_OBSERVED,
            source_id=document.source_id,
            method="deterministic vector/text architectural PDF importer",
            confidence=model_confidence,
            attributes={"content_sha256": document.content_sha256},
        ),
        *registration_provenance,
    )
    attributes = {
        "pdf_architecture": {
            "content_sha256": document.content_sha256,
            "pages": page_metadata,
            "drawing_regions": drawing_regions,
            "ambiguities": sorted(
                ambiguities,
                key=lambda item: (
                    int(item.get("page", 0)),
                    str(item.get("code", "")),
                    str(item.get("detail", "")),
                    str(item.get("drawing_region_id", "")),
                ),
            ),
        }
    }
    return BuildingModel(
        model_id=stable_id("model", f"architectural-pdf:{document.source_id}"),
        name=f"Architectural PDF import {document.source_id}",
        coordinate_system=CoordinateSystem(frame_id="model"),
        levels=tuple(sorted(levels_by_anchor.values(), key=lambda item: item.id)),
        spaces=tuple(sorted(spaces, key=lambda item: item.id)),
        walls=tuple(sorted(walls, key=lambda item: item.id)),
        slabs=tuple(sorted(slabs, key=lambda item: item.id)),
        ceilings=tuple(sorted(ceilings, key=lambda item: item.id)),
        openings=tuple(sorted(openings, key=lambda item: item.id)),
        provenance=model_provenance,
        attributes=attributes,
    )


def import_architectural_pdf(
    path: str | Path,
    *,
    source_id: str | None = None,
    options: ImportOptions | None = None,
) -> BuildingModel:
    """Import an architectural PDF into the canonical model.

    source_id should be a stable logical document identifier when the caller
    expects IDs to survive revised PDF bytes.  When omitted, the file stem is
    used as the logical source identity while a SHA-256 of the bytes is retained
    separately in provenance/attributes for traceability.
    """

    return import_observations(extract_pdf(path, source_id=source_id), options=options)
