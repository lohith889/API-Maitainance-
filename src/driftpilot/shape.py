"""JSON shapes and the field path grammar (CLAUDE.md sections 4.2 and 4.4).

A shape maps every field path seen in one or more JSON documents to how often each JSON type
appeared there, how many array elements were inspected, and a few hashed example values.
Raw values are never stored: only truncated SHA-256 hashes of scalars.

Path grammar: ``$`` is the root; ``.key`` for identifier keys, ``["key"]`` (``json.dumps``
quoting) for any other key; ``[]`` for "any element of this array". Paths are canonical: a key
has exactly one spelling, so equal paths are equal strings.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

JsonType = Literal["null", "bool", "int", "float", "str", "object", "array"]

ROOT = "$"
ITEM = "[]"
MAX_EXAMPLE_HASHES = 8

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_JSON_DECODER = json.JSONDecoder()


# --------------------------------------------------------------------------- path helpers


def child_key(parent: str, key: str) -> str:
    """The path of ``key`` inside the object at ``parent``."""
    if _IDENT_RE.fullmatch(key):
        return f"{parent}.{key}"
    return f"{parent}[{json.dumps(key)}]"


def child_item(parent: str) -> str:
    """The path of any element of the array at ``parent``."""
    return parent + ITEM


def parent_path(path: str) -> str | None:
    """The enclosing path, or None for the root. Raises ValueError for a malformed path."""
    segments = _segments(path)
    if not segments:
        return None
    return path[: segments[-1][0]]


def last_segment(path: str) -> str | None:
    """The last key name, ``"[]"`` for an array element, or None for the root."""
    segments = _segments(path)
    if not segments:
        return None
    key = segments[-1][1]
    return ITEM if key is None else key


def is_descendant(path: str, ancestor: str) -> bool:
    """True if ``path`` lies strictly below ``ancestor``."""
    path_segments = _segments(path)
    ancestor_segments = _segments(ancestor)
    if len(path_segments) <= len(ancestor_segments):
        return False
    # Paths are canonical, so a segment-aligned textual prefix is the same path.
    return path_segments[len(ancestor_segments)][0] == len(ancestor) and path.startswith(ancestor)


def _is_item_segment(path: str) -> bool:
    segments = _segments(path)
    return bool(segments) and segments[-1][1] is None


@lru_cache(maxsize=16384)
def _segments(path: str) -> tuple[tuple[int, str | None], ...]:
    """Split a path into ``(start offset, key)`` pairs; the key is None for ``[]``.

    Raises ValueError unless the path is well formed and canonical.
    """
    if not path.startswith(ROOT):
        raise ValueError(f"field path must start with '$': {path!r}")
    segments: list[tuple[int, str | None]] = []
    i, n = 1, len(path)
    while i < n:
        if path[i] == ".":
            match = _IDENT_RE.match(path, i + 1)
            if match is None:
                raise ValueError(f"bad key after '.' at offset {i} in {path!r}")
            segments.append((i, match.group()))
            i = match.end()
        elif path.startswith(ITEM, i):
            segments.append((i, None))
            i += len(ITEM)
        elif path.startswith('["', i):
            try:
                key, end = _JSON_DECODER.raw_decode(path, i + 1)
            except json.JSONDecodeError:
                raise ValueError(f"bad quoted key at offset {i} in {path!r}") from None
            if not path.startswith("]", end):
                raise ValueError(f"missing ']' at offset {end} in {path!r}")
            if child_key("", key) != path[i : end + 1]:
                raise ValueError(f"non-canonical key at offset {i} in {path!r}")
            segments.append((i, key))
            i = end + 1
        else:
            raise ValueError(f"unexpected character at offset {i} in {path!r}")
    return tuple(segments)


# --------------------------------------------------------------------------- models


class TypeInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type_counts: dict[JsonType, int]  # times each type was seen at this path
    item_count: int = 0  # arrays: total elements inspected here
    example_hashes: list[str] = []  # scalars only; unique, sorted, at most 8

    @property
    def types(self) -> frozenset[str]:
        return frozenset(self.type_counts)

    @property
    def count(self) -> int:
        return sum(self.type_counts.values())


class Shape(BaseModel):
    model_config = ConfigDict(extra="forbid")

    samples: int  # documents merged into this shape
    paths: dict[str, TypeInfo]

    def presence(self, path: str) -> float:
        """How often ``path`` is present when its container is (1.0 = always)."""
        parent = parent_path(path)
        if parent is None:
            return 1.0
        parent_info = self.paths.get(parent)
        if _is_item_segment(path):
            return 1.0 if parent_info is not None and parent_info.item_count > 0 else 0.0
        objects = parent_info.type_counts.get("object", 0) if parent_info is not None else 0
        if objects == 0:
            return 0.0
        info = self.paths.get(path)
        return (info.count if info is not None else 0) / objects


# --------------------------------------------------------------------------- inference


def example_hash(value: Any) -> str | None:
    """Truncated SHA-256 of a normalized scalar; None for null, objects and arrays.

    ``"1001"`` and ``1001`` (and ``2.0`` and ``2``) hash the same, so renames can be detected
    even when the type changed too.
    """
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    if isinstance(value, bool):
        normalized = "true" if value else "false"
    elif isinstance(value, int):
        normalized = str(value)
    elif isinstance(value, float):
        normalized = str(int(value)) if value.is_integer() else repr(value)
    elif isinstance(value, str):
        normalized = value
    else:
        return None
    digest = hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()
    return digest[:12]


class _Accumulator:
    __slots__ = ("counts", "items", "hashes")

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.items = 0
        self.hashes: set[str] = set()

    def to_info(self) -> TypeInfo:
        return TypeInfo(
            type_counts=dict(sorted(self.counts.items())),
            item_count=self.items,
            example_hashes=sorted(self.hashes)[:MAX_EXAMPLE_HASHES],
        )


def _json_type(value: Any) -> JsonType:
    # bool before int: Python's bool is an int.
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def infer_shape(doc: Any, *, store_examples: bool = True, max_array_items: int = 50) -> Shape:
    """The shape of one JSON document (as returned by ``json.loads``)."""
    if max_array_items < 0:
        raise ValueError("max_array_items must be >= 0")
    accumulators: dict[str, _Accumulator] = {}
    stack: list[tuple[str, Any]] = [(ROOT, doc)]  # iterative: deep documents can't overflow
    while stack:
        path, value = stack.pop()
        acc = accumulators.get(path)
        if acc is None:
            acc = accumulators[path] = _Accumulator()
        json_type = _json_type(value)
        acc.counts[json_type] += 1
        if json_type == "object":
            for key, child in value.items():
                stack.append((child_key(path, str(key)), child))
        elif json_type == "array":
            inspected = value[:max_array_items]
            acc.items += len(inspected)
            item_path = child_item(path)
            stack.extend((item_path, child) for child in inspected)
        elif store_examples and json_type != "null":
            digest = example_hash(value)
            if digest is not None:
                acc.hashes.add(digest)
    return Shape(samples=1, paths={p: a.to_info() for p, a in sorted(accumulators.items())})


def merge_shapes(*shapes: Shape) -> Shape:
    """Sum counts, item counts and samples; union hashes (sorted, first 8)."""
    accumulators: dict[str, _Accumulator] = {}
    samples = 0
    for shape in shapes:
        samples += shape.samples
        for path, info in shape.paths.items():
            acc = accumulators.get(path)
            if acc is None:
                acc = accumulators[path] = _Accumulator()
            acc.counts.update(info.type_counts)
            acc.items += info.item_count
            acc.hashes.update(info.example_hashes)
    return Shape(samples=samples, paths={p: a.to_info() for p, a in sorted(accumulators.items())})
