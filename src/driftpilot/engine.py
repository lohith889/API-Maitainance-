"""Read-only consumer analysis over supplied or previously recorded contracts."""

from dataclasses import dataclass

from driftpilot import usage
from driftpilot.classify import Finding, classify
from driftpilot.comparison import Comparison, Endpoint, compare
from driftpilot.config import DriftConfig
from driftpilot.contract import Contract, ContractStore


@dataclass
class Analysis:
    comparison: Comparison
    index: usage.UsageIndex
    findings: list[Finding]


def analyze(
    cfg: DriftConfig,
    baselines: dict[Endpoint, Contract],
    observations: dict[Endpoint, Contract],
) -> Analysis:
    """Always rescan source so edit spans belong to the current checkout."""
    comparison = compare(baselines, observations)
    index = usage.scan(cfg)
    return Analysis(comparison, index, classify(comparison.changes, index, cfg))


def analyze_saved(cfg: DriftConfig) -> Analysis:
    """No network or writes. Check comparison coverage before using findings."""
    store = ContractStore(cfg.state_dir)
    return analyze(
        cfg,
        {(c.api, c.endpoint_id): c for c in store.all("baseline")},
        {(c.api, c.endpoint_id): c for c in store.all("observed")},
    )
