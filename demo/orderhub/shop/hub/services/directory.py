"""Customer names for greetings and mailing labels."""

from hub.clients.customers import fetch_customers
from hub.domain.models import Customer


def customers():
    return [Customer(row["id"], row["name"], row["tier"]) for row in fetch_customers()]


def greeting(customer_id):
    for customer in customers():
        if customer.id == customer_id:
            return f"Hello {customer.name.split()[0]}"
    raise KeyError(customer_id)


def mailing_labels():
    labels = []
    for customer in customers():
        first, _, last = customer.name.rpartition(" ")
        labels.append(f"{last.upper()}, {first}" if first else last.upper())
    return labels
