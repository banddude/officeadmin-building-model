# Guided scan registration candidate

`oabm.importers.scan_registration.fit_guided_scan_registration(model,
source_path=..., request=...)` provides a bounded offline algorithm for the
guided landmark fallback in #335 and #239. It consumes the actual canonical
model and hashes the source file descriptor. The caller identifies distinct
source/project frames and explicitly normalizes the source to right-handed
metre +Z-up coordinates before supplying corresponding points.

The request uses version guided-scan-registration-v1, source and target
bindings, explicit thresholds, and separate fit/holdout correspondence arrays.
Each array contains at least three independently identified, non-collinear
pairs. Both source and target IDs must be unique across both arrays. The full
set must have meaningful third-axis spread to disambiguate orientation; purely
planar data is insufficient for this conservative slice. A named 128-point
resource bound refuses excessive input without truncation. All geometric
acceptance thresholds are caller-supplied. See the synthetic tests for the
complete request shape.

The proper rigid Kabsch fit uses only fit landmarks, no scale or reflection.
Pair-distance disagreement, spatial conditioning, holdout residuals, up-axis
deviation and transform round trips are checked against explicit tolerances.
The report preserves individual fit and holdout residuals and a metric forward
and inverse transform only if every check passes. A failed fit returns explicit
reason codes and no usable transform. Saved reports must be recomputed against
current source bytes, model revision, request and thresholds. No path, artifact
or caller is authenticated by a digest.

This is a candidate passing supplied landmark checks, not verified physical
alignment, tracking, world-map relocalization, scan coverage, model fusion,
or merge authorization. No checkpoint, native AR UI or model revision is
modified. The actual field workflow and on-device acceptance stay open.
