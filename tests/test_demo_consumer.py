"""The demo consumer (CLAUDE.md section 5.2) against each provider version."""

from __future__ import annotations

import importlib.util
import itertools
from types import ModuleType

import httpx
import pytest
from conftest import DEMO_DIR

_counter = itertools.count()


@pytest.fixture
def billing(clean_env) -> ModuleType:
    """billing.py imported by file path under a unique module name (it reads env at import)."""
    path = DEMO_DIR / "consumer" / "billing.py"
    name = f"billing_under_test_{next(_counter)}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_consumer(billing: ModuleType, client):
    invoices = billing.fetch_invoices(client)
    return billing.totals_by_customer(invoices), billing.invoice_labels(invoices)


def test_consumer_v1_results(billing, provider):
    totals, labels = run_consumer(billing, provider("v1"))
    assert totals == {"cus_A": 2500, "cus_B": 2300}
    assert labels == ["INV-1001", "INV-1002", "INV-1003", "INV-1004", "INV-1005"]


def test_consumer_breaks_on_v2(billing, provider):
    with pytest.raises(KeyError):
        run_consumer(billing, provider("v2"))


def test_consumer_breaks_on_v3(billing, provider):
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        run_consumer(billing, provider("v3"))
    assert excinfo.value.response.status_code == 401
