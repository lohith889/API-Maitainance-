"""Hand-written benchmark controls only. Generated code never runs here."""

import json
import subprocess
import sys

from agent_case import FILES, REFERENCE, V1, V2, project

from driftpilot.engine import analyze_saved
from driftpilot.fixers import attach_suggestions, run_fix


def oracle(tmp_path, changes, rows):
    for path, source in changes.items():
        (tmp_path / path).write_bytes(source.encode())
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            """
import json,sys
sys.path.insert(0, ".")
from warehouse import schedule
schedule.pickup = lambda: json.load(sys.stdin)
print(schedule.load())
""",
        ],
        input=json.dumps(rows),
        text=True,
        capture_output=True,
        cwd=tmp_path,
        timeout=20,
    )
    return float(result.stdout) if result.returncode == 0 else None


def test_reference_and_controls(tmp_path):
    project(tmp_path)
    assert oracle(tmp_path, {}, V1) == 2.75
    assert oracle(tmp_path, {}, V2) is None
    rename = FILES["freight/model.py"].replace('row["mass_kg"]', 'row["mass"]')
    assert oracle(tmp_path, {"freight/model.py": rename}, V2) is None
    wrong = rename.replace('row["mass"]', 'row["mass"]["amount"]')
    assert oracle(tmp_path, {"freight/model.py": wrong}, V2) == 2750
    assert oracle(tmp_path, REFERENCE, V1 + V2) == 5.5
    assert oracle(tmp_path, REFERENCE, [{"mass": {"amount": 1.5, "unit": "kg"}}]) == 1.5
    assert (tmp_path / "warehouse/archive.py").read_bytes() == FILES[
        "warehouse/archive.py"
    ].encode()


def test_original_fixer_has_no_verified_migration(tmp_path):
    cfg = project(tmp_path)
    analysis = analyze_saved(cfg)
    assert analysis.comparison.changes
    attach_suggestions(analysis.findings, analysis.index, cfg)
    outcome = run_fix(cfg, analysis.findings, analysis.index, dry_run=True, llm_only=True)
    print(
        "Legacy dry run",
        len(analysis.findings),
        "findings",
        len(outcome.remaining),
        "unresolved",
        len(outcome.applied),
        "applied",
    )
    assert not outcome.applied
    assert oracle(tmp_path, {}, V2) is None
