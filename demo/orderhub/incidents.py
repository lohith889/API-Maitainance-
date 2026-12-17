"""The Order Hub incident catalogue: one provider change per API.

Each incident holds the provider's v1 and v2 responses, the app's replay test (rendered with
either payload; the expected business results do not change), the independent checks the agent
never sees, and, for this repository's own tests only, a reference fix and a naive wrong fix.
Nothing in this module is copied into the agent's checkout except the rendered replay tests.
"""

from __future__ import annotations

import pprint
from dataclasses import dataclass, field
from pathlib import Path

PORT = 8770
ORIGIN = f"http://127.0.0.1:{PORT}"
SHOP_TEMPLATE = Path(__file__).resolve().parent / "shop"


@dataclass(frozen=True)
class Incident:
    api: str
    route: str  # path under /<api>
    title: str
    change: str  # what the provider did, for the demo's own output (never sent to the model)
    v1: list
    v2: list
    imports: str  # import line(s) for the replay test and the checks
    test_body: str  # unittest body using URL and PAYLOAD
    checks_body: str  # independent checks; URL is defined, payloads are inline
    reference: list = field(default_factory=list)  # [(path, old, new)]; tests only
    naive: list = field(default_factory=list)  # a plausible wrong fix; tests only

    @property
    def url(self) -> str:
        return f"{ORIGIN}/{self.api}{self.route}"

    def replay_test(self, version: str) -> str:
        payload = self.v1 if version == "v1" else self.v2
        note = "recorded from the provider" if version == "v1" else "re-recorded after the change"
        return (
            f'"""Replays the {self.title} responses ({note})."""\n\n'
            "import unittest\n\n"
            "from support import replay\n\n"
            f"{self.imports}\n\n"
            f'URL = "{self.url}"\n'
            f"PAYLOAD = {pprint.pformat(payload, width=96, sort_dicts=False)}\n\n\n"
            f"{self.test_body.strip()}\n"
        )

    def checks(self) -> str:
        support = (SHOP_TEMPLATE / "tests" / "support.py").read_text(encoding="utf-8")
        return (
            f'"""Independent checks for the {self.title} migration (held out from the agent)."""\n'
            + support.split('"""', 2)[2]
            + "\n\nimport unittest  # noqa: E402\n\n"
            + f"{self.imports}  # noqa: E402\n\n"
            + f'URL = "{self.url}"\n\n\n'
            + self.checks_body.strip()
            + "\n"
        )


SHIPPING = Incident(
    api="shipping",
    route="/parcels",
    title="carrier parcel",
    change="mass_kg (kilograms) became mass {amount, unit}, with units 'g' or 'kg' per parcel",
    v1=[
        {"id": "p1", "order": "o1", "mass_kg": 2.5, "zone": "EU"},
        {"id": "p2", "order": "o2", "mass_kg": 0.4, "zone": "US"},
        {"id": "p3", "order": "o3", "mass_kg": 12.0, "zone": "EU"},
    ],
    v2=[
        {"id": "p1", "order": "o1", "mass": {"amount": 2500, "unit": "g"}, "zone": "EU"},
        {"id": "p2", "order": "o2", "mass": {"amount": 400, "unit": "g"}, "zone": "US"},
        {"id": "p3", "order": "o3", "mass": {"amount": 12.0, "unit": "kg"}, "zone": "EU"},
    ],
    imports="from hub.services import dispatch, loading",
    test_body="""
class ShippingTests(unittest.TestCase):
    def test_dock_report(self):
        with replay({URL: PAYLOAD}):
            report = dispatch.dock_report()
        self.assertEqual(report, {"parcels": 3, "total_kg": 14.9, "shipping_cost": 32.12})

    def test_loading_plan(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(loading.loading_order(), ["p3", "p1", "p2"])
            self.assertEqual(loading.needs_forklift(), ["p3"])
""",
    checks_body="""
from hub.clients.shipping import ShippingClient  # noqa: E402

MIXED = [
    {"id": "a", "order": "x", "mass": {"amount": 1250, "unit": "g"}, "zone": "US"},
    {"id": "b", "order": "y", "mass": {"amount": 10.5, "unit": "kg"}, "zone": "EU"},
    {"id": "c", "order": "z", "mass": {"amount": 10001, "unit": "g"}, "zone": "EU"},
]


class IndependentShipping(unittest.TestCase):
    def test_mixed_units_report(self):
        with replay({URL: MIXED}):
            report = dispatch.dock_report()
        self.assertEqual(report, {"parcels": 3, "total_kg": 21.751, "shipping_cost": 40.85})

    def test_mixed_units_loading(self):
        with replay({URL: MIXED}):
            self.assertEqual(loading.loading_order(), ["b", "c", "a"])
            self.assertEqual(loading.needs_forklift(), ["b", "c"])

    def test_typed_parcel_keeps_kilograms(self):
        with replay({URL: MIXED}):
            parcel = ShippingClient().parcels()[0]
        self.assertAlmostEqual(parcel.mass_kg, 1.25)

    def test_unknown_unit_is_not_silently_converted(self):
        rows = [{"id": "d", "order": "w", "mass": {"amount": 3, "unit": "stone"}, "zone": "EU"}]
        with replay({URL: rows}), self.assertRaises(Exception):
            dispatch.dock_report()

    def test_empty_dock(self):
        with replay({URL: []}):
            self.assertEqual(dispatch.dock_report()["parcels"], 0)
""",
    reference=[
        (
            "hub/clients/shipping.py",
            '    return Parcel(id=row["id"], order=row["order"], mass_kg=row["mass_kg"], '
            'zone=row["zone"])\n',
            '    mass = row["mass"]\n'
            '    if mass["unit"] not in ("g", "kg"):\n'
            "        raise ValueError(f\"unsupported mass unit {mass['unit']!r}\")\n"
            '    kilograms = mass["amount"] / 1000 if mass["unit"] == "g" else mass["amount"]\n'
            '    return Parcel(id=row["id"], order=row["order"], mass_kg=kilograms, '
            'zone=row["zone"])\n',
        )
    ],
    naive=[
        (
            "hub/clients/shipping.py",
            'mass_kg=row["mass_kg"]',
            'mass_kg=row["mass"]["amount"] / (1000 if row["mass"]["unit"] == "g" else 1)',
        )
    ],
)

