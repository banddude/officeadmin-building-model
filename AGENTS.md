# Agent operating rules

Read `README.md`, the target issue or PR in full, and any referenced docs before editing.

## Canonical model contract

`src/oabm/model/` and `contracts/` are the single source of truth. PDFs, IFC, drawings, schedules, takeoffs, and reports are inputs or derived views—never a competing model.

- Preserve stable canonical IDs, canonical coordinates/units, provenance, confidence, explicit ambiguity (never invent certainty), cross-reference validity, and deterministic serialization.
- Do not casually alter the canonical contract from a downstream lane; if a contract change is genuinely needed, open a narrow contract-change issue first.

## Public repository safety

This repository is **public**. Never commit customer plans, job/customer names or addresses, private documents, production exports, secrets/credentials, PII, or OfficeAdmin production data. All fixtures must be synthetic or explicitly public-safe. Do not touch OfficeAdmin production services, databases, or customer data from this repo.

## Lane boundaries

- `src/oabm/model`: canonical semantic model and validation
- `src/oabm/importers`: PDF, IFC4, and RoomPlan/LiDAR intake into canonical objects
- `src/oabm/routing`: deterministic 3D electrical routing
- `src/oabm/electrical`: explicit-intent/catalog box, raceway, support, fitting, and policy selection
- `src/oabm/quantities` / `src/oabm/drawings` / `src/oabm/ifc` / `src/oabm/reports`: read-only derived views, exports, and fact reports (never mutate canonical state or claim unverified code compliance)
- `src/oabm/proposals`: bounded, source-bound proposals preserving inferred provenance

## Workflow & testing

- Work in an isolated branch/worktree off current `origin/main`; never edit a shared `main` checkout. Remove finished local worktrees.
- Add small, deterministic, public-safe tests covering normal cases, edge geometry, invalid references, and repeatability. Run relevant pytest suites locally before opening a PR.
- Keep CI lightweight on GitHub-hosted Ubuntu with zero dependency on `officeadmin-books`.
- Do not bypass acceptance criteria or unresolved review findings just to turn CI green.
