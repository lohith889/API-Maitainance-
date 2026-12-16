"""Phase 2: the fake PayFlow provider (CLAUDE.md section 5.1), through an in-process TestClient."""

from __future__ import annotations

import pytest
from conftest import DEMO_CONFIG_YAML, DEMO_DIR

from demo.provider import app as provider_module
from demo.provider.app import QUERY_AUTH_GONE, create_app

KEY = {"api_key": "demo-key"}
BEARER = {"Authorization": "Bearer demo-key"}
LABELS = ["1001", "1002", "1003", "1004", "1005"]


@pytest.fixture(autouse=True)
def _default_key(clean_env):
    """Every test here uses the default key unless it sets PAYFLOW_API_KEY itself."""


def _v1_v2_pages(client) -> list[dict]:
    return [
        client.get("/invoices", params={**KEY, "page": page, "limit": 2}).json()
        for page in (1, 2, 3)
    ]


def test_v1_pages(provider):
    client = provider("v1")
    first = client.get("/invoices", params={**KEY, "page": 1, "limit": 2})
    assert first.status_code == 200
    body = first.json()
    assert set(body) == {"data", "page", "has_more"}
    assert body["page"] == 1 and body["has_more"] is True
    assert len(body["data"]) == 2
    for invoice in body["data"]:
        assert set(invoice) == {"id", "number", "customer_id", "amount", "status", "memo"}
        assert isinstance(invoice["number"], str)
        assert isinstance(invoice["amount"], int)
    assert body["data"][0] == {
        "id": "in_1",
        "number": "1001",
        "customer_id": "cus_A",
        "amount": 1200,
        "status": "paid",
        "memo": "Annual plan",
    }

    second, third = (
        client.get("/invoices", params={**KEY, "page": page, "limit": 2}).json()
        for page in (2, 3)
    )
    assert second["has_more"] is True and len(second["data"]) == 2
    assert third["page"] == 3 and third["has_more"] is False
    assert len(third["data"]) == 1 and third["data"][0]["id"] == "in_5"

    # Defaults: page 1, limit 2.
    assert client.get("/invoices", params=KEY).json() == body


def test_v1_full_data_matches_spec(provider):
    invoices = [inv for page in _v1_v2_pages(provider("v1")) for inv in page["data"]]
    assert [inv["id"] for inv in invoices] == ["in_1", "in_2", "in_3", "in_4", "in_5"]
    assert [inv["number"] for inv in invoices] == LABELS
    assert [inv["customer_id"] for inv in invoices] == ["cus_A", "cus_B", "cus_A", "cus_B", "cus_A"]
    assert [inv["amount"] for inv in invoices] == [1200, 2000, 800, 300, 500]
    assert [inv["status"] for inv in invoices] == ["paid", "open", "paid", "void", "open"]
    assert [inv["memo"] for inv in invoices] == [
        "Annual plan",
        "Seats x4",
        "Overage",
        "Credit adjustment",
        "Add-on",
    ]
    totals: dict[str, int] = {}
    for inv in invoices:
        totals[inv["customer_id"]] = totals.get(inv["customer_id"], 0) + inv["amount"]
    assert totals == {"cus_A": 2500, "cus_B": 2300}


def test_v2_fields(provider):
    pages = _v1_v2_pages(provider("v2"))
    assert [p["has_more"] for p in pages] == [True, True, False]
    invoices = [inv for page in pages for inv in page["data"]]
    assert len(invoices) == 5
    for invoice in invoices:
        assert set(invoice) == {"id", "number", "customer_id", "amount_due", "status", "currency"}
        assert isinstance(invoice["number"], int)
        assert invoice["currency"] == "usd"
        assert "memo" not in invoice and "amount" not in invoice
    assert [inv["number"] for inv in invoices] == [int(n) for n in LABELS]
    assert [inv["amount_due"] for inv in invoices] == [1200, 2000, 800, 300, 500]