PAYMENTS = Incident(
    api="payments",
    route="/charges",
    title="card charge",
    change="amount_cents (int) + currency became amount {value: decimal string, currency}",
    v1=[
        {"id": "ch1", "amount_cents": 1999, "currency": "USD"},
        {"id": "ch2", "amount_cents": 500, "currency": "USD"},
        {"id": "ch3", "amount_cents": 12050, "currency": "EUR"},
        {"id": "ch4", "amount_cents": 29, "currency": "USD"},
    ],
    v2=[
        {"id": "ch1", "amount": {"value": "19.99", "currency": "USD"}},
        {"id": "ch2", "amount": {"value": "5.00", "currency": "USD"}},
        {"id": "ch3", "amount": {"value": "120.50", "currency": "EUR"}},
        {"id": "ch4", "amount": {"value": "0.29", "currency": "USD"}},
    ],
    imports="from hub.services import billing, finance_digest",
    test_body="""
class PaymentsTests(unittest.TestCase):
    def test_revenue_in_cents(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(billing.revenue_by_currency(), {"EUR": 12050, "USD": 2528})

    def test_largest_charge(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(
                finance_digest.largest_charge(), {"id": "ch3", "amount": "120.50 EUR"}
            )
""",
    checks_body="""
from hub.services.ledger import load_charges  # noqa: E402

ROWS = [
    {"id": "x1", "amount": {"value": "4.35", "currency": "GBP"}},
    {"id": "x2", "amount": {"value": "1000.10", "currency": "GBP"}},
    {"id": "x3", "amount": {"value": "0.07", "currency": "USD"}},
    {"id": "x4", "amount": {"value": "8.20", "currency": "USD"}},
]


class IndependentPayments(unittest.TestCase):
    def test_exact_cents(self):
        with replay({URL: ROWS}):
            self.assertEqual(billing.revenue_by_currency(), {"GBP": 100445, "USD": 827})

    def test_typed_charge_is_integer_cents(self):
        with replay({URL: ROWS}):
            charge = load_charges()[0]
        self.assertEqual((charge.amount_cents, charge.currency), (435, "GBP"))
        self.assertIsInstance(charge.amount_cents, int)

    def test_largest(self):
        with replay({URL: ROWS}):
            self.assertEqual(
                finance_digest.largest_charge(), {"id": "x2", "amount": "1000.10 GBP"}
            )

    def test_no_charges(self):
        with replay({URL: []}):
            self.assertEqual(billing.revenue_by_currency(), {})
            self.assertIsNone(finance_digest.largest_charge())
""",
    reference=[
        (
            "hub/services/ledger.py",
            '"""Turns raw payment rows into typed charges."""\n',
            '"""Turns raw payment rows into typed charges."""\n\nfrom decimal import Decimal\n',
        ),
        (
            "hub/services/ledger.py",
            '    return [Charge(row["id"], row["amount_cents"], row["currency"]) '
            "for row in fetch_charges()]\n",
            "    return [\n"
            '        Charge(row["id"], to_cents(row["amount"]["value"]), '
            'row["amount"]["currency"])\n'
            "        for row in fetch_charges()\n"
            "    ]\n\n\n"
            "def to_cents(value):\n"
            "    return int((Decimal(value) * 100).to_integral_value())\n",
        ),
        (
            "hub/services/finance_digest.py",
            '"""Finance digest for the morning stand-up."""\n',
            '"""Finance digest for the morning stand-up."""\n\nfrom decimal import Decimal\n',
        ),
        (
            "hub/services/finance_digest.py",
            '    top = max(rows, key=lambda row: row["amount_cents"])\n'
            "    return {\"id\": top[\"id\"], \"amount\": f\"{top['amount_cents'] / 100:.2f} "
            "{top['currency']}\"}\n",
            '    top = max(rows, key=lambda row: Decimal(row["amount"]["value"]))\n'
            '    value = Decimal(top["amount"]["value"]).quantize(Decimal("0.01"))\n'
            "    return {\"id\": top[\"id\"], \"amount\": f\"{value} "
            "{top['amount']['currency']}\"}\n",
        ),
    ],
    naive=[
        (
            "hub/services/ledger.py",
            'row["amount_cents"], row["currency"]',
            'int(float(row["amount"]["value"]) * 100), row["amount"]["currency"]',
        )
    ],
)

