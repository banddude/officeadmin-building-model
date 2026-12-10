"""#241 public tests: bound PDF plan crop rendering for confidence review items."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from pypdf import PdfWriter
import pytest

from oabm.model import BuildingModel, ContractError, ElectricalDevice, Point3, Pose, Provenance
from oabm.qa import (
    PLAN_CROP_VERSION,
    ReviewConfig,
    build_confidence_review,
    render_review_plan_crops,
)

CONFIG = ReviewConfig(confidence_threshold=0.8)


def _synthetic_pdf(path: Path, *, pages: int = 1, width_pt: float = 612.0, height_pt: float = 792.0) -> Path:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=width_pt, height=height_pt)
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def _device(
    entity_id: str,
    *,
    confidence: float,
    provenance: tuple[Provenance, ...],
    x: float = 0.0,
) -> ElectricalDevice:
    return ElectricalDevice(
        id=entity_id,
        device_type="receptacle_duplex",
        pose=Pose(position=Point3(x=x, y=0.0, z=0.4)),
        confidence=confidence,
        provenance=provenance,
    )


def test_render_review_plan_crops_binds_png_crops_to_unsure_entities(tmp_path: Path):
    pdf_path = _synthetic_pdf(tmp_path / "synthetic-plan.pdf", pages=2, width_pt=600.0, height_pt=400.0)
    unsure_dev = _device(
        "device:unsure-1",
        confidence=0.4,
        provenance=(
            Provenance(
                source_kind="pdf",
                source_id="synthetic-plan",
                page=1,
                confidence=0.4,
                attributes={"source_bbox_pt": [100.0, 120.0, 180.0, 170.0]},
            ),
        ),
    )
    unsure_dev_bbox_pt = _device(
        "device:unsure-2",
        confidence=0.35,
        x=1.0,
        provenance=(
            Provenance(
                source_kind="pdf",
                source_id="synthetic-plan",
                page=2,
                confidence=0.35,
                attributes={"bbox_pt": [20.0, 10.0, 60.0, 50.0]},
            ),
        ),
    )
    sure_dev = _device(
        "device:sure-1",
        confidence=0.95,
        x=2.0,
        provenance=(
            Provenance(
                source_kind="pdf",
                source_id="synthetic-plan",
                page=1,
                confidence=0.95,
                attributes={"source_bbox_pt": [300.0, 200.0, 340.0, 240.0]},
            ),
        ),
    )
    model = BuildingModel(
        model_id="model:plan-crops",
        electrical_devices=(unsure_dev, unsure_dev_bbox_pt, sure_dev),
    )

    out_dir = tmp_path / "crops"
    manifest, bundle = render_review_plan_crops(
        model,
        CONFIG,
        pdf_sources={"synthetic-plan": pdf_path},
        output_dir=out_dir,
        dpi=72.0,
        margin_pt=20.0,
    )

    assert bundle.version == PLAN_CROP_VERSION
    assert bundle.skipped == ()
    assert len(bundle.crops) == 2
    cropped_entities = {crop.entity_id for crop in bundle.crops}
    assert cropped_entities == {"device:unsure-1", "device:unsure-2"}

    for crop in bundle.crops:
        file_path = out_dir / crop.relative_path
        assert file_path.is_file()
        assert file_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert crop.width_px > 0 and crop.height_px > 0

    # Verify margin clamping at page edge (y0=10 - margin 20 -> clamped to 0.0)
    crop2 = next(c for c in bundle.crops if c.entity_id == "device:unsure-2")
    assert crop2.crop_bbox_pt == (0.0, 0.0, 80.0, 70.0)
    assert crop2.width_px == 80 and crop2.height_px == 70

    # Verify crops are bound and verified inside the returned ConfidenceReviewManifest
    items_by_entity = {item.entity_ids[0]: item for item in manifest.items if len(item.entity_ids) == 1}
    assert len(items_by_entity["device:unsure-1"].crops) == 1
    assert len(items_by_entity["device:unsure-2"].crops) == 1
    assert items_by_entity["device:unsure-1"].crops[0]["ref_id"] == next(
        c.ref_id for c in bundle.crops if c.entity_id == "device:unsure-1"
    )

    # Stale evidence fails closed if provenance is later edited
    edited_dev = replace(
        unsure_dev,
        provenance=(replace(unsure_dev.provenance[0], page=2),),
    )
    edited_model = replace(model, electrical_devices=(edited_dev, unsure_dev_bbox_pt, sure_dev))
    with pytest.raises(ValueError, match="stale|mismatch|fingerprint|page"):
        build_confidence_review(edited_model, CONFIG, evidence=bundle.evidence)


def test_render_review_plan_crops_fails_closed_with_explicit_skip_reasons(tmp_path: Path):
    pdf_path = _synthetic_pdf(tmp_path / "one-page.pdf", pages=1, width_pt=300.0, height_pt=300.0)
    devs = (
        _device(
            "device:no-bbox",
            confidence=0.3,
            x=0.0,
            provenance=(Provenance(source_kind="pdf", source_id="one-page", page=1, confidence=0.3),),
        ),
        _device(
            "device:bad-bbox",
            confidence=0.3,
            x=1.0,
            provenance=(
                Provenance(
                    source_kind="pdf",
                    source_id="one-page",
                    page=1,
                    confidence=0.3,
                    attributes={"source_bbox_pt": [100.0, 100.0, 50.0, 120.0]},
                ),
            ),
        ),
        _device(
            "device:missing-pdf",
            confidence=0.3,
            x=2.0,
            provenance=(
                Provenance(
                    source_kind="pdf",
                    source_id="other-plan",
                    page=1,
                    confidence=0.3,
                    attributes={"source_bbox_pt": [10.0, 10.0, 50.0, 50.0]},
                ),
            ),
        ),
        _device(
            "device:non-pdf",
            confidence=0.3,
            x=3.0,
            provenance=(Provenance(source_kind="cad", source_id="plan.dxf", page=None, confidence=0.3),),
        ),
        _device(
            "device:page-oob",
            confidence=0.3,
            x=4.0,
            provenance=(
                Provenance(
                    source_kind="pdf",
                    source_id="one-page",
                    page=5,
                    confidence=0.3,
                    attributes={"source_bbox_pt": [10.0, 10.0, 50.0, 50.0]},
                ),
            ),
        ),
    )
    model = BuildingModel(model_id="model:plan-crops-skips", electrical_devices=devs)
    manifest, bundle = render_review_plan_crops(
        model,
        CONFIG,
        pdf_sources={"one-page": pdf_path},
        output_dir=tmp_path / "crops-empty",
    )

    assert bundle.crops == ()
    reasons = {skip.entity_id: skip.reason for skip in bundle.skipped}
    assert reasons == {
        "device:no-bbox": "missing_bbox",
        "device:bad-bbox": "invalid_bbox",
        "device:missing-pdf": "missing_source_pdf",
        "device:non-pdf": "non_pdf_source",
        "device:page-oob": "page_out_of_range",
    }
    assert all(item.crops == () for item in manifest.items)


@pytest.mark.parametrize("kwargs", [{"dpi": 0}, {"dpi": -72}, {"margin_pt": -1.0}])
def test_render_review_plan_crops_rejects_invalid_render_params(tmp_path: Path, kwargs):
    model = BuildingModel(model_id="model:bad-params")
    with pytest.raises(ContractError):
        render_review_plan_crops(model, CONFIG, pdf_sources={}, output_dir=tmp_path, **kwargs)
