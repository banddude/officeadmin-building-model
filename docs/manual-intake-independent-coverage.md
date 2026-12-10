# Separate-inventory manual intake coverage

The original manual-intake coverage API intentionally uses only the items supplied
in the intake request. Its strict mode cannot detect an object omitted from that
request entirely. For a separate review inventory, opt into the following API:

```python
from oabm.electrical.manual_intake_independent_coverage import (
    reconcile_manual_intake_against_inventory,
    validate_manual_intake_independent_coverage,
)
from oabm.reports.source_coverage import inventory_fingerprint

# digest identifies the exact source bytes; IDs are prepared separately from intake.
inventory = {
    "source_sha256": digest,
    "object_ids": reviewed_source_ids,
    "inventory_sha256": inventory_fingerprint(digest, reviewed_source_ids),
}
candidate, report = reconcile_manual_intake_against_inventory(
    base, intake_request=request, source_path=local_source,
    inventory=inventory, strict=False,
)
```

The existing intake adapter checks the source-file descriptor digest and validates
the base, request, positions and identity bindings. The new audit independently
scopes the existing canonical source-coverage calculation to the supplied
inventory. It never drops an unexpected intake ID. An inventoried ID absent
from intake is listed in `missing_intake_ids`; an incomplete intake row is listed
in `unresolved_intake_ids`. Both have unresolved coverage status. Neither is
turned into an omission or a canonical device. Strict mode refuses either case.
The original intake and coverage APIs and their schemas are unchanged.

The report carries exact source, inventory, candidate and intake-request bindings.
To use a saved report, call `validate_manual_intake_independent_coverage` with the
current base, request, source and inventory; it reconstructs the complete report
and rejects any differing content. Schema validation alone is not sufficient.
The report and inputs are bounded by the existing capture budget; the inventory
must contain 1–2000 unique nonblank strings of at most 512 characters.

The engine does not prove that the inventory was independently prepared or
complete for the source, does not extract objects from the file, and does not
verify mapping semantics, field conditions, registration, sizing or engineering
approval. The source hash identifies bytes read from the file descriptor, not
the later contents of the pathname. This audit does not mutate the original model,
invoke routing or contact services. Input and output may contain private data and
must remain outside the public checkout.

This is a bounded contribution to #241 and #72, not completion of either issue
or the #227 real-job acceptance gate.