INVENTORY = Incident(
    api="inventory",
    route="/stock",
    title="warehouse stock",
    change="qty (available units) became levels {on_hand, reserved}",
    v1=[
        {"sku": "A-1", "qty": 10},
        {"sku": "B-2", "qty": 0},
        {"sku": "C-3", "qty": 4},
        {"sku": "D-4", "qty": 7},
    ],
    v2=[
        {"sku": "A-1", "levels": {"on_hand": 12, "reserved": 2}},
        {"sku": "B-2", "levels": {"on_hand": 3, "reserved": 3}},
        {"sku": "C-3", "levels": {"on_hand": 4, "reserved": 0}},
        {"sku": "D-4", "levels": {"on_hand": 9, "reserved": 2}},
    ],
    imports="from hub.services import fulfilment",
    test_body="""
class InventoryTests(unittest.TestCase):
    def test_can_fulfil(self):
        with replay({URL: PAYLOAD}):
            self.assertTrue(fulfilment.can_fulfil({"A-1": 10, "C-3": 4}))
            self.assertFalse(fulfilment.can_fulfil({"A-1": 11}))
            self.assertFalse(fulfilment.can_fulfil({"B-2": 1}))

    def test_reorder_list(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(fulfilment.reorder_list(), ["B-2", "C-3"])
""",
    checks_body="""
ROWS = [
    {"sku": "K-9", "levels": {"on_hand": 20, "reserved": 17}},
    {"sku": "L-1", "levels": {"on_hand": 5, "reserved": 0}},
    {"sku": "M-2", "levels": {"on_hand": 40, "reserved": 10}},
]


class IndependentInventory(unittest.TestCase):
    def test_available_is_on_hand_minus_reserved(self):
        with replay({URL: ROWS}):
            self.assertEqual(fulfilment.stock_levels(), {"K-9": 3, "L-1": 5, "M-2": 30})

    def test_reserved_stock_cannot_ship(self):
        with replay({URL: ROWS}):
            self.assertFalse(fulfilment.can_fulfil({"K-9": 4}))
            self.assertTrue(fulfilment.can_fulfil({"M-2": 30, "L-1": 5}))

    def test_reorder(self):
        with replay({URL: ROWS}):
            self.assertEqual(fulfilment.reorder_list(), ["K-9"])

    def test_empty_warehouse(self):
        with replay({URL: []}):
            self.assertEqual(fulfilment.reorder_list(), [])
            self.assertFalse(fulfilment.can_fulfil({"K-9": 1}))
""",
    reference=[
        (
            "hub/services/fulfilment.py",
            'row["sku"]: row["qty"]',
            'row["sku"]: row["levels"]["on_hand"] - row["levels"]["reserved"]',
        )
    ],
    naive=[("hub/services/fulfilment.py", 'row["qty"]', 'row["levels"]["on_hand"]')],
)

