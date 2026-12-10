"""Tests for 3D GLB revision-diff highlighting (#235)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from oabm.exports import (
    build_revision_highlight_glb_options,
    export_revision_highlighted_glb,
)
from oabm.model import (
    BuildingModel,
    ContractError,
    ElectricalDevice,
    Point3,
    Pose,
    Provenance,
)
from oabm.qa.revision_diff import build_revision_diff

ROOT = Path(__file__).resolve().parents[1]


def _routed_garage() -> BuildingModel:
    return BuildingModel.load(ROOT / "fixtures" / "model" / "v1" / "garage-route.json")


def _new_device(identity: str, x: float) -> ElectricalDevice:
    return ElectricalDevice(
        id=identity,
        device_type="receptacle_duplex",
        pose=Pose(position=Point3(x=x, y=0.2, z=0.45)),
        confidence=0.95,
        provenance=(
            Provenance(
                source_kind="pdf",
                source_id="synthetic-rev2",
                page=1,
                confidence=0.95,
            ),
        ),
    )


def test_unchanged_revision_dims_nothing(tmp_path: Path) -> None:
    base = _routed_garage()
    out, diff, opts = export_revision_highlighted_glb(
        base,
        base,
        tmp_path / "unchanged.glb",
    )
    assert out.exists() and out.stat().st_size > 0
    assert diff.added_count == 0
    assert diff.removed_count == 0
    assert diff.changed_count == 0
    assert opts["emphasized_ids"] == ()
    assert opts["dimmed_ids"] == ()


def test_target_snapshot_highlights_added_and_changed_and_dims_unchanged(
    tmp_path: Path,
) -> None:
    base = _routed_garage()
    moved_evse = replace(
        base.electrical_devices[0],
        pose=Pose(position=Point3(x=1.25, y=0.2, z=1.2)),
    )
    added_rec = _new_device("device:rev2-receptacle", x=2.5)
    target = replace(base, electrical_devices=(moved_evse, added_rec))

    out, diff, opts = export_revision_highlighted_glb(
        base,
        target,
        tmp_path / "target_rev.glb",
    )
    assert out.exists() and out.stat().st_size > 0
    assert diff.added_count == 1
    assert diff.changed_count == 1
    assert opts["emphasized_ids"] == ("device:evse", "device:rev2-receptacle")
    assert "equip:panel" in opts["dimmed_ids"]
    assert "device:evse" not in opts["dimmed_ids"]

    added_only = build_revision_highlight_glb_options(
        target,
        diff,
        snapshot="target",
        change_kinds=("added",),
    )
    assert added_only["emphasized_ids"] == ("device:rev2-receptacle",)
    assert "device:evse" in added_only["dimmed_ids"]


def test_base_snapshot_highlights_removed_entities(tmp_path: Path) -> None:
    base = _routed_garage()
    extra = _new_device("device:removed-receptacle", x=3.0)
    base_with_extra = replace(base, electrical_devices=(*base.electrical_devices, extra))

    out, diff, opts = export_revision_highlighted_glb(
        base_with_extra,
        base,
        tmp_path / "base_removed.glb",
        snapshot="base",
        change_kinds=("removed",),
    )
    assert out.exists() and out.stat().st_size > 0
    assert diff.removed_count == 1
    assert opts["emphasized_ids"] == ("device:removed-receptacle",)
    assert "device:evse" in opts["dimmed_ids"]


def test_mismatched_model_and_invalid_options_fail_closed() -> None:
    base = _routed_garage()
    diff = build_revision_diff(base, base)
    other = replace(base, model_id="model:other")

    with pytest.raises(ContractError, match="target_model_id"):
        build_revision_highlight_glb_options(other, diff, snapshot="target")
    with pytest.raises(ContractError, match="snapshot"):
        build_revision_highlight_glb_options(base, diff, snapshot="unknown")
    with pytest.raises(ContractError, match="change_kinds"):
        build_revision_highlight_glb_options(
            base, diff, snapshot="target", change_kinds=("removed",)
        )
    with pytest.raises(ContractError, match="dimmed_alpha"):
        build_revision_highlight_glb_options(base, diff, dimmed_alpha=1.5)
