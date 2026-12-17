"""Payments API: settled card charges."""

BASE = "http://127.0.0.1:8770/payments"


def fetch_charges():
    import httpx

    response = httpx.get(BASE + "/charges", params={"status": "succeeded"}, timeout=5)
    response.raise_for_status()
    return response.json()
