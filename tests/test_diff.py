"""Phase 3: the diff engine (CLAUDE.md section 4.7)."""

from __future__ import annotations

import json
import re

from driftpilot.contract import AuthObservation, Contract, PaginationInfo
from driftpilot.diff import Change, ChangeKind, diff_contracts
from driftpilot.shape import Shape, TypeInfo, infer_shape, merge_shapes

QUERY_AUTH = AuthObservation(placement="query", name="api_key")
NO_PAGINATION = PaginationInfo(style="none")


def make_contract(
    *docs,
    status: int | None = 200,
    error: str | None = None,
    auth: AuthObservation = QUERY_AUTH,
    pagination: PaginationInfo = NO_PAGINATION,
    shape: Shape | None = None,
) -> Contract:
    if shape is None:
        shape = merge_shapes(*(infer_shape(doc) for doc in docs)) if docs else Shape(
            samples=0, paths={}
        )
    return Contract(
        api="payflow",
        endpoint_id="list_invoices",
        method="GET",
        path="/invoices",
        status=status,
        error=error,
        shape=shape,
        auth=auth,
        pagination=pagination,
        sample_count=len(docs),
        observed_at="2026-12-16T09:30:00Z",
    )


def kinds(changes: list[Change]) -> list[tuple[str, str | None]]:
    return [(c.kind, c.path) for c in changes]


def of_kind(changes: list[Change], kind: ChangeKind) -> list[Change]:
    return [c for c in changes if c.kind == kind]


def test_identical_contracts_no_changes():
    doc = {"data": [{"id": "a", "amount": 1}], "has_more": False}
    assert diff_contracts(make_contract(doc), make_contract(doc)) == []


def test_field_added_and_removed():
    old = make_contract({"data": [{"id": "a", "memo": "hello"}]})
    new = make_contract({"data": [{"id": "a", "currency": "usd", "tax": 3}]})
    changes = diff_contracts(old, new)
    assert kinds(changes) == [
        ("field_added", "$.data[].currency"),
        ("field_added", "$.data[].tax"),
        ("field_removed", "$.data[].memo"),
    ]
    removed = of_kind(changes, "field_removed")[0]
    assert removed.old == ["str"] and removed.new is None
    added = of_kind(changes, "field_added")[0]
    assert added.old is None and added.new == ["str"]


def test_type_changed():
    old = make_contract({"data": [{"number": "1001"}, {"number": "1002"}]})
    new = make_contract({"data": [{"number": 1001}, {"number": 1002}]})
    changes = diff_contracts(old, new)
    assert kinds(changes) == [("type_changed", "$.data[].number")]
    assert changes[0].old == ["str"] and changes[0].new == ["int"]


def test_type_changed_ignores_null():
    old = make_contract({"a": "x"})
    new = make_contract({"a": 5}, {"a": None})
    (change,) = of_kind(diff_contracts(old, new), "type_changed")
    assert change.old == ["str"] and change.new == ["int"]


def test_became_nullable():
    old = make_contract({"data": [{"note": "a"}, {"note": "b"}]})
    new = make_contract({"data": [{"note": "a"}, {"note": None}]})
    changes = diff_contracts(old, new)
    assert kinds(changes) == [("became_nullable", "$.data[].note")]
    assert changes[0].old == ["str"] and changes[0].new == ["null", "str"]


def test_presence_dropped():
    old = make_contract({"data": [{"id": 1, "tip": 1}, {"id": 2, "tip": 2}]})
    new = make_contract({"data": [{"id": 1, "tip": 1}, {"id": 2}]})
    changes = diff_contracts(old, new)
    assert kinds(changes) == [("presence_dropped", "$.data[].tip")]
    assert changes[0].old == 1.0 and changes[0].new == 0.5


def test_presence_drop_threshold_and_total_loss():
    old = make_contract({"data": [{"id": 1, "tip": 1}, {"id": 2, "tip": 2}]})
    gone = make_contract({"data": [{"id": 1}, {"id": 2}]})
    # Presence 0 is a removal, not a presence drop.
    assert kinds(diff_contracts(old, gone)) == [("field_removed", "$.data[].tip")]
    # An already optional field is not reported again when it stays optional.
    optional = make_contract({"data": [{"id": 1, "tip": 1}, {"id": 2}]})
    assert diff_contracts(optional, optional) == []


