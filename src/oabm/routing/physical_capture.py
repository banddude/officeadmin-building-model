"""Bounded detached capture before canonical validation or serialization."""
from __future__ import annotations

from dataclasses import fields, is_dataclass
import math
import re

from oabm import model as canonical
from .physical_verify_types import VerificationStop

SOURCE_BYTES = 32 * 1024 * 1024
CANDIDATE_BYTES = 16 * 1024 * 1024
COMBINED_BYTES = 48 * 1024 * 1024
REPORT_BYTES = 4 * 1024 * 1024
MAX_NODES = 250_000
MAX_DEPTH = 64
_CANONICAL_TYPES = frozenset(value for value in vars(canonical).values()
                             if isinstance(value, type) and is_dataclass(value))
_CANONICAL_FIELD_SPECS = {
    cls: (
        tuple((f.name, 12 * len(f.name) + 4, f.init) for f in fields(cls)),
        tuple(f.name for f in fields(cls) if not f.init),
    )
    for cls in _CANONICAL_TYPES
}


def _invalid(reason):
    raise VerificationStop("invalid_input", reason)


class Capture:
    """Every serialized alias occurrence is charged, even immutable scalars."""
    __slots__ = ("byte_limit", "node_limit", "depth_limit", "bytes", "nodes", "_ancestors")

    def __init__(self, byte_limit: int, *, node_limit=MAX_NODES, depth_limit=MAX_DEPTH):
        self.byte_limit, self.node_limit, self.depth_limit = byte_limit, node_limit, depth_limit
        self.bytes = self.nodes = 0
        self._ancestors: set[int] = set()

    def _charge(self, size, *, node=True):
        if self.bytes + size > self.byte_limit:
            raise VerificationStop("resource_limit", "capture_byte_limit")
        if node and self.nodes == self.node_limit:
            raise VerificationStop("resource_limit", "capture_node_limit")
        self.bytes += size
        if node:
            self.nodes += 1

    def copy(self, value, depth=0):
        if depth > self.depth_limit:
            raise VerificationStop("resource_limit", "capture_depth_limit")
        cls = type(value)
        if cls is str:
            # ensure_ascii JSON uses at most two six-byte surrogate escapes.
            new_bytes = self.bytes + 12 * len(value) + 2
            if new_bytes > self.byte_limit:
                raise VerificationStop("resource_limit", "capture_byte_limit")
            if self.nodes == self.node_limit:
                raise VerificationStop("resource_limit", "capture_node_limit")
            self.bytes = new_bytes
            self.nodes += 1
            return value
        if value is None or cls is bool:
            new_bytes = self.bytes + 5
            if new_bytes > self.byte_limit:
                raise VerificationStop("resource_limit", "capture_byte_limit")
            if self.nodes == self.node_limit:
                raise VerificationStop("resource_limit", "capture_node_limit")
            self.bytes = new_bytes
            self.nodes += 1
            return value
        if cls is float:
            if not math.isfinite(value):
                _invalid("nonfinite_number")
            new_bytes = self.bytes + 32
            if new_bytes > self.byte_limit:
                raise VerificationStop("resource_limit", "capture_byte_limit")
            if self.nodes == self.node_limit:
                raise VerificationStop("resource_limit", "capture_node_limit")
            self.bytes = new_bytes
            self.nodes += 1
            return value
        if cls is int:
            bit_len = value.bit_length()
            if bit_len > 4096:
                raise VerificationStop("resource_limit", "capture_integer_limit")
            # Include sign and .0 reserve for later typed int-to-float
            # canonical normalization, not only the original integer token.
            new_bytes = self.bytes + (bit_len // 3) + 6
            if new_bytes > self.byte_limit:
                raise VerificationStop("resource_limit", "capture_byte_limit")
            if self.nodes == self.node_limit:
                raise VerificationStop("resource_limit", "capture_node_limit")
            self.bytes = new_bytes
            self.nodes += 1
            return value
        is_container = cls is dict or cls is tuple or cls is list
        if not is_container and cls not in _CANONICAL_TYPES:
            _invalid("unsupported_capture_type")
        new_bytes = self.bytes + 2
        if new_bytes > self.byte_limit:
            raise VerificationStop("resource_limit", "capture_byte_limit")
        if self.nodes == self.node_limit:
            raise VerificationStop("resource_limit", "capture_node_limit")
        self.bytes = new_bytes
        self.nodes += 1
        identity = id(value)
        ancestors = self._ancestors
        if identity in ancestors:
            _invalid("cyclic_input")
        ancestors.add(identity)
        next_depth = depth + 1
        byte_limit = self.byte_limit
        node_limit = self.node_limit
        copy_fn = self.copy
        try:
            if cls is dict:
                copied = {}
                depth_limit = self.depth_limit
                for key, child in value.items():
                    if type(key) is not str:
                        _invalid("nonstring_json_key")
                    nb = self.bytes + 4
                    if nb > byte_limit:
                        raise VerificationStop("resource_limit", "capture_byte_limit")
                    self.bytes = nb
                    if next_depth > depth_limit:
                        raise VerificationStop("resource_limit", "capture_depth_limit")
                    nb = self.bytes + 12 * len(key) + 2
                    if nb > byte_limit:
                        raise VerificationStop("resource_limit", "capture_byte_limit")
                    if self.nodes == node_limit:
                        raise VerificationStop("resource_limit", "capture_node_limit")
                    self.bytes = nb
                    self.nodes += 1
                    copied[key] = copy_fn(child, next_depth)
                return copied
            if cls is tuple or cls is list:
                copied = []
                append = copied.append
                for child in value:
                    nb = self.bytes + 2
                    if nb > byte_limit:
                        raise VerificationStop("resource_limit", "capture_byte_limit")
                    self.bytes = nb
                    append(copy_fn(child, next_depth))
                return tuple(copied) if cls is tuple else copied
            init_kwargs = {}
            all_fields, non_init_names = _CANONICAL_FIELD_SPECS[cls]
            if not non_init_names:
                for name, charge, _ in all_fields:
                    nb = self.bytes + charge
                    if nb > byte_limit:
                        raise VerificationStop("resource_limit", "capture_byte_limit")
                    self.bytes = nb
                    init_kwargs[name] = copy_fn(getattr(value, name), next_depth)
                return cls(**init_kwargs)
            non_init_copied = {}
            for name, charge, is_init in all_fields:
                nb = self.bytes + charge
                if nb > byte_limit:
                    raise VerificationStop("resource_limit", "capture_byte_limit")
                self.bytes = nb
                copied_val = copy_fn(getattr(value, name), next_depth)
                if is_init:
                    init_kwargs[name] = copied_val
                else:
                    non_init_copied[name] = copied_val
            result = cls(**init_kwargs)
            for name in non_init_names:
                if getattr(result, name) != non_init_copied[name]:
                    _invalid("fixed_canonical_field_mutated")
            return result
        except RuntimeError as exc:
            raise VerificationStop("invalid_input", "input_mutated_during_capture") from exc
        finally:
            ancestors.remove(identity)


def capture(value, *, byte_limit, node_limit=MAX_NODES, depth_limit=MAX_DEPTH):
    return Capture(byte_limit, node_limit=node_limit, depth_limit=depth_limit).copy(value)


# Zero-backtracking token scanner matching the exact semantics of the character loop:
# 1. complete double-quoted string (with \. matching any char including newline)
# 2. opening/closing bracket or brace
# 3. scalar token run (non-delimiter, non-quote, non-bracket)
# 4. unclosed opening quote
_SOURCE_JSON_TOKEN_RE = re.compile(
    r'"[^"\\]*(?:\\.[^"\\]*)*"'
    r'|[\[\]{}]'
    r'|[^"\[\]{},: \t\r\n]+'
    r'|"',
    re.DOTALL,
)


def bounded_source_json(value):
    """Immutable text admission before normal JSON parsing, no whole UTF8 copy."""
    if value is None:
        return None
    if type(value) is bytes:
        if len(value) > SOURCE_BYTES:
            raise VerificationStop("resource_limit", "source_json_byte_limit")
        try:
            text = value.decode("utf-8")
        except UnicodeError as exc:
            raise VerificationStop("invalid_input", "source_json_encoding") from exc
    elif type(value) is str:
        if len(value) > SOURCE_BYTES:
            raise VerificationStop("resource_limit", "source_json_byte_limit")
        if not value.isascii():
            size = 0
            for offset in range(0, len(value), 4096):
                try:
                    size += len(value[offset:offset+4096].encode("utf-8"))
                except UnicodeError as exc:
                    raise VerificationStop("invalid_input", "source_json_encoding") from exc
                if size > SOURCE_BYTES:
                    raise VerificationStop("resource_limit", "source_json_byte_limit")
        text = value
    else:
        _invalid("source_json_type")
    # Conservative token/node counter. Syntax is still checked by canonical JSON
    # admission; this scan bounds its allocations/depth before that parser runs.
    depth = 0
    nodes = 0
    max_depth = MAX_DEPTH
    max_nodes = MAX_NODES
    for tok in _SOURCE_JSON_TOKEN_RE.findall(text):
        first = tok[0]
        if first == '"':
            nodes += 1
            if nodes > max_nodes:
                raise VerificationStop("resource_limit", "source_json_node_limit")
            if len(tok) == 1:
                _invalid("source_json_syntax")
        elif first == "[" or first == "{":
            depth += 1
            if depth > max_depth:
                raise VerificationStop("resource_limit", "source_json_depth_limit")
            nodes += 1
            if nodes > max_nodes:
                raise VerificationStop("resource_limit", "source_json_node_limit")
        elif first == "]" or first == "}":
            depth -= 1
            if depth < 0:
                _invalid("source_json_syntax")
        else:
            nodes += 1
            if nodes > max_nodes:
                raise VerificationStop("resource_limit", "source_json_node_limit")
            if len(tok) > 128:
                raise VerificationStop("resource_limit", "source_json_token_limit")
    if depth:
        _invalid("source_json_syntax")
    return text
