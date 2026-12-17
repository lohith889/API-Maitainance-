"""Checkout totals for a cart."""

from hub.services.pricing import gross


def cart_total(lines, region):
    """lines: [(unit_price, quantity), ...]"""
    return round(sum(gross(price * quantity, region) for price, quantity in lines), 2)
