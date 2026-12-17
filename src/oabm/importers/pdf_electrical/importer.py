from __future__ import annotations

import bisect
import hashlib
from collections import Counter
from functools import lru_cache
import math
import re

_NOTE_PREFIX_RE = re.compile(r"\s*(?:NOTE|KEYNOTE|GENERAL\s+NOTE)\b", re.IGNORECASE)
_SHORT_ALPHA_TAG_RE = re.compile(r"[A-Z]{1,4}")
_INDICATES_PREFIX_RE = re.compile(r"^(?:INDICATES|DENOTES)\s+")
_DEMO_CUE_RE = re.compile(r"\b(?:REMOV|DEMOLISH|DEMO\b)")
_EXISTING_STATUS_RE = re.compile(
    r"EXISTING(?:\s+(?:DEVICES?|(?:LIGHT\s+)?FIXTURES?|(?:ELECTRICAL\s+)?OUTLETS?))?(?:\s+TO\s+REMAIN)?"
)
_NEW_STATUS_RE = re.compile(
    r"NEW(?:\s+(?:DEVICES?|(?:LIGHT\s+)?FIXTURES?|(?:ELECTRICAL\s+)?OUTLETS?|WORK|CONSTRUCTION))?"
)
_NON_ALNUM_DOT_DASH_RE = re.compile(r"[^A-Z0-9.\-]+")
_NON_ALNUM_UPPER_RE = re.compile(r"[^A-Z0-9]+")
_HAS_ALPHA_RE = re.compile(r"[A-Za-z]")
_ELEC_SHEET_ALIAS_RE = re.compile(
    r"(?:SHEET\s+)?(E(?:-\d{1,4}(?:\.\d{1,3})?|\d{1,3}(?:\.\d{1,3})?))", re.IGNORECASE
)
_TROFFER_RE = re.compile(r"\bTROFFER\b", re.IGNORECASE)
_WHITESPACE_RUN_RE = re.compile(r"\s+")
_TRADE_ROOM_QUALIFIER_RE = re.compile(
    r"\b(?:PLUMBING|MECHANICAL|HVAC|SANITARY)\s+"
    r"(?:(?:EQUIPMENT|SERVICE)\s+)?(?:ROOMS?|AREAS?|SPACES?)\b"
)
_WATTAGE_VALUE_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*(?:W|WATT|WATTS)?\b", re.IGNORECASE)
_MOUNTING_WALL_RE = re.compile(r"\bWALL(?:\s+MTD|\s+MOUNTED)?\b")
_MOUNTING_CEILING_RE = re.compile(r"\bCEILING(?:\s+MTD|\s+MOUNTED)?\b")
_MOUNTING_FLOOR_RE = re.compile(r"\bFLOOR(?:\s+MTD|\s+MOUNTED)?\b")
_MOUNTING_POLE_RE = re.compile(r"\bPOLE(?:\s+MTD|\s+MOUNTED)?\b")


import numpy as np
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple, Union

from oabm.model import (
    DERIVATION_INFERRED,
    DERIVATION_OBSERVED,
    DERIVATION_USER,
    BuildingModel,
    Circuit,
    CoordinateSystem,
    ElectricalDevice,
    ElectricalEquipment,
    Point3,
    Port,
    Pose,
    Provenance,
    Vector3,
    stable_id,
)

from oabm.importers.pdf_display import (
    SHX_TEXT_ANNOTATION_AUTHOR,
    PdfPageDisplayTransform,
    page_display_transform,
)
from oabm.importers.pdf_wall_evidence import (
    SourceWallEvidence,
    WallEvidenceHandoffError,
)

# The shared colour-luminance rule from the architecture stroke-style work:
# DeviceGray direct, DeviceRGB mixed 0.299/0.587/0.114, DeviceCMYK converted to
# RGB first, patterns and anything unparseable unknown.
from oabm.importers.pdf_architecture.extract import _stroke_gray
from .schedule_review import (
    ConfirmedScheduleRow,
    PanelScheduleReview,
    reviewed_schedule_rows,
    schedule_source_fingerprint,
)

POINT_TO_M = 0.0254 / 72.0


class ElectricalPdfError(ValueError):
    """Raised when an electrical PDF cannot be extracted or recognized safely."""


@dataclass(frozen=True, slots=True)
class PdfTextObservation:
    element_id: str
    page: int
    text: str
    x_pt: float
    y_pt: float
    font_size_pt: float | None = None
    branch_legend_paint_supported: bool | None = None

    def __post_init__(self) -> None:
        _validate_source_observation(self.element_id, self.page, self.x_pt, self.y_pt)
        if not self.text.strip():
            raise ElectricalPdfError("text observations cannot be empty")


@dataclass(frozen=True, slots=True)
class PdfSymbolObservation:
    element_id: str
    page: int
    name: str
    x_pt: float
    y_pt: float
    source_kind: str = "form-xobject"
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_source_observation(self.element_id, self.page, self.x_pt, self.y_pt)
        if not self.name.strip():
            raise ElectricalPdfError("symbol observations require a name")


@dataclass(frozen=True, slots=True)
class PdfVectorPathObservation:
    element_id: str
    page: int
    points_pt: tuple[tuple[float, float], ...]
    closed: bool = False
    source_kind: str = "vector-path"
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.element_id:
            raise ElectricalPdfError("vector observations require an element_id")
        if self.page < 1:
            raise ElectricalPdfError("source page is 1-based")
        if len(self.points_pt) < 2:
            raise ElectricalPdfError("vector observations require at least two points")
        if self.closed and len(self.points_pt) < 3:
            raise ElectricalPdfError("closed vector observations require at least three points")
        for index, point in enumerate(self.points_pt):
            if len(point) != 2:
                raise ElectricalPdfError(
                    f"vector point {index} must contain exactly x/y coordinates"
                )
            x_pt, y_pt = point
            if not math.isfinite(float(x_pt)) or not math.isfinite(float(y_pt)):
                raise ElectricalPdfError("vector observation coordinates must be finite")
        for first, second in zip(self.points_pt, self.points_pt[1:]):
            if math.hypot(first[0] - second[0], first[1] - second[1]) <= 1e-9:
                raise ElectricalPdfError(
                    "vector observations cannot contain consecutive duplicate points"
                )


@dataclass(frozen=True, slots=True)
class PdfElectricalDocument:
    source_id: str
    page_count: int
    texts: tuple[PdfTextObservation, ...] = ()
    symbols: tuple[PdfSymbolObservation, ...] = ()
    vectors: tuple[PdfVectorPathObservation, ...] = ()
    page_provenance: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.source_id:
            raise ElectricalPdfError("source_id is required")
        if self.page_count < 1:
            raise ElectricalPdfError("page_count must be >= 1")
        for item in (*self.texts, *self.symbols, *self.vectors):
            if item.page > self.page_count:
                raise ElectricalPdfError(
                    f"{item.element_id} references page {item.page}, but page_count is {self.page_count}"
                )
        for page, provenance in self.page_provenance.items():
            if not isinstance(page, int) or not 1 <= page <= self.page_count:
                raise ElectricalPdfError(
                    f"page provenance references invalid page {page!r}"
                )
            rotation = provenance.get("page_rotation")
            if rotation not in {0, 90, 180, 270}:
                raise ElectricalPdfError(
                    f"page provenance for page {page} has invalid page_rotation {rotation!r}"
                )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PdfElectricalDocument:
        if not isinstance(data, Mapping):
            raise ElectricalPdfError("electrical PDF fixture must be an object")
        texts = tuple(
            PdfTextObservation(
                element_id=str(item["element_id"]),
                page=int(item["page"]),
                text=str(item["text"]),
                x_pt=float(item["x_pt"]),
                y_pt=float(item["y_pt"]),
                font_size_pt=(
                    None if item.get("font_size_pt") is None else float(item["font_size_pt"])
                ),
                branch_legend_paint_supported=item.get("branch_legend_paint_supported"),
            )
            for item in data.get("texts", ())
        )
        symbols = tuple(
            PdfSymbolObservation(
                element_id=str(item["element_id"]),
                page=int(item["page"]),
                name=str(item["name"]),
                x_pt=float(item["x_pt"]),
                y_pt=float(item["y_pt"]),
                source_kind=str(item.get("source_kind", "form-xobject")),
                metadata=dict(item.get("metadata", {})),
            )
            for item in data.get("symbols", ())
        )
        vectors = tuple(
            PdfVectorPathObservation(
                element_id=str(item["element_id"]),
                page=int(item["page"]),
                points_pt=tuple(
                    (float(point[0]), float(point[1]))
                    for point in item["points_pt"]
                ),
                closed=bool(item.get("closed", False)),
                source_kind=str(item.get("source_kind", "vector-path")),
                metadata=dict(item.get("metadata", {})),
            )
            for item in data.get("vectors", ())
        )
        raw_page_provenance = data.get("page_provenance", {})
        if not isinstance(raw_page_provenance, Mapping):
            raise ElectricalPdfError("page_provenance must be an object")
        page_provenance = {
            int(page): dict(provenance)
            for page, provenance in raw_page_provenance.items()
        }
        return cls(
            source_id=str(data["source_id"]),
            page_count=int(data["page_count"]),
            texts=texts,
            symbols=symbols,
            vectors=vectors,
            page_provenance=page_provenance,
        )


@dataclass(frozen=True, slots=True)
class PdfPageTransform:
    """Affine registration from displayed PDF page coordinates into one canonical frame."""

    frame_id: str
    m11_m_per_pt: float = POINT_TO_M
    m12_m_per_pt: float = 0.0
    m21_m_per_pt: float = 0.0
    m22_m_per_pt: float = POINT_TO_M
    tx_m: float = 0.0
    ty_m: float = 0.0
    z_m: float = 0.0
    # Evidence for a transform proposed by sheet registration (#104). A caller
    # supplying its own transform leaves this empty.
    registration: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not self.frame_id:
            raise ElectricalPdfError("page transform frame_id is required")
        if self.registration is not None and not isinstance(self.registration, Mapping):
            raise ElectricalPdfError("page transform registration must be a mapping")
        values = (
            self.m11_m_per_pt,
            self.m12_m_per_pt,
            self.m21_m_per_pt,
            self.m22_m_per_pt,
            self.tx_m,
            self.ty_m,
            self.z_m,
        )
        if not all(math.isfinite(float(value)) for value in values):
            raise ElectricalPdfError("page transform coefficients must be finite")
        determinant = (
            self.m11_m_per_pt * self.m22_m_per_pt
            - self.m12_m_per_pt * self.m21_m_per_pt
        )
        if abs(determinant) <= 1e-15:
            raise ElectricalPdfError("page transform must have a non-zero planar determinant")

    def apply(self, x_pt: float, y_pt: float) -> Point3:
        return Point3(
            x=self.m11_m_per_pt * x_pt + self.m12_m_per_pt * y_pt + self.tx_m,
            y=self.m21_m_per_pt * x_pt + self.m22_m_per_pt * y_pt + self.ty_m,
            z=self.z_m,
        )

    def to_attributes(self) -> dict[str, Any]:
        attributes: dict[str, Any] = {
            "frame_id": self.frame_id,
            "m11_m_per_pt": self.m11_m_per_pt,
            "m12_m_per_pt": self.m12_m_per_pt,
            "m21_m_per_pt": self.m21_m_per_pt,
            "m22_m_per_pt": self.m22_m_per_pt,
            "tx_m": self.tx_m,
            "ty_m": self.ty_m,
            "z_m": self.z_m,
        }
        if self.registration is not None:
            attributes["registration"] = dict(self.registration)
        return attributes


@dataclass(frozen=True, slots=True)
class DrawingRegionTransform:
    """Registered transform for one drawing of a page, with the extents it places.

    A page carrying several separately drawn floor plans needs one transform per
    drawing. A recognized source point uses the transform of the unique region
    whose ``source_bbox_pt`` (displayed page points, bottom-left origin) contains
    it. A point outside every region, or inside two, cannot be placed, so the
    whole document keeps its registration pending.
    """

    source_bbox_pt: tuple[float, float, float, float]
    transform: PdfPageTransform

    def __post_init__(self) -> None:
        if not isinstance(self.transform, PdfPageTransform):
            raise ElectricalPdfError("drawing region transform needs a PdfPageTransform")
        box = tuple(float(value) for value in self.source_bbox_pt)
        if len(box) != 4 or not all(math.isfinite(value) for value in box):
            raise ElectricalPdfError("drawing region transform needs a finite source bbox")
        if box[0] >= box[2] or box[1] >= box[3]:
            raise ElectricalPdfError(
                "drawing region transform source bbox must be ordered x0 < x1, y0 < y1"
            )
        object.__setattr__(self, "source_bbox_pt", box)

    def contains(self, x_pt: float, y_pt: float) -> bool:
        x0, y0, x1, y1 = self.source_bbox_pt
        return x0 <= x_pt <= x1 and y0 <= y_pt <= y1

    def to_attributes(self) -> dict[str, Any]:
        return {
            "source_bbox_pt": list(self.source_bbox_pt),
            "page_transform": self.transform.to_attributes(),
        }


PageTransformInput = Union[PdfPageTransform, Sequence[DrawingRegionTransform]]


@dataclass(frozen=True, slots=True)
class ElectricalInstanceHint:
    """Explicit stable identity for one source-page electrical instance.

    Use this only when the source itself does not expose a stable semantic/native
    identifier. Coordinates locate the recognized source instance; ``identity_key``
    is the caller-owned stable semantic anchor used for canonical identity.
    """

    identity_key: str
    page: int
    entity_kind: str
    canonical_type: str
    x_pt: float
    y_pt: float
    tag: str | None = None
    source_element_id: str | None = None
    confidence: float = 1.0
    note: str = "explicit electrical instance hint"

    def __post_init__(self) -> None:
        if not self.identity_key.strip():
            raise ElectricalPdfError("instance hint identity_key is required")
        if self.page < 1:
            raise ElectricalPdfError("instance hint page is 1-based")
        if self.entity_kind not in {"device", "equipment"}:
            raise ElectricalPdfError("instance hint entity_kind must be device or equipment")
        if not self.canonical_type.strip():
            raise ElectricalPdfError("instance hint canonical_type is required")
        if not math.isfinite(float(self.x_pt)) or not math.isfinite(float(self.y_pt)):
            raise ElectricalPdfError("instance hint coordinates must be finite")
        if self.tag is not None and not self.tag.strip():
            raise ElectricalPdfError("instance hint tag cannot be blank")
        if self.source_element_id is not None and not self.source_element_id.strip():
            raise ElectricalPdfError("instance hint source_element_id cannot be blank")
        if not 0.0 <= self.confidence <= 1.0:
            raise ElectricalPdfError("instance hint confidence must be between 0 and 1")


@dataclass(frozen=True, slots=True)
class SymbolRule:
    pattern: str
    entity_kind: str
    canonical_type: str
    confidence: float

    def __post_init__(self) -> None:
        if self.entity_kind not in {"device", "equipment"}:
            raise ElectricalPdfError("symbol rule entity_kind must be device or equipment")
        if not 0.0 <= self.confidence <= 1.0:
            raise ElectricalPdfError("symbol rule confidence must be between 0 and 1")


DEFAULT_SYMBOL_RULES: tuple[SymbolRule, ...] = (
    # Homerun arrow legend rows ("HOMERUN TO PANEL") are wiring notation, not panelboards.
    SymbolRule(
        r"^(?!.*\bHOME\s*RUNS?\b).*\b(?:PANEL|PANELBOARDS?|PNL)\b",
        "equipment",
        "panelboard",
        0.98,
    ),
    SymbolRule(r"\b(?:SWB|SWBD|SWGR|SWITCHBOARD|SWITCHGEAR)\b", "equipment", "switchboard", 0.97),
    SymbolRule(r"\b(?:XFMR|TRANSFORMER)\b", "equipment", "transformer", 0.97),
    SymbolRule(
        r"\b(?:AUTOMATIC|MANUAL)?\s*TRANSFER\s+SWITCH(?:ES)?\b",
        "equipment",
        "transfer_switch",
        0.96,
    ),
    SymbolRule(
        r"^(?!.*\b(?:PANEL|PANELBOARDS?|PNL|SWITCHBOARD|SWBD|TRANSFER\s+SWITCH)\b)"
        r".*\bGENERATORS?\b",
        "equipment",
        "generator",
        0.96,
    ),
    SymbolRule(
        r"\bCOMBINATION\s+MOTOR\s+STARTER\s*/\s*DISCONNECT\b",
        "equipment",
        "motor_starter",
        0.98,
    ),
    SymbolRule(
        r"\b(?:(?:MOTOR|EQUIPMENT|MAGNETIC)\s+|COMBINATION(?:\s+BREAKER\s*/\s*|\s+))STARTERS?\b",
        "equipment",
        "motor_starter",
        0.94,
    ),
    SymbolRule(
        r"^(?!.*\b(?:STARTERS?|DISCONNECTS?|CONTROL\s+CENTER|MCC|PANEL|PANELBOARDS?|PNL|SWITCHBOARD|SWBD)\b)"
        r".*\bMOTORS?\b",
        "equipment",
        "motor",
        0.94,
    ),
    SymbolRule(
        r"^(?!.*\b(?:COMBINATION|STARTERS?|PANEL|PANELBOARDS?|PNL|SWITCHBOARD|SWBD)\b)"
        r".*\b(?:CIRCUIT|MAIN|FEEDER|BRANCH|FUSED|MOLDED\s+CASE)\s+BREAKERS?\b",
        "equipment",
        "breaker",
        0.94,
    ),
    SymbolRule(
        r"^(?!.*\b(?:BREAKER|BREAKERS|DISCONNECT|SWITCH|PANEL|PANELBOARDS?|PNL|SWITCHBOARD|SWBD)\b)"
        r".*\bFUSES?\b",
        "equipment",
        "fuse",
        0.94,
    ),
    SymbolRule(
        r"\b(?:GROUND(?:ING)?\s+(?:ROD|ELECTRODE)S?|EARTH\s+GROUND)\b",
        "equipment",
        "ground_electrode",
        0.94,
    ),
    SymbolRule(
        r"\b(?:METER[\s/-]+MAIN|MAIN[\s/-]+METER|COMBINATION\s+METER)\b",
        "equipment",
        "meter_main",
        0.96,
    ),
    SymbolRule(
        r"^(?!.*\b(?:METER[\s/-]+MAIN|MAIN[\s/-]+METER|COMBINATION\s+METER|PANEL|PANELBOARDS?|PNL|SWITCHBOARD|SWBD)\b)"
        r".*\b(?:UTILITY\s+|ELECTRIC(?:AL)?\s+|POWER\s+|KWH\s+|SUB)?METERS?\b",
        "equipment",
        "meter",
        0.94,
    ),
    SymbolRule(
        r"\bNEUTRAL\s+(?:BUS|BAR)S?\b",
        "equipment",
        "neutral_bus",
        0.94,
    ),
    SymbolRule(
        r"\bGROUND(?:ING)?\s+(?:BUS|BAR)S?\b",
        "equipment",
        "ground_bus",
        0.94,
    ),
    SymbolRule(r"\b(?:EVSE|EVCS|CHARGER|(?:ELECTRIC\s+VEHICLE|EV)\s+CHARGING(?:\s+STATION)?)[A-Z0-9]*\b", "device", "evse", 0.98),
    SymbolRule(
        r"^(?!.*\bCOMBINATION\b)"
        r"(?!.*\bDOUBLE\s+DUPLEX\b)"
        r"(?!.*\bDUPLEX\s+(?:TELE(?:PHONE|COM)?|VOICE|DATA|TELE\s*/\s*DATA)\s+(?:OUTLETS?|RECEPTACLES?|JACKS?)\b)"
        r".*\bDUPLEX\b.*\b(?:(?:ELECTRICAL\s+)?OUTLETS?|RECEPTACLES?)\b",
        "device",
        "receptacle_duplex",
        1.0,
    ),
    SymbolRule(
        r"^(?!.*\bCOMBINATION\b)"
        r"(?!.*\b(?:DOUBLE\s+DUPLEX|QUADRUPLEX|QUADRUPLE|QUAD|FOURPLEX|FOUR-PLEX)\s+(?:TELE(?:PHONE|COM)?|VOICE|DATA|TELE\s*/\s*DATA)\s+(?:OUTLETS?|RECEPTACLES?|JACKS?)\b)"
        r".*\b(?:DOUBLE\s+DUPLEX|QUADRUPLEX|QUADRUPLE|QUAD|FOURPLEX|FOUR-PLEX)\b"
        r".*\b(?:(?:ELECTRICAL\s+)?OUTLETS?|RECEPTACLES?)\b",
        "device",
        "receptacle_quad",
        1.0,
    ),
    SymbolRule(
        r"^(?!.*\bCOMBINATION\b).*\b(?:TELEPHONE|TELE\s*/\s*DATA|TELE/DATA|DATA)\b.*\bOUTLETS?\b",
        "device",
        "data_outlet",
        1.0,
    ),
    SymbolRule(
        r"\bCOMBINATION\b.*\b(?:OUTLETS?|RECEPTACLES?)\b",
        "device",
        "combination_outlet",
        1.0,
    ),
    SymbolRule(
        r"\b(?:ELECTRICAL|POWER)(?:\s+(?:IN-?FEED|FEED))?\s+(?:J-?BOX|JUNCTION\s+BOX)\b",
        "device",
        "junction_box_power",
        1.0,
    ),
    SymbolRule(
        r"\b(?:TELE(?:PHONE)?(?:\s*/\s*|\s+AND/OR\s+|\s+AND\s+)?DATA|DATA)\s+(?:J-?BOX|JUNCTION\s+BOX)\b",
        "device",
        "junction_box_data",
        1.0,
    ),
    SymbolRule(
        r"\b(?:CARD\s+READER|ELECTRIC\s+LOCK\s+RELEASE|ACCESS\s+CONTROL)\b",
        "device",
        "access_control_device",
        1.0,
    ),
    SymbolRule(
        r"\bSECURITY\s+ALARM\s+(?:(?:(?:PASSIVE\s+INFRARED|DUAL\s+TECHNOLOGY|ULTRASONIC)\s+)?MOTION\s+SENSORS?|DOOR\s+CONTACTS?|PANIC\s+BUTTONS?|KEY\s*PADS?|GLASS\s+BREAK(?:\s+(?:INDICATORS?|SENSORS?|DETECTORS?))?)\b",
        "device",
        "access_control_device",
        0.96,
    ),
    SymbolRule(
        r"^(?!.*\bCOMBINATION\b).*\b(?:CABLE\s+T\.?\s*V\.?|CATV|TELEVISION|T\.?V\.?)(?=\s|$|[,.;:/)-]).*\bOUTLETS?\b",
        "device",
        "catv_outlet",
        1.0,
    ),
    SymbolRule(
        r"^(?!.*\bCOMBINATION\b).*\bCAT\s*-?\s*[56]E?\b.*\b(?:OUTLET|HOOK-?UP|JACK|DROP)\b",
        "device",
        "data_outlet",
        1.0,
    ),
    SymbolRule(
        r"\bSPECIAL\s+PURPOSE\s+(?:OUTLET|RECEPTACLE)\b",
        "device",
        "special_purpose_outlet",
        0.98,
    ),
    SymbolRule(
        r"^(?!.*\bCOMBINATION\b).*\bMICROPHONE\s+(?:OUTLETS?|JACKS?|RECEPTACLES?)\b",
        "device",
        "special_purpose_outlet",
        0.95,
    ),
    SymbolRule(
        r"\b(?:MULTI[-\s]?OUTLET\s+ASSEMBL(?:Y|IES)|PLUGMOLD)\b",
        "device",
        "receptacle",
        0.95,
    ),
    SymbolRule(
        r"^(?!.*\b(?:PANEL|PANELBOARDS?|PNL|SWITCHBOARD|SWBD|TRANSFORMER|XFMR)\b).*\bTERMINAL\s+CABINETS?\b",
        "device",
        "junction_box",
        0.92,
    ),
    # A bare TELEPHONE legend row is the telephone outlet; the telephone
    # junction-box rule above keeps precedence for junction boxes. Longer
    # telephone words name backboards, terminal boards and cabinets, so the
    # outlet rule is anchored to jack/outlet wording or a row-alone label.
    SymbolRule(
        r"^(?!.*\b(?:COMBINATION|BACKBOARD|BOARD|CABINET|RACK|CONDUIT|PANEL|STATION|CONTROL)\b)"
        r".*\bTELEPHONE\b.*\b(?:OUTLETS?|JACKS?|RECEPTACLES?|DROPS?)\b",
        "device",
        "data_outlet",
        0.95,
    ),
    SymbolRule(r"^\s*TELEPHONE\s*$", "device", "data_outlet", 0.95),
    # FIRE ALARM speakers are notification appliances, and a volume control
    # is not the speaker device itself.
    SymbolRule(
        r"^(?!.*\b(?:FIRE\s+ALARM|STATION|PANEL|RACK|BOARD|CABINET)\b)"
        r"(?!.*\b(?<!INDICATES\s)(?<!DENOTES\s)VOLUME\b)"
        r"(?!.*\b(?<!VOLUME\s)CONTROL\b)"
        r".*\bSPEAKER\b",
        "device",
        "speaker",
        0.95,
    ),
    # Duct smoke detectors are mechanical-duct devices that electrical legends
    # frequently claim ("FURNISHED BY M, WIRED BY E"). They are listed before
    # the generic smoke rows so a duct detector is never typed as a room smoke
    # alarm; cross-discipline reading is gated by electrical_scope_types.
    SymbolRule(
        r"\bDUCT\s+(?:SMOKE\s+)?DETECTOR\b|\bDSD\b",
        "device",
        "duct_smoke_detector",
        0.95,
    ),
    SymbolRule(
        r"\bSMOKE\s*/\s*(?:CARBON\s+)?MONOXIDE\b",
        "device",
        "smoke_co_alarm",
        0.95,
    ),
    SymbolRule(r"\bSMOKE\s+ALARM\b", "device", "smoke_alarm", 0.95),
    SymbolRule(
        r"^(?!.*\bDUCT\b).*\bSMOKE\s+DETECTORS?\b",
        "device",
        "smoke_detector",
        0.95,
    ),
    SymbolRule(r"\bHEAT\s+DETECTOR\b", "device", "heat_detector", 0.95),
    SymbolRule(
        r"\b(?:CEILING|PADDLE)\s+FANS?\b",
        "device",
        "ceiling_fan",
        0.95,
    ),
    SymbolRule(
        r"\b(?:PHOTO\s*CELLS?|PHOTO\s*SENSORS?|DAYLIGHT\s+SENSORS?)\b",
        "device",
        "daylight_sensor",
        0.95,
    ),
    SymbolRule(
        r"\bHORN\s*/?\s*STROBES?\b",
        "device",
        "horn_strobe",
        0.95,
    ),
    SymbolRule(
        r"\b(?:WIRELESS|WI-?FI)\s+ACCESS\s+POINTS?\b",
        "device",
        "wap",
        0.95,
    ),
    # The generic receptacle yields to the specific duplex and quad rules, and
    # "RECESSED" is not a receptacle abbreviation.
    SymbolRule(
        r"^(?!.*\bCOMBINATION\b)"
        r"(?!.*\bSPECIAL\s+PURPOSE\s+(?:OUTLETS?|RECEPTACLES?)\b)"
        r"(?!.*\b(?:DOUBLE\s+DUPLEX|DUPLEX|QUADRUPLEX|QUADRUPLE|QUAD|FOURPLEX|FOUR-PLEX)\b.*\b(?:(?:ELECTRICAL\s+)?OUTLETS?|RECEPTACLES?)\b)"
        r".*\b(?:GFCI|GFI|RECEPTACLE|RECEPT|DUPLEX|REC(?!ESS))[A-Z0-9]*\b",
        "device",
        "receptacle",
        0.94,
    ),
    SymbolRule(r"^(?!.*\b(?:ELECTRICAL|POWER|DATA|TELE|TELEPHONE)\b.*\b(?:JBOX|J-?BOX|JUNCTION\s+BOX)\b).*\b(?:(?:JBOX|J-?BOX|JB)[A-Z0-9]*|JUNCTION\s+BOX)\b", "device", "junction_box", 0.94),
    SymbolRule(r"\bEXIT\s+(?:SIGNAGE|SIGNS?|LIGHTS?|FIXTURES?)\b", "device", "exit_sign", 0.95),
    # Exit signs and exit lights (including exit/emergency light combos) classify as exit_sign.
    SymbolRule(
        r"^(?!.*\bEXIT\s+(?:SIGNAGE|SIGNS?|LIGHTS?|FIXTURES?)\b)"
        r".*\b(?:LUMINAIRES?|LIGHTS?|LTG|FIXTURES?|SCONCES?|FLOODLIGHTS?|DOWNLIGHTS?|TROFFERS?)\b",
        "device",
        "luminaire",
        0.91,
    ),
    # A pendant control station is not a luminaire.
    SymbolRule(
        r"^(?!.*\b(?:STATION|CONTROL|MOUNTED|PANEL|RACK|BOARD|CABINET)\b)"
        r".*\bPENDANT\b",
        "device",
        "luminaire",
        0.91,
    ),
    SymbolRule(
        r"\b(?:OCCUPANCY|VACANCY)\s+SEN(?:S)?ORS?\b",
        "device",
        "occupancy_sensor",
        0.96,
    ),
    SymbolRule(
        r"^(?!.*\b(?:PANEL|PANELBOARDS?|PNL|SWITCHBOARD|SWBD)\b).*\b(?:EMERGENCY\s+POWER\s+OFF|EPO)\s+(?:STATION|SWITCH|BUTTON|PUSHBUTTON)S?\b",
        "device",
        "disconnect",
        0.96,
    ),
    SymbolRule(
        r"^(?!.*\bCOMBINATION\s+MOTOR\s+STARTER\s*/\s*DISCONNECT\b).*\b(?:DISCONNECT|DISC)\b",
        "device",
        "disconnect",
        0.92,
    ),
    SymbolRule(r"(?:\bSWITCH\b|(?<![A-Z0-9-])SW(?![A-Z0-9-]))", "device", "switch", 0.75),
    # Dimmer racks, panels, and motion-sensing controls are not plain switch legend rows.
    SymbolRule(
        r"^(?!.*\b(?:RACK|PANEL|BOARD|CABINET|CONTROL|STATION)\b)"
        r"(?!.*\b(?:OCCUPANCY|VACANCY)\s+SEN(?:S)?ORS?\b)"
        r".*\b(?:TOGGLE|DIMMER)\b",
        "device",
        "switch",
        0.9,
    ),
    # Bare "SW" is intentionally ambiguous without a legend.
    SymbolRule(r"(?<![A-Z0-9-])SW(?![A-Z0-9-])", "equipment", "switchboard", 0.75),
)


@dataclass(slots=True)
class _EntityCandidate:
    key: str
    entity_kind: str
    canonical_type: str
    tag: str | None
    identity_key: str | None
    page: int
    x_pt: float
    y_pt: float
    confidence: float
    primary_method: str
    source_element_ids: list[str] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    symbol_names: list[str] = field(default_factory=list)
    provenance: list[Provenance] = field(default_factory=list)
    shape_recognition: dict[str, Any] | None = None
    annotation_recognition: dict[str, Any] | None = None
    lighting_recognition: dict[str, Any] | None = None
    # Set only when the caller's page_type_filters kept this candidate from a
    # non-electrical sheet; records the printed sheet id (or page number).
    cross_discipline_sheet: str | None = None

    def merge_source(
        self,
        *,
        element_id: str,
        text: str | None,
        symbol_name: str | None,
        x_pt: float,
        y_pt: float,
        confidence: float,
        provenance: Provenance,
        method: str,
    ) -> None:
        if element_id not in self.source_element_ids:
            self.source_element_ids.append(element_id)
            self.provenance.append(provenance)
        if text and text not in self.texts:
            self.texts.append(text)
        if symbol_name and symbol_name not in self.symbol_names:
            self.symbol_names.append(symbol_name)
        if confidence > self.confidence:
            self.confidence = confidence
            if self.shape_recognition is None or method == "pdf-legend-shape-match":
                self.x_pt = x_pt
                self.y_pt = y_pt
                self.primary_method = method


@dataclass(frozen=True, slots=True)
class _VectorCluster:
    page: int
    vectors: tuple[PdfVectorPathObservation, ...]
    bbox_pt: tuple[float, float, float, float]
    center_pt: tuple[float, float]
    shape_signature: str
    geometry_key: str
    stripped_text_tags: tuple[str, ...] = ()
    cleanup_actions: tuple[str, ...] = ()
    excluded_source_element_ids: tuple[str, ...] = ()

    @property
    def source_element_ids(self) -> tuple[str, ...]:
        return tuple(sorted(vector.element_id for vector in self.vectors))


@dataclass(frozen=True, slots=True)
class _LegendRow:
    cluster: _VectorCluster
    label: PdfTextObservation
    classification: tuple[str, str, float] | None
    classification_candidates: tuple[Mapping[str, Any], ...]
    orientation: int
    horizontal_gap_pt: float
    label_source_element_ids: tuple[str, ...] = ()
    # The wrapped source lines of a multi-line label, first line first.
    label_lines: tuple[PdfTextObservation, ...] = ()


@dataclass(frozen=True, slots=True)
class _LegendRegion:
    page: int
    method: str
    rows: tuple[_LegendRow, ...]
    heading: PdfTextObservation | None
    confidence: float
    header_element_ids: tuple[str, ...] = ()
    table_bbox_pt: tuple[float, float, float, float] | None = None
    frame_provenance: tuple[Mapping[str, Any], ...] = ()
    legend_frame: Mapping[str, Any] | None = None
    # Rows dropped with a rejected section inside the frame. They are no
    # legend rows, but their glyphs stay frame samples: never field devices.
    dropped_rows: tuple[_LegendRow, ...] = ()


@dataclass(frozen=True, slots=True)
class _PageFrameDetection:
    bbox_pt: tuple[float, float, float, float]
    method: str


@dataclass(frozen=True, slots=True)
class _LegendReference:
    page: int
    source_element_id: str
    text: str
    target_alias: str
    legend_page: int


@dataclass(frozen=True, slots=True)
class _LegendEntry:
    entity_kind: str
    canonical_type: str
    confidence: float
    prototype: _VectorCluster
    label: PdfTextObservation
    region: _LegendRegion
    label_source_element_ids: tuple[str, ...] = ()
    interior_code: str | None = None


@dataclass(frozen=True, slots=True)
class _LightingScheduleRow:
    page: int
    tag: str
    fields: Mapping[str, str]
    source_element_ids: tuple[str, ...]
    source_texts: tuple[str, ...]
    cell_evidence: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class _LightingLegendEntry:
    page: int
    tag: str
    prototype: _VectorCluster
    label: PdfTextObservation
    heading: PdfTextObservation
    confidence: float


def _validate_source_observation(element_id: str, page: int, x_pt: float, y_pt: float) -> None:
    if not element_id:
        raise ElectricalPdfError("source element_id is required")
    if page < 1:
        raise ElectricalPdfError("source page is 1-based")
    for label, value in (("x_pt", x_pt), ("y_pt", y_pt)):
        if not math.isfinite(float(value)):
            raise ElectricalPdfError(f"{label} must be finite")


def _clean_pdf_string(value: Any) -> str | None:
    if value is None:
        return None
    try:
        value = value.get_object()
    except AttributeError:
        pass
    text = str(value).strip()
    return text or None


def _transform_text_point(cm: Sequence[float], tm: Sequence[float]) -> tuple[float, float]:
    # PDF text position transformed through the current graphics matrix.
    x = float(cm[0]) * float(tm[4]) + float(cm[2]) * float(tm[5]) + float(cm[4])
    y = float(cm[1]) * float(tm[4]) + float(cm[3]) * float(tm[5]) + float(cm[5])
    return x, y


def _compose_pdf_matrices(outer: Sequence[float], inner: Sequence[float]) -> tuple[float, ...]:
    """Apply inner first, then outer, using PDF six-coefficient matrices."""
    a, b, c, d, e, f = (float(v) for v in outer)
    g, h, i, j, k, l = (float(v) for v in inner)
    return (a*g+c*h, b*g+d*h, a*i+c*j, b*i+d*j, a*k+c*l+e, b*k+d*l+f)


def _rendered_font_size(
    font_size: float | None,
    cm: Sequence[float],
    tm: Sequence[float],
) -> float | None:
    """Font size as drawn on the page, not the raw ``Tf`` operand.

    CAD exports often set a large ``Tf`` size and shrink it with the text
    matrix (or the reverse). The drawn glyph height is the ``Tf`` size times the
    length of the text-space y axis after the text and graphics matrices. A
    negative ``Tf`` mirrors the glyphs but still draws them at its magnitude.
    """

    if font_size is None:
        return None
    size = abs(float(font_size))
    # Text-space y axis (0, 1) through Tm, then through the CTM.
    tx = float(tm[2])
    ty = float(tm[3])
    x = float(cm[0]) * tx + float(cm[2]) * ty
    y = float(cm[1]) * tx + float(cm[3]) * ty
    scale = math.hypot(x, y)
    if not math.isfinite(scale) or scale <= 0.0:
        return size
    return size * scale


def _transform_graphics_point(
    cm: Sequence[float],
    x: float,
    y: float,
) -> tuple[float, float]:
    return (
        float(cm[0]) * float(x) + float(cm[2]) * float(y) + float(cm[4]),
        float(cm[1]) * float(x) + float(cm[3]) * float(y) + float(cm[5]),
    )


_BEZIER_FLATTEN_STEPS = 8


def _flatten_cubic_bezier(
    start: tuple[float, float],
    control_1: tuple[float, float],
    control_2: tuple[float, float],
    end: tuple[float, float],
) -> tuple[tuple[float, float], ...]:
    """Return deterministic polyline samples for one cubic Bézier segment.

    The source curve controls are retained separately in observation metadata.
    The fixed subdivision count avoids extraction-order or tolerance-dependent
    geometry while preserving the non-linear shape for downstream inspection.
    """

    samples: list[tuple[float, float]] = []
    for index in range(1, _BEZIER_FLATTEN_STEPS + 1):
        t = index / _BEZIER_FLATTEN_STEPS
        inverse = 1.0 - t
        samples.append(
            (
                inverse**3 * start[0]
                + 3.0 * inverse**2 * t * control_1[0]
                + 3.0 * inverse * t**2 * control_2[0]
                + t**3 * end[0],
                inverse**3 * start[1]
                + 3.0 * inverse**2 * t * control_1[1]
                + 3.0 * inverse * t**2 * control_2[1]
                + t**3 * end[1],
            )
        )
    return tuple(samples)


_STROKING_PAINT_OPERATORS = frozenset({b"S", b"s", b"B", b"B*", b"b", b"b*"})
_FILLING_PAINT_OPERATORS = frozenset({b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"})


class _VectorPaintState(NamedTuple):
    """Colour, alpha, and line-width graphics state of one content stream.

    Saved by ``q`` and restored by ``Q`` and around form XObjects. A colour of
    None is a pattern or otherwise uninterpretable colour; the corresponding
    metadata key is omitted rather than guessed.
    """

    stroke_alpha: float
    fill_alpha: float
    stroke_color: tuple[float, ...] | None
    fill_color: tuple[float, ...] | None
    line_width: float | None
    branch_style_supported: bool


# PDF default graphics state: DeviceGray black in both colour slots and a
# 1 pt line width.
_INITIAL_PAINT_STATE = _VectorPaintState(
    stroke_alpha=1.0,
    fill_alpha=1.0,
    stroke_color=(0.0,),
    fill_color=(0.0,),
    line_width=1.0,
    branch_style_supported=True,
)


def _initial_color(space: str) -> tuple[float, ...] | None:
    """The initial colour of a device colour space, None when unknowable."""

    return {
        "/DeviceGray": (0.0,),
        "/DeviceRGB": (0.0, 0.0, 0.0),
        "/DeviceCMYK": (0.0, 0.0, 0.0, 0.0),
    }.get(space)


def _color_components(operands: Sequence[Any]) -> tuple[float, ...] | None:
    """Numeric colour components of sc/SC/scn/SCN, None for patterns.

    A name or indirect operand paints a pattern, and a malformed component
    count stays unknown; both omit the colour metadata instead of guessing.
    """

    values: list[float] = []
    for operand in operands:
        if isinstance(operand, bool) or not isinstance(operand, (int, float)):
            return None
        value = float(operand)
        if not math.isfinite(value):
            return None
        values.append(value)
    return tuple(values) if values else None


def _displayed_line_width_pt(
    width: float | None,
    cm: Sequence[float],
) -> float | None:
    """Line width in displayed points: user-space width under the CTM.

    The CTM scales a stroke by sqrt(|det|), the uniform-equivalent factor for
    rotations and uniform scaling. Rounded to 4 decimals like the architecture
    line widths.
    """

    if width is None:
        return None
    try:
        determinant = float(cm[0]) * float(cm[3]) - float(cm[1]) * float(cm[2])
    except (TypeError, ValueError, IndexError):
        return None
    if not math.isfinite(determinant):
        return None
    return round(width * math.sqrt(abs(determinant)), 4)


# Style keys recorded on observations for the shape-class groundwork. They are
# recognition input only: provenance mirrors of source metadata must not carry
# them, so every model output stays byte-identical to before.
_VECTOR_STYLE_METADATA_KEYS = frozenset({"stroke_gray", "fill_gray", "line_width_pt", "branch_style_supported"})


def _provenance_vector_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """The observation metadata mirrored into provenance attributes.

    The stroke/fill gray and line width groundwork keys stay observation-only
    and are dropped here.
    """

    filtered = {
        key: value
        for key, value in metadata.items()
        if key not in _VECTOR_STYLE_METADATA_KEYS
    }
    return {"metadata": filtered} if filtered else {}


def _resolved_pdf_object(value: Any) -> Any:
    try:
        return value.get_object()
    except AttributeError:
        return value


def _ext_gstate_alpha(
    resources: Any,
    name: str,
) -> tuple[float | None, float | None]:
    """Stroke (/CA) and fill (/ca) constant alpha of one named graphics state.

    A value the state does not set, or cannot be read, is None and leaves the
    current alpha unchanged.
    """

    if not isinstance(resources, Mapping):
        return None, None
    states = _resolved_pdf_object(resources.get("/ExtGState"))
    if not isinstance(states, Mapping):
        return None, None
    state = _resolved_pdf_object(states.get(name))
    if not isinstance(state, Mapping):
        return None, None

    def alpha(key: str) -> float | None:
        raw = state.get(key)
        if raw is None:
            return None
        try:
            value = float(_resolved_pdf_object(raw))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        return min(1.0, max(0.0, value))

    return alpha("/CA"), alpha("/ca")


def _form_xobject_resources(resources: Any, name: str) -> Any | None:
    """The resources a named form XObject paints with, or None for no form."""

    if not isinstance(resources, Mapping):
        return None
    xobjects = _resolved_pdf_object(resources.get("/XObject"))
    if not isinstance(xobjects, Mapping):
        return None
    xobject = _resolved_pdf_object(xobjects.get(name))
    if not isinstance(xobject, Mapping) or str(xobject.get("/Subtype")) != "/Form":
        return None
    own = _resolved_pdf_object(xobject.get("/Resources"))
    return own if isinstance(own, Mapping) else resources


def _make_page_visitors(
    *,
    page_number: int,
    form_names: frozenset[str],
    display_transform: PdfPageDisplayTransform,
    texts: list[PdfTextObservation],
    symbols: list[PdfSymbolObservation],
    vectors: list[PdfVectorPathObservation],
    resources: Any = None,
    branch_text_visibility: dict | None = None,
    extraction_errors: list[str] | None = None,
):
    text_counter = 0
    operator_counter = 0
    vector_counter = 0
    current_points: list[tuple[float, float]] = []
    current_curve_commands: list[dict[str, Any]] = []
    current_closed = False
    current_supported = True
    pending_subpaths: list[
        tuple[
            tuple[tuple[float, float], ...],
            bool,
            bool,
            tuple[dict[str, Any], ...],
        ]
    ] = []
    # Paint graphics state: ExtGState constant alpha (/CA, /ca), the stroking
    # and non-stroking colour, and the line width in user-space points. Saved
    # by q/Q and around each form XObject, which paints with its own resources.
    #
    # Colour operators handled: g/G (DeviceGray), rg/RG (DeviceRGB), k/K
    # (DeviceCMYK), cs/CS (colour-space switch; the colour resets to that
    # space's initial value), and sc/SC/scn/SCN (numeric components; a name or
    # indirect operand is a pattern and stays unknown). w sets the line width.
    # A gs is honoured for /CA and /ca only; its /LW line width is not tracked.
    paint_state = _INITIAL_PAINT_STATE
    state_stack: list[_VectorPaintState] = []
    resource_stack: list[Any] = [_resolved_pdf_object(resources)]
    form_frames: list[tuple[bool, _VectorPaintState, int]] = []
    # pypdf recursively reports Form contents in a fresh local CTM, without
    # either the caller CTM or the Form /Matrix. Activate the enclosing map
    # only at the first recursive operator: pypdf flushes caller text after
    # the Do-before callback and before entering that recursive stream.
    form_coordinates: list[dict[str, Any] | None] = []

    def page_matrix(local):
        for frame in reversed(form_coordinates):
            if frame is not None and frame["active"]:
                return _compose_pdf_matrices(frame["matrix"], local)
        return local

    text_shows_in_object = 0
    text_object_active = False
    text_font_ready = False
    text_position_ready = False

    # This is an admission subset, not a list of known invisible cases. Any
    # operation outside this plain page-level stroke/text grammar is unknown
    # to the source-evidence producer even though legacy extraction continues.
    plain_operators = frozenset({b"q", b"Q", b"cm", b"w", b"G", b"g",
        b"BT", b"ET", b"Tf", b"Tm", b"Td", b"Tj", b"Tr", b"Tz", b"Ts", b"Tc", b"Tw",
        b"m", b"l", b"c", b"v", b"y", b"re", b"h", b"S", b"s", b"n"})

    def finite_numbers(values, count):
        try:
            return len(values) == count and all(not isinstance(v, bool)
                and isinstance(v, (int, float)) and math.isfinite(v) for v in values)
        except OverflowError:
            return False

    def supported_matrix(values):
        if not finite_numbers(values, 6):
            return False
        x_scale, y_scale = math.hypot(*values[:2]), math.hypot(*values[2:4])
        return (math.isfinite(x_scale) and math.isfinite(y_scale) and x_scale > 0 and y_scale > 0
            and math.isclose(x_scale, y_scale, rel_tol=1e-9, abs_tol=1e-12)
            and math.isclose((values[0]/x_scale)*(values[2]/y_scale)
                + (values[1]/x_scale)*(values[3]/y_scale), 0., abs_tol=1e-12))

    def supported_plain_operation(operator, operands):
        if operator not in plain_operators:
            return False
        if operator in {b"cm", b"Tm"}:
            return supported_matrix(operands)
        counts = {b"m": 2, b"l": 2, b"c": 6, b"v": 4, b"y": 4, b"re": 4, b"Td": 2}
        if operator in counts:
            return finite_numbers(operands, counts[operator])
        if operator in {b"G", b"g", b"Tr", b"Tc", b"Tw", b"Ts", b"Tz"}:
            return finite_numbers(operands, 1) and operands[0] == (100 if operator == b"Tz" else 0)
        if operator == b"w":
            return finite_numbers(operands, 1) and operands[0] > 0
        if operator == b"Tf":
            return len(operands) == 2 and isinstance(operands[0], str) and finite_numbers(operands[1:], 1) and operands[1] > 0
        if operator == b"Tj":
            if len(operands) != 1 or not isinstance(operands[0], (str, bytes)):
                return False
            try:
                literal = operands[0].decode("ascii") if isinstance(operands[0], bytes) else operands[0]
            except UnicodeDecodeError:
                return False
            return (literal == " ".join(literal.split())
                and all(32 <= ord(char) <= 126 for char in literal))
        return not operands

    def supported_text_transform(cm, tm, font_size):
        if (not supported_matrix(cm) or not supported_matrix(tm)
                or not finite_numbers((font_size,), 1) or font_size <= 0):
            return False
        origin, x_axis, y_axis = [display_transform.apply(*_transform_graphics_point(cm, x, y))
            for x, y in ((tm[4], tm[5]), (tm[4] + tm[0], tm[5] + tm[1]),
                         (tm[4] + tm[2], tm[5] + tm[3]))]
        dx, dy = x_axis[0] - origin[0], y_axis[1] - origin[1]
        return (math.isfinite(dx) and math.isfinite(dy) and dx > 0 and dy > 0
            and math.isfinite(font_size * dx) and font_size * dx > 0
            and math.isclose(dx, dy, rel_tol=1e-9, abs_tol=1e-9)
            and math.isclose(x_axis[1], origin[1], abs_tol=1e-9)
            and math.isclose(y_axis[0], origin[0], abs_tol=1e-9))

    def displayed_graphics_point(
        cm: Sequence[float],
        x: float,
        y: float,
    ) -> tuple[float, float]:
        # pypdf visitor values are absolute user space; apply() subtracts the
        # MediaBox origin before rotating.
        raw_x, raw_y = _transform_graphics_point(cm, x, y)
        return display_transform.apply(raw_x, raw_y)

    def visitor_text(
        text: str,
        cm: Sequence[float],
        tm: Sequence[float],
        font_dict: Any,
        font_size: float,
    ) -> None:
        nonlocal text_counter
        cm = page_matrix(cm)
        cleaned = " ".join(text.split())
        if not cleaned:
            return
        if branch_text_visibility is not None and (
            not isinstance(font_dict, Mapping)
            or font_dict.get("/Type") != "/Font"
            or font_dict.get("/Subtype") != "/Type1"
            or font_dict.get("/BaseFont") != "/Helvetica"
            or not set(font_dict).issubset({"/Type", "/Subtype", "/BaseFont", "/Name"})
            or not supported_text_transform(cm, tm, font_size)
            or not finite_numbers((font_size,), 1) or font_size <= 0
        ):
            branch_text_visibility["font_visibility"] = "unsupported"
        text_counter += 1
        # pypdf visitor values are absolute user space (see displayed_graphics_point).
        raw_x_pt, raw_y_pt = _transform_text_point(cm, tm)
        x_pt, y_pt = display_transform.apply(raw_x_pt, raw_y_pt)
        texts.append(
            PdfTextObservation(
                element_id=f"p{page_number}:text:{text_counter:04d}",
                page=page_number,
                text=cleaned,
                x_pt=x_pt,
                y_pt=y_pt,
                font_size_pt=_rendered_font_size(font_size, cm, tm),
            )
        )

    def finish_current() -> None:
        nonlocal current_points, current_curve_commands, current_closed, current_supported
        # Retain incomplete subpaths until the paint operator. Discarding them
        # here would hide actual paint coverage from the strict evidence gate.
        if current_points or not current_supported:
            pending_subpaths.append(
                (
                    tuple(current_points),
                    current_closed,
                    current_supported,
                    tuple(current_curve_commands),
                )
            )
        current_points = []
        current_curve_commands = []
        current_closed = False
        current_supported = True

    def clear_paths() -> None:
        nonlocal pending_subpaths
        finish_current()
        pending_subpaths = []

    def emit_paths(
        operator: bytes,
        cm: Sequence[float],
        *,
        close_subpaths: bool = False,
    ) -> None:
        nonlocal pending_subpaths, vector_counter
        finish_current()
        paint_operator = operator.decode("ascii", errors="replace")
        if not pending_subpaths and branch_text_visibility is not None:
            branch_text_visibility["unaccounted_path_paint"] = "unsupported"
        for points, closed, supported, curve_commands in pending_subpaths:
            if not supported:
                if branch_text_visibility is not None:
                    branch_text_visibility["unaccounted_path_paint"] = "unsupported"
                continue
            normalized_points: list[tuple[float, float]] = []
            for point in points:
                if (
                    normalized_points
                    and math.hypot(
                        normalized_points[-1][0] - point[0],
                        normalized_points[-1][1] - point[1],
                    )
                    <= 1e-9
                ):
                    continue
                normalized_points.append(point)
            if len(normalized_points) < 2 or (closed and len(normalized_points) < 3):
                if branch_text_visibility is not None:
                    branch_text_visibility["unaccounted_path_paint"] = "unsupported"
                continue
            vector_counter += 1
            metadata: dict[str, Any] = {"paint_operator": paint_operator}
            # The bounded branch legend producer supports only default solid,
            # opaque DeviceGray strokes. Never alias an unrecorded dash, colour
            # space, graphics-state override or line-end convention to that style.
            metadata["branch_style_supported"] = (
                paint_state.branch_style_supported
                and paint_state.stroke_color is not None
                and len(paint_state.stroke_color) == 1
                and paint_state.stroke_alpha == 1.0
                and supported_matrix(cm)
            )
            # Colour and width are recorded at the paint operator from the
            # current graphics state; a pattern or unknown colour omits the
            # key instead of guessing.
            if operator in _STROKING_PAINT_OPERATORS:
                stroke_gray = _stroke_gray(paint_state.stroke_color)
                if stroke_gray is not None:
                    metadata["stroke_gray"] = stroke_gray
                line_width_pt = _displayed_line_width_pt(paint_state.line_width, cm)
                if line_width_pt is not None:
                    metadata["line_width_pt"] = line_width_pt
            if operator in _FILLING_PAINT_OPERATORS:
                fill_gray = _stroke_gray(paint_state.fill_color)
                if fill_gray is not None:
                    metadata["fill_gray"] = fill_gray
            # Only a translucent paint is recorded; opaque paths keep their
            # metadata unchanged.
            if operator in _STROKING_PAINT_OPERATORS and paint_state.stroke_alpha < 1.0:
                metadata["stroke_alpha"] = round(paint_state.stroke_alpha, 6)
            if operator in _FILLING_PAINT_OPERATORS and paint_state.fill_alpha < 1.0:
                metadata["fill_alpha"] = round(paint_state.fill_alpha, 6)
            if curve_commands:
                metadata.update(
                    {
                        "geometry_kind": "bezier-flattened",
                        "curve_flatten_steps": _BEZIER_FLATTEN_STEPS,
                        "curve_commands": [dict(command) for command in curve_commands],
                    }
                )
            vectors.append(
                PdfVectorPathObservation(
                    element_id=f"p{page_number}:vector:{vector_counter:05d}",
                    page=page_number,
                    points_pt=tuple(normalized_points),
                    closed=closed or close_subpaths,
                    source_kind="pdf-vector-path",
                    metadata=metadata,
                )
            )
        pending_subpaths = []

    def visitor_operand_before(
        operator: bytes,
        operands: Sequence[Any],
        cm: Sequence[float],
        tm: Sequence[float],
    ) -> None:
        nonlocal operator_counter, current_points, current_curve_commands, current_closed, current_supported
        nonlocal paint_state, pending_subpaths
        nonlocal text_shows_in_object
        nonlocal text_object_active, text_font_ready, text_position_ready
        if form_coordinates and form_coordinates[-1] is not None:
            form_coordinates[-1]["active"] = True
        cm = page_matrix(cm)
        operator_counter += 1

        if operator == b"BT":
            if text_object_active and branch_text_visibility is not None:
                branch_text_visibility["text_object_grammar"] = "unsupported"
            text_object_active = True
            text_font_ready = text_position_ready = False
            text_shows_in_object = 0
        elif text_object_active:
            text_ops = {b"Tf", b"Tm", b"Td", b"Tj", b"Tr", b"Tz", b"Ts", b"Tc", b"Tw", b"ET"}
            if branch_text_visibility is not None and (
                operator not in text_ops or (text_shows_in_object and operator != b"ET")
            ):
                branch_text_visibility["text_object_grammar"] = "unsupported"
            if operator == b"Tf":
                text_font_ready = True
            if operator in {b"Tm", b"Td"}:
                text_position_ready = True
            if operator == b"Tj" and not (text_font_ready and text_position_ready) and branch_text_visibility is not None:
                branch_text_visibility["text_object_grammar"] = "unsupported"
            if operator == b"ET":
                text_object_active = False
                if text_shows_in_object != 1 and branch_text_visibility is not None:
                    branch_text_visibility["text_object_grammar"] = "unsupported"
        elif operator in {b"Tf", b"Tm", b"Td", b"Tj", b"Tr", b"Tz", b"Ts", b"Tc", b"Tw", b"ET"}:
            if branch_text_visibility is not None:
                branch_text_visibility["text_object_grammar"] = "unsupported"
        if operator in {b"Tj", b"TJ", b"'", b'"'}:
            text_shows_in_object += 1
            if branch_text_visibility is not None and text_shows_in_object > 1:
                branch_text_visibility["text_layout"] = "unsupported"

        if branch_text_visibility is not None and not supported_plain_operation(operator, operands):
            branch_text_visibility["plain_operation_subset"] = "unsupported"

        if operator == b"q":
            state_stack.append(paint_state)
            return
        if operator == b"Q":
            if state_stack:
                paint_state = state_stack.pop()
            return
        if operator == b"gs" and operands:
            new_stroke, new_fill = _ext_gstate_alpha(
                resource_stack[-1], str(operands[0])
            )
            paint_state = paint_state._replace(
                branch_style_supported=False,
                stroke_alpha=(
                    paint_state.stroke_alpha if new_stroke is None else new_stroke
                ),
                fill_alpha=paint_state.fill_alpha if new_fill is None else new_fill,
            )
            return

        if operator in {b"d", b"J", b"j", b"M", b"CS", b"SC", b"SCN", b"RG", b"K"}:
            paint_state = paint_state._replace(branch_style_supported=False)

        if operator == b"G" and operands:
            paint_state = paint_state._replace(
                stroke_color=_color_components(operands),
            )
            return
        if operator == b"g" and operands:
            paint_state = paint_state._replace(
                fill_color=_color_components(operands),
            )
            return
        if operator == b"RG" and operands:
            paint_state = paint_state._replace(
                stroke_color=_color_components(operands),
            )
            return
        if operator == b"rg" and operands:
            paint_state = paint_state._replace(
                fill_color=_color_components(operands),
            )
            return
        if operator == b"K" and operands:
            paint_state = paint_state._replace(
                stroke_color=_color_components(operands),
            )
            return
        if operator == b"k" and operands:
            paint_state = paint_state._replace(
                fill_color=_color_components(operands),
            )
            return
        if operator in {b"CS", b"cs"} and operands:
            space = str(operands[0])
            initial = _initial_color(space)
            if operator == b"CS":
                paint_state = paint_state._replace(
                    stroke_color=initial,
                )
            else:
                paint_state = paint_state._replace(
                    fill_color=initial,
                )
            return
        if operator in {b"SC", b"SCN"} and operands:
            paint_state = paint_state._replace(stroke_color=_color_components(operands))
            return
        if operator in {b"sc", b"scn"} and operands:
            paint_state = paint_state._replace(fill_color=_color_components(operands))
            return
        if operator == b"w" and operands:
            raw_width = operands[0]
            if isinstance(raw_width, bool) or not isinstance(raw_width, (int, float)):
                paint_state = paint_state._replace(line_width=None)
            else:
                width = float(raw_width)
                paint_state = paint_state._replace(
                    line_width=width if math.isfinite(width) and width >= 0.0 else None
                )
            return

        if operator == b"Do":
            if branch_text_visibility is not None and operands:
                resources = _resolved_pdf_object(resource_stack[-1])
                objects = _resolved_pdf_object(resources.get("/XObject")) if isinstance(resources, Mapping) else None
                obj = _resolved_pdf_object(objects.get(str(operands[0]))) if isinstance(objects, Mapping) else None
                if isinstance(obj, Mapping) and obj.get("/OC") is not None:
                    branch_text_visibility["optional_content"] = "unsupported"
            form_resources = (
                _form_xobject_resources(resource_stack[-1], str(operands[0]))
                if operands
                else None
            )
            frame = None
            if form_resources is not None:
                objects = _resolved_pdf_object(resource_stack[-1].get("/XObject"))
                form = _resolved_pdf_object(objects.get(str(operands[0])))
                matrix = _resolved_pdf_object(form.get("/Matrix", (1, 0, 0, 1, 0, 0)))
                try:
                    valid = len(matrix) == 6 and all(
                        not isinstance(v, bool) and isinstance(v, (int, float))
                        and math.isfinite(v) for v in matrix)
                    composed = _compose_pdf_matrices(cm, matrix) if valid else ()
                    valid = valid and all(math.isfinite(v) for v in composed)
                except (TypeError, ValueError, OverflowError):
                    valid = False
                if not valid:
                    message = "Form /Matrix must contain six finite numeric coefficients"
                    if extraction_errors is not None:
                        extraction_errors.append(message)
                    raise ElectricalPdfError(message)
                frame = {"matrix": composed, "active": False,
                         "paths": (current_points, current_curve_commands, current_closed,
                                   current_supported, pending_subpaths)}
                current_points, current_curve_commands = [], []
                current_closed, current_supported, pending_subpaths = False, True, []
                resource_stack.append(form_resources)
            # Commit linked stacks only after the complete frame is validated.
            form_frames.append((form_resources is not None, paint_state, len(state_stack)))
            form_coordinates.append(frame)

        if operator == b"Do" and operands:
            name = str(operands[0])
            if not form_names or name in form_names:
                # The Form origin includes its own matrix as well as its caller.
                symbol_cm = form_coordinates[-1]["matrix"] if form_coordinates[-1] else cm
                symbols.append(
                    PdfSymbolObservation(
                        element_id=f"p{page_number}:xobject:{operator_counter:05d}",
                        page=page_number,
                        name=name,
                        x_pt=display_transform.apply(
                            float(symbol_cm[4]), float(symbol_cm[5])
                        )[0],
                        y_pt=display_transform.apply(
                            float(symbol_cm[4]), float(symbol_cm[5])
                        )[1],
                        source_kind="form-xobject",
                    )
                )
            return

        if operator == b"m" and len(operands) >= 2:
            finish_current()
            current_points = [
                displayed_graphics_point(cm, float(operands[0]), float(operands[1]))
            ]
            return

        if operator == b"l" and len(operands) >= 2:
            if current_points:
                current_points.append(
                    displayed_graphics_point(
                        cm,
                        float(operands[0]),
                        float(operands[1]),
                    )
                )
            elif branch_text_visibility is not None:
                # For example, PDF permits continuing from a rectangle's
                # current point, but this observation lane does not retain
                # that continuation. Do not certify its missing paint bound.
                branch_text_visibility["unaccounted_path_construction"] = "unsupported"
            return

        if operator == b"re" and len(operands) >= 4:
            finish_current()
            x, y, width, height = (float(value) for value in operands[:4])
            pending_subpaths.append(
                (
                    (
                        displayed_graphics_point(cm, x, y),
                        displayed_graphics_point(cm, x + width, y),
                        displayed_graphics_point(cm, x + width, y + height),
                        displayed_graphics_point(cm, x, y + height),
                    ),
                    True,
                    True,
                    (),
                )
            )
            return

        if operator == b"h":
            current_closed = True
            return

        if operator in {b"c", b"v", b"y"}:
            if not current_points:
                current_supported = False
                return

            if operator == b"c":
                if len(operands) < 6:
                    current_supported = False
                    return
                control_1 = displayed_graphics_point(
                    cm, float(operands[0]), float(operands[1])
                )
                control_2 = displayed_graphics_point(
                    cm, float(operands[2]), float(operands[3])
                )
                end = displayed_graphics_point(
                    cm, float(operands[4]), float(operands[5])
                )
            elif operator == b"v":
                if len(operands) < 4:
                    current_supported = False
                    return
                control_1 = current_points[-1]
                control_2 = displayed_graphics_point(
                    cm, float(operands[0]), float(operands[1])
                )
                end = displayed_graphics_point(
                    cm, float(operands[2]), float(operands[3])
                )
            else:
                if len(operands) < 4:
                    current_supported = False
                    return
                control_1 = displayed_graphics_point(
                    cm, float(operands[0]), float(operands[1])
                )
                end = displayed_graphics_point(
                    cm, float(operands[2]), float(operands[3])
                )
                control_2 = end

            current_curve_commands.append(
                {
                    "operator": operator.decode("ascii"),
                    "control_points_pt": [
                        [control_1[0], control_1[1]],
                        [control_2[0], control_2[1]],
                    ],
                    "end_pt": [end[0], end[1]],
                }
            )
            current_points.extend(
                _flatten_cubic_bezier(
                    current_points[-1],
                    control_1,
                    control_2,
                    end,
                )
            )
            return

        if operator in {b"s", b"b", b"b*"}:
            current_closed = True
            emit_paths(operator, cm)
            return

        if operator in {b"S", b"B", b"B*"}:
            emit_paths(operator, cm)
            return

        if operator in {b"f", b"F", b"f*"}:
            emit_paths(operator, cm, close_subpaths=True)
            return

        if operator == b"n":
            clear_paths()

    def visitor_operand_after(
        operator: bytes,
        operands: Sequence[Any],
        cm: Sequence[float],
        tm: Sequence[float],
    ) -> None:
        nonlocal paint_state, current_points, current_curve_commands, current_closed
        nonlocal current_supported, pending_subpaths
        if operator != b"Do" or not form_frames:
            return
        is_form, saved_state, depth = form_frames.pop()
        frame = form_coordinates.pop()
        if frame is not None:
            (current_points, current_curve_commands, current_closed,
             current_supported, pending_subpaths) = frame["paths"]
        if not is_form:
            return
        # A form XObject paints inside an implicit q/Q with its own resources.
        if len(resource_stack) > 1:
            resource_stack.pop()
        paint_state = saved_state
        del state_stack[depth:]

    return visitor_text, visitor_operand_before, visitor_operand_after


def _require_supported_pypdf() -> None:
    """Do not guess Form callback semantics on unsupported parser versions."""
    from importlib.metadata import PackageNotFoundError, version
    from packaging.specifiers import SpecifierSet
    from packaging.version import InvalidVersion, Version
    try:
        installed = Version(version("pypdf"))
    except (PackageNotFoundError, InvalidVersion) as exc:
        raise ElectricalPdfError("cannot verify pypdf version; electrical extraction requires pypdf>=6.21,<7") from exc
    if not SpecifierSet(">=6.21,<7").contains(installed, prereleases=False):
        raise ElectricalPdfError("electrical extraction requires pypdf>=6.21,<7 for Form callbacks; found " + str(installed))


def extract_pdf(path: str | Path, *, source_id: str | None = None) -> PdfElectricalDocument:
    """Extract deterministic observations in each page's displayed orientation.

    pypdf visitor callbacks expose raw PDF user-space coordinates and do not
    apply the page /Rotate entry. Extraction normalizes text, symbols, vector
    geometry, and annotation positions into displayed, bottom-origin page space
    before downstream electrical recognition sees them.
    """

    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - packaging guard
        raise ElectricalPdfError("pypdf is required for PDF extraction") from exc

    _require_supported_pypdf()
    pdf_path = Path(path)
    payload = pdf_path.read_bytes()
    resolved_source_id = source_id or f"sha256:{hashlib.sha256(payload).hexdigest()}"

    try:
        reader = PdfReader(pdf_path)
    except Exception as exc:
        raise ElectricalPdfError(f"failed to read PDF: {exc}") from exc

    if reader.is_encrypted:
        try:
            unlocked = reader.decrypt("")
        except Exception as exc:
            raise ElectricalPdfError("encrypted PDF could not be opened") from exc
        if not unlocked:
            raise ElectricalPdfError("encrypted PDF requires a password")

    texts: list[PdfTextObservation] = []
    symbols: list[PdfSymbolObservation] = []
    vectors: list[PdfVectorPathObservation] = []
    page_provenance: dict[int, dict[str, float | int | str]] = {}

    for page_number, page in enumerate(reader.pages, start=1):
        try:
            display_transform = page_display_transform(page)
        except ValueError as exc:
            raise ElectricalPdfError(
                f"failed to normalize page {page_number} display orientation: {exc}"
            ) from exc
        page_provenance[page_number] = display_transform.provenance_attributes()

        resources = page.get("/Resources")
        if resources is not None:
            try:
                resources = resources.get_object()
            except AttributeError:
                pass
        form_names: set[str] = set()
        if resources:
            xobjects = resources.get("/XObject")
            if xobjects is not None:
                try:
                    xobjects = xobjects.get_object()
                except AttributeError:
                    pass
                if isinstance(xobjects, Mapping):
                    for raw_name, raw_object in xobjects.items():
                        try:
                            xobject = raw_object.get_object()
                        except AttributeError:
                            xobject = raw_object
                        if str(xobject.get("/Subtype")) == "/Form":
                            form_names.add(str(raw_name))

        page_text_start = len(texts)
        branch_text_visibility = {}
        # Display normalization remains MediaBox-based for legacy recognition.
        # The strict evidence producer cannot certify cropped/optional-content
        # text without a renderer, so retain an explicit unsupported source fact.
        try:
            if tuple(float(v) for v in page.cropbox) != tuple(float(v) for v in page.mediabox):
                branch_text_visibility["crop_visibility"] = "unsupported"
        except (TypeError, ValueError, KeyError):
            branch_text_visibility["crop_visibility"] = "unsupported"
        if reader.trailer["/Root"].get("/OCProperties") is not None:
            branch_text_visibility["optional_content"] = "unsupported"
        if page.get("/Annots"):
            branch_text_visibility["annotation_visibility"] = "unsupported"
        if page.get("/Group") is not None:
            branch_text_visibility["page_group_visibility"] = "unsupported"
        color_spaces = _resolved_pdf_object(resources.get("/ColorSpace")) if isinstance(resources, Mapping) else None
        if isinstance(color_spaces, Mapping) and color_spaces.get("/DefaultGray") is not None:
            branch_text_visibility["device_gray_override"] = "unsupported"
        extraction_errors: list[str] = []
        visitor_text, visitor_operand_before, visitor_operand_after = _make_page_visitors(
            page_number=page_number,
            form_names=frozenset(form_names),
            display_transform=display_transform,
            texts=texts,
            symbols=symbols,
            vectors=vectors,
            resources=resources,
            branch_text_visibility=branch_text_visibility,
            extraction_errors=extraction_errors,
        )

        temporary_font_resource = False
        try:
            # pypdf 6.19 short-circuits extract_text before visitor callbacks
            # when /Resources is an empty dictionary. Geometry-only CAD pages can
            # validly have no resources, so temporarily add an empty /Font entry
            # solely to force content-stream traversal for the operator visitor.
            if isinstance(resources, dict) and not resources:
                from pypdf.generic import DictionaryObject, NameObject

                resources[NameObject("/Font")] = DictionaryObject()
                temporary_font_resource = True

            page.extract_text(
                visitor_text=visitor_text,
                visitor_operand_before=visitor_operand_before,
                visitor_operand_after=visitor_operand_after,
            )
            # pypdf logs and suppresses exceptions raised during nested Forms.
            # Never return a partial document after an invalid source matrix.
            if extraction_errors:
                raise ElectricalPdfError(extraction_errors[0])
        except Exception as exc:
            raise ElectricalPdfError(
                f"failed to extract page {page_number}: {exc}"
            ) from exc
        finally:
            if temporary_font_resource:
                resources.pop(NameObject("/Font"), None)

        texts[page_text_start:] = [replace(text,
            branch_legend_paint_supported=not bool(branch_text_visibility))
            for text in texts[page_text_start:]]

        annotations = page.get("/Annots") or ()
        for annotation_index, annotation_ref in enumerate(annotations, start=1):
            try:
                annotation = annotation_ref.get_object()
            except AttributeError:
                annotation = annotation_ref
            rect = annotation.get("/Rect")
            if not rect or len(rect) < 4:
                continue
            # /Rect is an absolute user-space dictionary value, unrotated.
            raw_x_pt = (float(rect[0]) + float(rect[2])) / 2.0
            raw_y_pt = (float(rect[1]) + float(rect[3])) / 2.0
            x_pt, y_pt = display_transform.apply(raw_x_pt, raw_y_pt)
            subtype = _clean_pdf_string(annotation.get("/Subtype")) or "/Unknown"
            subject = _clean_pdf_string(annotation.get("/Subj"))
            contents = _clean_pdf_string(annotation.get("/Contents"))
            native_id = _clean_pdf_string(annotation.get("/NM"))
            title = _clean_pdf_string(annotation.get("/T"))
            element_root = f"p{page_number}:annotation:{annotation_index:04d}"
            # CAD text keeps its drawn string outline in /Rect (AutoCAD SHX
            # text annotations). Keep the displayed rectangle so letter
            # strokes drawn inside it can be told from device glyphs.
            corner_first = display_transform.apply(float(rect[0]), float(rect[1]))
            corner_second = display_transform.apply(float(rect[2]), float(rect[3]))
            rect_pt = [
                min(corner_first[0], corner_second[0]),
                min(corner_first[1], corner_second[1]),
                max(corner_first[0], corner_second[0]),
                max(corner_first[1], corner_second[1]),
            ]

            if contents:
                texts.append(
                    PdfTextObservation(
                        element_id=f"{element_root}:text",
                        page=page_number,
                        text=contents,
                        x_pt=x_pt,
                        y_pt=y_pt,
                    )
                )

            if subtype in {"/Stamp", "/Square", "/Circle"}:
                symbols.append(
                    PdfSymbolObservation(
                        element_id=element_root,
                        page=page_number,
                        name=subject or native_id or subtype,
                        x_pt=x_pt,
                        y_pt=y_pt,
                        source_kind=f"annotation:{subtype.lstrip('/').lower()}",
                        metadata={
                            key: value
                            for key, value in {
                                "subject": subject,
                                "contents": contents,
                                "native_id": native_id,
                                # Only the fact that this annotation carries
                                # CAD SHX text matters downstream; the author
                                # string itself is not copied into the model.
                                "cad_shx_text": title == _SHX_TEXT_AUTHOR,
                                "rect_pt": rect_pt,
                            }.items()
                            if value
                        },
                    )
                )

    from .schedule_tables import extract_schedule_tables

    texts_by_page_for_tables: dict[int, list[PdfTextObservation]] = {}
    for item in texts:
        texts_by_page_for_tables.setdefault(item.page, []).append(item)
    schedule_tables = extract_schedule_tables(
        pdf_path, texts=texts,
        headings=[
            item for item in texts
            if _lighting_heading_kind(item) == "fixture_schedule"
            and not _is_non_schedule_heading_context(
                item, texts_by_page_for_tables.get(item.page, ())
            )
        ],
    )
    for page, tables in schedule_tables.items():
        page_provenance[page] = {
            **page_provenance[page], "lighting_schedule_tables": tables,
        }

    return PdfElectricalDocument(
        source_id=resolved_source_id,
        page_count=len(reader.pages),
        texts=tuple(sorted(texts, key=lambda item: (item.page, item.element_id))),
        symbols=tuple(sorted(symbols, key=lambda item: (item.page, item.element_id))),
        vectors=tuple(sorted(vectors, key=lambda item: (item.page, item.element_id))),
        page_provenance=page_provenance,
    )


_PANEL_RE = re.compile(r"\b(?:PANEL|PNL)\s+['\"\u2018\u2019\u201c\u201d]?(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?\b", re.IGNORECASE)
# A prose mention such as "panel located ..." is not equipment identity.
# Only a standalone label (optionally prefixed with a CAD status marker such as
# "(E)" or "(N)") or a label followed by explicit electrical ratings can
# materialize a panelboard from text. Circuit callouts are handled below.
_PANEL_STATUS_PREFIX_RE = (
    r"(?:\([A-Z]{1,4}\)\s*|<[A-Z]{1,4}>\s*|(?:EXISTING|NEW|FUTURE|RELOCATED)\s+)?"
)
_PANEL_MODIFIER_PREFIX_RE = (
    r"(?:(?:EMERGENCY|STANDBY|CRITICAL|NORMAL|ESSENTIAL|LIGHTING|POWER|BRANCH|"
    r"DISTRIBUTION|MAIN|SUB|HOUSE|SITE|EXTERIOR|INTERIOR|RECEPTACLE|MECHANICAL|HVAC)\s+){0,2}"
)
_PANEL_EQUIPMENT_RE = re.compile(
    rf"\s*{_PANEL_STATUS_PREFIX_RE}{_PANEL_MODIFIER_PREFIX_RE}"
    r"(?:PANELBOARD|PANEL|PNL)(?:\s+(?P<quote>['\"\u2018\u2019\u201c\u201d]?)(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?|[-\u2013\u2014](?P<hyphen_tag>[A-Z][A-Z0-9_.]*))"
    r"(?:\s+\d+Y?(?:/\d+)?\s*V)?(?:\s+[123]\s*PH)?(?:\s+\d+\s*A)?"
    r"(?:\s*\([^)]*\))?\s*",
    re.IGNORECASE,
)
_PANEL_COLON_RATING_RE = re.compile(
    rf"\s*{_PANEL_STATUS_PREFIX_RE}{_PANEL_MODIFIER_PREFIX_RE}"
    r"(?:PANELBOARD|PANEL|PNL)\s+(?P<quote>['\"\u2018\u2019\u201c\u201d]?)(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?\s*:\s*"
    r"(?P<ratings>.+?)\s*$",
    re.IGNORECASE,
)
_PANEL_PROSE_TAGS = frozenset({
    "AS", "AT", "BY", "CEILINGS", "DESIGNS", "FOR", "IN", "LOCATED",
    "LOCATIONS", "OF", "ON", "SCHEDULE", "SHOWN", "THE", "TO", "WITH",
})
_PANEL_BARE_TAGS = frozenset({
    "A", "B", "C", "D", "DP", "E", "EDP", "EP", "F", "G", "H", "HP",
    "K", "L", "LP", "M", "MDP", "MP", "N", "P", "PP", "R", "RP", "S",
    "SP", "UPS",
})
_PANEL_NUMBERED_TAG_RE = re.compile(
    r"(?:[A-Z]{1,4}[-_.]?\d+[A-Z0-9_.-]*|\d+[A-Z][A-Z0-9_.-]*)"
)
_EQUIPMENT_PROSE_TAGS = _PANEL_PROSE_TAGS | frozenset({
    "ALL", "AND", "ARE", "BE", "CAPACITY", "CLEARANCE", "CONNECT",
    "CONNECTIONS", "ENCLOSURE", "EQUIPMENT", "EXISTING", "FEEDER", "FEEDING",
    "FROM", "FURNISHED", "FUTURE", "GROUND", "GROUNDING", "INDICATED",
    "INSTALLATION", "INSTALLED", "INTO", "IS", "LOCATION", "MAIN", "MAY",
    "MOTOR", "MOUNTING", "MUST", "NEW", "NO", "NOT", "NOTED", "OR", "PAD",
    "PER", "PRIMARY", "PROVIDED", "RATING", "REFER", "RELOCATED", "REMAIN",
    "REQUIRED", "ROOM", "SECONDARY", "SEE", "SERVICE", "SERVING", "SHALL",
    "SIZE", "SPACE", "SPECIFICATIONS", "SUPPLIED", "SYSTEM", "TYPE", "VAULT",
    "VERIFY", "WAS", "WILL", "WORKING",
})
_EQUIPMENT_BARE_TAGS = frozenset({
    "A", "B", "C", "D", "E", "F", "G", "H", "K", "L", "M", "N", "P", "R",
    "S", "T", "U", "V", "W", "X", "Y", "Z",
    "ATS", "EDP", "GEN", "MAIN SWB", "MAIN SWBD", "MCC", "MDP", "MSB", "SWB", "SWBD", "SWGR", "TR",
    "TX", "UPS", "XFMR",
})
_EQUIPMENT_TEXT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:SWB|SWBD|SWGR|SWITCHBOARD|SWITCHGEAR|DISTRIBUTION\s+BOARD|DIST\.?\s+BOARD)(?:\s+(?P<quote>['\"\u2018\u2019\u201c\u201d]?)(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?|[-\u2013\u2014](?P<hyphen_tag>[A-Z][A-Z0-9_.]*))(?=\s|$|[,;:)\]])",
            re.IGNORECASE,
        ),
        "switchboard",
    ),
    (
        re.compile(
            rf"^\s*{_PANEL_STATUS_PREFIX_RE}(?P<tag>MAIN\s+SWB(?:D)?)\s*$",
            re.IGNORECASE,
        ),
        "switchboard",
    ),
    (
        re.compile(
            r"\b(?:METER|MTR)(?:\s+(?P<quote>['\"\u2018\u2019\u201c\u201d]?)(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?|[-\u2013\u2014](?P<hyphen_tag>[A-Z][A-Z0-9_.]*))(?=\s|$|[,;:)\]])",
            re.IGNORECASE,
        ),
        "meter",
    ),
    (
        re.compile(
            r"\b(?:XFMR|TRANSFORMER)\s+(?P<quote>['\"\u2018\u2019\u201c\u201d]?)(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?(?=\s|$|[,;:)\]])",
            re.IGNORECASE,
        ),
        "transformer",
    ),
    (
        re.compile(
            r"\b(?:(?:HIGH|MEDIUM)\s+VOLTAGE\s+SWITCH|(?:HV|MV|DISCONNECT|SAFETY|FUSED|MAIN)\s+SWITCH)\s+(?P<quote>['\"\u2018\u2019\u201c\u201d]?)(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?(?=\s|$|[,;:)\]])",
            re.IGNORECASE,
        ),
        "disconnect",
    ),
    (
        re.compile(
            r"\b(?:(?:AUTOMATIC|MANUAL)\s+TRANSFER\s+SWITCH|TRANSFER\s+SWITCH|ATS)\s+(?P<quote>['\"\u2018\u2019\u201c\u201d]?)(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?(?=\s|$|[,;:)\]])",
            re.IGNORECASE,
        ),
        "transfer_switch",
    ),
    (
        re.compile(
            r"^\s*(?P<quote>['\"\u2018\u2019\u201c\u201d])(?P<tag>ATS[-_.]?\d+[A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]\s*$",
            re.IGNORECASE,
        ),
        "transfer_switch",
    ),
    (
        re.compile(
            r"\b(?:(?:EMERGENCY|STANDBY)\s+)?GENERATOR\s+(?P<quote>['\"\u2018\u2019\u201c\u201d]?)(?P<tag>[A-Z0-9][A-Z0-9_.-]*)['\"\u2018\u2019\u201c\u201d]?(?=\s|$|[,;:)\]])",
            re.IGNORECASE,
        ),
        "generator",
    ),
)
_STACKED_EQUIPMENT_HEADER_RE = re.compile(
    rf"^\s*{_PANEL_STATUS_PREFIX_RE}"
    r"(?:"
    rf"{_PANEL_MODIFIER_PREFIX_RE}(?:PANELBOARD|PANEL|PNL)"
    r"|SWBD|SWGR|SWITCHBOARD|SWITCHGEAR|DISTRIBUTION\s+BOARD|DIST\.?\s+BOARD"
    r"|XFMR|TRANSFORMER"
    r"|(?:HIGH|MEDIUM)\s+VOLTAGE\s+SWITCH|(?:HV|MV|DISCONNECT|SAFETY|FUSED|MAIN)\s+SWITCH"
    r"|(?:AUTOMATIC|MANUAL)\s+TRANSFER\s+SWITCH|TRANSFER\s+SWITCH|ATS"
    r"|(?:(?:EMERGENCY|STANDBY)\s+)?GENERATOR"
    r")\s*$",
    re.IGNORECASE,
)
_QUOTED_EQUIPMENT_TAG_ONLY_RE = re.compile(
    r"^\s*['\"\u2018\u2019\u201c\u201d][A-Z0-9][A-Z0-9_.-]*['\"\u2018\u2019\u201c\u201d]\s*$",
    re.IGNORECASE,
)
_BARE_EQUIPMENT_TAG_ONLY_RE = re.compile(
    r"^\s*[A-Z0-9][A-Z0-9_.-]*\s*$",
    re.IGNORECASE,
)
_INSTANCE_SUFFIX_RE = r"(?:[0-9]+|[-_.][A-Z0-9]+)?"
_DEVICE_TEXT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            rf"\b(?P<tag>EVSE{_INSTANCE_SUFFIX_RE})\b",
            re.IGNORECASE,
        ),
        "evse",
    ),
    (
        re.compile(
            rf"\b(?P<tag>(?:GFCI|GFI|RECEPT|REC){_INSTANCE_SUFFIX_RE})\b",
            re.IGNORECASE,
        ),
        "receptacle",
    ),
    (
        re.compile(
            rf"\b(?P<tag>(?:JBOX|J-?BOX|JB){_INSTANCE_SUFFIX_RE})\b",
            re.IGNORECASE,
        ),
        "junction_box",
    ),
    (
        re.compile(
            rf"\b(?P<tag>(?:LIGHT|LTG|LUM){_INSTANCE_SUFFIX_RE})\b",
            re.IGNORECASE,
        ),
        "luminaire",
    ),
    (
        re.compile(
            rf"\b(?P<tag>(?:DISC|DISCONNECT){_INSTANCE_SUFFIX_RE})\b",
            re.IGNORECASE,
        ),
        "disconnect",
    ),
)
_GENERIC_DEVICE_TAGS: frozenset[str] = frozenset(
    {
        "EVSE",
        "GFCI",
        "GFI",
        "RECEPT",
        "REC",
        "JBOX",
        "J-BOX",
        "JB",
        "LIGHT",
        "LTG",
        "LUM",
        "DISC",
        "DISCONNECT",
    }
)

_CIRCUIT_RE = re.compile(r"(?<!-)\b(?:CKT|CIRCUIT)\s*#?\s*(?P<number>(?=[A-Z0-9.-]*\d)[A-Z0-9.-]+)\b", re.IGNORECASE)
_HOMERUN_TAG_RE = re.compile(
    r"(?<![A-Z0-9_.-])(?P<panel>(?:[A-Z][A-Z0-9_.]*?|\d+[A-Z][A-Z0-9_.]*?))\s*-\s*(?P<circuits>\d+(?:\s*,\s*\d+)*)\b(?!\.\d)",
    re.IGNORECASE,
)
_NON_PANEL_PROSE_WORDS = frozenset(
    {
        "AREA",
        "BUILDING",
        "CLASS",
        "CODE",
        "COVID",
        "DATE",
        "DETAIL",
        "FIG",
        "FLOOR",
        "GRADE",
        "GROUP",
        "ITEM",
        "LEVEL",
        "LINE",
        "MODEL",
        "NOTE",
        "NOTES",
        "OCCUPANCY",
        "PAGE",
        "PART",
        "PHASE",
        "REV",
        "REVISION",
        "ROOM",
        "SCALE",
        "SECTION",
        "SERIES",
        "SHEET",
        "SPEC",
        "STAGE",
        "STEP",
        "STORIES",
        "STORY",
        "STYLE",
        "SUITE",
        "TABLE",
        "TOTAL",
        "TYPE",
        "ZONE",
    }
)
# A circuit list continues past the parsed group when a list separator
# follows it: a comma, a slash or ampersand (``LP-1/3``, ``LP-1&3``, common for
# multi-pole circuits), or a dash into another number (``LP-1-3``). Only commas
# are parsed today, so any of these must fail closed rather than drop circuits.
_TRAILING_CIRCUIT_LIST_RE = re.compile(r"\s*(?:[,/&]|-\s*\d)")
_PANEL_SCHEDULE_HEADING_RE = re.compile(
    r"\b(?:PANEL|PNL)\s+['\"\u2018\u2019\u201c\u201d]?(?P<panel>(?:[A-Z][A-Z0-9_.-]*|\d+[A-Z][A-Z0-9_.-]*))['\"\u2018\u2019\u201c\u201d]?\s+SCHEDULE\b",
    re.IGNORECASE,
)
_PANEL_SCHEDULE_COLON_HEADING_RE = re.compile(
    r"^\s*(?:(?:BRANCH|DISTRIBUTION|LIGHTING|POWER)\s+)?(?:PANEL(?:BOARD)?(?:\s+SCHEDULE)?|PNL)\s*:\s*"
    r"['\"\u2018\u2019\u201c\u201d]?(?P<panel>(?:[A-Z][A-Z0-9_.-]*|\d+[A-Z][A-Z0-9_.-]*))['\"\u2018\u2019\u201c\u201d]?\s*$",
    re.IGNORECASE,
)


def _match_panel_schedule_heading(text: str) -> re.Match[str] | None:
    """Match either 'PANEL <TAG> SCHEDULE' or full-line 'Branch Panel: <TAG>' headings."""
    return _PANEL_SCHEDULE_HEADING_RE.search(text) or _PANEL_SCHEDULE_COLON_HEADING_RE.match(text)
_PANEL_SCHEDULE_NUMBER_RE = re.compile(r"^\s*(?P<circuit>\d+)\s*$")
_NOTES_HEADING_RE = re.compile(r"^\s*(?:(?:DETAIL|GENERAL)\s+)?NOTES?\b", re.IGNORECASE)
_SCHEDULE_CIRCUIT_COLUMN_RE = re.compile(r"^\s*(?:CKT|CIRCUITS?)\s*$", re.IGNORECASE)
_SCHEDULE_LOAD_COLUMN_RE = re.compile(r"^\s*(?:LOAD|DESCRIPTION|SERVES)\s*$", re.IGNORECASE)
_TWO_SIDED_SCHEDULE_HEADER_RE = re.compile(
    r"^\s*(?:CK\s*T|CIRCUITS?)\b.*\b(?:DESCRIPTION|LOAD|TRIP|POLES)\b.*\b(?:CK\s*T|CIRCUITS?)\s*$",
    re.IGNORECASE,
)
_TWO_SIDED_SCHEDULE_ROW_RE = re.compile(
    r"^\s*(?P<odd>\d+)\b(?:.*\b)?(?P<even>\d+)\s*$"
)
_TWO_SIDED_HEADER_MAX_DX_PT = 120.0
_TWO_SIDED_HEADER_MAX_DY_PT = 260.0
_TWO_SIDED_ROW_MAX_DX_PT = 25.0
_PANEL_SCHEDULE_BARE_HEADING_RE = re.compile(
    r"^\s*(?:[<(][NERX][>)]\s*)?"
    r"(?:(?:BRANCH|DISTRIBUTION|LIGHTING|POWER|EMERGENCY(?:\s+LIGHTING)?)\s+)?"
    r"(?:PANEL(?:BOARD)?|PNL)\s+"
    r"['\"\u2018\u2019\u201c\u201d]?(?P<panel>(?:[A-Z][A-Z0-9_.-]*|\d+[A-Z][A-Z0-9_.-]*))['\"\u2018\u2019\u201c\u201d]?\s*$",
    re.IGNORECASE,
)
_PANEL_SCHEDULE_TITLE_RE = re.compile(r"\bPANEL\b.*\bSCHEDULE\b", re.IGNORECASE)
_PANEL_FIELD_LABEL_RE = re.compile(r"^\s*PANEL(?:BOARD)?\s*:?\s*$", re.IGNORECASE)
_SPLIT_TWO_SIDED_CKT_HEADER_RE = re.compile(r"^\s*(?:CK\s*T\.?|CIRCUITS?(?:\s+NO\.?)?)\s*$", re.IGNORECASE)
_SPLIT_TWO_SIDED_BRKR_TOKEN_RE = re.compile(r"\b(?:BRKR\.?|BREAKER|TRIP|POLES?)\b", re.IGNORECASE)
_SPLIT_TWO_SIDED_LOAD_TOKEN_RE = re.compile(r"\b(?:DESCRIPTION|LOAD|KVA|VA|PHASE)\b", re.IGNORECASE)
_SPLIT_TWO_SIDED_FOOTER_RE = re.compile(r"\b(?:SUBTOTAL|TOTAL\s+(?:PANEL\s+)?LOAD|CONNECTED\s+LOAD|DEMAND\s+LOAD|ALL\s+PHASES)\b", re.IGNORECASE)
_STANDARD_BREAKER_TRIP_PREFIX = r"(?:15|20|25|30|35|40|45|50|60|70|80|90|100)" 
_SINGLE_SIDED_CKT_HEADER_RE = re.compile(
    r"^\s*(?:CKTS?\.?|CIRCUITS?(?:\s*(?:NO\.?|#))?|CKT\s*#)\s*$",
    re.IGNORECASE,
)
_SINGLE_SIDED_DESC_HEADER_RE = re.compile(
    r"^\s*(?:(?:LOAD|CIRCUIT)\s+DESCRIPTION|LOAD|DESCRIPTION|SERVES)\s*$",
    re.IGNORECASE,
)
_SINGLE_SIDED_ELECTRICAL_HEADER_RE = re.compile(
    r"^\s*(?:POLES?|BKR|BREAKER|TRIP|AMPS?|WIRE(?:\s*/\s*CONDUIT)?|CONDUIT|"
    r"(?:PH(?:ASE)?\s*[ABC]|LOAD)\s*(?:\((?:K?VA|W|WATTS?)\))?|"
    r"K?VA|WATTS?)\s*$",
    re.IGNORECASE,
)
_SCHEDULE_CIRCUIT_RANGE_RE = re.compile(r"^\s*(?P<start>\d+)\s*[-–—]\s*(?P<end>\d+)\s*$")
_SCHEDULE_CIRCUIT_LIST_RE = re.compile(r"^\s*\d+(?:\s*,\s*\d+)+\s*$")
_POLES_RE = re.compile(r"\b(?P<poles>[1234])\s*P\b", re.IGNORECASE)
_PHASE_RE = re.compile(
    r"\b(?P<phase>[123])(?:\s*(?:PH(?:ASE)?|[\u00d8\u03a6])\b|(?:P|0)(?=\s*[,/]?\s*(?:[234]\s*W(?:IRE)?\b|\d+(?:,\d{3})*(?:\.\d+)?\s*(?:KAIC|AIC|KA)\b)))",
    re.IGNORECASE,
)
_TABULAR_PHASE_RE = re.compile(
    r"\bPHASE(?:\s+WIRE\s+(?P<phase_pw>[123])\s+[234]|\s*[:\-]\s*(?P<phase_colon>[123]))\b",
    re.IGNORECASE,
)
_VOLTAGE_RE = re.compile(
    r"\b(?P<v1>\d+(?:\.\d+)?)Y?(?:\s*/\s*(?P<v2>\d+(?:\.\d+)?))?\s*(?P<unit>K?V)\b",
    re.IGNORECASE,
)
_INLINE_STATUS_PREFIX_RE = re.compile(
    r"^\s*(?:\((?P<status>[ENR])\)|<(?P<status_angle>[ENR])>)\s*\S",
    re.IGNORECASE,
)
_EQUIPMENT_RATING_TOKEN_RE = re.compile(
    r"(?:"
    r"(?:\d+(?:\.\d+)?\s*[:\-\u2013\u2014]\s*)?\d+(?:\.\d+)?Y?(?:\s*/\s*\d+(?:\.\d+)?)?\s*K?V(?:AC)?\b"
    r"|\b(?:4160|480|48OV|240|208)\b(?=\s*[,/]\s*[123](?:\s*(?:PH(?:ASE)?|[\u00d8\u03a6])\b|(?:P|0)\s*[,/]?\s*[234]\s*W))"
    r"|\d{1,3}(?:,\d{3})+\s*(?:AIC|KAIC|AMPS?|A)\b"
    r"|\d+(?:\.\d+)?\s*(?:AMPS?|A)(?:\s+(?:BUS|MCB|MLO|MAIN|AF|AT))?\b"
    r"|\d+(?:\.\d+)?\s*(?:KVA|VA|KW|KVAR|KAIC|AIC|KA)\b"
    r"|\b[123]\s*(?:PH(?:ASE)?|[\u00d8\u03a6])\b"
    r"|\b[123](?:P|0)(?=\s*[,/]?\s*(?:[234]\s*W(?:IRE)?\b|\d+(?:\.\d+)?\s*(?:KAIC|AIC|KA)\b))"
    r"|\b[234]\s*W(?:IRE)?\b"
    r"|\bNEMA\s*-?\s*(?:1|2|3|3R|3S|4|4X|12|13)\b"
    r"|(?:AFC|KAIC|AIC)\s*:\s*\d+(?:\.\d+)?\s*KA\b"
    r")",
    re.IGNORECASE,
)
_STACKED_RATING_MAX_DX_PT = 24.0
_STACKED_RATING_MAX_STEP_Y_PT = 18.0


def _is_pure_equipment_rating_line(text: str) -> bool:
    """Return True when a short single-line label carries only electrical rating tokens."""
    stripped = text.strip()
    if not stripped or len(stripped) > 64:
        return False
    if not _EQUIPMENT_RATING_TOKEN_RE.search(stripped):
        return False
    remainder = _EQUIPMENT_RATING_TOKEN_RE.sub("", stripped)
    return re.fullmatch(r"[\s,;/:-]*", remainder) is not None


def _inline_status_marker(
    provenance: Sequence[Provenance],
) -> tuple[str, str, str] | None:
    """Extract an unambiguous leading (E)/(N)/(R) status prefix from text-pattern provenance."""
    matched: list[tuple[str, str]] = []
    for item in provenance:
        if item.method != "pdf-text-pattern":
            continue
        source_text = item.attributes.get("source_text")
        if not isinstance(source_text, str):
            continue
        match = _INLINE_STATUS_PREFIX_RE.match(source_text)
        if not match:
            continue
        status = (match.group("status") or match.group("status_angle")).upper()
        matched.append((status, item.source_element_id))
    if not matched:
        return None
    statuses = {status for status, _ in matched}
    if len(statuses) != 1:
        return None
    status, element_id = matched[0]
    meaning = _FIELD_STATUS_MEANINGS.get(status)
    if meaning is None:
        return None
    return status, meaning, element_id


_STACKED_TRANSFORMER_KVA_RE = re.compile(
    r"^\s*(?:(?:\([ENR]\)|<[ENR]>)\s*)?(?P<kva>\d+(?:\.\d+)?)\s*KVA\s*$",
    re.IGNORECASE,
)
_STEPDOWN_VOLTAGE_RATIO_RE = re.compile(
    r"^\s*(?P<primary>\d{3,4}(?:/\d{3,4})?Y?)\s*V?\s*(?:[-\u2013\u2014]|\bTO\b)\s*"
    r"(?P<secondary>\d{3,4}(?:Y?/\d{3,4})?)\s*V\s*$",
    re.IGNORECASE,
)
_STANDALONE_STATUS_MARKER_RE = re.compile(
    r"^\s*(?:\([ENR]\)|<[ENR]>)\s*$",
    re.IGNORECASE,
)


def _recognize_stacked_stepdown_transformers(
    candidates: dict[str, _EntityCandidate],
    texts_by_page_for_stack: Mapping[int, Sequence[PdfTextObservation]],
    text_recognized_element_ids: set[str],
    document: PdfElectricalDocument,
) -> None:
    """Recognize stacked KVA + primary-to-secondary voltage ratio transformer callouts."""
    for page_num, page_obs in texts_by_page_for_stack.items():
        kva_lines = [
            obs
            for obs in page_obs
            if obs.element_id not in text_recognized_element_ids
            and _STACKED_TRANSFORMER_KVA_RE.fullmatch(obs.text)
        ]
        if not kva_lines:
            continue
        ratio_lines = [
            obs
            for obs in page_obs
            if obs.element_id not in text_recognized_element_ids
            and _STEPDOWN_VOLTAGE_RATIO_RE.fullmatch(obs.text)
        ]
        if not ratio_lines:
            continue
        status_lines = [
            obs
            for obs in page_obs
            if obs.element_id not in text_recognized_element_ids
            and _STANDALONE_STATUS_MARKER_RE.fullmatch(obs.text)
        ]
        existing_page_equipment = [
            cand
            for cand in candidates.values()
            if cand.page == page_num and cand.entity_kind == "equipment"
        ]
        for kva_obs in kva_lines:
            if any(
                0.0 < (cand.y_pt - kva_obs.y_pt) <= 36.0
                and abs(cand.x_pt - kva_obs.x_pt) <= 45.0
                for cand in existing_page_equipment
            ):
                continue
            below_ratios = [
                ratio_obs
                for ratio_obs in ratio_lines
                if 2.0 <= (kva_obs.y_pt - ratio_obs.y_pt) <= 24.0
                and abs(ratio_obs.x_pt - kva_obs.x_pt) <= 30.0
            ]
            if len(below_ratios) != 1:
                continue
            ratio_obs = below_ratios[0]
            ratio_match = _STEPDOWN_VOLTAGE_RATIO_RE.fullmatch(ratio_obs.text)
            if ratio_match is None or (
                ratio_match.group("primary").upper() == ratio_match.group("secondary").upper()
            ):
                continue
            above_status = [
                st_obs
                for st_obs in status_lines
                if 2.0 <= (st_obs.y_pt - kva_obs.y_pt) <= 24.0
                and abs(st_obs.x_pt - kva_obs.x_pt) <= 24.0
            ]
            status_obs = above_status[0] if len(above_status) == 1 else None
            parts = [
                part
                for part in (
                    status_obs.text.strip() if status_obs is not None else "",
                    kva_obs.text.strip(),
                    ratio_obs.text.strip(),
                )
                if part
            ]
            combined = " ".join(parts)
            key = f"p{page_num}:equipment:transformer:{kva_obs.element_id}"
            confidence = 0.90
            source = _provenance(
                document,
                element_id=kva_obs.element_id,
                page=page_num,
                method="pdf-text-pattern",
                confidence=confidence,
                attributes={
                    "source_text": combined,
                    "stacked_ratio_element_id": ratio_obs.element_id,
                },
            )
            candidate = _EntityCandidate(
                key=key,
                entity_kind="equipment",
                canonical_type="transformer",
                tag=None,
                identity_key=f"element:equipment:transformer:{kva_obs.element_id}",
                page=page_num,
                x_pt=ratio_obs.x_pt,
                y_pt=ratio_obs.y_pt,
                confidence=confidence,
                primary_method="pdf-text-pattern",
            )
            candidate.merge_source(
                element_id=kva_obs.element_id,
                text=combined,
                symbol_name=None,
                x_pt=kva_obs.x_pt,
                y_pt=kva_obs.y_pt,
                confidence=confidence,
                provenance=source,
                method="pdf-text-pattern",
            )
            candidate.merge_source(
                element_id=ratio_obs.element_id,
                text=ratio_obs.text.strip(),
                symbol_name=None,
                x_pt=ratio_obs.x_pt,
                y_pt=ratio_obs.y_pt,
                confidence=confidence,
                provenance=_provenance(
                    document,
                    element_id=ratio_obs.element_id,
                    page=page_num,
                    method="pdf-text-pattern",
                    confidence=confidence,
                    attributes={"source_text": ratio_obs.text.strip()},
                ),
                method="pdf-text-pattern",
            )
            candidates[key] = candidate
            existing_page_equipment.append(candidate)
            text_recognized_element_ids.add(kva_obs.element_id)
            text_recognized_element_ids.add(ratio_obs.element_id)
            if status_obs is not None:
                text_recognized_element_ids.add(status_obs.element_id)


def _attach_stacked_equipment_ratings(
    candidates: Mapping[str, _EntityCandidate],
    texts: Sequence[PdfTextObservation],
    document: PdfElectricalDocument,
) -> None:
    """Attach stacked rating-only lines directly below text-pattern equipment labels."""
    equipment_by_page: dict[int, list[_EntityCandidate]] = {}
    for candidate in candidates.values():
        if candidate.entity_kind == "equipment" and candidate.primary_method == "pdf-text-pattern":
            equipment_by_page.setdefault(candidate.page, []).append(candidate)
    if not equipment_by_page:
        return

    rating_texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for obs in texts:
        if obs.page in equipment_by_page and _is_pure_equipment_rating_line(obs.text):
            rating_texts_by_page.setdefault(obs.page, []).append(obs)

    for page, page_equipment in equipment_by_page.items():
        rating_lines = rating_texts_by_page.get(page)
        if not rating_lines:
            continue
        for candidate in page_equipment:
            anchor_x = candidate.x_pt
            prev_y = candidate.y_pt
            used_ids = set(candidate.source_element_ids)
            while True:
                next_candidates = [
                    obs
                    for obs in rating_lines
                    if obs.element_id not in used_ids
                    and abs(obs.x_pt - anchor_x) <= _STACKED_RATING_MAX_DX_PT
                    and 0.0 < (prev_y - obs.y_pt) <= _STACKED_RATING_MAX_STEP_Y_PT
                ]
                if not next_candidates:
                    break
                next_candidates.sort(
                    key=lambda obs: (prev_y - obs.y_pt, abs(obs.x_pt - anchor_x), obs.element_id)
                )
                chosen = next_candidates[0]
                own_dist = _distance_pt(candidate.x_pt, candidate.y_pt, chosen.x_pt, chosen.y_pt)
                if any(
                    other is not candidate
                    and _distance_pt(other.x_pt, other.y_pt, chosen.x_pt, chosen.y_pt) <= own_dist
                    for other in page_equipment
                ):
                    break
                used_ids.add(chosen.element_id)
                candidate.merge_source(
                    element_id=chosen.element_id,
                    text=chosen.text,
                    symbol_name=None,
                    x_pt=chosen.x_pt,
                    y_pt=chosen.y_pt,
                    confidence=min(0.90, candidate.confidence),
                    provenance=_provenance(
                        document,
                        element_id=chosen.element_id,
                        page=chosen.page,
                        method="pdf-equipment-rating-line",
                        confidence=min(0.90, candidate.confidence),
                        attributes={"source_text": chosen.text},
                    ),
                    method="pdf-equipment-rating-line",
                )
                prev_y = chosen.y_pt

_MOUNT_IN_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?)\s*(?:\"|IN(?:CH(?:ES)?)?)\s*(?:A\.?F\.?F\.?|AFF)\b",
    re.IGNORECASE,
)
_MOUNT_FT_RE = re.compile(
    r"(?P<feet>\d+(?:\.\d+)?)\s*'\s*(?:-\s*(?P<inches>\d+(?:\.\d+)?)\s*\")?\s*(?:A\.?F\.?F\.?|AFF)\b",
    re.IGNORECASE,
)


def _normalize_tag(value: str) -> str:
    return value.strip().strip(".,:;()[]{}").upper()


def _match_concatenated_homerun_tags(
    text: str,
    recognized_panels: Iterable[str],
) -> tuple[list[tuple[str, tuple[int, ...]]], str | None] | None:
    """Parse adjacent homerun tags merged without whitespace by PDF extraction.

    Example: ``LP1- 2LP1- 3`` -> ``[('LP1', (2,)), ('LP1', (3,))]`` when
    ``LP1`` is a recognized panel. Returns ``None`` when fewer than two
    contiguous recognized-panel tags are present.
    """
    if text.count("-") < 2:
        return None
    ordered = sorted(
        {panel for panel in recognized_panels if panel},
        key=len,
        reverse=True,
    )
    if not ordered:
        return None
    panel_alt = "|".join(re.escape(panel) for panel in ordered)
    tag_re = re.compile(
        rf"(?P<panel>{panel_alt})\s*-\s*(?P<circuits>\d+(?:\s*,\s*\d+)*?)"
        rf"(?=$|\s|[/&]|-\s*\d|,\s*(?!\d)|(?:{panel_alt})\s*-\s*\d)",
        re.IGNORECASE,
    )
    matches = list(tag_re.finditer(text))
    if len(matches) < 2:
        return None
    first_start = matches[0].start()
    if first_start > 0 and re.match(r"[A-Z0-9_.-]", text[first_start - 1], re.IGNORECASE):
        return None
    for prev_match, next_match in zip(matches, matches[1:]):
        if text[prev_match.end() : next_match.start()].strip():
            return None
    if _TRAILING_CIRCUIT_LIST_RE.match(text[matches[-1].end() :]):
        return [], "unparseable_circuit_list"
    parsed: list[tuple[str, tuple[int, ...]]] = []
    for match in matches:
        panel_tag = _normalize_tag(match.group("panel"))
        try:
            numbers = tuple(
                int(item.strip()) for item in match.group("circuits").split(",")
            )
        except ValueError:
            return [], "unparseable_circuit_list"
        if not numbers:
            return [], "unparseable_circuit_list"
        parsed.append((panel_tag, numbers))
    return parsed, None


def _split_concatenated_homerun_observation(
    observation: PdfTextObservation,
    recognized_panels: Iterable[str],
) -> list[PdfTextObservation] | None:
    """Split a concatenated homerun text observation into positioned sub-tags.

    When PDF extraction merges adjacent homerun labels (e.g. ``LP1- 2LP1- 3``)
    into one text observation sitting across multiple parallel homerun arrows,
    this returns one virtual observation per tag shifted horizontally according
    to its character-span midpoint and font size so parallel homerun matching
    can pair each tag with its own arrowhead.
    """
    text = observation.text
    if text.count("-") < 2:
        return None
    ordered = sorted(
        {panel for panel in recognized_panels if panel},
        key=len,
        reverse=True,
    )
    if not ordered:
        return None
    panel_alt = "|".join(re.escape(panel) for panel in ordered)
    tag_re = re.compile(
        rf"(?P<panel>{panel_alt})\s*-\s*(?P<circuits>\d+(?:\s*,\s*\d+)*?)"
        rf"(?=$|\s|[/&]|-\s*\d|,\s*(?!\d)|(?:{panel_alt})\s*-\s*\d)",
        re.IGNORECASE,
    )
    matches = list(tag_re.finditer(text))
    if len(matches) < 2:
        return None
    first_start = matches[0].start()
    if first_start > 0 and re.match(r"[A-Z0-9_.-]", text[first_start - 1], re.IGNORECASE):
        return None
    for prev_match, next_match in zip(matches, matches[1:]):
        if text[prev_match.end() : next_match.start()].strip():
            return None
    if _TRAILING_CIRCUIT_LIST_RE.match(text[matches[-1].end() :]):
        return None
    total_mid = len(text) / 2.0
    char_w = max(float(observation.font_size_pt or 8.0), 4.0) * 0.55
    parts: list[PdfTextObservation] = []
    for idx, match in enumerate(matches):
        sub_mid = (match.start() + match.end()) / 2.0
        dx = (sub_mid - total_mid) * char_w
        parts.append(
            PdfTextObservation(
                page=observation.page,
                text=match.group(0).strip(),
                x_pt=observation.x_pt + dx,
                y_pt=observation.y_pt,
                element_id=f"{observation.element_id}#split:{idx}",
                font_size_pt=observation.font_size_pt,
                branch_legend_paint_supported=observation.branch_legend_paint_supported,
            )
        )
    return parts


def _parse_explicit_circuit_tag(
    text: str,
    *,
    recognized_panels: set[str],
    schedule_circuits: Mapping[str, set[int]],
    confirmed_schedules: set[str],
    schedule_failures: Mapping[str, str] | None = None,
) -> tuple[str | None, tuple[int, ...], str | None]:
    concatenated = _match_concatenated_homerun_tags(text, recognized_panels)
    if concatenated is not None:
        parts, concat_error = concatenated
        if concat_error is not None:
            return None, (), concat_error
        panels = {panel_tag for panel_tag, _ in parts}
        if len(panels) > 1:
            return None, (), "conflicting_homerun_annotations"
        panel_tag = parts[0][0]
        numbers = tuple(dict.fromkeys(num for _, nums in parts for num in nums))
    else:
        match = _HOMERUN_TAG_RE.search(text)
        if match is None:
            return None, (), "no_panel_token"
        panel_tag = _normalize_tag(match.group("panel"))
        # The circuit group stops at the last numeric list item, so a comma still
        # following the match means the annotation carries a list item we could not
        # parse. ``LP-1,X`` must fail closed rather than silently resolve as
        # ``LP-1``; #72 forbids resolving a circuit the annotation does not state.
        # The same holds for ``LP-1/3``, ``LP-1&3`` and ``LP-1-3``: resolving only
        # circuit 1 would silently drop circuit 3 from a multi-pole homerun.
        if _TRAILING_CIRCUIT_LIST_RE.match(text[match.end("circuits") :]):
            return panel_tag, (), "unparseable_circuit_list"
        try:
            numbers = tuple(
                int(item.strip()) for item in match.group("circuits").split(",")
            )
        except ValueError:
            return panel_tag, (), "unparseable_circuit_list"
        if not numbers:
            return panel_tag, (), "unparseable_circuit_list"
    if panel_tag not in recognized_panels:
        return panel_tag, numbers, "panel_id_not_recognized"
    if schedule_failures and panel_tag in schedule_failures:
        return panel_tag, numbers, schedule_failures[panel_tag]
    scheduled = schedule_circuits.get(panel_tag)
    if scheduled is not None and panel_tag not in confirmed_schedules:
        return panel_tag, numbers, "schedule_structure_not_confirmed"
    if scheduled is not None and any(number not in scheduled for number in numbers):
        return panel_tag, numbers, "circuit_outside_panel_schedule"
    return panel_tag, numbers, None


def _is_explicit_circuit_annotation(
    text: str,
    *,
    recognized_panels: Iterable[str],
) -> bool:
    """Tell a panel/circuit annotation from an ordinary device identity tag.

    ``EVSE-1`` and ``REC-1`` parse the same shape as ``LP-1``, so a homerun
    branch run picks up the device labels sitting beside it and every
    annotation looks ambiguous. A text is an annotation when it names a
    recognized panel, or when it is annotation-like rather than a device tag
    we already recognize, which keeps an unknown panel id diagnosable.
    """
    if _CIRCUIT_RE.search(text):
        # Legacy explicit CKT/CIRCUIT callouts belong to the circuit-text and
        # topology paths; a load tag embedded in one is not a panel tag.
        return False
    if re.search(r"(?:^|\s)[A-Z]\s*-\s*\d{1,2}\s*#\s*\d{4,}\b", text, re.IGNORECASE):
        # Contractor license numbers in title blocks (e.g. ``C-10 #123456``)
        # are never panel/circuit tags, even when a project has a panel ``C``.
        return False
    if _match_concatenated_homerun_tags(text, recognized_panels) is not None:
        return True
    match = _HOMERUN_TAG_RE.search(text)
    if match is None:
        return False
    panel_tag = _normalize_tag(match.group("panel"))
    cleaned = " ".join(text.split())
    circuit_tokens = [item.strip() for item in match.group("circuits").split(",")]
    if any(len(tok) > 3 or (len(tok) > 1 and tok.startswith("0")) for tok in circuit_tokens):
        return False
    if len(panel_tag) == 1 and any(len(tok) == 3 for tok in circuit_tokens):
        # Single-letter discipline prefixes with 3-digit numbers (e.g. ``E-510``,
        # ``E-121.``, ``E-120-A``, ``A-521``) are drawing sheet numbers, never
        # panelboard circuit numbers (standard panelboards top out at 84 poles).
        return False
    if re.search(r"[A-Z0-9]+-(?:[A-Z0-9()]+-){2,}[A-Z0-9()]*[A-Z]", cleaned, re.IGNORECASE):
        # Multi-hyphen equipment/catalog model strings with alphabetic segments
        # (e.g. ``CAT9-208-44K-7120-B-XYZ-(STD)-``) are not circuit tags.
        return False
    prefix_before_match = text[: match.start()]
    if re.search(r"(?:^|\s)\d{1,2}\s*/\s*$", prefix_before_match):
        # Detail/sheet cross-references (e.g. ``3/A-521``, ``2/E-501``) are
        # never circuit tags even when the sheet prefix matches a panel name.
        return False
    if re.search(
        r"\b(?:SHEETS?|SHT\.?|DWGS?|DRAWINGS?|DETAILS?|DET\.?)\s*(?:\d+\s*/\s*)?$",
        prefix_before_match,
        re.IGNORECASE,
    ):
        # Drawing sheet and detail cross-references (e.g. ``SHEET A-130``,
        # ``DETAIL 2/A-141``) are never circuit annotations even when a project
        # has a single-letter panel such as ``A`` or ``E``.
        return False
    if re.match(r"^\s+-\s+[A-Z]{2,}", text[match.end("circuits") :], re.IGNORECASE):
        # Labeled prose headings/classifications (e.g. ``M-1 - LIGHT INDUSTRIAL``)
        # are not circuit tags even when ``M`` is a recognized panel.
        return False
    if panel_tag in recognized_panels:
        # Even for a recognized panelboard (especially single-letter panels like
        # ``A`` or ``M``), long general-note sentences are never explicit circuit
        # annotations. Compact comma-separated circuit lists like ``LP-1, 3, 5``
        # stay short once spaces after commas are collapsed.
        compact_words = re.sub(r",\s+", ",", cleaned).split()
        if len(cleaned) > 36 or len(compact_words) > 4:
            return False
        # A recognized panelboard by that name is real corroborating evidence.
        # Whether this particular text is an annotation or a device's own label
        # is decided per resolution site by the self-reference rule, not here:
        # rejecting every device-shaped text outright would make a genuine
        # `REC-1` annotation on a sheet with a panel named `REC` unresolvable.
        return True
    if len(cleaned) > 36 or len(cleaned.split()) > 3:
        return False
    if panel_tag in _NON_PANEL_PROSE_WORDS:
        return False
    if re.fullmatch(r"\d+(?:\.\d+)?(?:V|KV|KVA|VA|A|W|KW|HZ)", panel_tag, re.IGNORECASE):
        # Electrical ratings (e.g. ``480V-120/208V``, ``100A-3``) are never
        # panel/circuit tags when the rating token is not a recognized panel.
        return False
    if re.match(r"^\s*,\s*$", text[match.end("circuits") :]):
        # Wrapped prose or equipment model numbers ending with a trailing comma
        # (e.g. ``MDL-40,``) are not circuit annotations when the prefix is not
        # a recognized panel; recognized panels still fail closed on ``LP-1,``.
        return False
    if re.search(
        r"\b(?:AVE|AVENUE|BLVD|BOULEVARD|ST|STREET|RD|ROAD|DR|DRIVE|PKWY|PARKWAY|HWY|HIGHWAY|FWY|FREEWAY|WAY|LN|LANE|CT|COURT|PL|PLACE|CIR|CIRCLE|EXPY|EXPRESSWAY)\.?\b",
        cleaned,
        re.IGNORECASE,
    ):
        # Street addresses and highway/cross-street callouts (e.g. ``I-405/MAIN AVE.``)
        # are never panel/circuit tags when the prefix is not a recognized panel.
        return False
    return not _text_entity_hits(text)


_FIXTURE_TYPE_CODE_RE = re.compile(r"^([A-Z]{1,4})\s*-\s*(\d{1,3})$", re.IGNORECASE)
_FIXTURE_INLINE_ROW_RE = re.compile(r"^([A-Z]{1,4})\s*-\s*(\d{1,3})\s+(.+)$", re.IGNORECASE)
_FIXTURE_LEGEND_DESC_RE = re.compile(
    r"\b(?:LIGHT\s+FIXTURE|LED\s+FIXTURE|FIXTURE|LUMINAIRE|DOWNLIGHT|TROFFER|"
    r"SCONCE|PENDANT|WALL\s+WASHER|EXIT\s+SIGN|STRIP\s+LIGHT|CEILING\s+LIGHT|"
    r"SURFACE\s+MOUNT(?:ED)?)\b",
    re.IGNORECASE,
)


def _legend_fixture_type_tag_text_ids(
    texts: Sequence[PdfTextObservation],
    *,
    recognized_panels: Iterable[str],
) -> set[str]:
    """Return text IDs of legend-defined lighting fixture type codes.

    Architectural/lighting plans frequently define fixture type codes such as
    ``LF-1``, ``LF-2``, or ``F-1`` in a legend row directly beside a fixture
    description (e.g. ``NEW 2X4 LED LIGHT FIXTURE``) and repeat those codes
    beside fixtures on the plan. When the prefix is not a recognized panelboard,
    those codes are fixture type labels rather than panel/circuit assignments.
    """
    panel_set = {_normalize_tag(panel) for panel in recognized_panels}
    by_page: dict[int, list[PdfTextObservation]] = {}
    for obs in texts:
        by_page.setdefault(obs.page, []).append(obs)

    fixture_codes: set[str] = set()
    for page_texts in by_page.values():
        desc_obs = [
            obs for obs in page_texts if _FIXTURE_LEGEND_DESC_RE.search(obs.text)
        ]
        if not desc_obs:
            continue
        for obs in page_texts:
            cleaned = " ".join(obs.text.split())
            inline_match = _FIXTURE_INLINE_ROW_RE.fullmatch(cleaned)
            if inline_match is not None and _FIXTURE_LEGEND_DESC_RE.search(inline_match.group(3)):
                inline_prefix = _normalize_tag(inline_match.group(1))
                if inline_prefix not in panel_set:
                    fixture_codes.add(f"{inline_prefix}-{int(inline_match.group(2))}")
                continue
            match = _FIXTURE_TYPE_CODE_RE.fullmatch(cleaned)
            if match is None:
                continue
            prefix = _normalize_tag(match.group(1))
            if prefix in panel_set:
                continue
            code = f"{prefix}-{int(match.group(2))}"
            for desc in desc_obs:
                if desc.element_id == obs.element_id:
                    continue
                dx = desc.x_pt - obs.x_pt
                dy = abs(desc.y_pt - obs.y_pt)
                if 0.0 < dx <= 160.0 and dy <= 18.0:
                    fixture_codes.add(code)
                    break

    if not fixture_codes:
        return set()
    excluded: set[str] = set()
    for obs in texts:
        cleaned = " ".join(obs.text.split())
        match = _FIXTURE_TYPE_CODE_RE.fullmatch(cleaned)
        if match is None:
            continue
        code = f"{_normalize_tag(match.group(1))}-{int(match.group(2))}"
        if code in fixture_codes:
            excluded.add(obs.element_id)
    return excluded


def _panel_schedule_circuits(
    texts: Sequence[PdfTextObservation],
    vectors: Sequence[PdfVectorPathObservation],
    *,
    recognized_panels: set[str],
) -> tuple[dict[str, set[int]], set[str], set[str]]:
    schedules: dict[str, set[int]] = {}
    consumed_ids: set[str] = set()
    confirmed: set[str] = set()
    headings: list[tuple[PdfTextObservation, str, bool]] = []
    explicit_heading_ids: set[str] = set()
    for heading in texts:
        match = _match_panel_schedule_heading(heading.text)
        if match is None:
            continue
        panel_tag = _normalize_tag(match.group("panel"))
        if panel_tag not in recognized_panels:
            continue
        consumed_ids.add(heading.element_id)
        explicit_heading_ids.add(heading.element_id)
        headings.append((heading, panel_tag, True))
        # A visible schedule heading is evidence of a schedule even when no
        # row can be parsed. An empty parsed set must reject circuit claims,
        # not silently behave like an absent schedule.
        schedules.setdefault(panel_tag, set())

    # Only a two-column source grid can validate rows. A single-column notes
    # box can carry the same words and numbers, so it stays present/unconfirmed.
    rectangles_by_page: dict[int, list[tuple[PdfVectorPathObservation, float, float, float, float]]] = {}
    vertical_lines_by_page: dict[int, list[tuple[float, float, float]]] = {}
    for vector in vectors:
        if vector.closed and len(vector.points_pt) == 4:
            xs = {point[0] for point in vector.points_pt}
            ys = {point[1] for point in vector.points_pt}
            if len(xs) == 2 and len(ys) == 2 and set(vector.points_pt) == {(x, y) for x in xs for y in ys}:
                rectangles_by_page.setdefault(vector.page, []).append(
                    (vector, min(xs), min(ys), max(xs), max(ys))
                )
        elif not vector.closed and len(vector.points_pt) == 2:
            p0, p1 = vector.points_pt
            if p0[0] == p1[0]:
                y_lo, y_hi = (p0[1], p1[1]) if p0[1] <= p1[1] else (p1[1], p0[1])
                vertical_lines_by_page.setdefault(vector.page, []).append((p0[0], y_lo, y_hi))
    texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for t in texts:
        texts_by_page.setdefault(t.page, []).append(t)

    candidate_heading_ids: set[str] = set(explicit_heading_ids)
    for page, page_texts in texts_by_page.items():
        schedule_titles = [
            item for item in page_texts if _PANEL_SCHEDULE_TITLE_RE.search(item.text) is not None
        ]
        for item in page_texts:
            if item.element_id in candidate_heading_ids:
                continue
            bare_match = _PANEL_SCHEDULE_BARE_HEADING_RE.fullmatch(item.text)
            if bare_match is not None:
                panel_tag = _normalize_tag(bare_match.group("panel"))
                if panel_tag in recognized_panels:
                    candidate_heading_ids.add(item.element_id)
                    headings.append((item, panel_tag, False))
                continue
            if _PANEL_FIELD_LABEL_RE.fullmatch(item.text) is not None and schedule_titles:
                if not any(
                    0.0 < title.y_pt - item.y_pt <= 55.0 and abs(title.x_pt - item.x_pt) <= 80.0
                    for title in schedule_titles
                ):
                    continue
                tag_candidates = [
                    other for other in page_texts
                    if other.element_id != item.element_id
                    and abs(other.y_pt - item.y_pt) <= 6.0
                    and 0.0 < other.x_pt - item.x_pt <= 220.0
                    and _normalize_tag(other.text) in recognized_panels
                ]
                if tag_candidates:
                    nearest_tag = min(tag_candidates, key=lambda o: o.x_pt - item.x_pt)
                    candidate_heading_ids.add(item.element_id)
                    headings.append((item, _normalize_tag(nearest_tag.text), False))

    for heading, panel_tag, is_explicit_heading in headings:
        page_rects = rectangles_by_page.get(heading.page, ())
        page_texts = texts_by_page.get(heading.page, ())
        page_vlines = vertical_lines_by_page.get(heading.page, ())
        candidate_tables: list[
            tuple[float, tuple[tuple[PdfTextObservation, int], ...]]
        ] = []
        for frame, left, bottom, right, top in page_rects:
            if not (left < heading.x_pt < right and bottom < heading.y_pt < top):
                continue
            titles = [
                (cell, cell_bottom)
                for cell, x0, cell_bottom, x1, cell_top in page_rects
                if cell.element_id != frame.element_id
                and (x0, x1, cell_top) == (left, right, top)
                and cell_bottom < heading.y_pt < cell_top
                and not any(t.element_id != heading.element_id
                            and x0 < t.x_pt < x1 and cell_bottom < t.y_pt < cell_top
                            for t in page_texts)
            ]
            if len(titles) != 1:
                continue
            title_bottom = titles[0][1]
            y_pair = (bottom, title_bottom) if bottom <= title_bottom else (title_bottom, bottom)
            dividers = {
                vx
                for vx, y_lo, y_hi in page_vlines
                if (y_lo, y_hi) == y_pair and left < vx < right
            }
            if len(dividers) != 1:
                continue
            divider = next(iter(dividers))

            def cell_text(x0: float, y0: float, x1: float, y1: float) -> list[PdfTextObservation]:
                return [t for t in page_texts
                        if x0 < t.x_pt < x1 and y0 < t.y_pt < y1]

            left_by_y1: dict[float, list[tuple[PdfVectorPathObservation, float]]] = {}
            right_by_span: dict[tuple[float, float], list[PdfVectorPathObservation]] = {}
            for rect, rx0, ry0, rx1, ry1 in page_rects:
                if rx0 == left and rx1 == divider:
                    left_by_y1.setdefault(ry1, []).append((rect, ry0))
                elif rx0 == divider and rx1 == right:
                    right_by_span.setdefault((ry0, ry1), []).append(rect)

            headers = []
            for a, y0 in left_by_y1.get(title_bottom, ()):
                if not (y0 > bottom):
                    continue
                b_matches = right_by_span.get((y0, title_bottom))
                if not b_matches:
                    continue
                left_texts = cell_text(left, y0, divider, title_bottom)
                if len(left_texts) != 1 or not _SCHEDULE_CIRCUIT_COLUMN_RE.fullmatch(left_texts[0].text):
                    continue
                right_texts = cell_text(divider, y0, right, title_bottom)
                if len(right_texts) != 1 or not _SCHEDULE_LOAD_COLUMN_RE.fullmatch(right_texts[0].text):
                    continue
                for b in b_matches:
                    headers.append((a, b, y0))
            if len(headers) != 1:
                continue
            edge = headers[0][2]
            parsed_rows: list[tuple[PdfTextObservation, int]] = []
            while True:
                touching = [
                    (a, b, y0)
                    for a, y0 in left_by_y1.get(edge, ())
                    if bottom <= y0 < edge
                    for b in right_by_span.get((y0, edge), ())
                ]
                if len(touching) != 1:
                    break
                row_bottom = touching[0][2]
                numbers = cell_text(left, row_bottom, divider, edge)
                loads = cell_text(divider, row_bottom, right, edge)
                if len(numbers) != 1 or len(loads) != 1 or not loads[0].text.strip():
                    break
                match = _PANEL_SCHEDULE_NUMBER_RE.fullmatch(numbers[0].text)
                if match is None:
                    break
                parsed_rows.append((numbers[0], int(match.group("circuit"))))
                edge = row_bottom
            if parsed_rows:
                candidate_tables.append((top - bottom, tuple(parsed_rows)))

        if not candidate_tables:
            same_page_other_headings = [
                h for h, _tag, _exp in headings if h.page == heading.page and h.element_id != heading.element_id
            ]
            two_sided = _two_sided_panel_schedule_rows(
                heading,
                page_texts,
                same_page_headings=same_page_other_headings,
            )
            if two_sided is not None:
                header_obs, row_circuits = two_sided
                schedules.setdefault(panel_tag, set())
                confirmed.add(panel_tag)
                consumed_ids.add(heading.element_id)
                consumed_ids.add(header_obs.element_id)
                for row_obs, circuit in row_circuits:
                    schedules[panel_tag].add(circuit)
                    consumed_ids.add(row_obs.element_id)
                continue
            split_two_sided = _split_two_sided_panel_schedule_rows(
                heading,
                page_texts,
                same_page_headings=same_page_other_headings,
                min_pairs=2 if is_explicit_heading else 3,
            )
            if split_two_sided is not None:
                header_ids, row_circuits, row_ids = split_two_sided
                schedules.setdefault(panel_tag, set())
                confirmed.add(panel_tag)
                consumed_ids.add(heading.element_id)
                consumed_ids.update(header_ids)
                consumed_ids.update(row_ids)
                for row_obs, circuit in row_circuits:
                    schedules[panel_tag].add(circuit)
                    consumed_ids.add(row_obs.element_id)
                continue
            if not is_explicit_heading:
                continue
            single_sided = _columnar_single_sided_panel_schedule_rows(
                heading,
                page_texts,
                same_page_headings=same_page_other_headings,
            )
            if single_sided is not None:
                header_ids, row_circuits, row_ids = single_sided
                schedules.setdefault(panel_tag, set())
                confirmed.add(panel_tag)
                consumed_ids.add(heading.element_id)
                consumed_ids.update(header_ids)
                consumed_ids.update(row_ids)
                for row_obs, circuit in row_circuits:
                    schedules[panel_tag].add(circuit)
                    consumed_ids.add(row_obs.element_id)
            continue
        shortest = min(height for height, _rows in candidate_tables)
        owned = [rows for height, rows in candidate_tables if height == shortest]
        if len(owned) != 1:
            # Two equally tight source tables cannot uniquely own the rows.
            continue
        confirmed.add(panel_tag)
        for row, circuit in owned[0]:
            schedules[panel_tag].add(circuit)
            consumed_ids.add(row.element_id)
    return schedules, consumed_ids, confirmed

def _panel_schedule_header_voltages(
    texts: Sequence[PdfTextObservation],
    *,
    confirmed_panels: set[str],
) -> dict[str, tuple[float, str]]:
    """Extract (rated_voltage_v, system) from confirmed panel schedule headers."""
    if not confirmed_panels:
        return {}
    headings: list[tuple[PdfTextObservation, str]] = []
    seen_ids: set[str] = set()
    for item in texts:
        match = _match_panel_schedule_heading(item.text)
        if match is not None:
            panel_tag = _normalize_tag(match.group("panel"))
            if panel_tag in confirmed_panels:
                headings.append((item, panel_tag))
                seen_ids.add(item.element_id)
            continue
        bare_match = _PANEL_SCHEDULE_BARE_HEADING_RE.fullmatch(item.text)
        if bare_match is not None:
            panel_tag = _normalize_tag(bare_match.group("panel"))
            if panel_tag in confirmed_panels:
                headings.append((item, panel_tag))
                seen_ids.add(item.element_id)

    texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for item in texts:
        texts_by_page.setdefault(item.page, []).append(item)

    ratings: dict[str, tuple[float, str]] = {}
    for heading, panel_tag in headings:
        if panel_tag in ratings:
            continue
        page_texts = texts_by_page.get(heading.page, ())
        other_headings = [
            h for h, _tag in headings if h.page == heading.page and h.element_id != heading.element_id
        ]
        right_bound = min(
            [heading.x_pt + 450.0]
            + [
                other.x_pt - 10.0
                for other in other_headings
                if other.x_pt > heading.x_pt + 40.0 and abs(other.y_pt - heading.y_pt) <= 120.0
            ]
        )
        bottom_bound = max(
            [heading.y_pt - 90.0]
            + [
                other.y_pt + 10.0
                for other in other_headings
                if other.y_pt < heading.y_pt - 20.0 and abs(other.x_pt - heading.x_pt) <= 200.0
            ]
        )
        header_texts = [
            item.text
            for item in page_texts
            if heading.x_pt - 40.0 <= item.x_pt <= right_bound
            and bottom_bound <= item.y_pt <= heading.y_pt + 20.0
        ]
        rated_voltage_v, system = _extract_voltage(header_texts)
        if rated_voltage_v is not None and system is not None:
            ratings[panel_tag] = (rated_voltage_v, system)
    return ratings


def _two_sided_panel_schedule_rows(
    heading: PdfTextObservation,
    page_texts: Sequence[PdfTextObservation],
    *,
    same_page_headings: Sequence[PdfTextObservation],
) -> tuple[PdfTextObservation, tuple[tuple[PdfTextObservation, int], ...]] | None:
    """Parse a standard two-sided odd/even panel schedule below ``heading``."""

    lower_y_bound = float("-inf")
    for other in same_page_headings:
        if (
            abs(other.x_pt - heading.x_pt) <= _TWO_SIDED_HEADER_MAX_DX_PT
            and other.y_pt < heading.y_pt
            and other.y_pt > lower_y_bound
        ):
            lower_y_bound = other.y_pt

    header_candidates = [
        item
        for item in page_texts
        if lower_y_bound < item.y_pt < heading.y_pt
        and heading.y_pt - item.y_pt <= _TWO_SIDED_HEADER_MAX_DY_PT
        and abs(item.x_pt - heading.x_pt) <= _TWO_SIDED_HEADER_MAX_DX_PT
        and _TWO_SIDED_SCHEDULE_HEADER_RE.fullmatch(item.text) is not None
    ]
    if not header_candidates:
        return None
    header = max(header_candidates, key=lambda item: item.y_pt)

    below_rows = sorted(
        (
            item
            for item in page_texts
            if lower_y_bound < item.y_pt < header.y_pt
            and abs(item.x_pt - header.x_pt) <= _TWO_SIDED_ROW_MAX_DX_PT
        ),
        key=lambda item: -item.y_pt,
    )
    expected_odd = 1
    expected_even = 2
    parsed: list[tuple[PdfTextObservation, int]] = []
    pair_count = 0
    for row in below_rows:
        match = _TWO_SIDED_SCHEDULE_ROW_RE.fullmatch(row.text)
        if match is None:
            break
        odd = int(match.group("odd"))
        even = int(match.group("even"))
        if odd != expected_odd or even != expected_even:
            break
        parsed.append((row, odd))
        parsed.append((row, even))
        pair_count += 1
        expected_odd += 2
        expected_even += 2

    if pair_count < 2:
        return None
    return header, tuple(parsed)


def _match_split_odd_circuit(text: str, expected_odd: int) -> bool:
    stripped = text.strip()
    if stripped == str(expected_odd):
        return True
    return re.fullmatch(rf"{_STANDARD_BREAKER_TRIP_PREFIX}{expected_odd}", stripped) is not None


def _match_split_odd_even_pair(text: str, expected_odd: int, expected_even: int) -> bool:
    stripped = text.strip()
    pair = rf"{expected_odd}\s+{expected_even}"
    if re.fullmatch(pair, stripped) is not None:
        return True
    return re.search(rf"(?:\D|\.\d|{_STANDARD_BREAKER_TRIP_PREFIX}){pair}\s*$", stripped) is not None


def _split_two_sided_panel_schedule_rows(
    heading: PdfTextObservation,
    page_texts: Sequence[PdfTextObservation],
    *,
    same_page_headings: Sequence[PdfTextObservation],
    min_pairs: int = 3,
) -> tuple[set[str], tuple[tuple[PdfTextObservation, int], ...], set[str]] | None:
    """Parse a two-sided odd/even panel schedule whose columns are split across cells."""
    lower_y_bound = float("-inf")
    for other in same_page_headings:
        if (
            abs(other.x_pt - heading.x_pt) <= 220.0
            and other.y_pt < heading.y_pt - 20.0
            and other.y_pt > lower_y_bound
        ):
            lower_y_bound = other.y_pt

    header_region = [
        item for item in page_texts
        if lower_y_bound < item.y_pt < heading.y_pt - 5.0
        and heading.y_pt - item.y_pt <= _TWO_SIDED_HEADER_MAX_DY_PT
        and heading.x_pt - 80.0 <= item.x_pt <= heading.x_pt + 850.0
        and (
            _SPLIT_TWO_SIDED_CKT_HEADER_RE.fullmatch(item.text) is not None
            or _SPLIT_TWO_SIDED_BRKR_TOKEN_RE.search(item.text) is not None
            or _SPLIT_TWO_SIDED_LOAD_TOKEN_RE.search(item.text) is not None
        )
    ]
    if not header_region:
        return None

    best_header: tuple[float, set[str], float, float] | None = None
    for seed in sorted(header_region, key=lambda item: -item.y_pt):
        band = [item for item in header_region if abs(item.y_pt - seed.y_pt) <= 16.0]
        ckt_items = [
            item for item in band if _SPLIT_TWO_SIDED_CKT_HEADER_RE.fullmatch(item.text) is not None
        ]
        brkr_hits = sum(len(_SPLIT_TWO_SIDED_BRKR_TOKEN_RE.findall(item.text)) for item in band)
        load_hits = sum(len(_SPLIT_TWO_SIDED_LOAD_TOKEN_RE.findall(item.text)) for item in band)
        has_dual_ckt = (
            len(ckt_items) >= 2
            and (max(i.x_pt for i in ckt_items) - min(i.x_pt for i in ckt_items)) >= 150.0
            and (brkr_hits >= 1 or load_hits >= 1)
        )
        has_symmetric_elec = brkr_hits >= 2 and load_hits >= 2
        if not (has_dual_ckt or has_symmetric_elec):
            continue
        band_y = min(item.y_pt for item in band)
        band_ids = {item.element_id for item in band}
        x_min = min(heading.x_pt, min(item.x_pt for item in band)) - 60.0
        x_max = max(max(item.x_pt for item in band) + 260.0, heading.x_pt + 800.0)
        best_header = (band_y, band_ids, x_min, x_max)
        break

    if best_header is None:
        return None

    header_y, header_ids, x_min, x_max = best_header
    body_texts = [
        item for item in page_texts
        if lower_y_bound < item.y_pt < header_y - 4.0 and x_min <= item.x_pt <= x_max
    ]
    footer_ys = [
        item.y_pt for item in body_texts if _SPLIT_TWO_SIDED_FOOTER_RE.search(item.text) is not None
    ]
    if footer_ys:
        footer_cut = max((fy for fy in footer_ys if fy < header_y - 30.0), default=lower_y_bound)
        body_texts = [item for item in body_texts if item.y_pt > footer_cut]

    body_texts.sort(key=lambda item: (-item.y_pt, item.x_pt))

    expected_odd = 1
    expected_even = 2
    prev_y = header_y
    parsed: list[tuple[PdfTextObservation, int]] = []
    consumed_row_ids: set[str] = set()
    pair_count = 0

    while expected_even <= 84:
        max_step = 95.0 if pair_count == 0 else 65.0
        window = [item for item in body_texts if prev_y - max_step <= item.y_pt < prev_y - 5.0]
        if not window:
            break

        matched: tuple[float, PdfTextObservation, PdfTextObservation] | None = None
        for item in window:
            if _match_split_odd_even_pair(item.text, expected_odd, expected_even):
                if matched is None or item.y_pt > matched[0]:
                    matched = (item.y_pt, item, item)
                continue
            if _match_split_odd_circuit(item.text, expected_odd):
                even_partners = [
                    other for other in window
                    if other.element_id != item.element_id
                    and abs(other.y_pt - item.y_pt) <= 12.0
                    and other.x_pt > item.x_pt + 50.0
                    and other.text.strip() == str(expected_even)
                ]
                if even_partners:
                    partner = max(even_partners, key=lambda o: o.x_pt)
                    row_y = min(item.y_pt, partner.y_pt)
                    if matched is None or row_y > matched[0]:
                        matched = (row_y, item, partner)

        if matched is None:
            break

        row_y, odd_obs, even_obs = matched
        parsed.append((odd_obs, expected_odd))
        parsed.append((even_obs, expected_even))
        consumed_row_ids.add(odd_obs.element_id)
        consumed_row_ids.add(even_obs.element_id)
        prev_y = row_y
        pair_count += 1
        expected_odd += 2
        expected_even += 2

    if pair_count < min_pairs:
        return None
    return header_ids, tuple(parsed), consumed_row_ids


def _parse_panel_schedule_circuit_numbers(text: str) -> tuple[int, ...] | None:
    """Parse a single circuit number, comma-separated multi-pole list, or range."""
    single = _PANEL_SCHEDULE_NUMBER_RE.fullmatch(text)
    if single is not None:
        num = int(single.group("circuit"))
        return (num,) if 1 <= num <= 84 else None
    if _SCHEDULE_CIRCUIT_LIST_RE.fullmatch(text):
        nums = [int(part.strip()) for part in text.split(",")]
        if (
            2 <= len(nums) <= 6
            and len(set(nums)) == len(nums)
            and all(1 <= num <= 84 for num in nums)
        ):
            return tuple(nums)
        return None
    span = _SCHEDULE_CIRCUIT_RANGE_RE.fullmatch(text)
    if span is not None:
        start = int(span.group("start"))
        end = int(span.group("end"))
        if 1 <= start < end <= 84 and (end - start) <= 42:
            return tuple(range(start, end + 1))
    return None


def _columnar_single_sided_panel_schedule_rows(
    heading: PdfTextObservation,
    page_texts: Sequence[PdfTextObservation],
    *,
    same_page_headings: Sequence[PdfTextObservation],
) -> tuple[set[str], tuple[tuple[PdfTextObservation, int], ...], set[str]] | None:
    """Parse a multi-column single-sided panel schedule table below ``heading``.

    Requires separate horizontally aligned column headers for circuit numbers,
    load description, and at least one electrical schedule attribute (such as
    poles, breaker, wire/conduit, or phase load) so plain two-column notes
    tables remain fail-closed.
    """
    lower_y_bound = float("-inf")
    for other in same_page_headings:
        if (
            abs(other.x_pt - heading.x_pt) <= _TWO_SIDED_HEADER_MAX_DX_PT
            and other.y_pt < heading.y_pt
            and other.y_pt > lower_y_bound
        ):
            lower_y_bound = other.y_pt

    ckt_headers = sorted(
        (
            item
            for item in page_texts
            if lower_y_bound < item.y_pt < heading.y_pt
            and heading.y_pt - item.y_pt <= _TWO_SIDED_HEADER_MAX_DY_PT
            and abs(item.x_pt - heading.x_pt) <= _TWO_SIDED_HEADER_MAX_DX_PT
            and _SINGLE_SIDED_CKT_HEADER_RE.fullmatch(item.text) is not None
        ),
        key=lambda item: -item.y_pt,
    )
    for ckt_hdr in ckt_headers:
        header_row = [
            item
            for item in page_texts
            if abs(item.y_pt - ckt_hdr.y_pt) <= 4.0
        ]
        # Exclude two-sided schedules that place a second CKT header on the same row.
        if sum(1 for item in header_row if _SINGLE_SIDED_CKT_HEADER_RE.fullmatch(item.text)) != 1:
            continue
        desc_headers = [
            item
            for item in header_row
            if item.x_pt > ckt_hdr.x_pt
            and _SINGLE_SIDED_DESC_HEADER_RE.fullmatch(item.text) is not None
        ]
        elec_headers = [
            item
            for item in header_row
            if item.x_pt > ckt_hdr.x_pt
            and _SINGLE_SIDED_ELECTRICAL_HEADER_RE.fullmatch(item.text) is not None
        ]
        if len(desc_headers) != 1 or not elec_headers:
            continue
        desc_hdr = desc_headers[0]
        elec_xs = [item.x_pt for item in elec_headers]

        ckt_cells = sorted(
            (
                item
                for item in page_texts
                if lower_y_bound < item.y_pt < ckt_hdr.y_pt - 4.0
                and abs(item.x_pt - ckt_hdr.x_pt) <= 18.0
            ),
            key=lambda item: -item.y_pt,
        )
        parsed: list[tuple[PdfTextObservation, int]] = []
        row_ids: set[str] = set()
        prev_y = ckt_hdr.y_pt
        for cell in ckt_cells:
            if prev_y - cell.y_pt > 60.0:
                break
            nums = _parse_panel_schedule_circuit_numbers(cell.text)
            if nums is None:
                break
            peers = [
                item
                for item in page_texts
                if item.element_id != cell.element_id
                and abs(item.y_pt - cell.y_pt) <= 4.0
            ]
            has_desc = any(
                abs(item.x_pt - desc_hdr.x_pt) <= 30.0 and item.text.strip()
                for item in peers
            )
            has_elec = any(
                any(abs(item.x_pt - ex) <= 30.0 for ex in elec_xs) and item.text.strip()
                for item in peers
            )
            if not (has_desc and has_elec):
                break
            for num in nums:
                parsed.append((cell, num))
            row_ids.add(cell.element_id)
            prev_y = cell.y_pt

        if len({num for _obs, num in parsed}) >= 2:
            header_ids = {item.element_id for item in header_row}
            return header_ids, tuple(parsed), row_ids
    return None


def _trace_curved_homerun_stem_ids(
    vectors: Sequence[PdfVectorPathObservation],
    homerun_arrowheads: Sequence[PdfVectorPathObservation],
    *,
    excluded_ids: set[str],
    seed_tolerance_pt: float = 1.5,
    vertex_tolerance_pt: float = 0.15,
    max_segment_length_pt: float = 8.0,
    max_turn_deg: float = 35.0,
    min_chain_segments: int = 4,
    min_chord_pt: float = 6.0,
) -> set[str]:
    """Trace tessellated curved homerun stems leaving detected arrowheads.

    CAD exports often tessellate curved homerun arcs into many short (1-3 pt)
    open 2-point segments. When left in the symbol-recognition pool, those
    short arcs (especially where crossed by conductor tick marks) can either
    falsely match a round device symbol or get absorbed into an unmatched
    vector cluster that severs the homerun from its loads. Tracing strictly
    unbranched, exact-vertex, smooth open chains from each arrowhead excludes
    the homerun spline from symbol matching while stopping before any T-junction
    or closed device outline.
    """
    if not homerun_arrowheads:
        return set()

    traced_ids: set[str] = set()
    # Also recognize single open multi-point curved homerun polylines (e.g.
    # 5+ vertex spline/arc polylines) whose endpoint touches a detected
    # homerun arrowhead so they are not merged into adjacent device clusters.
    ah_cell = 8.0
    ah_grid: dict[tuple[int, int, int], list[PdfVectorPathObservation]] = {}
    for arrow in homerun_arrowheads:
        for apt in arrow.points_pt:
            akey = (
                arrow.page,
                int(math.floor(apt[0] / ah_cell)),
                int(math.floor(apt[1] / ah_cell)),
            )
            ah_grid.setdefault(akey, []).append(arrow)

    min_multi_chord = max(min_chord_pt, 10.0)
    for vector in vectors:
        pts = vector.points_pt
        if (
            vector.closed
            or vector.element_id in excluded_ids
            or len(pts) < min_chain_segments + 1
        ):
            continue
        p0, p1 = pts[0], pts[-1]
        if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) < min_multi_chord:
            continue
        near_arrows: list[PdfVectorPathObservation] = []
        seen_ah: set[str] = set()
        for end_pt in (p0, p1):
            cx, cy = int(math.floor(end_pt[0] / ah_cell)), int(math.floor(end_pt[1] / ah_cell))
            for ox in (-1, 0, 1):
                for oy in (-1, 0, 1):
                    for arrow in ah_grid.get((vector.page, cx + ox, cy + oy), ()):
                        if arrow.element_id not in seen_ah:
                            seen_ah.add(arrow.element_id)
                            near_arrows.append(arrow)
        if not near_arrows:
            continue
        touches_arrow = any(
            _arrowhead_touches_path(arrow, vector, tolerance_pt=seed_tolerance_pt)
            for arrow in near_arrows
        )
        if not touches_arrow:
            continue
        smooth = True
        for i in range(1, len(pts) - 1):
            ux, uy = pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]
            vx, vy = pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]
            denom = math.hypot(ux, uy) * math.hypot(vx, vy)
            if denom <= 1e-9:
                continue
            ang = math.degrees(math.acos(max(-1.0, min(1.0, (ux * vx + uy * vy) / denom))))
            if ang > max_turn_deg:
                smooth = False
                break
        if smooth:
            traced_ids.add(vector.element_id)

    cands: list[tuple[PdfVectorPathObservation, tuple[float, float], tuple[float, float]]] = []
    for vector in vectors:
        if (
            vector.closed
            or vector.element_id in excluded_ids
            or len(vector.points_pt) != 2
        ):
            continue
        p0, p1 = vector.points_pt[0], vector.points_pt[1]
        length = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        if 0.05 <= length <= max_segment_length_pt:
            cands.append((vector, p0, p1))
    if not cands:
        return traced_ids

    v_cell = 0.5
    v_grid: dict[tuple[int, int, int], list[tuple[int, int, tuple[float, float]]]] = {}
    s_cell = 4.0
    s_grid: dict[tuple[int, int, int], list[int]] = {}
    for idx, (vec, p0, p1) in enumerate(cands):
        for end_i, pt in enumerate((p0, p1)):
            vkey = (vec.page, int(math.floor(pt[0] / v_cell)), int(math.floor(pt[1] / v_cell)))
            v_grid.setdefault(vkey, []).append((idx, end_i, pt))
            skey = (vec.page, int(math.floor(pt[0] / s_cell)), int(math.floor(pt[1] / s_cell)))
            s_grid.setdefault(skey, []).append(idx)

    def neighbors_at(page: int, pt: tuple[float, float], skip_idx: int) -> list[tuple[int, int]]:
        cx, cy = int(math.floor(pt[0] / v_cell)), int(math.floor(pt[1] / v_cell))
        out: list[tuple[int, int]] = []
        for ox in (-1, 0, 1):
            for oy in (-1, 0, 1):
                for idx, end_i, q in v_grid.get((page, cx + ox, cy + oy), ()):
                    if idx == skip_idx:
                        continue
                    if math.hypot(pt[0] - q[0], pt[1] - q[1]) <= vertex_tolerance_pt:
                        out.append((idx, end_i))
        return out

    for arrow in homerun_arrowheads:
        cand_indices: set[int] = set()
        for apt in arrow.points_pt:
            cx, cy = int(math.floor(apt[0] / s_cell)), int(math.floor(apt[1] / s_cell))
            for ox in (-1, 0, 1):
                for oy in (-1, 0, 1):
                    cand_indices.update(s_grid.get((arrow.page, cx + ox, cy + oy), ()))
        seeds: list[tuple[float, int, int]] = []
        for idx in cand_indices:
            vec, p0, p1 = cands[idx]
            if not _arrowhead_touches_path(arrow, vec, tolerance_pt=seed_tolerance_pt):
                continue
            d0 = min(math.hypot(p0[0] - ap[0], p0[1] - ap[1]) for ap in arrow.points_pt)
            d1 = min(math.hypot(p1[0] - ap[0], p1[1] - ap[1]) for ap in arrow.points_pt)
            seeds.append((min(d0, d1), idx, 0 if d0 <= d1 else 1))
        seeds.sort()
        for _, start_idx, near_end in seeds[:2]:
            if cands[start_idx][0].element_id in traced_ids:
                continue
            chain = [start_idx]
            visited = {start_idx}
            cur_idx = start_idx
            far_end = 1 - near_end
            start_pt = cands[start_idx][1 + near_end]
            end_pt = cands[start_idx][1 + far_end]
            while True:
                vec, p0, p1 = cands[cur_idx]
                cur_near = p0 if far_end == 1 else p1
                cur_far = p1 if far_end == 1 else p0
                end_pt = cur_far
                nbrs = neighbors_at(vec.page, cur_far, cur_idx)
                if len(nbrs) != 1:
                    break
                nxt_idx, nxt_near = nbrs[0]
                if nxt_idx in visited:
                    break
                _nv, np0, np1 = cands[nxt_idx]
                nxt_near_pt = np0 if nxt_near == 0 else np1
                nxt_far_pt = np1 if nxt_near == 0 else np0
                va = (cur_far[0] - cur_near[0], cur_far[1] - cur_near[1])
                vb = (nxt_far_pt[0] - nxt_near_pt[0], nxt_far_pt[1] - nxt_near_pt[1])
                denom = max(1e-9, math.hypot(*va) * math.hypot(*vb))
                dot = (va[0] * vb[0] + va[1] * vb[1]) / denom
                ang = math.degrees(math.acos(max(-1.0, min(1.0, dot))))
                if ang > max_turn_deg:
                    break
                chain.append(nxt_idx)
                visited.add(nxt_idx)
                cur_idx = nxt_idx
                far_end = 1 - nxt_near
                end_pt = nxt_far_pt
            if (
                len(chain) >= min_chain_segments
                and math.hypot(end_pt[0] - start_pt[0], end_pt[1] - start_pt[1]) >= min_chord_pt
            ):
                traced_ids.update(cands[i][0].element_id for i in chain)
    return traced_ids


def _is_symmetric_isosceles_arrowhead(
    points_pt: Sequence[tuple[float, float]],
) -> bool:
    if len(points_pt) != 3:
        return False
    b1_pt, apex_pt, b2_pt = points_pt
    bx = b2_pt[0] - b1_pt[0]
    by = b2_pt[1] - b1_pt[1]
    base_sq = bx * bx + by * by
    if base_sq <= 0.0:
        return False
    t_proj = ((apex_pt[0] - b1_pt[0]) * bx + (apex_pt[1] - b1_pt[1]) * by) / base_sq
    return 0.25 <= t_proj <= 0.75


_FILLED_PAINT_OPERATORS = frozenset({"f", "f*", "b", "b*", "B", "B*"})


def _filled_tessellation_arrowhead_ids(
    homerun_arrowheads: Sequence[PdfVectorPathObservation],
    vectors: Sequence[PdfVectorPathObservation],
    *,
    radius_pt: float = 2.0,
    min_neighbor_fills: int = 6,
) -> set[str]:
    """Return synthetic filled arrowhead IDs embedded in a dense filled tessellation mesh.

    CAD-to-PDF exports often approximate shaded circular symbols or hatched fills
    with dozens of adjacent tiny filled triangles. A standalone filled homerun
    arrowhead sits at the tip of a branch wire with zero (or at most one) adjacent
    filled paths, whereas a tessellation mesh triangle sits next to many filled
    siblings.
    """
    candidates = [
        ah
        for ah in homerun_arrowheads
        if ah.metadata.get("synthetic_segmented_arrowhead")
        and str(ah.metadata.get("paint_operator", "")) in _FILLED_PAINT_OPERATORS
    ]
    if not candidates:
        return set()
    candidate_pages = {ah.page for ah in candidates}
    cell_size = max(radius_pt * 4.0, 12.0)
    filled_by_page_cell: dict[tuple[int, int, int], list[tuple[str, tuple[float, float, float, float]]]] = {}
    for vec in vectors:
        if vec.page not in candidate_pages:
            continue
        if str(vec.metadata.get("paint_operator", "")) not in _FILLED_PAINT_OPERATORS:
            continue
        if not vec.points_pt:
            continue
        bb = _vector_bbox(vec)
        c0 = int(math.floor(bb[0] / cell_size))
        c1 = int(math.floor(bb[2] / cell_size))
        r0 = int(math.floor(bb[1] / cell_size))
        r1 = int(math.floor(bb[3] / cell_size))
        # Skip huge filled background polygons from populating thousands of cells.
        if (c1 - c0 + 1) * (r1 - r0 + 1) > 64:
            continue
        entry = (vec.element_id, bb)
        for cx in range(c0, c1 + 1):
            for cy in range(r0, r1 + 1):
                filled_by_page_cell.setdefault((vec.page, cx, cy), []).append(entry)

    embedded_ids: set[str] = set()
    for ah in candidates:
        bb = _vector_bbox(ah)
        x0, y0, x1, y1 = bb[0] - radius_pt, bb[1] - radius_pt, bb[2] + radius_pt, bb[3] + radius_pt
        c0 = int(math.floor(x0 / cell_size))
        c1 = int(math.floor(x1 / cell_size))
        r0 = int(math.floor(y0 / cell_size))
        r1 = int(math.floor(y1 / cell_size))
        seen_neighbors: set[str] = set()
        for cx in range(c0, c1 + 1):
            for cy in range(r0, r1 + 1):
                for nid, nbb in filled_by_page_cell.get((ah.page, cx, cy), ()):
                    if nid == ah.element_id or nid in seen_neighbors:
                        continue
                    if nbb[0] <= x1 and nbb[2] >= x0 and nbb[1] <= y1 and nbb[3] >= y0:
                        seen_neighbors.add(nid)
                        if len(seen_neighbors) >= min_neighbor_fills:
                            break
                if len(seen_neighbors) >= min_neighbor_fills:
                    break
            if len(seen_neighbors) >= min_neighbor_fills:
                break
        if len(seen_neighbors) >= min_neighbor_fills:
            embedded_ids.add(ah.element_id)
    return embedded_ids


def _shx_letter_a_arrowhead_ids(
    homerun_arrowheads: Sequence[PdfVectorPathObservation],
    vectors: Sequence[PdfVectorPathObservation],
) -> set[str]:
    """Return open non-synthetic arrowhead IDs that are vector-stroked capital 'A' glyphs.

    SHX vector fonts draw an uppercase 'A' as a 3-point open isosceles chevron
    (left foot -> apex -> right foot) paired with a 2-point crossbar segment
    whose endpoints sit strictly on the interiors of the two legs parallel to
    the base. Without filtering, the crossbar seeds a 2-vector branch component
    and emits hundreds of false-positive unresolved homerun arrows on SHX sheets.
    """
    candidates = [
        ah
        for ah in homerun_arrowheads
        if not ah.closed
        and not ah.metadata.get("synthetic_segmented_arrowhead")
        and len(ah.points_pt) == 3
    ]
    if not candidates:
        return set()
    candidate_pages = {ah.page for ah in candidates}
    cell_size = 30.0
    segs_by_cell: dict[tuple[int, int, int], list[PdfVectorPathObservation]] = {}
    for vec in vectors:
        if vec.page not in candidate_pages or vec.closed or len(vec.points_pt) != 2:
            continue
        p0, p1 = vec.points_pt
        cx = int(math.floor((p0[0] + p1[0]) * 0.5 / cell_size))
        cy = int(math.floor((p0[1] + p1[1]) * 0.5 / cell_size))
        segs_by_cell.setdefault((vec.page, cx, cy), []).append(vec)

    letter_a_ids: set[str] = set()
    for ah in candidates:
        b1, apex, b2 = ah.points_pt
        leg1 = math.hypot(b1[0] - apex[0], b1[1] - apex[1])
        leg2 = math.hypot(b2[0] - apex[0], b2[1] - apex[1])
        leg = max(leg1, leg2)
        if leg <= 0.0:
            continue
        base_dx = b2[0] - b1[0]
        base_dy = b2[1] - b1[1]
        base_len = math.hypot(base_dx, base_dy)
        if base_len <= 0.0:
            continue
        tol = max(0.6, leg * 0.08)
        cx = int(math.floor(apex[0] / cell_size))
        cy = int(math.floor(apex[1] / cell_size))
        matched = False
        for dx in (-1, 0, 1):
            if matched:
                break
            for dy in (-1, 0, 1):
                for seg in segs_by_cell.get((ah.page, cx + dx, cy + dy), ()):
                    if seg.element_id == ah.element_id:
                        continue
                    p0, p1 = seg.points_pt
                    d0_1 = _point_segment_distance_pt(p0, b1, apex)
                    d0_2 = _point_segment_distance_pt(p0, b2, apex)
                    d1_1 = _point_segment_distance_pt(p1, b1, apex)
                    d1_2 = _point_segment_distance_pt(p1, b2, apex)
                    if not ((d0_1 <= tol and d1_2 <= tol) or (d0_2 <= tol and d1_1 <= tol)):
                        continue
                    if min(
                        math.hypot(p0[0] - apex[0], p0[1] - apex[1]),
                        math.hypot(p1[0] - apex[0], p1[1] - apex[1]),
                    ) < leg * 0.15:
                        continue
                    if min(
                        math.hypot(p0[0] - b1[0], p0[1] - b1[1]),
                        math.hypot(p0[0] - b2[0], p0[1] - b2[1]),
                        math.hypot(p1[0] - b1[0], p1[1] - b1[1]),
                        math.hypot(p1[0] - b2[0], p1[1] - b2[1]),
                    ) < leg * 0.10:
                        continue
                    sdx = p1[0] - p0[0]
                    sdy = p1[1] - p0[1]
                    slen = math.hypot(sdx, sdy)
                    if slen <= 0.0:
                        continue
                    cos_angle = abs(sdx * base_dx + sdy * base_dy) / (slen * base_len)
                    if cos_angle >= 0.95:
                        letter_a_ids.add(ah.element_id)
                        matched = True
                        break
                if matched:
                    break
    return letter_a_ids


def _shx_text_run_arrowhead_ids(
    homerun_arrowheads: Sequence[PdfVectorPathObservation],
    vectors: Sequence[PdfVectorPathObservation],
) -> set[str]:
    """Return open non-synthetic arrowhead IDs that are vector-stroked chevrons in SHX text runs.

    SHX vector fonts draw glyphs such as uppercase 'V' (and uncrossed chevron strokes)
    as 3-point open axis-aligned chevrons flanked along the same baseline band by
    adjacent character-sized open vector strokes of matching cap height. Any chevron
    whose apex or base midpoint is touched by a longer wire segment is preserved so
    genuine homerun arrowheads near vector annotations are never suppressed.
    """
    candidates = [
        ah
        for ah in homerun_arrowheads
        if not ah.closed
        and not ah.metadata.get("synthetic_segmented_arrowhead")
        and len(ah.points_pt) == 3
    ]
    if not candidates:
        return set()
    candidate_pages = {ah.page for ah in candidates}
    cell_size = 40.0
    small_by_cell: dict[
        tuple[int, int, int], list[tuple[PdfVectorPathObservation, float, float, float, float]]
    ] = {}
    long_segs_by_cell: dict[
        tuple[int, int, int], list[tuple[str, tuple[float, float], tuple[float, float]]]
    ] = {}
    for vec in vectors:
        if vec.page not in candidate_pages or vec.closed or len(vec.points_pt) < 2:
            continue
        x0, y0, x1, y1 = _vector_bbox(vec)
        vw = x1 - x0
        vh = y1 - y0
        if vw <= 40.0 and vh <= 40.0:
            for cx in range(int(math.floor(x0 / cell_size)), int(math.floor(x1 / cell_size)) + 1):
                for cy in range(int(math.floor(y0 / cell_size)), int(math.floor(y1 / cell_size)) + 1):
                    small_by_cell.setdefault((vec.page, cx, cy), []).append((vec, x0, y0, x1, y1))
        else:
            pts = vec.points_pt
            for a, b in zip(pts, pts[1:]):
                if math.hypot(b[0] - a[0], b[1] - a[1]) < 4.0:
                    continue
                sx0, sx1 = (a[0], b[0]) if a[0] <= b[0] else (b[0], a[0])
                sy0, sy1 = (a[1], b[1]) if a[1] <= b[1] else (b[1], a[1])
                for cx in range(int(math.floor(sx0 / cell_size)), int(math.floor(sx1 / cell_size)) + 1):
                    for cy in range(int(math.floor(sy0 / cell_size)), int(math.floor(sy1 / cell_size)) + 1):
                        long_segs_by_cell.setdefault((vec.page, cx, cy), []).append(
                            (vec.element_id, a, b)
                        )

    text_run_ids: set[str] = set()
    for ah in candidates:
        ax0, ay0, ax1, ay1 = _vector_bbox(ah)
        aw = ax1 - ax0
        ah_h = ay1 - ay0
        p0, apex, p2 = ah.points_pt[0], ah.points_pt[1], ah.points_pt[2]
        base_mid = ((p0[0] + p2[0]) * 0.5, (p0[1] + p2[1]) * 0.5)
        dx = apex[0] - base_mid[0]
        dy = apex[1] - base_mid[1]
        if abs(dx) < 0.18 * abs(dy):
            orient = "H"
            cap = ah_h
            glyph_w = aw
        elif abs(dy) < 0.18 * abs(dx):
            orient = "V"
            cap = aw
            glyph_w = ah_h
        else:
            continue
        if cap < 3.0 or cap > 25.0:
            continue
        if glyph_w < 0.3 * cap or glyph_w > 1.3 * cap:
            continue

        touches_wire = False
        acx0 = int(math.floor((ax0 - 2.0) / cell_size))
        acx1 = int(math.floor((ax1 + 2.0) / cell_size))
        acy0 = int(math.floor((ay0 - 2.0) / cell_size))
        acy1 = int(math.floor((ay1 + 2.0) / cell_size))
        for cx in range(acx0, acx1 + 1):
            for cy in range(acy0, acy1 + 1):
                for vid, a, b in long_segs_by_cell.get((ah.page, cx, cy), ()):
                    if vid == ah.element_id:
                        continue
                    if (
                        _point_segment_distance_pt(apex, a, b) <= 1.5
                        or _point_segment_distance_pt(base_mid, a, b) <= 1.5
                    ):
                        touches_wire = True
                        break
                if touches_wire:
                    break
            if touches_wire:
                break
        if touches_wire:
            continue

        if orient == "H":
            sx0, sx1 = ax0 - 3.5 * cap, ax1 + 3.5 * cap
            sy0, sy1 = ay0 - 0.35 * cap, ay1 + 0.35 * cap
        else:
            sx0, sx1 = ax0 - 0.35 * cap, ax1 + 0.35 * cap
            sy0, sy1 = ay0 - 3.5 * cap, ay1 + 3.5 * cap

        seen: set[str] = set()
        neighbors: list[tuple[float, float]] = []
        for cx in range(int(math.floor(sx0 / cell_size)), int(math.floor(sx1 / cell_size)) + 1):
            for cy in range(int(math.floor(sy0 / cell_size)), int(math.floor(sy1 / cell_size)) + 1):
                for vec, vx0, vy0, vx1, vy1 in small_by_cell.get((ah.page, cx, cy), ()):
                    if vec.element_id == ah.element_id or vec.element_id in seen:
                        continue
                    seen.add(vec.element_id)
                    if vx0 > sx1 or vx1 < sx0 or vy0 > sy1 or vy1 < sy0:
                        continue
                    vw = vx1 - vx0
                    vh = vy1 - vy0
                    if orient == "H":
                        if (
                            vy0 >= ay0 - 0.25 * cap
                            and vy1 <= ay1 + 0.25 * cap
                            and vh >= 0.45 * cap
                            and vw <= 1.5 * cap
                            and (vx1 <= ax0 + 0.15 * cap or vx0 >= ax1 - 0.15 * cap)
                        ):
                            neighbors.append((vx0, vx1))
                    else:
                        if (
                            vx0 >= ax0 - 0.25 * cap
                            and vx1 <= ax1 + 0.25 * cap
                            and vw >= 0.45 * cap
                            and vh <= 1.5 * cap
                            and (vy1 <= ay0 + 0.15 * cap or vy0 >= ay1 - 0.15 * cap)
                        ):
                            neighbors.append((vy0, vy1))
        if not neighbors:
            continue
        neighbors.sort()
        slots: list[list[float]] = []
        for s0, s1 in neighbors:
            if not slots or s0 > slots[-1][1] + 0.08 * cap:
                slots.append([s0, s1])
            else:
                slots[-1][1] = max(slots[-1][1], s1)
        if len(slots) >= 2:
            text_run_ids.add(ah.element_id)
    return text_run_ids


def _is_prose_note_callout_leader(
    component: Sequence[PdfVectorPathObservation],
    texts: Sequence[PdfTextObservation],
    *,
    recognized_panels: Sequence[str] = (),
    shelf_tip_radius_pt: float = 14.0,
    circuit_check_radius_pt: float = 40.0,
) -> bool:
    """True when a single 3-point bent leader ends in a horizontal shelf beside prose note text.

    Architectural and electrical callout notes typically use a 3-point leader with a
    sloped shaft pointing to a plan feature and a horizontal text-landing shelf ending
    next to a multi-word descriptive note (e.g. ``(N) FLOOR OUTLET``, ``REPLACE (E)``).
    When no explicit panel/circuit annotation sits near the leader, it is a note callout
    rather than an unlabeled electrical homerun.
    """
    if len(component) != 1:
        return False
    vec = component[0]
    if vec.closed or _vector_contains_bezier(vec) or len(vec.points_pt) != 3:
        return False
    p0, p1, p2 = vec.points_pt
    seg1_horiz = abs(p1[1] - p0[1]) <= 1.0 and abs(p1[0] - p0[0]) >= 6.0
    seg2_horiz = abs(p2[1] - p1[1]) <= 1.0 and abs(p2[0] - p1[0]) >= 6.0
    if seg1_horiz == seg2_horiz:
        return False
    if seg2_horiz:
        if abs(p1[1] - p0[1]) < 2.0:
            return False
        shelf_tip = p2
    else:
        if abs(p2[1] - p1[1]) < 2.0:
            return False
        shelf_tip = p0
    page = vec.page
    has_prose_note = False
    for obs in texts:
        if obs.page != page:
            continue
        if _is_explicit_circuit_annotation(obs.text, recognized_panels=recognized_panels):
            if _point_within_component_distance_pt(
                (obs.x_pt, obs.y_pt), component, circuit_check_radius_pt
            ):
                return False
            continue
        if math.hypot(obs.x_pt - shelf_tip[0], obs.y_pt - shelf_tip[1]) <= shelf_tip_radius_pt:
            words = re.findall(r"[A-Za-z]{3,}", obs.text)
            if len(words) >= 2 or (
                len(words) == 1 and re.search(r"\([NE]\)", obs.text)
            ):
                has_prose_note = True
    return has_prose_note


def _arrowhead_inside_small_closed_box_ids(
    homerun_arrowheads: Sequence[PdfVectorPathObservation],
    vectors: Sequence[PdfVectorPathObservation],
    *,
    min_side_pt: float = 4.0,
    max_short_side_pt: float = 20.0,
    max_long_side_pt: float = 30.0,
    containment_tol_pt: float = 1.0,
) -> set[str]:
    """Return open non-synthetic arrowhead IDs enclosed inside a small closed symbol box.

    Vector-stroked letters such as "V" inside small rectangular device or symbol
    boxes can match the open 3-point chevron geometry of a homerun arrowhead.
    Real homerun arrowheads sit on open branch wire tips rather than fully inside
    a compact closed rectangular symbol frame.
    """
    candidates = [
        ah
        for ah in homerun_arrowheads
        if not ah.closed and not ah.metadata.get("synthetic_segmented_arrowhead")
    ]
    if not candidates:
        return set()
    candidate_pages = {ah.page for ah in candidates}
    boxes_by_page: dict[int, list[tuple[str, tuple[float, float, float, float]]]] = {}
    for vec in vectors:
        if vec.page not in candidate_pages:
            continue
        pts = vec.points_pt
        if not (4 <= len(pts) <= 6):
            continue
        if not vec.closed and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) > 1.0:
            continue
        bb = _vector_bbox(vec)
        w = bb[2] - bb[0]
        h = bb[3] - bb[1]
        short_side = min(w, h)
        long_side = max(w, h)
        if not (min_side_pt <= short_side <= max_short_side_pt and min_side_pt <= long_side <= max_long_side_pt):
            continue
        boxes_by_page.setdefault(vec.page, []).append((vec.element_id, bb))

    enclosed_ids: set[str] = set()
    for ah in candidates:
        page_boxes = boxes_by_page.get(ah.page)
        if not page_boxes:
            continue
        apex = _homerun_arrowhead_apex(ah)
        if apex is None:
            continue
        ax, ay = apex
        ab = _vector_bbox(ah)
        for box_id, (bx0, by0, bx1, by1) in page_boxes:
            if box_id == ah.element_id:
                continue
            if not (bx0 < ax < bx1 and by0 < ay < by1):
                continue
            if (
                ab[0] >= bx0 - containment_tol_pt
                and ab[2] <= bx1 + containment_tol_pt
                and ab[1] >= by0 - containment_tol_pt
                and ab[3] <= by1 + containment_tol_pt
            ):
                enclosed_ids.add(ah.element_id)
                break
    return enclosed_ids


def _detect_segmented_homerun_arrowheads(
    vectors: Sequence[PdfVectorPathObservation],
    *,
    excluded_ids: set[str],
    endpoint_tolerance_pt: float = 0.5,
) -> tuple[list[PdfVectorPathObservation], set[str]]:
    """Assemble 3-segment acute isosceles triangles into homerun arrowheads.

    CAD/Revit PDF exports frequently emit each homerun arrowhead as three
    separate 2-point stroke segments (two equal legs plus a narrow closing
    base) rather than a single 3-point open V polyline. Recognizing those
    triangles and excluding their three constituent segments from branch
    wiring lets homerun components seed from the arrowhead without the
    triangle itself tripping loop-enclosure rejection.
    """
    by_page: dict[int, list[PdfVectorPathObservation]] = {}
    for vector in vectors:
        if (
            vector.closed
            or len(vector.points_pt) != 2
            or vector.element_id in excluded_ids
            or _vector_contains_bezier(vector)
        ):
            continue
        p0, p1 = vector.points_pt
        length = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        if 1.0 <= length <= 25.0:
            by_page.setdefault(vector.page, []).append(vector)

    synthetic: list[PdfVectorPathObservation] = []
    consumed_ids: set[str] = set()
    cell_size = max(endpoint_tolerance_pt * 2.0, 1.0)

    for page in sorted(by_page):
        segs = by_page[page]
        if len(segs) < 3:
            continue
        raw_pts: list[tuple[float, float]] = []
        seg_raw_idx: list[tuple[int, int, float]] = []
        for seg in segs:
            p0, p1 = seg.points_pt
            i0 = len(raw_pts)
            raw_pts.append((float(p0[0]), float(p0[1])))
            i1 = len(raw_pts)
            raw_pts.append((float(p1[0]), float(p1[1])))
            seg_raw_idx.append((i0, i1, math.hypot(p1[0] - p0[0], p1[1] - p0[1])))

        grid: dict[tuple[int, int], list[int]] = {}
        for idx, (x, y) in enumerate(raw_pts):
            grid.setdefault((int(x // cell_size), int(y // cell_size)), []).append(idx)

        parent = list(range(len(raw_pts)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for idx, (x, y) in enumerate(raw_pts):
            bx, by = int(x // cell_size), int(y // cell_size)
            for ox in (-1, 0, 1):
                for oy in (-1, 0, 1):
                    for other in grid.get((bx + ox, by + oy), ()):
                        if other <= idx:
                            continue
                        ox_pt, oy_pt = raw_pts[other]
                        if abs(x - ox_pt) <= endpoint_tolerance_pt and abs(y - oy_pt) <= endpoint_tolerance_pt:
                            if math.hypot(x - ox_pt, y - oy_pt) <= endpoint_tolerance_pt:
                                ra, rb = find(idx), find(other)
                                if ra != rb:
                                    if ra < rb:
                                        parent[rb] = ra
                                    else:
                                        parent[ra] = rb

        node_coords: dict[int, tuple[float, float]] = {}
        adj: dict[int, dict[int, int]] = {}
        seg_nodes: list[tuple[int, int, float]] = []
        for s_idx, (i0, i1, length) in enumerate(seg_raw_idx):
            n0, n1 = find(i0), find(i1)
            if n0 == n1:
                seg_nodes.append((n0, n1, length))
                continue
            node_coords.setdefault(n0, raw_pts[n0])
            node_coords.setdefault(n1, raw_pts[n1])
            adj.setdefault(n0, {})[n1] = s_idx
            adj.setdefault(n1, {})[n0] = s_idx
            seg_nodes.append((n0, n1, length))

        candidates: list[tuple[str, tuple[int, int, int], tuple[float, float], tuple[float, float], tuple[float, float]]] = []
        seen_tri: set[tuple[int, int, int]] = set()
        for n0, neighbors in adj.items():
            if len(neighbors) < 2:
                continue
            nbr_list = sorted(neighbors.keys())
            for a_i in range(len(nbr_list)):
                n1 = nbr_list[a_i]
                if n1 <= n0:
                    continue
                n1_nbrs = adj.get(n1, {})
                for b_i in range(a_i + 1, len(nbr_list)):
                    n2 = nbr_list[b_i]
                    if n2 <= n0 or n2 not in n1_nbrs:
                        continue
                    tri_key = (n0, n1, n2)
                    if tri_key in seen_tri:
                        continue
                    seen_tri.add(tri_key)
                    s01 = neighbors[n1]
                    s02 = neighbors[n2]
                    s12 = n1_nbrs[n2]
                    edges = [
                        (seg_nodes[s01][2], n2, n0, n1, s01),
                        (seg_nodes[s02][2], n1, n0, n2, s02),
                        (seg_nodes[s12][2], n0, n1, n2, s12),
                    ]
                    edges.sort(key=lambda item: item[0])
                    base_len, apex_node, b1_node, b2_node, base_s = edges[0]
                    leg1_len, _, _, _, leg1_s = edges[1]
                    leg2_len, _, _, _, leg2_s = edges[2]
                    if leg1_len < 4.0 or leg2_len > 25.0:
                        continue
                    if (leg2_len - leg1_len) / leg2_len > 0.15:
                        continue
                    if base_len < 1.0 or base_len > 0.6 * leg1_len:
                        continue
                    apex_pt = node_coords[apex_node]
                    b1_pt = node_coords[b1_node]
                    b2_pt = node_coords[b2_node]
                    v1 = (b1_pt[0] - apex_pt[0], b1_pt[1] - apex_pt[1])
                    v2 = (b2_pt[0] - apex_pt[0], b2_pt[1] - apex_pt[1])
                    cross = v1[0] * v2[1] - v1[1] * v2[0]
                    denom = math.hypot(*v1) * math.hypot(*v2)
                    if cross == 0.0 or denom <= 0.0:
                        continue
                    cos_angle = (v1[0] * v2[0] + v1[1] * v2[1]) / denom
                    if cos_angle < 0.7:
                        continue
                    if not _is_symmetric_isosceles_arrowhead((b1_pt, apex_pt, b2_pt)):
                        continue
                    seg_ids = (leg1_s, leg2_s, base_s)
                    sort_key = min(segs[i].element_id for i in seg_ids)
                    candidates.append((sort_key, seg_ids, b1_pt, apex_pt, b2_pt))

        candidates.sort(key=lambda item: item[0])
        for _sort_key, (leg1_s, leg2_s, base_s), b1_pt, apex_pt, b2_pt in candidates:
            v_leg1, v_leg2, v_base = segs[leg1_s], segs[leg2_s], segs[base_s]
            ids = (v_leg1.element_id, v_leg2.element_id, v_base.element_id)
            if any(eid in consumed_ids for eid in ids):
                continue
            consumed_ids.update(ids)
            synthetic.append(
                PdfVectorPathObservation(
                    element_id=v_leg1.element_id,
                    page=v_leg1.page,
                    points_pt=(b1_pt, apex_pt, b2_pt),
                    closed=False,
                    source_kind=v_leg1.source_kind,
                    metadata={**dict(v_leg1.metadata), "synthetic_segmented_arrowhead": True},
                )
            )

    # Also recognize closed filled/stroked acute-isosceles triangles (e.g.
    # CAD/Revit filled homerun arrowheads emitted as a 3- or 4-point closed
    # triangle alongside or instead of three 2-point border segments).
    detected_apices_by_page: dict[int, list[tuple[float, float]]] = {}
    for arrow in synthetic:
        detected_apices_by_page.setdefault(arrow.page, []).append(arrow.points_pt[1])

    for vector in vectors:
        if (
            not vector.closed
            or vector.element_id in excluded_ids
            or vector.element_id in consumed_ids
            or _vector_contains_bezier(vector)
        ):
            continue
        pts = list(vector.points_pt)
        if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= endpoint_tolerance_pt:
            pts = pts[:-1]
        if len(pts) != 3:
            continue
        p0, p1, p2 = (
            (float(pts[0][0]), float(pts[0][1])),
            (float(pts[1][0]), float(pts[1][1])),
            (float(pts[2][0]), float(pts[2][1])),
        )
        edges = [
            (math.hypot(p1[0] - p0[0], p1[1] - p0[1]), p2, p0, p1),
            (math.hypot(p2[0] - p0[0], p2[1] - p0[1]), p1, p0, p2),
            (math.hypot(p2[0] - p1[0], p2[1] - p1[1]), p0, p1, p2),
        ]
        edges.sort(key=lambda item: item[0])
        base_len, apex_pt, b1_pt, b2_pt = edges[0]
        leg1_len = edges[1][0]
        leg2_len = edges[2][0]
        if leg1_len < 4.0 or leg2_len > 25.0:
            continue
        if (leg2_len - leg1_len) / leg2_len > 0.15:
            continue
        if base_len < 1.0 or base_len > 0.6 * leg1_len:
            continue
        v1 = (b1_pt[0] - apex_pt[0], b1_pt[1] - apex_pt[1])
        v2 = (b2_pt[0] - apex_pt[0], b2_pt[1] - apex_pt[1])
        cross = v1[0] * v2[1] - v1[1] * v2[0]
        denom = math.hypot(*v1) * math.hypot(*v2)
        if cross == 0.0 or denom <= 0.0:
            continue
        cos_angle = (v1[0] * v2[0] + v1[1] * v2[1]) / denom
        if cos_angle < 0.7:
            continue
        if not _is_symmetric_isosceles_arrowhead((b1_pt, apex_pt, b2_pt)):
            continue
        consumed_ids.add(vector.element_id)
        existing_apices = detected_apices_by_page.setdefault(vector.page, [])
        if any(
            math.hypot(apex_pt[0] - ex[0], apex_pt[1] - ex[1]) <= 2.0
            for ex in existing_apices
        ):
            continue
        existing_apices.append(apex_pt)
        synthetic.append(
            PdfVectorPathObservation(
                element_id=vector.element_id,
                page=vector.page,
                points_pt=(b1_pt, apex_pt, b2_pt),
                closed=False,
                source_kind=vector.source_kind,
                metadata={**dict(vector.metadata), "synthetic_segmented_arrowhead": True},
            )
        )

    # Also consume any closed filled path (e.g. solid fill rectangle/polygon
    # emitted by PDF vector extractors for a filled arrowhead) whose bounding
    # box falls inside a detected arrowhead's bounding box, so it is not
    # mistaken for an unclaimed closed architectural outline.
    if synthetic:
        fill_ops = {"f", "f*", "F", "B", "B*", "b", "b*"}
        arrow_boxes_by_page: dict[int, list[tuple[float, float, float, float]]] = {}
        for arrow in synthetic:
            xs = [pt[0] for pt in arrow.points_pt]
            ys = [pt[1] for pt in arrow.points_pt]
            arrow_boxes_by_page.setdefault(arrow.page, []).append(
                (min(xs) - 2.0, max(xs) + 2.0, min(ys) - 2.0, max(ys) + 2.0)
            )
        for vector in vectors:
            if (
                not vector.closed
                or vector.element_id in excluded_ids
                or vector.element_id in consumed_ids
                or vector.page not in arrow_boxes_by_page
            ):
                continue
            paint_op = str(vector.metadata.get("paint_operator", ""))
            if paint_op not in fill_ops:
                continue
            vxs = [pt[0] for pt in vector.points_pt]
            vys = [pt[1] for pt in vector.points_pt]
            vx0, vx1, vy0, vy1 = min(vxs), max(vxs), min(vys), max(vys)
            if any(
                vx0 >= ax0 and vx1 <= ax1 and vy0 >= ay0 and vy1 <= ay1
                for ax0, ax1, ay0, ay1 in arrow_boxes_by_page[vector.page]
            ):
                consumed_ids.add(vector.element_id)

    return synthetic, consumed_ids


def _homerun_arrowhead_apex(
    vector: PdfVectorPathObservation,
) -> tuple[float, float] | None:
    if len(vector.points_pt) != 3 or vector.closed:
        return None
    first, apex, last = vector.points_pt
    left = (first[0] - apex[0], first[1] - apex[1])
    right = (last[0] - apex[0], last[1] - apex[1])
    cross = left[0] * right[1] - left[1] * right[0]
    dot = left[0] * right[0] + left[1] * right[1]
    if cross == 0.0 or dot <= 0.0:
        return None
    left_len = math.hypot(left[0], left[1])
    right_len = math.hypot(right[0], right[1])
    if left_len == 0.0 or right_len == 0.0:
        return None
    # Reject nearly-collinear folded-back strokes (< ~3 deg opening angle)
    # such as text-masking or hatching artifacts that are not real V arrowheads,
    # and reject near-90-degree architectural corners (> ~75 deg opening angle)
    # or highly asymmetric V polylines whose apex does not sit over the base.
    denom = left_len * right_len
    if abs(cross) / denom < 0.05 or dot / denom < 0.25:
        return None
    if not _is_symmetric_isosceles_arrowhead(vector.points_pt):
        return None
    # An open, nondegenerate V with an acute tip is an arrowhead regardless of
    # its absolute size on the sheet. Length cutoffs rejected lawful arrows.
    return apex


def _arrowhead_touches_path(
    arrowhead: PdfVectorPathObservation,
    other: PdfVectorPathObservation,
    *,
    tolerance_pt: float,
) -> bool:
    if _paths_touch(arrowhead, other, tolerance_pt=tolerance_pt):
        return True
    if (
        arrowhead.page == other.page
        and arrowhead.metadata.get("synthetic_segmented_arrowhead")
        and len(arrowhead.points_pt) == 3
    ):
        b1, _apex, b2 = arrowhead.points_pt
        base_mid = ((b1[0] + b2[0]) * 0.5, (b1[1] + b2[1]) * 0.5)
        if _point_path_distance_pt(base_mid, other) <= tolerance_pt:
            return True
        other_endpoints = (other.points_pt[0], other.points_pt[-1])
        if any(
            _point_segment_distance_pt(endpoint, b1, b2) <= tolerance_pt
            for endpoint in other_endpoints
        ):
            return True
    return False


def _component_has_homerun_arrowhead(
    component: Sequence[PdfVectorPathObservation],
    arrowheads: Sequence[PdfVectorPathObservation],
    *,
    tolerance_pt: float,
) -> bool:
    return any(
        any(
            _arrowhead_touches_path(arrowhead, branch, tolerance_pt=tolerance_pt)
            or any(
                _point_path_distance_pt(point, branch) <= tolerance_pt
                for point in arrowhead.points_pt
            )
            for branch in component
        )
        for arrowhead in arrowheads
        if _homerun_arrowhead_apex(arrowhead) is not None
    )


def _semantic_text(symbol: PdfSymbolObservation) -> str:
    parts = [symbol.name]
    for key in ("subject", "contents", "native_id"):
        value = symbol.metadata.get(key)
        if value:
            parts.append(str(value))
    return " ".join(parts).replace("/", " ").replace("_", " ").replace("-", " ").upper()


_PASSIVE_LOW_VOLTAGE_DEVICE_TYPES: frozenset[str] = frozenset(
    {
        "data_outlet",
        "catv_outlet",
        "junction_box_data",
        "wap",
    }
)
_LEGEND_INTRO_HEADING_RE = re.compile(
    r"(?:\bAS\s+FOLLOWS\s*:$|\b(?:DESIGNATIONS?|FINISHES?|ABBREVIATIONS?)\s*:$)",
    re.IGNORECASE,
)


def _classify_semantic_text(
    semantic: str,
    rules: Sequence[SymbolRule],
    *,
    ambiguity_margin: float,
) -> tuple[tuple[str, str, float] | None, list[dict[str, Any]]]:
    if _LEGEND_INTRO_HEADING_RE.search(semantic.strip()):
        return None, []
    matches: dict[tuple[str, str], float] = {}
    for rule in rules:
        if re.search(rule.pattern, semantic, re.IGNORECASE):
            key = (rule.entity_kind, rule.canonical_type)
            matches[key] = max(matches.get(key, 0.0), rule.confidence)

    ranked = sorted(
        (
            {"entity_kind": kind, "canonical_type": canonical_type, "confidence": confidence}
            for (kind, canonical_type), confidence in matches.items()
        ),
        key=lambda item: (-item["confidence"], item["entity_kind"], item["canonical_type"]),
    )
    if not ranked:
        return None, []
    if len(ranked) > 1 and ranked[0]["confidence"] - ranked[1]["confidence"] <= ambiguity_margin:
        sentence_parts = re.split(r"(?<=[A-Z0-9]{2})\.\s+", semantic.strip(), maxsplit=1)
        if len(sentence_parts) == 2 and sentence_parts[0] != semantic.strip():
            lead_cls, lead_ranked = _classify_semantic_text(
                sentence_parts[0],
                rules,
                ambiguity_margin=ambiguity_margin,
            )
            if lead_cls is not None:
                return lead_cls, lead_ranked
        if (
            re.search(r"\bFLOOR\b", semantic, re.IGNORECASE)
            and ("device", "data_outlet") in matches
            and any(
                ("device", power_type) in matches
                for power_type in ("receptacle_duplex", "receptacle_quad", "receptacle")
            )
        ):
            combo = ("device", "combination_outlet", 1.0)
            return combo, [
                {"entity_kind": "device", "canonical_type": "combination_outlet", "confidence": 1.0},
                *ranked,
            ]
        return None, ranked
    top = ranked[0]
    return (
        str(top["entity_kind"]),
        str(top["canonical_type"]),
        float(top["confidence"]),
    ), ranked


def _classify_symbol(
    symbol: PdfSymbolObservation,
    rules: Sequence[SymbolRule],
    *,
    ambiguity_margin: float,
) -> tuple[tuple[str, str, float] | None, list[dict[str, Any]]]:
    if symbol.source_kind.startswith("annotation:") and symbol.metadata.get(
        "cad_shx_text"
    ):
        contents = " ".join(str(symbol.metadata.get("contents") or "").split())
        if (
            _NOTE_PREFIX_RE.match(contents)
            or len(contents) > 120
            or len(contents.split()) > 16
        ):
            return None, []
    classification, ranked = _classify_semantic_text(
        _semantic_text(symbol),
        rules,
        ambiguity_margin=ambiguity_margin,
    )
    # Metadata can contain free-form notes and opaque native IDs. A panelboard
    # symbol needs a valid label in the symbol name itself; annotation text is
    # examined separately and cannot establish equipment through its symbol.
    if (
        classification is not None
        and classification[:2] == ("equipment", "panelboard")
        and (
            symbol.source_kind.startswith("annotation:")
            or not any(
                kind == "equipment" and canonical_type == "panelboard"
                for kind, canonical_type, _tag, _confidence in _text_entity_hits(
                    symbol.name.replace("/", " ").replace("_", " ")
                )
            )
        )
    ):
        return None, ranked
    return classification, ranked


def _text_entity_hits(text: str) -> list[tuple[str, str, str, float]]:
    if _NOTE_PREFIX_RE.match(text):
        return []
    if _CIRCUIT_RE.search(text):
        # A circuit callout can name equipment and loads without locating them.
        # Keep those names as circuit evidence, but require independent spatial
        # recognition before materializing canonical equipment or devices.
        return []
    hits: list[tuple[str, str, str, float]] = []
    panel = _PANEL_EQUIPMENT_RE.fullmatch(text)
    if panel:
        raw_tag = panel.group("tag") if panel.group("tag") is not None else panel.group("hyphen_tag")
        tag = _normalize_tag(raw_tag)
        quoted = bool(panel.group("quote"))
        tag_end = panel.end("tag") if panel.group("tag") is not None else panel.end("hyphen_tag")
        has_rating = bool(_EQUIPMENT_RATING_TOKEN_RE.search(text[tag_end:]))
        is_bare_rating = bool(
            not quoted
            and re.fullmatch(r"\d+(?:[.,]\d+)?(?:A|AMP|AMPS|V|VA|KVA|KW|PH)?", tag)
        )
        if not is_bare_rating and tag not in _PANEL_PROSE_TAGS and (
            quoted
            or tag in _PANEL_BARE_TAGS
            or _PANEL_NUMBERED_TAG_RE.fullmatch(tag)
            or (has_rating and _SHORT_ALPHA_TAG_RE.fullmatch(tag))
        ):
            hits.append(("equipment", "panelboard", tag, 0.97))
    else:
        panel_colon = _PANEL_COLON_RATING_RE.match(text)
        if panel_colon and _EQUIPMENT_RATING_TOKEN_RE.match(panel_colon.group("ratings")):
            tag = _normalize_tag(panel_colon.group("tag"))
            quoted = bool(panel_colon.group("quote"))
            if tag not in _PANEL_PROSE_TAGS and (
                quoted
                or tag in _PANEL_BARE_TAGS
                or _PANEL_NUMBERED_TAG_RE.fullmatch(tag)
                or _SHORT_ALPHA_TAG_RE.fullmatch(tag)
            ):
                hits.append(("equipment", "panelboard", tag, 0.97))
    for pattern, canonical_type in _EQUIPMENT_TEXT_RULES:
        for match in pattern.finditer(text):
            groups = match.groupdict()
            raw_tag = groups.get("tag") if groups.get("tag") is not None else groups.get("hyphen_tag")
            if not raw_tag:
                continue
            tag = _normalize_tag(raw_tag)
            quoted = bool(groups.get("quote"))
            if tag in _EQUIPMENT_PROSE_TAGS:
                continue
            # Reject bare electrical ratings like "200A" or "75" unless quoted.
            if not quoted and re.fullmatch(r"\d+(?:[.,]\d+)?(?:A|AMP|AMPS|V|VA|KVA|KW|PH)?", tag):
                continue
            if not (
                quoted
                or tag in _EQUIPMENT_BARE_TAGS
                or _PANEL_NUMBERED_TAG_RE.fullmatch(tag)
            ):
                continue
            hits.append(("equipment", canonical_type, tag, 0.95))
    for pattern, canonical_type in _DEVICE_TEXT_RULES:
        for match in pattern.finditer(text):
            hits.append(("device", canonical_type, _normalize_tag(match.group("tag")), 0.95))
    dedup: dict[tuple[str, str, str], float] = {}
    for kind, canonical_type, tag, confidence in hits:
        key = (kind, canonical_type, tag)
        dedup[key] = max(dedup.get(key, 0.0), confidence)
    return [
        (kind, canonical_type, tag, confidence)
        for (kind, canonical_type, tag), confidence in sorted(dedup.items())
    ]


def _distance_pt(a_x: float, a_y: float, b_x: float, b_y: float) -> float:
    return math.hypot(a_x - b_x, a_y - b_y)


def _vector_contains_bezier(observation: PdfVectorPathObservation) -> bool:
    return bool(observation.metadata.get("curve_commands"))


def _vector_segments(
    observation: PdfVectorPathObservation,
) -> tuple[tuple[tuple[float, float], tuple[float, float]], ...]:
    segments = list(zip(observation.points_pt, observation.points_pt[1:]))
    if observation.closed:
        segments.append((observation.points_pt[-1], observation.points_pt[0]))
    return tuple(segments)


def _point_segment_distance_pt(
    point: tuple[float, float],
    first: tuple[float, float],
    second: tuple[float, float],
) -> float:
    dx = second[0] - first[0]
    dy = second[1] - first[1]
    length_squared = dx * dx + dy * dy
    if length_squared <= 1e-12:
        return _distance_pt(point[0], point[1], first[0], first[1])
    t = max(
        0.0,
        min(
            1.0,
            ((point[0] - first[0]) * dx + (point[1] - first[1]) * dy)
            / length_squared,
        ),
    )
    projected = (first[0] + t * dx, first[1] + t * dy)
    return _distance_pt(point[0], point[1], projected[0], projected[1])


def _is_white_wipeout_mask(vector: PdfVectorPathObservation) -> bool:
    """Return True for unstroked solid-white filled masks (CAD wipeouts)."""
    paint_op = vector.metadata.get("paint_operator")
    if paint_op not in {"f", "f*", "F"}:
        return False
    fill_gray = vector.metadata.get("fill_gray")
    return isinstance(fill_gray, (int, float)) and float(fill_gray) >= 0.98


def _segment_proper_intersection_params(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
) -> tuple[float, float, float] | None:
    """Return (u, v, sin_angle) if segments p1-p2 and q1-q2 intersect cleanly."""
    dx1 = p2[0] - p1[0]
    dy1 = p2[1] - p1[1]
    dx2 = q2[0] - q1[0]
    dy2 = q2[1] - q1[1]
    denom = dx1 * dy2 - dy1 * dx2
    len1 = math.hypot(dx1, dy1)
    len2 = math.hypot(dx2, dy2)
    if len1 <= 1e-9 or len2 <= 1e-9:
        return None
    sin_angle = abs(denom) / (len1 * len2)
    if sin_angle <= 1e-6:
        return None
    qpx = q1[0] - p1[0]
    qpy = q1[1] - p1[1]
    u = (qpx * dy2 - qpy * dx2) / denom
    v = (qpx * dy1 - qpy * dx1) / denom
    if 0.0 <= u <= 1.0 and 0.0 <= v <= 1.0:
        return (u, v, sin_angle)
    return None




def _disambiguate_parallel_homerun_annotations(
    homerun_components: Sequence[Sequence[PdfVectorPathObservation]],
    homerun_arrowheads: Sequence[PdfVectorPathObservation],
    snap_tolerance_pt: float,
    texts: Sequence[PdfTextObservation],
    schedule_text_ids: set[str],
    recognized_panels: set[str],
    radius_pt: float,
    rejected_branch_vector_ids: set[str],
) -> dict[int, PdfTextObservation]:
    """Resolve 1-to-1 arrowhead-to-annotation pairings for parallel homerun clusters.

    When multiple parallel homeruns terminate near one another, the component
    annotation radius can overlap adjacent labels, causing every run in the
    bundle to look conflicted. Only when an overlap cluster has exact k-to-k
    cardinality (2 <= k <= 7) and a unique minimum-total-arrowhead-distance
    bijection with a clear margin over the runner-up do we assign each label
    to its own run. Asymmetric clusters (1 run + 2 labels, or 2 runs + 1 label)
    and symmetric ties are left untouched so downstream fail-closed diagnostics
    still fire.
    """
    import itertools

    arrows_by_page: dict[int, list[PdfVectorPathObservation]] = {}
    for arrow in homerun_arrowheads:
        arrows_by_page.setdefault(arrow.page, []).append(arrow)

    active_comp_indices: list[int] = []
    comp_arrows: dict[int, list[PdfVectorPathObservation]] = {}
    for ci, component in enumerate(homerun_components):
        if not component or rejected_branch_vector_ids.intersection(v.element_id for v in component):
            continue
        page_arrows = arrows_by_page.get(component[0].page, ())
        arrows = [
            arrow
            for arrow in page_arrows
            if any(
                _arrowhead_touches_path(arrow, vec, tolerance_pt=snap_tolerance_pt)
                for vec in component
            )
        ]
        if not arrows:
            continue
        active_comp_indices.append(ci)
        comp_arrows[ci] = arrows

    if len(active_comp_indices) < 2:
        return {}

    explicit_by_page: dict[int, list[PdfTextObservation]] = {}
    for obs in texts:
        if obs.element_id in schedule_text_ids:
            continue
        if _is_explicit_circuit_annotation(obs.text, recognized_panels=recognized_panels):
            explicit_by_page.setdefault(obs.page, []).append(obs)

    comps_by_page: dict[int, list[int]] = {}
    for ci in active_comp_indices:
        comps_by_page.setdefault(homerun_components[ci][0].page, []).append(ci)

    assigned: dict[int, PdfTextObservation] = {}
    for page, page_comps in comps_by_page.items():
        page_anns = explicit_by_page.get(page, [])
        if len(page_comps) < 2 or not page_anns:
            continue

        comp_to_anns: dict[int, set[int]] = {ci: set() for ci in page_comps}
        ann_to_comps: dict[int, set[int]] = {ai: set() for ai in range(len(page_anns))}
        for ci in page_comps:
            comp = homerun_components[ci]
            for ai, obs in enumerate(page_anns):
                if _point_within_component_distance_pt(
                    (obs.x_pt, obs.y_pt),
                    comp,
                    radius_pt,
                ):
                    comp_to_anns[ci].add(ai)
                    ann_to_comps[ai].add(ci)

        visited_comps: set[int] = set()
        visited_anns: set[int] = set()
        for start_ci in page_comps:
            if start_ci in visited_comps or not comp_to_anns[start_ci]:
                continue
            cluster_comps: list[int] = []
            cluster_anns: list[int] = []
            queue_c = [start_ci]
            visited_comps.add(start_ci)
            while queue_c:
                ci = queue_c.pop()
                cluster_comps.append(ci)
                for ai in comp_to_anns[ci]:
                    if ai not in visited_anns:
                        visited_anns.add(ai)
                        cluster_anns.append(ai)
                        for next_ci in ann_to_comps[ai]:
                            if next_ci not in visited_comps:
                                visited_comps.add(next_ci)
                                queue_c.append(next_ci)

            k = len(cluster_comps)
            if k < 2 or k > 7:
                continue
            effective_anns: list[tuple[int, PdfTextObservation]] = []
            if len(cluster_anns) == k:
                effective_anns = [(ai, page_anns[ai]) for ai in cluster_anns]
            elif len(cluster_anns) < k:
                for ai in cluster_anns:
                    split_parts = _split_concatenated_homerun_observation(
                        page_anns[ai],
                        recognized_panels,
                    )
                    if split_parts is not None:
                        effective_anns.extend((ai, part) for part in split_parts)
                    else:
                        effective_anns.append((ai, page_anns[ai]))
                if len(effective_anns) != k:
                    continue
            else:
                continue

            # Precompute arrowhead distances for every (comp, ann) in the cluster.
            cost_matrix: dict[tuple[int, int], float] = {}
            for ci in cluster_comps:
                arrows = comp_arrows[ci]
                for ei, (_, obs) in enumerate(effective_anns):
                    pt = (obs.x_pt, obs.y_pt)
                    cost_matrix[(ci, ei)] = min(
                        _point_segment_distance_pt(pt, s1, s2)
                        for arrow in arrows
                        for s1, s2 in _vector_segments(arrow)
                    )

            best_cost: float | None = None
            second_cost: float | None = None
            best_perm: tuple[int, ...] | None = None
            for perm in itertools.permutations(range(len(effective_anns))):
                valid = True
                total = 0.0
                for ci, ei in zip(cluster_comps, perm):
                    parent_ai = effective_anns[ei][0]
                    if parent_ai not in comp_to_anns[ci]:
                        valid = False
                        break
                    c = cost_matrix[(ci, ei)]
                    if c > radius_pt:
                        valid = False
                        break
                    total += c
                if not valid:
                    continue
                if best_cost is None or total < best_cost:
                    second_cost = best_cost
                    best_cost = total
                    best_perm = perm
                elif second_cost is None or total < second_cost:
                    second_cost = total

            if best_perm is None or best_cost is None:
                continue
            if second_cost is not None:
                if (second_cost - best_cost) < 8.0 or best_cost > second_cost * 0.85:
                    continue
            for ci, ei in zip(cluster_comps, best_perm):
                assigned[ci] = effective_anns[ei][1]

    return assigned


def _detect_conductor_tick_mark_ids(
    circuit_vectors: Sequence[PdfVectorPathObservation],
) -> set[str]:
    """Identify floating diagonal conductor-count tick marks crossing wire runs.

    CAD electrical plans mark hot/neutral/ground conductor counts on homerun
    wires using short parallel diagonal slashes (typically 3-15pt long) that
    cross the wire with both endpoints floating. Because adjacent ticks are
    often spaced closer than the topology snap radius, leaving them in the
    circuit graph causes false parallel-edge cycles (branch_run_not_isolated).
    """
    if not circuit_vectors:
        return set()

    cell_pt = 16.0
    seg_grid: dict[tuple[int, int, int], list[tuple[int, tuple[float, float], tuple[float, float]]]] = {}
    for idx, vec in enumerate(circuit_vectors):
        for p1, p2 in _vector_segments(vec):
            span = _distance_pt(p1[0], p1[1], p2[0], p2[1])
            if span <= 1e-9:
                continue
            steps = max(1, int(span / cell_pt) + 1)
            seen_cells: set[tuple[int, int]] = set()
            for step in range(steps + 1):
                ratio = step / steps
                cx = int((p1[0] + (p2[0] - p1[0]) * ratio) // cell_pt)
                cy = int((p1[1] + (p2[1] - p1[1]) * ratio) // cell_pt)
                seen_cells.add((cx, cy))
            for cx, cy in seen_cells:
                seg_grid.setdefault((vec.page, cx, cy), []).append((idx, p1, p2))

    # Pass 1: find floating 2-point strokes that cleanly cross another wire segment.
    candidates: dict[int, tuple[tuple[float, float], tuple[float, float], float, bool]] = {}
    for idx, vec in enumerate(circuit_vectors):
        if vec.closed or len(vec.points_pt) != 2:
            continue
        a, b = vec.points_pt[0], vec.points_pt[1]
        length = _distance_pt(a[0], a[1], b[0], b[1])
        if not (3.0 <= length <= 15.0):
            continue

        cx_a, cy_a = int(a[0] // cell_pt), int(a[1] // cell_pt)
        cx_b, cy_b = int(b[0] // cell_pt), int(b[1] // cell_pt)
        neighbor_segs: list[tuple[int, tuple[float, float], tuple[float, float]]] = []
        seen_keys: set[tuple[int, tuple[float, float], tuple[float, float]]] = set()
        for cx in range(min(cx_a, cx_b) - 1, max(cx_a, cx_b) + 2):
            for cy in range(min(cy_a, cy_b) - 1, max(cy_a, cy_b) + 2):
                for entry in seg_grid.get((vec.page, cx, cy), ()):
                    if entry[0] == idx or entry in seen_keys:
                        continue
                    seen_keys.add(entry)
                    neighbor_segs.append(entry)

        endpoint_attached = False
        crossed_indices: list[int] = []
        for other_idx, q1, q2 in neighbor_segs:
            if (
                _point_segment_distance_pt(a, q1, q2) <= 0.5
                or _point_segment_distance_pt(b, q1, q2) <= 0.5
            ):
                endpoint_attached = True
                break
            hit = _segment_proper_intersection_params(a, b, q1, q2)
            if hit is not None:
                u, v, sin_angle = hit
                if 0.15 <= u <= 0.85 and 0.02 <= v <= 0.98 and sin_angle >= 0.35:
                    crossed_indices.append(other_idx)

        if endpoint_attached or not crossed_indices:
            continue

        v_lw = vec.metadata.get("line_width_pt")
        thinner_than_crossed = False
        if isinstance(v_lw, (int, float)) and float(v_lw) > 0:
            for other_idx in crossed_indices:
                o_lw = circuit_vectors[other_idx].metadata.get("line_width_pt")
                if isinstance(o_lw, (int, float)) and float(v_lw) < float(o_lw) * 0.75:
                    thinner_than_crossed = True
                    break
        candidates[idx] = (a, b, length, thinner_than_crossed)

    if not candidates:
        return set()

    # Pass 2: confirm via thinner stroke weight or parallel floating sibling tick.
    confirmed_ids: set[str] = set()
    by_page: dict[int, list[int]] = {}
    for idx in candidates:
        by_page.setdefault(circuit_vectors[idx].page, []).append(idx)

    for page_indices in by_page.values():
        for i in page_indices:
            a1, b1, len1, thinner = candidates[i]
            if thinner:
                confirmed_ids.add(circuit_vectors[i].element_id)
                continue
            dx1, dy1 = (b1[0] - a1[0]) / len1, (b1[1] - a1[1]) / len1
            mid1_x, mid1_y = (a1[0] + b1[0]) * 0.5, (a1[1] + b1[1]) * 0.5
            for j in page_indices:
                if i == j:
                    continue
                a2, b2, len2, _ = candidates[j]
                if not (0.7 <= (len2 / len1) <= 1.43):
                    continue
                mid2_x, mid2_y = (a2[0] + b2[0]) * 0.5, (a2[1] + b2[1]) * 0.5
                if _distance_pt(mid1_x, mid1_y, mid2_x, mid2_y) > 8.0:
                    continue
                dx2, dy2 = (b2[0] - a2[0]) / len2, (b2[1] - a2[1]) / len2
                if abs(dx1 * dx2 + dy1 * dy2) < 0.95:
                    continue
                perp = abs((mid2_x - mid1_x) * (-dy1) + (mid2_y - mid1_y) * dx1)
                if 0.5 <= perp <= 6.0:
                    confirmed_ids.add(circuit_vectors[i].element_id)
                    break

    return confirmed_ids


def _point_path_distance_pt(
    point: tuple[float, float],
    observation: PdfVectorPathObservation,
) -> float:
    return min(
        _point_segment_distance_pt(point, first, second)
        for first, second in _vector_segments(observation)
    )


def _point_within_path_distance_pt(
    point: tuple[float, float],
    observation: PdfVectorPathObservation,
    tolerance_pt: float,
) -> bool:
    px, py = point
    pts = observation.points_pt
    n = len(pts)
    if n == 2 and not observation.closed:
        x0, y0 = pts[0]
        x1, y1 = pts[1]
        if (
            px < (x0 if x0 < x1 else x1) - tolerance_pt
            or px > (x0 if x0 > x1 else x1) + tolerance_pt
            or py < (y0 if y0 < y1 else y1) - tolerance_pt
            or py > (y0 if y0 > y1 else y1) + tolerance_pt
        ):
            return False
        return _point_segment_distance_pt(point, pts[0], pts[1]) <= tolerance_pt
    if n >= 2:
        min_x = min(pt[0] for pt in pts)
        max_x = max(pt[0] for pt in pts)
        if px < min_x - tolerance_pt or px > max_x + tolerance_pt:
            return False
        min_y = min(pt[1] for pt in pts)
        max_y = max(pt[1] for pt in pts)
        if py < min_y - tolerance_pt or py > max_y + tolerance_pt:
            return False
    return _point_path_distance_pt(point, observation) <= tolerance_pt


def _point_within_component_distance_pt(
    point: tuple[float, float],
    component: Sequence[PdfVectorPathObservation],
    tolerance_pt: float,
) -> bool:
    return any(
        _point_within_path_distance_pt(point, vector, tolerance_pt)
        for vector in component
    )


def _paths_touch(
    first: PdfVectorPathObservation,
    second: PdfVectorPathObservation,
    *,
    tolerance_pt: float,
) -> bool:
    if first.page != second.page:
        return False
    f_min_x, f_min_y, f_max_x, f_max_y = _vector_bbox(first)
    s_min_x, s_min_y, s_max_x, s_max_y = _vector_bbox(second)
    if (
        f_max_x + tolerance_pt < s_min_x
        or s_max_x + tolerance_pt < f_min_x
        or f_max_y + tolerance_pt < s_min_y
        or s_max_y + tolerance_pt < f_min_y
    ):
        return False
    first_endpoints = (first.points_pt[0], first.points_pt[-1])
    second_endpoints = (second.points_pt[0], second.points_pt[-1])
    return any(
        _point_path_distance_pt(endpoint, second) <= tolerance_pt
        for endpoint in first_endpoints
    ) or any(
        _point_path_distance_pt(endpoint, first) <= tolerance_pt
        for endpoint in second_endpoints
    )


def _topology_candidate_pairs(
    vectors: Sequence[PdfVectorPathObservation],
    tolerance_pt: float,
) -> Iterable[tuple[int, int]]:
    """Pairs whose path bounds are close enough for the exact touch test.

    A touching endpoint lies on or within ``tolerance_pt`` of the other
    path, so their bounding boxes must be that close on both axes. Sweep in
    x order and keep only overlapping prior boxes; the exact path test still
    makes every connectivity decision. Indices refer to the source order.
    """

    bounds = [_vector_bbox(vector) for vector in vectors]
    by_page: dict[int, list[int]] = {}
    for index, vector in enumerate(vectors):
        by_page.setdefault(vector.page, []).append(index)
    for page in sorted(by_page):
        active: list[int] = []
        for index in sorted(by_page[page], key=lambda item: (bounds[item][0], item)):
            min_x, min_y, _max_x, max_y = bounds[index]
            active = [prior for prior in active if bounds[prior][2] >= min_x - tolerance_pt]
            for prior in active:
                prior_min_y, prior_max_y = bounds[prior][1], bounds[prior][3]
                if prior_max_y < min_y - tolerance_pt or max_y < prior_min_y - tolerance_pt:
                    continue
                yield (prior, index) if prior < index else (index, prior)
            active.append(index)


def _paths_cross_or_touch(
    first: PdfVectorPathObservation,
    second: PdfVectorPathObservation,
    *,
    tolerance_pt: float,
) -> bool:
    """Include mid-segment crossings, which endpoint-only contact misses."""
    if first.page != second.page:
        return False

    def side(
        start: tuple[float, float],
        end: tuple[float, float],
        point: tuple[float, float],
    ) -> float:
        return (
            (end[0] - start[0]) * (point[1] - start[1])
            - (end[1] - start[1]) * (point[0] - start[0])
        )

    for a, b in _vector_segments(first):
        for c, d in _vector_segments(second):
            if (
                max(a[0], b[0]) + tolerance_pt < min(c[0], d[0])
                or max(c[0], d[0]) + tolerance_pt < min(a[0], b[0])
                or max(a[1], b[1]) + tolerance_pt < min(c[1], d[1])
                or max(c[1], d[1]) + tolerance_pt < min(a[1], b[1])
            ):
                continue
            if any(
                _point_segment_distance_pt(point, start, end) <= tolerance_pt
                for point, start, end in ((a, c, d), (b, c, d), (c, a, b), (d, a, b))
            ):
                return True

            if (
                side(a, b, c) * side(a, b, d) < 0
                and side(c, d, a) * side(c, d, b) < 0
            ):
                return True
    return False


def _simple_rectangle_marker(
    observation: PdfVectorPathObservation,
) -> tuple[float, float, float] | None:
    if _vector_contains_bezier(observation):
        return None
    if not observation.closed or len(observation.points_pt) != 4:
        return None
    points = observation.points_pt
    edges = [
        (points[(index + 1) % 4][0] - points[index][0],
         points[(index + 1) % 4][1] - points[index][1])
        for index in range(4)
    ]
    lengths = [math.hypot(dx, dy) for dx, dy in edges]
    if min(lengths) < 2.0 or max(lengths) > 72.0:
        return None
    if abs(lengths[0] - lengths[2]) > 0.5 or abs(lengths[1] - lengths[3]) > 0.5:
        return None
    for first, second in zip(edges, edges[1:] + edges[:1]):
        dot = first[0] * second[0] + first[1] * second[1]
        if abs(dot) > 1e-3 * math.hypot(*first) * math.hypot(*second):
            return None
    center_x = sum(point[0] for point in points) / 4.0
    center_y = sum(point[1] for point in points) / 4.0
    half_diagonal = 0.5 * math.hypot(lengths[0], lengths[1])
    return center_x, center_y, half_diagonal


def _merge_provenance(
    *groups: Iterable[Provenance],
) -> tuple[Provenance, ...]:
    unique: dict[tuple[str, str, str | None, int | None, str | None], Provenance] = {}
    for group in groups:
        for item in group:
            key = (
                item.source_kind,
                item.source_id,
                item.source_element_id,
                item.page,
                item.method,
            )
            unique.setdefault(key, item)
    return tuple(
        sorted(
            unique.values(),
            key=lambda item: (
                item.page or 0,
                item.source_element_id or "",
                item.method or "",
                item.source_kind,
            ),
        )
    )



_GLYPH_PATH_MAX_EXTENT_PT = 54.0
_GLYPH_CLUSTER_GAP_PT = 2.5
# Candidate lookup only: full path boxes are registered, so cell size does not
# decide connectivity. A gap-scale grid avoids broad quadratic candidate buckets.
_GLYPH_CLUSTER_INDEX_CELL_PT = max(4.0 * _GLYPH_CLUSTER_GAP_PT, 1.0)
_LEGEND_LABEL_HORIZONTAL_DISTANCE_PT = 120.0
_LEGEND_ROW_VERTICAL_TOLERANCE_PT = 12.0
_LEGEND_TITLE_REGION_RADIUS_PT = 320.0
_LEGEND_LEADER_ENDPOINT_RADIUS_PT = 54.0
_LEGEND_TABLE_COLUMN_TOLERANCE_PT = 24.0
_LEGEND_TABLE_LABEL_COLUMN_TOLERANCE_PT = 48.0
_LEGEND_TABLE_ROW_GAP_PT = 84.0
_LEGEND_TABLE_MIN_ROWS = 3
_LEGEND_MAX_LABEL_CHARS = 105
_LEGEND_MAX_LABEL_WORDS = 18
_LEGEND_SECTION_HEADING_MAX_CHARS = 80
_LEGEND_SECTION_HEADING_MAX_WORDS = 8
_LEGEND_HEADER_ROW_VERTICAL_TOLERANCE_PT = 10.0
_LEGEND_RULE_AXIS_TOLERANCE_PT = 1.5
_LEGEND_RULE_EDGE_TOLERANCE_PT = 12.0
_LEGEND_TABLE_HEADER_MAX_HEIGHT_PT = 42.0
_LEGEND_TABLE_MAX_ROW_HEIGHT_PT = 60.0
_PAGE_FRAME_MIN_MEDIA_AREA_RATIO = 0.85
_PAGE_FRAME_MIN_DIMENSION_PT = 300.0
_NOTES_COLUMN_START_FRACTION = 0.68
_NOTES_TITLE_BAND_MAX_FRACTION = 0.12
_FIELD_STATUS_RADIUS_PT = 28.0
_FIELD_STATUS_AMBIGUITY_PT = 2.0
_GLYPH_MATCH_ABSOLUTE_FLOOR = 0.45
_GLYPH_MATCH_SCORE_MIN = 0.55
_GLYPH_MATCH_MARGIN_MIN = 0.12
_GLYPH_MATCH_STRONG_SCORE = 0.75
_GLYPH_MATCH_NEAR_TIE_MARGIN = _GLYPH_MATCH_MARGIN_MIN
_GLYPH_RESAMPLE_STEP = 0.04
_GLYPH_CHAMFER_DISTANCE_SCALE = 0.30
# Below this covariance eigenvalue ratio a cloud has no principal axis:
# circles, squares, regular hexagons, equilateral triangles, and plus or X
# glyphs all sit near 1.0 there, and the axis formula returns resampling
# noise instead of an orientation. Such comparisons de-rotate by sweep.
_CLOUD_ISOTROPIC_EIGENVALUE_RATIO = 1.1
# Coarse de-rotation sweep for isotropic clouds: fixed 5-degree order over
# the full turn, ties keeping the smallest angle.
_CLOUD_ROTATION_SWEEP_STEP_DEGREES = 5
_CLOUD_SWEEP_SAMPLE_POINTS = 64
# A swept comparison runs only inside the ambiguous band. At or under the
# strong-score distance the pair has already decided (the strong bar
# confirms regardless of margins, so a sweep cannot change the outcome),
# and a rotation-invariant radial-profile gap beyond the match-minimum
# distance means no rotation can land the pair at the confirm minimum --
# clouds that coincide under some rotation have identical radius
# multisets, so their sorted radial profiles coincide too.
_SWEEP_STRONG_DISTANCE = (
    (1.0 - _GLYPH_MATCH_STRONG_SCORE) * _GLYPH_CHAMFER_DISTANCE_SCALE
)
_SWEEP_PROFILE_GAP_MAX = (
    (1.0 - _GLYPH_MATCH_SCORE_MIN) * _GLYPH_CHAMFER_DISTANCE_SCALE
)
_SWEEP_PROFILE_QUANTILES = 32
# Maximum combined distance between a sweep sample and its own mirror for
# the cloud to count as mirror-symmetric, where the mirrored variant is a
# rotation the unmirrored sweep already covers. Sample-phase noise for
# symmetric glyphs sits near 0.05; chiral shapes exceed 0.3.
_CLOUD_MIRROR_SYMMETRY_MAX_DISTANCE = 0.15
_ANNOTATION_CODE_MAX_CHARS = 16
_UNREGISTERED_PAGE_TILE_OFFSET_M = 100.0
_LEGEND_TITLE_WORDS = frozenset({"LEGEND", "SYMBOL", "SYMBOLS"})
_LEGEND_REJECTED_HEADING_WORDS = frozenset(
    {
        "KEYNOTE",
        "KEYNOTES",
        "SCHEDULE",
        "PANEL",
        "NOTES",
        "ABBREVIATIONS",
        "DETAIL",
    }
)
_LEGEND_SHEET_ID_RE = re.compile(
    r"\bE(?:-\d{1,4}(?:\.\d{1,3})?|\d{1,3}(?:\.\d{1,3})?)\b",
    re.IGNORECASE,
)
_LEGEND_ONLY_SHEET_TITLE_RE = re.compile(
    r"^\s*(?:ELECTRICAL\s+)?(?:"
    r"SYMBOLS?\s+LIST|LEGEND\s+SHEET|"
    r"(?:SYMBOLS?|LEGEND)"
    r"(?:(?:\s*,\s*(?:(?:AND|&)\s+)?|\s+(?:AND|&)\s+)"
    r"(?:LEGEND|SYMBOLS?|ABBREVIATIONS?|GENERAL\s+NOTES?|NOTES?|SCHEDULES?|"
    r"RISER(?:\s+DIAGRAM)?|(?:SINGLE|ONE)[\s-]+LINE(?:\s+DIAGRAM)?|DETAILS?))+"
    r")\s*$",
    re.IGNORECASE,
)
_PLAN_OR_DIAGRAM_SHEET_TITLE_RE = re.compile(
    r"^\s*(?:(?:EXISTING|NEW|DEMOLITION|DEMO|ELECTRICAL|POWER|LIGHTING|FLOOR|ROOF|SITE|"
    r"REFLECTED\s+CEILING|RCP|FIRE\s+ALARM|LOW\s+VOLTAGE|TELECOM|COMMUNICATIONS?|"
    r"LEVEL\s+\S+|\d+(?:ST|ND|RD|TH)\s+FLOOR)\s+)+"
    r"(?:PLAN|PLANS)(?:\s*\d+)?\s*$",
    re.IGNORECASE,
)


def _stacked_title_candidates(page_texts: Sequence[PdfTextObservation]) -> list[str]:
    candidates: list[str] = []
    normalized: list[tuple[PdfTextObservation, str]] = []
    for obs in page_texts:
        norm = " ".join(obs.text.split())
        if norm:
            candidates.append(norm)
            normalized.append((obs, norm))
    ordered = sorted(normalized, key=lambda item: (-item[0].y_pt, item[0].x_pt))
    for idx, (head_obs, head_text) in enumerate(ordered):
        upper = head_text.upper()
        if not any(
            token in upper
            for token in (
                "LEGEND",
                "SYMBOL",
                "PLAN",
                "POWER",
                "LIGHTING",
                "ELECTRICAL",
                "FLOOR",
                "ROOF",
                "SITE",
                "LEVEL",
                "SINGLE",
                "ONE",
                "RISER",
                "PANEL",
                "SCHEDULE",
            )
        ):
            continue
        if len(head_text) > 48:
            continue
        chain_texts = [head_text]
        prev_obs = head_obs
        for next_obs, next_text in ordered[idx + 1 :]:
            dy = prev_obs.y_pt - next_obs.y_pt
            max_dy = max(36.0, (prev_obs.font_size_pt or 14.0) * 2.5)
            if dy > max_dy:
                break
            if dy <= 0.5:
                continue
            max_dx = max(24.0, (prev_obs.font_size_pt or 14.0) * 1.5)
            if abs(next_obs.x_pt - prev_obs.x_pt) > max_dx:
                continue
            if (
                prev_obs.font_size_pt is not None
                and next_obs.font_size_pt is not None
                and abs(next_obs.font_size_pt - prev_obs.font_size_pt)
                > max(2.0, prev_obs.font_size_pt * 0.25)
            ):
                continue
            if len(next_text) > 48:
                continue
            chain_texts.append(next_text)
            candidates.append(" ".join(chain_texts))
            prev_obs = next_obs
            if len(chain_texts) >= 4:
                break
    return candidates


def _legend_only_pages(
    texts: Sequence[PdfTextObservation],
    active_legend_pages: Iterable[int],
) -> set[int]:
    active = set(active_legend_pages)
    if not active:
        return set()
    by_page: dict[int, list[PdfTextObservation]] = {}
    for obs in texts:
        if obs.page in active:
            by_page.setdefault(obs.page, []).append(obs)
    result: set[int] = set()
    for page, page_texts in by_page.items():
        lines = _stacked_title_candidates(page_texts)
        if any(_LEGEND_ONLY_SHEET_TITLE_RE.fullmatch(line) for line in lines) and not any(
            _PLAN_OR_DIAGRAM_SHEET_TITLE_RE.fullmatch(line) for line in lines
        ):
            result.add(page)
    return result


_SINGLE_LINE_CIRCUIT_SHEET_TITLE_RE = re.compile(
    r"^\s*(?:(?:EXISTING|NEW|ELECTRICAL|POWER|MAIN|NORMAL|EMERGENCY|DEMOLITION|DEMO)\s+)*"
    r"(?:"
    r"(?:SINGLE[\s-]+LINE|ONE[\s-]+LINE|RISER)\s+(?:DIAGRAM|SCHEMATIC|DRAWING)"
    r"(?:\s*\([^)]*\))?"
    r"(?:\s*[-\u2013]\s*(?:NEW|EXISTING|DEMO|DEMOLITION|CONT(?:INUED|\.)?))?"
    r"|(?:SINGLE[\s-]+LINE|ONE[\s-]+LINE)"
    r"(?:\s*(?:&|AND)\s*(?:CALCULATIONS?|LOAD\s+CALCULATIONS?|SCHEDULES?|PANEL(?:BOARD)?\s+SCHEDULES?))+"
    r")(?:\s*\d+)?\s*$",
    re.IGNORECASE,
)
_PANEL_SCHEDULE_CIRCUIT_SHEET_TITLE_RE = re.compile(
    r"^\s*(?:(?:EXISTING|NEW|ELECTRICAL|POWER|MAIN|NORMAL|EMERGENCY|DEMOLITION|DEMO)\s+)*"
    r"PANEL(?:BOARD)?\s+SCHEDULES?(?:\s*(?:&|AND)\s*(?:DETAILS?|NOTES?|LOAD\s+CALCULATIONS?))*"
    r"(?:\s*\d+)?\s*$",
    re.IGNORECASE,
)
_NON_PLAN_CIRCUIT_SHEET_TITLE_RE = re.compile(
    rf"(?:{_SINGLE_LINE_CIRCUIT_SHEET_TITLE_RE.pattern})|(?:{_PANEL_SCHEDULE_CIRCUIT_SHEET_TITLE_RE.pattern})",
    re.IGNORECASE,
)


def _non_plan_circuit_excluded_pages(
    texts: Sequence[PdfTextObservation],
    pages: Iterable[int],
    device_pages: set[int],
) -> set[int]:
    selected = set(pages)
    if not selected:
        return set()
    by_page: dict[int, list[PdfTextObservation]] = {}
    for obs in texts:
        if obs.page in selected:
            by_page.setdefault(obs.page, []).append(obs)
    result: set[int] = set()
    for page, page_texts in by_page.items():
        lines = _stacked_title_candidates(page_texts)
        if any(_PLAN_OR_DIAGRAM_SHEET_TITLE_RE.fullmatch(line) for line in lines):
            continue
        if any(_SINGLE_LINE_CIRCUIT_SHEET_TITLE_RE.fullmatch(line) for line in lines):
            result.add(page)
        elif page not in device_pages and any(
            _PANEL_SCHEDULE_CIRCUIT_SHEET_TITLE_RE.fullmatch(line) for line in lines
        ):
            result.add(page)
    return result
_LEGEND_REFERENCE_PREFIX_RE = re.compile(
    r"^\s*(?:SEE|REFER(?:\s+TO)?|REFERENCE)\b",
    re.IGNORECASE,
)
_LEGEND_REFERENCE_CUE_RE = re.compile(
    r"\b(?:SEE|REFER(?:\s+TO)?|REFERENCE|LEGEND\s+(?:ON|AT|SHEET))\b",
    re.IGNORECASE,
)
_LEGEND_INLINE_REFERENCE_RE = re.compile(
    r"\b(?:SEE|REFER(?:\s+TO)?|REFERENCE)\b[^.]*\b(?:LEGEND|SYMBOLS?)\b|\bLEGEND\s+(?:ON|AT|SHEET)\b",
    re.IGNORECASE,
)
_FIELD_STATUS_RE = re.compile(r"^\s*(?P<status>[ENR])\s*$", re.IGNORECASE)
_FIELD_HEIGHT_TAG_RE = re.compile(
    r'^\s*\+\s*\d+(?:\.\d+)?\s*(?:"|IN(?:CH(?:ES)?)?)?\s*$',
    re.IGNORECASE,
)
_FIELD_CIRCUIT_COUNT_RE = re.compile(r"^\s*#?\s*\d+\s*$")
_FIELD_STATUS_MEANINGS: Mapping[str, str] = {
    "E": "existing_to_remain",
    "N": "new",
    "R": "existing_to_be_removed",
}

# Scope of work comes from the sheet's own status legend, not from a fixed
# letter convention: one set uses R for "removed", another for "removed and
# salvaged for relocation". A legend row is a single marker letter immediately
# left of its meaning on the same baseline, or "R = MEANING" in one string.
SCOPE_NEW = "new"
SCOPE_RELOCATED = "relocated"
SCOPE_EXISTING = "existing_to_remain"
SCOPE_REMOVED = "removed"
SCOPE_UNRESOLVED = "unresolved"
_SCOPE_LEGEND_INLINE_RE = re.compile(r"^\(?(?P<marker>[ENR])\)?\s*[-=:]\s*(?P<meaning>.+)$")
_SCOPE_LEGEND_ROW_Y_PT = 3.0
_SCOPE_LEGEND_ROW_GAP_PT = 60.0
_SCOPE_LEGEND_MAX_MEANING_CHARS = 64


def _scope_meaning(text: str) -> str | None:
    """Map one legend meaning phrase to a scope-of-work status."""

    upper = " ".join(text.upper().split())
    if len(upper) > _SCOPE_LEGEND_MAX_MEANING_CHARS:
        return None
    upper = _INDICATES_PREFIX_RE.sub("", upper.rstrip("."))
    if "RELOCAT" in upper:
        return SCOPE_RELOCATED
    if _DEMO_CUE_RE.search(upper):
        return SCOPE_REMOVED
    if _EXISTING_STATUS_RE.fullmatch(upper):
        return SCOPE_EXISTING
    if _NEW_STATUS_RE.fullmatch(upper):
        return SCOPE_NEW
    return None


def _scope_status_legends(
    texts: Sequence[PdfTextObservation],
) -> dict[int, dict[str, list[tuple[str, tuple[str, ...], str]]]]:
    """Per page: marker letter -> [(scope, source element ids, meaning text)]."""

    legends: dict[int, dict[str, list[tuple[str, tuple[str, ...], str]]]] = {}
    by_page: dict[int, list[PdfTextObservation]] = {}
    for observation in texts:
        by_page.setdefault(observation.page, []).append(observation)
    for page, observations in sorted(by_page.items()):
        for observation in observations:
            inline = _SCOPE_LEGEND_INLINE_RE.fullmatch(" ".join(observation.text.split()))
            if inline:
                scope = _scope_meaning(inline.group("meaning"))
                if scope is not None:
                    legends.setdefault(page, {}).setdefault(inline.group("marker"), []).append(
                        (scope, (observation.element_id,), inline.group("meaning").strip())
                    )
                continue
            status = _FIELD_STATUS_RE.fullmatch(observation.text)
            if status is None:
                continue
            row = [
                other for other in observations
                if other is not observation
                and abs(other.y_pt - observation.y_pt) <= _SCOPE_LEGEND_ROW_Y_PT
                and 0.0 < other.x_pt - observation.x_pt <= _SCOPE_LEGEND_ROW_GAP_PT
            ]
            if not row:
                continue
            meaning = min(row, key=lambda item: (item.x_pt - observation.x_pt, item.element_id))
            scope = _scope_meaning(meaning.text)
            if scope is None:
                continue
            legends.setdefault(page, {}).setdefault(status.group("status").upper(), []).append(
                (scope, (observation.element_id, meaning.element_id), meaning.text.strip())
            )
    return legends


def _scope_status_attributes(
    status: str | None,
    status_source_element_id: str | None,
    page: int,
    legends: Mapping[int, Mapping[str, Sequence[tuple[str, tuple[str, ...], str]]]],
) -> dict[str, Any]:
    """Resolve one device's scope from its marker and its own sheet's legend."""

    if status is None:
        return {
            "scope_status": SCOPE_UNRESOLVED,
            "scope_reason": "no_scope_marker",
        }
    entries = legends.get(page, {}).get(status, ())
    scopes = sorted({scope for scope, _, _ in entries})
    evidence = {
        "scope_marker": status,
        "scope_marker_source_element_id": status_source_element_id,
    }
    if not scopes:
        return {**evidence, "scope_status": SCOPE_UNRESOLVED, "scope_reason": "scope_marker_undefined"}
    legend_ids = sorted({element for _, ids, _ in entries for element in ids})
    if len(scopes) > 1:
        return {
            **evidence,
            "scope_status": SCOPE_UNRESOLVED,
            "scope_reason": "scope_legend_conflict",
            "scope_legend_source_element_ids": legend_ids,
        }
    return {
        **evidence,
        "scope_status": scopes[0],
        "scope_method": "sheet status legend",
        "scope_legend_text": sorted({text for _, _, text in entries})[0],
        "scope_legend_source_element_ids": legend_ids,
    }

# Cross-discipline scope (#181): a wiring item the electrical side owns is
# sometimes printed only within another trade's package -- duct-mounted smoke
# detection shown with the mechanical work is the classic example. Reading
# such an item off that sheet is legitimate only when the electrical legend
# itself claims the type; a symbol printed on a foreign sheet is not scope on
# its own. Which trade owns a page is decided by the electrical lane's one
# shared sheet-identity function, sheet_selection.sheet_identity (printed
# discipline-prefixed sheet number, frequency vote, title-block tie-break);
# this module keeps no second sheet-id definition.
# A row counts as electrical scope even on a foreign sheet when its own text
# names the electrical side as responsible. The documented phrase list:
#   WIRED BY E (also with E.C. or EC after it)
#   BY ELECTRICAL
#   BY E.C. / BY EC (a bare BY E matches too)
#   the contractor name, matched as ELECTRICAL\s+CONTRACTOR
#   FURNISHED BY M, MECH or MECHANICAL, paired with INSTALLED BY E;
#     the furnished half alone never claims electrical scope
_CROSS_DISCIPLINE_RESPONSIBILITY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bWIRED\s+BY\s+(?:THE\s+)?E\.?C?\.?\b", re.IGNORECASE),
    re.compile(r"\bBY\s+E\.?C?\.?\b", re.IGNORECASE),
    re.compile(r"\bBY\s+ELECTRICAL\b", re.IGNORECASE),
    re.compile(r"\bELECTRICAL\s+CONTRACTOR\b", re.IGNORECASE),
)
_CROSS_DISCIPLINE_FURNISHED_BY_MECH_RE = re.compile(
    r"\bFURNISHED\s+BY\s+(?:THE\s+)?M(?:ECH(?:ANICAL)?)?\.?\b",
    re.IGNORECASE,
)
_CROSS_DISCIPLINE_INSTALLED_BY_ELECTRICAL_RE = re.compile(
    r"\bINSTALLED\s+BY\s+(?:THE\s+)?E(?:\.?C?\.?|LECTRICAL)\b",
    re.IGNORECASE,
)
# Types the electrical legend claims cross-discipline even without a printed
# responsibility phrase. Starts with duct smoke detectors and grows only by
# explicit, documented change.
CROSS_DISCIPLINE_DEFAULT_TYPES: frozenset[str] = frozenset(
    {"duct_smoke_detector"}
)
# A device kept from a non-electrical sheet was not located by electrical
# recognition on an electrical sheet; its type evidence is legend-scoped, so
# its confidence never exceeds this cap.
CROSS_DISCIPLINE_MAX_CONFIDENCE = 0.6
# Same default ambiguity margin as ElectricalPdfImporter: a legend row that
# ties between two types defines neither.
_ELECTRICAL_SCOPE_AMBIGUITY_MARGIN = 0.08


@dataclass(frozen=True, slots=True)
class ElectricalScopeTypes:
    """Electrical legend scope read from a document's E-discipline sheets.

    ``defined`` lists every canonical type an E-sheet legend row classifies
    as. ``cross_discipline`` is the subset the electrical legend explicitly
    claims from other disciplines (rows carrying a responsibility phrase),
    unioned with ``CROSS_DISCIPLINE_DEFAULT_TYPES``.
    """

    defined: frozenset[str]
    cross_discipline: frozenset[str]


def _page_sheet_identities(
    document: PdfElectricalDocument,
) -> dict[int, tuple[str | None, str]]:
    """Per page (1-based, in page order): ``(sheet_id, discipline)``.

    Delegates to the lane's shared
    :func:`oabm.importers.pdf_electrical.sheet_selection.sheet_identity`.
    ``sheet_selection`` imports this module at load time, so the import is
    deferred to call time to keep the module graph acyclic at import.
    """

    from oabm.importers.pdf_electrical.sheet_selection import sheet_identity

    return {
        page: sheet_identity(document, page)
        for page in range(1, document.page_count + 1)
    }


def printed_sheet_ids(document: PdfElectricalDocument) -> dict[int, str]:
    """Map every page that prints a sheet id to that id, in page order.

    The id is the one the shared sheet-identity function chose
    (:func:`oabm.importers.pdf_electrical.sheet_selection.sheet_identity`);
    pages without a printed sheet id are omitted.
    """

    return {
        page: sheet_id
        for page, (sheet_id, _discipline) in _page_sheet_identities(
            document
        ).items()
        if sheet_id is not None
    }


def _row_claims_electrical_responsibility(text: str) -> bool:
    """Whether one legend row's text puts its device in electrical scope."""

    if any(
        pattern.search(text)
        for pattern in _CROSS_DISCIPLINE_RESPONSIBILITY_PATTERNS
    ):
        return True
    return bool(
        _CROSS_DISCIPLINE_FURNISHED_BY_MECH_RE.search(text)
        and _CROSS_DISCIPLINE_INSTALLED_BY_ELECTRICAL_RE.search(text)
    )


def electrical_scope_types(
    document: PdfElectricalDocument,
) -> ElectricalScopeTypes:
    """Canonical types the electrical legend defines, per its electrical sheets.

    A page is an electrical sheet when the shared sheet-identity function
    (:func:`oabm.importers.pdf_electrical.sheet_selection.sheet_identity`)
    gives it the ``electrical`` discipline. Every text row on
    such a page is classified with the default symbol rules -- the same
    classification legend rows go through -- and its canonical type counts as
    ``defined`` when the classification is unambiguous. A defined type also
    counts as ``cross_discipline`` when the row carries a responsibility
    phrase (see ``_CROSS_DISCIPLINE_RESPONSIBILITY_PATTERNS``); the
    documented ``CROSS_DISCIPLINE_DEFAULT_TYPES`` are always included. This
    helper only reads scope; nothing here changes import output by itself.
    """

    electrical_pages = {
        page
        for page, (_sheet_id, discipline) in _page_sheet_identities(
            document
        ).items()
        if discipline == "electrical"
    }
    defined: set[str] = set()
    cross: set[str] = set()
    for observation in document.texts:
        if observation.page not in electrical_pages:
            continue
        text = " ".join(observation.text.split())
        if not text:
            continue
        classification, _ranked = _classify_semantic_text(
            text,
            DEFAULT_SYMBOL_RULES,
            ambiguity_margin=_ELECTRICAL_SCOPE_AMBIGUITY_MARGIN,
        )
        if classification is None:
            continue
        _kind, canonical_type, _confidence = classification
        defined.add(canonical_type)
        if _row_claims_electrical_responsibility(text):
            cross.add(canonical_type)
    return ElectricalScopeTypes(
        defined=frozenset(defined),
        cross_discipline=frozenset(cross) | CROSS_DISCIPLINE_DEFAULT_TYPES,
    )


def _normalize_page_type_filters(
    page_type_filters: Mapping[int, frozenset[str]] | None,
    page_count: int,
) -> dict[int, frozenset[str]]:
    """Validate caller page filters; empty means no page is filtered."""

    if page_type_filters is None:
        return {}
    filters: dict[int, frozenset[str]] = {}
    for page, allowed in page_type_filters.items():
        if (
            isinstance(page, bool)
            or not isinstance(page, int)
            or not 1 <= page <= page_count
        ):
            raise ElectricalPdfError(
                f"page_type_filters references page {page!r}, but page_count "
                f"is {page_count}"
            )
        if isinstance(allowed, (str, bytes)) or not isinstance(allowed, Iterable):
            raise ElectricalPdfError(
                f"page_type_filters for page {page} must be a collection of "
                "canonical type strings"
            )
        filter_set = frozenset(allowed)
        if not all(isinstance(item, str) and item.strip() for item in filter_set):
            raise ElectricalPdfError(
                f"page_type_filters for page {page} must contain only "
                "non-empty canonical type strings"
            )
        filters[page] = filter_set
    return filters


def _normalize_selected_pages(
    document: PdfElectricalDocument,
    selected_pages: Iterable[int] | None,
    excluded_page_reasons: Mapping[int, str] | None,
) -> tuple[tuple[int, ...], dict[int, str]]:
    """Validate caller-selected original pages and explicit exclusions.

    ``None`` preserves the legacy all-pages behavior. A partial selection is a
    page-scope decision, not a transform shortcut: every original page outside
    the selected set must have a non-empty caller-supplied reason.
    """

    all_pages = tuple(range(1, document.page_count + 1))
    if selected_pages is None:
        if excluded_page_reasons is not None:
            raise ElectricalPdfError(
                "excluded_page_reasons requires an explicit selected_pages set"
            )
        return all_pages, {}
    if isinstance(selected_pages, (str, bytes)) or not isinstance(selected_pages, Iterable):
        raise ElectricalPdfError("selected_pages must be a non-empty iterable of original page numbers")
    supplied = tuple(selected_pages)
    if not supplied:
        raise ElectricalPdfError("selected_pages must not be empty")
    invalid = sorted(
        {repr(page) for page in supplied
         if isinstance(page, bool) or not isinstance(page, int)}
    )
    if invalid:
        raise ElectricalPdfError(
            "selected_pages must contain only 1-based integer page numbers; "
            f"invalid values {invalid}"
        )
    if len(set(supplied)) != len(supplied):
        duplicates = sorted(page for page, count in Counter(supplied).items() if count > 1)
        raise ElectricalPdfError(f"selected_pages contains duplicate pages {duplicates}")
    selected = tuple(sorted(supplied))
    unknown = sorted(set(selected) - set(all_pages))
    if unknown:
        raise ElectricalPdfError(
            f"selected_pages references pages outside the source document: {unknown}"
        )

    omitted = set(all_pages) - set(selected)
    if excluded_page_reasons is None:
        if omitted:
            raise ElectricalPdfError(
                "excluded_page_reasons must give a reason for every original page "
                f"outside selected_pages; missing pages {sorted(omitted)}"
            )
        return selected, {}
    if not isinstance(excluded_page_reasons, Mapping):
        raise ElectricalPdfError("excluded_page_reasons must map original page numbers to non-empty reasons")
    reasons: dict[int, str] = {}
    for page, reason in excluded_page_reasons.items():
        if isinstance(page, bool) or not isinstance(page, int):
            raise ElectricalPdfError(
                f"excluded_page_reasons contains invalid page key {page!r}"
            )
        if page not in all_pages:
            raise ElectricalPdfError(
                f"excluded_page_reasons references page {page} outside the source document"
            )
        if page in selected:
            raise ElectricalPdfError(
                f"excluded_page_reasons includes selected page {page}"
            )
        if not isinstance(reason, str) or not reason.strip():
            raise ElectricalPdfError(
                f"excluded_page_reasons for page {page} must be a non-empty reason"
            )
        reasons[page] = reason.strip()
    missing = sorted(omitted - set(reasons))
    extra = sorted(set(reasons) - omitted)
    if missing or extra:
        details = []
        if missing:
            details.append(f"missing pages {missing}")
        if extra:
            details.append(f"unexpected pages {extra}")
        raise ElectricalPdfError(
            "excluded_page_reasons must cover exactly the original pages outside "
            "selected_pages: " + ", ".join(details)
        )
    return selected, reasons


def _label_excluded_source_context(
    rows: Iterable[dict[str, Any]],
    excluded_reasons: Mapping[int, str],
) -> None:
    """Annotate diagnostics from excluded pages without rewriting their facts."""

    for row in rows:
        page = row.get("page")
        if (
            isinstance(page, int)
            and not isinstance(page, bool)
            and page in excluded_reasons
        ):
            row["page_scope"] = "excluded-source-context"
            row["selection_exclusion_reason"] = excluded_reasons[page]


# Lighting is intentionally a separate recognition path from power-device
# legends. A fixture's readable type tag is the semantic evidence; geometry
# only confirms that the tag is attached to a fixture instance.
_LIGHTING_TAG_RE = re.compile(r"^[A-Z]{1,2}(?:-?\d{1,2}(?:[A-Z]|-[A-Z]{1,2})?)?$", re.IGNORECASE)
_RULED_SCHEDULE_TAG_RE = re.compile(r"^[A-Z]{2,3}(?:-[A-Z0-9]{1,4}){0,2}$", re.IGNORECASE)
_NON_LIGHTING_TAG_WORDS = frozenset({
    "ALL", "AND", "END", "FOR", "NEW", "NOT", "NOTE", "NOTES",
    "OLD", "QTY", "REF", "SEE", "TAG", "TBD", "THE", "TOTAL", "TYPE", "YES",
})
# The tag narrows the candidates to one fixture type, so the power-device
# margin rule reduces to its match minimum. The absolute floor only marks
# where a shape is certainly not the prototype; it never confirms one.
_LIGHTING_GLYPH_CONFIRM_SCORE = _GLYPH_MATCH_SCORE_MIN
# A round legend prototype and a polygonal field instance (or the reverse)
# disagree on shape class. Chamfer scoring alone leaves a square only a
# little under the circle it most resembles, so such a pair may confirm
# only at the strong-score bar; anything thinner fails closed.
_LIGHTING_SHAPE_CLASS_STRONG_SCORE = _GLYPH_MATCH_STRONG_SCORE
# Maximum ratio of extreme centroid distances for a boundary cloud to count
# as round. Circles sit near 1.0 and octagons near 1.08; squares reach
# sqrt(2) and triangles reach 2.
_LIGHTING_SHAPE_CLASS_ROUND_MAX_RADIAL_RANGE = 1.2
_LIGHTING_TAG_CLUSTER_RADIUS_PT = 42.0
_LIGHTING_TAG_ASSOCIATION_MARGIN_PT = 6.0
_LIGHTING_LEGEND_VERTICAL_SPAN_PT = 190.0
_LIGHTING_LEGEND_MAX_VERTICAL_SPAN_PT = 480.0
_LIGHTING_LEGEND_MAX_ROW_GAP_PT = 65.0
_LIGHTING_SCHEDULE_VERTICAL_SPAN_PT = 300.0
_LIGHTING_ROW_Y_TOLERANCE_PT = 5.0
_LIGHTING_HEADER_Y_TOLERANCE_PT = 8.0
_LIGHTING_HEADER_MAX_GAP_PT = 90.0
_LIGHTING_SWITCH_CODES: Mapping[str, tuple[str, str]] = {
    "S": ("switch", "single_pole"),
    "S3": ("switch", "three_way"),
    "S4": ("switch", "four_way"),
    "SD": ("switch", "dimmer"),
    "OS": ("occupancy_sensor", "occupancy_sensor"),
    "OCC": ("occupancy_sensor", "occupancy_sensor"),
}
# A switch-code legend row is a switch prototype only when its own description
# names a switching device. S1/S2/S3 are also common strip-fixture type tags.
_LIGHTING_SWITCH_DESCRIPTION_WORDS = frozenset(
    {"SWITCH", "SWITCHES", "DIMMER", "OCCUPANCY", "VACANCY"}
)
_LIGHTING_LEGEND_DESCRIPTION_SPAN_PT = 220.0
_LIGHTING_LEGEND_ROW_GLYPH_Y_TOLERANCE_PT = 18.0
# Legend rows are read as table structure. The heading anchors the table's
# row grid over its own column; a further printed column joins the table
# only when it starts right of the admitted table's tags (max label x plus
# one label width -- printed geometry, not the font-sensitive estimate),
# within one inch past where the admitted table's printed descriptions are
# estimated to end, every one of its labels continues the grid on a
# distinct row, and each of its rows carries description text to the right
# the way a legend row does. A vertical run of tagged field fixtures on the
# grid rows must not be mistaken for a legend column, so no one of these
# signals admits alone.
_LIGHTING_LEGEND_HEADING_COLUMN_SPAN_PT = 220.0
_LIGHTING_LEGEND_LABEL_COLUMN_TOLERANCE_PT = 48.0
_LIGHTING_LEGEND_ROW_GRID_TOLERANCE_PT = 10.0
_LIGHTING_LEGEND_COLUMN_GAP_PT = 72.0
_LIGHTING_SCHEDULE_HEADER_ALIASES: Mapping[str, str] = {
    "TYPE": "tag",
    "TAG": "tag",
    "MARK": "tag",
    "FIXTURE TYPE": "tag",
    "PRODUCT CODE": "tag",
    "CODE": "tag",
    "NAME SYMBOL": "tag",
    "NAME AND SYMBOL": "tag",
    "SYMBOL": "tag",
    "DESCRIPTION": "description",
    "DESC": "description",
    "FIXTURE": "description",
    "FIXTURE DESCRIPTION": "description",
    "LAMP": "lamp",
    "LAMPS": "lamp",
    "WATTS": "wattage",
    "WATTAGE": "wattage",
    "W": "wattage",
    "MOUNTING": "mounting",
    "MOUNT": "mounting",
    "INSTALL": "mounting",
    "MANUFACTURER": "manufacturer",
    "MFR": "manufacturer",
    "MODEL": "model",
    "CATALOG": "model",
    "LOCATION": "location",
    "LAMP WATTAGE": "lamp_wattage",
    "FINISH COLOR": "finish_color",
    "COLOR": "finish_color",
    "QUANTITY": "quantity",
    "QTY": "quantity",
    "COUNT": "quantity",
    "NOTES": "notes",
    "COMMENTS": "notes",
}


def _vector_bbox(
    observation: PdfVectorPathObservation,
) -> tuple[float, float, float, float]:
    pts = observation.points_pt
    x0, y0 = pts[0]
    min_x = max_x = x0
    min_y = max_y = y0
    for x, y in pts[1:]:
        if x < min_x:
            min_x = x
        elif x > max_x:
            max_x = x
        if y < min_y:
            min_y = y
        elif y > max_y:
            max_y = y
    return min_x, min_y, max_x, max_y


def _bbox_union(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    return (
        min(first[0], second[0]),
        min(first[1], second[1]),
        max(first[2], second[2]),
        max(first[3], second[3]),
    )


def _bbox_gap_pt(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> float:
    dx = max(first[0] - second[2], second[0] - first[2], 0.0)
    dy = max(first[1] - second[3], second[1] - first[3], 0.0)
    return math.hypot(dx, dy)


_WHITE_PAINT_GRAY = 0.98


def _paint_family(observation: PdfVectorPathObservation) -> str:
    operator = str(observation.metadata.get("paint_operator") or "")
    if operator in {"f", "F", "f*"}:
        return "fill"
    if operator in {"b", "b*", "B", "B*"}:
        return "fill-stroke"
    return "stroke"


def _is_white_gray(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and float(value) >= _WHITE_PAINT_GRAY
    )


def _is_white_paint_vector(observation: PdfVectorPathObservation) -> bool:
    """True when a vector paints exclusively white (invisible on paper).

    CAD/Revit exporters emit solid-white fill rectangles as opaque text
    background masks (wipeouts) and triangulated white knockouts behind
    symbols. A standalone cluster composed exclusively of white-paint
    vectors carries zero visible ink and must never form a glyph prototype
    or placed electrical device/equipment.
    """
    family = _paint_family(observation)
    if family == "fill":
        return _is_white_gray(observation.metadata.get("fill_gray"))
    if family == "fill-stroke":
        return (
            _is_white_gray(observation.metadata.get("fill_gray"))
            and _is_white_gray(observation.metadata.get("stroke_gray"))
        )
    return _is_white_gray(observation.metadata.get("stroke_gray"))


def _canonical_point_sequence(
    points: tuple[tuple[float, float], ...],
    *,
    closed: bool,
) -> tuple[tuple[float, float], ...]:
    if len(points) <= 1:
        return points
    rev = points[::-1]
    if not closed:
        return points if points <= rev else rev
    min_pt = min(points)
    best: tuple[tuple[float, float], ...] | None = None
    for source in (points, rev):
        for offset, pt in enumerate(source):
            if pt == min_pt:
                cand = source[offset:] + source[:offset]
                if best is None or cand < best:
                    best = cand
    return best if best is not None else points


def _cluster_shape_signature(
    vectors: Sequence[PdfVectorPathObservation],
    bbox: tuple[float, float, float, float],
) -> str:
    center_x = (bbox[0] + bbox[2]) / 2.0
    center_y = (bbox[1] + bbox[3]) / 2.0
    scale = max(bbox[2] - bbox[0], bbox[3] - bbox[1], 1e-9)
    prepared = [
        (
            _paint_family(vector),
            vector.closed,
            _vector_contains_bezier(vector),
            tuple(
                (round((x_pt - center_x) / scale, 4), round((y_pt - center_y) / scale, 4))
                for x_pt, y_pt in vector.points_pt
            ),
        )
        for vector in vectors
    ]
    if len(prepared) == 1:
        paint, closed, has_bezier, base_pts = prepared[0]
        best_pts = _canonical_point_sequence(base_pts, closed=closed)
        for transformed in (
            tuple((-y, x) for x, y in base_pts),
            tuple((-x, -y) for x, y in base_pts),
            tuple((y, -x) for x, y in base_pts),
            tuple((-x, y) for x, y in base_pts),
            tuple((-y, -x) for x, y in base_pts),
            tuple((x, -y) for x, y in base_pts),
            tuple((y, x) for x, y in base_pts),
        ):
            cand = _canonical_point_sequence(transformed, closed=closed)
            if cand < best_pts:
                best_pts = cand
        return hashlib.sha256(repr(((paint, closed, has_bezier, best_pts),)).encode("utf-8")).hexdigest()[:24]

    best_variant: tuple[Any, ...] | None = None
    for mode in range(8):
        records: list[tuple[Any, ...]] = []
        for paint, closed, has_bezier, base_pts in prepared:
            if mode == 0:
                tpts = base_pts
            elif mode == 1:
                tpts = tuple((-y, x) for x, y in base_pts)
            elif mode == 2:
                tpts = tuple((-x, -y) for x, y in base_pts)
            elif mode == 3:
                tpts = tuple((y, -x) for x, y in base_pts)
            elif mode == 4:
                tpts = tuple((-x, y) for x, y in base_pts)
            elif mode == 5:
                tpts = tuple((-y, -x) for x, y in base_pts)
            elif mode == 6:
                tpts = tuple((x, -y) for x, y in base_pts)
            else:
                tpts = tuple((y, x) for x, y in base_pts)
            records.append((paint, closed, has_bezier, _canonical_point_sequence(tpts, closed=closed)))
        records.sort()
        variant = tuple(records)
        if best_variant is None or variant < best_variant:
            best_variant = variant
    return hashlib.sha256(repr(best_variant).encode("utf-8")).hexdigest()[:24]


def _single_vector_geometry_record(vector: PdfVectorPathObservation) -> tuple[Any, ...]:
    rounded = tuple((round(x, 3), round(y, 3)) for x, y in vector.points_pt)
    return (
        _paint_family(vector),
        vector.closed,
        _vector_contains_bezier(vector),
        _canonical_point_sequence(rounded, closed=vector.closed),
    )


def _cluster_geometry_key(
    vectors: Sequence[PdfVectorPathObservation],
) -> str:
    if len(vectors) == 1:
        return hashlib.sha256(repr((_single_vector_geometry_record(vectors[0]),)).encode("utf-8")).hexdigest()[:24]
    records = [_single_vector_geometry_record(vector) for vector in vectors]
    records.sort()
    return hashlib.sha256(repr(tuple(records)).encode("utf-8")).hexdigest()[:24]


def _transform_normalized_point(
    point: tuple[float, float],
    *,
    center_x: float,
    center_y: float,
    scale: float,
    mirrored: bool,
    rotation: int,
) -> tuple[float, float]:
    x = (point[0] - center_x) / scale
    y = (point[1] - center_y) / scale
    if mirrored:
        x = -x
    if rotation == 1:
        x, y = -y, x
    elif rotation == 2:
        x, y = -x, -y
    elif rotation == 3:
        x, y = y, -x
    return x, y


@lru_cache(maxsize=4096)
def _resampled_point_cloud_cached(
    geometry: tuple[tuple[tuple[tuple[float, float], ...], bool], ...],
    bbox: tuple[float, float, float, float],
    mirrored: bool,
    rotation: int,
) -> tuple[tuple[float, float], ...]:
    center_x = (bbox[0] + bbox[2]) / 2.0
    center_y = (bbox[1] + bbox[3]) / 2.0
    scale = max(bbox[2] - bbox[0], bbox[3] - bbox[1], 1e-9)
    cloud: list[tuple[float, float]] = []

    for points_pt, closed in geometry:
        transformed = [
            _transform_normalized_point(
                point,
                center_x=center_x,
                center_y=center_y,
                scale=scale,
                mirrored=mirrored,
                rotation=rotation,
            )
            for point in points_pt
        ]
        segments = list(zip(transformed, transformed[1:]))
        if closed and len(transformed) > 2:
            segments.append((transformed[-1], transformed[0]))
        for first, second in segments:
            length = _distance_pt(first[0], first[1], second[0], second[1])
            sample_count = max(1, math.ceil(length / _GLYPH_RESAMPLE_STEP))
            for index in range(sample_count):
                fraction = index / sample_count
                cloud.append(
                    (
                        first[0] + (second[0] - first[0]) * fraction,
                        first[1] + (second[1] - first[1]) * fraction,
                    )
                )
        if transformed:
            cloud.append(transformed[-1])

    # Coordinate rounding collapses duplicate points caused by stroke splitting
    # without making the score sensitive to PDF operator boundaries.
    return tuple(sorted({(round(x, 5), round(y, 5)) for x, y in cloud}))


def _resampled_point_cloud(
    cluster: _VectorCluster,
    *,
    mirrored: bool = False,
    rotation: int = 0,
) -> tuple[tuple[float, float], ...]:
    """Normalize a glyph and sample strokes at a fixed geometric density."""

    geometry = tuple((vector.points_pt, vector.closed) for vector in cluster.vectors)
    return _resampled_point_cloud_cached(geometry, cluster.bbox_pt, mirrored, rotation)


@lru_cache(maxsize=8192)
def _point_cloud_array_and_norm2(
    cloud: tuple[tuple[float, float], ...],
) -> tuple[np.ndarray, np.ndarray]:
    array = np.asarray(cloud, dtype=np.float64)
    return array, np.einsum("ij,ij->i", array, array)


def _point_cloud_distance(
    first: Sequence[tuple[float, float]],
    second: Sequence[tuple[float, float]],
) -> float:
    if not first or not second:
        return 1.0

    if isinstance(first, tuple):
        first_arr, first_norm2 = _point_cloud_array_and_norm2(first)
    else:
        first_arr = np.asarray(first, dtype=np.float64)
        first_norm2 = np.einsum("ij,ij->i", first_arr, first_arr)

    if isinstance(second, tuple):
        second_arr, second_norm2 = _point_cloud_array_and_norm2(second)
    else:
        second_arr = np.asarray(second, dtype=np.float64)
        second_norm2 = np.einsum("ij,ij->i", second_arr, second_arr)

    sq_distances = (
        first_norm2[:, None]
        + second_norm2[None, :]
        - 2.0 * (first_arr @ second_arr.T)
    )
    first_nearest = np.sqrt(np.maximum(sq_distances.min(axis=1), 0.0))
    second_nearest = np.sqrt(np.maximum(sq_distances.min(axis=0), 0.0))
    chamfer = 0.5 * (float(first_nearest.mean()) + float(second_nearest.mean()))
    hausdorff = max(float(first_nearest.max()), float(second_nearest.max()))
    return 0.55 * chamfer + 0.45 * hausdorff


def _rotate_point_cloud(
    cloud: Sequence[tuple[float, float]],
    theta: float,
) -> tuple[tuple[float, float], ...]:
    cos_theta = math.cos(theta)
    sin_theta = math.sin(theta)
    return tuple(
        sorted(
            {
                (
                    round(x * cos_theta - y * sin_theta, 5),
                    round(x * sin_theta + y * cos_theta, 5),
                )
                for x, y in cloud
            }
        )
    )


def _cloud_principal_angle(
    cloud: Sequence[tuple[float, float]],
) -> float | None:
    """Orientation of a cloud's major axis, defined only up to half a turn.

    Second-moment principal-axis angle. Returns None when no such axis
    exists: every near-isotropic covariance -- circles, but equally
    squares, hexagons, equilateral triangles, and plus or X glyphs -- sits
    at an eigenvalue ratio under
    `_CLOUD_ISOTROPIC_EIGENVALUE_RATIO`, where the formula returns
    resampling noise rather than an orientation. The caller de-rotates
    such clouds with the coarse rotation sweep instead.
    """
    count = len(cloud)
    if count < 2:
        return None
    mean_x = sum(x for x, _ in cloud) / count
    mean_y = sum(y for _, y in cloud) / count
    covariance_xx = sum((x - mean_x) ** 2 for x, _ in cloud) / count
    covariance_yy = sum((y - mean_y) ** 2 for _, y in cloud) / count
    covariance_xy = sum((x - mean_x) * (y - mean_y) for x, y in cloud) / count
    if not math.isfinite(covariance_xx + covariance_yy + covariance_xy):
        return None
    mean_eigenvalue = (covariance_xx + covariance_yy) / 2.0
    spread = math.hypot(
        (covariance_xx - covariance_yy) / 2.0,
        covariance_xy,
    )
    minor_eigenvalue = mean_eigenvalue - spread
    if (
        minor_eigenvalue > 1e-12
        and mean_eigenvalue / minor_eigenvalue
        < _CLOUD_ISOTROPIC_EIGENVALUE_RATIO
    ):
        return None
    return 0.5 * math.atan2(2.0 * covariance_xy, covariance_xx - covariance_yy)


def _centroid_radius_normalized_cloud(
    cloud: Sequence[tuple[float, float]],
) -> tuple[tuple[float, float], ...] | None:
    """Remove translation and uniform scale from a resampled cloud.

    The result lives at centroid zero and root-mean-square radius 1, the
    common frame in which rotation is removed by axis alignment or, for
    isotropic clouds, by the coarse rotation sweep.
    """
    count = len(cloud)
    if count < 2:
        return None
    mean_x = sum(x for x, _ in cloud) / count
    mean_y = sum(y for _, y in cloud) / count
    radius = math.sqrt(
        sum((x - mean_x) ** 2 + (y - mean_y) ** 2 for x, y in cloud) / count
    )
    if radius <= 1e-9 or not math.isfinite(radius):
        return None
    return tuple(
        ((x - mean_x) / radius, (y - mean_y) / radius) for x, y in cloud
    )


@lru_cache(maxsize=4096)
def _principal_axis_aligned_cloud_cached(
    cloud: tuple[tuple[float, float], ...],
) -> tuple[tuple[float, float], ...] | None:
    normalized = _centroid_radius_normalized_cloud(cloud)
    if normalized is None:
        return None
    angle = _cloud_principal_angle(normalized)
    if angle is None:
        return None
    rotated = _rotate_point_cloud(normalized, -angle)
    xs = [point[0] for point in rotated]
    ys = [point[1] for point in rotated]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span = max(max_x - min_x, max_y - min_y)
    if span <= 1e-9 or not math.isfinite(span):
        return None
    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0
    return tuple(((x - cx) / span, (y - cy) / span) for x, y in rotated)


def _principal_axis_aligned_cloud(
    cloud: Sequence[tuple[float, float]],
) -> tuple[tuple[float, float], ...] | None:
    """Re-express a resampled cloud in a rotation-invariant canonical frame.

    Centroid and root-mean-square radius remove translation and uniform
    scale; aligning the principal axis removes in-plane rotation. Both
    clouds of a comparison land in the same frame only up to half a turn,
    so the caller keeps the half-turn variant as an explicit alternative.

    Returns None when no principal axis exists. Beyond degenerate clouds,
    that includes every near-isotropic covariance -- squares, hexagons,
    triangles, plus and X glyphs, circles -- where the axis formula returns
    resampling noise instead of an orientation. The caller de-rotates such
    clouds with the coarse rotation sweep instead.
    """
    return _principal_axis_aligned_cloud_cached(tuple(cloud))


@lru_cache(maxsize=512)
def _sweep_normalized_cloud(
    cloud: tuple[tuple[float, float], ...],
) -> tuple[tuple[float, float], ...] | None:
    """Decimated, scale-normalized cloud for the coarse rotation sweep.

    The sweep tries dozens of rotations, so it scores against a fixed
    stride sample of each boundary. The clouds are sorted tuples, so the
    sample -- and therefore the winner angle -- is identical across runs;
    the cache only keeps repeated comparisons of the same glyph from
    re-deriving the same sample.
    """
    stride = max(1, len(cloud) // _CLOUD_SWEEP_SAMPLE_POINTS)
    return _centroid_radius_normalized_cloud(cloud[::stride])


@lru_cache(maxsize=1)
def _sweep_rotation_trig() -> tuple[tuple[float, float], ...]:
    """Cosine/sine per sweep angle, in the fixed ascending sweep order."""
    return tuple(
        (
            math.cos(math.radians(angle_degrees)),
            math.sin(math.radians(angle_degrees)),
        )
        for angle_degrees in range(0, 360, _CLOUD_ROTATION_SWEEP_STEP_DEGREES)
    )


@lru_cache(maxsize=1)
def _sweep_rotation_trig_arrays() -> tuple[np.ndarray, np.ndarray]:
    trig = np.asarray(_sweep_rotation_trig(), dtype=np.float64)
    return trig[:, 0][:, None], trig[:, 1][:, None]


def _sweep_all_distances(
    first: np.ndarray,
    second: np.ndarray,
) -> np.ndarray:
    """Combined chamfer + Hausdorff distance for every sweep rotation.

    The same metric as `_point_cloud_distance` -- directed mean nearest
    distance in both directions, combined as 0.55 * chamfer + 0.45 *
    Hausdorff -- evaluated for all fixed-order rotations of `first` in one
    broadcast. Row k is the distance at the k-th sweep angle, so ties keep
    the smallest angle exactly as the sequential scan did.
    """
    cos_theta, sin_theta = _sweep_rotation_trig_arrays()
    angle_count = cos_theta.shape[0]
    first_count = first.shape[0]
    second_count = second.shape[0]
    # Keep the temporary (batch, first_count, second_count) distance tensor
    # inside L2 cache (~800 KB); clouds near 127 points otherwise spill L2/L3
    # when all 72 sweep angles are materialized at once.
    pair_count = max(1, first_count * second_count)
    batch_size = max(1, min(angle_count, 100_000 // pair_count))
    x, y = first[:, 0][None, :], first[:, 1][None, :]
    first_norm2 = (
        first[:, 0] * first[:, 0] + first[:, 1] * first[:, 1]
    )[None, :, None]
    second_norm2 = (
        second[:, 0] * second[:, 0] + second[:, 1] * second[:, 1]
    )[None, None, :]
    second_t = second.T
    result = np.empty(angle_count, dtype=np.float64)
    for start in range(0, angle_count, batch_size):
        stop = min(start + batch_size, angle_count)
        chunk_angles = stop - start
        c = cos_theta[start:stop]
        s = sin_theta[start:stop]
        rx = x * c - y * s
        ry = x * s + y * c
        rotated = np.empty((chunk_angles * first_count, 2), dtype=np.float64)
        rotated[:, 0] = rx.ravel()
        rotated[:, 1] = ry.ravel()
        sq_distances = (
            first_norm2
            + second_norm2
            - 2.0 * (rotated @ second_t).reshape(chunk_angles, first_count, second_count)
        )
        first_to_second = np.sqrt(np.maximum(sq_distances.min(axis=2), 0.0))
        second_to_first = np.sqrt(np.maximum(sq_distances.min(axis=1), 0.0))
        chamfer = (
            first_to_second.mean(axis=1) + second_to_first.mean(axis=1)
        ) / 2.0
        hausdorff = np.maximum(
            first_to_second.max(axis=1),
            second_to_first.max(axis=1),
        )
        result[start:stop] = 0.55 * chamfer + 0.45 * hausdorff
    return result


@lru_cache(maxsize=512)
def _sweep_radial_profile(
    cloud: tuple[tuple[float, float], ...],
) -> tuple[float, ...]:
    """Sorted radial distances of a sweep sample at fixed quantiles.

    Rotation-invariant shape fingerprint: a cloud that some rotation maps
    onto another has exactly the other's radius multiset, hence the same
    sorted profile. Fixed quantile count makes differently sized samples
    comparable.
    """
    radii = np.sort(
        np.hypot(
            np.fromiter((x for x, _ in cloud), dtype=np.float64),
            np.fromiter((y for _, y in cloud), dtype=np.float64),
        )
    )
    quantiles = np.quantile(
        radii,
        np.linspace(0.0, 1.0, _SWEEP_PROFILE_QUANTILES),
    )
    return tuple(float(value) for value in quantiles)


def _sweep_radial_profile_gap(
    first: tuple[tuple[float, float], ...],
    second: tuple[tuple[float, float], ...],
) -> float:
    """Mean absolute gap between two clouds' sorted radial profiles."""
    return sum(
        abs(first_radius - second_radius)
        for first_radius, second_radius in zip(
            _sweep_radial_profile(first),
            _sweep_radial_profile(second),
        )
    ) / _SWEEP_PROFILE_QUANTILES


@lru_cache(maxsize=512)
def _cloud_mirror_symmetric(
    cloud: tuple[tuple[float, float], ...],
) -> bool:
    """Whether a sweep sample coincides with its own mirror image.

    A cloud that some rotation maps onto its reflection gains nothing from
    a mirrored sweep: its mirror is one of the rotations the unmirrored
    sweep already covers. Squares, hexagons, triangles, plus and X glyphs,
    and circles all qualify; chiral glyphs do not. Detected with one
    vectorized sweep of the sample against its reflection.
    """
    mirrored = np.asarray(cloud, dtype=np.float64) * np.array([-1.0, 1.0])
    return bool(
        _sweep_all_distances(
            np.asarray(cloud, dtype=np.float64),
            mirrored,
        ).min()
        <= _CLOUD_MIRROR_SYMMETRY_MAX_DISTANCE
    )


@lru_cache(maxsize=2048)
def _isotropic_sweep_distance(
    cluster_cloud: tuple[tuple[float, float], ...],
    prototype_cloud: tuple[tuple[float, float], ...],
) -> float | None:
    """Best chamfer distance over a coarse, fixed-order rotation sweep.

    Fallback for comparisons whose principal-axis alignment is undefined
    because at least one covariance is isotropic. The cluster cloud is
    swept over the full turn in fixed 5-degree steps against the
    scale-normalized prototype, covering every relative print angle
    including the half turn. Distances live at root-mean-square radius 1,
    a wider frame than the bbox-normalized clouds above, so a swept
    distance only wins the min when the shapes genuinely coincide once
    rotated together. Both arguments are the importer's sorted,
    value-hashable resampled clouds, so the cache only spares repeated
    comparisons of the same glyph pair their sweep.

    Returns None without sweeping when the pair cannot confirm under any
    rotation: clouds whose sorted radial profiles already differ by more
    than the match-minimum distance budget cannot land at the confirm
    minimum, and the quarter-turn path keeps their score.
    """
    cluster_normalized = _sweep_normalized_cloud(cluster_cloud)
    prototype_normalized = _sweep_normalized_cloud(prototype_cloud)
    if cluster_normalized is None or prototype_normalized is None:
        return None
    if (
        _sweep_radial_profile_gap(cluster_normalized, prototype_normalized)
        > _SWEEP_PROFILE_GAP_MAX
    ):
        return None
    cluster_sample = np.asarray(cluster_normalized, dtype=np.float64)
    prototype_sample = np.asarray(prototype_normalized, dtype=np.float64)
    best = float(_sweep_all_distances(cluster_sample, prototype_sample).min())
    # A mirror-symmetric cluster's mirror is one of the rotations the
    # unmirrored sweep already tried; only chiral glyphs need both.
    if not _cloud_mirror_symmetric(cluster_normalized):
        mirrored = cluster_sample * np.array([-1.0, 1.0])
        best = min(
            best,
            float(_sweep_all_distances(mirrored, prototype_sample).min()),
        )
    return best


def _nested_rectangle_sample(cluster: _VectorCluster) -> bool:
    """Two genuinely closed rectangular borders, not an open ceiling grid."""
    # CAD exporters can triangulate a white knockout behind the two borders.
    # Ignore only explicitly white paint, and only when contained by the
    # proven outer rectangle. Unknown or dark extra geometry remains a refusal.
    masks = [vector for vector in cluster.vectors if _is_white_paint_vector(vector)]
    borders = [vector for vector in cluster.vectors if not _is_white_paint_vector(vector)]
    if len(borders) != 2 or any(_paint_family(vector) != "stroke" for vector in borders):
        return False
    rectangles = []
    for vector in borders:
        if _vector_contains_bezier(vector):
            return False
        points = list(vector.points_pt)
        if _distance_pt(*points[0], *points[-1]) <= 1e-6:
            points.pop()
        elif not vector.closed:
            return False
        if len(points) != 4:
            return False
        edges = [(points[(i+1)%4][0]-points[i][0], points[(i+1)%4][1]-points[i][1])
                 for i in range(4)]
        lengths = [math.hypot(*edge) for edge in edges]
        if min(lengths) <= 1e-6:
            return False
        if any(abs(edges[i][0]*edges[(i+1)%4][0]+edges[i][1]*edges[(i+1)%4][1])
               > 1e-6*lengths[i]*lengths[(i+1)%4] for i in range(4)):
            return False
        rectangles.append((lengths[0]*lengths[1], points))
    inner, outer = sorted(rectangles, key=lambda item: item[0])

    def inside(point: tuple[float, float], *, strict: bool) -> bool:
        polygon = outer[1]
        sides = [(polygon[(i+1)%4][0]-polygon[i][0])*(point[1]-polygon[i][1])
                 -(polygon[(i+1)%4][1]-polygon[i][1])*(point[0]-polygon[i][0])
                 for i in range(4)]
        tolerance = 1e-6 * outer[0]
        return (all(value > tolerance for value in sides) or all(value < -tolerance for value in sides)
                if strict else
                all(value >= -tolerance for value in sides) or all(value <= tolerance for value in sides))

    return (all(inside(point, strict=True) for point in inner[1])
            and all(inside(point, strict=False) for mask in masks for point in mask.points_pt))


def _cluster_has_closed_loop(cluster: _VectorCluster) -> bool:
    """True when a cluster contains at least one closed path or closed cycle of >=3 edges."""
    for vector in cluster.vectors:
        pts = vector.points_pt
        if vector.closed and len(pts) >= 3:
            return True
        if len(pts) >= 4 and _distance_pt(*pts[0], *pts[-1]) <= 0.15:
            return True
    nodes: list[tuple[float, float]] = []
    buckets: dict[tuple[int, int], list[int]] = {}
    tol = 0.15
    inv_tol = 1.0 / tol

    def _node_id(pt: tuple[float, float]) -> int:
        gx = int(math.floor(pt[0] * inv_tol))
        gy = int(math.floor(pt[1] * inv_tol))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in buckets.get((gx + dx, gy + dy), ()):
                    if _distance_pt(*nodes[idx], *pt) <= tol:
                        return idx
        idx = len(nodes)
        nodes.append(pt)
        buckets.setdefault((gx, gy), []).append(idx)
        return idx

    adj: dict[int, set[int]] = {}
    edge_count = 0
    for vector in cluster.vectors:
        pts = vector.points_pt
        for i in range(len(pts) - 1):
            u = _node_id(pts[i])
            v = _node_id(pts[i + 1])
            if u == v:
                continue
            if v not in adj.get(u, ()):
                adj.setdefault(u, set()).add(v)
                adj.setdefault(v, set()).add(u)
                edge_count += 1
    if edge_count < 3:
        return False
    visited: set[int] = set()
    components = 0
    for node in adj:
        if node in visited:
            continue
        components += 1
        stack = [node]
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(adj[cur] - visited)
    return edge_count > len(visited) - components


def _is_closed_rectangle_vector(v: PdfVectorPathObservation) -> bool:
    """True when a single vector path is a 4-sided orthogonal closed rectangle."""
    if _vector_contains_bezier(v):
        return False
    pts = list(v.points_pt)
    if len(pts) == 5 and _distance_pt(*pts[0], *pts[-1]) <= 0.15:
        pts.pop()
    elif not v.closed or len(pts) != 4:
        return False
    if len(pts) != 4:
        return False
    edges = [(pts[(i + 1) % 4][0] - pts[i][0], pts[(i + 1) % 4][1] - pts[i][1]) for i in range(4)]
    lens = [math.hypot(*e) for e in edges]
    if min(lens) <= 1e-6:
        return False
    return all(
        abs(edges[i][0] * edges[(i + 1) % 4][0] + edges[i][1] * edges[(i + 1) % 4][1])
        <= 0.05 * lens[i] * lens[(i + 1) % 4]
        for i in range(4)
    )


def _has_four_segment_rectangle_outline(cluster: _VectorCluster) -> bool:
    """True when non-white vectors are straight 2-point segments including 4 orthogonal outer edges."""
    non_white = [v for v in cluster.vectors if not _is_white_paint_vector(v)]
    if len(non_white) < 4:
        return False
    if not all(len(v.points_pt) == 2 and not _vector_contains_bezier(v) for v in non_white):
        return False
    x0, y0, x1, y1 = cluster.bbox_pt
    w = x1 - x0
    h = y1 - y0
    if min(w, h) < 4.0:
        return False
    tol = max(0.5, 0.08 * min(w, h))
    has_left = has_right = has_bottom = has_top = False
    for v in non_white:
        (ax, ay), (bx, by) = v.points_pt
        if abs(ax - bx) <= tol and abs(by - ay) >= 0.75 * h:
            if abs(ax - x0) <= tol:
                has_left = True
            if abs(ax - x1) <= tol:
                has_right = True
        elif abs(ay - by) <= tol and abs(bx - ax) >= 0.75 * w:
            if abs(ay - y0) <= tol:
                has_bottom = True
            if abs(ay - y1) <= tol:
                has_top = True
    return has_left and has_right and has_bottom and has_top


def _has_closed_rectangle_outline(cluster: _VectorCluster) -> bool:
    """True when a cluster is a closed rectangle or a closed rectangle with straight 2-point hatching/wall linework."""
    if _is_simple_closed_rectangle_cluster(cluster):
        return True
    non_white = [v for v in cluster.vectors if not _is_white_paint_vector(v)]
    if len(non_white) < 2:
        return False
    cx0, cy0, cx1, cy1 = cluster.bbox_pt
    cw = max(cx1 - cx0, 1e-6)
    ch = max(cy1 - cy0, 1e-6)
    outer_rect = None
    for v in non_white:
        if _is_closed_rectangle_vector(v):
            xs = [pt[0] for pt in v.points_pt]
            ys = [pt[1] for pt in v.points_pt]
            if (max(xs) - min(xs)) >= 0.50 * cw and (max(ys) - min(ys)) >= 0.45 * ch:
                outer_rect = v
                break
    if outer_rect is None:
        return False
    return all(
        v is outer_rect
        or (not v.closed and len(v.points_pt) == 2 and not _vector_contains_bezier(v))
        for v in non_white
    )


def _is_simple_closed_rectangle_cluster(cluster: _VectorCluster) -> bool:
    """True when a cluster is a single simple 4-sided closed rectangle (1 closed path or 4 orthogonal edges)."""
    non_white = [v for v in cluster.vectors if not _is_white_paint_vector(v)]
    if not non_white:
        return False
    if len(non_white) == 1:
        return _is_closed_rectangle_vector(non_white[0])
    if len(non_white) == 4 and all(not v.closed and len(v.points_pt) == 2 and not _vector_contains_bezier(v) for v in non_white):
        nodes: list[tuple[float, float]] = []

        def _nid(pt: tuple[float, float]) -> int:
            for idx, ex in enumerate(nodes):
                if _distance_pt(*ex, *pt) <= 0.15:
                    return idx
            nodes.append(pt)
            return len(nodes) - 1

        adj: dict[int, list[int]] = {}
        for v in non_white:
            u = _nid(v.points_pt[0])
            w = _nid(v.points_pt[1])
            if u == w:
                return False
            adj.setdefault(u, []).append(w)
            adj.setdefault(w, []).append(u)
        if len(nodes) != 4 or any(len(nbrs) != 2 for nbrs in adj.values()):
            return False
        for u, (n1, n2) in adj.items():
            e1 = (nodes[n1][0] - nodes[u][0], nodes[n1][1] - nodes[u][1])
            e2 = (nodes[n2][0] - nodes[u][0], nodes[n2][1] - nodes[u][1])
            l1, l2 = math.hypot(*e1), math.hypot(*e2)
            if l1 <= 1e-6 or l2 <= 1e-6:
                return False
            if abs(e1[0] * e2[0] + e1[1] * e2[1]) > 0.05 * l1 * l2:
                return False
        return True
    return False


def _is_disconnected_parallel_open_segments(cluster: _VectorCluster) -> bool:
    """True when a cluster consists solely of >=2 disconnected roughly-parallel open 2-point segments.

    Conductor wire tick marks / hatch bars along branch runs frequently cluster
    into parallel open line segments with no shared vertices or closed loops.
    Point-cloud chamfer distance alone can match such hatch bars against a
    closed or corner-connected legend prototype (such as a panelboard box).
    """
    vectors = cluster.vectors
    if len(vectors) < 2:
        return False
    angles: list[float] = []
    endpoints: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for vector in vectors:
        if vector.closed or len(vector.points_pt) != 2 or _vector_contains_bezier(vector):
            return False
        p0, p1 = vector.points_pt
        dx = p1[0] - p0[0]
        dy = p1[1] - p0[1]
        if math.hypot(dx, dy) <= 1e-6:
            return False
        angles.append(math.atan2(dy, dx) % math.pi)
        endpoints.append((p0, p1))
    max_angle_diff = math.radians(18.0)
    for idx in range(len(angles)):
        for jdx in range(idx + 1, len(angles)):
            diff = abs(angles[idx] - angles[jdx])
            if min(diff, math.pi - diff) > max_angle_diff:
                return False
    for idx in range(len(endpoints)):
        for jdx in range(idx + 1, len(endpoints)):
            for pt_a in endpoints[idx]:
                for pt_b in endpoints[jdx]:
                    if _distance_pt(*pt_a, *pt_b) <= 0.5:
                        return False
    return True


def _cluster_match_score(
    cluster: _VectorCluster,
    prototype: _VectorCluster,
) -> float:
    # Recovered large double-border samples need the same closed-outline
    # topology in the field. Point-cloud similarity alone can mistake a plain
    # ceiling-grid rectangle for a luminaire by ignoring the missing border.
    prototype_box = prototype.bbox_pt
    cluster_box = cluster.bbox_pt
    p_w = prototype_box[2] - prototype_box[0]
    p_h = prototype_box[3] - prototype_box[1]
    c_w = cluster_box[2] - cluster_box[0]
    c_h = cluster_box[3] - cluster_box[1]
    p_max = max(p_w, p_h)
    p_min = min(p_w, p_h)
    c_max = max(c_w, c_h)
    c_min = min(c_w, c_h)
    if p_max > 0.0 and c_max > 0.0:
        scale_ratio = c_max / p_max
        if scale_ratio < 0.40 or scale_ratio > 2.2:
            return 0.0
    if p_min >= 3.0 and c_min < 0.5:
        return 0.0
    if len(prototype.vectors) >= 10 and p_min >= 4.0 and c_min > 0.0:
        min_scale_ratio = c_min / p_min
        if min_scale_ratio < 0.35 or min_scale_ratio > 2.5:
            return 0.0
    if len(prototype.vectors) >= 3 and p_min >= 5.0 and c_min > 0.0:
        min_scale_ratio = c_min / p_min
        if min_scale_ratio < 0.30 or min_scale_ratio > 3.3:
            return 0.0
    if len(prototype.vectors) <= 2 and p_min >= 5.0 and c_min > 0.0:
        min_scale_ratio = c_min / p_min
        if min_scale_ratio < 0.30 or min_scale_ratio > 2.35:
            return 0.0
    p_strokes = len(prototype.vectors)
    c_strokes = len(cluster.vectors)
    if p_strokes >= 7 and c_strokes > p_strokes * 5:
        return 0.0
    if p_strokes >= 10 and c_strokes <= 4:
        return 0.0
    if p_strokes >= 20 and c_strokes * 4 < p_strokes:
        return 0.0
    if p_strokes <= 6 and (c_strokes >= 16 or (p_strokes >= 4 and c_strokes <= 2)):
        return 0.0
    if (
        c_strokes <= 8
        and cluster.stripped_text_tags
        and not prototype.stripped_text_tags
        and all(tag.isdigit() for tag in cluster.stripped_text_tags)
    ):
        return 0.0
    if (max(prototype_box[2]-prototype_box[0], prototype_box[3]-prototype_box[1])
            > _GLYPH_PATH_MAX_EXTENT_PT and _nested_rectangle_sample(prototype)
            and not _nested_rectangle_sample(cluster)):
        return 0.0
    if (
        _is_disconnected_parallel_open_segments(cluster)
        != _is_disconnected_parallel_open_segments(prototype)
    ):
        return 0.0
    if _has_closed_rectangle_outline(prototype):
        if not _cluster_has_closed_loop(cluster):
            return 0.0
        p_segs = sum(
            len(v.points_pt) if (v.closed and len(v.points_pt) >= 3) else max(0, len(v.points_pt) - 1)
            for v in prototype.vectors
        )
        c_segs = sum(
            len(v.points_pt) if (v.closed and len(v.points_pt) >= 3) else max(0, len(v.points_pt) - 1)
            for v in cluster.vectors
        )
        if p_segs <= 20 and c_segs >= max(40, p_segs * 4):
            return 0.0
        p_nw = [v for v in prototype.vectors if not _is_white_paint_vector(v)]
        c_nw = [v for v in cluster.vectors if not _is_white_paint_vector(v)]
        if (
            p_nw
            and c_nw
            and all(_paint_family(v) == "stroke" for v in p_nw)
            and all(_paint_family(v) in ("fill", "fill-stroke") for v in c_nw)
        ):
            return 0.0
    elif _has_four_segment_rectangle_outline(prototype):
        p_nw = [v for v in prototype.vectors if not _is_white_paint_vector(v)]
        c_nw = [v for v in cluster.vectors if not _is_white_paint_vector(v)]
        if (
            p_nw
            and c_nw
            and all(_paint_family(v) == "stroke" for v in p_nw)
            and all(_paint_family(v) in ("fill", "fill-stroke") for v in c_nw)
        ):
            return 0.0
    if cluster.shape_signature == prototype.shape_signature:
        return 1.0

    prototype_cloud = _resampled_point_cloud(prototype)
    cluster_cloud_0 = _resampled_point_cloud(cluster)
    p_aligned = _principal_axis_aligned_cloud(prototype_cloud)
    c_aligned = _principal_axis_aligned_cloud(cluster_cloud_0)
    if p_aligned is not None and c_aligned is not None:
        p_xs = [pt[0] for pt in p_aligned]; p_ys = [pt[1] for pt in p_aligned]
        c_xs = [pt[0] for pt in c_aligned]; c_ys = [pt[1] for pt in c_aligned]
        p_sx, p_sy = max(p_xs) - min(p_xs), max(p_ys) - min(p_ys)
        c_sx, c_sy = max(c_xs) - min(c_xs), max(c_ys) - min(c_ys)
        p_ar = min(p_sx, p_sy) / max(max(p_sx, p_sy), 1e-9)
        c_ar = min(c_sx, c_sy) / max(max(c_sx, c_sy), 1e-9)
        if min(p_ar, c_ar) < 0.35 and max(p_ar, c_ar) / max(min(p_ar, c_ar), 0.05) > 2.6:
            return 0.0
    distance = min(
        _point_cloud_distance(
            _resampled_point_cloud(
                cluster,
                mirrored=mirrored,
                rotation=rotation,
            ),
            prototype_cloud,
        )
        for mirrored in (False, True)
        for rotation in range(4)
    )

    # Quarter turns never cover skewed wings that print fixtures at
    # arbitrary angles. Comparing both clouds in their principal-axis frames
    # removes the remaining rotation (and uniform scale, which bbox
    # normalization only handles for axis-aligned extents). The aligned
    # clouds live at root-mean-square radius 1, a wider frame than the
    # bbox-normalized clouds above, so aligned distances only win the min
    # when the shapes genuinely coincide once rotated together.
    #
    # Isotropic shapes -- squares, hexagons, triangles, plus and X glyphs,
    # circles -- have no principal axis at all, so their comparisons
    # de-rotate by the coarse fixed-order sweep instead: without it the
    # axis formula returns noise and a rotated instance scores as a
    # mismatch.
    prototype_aligned = _principal_axis_aligned_cloud(prototype_cloud)
    prototype_aligned_half_turn = (
        None
        if prototype_aligned is None
        else _rotate_point_cloud(prototype_aligned, math.pi)
    )
    # Two round clouds are already rotation-invariant: every orientation is
    # the one the sweep would pick, so sweeping cannot change the score.
    # This is the dominant isotropic case -- circles, on both the lighting
    # and the power path.
    sweep_can_help = not (
        _cluster_shape_class(cluster) == "round"
        and _cluster_shape_class(prototype) == "round"
    )
    needs_sweep = False
    for mirrored in (False, True):
        cluster_resampled = _resampled_point_cloud(cluster, mirrored=mirrored)
        cluster_aligned = _principal_axis_aligned_cloud(cluster_resampled)
        if prototype_aligned is not None and cluster_aligned is not None:
            distance = min(
                distance,
                _point_cloud_distance(cluster_aligned, prototype_aligned),
                _point_cloud_distance(
                    cluster_aligned,
                    prototype_aligned_half_turn,
                ),
            )
            continue
        needs_sweep = True
    # The sweep runs only inside the ambiguous band: at or under the
    # strong-score distance the pair has already decided, and sweeping
    # cannot change a confirm. `_isotropic_sweep_distance` already covers
    # both unmirrored and mirrored orientations internally, so invoke it
    # once using the unmirrored resampled cloud rather than once per mirror.
    if needs_sweep and sweep_can_help and distance > _SWEEP_STRONG_DISTANCE:
        swept = _isotropic_sweep_distance(
            _resampled_point_cloud(cluster, mirrored=False),
            prototype_cloud,
        )
        if swept is not None:
            distance = min(distance, swept)
    return round(
        max(0.0, min(1.0, 1.0 - distance / _GLYPH_CHAMFER_DISTANCE_SCALE)),
        6,
    )


def _comparison_stroke_counts(cluster: _VectorCluster) -> tuple[int, int]:
    vectors = cluster.vectors
    segment_count = sum(
        max(1, len(vector.points_pt) - 1 + int(vector.closed))
        for vector in vectors
    )
    return len(vectors), segment_count


def _prototype_diagnostic(entry: _LegendEntry) -> dict[str, Any]:
    vector_count, segment_count = _comparison_stroke_counts(entry.prototype)
    return {
        "entity_kind": entry.entity_kind,
        "canonical_type": entry.canonical_type,
        "legend_page": entry.label.page,
        "legend_label": entry.label.text,
        "prototype_geometry_key": entry.prototype.geometry_key,
        "stroke_count": vector_count,
        "segment_count": segment_count,
    }


def _cluster_bbox_size_pt(cluster: _VectorCluster) -> dict[str, float]:
    return {
        "width": round(cluster.bbox_pt[2] - cluster.bbox_pt[0], 6),
        "height": round(cluster.bbox_pt[3] - cluster.bbox_pt[1], 6),
    }


def _cluster_contains_nonmodifier_text(
    cluster: _VectorCluster,
    texts: Sequence[PdfTextObservation],
) -> bool:
    for observation in texts:
        if observation.page != cluster.page:
            continue
        if (
            _field_modifier_text(observation.text) is not None
            or _STRIPPABLE_FIELD_TEXT_RE.fullmatch(" ".join(observation.text.split()))
        ):
            continue
        if (
            cluster.bbox_pt[0] <= observation.x_pt <= cluster.bbox_pt[2]
            and cluster.bbox_pt[1] <= observation.y_pt <= cluster.bbox_pt[3]
        ):
            return True
    return False


def _cluster_scale_ratio(
    cluster: _VectorCluster,
    prototype: _VectorCluster,
) -> float:
    candidate_bbox = cluster.bbox_pt
    prototype_bbox = prototype.bbox_pt
    candidate_extent = max(
        candidate_bbox[2] - candidate_bbox[0],
        candidate_bbox[3] - candidate_bbox[1],
        1e-9,
    )
    prototype_extent = max(
        prototype_bbox[2] - prototype_bbox[0],
        prototype_bbox[3] - prototype_bbox[1],
        1e-9,
    )
    return candidate_extent / prototype_extent


def _unresolved_match_reason(
    cluster: _VectorCluster,
    prototype: _LegendEntry | None,
    texts: Sequence[PdfTextObservation],
) -> str:
    if _cluster_contains_nonmodifier_text(cluster, texts):
        return "contains text"
    if prototype is not None:
        scale_ratio = _cluster_scale_ratio(cluster, prototype.prototype)
        if scale_ratio > 2.5:
            return "cluster too large"
        if scale_ratio < 0.4:
            return "cluster too small"
    return "below threshold"


_INTERIOR_GLYPH_CODE_RE = re.compile(r"^[A-Z0-9]{1,3}$")


def _cluster_interior_code(
    bbox_pt: tuple[float, float, float, float],
    page_texts: Sequence[PdfTextObservation],
) -> tuple[str, tuple[str, ...]] | None:
    x0, y0, x1, y1 = bbox_pt
    margin = 1.5
    codes: set[str] = set()
    element_ids: list[str] = []
    for text in page_texts:
        if not (x0 - margin <= text.x_pt <= x1 + margin and y0 - margin <= text.y_pt <= y1 + margin):
            continue
        token = "".join(text.text.split()).upper()
        if not _INTERIOR_GLYPH_CODE_RE.fullmatch(token):
            continue
        codes.add(token)
        element_ids.append(text.element_id)
    if len(codes) != 1:
        return None
    return next(iter(codes)), tuple(element_ids)


def _match_cluster_to_legend_entries(
    cluster: _VectorCluster,
    entries: Sequence[_LegendEntry],
    *,
    texts: Sequence[PdfTextObservation] = (),
) -> tuple[_LegendEntry | None, dict[str, Any]]:
    if any(entry.interior_code is not None for entry in entries):
        page_texts = [text for text in texts if text.page == cluster.page]
        interior = _cluster_interior_code(cluster.bbox_pt, page_texts)
        cluster_code = interior[0] if interior is not None else None
        known_codes = {
            entry.interior_code
            for entry in entries
            if entry.interior_code is not None
        }
        if cluster_code is not None and cluster_code in known_codes:
            entries = tuple(
                entry for entry in entries if entry.interior_code == cluster_code
            )
        else:
            entries = tuple(
                entry
                for entry in entries
                if entry.interior_code is None or entry.interior_code == cluster_code
            )
    candidate_strokes = _comparison_stroke_counts(cluster)
    base_diagnostics: dict[str, Any] = {
        "nearest_type": None,
        "nearest_score": None,
        "second_type": None,
        "second_score": None,
        "threshold": _GLYPH_MATCH_SCORE_MIN,
        "absolute_floor": _GLYPH_MATCH_ABSOLUTE_FLOOR,
        "margin_threshold": _GLYPH_MATCH_MARGIN_MIN,
        "strong_score_threshold": _GLYPH_MATCH_STRONG_SCORE,
        "margin": None,
        "confidence": {"score": None, "margin": None},
        "reason": None,
        "bbox_size_pt": _cluster_bbox_size_pt(cluster),
        "stroke_count": candidate_strokes[0],
        "segment_count": candidate_strokes[1],
        "stripped_text_tags": list(cluster.stripped_text_tags),
        "cleanup_actions": list(cluster.cleanup_actions),
    }
    if not entries:
        return None, {
            **base_diagnostics,
            "reason": _unresolved_match_reason(cluster, None, texts),
            "nearest_prototype": None,
            "score": None,
            "second_best": None,
            "non_unique_reason": "no classified legend prototypes are available",
        }

    ranked: list[
        tuple[
            float,
            tuple[int, int],
            str,
            str,
            _LegendEntry,
        ]
    ] = []
    for entry in entries:
        prototype_strokes = _comparison_stroke_counts(entry.prototype)
        stroke_delta = (
            abs(candidate_strokes[0] - prototype_strokes[0]),
            abs(candidate_strokes[1] - prototype_strokes[1]),
        )
        ranked.append(
            (
                _cluster_match_score(cluster, entry.prototype),
                stroke_delta,
                entry.canonical_type,
                entry.label.element_id,
                entry,
            )
        )
    ranked.sort(
        key=lambda item: (
            -item[0],
            item[1],
            item[2],
            item[3],
            item[4].prototype.geometry_key,
        )
    )

    best = ranked[0]
    second = ranked[1] if len(ranked) > 1 else None
    margin = round(
        best[0] - (second[0] if second is not None else 0.0),
        6,
    )
    diagnostics: dict[str, Any] = {
        **base_diagnostics,
        "nearest_type": best[4].canonical_type,
        "nearest_score": best[0],
        "second_type": second[4].canonical_type if second is not None else None,
        "second_score": second[0] if second is not None else None,
        "margin": margin,
        "confidence": {"score": best[0], "margin": margin},
        "nearest_prototype": _prototype_diagnostic(best[4]),
        "score": best[0],
        "second_best": (
            {
                "prototype": _prototype_diagnostic(second[4]),
                "score": second[0],
            }
            if second is not None
            else None
        ),
        "non_unique_reason": None,
    }

    if best[0] < _GLYPH_MATCH_ABSOLUTE_FLOOR:
        diagnostics["reason"] = _unresolved_match_reason(
            cluster,
            best[4],
            texts,
        )
        diagnostics["non_unique_reason"] = (
            "nearest prototype score is below the absolute match floor"
        )
        return None, diagnostics

    if best[0] >= _GLYPH_MATCH_STRONG_SCORE:
        return best[4], diagnostics

    if best[0] >= _GLYPH_MATCH_SCORE_MIN and margin >= _GLYPH_MATCH_MARGIN_MIN:
        return best[4], diagnostics

    if best[0] < _GLYPH_MATCH_SCORE_MIN:
        diagnostics["reason"] = _unresolved_match_reason(
            cluster,
            best[4],
            texts,
        )
        diagnostics["non_unique_reason"] = (
            "nearest prototype score is below the margin-rule match minimum"
        )
        return None, diagnostics

    near = [
        item
        for item in ranked
        if best[0] - item[0] < _GLYPH_MATCH_MARGIN_MIN
        and item[0] >= _GLYPH_MATCH_ABSOLUTE_FLOOR
    ]
    competing_types = {
        (item[4].entity_kind, item[4].canonical_type)
        for item in near
    }
    if len(competing_types) <= 1:
        return best[4], diagnostics

    best_stroke_delta = min(item[1] for item in near)
    stroke_winners = [
        item for item in near if item[1] == best_stroke_delta
    ]
    winner_types = {
        (item[4].entity_kind, item[4].canonical_type)
        for item in stroke_winners
    }
    if len(stroke_winners) == 1 or len(winner_types) == 1:
        winner = sorted(
            stroke_winners,
            key=lambda item: (
                -item[0],
                item[2],
                item[3],
                item[4].prototype.geometry_key,
            ),
        )[0]
        has_competing_device = any(item[4].entity_kind != "equipment" for item in near)
        if winner[0] >= _GLYPH_MATCH_SCORE_MIN and not (
            winner[4].entity_kind == "equipment"
            and has_competing_device
            and winner[0] < _GLYPH_MATCH_STRONG_SCORE
        ):
            diagnostics["tie_breaker"] = "differentiating-stroke-count"
            diagnostics["selected_type"] = winner[4].canonical_type
            diagnostics["selected_score"] = winner[0]
            return winner[4], diagnostics

    diagnostics["reason"] = "tie within margin"
    diagnostics["non_unique_reason"] = (
        "near-tied legend prototypes remain non-unique after differentiating "
        "stroke-count comparison"
    )
    return None, diagnostics


_STRIPPABLE_FIELD_TEXT_RE = re.compile(r"""^[\sENR0-9+#"'.,:/-]+$""", re.IGNORECASE)


def _cluster_extent_pt(cluster: _VectorCluster) -> float:
    return max(
        cluster.bbox_pt[2] - cluster.bbox_pt[0],
        cluster.bbox_pt[3] - cluster.bbox_pt[1],
    )


def _make_vector_cluster(
    vectors: Sequence[PdfVectorPathObservation],
    *,
    stripped_text_tags: Sequence[str] = (),
    cleanup_actions: Sequence[str] = (),
    excluded_source_element_ids: Sequence[str] = (),
    _precomputed_ordered: tuple[PdfVectorPathObservation, ...] | None = None,
    _precomputed_bbox: tuple[float, float, float, float] | None = None,
    _precomputed_geometry_key: str | None = None,
) -> _VectorCluster:
    if _precomputed_ordered is not None:
        ordered = _precomputed_ordered
    elif len(vectors) == 1:
        ordered = (vectors[0],)
    else:
        ordered = tuple(
            sorted(
                vectors,
                key=lambda vector: (
                    _vector_bbox(vector),
                    _cluster_geometry_key((vector,)),
                    vector.element_id,
                ),
            )
        )
    if _precomputed_bbox is not None:
        bbox = _precomputed_bbox
    else:
        bbox = _vector_bbox(ordered[0])
        for vector in ordered[1:]:
            bbox = _bbox_union(bbox, _vector_bbox(vector))
    geometry_key = (
        _precomputed_geometry_key
        if _precomputed_geometry_key is not None
        else _cluster_geometry_key(ordered)
    )
    return _VectorCluster(
        page=ordered[0].page,
        vectors=ordered,
        bbox_pt=bbox,
        center_pt=((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0),
        shape_signature=_cluster_shape_signature(ordered, bbox),
        geometry_key=geometry_key,
        stripped_text_tags=tuple(sorted(set(stripped_text_tags))) if stripped_text_tags else (),
        cleanup_actions=tuple(dict.fromkeys(cleanup_actions)) if cleanup_actions else (),
        excluded_source_element_ids=tuple(sorted(set(excluded_source_element_ids))) if excluded_source_element_ids else (),
    )


def _strippable_text_tags(
    cluster: _VectorCluster,
    texts: Sequence[PdfTextObservation],
) -> tuple[PdfTextObservation, ...]:
    matched: list[PdfTextObservation] = []
    for observation in texts:
        if observation.page != cluster.page:
            continue
        cleaned = " ".join(observation.text.split())
        if not cleaned or not _STRIPPABLE_FIELD_TEXT_RE.fullmatch(cleaned):
            continue
        if len(cleaned) > 12:
            continue
        pad = max(1.0, float(observation.font_size_pt or 0.0) * 0.25)
        if (
            cluster.bbox_pt[0] - pad <= observation.x_pt <= cluster.bbox_pt[2] + pad
            and cluster.bbox_pt[1] - pad <= observation.y_pt <= cluster.bbox_pt[3] + pad
        ):
            matched.append(observation)
    return tuple(
        sorted(
            matched,
            key=lambda item: (item.element_id, item.text),
        )
    )


def _is_leader_vector(
    vector: PdfVectorPathObservation,
    *,
    glyph_extent_pt: float,
) -> bool:
    if (
        vector.closed
        or _vector_contains_bezier(vector)
        or _paint_family(vector) != "stroke"
    ):
        return False
    bbox = _vector_bbox(vector)
    width = bbox[2] - bbox[0]
    height = bbox[3] - bbox[1]
    extent = max(width, height)
    thickness = min(width, height)
    length = sum(
        _distance_pt(first[0], first[1], second[0], second[1])
        for first, second in _vector_segments(vector)
    )
    return (
        extent >= 1.60 * glyph_extent_pt
        and thickness <= max(1.0, 0.15 * glyph_extent_pt)
        and length >= 1.60 * glyph_extent_pt
    )



def _peripheral_stroked_tag_ids(
    cluster: _VectorCluster,
    *,
    excluded: set[str],
    glyph_extent_pt: float,
) -> set[str]:
    remaining = [v for v in cluster.vectors if v.element_id not in excluded]
    if len(remaining) < 3:
        return set()
    max_tag_len = min(4.5, 0.30 * glyph_extent_pt)
    tiny_open: list[PdfVectorPathObservation] = []
    body: list[PdfVectorPathObservation] = []
    for vector in remaining:
        if not vector.closed and len(vector.points_pt) == 2:
            p0, p1 = vector.points_pt[0], vector.points_pt[1]
            seg_len = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
            if seg_len <= max_tag_len:
                tiny_open.append(vector)
                continue
        body.append(vector)
    if len(tiny_open) < 2 or not body:
        return set()
    body_bboxes = [_vector_bbox(v) for v in body]
    bx0 = min(b[0] for b in body_bboxes)
    by0 = min(b[1] for b in body_bboxes)
    bx1 = max(b[2] for b in body_bboxes)
    by1 = max(b[3] for b in body_bboxes)
    body_extent = max(bx1 - bx0, by1 - by0)
    if body_extent < 0.45 * glyph_extent_pt:
        return set()
    body_endpoints = [pt for v in body for pt in v.points_pt]
    stripped: set[str] = set()
    for vector in tiny_open:
        p0, p1 = vector.points_pt[0], vector.points_pt[1]
        shares_endpoint = any(
            math.hypot(pt[0] - bp[0], pt[1] - bp[1]) <= 0.5
            for pt in (p0, p1)
            for bp in body_endpoints
        )
        if shares_endpoint:
            continue
        outside_body = any(
            not (bx0 <= pt[0] <= bx1 and by0 <= pt[1] <= by1)
            for pt in (p0, p1)
        )
        if outside_body:
            stripped.add(vector.element_id)
    if len(stripped) < 2:
        return set()
    return stripped


def _strip_cluster_for_matching(
    cluster: _VectorCluster,
    *,
    texts: Sequence[PdfTextObservation],
    glyph_extent_pt: float,
) -> _VectorCluster:
    tags = _strippable_text_tags(cluster, texts)
    excluded: set[str] = set(cluster.excluded_source_element_ids)
    actions = list(cluster.cleanup_actions)

    if _cluster_extent_pt(cluster) > 1.50 * glyph_extent_pt:
        leaders = {
            vector.element_id
            for vector in cluster.vectors
            if _is_leader_vector(vector, glyph_extent_pt=glyph_extent_pt)
        }
        if leaders and len(leaders) < len(cluster.vectors):
            excluded.update(leaders)
            actions.append("removed-leader-lines")

    if tags:
        text_vector_ids: set[str] = set()
        for observation in tags:
            radius = max(3.5, float(observation.font_size_pt or 5.0))
            max_extent = max(3.0, 0.55 * glyph_extent_pt)
            for vector in cluster.vectors:
                if vector.element_id in excluded:
                    continue
                bbox = _vector_bbox(vector)
                extent = max(bbox[2] - bbox[0], bbox[3] - bbox[1])
                center = ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
                if (
                    extent <= max_extent
                    and _distance_pt(
                        center[0],
                        center[1],
                        observation.x_pt,
                        observation.y_pt,
                    )
                    <= radius
                ):
                    text_vector_ids.add(vector.element_id)
        if text_vector_ids and len(excluded | text_vector_ids) < len(cluster.vectors):
            excluded.update(text_vector_ids)
            actions.append("stripped-text-glyphs")
        actions.append("recorded-stripped-text-tags")

    peripheral_tags = _peripheral_stroked_tag_ids(
        cluster,
        excluded=excluded,
        glyph_extent_pt=glyph_extent_pt,
    )
    if peripheral_tags and len(excluded | peripheral_tags) < len(cluster.vectors):
        excluded.update(peripheral_tags)
        actions.append("stripped-peripheral-stroked-tags")

    kept = [
        vector for vector in cluster.vectors
        if vector.element_id not in excluded
    ]
    if not kept:
        kept = list(cluster.vectors)
        excluded.clear()
    return _make_vector_cluster(
        kept,
        stripped_text_tags=(
            *cluster.stripped_text_tags,
            *(item.text for item in tags),
        ),
        cleanup_actions=actions,
        excluded_source_element_ids=excluded,
    )


def _split_connected_components(
    cluster: _VectorCluster,
    *,
    glyph_extent_pt: float,
    gap_pt: float = 0.75,
) -> tuple[_VectorCluster, ...]:
    if len(cluster.vectors) <= 1:
        return (cluster,)
    parent = list(range(len(cluster.vectors)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first: int, second: int) -> None:
        first_root = find(first)
        second_root = find(second)
        if first_root == second_root:
            return
        if first_root < second_root:
            parent[second_root] = first_root
        else:
            parent[first_root] = second_root

    bboxes = [_vector_bbox(vector) for vector in cluster.vectors]
    for first in range(len(cluster.vectors)):
        for second in range(first + 1, len(cluster.vectors)):
            if _bbox_gap_pt(bboxes[first], bboxes[second]) <= gap_pt:
                union(first, second)

    raw_groups: dict[int, list[PdfVectorPathObservation]] = {}
    for index, vector in enumerate(cluster.vectors):
        raw_groups.setdefault(find(index), []).append(vector)
    if len(raw_groups) <= 1:
        return (cluster,)

    components = [
        _make_vector_cluster(group)
        for _root, group in sorted(raw_groups.items())
    ]
    anchors = [
        component
        for component in components
        if _cluster_extent_pt(component) >= 0.60 * glyph_extent_pt
    ]
    if not anchors:
        return (cluster,)

    grouped: dict[str, list[PdfVectorPathObservation]] = {
        anchor.geometry_key: list(anchor.vectors)
        for anchor in anchors
    }
    unassigned: list[_VectorCluster] = []
    for component in components:
        if component in anchors:
            continue
        candidates: list[tuple[float, _VectorCluster]] = []
        for anchor in anchors:
            pad = 0.15 * glyph_extent_pt
            center_x, center_y = component.center_pt
            if (
                anchor.bbox_pt[0] - pad <= center_x <= anchor.bbox_pt[2] + pad
                and anchor.bbox_pt[1] - pad <= center_y <= anchor.bbox_pt[3] + pad
            ):
                candidates.append(
                    (
                        _distance_pt(
                            center_x,
                            center_y,
                            anchor.center_pt[0],
                            anchor.center_pt[1],
                        ),
                        anchor,
                    )
                )
        if candidates:
            _distance, anchor = min(
                candidates,
                key=lambda item: (item[0], item[1].geometry_key),
            )
            grouped[anchor.geometry_key].extend(component.vectors)
        else:
            unassigned.append(component)

    output = [
        _make_vector_cluster(
            vectors,
            stripped_text_tags=cluster.stripped_text_tags,
            cleanup_actions=(
                *cluster.cleanup_actions,
                "split-oversized-connected-components",
            ),
            excluded_source_element_ids=cluster.excluded_source_element_ids,
        )
        for _key, vectors in sorted(grouped.items())
    ]
    output.extend(
        _make_vector_cluster(
            component.vectors,
            stripped_text_tags=cluster.stripped_text_tags,
            cleanup_actions=(
                *cluster.cleanup_actions,
                "split-oversized-connected-components",
            ),
            excluded_source_element_ids=cluster.excluded_source_element_ids,
        )
        for component in unassigned
    )
    if len(output) <= 1:
        return (cluster,)
    return tuple(
        sorted(
            output,
            key=lambda item: (item.bbox_pt, item.geometry_key),
        )
    )


def _merge_undersized_clusters(
    clusters: Sequence[_VectorCluster],
    *,
    prototype_extents: Sequence[float],
) -> tuple[_VectorCluster, ...]:
    if not clusters or not prototype_extents:
        return tuple(clusters)
    smallest_prototype = min(prototype_extents)
    glyph_width = max(prototype_extents)
    undersized_limit = 0.40 * smallest_prototype
    remaining = list(clusters)
    result: list[_VectorCluster] = []

    while remaining:
        cluster = remaining.pop(0)
        if _cluster_extent_pt(cluster) >= undersized_limit or not remaining:
            result.append(cluster)
            continue
        candidates = [
            (index, other)
            for index, other in enumerate(remaining)
            if other.page == cluster.page
            and _bbox_gap_pt(cluster.bbox_pt, other.bbox_pt) <= glyph_width
        ]
        if not candidates:
            result.append(cluster)
            continue
        index, neighbor = min(
            candidates,
            key=lambda item: (
                _cluster_extent_pt(item[1]) >= undersized_limit,
                _bbox_gap_pt(cluster.bbox_pt, item[1].bbox_pt),
                _distance_pt(
                    cluster.center_pt[0],
                    cluster.center_pt[1],
                    item[1].center_pt[0],
                    item[1].center_pt[1],
                ),
                item[1].geometry_key,
            ),
        )
        remaining.pop(index)
        result.append(
            _make_vector_cluster(
                (*cluster.vectors, *neighbor.vectors),
                stripped_text_tags=(
                    *cluster.stripped_text_tags,
                    *neighbor.stripped_text_tags,
                ),
                cleanup_actions=(
                    *cluster.cleanup_actions,
                    *neighbor.cleanup_actions,
                    "merged-undersized-neighbor",
                ),
                excluded_source_element_ids=(
                    *cluster.excluded_source_element_ids,
                    *neighbor.excluded_source_element_ids,
                ),
            )
        )

    return tuple(
        sorted(
            result,
            key=lambda item: (item.page, item.bbox_pt, item.geometry_key),
        )
    )


def _prepare_field_clusters(
    clusters: Sequence[_VectorCluster],
    *,
    prototype_geometry_keys: set[tuple[int, str]],
    legend_entries_by_page: Mapping[int, Sequence[_LegendEntry]],
    references_by_page: Mapping[int, Sequence[_LegendReference]],
    texts: Sequence[PdfTextObservation],
) -> tuple[_VectorCluster, ...]:
    entries_for_page: dict[int, tuple[_LegendEntry, ...]] = {}
    for cluster in clusters:
        page_entries = list(legend_entries_by_page.get(cluster.page, ()))
        for reference in references_by_page.get(cluster.page, ()):
            page_entries.extend(
                legend_entries_by_page.get(reference.legend_page, ())
            )
        entries_for_page[cluster.page] = tuple(
            sorted(
                {
                    (
                        entry.canonical_type,
                        entry.label.element_id,
                        entry.prototype.geometry_key,
                    ): entry
                    for entry in page_entries
                }.values(),
                key=lambda entry: (
                    entry.canonical_type,
                    entry.label.element_id,
                    entry.prototype.geometry_key,
                ),
            )
        )

    prepared: list[_VectorCluster] = []
    extents_by_page: dict[int, tuple[float, ...]] = {}
    oversized_sample_pages: set[int] = set()
    for page, entries in entries_for_page.items():
        extents_by_page[page] = tuple(
            _cluster_extent_pt(entry.prototype)
            for entry in entries
            if _cluster_extent_pt(entry.prototype) <= _GLYPH_PATH_MAX_EXTENT_PT
        )
        if any(_cluster_extent_pt(entry.prototype) > _GLYPH_PATH_MAX_EXTENT_PT for entry in entries):
            oversized_sample_pages.add(page)
        # Enlarged printed samples do not establish physical field-symbol
        # size. Keep existing cleanup/neighbor-merging distances unchanged.

    for cluster in clusters:
        if (cluster.page, cluster.geometry_key) in prototype_geometry_keys:
            continue
        extents = extents_by_page.get(cluster.page, ())
        if not extents:
            prepared.append(cluster)
            continue
        glyph_extent = max(extents)
        cleaned = _strip_cluster_for_matching(
            cluster,
            texts=texts,
            glyph_extent_pt=glyph_extent,
        )
        recovered_border_topology = (cluster.page in oversized_sample_pages
                                     and _nested_rectangle_sample(cleaned))
        if _cluster_extent_pt(cleaned) > 2.5 * glyph_extent and not recovered_border_topology:
            prepared.extend(
                _split_connected_components(
                    cleaned,
                    glyph_extent_pt=glyph_extent,
                )
            )
        else:
            prepared.append(cleaned)

    merged: list[_VectorCluster] = []
    for page in sorted({cluster.page for cluster in prepared}):
        page_clusters = [
            cluster for cluster in prepared
            if cluster.page == page
        ]
        merged.extend(
            _merge_undersized_clusters(
                page_clusters,
                prototype_extents=extents_by_page.get(page, ()),
            )
        )
    return tuple(
        sorted(
            merged,
            key=lambda item: (item.page, item.bbox_pt, item.geometry_key),
        )
    )


def _cluster_small_vector_glyphs(
    vectors: Sequence[PdfVectorPathObservation],
    *,
    max_extent_pt: float = _GLYPH_PATH_MAX_EXTENT_PT,
) -> tuple[_VectorCluster, ...]:
    small: list[
        tuple[
            PdfVectorPathObservation,
            tuple[float, float, float, float],
            tuple[Any, ...],
            str,
        ]
    ] = []
    for vector in vectors:
        bbox = _vector_bbox(vector)
        if (
            bbox[2] - bbox[0] <= max_extent_pt
            and bbox[3] - bbox[1] <= max_extent_pt
        ):
            rec = _single_vector_geometry_record(vector)
            gkey = hashlib.sha256(repr((rec,)).encode("utf-8")).hexdigest()[:24]
            small.append((vector, bbox, rec, gkey))

    small.sort(
        key=lambda item: (
            item[0].page,
            round(item[1][0], 6),
            round(item[1][1], 6),
            round(item[1][2], 6),
            round(item[1][3], 6),
            item[3],
        )
    )
    parent = list(range(len(small)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first_index: int, second_index: int) -> None:
        first_root = find(first_index)
        second_root = find(second_index)
        if first_root == second_root:
            return
        if first_root < second_root:
            parent[second_root] = first_root
        else:
            parent[first_root] = second_root

    cell_size = _GLYPH_CLUSTER_INDEX_CELL_PT
    buckets: dict[tuple[int, int, int], list[int]] = {}
    for second_index, (second, second_bbox, _rec, _gkey) in enumerate(small):
        min_cell_x = math.floor(
            (second_bbox[0] - _GLYPH_CLUSTER_GAP_PT) / cell_size
        )
        max_cell_x = math.floor(
            (second_bbox[2] + _GLYPH_CLUSTER_GAP_PT) / cell_size
        )
        min_cell_y = math.floor(
            (second_bbox[1] - _GLYPH_CLUSTER_GAP_PT) / cell_size
        )
        max_cell_y = math.floor(
            (second_bbox[3] + _GLYPH_CLUSTER_GAP_PT) / cell_size
        )
        second_root = find(second_index)
        page = second.page
        seen_indexes: set[int] = set()
        for cell_x in range(min_cell_x, max_cell_x + 1):
            for cell_y in range(min_cell_y, max_cell_y + 1):
                cell_bucket = buckets.get((page, cell_x, cell_y))
                if not cell_bucket:
                    continue
                for first_index in cell_bucket:
                    if first_index in seen_indexes:
                        continue
                    seen_indexes.add(first_index)
                    first_root = find(first_index)
                    if first_root == second_root:
                        continue
                    first_bbox = small[first_index][1]
                    combined = _bbox_union(first_bbox, second_bbox)
                    if (
                        combined[2] - combined[0] > max_extent_pt
                        or combined[3] - combined[1] > max_extent_pt
                    ):
                        continue
                    if _bbox_gap_pt(first_bbox, second_bbox) <= _GLYPH_CLUSTER_GAP_PT:
                        if first_root < second_root:
                            parent[second_root] = first_root
                            second_root = first_root
                        else:
                            parent[first_root] = second_root

        own_min_cell_x = math.floor(second_bbox[0] / cell_size)
        own_max_cell_x = math.floor(second_bbox[2] / cell_size)
        own_min_cell_y = math.floor(second_bbox[1] / cell_size)
        own_max_cell_y = math.floor(second_bbox[3] / cell_size)
        for cell_x in range(own_min_cell_x, own_max_cell_x + 1):
            for cell_y in range(own_min_cell_y, own_max_cell_y + 1):
                buckets.setdefault(
                    (second.page, cell_x, cell_y),
                    [],
                ).append(second_index)

    grouped: dict[int, list[tuple[PdfVectorPathObservation, tuple[float, float, float, float], tuple[Any, ...], str]]] = {}
    for index, item in enumerate(small):
        grouped.setdefault(find(index), []).append(item)

    clusters: list[_VectorCluster] = []
    for group in grouped.values():
        if len(group) == 1:
            vector, bbox, _rec, gkey = group[0]
            if _is_white_paint_vector(vector):
                continue
            clusters.append(
                _make_vector_cluster(
                    (vector,),
                    _precomputed_ordered=(vector,),
                    _precomputed_bbox=bbox,
                    _precomputed_geometry_key=gkey,
                )
            )
            continue
        bbox = group[0][1]
        for item in group[1:]:
            bbox = _bbox_union(bbox, item[1])
        if (
            bbox[2] - bbox[0] > max_extent_pt
            or bbox[3] - bbox[1] > max_extent_pt
        ):
            continue
        group.sort(key=lambda item: (item[1], item[3], item[0].element_id))
        vectors_in_group = tuple(item[0] for item in group)
        if all(_is_white_paint_vector(vector) for vector in vectors_in_group):
            continue
        records = sorted(item[2] for item in group)
        gkey = hashlib.sha256(repr(tuple(records)).encode("utf-8")).hexdigest()[:24]
        clusters.append(
            _make_vector_cluster(
                vectors_in_group,
                _precomputed_ordered=vectors_in_group,
                _precomputed_bbox=bbox,
                _precomputed_geometry_key=gkey,
            )
        )

    return tuple(
        sorted(
            clusters,
            key=lambda cluster: (
                cluster.page,
                cluster.bbox_pt,
                cluster.geometry_key,
            ),
        )
    )


_SHX_TEXT_AUTHOR = SHX_TEXT_ANNOTATION_AUTHOR
# Letter strokes are drawn inside their string's outline; a hairline of slack
# absorbs stroke width without reaching outside the drawn text.
_SHX_TEXT_BOX_TOLERANCE_PT = 0.5


def _is_shx_text_annotation(symbol: PdfSymbolObservation) -> bool:
    """Whether one symbol observation is an AutoCAD SHX drawn-text annotation."""

    return (
        symbol.source_kind == "annotation:square"
        and bool(symbol.metadata.get("cad_shx_text"))
    )


def _is_multi_character_shx_text(contents: str) -> bool:
    """Whether drawn SHX text reads as words rather than a glyph code.

    Multi-word or five-or-more character strings are sheet text (titles,
    view names, wrapped legend labels). Short unspaced strings stay glyphs:
    on CAD electrical sheets the switch symbols themselves are the single
    letters S, D, V and the digit subscripts drawn beside them.
    """

    cleaned = " ".join(contents.split())
    return " " in cleaned or len(cleaned) >= 5


def _box_is_rotated_text_box(
    box: tuple[float, float, float, float],
    contents_length: int,
) -> bool:
    """Whether a drawn-text rectangle encloses rotated rather than run-in text.

    A run-in string's box is one letter tall: its long side grows with the
    string while its short side stays at the letter height. Text drawn at
    about forty-five degrees gets a bounding box that grows in both
    directions, so a long string whose box is squarish means rotated text.
    Such a box must not exclude letter strokes: it covers glyphs the string
    does not actually enclose.
    """

    if contents_length < 4:
        return False
    width = box[2] - box[0]
    height = box[3] - box[1]
    if width <= 0.0 or height <= 0.0:
        return False
    return min(width, height) > 0.8 * max(width, height)


def _stroke_is_letter_sized(
    vector_bbox: tuple[float, float, float, float],
    box: tuple[float, float, float, float],
) -> bool:
    """Whether one stroke is small enough to be a letter inside a text box.

    A letter stroke is at most one line tall. A tag box that happens to hold
    a piece of a device glyph (a duplex's centre line crossing a ``GFI`` box)
    must not exclude that stroke from clustering: the stroke is longer than
    the box is tall, so it is not a letter.
    """

    extent = max(
        vector_bbox[2] - vector_bbox[0],
        vector_bbox[3] - vector_bbox[1],
    )
    return extent <= (box[3] - box[1]) + 2.0 * _SHX_TEXT_BOX_TOLERANCE_PT


class _ShxTextBoxIndex:
    """Per-page interval index over drawn SHX text boxes.

    Testing every vector against every box is vectors times boxes and ran
    twice per import; sorting the boxes by left edge and bisecting keeps each
    lookup to the boxes whose x range overlaps the vector's. Boxes of rotated
    text are dropped at build time: their rectangles cover glyphs the text
    does not actually enclose.
    """

    def __init__(
        self,
        symbols: Sequence[PdfSymbolObservation],
        *,
        multi_character_only: bool,
    ) -> None:
        boxes_by_page: dict[int, list[tuple[tuple[float, float, float, float], int]]] = {}
        for symbol in symbols:
            if not _is_shx_text_annotation(symbol):
                continue
            rect = symbol.metadata.get("rect_pt")
            contents = str(symbol.metadata.get("contents") or "")
            if not isinstance(rect, (list, tuple)) or len(rect) != 4:
                continue
            box = (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
            if multi_character_only and not _is_multi_character_shx_text(contents):
                continue
            if _box_is_rotated_text_box(box, len(" ".join(contents.split()))):
                continue
            boxes_by_page.setdefault(symbol.page, []).append(
                (box, len(" ".join(contents.split())))
            )
        self._entries_by_page: dict[int, list[tuple[tuple[float, float, float, float], int]]] = {
            page: sorted(boxes, key=lambda item: (item[0][0], item[0][2]))
            for page, boxes in boxes_by_page.items()
        }
        self._starts_by_page: dict[int, list[float]] = {
            page: [box[0] for box, _length in entries]
            for page, entries in self._entries_by_page.items()
        }

    def candidates(
        self,
        page: int,
        x0: float,
        x1: float,
    ) -> tuple[tuple[tuple[float, float, float, float], int], ...]:
        entries = self._entries_by_page.get(page, ())
        if not entries:
            return ()
        starts = self._starts_by_page[page]
        high = bisect.bisect_right(starts, x1 + _SHX_TEXT_BOX_TOLERANCE_PT)
        return tuple(
            entry
            for entry in entries[:high]
            if entry[0][2] >= x0 - _SHX_TEXT_BOX_TOLERANCE_PT
        )


def _points_inside_box_pt(
    points: Sequence[tuple[float, float]],
    box: tuple[float, float, float, float],
    *,
    tolerance_pt: float,
) -> bool:
    x0, y0, x1, y1 = box
    return all(
        x0 - tolerance_pt <= x <= x1 + tolerance_pt
        and y0 - tolerance_pt <= y <= y1 + tolerance_pt
        for x, y in points
    )


_DASH_ARC_MIN_DASHES = 4
_DASH_ARC_MIN_SEGMENT_PT = 2.0
_DASH_ARC_MAX_SEGMENT_PT = 34.0
_DASH_ARC_CHAIN_GAP_PT = 30.0
# A circuit arc's circle is larger than any device glyph: an arc that could
# close inside the glyph size limit may be a glyph outline drawn in pieces.
_DASH_ARC_MIN_RADIUS_PT = _GLYPH_PATH_MAX_EXTENT_PT / 2.0
_DASH_ARC_MAX_RADIUS_PT = 600.0
_DASH_ARC_FIT_TOLERANCE_PT = 1.0
_DASH_ARC_FIT_TOLERANCE_RATIO = 0.01
_DASH_ARC_TANGENT_TOLERANCE_RAD = 0.61
# A curved dash bends away from its chord by at most this share of the chord.
_DASH_CURVE_MAX_SAGITTA_RATIO = 0.25


@dataclass(frozen=True, slots=True)
class _Dash:
    vector: PdfVectorPathObservation
    start: tuple[float, float]
    end: tuple[float, float]
    middle: tuple[float, float]


def _dash_segment(vector: PdfVectorPathObservation) -> _Dash | None:
    """One short open dash, straight or gently curved, or None.

    A dash runs one way along its chord: every point projects forward along
    the chord and stays within a small bend of it. Its middle is the point
    halfway along the drawn path, which lies on the arc a curved dash follows.
    """

    points = vector.points_pt
    if vector.closed or len(points) < 2:
        return None
    start, end = points[0], points[-1]
    chord = math.hypot(end[0] - start[0], end[1] - start[1])
    if not _DASH_ARC_MIN_SEGMENT_PT <= chord <= _DASH_ARC_MAX_SEGMENT_PT:
        return None
    if len(points) == 2:
        return _Dash(
            vector,
            start,
            end,
            ((start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0),
        )
    unit = ((end[0] - start[0]) / chord, (end[1] - start[1]) / chord)
    bend_limit = _DASH_CURVE_MAX_SAGITTA_RATIO * chord
    previous = 0.0
    for x, y in points:
        along = (x - start[0]) * unit[0] + (y - start[1]) * unit[1]
        across = (x - start[0]) * unit[1] - (y - start[1]) * unit[0]
        if abs(across) > bend_limit or along < previous - 1e-6:
            return None
        previous = along
    lengths = [
        math.hypot(second[0] - first[0], second[1] - first[1])
        for first, second in zip(points, points[1:])
    ]
    remaining = sum(lengths) / 2.0
    middle = end
    for (first, second), length in zip(zip(points, points[1:]), lengths):
        if remaining <= length:
            share = remaining / length if length > 0.0 else 0.0
            middle = (
                first[0] + share * (second[0] - first[0]),
                first[1] + share * (second[1] - first[1]),
            )
            break
        remaining -= length
    return _Dash(vector, start, end, middle)


def _fit_circle(
    points: Sequence[tuple[float, float]],
) -> tuple[float, float, float] | None:
    """Least-squares circle through points, as (x, y, radius), or None."""

    count = len(points)
    sum_x = sum(x for x, _ in points)
    sum_y = sum(y for _, y in points)
    sum_x2 = sum(x * x for x, _ in points)
    sum_y2 = sum(y * y for _, y in points)
    sum_xy = sum(x * y for x, y in points)
    sum_xz = sum(x * (x * x + y * y) for x, y in points)
    sum_yz = sum(y * (x * x + y * y) for x, y in points)
    sum_z = sum(x * x + y * y for x, y in points)
    matrix = (
        (sum_x2, sum_xy, sum_x),
        (sum_xy, sum_y2, sum_y),
        (sum_x, sum_y, float(count)),
    )
    rhs = (-sum_xz, -sum_yz, -sum_z)

    def determinant3(m: tuple[tuple[float, ...], ...]) -> float:
        return (
            m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
            - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
            + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0])
        )

    det = determinant3(matrix)
    if abs(det) <= 1e-9:
        return None
    swapped = tuple(
        tuple(rhs[index] if column == 0 else matrix[index][column] for column in range(3))
        for index in range(3)
    )
    a = determinant3(swapped) / det
    swapped = tuple(
        tuple(rhs[index] if column == 1 else matrix[index][column] for column in range(3))
        for index in range(3)
    )
    b = determinant3(swapped) / det
    swapped = tuple(
        tuple(rhs[index] if column == 2 else matrix[index][column] for column in range(3))
        for index in range(3)
    )
    c = determinant3(swapped) / det
    center_x = -a / 2.0
    center_y = -b / 2.0
    radius_squared = center_x * center_x + center_y * center_y - c
    if radius_squared <= 0.0:
        return None
    return center_x, center_y, math.sqrt(radius_squared)


def _dashed_arc_train_vector_ids(
    vectors: Sequence[PdfVectorPathObservation],
) -> set[str]:
    """Element ids of dashes that run along a common circuit-sized arc.

    Circuit arcs are drawn as chains of separate short dashes, straight or
    gently curved. Dashes are linked end to end into chains (each dash end to
    the nearest end of another dash, when that link is mutual), so a device
    glyph, a tag or a second arc meeting a chain cannot pull it apart. Any
    four consecutive dashes of a chain whose middles share one circle, larger
    than a glyph and each dash running along its tangent, are wiring, not
    glyph strokes. Straight dashed runs fit no such circle and are left
    untouched.
    """

    by_page: dict[int, list[PdfVectorPathObservation]] = {}
    for vector in vectors:
        by_page.setdefault(vector.page, []).append(vector)
    matched: set[str] = set()
    for page in sorted(by_page):
        matched.update(_page_dashed_arc_train_vector_ids(by_page[page]))
    return matched


def _dash_window_on_arc(window: Sequence[_Dash]) -> bool:
    """Whether consecutive dashes lie along one circuit-sized circle."""

    circle = _fit_circle([dash.middle for dash in window])
    if circle is None:
        return False
    center_x, center_y, radius = circle
    if not _DASH_ARC_MIN_RADIUS_PT <= radius <= _DASH_ARC_MAX_RADIUS_PT:
        return False
    tolerance = _DASH_ARC_FIT_TOLERANCE_PT + _DASH_ARC_FIT_TOLERANCE_RATIO * radius
    alignment = math.cos(_DASH_ARC_TANGENT_TOLERANCE_RAD)
    for dash in window:
        offset = (dash.middle[0] - center_x, dash.middle[1] - center_y)
        if abs(math.hypot(*offset) - radius) > tolerance:
            return False
        direction = (dash.end[0] - dash.start[0], dash.end[1] - dash.start[1])
        tangent = (-offset[1], offset[0])
        norm = math.hypot(*direction) * math.hypot(*tangent)
        if norm <= 1e-9:
            return False
        dot = direction[0] * tangent[0] + direction[1] * tangent[1]
        if not math.isfinite(dot) or abs(dot) / norm < alignment:
            return False
    return True


def _nearest_dash_endpoints(
    ends: Sequence[tuple[float, float]],
) -> dict[int, int]:
    """Exact radius-bounded nearest ends, excluding the query's own dash.

    Coordinate groups retain the lowest indices from two distinct dashes.
    The first eligible index is the lexicographic winner at that coordinate.
    Cells stay one chain gap wide. Within each cell, search outward along its
    wider axis and stop only when that axis distance exceeds the best actual
    hypot distance. Equality is retained for endpoint-index tie breaking.
    """
    grouped: dict[tuple[float, float], list[int]] = {}
    cell = _DASH_ARC_CHAIN_GAP_PT
    for index, point in enumerate(ends):
        indices = grouped.setdefault(point, [])
        if len(indices) < 2 and all(other // 2 != index // 2 for other in indices):
            indices.append(index)
    grid: dict[tuple[int, int], list[tuple[tuple[float, float], list[int]]]] = {}
    for point, indices in grouped.items():
        key = (math.floor(point[0] / cell), math.floor(point[1] / cell))
        grid.setdefault(key, []).append((point, indices))
    cells = {}
    for key, entries in grid.items():
        xs = [point[0] for point, _ in entries]
        ys = [point[1] for point, _ in entries]
        bounds = (min(xs), min(ys), max(xs), max(ys))
        axis = int(bounds[3] - bounds[1] > bounds[2] - bounds[0])
        entries.sort(key=lambda entry: entry[0][axis])
        cells[key] = (axis, [point[axis] for point, _ in entries], entries, bounds)
    nearest: dict[int, int] = {}
    offsets = ((0, 0), *((dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                          if (dx, dy) != (0, 0)))
    for index, (x, y) in enumerate(ends):
        coincident = grouped[(x, y)]
        if len(coincident) == 2:
            nearest[index] = next(other for other in coincident if other // 2 != index // 2)
            continue
        cell_x, cell_y = math.floor(x / cell), math.floor(y / cell)
        best: tuple[float, int] | None = None
        for dx, dy in offsets:
            data = cells.get((cell_x + dx, cell_y + dy))
            if data is None:
                continue
            axis, positions, entries, bounds = data
            radius = best[0] if best is not None else cell
            if max(bounds[0] - x, x - bounds[2], bounds[1] - y, y - bounds[3]) > radius:
                continue
            query = (x, y)[axis]
            right = bisect.bisect_left(positions, query)
            left = right - 1
            while left >= 0 or right < len(entries):
                if right == len(entries) or (
                    left >= 0 and query - positions[left] <= positions[right] - query
                ):
                    position = left
                    left -= 1
                else:
                    position = right
                    right += 1
                radius = best[0] if best is not None else cell
                if abs(positions[position] - query) > radius:
                    break
                point, indices = entries[position]
                other = next((value for value in indices if value // 2 != index // 2), None)
                if other is None:
                    continue
                distance = math.hypot(point[0] - x, point[1] - y)
                if distance <= cell:
                    candidate = (distance, other)
                    if best is None or candidate < best:
                        best = candidate
        if best is not None:
            nearest[index] = best[1]
    return nearest


def _page_dashed_arc_train_vector_ids(
    vectors: Sequence[PdfVectorPathObservation],
) -> set[str]:
    """Dashed-arc dash ids among the vectors of one page."""

    dashes = sorted(
        (
            dash
            for dash in (_dash_segment(vector) for vector in vectors)
            if dash is not None
        ),
        key=lambda dash: dash.vector.element_id,
    )
    if len(dashes) < _DASH_ARC_MIN_DASHES:
        return set()

    # Every dash end, bucketed on a grid one chain gap wide.
    ends: list[tuple[float, float]] = []
    for dash in dashes:
        ends.extend((dash.start, dash.end))
    nearest = _nearest_dash_endpoints(ends)

    # Mutual nearest ends link two dashes; each dash end links at most once,
    # so the links form simple chains.
    links: dict[int, list[int]] = {}
    for index, other in nearest.items():
        if nearest.get(other) == index and index < other:
            links.setdefault(index // 2, []).append(other // 2)
            links.setdefault(other // 2, []).append(index // 2)

    matched: set[str] = set()
    visited: set[int] = set()
    for first in range(len(dashes)):
        if first in visited or len(links.get(first, ())) == 2:
            continue
        chain = [first]
        visited.add(first)
        while True:
            following = [
                other for other in sorted(links.get(chain[-1], ()))
                if other not in visited
            ]
            if not following:
                break
            chain.append(following[0])
            visited.add(following[0])
        for offset in range(len(chain) - _DASH_ARC_MIN_DASHES + 1):
            window = [dashes[index] for index in chain[offset:offset + _DASH_ARC_MIN_DASHES]]
            if _dash_window_on_arc(window):
                matched.update(dash.vector.element_id for dash in window)
    # Closed loops of dashes (every dash linked on both ends).
    for first in range(len(dashes)):
        if first in visited:
            continue
        chain = [first]
        visited.add(first)
        while True:
            following = [
                other for other in sorted(links.get(chain[-1], ()))
                if other not in visited
            ]
            if not following:
                break
            chain.append(following[0])
            visited.add(following[0])
        if len(chain) < _DASH_ARC_MIN_DASHES:
            continue
        loop = chain + chain[: _DASH_ARC_MIN_DASHES - 1]
        for offset in range(len(chain)):
            window = [dashes[index] for index in loop[offset:offset + _DASH_ARC_MIN_DASHES]]
            if len(window) == _DASH_ARC_MIN_DASHES and _dash_window_on_arc(window):
                matched.update(dash.vector.element_id for dash in window)
    return matched


# A path painted at or below this constant alpha is a screened background
# layer (architecture traced under the electrical work), not device linework.
_SCREENED_BACKGROUND_ALPHA_MAX = 0.5
# A stroked path painted at or above this grayscale luminance on a page that
# also paints dark foreground strokes is a halftone architectural background
# layer (CAD monochrome screening without PDF transparency).
_SCREENED_BACKGROUND_GRAY_MIN = 0.55
# Minimum stroke-weight ratio separating thick circuit-wiring runs from
# thinner device-symbol linework when thick strokes form oversized chains.
_WIRING_STROKE_WEIGHT_RATIO_MIN = 2.5


def _painted_alpha(vector: PdfVectorPathObservation) -> float:
    """The most opaque alpha among the components the path actually paints."""

    operator = str(vector.metadata.get("paint_operator") or "").encode("ascii", "replace")
    alphas: list[float] = []
    if operator in _STROKING_PAINT_OPERATORS:
        alphas.append(float(vector.metadata.get("stroke_alpha", 1.0)))
    if operator in _FILLING_PAINT_OPERATORS:
        alphas.append(float(vector.metadata.get("fill_alpha", 1.0)))
    return max(alphas) if alphas else 1.0


def _stroked_gray(vector: PdfVectorPathObservation) -> float | None:
    """Grayscale luminance of a stroked path when available, else None."""

    stroke_gray = vector.metadata.get("stroke_gray")
    if stroke_gray is None:
        return None
    operator = str(vector.metadata.get("paint_operator") or "").encode("ascii", "replace")
    if operator and operator not in _STROKING_PAINT_OPERATORS:
        return None
    return float(stroke_gray)


def _screened_background_vector_ids(
    vectors: Sequence[PdfVectorPathObservation],
) -> set[str]:
    """Paths painted screened (translucent or light-gray halftone) on a foreground page.

    CAD sheets trace the architecture under the electrical work either through
    a low constant alpha or through light-gray halftone strokes while the
    electrical devices stay opaque and dark. Those screened strokes are not
    device glyph strokes, and chaining them into device clusters makes the
    clusters too large to match. A page painted entirely translucent or
    entirely light-gray keeps every path, since nothing sets devices apart.
    """

    alphas = {vector.element_id: _painted_alpha(vector) for vector in vectors}
    opaque_pages = {
        vector.page
        for vector in vectors
        if alphas[vector.element_id] > _SCREENED_BACKGROUND_ALPHA_MAX
    }
    grays = {vector.element_id: _stroked_gray(vector) for vector in vectors}
    dark_stroke_pages = {
        vector.page
        for vector in vectors
        if (gray := grays[vector.element_id]) is not None
        and gray < _SCREENED_BACKGROUND_GRAY_MIN
    }
    screened: set[str] = set()
    for vector in vectors:
        if (
            vector.page in opaque_pages
            and alphas[vector.element_id] <= _SCREENED_BACKGROUND_ALPHA_MAX
        ):
            screened.add(vector.element_id)
            continue
        gray = grays[vector.element_id]
        if (
            vector.page in dark_stroke_pages
            and gray is not None
            and gray >= _SCREENED_BACKGROUND_GRAY_MIN
        ):
            screened.add(vector.element_id)
    return screened


def _glyph_cluster_groups(
    document: PdfElectricalDocument,
    vectors: Sequence[PdfVectorPathObservation],
) -> tuple[tuple[PdfVectorPathObservation, ...], tuple[PdfVectorPathObservation, ...]]:
    """Split the page vectors into opaque and screened glyph-candidate groups.

    Letter strokes inside a drawn SHX text string are text, and the separate
    dashes of a circuit arc are wiring; neither may chain real glyphs into
    oversized clusters or pose as glyph strokes itself. Translucent strokes on
    a sheet that paints its devices opaque are the screened architecture: they
    are kept as their own group so they cluster only among themselves and can
    still be recognized or reported unresolved, instead of being deleted with
    no trace.
    """

    all_text_index = _ShxTextBoxIndex(document.symbols, multi_character_only=False)
    word_text_index = _ShxTextBoxIndex(document.symbols, multi_character_only=True)
    screened_ids = _screened_background_vector_ids(vectors)
    # A path lies wholly inside an axis-aligned text box exactly when its
    # bounding box does. Letter-sized containment is computed once per
    # document: a stroke in any drawn-text box is excluded from the arc
    # search, and a stroke in a word box is text and never a glyph stroke.
    letter_in_any_box: set[str] = set()
    letter_in_word_box: set[str] = set()
    for vector in vectors:
        vbbox = _vector_bbox(vector)
        in_any = False
        in_word = False
        for box, _length in all_text_index.candidates(vector.page, vbbox[0], vbbox[2]):
            if not _points_inside_box_pt(
                ((vbbox[0], vbbox[1]), (vbbox[2], vbbox[3])),
                box,
                tolerance_pt=_SHX_TEXT_BOX_TOLERANCE_PT,
            ):
                continue
            if not _stroke_is_letter_sized(vbbox, box):
                continue
            in_any = True
            break
        if in_any:
            for box, _length in word_text_index.candidates(vector.page, vbbox[0], vbbox[2]):
                if not _points_inside_box_pt(
                    ((vbbox[0], vbbox[1]), (vbbox[2], vbbox[3])),
                    box,
                    tolerance_pt=_SHX_TEXT_BOX_TOLERANCE_PT,
                ):
                    continue
                if not _stroke_is_letter_sized(vbbox, box):
                    continue
                in_word = True
                break
        if in_any:
            letter_in_any_box.add(vector.element_id)
        if in_word:
            letter_in_word_box.add(vector.element_id)

    # Arc dashes are looked for among the opaque linework outside any drawn
    # SHX string: letter strokes, even of one-letter glyph codes, are never
    # dashes, and screened architecture would chain unrelated strokes in.
    arc_ids = _dashed_arc_train_vector_ids(
        [
            vector
            for vector in vectors
            if vector.element_id not in screened_ids
            and vector.element_id not in letter_in_any_box
        ]
    )
    remaining = [
        vector
        for vector in vectors
        if vector.element_id not in arc_ids
        and vector.element_id not in letter_in_word_box
    ]
    opaque = tuple(
        vector for vector in remaining if vector.element_id not in screened_ids
    )
    screened = tuple(
        vector for vector in remaining if vector.element_id in screened_ids
    )
    return opaque, screened


def _glyph_cluster_vectors(
    document: PdfElectricalDocument,
    vectors: Sequence[PdfVectorPathObservation],
) -> tuple[PdfVectorPathObservation, ...]:
    """Vector paths that may take part in device-glyph clustering."""

    opaque, screened = _glyph_cluster_groups(document, vectors)
    return (*opaque, *screened)


def _cluster_opaque_vectors_with_wiring_separation(
    vectors: Sequence[PdfVectorPathObservation],
    *,
    raw_vectors: Sequence[PdfVectorPathObservation] | None = None,
) -> tuple[_VectorCluster, ...]:
    """Cluster foreground vectors while keeping thick wiring chains off thin symbols.

    When a sheet draws circuit homerun arcs at a substantially heavier pen
    weight (>= 2.5x) than its device symbols and those heavier strokes form
    oversized wiring chains (> _GLYPH_PATH_MAX_EXTENT_PT), clustering all pen
    weights together causes wiring arcs to swallow adjacent thin device
    symbols. Partitioning only pages that exhibit such oversized thick-stroke
    wiring chains keeps thin device glyphs intact without splitting
    multi-weight legend symbols that stay compact.
    """

    if not vectors:
        return ()

    vectors_by_page: dict[int, list[PdfVectorPathObservation]] = {}
    for vector in vectors:
        vectors_by_page.setdefault(vector.page, []).append(vector)

    clusters: list[_VectorCluster] = []
    for _page, page_vectors in sorted(vectors_by_page.items()):
        weights_by_id: dict[str, float] = {}
        positive_weights: set[float] = set()
        for vector in page_vectors:
            raw_lw = vector.metadata.get("line_width_pt")
            lw = round(float(raw_lw), 2) if raw_lw is not None else 0.0
            weights_by_id[vector.element_id] = lw
            if lw > 0.0:
                positive_weights.add(lw)

        if len(positive_weights) < 2:
            clusters.extend(_cluster_small_vector_glyphs(page_vectors))
            continue

        min_lw = min(positive_weights)
        heavy_candidates = [
            lw for lw in positive_weights if lw >= min_lw * _WIRING_STROKE_WEIGHT_RATIO_MIN
        ]
        if not heavy_candidates:
            clusters.extend(_cluster_small_vector_glyphs(page_vectors))
            continue

        raw_page_vectors = (
            [v for v in raw_vectors if v.page == _page]
            if raw_vectors is not None
            else page_vectors
        )
        raw_by_lw: dict[float, list[PdfVectorPathObservation]] = {}
        for vector in raw_page_vectors:
            raw_lw = vector.metadata.get("line_width_pt")
            rlw = round(float(raw_lw), 2) if raw_lw is not None else 0.0
            raw_by_lw.setdefault(rlw, []).append(vector)

        wiring_weights: set[float] = set()
        for lw in heavy_candidates:
            lw_vectors = [v for v in page_vectors if weights_by_id[v.element_id] == lw]
            raw_lw_vectors = raw_by_lw.get(lw, lw_vectors)
            if len(raw_lw_vectors) > len(lw_vectors) * 1.25 and len(raw_lw_vectors) >= 12:
                wiring_weights.add(lw)
                continue
            if any(
                (bbox := _vector_bbox(v))[2] - bbox[0] > _GLYPH_PATH_MAX_EXTENT_PT
                or bbox[3] - bbox[1] > _GLYPH_PATH_MAX_EXTENT_PT
                for v in raw_lw_vectors
            ):
                wiring_weights.add(lw)
                continue
            lw_clusters = _cluster_small_vector_glyphs(lw_vectors)
            kept_count = sum(len(cluster.vectors) for cluster in lw_clusters)
            if kept_count < len(lw_vectors):
                wiring_weights.add(lw)

        zero_lw_vectors = [v for v in page_vectors if weights_by_id[v.element_id] == 0.0]
        if zero_lw_vectors and any(
            (bbox := _vector_bbox(v))[2] - bbox[0] > _GLYPH_PATH_MAX_EXTENT_PT
            or bbox[3] - bbox[1] > _GLYPH_PATH_MAX_EXTENT_PT
            for v in zero_lw_vectors
        ):
            wiring_weights.add(0.0)

        if not wiring_weights:
            clusters.extend(_cluster_small_vector_glyphs(page_vectors))
            continue

        wiring_vectors = [
            v for v in page_vectors if weights_by_id[v.element_id] in wiring_weights
        ]
        symbol_vectors = [
            v for v in page_vectors if weights_by_id[v.element_id] not in wiring_weights
        ]
        symbol_clusters = list(_cluster_small_vector_glyphs(symbol_vectors))
        wiring_clusters = list(_cluster_small_vector_glyphs(wiring_vectors))
        clusters.extend(
            _recombine_concentric_multiweight_clusters(
                symbol_clusters,
                wiring_clusters,
            )
        )

    return tuple(clusters)


def _bbox_contains(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
    *,
    tol: float = 0.5,
) -> bool:
    return (
        outer[0] - tol <= inner[0]
        and inner[2] <= outer[2] + tol
        and outer[1] - tol <= inner[1]
        and inner[3] <= outer[3] + tol
    )


def _recombine_concentric_multiweight_clusters(
    symbol_clusters: Sequence[_VectorCluster],
    wiring_clusters: Sequence[_VectorCluster],
) -> tuple[_VectorCluster, ...]:
    """Recombine compact multi-weight glyph layers split by wiring separation.

    Wiring separation prevents oversized thick-stroke homerun chains from
    swallowing adjacent thin symbols. Once oversized wiring chains have been
    discarded by ``_cluster_small_vector_glyphs``, a remaining compact glyph
    cluster from ``wiring_clusters`` that is concentrically contained within
    (or concentrically contains) a compact glyph cluster from
    ``symbol_clusters`` belongs to the same multi-weight symbol (for example,
    thin crosshairs plus a heavier outline and filled core).
    """
    if not symbol_clusters or not wiring_clusters:
        return (*symbol_clusters, *wiring_clusters)

    cell_size = 48.0
    symbol_grid: dict[tuple[int, int], list[int]] = {}
    for s_idx, s_cluster in enumerate(symbol_clusters):
        if not _is_glyph_cluster(s_cluster):
            continue
        gx = int(s_cluster.center_pt[0] // cell_size)
        gy = int(s_cluster.center_pt[1] // cell_size)
        symbol_grid.setdefault((gx, gy), []).append(s_idx)

    if not symbol_grid:
        return (*symbol_clusters, *wiring_clusters)

    merged_into_symbol: dict[int, list[_VectorCluster]] = {}
    consumed_wiring: set[int] = set()

    for w_idx, w_cluster in enumerate(wiring_clusters):
        if not _is_glyph_cluster(w_cluster):
            continue
        w_w = w_cluster.bbox_pt[2] - w_cluster.bbox_pt[0]
        w_h = w_cluster.bbox_pt[3] - w_cluster.bbox_pt[1]
        gx = int(w_cluster.center_pt[0] // cell_size)
        gy = int(w_cluster.center_pt[1] // cell_size)
        best_s_idx: int | None = None
        best_dist = float("inf")
        for nx in (gx - 1, gx, gx + 1):
            for ny in (gy - 1, gy, gy + 1):
                for s_idx in symbol_grid.get((nx, ny), ()):
                    s_cluster = symbol_clusters[s_idx]
                    if len(s_cluster.vectors) > 2 or not _bbox_contains(
                        s_cluster.bbox_pt, w_cluster.bbox_pt
                    ):
                        continue
                    if (
                        w_w > (s_cluster.bbox_pt[2] - s_cluster.bbox_pt[0]) * 0.75
                        or w_h > (s_cluster.bbox_pt[3] - s_cluster.bbox_pt[1]) * 0.75
                    ):
                        continue
                    s_w = s_cluster.bbox_pt[2] - s_cluster.bbox_pt[0]
                    s_h = s_cluster.bbox_pt[3] - s_cluster.bbox_pt[1]
                    max_span = max(s_w, s_h, w_w, w_h, 1.0)
                    dx = abs(w_cluster.center_pt[0] - s_cluster.center_pt[0])
                    dy = abs(w_cluster.center_pt[1] - s_cluster.center_pt[1])
                    if dx > max_span * 0.35 or dy > max_span * 0.35:
                        continue
                    dist = math.hypot(dx, dy)
                    if dist < best_dist:
                        best_dist = dist
                        best_s_idx = s_idx
        if best_s_idx is not None:
            merged_into_symbol.setdefault(best_s_idx, []).append(w_cluster)
            consumed_wiring.add(w_idx)

    result: list[_VectorCluster] = []
    for s_idx, s_cluster in enumerate(symbol_clusters):
        attached = merged_into_symbol.get(s_idx)
        if not attached:
            result.append(s_cluster)
            continue
        combined_vectors = list(s_cluster.vectors)
        for w_cluster in attached:
            combined_vectors.extend(w_cluster.vectors)
        result.append(_make_vector_cluster(tuple(combined_vectors)))
    for w_idx, w_cluster in enumerate(wiring_clusters):
        if w_idx not in consumed_wiring:
            result.append(w_cluster)
    return tuple(result)


def _glyph_clusters(
    document: PdfElectricalDocument,
    vectors: Sequence[PdfVectorPathObservation],
) -> tuple[_VectorCluster, ...]:
    """Glyph clusters over the candidate vectors, screened paths kept apart.

    Screened paths cluster only among themselves, so screened architecture
    still cannot chain into an opaque glyph — but a screened device glyph
    forms its own cluster and keeps its chance to match a legend row or be
    reported unresolved instead of vanishing.
    """

    opaque, screened = _glyph_cluster_groups(document, vectors)
    screened_ids = {vector.element_id for vector in screened}
    raw_opaque = tuple(v for v in vectors if v.element_id not in screened_ids)
    clusters = (
        *_cluster_opaque_vectors_with_wiring_separation(opaque, raw_vectors=raw_opaque),
        *_cluster_small_vector_glyphs(screened),
    )
    return tuple(
        sorted(
            clusters,
            key=lambda cluster: (
                cluster.page,
                cluster.bbox_pt,
                cluster.geometry_key,
            ),
        )
    )


def _cluster_is_collinear_open_strokes(cluster: _VectorCluster) -> bool:
    """Return True when all vertices across open straight strokes lie on a single line."""
    points = [pt for vector in cluster.vectors for pt in vector.points_pt]
    if len(points) < 2:
        return True
    xs = [pt[0] for pt in points]
    ys = [pt[1] for pt in points]
    if (max(xs) - min(xs)) >= (max(ys) - min(ys)):
        p0 = min(points, key=lambda pt: (pt[0], pt[1]))
        p1 = max(points, key=lambda pt: (pt[0], pt[1]))
    else:
        p0 = min(points, key=lambda pt: (pt[1], pt[0]))
        p1 = max(points, key=lambda pt: (pt[1], pt[0]))
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    length = math.hypot(dx, dy)
    if length <= 1e-6:
        return True
    max_perp = max(
        abs((pt[0] - p0[0]) * dy - (pt[1] - p0[1]) * dx) / length
        for pt in points
    )
    return max_perp < 0.5


def _is_glyph_cluster(cluster: _VectorCluster) -> bool:
    if any(
        vector.closed
        or _vector_contains_bezier(vector)
        or _paint_family(vector) != "stroke"
        for vector in cluster.vectors
    ):
        return True
    return len(cluster.vectors) > 1 and not _cluster_is_collinear_open_strokes(cluster)


def _normalize_legend_alias(value: str) -> str:
    cleaned = _NON_ALNUM_DOT_DASH_RE.sub(" ", value.upper())
    return " ".join(cleaned.split())


def _field_modifier_text(value: str) -> tuple[str, str] | None:
    cleaned = " ".join(value.split())
    status_match = _FIELD_STATUS_RE.fullmatch(cleaned)
    if status_match:
        status = status_match.group("status").upper()
        return "status", status
    if _FIELD_HEIGHT_TAG_RE.fullmatch(cleaned):
        return "height", cleaned
    if _FIELD_CIRCUIT_COUNT_RE.fullmatch(cleaned):
        return "circuit_count", cleaned
    return None


def _field_status_for_point(
    *,
    page: int,
    x_pt: float,
    y_pt: float,
    texts: Sequence[PdfTextObservation],
) -> tuple[PdfTextObservation, str, str] | None:
    candidates: list[tuple[float, str, PdfTextObservation]] = []
    for observation in texts:
        if observation.page != page:
            continue
        modifier = _field_modifier_text(observation.text)
        if modifier is None or modifier[0] != "status":
            continue
        distance = _distance_pt(
            x_pt,
            y_pt,
            observation.x_pt,
            observation.y_pt,
        )
        if distance > _FIELD_STATUS_RADIUS_PT:
            continue
        candidates.append((distance, modifier[1], observation))
    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[2].element_id))
    nearest_distance = candidates[0][0]
    nearest = [
        item
        for item in candidates
        if item[0] <= nearest_distance + _FIELD_STATUS_AMBIGUITY_PT
    ]
    if len({item[1] for item in nearest}) != 1:
        return None
    _distance, status, observation = nearest[0]
    return observation, status, _FIELD_STATUS_MEANINGS[status]


def _field_status_for_cluster(
    cluster: _VectorCluster,
    texts: Sequence[PdfTextObservation],
) -> tuple[PdfTextObservation, str, str] | None:
    return _field_status_for_point(
        page=cluster.page,
        x_pt=cluster.center_pt[0],
        y_pt=cluster.center_pt[1],
        texts=texts,
    )


def _annotation_code(
    symbol: PdfSymbolObservation,
) -> tuple[str, str] | None:
    if symbol.source_kind != "annotation:square":
        return None
    raw = " ".join(str(symbol.metadata.get("contents") or "").split())
    normalized = _NON_ALNUM_UPPER_RE.sub(" ", raw.upper()).strip()
    if (
        not raw
        or not normalized
        or len(normalized) > _ANNOTATION_CODE_MAX_CHARS
        or len(normalized.split()) > 3
    ):
        return None
    return raw, normalized


def _annotation_code_legend_match(
    symbol: PdfSymbolObservation,
    entries: Sequence[_LegendEntry],
) -> tuple[_LegendEntry | None, dict[str, Any]] | None:
    code = _annotation_code(symbol)
    if code is None:
        return None
    raw_code, normalized_code = code

    by_type: dict[str, list[_LegendEntry]] = {}
    for entry in entries:
        by_type.setdefault(entry.canonical_type, []).append(entry)

    alias_targets: dict[str, tuple[str, ...]] = {
        "CR": ("access_control_device",),
        "TV": ("catv_outlet",),
        "CATV": ("catv_outlet",),
        "J": ("junction_box_power", "junction_box_data", "junction_box"),
        "JB": ("junction_box_power", "junction_box_data", "junction_box"),
        "D": ("data_outlet",),
        "DATA": ("data_outlet",),
        "OS": ("occupancy_sensor",),
        "VS": ("vacancy_sensor", "occupancy_sensor"),
        "VC": ("vacancy_sensor", "occupancy_sensor"),
        "PC": ("daylight_sensor",),
        "HS": ("horn_strobe",),
        "WAP": ("wap",),
    }
    # A legend that lists a dimmer switch draws its dimmer glyph as a bare
    # "D"; on such a sheet D is never a data-outlet abbreviation.
    if any(
        entry.canonical_type == "switch"
        and "DIMMER" in entry.label.text.upper()
        for entry in entries
    ):
        alias_targets.pop("D", None)
    for canonical_type in alias_targets.get(normalized_code, ()):
        matching = by_type.get(canonical_type, ())
        if matching:
            entry = sorted(
                matching,
                key=lambda item: (
                    -item.confidence,
                    item.label.element_id,
                    item.prototype.geometry_key,
                ),
            )[0]
            return entry, {
                "annotation_code": raw_code,
                "normalized_code": normalized_code,
                "match_kind": "legend-abbreviation",
                "canonical_type": entry.canonical_type,
                "legend_page": entry.label.page,
                "legend_row_label": entry.label.text,
                "classification_candidates": [
                    {
                        "canonical_type": canonical_type,
                        "legend_row_label": candidate.label.text,
                    }
                    for canonical_type in alias_targets[normalized_code]
                    for candidate in by_type.get(canonical_type, ())
                ],
            }

    # Pure numeric annotation contents (such as switch-way subscripts like "3"
    # or rating callouts like "20") must not match incidental numbers embedded
    # in legend descriptions (for example "3 SONES MAX" or "20 AMP").
    if not any(ch.isalpha() for ch in normalized_code):
        return None

    verbatim: list[_LegendEntry] = []
    code_pattern = re.compile(
        rf"(?<![A-Z0-9]){re.escape(normalized_code)}(?![A-Z0-9])"
    )
    for entry in entries:
        normalized_label = _NON_ALNUM_UPPER_RE.sub(" ", entry.label.text.upper()).strip()
        if code_pattern.search(normalized_label):
            verbatim.append(entry)

    classifications = {
        (entry.entity_kind, entry.canonical_type)
        for entry in verbatim
    }
    if len(classifications) == 1:
        entry = sorted(
            verbatim,
            key=lambda item: (
                -item.confidence,
                item.label.element_id,
                item.prototype.geometry_key,
            ),
        )[0]
        return entry, {
            "annotation_code": raw_code,
            "normalized_code": normalized_code,
            "match_kind": "legend-verbatim-code",
            "canonical_type": entry.canonical_type,
            "legend_page": entry.label.page,
            "legend_row_label": entry.label.text,
            "classification_candidates": [
                {
                    "canonical_type": candidate.canonical_type,
                    "legend_row_label": candidate.label.text,
                }
                for candidate in sorted(
                    verbatim,
                    key=lambda item: (
                        item.canonical_type,
                        item.label.element_id,
                    ),
                )
            ],
        }

    return None, {
        "annotation_code": raw_code,
        "normalized_code": normalized_code,
        "match_kind": None,
        "canonical_type": None,
        "classification_candidates": [
            {
                "canonical_type": candidate.canonical_type,
                "legend_row_label": candidate.label.text,
            }
            for candidate in sorted(
                verbatim,
                key=lambda item: (
                    item.canonical_type,
                    item.label.element_id,
                ),
            )
        ],
        "reason": (
            "annotation code does not uniquely match a classified legend row"
        ),
    }


def _legend_heading_words(
    observation: PdfTextObservation,
) -> tuple[str, ...]:
    return tuple(_normalize_legend_alias(observation.text).split())


def _heading_has_rejected_legend_context(
    observation: PdfTextObservation,
) -> bool:
    normalized = _normalize_legend_alias(observation.text)
    return bool(set(normalized.split()) & _LEGEND_REJECTED_HEADING_WORDS)


def _is_legend_heading(observation: PdfTextObservation) -> bool:
    text = " ".join(observation.text.split())
    if _LEGEND_REFERENCE_PREFIX_RE.search(text):
        return False
    words = _legend_heading_words(observation)
    if not words or len(words) > _LEGEND_SECTION_HEADING_MAX_WORDS:
        return False
    if _heading_has_rejected_legend_context(observation):
        return False
    return words[-1] in _LEGEND_TITLE_WORDS


def _is_short_legend_label(observation: PdfTextObservation) -> bool:
    text = " ".join(observation.text.split())
    if _field_modifier_text(text) is not None:
        return False
    if not text or len(text) > _LEGEND_MAX_LABEL_CHARS:
        return False
    if len(text.split()) > _LEGEND_MAX_LABEL_WORDS:
        return False
    if not _HAS_ALPHA_RE.search(text):
        return False
    if observation.font_size_pt is not None and observation.font_size_pt > 18.0:
        return False
    if _is_legend_heading(observation):
        return False
    if _LEGEND_REFERENCE_PREFIX_RE.search(text) or _LEGEND_INLINE_REFERENCE_RE.search(text):
        return False
    if _LEGEND_SHEET_ID_RE.fullmatch(text.strip()):
        return False
    return True


def _looks_like_section_heading(observation: PdfTextObservation) -> bool:
    text = " ".join(observation.text.split())
    if _field_modifier_text(text) is not None:
        return False
    if not text or len(text) > _LEGEND_SECTION_HEADING_MAX_CHARS:
        return False
    if _LEGEND_REFERENCE_PREFIX_RE.search(text):
        return False
    if _LEGEND_SHEET_ID_RE.fullmatch(text.strip()):
        return False
    words = _legend_heading_words(observation)
    if not words or len(words) > _LEGEND_SECTION_HEADING_MAX_WORDS:
        return False
    return bool(_HAS_ALPHA_RE.search(text))


def _legend_group_bounds(
    rows: Sequence[_LegendRow],
) -> tuple[float, float, float, float]:
    return (
        min(min(row.cluster.bbox_pt[0], row.label.x_pt) for row in rows),
        min(min(row.cluster.bbox_pt[1], row.label.y_pt) for row in rows),
        max(max(row.cluster.bbox_pt[2], row.label.x_pt) for row in rows),
        max(max(row.cluster.bbox_pt[3], row.label.y_pt) for row in rows),
    )


def _heading_distance_to_group(
    heading: PdfTextObservation,
    rows: Sequence[_LegendRow],
    vectors: Sequence[PdfVectorPathObservation],
    *,
    allow_beside: bool,
    endpoints: _VectorEndpointGrid | None = None,
) -> float | None:
    min_x, min_y, max_x, max_y = _legend_group_bounds(rows)
    above = heading.y_pt >= max_y + _LEGEND_ROW_VERTICAL_TOLERANCE_PT
    beside = (
        allow_beside
        and min_y - _LEGEND_ROW_VERTICAL_TOLERANCE_PT
        <= heading.y_pt
        <= max_y + _LEGEND_ROW_VERTICAL_TOLERANCE_PT
        and (heading.x_pt <= min_x or heading.x_pt >= max_x)
    )
    if not above and not beside:
        return None

    dx = max(min_x - heading.x_pt, heading.x_pt - max_x, 0.0)
    dy = max(min_y - heading.y_pt, heading.y_pt - max_y, 0.0)
    distance = math.hypot(dx, dy)
    # The leader check can only rescue a heading farther than the ordinary
    # title radius. Nearby headings and headings outside the allowed above/
    # beside positions never need to inspect vectors.
    if distance > _LEGEND_TITLE_REGION_RADIUS_PT and not _leader_connects_heading_to_rows(
        heading, rows, vectors, endpoints=endpoints
    ):
        return None
    return distance


def _nearest_section_heading(
    rows: Sequence[_LegendRow],
    texts: Sequence[PdfTextObservation],
    vectors: Sequence[PdfVectorPathObservation],
    *,
    allow_beside: bool,
    require_legend_title: bool = False,
    endpoints: _VectorEndpointGrid | None = None,
) -> PdfTextObservation | None:
    if not rows:
        return None
    page = rows[0].cluster.page
    # Every line of a wrapped row label is label text, never the group's heading.
    row_label_ids = {
        element_id
        for row in rows
        for element_id in (row.label_source_element_ids or (row.label.element_id,))
    }
    candidates: list[tuple[float, float, str, PdfTextObservation]] = []
    for observation in texts:
        if observation.page != page or observation.element_id in row_label_ids:
            continue
        if not _looks_like_section_heading(observation):
            continue
        distance = _heading_distance_to_group(
            observation,
            rows,
            vectors,
            allow_beside=allow_beside,
            endpoints=endpoints,
        )
        if distance is None:
            continue
        candidates.append(
            (
                distance,
                -(observation.font_size_pt or 0.0),
                observation.element_id,
                observation,
            )
        )
    if not candidates:
        return None
    nearest = min(candidates, key=lambda item: item[:3])
    if require_legend_title:
        # A legend title farther away cannot rescue a group that belongs to a
        # rejected section: when every row of the group sits under a rejected
        # heading in its own column (a keynote column, a notes column beside
        # the legend), the group is that section and is rejected, so its rows
        # never take the legend's identity and its field tags stay tags.
        # Rows above such a heading head their own legend section, so a
        # legend column that merely continues below into abbreviations or
        # notes survives here; its rejected rows are dropped by the section
        # step once a frame joins the column.
        # Ordinary subheadings inside a legend (LUMINAIRES, CONTROLS) only
        # head sections of the legend itself, so look past them for the title.
        titled = [
            candidate
            for candidate in candidates
            if _is_legend_heading(candidate[3])
        ]
        if not titled:
            return None
        best_titled = min(titled, key=lambda item: item[:3])[3]
        # A rejected heading (e.g. GENERAL NOTES) stacked *above* an explicit
        # legend heading belongs to an earlier section; only a rejected heading
        # at or below the legend heading can claim the rows underneath it.
        rejected = [
            candidate[3]
            for candidate in candidates
            if _heading_has_rejected_legend_context(candidate[3])
            and candidate[3].y_pt <= best_titled.y_pt
        ]
        if rejected and not any(
            not any(
                heading.y_pt > row.label.y_pt
                and row.cluster.bbox_pt[0] - 40.0 <= heading.x_pt <= row.label.x_pt + 40.0
                for heading in rejected
            )
            for row in rows
        ):
            return None
        return best_titled
    return nearest[3]


def _has_rejected_column_heading_above(
    rows: Sequence[_LegendRow],
    texts: Sequence[PdfTextObservation],
    vectors: Sequence[PdfVectorPathObservation],
    *,
    endpoints: _VectorEndpointGrid | None = None,
) -> bool:
    """Return True when a rejected section heading (e.g. PLAN NOTES, KEYNOTES)
    sits directly above a headingless dense group in the same column, even if
    tightly spaced above the top row or separated by intermediate note lines."""
    if not rows:
        return False
    page = rows[0].cluster.page
    min_x, _min_y, max_x, max_y = _legend_group_bounds(rows)
    row_label_ids = {
        element_id
        for row in rows
        for element_id in (row.label_source_element_ids or (row.label.element_id,))
    }
    for observation in texts:
        if observation.page != page or observation.element_id in row_label_ids:
            continue
        if not _looks_like_section_heading(observation):
            continue
        if not _heading_has_rejected_legend_context(observation):
            continue
        dy = observation.y_pt - max_y
        if dy <= 2.0 or dy > _LEGEND_TITLE_REGION_RADIUS_PT:
            continue
        if not (min_x - 40.0 <= observation.x_pt <= max_x + 40.0):
            continue
        return True
    return False


def _dense_legend_group_is_valid(
    rows: Sequence[_LegendRow],
    texts: Sequence[PdfTextObservation],
) -> bool:
    if len(rows) < _LEGEND_TABLE_MIN_ROWS:
        return False
    if not all(
        _is_glyph_cluster(row.cluster)
        and _is_short_legend_label(
            row.label_lines[0] if row.label_lines else row.label
        )
        for row in rows
    ):
        return False

    page = rows[0].cluster.page
    label_xs = [row.label.x_pt for row in rows]
    min_y = min(min(row.cluster.center_pt[1], row.label.y_pt) for row in rows)
    max_y = max(max(row.cluster.center_pt[1], row.label.y_pt) for row in rows)
    nearby_text = [
        observation
        for observation in texts
        if observation.page == page
        and min_y - _LEGEND_ROW_VERTICAL_TOLERANCE_PT
        <= observation.y_pt
        <= max_y + _LEGEND_ROW_VERTICAL_TOLERANCE_PT
        and min(label_xs) - _LEGEND_TABLE_LABEL_COLUMN_TOLERANCE_PT
        <= observation.x_pt
        <= max(label_xs) + _LEGEND_LABEL_HORIZONTAL_DISTANCE_PT
    ]
    if not nearby_text:
        return False

    numeric_rows = sum(
        not _HAS_ALPHA_RE.search(" ".join(observation.text.split()))
        for observation in nearby_text
    )
    if numeric_rows * 2 >= len(nearby_text):
        return False

    paired_label_ids = {
        element_id
        for row in rows
        for element_id in (row.label_source_element_ids or (row.label.element_id,))
    }
    if len(paired_label_ids) * 2 <= len(nearby_text):
        return False
    return True


def _heading_is_explicitly_referenced_from_other_page(
    heading: PdfTextObservation,
    texts: Sequence[PdfTextObservation],
) -> bool:
    words = _legend_heading_words(heading)
    if not words or words[-1] != "LEGEND":
        return False

    aliases = {_normalize_legend_alias(heading.text)}
    for observation in texts:
        if observation.page != heading.page:
            continue
        normalized = _normalize_legend_alias(observation.text)
        sheet_match = _ELEC_SHEET_ALIAS_RE.fullmatch(normalized)
        if sheet_match:
            aliases.add(sheet_match.group(1).upper())

    alias_patterns = [
        re.compile(rf"(?<![A-Z0-9]){re.escape(alias)}(?![A-Z0-9])")
        for alias in aliases
        if alias
    ]
    if not alias_patterns:
        return False
    for observation in texts:
        if observation.page == heading.page:
            continue
        if not _LEGEND_REFERENCE_CUE_RE.search(observation.text):
            continue
        normalized = _normalize_legend_alias(observation.text)
        if any(pattern.search(normalized) for pattern in alias_patterns):
            return True
    return False


_LEGEND_CONTINUATION_X_TOLERANCE_PT = 1.5
_LEGEND_CONTINUATION_MAX_PITCH_RATIO = 1.5
_LEGEND_CONTINUATION_FONT_RATIO = 1.2
# A baseline sits below the visual middle of a capital line by about a third of
# the rendered size; glyphs are drawn centred on that middle, not the baseline.
_TEXT_VISUAL_CENTER_RATIO = 0.35


def _is_continuation_pair(
    upper: PdfTextObservation,
    lower: PdfTextObservation,
) -> bool:
    """Whether ``lower`` can be the next wrapped line of the label ``upper``."""

    if upper.page != lower.page:
        return False
    if not upper.font_size_pt or not lower.font_size_pt:
        return False
    if upper.font_size_pt <= 0.0 or lower.font_size_pt <= 0.0:
        return False
    ratio = max(upper.font_size_pt, lower.font_size_pt) / min(
        upper.font_size_pt,
        lower.font_size_pt,
    )
    if ratio > _LEGEND_CONTINUATION_FONT_RATIO:
        return False
    if abs(upper.x_pt - lower.x_pt) > _LEGEND_CONTINUATION_X_TOLERANCE_PT:
        return False
    pitch = upper.y_pt - lower.y_pt
    return (
        0.0
        < pitch
        <= _LEGEND_CONTINUATION_MAX_PITCH_RATIO * upper.font_size_pt
    )


def _legend_label_blocks(
    labels: Sequence[PdfTextObservation],
    clusters: Sequence[_VectorCluster],
) -> tuple[tuple[PdfTextObservation, ...], ...]:
    """Group the wrapped lines of legend labels into one block per legend row.

    CAD legends wrap long labels onto several lines that share the label's
    left edge and sit one line pitch apart. The row's glyph is drawn beside
    one of those lines, not necessarily the first, so pairing each line with
    its nearest glyph splits one label into pieces and gives the glyph the
    wrong words. Lines are first chained by column and pitch; a chain beside
    several glyphs is then split midway between neighbouring glyphs, so each
    glyph's block spans the wrapped lines around its own line. A chain beside
    one glyph is that row's whole label. A chain with no glyph beside it
    stays as single lines.
    """

    ordered = sorted(
        labels,
        key=lambda item: (item.page, item.x_pt, -item.y_pt, item.element_id),
    )
    keys = [(item.page, item.x_pt) for item in ordered]
    predecessor: dict[str, PdfTextObservation] = {}
    for lower in ordered:
        low = bisect.bisect_left(
            keys,
            (lower.page, lower.x_pt - _LEGEND_CONTINUATION_X_TOLERANCE_PT),
        )
        high = bisect.bisect_right(
            keys,
            (lower.page, lower.x_pt + _LEGEND_CONTINUATION_X_TOLERANCE_PT),
        )
        above = [
            upper
            for upper in ordered[low:high]
            if upper.element_id != lower.element_id
            and _is_continuation_pair(upper, lower)
        ]
        if above:
            predecessor[lower.element_id] = min(
                above,
                key=lambda item: (item.y_pt - lower.y_pt, item.element_id),
            )
    successor: dict[str, PdfTextObservation] = {}
    for lower in ordered:
        upper = predecessor.get(lower.element_id)
        if upper is None:
            continue
        current = successor.get(upper.element_id)
        if current is None or (
            upper.y_pt - lower.y_pt,
            lower.element_id,
        ) < (upper.y_pt - current.y_pt, current.element_id):
            successor[upper.element_id] = lower
    heads = [
        label
        for label in ordered
        if label.element_id not in predecessor
        or successor.get(predecessor[label.element_id].element_id) is not label
    ]

    blocks: list[tuple[PdfTextObservation, ...]] = []
    for head in heads:
        chain = [head]
        while chain[-1].element_id in successor:
            chain.append(successor[chain[-1].element_id])
        if len(chain) == 1:
            blocks.append((head,))
            continue
        top = chain[0]
        bottom = chain[-1]

        def visual_center(line: PdfTextObservation) -> float:
            return line.y_pt + _TEXT_VISUAL_CENTER_RATIO * float(line.font_size_pt or 0.0)

        anchors: set[int] = set()
        for cluster in clusters:
            if cluster.page != top.page:
                continue
            gap = top.x_pt - cluster.bbox_pt[2]
            if not 0.0 <= gap <= _LEGEND_LABEL_HORIZONTAL_DISTANCE_PT:
                continue
            center_y = cluster.center_pt[1]
            if not (
                bottom.y_pt - _LEGEND_ROW_VERTICAL_TOLERANCE_PT
                <= center_y
                <= top.y_pt + _LEGEND_ROW_VERTICAL_TOLERANCE_PT
            ):
                continue
            anchors.add(
                min(
                    range(len(chain)),
                    key=lambda index: (
                        abs(visual_center(chain[index]) - center_y),
                        index,
                    ),
                )
            )
        if not anchors:
            blocks.extend((line,) for line in chain)
            continue
        # Between two neighbouring glyph lines the rows part at the widest
        # line gap: a row gap is drawn at least as wide as the pitch inside a
        # wrapped label, and a glyph need not sit beside its label's middle
        # line. Equal gaps part nearest the midpoint, then at the upper gap.
        # Every block keeps the line its own glyph sits beside; one glyph owns
        # the whole chain.
        starts = sorted(anchors)
        bounds = [0]
        for first, second in zip(starts, starts[1:]):
            middle = (first + second) / 2.0
            bounds.append(
                min(
                    range(first + 1, second + 1),
                    key=lambda index: (
                        -round(chain[index - 1].y_pt - chain[index].y_pt, 3),
                        abs(index - 0.5 - middle),
                        index,
                    ),
                )
            )
        bounds.append(len(chain))
        for index, start in enumerate(bounds[:-1]):
            stop = bounds[index + 1]
            if start < stop:
                blocks.append(tuple(chain[start:stop]))
    return tuple(
        sorted(
            blocks,
            key=lambda block: (block[0].page, -block[0].y_pt, block[0].x_pt, block[0].element_id),
        )
    )



_INLINE_LEGEND_JOINERS = frozenset({"-", "/", "\u2013", "\u2014"})
_INLINE_LEGEND_Y_TOLERANCE_PT = 1.5


def _merge_inline_legend_fragments(
    texts: Sequence[PdfTextObservation],
) -> tuple[tuple[PdfTextObservation, ...], dict[str, tuple[str, ...]]]:
    """Rejoin same-baseline legend fragments split around a standalone hyphen or slash.

    CAD PDF exporters frequently emit a single legend description such as
    ``3-WAY WALL SWITCH`` or ``FLUSH-MOUNTED PANEL`` as three
    adjacent text callbacks (``3``, ``-``, ``WAY WALL SWITCH``) on the
    same baseline. Rejoining only adjacent triples anchored by an explicit
    inline joiner (``-``, ``/``, en/em-dash) recovers the full label without
    merging across separate legend columns.
    """
    by_page: dict[int, list[PdfTextObservation]] = {}
    for item in texts:
        by_page.setdefault(item.page, []).append(item)

    merged_all: list[PdfTextObservation] = []
    source_ids_map: dict[str, tuple[str, ...]] = {}

    for page in sorted(by_page):
        items = sorted(
            by_page[page],
            key=lambda obs: (-round(obs.y_pt, 1), obs.x_pt, obs.element_id),
        )
        # Group into same-baseline bands
        bands: list[list[PdfTextObservation]] = []
        for obs in items:
            if bands and abs(bands[-1][0].y_pt - obs.y_pt) <= _INLINE_LEGEND_Y_TOLERANCE_PT:
                bands[-1].append(obs)
            else:
                bands.append([obs])

        for band in bands:
            band.sort(key=lambda obs: (obs.x_pt, obs.element_id))
            i = 0
            while i < len(band):
                cur = band[i]
                cur_ids = [cur.element_id]
                cur_text = cur.text
                cur_x = cur.x_pt
                cur_font = float(cur.font_size_pt or 9.0)
                while i + 2 < len(band):
                    mid = band[i + 1]
                    nxt = band[i + 2]
                    joiner = mid.text.strip()
                    if joiner not in _INLINE_LEGEND_JOINERS:
                        break
                    if not cur_text.strip() or not nxt.text.strip():
                        break
                    mid_font = float(mid.font_size_pt or cur_font)
                    nxt_font = float(nxt.font_size_pt or cur_font)
                    if abs(mid_font - cur_font) > 2.0 or abs(nxt_font - cur_font) > 2.0:
                        break
                    est_right = cur_x + len(cur_text) * cur_font * 0.85
                    if not (cur_x < mid.x_pt <= est_right + cur_font * 1.5):
                        break
                    if not (mid.x_pt < nxt.x_pt <= mid.x_pt + cur_font * 2.5):
                        break
                    cur_text = f"{cur_text.rstrip()}{joiner}{nxt.text.lstrip()}"
                    cur_ids.extend((mid.element_id, nxt.element_id))
                    i += 2
                if len(cur_ids) > 1:
                    merged_obs = replace(cur, text=cur_text)
                    merged_all.append(merged_obs)
                    source_ids_map[cur.element_id] = tuple(cur_ids)
                else:
                    merged_all.append(cur)
                i += 1

    return tuple(merged_all), source_ids_map


def _legend_row_candidates(
    clusters: Sequence[_VectorCluster],
    texts: Sequence[PdfTextObservation],
    rules: Sequence[SymbolRule],
    *,
    ambiguity_margin: float,
) -> tuple[_LegendRow, ...]:
    possible: list[
        tuple[
            float,
            float,
            str,
            str,
            _VectorCluster,
            PdfTextObservation,
            tuple[str, str, float] | None,
            tuple[Mapping[str, Any], ...],
            tuple[PdfTextObservation, ...],
        ]
    ] = []
    merged_texts, fragment_source_ids = _merge_inline_legend_fragments(texts)
    clusters_by_page: dict[int, list[_VectorCluster]] = {}
    for cluster in clusters:
        clusters_by_page.setdefault(cluster.page, []).append(cluster)

    def _is_interior_glyph_code(obs: PdfTextObservation) -> bool:
        token = "".join(obs.text.split()).upper()
        if not _INTERIOR_GLYPH_CODE_RE.fullmatch(token):
            return False
        for cluster in clusters_by_page.get(obs.page, ()):
            x0, y0, x1, y1 = cluster.bbox_pt
            if x0 - 1.5 <= obs.x_pt <= x1 + 1.5 and y0 - 1.5 <= obs.y_pt <= y1 + 1.5:
                return True
        return False

    blocks = _legend_label_blocks(
        [
            label
            for label in merged_texts
            if _is_short_legend_label(label) and not _is_interior_glyph_code(label)
        ],
        clusters,
    )
    for block in blocks:
        first = block[0]
        # A wrapped label is classified and reported as its whole text; the
        # row keeps the first line's position.
        label = (
            first
            if len(block) == 1
            else replace(first, text=" ".join(line.text for line in block))
        )
        classification, ranked = _classify_semantic_text(
            label.text,
            rules,
            ambiguity_margin=ambiguity_margin,
        )
        if len(block) > 1 and classification is not None:
            # Wrapped label lines are fragments that classify to nothing on
            # their own. When a line classifies by itself to a different type
            # than the merged text, the chain joined separate rows (a row
            # whose sample is an open stroke or an oversized glyph has no
            # anchor of its own and its label leaks onto the row below); the
            # merged words then invent a type neither row has. Keep the row
            # ambiguous and let it fail closed as unresolved legend evidence.
            open_parens = 0
            prev_text = ""
            for line_idx, line in enumerate(block):
                in_parenthetical = open_parens > 0
                is_ref_continuation = (
                    line_idx > 0
                    and bool(
                        re.search(
                            r"\b(?:REFER\s+TO|SEE)\b[^.!?]*$",
                            prev_text,
                            re.IGNORECASE,
                        )
                    )
                )
                dangling_clause_re = (
                    r"\b(?:WITH|AND|OR|OF|FOR|TO|PER)\s*(?:\(\d+\)\s*)?"
                    r"(?:(?:DUPLEX|GFCI|GFI|QUAD|QUADRUPLEX|SINGLE|DOUBLE|"
                    r"SEPARATELY|INDEPENDENTLY|DEDICATED|CONTROLLED|"
                    r"WEATHERPROOF|SWITCHED|EMERGENCY|ISOLATED)\s*)?$"
                )
                is_clause_continuation = (
                    line_idx > 0
                    and bool(
                        re.search(
                            dangling_clause_re,
                            prev_text.strip(),
                            re.IGNORECASE,
                        )
                    )
                )
                is_incomplete_clause_lead = (
                    line_idx + 1 < len(block)
                    and bool(
                        re.search(
                            dangling_clause_re,
                            line.text.strip(),
                            re.IGNORECASE,
                        )
                    )
                )
                open_parens = max(
                    0,
                    open_parens + line.text.count("(") - line.text.count(")"),
                )
                prev_text = line.text
                if (
                    in_parenthetical
                    or is_ref_continuation
                    or is_clause_continuation
                    or is_incomplete_clause_lead
                ):
                    continue
                line_classification, _line_ranked = _classify_semantic_text(
                    line.text,
                    rules,
                    ambiguity_margin=ambiguity_margin,
                )
                if line_classification is not None and (
                    line_classification[0],
                    line_classification[1],
                ) != (classification[0], classification[1]):
                    classification = None
                    break
        for cluster in clusters:
            if cluster.page != label.page:
                continue
            vertical_delta = min(
                abs(line.y_pt - cluster.center_pt[1])
                for line in block
            )
            if vertical_delta > _LEGEND_ROW_VERTICAL_TOLERANCE_PT:
                continue
            horizontal_gap = label.x_pt - cluster.bbox_pt[2]
            if not 0.0 <= horizontal_gap <= _LEGEND_LABEL_HORIZONTAL_DISTANCE_PT:
                continue
            row_classification = classification
            row_ranked = tuple(ranked)
            if (classification is not None and classification[:2] == ("device", "luminaire")
                    and _TROFFER_RE.search(label.text)
                    and not _nested_rectangle_sample(cluster)):
                # A clipped/dashed sample can leave only two unrelated strokes.
                # Do not promote that fragment into a fixture prototype merely
                # because the adjacent label names a troffer.
                row_classification = None
                row_ranked = tuple({**candidate, "geometry_refusal": "troffer_border_topology_unsupported"}
                                   for candidate in ranked)
            possible.append(
                (
                    vertical_delta,
                    horizontal_gap,
                    label.element_id,
                    cluster.geometry_key,
                    cluster,
                    label,
                    row_classification,
                    row_ranked,
                    block,
                )
            )

    possible.sort(key=lambda item: item[:4])
    used_labels: set[str] = set()
    used_clusters: set[tuple[int, str]] = set()
    rows: list[_LegendRow] = []
    for (
        _vertical_delta,
        horizontal_gap,
        _label_id,
        _geometry_key,
        cluster,
        label,
        classification,
        ranked,
        block,
    ) in possible:
        cluster_key = (cluster.page, cluster.geometry_key)
        if label.element_id in used_labels or cluster_key in used_clusters:
            continue
        used_labels.add(label.element_id)
        used_clusters.add(cluster_key)
        rows.append(
            _LegendRow(
                cluster=cluster,
                label=label,
                classification=classification,
                classification_candidates=ranked,
                orientation=1,
                horizontal_gap_pt=horizontal_gap,
                label_source_element_ids=(
                    expanded_ids
                    if len(
                        expanded_ids := tuple(
                            source_id
                            for line in block
                            for source_id in fragment_source_ids.get(
                                line.element_id, (line.element_id,)
                            )
                        )
                    ) > 1
                    else ()
                ),
                label_lines=block if len(block) > 1 else (),
            )
        )
    return tuple(
        sorted(
            rows,
            key=lambda row: (
                row.cluster.page,
                -row.cluster.center_pt[1],
                row.cluster.center_pt[0],
                row.label.element_id,
            ),
        )
    )


def _aligned_legend_row_groups(
    rows: Sequence[_LegendRow],
    *,
    require_adjacent_rows: bool,
) -> tuple[tuple[_LegendRow, ...], ...]:
    rows = tuple(rows)
    if not rows:
        return ()
    parent = list(range(len(rows)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first_index: int, second_index: int) -> None:
        first_root = find(first_index)
        second_root = find(second_index)
        if first_root == second_root:
            return
        if first_root < second_root:
            parent[second_root] = first_root
        else:
            parent[first_root] = second_root

    for first_index, first in enumerate(rows):
        for second_index in range(first_index + 1, len(rows)):
            second = rows[second_index]
            if first.cluster.page != second.cluster.page:
                continue
            if first.orientation != second.orientation:
                continue
            if (
                abs(first.cluster.center_pt[0] - second.cluster.center_pt[0])
                > _LEGEND_TABLE_COLUMN_TOLERANCE_PT
            ):
                continue
            if (
                abs(first.label.x_pt - second.label.x_pt)
                > _LEGEND_TABLE_LABEL_COLUMN_TOLERANCE_PT
            ):
                continue
            if require_adjacent_rows and (
                abs(first.cluster.center_pt[1] - second.cluster.center_pt[1])
                > _LEGEND_TABLE_ROW_GAP_PT
            ):
                continue
            union(first_index, second_index)

    grouped: dict[int, list[_LegendRow]] = {}
    for index, row in enumerate(rows):
        grouped.setdefault(find(index), []).append(row)
    return tuple(
        tuple(
            sorted(
                group,
                key=lambda row: (
                    -row.cluster.center_pt[1],
                    row.cluster.center_pt[0],
                    row.label.element_id,
                ),
            )
        )
        for _root, group in sorted(grouped.items())
    )


def _legend_group_density(rows: Sequence[_LegendRow]) -> float:
    ys = [row.cluster.center_pt[1] for row in rows]
    span = max(ys) - min(ys) if len(ys) > 1 else 1.0
    return len(rows) / max(span, 1.0)


class _VectorEndpointGrid:
    """Uniform grid over the open-vector endpoints of one vectors tuple, one cell
    per leader-endpoint search radius (issue #218: page import time grew
    superlinearly on dense vector pages).

    ``_leader_connects_heading_to_rows`` used to rescan every vector for every
    (heading candidate, legend group) pair -- O(headings x groups x vectors),
    which dominated dense pages. The grid answers "which vectors have an endpoint
    near this point" from a 3x3 cell neighbourhood instead. Candidates come back
    in the vectors tuple's own order and callers re-check the exact endpoint
    distance, so the first connecting vector -- and therefore every downstream
    decision -- is identical to the full scan.
    """

    CELL_PT = _LEGEND_LEADER_ENDPOINT_RADIUS_PT

    def __init__(self, vectors: Sequence[PdfVectorPathObservation]) -> None:
        self._open: dict[int, list[tuple[tuple[float, float], tuple[float, float]]]] = {}
        self._grid: dict[int, dict[tuple[int, int], list[int]]] = {}
        for vector in vectors:
            if vector.closed or len(vector.points_pt) < 2:
                continue
            page = vector.page
            endpoints = (vector.points_pt[0], vector.points_pt[-1])
            page_endpoints = self._open.setdefault(page, [])
            page_endpoints.append(endpoints)
            page_grid = self._grid.setdefault(page, {})
            for x, y in endpoints:
                page_grid.setdefault(
                    (math.floor(x / self.CELL_PT), math.floor(y / self.CELL_PT)),
                    [],
                ).append(len(page_endpoints) - 1)

    def candidates(
        self,
        page: int,
        x: float,
        y: float,
    ) -> tuple[tuple[tuple[float, float], tuple[float, float]], ...]:
        """Open-vector endpoint pairs in the nearby cells, in vectors order.

        The caller checks the exact radius after this conservative lookup.
        """
        page_grid = self._grid.get(page)
        if not page_grid:
            return ()
        cell_x = math.floor(x / self.CELL_PT)
        cell_y = math.floor(y / self.CELL_PT)
        slots: set[int] = set()
        for neighbour_x in (cell_x - 1, cell_x, cell_x + 1):
            for neighbour_y in (cell_y - 1, cell_y, cell_y + 1):
                slots.update(page_grid.get((neighbour_x, neighbour_y), ()))
        page_endpoints = self._open[page]
        return tuple(page_endpoints[slot] for slot in sorted(slots))


class _AnchorPointGrid:
    """Uniform grid over fixed anchor points for one radius-bounded
    min-distance query (issue #218).

    ``min()`` over the grid's 3x3 cell neighbourhood equals ``min()`` over all
    anchors whenever that minimum is within the radius -- the only comparison
    the leader check makes -- because every anchor within the radius lies
    inside the neighbourhood. With no anchors at all the minimum is infinity.
    """

    def __init__(
        self,
        points: Sequence[tuple[float, float]],
        cell_pt: float,
    ) -> None:
        self._cell_pt = cell_pt
        self._grid: dict[tuple[int, int], list[tuple[float, float]]] = {}
        for x, y in points:
            self._grid.setdefault(
                (math.floor(x / cell_pt), math.floor(y / cell_pt)),
                [],
            ).append((x, y))

    def min_distance(self, x: float, y: float) -> float:
        cell_x = math.floor(x / self._cell_pt)
        cell_y = math.floor(y / self._cell_pt)
        best = math.inf
        for neighbour_x in (cell_x - 1, cell_x, cell_x + 1):
            for neighbour_y in (cell_y - 1, cell_y, cell_y + 1):
                for point_x, point_y in self._grid.get((neighbour_x, neighbour_y), ()):
                    distance = _distance_pt(x, y, point_x, point_y)
                    if distance < best:
                        best = distance
        return best


def _leader_connects_heading_to_rows(
    heading: PdfTextObservation,
    rows: Sequence[_LegendRow],
    vectors: Sequence[PdfVectorPathObservation],
    *,
    endpoints: _VectorEndpointGrid | None = None,
) -> bool:
    radius = _LEGEND_LEADER_ENDPOINT_RADIUS_PT
    row_anchors: _AnchorPointGrid | None = None

    def distance_to_rows(point: tuple[float, float]) -> float:
        nonlocal row_anchors
        if row_anchors is None:
            row_anchors = _AnchorPointGrid(
                [
                    anchor
                    for row in rows
                    for anchor in (
                        (row.label.x_pt, row.label.y_pt),
                        (row.cluster.center_pt[0], row.cluster.center_pt[1]),
                    )
                ],
                radius,
            )
        return row_anchors.min_distance(point[0], point[1])

    if endpoints is None:
        candidates = [
            (vector.points_pt[0], vector.points_pt[-1])
            for vector in vectors
            if vector.page == heading.page
            and not vector.closed
            and len(vector.points_pt) >= 2
        ]
    else:
        candidates = endpoints.candidates(heading.page, heading.x_pt, heading.y_pt)
    for first_pt, last_pt in candidates:
        for heading_end, legend_end in ((first_pt, last_pt), (last_pt, first_pt)):
            if (
                _distance_pt(heading.x_pt, heading.y_pt, heading_end[0], heading_end[1])
                <= radius
                and distance_to_rows(legend_end) <= radius
            ):
                return True
    return False



def _rule_segments(
    vectors: Sequence[PdfVectorPathObservation],
    *,
    page: int,
) -> tuple[
    tuple[tuple[float, float, float], ...],
    tuple[tuple[float, float, float], ...],
]:
    horizontal: list[tuple[float, float, float]] = []
    vertical: list[tuple[float, float, float]] = []
    for vector in vectors:
        if vector.page != page:
            continue
        points = list(vector.points_pt)
        pairs = list(zip(points, points[1:]))
        if vector.closed:
            pairs.append((points[-1], points[0]))
        for first, second in pairs:
            dx = second[0] - first[0]
            dy = second[1] - first[1]
            if abs(dy) <= _LEGEND_RULE_AXIS_TOLERANCE_PT and abs(dx) >= 24.0:
                horizontal.append(
                    (
                        min(first[0], second[0]),
                        (first[1] + second[1]) / 2.0,
                        max(first[0], second[0]),
                    )
                )
            if abs(dx) <= _LEGEND_RULE_AXIS_TOLERANCE_PT and abs(dy) >= 24.0:
                vertical.append(
                    (
                        (first[0] + second[0]) / 2.0,
                        min(first[1], second[1]),
                        max(first[1], second[1]),
                    )
                )
    return tuple(horizontal), tuple(vertical)


def _displayed_media_box_bbox(
    document: PdfElectricalDocument,
    *,
    page: int,
) -> tuple[float, float, float, float] | None:
    provenance = document.page_provenance.get(page)
    if not provenance:
        return None
    try:
        width = float(provenance["displayed_page_width_pt"])
        height = float(provenance["displayed_page_height_pt"])
    except (KeyError, TypeError, ValueError):
        return None
    if (
        not math.isfinite(width)
        or not math.isfinite(height)
        or width <= 0.0
        or height <= 0.0
    ):
        return None
    return (0.0, 0.0, width, height)


def _axis_aligned_closed_rectangle_bbox(
    vector: PdfVectorPathObservation,
) -> tuple[float, float, float, float] | None:
    if not vector.closed or len(vector.points_pt) < 4:
        return None
    bbox = _vector_bbox(vector)
    width = bbox[2] - bbox[0]
    height = bbox[3] - bbox[1]
    if width <= _LEGEND_RULE_AXIS_TOLERANCE_PT or height <= _LEGEND_RULE_AXIS_TOLERANCE_PT:
        return None

    points = tuple(vector.points_pt)
    pairs = list(zip(points, points[1:]))
    pairs.append((points[-1], points[0]))
    if any(
        abs(second[0] - first[0]) > _LEGEND_RULE_AXIS_TOLERANCE_PT
        and abs(second[1] - first[1]) > _LEGEND_RULE_AXIS_TOLERANCE_PT
        for first, second in pairs
    ):
        return None

    corners = (
        (bbox[0], bbox[1]),
        (bbox[2], bbox[1]),
        (bbox[2], bbox[3]),
        (bbox[0], bbox[3]),
    )
    if not all(
        any(
            _distance_pt(corner[0], corner[1], point[0], point[1])
            <= _LEGEND_RULE_EDGE_TOLERANCE_PT
            for point in points
        )
        for corner in corners
    ):
        return None
    return bbox


def _four_long_rule_rectangles(
    horizontal_rules: Sequence[tuple[float, float, float]],
    vertical_rules: Sequence[tuple[float, float, float]],
    *,
    media_box_pt: tuple[float, float, float, float] | None,
) -> tuple[tuple[float, float, float, float], ...]:
    if media_box_pt is not None:
        media_width = media_box_pt[2] - media_box_pt[0]
        media_height = media_box_pt[3] - media_box_pt[1]
        min_horizontal_length = _PAGE_FRAME_MIN_MEDIA_AREA_RATIO * media_width
        min_vertical_length = _PAGE_FRAME_MIN_MEDIA_AREA_RATIO * media_height
    else:
        min_horizontal_length = _PAGE_FRAME_MIN_DIMENSION_PT
        min_vertical_length = _PAGE_FRAME_MIN_DIMENSION_PT

    horizontals = [
        rule
        for rule in horizontal_rules
        if rule[2] - rule[0] >= min_horizontal_length
    ]
    verticals = [
        rule
        for rule in vertical_rules
        if rule[2] - rule[1] >= min_vertical_length
    ]

    rectangles: set[tuple[float, float, float, float]] = set()
    for first_index, first in enumerate(horizontals):
        for second in horizontals[first_index + 1 :]:
            bottom, top = (
                (first, second)
                if first[1] <= second[1]
                else (second, first)
            )
            if top[1] - bottom[1] < min_vertical_length:
                continue
            if (
                abs(bottom[0] - top[0]) > _LEGEND_RULE_EDGE_TOLERANCE_PT
                or abs(bottom[2] - top[2]) > _LEGEND_RULE_EDGE_TOLERANCE_PT
            ):
                continue

            left_x = (bottom[0] + top[0]) / 2.0
            right_x = (bottom[2] + top[2]) / 2.0
            if right_x - left_x < min_horizontal_length:
                continue
            left_found = any(
                abs(rule[0] - left_x) <= _LEGEND_RULE_EDGE_TOLERANCE_PT
                and rule[1] <= bottom[1] + _LEGEND_RULE_EDGE_TOLERANCE_PT
                and rule[2] >= top[1] - _LEGEND_RULE_EDGE_TOLERANCE_PT
                for rule in verticals
            )
            right_found = any(
                abs(rule[0] - right_x) <= _LEGEND_RULE_EDGE_TOLERANCE_PT
                and rule[1] <= bottom[1] + _LEGEND_RULE_EDGE_TOLERANCE_PT
                and rule[2] >= top[1] - _LEGEND_RULE_EDGE_TOLERANCE_PT
                for rule in verticals
            )
            if left_found and right_found:
                rectangles.add(
                    (
                        round(left_x, 6),
                        round(bottom[1], 6),
                        round(right_x, 6),
                        round(top[1], 6),
                    )
                )
    return tuple(sorted(rectangles))


def _page_frame_detection(
    vectors: Sequence[PdfVectorPathObservation],
    *,
    page: int,
    media_box_pt: tuple[float, float, float, float] | None,
) -> _PageFrameDetection | None:
    candidates: list[
        tuple[
            float,
            int,
            tuple[float, float, float, float],
            str,
        ]
    ] = []
    media_area = (
        (media_box_pt[2] - media_box_pt[0])
        * (media_box_pt[3] - media_box_pt[1])
        if media_box_pt is not None
        else None
    )

    def consider(
        bbox: tuple[float, float, float, float],
        *,
        method: str,
        method_priority: int,
    ) -> None:
        width = bbox[2] - bbox[0]
        height = bbox[3] - bbox[1]
        if (
            width < _PAGE_FRAME_MIN_DIMENSION_PT
            or height < _PAGE_FRAME_MIN_DIMENSION_PT
        ):
            return
        area = width * height
        if media_box_pt is not None:
            assert media_area is not None
            if area / media_area < _PAGE_FRAME_MIN_MEDIA_AREA_RATIO:
                return
            if (
                bbox[0] < media_box_pt[0] - _LEGEND_RULE_EDGE_TOLERANCE_PT
                or bbox[1] < media_box_pt[1] - _LEGEND_RULE_EDGE_TOLERANCE_PT
                or bbox[2] > media_box_pt[2] + _LEGEND_RULE_EDGE_TOLERANCE_PT
                or bbox[3] > media_box_pt[3] + _LEGEND_RULE_EDGE_TOLERANCE_PT
            ):
                return
        candidates.append((area, method_priority, bbox, method))

    for vector in vectors:
        if vector.page != page:
            continue
        bbox = _axis_aligned_closed_rectangle_bbox(vector)
        if bbox is not None:
            consider(
                bbox,
                method="closed-rectangle",
                method_priority=1,
            )

    horizontal_rules, vertical_rules = _rule_segments(vectors, page=page)
    for bbox in _four_long_rule_rectangles(
        horizontal_rules,
        vertical_rules,
        media_box_pt=media_box_pt,
    ):
        consider(
            bbox,
            method="four-long-rules",
            method_priority=0,
        )

    if candidates:
        _area, _priority, bbox, method = max(
            candidates,
            key=lambda item: (item[0], item[1], item[2]),
        )
        return _PageFrameDetection(bbox_pt=bbox, method=method)
    if media_box_pt is not None:
        return _PageFrameDetection(
            bbox_pt=media_box_pt,
            method="media-box-fallback",
        )
    return None


def _page_frame_bbox(
    vectors: Sequence[PdfVectorPathObservation],
    *,
    page: int,
    media_box_pt: tuple[float, float, float, float] | None = None,
) -> tuple[float, float, float, float] | None:
    detection = _page_frame_detection(
        vectors,
        page=page,
        media_box_pt=media_box_pt,
    )
    return detection.bbox_pt if detection is not None else None


def _bbox_contains_point(
    bbox: tuple[float, float, float, float],
    *,
    x_pt: float,
    y_pt: float,
) -> bool:
    return (
        bbox[0] - _LEGEND_RULE_EDGE_TOLERANCE_PT
        <= x_pt
        <= bbox[2] + _LEGEND_RULE_EDGE_TOLERANCE_PT
        and bbox[1] - _LEGEND_RULE_EDGE_TOLERANCE_PT
        <= y_pt
        <= bbox[3] + _LEGEND_RULE_EDGE_TOLERANCE_PT
    )


def _notes_column_title_band_top(
    frame: tuple[float, float, float, float],
    horizontal_rules: Sequence[tuple[float, float, float]],
    *,
    column_left: float,
    column_right: float,
) -> float:
    frame_height = frame[3] - frame[1]
    cap = frame[1] + _NOTES_TITLE_BAND_MAX_FRACTION * frame_height
    ruled_levels = [
        rule[1]
        for rule in horizontal_rules
        if frame[1] + _LEGEND_RULE_AXIS_TOLERANCE_PT < rule[1] <= cap
        and rule[0] <= column_left + _LEGEND_RULE_EDGE_TOLERANCE_PT
        and rule[2] >= column_right - _LEGEND_RULE_EDGE_TOLERANCE_PT
    ]
    if ruled_levels:
        return min(cap, max(ruled_levels))
    return cap


def _symbol_function_legend_regions(
    *,
    document: PdfElectricalDocument,
    texts: Sequence[PdfTextObservation],
    clusters: Sequence[_VectorCluster],
    vectors: Sequence[PdfVectorPathObservation],
    rules: Sequence[SymbolRule],
    ambiguity_margin: float,
) -> tuple[_LegendRegion, ...]:
    symbol_headers = [
        observation
        for observation in texts
        if _normalize_legend_alias(observation.text) == "SYMBOL"
    ]
    function_headers = [
        observation
        for observation in texts
        if _normalize_legend_alias(observation.text) == "FUNCTION"
    ]
    regions: list[_LegendRegion] = []

    for symbol_header in symbol_headers:
        for function_header in function_headers:
            if function_header.page != symbol_header.page:
                continue
            if function_header.x_pt <= symbol_header.x_pt:
                continue
            if (
                abs(function_header.y_pt - symbol_header.y_pt)
                > _LEGEND_HEADER_ROW_VERTICAL_TOLERANCE_PT
            ):
                continue

            page = symbol_header.page
            horizontal_rules, vertical_rules = _rule_segments(vectors, page=page)
            spanning_rules = [
                rule
                for rule in horizontal_rules
                if rule[0] <= symbol_header.x_pt + _LEGEND_RULE_EDGE_TOLERANCE_PT
                and rule[2] >= function_header.x_pt + 18.0
            ]
            above = [rule for rule in spanning_rules if rule[1] > symbol_header.y_pt]
            below = [rule for rule in spanning_rules if rule[1] < symbol_header.y_pt]
            if not above or not below:
                continue
            top_rule = min(above, key=lambda rule: (rule[1] - symbol_header.y_pt, rule))
            header_bottom_rule = min(
                below,
                key=lambda rule: (symbol_header.y_pt - rule[1], rule),
            )
            if (
                top_rule[1] - header_bottom_rule[1]
                > _LEGEND_TABLE_HEADER_MAX_HEIGHT_PT
            ):
                continue

            table_left = min(top_rule[0], header_bottom_rule[0])
            table_right = max(top_rule[2], header_bottom_rule[2])
            divider_candidates = [
                rule
                for rule in vertical_rules
                if symbol_header.x_pt + 8.0
                <= rule[0]
                <= function_header.x_pt + 2.0
                and rule[1] <= header_bottom_rule[1] + _LEGEND_RULE_EDGE_TOLERANCE_PT
                and rule[2] >= top_rule[1] - _LEGEND_RULE_EDGE_TOLERANCE_PT
            ]
            if not divider_candidates:
                continue
            divider = min(
                divider_candidates,
                key=lambda rule: (
                    abs(rule[0] - function_header.x_pt),
                    -rule[2] + rule[1],
                    rule[0],
                ),
            )
            split_x = divider[0]

            media_box = _displayed_media_box_bbox(document, page=page)
            frame_detection = _page_frame_detection(
                vectors,
                page=page,
                media_box_pt=media_box,
            )
            frame_provenance: tuple[Mapping[str, Any], ...] = ()
            if frame_detection is not None:
                frame = frame_detection.bbox_pt
                headers_outside_frame = [
                    header
                    for header in (symbol_header, function_header)
                    if not _bbox_contains_point(
                        frame,
                        x_pt=header.x_pt,
                        y_pt=header.y_pt,
                    )
                ]
                if headers_outside_frame and media_box is not None:
                    detected_frame = frame
                    frame = media_box
                    frame_provenance = (
                        {
                            "method": "media-box-rederivation",
                            "reason": "candidate legend header outside detected page frame",
                            "source_element_id": headers_outside_frame[0].element_id,
                            "header_element_ids": [
                                header.element_id
                                for header in headers_outside_frame
                            ],
                            "detected_frame_method": frame_detection.method,
                            "detected_frame_bbox_pt": list(detected_frame),
                            "rederived_frame_bbox_pt": list(media_box),
                        },
                    )

                frame_width = frame[2] - frame[0]
                in_right_notes_column = (
                    symbol_header.x_pt
                    >= frame[0] + _NOTES_COLUMN_START_FRACTION * frame_width
                )
                title_band_top = _notes_column_title_band_top(
                    frame,
                    horizontal_rules,
                    column_left=table_left,
                    column_right=table_right,
                )
                in_bottom_title_band = symbol_header.y_pt <= title_band_top
                if in_right_notes_column and in_bottom_title_band:
                    continue

            matching_rules = [
                rule
                for rule in spanning_rules
                if abs(rule[0] - table_left) <= _LEGEND_RULE_EDGE_TOLERANCE_PT
                and abs(rule[2] - table_right) <= _LEGEND_RULE_EDGE_TOLERANCE_PT
                and rule[1] <= header_bottom_rule[1] + _LEGEND_RULE_AXIS_TOLERANCE_PT
                and rule[1] >= divider[1] - _LEGEND_RULE_AXIS_TOLERANCE_PT
            ]
            y_levels = sorted(
                {round(rule[1], 3) for rule in matching_rules},
                reverse=True,
            )
            if not y_levels or abs(y_levels[0] - header_bottom_rule[1]) > 2.0:
                y_levels.insert(0, round(header_bottom_rule[1], 3))

            table_rows: list[_LegendRow] = []
            used_clusters: set[tuple[int, str]] = set()
            for upper_y, lower_y in zip(y_levels, y_levels[1:]):
                if upper_y - lower_y > _LEGEND_TABLE_MAX_ROW_HEIGHT_PT:
                    continue
                row_clusters = [
                    cluster
                    for cluster in clusters
                    if cluster.page == page
                    and (page, cluster.geometry_key) not in used_clusters
                    and table_left - 1.0 <= cluster.center_pt[0] < split_x - 1.0
                    and lower_y + 1.0
                    <= cluster.center_pt[1]
                    <= upper_y - 1.0
                ]
                if len(row_clusters) != 1:
                    continue
                label_parts = [
                    observation
                    for observation in texts
                    if observation.page == page
                    and observation.element_id
                    not in {symbol_header.element_id, function_header.element_id}
                    and split_x + 1.0 <= observation.x_pt <= table_right + 2.0
                    and lower_y + 1.0 <= observation.y_pt <= upper_y - 1.0
                    and _field_modifier_text(observation.text) is None
                ]
                if not label_parts:
                    continue
                label_parts.sort(
                    key=lambda observation: (
                        -observation.y_pt,
                        observation.x_pt,
                        observation.element_id,
                    )
                )
                combined_text = " ".join(
                    " ".join(observation.text.split())
                    for observation in label_parts
                )
                combined_label = replace(
                    label_parts[0],
                    text=combined_text,
                    x_pt=min(observation.x_pt for observation in label_parts),
                    y_pt=sum(observation.y_pt for observation in label_parts)
                    / len(label_parts),
                    font_size_pt=max(
                        (
                            observation.font_size_pt or 0.0
                            for observation in label_parts
                        ),
                        default=None,
                    ),
                )
                classification, ranked = _classify_semantic_text(
                    combined_label.text,
                    rules,
                    ambiguity_margin=ambiguity_margin,
                )
                cluster = row_clusters[0]
                used_clusters.add((page, cluster.geometry_key))
                table_rows.append(
                    _LegendRow(
                        cluster=cluster,
                        label=combined_label,
                        classification=classification,
                        classification_candidates=tuple(ranked),
                        orientation=1,
                        horizontal_gap_pt=max(
                            0.0,
                            combined_label.x_pt - cluster.bbox_pt[2],
                        ),
                        label_source_element_ids=tuple(
                            observation.element_id
                            for observation in label_parts
                        ),
                    )
                )

            if len(table_rows) < _LEGEND_TABLE_MIN_ROWS:
                continue

            legend_headings = [
                observation
                for observation in texts
                if observation.page == page
                and _normalize_legend_alias(observation.text) == "LEGEND"
                and table_left <= observation.x_pt <= table_right
                and top_rule[1] <= observation.y_pt <= top_rule[1] + 48.0
            ]
            heading = (
                min(
                    legend_headings,
                    key=lambda observation: (
                        observation.y_pt - top_rule[1],
                        observation.element_id,
                    ),
                )
                if legend_headings
                else None
            )
            regions.append(
                _LegendRegion(
                    page=page,
                    method="symbol-function-table",
                    rows=tuple(
                        sorted(
                            table_rows,
                            key=lambda row: (
                                -row.cluster.center_pt[1],
                                row.cluster.center_pt[0],
                                row.label.element_id,
                            ),
                        )
                    ),
                    heading=heading,
                    confidence=0.995,
                    header_element_ids=(
                        symbol_header.element_id,
                        function_header.element_id,
                    ),
                    table_bbox_pt=(
                        table_left,
                        min(y_levels),
                        table_right,
                        top_rule[1],
                    ),
                    frame_provenance=frame_provenance,
                )
            )

    best_by_page: dict[int, _LegendRegion] = {}
    for region in regions:
        existing = best_by_page.get(region.page)
        if existing is None or (
            len(region.rows),
            sum(row.classification is not None for row in region.rows),
            region.table_bbox_pt or (),
            region.header_element_ids,
        ) > (
            len(existing.rows),
            sum(row.classification is not None for row in existing.rows),
            existing.table_bbox_pt or (),
            existing.header_element_ids,
        ):
            best_by_page[region.page] = region
    return tuple(best_by_page[page] for page in sorted(best_by_page))


_LEGEND_FRAME_MAX_PAGE_FRACTION = 0.6
_LEGEND_FRAME_MIN_SIDE_PT = 72.0


def _legend_frame_around(
    heading: PdfTextObservation,
    vectors: Sequence[PdfVectorPathObservation],
) -> tuple[float, float, float, float] | None:
    """The ruled rectangle that encloses a legend title, when the sheet draws one.

    A frame needs a vertical rule on each side of the title that spans the
    title's baseline, and horizontal rules closing the top and bottom between
    them. A frame covering most of the sheet is the sheet border, not a legend.
    """

    horizontal, vertical = _rule_segments(vectors, page=heading.page)
    font = float(heading.font_size_pt or 8.0)
    title_end = heading.x_pt + 0.5 * len(heading.text) * font
    tolerance = 2.0 * _LEGEND_RULE_AXIS_TOLERANCE_PT
    spanning = [
        rule for rule in vertical
        if rule[1] - tolerance <= heading.y_pt <= rule[2] + tolerance
    ]
    left = max((rule for rule in spanning if rule[0] <= heading.x_pt), default=None)
    right = min((rule for rule in spanning if rule[0] >= title_end), default=None)
    if left is None or right is None:
        return None
    bottom = max(left[1], right[1])
    top = min(left[2], right[2])
    if right[0] - left[0] < _LEGEND_FRAME_MIN_SIDE_PT or top - bottom < _LEGEND_FRAME_MIN_SIDE_PT:
        return None

    def closed_at(y: float) -> bool:
        return any(
            abs(rule[1] - y) <= tolerance
            and rule[0] <= left[0] + tolerance
            and rule[2] >= right[0] - tolerance
            for rule in horizontal
        )

    if not (closed_at(bottom) and closed_at(top)):
        return None
    xs = [value for rule in horizontal for value in (rule[0], rule[2])]
    xs.extend(rule[0] for rule in vertical)
    ys = [value for rule in vertical for value in (rule[1], rule[2])]
    ys.extend(rule[1] for rule in horizontal)
    sheet_width = (max(xs) - min(xs)) if xs else 0.0
    sheet_height = (max(ys) - min(ys)) if ys else 0.0
    if (
        sheet_width > 0
        and (right[0] - left[0]) > _LEGEND_FRAME_MAX_PAGE_FRACTION * sheet_width
    ) or (
        sheet_height > 0
        and (top - bottom) > _LEGEND_FRAME_MAX_PAGE_FRACTION * sheet_height
    ):
        return None
    return (left[0], bottom, right[0], top)


_LEGEND_ROW_FRAME_TOLERANCE_PT = 3.0
# A legend sample sits at its row, within a row pitch or two; a device
# elsewhere under the same ruled frame is farther away.
_LEGEND_FRAME_SAMPLE_RADIUS_PT = 60.0


def _row_inside(row: _LegendRow, bbox: tuple[float, float, float, float]) -> bool:
    """Whether one legend row sits inside a ruled frame.

    CAD glyphs and labels are often drawn touching the frame rules, so a small
    tolerance keeps a frame from being rejected over a stroke that grazes its
    edge; the frame itself is still derived from the rules.
    """

    x0, y0, x1, y1 = bbox
    cx0, cy0, cx1, cy1 = row.cluster.bbox_pt
    tolerance = _LEGEND_ROW_FRAME_TOLERANCE_PT
    return (
        x0 - tolerance <= cx0 and cx1 <= x1 + tolerance
        and y0 - tolerance <= cy0 and cy1 <= y1 + tolerance
        and x0 - tolerance <= row.label.x_pt <= x1 + tolerance
        and y0 - tolerance <= row.label.y_pt <= y1 + tolerance
    )


def _drop_rows_in_rejected_sections(
    rows: Sequence[_LegendRow],
    frame: tuple[float, float, float, float],
    texts: Sequence[PdfTextObservation],
    *,
    extra_headings: Sequence[PdfTextObservation] = (),
) -> tuple[list[_LegendRow], list[_LegendRow], list[str]]:
    """Inside a legend frame, keep rows out of sections such as ABBREVIATIONS.

    A section heading is larger text inside the frame. Each row belongs to the
    nearest heading above it in its own column; rows under a heading with a
    rejected legend context (abbreviations, notes, schedules) are not symbols.
    Headings already found at join time are passed in ``extra_headings`` so
    both steps decide with one definition: a heading just over the label size
    that the size gate below misses still drops its rows.
    """

    sizes = sorted(row.label.font_size_pt for row in rows if row.label.font_size_pt)
    if not sizes:
        return list(rows), [], []
    base = sizes[len(sizes) // 2]
    page = rows[0].cluster.page
    x0, y0, x1, y1 = frame
    headings_by_id = {
        text.element_id: text
        for text in texts
        if text.page == page
        and x0 <= text.x_pt <= x1
        and y0 <= text.y_pt <= y1
        and (text.font_size_pt or 0.0) >= 1.15 * base
        and _looks_like_section_heading(text)
    }
    for heading in extra_headings:
        headings_by_id.setdefault(heading.element_id, heading)
    headings = list(headings_by_id.values())
    kept: list[_LegendRow] = []
    dropped: list[_LegendRow] = []
    for row in rows:
        above = [
            heading for heading in headings
            if heading.y_pt > row.label.y_pt
            and row.cluster.bbox_pt[0] - 40.0 <= heading.x_pt <= row.label.x_pt + 40.0
        ]
        section = min(
            above,
            key=lambda heading: (heading.y_pt - row.label.y_pt, heading.element_id),
            default=None,
        )
        if section is not None and _heading_has_rejected_legend_context(section):
            dropped.append(row)
            continue
        kept.append(row)
    return kept, dropped, sorted({" ".join(heading.text.split()) for heading in headings})


def _join_framed_legend_columns(
    region: _LegendRegion,
    page_groups: Sequence[tuple[_LegendRow, ...]],
    texts: Sequence[PdfTextObservation],
    vectors: Sequence[PdfVectorPathObservation],
    endpoints: _VectorEndpointGrid | None = None,
) -> _LegendRegion:
    """Add the other columns of a ruled legend block to its title-matched region.

    A legend often runs in columns, and only one sits under the title; the
    others sit under their own section headings (power, controls). Row
    groups entirely inside the same ruled frame as the title belong to that
    legend. A group headed as notes, keynotes or a schedule does not.
    """

    if region.heading is None:
        return region
    frame = _legend_frame_around(region.heading, vectors)
    if frame is None or not all(_row_inside(row, frame) for row in region.rows):
        return region
    present = {(row.cluster.geometry_key, row.label.element_id) for row in region.rows}
    joined: list[_LegendRow] = list(region.rows)
    joined_groups = 0
    joined_rejected_headings: list[PdfTextObservation] = []
    # The title-matched rows themselves can run into a rejected section part
    # way down their own column; the heading found for them decides here, the
    # same as for every group joined below.
    own_heading = _nearest_section_heading(
        list(region.rows),
        texts,
        vectors,
        allow_beside=True,
        endpoints=endpoints,
    )
    if (
        own_heading is not None
        and _heading_has_rejected_legend_context(own_heading)
        and frame[0] <= own_heading.x_pt <= frame[2]
        and frame[1] <= own_heading.y_pt <= frame[3]
    ):
        joined_rejected_headings.append(own_heading)
    for group in page_groups:
        if any((row.cluster.geometry_key, row.label.element_id) in present for row in group):
            continue
        if not all(_row_inside(row, frame) for row in group):
            continue
        heading = _nearest_section_heading(
            group, texts, vectors, allow_beside=True, endpoints=endpoints
        )
        if heading is not None and _heading_has_rejected_legend_context(heading):
            # A rejected section heading is only fatal for the whole group when
            # it sits outside the legend frame (a notes column beside the
            # legend). ABBREVIATIONS inside a legend frame heads one section of
            # a shared ruled block: join the group and let the per-row section
            # drop below remove just its rows. The heading found here is the
            # one the drop step uses for these rows, whatever its font size.
            heading_inside_frame = (
                frame[0] <= heading.x_pt <= frame[2]
                and frame[1] <= heading.y_pt <= frame[3]
            )
            if not heading_inside_frame:
                continue
            joined_rejected_headings.append(heading)
        joined.extend(group)
        joined_groups += 1
        present.update((row.cluster.geometry_key, row.label.element_id) for row in group)
    joined, dropped_rows, sections = _drop_rows_in_rejected_sections(
        joined,
        frame,
        texts,
        extra_headings=joined_rejected_headings,
    )
    return replace(
        region,
        rows=tuple(
            sorted(
                joined,
                key=lambda row: (
                    row.cluster.page,
                    -row.cluster.center_pt[1],
                    row.cluster.center_pt[0],
                    row.label.element_id,
                ),
            )
        ),
        table_bbox_pt=frame,
        dropped_rows=tuple(dropped_rows),
        legend_frame={
            "method": "ruled frame around the legend title",
            "bbox_pt": list(frame),
            "joined_row_groups": joined_groups,
            "section_headings": sections,
            "rows_dropped_in_rejected_sections": len(dropped_rows),
        },
    )


def _detect_legend_regions(
    *,
    texts: Sequence[PdfTextObservation],
    rows: Sequence[_LegendRow],
    clusters: Sequence[_VectorCluster],
    vectors: Sequence[PdfVectorPathObservation],
    preferred_regions: Sequence[_LegendRegion] = (),
) -> tuple[_LegendRegion, ...]:
    endpoints = _VectorEndpointGrid(vectors) if rows else None
    regions_by_page: dict[int, list[_LegendRegion]] = {}
    for region in preferred_regions:
        regions_by_page.setdefault(region.page, []).append(region)
    rows_by_page: dict[int, list[_LegendRow]] = {}
    for row in rows:
        rows_by_page.setdefault(row.cluster.page, []).append(row)

    page_groups_by_page: dict[int, tuple[tuple[_LegendRow, ...], ...]] = {}
    for page, page_rows in sorted(rows_by_page.items()):
        page_groups = _aligned_legend_row_groups(
            page_rows,
            require_adjacent_rows=False,
        )
        page_groups_by_page[page] = page_groups
        if page in regions_by_page:
            continue
        candidates: list[_LegendRegion] = []
        for group in page_groups:
            heading = _nearest_section_heading(
                group,
                texts,
                vectors,
                allow_beside=True,
                require_legend_title=True,
                endpoints=endpoints,
            )
            if heading is None:
                continue
            candidates.append(
                _LegendRegion(
                    page=page,
                    method="title-match",
                    rows=group,
                    heading=heading,
                    confidence=0.98,
                )
            )
        if candidates:
            ranked_candidates = sorted(
                candidates,
                key=lambda region: (
                    len(region.rows),
                    sum(row.classification is not None for row in region.rows),
                    (region.heading.font_size_pt or 0.0) if region.heading else 0.0,
                    region.heading.element_id if region.heading else "",
                ),
                reverse=True,
            )
            claimed_keys: set[str] = set()
            page_regions: list[_LegendRegion] = []
            for candidate in ranked_candidates:
                candidate_keys = {row.cluster.geometry_key for row in candidate.rows}
                if candidate_keys & claimed_keys:
                    continue
                joined = _join_framed_legend_columns(
                    candidate,
                    page_groups,
                    texts,
                    vectors,
                    endpoints=endpoints,
                )
                joined_keys = {
                    row.cluster.geometry_key
                    for row in (*joined.rows, *joined.dropped_rows)
                }
                if joined_keys & claimed_keys:
                    continue
                claimed_keys.update(joined_keys)
                page_regions.append(joined)
            if page_regions:
                regions_by_page[page] = page_regions

    signature_counts: dict[tuple[int, str], int] = {}
    for cluster in clusters:
        key = (cluster.page, cluster.shape_signature)
        signature_counts[key] = signature_counts.get(key, 0) + 1

    fallback_rows = [
        row
        for row in rows
        if row.cluster.page not in regions_by_page
        and signature_counts.get((row.cluster.page, row.cluster.shape_signature), 0) >= 2
    ]
    fallback_groups = _aligned_legend_row_groups(
        fallback_rows,
        require_adjacent_rows=True,
    )
    groups_by_page: dict[int, list[tuple[_LegendRow, ...]]] = {}
    for group in fallback_groups:
        if not _dense_legend_group_is_valid(group, texts):
            continue
        nearest_heading = _nearest_section_heading(
            group,
            texts,
            vectors,
            allow_beside=False,
            endpoints=endpoints,
        )
        if (
            nearest_heading is not None
            and _heading_has_rejected_legend_context(nearest_heading)
        ):
            continue
        if _has_rejected_column_heading_above(
            group,
            texts,
            vectors,
            endpoints=endpoints,
        ):
            continue
        groups_by_page.setdefault(group[0].cluster.page, []).append(group)

    for page, groups in sorted(groups_by_page.items()):
        group = max(
            groups,
            key=lambda candidate: (
                _legend_group_density(candidate),
                len(candidate),
                sum(row.classification is not None for row in candidate),
                -min(row.cluster.center_pt[0] for row in candidate),
            ),
        )
        regions_by_page[page] = [
            _LegendRegion(
                page=page,
                method="dense-table-cluster",
                rows=group,
                heading=None,
                confidence=0.86,
            )
        ]

    # A separate legend sheet may legitimately be titled something broad such
    # as "GENERAL NOTES AND LEGEND". That title is intentionally rejected by
    # both local title matching and the dense fallback. It can still become a
    # legend source only when another sheet explicitly references this page by
    # its sheet ID or exact legend title, preserving the no-silent-inheritance
    # rule.
    for page, page_groups in sorted(page_groups_by_page.items()):
        if page in regions_by_page:
            continue
        candidates: list[_LegendRegion] = []
        for group in page_groups:
            if not _dense_legend_group_is_valid(group, texts):
                continue
            heading = _nearest_section_heading(
                group,
                texts,
                vectors,
                allow_beside=True,
                endpoints=endpoints,
            )
            if heading is None:
                continue
            if not _heading_is_explicitly_referenced_from_other_page(
                heading,
                texts,
            ):
                continue
            candidates.append(
                _LegendRegion(
                    page=page,
                    method="explicit-reference-legend-sheet",
                    rows=group,
                    heading=heading,
                    confidence=0.94,
                )
            )
        if candidates:
            regions_by_page[page] = [
                max(
                    candidates,
                    key=lambda region: (
                        len(region.rows),
                        sum(row.classification is not None for row in region.rows),
                        _legend_group_density(region.rows),
                        region.heading.element_id if region.heading else "",
                    ),
                )
            ]

    return tuple(
        region
        for page in sorted(regions_by_page)
        for region in regions_by_page[page]
    )

def _legend_page_aliases(
    regions: Sequence[_LegendRegion],
    texts: Sequence[PdfTextObservation],
    *,
    legend_pages: Iterable[int] = (),
) -> dict[int, tuple[str, ...]]:
    aliases: dict[int, set[str]] = {
        page: set() for page in (*legend_pages, *(region.page for region in regions))
    }
    for region in regions:
        if region.heading is not None:
            heading_alias = _normalize_legend_alias(region.heading.text)
            if heading_alias not in _LEGEND_TITLE_WORDS:
                aliases[region.page].add(heading_alias)
    for observation in texts:
        if observation.page not in aliases:
            continue
        normalized = _normalize_legend_alias(observation.text)
        sheet_match = _ELEC_SHEET_ALIAS_RE.fullmatch(normalized)
        if sheet_match:
            aliases[observation.page].add(sheet_match.group(1).upper())
    return {
        page: tuple(sorted(value for value in page_aliases if value))
        for page, page_aliases in sorted(aliases.items())
    }


def _resolve_explicit_legend_references(
    *,
    texts: Sequence[PdfTextObservation],
    aliases_by_page: Mapping[int, Sequence[str]],
    active_legend_pages: set[int],
) -> tuple[tuple[_LegendReference, ...], list[dict[str, Any]]]:
    alias_to_pages: dict[str, set[int]] = {}
    for page, aliases in aliases_by_page.items():
        if page not in active_legend_pages:
            continue
        for alias in aliases:
            alias_to_pages.setdefault(alias, set()).add(page)

    alias_patterns = [
        (alias, re.compile(rf"(?<![A-Z0-9]){re.escape(alias)}(?![A-Z0-9])"))
        for alias in alias_to_pages
        if alias
    ]
    references: list[_LegendReference] = []
    unresolved: list[dict[str, Any]] = []
    for observation in texts:
        if not _LEGEND_REFERENCE_CUE_RE.search(observation.text):
            continue
        normalized = _normalize_legend_alias(observation.text)
        matched_aliases = [
            alias
            for alias, pattern in alias_patterns
            if pattern.search(normalized)
        ]
        if not matched_aliases:
            continue
        target_pages = {
            page
            for alias in matched_aliases
            for page in alias_to_pages[alias]
            if page != observation.page
        }
        if len(target_pages) != 1:
            if target_pages:
                unresolved.append(
                    {
                        "kind": "legend_reference",
                        "page": observation.page,
                        "source_element_id": observation.element_id,
                        "text": observation.text,
                        "status": "unresolved_legend_reference",
                        "reason": "explicit legend reference matches multiple legend pages",
                        "candidate_legend_pages": sorted(target_pages),
                    }
                )
            continue
        legend_page = next(iter(target_pages))
        matching_targets = sorted(
            alias
            for alias in matched_aliases
            if legend_page in alias_to_pages[alias]
        )
        references.append(
            _LegendReference(
                page=observation.page,
                source_element_id=observation.element_id,
                text=observation.text,
                target_alias=matching_targets[0],
                legend_page=legend_page,
            )
        )
    # Explicit sheet-index / drawing-list binding on an active legend page:
    # when a cover/legend sheet prints a sheet index that names another
    # sheet alias, bind that listed sheet to this legend page (fail-closed if
    # multiple legend pages claim the same sheet).
    sheet_index_heading_re = re.compile(
        r"\b(?:SHEET\s+INDEX|DRAWING\s+INDEX|DRAWING\s+LIST|SHEET\s+LIST|SHEET\s+NUMBER\s+SHEET\s+NAME)\b",
        re.IGNORECASE,
    )
    sheet_index_non_plan_re = re.compile(
        r"\b(?:SINGLE[\s-]+LINE|ONE[\s-]+LINE|RISER\s+DIAGRAM|"
        r"(?:PANEL|LOAD|EQUIPMENT|FIXTURE|LUMINAIRE)\s+SCHEDULES?|"
        r"SCHEDULE\s*-\s*SHEET|(?:GENERAL|ELECTRICAL)\s+NOTES?|"
        r"DETAILS?|(?:COVER|TITLE)\s+SHEET|SPECIFICATIONS?|"
        r"SYMBOLS?\s+(?:AND|&)\s+LEGEND|ABBREVIATIONS?)\b",
        re.IGNORECASE,
    )
    sheet_index_plan_re = re.compile(r"\bPLAN\b", re.IGNORECASE)
    non_legend_alias_to_pages: dict[str, set[int]] = {}
    for page, aliases in aliases_by_page.items():
        if page in active_legend_pages:
            continue
        for alias in aliases:
            if alias and alias not in alias_to_pages:
                non_legend_alias_to_pages.setdefault(alias, set()).add(page)
    for obs in texts:
        if obs.page in active_legend_pages:
            continue
        normalized = _normalize_legend_alias(obs.text)
        sheet_match = _ELEC_SHEET_ALIAS_RE.fullmatch(normalized)
        if sheet_match:
            alias = sheet_match.group(1).upper()
            if alias not in alias_to_pages:
                non_legend_alias_to_pages.setdefault(alias, set()).add(obs.page)

    if non_legend_alias_to_pages:
        non_legend_patterns = [
            (alias, re.compile(rf"(?<![A-Z0-9]){re.escape(alias)}(?![A-Z0-9])"))
            for alias in non_legend_alias_to_pages
        ]
        already_referenced_pages = {ref.page for ref in references}
        index_claims_by_target_page: dict[int, list[_LegendReference]] = {}
        for legend_page in sorted(active_legend_pages):
            page_texts = [t for t in texts if t.page == legend_page]
            index_headings = [
                t for t in page_texts if sheet_index_heading_re.search(t.text)
            ]
            if not index_headings:
                continue
            for heading in index_headings:
                for obs in page_texts:
                    if obs.element_id == heading.element_id:
                        continue
                    if not (
                        abs(obs.x_pt - heading.x_pt) <= 180.0
                        and heading.y_pt - 400.0 <= obs.y_pt < heading.y_pt
                    ):
                        continue
                    if (
                        sheet_index_non_plan_re.search(obs.text)
                        and not sheet_index_plan_re.search(obs.text)
                    ):
                        continue
                    normalized = _normalize_legend_alias(obs.text)
                    for alias, pattern in non_legend_patterns:
                        if not pattern.search(normalized):
                            continue
                        for target_page in non_legend_alias_to_pages[alias]:
                            if target_page in already_referenced_pages:
                                continue
                            index_claims_by_target_page.setdefault(target_page, []).append(
                                _LegendReference(
                                    page=target_page,
                                    source_element_id=obs.element_id,
                                    text=obs.text,
                                    target_alias=alias,
                                    legend_page=legend_page,
                                )
                            )
        for target_page, claims in sorted(index_claims_by_target_page.items()):
            legend_pages_claiming = {c.legend_page for c in claims}
            if len(legend_pages_claiming) == 1:
                claims.sort(key=lambda c: (c.source_element_id, c.target_alias))
                references.append(claims[0])

    return (
        tuple(
            sorted(
                references,
                key=lambda reference: (
                    reference.page,
                    reference.legend_page,
                    reference.source_element_id,
                    reference.target_alias,
                ),
            )
        ),
        unresolved,
    )


def _resolve_page_transforms(
    document: PdfElectricalDocument,
    page_transforms: Mapping[int, PageTransformInput] | None,
    selected_pages: Sequence[int],
) -> tuple[dict[int, PdfPageTransform], dict[int, tuple[DrawingRegionTransform, ...]], bool]:
    """Validate transforms: one per selected original page or drawing region.

    Returns ``(page_transforms, drawing_transforms, explicit)``. Every selected
    source page must be covered exactly once, by a ``PdfPageTransform`` or by a
    non-empty sequence of ``DrawingRegionTransform``; every transform targets
    one canonical frame. Whether each selected-page candidate lies in exactly
    one drawing region is decided once candidates are known.
    """

    if page_transforms is None:
        return _best_effort_page_transforms(document, selected_pages), {}, False

    transforms = dict(page_transforms)
    expected_pages = set(selected_pages)
    actual_pages = set(transforms)
    if actual_pages != expected_pages:
        missing = sorted(expected_pages - actual_pages)
        extra = sorted(actual_pages - expected_pages)
        full_page_scope = expected_pages == set(range(1, document.page_count + 1))
        details = []
        if missing:
            details.append(f"missing pages {missing}")
        if extra:
            details.append(
                f"unknown pages {extra}"
                if full_page_scope
                else f"unknown or unselected pages {extra}"
            )
        scope = "every PDF page" if full_page_scope else "every selected PDF page"
        raise ElectricalPdfError(
            f"page_transforms must cover {scope} exactly: " + ", ".join(details)
        )
    single: dict[int, PdfPageTransform] = {}
    regions: dict[int, tuple[DrawingRegionTransform, ...]] = {}
    for page, value in sorted(transforms.items()):
        if isinstance(value, PdfPageTransform):
            single[page] = value
            continue
        items = (
            tuple(value)
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes))
            else ()
        )
        if not items or not all(isinstance(item, DrawingRegionTransform) for item in items):
            raise ElectricalPdfError(
                "page_transforms values must be PdfPageTransform instances or non-empty "
                "sequences of DrawingRegionTransform"
            )
        regions[page] = tuple(sorted(items, key=lambda item: item.source_bbox_pt))
    frame_ids = {transform.frame_id for transform in single.values()} | {
        item.transform.frame_id for items in regions.values() for item in items
    }
    if len(frame_ids) != 1:
        raise ElectricalPdfError(
            "all page transforms must target the same canonical coordinate frame"
        )
    return single, regions, True


def _best_effort_page_transforms(
    document: PdfElectricalDocument,
    selected_pages: Sequence[int] | None = None,
) -> dict[int, PdfPageTransform]:
    """Page-local placement used when no registration is supplied or usable."""

    pages = tuple(range(1, document.page_count + 1)) if selected_pages is None else tuple(selected_pages)
    if len(pages) == 1:
        page = pages[0]
        frame_id = stable_id(
            "frame",
            f"pdf-electrical:{document.source_id}:page-local:{page}",
        )
        return {page: PdfPageTransform(frame_id=frame_id)}

    frame_id = stable_id(
        "frame",
        f"pdf-electrical:{document.source_id}:page-local-best-effort",
    )
    return {
        page: PdfPageTransform(
            frame_id=frame_id,
            tx_m=(page - 1) * _UNREGISTERED_PAGE_TILE_OFFSET_M,
        )
        for page in pages
    }


def _drawing_region_assignment(
    candidates: Iterable[Any],
    regions: Mapping[int, tuple[DrawingRegionTransform, ...]],
) -> tuple[dict[str, DrawingRegionTransform], dict[str, Any]]:
    """Assign each recognized point on a multi-drawing page to its drawing.

    Returns the assignment by candidate key and a deterministic record. A point
    outside every drawing region, or inside two, is listed as unplaced.
    """

    assigned: dict[str, DrawingRegionTransform] = {}
    unplaced: list[dict[str, Any]] = []
    counts: dict[int, dict[str, int]] = {
        page: {"assigned": 0, "outside_drawing_regions": 0, "in_multiple_drawing_regions": 0}
        for page in regions
    }
    for candidate in sorted(candidates, key=lambda item: item.key):
        page_regions = regions.get(candidate.page)
        if page_regions is None:
            continue
        containing = [
            region for region in page_regions if region.contains(candidate.x_pt, candidate.y_pt)
        ]
        if len(containing) == 1:
            assigned[candidate.key] = containing[0]
            counts[candidate.page]["assigned"] += 1
            continue
        reason = "outside_drawing_regions" if not containing else "in_multiple_drawing_regions"
        counts[candidate.page][reason] += 1
        unplaced.append(
            {
                "page": candidate.page,
                "reason": reason,
                "source_position_pt": {"x": candidate.x_pt, "y": candidate.y_pt},
                "source_element_ids": sorted(set(candidate.source_element_ids)),
            }
        )
    record: dict[str, Any] = {
        "status": "resolved" if not unplaced else "unresolved",
        "pages": {str(page): counts[page] for page in sorted(counts)},
    }
    if unplaced:
        record["unplaced_points"] = unplaced
    return assigned, record


def _provenance(
    document: PdfElectricalDocument,
    *,
    element_id: str,
    page: int,
    method: str,
    confidence: float,
    source_kind: str = "pdf-electrical",
    derivation: str = DERIVATION_OBSERVED,
    attributes: Mapping[str, Any] | None = None,
) -> Provenance:
    """Record one piece of recognition evidence.

    Defaults to ``observed`` because every caller here is reporting something
    actually found on a sheet. Anything this importer *synthesizes* rather than
    reads -- a port invented to give a circuit an endpoint -- must override this.
    """
    return Provenance(
        source_kind=source_kind,
        source_id=document.source_id,
        source_element_id=element_id,
        page=page,
        method=method,
        confidence=confidence,
        derivation=derivation,
        attributes=dict(attributes or {}),
    )




def _normalize_lighting_tag(value: str) -> str | None:
    cleaned = _WHITESPACE_RUN_RE.sub("", value.strip().upper())
    if not cleaned or _LIGHTING_TAG_RE.fullmatch(cleaned) is None:
        return None
    return cleaned


def _lighting_heading_kind(
    observation: PdfTextObservation,
    *,
    allow_rcp_legend: bool = True,
) -> str | None:
    raw = observation.text.strip()
    if raw.endswith("."):
        return None
    # Reject wrapped prose continuations (unmatched closing parenthesis after a
    # word, or internal sentence-ending punctuation) and long prose notes.
    if re.match(r"^[^()]*[A-Za-z]{2,}\)", raw):
        return None
    if re.search(r"(?:\)\.|[A-Za-z]{2,}\.)\s+[A-Za-z]", raw):
        return None
    normalized = _normalize_legend_alias(observation.text)
    if len(normalized.split()) > 10:
        return None
    if re.match(r"^(?:REFER\s+TO|SEE|PER)\b", normalized):
        return None
    if re.search(
        r"\b(?:(?:ON|AT|PER|SEE)\s+SHEET|SEE\s+GENERAL|REFER\s+TO|FOR\s+ADDITIONAL)\b",
        normalized,
    ):
        return None
    words = set(normalized.split())
    # A named room qualifies the location, not the drawing discipline. Keep
    # explicit trade headings excluded, including mixed/ambiguous headings.
    discipline_text = _TRADE_ROOM_QUALIFIER_RE.sub("", normalized)
    if set(discipline_text.split()) & {"PLUMBING", "MECHANICAL", "HVAC", "SANITARY"}:
        return None
    if words & {"ARCHITECTURAL", "STRUCTURAL"} and not words & {
        "LIGHT", "LIGHTING", "LUMINAIRE", "LUMINAIRES",
    }:
        return None
    if discipline_text != normalized and not words & {
        "LIGHT", "LIGHTING", "LUMINAIRE", "LUMINAIRES",
    }:
        return None  # A room qualifier alone cannot establish the trade.
    has_lighting_cue = bool(
        words
        & {
            "LIGHT",
            "LIGHTING",
            "FIXTURE",
            "FIXTURES",
            "LUMINAIRE",
            "LUMINAIRES",
        }
    )
    has_rcp_cue = ("REFLECTED" in words and "CEILING" in words) or "RCP" in words
    if "SCHEDULE" in words and has_lighting_cue:
        return "fixture_schedule"
    if "LEGEND" in words and (has_lighting_cue or (allow_rcp_legend and has_rcp_cue)):
        return "lighting_legend"
    return None


_TITLE_BLOCK_CUE_RE = re.compile(
    r"\b(?:DRAWING\s+NUMBER|SHEET\s+NUMBER|SHEET\s+TITLE|DRAWN\s+BY|CHECKED\s+BY|PROJECT\s+(?:NO|NUMBER)|ISSUE\s+DATE)\b",
    re.IGNORECASE,
)
_TITLE_BLOCK_ARROW_EXCLUSION_CUE_RE = re.compile(
    r"\b(?:DRAWING\s+NUMBER|SHEET\s+NUMBER|SHEET\s+TITLE|DRAWN\s+BY|CHECKED\s+BY|PROJECT\s+(?:NO|NUMBER|DIRECTOR)|ISSUE\s+(?:DATE|DESCRIPTION)|CITY\s+STAMP|CONSULTANT|REVISION|NORTH)\b",
    re.IGNORECASE,
)


_KEYNOTE_NUMBER_RE = re.compile(r"^\d{1,2}(?:\.[0-9A-Z]{1,2})?$")


def _coincident_symbol_stroke_ids(
    vectors: Sequence[PdfVectorPathObservation],
    symbol_vector_ids: set[str],
    *,
    tolerance_pt: float = 1.5,
) -> set[str]:
    """Return IDs of open 2-point strokes geometrically coincident with symbol strokes."""
    if not symbol_vector_ids:
        return set()
    cell = 8.0
    sym_segs: list[tuple[int, tuple[float, float], tuple[float, float]]] = []
    grid: dict[tuple[int, int, int], list[int]] = {}
    for v in vectors:
        if v.element_id not in symbol_vector_ids or len(v.points_pt) != 2:
            continue
        p0, p1 = v.points_pt[0], v.points_pt[1]
        mx, my = (p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5
        idx = len(sym_segs)
        sym_segs.append((v.page, p0, p1))
        grid.setdefault((v.page, int(mx // cell), int(my // cell)), []).append(idx)
    if not sym_segs:
        return set()
    coincident: set[str] = set()
    for v in vectors:
        if v.element_id in symbol_vector_ids or len(v.points_pt) != 2:
            continue
        p0, p1 = v.points_pt[0], v.points_pt[1]
        mx, my = (p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5
        cx, cy = int(mx // cell), int(my // cell)
        matched = False
        for ox in (-1, 0, 1):
            for oy in (-1, 0, 1):
                for idx in grid.get((v.page, cx + ox, cy + oy), ()):
                    _pg, q0, q1 = sym_segs[idx]
                    d_fwd = max(
                        abs(p0[0] - q0[0]),
                        abs(p0[1] - q0[1]),
                        abs(p1[0] - q1[0]),
                        abs(p1[1] - q1[1]),
                    )
                    if d_fwd <= tolerance_pt:
                        matched = True
                        break
                    d_rev = max(
                        abs(p0[0] - q1[0]),
                        abs(p0[1] - q1[1]),
                        abs(p1[0] - q0[0]),
                        abs(p1[1] - q0[1]),
                    )
                    if d_rev <= tolerance_pt:
                        matched = True
                        break
                if matched:
                    break
            if matched:
                break
        if matched:
            coincident.add(v.element_id)
    return coincident


def _keynote_callout_bubble_boxes_by_page(
    vectors: Sequence[PdfVectorPathObservation],
    texts: Sequence[PdfTextObservation],
) -> dict[int, tuple[tuple[float, float, float, float], ...]]:
    """Return bounding boxes of small closed or multi-segment keynote bubbles per page.

    Supports both single closed/self-closing callout shapes (circles, ovals,
    polygons) and multi-segment open-path capsules/pills (e.g. 2 bars + 2
    semicircular arcs) that enclose a keynote label matching ``_KEYNOTE_NUMBER_RE``.
    """
    keynote_texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for text in texts:
        if _KEYNOTE_NUMBER_RE.match(text.text.strip()):
            keynote_texts_by_page.setdefault(text.page, []).append(text)
    if not keynote_texts_by_page:
        return {}

    small_vecs_by_page: dict[int, list[tuple[PdfVectorPathObservation, tuple[float, float, float, float]]]] = {}
    for vector in vectors:
        if vector.page not in keynote_texts_by_page or len(vector.points_pt) < 2:
            continue
        bbox = _vector_bbox(vector)
        if (bbox[2] - bbox[0]) > 46.0 or (bbox[3] - bbox[1]) > 44.0:
            continue
        small_vecs_by_page.setdefault(vector.page, []).append((vector, bbox))

    result: dict[int, tuple[tuple[float, float, float, float], ...]] = {}
    for page, page_texts in keynote_texts_by_page.items():
        page_vecs = small_vecs_by_page.get(page)
        if not page_vecs:
            continue
        boxes: list[tuple[float, float, float, float]] = []
        for text in page_texts:
            tx, ty = text.x_pt, text.y_pt
            found = False
            local_open: list[tuple[PdfVectorPathObservation, tuple[float, float, float, float]]] = []
            for vector, bbox in page_vecs:
                if bbox[2] < tx - 34.0 or bbox[0] > tx + 34.0 or bbox[3] < ty - 26.0 or bbox[1] > ty + 26.0:
                    continue
                is_single_loop = vector.closed or (
                    len(vector.points_pt) >= 4
                    and _distance_pt(
                        vector.points_pt[0][0],
                        vector.points_pt[0][1],
                        vector.points_pt[-1][0],
                        vector.points_pt[-1][1],
                    )
                    <= 1.0
                )
                if is_single_loop:
                    w = bbox[2] - bbox[0]
                    h = bbox[3] - bbox[1]
                    if (
                        6.0 <= w <= 45.0
                        and 6.0 <= h <= 42.0
                        and (bbox[0] - 4.0) <= tx <= (bbox[2] + 4.0)
                        and (bbox[1] - 4.0) <= ty <= (bbox[3] + 4.0)
                    ):
                        boxes.append(bbox)
                        found = True
                        break
                else:
                    local_open.append((vector, bbox))
            if found or len(local_open) < 2:
                continue
            # Build endpoint adjacency graph on local open vectors and extract 2-core
            # (cycles such as 4-segment pills/capsules or diamonds), peeling off stems.
            n_open = len(local_open)
            adj_a: list[set[int]] = [set() for _ in range(n_open)]
            adj_b: list[set[int]] = [set() for _ in range(n_open)]
            for i in range(n_open):
                p0_i = local_open[i][0].points_pt[0]
                p1_i = local_open[i][0].points_pt[-1]
                for j in range(i + 1, n_open):
                    p0_j = local_open[j][0].points_pt[0]
                    p1_j = local_open[j][0].points_pt[-1]
                    if _distance_pt(p0_i[0], p0_i[1], p0_j[0], p0_j[1]) <= 1.5:
                        adj_a[i].add(j); adj_a[j].add(i)
                    if _distance_pt(p0_i[0], p0_i[1], p1_j[0], p1_j[1]) <= 1.5:
                        adj_a[i].add(j); adj_b[j].add(i)
                    if _distance_pt(p1_i[0], p1_i[1], p0_j[0], p0_j[1]) <= 1.5:
                        adj_b[i].add(j); adj_a[j].add(i)
                    if _distance_pt(p1_i[0], p1_i[1], p1_j[0], p1_j[1]) <= 1.5:
                        adj_b[i].add(j); adj_b[j].add(i)
            active = set(range(n_open))
            changed = True
            while changed:
                changed = False
                for idx in list(active):
                    if not (adj_a[idx] & active) or not (adj_b[idx] & active):
                        active.remove(idx)
                        changed = True
            if not active:
                continue
            visited: set[int] = set()
            for start in sorted(active):
                if start in visited:
                    continue
                comp: list[int] = []
                stack = [start]
                visited.add(start)
                while stack:
                    cur = stack.pop()
                    comp.append(cur)
                    for nb in (adj_a[cur] | adj_b[cur]) & active:
                        if nb not in visited:
                            visited.add(nb)
                            stack.append(nb)
                if len(comp) < 2 or len(comp) > 12:
                    continue
                min_x = min(local_open[k][1][0] for k in comp)
                min_y = min(local_open[k][1][1] for k in comp)
                max_x = max(local_open[k][1][2] for k in comp)
                max_y = max(local_open[k][1][3] for k in comp)
                w = max_x - min_x
                h = max_y - min_y
                if (
                    6.0 <= w <= 45.0
                    and 6.0 <= h <= 42.0
                    and (min_x - 4.0) <= tx <= (max_x + 4.0)
                    and (min_y - 4.0) <= ty <= (max_y + 4.0)
                ):
                    boxes.append((min_x, min_y, max_x, max_y))
                    break
        if boxes:
            result[page] = tuple(boxes)
    return result


def _component_touches_keynote_bubble(
    component: Sequence[PdfVectorPathObservation],
    bubble_boxes: Sequence[tuple[float, float, float, float]],
    *,
    tolerance_pt: float,
) -> bool:
    if not bubble_boxes:
        return False
    pad = tolerance_pt + 1.5
    for vector in component:
        if not vector.points_pt:
            continue
        for px, py in (vector.points_pt[0], vector.points_pt[-1]):
            for min_x, min_y, max_x, max_y in bubble_boxes:
                if (min_x - pad) <= px <= (max_x + pad) and (min_y - pad) <= py <= (max_y + pad):
                    return True
    return False


def _is_keynote_callout_cycle(
    component: Sequence[PdfVectorPathObservation],
    enclosing: PdfVectorPathObservation,
    texts: Sequence[PdfTextObservation],
) -> bool:
    """Return True when an enclosing cycle is a small keynote bubble around a number."""
    page = enclosing.page
    is_single_loop = enclosing.closed or (
        len(enclosing.points_pt) >= 4
        and _distance_pt(
            enclosing.points_pt[0][0],
            enclosing.points_pt[0][1],
            enclosing.points_pt[-1][0],
            enclosing.points_pt[-1][1],
        )
        <= 1.0
    )
    if is_single_loop:
        pts = list(enclosing.points_pt)
        n_segs = len(pts)
    else:
        pts_set = set(enclosing.points_pt)
        seg_ids = {enclosing.element_id}
        short_vecs = [
            v
            for v in component
            if v.page == page
            and len(v.points_pt) == 2
            and _distance_pt(
                v.points_pt[0][0],
                v.points_pt[0][1],
                v.points_pt[1][0],
                v.points_pt[1][1],
            )
            <= 28.0
        ]
        for _ in range(3):
            added = False
            for ov in short_vecs:
                if ov.element_id in seg_ids:
                    continue
                p0, p1 = ov.points_pt[0], ov.points_pt[1]
                if any(
                    abs(p0[0] - qx) <= 2.0 and abs(p0[1] - qy) <= 2.0
                    for qx, qy in pts_set
                ) or any(
                    abs(p1[0] - qx) <= 2.0 and abs(p1[1] - qy) <= 2.0
                    for qx, qy in pts_set
                ):
                    seg_ids.add(ov.element_id)
                    pts_set.add(p0)
                    pts_set.add(p1)
                    added = True
            if not added:
                break
        pts = list(pts_set)
        n_segs = len(seg_ids)
    if n_segs < 3 or (not is_single_loop and n_segs > 10) or not pts:
        return False
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    width = max(xs) - min(xs)
    height = max(ys) - min(ys)
    if width < 6.0 or height < 6.0 or width > 42.0 or height > 42.0:
        return False
    min_x, max_x = min(xs) - 4.0, max(xs) + 4.0
    min_y, max_y = min(ys) - 4.0, max(ys) + 4.0
    return any(
        obs.page == page
        and min_x <= obs.x_pt <= max_x
        and min_y <= obs.y_pt <= max_y
        and _KEYNOTE_NUMBER_RE.fullmatch(obs.text.strip()) is not None
        for obs in texts
    )


def _right_title_block_x_by_page(
    document: PdfElectricalDocument,
    texts: Sequence[PdfTextObservation],
    recognized_panels: Iterable[str],
    page_numbers: Iterable[int],
) -> dict[int, float]:
    """Return right-edge title-block X cutoff per page when corroborated by title-block cues."""
    from .sheet_selection import TITLE_BLOCK_BAND_FRACTION, _title_block_band

    panel_set = set(recognized_panels)
    cutoffs: dict[int, float] = {}
    texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for obs in texts:
        texts_by_page.setdefault(obs.page, []).append(obs)
    for page in page_numbers:
        page_texts = texts_by_page.get(page, ())
        if not page_texts:
            continue
        min_x, _min_y, max_x, _max_y = _title_block_band(document, page, page_texts)
        width = max_x - min_x
        if width < 1000.0:
            continue
        right_x = max_x - TITLE_BLOCK_BAND_FRACTION * width
        cue_xs = [
            obs.x_pt
            for obs in page_texts
            if obs.x_pt >= right_x and _TITLE_BLOCK_ARROW_EXCLUSION_CUE_RE.search(obs.text)
        ]
        if len(cue_xs) < 2:
            continue
        tb_left_x = max(right_x, min(cue_xs) - 20.0)
        if panel_set and any(
            obs.x_pt >= tb_left_x
            and _match_concatenated_homerun_tags(obs.text, panel_set) is not None
            or (
                obs.x_pt >= tb_left_x
                and (m := _HOMERUN_TAG_RE.search(obs.text)) is not None
                and _normalize_tag(m.group("panel")) in panel_set
            )
            for obs in page_texts
        ):
            continue
        cutoffs[page] = tb_left_x
    return cutoffs
_WRAPPED_REF_ABOVE_RE = re.compile(
    r"(?:^(?:REFER\s+TO|SEE|PER)\b|\b(?:REFER\s+TO|SEE|PER)\s*$)",
    re.IGNORECASE,
)


def _is_non_schedule_heading_context(
    heading: PdfTextObservation,
    page_texts: Sequence[PdfTextObservation],
) -> bool:
    """Return True when a schedule-like heading sits in a wrapped reference note or title block."""
    max_line_gap = max(32.0, (heading.font_size_pt or 12.0) * 2.5)
    for other in page_texts:
        if other.element_id == heading.element_id or other.page != heading.page:
            continue
        dx = abs(other.x_pt - heading.x_pt)
        dy_above = other.y_pt - heading.y_pt
        if 0.0 < dy_above <= max_line_gap and dx <= 120.0:
            other_norm = _normalize_legend_alias(other.text)
            if _WRAPPED_REF_ABOVE_RE.search(other_norm):
                return True
        if dx <= 220.0 and abs(other.y_pt - heading.y_pt) <= 120.0:
            if _TITLE_BLOCK_CUE_RE.search(other.text):
                return True
    return False


def _lighting_legend_vertical_span_pt(
    heading: PdfTextObservation,
    *,
    texts: Sequence[PdfTextObservation],
    excluded_text_ids: set[str],
) -> float:
    """Extend vertical span past the base window while contiguous legend rows continue."""
    column_rows = sorted(
        (
            obs
            for obs in texts
            if obs.page == heading.page
            and obs.element_id != heading.element_id
            and obs.element_id not in excluded_text_ids
            and 0.0 < heading.y_pt - obs.y_pt <= _LIGHTING_LEGEND_MAX_VERTICAL_SPAN_PT
            and -40.0 <= obs.x_pt - heading.x_pt <= _LIGHTING_LEGEND_DESCRIPTION_SPAN_PT
        ),
        key=lambda item: -item.y_pt,
    )
    cursor_y = heading.y_pt
    for obs in column_rows:
        obs_words = set(_normalize_legend_alias(obs.text).split())
        if _lighting_heading_kind(obs) is not None or obs_words in (
            {"LEGEND"},
            {"GENERAL", "NOTES"},
            {"KEY", "NOTES"},
        ):
            break
        gap = cursor_y - obs.y_pt
        if gap > _LIGHTING_LEGEND_MAX_ROW_GAP_PT:
            break
        if obs.y_pt < cursor_y:
            cursor_y = obs.y_pt
    contiguous_span = heading.y_pt - cursor_y + 10.0
    return min(
        _LIGHTING_LEGEND_MAX_VERTICAL_SPAN_PT,
        max(_LIGHTING_LEGEND_VERTICAL_SPAN_PT, contiguous_span),
    )


def _lighting_schedule_header_key(value: str) -> str | None:
    normalized = _normalize_legend_alias(value)
    direct = _LIGHTING_SCHEDULE_HEADER_ALIASES.get(normalized)
    if direct is not None:
        return direct
    words = normalized.split()
    if words and words[-1] in {"NOTES", "REMARKS"} and len(words) <= 4:
        return "notes"
    return None


def _lighting_rows_from_ruled_tables(
    heading: PdfTextObservation,
    tables: Sequence[Mapping[str, Any]],
    texts: Sequence[PdfTextObservation],
) -> tuple[list[_LightingScheduleRow], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read only source-bound cells; retain ambiguity rather than reflow text."""
    parsed: list[_LightingScheduleRow] = []
    metadata: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    native = {item.element_id: item for item in texts if item.page == heading.page}

    def reject(reason: str, row_index: int | None = None) -> None:
        problem: dict[str, Any] = {
            "kind": "lighting_fixture_schedule", "page": heading.page,
            "source_element_id": heading.element_id,
            "status": "unresolved_lighting_schedule", "reason_code": reason,
        }
        if row_index is not None:
            problem["table_row_index"] = row_index
        unresolved.append(problem)

    if len(tables) != 1 or tables[0].get("reason_code"):
        reject("lighting_schedule_table_boundary_ambiguous")
        return parsed, metadata, unresolved
    table = tables[0]
    rows = table.get("rows", ())
    header_candidates = []
    for index, cells in enumerate(rows):
        normalized_cells = [
            _normalize_legend_alias(str(cell.get("text", "")))
            if cell
            else ""
            for cell in cells
        ]
        keys = [
            _lighting_schedule_header_key(raw) if raw else None
            for raw in normalized_cells
        ]
        if "description" not in keys and "TYPE" in normalized_cells:
            has_explicit_code_tag = any(
                key == "tag" and raw != "TYPE"
                for key, raw in zip(keys, normalized_cells)
            )
            if has_explicit_code_tag:
                keys = [
                    "description" if raw == "TYPE" else key
                    for key, raw in zip(keys, normalized_cells)
                ]
        if "tag" in keys and "description" in keys:
            header_candidates.append((index, keys))
    if len(header_candidates) != 1:
        reject("lighting_schedule_header_not_confirmed")
        unresolved[-1].update({
            "header_candidate_count": len(header_candidates),
            "table_element_id": table.get("element_id"),
            "bbox_pt": table.get("bbox_pt"),
        })
        return parsed, metadata, unresolved
    header_index, keys = header_candidates[0]
    known = [key for key in keys if key is not None]
    header_bands: list[tuple[int, int, list[str | None]]] = []
    if len(known) == len(set(known)):
        header_bands = [(0, len(keys), list(keys))]
    else:
        for band_count in range(2, len(keys) // 2 + 1):
            if len(keys) % band_count != 0:
                continue
            stride = len(keys) // band_count
            band = list(keys[:stride])
            band_known = [key for key in band if key is not None]
            if (
                "tag" in band
                and "description" in band
                and len(band_known) == len(set(band_known))
                and all(list(keys[b * stride:(b + 1) * stride]) == band for b in range(1, band_count))
            ):
                header_bands = [
                    (b * stride, (b + 1) * stride, band)
                    for b in range(band_count)
                ]
                break
        if not header_bands:
            reject("lighting_schedule_header_conflict")
            return parsed, metadata, unresolved

    def bound_cell(cell: Mapping[str, Any]) -> bool:
        value = " ".join(str(cell.get("text", "")).split())
        if not value:
            return True  # An observed empty cell asserts no value.
        source_ids = cell.get("source_element_ids", ())
        bbox = cell.get("bbox_pt", ())
        if not (len(bbox) == 4 and all(math.isfinite(float(v)) for v in bbox)
                and bbox[0] < bbox[2] and bbox[1] < bbox[3]):
            return False
        if len(source_ids) == 1:
            if source_ids[0] not in native:
                return False
            source = native[source_ids[0]]
            return (bbox[1] - 1 <= source.y_pt <= bbox[3] + 1
                    and value in " ".join(source.text.split()))
        if len(source_ids) >= 2:
            raw_lines = cell.get("text_lines")
            if (not isinstance(raw_lines, (list, tuple))
                    or len(raw_lines) != len(source_ids)
                    or len(set(source_ids)) != len(source_ids)):
                return False
            cleaned_lines = [" ".join(str(line).split()) for line in raw_lines]
            if any(not line for line in cleaned_lines) or (
                " ".join(cleaned_lines) != value
                and "".join("".join(line.split()) for line in cleaned_lines) != "".join(value.split())
            ):
                return False
            for line, source_id in zip(cleaned_lines, source_ids):
                if source_id not in native:
                    return False
                source = native[source_id]
                if not (bbox[1] - 1 <= source.y_pt <= bbox[3] + 1
                        and line in " ".join(source.text.split())):
                    return False
            return True
        return False

    header_cells = rows[header_index]
    if any(cell is None or not bound_cell(cell) for cell in header_cells):
        reject("lighting_schedule_cell_source_unresolved", header_index)
        return parsed, metadata, unresolved
    def _extract_tag_cell(tag_cell: Mapping[str, Any] | None, raw_tag: str) -> str | None:
        direct = _normalize_lighting_tag(raw_tag)
        if direct is not None:
            return direct
        if tag_cell is None:
            return None
        # Strip trailing parenthetical note such as "F2-EM (IN SLOT)".
        paren_idx = raw_tag.find("(")
        if paren_idx > 0 and raw_tag.endswith(")"):
            before_paren = _normalize_lighting_tag(raw_tag[:paren_idx].strip())
            if before_paren is not None:
                return before_paren
        raw_lines = tag_cell.get("text_lines")
        if isinstance(raw_lines, (list, tuple)) and len(raw_lines) >= 2:
            first_line = " ".join(str(raw_lines[0]).split())
            first_tag = _normalize_lighting_tag(first_line)
            if first_tag is not None:
                # Only accept multi-line tag + subtitle (e.g. "D5" / "WALL") when
                # trailing lines are non-tag qualifiers rather than a second tag.
                other_lines = [" ".join(str(line).split()) for line in raw_lines[1:]]
                if all(
                    _normalize_lighting_tag(line) is None
                    or line.upper() in {"WALL", "CEILING", "SURFACE", "RECESSED", "PENDANT", "SUSPENDED", "FLOOR", "POLE"}
                    for line in other_lines
                    if line
                ):
                    return first_tag
        compact_ruled = _WHITESPACE_RUN_RE.sub("", raw_tag.strip().upper())
        if (
            compact_ruled
            and compact_ruled not in _NON_LIGHTING_TAG_WORDS
            and _RULED_SCHEDULE_TAG_RE.fullmatch(compact_ruled) is not None
        ):
            return compact_ruled
        return None

    for row_index in range(header_index + 1, len(rows)):
        cells = rows[row_index]
        if not any(cell and str(cell.get("text", "")).strip() for cell in cells):
            continue
        if len(cells) != len(keys):
            reject("lighting_schedule_merged_body_cell", row_index)
            continue
        for band_start, band_end, band_keys in header_bands:
            band_cells = cells[band_start:band_end]
            if not any(cell and str(cell.get("text", "")).strip() for cell in band_cells):
                continue
            if any(cell is None for cell in band_cells):
                reject("lighting_schedule_merged_body_cell", row_index)
                continue
            if any(not bound_cell(cell) for cell in band_cells):
                reject("lighting_schedule_cell_source_unresolved", row_index)
                continue
            fields = {key: " ".join(str(cell.get("text", "")).split())
                      for key, cell in zip(band_keys, band_cells)
                      if key is not None and str(cell.get("text", "")).strip()}
            tag_cell = next(
                (cell for key, cell in zip(band_keys, band_cells) if key == "tag"),
                None,
            )
            tag = _extract_tag_cell(tag_cell, fields.get("tag", ""))
            if tag is None or not fields.get("description"):
                reject("lighting_schedule_row_not_confirmed", row_index)
                continue
            fields["tag"] = tag
            source_ids = tuple(sorted({source_id for cell in band_cells
                                       for source_id in cell.get("source_element_ids", ())}))
            evidence = tuple({**dict(cell), "field": key}
                             for key, cell in zip(band_keys, band_cells) if key is not None)
            parsed.append(_LightingScheduleRow(
                page=heading.page, tag=tag, fields=dict(sorted(fields.items())),
                source_element_ids=source_ids,
                source_texts=tuple(native[source_id].text for source_id in source_ids),
                cell_evidence=evidence,
            ))
    metadata.append({
        "page": heading.page, "method": "lighting-fixture-schedule-ruled-cells",
        "heading_element_id": heading.element_id, "heading_text": heading.text,
        "table_element_id": table.get("element_id"),
        "bbox_pt": table.get("bbox_pt"),
        "header_element_ids": sorted({source_id for cell in header_cells
                                      for source_id in cell.get("source_element_ids", ())}),
        "row_count": len(parsed),
    })
    return parsed, metadata, unresolved


def _detect_lighting_fixture_schedules(
    texts: Sequence[PdfTextObservation],
    *, table_evidence: Sequence[Mapping[str, Any]] = (),
) -> tuple[
    dict[tuple[int, str], _LightingScheduleRow],
    set[str],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for observation in texts:
        texts_by_page.setdefault(observation.page, []).append(observation)
    headings = sorted(
        (
            observation
            for observation in texts
            if _lighting_heading_kind(observation) == "fixture_schedule"
            and not _is_non_schedule_heading_context(
                observation, texts_by_page.get(observation.page, ())
            )
        ),
        key=lambda item: (item.page, -item.y_pt, item.x_pt, item.element_id),
    )
    claimed_text_ids = {heading.element_id for heading in headings}
    rows_by_key: dict[tuple[int, str], list[_LightingScheduleRow]] = {}
    schedule_metadata: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []

    for heading in headings:
        tables = [table for table in table_evidence
                  if table.get("heading_element_id") == heading.element_id]
        if tables:
            claimed_before_table = set(claimed_text_ids)
            # Even unresolved table cells remain schedule evidence, never field
            # labels that can independently promote the table's own geometry.
            page_text_ids = {item.element_id for item in texts
                             if item.page == heading.page}
            claimed_text_ids.update(
                source_id for table in tables for cells in table.get("rows", ())
                for cell in cells if cell
                for source_id in cell.get("source_element_ids", ())
                if source_id in page_text_ids
            )
            parsed_rows, metadata, problems = _lighting_rows_from_ruled_tables(
                heading, tables, texts,
            )
            unresolved.extend(problems)
            schedule_metadata.extend(metadata)
            for row in parsed_rows:
                rows_by_key.setdefault((row.page, row.tag), []).append(row)
                claimed_text_ids.update(row.source_element_ids)
            independent_columns_possible = (
                len(tables) == 1 and len(problems) == 1
                and problems[0].get("header_candidate_count") == 0
            )
            if not independent_columns_possible:
                # Confirmed/ambiguous schedule headers and malformed body
                # cells must never fall back to guessed columns.
                continue
            # Zero confirmed cell-header rows do not invalidate independent
            # native column observations, even inside an enclosing page frame.
            # Retain the frame diagnostic; the legacy parser does not split
            # merged callbacks or attach derived cells.
            claimed_text_ids = claimed_before_table
        header_candidates = [
            observation
            for observation in texts
            if observation.page == heading.page
            and observation.element_id not in claimed_text_ids
            and 0.0 < heading.y_pt - observation.y_pt <= _LIGHTING_HEADER_MAX_GAP_PT
            and _lighting_schedule_header_key(observation.text) is not None
        ]
        header_groups: list[list[PdfTextObservation]] = []
        for candidate in sorted(
            header_candidates,
            key=lambda item: (-item.y_pt, item.x_pt, item.element_id),
        ):
            group = next(
                (
                    item
                    for item in header_groups
                    if abs(item[0].y_pt - candidate.y_pt)
                    <= _LIGHTING_HEADER_Y_TOLERANCE_PT
                ),
                None,
            )
            if group is None:
                group = []
                header_groups.append(group)
            group.append(candidate)

        valid_header_groups = []
        for group in header_groups:
            keys = {
                _lighting_schedule_header_key(observation.text)
                for observation in group
            }
            if "tag" in keys and len(keys - {None, "tag"}) >= 1:
                valid_header_groups.append(group)
        if not valid_header_groups:
            unresolved.append(
                {
                    "kind": "lighting_fixture_schedule",
                    "page": heading.page,
                    "source_element_id": heading.element_id,
                    "source_text": heading.text,
                    "status": "unresolved_lighting_schedule",
                    "reason_code": "lighting_schedule_header_not_confirmed",
                    "reason": (
                        "lighting fixture schedule heading is present but a tag/type "
                        "column plus a descriptive column was not confirmed"
                    ),
                }
            )
            continue

        header_group = min(
            valid_header_groups,
            key=lambda group: (
                heading.y_pt - max(item.y_pt for item in group),
                -len(group),
                tuple(item.element_id for item in group),
            ),
        )
        headers: dict[str, PdfTextObservation] = {}
        for observation in sorted(
            header_group,
            key=lambda item: (item.x_pt, item.element_id),
        ):
            key = _lighting_schedule_header_key(observation.text)
            if key is not None and key not in headers:
                headers[key] = observation
        claimed_text_ids.update(item.element_id for item in header_group)

        tag_header = headers["tag"]
        header_y = sum(item.y_pt for item in header_group) / len(header_group)
        ordered_headers = sorted(headers.items(), key=lambda item: item[1].x_pt)
        min_x = ordered_headers[0][1].x_pt - 24.0
        max_x = ordered_headers[-1][1].x_pt + 160.0

        tag_cells = [
            observation
            for observation in texts
            if observation.page == heading.page
            and observation.element_id not in claimed_text_ids
            and 0.0 < header_y - observation.y_pt <= _LIGHTING_SCHEDULE_VERTICAL_SPAN_PT
            and abs(observation.x_pt - tag_header.x_pt) <= 42.0
            and min_x <= observation.x_pt <= max_x
            and _normalize_lighting_tag(observation.text) is not None
        ]
        parsed_rows: list[_LightingScheduleRow] = []
        for tag_cell in sorted(
            tag_cells,
            key=lambda item: (-item.y_pt, item.x_pt, item.element_id),
        ):
            tag = _normalize_lighting_tag(tag_cell.text)
            assert tag is not None
            row_cells = [
                observation
                for observation in texts
                if observation.page == heading.page
                and min_x <= observation.x_pt <= max_x
                and abs(observation.y_pt - tag_cell.y_pt)
                <= _LIGHTING_ROW_Y_TOLERANCE_PT
                and observation.element_id not in claimed_text_ids
            ]
            if tag_cell not in row_cells:
                row_cells.append(tag_cell)
            fields: dict[str, str] = {"tag": tag}
            source_ids: list[str] = []
            source_texts: list[str] = []
            for cell in sorted(row_cells, key=lambda item: (item.x_pt, item.element_id)):
                nearest_key, nearest_header = min(
                    ordered_headers,
                    key=lambda item: abs(cell.x_pt - item[1].x_pt),
                )
                if nearest_key == "tag":
                    cell_tag = _normalize_lighting_tag(cell.text)
                    if cell_tag != tag:
                        continue
                    value = tag
                else:
                    value = " ".join(cell.text.split())
                    if not value:
                        continue
                if nearest_key in fields and fields[nearest_key] != value:
                    continue
                fields[nearest_key] = value
                source_ids.append(cell.element_id)
                source_texts.append(cell.text)

            if len(fields) <= 1:
                continue
            row = _LightingScheduleRow(
                page=heading.page,
                tag=tag,
                fields=dict(sorted(fields.items())),
                source_element_ids=tuple(sorted(set(source_ids))),
                source_texts=tuple(source_texts),
            )
            parsed_rows.append(row)
            claimed_text_ids.update(row.source_element_ids)

        for row in parsed_rows:
            rows_by_key.setdefault((row.page, row.tag), []).append(row)
        schedule_metadata.append(
            {
                "page": heading.page,
                "method": "lighting-fixture-schedule-text-columns",
                "heading_element_id": heading.element_id,
                "heading_text": heading.text,
                "header_element_ids": sorted(
                    item.element_id for item in header_group
                ),
                "columns": [
                    {
                        "field": key,
                        "source_text": observation.text,
                        "x_pt": observation.x_pt,
                    }
                    for key, observation in ordered_headers
                ],
                "row_count": len(parsed_rows),
            }
        )

    resolved: dict[tuple[int, str], _LightingScheduleRow] = {}
    for key, rows in sorted(rows_by_key.items()):
        unique_payloads = {
            tuple(sorted(row.fields.items()))
            for row in rows
        }
        if len(unique_payloads) != 1:
            page, tag = key
            unresolved.append(
                {
                    "kind": "lighting_fixture_schedule",
                    "page": page,
                    "source_element_id": min(
                        source_id
                        for row in rows
                        for source_id in row.source_element_ids
                    ),
                    "fixture_tag": tag,
                    "status": "unresolved_lighting_schedule",
                    "reason_code": "lighting_schedule_tag_conflict",
                    "reason": (
                        "fixture schedule contains conflicting rows for the same tag"
                    ),
                    "candidate_rows": [
                        dict(row.fields)
                        for row in sorted(
                            rows,
                            key=lambda item: (
                                item.page,
                                item.source_element_ids,
                            ),
                        )
                    ],
                }
            )
            continue
        first = sorted(
            rows,
            key=lambda item: (item.source_element_ids, item.source_texts),
        )[0]
        # Repeated identical rows agree semantically, but every observed source
        # remains evidence. Conflicting rows above never resolve by ordering.
        cells = {str(cell["element_id"]): cell
                 for row in rows for cell in row.cell_evidence}
        resolved[key] = replace(
            first,
            source_element_ids=tuple(sorted({source_id for row in rows
                                             for source_id in row.source_element_ids})),
            source_texts=tuple(sorted({text for row in rows for text in row.source_texts})),
            cell_evidence=tuple(cells[cell_id] for cell_id in sorted(cells)),
        )

    return resolved, claimed_text_ids, unresolved, schedule_metadata


def _lighting_legend_label_columns(
    labels: Sequence[PdfTextObservation],
) -> tuple[tuple[PdfTextObservation, ...], ...]:
    """Group legend labels into x-aligned table columns."""
    columns: list[list[PdfTextObservation]] = []
    for label in sorted(
        labels,
        key=lambda item: (item.x_pt, -item.y_pt, item.element_id),
    ):
        column = next(
            (
                column
                for column in columns
                if abs(label.x_pt - column[0].x_pt)
                <= _LIGHTING_LEGEND_LABEL_COLUMN_TOLERANCE_PT
            ),
            None,
        )
        if column is None:
            columns.append([label])
        else:
            column.append(label)
    return tuple(
        tuple(
            sorted(
                column,
                key=lambda item: (-item.y_pt, item.x_pt, item.element_id),
            )
        )
        for column in columns
    )


def _lighting_legend_row_grid(
    labels: Sequence[PdfTextObservation],
) -> tuple[float, ...]:
    """Collapse legend-label y positions into descending table row bands."""
    rows: list[float] = []
    for y in sorted({label.y_pt for label in labels}, reverse=True):
        if not rows or rows[-1] - y > _LIGHTING_LEGEND_ROW_GRID_TOLERANCE_PT:
            rows.append(y)
    return tuple(rows)


def _lighting_legend_column_grid_rows(
    column: Sequence[PdfTextObservation],
    row_grid: Sequence[float],
) -> list[int] | None:
    """Row index per label, or None when the column is not pure table rows.

    Pure means every label continues the grid and no two labels share a
    row: a column with an off-grid or doubled-up member is not legend
    structure even though some of its rows line up.
    """
    assignments: list[int] = []
    for label in column:
        index = next(
            (
                index
                for index, row_y in enumerate(row_grid)
                if abs(label.y_pt - row_y)
                <= _LIGHTING_LEGEND_ROW_GRID_TOLERANCE_PT
            ),
            None,
        )
        if index is None:
            return None
        assignments.append(index)
    if len(set(assignments)) != len(assignments):
        return None
    return assignments


def _lighting_legend_row_description_text(
    label: PdfTextObservation,
    *,
    texts: Sequence[PdfTextObservation],
) -> PdfTextObservation | None:
    """Nearest non-tag text on a legend label's baseline to its right.

    Legend rows carry descriptions such as ``DIMMER SWITCH``; a tagged
    field fixture's label has nothing but other tags beside it.
    """
    return min(
        (
            observation
            for observation in texts
            if observation.page == label.page
            and observation.element_id != label.element_id
            and abs(observation.y_pt - label.y_pt) <= _LIGHTING_ROW_Y_TOLERANCE_PT
            and label.x_pt
            < observation.x_pt
            <= label.x_pt + _LIGHTING_LEGEND_DESCRIPTION_SPAN_PT
            and _normalize_lighting_tag(observation.text) is None
        ),
        key=lambda observation: (observation.x_pt, observation.element_id),
        default=None,
    )


def _lighting_legend_row_has_description(
    label: PdfTextObservation,
    *,
    texts: Sequence[PdfTextObservation],
) -> bool:
    """Whether a legend row carries description text on its baseline."""
    return _lighting_legend_row_description_text(label, texts=texts) is not None


def _estimated_text_width_pt(observation: PdfTextObservation) -> float:
    """Character-count width estimate at the observation's own font size.

    The 0.6 em convention is deliberately the same one the description-edge
    estimate uses. Narrow CAD fonts (RomanS and condensed faces, about
    0.45 em) print about a third shorter than this estimate, which is why
    the estimated edge serves only as the far-column *upper* bound and
    never as the lower one.
    """
    font_size = float(observation.font_size_pt or 8.0)
    return len(observation.text) * font_size * 0.6


def _lighting_legend_row_description_edge(
    label: PdfTextObservation,
    *,
    texts: Sequence[PdfTextObservation],
) -> float:
    """Estimated right edge of a legend row's printed description.

    Character-count estimate at the description's own font size; the
    estimate may legitimately run past the evidence search span, which is
    what lets a legend printed with long descriptions admit the column
    beside it. A row with no description at all is assumed to occupy the
    full description span, so an undescribed heading column still bounds
    how far the next printed column can sit.
    """
    description = _lighting_legend_row_description_text(label, texts=texts)
    if description is None:
        return label.x_pt + _LIGHTING_LEGEND_DESCRIPTION_SPAN_PT
    return description.x_pt + _estimated_text_width_pt(description)


def _detect_lighting_legend_entries(
    *,
    texts: Sequence[PdfTextObservation],
    clusters: Sequence[_VectorCluster],
    excluded_text_ids: set[str],
) -> tuple[
    dict[int, tuple[_LightingLegendEntry, ...]],
    set[tuple[int, str]],
    set[str],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    headings = sorted(
        (
            observation
            for observation in texts
            if _lighting_heading_kind(observation) == "lighting_legend"
        ),
        key=lambda item: (item.page, -item.y_pt, item.x_pt, item.element_id),
    )
    # Keep mixed RCP legend headings available to the general
    # symbol legend matcher so pictorial rows (e.g., exit signs, untagged
    # fixtures) are still recognized alongside tagged lighting rows.
    claimed_text_ids = {
        heading.element_id
        for heading in headings
        if _lighting_heading_kind(heading, allow_rcp_legend=False) == "lighting_legend"
    }
    prototype_keys: set[tuple[int, str]] = set()
    unresolved: list[dict[str, Any]] = []
    region_metadata: list[dict[str, Any]] = []
    entries_by_page: dict[int, list[_LightingLegendEntry]] = {}

    for heading in headings:
        vertical_span_pt = _lighting_legend_vertical_span_pt(
            heading,
            texts=texts,
            excluded_text_ids=excluded_text_ids,
        )
        band_labels = [
            observation
            for observation in texts
            if observation.page == heading.page
            and observation.element_id not in excluded_text_ids
            and observation.element_id != heading.element_id
            and 0.0 < heading.y_pt - observation.y_pt <= vertical_span_pt
            and _normalize_lighting_tag(observation.text) is not None
        ]
        # Legend rows are read as table structure, not as raw distance from
        # the heading: the heading's own column anchors the table's row
        # grid, and a further printed column joins the same table only when
        # all three of these hold, so no one signal admits a column alone:
        #   contiguity - it starts right of the table's own tags (the
        #     admitted labels' max x plus one label width) and within about
        #     one inch past where the admitted table's printed descriptions
        #     are estimated to end, never anywhere on the sheet;
        #   table purity - every one of its labels continues the grid, each
        #     on a distinct row (a field-fixture run usually has off-grid
        #     or doubled-up members);
        #   row evidence - every row carries description text to the right,
        #     the way a printed legend row does and a bare field tag does
        #     not.
        heading_column_labels = [
            observation
            for observation in band_labels
            if abs(observation.x_pt - heading.x_pt)
            <= _LIGHTING_LEGEND_HEADING_COLUMN_SPAN_PT
        ]
        row_grid = _lighting_legend_row_grid(heading_column_labels)
        heading_label_ids = {label.element_id for label in heading_column_labels}
        candidate_labels: list[PdfTextObservation] = list(heading_column_labels)
        pending_columns: list[tuple[PdfTextObservation, ...]] = []
        # A column straddling the heading span is admitted whole, so its
        # labels anchor contiguity for the next column out.
        for column in _lighting_legend_label_columns(band_labels):
            if any(
                abs(label.x_pt - heading.x_pt)
                <= _LIGHTING_LEGEND_HEADING_COLUMN_SPAN_PT
                for label in column
            ):
                candidate_labels.extend(
                    label
                    for label in column
                    if label.element_id not in heading_label_ids
                )
            else:
                pending_columns.append(column)
        admitted_labels = list(candidate_labels)
        # The lower contiguity bound is printed geometry -- the table's own
        # tag column -- not the estimated description edge. Narrow CAD fonts
        # (RomanS and condensed faces, about 0.45 em) run the 0.6 em edge
        # estimate about a third long, and a real column 2 that starts just
        # past the printed description would sit left of that inflated
        # estimate and be rejected. The estimated edge keeps only the upper
        # bound, where overestimating costs nothing.
        table_tag_right_edge = max(
            (
                label.x_pt + _estimated_text_width_pt(label)
                for label in admitted_labels
            ),
            default=math.inf,
        )
        table_description_edge = max(
            (
                _lighting_legend_row_description_edge(label, texts=texts)
                for label in admitted_labels
            ),
            default=math.inf,
        )
        # Chained expansion admits multi-column legends column by column;
        # a rejected column never anchors anything farther out.
        progressed = True
        while progressed and pending_columns:
            progressed = False
            remaining: list[tuple[PdfTextObservation, ...]] = []
            for column in pending_columns:
                column_x = min(label.x_pt for label in column)
                if column_x <= table_tag_right_edge:
                    # Starts inside the table's own tag column. The bound
                    # only grows, so this column never becomes the next one.
                    continue
                if (
                    column_x
                    > table_description_edge + _LIGHTING_LEGEND_COLUMN_GAP_PT
                ):
                    # Well past the printed text; re-tested if a nearer
                    # admission extends the edge outward.
                    remaining.append(column)
                    continue
                grid_rows = _lighting_legend_column_grid_rows(column, row_grid)
                if (
                    grid_rows is None
                    or len(column) < 2
                    or not all(
                        _lighting_legend_row_has_description(
                            label,
                            texts=texts,
                        )
                        for label in column
                    )
                ):
                    continue
                candidate_labels.extend(column)
                admitted_labels.extend(column)
                table_description_edge = max(
                    table_description_edge,
                    *(
                        _lighting_legend_row_description_edge(
                            label,
                            texts=texts,
                        )
                        for label in column
                    ),
                )
                table_tag_right_edge = max(
                    table_tag_right_edge,
                    *(
                        label.x_pt + _estimated_text_width_pt(label)
                        for label in column
                    ),
                )
                progressed = True
            pending_columns = remaining
        local_entries: list[_LightingLegendEntry] = []
        used_keys: set[tuple[int, str]] = set()
        for label in sorted(
            candidate_labels,
            key=lambda item: (-item.y_pt, item.x_pt, item.element_id),
        ):
            tag = _normalize_lighting_tag(label.text)
            assert tag is not None
            nearby = [
                cluster
                for cluster in clusters
                if cluster.page == heading.page
                and (cluster.page, cluster.geometry_key) not in used_keys
                and abs(cluster.center_pt[1] - label.y_pt)
                <= _LIGHTING_LEGEND_ROW_GLYPH_Y_TOLERANCE_PT
                and _distance_pt(
                    cluster.center_pt[0],
                    cluster.center_pt[1],
                    label.x_pt,
                    label.y_pt,
                )
                <= _LIGHTING_TAG_CLUSTER_RADIUS_PT + 18.0
            ]
            nearby.sort(
                key=lambda cluster: (
                    _distance_pt(
                        cluster.center_pt[0],
                        cluster.center_pt[1],
                        label.x_pt,
                        label.y_pt,
                    ),
                    cluster.geometry_key,
                )
            )
            if not nearby:
                continue
            if (
                len(nearby) > 1
                and _distance_pt(
                    nearby[1].center_pt[0],
                    nearby[1].center_pt[1],
                    label.x_pt,
                    label.y_pt,
                )
                - _distance_pt(
                    nearby[0].center_pt[0],
                    nearby[0].center_pt[1],
                    label.x_pt,
                    label.y_pt,
                )
                < _LIGHTING_TAG_ASSOCIATION_MARGIN_PT
            ):
                unresolved.append(
                    {
                        "kind": "lighting_legend_tag",
                        "page": label.page,
                        "source_element_id": label.element_id,
                        "source_text": label.text,
                        "fixture_tag": tag,
                        "status": "unresolved_lighting_legend",
                        "reason_code": "lighting_legend_tag_geometry_ambiguous",
                        "reason": (
                            "lighting legend tag is equally close to more than one "
                            "glyph prototype"
                        ),
                    }
                )
                claimed_text_ids.add(label.element_id)
                continue
            cluster = nearby[0]
            used_keys.add((cluster.page, cluster.geometry_key))
            local_entries.append(
                _LightingLegendEntry(
                    page=heading.page,
                    tag=tag,
                    prototype=cluster,
                    label=label,
                    heading=heading,
                    confidence=0.99,
                )
            )

        # A heading plus one coincidental letter is too weak to establish a
        # lighting legend. Two tagged rows make the path distinct from room
        # labels and ordinary drafting notes.
        if len(local_entries) < 2:
            if candidate_labels:
                unresolved.append(
                    {
                        "kind": "lighting_legend",
                        "page": heading.page,
                        "source_element_id": heading.element_id,
                        "source_text": heading.text,
                        "status": "unresolved_lighting_legend",
                        "reason_code": "lighting_legend_structure_not_confirmed",
                        "reason": (
                            "lighting legend heading did not contain at least two "
                            "unambiguous tag-to-glyph rows"
                        ),
                    }
                )
            continue

        entries_by_page.setdefault(heading.page, []).extend(local_entries)
        for entry in local_entries:
            prototype_keys.add((entry.page, entry.prototype.geometry_key))
            claimed_text_ids.add(entry.label.element_id)
        region_metadata.append(
            {
                "page": heading.page,
                "method": "lighting-letter-tag-legend",
                "heading_element_id": heading.element_id,
                "heading_text": heading.text,
                "row_count": len(local_entries),
                "tags": sorted({entry.tag for entry in local_entries}),
            }
        )

    return (
        {
            page: tuple(
                sorted(
                    entries,
                    key=lambda entry: (
                        entry.tag,
                        entry.label.element_id,
                        entry.prototype.geometry_key,
                    ),
                )
            )
            for page, entries in sorted(entries_by_page.items())
        },
        prototype_keys,
        claimed_text_ids,
        unresolved,
        region_metadata,
    )


def _cluster_shape_class(cluster: _VectorCluster) -> str:
    """Round versus polygonal glyph class from the boundary cloud.

    Arc-length-uniform boundary sampling keeps the ratio of extreme
    centroid distances stable, so circles (and near-circular polygons such
    as octagons) separate from shapes whose corners stick out, like squares
    and triangles. Classification is rotation- and scale-invariant.
    """
    cloud = _resampled_point_cloud(cluster)
    if len(cloud) < 2:
        return "polygonal"
    count = len(cloud)
    mean_x = sum(x for x, _ in cloud) / count
    mean_y = sum(y for _, y in cloud) / count
    radii = [math.hypot(x - mean_x, y - mean_y) for x, y in cloud]
    min_radius = min(radii)
    if min_radius <= 1e-9:
        return "polygonal"
    if max(radii) <= _LIGHTING_SHAPE_CLASS_ROUND_MAX_RADIAL_RANGE * min_radius:
        return "round"
    return "polygonal"


def _lighting_shape_class_guard(
    score: float,
    *,
    candidate_class: str,
    prototype: _VectorCluster,
) -> tuple[float, dict[str, Any] | None]:
    """Cap a cross-class score below the confirm minimum.

    A square next to an `A` tag scores about 0.567 against a circle legend
    row, barely over the match minimum; the round-versus-polygonal class
    disagreement may only confirm at the strong-score bar instead.
    """
    if score >= _LIGHTING_SHAPE_CLASS_STRONG_SCORE:
        return score, None
    prototype_class = _cluster_shape_class(prototype)
    if prototype_class == candidate_class:
        return score, None
    return (
        round(min(score, _LIGHTING_GLYPH_CONFIRM_SCORE - 0.01), 6),
        {
            "candidate_shape_class": candidate_class,
            "prototype_shape_class": prototype_class,
            "raw_shape_score": score,
            "shape_class_strong_score": _LIGHTING_SHAPE_CLASS_STRONG_SCORE,
        },
    )



def _is_boxed_lighting_tag_prototype(entry: _LightingLegendEntry) -> bool:
    """Return True when a lighting legend entry's prototype is a callout box enclosing its tag."""
    if _cluster_shape_class(entry.prototype) != "polygonal":
        return False
    x0, y0, x1, y1 = entry.prototype.bbox_pt
    width = x1 - x0
    height = y1 - y0
    if not (5.0 <= width <= _GLYPH_PATH_MAX_EXTENT_PT and 5.0 <= height <= _GLYPH_PATH_MAX_EXTENT_PT):
        return False
    return (
        x0 - 2.0 <= entry.label.x_pt <= x1 + 2.0
        and y0 - 2.0 <= entry.label.y_pt <= y1 + 2.0
    )


def _index_callout_box_vectors(
    vectors: Sequence[PdfVectorPathObservation],
    *,
    pages: set[int],
    excluded_vector_ids: set[str],
) -> dict[
    int,
    tuple[
        list[tuple[float, float, float, float, PdfVectorPathObservation]],
        list[tuple[float, float, float, PdfVectorPathObservation]],
        list[tuple[float, float, float, PdfVectorPathObservation]],
    ],
]:
    """Index small closed axis-aligned rectangles and 2-point axis-aligned segments per page."""
    by_page: dict[
        int,
        tuple[
            list[tuple[float, float, float, float, PdfVectorPathObservation]],
            list[tuple[float, float, float, PdfVectorPathObservation]],
            list[tuple[float, float, float, PdfVectorPathObservation]],
        ],
    ] = {}
    for vector in vectors:
        if vector.page not in pages or vector.element_id in excluded_vector_ids:
            continue
        x0, y0, x1, y1 = _vector_bbox(vector)
        width = x1 - x0
        height = y1 - y0
        if width > _GLYPH_PATH_MAX_EXTENT_PT or height > _GLYPH_PATH_MAX_EXTENT_PT:
            continue
        closed_rects, h_segs, v_segs = by_page.setdefault(vector.page, ([], [], []))
        if len(vector.points_pt) == 2:
            if height <= 0.5 and width >= 5.0:
                h_segs.append((y0, x0, x1, vector))
            elif width <= 0.5 and height >= 5.0:
                v_segs.append((x0, y0, y1, vector))
        elif vector.closed and width >= 5.0 and height >= 5.0:
            closed_rects.append((x0, y0, x1, y1, vector))
    return by_page


def _enclosing_callout_box_cluster(
    observation: PdfTextObservation,
    *,
    prototype: _VectorCluster,
    page_index: tuple[
        list[tuple[float, float, float, float, PdfVectorPathObservation]],
        list[tuple[float, float, float, PdfVectorPathObservation]],
        list[tuple[float, float, float, PdfVectorPathObservation]],
    ] | None,
) -> _VectorCluster | None:
    """Recover a small axis-aligned callout box directly enclosing a boxed lighting tag.

    On reflected ceiling plans where boxed fixture tags sit directly on top of
    ceiling-grid or luminaire linework, bbox-overlap clustering can fuse the
    tag box into the larger surrounding fixture or grid and drop or distort it.
    This helper only runs when the sheet's own lighting legend defines a
    boxed-tag prototype for that tag, and returns the exact source rectangle
    vectors so downstream shape scoring still verifies the match.
    """
    if page_index is None:
        return None
    px0, py0, px1, py1 = prototype.bbox_pt
    proto_w = px1 - px0
    proto_h = py1 - py0
    if proto_w <= 0.0 or proto_h <= 0.0:
        return None
    min_w, max_w = proto_w * 0.5, min(_GLYPH_PATH_MAX_EXTENT_PT, proto_w * 2.0)
    min_h, max_h = proto_h * 0.5, min(_GLYPH_PATH_MAX_EXTENT_PT, proto_h * 2.0)
    tx, ty = observation.x_pt, observation.y_pt
    closed_rects, h_segs, v_segs = page_index

    candidates: list[tuple[float, tuple[PdfVectorPathObservation, ...]]] = []
    for x0, y0, x1, y1, vector in closed_rects:
        w = x1 - x0
        h = y1 - y0
        if min_w <= w <= max_w and min_h <= h <= max_h and x0 - 2.0 <= tx <= x1 + 2.0 and y0 - 2.0 <= ty <= y1 + 2.0:
            candidates.append((w * h, (vector,)))

    cand_h = [
        seg for seg in h_segs
        if seg[1] - 3.0 <= tx <= seg[2] + 3.0
        and abs(seg[0] - ty) <= max_h + 2.0
        and min_w <= seg[2] - seg[1] <= max_w
    ]
    cand_v = [
        seg for seg in v_segs
        if seg[1] - 3.0 <= ty <= seg[2] + 3.0
        and abs(seg[0] - tx) <= max_w + 2.0
        and min_h <= seg[2] - seg[1] <= max_h
    ]
    for i in range(len(cand_h)):
        y_a, x0_a, x1_a, vec_a = cand_h[i]
        for j in range(i + 1, len(cand_h)):
            y_b, x0_b, x1_b, vec_b = cand_h[j]
            if abs(x0_a - x0_b) > 1.0 or abs(x1_a - x1_b) > 1.0:
                continue
            ylo, yhi = (y_a, y_b) if y_a <= y_b else (y_b, y_a)
            h = yhi - ylo
            w = x1_a - x0_a
            if not (min_h <= h <= max_h and ylo - 2.0 <= ty <= yhi + 2.0):
                continue
            left_v = next(
                (s[3] for s in cand_v if abs(s[0] - x0_a) <= 1.0 and abs(s[1] - ylo) <= 1.0 and abs(s[2] - yhi) <= 1.0),
                None,
            )
            if left_v is None:
                continue
            right_v = next(
                (s[3] for s in cand_v if abs(s[0] - x1_a) <= 1.0 and abs(s[1] - ylo) <= 1.0 and abs(s[2] - yhi) <= 1.0),
                None,
            )
            if right_v is None:
                continue
            candidates.append((w * h, (vec_a, vec_b, left_v, right_v)))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], tuple(v.element_id for v in item[1])))
    return _make_vector_cluster(candidates[0][1])


def _lighting_shape_support(
    cluster: _VectorCluster,
    entries: Sequence[_LightingLegendEntry],
    *,
    tag: str | None = None,
) -> tuple[_LightingLegendEntry | None, float | None, dict[str, Any] | None]:
    eligible = [
        entry
        for entry in entries
        if tag is None or entry.tag == tag
    ]
    if not eligible:
        return None, None, None
    candidate_class = _cluster_shape_class(cluster)
    ranked = []
    scores_by_prototype: dict[int, tuple[float, dict[str, Any] | None]] = {}
    for entry in eligible:
        # Schedule tags can share the exact same observed category prototype.
        # Score that object once, while retaining every semantic entry and its
        # original ranking/provenance. No approximate shape-key equivalence.
        prototype_key = id(entry.prototype)
        if prototype_key not in scores_by_prototype:
            scores_by_prototype[prototype_key] = _lighting_shape_class_guard(
                _cluster_match_score(cluster, entry.prototype),
                candidate_class=candidate_class,
                prototype=entry.prototype,
            )
        score, guard = scores_by_prototype[prototype_key]
        ranked.append((score, guard, entry))
    ranked.sort(
        key=lambda item: (
            -item[0],
            item[2].tag,
            item[2].label.element_id,
            item[2].prototype.geometry_key,
        ),
    )
    score, guard, entry = ranked[0]
    return entry, score, guard


def _is_lighting_shaped(
    cluster: _VectorCluster,
    entries: Sequence[_LightingLegendEntry],
) -> bool:
    """Whether the sheet's own lighting legend says this glyph is a fixture.

    Lighting claims only such geometry. Anything else it rejects stays
    available to the power-device path instead of vanishing into a lighting
    diagnostic.
    """
    _entry, score, _guard = _lighting_shape_support(cluster, entries)
    return score is not None and score >= _LIGHTING_GLYPH_CONFIRM_SCORE


def _lighting_legend_row_description(
    entry: _LightingLegendEntry,
    *,
    texts: Sequence[PdfTextObservation],
    clusters: Sequence[_VectorCluster],
) -> tuple[PdfTextObservation, ...]:
    """Text to the right of a legend label, up to the next legend entry.

    A multi-column legend puts the next entry's glyph, label and description
    in the same row band, so the window ends at the first other glyph or
    tag-shaped label to the right. A row never borrows a neighbouring
    column's description.
    """
    label = entry.label
    row_texts = [
        observation
        for observation in texts
        if observation.page == label.page
        and observation.element_id != label.element_id
        and abs(observation.y_pt - label.y_pt) <= _LIGHTING_ROW_Y_TOLERANCE_PT
        and observation.x_pt > label.x_pt
    ]
    end_x = min(
        [
            label.x_pt + _LIGHTING_LEGEND_DESCRIPTION_SPAN_PT,
            *(
                observation.x_pt
                for observation in row_texts
                if _normalize_lighting_tag(observation.text) is not None
            ),
            *(
                cluster.bbox_pt[0]
                for cluster in clusters
                if cluster.page == label.page
                and cluster.geometry_key != entry.prototype.geometry_key
                and abs(cluster.center_pt[1] - label.y_pt)
                <= _LIGHTING_LEGEND_ROW_GLYPH_Y_TOLERANCE_PT
                and cluster.bbox_pt[0] > label.x_pt
            ),
        ]
    )
    return tuple(
        sorted(
            (observation for observation in row_texts if observation.x_pt < end_x),
            key=lambda item: (item.x_pt, item.element_id),
        )
    )


def _lighting_schedule_attributes(row: _LightingScheduleRow) -> dict[str, Any]:
    attributes: dict[str, Any] = dict(row.fields)
    wattage = row.fields.get("wattage")
    if wattage:
        match = _WATTAGE_VALUE_RE.search(wattage)
        if match:
            attributes["wattage_w"] = float(match.group(1))
    if row.cell_evidence:
        attributes["derived_cells"] = [dict(cell) for cell in row.cell_evidence]
    attributes["source_page"] = row.page
    attributes["source_element_ids"] = list(row.source_element_ids)
    return attributes


def _recognize_lighting(
    document: PdfElectricalDocument,
    *,
    texts: Sequence[PdfTextObservation],
    vectors: Sequence[PdfVectorPathObservation],
) -> tuple[
    dict[str, _EntityCandidate],
    set[str],
    set[str],
    set[str],
    list[dict[str, Any]],
    dict[str, Any],
]:
    clusters = tuple(
        cluster
        for cluster in _glyph_clusters(document, vectors)
        if _is_glyph_cluster(cluster)
    )
    (
        schedules,
        schedule_text_ids,
        schedule_unresolved,
        schedule_metadata,
    ) = _detect_lighting_fixture_schedules(
        texts, table_evidence=tuple(
            table for page in sorted(document.page_provenance)
            for table in document.page_provenance[page].get("lighting_schedule_tables", ())
        ),
    )
    (
        legend_entries_by_page,
        prototype_keys,
        legend_text_ids,
        legend_unresolved,
        legend_metadata,
    ) = _detect_lighting_legend_entries(
        texts=texts,
        clusters=clusters,
        excluded_text_ids=set(schedule_text_ids),
    )

    from .lighting_categories import (
        detect_category_legends, bind_schedule_categories,
        category_geometry_evidence, leader_candidates,
    )
    category_entries_by_page, category_keys, category_text_ids, category_problems, category_metadata = detect_category_legends(
        texts=texts, clusters=clusters,
        excluded_text_ids=set(schedule_text_ids) | set(legend_text_ids),
    )
    prototype_keys.update(category_keys)
    legend_text_ids.update(category_text_ids)
    legend_unresolved.extend(category_problems)
    legend_metadata.extend(category_metadata)
    from .schedule_applicability import resolve_schedule_associations

    known_schedule_tags = {tag for _, tag in schedules}

    def _normalize_tag_for_schedule_association(value: str) -> str | None:
        direct = _normalize_lighting_tag(value)
        if direct is not None:
            return direct
        compact = _WHITESPACE_RUN_RE.sub("", value.strip().upper())
        return compact if compact in known_schedule_tags else None

    applicable_schedules, schedule_associations, association_unresolved = resolve_schedule_associations(
        texts=texts, schedules=schedules, metadata=schedule_metadata,
        problems=schedule_unresolved,
        excluded_text_ids=set(schedule_text_ids) | set(legend_text_ids),
        normalize_tag=_normalize_tag_for_schedule_association,
    )
    claimed_text_ids = set(schedule_text_ids) | set(legend_text_ids)
    claimed_vector_ids = {
        element_id
        for cluster in clusters
        if (cluster.page, cluster.geometry_key) in prototype_keys
        for element_id in cluster.source_element_ids
    }
    matched_vector_ids: set[str] = set()
    unresolved: list[dict[str, Any]] = [
        *schedule_unresolved,
        *legend_unresolved,
        *association_unresolved,
    ]
    candidates: dict[str, _EntityCandidate] = {}

    schedule_tags_by_page: dict[int, set[str]] = {}
    for page, tag in schedules:
        schedule_tags_by_page.setdefault(page, set()).add(tag)

    # A legend row labelled with an exact switching code is that code's switch
    # prototype only when the row's own description names a switching device.
    # A fixture schedule that defines the same string as a fixture type takes
    # precedence. A switch-code row established as neither stays out of both
    # roles instead of guessing between a strip-fixture tag and a switch.
    fixture_entries_by_page: dict[int, tuple[_LightingLegendEntry, ...]] = {}
    switch_entries_by_page: dict[int, tuple[_LightingLegendEntry, ...]] = {}
    for page, entries in legend_entries_by_page.items():
        schedule_tags = schedule_tags_by_page.get(page, set())
        fixture_entries: list[_LightingLegendEntry] = []
        switch_entries: list[_LightingLegendEntry] = []
        for entry in entries:
            if entry.tag not in _LIGHTING_SWITCH_CODES or entry.tag in schedule_tags:
                fixture_entries.append(entry)
                continue
            description = _lighting_legend_row_description(
                entry,
                texts=texts,
                clusters=clusters,
            )
            claimed_text_ids.update(item.element_id for item in description)
            words = {
                word
                for item in description
                for word in _normalize_legend_alias(item.text).split()
            }
            if words & _LIGHTING_SWITCH_DESCRIPTION_WORDS:
                switch_entries.append(entry)
                continue
            unresolved.append(
                {
                    "kind": "lighting_legend_tag",
                    "page": entry.page,
                    "source_element_id": entry.label.element_id,
                    "source_text": entry.label.text,
                    "legend_code": entry.tag,
                    "description_text": [item.text for item in description],
                    "status": "unresolved_lighting_legend",
                    "reason_code": "lighting_legend_code_role_ambiguous",
                    "reason": (
                        "legend row label is a switching code, but neither a "
                        "fixture schedule row nor the row's description "
                        "establishes whether it is a fixture type or a switch"
                    ),
                }
            )
        fixture_entries_by_page[page] = tuple(fixture_entries)
        switch_entries_by_page[page] = tuple(switch_entries)

    # Lighting tags are often defined on a separate symbol sheet. Apply the
    # same explicit-reference rule as the generic legend recognizer, while
    # keeping local prototypes authoritative and ambiguous targets unresolved.
    references, reference_misses = _resolve_explicit_legend_references(
        texts=texts,
        aliases_by_page=_legend_page_aliases(
            (), texts, legend_pages=(*legend_entries_by_page, *category_entries_by_page),
        ),
        active_legend_pages=set(legend_entries_by_page) | set(category_entries_by_page),
    )
    references_by_page: dict[int, list[_LegendReference]] = {}
    for reference in references:
        references_by_page.setdefault(reference.page, []).append(reference)
        claimed_text_ids.add(reference.source_element_id)
    misses_by_page: dict[int, list[dict[str, Any]]] = {}
    for miss in reference_misses:
        misses_by_page.setdefault(miss["page"], []).append(miss)
        claimed_text_ids.add(miss["source_element_id"])
    applied_references: dict[int, _LegendReference] = {}
    for page in sorted(set(references_by_page) | set(misses_by_page)):
        page_references = references_by_page.get(page, [])
        page_misses = misses_by_page.get(page, [])
        targets = {reference.legend_page for reference in page_references}
        if page_misses or len(targets) != 1:
            outcomes = [
                {"source_element_id": reference.source_element_id,
                 "text": reference.text, "status": "resolved",
                 "candidate_legend_pages": [reference.legend_page]}
                for reference in page_references
            ] + [
                {"source_element_id": miss["source_element_id"],
                 "text": miss["text"], "status": "ambiguous",
                 "candidate_legend_pages": miss["candidate_legend_pages"]}
                for miss in page_misses
            ]
            outcomes.sort(key=lambda item: item["source_element_id"])
            unresolved.append({
                "kind": "legend_reference", "page": page,
                "source_element_id": outcomes[0]["source_element_id"],
                "source_element_ids": [item["source_element_id"] for item in outcomes],
                "reason_code": "lighting_legend_reference_ambiguous",
                "status": "unresolved_legend_reference",
                "reason": "lighting sheet has ambiguous or conflicting external legend references",
                "candidate_legend_pages": sorted({
                    target for item in outcomes for target in item["candidate_legend_pages"]
                }),
                "reference_outcomes": outcomes,
                "local_legend_authoritative": page in legend_entries_by_page,
            })
            continue
        if page in legend_entries_by_page or page in category_entries_by_page:
            continue
        reference = page_references[0]
        fixture_entries_by_page[page] = fixture_entries_by_page.get(reference.legend_page, ())
        switch_entries_by_page[page] = switch_entries_by_page.get(reference.legend_page, ())
        category_entries_by_page[page] = category_entries_by_page.get(reference.legend_page, ())
        applied_references[page] = reference

    fixture_entries_by_page, category_bindings, category_binding_problems = bind_schedule_categories(
        schedules=applicable_schedules, category_entries=category_entries_by_page,
        tagged_entries=fixture_entries_by_page,
    )
    unresolved.extend(category_binding_problems)
    geometry_entries_by_page = {
        page: (*fixture_entries_by_page.get(page, ()), *category_entries_by_page.get(page, ()))
        for page in set(fixture_entries_by_page) | set(category_entries_by_page)
    }
    fixture_tags_by_page: dict[int, set[str]] = {}
    for page, tag in applicable_schedules:
        fixture_tags_by_page.setdefault(page, set()).add(tag)
    for page, entries in fixture_entries_by_page.items():
        fixture_tags_by_page.setdefault(page, set()).update(
            entry.tag for entry in entries
        )

    field_clusters = [
        cluster
        for cluster in clusters
        if (cluster.page, cluster.geometry_key) not in prototype_keys
    ]
    field_clusters = [
        _strip_cluster_for_matching(cluster, texts=texts,
            glyph_extent_pt=max(_cluster_extent_pt(entry.prototype)
                                for entry in category_entries_by_page[cluster.page]))
        if category_entries_by_page.get(cluster.page) else cluster
        for cluster in field_clusters
    ]
    category_geometry_cache: dict[tuple[int, str, str], tuple[bool, dict[str, Any]]] = {}

    def category_evidence_for(cluster: _VectorCluster, entry: _LightingLegendEntry):
        cache_key = (cluster.page, cluster.geometry_key, entry.label.element_id)
        if cache_key not in category_geometry_cache:
            category_geometry_cache[cache_key] = category_geometry_evidence(
                cluster, entry, category_entries_by_page.get(cluster.page, ()),
            )
        return category_geometry_cache[cache_key]

    field_clusters_by_page: dict[int, list[_VectorCluster]] = {}
    for cluster in field_clusters:
        field_clusters_by_page.setdefault(cluster.page, []).append(cluster)
    fixture_entry_by_page_tag: dict[tuple[int, str], _LightingLegendEntry] = {}
    for page_key, page_entries in fixture_entries_by_page.items():
        for entry in page_entries:
            fixture_entry_by_page_tag.setdefault((page_key, entry.tag), entry)
    boxed_tag_entries: dict[tuple[int, str], _LightingLegendEntry] = {
        key: entry
        for key, entry in fixture_entry_by_page_tag.items()
        if _is_boxed_lighting_tag_prototype(entry)
    }
    prototype_vector_ids: set[str] = {
        vid
        for entry in fixture_entry_by_page_tag.values()
        for vid in entry.prototype.source_element_ids
    }
    callout_box_index = (
        _index_callout_box_vectors(
            vectors,
            pages={page for page, _tag in boxed_tag_entries},
            excluded_vector_ids=prototype_vector_ids,
        )
        if boxed_tag_entries
        else {}
    )
    field_cluster_keys: set[tuple[int, str]] = {
        (cluster.page, cluster.geometry_key) for cluster in field_clusters
    }

    tag_leader_evidence: dict[tuple[str, str], dict[str, Any]] = {}
    assignments: dict[tuple[int, str], list[tuple[PdfTextObservation, str]]] = {}
    ambiguous_cluster_keys: set[tuple[int, str]] = set()
    diagnosed_cluster_keys: set[tuple[int, str]] = set()

    for observation in texts:
        if observation.element_id in claimed_text_ids:
            continue
        page_tags = fixture_tags_by_page.get(observation.page, set())
        tag = _normalize_lighting_tag(observation.text)
        if tag is None:
            compact_candidate = _WHITESPACE_RUN_RE.sub("", observation.text.strip().upper())
            if compact_candidate in page_tags:
                tag = compact_candidate
        if tag is None or tag not in page_tags:
            continue
        boxed_entry = boxed_tag_entries.get((observation.page, tag))
        if boxed_entry is not None and (observation.page, tag) not in category_bindings:
            box_cluster = _enclosing_callout_box_cluster(
                observation,
                prototype=boxed_entry.prototype,
                page_index=callout_box_index.get(observation.page),
            )
            if box_cluster is not None:
                box_key = (box_cluster.page, box_cluster.geometry_key)
                if box_key not in field_cluster_keys:
                    field_cluster_keys.add(box_key)
                    field_clusters.append(box_cluster)
                    field_clusters_by_page.setdefault(box_cluster.page, []).append(box_cluster)
                assignments.setdefault(box_key, []).append((observation, tag))
                continue
        nearby = [
            cluster
            for cluster in field_clusters_by_page.get(observation.page, ())
            if True
            and _distance_pt(
                cluster.center_pt[0],
                cluster.center_pt[1],
                observation.x_pt,
                observation.y_pt,
            )
            <= _LIGHTING_TAG_CLUSTER_RADIUS_PT
        ]
        leader_hits: list[_VectorCluster] = []
        multiple_category_candidates = False
        if category_entries_by_page.get(observation.page):
            leader_hits, leader_info = leader_candidates(observation, field_clusters, vectors)
            if leader_hits:
                nearby = leader_hits
                for geometry_key, evidence in leader_info.items():
                    tag_leader_evidence[(observation.element_id, geometry_key)] = evidence
        if (observation.page, tag) in category_bindings and not leader_hits:
            expected_entry = fixture_entry_by_page_tag[(observation.page, tag)]
            supported = [cluster for cluster in nearby if category_evidence_for(cluster, expected_entry)[0]]
            if supported:
                nearby = supported
                multiple_category_candidates = len(supported) > 1
        nearby.sort(
            key=lambda cluster: (
                _distance_pt(cluster.center_pt[0], cluster.center_pt[1], observation.x_pt, observation.y_pt),
                cluster.geometry_key,
            )
        )
        if not nearby and (observation.page, tag) in category_bindings:
            unresolved.append({
                "kind": "lighting_fixture", "page": observation.page,
                "source_element_id": observation.element_id, "fixture_tag": tag,
                "status": "unresolved_geometry", "reason_code": "lighting_fixture_geometry_not_associated",
                "category_binding": category_bindings[(observation.page, tag)],
            })
            claimed_text_ids.add(observation.element_id)
        if not nearby:
            # A bare schedule-known letter elsewhere on the plan is not enough:
            # it may be a room name or other drafting label.
            continue
        if (
            len(nearby) > 1
            and (multiple_category_candidates
            or any((observation.element_id, cluster.geometry_key) in tag_leader_evidence for cluster in nearby)
            or _distance_pt(
                nearby[1].center_pt[0],
                nearby[1].center_pt[1],
                observation.x_pt,
                observation.y_pt,
            )
            - _distance_pt(
                nearby[0].center_pt[0],
                nearby[0].center_pt[1],
                observation.x_pt,
                observation.y_pt,
            )
            < _LIGHTING_TAG_ASSOCIATION_MARGIN_PT)
        ):
            unresolved.append(
                {
                    "kind": "lighting_fixture",
                    "page": observation.page,
                    "source_element_id": observation.element_id,
                    "source_text": observation.text,
                    "fixture_tag": tag,
                    "status": "unresolved_classification",
                    "reason_code": "lighting_fixture_tag_association_ambiguous",
                    "reason": (
                        "readable fixture tag is not uniquely associated with one "
                        "nearby glyph"
                    ),
                    "candidate_geometry_keys": [
                        cluster.geometry_key for cluster in nearby[:4]
                    ],
                }
            )
            claimed_text_ids.add(observation.element_id)
            for cluster in nearby:
                ambiguous_cluster_keys.add((cluster.page, cluster.geometry_key))
                if _is_lighting_shaped(
                    cluster,
                    geometry_entries_by_page.get(cluster.page, ()),
                ):
                    claimed_vector_ids.update(cluster.source_element_ids)
            continue
        cluster = nearby[0]
        assignments.setdefault(
            (cluster.page, cluster.geometry_key),
            [],
        ).append((observation, tag))

    for cluster in field_clusters:
        key = (cluster.page, cluster.geometry_key)
        if key in ambiguous_cluster_keys:
            continue
        claims = assignments.get(key, ())
        distinct_tags = sorted({tag for _observation, tag in claims})
        if len(distinct_tags) > 1:
            unresolved.append(
                {
                    "kind": "lighting_fixture",
                    "page": cluster.page,
                    "source_element_id": cluster.source_element_ids[0],
                    "source_element_ids": list(cluster.source_element_ids),
                    "position_pt": {
                        "x": cluster.center_pt[0],
                        "y": cluster.center_pt[1],
                    },
                    "status": "unresolved_classification",
                    "reason_code": "lighting_fixture_tag_ambiguous",
                    "reason": (
                        "fixture glyph has more than one readable nearby fixture tag"
                    ),
                    "candidate_tags": distinct_tags,
                    "tag_source_element_ids": sorted(
                        observation.element_id
                        for observation, _tag in claims
                    ),
                }
            )
            diagnosed_cluster_keys.add(key)
            if _is_lighting_shaped(
                cluster,
                geometry_entries_by_page.get(cluster.page, ()),
            ):
                claimed_vector_ids.update(cluster.source_element_ids)
            claimed_text_ids.update(
                observation.element_id for observation, _tag in claims
            )
            continue
        if len(distinct_tags) != 1:
            continue

        tag = distinct_tags[0]
        tag_observation = min(
            (
                observation
                for observation, claim_tag in claims
                if claim_tag == tag
            ),
            key=lambda observation: (
                _distance_pt(
                    cluster.center_pt[0],
                    cluster.center_pt[1],
                    observation.x_pt,
                    observation.y_pt,
                ),
                observation.element_id,
            ),
        )
        legend_entry, shape_score, shape_guard = _lighting_shape_support(
            cluster,
            geometry_entries_by_page.get(cluster.page, ()),
            tag=tag,
        )
        schedule_row = applicable_schedules.get((cluster.page, tag))
        schedule_association = schedule_associations.get((cluster.page, tag))

        category_binding = category_bindings.get((cluster.page, tag))
        category_geometry = None
        if category_binding and legend_entry is not None:
            confirmed, category_geometry = category_evidence_for(cluster, legend_entry)
            if not confirmed:
                unresolved.append({
                    "kind": "lighting_fixture", "page": cluster.page,
                    "source_element_id": tag_observation.element_id,
                    "source_element_ids": list(cluster.source_element_ids), "fixture_tag": tag,
                    "status": "unresolved_classification", **category_geometry,
                    "schedule_category_binding": category_binding,
                })
                claimed_vector_ids.update(cluster.source_element_ids)
                claimed_text_ids.add(tag_observation.element_id)
                diagnosed_cluster_keys.add(key)
                continue

        # A schedule enriches a confirmed fixture but never proves one: a
        # schedule-known letter beside arbitrary small geometry is exactly what
        # a room name or grid label looks like. Only the tag's own lighting-
        # legend prototype, matched at the glyph match minimum, confirms that
        # the adjacent geometry is that fixture.
        if (
            legend_entry is None
            or shape_score is None
            or shape_score < _LIGHTING_GLYPH_CONFIRM_SCORE
        ):
            if legend_entry is None:
                miss: dict[str, Any] = {
                    "reason_code": "lighting_fixture_symbol_unconfirmed",
                    "reason": (
                        "readable fixture tag is known only from a fixture "
                        "schedule; no tag-specific lighting-legend prototype on "
                        "this sheet confirms the adjacent geometry is a fixture"
                    ),
                }
            else:
                miss = {
                    "reason_code": "lighting_fixture_symbol_mismatch",
                    "reason": (
                        "readable fixture tag is present but adjacent geometry does "
                        "not match that tag's lighting-legend prototype"
                    ),
                    "shape_score": shape_score,
                    "match_minimum": _LIGHTING_GLYPH_CONFIRM_SCORE,
                }
                if shape_guard is not None:
                    miss["reason"] += (
                        "; the instance and the prototype disagree on the "
                        "round-versus-polygonal shape class"
                    )
                    miss["shape_class_guard"] = shape_guard
            unresolved.append(
                {
                    "kind": "lighting_fixture",
                    "page": cluster.page,
                    "source_element_id": tag_observation.element_id,
                    "source_text": tag_observation.text,
                    "fixture_tag": tag,
                    "source_element_ids": list(cluster.source_element_ids),
                    "status": "unresolved_classification",
                    **miss,
                }
            )
            diagnosed_cluster_keys.add(key)
            if _is_lighting_shaped(
                cluster,
                geometry_entries_by_page.get(cluster.page, ()),
            ):
                claimed_vector_ids.update(cluster.source_element_ids)
            claimed_text_ids.add(tag_observation.element_id)
            continue

        confidence = min(0.99, max(0.60, float(shape_score)))
        recognition: dict[str, Any] = {
            "method": "lighting-fixture-letter-tag",
            "legend_type": "lighting",
            "fixture_tag": tag,
            "tag_source_element_id": tag_observation.element_id,
            "source_geometry_key": cluster.geometry_key,
            "shape_signature": cluster.shape_signature,
            "shape_score": shape_score,
            "tag_is_primary_type_evidence": not bool(category_binding),
            "legend": {
                "page": legend_entry.page,
                "tag_source_element_id": legend_entry.label.element_id,
                "heading_element_id": legend_entry.heading.element_id,
                "prototype_geometry_key": legend_entry.prototype.geometry_key,
            },
        }
        if category_binding:
            recognition["category_binding"] = category_binding
            recognition["category_geometry"] = category_geometry
            if cluster.cleanup_actions or cluster.excluded_source_element_ids:
                recognition["geometry_cleanup"] = {
                    "actions": list(cluster.cleanup_actions),
                    "excluded_source_element_ids": list(cluster.excluded_source_element_ids),
                }
            recognition["legend"].pop("tag_source_element_id", None)
            recognition["legend"]["description_source_element_id"] = legend_entry.label.element_id
        leader_evidence = tag_leader_evidence.get((tag_observation.element_id, cluster.geometry_key))
        if leader_evidence:
            recognition["tag_geometry_association"] = leader_evidence
        if schedule_row is not None:
            recognition["fixture_schedule"] = _lighting_schedule_attributes(
                schedule_row
            )
            if schedule_association and schedule_association["tier"] != "same_sheet":
                recognition["fixture_schedule"]["association"] = schedule_association

        candidate = _EntityCandidate(
            key=f"p{cluster.page}:lighting:{cluster.geometry_key}",
            entity_kind="device",
            canonical_type="luminaire",
            tag=tag,
            identity_key=(
                f"lighting:p{cluster.page}:{tag}:{cluster.geometry_key}"
            ),
            page=cluster.page,
            x_pt=cluster.center_pt[0],
            y_pt=cluster.center_pt[1],
            confidence=confidence,
            primary_method="pdf-lighting-fixture-tag",
            lighting_recognition=recognition,
        )
        for vector in cluster.vectors:
            candidate.merge_source(
                element_id=vector.element_id,
                text=None,
                symbol_name=None,
                x_pt=cluster.center_pt[0],
                y_pt=cluster.center_pt[1],
                confidence=confidence,
                provenance=_provenance(
                    document,
                    element_id=vector.element_id,
                    page=cluster.page,
                    method="pdf-lighting-fixture-geometry",
                    confidence=confidence,
                    source_kind=vector.source_kind,
                    attributes={
                        "fixture_tag": tag,
                        "source_geometry_key": cluster.geometry_key,
                        "shape_signature": cluster.shape_signature,
                        "shape_score": shape_score,
                    },
                ),
                method="pdf-lighting-fixture-tag",
            )
        candidate.merge_source(
            element_id=tag_observation.element_id,
            text=tag_observation.text,
            symbol_name=None,
            x_pt=cluster.center_pt[0],
            y_pt=cluster.center_pt[1],
            confidence=0.99,
            provenance=_provenance(
                document,
                element_id=tag_observation.element_id,
                page=tag_observation.page,
                method="pdf-lighting-fixture-tag",
                confidence=0.99,
                attributes={
                    "source_text": tag_observation.text,
                    "fixture_tag": tag,
                    "tag_is_primary_type_evidence": not bool(category_binding),
                    "source_geometry_key": cluster.geometry_key,
                },
            ),
            method="pdf-lighting-fixture-tag",
        )
        candidate.provenance.append(
            _provenance(
                document,
                element_id=legend_entry.label.element_id,
                page=legend_entry.page,
                method="pdf-lighting-legend-category" if category_binding else "pdf-lighting-legend-tag",
                confidence=legend_entry.confidence,
                attributes={
                    "source_text": legend_entry.label.text,
                    "fixture_tag": tag,
                    "prototype_geometry_key": legend_entry.prototype.geometry_key,
                    **({"category_binding": category_binding, "category_geometry": category_geometry}
                       if category_binding else {}),
                },
            )
        )
        if schedule_row is not None:
            schedule_attributes = _lighting_schedule_attributes(schedule_row)
            for source_element_id in schedule_row.source_element_ids:
                candidate.provenance.append(
                    _provenance(
                        document,
                        element_id=source_element_id,
                        page=schedule_row.page,
                        method="pdf-lighting-fixture-schedule",
                        confidence=0.99,
                        attributes=schedule_attributes,
                    )
                )

        if schedule_association and schedule_association["tier"] != "same_sheet":
            candidate.provenance.append(_provenance(
                document, element_id=tag_observation.element_id,
                page=tag_observation.page, method="pdf-lighting-schedule-association",
                confidence=float(schedule_association["confidence"]),
                derivation=str(schedule_association["derivation"]),
                attributes=schedule_association,
            ))
        if category_binding and schedule_row is not None:
            candidate.provenance.append(_provenance(
                document, element_id=schedule_row.source_element_ids[0], page=schedule_row.page,
                method="pdf-lighting-category-association", confidence=0.90,
                derivation=DERIVATION_INFERRED, attributes=category_binding,
            ))
        if leader_evidence:
            for source_element_id in leader_evidence["source_element_ids"]:
                candidate.provenance.append(_provenance(
                    document, element_id=source_element_id, page=cluster.page,
                    method="pdf-lighting-tag-leader", confidence=0.90,
                    derivation=DERIVATION_INFERRED, attributes=leader_evidence,
                ))
        candidates[candidate.key] = candidate
        matched_vector_ids.update(cluster.source_element_ids)
        claimed_vector_ids.update(cluster.source_element_ids)
        claimed_text_ids.add(tag_observation.element_id)

    # A symbol that looks like a known lighting prototype but has no readable
    # local tag is evidence of a miss, never permission to infer its type.
    # Exact switching codes are handled below and therefore are not fixture misses.
    for cluster in field_clusters:
        key = (cluster.page, cluster.geometry_key)
        if (
            key in ambiguous_cluster_keys
            or key in diagnosed_cluster_keys
            or set(cluster.source_element_ids) & claimed_vector_ids
        ):
            continue
        nearby_switch_code = any(
            observation.page == cluster.page
            and _WHITESPACE_RUN_RE.sub("", observation.text.strip().upper())
            in _LIGHTING_SWITCH_CODES
            and _WHITESPACE_RUN_RE.sub("", observation.text.strip().upper())
            not in fixture_tags_by_page.get(cluster.page, set())
            and _distance_pt(
                cluster.center_pt[0],
                cluster.center_pt[1],
                observation.x_pt,
                observation.y_pt,
            )
            <= _LIGHTING_TAG_CLUSTER_RADIUS_PT
            for observation in texts
        )
        if nearby_switch_code:
            continue
        entry, score, _shape_guard = _lighting_shape_support(
            cluster,
            fixture_entries_by_page.get(cluster.page, ()),
        )
        if entry is None or score is None or score < _GLYPH_MATCH_STRONG_SCORE:
            continue
        nearby_short_text = sorted(
            {
                " ".join(observation.text.split())
                for observation in texts
                if observation.page == cluster.page
                and observation.element_id not in claimed_text_ids
                and _distance_pt(
                    cluster.center_pt[0],
                    cluster.center_pt[1],
                    observation.x_pt,
                    observation.y_pt,
                )
                <= _LIGHTING_TAG_CLUSTER_RADIUS_PT
                and len(" ".join(observation.text.split())) <= 16
            }
        )
        unresolved.append(
            {
                "kind": "lighting_fixture",
                "page": cluster.page,
                "source_element_id": cluster.source_element_ids[0],
                "source_element_ids": list(cluster.source_element_ids),
                "position_pt": {
                    "x": cluster.center_pt[0],
                    "y": cluster.center_pt[1],
                },
                "status": "unresolved_classification",
                "reason_code": (
                    "lighting_fixture_tag_unreadable_or_unknown"
                    if nearby_short_text
                    else "lighting_fixture_tag_missing"
                ),
                "reason": (
                    "fixture-like geometry has no unique readable schedule/legend "
                    "tag; type is not inferred from symbol shape alone"
                ),
                "nearest_legend_tag": entry.tag,
                "shape_score": score,
                "nearby_text_candidates": nearby_short_text,
            }
        )
        claimed_vector_ids.update(cluster.source_element_ids)

    lighting_pages = set(fixture_tags_by_page)
    lighting_pages.update(
        observation.page
        for observation in texts
        if _lighting_heading_kind(observation) is not None
    )
    fixture_field_text_ids = set(claimed_text_ids)

    # Switching is semantic only when the printed code is exact, uniquely
    # attached to one small glyph on a confirmed lighting page, and that glyph
    # matches the code's own lighting-legend prototype. The code table alone
    # is not evidence: SD inside a circle is a smoke detector and S in a bubble
    # is a grid line. Without that prototype the code stays an explicit,
    # counted miss rather than a guessed switch.
    for observation in texts:
        if observation.page not in lighting_pages:
            continue
        if observation.element_id in fixture_field_text_ids:
            continue
        code = _WHITESPACE_RUN_RE.sub("", observation.text.strip().upper())
        switch_classification = _LIGHTING_SWITCH_CODES.get(code)
        if switch_classification is None:
            continue
        if code in fixture_tags_by_page.get(observation.page, set()):
            continue
        nearby = [
            cluster
            for cluster in field_clusters
            if cluster.page == observation.page
            and not (set(cluster.source_element_ids) & claimed_vector_ids)
            and _distance_pt(
                cluster.center_pt[0],
                cluster.center_pt[1],
                observation.x_pt,
                observation.y_pt,
            )
            <= _LIGHTING_TAG_CLUSTER_RADIUS_PT
        ]
        nearby.sort(
            key=lambda cluster: (
                _distance_pt(
                    cluster.center_pt[0],
                    cluster.center_pt[1],
                    observation.x_pt,
                    observation.y_pt,
                ),
                cluster.geometry_key,
            )
        )
        if not nearby:
            continue
        if (
            len(nearby) > 1
            and _distance_pt(
                nearby[1].center_pt[0],
                nearby[1].center_pt[1],
                observation.x_pt,
                observation.y_pt,
            )
            - _distance_pt(
                nearby[0].center_pt[0],
                nearby[0].center_pt[1],
                observation.x_pt,
                observation.y_pt,
            )
            < _LIGHTING_TAG_ASSOCIATION_MARGIN_PT
        ):
            unresolved.append(
                {
                    "kind": "lighting_switch",
                    "page": observation.page,
                    "source_element_id": observation.element_id,
                    "source_text": observation.text,
                    "status": "unresolved_classification",
                    "reason_code": "lighting_switch_association_ambiguous",
                    "reason": (
                        "legible switching code is not uniquely associated with one "
                        "nearby glyph"
                    ),
                    "candidate_geometry_keys": [
                        cluster.geometry_key for cluster in nearby[:4]
                    ],
                    "source_element_ids": sorted(
                        {
                            element_id
                            for cluster in nearby
                            for element_id in cluster.source_element_ids
                        }
                    ),
                }
            )
            claimed_text_ids.add(observation.element_id)
            for cluster in nearby:
                if _is_lighting_shaped(
                    cluster,
                    switch_entries_by_page.get(cluster.page, ()),
                ):
                    claimed_vector_ids.update(cluster.source_element_ids)
            continue

        cluster = nearby[0]
        canonical_type, switch_type = switch_classification
        legend_entry, shape_score, _shape_guard = _lighting_shape_support(
            cluster,
            switch_entries_by_page.get(cluster.page, ()),
            tag=code,
        )
        if (
            legend_entry is None
            or shape_score is None
            or shape_score < _LIGHTING_GLYPH_CONFIRM_SCORE
        ):
            if legend_entry is None:
                miss = {
                    "reason_code": "lighting_switch_symbol_unconfirmed",
                    "reason": (
                        "legible switching code has no code-specific "
                        "lighting-legend prototype on this sheet; the code "
                        "alone does not prove a switch"
                    ),
                }
            else:
                miss = {
                    "reason_code": "lighting_switch_symbol_mismatch",
                    "reason": (
                        "legible switching code is present but adjacent geometry "
                        "does not match that code's lighting-legend prototype"
                    ),
                    "shape_score": shape_score,
                    "match_minimum": _LIGHTING_GLYPH_CONFIRM_SCORE,
                }
            unresolved.append(
                {
                    "kind": "lighting_switch",
                    "page": observation.page,
                    "source_element_id": observation.element_id,
                    "source_text": observation.text,
                    "switch_code": code,
                    "candidate_switch_type": switch_type,
                    "source_element_ids": list(cluster.source_element_ids),
                    "status": "unresolved_classification",
                    **miss,
                }
            )
            claimed_text_ids.add(observation.element_id)
            if _is_lighting_shaped(
                cluster,
                fixture_entries_by_page.get(cluster.page, ()),
            ):
                claimed_vector_ids.update(cluster.source_element_ids)
            continue

        confidence = min(0.96, max(0.60, float(shape_score)))
        recognition = {
            "method": "lighting-switch-code",
            "switch_code": code,
            "switch_type": switch_type,
            "code_source_element_id": observation.element_id,
            "source_geometry_key": cluster.geometry_key,
            "shape_signature": cluster.shape_signature,
            "shape_score": shape_score,
            "legend": {
                "page": legend_entry.page,
                "code_source_element_id": legend_entry.label.element_id,
                "heading_element_id": legend_entry.heading.element_id,
                "prototype_geometry_key": legend_entry.prototype.geometry_key,
            },
        }
        candidate = _EntityCandidate(
            key=f"p{cluster.page}:lighting-switch:{cluster.geometry_key}",
            entity_kind="device",
            canonical_type=canonical_type,
            tag=code,
            identity_key=(
                f"lighting-switch:p{cluster.page}:{code}:{cluster.geometry_key}"
            ),
            page=cluster.page,
            x_pt=cluster.center_pt[0],
            y_pt=cluster.center_pt[1],
            confidence=confidence,
            primary_method="pdf-lighting-switch-code",
            lighting_recognition=recognition,
        )
        for vector in cluster.vectors:
            candidate.merge_source(
                element_id=vector.element_id,
                text=None,
                symbol_name=None,
                x_pt=cluster.center_pt[0],
                y_pt=cluster.center_pt[1],
                confidence=confidence,
                provenance=_provenance(
                    document,
                    element_id=vector.element_id,
                    page=cluster.page,
                    method="pdf-lighting-switch-geometry",
                    confidence=confidence,
                    source_kind=vector.source_kind,
                    attributes=recognition,
                ),
                method="pdf-lighting-switch-code",
            )
        candidate.merge_source(
            element_id=observation.element_id,
            text=observation.text,
            symbol_name=None,
            x_pt=cluster.center_pt[0],
            y_pt=cluster.center_pt[1],
            confidence=confidence,
            provenance=_provenance(
                document,
                element_id=observation.element_id,
                page=observation.page,
                method="pdf-lighting-switch-code",
                confidence=confidence,
                attributes={
                    "source_text": observation.text,
                    **recognition,
                },
            ),
            method="pdf-lighting-switch-code",
        )
        candidate.provenance.append(
            _provenance(
                document,
                element_id=legend_entry.label.element_id,
                page=legend_entry.page,
                method="pdf-lighting-legend-switch-code",
                confidence=legend_entry.confidence,
                attributes={
                    "source_text": legend_entry.label.text,
                    "switch_code": code,
                    "prototype_geometry_key": legend_entry.prototype.geometry_key,
                },
            )
        )
        candidates[candidate.key] = candidate
        matched_vector_ids.update(cluster.source_element_ids)
        claimed_vector_ids.update(cluster.source_element_ids)
        claimed_text_ids.add(observation.element_id)

    # Misses are counted beside recognitions so any recall a stricter rule
    # costs stays visible in the output instead of silently disappearing.
    for candidate in candidates.values():
        reference = applied_references.get(candidate.page)
        if reference is not None:
            candidate.provenance.append(_provenance(
                document, element_id=reference.source_element_id, page=reference.page,
                method="pdf-lighting-legend-reference", confidence=0.99,
                attributes={"source_text": reference.text,
                            "legend_page": reference.legend_page,
                            "target_alias": reference.target_alias},
            ))
    unresolved_by_reason: dict[str, int] = {}
    for item in unresolved:
        reason_code = str(item.get("reason_code"))
        unresolved_by_reason[reason_code] = unresolved_by_reason.get(reason_code, 0) + 1
    recognition_summary = {
        "legend_type": "lighting",
        "legend_regions": legend_metadata,
        "fixture_schedules": schedule_metadata,
        "recognized_fixture_count": sum(
            candidate.canonical_type == "luminaire"
            for candidate in candidates.values()
        ),
        "recognized_switch_count": sum(
            candidate.canonical_type in {"switch", "occupancy_sensor"}
            for candidate in candidates.values()
        ),
        "unresolved_fixture_count": sum(
            item.get("kind") == "lighting_fixture" for item in unresolved
        ),
        "unresolved_switch_count": sum(
            item.get("kind") == "lighting_switch" for item in unresolved
        ),
        "unresolved_by_reason": dict(sorted(unresolved_by_reason.items())),
        "fixture_tags": sorted(
            {
                candidate.tag
                for candidate in candidates.values()
                if candidate.canonical_type == "luminaire"
                and candidate.tag is not None
            }
        ),
    }
    cross_sheet_associations = [
        {"fixture_tag": tag, **basis}
        for (_page, tag), basis in sorted(schedule_associations.items())
        if basis["tier"] != "same_sheet"
    ]
    if cross_sheet_associations:
        recognition_summary["schedule_associations"] = cross_sheet_associations
    if references or reference_misses:
        recognition_summary["legend_references"] = [
            {"page": reference.page, "legend_page": reference.legend_page,
             "source_element_id": reference.source_element_id,
             "target_alias": reference.target_alias,
             "applied": applied_references.get(reference.page) == reference}
            for reference in references
        ]
    return (
        candidates,
        matched_vector_ids,
        claimed_vector_ids,
        claimed_text_ids,
        unresolved,
        recognition_summary,
    )


def _oversized_legend_samples(
    document: PdfElectricalDocument,
    *,
    texts: Sequence[PdfTextObservation],
    vectors: Sequence[PdfVectorPathObservation],
    regions: Sequence[_LegendRegion],
    rules: Sequence[SymbolRule],
    ambiguity_margin: float,
) -> tuple[_VectorCluster, ...]:
    """Recover larger printed samples only inside an established legend column.

    Field clustering keeps its original extent limit. An explicit accepted
    heading, two aligned existing rows and a uniquely classified row label are
    prerequisites; arbitrary large plan rectangles never become candidates.
    """
    maximum = 2.0 * _GLYPH_PATH_MAX_EXTENT_PT
    found: dict[tuple[int, str], _VectorCluster] = {}
    for region in regions:
        if region.heading is None or not _is_legend_heading(region.heading):
            continue
        generic_heading = _normalize_legend_alias(region.heading.text) in {
            "LEGEND", "SYMBOL LEGEND", "SYMBOLS LEGEND", "ELECTRICAL LEGEND",
        }
        if not generic_heading and _lighting_heading_kind(region.heading) != "lighting_legend":
            continue
        for label in texts:
            if label.page != region.page or not _is_short_legend_label(label):
                continue
            aligned = [row for row in region.rows
                       if abs(row.label.x_pt - label.x_pt) <= _LEGEND_ROW_VERTICAL_TOLERANCE_PT]
            if len(aligned) < 2:
                continue
            if not (min(row.label.y_pt for row in aligned) - _LEGEND_ROW_VERTICAL_TOLERANCE_PT
                    <= label.y_pt < region.heading.y_pt):
                continue
            classification, _ = _classify_semantic_text(label.text, rules, ambiguity_margin=ambiguity_margin)
            if classification is None or classification[:2] != ("device", "luminaire"):
                continue
            local = []
            for vector in vectors:
                if vector.page != label.page:
                    continue
                box = _vector_bbox(vector)
                if (label.x_pt - _LEGEND_LABEL_HORIZONTAL_DISTANCE_PT <= box[0]
                        and box[2] < label.x_pt
                        and label.y_pt - maximum / 2 <= box[1]
                        and box[3] <= label.y_pt + maximum / 2):
                    local.append(vector)
            opaque, screened = _glyph_cluster_groups(document, local)
            for group in (opaque, screened):
                for cluster in _cluster_small_vector_glyphs(group, max_extent_pt=maximum):
                    box = cluster.bbox_pt
                    if (max(box[2] - box[0], box[3] - box[1]) > _GLYPH_PATH_MAX_EXTENT_PT
                            and abs(cluster.center_pt[1] - label.y_pt) <= _LEGEND_ROW_VERTICAL_TOLERANCE_PT
                            and _nested_rectangle_sample(cluster)):
                        found[(cluster.page, cluster.geometry_key)] = cluster
    return tuple(found[key] for key in sorted(found))



_TEXT_SYMBOL_LEGEND_ALLOWED_TYPES: frozenset[str] = frozenset(
    {"switch", "occupancy_sensor", "vacancy_sensor", "exit_sign", "smoke_detector", "luminaire"}
)
_ABBREVIATION_STANDALONE_DEVICE_TYPES: frozenset[str] = frozenset(
    {"occupancy_sensor", "vacancy_sensor", "exit_sign", "smoke_detector"}
)
_TEXT_SYMBOL_TOKEN_RE = re.compile(r"^[A-Z][A-Z0-9]{0,4}$")
_SWITCH_MODIFIER_TOKEN_RE = re.compile(r"^[234DKW]$")
_ABBREVIATIONS_HEADING_RE = re.compile(r"\bABBREVIATIONS\b", re.IGNORECASE)
_LIGHTING_PLAN_HEADING_RE = re.compile(
    r"\bLIGHTING\b.*\bPLAN\b|\bLIGHTING\s+CEILING\b", re.IGNORECASE
)
_LAYIN_TROFFER_NOTE_RE = re.compile(
    r"\b(?:LAY[\s-]*IN|TROFFER)\b.*\bFIXTURE\b|\bCEILING\s+FIXTURE\b.*\b(?:SUSPENDED\s+CEILING|CEILING\s+GRID)\b",
    re.IGNORECASE,
)


def _recognize_legend_text_tokens(
    document: PdfElectricalDocument,
    *,
    texts: Sequence[PdfTextObservation],
    rules: Sequence[SymbolRule],
    ambiguity_margin: float,
    regions: Sequence[_LegendRegion],
    references_by_page: dict[int, list[_LegendReference]],
    legend_boxes: dict[int, tuple[float, float, float, float]],
    legend_text_ids: set[str],
    candidates: dict[str, _EntityCandidate],
) -> None:
    texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for obs in texts:
        texts_by_page.setdefault(obs.page, []).append(obs)
    token_maps_by_page: dict[int, dict[str, tuple[str, str, PdfTextObservation, PdfTextObservation, str]]] = {}
    conflicts_by_page: dict[int, set[str]] = {}
    skip_text_ids: set[str] = set(legend_text_ids)
    region_boxes_by_page: dict[int, list[tuple[float, float, float, float]]] = {}

    def _register(page: int, token: str, ekind: str, ctype: str, lobs: PdfTextObservation, tobs: PdfTextObservation, method: str) -> None:
        skip_text_ids.add(lobs.element_id)
        skip_text_ids.add(tobs.element_id)
        tok = token.strip().upper()
        if not tok or not _TEXT_SYMBOL_TOKEN_RE.match(tok) or tok in conflicts_by_page.get(page, set()):
            return
        pmap = token_maps_by_page.setdefault(page, {})
        prev = pmap.get(tok)
        if prev is not None:
            if (prev[0], prev[1]) != (ekind, ctype):
                pmap.pop(tok, None)
                conflicts_by_page.setdefault(page, set()).add(tok)
            return
        pmap[tok] = (ekind, ctype, lobs, tobs, method)

    for region in regions:
        page_texts = texts_by_page.get(region.page, [])
        if region.table_bbox_pt is not None:
            rx0, ry0, rx1, ry1 = region.table_bbox_pt
        else:
            xs: list[float] = []
            ys: list[float] = []
            for row in region.rows:
                bx0, by0, bx1, by1 = row.cluster.bbox_pt
                xs.extend((bx0, bx1, row.label.x_pt))
                ys.extend((by0, by1, row.label.y_pt))
            if region.heading is not None:
                xs.append(region.heading.x_pt)
                ys.append(region.heading.y_pt)
            if not xs or not ys:
                continue
            rx0, ry0, rx1, ry1 = min(xs), min(ys), max(xs), max(ys)
            while True:
                below = [
                    d for d in page_texts
                    if rx0 - 20.0 <= d.x_pt <= rx1 + 40.0
                    and ry0 - 48.0 <= d.y_pt < ry0 - 4.0
                    and len(d.text.strip()) >= 6
                    and any(
                        t.element_id != d.element_id
                        and _TEXT_SYMBOL_TOKEN_RE.match(t.text.strip().upper())
                        and 6.0 <= d.x_pt - t.x_pt <= 140.0
                        and abs(t.y_pt - d.y_pt) <= 10.0
                        for t in page_texts
                    )
                ]
                if not below:
                    break
                next_y = min(d.y_pt for d in below)
                if next_y >= ry0:
                    break
                ry0 = next_y
        region_boxes_by_page.setdefault(region.page, []).append((rx0, ry0, rx1, ry1))
        for desc_obs in page_texts:
            if not (rx0 - 20.0 <= desc_obs.x_pt <= rx1 + 40.0 and ry0 - 15.0 <= desc_obs.y_pt <= ry1 + 15.0):
                continue
            if len(desc_obs.text.strip()) < 6:
                continue
            classified, _ = _classify_semantic_text(desc_obs.text, rules, ambiguity_margin=ambiguity_margin)
            if classified is None:
                continue
            ekind, ctype, _ = classified
            if ctype not in _TEXT_SYMBOL_LEGEND_ALLOWED_TYPES:
                continue
            if ctype == "luminaire" and not re.search(
                r"\bREFLECTED\s+CEILING\b|\bRCP\b",
                (region.heading.text if region.heading is not None else ""),
                re.IGNORECASE,
            ):
                continue
            left_toks = [
                t for t in page_texts
                if t.element_id != desc_obs.element_id
                and _TEXT_SYMBOL_TOKEN_RE.match(t.text.strip().upper())
                and 6.0 <= desc_obs.x_pt - t.x_pt <= 140.0
                and abs(t.y_pt - desc_obs.y_pt) <= 10.0
            ]
            if not left_toks:
                continue
            left_toks.sort(key=lambda t: (t.x_pt, abs(t.y_pt - desc_obs.y_pt)))
            ptok = left_toks[0]
            tstr = ptok.text.strip().upper()
            if len(tstr) == 1 and ctype != "switch":
                continue
            _register(region.page, tstr, ekind, ctype, desc_obs, ptok, "pdf-legend-text-symbol-match")

    for lpage in sorted(set(legend_boxes.keys()) | {r.page for r in regions}):
        page_texts = texts_by_page.get(lpage, [])
        abbr_hdrs = [t for t in page_texts if _ABBREVIATIONS_HEADING_RE.search(t.text)]
        for hdr in abbr_hdrs:
            for tobs in page_texts:
                tstr = tobs.text.strip().upper()
                if len(tstr) < 2 or not _TEXT_SYMBOL_TOKEN_RE.match(tstr):
                    continue
                if not (-40.0 <= tobs.x_pt - hdr.x_pt <= 700.0 and abs(tobs.y_pt - hdr.y_pt) <= 650.0):
                    continue
                rdescs = [
                    d for d in page_texts
                    if d.element_id != tobs.element_id
                    and 10.0 <= d.x_pt - tobs.x_pt <= 200.0
                    and abs(d.y_pt - tobs.y_pt) <= 8.0
                    and len(d.text.strip()) >= 6
                ]
                if not rdescs:
                    continue
                rdescs.sort(key=lambda d: d.x_pt - tobs.x_pt)
                dobs = rdescs[0]
                classified, _ = _classify_semantic_text(dobs.text, rules, ambiguity_margin=ambiguity_margin)
                if classified is None:
                    continue
                ekind, ctype, _ = classified
                if ctype not in _ABBREVIATION_STANDALONE_DEVICE_TYPES:
                    continue
                _register(lpage, tstr, ekind, ctype, dobs, tobs, "pdf-legend-abbreviation-text-match")

    if not token_maps_by_page:
        return

    legend_only_pages = _legend_only_pages(texts, token_maps_by_page.keys())
    for page in sorted(texts_by_page.keys()):
        if page in legend_only_pages:
            continue
        bmap: dict[str, tuple[str, str, PdfTextObservation, PdfTextObservation, str, _LegendReference | None]] = {}
        bconf: set[str] = set()
        for src_page, ref in [(page, None), *[(r.legend_page, r) for r in references_by_page.get(page, ())]]:
            for tok, item in token_maps_by_page.get(src_page, {}).items():
                if tok in bconf:
                    continue
                prev = bmap.get(tok)
                if prev is not None and (prev[0], prev[1]) != (item[0], item[1]):
                    bmap.pop(tok, None)
                    bconf.add(tok)
                elif prev is None:
                    bmap[tok] = (*item, ref)
        if not bmap:
            continue
        page_texts = texts_by_page[page]
        lbox = legend_boxes.get(page)
        pmax_x = max((t.x_pt for t in page_texts), default=0.0)
        has_notes = any(
            t.x_pt >= pmax_x * _NOTES_COLUMN_START_FRACTION
            and any(k in t.text.upper() for k in ("KEYED NOTES", "GENERAL NOTES", "SHEET NOTES", "NOTES"))
            for t in page_texts
        )
        notes_cut = pmax_x * _NOTES_COLUMN_START_FRACTION if has_notes and pmax_x > 400.0 else float("inf")
        rboxes = region_boxes_by_page.get(page, ())
        for obs in page_texts:
            if obs.element_id in skip_text_ids or obs.x_pt >= notes_cut:
                continue
            if lbox is not None and (lbox[0] - 10.0 <= obs.x_pt <= lbox[2] + 10.0 and lbox[1] - 10.0 <= obs.y_pt <= lbox[3] + 10.0):
                continue
            if any(rb[0] - 40.0 <= obs.x_pt <= rb[2] + 20.0 and rb[1] - 15.0 <= obs.y_pt <= rb[3] + 15.0 for rb in rboxes):
                continue
            if (page in token_maps_by_page) and any(
                d.element_id != obs.element_id
                and 10.0 <= d.x_pt - obs.x_pt <= 180.0
                and abs(d.y_pt - obs.y_pt) <= 8.0
                and len(d.text.strip()) >= 8
                and _classify_semantic_text(d.text, rules, ambiguity_margin=ambiguity_margin)[0] is not None
                for d in page_texts
            ):
                continue
            tok = obs.text.strip().upper()
            entry = bmap.get(tok)
            if entry is None:
                continue
            ekind, ctype, lobs, _tobs, method, ref = entry
            if len(tok) == 1:
                if any(
                    o.element_id != obs.element_id
                    and abs(o.y_pt - obs.y_pt) <= 5.0
                    and ((-18.0 <= o.x_pt - obs.x_pt < -1.0) or (1.0 < o.x_pt - obs.x_pt <= 18.0 and not _SWITCH_MODIFIER_TOKEN_RE.match(o.text.strip().upper())))
                    for o in page_texts
                ):
                    continue
            if any(
                ex.page == page and ex.canonical_type == ctype and math.hypot(ex.x_pt - obs.x_pt, ex.y_pt - obs.y_pt) <= 14.0
                for ex in candidates.values()
            ):
                continue
            key = f"p{page}:text_symbol:{obs.element_id}"
            conf = 0.85 if ref is not None else 0.90
            cand = _EntityCandidate(
                key=key, entity_kind=ekind, canonical_type=ctype, tag=None,
                identity_key=f"text_symbol:p{page}:{obs.element_id}",
                page=page, x_pt=obs.x_pt, y_pt=obs.y_pt, confidence=conf,
                primary_method=method,
                shape_recognition={
                    "method": method,
                    "legend_scope": "explicit-cross-sheet-reference" if ref is not None else "same-page-only",
                    "legend_page": lobs.page, "legend_label": lobs.text, "legend_row_label": lobs.text,
                    "legend_text_symbol": tok, "canonical_type": ctype, "source_element_ids": [obs.element_id],
                },
            )
            cand.merge_source(
                element_id=obs.element_id, text=obs.text, symbol_name=tok,
                x_pt=obs.x_pt, y_pt=obs.y_pt, confidence=conf,
                provenance=_provenance(document, element_id=obs.element_id, page=page, method=method, confidence=conf,
                    attributes={"source_text": obs.text, "legend_page": lobs.page, "legend_row_label": lobs.text, "legend_text_symbol": tok, "canonical_type": ctype}),
                method=method,
            )
            cand.provenance.append(_provenance(document, element_id=lobs.element_id, page=lobs.page, method="pdf-sheet-legend-type-label", confidence=conf,
                attributes={"source_text": lobs.text, "legend_row_label": lobs.text, "legend_text_symbol": tok, "canonical_type": ctype}))
            candidates[key] = cand


def _recognize_lighting_plan_troffer_patterns(
    document: PdfElectricalDocument,
    *,
    texts: Sequence[PdfTextObservation],
    vectors: Sequence[PdfVectorPathObservation],
    screened_vector_ids: set[str],
    matched_vector_ids: set[str],
    legend_boxes: dict[int, tuple[float, float, float, float]],
    candidates: dict[str, _EntityCandidate],
) -> None:
    texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for obs in texts:
        texts_by_page.setdefault(obs.page, []).append(obs)
    vecs_by_page: dict[int, list[PdfVectorPathObservation]] = {}
    for v in vectors:
        if v.element_id in screened_vector_ids or v.element_id in matched_vector_ids:
            continue
        vecs_by_page.setdefault(v.page, []).append(v)

    for page, page_texts in sorted(texts_by_page.items()):
        if not any(_LIGHTING_PLAN_HEADING_RE.search(t.text) for t in page_texts):
            continue
        joined_notes = " ".join(t.text for t in page_texts)
        if not _LAYIN_TROFFER_NOTE_RE.search(joined_notes):
            continue
        note_obs = next(
            (t for t in page_texts if _LAYIN_TROFFER_NOTE_RE.search(t.text) or "FIXTURE" in t.text.upper()),
            page_texts[0],
        )
        lbox = legend_boxes.get(page)
        raw_segs: list[tuple[float, PdfVectorPathObservation, float, float, float, float, float]] = []
        for v in vecs_by_page.get(page, ()):
            if len(v.points_pt) != 2:
                continue
            (x0, y0), (x1, y1) = v.points_pt
            length = math.hypot(x1 - x0, y1 - y0)
            if not (28.0 <= length <= 75.0):
                continue
            cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
            if lbox is not None and (lbox[0] <= cx <= lbox[2] and lbox[1] <= cy <= lbox[3]):
                continue
            stroke_gray = v.metadata.get("stroke_gray")
            if isinstance(stroke_gray, (int, float)) and stroke_gray >= 0.5:
                continue
            ang_deg = math.degrees(math.atan2(y1 - y0, x1 - x0) % math.pi)
            raw_segs.append((ang_deg, v, x0, y0, x1, y1, length))

        # Cluster segment orientations by angular proximity (<= 2 deg circularly mod 180 deg)
        # so 45-deg / 135-deg rotated fixtures never split across a fixed bucket boundary.
        angle_clusters: list[list[tuple[float, PdfVectorPathObservation, float, float, float, float, float]]] = []
        if raw_segs:
            raw_segs.sort(key=lambda item: item[0])
            cur = [raw_segs[0]]
            for item in raw_segs[1:]:
                if item[0] - cur[-1][0] <= 2.0 and item[0] - cur[0][0] <= 4.0:
                    cur.append(item)
                else:
                    angle_clusters.append(cur)
                    cur = [item]
            angle_clusters.append(cur)
            if len(angle_clusters) > 1:
                wrap_gap = (angle_clusters[0][0][0] + 180.0) - angle_clusters[-1][-1][0]
                wrap_span = (angle_clusters[0][-1][0] + 180.0) - angle_clusters[-1][0][0]
                if wrap_gap <= 2.0 and wrap_span <= 4.0:
                    angle_clusters[0] = angle_clusters[-1] + angle_clusters[0]
                    angle_clusters.pop()

        by_angle: list[list[tuple[PdfVectorPathObservation, float, float, float, float]]] = []
        for cluster in angle_clusters:
            if len(cluster) < 24:
                continue
            sin_sum = sum(math.sin(2.0 * math.radians(it[0])) for it in cluster)
            cos_sum = sum(math.cos(2.0 * math.radians(it[0])) for it in cluster)
            mean_rad = (0.5 * math.atan2(sin_sum, cos_sum)) % math.pi
            ca, sa = math.cos(mean_rad), math.sin(mean_rad)
            projected: list[tuple[PdfVectorPathObservation, float, float, float, float]] = []
            for _ang, v, x0, y0, x1, y1, length in cluster:
                u0 = x0 * ca + y0 * sa
                u1 = x1 * ca + y1 * sa
                u_min, u_max = (u0, u1) if u0 <= u1 else (u1, u0)
                w_val = -x0 * sa + y0 * ca
                projected.append((v, u_min, u_max, w_val, length))
            by_angle.append(projected)

        raw_blocks: list[tuple[float, float, float, float, list[PdfVectorPathObservation]]] = []
        for segs in by_angle:
            if len(segs) < 24:
                continue
            segs.sort(key=lambda item: (item[3], item[1]))
            n = len(segs)
            parent = list(range(n))

            def _find(i: int) -> int:
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i

            for i in range(n):
                _vi, u0i, u1i, wi, _li = segs[i]
                for j in range(i + 1, n):
                    _vj, u0j, u1j, wj, _lj = segs[j]
                    if wj - wi > 13.0:
                        break
                    if min(u1i, u1j) - max(u0i, u0j) >= 0.6 * min(u1i - u0i, u1j - u0j):
                        ri, rj = _find(i), _find(j)
                        if ri != rj:
                            parent[rj] = ri

            groups: dict[int, list[int]] = {}
            for i in range(n):
                groups.setdefault(_find(i), []).append(i)

            for idxs in groups.values():
                if len(idxs) < 6:
                    continue
                lens = sorted(segs[i][4] for i in idxs)
                med_len = lens[len(lens) // 2]
                if sum(1 for val in lens if abs(val - med_len) <= 0.15 * med_len) < 0.75 * len(lens):
                    continue
                along_span = max(segs[i][2] for i in idxs) - min(segs[i][1] for i in idxs)
                perp_span = max(segs[i][3] for i in idxs) - min(segs[i][3] for i in idxs)
                if not (28.0 <= along_span <= 78.0 and 10.0 <= perp_span <= 42.0):
                    continue
                if not (1.4 <= along_span / max(perp_span, 1e-6) <= 3.2):
                    continue
                vecs = [segs[i][0] for i in idxs]
                xs = [pt[0] for v in vecs for pt in v.points_pt]
                ys = [pt[1] for v in vecs for pt in v.points_pt]
                raw_blocks.append((along_span, perp_span, 0.5 * (min(xs) + max(xs)), 0.5 * (min(ys) + max(ys)), vecs))

        if len(raw_blocks) < 4:
            continue
        size_bins: dict[tuple[int, int], list[tuple[float, float, float, float, list[PdfVectorPathObservation]]]] = {}
        for blk in raw_blocks:
            size_bins.setdefault((int(round(blk[0] / 4.0)), int(round(blk[1] / 4.0))), []).append(blk)
        best_bin = max(size_bins.values(), key=len)
        if len(best_bin) < 4:
            continue
        modal_a = sum(b[0] for b in best_bin) / len(best_bin)
        modal_p = sum(b[1] for b in best_bin) / len(best_bin)
        for _a, _p, cx, cy, vecs in raw_blocks:
            if abs(_a - modal_a) > 0.22 * modal_a or abs(_p - modal_p) > 0.25 * modal_p:
                continue
            if any(
                ex.page == page and ex.canonical_type == "luminaire" and math.hypot(ex.x_pt - cx, ex.y_pt - cy) <= 20.0
                for ex in candidates.values()
            ):
                continue
            first_id = vecs[0].element_id
            key = f"p{page}:troffer_pattern:{first_id}"
            conf = 0.82
            cand = _EntityCandidate(
                key=key, entity_kind="device", canonical_type="luminaire", tag=None,
                identity_key=f"troffer_pattern:p{page}:{first_id}",
                page=page, x_pt=cx, y_pt=cy, confidence=conf,
                primary_method="pdf-lighting-plan-troffer-pattern",
                shape_recognition={
                    "method": "pdf-lighting-plan-troffer-pattern",
                    "canonical_type": "luminaire",
                    "legend_row_label": "LAY-IN CEILING FIXTURE",
                    "source_element_ids": [v.element_id for v in vecs],
                },
            )
            for v in vecs:
                cand.merge_source(
                    element_id=v.element_id, text=None, symbol_name=None,
                    x_pt=cx, y_pt=cy, confidence=conf,
                    provenance=_provenance(document, element_id=v.element_id, page=page,
                        method="pdf-lighting-plan-troffer-pattern", confidence=conf,
                        source_kind=v.source_kind, attributes={"canonical_type": "luminaire"}),
                    method="pdf-lighting-plan-troffer-pattern",
                )
            cand.provenance.append(_provenance(document, element_id=note_obs.element_id, page=note_obs.page,
                method="pdf-lighting-plan-troffer-note", confidence=conf, attributes={"source_text": note_obs.text}))
            candidates[key] = cand
            matched_vector_ids.update(v.element_id for v in vecs)

def _recognize_legend_shapes(
    document: PdfElectricalDocument,
    *,
    texts: Sequence[PdfTextObservation],
    vectors: Sequence[PdfVectorPathObservation],
    rules: Sequence[SymbolRule],
    ambiguity_margin: float,
) -> tuple[
    dict[str, _EntityCandidate],
    set[str],
    set[str],
    set[str],
    list[dict[str, Any]],
    dict[str, Any],
    dict[int, tuple[_LegendEntry, ...]],
    dict[int, tuple[float, float, float, float]],
]:
    clusters = tuple(
        cluster
        for cluster in _glyph_clusters(document, vectors)
        if _is_glyph_cluster(cluster)
    )
    glyph_vector_ids = {
        element_id
        for cluster in clusters
        for element_id in cluster.source_element_ids
    }
    rows = _legend_row_candidates(
        clusters,
        texts,
        rules,
        ambiguity_margin=ambiguity_margin,
    )
    preferred_regions = _symbol_function_legend_regions(
        document=document,
        texts=texts,
        clusters=clusters,
        vectors=vectors,
        rules=rules,
        ambiguity_margin=ambiguity_margin,
    )
    regions = _detect_legend_regions(
        texts=texts,
        rows=rows,
        clusters=clusters,
        vectors=vectors,
        preferred_regions=preferred_regions,
    )
    large_samples = _oversized_legend_samples(
        document, texts=texts, vectors=vectors, regions=regions,
        rules=rules, ambiguity_margin=ambiguity_margin,
    )
    if large_samples:
        # Re-evaluate ordinary row/region ownership with the recovered samples;
        # all standard ambiguity and rejected-section checks still apply.
        sample_ids = [(sample.page, set(sample.source_element_ids)) for sample in large_samples]
        clusters = (*(cluster for cluster in clusters
                      if not any(cluster.page == page and set(cluster.source_element_ids) <= ids
                                 for page, ids in sample_ids)),
                    *large_samples)
        rows = _legend_row_candidates(clusters, texts, rules, ambiguity_margin=ambiguity_margin)
        preferred_regions = _symbol_function_legend_regions(
            document=document, texts=texts, clusters=clusters, vectors=vectors,
            rules=rules, ambiguity_margin=ambiguity_margin,
        )
        regions = _detect_legend_regions(
            texts=texts, rows=rows, clusters=clusters, vectors=vectors,
            preferred_regions=preferred_regions,
        )
    legend_text_ids = {
        region.heading.element_id
        for region in regions
        if region.heading is not None
    }
    for region in regions:
        legend_text_ids.update(region.header_element_ids)
        for row in region.rows:
            legend_text_ids.update(
                row.label_source_element_ids or (row.label.element_id,)
            )
    prototype_geometry_keys: set[tuple[int, str]] = set()
    # Rows a frame's rejected section dropped keep their glyphs out of the
    # field too: the glyphs are frame samples, not installed devices.
    for region in regions:
        for row in region.dropped_rows:
            prototype_geometry_keys.add((row.cluster.page, row.cluster.geometry_key))
    entries_by_signature: dict[tuple[int, str], list[_LegendEntry]] = {}
    classified_entries_by_page: dict[int, list[_LegendEntry]] = {}
    unresolved: list[dict[str, Any]] = []
    legend_pages = {region.page for region in regions}

    for region in regions:
        for row in region.rows:
            prototype = row.cluster
            label = row.label
            prototype_key = (prototype.page, prototype.geometry_key)
            legend_text_ids.add(label.element_id)
            if prototype_key in prototype_geometry_keys:
                unresolved.append(
                    {
                        "kind": "legend_label",
                        "page": label.page,
                        "source_element_id": label.element_id,
                        "text": label.text,
                        "classification_candidates": list(
                            row.classification_candidates
                        ),
                        "status": "unresolved_legend_geometry",
                        "reason": "legend glyph cluster is claimed by more than one label",
                        "candidate_cluster_geometry_keys": [prototype.geometry_key],
                    }
                )
                continue
            prototype_geometry_keys.add(prototype_key)
            if row.classification is None:
                unresolved.append(
                    {
                        "kind": "legend_label",
                        "page": label.page,
                        "source_element_id": label.element_id,
                        "text": label.text,
                        "classification_candidates": list(
                            row.classification_candidates
                        ),
                        "status": "unresolved_legend_classification",
                        "reason": (
                            "detected legend row has no unique canonical type; "
                            "prototype is retained as legend evidence only"
                        ),
                        "candidate_cluster_geometry_keys": [prototype.geometry_key],
                    }
                )
                continue

            entity_kind, canonical_type, confidence = row.classification
            entry = _LegendEntry(
                entity_kind=entity_kind,
                canonical_type=canonical_type,
                confidence=confidence,
                prototype=prototype,
                label=label,
                region=region,
                label_source_element_ids=(
                    row.label_source_element_ids or (label.element_id,)
                ),
            )
            entries_by_signature.setdefault(
                (prototype.page, prototype.shape_signature), []
            ).append(entry)
            classified_entries_by_page.setdefault(prototype.page, []).append(entry)

    texts_by_page: dict[int, list[PdfTextObservation]] = {}
    for text in texts:
        texts_by_page.setdefault(text.page, []).append(text)

    # Multi-symbol legend rows inside ruled frames (for example wall/ceiling
    # variants drawn side by side in the symbol column to the left of one
    # description label) leave the left-hand variant unclaimed by 1:1 row
    # pairing. Register such same-row co-symbol clusters under the row's
    # classification, preserving any interior glyph code so coded co-symbols
    # cannot cross-match uncoded field glyphs.
    clusters_by_page_all: dict[int, list[_VectorCluster]] = {}
    for cluster in clusters:
        clusters_by_page_all.setdefault(cluster.page, []).append(cluster)
    for region in regions:
        if region.table_bbox_pt is None:
            continue
        fx0, fy0, fx1, fy1 = region.table_bbox_pt
        page_texts = texts_by_page.get(region.page, ())
        page_clusters = clusters_by_page_all.get(region.page, ())
        for row in region.rows:
            if row.classification is None:
                continue
            primary = row.cluster
            primary_interior = _cluster_interior_code(primary.bbox_pt, page_texts)
            primary_code = primary_interior[0] if primary_interior is not None else None
            if primary_code is None:
                continue
            entity_kind, canonical_type, confidence = row.classification
            for candidate in page_clusters:
                cand_key = (candidate.page, candidate.geometry_key)
                if cand_key in prototype_geometry_keys:
                    continue
                cx0, cy0, cx1, cy1 = candidate.bbox_pt
                if not (fx0 - 1.0 <= cx0 and cx1 <= fx1 + 1.0 and fy0 - 1.0 <= cy0 and cy1 <= fy1 + 1.0):
                    continue
                if candidate.bbox_pt[2] >= primary.bbox_pt[0]:
                    continue
                if abs(candidate.center_pt[1] - primary.center_pt[1]) > _LEGEND_ROW_VERTICAL_TOLERANCE_PT:
                    continue
                if row.label.x_pt - candidate.bbox_pt[2] > _LEGEND_LABEL_HORIZONTAL_DISTANCE_PT:
                    continue
                cand_interior = _cluster_interior_code(candidate.bbox_pt, page_texts)
                cand_code = cand_interior[0] if cand_interior is not None else None
                if cand_code != primary_code:
                    continue
                prototype_geometry_keys.add(cand_key)
                if cand_interior is not None:
                    legend_text_ids.update(cand_interior[1])
                co_entry = _LegendEntry(
                    entity_kind=entity_kind,
                    canonical_type=canonical_type,
                    confidence=confidence,
                    prototype=candidate,
                    label=row.label,
                    region=region,
                    label_source_element_ids=(
                        row.label_source_element_ids or (row.label.element_id,)
                    ),
                    interior_code=cand_code,
                )
                entries_by_signature.setdefault(
                    (candidate.page, candidate.shape_signature), []
                ).append(co_entry)
                classified_entries_by_page.setdefault(candidate.page, []).append(co_entry)

    legend_by_signature: dict[tuple[int, str], _LegendEntry] = {}
    for (page, signature), entries in sorted(entries_by_signature.items()):
        classifications = {
            (entry.entity_kind, entry.canonical_type)
            for entry in entries
        }
        if len(classifications) != 1:
            page_texts = texts_by_page.get(page, ())
            coded_groups: dict[str, list[tuple[_LegendEntry, tuple[str, ...]]]] = {}
            all_coded = True
            for entry in entries:
                interior = _cluster_interior_code(entry.prototype.bbox_pt, page_texts)
                if interior is None:
                    all_coded = False
                    break
                code, code_text_ids = interior
                coded_groups.setdefault(code, []).append((entry, code_text_ids))
            if all_coded and all(
                len(
                    {
                        (item[0].entity_kind, item[0].canonical_type)
                        for item in group
                    }
                )
                == 1
                for group in coded_groups.values()
            ):
                for code, group in sorted(coded_groups.items()):
                    best_entry, code_text_ids = sorted(
                        group,
                        key=lambda item: (
                            -item[0].confidence,
                            item[0].label.element_id,
                            item[0].prototype.geometry_key,
                        ),
                    )[0]
                    legend_text_ids.update(code_text_ids)
                    legend_by_signature[(page, f"{signature}:code={code}")] = _LegendEntry(
                        entity_kind=best_entry.entity_kind,
                        canonical_type=best_entry.canonical_type,
                        confidence=best_entry.confidence,
                        prototype=best_entry.prototype,
                        label=best_entry.label,
                        region=best_entry.region,
                        label_source_element_ids=best_entry.label_source_element_ids,
                        interior_code=code,
                    )
                continue
            for entry in entries:
                unresolved.append(
                    {
                        "kind": "legend_glyph",
                        "page": entry.prototype.page,
                        "source_element_id": entry.prototype.source_element_ids[0],
                        "source_element_ids": list(entry.prototype.source_element_ids),
                        "shape_signature": signature,
                        "legend_label_element_id": entry.label.element_id,
                        "legend_label": entry.label.text,
                        "status": "unresolved_legend_classification",
                        "reason": "the same legend glyph shape maps to conflicting types",
                        "classification_candidates": [
                            {
                                "entity_kind": kind,
                                "canonical_type": canonical_type,
                            }
                            for kind, canonical_type in sorted(classifications)
                        ],
                    }
                )
            continue
        legend_by_signature[(page, signature)] = sorted(
            entries,
            key=lambda entry: (
                -entry.confidence,
                entry.label.element_id,
                entry.prototype.geometry_key,
            ),
        )[0]

    legend_entries_by_page: dict[int, list[_LegendEntry]] = {}
    for (page, _signature), entry in sorted(legend_by_signature.items()):
        legend_entries_by_page.setdefault(page, []).append(entry)

    active_legend_pages = {
        page for page, _signature in legend_by_signature
    }
    aliases_by_page = _legend_page_aliases(regions, texts)
    references, unresolved_references = _resolve_explicit_legend_references(
        texts=texts,
        aliases_by_page=aliases_by_page,
        active_legend_pages=active_legend_pages,
    )
    unresolved.extend(unresolved_references)
    legend_text_ids.update(reference.source_element_id for reference in references)
    references_by_page: dict[int, list[_LegendReference]] = {}
    for reference in references:
        references_by_page.setdefault(reference.page, []).append(reference)

    # Glyphs drawn inside a legend frame or legend table are legend samples,
    # never installed devices. A glyph straddling a frame rule is treated as
    # inside too: only its center inside would let a sample drawn over the
    # bottom rule leak out as an installed device. A frame can still be far
    # larger than the legend's own rows (a ruled viewport around an unframed
    # legend), so the exclusion follows the rows: a row prototype, or a
    # cluster of a known row's shape near that row, is a sample; a cluster
    # near the rows but matching none is legend linework, kept out of the
    # field and reported as unresolved; a cluster far from every row stays a
    # field candidate and keeps its own chance to match or fail closed.
    legend_boxes = {
        region.page: region.table_bbox_pt
        for region in regions
        if region.table_bbox_pt is not None
    }
    legend_boxes_by_page: dict[int, list[tuple[float, float, float, float]]] = {}
    unframed_symbol_columns_by_page: dict[int, list[tuple[float, float, float, float]]] = {}
    for region in regions:
        if region.table_bbox_pt is not None:
            legend_boxes_by_page.setdefault(region.page, []).append(region.table_bbox_pt)
        elif len(region.rows) >= 2:
            sym_x0 = min(row.cluster.bbox_pt[0] for row in region.rows)
            sym_x1 = max(row.cluster.bbox_pt[2] for row in region.rows)
            sym_y0 = min(row.cluster.bbox_pt[1] for row in region.rows)
            sym_y1 = max(row.cluster.bbox_pt[3] for row in region.rows)
            if (
                region.heading is not None
                and sym_y1 < region.heading.y_pt <= sym_y1 + 250.0
            ):
                sym_y1 = region.heading.y_pt
            unframed_symbol_columns_by_page.setdefault(region.page, []).append(
                (sym_x0 - 8.0, sym_y0 - 12.0, sym_x1 + 8.0, sym_y1 + 12.0)
            )

    def cluster_inside_legend_frame(
        cluster: _VectorCluster,
    ) -> bool:
        cx0, cy0, cx1, cy1 = cluster.bbox_pt
        cx, cy = cluster.center_pt
        in_framed_box = any(
            cx0 <= x1 and cx1 >= x0 and cy0 <= y1 and cy1 >= y0
            for x0, y0, x1, y1 in legend_boxes_by_page.get(cluster.page, ())
        )
        in_unframed_col = any(
            x0 <= cx <= x1 and y0 <= cy <= y1
            for x0, y0, x1, y1 in unframed_symbol_columns_by_page.get(cluster.page, ())
        )
        if not in_framed_box and not in_unframed_col:
            return False
        if (cluster.page, cluster.geometry_key) in prototype_geometry_keys:
            return True
        if in_framed_box:
            page_entries = legend_entries_by_page.get(cluster.page, ())
            near_rows = [
                entry
                for entry in page_entries
                if _distance_pt(
                    cx,
                    cy,
                    entry.prototype.center_pt[0],
                    entry.prototype.center_pt[1],
                )
                <= _LEGEND_FRAME_SAMPLE_RADIUS_PT
            ]
            if not near_rows and not in_unframed_col:
                return False
            if any(
                entry.prototype.shape_signature == cluster.shape_signature
                for entry in near_rows
            ):
                return True
        if (cluster.page, cluster.geometry_key) not in inframe_unpaired_reported:
            inframe_unpaired_reported.add((cluster.page, cluster.geometry_key))
            unresolved.append(
                {
                    "kind": "vector_cluster",
                    "page": cluster.page,
                    "source_element_id": cluster.source_element_ids[0],
                    "source_element_ids": list(cluster.source_element_ids),
                    "position_pt": {
                        "x": cx,
                        "y": cy,
                    },
                    "bbox_pt": list(cluster.bbox_pt),
                    "shape_signature": cluster.shape_signature,
                    "status": "unresolved_identity",
                    "reason": (
                        "cluster inside a legend frame is no legend row and no "
                        "sample of a legend row; it cannot claim a device identity"
                    ),
                }
            )
        return True

    inframe_unpaired_reported: set[tuple[int, str]] = set()
    inframe_excluded_counts: dict[int, int] = {}
    for cluster in clusters:
        if cluster_inside_legend_frame(cluster):
            inframe_excluded_counts[cluster.page] = (
                inframe_excluded_counts.get(cluster.page, 0) + 1
            )

    # Text inside a legend frame that no legend row claimed (a stray note, a
    # leftover annotation) must not claim a device identity through the text
    # rules either. Keep it as unresolved evidence instead.
    for text in texts:
        if text.element_id in legend_text_ids or text.page not in legend_boxes_by_page:
            continue
        if not any(
            box[0] <= text.x_pt <= box[2] and box[1] <= text.y_pt <= box[3]
            for box in legend_boxes_by_page[text.page]
        ):
            continue
        if _field_modifier_text(" ".join(text.text.split())) is not None:
            continue
        if not _text_entity_hits(text.text):
            continue
        legend_text_ids.add(text.element_id)
        unresolved.append(
            {
                "kind": "text",
                "page": text.page,
                "source_element_id": text.element_id,
                "text": text.text,
                "position_pt": {"x": text.x_pt, "y": text.y_pt},
                "status": "unresolved_identity",
                "reason": (
                    "text inside a legend frame did not join a legend row and "
                    "cannot claim a device identity"
                ),
            }
        )

    field_clusters = _prepare_field_clusters(
        tuple(
            cluster
            for cluster in clusters
            if not cluster_inside_legend_frame(cluster)
        ),
        prototype_geometry_keys=prototype_geometry_keys,
        legend_entries_by_page=legend_entries_by_page,
        references_by_page=references_by_page,
        texts=texts,
    )

    screened_vector_ids = _screened_background_vector_ids(vectors)
    legend_recognition = {
        "regions": [
            {
                "page": region.page,
                "method": region.method,
                "confidence": region.confidence,
                "heading_element_id": (
                    region.heading.element_id if region.heading is not None else None
                ),
                "heading_text": (
                    region.heading.text if region.heading is not None else None
                ),
                "row_count": len(region.rows),
                "classified_row_count": sum(
                    row.classification is not None for row in region.rows
                ),
                "sheet_aliases": list(aliases_by_page.get(region.page, ())),
                **(
                    {
                        "header_element_ids": list(region.header_element_ids),
                        "table_bbox_pt": list(region.table_bbox_pt),
                    }
                    if region.header_element_ids
                    and region.table_bbox_pt is not None
                    else {}
                ),
                **(
                    {
                        "frame_provenance": [
                            dict(item)
                            for item in region.frame_provenance
                        ]
                    }
                    if region.frame_provenance
                    else {}
                ),
                **(
                    {
                        "legend_frame": {
                            **dict(region.legend_frame),
                            "inframe_glyph_clusters_excluded": (
                                inframe_excluded_counts.get(region.page, 0)
                            ),
                        }
                    }
                    if region.legend_frame is not None
                    else {}
                ),
            }
            for region in regions
        ],
        "frame_rederivations": [
            {
                "page": region.page,
                **dict(item),
            }
            for region in regions
            for item in region.frame_provenance
        ],
        "explicit_cross_sheet_references": [
            {
                "page": reference.page,
                "source_element_id": reference.source_element_id,
                "text": reference.text,
                "target_alias": reference.target_alias,
                "legend_page": reference.legend_page,
            }
            for reference in references
        ],
        # Screened (translucent) paths cluster among themselves and stay in
        # play; say how many there are so the split stays visible.
        **(
            {
                "screened_background": {
                    "vector_count": len(screened_vector_ids),
                    "pages": sorted(
                        {
                            vector.page
                            for vector in vectors
                            if vector.element_id in screened_vector_ids
                        }
                    ),
                }
            }
            if screened_vector_ids
            else {}
        ),
    }

    candidates: dict[str, _EntityCandidate] = {}
    matched_vector_ids: set[str] = {
        element_id
        for cluster in clusters
        if (cluster.page, cluster.geometry_key) in prototype_geometry_keys
        for element_id in cluster.source_element_ids
    }

    single_line_heading_re = re.compile(
        r"\b(?:SINGLE[\s-]+LINE|ONE[\s-]+LINE|RISER)\b",
        re.IGNORECASE,
    )
    single_line_sheet_re = re.compile(
        r"^\s*(?:(?:EXISTING|NEW|ELECTRICAL|POWER|MAIN|NORMAL|EMERGENCY)\s+)*"
        r"(?:SINGLE[\s-]+LINE|ONE[\s-]+LINE|RISER)\s+(?:DIAGRAM|SCHEMATIC|PLAN|DRAWING)"
        r"(?:\s*\d+)?\s*$",
        re.IGNORECASE,
    )
    single_line_pages: set[int] = {
        obs.page
        for obs in texts
        if single_line_sheet_re.fullmatch(" ".join(obs.text.split()))
        and not _LEGEND_REFERENCE_CUE_RE.search(obs.text)
    }

    def _remote_entries_for_page(legend_page: int, target_page: int) -> Sequence[_LegendEntry]:
        entries = legend_entries_by_page.get(legend_page, ())
        if not entries:
            return entries
        if target_page in single_line_pages:
            single_line_only = tuple(
                e
                for e in entries
                if e.region.heading is not None
                and single_line_heading_re.search(e.region.heading.text)
            )
            return single_line_only
        non_single_line = tuple(
            e
            for e in entries
            if not (
                e.region.heading is not None
                and single_line_heading_re.search(e.region.heading.text)
            )
        )
        return non_single_line or entries

    legend_only_pages = _legend_only_pages(texts, legend_entries_by_page.keys())

    # Closed single-vector glyphs (such as circle-with-letter symbols) that touch
    # branch wires get dropped by _cluster_small_vector_glyphs because the unioned
    # bbox exceeds _GLYPH_PATH_MAX_EXTENT_PT. When a page has active text-coded
    # legend entries (locally or via explicit cross-sheet reference), rescue closed
    # single-vector loops whose scale matches a text-coded prototype and whose
    # interior contains one of its exact legend codes.
    field_cluster_vector_ids = {
        element_id
        for cluster in field_clusters
        for element_id in cluster.source_element_ids
    } | matched_vector_ids
    vectors_by_page: dict[int, list[PdfVectorPathObservation]] = {}
    for vector in vectors:
        vectors_by_page.setdefault(vector.page, []).append(vector)
    rescued_clusters: list[_VectorCluster] = []
    for page, page_vectors in sorted(vectors_by_page.items()):
        if page in legend_only_pages:
            continue
        active_coded_entries = [
            entry
            for entry in legend_entries_by_page.get(page, ())
            if entry.interior_code is not None
        ]
        for ref in references_by_page.get(page, ()):
            active_coded_entries.extend(
                entry
                for entry in _remote_entries_for_page(ref.legend_page, page)
                if entry.interior_code is not None
            )
        if not active_coded_entries:
            continue
        active_codes = {
            entry.interior_code
            for entry in active_coded_entries
            if entry.interior_code is not None
        }
        proto_widths = [
            entry.prototype.bbox_pt[2] - entry.prototype.bbox_pt[0]
            for entry in active_coded_entries
        ]
        proto_heights = [
            entry.prototype.bbox_pt[3] - entry.prototype.bbox_pt[1]
            for entry in active_coded_entries
        ]
        min_w = min(proto_widths) * 0.5
        max_w = max(proto_widths) * 2.0
        min_h = min(proto_heights) * 0.5
        max_h = max(proto_heights) * 2.0
        page_texts = texts_by_page.get(page, ())
        for vector in page_vectors:
            if (
                vector.element_id in field_cluster_vector_ids
                or vector.element_id in screened_vector_ids
            ):
                continue
            pts = vector.points_pt
            if len(pts) < 4:
                continue
            is_closed_loop = vector.closed or (
                math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 0.5
            )
            if not is_closed_loop:
                continue
            vb = _vector_bbox(vector)
            w = vb[2] - vb[0]
            h = vb[3] - vb[1]
            if not (min_w <= w <= max_w and min_h <= h <= max_h):
                continue
            interior = _cluster_interior_code(vb, page_texts)
            if interior is None or interior[0] not in active_codes:
                continue
            candidate_cluster = _make_vector_cluster((vector,))
            if cluster_inside_legend_frame(candidate_cluster):
                continue
            rescued_clusters.append(candidate_cluster)
            field_cluster_vector_ids.add(vector.element_id)
    if rescued_clusters:
        field_clusters = (*field_clusters, *rescued_clusters)

    for cluster in field_clusters:
        if cluster.page in legend_only_pages:
            continue
        legend_entry, match_diagnostics = _match_cluster_to_legend_entries(
            cluster,
            legend_entries_by_page.get(cluster.page, ()),
            texts=texts,
        )
        reference: _LegendReference | None = None
        if legend_entry is None:
            remote_matches: list[
                tuple[_LegendReference, _LegendEntry, dict[str, Any]]
            ] = []
            remote_diagnostics: list[
                tuple[_LegendReference, dict[str, Any]]
            ] = []
            for candidate_reference in references_by_page.get(cluster.page, ()):
                remote_entry, diagnostics = _match_cluster_to_legend_entries(
                    cluster,
                    _remote_entries_for_page(
                        candidate_reference.legend_page,
                        cluster.page,
                    ),
                    texts=texts,
                )
                remote_diagnostics.append((candidate_reference, diagnostics))
                if remote_entry is not None:
                    remote_matches.append(
                        (candidate_reference, remote_entry, diagnostics)
                    )
            if remote_matches:
                remote_classifications = {
                    (entry.entity_kind, entry.canonical_type)
                    for _reference, entry, _diagnostics in remote_matches
                }
                if len(remote_classifications) != 1:
                    conflict_match_diagnostics = dict(
                        sorted(
                            remote_matches,
                            key=lambda item: (
                                -float(item[2].get("nearest_score") or -1.0),
                                item[0].legend_page,
                                item[0].source_element_id,
                            ),
                        )[0][2]
                    )
                    conflict_match_diagnostics["reason"] = "tie within margin"
                    unresolved.append(
                        {
                            "kind": "vector_cluster",
                            "page": cluster.page,
                            "source_element_id": cluster.source_element_ids[0],
                            "source_element_ids": list(cluster.source_element_ids),
                            "position_pt": {
                                "x": cluster.center_pt[0],
                                "y": cluster.center_pt[1],
                            },
                            "bbox_pt": list(cluster.bbox_pt),
                            "shape_signature": cluster.shape_signature,
                            "match_diagnostics": conflict_match_diagnostics,
                            "status": "unresolved_classification",
                            "reason": (
                                "explicitly referenced legend sheets map the same glyph "
                                "shape to conflicting types"
                            ),
                            "classification_candidates": [
                                {
                                    "entity_kind": kind,
                                    "canonical_type": canonical_type,
                                }
                                for kind, canonical_type in sorted(
                                    remote_classifications
                                )
                            ],
                            "recognition_provenance": {
                                "method": "explicit-cross-sheet-legend-geometry-match",
                                "legend_scope": "explicit-cross-sheet-reference",
                                "page": cluster.page,
                                "referenced_legend_pages": sorted(
                                    {
                                        item.legend_page
                                        for item, _entry, _diagnostics in remote_matches
                                    }
                                ),
                                "match_diagnostics": [
                                    {
                                        "legend_page": item.legend_page,
                                        **diagnostics,
                                    }
                                    for item, _entry, diagnostics in remote_matches
                                ],
                            },
                        }
                    )
                    continue
                reference, legend_entry, match_diagnostics = sorted(
                    remote_matches,
                    key=lambda item: (
                        -float(item[2].get("score") or 0.0),
                        -item[1].confidence,
                        item[0].legend_page,
                        item[0].source_element_id,
                        item[1].label.element_id,
                    ),
                )[0]
            elif remote_diagnostics:
                best_remote = max(
                    remote_diagnostics,
                    key=lambda item: (
                        float(item[1].get("score") or -1.0),
                        -item[0].legend_page,
                        item[0].source_element_id,
                    ),
                )
                if (
                    match_diagnostics.get("score") is None
                    or float(best_remote[1].get("score") or -1.0)
                    > float(match_diagnostics.get("score") or -1.0)
                ):
                    match_diagnostics = dict(best_remote[1])
                    match_diagnostics["legend_page"] = best_remote[0].legend_page

        if legend_entry is None:
            page_references = references_by_page.get(cluster.page, ())
            if page_references:
                reason = (
                    "explicitly referenced legend sheet has no unique matching "
                    "type for glyph"
                )
                recognition_provenance: dict[str, Any] = {
                    "method": "explicit-cross-sheet-legend-geometry-match",
                    "legend_scope": "explicit-cross-sheet-reference",
                    "page": cluster.page,
                    "referenced_legend_pages": sorted(
                        {item.legend_page for item in page_references}
                    ),
                    "reference_element_ids": sorted(
                        {item.source_element_id for item in page_references}
                    ),
                    "match_diagnostics": match_diagnostics,
                }
            else:
                reason = (
                    "page has no recognized legend; glyph remains unresolved and "
                    "cross-page legend inheritance is disabled"
                    if cluster.page not in legend_pages
                    else "glyph cluster has no unique matching type in the sheet legend"
                )
                recognition_provenance = {
                    "method": "sheet-local-legend-geometry-match",
                    "legend_scope": "same-page-only",
                    "page": cluster.page,
                    "page_has_recognized_legend": cluster.page in legend_pages,
                }
                if cluster.page in legend_pages:
                    recognition_provenance["match_diagnostics"] = match_diagnostics
            unresolved.append(
                {
                    "kind": "vector_cluster",
                    "page": cluster.page,
                    "source_element_id": cluster.source_element_ids[0],
                    "source_element_ids": list(cluster.source_element_ids),
                    "position_pt": {
                        "x": cluster.center_pt[0],
                        "y": cluster.center_pt[1],
                    },
                    "bbox_pt": list(cluster.bbox_pt),
                    "shape_signature": cluster.shape_signature,
                    "match_diagnostics": match_diagnostics,
                    "status": "unresolved_classification",
                    "reason": reason,
                    "recognition_provenance": recognition_provenance,
                }
            )
            continue

        legend_scope = (
            "explicit-cross-sheet-reference"
            if reference is not None
            else "same-page-only"
        )
        match_score = float(match_diagnostics.get("score") or 0.0)
        confidence = min(
            match_score,
            legend_entry.confidence,
            0.88 if reference is not None else 1.0,
        )
        prototype = legend_entry.prototype
        label = legend_entry.label
        region = legend_entry.region
        key = f"p{cluster.page}:shape:{cluster.geometry_key}"
        shape_recognition: dict[str, Any] = {
            "method": (
                "explicit-cross-sheet-legend-geometry-match"
                if reference is not None
                else "sheet-legend-geometry-match"
            ),
            "legend_scope": legend_scope,
            "legend_detection_method": region.method,
            "legend_detection_confidence": region.confidence,
            "shape_signature": cluster.shape_signature,
            "source_geometry_key": cluster.geometry_key,
            "legend_label_element_id": label.element_id,
            "legend_page": label.page,
            "legend_label": label.text,
            "legend_row_label": label.text,
            "canonical_type": legend_entry.canonical_type,
            "match_diagnostics": match_diagnostics,
            "legend_source_element_ids": list(prototype.source_element_ids),
            "source_element_ids": list(cluster.source_element_ids),
            "confidence": {
                "score": match_diagnostics.get("score"),
                "margin": match_diagnostics.get("margin"),
            },
        }
        if cluster.cleanup_actions:
            shape_recognition["cluster_cleanup"] = list(cluster.cleanup_actions)
        if cluster.excluded_source_element_ids:
            shape_recognition["excluded_source_element_ids"] = list(
                cluster.excluded_source_element_ids
            )
        if cluster.stripped_text_tags:
            shape_recognition["stripped_text_tags"] = list(
                cluster.stripped_text_tags
            )
            shape_recognition["tags"] = list(cluster.stripped_text_tags)
        if region.heading is not None:
            shape_recognition["legend_header_element_id"] = region.heading.element_id
            shape_recognition["legend_header_text"] = region.heading.text
        if reference is not None:
            shape_recognition.update(
                {
                    "legend_reference_element_id": reference.source_element_id,
                    "legend_reference_text": reference.text,
                    "legend_reference_target": reference.target_alias,
                }
            )
        label_source_element_ids = (
            legend_entry.label_source_element_ids or (label.element_id,)
        )
        if len(label_source_element_ids) > 1:
            shape_recognition["legend_label_element_ids"] = list(
                label_source_element_ids
            )

        status_evidence = _field_status_for_cluster(cluster, texts)
        if status_evidence is not None:
            status_observation, status_code, status_meaning = status_evidence
            shape_recognition.update(
                {
                    "status": status_code,
                    "status_meaning": status_meaning,
                    "status_source_element_id": status_observation.element_id,
                }
            )

        candidate = _EntityCandidate(
            key=key,
            entity_kind=legend_entry.entity_kind,
            canonical_type=legend_entry.canonical_type,
            tag=None,
            identity_key=f"geometry:p{cluster.page}:{cluster.geometry_key}",
            page=cluster.page,
            x_pt=cluster.center_pt[0],
            y_pt=cluster.center_pt[1],
            confidence=confidence,
            primary_method="pdf-legend-shape-match",
            shape_recognition=shape_recognition,
        )
        for vector in cluster.vectors:
            candidate.merge_source(
                element_id=vector.element_id,
                text=None,
                symbol_name=None,
                x_pt=cluster.center_pt[0],
                y_pt=cluster.center_pt[1],
                confidence=confidence,
                provenance=_provenance(
                    document,
                    element_id=vector.element_id,
                    page=cluster.page,
                    method="pdf-legend-shape-match",
                    confidence=confidence,
                    source_kind=vector.source_kind,
                    attributes={
                        "shape_signature": cluster.shape_signature,
                        "source_geometry_key": cluster.geometry_key,
                        "legend_scope": legend_scope,
                        "legend_page": label.page,
                        "legend_label_element_id": label.element_id,
                        "legend_label": label.text,
                        "legend_row_label": label.text,
                        "canonical_type": legend_entry.canonical_type,
                        "match_diagnostics": match_diagnostics,
                        "legend_detection_method": region.method,
                        "legend_source_element_ids": list(
                            prototype.source_element_ids
                        ),
                    },
                ),
                method="pdf-legend-shape-match",
            )
        for label_element_id in label_source_element_ids:
            if label_element_id not in candidate.source_element_ids:
                candidate.source_element_ids.append(label_element_id)
        if status_evidence is not None:
            status_observation, status_code, status_meaning = status_evidence
            if status_observation.element_id not in candidate.source_element_ids:
                candidate.source_element_ids.append(status_observation.element_id)
            candidate.provenance.append(
                _provenance(
                    document,
                    element_id=status_observation.element_id,
                    page=status_observation.page,
                    method="pdf-field-status-tag",
                    confidence=0.92,
                    attributes={
                        "source_text": status_observation.text,
                        "status": status_code,
                        "status_meaning": status_meaning,
                        "source_geometry_key": cluster.geometry_key,
                    },
                )
            )
        label_attributes: dict[str, Any] = {
            "source_text": label.text,
            "legend_row_label": label.text,
            "canonical_type": legend_entry.canonical_type,
            "shape_signature": cluster.shape_signature,
            "legend_scope": legend_scope,
            "legend_detection_method": region.method,
            "match_diagnostics": match_diagnostics,
        }
        if region.heading is not None:
            label_attributes["legend_header_element_id"] = region.heading.element_id
        candidate.provenance.append(
            _provenance(
                document,
                element_id=label.element_id,
                page=label.page,
                method="pdf-sheet-legend-type-label",
                confidence=legend_entry.confidence,
                attributes=label_attributes,
            )
        )
        if reference is not None:
            if reference.source_element_id not in candidate.source_element_ids:
                candidate.source_element_ids.append(reference.source_element_id)
            candidate.provenance.append(
                _provenance(
                    document,
                    element_id=reference.source_element_id,
                    page=reference.page,
                    method="pdf-explicit-legend-sheet-reference",
                    confidence=0.95,
                    attributes={
                        "source_text": reference.text,
                        "reference_target": reference.target_alias,
                        "legend_page": reference.legend_page,
                        "shape_signature": cluster.shape_signature,
                    },
                )
            )
        candidates[key] = candidate
        matched_vector_ids.update(cluster.source_element_ids)

    _recognize_legend_text_tokens(
        document,
        texts=texts,
        rules=rules,
        ambiguity_margin=ambiguity_margin,
        regions=regions,
        references_by_page=references_by_page,
        legend_boxes=legend_boxes,
        legend_text_ids=legend_text_ids,
        candidates=candidates,
    )
    _recognize_lighting_plan_troffer_patterns(
        document,
        texts=texts,
        vectors=vectors,
        screened_vector_ids=screened_vector_ids,
        matched_vector_ids=matched_vector_ids,
        legend_boxes=legend_boxes,
        candidates=candidates,
    )

    return (
        candidates,
        matched_vector_ids,
        glyph_vector_ids,
        legend_text_ids,
        unresolved,
        legend_recognition,
        {
            page: tuple(
                sorted(
                    entries,
                    key=lambda entry: (
                        entry.canonical_type,
                        entry.label.element_id,
                        entry.prototype.geometry_key,
                    ),
                )
            )
            for page, entries in sorted(classified_entries_by_page.items())
        },
        legend_boxes,
    )

def _extract_voltage(texts: Iterable[str]) -> tuple[float | None, str | None]:
    best_values: tuple[float, ...] = ()
    raw_system: str | None = None
    for text in texts:
        match = _VOLTAGE_RE.search(text)
        if not match:
            continue
        scale = 1000.0 if (match.group("unit") or "").upper() == "KV" else 1.0
        values = [float(match.group("v1")) * scale]
        if match.group("v2"):
            values.append(float(match.group("v2")) * scale)
        candidate = tuple(values)
        if (
            max(candidate) > max(best_values, default=0.0)
            or (
                max(candidate) == max(best_values, default=0.0)
                and len(candidate) > len(best_values)
            )
        ):
            best_values = candidate
            raw_system = match.group(0).replace(" ", "").upper()
    if not best_values:
        return None, None
    phase: str | None = None
    for text in texts:
        phase_match = _PHASE_RE.search(text)
        if phase_match:
            phase = phase_match.group("phase")
            break
    if phase is None:
        for text in texts:
            tabular_match = _TABULAR_PHASE_RE.search(text)
            if tabular_match:
                phase = tabular_match.group("phase_pw") or tabular_match.group("phase_colon")
                break
    system = raw_system + (f"-{phase}ph" if phase else "")
    return max(best_values), system


def _mounting_heights_m(texts: Iterable[str]) -> list[float]:
    values: set[float] = set()
    for text in texts:
        foot_matches = tuple(_MOUNT_FT_RE.finditer(text))
        for match in foot_matches:
            feet = float(match.group("feet"))
            inches = float(match.group("inches") or 0.0)
            values.add(round((feet * 12.0 + inches) * 0.0254, 6))
        for match in _MOUNT_IN_RE.finditer(text):
            if any(
                match.start() < foot_match.end() and foot_match.start() < match.end()
                for foot_match in foot_matches
            ):
                continue
            values.add(round(float(match.group("value")) * 0.0254, 6))
    return sorted(values)


def _host_hints(texts: Iterable[str]) -> list[str]:
    joined = " ".join(texts).upper()
    hints: set[str] = set()
    if _MOUNTING_WALL_RE.search(joined):
        hints.add("wall")
    if _MOUNTING_CEILING_RE.search(joined):
        hints.add("ceiling")
    if _MOUNTING_FLOOR_RE.search(joined):
        hints.add("floor")
    if _MOUNTING_POLE_RE.search(joined):
        hints.add("pole")
    return sorted(hints)


def _looks_like_note(text: str) -> bool:
    upper = text.upper()
    return bool(
        _NOTE_PREFIX_RE.match(upper)
        or " AFF" in upper
        or "MOUNT" in upper
        or " MTD" in upper
    )


class _SegmentPath(NamedTuple):
    """A two-point stand-in path for a wall-evidence segment."""

    page: int
    points_pt: tuple[tuple[float, float], ...]
    closed: bool = False


def _validate_wall_evidence_binding(
    document: PdfElectricalDocument,
    wall_evidence: SourceWallEvidence,
) -> None:
    """Refuse a handoff that does not bind to this exact extraction.

    The handoff claims one page of one fingerprinted source document. Both
    lanes hash the same PDF bytes, so the handoff binds when its content
    sha-256 equals the digest embedded in the document's source id, or when
    the caller pinned both extractions to the same logical source id. A
    stale hash or a foreign source is a hard refusal: applying architecture
    evidence to the wrong extraction would be worse than having none.
    """

    embedded = (
        document.source_id.removeprefix("sha256:")
        if document.source_id.startswith("sha256:")
        else None
    )
    bound_by_hash = embedded is not None and embedded == wall_evidence.content_sha256
    bound_by_id = wall_evidence.source_id == document.source_id
    if not bound_by_hash and not bound_by_id:
        raise ElectricalPdfError(
            "wall evidence was extracted from a different source: handoff "
            f"source_id {wall_evidence.source_id!r} (sha256 "
            f"{wall_evidence.content_sha256[:12]}...) does not match document "
            f"source_id {document.source_id!r}; re-extract the architecture "
            "classification from the same PDF"
        )
    if bound_by_id and embedded is not None and embedded != wall_evidence.content_sha256:
        raise ElectricalPdfError(
            "stale wall evidence: handoff content sha256 "
            f"{wall_evidence.content_sha256[:12]}... does not match the "
            "document bytes behind the same source id; the classification "
            "predates a PDF revision"
        )
    if wall_evidence.page_number > document.page_count:
        raise ElectricalPdfError(
            f"wall evidence page {wall_evidence.page_number} is outside this "
            f"document ({document.page_count} page(s))"
        )


def _wall_chains_by_page(
    wall_evidence: SourceWallEvidence | None,
) -> dict[int, tuple[Any, ...]]:
    if wall_evidence is None:
        return {}
    return {wall_evidence.page_number: wall_evidence.chains}


def _segment_is_symbol_stroke(
    segment: Any,
    outline: PdfVectorPathObservation,
    tolerance_pt: float,
) -> bool:
    """Whether a classified segment coincides with a symbol outline stroke."""

    path = _SegmentPath(page=outline.page, points_pt=(segment.start_pt, segment.end_pt))
    if not _paths_touch(path, outline, tolerance_pt=tolerance_pt):
        return False
    middle = (
        (segment.start_pt[0] + segment.end_pt[0]) / 2.0,
        (segment.start_pt[1] + segment.end_pt[1]) / 2.0,
    )
    return _point_path_distance_pt(middle, outline) <= tolerance_pt


def _vector_is_chain_stroke(
    vector: PdfVectorPathObservation,
    chains: Sequence[Any],
    tolerance_pt: float,
) -> bool:
    """Whether a component vector is one of the chain's own claimed strokes.

    Connectivity assembly absorbs the wall's own linework into the run, so
    "the run touches the chain" is trivially true once that happened. The
    conflict question is whether the run's OTHER vectors contact the
    classified geometry, which needs the chain's own strokes excluded.
    """

    for chain in chains:
        for segment in chain.segments:
            path = _SegmentPath(
                page=vector.page,
                points_pt=(segment.start_pt, segment.end_pt),
            )
            if all(
                _point_path_distance_pt(point, path) <= tolerance_pt
                for point in (vector.points_pt[0], vector.points_pt[-1])
            ):
                return True
    return False


def _wall_chain_conflict(
    component: Sequence[PdfVectorPathObservation],
    chains: Sequence[Any],
    *,
    own_symbol_outlines: Sequence[PdfVectorPathObservation],
    tolerance_pt: float,
) -> Any | None:
    """The classified wall chain this branch run contacts, if any.

    Purely source-evidence driven: geometry contact between the run's own
    vectors (not the wall's absorbed strokes, not the device's own
    recognized symbol outline) and a positively classified wall chain is a
    conflict. Shape, degree and vector counts are never consulted.
    """

    if not chains or not component:
        return None
    page = component[0].page
    run_vectors = [
        vector
        for vector in component
        if not _vector_is_chain_stroke(vector, chains, tolerance_pt)
    ]
    for chain in chains:
        for segment in chain.segments:
            path = _SegmentPath(
                page=page,
                points_pt=(segment.start_pt, segment.end_pt),
            )
            if not any(
                _paths_cross_or_touch(vector, path, tolerance_pt=tolerance_pt)
                for vector in run_vectors
            ):
                continue
            if any(
                _segment_is_symbol_stroke(segment, outline, tolerance_pt)
                for outline in own_symbol_outlines
            ):
                continue
            return chain
    return None


class ElectricalPdfImporter:
    """Deterministic electrical plan recognition into the canonical v1 model."""

    def __init__(
        self,
        *,
        symbol_rules: Sequence[SymbolRule] = DEFAULT_SYMBOL_RULES,
        instance_hints: Sequence[ElectricalInstanceHint] = (),
        schedule_reviews: Sequence[PanelScheduleReview | Mapping[str, Any]] = (),
        symbol_label_radius_pt: float = 96.0,
        annotation_radius_pt: float = 144.0,
        instance_hint_source_radius_pt: float = 18.0,
        ambiguity_margin: float = 0.08,
        vector_symbol_radius_pt: float = 18.0,
        topology_snap_radius_pt: float = 4.0,
        topology_endpoint_radius_pt: float = 18.0,
        topology_annotation_radius_pt: float = 60.0,
        circuit_policy: str = "legacy",
    ) -> None:
        if not isinstance(circuit_policy, str) or circuit_policy not in {
            "legacy",
            "defer_all",
        }:
            raise ElectricalPdfError(
                "circuit_policy must be 'legacy' or 'defer_all'"
            )
        self.symbol_rules = tuple(symbol_rules)
        self.instance_hints = tuple(instance_hints)
        self.schedule_reviews = tuple(
            review if isinstance(review, PanelScheduleReview) else PanelScheduleReview.from_dict(review)
            for review in schedule_reviews
        )
        self.circuit_policy = circuit_policy
        seen_hint_ids: set[str] = set()
        for hint in self.instance_hints:
            if hint.identity_key in seen_hint_ids:
                raise ElectricalPdfError(
                    f"duplicate instance hint identity_key {hint.identity_key!r}"
                )
            seen_hint_ids.add(hint.identity_key)
        self.symbol_label_radius_pt = float(symbol_label_radius_pt)
        self.annotation_radius_pt = float(annotation_radius_pt)
        self.instance_hint_source_radius_pt = float(instance_hint_source_radius_pt)
        if (
            not math.isfinite(self.instance_hint_source_radius_pt)
            or self.instance_hint_source_radius_pt < 0.0
        ):
            raise ElectricalPdfError(
                "instance_hint_source_radius_pt must be finite and non-negative"
            )
        self.ambiguity_margin = float(ambiguity_margin)
        self.vector_symbol_radius_pt = float(vector_symbol_radius_pt)
        self.topology_snap_radius_pt = float(topology_snap_radius_pt)
        self.topology_endpoint_radius_pt = float(topology_endpoint_radius_pt)
        self.topology_annotation_radius_pt = float(topology_annotation_radius_pt)

    def _instance_hint_source_rejection(
        self,
        hint: ElectricalInstanceHint,
        observation: PdfTextObservation | PdfSymbolObservation,
        *,
        texts: Sequence[PdfTextObservation],
    ) -> str | None:
        if (
            _distance_pt(
                hint.x_pt,
                hint.y_pt,
                observation.x_pt,
                observation.y_pt,
            )
            > self.instance_hint_source_radius_pt
        ):
            return "claimed source position does not agree with instance hint"

        if isinstance(observation, PdfTextObservation):
            hits = _text_entity_hits(observation.text)
            classifications = {
                (entity_kind, canonical_type)
                for entity_kind, canonical_type, _tag, _confidence in hits
            }
            if len(classifications) != 1:
                return (
                    "claimed text source does not identify exactly one supported "
                    "electrical classification"
                )
            source_kind, source_type = next(iter(classifications))
            if (source_kind, source_type) != (
                hint.entity_kind,
                hint.canonical_type,
            ):
                return "claimed source semantics do not match instance hint"

            matching_tags = {
                tag
                for entity_kind, canonical_type, tag, _confidence in hits
                if (entity_kind, canonical_type) == (source_kind, source_type)
            }
            if (
                source_kind != "device"
                or not matching_tags
                or any(tag not in _GENERIC_DEVICE_TAGS for tag in matching_tags)
            ):
                return (
                    "claimed source already has stable semantic identity and does "
                    "not need an instance hint"
                )
            return None

        classification, _ranked = _classify_symbol(
            observation,
            self.symbol_rules,
            ambiguity_margin=self.ambiguity_margin,
        )
        if classification is None:
            return (
                "claimed symbol source is ambiguous or unsupported for instance "
                "hint disambiguation"
            )
        source_kind, source_type, _confidence = classification
        if (source_kind, source_type) != (
            hint.entity_kind,
            hint.canonical_type,
        ):
            return "claimed source semantics do not match instance hint"

        native_id = str(observation.metadata.get("native_id") or "").strip()
        if native_id:
            return (
                "claimed source already has stable native identity and does not "
                "need an instance hint"
            )

        for text_observation in texts:
            if text_observation.page != observation.page:
                continue
            if (
                _distance_pt(
                    text_observation.x_pt,
                    text_observation.y_pt,
                    observation.x_pt,
                    observation.y_pt,
                )
                > self.symbol_label_radius_pt
            ):
                continue
            for entity_kind, canonical_type, tag, _confidence in _text_entity_hits(
                text_observation.text
            ):
                if (entity_kind, canonical_type) != (source_kind, source_type):
                    continue
                if entity_kind == "device" and tag in _GENERIC_DEVICE_TAGS:
                    continue
                return (
                    "claimed symbol source already has nearby stable semantic "
                    "identity and does not need an instance hint"
                )
        return None

    def import_pdf(
        self,
        path: str | Path,
        *,
        source_id: str | None = None,
        page_transforms: Mapping[int, PageTransformInput] | None = None,
        selected_pages: Iterable[int] | None = None,
        excluded_page_reasons: Mapping[int, str] | None = None,
        wall_evidence: SourceWallEvidence | None = None,
        architecture_document: Any | None = None,
        wall_evidence_by_page: Mapping[int, SourceWallEvidence] | None = None,
    ) -> BuildingModel:
        return self.import_document(
            extract_pdf(path, source_id=source_id),
            page_transforms=page_transforms,
            selected_pages=selected_pages,
            excluded_page_reasons=excluded_page_reasons,
            wall_evidence=wall_evidence,
            architecture_document=architecture_document,
            wall_evidence_by_page=wall_evidence_by_page,
        )

    def import_document(
        self,
        document: PdfElectricalDocument,
        *,
        page_transforms: Mapping[int, PageTransformInput] | None = None,
        selected_pages: Iterable[int] | None = None,
        excluded_page_reasons: Mapping[int, str] | None = None,
        page_type_filters: Mapping[int, frozenset[str]] | None = None,
        wall_evidence: SourceWallEvidence | None = None,
        architecture_document: Any | None = None,
        wall_evidence_by_page: Mapping[int, SourceWallEvidence] | None = None,
    ) -> BuildingModel:
        selected_page_numbers, excluded_reasons = _normalize_selected_pages(
            document, selected_pages, excluded_page_reasons,
        )
        selected_page_set = set(selected_page_numbers)
        for hint in self.instance_hints:
            if hint.page not in selected_page_set:
                raise ElectricalPdfError(
                    f"instance hint {hint.identity_key!r} references original page "
                    f"{hint.page}, which is outside selected_pages"
                )
        if wall_evidence_by_page is not None:
            if wall_evidence is not None:
                raise ElectricalPdfError("supply single wall evidence or page-indexed evidence, not both")
            if architecture_document is None:
                raise ElectricalPdfError("page-indexed wall evidence requires architecture extraction")
            if not isinstance(wall_evidence_by_page, Mapping):
                raise ElectricalPdfError("wall_evidence_by_page must be a page-indexed mapping")
            evidence_map = dict(wall_evidence_by_page)
            if any(type(page) is not int or not isinstance(evidence, SourceWallEvidence)
                   or page != evidence.page_number for page, evidence in evidence_map.items()):
                raise ElectricalPdfError("wall evidence page keys must match typed handoff pages")
            if set(evidence_map) != selected_page_set:
                raise ElectricalPdfError("page-indexed wall evidence must cover exactly selected_pages")
        else:
            evidence_map = {} if wall_evidence is None else {wall_evidence.page_number: wall_evidence}
        for page, evidence in sorted(evidence_map.items()):
            _validate_wall_evidence_binding(document, evidence)
            if page not in selected_page_set:
                raise ElectricalPdfError(
                    f"wall evidence page {page} is outside selected_pages"
                )
        if architecture_document is not None:
            if not evidence_map:
                raise ElectricalPdfError("architecture extraction requires source wall evidence")
            from .branch_geometry import _bound_wall_evidence
            for evidence in evidence_map.values():
                _bound_wall_evidence(document, evidence, architecture_document)
        wall_chains_by_page = {page: evidence.chains for page, evidence in evidence_map.items()}
        transforms, region_transforms, has_explicit_registration = _resolve_page_transforms(
            document,
            page_transforms,
            selected_page_numbers,
        )
        frame_id = (
            next(iter(transforms.values())).frame_id
            if transforms
            else next(iter(region_transforms.values()))[0].transform.frame_id
        )
        if has_explicit_registration:
            spatial_status = "registered-to-canonical-frame"
        elif document.page_count > 1:
            spatial_status = "multi-page-local-best-effort-unregistered"
        else:
            spatial_status = "single-page-local-unregistered"
        texts = tuple(sorted(document.texts, key=lambda item: (item.page, item.element_id)))
        scope_legends = _scope_status_legends(texts)
        symbols = tuple(sorted(document.symbols, key=lambda item: (item.page, item.element_id)))
        vectors = tuple(sorted(document.vectors, key=lambda item: (item.page, item.element_id)))
        annotation_code_text_ids = {
            f"{symbol.element_id}:text"
            for symbol in symbols
            if _annotation_code(symbol) is not None
        }
        legend_texts = tuple(
            observation
            for observation in texts
            if observation.element_id not in annotation_code_text_ids
        )
        screened_background_ids = _screened_background_vector_ids(vectors)
        homerun_arrowheads = [
            vector
            for vector in vectors
            if _homerun_arrowhead_apex(vector) is not None
        ]
        homerun_arrowhead_ids = {vector.element_id for vector in homerun_arrowheads}
        segmented_arrowheads, segmented_arrowhead_ids = (
            _detect_segmented_homerun_arrowheads(
                vectors,
                excluded_ids=homerun_arrowhead_ids | screened_background_ids,
            )
        )
        homerun_arrowheads.extend(segmented_arrowheads)
        homerun_arrowhead_ids.update(segmented_arrowhead_ids)
        curved_homerun_stem_ids = _trace_curved_homerun_stem_ids(
            vectors,
            homerun_arrowheads,
            excluded_ids=homerun_arrowhead_ids | screened_background_ids,
        )
        symbol_recognition_vectors = tuple(
            vector
            for vector in vectors
            if vector.element_id not in segmented_arrowhead_ids
            and vector.element_id not in curved_homerun_stem_ids
        )
        (
            lighting_candidates,
            lighting_matched_vector_ids,
            lighting_claimed_vector_ids,
            lighting_claimed_text_ids,
            unresolved_lighting_rows,
            lighting_recognition,
        ) = _recognize_lighting(
            document,
            texts=legend_texts,
            vectors=symbol_recognition_vectors,
        )
        lighting_matched_text_ids: set[str] = set()
        for lc in lighting_candidates.values():
            lighting_matched_text_ids.update(lc.source_element_ids)
        generic_legend_texts = tuple(
            observation
            for observation in legend_texts
            if observation.element_id not in lighting_matched_text_ids
        )
        generic_vectors = tuple(
            vector
            for vector in symbol_recognition_vectors
            if vector.element_id not in lighting_claimed_vector_ids
        )
        (
            shape_candidates,
            shape_matched_vector_ids,
            glyph_vector_ids,
            legend_text_ids,
            unresolved_shape_rows,
            legend_recognition,
            annotation_legend_entries,
            legend_frame_boxes,
        ) = _recognize_legend_shapes(
            document,
            texts=generic_legend_texts,
            vectors=generic_vectors,
            rules=self.symbol_rules,
            ambiguity_margin=self.ambiguity_margin,
        )
        shape_matched_vector_ids.update(lighting_matched_vector_ids)
        glyph_vector_ids.update(lighting_claimed_vector_ids)
        legend_text_ids.update(lighting_claimed_text_ids)
        candidates: dict[str, _EntityCandidate] = {
            **shape_candidates,
            **lighting_candidates,
        }
        unresolved_observations: list[dict[str, Any]] = list(
            unresolved_lighting_rows
        )
        source_by_key: dict[
            tuple[int, str],
            list[PdfTextObservation | PdfSymbolObservation],
        ] = {}
        for observation in (*texts, *symbols):
            source_by_key.setdefault(
                (observation.page, observation.element_id),
                [],
            ).append(observation)

        claims_by_source: dict[tuple[int, str], list[ElectricalInstanceHint]] = {}
        for hint in self.instance_hints:
            if hint.page > document.page_count:
                raise ElectricalPdfError(
                    f"instance hint {hint.identity_key!r} references page {hint.page}, "
                    f"but page_count is {document.page_count}"
                )
            if hint.source_element_id is not None:
                claims_by_source.setdefault(
                    (hint.page, hint.source_element_id),
                    [],
                ).append(hint)

        claimed_source_ids: set[tuple[int, str]] = set()

        def reject_instance_hint(
            hint: ElectricalInstanceHint,
            reason: str,
            *,
            extra: Mapping[str, Any] | None = None,
        ) -> None:
            row: dict[str, Any] = {
                "kind": "instance_hint",
                "page": hint.page,
                "source_element_id": (
                    hint.source_element_id
                    or f"instance-hint:{hint.identity_key}"
                ),
                "hint_identity_key": hint.identity_key,
                "hint_classification": {
                    "entity_kind": hint.entity_kind,
                    "canonical_type": hint.canonical_type,
                },
                "position_pt": {"x": hint.x_pt, "y": hint.y_pt},
                "status": "rejected_instance_hint",
                "reason": reason,
            }
            if extra:
                row.update(extra)
            unresolved_observations.append(row)

        for hint in sorted(self.instance_hints, key=lambda item: item.identity_key):
            source_observation: PdfTextObservation | PdfSymbolObservation | None = None
            if hint.source_element_id is not None:
                lookup = (hint.page, hint.source_element_id)
                source_observations = source_by_key.get(lookup, ())
                if not source_observations:
                    raise ElectricalPdfError(
                        f"instance hint {hint.identity_key!r} references unknown source element "
                        f"{hint.source_element_id!r} on page {hint.page}"
                    )
                if len(source_observations) != 1:
                    reject_instance_hint(
                        hint,
                        "claimed source element id does not identify one unique observation",
                    )
                    continue

                claimants = claims_by_source[lookup]
                if len(claimants) != 1:
                    reject_instance_hint(
                        hint,
                        "claimed source element is claimed by multiple instance hints",
                        extra={
                            "claiming_hint_identity_keys": sorted(
                                claimant.identity_key for claimant in claimants
                            )
                        },
                    )
                    continue

                source_observation = source_observations[0]
                rejection = self._instance_hint_source_rejection(
                    hint,
                    source_observation,
                    texts=texts,
                )
                if rejection is not None:
                    reject_instance_hint(hint, rejection)
                    continue
                claimed_source_ids.add(lookup)

            key = f"hint:{hint.identity_key}"
            candidate = _EntityCandidate(
                key=key,
                entity_kind=hint.entity_kind,
                canonical_type=hint.canonical_type,
                tag=(hint.tag.strip() if hint.tag is not None else None),
                identity_key=f"hint:{hint.identity_key}",
                page=hint.page,
                x_pt=float(hint.x_pt),
                y_pt=float(hint.y_pt),
                confidence=hint.confidence,
                primary_method="explicit-instance-hint",
            )
            source_element_id = hint.source_element_id or f"instance-hint:{hint.identity_key}"
            source_text = (
                source_observation.text
                if isinstance(source_observation, PdfTextObservation)
                else None
            )
            candidate.merge_source(
                element_id=source_element_id,
                text=source_text,
                symbol_name=(
                    source_observation.name
                    if isinstance(source_observation, PdfSymbolObservation)
                    else None
                ),
                x_pt=float(hint.x_pt),
                y_pt=float(hint.y_pt),
                confidence=hint.confidence,
                provenance=_provenance(
                    document,
                    element_id=source_element_id,
                    page=hint.page,
                    method=hint.note,
                    confidence=hint.confidence,
                    source_kind="caller-instance-hint",
                    derivation=DERIVATION_USER,
                    attributes={
                        "stable_identity_key": hint.identity_key,
                        "entity_kind": hint.entity_kind,
                        "canonical_type": hint.canonical_type,
                    },
                ),
                method="explicit-instance-hint",
            )
            candidates[key] = candidate

        # Only exclude square-annotation companion texts from text-entity
        # recognition when their parent annotation actually matched a sheet
        # legend entry. Unmatched AutoCAD SHX text annotations (e.g. PNL-A,
        # MAIN SWB, (E)MTR-A) remain normal text evidence.
        matched_annotation_code_text_ids: set[str] = set()
        for symbol in symbols:
            if (symbol.page, symbol.element_id) in claimed_source_ids:
                continue
            annotation_match = _annotation_code_legend_match(
                symbol,
                annotation_legend_entries.get(symbol.page, ()),
            )
            if annotation_match is not None and annotation_match[0] is not None:
                matched_annotation_code_text_ids.add(f"{symbol.element_id}:text")

        text_recognized_element_ids: set[str] = set()

        # Shape recognition is primary when the sheet carries its own legend.
        # Text remains independent or reinforcing evidence, never a prerequisite
        # for a legend-matched drawn device.
        for observation in texts:
            if (
                observation.element_id in legend_text_ids
                or observation.element_id in matched_annotation_code_text_ids
            ):
                continue
            if (observation.page, observation.element_id) in claimed_source_ids:
                continue
            for kind, canonical_type, tag, confidence in _text_entity_hits(observation.text):
                shape_compatible = [
                    candidate
                    for candidate in candidates.values()
                    if candidate.shape_recognition is not None
                    and candidate.page == observation.page
                    and candidate.entity_kind == kind
                    and candidate.canonical_type == canonical_type
                    and _distance_pt(
                        candidate.x_pt,
                        candidate.y_pt,
                        observation.x_pt,
                        observation.y_pt,
                    )
                    <= self.symbol_label_radius_pt
                ]
                shape_compatible.sort(
                    key=lambda item: (
                        _distance_pt(
                            item.x_pt,
                            item.y_pt,
                            observation.x_pt,
                            observation.y_pt,
                        ),
                        item.key,
                    )
                )
                if len(shape_compatible) == 1:
                    candidate = shape_compatible[0]
                    if not (kind == "device" and tag in _GENERIC_DEVICE_TAGS):
                        if candidate.tag is None:
                            candidate.tag = tag
                            candidate.identity_key = (
                                f"tag:{kind}:{canonical_type}:{tag}"
                            )
                        elif candidate.tag != tag:
                            unresolved_observations.append(
                                {
                                    "kind": "text_shape_binding",
                                    "page": observation.page,
                                    "source_element_id": observation.element_id,
                                    "position_pt": {
                                        "x": observation.x_pt,
                                        "y": observation.y_pt,
                                    },
                                    "status": "unresolved_identity",
                                    "reason": (
                                        "nearby legend-matched glyph already carries "
                                        "a different stable semantic tag"
                                    ),
                                    "existing_tag": candidate.tag,
                                    "candidate_tag": tag,
                                }
                            )
                            continue
                    candidate.merge_source(
                        element_id=observation.element_id,
                        text=observation.text,
                        symbol_name=None,
                        x_pt=observation.x_pt,
                        y_pt=observation.y_pt,
                        confidence=confidence,
                        provenance=_provenance(
                            document,
                            element_id=observation.element_id,
                            page=observation.page,
                            method="pdf-text-pattern",
                            confidence=confidence,
                            attributes={"source_text": observation.text},
                        ),
                        method="pdf-text-pattern",
                    )
                    text_recognized_element_ids.add(observation.element_id)
                    continue

                if kind == "device" and tag in _GENERIC_DEVICE_TAGS:
                    unresolved_observations.append(
                        {
                            "kind": "text",
                            "page": observation.page,
                            "source_element_id": observation.element_id,
                            "position_pt": {"x": observation.x_pt, "y": observation.y_pt},
                            "recognized_classification": {
                                "entity_kind": kind,
                                "canonical_type": canonical_type,
                                "confidence": confidence,
                            },
                            "status": "unresolved_identity",
                            "reason": (
                                "generic device class label has no stable instance identity"
                            ),
                        }
                    )
                    continue
                key = f"p{observation.page}:{kind}:{canonical_type}:{tag}"
                source = _provenance(
                    document,
                    element_id=observation.element_id,
                    page=observation.page,
                    method="pdf-text-pattern",
                    confidence=confidence,
                    attributes={"source_text": observation.text},
                )
                candidate = candidates.get(key)
                if candidate is None:
                    candidate = _EntityCandidate(
                        key=key,
                        entity_kind=kind,
                        canonical_type=canonical_type,
                        tag=tag,
                        identity_key=f"tag:{kind}:{canonical_type}:{tag}",
                        page=observation.page,
                        x_pt=observation.x_pt,
                        y_pt=observation.y_pt,
                        confidence=confidence,
                        primary_method="pdf-text-pattern",
                    )
                    candidates[key] = candidate
                candidate.merge_source(
                    element_id=observation.element_id,
                    text=observation.text,
                    symbol_name=None,
                    x_pt=observation.x_pt,
                    y_pt=observation.y_pt,
                    confidence=confidence,
                    provenance=source,
                    method="pdf-text-pattern",
                )
                text_recognized_element_ids.add(observation.element_id)

        # Pair stacked 2-line equipment headers (e.g. "<E>GENERATOR" above "'GEN-1'",
        # or "PNL" above "'LP-1'") when a single unique quoted tag sits directly below.
        texts_by_page_for_stack: dict[int, list[PdfTextObservation]] = {}
        for obs in texts:
            if (
                obs.element_id in legend_text_ids
                or obs.element_id in matched_annotation_code_text_ids
                or (obs.page, obs.element_id) in claimed_source_ids
            ):
                continue
            texts_by_page_for_stack.setdefault(obs.page, []).append(obs)
        for page_num, page_obs in texts_by_page_for_stack.items():
            stacked_tags = [
                (obs, True)
                for obs in page_obs
                if _QUOTED_EQUIPMENT_TAG_ONLY_RE.fullmatch(obs.text)
            ] + [
                (obs, False)
                for obs in page_obs
                if not _QUOTED_EQUIPMENT_TAG_ONLY_RE.fullmatch(obs.text)
                and _BARE_EQUIPMENT_TAG_ONLY_RE.fullmatch(obs.text)
                and not _STACKED_EQUIPMENT_HEADER_RE.fullmatch(obs.text)
            ]
            if not stacked_tags:
                continue
            for header_obs in page_obs:
                if not _STACKED_EQUIPMENT_HEADER_RE.fullmatch(header_obs.text):
                    continue
                below = [
                    tag_obs
                    for tag_obs, is_quoted in stacked_tags
                    if 2.0 <= (header_obs.y_pt - tag_obs.y_pt) <= 24.0
                    and abs(tag_obs.x_pt - header_obs.x_pt) <= (45.0 if is_quoted else 24.0)
                ]
                if len(below) != 1:
                    continue
                tag_obs = below[0]
                combined = f"{header_obs.text.strip()} {tag_obs.text.strip()}"
                for kind, canonical_type, tag, confidence in _text_entity_hits(combined):
                    if kind != "equipment":
                        continue
                    key = f"p{page_num}:{kind}:{canonical_type}:{tag}"
                    source = _provenance(
                        document,
                        element_id=header_obs.element_id,
                        page=page_num,
                        method="pdf-text-pattern",
                        confidence=confidence,
                        attributes={
                            "source_text": combined,
                            "stacked_tag_element_id": tag_obs.element_id,
                        },
                    )
                    candidate = candidates.get(key)
                    if candidate is None:
                        candidate = _EntityCandidate(
                            key=key,
                            entity_kind=kind,
                            canonical_type=canonical_type,
                            tag=tag,
                            identity_key=f"tag:{kind}:{canonical_type}:{tag}",
                            page=page_num,
                            x_pt=tag_obs.x_pt,
                            y_pt=tag_obs.y_pt,
                            confidence=confidence,
                            primary_method="pdf-text-pattern",
                        )
                        candidates[key] = candidate
                    candidate.merge_source(
                        element_id=header_obs.element_id,
                        text=combined,
                        symbol_name=None,
                        x_pt=tag_obs.x_pt,
                        y_pt=tag_obs.y_pt,
                        confidence=confidence,
                        provenance=source,
                        method="pdf-text-pattern",
                    )
                    text_recognized_element_ids.add(header_obs.element_id)
                    text_recognized_element_ids.add(tag_obs.element_id)

        _recognize_stacked_stepdown_transformers(
            candidates, texts_by_page_for_stack, text_recognized_element_ids, document
        )
        _attach_stacked_equipment_ratings(candidates, texts, document)

        inframe_symbols_skipped: dict[int, int] = {}
        for symbol in symbols:
            if (symbol.page, symbol.element_id) in claimed_source_ids:
                continue

            # A legend glyph often carries a letter code annotation of its own
            # (the dimmer "D", a "$" drawn as "S"). Codes are only read on the
            # field side; inside the legend frame the symbol is a sample. The
            # skip is recorded as unresolved evidence, not deleted silently.
            frame_box = legend_frame_boxes.get(symbol.page)
            if frame_box is not None and (
                frame_box[0] <= symbol.x_pt <= frame_box[2]
                and frame_box[1] <= symbol.y_pt <= frame_box[3]
            ):
                inframe_symbols_skipped[symbol.page] = (
                    inframe_symbols_skipped.get(symbol.page, 0) + 1
                )
                unresolved_observations.append(
                    {
                        "kind": "symbol",
                        "page": symbol.page,
                        "source_element_id": symbol.element_id,
                        "name": symbol.name,
                        "source_kind": symbol.source_kind,
                        "position_pt": {"x": symbol.x_pt, "y": symbol.y_pt},
                        "status": "unresolved_identity",
                        "reason": (
                            "legend sample inside a legend frame or table"
                        ),
                    }
                )
                continue

            annotation_match = _annotation_code_legend_match(
                symbol,
                annotation_legend_entries.get(symbol.page, ()),
            )
            if annotation_match is not None:
                legend_entry, annotation_recognition = annotation_match
                if legend_entry is None:
                    if f"{symbol.element_id}:text" in text_recognized_element_ids:
                        continue
                    if (
                        symbol.metadata.get("cad_shx_text") is True
                        and _field_modifier_text(
                            annotation_recognition["annotation_code"]
                        )
                        is not None
                    ):
                        continue
                    unresolved_observations.append(
                        {
                            "kind": "symbol",
                            "page": symbol.page,
                            "source_element_id": symbol.element_id,
                            "name": symbol.name,
                            "source_kind": symbol.source_kind,
                            "position_pt": {"x": symbol.x_pt, "y": symbol.y_pt},
                            "annotation_code": annotation_recognition[
                                "annotation_code"
                            ],
                            "annotation_code_recognition": annotation_recognition,
                            "metadata": dict(symbol.metadata),
                            "status": "unresolved_classification",
                            "reason": annotation_recognition["reason"],
                        }
                    )
                    continue

                kind = legend_entry.entity_kind
                canonical_type = legend_entry.canonical_type
                confidence = min(0.96, legend_entry.confidence)
                compatible = [
                    candidate
                    for candidate in candidates.values()
                    if candidate.page == symbol.page
                    and candidate.entity_kind == kind
                    and candidate.canonical_type == canonical_type
                ]
                compatible.sort(
                    key=lambda item: (
                        _distance_pt(
                            item.x_pt,
                            item.y_pt,
                            symbol.x_pt,
                            symbol.y_pt,
                        ),
                        item.key,
                    )
                )
                candidate = (
                    compatible[0]
                    if compatible
                    and _distance_pt(
                        compatible[0].x_pt,
                        compatible[0].y_pt,
                        symbol.x_pt,
                        symbol.y_pt,
                    )
                    <= self.symbol_label_radius_pt
                    else None
                )
                if candidate is None:
                    candidate = _EntityCandidate(
                        key=(
                            f"p{symbol.page}:annotation-code:"
                            f"{symbol.element_id}"
                        ),
                        entity_kind=kind,
                        canonical_type=canonical_type,
                        tag=None,
                        identity_key=(
                            f"annotation:{symbol.source_kind}:{symbol.element_id}"
                        ),
                        page=symbol.page,
                        x_pt=symbol.x_pt,
                        y_pt=symbol.y_pt,
                        confidence=confidence,
                        primary_method="annotation-code",
                    )
                    candidates[candidate.key] = candidate

                status_evidence = _field_status_for_point(
                    page=symbol.page,
                    x_pt=symbol.x_pt,
                    y_pt=symbol.y_pt,
                    texts=texts,
                )
                annotation_recognition = dict(annotation_recognition)
                annotation_recognition["method"] = "annotation-code"
                if status_evidence is not None:
                    status_observation, status_code, status_meaning = status_evidence
                    annotation_recognition.update(
                        {
                            "status": status_code,
                            "status_meaning": status_meaning,
                            "status_source_element_id": (
                                status_observation.element_id
                            ),
                        }
                    )
                candidate.annotation_recognition = annotation_recognition
                candidate.merge_source(
                    element_id=symbol.element_id,
                    text=annotation_recognition["annotation_code"],
                    symbol_name=symbol.name,
                    x_pt=symbol.x_pt,
                    y_pt=symbol.y_pt,
                    confidence=confidence,
                    provenance=_provenance(
                        document,
                        element_id=symbol.element_id,
                        page=symbol.page,
                        method="annotation-code",
                        confidence=confidence,
                        source_kind=symbol.source_kind,
                        attributes={
                            **annotation_recognition,
                            **(
                                {"metadata": dict(symbol.metadata)}
                                if symbol.metadata
                                else {}
                            ),
                        },
                    ),
                    method="annotation-code",
                )
                for label_element_id in (
                    legend_entry.label_source_element_ids
                    or (legend_entry.label.element_id,)
                ):
                    if label_element_id not in candidate.source_element_ids:
                        candidate.source_element_ids.append(label_element_id)
                candidate.provenance.append(
                    _provenance(
                        document,
                        element_id=legend_entry.label.element_id,
                        page=legend_entry.label.page,
                        method="pdf-sheet-legend-type-label",
                        confidence=legend_entry.confidence,
                        attributes={
                            "source_text": legend_entry.label.text,
                            "legend_row_label": legend_entry.label.text,
                            "canonical_type": canonical_type,
                            "annotation_code": annotation_recognition[
                                "annotation_code"
                            ],
                        },
                    )
                )
                if status_evidence is not None:
                    status_observation, status_code, status_meaning = status_evidence
                    if (
                        status_observation.element_id
                        not in candidate.source_element_ids
                    ):
                        candidate.source_element_ids.append(
                            status_observation.element_id
                        )
                    candidate.provenance.append(
                        _provenance(
                            document,
                            element_id=status_observation.element_id,
                            page=status_observation.page,
                            method="pdf-field-status-tag",
                            confidence=0.92,
                            attributes={
                                "source_text": status_observation.text,
                                "status": status_code,
                                "status_meaning": status_meaning,
                                "annotation_code": annotation_recognition[
                                    "annotation_code"
                                ],
                            },
                        )
                    )
                continue

            classification, ranked = _classify_symbol(
                symbol,
                self.symbol_rules,
                ambiguity_margin=self.ambiguity_margin,
            )
            if classification is None:
                unresolved_observations.append(
                    {
                        "kind": "symbol",
                        "page": symbol.page,
                        "source_element_id": symbol.element_id,
                        "name": symbol.name,
                        "source_kind": symbol.source_kind,
                        "position_pt": {"x": symbol.x_pt, "y": symbol.y_pt},
                        "classification_candidates": ranked,
                        "metadata": dict(symbol.metadata),
                    }
                )
                continue

            kind, canonical_type, confidence = classification
            compatible = [
                candidate
                for candidate in candidates.values()
                if candidate.page == symbol.page
                and candidate.entity_kind == kind
                and candidate.canonical_type == canonical_type
            ]
            compatible.sort(
                key=lambda item: (
                    _distance_pt(item.x_pt, item.y_pt, symbol.x_pt, symbol.y_pt),
                    item.key,
                )
            )
            candidate = (
                compatible[0]
                if compatible
                and _distance_pt(
                    compatible[0].x_pt,
                    compatible[0].y_pt,
                    symbol.x_pt,
                    symbol.y_pt,
                )
                <= self.symbol_label_radius_pt
                else None
            )

            if candidate is None:
                native_id = str(symbol.metadata.get("native_id") or "").strip()
                if not native_id:
                    unresolved_observations.append(
                        {
                            "kind": "symbol",
                            "page": symbol.page,
                            "source_element_id": symbol.element_id,
                            "name": symbol.name,
                            "source_kind": symbol.source_kind,
                            "position_pt": {"x": symbol.x_pt, "y": symbol.y_pt},
                            "classification_candidates": ranked,
                            "recognized_classification": {
                                "entity_kind": kind,
                                "canonical_type": canonical_type,
                                "confidence": confidence,
                            },
                            "metadata": dict(symbol.metadata),
                            "status": "unresolved_identity",
                            "reason": (
                                "recognized symbol has no stable semantic tag or native identifier"
                            ),
                        }
                    )
                    continue
                key = f"p{symbol.page}:{kind}:native:{native_id}"
                candidate = _EntityCandidate(
                    key=key,
                    entity_kind=kind,
                    canonical_type=canonical_type,
                    tag=None,
                    identity_key=f"native:{symbol.source_kind}:{native_id}",
                    page=symbol.page,
                    x_pt=symbol.x_pt,
                    y_pt=symbol.y_pt,
                    confidence=confidence,
                    primary_method="pdf-symbol-catalog",
                )
                candidates[key] = candidate

            source = _provenance(
                document,
                element_id=symbol.element_id,
                page=symbol.page,
                method="pdf-symbol-catalog",
                confidence=confidence,
                source_kind=symbol.source_kind,
                attributes={
                    "symbol_name": symbol.name,
                    **({"metadata": dict(symbol.metadata)} if symbol.metadata else {}),
                },
            )
            candidate.merge_source(
                element_id=symbol.element_id,
                text=None,
                symbol_name=symbol.name,
                x_pt=symbol.x_pt,
                y_pt=symbol.y_pt,
                confidence=confidence,
                provenance=source,
                method="pdf-symbol-catalog",
            )

            # A form symbol centroid is useful for text-led recognition, but a
            # legend-matched geometry centroid remains the primary source position.
            if candidate.shape_recognition is None:
                candidate.x_pt = symbol.x_pt
                candidate.y_pt = symbol.y_pt

        early_panel_tags = {
            _normalize_tag(candidate.tag)
            for candidate in candidates.values()
            if candidate.entity_kind == "equipment" and candidate.tag
        }
        early_title_block_right_x = _right_title_block_x_by_page(
            document,
            texts,
            early_panel_tags,
            range(1, document.page_count + 1),
        )
        if early_title_block_right_x:
            for key in list(candidates):
                candidate = candidates[key]
                tb_right_x = early_title_block_right_x.get(candidate.page)
                if (
                    tb_right_x is not None
                    and candidate.entity_kind == "device"
                    and candidate.tag is None
                    and (
                        candidate.shape_recognition is not None
                        or candidate.lighting_recognition is not None
                    )
                    and candidate.x_pt >= tb_right_x
                ):
                    shape_matched_vector_ids.difference_update(
                        candidate.source_element_ids
                    )
                    del candidates[key]

        vector_symbol_ids: set[str] = set(shape_matched_vector_ids)
        for vector in vectors:
            marker = _simple_rectangle_marker(vector)
            if marker is None:
                continue
            center_x, center_y, half_diagonal = marker
            nearby = [
                candidate
                for candidate in candidates.values()
                if candidate.page == vector.page
                and _distance_pt(candidate.x_pt, candidate.y_pt, center_x, center_y)
                <= half_diagonal + self.vector_symbol_radius_pt
            ]
            nearby.sort(
                key=lambda item: (
                    _distance_pt(item.x_pt, item.y_pt, center_x, center_y),
                    item.key,
                )
            )
            if len(nearby) != 1:
                continue
            candidate = nearby[0]
            vector_symbol_ids.add(vector.element_id)
            vector_provenance = _provenance(
                document,
                element_id=vector.element_id,
                page=vector.page,
                method="pdf-vector-symbol-outline",
                confidence=0.84,
                source_kind=vector.source_kind,
                attributes={
                    "shape": "rectangle",
                    "points_pt": [list(point) for point in vector.points_pt],
                    **_provenance_vector_metadata(vector.metadata),
                },
            )
            candidate.merge_source(
                element_id=vector.element_id,
                text=None,
                symbol_name=None,
                x_pt=center_x,
                y_pt=center_y,
                confidence=0.84,
                provenance=vector_provenance,
                method="pdf-vector-symbol-outline",
            )

        for row in unresolved_shape_rows:
            source_ids = set(row.get("source_element_ids", ()))
            if (
                row.get("kind") == "vector_cluster"
                and source_ids
                and source_ids.issubset(vector_symbol_ids)
            ):
                continue
            unresolved_observations.append(row)

        # Attach nearby note/mounting text without pretending it is a host reference.
        attached_note_ids: set[str] = set()
        for candidate in candidates.values():
            for observation in texts:
                if observation.page != candidate.page:
                    continue
                if observation.element_id in candidate.source_element_ids:
                    continue
                if not _looks_like_note(observation.text):
                    continue
                if (
                    _distance_pt(
                        candidate.x_pt,
                        candidate.y_pt,
                        observation.x_pt,
                        observation.y_pt,
                    )
                    <= self.annotation_radius_pt
                ):
                    candidate.texts.append(observation.text)
                    candidate.source_element_ids.append(observation.element_id)
                    candidate.provenance.append(
                        _provenance(
                            document,
                            element_id=observation.element_id,
                            page=observation.page,
                            method="pdf-nearby-annotation",
                            confidence=0.80,
                            attributes={"source_text": observation.text},
                        )
                    )
                    attached_note_ids.add(observation.element_id)

        # Cross-discipline pages (#181): on a caller-filtered page, keep only
        # the types the electrical legend put in scope. Dropped candidates are
        # recorded as exclusion evidence; kept ones carry the printed sheet
        # id, a confidence cap, and an inferred provenance note, because their
        # type evidence is legend-scoped rather than read off this sheet.
        filters = _normalize_page_type_filters(page_type_filters, document.page_count)
        if filters:
            sheet_identities = _page_sheet_identities(document)
            for key in sorted(candidates):
                candidate = candidates[key]
                allowed = filters.get(candidate.page)
                if allowed is None:
                    continue
                printed_id, _discipline = sheet_identities[candidate.page]
                label = printed_id if printed_id is not None else str(candidate.page)
                if candidate.canonical_type not in allowed:
                    del candidates[key]
                    unresolved_observations.append(
                        {
                            "kind": "page_type_filter",
                            "page": candidate.page,
                            "source_element_id": (
                                min(candidate.source_element_ids)
                                if candidate.source_element_ids
                                else f"p{candidate.page}:page-type-filter"
                            ),
                            "position_pt": {
                                "x": candidate.x_pt,
                                "y": candidate.y_pt,
                            },
                            "recognized_classification": {
                                "entity_kind": candidate.entity_kind,
                                "canonical_type": candidate.canonical_type,
                            },
                            "page_type_filters": sorted(allowed),
                            "cross_discipline_sheet": label,
                            "status": "excluded_by_page_type_filter",
                            "reason": (
                                "recognized type is outside the caller-supplied "
                                "page_type_filters set for this page"
                            ),
                        }
                    )
                    continue
                capped = min(candidate.confidence, CROSS_DISCIPLINE_MAX_CONFIDENCE)
                candidate.confidence = capped
                candidate.cross_discipline_sheet = label
                candidate.provenance.append(
                    _provenance(
                        document,
                        element_id=f"p{candidate.page}:page-type-filter",
                        page=candidate.page,
                        method="cross-discipline-page-filter",
                        confidence=capped,
                        derivation=DERIVATION_INFERRED,
                        attributes={
                            "cross_discipline_sheet": label,
                            "page_type_filters": sorted(allowed),
                            "note": (
                                "kept by the caller-supplied page_type_filters on a "
                                "non-electrical sheet; the type scope comes from the "
                                "electrical legend, not from this sheet"
                            ),
                        },
                    )
                )

        # Recognition intentionally sees the complete source document so an
        # unselected page can supply an explicitly referenced legend or
        # schedule. Only selected original pages may become canonical
        # equipment/device candidates or enter placement.
        if selected_pages is not None:
            for key in sorted(tuple(candidates)):
                if candidates[key].page not in selected_page_set:
                    del candidates[key]

        equipment: list[ElectricalEquipment] = []
        devices: list[ElectricalDevice] = []
        entity_by_page_tag: dict[tuple[int, str], ElectricalEquipment | ElectricalDevice] = {}
        entity_source_positions: dict[str, tuple[int, float, float]] = {}
        # Which text observation supplied each entity's own identity. A text
        # that labels a device must never be read as that same device's circuit
        # annotation; that self-reference is how an ordinary `EVSE-1` label on
        # a sheet whose panel is also named `EVSE` invented a circuit.
        entity_identity_text_owner: dict[str, str] = {}
        identity_owners: dict[str, str] = {}

        region_assignment: dict[str, Any] | None = None
        assigned_regions: dict[str, DrawingRegionTransform] = {}
        if region_transforms:
            # Every recognized point on a multi-drawing page must lie in exactly
            # one drawing region. A point outside every region, or inside two,
            # cannot be placed, so the whole document stays registration
            # pending: every pose falls back to the page-local best-effort
            # placement and convergence refuses the document.
            assigned_regions, region_assignment = _drawing_region_assignment(
                candidates.values(), region_transforms,
            )
            if region_assignment["status"] != "resolved":
                transforms = _best_effort_page_transforms(document, selected_page_numbers)
                region_transforms = {}
                assigned_regions = {}
                has_explicit_registration = False
                frame_id = next(iter(transforms.values())).frame_id
                spatial_status = (
                    "multi-page-local-best-effort-unregistered"
                    if document.page_count > 1
                    else "single-page-local-unregistered"
                )

        for candidate in sorted(candidates.values(), key=lambda item: item.key):
            if candidate.identity_key is None:
                raise ElectricalPdfError(
                    f"{candidate.key} lacks a stable semantic or native identity key"
                )
            prior_owner = identity_owners.setdefault(candidate.identity_key, candidate.key)
            if prior_owner != candidate.key:
                raise ElectricalPdfError(
                    "the same stable semantic identity was recognized at multiple source "
                    f"locations ({prior_owner}, {candidate.key}); reconcile that ambiguity "
                    "before canonicalizing"
                )
            id_kind = "equipment" if candidate.entity_kind == "equipment" else "device"
            entity_id = stable_id(
                id_kind,
                f"pdf-electrical:{document.source_id}:{candidate.identity_key}",
            )
            all_texts = tuple(dict.fromkeys(candidate.texts))
            mounting = _mounting_heights_m(all_texts)
            hosts = _host_hints(all_texts)
            rated_voltage_v, system = _extract_voltage(all_texts)

            drawing_region = assigned_regions.get(candidate.key)
            transform = (
                drawing_region.transform if drawing_region is not None
                else transforms[candidate.page]
            )
            lane_attributes: dict[str, Any] = {
                "spatial_status": spatial_status,
                "source_page": candidate.page,
                "source_position_pt": {"x": candidate.x_pt, "y": candidate.y_pt},
                "source_element_ids": sorted(set(candidate.source_element_ids)),
                "stable_identity_key": candidate.identity_key,
                "page_transform": transform.to_attributes(),
                **(
                    {"drawing_region_bbox_pt": list(drawing_region.source_bbox_pt)}
                    if drawing_region is not None
                    else {}
                ),
                "pose_interpretation": (
                    "source-page position transformed into the canonical frame"
                    if has_explicit_registration
                    else (
                        "page-local PDF position placed in a deterministic separated "
                        "document-local tile; no cross-page or building registration asserted"
                        if document.page_count > 1
                        else (
                            "single-page PDF-local position in metres; no building "
                            "registration asserted"
                        )
                    )
                ),
            }
            if candidate.tag:
                lane_attributes["tag"] = candidate.tag
            if candidate.symbol_names:
                lane_attributes["symbol_names"] = sorted(set(candidate.symbol_names))
            if candidate.cross_discipline_sheet is not None:
                lane_attributes["cross_discipline_sheet"] = (
                    candidate.cross_discipline_sheet
                )
            if candidate.shape_recognition is not None:
                lane_attributes["shape_recognition"] = dict(candidate.shape_recognition)
                if candidate.shape_recognition.get("tags"):
                    lane_attributes["tags"] = list(candidate.shape_recognition["tags"])
                if "legend_row_label" in candidate.shape_recognition:
                    lane_attributes["legend_row_label"] = candidate.shape_recognition[
                        "legend_row_label"
                    ]
                    lane_attributes["device_type_label"] = candidate.shape_recognition[
                        "legend_row_label"
                    ]
                if "status" in candidate.shape_recognition:
                    lane_attributes["status"] = candidate.shape_recognition["status"]
                    lane_attributes["status_meaning"] = candidate.shape_recognition[
                        "status_meaning"
                    ]
            if candidate.lighting_recognition is not None:
                lane_attributes["lighting_recognition"] = dict(
                    candidate.lighting_recognition
                )
                if "fixture_tag" in candidate.lighting_recognition:
                    lane_attributes["fixture_tag"] = candidate.lighting_recognition[
                        "fixture_tag"
                    ]
                if "fixture_schedule" in candidate.lighting_recognition:
                    lane_attributes["fixture_schedule"] = dict(
                        candidate.lighting_recognition["fixture_schedule"]
                    )
                if "switch_type" in candidate.lighting_recognition:
                    lane_attributes["switch_type"] = candidate.lighting_recognition[
                        "switch_type"
                    ]
                    lane_attributes["switch_code"] = candidate.lighting_recognition[
                        "switch_code"
                    ]
            if candidate.annotation_recognition is not None:
                lane_attributes["annotation_recognition"] = dict(
                    candidate.annotation_recognition
                )
                lane_attributes["annotation_code"] = candidate.annotation_recognition[
                    "annotation_code"
                ]
                lane_attributes.setdefault(
                    "legend_row_label",
                    candidate.annotation_recognition.get("legend_row_label"),
                )
                lane_attributes.setdefault(
                    "device_type_label",
                    candidate.annotation_recognition.get("legend_row_label"),
                )
                if "status" in candidate.annotation_recognition:
                    lane_attributes.setdefault(
                        "status",
                        candidate.annotation_recognition["status"],
                    )
                    lane_attributes.setdefault(
                        "status_meaning",
                        candidate.annotation_recognition["status_meaning"],
                    )
            inline_status_source_id: str | None = None
            if lane_attributes.get("status") is None:
                inline_status = _inline_status_marker(candidate.provenance)
                if inline_status is not None:
                    inline_code, inline_meaning, inline_status_source_id = inline_status
                    lane_attributes["status"] = inline_code
                    lane_attributes["status_meaning"] = inline_meaning
            lane_attributes.update(
                _scope_status_attributes(
                    lane_attributes.get("status"),
                    (
                        (candidate.shape_recognition or {}).get("status_source_element_id")
                        or (candidate.annotation_recognition or {}).get("status_source_element_id")
                        or inline_status_source_id
                    ),
                    candidate.page,
                    scope_legends,
                )
            )
            if mounting:
                if len(mounting) == 1:
                    lane_attributes["mounting_height_m"] = mounting[0]
                else:
                    lane_attributes["mounting_height_candidates_m"] = mounting
                    lane_attributes["mounting_height_status"] = "ambiguous"
            if hosts:
                if len(hosts) == 1:
                    lane_attributes["host_hint"] = hosts[0]
                else:
                    lane_attributes["host_candidates"] = hosts
                    lane_attributes["host_status"] = "ambiguous"
            note_texts = sorted({text for text in all_texts if _looks_like_note(text)})
            if note_texts:
                lane_attributes["annotations"] = note_texts

            common = {
                "id": entity_id,
                "name": candidate.tag,
                # Registration sees observation coordinates, which are already
                # displayed page space: the MediaBox origin was normalized at
                # extraction, so this is a pure pt-to-model map.
                "pose": Pose(position=transform.apply(candidate.x_pt, candidate.y_pt)),
                "level_id": None,
                "space_id": None,
                "host_id": None,
                "system": system,
                "rated_voltage_v": rated_voltage_v,
                "confidence": min(1.0, candidate.confidence),
                "provenance": tuple(
                    sorted(
                        candidate.provenance,
                        key=lambda item: (
                            item.page or 0,
                            item.source_element_id or "",
                            item.method or "",
                        ),
                    )
                ),
                "attributes": {"pdf_electrical": lane_attributes},
            }
            if candidate.entity_kind == "equipment":
                entity = ElectricalEquipment(
                    equipment_type=candidate.canonical_type,
                    **common,
                )
                equipment.append(entity)
            else:
                entity = ElectricalDevice(
                    device_type=candidate.canonical_type,
                    **common,
                )
                devices.append(entity)

            entity_source_positions[entity.id] = (
                candidate.page,
                candidate.x_pt,
                candidate.y_pt,
            )
            for source_element_id in candidate.source_element_ids:
                entity_identity_text_owner.setdefault(source_element_id, entity.id)
            if candidate.tag:
                entity_by_page_tag[(candidate.page, candidate.tag)] = entity

        ports_by_owner_role: dict[tuple[str, str], Port] = {}
        circuit_evidence: dict[str, dict[str, Any]] = {}
        unresolved_circuits: list[dict[str, Any]] = []
        unresolved_topology: list[dict[str, Any]] = []
        topology_resolved_callout_ids: set[str] = set()
        topology_conflicted_callout_ids: set[str] = set()

        def port_for(
            entity: ElectricalEquipment | ElectricalDevice,
            role: str,
            provenance: Provenance,
        ) -> Port:
            # Every record on a synthesized port describes evidence for a port
            # we invented so a circuit has an endpoint. The evidence is real;
            # the port is not something a sheet draws. Normalize here so the
            # merge path below cannot quietly re-add an observed record.
            provenance = replace(provenance, derivation=DERIVATION_INFERRED)
            key = (entity.id, role)
            existing = ports_by_owner_role.get(key)
            if existing is not None:
                merged_provenance = _merge_provenance(
                    existing.provenance,
                    (provenance,),
                )
                lane_attributes = dict(existing.attributes["pdf_electrical"])
                lane_attributes["evidence_methods"] = sorted(
                    {
                        item.method
                        for item in merged_provenance
                        if item.method is not None
                    }
                )
                merged = replace(
                    existing,
                    confidence=max(existing.confidence, provenance.confidence),
                    provenance=merged_provenance,
                    attributes={"pdf_electrical": lane_attributes},
                )
                ports_by_owner_role[key] = merged
                return merged
            port = Port(
                id=stable_id("port", f"pdf-electrical:{document.source_id}:{entity.id}:{role}"),
                owner_id=entity.id,
                domain="power",
                role=role,
                pose=entity.pose,
                direction=Vector3(x=0.0, y=0.0, z=1.0),
                confidence=provenance.confidence,
                # The evidence behind this port is real, but the port itself is
                # synthesized so a circuit has an endpoint -- no sheet draws it.
                # Carrying the evidence record unchanged would let a consumer
                # read this port as observed, which it is not.
                provenance=(provenance,),
                attributes={
                    "pdf_electrical": {
                        "inferred_for_circuit_semantics": True,
                        "spatial_status": entity.attributes["pdf_electrical"]["spatial_status"],
                        "evidence_methods": (
                            [provenance.method]
                            if provenance.method is not None
                            else []
                        ),
                    }
                },
            )
            ports_by_owner_role[key] = port
            return port

        def evidence_bucket(
            *,
            circuit_id: str,
            name: str,
            source_port_id: str,
            circuit_number: str | None,
        ) -> dict[str, Any]:
            bucket = circuit_evidence.setdefault(
                circuit_id,
                {
                    "name": name,
                    "source_port_id": source_port_id,
                    "load_port_ids": set(),
                    "circuit_number": circuit_number,
                    "voltage_v": set(),
                    "poles": set(),
                    "phase": set(),
                    "confidence": set(),
                    "evidence_methods": set(),
                    "provenance": [],
                    "port_provenance": {},
                    "evidence": [],
                },
            )
            if bucket["source_port_id"] != source_port_id:
                raise ElectricalPdfError(
                    f"circuit {circuit_number or circuit_id} resolved to more than one source port"
                )
            if bucket["circuit_number"] != circuit_number:
                raise ElectricalPdfError(
                    f"circuit {circuit_id} resolved to conflicting circuit numbers"
                )
            return bucket

        def record_port_provenance(
            bucket: dict[str, Any],
            port_ids: Iterable[str],
            provenances: Iterable[Provenance],
        ) -> None:
            # These records are the evidence FOR a port we synthesized, not
            # evidence that a sheet drew the port. The ports are later rebuilt
            # from exactly this collection, so marking here is what actually
            # reaches the model.
            provenance_items = tuple(
                replace(record, derivation=DERIVATION_INFERRED)
                for record in provenances
            )
            for port_id in port_ids:
                bucket["port_provenance"].setdefault(port_id, []).extend(
                    provenance_items
                )

        def mark_topology_text_conflict(
            topology_row: dict[str, Any],
            nearby_callouts: Iterable[PdfTextObservation],
        ) -> None:
            callout_ids = sorted(
                {observation.element_id for observation in nearby_callouts}
            )
            topology_row["circuit_callout_ids"] = callout_ids
            topology_conflicted_callout_ids.update(callout_ids)

        recognized_panels = {
            entity.name: entity
            for entity in equipment
            if entity.equipment_type == "panelboard" and entity.name
        }
        schedule_circuits, schedule_text_ids, confirmed_schedules = _panel_schedule_circuits(
            texts,
            vectors,
            recognized_panels=set(recognized_panels),
        )
        if confirmed_schedules:
            schedule_ratings = _panel_schedule_header_voltages(
                texts,
                confirmed_panels=confirmed_schedules,
            )
            if schedule_ratings:
                for idx, entity in enumerate(equipment):
                    if (
                        entity.equipment_type == "panelboard"
                        and entity.name in schedule_ratings
                        and (entity.rated_voltage_v is None or entity.system is None)
                    ):
                        sched_v, sched_sys = schedule_ratings[entity.name]
                        updated = replace(
                            entity,
                            rated_voltage_v=entity.rated_voltage_v if entity.rated_voltage_v is not None else sched_v,
                            system=entity.system if entity.system is not None else sched_sys,
                        )
                        equipment[idx] = updated
                        recognized_panels[entity.name] = updated
        schedule_review_diagnostics: dict[str, list[dict]] = {}
        schedule_review_evidence: dict[tuple[str, int], list[dict]] = {}
        schedule_failures: dict[str, str] = {}
        reviewed_membership: dict[str, set[int]] = {}
        if self.schedule_reviews:
            heading_tags = {}
            for text in texts:
                match = _match_panel_schedule_heading(text.text)
                if match:
                    heading_tags[(text.page, text.element_id)] = _normalize_tag(match.group("panel"))
            (reviewed_membership, reviewed_text_ids, schedule_review_diagnostics,
             schedule_review_evidence, schedule_failures) = reviewed_schedule_rows(
                document, self.schedule_reviews, recognized_panels=set(recognized_panels),
                heading_tags=heading_tags,
            )
            # A supplied review controls its panel's membership, including an
            # empty/partial/rejected review. Automatic rows cannot bypass it.
            for panel, numbers in reviewed_membership.items():
                schedule_circuits[panel] = numbers
                confirmed_schedules.discard(panel)
                if numbers and panel not in schedule_failures:
                    confirmed_schedules.add(panel)
            schedule_text_ids.update(reviewed_text_ids)

        def record_explicit_circuit(
            *,
            observation: PdfTextObservation,
            panel_tag: str,
            numbers: Sequence[int],
            load_entities: Sequence[ElectricalDevice],
            method: str,
            confidence: float,
            branch_vector_ids: Sequence[str] = (),
        ) -> None:
            if (observation.element_id in rejected_branch_annotation_ids
                    or any(entity.id in rejected_branch_load_ids for entity in load_entities)):
                unresolved_circuits.append({"kind": "device_circuit_tag", "page": observation.page,
                    "source_element_id": observation.element_id, "status": "unresolved",
                    "method": method, "source_text": observation.text,
                    "load_ids": [entity.id for entity in load_entities],
                    "reason_code": "branch_geometry_rejected",
                    "reason": "circuit evidence touches a source-bound rejected branch"})
                return
            if any(entity.id in unresolved_branch_load_ids for entity in load_entities):
                unresolved_circuits.append({
                    "kind": "device_circuit_tag", "page": observation.page,
                    "source_element_id": observation.element_id, "status": "unresolved",
                    "source_text": observation.text, "method": method,
                    "load_ids": [entity.id for entity in load_entities],
                    "reason_code": "unresolved_branch_circuit",
                    "reason": "load touches a source-bound branch with no circuit annotation",
                })
                return
            source_entity = recognized_panels[panel_tag]
            shared_raceway_group = (
                stable_id(
                    "circuit-group",
                    (
                        f"pdf-electrical:{document.source_id}:"
                        f"{observation.element_id}:{panel_tag}:"
                        + ",".join(str(number) for number in numbers)
                    ),
                )
                if len(numbers) > 1
                else None
            )
            provenance = _provenance(
                document,
                element_id=observation.element_id,
                page=observation.page,
                method=method,
                confidence=confidence,
                attributes={
                    "source_text": observation.text,
                    "panel_tag": panel_tag,
                    "circuit_numbers": list(numbers),
                    "schedule_validated": panel_tag in confirmed_schedules,
                    **(
                        {"branch_vector_element_ids": list(branch_vector_ids)}
                        if branch_vector_ids
                        else {}
                    ),
                },
            )
            for number in numbers:
                circuit_number = str(number)
                number_provenance = replace(
                    provenance,
                    attributes={
                        **dict(provenance.attributes),
                        "circuit_number": circuit_number,
                        **(
                            {"shared_raceway_group": shared_raceway_group}
                            if shared_raceway_group is not None
                            else {}
                        ),
                    },
                )
                source_port = port_for(
                    source_entity,
                    f"source:circuit:{circuit_number}",
                    number_provenance,
                )
                load_ports = tuple(
                    port_for(
                        entity,
                        f"sink:circuit:{circuit_number}",
                        number_provenance,
                    )
                    for entity in sorted(load_entities, key=lambda item: item.id)
                )
                circuit_id = stable_id(
                    "circuit",
                    (
                        f"pdf-electrical:{document.source_id}:"
                        f"{source_entity.id}:{circuit_number}"
                    ),
                )
                bucket = evidence_bucket(
                    circuit_id=circuit_id,
                    name=f"{panel_tag} {circuit_number}",
                    source_port_id=source_port.id,
                    circuit_number=circuit_number,
                )
                bucket["load_port_ids"].update(port.id for port in load_ports)
                record_port_provenance(
                    bucket,
                    (source_port.id, *(port.id for port in load_ports)),
                    (number_provenance,),
                )
                bucket["confidence"].add(confidence)
                bucket["evidence_methods"].add(method)
                bucket["provenance"].append(number_provenance)
                bucket["evidence"].append(
                    {
                        "page": observation.page,
                        "source_element_id": observation.element_id,
                        "source_text": observation.text,
                        "method": method,
                        "panel_tag": panel_tag,
                        "circuit_number": circuit_number,
                        "circuit_numbers": list(numbers),
                        "load_ids": [entity.id for entity in load_entities],
                        "schedule_validated": panel_tag in confirmed_schedules,
                        "confidence": confidence,
                        "status": "resolved",
                        **(
                            {"shared_raceway_group": shared_raceway_group}
                            if shared_raceway_group is not None
                            else {}
                        ),
                    }
                )

        recognized_panel_tag_re = re.compile(
            r"(?<![A-Z0-9_.-])(?:"
            + "|".join(
                re.escape(panel)
                for panel in sorted(recognized_panels, key=lambda item: (-len(item), item))
            )
            + r")-\s*\d+(?:\s*,\s*\d+)*\b",
            re.IGNORECASE,
        ) if recognized_panels else None
        explicit_circuit_tag_texts = [
            observation
            for observation in texts
            if observation.element_id not in schedule_text_ids
            and recognized_panel_tag_re is not None
            and recognized_panel_tag_re.search(observation.text)
        ]
        # Branch-run candidates are every plausible wiring vector, NOT only
        # those near an already-recognized panel tag. Seeding from annotations
        # meant an arrowed leader whose annotation does not parse was never
        # assembled at all, so it could not be diagnosed -- which made
        # `no_panel_token` unreachable for exactly the case #72 names.
        # Homerun arrowheads (including segmented 3-stroke and filled-box
        # arrowheads) were detected before symbol matching so acute-triangle
        # arrowheads are not misclassified as placed devices or equipment.
        # Unmatched glyph clusters sometimes absorb an arrowhead together with
        # its short curved homerun stem. Release open non-symbol strokes in
        # glyph_vector_ids that connect directly to a detected homerun arrowhead.
        snap_tolerance_pt = self.topology_snap_radius_pt
        homerun_stem_glyph_ids: set[str] = set()
        if homerun_arrowheads and glyph_vector_ids:
            glyph_candidates = [
                vector
                for vector in vectors
                if vector.element_id in glyph_vector_ids
                and vector.element_id not in vector_symbol_ids
                and vector.element_id not in homerun_arrowhead_ids
                and vector.element_id not in screened_background_ids
                and not vector.closed
                and not _vector_contains_bezier(vector)
                and any(first != second for first, second in _vector_segments(vector))
            ]
            if glyph_candidates:
                g_cell = max(snap_tolerance_pt * 4.0, 8.0)
                g_grid: dict[tuple[int, int, int], list[int]] = {}
                g_cells_list: list[set[tuple[int, int]]] = []
                for gi, gv in enumerate(glyph_candidates):
                    gcells = {
                        (int(pt[0] // g_cell), int(pt[1] // g_cell))
                        for pt in gv.points_pt
                    }
                    g_cells_list.append(gcells)
                    for cx, cy in gcells:
                        g_grid.setdefault((gv.page, cx, cy), []).append(gi)
                g_queue: list[int] = []
                g_seen: set[int] = set()
                for arrow in homerun_arrowheads:
                    acells = {
                        (int(pt[0] // g_cell), int(pt[1] // g_cell))
                        for pt in arrow.points_pt
                    }
                    for cx, cy in acells:
                        for ox in (-1, 0, 1):
                            for oy in (-1, 0, 1):
                                for gi in g_grid.get((arrow.page, cx + ox, cy + oy), ()):
                                    if gi in g_seen:
                                        continue
                                    if _arrowhead_touches_path(arrow, glyph_candidates[gi], tolerance_pt=snap_tolerance_pt):
                                        g_seen.add(gi)
                                        g_queue.append(gi)
                while g_queue:
                    gi = g_queue.pop()
                    gv = glyph_candidates[gi]
                    homerun_stem_glyph_ids.add(gv.element_id)
                    for cx, cy in g_cells_list[gi]:
                        for ox in (-1, 0, 1):
                            for oy in (-1, 0, 1):
                                for n_gi in g_grid.get((gv.page, cx + ox, cy + oy), ()):
                                    if n_gi in g_seen:
                                        continue
                                    if _paths_touch(gv, glyph_candidates[n_gi], tolerance_pt=snap_tolerance_pt):
                                        g_seen.add(n_gi)
                                        g_queue.append(n_gi)
        vector_symbol_ids.update(
            _coincident_symbol_stroke_ids(vectors, vector_symbol_ids)
        )
        circuit_glyph_exclusions = glyph_vector_ids - homerun_stem_glyph_ids
        circuit_vectors = [
            vector
            for vector in vectors
            if vector.element_id not in homerun_arrowhead_ids
            and vector.element_id not in screened_background_ids
            and not vector.closed
            and not (
                len(vector.points_pt) >= 4
                and _distance_pt(
                    vector.points_pt[0][0],
                    vector.points_pt[0][1],
                    vector.points_pt[-1][0],
                    vector.points_pt[-1][1],
                )
                <= 1e-3
            )
            and not _vector_contains_bezier(vector)
            and vector.element_id not in vector_symbol_ids
            and vector.element_id not in circuit_glyph_exclusions
            and any(first != second for first, second in _vector_segments(vector))
        ]
        conductor_tick_ids = _detect_conductor_tick_mark_ids(circuit_vectors)
        if conductor_tick_ids:
            circuit_vectors = [
                vector
                for vector in circuit_vectors
                if vector.element_id not in conductor_tick_ids
            ]

        # Spatial index so neighbour lookup is local instead of all-pairs. Cells
        # are keyed by page, and each vector is registered along its segments at
        # cell-sized steps so a long run is found from anywhere it passes, not
        # only at its vertices.
        snap_tolerance_pt = self.topology_snap_radius_pt
        cell_pt = max(snap_tolerance_pt * 4.0, 8.0)

        def circuit_cells(vector: PdfVectorPathObservation) -> set[tuple[int, int]]:
            cells: set[tuple[int, int]] = set()
            for first, second in _vector_segments(vector) or ():
                span = _distance_pt(first[0], first[1], second[0], second[1])
                steps = int(span / cell_pt) + 1
                for step in range(steps + 1):
                    ratio = step / steps
                    cells.add(
                        (
                            int((first[0] + (second[0] - first[0]) * ratio) // cell_pt),
                            int((first[1] + (second[1] - first[1]) * ratio) // cell_pt),
                        )
                    )
            for point in vector.points_pt:
                cells.add((int(point[0] // cell_pt), int(point[1] // cell_pt)))
            return cells

        assigned: dict[int, int] = {}
        circuit_vector_cells: list[set[tuple[int, int]]] = []
        circuit_grid: dict[tuple[int, int, int], set[int]] = {}
        for index, vector in enumerate(circuit_vectors):
            cells = circuit_cells(vector)
            circuit_vector_cells.append(cells)
            for cell_x, cell_y in cells:
                circuit_grid.setdefault((vector.page, cell_x, cell_y), set()).add(index)

        def claim_circuit_vector(index: int, component_key: int) -> None:
            """Take a vector out of the index as it joins a component.

            A claimed vector can never be claimed again, so leaving it in the
            grid only makes every later neighbour query re-walk it. Removing it
            is what keeps a dense cluster from costing one full scan per member.
            """
            assigned[index] = component_key
            vector = circuit_vectors[index]
            for cell_x, cell_y in circuit_vector_cells[index]:
                bucket = circuit_grid.get((vector.page, cell_x, cell_y))
                if bucket is not None:
                    bucket.discard(index)

        def circuit_neighbors_of_path(
            path: PdfVectorPathObservation,
            grid: dict[tuple[int, int, int], list[int]],
            cells: set[tuple[int, int]],
        ) -> set[int]:
            found: set[int] = set()
            for cell_x, cell_y in cells:
                for offset_x in (-1, 0, 1):
                    for offset_y in (-1, 0, 1):
                        found.update(
                            grid.get((path.page, cell_x + offset_x, cell_y + offset_y), ())
                        )
            return found

        def circuit_neighbors(index: int) -> set[int]:
            vector = circuit_vectors[index]
            found: set[int] = set()
            for cell_x, cell_y in circuit_vector_cells[index]:
                for offset_x in (-1, 0, 1):
                    for offset_y in (-1, 0, 1):
                        found.update(
                            circuit_grid.get(
                                (vector.page, cell_x + offset_x, cell_y + offset_y),
                                (),
                            )
                        )
            found.discard(index)
            return found

        # Closed paths are not branch members, but an unclaimed outline that
        # touches a branch is positive evidence that it entered architecture.
        # Keep recognized symbol outlines out of this index: a branch may
        # legitimately terminate at its device's own closed mark.
        unclaimed_closed = [
            vector for vector in vectors
            if vector.closed
            and vector.element_id not in vector_symbol_ids
            and vector.element_id not in homerun_arrowhead_ids
            and not _is_white_wipeout_mask(vector)
        ]
        closed_grid: dict[tuple[int, int, int], list[int]] = {}
        for index, vector in enumerate(unclaimed_closed):
            for cell_x, cell_y in circuit_cells(vector):
                closed_grid.setdefault((vector.page, cell_x, cell_y), []).append(index)

        def touching_unclaimed_closed(
            component: Sequence[PdfVectorPathObservation],
        ) -> PdfVectorPathObservation | None:
            for branch in component:
                for index in sorted(
                    circuit_neighbors_of_path(branch, closed_grid, circuit_cells(branch)),
                    key=lambda item: unclaimed_closed[item].element_id,
                ):
                    closed = unclaimed_closed[index]
                    if _paths_cross_or_touch(branch, closed, tolerance_pt=snap_tolerance_pt):
                        return closed
            return None

        def component_own_symbol_outlines(
            component: Sequence[PdfVectorPathObservation],
        ) -> tuple[PdfVectorPathObservation, ...]:
            """The component's own recognized symbol outline vectors.

            A branch legitimately terminates at its device's own closed mark,
            and a wall classifier shown the same combined sheet may claim that
            mark's strokes as wall evidence. Contact with those strokes is the
            device, not architecture, and must not read as a wall conflict.
            """

            if not component:
                return ()
            page = component[0].page
            outlines = [
                vector
                for vector in vectors
                if vector.page == page and vector.element_id in vector_symbol_ids
            ]
            return tuple(
                outline
                for outline in outlines
                if any(
                    _paths_touch(outline, branch, tolerance_pt=snap_tolerance_pt)
                    for branch in component
                )
            )

        # Assemble components by growing outward from each homerun arrowhead.
        # The arrowhead is the signature of a homerun, so this both bounds the
        # work by the (small) arrowhead count and finds arrowed runs whose
        # annotation is absent or unparseable.
        def component_encloses_area(
            component: Sequence[PdfVectorPathObservation],
        ) -> PdfVectorPathObservation | None:
            """Return a vector proving this component encloses space.

            Branch wiring distributes radially: it tees, but it never loops
            back on itself, so it spans no area. Architectural linework --
            wall grids, partitions, hatching -- exists to enclose space, so it
            does.

            The graph is built on CONTACT POINTS, not on vectors. A tee drawn
            as three segments leaving one point is ordinary wiring, yet each of
            those segments touches the other two, so a vector-level graph sees
            a triangle and calls it a loop. With points as nodes that tee is a
            single node of degree three: still a tree, still lawful.

            Points are clustered by the same snap relation the component
            builder used, through a grid of neighbouring cells rather than by
            rounding each coordinate independently. Independent rounding made
            the verdict depend on where identical geometry happened to fall
            against the bin boundaries, so one run with a drafting gap could
            split into two nodes and read as a two-edge loop.

            Both the adjacency scan and the clustering are spatially local, and
            the search returns on the first cycle it sees rather than after a
            complete pass.

            Known gap, tracked in #76: architecture drawn as a simple chain is
            also a tree, so this does not catch it. Connectivity alone cannot
            separate a chain of wall segments from a chain of conduit; that
            needs evidence this lane does not currently receive.
            """
            tolerance = self.topology_snap_radius_pt
            cell = max(tolerance * 2.0, 1.0)

            def cells_around(point: tuple[float, float]):
                base_x, base_y = int(point[0] // cell), int(point[1] // cell)
                for offset_x in (-1, 0, 1):
                    for offset_y in (-1, 0, 1):
                        yield (base_x + offset_x, base_y + offset_y)

            # Local index over this component's own members.
            member_grid: dict[tuple[int, int], list[int]] = {}
            member_cells: list[set[tuple[int, int]]] = []
            for index, vector in enumerate(component):
                own = circuit_cells(vector)
                member_cells.append(own)
                for key in own:
                    member_grid.setdefault(key, []).append(index)

            # Contact points per member, found only against local candidates.
            def midpoint(vector: PdfVectorPathObservation) -> tuple[float, float]:
                points = vector.points_pt
                middle = points[len(points) // 2]
                return (float(middle[0]), float(middle[1]))

            # Each member contributes its own midpoint as a node. Two strokes
            # painted over each other share that midpoint and collapse to one
            # edge, while two genuinely different paths between the same pair
            # of ends keep distinct midpoints and still form a real loop.
            contacts: dict[int, list[tuple[float, float]]] = {
                index: [vector.points_pt[0], midpoint(vector), vector.points_pt[-1]]
                for index, vector in enumerate(component)
            }
            for index, vector in enumerate(component):
                candidates: set[int] = set()
                for cell_x, cell_y in member_cells[index]:
                    for offset_x in (-1, 0, 1):
                        for offset_y in (-1, 0, 1):
                            candidates.update(
                                member_grid.get((cell_x + offset_x, cell_y + offset_y), ())
                            )
                for other_index in candidates:
                    if other_index <= index:
                        continue
                    other = component[other_index]
                    if not _paths_touch(vector, other, tolerance_pt=tolerance):
                        continue
                    for point in (other.points_pt[0], other.points_pt[-1]):
                        if _point_path_distance_pt(point, vector) <= tolerance:
                            contacts[index].append(point)
                            contacts[other_index].append(point)
                    for point in (vector.points_pt[0], vector.points_pt[-1]):
                        if _point_path_distance_pt(point, other) <= tolerance:
                            contacts[index].append(point)
                            contacts[other_index].append(point)

            # Cluster unique contact points by proximity against local candidates.
            # Identical coordinates have distance 0 and always share one cluster,
            # so deduplicating in first-appearance order preserves exact equivalence
            # classes while avoiding quadratic work on shared vertices.
            points: list[tuple[float, float]] = list(
                dict.fromkeys(
                    point for values in contacts.values() for point in values
                )
            )
            point_grid: dict[tuple[int, int], list[int]] = {}
            for index, point in enumerate(points):
                point_grid.setdefault(
                    (int(point[0] // cell), int(point[1] // cell)), []
                ).append(index)

            point_parent = list(range(len(points)))

            def point_find(index: int) -> int:
                while point_parent[index] != index:
                    point_parent[index] = point_parent[point_parent[index]]
                    index = point_parent[index]
                return index

            hypot = math.hypot
            grid_get = point_grid.get
            for index, (px, py) in enumerate(points):
                bx, by = int(px // cell), int(py // cell)
                for ox_off in (-1, 0, 1):
                    gx = bx + ox_off
                    for oy_off in (-1, 0, 1):
                        bucket = grid_get((gx, by + oy_off))
                        if not bucket:
                            continue
                        for other_index in bucket:
                            if other_index <= index:
                                continue
                            ox, oy = points[other_index]
                            dx = px - ox
                            if dx > tolerance or dx < -tolerance:
                                continue
                            dy = py - oy
                            if dy > tolerance or dy < -tolerance:
                                continue
                            if hypot(dx, dy) <= tolerance:
                                left = point_find(index)
                                right = point_find(other_index)
                                if left != right:
                                    if left < right:
                                        point_parent[right] = left
                                    else:
                                        point_parent[left] = right

            node_of: dict[tuple[float, float], int] = {
                point: point_find(index) for index, point in enumerate(points)
            }

            parent: dict[int, int] = {}

            def find(key: int) -> int:
                parent.setdefault(key, key)
                while parent[key] != key:
                    parent[key] = parent[parent[key]]
                    key = parent[key]
                return key

            # A cycle needs DISTINCT edges. Two vectors drawing the same edge
            # are parallel edges in a multigraph, and parallel edges enclose no
            # area, so they must not read as a loop. Overprinted and duplicated
            # strokes are ordinary in exported CAD.
            drawn: set[tuple[int, int]] = set()
            for index, vector in enumerate(component):
                start_point = vector.points_pt[0]
                seen: dict[int, tuple[float, float]] = {}
                for point in contacts[index]:
                    seen.setdefault(node_of[point], point)
                ordered = sorted(
                    seen.items(),
                    key=lambda item: _distance_pt(
                        start_point[0], start_point[1], item[1][0], item[1][1]
                    ),
                )
                # Each span between consecutive contacts is one edge.
                for (left, _lp), (right, _rp) in zip(ordered, ordered[1:]):
                    if left == right:
                        continue
                    edge = (min(left, right), max(left, right))
                    if edge in drawn:
                        continue
                    drawn.add(edge)
                    left_root, right_root = find(left), find(right)
                    if left_root == right_root:
                        return vector
                    parent[left_root] = right_root
            return None

        circuit_legend_only_pages = _legend_only_pages(
            texts,
            {
                int(region["page"])
                for region in legend_recognition.get("regions", ())
                if isinstance(region, Mapping) and "page" in region
            }
            or selected_page_numbers,
        )
        circuit_device_pages = {
            entity_source_positions[entity.id][0]
            for entity in devices
            if entity.id in entity_source_positions
        }
        circuit_excluded_pages = (
            set(excluded_reasons)
            | circuit_legend_only_pages
            | _non_plan_circuit_excluded_pages(
                texts,
                selected_page_numbers,
                circuit_device_pages,
            )
        )
        circuit_excluded_text_ids = (
            schedule_text_ids
            | legend_text_ids
            | _legend_fixture_type_tag_text_ids(
                texts,
                recognized_panels=recognized_panels,
            )
        )
        title_block_right_x_by_page = _right_title_block_x_by_page(
            document,
            texts,
            recognized_panels,
            selected_page_numbers,
        )
        keynote_bubble_boxes_by_page = _keynote_callout_bubble_boxes_by_page(
            vectors,
            texts,
        )
        tessellated_fill_arrowhead_ids = _filled_tessellation_arrowhead_ids(
            homerun_arrowheads,
            vectors,
        )
        boxed_open_arrowhead_ids = _arrowhead_inside_small_closed_box_ids(
            homerun_arrowheads,
            vectors,
        )
        shx_letter_a_arrowhead_ids = _shx_letter_a_arrowhead_ids(
            homerun_arrowheads,
            vectors,
        )
        shx_text_run_arrowhead_ids = _shx_text_run_arrowhead_ids(
            homerun_arrowheads,
            vectors,
        )
        circuit_components: dict[int, list[PdfVectorPathObservation]] = {}
        for arrow_position, arrowhead in enumerate(homerun_arrowheads):
            if arrowhead.page in circuit_excluded_pages:
                continue
            if (
                arrowhead.element_id in boxed_open_arrowhead_ids
                or arrowhead.element_id in shx_letter_a_arrowhead_ids
                or arrowhead.element_id in shx_text_run_arrowhead_ids
            ):
                continue
            if arrowhead.metadata.get("synthetic_segmented_arrowhead") and (
                arrowhead.element_id in tessellated_fill_arrowhead_ids
                or not _is_symmetric_isosceles_arrowhead(arrowhead.points_pt)
            ):
                continue
            tb_right_x = title_block_right_x_by_page.get(arrowhead.page)
            if tb_right_x is not None:
                ab = _vector_bbox(arrowhead)
                if (ab[0] + ab[2]) / 2.0 >= tb_right_x:
                    continue
            arrow_frame_box = legend_frame_boxes.get(arrowhead.page)
            if arrow_frame_box is not None:
                ab = _vector_bbox(arrowhead)
                ax = (ab[0] + ab[2]) / 2.0
                ay = (ab[1] + ab[3]) / 2.0
                if (
                    arrow_frame_box[0] <= ax <= arrow_frame_box[2]
                    and arrow_frame_box[1] <= ay <= arrow_frame_box[3]
                ):
                    continue
            seeds = [
                index
                for index in circuit_neighbors_of_path(
                    arrowhead,
                    circuit_grid,
                    circuit_cells(arrowhead),
                )
                if circuit_vectors[index].page == arrowhead.page
                and index not in assigned
                and _arrowhead_touches_path(
                    arrowhead,
                    circuit_vectors[index],
                    tolerance_pt=snap_tolerance_pt,
                )
            ]
            if not seeds:
                continue
            component_key = arrow_position
            # Claim membership at ENQUEUE, not at dequeue. Marking on dequeue
            # left every queued-but-unclaimed vector visible to each subsequent
            # pop, so a densely touching cluster re-compared the same pairs
            # once per member and the scan stayed quadratic. Claiming on entry
            # means each vector is compared once.
            members: list[int] = []
            queue: list[int] = []
            for seed in seeds:
                if seed in assigned:
                    continue
                claim_circuit_vector(seed, component_key)
                members.append(seed)
                queue.append(seed)
            while queue:
                index = queue.pop()
                for neighbor in circuit_neighbors(index):
                    if neighbor in assigned:
                        continue
                    if not _paths_touch(
                        circuit_vectors[index],
                        circuit_vectors[neighbor],
                        tolerance_pt=snap_tolerance_pt,
                    ):
                        continue
                    claim_circuit_vector(neighbor, component_key)
                    members.append(neighbor)
                    queue.append(neighbor)
            if members:
                circuit_components[component_key] = [
                    circuit_vectors[index] for index in sorted(members)
                ]

        consumed_explicit_tag_ids: set[str] = set()
        homerun_components = [
            component
            for component in sorted(
                circuit_components.values(),
                key=lambda items: (
                    items[0].page,
                    tuple(sorted(item.element_id for item in items)),
                ),
            )
        ]

        # Evaluate all source-bound branches before materializing ANY circuit.
        # Otherwise an earlier direct/eligible path could rescue a later rejected run.
        branch_geometry_diagnostics: list[dict[str, Any]] = []
        rejected_branch_vector_ids: set[str] = set()
        rejected_branch_load_ids: set[str] = set()
        rejected_branch_annotation_ids: set[str] = set()
        unresolved_branch_vector_ids: set[str] = set()
        unresolved_branch_load_ids: set[str] = set()
        branch_ownership_diagnostics: list[dict[str, Any]] = []
        branch_claims = {}
        branch_evidence_by_page = {}
        owned_branch_vectors_by_load: dict[str, set[str]] = {}
        def reject_strict_branch(component):
            if architecture_document is None or not component:
                return
            page = component[0].page
            rejected_branch_vector_ids.update(v.element_id for v in component)
            for entity in devices:
                if entity_source_positions[entity.id][0] == page and _point_within_component_distance_pt(
                    entity_source_positions[entity.id][1:],
                    component,
                    self.topology_endpoint_radius_pt,
                ):
                        rejected_branch_load_ids.add(entity.id)
            for text in texts:
                if text.page == page and _point_within_component_distance_pt(
                    (text.x_pt, text.y_pt),
                    component,
                    self.topology_annotation_radius_pt,
                ):
                    rejected_branch_annotation_ids.add(text.element_id)
        if architecture_document is not None:
            from .branch_ownership import source_branch_evidence
            for page in selected_page_numbers:
                evidence = source_branch_evidence(document, page=page)
                branch_evidence_by_page[page] = evidence
                branch_claims.update((claim.vector_id, claim) for claim in evidence.claims)
            # Evaluate complete components before ANY membership sink. This
            # includes unarrowed paths used by direct-tag and topology passes.
            # Coverage is broader than the paths a materializer understands.
            # Curves and unclaimed closed paths must not vanish from the
            # ownership boundary while the residual straight run is certified.
            ownership_vectors = [v for v in vectors
                if v.page in selected_page_set
                and v.element_id not in vector_symbol_ids
                and v.element_id not in glyph_vector_ids]
            roots = list(range(len(ownership_vectors)))
            def branch_root(index):
                while roots[index] != index:
                    roots[index] = roots[roots[index]]
                    index = roots[index]
                return index
            for left, right in _topology_candidate_pairs(ownership_vectors, snap_tolerance_pt):
                if _paths_cross_or_touch(ownership_vectors[left], ownership_vectors[right],
                                         tolerance_pt=snap_tolerance_pt):
                    a, b = branch_root(left), branch_root(right)
                    roots[max(a, b)] = min(a, b)
            ownership_components = {}
            for index, vector in enumerate(ownership_vectors):
                ownership_components.setdefault(branch_root(index), []).append(vector)
            for component in ownership_components.values():
                page = component[0].page
                unknown = sorted(v.element_id for v in component
                    if branch_claims[v.element_id].classification != "electrical")
                attached = {entity.id for entity in devices
                    if entity_source_positions[entity.id][0] == page
                    and _point_within_component_distance_pt(
                        entity_source_positions[entity.id][1:],
                        component,
                        self.topology_endpoint_radius_pt,
                    )}
                # Keep source candidates visible even when no recognized load
                # can be attached. No trimming and no unknown-as-wiring fallback.
                source_evidence = branch_evidence_by_page[page]
                row = {"page": page, "source_element_ids": sorted(v.element_id for v in component),
                    "content_sha256": source_evidence.content_sha256,
                    "observation_sha256": source_evidence.observation_sha256,
                    "frame_pt": list(source_evidence.frame_pt),
                    "producer": source_evidence.producer, "producer_version": source_evidence.version,
                    "status": "unresolved" if unknown else "electrical",
                    "unresolved_element_ids": unknown,
                    "claims": [{"vector_id": v.element_id,
                        "classification": branch_claims[v.element_id].classification,
                        "support_ids": list(branch_claims[v.element_id].support_ids),
                        "confidence": branch_claims[v.element_id].confidence}
                        for v in sorted(component, key=lambda v: v.element_id)]}
                # Ownership is necessary, not sufficient. Run every strict
                # geometry veto before ANY materializer, including direct tags
                # on unarrowed components. A later homerun-only continue cannot
                # revoke memberships already admitted by another path.
                geometry_reason = (
                    "branch_wall_evidence_missing" if page not in evidence_map else None
                )
                geometry_component = [v for v in component
                    if v.element_id not in homerun_arrowhead_ids]
                if not unknown and not geometry_reason and geometry_component:
                    enclosing = (touching_unclaimed_closed(geometry_component)
                        or component_encloses_area(geometry_component))
                    if enclosing is not None:
                        geometry_reason = "branch_run_not_isolated"
                        row["cycle_element_id"] = enclosing.element_id
                    else:
                        conflict = _wall_chain_conflict(geometry_component,
                            wall_chains_by_page.get(page, ()),
                            own_symbol_outlines=component_own_symbol_outlines(geometry_component),
                            tolerance_pt=snap_tolerance_pt)
                        if conflict is not None:
                            geometry_reason = "enters_classified_wall_chain"
                            row["wall_chain_id"] = conflict.chain_id
                if geometry_reason:
                    row["status"] = "unresolved"
                    row["reason_code"] = geometry_reason
                branch_ownership_diagnostics.append(row)
                if not unknown and not geometry_reason:
                    for owner_id in attached:
                        owned_branch_vectors_by_load.setdefault(owner_id, set()).update(
                            v.element_id for v in component)
                    continue
                reject_strict_branch(component)
                if attached:
                    unresolved_circuits.append({**row, "kind": "branch_ownership",
                        "source_element_id": row["source_element_ids"][0],
                        "reason_code": geometry_reason or "branch_ownership_unresolved",
                        "reason": (
                            "selected page has no source-bound wall handoff"
                            if geometry_reason == "branch_wall_evidence_missing" else
                            "whole-component geometry rejected before materialization"
                            if geometry_reason else "whole-component electrical ownership is not established"
                        )})
            # The compatibility single-page handoff cannot authorize even a
            # geometry-free direct tag or named-text link on another page.
            # Preserve recognition, but reject all unsupported circuit claims.
            missing_handoff_pages = selected_page_set - evidence_map.keys()
            rejected_branch_load_ids.update(
                entity.id for entity in devices
                if entity_source_positions[entity.id][0] in missing_handoff_pages
            )
            rejected_branch_annotation_ids.update(
                text.element_id for text in texts if text.page in missing_handoff_pages
            )
        if architecture_document is not None:
            from .branch_geometry import discriminate_branch_geometry
            source_vectors = {vector.element_id: vector for vector in vectors}
            checked_components = []
            for component in homerun_components:
                page = component[0].page
                seeds = tuple(arrow.element_id for arrow in homerun_arrowheads
                    if arrow.page == page and any(_paths_touch(arrow, vector,
                        tolerance_pt=snap_tolerance_pt) for vector in component))
                result = discriminate_branch_geometry(
                    document, seed_vector_ids=seeds,
                    eligible_vector_ids=tuple(vector.element_id for vector in circuit_vectors),
                    own_symbol_outline_ids=tuple(vector.element_id for vector in
                        component_own_symbol_outlines(component) if vector.closed),
                    wall_evidence=evidence_map.get(page),
                    architecture_document=architecture_document,
                    snap_tolerance_pt=snap_tolerance_pt,
                )
                row = {"page": result.page, "source_id": result.source_id,
                    "status": result.status, "reason_code": result.reason_code,
                    "source_element_ids": list(result.vector_ids),
                    "arrowhead_ids": list(result.arrowhead_ids),
                    "wall_chain_ids": list(result.wall_chain_ids),
                    "wall_evidence_element_ids": list(result.wall_source_element_ids),
                    "architecture_evidence_status": result.architecture_evidence_status}
                branch_geometry_diagnostics.append(row)
                complete = [source_vectors[key] for key in result.vector_ids]
                if result.status == "eligible":
                    checked_components.append(complete)
                    continue
                rejected_branch_vector_ids.update(result.vector_ids)
                for entity in devices:
                    entity_page, x_pt, y_pt = entity_source_positions[entity.id]
                    if entity_page == page and complete and _point_within_component_distance_pt(
                        (x_pt, y_pt),
                        complete,
                        self.topology_endpoint_radius_pt,
                    ):
                        rejected_branch_load_ids.add(entity.id)
                for observation in texts:
                    if observation.page == page and complete and _point_within_component_distance_pt(
                        (observation.x_pt, observation.y_pt),
                        complete,
                        self.topology_annotation_radius_pt,
                    ):
                        rejected_branch_annotation_ids.add(observation.element_id)
                unresolved_circuits.append({**row, "kind": "homerun",
                    "source_element_id": result.arrowhead_ids[0],
                    "reason": "source-bound branch geometry rejected; alternative passes cannot rescue it"})
            homerun_components = checked_components

        # One annotation cannot circuit two disconnected branch runs. Count how
        # many components each annotation is in range of first, so an
        # annotation claimed by more than one fails closed as ambiguous instead
        # of silently attaching every run it happens to sit near.
        parallel_homerun_assignments = _disambiguate_parallel_homerun_annotations(
            homerun_components,
            homerun_arrowheads,
            snap_tolerance_pt,
            texts,
            circuit_excluded_text_ids,
            set(recognized_panels),
            self.topology_annotation_radius_pt,
            rejected_branch_vector_ids,
        )
        annotation_claim_counts: Counter[str] = Counter()
        for comp_index, component in enumerate(homerun_components):
            has_annotation = False
            if comp_index in parallel_homerun_assignments:
                assigned_obs = parallel_homerun_assignments[comp_index]
                annotation_claim_counts[assigned_obs.element_id] += 1
                has_annotation = True
            else:
                for observation in texts:
                    if (
                        observation.page != component[0].page
                        or observation.page in circuit_excluded_pages
                        or observation.element_id in circuit_excluded_text_ids
                        or not _is_explicit_circuit_annotation(
                            observation.text,
                            recognized_panels=recognized_panels,
                        )
                    ):
                        continue
                    if _point_within_component_distance_pt(
                        (observation.x_pt, observation.y_pt),
                        component,
                        self.topology_annotation_radius_pt,
                    ):
                        annotation_claim_counts[observation.element_id] += 1
                        has_annotation = True
            if architecture_document is not None and not has_annotation:
                # Eligibility only excludes supported geometry conflicts. A
                # positive wall claim elsewhere does not resolve this run's
                # missing circuit intent. Preserve its no_panel_token outcome
                # across direct-tag, named-text and topology materializers.
                unresolved_branch_vector_ids.update(item.element_id for item in component)
                page = component[0].page
                for entity in devices:
                    entity_page, x_pt, y_pt = entity_source_positions[entity.id]
                    if entity_page == page and _point_within_component_distance_pt(
                        (x_pt, y_pt),
                        component,
                        self.topology_endpoint_radius_pt,
                    ):
                        unresolved_branch_load_ids.add(entity.id)

        def consume_failed_homerun_annotations(
            comp_index: int,
            component: Sequence[PdfVectorPathObservation],
            *,
            arrowheads_only: bool = False,
        ) -> None:
            if comp_index in parallel_homerun_assignments:
                assigned_obs = parallel_homerun_assignments[comp_index]
                consumed_explicit_tag_ids.add(assigned_obs.element_id)
                if "#split:" in assigned_obs.element_id:
                    consumed_explicit_tag_ids.add(
                        assigned_obs.element_id.split("#split:", 1)[0]
                    )
                return
            comp_page = component[0].page
            anchor = component
            if arrowheads_only:
                arrows = [
                    arrow
                    for arrow in homerun_arrowheads
                    if arrow.page == comp_page
                    and any(
                        _paths_touch(arrow, vector, tolerance_pt=snap_tolerance_pt)
                        for vector in component
                    )
                ]
                if arrows:
                    anchor = arrows
            for obs in texts:
                if (
                    obs.page != comp_page
                    or obs.page in circuit_excluded_pages
                    or obs.element_id in circuit_excluded_text_ids
                    or not _is_explicit_circuit_annotation(
                        obs.text,
                        recognized_panels=recognized_panels,
                    )
                ):
                    continue
                if _point_within_component_distance_pt(
                    (obs.x_pt, obs.y_pt),
                    anchor,
                    self.topology_annotation_radius_pt,
                ):
                    consumed_explicit_tag_ids.add(obs.element_id)
                    if "#split:" in obs.element_id:
                        consumed_explicit_tag_ids.add(
                            obs.element_id.split("#split:", 1)[0]
                        )

        for comp_index, component in enumerate(homerun_components):
            page = component[0].page
            if rejected_branch_vector_ids.intersection(v.element_id for v in component):
                continue
            load_entities = [
                entity
                for entity in devices
                if entity_source_positions[entity.id][0] == page
                and _point_within_component_distance_pt(
                    (
                        entity_source_positions[entity.id][1],
                        entity_source_positions[entity.id][2],
                    ),
                    component,
                    self.topology_endpoint_radius_pt,
                )
            ]
            if not load_entities:
                reject_strict_branch(component)
                keynote_candidates: list[PdfVectorPathObservation] = [
                    vec
                    for vec in component
                    if vec.closed
                    or (
                        len(vec.points_pt) >= 4
                        and _distance_pt(
                            vec.points_pt[0][0],
                            vec.points_pt[0][1],
                            vec.points_pt[-1][0],
                            vec.points_pt[-1][1],
                        )
                        <= 1.0
                    )
                ]
                for cand in (
                    touching_unclaimed_closed(component),
                    component_encloses_area(component),
                ):
                    if cand is not None:
                        keynote_candidates.append(cand)
                if any(
                    _is_keynote_callout_cycle(component, cand, texts)
                    for cand in keynote_candidates
                ) or _component_touches_keynote_bubble(
                    component,
                    keynote_bubble_boxes_by_page.get(page, ()),
                    tolerance_pt=snap_tolerance_pt,
                ) or _is_prose_note_callout_leader(
                    component,
                    texts,
                    recognized_panels=recognized_panels,
                    circuit_check_radius_pt=self.topology_annotation_radius_pt,
                ):
                    continue
                # An arrowed leader touching no recognized device is a
                # dimension or annotation leader, not a homerun. #72 names this
                # case directly, and it is the accurate code for it.
                consume_failed_homerun_annotations(comp_index, component)
                unresolved_circuits.append(
                    {
                        "kind": "homerun",
                        "page": page,
                        "source_element_id": sorted(
                            item.element_id for item in component
                        )[0],
                        "status": "unresolved",
                        "reason_code": "arrow_not_associated_to_device",
                        "reason": (
                            "homerun arrow is not associated with a recognized device"
                        ),
                    }
                )
                continue
            enclosing = touching_unclaimed_closed(component) or component_encloses_area(component)
            if enclosing is not None:
                reject_strict_branch(component)
                if _is_keynote_callout_cycle(
                    component, enclosing, texts
                ) or _component_touches_keynote_bubble(
                    component,
                    keynote_bubble_boxes_by_page.get(page, ()),
                    tolerance_pt=snap_tolerance_pt,
                ):
                    continue
                consume_failed_homerun_annotations(comp_index, component, arrowheads_only=True)
                unresolved_circuits.append(
                    {
                        "kind": "homerun",
                        "page": page,
                        "source_element_id": sorted(
                            item.element_id for item in component
                        )[0],
                        "status": "unresolved",
                        "reason_code": "branch_run_not_isolated",
                        "reason": (
                            "arrowed leader reaches geometry that encloses "
                            "space, which branch wiring does not do"
                        ),
                        "cycle_element_id": enclosing.element_id,
                        "component_vector_count": len(component),
                    }
                )
                continue
            wall_conflict = _wall_chain_conflict(
                component,
                wall_chains_by_page.get(page, ()),
                own_symbol_outlines=component_own_symbol_outlines(component),
                tolerance_pt=snap_tolerance_pt,
            )
            if wall_conflict is not None:
                reject_strict_branch(component)
                consume_failed_homerun_annotations(comp_index, component, arrowheads_only=True)
                unresolved_circuits.append(
                    {
                        "kind": "homerun",
                        "page": page,
                        "source_element_id": sorted(
                            item.element_id for item in component
                        )[0],
                        "source_element_ids": sorted(
                            item.element_id for item in component
                        ),
                        "status": "unresolved",
                        "reason_code": "enters_classified_wall_chain",
                        "reason": (
                            "branch run contacts positively classified "
                            "architectural wall evidence "
                            f"({evidence_map[page].evidence_kind} classifier "
                            f"{evidence_map[page].classifier} v{evidence_map[page].classifier_version}, "
                            + (
                                "open chain"
                                if wall_conflict.open
                                else "closed chain"
                            ) + "); connectivity alone cannot separate it "
                            "from wiring, so the circuit stays unresolved"
                        ),
                        "wall_chain_id": wall_conflict.chain_id,
                        "wall_evidence_element_ids": sorted(
                            {
                                element_id
                                for segment in wall_conflict.segments
                                for element_id in segment.source_element_ids
                            }
                        ),
                        "wall_evidence_source_sha256": evidence_map[page].content_sha256,
                        "component_vector_count": len(component),
                    }
                )
                continue
            if comp_index in parallel_homerun_assignments:
                nearby_annotations = [parallel_homerun_assignments[comp_index]]
            else:
                nearby_annotations = [
                    observation
                    for observation in texts
                    if observation.page == page
                    and observation.page not in circuit_excluded_pages
                    and observation.element_id not in circuit_excluded_text_ids
                    and _point_within_component_distance_pt(
                        (observation.x_pt, observation.y_pt),
                        component,
                        self.topology_annotation_radius_pt,
                    )
                ]
            parsed = [
                (
                    observation,
                    *_parse_explicit_circuit_tag(
                        observation.text,
                        recognized_panels=set(recognized_panels),
                        schedule_circuits=schedule_circuits,
                        confirmed_schedules=confirmed_schedules,
                        schedule_failures=schedule_failures,
                    ),
                )
                for observation in nearby_annotations
                if _is_explicit_circuit_annotation(
                    observation.text,
                    recognized_panels=recognized_panels,
                )
            ]
            if not parsed:
                if _is_prose_note_callout_leader(
                    component,
                    texts,
                    recognized_panels=recognized_panels,
                    circuit_check_radius_pt=self.topology_annotation_radius_pt,
                ):
                    continue
                unresolved_circuits.append(
                    {
                        "kind": "homerun",
                        "page": page,
                        "source_element_id": sorted(
                            item.element_id for item in component
                        )[0],
                        "source_element_ids": sorted(
                            item.element_id for item in component
                        ),
                        "status": "unresolved",
                        "reason_code": "no_panel_token",
                        "reason": (
                            "arrowed leader has no explicit panel/circuit annotation"
                        ),
                    }
                )
                continue
            if len(parsed) != 1:
                for observation, panel_tag, numbers, reason_code in parsed:
                    # Consume every competing annotation. Without this the
                    # direct-device-tag pass below re-reads the same text and
                    # resolves it anyway, which is the opposite of failing
                    # closed on an ambiguous association.
                    consumed_explicit_tag_ids.add(observation.element_id)
                    unresolved_circuits.append(
                        {
                            "kind": "homerun",
                            "page": page,
                            "source_element_id": observation.element_id,
                            "source_text": observation.text,
                            "panel_tag": panel_tag,
                            "circuit_numbers": list(numbers),
                            "status": "unresolved",
                            "reason_code": (
                                reason_code or "conflicting_homerun_annotations"
                            ),
                            "reason": (
                                "homerun does not have one unambiguous circuit annotation"
                            ),
                        }
                    )
                continue
            observation, panel_tag, numbers, reason_code = parsed[0]
            consumed_explicit_tag_ids.add(observation.element_id)
            if "#split:" in observation.element_id:
                consumed_explicit_tag_ids.add(
                    observation.element_id.split("#split:", 1)[0]
                )
            if annotation_claim_counts.get(observation.element_id, 0) > 1:
                unresolved_circuits.append(
                    {
                        "kind": "homerun",
                        "page": page,
                        "source_element_id": observation.element_id,
                        "source_text": observation.text,
                        "panel_tag": panel_tag,
                        "circuit_numbers": list(numbers),
                        "status": "unresolved",
                        "reason_code": "ambiguous_homerun_association",
                        "reason": (
                            "one circuit annotation is in range of more than one "
                            "disconnected branch run"
                        ),
                    }
                )
                continue
            if reason_code is not None or panel_tag is None:
                unresolved_circuits.append(
                    {
                        "kind": "homerun",
                        "page": page,
                        "source_element_id": observation.element_id,
                        "source_text": observation.text,
                        "panel_tag": panel_tag,
                        "circuit_numbers": list(numbers),
                        "status": "unresolved",
                        "reason_code": reason_code,
                        "reason": (
                            "schedule found, structure not confirmed"
                            if reason_code == "schedule_structure_not_confirmed"
                            else "homerun annotation failed closed"
                        ),
                    }
                )
                continue
            # A text used as the circuit annotation is not itself a load on the
            # circuit it names. This is what keeps an ordinary `EVSE-1` device
            # label from circuiting the device it labels, while still letting a
            # genuine `REC-1` annotation resolve on a sheet whose panel is also
            # named `REC`.
            annotation_owner_id = entity_identity_text_owner.get(observation.element_id)
            if annotation_owner_id is not None:
                load_entities = [
                    entity for entity in load_entities if entity.id != annotation_owner_id
                ]
            if not load_entities:
                unresolved_circuits.append(
                    {
                        "kind": "homerun",
                        "page": page,
                        "source_element_id": observation.element_id,
                        "source_text": observation.text,
                        "panel_tag": panel_tag,
                        "circuit_numbers": list(numbers),
                        "status": "unresolved",
                        "reason_code": "arrow_not_associated_to_device",
                        "reason": (
                            "homerun arrow is not associated with a recognized device"
                        ),
                    }
                )
                continue
            provenance_observation = (
                PdfTextObservation(
                    page=observation.page,
                    text=observation.text,
                    x_pt=observation.x_pt,
                    y_pt=observation.y_pt,
                    element_id=observation.element_id.split("#split:", 1)[0],
                    font_size_pt=observation.font_size_pt,
                    branch_legend_paint_supported=observation.branch_legend_paint_supported,
                )
                if "#split:" in observation.element_id
                else observation
            )
            record_explicit_circuit(
                observation=provenance_observation,
                panel_tag=panel_tag,
                numbers=numbers,
                load_entities=load_entities,
                method="pdf-homerun-annotation",
                confidence=0.96,
                branch_vector_ids=sorted(
                    item.element_id for item in component
                ),
            )

        for observation in texts:
            if (
                observation.element_id in consumed_explicit_tag_ids
                or observation.page in circuit_excluded_pages
                or observation.element_id in circuit_excluded_text_ids
                or not _is_explicit_circuit_annotation(
                    observation.text,
                    recognized_panels=recognized_panels,
                )
            ):
                continue
            panel_tag, numbers, reason_code = _parse_explicit_circuit_tag(
                observation.text,
                recognized_panels=set(recognized_panels),
                schedule_circuits=schedule_circuits,
                confirmed_schedules=confirmed_schedules,
                schedule_failures=schedule_failures,
            )
            # A direct tag has no leader to trace. Use the same configurable
            # local annotation association radius as the homerun pass, rather
            # than a second hard-coded cutoff with different boundary behavior.
            nearby_devices = [
                entity
                for entity in devices
                if entity_source_positions[entity.id][0] == observation.page
                and _distance_pt(
                    observation.x_pt,
                    observation.y_pt,
                    entity_source_positions[entity.id][1],
                    entity_source_positions[entity.id][2],
                ) <= self.topology_annotation_radius_pt
            ]
            if len(nearby_devices) > 1:
                # Passive low-voltage communication outlets (data, CATV, data J-boxes)
                # are not fed by line-voltage branch circuits; when a direct panel
                # circuit tag sits beside a powered device and a co-located passive
                # comms outlet, associate the circuit to the sole powered device.
                powered_nearby = [
                    entity
                    for entity in nearby_devices
                    if getattr(entity, "device_type", None)
                    not in _PASSIVE_LOW_VOLTAGE_DEVICE_TYPES
                ]
                if len(powered_nearby) == 1:
                    nearby_devices = powered_nearby
                elif len(powered_nearby) > 1:
                    # Pick nearest powered candidate only on strict dominance
                    # (<=0.5*radius, >=2x ratio, >=18 pt gap); else fail closed.
                    ranked_nearby = sorted(
                        (
                            _distance_pt(
                                observation.x_pt,
                                observation.y_pt,
                                entity_source_positions[entity.id][1],
                                entity_source_positions[entity.id][2],
                            ),
                            entity.id,
                            entity,
                        )
                        for entity in powered_nearby
                    )
                    nearest_dist = ranked_nearby[0][0]
                    second_dist = ranked_nearby[1][0]
                    if (
                        nearest_dist <= 0.5 * self.topology_annotation_radius_pt
                        and second_dist >= 2.0 * nearest_dist
                        and (second_dist - nearest_dist) >= 18.0
                    ):
                        nearby_devices = [ranked_nearby[0][2]]
            if len(nearby_devices) == 1 and entity_identity_text_owner.get(
                observation.element_id
            ) == nearby_devices[0].id:
                # This text IS that device's identity label. Reading it as the
                # device's own circuit assignment is self-referential and
                # states no circuit; #72 forbids inventing one.
                continue
            if reason_code == "panel_id_not_recognized" and not nearby_devices:
                # A standalone text with no homerun arrow, no recognized panelboard,
                # and no nearby recognized electrical device (e.g. architectural finish
                # tags like ``PT-1`` / ``WD-1`` or unscheduled fixture type codes like
                # ``LF-9``) carries no electrical circuit evidence.
                continue
            if reason_code is not None or panel_tag is None or len(nearby_devices) != 1:
                unresolved_circuits.append(
                    {
                        "kind": "device_circuit_tag",
                        "page": observation.page,
                        "source_element_id": observation.element_id,
                        "source_text": observation.text,
                        "panel_tag": panel_tag,
                        "circuit_numbers": list(numbers),
                        "status": "unresolved",
                        "reason_code": (
                            reason_code
                            or (
                                "arrow_not_associated_to_device"
                                if not nearby_devices
                                else "ambiguous_device_association"
                            )
                        ),
                        "reason": (
                            "schedule found, structure not confirmed"
                            if reason_code == "schedule_structure_not_confirmed"
                            else "direct circuit tag failed closed"
                        ),
                    }
                )
                continue
            record_explicit_circuit(
                observation=observation,
                panel_tag=panel_tag,
                numbers=numbers,
                load_entities=nearby_devices,
                method="pdf-device-circuit-tag",
                confidence=0.94,
            )

        for observation in texts:
            if (
                observation.page in circuit_excluded_pages
                or observation.element_id in circuit_excluded_text_ids
            ):
                continue
            circuit_match = _CIRCUIT_RE.search(observation.text)
            if not circuit_match:
                continue
            circuit_number = circuit_match.group("number").upper()
            panel_match = _PANEL_RE.search(observation.text)
            panel_tag = _normalize_tag(panel_match.group("tag")) if panel_match else None
            source_entity = (
                entity_by_page_tag.get((observation.page, panel_tag))
                if panel_tag
                else None
            )
            load_entities: list[ElectricalDevice] = []
            for (page, tag), entity in sorted(entity_by_page_tag.items()):
                if page != observation.page or not isinstance(entity, ElectricalDevice):
                    continue
                if re.search(
                    rf"(?<![A-Z0-9_.-]){re.escape(tag)}(?![A-Z0-9_.-])",
                    observation.text,
                    re.IGNORECASE,
                ):
                    load_entities.append(entity)

            evidence = {
                "page": observation.page,
                "source_element_id": observation.element_id,
                "source_text": observation.text,
                "method": "pdf-circuit-text-link",
                "circuit_number": circuit_number,
                "panel_tag": panel_tag,
                "load_ids": [entity.id for entity in load_entities],
            }
            if not isinstance(source_entity, ElectricalEquipment) or not load_entities:
                evidence["status"] = "unresolved"
                evidence["missing"] = [
                    label
                    for label, missing in (
                        ("source_panel", not isinstance(source_entity, ElectricalEquipment)),
                        ("load", not load_entities),
                    )
                    if missing
                ]
                unresolved_circuits.append(evidence)
                continue

            if (observation.element_id in rejected_branch_annotation_ids
                    or any(entity.id in rejected_branch_load_ids for entity in load_entities)):
                unresolved_circuits.append({**evidence, "status": "unresolved",
                    "reason_code": "branch_geometry_rejected"})
                continue
            if any(entity.id in unresolved_branch_load_ids for entity in load_entities):
                unresolved_circuits.append({
                    **evidence, "status": "unresolved",
                    "reason_code": "unresolved_branch_circuit",
                })
                continue

            voltage_v, _ = _extract_voltage((observation.text,))
            poles_match = _POLES_RE.search(observation.text)
            phase_match = _PHASE_RE.search(observation.text)
            poles = int(poles_match.group("poles")) if poles_match else None
            phase = f"{phase_match.group('phase')}ph" if phase_match else None
            circuit_confidence = 0.92
            source_provenance = _provenance(
                document,
                element_id=observation.element_id,
                page=observation.page,
                method="pdf-circuit-text-link",
                confidence=circuit_confidence,
                attributes={"source_text": observation.text},
            )
            source_port = port_for(source_entity, "source", source_provenance)
            load_ports = tuple(
                port_for(entity, "sink", source_provenance)
                for entity in sorted(load_entities, key=lambda item: item.id)
            )
            circuit_id = stable_id(
                "circuit",
                f"pdf-electrical:{document.source_id}:{source_entity.id}:{circuit_number}",
            )
            bucket = evidence_bucket(
                circuit_id=circuit_id,
                name=f"{panel_tag} {circuit_number}",
                source_port_id=source_port.id,
                circuit_number=circuit_number,
            )
            bucket["load_port_ids"].update(port.id for port in load_ports)
            record_port_provenance(
                bucket,
                (source_port.id, *(port.id for port in load_ports)),
                (source_provenance,),
            )
            if voltage_v is not None:
                bucket["voltage_v"].add(voltage_v)
            if poles is not None:
                bucket["poles"].add(poles)
            if phase is not None:
                bucket["phase"].add(phase)
            bucket["confidence"].add(circuit_confidence)
            bucket["evidence_methods"].add("pdf-circuit-text-link")
            bucket["provenance"].append(source_provenance)
            evidence.update(
                {
                    "voltage_v": voltage_v,
                    "poles": poles,
                    "phase": phase,
                    "status": "resolved",
                }
            )
            bucket["evidence"].append(evidence)

        topology_vectors = [
            vector
            for vector in vectors
            if not vector.closed
            and not _vector_contains_bezier(vector)
            and vector.element_id not in vector_symbol_ids
            and vector.element_id not in glyph_vector_ids
            and sum(
                _distance_pt(first[0], first[1], second[0], second[1])
                for first, second in _vector_segments(vector)
            )
            >= 12.0
        ]
        parent = list(range(len(topology_vectors)))

        def find(index: int) -> int:
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        def union(first_index: int, second_index: int) -> None:
            first_root = find(first_index)
            second_root = find(second_index)
            if first_root != second_root:
                if first_root < second_root:
                    parent[second_root] = first_root
                else:
                    parent[first_root] = second_root

        for first_index, second_index in _topology_candidate_pairs(
            topology_vectors, self.topology_snap_radius_pt
        ):
            if _paths_touch(
                topology_vectors[first_index],
                topology_vectors[second_index],
                tolerance_pt=self.topology_snap_radius_pt,
            ):
                union(first_index, second_index)

        topology_components: dict[int, list[PdfVectorPathObservation]] = {}
        for index, vector in enumerate(topology_vectors):
            topology_components.setdefault(find(index), []).append(vector)

        all_entities: tuple[ElectricalEquipment | ElectricalDevice, ...] = tuple(
            sorted((*equipment, *devices), key=lambda item: item.id)
        )
        supported_sources = {"panelboard", "switchboard"}

        for component in sorted(
            topology_components.values(),
            key=lambda items: (
                items[0].page,
                tuple(sorted(item.element_id for item in items)),
            ),
        ):
            page = component[0].page
            element_ids = sorted(item.element_id for item in component)
            if rejected_branch_vector_ids.intersection(element_ids):
                unresolved_topology.append({"page": page, "source_element_ids": element_ids,
                    "attached_entity_ids": [], "status": "unresolved",
                    "reason": "branch_geometry_rejected"})
                continue
            if unresolved_branch_vector_ids.intersection(element_ids):
                unresolved_topology.append({
                    "page": page, "source_element_ids": element_ids,
                    "attached_entity_ids": [], "status": "unresolved",
                    "reason": "unresolved_branch_circuit",
                })
                continue
            wall_conflict = _wall_chain_conflict(
                component,
                wall_chains_by_page.get(page, ()),
                own_symbol_outlines=component_own_symbol_outlines(component),
                tolerance_pt=self.topology_snap_radius_pt,
            )
            if wall_conflict is not None:
                # The branch run walks into positively classified
                # architectural wall evidence. Connectivity alone cannot
                # separate that from wiring (#76), so the run stays
                # unresolved and no circuit, ports or load membership is
                # created from it.
                unresolved_topology.append(
                    {
                        "page": page,
                        "source_element_ids": element_ids,
                        "attached_entity_ids": [],
                        "status": "unresolved",
                        "reason": "enters_classified_wall_chain",
                        "wall_chain_id": wall_conflict.chain_id,
                        "wall_chain_open": wall_conflict.open,
                        "wall_evidence_element_ids": sorted(
                            {
                                element_id
                                for segment in wall_conflict.segments
                                for element_id in segment.source_element_ids
                            }
                        ),
                        "wall_evidence_source_sha256": evidence_map[page].content_sha256,
                    }
                )
                continue
            attached: dict[str, ElectricalEquipment | ElectricalDevice] = {}
            ambiguous_endpoints: list[dict[str, Any]] = []

            for vector in component:
                for endpoint in (vector.points_pt[0], vector.points_pt[-1]):
                    nearby: list[
                        tuple[float, ElectricalEquipment | ElectricalDevice]
                    ] = []
                    for entity in all_entities:
                        source_page, x_pt, y_pt = entity_source_positions[entity.id]
                        if source_page != page:
                            continue
                        distance = _distance_pt(
                            endpoint[0],
                            endpoint[1],
                            x_pt,
                            y_pt,
                        )
                        if distance <= self.topology_endpoint_radius_pt:
                            nearby.append((distance, entity))
                    nearby.sort(key=lambda item: (item[0], item[1].id))
                    if len(nearby) > 1:
                        ambiguous_endpoints.append(
                            {
                                "point_pt": {"x": endpoint[0], "y": endpoint[1]},
                                "candidate_entity_ids": [
                                    entity.id for _, entity in nearby
                                ],
                            }
                        )
                    elif nearby:
                        attached[nearby[0][1].id] = nearby[0][1]

            if not attached:
                continue
            if rejected_branch_load_ids.intersection(attached):
                unresolved_topology.append({"page": page, "source_element_ids": element_ids,
                    "attached_entity_ids": sorted(attached), "status": "unresolved",
                    "reason": "branch_geometry_rejected"})
                continue
            if unresolved_branch_load_ids.intersection(attached):
                unresolved_topology.append({
                    "page": page, "source_element_ids": element_ids,
                    "attached_entity_ids": sorted(attached), "status": "unresolved",
                    "reason": "unresolved_branch_circuit",
                })
                continue

            topology_row: dict[str, Any] = {
                "page": page,
                "source_element_ids": element_ids,
                "attached_entity_ids": sorted(attached),
            }
            if ambiguous_endpoints:
                topology_row.update(
                    {
                        "status": "unresolved",
                        "reason": "ambiguous_endpoint_attachment",
                        "ambiguous_endpoints": ambiguous_endpoints,
                    }
                )
                unresolved_topology.append(topology_row)
                continue

            if len(attached) < 2:
                topology_row.update(
                    {
                        "status": "unresolved",
                        "reason": "incomplete_topology",
                    }
                )
                unresolved_topology.append(topology_row)
                continue

            attached_equipment = [
                entity
                for entity in attached.values()
                if isinstance(entity, ElectricalEquipment)
            ]
            source_entities = [
                entity
                for entity in attached_equipment
                if entity.equipment_type in supported_sources
            ]
            load_entities = [
                entity
                for entity in attached.values()
                if isinstance(entity, ElectricalDevice)
            ]
            if (
                len(source_entities) != 1
                or len(attached_equipment) != 1
                or not load_entities
            ):
                topology_row.update(
                    {
                        "status": "unresolved",
                        "reason": "source_or_load_ambiguous",
                        "source_candidate_ids": sorted(
                            entity.id for entity in source_entities
                        ),
                        "equipment_ids": sorted(
                            entity.id for entity in attached_equipment
                        ),
                        "load_candidate_ids": sorted(
                            entity.id for entity in load_entities
                        ),
                    }
                )
                unresolved_topology.append(topology_row)
                continue

            source_entity = source_entities[0]
            nearby_callouts = [
                observation
                for observation in texts
                if observation.page == page
                and _CIRCUIT_RE.search(observation.text)
                and _point_within_component_distance_pt(
                    (observation.x_pt, observation.y_pt),
                    component,
                    self.topology_annotation_radius_pt,
                )
            ]
            nearby_callouts.sort(key=lambda item: item.element_id)
            circuit_numbers = {
                match.group("number").upper()
                for observation in nearby_callouts
                if (match := _CIRCUIT_RE.search(observation.text))
            }
            if len(circuit_numbers) > 1:
                topology_row.update(
                    {
                        "status": "unresolved",
                        "reason": "conflicting_circuit_callouts",
                        "circuit_numbers": sorted(circuit_numbers),
                    }
                )
                mark_topology_text_conflict(topology_row, nearby_callouts)
                unresolved_topology.append(topology_row)
                continue

            panel_tags = {
                _normalize_tag(match.group("tag"))
                for observation in nearby_callouts
                if (match := _PANEL_RE.search(observation.text))
            }
            if panel_tags and (
                source_entity.name is None
                or any(tag != source_entity.name for tag in panel_tags)
            ):
                topology_row.update(
                    {
                        "status": "unresolved",
                        "reason": "panel_callout_conflict",
                        "panel_tags": sorted(panel_tags),
                        "source_entity_id": source_entity.id,
                    }
                )
                mark_topology_text_conflict(topology_row, nearby_callouts)
                unresolved_topology.append(topology_row)
                continue

            attached_load_ids = {entity.id for entity in load_entities}
            contradictory_load_ids: set[str] = set()
            for observation in nearby_callouts:
                for (tag_page, tag), entity in entity_by_page_tag.items():
                    if (
                        tag_page == page
                        and isinstance(entity, ElectricalDevice)
                        and re.search(
                            rf"(?<![A-Z0-9_.-]){re.escape(tag)}(?![A-Z0-9_.-])",
                            observation.text,
                            re.IGNORECASE,
                        )
                        and entity.id not in attached_load_ids
                    ):
                        contradictory_load_ids.add(entity.id)
            if contradictory_load_ids:
                topology_row.update(
                    {
                        "status": "unresolved",
                        "reason": "load_callout_conflict",
                        "contradictory_load_ids": sorted(contradictory_load_ids),
                    }
                )
                mark_topology_text_conflict(topology_row, nearby_callouts)
                unresolved_topology.append(topology_row)
                continue

            circuit_number = (
                next(iter(circuit_numbers))
                if circuit_numbers
                else None
            )
            topology_confidence = 0.88
            topology_provenance = [
                _provenance(
                    document,
                    element_id=vector.element_id,
                    page=vector.page,
                    method="pdf-vector-topology-link",
                    confidence=topology_confidence,
                    source_kind=vector.source_kind,
                    attributes={
                        "points_pt": [list(point) for point in vector.points_pt],
                        **_provenance_vector_metadata(vector.metadata),
                    },
                )
                for vector in component
            ]
            source_port: Port | None = None
            load_ports: dict[str, Port] = {}
            for provenance in topology_provenance:
                source_port = port_for(source_entity, "source", provenance)
                for entity in sorted(load_entities, key=lambda item: item.id):
                    load_ports[entity.id] = port_for(entity, "sink", provenance)
            if source_port is None:
                raise ElectricalPdfError("resolved topology did not produce source provenance")

            if circuit_number is not None:
                circuit_identity = circuit_number
                circuit_name = f"{source_entity.name or source_entity.id} {circuit_number}"
            else:
                semantic_load_key = ",".join(sorted(attached_load_ids))
                circuit_identity = f"topology:{semantic_load_key}"
                circuit_name = f"{source_entity.name or source_entity.id} topology"

            circuit_id = stable_id(
                "circuit",
                f"pdf-electrical:{document.source_id}:{source_entity.id}:{circuit_identity}",
            )
            bucket = evidence_bucket(
                circuit_id=circuit_id,
                name=circuit_name,
                source_port_id=source_port.id,
                circuit_number=circuit_number,
            )
            bucket["load_port_ids"].update(
                port.id for port in load_ports.values()
            )
            bucket["confidence"].add(topology_confidence)
            bucket["evidence_methods"].add("pdf-vector-topology-link")
            bucket["provenance"].extend(topology_provenance)
            record_port_provenance(
                bucket,
                (source_port.id, *(port.id for port in load_ports.values())),
                topology_provenance,
            )

            voltage_values: set[float] = set()
            pole_values: set[int] = set()
            phase_values: set[str] = set()
            callout_provenance: list[Provenance] = []
            for observation in nearby_callouts:
                voltage_v, _ = _extract_voltage((observation.text,))
                poles_match = _POLES_RE.search(observation.text)
                phase_match = _PHASE_RE.search(observation.text)
                if voltage_v is not None:
                    voltage_values.add(voltage_v)
                    bucket["voltage_v"].add(voltage_v)
                if poles_match:
                    pole_value = int(poles_match.group("poles"))
                    pole_values.add(pole_value)
                    bucket["poles"].add(pole_value)
                if phase_match:
                    phase_value = f"{phase_match.group('phase')}ph"
                    phase_values.add(phase_value)
                    bucket["phase"].add(phase_value)
                callout_provenance.append(
                    _provenance(
                        document,
                        element_id=observation.element_id,
                        page=observation.page,
                        method="pdf-topology-circuit-callout",
                        confidence=0.86,
                        attributes={"source_text": observation.text},
                    )
                )
            bucket["provenance"].extend(callout_provenance)
            if callout_provenance:
                bucket["evidence_methods"].add("pdf-topology-circuit-callout")

            topology_evidence = {
                "page": page,
                "source_element_id": element_ids[0],
                "source_element_ids": element_ids,
                "source_text": " | ".join(
                    sorted(observation.text for observation in nearby_callouts)
                ),
                "method": "pdf-vector-topology-link",
                "circuit_number": circuit_number,
                "panel_tag": source_entity.name,
                "load_ids": sorted(attached_load_ids),
                "circuit_callout_ids": [
                    observation.element_id for observation in nearby_callouts
                ],
                "voltage_v_candidates": sorted(voltage_values),
                "poles_candidates": sorted(pole_values),
                "phase_candidates": sorted(phase_values),
                "status": "resolved",
            }
            bucket["evidence"].append(topology_evidence)
            topology_resolved_callout_ids.update(
                observation.element_id for observation in nearby_callouts
            )

        if topology_conflicted_callout_ids:
            callout_ids_by_circuit: dict[str, set[str]] = {}
            conflicted_circuit_ids: set[str] = set()
            for circuit_id, bucket in circuit_evidence.items():
                bucket_callout_ids: set[str] = set()
                for evidence in bucket["evidence"]:
                    if evidence.get("method") == "pdf-circuit-text-link":
                        source_element_id = evidence.get("source_element_id")
                        if source_element_id:
                            bucket_callout_ids.add(str(source_element_id))
                    bucket_callout_ids.update(
                        str(item)
                        for item in evidence.get("circuit_callout_ids", ())
                    )
                callout_ids_by_circuit[circuit_id] = bucket_callout_ids
                if bucket_callout_ids & topology_conflicted_callout_ids:
                    conflicted_circuit_ids.add(circuit_id)

            for topology_row in unresolved_topology:
                row_callout_ids = set(topology_row.get("circuit_callout_ids", ()))
                suppressed_circuit_ids = sorted(
                    circuit_id
                    for circuit_id in conflicted_circuit_ids
                    if callout_ids_by_circuit[circuit_id] & row_callout_ids
                )
                if suppressed_circuit_ids:
                    topology_row["suppressed_circuit_ids"] = suppressed_circuit_ids

            for circuit_id in conflicted_circuit_ids:
                circuit_evidence.pop(circuit_id, None)

        effectively_resolved_callout_ids = (
            topology_resolved_callout_ids - topology_conflicted_callout_ids
        )
        if effectively_resolved_callout_ids:
            unresolved_circuits = [
                item
                for item in unresolved_circuits
                if item["source_element_id"] not in effectively_resolved_callout_ids
            ]

        if self.schedule_reviews:
            ports_by_id = {port.id: port for port in ports_by_owner_role.values()}
            equipment_by_id = {entity.id: entity for entity in equipment}
            for circuit_id, bucket in tuple(circuit_evidence.items()):
                source_owner = equipment_by_id.get(ports_by_id[bucket["source_port_id"]].owner_id)
                panel = source_owner.name if source_owner else None
                if panel not in reviewed_membership:
                    continue
                number_text = bucket["circuit_number"] or ""
                number = int(number_text) if number_text.isdecimal() else None
                if number not in reviewed_membership[panel] or panel in schedule_failures:
                    # Legacy text-link and vector-topology paths also obey
                    # supplied reviews. Remove their ports during the rebuild.
                    for evidence in bucket["evidence"]:
                        unresolved_circuits.append({
                            **evidence, "status": "unresolved",
                            "reason_code": schedule_failures.get(panel, "schedule_row_not_confirmed"),
                            "reason": "circuit is not supported by the supplied schedule review",
                        })
                    circuit_evidence.pop(circuit_id)
                    continue
                for record in schedule_review_evidence[(panel, number)]:
                    review = record["review"]
                    human_record = Provenance(
                        source_kind="human-schedule-review",
                        source_id=f"{document.source_id}:review:{review['review_id']}",
                        source_element_id=record["source_row"]["number_element_id"],
                        page=review["page"],
                        method="pdf-panel-schedule-human-confirmation",
                        confidence=1.0,
                        derivation=DERIVATION_USER,
                        attributes=record,
                    )
                    bucket["provenance"].append(human_record)
                    bucket["evidence_methods"].add(human_record.method)
                    record_port_provenance(bucket,
                        (bucket["source_port_id"], *sorted(bucket["load_port_ids"])), (human_record,))

        surviving_port_provenance: dict[str, list[Provenance]] = {}
        for bucket in circuit_evidence.values():
            for port_id, provenances in bucket["port_provenance"].items():
                surviving_port_provenance.setdefault(port_id, []).extend(provenances)

        rebuilt_ports: dict[tuple[str, str], Port] = {}
        for key, port in ports_by_owner_role.items():
            provenances = surviving_port_provenance.get(port.id)
            if not provenances:
                continue
            merged_provenance = _merge_provenance(provenances)
            lane_attributes = dict(port.attributes["pdf_electrical"])
            lane_attributes["evidence_methods"] = sorted(
                {
                    item.method
                    for item in merged_provenance
                    if item.method is not None
                }
            )
            rebuilt_ports[key] = replace(
                port,
                confidence=max(item.confidence for item in merged_provenance),
                provenance=merged_provenance,
                attributes={"pdf_electrical": lane_attributes},
            )
        ports_by_owner_role = rebuilt_ports

        circuit_review_candidates: list[dict[str, Any]] = []
        if self.circuit_policy == "defer_all":
            # Preserve only source-bound association candidates. This is
            # deliberately not a second circuit graph: port/circuit IDs,
            # canonical membership fields and graph-shaped records are not
            # copied into model attributes.
            ports_by_id = {
                port.id: port for port in ports_by_owner_role.values()
            }
            entities_by_id = {
                entity.id: entity for entity in (*equipment, *devices)
            }
            for bucket in circuit_evidence.values():
                source_port = ports_by_id.get(bucket["source_port_id"])
                if source_port is None:
                    raise ElectricalPdfError(
                        "deferred circuit evidence refers to a missing source port"
                    )
                candidate_members: set[str] = set()
                for port_id in bucket["load_port_ids"]:
                    port = ports_by_id.get(port_id)
                    if port is None:
                        raise ElectricalPdfError(
                            "deferred circuit evidence refers to a missing member port"
                        )
                    candidate_members.add(port.owner_id)

                evidence_rows: list[dict[str, Any]] = []
                for row in bucket["evidence"]:
                    source_ids = {
                        str(item)
                        for item in row.get("source_element_ids", ())
                        if item
                    }
                    if row.get("source_element_id"):
                        source_ids.add(str(row["source_element_id"]))
                    source_ids.update(
                        str(item)
                        for item in row.get("branch_vector_element_ids", ())
                        if item
                    )
                    source_ids.update(
                        str(item)
                        for item in row.get("circuit_callout_ids", ())
                        if item
                    )
                    evidence_row: dict[str, Any] = {
                        "page": int(row["page"]),
                        "source_element_ids": sorted(source_ids),
                    }
                    if row.get("method"):
                        evidence_row["method"] = str(row["method"])
                    if row.get("panel_tag"):
                        evidence_row["candidate_panel_tag"] = str(row["panel_tag"])
                    if row.get("circuit_number") is not None:
                        evidence_row["candidate_circuit_number"] = str(
                            row["circuit_number"]
                        )
                    evidence_rows.append(evidence_row)
                evidence_rows.sort(
                    key=lambda row: (
                        row["page"],
                        tuple(row["source_element_ids"]),
                        row.get("method", ""),
                    )
                )

                provenance_rows: list[dict[str, Any]] = []
                for item in bucket["provenance"]:
                    source_ids = {
                        str(item.source_element_id)
                    } if item.source_element_id else set()
                    # Homerun evidence binds the annotation to the contributing
                    # PDF line observations. Keep those identifiers only; do
                    # not copy arbitrary attributes or source text into this
                    # sanitized diagnostic.
                    branch_ids = item.attributes.get("branch_vector_element_ids", ())
                    if isinstance(branch_ids, (list, tuple)):
                        source_ids.update(str(value) for value in branch_ids if value)
                    provenance_row = {
                        "source_kind": item.source_kind,
                        "source_id": item.source_id,
                        "source_element_ids": sorted(source_ids),
                    }
                    if item.page is not None:
                        provenance_row["page"] = item.page
                    if item.method is not None:
                        provenance_row["method"] = item.method
                    provenance_rows.append(provenance_row)
                provenance_rows = [
                    row
                    for _, row in sorted(
                        {
                            (
                                row.get("page", 0),
                                row["source_kind"],
                                row["source_id"],
                                row.get("method", ""),
                                tuple(row["source_element_ids"]),
                            ): row
                            for row in provenance_rows
                        }.items()
                    )
                ]
                candidate: dict[str, Any] = {
                    "status": "candidate-association-not-materialized",
                    "association_status": "candidate_only",
                    "reason_code": "circuit_graph_deferred_by_policy",
                    "source_id": document.source_id,
                    "candidate_source_entity_id": source_port.owner_id,
                    "candidate_member_entity_ids": sorted(candidate_members),
                    "source_evidence": evidence_rows,
                    "source_provenance": provenance_rows,
                    "canonical_membership_emitted": False,
                }
                if bucket["circuit_number"] is not None:
                    candidate["candidate_circuit_number"] = str(
                        bucket["circuit_number"]
                    )
                source_entity = entities_by_id.get(source_port.owner_id)
                if source_entity is not None and source_entity.name:
                    candidate["candidate_panel_tag"] = source_entity.name
                circuit_review_candidates.append(candidate)
            circuit_review_candidates.sort(
                key=lambda row: (
                    row["source_id"],
                    row["candidate_source_entity_id"],
                    row.get("candidate_circuit_number", ""),
                    tuple(row["candidate_member_entity_ids"]),
                    tuple(
                        (
                            item["page"],
                            tuple(item["source_element_ids"]),
                            item.get("method", ""),
                        )
                        for item in row["source_evidence"]
                    ),
                )
            )

        circuits: list[Circuit] = []
        for circuit_id, bucket in sorted(circuit_evidence.items()):
            conflicts: dict[str, list[Any]] = {}

            def one_or_none(field: str) -> Any:
                values = sorted(bucket[field])
                if len(values) == 1:
                    return values[0]
                if len(values) > 1:
                    conflicts[field] = values
                return None

            evidence_rows = sorted(
                bucket["evidence"],
                key=lambda item: (
                    int(item["page"]),
                    str(item["source_element_id"]),
                    str(item["source_text"]),
                ),
            )
            voltage_v = one_or_none("voltage_v")
            poles = one_or_none("poles")
            phase = one_or_none("phase")
            lane_attributes: dict[str, Any] = {
                "inference_basis": (
                    "source-supported electrical callout and/or unambiguous vector "
                    "topology evidence; the importer emits semantic endpoints and "
                    "circuit intent but never route geometry"
                ),
                "evidence_methods": sorted(bucket["evidence_methods"]),
                "spatial_attachment_pending": not has_explicit_registration,
                "evidence": evidence_rows,
                "source_texts": sorted(
                    {
                        str(item["source_text"])
                        for item in evidence_rows
                        if item.get("source_text")
                    }
                ),
            }
            if conflicts:
                lane_attributes["conflicting_electrical_evidence"] = conflicts
            circuit_provenance = _merge_provenance(bucket["provenance"])
            if architecture_document is not None:
                scoped = []
                for record in circuit_provenance:
                    # An observed printed number does not observe synthesized
                    # ports or the geometrically associated membership set.
                    if record.method != "pdf-vector-topology-link":
                        facts = ["circuit_number"] if bucket["circuit_number"] is not None else []
                        text = str(record.attributes.get("source_text", ""))
                        observed_voltage, _ = _extract_voltage((text,))
                        observed_poles = _POLES_RE.search(text)
                        observed_phase = _PHASE_RE.search(text)
                        if voltage_v is not None and observed_voltage == voltage_v:
                            facts.append("voltage_v")
                        if poles is not None and observed_poles and int(observed_poles.group("poles")) == poles:
                            facts.append("poles")
                        if phase is not None and observed_phase and f"{observed_phase.group('phase')}ph" == phase:
                            facts.append("phase")
                        if facts:
                            scoped.append(replace(record, scope_paths=tuple(facts)))
                    scoped.append(replace(record, derivation=DERIVATION_INFERRED,
                        scope_paths=("source_port_id", "load_port_ids")))
                # All admission paths consume the same actual ownership map.
                # Do not rely on homerun-only attributes to retain that evidence.
                owners = {port.id: port.owner_id for port in ports_by_owner_role.values()}
                support_vectors = {key for port_id in bucket["load_port_ids"]
                    for key in owned_branch_vectors_by_load.get(owners[port_id], ())}
                source_vectors = {v.element_id: v for v in vectors}
                for key in sorted(support_vectors):
                    claim = branch_claims[key]
                    vector = source_vectors[key]
                    scoped.append(replace(_provenance(document, element_id=key,
                        page=vector.page, source_kind=vector.source_kind,
                        method="pdf-source-legend-branch-membership",
                        derivation=DERIVATION_INFERRED,
                        confidence=min(claim.confidence, *(r.confidence for r in circuit_provenance)),
                        attributes={"support_element_ids": list(claim.support_ids),
                            "producer": "pdf_electrical.source_branch_evidence", "version": "1"}),
                        scope_paths=("load_port_ids",)))
                circuit_provenance = _merge_provenance(scoped)
            circuits.append(
                Circuit(
                    id=circuit_id,
                    name=bucket["name"],
                    source_port_id=bucket["source_port_id"],
                    load_port_ids=tuple(sorted(bucket["load_port_ids"])),
                    circuit_number=bucket["circuit_number"],
                    voltage_v=voltage_v,
                    poles=poles,
                    phase=phase,
                    confidence=(min(item.confidence for item in circuit_provenance)
                                if architecture_document is not None else
                                max(bucket["confidence"], default=0.0)),
                    provenance=circuit_provenance,
                    attributes={"pdf_electrical": lane_attributes},
                )
            )

        if architecture_document is not None:
            for key, port in tuple(ports_by_owner_role.items()):
                supporting = [replace(record, derivation=DERIVATION_INFERRED, scope_paths=None)
                    for circuit in circuits
                    if port.id in (circuit.source_port_id, *circuit.load_port_ids)
                    for record in circuit.provenance
                    if record.derivation == DERIVATION_INFERRED]
                if supporting:
                    merged = _merge_provenance((*port.provenance, *supporting))
                    ports_by_owner_role[key] = replace(port, provenance=merged,
                        confidence=min(record.confidence for record in merged))

        global_notes = [
            {
                "page": observation.page,
                "source_element_id": observation.element_id,
                "text": observation.text,
                "position_pt": {"x": observation.x_pt, "y": observation.y_pt},
            }
            for observation in texts
            if _looks_like_note(observation.text)
            and observation.element_id not in attached_note_ids
        ]

        if selected_pages is not None:
            # Keep full-source recognition diagnostics and reference evidence,
            # but make clear that an unresolved mark on an excluded page is
            # context, not a failed placement from the selected-page run.
            _label_excluded_source_context(unresolved_observations, excluded_reasons)
            _label_excluded_source_context(unresolved_circuits, excluded_reasons)
            _label_excluded_source_context(unresolved_topology, excluded_reasons)
            _label_excluded_source_context(global_notes, excluded_reasons)

        model_provenance: list[Provenance] = [
            Provenance(
                source_kind="pdf-electrical",
                source_id=document.source_id,
                derivation=DERIVATION_OBSERVED,
                method="pypdf-text-xobject-annotation-vector extraction",
                confidence=1.0,
                attributes={"page_count": document.page_count},
            )
        ]
        for page in sorted(document.page_provenance):
            model_provenance.append(
                Provenance(
                    source_kind="pdf-electrical",
                    source_id=document.source_id,
                    derivation=DERIVATION_OBSERVED,
                    page=page,
                    method="pypdf-page-display-normalization",
                    confidence=1.0,
                    attributes=dict(document.page_provenance[page]),
                )
            )
        # Symbols inside a legend frame or table are legend samples; say how
        # many were kept out of the field so the skip stays visible in
        # provenance, for framed regions and symbol-table regions alike.
        for region_record in legend_recognition.get("regions", ()):
            skipped = inframe_symbols_skipped.get(int(region_record["page"]), 0)
            if "legend_frame" in region_record:
                region_record["legend_frame"]["inframe_symbols_skipped"] = skipped
            elif skipped:
                region_record["inframe_symbols_skipped"] = skipped
        for note in legend_recognition.get("frame_rederivations", ()):
            model_provenance.append(
                Provenance(
                    source_kind="pdf-electrical",
                    source_id=document.source_id,
                    derivation=DERIVATION_OBSERVED,
                    source_element_id=str(note["source_element_id"]),
                    page=int(note["page"]),
                    method="pdf-page-frame-media-box-rederivation",
                    confidence=1.0,
                    attributes={
                        key: value
                        for key, value in note.items()
                        if key not in {"page", "source_element_id"}
                    },
                )
            )
        if has_explicit_registration:
            for page in selected_page_numbers:
                registered: list[tuple[PdfPageTransform, tuple[float, float, float, float] | None]] = (
                    [(region.transform, region.source_bbox_pt) for region in region_transforms[page]]
                    if page in region_transforms
                    else [(transforms[page], None)]
                )
                for transform, bbox_pt in registered:
                    registration = transform.registration
                    if registration is None:
                        continue
                    # The page's positions are observed; the transform that places
                    # them in the building frame is a proposal from matched evidence.
                    model_provenance.append(
                        Provenance(
                            source_kind="pdf-electrical",
                            source_id=document.source_id,
                            page=page,
                            method=str(registration.get("method", "sheet registration")),
                            confidence=float(registration.get("confidence", 0.5)),
                            derivation=DERIVATION_INFERRED,
                            attributes={
                                "registration_status": "registered-from-matched-evidence",
                                **(
                                    {"drawing_region_bbox_pt": list(bbox_pt)}
                                    if bbox_pt is not None else {}
                                ),
                                "page_transform": transform.to_attributes(),
                            },
                        )
                    )
        if not has_explicit_registration and document.page_count > 1:
            for page in selected_page_numbers:
                model_provenance.append(
                    Provenance(
                        source_kind="pdf-electrical",
                        source_id=document.source_id,
                        page=page,
                        method="deterministic per-page best-effort unregistered placement",
                        confidence=0.25,
                        # We chose this placement because the document states
                        # no registration. It is our proposal, not something
                        # the sheet shows.
                        derivation=DERIVATION_INFERRED,
                        attributes={
                            "registration_status": "unregistered-best-effort",
                            "page_transform": transforms[page].to_attributes(),
                            "cross_page_registration_asserted": False,
                        },
                    )
                )

        registration_mode = (
            (
                "explicit-page-and-drawing-transforms"
                if region_transforms
                else "explicit-page-transforms"
            )
            if has_explicit_registration
            else (
                "drawing-region-transforms-unresolved"
                if region_assignment is not None
                else (
                    "deterministic-separated-page-local-best-effort"
                    if document.page_count > 1
                    else "single-page-local"
                )
            )
        )

        return BuildingModel(
            model_id=stable_id("model", f"pdf-electrical:{document.source_id}"),
            name=f"Electrical PDF recognition: {document.source_id}",
            coordinate_system=CoordinateSystem(frame_id=frame_id),
            electrical_equipment=tuple(sorted(equipment, key=lambda item: item.id)),
            electrical_devices=tuple(sorted(devices, key=lambda item: item.id)),
            ports=(
                ()
                if self.circuit_policy == "defer_all"
                else tuple(sorted(ports_by_owner_role.values(), key=lambda item: item.id))
            ),
            circuits=() if self.circuit_policy == "defer_all" else tuple(circuits),
            provenance=tuple(model_provenance),
            attributes={
                "pdf_electrical": {
                    "lane": "pdf_electrical",
                    **(
                        {
                            "circuit_materialization": {
                                "policy": "defer_all",
                                "status": "deferred_by_caller_policy",
                                "reason_code": "circuit_graph_deferred_by_policy",
                                "note": (
                                    "All circuit graph materialization is deferred, including "
                                    "associations supported by supplied schedule reviews. "
                                    "Candidate associations below are diagnostics, not canonical "
                                    "graph edges or membership assertions."
                                ),
                                "canonical_circuits_emitted": 0,
                                "canonical_ports_emitted": 0,
                                "canonical_conductors_emitted": 0,
                                "schedule_reviews_supplied": bool(self.schedule_reviews),
                                "schedule_review_effect": (
                                    "source validation facts are retained; no circuit graph is emitted"
                                ),
                                "source_observation_fingerprint": schedule_source_fingerprint(
                                    document
                                ),
                                "source_observation_fingerprint_basis": (
                                    "schedule_source_fingerprint: SHA-256 of normalized extracted "
                                    "observations and page display provenance; not raw PDF bytes"
                                ),
                                "candidate_association_count": len(circuit_review_candidates),
                            },
                            "circuit_review_candidates": circuit_review_candidates,
                        }
                        if self.circuit_policy == "defer_all"
                        else {}
                    ),
                    "page_count": document.page_count,
                    "source_length_unit": "pt",
                    "canonicalized_length_unit": "m",
                    "spatial_status": spatial_status,
                    "registration_pending": not has_explicit_registration,
                    # Whether the caller supplied transforms, even when the
                    # per-drawing assignment later fell back to best effort.
                    "page_transforms_supplied": page_transforms is not None,
                    **(
                        {
                            "page_selection": {
                                "basis": "caller-supplied original-page scope; not independently verified",
                                "selected_original_pages": list(selected_page_numbers),
                                "transform_scope_original_pages": sorted(
                                    set(transforms) | set(region_transforms)
                                ),
                                "reference_context_original_pages": sorted(excluded_reasons),
                                "reference_context_policy": (
                                    "full source remains available for explicit legend and schedule "
                                    "interpretation; excluded-page candidates are not canonicalized"
                                ),
                                "excluded_original_pages": [
                                    {"page": page, "reason": excluded_reasons[page]}
                                    for page in sorted(excluded_reasons)
                                ],
                            }
                        }
                        if selected_pages is not None
                        else {}
                    ),
                    "registration_mode": registration_mode,
                    "registered_frame_id": frame_id,
                    **(
                        {"drawing_region_assignment": region_assignment}
                        if region_assignment is not None
                        else {}
                    ),
                    **(
                        {
                            "drawing_region_transforms": {
                                str(page): [
                                    region.to_attributes()
                                    for region in region_transforms[page]
                                ]
                                for page in sorted(region_transforms)
                            },
                        }
                        if region_transforms
                        else {}
                    ),
                    **(
                        {
                            "page_provenance": {
                                str(page): dict(document.page_provenance[page])
                                for page in sorted(document.page_provenance)
                            }
                        }
                        if document.page_provenance
                        else {}
                    ),
                    "legend_recognition": legend_recognition,
                    "lighting_recognition": lighting_recognition,
                    "panel_schedules": {
                        panel: {
                            "status": (
                                "validated" if panel in confirmed_schedules
                                else "structure_not_confirmed"
                            ),
                            "circuits": sorted(schedule_circuits[panel]),
                            **(
                                {"canonical_materialization_status": "deferred_by_policy"}
                                if self.circuit_policy == "defer_all"
                                else {}
                            ),
                            **(
                                {}
                                if panel in confirmed_schedules
                                else {"reason": "schedule found, structure not confirmed"}
                            ),
                            **({"human_reviews": schedule_review_diagnostics[panel],
                                **({"reason_code": schedule_failures[panel]} if panel in schedule_failures else {})}
                               if panel in schedule_review_diagnostics else {}),
                        }
                        for panel in sorted(schedule_circuits)
                    },
                    "best_effort_page_transforms": (
                        {
                            str(page): transforms[page].to_attributes()
                            for page in selected_page_numbers
                        }
                        if not has_explicit_registration and document.page_count > 1
                        else {}
                    ),
                    "unresolved_observations": sorted(
                        unresolved_observations,
                        key=lambda item: (
                            int(item["page"]),
                            str(item["source_element_id"]),
                        ),
                    ),
                    "unresolved_circuits": sorted(
                        unresolved_circuits,
                        key=lambda item: (
                            int(item["page"]),
                            str(item["source_element_id"]),
                        ),
                    ),
                    **({"branch_geometry_checks": branch_geometry_diagnostics}
                       if architecture_document is not None else {}),
                    **({"branch_ownership_checks": branch_ownership_diagnostics}
                       if architecture_document is not None else {}),
                    **({"branch_wall_evidence_by_page": [
                        {"page": page, "source_id": evidence.source_id,
                         "content_sha256": evidence.content_sha256,
                         "classifier": evidence.classifier,
                         "classifier_version": evidence.classifier_version,
                         "drawing_index": evidence.drawing_index,
                         "frame_pt": list(evidence.frame_pt),
                         "evidence_kind": evidence.evidence_kind,
                         "confidence": evidence.confidence,
                         "chain_count": len(evidence.chains),
                         "open_chain_count": sum(chain.open for chain in evidence.chains)}
                        for page, evidence in sorted(evidence_map.items())
                    ]} if wall_evidence_by_page is not None else {}),
                    **({"branch_wall_evidence_missing_pages": sorted(selected_page_set - evidence_map.keys())}
                       if architecture_document is not None else {}),
                    "branch_wall_evidence": (
                        {"status": "applied_by_page", "pages": sorted(evidence_map)}
                        if wall_evidence_by_page is not None else
                        {
                            "status": "applied",
                            "source_id": wall_evidence.source_id,
                            "content_sha256": wall_evidence.content_sha256,
                            "classifier": wall_evidence.classifier,
                            "classifier_version": wall_evidence.classifier_version,
                            "page": wall_evidence.page_number,
                            "evidence_kind": wall_evidence.evidence_kind,
                            "confidence": wall_evidence.confidence,
                            "chain_count": len(wall_evidence.chains),
                            "open_chain_count": sum(
                                1 for chain in wall_evidence.chains if chain.open
                            ),
                            "rejected_runs": sum(
                                1
                                for item in unresolved_circuits
                                if item.get("reason_code")
                                == "enters_classified_wall_chain"
                            ) + sum(
                                1
                                for item in unresolved_topology
                                if item.get("reason")
                                == "enters_classified_wall_chain"
                            ),
                        }
                        if wall_evidence is not None
                        else {
                            "status": "absent",
                            "note": (
                                "no source wall classification was supplied; branch "
                                "runs are guarded by closed-outline and loop topology "
                                "only, and open architectural chains stay "
                                "indistinguishable from wiring (#76)"
                            ),
                        }
                    ),
                    "unresolved_topology": sorted(
                        unresolved_topology,
                        key=lambda item: (
                            int(item["page"]),
                            tuple(item["source_element_ids"]),
                        ),
                    ),
                    "global_annotations": sorted(
                        global_notes,
                        key=lambda item: (
                            int(item["page"]),
                            str(item["source_element_id"]),
                        ),
                    ),
                }
            },
        )


def import_pdf(
    path: str | Path,
    *,
    source_id: str | None = None,
    page_transforms: Mapping[int, PageTransformInput] | None = None,
    selected_pages: Iterable[int] | None = None,
    excluded_page_reasons: Mapping[int, str] | None = None,
    instance_hints: Sequence[ElectricalInstanceHint] = (),
    schedule_reviews: Sequence[PanelScheduleReview | Mapping[str, Any]] = (),
    wall_evidence: SourceWallEvidence | None = None,
    architecture_document: Any | None = None,
    wall_evidence_by_page: Mapping[int, SourceWallEvidence] | None = None,
    circuit_policy: str = "legacy",
) -> BuildingModel:
    return ElectricalPdfImporter(
        instance_hints=instance_hints,
        schedule_reviews=schedule_reviews,
        circuit_policy=circuit_policy,
    ).import_pdf(
        path,
        source_id=source_id,
        page_transforms=page_transforms,
        selected_pages=selected_pages,
        excluded_page_reasons=excluded_page_reasons,
        wall_evidence=wall_evidence,
        architecture_document=architecture_document,
        wall_evidence_by_page=wall_evidence_by_page,
    )


def import_document(
    document: PdfElectricalDocument,
    *,
    page_transforms: Mapping[int, PageTransformInput] | None = None,
    selected_pages: Iterable[int] | None = None,
    excluded_page_reasons: Mapping[int, str] | None = None,
    instance_hints: Sequence[ElectricalInstanceHint] = (),
    schedule_reviews: Sequence[PanelScheduleReview | Mapping[str, Any]] = (),
    wall_evidence: SourceWallEvidence | None = None,
    architecture_document: Any | None = None,
    wall_evidence_by_page: Mapping[int, SourceWallEvidence] | None = None,
    circuit_policy: str = "legacy",
) -> BuildingModel:
    return ElectricalPdfImporter(
        instance_hints=instance_hints,
        schedule_reviews=schedule_reviews,
        circuit_policy=circuit_policy,
    ).import_document(
        document,
        page_transforms=page_transforms,
        selected_pages=selected_pages,
        excluded_page_reasons=excluded_page_reasons,
        wall_evidence=wall_evidence,
        architecture_document=architecture_document,
        wall_evidence_by_page=wall_evidence_by_page,
    )


__all__ = [
    "CROSS_DISCIPLINE_DEFAULT_TYPES",
    "CROSS_DISCIPLINE_MAX_CONFIDENCE",
    "DEFAULT_SYMBOL_RULES",
    "POINT_TO_M",
    "ConfirmedScheduleRow",
    "PanelScheduleReview",
    "schedule_source_fingerprint",
    "DrawingRegionTransform",
    "ElectricalPdfError",
    "ElectricalPdfImporter",
    "ElectricalInstanceHint",
    "ElectricalScopeTypes",
    "PdfElectricalDocument",
    "PdfPageTransform",
    "PdfSymbolObservation",
    "PdfTextObservation",
    "PdfVectorPathObservation",
    "SymbolRule",
    "electrical_scope_types",
    "extract_pdf",
    "import_document",
    "import_pdf",
    "printed_sheet_ids",
]
