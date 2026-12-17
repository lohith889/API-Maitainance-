"""Morning summary for the operations team.  Run:  python -m hub.main"""

from hub.services import (
    billing,
    checkout,
    directory,
    dispatch,
    finance_digest,
    fulfilment,
    loading,
    loyalty,
    outreach,
)

SECTIONS = [
    ("shipping", "Dock", dispatch.dock_report),
    ("shipping", "Loading order", loading.loading_order),
    ("payments", "Revenue", billing.revenue_by_currency),
    ("payments", "Largest charge", finance_digest.largest_charge),
    ("inventory", "Reorder", fulfilment.reorder_list),
    ("tax", "Cart (US-CA)", lambda: checkout.cart_total([(19.99, 2), (5.00, 1)], "US-CA")),
    ("customers", "Labels", directory.mailing_labels),
    ("customers", "VIPs", loyalty.vip_names),
    ("notifications", "Retry queue", outreach.retry_queue),
    ("notifications", "Delivery rate", outreach.delivery_rate),
]


def main():
    failed = 0
    for api, title, section in SECTIONS:
        try:
            print(f"  ok    {api:<14} {title:<15} {section()}")
        except Exception as exc:  # report every broken section, not just the first
            failed += 1
            print(f"  FAIL  {api:<14} {title:<15} {type(exc).__name__}: {exc}")
    print(f"\n{len(SECTIONS) - failed}/{len(SECTIONS)} sections OK")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
