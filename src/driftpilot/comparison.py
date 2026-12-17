"""Compare endpoint sets without performing I/O or deciding CLI policy."""

from dataclasses import dataclass

from driftpilot.contract import Contract
from driftpilot.diff import Change, diff_contracts

Endpoint = tuple[str, str]


@dataclass
class Comparison:
    changes: list[Change]
    missing_observations: list[Endpoint]
    missing_baselines: list[Endpoint]


def compare(
    baselines: dict[Endpoint, Contract], observed: dict[Endpoint, Contract]
) -> Comparison:
    changes = []
    for key in sorted(baselines.keys() & observed.keys()):
        changes.extend(diff_contracts(baselines[key], observed[key]))
    return Comparison(
        changes,
        sorted(baselines.keys() - observed.keys()),
        sorted(observed.keys() - baselines.keys()),
    )
