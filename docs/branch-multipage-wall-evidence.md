# Multi-page branch evidence handoff

The strict architecture-handoff circuit path accepts
`wall_evidence_by_page={page_number: source_wall_evidence(...), ...}` with
the matching architecture extraction. Keys must equal the typed handoff's
original page number, and the map must cover exactly the selected source pages.
Every handoff is checked against the existing byte identity, observed source
IDs and displayed frame boundary. The single-page argument and the map cannot
be combined. Recognition without an architecture handoff retains legacy behavior.

Previously, the single handoff could leave another selected page without
architecture vetoes even where electrical style ownership was positive. In
the strict path, a missing page now rejects its circuit claims before
materialization (including annotation-only paths) while retaining recognized
devices/equipment. The geometry helper's eligibility vocabulary is unchanged:
missing handoff is not admission. The model records missing pages and, when
using the map, the actual supplied per-page handoff identities.

A handoff still describes only its stated classifier scope and drawing index;
an empty chain list or a page key does not prove full architectural coverage.
The existing source-legend positive electrical ownership and component geometry
guards are still required. This does not solve unclassified same-style geometry
or independent real-plan validation; #76 and #72 remain open.
