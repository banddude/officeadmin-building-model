"""Reconcile field updates back into a model and regenerate outputs (Closes #238).

Applies site-recorded deltas, triages closeout logs, rebuilds schedules and
material takeoffs, and prepares the baseline-versus-updated diff handoff.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from oabm.model import BuildingModel
from oabm.qa.revision_diff import RevisionDiff, build_revision_diff
from oabm.quantities import TakeoffReport, extract_quantities
from oabm.reports.asbuilt_approval_log import (
    AsBuiltApprovalRegister,
    FieldRedlineRecord,
    build_asbuilt_approval_register,
)
from oabm.reports.asbuilt_deltas import AsBuiltApplyResult, FieldDelta, apply_asbuilt_deltas
from oabm.reports.panel_schedules import PanelScheduleReport, generate_panel_schedule_report
from oabm.reports.revision_pricing import prepare_revision_pricing

__all__ = [
    "AsBuiltReconciliation",
    "reconcile_asbuilt_model",
]


@dataclass(frozen=True)
class AsBuiltReconciliation:
    """Complete as-built reconciliation result from field deltas to regenerated outputs."""

    apply_result: AsBuiltApplyResult
    approval_register: AsBuiltApprovalRegister
    asbuilt_panel_schedules: PanelScheduleReport
    asbuilt_quantities: TakeoffReport
    design_vs_asbuilt_diff: RevisionDiff
    pricing_handoff: dict[str, Any]

    @property
    def asbuilt_model(self) -> BuildingModel:
        return self.apply_result.asbuilt_model

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_model_id": self.apply_result.base_model_id,
            "asbuilt_model_id": self.asbuilt_model.model_id,
            "applied_delta_count": len(self.apply_result.applied),
            "unmatched_delta_count": len(self.apply_result.unmatched_delta_ids),
            "approval_register": self.approval_register.to_dict(),
            "panel_count": len(self.asbuilt_panel_schedules.panels),
            "quantity_item_count": len(self.asbuilt_quantities.items),
            "diff_summary": {
                "added": self.design_vs_asbuilt_diff.added_count,
                "removed": self.design_vs_asbuilt_diff.removed_count,
                "changed": self.design_vs_asbuilt_diff.changed_count,
            },
            "pricing_handoff": self.pricing_handoff,
        }

    def to_markdown(self) -> str:
        return "\n".join([
            f"# As-Built Model Reconciliation ({self.apply_result.base_model_id})",
            f"- Field deltas applied: `{len(self.apply_result.applied)}` (unmatched: `{len(self.apply_result.unmatched_delta_ids)}`)",
            f"- Closeout approval ready: `{self.approval_register.ready_for_closeout}` (review required: `{self.approval_register.review_required_count}`)",
            f"- Regenerated outputs: `{len(self.asbuilt_panel_schedules.panels)}` panel schedule(s), `{len(self.asbuilt_quantities.items)}` material quantity line(s)",
            f"- Design vs. As-Built diff: `+{self.design_vs_asbuilt_diff.added_count}` / `-{self.design_vs_asbuilt_diff.removed_count}` / `~{self.design_vs_asbuilt_diff.changed_count}`",
        ])


def reconcile_asbuilt_model(
    design_model: BuildingModel,
    deltas: Sequence[FieldDelta],
    *,
    redlines: Sequence[FieldRedlineRecord] = (),
    auto_accept_tolerance_m: float = 0.30,
) -> AsBuiltReconciliation:
    """Apply field deltas, triage redlines, regenerate outputs, and diff against design."""
    apply_res = apply_asbuilt_deltas(
        design_model,
        deltas,
        asbuilt_model_id=design_model.model_id,
    )
    approval = build_asbuilt_approval_register(
        redlines,
        auto_accept_tolerance_m=auto_accept_tolerance_m,
    )
    asbuilt = apply_res.asbuilt_model
    schedules = generate_panel_schedule_report(asbuilt)
    quantities = extract_quantities(asbuilt)
    diff = build_revision_diff(design_model, asbuilt)
    handoff = prepare_revision_pricing(design_model, asbuilt)

    return AsBuiltReconciliation(
        apply_result=apply_res,
        approval_register=approval,
        asbuilt_panel_schedules=schedules,
        asbuilt_quantities=quantities,
        design_vs_asbuilt_diff=diff,
        pricing_handoff=handoff,
    )
