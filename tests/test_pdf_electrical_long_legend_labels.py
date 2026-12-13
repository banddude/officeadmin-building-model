"""Synthetic tests for long legend labels and trailing inline SEE/REFER notes."""

from oabm.importers.pdf_electrical import (
    PdfElectricalDocument,
    PdfTextObservation,
    PdfVectorPathObservation,
    import_document,
)
from oabm.importers.pdf_electrical.importer import (
    DEFAULT_SYMBOL_RULES,
    _classify_semantic_text,
    _is_short_legend_label,
)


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
def test_is_short_legend_label_allows_up_to_130_chars_and_22_words_and_rejects_paragraphs() -> None:
    long_legend_line = PdfTextObservation(
        element_id="p1:text:10",
        page=1,
        text="ARCHITECTURAL SCENE KEYPAD SWITCH MOUNTED AT 48 INCHES. CHECK PROJECT SPECIFICATION DIVISION 26 FOR FULL DETAIL.",
        x_pt=400.0,
        y_pt=500.0,
        font_size_pt=9.0,
    )
    twenty_one_word_line = PdfTextObservation(
        element_id="p1:text:11",
        page=1,
        text="RECESSED STEEL JUNCTION BOX SET AT 24 INCHES ABOVE FLOOR LEVEL WITH DEEP MUD RING PER LOCAL BUILDING CODE RULE.",
        x_pt=400.0,
        y_pt=488.0,
        font_size_pt=9.0,
    )
    too_long_paragraph = PdfTextObservation(
        element_id="p1:text:12",
        page=1,
        text=(
            "SYNTHETIC GENERAL NOTE SENTENCE EXCEEDING THE SINGLE LINE LEGEND CHARACTER CAP "
            "SO LONG NARRATIVE PARAGRAPHS ARE NEVER TREATED AS LEGEND ROWS."
        ),
        x_pt=400.0,
        y_pt=470.0,
        font_size_pt=9.0,
    )
    too_many_words = PdfTextObservation(
        element_id="p1:text:13",
        page=1,
        text="A B C D E F G H I J K L M N O P Q R S T U V W",
        x_pt=400.0,
        y_pt=455.0,
        font_size_pt=9.0,
    )
    assert _is_short_legend_label(long_legend_line) is True
    assert _is_short_legend_label(twenty_one_word_line) is True
    assert _is_short_legend_label(too_long_paragraph) is False
    assert _is_short_legend_label(too_many_words) is False


def test_wrapped_long_legend_lead_line_does_not_leave_orphan_tail_fragment() -> None:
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
            element_id="p1:text:l1a",
            page=1,
            text="ARCHITECTURAL SCENE KEYPAD SWITCH MOUNTED AT 48 INCHES. CHECK PROJECT SPECIFICATION DIVISION 26 FOR FULL",
            x_pt=420.0,
            y_pt=560.0,
            font_size_pt=9.0,
        ),
        PdfTextObservation(
            element_id="p1:text:l1b",
            page=1,
            text="DETAILS.",
            x_pt=420.0,
            y_pt=549.0,
            font_size_pt=9.0,
        ),
        PdfTextObservation(
            element_id="p1:text:l2",
            page=1,
            text="HOSPITAL SPEC DUPLEX RECEPTACLE SET AT 21 INCHES HIGH. CHECK PROJECT HANDBOOK SECTION 26B FOR FULL",
            x_pt=420.0,
            y_pt=520.0,
            font_size_pt=9.0,
        ),
        PdfTextObservation(
            element_id="p1:text:l2b",
            page=1,
            text="DETAILS.",
            x_pt=420.0,
            y_pt=509.0,
            font_size_pt=9.0,
        ),
        PdfTextObservation(
            element_id="p1:text:l3",
            page=1,
            text="RECESSED STEEL JUNCTION BOX SET AT 24 INCHES ABOVE FLOOR WITH DEEP COVER PLATE PER LOCAL CODE.",
            x_pt=420.0,
            y_pt=480.0,
            font_size_pt=9.0,
        ),
    )
    vectors = (
        _diamond_vector("p1:vec:l1", 400.0, 555.0),
        _triangle_vector("p1:vec:l2", 400.0, 515.0),
        _square_vector("p1:vec:l3", 400.0, 480.0),
        _diamond_vector("p1:vec:f1", 100.0, 200.0),
        _triangle_vector("p1:vec:f2", 160.0, 200.0),
        _square_vector("p1:vec:f3", 220.0, 200.0),
    )
    doc = PdfElectricalDocument(
        source_id="synthetic-wrapped-long-legend",
        page_count=1,
        texts=texts,
        vectors=vectors,
        symbols=(),
    )
    model = import_document(doc)
    device_types = sorted(d.device_type for d in model.electrical_devices)
    assert device_types == ["junction_box", "receptacle_duplex", "switch"]
    unres_leg = [
        u
        for u in model.attributes["pdf_electrical"]["unresolved_observations"]
        if u.get("kind") == "legend_label"
    ]
    assert unres_leg == []


def test_classify_semantic_text_plural_switches_and_dimmers() -> None:
    sw_cls, _ = _classify_semantic_text(
        "MOMENTARY SCENE SWITCHES MOUNTED AT 48 INCHES FOR MANUAL OVERRIDE.",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert sw_cls is not None and sw_cls[:2] == ("device", "switch")

    dim_cls, _ = _classify_semantic_text(
        "ARCHITECTURAL WALLBOX DIMMERS FOR CONF ROOM ZONES.",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert dim_cls is not None and dim_cls[:2] == ("device", "switch")

    disc_cls, _ = _classify_semantic_text(
        "HEAVY DUTY DISCONNECT SWITCHES IN WEATHERPROOF HOUSING.",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert disc_cls is not None and disc_cls[:2] == ("device", "disconnect")

    ats_cls, _ = _classify_semantic_text(
        "AUTOMATIC TRANSFER SWITCHES RATED 400A THREE PHASE.",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert ats_cls is not None and ats_cls[:2] == ("equipment", "transfer_switch")

    note_cls, _ = _classify_semantic_text(
        "NUMERIC SUFFIX SHOWS COUNT OF DIMMERS NEEDED FOR CONTROL CABINET.",
        DEFAULT_SYMBOL_RULES,
        ambiguity_margin=0.05,
    )
    assert note_cls is None
