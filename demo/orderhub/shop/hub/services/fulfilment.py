"""Can an order ship today? Uses live warehouse stock."""

import asyncio

from hub.clients.inventory import fetch_stock

REORDER_BELOW = 5


def stock_levels():
    return {row["sku"]: row["qty"] for row in asyncio.run(fetch_stock())}


def can_fulfil(lines):
    levels = stock_levels()
    return all(levels.get(sku, 0) >= qty for sku, qty in lines.items())


def reorder_list():
    return sorted(sku for sku, qty in stock_levels().items() if qty < REORDER_BELOW)
