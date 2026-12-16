"""Turns a ShipDesk report into text. It never talks to the API."""


def render_report(report: dict) -> str:
    lines = ["ShipDesk dispatch board", "=" * 23, "", "Weight per carrier (kg):"]
    for carrier, kilos in sorted(report["weight_by_carrier"].items()):
        lines.append(f"  {carrier:<8} {kilos:>6.2f}")
    lines += ["", "Shipments per country:"]
    for country, count in sorted(report["per_country"].items()):
        lines.append(f"  {country}  {count}")
    lines += ["", f"Open shipments ({len(report['open'])}):"]
    lines += [f"  {label}" for label in report["open"]]
    return "\n".join(lines)
