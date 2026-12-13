"""Independent synthetic ruled schedules; no customer data or recognition labels."""
from copy import deepcopy
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject,
                          FloatObject, NameObject)

from oabm.importers.pdf_electrical.importer import (
    _detect_lighting_fixture_schedules, _lighting_heading_kind,
    _lighting_schedule_attributes, ElectricalPdfImporter, extract_pdf,
)


def _write_schedule(path: Path, *, heading="LIGHTING FIXTURE SCHEDULE",
                    rows=None, offset=(0, 0), rotate=0, merged_body=False, outer_sheet_border=False):
    # Explicit expected content is authored here, independently of detection.
    if rows is None:
        rows = [(f"Q-{i + 1}", "WALL LIGHT") for i in range(30)]
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    dx, dy = offset
    page.mediabox = ArrayObject([FloatObject(dx), FloatObject(dy),
                                FloatObject(600 + dx), FloatObject(800 + dy)])
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"):
        DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    bottom = 700 - 20 * len(rows)
    commands = [f"q 1 0 0 1 {dx} {dy} cm", "0.5 w"]
    if outer_sheet_border:
        # Outer sheet border + title-block divider that strictly encloses the schedule.
        for y in (10, 120, 790):
            commands.append(f"10 {y} m 590 {y} l S")
        for x in (10, 500, 590):
            commands.append(f"{x} 10 m {x} 790 l S")
    for y in [760, 730, 700, *[700 - 20 * (i + 1) for i in range(len(rows))]]:
        commands.append(f"40 {y} m 450 {y} l S")
    for x in [40, 450]:
        commands.append(f"{x} {bottom} m {x} 760 l S")
    if merged_body:
        commands.extend([f"130 {bottom} m 130 680 l S", "130 700 m 130 730 l S"])
    else:
        commands.append(f"130 {bottom} m 130 730 l S")
    commands.append(f"BT /F1 9 Tf 50 740 Td ({heading}) Tj ET")
    # One native visitor callback per row, yet geometrically distinct cells.
    commands.append("BT /F1 9 Tf 50 710 Td (TAG) Tj 90 0 Td (DESCRIPTION) Tj ET")
    for i, (tag, description) in enumerate(rows):
        commands.append(f"BT /F1 9 Tf 50 {690 - 20*i} Td ({tag}) Tj "
                        f"90 0 Td ({description}) Tj ET")
    commands.append("Q")
    content = DecodedStreamObject()
    content.set_data("\n".join(commands).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    if rotate:
        page.rotate(rotate)
    writer.write(path)


def _parse(document, tables=None):
    if tables is None:
        tables = document.page_provenance.get(1, {}).get("lighting_schedule_tables", ())
    return _detect_lighting_fixture_schedules(document.texts, table_evidence=tables)


def test_merged_native_rows_use_observed_grid_beyond_old_span(tmp_path):
    path = tmp_path / "schedule.pdf"
    _write_schedule(path)
    document = extract_pdf(path)
    assert len(document.texts) == 32  # heading, merged header, 30 merged rows
    assert "TAG DESCRIPTION" in document.texts[1].text
    rows, claimed, unresolved, metadata = _parse(document)
    assert not unresolved
    assert len(rows) == 30
    assert rows[(1, "Q-30")].fields == {"tag": "Q-30", "description": "WALL LIGHT"}
    final = rows[(1, "Q-30")]
    assert len(final.source_element_ids) == 1
    assert set(final.source_element_ids) <= {item.element_id for item in document.texts}
    assert final.cell_evidence[0]["bbox_pt"] == [40.0, 100.0, 130.0, 120.0]
    assert final.cell_evidence[1]["bbox_pt"] == [130.0, 100.0, 450.0, 120.0]
    assert final.cell_evidence[0]["source_element_ids"] == list(final.source_element_ids)
    assert metadata[0]["bbox_pt"] == [40.0, 100.0, 450.0, 760.0]
    assert metadata[0]["row_count"] == 30
    assert _lighting_schedule_attributes(final)["derived_cells"][1]["field"] == "description"
    assert _parse(extract_pdf(path)) == (rows, claimed, unresolved, metadata)


def test_offset_media_box_preserves_cells_and_native_ids(tmp_path):
    base, shifted = tmp_path / "base.pdf", tmp_path / "shifted.pdf"
    _write_schedule(base)
    _write_schedule(shifted, offset=(-320, 450))
    a, b = extract_pdf(base), extract_pdf(shifted)
    assert a.texts == b.texts
    assert _parse(a) == _parse(b)


@pytest.mark.parametrize("heading", ["PLUMBING FIXTURE SCHEDULE",
    "MECHANICAL FIXTURE SCHEDULE", "HVAC LIGHTING FIXTURE SCHEDULE",
    "PLUMBING FIXTURE SCHEDULE - MECHANICAL ROOM",
    "MECHANICAL ROOM FIXTURE SCHEDULE"])
def test_unrelated_trade_schedule_is_not_lighting(tmp_path, heading):
    path = tmp_path / "other-trade.pdf"
    _write_schedule(path, heading=heading)
    document = extract_pdf(path)
    assert not any(_lighting_heading_kind(item) for item in document.texts)
    assert "lighting_schedule_tables" not in document.page_provenance[1]
    assert _parse(document) == ({}, set(), [], [])


@pytest.mark.parametrize("descriptions,expected", [
    (("WALL LIGHT", "WALL LIGHT"), 1),
    (("WALL LIGHT", "PENDANT"), 0),
])
def test_duplicate_and_conflicting_rows(tmp_path, descriptions, expected):
    path = tmp_path / "duplicates.pdf"
    _write_schedule(path, rows=[("Q-1", description) for description in descriptions])
    rows, _, unresolved, _ = _parse(extract_pdf(path))
    assert len(rows) == expected
    if expected:
        assert len(rows[(1, "Q-1")].source_element_ids) == 2
        assert len(rows[(1, "Q-1")].cell_evidence) == 4
    assert [item["reason_code"] for item in unresolved] == (
        [] if expected else ["lighting_schedule_tag_conflict"])


@pytest.mark.parametrize("damage,reason", [
    ("merged", "lighting_schedule_merged_body_cell"),
    ("unbound", "lighting_schedule_cell_source_unresolved"),
    ("conflicting_header", "lighting_schedule_header_conflict"),
    ("duplicate_header", "lighting_schedule_header_not_confirmed"),
    ("ambiguous_table", "lighting_schedule_table_boundary_ambiguous"),
])
def test_malformed_evidence_stays_unresolved(tmp_path, damage, reason):
    path = tmp_path / "damaged.pdf"
    _write_schedule(path, rows=[("Q-1", "WALL LIGHT")])
    document = extract_pdf(path)
    tables = deepcopy(document.page_provenance[1]["lighting_schedule_tables"])
    table = tables[0]
    if damage == "merged":
        table["rows"][2][1] = None
    elif damage == "unbound":
        table["rows"][2][1]["source_element_ids"] = ["nonexistent"]
    elif damage == "conflicting_header":
        table["rows"][1].append(deepcopy(table["rows"][1][1]))
    elif damage == "duplicate_header":
        table["rows"].append(deepcopy(table["rows"][1]))
    elif damage == "ambiguous_table":
        tables.append(deepcopy(table))
    rows, _, unresolved, _ = _parse(document, tables)
    assert not rows
    assert reason in {item["reason_code"] for item in unresolved}


@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_rotated_table_never_guesses_reflowed_columns(tmp_path, rotation):
    path = tmp_path / "rotated.pdf"
    _write_schedule(path, rows=[("Q-1", "WALL LIGHT")], rotate=rotation)
    document = extract_pdf(path)
    rows, _, unresolved, _ = _parse(document)
    # A rotated cell reader may leave text unreadable. It must not transpose
    # the columns into a different fixture identity or silently fall back.
    if rows:
        assert rows[(1, "Q-1")].fields == {"tag": "Q-1", "description": "WALL LIGHT"}
    else:
        assert unresolved
    width, height = ((800, 600) if rotation in {90, 270} else (600, 800))
    for table in document.page_provenance[1].get("lighting_schedule_tables", ()):
        x0, y0, x1, y1 = table["bbox_pt"]
        assert 0 <= x0 < x1 <= width
        assert 0 <= y0 < y1 <= height


def test_schedule_cells_reach_import_metadata_without_inventing_fixtures(tmp_path):
    path = tmp_path / "schedule-only.pdf"
    _write_schedule(path, rows=[("Q-1", "WALL LIGHT")])
    model = ElectricalPdfImporter().import_pdf(path)
    assert not model.electrical_devices
    from oabm.model import validate_model
    validate_model(model)
    # The table is evidence about fixture types, not placed fixture geometry.
    assert "lighting-fixture-schedule-ruled-cells" in model.to_json()


def test_observed_merged_body_grid_cannot_invent_a_column_split(tmp_path):
    path = tmp_path / "merged-body.pdf"
    _write_schedule(path, rows=[("Q-1", "WALL LIGHT"), ("Q-2", "PENDANT")],
                    merged_body=True)
    document = extract_pdf(path)
    table = document.page_provenance[1]["lighting_schedule_tables"][0]
    assert table["rows"][2][1] is None
    rows, _, unresolved, _ = _parse(document)
    assert set(rows) == {(1, "Q-2")}
    assert [item["reason_code"] for item in unresolved] == ["lighting_schedule_merged_body_cell"]


@pytest.mark.parametrize("heading", [
    "LIGHTING FIXTURE SCHEDULE - MECHANICAL ROOM",
    "MECHANICAL ROOM LIGHTING FIXTURE SCHEDULE",
    "LIGHTING FIXTURE SCHEDULE - HVAC EQUIPMENT ROOM",
])
def test_location_qualifier_does_not_change_lighting_trade(tmp_path, heading):
    path = tmp_path / "qualified-lighting.pdf"
    _write_schedule(path, heading=heading, rows=[("Q-1", "WALL LIGHT")])
    rows, _, unresolved, _ = _parse(extract_pdf(path))
    assert not unresolved
    assert rows[(1, "Q-1")].fields["description"] == "WALL LIGHT"


@pytest.mark.parametrize("enclosed_body", [False, True])
def test_decoy_heading_box_and_enclosed_body_are_distinguished(tmp_path, enclosed_body):
    path = tmp_path / "decoy-box.pdf"
    _write_schedule(path, rows=[("Q-1", "WALL LIGHT")])
    # Replace the authored geometry with a two-cell heading box and separate
    # unruled schedule columns below it. The box contains no schedule header.
    from pypdf import PdfReader
    reader = PdfReader(path)
    writer = PdfWriter()
    page = writer.add_page(reader.pages[0])
    outline = "40 660 410 100 re S" if enclosed_body else "40 730 410 30 re S"
    commands = [outline, "40 730 m 450 730 l S", "400 730 m 400 760 l S",
                "BT /F1 9 Tf 50 740 Td (LIGHTING FIXTURE SCHEDULE) Tj ET",
                "BT /F1 9 Tf 50 710 Td (TAG) Tj ET",
                "BT /F1 9 Tf 140 710 Td (DESCRIPTION) Tj ET",
                "BT /F1 9 Tf 50 690 Td (Q-1) Tj ET",
                "BT /F1 9 Tf 140 690 Td (WALL LIGHT) Tj ET"]
    content = DecodedStreamObject()
    content.set_data("\n".join(commands).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    writer.write(path)
    document = extract_pdf(path)
    tables = document.page_provenance[1]["lighting_schedule_tables"]
    assert len(tables) == 1  # A real observed decoy, not fabricated metadata.
    baseline, _, _, _ = _parse(document, [])
    assert baseline[(1, "Q-1")].fields["description"] == "WALL LIGHT"
    rows, claimed, unresolved, _ = _parse(document)
    assert any(item["reason_code"] == "lighting_schedule_header_not_confirmed"
               for item in unresolved)
    if enclosed_body:
        assert len(tables[0]["rows"]) == 2
        assert tables[0]["rows"][1][1] is None
    assert rows == baseline
    assert not rows[(1, "Q-1")].cell_evidence
    assert all(source_id in claimed for source_id in rows[(1, "Q-1")].source_element_ids)


def test_zero_header_frame_does_not_split_merged_native_callbacks(tmp_path):
    path = tmp_path / "merged-frame.pdf"
    _write_schedule(path, rows=[("Q-1", "WALL LIGHT")])
    from pypdf import PdfReader
    reader = PdfReader(path)
    writer = PdfWriter()
    page = writer.add_page(reader.pages[0])
    commands = ["40 660 410 100 re S", "40 730 m 450 730 l S",
                "400 730 m 400 760 l S",
                "BT /F1 9 Tf 50 740 Td (LIGHTING FIXTURE SCHEDULE) Tj ET",
                "BT /F1 9 Tf 50 710 Td (TAG) Tj 90 0 Td (DESCRIPTION) Tj ET",
                "BT /F1 9 Tf 50 690 Td (Q-1) Tj 90 0 Td (WALL LIGHT) Tj ET"]
    content = DecodedStreamObject()
    content.set_data("\n".join(commands).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(content)
    writer.write(path)
    document = extract_pdf(path)
    assert len(document.page_provenance[1]["lighting_schedule_tables"]) == 1
    assert len(document.texts) == 3
    assert not _parse(document, [])[0]
    rows, _, unresolved, _ = _parse(document)
    assert not rows
    assert any(item.get("header_candidate_count") == 0 for item in unresolved)


def test_schedule_inside_sheet_border_selects_innermost_table(tmp_path):
    """A full-sheet border enclosing a ruled schedule must not trigger boundary ambiguity."""
    path = tmp_path / "bordered-schedule.pdf"
    _write_schedule(path, rows=[("F-1", "2X4 TROFFER"), ("F-2", "WALL SCONCE")], outer_sheet_border=True)
    document = extract_pdf(path)
    tables = document.page_provenance[1]["lighting_schedule_tables"]
    assert len(tables) == 1
    assert "reason_code" not in tables[0]
    rows, _, unresolved, _ = _parse(document, tables)
    assert not unresolved
    assert rows[(1, "F-1")].fields == {"tag": "F-1", "description": "2X4 TROFFER"}
    assert rows[(1, "F-2")].fields == {"tag": "F-2", "description": "WALL SCONCE"}


def test_unruled_column_header_row_projects_onto_ruled_body_columns(tmp_path):
    """A ruled schedule whose column-header row omits vertical dividers projects
    header labels onto the body's observed column grid and resolves PRODUCT CODE
    + TYPE as tag + description."""
    path = tmp_path / "unruled-header-row.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=620, height=400)
    # 4-column schedule: x = [40, 120, 320, 420, 560], y = [200, 230, 260, 290, 320, 350]
    # Vertical dividers ONLY in body rows (y=200..290); header row (y=290..320)
    # and title row (y=320..350) have only the outer frame.
    commands = [
        "0.7 w",
        "40 200 520 150 re S",
        "40 320 m 560 320 l S",
        "40 290 m 560 290 l S",
        "40 260 m 560 260 l S",
        "40 230 m 560 230 l S",
        # Body-only vertical column rulings
        "120 200 m 120 290 l S",
        "320 200 m 320 290 l S",
        "420 200 m 420 290 l S",
        # Title banner
        "BT /F1 9 Tf 180 330 Td (LIGHTING FIXTURES SCHEDULE) Tj ET",
        # Unruled column-header row emitted in one native text callback
        "BT /F1 9 Tf 48 300 Td (Product Code) Tj 82 0 Td (Type) Tj 198 0 Td (Count) Tj 102 0 Td (Color) Tj ET",
        # Ruled body rows
        "BT /F1 9 Tf 48 270 Td (F1) Tj 82 0 Td (2X4 RECESSED TROFFER) Tj 198 0 Td (12) Tj 102 0 Td (WHITE) Tj ET",
        "BT /F1 9 Tf 48 240 Td (F2) Tj 82 0 Td (WALL SCONCE) Tj 198 0 Td (4) Tj 102 0 Td (BRONZE) Tj ET",
        "BT /F1 9 Tf 48 210 Td (F3) Tj 82 0 Td (PENDANT LIGHT) Tj 198 0 Td (6) Tj 102 0 Td (BLACK) Tj ET",
    ]
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
    })
    stream = DecodedStreamObject()
    stream.set_data("\n".join(commands).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)

    document = extract_pdf(path)
    rows, _, unresolved, meta = _parse(document)
    assert not unresolved
    assert len(meta) == 1
    assert set(rows) == {(1, "F1"), (1, "F2"), (1, "F3")}
    assert rows[(1, "F1")].fields == {
        "tag": "F1",
        "description": "2X4 RECESSED TROFFER",
        "quantity": "12",
        "finish_color": "WHITE",
    }
    assert rows[(1, "F2")].fields["description"] == "WALL SCONCE"
    assert rows[(1, "F3")].fields["finish_color"] == "BLACK"


def test_multiline_wrapped_schedule_cell_binds_to_native_line_sources(tmp_path):
    """A ruled schedule cell whose text wraps across two native text observations
    inside the cell binds each line to its native observation and resolves cleanly."""
    path = tmp_path / "wrapped-cell.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=520, height=340)
    commands = [
        "0.7 w",
        "40 160 440 150 re S",
        "40 280 m 480 280 l S",
        "40 250 m 480 250 l S",
        "40 205 m 480 205 l S",
        "140 160 m 140 280 l S",
        "BT /F1 9 Tf 150 290 Td (LIGHTING FIXTURE SCHEDULE) Tj ET",
        "BT /F1 9 Tf 48 260 Td (MARK) Tj 100 0 Td (DESCRIPTION) Tj ET",
        # Row 1: single-line cell
        "BT /F1 9 Tf 48 224 Td (A1) Tj 100 0 Td (LINEAR STRIP) Tj ET",
        # Row 2: two-line wrapped description in two native text callbacks
        "BT /F1 9 Tf 48 188 Td (B2) Tj 100 0 Td (RECESSED CAN) Tj ET",
        "BT /F1 9 Tf 148 172 Td (DAMP RATED) Tj ET",
    ]
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
    })
    stream = DecodedStreamObject()
    stream.set_data("\n".join(commands).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)

    document = extract_pdf(path)
    rows, _, unresolved, _ = _parse(document)
    assert not unresolved
    assert set(rows) == {(1, "A1"), (1, "B2")}
    assert rows[(1, "B2")].fields == {"tag": "B2", "description": "RECESSED CAN DAMP RATED"}
    assert len(rows[(1, "B2")].source_element_ids) == 2

    # Fail-closed: stripping text_lines from a multi-source cell rejects the row.
    damaged = deepcopy(document.page_provenance[1]["lighting_schedule_tables"])
    for cell in damaged[0]["rows"][-1]:
        if cell and "text_lines" in cell:
            del cell["text_lines"]
    from oabm.importers.pdf_electrical.importer import _detect_lighting_fixture_schedules
    rows_damaged, _, unres_damaged, _ = _detect_lighting_fixture_schedules(
        document.texts, table_evidence=damaged,
    )
    assert (1, "B2") not in rows_damaged
    assert [item["reason_code"] for item in unres_damaged] == [
        "lighting_schedule_cell_source_unresolved"
    ]