def test_collapse_removed_object():
    customer = {"id": "c1", "name": "Ann", "email": "ann@example.com"}
    old = make_contract({"data": [{"id": 1, "customer": customer}]})
    new = make_contract({"data": [{"id": 1}]})
    changes = diff_contracts(old, new)
    assert kinds(changes) == [("field_removed", "$.data[].customer")]
    assert changes[0].old == ["object"]


def test_collapse_added_object():
    customer = {"id": "c1", "name": "Ann", "email": "ann@example.com"}
    old = make_contract({"data": [{"id": 1}]})
    new = make_contract({"data": [{"id": 1, "customer": customer}]})
    assert kinds(diff_contracts(old, new)) == [("field_added", "$.data[].customer")]


def test_empty_array_is_not_removal():
    old = make_contract({"data": [{"id": "a", "amount": 1}], "has_more": False})
    new = make_contract({"data": [], "has_more": False})
    assert diff_contracts(old, new) == []


def test_empty_array_in_baseline_is_not_addition():
    old = make_contract({"data": []})
    new = make_contract({"data": [{"id": "a", "amount": 1}]})
    assert diff_contracts(old, new) == []


def test_removed_array_reports_array_not_elements():
    old = make_contract({"data": [{"id": "a"}], "meta": {"x": 1}})
    new = make_contract({"meta": {"x": 1}})
    assert kinds(diff_contracts(old, new)) == [("field_removed", "$.data")]


def test_container_type_change_is_the_only_report():
    old = make_contract({"owner": {"id": "o1", "name": "x"}})
    new = make_contract({"owner": "o1"})
    assert kinds(diff_contracts(old, new)) == [("type_changed", "$.owner")]


def test_rename_detected():
    old = make_contract({"data": [{"id": "a", "amount": 1200}, {"id": "b", "amount": 2000}]})
    new = make_contract(
        {"data": [{"id": "a", "amount_due": 1200}, {"id": "b", "amount_due": 2000}]}
    )
    (change,) = diff_contracts(old, new)
    assert change.kind == "field_renamed"
    assert change.path == "$.data[].amount"
    assert change.new_path == "$.data[].amount_due"
    assert change.confidence >= 0.7
    assert change.old == ["int"] and change.new == ["int"]
    assert "type_change" not in change.details


def test_unrelated_not_paired():
    old = make_contract({"data": [{"id": "a", "memo": "Annual plan"}]})
    new = make_contract({"data": [{"id": "a", "currency": "usd"}]})
    assert kinds(diff_contracts(old, new)) == [
        ("field_added", "$.data[].currency"),
        ("field_removed", "$.data[].memo"),
    ]


def test_rename_low_confidence():
    old = make_contract({"customer_ref": "cus_A"})
    new = make_contract({"customer_reference": "ref-77"})
    (change,) = diff_contracts(old, new)
    assert change.kind == "field_renamed"
    assert 0.4 <= change.confidence < 0.7
    assert change.confidence == 0.4  # name containment 0.3 + sole pair 0.1, rounded


def test_rename_with_type_change():
    old = make_contract({"count": "3"})
    new = make_contract({"total_count": 3})
    (change,) = diff_contracts(old, new)
    assert change.kind == "field_renamed"
    assert change.path == "$.count" and change.new_path == "$.total_count"
    assert change.details["type_change"] == {"old": ["str"], "new": ["int"]}


def test_rename_requires_compatible_types():
    old = make_contract({"amount": 5})
    new = make_contract({"amount_label": "five"})
    assert kinds(diff_contracts(old, new)) == [
        ("field_added", "$.amount_label"),
        ("field_removed", "$.amount"),
    ]


def test_rename_greedy_uses_each_key_once():
    old = make_contract({"amount": 1200, "amount_tax": 12})
    new = make_contract({"amount_due": 1200, "amount_tax_due": 12})
    changes = diff_contracts(old, new)
    pairs = {(c.path, c.new_path) for c in of_kind(changes, "field_renamed")}
    assert pairs == {("$.amount", "$.amount_due"), ("$.amount_tax", "$.amount_tax_due")}


