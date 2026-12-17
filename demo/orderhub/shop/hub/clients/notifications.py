"""Messaging API: the customer notification outbox."""

BASE = "http://127.0.0.1:8770/notifications"


def fetch_outbox():
    import httpx

    response = httpx.get(BASE + "/outbox", timeout=5)
    response.raise_for_status()
    return response.json()
