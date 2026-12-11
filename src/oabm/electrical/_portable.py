"""Fast JSON-portable serialization for dataclasses without JSON round-trips."""
from __future__ import annotations

import json
import math
from dataclasses import asdict, fields, is_dataclass
from typing import Any

_SORTED_FIELDS_CACHE: dict[type, tuple[str, ...]] = {}


def portable_json(value: Any) -> Any:
    """Convert dataclasses and containers to sorted, finite JSON-native values.

    Produces the same Python structure and NaN/Inf errors as
    ``json.loads(json.dumps(asdict(value), sort_keys=True, allow_nan=False))``
    without deep-copying immutable scalars or encoding/decoding JSON text.
    """
    t = type(value)
    if value is None or t is str or t is bool or t is int:
        return value
    if t is float:
        if not math.isfinite(value):
            raise ValueError("Out of range float values are not JSON compliant")
        return value
    if t is list or t is tuple:
        return [portable_json(item) for item in value]
    if t is dict:
        if all(type(k) is str for k in value):
            return {k: portable_json(value[k]) for k in sorted(value)}
        return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))
    if is_dataclass(value) and not isinstance(value, type):
        names = _SORTED_FIELDS_CACHE.get(t)
        if names is None:
            names = tuple(sorted(f.name for f in fields(t)))
            _SORTED_FIELDS_CACHE[t] = names
        return {name: portable_json(getattr(value, name)) for name in names}
    if isinstance(value, (list, tuple)):
        return [portable_json(item) for item in value]
    if isinstance(value, dict):
        if all(type(k) is str for k in value):
            return {k: portable_json(value[k]) for k in sorted(value)}
        return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))
    return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))
