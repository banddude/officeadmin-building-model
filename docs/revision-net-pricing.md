# Explicit net revision pricing

`oabm.reports.revision_pricing.prepare_revision_pricing(before, after)` uses
the existing canonical revision engine and returns a bound inventory of actual
net quantity deltas. Each delta has a content SHA-256, signed rational quantity
(the decimal spelling of the canonical measured scalar), and direction.
Snapshot hashes bind exact normalized canonical JSON; a metadata-only change
also invalidates the request.

`price_revision_net_quantities(before, after, request=..., strict=...)` accepts
a request with keys `version` (revision-net-pricing-v1), `binding` (copied from
the inventory), `currency` (one explicit uppercase three-letter code) and
`entries`. For each delta, a caller supplies either:

- delta_id, delta_sha256, disposition: price, exact unit, direction,
  unit_price_cents (nonnegative integer), rate_reference and rate_revision; or
- delta_id, delta_sha256, disposition: exclude, nonempty reason.

No defaults or rates are stored. Addition and credit rates may differ because
each signed delta receives its own explicit decision. Unlisted deltas remain
unresolved; strict mode refuses them. Exclusions have null amounts, not
invented zero costs. The priced subtotal covers only explicit priced decisions;
the report never claims a complete change order. Amounts use exact rational
arithmetic with one half-away-from-zero rounding per line, and integer cents
are bounded to the signed 64-bit range. Unknown identities, duplicate decisions,
changed bindings and conflicting units/directions refuse the request.

Canonical changes that do not change net measured quantity remain in the object
change register (for example a relocated device). Gross replacement, labor,
demolition, alternate scope, procurement, tax, markup and double counting
across different measurement bases require separate review. No price is inferred
from model facts. Call `validate_revision_net_pricing` to recompute the saved
report against both current snapshots and the explicit request.

This is an opt-in calculation boundary for #235 and #238, not an OfficeAdmin
change-order writer, a bid, verified market pricing or an engineering approval.
Private input, rates and output must stay outside public fixtures and artifacts.
