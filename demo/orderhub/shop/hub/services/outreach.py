"""Health of customer notifications."""

from hub.clients.notifications import fetch_outbox


def retry_queue():
    return [m["id"] for m in fetch_outbox() if m["status"] == "failed"]


def delivery_rate():
    messages = fetch_outbox()
    if not messages:
        return 0.0
    sent = sum(1 for m in messages if m["status"] == "sent")
    return round(sent / len(messages), 2)
