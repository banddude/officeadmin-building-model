"""Editable, layered confidence-review thresholds (#241, #229).

#241 asks that the "unsure" threshold be editable like other rules (#229):
a company baseline that a single job can tighten, without code changes.
This module is that input contract only. It reads a strict JSON policy and
resolves it to the existing :class:`ReviewConfig`, recording which layer
supplied the value so a report can say where its threshold came from.

Rules, all fail closed:

* There is no default threshold. A policy with no company layer, or a job
  lookup with neither a company layer nor that job's layer, is an error.
* Exactly one ``company`` layer may exist. ``job`` layers are keyed by a
  unique ``job_id``.
* A job layer may only raise the threshold (mark more items unsure). A job
  that tried to lower it would let guesses read as confident, which #241
  forbids, so it is rejected instead of silently applied.
* Unknown keys, wrong kinds or versions, booleans and non-finite numbers
  are rejected, matching :class:`ReviewConfig`.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .confidence_review import ReviewConfig

THRESHOLD_POLICY_VERSION = "1.0.0"
_POLICY_KIND = "confidence_review_threshold_policy"
_LAYER_COMPANY = "company"
_LAYER_JOB = "job"
_POLICY_KEYS = frozenset({"kind", "version", "policy_id", "layers"})
_COMPANY_KEYS = frozenset({"layer", "confidence_threshold", "actor_id", "explanation"})
_JOB_KEYS = _COMPANY_KEYS | {"job_id"}


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _threshold(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError(f"{label} must be a finite number in [0, 1]")
    return number


@dataclass(frozen=True, slots=True)
class ThresholdLayer:
    """One editable threshold rule: who set it, why, and for which scope."""

    layer: str
    confidence_threshold: float
    actor_id: str
    explanation: str
    job_id: str | None = None

    def __post_init__(self) -> None:
        if self.layer not in (_LAYER_COMPANY, _LAYER_JOB):
            raise ValueError(f"threshold layer must be 'company' or 'job', got {self.layer!r}")
        object.__setattr__(
            self,
            "confidence_threshold",
            _threshold(self.confidence_threshold, f"{self.layer} confidence_threshold"),
        )
        _required_text(self.actor_id, f"{self.layer} actor_id")
        _required_text(self.explanation, f"{self.layer} explanation")
        if self.layer == _LAYER_JOB:
            _required_text(self.job_id, "job layer job_id")
        elif self.job_id is not None:
            raise ValueError("company layer must not carry a job_id")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "layer": self.layer,
            "confidence_threshold": self.confidence_threshold,
            "actor_id": self.actor_id,
            "explanation": self.explanation,
        }
        if self.job_id is not None:
            payload["job_id"] = self.job_id
        return payload

    @classmethod
    def from_dict(cls, document: Mapping[str, Any]) -> ThresholdLayer:
        if not isinstance(document, Mapping):
            raise ValueError("threshold layer must be a JSON object")
        layer = document.get("layer")
        allowed = _JOB_KEYS if layer == _LAYER_JOB else _COMPANY_KEYS
        unknown = set(document) - allowed
        if unknown:
            raise ValueError(f"unknown threshold layer keys: {sorted(unknown)}")
        missing = allowed - set(document)
        if missing:
            raise ValueError(f"threshold layer missing keys: {sorted(missing)}")
        return cls(
            layer=layer,
            confidence_threshold=document["confidence_threshold"],
            actor_id=document["actor_id"],
            explanation=document["explanation"],
            job_id=document.get("job_id"),
        )


@dataclass(frozen=True, slots=True)
class ResolvedThreshold:
    """The review config to use, plus the layer it came from."""

    config: ReviewConfig
    source: ThresholdLayer
    policy_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "config": self.config.to_dict(),
            "source": self.source.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class ThresholdPolicy:
    """A company baseline and optional per-job overrides that only tighten it."""

    policy_id: str
    company: ThresholdLayer
    jobs: tuple[ThresholdLayer, ...] = ()

    def __post_init__(self) -> None:
        _required_text(self.policy_id, "policy_id")
        if not isinstance(self.company, ThresholdLayer) or self.company.layer != _LAYER_COMPANY:
            raise ValueError("policy requires exactly one company layer")
        if not isinstance(self.jobs, tuple):
            raise ValueError("policy jobs must be a tuple")
        seen: set[str] = set()
        for job in self.jobs:
            if not isinstance(job, ThresholdLayer) or job.layer != _LAYER_JOB:
                raise ValueError("policy jobs must all be job layers")
            if job.job_id in seen:
                raise ValueError(f"duplicate job layer for job_id {job.job_id!r}")
            seen.add(job.job_id)  # type: ignore[arg-type]
            if job.confidence_threshold < self.company.confidence_threshold:
                raise ValueError(
                    f"job {job.job_id!r} threshold {job.confidence_threshold} is below the "
                    f"company baseline {self.company.confidence_threshold}; a job may only "
                    "raise the threshold"
                )
        object.__setattr__(self, "jobs", tuple(sorted(self.jobs, key=lambda j: j.job_id or "")))

    def resolve(self, job_id: str | None = None) -> ResolvedThreshold:
        """Return the threshold for ``job_id``, or the company baseline."""

        source = self.company
        if job_id is not None:
            _required_text(job_id, "job_id")
            for job in self.jobs:
                if job.job_id == job_id:
                    source = job
                    break
        return ResolvedThreshold(
            config=ReviewConfig(confidence_threshold=source.confidence_threshold),
            source=source,
            policy_id=self.policy_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": _POLICY_KIND,
            "version": THRESHOLD_POLICY_VERSION,
            "policy_id": self.policy_id,
            "layers": [self.company.to_dict(), *(job.to_dict() for job in self.jobs)],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True, allow_nan=False)

    @classmethod
    def from_dict(cls, document: Mapping[str, Any]) -> ThresholdPolicy:
        if not isinstance(document, Mapping):
            raise ValueError("threshold policy must be a JSON object")
        unknown = set(document) - _POLICY_KEYS
        if unknown:
            raise ValueError(f"unknown threshold policy keys: {sorted(unknown)}")
        if document.get("kind") != _POLICY_KIND:
            raise ValueError(f"threshold policy kind must be {_POLICY_KIND!r}")
        if document.get("version") != THRESHOLD_POLICY_VERSION:
            raise ValueError(
                f"threshold policy version must be {THRESHOLD_POLICY_VERSION!r}, "
                f"got {document.get('version')!r}"
            )
        layers = document.get("layers")
        if not isinstance(layers, list) or not layers:
            raise ValueError("threshold policy layers must be a non-empty list")
        parsed = [ThresholdLayer.from_dict(layer) for layer in layers]
        companies = [layer for layer in parsed if layer.layer == _LAYER_COMPANY]
        if len(companies) != 1:
            raise ValueError(f"threshold policy needs exactly one company layer, got {len(companies)}")
        return cls(
            policy_id=document.get("policy_id"),  # type: ignore[arg-type]
            company=companies[0],
            jobs=tuple(layer for layer in parsed if layer.layer == _LAYER_JOB),
        )

    @classmethod
    def from_json(cls, text: str) -> ThresholdPolicy:
        def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            keys = [key for key, _ in pairs]
            if len(keys) != len(set(keys)):
                raise ValueError("threshold policy JSON has duplicate keys")
            return dict(pairs)

        def _no_constants(name: str) -> Any:
            raise ValueError(f"threshold policy JSON must not contain {name}")

        return cls.from_dict(
            json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constants)
        )

    @classmethod
    def load(cls, path: str | Path) -> ThresholdPolicy:
        return cls.from_json(Path(path).read_text(encoding="utf-8"))


__all__ = [
    "THRESHOLD_POLICY_VERSION",
    "ResolvedThreshold",
    "ThresholdLayer",
    "ThresholdPolicy",
]
