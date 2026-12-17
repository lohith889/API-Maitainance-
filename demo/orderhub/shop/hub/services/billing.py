"""Revenue per currency, in minor units (cents)."""

from hub.services.ledger import load_charges


def revenue_by_currency():
    totals = {}
    for charge in load_charges():
        totals[charge.currency] = totals.get(charge.currency, 0) + charge.amount_cents
    return dict(sorted(totals.items()))
