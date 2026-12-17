"""Prices including sales tax."""

from hub.clients.tax import fetch_rates


def tax_rate(region):
    for row in fetch_rates():
        if row["region"] == region:
            return row["rate_pct"] / 100
    raise KeyError(f"no tax rate for {region}")


def gross(net, region):
    return round(net * (1 + tax_rate(region)), 2)
