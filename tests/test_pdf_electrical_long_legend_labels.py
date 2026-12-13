"""Synthetic tests for long legend labels and trailing inline SEE/REFER notes."""

from oabm.importers.pdf_electrical import (
    PdfElectricalDocument,
    PdfTextObservation,
    PdfVectorPathObservation,
    import_document,
)
from oabm.importers.pdf_electrical.importer import _is_short_legend_label


def _diamond_vector(
    element_id: str,
    cx: float,
    cy: float,
    radius: float = 6.0,
) -> PdfVectorPathObservation:
    pts = (
        (cx - radius, cy),
        (cx, cy + radius),
        (cx + radius, cy),
        (cx, cy - radius),
        (cx - radius, cy),
    )
    return PdfVectorPathObservation(
        element_id=element_id,
        page=1,
        points_pt=pts,
        closed=True,
    )


def _triangle_vector(
    element_id: str,
    cx: float,
    cy: float,
    size: float = 6.0,
) -> PdfVectorPathObservation:
    pts = (
        (cx - size, cy - size),
        (cx + size, cy - size),
        (cx, cy + size),
        (cx - size, cy - size),
    )
    return PdfVectorPathObservation(
        element_id=element_id,
        page=1,
        points_pt=pts,
        closed=True,
    )


def _square_vector(
    element_id: str,
    cx: float,
    cy: float,
    size: float = 6.0,
) -> PdfVectorPathObservation:
    pts = (
        (cx - size, cy - size),
        (cx + size, cy - size),
        (cx + size, cy + size),
        (cx - size, cy + size),
        (cx - size, cy - size),
    )
    return PdfVectorPathObservation(
        element_id=element_id,
        page=1,
        points_pt=pts,
        closed=True,
    )


def test_is_short_legend_label_allows_long_description_with_trailing_see_note() -> None:
    obs = PdfTextObservation(
        element_id="p1:text:1",
        page=1,
        text="DUPLEX RECEPTACLE UNIT AT 18 INCHES. SEE ARCHITECTURAL ELEVATION A4 FOR COORDINATION.",
        x_pt=400.0,
        y_pt=500.0,
        font_size_pt=10.0,
    )
    assert _is_short_legend_label(obs) is True


def test_is_short_legend_label_still_rejects_cross_sheet_legend_references() -> None:
    prefix_ref = PdfTextObservation(
        element_id="p1:text:2",
        page=1,
        text="SEE SHEET E0.1 FOR ELECTRICAL SYMBOLS",
        x_pt=400.0,
        y_pt=480.0,
        font_size_pt=10.0,
    )
    inline_legend_ref = PdfTextObservation(
        element_id="p1:text:3",
        page=1,
        text="FOR POWER DEVICES REFER TO ELECTRICAL LEGEND ON E0.1",
        x_pt=400.0,
        y_pt=460.0,
        font_size_pt=10.0,
    )
    assert _is_short_legend_label(prefix_ref) is False
    assert _is_short_legend_label(inline_legend_ref) is False


def test_import_document_matches_legend_with_long_labels_and_inline_see_notes() -> None:
    texts = (
        PdfTextObservation(
            element_id="p1:text:h1",
            page=1,
            text="POWER LEGEND",
            x_pt=410.0,
            y_pt=600.0,
            font_size_pt=14.0,
        ),
        PdfTextObservation(
            element_id="p1:text:l1",
            page=1,
            text="DUPLEX RECEPTACLE UNIT AT 18 INCHES. SEE ARCHITECTURAL ELEVATION A4 FOR COORDINATION.",
            x_pt=420.0,
            y_pt=560.0,
            font_size_pt=9.0,
        ),
        PdfTextObservation(
            element_id="p1:text:l2",
            page=1,
            text="CATEGORY 6 DATA OUTLET BOX. PROVIDE EMPTY CONDUIT STUB ABOVE FINISHED CEILING GRID.",
            x_pt=420.0,
            y_pt=530.0,
            font_size_pt=9.0,
        ),
        PdfTextObservation(
            element_id="p1:text:l3",
            page=1,
            text="FLOOR JUNCTION BOX ASSEMBLY. SEE STRUCTURAL COORDINATION NOTE 9 FOR SLAB DEPTH.",
            x_pt=420.0,
            y_pt=500.0,
            font_size_pt=9.0,
        ),
    )
    vectors = (
        _diamond_vector("p1:vec:l1", 400.0, 560.0),
        _triangle_vector("p1:vec:l2", 400.0, 530.0),
        _square_vector("p1:vec:l3", 400.0, 500.0),
        _diamond_vector("p1:vec:f1", 100.0, 200.0),
        _diamond_vector("p1:vec:f2", 150.0, 200.0),
        _triangle_vector("p1:vec:f3", 200.0, 200.0),
        _square_vector("p1:vec:f4", 250.0, 200.0),
    )
    doc = PdfElectricalDocument(
        source_id="synthetic-long-legend",
        page_count=1,
        texts=texts,
        vectors=vectors,
        symbols=(),
    )
    model = import_document(doc)
    device_types = sorted(d.device_type for d in model.electrical_devices)
    assert device_types == [
        "data_outlet",
        "junction_box",
        "receptacle_duplex",
        "receptacle_duplex",
    ]
