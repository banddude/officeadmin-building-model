# Price at risk

`oabm.reports.price_at_risk.prepare_price_at_risk(model, config=ReviewConfig(...))`
runs the real takeoff and the [confidence review](confidence-review.md) on one
normalized canonical snapshot and returns a bound inventory of takeoff lines.
Each line has a stable `line_id` (keyed on the same fields the takeoff
aggregates by, including design, geometry and placement status), a content
SHA-256, its quantity as an exact rational string (for example `3/2`), and its
review exposure: `at_risk`, `risk_reasons`, the review-listed entities behind
it, and the review item ids that name them.

`price_takeoff_at_risk(model, config=..., request=..., strict=...)` accepts a
request with keys `version` (takeoff-price-at-risk-v1), `binding` (copied from
the inventory), `currency` (one explicit uppercase three-letter code) and
`entries`. For each line a caller supplies either:

- line_id, line_sha256, disposition: price, exact unit, unit_price_cents
  (nonnegative integer), rate_reference and rate_revision; or
- line_id, line_sha256, disposition: exclude, nonempty reason.

The report gives the priced total, the priced amount on at-risk lines, the
priced amount on lines not at risk, and the exact at-risk share of the priced
total as a reduced fraction (null when the priced total is zero). It also lists every
at-risk line, the priced at-risk lines (even when their amount is zero),
unpriced and excluded at-risk lines, review items that name no entity
(model-wide warnings), and review items whose entities contribute to no
takeoff line, so a zero at-risk amount never hides open uncertainty.
`bid_complete` is always false.

Rules:

- The review threshold is always an explicit `ReviewConfig`; the binding
  carries it, so a request prepared at another threshold is refused.
- A line is at risk when any contributing entity is on the review list, when
  a linked shaping or selection entity carries a review finding beyond a plain
  `unmeasured_entities` notice (its level or host, its owned or connected
  ports and circuits, a support assembly/interfaces/selection outcome, a
  fitting selection/interfaces/outcome, or a resolved or unresolved raceway,
  box, fitting, or support selection outcome), or when the line's own confidence or any of its provenance
  records is below the threshold or it has no provenance. The whole line
  amount counts; it is never prorated.
- A line of confident, inferred-only entities is not at risk; the review list
  (#273) does not flag derivation alone.
- The binding hashes the normalized model JSON, so reordering a collection
  changes it and a prepared request must be prepared again.
- Amounts use exact rational arithmetic with one half-away-from-zero rounding
  per line, bounded to signed 64-bit integer cents.
- Unknown or duplicate lines, conflicting units, stale bindings and unknown
  fields refuse the request. Strict mode refuses unpriced lines.
- `validate_price_at_risk` recomputes a saved report from the current model,
  config and request.

This is an opt-in calculation boundary for #241. It does not price labor,
demolition, tax, markup or unmeasured scope, does not verify rates, and is not
an OfficeAdmin bid writer or an engineering approval. Models with physical
routes or populated building assemblies are refused, as the default confidence
review refuses them. Private plans, rates and output must stay outside public
fixtures and artifacts.
