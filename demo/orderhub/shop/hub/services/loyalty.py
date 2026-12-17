"""Loyalty programme lists."""

from hub.services.directory import customers


def vip_names():
    return sorted(c.name for c in customers() if c.tier == "gold")
