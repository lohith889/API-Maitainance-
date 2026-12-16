"""Phase 0: configuration loading, env interpolation, validation errors, secrets, CLI help."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import DEMO_CONFIG_YAML, REPO_ROOT
from typer.testing import CliRunner

from driftpilot.cli import app
from driftpilot.config import (
    AuthConfig,
    ConfigError,
    DriftConfig,
    EndpointConfig,
    interpolate_env,
    load_config,
)

SECRET = "sk_test_SECRET123"

DEFAULT_ALTERNATIVES = [
    {"placement": "header", "name": "Authorization", "scheme": "Bearer"},
    {"placement": "header", "name": "X-API-Key", "scheme": None},
    {"placement": "query", "name": "api_key", "scheme": None},
    {"placement": "query", "name": "access_token", "scheme": None},
]


def _config_with(endpoints_yaml: str, auth_yaml: str = "") -> str:
    """A small valid config whose endpoints block (and optionally auth block) is replaced."""
    return (
        "version: 1\n"
        "apis:\n"
        "  payflow:\n"
        "    base_url: http://payflow.test\n"
        f"{auth_yaml}"
        "    endpoints:\n"
        f"{endpoints_yaml}"
        "code:\n"
        "  paths: [src]\n"
    )


# --------------------------------------------------------------------------- loading & defaults


def test_load_minimal_config(clean_env, write_config):
    path = write_config(DEMO_CONFIG_YAML)
    cfg = load_config(path)

    assert isinstance(cfg, DriftConfig)
    assert cfg.version == 1
    assert cfg.config_dir == path.parent.resolve()

    api = cfg.apis["payflow"]
    assert api.base_url == "http://127.0.0.1:8765"
    assert api.timeout_s == 10.0
    assert api.auth.placement == "query"
    assert api.auth.name == "api_key"
    assert api.auth.scheme is None
    assert api.auth.value is not None
    assert api.auth.value.get_secret_value() == "demo-key"
    assert [a.model_dump() for a in api.auth.alternatives] == DEFAULT_ALTERNATIVES

    (ep,) = api.endpoints
    assert ep.id == "list_invoices"
    assert ep.kind == "http"
    assert ep.method == "GET"
    assert ep.path == "/invoices"
    assert ep.pagination == "auto"
    assert ep.probe is True
    assert ep.params == {"page": 1, "limit": 2}
    assert all(type(v) is int for v in ep.params.values())
    assert ep.path_params == {} and ep.headers == {} and ep.samples == []
    assert ep.handler is None

    assert cfg.probe.max_pages == 3
    assert cfg.probe.max_array_items == 50
    assert cfg.probe.delay_s == 0
    assert cfg.probe.allow_unsafe_methods is False
    assert cfg.probe.store_examples is True

    assert cfg.code.paths == [path.parent.resolve() / "consumer"]
    assert cfg.code.exclude == ["consumer/test_*.py"]
    assert cfg.verify.test_command == "{python} -m pytest -q consumer"
    assert cfg.verify.timeout_s == 600
    assert cfg.state_dir == path.parent.resolve() / ".driftpilot"

    assert cfg.llm.model == "claude-opus-5-5"
    assert cfg.llm.max_tokens == 16000

    assert cfg.endpoint("payflow", "list_invoices") is ep


def test_default_auth_alternatives_on_bare_model():
    auth = AuthConfig()
    assert auth.value is None
    assert auth.placement == "header"
    assert auth.name == "Authorization"
    assert [a.model_dump() for a in auth.alternatives] == DEFAULT_ALTERNATIVES
    # Each instance gets its own list.
    auth.alternatives.pop()
    assert len(AuthConfig().alternatives) == 4


def test_endpoint_lookup_unknown_raises(clean_env, write_config):
    cfg = load_config(write_config(DEMO_CONFIG_YAML))
    with pytest.raises(ConfigError, match="nope"):
        cfg.endpoint("payflow", "nope")
    with pytest.raises(ConfigError, match="stripe"):
        cfg.endpoint("stripe", "list_invoices")


def test_method_is_case_insensitive(write_config):
    cfg = load_config(write_config(_config_with("      - {id: a, method: head, path: /a}\n")))
    assert cfg.apis["payflow"].endpoints[0].method == "HEAD"


# --------------------------------------------------------------------------- env interpolation


def test_env_interpolation(monkeypatch, write_config):
    monkeypatch.setenv("PAYFLOW_API_KEY", "key-from-env")
    monkeypatch.setenv("HOST", "https://api.example.com")
    monkeypatch.delenv("MISSING", raising=False)

    # Directly on a nested structure.
    raw = {
        "a": "${PAYFLOW_API_KEY}",
        "b": ["${MISSING:-fallback}", 3, None, True],
        "c": {"d": "${HOST}/v1", "e": "x-${MISSING:-}-y"},
    }
    assert interpolate_env(raw) == {
        "a": "key-from-env",
        "b": ["fallback", 3, None, True],
        "c": {"d": "https://api.example.com/v1", "e": "x--y"},
    }
    # The input is not mutated.
    assert raw["a"] == "${PAYFLOW_API_KEY}"

    # An explicit environ mapping is honoured.
    assert interpolate_env("${A}-${B:-b}", environ={"A": "1"}) == "1-b"
    # Substituted values are not re-scanned.
    assert interpolate_env("${A}", environ={"A": "${B}"}) == "${B}"

    # Through load_config: interpolation happens before validation.
    text = (
        "version: 1\n"
        "apis:\n"
        "  payflow:\n"
        "    base_url: ${HOST}/v1\n"
        "    timeout_s: ${TIMEOUT:-2.5}\n"
        "    auth:\n"
        "      value: ${PAYFLOW_API_KEY}\n"
        "    endpoints:\n"
        "      - id: list_invoices\n"
        "        path: /invoices\n"
        "        headers: {X-Region: '${MISSING:-fallback}'}\n"
        "code:\n"
        "  paths: [src]\n"
    )
    cfg = load_config(write_config(text))
    api = cfg.apis["payflow"]
    assert api.base_url == "https://api.example.com/v1"
    assert api.timeout_s == 2.5
    assert api.auth.value.get_secret_value() == "key-from-env"
    assert api.endpoints[0].headers == {"X-Region": "fallback"}


def test_missing_env_var_raises(monkeypatch, write_config):
    monkeypatch.delenv("PAYFLOW_NOT_SET", raising=False)
    with pytest.raises(ConfigError, match="PAYFLOW_NOT_SET"):
        interpolate_env({"x": "${PAYFLOW_NOT_SET}"})

    text = DEMO_CONFIG_YAML.replace("${PAYFLOW_API_KEY:-demo-key}", "${PAYFLOW_NOT_SET}")
    with pytest.raises(ConfigError) as excinfo:
        load_config(write_config(text))
    message = str(excinfo.value)
    assert "PAYFLOW_NOT_SET" in message
    assert "apis.payflow.auth.value" in message


# --------------------------------------------------------------------------- validation errors


def test_invalid_value_reports_dotted_path(clean_env, write_config):
    text = DEMO_CONFIG_YAML.replace("placement: query", "placement: body")
    with pytest.raises(ConfigError) as excinfo:
        load_config(write_config(text))
    assert "apis.payflow.auth.placement" in str(excinfo.value)


def test_unknown_key_rejected(clean_env, write_config):
    text = DEMO_CONFIG_YAML.replace("    endpoints:\n", "    endpoint:\n")
    with pytest.raises(ConfigError) as excinfo:
        load_config(write_config(text))
    message = str(excinfo.value)
    assert "apis.payflow.endpoint" in message


def test_duplicate_endpoint_ids_rejected(write_config):
    endpoints = "      - {id: list_invoices, path: /a}\n      - {id: list_invoices, path: /b}\n"
    with pytest.raises(ConfigError) as excinfo:
        load_config(write_config(_config_with(endpoints)))
    message = str(excinfo.value)
    assert "apis.payflow.endpoints" in message
    assert "list_invoices" in message


def test_same_endpoint_id_in_two_apis_allowed(write_config):
    text = (
        "version: 1\n"
        "apis:\n"
        "  one: {base_url: 'http://a', endpoints: [{id: ping, path: /p}]}\n"
        "  two: {base_url: 'http://b', endpoints: [{id: ping, path: /p}]}\n"
        "code: {paths: [src]}\n"
    )
    cfg = load_config(write_config(text))
    assert set(cfg.apis) == {"one", "two"}


def test_http_endpoint_requires_path(write_config):
    with pytest.raises(ConfigError) as excinfo:
        load_config(write_config(_config_with("      - {id: list_invoices}\n")))
    assert "apis.payflow.endpoints.0.path" in str(excinfo.value)


def test_webhook_requires_samples(write_config):
    with pytest.raises(ConfigError) as excinfo:
        load_config(write_config(_config_with("      - {id: invoice_paid, kind: webhook}\n")))
    assert "apis.payflow.endpoints.0.samples" in str(excinfo.value)

    ok = "      - {id: invoice_paid, kind: webhook, samples: [s.json], handler: 'h.py:on_paid'}\n"
    cfg = load_config(write_config(_config_with(ok)))
    ep = cfg.apis["payflow"].endpoints[0]
    assert ep.kind == "webhook" and ep.path is None and ep.handler == "h.py:on_paid"


@pytest.mark.parametrize(
    ("snippet", "field"),
    [
        ("      - {id: List-Invoices, path: /a}\n", "apis.payflow.endpoints.0.id"),
        ("      - {id: a, method: TRACE, path: /a}\n", "apis.payflow.endpoints.0.method"),
        ("      - {id: a, path: /a, pagination: cursor}\n", "apis.payflow.endpoints.0.pagination"),
        ("      - {id: a, path: /a, samples: [s.json]}\n", "apis.payflow.endpoints.0.samples"),
        ("      - {id: a, kind: webhook, samples: [s.json], handler: nocolon}\n",
         "apis.payflow.endpoints.0.handler"),
    ],
)
def test_endpoint_field_errors_name_the_field(write_config, snippet, field):
    with pytest.raises(ConfigError) as excinfo:
        load_config(write_config(_config_with(snippet)))
    assert field in str(excinfo.value)


def test_other_invalid_inputs(clean_env, write_config, tmp_path):
    cases = {
        "version": DEMO_CONFIG_YAML.replace("version: 1", "version: 2"),
        "probe.max_pages": DEMO_CONFIG_YAML.replace("max_pages: 3", "max_pages: 0"),
        "apis.PayFlow": DEMO_CONFIG_YAML.replace("  payflow:", "  PayFlow:"),
        "code.excludes": DEMO_CONFIG_YAML.replace("  exclude: [", "  excludes: ["),
    }
    for field, text in cases.items():
        with pytest.raises(ConfigError) as excinfo:
            load_config(write_config(text))
        assert field in str(excinfo.value), field

    with pytest.raises(ConfigError, match="config_dir"):
        load_config(write_config(DEMO_CONFIG_YAML + "config_dir: /elsewhere\n"))
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "does-not-exist.yaml")
    with pytest.raises(ConfigError, match="YAML"):
        load_config(write_config("version: 1\napis: [unclosed\n"))
    with pytest.raises(ConfigError, match="mapping"):
        load_config(write_config("- just\n- a list\n"))


# --------------------------------------------------------------------------- paths


def test_paths_resolved_relative_to_config_dir(clean_env, write_config, tmp_path, monkeypatch):
    project = tmp_path / "project"
    text = (
        DEMO_CONFIG_YAML.replace("  paths: [consumer]", "  paths: [consumer, ../shared/lib]")
        + "state_dir: state/.driftpilot\n"
    )
    text = text.replace(
        "        params: {page: 1, limit: 2}\n",
        "        params: {page: 1, limit: 2}\n"
        "      - id: invoice_paid\n"
        "        kind: webhook\n"
        "        samples: [fixtures/paid.json]\n",
    )
    cfg_path = write_config(text, directory=project)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    for how in (cfg_path, Path("..") / "project" / "driftpilot.yaml", str(cfg_path)):
        cfg = load_config(how)
        config_dir = project.resolve()
        assert cfg.config_dir == config_dir
        assert cfg.config_dir.is_absolute()

        assert cfg.state_dir.is_absolute()
        assert cfg.state_dir == config_dir / "state" / ".driftpilot"

        assert all(p.is_absolute() for p in cfg.code.paths)
        assert cfg.code.paths[0] == config_dir / "consumer"
        assert cfg.code.paths[0].is_relative_to(config_dir)
        assert cfg.code.paths[1] == tmp_path.resolve() / "shared" / "lib"

        (sample,) = cfg.endpoint("payflow", "invoice_paid").samples
        assert sample == config_dir / "fixtures" / "paid.json"
        # Globs stay as written: posix-style, relative to the config dir.
        assert cfg.code.exclude == ["consumer/test_*.py"]


# --------------------------------------------------------------------------- secrets (S1)


def test_secret_not_in_repr(monkeypatch, write_config):
    monkeypatch.setenv("PAYFLOW_API_KEY", SECRET)
    monkeypatch.delenv("PAYFLOW_BASE_URL", raising=False)
    cfg = load_config(write_config(DEMO_CONFIG_YAML))

    assert SECRET not in repr(cfg)
    assert SECRET not in str(cfg)
    assert SECRET not in cfg.model_dump_json()
    assert SECRET not in repr(cfg.apis["payflow"].auth)
    assert cfg.secret_values() == {SECRET}


def test_secret_values_skips_empty_and_missing(write_config):
    text = (
        "version: 1\n"
        "apis:\n"
        "  a: {base_url: 'http://a', auth: {value: 'k-one'}, endpoints: [{id: p, path: /p}]}\n"
        "  b: {base_url: 'http://b', auth: {value: ''}, endpoints: [{id: p, path: /p}]}\n"
        "  c: {base_url: 'http://c', endpoints: [{id: p, path: /p}]}\n"
        "code: {paths: [src]}\n"
    )
    assert load_config(write_config(text)).secret_values() == {"k-one"}


def test_config_error_never_echoes_secret(write_config):
    # A missing required field: pydantic's default message would echo the whole input mapping.
    text = (
        "version: 1\n"
        "apis:\n"
        "  payflow:\n"
        "    base_url: http://payflow.test\n"
        f"    auth: {{value: {SECRET}, placement: body}}\n"
        "code: {paths: [src]}\n"
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(write_config(text))
    message = str(excinfo.value)
    assert "apis.payflow.endpoints" in message
    assert "apis.payflow.auth.placement" in message
    assert SECRET not in message
    assert SECRET not in repr(excinfo.value)
    # The pydantic error (which holds the input values) is not chained onto the ConfigError.
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__ is True


# --------------------------------------------------------------------------- {python} placeholder


def test_python_placeholder(clean_env, write_config, monkeypatch):
    cfg = load_config(write_config(DEMO_CONFIG_YAML))

    spaced = r"C:\Program Files\Python314\python.exe"
    monkeypatch.setattr(sys, "executable", spaced)
    assert cfg.resolved_test_command() == f'"{spaced}" -m pytest -q consumer'

    plain = "/usr/bin/python3"
    monkeypatch.setattr(sys, "executable", plain)
    assert cfg.resolved_test_command() == "/usr/bin/python3 -m pytest -q consumer"

    # Other braces are left alone; every occurrence of the placeholder is replaced.
    cfg.verify.test_command = '{python} -c "d = {}; print(d)" && {python} -V'
    expected = '/usr/bin/python3 -c "d = {}; print(d)" && /usr/bin/python3 -V'
    assert cfg.resolved_test_command() == expected

    cfg.verify.test_command = None
    assert cfg.resolved_test_command() is None


def test_endpoint_model_direct_construction():
    ep = EndpointConfig(id="list_invoices", path="/invoices")
    assert ep.method == "GET" and ep.pagination == "auto" and ep.kind == "http"


# --------------------------------------------------------------------------- CLI


def test_cli_help_lists_commands():
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    for command in ("snapshot", "scan", "check", "fix", "accept"):
        assert command in result.output

    proc = subprocess.run(
        [sys.executable, "-m", "driftpilot", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert proc.returncode == 0, proc.stderr
    for command in ("snapshot", "scan", "check", "fix", "accept"):
        assert command in proc.stdout


@pytest.mark.parametrize(
    ("command", "options"),
    [
        ("snapshot", ["--config", "--api", "--endpoint", "--force"]),
        ("scan", ["--config", "--json"]),
        ("check", ["--config", "--fail-on", "--offline", "--events"]),
        ("fix", ["--config", "--dry-run", "--llm", "--no-verify"]),
        ("accept", ["--config", "--api", "--endpoint"]),
    ],
)
def test_cli_command_options(command, options):
    result = CliRunner().invoke(app, [command, "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    for option in options:
        assert option in result.output
    assert re.search(r"(?<![-\w])-c\b", result.output), "short option -c missing"


def test_config_option_works_before_and_after_the_command(demo_workdir, use_provider, run_cli):
    """CLAUDE.md 5.4 runs `driftpilot -c <config> <command>`; 4.13 says every command takes -c."""
    use_provider("v1")
    config = str(demo_workdir / "driftpilot.yaml")
    baseline = demo_workdir / ".driftpilot" / "baseline" / "payflow" / "list_invoices.json"

    before = run_cli("-c", config, "snapshot")
    assert before.exit_code == 0, before.output
    assert baseline.is_file()

    baseline.unlink()
    after = run_cli("snapshot", "-c", config)
    assert after.exit_code == 0, after.output
    assert baseline.is_file()

    long_form = run_cli("--config", config, "snapshot", "--force")
    assert long_form.exit_code == 0, long_form.output


def test_command_level_config_wins_over_the_global_one(tmp_path, run_cli):
    global_cfg, own_cfg = str(tmp_path / "global.yaml"), str(tmp_path / "own.yaml")
    result = run_cli("-c", global_cfg, "snapshot", "-c", own_cfg)
    assert result.exit_code == 2
    assert "own.yaml" in result.output.replace("\n", "")
    assert "global.yaml" not in result.output
