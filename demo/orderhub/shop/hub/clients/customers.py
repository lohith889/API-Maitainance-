"""CRM API: customer records."""

BASE = "http://127.0.0.1:8770/customers"


def fetch_customers():
    import httpx

    response = httpx.get(f"{BASE}/customers", timeout=5)
    response.raise_for_status()
    return response.json()
