"""Phase 1: JSON shapes, the field path grammar, presence, merging and hashed examples."""

from __future__ import annotations

import hashlib
import json
import re

import pytest

from driftpilot.shape import (
    Shape,
    TypeInfo,
    child_item,
    child_key,
    example_hash,
    infer_shape,
    is_descendant,
    last_segment,
    merge_shapes,
    parent_path,
)

INVOICES = {
    "data": [
        {"id": "in_1", "number": "1001", "amount": 1200, "memo": "Annual plan"},
        {"id": "in_2", "number": "1002", "amount": 2000, "memo": "Seats x4"},
        {"id": "in_3", "number": "1003", "amount": 800, "memo": "Overage"},
    ],
    "page": 1,
    "has_more": True,
}


def _sha12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------- types


def test_scalar_types():
    shape = infer_shape(json.loads('{"a":1,"b":1.5,"c":"x","d":true,"e":null}'))
    assert shape.samples == 1
    assert shape.paths["$"].type_counts == {"object": 1}
    assert shape.paths["$.a"].type_counts == {"int": 1}
    assert shape.paths["$.b"].type_counts == {"float": 1}
    assert shape.paths["$.c"].type_counts == {"str": 1}
    assert shape.paths["$.d"].type_counts == {"bool": 1}  # not int, although bool is an int
    assert shape.paths["$.e"].type_counts == {"null": 1}
    assert shape.paths["$.d"].types == frozenset({"bool"})
    assert shape.paths["$.a"].count == 1


def test_integral_float_is_float():
    shape = infer_shape(json.loads('{"x": 2.0, "y": false, "z": 0}'))
    assert shape.paths["$.x"].types == frozenset({"float"})
    assert shape.paths["$.y"].types == frozenset({"bool"})
    assert shape.paths["$.z"].types == frozenset({"int"})


def test_non_json_value_rejected():
    with pytest.raises(TypeError):
        infer_shape({"when": object()})


# --------------------------------------------------------------------------- path grammar


def test_path_grammar():
    doc = {"customer": {"id": "c1"}, "x-rate": 5, "a.b": 1, "m": [[1, 2]], "_ok9": 0, "9no": 0}
    paths = set(infer_shape(doc).paths)
    assert {"$", "$.customer", "$.customer.id", '$["x-rate"]', '$["a.b"]'} <= paths
    assert {"$.m", "$.m[]", "$.m[][]", "$._ok9", '$["9no"]'} <= paths
    assert set(infer_shape([1, 2]).paths) == {"$", "$[]"}


def test_path_helpers():
    # child_key / child_item
    assert child_key("$", "data") == "$.data"
    assert child_key("$.data[]", "amount") == "$.data[].amount"
    assert child_key("$", "x-rate") == '$["x-rate"]'
    assert child_key("$", "a.b") == '$["a.b"]'
    assert child_key("$", "") == '$[""]'
    assert child_key("$", "1st") == '$["1st"]'
    assert child_key("$", "line\n") == '$["line\\n"]'  # a trailing newline is not an identifier
    assert child_key("$", 'say "hi"]') == '$["say \\"hi\\"]"]'
    assert child_item("$") == "$[]"
    assert child_item("$.m[]") == "$.m[][]"

    # parent_path / last_segment, plain and quoted
    cases = [
        ("$.data", "$", "data"),
        ("$.data[]", "$.data", "[]"),
        ("$.data[].amount", "$.data[]", "amount"),
        ('$["x-rate"]', "$", "x-rate"),
        ('$["a.b"].c', '$["a.b"]', "c"),
        ('$.c["a.b"]', "$.c", "a.b"),
        ('$["say \\"hi\\"]"]', "$", 'say "hi"]'),
        ("$[]", "$", "[]"),
        ("$.m[][]", "$.m[]", "[]"),
    ]
    for path, parent, last in cases:
        assert parent_path(path) == parent, path
        assert last_segment(path) == last, path
    assert parent_path("$") is None
    assert last_segment("$") is None

    # Round trip: building a path from its parent and last segment gives it back.
    for path, parent, last in cases:
        rebuilt = child_item(parent) if last == "[]" else child_key(parent, last)
        assert rebuilt == path

    # is_descendant is strict and respects segment boundaries.
    assert is_descendant("$.data", "$")
    assert is_descendant("$[]", "$")
    assert is_descendant("$.data[].amount", "$.data")
    assert is_descendant("$.data[].amount", "$.data[]")
    assert is_descendant('$["a.b"].c', '$["a.b"]')
    assert is_descendant('$["a.b"][]', '$["a.b"]')
    assert not is_descendant("$.data", "$.data")
    assert not is_descendant("$", "$")
    assert not is_descendant("$.database", "$.data")
    assert not is_descendant("$.data", "$.data[]")
    assert not is_descendant("$.a", "$.b")
    assert not is_descendant('$["a.b"]', "$.a")