def test_rename_children_collapse_into_the_rename():
    old = make_contract({"customer": {"id": "c1", "name": "Ann"}})
    new = make_contract({"customers": {"id": "c1", "name": "Ann"}})
    changes = diff_contracts(old, new)
    assert [(c.kind, c.path, c.new_path) for c in changes] == [
        ("field_renamed", "$.customer", "$.customers")
    ]


def test_rename_threshold_uses_rounded_score():
    # Only pair (+0.1), name containment (+0.3), no shared hashes: 0.3 + 0.1 must read as 0.4.
    old = make_contract({"id": "x1", "tag": "aaa"})
    new = make_contract({"id": "x1", "tag_name": "bbb"})
    (change,) = diff_contracts(old, new)
    assert change.kind == "field_renamed" and change.confidence == 0.4


def test_v1_to_v2_exact(contract_for):
    changes = diff_contracts(contract_for("v1"), contract_for("v2"))
    assert [(c.kind, c.path, c.new_path) for c in changes] == [
        ("field_added", "$.data[].currency", None),
        ("field_removed", "$.data[].memo", None),
        ("field_renamed", "$.data[].amount", "$.data[].amount_due"),
        ("type_changed", "$.data[].number", None),
    ]
    renamed = of_kind(changes, "field_renamed")[0]
    assert renamed.confidence == 0.9
    number = of_kind(changes, "type_changed")[0]
    assert number.old == ["str"] and number.new == ["int"]


def test_v2_to_v3_auth_and_pagination(contract_for):
    changes = diff_contracts(contract_for("v2"), contract_for("v3"))
    assert [c.kind for c in changes] == ["auth_changed", "pagination_changed"]
    auth, pagination = changes
    assert auth.old == {"placement": "query", "name": "api_key", "scheme": None}
    assert auth.new == {"placement": "header", "name": "Authorization", "scheme": "Bearer"}
    assert pagination.old["style"] == "page" and pagination.new["style"] == "cursor"
    folded = {(f["kind"], f["path"]) for f in pagination.details["folded"]}
    assert folded == {
        ("field_removed", "$.page"),
        ("field_removed", "$.has_more"),
        ("field_added", "$.next_cursor"),
    }


def test_pagination_folding_only_when_pagination_changed():
    old = make_contract({"data": [], "has_more": True})
    new = make_contract({"data": []})
    assert kinds(diff_contracts(old, new)) == [("field_removed", "$.has_more")]


def test_pagination_folding_leaves_other_fields_alone():
    old = make_contract(
        {"data": [{"id": 1}], "has_more": True},
        pagination=PaginationInfo(style="page", request_param="page", response_field="$.has_more"),
    )
    new = make_contract(
        {"data": [{"id": 1, "extra": 1}], "next_cursor": None},
        pagination=PaginationInfo(
            style="cursor", request_param="cursor", response_field="$.next_cursor"
        ),
    )
    changes = diff_contracts(old, new)
    assert kinds(changes) == [
        ("field_added", "$.data[].extra"),
        ("pagination_changed", None),
    ]


def test_pagination_folding_by_response_field_path():
    old = make_contract(
        {"data": [], "paging": {"more": True}},
        pagination=PaginationInfo(style="page", request_param="page", response_field="$.paging"),
    )
    new = make_contract({"data": []}, pagination=NO_PAGINATION)
    (change,) = diff_contracts(old, new)
    assert change.kind == "pagination_changed"
    assert [(f["kind"], f["path"]) for f in change.details["folded"]] == [
        ("field_removed", "$.paging")
    ]


def test_endpoint_unreachable():
    old = make_contract({"data": [{"id": 1}]}, status=200)
    new = make_contract(status=401, error="auth_failed")
    (change,) = diff_contracts(old, new)
    assert change.kind == "endpoint_unreachable"
    assert change.old == 200
    assert change.new == {"status": 401, "error": "auth_failed"}


