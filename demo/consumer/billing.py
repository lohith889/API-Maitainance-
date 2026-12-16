"""Sample PayFlow consumer: syncs invoices and computes per-customer totals."""
import os

import httpx

API_KEY = os.environ.get("PAYFLOW_API_KEY", "demo-key")


def make_client() -> httpx.Client:
    base_url = os.environ.get("PAYFLOW_BASE_URL", "http://127.0.0.1:8765")
    return httpx.Client(base_url=base_url, timeout=10)


def fetch_invoices(client: httpx.Client) -> list[dict]:
    invoices = []
    page = 1
    while True:
        resp = client.get("/invoices", params={"api_key": API_KEY, "page": page, "limit": 2})
        resp.raise_for_status()
        body = resp.json()
        invoices.extend(body["data"])
        if not body["has_more"]:
            break
        page += 1
    return invoices


def totals_by_customer(invoices: list[dict]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for inv in invoices:
        totals[inv["customer_id"]] = totals.get(inv["customer_id"], 0) + inv["amount"]
    return totals


def invoice_labels(invoices: list[dict]) -> list[str]:
    return ["INV-" + inv["number"] for inv in invoices]


def main() -> None:
    with make_client() as client:
        invoices = fetch_invoices(client)
    print(totals_by_customer(invoices))
    print(invoice_labels(invoices))


if __name__ == "__main__":
    main()
