"""Editable layered confidence-review thresholds (#241, #229)."""

from __future__ import annotations

import json

import pytest

from oabm.qa.confidence_review import ReviewConfig
from oabm.qa.review_threshold_policy import (
    THRESHOLD_POLICY_VERSION,
    ThresholdLayer,
    ThresholdPolicy,
)


def _doc(**overrides):
    doc = {
        "kind": "confidence_review_threshold_policy",
        "version": THRESHOLD_POLICY_VERSION,
        "policy_id": "synthetic-company-policy",
        "layers": [
            {
                "layer": "company",
                "confidence_threshold": 0.8,
                "actor_id": "synthetic-owner",
                "explanation": "Company baseline for unsure items.",
            },
            {
                "layer": "job",
                "job_id": "job-b",
                "confidence_threshold": 0.95,
                "actor_id": "synthetic-pm",
                "explanation": "Hospital job, review more.",
            },
        ],
    }
    doc.update(overrides)
    return doc


def test_job_override_and_company_fallback_resolve_to_review_config():
    policy = ThresholdPolicy.from_dict(_doc())
    job = policy.resolve("job-b")
    assert job.config == ReviewConfig(confidence_threshold=0.95)
    assert job.source.layer == "job" and job.source.job_id == "job-b"
    other = policy.resolve("job-unknown")
    assert other.config == ReviewConfig(confidence_threshold=0.8)
    assert other.source.layer == "company"
    assert policy.resolve().source.layer == "company"


def test_round_trip_is_stable():
    policy = ThresholdPolicy.from_dict(_doc())
    again = ThresholdPolicy.from_json(policy.to_json())
    assert again == policy
    assert again.to_json() == policy.to_json()
    assert policy.resolve("job-b").to_dict()["source"]["actor_id"] == "synthetic-pm"


def test_job_may_not_lower_the_company_threshold():
    doc = _doc()
    doc["layers"][1]["confidence_threshold"] = 0.5
    with pytest.raises(ValueError, match="only raise"):
        ThresholdPolicy.from_dict(doc)


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda d: d.update(extra=1), "unknown threshold policy keys"),
        (lambda d: d.update(version="9.9.9"), "version"),
        (lambda d: d.update(kind="other"), "kind"),
        (lambda d: d.update(layers=[]), "non-empty"),
        (lambda d: d["layers"].pop(0), "exactly one company"),
        (lambda d: d["layers"].append(dict(d["layers"][0])), "exactly one company"),
        (lambda d: d["layers"].append(dict(d["layers"][1])), "duplicate job"),
        (lambda d: d["layers"][0].update(confidence_threshold=True), "must be a number"),
        (lambda d: d["layers"][0].update(confidence_threshold=1.5), r"\[0, 1\]"),
        (lambda d: d["layers"][0].pop("actor_id"), "missing keys"),
        (lambda d: d["layers"][0].update(job_id="x"), "unknown threshold layer keys"),
        (lambda d: d["layers"][1].update(job_id=""), "job_id"),
        (lambda d: d["layers"][1].update(layer="site"), "unknown threshold layer keys|company' or 'job"),
        (lambda d: d.update(policy_id=""), "policy_id"),
    ],
)
def test_malformed_policies_fail_closed(mutate, message):
    doc = _doc()
    mutate(doc)
    with pytest.raises(ValueError, match=message):
        ThresholdPolicy.from_dict(doc)


def test_json_reader_rejects_duplicate_keys_and_nan():
    text = json.dumps(_doc())
    with pytest.raises(ValueError, match="duplicate keys"):
        ThresholdPolicy.from_json(text[:-1] + ', "policy_id": "again"}')
    with pytest.raises(ValueError, match="NaN"):
        ThresholdPolicy.from_json(text.replace("0.8", "NaN"))


def test_there_is_no_default_threshold():
    with pytest.raises(TypeError):
        ThresholdLayer(layer="company")  # type: ignore[call-arg]
