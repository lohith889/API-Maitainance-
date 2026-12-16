"""Phase 1: contracts, their deterministic serialization and the on-disk store."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from driftpilot.contract import (
    AuthObservation,
    Contract,
    ContractError,
    ContractStore,
    PaginationInfo,
    utc_timestamp,
)
from driftpilot.shape import infer_shape, merge_shapes

V1_PAGE = {
    "data": [
        {"id": "in_1", "number": "1001", "customer_id": "cus_A", "amount": 1200, "memo": "x"},
        {"id": "in_2", "number": "1002", "customer_id": "cus_B", "amount": 2000, "memo": "y"},
    ],
    "page": 1,
    "has_more": True,
}
V2_PAGE = {
    "data": [
        {"id": "in_1", "number": 1001, "customer_id": "cus_A", "amount_due": 1200,
         "currency": "usd"},
    ],
    "page": 1,
    "has_more": True,
}
NOW = datetime(2026, 12, 16, 9, 30, 0, tzinfo=timezone.utc)


def make_contract(
    api: str = "payflow",
    endpoint_id: str = "list_invoices",
    *,
    doc: object = None,
    path: str | None = "/invoices",
    observed_at: str = "2026-12-16T09:30:00Z",
) -> Contract:
    return Contract(
        api=api,
        endpoint_id=endpoint_id,
        method="GET",
        path=path,
        status=200,
        shape=infer_shape(V1_PAGE if doc is None else doc),
        auth=AuthObservation(placement="query", name="api_key"),
        pagination=PaginationInfo(style="page", request_param="page", response_field="$.has_more"),
        sample_count=1,
        observed_at=observed_at,
    )


@pytest.fixture
def store(tmp_path: Path) -> ContractStore:
    return ContractStore(tmp_path / ".driftpilot")


# --------------------------------------------------------------------------- serialization


def test_roundtrip(store):
    contract = make_contract()
    written = store.save("baseline", contract)
    assert written == store.path_for("baseline", "payflow", "list_invoices")
    loaded = store.load("baseline", "payflow", "list_invoices")
    assert loaded == contract
    assert loaded.schema_version == 1
    assert loaded.shape.paths["$.data[].amount"].type_counts == {"int": 2}

    # Optional fields survive too: an unreachable webhook-style contract.
    odd = Contract(
        api="payflow",
        endpoint_id="invoice_paid",
        method="POST",
        path=None,
        status=None,
        error="connection_error",
        shape=merge_shapes(),
        auth=AuthObservation(placement="none"),
        pagination=PaginationInfo(style="none"),
        sample_count=0,
        observed_at="2026-12-16T09:30:00Z",
    )
    store.save("observed", odd)
    assert store.load("observed", "payflow", "invoice_paid") == odd


def test_deterministic_bytes(store, tmp_path):
    contract = make_contract()
    first = store.save("baseline", contract).read_bytes()
    second = store.save("baseline", contract).read_bytes()
    assert first == second

    assert first.endswith(b"\n") and not first.endswith(b"\n\n")
    assert b"\r\n" not in first
    text = first.decode("utf-8")
    data = json.loads(text)
    # Exactly the specified format: sorted keys, indent 2, trailing newline.
    assert text == json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    assert list(data) == sorted(data)

    # Equal contracts give byte-identical files, whatever order their dicts were built in.
    reordered = {"has_more": True, "page": 1, "data": list(reversed(V1_PAGE["data"]))}
    twin = make_contract(doc=reordered)
    assert twin == contract
    other = ContractStore(tmp_path / "other")
    assert other.save("baseline", twin).read_bytes() == first


def test_non_ascii_written_as_utf8(store):
    contract = make_contract(path="/reçus/été")
    data = store.save("baseline", contract).read_bytes()
    assert "/reçus/été".encode() in data  # ensure_ascii=False: real UTF-8, not \u escapes
    assert store.load("baseline", "payflow", "list_invoices") == contract


def test_utc_timestamp():
    assert utc_timestamp(NOW) == "2026-12-16T09:30:00Z"
    # Aware datetimes in another zone are converted; naive ones are taken as UTC.
    plus_two = datetime.fromisoformat("2026-12-16T11:30:00+02:00")
    assert utc_timestamp(plus_two) == "2026-12-16T09:30:00Z"
    assert utc_timestamp(datetime(2026, 12, 16, 9, 30)) == "2026-12-16T09:30:00Z"
    assert utc_timestamp().endswith("Z")


# --------------------------------------------------------------------------- layout


def test_layout_paths(store, tmp_path):
    state = tmp_path / ".driftpilot"
    assert store.state_dir == state
    assert store.path_for("baseline", "payflow", "list_invoices") == (
        state / "baseline" / "payflow" / "list_invoices.json"
    )
    assert store.path_for("observed", "payflow", "list_invoices") == (
        state / "observed" / "payflow" / "list_invoices.json"
    )


def test_invalid_kind_and_names_rejected(store):
    with pytest.raises(ValueError):
        store.path_for("history", "payflow", "list_invoices")
    for api, endpoint_id in (("../evil", "x"), ("payflow", "../../x"), ("Pay", "x"), ("p", "")):
        with pytest.raises(ContractError):
            store.path_for("baseline", api, endpoint_id)


def test_load_missing_returns_none(store):
    assert store.load("baseline", "payflow", "list_invoices") is None
    assert store.all("baseline") == []


# --------------------------------------------------------------------------- errors


def test_unknown_schema_version_raises(store):
    path = store.save("baseline", make_contract())
    data = json.loads(path.read_text(encoding="utf-8"))
    data["schema_version"] = 2
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ContractError, match="schema_version"):
        store.load("baseline", "payflow", "list_invoices")

    with pytest.raises(ValidationError):
        Contract(**{**make_contract().model_dump(), "schema_version": 2})


def test_corrupt_files_raise_contract_error(store):
    path = store.save("baseline", make_contract())
    for bad in (b"{not json", b"[1, 2]", b"\xff\xfe", json.dumps({"schema_version": 1}).encode()):
        path.write_bytes(bad)
        with pytest.raises(ContractError, match="list_invoices"):
            store.load("baseline", "payflow", "list_invoices")


def test_contract_in_wrong_file_raises(store):
    contract = make_contract(endpoint_id="other_endpoint")
    path = store.path_for("baseline", "payflow", "list_invoices")
    path.parent.mkdir(parents=True)
    path.write_bytes(store.save("observed", contract).read_bytes())
    with pytest.raises(ContractError, match="other_endpoint"):
        store.load("baseline", "payflow", "list_invoices")


# --------------------------------------------------------------------------- all & accept


def test_all_sorted(store):
    for api, endpoint_id in (("zeta", "a"), ("alpha", "b"), ("alpha", "a"), ("beta", "c")):
        store.save("observed", make_contract(api, endpoint_id))
    store.save("baseline", make_contract("only", "baseline"))

    found = [(c.api, c.endpoint_id) for c in store.all("observed")]
    assert found == [("alpha", "a"), ("alpha", "b"), ("beta", "c"), ("zeta", "a")]
    assert [(c.api, c.endpoint_id) for c in store.all("baseline")] == [("only", "baseline")]


def test_accept_moves_baseline_to_history(store, tmp_path):
    old = make_contract(observed_at="2026-12-01T00:00:00Z")
    new = make_contract(doc=V2_PAGE, observed_at="2026-12-16T09:00:00Z")
    baseline_path = store.save("baseline", old)
    old_bytes = baseline_path.read_bytes()
    observed_path = store.save("observed", new)
    new_bytes = observed_path.read_bytes()

    moved = store.accept(now=NOW)

    history_path = (
        tmp_path / ".driftpilot" / "history" / "20261216T093000Z" / "payflow" / "list_invoices.json"
    )
    assert history_path.read_bytes() == old_bytes
    assert store.load("baseline", "payflow", "list_invoices") == new
    assert baseline_path.read_bytes() == new_bytes
    assert not observed_path.exists()
    assert store.load("observed", "payflow", "list_invoices") is None
    assert moved == [history_path, baseline_path]


def test_accept_without_previous_baseline(store, tmp_path):
    contract = make_contract()
    observed_path = store.save("observed", contract)

    moved = store.accept(now=NOW)

    baseline_path = store.path_for("baseline", "payflow", "list_invoices")
    assert moved == [baseline_path]
    assert store.load("baseline", "payflow", "list_invoices") == contract
    assert not observed_path.exists()
    assert not (tmp_path / ".driftpilot" / "history").exists()
    # Nothing left to accept.
    assert store.accept(now=NOW) == []


def test_accept_filters_by_api_and_endpoint(store):
    for api, endpoint_id in (("payflow", "a"), ("payflow", "b"), ("other", "a")):
        store.save("observed", make_contract(api, endpoint_id))

    assert store.accept("payflow", "a", now=NOW) == [store.path_for("baseline", "payflow", "a")]
    assert [(c.api, c.endpoint_id) for c in store.all("observed")] == [
        ("other", "a"),
        ("payflow", "b"),
    ]
    assert store.accept(endpoint_id="a", now=NOW) == [store.path_for("baseline", "other", "a")]
    assert store.accept(api="payflow", now=NOW) == [store.path_for("baseline", "payflow", "b")]
    assert store.all("observed") == []


def test_accept_refuses_to_overwrite_history(store):
    store.save("baseline", make_contract(observed_at="2026-12-01T00:00:00Z"))
    store.save("observed", make_contract(doc=V2_PAGE))
    store.accept(now=NOW)
    # Same second again: archiving would overwrite the first history entry.
    store.save("observed", make_contract(observed_at="2026-12-17T00:00:00Z"))
    before = store.load("baseline", "payflow", "list_invoices")
    with pytest.raises(ContractError, match="history"):
        store.accept(now=NOW)
    # Nothing moved.
    assert store.load("baseline", "payflow", "list_invoices") == before
    assert store.load("observed", "payflow", "list_invoices") is not None


def test_accept_validates_observed_before_moving(store):
    store.save("baseline", make_contract())
    observed = store.save("observed", make_contract(doc=V2_PAGE))
    observed.write_bytes(b"{broken")
    with pytest.raises(ContractError):
        store.accept(now=NOW)
    assert store.load("baseline", "payflow", "list_invoices") == make_contract()
