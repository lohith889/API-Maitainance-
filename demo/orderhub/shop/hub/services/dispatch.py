"""Shipping cost for the parcels waiting at the dock."""

from hub.clients.shipping import ShippingClient

BASE_FEE = 4.00
RATE_PER_KG = 1.20
SURCHARGE = {"US": 1.5}


def parcel_cost(parcel):
    cost = BASE_FEE + RATE_PER_KG * parcel.mass_kg
    return round(cost * SURCHARGE.get(parcel.zone, 1.0), 2)


def dock_report(client=None):
    parcels = (client or ShippingClient()).parcels()
    return {
        "parcels": len(parcels),
        "total_kg": round(sum(p.mass_kg for p in parcels), 3),
        "shipping_cost": round(sum(parcel_cost(p) for p in parcels), 2),
    }
