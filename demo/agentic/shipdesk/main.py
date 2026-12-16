"""Prints the ShipDesk dispatch board. Run it with: python shipdesk/main.py"""
from dispatch import build_report, make_client
from render import render_report


def main() -> None:
    with make_client() as client:
        report = build_report(client)
    print(render_report(report))


if __name__ == "__main__":
    main()
