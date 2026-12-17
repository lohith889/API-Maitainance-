import json
from pathlib import Path

from agent_case import FILES, REFERENCE, project
from test_agent_verify import ORACLE, Runner

from driftpilot.agent.loop import Action
from driftpilot.agent.service import run


def action(tool, path="", target="", value=""):
    return Action(tool=tool, path=path, target=target, value=value)


def test_unattended_replanning_and_delivery(tmp_path):
    cfg = project(tmp_path)
    model = "freight/model.py"
    mapper = "freight/mapper.py"
    steps = iter(
        [
            action("search", target="mass_kg"),
            action("read", model),
            action("plan", model, value="update model; check callers"),
            action("edit", model, value=REFERENCE[model]),
            action("test"),
            action("references", target="Parcel"),
            action("read", mapper),
            action("plan", model + "," + mapper, value="convert units in mapper; test results"),
            action("edit", mapper, value=REFERENCE[mapper]),
            action("test"),
            action("finish", value="Converted units"),
        ]
    )

    def decide(messages):
        assert "test_mixed" not in str(messages)
        return next(steps)

    report = run(
        cfg,
        model=decide,
        box=Runner("failed", "failed", "passed", "passed", "failed", "passed"),
        oracle=ORACLE,
    )
    data = json.loads(report.read_text())
    assert data["status"] == "verified", data
    assert data["changed"] == sorted(REFERENCE)
    assert (report.parent / "candidate.patch").is_file()
    assert "Converted units" in (report.parent / "report.md").read_text()
    for path, source in FILES.items():
        assert (tmp_path / path).read_bytes() == source.encode()


def test_read_only_and_status(tmp_path, run_cli):
    project(tmp_path)
    cfg = str(tmp_path / "driftpilot.yaml")
    result = run_cli("agent", "run", "-c", cfg)
    assert result.exit_code == 1, result.output
    assert "needs_review" in result.output
    assert run_cli("agent", "status", "-c", cfg).exit_code == 0
    assert "freight/client.py" in run_cli("agent", "report", "-c", cfg).output


def test_no_evidence_blocks_job(tmp_path):
    cfg = project(tmp_path)
    (cfg.state_dir / "observed/freight/list.json").unlink()
    report = run(cfg, model=lambda _: None)
    assert json.loads(Path(report).read_text())["status"] == "blocked"


def test_cancel_preserves_index_worktree_and_ignored_files(tmp_path):
    import subprocess

    from driftpilot.agent.sandbox import Snapshot

    cfg = project(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)

    git("init", "-q")
    (tmp_path / ".gitignore").write_text("ignored.py\n.driftpilot/\n")
    git("add", "freight", "warehouse", "tests")
    (tmp_path / "ignored.py").write_text("private=1")
    src = tmp_path / "freight/model.py"
    with src.open("ab") as stream:
        stream.write(b"# local change\n")
    staged = git("ls-files", "-s")
    snap = Snapshot.read(tmp_path)
    assert "ignored.py" not in snap.files

    def cancel(messages):
        raise KeyboardInterrupt

    report = run(cfg, model=cancel, box=Runner("failed"))
    assert json.loads(report.read_text())["status"] == "cancelled"
    assert snap.current() and git("ls-files", "-s") == staged


def test_provider_body_and_key_never_in_report(tmp_path):
    from driftpilot.fixers.groq import GroqError

    cfg = project(tmp_path)

    def fail(messages):
        raise GroqError("Groq answered HTTP 429 PRIVATE-DETAIL")

    report = run(cfg, model=fail, box=Runner("failed"))
    data = json.loads(report.read_text())
    assert data["status"] == "failed" and "429" in data["summary"]
    assert "PRIVATE-DETAIL" not in report.read_text()


def _freight_steps():
    model = "freight/model.py"
    mapper = "freight/mapper.py"
    return iter(
        [
            action("search", target="mass_kg", value="Find every reader of the old field."),
            action("plan", model + "," + mapper, value="nested mass with units; convert in mapper"),
            action("read", model, value="Read the typed model before replacing it."),
            action("edit", model, target="", value=REFERENCE[model]),
            action("read", mapper),
            action("edit", mapper, value=REFERENCE[mapper]),
            action("test", value="Check the reproduction now passes."),
            action("finish", value="Parsed nested mass and converted grams"),
        ]
    )


def test_apply_writes_verified_candidate_and_streams_notes(tmp_path):
    cfg = project(tmp_path)
    steps = _freight_steps()
    notes = []
    report = run(
        cfg,
        model=lambda messages: next(steps),
        box=Runner("failed", "passed", "passed", "failed", "passed"),
        oracle=ORACLE,
        apply=True,
        notes=lambda kind, text: notes.append((kind, text)),
    )
    data = json.loads(report.read_text())
    assert data["status"] == "verified", data
    assert data["applied"] == sorted(REFERENCE)
    for path, source in REFERENCE.items():
        assert (tmp_path / path).read_bytes() == source.encode()
    kinds = [kind for kind, _ in notes]
    for kind in ("info", "drift", "tool", "agent", "plan", "edit", "test", "check", "applied"):
        assert kind in kinds, kind
    assert ("agent", "Find every reader of the old field.") in notes
    assert notes[-1][0] == "result" and notes[-1][1].startswith("verified")
    assert "Applied to the checkout" in (report.parent / "report.md").read_text()


def test_apply_only_after_verification(tmp_path):
    cfg = project(tmp_path)
    steps = _freight_steps()
    report = run(
        cfg,
        model=lambda messages: next(steps),
        box=Runner("failed", "passed", "passed", "failed", "failed"),
        oracle=ORACLE,
        apply=True,
    )
    data = json.loads(report.read_text())
    assert data["status"] == "needs_review" and "applied" not in data
    for path, source in FILES.items():
        assert (tmp_path / path).read_bytes() == source.encode()


def test_apply_refuses_a_checkout_changed_since_the_snapshot(tmp_path):
    import pytest

    from driftpilot.agent.sandbox import Snapshot
    from driftpilot.agent.service import apply_candidate
    from driftpilot.agent.workspace import Workspace

    cfg = project(tmp_path)
    w = Workspace(Snapshot.read(tmp_path), cfg, Runner())
    w.files.update(REFERENCE)
    (tmp_path / "warehouse/schedule.py").write_bytes(b"# a developer edit\n")
    with pytest.raises(ValueError):
        apply_candidate(w)
    for path in REFERENCE:
        assert (tmp_path / path).read_bytes() == FILES[path].encode()


def test_cli_streams_notes_and_accepts_apply(tmp_path, run_cli):
    project(tmp_path)
    cfg = str(tmp_path / "driftpilot.yaml")
    result = run_cli("agent", "run", "-c", cfg, "--apply")
    assert result.exit_code == 1, result.output
    assert "Snapshot" in result.output and "needs_review" in result.output
    quiet = run_cli("agent", "run", "-c", cfg, "--quiet")
    assert "Snapshot" not in quiet.output
