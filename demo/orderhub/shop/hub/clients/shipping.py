"""Carrier API: parcels waiting at the dock."""

from hub.domain.models import Parcel

BASE = "http://127.0.0.1:8770/shipping"


class ShippingClient:
    def __init__(self, timeout=5.0):
        self.timeout = timeout

    def fetch_rows(self):
        import httpx

        with httpx.Client(base_url=BASE, timeout=self.timeout) as client:
            response = client.get("/parcels")
            response.raise_for_status()
            return response.json()

    def parcels(self):
        return [to_parcel(row) for row in self.fetch_rows()]


def to_parcel(row):
    return Parcel(id=row["id"], order=row["order"], mass_kg=row["mass_kg"], zone=row["zone"])
