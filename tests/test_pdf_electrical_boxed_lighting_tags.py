"""Tests for boxed lighting-tag callout recovery over overlapping luminaire geometry."""

from __future__ import annotations

from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from oabm.importers.pdf_electrical import import_pdf


def _text(x: float, y: float, value: str, size: float = 8.0) -> str:
    return f"BT /F1 {size} Tf 1 0 0 1 {x:.2f} {y:.2f} Tm ({value}) Tj ET"


def _rect_segments(x0: float, y0: float, x1: float, y1: float) -> list[str]:
    return [
        f"{x0:.2f} {y0:.2f} m {x1:.2f} {y0:.2f} l S",
        f"{x0:.2f} {y1:.2f} m {x1:.2f} {y1:.2f} l S",
        f"{x0:.2f} {y0:.2f} m {x0:.2f} {y1:.2f} l S",
        f"{x1:.2f} {y0:.2f} m {x1:.2f} {y1:.2f} l S",
    ]


def _closed_rect(x0: float, y0: float, x1: float, y1: float) -> str:
    return (
        f"{x0:.2f} {y0:.2f} m {x1:.2f} {y0:.2f} l "
        f"{x1:.2f} {y1:.2f} l {x0:.2f} {y1:.2f} l h S"
    )


def _write_pdf(path: Path, commands: list[str], *, width: float = 1000.0, height: float = 800.0) -> None:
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
    stream.set_data("\n".join(commands).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with path.open("wb") as handle:
        writer.write(handle)


def _rotated_fixture_lines(cx: float, cy: float, half_diag: float = 34.0) -> list[str]:
    """Draw a 45-degree rotated fixture outline larger than _GLYPH_PATH_MAX_EXTENT_PT."""
    pts = [
        (cx, cy + half_diag),
        (cx + half_diag, cy),
        (cx, cy - half_diag),
        (cx - half_diag, cy),
    ]
    cmds = []
    for i in range(4):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % 4]
        cmds.append(f"{x0:.2f} {y0:.2f} m {x1:.2f} {y1:.2f} l S")
    # Interior diagonal crossing the center where the tag box sits.
    cmds.append(f"{cx - half_diag * 0.5:.2f} {cy - half_diag * 0.5:.2f} m {cx + half_diag * 0.5:.2f} {cy + half_diag * 0.5:.2f} l S")
    return cmds


def test_boxed_lighting_tag_recovers_over_large_overlapping_fixture(tmp_path: Path) -> None:
    pdf_path = tmp_path / "boxed_rcp.pdf"
    commands = [
        # Legend with a boxed tag prototype for F1 (28 x 14 pt)
        _text(720, 740, "REFLECTED CEILING PLAN LEGEND", 10),
        _closed_rect(720, 695, 748, 709),
        _text(728, 699, "F1"),
        _text(765, 699, "2X4 RECESSED LED TROFFER"),
        _closed_rect(720, 665, 748, 679),
        _text(728, 669, "F2"),
        _text(765, 669, "2X2 RECESSED LED TROFFER"),
        # Fixture 1: 4-segment 27x13 callout box directly on top of a large 45-deg rotated fixture
        *_rotated_fixture_lines(220, 480),
        *_rect_segments(206.5, 473.5, 233.5, 486.5),
        _text(214, 477, "F1"),
        # Fixture 2: closed 27x13 callout box directly on top of a large 45-deg rotated fixture
        *_rotated_fixture_lines(420, 480),
        _closed_rect(406.5, 473.5, 433.5, 486.5),
        _text(414, 477, "F1"),
        # Bare unboxed F1 text in open plan space (must NOT resolve)
        _text(220, 260, "F1"),
        _text(900, 30, "A-107"),
    ]
    _write_pdf(pdf_path, commands)

    model = import_pdf(pdf_path)
    luminaires = [d for d in model.electrical_devices if d.device_type == "luminaire"]
    assert len(luminaires) == 2
    assert all(d.name == "F1" for d in luminaires)


def test_boxed_lighting_tag_rejects_mismatched_callout_box_shape(tmp_path: Path) -> None:
    pdf_path = tmp_path / "boxed_rcp_mismatch.pdf"
    commands = [
        _text(720, 740, "REFLECTED CEILING PLAN LEGEND", 10),
        _closed_rect(720, 695, 748, 709),
        _text(728, 699, "F1"),
        _text(765, 699, "2X4 RECESSED LED TROFFER"),
        _closed_rect(720, 665, 748, 679),
        _text(728, 669, "F2"),
        _text(765, 669, "2X2 RECESSED LED TROFFER"),
        # Oversized wide box (64 x 11 pt, wider than 2x prototype) around F1 must not recover
        _closed_rect(188, 474, 252, 485),
        _text(214, 477, "F1"),
        _text(900, 30, "A-107"),
    ]
    _write_pdf(pdf_path, commands)

    model = import_pdf(pdf_path)
    luminaires = [d for d in model.electrical_devices if d.device_type == "luminaire"]
    assert len(luminaires) == 0


def test_non_boxed_lighting_legend_does_not_trigger_callout_box_recovery(tmp_path: Path) -> None:
    pdf_path = tmp_path / "non_boxed_rcp.pdf"
    commands = [
        _text(720, 740, "LIGHTING LEGEND", 10),
        # Prototype sits to the LEFT of the tag, not enclosing it
        _closed_rect(700, 695, 720, 709),
        _text(735, 699, "F1"),
        _text(765, 699, "2X4 RECESSED LED TROFFER"),
        _closed_rect(700, 665, 720, 679),
        _text(735, 669, "F2"),
        _text(765, 669, "2X2 RECESSED LED TROFFER"),
        # Plan tag inside a box over a large fixture should not use boxed-tag recovery
        *_rotated_fixture_lines(220, 480),
        *_rect_segments(206.5, 473.5, 233.5, 486.5),
        _text(214, 477, "F1"),
        _text(900, 30, "A-107"),
    ]
    _write_pdf(pdf_path, commands)

    model = import_pdf(pdf_path)
    luminaires = [d for d in model.electrical_devices if d.device_type == "luminaire"]
    assert len(luminaires) == 0
