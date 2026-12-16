"""ShipDesk dispatch board: pulls shipments from the ParcelHub API and summarizes them."""
import os

import httpx

API_KEY = os.environ.get("PARCELHUB_API_KEY", "ph-demo-key")


def make_client() -> httpx.Client:
    base_url = os.environ.get("PARCELHUB_BASE_URL", "http://127.0.0.1:8766")
    return httpx.Client(base_url=base_url, timeout=10)


def fetch_shipments(client: httpx.Client) -> list[dict]:
    shipments = []
    page = 1
    while True:
        resp = client.get(
            "/shipments",
            params={"page": page, "limit": 2},
            headers={"X-API-Key": API_KEY},
        )
        resp.raise_for_status()
        body = resp.json()
        shipments.extend(body["data"])
        if not body["has_more"]:
            break
        page += 1
    return shipments


def weight_by_carrier(shipments: list[dict]) -> dict[str, float]:
    """Total weight in kilograms per carrier."""
    totals: dict[str, float] = {}
    for shipment in shipments:
        carrier = shipment["carrier"]
        totals[carrier] = totals.get(carrier, 0) + shipment["weight_kg"]
    return {carrier: round(total, 2) for carrier, total in totals.items()}


def shipments_per_country(shipments: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for shipment in shipments:
        country = shipment["destination"]["country"]
        counts[country] = counts.get(country, 0) + 1
    return counts


def open_labels(shipments: list[dict]) -> list[str]:
    """One label per shipment that is not delivered yet."""
    return [
        f'{shipment["tracking_number"]} -> {shipment["destination"]["city"]} ({shipment["status"]})'
        for shipment in shipments
        if shipment["status"] != "delivered"
    ]


def build_report(client: httpx.Client) -> dict:
    shipments = fetch_shipments(client)
    return {
        "weight_by_carrier": weight_by_carrier(shipments),
        "per_country": shipments_per_country(shipments),
        "open": open_labels(shipments),
    }
