"""Finance digest for the morning stand-up."""

from hub.clients import fetch_charges


def largest_charge():
    rows = fetch_charges()
    if not rows:
        return None
    top = max(rows, key=lambda row: row["amount_cents"])
    return {"id": top["id"], "amount": f"{top['amount_cents'] / 100:.2f} {top['currency']}"}
