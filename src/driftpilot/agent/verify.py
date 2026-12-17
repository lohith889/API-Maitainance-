"""Independent acceptance policy, separate from the model and its tool feedback."""

import tempfile
from dataclasses import dataclass
from pathlib import Path

from driftpilot.agent.index import Index
from driftpilot.agent.sandbox import Result
from driftpilot.agent.workspace import Workspace
from driftpilot.engine import analyze_saved


@dataclass
class Proof:
    ok: bool
    reason: str
    evidence: list[str]


def _rescan(work):
    # Existing scanner uses path suffixes. Narrow the scan to modules connected to
    # literal service origins when possible, so the sibling API is not conflated.
    cfg = work.cfg
    index = Index(work.files)
    relevant = set()
    for api in cfg.apis.values():
        for ep in api.endpoints:
            for name in index.targets(api.base_url, ep.method, ep.path or ""):
                relevant.update(index.related(name))
    with tempfile.TemporaryDirectory() as tmp:
        for name, source in work.files.items():
            if relevant and name not in relevant and name not in work.changes():
                continue
            path = Path(tmp) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source.encode())
        copy = cfg.model_copy(deep=True)
        copy.config_dir = Path(tmp)
        copy.code.paths = [Path(tmp)]
        analysis = analyze_saved(copy)
        return [f for f in analysis.findings if f.severity == "BREAKING"], analysis.index.warnings


def verify(work: Workspace, before: Result, oracle: str | None) -> Proof:
    evidence = [f"Original tests: {before.status} ({before.count})"]

    def reject(reason):
        return Proof(False, reason, evidence)

    if not work.changes() or not work.snapshot.current():
        return reject("Empty candidate or changed workspace")
    if not all(work.allowed(name) for name in work.changes()):
        return reject("Edit outside permitted paths")
    if before.status != "failed" or not before.count:
        return reject("Original failure not reproduced")
    after = work.box.test(work.files)
    evidence.append(f"Candidate tests: {after.status} ({after.count})")
    if after.status != "passed" or after.count != before.count:
        return reject("Original suite did not pass with the same test count")
    if not oracle:
        return reject("Independent checks were not supplied")
    hidden = "tests/test_driftpilot_independent.py"
    if hidden in work.files:
        return reject("Reserved check path already in use")
    original = work.box.test({**work.snapshot.files, hidden: oracle}, Path(hidden).name)
    final = work.box.test({**work.files, hidden: oracle}, Path(hidden).name)
    evidence.append(
        f"Independent checks: {original.status} ({original.count})"
        f" to {final.status} ({final.count})"
    )
    if (
        not original.count
        or original.status != "failed"
        or final.status != "passed"
        or final.count != original.count
    ):
        return reject("Independent checks did not prove recovery")
    remaining, warnings = _rescan(work)
    evidence.append(f"Fresh scan: {len(remaining)} breaking, {len(warnings)} warnings")
    if remaining or warnings:
        return reject("Fresh scan still requires review")
    if not work.snapshot.current():
        return reject("Workspace changed during verification")
    return Proof(True, "Original failure resolved and independent checks passed", evidence)
