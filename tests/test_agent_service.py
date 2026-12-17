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
