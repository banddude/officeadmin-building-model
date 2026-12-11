"""Cached fast equivalent of dataclasses.asdict for hot serialization paths."""

from __future__ import annotations

import copy
from typing import Any

_DC_FIELD_NAMES_CACHE: dict[type, tuple[str, ...]] = {}
_IMMUTABLE_SCALAR_TYPES = frozenset((str, int, float, bool, type(None)))


def fast_asdict(value: Any) -> Any:
    """Convert dataclass instances recursively like ``dataclasses.asdict`` without per-call reflection."""
    value_type = type(value)
    if value_type in _IMMUTABLE_SCALAR_TYPES:
        return value
    field_names = _DC_FIELD_NAMES_CACHE.get(value_type)
    if field_names is not None:
        return {name: fast_asdict(getattr(value, name)) for name in field_names}
    if value_type is tuple:
        return tuple(fast_asdict(item) for item in value)
    if value_type is list:
        return [fast_asdict(item) for item in value]
    if value_type is dict:
        return {fast_asdict(k): fast_asdict(v) for k, v in value.items()}
    dc_fields = getattr(value_type, "__dataclass_fields__", None)
    if dc_fields is not None and not isinstance(value, type):
        field_names = tuple(dc_fields)
        _DC_FIELD_NAMES_CACHE[value_type] = field_names
        return {name: fast_asdict(getattr(value, name)) for name in field_names}
    if isinstance(value, tuple) and hasattr(value, "_fields"):
        return value_type(*(fast_asdict(item) for item in value))
    if isinstance(value, (list, tuple)):
        return value_type(fast_asdict(item) for item in value)
    if isinstance(value, dict):
        return value_type((fast_asdict(k), fast_asdict(v)) for k, v in value.items())
    return copy.deepcopy(value)


def fast_json_copy(value: Any) -> Any:
    """Fast recursive copy for JSON-like dicts/lists/tuples, falling back to ``copy.deepcopy``."""
    value_type = type(value)
    if value_type in _IMMUTABLE_SCALAR_TYPES:
        return value
    if value_type is dict:
        return {k: fast_json_copy(v) for k, v in value.items()}
    if value_type is list:
        return [fast_json_copy(item) for item in value]
    if value_type is tuple:
        return tuple(fast_json_copy(item) for item in value)
    return copy.deepcopy(value)
