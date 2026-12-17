"""Tax API: sales tax rates by region."""

BASE = "http://127.0.0.1:8770/tax"


def fetch_rates():
    import httpx

    return httpx.get(BASE + "/rates", timeout=5).json()