def test_stacked_unruled_schedule_rows_split_while_wrapped_cells_stay_intact(tmp_path):
    """A ruled schedule band containing multiple stacked unruled rows splits into
    1:1-bound rows when columns share native row-line sources, while a band with
    a genuinely wrapped multi-line cell stays intact as a single row."""
    path = tmp_path / "stacked-unruled-rows.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=520, height=380)
    commands = [
        "0.7 w",
        "40 120 440 220 re S",
        "40 310 m 480 310 l S",
        "40 280 m 480 280 l S",
        # Band 1 (y 190..280): 3 stacked unruled rows without horizontal dividers
        "40 190 m 480 190 l S",
        # Vertical column divider between MARK and DESCRIPTION
        "140 120 m 140 310 l S",
        "BT /F1 9 Tf 150 320 Td (LIGHTING FIXTURE SCHEDULE) Tj ET",
        "BT /F1 9 Tf 48 290 Td (MARK) Tj 100 0 Td (DESCRIPTION) Tj ET",
        # Three stacked rows inside Band 1, each emitted as a single native line
        "BT /F1 9 Tf 48 260 Td (T1) Tj 100 0 Td (LINEAR LED STRIP) Tj ET",
        "BT /F1 9 Tf 48 235 Td (T2) Tj 100 0 Td (PENDANT CYLINDER) Tj ET",
        "BT /F1 9 Tf 48 210 Td (T3) Tj 100 0 Td (EXIT SIGN COMBO) Tj ET",
        # Band 2 (y 120..190): single row with a wrapped two-line description
        "BT /F1 9 Tf 48 165 Td (T4) Tj 100 0 Td (RECESSED DOWNLIGHT) Tj ET",
        "BT /F1 9 Tf 148 145 Td (WET LOCATION RATED) Tj ET",
    ]
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
    })
    stream = DecodedStreamObject()
    stream.set_data("\n".join(commands).encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)

    document = extract_pdf(path)
    rows, _, unresolved, _ = _parse(document)
    assert not unresolved
    assert set(rows) == {(1, "T1"), (1, "T2"), (1, "T3"), (1, "T4")}
    assert rows[(1, "T1")].fields == {"tag": "T1", "description": "LINEAR LED STRIP"}
    assert rows[(1, "T2")].fields == {"tag": "T2", "description": "PENDANT CYLINDER"}
    assert rows[(1, "T3")].fields == {"tag": "T3", "description": "EXIT SIGN COMBO"}
    assert rows[(1, "T4")].fields == {
        "tag": "T4",
        "description": "RECESSED DOWNLIGHT WET LOCATION RATED",
    }
    assert len(rows[(1, "T1")].source_element_ids) == 1
    assert len(rows[(1, "T2")].source_element_ids) == 1
    assert len(rows[(1, "T3")].source_element_ids) == 1
    assert len(rows[(1, "T4")].source_element_ids) == 2