def test_endpoint_unreachable_connection_error_is_only_change():
    old = make_contract({"data": [{"id": 1}]}, status=200)
    new = make_contract(
        status=None, error="connection_error", auth=AuthObservation(placement="none")
    )
    (change,) = diff_contracts(old, new)
    assert change.kind == "endpoint_unreachable"
    assert change.new == {"status": None, "error": "connection_error"}


def test_status_changed():
    doc = {"data": [{"id": 1}]}
    changes = diff_contracts(make_contract(doc, status=200), make_contract(doc, status=202))
    assert [(c.kind, c.old, c.new) for c in changes] == [("status_changed", 200, 202)]


def test_auth_changed_alone():
    doc = {"data": [{"id": 1}]}
    new_auth = AuthObservation(placement="header", name="X-API-Key")
    changes = diff_contracts(make_contract(doc), make_contract(doc, auth=new_auth))
    assert [c.kind for c in changes] == ["auth_changed"]
    assert changes[0].new == {"placement": "header", "name": "X-API-Key", "scheme": None}


def test_deterministic_order_and_ids(contract_for):
    old, new = contract_for("v1"), contract_for("v2")
    first = diff_contracts(old, new)
    second = diff_contracts(old, new)
    assert first == second
    assert [c.model_dump_json() for c in first] == [c.model_dump_json() for c in second]
    assert all(re.fullmatch(r"[0-9a-f]{12}", c.id) for c in first)
    assert len({c.id for c in first}) == len(first)
    # Equal input, equal ids, even for a freshly built diff of the same contracts.
    assert [c.id for c in diff_contracts(contract_for("v1"), contract_for("v2"))] == [
        c.id for c in first
    ]


def test_sorted_by_kind_order_then_path():
    old = make_contract({"a": 1, "b": "x", "c": 1, "d": 1}, status=200)
    new = make_contract({"a": "s", "b": 2, "e": 1, "f": 1}, status=201)
    changes = diff_contracts(old, new)
    order = list(ChangeKind.__args__)  # type: ignore[attr-defined]
    keys = [(order.index(c.kind), c.path or "") for c in changes]
    assert keys == sorted(keys)


def test_change_id_formula():
    import hashlib

    old = make_contract({"data": [{"number": "1"}]})
    new = make_contract({"data": [{"number": 1}]})
    (change,) = diff_contracts(old, new)
    expected = hashlib.sha1(
        "|".join(
            [
                "payflow",
                "list_invoices",
                "type_changed",
                "$.data[].number",
                "",
                json.dumps(["str"], sort_keys=True),
                json.dumps(["int"], sort_keys=True),
            ]
        ).encode("utf-8")
    ).hexdigest()[:12]
    assert change.id == expected


def test_changes_contain_no_values():
    # S3: neither example values nor the stored example hashes may appear in a Change.
    secret_values = ["Annual plan", "cus_SECRET_A", "987654321"]
    old = make_contract(
        {
            "data": [
                {
                    "memo": secret_values[0],
                    "customer_ref": secret_values[1],
                    "number": secret_values[2],
                    "gone": "Annual plan",
                }
            ]
        }
    )
    new = make_contract(
        {"data": [{"customer_reference": secret_values[1], "number": int(secret_values[2])}]}
    )
    changes = diff_contracts(old, new)
    assert changes, "expected some changes to inspect"
    text = json.dumps([c.model_dump(mode="json") for c in changes])
    for value in secret_values:
        assert value not in text
    hashes = {
        h for shape in (old.shape, new.shape) for info in shape.paths.values()
        for h in info.example_hashes
    }
    assert hashes
    for digest in hashes:
        assert digest not in text


def test_diff_rejects_mismatched_endpoints():
    import pytest

    other = make_contract({"a": 1}).model_copy(update={"endpoint_id": "other"})
    with pytest.raises(ValueError):
        diff_contracts(make_contract({"a": 1}), other)


def test_type_info_hash_fixture_sanity():
    # The synthetic shapes above rely on infer_shape; make sure hashes exist for the rename tests.
    info = infer_shape({"a": "x"}).paths["$.a"]
    assert isinstance(info, TypeInfo) and info.example_hashes
