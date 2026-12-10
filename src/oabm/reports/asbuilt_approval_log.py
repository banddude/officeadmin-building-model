"""Field as-built deviation triage and closeout approval register.

Classifies field redlines against design tolerance thresholds (auto-accepted
minor shifts vs. review-required relocations or equipment substitutions) and
produces a structured closeout register for model reconciliation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class FieldRedlineRecord:
    """One field-reported deviation from the design model."""

    redline_id: str
    entity_id: str
    change_kind: str  # "relocate" | "substitute" | "add" | "omit"
    displacement_m: float = 0.0
    field_note: str = ""
    reported_by: str = ""
    approved_by: str | None = None


@dataclass(frozen=True)
class TriagedRedline:
    redline_id: str
    entity_id: str
    change_kind: str
    displacement_m: float
    disposition: str  # "auto_accepted" | "approved" | "review_required"
    reason: str


@dataclass(frozen=True)
class AsBuiltApprovalRegister:
    total_redlines: int
    auto_accepted_count: int
    approved_count: int
    review_required_count: int
    ready_for_closeout: bool
    entries: tuple[TriagedRedline, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_redlines": self.total_redlines,
            "auto_accepted_count": self.auto_accepted_count,
            "approved_count": self.approved_count,
            "review_required_count": self.review_required_count,
            "ready_for_closeout": self.ready_for_closeout,
            "entries": [
                {
                    "redline_id": e.redline_id,
                    "entity_id": e.entity_id,
                    "change_kind": e.change_kind,
                    "displacement_m": round(e.displacement_m, 3),
                    "disposition": e.disposition,
                    "reason": e.reason,
                }
                for e in self.entries
            ],
        }


def build_asbuilt_approval_register(
    redlines: Sequence[FieldRedlineRecord],
    *,
    auto_accept_tolerance_m: float = 0.30,
) -> AsBuiltApprovalRegister:
    """Triage field redlines into auto-accepted, approved, or review-required."""
    entries: list[TriagedRedline] = []
    auto_n = appr_n = rev_n = 0

    for rec in sorted(redlines, key=lambda r: r.redline_id):
        kind = rec.change_kind.strip().lower()
        if rec.approved_by and rec.approved_by.strip():
            disp = "approved"
            reason = f"signed off by {rec.approved_by.strip()}"
            appr_n += 1
        elif kind == "relocate" and rec.displacement_m <= auto_accept_tolerance_m:
            disp = "auto_accepted"
            reason = f"shift {rec.displacement_m:.2f}m within {auto_accept_tolerance_m:.2f}m field tolerance"
            auto_n += 1
        else:
            disp = "review_required"
            reason = (
                f"shift {rec.displacement_m:.2f}m exceeds {auto_accept_tolerance_m:.2f}m tolerance"
                if kind == "relocate"
                else f"{kind} requires formal sign-off before closeout"
            )
            rev_n += 1

        entries.append(
            TriagedRedline(
                redline_id=rec.redline_id,
                entity_id=rec.entity_id,
                change_kind=kind,
                displacement_m=rec.displacement_m,
                disposition=disp,
                reason=reason,
            )
        )

    return AsBuiltApprovalRegister(
        total_redlines=len(entries),
        auto_accepted_count=auto_n,
        approved_count=appr_n,
        review_required_count=rev_n,
        ready_for_closeout=(rev_n == 0),
        entries=tuple(entries),
    )
