"""Compare explicit manual intake against a separately supplied source inventory."""
from __future__ import annotations

import json
from importlib.resources import files

from jsonschema import Draft202012Validator, ValidationError

from oabm.electrical.manual_intake_coverage import reconcile_manual_intake
from oabm.model import ContractError
from oabm.reports.source_coverage import inventory_fingerprint, source_coverage
from oabm.routing.physical_capture import CANDIDATE_BYTES, capture
from oabm.routing.physical_verify_types import VerificationStop

VERSION = "manual-intake-independent-coverage-v1"
# Match the existing manual intake protocol's maximum list size and ID length.
MAX_INVENTORY_ITEMS = 2000
MAX_SOURCE_ID_LENGTH = 512
_SCHEMA = Draft202012Validator(json.loads(
    files("oabm.electrical._manual_coverage_contracts")
    .joinpath("manual-intake-independent-coverage-v1.schema.json").read_text()
))
LIMITATIONS = (
    "The inventory is separately supplied by the caller; its independence and completeness are not verified.",
    "The source is hashed, not parsed; the hash identifies bytes read, not later path contents.",
    "Mappings come from explicit manual intake, not independently verified source observations.",
    "No source authenticity, registration, field conditions, electrical design or code compliance is verified.",
    "This report covers the intake candidate only; later model changes require a new audit.",
)


def _capture(value, label):
    try:
        return capture(value, byte_limit=CANDIDATE_BYTES)
    except VerificationStop as exc:
        raise ValueError(f"invalid or oversized {label}") from exc


def _validate_inventory(inventory):
    detached = _capture(inventory, "source inventory")
    if type(detached) is not dict or set(detached) != {
        "source_sha256", "object_ids", "inventory_sha256"
    }:
        raise ValueError("invalid source inventory fields")
    ids = detached["object_ids"]
    if (
        type(ids) is not list
        or not 1 <= len(ids) <= MAX_INVENTORY_ITEMS
        or any(type(sid) is not str or not sid.strip() or
               len(sid) > MAX_SOURCE_ID_LENGTH for sid in ids)
        or len(ids) != len(set(ids))
    ):
        raise ValueError("source inventory requires bounded unique nonempty IDs")
    digest = inventory_fingerprint(detached["source_sha256"], ids)
    if type(detached["inventory_sha256"]) is not str or detached["inventory_sha256"] != digest:
        raise ValueError("stale source inventory binding")
    return detached["source_sha256"], sorted(ids), digest


def reconcile_manual_intake_against_inventory(
    base, *, intake_request, source_path, inventory, strict=False
):
    """Return a detached intake candidate and an independently scoped accounting report.

    The caller must prepare the inventory separately from the intake request.
    Missing intake rows and unresolved intake rows remain distinct. Unexpected
    intake IDs refuse the candidate rather than being silently discarded.
    Strict mode refuses any unresolved inventoried ID. No completeness or
    independence of the supplied inventory is authenticated.
    """
    if type(strict) is not bool:
        raise ValueError("strict must be boolean")
    source_sha256, ids, inventory_sha256 = _validate_inventory(inventory)

    # Reuse the existing descriptor hash, request validation and admission.
    # Non-strict intake must retain incomplete rows for the broader audit.
    candidate, intake = reconcile_manual_intake(
        base, intake_request=intake_request, source_path=source_path, strict=False
    )
    intake_coverage = intake["coverage"]
    if source_sha256 != intake_coverage["source_sha256"]:
        raise ValueError("source inventory differs from the source file")
    by_id = {row["source_id"]: row for row in intake_coverage["rows"]}
    expected = set(ids)
    if set(by_id) - expected:
        raise ValueError("intake contains IDs outside the supplied source inventory")

    missing = sorted(expected - set(by_id))
    unresolved = sorted(sid for sid, row in by_id.items()
                        if row["status"] == "unresolved")
    mapping = {
        "inventory_sha256": inventory_sha256,
        "model_sha256": intake["candidate_model_sha256"],
        "entries": [
            {"source_id": sid, "canonical_ids": row["canonical_ids"]}
            for sid, row in sorted(by_id.items()) if row["status"] == "mapped"
        ],
    }
    try:
        coverage = source_coverage(
            candidate, source_sha256=source_sha256, object_ids=ids,
            mapping=mapping, strict=strict,
        )
    except ContractError as exc:
        raise ValueError("invalid, stale, or unresolved independent source coverage") from exc

    report = {
        "version": VERSION,
        "intake_request_sha256": intake["intake_request_sha256"],
        "candidate_model_sha256": intake["candidate_model_sha256"],
        "strict": strict,
        "coverage": coverage,
        "missing_intake_ids": missing,
        "unresolved_intake_ids": unresolved,
        "inventory_independence": "caller_supplied_not_verified",
        "source_authentication": "not_verified",
        "registration": "not_verified",
        "applied_to_original": False,
        "limitations": list(LIMITATIONS),
    }
    report = _capture(report, "independent coverage report")
    try:
        _SCHEMA.validate(report)
    except ValidationError as exc:
        raise ValueError("invalid independent coverage report") from exc
    return candidate, report


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def validate_manual_intake_independent_coverage(
    base, *, intake_request, source_path, inventory, report
):
    """Recompute all bindings and rows; saved report fields alone are not proof."""
    submitted = _capture(report, "independent coverage report")
    try:
        _SCHEMA.validate(submitted)
    except ValidationError as exc:
        raise ValueError("invalid independent coverage report") from exc
    candidate, expected = reconcile_manual_intake_against_inventory(
        base, intake_request=intake_request, source_path=source_path,
        inventory=inventory, strict=submitted["strict"],
    )
    if _json(submitted) != _json(expected):
        raise ValueError("independent coverage report differs from current inputs")
    return candidate, _json(expected)
