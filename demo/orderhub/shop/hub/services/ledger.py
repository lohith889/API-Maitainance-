"""Turns raw payment rows into typed charges."""

from hub.clients import fetch_charges
from hub.domain.models import Charge


def load_charges():
    return [Charge(row["id"], row["amount_cents"], row["currency"]) for row in fetch_charges()]
