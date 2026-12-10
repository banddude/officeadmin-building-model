"""#241 public tests: 3D GLB highlight adapter for unsure confidence-review items."""
from __future__ import annotations

from pathlib import Path
import pytest

from oabm.exports import (
    build_confidence_highlight_glb_options,
    export_confidence_highlighted_glb,
)
from oabm.exports.review_bundle import build_review_bundle
from oabm.model import BuildingModel, ContractError, ElectricalDevice, Level, Point3, Pose, Provenance
from oabm.qa import ReviewConfig, build_confidence_review

CONFIG = ReviewConfig(confidence_threshold=0.8)


def _device(entity_id: str, kind: str, x: float, confidence: float) -> ElectricalDevice:
    return ElectricalDevice(
        id=entity_id,
        device_type=kind,
        pose=Pose(position=Point3(x=x, y=0.0, z=0.4)),
        confidence=confidence,
        provenance=(
            Provenance(
                source_kind="pdf",
                source_id="synthetic-plan",
                page=1,
                confidence=confidence,
            ),
        ),
    )


def test_export_confidence_highlighted_glb_emphasizes_unsure_and_dims_confident(tmp_path: Path):
    sure_level = Level(
        id="level:1",
        name="L1",
        elevation_m=0.0,
        confidence=0.95,
        provenance=(Provenance(source_kind="pdf", source_id="synthetic-plan", page=1, confidence=0.95),),
    )
    model = BuildingModel(
        model_id="model:3d-highlight",
        schema_version="1.3.0",
        levels=(sure_level,),
        electrical_devices=(
            _device("device:sure-1", "switch", 0.0, 0.95),
            _device("device:unsure-1", "receptacle_duplex", 1.5, 0.4),
        ),
    )

    glb_path = tmp_path / "highlighted.glb"
    out_path, manifest, gltf_options = export_confidence_highlighted_glb(
        model, glb_path, config=CONFIG
    )

    assert out_path == glb_path
    glb_bytes = glb_path.read_bytes()
    assert glb_bytes.startswith(b"glTF")
    assert gltf_options["emphasized_ids"] == ("device:unsure-1",)
    # Confident level and confident device are dimmed; level's plain unmeasured_entities
    # warning must NOT put level:1 in emphasized_ids.
    assert set(gltf_options["dimmed_ids"]) == {"device:sure-1", "level:1"}

    # Verify the exported GLB and options bind cleanly into build_review_bundle
    bundle = build_review_bundle(
        model,
        model_reference="model.json",
        glb_bytes=glb_bytes,
        glb_reference="highlighted.glb",
        confidence_manifest=manifest,
        confidence_reference="confidence.json",
        source_references={("pdf", "synthetic-plan"): "synthetic-plan.pdf"},
        source_reference_mapping_reference="sources.json",
        glb_options=gltf_options,
    )
    assert bundle.to_dict()["version"]


def test_clean_model_dims_nothing_in_3d(tmp_path: Path):
    model = BuildingModel(
        model_id="model:3d-clean",
        electrical_devices=(_device("device:sure-only", "switch", 0.0, 0.95),),
    )
    manifest = build_confidence_review(model, CONFIG)
    options = build_confidence_highlight_glb_options(model, manifest)
    assert options["emphasized_ids"] == ()
    assert options["dimmed_ids"] == ()


def test_mismatched_manifest_or_bad_params_fail_closed():
    model_a = BuildingModel(model_id="model:a")
    model_b = BuildingModel(model_id="model:b")
    manifest_b = build_confidence_review(model_b, CONFIG)
    with pytest.raises(ContractError, match="model_id"):
        build_confidence_highlight_glb_options(model_a, manifest_b)
    manifest_a = build_confidence_review(model_a, CONFIG)
    with pytest.raises(ContractError, match="dimmed_alpha"):
        build_confidence_highlight_glb_options(model_a, manifest_a, dimmed_alpha=1.5)
