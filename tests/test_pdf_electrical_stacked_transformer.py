from oabm.importers.pdf_electrical import (
    ElectricalPdfImporter,
    PdfElectricalDocument,
    PdfTextObservation,
)


def test_stacked_stepdown_transformer_callouts_emit_distinct_transformers_with_status_and_ratings() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:stacked-stepdown-xfmr",
        page_count=1,
        texts=(
            PdfTextObservation("t0", 1, "SINGLE LINE DIAGRAM", 400.0, 900.0),
            # First stacked transformer: (E) 300KVA 480V-120/208V 3PH-4W
            PdfTextObservation("t1", 1, "(E)", 200.0, 600.0),
            PdfTextObservation("t2", 1, "300KVA", 200.0, 588.0),
            PdfTextObservation("t3", 1, "480V-120/208V", 200.0, 576.0),
            PdfTextObservation("t4", 1, "3PH-4W", 200.0, 564.0),
            # Second stacked transformer: (N) 75KVA 480V-120/208V 3PH-4W
            PdfTextObservation("t5", 1, "(N)", 500.0, 400.0),
            PdfTextObservation("t6", 1, "75KVA", 500.0, 388.0),
            PdfTextObservation("t7", 1, "480V-120/208V", 500.0, 376.0),
            PdfTextObservation("t8", 1, "3PH-4W", 500.0, 364.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    transformers = [e for e in model.electrical_equipment if e.equipment_type == "transformer"]
    assert len(transformers) == 2

    source_texts = [
        [p.attributes.get("source_text") for p in e.provenance if p.attributes]
        for e in transformers
    ]
    assert any("(E) 300KVA 480V-120/208V" in texts and "3PH-4W" in texts for texts in source_texts)
    assert any("(N) 75KVA 480V-120/208V" in texts and "3PH-4W" in texts for texts in source_texts)


def test_tagged_transformer_above_kva_and_ratio_is_not_double_counted() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:tagged-xfmr-with-stacked-ratings",
        page_count=1,
        texts=(
            PdfTextObservation("t1", 1, "XFMR T-1", 200.0, 600.0),
            PdfTextObservation("t2", 1, "75KVA", 200.0, 588.0),
            PdfTextObservation("t3", 1, "480V-120/208V", 200.0, 576.0),
            PdfTextObservation("t4", 1, "3PH-4W", 200.0, 564.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    transformers = [e for e in model.electrical_equipment if e.equipment_type == "transformer"]
    assert len(transformers) == 1
    assert transformers[0].name == "T-1"


def test_standalone_kva_without_stepdown_voltage_ratio_is_not_a_transformer() -> None:
    doc = PdfElectricalDocument(
        source_id="pdf:standalone-kva-only",
        page_count=1,
        texts=(
            PdfTextObservation("t1", 1, "75KVA", 200.0, 588.0),
            PdfTextObservation("t2", 1, "120/208V", 200.0, 576.0),
            PdfTextObservation("t3", 1, "3PH-4W", 200.0, 564.0),
        ),
    )

    model = ElectricalPdfImporter().import_document(doc)
    transformers = [e for e in model.electrical_equipment if e.equipment_type == "transformer"]
    assert transformers == []
