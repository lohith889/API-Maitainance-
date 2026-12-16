"""ParcelHub: a fake shipping API whose behaviour drifts between versions.

It is the external API of the agent-driven demo (``demo/agentic``). Unlike PayFlow, its drift is
not a simple rename, so a rule-based patch cannot follow it; the code has to be re-thought.

- v1: ``status``, ``weight_kg`` (a float in kilograms) and a nested ``destination`` object.
  Auth: header ``X-API-Key``. Paging: ``?page=`` and ``has_more``.
- v2: ``status`` is renamed ``state``; ``weight_kg`` becomes ``weight`` = ``{"value": 1200,
  "unit": "g"}`` (**grams**, not kilograms); ``destination`` is flattened into
  ``destination_city`` and ``destination_country``. Auth and paging as in v1.
- v3: as v2, but auth moves to ``Authorization: Bearer`` and paging to ``cursor`` /
  ``next_cursor``.

Run it with ``python -m uvicorn demo.agentic.parcelhub.app:app --port 8766``. Switch versions
with ``POST /__admin/version {"version": "v2"}``. The API key is ``$PARCELHUB_API_KEY``, default
``ph-demo-key``. The admin endpoints have no auth: this is a demo, never deploy it.
"""

import os
import re
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

VERSIONS = ("v1", "v2", "v3")
DEFAULT_API_KEY = "ph-demo-key"
DEFAULT_LIMIT = 2
MAX_LIMIT = 100

HEADER_AUTH_GONE = "X-API-Key is no longer supported; use the Authorization header"

# id, tracking number, carrier, weight in kg, status, city, country, shipped_at; in fixed order.
_SHIPMENTS = (
    ("sh_1", "PH1001", "swift", 1.2, "delivered", "Berlin", "DE", "2026-12-01T09:00:00Z"),
    ("sh_2", "PH1002", "nimbus", 0.5, "in_transit", "Paris", "FR", "2026-12-02T10:30:00Z"),
    ("sh_3", "PH1003", "swift", 2.3, "in_transit", "Munich", "DE", "2026-12-03T08:15:00Z"),
    ("sh_4", "PH1004", "nimbus", 4.0, "pending", "Lyon", "FR", "2026-12-04T14:45:00Z"),
    ("sh_5", "PH1005", "swift", 0.8, "delivered", "Berlin", "DE", "2026-12-05T16:20:00Z"),
)
_CURSOR_RE = re.compile(r"c(\d+)")


class VersionChange(BaseModel):
    version: Literal["v1", "v2", "v3"]


def _shipment(row: tuple, version: str) -> dict:
    shipment_id, tracking, carrier, weight_kg, status, city, country, shipped_at = row
    if version == "v1":
        return {
            "id": shipment_id,
            "tracking_number": tracking,
            "carrier": carrier,
            "weight_kg": weight_kg,
            "status": status,
            "destination": {"city": city, "country": country},
            "shipped_at": shipped_at,
        }
    return {
        "id": shipment_id,
        "tracking_number": tracking,
        "carrier": carrier,
        "weight": {"value": round(weight_kg * 1000), "unit": "g"},
        "state": status,
        "destination_city": city,
        "destination_country": country,
        "shipped_at": shipped_at,
    }


def _error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def _check_auth(request: Request, version: str) -> JSONResponse | None:
    """None if the request is authorized for this version, else the 401 response."""
    key = os.environ.get("PARCELHUB_API_KEY", DEFAULT_API_KEY)
    if version in ("v1", "v2"):
        if request.headers.get("x-api-key") == key:
            return None
        return _error(401, "invalid api key")
    if request.headers.get("authorization") == f"Bearer {key}":
        return None
    if "x-api-key" in request.headers:
        return _error(401, HEADER_AUTH_GONE)
    return _error(401, "invalid api key")


def _positive_int(request: Request, name: str, default: int) -> int | None:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 1 else None


def create_app(version: str = "v1") -> FastAPI:
    """A ParcelHub app serving ``version`` (it can be switched later via /__admin/version)."""
    if version not in VERSIONS:
        raise ValueError(f"unknown ParcelHub version {version!r}; expected one of {VERSIONS}")
    app = FastAPI(
        title="ParcelHub (DriftPilot agentic demo provider)",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.version = version

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/__admin/version")
    def get_version(request: Request) -> dict:
        return {"version": request.app.state.version}

    @app.post("/__admin/version")
    def set_version(change: VersionChange, request: Request) -> dict:
        request.app.state.version = change.version
        return {"version": change.version}

    @app.get("/shipments")
    def list_shipments(request: Request):
        current = request.app.state.version
        denied = _check_auth(request, current)
        if denied is not None:
            return denied

        limit = _positive_int(request, "limit", DEFAULT_LIMIT)
        if limit is None:
            return _error(422, "limit must be a positive integer")
        limit = min(limit, MAX_LIMIT)
        rows = [_shipment(row, current) for row in _SHIPMENTS]

        if current in ("v1", "v2"):
            page = _positive_int(request, "page", 1)
            if page is None:
                return _error(422, "page must be a positive integer")
            start = (page - 1) * limit
            return {
                "data": rows[start : start + limit],
                "page": page,
                "has_more": start + limit < len(rows),
            }

        # v3: opaque cursors "c<start index>"; page is ignored.
        cursor = request.query_params.get("cursor")
        start = 0
        if cursor is not None:
            match = _CURSOR_RE.fullmatch(cursor)
            if match is None:
                return _error(400, "invalid cursor")
            start = int(match.group(1))
        end = start + limit
        return {
            "data": rows[start:end],
            "next_cursor": f"c{end}" if end < len(rows) else None,
        }

    return app


app = create_app()