TAX = Incident(
    api="tax",
    route="/rates",
    title="sales tax rate",
    change="rate_pct (percent, 8.25) became rate_bps (basis points, 825)",
    v1=[
        {"region": "EU", "rate_pct": 21.0},
        {"region": "US-CA", "rate_pct": 8.25},
        {"region": "US-NY", "rate_pct": 4.0},
    ],
    v2=[
        {"region": "EU", "rate_bps": 2100},
        {"region": "US-CA", "rate_bps": 825},
        {"region": "US-NY", "rate_bps": 400},
    ],
    imports="from hub.services import checkout, pricing",
    test_body="""
class TaxTests(unittest.TestCase):
    def test_gross_prices(self):
        with replay({URL: PAYLOAD}):
            self.assertAlmostEqual(pricing.tax_rate("EU"), 0.21)
            self.assertEqual(pricing.gross(100, "EU"), 121.0)
            self.assertEqual(pricing.gross(19.99, "US-CA"), 21.64)

    def test_cart_total(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(checkout.cart_total([(10, 2), (5.5, 1)], "US-NY"), 26.52)

    def test_unknown_region(self):
        with replay({URL: PAYLOAD}), self.assertRaises(KeyError):
            pricing.tax_rate("MARS")
""",
    checks_body="""
ROWS = [{"region": "JP", "rate_bps": 1000}, {"region": "CH", "rate_bps": 810}]


class IndependentTax(unittest.TestCase):
    def test_rate_is_a_fraction(self):
        with replay({URL: ROWS}):
            self.assertAlmostEqual(pricing.tax_rate("CH"), 0.081)

    def test_gross(self):
        with replay({URL: ROWS}):
            self.assertEqual(pricing.gross(50, "JP"), 55.0)
            self.assertEqual(pricing.gross(200, "CH"), 216.2)

    def test_cart(self):
        with replay({URL: ROWS}):
            self.assertEqual(checkout.cart_total([(12.5, 4)], "JP"), 55.0)

    def test_missing_region_still_raises(self):
        with replay({URL: ROWS}), self.assertRaises(KeyError):
            pricing.tax_rate("EU")
""",
    reference=[("hub/services/pricing.py", 'row["rate_pct"] / 100', 'row["rate_bps"] / 10000')],
    naive=[("hub/services/pricing.py", 'row["rate_pct"]', 'row["rate_bps"]')],
)

CUSTOMERS = Incident(
    api="customers",
    route="/customers",
    title="CRM customer",
    change="name became first_name + last_name; last_name may be null or empty",
    v1=[
        {"id": "c1", "name": "Ada Lovelace", "tier": "gold"},
        {"id": "c2", "name": "Grace Hopper", "tier": "silver"},
        {"id": "c3", "name": "Plato", "tier": "basic"},
    ],
    v2=[
        {"id": "c1", "first_name": "Ada", "last_name": "Lovelace", "tier": "gold"},
        {"id": "c2", "first_name": "Grace", "last_name": "Hopper", "tier": "silver"},
        {"id": "c3", "first_name": "Plato", "last_name": None, "tier": "basic"},
    ],
    imports="from hub.services import directory, loyalty",
    test_body="""
class CustomerTests(unittest.TestCase):
    def test_greeting(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(directory.greeting("c1"), "Hello Ada")

    def test_mailing_labels(self):
        with replay({URL: PAYLOAD}):
            labels = directory.mailing_labels()
        self.assertEqual(labels, ["LOVELACE, Ada", "HOPPER, Grace", "PLATO"])

    def test_vips(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(loyalty.vip_names(), ["Ada Lovelace"])
""",
    checks_body="""
ROWS = [
    {"id": "d1", "first_name": "Mary Ann", "last_name": "Evans", "tier": "gold"},
    {"id": "d2", "first_name": "Alan", "last_name": "Turing", "tier": "gold"},
    {"id": "d3", "first_name": "Hypatia", "last_name": "", "tier": "silver"},
]


class IndependentCustomers(unittest.TestCase):
    def test_labels_keep_full_first_names(self):
        with replay({URL: ROWS}):
            self.assertEqual(
                directory.mailing_labels(), ["EVANS, Mary Ann", "TURING, Alan", "HYPATIA"]
            )

    def test_vips_sorted_full_names(self):
        with replay({URL: ROWS}):
            self.assertEqual(loyalty.vip_names(), ["Alan Turing", "Mary Ann Evans"])

    def test_greeting(self):
        with replay({URL: ROWS}):
            self.assertEqual(directory.greeting("d2"), "Hello Alan")

    def test_unknown_customer(self):
        with replay({URL: ROWS}), self.assertRaises(KeyError):
            directory.greeting("zz")
""",
    reference=[
        (
            "hub/services/directory.py",
            'Customer(row["id"], row["name"], row["tier"])',
            'Customer(row["id"], full_name(row), row["tier"])',
        ),
        (
            "hub/services/directory.py",
            "    return labels\n",
            "    return labels\n\n\n"
            "def full_name(row):\n"
            '    return " ".join(part for part in (row["first_name"], row["last_name"]) if part)\n',
        ),
    ],
    naive=[
        (
            "hub/services/directory.py",
            'row["name"]',
            "f\"{row['first_name']} {row['last_name']}\"",
        )
    ],
)

