from oabm.importers.pdf_electrical import (
    ElectricalPdfImporter,
    PdfElectricalDocument,
    PdfSymbolObservation,
    PdfTextObservation,
)


def test_cad_shx_status_modifier_annotations_do_not_emit_unresolved_rows() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:shx-status-modifiers",
        page_count=1,
        texts=(
            PdfTextObservation("p1:annotation:0001:text", 1, "E", 120.0, 200.0),
            PdfTextObservation("p1:annotation:0002:text", 1, "N", 160.0, 200.0),
            PdfTextObservation("p1:annotation:0003:text", 1, "R", 200.0, 200.0),
            PdfTextObservation("p1:annotation:0004:text", 1, "ZZ", 240.0, 200.0),
        ),
        symbols=(
            PdfSymbolObservation(
                element_id="p1:annotation:0001",
                page=1,
                name="SHX1",
                x_pt=120.0,
                y_pt=200.0,
                source_kind="annotation:square",
                metadata={"contents": "E", "cad_shx_text": True},
            ),
            PdfSymbolObservation(
                element_id="p1:annotation:0002",
                page=1,
                name="SHX2",
                x_pt=160.0,
                y_pt=200.0,
                source_kind="annotation:square",
                metadata={"contents": "N", "cad_shx_text": True},
            ),
            PdfSymbolObservation(
                element_id="p1:annotation:0003",
                page=1,
                name="SHX3",
                x_pt=200.0,
                y_pt=200.0,
                source_kind="annotation:square",
                metadata={"contents": "R", "cad_shx_text": True},
            ),
            PdfSymbolObservation(
                element_id="p1:annotation:0004",
                page=1,
                name="SHX4",
                x_pt=240.0,
                y_pt=200.0,
                source_kind="annotation:square",
                metadata={"contents": "ZZ", "cad_shx_text": True},
            ),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    unresolved_ids = {
        row.get("source_element_id")
        for row in model.attributes["pdf_electrical"]["unresolved_observations"]
    }
    assert "p1:annotation:0001" not in unresolved_ids
    assert "p1:annotation:0002" not in unresolved_ids
    assert "p1:annotation:0003" not in unresolved_ids
    assert "p1:annotation:0004" in unresolved_ids