def test_invalid_paths_rejected():
    for bad in ("", "data", "$.", "$.a-b", "$[", '$["x"', '$["abc"]', "$.a[0]", "$..a"):
        with pytest.raises(ValueError):
            parent_path(bad)


# --------------------------------------------------------------------------- arrays & presence


def test_array_elements_merged():
    shape = infer_shape(INVOICES)
    assert shape.paths["$.data[].amount"].type_counts == {"int": 3}
    assert shape.paths["$.data"].item_count == 3
    assert shape.paths["$.data[]"].type_counts == {"object": 3}
    assert shape.presence("$.data[].amount") == 1.0
    assert shape.presence("$.data[]") == 1.0
    assert shape.presence("$.data") == 1.0
    assert shape.presence("$") == 1.0


def test_optional_field_presence():
    doc = {"data": [{"id": 1, "note": "x"}, {"id": 2}, {"id": 3}, {"id": 4}]}
    shape = infer_shape(doc)
    assert shape.presence("$.data[].note") == 0.25
    assert shape.presence("$.data[].id") == 1.0
    assert shape.presence("$.data[].missing") == 0.0
    assert shape.presence("$.nope.x") == 0.0


def test_presence_parent_never_an_object():
    shape = infer_shape({"v": [1, 2], "s": "text"})
    assert shape.presence("$.s.x") == 0.0  # $.s was never an object
    assert shape.presence("$.v[].x") == 0.0  # elements were never objects
    # Sometimes an object: the denominator counts only the object occurrences.
    mixed = infer_shape({"d": [{"k": 1}, "str", {"j": 2}]})
    assert mixed.presence("$.d[].k") == 0.5


def test_mixed_types_union():
    shape = infer_shape({"data": [{"v": "1"}, {"v": 2}]})
    info = shape.paths["$.data[].v"]
    assert info.type_counts == {"int": 1, "str": 1}
    assert info.types == frozenset({"int", "str"})
    assert info.count == 2


def test_empty_array():
    shape = infer_shape({"data": []})
    assert shape.paths["$.data"].item_count == 0
    assert shape.paths["$.data"].type_counts == {"array": 1}
    assert not any(p.startswith("$.data[") for p in shape.paths)
    assert shape.presence("$.data[]") == 0.0


def test_max_array_items():
    shape = infer_shape({"data": list(range(1000))}, max_array_items=50)
    assert shape.paths["$.data"].item_count == 50
    assert shape.paths["$.data[]"].type_counts == {"int": 50}
    # The default cap is 50 too.
    assert infer_shape(list(range(1000))).paths["$"].item_count == 50
    # The cap applies to each array instance separately.
    two = infer_shape({"rows": [list(range(60)), list(range(60))]}, max_array_items=50)
    assert two.paths["$.rows"].item_count == 2
    assert two.paths["$.rows[]"].item_count == 100


# --------------------------------------------------------------------------- merging