def test_spatial_cell_binding_handles_duplicate_lines_substring_collision_and_split_spans(tmp_path):
    """Multi-line and split-span ruled cells bind deterministically to native cell-interior
    observations even when a line repeats, is a substring of another line, or splits across
    adjacent text operators on the same baseline, while still failing closed if text_lines is removed."""
    path = tmp_path / "spatial-cell-binding.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=400)
    commands = [
        "0.7 w",
        "40 120 520 220 re S",
        "40 310 m 560 310 l S",
        "40 280 m 560 280 l S",
        "40 230 m 560 230 l S",
        "40 175 m 560 175 l S",
        "140 120 m 140 310 l S",
        "320 120 m 320 310 l S",
        "BT /F1 12 Tf 46 320 Td (LIGHTING FIXTURE SCHEDULE) Tj ET",
        "BT /F1 10 Tf 50 292 Td (TYPE) Tj ET",
        "BT /F1 10 Tf 150 292 Td (DESCRIPTION) Tj ET",
        "BT /F1 10 Tf 330 292 Td (NOTES) Tj ET",
        # Row 1: duplicate line ("REF" / "PLAN" / "REF") + substring collision ("NORTH COVE," / "COVE,")
        "BT /F1 10 Tf 50 255 Td (XYZ) Tj ET",
        "BT /F1 9 Tf 150 266 Td (REF) Tj ET",
        "BT /F1 9 Tf 150 252 Td (PLAN) Tj ET",
        "BT /F1 9 Tf 150 238 Td (REF) Tj ET",
        "BT /F1 9 Tf 330 260 Td (NORTH COVE,) Tj ET",
        "BT /F1 9 Tf 330 244 Td (COVE,) Tj ET",
        # Row 2: multi-segment hyphenated tag + intra-line split text operators on same baseline
        "BT /F1 10 Tf 50 202 Td (AB-CD-EFG) Tj ET",
        "BT /F1 9 Tf 150 210 Td (LINEAR STRIP 3) Tj ET",
        "BT /F1 9 Tf 222 210 Td (\x27) Tj ET",
        "BT /F1 9 Tf 225 210 Td (-0 LENGTH) Tj ET",
        "BT /F1 9 Tf 330 202 Td (RECESSED) Tj ET",
        # Row 3: non-tag word ("TOTAL") must still be rejected as unconfirmed
        "BT /F1 10 Tf 50 148 Td (TOTAL) Tj ET",
        "BT /F1 9 Tf 150 148 Td (SUMMARY ROW) Tj ET",
        "BT /F1 9 Tf 330 148 Td (NONE) Tj ET",
    ]
    stream = DecodedStreamObject()
    stream.set_data("\n".join(commands).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }),
        }),
    })
    with path.open("wb") as handle:
        writer.write(handle)

    document = extract_pdf(path)
    rows, _, unresolved, _ = _parse(document)

    assert (1, "XYZ") in rows
    assert rows[(1, "XYZ")].fields["description"] == "REF PLAN REF"
    assert rows[(1, "XYZ")].fields["notes"] == "NORTH COVE, COVE,"

    assert (1, "AB-CD-EFG") in rows
    assert "LINEAR STRIP" in rows[(1, "AB-CD-EFG")].fields["description"]
    assert "LENGTH" in rows[(1, "AB-CD-EFG")].fields["description"]

    assert (1, "TOTAL") not in rows
    assert [item["reason_code"] for item in unresolved] == [
        "lighting_schedule_row_not_confirmed"
    ]
