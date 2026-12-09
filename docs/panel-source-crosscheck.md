# Separately supplied panel-schedule crosscheck

The opt-in `oabm.reports.panel_schedule_crosscheck.crosscheck_panel_schedule`
compares a separately reviewed source inventory with actual canonical circuit
facts for one explicitly selected panel. It reuses the existing panel-source
report (actual source-port owner, not nearest panel or repeated labels) and the
source-file descriptor digest. No provider, PDF parser or network is invoked.

Request fields:

- version: panel-source-crosscheck-v1
- model_sha256: current normalized model_fingerprint
- source_sha256: exact source-file digest
- panel_id: explicitly mapped canonical panelboard ID
- absolute_tolerances: explicit nonnegative voltage_v and load_va tolerances
- rows: nonempty list of source_item_id, page (one-based or null), circuit_number,
  poles, phase, voltage_v, load_va. Unknown values are explicit nulls.

Labels are exact opaque strings; "01" and "1" are not interchangeable. Duplicate
labels on either side cannot be paired. Source-only, model-only, unknown label,
missing facts, ambiguous labels and mismatched fields are separate outcomes.
Zero connected VA is a known fact, not missing data. Numeric comparison uses
the decimal spellings of the admitted values and the caller's explicit absolute
tolerances; no code or default tolerance is implied.

Strict mode refuses any unpaired or nonmatching listed fact. A successful
strict report does not establish that all real circuits were inventoried,
that the caller mapped the correct panel, or that the source is authentic.
It never allocates panel slots, changes a circuit, calculates load demand,
or establishes electrical code compliance. Recompute saved reports with
`validate_panel_schedule_crosscheck`; hashes correlate supplied inputs only.
Keep source files, source IDs and actual reports private.

Partial #72, #233 and #241 work. Real-source recognition and independent
acceptance remain separate from this explicit crosscheck.
