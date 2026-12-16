import json
import math
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from jsonschema import Draft202012Validator
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from oabm.importers.pdf_electrical import importer as pdf_electrical_importer
from oabm.importers.pdf_electrical import (
    POINT_TO_M,
    ElectricalInstanceHint,
    ElectricalPdfError,
    ElectricalPdfImporter,
    PdfElectricalDocument,
    PdfPageTransform,
    PdfSymbolObservation,
    PdfTextObservation,
    PdfVectorPathObservation,
    extract_pdf,
)
from oabm.model import BuildingModel, stable_id, validate_model

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "fixtures" / "pdf_electrical"
CAD_GEOMETRY_FIXTURE = ROOT / "fixtures" / "pdf_architecture" / "v1" / "cad-export-geometry-only.pdf"
LEGEND_SHAPE_FIXTURE = FIXTURE_DIR / "geometry-only-power-sheet-with-legend.pdf"
TWO_PAGE_LEGEND_LOCALITY_FIXTURE = FIXTURE_DIR / "two-page-sheet-local-legend.pdf"
EDGE_LEGEND_BLOCK_FIXTURE = FIXTURE_DIR / "geometry-only-power-sheet-edge-legend.pdf"
DENSE_LEGEND_BLOCK_FIXTURE = FIXTURE_DIR / "geometry-only-power-sheet-dense-legend.pdf"
SEPARATE_LEGEND_REFERENCE_FIXTURE = FIXTURE_DIR / "separate-sheet-explicit-legend-reference.pdf"
NOTES_COLUMN_LEGEND_FIXTURE = (
    FIXTURE_DIR / "geometry-only-power-sheet-notes-column-legend.pdf"
)
REAL_CAD_GLYPH_FIXTURE = (
    FIXTURE_DIR / "geometry-only-power-sheet-real-cad-glyphs.pdf"
)
CIRCUIT_HOMERUN_FIXTURE = (
    FIXTURE_DIR / "geometry-only-power-sheet-circuit-homeruns.pdf"
)
INNER_VIEW_BORDER_LEGEND_FIXTURE = (
    FIXTURE_DIR / "geometry-only-power-sheet-inner-view-border-legend.pdf"
)
INNER_VIEW_BORDER_ROTATED_LEGEND_FIXTURE = (
    FIXTURE_DIR / "geometry-only-power-sheet-inner-view-border-legend-rotate-270.pdf"
)
ROTATED_LEGEND_FIXTURES = (
    (
        "geometry-only-power-sheet-notes-column-legend",
        NOTES_COLUMN_LEGEND_FIXTURE,
    ),
    ("geometry-only-power-sheet-edge-legend", EDGE_LEGEND_BLOCK_FIXTURE),
    ("geometry-only-power-sheet-dense-legend", DENSE_LEGEND_BLOCK_FIXTURE),
)
SCHEMA_PATH = ROOT / "contracts" / "oabm-model-v1.schema.json"


def _load_fixture(name: str) -> PdfElectricalDocument:
    return PdfElectricalDocument.from_dict(
        json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
    )


def _schema_validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def _write_synthetic_pdf(
    path: Path,
    *,
    unrelated_prefix: bool = False,
    duplicate_vector_point: bool = False,
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)

    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)

    symbol = DecodedStreamObject()
    symbol.set_data(b"0 0 12 12 re S")
    symbol[NameObject("/Type")] = NameObject("/XObject")
    symbol[NameObject("/Subtype")] = NameObject("/Form")
    symbol[NameObject("/BBox")] = ArrayObject(
        [NumberObject(0), NumberObject(0), NumberObject(12), NumberObject(12)]
    )
    symbol_ref = writer._add_object(symbol)

    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
            NameObject("/XObject"): DictionaryObject({NameObject("/EVSE1"): symbol_ref}),
        }
    )

    content = DecodedStreamObject()
    unrelated = (
        b"BT /F1 7 Tf 1 0 0 1 500 750 Tm (GENERAL NOTE UNRELATED) Tj ET\n"
        b"0 0 5 5 re S\n"
        if unrelated_prefix
        else b""
    )
    vector_path = (
        b"72 700 m 72 700 l 200 500 l S\n"
        if duplicate_vector_point
        else b"72 700 m 200 500 l S\n"
    )
    content.set_data(
        unrelated
        + b"BT /F1 10 Tf 1 0 0 1 72 700 Tm (PANEL LP 120/240V 1PH) Tj ET\n"
        + b"BT /F1 9 Tf 1 0 0 1 205 505 Tm (EVSE-1 +48\\\" AFF WALL MTD) Tj ET\n"
        + b"BT /F1 8 Tf 1 0 0 1 72 650 Tm (PANEL LP CKT 12 -> EVSE-1 240V 2P) Tj ET\n"
        + vector_path
        + b"q 1 0 0 1 200 500 cm /EVSE1 Do Q\n"
    )
    page[NameObject("/Contents")] = writer._add_object(content)

    with path.open("wb") as handle:
        writer.write(handle)


def _write_generated_lighting_pdf(
    path: Path,
    *,
    mode: str = "full",
    page_rotation: int = 0,
    switch_legend: bool = True,
) -> None:
    if mode not in {"full", "room_only", "tagless_only", "unreadable_only"}:
        raise AssertionError(f"unsupported lighting fixture mode {mode}")
    if page_rotation not in {0, 90, 180, 270}:
        raise AssertionError("page_rotation must be a quarter turn")

    displayed_width = 1200.0
    displayed_height = 700.0
    if page_rotation in {90, 270}:
        source_width = displayed_height
        source_height = displayed_width
    else:
        source_width = displayed_width
        source_height = displayed_height

    writer = PdfWriter()
    page = writer.add_blank_page(width=source_width, height=source_height)
    if page_rotation:
        page[NameObject("/Rotate")] = NumberObject(page_rotation)

    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        }
    )

    def raw_point(x: float, y: float) -> tuple[float, float]:
        if page_rotation == 0:
            return x, y
        if page_rotation == 90:
            return source_width - y, x
        if page_rotation == 180:
            return source_width - x, source_height - y
        return y, source_height - x

    commands: list[str] = []

    def add_text(x: float, y: float, text: str, *, size: float = 8.0) -> None:
        raw_x, raw_y = raw_point(x, y)
        escaped = (
            text.replace("\\", "\\\\")
            .replace("(", "\\(")
            .replace(")", "\\)")
        )
        commands.append(
            f"BT /F1 {size:.3f} Tf 1 0 0 1 "
            f"{raw_x:.3f} {raw_y:.3f} Tm ({escaped}) Tj ET"
        )

    def add_polygon(
        x: float,
        y: float,
        points: tuple[tuple[float, float], ...],
        *,
        scale: float = 1.0,
        quarter_turn: int = 0,
        mirrored: bool = False,
    ) -> None:
        displayed_points: list[tuple[float, float]] = []
        for local_x, local_y in points:
            local_x *= scale
            local_y *= scale
            if mirrored:
                local_x = -local_x
            rotation = quarter_turn % 4
            if rotation == 1:
                local_x, local_y = -local_y, local_x
            elif rotation == 2:
                local_x, local_y = -local_x, -local_y
            elif rotation == 3:
                local_x, local_y = local_y, -local_x
            displayed_points.append((x + local_x, y + local_y))
        raw_points = [raw_point(px, py) for px, py in displayed_points]
        commands.append(
            " ".join(
                [
                    f"{raw_points[0][0]:.3f} {raw_points[0][1]:.3f} m",
                    *(
                        f"{raw_x:.3f} {raw_y:.3f} l"
                        for raw_x, raw_y in raw_points[1:]
                    ),
                    "h S",
                ]
            )
        )

    fixture_shape = (
        (-7.0, -5.0),
        (6.0, -5.0),
        (6.0, 1.0),
        (1.0, 1.0),
        (1.0, 6.0),
        (-7.0, 6.0),
    )
    f2_shape = (
        (0.0, -7.0),
        (7.0, 0.0),
        (0.0, 7.0),
        (-4.0, 2.0),
        (-7.0, 0.0),
        (-4.0, -2.0),
    )
    switch_shape = (
        (-5.0, -5.0),
        (5.0, -5.0),
        (0.0, 5.0),
    )

    # Distinct lighting legend: tag is the semantic identity. A, A1 and B
    # deliberately use the exact same prototype shape.
    add_text(760.0, 655.0, "LIGHTING FIXTURE LEGEND", size=11.0)
    for tag, y, shape in (
        ("A", 615.0, fixture_shape),
        ("A1", 585.0, fixture_shape),
        ("B", 555.0, fixture_shape),
        ("F2", 525.0, f2_shape),
    ):
        add_polygon(770.0, y, shape)
        add_text(792.0, y, tag, size=8.0)
    if switch_legend:
        # Switching codes are confirmed by their own legend rows, exactly like
        # fixture tags. All four deliberately share one triangle prototype, so
        # the code, not the shape, determines the switch type.
        for code, y, description in (
            ("S", 615.0, "SINGLE POLE SWITCH"),
            ("S3", 585.0, "3-WAY SWITCH"),
            ("SD", 555.0, "DIMMER SWITCH"),
            ("OS", 525.0, "OCCUPANCY SENSOR"),
        ):
            add_polygon(900.0, y, switch_shape)
            add_text(922.0, y, code, size=8.0)
            add_text(945.0, y, description, size=7.0)

    # Source-only fixture schedule. No expected-answer sidecar is created.
    add_text(620.0, 465.0, "LIGHTING FIXTURE SCHEDULE", size=11.0)
    for x, label in (
        (620.0, "TYPE"),
        (675.0, "DESCRIPTION"),
        (790.0, "LAMP"),
        (850.0, "WATTS"),
        (905.0, "MOUNTING"),
        (1000.0, "MANUFACTURER"),
    ):
        add_text(x, 445.0, label, size=7.0)
    schedule_rows = (
        ("A", "2X4 LED", "LED", "32W", "RECESSED", "ACME"),
        ("A1", "DOWNLIGHT", "LED", "12W", "RECESSED", "ACME"),
        ("B", "LINEAR LED", "LED", "24W", "SURFACE", "BETA"),
        ("F2", "WALL LIGHT", "LED", "18W", "WALL", "GAMMA"),
    )
    for row_index, row in enumerate(schedule_rows):
        y = 420.0 - row_index * 25.0
        for x, value in zip(
            (620.0, 675.0, 790.0, 850.0, 905.0, 1000.0),
            row,
        ):
            add_text(x, y, value, size=7.0)

    if mode == "full":
        # Scale / rotation / mirror variants, including two A instances and
        # A/B sharing the same prototype geometry.
        for x, y, tag, shape, scale, rotation, mirrored in (
            (120.0, 560.0, "A", fixture_shape, 1.0, 0, False),
            (280.0, 525.0, "A1", fixture_shape, 0.7, 1, False),
            (120.0, 455.0, "B", fixture_shape, 1.3, 2, True),
            (300.0, 410.0, "F2", f2_shape, 1.1, 3, True),
            (470.0, 550.0, "A", fixture_shape, 0.9, 3, False),
        ):
            add_polygon(
                x,
                y,
                shape,
                scale=scale,
                quarter_turn=rotation,
                mirrored=mirrored,
            )
            add_text(x + 18.0, y, tag, size=8.0)
        # Adjacent non-type text must not replace the readable fixture tag.
        add_text(155.0, 560.0, "R101", size=7.0)

        # One matching fixture has no tag, and another has two conflicting
        # readable tags. Neither is allowed to become a luminaire.
        add_polygon(300.0, 220.0, fixture_shape)
        add_polygon(500.0, 220.0, fixture_shape)
        add_text(518.0, 218.0, "A", size=8.0)
        add_text(518.0, 224.0, "B", size=8.0)

        # Legible switching codes. Classification comes from the exact code,
        # never from the triangle shape.
        for x, code in (
            (100.0, "S"),
            (220.0, "S3"),
            (340.0, "SD"),
            (460.0, "OS"),
        ):
            add_polygon(x, 310.0, switch_shape)
            add_text(x + 16.0, 310.0, code, size=8.0)

        # A room-name lookalike is schedule-known text but has no small fixture
        # glyph. The surrounding room box is deliberately too large to be a glyph.
        room_points = (
            (-90.0, -40.0),
            (90.0, -40.0),
            (90.0, 40.0),
            (-90.0, 40.0),
        )
        add_polygon(190.0, 110.0, room_points)
        add_text(180.0, 110.0, "A1", size=10.0)

    elif mode == "room_only":
        room_points = (
            (-90.0, -40.0),
            (90.0, -40.0),
            (90.0, 40.0),
            (-90.0, 40.0),
        )
        add_polygon(220.0, 260.0, room_points)
        add_text(210.0, 260.0, "A", size=11.0)

    elif mode == "tagless_only":
        add_polygon(220.0, 300.0, fixture_shape)

    elif mode == "unreadable_only":
        add_polygon(220.0, 300.0, fixture_shape)
        add_text(238.0, 300.0, "?", size=8.0)

    content = DecodedStreamObject()
    content.set_data(("\n".join(commands) + "\n").encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    with path.open("wb") as handle:
        writer.write(handle)


@pytest.mark.parametrize("page_rotation", (0, 90, 270))
def test_generated_lighting_sheet_reads_fixture_tags_schedule_and_switching(
    tmp_path: Path,
    page_rotation: int,
) -> None:
    pdf_path = tmp_path / f"generated-lighting-{page_rotation}.pdf"
    _write_generated_lighting_pdf(
        pdf_path,
        mode="full",
        page_rotation=page_rotation,
    )
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id=f"fixture:generated-lighting:{page_rotation}",
    )
    repeated = extract_pdf(
        pdf_path,
        source_id=f"fixture:generated-lighting:{page_rotation}",
    )
    assert extracted == repeated

    model = ElectricalPdfImporter().import_document(extracted)
    luminaires = [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    assert len(luminaires) == 5
    assert Counter(device.name for device in luminaires) == Counter(
        {"A": 2, "A1": 1, "B": 1, "F2": 1}
    )

    by_tag: dict[str, list] = {}
    for device in luminaires:
        assert device.name is not None
        by_tag.setdefault(device.name, []).append(device)
        lane = device.attributes["pdf_electrical"]
        assert lane["fixture_tag"] == device.name
        assert lane["lighting_recognition"]["tag_is_primary_type_evidence"] is True
        assert lane["lighting_recognition"]["shape_score"] is not None
        assert (
            lane["lighting_recognition"]["shape_score"]
            >= pdf_electrical_importer._LIGHTING_GLYPH_CONFIRM_SCORE
        )
        schedule = lane["fixture_schedule"]
        assert schedule["tag"] == device.name
        assert schedule["lamp"] == "LED"
        assert schedule["wattage_w"] > 0.0
        methods = {item.method for item in device.provenance}
        assert {
            "pdf-lighting-fixture-geometry",
            "pdf-lighting-fixture-tag",
            "pdf-lighting-legend-tag",
            "pdf-lighting-fixture-schedule",
        } <= methods

    # A and B intentionally use the same legend symbol. The readable letter
    # tag, not shape, determines fixture type.
    assert (
        by_tag["A"][0]
        .attributes["pdf_electrical"]["lighting_recognition"]["legend"][
            "prototype_geometry_key"
        ]
        != by_tag["B"][0]
        .attributes["pdf_electrical"]["lighting_recognition"]["legend"][
            "prototype_geometry_key"
        ]
    )
    assert (
        by_tag["A"][0]
        .attributes["pdf_electrical"]["lighting_recognition"]["shape_signature"]
        == by_tag["B"][0]
        .attributes["pdf_electrical"]["lighting_recognition"]["shape_signature"]
    )

    switches = [
        device
        for device in model.electrical_devices
        if device.attributes["pdf_electrical"].get("switch_type") is not None
    ]
    assert {
        device.attributes["pdf_electrical"]["switch_type"]
        for device in switches
    } == {"single_pole", "three_way", "dimmer", "occupancy_sensor"}
    assert {
        device.attributes["pdf_electrical"]["switch_code"]
        for device in switches
    } == {"S", "S3", "SD", "OS"}
    for device in switches:
        recognition = device.attributes["pdf_electrical"]["lighting_recognition"]
        assert recognition["shape_score"] == 1.0
        assert recognition["legend"]["prototype_geometry_key"]
        assert "pdf-lighting-legend-switch-code" in {
            item.method for item in device.provenance
        }

    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    reason_codes = {
        item.get("reason_code")
        for item in unresolved
        if item.get("kind") == "lighting_fixture"
    }
    assert "lighting_fixture_tag_missing" in reason_codes
    assert "lighting_fixture_tag_ambiguous" in reason_codes

    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["legend_type"] == "lighting"
    assert lighting["recognized_fixture_count"] == 5
    assert lighting["recognized_switch_count"] == 4
    assert lighting["unresolved_fixture_count"] == 2
    assert lighting["unresolved_switch_count"] == 0
    assert lighting["fixture_tags"] == ["A", "A1", "B", "F2"]
    assert lighting["legend_regions"][0]["method"] == "lighting-letter-tag-legend"
    assert lighting["fixture_schedules"][0]["row_count"] == 4

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


@pytest.mark.parametrize(
    ("mode", "expected_reason"),
    (
        ("room_only", None),
        ("tagless_only", "lighting_fixture_tag_missing"),
        ("unreadable_only", "lighting_fixture_tag_unreadable_or_unknown"),
    ),
)
def test_generated_lighting_negatives_fail_closed(
    tmp_path: Path,
    mode: str,
    expected_reason: str | None,
) -> None:
    pdf_path = tmp_path / f"generated-lighting-negative-{mode}.pdf"
    _write_generated_lighting_pdf(pdf_path, mode=mode)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id=f"fixture:generated-lighting-negative:{mode}",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    assert not [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    lighting_reasons = {
        item.get("reason_code")
        for item in unresolved
        if item.get("kind") == "lighting_fixture"
    }
    if expected_reason is None:
        assert not lighting_reasons
    else:
        assert expected_reason in lighting_reasons


def test_generated_lighting_sheet_public_before_after_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "generated-lighting-before-after.pdf"
    _write_generated_lighting_pdf(pdf_path, mode="full")
    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:generated-lighting-before-after",
    )

    after = ElectricalPdfImporter().import_document(extracted)

    def lighting_disabled(*_args, **_kwargs):
        return ({}, set(), set(), set(), [], {})

    monkeypatch.setattr(
        pdf_electrical_importer,
        "_recognize_lighting",
        lighting_disabled,
    )
    before = ElectricalPdfImporter().import_document(extracted)

    before_counts = (
        sum(
            device.device_type == "luminaire"
            for device in before.electrical_devices
        ),
        len(
            before.attributes["pdf_electrical"]["unresolved_observations"]
        ),
    )
    after_counts = (
        sum(
            device.device_type == "luminaire"
            for device in after.electrical_devices
        ),
        len(
            after.attributes["pdf_electrical"]["unresolved_observations"]
        ),
    )

    # Public generated-source control only. These are not private-pilot counts.
    assert before_counts == (0, 20)
    assert after_counts == (5, 2)


def test_lighting_fixture_ids_are_stable_across_extraction_order(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "generated-lighting-stable-id.pdf"
    _write_generated_lighting_pdf(pdf_path, mode="full")
    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:generated-lighting-stable-id",
    )
    reordered = PdfElectricalDocument(
        source_id=extracted.source_id,
        page_count=extracted.page_count,
        texts=tuple(reversed(extracted.texts)),
        symbols=tuple(reversed(extracted.symbols)),
        vectors=tuple(reversed(extracted.vectors)),
        page_provenance=extracted.page_provenance,
    )

    first = ElectricalPdfImporter().import_document(extracted)
    second = ElectricalPdfImporter().import_document(reordered)
    first_luminaires = sorted(
        device.id
        for device in first.electrical_devices
        if device.device_type == "luminaire"
    )
    second_luminaires = sorted(
        device.id
        for device in second.electrical_devices
        if device.device_type == "luminaire"
    )
    assert first_luminaires == second_luminaires
    assert first.to_json() == second.to_json()


_PROBE_FIXTURE_SHAPE = (
    (-7.0, -5.0),
    (6.0, -5.0),
    (6.0, 1.0),
    (1.0, 1.0),
    (1.0, 6.0),
    (-7.0, 6.0),
)
_PROBE_TRIANGLE = ((-5.0, -5.0), (5.0, -5.0), (0.0, 5.0))


def _probe_circle(radius: float) -> tuple[tuple[float, float], ...]:
    return tuple(
        (
            round(radius * math.cos(2.0 * math.pi * index / 24.0), 3),
            round(radius * math.sin(2.0 * math.pi * index / 24.0), 3),
        )
        for index in range(24)
    )


def _probe_text(x: float, y: float, text: str, *, size: float = 8.0) -> str:
    return f"BT /F1 {size:.3f} Tf 1 0 0 1 {x:.3f} {y:.3f} Tm ({text}) Tj ET"


def _probe_path(
    x: float,
    y: float,
    points: tuple[tuple[float, float], ...],
    *,
    closed: bool = True,
) -> str:
    return " ".join(
        [
            f"{x + points[0][0]:.3f} {y + points[0][1]:.3f} m",
            *(f"{x + px:.3f} {y + py:.3f} l" for px, py in points[1:]),
            "h S" if closed else "S",
        ]
    )


def _write_probe_pdf(path: Path, commands: list[str]) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=1200.0, height=700.0)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {NameObject("/F1"): writer._add_object(font)}
            ),
        }
    )
    content = DecodedStreamObject()
    content.set_data(("\n".join(commands) + "\n").encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    with path.open("wb") as handle:
        writer.write(handle)


def _probe_schedule_commands() -> list[str]:
    # A one-row fixture schedule makes the sheet a lighting sheet and puts A
    # in the known-tag set; it never draws a fixture symbol.
    return [
        _probe_text(620.0, 465.0, "LIGHTING FIXTURE SCHEDULE", size=11.0),
        _probe_text(620.0, 445.0, "TYPE", size=7.0),
        _probe_text(675.0, 445.0, "DESCRIPTION", size=7.0),
        _probe_text(620.0, 420.0, "A", size=7.0),
        _probe_text(675.0, 420.0, "DOWNLIGHT", size=7.0),
    ]


def _write_lighting_room_label_probe_pdf(
    path: Path,
    *,
    probe_shape: str,
    lighting_legend: bool,
) -> None:
    """PR #101 review probe: a schedule-known room label beside small geometry.

    The schedule defines only ``A | DOWNLIGHT``. A large room outline is
    labelled ``A`` and a small closed probe shape sits about 20 pt from that
    label, inside the fixture-tag association radius. With ``lighting_legend``
    the sheet also carries a tag-specific lighting legend, one genuine ``A``
    fixture, and a circle beside a ``B`` tag that only loosely resembles B's
    legend prototype.
    """
    probe_shapes = {"triangle": _PROBE_TRIANGLE, "fixture": _PROBE_FIXTURE_SHAPE}
    b_shape = (
        (0.0, -7.0),
        (7.0, 0.0),
        (0.0, 7.0),
        (-4.0, 2.0),
        (-7.0, 0.0),
        (-4.0, -2.0),
    )
    commands = _probe_schedule_commands()
    commands += [
        _probe_path(
            220.0,
            260.0,
            ((-90.0, -40.0), (90.0, -40.0), (90.0, 40.0), (-90.0, 40.0)),
        ),
        _probe_text(210.0, 260.0, "A", size=11.0),
        _probe_path(230.0, 260.0, probe_shapes[probe_shape]),
    ]
    if lighting_legend:
        commands += [
            _probe_text(760.0, 655.0, "LIGHTING FIXTURE LEGEND", size=11.0),
            _probe_path(770.0, 615.0, _PROBE_FIXTURE_SHAPE),
            _probe_text(792.0, 615.0, "A"),
            _probe_path(770.0, 585.0, b_shape),
            _probe_text(792.0, 585.0, "B"),
            _probe_path(470.0, 550.0, _PROBE_FIXTURE_SHAPE),
            _probe_text(488.0, 550.0, "A"),
            _probe_path(700.0, 250.0, _probe_circle(6.0)),
            _probe_text(718.0, 250.0, "B"),
        ]
    _write_probe_pdf(path, commands)


def _write_switch_collision_probe_pdf(path: Path, *, switch_legend: bool) -> None:
    """Switch-code collisions on a lighting sheet.

    ``SD`` inside a circle is a smoke detector and ``S`` in a bubble at the end
    of a long grid line is a column grid label. Both are legible switch codes
    beside small closed geometry. With ``switch_legend`` the sheet also carries
    code-specific switch prototypes and one genuine ``S`` switch.
    """
    commands = _probe_schedule_commands()
    commands += [
        _probe_path(300.0, 300.0, _probe_circle(8.0)),
        _probe_text(294.0, 297.0, "SD", size=7.0),
        _probe_path(500.0, 600.0, _probe_circle(8.0)),
        _probe_text(497.0, 597.0, "S"),
        _probe_path(500.0, 592.0, ((0.0, 0.0), (0.0, -440.0)), closed=False),
    ]
    if switch_legend:
        commands += [
            _probe_text(760.0, 655.0, "LIGHTING LEGEND", size=11.0),
            _probe_path(900.0, 615.0, _PROBE_TRIANGLE),
            _probe_text(922.0, 615.0, "S"),
            _probe_text(945.0, 615.0, "SINGLE POLE SWITCH", size=7.0),
            _probe_path(900.0, 585.0, _PROBE_TRIANGLE),
            _probe_text(922.0, 585.0, "SD"),
            _probe_text(945.0, 585.0, "DIMMER SWITCH", size=7.0),
            _probe_path(100.0, 450.0, _PROBE_TRIANGLE),
            _probe_text(116.0, 450.0, "S"),
        ]
    _write_probe_pdf(path, commands)


@pytest.mark.parametrize("probe_shape", ("triangle", "fixture"))
def test_schedule_known_room_label_with_nearby_geometry_is_not_a_luminaire(
    tmp_path: Path,
    probe_shape: str,
) -> None:
    # PR #101 blocker: a fixture schedule enriches a confirmed fixture but
    # never proves one. Without a tag-specific lighting-legend prototype, a
    # schedule-known letter beside small geometry stays unresolved, whether
    # the geometry is an unrelated triangle or happens to look fixture-like.
    pdf_path = tmp_path / f"lighting-room-label-probe-{probe_shape}.pdf"
    _write_lighting_room_label_probe_pdf(
        pdf_path,
        probe_shape=probe_shape,
        lighting_legend=False,
    )
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id=f"fixture:lighting-room-label-probe:{probe_shape}",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    assert not [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_fixture_count"] == 0
    assert lighting["fixture_schedules"][0]["row_count"] == 1

    misses = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "lighting_fixture"
    ]
    assert [(item["reason_code"], item["fixture_tag"]) for item in misses] == [
        ("lighting_fixture_symbol_unconfirmed", "A")
    ]

    # Rejected geometry is diagnosed, not consumed: it stays available to
    # the power-device path.
    probe_vector_ids = {
        vector.element_id
        for vector in extracted.vectors
        if max(x for x, _y in vector.points_pt)
        - min(x for x, _y in vector.points_pt)
        < 20.0
    }
    assert len(probe_vector_ids) == 1
    assert misses[0]["source_element_ids"] == sorted(probe_vector_ids)
    _, _, claimed_vector_ids, _, _, _ = pdf_electrical_importer._recognize_lighting(
        extracted,
        texts=extracted.texts,
        vectors=extracted.vectors,
    )
    assert not probe_vector_ids & claimed_vector_ids


def test_legend_confirmed_luminaire_is_kept_beside_room_label_probe(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "lighting-room-label-probe-with-legend.pdf"
    _write_lighting_room_label_probe_pdf(
        pdf_path,
        probe_shape="triangle",
        lighting_legend=True,
    )
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:lighting-room-label-probe:with-legend",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    luminaires = [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    assert len(luminaires) == 1
    (fixture,) = luminaires
    assert fixture.name == "A"
    lane = fixture.attributes["pdf_electrical"]
    assert lane["fixture_schedule"]["description"] == "DOWNLIGHT"
    recognition = lane["lighting_recognition"]
    assert recognition["shape_score"] == 1.0
    texts_by_id = {text.element_id: text for text in extracted.texts}
    tag_text = texts_by_id[recognition["tag_source_element_id"]]
    assert (tag_text.x_pt, tag_text.y_pt) == pytest.approx((488.0, 550.0), abs=1.0)
    assert {
        "pdf-lighting-fixture-geometry",
        "pdf-lighting-fixture-tag",
        "pdf-lighting-legend-tag",
        "pdf-lighting-fixture-schedule",
    } <= {item.method for item in fixture.provenance}

    misses = {
        item["fixture_tag"]: item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "lighting_fixture"
    }
    assert sorted(misses) == ["A", "B"]
    assert {item["reason_code"] for item in misses.values()} == {
        "lighting_fixture_symbol_mismatch"
    }
    # The room label's triangle is nowhere near A's prototype. The circle
    # beside B clears the absolute floor but not the match minimum, so a
    # loose resemblance does not confirm a fixture either.
    assert misses["A"]["shape_score"] < pdf_electrical_importer._GLYPH_MATCH_ABSOLUTE_FLOOR
    assert (
        pdf_electrical_importer._GLYPH_MATCH_ABSOLUTE_FLOOR
        <= misses["B"]["shape_score"]
        < pdf_electrical_importer._LIGHTING_GLYPH_CONFIRM_SCORE
    )

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def _write_switch_code_legend_role_probe_pdf(
    path: Path,
    *,
    schedule_defines_s3: bool,
) -> None:
    """A lighting legend row labelled ``S3`` that describes a strip fixture.

    ``S3`` is a three-way switch code and also a common strip-fixture type
    tag. Only a schedule row or a switching description may settle its role.
    A genuine ``S`` switch row and field instance sit beside it.
    """
    commands: list[str] = []
    if schedule_defines_s3:
        commands += [
            _probe_text(620.0, 465.0, "LIGHTING FIXTURE SCHEDULE", size=11.0),
            _probe_text(620.0, 445.0, "TYPE", size=7.0),
            _probe_text(675.0, 445.0, "DESCRIPTION", size=7.0),
            _probe_text(620.0, 420.0, "S3", size=7.0),
            _probe_text(675.0, 420.0, "LED STRIP", size=7.0),
        ]
    commands += [
        _probe_text(760.0, 655.0, "LIGHTING LEGEND", size=11.0),
        _probe_path(900.0, 615.0, _PROBE_TRIANGLE),
        _probe_text(922.0, 615.0, "S3"),
        _probe_text(945.0, 615.0, "LED STRIP", size=7.0),
        _probe_path(900.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(922.0, 585.0, "S"),
        _probe_text(945.0, 585.0, "SINGLE POLE SWITCH", size=7.0),
        _probe_path(100.0, 450.0, _PROBE_TRIANGLE),
        _probe_text(116.0, 450.0, "S"),
        _probe_path(300.0, 450.0, _PROBE_TRIANGLE),
        _probe_text(316.0, 450.0, "S3"),
    ]
    _write_probe_pdf(path, commands)


def _write_two_column_switch_legend_probe_pdf(path: Path) -> None:
    """PR #101 re-review probe: a two-column lighting legend.

    Column 1 holds ``S3 LED STRIP`` and ``S SINGLE POLE SWITCH``. Column 2
    shares their baselines with ``SD DIMMER SWITCH`` and ``OS OCCUPANCY
    SENSOR``, so S3's own row band also carries column 2's switching words.
    There is no fixture schedule. Every row uses the same triangle.
    """
    commands = [_probe_text(760.0, 655.0, "LIGHTING LEGEND", size=11.0)]
    for glyph_x, rows in (
        (700.0, (("S3", 615.0, "LED STRIP"), ("S", 585.0, "SINGLE POLE SWITCH"))),
        (880.0, (("SD", 615.0, "DIMMER SWITCH"), ("OS", 585.0, "OCCUPANCY SENSOR"))),
    ):
        for code, y, description in rows:
            commands += [
                _probe_path(glyph_x, y, _PROBE_TRIANGLE),
                _probe_text(glyph_x + 22.0, y, code),
                _probe_text(glyph_x + 45.0, y, description, size=7.0),
            ]
    for x, code in ((100.0, "S3"), (200.0, "S3"), (300.0, "S"), (400.0, "SD"), (500.0, "OS")):
        commands += [
            _probe_path(x, 450.0, _PROBE_TRIANGLE),
            _probe_text(x + 16.0, 450.0, code),
        ]
    _write_probe_pdf(path, commands)


def _lighting_switches(model: BuildingModel) -> list:
    return [
        device
        for device in model.electrical_devices
        if device.attributes["pdf_electrical"].get("switch_type") is not None
    ]


def test_legend_less_switch_codes_are_counted_unresolved_not_guessed(
    tmp_path: Path,
) -> None:
    # Stricter switching costs recall on sheets without a switch legend. The
    # cost must stay visible: every legible code beside a glyph is a counted,
    # explained miss, never a silent drop and never a guessed switch.
    pdf_path = tmp_path / "generated-lighting-no-switch-legend.pdf"
    _write_generated_lighting_pdf(pdf_path, mode="full", switch_legend=False)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:generated-lighting-no-switch-legend",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    assert not _lighting_switches(model)
    assert (
        sum(device.device_type == "luminaire" for device in model.electrical_devices)
        == 5
    )
    misses = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "lighting_switch"
    ]
    assert sorted(
        (item["switch_code"], item["candidate_switch_type"], item["reason_code"])
        for item in misses
    ) == [
        ("OS", "occupancy_sensor", "lighting_switch_symbol_unconfirmed"),
        ("S", "single_pole", "lighting_switch_symbol_unconfirmed"),
        ("S3", "three_way", "lighting_switch_symbol_unconfirmed"),
        ("SD", "dimmer", "lighting_switch_symbol_unconfirmed"),
    ]
    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_switch_count"] == 0
    assert lighting["unresolved_switch_count"] == 4
    assert lighting["unresolved_by_reason"]["lighting_switch_symbol_unconfirmed"] == 4


@pytest.mark.parametrize("switch_legend", (False, True))
def test_smoke_detector_and_grid_bubble_codes_are_not_switches(
    tmp_path: Path,
    switch_legend: bool,
) -> None:
    pdf_path = tmp_path / f"switch-collision-probe-{switch_legend}.pdf"
    _write_switch_collision_probe_pdf(pdf_path, switch_legend=switch_legend)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id=f"fixture:switch-collision-probe:{switch_legend}",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    circle_centers = {
        vector.element_id: (
            round(sum(x for x, _y in vector.points_pt) / len(vector.points_pt)),
            round(sum(y for _x, y in vector.points_pt) / len(vector.points_pt)),
        )
        for vector in extracted.vectors
        if len(vector.points_pt) >= 24
    }
    misses = {
        circle_centers[item["source_element_ids"][0]]: item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "lighting_switch"
    }
    assert sorted(misses) == [(300, 300), (500, 600)]
    assert misses[(300, 300)]["switch_code"] == "SD"
    assert misses[(500, 600)]["switch_code"] == "S"

    switches = _lighting_switches(model)
    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["unresolved_switch_count"] == 2
    if not switch_legend:
        assert not switches
        assert {item["reason_code"] for item in misses.values()} == {
            "lighting_switch_symbol_unconfirmed"
        }
        return

    # True positive beside the collisions: the genuine S matches its legend
    # prototype; the smoke detector and grid bubble circles do not.
    assert len(switches) == 1
    (switch,) = switches
    lane = switch.attributes["pdf_electrical"]
    assert (lane["switch_code"], lane["switch_type"]) == ("S", "single_pole")
    texts_by_id = {text.element_id: text for text in extracted.texts}
    code_text = texts_by_id[lane["lighting_recognition"]["code_source_element_id"]]
    assert (code_text.x_pt, code_text.y_pt) == pytest.approx((116.0, 450.0), abs=1.0)
    for item in misses.values():
        assert item["reason_code"] == "lighting_switch_symbol_mismatch"
        assert item["shape_score"] < pdf_electrical_importer._LIGHTING_GLYPH_CONFIRM_SCORE
    assert lighting["recognized_switch_count"] == 1

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


@pytest.mark.parametrize("schedule_defines_s3", (False, True))
def test_switch_code_legend_row_needs_a_switching_description(
    tmp_path: Path,
    schedule_defines_s3: bool,
) -> None:
    pdf_path = tmp_path / f"switch-code-legend-role-{schedule_defines_s3}.pdf"
    _write_switch_code_legend_role_probe_pdf(
        pdf_path,
        schedule_defines_s3=schedule_defines_s3,
    )
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id=f"fixture:switch-code-legend-role:{schedule_defines_s3}",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    # The described switch row still confirms the genuine S switch.
    switches = _lighting_switches(model)
    assert [
        (
            device.attributes["pdf_electrical"]["switch_code"],
            device.attributes["pdf_electrical"]["switch_type"],
        )
        for device in switches
    ] == [("S", "single_pole")]

    luminaires = [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    if schedule_defines_s3:
        # The schedule settles S3 as a fixture type; it is never a switch.
        assert [device.name for device in luminaires] == ["S3"]
        assert (
            luminaires[0].attributes["pdf_electrical"]["fixture_schedule"]["description"]
            == "LED STRIP"
        )
        assert not [
            item
            for item in unresolved
            if item.get("reason_code") == "lighting_legend_code_role_ambiguous"
        ]
        return

    # Without a schedule, the strip-fixture description does not make S3 a
    # switch, and the switch code does not make it a fixture: both fail closed.
    assert not luminaires
    assert [
        (item["legend_code"], item["description_text"])
        for item in unresolved
        if item.get("reason_code") == "lighting_legend_code_role_ambiguous"
    ] == [("S3", ["LED STRIP"])]
    assert [
        item["switch_code"]
        for item in unresolved
        if item.get("reason_code") == "lighting_switch_symbol_unconfirmed"
    ] == ["S3"]


def test_switch_legend_description_stops_at_the_next_legend_column(
    tmp_path: Path,
) -> None:
    # PR #101 re-review blocker: S3's description window read column 2's
    # DIMMER SWITCH on the same baseline, so two strip-fixture S3s became
    # three-way switches with no diagnostic.
    pdf_path = tmp_path / "two-column-switch-legend.pdf"
    _write_two_column_switch_legend_probe_pdf(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:two-column-switch-legend",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    # Genuine switch rows in both columns still confirm their field instances.
    assert sorted(
        (
            device.attributes["pdf_electrical"]["switch_code"],
            device.attributes["pdf_electrical"]["switch_type"],
        )
        for device in _lighting_switches(model)
    ) == [("OS", "occupancy_sensor"), ("S", "single_pole"), ("SD", "dimmer")]
    assert not [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]

    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert [
        (item["legend_code"], item["description_text"])
        for item in unresolved
        if item.get("reason_code") == "lighting_legend_code_role_ambiguous"
    ] == [("S3", ["LED STRIP"])]
    assert [
        item["switch_code"]
        for item in unresolved
        if item.get("reason_code") == "lighting_switch_symbol_unconfirmed"
    ] == ["S3", "S3"]
    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_switch_count"] == 3
    assert lighting["unresolved_switch_count"] == 2


_PROBE_SQUARE = ((-6.0, -6.0), (6.0, -6.0), (6.0, 6.0), (-6.0, 6.0))


def _probe_octagon(radius: float) -> tuple[tuple[float, float], ...]:
    return tuple(
        (
            round(
                radius * math.cos(math.pi / 8.0 + 2.0 * math.pi * index / 8.0),
                3,
            ),
            round(
                radius * math.sin(math.pi / 8.0 + 2.0 * math.pi * index / 8.0),
                3,
            ),
        )
        for index in range(8)
    )


def _probe_hexagon(radius: float) -> tuple[tuple[float, float], ...]:
    return tuple(
        (
            round(
                radius * math.cos(math.pi / 6.0 + 2.0 * math.pi * index / 6.0),
                3,
            ),
            round(
                radius * math.sin(math.pi / 6.0 + 2.0 * math.pi * index / 6.0),
                3,
            ),
        )
        for index in range(6)
    )


def _probe_rotated_points(
    points: tuple[tuple[float, float], ...],
    *,
    scale: float = 1.0,
    degrees: float = 0.0,
    mirrored: bool = False,
) -> tuple[tuple[float, float], ...]:
    theta = math.radians(degrees)
    transformed: list[tuple[float, float]] = []
    for x, y in points:
        x *= scale
        y *= scale
        if mirrored:
            x = -x
        transformed.append(
            (
                x * math.cos(theta) - y * math.sin(theta),
                x * math.sin(theta) + y * math.cos(theta),
            )
        )
    return tuple(transformed)


def _write_rotation_normalized_probe_pdf(path: Path) -> None:
    """Issue #108 probe: field fixtures printed at non-orthogonal angles.

    The legend keeps A as the L-shaped glyph and B as a triangle. Two A
    instances sit at 45 degrees, and at 30 degrees with a 1.2 scale; quarter
    turns alone scored those 0.289 and 0.355 and left them unresolved. An
    A-tagged triangle stays the negative: rotation normalization must not
    confirm a different shape.
    """
    commands = _probe_schedule_commands()
    commands += [
        _probe_text(760.0, 655.0, "LIGHTING FIXTURE LEGEND", size=11.0),
        _probe_path(770.0, 615.0, _PROBE_FIXTURE_SHAPE),
        _probe_text(792.0, 615.0, "A"),
        _probe_path(770.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(792.0, 585.0, "B"),
        _probe_path(
            120.0,
            560.0,
            _probe_rotated_points(_PROBE_FIXTURE_SHAPE, degrees=45.0),
        ),
        _probe_text(140.0, 560.0, "A"),
        _probe_path(
            300.0,
            500.0,
            _probe_rotated_points(
                _PROBE_FIXTURE_SHAPE,
                degrees=30.0,
                scale=1.2,
            ),
        ),
        _probe_text(324.0, 500.0, "A"),
        _probe_path(500.0, 545.0, _PROBE_TRIANGLE),
        _probe_text(518.0, 545.0, "A"),
    ]
    _write_probe_pdf(path, commands)


def _write_shape_class_probe_pdf(path: Path) -> None:
    """Issue #108 probe: round legend prototype versus polygonal instances.

    The legend defines A as a circle and C as a hexagon, whose radial range
    (about 1.155) sits only 4% under the round-class cut. Small r4/r5
    hexagon instances keep confirming against their own prototype, pinning
    the class boundary against resampling noise. A 12x12 square beside an A
    tag used to confirm at 0.567, barely over the 0.55 match minimum. The
    octagon and the r4/r9 circles keep confirming, and the L-shaped fixture
    stays a mismatch.
    """
    commands = _probe_schedule_commands()
    commands += [
        _probe_text(760.0, 655.0, "LIGHTING FIXTURE LEGEND", size=11.0),
        _probe_path(770.0, 615.0, _probe_circle(6.0)),
        _probe_text(792.0, 615.0, "A"),
        _probe_path(770.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(792.0, 585.0, "B"),
        _probe_path(770.0, 555.0, _probe_hexagon(6.0)),
        _probe_text(792.0, 555.0, "C"),
        _probe_path(120.0, 450.0, _PROBE_SQUARE),
        _probe_text(140.0, 450.0, "A"),
        _probe_path(240.0, 450.0, _probe_octagon(6.0)),
        _probe_text(264.0, 450.0, "A"),
        _probe_path(360.0, 450.0, _probe_circle(4.0)),
        _probe_text(380.0, 450.0, "A"),
        _probe_path(480.0, 450.0, _probe_circle(9.0)),
        _probe_text(502.0, 450.0, "A"),
        _probe_path(100.0, 200.0, _PROBE_FIXTURE_SHAPE),
        _probe_text(120.0, 200.0, "A"),
        _probe_path(100.0, 300.0, _probe_hexagon(5.0)),
        _probe_text(122.0, 300.0, "C"),
        _probe_path(180.0, 300.0, _probe_hexagon(4.0)),
        _probe_text(202.0, 300.0, "C"),
    ]
    _write_probe_pdf(path, commands)


def _write_far_legend_column_probe_pdf(path: Path) -> None:
    """Issue #108 probe: a switch legend column outside the heading's radius.

    The heading sits over column 1; column 2 lies about 340 pt right of the
    heading (1100 - 760), the geometry measured in the issue, so under the
    old radius rule its rows were invisible to legend detection and its
    SD/S3 labels leaked into the field-code pass, inflating
    ``unresolved_switch_count``. Column 2 shares column 1's row baselines
    and starts 64 pt past column 1's estimated description right edge
    (805 + 55 chars x 7 pt x 0.6 = 1036 for the longest row), which is the
    description-aware contiguity that admits it. A lone tag-shaped label in
    its own column on no legend row stays out of the table.
    """
    commands = [
        _probe_text(760.0, 655.0, "LIGHTING LEGEND", size=11.0),
        # Column 1, under the heading, with long row descriptions.
        _probe_path(760.0, 615.0, _PROBE_TRIANGLE),
        _probe_text(782.0, 615.0, "S"),
        _probe_text(
            805.0,
            615.0,
            "SINGLE POLE SWITCH WITH PILOT LIGHT AND CEILING MOUNTED",
            size=7.0,
        ),
        _probe_path(760.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(782.0, 585.0, "OS"),
        _probe_text(
            805.0,
            585.0,
            "OCCUPANCY SENSOR SWITCH WITH DUAL TECHNOLOGY AND RELAY",
            size=7.0,
        ),
        # Column 2, about 340 pt right of the heading, same row baselines.
        _probe_path(1078.0, 615.0, _PROBE_TRIANGLE),
        _probe_text(1100.0, 615.0, "SD"),
        _probe_text(1123.0, 615.0, "DIMMER SWITCH", size=7.0),
        _probe_path(1078.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(1100.0, 585.0, "S3"),
        _probe_text(1123.0, 585.0, "3-WAY SWITCH", size=7.0),
        # Tag-shaped text on no legend row, in its own column beyond
        # column 2: off the grid and starting inside column 2's estimated
        # text, so not a next table column.
        _probe_path(1138.0, 480.0, _probe_circle(6.0)),
        _probe_text(1160.0, 480.0, "B"),
    ]
    for x, code in ((100.0, "S"), (220.0, "S3"), (340.0, "SD"), (460.0, "OS")):
        commands += [
            _probe_path(x, 450.0, _PROBE_TRIANGLE),
            _probe_text(x + 16.0, 450.0, code),
        ]
    _write_probe_pdf(path, commands)


def _write_field_fixture_run_probe_pdf(path: Path) -> None:
    """Review negative for the far-column bound: a vertical run of fixtures.

    Two ``A`` fixtures are printed far right of the legend, vertically
    aligned on the legend's own grid rows, inside the band -- exactly what
    unbounded row-grid matching turned into legend entries, which claimed
    their labels, made their glyphs prototypes, and erased them from the
    field count. Contiguity (they are far beyond one column pitch from the
    legend), missing row descriptions, and the required >=2 legend rows
    bound keep them field fixtures.
    """
    commands = [
        _probe_text(200.0, 655.0, "LIGHTING FIXTURE LEGEND", size=11.0),
        _probe_path(210.0, 615.0, _PROBE_FIXTURE_SHAPE),
        _probe_text(232.0, 615.0, "A"),
        _probe_path(210.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(232.0, 585.0, "B"),
        # Field fixtures: on the grid rows, far beyond one column pitch.
        _probe_path(830.0, 615.0, _PROBE_FIXTURE_SHAPE),
        _probe_text(852.0, 615.0, "A"),
        _probe_path(830.0, 585.0, _PROBE_FIXTURE_SHAPE),
        _probe_text(852.0, 585.0, "A"),
    ]
    _write_probe_pdf(path, commands)


def _write_long_description_legend_probe_pdf(path: Path) -> None:
    """Review follow-up probe: description-aware contiguity at both edges.

    Column 1 prints descriptions about 300 pt wide (63 characters at 8 pt),
    so column 2 starts about 335 pt past column 1's labels -- far beyond
    the heading span and the description-evidence span -- and resolves
    because it sits within one inch of the estimated description right
    edge (255 + 63 x 8 x 0.6 = 557; column 2 labels at 590). A third
    column with valid on-grid rows and descriptions, but starting well
    beyond one inch past the re-estimated edge (800 versus 668 + 72),
    must not resolve.
    """
    commands = [
        _probe_text(200.0, 655.0, "LIGHTING LEGEND", size=11.0),
        # Column 1, under the heading, with ~300 pt descriptions.
        _probe_path(210.0, 615.0, _PROBE_TRIANGLE),
        _probe_text(232.0, 615.0, "S"),
        _probe_text(
            255.0,
            615.0,
            "SINGLE POLE SWITCH WITH PILOT LIGHT, OCCUPANCY SENSOR AND RELAY",
            size=8.0,
        ),
        _probe_path(210.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(232.0, 585.0, "OS"),
        _probe_text(
            255.0,
            585.0,
            "OCCUPANCY SENSOR SWITCH, DUAL TECHNOLOGY, CEILING MOUNTED",
            size=8.0,
        ),
        # Column 2, one inch past the estimated description edge.
        _probe_path(568.0, 615.0, _PROBE_TRIANGLE),
        _probe_text(590.0, 615.0, "SD"),
        _probe_text(613.0, 615.0, "DIMMER SWITCH", size=7.0),
        _probe_path(568.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(590.0, 585.0, "S3"),
        _probe_text(613.0, 585.0, "3-WAY SWITCH", size=7.0),
        # A third column with valid rows and descriptions, but starting
        # more than one inch past the re-estimated description edge.
        _probe_path(778.0, 615.0, _probe_circle(6.0)),
        _probe_text(800.0, 615.0, "A"),
        _probe_text(823.0, 615.0, "CIRCUIT A", size=7.0),
        _probe_path(778.0, 585.0, _probe_circle(6.0)),
        _probe_text(800.0, 585.0, "B"),
        _probe_text(823.0, 585.0, "CIRCUIT B", size=7.0),
    ]
    for x, code in ((100.0, "S"), (220.0, "S3"), (340.0, "SD"), (460.0, "OS")):
        commands += [
            _probe_path(x, 450.0, _PROBE_TRIANGLE),
            _probe_text(x + 16.0, 450.0, code),
        ]
    _write_probe_pdf(path, commands)


def _write_narrow_font_legend_column_probe_pdf(path: Path) -> None:
    """Issue #111 probe: narrow CAD fonts versus the description-edge estimate.

    Column 1's descriptions would print about 227 pt wide in a narrow CAD
    font (63 characters at 8 pt, about 0.45 em), ending at about 482 pt,
    but the importer's 0.6 em character-count estimate puts their edge at
    255 + 63 x 8 x 0.6 = 557. Column 2 starts 20 pt past the TRUE edge
    (502), so the old rule -- reject when the column starts at or left of
    the estimated edge -- rejected a real column 2. The lower bound is now
    the table's own tag column (max label x plus one label width, 232 +
    9.6), the estimated edge only bounds how far out a column may sit
    (557 + 72), and column 2 resolves on the same grid, purity, and row
    evidence as before.
    """
    commands = [
        _probe_text(200.0, 655.0, "LIGHTING LEGEND", size=11.0),
        # Column 1, under the heading, with long narrow-font descriptions.
        _probe_path(210.0, 615.0, _PROBE_TRIANGLE),
        _probe_text(232.0, 615.0, "S"),
        _probe_text(
            255.0,
            615.0,
            "SINGLE POLE SWITCH WITH PILOT LIGHT, OCCUPANCY SENSOR AND RELAY",
            size=8.0,
        ),
        _probe_path(210.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(232.0, 585.0, "OS"),
        _probe_text(
            255.0,
            585.0,
            "OCCUPANCY SENSOR SWITCH, DUAL TECHNOLOGY, CEILING MOUNTED",
            size=8.0,
        ),
        # Column 2, 20 pt past the true 0.45-em description edge, still
        # left of the 0.6 em estimate: admitted since issue #111.
        _probe_path(502.0, 615.0, _PROBE_TRIANGLE),
        _probe_text(524.0, 615.0, "SD"),
        _probe_text(547.0, 615.0, "DIMMER SWITCH", size=7.0),
        _probe_path(502.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(524.0, 585.0, "S3"),
        _probe_text(547.0, 585.0, "3-WAY SWITCH", size=7.0),
    ]
    for x, code in ((100.0, "S"), (220.0, "S3"), (340.0, "SD"), (460.0, "OS")):
        commands += [
            _probe_path(x, 450.0, _PROBE_TRIANGLE),
            _probe_text(x + 16.0, 450.0, code),
        ]
    _write_probe_pdf(path, commands)


def _write_isotropic_rotation_probe_pdf(path: Path) -> None:
    """Issue #111 probe: isotropic shapes at non-orthogonal angles.

    A square's and a hexagon's second-moment covariance are isotropic, so
    their principal axes are undefined and axis alignment cannot remove a
    print angle; before the sweep fallback a 30-degree square scored 0.271
    and failed closed. The legend keeps A as an axis-aligned square, B as a
    triangle, and C as an axis-aligned hexagon. An axis-aligned square
    control pins the gap to rotation rather than to matching, the 30-degree
    square and the 20-degree hexagon (scaled 5/6) must confirm, and an
    A-tagged triangle stays the negative: the sweep adds recall for the
    same shape, never for a different one.
    """
    commands = _probe_schedule_commands()
    commands += [
        _probe_text(760.0, 655.0, "LIGHTING FIXTURE LEGEND", size=11.0),
        _probe_path(770.0, 615.0, _PROBE_SQUARE),
        _probe_text(792.0, 615.0, "A"),
        _probe_path(770.0, 585.0, _PROBE_TRIANGLE),
        _probe_text(792.0, 585.0, "B"),
        _probe_path(770.0, 555.0, _probe_hexagon(6.0)),
        _probe_text(792.0, 555.0, "C"),
        _probe_path(120.0, 450.0, _PROBE_SQUARE),
        _probe_text(142.0, 450.0, "A"),
        _probe_path(
            300.0,
            450.0,
            _probe_rotated_points(_PROBE_SQUARE, degrees=30.0),
        ),
        _probe_text(322.0, 450.0, "A"),
        _probe_path(
            480.0,
            450.0,
            _probe_rotated_points(_probe_hexagon(5.0), degrees=20.0),
        ),
        _probe_text(502.0, 450.0, "C"),
        _probe_path(650.0, 450.0, _PROBE_TRIANGLE),
        _probe_text(672.0, 450.0, "A"),
    ]
    _write_probe_pdf(path, commands)


def test_non_orthogonal_fixture_rotations_confirm_through_rotation(
    tmp_path: Path,
) -> None:
    # Issue #108: mirroring plus quarter turns covers only axis-aligned
    # printings, so skewed-wing fixtures at arbitrary angles stayed
    # unresolved. Principal-axis alignment before chamfer scoring, shared
    # with power-device matching, recognizes them without weakening the
    # different-shape negative.
    pdf_path = tmp_path / "lighting-rotation-normalized-probe.pdf"
    _write_rotation_normalized_probe_pdf(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:lighting-rotation-normalized-probe",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    luminaires = [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    assert sorted(
        device.attributes["pdf_electrical"]["lighting_recognition"]["shape_score"]
        for device in luminaires
    ) == pytest.approx([0.955234, 0.955256], abs=0.02)
    for device in luminaires:
        lane = device.attributes["pdf_electrical"]
        assert lane["fixture_tag"] == "A"
        assert lane["lighting_recognition"]["tag_is_primary_type_evidence"] is True
        assert (
            lane["lighting_recognition"]["shape_score"]
            >= pdf_electrical_importer._GLYPH_MATCH_STRONG_SCORE
        )
        assert lane["fixture_schedule"]["description"] == "DOWNLIGHT"

    # The rotated triangle is still not fixture A: rotation normalization
    # adds recall for the same shape, never for a different one.
    misses = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "lighting_fixture"
    ]
    assert [(item["reason_code"], item["fixture_tag"]) for item in misses] == [
        ("lighting_fixture_symbol_mismatch", "A")
    ]
    assert misses[0]["shape_score"] < pdf_electrical_importer._GLYPH_MATCH_ABSOLUTE_FLOOR

    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_fixture_count"] == 2
    assert lighting["unresolved_fixture_count"] == 1

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_square_beside_circle_legend_fails_closed_as_mismatch(
    tmp_path: Path,
) -> None:
    # Issue #108: a 12x12 square beside an A tag scored 0.567 against the
    # circle legend row, barely over the 0.55 match minimum. A round-versus-
    # polygonal class disagreement may only confirm at the strong-score bar,
    # so the square fails closed while the octagon and both circles keep
    # confirming, and #74's tag-first rule still assigns the type.
    pdf_path = tmp_path / "lighting-shape-class-probe.pdf"
    _write_shape_class_probe_pdf(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:lighting-shape-class-probe",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    luminaires = [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    assert Counter(device.name for device in luminaires) == Counter(
        {"A": 3, "C": 2}
    )
    # Each tag confirms against its own single prototype: the circle rows
    # against A's circle, the small hexagons against C's hexagon.
    prototype_keys_by_tag: dict[str, set[str]] = {}
    for device in luminaires:
        prototype_keys_by_tag.setdefault(device.name, set()).add(
            device.attributes["pdf_electrical"]["lighting_recognition"]["legend"][
                "prototype_geometry_key"
            ]
        )
    assert sorted(
        len(keys) for keys in prototype_keys_by_tag.values()
    ) == [1, 1]
    scores = sorted(
        device.attributes["pdf_electrical"]["lighting_recognition"]["shape_score"]
        for device in luminaires
    )
    # Octagon 0.895, small hexagons and the r4/r9 circles at the
    # signature-exact 1.0.
    assert scores[-1] >= pdf_electrical_importer._LIGHTING_GLYPH_CONFIRM_SCORE
    assert scores[0] == pytest.approx(0.895188, abs=0.02)

    misses = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "lighting_fixture"
    ]
    texts_by_id = {text.element_id: text for text in extracted.texts}
    misses_by_tag_x = {
        round(texts_by_id[item["source_element_id"]].x_pt): item for item in misses
    }
    assert sorted(misses_by_tag_x) == [120, 140]
    assert {
        item["reason_code"] for item in misses_by_tag_x.values()
    } == {"lighting_fixture_symbol_mismatch"}

    square_miss = misses_by_tag_x[140]
    guard = square_miss["shape_class_guard"]
    assert guard["candidate_shape_class"] == "polygonal"
    assert guard["prototype_shape_class"] == "round"
    # The raw score is exactly the too-thin margin the guard exists for.
    assert 0.55 <= guard["raw_shape_score"] < 0.75
    assert (
        square_miss["shape_score"]
        < pdf_electrical_importer._LIGHTING_GLYPH_CONFIRM_SCORE
    )

    l_miss = misses_by_tag_x[120]
    assert l_miss["shape_class_guard"]["candidate_shape_class"] == "polygonal"
    assert (
        l_miss["shape_score"] < pdf_electrical_importer._GLYPH_MATCH_ABSOLUTE_FLOOR
    )

    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_fixture_count"] == 5
    assert lighting["unresolved_fixture_count"] == 2

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_far_legend_column_is_read_from_table_structure(tmp_path: Path) -> None:
    # Issue #108, at the issue's own geometry: with the heading over
    # column 1, column 2's rows sat about 340 pt from the heading (1100
    # versus 760) and 64 pt past column 1's estimated description right
    # edge, so the old heading-radius rule never detected them as legend
    # entries and their SD/S3 labels were counted as field switch codes,
    # inflating the unresolved count. Description-aware table structure --
    # a second column starting within one inch of the estimated
    # description edge, on the heading column's row grid, with row
    # descriptions of its own -- recognizes all four switches and keeps
    # every legend label out of the field-code pass.
    pdf_path = tmp_path / "far-legend-column-probe.pdf"
    _write_far_legend_column_probe_pdf(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:far-legend-column-probe",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    assert sorted(
        (
            device.attributes["pdf_electrical"]["switch_code"],
            device.attributes["pdf_electrical"]["switch_type"],
        )
        for device in _lighting_switches(model)
    ) == [
        ("OS", "occupancy_sensor"),
        ("S", "single_pole"),
        ("S3", "three_way"),
        ("SD", "dimmer"),
    ]
    assert not [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]

    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert not [item for item in unresolved if item.get("kind") == "lighting_switch"]
    assert not [
        item
        for item in unresolved
        if item.get("reason_code") == "lighting_legend_code_role_ambiguous"
    ]

    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_switch_count"] == 4
    assert lighting["unresolved_switch_count"] == 0
    assert lighting["legend_regions"][0]["row_count"] == 4
    assert lighting["legend_regions"][0]["tags"] == ["OS", "S", "S3", "SD"]

    # The lone off-grid label beside column 2 joined neither the legend nor
    # the field-code pass: it produces no recognition and no counted miss.
    texts_by_id = {text.element_id: text for text in extracted.texts}
    assert not [
        item
        for item in unresolved
        if texts_by_id.get(item.get("source_element_id", "")) is not None
        and texts_by_id[item["source_element_id"]].text == "B"
        and item.get("kind") in {"lighting_switch", "lighting_fixture"}
    ]

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_field_fixture_run_far_right_of_legend_stays_field(tmp_path: Path) -> None:
    # Required negative for the far-column bound: two tagged A fixtures
    # printed far right of the legend, vertically aligned on the legend's
    # own grid rows, inside the heading's band. Unbounded row-grid matching
    # would make them legend entries: their labels would be claimed and
    # their glyphs would become prototypes, erasing them from the field
    # count. Contiguity, row evidence, and the other bounds keep them field
    # fixtures.
    pdf_path = tmp_path / "field-fixture-run-probe.pdf"
    _write_field_fixture_run_probe_pdf(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:field-fixture-run-probe",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    luminaires = [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    assert Counter(device.name for device in luminaires) == Counter({"A": 2})
    texts_by_id = {text.element_id: text for text in extracted.texts}
    tag_positions = sorted(
        (
            texts_by_id[
                device.attributes["pdf_electrical"]["lighting_recognition"][
                    "tag_source_element_id"
                ]
            ].x_pt,
            texts_by_id[
                device.attributes["pdf_electrical"]["lighting_recognition"][
                    "tag_source_element_id"
                ]
            ].y_pt,
        )
        for device in luminaires
    )
    # The confirmed fixtures are the far-right run itself, not the legend.
    expected_positions = [(852.0, 585.0), (852.0, 615.0)]
    assert len(tag_positions) == len(expected_positions)
    for actual, expected in zip(tag_positions, expected_positions, strict=True):
        assert len(actual) == len(expected) == 2
        assert actual == pytest.approx(expected, abs=1.0)

    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["legend_regions"][0]["row_count"] == 2
    assert lighting["legend_regions"][0]["tags"] == ["A", "B"]
    assert lighting["recognized_fixture_count"] == 2
    assert lighting["unresolved_fixture_count"] == 0

    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert not [item for item in unresolved if item.get("kind") == "lighting_fixture"]

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_long_description_legend_resolves_but_column_past_edge_does_not(
    tmp_path: Path,
) -> None:
    # Description-aware contiguity must hold at both edges. Column 1's
    # descriptions run about 300 pt, so column 2 starts about 335 pt past
    # column 1's labels -- beyond the heading span and the description
    # evidence span -- and still resolves within one inch of the estimated
    # description edge. A third column with equally valid on-grid rows and
    # descriptions, but starting well beyond one inch past the re-estimated
    # edge, stays out of the legend and leaves nothing behind.
    pdf_path = tmp_path / "long-description-legend-probe.pdf"
    _write_long_description_legend_probe_pdf(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:long-description-legend-probe",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    assert sorted(
        (
            device.attributes["pdf_electrical"]["switch_code"],
            device.attributes["pdf_electrical"]["switch_type"],
        )
        for device in _lighting_switches(model)
    ) == [
        ("OS", "occupancy_sensor"),
        ("S", "single_pole"),
        ("S3", "three_way"),
        ("SD", "dimmer"),
    ]
    assert not [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]

    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert not [item for item in unresolved if item.get("kind") == "lighting_switch"]
    assert not [item for item in unresolved if item.get("kind") == "lighting_fixture"]
    assert not [
        item
        for item in unresolved
        if item.get("reason_code") == "lighting_legend_code_role_ambiguous"
    ]

    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_switch_count"] == 4
    assert lighting["unresolved_switch_count"] == 0
    assert lighting["legend_regions"][0]["row_count"] == 4
    assert lighting["legend_regions"][0]["tags"] == ["OS", "S", "S3", "SD"]

    # The too-far third column joined neither the legend nor the field-code
    # pass: its tags and glyphs produce no recognition and no counted miss.
    texts_by_id = {text.element_id: text for text in extracted.texts}
    assert not [
        item
        for item in unresolved
        if texts_by_id.get(item.get("source_element_id", "")) is not None
        and texts_by_id[item["source_element_id"]].text in {"A", "B"}
        and item.get("kind") in {"lighting_switch", "lighting_fixture"}
    ]

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_isotropic_shapes_de_rotate_through_sweep_fallback(
    tmp_path: Path,
) -> None:
    # Issue #111: a square's and a hexagon's second-moment covariance are
    # isotropic, so the principal axis is undefined and axis alignment
    # cannot remove a print angle -- a 30-degree square used to score 0.271
    # and fail closed. When the eigenvalue ratio sits under the isotropy
    # cut, the comparison de-rotates by a coarse fixed-order sweep instead:
    # the 30-degree square and the 20-degree hexagon confirm against their
    # axis-aligned legend prototypes while the axis-aligned control stays
    # at 1.0 and the A-tagged triangle stays a mismatch.
    pdf_path = tmp_path / "isotropic-rotation-probe.pdf"
    _write_isotropic_rotation_probe_pdf(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:isotropic-rotation-probe",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    luminaires = [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]
    assert Counter(device.name for device in luminaires) == Counter(
        {"A": 2, "C": 1}
    )
    scores = sorted(
        device.attributes["pdf_electrical"]["lighting_recognition"]["shape_score"]
        for device in luminaires
    )
    # The 30-degree square resolves through the sweep (0.271 before it) in
    # one mirror state, since a square is its own mirror; the 20-degree
    # hexagon is already past the strong bar, where sweeping cannot change
    # a confirm; and the axis-aligned control stays signature-exact.
    assert scores == pytest.approx([0.897351, 0.897549, 1.0], abs=0.02)
    assert scores[0] >= pdf_electrical_importer._LIGHTING_GLYPH_CONFIRM_SCORE
    texts_by_id = {text.element_id: text for text in extracted.texts}
    for device in luminaires:
        lane = device.attributes["pdf_electrical"]
        assert lane["lighting_recognition"]["tag_is_primary_type_evidence"] is True
        tag_text = texts_by_id[
            lane["lighting_recognition"]["tag_source_element_id"]
        ]
        assert tag_text.text == device.name
        if device.name == "A":
            assert lane["fixture_schedule"]["description"] == "DOWNLIGHT"

    # The rotated triangle is still not fixture A: the sweep adds recall
    # for the same shape, never for a different one.
    misses = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "lighting_fixture"
    ]
    assert [(item["reason_code"], item["fixture_tag"]) for item in misses] == [
        ("lighting_fixture_symbol_mismatch", "A")
    ]
    assert misses[0]["shape_score"] < pdf_electrical_importer._GLYPH_MATCH_ABSOLUTE_FLOOR
    assert (
        texts_by_id[misses[0]["source_element_id"]].x_pt
        == pytest.approx(672.0, abs=1.0)
    )

    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_fixture_count"] == 3
    assert lighting["unresolved_fixture_count"] == 1

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_isotropic_sweep_vectorization_matches_reference_distance() -> None:
    # Review follow-up on #111: the sweep is vectorized with numpy for
    # speed. This proves the vectorized broadcast computes the same
    # combined chamfer + Hausdorff distance as a sequential loop of
    # `_point_cloud_distance` over the fixed 5-degree sweep order, on the
    # cloud pairs the new probes actually compare, to floating-point
    # rounding.
    square_cloud = _resampled_cloud_for_probe(_PROBE_SQUARE)
    hexagon_cloud = _resampled_cloud_for_probe(_probe_hexagon(6.0))
    triangle_cloud = _resampled_cloud_for_probe(_PROBE_TRIANGLE)
    circle_cloud = _resampled_cloud_for_probe(_probe_circle(6.0))
    for first, second in (
        (square_cloud, hexagon_cloud),
        (square_cloud, triangle_cloud),
        (hexagon_cloud, circle_cloud),
        (triangle_cloud, square_cloud),
        (circle_cloud, circle_cloud),
        (square_cloud, square_cloud),
    ):
        first_sample = pdf_electrical_importer._sweep_normalized_cloud(first)
        second_sample = pdf_electrical_importer._sweep_normalized_cloud(second)
        assert first_sample is not None and second_sample is not None
        vectorized = float(
            pdf_electrical_importer._sweep_all_distances(
                np.asarray(first_sample, dtype=np.float64),
                np.asarray(second_sample, dtype=np.float64),
            ).min()
        )
        reference = min(
            pdf_electrical_importer._point_cloud_distance(
                tuple(
                    (
                        x * math.cos(math.radians(angle))
                        - y * math.sin(math.radians(angle)),
                        x * math.sin(math.radians(angle))
                        + y * math.cos(math.radians(angle)),
                    )
                    for x, y in first_sample
                ),
                second_sample,
            )
            for angle in range(0, 360, 5)
        )
        assert vectorized == pytest.approx(reference, rel=1e-9, abs=1e-12)


def _resampled_cloud_for_probe(
    points: tuple[tuple[float, float], ...],
) -> tuple[tuple[float, float], ...]:
    """Resample a probe outline the way the importer resamples glyphs."""
    segments = list(zip(points, points[1:])) + [(points[-1], points[0])]
    cloud: list[tuple[float, float]] = []
    for first, second in segments:
        length = math.hypot(second[0] - first[0], second[1] - first[1])
        sample_count = max(
            1,
            math.ceil(length / pdf_electrical_importer._GLYPH_RESAMPLE_STEP),
        )
        for index in range(sample_count):
            fraction = index / sample_count
            cloud.append(
                (
                    first[0] + (second[0] - first[0]) * fraction,
                    first[1] + (second[1] - first[1]) * fraction,
                )
            )
    return tuple(sorted({(round(x, 5), round(y, 5)) for x, y in cloud}))


def test_narrow_font_legend_column_resolves_past_true_description_edge(
    tmp_path: Path,
) -> None:
    # Issue #111: narrow CAD fonts (RomanS and condensed faces, about
    # 0.45 em) print about a third shorter than the 0.6 em character-count
    # estimate, so a real column 2 starting 20 pt past the true
    # description edge sat left of the estimated edge and was rejected.
    # The lower bound is now the table's own tag column (admitted labels'
    # max x plus one label width) and the estimated edge only bounds how
    # far out a column may sit, so column 2 resolves on the same grid,
    # purity, and row evidence as every other admitted column.
    pdf_path = tmp_path / "narrow-font-legend-column-probe.pdf"
    _write_narrow_font_legend_column_probe_pdf(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        pdf_path,
        source_id="fixture:narrow-font-legend-column-probe",
    )
    model = ElectricalPdfImporter().import_document(extracted)

    assert sorted(
        (
            device.attributes["pdf_electrical"]["switch_code"],
            device.attributes["pdf_electrical"]["switch_type"],
        )
        for device in _lighting_switches(model)
    ) == [
        ("OS", "occupancy_sensor"),
        ("S", "single_pole"),
        ("S3", "three_way"),
        ("SD", "dimmer"),
    ]
    assert not [
        device
        for device in model.electrical_devices
        if device.device_type == "luminaire"
    ]

    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert not [item for item in unresolved if item.get("kind") == "lighting_switch"]
    assert not [
        item
        for item in unresolved
        if item.get("reason_code") == "lighting_legend_code_role_ambiguous"
    ]

    lighting = model.attributes["pdf_electrical"]["lighting_recognition"]
    assert lighting["recognized_switch_count"] == 4
    assert lighting["unresolved_switch_count"] == 0
    assert lighting["legend_regions"][0]["row_count"] == 4
    assert lighting["legend_regions"][0]["tags"] == ["OS", "S", "S3", "SD"]

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


@pytest.mark.parametrize(
    "probe_writer",
    (
        _write_rotation_normalized_probe_pdf,
        _write_shape_class_probe_pdf,
        _write_far_legend_column_probe_pdf,
        _write_field_fixture_run_probe_pdf,
        _write_long_description_legend_probe_pdf,
        _write_narrow_font_legend_column_probe_pdf,
        _write_isotropic_rotation_probe_pdf,
    ),
)
def test_recognition_probes_are_deterministic_across_runs(
    tmp_path: Path,
    probe_writer,
) -> None:
    # Issues #108 and #111 probes: two extractions and two imports of every
    # probe produce identical documents and identical models.
    pdf_path = tmp_path / f"{probe_writer.__name__}.pdf"
    probe_writer(pdf_path)
    assert not pdf_path.with_suffix(".expected.json").exists()

    first_extract = extract_pdf(
        pdf_path,
        source_id="fixture:issue108-probe-determinism",
    )
    second_extract = extract_pdf(
        pdf_path,
        source_id="fixture:issue108-probe-determinism",
    )
    assert first_extract == second_extract

    first_model = ElectricalPdfImporter().import_document(first_extract)
    second_model = ElectricalPdfImporter().import_document(second_extract)
    assert first_model.to_dict() == second_model.to_dict()


def test_geometry_only_power_sheet_matches_drawn_glyphs_to_its_own_legend() -> None:
    assert not LEGEND_SHAPE_FIXTURE.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        LEGEND_SHAPE_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-with-legend",
    )
    repeated = extract_pdf(
        LEGEND_SHAPE_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-with-legend",
    )

    assert extracted == repeated
    assert not extracted.symbols
    assert {item.text for item in extracted.texts} == {
        "ELECTRICAL SYMBOL LEGEND",
        "GFCI",
        "JBOX",
        "LIGHT",
    }
    # The plan field is geometry only. All semantic text is confined to the
    # drawn legend block, well away from the six field glyphs.
    assert all(item.x_pt >= 350.0 for item in extracted.texts)

    model = ElectricalPdfImporter().import_document(extracted)

    assert len(model.electrical_devices) == 6
    assert not model.electrical_equipment
    device_types = [device.device_type for device in model.electrical_devices]
    assert device_types.count("receptacle") == 2
    assert device_types.count("junction_box") == 2
    assert device_types.count("luminaire") == 2
    assert all(device.confidence >= 0.9 for device in model.electrical_devices)

    for device in model.electrical_devices:
        lane = device.attributes["pdf_electrical"]
        shape = lane["shape_recognition"]
        assert shape["method"] == "sheet-legend-geometry-match"
        assert shape["legend_label"] in {"GFCI", "JBOX", "LIGHT"}
        assert shape["shape_signature"]
        assert shape["source_geometry_key"]
        methods = {item.method for item in device.provenance}
        assert "pdf-legend-shape-match" in methods
        assert "pdf-sheet-legend-type-label" in methods
        assert "pdf-text-pattern" not in methods

    unresolved = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "vector_cluster"
    ]
    assert len(unresolved) == 2
    assert len({item["shape_signature"] for item in unresolved}) == 1
    assert {
        item["reason"] for item in unresolved
    } == {"glyph cluster has no unique matching type in the sheet legend"}

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_legend_shape_device_ids_ignore_vector_extraction_ids_and_order() -> None:
    extracted = extract_pdf(
        LEGEND_SHAPE_FIXTURE,
        source_id="fixture:legend-shape-stable-identity",
    )
    renamed_vectors = tuple(
        PdfVectorPathObservation(
            element_id=f"renamed:vector:{index:04d}",
            page=vector.page,
            points_pt=vector.points_pt,
            closed=vector.closed,
            source_kind=vector.source_kind,
            metadata=vector.metadata,
        )
        for index, vector in enumerate(reversed(extracted.vectors), start=1)
    )
    edited = PdfElectricalDocument(
        source_id=extracted.source_id,
        page_count=extracted.page_count,
        texts=tuple(reversed(extracted.texts)),
        symbols=extracted.symbols,
        vectors=renamed_vectors,
    )

    original = ElectricalPdfImporter().import_document(extracted)
    reordered = ElectricalPdfImporter().import_document(edited)

    original_ids = {
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"], 6),
            round(device.attributes["pdf_electrical"]["source_position_pt"]["y"], 6),
        ): device.id
        for device in original.electrical_devices
    }
    reordered_ids = {
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"], 6),
            round(device.attributes["pdf_electrical"]["source_position_pt"]["y"], 6),
        ): device.id
        for device in reordered.electrical_devices
    }
    assert original_ids == reordered_ids


def test_legend_shape_matching_never_inherits_another_pages_legend() -> None:
    assert not TWO_PAGE_LEGEND_LOCALITY_FIXTURE.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        TWO_PAGE_LEGEND_LOCALITY_FIXTURE,
        source_id="fixture:two-page-sheet-local-legend",
    )

    assert extracted.page_count == 2
    assert {item.page for item in extracted.texts} == {1}

    model = ElectricalPdfImporter().import_document(extracted)

    devices_by_page = {
        page: [
            device
            for device in model.electrical_devices
            if device.attributes["pdf_electrical"]["source_page"] == page
        ]
        for page in (1, 2)
    }
    assert len(devices_by_page[1]) == 6
    assert devices_by_page[2] == []

    page_two_unresolved = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "vector_cluster" and item.get("page") == 2
    ]
    assert len(page_two_unresolved) == 8
    assert {
        item["reason"] for item in page_two_unresolved
    } == {
        "page has no recognized legend; glyph remains unresolved and "
        "cross-page legend inheritance is disabled"
    }
    assert all(
        item["recognition_provenance"] == {
            "method": "sheet-local-legend-geometry-match",
            "legend_scope": "same-page-only",
            "page": 2,
            "page_has_recognized_legend": False,
        }
        for item in page_two_unresolved
    )
    assert all(
        provenance.page == 1
        for device in model.electrical_devices
        for provenance in device.provenance
        if provenance.method == "pdf-sheet-legend-type-label"
    )

    validate_model(model)


def test_edge_titled_legend_block_is_detected_inside_sheet_frame() -> None:
    assert not EDGE_LEGEND_BLOCK_FIXTURE.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        EDGE_LEGEND_BLOCK_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-edge-legend",
    )
    repeated = extract_pdf(
        EDGE_LEGEND_BLOCK_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-edge-legend",
    )

    assert extracted == repeated
    assert not extracted.symbols
    assert all(
        text.x_pt >= 590.0 or text.text == "SYMBOLS"
        for text in extracted.texts
    )
    assert {text.text for text in extracted.texts} >= {
        "SYMBOLS",
        "GFCI",
        "JBOX",
        "LIGHT",
        "POWER PLAN",
        "E2.1",
    }
    heading = next(text for text in extracted.texts if text.text == "SYMBOLS")
    labels = [
        text for text in extracted.texts if text.text in {"GFCI", "JBOX", "LIGHT"}
    ]
    assert min(
        ((heading.x_pt - label.x_pt) ** 2 + (heading.y_pt - label.y_pt) ** 2) ** 0.5
        for label in labels
    ) > 320.0
    assert any(
        not vector.closed
        and vector.points_pt == ((370.0, 515.0), (600.0, 390.0))
        for vector in extracted.vectors
    )

    model = ElectricalPdfImporter().import_document(extracted)
    lane = model.attributes["pdf_electrical"]
    assert len(model.electrical_devices) == 6
    assert len(model.electrical_devices) > 2
    assert [device.device_type for device in model.electrical_devices].count("receptacle") == 2
    assert [device.device_type for device in model.electrical_devices].count("junction_box") == 2
    assert [device.device_type for device in model.electrical_devices].count("luminaire") == 2
    assert lane["legend_recognition"]["regions"] == [
        {
            "page": 1,
            "method": "title-match",
            "confidence": 0.98,
            "heading_element_id": "p1:text:0004",
            "heading_text": "SYMBOLS",
            "row_count": 3,
            "classified_row_count": 3,
            "sheet_aliases": ["E2.1"],
        }
    ]
    assert lane["legend_recognition"]["explicit_cross_sheet_references"] == []
    assert all(
        device.attributes["pdf_electrical"]["shape_recognition"][
            "legend_detection_method"
        ]
        == "title-match"
        for device in model.electrical_devices
    )
    validate_model(model)


def _legend_shape_matched_devices(model: BuildingModel) -> list:
    return [
        device
        for device in model.electrical_devices
        if device.attributes.get("pdf_electrical", {})
        .get("shape_recognition", {})
        .get("method")
        == "sheet-legend-geometry-match"
    ]


@pytest.mark.parametrize(
    "heading_text",
    ["KEYNOTE SYMBOLS", "PANEL SCHEDULE SYMBOLS"],
)
def test_rejected_symbol_heading_context_yields_no_legend_devices(
    heading_text: str,
) -> None:
    extracted = extract_pdf(
        EDGE_LEGEND_BLOCK_FIXTURE,
        source_id=f"fixture:rejected-legend-heading:{heading_text}",
    )
    edited = PdfElectricalDocument(
        source_id=extracted.source_id,
        page_count=extracted.page_count,
        texts=tuple(
            replace(observation, text=heading_text)
            if observation.text == "SYMBOLS"
            else observation
            for observation in extracted.texts
        ),
        symbols=extracted.symbols,
        vectors=extracted.vectors,
    )

    model = ElectricalPdfImporter().import_document(edited)

    assert _legend_shape_matched_devices(model) == []
    assert model.attributes["pdf_electrical"]["legend_recognition"]["regions"] == []


@pytest.mark.parametrize(
    "heading_text",
    ["KEYNOTES", "PANEL SCHEDULE"],
)
def test_dense_cluster_under_rejected_section_heading_yields_no_legend_devices(
    heading_text: str,
) -> None:
    extracted = extract_pdf(
        DENSE_LEGEND_BLOCK_FIXTURE,
        source_id=f"fixture:rejected-dense-context:{heading_text}",
    )
    row_labels = [
        observation
        for observation in extracted.texts
        if observation.text in {"GFCI", "JBOX", "LIGHT"}
    ]
    section_heading = PdfTextObservation(
        element_id="p1:text:test-section-heading",
        page=1,
        text=heading_text,
        x_pt=min(observation.x_pt for observation in row_labels) - 48.0,
        y_pt=max(observation.y_pt for observation in row_labels) + 54.0,
        font_size_pt=12.0,
    )
    edited = PdfElectricalDocument(
        source_id=extracted.source_id,
        page_count=extracted.page_count,
        texts=(*extracted.texts, section_heading),
        symbols=extracted.symbols,
        vectors=extracted.vectors,
    )

    model = ElectricalPdfImporter().import_document(edited)

    assert _legend_shape_matched_devices(model) == []
    assert model.attributes["pdf_electrical"]["legend_recognition"]["regions"] == []


def test_dense_cluster_under_rejected_section_heading_with_intervening_note_line_yields_no_legend_devices() -> None:
    extracted = extract_pdf(
        DENSE_LEGEND_BLOCK_FIXTURE,
        source_id="fixture:rejected-dense-context:plan-notes-intervening-line",
    )
    row_labels = [
        observation
        for observation in extracted.texts
        if observation.text in {"GFCI", "JBOX", "LIGHT"}
    ]
    top_y = max(observation.y_pt for observation in row_labels)
    left_x = min(observation.x_pt for observation in row_labels) - 48.0
    intervening_body_line = PdfTextObservation(
        element_id="p1:text:test-intervening-body-line",
        page=1,
        text="VERIFY FIELD CLEARANCE.",
        x_pt=left_x + 12.0,
        y_pt=top_y + 24.0,
        font_size_pt=8.0,
    )
    section_heading = PdfTextObservation(
        element_id="p1:text:test-plan-notes-heading",
        page=1,
        text="PLAN NOTES:",
        x_pt=left_x,
        y_pt=top_y + 84.0,
        font_size_pt=16.0,
    )
    edited = PdfElectricalDocument(
        source_id=extracted.source_id,
        page_count=extracted.page_count,
        texts=(*extracted.texts, intervening_body_line, section_heading),
        symbols=extracted.symbols,
        vectors=extracted.vectors,
    )

    model = ElectricalPdfImporter().import_document(edited)

    assert _legend_shape_matched_devices(model) == []
    assert model.attributes["pdf_electrical"]["legend_recognition"]["regions"] == []


def test_dense_table_legend_block_is_detected_without_a_heading() -> None:
    assert not DENSE_LEGEND_BLOCK_FIXTURE.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        DENSE_LEGEND_BLOCK_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-dense-legend",
    )
    assert "LEGEND" not in {text.text.upper() for text in extracted.texts}
    assert "SYMBOL" not in {text.text.upper() for text in extracted.texts}
    assert "SYMBOLS" not in {text.text.upper() for text in extracted.texts}

    model = ElectricalPdfImporter().import_document(extracted)
    lane = model.attributes["pdf_electrical"]
    assert len(model.electrical_devices) == 6
    regions = lane["legend_recognition"]["regions"]
    assert len(regions) == 1
    assert regions[0]["method"] == "dense-table-cluster"
    assert regions[0]["heading_element_id"] is None
    assert regions[0]["row_count"] == 3
    assert regions[0]["classified_row_count"] == 3
    assert all(
        device.attributes["pdf_electrical"]["shape_recognition"][
            "legend_detection_method"
        ]
        == "dense-table-cluster"
        for device in model.electrical_devices
    )
    validate_model(model)


def test_explicit_separate_legend_sheet_reference_never_inherits_silently() -> None:
    assert not SEPARATE_LEGEND_REFERENCE_FIXTURE.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        SEPARATE_LEGEND_REFERENCE_FIXTURE,
        source_id="fixture:separate-sheet-explicit-legend-reference",
    )
    assert extracted.page_count == 3

    model = ElectricalPdfImporter().import_document(extracted)
    lane = model.attributes["pdf_electrical"]
    references = lane["legend_recognition"]["explicit_cross_sheet_references"]
    assert {(row["page"], row["target_alias"], row["legend_page"]) for row in references} == {
        (2, "E-001", 1),
        (3, "GENERAL NOTES AND LEGEND", 1),
    }

    devices_by_page = {
        page: [
            device
            for device in model.electrical_devices
            if device.attributes["pdf_electrical"]["source_page"] == page
        ]
        for page in (1, 2, 3)
    }
    assert devices_by_page[1] == []
    assert len(devices_by_page[2]) == 6
    assert len(devices_by_page[3]) == 6
    assert all(
        device.attributes["pdf_electrical"]["shape_recognition"]["legend_scope"]
        == "explicit-cross-sheet-reference"
        for device in (*devices_by_page[2], *devices_by_page[3])
    )
    assert all(
        device.attributes["pdf_electrical"]["shape_recognition"]["legend_page"] == 1
        for device in (*devices_by_page[2], *devices_by_page[3])
    )
    for page in (2, 3):
        for device in devices_by_page[page]:
            reference_provenance = [
                item
                for item in device.provenance
                if item.method == "pdf-explicit-legend-sheet-reference"
            ]
            label_provenance = [
                item
                for item in device.provenance
                if item.method == "pdf-sheet-legend-type-label"
            ]
            assert len(reference_provenance) == 1
            assert reference_provenance[0].page == page
            assert reference_provenance[0].attributes["legend_page"] == 1
            assert len(label_provenance) == 1
            assert label_provenance[0].page == 1

    validate_model(model)



def test_notes_column_symbol_function_legend_records_field_status() -> None:
    assert not NOTES_COLUMN_LEGEND_FIXTURE.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        NOTES_COLUMN_LEGEND_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-notes-column-legend",
    )
    repeated = extract_pdf(
        NOTES_COLUMN_LEGEND_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-notes-column-legend",
    )
    assert extracted == repeated
    assert {
        (
            symbol.source_kind,
            symbol.metadata.get("contents"),
        )
        for symbol in extracted.symbols
    } == {
        ("annotation:square", "CR"),
        ("annotation:square", "TV"),
    }

    expected_labels = {
        "receptacle_duplex": "duplex electrical outlet",
        "receptacle_quad": "quadruplex electrical outlet",
        "data_outlet": "telephone and/or data outlet",
        "combination_outlet": (
            "combination duplex electrical and tele/data outlet"
        ),
        "junction_box_power": (
            "electrical J-box to feed furniture system, number adjacent "
            "indicates number of circuits"
        ),
        "junction_box_data": (
            "TELE/DATA J-BOX TO FEED FURNITURE SYSTEM W/PULLSTRING ABOVE "
            "CEILING. NUMBER ADJACENT TO SYMBOL INDICATES NUMBER OF LINES "
            "SERVED"
        ),
        "access_control_device": (
            "card reader electric lock release with electric hinge"
        ),
        "catv_outlet": "cable TV outlet",
    }
    texts = {observation.text for observation in extracted.texts}
    assert {
        "ARCHITECT STAMP",
        "SYNTHETIC PUBLIC-SAFE FIXTURE",
        "KEY NOTES",
        "GENERAL NOTES",
        "LEGEND",
        "SYMBOL",
        "FUNCTION",
        "E",
        "N",
        '+44"',
        "EXISTING TO REMAIN",
        "NEW",
        "SYNTHETIC PROJECT",
        "ISSUE: TEST",
        "A2.1",
    } <= texts

    symbol_header = next(
        observation for observation in extracted.texts
        if observation.text == "SYMBOL"
    )
    title_block_sheet = next(
        observation for observation in extracted.texts
        if observation.text == "A2.1"
    )
    assert symbol_header.x_pt > 590.0
    assert symbol_header.y_pt > title_block_sheet.y_pt + 200.0

    model = ElectricalPdfImporter().import_document(extracted)
    lane = model.attributes["pdf_electrical"]
    assert len(model.electrical_devices) == 16, {
        "device_types": [device.device_type for device in model.electrical_devices],
        "legend_recognition": lane["legend_recognition"],
        "unresolved_vector_clusters": [
            item
            for item in lane["unresolved_observations"]
            if item.get("kind") == "vector_cluster"
        ],
    }
    assert not model.electrical_equipment

    devices_by_type = {
        canonical_type: [
            device
            for device in model.electrical_devices
            if device.device_type == canonical_type
        ]
        for canonical_type in expected_labels
    }
    assert set(device.device_type for device in model.electrical_devices) == set(
        expected_labels
    )
    assert all(len(devices) == 2 for devices in devices_by_type.values())
    assert all(
        {
            device.attributes["pdf_electrical"]["status"]
            for device in devices
        }
        == {"E", "N"}
        for devices in devices_by_type.values()
    )
    assert all(
        device.attributes["pdf_electrical"]["status_meaning"]
        in {"existing_to_remain", "new"}
        for device in model.electrical_devices
    )
    assert all(
        any(
            provenance.method == "pdf-field-status-tag"
            for provenance in device.provenance
        )
        for device in model.electrical_devices
    )
    assert all(
        device.attributes["pdf_electrical"]["legend_row_label"]
        == expected_labels[device.device_type]
        and device.attributes["pdf_electrical"]["device_type_label"]
        == expected_labels[device.device_type]
        for device in model.electrical_devices
    )

    annotation_devices = {
        device.attributes["pdf_electrical"].get("annotation_code"): device
        for device in model.electrical_devices
        if device.attributes["pdf_electrical"].get("annotation_code")
    }
    assert set(annotation_devices) == {"CR", "TV"}
    assert annotation_devices["CR"].device_type == "access_control_device"
    assert annotation_devices["TV"].device_type == "catv_outlet"
    assert annotation_devices["CR"].attributes["pdf_electrical"]["status"] == "E"
    assert annotation_devices["TV"].attributes["pdf_electrical"]["status"] == "E"
    for code, device in annotation_devices.items():
        recognition = device.attributes["pdf_electrical"]["annotation_recognition"]
        assert recognition["method"] == "annotation-code"
        assert recognition["annotation_code"] == code
        assert recognition["legend_row_label"] == expected_labels[device.device_type]
        assert any(
            provenance.method == "annotation-code"
            and provenance.attributes["annotation_code"] == code
            for provenance in device.provenance
        )

    regions = lane["legend_recognition"]["regions"]
    assert len(regions) == 1
    assert regions[0]["method"] == "symbol-function-table"
    assert regions[0]["heading_text"] == "LEGEND"
    assert regions[0]["row_count"] == 8
    assert regions[0]["classified_row_count"] == 8
    assert len(regions[0]["header_element_ids"]) == 2

    for device in model.electrical_devices:
        shape = device.attributes["pdf_electrical"]["shape_recognition"]
        assert shape["legend_detection_method"] == "symbol-function-table"
        assert shape["canonical_type"] == device.device_type
        assert shape["legend_row_label"] == expected_labels[device.device_type]
        diagnostics = shape["match_diagnostics"]
        assert diagnostics["nearest_prototype"]["canonical_type"] == device.device_type
        assert diagnostics["score"] >= pdf_electrical_importer._GLYPH_MATCH_SCORE_MIN
        assert diagnostics["second_best"] is not None
        assert diagnostics["non_unique_reason"] is None

    # Status, mounting-height and circuit-count text are field modifiers, not
    # legend labels and do not affect source glyph type matching.
    without_modifiers = PdfElectricalDocument(
        source_id=extracted.source_id + ":without-field-modifiers",
        page_count=extracted.page_count,
        texts=tuple(
            observation
            for observation in extracted.texts
            if observation.text not in {"E", "N", '+44"', "1", "2", "3"}
        ),
        symbols=extracted.symbols,
        vectors=extracted.vectors,
        page_provenance=extracted.page_provenance,
    )
    without_modifier_model = ElectricalPdfImporter().import_document(
        without_modifiers
    )
    assert {
        (
            device.device_type,
            device.attributes["pdf_electrical"]["shape_recognition"][
                "source_geometry_key"
            ],
        )
        for device in without_modifier_model.electrical_devices
    } == {
        (
            device.device_type,
            device.attributes["pdf_electrical"]["shape_recognition"][
                "source_geometry_key"
            ],
        )
        for device in model.electrical_devices
    }

    # SYMBOL | FUNCTION is sufficient even without a separate LEGEND title.
    without_legend_title = PdfElectricalDocument(
        source_id=extracted.source_id + ":without-legend-title",
        page_count=extracted.page_count,
        texts=tuple(
            observation
            for observation in extracted.texts
            if observation.text != "LEGEND"
        ),
        symbols=extracted.symbols,
        vectors=extracted.vectors,
        page_provenance=extracted.page_provenance,
    )
    header_only_model = ElectricalPdfImporter().import_document(
        without_legend_title
    )
    assert len(header_only_model.electrical_devices) == 16
    assert header_only_model.attributes["pdf_electrical"][
        "legend_recognition"
    ]["regions"][0]["method"] == "symbol-function-table"

    # With all actual legend signals removed, nearby notes must not become a
    # legend heading. This also protects the #58 fail-closed behavior.
    notes_only = PdfElectricalDocument(
        source_id=extracted.source_id + ":notes-only",
        page_count=extracted.page_count,
        texts=tuple(
            observation
            for observation in extracted.texts
            if observation.text not in {
                "LEGEND",
                "SYMBOL",
                "FUNCTION",
                *expected_labels.values(),
            }
        ),
        symbols=extracted.symbols,
        vectors=extracted.vectors,
        page_provenance=extracted.page_provenance,
    )
    notes_only_model = ElectricalPdfImporter().import_document(notes_only)
    assert notes_only_model.attributes["pdf_electrical"][
        "legend_recognition"
    ]["regions"] == []

    validate_model(model)



def test_real_cad_glyph_variants_clear_ninety_percent_with_confidence() -> None:
    assert not REAL_CAD_GLYPH_FIXTURE.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        REAL_CAD_GLYPH_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-real-cad-glyphs",
    )
    repeated = extract_pdf(
        REAL_CAD_GLYPH_FIXTURE,
        source_id="fixture:geometry-only-power-sheet-real-cad-glyphs",
    )
    assert extracted == repeated

    model = ElectricalPdfImporter().import_document(extracted)
    shape_devices = _legend_shape_matched_devices(model)
    expected = [
        ("receptacle_duplex", 100.0, 520.0),
        ("receptacle_duplex", 300.0, 520.0),
        ("receptacle_quad", 100.0, 468.0),
        ("receptacle_quad", 300.0, 468.0),
        ("data_outlet", 100.0, 416.0),
        ("data_outlet", 300.0, 416.0),
        ("combination_outlet", 100.0, 364.0),
        ("combination_outlet", 300.0, 364.0),
        ("junction_box_power", 100.0, 312.0),
        ("junction_box_power", 300.0, 312.0),
        ("junction_box_data", 100.0, 260.0),
        ("junction_box_data", 300.0, 260.0),
        ("access_control_device", 100.0, 208.0),
        ("access_control_device", 300.0, 208.0),
        ("catv_outlet", 100.0, 156.0),
        ("catv_outlet", 300.0, 156.0),
        ("receptacle_duplex", 70.0, 92.0),
        ("receptacle_quad", 84.5, 92.0),
        ("data_outlet", 195.0, 92.0),
        ("combination_outlet", 209.825, 92.0),
        ("junction_box_power", 320.0, 92.0),
        ("junction_box_data", 334.5, 92.0),
        ("access_control_device", 445.0, 92.0),
        ("catv_outlet", 459.5, 92.0),
    ]

    unmatched_expected = list(expected)
    correct = 0
    for device in shape_devices:
        position = device.attributes["pdf_electrical"]["source_position_pt"]
        index = min(
            range(len(unmatched_expected)),
            key=lambda item_index: (
                (position["x"] - unmatched_expected[item_index][1]) ** 2
                + (position["y"] - unmatched_expected[item_index][2]) ** 2
            ),
        )
        expected_type, expected_x, expected_y = unmatched_expected.pop(index)
        assert math.hypot(
            position["x"] - expected_x,
            position["y"] - expected_y,
        ) <= 8.0
        correct += device.device_type == expected_type

        shape = device.attributes["pdf_electrical"]["shape_recognition"]
        diagnostics = shape["match_diagnostics"]
        assert diagnostics["score"] is not None
        assert diagnostics["margin"] is not None
        assert diagnostics["confidence"] == {
            "score": diagnostics["score"],
            "margin": diagnostics["margin"],
        }
        assert shape["confidence"] == diagnostics["confidence"]
        assert diagnostics["score"] >= pdf_electrical_importer._GLYPH_MATCH_ABSOLUTE_FLOOR
        assert (
            diagnostics["score"] >= pdf_electrical_importer._GLYPH_MATCH_STRONG_SCORE
            or diagnostics["margin"] >= pdf_electrical_importer._GLYPH_MATCH_MARGIN_MIN
            or diagnostics.get("tie_breaker") == "differentiating-stroke-count"
        )

    assert correct / len(expected) >= 0.90
    assert len(shape_devices) >= math.ceil(0.90 * len(expected))

    cleanup_actions = {
        action
        for device in shape_devices
        for action in device.attributes["pdf_electrical"]["shape_recognition"].get(
            "cluster_cleanup",
            (),
        )
    }
    assert {
        "removed-leader-lines",
        "split-oversized-connected-components",
        "merged-undersized-neighbor",
        "stripped-text-glyphs",
        "recorded-stripped-text-tags",
    } <= cleanup_actions
    assert any(
        "E1"
        in device.attributes["pdf_electrical"]["shape_recognition"].get("tags", ())
        for device in shape_devices
    )
    validate_model(model)


def _issue70_negative_probe_document(
    probe_name: str,
) -> PdfElectricalDocument:
    extracted = extract_pdf(
        NOTES_COLUMN_LEGEND_FIXTURE,
        source_id=f"fixture:issue70-negative:{probe_name}",
    )
    kept_vectors = []
    for vector in extracted.vectors:
        bbox = pdf_electrical_importer._vector_bbox(vector)
        extent = max(bbox[2] - bbox[0], bbox[3] - bbox[1])
        if bbox[0] >= 580.0 or extent > pdf_electrical_importer._GLYPH_PATH_MAX_EXTENT_PT:
            kept_vectors.append(vector)

    if probe_name == "north-arrow":
        probe_vectors = (
            PdfVectorPathObservation(
                element_id="p1:issue70:north:triangle",
                page=1,
                points_pt=((100.0, 506.0), (106.0, 494.0), (94.0, 494.0)),
                closed=True,
            ),
            PdfVectorPathObservation(
                element_id="p1:issue70:north:stem",
                page=1,
                points_pt=((100.0, 494.0), (100.0, 486.0)),
            ),
        )
    elif probe_name == "section-bubble":
        probe_vectors = (
            PdfVectorPathObservation(
                element_id="p1:issue70:section:ring",
                page=1,
                points_pt=tuple(
                    (
                        100.0 + 7.0 * math.cos(2.0 * math.pi * index / 12.0),
                        500.0 + 7.0 * math.sin(2.0 * math.pi * index / 12.0),
                    )
                    for index in range(12)
                ),
                closed=True,
            ),
            PdfVectorPathObservation(
                element_id="p1:issue70:section:divider",
                page=1,
                points_pt=((94.0, 500.0), (106.0, 500.0)),
            ),
        )
    elif probe_name == "keynote-hexagon":
        probe_vectors = (
            PdfVectorPathObservation(
                element_id="p1:issue70:keynote:hexagon",
                page=1,
                points_pt=tuple(
                    (
                        100.0 + 7.0 * math.cos(2.0 * math.pi * index / 6.0),
                        500.0 + 7.0 * math.sin(2.0 * math.pi * index / 6.0),
                    )
                    for index in range(6)
                ),
                closed=True,
            ),
        )
    else:  # pragma: no cover - test helper contract
        raise AssertionError(f"unknown probe {probe_name}")

    return PdfElectricalDocument(
        source_id=extracted.source_id,
        page_count=1,
        texts=tuple(
            observation
            for observation in extracted.texts
            if observation.x_pt >= 580.0
        ),
        symbols=(),
        vectors=tuple((*kept_vectors, *probe_vectors)),
        page_provenance=extracted.page_provenance,
    )


@pytest.mark.parametrize(
    "probe_name",
    ("north-arrow", "section-bubble", "keynote-hexagon"),
)
def test_issue70_non_device_symbol_probes_still_yield_zero_devices(
    probe_name: str,
) -> None:
    model = ElectricalPdfImporter().import_document(
        _issue70_negative_probe_document(probe_name)
    )
    assert model.electrical_devices == ()
    assert model.electrical_equipment == ()
    assert _legend_shape_matched_devices(model) == []



def test_homeruns_circuit_tags_and_panel_schedule_resolve_fail_closed() -> None:
    assert CIRCUIT_HOMERUN_FIXTURE.exists()
    assert not CIRCUIT_HOMERUN_FIXTURE.with_suffix(".expected.json").exists()

    extracted = extract_pdf(
        CIRCUIT_HOMERUN_FIXTURE,
        source_id="fixture:issue72-circuit-homeruns",
    )
    repeated = extract_pdf(
        CIRCUIT_HOMERUN_FIXTURE,
        source_id="fixture:issue72-circuit-homeruns",
    )
    assert extracted == repeated

    model = ElectricalPdfImporter().import_document(extracted)

    assert len(model.electrical_equipment) == 1
    assert model.electrical_equipment[0].equipment_type == "panelboard"
    assert model.electrical_equipment[0].name == "LP"
    assert {circuit.circuit_number for circuit in model.circuits} == {
        "1",
        "3",
        "5",
        "7",
    }
    assert len(model.circuits) == 4
    # Each circuit owns one panel source port. The three homerun circuits
    # share the same three loads but keep distinct load ports per circuit;
    # circuit 7 has one direct-tagged load.
    assert len(model.ports) == 14

    homeruns = [
        circuit for circuit in model.circuits if circuit.circuit_number in {"1", "3", "5"}
    ]
    direct = next(
        circuit for circuit in model.circuits if circuit.circuit_number == "7"
    )
    assert all(len(circuit.load_port_ids) == 3 for circuit in homeruns)
    assert len(direct.load_port_ids) == 1
    assert all(
        circuit.attributes["pdf_electrical"]["evidence_methods"]
        == ["pdf-homerun-annotation"]
        for circuit in homeruns
    )
    raceway_groups = {
        row["shared_raceway_group"]
        for circuit in homeruns
        for row in circuit.attributes["pdf_electrical"]["evidence"]
    }
    assert len(raceway_groups) == 1
    assert direct.attributes["pdf_electrical"]["evidence_methods"] == [
        "pdf-device-circuit-tag"
    ]
    assert all(
        row["schedule_validated"]
        for circuit in model.circuits
        for row in circuit.attributes["pdf_electrical"]["evidence"]
    )

    misses = model.attributes["pdf_electrical"]["unresolved_circuits"]
    reason_codes = {row.get("reason_code") for row in misses}
    # The dimension leader is an arrowed leader that touches no device, so
    # `arrow_not_associated_to_device` is its accurate code. `no_panel_token`
    # is reserved for an arrowed run that DOES reach a device but carries no
    # panel annotation; see
    # test_homerun_reaching_a_device_without_an_annotation_reports_no_panel_token.
    assert "arrow_not_associated_to_device" in reason_codes
    assert "panel_id_not_recognized" in reason_codes
    assert "circuit_outside_panel_schedule" in reason_codes
    assert all(circuit.circuit_number != "2" for circuit in model.circuits)
    assert all(circuit.circuit_number != "99" for circuit in model.circuits)
    assert all(
        circuit.name is None or not circuit.name.startswith("ZZ ")
        for circuit in model.circuits
    )

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\\n".join(error.message for error in errors)


def _write_circuit_probe_pdf(
    path: Path, body: bytes, *, schedule_cells: bool = True,
    schedule_divider: bool = True,
) -> None:
    """Write a one-page power sheet with explicit synthetic schedule cells.

    Source PDF only, per #60: the test reads it back through ``extract_pdf``
    and no paired ``.expected.json`` is ever written.
    """
    writer = PdfWriter()
    page = writer.add_blank_page(width=792, height=612)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    # Source-PDF schedule rows have separate number and description cells and
    # an explicit divider. Numbered notes do not get this source structure.
    cells = []
    row_positions = []
    if schedule_cells:
        for match in re.finditer(
            rb"1 0 0 1 ([\d.]+) ([\d.]+) Tm \((\d+) (RECEPTACLE LOAD|SPARE)\) Tj ET",
            body,
        ):
            x, y = float(match.group(1)), float(match.group(2))
            row_positions.append((x, y))
            body = body.replace(
                match.group(0),
                f"1 0 0 1 {x:g} {y:g} Tm ({match.group(3).decode()}) Tj ET\n"
                f"BT /F1 8 Tf 1 0 0 1 {x + 40:g} {y:g} Tm "
                f"({match.group(4).decode()}) Tj ET".encode(),
            )
        heading = re.search(
            rb"1 0 0 1 ([\d.]+) ([\d.]+) Tm \(PANEL [A-Z0-9_.-]+ SCHEDULE\) Tj",
            body,
        )
        if heading is not None and row_positions:
            row_positions.sort(key=lambda position: -position[1])
            frame_left = min(float(heading.group(1)), *(x for x, _y in row_positions)) - 10
            divider = frame_left + 40
            frame_right = max(x for x, _y in row_positions) + 150
            frame_top = float(heading.group(2)) + 10
            row_tops = [y + 5 for _x, y in row_positions]
            row_bottoms = row_tops[1:] + [row_positions[-1][1] - 5]
            frame_bottom = row_bottoms[-1]
            cells.append(
                f"BT /F1 8 Tf 1 0 0 1 {frame_left + 10:g} "
                f"{row_tops[0] + 5:g} Tm (CKT) Tj ET\n"
                f"BT /F1 8 Tf 1 0 0 1 {divider + 10:g} "
                f"{row_tops[0] + 5:g} Tm (LOAD) Tj ET\n".encode()
            )
            cells.append(
                f"{frame_left:g} {row_tops[0] + 10:g} "
                f"{frame_right - frame_left:g} {frame_top - row_tops[0] - 10:g} re S\n".encode()
            )
            for x0, x1 in ((frame_left, divider), (divider, frame_right)):
                cells.append(f"{x0:g} {row_tops[0]:g} {x1-x0:g} 10 re S\n".encode())
            for row_top, row_bottom in zip(row_tops, row_bottoms):
                for x0, x1 in ((frame_left, divider), (divider, frame_right)):
                    cells.append(f"{x0:g} {row_bottom:g} {x1-x0:g} {row_top-row_bottom:g} re S\n".encode())
            if schedule_divider:
                cells.append(f"{divider:g} {frame_bottom:g} m {divider:g} {row_tops[0]+10:g} l S\n".encode())
            cells.append(
                f"{frame_left:g} {frame_bottom:g} "
                f"{frame_right - frame_left:g} {frame_top - frame_bottom:g} re S\n".encode()
            )
    content = DecodedStreamObject()
    content.set_data(body + b"".join(cells))
    page[NameObject("/Contents")] = writer._add_object(content)
    with path.open("wb") as handle:
        writer.write(handle)


def _circuit_probe_model(
    path: Path, body: bytes, source_id: str, *, schedule_cells: bool = True,
    schedule_divider: bool = True,
):
    _write_circuit_probe_pdf(path, body, schedule_cells=schedule_cells,
                             schedule_divider=schedule_divider)
    assert not path.with_suffix(".expected.json").exists()
    return ElectricalPdfImporter().import_document(
        extract_pdf(path, source_id=source_id)
    )


def test_panel_prose_cannot_materialize_panelboards_from_source_pdf(tmp_path: Path) -> None:
    """Only compact source labels or labels with ratings identify equipment."""
    labels = (
        "PANEL LP",
        "PANEL DP 120/208V 3PH",
        "PANEL AS SHOWN",
        "PANEL TO",
        "PANEL ABOVE",
        "PANEL NEAR",
        "PANEL MOUNTING",
        "PANEL LOCATED AT WALL",
        "PANEL LOCATIONS ARE INDICATED",
        "PANEL DESIGNS ARE TYPICAL",
        "PANEL CEILINGS ARE HIGH",
        "PANEL ZZ IN ROOM",
    )
    body = b"".join(
        f"BT /F1 8 Tf 1 0 0 1 70 {550 - 25 * index} Tm ({label}) Tj ET\n".encode()
        for index, label in enumerate(labels)
    )
    model = _circuit_probe_model(
        tmp_path / "panel-labels-versus-prose.pdf", body,
        "fixture:issue72-panel-labels-versus-prose", schedule_cells=False,
    )
    assert sorted(e.name for e in model.electrical_equipment) == ["DP", "LP"]


def test_cad_status_prefixes_digit_leading_panels_and_quoted_equipment_labels(
    tmp_path: Path,
) -> None:
    """CAD status prefixes, digit-leading panel tags, and quoted tags materialize cleanly."""
    labels = (
        "(E)MAIN SWITCHBOARD 'SWB-1'",
        'XFMR "TX-1"',
        "(E)PNL 2H1",
        "(N)PANEL 1LV2",
        "(E)PNL A",
        "EXISTING PANEL B 120/208V 3PH",
        # Negative controls: bare numbers and ratings must not materialize equipment.
        "PANEL 2024",
        "SWITCHBOARD 200A",
        "TRANSFORMER 75 KVA",
    )
    body = b"".join(
        f"BT /F1 8 Tf 1 0 0 1 70 {550 - 25 * index} Tm ({label}) Tj ET\n".encode()
        for index, label in enumerate(labels)
    )
    model = _circuit_probe_model(
        tmp_path / "cad-prefixed-and-quoted-equipment.pdf",
        body,
        "fixture:cad-prefixed-and-quoted-equipment",
        schedule_cells=False,
    )
    extracted = sorted((e.equipment_type, e.name) for e in model.electrical_equipment)
    assert extracted == [
        ("panelboard", "1LV2"),
        ("panelboard", "2H1"),
        ("panelboard", "A"),
        ("panelboard", "B"),
        ("switchboard", "SWB-1"),
        ("transformer", "TX-1"),
    ]


def test_panel_prose_stamp_cannot_materialize_panelboard_from_source_pdf(
    tmp_path: Path,
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    annotations = ArrayObject()
    for index, (subject, contents) in enumerate((
        ("REVIEW STAMP", "PANEL LOCATED AT WALL"),
        ("PANEL NEAR", "REVIEWED"),
    )):
        annotation = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Stamp"),
            NameObject("/Rect"): ArrayObject([
                NumberObject(70), NumberObject(500 - 30 * index),
                NumberObject(120), NumberObject(520 - 30 * index),
            ]),
            NameObject("/NM"): TextStringObject(f"stable-stamp-{index}"),
            NameObject("/Subj"): TextStringObject(subject),
            NameObject("/Contents"): TextStringObject(contents),
        })
        annotations.append(writer._add_object(annotation))
    page[NameObject("/Annots")] = annotations
    path = tmp_path / "panel-prose-stamps.pdf"
    with path.open("wb") as handle:
        writer.write(handle)
    model = ElectricalPdfImporter().import_document(
        extract_pdf(path, source_id="fixture:issue72-panel-prose-stamps")
    )
    assert model.electrical_equipment == ()


def test_digit_leading_panel_schedule_and_spaced_homerun_tag_resolve_circuits(
    tmp_path: Path,
) -> None:
    """Digit-leading panel schedules and spaced homerun tags (e.g. ``2H1- 1``) resolve cleanly."""
    from oabm.importers.pdf_electrical.importer import _parse_explicit_circuit_tag

    model = _circuit_probe_model(
        tmp_path / "digit-leading-panel-and-spaced-homerun.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm ((E)PNL 2H1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (RECEPT1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 300 450 l S\n"
        b"294 446 m 300 450 l 294 454 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 255 460 Tm (2H1- 1) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL 2H1 SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n",
        "fixture:issue72-digit-leading-panel-spaced-homerun",
    )

    assert [entity.name for entity in model.electrical_equipment] == ["2H1"]
    assert [device.name for device in model.electrical_devices] == ["RECEPT1"]
    assert [circuit.circuit_number for circuit in model.circuits] == ["1"]

    # Multi-circuit spaced tag and pure-numeric negative control.
    assert _parse_explicit_circuit_tag(
        "1LV2- 1,3,5",
        recognized_panels={"1LV2"},
        schedule_circuits={"1LV2": {1, 3, 5}},
        confirmed_schedules={"1LV2"},
    ) == ("1LV2", (1, 3, 5), None)
    assert _parse_explicit_circuit_tag(
        "12-24",
        recognized_panels={"1LV2"},
        schedule_circuits={"1LV2": {1, 3, 5}},
        confirmed_schedules={"1LV2"},
    ) == (None, (), "no_panel_token")


def test_device_tag_sharing_a_panel_name_prefix_creates_no_circuit(
    tmp_path: Path,
) -> None:
    """A panel named ``EVSE`` must not turn ``EVSE-1`` into circuit 1.

    ``EVSE-1`` is a device identity tag and states no circuit assignment, so
    resolving it would invent a circuit number no annotation states.
    """
    model = _circuit_probe_model(
        tmp_path / "panel-name-collides-with-device-tag.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL EVSE 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL EVSE SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n",
        "fixture:issue72-panel-device-prefix-collision",
    )

    assert [entity.name for entity in model.electrical_equipment] == ["EVSE"]
    assert [device.name for device in model.electrical_devices] == ["EVSE-1"]
    assert model.circuits == ()
    assert model.ports == ()


def test_two_competing_homerun_annotations_resolve_no_circuit(
    tmp_path: Path,
) -> None:
    """An ambiguous homerun must not be rescued by the direct-tag pass.

    Both annotations are diagnosed as conflicting, and neither may then be
    re-read as a direct device circuit tag.
    """
    model = _circuit_probe_model(
        tmp_path / "competing-homerun-annotations.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 300 450 l S\n"
        b"294 446 m 300 450 l 294 454 l S\n"
        # Both annotations sit close enough to the device that the
        # direct-device-tag pass would otherwise pick them up.
        b"BT /F1 8 Tf 1 0 0 1 190 470 Tm (LP-1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 200 485 Tm (LP-3) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 495 Tm (3 RECEPTACLE LOAD) Tj ET\n",
        "fixture:issue72-competing-homerun-annotations",
    )

    assert model.circuits == ()
    assert model.ports == ()
    misses = model.attributes["pdf_electrical"]["unresolved_circuits"]
    conflicted = [
        row for row in misses if row.get("reason_code") == "conflicting_homerun_annotations"
    ]
    assert {row["source_text"] for row in conflicted} == {"LP-1", "LP-3"}
    # The conflicted texts must not reappear as resolved direct tags.
    assert all(row["status"] == "unresolved" for row in conflicted)


def test_malformed_circuit_list_fails_closed_instead_of_resolving_prefix(
    tmp_path: Path,
) -> None:
    """``LP-1,X`` must not silently resolve as ``LP-1``."""
    model = _circuit_probe_model(
        tmp_path / "unparseable-circuit-list.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 300 450 l S\n"
        b"294 446 m 300 450 l 294 454 l S\n"
        b"BT /F1 9 Tf 1 0 0 1 305 452 Tm (LP-1,X) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n",
        "fixture:issue72-unparseable-circuit-list",
    )

    assert model.circuits == ()
    assert model.ports == ()
    misses = model.attributes["pdf_electrical"]["unresolved_circuits"]
    assert any(row.get("reason_code") == "unparseable_circuit_list" for row in misses)
    assert all(row.get("circuit_numbers") != [1] for row in misses)


@pytest.mark.parametrize("annotation", ["LP-1/3", "LP-1&3", "LP-1-3"])
def test_unparsed_circuit_list_separator_fails_closed_instead_of_dropping_circuits(
    tmp_path: Path,
    annotation: str,
) -> None:
    """``LP-1/3`` names circuits 1 and 3; resolving only circuit 1 drops 3."""
    model = _circuit_probe_model(
        tmp_path / "separator-circuit-list.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 300 450 l S\n"
        b"294 446 m 300 450 l 294 454 l S\n"
        b"BT /F1 9 Tf 1 0 0 1 305 452 Tm (" + annotation.encode() + b") Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 495 Tm (3 RECEPTACLE LOAD) Tj ET\n",
        "fixture:issue72-separator-circuit-list",
    )

    assert model.circuits == ()
    assert model.ports == ()
    misses = model.attributes["pdf_electrical"]["unresolved_circuits"]
    assert any(row.get("reason_code") == "unparseable_circuit_list" for row in misses)
    assert all(row.get("circuit_numbers") != [1] for row in misses)


def test_homerun_reaching_a_device_without_an_annotation_reports_no_panel_token(
    tmp_path: Path,
) -> None:
    """An arrowed run that reaches a device but names no panel fails closed.

    This is the case #72 means by `no panel token`: a homerun IS found, and the
    part that failed is the missing panel designation. An arrowed leader that
    reaches no device at all is a dimension or annotation leader and gets
    `arrow_not_associated_to_device` instead.
    """
    model = _circuit_probe_model(
        tmp_path / "homerun-without-annotation.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 300 450 l S\n"
        b"294 446 m 300 450 l 294 454 l S\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n",
        "fixture:issue72-homerun-without-annotation",
    )

    assert model.circuits == ()
    assert model.ports == ()
    misses = model.attributes["pdf_electrical"]["unresolved_circuits"]
    assert any(row.get("reason_code") == "no_panel_token" for row in misses)


def test_unclaimed_closed_path_touching_branch_fails_closed(tmp_path: Path) -> None:
    """A device's own outline is lawful; a separate crossing enclosure is not."""
    base = (
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 300 450 l S\n"
        b"294 446 m 300 450 l 294 454 l S\n"
        b"BT /F1 9 Tf 1 0 0 1 305 452 Tm (LP-1) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n"
    )
    clean = _circuit_probe_model(
        tmp_path / "device-outline-only.pdf", base, "fixture:issue72-device-outline-only"
    )
    assert [circuit.circuit_number for circuit in clean.circuits] == ["1"]

    crossing = _circuit_probe_model(
        tmp_path / "unclaimed-closed-crossing.pdf",
        base + b"235 430 30 40 re S\n",
        "fixture:issue72-unclaimed-closed-crossing",
    )
    assert crossing.circuits == ()
    assert crossing.ports == ()
    assert any(
        row.get("reason_code") == "branch_run_not_isolated"
        and row.get("cycle_element_id")
        for row in crossing.attributes["pdf_electrical"]["unresolved_circuits"]
    )


def test_schedule_row_position_cannot_validate_an_absent_circuit(tmp_path: Path) -> None:
    """Moving the same schedule row cannot turn LP-99 into a valid circuit."""
    for delta in (239, 240, 241, 242):
        row_y = 550 - delta
        model = _circuit_probe_model(
            tmp_path / f"schedule-row-delta-{delta}.pdf",
            b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
            b"175 445 10 10 re S\n"
            b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-99) Tj ET\n"
            b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n"
            + f"BT /F1 8 Tf 1 0 0 1 600 {row_y} Tm (1 RECEPTACLE LOAD) Tj ET\n".encode(),
            f"fixture:issue72-schedule-row-delta-{delta}",
        )
        assert model.circuits == (), f"LP-99 resolved when schedule row moved {delta} pt"
        assert any(
            row.get("source_text") == "LP-99"
            and row.get("reason_code") in {
                "circuit_outside_panel_schedule", "schedule_structure_not_confirmed"
            }
            for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
        )


def test_unrelated_numbered_note_cannot_validate_a_panel_circuit(tmp_path: Path) -> None:
    """A note in another column or a separated block is not a schedule row."""
    body = (
        b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-99) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 525 Tm (1 RECEPTACLE LOAD) Tj ET\n"
    )
    for label, extra in (
        ("control", b""),
        ("unrelated-99", b"BT /F1 8 Tf 1 0 0 1 60 120 Tm (99 DETAIL NOTE) Tj ET\n"),
        ("unrelated-42", b"BT /F1 8 Tf 1 0 0 1 60 120 Tm (42 DETAIL NOTE) Tj ET\n"),
        ("aligned-but-separated", b"BT /F1 8 Tf 1 0 0 1 600 120 Tm (99 DETAIL NOTE) Tj ET\n"),
        ("aligned-before-row", b"BT /F1 8 Tf 1 0 0 1 600 540 Tm (99 DETAIL NOTE) Tj ET\n"),
        ("aligned-near-row", b"BT /F1 8 Tf 1 0 0 1 600 528 Tm (99 DETAIL NOTE) Tj ET\n"),
        (
            "boxed-note-with-page-border",
            b"BT /F1 8 Tf 1 0 0 1 600 120 Tm (99 DETAIL NOTE) Tj ET\n"
            b"595 115 145 10 re S\n"
            b"5 5 780 600 re S\n",
        ),
        (
            "full-column-box-with-page-border",
            b"BT /F1 8 Tf 1 0 0 1 600 120 Tm (99 DETAIL NOTE) Tj ET\n"
            b"590 115 160 10 re S\n"
            b"5 5 780 600 re S\n",
        ),
        (
            "full-column-box-with-notes-frame",
            b"BT /F1 8 Tf 1 0 0 1 600 120 Tm (99 DETAIL NOTE) Tj ET\n"
            b"590 115 160 10 re S\n"
            b"590 100 160 460 re S\n",
        ),
    ):
        model = _circuit_probe_model(
            tmp_path / f"schedule-note-{label}.pdf",
            body + extra,
            f"fixture:issue72-schedule-note-{label}",
        )
        assert model.circuits == (), label
        assert any(
            row.get("source_text") == "LP-99"
            and row.get("reason_code") in {
                "circuit_outside_panel_schedule", "schedule_structure_not_confirmed"
            }
            for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
        ), label

    spare = _circuit_probe_model(
        tmp_path / "ruled-spare-row.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-1) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 525 Tm (1 SPARE) Tj ET\n",
        "fixture:issue72-ruled-spare-row",
    )
    assert [circuit.circuit_number for circuit in spare.circuits] == ["1"]

    valid = _circuit_probe_model(
        tmp_path / "schedule-cell-real-circuit.pdf",
        body.replace(b"(LP-99)", b"(LP-1)"),
        "fixture:issue72-schedule-cell-real-circuit",
    )
    assert [circuit.circuit_number for circuit in valid.circuits] == ["1"]

    distant_row = _circuit_probe_model(
        tmp_path / "distant-cell-plus-numbered-note.pdf",
        body.replace(b"600 525 Tm (1 RECEPTACLE LOAD)", b"600 250 Tm (1 RECEPTACLE LOAD)")
        + b"BT /F1 8 Tf 1 0 0 1 600 10 Tm (99 DETAIL NOTE) Tj ET\n",
        "fixture:issue72-distant-cell-plus-numbered-note",
    )
    assert distant_row.circuits == ()
    assert any(
        row.get("source_text") == "LP-99"
        and row.get("reason_code") == "circuit_outside_panel_schedule"
        for row in distant_row.attributes["pdf_electrical"]["unresolved_circuits"]
    )

    # A tall same-width notes frame is not schedule ownership by itself,
    # even when it contains the heading and a boxed numbered note.
    standalone = _circuit_probe_model(
        tmp_path / "standalone-notes-frame.pdf",
        body
        + b"BT /F1 8 Tf 1 0 0 1 600 540 Tm (CKT LOAD) Tj ET\n"
        + b"590 530 160 30 re S\n"
        + b"590 520 160 10 re S\n"
        + b"BT /F1 8 Tf 1 0 0 1 600 120 Tm (99 DETAIL NOTE) Tj ET\n"
        + b"590 115 160 10 re S\n"
        + b"590 100 160 460 re S\n",
        "fixture:issue72-standalone-notes-frame",
        schedule_cells=False,
    )
    assert standalone.circuits == ()
    assert any(
        row.get("source_text") == "LP-99"
        and row.get("reason_code") == "schedule_structure_not_confirmed"
        for row in standalone.attributes["pdf_electrical"]["unresolved_circuits"]
    )
    standalone_valid = _circuit_probe_model(
        tmp_path / "standalone-notes-frame-valid.pdf",
        body.replace(b"(LP-99)", b"(LP-1)")
        + b"BT /F1 8 Tf 1 0 0 1 600 540 Tm (CKT LOAD) Tj ET\n"
        + b"590 530 160 30 re S\n"
        + b"590 520 160 10 re S\n"
        + b"BT /F1 8 Tf 1 0 0 1 600 120 Tm (99 DETAIL NOTE) Tj ET\n"
        + b"590 115 160 10 re S\n"
        + b"590 100 160 460 re S\n",
        "fixture:issue72-standalone-notes-frame-valid",
        schedule_cells=False,
    )
    assert standalone_valid.circuits == ()
    assert any(row.get("reason") == "schedule found, structure not confirmed"
               for row in standalone_valid.attributes["pdf_electrical"]["unresolved_circuits"])


def test_moving_a_complete_ruled_schedule_does_not_change_its_circuit(
    tmp_path: Path,
) -> None:
    """Source-drawn grid edges, not a point-distance cutoff, own the row."""
    for y in (525, 524, 250):
        model = _circuit_probe_model(
            tmp_path / f"translated-ruled-schedule-{y}.pdf",
            b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
            b"175 445 10 10 re S\n"
            b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-1) Tj ET\n"
            b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n"
            + f"BT /F1 8 Tf 1 0 0 1 600 {y} Tm (1 RECEPTACLE LOAD) Tj ET\n".encode(),
            f"fixture:issue72-translated-ruled-schedule-{y}",
        )
        assert [circuit.circuit_number for circuit in model.circuits] == ["1"], y


def test_ruled_note_block_is_not_a_panel_schedule_load_row(tmp_path: Path) -> None:
    """A note label stays a note even inside a schedule-shaped outline."""
    for label, note, extra in (
        ("bare", b"99 DETAIL NOTE", b""),
        ("general-notes", b"99 DETAIL NOTE", b"BT /F1 8 Tf 1 0 0 1 600 300 Tm (GENERAL NOTES) Tj ET\n"),
        ("keynote", b"99 KEYNOTE", b""),
        ("key-notes", b"99 KEYNOTE", b"BT /F1 8 Tf 1 0 0 1 600 300 Tm (KEY NOTES) Tj ET\n"),
        ("detail-callout", b"99 DETAIL CALLOUT", b""),
    ):
        model = _circuit_probe_model(
            tmp_path / f"ruled-note-block-{label}.pdf",
            b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
            b"175 445 10 10 re S\n"
            b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-99) Tj ET\n"
            b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 600 120 Tm (" + note + b") Tj ET\n"
            b"590 125 160 435 re S\n"
            b"590 115 160 10 re S\n"
            b"590 100 160 460 re S\n"
            + extra,
            f"fixture:issue72-ruled-note-block-{label}",
            schedule_cells=False,
        )
        assert model.circuits == (), label
        assert any(
            row.get("source_text") == "LP-99"
            and row.get("reason_code") == "schedule_structure_not_confirmed"
            for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
        ), label


def test_unruled_numeric_text_cannot_validate_a_present_schedule(tmp_path: Path) -> None:
    """A heading plus a number or isolated box do not prove table ownership."""
    body = (
        b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-1) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 525 Tm (1 RECEPTACLE LOAD) Tj ET\n"
    )
    for label, extra in (
        ("unruled", b""),
        ("isolated-box", b"595 520 145 10 re S\n"),
    ):
        model = _circuit_probe_model(
            tmp_path / f"{label}-schedule-number.pdf",
            body + extra,
            f"fixture:issue72-{label}-schedule-number",
            schedule_cells=False,
        )
        assert model.circuits == (), label
        assert any(
            row.get("source_text") == "LP-1"
            and row.get("reason_code") == "schedule_structure_not_confirmed"
            for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
        ), label


def test_single_column_circuit_load_notes_is_present_but_unconfirmed(tmp_path: Path) -> None:
    """A tall notes box cannot certify LP-99 without separate source columns."""
    model = _circuit_probe_model(
        tmp_path / "single-column-circuit-load-notes.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-99) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 535 Tm (CIRCUIT LOAD NOTES) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 120 Tm (99 KEYNOTE) Tj ET\n"
        b"590 125 160 435 re S\n590 115 160 10 re S\n590 100 160 460 re S\n",
        "fixture:issue72-single-column-circuit-load-notes",
        schedule_cells=False,
    )
    assert model.circuits == ()
    assert model.attributes["pdf_electrical"]["panel_schedules"]["LP"] == {
        "status": "structure_not_confirmed", "circuits": [],
        "reason": "schedule found, structure not confirmed",
    }
    assert any(
        row.get("source_text") == "LP-99"
        and row.get("reason_code") == "schedule_structure_not_confirmed"
        and row.get("reason") == "schedule found, structure not confirmed"
        for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
    )


def test_separate_column_boxes_without_source_divider_do_not_validate(tmp_path: Path) -> None:
    body = (
        b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-1) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 525 Tm (1 RECEPTACLE LOAD) Tj ET\n"
    )
    model = _circuit_probe_model(
        tmp_path / "no-source-divider.pdf", body, "fixture:issue72-no-divider",
        schedule_divider=False,
    )
    assert model.circuits == ()
    assert model.attributes["pdf_electrical"]["panel_schedules"]["LP"]["status"] == "structure_not_confirmed"
    assert any(row.get("reason_code") == "schedule_structure_not_confirmed"
               for row in model.attributes["pdf_electrical"]["unresolved_circuits"])


def test_unparsed_present_schedule_does_not_become_absent(tmp_path: Path) -> None:
    """A visible schedule with no parseable rows cannot waive validation."""
    model = _circuit_probe_model(
        tmp_path / "schedule-heading-without-rows.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 560 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 9 Tf 1 0 0 1 192 451 Tm (LP-1) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 550 Tm (PANEL LP SCHEDULE) Tj ET\n",
        "fixture:issue72-schedule-heading-without-rows",
    )
    assert model.circuits == ()
    assert any(
        row.get("source_text") == "LP-1"
        and row.get("reason_code") == "schedule_structure_not_confirmed"
        for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
    )


def test_arrow_and_branch_scale_do_not_set_hard_cutoffs(tmp_path: Path) -> None:
    """V shape and positive branch length matter, not a fixed point size."""
    for name, end_x, arrow in (
        ("short-branch", 183.9, b"178 448 m 183.9 450 l 178 452 l S\n"),
        ("small-arrow-base", 300.0, b"294 448.05 m 300 450 l 294 451.95 l S\n"),
        ("large-arrow-legs", 300.0, b"286 448 m 300 450 l 286 452 l S\n"),
    ):
        model = _circuit_probe_model(
            tmp_path / f"scaled-{name}.pdf",
            b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
            b"175 445 10 10 re S\n"
            + f"180 450 m {end_x} 450 l S\n".encode()
            + arrow
            + f"BT /F1 9 Tf 1 0 0 1 {end_x + 5} 452 Tm (LP-1) Tj ET\n".encode()
            + b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n",
            f"fixture:issue72-scaled-{name}",
        )
        assert [circuit.circuit_number for circuit in model.circuits] == ["1"], name


def test_direct_tag_beyond_old_fixed_radius_can_resolve(tmp_path: Path) -> None:
    """A corroborated direct tag uses the lane's annotation association rule."""
    model = _circuit_probe_model(
        tmp_path / "direct-tag-dx-43.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 9 Tf 1 0 0 1 213 451 Tm (LP-1) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n",
        "fixture:issue72-direct-tag-dx-43",
    )
    assert [circuit.circuit_number for circuit in model.circuits] == ["1"]


def test_lawful_tee_serving_two_devices_still_resolves(tmp_path: Path) -> None:
    """Branch wiring tees. That must not be mistaken for architecture.

    A run that splits to serve two devices is ordinary, lawful wiring. An
    earlier version of the isolation guard rejected any component containing a
    degree-3 junction, which is exactly what a tee is, so it discarded valid
    circuits the same way the arbitrary size and reach cutoffs did before it.

    The guard now keys on cycles instead: wiring distributes radially and never
    loops back on itself, while architectural linework encloses space. This
    pins the lawful side of that distinction.
    """
    model = _circuit_probe_model(
        tmp_path / "lawful-tee.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"BT /F1 8 Tf 1 0 0 1 170 392 Tm (EVSE-2) Tj ET\n"
        b"175 375 10 10 re S\n"
        b"180 450 m 260 450 l S\n"
        b"180 380 m 260 380 l S\n"
        b"260 450 m 260 380 l S\n"
        b"260 415 m 340 415 l S\n"
        b"334 411 m 340 415 l 334 419 l S\n"
        b"BT /F1 9 Tf 1 0 0 1 345 417 Tm (LP-1) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n",
        "fixture:issue72-lawful-tee",
    )

    assert {circuit.circuit_number for circuit in model.circuits} == {"1"}
    circuit = model.circuits[0]
    assert len(circuit.load_port_ids) == 2, (
        "both devices on the teed run belong to the circuit"
    )
    assert not [
        row
        for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
        if row.get("reason_code") == "branch_run_not_isolated"
    ]


def test_tee_drawn_as_three_segments_from_one_point_still_resolves(
    tmp_path: Path,
) -> None:
    """The natural way to draw a tee must resolve too.

    Three segments leaving a single point is how a tap is normally drawn, and
    it is the case that killed the first two versions of this guard. Each
    segment touches the other two, so a graph whose nodes are VECTORS sees a
    triangle and calls it a loop. With contact points as nodes it is one node
    of degree three: a tree, and lawful.
    """
    model = _circuit_probe_model(
        tmp_path / "tee-three-segments-one-point.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 600 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 700 600 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 700 575 Tm (1 RECEPTACLE LOAD) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 130 417 Tm (EVSE-1) Tj ET\n"
        b"135 395 10 10 re S\n"
        b"140 400 m 220 400 l S\n"
        b"220 400 m 300 460 l S\n"
        b"220 400 m 300 340 l S\n"
        b"294 456 m 300 460 l 292 461 l S\n"
        b"BT /F1 9 Tf 1 0 0 1 308 462 Tm (LP-1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 295 337 Tm (EVSE-2) Tj ET\n"
        b"295 335 10 10 re S\n",
        "fixture:issue72-tee-three-segments",
    )

    assert model.circuits, (
        "three segments leaving one point is a tap, not an enclosure"
    )
    assert not [
        row
        for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
        if row.get("reason_code") == "branch_run_not_isolated"
    ]


def test_collinear_run_with_a_drafting_gap_is_not_read_as_a_loop(
    tmp_path: Path,
) -> None:
    """A small gap in one run must not look like an enclosure.

    Component assembly joins path ends within the snap tolerance, so two
    collinear segments with a drafting gap are one run, and the isolation check
    has to agree. Clustering their contact points by rounding into fixed bins
    does not agree: two points a hair under the tolerance apart can straddle a
    bin boundary, split into two nodes, and turn that single run into a
    two-edge "loop" which is then rejected.

    Geometry from the review that found it. The gaps sit either side of the
    boundary on purpose.
    """
    for gap_start, gap_end in ((180.0, 183.5), (181.0, 184.0), (180.0, 180.5)):
        model = _circuit_probe_model(
            tmp_path / f"drafting-gap-{gap_start}-{gap_end}.pdf",
            b"BT /F1 10 Tf 1 0 0 1 55 650 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
            b"BT /F1 10 Tf 1 0 0 1 700 650 Tm (PANEL LP SCHEDULE) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 700 625 Tm (1 RECEPTACLE LOAD) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 110 400 Tm (EVSE-1) Tj ET\n"
            b"105 390 10 10 re S\n"
            + f"110 400 m {gap_start} 400 l S\n".encode()
            + f"{gap_end} 400 m 260 400 l S\n".encode()
            + b"254 396 m 260 400 l 254 404 l S\n"
            b"BT /F1 9 Tf 1 0 0 1 268 402 Tm (LP-1) Tj ET\n",
            f"fixture:issue72-drafting-gap-{gap_start}-{gap_end}",
        )
        gap = round(gap_end - gap_start, 2)
        assert model.circuits, f"a {gap} pt gap broke one run into a loop"
        assert not [
            row
            for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
            if row.get("reason_code") == "branch_run_not_isolated"
        ], f"a {gap} pt gap was misread as enclosed area"


def test_overprinted_duplicate_strokes_do_not_read_as_an_enclosure(
    tmp_path: Path,
) -> None:
    """The same edge drawn twice encloses nothing.

    Exported CAD routinely paints a line more than once, sometimes offset by a
    fraction of a point. Those are parallel edges between the same two nodes,
    and parallel edges bound zero area, so they must not be mistaken for a
    loop.

    Two things make that work: each member contributes its own midpoint as a
    node, so coincident strokes collapse onto one edge while two genuinely
    different paths between the same ends keep distinct midpoints; and an edge
    already drawn is not counted a second time.
    """
    for label, second in (
        ("exact", "140 400 m 220 400 l S\n"),
        ("offset-1pt", "140 401 m 220 401 l S\n"),
    ):
        model = _circuit_probe_model(
            tmp_path / f"duplicate-stroke-{label}.pdf",
            b"BT /F1 10 Tf 1 0 0 1 55 650 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
            b"BT /F1 10 Tf 1 0 0 1 800 650 Tm (PANEL LP SCHEDULE) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 800 625 Tm (1 RECEPTACLE LOAD) Tj ET\n"
            b"BT /F1 8 Tf 1 0 0 1 130 404 Tm (EVSE-1) Tj ET\n"
            b"135 395 10 10 re S\n"
            b"140 400 m 220 400 l S\n"
            + second.encode()
            + b"214 396 m 220 400 l 214 404 l S\n"
            b"BT /F1 9 Tf 1 0 0 1 228 402 Tm (LP-1) Tj ET\n",
            f"fixture:issue72-duplicate-stroke-{label}",
        )

        assert model.circuits, f"{label} duplicate stroke was read as an enclosure"
        assert not [
            row
            for row in model.attributes["pdf_electrical"]["unresolved_circuits"]
            if row.get("reason_code") == "branch_run_not_isolated"
        ], f"{label} duplicate stroke wrongly rejected"


def test_branch_run_absorbed_into_a_wall_network_fails_closed(
    tmp_path: Path,
) -> None:
    """A run that has walked into the architecture must never become a circuit.

    Geometry taken from the independent review that found this defect: a short
    real branch crosses an OPEN wall grid carrying eleven further recognized
    loads. Without the guard the importer produces one circuit with twelve
    loads and no diagnostic at all.

    Two things this pins deliberately. The linework is open, so a rule that
    only inspected closed paths missed it, which is what the first version of
    this guard did. And the reject is structural rather than a size cutoff:
    branch wiring is radial and never closes a loop, while a wall grid
    encloses space and therefore does.

    Must not depend on any pilot's counts, and must keep holding until the
    full discriminator in #76 lands.
    """
    body = [
        b"BT /F1 10 Tf 1 0 0 1 70 600 Tm (PANEL LP 120/208V 3PH) Tj ET\n",
        b"BT /F1 10 Tf 1 0 0 1 700 600 Tm (PANEL LP SCHEDULE) Tj ET\n",
        b"BT /F1 8 Tf 1 0 0 1 700 575 Tm (1 RECEPTACLE LOAD) Tj ET\n",
        # the genuine short branch, arrowed and annotated
        b"BT /F1 8 Tf 1 0 0 1 130 417 Tm (EVSE-1) Tj ET\n",
        b"135 395 10 10 re S\n",
        b"140 400 m 230 400 l S\n",
        b"224 396 m 230 400 l 224 404 l S\n",
        b"BT /F1 9 Tf 1 0 0 1 238 402 Tm (LP-1) Tj ET\n",
    ]
    # An open wall mesh the branch crosses. No closed paths anywhere in it.
    for x in (180, 260, 340, 420, 500, 580, 660):
        body.append(f"{x} 260 m {x} 540 l S\n".encode())
    for y in (300, 400, 500):
        body.append(f"180 {y} m 660 {y} l S\n".encode())
    # Further recognized loads sitting on the grid, which a bogus circuit
    # would sweep up.
    positions = [
        (255, 300), (335, 300), (415, 300), (495, 300),
        (575, 300), (655, 300), (255, 500), (335, 500),
        (415, 500), (495, 500), (575, 500),
    ]
    for index, (cx, cy) in enumerate(positions, start=2):
        body.append(
            f"BT /F1 8 Tf 1 0 0 1 {cx - 5} {cy + 17} Tm (EVSE-{index}) Tj ET\n".encode()
        )
        body.append(f"{cx - 5} {cy - 5} 10 10 re S\n".encode())

    model = _circuit_probe_model(
        tmp_path / "branch-absorbed-into-wall-network.pdf",
        b"".join(body),
        "fixture:issue72-branch-absorbed-into-network",
    )

    # Twelve devices are recognized; the point is that none of them get
    # circuited off geometry that is not wiring.
    assert len(model.electrical_devices) == 12
    assert model.circuits == (), (
        "a run absorbed into looping architecture must not circuit the devices "
        "that sprawl happened to cover"
    )
    assert model.ports == ()
    misses = model.attributes["pdf_electrical"]["unresolved_circuits"]
    rejected = [
        row for row in misses if row.get("reason_code") == "branch_run_not_isolated"
    ]
    assert rejected, "the absorbed run must be rejected explicitly, not silently"
    assert all(row.get("cycle_element_id") for row in rejected)


def test_circuit_homerun_fixture_is_a_structurally_valid_pdf() -> None:
    """The committed fixture must parse without reader error recovery.

    It was previously written with a wrong ``/Length`` and an unusable xref,
    so ``extract_pdf`` only succeeded because pypdf silently repaired it.
    """
    reader = PdfReader(str(CIRCUIT_HOMERUN_FIXTURE), strict=True)
    assert len(reader.pages) == 1


def test_unresolved_legend_glyph_records_nearest_two_match_diagnostics() -> None:
    extracted = extract_pdf(
        LEGEND_SHAPE_FIXTURE,
        source_id="fixture:legend-shape-match-diagnostics",
    )
    model = ElectricalPdfImporter().import_document(extracted)
    unresolved = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "vector_cluster"
        and item.get("reason")
        == "glyph cluster has no unique matching type in the sheet legend"
    ]
    assert unresolved
    for item in unresolved:
        diagnostics = item["match_diagnostics"]
        assert diagnostics == item["recognition_provenance"]["match_diagnostics"]
        assert diagnostics["nearest_prototype"] is not None
        assert diagnostics["score"] is not None
        assert diagnostics["second_best"] is not None
        assert diagnostics["non_unique_reason"]


@pytest.mark.parametrize(
    "fixture",
    tuple(sorted(FIXTURE_DIR.glob("*.pdf")))
    + tuple(sorted(FIXTURE_DIR.glob("*.json"))),
    ids=lambda path: path.name,
)
def test_every_unresolved_vector_cluster_has_issue68_match_diagnostics(
    fixture: Path,
) -> None:
    document = (
        extract_pdf(fixture, source_id=f"fixture:{fixture.stem}:issue68-diagnostics")
        if fixture.suffix == ".pdf"
        else PdfElectricalDocument.from_dict(
            json.loads(fixture.read_text(encoding="utf-8"))
        )
    )
    model = ElectricalPdfImporter().import_document(document)
    unresolved = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("kind") == "vector_cluster"
    ]
    required = {
        "nearest_type",
        "nearest_score",
        "second_type",
        "second_score",
        "threshold",
        "absolute_floor",
        "margin_threshold",
        "strong_score_threshold",
        "margin",
        "confidence",
        "reason",
        "bbox_size_pt",
        "stroke_count",
    }
    allowed_reasons = {
        "below threshold",
        "tie within margin",
        "cluster too large",
        "cluster too small",
        "contains text",
    }
    for item in unresolved:
        diagnostics = item["match_diagnostics"]
        assert required <= diagnostics.keys()
        assert diagnostics["threshold"] == pdf_electrical_importer._GLYPH_MATCH_SCORE_MIN
        assert (
            diagnostics["absolute_floor"]
            == pdf_electrical_importer._GLYPH_MATCH_ABSOLUTE_FLOOR
        )
        assert (
            diagnostics["margin_threshold"]
            == pdf_electrical_importer._GLYPH_MATCH_MARGIN_MIN
        )
        assert (
            diagnostics["strong_score_threshold"]
            == pdf_electrical_importer._GLYPH_MATCH_STRONG_SCORE
        )
        assert diagnostics["confidence"] == {
            "score": diagnostics["score"],
            "margin": diagnostics["margin"],
        }
        assert diagnostics["reason"] in allowed_reasons
        assert set(diagnostics["bbox_size_pt"]) == {"width", "height"}
        assert diagnostics["bbox_size_pt"]["width"] >= 0.0
        assert diagnostics["bbox_size_pt"]["height"] >= 0.0
        assert diagnostics["stroke_count"] >= 1


@pytest.mark.parametrize(
    ("code", "expected_type", "x_pt", "y_pt"),
    (
        ("J", "junction_box_power", 84.0, 280.0),
        ("JB", "junction_box_power", 84.0, 280.0),
        ("D", "data_outlet", 84.0, 390.0),
        ("DATA", "data_outlet", 84.0, 390.0),
        ("QUADRUPLEX", "receptacle_quad", 300.0, 500.0),
    ),
)
def test_square_annotation_legend_codes_classify_without_text_duplicates(
    code: str,
    expected_type: str,
    x_pt: float,
    y_pt: float,
) -> None:
    extracted = extract_pdf(
        NOTES_COLUMN_LEGEND_FIXTURE,
        source_id=f"fixture:annotation-code-{code.lower()}",
    )
    element_id = f"p1:annotation:issue68:{code.lower()}"
    symbol = PdfSymbolObservation(
        element_id=element_id,
        page=1,
        name="/Square",
        x_pt=x_pt,
        y_pt=y_pt,
        source_kind="annotation:square",
        metadata={"contents": code},
    )
    code_text = PdfTextObservation(
        element_id=f"{element_id}:text",
        page=1,
        text=code,
        x_pt=x_pt,
        y_pt=y_pt,
    )
    document = replace(
        extracted,
        symbols=tuple((*extracted.symbols, symbol)),
        texts=tuple((*extracted.texts, code_text)),
    )
    model = ElectricalPdfImporter().import_document(document)
    matched = [
        device
        for device in model.electrical_devices
        if any(
            provenance.source_element_id == element_id
            and provenance.method == "annotation-code"
            for provenance in device.provenance
        )
    ]
    assert len(matched) == 1
    assert matched[0].device_type == expected_type
    assert matched[0].attributes["pdf_electrical"]["annotation_code"] == code
    assert matched[0].attributes["pdf_electrical"]["status"] == "E"

    unresolved_ids = {
        item.get("source_element_id")
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
    }
    assert element_id not in unresolved_ids
    assert code_text.element_id not in unresolved_ids


def test_unmatched_square_annotation_code_remains_unresolved_with_code() -> None:
    extracted = extract_pdf(
        NOTES_COLUMN_LEGEND_FIXTURE,
        source_id="fixture:annotation-code-unmatched",
    )
    unmatched = PdfSymbolObservation(
        element_id="p1:annotation:9999",
        page=1,
        name="/Square",
        x_pt=520.0,
        y_pt=500.0,
        source_kind="annotation:square",
        metadata={"contents": "ZZ"},
    )
    document = replace(
        extracted,
        symbols=tuple((*extracted.symbols, unmatched)),
    )
    model = ElectricalPdfImporter().import_document(document)
    rows = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("source_element_id") == unmatched.element_id
    ]
    assert len(rows) == 1
    assert rows[0]["kind"] == "symbol"
    assert rows[0]["annotation_code"] == "ZZ"
    assert rows[0]["annotation_code_recognition"]["normalized_code"] == "ZZ"
    assert rows[0]["status"] == "unresolved_classification"



@pytest.mark.parametrize(
    ("fixture", "rotation"),
    (
        (INNER_VIEW_BORDER_LEGEND_FIXTURE, 0),
        (INNER_VIEW_BORDER_ROTATED_LEGEND_FIXTURE, 270),
    ),
)
def test_notes_column_legend_uses_outer_sheet_border_not_inner_view_border(
    fixture: Path,
    rotation: int,
) -> None:
    assert fixture.exists()
    assert not fixture.with_suffix(".expected.json").exists()

    source_id = "fixture:geometry-only-power-sheet-inner-view-border-legend"
    extracted = extract_pdf(fixture, source_id=source_id)
    repeated = extract_pdf(fixture, source_id=source_id)
    assert extracted == repeated
    assert extracted.page_provenance == {
        1: {
            "page_rotation": rotation,
            "displayed_page_width_pt": 792.0,
            "displayed_page_height_pt": 612.0,
            "coordinate_space": "displayed",
        }
    }

    media_box = (0.0, 0.0, 792.0, 612.0)
    frame = pdf_electrical_importer._page_frame_bbox(
        extracted.vectors,
        page=1,
        media_box_pt=media_box,
    )
    assert frame == pytest.approx((18.0, 18.0, 774.0, 594.0))

    def vector_bbox(
        vector: PdfVectorPathObservation,
    ) -> tuple[float, float, float, float]:
        xs = [point[0] for point in vector.points_pt]
        ys = [point[1] for point in vector.points_pt]
        return min(xs), min(ys), max(xs), max(ys)

    # The plan viewport is intentionally the only large closed rectangle.
    # The actual sheet edge is four independent long rules.
    assert any(
        vector.closed
        and vector_bbox(vector) == pytest.approx((40.0, 260.0, 560.0, 580.0))
        for vector in extracted.vectors
    )
    sheet_edges = {
        ((18.0, 18.0), (774.0, 18.0)),
        ((774.0, 18.0), (774.0, 594.0)),
        ((774.0, 594.0), (18.0, 594.0)),
        ((18.0, 594.0), (18.0, 18.0)),
    }
    extracted_open_edges = {
        vector.points_pt
        for vector in extracted.vectors
        if not vector.closed and vector.points_pt in sheet_edges
    }
    assert extracted_open_edges == sheet_edges

    model = ElectricalPdfImporter().import_document(extracted)
    lane = model.attributes["pdf_electrical"]
    assert len(model.electrical_devices) == 6
    assert len(model.electrical_devices) > 2
    assert {
        device.device_type
        for device in model.electrical_devices
    } == {
        "receptacle",
        "junction_box",
        "luminaire",
        "disconnect",
        "switch",
        "evse",
    }
    regions = lane["legend_recognition"]["regions"]
    assert len(regions) == 1
    assert regions[0]["method"] == "symbol-function-table"
    assert regions[0]["heading_text"] == "LEGEND"
    assert regions[0]["row_count"] == 6
    assert regions[0]["classified_row_count"] == 6
    assert lane["legend_recognition"]["frame_rederivations"] == []
    validate_model(model)


def test_page_frame_falls_back_to_media_box_when_only_inner_view_border_exists() -> None:
    extracted = extract_pdf(
        INNER_VIEW_BORDER_LEGEND_FIXTURE,
        source_id="fixture:inner-view-border-media-fallback",
    )
    outer_edges = {
        ((18.0, 18.0), (774.0, 18.0)),
        ((774.0, 18.0), (774.0, 594.0)),
        ((774.0, 594.0), (18.0, 594.0)),
        ((18.0, 594.0), (18.0, 18.0)),
    }
    without_sheet_border = tuple(
        vector
        for vector in extracted.vectors
        if vector.points_pt not in outer_edges
    )

    frame = pdf_electrical_importer._page_frame_bbox(
        without_sheet_border,
        page=1,
        media_box_pt=(0.0, 0.0, 792.0, 612.0),
    )
    assert frame == (0.0, 0.0, 792.0, 612.0)


def _with_zero_page_rotation(value):
    if isinstance(value, dict):
        return {
            key: (
                0
                if key == "page_rotation"
                else _with_zero_page_rotation(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_with_zero_page_rotation(item) for item in value]
    return value


def _device_rotation_signature(
    model: BuildingModel,
) -> list[tuple[str, str | None, str | None]]:
    return sorted(
        (
            device.device_type,
            device.attributes["pdf_electrical"].get("status"),
            device.attributes["pdf_electrical"].get("status_meaning"),
        )
        for device in model.electrical_devices
    )


@pytest.mark.parametrize(
    ("fixture_stem", "original_fixture"),
    ROTATED_LEGEND_FIXTURES,
)
@pytest.mark.parametrize("rotation", (90, 270))
def test_rotated_power_sheet_matches_unrotated_displayed_space(
    fixture_stem: str,
    original_fixture: Path,
    rotation: int,
) -> None:
    rotated_fixture = FIXTURE_DIR / f"{fixture_stem}-rotate-{rotation}.pdf"
    assert rotated_fixture.exists()
    assert not rotated_fixture.with_suffix(".expected.json").exists()

    source_id = f"fixture:{fixture_stem}:rotation-regression"
    original = extract_pdf(original_fixture, source_id=source_id)
    rotated = extract_pdf(rotated_fixture, source_id=source_id)

    assert original.page_provenance == {
        1: {
            "page_rotation": 0,
            "displayed_page_width_pt": 792.0,
            "displayed_page_height_pt": 612.0,
            "coordinate_space": "displayed",
        }
    }
    assert rotated.page_provenance == {
        1: {
            "page_rotation": rotation,
            "displayed_page_width_pt": 792.0,
            "displayed_page_height_pt": 612.0,
            "coordinate_space": "displayed",
        }
    }

    # The copies store their source content sideways and use /Rotate to display
    # exactly like the original. Extraction must erase that storage difference
    # before legend detection, clustering, and geometry identity see it.
    assert replace(rotated, page_provenance=original.page_provenance) == original

    original_model = ElectricalPdfImporter().import_document(original)
    rotated_model = ElectricalPdfImporter().import_document(rotated)

    assert (
        rotated_model.attributes["pdf_electrical"]["legend_recognition"]
        == original_model.attributes["pdf_electrical"]["legend_recognition"]
    )
    assert len(rotated_model.electrical_devices) == len(
        original_model.electrical_devices
    )
    assert _device_rotation_signature(rotated_model) == _device_rotation_signature(
        original_model
    )

    rotated_page_provenance = [
        provenance
        for provenance in rotated_model.provenance
        if provenance.method == "pypdf-page-display-normalization"
    ]
    assert len(rotated_page_provenance) == 1
    assert rotated_page_provenance[0].page == 1
    assert rotated_page_provenance[0].attributes["page_rotation"] == rotation

    # This compares canonical IDs, entity provenance, legend provenance,
    # status provenance, source geometry fingerprints, and all other model data.
    # Only the source page's recorded rotation may differ.
    assert _with_zero_page_rotation(rotated_model.to_dict()) == (
        _with_zero_page_rotation(original_model.to_dict())
    )
    validate_model(rotated_model)


def test_explicit_page_transform_is_applied_after_display_rotation_normalization() -> None:
    source_id = "fixture:notes-column-explicit-displayed-transform"
    original = extract_pdf(NOTES_COLUMN_LEGEND_FIXTURE, source_id=source_id)
    rotated = extract_pdf(
        FIXTURE_DIR / "geometry-only-power-sheet-notes-column-legend-rotate-270.pdf",
        source_id=source_id,
    )
    frame_id = stable_id("frame", source_id)
    transform = PdfPageTransform(
        frame_id=frame_id,
        m11_m_per_pt=0.0,
        m12_m_per_pt=-POINT_TO_M,
        m21_m_per_pt=POINT_TO_M,
        m22_m_per_pt=0.0,
        tx_m=17.0,
        ty_m=23.0,
    )

    original_model = ElectricalPdfImporter().import_document(
        original,
        page_transforms={1: transform},
    )
    rotated_model = ElectricalPdfImporter().import_document(
        rotated,
        page_transforms={1: transform},
    )

    assert _with_zero_page_rotation(rotated_model.to_dict()) == (
        _with_zero_page_rotation(original_model.to_dict())
    )
    assert rotated_model.coordinate_system.frame_id == frame_id
    assert rotated_model.attributes["pdf_electrical"]["page_transforms_supplied"] is True
    assert rotated_model.attributes["pdf_electrical"]["registration_mode"] == (
        "explicit-page-transforms"
    )


def test_cad_export_bezier_and_filled_paths_survive_electrical_extraction() -> None:
    document = extract_pdf(
        CAD_GEOMETRY_FIXTURE,
        source_id="fixture:cad-export-geometry-only",
    )
    repeated = extract_pdf(
        CAD_GEOMETRY_FIXTURE,
        source_id="fixture:cad-export-geometry-only",
    )

    assert document == repeated
    assert not document.texts
    assert not document.symbols
    assert len(document.vectors) == 11
    assert [vector.metadata["paint_operator"] for vector in document.vectors] == [
        *("S",) * 9,
        "f",
        "f*",
    ]

    curve = document.vectors[0]
    assert curve.metadata["geometry_kind"] == "bezier-flattened"
    assert curve.metadata["curve_flatten_steps"] == 8
    assert curve.metadata["curve_commands"] == [
        {
            "operator": "c",
            "control_points_pt": [[34.0, 24.0], [48.0, 38.0]],
            "end_pt": [66.0, 38.0],
        },
        {
            "operator": "c",
            "control_points_pt": [[78.0, 38.0], [90.0, 24.0]],
            "end_pt": [108.0, 24.0],
        },
    ]
    assert len(curve.points_pt) == 17
    assert curve.points_pt[0] == (18.0, 24.0)
    assert curve.points_pt[4] == pytest.approx((41.25, 31.0))
    assert curve.points_pt[8] == (66.0, 38.0)
    assert curve.points_pt[12] == pytest.approx((84.75, 31.0))
    assert curve.points_pt[-1] == (108.0, 24.0)
    assert curve.points_pt[4] != pytest.approx((42.0, 31.0))

    wall_faces = document.vectors[1:9]
    assert all(vector.closed is False for vector in wall_faces)
    assert {vector.points_pt for vector in wall_faces} == {
        ((40.0, 40.0), (240.0, 40.0)),
        ((40.0, 44.0), (240.0, 44.0)),
        ((236.0, 40.0), (236.0, 140.0)),
        ((240.0, 40.0), (240.0, 140.0)),
        ((40.0, 136.0), (240.0, 136.0)),
        ((40.0, 140.0), (240.0, 140.0)),
        ((40.0, 40.0), (40.0, 140.0)),
        ((44.0, 40.0), (44.0, 140.0)),
    }

    assert document.vectors[9].closed is True
    assert document.vectors[9].points_pt == (
        (132.0, 24.0),
        (154.0, 24.0),
        (154.0, 46.0),
        (132.0, 46.0),
    )
    filled_curve = document.vectors[10]
    assert filled_curve.closed is True
    assert filled_curve.metadata["geometry_kind"] == "bezier-flattened"
    assert filled_curve.metadata["curve_commands"] == [
        {
            "operator": "c",
            "control_points_pt": [[42.0, 118.0], [66.0, 118.0]],
            "end_pt": [84.0, 92.0],
        },
        {
            "operator": "c",
            "control_points_pt": [[102.0, 66.0], [126.0, 66.0]],
            "end_pt": [144.0, 92.0],
        },
    ]
    assert len(filled_curve.points_pt) == 19
    assert filled_curve.points_pt[0] == (24.0, 92.0)
    assert filled_curve.points_pt[4] == pytest.approx((54.0, 111.5))
    assert filled_curve.points_pt[8] == (84.0, 92.0)
    assert filled_curve.points_pt[12] == pytest.approx((114.0, 72.5))
    assert filled_curve.points_pt[16:] == (
        (144.0, 92.0),
        (144.0, 124.0),
        (24.0, 124.0),
    )


def test_bezier_vector_is_not_reinterpreted_as_straight_topology() -> None:
    extracted = extract_pdf(
        CAD_GEOMETRY_FIXTURE,
        source_id="fixture:cad-export-geometry-only",
    )
    curve = extracted.vectors[0]
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:bezier-topology-fail-closed",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:panel",
                    "page": 1,
                    "text": "PANEL LP",
                    "x_pt": 18.0,
                    "y_pt": 24.0,
                },
                {
                    "element_id": "p1:text:load",
                    "page": 1,
                    "text": "EVSE-1",
                    "x_pt": 108.0,
                    "y_pt": 24.0,
                },
            ],
            "vectors": [
                {
                    "element_id": curve.element_id,
                    "page": curve.page,
                    "points_pt": [list(point) for point in curve.points_pt],
                    "closed": curve.closed,
                    "source_kind": curve.source_kind,
                    "metadata": dict(curve.metadata),
                }
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert len(model.electrical_equipment) == 1
    assert len(model.electrical_devices) == 1
    assert not model.ports
    assert not model.circuits
    assert not model.routes
    assert model.attributes["pdf_electrical"]["unresolved_topology"] == []


def test_v_and_y_bezier_controls_survive_extraction(tmp_path: Path) -> None:
    path = tmp_path / "bezier-shorthands.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=160, height=100)
    content = DecodedStreamObject()
    content.set_data(
        b"10 10 m 20 30 40 40 v S\n"
        b"60 10 m 70 30 90 40 y S\n"
    )
    page[NameObject("/Contents")] = writer._add_object(content)
    with path.open("wb") as handle:
        writer.write(handle)

    document = extract_pdf(path, source_id="fixture:bezier-shorthands")

    assert len(document.vectors) == 2
    first, second = document.vectors
    assert first.metadata["curve_commands"] == [
        {
            "operator": "v",
            "control_points_pt": [[10.0, 10.0], [20.0, 30.0]],
            "end_pt": [40.0, 40.0],
        }
    ]
    assert second.metadata["curve_commands"] == [
        {
            "operator": "y",
            "control_points_pt": [[70.0, 30.0], [90.0, 40.0]],
            "end_pt": [90.0, 40.0],
        }
    ]
    assert len(first.points_pt) == 9
    assert len(second.points_pt) == 9


def test_device_text_rules_do_not_match_longer_nontechnical_words() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:nontechnical-word-prefixes",
            "page_count": 1,
            "texts": [
                {"element_id": "t1", "page": 1, "text": "RECORD", "x_pt": 10, "y_pt": 10},
                {"element_id": "t2", "page": 1, "text": "RECESSED", "x_pt": 20, "y_pt": 20},
                {"element_id": "t3", "page": 1, "text": "LIGHTING", "x_pt": 30, "y_pt": 30},
                {"element_id": "t4", "page": 1, "text": "LIGHTINGS", "x_pt": 40, "y_pt": 40},
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert not model.electrical_devices
    assert not model.electrical_equipment


def test_generic_device_class_labels_remain_unresolved_without_instance_identity() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:generic-device-labels",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:left",
                    "page": 1,
                    "text": "GFCI",
                    "x_pt": 100.0,
                    "y_pt": 200.0,
                },
                {
                    "element_id": "p1:text:right",
                    "page": 1,
                    "text": "GFCI",
                    "x_pt": 300.0,
                    "y_pt": 200.0,
                },
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert not model.electrical_devices
    unresolved = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("reason")
        == "generic device class label has no stable instance identity"
    ]
    assert len(unresolved) == 2


def test_explicit_instance_hints_materialize_repeated_generic_devices_deterministically() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:hinted-generic-devices",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:left",
                    "page": 1,
                    "text": "GFCI",
                    "x_pt": 100.0,
                    "y_pt": 200.0,
                },
                {
                    "element_id": "p1:text:right",
                    "page": 1,
                    "text": "GFCI",
                    "x_pt": 300.0,
                    "y_pt": 200.0,
                },
            ],
        }
    )
    hints = (
        ElectricalInstanceHint(
            identity_key="receptacle:left",
            page=1,
            entity_kind="device",
            canonical_type="receptacle",
            tag="R-LEFT",
            x_pt=100.0,
            y_pt=200.0,
            source_element_id="p1:text:left",
            confidence=0.99,
        ),
        ElectricalInstanceHint(
            identity_key="receptacle:right",
            page=1,
            entity_kind="device",
            canonical_type="receptacle",
            tag="R-RIGHT",
            x_pt=300.0,
            y_pt=200.0,
            source_element_id="p1:text:right",
            confidence=0.99,
        ),
    )

    first = ElectricalPdfImporter(instance_hints=hints).import_document(document)
    reordered = ElectricalPdfImporter(instance_hints=tuple(reversed(hints))).import_document(
        PdfElectricalDocument(
            source_id=document.source_id,
            page_count=document.page_count,
            texts=tuple(reversed(document.texts)),
        )
    )

    assert {item.name for item in first.electrical_devices} == {"R-LEFT", "R-RIGHT"}
    assert {item.id for item in first.electrical_devices} == {
        item.id for item in reordered.electrical_devices
    }
    assert first.to_json() == reordered.to_json()
    assert all(
        any(source.source_kind == "caller-instance-hint" for source in item.provenance)
        for item in first.electrical_devices
    )
    assert not first.attributes["pdf_electrical"]["unresolved_observations"]


def test_instance_hint_rejects_mismatched_source_type() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:hint-source-type-mismatch",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:light",
                    "page": 1,
                    "text": "LIGHT",
                    "x_pt": 100.0,
                    "y_pt": 100.0,
                }
            ],
        }
    )
    hint = ElectricalInstanceHint(
        identity_key="receptacle:one",
        page=1,
        entity_kind="device",
        canonical_type="receptacle",
        x_pt=100.0,
        y_pt=100.0,
        source_element_id="p1:text:light",
    )

    model = ElectricalPdfImporter(instance_hints=(hint,)).import_document(document)

    assert not model.electrical_devices
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    rejected = [
        item
        for item in unresolved
        if item.get("status") == "rejected_instance_hint"
    ]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "claimed source semantics do not match instance hint"
    assert any(
        item.get("source_element_id") == "p1:text:light"
        and item.get("status") == "unresolved_identity"
        for item in unresolved
    )


def test_instance_hint_rejects_mismatched_source_location() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:hint-source-location-mismatch",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:receptacle",
                    "page": 1,
                    "text": "GFCI",
                    "x_pt": 100.0,
                    "y_pt": 100.0,
                }
            ],
        }
    )
    hint = ElectricalInstanceHint(
        identity_key="receptacle:one",
        page=1,
        entity_kind="device",
        canonical_type="receptacle",
        x_pt=140.0,
        y_pt=100.0,
        source_element_id="p1:text:receptacle",
    )

    model = ElectricalPdfImporter(instance_hints=(hint,)).import_document(document)

    assert not model.electrical_devices
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    rejected = [
        item
        for item in unresolved
        if item.get("status") == "rejected_instance_hint"
    ]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "claimed source position does not agree with instance hint"
    assert any(
        item.get("source_element_id") == "p1:text:receptacle"
        and item.get("status") == "unresolved_identity"
        for item in unresolved
    )


def test_instance_hint_duplicate_source_claims_fail_closed_deterministically() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:duplicate-hint-source-claim",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:receptacle",
                    "page": 1,
                    "text": "GFCI",
                    "x_pt": 100.0,
                    "y_pt": 100.0,
                }
            ],
        }
    )
    hints = (
        ElectricalInstanceHint(
            identity_key="receptacle:left",
            page=1,
            entity_kind="device",
            canonical_type="receptacle",
            tag="R-LEFT",
            x_pt=100.0,
            y_pt=100.0,
            source_element_id="p1:text:receptacle",
        ),
        ElectricalInstanceHint(
            identity_key="receptacle:right",
            page=1,
            entity_kind="device",
            canonical_type="receptacle",
            tag="R-RIGHT",
            x_pt=100.0,
            y_pt=100.0,
            source_element_id="p1:text:receptacle",
        ),
    )

    first = ElectricalPdfImporter(instance_hints=hints).import_document(document)
    reordered = ElectricalPdfImporter(instance_hints=tuple(reversed(hints))).import_document(
        document
    )

    assert first.to_json() == reordered.to_json()
    assert not first.electrical_devices
    unresolved = first.attributes["pdf_electrical"]["unresolved_observations"]
    rejected = [
        item
        for item in unresolved
        if item.get("status") == "rejected_instance_hint"
    ]
    assert len(rejected) == 2
    assert {
        item["reason"] for item in rejected
    } == {"claimed source element is claimed by multiple instance hints"}
    assert all(
        item["claiming_hint_identity_keys"]
        == ["receptacle:left", "receptacle:right"]
        for item in rejected
    )
    assert any(
        item.get("source_element_id") == "p1:text:receptacle"
        and item.get("status") == "unresolved_identity"
        for item in unresolved
    )


def test_rejected_instance_hint_preserves_original_source_semantics() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:rejected-hint-preserves-source",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:panel",
                    "page": 1,
                    "text": "PANEL LP",
                    "x_pt": 10.0,
                    "y_pt": 10.0,
                }
            ],
        }
    )
    hint = ElectricalInstanceHint(
        identity_key="receptacle:one",
        page=1,
        entity_kind="device",
        canonical_type="receptacle",
        x_pt=10.0,
        y_pt=10.0,
        source_element_id="p1:text:panel",
    )

    model = ElectricalPdfImporter(instance_hints=(hint,)).import_document(document)

    assert not model.electrical_devices
    assert len(model.electrical_equipment) == 1
    panel = model.electrical_equipment[0]
    assert panel.equipment_type == "panelboard"
    assert panel.name == "LP"
    assert {
        item.source_element_id for item in panel.provenance
    } == {"p1:text:panel"}
    assert panel.attributes["pdf_electrical"]["stable_identity_key"] == (
        "tag:equipment:panelboard:LP"
    )
    rejected = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("status") == "rejected_instance_hint"
    ]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "claimed source semantics do not match instance hint"


def test_instance_hint_rejects_source_that_already_has_stable_semantic_identity() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:hint-not-needed-for-stable-source",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:evse",
                    "page": 1,
                    "text": "EVSE-1",
                    "x_pt": 100.0,
                    "y_pt": 100.0,
                }
            ],
        }
    )
    hint = ElectricalInstanceHint(
        identity_key="evse:caller-owned",
        page=1,
        entity_kind="device",
        canonical_type="evse",
        tag="HINTED-EVSE",
        x_pt=100.0,
        y_pt=100.0,
        source_element_id="p1:text:evse",
    )

    model = ElectricalPdfImporter(instance_hints=(hint,)).import_document(document)

    assert [item.name for item in model.electrical_devices] == ["EVSE-1"]
    assert model.electrical_devices[0].attributes["pdf_electrical"][
        "stable_identity_key"
    ] == "tag:device:evse:EVSE-1"
    rejected = [
        item
        for item in model.attributes["pdf_electrical"]["unresolved_observations"]
        if item.get("status") == "rejected_instance_hint"
    ]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == (
        "claimed source already has stable semantic identity and does not need an "
        "instance hint"
    )


def test_instance_hint_accepts_compatible_identityless_symbol_claim() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "fixture:hinted-identityless-symbol",
            "page_count": 1,
            "symbols": [
                {
                    "element_id": "p1:symbol:evse",
                    "page": 1,
                    "name": "/EVSE1",
                    "x_pt": 100.0,
                    "y_pt": 100.0,
                }
            ],
        }
    )
    hint = ElectricalInstanceHint(
        identity_key="evse:west",
        page=1,
        entity_kind="device",
        canonical_type="evse",
        tag="EVSE-WEST",
        x_pt=100.0,
        y_pt=100.0,
        source_element_id="p1:symbol:evse",
        confidence=0.99,
    )

    model = ElectricalPdfImporter(instance_hints=(hint,)).import_document(document)

    assert [item.name for item in model.electrical_devices] == ["EVSE-WEST"]
    device = model.electrical_devices[0]
    assert device.attributes["pdf_electrical"]["stable_identity_key"] == "hint:evse:west"
    assert device.attributes["pdf_electrical"]["source_element_ids"] == [
        "p1:symbol:evse"
    ]
    assert {
        item.source_kind for item in device.provenance
    } == {"caller-instance-hint"}
    assert not model.attributes["pdf_electrical"]["unresolved_observations"]


def test_instance_hint_rejects_unknown_claimed_source_element() -> None:
    document = PdfElectricalDocument(
        source_id="fixture:stale-instance-hint",
        page_count=1,
    )
    hint = ElectricalInstanceHint(
        identity_key="device:one",
        page=1,
        entity_kind="device",
        canonical_type="receptacle",
        x_pt=100.0,
        y_pt=100.0,
        source_element_id="p1:text:missing",
    )

    with pytest.raises(ElectricalPdfError, match="unknown source element"):
        ElectricalPdfImporter(instance_hints=(hint,)).import_document(document)


def test_fixture_emits_canonical_equipment_devices_circuit_and_metadata() -> None:
    model = ElectricalPdfImporter().import_document(
        _load_fixture("synthetic-sheet-e1.json")
    )

    assert len(model.electrical_equipment) == 1
    assert len(model.electrical_devices) == 1
    assert len(model.ports) == 2
    assert len(model.circuits) == 1
    assert not model.levels
    assert not model.spaces
    assert not model.walls
    assert not model.routes

    panel = model.electrical_equipment[0]
    evse = model.electrical_devices[0]
    circuit = model.circuits[0]

    assert panel.equipment_type == "panelboard"
    assert panel.name == "LP"
    assert panel.level_id is None
    assert panel.space_id is None
    assert panel.host_id is None

    assert evse.device_type == "evse"
    assert evse.name == "EVSE-1"
    assert evse.host_id is None
    lane = evse.attributes["pdf_electrical"]
    assert lane["mounting_height_m"] == 1.2192
    assert lane["host_hint"] == "wall"
    assert lane["spatial_status"] == "single-page-local-unregistered"
    assert lane["symbol_names"] == ["/EVSE1"]
    assert "NOTE: EVSE SHALL BE WALL MOUNTED" in lane["annotations"]
    assert 0.0 < evse.confidence <= 1.0
    provenance_methods = {item.method for item in evse.provenance}
    assert {
        "pdf-text-pattern",
        "pdf-symbol-catalog",
        "pdf-nearby-annotation",
    }.issubset(provenance_methods)
    assert all(
        item.source_id == "synthetic:electrical-sheet-e1" and item.page == 1
        for item in evse.provenance
    )
    assert evse.pose.position.x == 300.0 * POINT_TO_M
    assert evse.pose.position.y == 500.0 * POINT_TO_M
    assert evse.pose.position.z == 0.0

    assert circuit.circuit_number == "12"
    assert circuit.voltage_v == 240.0
    assert circuit.poles == 2
    assert circuit.confidence == 0.92
    assert circuit.provenance[0].method == "pdf-circuit-text-link"
    assert circuit.provenance[0].confidence == 0.92
    assert circuit.source_port_id in {port.id for port in model.ports}
    assert set(circuit.load_port_ids).issubset({port.id for port in model.ports})
    assert model.attributes["pdf_electrical"]["registration_pending"] is True

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_ambiguity_and_incomplete_circuit_are_preserved_without_inventing_links() -> None:
    model = ElectricalPdfImporter().import_document(
        _load_fixture("ambiguous-sheet-e1.json")
    )

    assert len(model.electrical_devices) == 1
    assert not model.electrical_equipment
    assert not model.ports
    assert not model.circuits

    receptacle = model.electrical_devices[0]
    lane = receptacle.attributes["pdf_electrical"]
    assert lane["mounting_height_candidates_m"] == [1.2192, 1.3716]
    assert lane["mounting_height_status"] == "ambiguous"

    model_lane = model.attributes["pdf_electrical"]
    assert len(model_lane["unresolved_observations"]) == 1
    unresolved_symbol = model_lane["unresolved_observations"][0]
    assert unresolved_symbol["name"] == "/SW"
    candidate_types = {
        (item["entity_kind"], item["canonical_type"])
        for item in unresolved_symbol["classification_candidates"]
    }
    assert candidate_types == {
        ("device", "switch"),
        ("equipment", "switchboard"),
    }

    assert len(model_lane["unresolved_circuits"]) == 1
    unresolved_circuit = model_lane["unresolved_circuits"][0]
    assert unresolved_circuit["circuit_number"] == "7"
    assert unresolved_circuit["missing"] == ["source_panel"]


def test_stable_identity_and_output_are_repeatable_across_observation_order() -> None:
    document = _load_fixture("synthetic-sheet-e1.json")
    reversed_document = PdfElectricalDocument(
        source_id=document.source_id,
        page_count=document.page_count,
        texts=tuple(reversed(document.texts)),
        symbols=tuple(reversed(document.symbols)),
    )

    first = ElectricalPdfImporter().import_document(document)
    second = ElectricalPdfImporter().import_document(reversed_document)

    assert first.to_json() == second.to_json()
    assert [item.id for item in first.electrical_equipment] == [
        item.id for item in second.electrical_equipment
    ]
    assert [item.id for item in first.electrical_devices] == [
        item.id for item in second.electrical_devices
    ]
    assert [item.id for item in first.circuits] == [item.id for item in second.circuits]


def test_pdf_extraction_and_import_work_end_to_end(tmp_path: Path) -> None:
    pdf_path = tmp_path / "synthetic-electrical.pdf"
    _write_synthetic_pdf(pdf_path)

    extracted = extract_pdf(pdf_path, source_id="synthetic:e2e")
    assert extracted.page_count == 1
    assert any(item.name == "/EVSE1" for item in extracted.symbols)
    assert any("PANEL LP" in item.text for item in extracted.texts)
    assert any(
        item.points_pt == ((72.0, 700.0), (200.0, 500.0))
        and not item.closed
        for item in extracted.vectors
    )

    model = ElectricalPdfImporter().import_pdf(
        pdf_path,
        source_id="synthetic:e2e",
    )
    assert len(model.electrical_equipment) == 1
    assert len(model.electrical_devices) == 1
    assert len(model.circuits) == 1
    assert model.electrical_devices[0].attributes["pdf_electrical"]["symbol_names"] == [
        "/EVSE1"
    ]

    reparsed = BuildingModel.from_json(model.to_json())
    assert reparsed.to_dict() == model.to_dict()


def test_pdf_extraction_collapses_consecutive_duplicate_vector_points(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "duplicate-vector-point.pdf"
    _write_synthetic_pdf(pdf_path, duplicate_vector_point=True)

    extracted = extract_pdf(
        pdf_path,
        source_id="synthetic:duplicate-vector-point",
    )

    assert any(
        item.points_pt == ((72.0, 700.0), (200.0, 500.0))
        and not item.closed
        for item in extracted.vectors
    )
    model = ElectricalPdfImporter().import_document(extracted)
    assert len(model.circuits) == 1
    validate_model(model)


def test_unrecognized_graphic_is_preserved_as_unresolved_source_observation() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:unknown-symbol",
            "page_count": 1,
            "symbols": [
                {
                    "element_id": "p1:xobject:1",
                    "page": 1,
                    "name": "/SYM42",
                    "x_pt": 10,
                    "y_pt": 20,
                }
            ],
        }
    )
    model = ElectricalPdfImporter().import_document(document)

    assert not model.electrical_devices
    assert not model.electrical_equipment
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert unresolved == [
        {
            "kind": "symbol",
            "page": 1,
            "source_element_id": "p1:xobject:1",
            "name": "/SYM42",
            "source_kind": "form-xobject",
            "position_pt": {"x": 10.0, "y": 20.0},
            "classification_candidates": [],
            "metadata": {},
        }
    ]


def test_circuit_callout_does_not_materialize_phantom_objects() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:circuit-reference-only",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:0010",
                    "page": 1,
                    "text": "PANEL LP CKT 12 -> EVSE-1 240V 2P",
                    "x_pt": 120,
                    "y_pt": 620,
                }
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert not model.electrical_equipment
    assert not model.electrical_devices
    assert not model.ports
    assert not model.circuits

    unresolved = model.attributes["pdf_electrical"]["unresolved_circuits"]
    assert len(unresolved) == 1
    assert unresolved[0]["panel_tag"] == "LP"
    assert unresolved[0]["load_ids"] == []
    assert unresolved[0]["missing"] == ["source_panel", "load"]


def test_feet_inches_mounting_height_is_not_double_counted() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:feet-inches-mounting",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:0010",
                    "page": 1,
                    "text": "EVSE-1 4'-0\" AFF WALL MTD",
                    "x_pt": 200,
                    "y_pt": 300,
                }
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert len(model.electrical_devices) == 1
    lane = model.electrical_devices[0].attributes["pdf_electrical"]
    assert lane["mounting_height_m"] == 1.2192
    assert "mounting_height_candidates_m" not in lane


def test_semantic_ids_survive_unrelated_pdf_text_and_graphics_edits(tmp_path: Path) -> None:
    original_path = tmp_path / "original.pdf"
    edited_path = tmp_path / "edited.pdf"
    _write_synthetic_pdf(original_path)
    _write_synthetic_pdf(edited_path, unrelated_prefix=True)

    original_extracted = extract_pdf(original_path, source_id="synthetic:stable-edit")
    edited_extracted = extract_pdf(edited_path, source_id="synthetic:stable-edit")

    original_evse_text = next(
        item for item in original_extracted.texts if "EVSE-1" in item.text and "CKT" not in item.text
    )
    edited_evse_text = next(
        item for item in edited_extracted.texts if "EVSE-1" in item.text and "CKT" not in item.text
    )
    original_symbol = next(item for item in original_extracted.symbols if item.name == "/EVSE1")
    edited_symbol = next(item for item in edited_extracted.symbols if item.name == "/EVSE1")
    assert original_evse_text.element_id != edited_evse_text.element_id
    assert original_symbol.element_id != edited_symbol.element_id

    original = ElectricalPdfImporter().import_document(original_extracted)
    edited = ElectricalPdfImporter().import_document(edited_extracted)

    assert [item.id for item in original.electrical_equipment] == [
        item.id for item in edited.electrical_equipment
    ]
    assert [item.id for item in original.electrical_devices] == [
        item.id for item in edited.electrical_devices
    ]
    assert [item.id for item in original.ports] == [item.id for item in edited.ports]
    assert [item.id for item in original.circuits] == [item.id for item in edited.circuits]


def test_repeated_semantic_circuit_callouts_merge_loads_and_evidence() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:repeated-circuit",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:0010",
                    "page": 1,
                    "text": "PANEL LP 120/240V 1PH",
                    "x_pt": 72,
                    "y_pt": 700,
                },
                {
                    "element_id": "p1:text:0020",
                    "page": 1,
                    "text": "EVSE-1",
                    "x_pt": 200,
                    "y_pt": 500,
                },
                {
                    "element_id": "p1:text:0030",
                    "page": 1,
                    "text": "EVSE-2",
                    "x_pt": 300,
                    "y_pt": 500,
                },
                {
                    "element_id": "p1:text:0040",
                    "page": 1,
                    "text": "PANEL LP CKT 12 -> EVSE-1 240V 2P",
                    "x_pt": 72,
                    "y_pt": 650,
                },
                {
                    "element_id": "p1:text:0050",
                    "page": 1,
                    "text": "PANEL LP CKT 12 -> EVSE-2 240V 2P",
                    "x_pt": 72,
                    "y_pt": 625,
                },
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert len(model.circuits) == 1
    circuit = model.circuits[0]
    assert len(circuit.load_port_ids) == 2
    assert {item.source_element_id for item in circuit.provenance} == {
        "p1:text:0040",
        "p1:text:0050",
    }
    evidence = circuit.attributes["pdf_electrical"]["evidence"]
    assert [item["source_element_id"] for item in evidence] == [
        "p1:text:0040",
        "p1:text:0050",
    ]
    source_port = next(port for port in model.ports if port.id == circuit.source_port_id)
    assert {item.source_element_id for item in source_port.provenance} == {
        "p1:text:0040",
        "p1:text:0050",
    }


def test_unregistered_multi_page_uses_separated_best_effort_page_tiles() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:multi-page",
            "page_count": 2,
            "texts": [
                {
                    "element_id": "p1:text:0010",
                    "page": 1,
                    "text": "EVSE-1",
                    "x_pt": 100,
                    "y_pt": 100,
                },
                {
                    "element_id": "p2:text:0010",
                    "page": 2,
                    "text": "EVSE-2",
                    "x_pt": 100,
                    "y_pt": 100,
                },
            ],
        }
    )

    best_effort = ElectricalPdfImporter().import_document(document)
    lane = best_effort.attributes["pdf_electrical"]
    assert lane["registration_pending"] is True
    assert lane["page_transforms_supplied"] is False
    assert lane["registration_mode"] == (
        "deterministic-separated-page-local-best-effort"
    )
    assert set(lane["best_effort_page_transforms"]) == {"1", "2"}
    assert lane["best_effort_page_transforms"]["1"]["tx_m"] == 0.0
    assert lane["best_effort_page_transforms"]["2"]["tx_m"] == pytest.approx(100.0)

    best_effort_positions = {
        device.name: (device.pose.position.x, device.pose.position.y)
        for device in best_effort.electrical_devices
    }
    assert best_effort_positions["EVSE-2"][0] - best_effort_positions["EVSE-1"][0] == (
        pytest.approx(100.0)
    )
    assert best_effort_positions["EVSE-2"][1] == pytest.approx(
        best_effort_positions["EVSE-1"][1]
    )
    assert {
        item.page
        for item in best_effort.provenance
        if item.method == "deterministic per-page best-effort unregistered placement"
    } == {1, 2}
    assert all(
        device.attributes["pdf_electrical"]["spatial_status"]
        == "multi-page-local-best-effort-unregistered"
        for device in best_effort.electrical_devices
    )
    validate_model(best_effort)

    frame_id = stable_id("frame", "synthetic:registered-multi-page")
    registered = ElectricalPdfImporter().import_document(
        document,
        page_transforms={
            1: PdfPageTransform(frame_id=frame_id),
            2: PdfPageTransform(frame_id=frame_id, tx_m=10.0),
        },
    )

    assert registered.coordinate_system.frame_id == frame_id
    assert registered.attributes["pdf_electrical"]["registration_pending"] is False
    assert registered.attributes["pdf_electrical"]["page_transforms_supplied"] is True
    assert registered.attributes["pdf_electrical"]["registration_mode"] == (
        "explicit-page-transforms"
    )
    assert registered.attributes["pdf_electrical"]["best_effort_page_transforms"] == {}
    registered_positions = {
        device.name: (device.pose.position.x, device.pose.position.y)
        for device in registered.electrical_devices
    }
    assert registered_positions["EVSE-2"][0] - registered_positions["EVSE-1"][0] == (
        pytest.approx(10.0)
    )
    assert registered_positions["EVSE-2"][1] == pytest.approx(
        registered_positions["EVSE-1"][1]
    )
    validate_model(registered)


def test_recognized_symbol_without_stable_identity_stays_unresolved() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:unstable-symbol-identity",
            "page_count": 1,
            "symbols": [
                {
                    "element_id": "p1:xobject:00042",
                    "page": 1,
                    "name": "/EVSE1",
                    "x_pt": 100,
                    "y_pt": 100,
                }
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert not model.electrical_devices
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert len(unresolved) == 1
    assert unresolved[0]["status"] == "unresolved_identity"
    assert unresolved[0]["recognized_classification"]["canonical_type"] == "evse"

def test_vector_topology_fixture_emits_ports_and_merges_with_callout_evidence() -> None:
    document = _load_fixture("vector-topology-sheet-e1.json")
    model = ElectricalPdfImporter().import_document(document)
    reordered = ElectricalPdfImporter().import_document(
        PdfElectricalDocument(
            source_id=document.source_id,
            page_count=document.page_count,
            texts=tuple(reversed(document.texts)),
            symbols=tuple(reversed(document.symbols)),
            vectors=tuple(reversed(document.vectors)),
        )
    )

    assert model.to_json() == reordered.to_json()
    assert len(model.electrical_equipment) == 1
    assert len(model.electrical_devices) == 2
    assert len(model.ports) == 3
    assert len(model.circuits) == 1
    assert not model.routes

    panel = model.electrical_equipment[0]
    evse_by_name = {device.name: device for device in model.electrical_devices}
    circuit = model.circuits[0]
    assert panel.equipment_type == "panelboard"
    assert set(evse_by_name) == {"EVSE-1", "EVSE-2"}
    assert evse_by_name["EVSE-2"].attributes["pdf_electrical"]["mounting_height_m"] == 1.2192
    assert evse_by_name["EVSE-2"].attributes["pdf_electrical"]["host_hint"] == "wall"
    assert "pdf-vector-symbol-outline" in {
        item.method for item in panel.provenance
    }

    assert circuit.circuit_number == "12"
    assert circuit.voltage_v == 240.0
    assert circuit.poles == 2
    assert len(circuit.load_port_ids) == 2
    assert circuit.attributes["pdf_electrical"]["evidence_methods"] == [
        "pdf-circuit-text-link",
        "pdf-topology-circuit-callout",
        "pdf-vector-topology-link",
    ]
    assert {
        item["method"]
        for item in circuit.attributes["pdf_electrical"]["evidence"]
    } == {
        "pdf-circuit-text-link",
        "pdf-vector-topology-link",
    }
    assert not model.attributes["pdf_electrical"]["unresolved_topology"]

    source_port = next(port for port in model.ports if port.id == circuit.source_port_id)
    assert source_port.owner_id == panel.id
    assert "pdf-vector-topology-link" in source_port.attributes["pdf_electrical"][
        "evidence_methods"
    ]
    assert {
        next(port for port in model.ports if port.id == port_id).owner_id
        for port_id in circuit.load_port_ids
    } == {device.id for device in model.electrical_devices}

    validate_model(model)
    errors = sorted(
        _schema_validator().iter_errors(model.to_dict()),
        key=lambda error: list(error.path),
    )
    assert not errors, "\n".join(error.message for error in errors)


def test_vector_topology_can_resolve_incomplete_circuit_callout_without_inventing_route() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:vector-topology-incomplete-callout",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:0010",
                    "page": 1,
                    "text": "PANEL LP",
                    "x_pt": 80,
                    "y_pt": 500,
                },
                {
                    "element_id": "p1:text:0020",
                    "page": 1,
                    "text": "EVSE-1",
                    "x_pt": 300,
                    "y_pt": 500,
                },
                {
                    "element_id": "p1:text:0030",
                    "page": 1,
                    "text": "CKT 5 208V 2P",
                    "x_pt": 190,
                    "y_pt": 515,
                },
            ],
            "vectors": [
                {
                    "element_id": "p1:vector:0010",
                    "page": 1,
                    "points_pt": [[80, 500], [300, 500]],
                }
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert len(model.circuits) == 1
    assert len(model.ports) == 2
    assert not model.routes
    circuit = model.circuits[0]
    assert circuit.circuit_number == "5"
    assert circuit.voltage_v == 208.0
    assert circuit.poles == 2
    assert circuit.attributes["pdf_electrical"]["evidence_methods"] == [
        "pdf-topology-circuit-callout",
        "pdf-vector-topology-link",
    ]
    assert model.attributes["pdf_electrical"]["unresolved_circuits"] == []
    assert model.attributes["pdf_electrical"]["unresolved_topology"] == []
    validate_model(model)


def test_ambiguous_vector_topology_remains_unresolved_without_ports_or_circuit() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:ambiguous-vector-topology",
            "page_count": 1,
            "texts": [
                {
                    "element_id": "p1:text:0010",
                    "page": 1,
                    "text": "PANEL LP",
                    "x_pt": 80,
                    "y_pt": 500,
                },
                {
                    "element_id": "p1:text:0020",
                    "page": 1,
                    "text": "PANEL DP",
                    "x_pt": 80,
                    "y_pt": 450,
                },
                {
                    "element_id": "p1:text:0030",
                    "page": 1,
                    "text": "EVSE-1",
                    "x_pt": 300,
                    "y_pt": 500,
                },
            ],
            "vectors": [
                {
                    "element_id": "p1:vector:0010",
                    "page": 1,
                    "points_pt": [[80, 500], [200, 500], [300, 500]],
                },
                {
                    "element_id": "p1:vector:0020",
                    "page": 1,
                    "points_pt": [[80, 450], [200, 450], [200, 500]],
                },
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert not model.ports
    assert not model.circuits
    unresolved = model.attributes["pdf_electrical"]["unresolved_topology"]
    assert len(unresolved) == 1
    assert unresolved[0]["reason"] == "source_or_load_ambiguous"
    assert len(unresolved[0]["equipment_ids"]) == 2
    assert len(unresolved[0]["load_candidate_ids"]) == 1
    validate_model(model)


def test_vector_topology_semantic_ids_survive_unrelated_extraction_id_edits() -> None:
    document = _load_fixture("vector-topology-sheet-e1.json")
    edited_vectors = (
        PdfVectorPathObservation(
            element_id="p1:vector:0001-unrelated",
            page=1,
            points_pt=((500.0, 700.0), (540.0, 700.0)),
        ),
        *tuple(
            PdfVectorPathObservation(
                element_id=f"p1:vector:{100 + index:04d}",
                page=vector.page,
                points_pt=vector.points_pt,
                closed=vector.closed,
                source_kind=vector.source_kind,
                metadata=vector.metadata,
            )
            for index, vector in enumerate(reversed(document.vectors), start=1)
        ),
    )
    edited = PdfElectricalDocument(
        source_id=document.source_id,
        page_count=document.page_count,
        texts=tuple(reversed(document.texts)),
        symbols=document.symbols,
        vectors=edited_vectors,
    )

    original_model = ElectricalPdfImporter().import_document(document)
    edited_model = ElectricalPdfImporter().import_document(edited)

    assert [item.id for item in original_model.electrical_equipment] == [
        item.id for item in edited_model.electrical_equipment
    ]
    assert [item.id for item in original_model.electrical_devices] == [
        item.id for item in edited_model.electrical_devices
    ]
    assert [item.id for item in original_model.ports] == [
        item.id for item in edited_model.ports
    ]
    assert [item.id for item in original_model.circuits] == [
        item.id for item in edited_model.circuits
    ]



def test_conflicting_vector_circuit_numbers_quarantine_text_connectivity() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:vector-topology-conflicting-circuit-numbers",
            "page_count": 1,
            "texts": [
                {"element_id": "p1:text:0010", "page": 1, "text": "PANEL LP", "x_pt": 80, "y_pt": 500},
                {"element_id": "p1:text:0020", "page": 1, "text": "EVSE-1", "x_pt": 300, "y_pt": 500},
                {"element_id": "p1:text:0030", "page": 1, "text": "PANEL LP CKT 12 -> EVSE-1", "x_pt": 180, "y_pt": 515},
                {"element_id": "p1:text:0040", "page": 1, "text": "PANEL LP CKT 14 -> EVSE-1", "x_pt": 180, "y_pt": 485},
            ],
            "vectors": [
                {"element_id": "p1:vector:0010", "page": 1, "points_pt": [[80, 500], [300, 500]]}
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)
    reordered = ElectricalPdfImporter().import_document(
        PdfElectricalDocument(
            source_id=document.source_id,
            page_count=document.page_count,
            texts=tuple(reversed(document.texts)),
            symbols=document.symbols,
            vectors=tuple(reversed(document.vectors)),
        )
    )

    assert model.to_json() == reordered.to_json()
    assert not model.circuits
    assert not model.ports
    assert not model.routes

    unresolved = model.attributes["pdf_electrical"]["unresolved_topology"]
    assert len(unresolved) == 1
    assert unresolved[0]["reason"] == "conflicting_circuit_callouts"
    assert unresolved[0]["circuit_numbers"] == ["12", "14"]
    assert unresolved[0]["circuit_callout_ids"] == ["p1:text:0030", "p1:text:0040"]
    assert len(unresolved[0]["suppressed_circuit_ids"]) == 2
    validate_model(model)


def test_conflicting_vector_load_tag_quarantines_text_connectivity() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:vector-topology-conflicting-load-tag",
            "page_count": 1,
            "texts": [
                {"element_id": "p1:text:0010", "page": 1, "text": "PANEL LP", "x_pt": 80, "y_pt": 500},
                {"element_id": "p1:text:0020", "page": 1, "text": "EVSE-1", "x_pt": 300, "y_pt": 500},
                {"element_id": "p1:text:0030", "page": 1, "text": "EVSE-2", "x_pt": 300, "y_pt": 420},
                {"element_id": "p1:text:0040", "page": 1, "text": "PANEL LP CKT 12 -> EVSE-2", "x_pt": 180, "y_pt": 520},
            ],
            "vectors": [
                {"element_id": "p1:vector:0010", "page": 1, "points_pt": [[80, 500], [300, 500]]}
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert not model.circuits
    assert not model.ports
    assert not model.routes

    evse_by_name = {device.name: device for device in model.electrical_devices}
    unresolved = model.attributes["pdf_electrical"]["unresolved_topology"]
    assert len(unresolved) == 1
    assert unresolved[0]["reason"] == "load_callout_conflict"
    assert unresolved[0]["circuit_callout_ids"] == ["p1:text:0040"]
    assert unresolved[0]["contradictory_load_ids"] == [evse_by_name["EVSE-2"].id]
    assert len(unresolved[0]["suppressed_circuit_ids"]) == 1
    validate_model(model)


def test_topology_conflict_does_not_taint_ports_for_independent_circuit() -> None:
    document = PdfElectricalDocument.from_dict(
        {
            "source_id": "synthetic:vector-topology-selective-quarantine",
            "page_count": 1,
            "texts": [
                {"element_id": "p1:text:0010", "page": 1, "text": "PANEL LP", "x_pt": 80, "y_pt": 500},
                {"element_id": "p1:text:0020", "page": 1, "text": "EVSE-1", "x_pt": 300, "y_pt": 500},
                {"element_id": "p1:text:0030", "page": 1, "text": "EVSE-2", "x_pt": 300, "y_pt": 420},
                {"element_id": "p1:text:0040", "page": 1, "text": "EVSE-3", "x_pt": 300, "y_pt": 700},
                {"element_id": "p1:text:0050", "page": 1, "text": "PANEL LP CKT 12 -> EVSE-2", "x_pt": 180, "y_pt": 520},
                {"element_id": "p1:text:0060", "page": 1, "text": "PANEL LP CKT 20 -> EVSE-3", "x_pt": 180, "y_pt": 700},
            ],
            "vectors": [
                {"element_id": "p1:vector:0010", "page": 1, "points_pt": [[80, 500], [300, 500]]}
            ],
        }
    )

    model = ElectricalPdfImporter().import_document(document)

    assert len(model.circuits) == 1
    circuit = model.circuits[0]
    assert circuit.circuit_number == "20"
    assert len(model.ports) == 2

    devices = {device.name: device for device in model.electrical_devices}
    load_port = next(port for port in model.ports if port.id in circuit.load_port_ids)
    assert load_port.owner_id == devices["EVSE-3"].id
    assert all(
        provenance.source_element_id != "p1:text:0050"
        for port in model.ports
        for provenance in port.provenance
    )

    unresolved = model.attributes["pdf_electrical"]["unresolved_topology"]
    assert len(unresolved) == 1
    assert unresolved[0]["reason"] == "load_callout_conflict"
    assert unresolved[0]["circuit_callout_ids"] == ["p1:text:0050"]
    assert len(unresolved[0]["suppressed_circuit_ids"]) == 1
    validate_model(model)


# --- CAD legends drawn with scaled text, framed columns and SHX letters ---


def _cad_text_command(x: float, y: float, text: str, size: float) -> str:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"BT /F1 {size:.3f} Tf 1 0 0 1 {x:.3f} {y:.3f} Tm ({escaped}) Tj ET"


def _cad_scaled_text_command(
    x: float,
    y: float,
    text: str,
    *,
    tf_size: float,
    tm_scale: float,
) -> str:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return (
        f"BT /F1 {tf_size:.3f} Tf {tm_scale:.6f} 0 0 {tm_scale:.6f} "
        f"{x:.3f} {y:.3f} Tm ({escaped}) Tj ET"
    )


def _cad_path_command(points: tuple[tuple[float, float], ...], *, close: bool) -> str:
    parts = [f"{points[0][0]:.3f} {points[0][1]:.3f} m"]
    parts.extend(f"{x:.3f} {y:.3f} l" for x, y in points[1:])
    parts.append("h S" if close else "S")
    return " ".join(parts)


def _cad_rect_command(x: float, y: float, w: float, h: float) -> str:
    return f"{x:.3f} {y:.3f} {w:.3f} {h:.3f} re S"


_DUPLEX_HALF_WIDTH_PT = 7.5


def _legend_glyph_duplex(x: float, y: float) -> list[str]:
    half = _DUPLEX_HALF_WIDTH_PT
    return [
        _cad_rect_command(x - half, y - 3.5, 2.0 * half, 7.0),
        _cad_path_command(((x - half, y), (x + half, y)), close=False),
    ]


def _legend_glyph_fourplex(x: float, y: float) -> list[str]:
    return [
        _cad_rect_command(x - 10.0, y - 4.0, 20.0, 8.0),
        _cad_path_command(((x - 10.0, y), (x + 10.0, y)), close=False),
        _cad_path_command(((x, y - 4.0), (x, y + 4.0)), close=False),
    ]


def _legend_glyph_toggle(x: float, y: float) -> list[str]:
    return [
        _cad_rect_command(x - 3.5, y - 3.5, 7.0, 7.0),
        _cad_path_command(((x + 3.5, y), (x + 9.0, y)), close=False),
    ]


def _legend_glyph_dimmer(x: float, y: float) -> list[str]:
    return [
        _cad_rect_command(x - 3.5, y - 3.5, 7.0, 7.0),
        _cad_path_command(((x, y - 5.5), (x, y + 5.5)), close=False),
    ]


def _legend_glyph_ceiling_light(x: float, y: float) -> list[str]:
    radius = 8.0
    angles = [index * math.pi / 4.0 + math.pi / 8.0 for index in range(8)]
    points = tuple(
        (x + radius * math.cos(angle), y + radius * math.sin(angle))
        for angle in angles
    )
    return [
        _cad_path_command(points, close=True),
        _cad_rect_command(x - 0.8, y - 0.8, 1.6, 1.6),
    ]


def _legend_glyph_smoke_alarm(x: float, y: float) -> list[str]:
    return [
        _cad_rect_command(x - 5.0, y - 5.0, 10.0, 10.0),
        _cad_path_command(((x - 2.5, y - 5.0), (x - 2.5, y + 5.0)), close=False),
        _cad_path_command(((x + 2.5, y - 5.0), (x + 2.5, y + 5.0)), close=False),
    ]


def _legend_glyph_recessed_light(x: float, y: float) -> list[str]:
    return [
        _cad_rect_command(x - 6.0, y - 6.0, 12.0, 12.0),
        _cad_path_command(((x - 6.0, y - 6.0), (x + 6.0, y + 6.0)), close=False),
        _cad_path_command(((x - 6.0, y + 6.0), (x + 6.0, y - 6.0)), close=False),
    ]


def _legend_glyph_abbreviation_letters(x: float, y: float) -> list[str]:
    return [
        _cad_path_command(
            ((x - 5.0, y - 4.0), (x + 5.0, y - 4.0), (x - 5.0, y + 4.0), (x + 5.0, y + 4.0)),
            close=True,
        )
    ]


def _write_annotation_dictionary(
    writer: PdfWriter,
    *,
    rect: tuple[float, float, float, float],
    contents: str,
    title: str | None = None,
) -> object:
    annotation = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/Rect"): ArrayObject(
                [NumberObject(value) for value in rect]
            ),
            NameObject("/F"): NumberObject(64),
            NameObject("/Border"): ArrayObject(
                [NumberObject(0), NumberObject(0), NumberObject(0)]
            ),
            NameObject("/Contents"): TextStringObject(contents),
        }
    )
    if title is not None:
        annotation[NameObject("/T")] = TextStringObject(title)
    return writer._add_object(annotation)


def _write_pdf_with_content(
    path: Path,
    content: list[str],
    *,
    annotations: tuple[dict[str, object], ...] = (),
    width: float = 612.0,
    height: float = 792.0,
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=width, height=height)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    stream = DecodedStreamObject()
    stream.set_data("\n".join(content).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    if annotations:
        refs = []
        for annotation in annotations:
            annotation_copy = DictionaryObject()
            for key, value in annotation.items():
                if key == "__rect__":
                    continue
                annotation_copy[NameObject(key)] = (
                    TextStringObject(str(value))
                    if isinstance(value, str)
                    else value
                )
            rect = annotation["__rect__"]
            assert isinstance(rect, tuple)
            annotation_copy[NameObject("/Rect")] = ArrayObject(
                [NumberObject(value) for value in rect]
            )
            annotation_copy.setdefault(
                NameObject("/Subtype"), NameObject("/Square")
            )
            annotation_copy.setdefault(
                NameObject("/Type"), NameObject("/Annot")
            )
            refs.append(writer._add_object(annotation_copy))
        page[NameObject("/Annots")] = ArrayObject(refs)
    with path.open("wb") as handle:
        writer.write(handle)


_LEGEND_FRAME_BBOX = (72.0, 392.0, 720.0, 720.0)
_FIELD_DUPLEX_POSITION_PT = (850.0, 600.0)
_FIELD_DIMMER_POSITION_PT = (850.0, 560.0)


_LEGEND_TITLE = "WIRING DEVICE LEGEND"
_TITLE_RULE_YS_PT = (699.0, 702.0)


def _title_double_rule(right_x: float) -> list[str]:
    return [
        _cad_path_command(((72.0, y), (right_x, y)), close=False)
        for y in _TITLE_RULE_YS_PT
    ]


def _cad_text_legend_content(*, frame_mode: str) -> list[str]:
    """A CAD-style sheet: ruled two-column legend plus two field glyphs.

    The title column holds LUMINAIRES and, below it, PLAN ABBREVIATIONS,
    whose rows pair vector-drawn letters with their meaning. The second
    column (CONTROLS, then CONVENIENCE POWER) sits farther from the title
    than the title-matching radius, so only the ruled frame around the
    title can pull it into the legend. The smoke/CO label wraps onto two
    lines with its glyph beside the lower one.
    """

    content = [_cad_rect_command(36.0, 36.0, 1128.0, 720.0)]
    if frame_mode == "closed":
        content.append(_cad_rect_command(*_LEGEND_FRAME_BBOX[:2], 648.0, 328.0))
    elif frame_mode == "open_top":
        content.extend(
            [
                _cad_path_command(((72.0, 392.0), (72.0, 720.0)), close=False),
                _cad_path_command(((720.0, 392.0), (720.0, 720.0)), close=False),
                _cad_path_command(((72.0, 392.0), (720.0, 392.0)), close=False),
            ]
        )
    content.extend(_title_double_rule(720.0))
    content.append(_cad_text_command(84.0, 712.0, _LEGEND_TITLE, 9.0))
    # (label y, text, glyph); a heading has no glyph and a wrapped label's
    # other lines carry the "line" marker instead of a glyph.
    title_column = [
        (686.0, "LUMINAIRES", None),
        (669.0, "CEILING SMOKE/", "line"),
        (664.0, "CARBON MONOXIDE UNIT", _legend_glyph_smoke_alarm),
        (644.0, "DRUM CEILING LIGHT", _legend_glyph_ceiling_light),
        (624.0, "4 IN RECESSED DOWNLIGHT", _legend_glyph_recessed_light),
        (600.0, "PLAN ABBREVIATIONS", None),
        (582.0, "WEATHER RESISTANT", _legend_glyph_abbreviation_letters),
        (564.0, "LOW VOLTAGE SWITCH", _legend_glyph_abbreviation_letters),
    ]
    second_column = [
        (686.0, "CONTROLS", None),
        (668.0, "SLIDE DIMMER, 3-WAY", _legend_glyph_dimmer),
        (646.0, "OCCUPANCY TOGGLE", _legend_glyph_toggle),
        (600.0, "CONVENIENCE POWER", None),
        (582.0, "QUAD RECEPTACLE", _legend_glyph_fourplex),
        (564.0, "DUPLEX CONVENIENCE RECEPTACLE", _legend_glyph_duplex),
    ]
    for rows, heading_x, glyph_x, label_x in (
        (title_column, 84.0, 116.0, 152.0),
        (second_column, 580.0, 584.0, 608.0),
    ):
        for label_y, text, glyph in rows:
            if glyph is None:
                content.append(_cad_text_command(heading_x, label_y, text, 7.0))
                continue
            if glyph != "line":
                content.extend(glyph(glyph_x, label_y))  # type: ignore[operator]
            content.append(_cad_text_command(label_x, label_y, text, 4.0))
    content.extend(_legend_glyph_duplex(*_FIELD_DUPLEX_POSITION_PT))
    content.extend(_legend_glyph_dimmer(*_FIELD_DIMMER_POSITION_PT))
    return content


def _legend_frame_region(model: BuildingModel) -> dict:
    regions = model.attributes["pdf_electrical"]["legend_recognition"]["regions"]
    assert len(regions) == 1
    return regions[0]


def test_framed_two_column_cad_legend_joins_columns_and_drops_abbreviations(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "cad-text-legend.pdf"
    _write_pdf_with_content(
        pdf_path,
        _cad_text_legend_content(frame_mode="closed"),
        annotations=(
            {
                "/Subtype": "/Square",
                "__rect__": (106.0, 636.0, 126.0, 652.0),
                "/Contents": "LAMP",
            },
            {
                "/Subtype": "/Square",
                "__rect__": (840.0, 554.0, 860.0, 566.0),
                "/Contents": "D",
            },
        ),
        width=1200.0,
    )
    extracted = extract_pdf(pdf_path, source_id="test:cad-text-legend")
    repeated = extract_pdf(pdf_path, source_id="test:cad-text-legend")
    assert extracted == repeated

    model = ElectricalPdfImporter().import_document(extracted)
    assert model.to_dict() == ElectricalPdfImporter().import_document(
        extracted
    ).to_dict()
    region = _legend_frame_region(model)
    assert region["heading_text"] == _LEGEND_TITLE
    assert region["classified_row_count"] == 7
    legend_frame = region["legend_frame"]
    assert legend_frame["bbox_pt"] == list(_LEGEND_FRAME_BBOX)
    assert legend_frame["rows_dropped_in_rejected_sections"] == 2
    assert legend_frame["joined_row_groups"] == 1
    assert legend_frame["inframe_glyph_clusters_excluded"] >= 8

    types = Counter(device.device_type for device in model.electrical_devices)
    assert types == Counter({"receptacle_duplex": 1, "switch": 1})
    labels = {
        device.device_type: device.attributes["pdf_electrical"][
            "shape_recognition"
        ]["legend_row_label"]
        for device in model.electrical_devices
    }
    assert labels["switch"] == "SLIDE DIMMER, 3-WAY"
    assert labels["receptacle_duplex"] == "DUPLEX CONVENIENCE RECEPTACLE"

    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert any(
        row.get("annotation_code") == "D" for row in unresolved
    )
    assert not any(
        row["kind"] == "vector_cluster"
        and _LEGEND_FRAME_BBOX[0] <= row["position_pt"]["x"] <= _LEGEND_FRAME_BBOX[2]
        and _LEGEND_FRAME_BBOX[1] <= row["position_pt"]["y"] <= _LEGEND_FRAME_BBOX[3]
        for row in unresolved
    )
    validate_model(model)


@pytest.mark.parametrize("frame_mode", ["sheet_border", "open_top"])
def test_legend_join_is_gated_on_a_real_legend_frame(
    tmp_path: Path, frame_mode: str
) -> None:
    pdf_path = tmp_path / f"cad-text-legend-{frame_mode}.pdf"
    _write_pdf_with_content(
        pdf_path,
        _cad_text_legend_content(frame_mode=frame_mode),
        width=1200.0,
    )
    extracted = extract_pdf(pdf_path, source_id=f"test:cad-text-legend:{frame_mode}")

    model = ElectricalPdfImporter().import_document(extracted)

    region = _legend_frame_region(model)
    assert region["heading_text"] == _LEGEND_TITLE
    assert "legend_frame" not in region
    # Only the title column: its three luminaire rows plus the LOW VOLTAGE
    # SWITCH abbreviation row, which only a real frame's section drop removes.
    assert region["classified_row_count"] == 4
    assert model.electrical_devices == ()
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert any(
        row["kind"] == "vector_cluster"
        and abs(row["position_pt"]["x"] - _FIELD_DUPLEX_POSITION_PT[0]) <= 5.0
        and abs(row["position_pt"]["y"] - _FIELD_DUPLEX_POSITION_PT[1]) <= 5.0
        for row in unresolved
    )
    validate_model(model)


def test_scaled_text_matrix_and_ctm_render_size_and_legend(tmp_path: Path) -> None:
    assert math.isclose(
        pdf_electrical_importer._rendered_font_size(
            50.0,
            (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
            (0.13, 0.0, 0.0, 0.13, 152.0, 668.0),
        ),
        6.5,
    )
    assert math.isclose(
        pdf_electrical_importer._rendered_font_size(
            50.0,
            (1.25, 0.0, 0.0, 1.25, 0.0, 0.0),
            (0.13, 0.0, 0.0, 0.13, 152.0, 668.0),
        ),
        8.125,
    )
    assert (
        pdf_electrical_importer._rendered_font_size(
            -12.0,
            (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
            (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
        )
        == 12.0
    )

    content = [_cad_rect_command(36.0, 36.0, 1128.0, 720.0)]
    content.append(_cad_rect_command(*_LEGEND_FRAME_BBOX[:2], 288.0, 328.0))
    content.append(_cad_text_command(600.0, 48.0, "E-201", 8.0))
    content.append(
        _cad_scaled_text_command(
            84.0, 712.0, _LEGEND_TITLE, tf_size=100.0, tm_scale=0.13
        )
    )
    content.append(
        _cad_scaled_text_command(
            84.0, 686.0, "POWER OUTLETS", tf_size=50.0, tm_scale=0.13
        )
    )
    for offset, text in (
        (612.0, "QUAD RECEPTACLE"),
        (594.0, "DUPLEX TAMPER-RESISTANT RECEPTACLE"),
        (576.0, "DUPLEX SPLIT-WIRED RECEPTACLE"),
    ):
        content.extend(_legend_glyph_duplex(244.0, offset))
        content.append(
            _cad_scaled_text_command(268.0, offset, text, tf_size=50.0, tm_scale=0.13)
        )
    content.append(
        "q 1.25 0 0 1.25 0 0 cm "
        + _cad_scaled_text_command(
            214.4, 460.8, "RANGE SPECIAL PURPOSE OUTLET", tf_size=50.0, tm_scale=0.13
        )
        + " Q"
    )
    content.extend(_legend_glyph_duplex(214.4, 478.0))
    pdf_path = tmp_path / "cad-scaled-text-legend.pdf"
    _write_pdf_with_content(pdf_path, content)

    extracted = extract_pdf(pdf_path, source_id="test:cad-scaled-text-legend")
    plain_label = next(
        text for text in extracted.texts if text.text == "QUAD RECEPTACLE"
    )
    assert plain_label.font_size_pt is not None
    assert math.isclose(plain_label.font_size_pt, 6.5, rel_tol=1e-6)
    ctm_label = next(
        text for text in extracted.texts if text.text == "RANGE SPECIAL PURPOSE OUTLET"
    )
    assert ctm_label.font_size_pt is not None
    assert math.isclose(ctm_label.font_size_pt, 8.125, rel_tol=1e-6)
    title = next(
        text
        for text in extracted.texts
        if text.text == _LEGEND_TITLE
    )
    assert title.font_size_pt is not None
    assert math.isclose(title.font_size_pt, 13.0, rel_tol=1e-6)

    model = ElectricalPdfImporter().import_document(extracted)
    region = _legend_frame_region(model)
    assert region["heading_text"] == _LEGEND_TITLE
    # The ruled frame around the title is real: the sheet border bounds the
    # page, so the frame is a legend block, not the sheet itself.
    assert region["legend_frame"]["bbox_pt"] == list(_LEGEND_FRAME_BBOX[:2]) + [
        _LEGEND_FRAME_BBOX[0] + 288.0,
        _LEGEND_FRAME_BBOX[1] + 328.0,
    ]
    # Exactly the three receptacle rows join the title column; the unpaired
    # in-frame glyph stays unresolved evidence and claims no device.
    assert region["classified_row_count"] == 3
    assert model.electrical_devices == ()
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert any(
        row["kind"] == "vector_cluster"
        and abs(row["position_pt"]["x"] - 214.4) <= 5.0
        and abs(row["position_pt"]["y"] - 478.0) <= 5.0
        for row in unresolved
    )
    validate_model(model)


def test_vocabulary_cases_for_cad_legend_words() -> None:
    rules = pdf_electrical_importer.DEFAULT_SYMBOL_RULES

    def classify(text: str) -> tuple[object, list[dict]]:
        return pdf_electrical_importer._classify_semantic_text(
            text, rules, ambiguity_margin=0.08
        )

    expected = {
        "DUPLEX CONVENIENCE RECEPTACLE": "receptacle_duplex",
        "DUPLEX SPLIT-WIRED RECEPTACLE": "receptacle_duplex",
        "FOURPLEX COUNTER RECEPTACLE": "receptacle_quad",
        "FOUR-PLEX FLOOR RECEPTACLE": "receptacle_quad",
        "QUAD RECEPTACLE": "receptacle_quad",
        "DUPLEX TAMPER-RESISTANT RECEPTACLE": "receptacle_duplex",
        "TELEVISION COAX OUTLET": "catv_outlet",
        "CAT-5E NETWORK HOOKUP": "data_outlet",
        "CAT6 NETWORK JACK": "data_outlet",
        "RANGE SPECIAL PURPOSE OUTLET": "special_purpose_outlet",
        "SPECIAL PURPOSE RECEPTACLE": "special_purpose_outlet",
        "PANELBOARD": "panelboard",
        "DISTRIBUTION PANELBOARDS": "panelboard",
        "TELEPHONE WALL JACK": "data_outlet",
        "IN-WALL SPEAKER": "speaker",
        "PHOTOELECTRIC SMOKE ALARM": "smoke_alarm",
        "FIXED TEMP HEAT DETECTOR": "heat_detector",
        "PADDLE TOGGLE, 1-POLE": "switch",
        "3-WAY ROCKER TOGGLE": "switch",
        "4-WAY ROCKER TOGGLE": "switch",
        "SLIDE DIMMER, 1-POLE": "switch",
        "SLIDE DIMMER, 3-WAY": "switch",
        "CLOSET JAMB SWITCH": "switch",
        "OCCUPANCY TOGGLE": "switch",
        "DRUM CEILING LIGHT": "luminaire",
        "CHAIN HUNG FIXTURE": "luminaire",
        "CORD PENDANT": "luminaire",
        "VANITY SCONCE": "luminaire",
        "TWIN HEAD FLOODLIGHT": "luminaire",
        "EXHAUST FAN 80 CFM": None,
    }
    for text, canonical_type in expected.items():
        classification, _ranked = classify(text)
        assert (classification[1] if classification else None) == canonical_type, text

    combined = "SMOKE/CARBON MONOXIDE COMBINATION DETECTOR, SEALED 10 YEAR CELL"
    classification, _ranked = classify(combined)
    assert classification is not None
    assert classification[1] == "smoke_co_alarm"

    recessed_classification, recessed_ranked = classify(
        "4 IN RECESSED DOWNLIGHT"
    )
    assert recessed_classification is not None
    assert recessed_classification[1] == "luminaire"
    assert all(
        row["canonical_type"] != "receptacle" for row in recessed_ranked
    )
    duplex_classification, duplex_ranked = classify("DUPLEX CONVENIENCE RECEPTACLE")
    assert duplex_classification is not None
    assert duplex_classification[1] == "receptacle_duplex"
    assert [row["canonical_type"] for row in duplex_ranked] == [
        "receptacle_duplex"
    ]

    # The broad words must not swallow the equipment and appliances that
    # merely contain them.
    negatives = {
        "TELEPHONE DISTRIBUTION BOARD": {"data_outlet"},
        "TELEPHONE CROSS-CONNECT CABINET": {"data_outlet"},
        "TELEPHONE RACK": {"data_outlet"},
        "TELEPHONE RISER CONDUIT": {"data_outlet"},
        "PENDANT STATION": {"luminaire"},
        "PENDANT CONTROL": {"luminaire"},
        "PENDANT MOUNTED": {"luminaire"},
        "DIMMER EQUIPMENT RACK": {"switch"},
        "SPEAKER LEVEL CONTROL": {"speaker"},
        "FIRE ALARM HORN/SPEAKER": {"speaker"},
    }
    for text, forbidden in negatives.items():
        classification, _ranked = classify(text)
        assert classification is None or classification[1] not in forbidden, text
    # Panel wording stays equipment even next to a dimmer word.
    for text in ("DIMMER PANEL", "LIGHTING CONTROL PANEL", "DIMMER RACK PANEL"):
        classification, _ranked = classify(text)
        assert classification is not None and classification[1] == "panelboard", text


def test_multi_character_shx_annotation_boxes_are_text_not_glyphs(
    tmp_path: Path,
) -> None:
    title_strokes = [
        _cad_path_command(((120.0, 705.0), (120.0, 719.0)), close=False),
        _cad_path_command(((120.0, 719.0), (132.0, 719.0)), close=False),
        _cad_path_command(((120.0, 712.0), (130.0, 712.0)), close=False),
        _cad_path_command(((120.0, 705.0), (132.0, 705.0)), close=False),
        _cad_path_command(((140.0, 705.0), (140.0, 719.0)), close=False),
        _cad_path_command(((140.0, 705.0), (150.0, 719.0)), close=False),
        _cad_path_command(((150.0, 719.0), (150.0, 712.0)), close=False),
        _cad_path_command(((150.0, 712.0), (140.0, 712.0)), close=False),
        _cad_path_command(((158.0, 705.0), (158.0, 719.0)), close=False),
        _cad_path_command(((158.0, 705.0), (168.0, 705.0)), close=False),
        _cad_path_command(((158.0, 712.0), (168.0, 712.0)), close=False),
        _cad_path_command(((158.0, 719.0), (168.0, 719.0)), close=False),
        _cad_path_command(((176.0, 705.0), (176.0, 719.0)), close=False),
        _cad_path_command(((176.0, 719.0), (186.0, 719.0)), close=False),
    ]
    switch_glyph_strokes = [
        _cad_rect_command(402.0, 396.0, 12.0, 14.0),
        _cad_path_command(((404.0, 398.0), (412.0, 402.0)), close=False),
        _cad_path_command(((412.0, 402.0), (404.0, 406.0)), close=False),
        _cad_path_command(((404.0, 406.0), (412.0, 410.0)), close=False),
    ]
    pdf_path = tmp_path / "shx-annotations.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=612.0, height=792.0)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {NameObject("/F1"): writer._add_object(font)}
            )
        }
    )
    stream = DecodedStreamObject()
    stream.set_data("\n".join(title_strokes + switch_glyph_strokes).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    page[NameObject("/Annots")] = ArrayObject(
        [
            writer._add_object(
                DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/Annot"),
                        NameObject("/Subtype"): NameObject("/Square"),
                        NameObject("/Rect"): ArrayObject(
                            [
                                NumberObject(112.0),
                                NumberObject(699.0),
                                NumberObject(194.0),
                                NumberObject(725.0),
                            ]
                        ),
                        NameObject("/T"): TextStringObject("AutoCAD SHX Text"),
                        NameObject("/F"): NumberObject(64),
                        NameObject("/Border"): ArrayObject(
                            [NumberObject(0), NumberObject(0), NumberObject(0)]
                        ),
                        NameObject("/Contents"): TextStringObject(
                            "LEVEL TWO PLAN"
                        ),
                    }
                )
            ),
            writer._add_object(
                DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/Annot"),
                        NameObject("/Subtype"): NameObject("/Square"),
                        NameObject("/Rect"): ArrayObject(
                            [
                                NumberObject(400.0),
                                NumberObject(394.0),
                                NumberObject(416.0),
                                NumberObject(412.0),
                            ]
                        ),
                        NameObject("/T"): TextStringObject("AutoCAD SHX Text"),
                        NameObject("/F"): NumberObject(64),
                        NameObject("/Border"): ArrayObject(
                            [NumberObject(0), NumberObject(0), NumberObject(0)]
                        ),
                        NameObject("/Contents"): TextStringObject("S"),
                    }
                ),
            ),
        ]
    )
    with pdf_path.open("wb") as handle:
        writer.write(handle)

    extracted = extract_pdf(pdf_path, source_id="test:shx-annotations")

    shx_symbols = [
        symbol
        for symbol in extracted.symbols
        if symbol.metadata.get("cad_shx_text") is True
    ]
    # The annotation author string is not carried into the model; only the
    # fact that the annotation carries CAD SHX text is.
    assert all("title" not in symbol.metadata for symbol in extracted.symbols)
    assert {
        symbol.metadata.get("contents") for symbol in shx_symbols
    } == {"LEVEL TWO PLAN", "S"}
    assert all(
        isinstance(symbol.metadata.get("rect_pt"), list)
        and len(symbol.metadata["rect_pt"]) == 4
        for symbol in shx_symbols
    )

    model = ElectricalPdfImporter().import_document(extracted)
    assert model.electrical_devices == ()
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    title_box_clusters = [
        row
        for row in unresolved
        if row["kind"] == "vector_cluster"
        and 112.0 <= row["position_pt"]["x"] <= 194.0
        and 699.0 <= row["position_pt"]["y"] <= 725.0
    ]
    assert title_box_clusters == []
    switch_box_clusters = [
        row
        for row in unresolved
        if row["kind"] == "vector_cluster"
        and 400.0 <= row["position_pt"]["x"] <= 416.0
        and 394.0 <= row["position_pt"]["y"] <= 412.0
    ]
    assert len(switch_box_clusters) == 1
    validate_model(model)


def test_dashed_circuit_arc_dashes_do_not_form_glyph_clusters(
    tmp_path: Path,
) -> None:
    # A circuit-sized arc: six 15 pt dashes with 6 pt gaps on a 60 pt radius.
    center = (300.0, 300.0)
    radius = 60.0
    arc_dashes: list[str] = []
    arc_ids: list[str] = []
    for index in range(6):
        start_angle = index * 0.35
        sweep = 0.25
        points = (
            (
                center[0] + radius * math.cos(start_angle),
                center[1] + radius * math.sin(start_angle),
            ),
            (
                center[0] + radius * math.cos(start_angle + sweep),
                center[1] + radius * math.sin(start_angle + sweep),
            ),
        )
        arc_dashes.append(_cad_path_command(points, close=False))
        arc_ids.append(f"p1:vector:{len(arc_ids) + 1:05d}")
    straight_dashes = [
        _cad_path_command(((500.0 + offset, 300.0), (512.0 + offset, 300.0)), close=False)
        for offset in (0.0, 20.0, 40.0, 60.0)
    ]
    content = arc_dashes + straight_dashes
    pdf_path = tmp_path / "dashed-arc.pdf"
    _write_pdf_with_content(pdf_path, content)
    extracted = extract_pdf(pdf_path, source_id="test:dashed-arc")

    arc_train_ids = pdf_electrical_importer._dashed_arc_train_vector_ids(
        extracted.vectors
    )
    assert arc_train_ids == set(arc_ids)

    filtered = pdf_electrical_importer._glyph_cluster_vectors(
        extracted, extracted.vectors
    )
    filtered_ids = {vector.element_id for vector in filtered}
    assert set(arc_ids).isdisjoint(filtered_ids)
    straight_ids = {
        vector.element_id
        for vector in extracted.vectors
        if vector.points_pt[0][0] >= 499.0
    }
    assert straight_ids <= filtered_ids

    clusters = pdf_electrical_importer._cluster_small_vector_glyphs(filtered)
    assert not any(
        set(arc_ids)
        & {
            element_id
            for cluster in clusters
            for element_id in cluster.source_element_ids
        }
    )


def _arc_dash_commands(
    center: tuple[float, float],
    radius: float,
    *,
    start_angle: float,
    dash_angle: float,
    gap_angle: float,
    count: int,
) -> list[str]:
    commands: list[str] = []
    angle = start_angle
    for _ in range(count):
        commands.append(
            _cad_path_command(
                (
                    (
                        center[0] + radius * math.cos(angle),
                        center[1] + radius * math.sin(angle),
                    ),
                    (
                        center[0] + radius * math.cos(angle + dash_angle),
                        center[1] + radius * math.sin(angle + dash_angle),
                    ),
                ),
                close=False,
            )
        )
        angle += dash_angle + gap_angle
    return commands


def test_dashed_arc_filter_chains_long_dashes_along_a_flat_arc(
    tmp_path: Path,
) -> None:
    # Near the top of a wide arc each 30 pt dash runs almost horizontally, so
    # consecutive dashes start more than the chain gap apart in x even though
    # their facing ends are only a few points apart.
    content = _arc_dash_commands(
        (300.0, 300.0),
        80.0,
        start_angle=math.pi / 2.0 - 0.9,
        dash_angle=0.375,
        gap_angle=0.1,
        count=4,
    )
    # The four dashes encircle one duplex receptacle at the arc's centre.
    # Through the real importer, the chained dashes are wiring: no device may
    # materialize from them, and the receptacle they surround keeps its own
    # recognition.
    content.extend(_simple_legend_content(
        [
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
            (_legend_glyph_fourplex, "FOURPLEX COUNTER RECEPTACLE"),
        ]
    ))
    content.extend(_legend_glyph_duplex(300.0, 300.0))
    pdf_path = tmp_path / "flat-dashed-arc.pdf"
    _write_pdf_with_content(pdf_path, content)
    extracted = extract_pdf(pdf_path, source_id="test:flat-dashed-arc")

    assert len(extracted.vectors) == 4 + 7 + 2
    # The four dashes lie on the arc's circle; nothing drawn for the legend
    # or the receptacle does.
    arc_ids = {
        vector.element_id
        for vector in extracted.vectors
        if all(
            math.isclose(
                math.hypot(point[0] - 300.0, point[1] - 300.0),
                80.0,
                abs_tol=0.2,
            )
            for point in vector.points_pt
        )
    }
    assert len(arc_ids) == 4
    assert pdf_electrical_importer._dashed_arc_train_vector_ids(
        extracted.vectors
    ) == arc_ids
    model = ElectricalPdfImporter().import_document(extracted)
    assert [
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
            round(device.attributes["pdf_electrical"]["source_position_pt"]["y"]),
        )
        for device in model.electrical_devices
    ] == [("receptacle_duplex", 300, 300)]


def test_dashed_arc_filter_never_chains_dashes_across_pages(
    tmp_path: Path,
) -> None:
    # Three dashes of one arc on page 1 and the other three, at the same
    # coordinates, on page 2: neither page holds an arc train of four.
    dashes = _arc_dash_commands(
        (300.0, 300.0),
        60.0,
        start_angle=0.0,
        dash_angle=0.25,
        gap_angle=0.1,
        count=6,
    )
    writer = PdfWriter()
    for page_dashes in (dashes[:3], dashes[3:]):
        page = writer.add_blank_page(width=612.0, height=792.0)
        stream = DecodedStreamObject()
        stream.set_data("\n".join(page_dashes).encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    pdf_path = tmp_path / "two-page-dashes.pdf"
    with pdf_path.open("wb") as handle:
        writer.write(handle)
    extracted = extract_pdf(pdf_path, source_id="test:two-page-dashes")

    assert Counter(vector.page for vector in extracted.vectors) == Counter(
        {1: 3, 2: 3}
    )
    assert pdf_electrical_importer._dashed_arc_train_vector_ids(
        extracted.vectors
    ) == set()
    # The same six dashes on one page are one arc train.
    single_path = tmp_path / "one-page-dashes.pdf"
    _write_pdf_with_content(single_path, dashes)
    single = extract_pdf(single_path, source_id="test:one-page-dashes")
    assert len(
        pdf_electrical_importer._dashed_arc_train_vector_ids(single.vectors)
    ) == 6


def _legend_glyph_circle_bar(x: float, y: float) -> list[str]:
    radius = 4.5
    points = tuple(
        (
            x + radius * math.cos(index * math.pi / 6.0),
            y + radius * math.sin(index * math.pi / 6.0),
        )
        for index in range(12)
    )
    return [
        _cad_path_command(points, close=True),
        _cad_path_command(((x - radius, y), (x + radius, y)), close=False),
    ]


_SMALL_LEGEND_FRAME_BBOX = (72.0, 400.0, 502.0, 720.0)


def _small_legend_frame() -> list[str]:
    x0, y0, x1, y1 = _SMALL_LEGEND_FRAME_BBOX
    return [
        _cad_rect_command(36.0, 36.0, 1128.0, 720.0),
        _cad_rect_command(x0, y0, x1 - x0, y1 - y0),
        *_title_double_rule(x1),
        _cad_text_command(84.0, 712.0, _LEGEND_TITLE, 9.0),
    ]


def test_wrapped_legend_labels_split_at_the_row_gap_not_the_midpoint(
    tmp_path: Path,
) -> None:
    # One column of wrapped labels at a 7 pt line pitch. The smoke alarm row
    # wraps onto four lines with its glyph beside the FIRST line; the smoke/CO
    # row below wraps onto three with its glyph beside the SECOND. The rows
    # sit one 9 pt row gap apart, close enough that both labels chain into
    # one column run. Midway between the two glyph lines falls above the
    # smoke alarm's last line, so each glyph keeps its own whole label only
    # when the split lands at the wider row gap.
    font = 6.5
    pitch = 7.0
    row_gap = 9.0
    sa_lines = ("IONIZATION SMOKE", "ALARM, 120 VAC", "WITH SEALED", "LITHIUM CELL")
    sca_lines = ("DUAL SENSOR SMOKE/", "CARBON MONOXIDE", "DETECTOR")
    sa_top = 648.0
    sa_ys = [sa_top - pitch * index for index in range(len(sa_lines))]
    sca_top = sa_ys[-1] - row_gap
    sca_ys = [sca_top - pitch * index for index in range(len(sca_lines))]
    visual_offset = 0.35 * font
    sa_glyph_y = sa_ys[0] + visual_offset
    sca_glyph_y = sca_ys[1] + visual_offset
    assert sa_ys[-1] < (sa_glyph_y + sca_glyph_y) / 2.0
    content = [
        *_small_legend_frame(),
        _cad_text_command(84.0, 686.0, "LIFE SAFETY AND LIGHTING", 8.0),
    ]
    content.extend(_legend_glyph_recessed_light(116.0, 668.0 + visual_offset))
    content.append(_cad_text_command(152.0, 668.0, "4 IN RECESSED DOWNLIGHT", font))
    content.extend(_legend_glyph_circle_bar(116.0, sa_glyph_y))
    for y, text in zip(sa_ys, sa_lines):
        content.append(_cad_text_command(152.0, y, text, font))
    content.extend(_legend_glyph_smoke_alarm(116.0, sca_glyph_y))
    for y, text in zip(sca_ys, sca_lines):
        content.append(_cad_text_command(152.0, y, text, font))
    content.extend(_legend_glyph_ceiling_light(116.0, 584.0 + visual_offset))
    content.append(_cad_text_command(152.0, 584.0, "DRUM CEILING LIGHT", font))
    content.extend(_legend_glyph_smoke_alarm(850.0, 600.0))
    content.extend(_legend_glyph_circle_bar(850.0, 500.0))
    pdf_path = tmp_path / "wrapped-legend-labels.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:wrapped-legend-labels")
    model = ElectricalPdfImporter().import_document(extracted)

    labels = {
        device.device_type: device.attributes["pdf_electrical"][
            "shape_recognition"
        ]["legend_row_label"]
        for device in model.electrical_devices
    }
    assert labels == {
        "smoke_co_alarm": " ".join(sca_lines),
        "smoke_alarm": " ".join(sa_lines),
    }
    assert model.to_dict() == ElectricalPdfImporter().import_document(
        extract_pdf(pdf_path, source_id="test:wrapped-legend-labels")
    ).to_dict()
    validate_model(model)


def _legend_glyph_triangle(x: float, y: float) -> list[str]:
    return [
        _cad_path_command(
            ((x - 6.0, y - 5.0), (x + 6.0, y - 5.0), (x, y + 6.0)),
            close=True,
        )
    ]


@pytest.mark.parametrize("dimmer_row", [False, True])
def test_annotation_codes_are_read_only_outside_the_legend_frame(
    tmp_path: Path, dimmer_row: bool
) -> None:
    # A framed legend with a CAT 6 row: a "D" code in the field reads as that
    # data outlet, while the same code on the legend's own sample does not.
    # When the legend also lists a dimmer, "D" is the dimmer glyph and never
    # a data outlet.
    font = 6.5
    rows = [
        (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
        (_legend_glyph_triangle, "CAT6 NETWORK JACK"),
        (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
    ]
    if dimmer_row:
        rows.append((_legend_glyph_dimmer, "SLIDE DIMMER, 1-POLE"))
    content = [
        *_small_legend_frame(),
        _cad_text_command(84.0, 686.0, "DEVICES", 8.0),
    ]
    for index, (glyph, label) in enumerate(rows):
        y = 664.0 - 22.0 * index
        content.extend(glyph(100.0, y))
        content.append(_cad_text_command(136.0, y - 0.35 * font, label, font))
    pdf_path = tmp_path / f"annotation-codes-in-frame-{dimmer_row}.pdf"
    _write_pdf_with_content(
        pdf_path,
        content,
        annotations=(
            {
                "/T": "AutoCAD SHX Text",
                "__rect__": (95.0, 636.0, 105.0, 648.0),
                "/Contents": "D",
            },
            {
                "/T": "AutoCAD SHX Text",
                "__rect__": (845.0, 494.0, 855.0, 506.0),
                "/Contents": "D",
            },
        ),
        width=1200.0,
    )

    extracted = extract_pdf(pdf_path, source_id="test:annotation-codes-in-frame")
    model = ElectricalPdfImporter().import_document(extracted)

    region = _legend_frame_region(model)
    assert region["legend_frame"]["bbox_pt"] == list(_SMALL_LEGEND_FRAME_BBOX)
    assert region["legend_frame"]["inframe_symbols_skipped"] == 1
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert not any(
        row.get("annotation_code") == "D"
        and row["position_pt"]["x"] < _SMALL_LEGEND_FRAME_BBOX[2]
        for row in unresolved
    )
    if dimmer_row:
        assert model.electrical_devices == ()
        assert [
            row["position_pt"]
            for row in unresolved
            if row.get("annotation_code") == "D"
        ] == [{"x": 850.0, "y": 500.0}]
    else:
        assert [
            (device.device_type, device.attributes["pdf_electrical"]["source_position_pt"])
            for device in model.electrical_devices
        ] == [("data_outlet", {"x": 850.0, "y": 500.0})]
    validate_model(model)


def _write_pdf_with_graphics_states(
    path: Path,
    content: list[str],
    *,
    states: dict[str, float],
    form: tuple[str, list[str], dict[str, float]] | None = None,
    width: float = 612.0,
    height: float = 792.0,
) -> None:
    """One page whose content may select /CA+/ca graphics states by name."""

    def ext_gstates(values: dict[str, float]) -> DictionaryObject:
        return DictionaryObject(
            {
                NameObject(f"/{name}"): DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/ExtGState"),
                        NameObject("/CA"): FloatObject(alpha),
                        NameObject("/ca"): FloatObject(alpha),
                    }
                )
                for name, alpha in values.items()
            }
        )

    writer = PdfWriter()
    page = writer.add_blank_page(width=width, height=height)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    resources = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {NameObject("/F1"): writer._add_object(font)}
            ),
            NameObject("/ExtGState"): ext_gstates(states),
        }
    )
    if form is not None:
        form_name, form_content, form_states = form
        form_stream = DecodedStreamObject()
        form_stream.set_data("\n".join(form_content).encode("ascii"))
        form_stream.update(
            {
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Form"),
                NameObject("/BBox"): ArrayObject(
                    [NumberObject(0), NumberObject(0), NumberObject(width), NumberObject(height)]
                ),
                NameObject("/Resources"): DictionaryObject(
                    {NameObject("/ExtGState"): ext_gstates(form_states)}
                ),
            }
        )
        resources[NameObject("/XObject")] = DictionaryObject(
            {NameObject(f"/{form_name}"): writer._add_object(form_stream)}
        )
    page[NameObject("/Resources")] = resources
    stream = DecodedStreamObject()
    stream.set_data("\n".join(content).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)


def test_extractor_records_translucent_paint_through_q_q_and_forms(
    tmp_path: Path,
) -> None:
    content = [
        _cad_path_command(((10.0, 10.0), (60.0, 10.0)), close=False),
        "q /GS0 gs",
        _cad_path_command(((10.0, 20.0), (60.0, 20.0)), close=False),
        "10 30 20 20 re f",
        "Q",
        _cad_path_command(((10.0, 60.0), (60.0, 60.0)), close=False),
        # The form sets its own translucent state without q/Q; the implicit
        # q/Q around a form keeps that state from leaking onto the page.
        "/Fm0 Do",
        _cad_path_command(((10.0, 80.0), (60.0, 80.0)), close=False),
    ]
    pdf_path = tmp_path / "translucent-paint.pdf"
    _write_pdf_with_graphics_states(
        pdf_path,
        content,
        states={"GS0": 0.3},
        form=(
            "Fm0",
            ["/GSF gs", _cad_path_command(((10.0, 70.0), (60.0, 70.0)), close=False)],
            {"GSF": 0.5},
        ),
    )
    extracted = extract_pdf(pdf_path, source_id="test:translucent-paint")
    repeated = extract_pdf(pdf_path, source_id="test:translucent-paint")
    assert extracted == repeated

    by_y = {
        round(vector.points_pt[0][1]): vector.metadata for vector in extracted.vectors
    }
    assert "stroke_alpha" not in by_y[10] and "fill_alpha" not in by_y[10]
    assert by_y[20]["stroke_alpha"] == 0.3
    assert "fill_alpha" not in by_y[20]
    assert by_y[30]["fill_alpha"] == 0.3
    assert "stroke_alpha" not in by_y[30]
    assert "stroke_alpha" not in by_y[60]
    assert by_y[70]["stroke_alpha"] == 0.5
    assert "stroke_alpha" not in by_y[80]


def test_screened_architecture_does_not_chain_into_device_glyphs(
    tmp_path: Path,
) -> None:
    # A duplex receptacle drawn opaque against a wall traced translucent: the
    # wall strokes touch the glyph and, chained with it, would make one
    # cluster far over the glyph size limit.
    font = 6.5
    content = [
        _cad_text_command(84.0, 712.0, _LEGEND_TITLE, 9.0),
    ]
    for index, (glyph, label) in enumerate(
        (
            (_legend_glyph_fourplex, "QUAD RECEPTACLE"),
            (_legend_glyph_toggle, "OCCUPANCY TOGGLE"),
            (_legend_glyph_duplex, "DUPLEX SPLIT-WIRED RECEPTACLE"),
        )
    ):
        y = 680.0 - 24.0 * index
        content.extend(glyph(116.0, y))
        content.append(_cad_text_command(152.0, y - 0.35 * font, label, font))
    wall = []
    for step in range(12):
        x = 380.0 + 12.0 * step
        wall.append(_cad_path_command(((x, 405.5), (x + 11.0, 405.5)), close=False))
        wall.append(_cad_path_command(((x, 409.0), (x + 11.0, 409.0)), close=False))
    content.extend(["q /GS0 gs", *wall, "Q"])
    content.extend(_legend_glyph_duplex(450.0, 400.0))
    # The same wall with its own receptacle, all painted opaque, stays one
    # oversized cluster: only the screened paint is set apart.
    opaque_wall = [
        command.replace("405.500", "205.500").replace("409.000", "209.000")
        for command in wall
    ]
    content.extend(opaque_wall)
    content.extend(_legend_glyph_duplex(450.0, 200.0))
    pdf_path = tmp_path / "screened-architecture.pdf"
    _write_pdf_with_graphics_states(pdf_path, content, states={"GS0": 0.3})

    extracted = extract_pdf(pdf_path, source_id="test:screened-architecture")
    screened = pdf_electrical_importer._screened_background_vector_ids(
        extracted.vectors
    )
    assert len(screened) == 24
    model = ElectricalPdfImporter().import_document(extracted)

    devices = [
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
            round(device.attributes["pdf_electrical"]["source_position_pt"]["y"]),
        )
        for device in model.electrical_devices
    ]
    assert devices == [("receptacle_duplex", 450, 400)]
    assert model.to_dict() == ElectricalPdfImporter().import_document(
        extract_pdf(pdf_path, source_id="test:screened-architecture")
    ).to_dict()
    validate_model(model)


def test_an_entirely_translucent_page_keeps_its_paths_for_glyphs(
    tmp_path: Path,
) -> None:
    content = ["/GS0 gs", *_legend_glyph_duplex(300.0, 300.0)]
    pdf_path = tmp_path / "all-translucent.pdf"
    _write_pdf_with_graphics_states(pdf_path, content, states={"GS0": 0.3})
    extracted = extract_pdf(pdf_path, source_id="test:all-translucent")
    assert all(
        vector.metadata.get("stroke_alpha") == 0.3 for vector in extracted.vectors
    )
    assert pdf_electrical_importer._screened_background_vector_ids(
        extracted.vectors
    ) == set()
    # Through the real importer the page's only cluster stays evidence: with
    # nothing opaque on the page the translucent paint is not screened
    # architecture, so the cluster is kept and reported, never dropped.
    model = ElectricalPdfImporter().import_document(extracted)
    assert model.electrical_devices == ()
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert any(
        row["kind"] == "vector_cluster"
        and abs(row["position_pt"]["x"] - 300.0) <= 5.0
        and abs(row["position_pt"]["y"] - 300.0) <= 5.0
        for row in unresolved
    )
    validate_model(model)


def _simple_legend_content(
    rows: list[tuple[object, str]],
) -> list[str]:
    font = 6.5
    content = [_cad_text_command(84.0, 712.0, _LEGEND_TITLE, 9.0)]
    for index, (glyph, label) in enumerate(rows):
        y = 680.0 - 26.0 * index
        content.extend(glyph(116.0, y))  # type: ignore[operator]
        content.append(_cad_text_command(152.0, y - 0.35 * font, label, font))
    return content


def test_dashed_arcs_leaving_a_device_do_not_swallow_its_glyph(
    tmp_path: Path,
) -> None:
    # Two circuit arcs leave one duplex receptacle at 45 degrees, each drawn
    # as 10 pt dashes with 2 pt gaps: inside the glyph clustering gap, so
    # without the arc filter the glyph and both arcs chain into one cluster
    # far over the glyph size limit. The glyph's own bar is a dash-sized
    # straight stroke touching both arcs, and the two arcs meet at the glyph.
    content = _simple_legend_content(
        [
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
            (_legend_glyph_fourplex, "FOURPLEX COUNTER RECEPTACLE"),
        ]
    )
    radius = 80.0
    dash = 10.0 / radius
    step = 12.0 / radius
    count = 8
    offset = radius / math.sqrt(2.0)
    # The right arc runs clockwise up and away from the glyph's right end,
    # the left arc counter-clockwise from its left end.
    right_arc = _arc_dash_commands(
        (450.0 + _DUPLEX_HALF_WIDTH_PT + offset, 400.0 - offset),
        radius,
        start_angle=3.0 * math.pi / 4.0 - dash - (count - 1) * step,
        dash_angle=dash,
        gap_angle=step - dash,
        count=count,
    )
    left_arc = _arc_dash_commands(
        (450.0 - _DUPLEX_HALF_WIDTH_PT - offset, 400.0 - offset),
        radius,
        start_angle=math.pi / 4.0,
        dash_angle=dash,
        gap_angle=step - dash,
        count=count,
    )
    content.extend(right_arc + left_arc)
    content.extend(_legend_glyph_duplex(450.0, 400.0))
    pdf_path = tmp_path / "arcs-at-device.pdf"
    _write_pdf_with_content(pdf_path, content)

    extracted = extract_pdf(pdf_path, source_id="test:arcs-at-device")
    arc_vectors = {
        vector.element_id
        for vector in extracted.vectors
        if len(vector.points_pt) == 2
        and vector.points_pt[0][0] > 300.0
        and min(vector.points_pt[0][1], vector.points_pt[-1][1]) > 399.5
        and abs(vector.points_pt[0][1] - vector.points_pt[-1][1]) > 0.01
    }
    assert len(arc_vectors) == 2 * count
    assert pdf_electrical_importer._dashed_arc_train_vector_ids(
        extracted.vectors
    ) == arc_vectors

    model = ElectricalPdfImporter().import_document(extracted)
    assert [
        (
            device.device_type,
            device.attributes["pdf_electrical"]["source_position_pt"],
        )
        for device in model.electrical_devices
    ] == [("receptacle_duplex", {"x": 450.0, "y": 400.0})]
    validate_model(model)


def _legend_glyph_chord_circle(x: float, y: float) -> list[str]:
    radius = 9.5
    corners = [
        (
            x + radius * math.cos(index * math.pi / 4.0),
            y + radius * math.sin(index * math.pi / 4.0),
        )
        for index in range(8)
    ]
    return [
        _cad_path_command((corners[index], corners[(index + 1) % 8]), close=False)
        for index in range(8)
    ]


def test_a_glyph_outline_drawn_as_separate_chords_is_not_an_arc(
    tmp_path: Path,
) -> None:
    # A recessed light whose circle is exported as eight separate touching
    # chords: its chords fit one circle, but a circle that small closes inside
    # the glyph size limit, so it stays a glyph in the legend and the field.
    content = _simple_legend_content(
        [
            (_legend_glyph_duplex, "DUPLEX TAMPER-RESISTANT RECEPTACLE"),
            (_legend_glyph_toggle, "3-WAY ROCKER TOGGLE"),
            (_legend_glyph_chord_circle, "4 IN RECESSED DOWNLIGHT"),
        ]
    )
    content.extend(_legend_glyph_chord_circle(450.0, 400.0))
    pdf_path = tmp_path / "chord-circle.pdf"
    _write_pdf_with_content(pdf_path, content)

    extracted = extract_pdf(pdf_path, source_id="test:chord-circle")
    assert pdf_electrical_importer._dashed_arc_train_vector_ids(
        extracted.vectors
    ) == set()
    model = ElectricalPdfImporter().import_document(extracted)
    assert [
        (
            device.device_type,
            device.attributes["pdf_electrical"]["source_position_pt"],
        )
        for device in model.electrical_devices
    ] == [("luminaire", {"x": 450.0, "y": 400.0})]
    validate_model(model)


_HEXAGON_KEYNOTE_GLYPH_XS = tuple(
    index * math.pi / 6.0 for index in range(6)
)


def _legend_glyph_hexagon(x: float, y: float) -> list[str]:
    radius = 7.0
    points = tuple(
        (x + radius * math.cos(angle), y + radius * math.sin(angle))
        for angle in _HEXAGON_KEYNOTE_GLYPH_XS
    )
    return [_cad_path_command(points, close=True)]


def test_a_keynotes_column_beside_an_unframed_legend_does_not_become_it(
    tmp_path: Path,
) -> None:
    # An unframed three-row legend sits beside a four-row keynote column of
    # hexagons. The keynote group belongs to its KEYNOTES heading; a legend
    # title within reach must not pull the group in, or the sheet's keynote
    # geometry takes over the legend region and the legend's own field device
    # has no row left to match.
    font = 6.5
    content = [_cad_text_command(392.0, 712.0, _LEGEND_TITLE, 9.0)]
    for index, (glyph, label) in enumerate(
        (
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
            (_legend_glyph_ceiling_light, "DRUM CEILING LIGHT"),
        )
    ):
        y = 680.0 - 26.0 * index
        content.extend(glyph(400.0, y))
        content.append(_cad_text_command(436.0, y - 0.35 * font, label, font))
    content.append(_cad_text_command(84.0, 712.0, "KEYNOTES", 8.0))
    for index in range(4):
        y = 676.0 - 22.0 * index
        content.extend(_legend_glyph_hexagon(116.0, y))
        content.append(
            _cad_text_command(140.0, y - 0.35 * font, f"NOTE {index + 1} HEX MARK", font)
        )
    content.extend(_legend_glyph_duplex(850.0, 500.0))
    pdf_path = tmp_path / "keynotes-beside-legend.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:keynotes-beside-legend")
    model = ElectricalPdfImporter().import_document(extracted)

    regions = model.attributes["pdf_electrical"]["legend_recognition"]["regions"]
    assert len(regions) == 1
    assert regions[0]["heading_text"] == _LEGEND_TITLE
    assert regions[0]["row_count"] == 3
    assert [
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
        )
        for device in model.electrical_devices
    ] == [("receptacle_duplex", 850)]
    validate_model(model)


def test_an_abbreviations_column_beside_an_unframed_legend_leaves_it_intact(
    tmp_path: Path,
) -> None:
    # A four-row abbreviation column stands beside an unframed legend. The
    # abbreviation rows are their own rejected section: they must not become
    # the sheet's legend region even when they are the larger group, and the
    # legend's field receptacle must keep its row.
    font = 6.5
    content = [_cad_text_command(392.0, 712.0, _LEGEND_TITLE, 9.0)]
    for index, (glyph, label) in enumerate(
        (
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
            (_legend_glyph_ceiling_light, "DRUM CEILING LIGHT"),
        )
    ):
        y = 680.0 - 26.0 * index
        content.extend(glyph(400.0, y))
        content.append(_cad_text_command(436.0, y - 0.35 * font, label, font))
    content.append(_cad_text_command(84.0, 706.0, "PLAN ABBREVIATIONS", 8.0))
    for index in range(4):
        y = 676.0 - 22.0 * index
        content.extend(_legend_glyph_abbreviation_letters(116.0, y))
        content.append(
            _cad_text_command(
                140.0,
                y - 0.35 * font,
                f"GANGED WEATHER PROOF ITEM {index + 1}",
                font,
            )
        )
    content.extend(_legend_glyph_duplex(850.0, 500.0))
    pdf_path = tmp_path / "abbrev-beside-legend.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:abbrev-beside-legend")
    model = ElectricalPdfImporter().import_document(extracted)

    regions = model.attributes["pdf_electrical"]["legend_recognition"]["regions"]
    assert len(regions) == 1
    assert regions[0]["heading_text"] == _LEGEND_TITLE
    assert regions[0]["row_count"] == 3
    assert [
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
        )
        for device in model.electrical_devices
    ] == [("receptacle_duplex", 850)]
    validate_model(model)


def test_wrapped_chaining_does_not_merge_rows_whose_words_conflict(
    tmp_path: Path,
) -> None:
    # A dense legend draws one row's sample as an oversized strip-light
    # outline, so that row's label line has no glyph of its own and sits one
    # line pitch above the toggle row. Merging the two lines would classify
    # the toggle glyph as a luminaire from the row above's words; the merged
    # words conflict with the anchored line's own words, so the row must stay
    # ambiguous instead of typing the field toggle.
    font = 6.5
    content = [_cad_text_command(84.0, 712.0, _LEGEND_TITLE, 9.0)]
    # The strip light's sample is an oversized outline, so its label line has
    # no glyph; it sits exactly one 9 pt line pitch above the toggle row.
    content.append(_cad_text_command(152.0, 668.0, "STRIP LIGHT", font))
    content.extend(_legend_glyph_toggle(116.0, 659.0))
    content.append(_cad_text_command(152.0, 659.0, "SINGLE POLE SWITCH", font))
    content.extend(_legend_glyph_toggle(850.0, 500.0))
    pdf_path = tmp_path / "wrapped-conflict.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:wrapped-conflict")
    model = ElectricalPdfImporter().import_document(extracted)

    assert model.electrical_devices == ()
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert any(
        row["kind"] == "legend_label"
        and row["status"] == "unresolved_legend_classification"
        and "STRIP LIGHT" in row["text"]
        and "SINGLE POLE SWITCH" in row["text"]
        for row in unresolved
    )
    validate_model(model)


def test_wrapped_label_chaining_stops_at_column_font_and_pitch_gates(
    tmp_path: Path,
) -> None:
    # Three single-line rows far enough apart that no line is a continuation
    # of its neighbour: each row keeps its own words and its own field match.
    font = 6.5
    content = [_cad_text_command(84.0, 712.0, _LEGEND_TITLE, 9.0)]
    rows = (
        (680.0, _legend_glyph_fourplex, "FOURPLEX COUNTER RECEPTACLE", font),
        # A larger-font heading line above a label is a heading, not a wrap.
        (664.0, _legend_glyph_duplex, "KITCHEN APPLIANCES", 2.0 * font),
        (650.0, _legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE", font),
    )
    for y, glyph, label, size in rows:
        content.extend(glyph(116.0, y))
        content.append(_cad_text_command(152.0, y - 0.35 * font, label, size))
    content.extend(_legend_glyph_fourplex(850.0, 520.0))
    content.extend(_legend_glyph_toggle(890.0, 480.0))
    pdf_path = tmp_path / "wrapped-gates.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:wrapped-gates")
    model = ElectricalPdfImporter().import_document(extracted)

    # The toggle glyph's cluster centre sits a couple of points right of the
    # glyph's insertion x, so compare with a tolerance, not exact rounding.
    by_type = {
        device.device_type: device.attributes["pdf_electrical"][
            "source_position_pt"
        ]
        for device in model.electrical_devices
    }
    assert set(by_type) == {"receptacle_quad", "switch"}
    assert abs(by_type["receptacle_quad"]["x"] - 850.0) <= 3.5
    assert abs(by_type["receptacle_quad"]["y"] - 520.0) <= 3.5
    assert abs(by_type["switch"]["x"] - 890.0) <= 4.0
    assert abs(by_type["switch"]["y"] - 480.0) <= 3.5
    validate_model(model)


def test_framed_legend_drops_rows_under_a_small_rejected_heading(
    tmp_path: Path,
) -> None:
    # Inside the frame a PLAN ABBREVIATIONS heading is drawn just over the
    # label size, below the size gate the section drop uses on its own. The
    # rows it heads, including a letter-drawn "door switch" sample, must still
    # leave the legend: the heading the column join found decides, so the
    # letter group in the field cannot become a switch device through it.
    font = 6.5
    content = _small_legend_frame()
    rows = (
        (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
        (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
        (_legend_glyph_fourplex, "FOURPLEX COUNTER RECEPTACLE"),
    )
    for index, (glyph, label) in enumerate(rows):
        y = 664.0 - 22.0 * index
        content.extend(glyph(100.0, y))
        content.append(_cad_text_command(136.0, y - 0.35 * font, label, font))
    content.append(_cad_text_command(84.0, 596.0, "PLAN ABBREVIATIONS", 1.1 * font))
    for index, label in enumerate(("DOOR SWITCH POSITION", "WEATHER PROOF LENS")):
        y = 576.0 - 16.0 * index
        content.extend(_legend_glyph_abbreviation_letters(100.0, y))
        content.append(_cad_text_command(136.0, y - 0.35 * font, label, font))
    content.extend(_legend_glyph_duplex(850.0, 520.0))
    content.extend(_legend_glyph_toggle(850.0, 480.0))
    content.extend(_legend_glyph_fourplex(890.0, 440.0))
    content.extend(_legend_glyph_abbreviation_letters(810.0, 400.0))
    pdf_path = tmp_path / "small-rejected-heading.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:small-rejected-heading")
    model = ElectricalPdfImporter().import_document(extracted)

    region = _legend_frame_region(model)
    assert region["legend_frame"]["rows_dropped_in_rejected_sections"] == 2
    assert sorted(
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
            round(device.attributes["pdf_electrical"]["source_position_pt"]["y"]),
        )
        for device in model.electrical_devices
    ) == [
        ("receptacle_duplex", 850, 520),
        ("receptacle_quad", 890, 440),
        ("switch", 853, 480),
    ]
    assert not any(
        device.attributes["pdf_electrical"]["shape_recognition"]["legend_row_label"]
        == "DOOR SWITCH POSITION"
        for device in model.electrical_devices
    )
    validate_model(model)


def test_shx_text_boxes_do_not_exclude_field_glyph_strokes(
    tmp_path: Path,
) -> None:
    # Two drawn-text boxes must not swallow the field devices they happen to
    # overlap: a room name drawn at an angle gets a squarish box far bigger
    # than its letters, and a tag box can hold nothing but one stroke of a
    # duplex. Only letter-sized strokes inside run-in text boxes are text.
    font = 6.5
    content = _simple_legend_content(
        [
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
            (_legend_glyph_fourplex, "FOURPLEX COUNTER RECEPTACLE"),
        ]
    )
    content.extend(_legend_glyph_toggle(850.0, 600.0))
    content.extend(_legend_glyph_duplex(850.0, 450.0))
    pdf_path = tmp_path / "shx-boxes-over-field.pdf"
    _write_pdf_with_content(
        pdf_path,
        content,
        annotations=(
            {
                "/T": "AutoCAD SHX Text",
                "__rect__": (820.0, 570.0, 880.0, 630.0),
                "/Contents": "ELECTRICAL ROOM TWO",
            },
            {
                "/T": "AutoCAD SHX Text",
                "__rect__": (835.0, 445.0, 862.0, 455.0),
                "/Contents": "WP GFI",
            },
        ),
        width=1200.0,
    )

    extracted = extract_pdf(pdf_path, source_id="test:shx-boxes-over-field")
    model = ElectricalPdfImporter().import_document(extracted)

    assert sorted(
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
            round(device.attributes["pdf_electrical"]["source_position_pt"]["y"]),
        )
        for device in model.electrical_devices
    ) == [("receptacle_duplex", 850, 450), ("switch", 853, 600)]
    validate_model(model)


def test_a_ruled_viewport_frame_does_not_swallow_field_devices(
    tmp_path: Path,
) -> None:
    # One viewport of a four-viewport grid holds an unframed legend, so its
    # whole ruled viewport closes around the title and passes the sheet
    # fraction check. The viewport is still not a legend: only row samples
    # near their rows leave the field, devices elsewhere in the viewport keep
    # their rows, and an in-frame cluster matching no row stays unresolved
    # evidence instead of a silent count.
    content = [
        _cad_rect_command(36.0, 412.0, 540.0, 344.0),
        _cad_rect_command(612.0, 412.0, 552.0, 344.0),
        _cad_rect_command(36.0, 36.0, 540.0, 360.0),
        _cad_rect_command(612.0, 36.0, 552.0, 360.0),
    ]
    font = 6.5
    content.append(_cad_text_command(84.0, 736.0, _LEGEND_TITLE, 9.0))
    for index, (glyph, label) in enumerate(
        (
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
            (_legend_glyph_ceiling_light, "DRUM CEILING LIGHT"),
        )
    ):
        y = 700.0 - 16.0 * index
        content.extend(glyph(116.0, y))
        content.append(_cad_text_command(152.0, y - 0.35 * font, label, font))
    content.extend(_legend_glyph_duplex(480.0, 600.0))
    content.extend(_legend_glyph_toggle(480.0, 560.0))
    content.extend(_legend_glyph_ceiling_light(480.0, 520.0))
    # A stray mark drawn inside the frame but near the legend rows is legend
    # linework: kept out of the field and reported, not deleted silently.
    content.extend(_legend_glyph_hexagon(160.0, 662.0))
    pdf_path = tmp_path / "viewport-grid.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0, height=792.0)

    extracted = extract_pdf(pdf_path, source_id="test:viewport-grid")
    model = ElectricalPdfImporter().import_document(extracted)

    region = _legend_frame_region(model)
    assert region["legend_frame"]["bbox_pt"] == [36.0, 412.0, 576.0, 756.0]
    assert sorted(
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
            round(device.attributes["pdf_electrical"]["source_position_pt"]["y"]),
        )
        for device in model.electrical_devices
    ) == [
        ("luminaire", 480, 520),
        ("receptacle_duplex", 480, 600),
        ("switch", 483, 560),
    ]
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    assert any(
        row["kind"] == "vector_cluster"
        and abs(row["position_pt"]["x"] - 160.0) <= 5.0
        and abs(row["position_pt"]["y"] - 662.0) <= 5.0
        and "legend frame" in row["reason"]
        for row in unresolved
    )
    validate_model(model)


def test_a_screened_field_device_is_recognized_when_the_page_has_opaque_paint(
    tmp_path: Path,
) -> None:
    # A field receptacle plotted at the sheet's screened alpha keeps its own
    # cluster: screened paths cluster among themselves, so the device still
    # matches its legend row while the screened wall cannot chain into it.
    content = _simple_legend_content(
        [
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
            (_legend_glyph_fourplex, "FOURPLEX COUNTER RECEPTACLE"),
        ]
    )
    wall = [
        _cad_path_command(((700.0 + 24.0 * step, 700.0), (722.0 + 24.0 * step, 700.0)), close=False)
        for step in range(3)
    ]
    content.extend(wall)
    content.extend(["q /GS0 gs", *_legend_glyph_duplex(450.0, 400.0), "Q"])
    pdf_path = tmp_path / "screened-field-device.pdf"
    _write_pdf_with_graphics_states(pdf_path, content, states={"GS0": 0.3})

    extracted = extract_pdf(pdf_path, source_id="test:screened-field-device")
    model = ElectricalPdfImporter().import_document(extracted)

    assert [
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
            round(device.attributes["pdf_electrical"]["source_position_pt"]["y"]),
        )
        for device in model.electrical_devices
    ] == [("receptacle_duplex", 450, 400)]
    lane = model.attributes["pdf_electrical"]
    assert lane["legend_recognition"]["screened_background"]["vector_count"] == 2
    assert lane["legend_recognition"]["screened_background"]["pages"] == [1]
    assert model.to_dict() == ElectricalPdfImporter().import_document(
        extract_pdf(pdf_path, source_id="test:screened-field-device")
    ).to_dict()
    validate_model(model)


def test_symbols_inside_a_legend_table_stay_unresolved_not_deleted(
    tmp_path: Path,
) -> None:
    # Two annotation codes sit inside the symbol-function table of the
    # checked-in notes-column fixture. They are legend-table samples: they
    # must stay out of the field, but as unresolved evidence with the reason
    # and the region's count, not deleted from the output.
    reader = PdfReader(INNER_VIEW_BORDER_LEGEND_FIXTURE)
    writer = PdfWriter()
    writer.append(reader)
    page = writer.pages[0]
    annots = page.get("/Annots")
    if annots is None:
        page[NameObject("/Annots")] = ArrayObject()
        annots = page[NameObject("/Annots")]
    for rect, contents in (
        ((608.0, 198.0, 620.0, 210.0), "1"),
        ((608.0, 244.0, 620.0, 256.0), "2"),
    ):
        annots.append(
            writer._add_object(
                DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/Annot"),
                        NameObject("/Subtype"): NameObject("/Square"),
                        NameObject("/Rect"): ArrayObject(
                            [NumberObject(value) for value in rect]
                        ),
                        NameObject("/F"): NumberObject(64),
                        NameObject("/Border"): ArrayObject(
                            [NumberObject(0), NumberObject(0), NumberObject(0)]
                        ),
                        NameObject("/Contents"): TextStringObject(contents),
                    }
                )
            )
        )
    pdf_path = tmp_path / "notes-column-table-symbols.pdf"
    with pdf_path.open("wb") as handle:
        writer.write(handle)

    extracted = extract_pdf(pdf_path, source_id="test:notes-column-table-symbols")
    model = ElectricalPdfImporter().import_document(extracted)

    region = model.attributes["pdf_electrical"]["legend_recognition"]["regions"][0]
    assert region["method"] == "symbol-function-table"
    assert region["inframe_symbols_skipped"] == 2
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    skipped = [
        row
        for row in unresolved
        if row.get("reason") == "legend sample inside a legend frame or table"
    ]
    assert [(row["position_pt"]["x"], row["position_pt"]["y"]) for row in skipped] == [
        (614.0, 204.0),
        (614.0, 250.0),
    ]
    validate_model(model)


def test_frame_join_does_not_take_groups_outside_the_frame(
    tmp_path: Path,
) -> None:
    # The ruled frame joins the legend's own columns; a glyph-and-label group
    # outside the frame stays out of the region even though it is a well
    # formed row group.
    font = 6.5
    content = _small_legend_frame()
    for index, (glyph, label) in enumerate(
        (
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
        )
    ):
        y = 664.0 - 22.0 * index
        content.extend(glyph(100.0, y))
        content.append(_cad_text_command(136.0, y - 0.35 * font, label, font))
    content.extend(_legend_glyph_fourplex(600.0, 600.0))
    content.append(
        _cad_text_command(636.0, 600.0 - 0.35 * font, "FOURPLEX COUNTER RECEPTACLE", font)
    )
    pdf_path = tmp_path / "group-outside-frame.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:group-outside-frame")
    model = ElectricalPdfImporter().import_document(extracted)

    region = _legend_frame_region(model)
    # Only the two title-column rows are in the region; the outside group is
    # not joined, so the region count pins the frame-containment gate.
    assert region["legend_frame"]["joined_row_groups"] == 0
    assert region["row_count"] == 2
    assert region["classified_row_count"] == 2
    validate_model(model)


def test_unclaimed_tag_text_inside_a_legend_frame_is_unresolved(
    tmp_path: Path,
) -> None:
    # Text inside the legend frame that no row claimed cannot claim a device
    # identity through the text rules either: no device materializes and the
    # text stays one unresolved row.
    font = 6.5
    content = _small_legend_frame()
    for index, (glyph, label) in enumerate(
        (
            (_legend_glyph_toggle, "PADDLE TOGGLE, 1-POLE"),
            (_legend_glyph_duplex, "DUPLEX CONVENIENCE RECEPTACLE"),
        )
    ):
        y = 664.0 - 22.0 * index
        content.extend(glyph(100.0, y))
        content.append(_cad_text_command(136.0, y - 0.35 * font, label, font))
    content.append(_cad_text_command(300.0, 480.0, "EVSE-1", 7.0))
    pdf_path = tmp_path / "inframe-tag.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:inframe-tag")
    model = ElectricalPdfImporter().import_document(extracted)

    assert model.electrical_devices == ()
    unresolved = model.attributes["pdf_electrical"]["unresolved_observations"]
    inframe_tags = [
        row
        for row in unresolved
        if row["kind"] == "text" and row["text"] == "EVSE-1"
    ]
    assert len(inframe_tags) == 1
    assert inframe_tags[0]["status"] == "unresolved_identity"
    assert inframe_tags[0]["reason"].startswith("text inside a legend frame")
    validate_model(model)


def test_shx_box_lookup_stays_indexed_at_scale() -> None:
    # The drawn-text containment check is vectors times boxes unless the
    # boxes are indexed; two thousand boxes over twenty thousand strokes must
    # resolve through the index and agree with a direct scan on a sample.
    symbols = [
        PdfSymbolObservation(
            element_id=f"p1:annotation:{index:05d}",
            page=1,
            name="SHX",
            x_pt=10.0 * index + 4.0,
            y_pt=6.0,
            source_kind="annotation:square",
            metadata={
                "cad_shx_text": True,
                "contents": "CONDUIT",
                "rect_pt": [
                    10.0 * index,
                    0.0,
                    10.0 * index + 64.0,
                    12.0,
                ],
            },
        )
        for index in range(2000)
    ]
    index = pdf_electrical_importer._ShxTextBoxIndex(
        symbols, multi_character_only=True
    )
    sample_rows = list(range(0, 20000, 97))
    for row in sample_rows:
        x0 = float(row)
        x1 = x0 + 14.0
        brute = any(
            box[0] <= x1 + 0.5 and box[2] >= x0 - 0.5
            for box in (
                (10.0 * item, 0.0, 10.0 * item + 64.0, 12.0)
                for item in range(2000)
            )
        )
        got = bool(index.candidates(1, x0, x1))
        assert got == brute, (row, got, brute)
    count = sum(
        bool(
            index.candidates(
                1,
                float(row),
                float(row) + 14.0,
            )
        )
        for row in range(20000)
    )
    assert count > 0
    # A rotated (squarish) drawn-text box is dropped from the index at build
    # time, and a stroke longer than a box is tall is never a letter.
    rotated = PdfSymbolObservation(
        element_id="p1:annotation:09000",
        page=1,
        name="SHX",
        x_pt=48.0,
        y_pt=48.0,
        source_kind="annotation:square",
        metadata={
            "cad_shx_text": True,
            "contents": "ELECTRICAL ROOM TWO",
            "rect_pt": [0.0, 0.0, 60.0, 60.0],
        },
    )
    rotated_index = pdf_electrical_importer._ShxTextBoxIndex(
        [rotated], multi_character_only=True
    )
    assert rotated_index.candidates(1, 10.0, 20.0) == ()
    assert not pdf_electrical_importer._stroke_is_letter_sized(
        (0.0, 0.0, 15.0, 0.0),
        (835.0, 445.0, 862.0, 455.0),
    )
    assert pdf_electrical_importer._stroke_is_letter_sized(
        (0.0, 0.0, 0.0, 7.0),
        (835.0, 445.0, 862.0, 455.0),
    )


def test_tag_letters_touching_a_recessed_light_do_not_retype_it(
    tmp_path: Path,
) -> None:
    # A recessed downlight carries its own circuit tag letters touching the
    # glyph. The tagged smoke/CO legend sample carries letters too, so shape
    # matching can prefer the tagged row and over-count a smoke/CO alarm
    # where the floor plan put a light. Correct behaviour is the luminaire.
    font = 6.5
    content = _simple_legend_content(
        [
            (_legend_glyph_duplex, "DUPLEX TAMPER-RESISTANT RECEPTACLE"),
            (_legend_glyph_toggle, "3-WAY ROCKER TOGGLE"),
            (_legend_glyph_chord_circle, "4 IN RECESSED DOWNLIGHT"),
            (_legend_glyph_smoke_alarm, "SMOKE/ CARBON MONOXIDE UNIT"),
        ]
    )
    # Tag letters drawn beside the smoke/CO legend sample, whose glyph is the
    # fourth row of _simple_legend_content at (116, 602).
    content.extend(
        _cad_path_command(
            ((123.5 + offset, 600.0 + offset), (125.5 + offset, 602.0 + offset)),
            close=False,
        )
        for offset in (0.0, 3.0, 6.0)
    )
    # The field recessed light with its own tag letters touching the glyph.
    content.extend(_legend_glyph_chord_circle(850.0, 500.0))
    content.extend(
        _cad_path_command(
            ((858.5 + offset, 498.0 + offset), (860.5 + offset, 500.0 + offset)),
            close=False,
        )
        for offset in (0.0, 3.0, 6.0)
    )
    pdf_path = tmp_path / "tagged-recessed-light.pdf"
    _write_pdf_with_content(pdf_path, content, width=1200.0)

    extracted = extract_pdf(pdf_path, source_id="test:tagged-recessed-light")
    model = ElectricalPdfImporter().import_document(extracted)

    assert [
        (
            device.device_type,
            round(device.attributes["pdf_electrical"]["source_position_pt"]["x"]),
        )
        for device in model.electrical_devices
    ] == [("luminaire", 850)]
    validate_model(model)


def test_rejected_heading_word_boundary_and_notes_above_legend_heading() -> None:
    """``DENOTES`` is not ``NOTES``, and a NOTES section above a LEGEND heading does not poison it."""
    from oabm.importers.pdf_electrical.importer import (
        _heading_has_rejected_legend_context,
        _nearest_section_heading,
        _LegendRow,
        _VectorCluster,
    )

    def _obs(eid: str, x: float, y: float, label: str) -> PdfTextObservation:
        return PdfTextObservation(
            element_id=eid,
            page=1,
            text=label,
            x_pt=x,
            y_pt=y,
            font_size_pt=10.0,
        )

    assert not _heading_has_rejected_legend_context(_obs("t1", 100.0, 500.0, "HATCHED AREA DENOTES NEW WORK"))
    assert _heading_has_rejected_legend_context(_obs("t2", 100.0, 500.0, "GENERAL NOTES"))
    assert _heading_has_rejected_legend_context(_obs("t3", 100.0, 500.0, "KEYNOTES"))

    notes_heading = _obs("h_notes", 500.0, 700.0, "GENERAL NOTES")
    legend_heading = _obs("h_legend", 500.0, 540.0, "REFLECTED CEILING PLAN LEGEND")
    denotes_row = _obs("r_denotes", 530.0, 520.0, "HATCHED AREA DENOTES NEW WORK")
    row_label = _obs("r_lum", 530.0, 495.0, "2X2 LED LIGHT FIXTURE")
    cluster = _VectorCluster(
        page=1,
        vectors=(),
        bbox_pt=(505.0, 490.0, 520.0, 505.0),
        center_pt=(512.5, 497.5),
        shape_signature="rect",
        geometry_key="rect:15x15",
    )
    row = _LegendRow(
        cluster=cluster,
        label=row_label,
        classification=("device", "luminaire", 0.91),
        classification_candidates=(),
        orientation="right",
        horizontal_gap_pt=10.0,
    )
    found = _nearest_section_heading(
        (row,),
        (notes_heading, legend_heading, denotes_row, row_label),
        (),
        allow_beside=True,
        require_legend_title=True,
    )
    assert found is not None
    assert found.element_id == "h_legend"

    # A rejected heading placed *below* the legend heading and above the row still rejects.
    notes_below = _obs("h_notes_below", 500.0, 515.0, "GENERAL NOTES")
    rejected_found = _nearest_section_heading(
        (row,),
        (legend_heading, notes_below, row_label),
        (),
        allow_beside=True,
        require_legend_title=True,
    )
    assert rejected_found is None


def test_default_symbol_rules_plural_lighting_and_exit_signage() -> None:
    """Plural lighting fixture labels resolve to luminaire, and exit signage resolves to exit_sign."""
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _classify_semantic_text,
    )

    for label in (
        "2X4 LED TROFFERS",
        "EMERGENCY LIGHTS",
        "WALL SCONCES",
        "RECESSED DOWNLIGHTS",
        "LED LUMINAIRES",
        "SURFACE LIGHT FIXTURES",
        "EXTERIOR FLOODLIGHTS",
    ):
        classification, _ = _classify_semantic_text(
            label, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.08
        )
        assert classification is not None, f"expected classification for {label!r}"
        assert classification[:2] == ("device", "luminaire"), f"got {classification} for {label!r}"

    for label in (
        "EXIT SIGN",
        "DUAL-FACE EXIT SIGNS",
        "COMBO EXIT SIGNAGE AND EGRESS LIGHTS",
    ):
        classification, _ = _classify_semantic_text(
            label, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.08
        )
        assert classification is not None, f"expected classification for {label!r}"
        assert classification[:2] == ("device", "exit_sign"), f"got {classification} for {label!r}"


@pytest.mark.parametrize(
    "prose",
    [
        "SWITCHBOARD OR MOTOR CONTROL CENTER",
        "TRANSFORMER TO REMAIN IN SERVICE",
        "TRANSFORMER ROOM CLEARANCE",
        "SWITCHGEAR SCHEDULE",
        "SWITCHBOARD 200A",
        "TRANSFORMER 75 KVA",
    ],
)
def test_equipment_text_rules_reject_prose_and_ratings(prose):
    from oabm.importers.pdf_electrical.importer import _text_entity_hits
    assert _text_entity_hits(prose) == []


@pytest.mark.parametrize(
    "label,expected",
    [
        ("SWBD MSB", [("equipment", "switchboard", "MSB", 0.95)]),
        ("TRANSFORMER 1T1", [("equipment", "transformer", "1T1", 0.95)]),
        ("XFMR \u201cTX-2\u201d", [("equipment", "transformer", "TX-2", 0.95)]),
        ("SWITCHBOARD A", [("equipment", "switchboard", "A", 0.95)]),
    ],
)
def test_equipment_text_rules_accept_real_tags(label, expected):
    from oabm.importers.pdf_electrical.importer import _text_entity_hits
    assert _text_entity_hits(label) == expected


@pytest.mark.parametrize(
    "label",
    [
        "HOMERUN TO PANEL",
        "HOME RUN TO PANELBOARD",
        "HOMERUNS TO SUBPANEL",
    ],
)
def test_homerun_legend_labels_do_not_classify_as_panelboard(label):
    from oabm.importers.pdf_electrical.importer import DEFAULT_SYMBOL_RULES
    matches = [r.canonical_type for r in DEFAULT_SYMBOL_RULES if re.search(r.pattern, label, re.I)]
    assert "panelboard" not in matches


@pytest.mark.parametrize(
    "label",
    [
        "EXIT LIGHT",
        "EXIT LIGHTS",
        "WALL EXIT FIXTURE",
        "EXIT SIGN",
    ],
)
def test_exit_light_legend_labels_classify_as_exit_sign(label):
    from oabm.importers.pdf_electrical.importer import DEFAULT_SYMBOL_RULES
    matches = [r.canonical_type for r in DEFAULT_SYMBOL_RULES if re.search(r.pattern, label, re.I)]
    assert matches == ["exit_sign"]


def test_merge_inline_legend_fragments_rejoins_hyphen_and_slash_triples():
    from oabm.importers.pdf_electrical.importer import _merge_inline_legend_fragments

    texts = (
        PdfTextObservation(element_id="p1:t1", page=1, text="3", x_pt=100.0, y_pt=200.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t2", page=1, text="-", x_pt=108.0, y_pt=200.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t3", page=1, text="WAY WALL SWITCH", x_pt=113.0, y_pt=200.0, font_size_pt=9.0),
        # Chained 5-fragment label
        PdfTextObservation(element_id="p1:t4", page=1, text="SURFACE", x_pt=100.0, y_pt=180.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t5", page=1, text="-", x_pt=142.0, y_pt=180.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t6", page=1, text="MOUNTED", x_pt=147.0, y_pt=180.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t7", page=1, text="/", x_pt=195.0, y_pt=180.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t8", page=1, text="PANEL", x_pt=200.0, y_pt=180.0, font_size_pt=9.0),
        # Separate far-right column must not merge across a wide gap
        PdfTextObservation(element_id="p1:t9", page=1, text="COL1", x_pt=100.0, y_pt=160.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t10", page=1, text="-", x_pt=350.0, y_pt=160.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t11", page=1, text="COL2", x_pt=355.0, y_pt=160.0, font_size_pt=9.0),
    )
    merged, source_map = _merge_inline_legend_fragments(texts)
    by_id = {obs.element_id: obs.text for obs in merged}
    assert by_id["p1:t1"] == "3-WAY WALL SWITCH"
    assert source_map["p1:t1"] == ("p1:t1", "p1:t2", "p1:t3")
    assert by_id["p1:t4"] == "SURFACE-MOUNTED/PANEL"
    assert source_map["p1:t4"] == ("p1:t4", "p1:t5", "p1:t6", "p1:t7", "p1:t8")
    assert by_id["p1:t9"] == "COL1"
    assert "p1:t9" not in source_map
    assert "p1:t11" in by_id


def test_legend_row_candidates_classify_inline_hyphen_split_label():
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _legend_row_candidates,
        _make_vector_cluster,
    )

    vec = PdfVectorPathObservation(
        element_id="p1:v1",
        page=1,
        points_pt=((80.0, 196.0), (88.0, 196.0), (88.0, 204.0), (80.0, 204.0), (80.0, 196.0)),
        closed=True,
    )
    cluster = _make_vector_cluster((vec,))
    texts = (
        PdfTextObservation(element_id="p1:t1", page=1, text="NON", x_pt=100.0, y_pt=200.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t2", page=1, text="-", x_pt=121.0, y_pt=200.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t3", page=1, text="FUSED DISCONNECT", x_pt=126.0, y_pt=200.0, font_size_pt=9.0),
    )
    rows = _legend_row_candidates((cluster,), texts, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)
    assert len(rows) == 1
    assert rows[0].label.text == "NON-FUSED DISCONNECT"
    assert rows[0].classification is not None
    assert rows[0].classification[:2] == ("device", "disconnect")
    assert rows[0].label_source_element_ids == ("p1:t1", "p1:t2", "p1:t3")


def test_long_multiword_legend_label_matches_field_glyph() -> None:
    """Legend rows with standard mounting/voltage clauses (>6 words, >48 chars)
    should still be recognized as legend prototypes instead of dropped."""
    from oabm.importers.pdf_electrical import (
        ElectricalPdfImporter,
        PdfElectricalDocument,
        PdfTextObservation,
        PdfVectorPathObservation,
    )

    def _box(prefix: str, cx: float, cy: float, half: float = 5.0) -> list[PdfVectorPathObservation]:
        return [
            PdfVectorPathObservation(
                element_id=f"{prefix}:a",
                page=1,
                points_pt=((cx - half, cy - half), (cx + half, cy - half)),
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}:b",
                page=1,
                points_pt=((cx + half, cy - half), (cx + half, cy + half)),
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}:c",
                page=1,
                points_pt=((cx + half, cy + half), (cx - half, cy + half)),
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}:d",
                page=1,
                points_pt=((cx - half, cy + half), (cx - half, cy - half)),
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}:e",
                page=1,
                points_pt=((cx - half, cy), (cx + half, cy)),
            ),
        ]

    def _tri(prefix: str, cx: float, cy: float, half: float = 5.0) -> list[PdfVectorPathObservation]:
        return [
            PdfVectorPathObservation(
                element_id=f"{prefix}:a",
                page=1,
                points_pt=((cx - half, cy - half), (cx + half, cy - half)),
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}:b",
                page=1,
                points_pt=((cx + half, cy - half), (cx, cy + half)),
            ),
            PdfVectorPathObservation(
                element_id=f"{prefix}:c",
                page=1,
                points_pt=((cx, cy + half), (cx - half, cy - half)),
            ),
        ]

    doc = PdfElectricalDocument(
        source_id="synthetic:long-legend-label",
        page_count=1,
        texts=(
            PdfTextObservation(element_id="t0", page=1, text="ELECTRICAL LEGEND:", x_pt=50.0, y_pt=360.0, font_size_pt=12.0),
            PdfTextObservation(
                element_id="t1",
                page=1,
                text="20A 120V DUPLEX RECEPTACLE, WITH GFCI AT 18 IN AFF",
                x_pt=80.0,
                y_pt=320.0,
                font_size_pt=8.0,
            ),
            PdfTextObservation(
                element_id="t2",
                page=1,
                text="CEILING MOUNTED LED TROFFER LIGHT FIXTURE, 2X4",
                x_pt=80.0,
                y_pt=280.0,
                font_size_pt=8.0,
            ),
        ),
        vectors=(
            *_box("leg1", 60.0, 320.0),
            *_tri("leg2", 60.0, 280.0),
            *_box("fld1", 400.0, 200.0),
        ),
    )
    model = ElectricalPdfImporter().import_document(doc)
    assert len(model.electrical_devices) == 1
    assert model.electrical_devices[0].device_type == "receptacle_duplex"


def test_multiple_disjoint_titled_legends_on_same_page_do_not_emit_false_devices() -> None:
    """When a sheet contains two separate titled legend tables, both tables must
    be retained as legend regions so the second table's symbols are not emitted
    as placed field devices."""
    from oabm.importers.pdf_electrical import (
        ElectricalPdfImporter,
        PdfElectricalDocument,
        PdfTextObservation,
        PdfVectorPathObservation,
    )

    def _box(prefix: str, cx: float, cy: float, half: float = 5.0) -> list[PdfVectorPathObservation]:
        return [
            PdfVectorPathObservation(element_id=f"{prefix}:a", page=1, points_pt=((cx - half, cy - half), (cx + half, cy - half))),
            PdfVectorPathObservation(element_id=f"{prefix}:b", page=1, points_pt=((cx + half, cy - half), (cx + half, cy + half))),
            PdfVectorPathObservation(element_id=f"{prefix}:c", page=1, points_pt=((cx + half, cy + half), (cx - half, cy + half))),
            PdfVectorPathObservation(element_id=f"{prefix}:d", page=1, points_pt=((cx - half, cy + half), (cx - half, cy - half))),
        ]

    def _diamond(prefix: str, cx: float, cy: float, half: float = 5.0) -> list[PdfVectorPathObservation]:
        return [
            PdfVectorPathObservation(element_id=f"{prefix}:a", page=1, points_pt=((cx, cy - half), (cx + half, cy))),
            PdfVectorPathObservation(element_id=f"{prefix}:b", page=1, points_pt=((cx + half, cy), (cx, cy + half))),
            PdfVectorPathObservation(element_id=f"{prefix}:c", page=1, points_pt=((cx, cy + half), (cx - half, cy))),
            PdfVectorPathObservation(element_id=f"{prefix}:d", page=1, points_pt=((cx - half, cy), (cx, cy - half))),
        ]

    doc = PdfElectricalDocument(
        source_id="synthetic:two-legends-same-page",
        page_count=1,
        texts=(
            PdfTextObservation(element_id="h1", page=1, text="ELECTRICAL LEGEND:", x_pt=50.0, y_pt=380.0, font_size_pt=12.0),
            PdfTextObservation(element_id="r1", page=1, text="DUPLEX RECEPTACLE", x_pt=80.0, y_pt=340.0, font_size_pt=8.0),
            PdfTextObservation(element_id="r2", page=1, text="WALL SCONCE FIXTURE", x_pt=80.0, y_pt=300.0, font_size_pt=8.0),
            PdfTextObservation(element_id="r3", page=1, text="JUNCTION BOX", x_pt=80.0, y_pt=260.0, font_size_pt=8.0),
            PdfTextObservation(element_id="h2", page=1, text="SINGLE LINE LEGEND:", x_pt=450.0, y_pt=380.0, font_size_pt=12.0),
            PdfTextObservation(element_id="s1", page=1, text="STEP DOWN TRANSFORMER", x_pt=480.0, y_pt=340.0, font_size_pt=8.0),
            PdfTextObservation(element_id="s2", page=1, text="MAIN SWITCHBOARD", x_pt=480.0, y_pt=300.0, font_size_pt=8.0),
        ),
        vectors=(
            *_box("l1", 60.0, 340.0),
            *_diamond("l2", 60.0, 300.0),
            *_box("l3", 60.0, 260.0, half=6.5),
            *_box("s1", 460.0, 340.0),
            *_diamond("s2", 460.0, 300.0),
        ),
    )
    model = ElectricalPdfImporter().import_document(doc)
    assert model.electrical_devices == ()
    assert model.electrical_equipment == ()
def test_occupancy_and_vacancy_sensor_legend_rules_and_occ_code() -> None:
    """Occupancy/vacancy sensor legend rows should classify as occupancy_sensor,
    and OCC should be recognized alongside OS in lighting switch codes."""
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _LIGHTING_SWITCH_CODES,
        _classify_semantic_text,
    )

    occ_cls, _ = _classify_semantic_text(
        "CEILING MOUNTED OCCUPANCY SENSOR", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05
    )
    assert occ_cls is not None
    assert occ_cls[:2] == ("device", "occupancy_sensor")

    vac_cls, _ = _classify_semantic_text(
        "WALL VACANCY SENSOR", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05
    )
    assert vac_cls is not None
    assert vac_cls[:2] == ("device", "occupancy_sensor")

    assert _LIGHTING_SWITCH_CODES["OCC"] == ("occupancy_sensor", "occupancy_sensor")


def test_unframed_legend_symbol_column_excludes_unpaired_clusters():
    """An unpaired glyph sitting inside an unframed title-matched legend's symbol
    column must be excluded as unresolved legend linework rather than emitted as a
    placed field device, while genuine field devices outside the legend still match."""
    def _square(eid: str, x: float, y: float, size: float = 10.0) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((x, y), (x + size, y), (x + size, y + size), (x, y + size), (x, y)),
            closed=True,
        )

    def _triangle(eid: str, x: float, y: float, size: float = 10.0) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((x, y), (x + size, y), (x + size / 2.0, y + size), (x, y)),
            closed=True,
        )

    doc = PdfElectricalDocument(
        source_id="synthetic:unframed-legend-column",
        page_count=1,
        texts=(
            PdfTextObservation(element_id="p1:t0", page=1, text="ELECTRICAL LEGEND", x_pt=40.0, y_pt=300.0, font_size_pt=12.0),
            PdfTextObservation(element_id="p1:t1", page=1, text="DUPLEX RECEPTACLE", x_pt=70.0, y_pt=270.0, font_size_pt=9.0),
            PdfTextObservation(element_id="p1:t2", page=1, text="WALL SWITCH", x_pt=70.0, y_pt=210.0, font_size_pt=9.0),
        ),
        vectors=(
            # Legend row 1 prototype at (40, 266)
            _square("p1:v1", 40.0, 266.0),
            # Unpaired legend sample sitting right between row 1 and row 2 in the symbol column
            _square("p1:v2", 40.0, 236.0),
            # Legend row 2 prototype at (40, 206)
            _triangle("p1:v3", 40.0, 206.0),
            # Genuine installed field device far outside the legend
            _square("p1:v4", 320.0, 240.0),
        ),
    )
    model = ElectricalPdfImporter().import_document(doc)
    assert len(model.electrical_devices) == 1
    assert model.electrical_devices[0].device_type == "receptacle_duplex"
    pos = model.electrical_devices[0].attributes["pdf_electrical"]["source_position_pt"]
    assert pos["x"] > 300.0


def test_lighting_heading_kind_accepts_rcp_legends_and_rejects_sentences():
    from oabm.importers.pdf_electrical.importer import _lighting_heading_kind

    def _obs(text: str) -> PdfTextObservation:
        return PdfTextObservation(element_id="p1:t", page=1, text=text, x_pt=50.0, y_pt=500.0)

    assert _lighting_heading_kind(_obs("CEILING REFLECTED LEGEND")) == "lighting_legend"
    assert _lighting_heading_kind(_obs("RCP SYMBOL LEGEND")) == "lighting_legend"
    assert _lighting_heading_kind(_obs("CEILING REFLECTED LEGEND"), allow_rcp_legend=False) is None
    assert _lighting_heading_kind(_obs("LIGHTING LEGEND"), allow_rcp_legend=False) == "lighting_legend"
    assert _lighting_heading_kind(_obs("Fixture note for legend matching.")) is None


def test_tall_rcp_legend_recognizes_tagged_lighting_rows_and_preserves_general_symbols():
    """A tall RCP legend (>190 pt of contiguous rows) should recognize tagged
    lighting fixture rows near its bottom while keeping the heading available to
    the general symbol legend matcher for pictorial rows."""
    def _rect(eid: str, x: float, y: float, w: float, h: float) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)),
            closed=True,
        )

    def _diamond(eid: str, cx: float, cy: float, r: float = 6.0) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((cx, cy + r), (cx + r, cy), (cx, cy - r), (cx - r, cy), (cx, cy + r)),
            closed=True,
        )

    def _triangle(eid: str, x: float, y: float, size: float = 12.0) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=1,
            points_pt=((x, y), (x + size, y), (x + size / 2.0, y + size), (x, y)),
            closed=True,
        )

    texts = [
        PdfTextObservation(element_id="p1:t0", page=1, text="RCP SYMBOL LEGEND", x_pt=40.0, y_pt=600.0, font_size_pt=12.0),
        PdfTextObservation(element_id="p1:t1", page=1, text="WALL SWITCH", x_pt=95.0, y_pt=560.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t2", page=1, text="EXIT SIGN", x_pt=95.0, y_pt=520.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t3", page=1, text="GRID TILE PANEL", x_pt=95.0, y_pt=480.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t4", page=1, text="AIR SUPPLY VENT", x_pt=95.0, y_pt=440.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t5", page=1, text="AIR RETURN VENT", x_pt=95.0, y_pt=400.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t6", page=1, text="T1", x_pt=48.0, y_pt=360.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t7", page=1, text="RECESSED TROFFER", x_pt=95.0, y_pt=360.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t8", page=1, text="T2", x_pt=48.0, y_pt=330.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t9", page=1, text="LINEAR STRIP FIXTURE", x_pt=95.0, y_pt=330.0, font_size_pt=9.0),
        PdfTextObservation(element_id="p1:t10", page=1, text="T1", x_pt=350.0, y_pt=450.0, font_size_pt=9.0),
    ]
    vectors = [
        _triangle("p1:v0", 49.0, 558.0, size=12.0),
        _diamond("p1:v1", 55.0, 524.0, r=7.0),
        _rect("p1:v2", 42.0, 356.0, 22.0, 12.0),
        _rect("p1:v3", 42.0, 326.0, 26.0, 10.0),
        _diamond("p1:v4", 420.0, 500.0, r=7.0),
        _rect("p1:v5", 344.0, 446.0, 22.0, 12.0),
    ]
    doc = PdfElectricalDocument(
        source_id="synthetic:tall-rcp-legend",
        page_count=1,
        texts=tuple(texts),
        vectors=tuple(vectors),
    )
    model = ElectricalPdfImporter().import_document(doc)
    pe = model.attributes["pdf_electrical"]
    lr = pe["lighting_recognition"]
    assert len(lr["legend_regions"]) == 1
    assert set(lr["legend_regions"][0]["tags"]) == {"T1", "T2"}
    assert lr["recognized_fixture_count"] == 1
    device_types = {d.device_type for d in model.electrical_devices}
    assert "luminaire" in device_types
    assert "exit_sign" in device_types


def test_default_symbol_rules_classify_generator_transfer_switch_and_motor_starter() -> None:
    """Common single-line and power legend labels classify to canonical equipment types."""
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _classify_semantic_text,
    )

    assert _classify_semantic_text("STANDBY GENERATOR", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "generator",
    )
    assert _classify_semantic_text("AUTOMATIC TRANSFER SWITCH", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "transfer_switch",
    )
    assert _classify_semantic_text("COMBINATION BREAKER/STARTER", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "motor_starter",
    )
    assert _classify_semantic_text("EQUIPMENT STARTER", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "motor_starter",
    )
    # A generator panelboard must remain panelboard, not generator.
    assert _classify_semantic_text("GENERATOR PANELBOARD", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "panelboard",
    )


def test_lighting_heading_kind_ignores_cross_reference_notes() -> None:
    """Cross-reference directives pointing to a schedule or legend are not headings."""
    from oabm.importers.pdf_electrical.importer import (
        PdfTextObservation,
        _lighting_heading_kind,
    )

    for text in (
        "REFER TO FIXTURE SCHEDULE",
        "SEE LIGHTING FIXTURE SCHEDULE ON SHEET E2",
        "PER LIGHTING LEGEND",
    ):
        obs = PdfTextObservation(
            element_id="p1:text:ref",
            page=1,
            text=text,
            x_pt=100.0,
            y_pt=100.0,
        )
        assert _lighting_heading_kind(obs) is None

    actual_heading = PdfTextObservation(
        element_id="p1:text:hdr",
        page=1,
        text="LUMINAIRE SCHEDULE",
        x_pt=100.0,
        y_pt=100.0,
    )
    assert _lighting_heading_kind(actual_heading) == "fixture_schedule"
def test_default_symbol_rules_classify_breaker_fuse_and_ground_electrode() -> None:
    """Canonical single-line breaker, fuse, and grounding electrode legend labels classify."""
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _classify_semantic_text,
    )

    assert _classify_semantic_text("CIRCUIT BREAKER", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "breaker",
    )
    assert _classify_semantic_text("FUSE", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "fuse",
    )
    assert _classify_semantic_text("GROUND ROD", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "ground_electrode",
    )
    assert _classify_semantic_text("EARTH GROUND", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)[0][:2] == (
        "equipment",
        "ground_electrode",
    )
    # Combination starter and fused disconnect remain on their specific rules.
    assert _classify_semantic_text(
        "COMBINATION BREAKER / STARTER", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05
    )[0][:2] == ("equipment", "motor_starter")
    assert _classify_semantic_text(
        "FUSED DISCONNECT SWITCH", DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05
    )[0][:2] == ("device", "disconnect")


def test_default_symbol_rules_classify_meter_and_bus_equipment() -> None:
    from oabm.importers.pdf_electrical.importer import DEFAULT_SYMBOL_RULES, _classify_semantic_text

    cases = (
        ("UTILITY METER", "meter"),
        ("KWH METER", "meter"),
        ("METER MAIN", "meter_main"),
        ("COMBINATION METER", "meter_main"),
        ("NEUTRAL BUS", "neutral_bus"),
        ("GROUND BUS", "ground_bus"),
        ("GROUNDING BAR", "ground_bus"),
    )
    for phrase, expected_type in cases:
        classification, _ = _classify_semantic_text(phrase, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05)
        assert classification is not None, phrase
        kind, canonical_type, _ = classification
        assert kind == "equipment", phrase
        assert canonical_type == expected_type, phrase


def test_default_symbol_rules_classify_common_breaker_variants() -> None:
    from oabm.importers.pdf_electrical.importer import DEFAULT_SYMBOL_RULES, _classify_semantic_text

    for phrase in ("FUSED BREAKER", "MAIN BREAKER", "FEEDER BREAKER", "MOLDED CASE BREAKER"):
        classification, _ = _classify_semantic_text(
            phrase, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05
        )
        assert classification is not None, phrase
        kind, canonical_type, _ = classification
        assert kind == "equipment", phrase
        assert canonical_type == "breaker", phrase
def test_panel_schedule_colon_headings_are_detected() -> None:
    from oabm.importers.pdf_electrical.importer import _panel_schedule_circuits

    texts = (
        PdfTextObservation("t1", 1, "Branch Panel: 1H1", 200.0, 700.0, 12.0),
        PdfTextObservation("t2", 1, "Distribution Panel: MDP-1", 200.0, 650.0, 12.0),
        PdfTextObservation("t3", 1, "Panel Schedule: LP", 200.0, 600.0, 12.0),
        PdfTextObservation("t4", 1, "SEE PANEL: 1H1 FOR DETAILS", 200.0, 550.0, 10.0),
    )
    schedules, consumed, confirmed = _panel_schedule_circuits(
        texts,
        (),
        recognized_panels={"1H1", "MDP-1", "LP"},
    )
    assert set(schedules) == {"1H1", "MDP-1", "LP"}
    assert consumed == {"t1", "t2", "t3"}
    assert confirmed == set()


def test_two_sided_odd_even_panel_schedule_confirms_circuits() -> None:
    from oabm.importers.pdf_electrical.importer import _panel_schedule_circuits

    texts = (
        PdfTextObservation("h1", 1, "Branch Panel: P1", 210.0, 900.0, 12.0),
        PdfTextObservation(
            "hdr",
            1,
            "CKT Circuit Description Load Trip Poles A B C Poles Trip Load Circuit Description CKT",
            175.0,
            760.0,
            8.0,
        ),
        PdfTextObservation("r1", 1, "1 Lighting 20 A 1 1200 VA 1 20 A Receptacles 2", 178.0, 745.0, 8.0),
        PdfTextObservation("r2", 1, "3 HVAC 50 A 3 4500 VA 1 20 A Spare 4", 178.0, 730.0, 8.0),
        PdfTextObservation("r3", 1, "5 6", 178.0, 715.0, 8.0),
        PdfTextObservation("ftr", 1, "Total Load: 5700 VA", 400.0, 700.0, 8.0),
    )
    schedules, consumed, confirmed = _panel_schedule_circuits(
        texts,
        (),
        recognized_panels={"P1"},
    )
    assert confirmed == {"P1"}
    assert schedules["P1"] == {1, 2, 3, 4, 5, 6}
    assert {"h1", "hdr", "r1", "r2", "r3"}.issubset(consumed)
def test_occupancy_sensor_typo_spelling_maps_to_occupancy_sensor() -> None:
    from oabm.importers.pdf_electrical.importer import DEFAULT_SYMBOL_RULES, _classify_semantic_text

    for phrase in ("CEILING MOUNTED OCCUPANCY SENOR", "VACANCY SENOR"):
        classification, _ = _classify_semantic_text(
            phrase, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05
        )
        assert classification is not None, phrase
        kind, canonical_type, _ = classification
        assert kind == "device", phrase
        assert canonical_type == "occupancy_sensor", phrase


def test_sheet_index_binds_listed_plan_sheet_and_fails_closed_on_conflict() -> None:
    from oabm.importers.pdf_electrical.importer import _resolve_explicit_legend_references

    texts = (
        PdfTextObservation("p1:t0", 1, "E001", 2000.0, 60.0, 12.0),
        PdfTextObservation("p1:t1", 1, "SHEET INDEX", 1200.0, 800.0, 10.0),
        PdfTextObservation("p1:t2", 1, "E102 POWER PLAN", 1200.0, 760.0, 9.0),
        PdfTextObservation("p2:t0", 2, "E102", 2000.0, 60.0, 12.0),
    )
    refs, unresolved = _resolve_explicit_legend_references(
        texts=texts,
        aliases_by_page={1: ("E001",)},
        active_legend_pages={1},
    )
    assert not unresolved
    assert len(refs) == 1
    assert refs[0].page == 2
    assert refs[0].legend_page == 1
    assert refs[0].target_alias == "E102"

    # Fail closed if two legend sheets both claim E102 in their sheet indexes
    conflict_texts = texts + (
        PdfTextObservation("p3:t0", 3, "E002", 2000.0, 60.0, 12.0),
        PdfTextObservation("p3:t1", 3, "DRAWING LIST", 1200.0, 800.0, 10.0),
        PdfTextObservation("p3:t2", 3, "E102 POWER PLAN", 1200.0, 760.0, 9.0),
    )
    conflict_refs, _ = _resolve_explicit_legend_references(
        texts=conflict_texts,
        aliases_by_page={1: ("E001",), 3: ("E002",)},
        active_legend_pages={1, 3},
    )
    assert conflict_refs == ()


def test_paths_touch_rejects_distant_vectors_via_bbox_prefilter() -> None:
    from oabm.importers.pdf_electrical.importer import _paths_touch

    v1 = PdfVectorPathObservation(
        element_id="p1:v1",
        page=1,
        points_pt=((0.0, 0.0), (10.0, 0.0)),
        closed=False,
    )
    v2 = PdfVectorPathObservation(
        element_id="p1:v2",
        page=1,
        points_pt=((100.0, 100.0), (110.0, 100.0)),
        closed=False,
    )
    v3 = PdfVectorPathObservation(
        element_id="p1:v3",
        page=1,
        points_pt=((10.5, 0.0), (20.0, 0.0)),
        closed=False,
    )
    assert not _paths_touch(v1, v2, tolerance_pt=1.0)
    assert _paths_touch(v1, v3, tolerance_pt=1.0)


def test_cross_sheet_text_symbol_and_abbreviations_recognition() -> None:
    from oabm.importers.pdf_electrical import import_document

    doc = PdfElectricalDocument(
        source_id="synthetic_text_symbols.pdf",
        page_count=2,
        texts=(
            # Page 1: Legend & Abbreviations sheet
            PdfTextObservation("p1:t0", 1, "E001", 900.0, 40.0, 12.0),
            PdfTextObservation("p1:t1", 1, "ELECTRICAL SYMBOL LEGEND", 100.0, 700.0, 10.0),
            PdfTextObservation("p1:t2", 1, "S", 110.0, 660.0, 9.0),
            PdfTextObservation("p1:t3", 1, "SINGLE POLE TOGGLE SWITCH", 160.0, 660.0, 9.0),
            PdfTextObservation("p1:t4", 1, "DUPLEX RECEPTACLE", 160.0, 630.0, 9.0),
            PdfTextObservation("p1:t5", 1, "ABBREVIATIONS:", 100.0, 520.0, 10.0),
            PdfTextObservation("p1:t6", 1, "OCC", 420.0, 460.0, 9.0),
            PdfTextObservation("p1:t7", 1, "OCCUPANCY SENSOR", 480.0, 460.0, 9.0),
            PdfTextObservation("p1:t8", 1, "GFCI", 420.0, 440.0, 9.0),
            PdfTextObservation("p1:t9", 1, "GFCI PROTECTED RECEPTACLE", 480.0, 440.0, 9.0),
            PdfTextObservation("p1:t10", 1, "SHEET INDEX", 650.0, 700.0, 10.0),
            PdfTextObservation("p1:t11", 1, "E201 FLOOR PLAN", 650.0, 670.0, 9.0),
            # Page 2: Plan sheet
            PdfTextObservation("p2:t0", 2, "E201", 900.0, 40.0, 12.0),
            PdfTextObservation("p2:t1", 2, "S", 200.0, 300.0, 9.0),
            PdfTextObservation("p2:t2", 2, "S", 300.0, 300.0, 9.0),
            PdfTextObservation("p2:t3", 2, "3", 306.0, 300.0, 7.0),
            PdfTextObservation("p2:t4", 2, "OCC", 400.0, 350.0, 9.0),
            PdfTextObservation("p2:t5", 2, "GFCI", 450.0, 350.0, 9.0),
        ),
        vectors=(
            # Legend vector symbol for DUPLEX RECEPTACLE so legend region is built
            PdfVectorPathObservation(
                element_id="p1:v0",
                page=1,
                points_pt=((105.0, 625.0), (115.0, 625.0), (115.0, 635.0), (105.0, 635.0), (105.0, 625.0)),
                closed=True,
            ),
        ),
    )
    model = import_document(doc)
    switches = [d for d in model.electrical_devices if d.device_type == "switch"]
    occ = [d for d in model.electrical_devices if d.device_type == "occupancy_sensor"]
    assert len(switches) == 2
    assert len(occ) == 1
    # Ensure no legend-page false detections on page 1
    assert all(max(p.page for p in d.provenance if p.page is not None) == 2 for d in switches + occ)
    # GFCI modifier must not create a standalone receptacle
    assert [d for d in model.electrical_devices if d.device_type == "receptacle_duplex"] == []


def test_principal_axis_aspect_ratio_guard_rejects_elongated_strip_vs_square() -> None:
    import math
    from oabm.importers.pdf_electrical.importer import _cluster_match_score, _cluster_small_vector_glyphs

    sq = PdfVectorPathObservation(
        element_id="p1:sq",
        page=1,
        points_pt=((0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0), (0.0, 0.0)),
        closed=True,
    )
    # 45-degree rotated 24x4 elongated strip (same axis-aligned bbox ~20x20, very different principal aspect ratio)
    c, s = math.cos(math.radians(45.0)), math.sin(math.radians(45.0))
    rect_pts = [(-12.0, -2.0), (12.0, -2.0), (12.0, 2.0), (-12.0, 2.0), (-12.0, -2.0)]
    rot_pts = tuple((x * c - y * s + 100.0, x * s + y * c + 100.0) for x, y in rect_pts)
    strip = PdfVectorPathObservation(
        element_id="p1:strip",
        page=1,
        points_pt=rot_pts,
        closed=True,
    )
    clusters = _cluster_small_vector_glyphs([sq, strip])
    assert len(clusters) == 2
    assert _cluster_match_score(clusters[0], clusters[1]) == 0.0


def test_lighting_plan_rotated_troffer_pattern_recognition_and_gate() -> None:
    import math
    from oabm.importers.pdf_electrical import import_document

    def _make_troffer_vectors(page: int, centers: list[tuple[float, float]]) -> tuple[PdfVectorPathObservation, ...]:
        rad = math.radians(135.0)
        ca, sa = math.cos(rad), math.sin(rad)
        nx, ny = -sa, ca
        vecs: list[PdfVectorPathObservation] = []
        idx = 0
        for cx, cy in centers:
            for offset in (-13.5, -12.5, -11.5, -2.0, 2.0, 11.5, 12.5, 13.5):
                x0 = cx - 27.0 * ca + offset * nx
                y0 = cy - 27.0 * sa + offset * ny
                x1 = cx + 27.0 * ca + offset * nx
                y1 = cy + 27.0 * sa + offset * ny
                vecs.append(
                    PdfVectorPathObservation(
                        element_id=f"p{page}:v{idx}",
                        page=page,
                        points_pt=((x0, y0), (x1, y1)),
                        closed=False,
                        metadata={"stroke_gray": 0.0, "paint_operator": "S"},
                    )
                )
                idx += 1
        return tuple(vecs)

    centers = [(200.0 + i * 100.0, 300.0) for i in range(5)]
    lighting_doc = PdfElectricalDocument(
        source_id="synthetic_lighting_troffers.pdf",
        page_count=1,
        texts=(
            PdfTextObservation("p1:t0", 1, "LIGHTING CEILING PLAN", 400.0, 50.0, 12.0),
            PdfTextObservation("p1:t1", 1, "PROVIDE 2X4 TROFFER FIXTURE PER PLAN", 750.0, 600.0, 8.0),
        ),
        vectors=_make_troffer_vectors(1, centers),
    )
    lighting_model = import_document(lighting_doc)
    luminaires = [d for d in lighting_model.electrical_devices if d.device_type == "luminaire"]
    assert len(luminaires) == 5

    # Same geometry on a non-lighting power plan without troffer notes must not trigger
    power_doc = PdfElectricalDocument(
        source_id="synthetic_power_no_troffers.pdf",
        page_count=1,
        texts=(
            PdfTextObservation("p1:t0", 1, "POWER PLAN", 400.0, 50.0, 12.0),
        ),
        vectors=_make_troffer_vectors(1, centers),
    )
    power_model = import_document(power_doc)
    assert [d for d in power_model.electrical_devices if d.device_type == "luminaire"] == []


def test_lighting_plan_rotated_troffer_pattern_survives_angle_bucket_boundary_jitter() -> None:
    import math
    from oabm.importers.pdf_electrical import import_document

    def _make_jittered_troffers(
        centers: list[tuple[float, float]], base_deg: float
    ) -> tuple[PdfVectorPathObservation, ...]:
        vecs: list[PdfVectorPathObservation] = []
        idx = 0
        for cx, cy in centers:
            for k, offset in enumerate((-13.5, -12.5, -11.5, -2.0, 2.0, 11.5, 12.5, 13.5)):
                # Alternate +/-0.15 deg across the 135.0 deg (67.5) and 0/180 deg boundaries
                deg = base_deg + (-0.15 if k % 2 == 0 else 0.15)
                rad = math.radians(deg)
                ca, sa = math.cos(rad), math.sin(rad)
                nx, ny = -sa, ca
                x0 = cx - 27.0 * ca + offset * nx
                y0 = cy - 27.0 * sa + offset * ny
                x1 = cx + 27.0 * ca + offset * nx
                y1 = cy + 27.0 * sa + offset * ny
                vecs.append(
                    PdfVectorPathObservation(
                        element_id=f"p1:vj{idx}",
                        page=1,
                        points_pt=((x0, y0), (x1, y1)),
                        closed=False,
                        metadata={"stroke_gray": 0.0, "paint_operator": "S"},
                    )
                )
                idx += 1
        return tuple(vecs)

    centers = [(200.0 + i * 100.0, 300.0) for i in range(5)]
    for base_deg in (135.0, 0.0):
        doc = PdfElectricalDocument(
            source_id=f"synthetic_jitter_{int(base_deg)}.pdf",
            page_count=1,
            texts=(
                PdfTextObservation("p1:t0", 1, "LIGHTING CEILING PLAN", 400.0, 50.0, 12.0),
                PdfTextObservation("p1:t1", 1, "PROVIDE 2X4 TROFFER FIXTURE PER PLAN", 750.0, 600.0, 8.0),
            ),
            vectors=_make_jittered_troffers(centers, base_deg),
        )
        model = import_document(doc)
        luminaires = [d for d in model.electrical_devices if d.device_type == "luminaire"]
        assert len(luminaires) == 5, f"expected 5 luminaires at base_deg={base_deg}, got {len(luminaires)}"


def test_sheet_index_skips_non_plan_sheets_and_keeps_combined_plan_sheets() -> None:
    from oabm.importers.pdf_electrical.importer import _resolve_explicit_legend_references

    texts = (
        PdfTextObservation("p1:t0", 1, "E001", 2000.0, 60.0, 12.0),
        PdfTextObservation("p1:t1", 1, "SHEET INDEX", 1200.0, 800.0, 10.0),
        PdfTextObservation("p1:t2", 1, "E002 ELECTRICAL SINGLE LINE DIAGRAM", 1200.0, 770.0, 9.0),
        PdfTextObservation("p1:t3", 1, "E003 PANEL SCHEDULE - SHEET", 1200.0, 745.0, 9.0),
        PdfTextObservation("p1:t4", 1, "E004 ELECTRICAL DETAILS", 1200.0, 720.0, 9.0),
        PdfTextObservation("p1:t5", 1, "E005 GENERAL NOTES", 1200.0, 695.0, 9.0),
        PdfTextObservation("p1:t6", 1, "E101 LIGHTING PLAN", 1200.0, 670.0, 9.0),
        PdfTextObservation("p1:t7", 1, "E102 POWER PLAN & DETAILS", 1200.0, 645.0, 9.0),
        PdfTextObservation("p2:t0", 2, "E002", 2000.0, 60.0, 12.0),
        PdfTextObservation("p3:t0", 3, "E003", 2000.0, 60.0, 12.0),
        PdfTextObservation("p4:t0", 4, "E004", 2000.0, 60.0, 12.0),
        PdfTextObservation("p5:t0", 5, "E005", 2000.0, 60.0, 12.0),
        PdfTextObservation("p6:t0", 6, "E101", 2000.0, 60.0, 12.0),
        PdfTextObservation("p7:t0", 7, "E102", 2000.0, 60.0, 12.0),
    )
    refs, unresolved = _resolve_explicit_legend_references(
        texts=texts,
        aliases_by_page={1: ("E001",)},
        active_legend_pages={1},
    )
    assert not unresolved
    bound_pages = {(ref.page, ref.target_alias) for ref in refs}
    assert bound_pages == {(6, "E101"), (7, "E102")}


def test_single_line_diagram_does_not_inherit_plan_view_legend_devices() -> None:
    def _square(eid: str, page: int, cx: float, cy: float, half: float = 5.0) -> PdfVectorPathObservation:
        return PdfVectorPathObservation(
            element_id=eid,
            page=page,
            points_pt=(
                (cx - half, cy - half),
                (cx + half, cy - half),
                (cx + half, cy + half),
                (cx - half, cy + half),
                (cx - half, cy - half),
            ),
            closed=True,
        )

    doc = PdfElectricalDocument(
        source_id="synthetic:single-line-legend-isolation",
        page_count=2,
        texts=(
            PdfTextObservation("p1:t0", 1, "E001", 900.0, 40.0, 12.0),
            PdfTextObservation("p1:h1", 1, "ELECTRICAL LEGEND:", 80.0, 500.0, 11.0),
            PdfTextObservation("p1:r1", 1, "DUPLEX RECEPTACLE", 140.0, 460.0, 9.0),
            PdfTextObservation("p1:r2", 1, "JUNCTION BOX", 140.0, 420.0, 9.0),
            PdfTextObservation("p2:t0", 2, "E002", 900.0, 40.0, 12.0),
            PdfTextObservation("p2:t1", 2, "ELECTRICAL SINGLE LINE DIAGRAM", 400.0, 740.0, 12.0),
            PdfTextObservation("p2:t2", 2, "SEE LEGEND ON E001", 100.0, 700.0, 9.0),
        ),
        vectors=(
            _square("p1:v1", 1, 100.0, 460.0, half=5.0),
            _square("p1:v2", 1, 100.0, 420.0, half=8.0),
            # Same square glyph appearing inside the single-line diagram
            _square("p2:v1", 2, 300.0, 400.0, half=5.0),
        ),
    )
    model = ElectricalPdfImporter().import_document(doc)
    assert [d for d in model.electrical_devices if d.device_type == "receptacle_duplex"] == []


def test_reflected_ceiling_plan_text_symbol_luminaire_legend_rows() -> None:
    texts = (
        PdfTextObservation(
            element_id="p1:text:hdr",
            page=1,
            text="RCP SYMBOL LEGEND",
            x_pt=820.0,
            y_pt=620.0,
        ),
        PdfTextObservation(
            element_id="p1:text:leg_exit_desc",
            page=1,
            text="EXIT SIGN",
            x_pt=860.0,
            y_pt=585.0,
        ),
        PdfTextObservation(
            element_id="p1:text:leg_lf1_tok",
            page=1,
            text="LF1",
            x_pt=820.0,
            y_pt=560.0,
        ),
        PdfTextObservation(
            element_id="p1:text:leg_lf1_desc",
            page=1,
            text="RECESSED LUMINAIRE TYPE ONE",
            x_pt=860.0,
            y_pt=560.0,
        ),
        PdfTextObservation(
            element_id="p1:text:leg_lf2_tok",
            page=1,
            text="LF2",
            x_pt=820.0,
            y_pt=540.0,
        ),
        PdfTextObservation(
            element_id="p1:text:leg_lf2_desc",
            page=1,
            text="SURFACE LUMINAIRE TYPE TWO",
            x_pt=860.0,
            y_pt=540.0,
        ),
        # Plan instances, including one next to a ceiling-height label
        PdfTextObservation(
            element_id="p1:text:plan_lf1_1",
            page=1,
            text="LF1",
            x_pt=200.0,
            y_pt=400.0,
        ),
        PdfTextObservation(
            element_id="p1:text:ceil_ht",
            page=1,
            text="9\x27 - 0\"",
            x_pt=260.0,
            y_pt=400.0,
        ),
        PdfTextObservation(
            element_id="p1:text:plan_lf2_1",
            page=1,
            text="LF2",
            x_pt=320.0,
            y_pt=340.0,
        ),
    )
    vectors = (
        PdfVectorPathObservation(
            element_id="p1:vec:leg_exit_box",
            page=1,
            points_pt=((815.0, 580.0), (830.0, 580.0), (830.0, 590.0), (815.0, 590.0)),
            closed=True,
        ),
    )
    doc = PdfElectricalDocument(
        source_id="synthetic:rcp-text-luminaire-legend",
        page_count=1,
        texts=texts,
        vectors=vectors,
    )
    model = ElectricalPdfImporter().import_document(doc)
    luminaires = [d for d in model.electrical_devices if d.device_type == "luminaire"]
    assert len(luminaires) == 2


def test_segmented_homerun_arrowhead_with_filled_bbox_resolves_circuit(
    tmp_path: Path,
) -> None:
    """Three-stroke wedge arrowheads with a filled box resolve circuit homeruns."""
    model = _circuit_probe_model(
        tmp_path / "wedge-hr-box.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (RECEPT1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 288 450 l S\n"
        b"288 447.5 m 300 450 l S\n"
        b"288 452.5 m 300 450 l S\n"
        b"288 447.5 m 288 452.5 l S\n"
        b"0 g 288 447.5 12 5 re f\n"
        b"BT /F1 8 Tf 1 0 0 1 255 460 Tm (LP1-12) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP1 SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (12 RECEPTACLE LOAD) Tj ET\n",
        "fixture:wedge-hr-box",
    )

    assert [entity.name for entity in model.electrical_equipment] == ["LP1"]
    assert [device.name for device in model.electrical_devices] == ["RECEPT1"]
    assert [circuit.circuit_number for circuit in model.circuits] == ["12"]
    assert model.circuits[0].attributes["pdf_electrical"]["evidence_methods"] == [
        "pdf-homerun-annotation"
    ]


def test_detect_segmented_homerun_arrowheads_filters_equilateral_triangles() -> None:
    """Narrow wedges match while symmetric equilateral triangles do not."""
    from oabm.importers.pdf_electrical.importer import (
        _detect_segmented_homerun_arrowheads,
    )

    vectors = (
        PdfVectorPathObservation(
            element_id="p1:v:a1",
            page=1,
            points_pt=((100.0, 100.0), (112.0, 97.5)),
            closed=False,
        ),
        PdfVectorPathObservation(
            element_id="p1:v:a2",
            page=1,
            points_pt=((100.0, 100.0), (112.0, 102.5)),
            closed=False,
        ),
        PdfVectorPathObservation(
            element_id="p1:v:a3",
            page=1,
            points_pt=((112.0, 97.5), (112.0, 102.5)),
            closed=False,
        ),
        PdfVectorPathObservation(
            element_id="p1:v:e1",
            page=1,
            points_pt=((200.0, 200.0), (210.0, 200.0)),
            closed=False,
        ),
        PdfVectorPathObservation(
            element_id="p1:v:e2",
            page=1,
            points_pt=((210.0, 200.0), (205.0, 208.66)),
            closed=False,
        ),
        PdfVectorPathObservation(
            element_id="p1:v:e3",
            page=1,
            points_pt=((205.0, 208.66), (200.0, 200.0)),
            closed=False,
        ),
    )

    synthetic, consumed = _detect_segmented_homerun_arrowheads(
        vectors,
        excluded_ids=set(),
    )
    assert len(synthetic) == 1
    assert consumed == {"p1:v:a1", "p1:v:a2", "p1:v:a3"}


def test_conductor_tick_marks_do_not_break_homerun_isolation(
    tmp_path: Path,
) -> None:
    """Floating parallel conductor tick marks crossing a homerun wire do not create a false cycle."""
    model = _circuit_probe_model(
        tmp_path / "conductor-ticks-hr.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (RECEPT1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"1.0 w 180 450 m 288 450 l S\n"
        b"0.25 w 230 446 m 236 454 l S\n"
        b"0.25 w 233 446 m 239 454 l S\n"
        b"0.25 w 236 446 m 242 454 l S\n"
        b"1.0 w 288 447.5 m 300 450 l S\n"
        b"288 452.5 m 300 450 l S\n"
        b"288 447.5 m 288 452.5 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 255 460 Tm (LP1-14) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP1 SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (14 RECEPTACLE LOAD) Tj ET\n",
        "fixture:conductor-ticks-hr",
    )

    assert [circuit.circuit_number for circuit in model.circuits] == ["14"]
    pe = model.attributes["pdf_electrical"]
    assert not [
        item for item in pe["unresolved_circuits"] if item["reason"] == "branch_run_not_isolated"
    ]


def test_white_wipeout_mask_does_not_break_homerun_isolation(
    tmp_path: Path,
) -> None:
    """Unstroked solid-white wipeout masks overlapping a wire do not trigger branch_run_not_isolated."""
    model = _circuit_probe_model(
        tmp_path / "wipeout-mask-hr.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (RECEPT1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 288 450 l S\n"
        b"1 g 225 444 20 12 re f\n"
        b"0 g 288 447.5 m 300 450 l S\n"
        b"288 452.5 m 300 450 l S\n"
        b"288 447.5 m 288 452.5 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 255 460 Tm (LP1-16) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP1 SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (16 RECEPTACLE LOAD) Tj ET\n",
        "fixture:wipeout-mask-hr",
    )

    assert [circuit.circuit_number for circuit in model.circuits] == ["16"]
    pe = model.attributes["pdf_electrical"]
    assert not [
        item for item in pe["unresolved_circuits"] if item["reason"] == "branch_run_not_isolated"
    ]


def test_parallel_homerun_bundle_disambiguates_one_to_one_by_arrowhead(
    tmp_path: Path,
) -> None:
    """Closely spaced parallel homeruns with distinct labels resolve 1-to-1."""
    model = _circuit_probe_model(
        tmp_path / "parallel-homerun-bundle.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (RECEPT1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 288 450 l S\n"
        b"288 447.5 m 300 450 l S\n"
        b"288 452.5 m 300 450 l S\n"
        b"288 447.5 m 288 452.5 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 295 456 Tm (LP1-1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 422 Tm (RECEPT2) Tj ET\n"
        b"175 405 10 10 re S\n"
        b"180 410 m 288 410 l S\n"
        b"288 407.5 m 300 410 l S\n"
        b"288 412.5 m 300 410 l S\n"
        b"288 407.5 m 288 412.5 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 295 416 Tm (LP1-3) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP1 SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 495 Tm (3 RECEPTACLE LOAD) Tj ET\n",
        "fixture:parallel-homerun-bundle",
    )

    assert sorted(circuit.circuit_number for circuit in model.circuits) == ["1", "3"]


def test_parallel_homerun_symmetric_tie_fails_closed(
    tmp_path: Path,
) -> None:
    """Two parallel homeruns with equidistant midpoint labels stay unresolved."""
    model = _circuit_probe_model(
        tmp_path / "parallel-homerun-tie.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (RECEPT1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 450 m 288 450 l S\n"
        b"288 447.5 m 300 450 l S\n"
        b"288 452.5 m 300 450 l S\n"
        b"288 447.5 m 288 452.5 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 170 422 Tm (RECEPT2) Tj ET\n"
        b"175 405 10 10 re S\n"
        b"180 410 m 288 410 l S\n"
        b"288 407.5 m 300 410 l S\n"
        b"288 412.5 m 300 410 l S\n"
        b"288 407.5 m 288 412.5 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 295 430 Tm (LP1-1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 305 430 Tm (LP1-3) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP1 SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 495 Tm (3 RECEPTACLE LOAD) Tj ET\n",
        "fixture:parallel-homerun-tie",
    )

    assert model.circuits == ()


def test_quoted_panel_labels_with_suffix_and_colon_rating_header() -> None:
    from oabm.importers.pdf_electrical.importer import _text_entity_hits

    assert _text_entity_hits("(N) PANEL 'SB' (AT NORTH WALL)") == [
        ("equipment", "panelboard", "SB", 0.97),
    ]
    assert _text_entity_hits("Panel SB: 100A, 480Y/277V, 3-Phase, 4-Wire, NEMA 3R") == [
        ("equipment", "panelboard", "SB", 0.97),
    ]
    # Colon prose without leading electrical ratings must stay rejected.
    assert _text_entity_hits("Panel SB: see electrical general notes") == []


def test_columnar_single_sided_panel_schedule_confirms_multipole_and_ranges() -> None:
    from oabm.importers.pdf_electrical.importer import _panel_schedule_circuits

    texts = (
        PdfTextObservation("h1", 1, "NEW PANEL 'SB' SCHEDULE & LOAD CALC", 44.0, 740.0, 12.0),
        PdfTextObservation("c0", 1, "CKT", 49.0, 672.0, 8.0),
        PdfTextObservation("c1", 1, "LOAD DESCRIPTION", 95.0, 672.0, 8.0),
        PdfTextObservation("c2", 1, "POLES", 345.0, 672.0, 8.0),
        PdfTextObservation("c3", 1, "BKR", 393.0, 672.0, 8.0),
        PdfTextObservation("c4", 1, "PH A (kVA)", 618.0, 672.0, 8.0),
        PdfTextObservation("r1_ckt", 1, "1,3,5", 49.0, 649.0, 8.0),
        PdfTextObservation("r1_desc", 1, "Fan Unit F-1 (5 HP, 480V 3PH)", 95.0, 649.0, 8.0),
        PdfTextObservation("r1_p", 1, "3P", 345.0, 649.0, 8.0),
        PdfTextObservation("r1_b", 1, "20A", 393.0, 649.0, 8.0),
        PdfTextObservation("r1_va", 1, "2.10", 618.0, 649.0, 8.0),
        PdfTextObservation("r2_ckt", 1, "2,4,6", 49.0, 625.0, 8.0),
        PdfTextObservation("r2_desc", 1, "Fan Unit F-2 (5 HP, 480V 3PH)", 95.0, 625.0, 8.0),
        PdfTextObservation("r2_p", 1, "3P", 345.0, 625.0, 8.0),
        PdfTextObservation("r2_b", 1, "20A", 393.0, 625.0, 8.0),
        PdfTextObservation("r2_va", 1, "2.10", 618.0, 625.0, 8.0),
        PdfTextObservation("r3_ckt", 1, "7", 49.0, 601.0, 8.0),
        PdfTextObservation("r3_desc", 1, "Area LED Lighting (277V)", 95.0, 601.0, 8.0),
        PdfTextObservation("r3_p", 1, "1P", 345.0, 601.0, 8.0),
        PdfTextObservation("r3_b", 1, "20A", 393.0, 601.0, 8.0),
        PdfTextObservation("r3_va", 1, "2.40", 618.0, 601.0, 8.0),
        PdfTextObservation("r4_ckt", 1, "8-12", 49.0, 577.0, 8.0),
        PdfTextObservation("r4_desc", 1, "SPARE / SPACE", 95.0, 577.0, 8.0),
        PdfTextObservation("r4_p", 1, "\u2014", 345.0, 577.0, 8.0),
        PdfTextObservation("r5_tot", 1, "TOTAL", 49.0, 554.0, 8.0),
        PdfTextObservation("r5_desc", 1, "CONNECTED LOAD", 95.0, 554.0, 8.0),
        # Unrelated worksheet rows below TOTAL must not be absorbed.
        PdfTextObservation("w1_step", 1, "15", 49.0, 480.0, 8.0),
        PdfTextObservation("w1_desc", 1, "Demand Calculation Step", 95.0, 480.0, 8.0),
        PdfTextObservation("w1_val", 1, "10.0 kVA", 345.0, 480.0, 8.0),
    )
    schedules, consumed, confirmed = _panel_schedule_circuits(
        texts,
        (),
        recognized_panels={"SB"},
    )
    assert confirmed == {"SB"}
    assert schedules["SB"] == set(range(1, 13))
    assert "w1_step" not in consumed


def test_columnar_single_sided_schedule_without_electrical_columns_fails_closed() -> None:
    from oabm.importers.pdf_electrical.importer import _panel_schedule_circuits

    texts = (
        PdfTextObservation("h1", 1, "PANEL SB SCHEDULE", 44.0, 740.0, 12.0),
        PdfTextObservation("c0", 1, "CKT", 49.0, 672.0, 8.0),
        PdfTextObservation("c1", 1, "DESCRIPTION", 95.0, 672.0, 8.0),
        PdfTextObservation("r1_ckt", 1, "1", 49.0, 649.0, 8.0),
        PdfTextObservation("r1_desc", 1, "General note item one", 95.0, 649.0, 8.0),
        PdfTextObservation("r2_ckt", 1, "2", 49.0, 625.0, 8.0),
        PdfTextObservation("r2_desc", 1, "General note item two", 95.0, 625.0, 8.0),
    )
    schedules, _consumed, confirmed = _panel_schedule_circuits(
        texts,
        (),
        recognized_panels={"SB"},
    )
    assert confirmed == set()
    assert schedules["SB"] == set()



def test_angle_bracket_status_and_extended_equipment_labels() -> None:
    doc = PdfElectricalDocument(
        source_id="synthetic_yard_single_line.pdf",
        page_count=1,
        texts=(
            PdfTextObservation("t1", 1, "<N>PANEL 'PA'", 100.0, 700.0, 10.0),
            PdfTextObservation("t2", 1, "EMERGENCY LIGHTING PANEL 'EP-1'", 100.0, 640.0, 10.0),
            PdfTextObservation("t3", 1, "DISTRIBUTION BOARD 'DB-1'", 100.0, 580.0, 10.0),
            PdfTextObservation("t4", 1, "<E>HIGH VOLTAGE SWITCH 'HVS-1'", 100.0, 520.0, 10.0),
            PdfTextObservation("t5", 1, "'ATS-2'", 100.0, 460.0, 10.0),
            PdfTextObservation("t6", 1, "AUTOMATIC TRANSFER SWITCH 'ATS-3'", 100.0, 400.0, 10.0),
            PdfTextObservation("t7", 1, "STANDBY GENERATOR 'G-2'", 100.0, 340.0, 10.0),
        ),
        vectors=(),
    )
    result = ElectricalPdfImporter().import_document(doc)
    by_name = {eq.name: eq for eq in result.electrical_equipment}
    assert by_name["PA"].equipment_type == "panelboard"
    assert by_name["PA"].attributes["pdf_electrical"].get("status") == "N"
    assert by_name["EP-1"].equipment_type == "panelboard"
    assert by_name["DB-1"].equipment_type == "switchboard"
    assert by_name["HVS-1"].equipment_type == "disconnect"
    assert by_name["HVS-1"].attributes["pdf_electrical"].get("status") == "E"
    assert by_name["ATS-2"].equipment_type == "transfer_switch"
    assert by_name["ATS-3"].equipment_type == "transfer_switch"
    assert by_name["G-2"].equipment_type == "generator"


def test_stacked_two_line_equipment_header_and_quoted_tag() -> None:
    doc = PdfElectricalDocument(
        source_id="synthetic_stacked_equipment.pdf",
        page_count=1,
        texts=(
            PdfTextObservation("g_hdr", 1, "<E>GENERATOR", 200.0, 500.0, 10.0),
            PdfTextObservation("g_tag", 1, "'G-1'", 215.0, 487.0, 10.0),
            PdfTextObservation("p_hdr", 1, "PNL", 400.0, 500.0, 10.0),
            PdfTextObservation("p_tag", 1, "'LP-3'", 402.0, 487.0, 10.0),
        ),
        vectors=(),
    )
    result = ElectricalPdfImporter().import_document(doc)
    by_name = {eq.name: eq for eq in result.electrical_equipment}
    assert by_name["G-1"].equipment_type == "generator"
    assert by_name["G-1"].attributes["pdf_electrical"].get("status") == "E"
    assert by_name["LP-3"].equipment_type == "panelboard"


def test_stacked_equipment_header_fails_closed_when_ambiguous_or_prose() -> None:
    doc = PdfElectricalDocument(
        source_id="synthetic_ambiguous_stack.pdf",
        page_count=1,
        texts=(
            PdfTextObservation("amb_hdr", 1, "GENERATOR", 200.0, 500.0, 10.0),
            PdfTextObservation("amb_t1", 1, "'G-1'", 190.0, 487.0, 10.0),
            PdfTextObservation("amb_t2", 1, "'G-2'", 220.0, 487.0, 10.0),
            PdfTextObservation("prose", 1, "DISTRIBUTION BOARD SHALL BE NEMA 3R", 100.0, 300.0, 10.0),
        ),
        vectors=(),
    )
    result = ElectricalPdfImporter().import_document(doc)
    assert result.electrical_equipment == ()



def test_vacancy_and_occupancy_sensor_toggle_or_dimmer_classifies_as_sensor() -> None:
    rules = pdf_electrical_importer.DEFAULT_SYMBOL_RULES

    for label in ("WALL VACANCY SENSOR WITH TOGGLE", "CEILING OCCUPANCY SENSOR DIMMER"):
        classification, _ranked = pdf_electrical_importer._classify_semantic_text(
            label, rules, ambiguity_margin=0.08
        )
        assert classification is not None, label
        assert classification[0] == "device"
        assert classification[1] == "occupancy_sensor"

    # Plain occupancy toggle without the word SENSOR still classifies as switch.
    plain, _ranked = pdf_electrical_importer._classify_semantic_text(
        "OCCUPANCY TOGGLE", rules, ambiguity_margin=0.08
    )
    assert plain is not None and plain[1] == "switch"


def test_concatenated_parallel_homerun_tag_splits_and_resolves_one_to_one(
    tmp_path: Path,
) -> None:
    """Two parallel homeruns sharing one concatenated text span resolve 1-to-1."""
    model = _circuit_probe_model(
        tmp_path / "concatenated-parallel-homerun.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP1) Tj ET\n"
        # Left branch run pointing up-right to arrowhead at x=245, y=450
        b"BT /F1 8 Tf 1 0 0 1 170 402 Tm (RECEPT1) Tj ET\n"
        b"175 385 10 10 re S\n"
        b"180 390 m 245 390 l 245 438 l S\n"
        b"242.5 438 m 245 450 l S\n"
        b"247.5 438 m 245 450 l S\n"
        b"242.5 438 m 247.5 438 l S\n"
        # Right branch run pointing up-right to arrowhead at x=305, y=450
        b"BT /F1 8 Tf 1 0 0 1 360 402 Tm (RECEPT2) Tj ET\n"
        b"365 385 10 10 re S\n"
        b"370 390 m 305 390 l 305 438 l S\n"
        b"302.5 438 m 305 450 l S\n"
        b"307.5 438 m 305 450 l S\n"
        b"302.5 438 m 307.5 438 l S\n"
        # Single merged text observation spanning both arrowheads
        b"BT /F1 10 Tf 1 0 0 1 275 456 Tm (LP1- 2LP1- 3) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP1 SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (2 RECEPTACLE LOAD) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 495 Tm (3 RECEPTACLE LOAD) Tj ET\n",
        "fixture:concatenated-parallel-homerun",
    )

    assert sorted(circuit.circuit_number for circuit in model.circuits) == ["2", "3"]


def test_concatenated_homerun_tag_cardinality_mismatch_fails_closed(
    tmp_path: Path,
) -> None:
    """A 2-tag concatenated span near 3 disconnected runs must stay unresolved."""
    model = _circuit_probe_model(
        tmp_path / "concatenated-homerun-mismatch.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 402 Tm (RECEPT1) Tj ET\n"
        b"175 385 10 10 re S\n"
        b"180 390 m 245 390 l 245 438 l S\n"
        b"242.5 438 m 245 450 l S\n"
        b"247.5 438 m 245 450 l S\n"
        b"242.5 438 m 247.5 438 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 265 342 Tm (RECEPT2) Tj ET\n"
        b"270 325 10 10 re S\n"
        b"275 330 m 275 438 l S\n"
        b"272.5 438 m 275 450 l S\n"
        b"277.5 438 m 275 450 l S\n"
        b"272.5 438 m 277.5 438 l S\n"
        b"BT /F1 8 Tf 1 0 0 1 360 402 Tm (RECEPT3) Tj ET\n"
        b"365 385 10 10 re S\n"
        b"370 390 m 305 390 l 305 438 l S\n"
        b"302.5 438 m 305 450 l S\n"
        b"307.5 438 m 305 450 l S\n"
        b"302.5 438 m 307.5 438 l S\n"
        b"BT /F1 10 Tf 1 0 0 1 275 456 Tm (LP1- 2LP1- 3) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP1 SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (2 RECEPTACLE LOAD) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 495 Tm (3 RECEPTACLE LOAD) Tj ET\n",
        "fixture:concatenated-homerun-mismatch",
    )

    assert model.circuits == ()


def test_collinear_overplotted_open_strokes_rejected_as_glyph_cluster() -> None:
    """Over-plotted 1-D straight line segments must not act as 2-D glyph clusters."""
    from oabm.importers.pdf_electrical.importer import (
        _VectorCluster,
        _is_glyph_cluster,
    )

    collinear_cluster = _VectorCluster(
        page=1,
        vectors=(
            PdfVectorPathObservation(
                element_id="p1:vector:0001",
                page=1,
                points_pt=((100.0, 200.0), (100.0, 208.0)),
                closed=False,
            ),
            PdfVectorPathObservation(
                element_id="p1:vector:0002",
                page=1,
                points_pt=((100.0, 208.0), (100.0, 200.0)),
                closed=False,
            ),
        ),
        bbox_pt=(100.0, 200.0, 100.0, 208.0),
        center_pt=(100.0, 204.0),
        shape_signature="sig-collinear",
        geometry_key="geom-collinear",
    )
    assert not _is_glyph_cluster(collinear_cluster)

    cross_cluster = _VectorCluster(
        page=1,
        vectors=(
            PdfVectorPathObservation(
                element_id="p1:vector:0003",
                page=1,
                points_pt=((100.0, 200.0), (100.0, 208.0)),
                closed=False,
            ),
            PdfVectorPathObservation(
                element_id="p1:vector:0004",
                page=1,
                points_pt=((96.0, 204.0), (104.0, 204.0)),
                closed=False,
            ),
        ),
        bbox_pt=(96.0, 200.0, 104.0, 208.0),
        center_pt=(100.0, 204.0),
        shape_signature="sig-cross",
        geometry_key="geom-cross",
    )
    assert _is_glyph_cluster(cross_cluster)


def test_ev_charging_station_legend_label_classifies_as_evse() -> None:
    """EV charging station and EVCS legend phrases classify as canonical evse."""
    from oabm.importers.pdf_electrical.importer import (
        DEFAULT_SYMBOL_RULES,
        _classify_semantic_text,
    )

    for label in ("EV CHARGING BAY", "EVCS"):
        hit, _candidates = _classify_semantic_text(
            label, DEFAULT_SYMBOL_RULES, ambiguity_margin=0.05
        )
        assert hit is not None, f"expected evse match for {label!r}"
        assert hit[0] == "device"
        assert hit[1] == "evse"


def test_hyphenated_panel_switchboard_and_meter_labels() -> None:
    """Hyphenated panel/switchboard/meter tags and standalone MAIN SWB extract cleanly."""
    from oabm.importers.pdf_electrical.importer import _text_entity_hits

    assert _text_entity_hits("PNL-A") == [("equipment", "panelboard", "A", 0.97)]
    assert _text_entity_hits("(E)PNL-D") == [("equipment", "panelboard", "D", 0.97)]
    assert _text_entity_hits("(R)PNL-B") == [("equipment", "panelboard", "B", 0.97)]
    assert _text_entity_hits("PANEL-LP1") == [("equipment", "panelboard", "LP1", 0.97)]
    # Pure numeric hyphenated suffix looks like a circuit callout and must not materialize a panel.
    assert _text_entity_hits("PNL-1") == []

    assert _text_entity_hits("MAIN SWB") == [("equipment", "switchboard", "MAIN SWB", 0.95)]
    assert _text_entity_hits("(E)MAIN SWB") == [("equipment", "switchboard", "MAIN SWB", 0.95)]
    assert _text_entity_hits("SWB-A") == [("equipment", "switchboard", "A", 0.95)]
    assert _text_entity_hits("(E)MTR-A") == [("equipment", "meter", "A", 0.95)]
    assert _text_entity_hits("METER M1") == [("equipment", "meter", "M1", 0.95)]


def test_stacked_unquoted_bare_panel_tag_under_equipment_header() -> None:
    """Stacked 2-line headers pair with tightly aligned unquoted bare tags below."""
    doc = PdfElectricalDocument(
        source_id="synthetic-stacked-bare-panel",
        page_count=1,
        texts=(
            PdfTextObservation(
                element_id="p1:text:0001",
                page=1,
                text="(R)PNL",
                x_pt=100.0,
                y_pt=200.0,
            ),
            PdfTextObservation(
                element_id="p1:text:0002",
                page=1,
                text="A",
                x_pt=100.0,
                y_pt=185.0,
            ),
            PdfTextObservation(
                element_id="p1:text:0003",
                page=1,
                text="(E)PNL",
                x_pt=160.0,
                y_pt=200.0,
            ),
            PdfTextObservation(
                element_id="p1:text:0004",
                page=1,
                text="C",
                x_pt=160.0,
                y_pt=185.0,
            ),
        ),
    )
    model = ElectricalPdfImporter().import_document(doc)
    panels = sorted(
        (eq.name, eq.equipment_type) for eq in model.electrical_equipment
    )
    assert ("A", "panelboard") in panels
    assert ("C", "panelboard") in panels


def test_distinct_equipment_types_sharing_tag_do_not_collide() -> None:
    document = PdfElectricalDocument(
        source_id="pdf:shared-tag-equipment",
        page_count=1,
        texts=(
            PdfTextObservation("t1", 1, "PNL-A", 120.0, 200.0),
            PdfTextObservation("t2", 1, "PNL-B", 120.0, 240.0),
            PdfTextObservation("t3", 1, "(E)MTR-A", 420.0, 200.0),
            PdfTextObservation("t4", 1, "(E)MTR-B", 420.0, 240.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(document)
    equipment = {(item.equipment_type, item.name) for item in model.electrical_equipment}
    assert ("panelboard", "A") in equipment
    assert ("panelboard", "B") in equipment
    assert ("meter", "A") in equipment
    assert ("meter", "B") in equipment


def test_unmatched_shx_square_annotation_text_remains_equipment_evidence() -> None:
    document = PdfElectricalDocument(
        source_id="pdf:shx-annotation-equipment",
        page_count=1,
        texts=(
            PdfTextObservation("p1:annotation:0001:text", 1, "PNL-A", 120.0, 200.0),
            PdfTextObservation("p1:annotation:0002:text", 1, "MAIN SWB", 240.0, 200.0),
            PdfTextObservation("p1:annotation:0003:text", 1, "ZZ", 360.0, 200.0),
        ),
        symbols=(
            PdfSymbolObservation(
                element_id="p1:annotation:0001",
                page=1,
                name="SHX1",
                x_pt=120.0,
                y_pt=200.0,
                source_kind="annotation:square",
                metadata={"contents": "PNL-A", "cad_shx_text": True},
            ),
            PdfSymbolObservation(
                element_id="p1:annotation:0002",
                page=1,
                name="SHX2",
                x_pt=240.0,
                y_pt=200.0,
                source_kind="annotation:square",
                metadata={"contents": "MAIN SWB", "cad_shx_text": True},
            ),
            PdfSymbolObservation(
                element_id="p1:annotation:0003",
                page=1,
                name="SHX3",
                x_pt=360.0,
                y_pt=200.0,
                source_kind="annotation:square",
                metadata={"contents": "ZZ", "cad_shx_text": True},
            ),
        ),
    )

    model = ElectricalPdfImporter().import_document(document)
    equipment = {(item.equipment_type, item.name) for item in model.electrical_equipment}
    assert ("panelboard", "A") in equipment
    assert ("switchboard", "MAIN SWB") in equipment

    unresolved_ids = {
        row.get("source_element_id")
        for row in model.attributes["pdf_electrical"]["unresolved_observations"]
    }
    assert "p1:annotation:0001" not in unresolved_ids
    assert "p1:annotation:0002" not in unresolved_ids
    assert "p1:annotation:0003" in unresolved_ids


def test_cad_shx_prose_note_annotation_is_not_classified_as_equipment() -> None:
    note_text = (
        "1. INSTALLER MUST CONFIRM ALL RETAINED FEEDERS FOR THE MAIN "
        "SWITCHBOARD AND SHIELD GEAR THROUGHOUT PHASE TWO BUILD."
    )
    document = PdfElectricalDocument(
        source_id="pdf:shx-prose-note",
        page_count=1,
        texts=(
            PdfTextObservation("p1:annotation:0043:text", 1, note_text, 400.0, 400.0),
        ),
        symbols=(
            PdfSymbolObservation(
                element_id="p1:annotation:0043",
                page=1,
                name="SHXNOTE",
                x_pt=400.0,
                y_pt=400.0,
                source_kind="annotation:square",
                metadata={"contents": note_text, "cad_shx_text": True},
            ),
        ),
    )

    model = ElectricalPdfImporter().import_document(document)
    assert model.electrical_equipment == ()


def test_direct_circuit_tag_ignores_colocated_passive_low_voltage_outlet(
    tmp_path: Path,
) -> None:
    """Direct branch-circuit tag near a powered device and a co-located data outlet resolves to the powered device."""
    model = _circuit_probe_model(
        tmp_path / "direct-tag-colocated-data.pdf",
        b"BT /F1 10 Tf 1 0 0 1 70 540 Tm (PANEL LP 120/208V 3PH) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 560 440 Tm (ELECTRICAL LEGEND) Tj ET\n"
        b"565 415 m 575 415 l 570 425 l h S\n"
        b"BT /F1 8 Tf 1 0 0 1 585 417 Tm (DATA OUTLET) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 462 Tm (EVSE-1) Tj ET\n"
        b"175 445 10 10 re S\n"
        b"180 420 m 190 420 l 185 430 l h S\n"
        b"BT /F1 9 Tf 1 0 0 1 200 448 Tm (LP-1) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 170 302 Tm (EVSE-2) Tj ET\n"
        b"175 285 10 10 re S\n"
        b"BT /F1 8 Tf 1 0 0 1 180 272 Tm (EVSE-3) Tj ET\n"
        b"185 255 10 10 re S\n"
        b"BT /F1 9 Tf 1 0 0 1 200 288 Tm (LP-3) Tj ET\n"
        b"BT /F1 10 Tf 1 0 0 1 600 540 Tm (PANEL LP SCHEDULE) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 515 Tm (1 RECEPTACLE LOAD) Tj ET\n"
        b"BT /F1 8 Tf 1 0 0 1 600 500 Tm (3 RECEPTACLE LOAD) Tj ET\n",
        "fixture:direct-tag-colocated-data",
    )
    assert any(d.device_type == "data_outlet" for d in model.electrical_devices)
    assert [circuit.circuit_number for circuit in model.circuits] == ["1"]
    circuit_1 = model.circuits[0]
    assert circuit_1.attributes["pdf_electrical"]["evidence_methods"] == [
        "pdf-device-circuit-tag"
    ]
    assert len(circuit_1.load_port_ids) == 1
    load_port = next(p for p in model.ports if p.id == circuit_1.load_port_ids[0])
    load_device = next(d for d in model.electrical_devices if d.id == load_port.owner_id)
    assert load_device.device_type == "evse"

    unresolved = model.attributes["pdf_electrical"]["unresolved_circuits"]
    assert any(
        row.get("source_text") == "LP-3"
        and row.get("reason_code") == "ambiguous_device_association"
        for row in unresolved
    )
