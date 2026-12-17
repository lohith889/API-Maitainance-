"""Phase 6: the scan, check and accept commands (CLAUDE.md section 4.13)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SECRET = "sk_test_SECRET123"


def switch(provider, version: str) -> None:
    provider.post("/__admin/version", json={"version": version}).raise_for_status()


@pytest.fixture
def project(demo_workdir: Path, use_provider, run_cli, clean_env):
    """The demo project with a v1 baseline; the provider is still on v1."""
    provider = use_provider("v1")
    config = str(demo_workdir / "driftpilot.yaml")
    assert run_cli("snapshot", "-c", config).exit_code == 0
    state = demo_workdir / ".driftpilot"
    return SimpleNamespace(
        dir=demo_workdir,
        config=config,
        provider=provider,
        state=state,
        report_json=state / "reports" / "drift-report.json",
        report_md=state / "reports" / "drift-report.md",
    )


def load_report(project) -> dict:
    return json.loads(project.report_json.read_text(encoding="utf-8"))


def severities(project) -> list[str]:
    return [f["severity"] for f in load_report(project)["findings"]]


def test_check_clean_exit_0(project, run_cli):
    result = run_cli("check", "-c", project.config)
    assert result.exit_code == 0, result.output
    assert "No drift detected" in result.output
    assert project.report_json.is_file() and project.report_md.is_file()
    assert load_report(project)["summary"] == {"breaking": 0, "risky": 0, "safe": 0}
    assert (project.state / "observed" / "payflow" / "list_invoices.json").is_file()
    assert (project.state / ".gitignore").is_file()


def test_check_breaking_exit_1(project, run_cli):
    switch(project.provider, "v2")
    result = run_cli("check", "-c", project.config)
    assert result.exit_code == 1, result.output
    report = load_report(project)
    assert report["summary"] == {"breaking": 2, "risky": 0, "safe": 2}
    assert severities(project) == ["BREAKING", "BREAKING", "SAFE", "SAFE"]
    by_kind = {f["change"]["kind"]: f for f in report["findings"]}
    assert by_kind["field_renamed"]["fix"]["fixer"] == "rename_key"
    assert by_kind["type_changed"]["fix"]["fixer"] == "type_coerce"
    assert by_kind["field_renamed"]["usages"][0]["file"] == "consumer/billing.py"
    assert "BREAKING" in result.output and "billing.py:31" in result.output
    markdown = project.report_md.read_text(encoding="utf-8")
    assert "## Breaking" in markdown and "2 breaking, 0 risky, 2 safe" in markdown


def test_check_on_v3_reports_auth_and_pagination(project, run_cli):
    switch(project.provider, "v2")
    assert run_cli("snapshot", "-c", project.config, "--force").exit_code == 0  # baseline v2
    switch(project.provider, "v3")
    assert run_cli("check", "-c", project.config).exit_code == 1
    by_kind = {f["change"]["kind"]: f for f in load_report(project)["findings"]}
    assert set(by_kind) == {"auth_changed", "pagination_changed"}
    assert by_kind["auth_changed"]["fix"]["fixer"] == "auth_move"
    assert by_kind["pagination_changed"]["fix"]["fixer"] == "pagination"


def test_fail_on_thresholds(project, run_cli):
    # a wrong key makes the endpoint unreachable: RISKY only
    config = Path(project.config)
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("${PAYFLOW_API_KEY:-demo-key}", "wrong-key"), encoding="utf-8")
    assert run_cli("check", "-c", project.config).exit_code == 0
    assert severities(project) == ["RISKY"]
    assert run_cli("check", "-c", project.config, "--fail-on", "breaking").exit_code == 0
    assert run_cli("check", "-c", project.config, "--fail-on", "risky").exit_code == 1
    assert run_cli("check", "-c", project.config, "--fail-on", "never").exit_code == 0

    config.write_text(text, encoding="utf-8")
    switch(project.provider, "v2")
    assert run_cli("check", "-c", project.config, "--fail-on", "never").exit_code == 0
    assert severities(project)[:2] == ["BREAKING", "BREAKING"]
    assert run_cli("check", "-c", project.config, "--fail-on", "risky").exit_code == 1
    assert run_cli("check", "-c", project.config).exit_code == 1


def test_fail_on_rejects_unknown_values(project, run_cli):
    assert run_cli("check", "-c", project.config, "--fail-on", "sometimes").exit_code == 2


def test_check_config_error_exit_2(tmp_path, write_config, run_cli):
    config = write_config("version: 1\napis: [broken\n")
    result = run_cli("check", "-c", str(config))
    assert result.exit_code == 2
    assert "error" in result.output.lower()
    assert "Traceback" not in result.output


def test_check_missing_config_exit_2(tmp_path, run_cli):
    result = run_cli("check", "-c", str(tmp_path / "nope.yaml"))
    assert result.exit_code == 2 and "Traceback" not in result.output


def test_check_offline_uses_observed(project, run_cli, monkeypatch):
    switch(project.provider, "v2")
    assert run_cli("check", "-c", project.config).exit_code == 1  # saves the observed contract

    def must_not_probe(api):
        raise AssertionError("--offline must not create an HTTP client")

    monkeypatch.setattr("driftpilot.probe.make_client", must_not_probe)
    offline = run_cli("check", "-c", project.config, "--offline")
    assert offline.exit_code == 1, offline.output
    assert severities(project) == ["BREAKING", "BREAKING", "SAFE", "SAFE"]


def test_check_offline_without_observed_exits_2(project, run_cli):
    result = run_cli("check", "-c", project.config, "--offline")
    assert result.exit_code == 2
    assert "driftpilot check" in result.output


def test_check_without_baseline_warns(demo_workdir, use_provider, run_cli, clean_env):
    use_provider("v1")
    config = str(demo_workdir / "driftpilot.yaml")
    result = run_cli("check", "-c", config)
    assert result.exit_code == 0, result.output
    assert "no baseline" in result.output
    assert "driftpilot snapshot" in result.output


def test_check_reports_contain_no_secret(project, run_cli):
    switch(project.provider, "v3")
    run_cli("check", "-c", project.config)
    for path in project.state.rglob("*"):
        if path.is_file():
            assert "demo-key" not in path.read_text(encoding="utf-8"), path


def test_scan_writes_usage_json(project, run_cli, monkeypatch):
    monkeypatch.setenv("PAYFLOW_API_KEY", SECRET)
    result = run_cli("scan", "-c", project.config)
    assert result.exit_code == 0, result.output
    usage_path = project.state / "usage.json"
    text = usage_path.read_text(encoding="utf-8")
    assert SECRET not in text and SECRET not in result.output
    data = json.loads(text)

    reads = {(r["file"], r["line"], r["path"], r["access"], r["context"]) for r in data["reads"]}
    assert ("consumer/billing.py", 31, "$.data[].amount", "subscript", "add_unknown") in reads
    assert ("consumer/billing.py", 36, "$.data[].number", "subscript", "concat_str") in reads
    assert all(
        set(r) >= {"file", "line", "path", "access", "context", "reason"} for r in data["reads"]
    )
    assert data["call_sites"][0]["file"] == "consumer/billing.py"
    assert data["auth_sites"][0]["key"] == "api_key"
    assert data["pagination_sites"][0]["response_field"] == "$.has_more"

    def keys(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for item in node:
                yield from keys(item)

    assert not {"span", "key_span", "expr_span", "call_span", "loop_span", "function_span"} & set(
        keys(data)
    )
    assert "list_invoices" in result.output  # the per-endpoint table


def test_scan_json_flag_prints_the_document(project, run_cli):
    result = run_cli("scan", "-c", project.config, "--json")
    assert result.exit_code == 0, result.output
    printed = json.loads(result.stdout)
    on_disk = json.loads((project.state / "usage.json").read_text(encoding="utf-8"))
    assert printed == on_disk


def test_scan_works_without_baseline_or_network(demo_workdir, run_cli, clean_env):
    result = run_cli("scan", "-c", str(demo_workdir / "driftpilot.yaml"))
    assert result.exit_code == 0, result.output
    assert (demo_workdir / ".driftpilot" / "usage.json").is_file()


def test_scan_warns_about_unparseable_files(demo_workdir, run_cli, clean_env):
    (demo_workdir / "consumer" / "broken.py").write_bytes(b"def f(:\n")
    result = run_cli("scan", "-c", str(demo_workdir / "driftpilot.yaml"))
    assert result.exit_code == 0
    assert "broken.py" in result.output


def test_scan_config_error_exit_2(tmp_path, run_cli):
    assert run_cli("scan", "-c", str(tmp_path / "missing.yaml")).exit_code == 2


def test_accept_promotes(project, run_cli):
    switch(project.provider, "v2")
    assert run_cli("check", "-c", project.config).exit_code == 1
    accepted = run_cli("accept", "-c", project.config)
    assert accepted.exit_code == 0, accepted.output
    assert "list_invoices" in accepted.output

    baseline = json.loads(
        (project.state / "baseline" / "payflow" / "list_invoices.json").read_text(encoding="utf-8")
    )
    assert "$.data[].amount_due" in baseline["shape"]["paths"]
    assert not (project.state / "observed" / "payflow" / "list_invoices.json").exists()
    history = list((project.state / "history").glob("*/payflow/list_invoices.json"))
    assert len(history) == 1
    old = json.loads(history[0].read_text(encoding="utf-8"))
    assert "$.data[].amount" in old["shape"]["paths"]

    assert run_cli("check", "-c", project.config).exit_code == 0


def test_accept_with_nothing_observed(project, run_cli):
    result = run_cli("accept", "-c", project.config)
    assert result.exit_code == 0
    assert "nothing to accept" in result.output.lower()


def test_accept_filters_and_unknown_names(project, run_cli):
    switch(project.provider, "v2")
    run_cli("check", "-c", project.config)
    unknown = run_cli("accept", "-c", project.config, "--api", "nope")
    assert unknown.exit_code == 2
    assert (project.state / "observed" / "payflow" / "list_invoices.json").exists()
    other = run_cli("accept", "-c", project.config, "--endpoint", "nope")
    assert other.exit_code == 2
    one = run_cli("accept", "-c", project.config, "--api", "payflow", "--endpoint", "list_invoices")
    assert one.exit_code == 0
    assert not (project.state / "observed" / "payflow" / "list_invoices.json").exists()


def test_model_patch_requires_verification(project, run_cli):
    for flag in ("--llm", "--llm-only"):
        result = run_cli("fix", "-c", project.config, flag, "--no-verify")
        assert result.exit_code == 2
        assert "verify.test_command" in result.output


def test_engine_matches_cli_and_reloads_usage(project, run_cli):
    from collections import Counter

    from driftpilot.config import load_config
    from driftpilot.engine import analyze_saved

    switch(project.provider, "v2")
    assert run_cli("check", "-c", project.config).exit_code == 1
    cfg = load_config(Path(project.config))
    analysis = analyze_saved(cfg)
    assert Counter(f.severity for f in analysis.findings) == Counter(severities(project))
    assert analysis.index.call_sites
    assert analyze_saved(cfg).index is not analysis.index
