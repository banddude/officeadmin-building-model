# Editable confidence-review thresholds

Issue #241 asks that the "unsure" threshold be editable like other rules
(#229). `oabm.qa.ThresholdPolicy` is that input contract. It reads a strict
JSON document (`kind: confidence_review_threshold_policy`, version `1.0.0`)
with one `company` layer and optional `job` layers keyed by `job_id`, and
resolves it to the existing `ReviewConfig`.

```json
{
  "kind": "confidence_review_threshold_policy",
  "version": "1.0.0",
  "policy_id": "company-review-policy",
  "layers": [
    {"layer": "company", "confidence_threshold": 0.8,
     "actor_id": "owner", "explanation": "Company baseline."},
    {"layer": "job", "job_id": "hospital-ti", "confidence_threshold": 0.95,
     "actor_id": "pm", "explanation": "Review more on this job."}
  ]
}
```

`policy.resolve(job_id)` returns the job's layer when one exists and the
company baseline otherwise, together with the layer that supplied it, so a
report can say where its threshold came from.

Fail-closed rules: there is no default threshold; exactly one company layer;
job ids are unique; a job may only raise the threshold, never lower it, so a
job can never make guesses read as confident; unknown keys, wrong kinds or
versions, booleans, out-of-range and non-finite numbers, and duplicate JSON
keys are rejected.

#241 stays open for importer self-checks, crops, 3D presentation and
OfficeAdmin editing. #229 stays open for the full rules editor.