def test_merge_shapes():
    a = infer_shape({"data": [{"a": 1}, {"a": 2}, {"b": 3}], "v": [0, 1, 2, 3, 4, 5]})
    b = infer_shape({"data": [{"a": 1}, {"x": 9}], "v": list(range(4, 12))})
    merged = merge_shapes(a, b)

    assert merged.samples == 2
    assert merged.paths["$"].type_counts == {"object": 2}
    assert merged.paths["$.data"].item_count == 5
    assert merged.paths["$.data[]"].type_counts == {"object": 5}
    assert merged.paths["$.data[].a"].type_counts == {"int": 3}
    assert merged.paths["$.data[].x"].type_counts == {"int": 1}
    # Presence is recomputed from the summed counts: 3 of 5 elements have "a".
    assert a.presence("$.data[].a") == pytest.approx(2 / 3)
    assert merged.presence("$.data[].a") == pytest.approx(3 / 5)
    assert merged.presence("$.data[].x") == pytest.approx(1 / 5)

    # Hashes: a sorted union, cut to the first 8.
    hashes = merged.paths["$.v[]"].example_hashes
    assert hashes == sorted({example_hash(i) for i in range(12)})[:8]
    assert len(hashes) == 8

    # Merging is order-independent, and merging nothing gives an empty shape.
    assert merge_shapes(b, a) == merged
    assert merge_shapes(a) == a
    assert merge_shapes() == Shape(samples=0, paths={})
    assert merge_shapes(merge_shapes(a, b), a) == merge_shapes(a, merge_shapes(b, a))


def test_hashes_unique_sorted_capped_in_one_document():
    shape = infer_shape({"v": [3, 1, 2, 1, 3, 2]})
    assert shape.paths["$.v[]"].example_hashes == sorted({example_hash(i) for i in (1, 2, 3)})
    many = infer_shape({"v": [str(i) for i in range(40)]})
    expected = sorted({example_hash(str(i)) for i in range(40)})[:8]
    assert many.paths["$.v[]"].example_hashes == expected
    # Only scalars carry hashes; nulls, objects and arrays never do.
    nested = infer_shape({"o": {"k": None}, "a": [[None]]})
    for path in ("$", "$.o", "$.o.k", "$.a", "$.a[]", "$.a[][]"):
        assert nested.paths[path].example_hashes == [], path


# --------------------------------------------------------------------------- hashing & privacy


def test_example_hash_normalization():
    assert example_hash("1001") == example_hash(1001)
    assert example_hash(2.0) == example_hash(2) == example_hash("2")
    assert example_hash(True) == _sha12("true")
    assert example_hash(False) == _sha12("false")
    assert example_hash(True) != example_hash(1)
    assert example_hash(2.5) == _sha12(repr(2.5))
    assert example_hash("café") == _sha12("café")
    assert example_hash(None) is None
    assert example_hash({"a": 1}) is None
    assert example_hash([1]) is None
    for value in ("x", 0, -7, 1.25, 1e20, True, "\ud800"):
        assert re.fullmatch(r"[0-9a-f]{12}", example_hash(value)), value


def test_no_raw_values_serialized():
    shape = infer_shape({"memo": "Annual plan", "amount": 1234567})
    for text in (shape.model_dump_json(), json.dumps(shape.model_dump(mode="json")), repr(shape)):
        assert "Annual plan" not in text
        assert "1234567" not in text
    assert shape.paths["$.memo"].example_hashes == [example_hash("Annual plan")]


def test_store_examples_false():
    shape = infer_shape(INVOICES, store_examples=False)
    assert all(info.example_hashes == [] for info in shape.paths.values())
    assert shape.paths["$.data[].amount"].type_counts == {"int": 3}


def test_type_info_properties_not_serialized():
    info = TypeInfo(type_counts={"int": 2, "null": 1})
    assert info.types == frozenset({"int", "null"})
    assert info.count == 3
    assert set(info.model_dump()) == {"type_counts", "item_count", "example_hashes"}
