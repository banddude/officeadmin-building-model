"""Independent QA helpers for canonical-model handoff regression tests."""

from .golden import (
    GoldenCase,
    GoldenFixtureError,
    canonical_digest,
    canonical_json,
    iter_entities,
    load_golden_cases,
    load_golden_model,
    validate_golden_case,
    validate_golden_suite,
    validate_lane_model,
    validate_public_fixture_provenance,
)
from .revision_diff import (
    REVISION_DIFF_VERSION,
    QuantityDelta,
    RevisionDiff,
    build_revision_diff,
)
from .confidence_review import (
    ConfidenceReviewManifest,
    ReviewConfig,
    ReviewItem,
    REVIEW_VERSION,
    build_confidence_review,
)
from .review_threshold_policy import (
    THRESHOLD_POLICY_VERSION,
    ResolvedThreshold,
    ThresholdLayer,
    ThresholdPolicy,
)
from .plan_crops import (
    PLAN_CROP_VERSION,
    PlanCropBundle,
    RenderedPlanCrop,
    SkippedPlanCrop,
    render_review_plan_crops,
)
from .schedule_count_crosscheck import (
    ALLOWED_SCHEDULE_KINDS,
    SCHEDULE_COUNT_CROSSCHECK_VERSION,
    crosscheck_schedule_counts,
)
from .takeoff_comparison import (
    compare_counts,
    compare_with_references,
    device_scope_counts,
    reference_disagreements,
    scored_types,
)

__all__ = [
    "THRESHOLD_POLICY_VERSION",
    "ResolvedThreshold",
    "ThresholdLayer",
    "ThresholdPolicy",
    "ConfidenceReviewManifest",
    "GoldenCase",
    "GoldenFixtureError",
    "canonical_digest",
    "canonical_json",
    "compare_counts",
    "compare_with_references",
    "device_scope_counts",
    "iter_entities",
    "load_golden_cases",
    "load_golden_model",
    "PLAN_CROP_VERSION",
    "PlanCropBundle",
    "RenderedPlanCrop",
    "SkippedPlanCrop",
    "render_review_plan_crops",
    "ALLOWED_SCHEDULE_KINDS",
    "SCHEDULE_COUNT_CROSSCHECK_VERSION",
    "crosscheck_schedule_counts",
    "REVIEW_VERSION",
    "REVISION_DIFF_VERSION",
    "RevisionDiff",
    "ReviewConfig",
    "ReviewItem",
    "build_confidence_review",
    "build_revision_diff",
    "reference_disagreements",
    "scored_types",
    "validate_golden_case",
    "validate_golden_suite",
    "validate_lane_model",
    "validate_public_fixture_provenance",
]
