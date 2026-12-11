import hashlib
import json
import math
from dataclasses import replace
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from oabm.model import BuildingModel, validate_model
from oabm.importers.pdf_architecture import ImportOptions, LevelOverride, RegistrationHint, ScaleOverride
from oabm.importers.pdf_architecture.extract import _group_words, _unique_lines, extract_pdf
from oabm.importers.pdf_architecture.importer import (
    _Transform2D,
    _dimension_marker_evidence_ids,
    _room_label_rejection_reason,
    _room_labels,
    classify_page,
    drawing_level_names,
    import_architectural_pdf,
    import_observations,
)
from oabm.importers.pdf_architecture.types import (
    PdfDocumentObservation,
    PdfLineObservation,
    PdfPageObservation,
    PdfRectObservation,
    PdfTextObservation,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "fixtures" / "pdf_architecture" / "v1"
CAD_GEOMETRY_FIXTURE = FIXTURE_DIR / "cad-export-geometry-only.pdf"
CAD_GEOMETRY_TEXT_FIXTURE = FIXTURE_DIR / "cad-export-geometry-plus-text.pdf"
REGISTRATION_FALLBACK_FIXTURE = FIXTURE_DIR / "cad-export-scale-no-registration.pdf"
DENSE_LABEL_FIXTURE = FIXTURE_DIR / "dense-room-labels.pdf"
ADJACENT_LABEL_PAIR_FIXTURE = FIXTURE_DIR / "adjacent-room-label-pairs.pdf"
WALL_PRIMITIVE_FAMILIES_FIXTURE = FIXTURE_DIR / "cad-wall-primitive-families.pdf"


def _text(element_id: str, text: str, x: float, y: float, width: float = 80, height: float = 10) -> PdfTextObservation:
    return PdfTextObservation(element_id=element_id, text=text, bbox_pt=(x, y, x + width, y + height))


def _plan_page(
    *,
    page_number: int = 1,
    room_name: str = "OFFICE",
    dx: float = 0.0,
    include_height: bool = True,
    scales: tuple[str, ...] = ("SCALE: 1:100",),
) -> PdfPageObservation:
    texts = [
        _text(f"p{page_number}:title", "A1.1 FLOOR PLAN", 10 + dx, 180),
        *(_text(f"p{page_number}:scale:{index}", value, 10 + dx, 165 - index * 12) for index, value in enumerate(scales)),
        _text(f"p{page_number}:level", "LEVEL: GROUND", 10 + dx, 140),
        _text(f"p{page_number}:elev", "ELEVATION: 0'-0\"", 10 + dx, 128),
        _text(f"p{page_number}:room", f"ROOM: {room_name}", 70 + dx, 70),
    ]
    if include_height:
        texts.append(_text(f"p{page_number}:height", "CEILING HEIGHT: 9'-0\"", 10 + dx, 116))
    return PdfPageObservation(
        page_number=page_number,
        width_pt=300,
        height_pt=220,
        texts=tuple(texts),
        rects=(
            PdfRectObservation(element_id=f"p{page_number}:outer", bbox_pt=(20 + dx, 20, 220 + dx, 120)),
            PdfRectObservation(element_id=f"p{page_number}:inner", bbox_pt=(24 + dx, 24, 216 + dx, 116)),
        ),
    )


def _document(*pages: PdfPageObservation, source_id: str = "fixture:observations", digest: str = "a" * 64) -> PdfDocumentObservation:
    return PdfDocumentObservation(source_id=source_id, content_sha256=digest, pages=tuple(pages))


def _line(
    element_id: str,
    start: tuple[float, float],
    end: tuple[float, float],
) -> PdfLineObservation:
    return PdfLineObservation(element_id=element_id, start_pt=start, end_pt=end)


def _ordinary_vector_fixture_page() -> PdfPageObservation:
    payload = json.loads(
        (FIXTURE_DIR / "ordinary-vector-room.json").read_text(encoding="utf-8")
    )
    return PdfPageObservation(
        page_number=payload["page_number"],
        width_pt=payload["width_pt"],
        height_pt=payload["height_pt"],
        texts=tuple(
            PdfTextObservation(
                element_id=item["element_id"],
                text=item["text"],
                bbox_pt=tuple(item["bbox_pt"]),
            )
            for item in payload["texts"]
        ),
        lines=tuple(
            PdfLineObservation(
                element_id=item["element_id"],
                start_pt=tuple(item["start_pt"]),
                end_pt=tuple(item["end_pt"]),
            )
            for item in payload["lines"]
        ),
    )


def _cad_derived_wall_face_page() -> PdfPageObservation:
    payload = json.loads(
        (FIXTURE_DIR / "cad-derived-wall-faces.json").read_text(encoding="utf-8")
    )
    return PdfPageObservation(
        page_number=payload["page_number"],
        width_pt=payload["width_pt"],
        height_pt=payload["height_pt"],
        texts=(
            _text("cad:title", "A44 FLOOR PLAN", 10, 190),
            _text("cad:scale", "SCALE: 1:100", 10, 176),
            _text("cad:level", "LEVEL: GROUND", 10, 162),
        ),
        lines=tuple(
            PdfLineObservation(
                element_id=item["element_id"],
                start_pt=tuple(item["start_pt"]),
                end_pt=tuple(item["end_pt"]),
            )
            for item in payload["lines"]
        ),
    )


def _loop_lines(
    prefix: str,
    bbox: tuple[float, float, float, float],
) -> tuple[PdfLineObservation, ...]:
    x0, y0, x1, y1 = bbox
    return (
        _line(f"{prefix}:south", (x0, y0), (x1, y0)),
        _line(f"{prefix}:east", (x1, y0), (x1, y1)),
        _line(f"{prefix}:north", (x0, y1), (x1, y1)),
        _line(f"{prefix}:west", (x0, y0), (x0, y1)),
    )


def _ambiguity_codes(model: BuildingModel) -> set[str]:
    return {item["code"] for item in model.attributes["pdf_architecture"]["ambiguities"]}


def _write_source_pdf_with_page_frame(
    path: Path, *, room: bool, drawing_title: str | None = None,
    frame_as_lines: bool = False,
) -> None:
    """Synthetic CAD-like source PDF: page frame plus optional true room."""

    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    if frame_as_lines:
        frame = [
            "10 10 m 602 10 l S", "602 10 m 602 782 l S",
            "602 782 m 10 782 l S", "10 782 m 10 10 l S",
            "12 12 m 600 12 l S", "600 12 m 600 780 l S",
            "600 780 m 12 780 l S", "12 780 m 12 12 l S",
        ]
    else:
        frame = ["10 10 592 772 re S", "12 12 588 768 re S"]
    commands = [
        *frame,
        "BT /F1 10 Tf 1 0 0 1 25 740 Tm (A210 FLOOR PLAN) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 25 722 Tm (SCALE: 1:100) Tj ET",
        "BT /F1 9 Tf 1 0 0 1 320 650 Tm (TAPED TO LEVEL 4 FINISH) Tj ET",
    ]
    if room:
        commands.extend((
            "100 200 200 200 re S", "104 204 192 192 re S",
            "BT /F1 12 Tf 1 0 0 1 175 300 Tm (ROOM: OFFICE) Tj ET",
        ))
    if drawing_title:
        commands.extend((
            "BT /F1 10 Tf 1 0 0 1 470 140 Tm (DRAWING TITLE:) Tj ET",
            f"BT /F1 10 Tf 1 0 0 1 470 110 Tm ({drawing_title}) Tj ET",
            "BT /F1 10 Tf 1 0 0 1 470 60 Tm (SHEET NO:) Tj ET",
        ))
    stream = DecodedStreamObject()
    stream.set_data(("\n".join(commands) + "\n").encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)


def test_source_pdf_rejects_sheet_frame_and_keeps_real_room(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-floor-with-frame.pdf"
    _write_source_pdf_with_page_frame(source, room=True)
    assert not source.with_suffix(".expected.json").exists()
    extracted = extract_pdf(source, source_id="fixture:floor-with-frame")
    model = import_observations(extracted, options=ImportOptions(default_wall_height_m=3.0))
    assert len(model.spaces) == 1
    assert len(model.walls) == 4
    assert model.levels[0].name == "Unlabeled Level"
    assert "sheet_frame_enclosure_rejected" in _ambiguity_codes(model)
    assert max(point.x for point in model.spaces[0].footprint.points) < 12.0


def test_source_pdf_sheet_frame_alone_is_not_building_geometry(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-floor-frame-only.pdf"
    _write_source_pdf_with_page_frame(source, room=False)
    assert not source.with_suffix(".expected.json").exists()
    model = import_observations(extract_pdf(source, source_id="fixture:frame-only"))
    assert model.spaces == ()
    assert model.walls == ()
    assert model.attributes["pdf_architecture"]["pages"][0]["status"] == "no_supported_geometry_recognized"


def test_source_pdf_ordinary_vector_frame_is_not_a_room(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-vector-frame.pdf"
    _write_source_pdf_with_page_frame(source, room=False, frame_as_lines=True)
    assert not source.with_suffix(".expected.json").exists()
    model = import_observations(extract_pdf(source, source_id="fixture:vector-frame"))
    assert model.spaces == ()
    assert model.walls == ()
    assert "sheet_frame_enclosure_rejected" in _ambiguity_codes(model)


def test_source_pdf_detail_title_overrules_incidental_floor_plan_words(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-detail-sheet.pdf"
    _write_source_pdf_with_page_frame(source, room=True, drawing_title="INTERIOR ELEVATIONS")
    assert not source.with_suffix(".expected.json").exists()
    extracted = extract_pdf(source, source_id="fixture:detail-sheet")
    assert classify_page(extracted.pages[0]).kind == "other"
    model = import_observations(extracted)
    assert model.spaces == ()
    assert model.walls == ()


def _write_layered_wall_source(
    source: Path,
    *,
    hidden_wall: bool = False,
    duplicate_visible: bool = False,
    base_off: bool = False,
    wall_layer: str = "A-WALL",
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    wall_group = DictionaryObject({
        NameObject("/Type"): NameObject("/OCG"),
        NameObject("/Name"): TextStringObject(wall_layer),
    })
    annotation_group = DictionaryObject({
        NameObject("/Type"): NameObject("/OCG"),
        NameObject("/Name"): TextStringObject("A-ANNO-DIMS"),
    })
    wall_ref = writer._add_object(wall_group)
    annotation_ref = writer._add_object(annotation_group)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
        NameObject("/Properties"): DictionaryObject({
            NameObject("/WALL"): wall_ref,
            NameObject("/NOTE"): annotation_ref,
        }),
    })
    configuration = DictionaryObject({
        NameObject("/BaseState"): NameObject("/OFF" if base_off else "/ON"),
    })
    if hidden_wall and not base_off:
        configuration[NameObject("/OFF")] = ArrayObject([wall_ref])
    if base_off:
        configuration[NameObject("/ON")] = ArrayObject(
            [annotation_ref] if hidden_wall else [annotation_ref, wall_ref]
        )
    writer._root_object[NameObject("/OCProperties")] = DictionaryObject({
        NameObject("/OCGs"): ArrayObject([wall_ref, annotation_ref]),
        NameObject("/D"): configuration,
    })
    commands = [
        "BT /F1 12 Tf 1 0 0 1 20 740 Tm (A210 FLOOR PLAN) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 20 720 Tm (SCALE: 1/8\" = 1'-0\") Tj ET",
        "/OC /WALL BDC",
        "100 200 m 100 500 l S", "103 200 m 103 500 l S",
        "100 200 m 300 200 l S", "100 203 m 300 203 l S",
        "BT /F1 9 Tf 1 0 0 1 230 400 Tm (ROOM: HIDDEN) Tj ET",
        "EMC",
        "/OC /NOTE BDC",
        "350 200 m 350 500 l S", "353 200 m 353 500 l S",
        "EMC",
    ]
    if hidden_wall:
        commands.extend((
            "97 200 m 97 500 l S", "106 200 m 106 500 l S",
            "100 197 m 300 197 l S", "100 206 m 300 206 l S",
        ))
    if duplicate_visible:
        commands.extend((
            "/OC /NOTE BDC",
            "100 200 m 100 500 l S", "103 200 m 103 500 l S",
            "100 200 m 300 200 l S", "100 203 m 300 203 l S",
            "EMC",
        ))
    stream = DecodedStreamObject()
    stream.set_data(("\n".join(commands) + "\n").encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    with source.open("wb") as handle:
        writer.write(handle)


def _write_layered_room_source(
    source: Path,
    *,
    opening_evidence: bool = True,
    second_label: bool = False,
    hidden_wall: bool = False,
    sheet_frame: bool = False,
    two_plans: bool = False,
    second_plan_x: int = 700,
    second_level_note: bool = False,
) -> None:
    """One source-PDF room with a drawn opening and no pre-extracted answer."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=1200 if two_plans else 612, height=792)
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    }))
    wall_ref = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/OCG"),
        NameObject("/Name"): TextStringObject("A-WALL"),
    }))
    door_ref = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/OCG"),
        NameObject("/Name"): TextStringObject("A-DR.WND"),
    }))
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        NameObject("/Properties"): DictionaryObject({
            NameObject("/WALL"): wall_ref,
            NameObject("/DOOR"): door_ref,
        }),
    })
    config = DictionaryObject({NameObject("/BaseState"): NameObject("/ON")})
    if hidden_wall:
        config[NameObject("/OFF")] = ArrayObject([wall_ref])
    writer._root_object[NameObject("/OCProperties")] = DictionaryObject({
        NameObject("/OCGs"): ArrayObject([wall_ref, door_ref]),
        NameObject("/D"): config,
    })
    x0, x1, y0, y1 = (20, 592, 20, 772) if sheet_frame else (100, 300, 200, 400)
    opening_low, opening_high = (350, 395) if sheet_frame else (270, 315)
    commands = [
        "BT /F1 12 Tf 1 0 0 1 20 740 Tm (A210 FLOOR PLAN) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 20 720 Tm (SCALE: 1/4\" = 1'-0\") Tj ET",
        "BT /F1 10 Tf 1 0 0 1 20 700 Tm (LEVEL: GROUND) Tj ET",
        f"BT /F1 10 Tf 1 0 0 1 {160 if not sheet_frame else 220} 300 Tm (ROOM: OFFICE) Tj ET",
    ]
    if second_label:
        commands.append("BT /F1 10 Tf 1 0 0 1 160 280 Tm (ROOM: STORAGE) Tj ET")
    commands.extend((
        "/OC /WALL BDC",
        f"{x0} {y0} m {x1} {y0} l S",
        f"{x0} {y1} m {x1} {y1} l S",
        f"{x0} {y0} m {x0} {y1} l S",
        f"{x1} {y0} m {x1} {opening_low} l S",
        f"{x1} {opening_high} m {x1} {y1} l S",
        "EMC",
    ))
    if opening_evidence:
        commands.extend((
            "/OC /DOOR BDC",
            f"{x1} {opening_low} m {x1 - 20} {opening_low} l S",
            f"{x1 - 20} {opening_low} m {x1 - 20} {opening_high} l S",
            f"{x1 - 20} {opening_high} m {x1} {opening_high} l S",
            "EMC",
        ))
    if two_plans:
        x2 = second_plan_x
        if second_level_note:
            commands.append(
                f"BT /F1 10 Tf 1 0 0 1 {x2} 700 Tm (LEVEL: SECOND) Tj ET"
            )
        commands.extend((
            f"BT /F1 10 Tf 1 0 0 1 {x2 + 60} 300 Tm (ROOM: STORAGE) Tj ET",
            "/OC /WALL BDC",
            f"{x2} 200 m {x2 + 200} 200 l S",
            f"{x2} 400 m {x2 + 200} 400 l S",
            f"{x2} 200 m {x2} 400 l S",
            f"{x2 + 200} 200 m {x2 + 200} 270 l S",
            f"{x2 + 200} 315 m {x2 + 200} 400 l S",
            "EMC",
            "/OC /DOOR BDC",
            f"{x2 + 200} 270 m {x2 + 180} 270 l S",
            f"{x2 + 180} 270 m {x2 + 180} 315 l S",
            f"{x2 + 180} 315 m {x2 + 200} 315 l S",
            "EMC",
        ))
    stream = DecodedStreamObject()
    stream.set_data(("\n".join(commands) + "\n").encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    with source.open("wb") as handle:
        writer.write(handle)


def test_visible_layered_wall_and_door_source_yields_one_inferred_room(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-layered-room.pdf"
    _write_layered_room_source(source)
    assert not source.with_suffix(".expected.json").exists()
    extracted = extract_pdf(source, source_id="fixture:layered-room")
    assert sum("A-WALL" in line.source_layers for line in extracted.pages[0].lines) == 5
    assert sum("A-DR.WND" in line.source_layers for line in extracted.pages[0].lines) == 3
    model = import_observations(
        extracted,
        options=ImportOptions(scale_overrides=(ScaleOverride(1, 0.016933333333),)),
    )
    assert len(model.spaces) == 1
    space = model.spaces[0]
    assert space.name == "OFFICE"
    assert space.height_m is None
    assert space.provenance[0].derivation == "inferred"
    assert space.attributes["pdf_architecture"]["recognition"] == "layered_wall_opening_region"
    assert len(space.provenance[0].attributes["source_opening_elements"]) >= 2
    assert model.walls == ()
    validate_model(model)
    assert import_observations(extracted, options=ImportOptions(
        scale_overrides=(ScaleOverride(1, 0.016933333333),),
    )).to_dict() == model.to_dict()


def test_existing_room_fixtures_keep_prechange_888_canonical_json_bytes(
    tmp_path: Path,
) -> None:
    """Lock two unchanged room paths to independently captured 888 output."""
    source = tmp_path / "synthetic-layered-room.pdf"
    _write_layered_room_source(source)
    extracted = extract_pdf(source, source_id="fixture:layered-room")
    scale = ImportOptions(scale_overrides=(ScaleOverride(1, 0.016933333333),))
    layered_room = import_observations(extracted, options=scale)

    # Existing nested-rectangle-only path: _plan_page has two nested source
    # rectangles and no leader, glazing, or newly introduced boundary evidence.
    rect_room = import_observations(
        _document(_plan_page(), source_id="fixture:observations", digest="a" * 64),
    )

    def canonical_json_fingerprint(model: BuildingModel) -> str:
        payload = json.dumps(
            json.loads(model.to_json()), sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    assert canonical_json_fingerprint(layered_room) == (
        "8b828a0e04c3fa3df3df8e803dd873bdd634acee38399df0b1825f9302980884"
    )
    assert canonical_json_fingerprint(rect_room) == (
        "2fecef3dfed711852b3e788ce3defccd0ff1ed1875348781f9f13163cd6f9047"
    )


@pytest.mark.parametrize("opening_evidence,second_label,hidden_wall", [
    (False, False, False),
    (True, True, False),
    (True, False, True),
])
def test_layered_room_with_missing_or_ambiguous_source_stays_unresolved(
    tmp_path: Path, opening_evidence: bool, second_label: bool, hidden_wall: bool,
) -> None:
    source = tmp_path / "synthetic-unresolved-layered-room.pdf"
    _write_layered_room_source(
        source,
        opening_evidence=opening_evidence,
        second_label=second_label,
        hidden_wall=hidden_wall,
    )
    assert not source.with_suffix(".expected.json").exists()
    model = import_observations(
        extract_pdf(source, source_id="fixture:unresolved-layered-room"),
        options=ImportOptions(scale_overrides=(ScaleOverride(1, 0.016933333333),)),
    )
    assert model.spaces == ()
    validate_model(model)


def test_layered_page_frame_is_not_a_room(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-layered-page-frame.pdf"
    _write_layered_room_source(source, sheet_frame=True)
    assert not source.with_suffix(".expected.json").exists()
    model = import_observations(
        extract_pdf(source, source_id="fixture:layered-page-frame"),
        options=ImportOptions(scale_overrides=(ScaleOverride(1, 0.016933333333),)),
    )
    assert model.spaces == ()
    validate_model(model)


@pytest.mark.parametrize("second_plan_x,second_level_note,expected_code", [
    # the gap is smaller than the old five-metre threshold
    (550, False, "multiple_layered_drawing_regions_unresolved"),
    # distinct levels still fail closed with a very small gap; since #103 a
    # sheet naming two levels without separable drawings resolves no level at all
    (350, True, "level_ambiguous"),
])
def test_two_separate_plan_regions_require_distinct_level_frames(
    tmp_path: Path, second_plan_x: int, second_level_note: bool, expected_code: str,
) -> None:
    source = tmp_path / "synthetic-two-plan-regions.pdf"
    _write_layered_room_source(
        source,
        two_plans=True,
        second_plan_x=second_plan_x,
        second_level_note=second_level_note,
    )
    assert not source.with_suffix(".expected.json").exists()
    model = import_observations(
        extract_pdf(source, source_id="fixture:two-plan-regions"),
        options=ImportOptions(scale_overrides=(ScaleOverride(1, 0.016933333333),)),
    )
    assert model.spaces == ()
    assert expected_code in _ambiguity_codes(model)
    validate_model(model)


def test_source_pdf_wall_layers_support_partial_walls_without_false_rooms(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-layered-walls.pdf"
    _write_layered_wall_source(source)
    extracted = extract_pdf(source, source_id="fixture:layered-walls")
    wall_lines = [
        line for line in extracted.pages[0].lines
        if "A-WALL" in line.source_layers
    ]
    assert len(wall_lines) == 4
    assert sum("A-ANNO-DIMS" in line.source_layers for line in extracted.pages[0].lines) == 2
    model = import_observations(
        extracted,
        options=ImportOptions(
            default_wall_height_m=3.0,
            scale_overrides=(ScaleOverride(1, 0.03386666666666666),),
        ),
    )
    assert model.spaces == ()
    assert len(model.walls) == 2
    assert all(
        wall.attributes["pdf_architecture"]["source_layers"] == ["A-WALL"]
        for wall in model.walls
    )
    validate_model(model)


@pytest.mark.parametrize("duplicate_visible", [False, True])
@pytest.mark.parametrize("base_off", [False, True])
def test_hidden_wall_layer_cannot_promote_observed_walls(
    tmp_path: Path, duplicate_visible: bool, base_off: bool,
) -> None:
    source = tmp_path / "synthetic-hidden-wall-layer.pdf"
    _write_layered_wall_source(
        source,
        hidden_wall=True,
        duplicate_visible=duplicate_visible,
        base_off=base_off,
    )
    extracted = extract_pdf(source, source_id="fixture:hidden-wall-layer")
    page = extracted.pages[0]
    assert page.hidden_wall_source_present
    assert all("A-WALL" not in line.source_layers for line in page.lines)
    assert all("HIDDEN" not in text.text for text in page.texts)
    if duplicate_visible:
        assert any("A-ANNO-DIMS" in line.source_layers for line in page.lines)
    model = import_observations(
        extracted,
        options=ImportOptions(
            default_wall_height_m=3.0,
            scale_overrides=(ScaleOverride(1, 0.03386666666666666),),
        ),
    )
    assert model.walls == ()
    assert model.spaces == ()
    assert "hidden_wall_layer_unresolved" in _ambiguity_codes(model)


def test_default_off_configuration_can_explicitly_enable_wall_layer(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-explicitly-enabled-wall.pdf"
    _write_layered_wall_source(source, base_off=True)
    extracted = extract_pdf(source, source_id="fixture:enabled-wall-layer")
    assert not extracted.pages[0].hidden_wall_source_present
    assert sum("A-WALL" in line.source_layers for line in extracted.pages[0].lines) == 4
    model = import_observations(
        extracted,
        options=ImportOptions(
            default_wall_height_m=3.0,
            scale_overrides=(ScaleOverride(1, 0.03386666666666666),),
        ),
    )
    assert len(model.walls) == 2


def test_identical_pdf_geometry_preserves_all_source_layer_evidence() -> None:
    line = {"x0": 10.0, "y0": 20.0, "x1": 110.0, "y1": 20.0}
    observations = _unique_lines(
        (
            {**line, "_oabm_source_layer": "A-ANNO-DIMS"},
            {**line, "_oabm_source_layer": "A-WALL"},
        ),
        1,
    )
    assert len(observations) == 1
    assert observations[0].source_layers == ("A-ANNO-DIMS", "A-WALL")




def test_cad_export_curves_survive_architectural_extraction_as_lines() -> None:
    document = extract_pdf(
        CAD_GEOMETRY_FIXTURE,
        source_id="fixture:cad-export-geometry-only",
    )
    repeated = extract_pdf(
        CAD_GEOMETRY_FIXTURE,
        source_id="fixture:cad-export-geometry-only",
    )

    assert document == repeated
    assert len(document.pages) == 1
    page = document.pages[0]
    assert not page.texts
    assert not page.rects
    assert len(page.lines) == 17
    assert all(line.native_id is None for line in page.lines)
    segments = {(line.start_pt, line.end_pt) for line in page.lines}
    assert ((18.0, 24.0), (66.0, 38.0)) in segments
    assert ((66.0, 38.0), (108.0, 24.0)) in segments
    assert ((132.0, 24.0), (154.0, 24.0)) in segments
    assert {
        ((40.0, 40.0), (240.0, 40.0)),
        ((40.0, 44.0), (240.0, 44.0)),
        ((236.0, 40.0), (236.0, 140.0)),
        ((240.0, 40.0), (240.0, 140.0)),
        ((40.0, 136.0), (240.0, 136.0)),
        ((40.0, 140.0), (240.0, 140.0)),
        ((40.0, 40.0), (40.0, 140.0)),
        ((44.0, 40.0), (44.0, 140.0)),
    }.issubset(segments)


def test_cad_export_fixture_extracts_to_untagged_walls_and_space() -> None:
    document = extract_pdf(
        CAD_GEOMETRY_FIXTURE,
        source_id="fixture:cad-export-geometry-only",
    )
    assert len(document.pages) == 1
    extracted_page = document.pages[0]
    assert extracted_page.lines
    assert all(line.native_id is None for line in extracted_page.lines)

    contextual_page = replace(
        extracted_page,
        texts=(
            _text("acceptance:title", "A44 FLOOR PLAN", 10, 160),
            _text("acceptance:scale", "SCALE: 1:100", 10, 146),
            _text("acceptance:level", "LEVEL: GROUND", 10, 132),
        ),
    )
    model = import_observations(replace(document, pages=(contextual_page,)))

    validate_model(model)
    assert len(model.walls) > 0
    assert len(model.spaces) >= 1
    assert all(
        wall.attributes["pdf_architecture"]["recognition"]
        == "geometric_parallel_wall_faces"
        for wall in model.walls
    )
    assert any(
        space.attributes["pdf_architecture"]["recognition"]
        == "geometric_parallel_wall_closed_loop"
        for space in model.spaces
    )
    page_meta = model.attributes["pdf_architecture"]["pages"][0]
    assert page_meta["status"] == "geometry_imported"
    assert page_meta["resolved_wall_count"] > 0
    assert page_meta["resolved_room_count"] >= 1



def test_realistic_wall_primitive_families_join_before_pairing() -> None:
    assert not WALL_PRIMITIVE_FAMILIES_FIXTURE.with_suffix(".expected.json").exists()

    document = extract_pdf(
        WALL_PRIMITIVE_FAMILIES_FIXTURE,
        source_id="fixture:cad-wall-primitive-families",
    )
    assert len(document.pages) == 1
    extracted_page = document.pages[0]
    assert not extracted_page.texts
    assert not extracted_page.rects
    assert {line.primitive_family for line in extracted_page.lines} == {
        "line",
        "polyline",
        "curve",
    }
    assert any(line.dashed for line in extracted_page.lines)

    contextual_page = replace(
        extracted_page,
        texts=(
            _text("a55:title", "A55 FLOOR PLAN", 10, 180),
            _text("a55:scale", "SCALE: 1:100", 10, 166),
            _text("a55:level", "LEVEL: GROUND", 10, 152),
        ),
    )
    model = import_observations(replace(document, pages=(contextual_page,)))

    validate_model(model)
    assert len(model.walls) > 0
    assert len(model.spaces) == 1
    assert all(
        wall.attributes["pdf_architecture"]["recognition"]
        == "geometric_parallel_wall_faces"
        for wall in model.walls
    )
    page_meta = model.attributes["pdf_architecture"]["pages"][0]
    diagnostics = page_meta["geometric_wall_pair_diagnostics"]
    assert diagnostics["input_segment_count"] == len(extracted_page.lines)
    assert diagnostics["joined_run_count"] < diagnostics["unique_segment_count"]
    assert diagnostics["collinear_join_component_count"] > 0
    assert diagnostics["primitive_family_counts"]["polyline"] > 0
    assert diagnostics["primitive_family_counts"]["curve"] > 0
    assert diagnostics["dashed_input_segment_count"] > 0
    assert diagnostics["wall_gap_range_m"] == pytest.approx([0.0508, 0.4572])
    assert diagnostics["accepted_pair_count"] > 0
    assert diagnostics["style_or_layer_gate_applied"] is False
    assert set(diagnostics["rejected"]) == {
        "parallel",
        "overlap_ratio",
        "gap_range",
        "ambiguous_or_non_mutual",
    }


def test_open_unique_wall_pair_emits_lower_confidence_partial_wall() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=200,
        texts=(
            _text("partial:title", "A55 FLOOR PLAN", 10, 180),
            _text("partial:scale", "SCALE: 1:100", 10, 166),
            _text("partial:level", "LEVEL: GROUND", 10, 152),
        ),
        lines=(
            PdfLineObservation(
                element_id="partial:face-a:1",
                start_pt=(40.0, 40.0),
                end_pt=(90.0, 40.0),
                primitive_family="polyline",
            ),
            PdfLineObservation(
                element_id="partial:face-a:2",
                start_pt=(92.0, 40.0),
                end_pt=(160.0, 40.0),
                primitive_family="polyline",
            ),
            PdfLineObservation(
                element_id="partial:face-b",
                start_pt=(40.0, 44.0),
                end_pt=(160.0, 44.0),
                primitive_family="curve",
                dashed=True,
            ),
            _line("partial:junction", (40.0, 42.0), (40.0, 70.0)),
        ),
    )

    model = import_observations(
        _document(page, source_id="fixture:partial-wall-face")
    )

    validate_model(model)
    assert len(model.walls) == 1
    assert not model.spaces
    wall = model.walls[0]
    assert wall.confidence <= 0.42
    assert wall.attributes["pdf_architecture"]["recognition"] == (
        "geometric_parallel_wall_face_partial"
    )
    assert wall.attributes["pdf_architecture"]["primitive_families"] == [
        "curve",
        "polyline",
    ]
    assert wall.attributes["pdf_architecture"]["dashed_source"] is True
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["partial_pair_count"] == 1
    assert diagnostics["partial_no_junction_rejected_count"] == 0
    assert diagnostics["closed_loop_pair_count"] == 0
    assert wall.attributes["pdf_architecture"]["junction_supported"] is True


def test_isolated_open_wall_pair_without_junction_is_not_promoted() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=200,
        texts=(
            _text("isolated:title", "A55 FLOOR PLAN", 10, 180),
            _text("isolated:scale", "SCALE: 1:100", 10, 166),
            _text("isolated:level", "LEVEL: GROUND", 10, 152),
        ),
        lines=(
            _line("isolated:face-a", (40.0, 40.0), (160.0, 40.0)),
            _line("isolated:face-b", (40.0, 44.0), (160.0, 44.0)),
        ),
    )

    model = import_observations(
        _document(page, source_id="fixture:isolated-partial-wall-face")
    )

    validate_model(model)
    assert not model.walls
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["accepted_pair_count"] == 1
    assert diagnostics["partial_candidate_pair_count"] == 1
    assert diagnostics["partial_no_junction_rejected_count"] == 1
    assert diagnostics["partial_pair_count"] == 0


def test_isolated_open_wall_pair_without_junction_is_not_promoted() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=200,
        texts=(
            _text("isolated:title", "A55 FLOOR PLAN", 10, 180),
            _text("isolated:scale", "SCALE: 1:100", 10, 166),
            _text("isolated:level", "LEVEL: GROUND", 10, 152),
        ),
        lines=(
            _line("isolated:face-a", (40.0, 40.0), (160.0, 40.0)),
            _line("isolated:face-b", (40.0, 44.0), (160.0, 44.0)),
        ),
    )

    model = import_observations(
        _document(page, source_id="fixture:isolated-partial-wall-face")
    )

    validate_model(model)
    assert not model.walls
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["accepted_pair_count"] == 1
    assert diagnostics["partial_candidate_pair_count"] == 1
    assert diagnostics["partial_no_junction_rejected_count"] == 1
    assert diagnostics["partial_pair_count"] == 0


def _local_ambiguity_lines(
    *,
    tied_run_y: float = 40.0,
    tied_run_x0: float = 240.0,
) -> tuple[PdfLineObservation, ...]:
    """Two separate wall assemblies at 1/8" = 1'-0" (1.3333 in per point).

    Assembly A is an L of two 5-inch walls, 10 ft and 8 ft long, meeting at a
    corner; each pair is junction-supported by the other wall's faces.

    Assembly B is one face run with two candidate faces at exactly the same
    5-inch offset on either side and equal overlap, so its best pairing ties
    and the run must stay ambiguous. ``tied_run_y``/``tied_run_x0`` move the
    tied run: the default keeps it far from A; ``tied_run_y=95.5`` with
    ``tied_run_x0=100`` puts it 6 in from A's south wall (overlapping it in
    plan) while the west wall stays beyond the 18 in ambiguity radius.
    """

    offset = 3.75  # 5 in of real wall per face pair
    lines = (
        # Assembly A: south wall faces (10 ft along x at y=100..100+offset).
        _line("amb:a-south-face-1", (60.0, 100.0), (150.0, 100.0)),
        _line("amb:a-south-face-2", (60.0, 100.0 + offset), (150.0, 100.0 + offset)),
        # Assembly A: west wall faces (8 ft along y at x=60..60+offset).
        _line("amb:a-west-face-1", (60.0, 100.0), (60.0, 172.0)),
        _line("amb:a-west-face-2", (60.0 + offset, 100.0), (60.0 + offset, 172.0)),
    )
    tied_lines = (
        _line("amb:b-tied-face", (tied_run_x0, tied_run_y), (tied_run_x0 + 70.0, tied_run_y)),
        _line(
            "amb:b-upper-face",
            (tied_run_x0, tied_run_y + offset),
            (tied_run_x0 + 70.0, tied_run_y + offset),
        ),
        _line(
            "amb:b-lower-face",
            (tied_run_x0, tied_run_y - offset),
            (tied_run_x0 + 70.0, tied_run_y - offset),
        ),
    )
    return (*lines, *tied_lines)


def _local_ambiguity_page(**kwargs) -> PdfPageObservation:
    return PdfPageObservation(
        page_number=1,
        width_pt=400,
        height_pt=220,
        texts=(
            _text("amb:title", "A55 FLOOR PLAN", 10, 200),
            _text("amb:scale", "SCALE: 1/8\" = 1'-0\"", 10, 186),
            _text("amb:level", "LEVEL: GROUND", 10, 172),
        ),
        lines=_local_ambiguity_lines(**kwargs),
    )


def _wall_pair_diagnostics(model: BuildingModel) -> dict:
    return model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]


def _wall_length_m(wall) -> float:
    first, last = wall.centerline.points
    return math.dist((first.x, first.y), (last.x, last.y))


def _wall_is_horizontal(wall) -> bool:
    first, last = wall.centerline.points
    return abs(first.y - last.y) < 1e-9


def _wall_is_vertical(wall) -> bool:
    first, last = wall.centerline.points
    return abs(first.x - last.x) < 1e-9


def test_tied_run_elsewhere_does_not_suppress_unrelated_partial_walls() -> None:
    model = import_observations(
        _document(_local_ambiguity_page(), source_id="fixture:partial-wall-local-ambiguity")
    )

    validate_model(model)
    assert len(model.walls) == 2
    horizontal = next(wall for wall in model.walls if _wall_is_horizontal(wall))
    vertical = next(wall for wall in model.walls if _wall_is_vertical(wall))
    for wall in model.walls:
        assert wall.attributes["pdf_architecture"]["recognition"] == (
            "geometric_parallel_wall_face_partial"
        )
        assert wall.thickness_m == pytest.approx(0.127)  # 5 in faces
    assert _wall_length_m(horizontal) == pytest.approx(3.048)  # 10 ft
    assert _wall_length_m(vertical) == pytest.approx(2.4384)  # 8 ft

    diagnostics = _wall_pair_diagnostics(model)
    # Assembly B's tie is recorded, and B's run stays unpaired...
    assert diagnostics["ambiguous_best_run_count"] >= 1
    assert diagnostics["accepted_pair_count"] == 2
    # ...but assembly A's two junction-supported partials survive.
    assert diagnostics["partial_ambiguity_suppressed_count"] == 0
    assert diagnostics["partial_pair_count"] == 2
    assert diagnostics["suppressed_partial_pair_count"] == 0


def test_partial_wall_next_to_tied_run_is_still_suppressed_locally() -> None:
    # The tied run of assembly B sits 6 in from assembly A's south wall.
    model = import_observations(
        _document(
            _local_ambiguity_page(tied_run_y=95.5, tied_run_x0=100.0),
            source_id="fixture:partial-wall-local-ambiguity-near",
        )
    )

    validate_model(model)
    assert len(model.walls) == 1
    survivor = model.walls[0]
    assert _wall_is_vertical(survivor)
    assert _wall_length_m(survivor) == pytest.approx(2.4384)  # the 8 ft west wall

    diagnostics = _wall_pair_diagnostics(model)
    assert diagnostics["ambiguous_best_run_count"] >= 1
    assert diagnostics["partial_ambiguity_suppressed_count"] == 1
    assert diagnostics["partial_pair_count"] == 1
    assert diagnostics["suppressed_partial_pair_count"] == 1


def test_local_ambiguity_import_is_deterministic() -> None:
    first = import_observations(
        _document(_local_ambiguity_page(), source_id="fixture:partial-wall-local-ambiguity")
    )
    second = import_observations(
        _document(_local_ambiguity_page(), source_id="fixture:partial-wall-local-ambiguity")
    )

    assert first.to_json() == second.to_json()
    # The internal per-run ambiguity geometry must never reach the model.
    assert "_ambiguous_run_segments" not in first.to_json()


def test_short_open_wall_pair_with_junction_is_not_promoted() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=200,
        texts=(
            _text("short:title", "A55 FLOOR PLAN", 10, 180),
            _text("short:scale", "SCALE: 1:100", 10, 166),
            _text("short:level", "LEVEL: GROUND", 10, 152),
        ),
        lines=(
            _line("short:face-a", (40.0, 40.0), (52.0, 40.0)),
            _line("short:face-b", (40.0, 44.0), (52.0, 44.0)),
            _line("short:junction", (40.0, 42.0), (40.0, 70.0)),
        ),
    )

    model = import_observations(
        _document(page, source_id="fixture:short-partial-wall-face")
    )

    validate_model(model)
    assert not model.walls
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["accepted_pair_count"] == 1
    assert diagnostics["partial_candidate_pair_count"] == 1
    assert diagnostics["partial_short_rejected_count"] == 1
    assert diagnostics["partial_pair_count"] == 0


@pytest.mark.parametrize("dimension_text", ("6'-0\"", "1830"))
def test_dimension_string_parallel_pair_is_not_wall_evidence(
    dimension_text: str,
) -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=200,
        texts=(
            _text("dim:title", "A55 FLOOR PLAN", 10, 180),
            _text("dim:scale", "SCALE: 1:100", 10, 166),
            _text("dim:level", "LEVEL: GROUND", 10, 152),
            _text("dim:value", dimension_text, 90, 38, width=40, height=8),
        ),
        lines=(
            _line("dim:face-a", (40.0, 40.0), (180.0, 40.0)),
            _line("dim:face-b", (40.0, 44.32), (180.0, 44.32)),
        ),
    )

    model = import_observations(
        _document(page, source_id=f"fixture:dimension-wall-{dimension_text}")
    )

    validate_model(model)
    assert not model.walls
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["dimension_evidence_rejected_count"] == 2
    assert diagnostics["accepted_pair_count"] == 0


def test_regular_hatch_field_is_not_wall_evidence() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=200,
        texts=(
            _text("hatch:title", "A55 FLOOR PLAN", 10, 180),
            _text("hatch:scale", "SCALE: 1:100", 10, 166),
            _text("hatch:level", "LEVEL: GROUND", 10, 152),
        ),
        lines=tuple(
            _line(
                f"hatch:{index}",
                (50.0, 40.0 + index * 4.0),
                (90.0, 40.0 + index * 4.0),
            )
            for index in range(6)
        ),
    )

    model = import_observations(
        _document(page, source_id="fixture:regular-hatch-field")
    )

    validate_model(model)
    assert not model.walls
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["hatch_evidence_rejected_count"] == 6
    assert diagnostics["accepted_pair_count"] == 0


def test_filled_region_parallel_lines_are_not_wall_evidence() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=200,
        texts=(
            _text("filled:title", "A55 FLOOR PLAN", 10, 180),
            _text("filled:scale", "SCALE: 1:100", 10, 166),
            _text("filled:level", "LEVEL: GROUND", 10, 152),
        ),
        lines=(
            _line("filled:line-a", (50.0, 40.0), (90.0, 40.0)),
            _line("filled:line-b", (50.0, 44.0), (90.0, 44.0)),
        ),
        rects=(
            PdfRectObservation(
                element_id="filled:region",
                bbox_pt=(45.0, 35.0, 95.0, 50.0),
                filled=True,
            ),
        ),
    )

    model = import_observations(
        _document(page, source_id="fixture:filled-hatch-region")
    )

    validate_model(model)
    assert not model.walls
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["hatch_evidence_rejected_count"] == 2
    assert diagnostics["accepted_pair_count"] == 0


@pytest.mark.parametrize(
    ("gap_inches", "expected_wall_count"),
    ((1.0, 0), (2.0, 1), (18.0, 1), (19.0, 0)),
)
def test_wall_gap_range_is_two_to_eighteen_inches_at_sheet_scale(
    gap_inches: float,
    expected_wall_count: int,
) -> None:
    meters_per_point = 100.0 * 0.0254 / 72.0
    gap_pt = gap_inches * 0.0254 / meters_per_point
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=200,
        texts=(
            _text("gap:title", "A55 FLOOR PLAN", 10, 180),
            _text("gap:scale", "SCALE: 1:100", 10, 166),
            _text("gap:level", "LEVEL: GROUND", 10, 152),
        ),
        lines=(
            _line("gap:face-a", (40.0, 40.0), (160.0, 40.0)),
            _line("gap:face-b", (40.0, 40.0 + gap_pt), (160.0, 40.0 + gap_pt)),
            _line(
                "gap:junction",
                (40.0, 40.0 + gap_pt / 2.0),
                (40.0, 70.0),
            ),
        ),
    )

    model = import_observations(
        _document(page, source_id=f"fixture:wall-gap-{gap_inches:g}in")
    )

    validate_model(model)
    assert len(model.walls) == expected_wall_count
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["wall_gap_range_m"] == pytest.approx([0.0508, 0.4572])
    if expected_wall_count:
        assert model.walls[0].thickness_m == pytest.approx(gap_inches * 0.0254)
    else:
        assert diagnostics["rejected"]["gap_range"] >= 1


def test_scale_known_page_without_registration_cue_uses_sheet_geometry_fallback() -> None:
    assert not REGISTRATION_FALLBACK_FIXTURE.with_suffix(".expected.json").exists()

    observations = extract_pdf(
        REGISTRATION_FALLBACK_FIXTURE,
        source_id="fixture:cad-export-scale-no-registration",
    )
    assert len(observations.pages) == 2
    assert all(page.lines for page in observations.pages)

    model = import_architectural_pdf(
        REGISTRATION_FALLBACK_FIXTURE,
        source_id="fixture:cad-export-scale-no-registration",
    )

    validate_model(model)
    pages = model.attributes["pdf_architecture"]["pages"]
    assert pages[0]["status"] == "geometry_imported"
    fallback = pages[1]
    assert fallback["status"] == "geometry_imported"
    assert fallback["resolved_wall_count"] > 0
    assert fallback["registration_method"] == (
        "sheet geometry largest_closed_wall_loop_bbox lower-left registration fallback"
    )
    assert fallback["registration_confidence"] == pytest.approx(0.40)
    registration = fallback["registration_provenance"]
    assert registration["anchor_basis"] == "largest_closed_wall_loop_bbox"
    assert registration["title_block_excluded"] is True
    assert registration["source_anchor_pt"][0] > 150.0
    assert registration["source_anchor_pt"][1] > 90.0
    assert sum(
        1
        for wall in model.walls
        if wall.provenance and wall.provenance[0].page == 2
    ) > 0
    provenance = [
        item
        for item in model.provenance
        if item.page == 2 and item.method == fallback["registration_method"]
    ]
    assert len(provenance) == 1
    assert provenance[0].confidence == pytest.approx(0.40)
    assert provenance[0].attributes["source_anchor_pt"] == registration["source_anchor_pt"]
    assert not any(
        item["page"] == 2 and item["code"] == "registration_unresolved"
        for item in model.attributes["pdf_architecture"]["ambiguities"]
    )


def test_geometry_plus_text_fixture_labels_geometric_space_by_position() -> None:
    assert not CAD_GEOMETRY_TEXT_FIXTURE.with_suffix(".expected.json").exists()
    observations = extract_pdf(
        CAD_GEOMETRY_TEXT_FIXTURE,
        source_id="fixture:cad-export-geometry-plus-text",
    )
    assert len(observations.pages) == 1
    page = observations.pages[0]
    extracted_text = {item.text for item in page.texts}
    assert {"214", "KEYNOTE: 7", "DRAWING: A45"}.issubset(extracted_text)
    assert any(item.startswith("144") for item in extracted_text)
    room_observation = next(item for item in page.texts if item.text == "214")

    model = import_architectural_pdf(
        CAD_GEOMETRY_TEXT_FIXTURE,
        source_id="fixture:cad-export-geometry-plus-text",
    )

    validate_model(model)
    assert len(model.walls) == 4
    assert len(model.spaces) == 1
    space = model.spaces[0]
    assert space.name == "214"
    assert space.usage is None
    assert space.attributes["pdf_architecture"]["recognition"] == (
        "geometric_parallel_wall_closed_loop"
    )
    assert space.attributes["pdf_architecture"]["label_confidence"] == pytest.approx(
        0.88
    )
    assert space.attributes["pdf_architecture"]["label_source_element_id"] == (
        room_observation.element_id
    )
    assert any(
        provenance.source_element_id == room_observation.element_id
        and "text position inside closed wall loop" in provenance.method
        for provenance in space.provenance
    )
    assert "multiple_room_labels_in_enclosure" not in _ambiguity_codes(model)



def test_dense_room_label_fixture_selects_one_label_per_enclosure() -> None:
    assert not DENSE_LABEL_FIXTURE.with_suffix(".expected.json").exists()
    observations = extract_pdf(
        DENSE_LABEL_FIXTURE,
        source_id="fixture:dense-room-labels",
    )
    assert len(observations.pages) == 1
    page = observations.pages[0]
    extracted = {item.text: item for item in page.texts}
    assert extracted["OFFICE"].font_size_pt == pytest.approx(12.0)
    assert extracted["101"].font_size_pt == pytest.approx(11.0)
    assert {"10'-0\"", "KEYNOTE: 1", "8", "TYP"}.issubset(extracted)

    model = import_architectural_pdf(
        DENSE_LABEL_FIXTURE,
        source_id="fixture:dense-room-labels",
    )

    validate_model(model)
    assert len(model.spaces) == 3
    assert len(model.walls) == 12
    assert {space.name for space in model.spaces} == {
        "OFFICE 101",
        "STORAGE A102",
        "CONFERENCE 103",
    }
    assert all(space.name for space in model.spaces)
    assert "multiple_room_labels_in_enclosure" not in _ambiguity_codes(model)

    for space in model.spaces:
        label_provenance = next(
            provenance
            for provenance in space.provenance
            if "label_selection" in provenance.attributes
        )
        selection = label_provenance.attributes["label_selection"]
        assert selection["selection_method"] == "enclosure_room_label_ranking"
        assert selection["room_number_pattern"] is True
        assert len(selection["source_text_elements"]) == 2
        assert [item["text"] for item in selection["runner_ups"]] == ["TYP"]
        assert all(
            item["text"] not in {"10'-0\"", "KEYNOTE: 1", "8", "9", "10"}
            for item in selection["runner_ups"]
        )


def test_adjacent_room_label_pairing_never_crosses_enclosures() -> None:
    assert not ADJACENT_LABEL_PAIR_FIXTURE.with_suffix(".expected.json").exists()
    observations = extract_pdf(
        ADJACENT_LABEL_PAIR_FIXTURE,
        source_id="fixture:adjacent-room-label-pairs",
    )
    assert len(observations.pages) == 1
    page = observations.pages[0]
    extracted = {item.text: item for item in page.texts}
    assert {"OFFICE", "101", "STORAGE", "102"}.issubset(extracted)

    office = extracted["OFFICE"].center_pt
    room_101 = extracted["101"].center_pt
    storage = extracted["STORAGE"].center_pt
    room_102 = extracted["102"].center_pt
    assert abs(storage[1] - room_101[1]) < abs(office[1] - room_101[1])
    assert room_101[0] < 130 < room_102[0]

    model = import_architectural_pdf(
        ADJACENT_LABEL_PAIR_FIXTURE,
        source_id="fixture:adjacent-room-label-pairs",
    )

    validate_model(model)
    assert len(model.spaces) == 2
    assert {space.name for space in model.spaces} == {"OFFICE 101", "STORAGE 102"}
    assert "multiple_room_labels_in_enclosure" not in _ambiguity_codes(model)

    source_text_by_name = {}
    for space in model.spaces:
        source_text_by_name[space.name] = {
            next(
                item.text
                for item in page.texts
                if item.element_id == element_id
            )
            for element_id in space.attributes["pdf_architecture"][
                "label_source_element_ids"
            ]
        }

    assert source_text_by_name == {
        "OFFICE 101": {"OFFICE", "101"},
        "STORAGE 102": {"STORAGE", "102"},
    }


def test_room_label_ranking_marks_only_close_top_two_as_ambiguous() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=220,
        texts=(
            _text("title", "A52 FLOOR PLAN", 10, 190),
            _text("scale", "SCALE: 1:100", 10, 176),
            _text("level", "LEVEL: GROUND", 10, 162),
            _text("height", "LEVEL CEILING HEIGHT: 9'-0\"", 10, 148),
            _text("office", "OFFICE", 70, 70, width=40, height=10),
            _text("lobby", "LOBBY", 130, 70, width=40, height=10),
        ),
        rects=(
            PdfRectObservation(element_id="outer", bbox_pt=(20, 20, 220, 120)),
            PdfRectObservation(element_id="inner", bbox_pt=(24, 24, 216, 116)),
        ),
    )

    model = import_observations(_document(page, source_id="fixture:close-labels"))

    validate_model(model)
    assert len(model.spaces) == 1
    ambiguity = next(
        item
        for item in model.attributes["pdf_architecture"]["ambiguities"]
        if item["code"] == "multiple_room_labels_in_enclosure"
    )
    assert ambiguity["ranking_margin"] <= ambiguity["ambiguity_margin"]
    assert model.spaces[0].confidence <= 0.65
    selection = model.spaces[0].provenance[0].attributes["label_selection"]
    assert len(selection["runner_ups"]) == 1
    assert {model.spaces[0].name, selection["runner_ups"][0]["text"]} == {
        "OFFICE",
        "LOBBY",
    }


def test_geometric_space_identity_does_not_depend_on_room_label() -> None:
    source_id = "fixture:cad-room-label-identity"
    geometry_only = extract_pdf(CAD_GEOMETRY_FIXTURE, source_id=source_id)
    page = replace(
        geometry_only.pages[0],
        texts=(
            _text("identity:title", "A45 FLOOR PLAN", 8, 160),
            _text("identity:scale", "SCALE: 1:100", 8, 148),
            _text("identity:level", "LEVEL: GROUND", 8, 136),
        ),
    )
    unlabeled = import_observations(replace(geometry_only, pages=(page,)))
    labeled = import_architectural_pdf(
        CAD_GEOMETRY_TEXT_FIXTURE,
        source_id=source_id,
    )

    validate_model(unlabeled)
    validate_model(labeled)
    assert len(unlabeled.spaces) == len(labeled.spaces) == 1
    assert unlabeled.spaces[0].name is None
    assert labeled.spaces[0].name == "214"
    assert unlabeled.spaces[0].id == labeled.spaces[0].id
    assert {wall.id for wall in unlabeled.walls} == {wall.id for wall in labeled.walls}


@pytest.mark.parametrize("label", ("214", "ELEC"))
def test_room_labels_do_not_require_vocabulary_or_prefix(label: str) -> None:
    page = _ordinary_vector_fixture_page()
    texts = tuple(
        replace(item, text=label) if item.element_id == "ov:room" else item
        for item in page.texts
    )
    page = replace(
        page,
        texts=(
            *texts,
            _text("ov:dimension", "144″", 95, 48),
            _text("ov:prefixed-dimension", "ROOM: 144″", 95, 108),
            _text("ov:keynote", "KEYNOTE: 7", 95, 82),
            _text("ov:title-block", "DRAWING: A2.1", 95, 96),
        ),
    )

    model = import_observations(
        _document(page, source_id=f"fixture:room-label-position:{label.lower()}")
    )

    validate_model(model)
    assert len(model.spaces) == 1
    assert model.spaces[0].name == label
    assert model.spaces[0].usage is None
    assert model.spaces[0].attributes["pdf_architecture"][
        "label_confidence"
    ] == pytest.approx(0.88)
    assert "multiple_room_labels_in_enclosure" not in _ambiguity_codes(model)


def _write_noisy_room_source(path: Path) -> None:
    """Synthetic source PDF: one labelled room plus ordinary plan noise text.

    All wording is invented for this test: a labelled room with an adjacent
    room number, a note sentence, a numbered note entry, a dimension, a
    single letter, a sheet number, a bare scale ratio, and a stray two-digit
    number nowhere near any room name. An unlabelled ordinary-vector loop
    holds part of the noise so label noise cannot become room evidence there.
    """
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    commands = [
        "10 10 592 772 re S", "12 12 588 768 re S",
        "100 200 200 200 re S", "104 204 192 192 re S",
        "350 150 m 550 150 l S", "550 150 m 550 350 l S",
        "550 350 m 350 350 l S", "350 350 m 350 150 l S",
        "BT /F1 10 Tf 1 0 0 1 25 740 Tm (A108 FLOOR PLAN) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 25 722 Tm (SCALE: 1:100) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 25 704 Tm (LEVEL: GROUND) Tj ET",
        "BT /F1 12 Tf 1 0 0 1 168 330 Tm (ROOM: STUDIO) Tj ET",
        "BT /F1 12 Tf 1 0 0 1 175 312 Tm (210) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 120 370 Tm (EVERY PARTITION RUNS PAST GRID LINE M) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 120 352 Tm (3. PANEL SCHEDULE GOVERNS JOINT SEQUENCE) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 430 300 Tm (E5.2) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 470 270 Tm (1:50) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 430 240 Tm (2134 MM) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 470 210 Tm (S) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 320 600 Tm (14) Tj ET",
    ]
    stream = DecodedStreamObject()
    stream.set_data(("\n".join(commands) + "\n").encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)


def test_generated_plan_uses_only_the_real_room_label_candidate(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-noisy-room-plan.pdf"
    _write_noisy_room_source(source)
    assert not source.with_suffix(".expected.json").exists()
    noise_texts = {
        "EVERY PARTITION RUNS PAST GRID LINE M",
        "3. PANEL SCHEDULE GOVERNS JOINT SEQUENCE",
        "E5.2",
        "1:50",
        "2134 MM",
        "S",
        "14",
    }

    observations = extract_pdf(source, source_id="fixture:noisy-room-plan")
    extracted = {item.text for item in observations.pages[0].texts}
    assert noise_texts.issubset(extracted)

    model = import_observations(
        observations, options=ImportOptions(default_wall_height_m=3.0)
    )

    validate_model(model)
    assert len(model.spaces) == 1
    assert len(model.walls) == 4
    assert model.spaces[0].name == "STUDIO 210"
    page = observations.pages[0]
    source_text_by_id = {item.element_id: item.text for item in page.texts}
    assert {
        source_text_by_id[element_id]
        for element_id in model.spaces[0].attributes["pdf_architecture"][
            "label_source_element_ids"
        ]
    } == {"ROOM: STUDIO", "210"}

    rejections = [
        item
        for item in model.attributes["pdf_architecture"]["ambiguities"]
        if item["code"] == "room_label_candidates_rejected"
    ]
    assert len(rejections) == 1
    assert rejections[0]["rejected_counts"] == {
        "bare_number": 1,
        "dimension_string": 1,
        "note_number_prefix": 1,
        "scale_string": 1,
        "sentence_note": 1,
        "sheet_number": 1,
        "single_character": 1,
        "title_block_string": 3,
    }

    for item in model.attributes["pdf_architecture"]["ambiguities"]:
        assert item.get("room_anchor") not in noise_texts
    assert "ordinary_vector_enclosure_unresolved" not in _ambiguity_codes(model)

    rerun = import_observations(
        extract_pdf(source, source_id="fixture:noisy-room-plan"),
        options=ImportOptions(default_wall_height_m=3.0),
    )
    assert rerun.to_json() == model.to_json()


def test_room_label_candidate_matrix_rejects_noise_and_keeps_room_names() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=330,
        height_pt=220,
        texts=(
            _text("m:title", "A108 FLOOR PLAN", 10, 190),
            _text("m:studio", "ROOM: STUDIO", 20, 160),
            _text("m:num", "214", 30, 140),
            _text("m:prefixed", "(E) LOBBY", 120, 160),
            _text("m:a102", "A102", 120, 140),
            _text("m:pair", "12", 125, 140),
            _text("m:stray", "14", 240, 140),
            _text("m:dim", "24'-6\"", 240, 160),
            _text("m:mmdim", "2100", 240, 120),
            _text("m:sheet", "E5.2", 20, 120),
            _text("m:sheet2", "C4.7", 20, 100),
            _text("m:scale", "1:50", 120, 100),
            _text("m:scale2", "1/4\" = 1'-0\"", 240, 100),
            _text("m:note1", "3. COORDINATE RECESSED FIXTURES WITH THE REFLECTED PLAN", 20, 80),
            _text("m:note2", "COORDINATE ALL RECESSED FIXTURES WITH THE REFLECTED PLAN.", 20, 60),
            _text("m:letter", "S", 120, 60),
            _text("m:letter2", "Q", 240, 60),
            _text("m:digit", "7", 240, 40),
        ),
    )

    assert {label.name for label in _room_labels(page)} == {
        "STUDIO",
        "214",
        "(E) LOBBY",
        "A102",
        "12",
    }
    assert _room_label_rejection_reason("24'-6\"") == "dimension_string"
    assert _room_label_rejection_reason("2100") == "dimension_string"
    assert _room_label_rejection_reason("E5.2") == "sheet_number"
    assert _room_label_rejection_reason("C4.7") == "sheet_number"
    assert _room_label_rejection_reason("1:50") == "scale_string"
    assert _room_label_rejection_reason(
        "3. COORDINATE RECESSED FIXTURES WITH THE REFLECTED PLAN"
    ) == "note_number_prefix"
    assert _room_label_rejection_reason(
        "COORDINATE ALL RECESSED FIXTURES WITH THE REFLECTED PLAN."
    ) == "sentence_note"
    assert _room_label_rejection_reason(
        "EVERY PARTITION RUNS PAST GRID LINE M WITHOUT EXCEPTION"
    ) == "sentence_note"
    assert _room_label_rejection_reason("S") == "single_character"
    assert _room_label_rejection_reason("1 /") == "dimension_string"
    assert _room_label_rejection_reason("/ 2") == "dimension_string"
    assert _room_label_rejection_reason("' -") == "dimension_string"
    assert _room_label_rejection_reason(". 00") == "dimension_string"
    assert _room_label_rejection_reason("1 0") == "dimension_string"
    assert _room_label_rejection_reason("Dimension Plan") == "title_block_string"
    assert _room_label_rejection_reason("Revisions") == "title_block_string"
    assert _room_label_rejection_reason("As indicated") == "title_block_string"
    assert _room_label_rejection_reason("FOR CONSTRUCTION") == "title_block_string"
    assert _room_label_rejection_reason("05/12/2024") == "title_block_string"
    assert _room_label_rejection_reason("CONFIDENTIAL DRAWING") == "title_block_string"
    assert _room_label_rejection_reason("STUDIO") is None
    assert _room_label_rejection_reason("(E) LOBBY") is None
    assert _room_label_rejection_reason("214") is None
    assert _room_label_rejection_reason("A102") is None


def test_cad_derived_untagged_wall_faces_emit_closed_space_with_low_confidence_height() -> None:
    page = _cad_derived_wall_face_page()
    assert page.lines
    assert all(line.native_id is None for line in page.lines)

    model = import_observations(
        _document(page, source_id="fixture:cad-derived-wall-faces")
    )

    validate_model(model)
    assert len(model.levels) == 1
    assert len(model.walls) == 4
    assert len(model.spaces) == 1
    assert model.spaces[0].name is None
    assert model.spaces[0].attributes["pdf_architecture"]["recognition"] == (
        "geometric_parallel_wall_closed_loop"
    )
    assert model.levels[0].height_m == pytest.approx(2.7432)
    assert model.levels[0].confidence == pytest.approx(0.45)
    assert all(wall.height_m == pytest.approx(2.7432) for wall in model.walls)
    assert all(wall.confidence <= 0.45 for wall in model.walls)
    assert model.spaces[0].confidence <= 0.45
    assert all(
        wall.attributes["pdf_architecture"]["recognition"]
        == "geometric_parallel_wall_faces"
        for wall in model.walls
    )
    assert "level_height_default_assumed" in _ambiguity_codes(model)
    page_meta = model.attributes["pdf_architecture"]["pages"][0]
    assert page_meta["status"] == "geometry_imported"
    assert page_meta["resolved_wall_count"] == 4
    assert page_meta["resolved_room_count"] == 1
    assert page_meta["geometric_wall_loop_count"] == 1


def test_cad_derived_wall_ids_and_serialization_are_order_independent() -> None:
    page = _cad_derived_wall_face_page()
    baseline = import_observations(
        _document(page, source_id="fixture:cad-derived-wall-faces")
    )
    reordered = import_observations(
        _document(
            replace(page, lines=tuple(reversed(page.lines))),
            source_id="fixture:cad-derived-wall-faces",
        )
    )

    validate_model(baseline)
    validate_model(reordered)
    assert baseline.to_json() == reordered.to_json()
    assert {wall.id for wall in baseline.walls} == {wall.id for wall in reordered.walls}
    assert {space.id for space in baseline.spaces} == {space.id for space in reordered.spaces}


def test_cad_derived_geometric_pairing_fails_closed_on_ambiguous_parallel_face() -> None:
    page = _cad_derived_wall_face_page()
    ambiguous = _line("cad:south-face-c", (40.0, 48.0), (240.0, 48.0))
    page = replace(page, lines=(*page.lines, ambiguous))

    model = import_observations(
        _document(page, source_id="fixture:cad-derived-wall-faces-ambiguous")
    )

    validate_model(model)
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    # The extra south face ties the middle south run, so the closed loop is
    # gone, no space is claimed, and the south faces have no accepted pair.
    assert diagnostics["ambiguous_best_run_count"] >= 1
    assert diagnostics["accepted_pair_count"] == 3
    assert not model.spaces
    # Fail closed stays local: the east and west walls run right through the
    # tied run's neighborhood (its ambiguity radius), so neither is promoted
    # on the tie's behalf...
    assert diagnostics["partial_ambiguity_suppressed_count"] == 2
    assert diagnostics["suppressed_partial_pair_count"] == 2
    # ...but the north wall, 90 pt (3.2 m) away across the rectangle, is
    # independent unambiguous evidence and is still emitted as a partial.
    assert diagnostics["partial_pair_count"] == 1
    assert len(model.walls) == 1
    north = model.walls[0]
    assert north.attributes["pdf_architecture"]["recognition"] == (
        "geometric_parallel_wall_face_partial"
    )
    assert north.attributes["pdf_architecture"]["junction_supported"] is True
    assert model.attributes["pdf_architecture"]["pages"][0]["status"] == (
        "geometry_imported"
    )


def test_cad_derived_wall_geometry_uses_explicit_level_height_when_present() -> None:
    page = _cad_derived_wall_face_page()
    page = replace(
        page,
        texts=(
            *page.texts,
            _text("cad:height", "LEVEL CEILING HEIGHT: 10'-0\"", 10, 148),
        ),
    )

    model = import_observations(
        _document(page, source_id="fixture:cad-derived-wall-faces-explicit-height")
    )

    validate_model(model)
    assert len(model.walls) == 4
    assert len(model.spaces) == 1
    assert model.levels[0].height_m == pytest.approx(3.048)
    assert all(wall.height_m == pytest.approx(3.048) for wall in model.walls)
    assert "level_height_default_assumed" not in _ambiguity_codes(model)


def test_pdf_text_extraction_splits_widely_separated_same_row_annotations() -> None:
    class FakePage:
        height = 200.0

        @staticmethod
        def extract_words(**_kwargs):
            return [
                {"text": "BEDROOM", "x0": 10.0, "x1": 55.0, "top": 20.0, "bottom": 30.0},
                {"text": "1", "x0": 58.0, "x1": 63.0, "top": 20.0, "bottom": 30.0},
                {"text": "D-12", "x0": 140.0, "x1": 165.0, "top": 20.0, "bottom": 30.0},
            ]

    observations = _group_words(FakePage(), 1)

    assert [item.text for item in observations] == ["BEDROOM 1", "D-12"]
    bedroom = observations[0]

    class WithUnrelatedFarWord(FakePage):
        @staticmethod
        def extract_words(**_kwargs):
            return FakePage.extract_words() + [
                {"text": "A-5.2", "x0": 220.0, "x1": 250.0, "top": 20.0, "bottom": 30.0},
            ]

    edited = _group_words(WithUnrelatedFarWord(), 1)
    assert edited[0].text == "BEDROOM 1"
    assert edited[0].element_id == bedroom.element_id

def test_synthetic_pdf_matches_known_answer_and_canonical_contract() -> None:
    pdf_path = FIXTURE_DIR / "simple-floor-plan.pdf"
    expected = json.loads((FIXTURE_DIR / "simple-floor-plan.expected.json").read_text(encoding="utf-8"))

    observations = extract_pdf(pdf_path, source_id="fixture:simple-floor-plan")
    assert len(observations.pages) == 1
    assert classify_page(observations.pages[0]).kind == "architectural_plan"

    model = import_architectural_pdf(pdf_path, source_id="fixture:simple-floor-plan")
    validate_model(model)
    assert model.to_dict() == expected
    assert len(model.levels) == 1
    assert len(model.spaces) == 1
    assert len(model.walls) == 4
    assert len(model.slabs) == 1
    assert len(model.ceilings) == 1
    assert len(model.openings) == 1
    assert not model.electrical_devices
    assert not model.electrical_equipment
    assert model.openings[0].host_id in {wall.id for wall in model.walls}
    assert model.spaces[0].name == "GARAGE"
    assert model.levels[0].height_m is None
    assert model.spaces[0].height_m == pytest.approx(2.7432)
    assert model.spaces[0].confidence == pytest.approx(0.9)
    assert {round(wall.thickness_m, 3) for wall in model.walls} == {0.14}


def test_repeatability_and_stable_semantic_identity_survive_geometry_change() -> None:
    first = import_observations(_document(_plan_page()), options=ImportOptions())
    second = import_observations(_document(_plan_page()), options=ImportOptions())
    moved = import_observations(
        _document(_plan_page(dx=12.0), digest="b" * 64),
        options=ImportOptions(),
    )

    assert first.to_json() == second.to_json()
    assert {item.id for item in first.levels} == {item.id for item in moved.levels}
    assert {item.id for item in first.spaces} == {item.id for item in moved.spaces}
    assert {item.id for item in first.walls} == {item.id for item in moved.walls}
    assert first.spaces[0].footprint != moved.spaces[0].footprint


def test_single_ordinary_vector_loop_promotes_only_a_2d_space() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=220,
        texts=(
            _text("title", "A1.1 FLOOR PLAN", 10, 180),
            _text("scale", "SCALE: 1:100", 10, 165),
            _text("room", "ROOM: GARAGE", 80, 70),
        ),
        lines=_loop_lines("single", (40.0, 35.0, 220.0, 125.0)),
    )

    model = import_observations(_document(page))

    assert len(model.spaces) == 1
    assert model.spaces[0].name == "GARAGE"
    assert not model.walls
    assert model.spaces[0].attributes["pdf_architecture"]["recognition"] == (
        "ordinary_vector_single_loop_space"
    )
    assert "wall_thickness_unresolved" in _ambiguity_codes(model)


@pytest.mark.parametrize(
    "partial_lines",
    (
        (
            _line("partial:south", (45.0, 39.0), (215.0, 39.0)),
        ),
        (
            _line("partial:south", (45.0, 39.0), (215.0, 39.0)),
            _line("partial:west", (44.0, 40.0), (44.0, 120.0)),
        ),
    ),
    ids=("one-sided-partial-pair", "two-sided-partial-pair"),
)
def test_single_ordinary_vector_loop_with_partial_paired_wall_evidence_fails_closed(
    partial_lines: tuple[PdfLineObservation, ...],
) -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=220,
        texts=(
            _text("title", "A1.1 FLOOR PLAN", 10, 180),
            _text("scale", "SCALE: 1:100", 10, 165),
            _text("room", "ROOM: GARAGE", 80, 70),
        ),
        lines=(
            *_loop_lines("single", (40.0, 35.0, 220.0, 125.0)),
            *partial_lines,
        ),
    )

    model = import_observations(_document(page))

    validate_model(model)
    assert not model.spaces
    assert not model.walls
    assert not model.slabs
    assert not model.ceilings
    assert "ordinary_vector_enclosure_unresolved" in _ambiguity_codes(model)
    assert "architectural_geometry_unrecognized" in _ambiguity_codes(model)


@pytest.mark.parametrize(
    ("height_text", "default_wall_height_m"),
    (
        ("LEVEL CEILING HEIGHT: 9'-0\"", None),
        (None, 2.4),
    ),
    ids=("explicit-level-height", "default-wall-height"),
)
def test_single_ordinary_vector_loop_remains_2d_with_height_and_slab_inputs(
    height_text: str | None,
    default_wall_height_m: float | None,
) -> None:
    texts = [
        _text("title", "A1.1 FLOOR PLAN", 10, 180),
        _text("scale", "SCALE: 1:100", 10, 165),
        _text("room", "ROOM: GARAGE", 80, 70),
        _text("slab", "FLOOR SLAB THICKNESS: 4\"", 10, 145),
    ]
    if height_text is not None:
        texts.append(_text("height", height_text, 10, 130))

    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=220,
        texts=tuple(texts),
        lines=_loop_lines("single", (40.0, 35.0, 220.0, 125.0)),
    )

    model = import_observations(
        _document(page),
        options=ImportOptions(default_wall_height_m=default_wall_height_m),
    )

    validate_model(model)
    assert len(model.spaces) == 1
    assert model.spaces[0].height_m is None
    assert not model.walls
    assert not model.slabs
    assert not model.ceilings
    assert model.spaces[0].attributes["pdf_architecture"]["recognition"] == (
        "ordinary_vector_single_loop_space"
    )
    assert "wall_thickness_unresolved" in _ambiguity_codes(model)


def test_competing_single_ordinary_vector_loops_stay_unresolved() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=220,
        texts=(
            _text("title", "A1.1 FLOOR PLAN", 10, 180),
            _text("scale", "SCALE: 1:100", 10, 165),
            _text("room", "ROOM: GARAGE", 100, 80),
        ),
        lines=(
            *_loop_lines("outer", (30.0, 25.0, 240.0, 145.0)),
            *_loop_lines("inner", (45.0, 40.0, 225.0, 130.0)),
        ),
    )

    model = import_observations(_document(page))

    assert not model.spaces
    assert "ordinary_vector_enclosure_unresolved" in _ambiguity_codes(model)


def test_conflicting_scale_is_preserved_as_ambiguity_not_fabricated_geometry() -> None:
    page = _plan_page(scales=("SCALE: 1/4\" = 1'-0\"", "SCALE: 1/8\" = 1'-0\""))
    model = import_observations(_document(page))

    assert len(model.levels) == 1
    assert not model.spaces
    assert not model.walls
    assert "scale_conflict" in _ambiguity_codes(model)
    assert model.attributes["pdf_architecture"]["pages"][0]["status"] == "skipped_unresolved_scale_or_registration"


def test_missing_height_keeps_space_but_does_not_invent_3d_walls_or_ceiling() -> None:
    model = import_observations(_document(_plan_page(include_height=False)))

    assert len(model.spaces) == 1
    assert model.spaces[0].height_m is None
    assert not model.walls
    assert not model.ceilings
    assert "wall_height_unresolved" in _ambiguity_codes(model)


def test_two_point_registration_controls_scale_rotation_and_translation() -> None:
    page = _plan_page()
    hint = RegistrationHint(
        page_number=1,
        source_a_pt=(0.0, 0.0),
        source_b_pt=(72.0, 0.0),
        model_a_m=(10.0, 20.0),
        model_b_m=(10.0, 22.54),
    )
    model = import_observations(_document(page), options=ImportOptions(registrations=(hint,)))

    assert len(model.spaces) == 1
    first_point = model.spaces[0].footprint.points[0]
    one_hundred_scale = 100 * 0.0254 / 72
    assert first_point.x == pytest.approx(10.0 - 24.0 * one_hundred_scale, abs=1e-9)
    assert first_point.y == pytest.approx(20.0 + 24.0 * one_hundred_scale, abs=1e-9)
    page_meta = model.attributes["pdf_architecture"]["pages"][0]
    assert page_meta["registration_rotation_radians"] == pytest.approx(math.pi / 2)
    assert page_meta["scale_meters_per_point"] == pytest.approx(one_hundred_scale)


def test_empty_architectural_page_does_not_claim_geometry_or_own_shared_frame() -> None:
    empty = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=220,
        texts=(
            _text("p1:title", "A1.0 FLOOR PLAN", 10, 180),
            _text("p1:scale", "SCALE: 1:100", 10, 165),
            _text("p1:level", "LEVEL: GROUND", 10, 140),
            _text("p1:elev", "ELEVATION: 0'-0\"", 10, 128),
        ),
    )
    second = _plan_page(page_number=2, room_name="STORAGE")

    model = import_observations(_document(empty, second))

    assert len(model.spaces) == 1
    pages = model.attributes["pdf_architecture"]["pages"]
    assert pages[0]["status"] == "no_supported_geometry_recognized"
    assert pages[1]["status"] == "geometry_imported"
    assert "architectural_geometry_unrecognized" in _ambiguity_codes(model)
    assert "registration_unresolved" not in _ambiguity_codes(model)


def test_additional_plan_page_requires_explicit_registration() -> None:
    first = _plan_page(page_number=1, room_name="OFFICE")
    second = _plan_page(page_number=2, room_name="STORAGE", dx=20)
    document = _document(first, second)

    unresolved = import_observations(document)
    assert len(unresolved.spaces) == 1
    assert "registration_unresolved" in _ambiguity_codes(unresolved)

    mpp = 100 * 0.0254 / 72
    hint = RegistrationHint(
        page_number=2,
        source_a_pt=(0, 0),
        source_b_pt=(72, 0),
        model_a_m=(8, 0),
        model_b_m=(8 + 72 * mpp, 0),
    )
    resolved = import_observations(document, options=ImportOptions(registrations=(hint,)))
    assert {space.name for space in resolved.spaces} == {"OFFICE", "STORAGE"}
    assert "registration_unresolved" not in _ambiguity_codes(resolved)


def test_electrical_sheet_is_classified_but_never_interpreted_by_architecture_lane() -> None:
    architectural = _plan_page(page_number=1)
    electrical = PdfPageObservation(
        page_number=2,
        width_pt=300,
        height_pt=220,
        texts=(
            _text("e-title", "E1.1 ELECTRICAL POWER PLAN", 10, 180),
            _text("e-panel", "PANEL SCHEDULE LP", 10, 160),
        ),
    )
    model = import_observations(_document(architectural, electrical))

    page_meta = model.attributes["pdf_architecture"]["pages"]
    assert page_meta[1]["classification"] == "electrical"
    assert page_meta[1]["status"] == "ignored_non_architectural_plan"
    assert not model.electrical_devices
    assert not model.electrical_equipment


def test_registration_scale_conflict_is_explicit_and_blocks_page_geometry() -> None:
    page = _plan_page()
    # Printed scale is 1:100, but these controls imply 1:50.
    hint = RegistrationHint(
        page_number=1,
        source_a_pt=(0, 0),
        source_b_pt=(72, 0),
        model_a_m=(0, 0),
        model_b_m=(1.27, 0),
    )
    model = import_observations(_document(page), options=ImportOptions(registrations=(hint,)))

    assert not model.spaces
    assert "scale_registration_conflict" in _ambiguity_codes(model)


def test_not_to_scale_sheet_can_be_resolved_only_with_explicit_scale_override() -> None:
    from oabm.importers.pdf_architecture import ScaleOverride

    page = _plan_page(scales=("NOT TO SCALE",))
    unresolved = import_observations(_document(page))
    assert not unresolved.spaces
    assert "scale_unresolved" in _ambiguity_codes(unresolved)

    one_hundred_scale = 100 * 0.0254 / 72
    resolved = import_observations(
        _document(page),
        options=ImportOptions(
            scale_overrides=(
                ScaleOverride(page_number=1, meters_per_point=one_hundred_scale),
            )
        ),
    )
    assert len(resolved.spaces) == 1
    assert resolved.attributes["pdf_architecture"]["pages"][0]["scale_method"] == "explicit scale override"


def test_repeated_room_identity_on_registered_page_is_explicitly_not_replaced() -> None:
    first = _plan_page(page_number=1, room_name="OFFICE")
    second = _plan_page(page_number=2, room_name="OFFICE", dx=20)
    mpp = 100 * 0.0254 / 72
    hint = RegistrationHint(
        page_number=2,
        source_a_pt=(0, 0),
        source_b_pt=(72, 0),
        model_a_m=(8, 0),
        model_b_m=(8 + 72 * mpp, 0),
    )
    model = import_observations(
        _document(first, second),
        options=ImportOptions(registrations=(hint,)),
    )

    assert len(model.spaces) == 1
    assert len(model.walls) == 4
    assert "duplicate_room_identity_across_pages" in _ambiguity_codes(model)
    validate_model(model)



def test_later_explicit_elevation_upgrades_local_datum_and_prior_geometry() -> None:
    first = _plan_page(page_number=1, room_name="OFFICE")
    first = replace(
        first,
        texts=tuple(item for item in first.texts if "ELEVATION" not in item.text.upper()),
    )
    second = _plan_page(page_number=2, room_name="STORAGE", dx=20)
    second = replace(
        second,
        texts=tuple(
            replace(item, text="ELEVATION: 10'-0\"") if item.element_id == "p2:elev" else item
            for item in second.texts
        ),
    )
    mpp = 100 * 0.0254 / 72
    hint = RegistrationHint(
        page_number=2,
        source_a_pt=(0, 0),
        source_b_pt=(72, 0),
        model_a_m=(8, 0),
        model_b_m=(8 + 72 * mpp, 0),
    )

    model = import_observations(
        _document(first, second),
        options=ImportOptions(registrations=(hint,)),
    )

    level = model.levels[0]
    assert level.elevation_m == pytest.approx(3.048)
    assert "level_elevation_reconciled" in _ambiguity_codes(model)
    assert [
        provenance.page
        for provenance in level.provenance
        if provenance.attributes.get("field") == "elevation_m"
    ] == [2]
    elevation_provenance = next(
        provenance
        for provenance in level.provenance
        if provenance.attributes.get("field") == "elevation_m"
    )
    assert elevation_provenance.source_element_id == "p2:elev"
    assert elevation_provenance.attributes["source_text"] == "ELEVATION: 10'-0\""
    assert {space.name for space in model.spaces} == {"OFFICE", "STORAGE"}
    assert all(
        point.z == pytest.approx(3.048)
        for space in model.spaces
        for point in space.footprint.points
    )
    validate_model(model)


def test_later_explicit_level_height_upgrades_default_and_prior_geometry() -> None:
    first = _plan_page(page_number=1, room_name="OFFICE", include_height=False)
    second = _plan_page(page_number=2, room_name="STORAGE", dx=20)
    second = replace(
        second,
        texts=tuple(
            replace(item, text="LEVEL CEILING HEIGHT: 10'-0\"")
            if item.element_id == "p2:height"
            else item
            for item in second.texts
        ),
    )
    mpp = 100 * 0.0254 / 72
    hint = RegistrationHint(
        page_number=2,
        source_a_pt=(0, 0),
        source_b_pt=(72, 0),
        model_a_m=(8, 0),
        model_b_m=(8 + 72 * mpp, 0),
    )

    model = import_observations(
        _document(first, second),
        options=ImportOptions(
            registrations=(hint,),
            default_wall_height_m=2.4,
        ),
    )

    level = model.levels[0]
    assert level.height_m == pytest.approx(3.048)
    assert "level_height_reconciled" in _ambiguity_codes(model)
    height_provenance = next(
        provenance
        for provenance in level.provenance
        if provenance.attributes.get("field") == "height_m"
    )
    assert height_provenance.page == 2
    assert height_provenance.source_element_id == "p2:height"
    assert height_provenance.attributes["source_text"] == "LEVEL CEILING HEIGHT: 10'-0\""
    assert len(model.walls) == 8
    assert all(wall.height_m == pytest.approx(3.048) for wall in model.walls)
    assert all(space.height_m == pytest.approx(3.048) for space in model.spaces)
    validate_model(model)


def test_conflicting_explicit_level_elevations_are_not_silently_collapsed() -> None:
    first = _plan_page(page_number=1, room_name="OFFICE")
    second = _plan_page(page_number=2, room_name="STORAGE", dx=20)
    second = replace(
        second,
        texts=tuple(
            replace(item, text="ELEVATION: 10'-0\"") if item.element_id == "p2:elev" else item
            for item in second.texts
        ),
    )

    model = import_observations(_document(first, second))

    assert model.levels[0].elevation_m == pytest.approx(0.0)
    assert model.levels[0].confidence == pytest.approx(0.5)
    assert "level_elevation_conflict" in _ambiguity_codes(model)
    conflict = next(
        item
        for item in model.attributes["pdf_architecture"]["ambiguities"]
        if item["code"] == "level_elevation_conflict"
    )
    assert conflict["existing_page"] == 1
    assert conflict["conflicting_page"] == 2
    assert conflict["existing_value_m"] == pytest.approx(0.0)
    assert conflict["conflicting_value_m"] == pytest.approx(3.048)
    assert conflict["existing_source_text"] == "ELEVATION: 0'-0\""
    assert conflict["conflicting_source_text"] == "ELEVATION: 10'-0\""
    assert conflict["existing_source_element_id"] == "p1:elev"
    assert conflict["conflicting_source_element_id"] == "p2:elev"
    assert {space.name for space in model.spaces} == {"OFFICE"}
    assert model.attributes["pdf_architecture"]["pages"][1]["status"] == "skipped_unresolved_level"
    validate_model(model)


def test_level_override_updates_already_seen_level_and_all_geometry() -> None:
    first = _plan_page(page_number=1, room_name="OFFICE")
    second = _plan_page(page_number=2, room_name="STORAGE", dx=20)
    mpp = 100 * 0.0254 / 72
    hint = RegistrationHint(
        page_number=2,
        source_a_pt=(0, 0),
        source_b_pt=(72, 0),
        model_a_m=(8, 0),
        model_b_m=(8 + 72 * mpp, 0),
    )
    override = LevelOverride(
        page_number=2,
        elevation_m=3.0,
        height_m=3.2,
        note="review regression override",
    )

    model = import_observations(
        _document(first, second),
        options=ImportOptions(
            registrations=(hint,),
            level_overrides=(override,),
        ),
    )

    level = model.levels[0]
    assert level.elevation_m == pytest.approx(3.0)
    assert level.height_m == pytest.approx(3.2)
    assert "level_elevation_reconciled" in _ambiguity_codes(model)
    assert [provenance.page for provenance in level.provenance] == [2, 2, 2]
    height_override_evidence = [
        provenance for provenance in level.provenance
        if provenance.derivation == "user" and provenance.scope_paths == ("height_m",)
    ]
    assert len(height_override_evidence) == 1
    assert height_override_evidence[0].attributes["supplied_value_m"] == pytest.approx(3.2)
    assert {
        provenance.attributes.get("field")
        for provenance in level.provenance
    } == {"elevation_m", "height_m"}
    assert all(
        point.z == pytest.approx(3.0)
        for space in model.spaces
        for point in space.footprint.points
    )
    assert all(wall.height_m == pytest.approx(3.2) for wall in model.walls)
    assert {
        round(ceiling.footprint.points[0].z, 6)
        for ceiling in model.ceilings
    } == {6.2}
    validate_model(model)


def test_room_specific_ceiling_heights_stay_scoped_to_their_rooms() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=220,
        texts=(
            _text("title", "A1.1 FLOOR PLAN", 10, 180),
            _text("scale", "SCALE: 1:100", 10, 165),
            _text("level", "LEVEL: GROUND", 10, 150),
            _text("elev", "ELEVATION: 0'-0\"", 10, 136),
            _text("office-room", "ROOM: OFFICE", 40, 60),
            _text("office-height", "CEILING HEIGHT: 9'-0\"", 45, 90),
            _text("lobby-room", "ROOM: LOBBY", 170, 60),
            _text("lobby-height", "CEILING HEIGHT: 12'-0\"", 175, 90),
        ),
        rects=(
            PdfRectObservation(element_id="office-outer", bbox_pt=(20, 20, 130, 120)),
            PdfRectObservation(element_id="office-inner", bbox_pt=(24, 24, 126, 116)),
            PdfRectObservation(element_id="lobby-outer", bbox_pt=(150, 20, 260, 120)),
            PdfRectObservation(element_id="lobby-inner", bbox_pt=(154, 24, 256, 116)),
        ),
    )

    model = import_observations(_document(page))

    assert model.levels[0].height_m is None
    spaces = {space.name: space for space in model.spaces}
    assert spaces["OFFICE"].height_m == pytest.approx(2.7432)
    assert spaces["LOBBY"].height_m == pytest.approx(3.6576)
    assert spaces["OFFICE"].confidence == pytest.approx(0.9)
    assert spaces["LOBBY"].confidence == pytest.approx(0.9)
    assert any(
        provenance.source_element_id == "office-height"
        and "room-scoped" in provenance.method
        for provenance in spaces["OFFICE"].provenance
    )
    assert any(
        provenance.source_element_id == "lobby-height"
        and "room-scoped" in provenance.method
        for provenance in spaces["LOBBY"].provenance
    )

    wall_heights = {
        anchor: {wall.height_m for wall in model.walls if wall.attributes["pdf_architecture"]["room_anchor"] == anchor}
        for anchor in ("office", "lobby")
    }
    assert sorted(wall_heights["office"]) == pytest.approx([2.7432])
    assert sorted(wall_heights["lobby"]) == pytest.approx([3.6576])
    assert sorted(
        ceiling.footprint.points[0].z
        for ceiling in model.ceilings
    ) == pytest.approx([2.7432, 3.6576])
    assert sorted({wall.confidence for wall in model.walls}) == pytest.approx([0.9])
    assert sorted({ceiling.confidence for ceiling in model.ceilings}) == pytest.approx([0.85])
    assert {
        provenance.source_element_id
        for ceiling in model.ceilings
        for provenance in ceiling.provenance
        if provenance.attributes.get("scope") == "room"
    } == {"office-height", "lobby-height"}
    assert "level_height_conflict" not in _ambiguity_codes(model)
    assert "ceiling_height_scope_unresolved" not in _ambiguity_codes(model)
    validate_model(model)



def test_conflicting_room_heights_do_not_fall_back_to_global_level_height() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=300,
        height_pt=220,
        texts=(
            _text("title", "A1.1 FLOOR PLAN", 10, 190),
            _text("scale", "SCALE: 1:100", 10, 176),
            _text("level", "LEVEL: GROUND", 10, 162),
            _text("elev", "ELEVATION: 0'-0\"", 10, 148),
            _text("global-height", "LEVEL CEILING HEIGHT: 11'-0\"", 10, 134),
            _text("office-room", "ROOM: OFFICE", 70, 55),
            _text("office-height-a", "CEILING HEIGHT: 9'-0\"", 70, 80),
            _text("office-height-b", "CEILING HEIGHT: 10'-0\"", 70, 95),
        ),
        rects=(
            PdfRectObservation(element_id="office-outer", bbox_pt=(20, 20, 220, 120)),
            PdfRectObservation(element_id="office-inner", bbox_pt=(24, 24, 216, 116)),
        ),
    )

    model = import_observations(_document(page))

    assert model.levels[0].height_m == pytest.approx(3.3528)
    assert len(model.spaces) == 1
    assert model.spaces[0].height_m is None
    assert not model.walls
    assert not model.ceilings
    assert "room_ceiling_height_conflict" in _ambiguity_codes(model)
    assert "wall_height_unresolved" in _ambiguity_codes(model)
    validate_model(model)


def test_unqualified_height_outside_rooms_is_not_promoted_to_level() -> None:
    page = PdfPageObservation(
        page_number=1,
        width_pt=320,
        height_pt=240,
        texts=(
            _text("title", "A1.1 FLOOR PLAN", 10, 205),
            _text("scale", "SCALE: 1:100", 10, 190),
            _text("level", "LEVEL: GROUND", 10, 175),
            _text("elev", "ELEVATION: 0'-0\"", 10, 160),
            _text("unqualified-height", "CEILING HEIGHT: 10'-0\"", 10, 145),
            _text("office-room", "ROOM: OFFICE", 45, 60),
            _text("lobby-room", "ROOM: LOBBY", 185, 60),
        ),
        rects=(
            PdfRectObservation(element_id="office-outer", bbox_pt=(20, 20, 130, 120)),
            PdfRectObservation(element_id="office-inner", bbox_pt=(24, 24, 126, 116)),
            PdfRectObservation(element_id="lobby-outer", bbox_pt=(160, 20, 270, 120)),
            PdfRectObservation(element_id="lobby-inner", bbox_pt=(164, 24, 266, 116)),
        ),
    )

    model = import_observations(_document(page))

    assert model.levels[0].height_m is None
    assert {space.name for space in model.spaces} == {"OFFICE", "LOBBY"}
    assert all(space.height_m is None for space in model.spaces)
    assert not model.walls
    assert not model.ceilings
    assert "ceiling_height_scope_unresolved" in _ambiguity_codes(model)
    validate_model(model)


def test_ordinary_vector_line_loops_emit_canonical_space_and_walls() -> None:
    page = _ordinary_vector_fixture_page()
    model = import_observations(
        _document(page, source_id="fixture:ordinary-vector-room")
    )

    validate_model(model)
    assert len(model.levels) == 1
    assert len(model.spaces) == 1
    assert len(model.walls) == 4
    assert len(model.ceilings) == 1
    assert not model.slabs
    assert model.spaces[0].name == "OFFICE"
    assert model.spaces[0].attributes["pdf_architecture"]["recognition"] == "ordinary_vector_line_loops"
    assert model.spaces[0].confidence == pytest.approx(0.86)
    assert all(wall.confidence == pytest.approx(0.86) for wall in model.walls)
    assert all(
        wall.attributes["pdf_architecture"]["recognition"] == "ordinary_vector_line_loops"
        for wall in model.walls
    )

    meters_per_point = 100 * 0.0254 / 72
    footprint = model.spaces[0].footprint.points
    expected_points = (
        (24 * meters_per_point, 24 * meters_per_point, 0.0),
        (216 * meters_per_point, 24 * meters_per_point, 0.0),
        (216 * meters_per_point, 116 * meters_per_point, 0.0),
        (24 * meters_per_point, 116 * meters_per_point, 0.0),
    )
    for point, expected in zip(footprint, expected_points, strict=True):
        assert point.x == pytest.approx(expected[0])
        assert point.y == pytest.approx(expected[1])
        assert point.z == pytest.approx(expected[2])
    assert all(
        wall.thickness_m == pytest.approx(4 * meters_per_point)
        for wall in model.walls
    )
    assert all(wall.height_m == pytest.approx(2.7432) for wall in model.walls)
    assert model.coordinate_system.length_unit == "m"

    space_provenance = model.spaces[0].provenance[0]
    assert "ordinary vector" in space_provenance.method
    assert space_provenance.source_element_id == "ov:room"
    assert space_provenance.attributes["outer_boundary_elements"] == [
        "ov:outer-east",
        "ov:outer-north",
        "ov:outer-south",
        "ov:outer-west",
    ]
    assert space_provenance.attributes["inner_boundary_elements"] == [
        "ov:inner-east",
        "ov:inner-north",
        "ov:inner-south",
        "ov:inner-west",
    ]
    page_meta = model.attributes["pdf_architecture"]["pages"][0]
    assert page_meta["status"] == "geometry_imported"
    assert page_meta["ordinary_vector_enclosure_count"] == 1
    assert "architectural_geometry_unrecognized" not in _ambiguity_codes(model)


def test_ordinary_vector_ids_and_output_do_not_depend_on_extraction_order() -> None:
    page = _ordinary_vector_fixture_page()
    baseline = import_observations(
        _document(page, source_id="fixture:ordinary-vector-room")
    )
    reordered = import_observations(
        _document(
            replace(page, lines=tuple(reversed(page.lines))),
            source_id="fixture:ordinary-vector-room",
        )
    )
    assert baseline.to_json() == reordered.to_json()

    unrelated = _line("ov:unrelated", (245, 80), (270, 80))
    edited = import_observations(
        _document(
            replace(page, lines=(unrelated, *page.lines)),
            source_id="fixture:ordinary-vector-room",
            digest="b" * 64,
        )
    )
    assert {item.id for item in baseline.spaces} == {item.id for item in edited.spaces}
    assert {item.id for item in baseline.walls} == {item.id for item in edited.walls}
    assert {item.id for item in baseline.ceilings} == {item.id for item in edited.ceilings}
    validate_model(edited)


def test_open_ordinary_vector_enclosure_fails_closed() -> None:
    page = _ordinary_vector_fixture_page()
    page = replace(
        page,
        lines=tuple(
            line
            for line in page.lines
            if line.element_id != "ov:inner-north"
        ),
    )

    model = import_observations(
        _document(page, source_id="fixture:ordinary-vector-open")
    )

    validate_model(model)
    assert not model.spaces
    assert not model.walls
    assert not model.ceilings
    assert "ordinary_vector_enclosure_unresolved" in _ambiguity_codes(model)
    assert "architectural_geometry_unrecognized" in _ambiguity_codes(model)
    assert (
        model.attributes["pdf_architecture"]["pages"][0]["status"]
        == "no_supported_geometry_recognized"
    )


def test_multiple_ordinary_vector_enclosures_are_explicitly_ambiguous() -> None:
    page = _ordinary_vector_fixture_page()
    second_shell = (
        *_loop_lines("ov:outer-2", (40, 35, 200, 105)),
        *_loop_lines("ov:inner-2", (44, 39, 196, 101)),
    )
    page = replace(page, lines=(*page.lines, *second_shell))

    model = import_observations(
        _document(page, source_id="fixture:ordinary-vector-ambiguous")
    )

    validate_model(model)
    assert not model.spaces
    assert not model.walls
    assert not model.ceilings
    assert "ordinary_vector_enclosure_ambiguous" in _ambiguity_codes(model)
    ambiguity = next(
        item
        for item in model.attributes["pdf_architecture"]["ambiguities"]
        if item["code"] == "ordinary_vector_enclosure_ambiguous"
    )
    assert ambiguity["room_anchor"] == "office"
    assert len(ambiguity["source_boundaries"]) == 2
    assert (
        model.attributes["pdf_architecture"]["pages"][0]["status"]
        == "no_supported_geometry_recognized"
    )


# --- wall corners and jamb returns are not dimension markers -----------------

_QUARTER_INCH_SCALE_MPP = 0.0254 / 72 * 48  # 1/4" = 1'-0" plan
_JR_TRANSFORM = _Transform2D(
    meters_per_point=_QUARTER_INCH_SCALE_MPP,
    rotation_radians=0.0,
    tx_m=0.0,
    ty_m=0.0,
    method="test",
    confidence=1.0,
)


def _jamb_return_wall_lines() -> list[PdfLineObservation]:
    """One 20 ft synthetic wall, two 3 ft door gaps, 5.5 in faces.

    1/4" = 1'-0" geometry in PDF points, so 1 world inch = 1.5 pt. Each face
    piece ends in a jamb return (or end cap) whose endpoint coincides with the
    face endpoint - an L joint, not a dimension marker.

    An 18 in pier also grows outward from the upper face at every segment
    end, the way a plan draws piers between doors. Piers are junction
    evidence: 5.5 in jamb returns sit below the pair stage's 12 in
    eligible-run floor (a pre-existing threshold this regression does not
    move), so without them the partial-wall gate would reject every piece
    for reasons the dimension-marker fix cannot reach.
    """
    thickness_pt = 5.5 * 1.5
    pier_length_pt = 18.0 * 1.5
    lower_y = 100.0
    upper_y = lower_y + thickness_pt
    x_start, x_end = 100.0, 460.0  # 20 ft = 360 pt
    gaps = ((180.0, 234.0), (326.0, 380.0))  # two 3 ft door gaps = 54 pt
    edges = [x_start, *(x for gap in gaps for x in gap), x_end]
    lines: list[PdfLineObservation] = []
    for side, y in (("l", lower_y), ("u", upper_y)):
        for index in range(0, len(edges), 2):
            lines.append(
                PdfLineObservation(
                    element_id=f"jr:face-{side}{index // 2}",
                    start_pt=(edges[index], y),
                    end_pt=(edges[index + 1], y),
                    source_layers=("A-WALL",),
                )
            )
    for index, x in enumerate(edges):
        role = "jamb" if 0 < index < len(edges) - 1 else "cap"
        lines.append(
            PdfLineObservation(
                element_id=f"jr:{role}-{index}",
                start_pt=(x, lower_y),
                end_pt=(x, upper_y),
                source_layers=("A-WALL",),
            )
        )
        lines.append(
            PdfLineObservation(
                element_id=f"jr:pier-{index}",
                start_pt=(x, upper_y),
                end_pt=(x, upper_y + pier_length_pt),
                source_layers=("A-WALL",),
            )
        )
    return lines


def test_wall_corners_and_jamb_returns_are_not_dimension_markers() -> None:
    lines = _jamb_return_wall_lines()
    face_ids = {
        f"jr:face-{side}{index}" for side in ("l", "u") for index in range(3)
    }

    result, exempt_count = _dimension_marker_evidence_ids(lines, _JR_TRANSFORM)

    assert result.isdisjoint(face_ids)
    # The jamb returns, caps, and piers survive with the faces: none of the
    # wall geometry is thrown out as dimension evidence.
    assert result == set()
    # Lower faces see one exempt L joint per end (jamb/cap); upper faces see
    # two per end (jamb/cap plus the pier that grows from their shared
    # endpoint). Piers are too far from the lower faces to be candidates.
    assert exempt_count == 18


def test_dimension_ticks_and_extension_lines_stay_dimension_evidence() -> None:
    # 10 ft dimension string at 1/4" = 1'-0" (1 world inch = 1.5 pt): 45-degree
    # ticks centred on both ends, extension lines crossing each end with a
    # 2 in overshoot.
    line = _line("dim:line", (100.0, 100.0), (280.0, 100.0))
    tick_offset = 6.0  # half diagonal of an ~5.7 in tick
    lines = [
        line,
        _line("dim:tick-a", (100.0 - tick_offset, 100.0 - tick_offset), (100.0 + tick_offset, 100.0 + tick_offset)),
        _line("dim:tick-b", (280.0 - tick_offset, 100.0 - tick_offset), (280.0 + tick_offset, 100.0 + tick_offset)),
        _line("dim:ext-a", (100.0, 97.0), (100.0, 109.0)),
        _line("dim:ext-b", (280.0, 97.0), (280.0, 109.0)),
    ]

    result, exempt_count = _dimension_marker_evidence_ids(lines, _JR_TRANSFORM)

    assert result == {
        "dim:line",
        "dim:tick-a",
        "dim:tick-b",
        "dim:ext-a",
        "dim:ext-b",
    }
    # Ticks and extension lines never end on the dimension line, so nothing
    # is exempted.
    assert exempt_count == 0


def test_arrowhead_v_pairs_stay_dimension_evidence() -> None:
    # Same string with an arrowhead V at each end instead of ticks: both
    # strokes of each V end ON the dimension-line end (the tip), which the
    # corner exemption must not swallow.
    stroke_length_pt = 6.0  # 4 in arrowhead stroke
    stroke_dx = stroke_length_pt * math.cos(math.radians(30.0))
    stroke_dy = stroke_length_pt * math.sin(math.radians(30.0))
    lines = [
        _line("ar:line", (100.0, 100.0), (280.0, 100.0)),
        _line("ar:ext-a", (100.0, 97.0), (100.0, 109.0)),
        _line("ar:ext-b", (280.0, 97.0), (280.0, 109.0)),
        _line("ar:head-a1", (100.0, 100.0), (100.0 + stroke_dx, 100.0 + stroke_dy)),
        _line("ar:head-a2", (100.0, 100.0), (100.0 + stroke_dx, 100.0 - stroke_dy)),
        _line("ar:head-b1", (280.0, 100.0), (280.0 - stroke_dx, 100.0 + stroke_dy)),
        _line("ar:head-b2", (280.0, 100.0), (280.0 - stroke_dx, 100.0 - stroke_dy)),
    ]

    result, exempt_count = _dimension_marker_evidence_ids(lines, _JR_TRANSFORM)

    assert result == {
        "ar:line",
        "ar:ext-a",
        "ar:ext-b",
        "ar:head-a1",
        "ar:head-a2",
        "ar:head-b1",
        "ar:head-b2",
    }
    # Mirrored V strokes are hits, not exemptions.
    assert exempt_count == 0


def test_wall_with_door_jamb_returns_reaches_walls() -> None:
    lines = _jamb_return_wall_lines()
    page = PdfPageObservation(
        page_number=1,
        width_pt=600,
        height_pt=400,
        texts=(
            _text("jr:title", "A201 FLOOR PLAN", 10, 380),
            _text("jr:level", "LEVEL: 1", 10, 366),
            _text("jr:elev", "ELEVATION: 0'-0\"", 10, 354),
        ),
        lines=tuple(lines),
    )
    options = ImportOptions(
        scale_overrides=(ScaleOverride(1, _QUARTER_INCH_SCALE_MPP),),
        level_overrides=(
            LevelOverride(
                page_number=1,
                elevation_m=0.0,
                height_m=2.7,
                note="synthetic jamb-return regression override",
            ),
        ),
    )
    document = _document(page, source_id="fixture:jamb-return-wall")

    model = import_observations(document, options=options)

    validate_model(model)
    # Before the fix the middle face pieces, with a jamb return at both ends,
    # were rejected as dimension evidence along with the jambs themselves.
    assert len(model.walls) == 3
    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["dimension_evidence_rejected_count"] == 0
    assert diagnostics["dimension_marker_corner_exempt_count"] == 18

    replay = import_observations(document, options=options)
    assert replay.to_json() == model.to_json()


# --- AutoCAD SHX annotation text ---------------------------------------------

_SHX_TITLE_RAW_RECT = (40.0, 232.0, 60.0, 372.0)
_SHX_TITLE_BLOCK_RAW_RECT = (30.0, 32.0, 50.0, 192.0)
# Displayed /Rect of the drawing-title annotation, by page /Rotate. The raw
# rectangle is fixed; only the display transform changes the answer.
_SHX_TITLE_DISPLAYED_BBOX = {
    0: (40.0, 232.0, 60.0, 372.0),
    90: (232.0, 552.0, 372.0, 572.0),
    270: (420.0, 40.0, 560.0, 60.0),  # under the drawing on a rotated sheet
}


def _write_shx_title_source(
    path: Path,
    *,
    rotation: int = 270,
    author: str = "AutoCAD SHX Text",
    hidden: bool = False,
) -> None:
    """Synthetic AutoCAD-style sheet whose titles exist only as SHX annotations.

    The wall rectangle and the scale string are real content; no real text
    contains "PLAN", so without the annotation pass the page cannot classify
    as a floor plan.
    """
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    wall_group = DictionaryObject({
        NameObject("/Type"): NameObject("/OCG"),
        NameObject("/Name"): TextStringObject("A-WALL"),
    })
    wall_ref = writer._add_object(wall_group)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
        NameObject("/Properties"): DictionaryObject({NameObject("/WALL"): wall_ref}),
    })
    writer._root_object[NameObject("/OCProperties")] = DictionaryObject({
        NameObject("/OCGs"): ArrayObject([wall_ref]),
        NameObject("/D"): DictionaryObject({NameObject("/BaseState"): NameObject("/ON")}),
    })
    page[NameObject("/Rotate")] = NumberObject(rotation)
    commands = [
        "BT /F1 10 Tf 1 0 0 1 100 700 Tm (SCALE: 1/4\" = 1'-0\") Tj ET",
        "/OC /WALL BDC",
        "100 100 m 300 100 l S", "100 104 m 300 104 l S",
        "100 100 m 100 500 l S", "104 100 m 104 500 l S",
        "100 500 m 300 500 l S", "100 496 m 300 496 l S",
        "300 100 m 300 500 l S", "296 100 m 296 500 l S",
        "EMC",
    ]
    stream = DecodedStreamObject()
    stream.set_data(("\n".join(commands) + "\n").encode())
    page[NameObject("/Contents")] = writer._add_object(stream)

    for rect, contents in (
        (_SHX_TITLE_RAW_RECT, "FIRST FLOOR PLAN"),
        (_SHX_TITLE_BLOCK_RAW_RECT, "PROPOSED FLOOR PLAN"),
    ):
        annotation = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/T"): TextStringObject(author),
            NameObject("/Contents"): TextStringObject(contents),
            NameObject("/Rect"): ArrayObject([FloatObject(value) for value in rect]),
        })
        if hidden:
            annotation[NameObject("/F")] = NumberObject(2)
        reference = writer._add_object(annotation)
        if "/Annots" in page:
            page["/Annots"].append(reference)
        else:
            page[NameObject("/Annots")] = ArrayObject([reference])
    with path.open("wb") as handle:
        writer.write(handle)


def _shx_text_observations(page_observations) -> tuple:
    return tuple(
        item
        for item in page_observations.texts
        if item.native_id is not None and item.native_id.endswith(":shx")
    )


@pytest.mark.parametrize("rotation", (0, 90, 270))
def test_shx_annotation_titles_map_into_displayed_space(tmp_path: Path, rotation: int) -> None:
    source = tmp_path / f"synthetic-shx-titles-rot{rotation}.pdf"
    _write_shx_title_source(source, rotation=rotation)
    assert not source.with_suffix(".expected.json").exists()

    first = extract_pdf(source, source_id="fixture:shx-titles")
    second = extract_pdf(source, source_id="fixture:shx-titles")

    titles = [
        item
        for item in _shx_text_observations(first.pages[0])
        if item.text == "FIRST FLOOR PLAN"
    ]
    assert len(titles) == 1
    assert titles[0].bbox_pt == pytest.approx(
        _SHX_TITLE_DISPLAYED_BBOX[rotation],
        abs=1e-6,
    )
    # Determinism: element ids and geometry are stable across extractions.
    assert [
        (item.element_id, item.text, item.bbox_pt)
        for item in _shx_text_observations(first.pages[0])
    ] == [
        (item.element_id, item.text, item.bbox_pt)
        for item in _shx_text_observations(second.pages[0])
    ]


def test_shx_annotation_titles_classify_sheet_and_name_level(tmp_path: Path) -> None:
    source = tmp_path / "synthetic-shx-titles-plan.pdf"
    _write_shx_title_source(source, rotation=270)
    extracted = extract_pdf(source, source_id="fixture:shx-titles-plan")
    page = extracted.pages[0]

    # The annotation rect maps under the drawing in displayed space, which
    # only the /Rotate 270 mapping can produce.
    titles = [
        item
        for item in _shx_text_observations(page)
        if item.text == "FIRST FLOOR PLAN"
    ]
    assert len(titles) == 1
    assert titles[0].bbox_pt == pytest.approx((420.0, 40.0, 560.0, 60.0), abs=1e-6)

    assert classify_page(page).kind == "architectural_plan"
    assert drawing_level_names(page) == ("First Floor",)

    model = import_observations(extracted)
    validate_model(model)
    assert any(level.name == "First Floor" for level in model.levels)


@pytest.mark.parametrize("author_hidden", (("Some Reviewer", False), ("AutoCAD SHX Text", True)))
def test_non_shx_or_hidden_annotations_are_not_drawing_text(
    tmp_path: Path,
    author_hidden: tuple[str, bool],
) -> None:
    author, hidden = author_hidden
    source = tmp_path / f"synthetic-shx-ignored-{hidden}.pdf"
    _write_shx_title_source(source, rotation=0, author=author, hidden=hidden)

    extracted = extract_pdf(source, source_id="fixture:shx-ignored")
    page = extracted.pages[0]

    assert _shx_text_observations(page) == ()
    # Without the SHX titles the page never classifies as a floor plan.
    assert classify_page(page).kind == "other"


def _write_line_art_source(
    path: Path,
    segments: tuple[tuple[tuple[float, float], tuple[float, float]], ...],
) -> None:
    """Synthetic CAD-like source PDF made only of straight line segments."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    commands = [
        "BT /F1 10 Tf 1 0 0 1 25 740 Tm (A310 FLOOR PLAN) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 25 722 Tm (SCALE: 1:100) Tj ET",
        "BT /F1 10 Tf 1 0 0 1 25 708 Tm (LEVEL: GROUND) Tj ET",
    ]
    for (start_x, start_y), (end_x, end_y) in segments:
        commands.append(
            f"{start_x:.3f} {start_y:.3f} m {end_x:.3f} {end_y:.3f} l S"
        )
    stream = DecodedStreamObject()
    stream.set_data(("\n".join(commands) + "\n").encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)


def _orthogonal_room_segments() -> tuple[tuple[tuple[float, float], tuple[float, float]], ...]:
    thickness_pt = 0.15 / (100.0 * 0.0254 / 72.0)
    return (
        ((40.0, 40.0), (300.0, 40.0)),
        ((300.0, 40.0), (300.0, 200.0)),
        ((300.0, 200.0), (40.0, 200.0)),
        ((40.0, 200.0), (40.0, 40.0)),
        ((40.0 + thickness_pt, 40.0 + thickness_pt), (300.0 - thickness_pt, 40.0 + thickness_pt)),
        ((300.0 - thickness_pt, 40.0 + thickness_pt), (300.0 - thickness_pt, 200.0 - thickness_pt)),
        ((300.0 - thickness_pt, 200.0 - thickness_pt), (40.0 + thickness_pt, 200.0 - thickness_pt)),
        ((40.0 + thickness_pt, 200.0 - thickness_pt), (40.0 + thickness_pt, 40.0 + thickness_pt)),
    )


def test_diagonal_hatch_family_is_not_wall_faces_but_room_loop_is(tmp_path: Path) -> None:
    meters_per_point = 100.0 * 0.0254 / 72.0
    thickness_pt = 0.15 / meters_per_point
    step_pt = thickness_pt * math.sqrt(2.0)
    lengths = (120.0, 100.0, 110.0, 95.0, 105.0, 115.0, 90.0, 100.0)
    hatch = tuple(
        (
            (40.0 + thickness_pt + index * step_pt, 40.0 + thickness_pt),
            (
                40.0 + thickness_pt + index * step_pt + length * math.sqrt(0.5),
                40.0 + thickness_pt + length * math.sqrt(0.5),
            ),
        )
        for index, length in enumerate(lengths)
    )
    source = tmp_path / "synthetic-room-diagonal-hatch.pdf"
    _write_line_art_source(source, _orthogonal_room_segments() + hatch)

    model = import_observations(extract_pdf(source, source_id="fixture:room-diagonal-hatch"))
    validate_model(model)

    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["hatch_family_line_count"] == 8
    assert diagnostics["hatch_family_excluded_line_count"] == 8
    assert diagnostics["accepted_pair_count"] == 4
    assert len(model.walls) == 4
    assert all(
        _wall_is_horizontal(wall) or _wall_is_vertical(wall)
        for wall in model.walls
    )


def test_hatch_family_import_is_deterministic(tmp_path: Path) -> None:
    lengths = (120.0, 100.0, 110.0, 95.0, 105.0, 115.0, 90.0, 100.0)
    meters_per_point = 100.0 * 0.0254 / 72.0
    step_pt = (0.15 / meters_per_point) * math.sqrt(2.0)
    hatch = tuple(
        (
            (40.0 + 0.15 / meters_per_point + index * step_pt, 40.0 + 0.15 / meters_per_point),
            (
                40.0 + 0.15 / meters_per_point + index * step_pt + length * math.sqrt(0.5),
                40.0 + 0.15 / meters_per_point + length * math.sqrt(0.5),
            ),
        )
        for index, length in enumerate(lengths)
    )
    segments = _orthogonal_room_segments() + hatch
    source = tmp_path / "synthetic-room-diagonal-hatch.pdf"
    _write_line_art_source(source, segments)

    first = import_observations(extract_pdf(source, source_id="fixture:hatch-determinism"))
    second = import_observations(extract_pdf(source, source_id="fixture:hatch-determinism"))

    assert first.to_json() == second.to_json()
    assert "_ambiguous_run_segments" not in first.to_json()


def test_real_diagonal_wall_with_two_faces_is_kept(tmp_path: Path) -> None:
    meters_per_point = 100.0 * 0.0254 / 72.0
    thickness_pt = 0.15 / meters_per_point
    offset_x = thickness_pt * math.sqrt(0.5)
    face_a = ((100.0, 100.0), (150.0, 150.0))
    face_b = ((100.0 + offset_x, 100.0 - offset_x), (150.0 + offset_x, 150.0 - offset_x))
    jamb = ((151.5, 148.5), (151.5, 180.0))
    source = tmp_path / "synthetic-diagonal-wall.pdf"
    _write_line_art_source(source, (face_a, face_b, jamb))

    model = import_observations(extract_pdf(source, source_id="fixture:diagonal-wall"))
    validate_model(model)

    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["hatch_family_line_count"] == 0
    assert diagnostics["hatch_family_excluded_line_count"] == 0
    assert len(model.walls) == 1
    assert model.walls[0].thickness_m == pytest.approx(0.15, rel=1e-3)
    assert not _wall_is_horizontal(model.walls[0])
    assert not _wall_is_vertical(model.walls[0])


def test_wall_with_single_parallel_neighbor_line_is_kept(tmp_path: Path) -> None:
    meters_per_point = 100.0 * 0.0254 / 72.0
    thickness_pt = 0.15 / meters_per_point
    neighbor_offset_pt = 0.30 / meters_per_point
    segments = (
        ((40.0, 40.0), (180.0, 40.0)),
        ((40.0, 40.0 + thickness_pt), (180.0, 40.0 + thickness_pt)),
        ((40.0, 40.0 + thickness_pt / 2.0), (40.0, 70.0)),
        ((55.0, 40.0 + thickness_pt + neighbor_offset_pt), (150.0, 40.0 + thickness_pt + neighbor_offset_pt)),
    )
    source = tmp_path / "synthetic-wall-single-neighbor.pdf"
    _write_line_art_source(source, segments)

    model = import_observations(extract_pdf(source, source_id="fixture:wall-single-neighbor"))
    validate_model(model)

    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["hatch_family_line_count"] == 0
    assert diagnostics["hatch_family_excluded_line_count"] == 0
    assert diagnostics["accepted_pair_count"] == 1
    assert len(model.walls) == 1
    assert _wall_is_horizontal(model.walls[0])
    assert model.walls[0].thickness_m == pytest.approx(0.15, rel=1e-3)


def test_wall_face_inside_hatch_family_keeps_real_partner(tmp_path: Path) -> None:
    meters_per_point = 100.0 * 0.0254 / 72.0
    thickness_pt = 0.15 / meters_per_point
    pitch_pt = 0.20 / meters_per_point
    hatch = tuple(
        (
            (60.0, 40.0 + thickness_pt + (index + 1) * pitch_pt),
            (60.0 + length, 40.0 + thickness_pt + (index + 1) * pitch_pt),
        )
        for index, length in enumerate((140.0, 110.0, 135.0, 100.0, 130.0, 105.0))
    )
    segments = (
        ((40.0, 40.0), (260.0, 40.0)),
        ((40.0, 40.0 + thickness_pt), (260.0, 40.0 + thickness_pt)),
        ((40.0, 40.0 + thickness_pt / 2.0), (40.0, 70.0)),
        *hatch,
    )
    source = tmp_path / "synthetic-wall-in-hatch-family.pdf"
    _write_line_art_source(source, segments)

    model = import_observations(extract_pdf(source, source_id="fixture:wall-in-hatch-family"))
    validate_model(model)

    diagnostics = model.attributes["pdf_architecture"]["pages"][0][
        "geometric_wall_pair_diagnostics"
    ]
    assert diagnostics["hatch_family_line_count"] == 7
    assert diagnostics["hatch_family_excluded_line_count"] == 6
    assert diagnostics["accepted_pair_count"] == 1
    assert len(model.walls) == 1
    assert _wall_is_horizontal(model.walls[0])
    assert model.walls[0].thickness_m == pytest.approx(0.15, rel=1e-3)


@pytest.mark.parametrize("font_size", [0.001, 0.05])
def test_non_display_cad_text_cannot_name_a_canonical_room(font_size):
    page = _plan_page(room_name="STORAGE")
    page = replace(page,texts=tuple(
        replace(t,font_size_pt=font_size) if t.element_id == "p1:room" else t
        for t in page.texts
    ))
    model = import_observations(_document(page))
    validate_model(model)
    assert not model.spaces
    rejections = [a for a in model.attributes["pdf_architecture"]["ambiguities"]
                  if a["code"] == "room_label_candidates_rejected"]
    assert any(a["rejected_counts"].get("non_display_text") == 1 for a in rejections)
    assert model.to_json() == import_observations(_document(page)).to_json()


@pytest.mark.parametrize("font_size", [None, 2.0, 8.0])
def test_visible_or_unknown_size_room_label_keeps_existing_behavior(font_size):
    page = _plan_page(room_name="STORAGE")
    page = replace(page,texts=tuple(
        replace(t,font_size_pt=font_size) if t.element_id == "p1:room" else t
        for t in page.texts
    ))
    model = import_observations(_document(page))
    validate_model(model)
    assert [s.name for s in model.spaces] == ["STORAGE"]


def test_long_regular_hatch_strokes_are_not_candidate_wall_faces():
    from oabm.importers.pdf_architecture.importer import _hatch_evidence_ids
    lines = [_line(f"long-hatch-{i}",(40,40+i*4),(640,640+i*4)) for i in range(7)]
    page = PdfPageObservation(1,800,800,lines=tuple(lines))
    transform = _Transform2D(.02,0,0,0,"synthetic scale",1)
    assert _hatch_evidence_ids(page,lines,transform,long_family_only=True) == {line.element_id for line in lines}


def test_long_irregular_parallel_strokes_do_not_satisfy_hatch_family_proof():
    from oabm.importers.pdf_architecture.importer import _hatch_evidence_ids
    lines = [_line(f"irregular-{i}",(40,40+y),(640,640+y)) for i,y in enumerate((0,5,19,42,83))]
    page = PdfPageObservation(1,800,800,lines=tuple(lines))
    transform = _Transform2D(.02,0,0,0,"synthetic scale",1)
    assert not _hatch_evidence_ids(page,lines,transform,long_family_only=True)


def test_dimension_rejection_cannot_hide_original_long_hatch_family(monkeypatch):
    from oabm.importers.pdf_architecture import importer as module
    lines = tuple(_line(f"field-{i}",(40,40+i*6),(640,640+i*6)) for i in range(8))
    page = PdfPageObservation(1,800,800,lines=lines)
    monkeypatch.setattr(module,"_dimension_evidence_ids",lambda *args: ({"field-2","field-4","field-6"},0))
    diagnostics = {}
    pairs = module._geometric_wall_face_pairs(page,_Transform2D(.02,0,0,0,"synthetic scale",1),ImportOptions(),diagnostics=diagnostics)
    assert not pairs
    assert diagnostics["hatch_family_line_count"] == 5


def test_dimension_marker_directions_are_computed_once_per_source_segment(monkeypatch):
    from oabm.importers.pdf_architecture import importer as module
    lines = [
        _line(f"long-{i}",(100,100+i),(150,100+i)) for i in range(40)
    ] + [
        _line(f"marker-{i}",(100+i,95),(100+i,105)) for i in range(40)
    ]
    original = module._line_record
    calls = []
    def tracked(line):
        calls.append(line.element_id)
        return original(line)
    monkeypatch.setattr(module,"_line_record",tracked)
    original_distance = module._source_point_to_segment_distance
    distances = []
    def tracked_distance(*args):
        distances.append(args)
        return original_distance(*args)
    monkeypatch.setattr(module,"_source_point_to_segment_distance",tracked_distance)
    transform = _Transform2D(.02,0,0,0,"synthetic",1)
    result = module._dimension_marker_evidence_ids(lines,transform)
    assert len(calls) <= len(lines)
    assert len(distances) <= 40 * 40 * 2
    calls.clear()
    distances.clear()
    assert module._dimension_marker_evidence_ids(list(reversed(lines)),transform) == result
    assert len(calls) <= len(lines)
    assert len(distances) <= 40 * 40 * 2


def test_room_label_rejection_handles_faux_bold_and_drawing_callouts() -> None:
    """Double-struck CAD faux-bold title headers and generic callouts are rejected."""
    from oabm.importers.pdf_architecture.importer import _room_label_rejection_reason

    for text in (
        "DDaattee",
        "DDeessccrriippttiioonn",
        "SShheeeett",
        "NORTH",
        "PLAN",
        "ARCHITECTURE",
        "NEW WALLS",
        "EXISTING WALLS",
        "V I F",
        "V.I.F.",
        "SAMPLE DESIGN LLC",
    ):
        assert _room_label_rejection_reason(text) == "title_block_string", text

    for room_name in ("OFFICE", "CORRIDOR", "BOOKKEEPING", "STAFF LOUNGE"):
        assert _room_label_rejection_reason(room_name) is None, room_name
