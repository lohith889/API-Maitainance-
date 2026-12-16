from dispatch import build_report, make_client
from render import render_report


def test_report_matches_the_live_api():
    with make_client() as client:
        report = build_report(client)
    assert report["weight_by_carrier"] == {"swift": 4.3, "nimbus": 4.5}
    assert report["per_country"] == {"DE": 3, "FR": 2}
    assert report["open"] == [
        "PH1002 -> Paris (in_transit)",
        "PH1003 -> Munich (in_transit)",
        "PH1004 -> Lyon (pending)",
    ]


def test_render_report():
    text = render_report(
        {
            "weight_by_carrier": {"swift": 4.3},
            "per_country": {"DE": 3},
            "open": ["PH1002 -> Paris (in_transit)"],
        }
    )
    assert "swift" in text and "4.30" in text
    assert "Open shipments (1)" in text
