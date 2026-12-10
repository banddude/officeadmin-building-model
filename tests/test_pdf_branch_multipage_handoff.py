"""Selected original PDF pages require their own bound wall handoff."""
from dataclasses import replace

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from oabm.importers.pdf_architecture import source_wall_evidence
from oabm.importers.pdf_electrical import ElectricalPdfImporter, import_document
from oabm.importers.pdf_electrical.importer import ElectricalPdfError
from oabm.importers.pdf_wall_evidence import WallEvidenceHandoffError
from test_pdf_branch_geometry import inputs, sheet
from test_pdf_branch_ownership import LEGEND


def source(tmp_path, *, wall=False):
    first = sheet(tmp_path / "first.pdf", length=80, extra=LEGEND)
    second = sheet(tmp_path / "second.pdf", length=350 if wall else 80,
                   wall=wall, extra=LEGEND)
    writer = PdfWriter()
    writer.add_page(PdfReader(first).pages[0])
    page = writer.add_page(PdfReader(second).pages[0])
    stream = DecodedStreamObject()
    stream.set_data(page.get_contents().get_data().replace(b"LP", b"LQ").replace(b"EVSE-1", b"EVSE-2"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    path = tmp_path / "combined.pdf"
    writer.write(path)
    assert not path.with_suffix(".expected.json").exists()
    doc, arch, first_evidence, _, _ = inputs(path)
    second_evidence = source_wall_evidence(
        arch, page_number=2, confidence=.9, meters_per_point=.0254 * 96 / 72
    )
    return doc, arch, {1: first_evidence, 2: second_evidence}


def load_names(model):
    owners = {port.id: port.owner_id for port in model.ports}
    devices = {device.id: device.name for device in model.electrical_devices}
    return {devices[owners[port_id]] for circuit in model.circuits
            for port_id in circuit.load_port_ids}


def test_single_page_handoff_cannot_authorize_second_page(tmp_path):
    doc, arch, walls = source(tmp_path)
    model = ElectricalPdfImporter().import_document(
        doc, wall_evidence=walls[1], architecture_document=arch
    )
    assert {device.name for device in model.electrical_devices} == {"EVSE-1", "EVSE-2"}
    assert load_names(model) == {"EVSE-1"}
    lane = model.attributes["pdf_electrical"]
    assert lane["branch_wall_evidence_missing_pages"] == [2]
    assert any(row.get("page") == 2 and row.get("reason_code") == "branch_wall_evidence_missing"
               for row in lane["unresolved_circuits"])


def test_two_handoffs_allow_two_independently_owned_runs(tmp_path):
    doc, arch, walls = source(tmp_path)
    assert not walls[1].chains and not walls[2].chains
    model = import_document(doc, wall_evidence_by_page=walls, architecture_document=arch)
    assert load_names(model) == {"EVSE-1", "EVSE-2"}
    assert len(model.circuits) == 2
    lane = model.attributes["pdf_electrical"]
    assert lane["branch_wall_evidence_missing_pages"] == []
    assert [row["page"] for row in lane["branch_wall_evidence_by_page"]] == [1, 2]
    assert {(row["page"], row["architecture_evidence_status"])
            for row in lane["branch_geometry_checks"]} == {(1, "supplied_empty"), (2, "supplied_empty")}
    replay = import_document(doc, wall_evidence_by_page={2: walls[2], 1: walls[1]},
                             architecture_document=arch)
    assert replay.to_json() == model.to_json()


def test_second_page_classified_wall_cannot_be_ignored(tmp_path):
    doc, arch, walls = source(tmp_path, wall=True)
    assert not walls[1].chains and walls[2].chains
    model = import_document(doc, wall_evidence_by_page=walls, architecture_document=arch)
    assert load_names(model) == {"EVSE-1"}
    lane = model.attributes["pdf_electrical"]
    assert any(row.get("page") == 2 and row.get("reason_code") == "enters_classified_wall_chain"
               for row in lane["branch_geometry_checks"])


@pytest.mark.parametrize("case", ["missing", "extra", "wrong_key", "bool_key", "mixed", "no_arch", "stale"])
def test_page_handoffs_require_exact_selected_page_binding(tmp_path, case):
    doc, arch, walls = source(tmp_path)
    args = {"architecture_document": arch, "wall_evidence_by_page": walls}
    if case == "missing":
        args["wall_evidence_by_page"] = {1: walls[1]}
    elif case == "extra":
        args["selected_pages"] = [1]
    elif case == "wrong_key":
        args["wall_evidence_by_page"] = {1: walls[2], 2: walls[1]}
    elif case == "bool_key":
        args["wall_evidence_by_page"] = {True: walls[1], 2: walls[2]}
    elif case == "mixed":
        args["wall_evidence"] = walls[1]
    elif case == "no_arch":
        args["architecture_document"] = None
    else:
        args["wall_evidence_by_page"] = {1: walls[1], 2: replace(walls[2], content_sha256="a"*64)}
    with pytest.raises((ElectricalPdfError, WallEvidenceHandoffError)):
        import_document(doc, **args)


def test_selected_original_page_two_uses_only_its_evidence(tmp_path):
    doc, arch, walls = source(tmp_path)
    model = import_document(
        doc, selected_pages=[2], excluded_page_reasons={1: "independently excluded"},
        wall_evidence_by_page={2: walls[2]}, architecture_document=arch
    )
    assert load_names(model) == {"EVSE-2"}
    assert model.attributes["pdf_electrical"]["branch_wall_evidence_missing_pages"] == []
