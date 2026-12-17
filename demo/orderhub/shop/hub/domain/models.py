"""Typed records shared by the services."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Parcel:
    id: str
    order: str
    mass_kg: float
    zone: str


@dataclass(frozen=True)
class Charge:
    id: str
    amount_cents: int
    currency: str


@dataclass(frozen=True)
class Customer:
    id: str
    name: str
    tier: str