def test_v3_auth_and_cursor(provider):
    client = provider("v3")

    rejected = client.get("/invoices", params={**KEY, "limit": 2})
    assert rejected.status_code == 401
    assert rejected.json() == {"error": QUERY_AUTH_GONE}
    assert QUERY_AUTH_GONE == (
        "api_key query parameter is no longer supported; use the Authorization header"
    )

    cursors, invoices = [], []
    params: dict = {"limit": 2}
    for _ in range(5):
        response = client.get("/invoices", params=params, headers=BEARER)
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"data", "next_cursor"}  # no page / has_more in v3
        invoices += body["data"]
        cursors.append(body["next_cursor"])
        if body["next_cursor"] is None:
            break
        params = {"limit": 2, "cursor": body["next_cursor"]}
    assert cursors == ["c2", "c4", None]
    assert [inv["id"] for inv in invoices] == ["in_1", "in_2", "in_3", "in_4", "in_5"]
    assert all("amount_due" in inv and isinstance(inv["number"], int) for inv in invoices)

    # v3 ignores page; a bad cursor is a 400.
    page_two = client.get("/invoices", params={"page": 2, "limit": 2}, headers=BEARER).json()
    assert page_two["data"][0]["id"] == "in_1"
    bad = client.get("/invoices", params={"cursor": "zz"}, headers=BEARER)
    assert bad.status_code == 400


def test_admin_switch(provider):
    client = provider("v1")
    assert client.get("/__admin/version").json() == {"version": "v1"}

    switched = client.post("/__admin/version", json={"version": "v2"})
    assert switched.status_code == 200
    assert switched.json() == {"version": "v2"}
    assert client.get("/__admin/version").json() == {"version": "v2"}
    assert client.app.state.version == "v2"
    first = client.get("/invoices", params=KEY).json()["data"][0]
    assert "amount_due" in first and "amount" not in first

    for bad_body in ({"version": "v9"}, {}, {"version": 2}, ["v2"]):
        assert client.post("/__admin/version", json=bad_body).status_code == 422
    assert client.post("/__admin/version", content=b"not json").status_code == 422
    assert client.get("/__admin/version").json() == {"version": "v2"}


def test_bad_key_401(provider, monkeypatch):
    for version in ("v1", "v2"):
        client = provider(version)
        for params in ({"api_key": "wrong"}, {}):
            response = client.get("/invoices", params=params)
            assert response.status_code == 401
            assert response.json() == {"error": "invalid api key"}
        # The header is not accepted before v3.
        assert client.get("/invoices", headers=BEARER).status_code == 401

    v3 = provider("v3")
    for headers in ({"Authorization": "Bearer wrong"}, {"X-API-Key": "demo-key"}, {}):
        response = v3.get("/invoices", headers=headers)
        assert response.status_code == 401
        assert response.json() == {"error": "invalid api key"}

    # The key comes from PAYFLOW_API_KEY, read on each request.
    monkeypatch.setenv("PAYFLOW_API_KEY", "rotated-key")
    v1 = provider("v1")
    assert v1.get("/invoices", params=KEY).status_code == 401
    assert v1.get("/invoices", params={"api_key": "rotated-key"}).status_code == 200


def test_healthz_and_app_factory(provider):
    response = provider("v3").get("/healthz")
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert provider_module.app.state.version == "v1"
    assert create_app("v2").state.version == "v2"
    with pytest.raises(ValueError):
        create_app("v4")


def test_bad_paging_params_rejected(provider):
    client = provider("v1")
    for params in ({"page": 0}, {"page": "x"}, {"limit": 0}, {"limit": "-1"}):
        assert client.get("/invoices", params={**KEY, **params}).status_code == 422


def test_demo_config_file_matches_spec():
    # demo/driftpilot.yaml must stay identical to the CLAUDE.md section 5.3 config.
    assert (DEMO_DIR / "driftpilot.yaml").read_text(encoding="utf-8") == DEMO_CONFIG_YAML
