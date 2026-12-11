"""Combined demo, note-tag classifier, and tie-in feasibility report (#231)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

from oabm.electrical.tiein_feasibility import (
    ExistingPanelState,
    ProposedTieInLoad,
    TieInFeasibilityReport,
    evaluate_panel_tiein,
)
from oabm.model import BuildingModel
from oabm.reports.demo_tiein_summary import (
    DemoTieInSummary,
    derive_demo_tiein_summary,
)

_TAG_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("demo", re.compile(r"\(D\)|\b(DEMO|DEMOLISH|REMOVE|REMOVED|SAFE[\s-]?OFF)\b", re.I)),
    ("relocate", re.compile(r"\(R\)|\b(RELOCATE|RELOCATED|SHIFT)\b", re.I)),
    ("existing_to_remain", re.compile(r"\(E\)|\b(EXISTING|ETR|REUSE|RELABEL)\b", re.I)),
    ("new", re.compile(r"\(N\)|\b(NEW|INSTALL|PROVIDE|FURNISH)\b", re.I)),
)


def classify_callout_tag(callout: str, *, silent_default: str = "new") -> str:
    """Map a callout string to demo, relocate, existing_to_remain, or new."""
    for status, pattern in _TAG_PATTERNS:
        if pattern.search(callout or ""):
            return status
    return silent_default


@dataclass(frozen=True)
class RetroScopeBundle:
    """Combined retrofit demo and tie-in feasibility output."""

    model_id: str
    demo_tiein: DemoTieInSummary
    tiein_checks: tuple[TieInFeasibilityReport, ...]
    classified_callouts: tuple[tuple[str, str], ...]
    blocking_tiein_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "demo_tiein": self.demo_tiein.to_dict(),
            "tiein_checks": [c.__dict__ for c in self.tiein_checks],
            "classified_callouts": [
                {"callout": txt, "status": st} for txt, st in self.classified_callouts
            ],
            "blocking_tiein_count": self.blocking_tiein_count,
        }


def build_retro_scope_bundle(
    model: BuildingModel,
    *,
    callouts: Sequence[str] = (),
    tiein_requests: Sequence[tuple[ExistingPanelState, Sequence[ProposedTieInLoad]]] = (),
    silent_default: str = "new",
) -> RetroScopeBundle:
    """Combine demo summary, callout tag classification, and tie-in capacity checks."""
    demo_summary = derive_demo_tiein_summary(model, default_when_silent=silent_default)
    tiein_reports = tuple(evaluate_panel_tiein(p, loads) for p, loads in tiein_requests)
    tagged = tuple((c, classify_callout_tag(c, silent_default=silent_default)) for c in callouts)
    blocking = sum(1 for r in tiein_reports if not r.feasible)
    return RetroScopeBundle(
        model_id=model.model_id,
        demo_tiein=demo_summary,
        tiein_checks=tiein_reports,
        classified_callouts=tagged,
        blocking_tiein_count=blocking,
    )
