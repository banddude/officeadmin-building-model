# Finite raceway policy edit preview

Use `oabm.electrical.policy_preview.preview_raceway_policy_edit(model,
current=..., proposed=...)` before saving a company/job permission edit.
The current and proposed policies must share the exact catalog, identity and
contract version. Baseline records cannot change, be added, removed or moved.
Changing an existing company/job rule requires a new revision and its layer
cannot change. The report retains the before/after rule records.

The existing compiler evaluates all route-type predicates in both policies and
all supported route types in the model, including rules without current routes.
Widening, empty effective permissions and missing baselines remain explicit
compiler diagnostics. Every canonical route reports its actual selected product
(if any), its previous/proposed finite permission and whether the stored basis
matches the proposed compiled reference. A permitted product with a stale or
different basis still requires review. No product is picked as a substitute.
Unsupported route types and missing selections remain visible.

`validate_raceway_policy_preview` recomputes the complete report from current
inputs. SHA-256 values correlate the normalized model and policies, not an
authenticated user or verified code baseline. The preview is not a persistence
API, approval, sizing or product-fit check; costs and labor are not calculated.
No source model or policy is changed. Use synthetic inputs in public tests only.

Partial implementation of #229 and #228. The actual OfficeAdmin UI, authenticated
history, legal code baseline and priced impact review remain open.
