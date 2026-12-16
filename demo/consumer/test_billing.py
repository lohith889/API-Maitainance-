from billing import fetch_invoices, invoice_labels, make_client, totals_by_customer


def test_totals_and_labels():
    with make_client() as client:
        invoices = fetch_invoices(client)
    assert totals_by_customer(invoices) == {"cus_A": 2500, "cus_B": 2300}
    assert invoice_labels(invoices) == ["INV-1001", "INV-1002", "INV-1003", "INV-1004", "INV-1005"]