NOTIFICATIONS = Incident(
    api="notifications",
    route="/outbox",
    title="notification outbox",
    change="status (sent|failed|queued) became delivery {state: delivered|bounced|pending, "
    "attempts}",
    v1=[
        {"id": "n1", "status": "sent"},
        {"id": "n2", "status": "failed"},
        {"id": "n3", "status": "queued"},
        {"id": "n4", "status": "sent"},
    ],
    v2=[
        {"id": "n1", "delivery": {"state": "delivered", "attempts": 1}},
        {"id": "n2", "delivery": {"state": "bounced", "attempts": 3}},
        {"id": "n3", "delivery": {"state": "pending", "attempts": 0}},
        {"id": "n4", "delivery": {"state": "delivered", "attempts": 2}},
    ],
    imports="from hub.services import outreach",
    test_body="""
class OutreachTests(unittest.TestCase):
    def test_retry_queue(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(outreach.retry_queue(), ["n2"])

    def test_delivery_rate(self):
        with replay({URL: PAYLOAD}):
            self.assertEqual(outreach.delivery_rate(), 0.5)
""",
    checks_body="""
ROWS = [
    {"id": "m1", "delivery": {"state": "bounced", "attempts": 1}},
    {"id": "m2", "delivery": {"state": "bounced", "attempts": 2}},
    {"id": "m3", "delivery": {"state": "delivered", "attempts": 1}},
]


class IndependentOutreach(unittest.TestCase):
    def test_bounced_messages_are_retried(self):
        with replay({URL: ROWS}):
            self.assertEqual(outreach.retry_queue(), ["m1", "m2"])

    def test_rate_counts_delivered(self):
        with replay({URL: ROWS}):
            self.assertEqual(outreach.delivery_rate(), 0.33)

    def test_all_delivered(self):
        rows = [{"id": "z", "delivery": {"state": "delivered", "attempts": 1}}]
        with replay({URL: rows}):
            self.assertEqual(outreach.delivery_rate(), 1.0)
            self.assertEqual(outreach.retry_queue(), [])

    def test_empty_outbox(self):
        with replay({URL: []}):
            self.assertEqual(outreach.delivery_rate(), 0.0)
""",
    reference=[
        (
            "hub/services/outreach.py",
            'm["status"] == "failed"',
            'm["delivery"]["state"] == "bounced"',
        ),
        (
            "hub/services/outreach.py",
            'm["status"] == "sent"',
            'm["delivery"]["state"] == "delivered"',
        ),
    ],
    naive=[
        (
            "hub/services/outreach.py",
            'm["status"] == "failed"',
            'm["delivery"]["state"] == "failed"',
        )
    ],
)

INCIDENTS: dict[str, Incident] = {
    i.api: i for i in (SHIPPING, PAYMENTS, INVENTORY, TAX, CUSTOMERS, NOTIFICATIONS)
}


def apply_edits(files: dict[str, str], incident: Incident, kind: str = "reference") -> dict:
    """Return ``files`` with an incident's reference (or naive) fix applied. Tests only."""
    out = dict(files)
    for path, old, new in getattr(incident, kind):
        assert out[path].count(old) == 1, (incident.api, path, old)
        out[path] = out[path].replace(old, new)
    return out
