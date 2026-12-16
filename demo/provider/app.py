"""PayFlow: a fake payments API whose behaviour drifts between versions (CLAUDE.md section 5.1).

- v1: ``amount``, ``number`` as a string, ``memo``; auth ``?api_key=``; ``?page=`` + ``has_more``.
- v2: ``amount`` renamed ``amount_due``, ``number`` becomes an int, ``memo`` dropped, ``currency``
  added. Auth and pagination as in v1.
- v3: as v2, but auth moves to ``Authorization: Bearer`` and pagination to ``cursor`` /
  ``next_cursor``.

Run it with ``python -m uvicorn demo.provider.app:app --port 8765``. Switch versions with
``POST /__admin/version {"version": "v2"}``. The API key is ``$PAYFLOW_API_KEY``, default
``demo-key``. The admin endpoints have no auth: this is a demo, never deploy it.
"""

import os
import re
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

VERSIONS = ("v1", "v2", "v3")
DEFAULT_API_KEY = "demo-key"
DEFAULT_LIMIT = 2
MAX_LIMIT = 100

QUERY_AUTH_GONE = "api_key query parameter is no longer supported; use the Authorization header"

# id, number, customer_id, amount, status, memo; in fixed order.
_INVOICES = (
    ("in_1", 1001, "cus_A", 1200, "paid", "Annual plan"),
    ("in_2", 1002, "cus_B", 2000, "open", "Seats x4"),
    ("in_3", 1003, "cus_A", 800, "paid", "Overage"),
    ("in_4", 1004, "cus_B", 300, "void", "Credit adjustment"),
    ("in_5", 1005, "cus_A", 500, "open", "Add-on"),
)
_CURSOR_RE = re.compile(r"c(\d+)")


class VersionChange(BaseModel):
    version: Literal["v1", "v2", "v3"]


def _invoice(row: tuple, version: str) -> dict:
    invoice_id, number, customer_id, amount, status, memo = row
    if version == "v1":
        return {
            "id": invoice_id,
            "number": str(number),
            "customer_id": customer_id,
            "amount": amount,
            "status": status,
            "memo": memo,
        }
    return {
        "id": invoice_id,
        "number": number,
        "customer_id": customer_id,
        "amount_due": amount,
        "status": status,
        "currency": "usd",
    }


def _error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


def _check_auth(request: Request, version: str) -> JSONResponse | None:
    """None if the request is authorized for this version, else the 401 response."""
    key = os.environ.get("PAYFLOW_API_KEY", DEFAULT_API_KEY)
    if version in ("v1", "v2"):
        if request.query_params.get("api_key") == key:
            return None
        return _error(401, "invalid api key")
    if request.headers.get("authorization") == f"Bearer {key}":
        return None
    if "api_key" in request.query_params:
        return _error(401, QUERY_AUTH_GONE)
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
    """A PayFlow app serving ``version`` (it can be switched later via /__admin/version)."""
    if version not in VERSIONS:
        raise ValueError(f"unknown PayFlow version {version!r}; expected one of {VERSIONS}")
    app = FastAPI(
        title="PayFlow (DriftPilot demo provider)",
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

    @app.get("/invoices")
    def list_invoices(request: Request):
        current = request.app.state.version
        denied = _check_auth(request, current)
        if denied is not None:
            return denied

        limit = _positive_int(request, "limit", DEFAULT_LIMIT)
        if limit is None:
            return _error(422, "limit must be a positive integer")
        limit = min(limit, MAX_LIMIT)
        rows = [_invoice(row, current) for row in _INVOICES]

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
