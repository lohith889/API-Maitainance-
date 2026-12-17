"""Truck loading plan: the heaviest parcels go in first."""

from hub.clients.shipping import ShippingClient

MAX_PARCEL_KG = 10.0


def loading_order(client=None):
    parcels = (client or ShippingClient()).parcels()
    return [p.id for p in sorted(parcels, key=lambda p: p.mass_kg, reverse=True)]


def needs_forklift(client=None):
    return [p.id for p in (client or ShippingClient()).parcels() if p.mass_kg > MAX_PARCEL_KG]
