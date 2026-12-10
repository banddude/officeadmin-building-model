"""Render bound PDF plan crops for unsure entities on a confidence review (#241).

Every unsure item on the review list needs the crop of the plan it came from so
a reviewer can verify it in seconds without hunting through a full drawing set.
This module renders PNG crops only from explicit PDF provenance records that
carry a valid page and bounding box (`source_bbox_pt` or `bbox_pt` in displayed
bottom-left PDF points), binds each crop to its provenance fingerprint via
:class:`EvidenceReference`, and returns the manifest with verified crops
attached.

Fail-closed rules:
- Never invents coordinates when provenance has no bounding box; records an
  explicit :class:`SkippedPlanCrop` with the reason instead.
- Never guesses a PDF path or page when `source_id` is absent from
  `pdf_sources` or `page` is out of range.
- Keeps crop filenames portable (`relative_path`) so manifests never leak local
  machine paths.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import io
import math
from pathlib import Path
from typing import Any

from oabm.model import BuildingModel, ContractError, Provenance
from oabm.qa.confidence_review import (
    ConfidenceReviewManifest,
    EvidenceReference,
    ReviewConfig,
    _entity_collections,
    build_confidence_review,
    fingerprint_provenance,
)
from oabm.qa.review_threshold_policy import ResolvedThreshold

PLAN_CROP_VERSION = "review-plan-crops-v1"


@dataclass(frozen=True, slots=True)
class RenderedPlanCrop:
    """One rendered PNG crop bound to a canonical entity provenance record."""

    ref_id: str
    entity_id: str
    source_kind: str
    source_id: str
    page: int
    fingerprint: str
    bbox_pt: tuple[float, float, float, float]
    crop_bbox_pt: tuple[float, float, float, float]
    dpi: float
    width_px: int
    height_px: int
    sha256: str
    relative_path: str

    def to_evidence_reference(self) -> EvidenceReference:
        return EvidenceReference(
            ref_id=self.ref_id,
            entity_id=self.entity_id,
            source_kind=self.source_kind,
            source_id=self.source_id,
            page=self.page,
            fingerprint=self.fingerprint,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref_id": self.ref_id,
            "entity_id": self.entity_id,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "page": self.page,
            "fingerprint": self.fingerprint,
            "bbox_pt": list(self.bbox_pt),
            "crop_bbox_pt": list(self.crop_bbox_pt),
            "dpi": self.dpi,
            "width_px": self.width_px,
            "height_px": self.height_px,
            "sha256": self.sha256,
            "relative_path": self.relative_path,
        }


@dataclass(frozen=True, slots=True)
class SkippedPlanCrop:
    """Explicit record for a provenance entry that could not be cropped."""

    entity_id: str
    source_kind: str
    source_id: str
    page: int | None
    fingerprint: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "entity_id": self.entity_id,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "fingerprint": self.fingerprint,
            "reason": self.reason,
        }
        if self.page is not None:
            payload["page"] = self.page
        return payload


@dataclass(frozen=True, slots=True)
class PlanCropBundle:
    """Rendered crops, explicit skips, and bound EvidenceReference records."""

    version: str
    model_id: str
    crops: tuple[RenderedPlanCrop, ...]
    skipped: tuple[SkippedPlanCrop, ...]

    @property
    def evidence(self) -> tuple[EvidenceReference, ...]:
        return tuple(crop.to_evidence_reference() for crop in self.crops)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "model_id": self.model_id,
            "crops": [crop.to_dict() for crop in self.crops],
            "skipped": [skip.to_dict() for skip in self.skipped],
        }


def _extract_bbox_pt(record: Provenance) -> tuple[float, float, float, float] | None | str:
    attrs = record.attributes or {}
    raw = attrs.get("source_bbox_pt")
    if raw is None:
        raw = attrs.get("bbox_pt")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return "invalid_bbox"
    coords: list[float] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "invalid_bbox"
        number = float(value)
        if not math.isfinite(number):
            return "invalid_bbox"
        coords.append(number)
    x0, y0, x1, y1 = coords
    if x1 <= x0 or y1 <= y0:
        return "invalid_bbox"
    return (x0, y0, x1, y1)


def _validate_render_params(dpi: float, margin_pt: float) -> tuple[float, float]:
    if isinstance(dpi, bool) or not isinstance(dpi, (int, float)) or not math.isfinite(dpi) or dpi <= 0:
        raise ContractError("plan crop dpi must be a positive finite number")
    if isinstance(margin_pt, bool) or not isinstance(margin_pt, (int, float)) or not math.isfinite(margin_pt) or margin_pt < 0:
        raise ContractError("plan crop margin_pt must be a finite nonnegative number")
    return float(dpi), float(margin_pt)


def render_review_plan_crops(
    model: BuildingModel,
    config: ReviewConfig | ResolvedThreshold,
    *,
    pdf_sources: Mapping[str, Path | str],
    output_dir: Path | str,
    dpi: float = 150.0,
    margin_pt: float = 36.0,
    panel_schedule_crosschecks: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[ConfidenceReviewManifest, PlanCropBundle]:
    """Render PNG crops for unsure entities and return the bound review manifest.

    Returns ``(manifest, bundle)`` where ``manifest`` has every rendered crop
    attached and verified via :class:`EvidenceReference`.
    """
    dpi_val, margin_val = _validate_render_params(dpi, margin_pt)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    initial_manifest = build_confidence_review(
        model,
        config,
        panel_schedule_crosschecks=panel_schedule_crosschecks,
    )
    flagged_entity_ids = sorted(
        {entity_id for item in initial_manifest.items for entity_id in item.entity_ids}
    )

    provenance_by_entity: dict[str, tuple[Provenance, ...]] = {}
    for entities in _entity_collections(model).values():
        for entity in entities:
            provenance_by_entity[entity.id] = tuple(entity.provenance)

    normalized_sources = {str(k): Path(v) for k, v in pdf_sources.items()}
    opened_docs: dict[str, Any] = {}
    crops: list[RenderedPlanCrop] = []
    skipped: list[SkippedPlanCrop] = []
    seen_ref_ids: set[str] = set()

    try:
        pdfium = None
        for entity_id in flagged_entity_ids:
            records = provenance_by_entity.get(entity_id, ())
            for record in records:
                fp = fingerprint_provenance(record, entity_id=entity_id)
                if record.source_kind != "pdf":
                    skipped.append(SkippedPlanCrop(
                        entity_id=entity_id,
                        source_kind=record.source_kind,
                        source_id=record.source_id,
                        page=record.page,
                        fingerprint=fp,
                        reason="non_pdf_source",
                    ))
                    continue
                if record.page is None:
                    skipped.append(SkippedPlanCrop(
                        entity_id=entity_id,
                        source_kind=record.source_kind,
                        source_id=record.source_id,
                        page=None,
                        fingerprint=fp,
                        reason="missing_page",
                    ))
                    continue
                source_path = normalized_sources.get(record.source_id)
                if source_path is None or not source_path.is_file():
                    skipped.append(SkippedPlanCrop(
                        entity_id=entity_id,
                        source_kind=record.source_kind,
                        source_id=record.source_id,
                        page=record.page,
                        fingerprint=fp,
                        reason="missing_source_pdf",
                    ))
                    continue
                bbox = _extract_bbox_pt(record)
                if bbox is None:
                    skipped.append(SkippedPlanCrop(
                        entity_id=entity_id,
                        source_kind=record.source_kind,
                        source_id=record.source_id,
                        page=record.page,
                        fingerprint=fp,
                        reason="missing_bbox",
                    ))
                    continue
                if bbox == "invalid_bbox":
                    skipped.append(SkippedPlanCrop(
                        entity_id=entity_id,
                        source_kind=record.source_kind,
                        source_id=record.source_id,
                        page=record.page,
                        fingerprint=fp,
                        reason="invalid_bbox",
                    ))
                    continue

                if pdfium is None:
                    import pypdfium2 as pdfium  # type: ignore[no-redef]

                doc = opened_docs.get(record.source_id)
                if doc is None:
                    doc = pdfium.PdfDocument(str(source_path))
                    opened_docs[record.source_id] = doc

                if record.page < 1 or record.page > len(doc):
                    skipped.append(SkippedPlanCrop(
                        entity_id=entity_id,
                        source_kind=record.source_kind,
                        source_id=record.source_id,
                        page=record.page,
                        fingerprint=fp,
                        reason="page_out_of_range",
                    ))
                    continue

                ref_id = f"crop:{entity_id}:p{record.page}:{fp[:12]}"
                if ref_id in seen_ref_ids:
                    continue
                seen_ref_ids.add(ref_id)

                page_obj = doc[record.page - 1]
                page_w_pt, page_h_pt = page_obj.get_size()
                x0, y0, x1, y1 = bbox
                cx0 = max(0.0, min(page_w_pt, x0 - margin_val))
                cy0 = max(0.0, min(page_h_pt, y0 - margin_val))
                cx1 = max(0.0, min(page_w_pt, x1 + margin_val))
                cy1 = max(0.0, min(page_h_pt, y1 + margin_val))
                if cx1 <= cx0 or cy1 <= cy0:
                    skipped.append(SkippedPlanCrop(
                        entity_id=entity_id,
                        source_kind=record.source_kind,
                        source_id=record.source_id,
                        page=record.page,
                        fingerprint=fp,
                        reason="bbox_outside_page",
                    ))
                    continue

                bitmap = page_obj.render(
                    scale=dpi_val / 72.0,
                    crop=(cx0, cy0, page_w_pt - cx1, page_h_pt - cy1),
                )
                image = bitmap.to_pil()
                buf = io.BytesIO()
                image.save(buf, format="PNG")
                png_bytes = buf.getvalue()
                digest = hashlib.sha256(png_bytes).hexdigest()
                filename = f"crop_p{record.page}_{fp[:16]}.png"
                (out_dir / filename).write_bytes(png_bytes)

                crops.append(RenderedPlanCrop(
                    ref_id=ref_id,
                    entity_id=entity_id,
                    source_kind=record.source_kind,
                    source_id=record.source_id,
                    page=record.page,
                    fingerprint=fp,
                    bbox_pt=bbox,
                    crop_bbox_pt=(round(cx0, 4), round(cy0, 4), round(cx1, 4), round(cy1, 4)),
                    dpi=dpi_val,
                    width_px=image.width,
                    height_px=image.height,
                    sha256=digest,
                    relative_path=filename,
                ))
    finally:
        for doc in opened_docs.values():
            try:
                doc.close()
            except Exception:
                pass

    crops.sort(key=lambda item: item.ref_id)
    skipped.sort(key=lambda item: (item.entity_id, item.fingerprint, item.reason))
    bundle = PlanCropBundle(
        version=PLAN_CROP_VERSION,
        model_id=model.model_id,
        crops=tuple(crops),
        skipped=tuple(skipped),
    )
    bound_manifest = build_confidence_review(
        model,
        config,
        evidence=bundle.evidence,
        panel_schedule_crosschecks=panel_schedule_crosschecks,
    )
    return bound_manifest, bundle
